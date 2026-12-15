# -*- coding: utf-8 -*-

import hashlib
import io
import os
import zipfile
from datetime import datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock
from xml.etree import ElementTree as ET

import requests
import requests_mock
from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import translation
from django.test import TestCase, override_settings

from membership.billing import finvoice, maventa, pdf
from membership.management.commands.makebills import create_billingcycle
from membership.models import (Bill, BillDelivery, BillingCycle, EinvoiceNotification, InvoicingDetails,
                               InvoicingEvent, Membership,
                               Payment, BILL_PAPER, DELIVERY_DELIVERED, DELIVERY_EINVOICE,
                               DELIVERY_FAILED, DELIVERY_NEW, DELIVERY_PENDING, DELIVERY_PRINT, DELIVERY_REPLACED,
                               INVOICING_CHANNEL_EINVOICE, INVOICING_CHANNEL_EMAIL, NOTIFICATION_ENDED,
                               NOTIFICATION_APPROVED, NOTIFICATION_DISMISSED, NOTIFICATION_MATCHED,
                               NOTIFICATION_UNMATCHED, NOTIFICATION_WAITING)
from django.urls import reverse
from membership.test_utils import create_dummy_member

API = 'https://maventa.test'
LETTERS = 'https://letters.test'
LETTER_ID = '3180c59a-b7b2-4a95-b490-06732f2a1947'
MAVENTA_SETTINGS = dict(MAVENTA_ENABLED=True, MAVENTA_API_URL=API, MAVENTA_MASS_PRINT_URL=LETTERS,
                        MAVENTA_COMPANY_ID='company',
                        MAVENTA_USER_API_KEY='user-key', MAVENTA_VENDOR_API_KEY='vendor-key',
                        MAVENTA_PAYMENT_INSTRUCTION_ID='JASENMAKSU', ENABLE_REMINDERS=True)
SCHEMA = os.path.join(os.path.dirname(finvoice.__file__), 'schemas', 'Finvoice3.0.xsd')


def mock_login(m):
    m.post(API + '/oauth2/token', json={'access_token': 'token', 'token_type': 'bearer', 'expires_in': 3600,
                                        'scope': maventa.SCOPES})


def mock_letters(m):
    """The printing service takes a letter and gives it an identifier."""
    return m.post(LETTERS + '/input_json', status_code=201, text=LETTER_ID)


def letter_status(status, letter_status='sent', delivery_method='print'):
    return {'status': status, 'letters': [{'filename': 'bill_1.pdf', 'status': letter_status,
                                           'delivery_method': delivery_method}]}


def approved_member(type='P'):
    user = User.objects.get(id=1)
    member = create_dummy_member('N', type=type)
    member.save()
    member.preapprove(user)
    member.approve(user)
    # The pre-approval email is not what these tests count
    mail.outbox.clear()
    return member


def set_address(member, street='Testikatu 1 A 2', postal_code='00100', post_office='Helsinki', country='Suomi'):
    contact = member.primary_contact()
    contact.street_address = street
    contact.postal_code = postal_code
    contact.post_office = post_office
    contact.country = country
    contact.save()


def einvoice_details(member, address='003712345678', operator='BAWCFI22', **fields):
    details = InvoicingDetails(membership=member, channel=INVOICING_CHANNEL_EINVOICE,
                               einvoice_address=address, einvoice_operator=operator, **fields)
    details.full_clean()
    details.save()
    return details


def first_bill(member):
    cycle = BillingCycle(membership=member, start=datetime.now())
    cycle.save()
    bill = Bill(billingcycle=cycle)
    bill.save()
    return bill


def assert_valid_finvoice(test, xml):
    try:
        from lxml import etree
    except ImportError:
        test.skipTest('lxml is needed to validate against the Finvoice schema')
    schema = etree.XMLSchema(etree.parse(SCHEMA))
    document = etree.fromstring(xml)
    test.assertTrue(schema.validate(document), str(schema.error_log))


def form_fields(request):
    """The plain fields of a multipart upload as a list of (name, value)."""
    import email
    from email import policy
    header = b'Content-Type: ' + request.headers['Content-Type'].encode() + b'\r\n\r\n'
    message = email.message_from_bytes(header + request.body, policy=policy.HTTP)
    fields, files = [], {}
    for part in message.iter_parts():
        name = part.get_param('name', header='content-disposition')
        if part.get_filename():
            files[name] = (part.get_filename(), part.get_payload(decode=True))
        else:
            fields.append((name, part.get_payload(decode=True).decode()))
    return fields, files


@override_settings(**MAVENTA_SETTINGS)
class FinvoiceTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def test_business_invoice_is_valid_and_carries_the_references(self):
        member = approved_member('O')
        member.organization_registration_number = '1234567-8'
        member.save()
        set_address(member)
        einvoice_details(member, buyer_reference='VSK112345', order_number='V1234567', payment_term_days=21,
                         accounting_reference='TK1234', agreement_number='SOP-1', contact_person='Maija Mallikas')
        bill = first_bill(member)
        xml = finvoice.bill_to_finvoice(bill, finvoice.BUSINESS)
        assert_valid_finvoice(self, xml)
        root = ET.fromstring(xml)
        self.assertEqual(root.findtext('MessageTransmissionDetails/MessageReceiverDetails/ToIdentifier'),
                         '003712345678')
        self.assertEqual(root.findtext('MessageTransmissionDetails/MessageDetails/SpecificationIdentifier'),
                         'EN16931')
        self.assertEqual(root.findtext('BuyerPartyDetails/BuyerPartyIdentifier'), '1234567-8')
        self.assertEqual(root.find('MessageTransmissionDetails/MessageReceiverDetails/ToIdentifier').get('SchemeID'),
                         '0037')
        self.assertEqual(root.findtext('MessageTransmissionDetails/MessageSenderDetails/FromIntermediator'),
                         settings.MAVENTA_OPERATOR_ID)
        self.assertEqual(root.findtext('EpiDetails/EpiPaymentInstructionDetails/EpiPaymentMeansCode'), '58')
        self.assertEqual(root.findtext('BuyerPartyDetails/BuyerPostalAddressDetails/CountryCode'), 'FI')
        self.assertEqual(root.findtext('BuyerContactPersonName'), 'Maija Mallikas')
        self.assertEqual(root.findtext('InvoiceDetails/InvoiceTypeCode'), 'INV01')
        self.assertEqual(root.findtext('InvoiceDetails/InvoiceNumber'), str(bill.id))
        self.assertEqual(root.findtext('InvoiceDetails/BuyerReferenceIdentifier'), 'VSK112345')
        self.assertEqual(root.findtext('InvoiceDetails/OrderIdentifier'), 'V1234567')
        self.assertEqual(root.findtext('InvoiceDetails/AgreementIdentifier'), 'SOP-1')
        self.assertEqual(root.findtext('InvoiceDetails/AccountDimensionText'), 'TK1234')
        self.assertEqual(root.findtext('InvoiceDetails/VatSpecificationDetails/VatCode'), 'E')
        self.assertIn('AVL 4', root.findtext('InvoiceDetails/VatSpecificationDetails/VatFreeText'))
        self.assertEqual(root.findtext('InvoiceDetails/VatSpecificationDetails/VatExemptionReasonCode'),
                         'VATEX-EU-132-1L')
        self.assertEqual(root.findtext('InvoiceDetails/PaymentTermsDetails/InvoiceDueDate'),
                         bill.due_date.strftime('%Y%m%d'))
        self.assertEqual(root.findtext('EpiDetails/EpiPaymentInstructionDetails/EpiRemittanceInfoIdentifier'),
                         bill.billingcycle.reference_number)
        self.assertEqual(root.findtext('EpiDetails/EpiPaymentInstructionDetails/EpiInstructedAmount'),
                         finvoice.amount(bill.billingcycle.sum))
        # No payment reason code: it would make the message a consumer e-invoice
        self.assertIsNone(root.find('EpiDetails/EpiPaymentInstructionDetails/EpiPaymentInstructionId'))

    def test_outside_the_scope_of_vat_has_no_rate(self):
        member = approved_member('O')
        einvoice_details(member)
        with self.settings(FINVOICE_VAT_EXEMPT_CODE='O'):
            xml = finvoice.bill_to_finvoice(first_bill(member), finvoice.BUSINESS)
        assert_valid_finvoice(self, xml)
        root = ET.fromstring(xml)
        self.assertEqual(root.findtext('InvoiceRow/RowVatCode'), 'O')
        self.assertIsNone(root.find('InvoiceRow/RowVatRatePercent'))
        self.assertIsNone(root.find('InvoiceDetails/VatSpecificationDetails/VatRatePercent'))
        # The reason code names an exemption and is left out
        self.assertIsNone(root.find('InvoiceDetails/VatSpecificationDetails/VatExemptionReasonCode'))
        self.assertIn('AVL 4', root.findtext('InvoiceDetails/VatSpecificationDetails/VatFreeText'))

    def test_exemption_reason_code_can_be_changed_or_left_out(self):
        member = approved_member('O')
        einvoice_details(member)
        bill = first_bill(member)
        with self.settings(FINVOICE_VAT_EXEMPTION_REASON_CODE='VATEX-EU-132'):
            xml = finvoice.bill_to_finvoice(bill, finvoice.BUSINESS)
        assert_valid_finvoice(self, xml)
        self.assertEqual(ET.fromstring(xml).findtext('InvoiceDetails/VatSpecificationDetails/VatExemptionReasonCode'),
                         'VATEX-EU-132')
        with self.settings(FINVOICE_VAT_EXEMPTION_REASON_CODE=''):
            xml = finvoice.bill_to_finvoice(bill, finvoice.BUSINESS)
        assert_valid_finvoice(self, xml)
        self.assertIsNone(ET.fromstring(xml).find('InvoiceDetails/VatSpecificationDetails/VatExemptionReasonCode'))

    def test_consumer_invoice_has_the_payment_reason_and_no_business_id(self):
        member = approved_member()
        einvoice_details(member, address='FI4941452835555555', operator='NDEAFIHH')
        xml = finvoice.bill_to_finvoice(first_bill(member), finvoice.CONSUMER)
        assert_valid_finvoice(self, xml)
        root = ET.fromstring(xml)
        self.assertEqual(root.findtext('EpiDetails/EpiPaymentInstructionDetails/EpiPaymentInstructionId'),
                         'JASENMAKSU')
        self.assertEqual(root.findtext('MessageTransmissionDetails/MessageReceiverDetails/ToIntermediator'),
                         'NDEAFIHH')
        self.assertIsNone(root.find('BuyerPartyDetails/BuyerPartyIdentifier'))
        self.assertIsNone(root.find('MessageTransmissionDetails/MessageDetails/SpecificationIdentifier'))
        self.assertEqual(root.findtext('MessageTransmissionDetails/MessageSenderDetails/FromIntermediator'),
                         'DABAFIHH')
        self.assertIsNone(root.find('EpiDetails/EpiPaymentInstructionDetails/EpiPaymentMeansCode'))
        # No more about the member than the bill itself has
        self.assertNotIn(member.person.email.encode(), xml)
        self.assertNotIn(b'Emailaddress', xml.replace(b'SellerCommonEmailaddressIdentifier', b''))

    def test_consumer_invoice_needs_the_payment_reason_code(self):
        member = approved_member()
        einvoice_details(member, address='FI4941452835555555', operator='NDEAFIHH')
        with self.settings(MAVENTA_PAYMENT_INSTRUCTION_ID=''):
            self.assertRaises(finvoice.FinvoiceError, finvoice.bill_to_finvoice, first_bill(member),
                              finvoice.CONSUMER)

    def test_einvoice_needs_an_address(self):
        member = approved_member('O')
        self.assertRaises(finvoice.FinvoiceError, finvoice.bill_to_finvoice, first_bill(member),
                          finvoice.BUSINESS)

    def test_reminder_refers_to_the_first_bill_and_asks_for_the_rest(self):
        member = approved_member()
        einvoice_details(member, address='FI4941452835555555', operator='NDEAFIHH')
        set_address(member, street='Testikatu 1\nc/o Naapuri')
        bill = first_bill(member)
        cycle = bill.billingcycle
        Payment.objects.create(billingcycle=cycle, amount=Decimal('10'), payment_day=datetime.now(),
                               transaction_id='t1', type='test', payer_name='Maksaja', reference_number='')
        reminder = Bill(billingcycle=cycle, reminder_count=3)
        reminder.save()
        xml = finvoice.bill_to_finvoice(reminder, finvoice.CONSUMER)
        assert_valid_finvoice(self, xml)
        root = ET.fromstring(xml)
        self.assertEqual(root.findtext('InvoiceDetails/InvoiceTypeCode'), 'INV08')
        self.assertEqual(root.findtext('InvoiceDetails/OriginalInvoiceNumber'), str(bill.id))
        self.assertEqual(root.findtext('InvoiceDetails/InvoicePaidAmount'), '10,00')
        self.assertEqual(root.findtext('EpiDetails/EpiPaymentInstructionDetails/EpiInstructedAmount'),
                         finvoice.amount(cycle.sum - Decimal('10')))
        streets = [e.text for e in root.findall('BuyerPartyDetails/BuyerPostalAddressDetails/BuyerStreetName')]
        self.assertEqual(streets, ['Testikatu 1', 'c/o Naapuri'])

    def test_message_follows_the_rules_of_the_implementation_guide(self):
        member = approved_member()
        contact = member.person
        contact.first_name, contact.last_name = 'Łukasz', 'O’Šeä–Żak €'
        contact.save()
        einvoice_details(member, address='FI4941452835555555', operator='NDEAFIHH')
        set_address(member, street='Tie\t1 “B”')
        bill = first_bill(member)
        reminder = Bill(billingcycle=bill.billingcycle, reminder_count=3)
        reminder.save()
        xml = finvoice.bill_to_finvoice(reminder, finvoice.CONSUMER)
        assert_valid_finvoice(self, xml)
        lines = xml.decode('iso-8859-15').splitlines()
        # ISO-8859-15, and a reference to the style sheet
        self.assertEqual(lines[0], '<?xml version="1.0" encoding="ISO-8859-15"?>')
        self.assertEqual(lines[1], '<?xml-stylesheet type="text/xsl" href="Finvoice.xsl"?>')
        self.assertTrue(lines[2].startswith('<Finvoice Version="3.0" '))
        self.assertIn('xsi:noNamespaceSchemaLocation="Finvoice3.0.xsd"', lines[2])
        # One element on a line, indented with spaces only, no numeric
        # character references, no spaces around a value
        for line in lines:
            self.assertRegex(line, r'^ *<[^\t]*>$')
            self.assertNotIn('&#', line)
            self.assertNotRegex(line, r'>\s[^<]*</|>[^<]*\s</')
        root = ET.fromstring(xml)
        # Characters outside the character set are replaced, the rest kept
        self.assertEqual(root.findtext('BuyerPartyDetails/BuyerOrganisationName'), "Lukasz O'Šeä-Zak €")
        self.assertEqual(root.findtext('BuyerPartyDetails/BuyerPostalAddressDetails/BuyerStreetName'), 'Tie 1 "B"')
        # The fixed text of the type code, and the code list
        self.assertEqual(root.findtext('InvoiceDetails/InvoiceTypeText'), 'HUOMAUTUSLASKU')
        self.assertEqual(root.find('InvoiceDetails/InvoiceTypeCode').get('CodeListAgencyIdentifier'), 'SPY')
        self.assertEqual(ET.fromstring(finvoice.bill_to_finvoice(bill, finvoice.CONSUMER))
                         .findtext('InvoiceDetails/InvoiceTypeText'), 'LASKU')
        self.assertEqual(root.findtext('InvoiceDetails/InvoiceTypeCodeUN'), '380')
        self.assertEqual(root.findtext('InvoiceRow/RowPositionIdentifier'), '1')
        self.assertEqual(root.find('EpiDetails/EpiPaymentInstructionDetails/EpiCharge').get('ChargeOption'), 'SLEV')
        # Numbers: decimal comma, two decimals for money, no leading zeros
        instruction = root.find('EpiDetails/EpiPaymentInstructionDetails')
        self.assertRegex(instruction.findtext('EpiInstructedAmount'), r'^[1-9][0-9]*,[0-9]{2}$')
        self.assertEqual(instruction.find('EpiInstructedAmount').get('AmountCurrencyIdentifier'), 'EUR')
        self.assertEqual(instruction.find('EpiRemittanceInfoIdentifier').get('IdentificationSchemeName'), 'SPY')
        self.assertEqual(root.findtext('InvoiceRow/RowVatRatePercent'), '0,00')
        self.assertEqual(root.findtext('InvoiceRow/StartDate'), bill.billingcycle.start.strftime('%Y%m%d'))
        # Section 14: total = without VAT + VAT, to pay = total - paid
        details = root.find('InvoiceDetails')

        def money(element, path):
            return Decimal(element.findtext(path).replace(',', '.'))
        self.assertEqual(money(details, 'InvoiceTotalVatExcludedAmount') + money(details, 'InvoiceTotalVatAmount'),
                         money(details, 'InvoiceTotalVatIncludedAmount'))
        self.assertEqual(money(details, 'InvoiceTotalVatExcludedAmount'), money(root, 'InvoiceRow/RowVatExcludedAmount'))
        self.assertEqual(money(details, 'VatSpecificationDetails/VatBaseAmount'),
                         money(root, 'InvoiceRow/RowVatExcludedAmount'))
        self.assertEqual(money(instruction, 'EpiInstructedAmount'), money(details, 'InvoiceTotalVatIncludedAmount'))
        self.assertLessEqual(len(root.findtext('EpiDetails/EpiPartyDetails/EpiBeneficiaryPartyDetails/'
                                               'EpiNameAddressDetails')), 35)

    def test_message_identifier_fits_and_is_unique_per_sending(self):
        member = approved_member('O')
        einvoice_details(member)
        bill = first_bill(member)
        first = ET.fromstring(finvoice.bill_to_finvoice(bill, finvoice.BUSINESS, now=datetime(2026, 12, 1, 12, 0, 0)))
        second = ET.fromstring(finvoice.bill_to_finvoice(bill, finvoice.BUSINESS, now=datetime(2026, 12, 1, 12, 0, 1)))
        path = 'MessageTransmissionDetails/MessageDetails/MessageIdentifier'
        self.assertNotEqual(first.findtext(path), second.findtext(path))
        self.assertLessEqual(len(first.findtext(path)), 48)
        self.assertEqual(first.findtext('MessageTransmissionDetails/MessageSenderDetails/FromIdentifier'),
                         '0037' + settings.BUSINESS_ID.replace('-', ''))

    def test_country_codes(self):
        self.assertEqual(finvoice.country_code(''), 'FI')
        self.assertEqual(finvoice.country_code(' SUOMI '), 'FI')
        self.assertEqual(finvoice.country_code('Saksa'), 'DE')
        self.assertEqual(finvoice.country_code('se'), 'SE')
        self.assertIsNone(finvoice.country_code('Narnia'))

    def test_package_names_the_image_like_the_message(self):
        filename, content = finvoice.package('bill_7', b'<x/>', b'%PDF')
        self.assertEqual(filename, 'bill_7.zip')
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            self.assertEqual(sorted(archive.namelist()), ['bill_7.pdf', 'bill_7.xml'])
        self.assertEqual(finvoice.package('bill_7', b'<x/>'), ('bill_7.xml', b'<x/>'))


class NameMatchTest(TestCase):
    def contact(self, first, given, last):
        from membership.models import Contact
        return Contact(first_name=first, given_names=given, last_name=last)

    def test_matches(self):
        contact = self.contact('Erkki', 'Erkki Juhani', 'Esimerkki')
        for payer in ('Erkki Esimerkki', 'ESIMERKKI ERKKI', 'Esimerkki, Erkki Juhani', 'ERKKI ESIME',
                      'Juhani Esimerkki', 'esimerkki erkki j'[:-2]):
            self.assertTrue(finvoice.names_match(payer, contact), payer)

    def test_hyphens_and_accents(self):
        contact = self.contact('Anna-Liisa', '', 'Addams-Moring')
        self.assertTrue(finvoice.names_match('ADDAMS-MORING ANNA-LIISA', contact))
        self.assertTrue(finvoice.names_match('Anna Addams Moring', contact))
        self.assertTrue(finvoice.names_match('Äijälä Åke', self.contact('Åke', '', 'Äijälä')))

    def test_mismatches(self):
        contact = self.contact('Erkki', 'Erkki Juhani', 'Esimerkki')
        for payer in ('', 'Esimerkki', 'Erkki', 'Maija Esimerkki', 'Erkki Toinen', 'Erkki Esimerkki Oy',
                      'E Esimerkki', 'Erkki Juhani'):
            self.assertFalse(finvoice.names_match(payer, contact), payer)

    def test_one_word_can_not_be_both_names(self):
        self.assertFalse(finvoice.names_match('Jussi', self.contact('Jussi', '', 'Jussila')))
        self.assertTrue(finvoice.names_match('Jussi Jussila', self.contact('Jussi', '', 'Jussila')))


RECEIVER_INFO = '''<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/">
<SOAP-ENV:Header/><SOAP-ENV:Body/></SOAP-ENV:Envelope>
<?xml version="1.0" encoding="ISO-8859-15"?>
<FinvoiceReceiverInfo Version="2.0">
<MessageDetails><MessageTypeCode>RECEIVERINFO</MessageTypeCode><MessageActionCode>%(action)s</MessageActionCode>
</MessageDetails>
<SellerInvoiceDetails><PaymentInstructionIdentifier>JASENMAKSU</PaymentInstructionIdentifier></SellerInvoiceDetails>
<BuyerPartyDetails><BuyerOrganisationName>%(name)s</BuyerOrganisationName></BuyerPartyDetails>
<InvoiceRecipientDetails>
<InvoiceRecipientAddress>%(address)s</InvoiceRecipientAddress>
<InvoiceRecipientIntermediatorAddress>SBANFIHH</InvoiceRecipientIntermediatorAddress>
<SellerInvoiceIdentifier>%(identifier)s</SellerInvoiceIdentifier>
</InvoiceRecipientDetails>
</FinvoiceReceiverInfo>'''


def receiver_info(member, action='ADD', name=None, identifier=None, address='FI4941452835555555'):
    if name is None:
        name = '%s %s' % (member.person.last_name.upper(), member.person.first_name.upper())
    return RECEIVER_INFO % {'action': action, 'name': name, 'address': address,
                            'identifier': member.id if identifier is None else identifier}


@override_settings(**MAVENTA_SETTINGS)
class ReceptionNotificationTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.member = approved_member()

    def test_matching_name_starts_einvoicing_and_tells_the_member(self):
        notification = maventa.handle_receiver_info('m1', receiver_info(self.member))
        self.assertEqual(notification.state, NOTIFICATION_MATCHED)
        details = InvoicingDetails.objects.get(membership=self.member)
        self.assertEqual(details.channel, INVOICING_CHANNEL_EINVOICE)
        self.assertEqual(details.einvoice_address, 'FI4941452835555555')
        self.assertEqual(details.einvoice_operator, 'SBANFIHH')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.member.billing_email()])
        self.assertIn(str(self.member.id), mail.outbox[0].body)
        # The address of the online bank is not repeated in the email
        self.assertNotIn('FI4941452835555555', mail.outbox[0].body)
        # No copy when no address for copies is set
        self.assertEqual(mail.outbox[0].bcc, [])
        self.assertNotIn('CC', mail.outbox[0].extra_headers)

    def test_billing_gets_a_copy_of_what_the_member_is_told(self):
        with override_settings(BILLING_CC_EMAIL='laskutus-kopio@example.com'):
            maventa.handle_receiver_info('m1', receiver_info(self.member))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.member.billing_email()])
        self.assertEqual(mail.outbox[0].bcc, ['laskutus-kopio@example.com'])
        self.assertEqual(mail.outbox[0].extra_headers['CC'], 'laskutus-kopio@example.com')

    def test_optional_details_of_the_payer_are_shown(self):
        content = receiver_info(self.member, name='Joku Muu').replace(
            '</BuyerOrganisationName>', '</BuyerOrganisationName><BuyerPostalAddressDetails>'
            '<BuyerStreetName>Olematonkatu 1</BuyerStreetName><BuyerTownName>HELSINKI</BuyerTownName>'
            '<BuyerPostCodeIdentifier>00100</BuyerPostCodeIdentifier><CountryCode>FI</CountryCode>'
            '</BuyerPostalAddressDetails>').replace(
            '</InvoiceRecipientDetails>',
            '<InvoiceRecipientLanguageCode>SV</InvoiceRecipientLanguageCode></InvoiceRecipientDetails>')
        info = finvoice.parse_receiver_info(content)
        self.assertEqual(info.postal_address, 'Olematonkatu 1, 00100 HELSINKI, FI')
        self.assertEqual(info.language, 'SV')
        notification = maventa.handle_receiver_info('o1', content)
        values = [value for label, value in notification.message_details()]
        self.assertIn('Olematonkatu 1, 00100 HELSINKI, FI', values)
        self.assertIn('SV', values)
        # Without them nothing is shown, and a removed message shows nothing
        plain = maventa.handle_receiver_info('o2', receiver_info(self.member, name='Joku Muu'))
        self.assertNotIn('SV', [value for label, value in plain.message_details()])
        plain.content = ''
        self.assertEqual(plain.message_details(), [])

    def test_waiting_reason_is_told(self):
        with translation.override('en'):
            other = maventa.handle_receiver_info('r1', receiver_info(self.member, name='Joku Muu'))
            self.assertIn('name of the payer', str(other.waiting_reason()))
            direct = maventa.handle_receiver_info('r2', receiver_info(self.member).replace(
                '</FinvoiceReceiverInfo>', '<BuyerServiceCode>01</BuyerServiceCode></FinvoiceReceiverInfo>'))
            self.assertIn('direct payment', str(direct.waiting_reason()))
            reason = maventa.handle_receiver_info('r3', receiver_info(self.member).replace('JASENMAKSU', 'MUU'))
            self.assertIn('another payment reason', str(reason.waiting_reason()))
            self.assertIn(str(reason.waiting_reason()), reason.state_text())
            matched = maventa.handle_receiver_info('r4', receiver_info(self.member))
            self.assertEqual(matched.waiting_reason(), '')
            self.assertEqual(matched.state_text(), matched.get_state_display())

    def test_trial_holds_the_orders_of_other_members(self):
        other = approved_member()
        with translation.override('en'), override_settings(EINVOICE_TRIAL_MEMBERS=[self.member.id]):
            # A member of the trial: taken into use as always
            mine = maventa.handle_receiver_info('t1', receiver_info(self.member))
            self.assertEqual(mine.state, NOTIFICATION_MATCHED)
            self.assertEqual(mine.waiting_reason(), '')
            mail.outbox.clear()
            # Anybody else: nothing changes, nobody is emailed, a person decides
            held = maventa.handle_receiver_info('t2', receiver_info(other))
            self.assertEqual(held.state, NOTIFICATION_WAITING)
            self.assertIn('trial', str(held.waiting_reason()))
            self.assertFalse(InvoicingDetails.objects.filter(
                membership=other, channel=INVOICING_CHANNEL_EINVOICE).exists())
            self.assertEqual(len(mail.outbox), 0)
            self.assertTrue(held.can_be_approved())
            # A wrong name is told first: it matters more to whoever decides
            wrong = maventa.handle_receiver_info('t3', receiver_info(other, name='Joku Muu'))
            self.assertIn('name of the payer', str(wrong.waiting_reason()))
            # A person can take the held order into use during the trial
            maventa.approve_notification(held, User.objects.get(id=1), 'asked to join the trial')
            self.assertEqual(InvoicingDetails.objects.get(membership=other).channel, INVOICING_CHANNEL_EINVOICE)
            # The end of an order is handled for everybody
            ended = maventa.handle_receiver_info('t4', receiver_info(other, action='DELETE'))
            self.assertEqual(ended.state, NOTIFICATION_ENDED)
            self.assertEqual(InvoicingDetails.objects.get(membership=other).channel, INVOICING_CHANNEL_EMAIL)
            # The page says that a trial is on
            self.client.force_login(User.objects.get(id=1))
            self.assertContains(self.client.get('/membership/bills/einvoices/'),
                                'vain jäsenille %d.' % self.member.id)
        # Without a trial there is no limit, and the page says nothing
        third = approved_member()
        self.assertEqual(maventa.handle_receiver_info('t5', receiver_info(third)).state, NOTIFICATION_MATCHED)
        self.assertNotContains(self.client.get('/membership/bills/einvoices/'), 'Kokeilu')

    def test_other_name_changes_nothing_and_waits(self):
        notification = maventa.handle_receiver_info('m1', receiver_info(self.member, name='Joku Muu'))
        self.assertEqual(notification.state, NOTIFICATION_WAITING)
        self.assertEqual(notification.membership, self.member)
        self.assertFalse(InvoicingDetails.objects.filter(membership=self.member).exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_other_payment_reason_waits(self):
        content = receiver_info(self.member).replace('JASENMAKSU', 'MUU')
        notification = maventa.handle_receiver_info('m1', content)
        self.assertEqual(notification.state, NOTIFICATION_WAITING)
        self.assertFalse(InvoicingDetails.objects.filter(membership=self.member).exists())

    def test_message_in_the_character_set_of_finvoice(self):
        self.member.person.last_name = 'Äijälä'
        self.member.person.save()
        content = receiver_info(self.member).encode('iso-8859-15')
        notification = maventa.handle_receiver_info('m1', content)
        self.assertEqual(notification.state, NOTIFICATION_MATCHED)
        self.assertIn('ÄIJÄLÄ', notification.payer_name)

    def test_two_identifiers_direct_payment_and_missing_address(self):
        base = receiver_info(self.member)
        two = base.replace('<SellerInvoiceIdentifier>', '<SellerInvoiceIdentifier>12345 67893</SellerInvoiceIdentifier>'
                           '<SellerInvoiceIdentifier>', 1)
        self.assertEqual(maventa.handle_receiver_info('m1', two).state, NOTIFICATION_MATCHED)
        other = approved_member()
        both = base.replace('<SellerInvoiceIdentifier>', '<SellerInvoiceIdentifier>%d</SellerInvoiceIdentifier>'
                            '<SellerInvoiceIdentifier>' % other.id, 1)
        self.assertEqual(maventa.handle_receiver_info('m2', both).state, NOTIFICATION_UNMATCHED)
        direct = base.replace('</FinvoiceReceiverInfo>', '<BuyerServiceCode>01</BuyerServiceCode></FinvoiceReceiverInfo>')
        notification = maventa.handle_receiver_info('m3', direct)
        self.assertEqual(notification.state, NOTIFICATION_WAITING)
        # Direct payment is not offered: can only be dismissed
        self.assertTrue(notification.direct_payment)
        self.assertFalse(notification.can_be_approved())
        self.assertRaises(ValueError, maventa.approve_notification, notification,
                          User.objects.get(id=1), 'Hyväksytään silti')
        notification.refresh_from_db()
        self.assertEqual(notification.state, NOTIFICATION_WAITING)
        no_address = base.replace('<InvoiceRecipientAddress>FI4941452835555555</InvoiceRecipientAddress>', '')
        self.assertEqual(maventa.handle_receiver_info('m4', no_address).state, NOTIFICATION_WAITING)

    def test_import_handles_notifications_in_the_order_they_were_made(self):
        def stamped(content, stamp):
            return content.replace('</FinvoiceReceiverInfo>',
                                   '<ReceiverInfoTimeStamp>%s</ReceiverInfoTimeStamp></FinvoiceReceiverInfo>' % stamp)
        new = stamped(receiver_info(self.member, address='FI2112345600000785'), '2026-12-01T12:00:00+02')
        old = stamped(receiver_info(self.member), '2026-12-01T09:00:00+02')
        with requests_mock.Mocker() as m:
            mock_login(m)
            m.get(API + '/v1/fi_bank_messages/ri_messages', json=['new', 'old'])
            m.get(API + '/v1/fi_bank_messages/ri_messages/new', text=new)
            m.get(API + '/v1/fi_bank_messages/ri_messages/old', text=old)
            m.delete(requests_mock.ANY, status_code=204)
            maventa.import_notifications()
        self.assertEqual(InvoicingDetails.objects.get(membership=self.member).einvoice_address,
                         'FI2112345600000785')

    def test_unknown_identifier(self):
        for identifier in ('999999', 'abc', ''):
            notification = maventa.handle_receiver_info('m-%s' % identifier,
                                                        receiver_info(self.member, identifier=identifier))
            self.assertEqual(notification.state, NOTIFICATION_UNMATCHED)
            self.assertIsNone(notification.membership)

    def test_organization_number_is_not_accepted(self):
        organization = approved_member('O')
        notification = maventa.handle_receiver_info('m1', receiver_info(self.member, identifier=organization.id))
        self.assertEqual(notification.state, NOTIFICATION_UNMATCHED)

    def test_repeated_message_is_handled_once(self):
        self.assertIsNotNone(maventa.handle_receiver_info('m1', receiver_info(self.member)))
        self.assertIsNone(maventa.handle_receiver_info('m1', receiver_info(self.member)))
        self.assertEqual(EinvoiceNotification.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_ending_returns_to_email(self):
        maventa.handle_receiver_info('m1', receiver_info(self.member))
        notification = maventa.handle_receiver_info('m2', receiver_info(self.member, action='DELETE'))
        self.assertEqual(notification.state, NOTIFICATION_ENDED)
        details = InvoicingDetails.objects.get(membership=self.member)
        self.assertEqual(details.channel, INVOICING_CHANNEL_EMAIL)
        self.assertEqual(details.einvoice_address, '')
        self.assertIsNotNone(details.cancelled_on)

    def test_ending_an_old_address_keeps_the_new_one(self):
        maventa.handle_receiver_info('m1', receiver_info(self.member))
        maventa.handle_receiver_info('m2', receiver_info(self.member, action='DELETE',
                                                         address='FI2112345600000785'))
        details = InvoicingDetails.objects.get(membership=self.member)
        self.assertEqual(details.channel, INVOICING_CHANNEL_EINVOICE)
        self.assertEqual(details.einvoice_address, 'FI4941452835555555')

    def test_import_stores_before_removing_from_the_operator(self):
        with requests_mock.Mocker() as m:
            mock_login(m)
            m.get(API + '/v1/fi_bank_messages/ri_messages', json=['a', 'b'])
            m.get(API + '/v1/fi_bank_messages/ri_messages/a', text=receiver_info(self.member))
            m.get(API + '/v1/fi_bank_messages/ri_messages/b', text='not a notification')
            deleted = m.delete(API + '/v1/fi_bank_messages/ri_messages/a', status_code=204)
            not_deleted = m.delete(API + '/v1/fi_bank_messages/ri_messages/b', status_code=204)
            stored = maventa.import_notifications()
        self.assertEqual([n.message_id for n in stored], ['a'])
        self.assertEqual(deleted.call_count, 1)
        # What could not be read stays at the operator
        self.assertEqual(not_deleted.call_count, 0)


@override_settings(**MAVENTA_SETTINGS)
class ClientTest(TestCase):
    def test_login_and_upload_fields(self):
        with requests_mock.Mocker() as m:
            mock_login(m)
            upload = m.post(API + '/v1/invoices', status_code=201, json={'id': 'x', 'status': 'PENDING'})
            maventa.MaventaClient().send_invoice(
                'bill_1.zip', b'zip', 'my-uuid', disabled_routes=('email', 'print'), recipient_type='consumer')
            login = m.request_history[0]
            self.assertIn('client_id=company', login.text)
            self.assertIn('vendor_api_key=vendor-key', login.text)
            self.assertIn('invoice%3Asend', login.text)
            request = upload.last_request
            self.assertEqual(request.headers['Authorization'], 'Bearer token')
            fields, files = form_fields(request)
            self.assertIn(('format', 'FINVOICE30'), fields)
            self.assertIn(('uuid', 'my-uuid'), fields)
            self.assertIn(('recipient_type', 'consumer'), fields)
            self.assertEqual([value for name, value in fields if name == 'disabled_routes[]'], ['email', 'print'])
            self.assertEqual(files['file'], ('bill_1.zip', b'zip'))

    RECIPIENT = {'name': 'Maija Mäkelä', 'address': 'c/o Naapuri, Testikatu 1', 'post_code': '00100',
                 'post_office': 'HELSINKI', 'country': 'FI'}

    def test_letter_goes_with_the_keys_as_they_are_and_the_hash_of_the_file(self):
        with requests_mock.Mocker() as m:
            upload = mock_letters(m)
            letter_id = maventa.MaventaClient().send_letter('bill_1.pdf', b'%PDF-1.3', self.RECIPIENT, 'economy')
            self.assertEqual(letter_id, LETTER_ID)
            # No token is fetched for the printing service
            self.assertEqual(len(m.request_history), 1)
            request = upload.last_request
            self.assertEqual(request.headers['Authorization'], 'Bearer user-key')
            self.assertEqual(request.headers['X-Client-Id'], 'company')
            fields, files = form_fields(request)
            self.assertEqual(files['pdf'], ('bill_1.pdf', b'%PDF-1.3'))
            self.assertIn(('hash', hashlib.sha1(b'%PDF-1.3').hexdigest()), fields)
            self.assertIn(('sw_api_key', 'vendor-key'), fields)
            self.assertIn(('version', 'Sikteeri'), fields)
            for key, value in self.RECIPIENT.items():
                self.assertIn(('recipient[%s]' % key, value), fields)
            self.assertIn(('letter_class', 'economy'), fields)
            self.assertIn(('color_print', 'false'), fields)
            self.assertIn(('prevent_digital_post', 'true'), fields)
            self.assertFalse([name for name, value in fields if name.startswith('sender[')])

    def test_printing_service_answers_in_plain_text(self):
        client = maventa.MaventaClient()
        with requests_mock.Mocker() as m:
            m.post(LETTERS + '/input_json', status_code=409, text='Duplicate file')
            with self.assertRaises(maventa.MaventaError) as raised:
                client.send_letter('bill_1.pdf', b'%PDF-1.3', self.RECIPIENT, 'economy')
            self.assertEqual(raised.exception.status_code, 409)
            self.assertIn('Duplicate file', str(raised.exception))
            self.assertNotIn('key', str(raised.exception))
            # A page of HTML from something in between is not a message
            m.post(LETTERS + '/input_json', status_code=502, text='<html><body>Bad Gateway</body></html>')
            with self.assertRaises(maventa.MaventaError) as raised:
                client.send_letter('bill_1.pdf', b'%PDF-1.3', self.RECIPIENT, 'economy')
            self.assertEqual(str(raised.exception), 'Printing service: HTTP 502')

    def test_no_answer_is_told_apart_from_a_refusal(self):
        with requests_mock.Mocker() as m:
            m.post(LETTERS + '/input_json', exc=requests.exceptions.ReadTimeout)
            self.assertRaises(maventa.NoAnswer, maventa.MaventaClient().send_letter,
                              'bill_1.pdf', b'%PDF-1.3', self.RECIPIENT, 'economy')

    def test_letter_status_and_login(self):
        client = maventa.MaventaClient()
        with requests_mock.Mocker() as m:
            m.get(LETTERS + '/file_status/%s/details' % LETTER_ID, json=letter_status('DONE', 'delivered'))
            self.assertEqual(client.letter_status(LETTER_ID)['status'], 'DONE')
            # Good keys: the answer is that there is no such letter
            m.get(LETTERS + '/file_status/' + maventa.NO_LETTER, status_code=404, text='File not found')
            client.letter_login()
            m.get(LETTERS + '/file_status/' + maventa.NO_LETTER, status_code=401, text='Authorization Required')
            with self.assertRaises(maventa.MaventaError) as raised:
                client.letter_login()
            self.assertEqual(raised.exception.status_code, 401)

    def test_token_is_reused_and_renewed_once_when_refused(self):
        with requests_mock.Mocker() as m:
            mock_login(m)
            m.get(API + '/v1/invoices/1', [{'status_code': 401, 'json': {}},
                                           {'status_code': 200, 'json': {'status': 'PENDING'}},
                                           {'status_code': 200, 'json': {'status': 'PENDING'}}])
            client = maventa.MaventaClient()
            client.invoice(1)
            client.invoice(1)
            logins = [r for r in m.request_history if r.path == '/oauth2/token']
            self.assertEqual(len(logins), 2)

    def test_error_carries_the_operators_message_but_not_the_keys(self):
        with requests_mock.Mocker() as m:
            m.post(API + '/oauth2/token', status_code=401, json={'error': 'invalid_client'})
            with self.assertRaises(maventa.MaventaError) as context:
                maventa.MaventaClient().current()
        self.assertIn('invalid_client', str(context.exception))
        self.assertNotIn('user-key', str(context.exception))
        self.assertNotIn('vendor-key', str(context.exception))

    def test_missing_keys(self):
        with self.settings(MAVENTA_USER_API_KEY=''):
            self.assertRaises(maventa.MaventaError, maventa.MaventaClient().current)


@override_settings(**MAVENTA_SETTINGS)
class SendingTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def test_makebills_sends_an_einvoice_instead_of_an_email(self):
        member = approved_member('O')
        einvoice_details(member)
        with requests_mock.Mocker() as m:
            mock_login(m)
            upload = m.post(API + '/v1/invoices', status_code=201,
                            json={'id': 'x', 'status': 'PENDING', 'destination': 'EXTERNAL'})
            create_billingcycle(member)
        self.assertEqual(len(mail.outbox), 0)
        delivery = BillDelivery.objects.get()
        self.assertEqual(delivery.status, DELIVERY_PENDING)
        self.assertEqual(delivery.route, DELIVERY_EINVOICE)
        self.assertEqual(delivery.destination, 'EXTERNAL')
        # Also the bill itself tells it went out as an e-invoice, not as an email
        self.assertEqual(delivery.bill.type, 'I')
        self.assertEqual(delivery.bill.get_type_display(), 'Verkkolasku')
        self.assertIsNotNone(delivery.sent)
        fields, files = form_fields(upload.last_request)
        self.assertIn(('uuid', str(delivery.uuid)), fields)
        self.assertIn(('recipient_eia', '003712345678'), fields)
        self.assertIn(('recipient_operator', 'BAWCFI22'), fields)
        self.assertIn(('recipient_type', 'b2b'), fields)
        # The operator must not fall back to email or paper by itself
        self.assertEqual([value for name, value in fields if name == 'disabled_routes[]'], ['email', 'print'])
        filename, content = files['file']
        stem = 'bill_%d' % delivery.bill_id
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            self.assertEqual(sorted(archive.namelist()), [stem + '.pdf', stem + '.xml'])
            self.assertTrue(archive.read(stem + '.pdf').startswith(b'%PDF'))
            assert_valid_finvoice(self, archive.read(stem + '.xml'))

    def test_person_with_an_agreement_gets_a_consumer_einvoice(self):
        member = approved_member()
        einvoice_details(member, address='FI4941452835555555', operator='NDEAFIHH')
        with requests_mock.Mocker() as m:
            mock_login(m)
            upload = m.post(API + '/v1/invoices', status_code=201, json={'id': 'x', 'status': 'PENDING'})
            create_billingcycle(member)
        fields, files = form_fields(upload.last_request)
        self.assertIn(('recipient_type', 'consumer'), fields)
        self.assertEqual(len(mail.outbox), 0)

    def test_copy_by_email_goes_with_the_einvoice(self):
        member = approved_member()
        einvoice_details(member, address='FI4941452835555555', operator='NDEAFIHH', email_copy=True)
        with requests_mock.Mocker() as m:
            mock_login(m)
            m.post(API + '/v1/invoices', status_code=201, json={'id': 'x', 'status': 'PENDING'})
            create_billingcycle(member)
        self.assertEqual(BillDelivery.objects.get().status, DELIVERY_PENDING)
        self.assertEqual(len(mail.outbox), 1)
        copy = mail.outbox[0]
        self.assertTrue(copy.subject.startswith('Kopio: '))
        self.assertIn('kopio laskusta', copy.body)
        self.assertIn('e-laskuna', copy.body)
        self.assertEqual(copy.to, [member.billing_email()])

    def test_copy_by_email_is_not_for_einvoice_only_members(self):
        member = approved_member('O')
        details = InvoicingDetails(membership=member, channel=INVOICING_CHANNEL_EINVOICE,
                                   einvoice_address='003712345678', einvoice_operator='BAWCFI22',
                                   einvoice_only=True, email_copy=True)
        self.assertRaises(ValidationError, details.full_clean)

    def test_switched_off_everything_goes_by_email(self):
        member = approved_member('O')
        einvoice_details(member)
        with self.settings(MAVENTA_ENABLED=False):
            create_billingcycle(member)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(BillDelivery.objects.count(), 0)

    def test_email_member_is_not_touched(self):
        create_billingcycle(approved_member())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(BillDelivery.objects.count(), 0)

    def test_failed_upload_does_not_stop_the_run_and_is_tried_again(self):
        member = approved_member('O')
        einvoice_details(member)
        with requests_mock.Mocker() as m:
            mock_login(m)
            m.post(API + '/v1/invoices', status_code=503, json={'message': 'Service unavailable'})
            m.get(requests_mock.ANY, status_code=404, json={'code': 'not_found'})
            create_billingcycle(member)
        delivery = BillDelivery.objects.get()
        self.assertEqual(delivery.status, DELIVERY_NEW)
        self.assertIsNone(delivery.sent)
        self.assertIn('Service unavailable', delivery.message)
        self.assertEqual(len(mail.outbox), 0)

        with requests_mock.Mocker() as m:
            mock_login(m)
            upload = m.post(API + '/v1/invoices', status_code=201, json={'id': 'x', 'status': 'PENDING'})
            maventa.retry_unsent()
        fields, files = form_fields(upload.last_request)
        # Same identifier as on the first try, so there can't be two invoices
        self.assertIn(('uuid', str(delivery.uuid)), fields)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DELIVERY_PENDING)

    def test_refused_duplicate_reads_the_status_of_the_first_upload(self):
        member = approved_member('O')
        einvoice_details(member)
        bill = first_bill(member)
        with requests_mock.Mocker() as m:
            mock_login(m)
            m.post(API + '/v1/invoices', status_code=400, json={'message': 'uuid already exists'})
            m.get(requests_mock.ANY, json={'id': 'x', 'status': 'DELIVERED', 'destination': 'EXTERNAL'})
            delivery = maventa.send_bill(bill)
        self.assertEqual(delivery.status, DELIVERY_DELIVERED)

    def test_reminder_goes_by_email_unless_einvoice_only(self):
        member = approved_member('O')
        details = einvoice_details(member)
        bill = first_bill(member)
        reminder = Bill(billingcycle=bill.billingcycle, reminder_count=1)
        reminder.save()
        self.assertTrue(bill.uses_einvoice())
        self.assertFalse(reminder.uses_einvoice())
        details.einvoice_only = True
        details.save()
        self.assertTrue(reminder.uses_einvoice())

    def test_status_can_fail_after_delivery(self):
        member = approved_member('O')
        einvoice_details(member)
        bill = first_bill(member)
        with requests_mock.Mocker() as m:
            mock_login(m)
            m.post(API + '/v1/invoices', status_code=201, json={'id': 'x', 'status': 'PENDING'})
            delivery = maventa.send_bill(bill)
            url = API + '/v1/invoices/%s' % delivery.uuid
            m.get(url, json={'status': 'DELIVERED', 'destination': 'EXTERNAL'})
            self.assertEqual(len(maventa.update_statuses()), 1)
            self.assertEqual(len(maventa.update_statuses()), 0)
            m.get(url, json={'status': 'FAILED', 'actions': []})
            m.get(url + '/actions', json=[{'type': 'SENT'}, {'type': 'ERROR', 'message': 'Unknown receiver'}])
            self.assertEqual(len(maventa.update_statuses()), 1)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DELIVERY_FAILED)
        self.assertEqual(delivery.message, 'Unknown receiver')

        out = StringIO()
        with requests_mock.Mocker() as m:
            mock_login(m)
            m.get(API + '/v1/fi_bank_messages/ri_messages', json=[])
            call_command('maventa', 'daily', stdout=out)
        self.assertIn('NOT DELIVERED: bill %d' % bill.id, out.getvalue())
        self.assertIn('Unknown receiver', out.getvalue())

    def failed_einvoice(self, type='P', days_ago=15, **fields):
        member = approved_member(type)
        details = einvoice_details(member, **fields)
        bill = first_bill(member)
        # Made and sent when the e-invoice was
        bill.due_date -= timedelta(days=days_ago + 1)
        bill.type = 'I'
        bill.save()
        delivery = BillDelivery.objects.create(bill=bill, route=DELIVERY_EINVOICE, status=DELIVERY_FAILED,
                                               sent=datetime.now() - timedelta(days=days_ago + 1),
                                               failed=datetime.now() - timedelta(days=days_ago),
                                               message='Unknown receiver')
        mail.outbox.clear()
        return member, details, bill, delivery

    def test_undelivered_einvoice_waits_two_weeks_for_a_person(self):
        member, details, bill, delivery = self.failed_einvoice(days_ago=13)
        self.assertEqual(maventa.fall_back_to_email(), [])
        self.assertEqual(len(mail.outbox), 0)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DELIVERY_FAILED)
        details.refresh_from_db()
        self.assertIsNone(details.einvoice_paused_on)

    def test_undelivered_einvoice_is_emailed_and_einvoicing_paused(self):
        member, details, bill, delivery = self.failed_einvoice()
        old_due = bill.due_date
        reference = bill.billingcycle.reference_number
        self.assertEqual(maventa.fall_back_to_email(), [delivery])
        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body
        self.assertIn('ei voitu toimittaa e-laskuna', body)
        self.assertIn('tilaa e-lasku uudelleen', body)
        self.assertIn('LASKU', body)
        bill.refresh_from_db()
        # Same bill, the usual time to pay counted from the email
        self.assertGreater(bill.due_date, old_due)
        # And it is an email bill from now on
        self.assertEqual(bill.type, 'E')
        self.assertEqual((bill.due_date.date() - datetime.now().date()).days, settings.BILL_DAYS_TO_DUE)
        self.assertEqual(bill.billingcycle.reference_number, reference)
        self.assertEqual(Bill.objects.filter(billingcycle=bill.billingcycle).count(), 1)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DELIVERY_REPLACED)
        details.refresh_from_db()
        self.assertEqual(details.einvoice_paused_on, datetime.now().date())
        self.assertIn('Unknown receiver', details.einvoice_paused_reason)
        # The agreement stays, but bills go by email
        self.assertEqual(details.channel, INVOICING_CHANNEL_EINVOICE)
        self.assertFalse(first_bill(member).uses_einvoice())
        # Once only
        self.assertEqual(maventa.fall_back_to_email(), [])
        self.assertEqual(len(mail.outbox), 1)

    def test_bill_the_operator_never_got_is_emailed_too(self):
        member, details, bill, delivery = self.failed_einvoice(type='O')
        delivery.status = DELIVERY_NEW
        delivery.sent = None
        delivery.failed = None
        delivery.save()
        BillDelivery.objects.filter(id=delivery.id).update(created=datetime.now() - timedelta(days=14))
        self.assertEqual(len(maventa.fall_back_to_email()), 1)
        self.assertIn('ei voitu toimittaa verkkolaskuna', mail.outbox[0].body)
        self.assertIn('verkkolaskuosoite', mail.outbox[0].body)

    def test_einvoice_only_member_never_gets_an_email_bill(self):
        member, details, bill, delivery = self.failed_einvoice(type='O', einvoice_only=True)
        self.assertEqual(maventa.fall_back_to_email(), [])
        self.assertEqual(len(mail.outbox), 0)
        out = StringIO()
        with requests_mock.Mocker() as m:
            mock_login(m)
            m.get(API + '/v1/fi_bank_messages/ri_messages', json=[])
            call_command('maventa', 'daily', stdout=out)
        self.assertIn('e-invoice only, no email bill', out.getvalue())

    def test_paid_or_sent_again_is_left_alone(self):
        member, details, bill, delivery = self.failed_einvoice()
        BillDelivery.objects.create(bill=bill, route=DELIVERY_EINVOICE, status=DELIVERY_PENDING,
                                    sent=datetime.now())
        self.assertEqual(maventa.fall_back_to_email(), [])
        member, details, bill, delivery = self.failed_einvoice()
        cycle = bill.billingcycle
        cycle.is_paid = True
        cycle.save()
        self.assertEqual(maventa.fall_back_to_email(), [])
        self.assertEqual(len(mail.outbox), 0)

    def test_daily_run_tells_when_the_email_goes_and_does_it(self):
        member, details, bill, delivery = self.failed_einvoice(days_ago=3)
        out = StringIO()
        with requests_mock.Mocker() as m:
            mock_login(m)
            m.get(API + '/v1/fi_bank_messages/ri_messages', json=[])
            call_command('maventa', 'daily', stdout=out)
            when = (datetime.now() + timedelta(days=11)).strftime('%d.%m.%Y')
            self.assertIn('emailed on %s unless sent again' % when, out.getvalue())
            BillDelivery.objects.filter(id=delivery.id).update(failed=datetime.now() - timedelta(days=14))
            out = StringIO()
            call_command('maventa', 'daily', stdout=out)
        self.assertIn('bill emailed and e-invoicing paused', out.getvalue())
        self.assertIn('Members with e-invoicing paused: 1', out.getvalue())
        self.assertNotIn('NOT DELIVERED', out.getvalue())

    def test_new_order_ends_the_pause(self):
        member, details, bill, delivery = self.failed_einvoice()
        maventa.fall_back_to_email()
        notification = EinvoiceNotification(message_id='again', action='ADD', membership=member,
                                            einvoice_address='FI2112345600000785', einvoice_operator='NDEAFIHH',
                                            state=NOTIFICATION_MATCHED)
        maventa.accept_notification(notification)
        details.refresh_from_db()
        self.assertIsNone(details.einvoice_paused_on)
        self.assertEqual(details.einvoice_paused_reason, '')
        self.assertTrue(first_bill(member).uses_einvoice())

    def paper_reminder_member(self, country='Suomi'):
        member = approved_member()
        set_address(member, country=country)
        cycle = BillingCycle(membership=member, start=datetime.now() - timedelta(days=90))
        cycle.save()
        for count in range(3):
            Bill(billingcycle=cycle, reminder_count=count,
                 due_date=datetime.now() - timedelta(days=60 - count * 20)).save()
        Bill.objects.filter(billingcycle=cycle).update(created=datetime.now() - timedelta(days=8))
        return member, cycle

    def test_paper_reminder_is_printed_and_recorded(self):
        member, cycle = self.paper_reminder_member()
        with requests_mock.Mocker() as m:
            upload = mock_letters(m)
            results = maventa.send_paper_reminders(dry_run=True)
            self.assertEqual(results, [(cycle, None)])
            self.assertEqual(upload.call_count, 0)
            self.assertEqual(cycle.bill_set.count(), 3)

            out = StringIO()
            call_command('maventa', 'paper-reminders', force=True, stdout=out)
            # Recorded as sent: a second run sends nothing
            call_command('maventa', 'paper-reminders', force=True, stdout=out)
            self.assertEqual(upload.call_count, 1)
            # Only the PDF to the printing service: nothing goes to the
            # invoice interface, which would print a page of its own
            self.assertEqual(len(m.request_history), 1)
        self.assertIn('No paper reminders to send', out.getvalue())
        bill = cycle.bill_set.get(type=BILL_PAPER)
        self.assertEqual(bill.reminder_count, 3)
        delivery = BillDelivery.objects.get(bill=bill)
        self.assertEqual(delivery.route, DELIVERY_PRINT)
        self.assertEqual(delivery.status, DELIVERY_PENDING)
        self.assertEqual(delivery.letter_id, LETTER_ID)
        # The service has the letter: no copy of it is kept
        self.assertFalse(delivery.letter_file)
        fields, files = form_fields(upload.last_request)
        name, content = files['pdf']
        self.assertEqual(name, 'bill_%d.pdf' % bill.id)
        self.assertTrue(content.startswith(b'%PDF'))
        self.assertIn(('hash', hashlib.sha1(content).hexdigest()), fields)
        # The address that is printed
        self.assertIn(('recipient[name]', member.name()), fields)
        self.assertIn(('recipient[address]', 'Testikatu 1 A 2'), fields)
        self.assertIn(('recipient[post_code]', '00100'), fields)
        self.assertIn(('recipient[post_office]', 'HELSINKI'), fields)
        self.assertIn(('recipient[country]', 'FI'), fields)
        # Paper only: no digital mailbox, and so nothing about the sender
        self.assertIn(('prevent_digital_post', 'true'), fields)
        self.assertFalse([name for name, value in fields if name.startswith('sender[')])
        self.assertIn(('color_print', 'false'), fields)
        self.assertIn(('letter_class', 'economy'), fields)
        # Nothing about the member beyond the address
        self.assertFalse([name for name, value in fields
                          if name in ('recipient[email]', 'recipient[phone]', 'recipient[ssn]')])
        self.assertEqual(len(mail.outbox), 0)

    def test_letter_abroad_is_priority(self):
        self.paper_reminder_member(country='Saksa')
        with requests_mock.Mocker() as m:
            upload = mock_letters(m)
            maventa.send_paper_reminders()
        fields, files = form_fields(upload.last_request)
        self.assertIn(('letter_class', 'priority'), fields)
        self.assertIn(('recipient[country]', 'DE'), fields)

    def test_digital_post_can_be_allowed(self):
        self.paper_reminder_member()
        with self.settings(MAVENTA_PRINT_DIGITAL_POST=True, MAVENTA_PRINT_COLOR=True), \
                requests_mock.Mocker() as m:
            upload = mock_letters(m)
            maventa.send_paper_reminders()
        fields, files = form_fields(upload.last_request)
        self.assertIn(('prevent_digital_post', 'false'), fields)
        self.assertIn(('color_print', 'true'), fields)
        # The sender is needed for digital post
        self.assertIn(('sender[name]', settings.ORGANIZATION_NAME), fields)
        self.assertIn(('sender[sender_id]', finvoice.own_einvoice_address()), fields)

    def test_letter_needs_a_whole_address(self):
        member = approved_member()
        set_address(member, post_office='')
        self.assertRaises(maventa.MaventaError, maventa.letter_recipient, member)
        set_address(member, country='Narnia')
        self.assertRaises(maventa.MaventaError, maventa.letter_recipient, member)
        # The other lines of the name, such as c/o, belong to the address
        set_address(member, street='c/o Naapuri\nTestikatu 1', postal_code='111 22', post_office='Stockholm',
                    country='Ruotsi')
        self.assertEqual(maventa.letter_recipient(member), {
            'name': member.name(), 'address': 'c/o Naapuri, Testikatu 1', 'post_code': '111 22',
            'post_office': 'STOCKHOLM', 'country': 'SE'})

    def test_letter_without_an_answer_is_sent_again_as_the_same_file(self):
        """The printing service knows a letter by its file alone, and a PDF
        made again is another file: the same one has to go on a new try"""
        member, cycle = self.paper_reminder_member()
        with requests_mock.Mocker() as m:
            m.post(LETTERS + '/input_json', exc=requests.exceptions.ReadTimeout)
            delivery = maventa.send_paper_reminders()[0][1]
            self.assertEqual(delivery.status, DELIVERY_NEW)
            self.assertIsNone(delivery.sent)
            self.assertIn('No connection', delivery.message)
            with delivery.letter_file.open('rb') as stored:
                first = stored.read()
            # The first try got through after all: the service refuses the
            # file it has, and that is how we know
            upload = m.post(LETTERS + '/input_json', status_code=409, text='Duplicate file')
            maventa.retry_unsent()
            self.assertEqual(form_fields(upload.last_request)[1]['pdf'][1], first)
            delivery.refresh_from_db()
            self.assertEqual(delivery.status, DELIVERY_PENDING)
            self.assertIsNotNone(delivery.sent)
            self.assertFalse(delivery.letter_file)
            # Its identifier never came, so there is nothing to ask with
            self.assertEqual(delivery.letter_id, '')
            self.assertIn('not followed', delivery.message)
            asked = len(m.request_history)
            self.assertEqual(maventa.update_statuses(), [])
            self.assertEqual(len(m.request_history), asked)
        self.assertEqual(cycle.bill_set.filter(type=BILL_PAPER).count(), 1)

    def test_same_file_goes_again_when_the_first_try_was_lost(self):
        member, cycle = self.paper_reminder_member()
        with requests_mock.Mocker() as m:
            m.post(LETTERS + '/input_json', exc=requests.exceptions.ConnectTimeout)
            delivery = maventa.send_paper_reminders()[0][1]
            with delivery.letter_file.open('rb') as stored:
                first = stored.read()
            upload = mock_letters(m)
            maventa.retry_unsent()
            self.assertEqual(form_fields(upload.last_request)[1]['pdf'][1], first)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DELIVERY_PENDING)
        self.assertEqual(delivery.letter_id, LETTER_ID)
        self.assertFalse(delivery.letter_file)

    def test_refused_letter_is_made_anew_on_the_next_try(self):
        member, cycle = self.paper_reminder_member()
        with requests_mock.Mocker() as m:
            m.post(LETTERS + '/input_json', status_code=500, text='Temporary server error')
            delivery = maventa.send_paper_reminders()[0][1]
            self.assertEqual(delivery.status, DELIVERY_NEW)
            self.assertIn('Temporary server error', delivery.message)
            # The service does not have it, so no file waits
            self.assertFalse(delivery.letter_file)
            upload = mock_letters(m)
            maventa.retry_unsent()
            self.assertEqual(upload.call_count, 1)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DELIVERY_PENDING)
        self.assertEqual(delivery.letter_id, LETTER_ID)

    def test_letter_is_followed_until_it_is_printed(self):
        member, cycle = self.paper_reminder_member()
        url = LETTERS + '/file_status/%s/details' % LETTER_ID
        with requests_mock.Mocker() as m:
            mock_letters(m)
            delivery = maventa.send_paper_reminders()[0][1]
            m.get(url, json=letter_status('PENDING'))
            self.assertEqual(maventa.update_statuses(), [])
            delivery.refresh_from_db()
            self.assertEqual((delivery.status, delivery.destination), (DELIVERY_PENDING, 'PRINT'))
            # Printed, or delivered to a digital mailbox when that is allowed
            status = m.get(url, json=letter_status('DONE', 'delivered', 'omaposti'))
            self.assertEqual(maventa.update_statuses(), [delivery])
            delivery.refresh_from_db()
            self.assertEqual((delivery.status, delivery.destination), (DELIVERY_DELIVERED, 'OMAPOSTI'))
            # A printed letter stays printed: it is not asked about again
            maventa.update_statuses()
            self.assertEqual(status.call_count, 1)

    def test_letter_the_service_could_not_handle_is_reported(self):
        member, cycle = self.paper_reminder_member()
        with requests_mock.Mocker() as m:
            mock_login(m)
            mock_letters(m)
            delivery = maventa.send_paper_reminders()[0][1]
            m.get(LETTERS + '/file_status/%s/details' % LETTER_ID, json=letter_status('ERROR', 'error'))
            m.get(API + '/v1/fi_bank_messages/ri_messages', json=[])
            out = StringIO()
            call_command('maventa', 'daily', stdout=out)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DELIVERY_FAILED)
        self.assertIsNotNone(delivery.failed)
        self.assertIn('could not handle', delivery.message)
        self.assertIn('NOT DELIVERED: bill %d' % delivery.bill_id, out.getvalue())

    def test_no_letters_without_the_address_of_the_printing_service(self):
        """The address has no default: letters go nowhere by a forgotten
        setting, and nothing is recorded as a paper reminder"""
        member, cycle = self.paper_reminder_member()
        with requests_mock.Mocker() as m:
            # A letter that waits for a new try
            m.post(LETTERS + '/input_json', exc=requests.exceptions.ReadTimeout)
            waiting = maventa.send_paper_reminders()[0][1]
            other, other_cycle = self.paper_reminder_member()
            sent = len(m.request_history)
            with self.settings(MAVENTA_MASS_PRINT_URL=''):
                self.assertFalse(maventa.letters_enabled())
                self.assertRaises(maventa.MaventaError, maventa.send_paper_reminders)
                out = StringIO()
                call_command('maventa', 'paper-reminders', force=True, stdout=out)
                self.assertIn('PAPER REMINDERS NOT SENT', out.getvalue())
                self.assertIn('MAVENTA_MASS_PRINT_URL', out.getvalue())
                self.assertEqual(maventa.retry_unsent(), [])
                self.assertEqual(maventa.update_statuses(), [])
                self.client.login(username='admin', password='dhtn')
                response = self.client.get('/membership/bills/print_reminders/')
                self.assertNotContains(response, 'sendletters')
                self.client.post('/membership/bills/print_reminders/', {'sendletters': '1', 'old_payments_ok': '1'})
            self.assertEqual(len(m.request_history), sent)
            self.assertFalse(other_cycle.bill_set.filter(type=BILL_PAPER).exists())
            # With the address back the waiting letter goes
            mock_letters(m)
            self.assertEqual(maventa.retry_unsent(), [waiting])
        waiting.refresh_from_db()
        self.assertEqual(waiting.letter_id, LETTER_ID)

    def test_check_tells_when_letters_are_not_in_use(self):
        with self.settings(MAVENTA_MASS_PRINT_URL=''), requests_mock.Mocker() as m:
            mock_login(m)
            m.get(API + '/oauth2/current', json={'company': {'name': 'Kapsi'}})
            m.get(API + '/v1/company/authorization', json={})
            m.get(API + '/v1/company/profiles', json=[])
            out = StringIO()
            call_command('maventa', 'check', stdout=out)
        self.assertIn('Printing service: not in use', out.getvalue())

    def test_check_tries_the_printing_service_too(self):
        with requests_mock.Mocker() as m:
            mock_login(m)
            m.get(API + '/oauth2/current', json={'company': {'name': 'Kapsi'}})
            m.get(API + '/v1/company/authorization', json={})
            m.get(API + '/v1/company/profiles', json=[])
            m.get(LETTERS + '/file_status/' + maventa.NO_LETTER, status_code=404, text='File not found')
            out = StringIO()
            call_command('maventa', 'check', stdout=out)
            self.assertIn('Logged in to the printing service', out.getvalue())
            # The keys are right but the account of the service is not opened
            m.get(LETTERS + '/file_status/' + maventa.NO_LETTER, status_code=401, text='Authorization Required')
            with self.assertRaises(CommandError) as raised:
                call_command('maventa', 'check', stdout=StringIO())
            self.assertIn('account', str(raised.exception))

    def test_reminder_with_a_bad_address_is_reported_and_others_go(self):
        bad, bad_cycle = self.paper_reminder_member(country='Narnia')
        good, good_cycle = self.paper_reminder_member()
        with requests_mock.Mocker() as m:
            upload = mock_letters(m)
            results = dict(maventa.send_paper_reminders())
        self.assertEqual(upload.call_count, 1)
        self.assertEqual(results[bad_cycle].status, DELIVERY_NEW)
        self.assertIn('address', results[bad_cycle].message)
        self.assertEqual(results[good_cycle].status, DELIVERY_PENDING)

    def test_letter_with_too_long_address_is_skipped_and_still_listed(self):
        """No letter, now or later, but the member is on the list of unpaid
        paper reminders like one whose letter was sent"""
        member, cycle = self.paper_reminder_member()
        contact = member.primary_contact()
        contact.first_name, contact.last_name = 'Maximilian-Alexander', 'von Wolkenstein-Trostburg'
        contact.save()
        set_address(member, street='c/o Asianajotoimisto Lehtonen & Kumpp.\nPohjoinen Makasiinikatu 11 B 27\nPL 12345')
        sent_member, sent_cycle = self.paper_reminder_member()
        with requests_mock.Mocker() as m:
            upload = mock_letters(m)
            results = dict(maventa.send_paper_reminders())
            self.assertEqual(upload.call_count, 1)
            self.assertEqual(results[sent_cycle].status, DELIVERY_PENDING)
            self.assertEqual(results[cycle].status, DELIVERY_FAILED)
            self.assertIn('too long', results[cycle].message)
            self.assertIn('6 lines', results[cycle].message)
            # Recorded as a paper reminder, so it is not tried at the next run
            self.assertEqual(results[cycle].bill.type, BILL_PAPER)
            self.assertEqual(maventa.send_paper_reminders(), [])
            # Shortening the address afterwards sends nothing by itself
            set_address(member, street='Pohjoinen Makasiinikatu 11 B 27')
            maventa.retry_unsent()
            self.assertEqual(upload.call_count, 1)
        # Both come to the list when the reminder has been unpaid for two weeks
        self.assertEqual(Membership.paper_reminder_sent_unpaid_after().count(), 0)
        Bill.objects.filter(type=BILL_PAPER).update(due_date=datetime.now() - timedelta(days=15))
        listed = set(Membership.paper_reminder_sent_unpaid_after())
        self.assertEqual(listed, {member, sent_member})
        self.client.login(username='admin', password='dhtn')
        response = self.client.get(reverse('unpaid_paper_reminded_memberships'))
        self.assertContains(response, member.name())
        self.assertContains(response, sent_member.name())

    def test_letter_is_not_sent_with_another_print_layout(self):
        member, cycle = self.paper_reminder_member()
        with self.settings(PDF_PRINT_LAYOUT='postita'), requests_mock.Mocker() as m:
            upload = mock_letters(m)
            results = dict(maventa.send_paper_reminders())
        self.assertEqual(upload.call_count, 0)
        self.assertIn('ipost-jys', results[cycle].message)


@override_settings(**MAVENTA_SETTINGS)
class EinvoicePageTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.member = approved_member()
        self.client.login(username='admin', password='dhtn')

    def waiting(self, **arguments):
        arguments.setdefault('name', 'Joku Muu')
        return maventa.handle_receiver_info('m%d' % EinvoiceNotification.objects.count(),
                                            receiver_info(self.member, **arguments))

    def test_page_lists_what_waits(self):
        self.waiting()
        response = self.client.get('/membership/bills/einvoices/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Joku Muu')
        # Only a list: the decision is made on the notification's own page
        self.assertNotContains(response, 'value="approve"')
        notification = EinvoiceNotification.objects.get()
        url = '/membership/bills/einvoices/notification/%d/' % notification.id
        self.assertContains(response, url)
        response = self.client.get(url)
        self.assertContains(response, 'value="approve"')
        self.assertContains(response, 'value="%d.%d.%d"' % (notification.remove_after.day,
                                                           notification.remove_after.month,
                                                           notification.remove_after.year))
        self.assertNotContains(response, 'type="date"')

    def decide(self, notification, **data):
        day = notification.remove_after
        data.setdefault('remove_after', '%d.%d.%d' % (day.day, day.month, day.year))
        notification.refresh_from_db()
        data.setdefault('member', notification.membership_id or '')
        return self.client.post('/membership/bills/einvoices/notification/%d/' % notification.id, data)

    def invoicing_form(self, member, **data):
        base = {'channel': 'E', 'einvoice_address': '', 'einvoice_operator': ''}
        base.update(data)
        return self.client.post('/membership/memberships/invoicing/%d/' % member.id, base)

    def test_administrator_can_not_give_a_person_an_einvoice_address(self):
        self.invoicing_form(self.member, channel='I', einvoice_address='FI4941452835555555',
                            einvoice_operator='SBANFIHH')
        self.assertFalse(InvoicingDetails.objects.filter(membership=self.member, channel='I').exists())
        # Not saved quietly either, with the channel left as email
        self.invoicing_form(self.member, einvoice_address='FI4941452835555555', einvoice_operator='SBANFIHH')
        self.assertEqual(InvoicingDetails.objects.get(membership=self.member).einvoice_address, '')

    def test_administrator_can_not_change_a_persons_einvoice_address_but_can_end_it(self):
        maventa.handle_receiver_info('ok', receiver_info(self.member))
        self.invoicing_form(self.member, channel='I', einvoice_address='FI2112345600000785',
                            einvoice_operator='NDEAFIHH')
        details = InvoicingDetails.objects.get(membership=self.member)
        self.assertEqual((details.channel, details.einvoice_address, details.einvoice_operator),
                         ('I', 'FI4941452835555555', 'SBANFIHH'))
        self.invoicing_form(self.member, channel='E')
        details.refresh_from_db()
        self.assertEqual((details.channel, details.einvoice_address, details.einvoice_operator), ('E', '', ''))
        self.assertIsNotNone(details.cancelled_on)
        # And not back on without a new order in the bank
        self.invoicing_form(self.member, channel='I')
        details.refresh_from_db()
        self.assertEqual(details.channel, 'E')

    def test_organizations_address_is_still_typed_by_an_administrator(self):
        organization = approved_member('O')
        self.invoicing_form(organization, channel='I', einvoice_address='003712345678',
                            einvoice_operator='BAWCFI22')
        self.assertEqual(InvoicingDetails.objects.get(membership=organization).channel, 'I')

    def test_pages_open(self):
        for page in ('', 'failures/', 'paused/', 'handled/', 'sent/', 'changes/', 'statistics/'):
            response = self.client.get('/membership/bills/einvoices/' + page)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'class="step-links"')

    def test_paused_organizations_are_listed_apart_from_persons(self):
        organization = approved_member('O')
        einvoice_details(organization, einvoice_paused_on=datetime.now().date(), einvoice_paused_reason='x')
        einvoice_details(self.member, address='FI4941452835555555', operator='SBANFIHH',
                         einvoice_paused_on=datetime.now().date(), einvoice_paused_reason='y')
        response = self.client.get('/membership/bills/einvoices/paused/')
        self.assertEqual([d.membership for d in response.context['paused_organizations']], [organization])
        self.assertEqual([d.membership for d in response.context['paused_persons']], [self.member])

    def test_lists_show_a_persons_einvoice_address_shortened(self):
        today = datetime.now().date()
        organization = approved_member('O')
        einvoice_details(organization, einvoice_paused_on=today,
                         einvoice_paused_reason='Bill 1 not delivered to 003712345678: Unknown operator')
        einvoice_details(self.member, address='FI4941452835555555', operator='SBANFIHH', einvoice_paused_on=today,
                         einvoice_paused_reason='Bill 2 not delivered to FI4941452835555555: Agreement closed')
        response = self.client.get('/membership/bills/einvoices/paused/')
        # It comes from the payer's bank and can't be checked or corrected by us
        self.assertNotContains(response, 'FI4941452835555555')
        self.assertContains(response, 'FI***5555 SBANFIHH')
        self.assertContains(response, 'not delivered to FI***5555: Agreement closed')
        # The address of an organization is typed by us: shown whole
        self.assertContains(response, '003712345678 BAWCFI22')
        self.assertContains(response, 'not delivered to 003712345678: Unknown operator')

        # Also an earlier address of the person in a message of the operator
        BillDelivery.objects.create(bill=first_bill(self.member), route=DELIVERY_EINVOICE, status=DELIVERY_FAILED,
                                    sent=datetime.now(), failed=datetime.now(),
                                    destination='FI2112345600000785 NDEAFIHH',
                                    message='Receiver not found: FI2112345600000785')
        BillDelivery.objects.create(bill=first_bill(organization), route=DELIVERY_EINVOICE,
                                    destination='003712345678 BAWCFI22')
        response = self.client.get('/membership/bills/einvoices/failures/')
        self.assertContains(response, 'Receiver not found: FI***0785')
        self.assertNotContains(response, 'FI2112345600000785')
        response = self.client.get('/membership/bills/einvoices/sent/')
        self.assertContains(response, 'FI***0785 NDEAFIHH')
        self.assertNotContains(response, 'FI2112345600000785')
        self.assertContains(response, '003712345678 BAWCFI22')

        # The member's own page shows it whole
        response = self.client.get('/membership/memberships/invoicing/%d/' % self.member.id)
        self.assertContains(response, 'FI4941452835555555')

    def test_approving_needs_a_comment_and_starts_einvoicing(self):
        notification = self.waiting()
        mail.outbox.clear()
        self.decide(notification, decision='approve', comment=' ')
        notification.refresh_from_db()
        self.assertEqual(notification.state, NOTIFICATION_WAITING)
        self.assertFalse(InvoicingDetails.objects.filter(membership=self.member).exists())

        self.decide(notification, decision='approve', comment='Vanhempi maksaa, varmistettu puhelimitse')
        notification.refresh_from_db()
        self.assertEqual(notification.state, NOTIFICATION_APPROVED)
        self.assertIn('Vanhempi', notification.comment)
        details = InvoicingDetails.objects.get(membership=self.member)
        self.assertEqual(details.channel, INVOICING_CHANNEL_EINVOICE)
        self.assertEqual(details.einvoice_address, 'FI4941452835555555')
        # The member is told at the address on file
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.member.billing_email()])
        self.assertTrue(notification.logs.exists())

    def test_unknown_member_can_only_be_dismissed(self):
        notification = self.waiting(identifier='999999')
        self.assertFalse(notification.can_be_approved())
        self.decide(notification, decision='approve', comment='x')
        notification.refresh_from_db()
        self.assertEqual(notification.state, NOTIFICATION_UNMATCHED)
        self.decide(notification, decision='dismiss')
        notification.refresh_from_db()
        self.assertEqual(notification.state, NOTIFICATION_DISMISSED)

    def test_notifications_that_started_nothing_are_removed_in_time(self):
        waiting = self.waiting()
        self.assertEqual(waiting.remove_after,
                         datetime.now().date() + timedelta(days=settings.EINVOICE_NOTIFICATION_KEEP_DAYS))
        accepted = maventa.handle_receiver_info('ok', receiver_info(self.member))
        self.assertEqual(maventa.remove_old_notifications(), (0, 0))
        past = datetime.now().date() - timedelta(days=1)
        EinvoiceNotification.objects.update(remove_after=past)
        self.assertEqual(maventa.remove_old_notifications(), (1, 0))
        # The accepted one is the record of the agreement in use, kept whole
        accepted.refresh_from_db()
        self.assertEqual(list(EinvoiceNotification.objects.all()), [accepted])
        self.assertTrue(accepted.payer_name and accepted.einvoice_address and accepted.content)

    def test_ended_agreement_keeps_only_the_fact_that_it_was_there(self):
        accepted = maventa.handle_receiver_info('ok', receiver_info(self.member))
        maventa.handle_receiver_info('end', receiver_info(self.member, action='DELETE'))
        self.assertEqual(maventa.remove_old_notifications(), (0, 1))
        accepted.refresh_from_db()
        self.assertEqual(accepted.state, NOTIFICATION_MATCHED)
        self.assertEqual(accepted.membership, self.member)
        self.assertEqual((accepted.payer_name, accepted.einvoice_address, accepted.content), ('', '', ''))
        self.assertEqual(maventa.remove_old_notifications(), (0, 0))

    def test_new_bank_empties_the_notification_of_the_old_one(self):
        old = maventa.handle_receiver_info('a', receiver_info(self.member))
        new = maventa.handle_receiver_info('b', receiver_info(self.member, address='FI2112345600000785'))
        self.assertEqual(maventa.remove_old_notifications(), (0, 1))
        old.refresh_from_db()
        new.refresh_from_db()
        self.assertFalse(old.has_payer_details())
        self.assertTrue(new.has_payer_details())

    def test_everything_about_a_deleted_member_is_removed(self):
        maventa.handle_receiver_info('ok', receiver_info(self.member))
        self.waiting()
        Membership.objects.filter(id=self.member.id).update(status='D')
        self.assertEqual(maventa.remove_old_notifications(), (2, 0))
        self.assertFalse(EinvoiceNotification.objects.exists())

    def test_changes_are_counted_on_the_page(self):
        maventa.handle_receiver_info('ok', receiver_info(self.member))
        maventa.handle_receiver_info('end', receiver_info(self.member, action='DELETE'))
        self.assertEqual(sorted(InvoicingEvent.objects.values_list('event', flat=True)), ['E', 'N'])
        response = self.client.get('/membership/bills/einvoices/statistics/')
        counts = dict(response.context['event_rows'])[datetime.now().strftime('%Y-%m')]
        self.assertEqual([count for count, change in counts].count(1), 2)
        response = self.client.get('/membership/bills/einvoices/changes/')
        self.assertEqual(len(response.context['object_list']), 2)

    def test_daily_run_warns_when_things_look_broken(self):
        for count in range(2):
            BillDelivery.objects.create(bill=first_bill(self.member), route=DELIVERY_EINVOICE,
                                        status=DELIVERY_FAILED, failed=datetime.now())
        with override_settings(EINVOICE_FAILURE_ALERT_COUNT=2, EINVOICE_NOTIFICATION_ALERT_DAYS=30,
                               EINVOICE_ORDERING_OPEN=True), requests_mock.Mocker() as m:
            mock_login(m)
            m.get(API + '/v1/fi_bank_messages/ri_messages', json=[])
            out = StringIO()
            call_command('maventa', 'daily', stdout=out)
        self.assertIn('MANY E-INVOICES UNDELIVERED: 2', out.getvalue())
        self.assertIn('NO RECEPTION NOTIFICATIONS in 30 days', out.getvalue())
        self.assertNotIn('TRIAL', out.getvalue())

    def test_daily_run_says_that_a_trial_is_on(self):
        for ordering_open in (False, True):
            with override_settings(EINVOICE_TRIAL_MEMBERS=[self.member.id], EINVOICE_ORDERING_OPEN=ordering_open), \
                    requests_mock.Mocker() as m:
                mock_login(m)
                m.get(API + '/v1/fi_bank_messages/ri_messages', json=[])
                out = StringIO()
                call_command('maventa', 'daily', stdout=out)
            self.assertIn('only for members %d;' % self.member.id, out.getvalue())
            # Telling members to order while their orders are held is a mistake
            self.assertEqual('TRIAL AND EINVOICE_ORDERING_OPEN ARE BOTH ON' in out.getvalue(), ordering_open)

    def test_removal_date_can_be_changed_for_one_notification(self):
        notification = self.waiting()
        self.decide(notification, remove_after='31.12.2027')
        notification.refresh_from_db()
        self.assertEqual(notification.state, NOTIFICATION_WAITING)
        notification.refresh_from_db()
        self.assertEqual(notification.remove_after.isoformat(), '2027-12-31')
        self.decide(notification, remove_after='huomenna')
        notification.refresh_from_db()
        self.assertEqual(notification.remove_after.isoformat(), '2027-12-31')

    def test_pause_can_not_be_ended_from_the_page(self):
        details = einvoice_details(self.member, address='FI4941452835555555', operator='SBANFIHH',
                                   einvoice_paused_on=datetime.now().date(), einvoice_paused_reason='x')
        response = self.client.get('/membership/bills/einvoices/paused/')
        self.assertNotContains(response, 'name="id"')
        self.client.post('/membership/bills/einvoices/paused/', {'id': details.id})
        details.refresh_from_db()
        self.assertIsNotNone(details.einvoice_paused_on)

    def test_pause_is_not_typed_and_ends_when_an_organization_address_is_corrected(self):
        organization = approved_member('O')
        today = datetime.now().date()
        details = einvoice_details(organization, einvoice_paused_on=today, einvoice_paused_reason='Unknown receiver')
        response = self.client.get('/membership/memberships/invoicing/%d/' % organization.id)
        self.assertTrue(response.context['form'].fields['einvoice_paused_on'].disabled)
        self.assertTrue(response.context['form'].fields['einvoice_paused_reason'].disabled)
        same = {'channel': 'I', 'einvoice_address': '003712345678', 'einvoice_operator': 'BAWCFI22'}
        # Emptying the date does nothing, and saving without a correction keeps the pause
        self.invoicing_form(organization, einvoice_paused_on='', einvoice_paused_reason='', **same)
        details.refresh_from_db()
        self.assertEqual(details.einvoice_paused_on, today)
        self.assertEqual(details.einvoice_paused_reason, 'Unknown receiver')
        # A pause can not be set by hand either
        other = approved_member('O')
        einvoice_details(other)
        self.invoicing_form(other, einvoice_paused_on=today.strftime('%d.%m.%Y'), einvoice_paused_reason='x', **same)
        self.assertIsNone(InvoicingDetails.objects.get(membership=other).einvoice_paused_on)
        # Correcting the address ends the pause
        self.invoicing_form(organization, **dict(same, einvoice_address='003787654321'))
        details.refresh_from_db()
        self.assertEqual(details.einvoice_address, '003787654321')
        self.assertIsNone(details.einvoice_paused_on)
        self.assertEqual(details.einvoice_paused_reason, '')
        self.assertTrue(InvoicingEvent.objects.filter(membership=organization, event='R').exists())

    def test_statistics_count_bills_per_month_with_the_change(self):
        organization = approved_member('O')
        einvoice_details(organization)
        this_month = datetime.now().replace(day=1, hour=12)
        last_month = (this_month - timedelta(days=1)).replace(day=1)
        def delivery(member, when):
            cycle = BillingCycle.objects.create(membership=member, start=when)
            bill = Bill.objects.create(billingcycle=cycle)
            return BillDelivery.objects.create(bill=bill, route=DELIVERY_EINVOICE, sent=when)
        first = delivery(organization, last_month)
        delivery(organization, this_month)
        delivery(organization, this_month)
        delivery(self.member, this_month)
        # The same bill sent again is not a new bill
        BillDelivery.objects.create(bill=first.bill, route=DELIVERY_EINVOICE, sent=this_month)
        response = self.client.get('/membership/bills/einvoices/statistics/')
        rows = dict(response.context['sent_rows'])
        self.assertEqual(rows[this_month.strftime('%Y-%m')], [(2, 1), (1, 1), (0, 0)])
        self.assertEqual(rows[last_month.strftime('%Y-%m')][0][0], 1)
        self.assertEqual(response.context['b2b_now'], 1)
        self.assertContains(response, '(+1)')

    def test_member_of_a_notification_can_be_corrected(self):
        notification = maventa.handle_receiver_info('typo', receiver_info(self.member, identifier=999999))
        self.assertEqual(notification.state, NOTIFICATION_UNMATCHED)
        # Not to an organization or to a number nobody has
        self.decide(notification, member=approved_member('O').id)
        self.decide(notification, member=888888)
        notification.refresh_from_db()
        self.assertIsNone(notification.membership)
        self.decide(notification, member=self.member.id)
        notification.refresh_from_db()
        self.assertEqual(notification.membership, self.member)
        # Nothing starts from the correction: it waits for the decision
        self.assertEqual(notification.state, NOTIFICATION_WAITING)
        self.assertFalse(InvoicingDetails.objects.filter(membership=self.member).exists())
        self.assertTrue(notification.can_be_approved())
        self.decide(notification, member='')
        notification.refresh_from_db()
        self.assertEqual(notification.state, NOTIFICATION_UNMATCHED)

    def test_validity_dates_are_kept_by_the_system(self):
        organization = approved_member('O')
        today = datetime.now().date()
        on = {'channel': 'I', 'einvoice_address': '003712345678', 'einvoice_operator': 'BAWCFI22'}
        # Typed dates are ignored
        self.invoicing_form(organization, active_since='1.1.2020', cancelled_on='2.1.2020', **on)
        details = InvoicingDetails.objects.get(membership=organization)
        self.assertEqual(details.active_since, today)
        self.assertIsNone(details.cancelled_on)
        self.invoicing_form(organization, channel='E')
        details.refresh_from_db()
        self.assertEqual(details.active_since, today)
        self.assertEqual(details.cancelled_on, today)
        self.invoicing_form(organization, **on)
        details.refresh_from_db()
        self.assertIsNone(details.cancelled_on)

    def test_usual_payment_term_is_shown_on_the_form(self):
        with override_settings(BILL_DAYS_TO_DUE=21):
            response = self.client.get('/membership/memberships/invoicing/%d/' % self.member.id)
        self.assertContains(response, 'placeholder="21"')
        self.assertIn('21', str(response.context['form'].fields['payment_term_days'].help_text))

    def test_log_pages_are_paged(self):
        bill = first_bill(self.member)
        for i in range(settings.ENTRIES_PER_PAGE + 1):
            BillDelivery.objects.create(bill=bill, route=DELIVERY_EINVOICE)
        response = self.client.get('/membership/bills/einvoices/sent/')
        self.assertEqual(len(response.context['object_list']), settings.ENTRIES_PER_PAGE)
        self.assertContains(response, '?page=2')
        response = self.client.get('/membership/bills/einvoices/sent/?page=2')
        self.assertEqual(len(response.context['object_list']), 1)

    def test_failed_bill_is_sent_again_from_the_page(self):
        einvoice_details(self.member, address='FI4941452835555555', operator='SBANFIHH')
        bill = first_bill(self.member)
        failed = BillDelivery.objects.create(bill=bill, route=DELIVERY_EINVOICE, status=DELIVERY_FAILED,
                                             sent=datetime.now(), failed=datetime.now(), message='Unknown receiver')
        response = self.client.get('/membership/bills/einvoices/failures/')
        self.assertContains(response, 'Unknown receiver')
        with requests_mock.Mocker() as m:
            mock_login(m)
            m.post(API + '/v1/invoices', status_code=201, json={'id': 'x', 'status': 'PENDING'})
            self.client.post('/membership/bills/einvoices/failures/', {'id': failed.id})
        self.assertEqual(BillDelivery.objects.filter(bill=bill).count(), 2)
        self.assertEqual(maventa.open_failures(), [])

    def test_member_pages_show_deliveries_and_notifications(self):
        self.waiting()
        bill = first_bill(self.member)
        BillDelivery.objects.create(bill=bill, route=DELIVERY_EINVOICE, status=DELIVERY_FAILED,
                                    message='Unknown receiver')
        response = self.client.get('/membership/memberships/invoicing/%d/' % self.member.id)
        self.assertContains(response, 'Joku Muu')
        self.assertContains(response, 'Unknown receiver')
        # An e-invoice is not shown as an email bill
        Bill.objects.filter(id=bill.id).update(type='I')
        response = self.client.get('/membership/bills/edit/%d/' % bill.id)
        self.assertContains(response, '<option value="I" selected>Verkkolasku</option>')
        response = self.client.get('/membership/memberships/edit/%d/' % self.member.id)
        self.assertContains(response, '<span title="Verkkolasku">')
        self.assertContains(response, 'Unknown receiver')

    def test_saving_invoicing_details_keeps_the_offer_date(self):
        details = einvoice_details(self.member, address='FI4941452835555555', operator='SBANFIHH')
        InvoicingDetails.objects.filter(id=details.id).update(einvoice_offer_sent=datetime.now().date())
        self.client.post('/membership/memberships/invoicing/%d/' % self.member.id,
                         {'channel': INVOICING_CHANNEL_EMAIL, 'einvoice_address': 'FI4941452835555555',
                          'einvoice_operator': 'SBANFIHH'})
        details.refresh_from_db()
        self.assertEqual(details.channel, INVOICING_CHANNEL_EMAIL)
        self.assertIsNotNone(details.einvoice_offer_sent)


@override_settings(**MAVENTA_SETTINGS)
class PaperReminderPageTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.member = approved_member()
        set_address(self.member)
        self.cycle = BillingCycle(membership=self.member, start=datetime.now() - timedelta(days=90))
        self.cycle.save()
        for count in range(3):
            Bill(billingcycle=self.cycle, reminder_count=count,
                 due_date=datetime.now() - timedelta(days=60 - count * 20)).save()
        Bill.objects.filter(billingcycle=self.cycle).update(created=datetime.now() - timedelta(days=8))
        mail.outbox.clear()
        self.client.login(username='admin', password='dhtn')

    def payment(self, days_ago):
        Payment.objects.create(payment_day=datetime.now() - timedelta(days=days_ago), amount=Decimal('1.00'),
                               type='x', payer_name='x', transaction_id='t%d' % Payment.objects.count())

    def mock_letters(self, m):
        mock_login(m)
        return mock_letters(m)

    def test_button_refuses_when_payments_are_old_unless_told_otherwise(self):
        self.payment(days_ago=10)
        with requests_mock.Mocker() as m:
            upload = self.mock_letters(m)
            response = self.client.post('/membership/bills/print_reminders/', {'sendletters': '1'})
            self.assertEqual(upload.call_count, 0)
            self.assertContains(response, 'old_payments_ok')
            self.client.post('/membership/bills/print_reminders/', {'sendletters': '1', 'old_payments_ok': '1'})
            self.assertEqual(upload.call_count, 1)
        self.assertTrue(self.cycle.bill_set.filter(type=BILL_PAPER).exists())

    def test_button_sends_when_payments_are_fresh(self):
        self.payment(days_ago=1)
        with requests_mock.Mocker() as m:
            upload = self.mock_letters(m)
            self.client.post('/membership/bills/print_reminders/', {'sendletters': '1'})
            self.assertEqual(upload.call_count, 1)

    def daily(self, m):
        m.get(API + '/v1/fi_bank_messages/ri_messages', json=[])
        out = StringIO()
        call_command('maventa', 'daily', stdout=out)
        return out.getvalue()

    def test_command_sends_letters_only_when_payments_are_fresh(self):
        self.payment(days_ago=10)
        with requests_mock.Mocker() as m:
            upload = self.mock_letters(m)
            out = StringIO()
            call_command('maventa', 'paper-reminders', stdout=out)
            self.assertIn('PAPER REMINDERS NOT SENT', out.getvalue())
            self.assertEqual(upload.call_count, 0)
            self.payment(days_ago=0)
            call_command('maventa', 'paper-reminders', stdout=StringIO())
            self.assertEqual(upload.call_count, 1)
            # Not a second letter on the next run
            call_command('maventa', 'paper-reminders', stdout=StringIO())
            self.assertEqual(upload.call_count, 1)

    def test_letter_waits_a_week_after_the_second_reminder(self):
        self.payment(days_ago=0)
        Bill.objects.filter(billingcycle=self.cycle).update(created=datetime.now() - timedelta(days=6))
        self.assertEqual(maventa.paper_reminders_due(), ([], [self.cycle]))
        with requests_mock.Mocker() as m:
            upload = self.mock_letters(m)
            response = self.client.post('/membership/bills/print_reminders/', {'sendletters': '1'})
            self.assertEqual(upload.call_count, 0)
        Bill.objects.filter(billingcycle=self.cycle).update(created=datetime.now() - timedelta(days=7))
        self.assertEqual(maventa.paper_reminders_due(), ([self.cycle], []))

    def test_two_notices_are_not_enough_for_a_letter(self):
        self.cycle.bill_set.order_by('-id').first().delete()
        self.assertEqual(BillingCycle.create_paper_reminder_list(), [])


@override_settings(**MAVENTA_SETTINGS)
class EinvoiceInstructionsTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def member_billed_soon(self, type='P', days=20):
        member = approved_member(type)
        # The next bill is made on the first day of the month the cycle ends in
        target = datetime.now() + timedelta(days=days)
        end = target.replace(day=1) + timedelta(days=5)
        cycle = BillingCycle(membership=member, start=end - timedelta(days=365), end=end)
        cycle.save()
        mail.outbox.clear()
        return member

    def bill_day_in_window(self, days=20):
        target = datetime.now() + timedelta(days=days)
        return 0 < (target.date().replace(day=1) - datetime.now().date()).days <= 30

    def test_member_is_told_once_a_month_before_the_bill(self):
        days = 20 if self.bill_day_in_window(20) else 35
        member = self.member_billed_soon(days=days)
        organization = self.member_billed_soon('O', days=days)
        on_einvoice = self.member_billed_soon(days=days)
        einvoice_details(on_einvoice, address='FI4941452835555555', operator='SBANFIHH')
        later = self.member_billed_soon(days=200)
        with override_settings(EINVOICE_ORDERING_OPEN=True, EINVOICE_OFFER_DAYS=30):
            # Somebody who joined when ordering was open read it in the first email
            self.member_billed_soon(days=days)
            self.assertEqual(maventa.send_einvoice_offers(dry_run=True), [member])
            self.assertEqual(len(mail.outbox), 0)
            self.assertEqual(maventa.send_einvoice_offers(), [member])
            self.assertEqual(len(mail.outbox), 1)
            self.assertEqual(mail.outbox[0].to, [member.billing_email()])
            self.assertIn('jäsennumerosi: %d' % member.id, mail.outbox[0].body)
            self.assertEqual(mail.outbox[0].bcc, [])
            # Never a second time
            self.assertEqual(maventa.send_einvoice_offers(), [])
            self.assertEqual(len(mail.outbox), 1)
        self.assertIsNotNone(InvoicingDetails.objects.get(membership=member).einvoice_offer_sent)
        self.assertFalse(InvoicingDetails.objects.filter(membership=later).exists())

    def test_billing_gets_a_copy_of_the_offer(self):
        days = 20 if self.bill_day_in_window(20) else 35
        member = self.member_billed_soon(days=days)
        with override_settings(EINVOICE_ORDERING_OPEN=True, EINVOICE_OFFER_DAYS=30,
                               BILLING_CC_EMAIL='laskutus-kopio@example.com'):
            self.assertEqual(maventa.send_einvoice_offers(), [member])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [member.billing_email()])
        self.assertEqual(mail.outbox[0].bcc, ['laskutus-kopio@example.com'])
        self.assertEqual(mail.outbox[0].extra_headers['CC'], 'laskutus-kopio@example.com')

    def test_leaving_members_are_not_told(self):
        user = User.objects.get(id=1)
        days = 20 if self.bill_day_in_window(20) else 35
        staying = self.member_billed_soon(days=days)
        requested = self.member_billed_soon(days=days)
        requested.request_dissociation(user)
        scheduled = self.member_billed_soon(days=days)
        Membership.objects.filter(id=scheduled.id).update(
            status='S', dissociation_requested=datetime.now(),
            dissociation_pending_until=datetime.now() + timedelta(days=60))
        dissociated = self.member_billed_soon(days=days)
        Membership.objects.filter(id=dissociated.id).update(status='I', dissociated=datetime.now())
        organization = approved_member('O')
        organization.request_dissociation(user)
        mail.outbox.clear()
        flat = lambda text: ' '.join(text.split())
        with override_settings(EINVOICE_ORDERING_OPEN=True, EINVOICE_OFFER_DAYS=30,
                               EINVOICE_ORGANIZATION_OFFER=True):
            # Somebody who joined when ordering was open read it in the first email
            self.member_billed_soon(days=days)
            self.assertEqual(maventa.send_einvoice_offers(dry_run=True), [staying])
            self.assertEqual(maventa.send_einvoice_offers(), [staying])
            self.assertEqual([message.to for message in mail.outbox], [[staying.billing_email()]])
            for member in (requested, scheduled, dissociated, organization):
                member = Membership.objects.get(id=member.id)
                self.assertFalse(member.can_order_einvoice())
                self.assertIsNone(member.einvoice_info())
                self.assertFalse(InvoicingDetails.objects.filter(membership=member,
                                                                 einvoice_offer_sent__isnull=False).exists())
            self.assertTrue(Membership.objects.get(id=scheduled.id).dissociation_pending())
            # Neither a bill nor a reminder of a leaving member tells how to order
            cycle = requested.billingcycle_set.latest('start')
            for bill in (Bill.objects.create(billingcycle=cycle),
                         Bill.objects.create(billingcycle=cycle, reminder_count=1)):
                for text in (bill.render_as_text(), bill.render_as_html()):
                    self.assertNotIn('E-lasku', text)
                    self.assertNotIn('verkkopankissasi', flat(text))
            # Cancelling the request brings the information back
            requested.cancel_dissociation_request(user)
            self.assertIsNotNone(Membership.objects.get(id=requested.id).einvoice_info())

    def test_nobody_is_told_unless_switched_on(self):
        self.member_billed_soon(days=20 if self.bill_day_in_window(20) else 35)
        with override_settings(EINVOICE_ORDERING_OPEN=True):
            self.assertEqual(maventa.send_einvoice_offers(), [])
        with override_settings(EINVOICE_ORDERING_OPEN=False, EINVOICE_OFFER_DAYS=30):
            self.assertEqual(maventa.send_einvoice_offers(), [])

    def test_email_bill_tells_how_to_order_when_ordering_is_open(self):
        member = approved_member()
        organization = approved_member('O')
        flat = lambda text: ' '.join(text.split())
        self.assertNotIn('E-lasku', first_bill(member).render_as_text())
        with override_settings(EINVOICE_ORDERING_OPEN=True):
            bill = first_bill(member)
            for text in (bill.render_as_text(), bill.render_as_html()):
                self.assertIn('anna jäsennumerosi %d.' % member.id, flat(text))
            # An organization is not told to order in an online bank, and it
            # is asked for its e-invoice address only when that is switched on
            text = flat(first_bill(organization).render_as_text())
            self.assertNotIn('verkkopankissasi', text)
            self.assertNotIn('Verkkolasku', text)
            self.assertIsNone(organization.einvoice_info())
            with override_settings(EINVOICE_ORGANIZATION_OFFER=True):
                self.assertIn('Ilmoita verkkolaskuosoitteenne', flat(first_bill(organization).render_as_text()))
                with override_settings(MAVENTA_ENABLED=False):
                    self.assertIsNone(organization.einvoice_info())
            # Somebody who already gets e-invoices is not told to order them
            einvoice_details(member, address='FI4941452835555555', operator='SBANFIHH')
            self.assertNotIn('E-lasku', first_bill(member).render_as_text())

    def test_reminders_tell_it_too(self):
        member = approved_member()
        cycle = BillingCycle(membership=member, start=datetime.now())
        cycle.save()
        reminder = Bill(billingcycle=cycle, reminder_count=1)
        reminder.save()
        flat = lambda text: ' '.join(text.split())
        with override_settings(EINVOICE_ORDERING_OPEN=True):
            for text in (reminder.render_as_text(), reminder.render_as_html()):
                self.assertIn('anna jäsennumerosi %d.' % member.id, flat(text))
            buffer = io.BytesIO()
            maventa.create_reminder_pdf([cycle], buffer, payments=Payment)
        self.assertTrue(buffer.getvalue().startswith(b'%PDF'))

    def test_paper_reminder_tells_how_the_first_bill_was_sent(self):
        member = approved_member()
        bill = first_bill(member)
        template = pdf.PDFReminder(io.BytesIO())
        template.addCycle(bill.billingcycle, payments=Payment)
        self.assertEqual(template.data['original_as_einvoice'], '')
        BillDelivery.objects.create(bill=bill, route=DELIVERY_EINVOICE, status=DELIVERY_DELIVERED)
        template = pdf.PDFReminder(io.BytesIO())
        template.addCycle(bill.billingcycle, payments=Payment)
        self.assertEqual(template.data['original_as_einvoice'], 'e-laskuna verkkopankkiin')
        # Replaced by an email bill: the member got it by email after all
        BillDelivery.objects.update(status=DELIVERY_REPLACED)
        template = pdf.PDFReminder(io.BytesIO())
        template.addCycle(bill.billingcycle, payments=Payment)
        self.assertEqual(template.data['original_as_einvoice'], '')

    def test_amounts_end_in_the_same_column(self):
        member = approved_member()
        bill = first_bill(member)
        lines = [line for line in bill.render_as_text().splitlines() if line.endswith(' euroa')]
        self.assertEqual(len(lines), 3)
        self.assertEqual({len(line) for line in lines}, {70})
        reminder = Bill(billingcycle=bill.billingcycle, reminder_count=1)
        reminder.save()
        lines = [line for line in reminder.render_as_text().splitlines() if line.endswith(' euroa')]
        self.assertEqual({len(line) for line in lines}, {68})

    def test_email_bill_has_a_plain_html_version(self):
        member = approved_member()
        cycle = create_billingcycle(member)
        message = mail.outbox[-1]
        self.assertEqual(len(message.alternatives), 1)
        html, mimetype = message.alternatives[0]
        self.assertEqual(mimetype, 'text/html')
        self.assertIn(str(cycle.reference_number)[-4:], html)
        # Nothing a spam filter dislikes
        for unwanted in ('<img', '<script', '<form', '<iframe', 'http://', 'https://', 'display:none', '<a '):
            self.assertNotIn(unwanted, html)
        with override_settings(BILL_HTML_EMAIL=False):
            bill = Bill(billingcycle=cycle, reminder_count=1)
            bill.save()
            bill.send_as_email()
            self.assertEqual(mail.outbox[-1].alternatives, [])

    def test_preapproval_email_tells_how_to_order(self):
        user = User.objects.get(id=1)
        with override_settings(EINVOICE_ORDERING_OPEN=True):
            member = create_dummy_member('N')
            member.save()
            mail.outbox.clear()
            member.preapprove(user)
            self.assertIn('anna jäsennumerosi %d.' % member.id, mail.outbox[0].body)
            # A new member was told here and gets no separate notice later
            self.assertIsNotNone(InvoicingDetails.objects.get(membership=member).einvoice_offer_sent)
            organization = create_dummy_member('N', type='O')
            organization.save()
            mail.outbox.clear()
            organization.preapprove(user)
            self.assertNotIn('verkkopankissasi', mail.outbox[0].body)


@override_settings(**MAVENTA_SETTINGS)
class NothingStopsTheRunTest(TestCase):
    """One bill, one notification or one unreachable service must not stop
    the others, and nothing is sent twice."""
    fixtures = ['membership_fees.json', 'test_user.json']

    def refused_einvoice(self):
        member = approved_member('O')
        einvoice_details(member)
        bill = first_bill(member)
        with requests_mock.Mocker() as m:
            mock_login(m)
            m.post(API + '/v1/invoices', status_code=422, json={'error': 'bad address'})
            m.get(requests_mock.ANY, status_code=404, json={})
            delivery = maventa.send_bill(bill)
        self.assertIsNone(delivery.sent)
        return member, bill, delivery

    def test_bill_sent_again_by_hand_is_not_sent_a_second_time_by_the_retry(self):
        member, bill, first = self.refused_einvoice()
        with requests_mock.Mocker() as m:
            mock_login(m)
            upload = m.post(API + '/v1/invoices', status_code=201, json={'id': 'x', 'status': 'PENDING'})
            second = maventa.send_bill(bill)
            self.assertIsNotNone(second.sent)
            maventa.retry_unsent()
            maventa.retry_unsent()
            self.assertEqual(upload.call_count, 1)
        first.refresh_from_db()
        self.assertEqual(first.status, DELIVERY_FAILED)
        self.assertIn('sent again later', first.message)
        self.assertEqual(maventa.open_failures(), [])

    def test_cancelled_bill_is_not_sent_by_the_retry(self):
        from membership.models import CancelledBill
        member, bill, delivery = self.refused_einvoice()
        CancelledBill.objects.create(bill=bill)
        with requests_mock.Mocker() as m:
            mock_login(m)
            upload = m.post(API + '/v1/invoices', status_code=201, json={'id': 'x', 'status': 'PENDING'})
            maventa.retry_unsent()
            self.assertEqual(upload.call_count, 0)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DELIVERY_FAILED)
        self.assertIn('cancelled', delivery.message)

    def test_member_without_invoicing_details_does_not_stop_the_retry(self):
        member, bill, lost = self.refused_einvoice()
        InvoicingDetails.objects.filter(membership=member).delete()
        other_member, other_bill, other = self.refused_einvoice()
        with requests_mock.Mocker() as m:
            mock_login(m)
            upload = m.post(API + '/v1/invoices', status_code=201, json={'id': 'x', 'status': 'PENDING'})
            maventa.retry_unsent()
            self.assertEqual(upload.call_count, 1)
        lost.refresh_from_db()
        other.refresh_from_db()
        self.assertIsNone(lost.sent)
        self.assertIn('no invoicing details', lost.message)
        self.assertIsNotNone(other.sent)

    def test_unexpected_error_in_one_bill_does_not_stop_the_retry(self):
        member, bill, broken = self.refused_einvoice()
        other_member, other_bill, other = self.refused_einvoice()
        real = maventa._upload

        def upload(delivery, client):
            if delivery.pk == broken.pk:
                raise RuntimeError('something unforeseen')
            return real(delivery, client)

        with requests_mock.Mocker() as m, mock.patch.object(maventa, '_upload', side_effect=upload):
            mock_login(m)
            m.post(API + '/v1/invoices', status_code=201, json={'id': 'x', 'status': 'PENDING'})
            maventa.retry_unsent()
        broken.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(broken.message, 'something unforeseen')
        self.assertIsNotNone(other.sent)

    def test_copy_by_email_waits_until_the_einvoice_gets_through(self):
        member = approved_member()
        einvoice_details(member, address='FI4941452835555555', operator='NDEAFIHH', email_copy=True)
        with requests_mock.Mocker() as m:
            mock_login(m)
            m.post(API + '/v1/invoices', status_code=500, json={})
            m.get(requests_mock.ANY, status_code=404, json={})
            create_billingcycle(member)
        self.assertIsNone(BillDelivery.objects.get().sent)
        # Nothing tells the member about an e-invoice that does not exist
        self.assertEqual(len(mail.outbox), 0)
        with requests_mock.Mocker() as m:
            mock_login(m)
            m.post(API + '/v1/invoices', status_code=201, json={'id': 'x', 'status': 'PENDING'})
            maventa.retry_unsent()
        self.assertIsNotNone(BillDelivery.objects.get().sent)
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(mail.outbox[0].subject.startswith('Kopio: '))
        with requests_mock.Mocker() as m:
            mock_login(m)
            maventa.retry_unsent()
        self.assertEqual(len(mail.outbox), 1)

    def test_paper_reminders_of_one_member_follow_the_same_rules(self):
        member = approved_member()
        set_address(member)
        # A paid year and a bill that is not late: neither is reminded of
        paid = BillingCycle(membership=member, start=datetime.now() - timedelta(days=400))
        paid.save()
        Bill(billingcycle=paid).save()
        BillingCycle.objects.filter(pk=paid.pk).update(is_paid=True)
        current = BillingCycle(membership=member, start=datetime.now() - timedelta(days=10))
        current.save()
        Bill(billingcycle=current).save()
        Bill.objects.filter(billingcycle__membership=member).update(created=datetime.now() - timedelta(days=30))
        self.assertEqual(maventa.paper_reminders_due(member.id), ([], []))
        with requests_mock.Mocker() as m:
            mock_login(m)
            upload = m.post(API + '/v1/invoices', status_code=201, json={'id': 'x', 'status': 'PENDING'})
            self.assertEqual(maventa.send_paper_reminders(memberid=member.id), [])
            self.assertEqual(upload.call_count, 0)
        self.assertFalse(Bill.objects.filter(type=BILL_PAPER).exists())
        # A cycle with two reminders is found for the member, and only for that member
        Bill.objects.filter(billingcycle=current).delete()
        for count in range(3):
            Bill(billingcycle=current, reminder_count=count,
                 due_date=datetime.now() - timedelta(days=60 - count * 20)).save()
        Bill.objects.filter(billingcycle=current).update(created=datetime.now() - timedelta(days=8))
        self.assertEqual(maventa.paper_reminders_due(member.id), ([current], []))
        self.assertEqual(maventa.paper_reminders_due(member.id + 1000), ([], []))
        self.assertEqual(maventa.paper_reminders_due(), ([current], []))

    def test_pause_reason_with_a_semicolon_does_not_lock_the_invoicing_details(self):
        self.client.login(username='admin', password='dhtn')
        member = approved_member('O')
        details = einvoice_details(member)
        bill = first_bill(member)
        bill.type = 'I'
        bill.save()
        BillDelivery.objects.create(bill=bill, route=DELIVERY_EINVOICE, status=DELIVERY_FAILED,
                                    sent=datetime.now() - timedelta(days=16),
                                    failed=datetime.now() - timedelta(days=15),
                                    message='lineNumber: 12; columnNumber: 3;\ninvalid recipient')
        self.assertEqual(len(maventa.fall_back_to_email()), 1)
        details.refresh_from_db()
        self.assertIsNotNone(details.einvoice_paused_on)
        self.assertNotIn(';', details.einvoice_paused_reason)
        self.assertIn('lineNumber: 12, columnNumber: 3, invalid recipient', details.einvoice_paused_reason)
        details.full_clean()
        response = self.client.post('/membership/memberships/invoicing/%d/' % member.id, {
            'channel': 'I', 'einvoice_address': details.einvoice_address,
            'einvoice_operator': details.einvoice_operator, 'payment_term_days': '21'})
        details.refresh_from_db()
        self.assertEqual(details.payment_term_days, 21)

    def test_notification_with_an_address_that_is_not_valid_waits_for_a_person(self):
        self.client.login(username='admin', password='dhtn')
        member = approved_member()
        notification = maventa.handle_receiver_info('odd', receiver_info(member, address='FI49-41'))
        self.assertEqual(notification.state, NOTIFICATION_WAITING)
        self.assertFalse(notification.has_valid_address())
        self.assertFalse(InvoicingDetails.objects.filter(membership=member, channel='I').exists())
        self.assertFalse(InvoicingEvent.objects.filter(membership=member).exists())
        self.assertEqual(len(mail.outbox), 0)
        with translation.override('fi'):
            self.assertIn('e-laskuosoite ei kelpaa', notification.state_text())
        # Approving it by hand is refused with a reason, not with an error page
        day = notification.remove_after
        response = self.client.post('/membership/bills/einvoices/notification/%d/' % notification.id, {
            'remove_after': '%d.%d.%d' % (day.day, day.month, day.year), 'member': member.id,
            'decision': 'approve', 'comment': 'Tilaaja soitti'}, follow=True)
        self.assertEqual(response.status_code, 200)
        notification.refresh_from_db()
        self.assertEqual(notification.state, NOTIFICATION_WAITING)
        self.assertFalse(InvoicingDetails.objects.filter(membership=member, channel='I').exists())
        # A usual address is valid
        good = maventa.handle_receiver_info('good', receiver_info(member))
        self.assertTrue(good.has_valid_address())
        self.assertEqual(good.state, NOTIFICATION_MATCHED)

    def test_one_notification_does_not_stop_the_import(self):
        member = approved_member()
        other = approved_member()
        ids = API + '/v1/fi_bank_messages/ri_messages'
        real = maventa.handle_receiver_info

        def handle(message_id, content):
            if message_id == 'first':
                raise RuntimeError('something unforeseen')
            return real(message_id, content)

        with requests_mock.Mocker() as m, mock.patch.object(maventa, 'handle_receiver_info', side_effect=handle):
            mock_login(m)
            m.get(ids, json=['first', 'second'])
            m.get(ids + '/first', text=receiver_info(member))
            m.get(ids + '/second', text=receiver_info(other))
            removed = m.delete(ids + '/second', status_code=204)
            kept = m.delete(ids + '/first', status_code=204)
            stored = maventa.import_notifications()
            self.assertEqual(removed.call_count, 1)
            # Not stored, so it stays at the operator for the next run
            self.assertEqual(kept.call_count, 0)
        self.assertEqual([notification.membership for notification in stored], [other])

    def test_member_is_not_told_but_the_order_stays_when_the_email_fails(self):
        member = approved_member()
        with mock.patch('django.core.mail.EmailMessage.send', side_effect=OSError('no mail server')):
            notification = maventa.handle_receiver_info('ok', receiver_info(member))
        self.assertEqual(notification.state, NOTIFICATION_MATCHED)
        self.assertEqual(InvoicingDetails.objects.get(membership=member).channel, 'I')

    def test_daily_run_does_the_other_steps_when_one_fails(self):
        out = StringIO()
        with mock.patch.object(maventa, 'import_notifications', side_effect=maventa.MaventaError('down')), \
                mock.patch.object(maventa, 'retry_unsent', return_value=[]) as retry, \
                mock.patch.object(maventa, 'update_statuses', return_value=[]) as statuses, \
                mock.patch.object(maventa, 'fall_back_to_email', return_value=[]) as fallback:
            with self.assertRaises(CommandError) as raised:
                call_command('maventa', 'daily', stdout=out)
        self.assertIn('reception notifications', str(raised.exception))
        self.assertIn('FAILED: reception notifications: down', out.getvalue())
        self.assertEqual((retry.call_count, statuses.call_count, fallback.call_count), (1, 1, 1))

    def test_waiting_notification_can_be_dismissed_after_the_member_asked_to_leave(self):
        self.client.login(username='admin', password='dhtn')
        member = approved_member()
        notification = maventa.handle_receiver_info('w', receiver_info(member, name='Joku Muu'))
        member.request_dissociation(User.objects.get(id=1))
        day = notification.remove_after
        url = '/membership/bills/einvoices/notification/%d/' % notification.id
        data = {'remove_after': '%d.%d.%d' % (day.day, day.month, day.year), 'member': member.id,
                'decision': 'dismiss', 'comment': 'Jäsen eroaa'}
        self.client.post(url, data)
        notification.refresh_from_db()
        self.assertEqual(notification.state, NOTIFICATION_DISMISSED)
        # Another member's number is still checked
        again = maventa.handle_receiver_info('w2', receiver_info(approved_member(), name='Joku Muu'))
        self.client.post('/membership/bills/einvoices/notification/%d/' % again.id,
                         dict(data, member=member.id, decision=''))
        again.refresh_from_db()
        self.assertNotEqual(again.membership_id, member.id)

    def test_rows_of_a_text_bill_add_up_with_vat(self):
        from membership.models import Fee
        member = approved_member()
        Fee.objects.filter(type='P').update(vat_percentage=24)
        bill = first_bill(member)
        self.assertEqual(bill.billingcycle.sum, Decimal('40.00'))
        text = bill.render_as_text()
        self.assertIn('32,26 euroa', text)
        self.assertIn('7,74 euroa', text)
        self.assertIn('40,00 euroa', text)
        html = bill.render_as_html()
        self.assertIn('32,26', html)
        self.assertIn('7,74', html)
        reminder = Bill(billingcycle=bill.billingcycle, reminder_count=1)
        reminder.save()
        text = reminder.render_as_text()
        self.assertIn('32,26 euroa', text)
        self.assertIn('7,74 euroa', text)


@override_settings(EINVOICE_ORDERING_OPEN=True, **MAVENTA_SETTINGS)
class PreapprovedMemberOrderTest(TestCase):
    """The pre-approval email tells a new member how to order the
    e-invoice, so the order may come before the board has approved."""
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)
        self.member = create_dummy_member('N')
        self.member.save()

    def test_order_of_a_preapproved_member_is_taken_into_use(self):
        self.member.preapprove(self.user)
        self.assertIn('anna jäsennumerosi %d.' % self.member.id, mail.outbox[0].body)
        mail.outbox.clear()
        notification = maventa.handle_receiver_info('early', receiver_info(self.member))
        self.assertEqual(notification.state, NOTIFICATION_MATCHED)
        self.assertEqual(notification.membership, self.member)
        details = InvoicingDetails.objects.get(membership=self.member)
        self.assertEqual((details.channel, details.einvoice_address), ('I', 'FI4941452835555555'))
        # The member is told like any other
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, 'Test e-invoice ordered, ignore')
        mail.outbox.clear()
        # The first bill, made after the approval, goes to the online bank
        self.member.approve(self.user)
        with requests_mock.Mocker() as m:
            mock_login(m)
            upload = m.post(API + '/v1/invoices', status_code=201, json={'id': 'x', 'status': 'PENDING'})
            create_billingcycle(self.member)
            self.assertEqual(upload.call_count, 1)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(BillDelivery.objects.get().bill.type, 'I')

    def test_subject_of_the_message_to_the_member_is_a_setting(self):
        self.member.preapprove(self.user)
        mail.outbox.clear()
        with override_settings(EINVOICE_ORDERED_SUBJECT='Yhdistyksen jäsenmaksulle on tilattu e-lasku'):
            maventa.handle_receiver_info('early', receiver_info(self.member))
        self.assertEqual(mail.outbox[0].subject, 'Yhdistyksen jäsenmaksulle on tilattu e-lasku')

    def test_name_is_compared_also_for_a_preapproved_member(self):
        self.member.preapprove(self.user)
        notification = maventa.handle_receiver_info('other', receiver_info(self.member, name='Joku Muu'))
        self.assertEqual(notification.state, NOTIFICATION_WAITING)
        self.assertFalse(InvoicingDetails.objects.filter(membership=self.member, channel='I').exists())

    def test_application_that_is_not_preapproved_is_not_a_member_yet(self):
        notification = maventa.handle_receiver_info('new', receiver_info(self.member))
        self.assertEqual(notification.state, NOTIFICATION_UNMATCHED)
        self.assertIsNone(notification.membership)

    def test_order_of_a_deleted_application_is_removed(self):
        self.member.preapprove(self.user)
        notification = maventa.handle_receiver_info('early', receiver_info(self.member))
        self.assertEqual(notification.state, NOTIFICATION_MATCHED)
        self.member.delete_membership(self.user)
        self.assertFalse(InvoicingDetails.objects.filter(membership=self.member).exists())
        maventa.remove_old_notifications()
        self.assertFalse(EinvoiceNotification.objects.filter(pk=notification.pk).exists())

    def test_administrator_can_point_a_notification_to_a_preapproved_member(self):
        self.client.login(username='admin', password='dhtn')
        self.member.preapprove(self.user)
        notification = maventa.handle_receiver_info('typo', receiver_info(self.member, identifier=999999))
        self.assertEqual(notification.state, NOTIFICATION_UNMATCHED)
        day = notification.remove_after
        self.client.post('/membership/bills/einvoices/notification/%d/' % notification.id, {
            'remove_after': '%d.%d.%d' % (day.day, day.month, day.year), 'member': self.member.id,
            'decision': '', 'comment': ''})
        notification.refresh_from_db()
        self.assertEqual(notification.membership, self.member)
        self.assertEqual(notification.state, NOTIFICATION_WAITING)
