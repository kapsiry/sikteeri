# -*- coding: utf-8 -*-

"""
Finvoice 3.0 messages made from bills, and reading of the reception
notifications (ReceiverInfo) banks send when a consumer orders e-invoices.

The element order follows Finvoice3.0.xsd of Finance Finland, and a test
validates the generated messages against the schema. The rules the schema
can't express come from Finance Finland's implementation guide (Finvoice 3.0
soveltamisohje, version 2.6 of 16.9.2025); the section is named where one
is followed.
"""

import io
import re
import unicodedata
import zipfile
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from xml.etree import ElementTree as ET

from django.conf import settings

FINVOICE_VERSION = '3.0'

# What a message is made for. The content differs a little for each.
BUSINESS = 'business'      # e-invoice to an organization, from operator to operator
CONSUMER = 'consumer'      # e-invoice to a person's online bank
PRINT = 'print'            # letter through the printing service

TYPE_INVOICE = ('INV01', 'LASKU')
# The texts of the type codes are fixed in section 10.5 of the guide
TYPE_REMINDER = ('INV08', 'HUOMAUTUSLASKU')

# Spellings that mean a domestic address
DOMESTIC_COUNTRY_NAMES = ('', 'suomi', 'finland', 'fi')

# Country names as members have typed them. Anything else must already be a
# two-letter code.
COUNTRY_CODES = {
    'ruotsi': 'SE', 'sverige': 'SE', 'sweden': 'SE',
    'norja': 'NO', 'norge': 'NO', 'norway': 'NO',
    'tanska': 'DK', 'danmark': 'DK', 'denmark': 'DK',
    'viro': 'EE', 'eesti': 'EE', 'estonia': 'EE',
    'saksa': 'DE', 'deutschland': 'DE', 'germany': 'DE',
    'alankomaat': 'NL', 'hollanti': 'NL', 'netherlands': 'NL', 'the netherlands': 'NL',
    'belgia': 'BE', 'belgium': 'BE',
    'ranska': 'FR', 'france': 'FR',
    'espanja': 'ES', 'spain': 'ES',
    'italia': 'IT', 'italy': 'IT',
    'sveitsi': 'CH', 'switzerland': 'CH', 'schweiz': 'CH',
    'itävalta': 'AT', 'austria': 'AT',
    'iso-britannia': 'GB', 'britannia': 'GB', 'englanti': 'GB', 'united kingdom': 'GB', 'uk': 'GB',
    'irlanti': 'IE', 'ireland': 'IE',
    'yhdysvallat': 'US', 'usa': 'US', 'united states': 'US',
    'kanada': 'CA', 'canada': 'CA',
    'japani': 'JP', 'japan': 'JP',
    'australia': 'AU',
    'ahvenanmaa': 'AX', 'åland': 'AX',
}


class FinvoiceError(Exception):
    """The bill can't be made into a valid message, for example because the
    postal address is incomplete."""


def country_code(name):
    """ISO 3166-1 alpha-2 code for a country as typed on a contact, or None
    when it is not recognised."""
    name = (name or '').strip()
    if name.lower() in DOMESTIC_COUNTRY_NAMES:
        return 'FI'
    if name.lower() in COUNTRY_CODES:
        return COUNTRY_CODES[name.lower()]
    if re.fullmatch(r'[A-Za-z]{2}', name):
        return name.upper()
    return None


def amount(value):
    """Decimal as Finvoice writes money: two decimals, decimal comma."""
    return str(Decimal(value).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)).replace('.', ',')


def _date(value):
    return value.strftime('%Y%m%d')


ENCODING = 'ISO-8859-15'

# Characters people type that the character set of Finvoice does not have
_REPLACEMENTS = {
    '\u2013': '-', '\u2014': '-', '\u2212': '-', '\u2010': '-', '\u2011': '-',
    '\u2018': "'", '\u2019': "'", '\u201c': '"', '\u201d': '"', '\u201e': '"',
    '\u2026': '...', '\u00a0': ' ',
    # Letters that are not a base letter and an accent, so they have to be named
    '\u0141': 'L', '\u0142': 'l', '\u0110': 'D', '\u0111': 'd', '\u0131': 'i',
}


def _latin9(value):
    """The text with only characters of ISO-8859-15, the character set of
    Finvoice messages (section 9.3). A letter with an accent the set lacks
    loses the accent; anything else unknown becomes a question mark."""
    result = []
    for character in value:
        character = _REPLACEMENTS.get(character, character)
        try:
            character.encode(ENCODING)
        except UnicodeEncodeError:
            base = ''.join(c for c in unicodedata.normalize('NFKD', character) if not unicodedata.combining(c))
            try:
                base.encode(ENCODING)
                character = base or '?'
            except UnicodeEncodeError:
                character = '?'
        result.append(character)
    return ''.join(result)


def _text(value, max_length):
    """One line in the character set of Finvoice, cut to the field length,
    without spaces at either end (section 9.2)."""
    value = ' '.join(_latin9(str(value or '')).split())
    return value[:max_length].strip()


def own_einvoice_address():
    """Our own address as a sender: the OVT code made from the business ID,
    unless one is set."""
    configured = getattr(settings, 'MAVENTA_SENDER_EIA', '')
    return configured or '0037' + settings.BUSINESS_ID.replace('-', '')


def file_stem(bill):
    """Base name of the files of a bill. The print service allows only
    letters, digits, periods and underscores, at most 50 characters."""
    return 'bill_%d' % bill.id


class _Builder(object):
    """Small helper: adds child elements and leaves out empty ones."""

    def __init__(self, element):
        self.element = element

    def add(self, tag, text=None, **attributes):
        child = ET.SubElement(self.element, tag, attributes)
        if text is not None:
            child.text = str(text)
        return _Builder(child)

    def add_if(self, tag, text, **attributes):
        if text:
            return self.add(tag, text, **attributes)
        return None

    def money(self, tag, value):
        return self.add(tag, amount(value), AmountCurrencyIdentifier='EUR')

    def date(self, tag, value):
        return self.add(tag, _date(value), Format='CCYYMMDD')


def _postal_address(parent, prefix, contact, required):
    """Adds <prefix>PostalAddressDetails from a contact. Street, post code
    and town are all mandatory in the schema, so an incomplete address is
    left out, or refused when the message can't do without."""
    from membership.models import address_lines  # here to prevent import loop

    streets = [_text(line, 35) for line in address_lines(contact.street_address)][:3]
    streets = [line for line in streets if len(line) >= 2]
    town = _text(contact.post_office, 35)
    post_code = _text(contact.postal_code, 35)
    code = country_code(contact.country)
    if not (streets and len(town) >= 2 and len(post_code) >= 2 and code):
        if required:
            raise FinvoiceError('Incomplete postal address: street, postal code, post office '
                                'and a recognised country are needed')
        return
    details = parent.add('%sPostalAddressDetails' % prefix)
    for street in streets:
        details.add('%sStreetName' % prefix, street)
    details.add('%sTownName' % prefix, town)
    details.add('%sPostCodeIdentifier' % prefix, post_code)
    details.add('CountryCode', code)


def bill_to_finvoice(bill, purpose, now=None):
    """The Finvoice 3.0 message of a bill, as bytes.

    purpose is BUSINESS, CONSUMER or PRINT. A reminder (a bill with a
    reminder count) becomes a reminder invoice that refers to the first bill
    of the billing cycle and asks for what is still unpaid.
    """
    from membership.billing.pdf import recipient_name_lines  # here to prevent import loop
    from membership.models import InvoicingDetails

    now = now or datetime.now()
    cycle = bill.billingcycle
    membership = cycle.membership
    details = InvoicingDetails.objects.filter(membership=membership).first()
    reminder = bill.is_reminder()

    vat_percentage = Decimal(cycle.get_vat_percentage())
    total = Decimal(cycle.sum)
    vat_excluded = (total / (Decimal(1) + vat_percentage / Decimal(100))).quantize(Decimal('0.01'), ROUND_HALF_UP)
    vat_amount = total - vat_excluded
    paid = Decimal(cycle.amount_paid()) if reminder else Decimal(0)
    due = total - paid
    if due <= 0:
        raise FinvoiceError('Nothing to pay')
    vat_reason_code = ''
    if vat_percentage > 0:
        vat_code, vat_note = 'S', ''
    else:
        vat_code, vat_note = settings.FINVOICE_VAT_EXEMPT_CODE, _text(settings.BILL_VAT_EXEMPTION_NOTE, 70)
        # The code names an exemption, so it does not go with "outside the scope"
        if vat_code == 'E':
            vat_reason_code = settings.FINVOICE_VAT_EXEMPTION_REASON_CODE
    # Outside the scope of VAT ("O") is written without a rate
    vat_rate = None if vat_code == 'O' else amount(vat_percentage)

    reference = ''.join(cycle.reference_number.split())
    if not re.fullmatch(r'[0-9]{4,20}', reference):
        raise FinvoiceError('The reference number is not a Finnish reference number')

    root = ET.Element('Finvoice', {
        'Version': FINVOICE_VERSION,
        'xmlns:xsi': 'http://www.w3.org/2001/XMLSchema-instance',
        'xsi:noNamespaceSchemaLocation': 'Finvoice3.0.xsd',
    })
    doc = _Builder(root)

    if purpose in (BUSINESS, CONSUMER):
        if details is None or not (details.einvoice_address and details.einvoice_operator):
            raise FinvoiceError('The member has no e-invoice address and operator')
        transmission = doc.add('MessageTransmissionDetails')
        standard = purpose == BUSINESS and settings.FINVOICE_EN16931

        def scheme(address):
            # The European standard wants the scheme of an electronic
            # address named (data list, BT-34 and BT-49). Only the Finnish
            # OVT code is recognised here.
            return {'SchemeID': '0037'} if standard and address.startswith('0037') else {}

        sender = transmission.add('MessageSenderDetails')
        sender.add('FromIdentifier', own_einvoice_address(), **scheme(own_einvoice_address()))
        # A consumer e-invoice has to come from the address and intermediator
        # the invoicer notification names (notification service guide, 6.5)
        sender.add('FromIntermediator', settings.MAVENTA_CONSUMER_INTERMEDIATOR if purpose == CONSUMER
                   else settings.MAVENTA_OPERATOR_ID)
        receiver = transmission.add('MessageReceiverDetails')
        receiver.add('ToIdentifier', details.einvoice_address, **scheme(details.einvoice_address))
        receiver.add('ToIntermediator', details.einvoice_operator)
        message = transmission.add('MessageDetails')
        message.add('MessageIdentifier', 'sikteeri-%d-%s' % (bill.id, now.strftime('%Y%m%d%H%M%S')))
        message.add('MessageTimeStamp', now.strftime('%Y-%m-%dT%H:%M:%S'))
        if purpose == BUSINESS and settings.FINVOICE_EN16931:
            message.add('SpecificationIdentifier', 'EN16931')

    seller = doc.add('SellerPartyDetails')
    seller.add('SellerPartyIdentifier', settings.BUSINESS_ID)
    seller.add('SellerOrganisationName', _text(settings.ORGANIZATION_NAME, 70))
    seller_address = seller.add('SellerPostalAddressDetails')
    seller_address.add('SellerStreetName', _text(settings.ORGANIZATION_STREET_ADDRESS, 35))
    seller_address.add('SellerTownName', _text(settings.ORGANIZATION_POST_OFFICE, 35))
    seller_address.add('SellerPostCodeIdentifier', _text(settings.ORGANIZATION_POSTAL_CODE, 35))
    seller_address.add('CountryCode', 'FI')

    information = doc.add('SellerInformationDetails')
    information.add_if('SellerHomeTownName', _text(settings.ORGANIZATION_HOME_TOWN, 35))
    information.add_if('SellerCommonEmailaddressIdentifier', _text(_billing_email(), 70))
    account = information.add('SellerAccountDetails')
    account.add('SellerAccountID', settings.IBAN_ACCOUNT_NUMBER.replace(' ', ''), IdentificationSchemeName='IBAN')
    account.add('SellerBic', settings.BIC_CODE, IdentificationSchemeName='BIC')

    buyer = doc.add('BuyerPartyDetails')
    if purpose == BUSINESS:
        buyer.add_if('BuyerPartyIdentifier', _text(membership.organization_registration_number, 35))
    # On a letter the name lines are those of the address; an e-invoice is
    # addressed with the e-invoice address and names only the member
    names = recipient_name_lines(membership) if purpose == PRINT else [membership.name()]
    names = [name for name in (_text(name, 70) for name in names) if len(name) >= 2]
    if not names:
        raise FinvoiceError('The member has no name')
    for name in names:
        buyer.add('BuyerOrganisationName', name)
    _postal_address(buyer, 'Buyer', membership.billing_address_contact(), required=(purpose == PRINT))
    if purpose == BUSINESS and details is not None:
        doc.add_if('BuyerContactPersonName', _text(details.contact_person, 70))

    invoice = doc.add('InvoiceDetails')
    type_code, type_text = TYPE_REMINDER if reminder else TYPE_INVOICE
    invoice.add('InvoiceTypeCode', type_code, CodeListAgencyIdentifier='SPY')
    # The type in the code list of the European standard (BT-3): commercial
    # invoice. The message is handled by the Finnish code above.
    invoice.add('InvoiceTypeCodeUN', '380')
    invoice.add('InvoiceTypeText', type_text)
    invoice.add('OriginCode', 'Original')
    invoice.add('InvoiceNumber', str(bill.id))
    invoice.date('InvoiceDate', now)
    if reminder:
        first_bill = cycle.first_bill()
        if first_bill is not None and first_bill.id != bill.id:
            invoice.add('OriginalInvoiceNumber', str(first_bill.id))
    invoice.date('InvoicingPeriodStartDate', cycle.start)
    invoice.date('InvoicingPeriodEndDate', cycle.end_date())
    invoice.add('SellersBuyerIdentifier', str(membership.id))
    if purpose == BUSINESS and details is not None:
        invoice.add_if('OrderIdentifier', _text(details.order_number, 70))
        invoice.add_if('AgreementIdentifier', _text(details.agreement_number, 70))
        invoice.add_if('BuyerReferenceIdentifier', _text(details.buyer_reference, 70))
    invoice.money('RowsTotalVatExcludedAmount', vat_excluded)
    invoice.money('InvoiceTotalVatExcludedAmount', vat_excluded)
    invoice.money('InvoiceTotalVatAmount', vat_amount)
    invoice.money('InvoiceTotalVatIncludedAmount', total)
    if paid > 0:
        invoice.money('InvoicePaidAmount', paid)
    if purpose == BUSINESS and details is not None:
        invoice.add_if('AccountDimensionText', _text(details.accounting_reference, 35))
    vat = invoice.add('VatSpecificationDetails')
    vat.money('VatBaseAmount', vat_excluded)
    if vat_rate is not None:
        vat.add('VatRatePercent', vat_rate)
    vat.add('VatCode', vat_code)
    vat.money('VatRateAmount', vat_amount)
    vat.add_if('VatFreeText', vat_note)
    vat.add_if('VatExemptionReasonCode', vat_reason_code)
    if reminder:
        invoice.add('InvoiceFreeText', 'Muistutus maksamattomasta jäsenmaksusta')
    terms = invoice.add('PaymentTermsDetails')
    terms.add('PaymentTermsFreeText', 'Heti' if reminder else '%d pv netto' % membership.bill_days_to_due())
    terms.date('InvoiceDueDate', bill.due_date)

    row = doc.add('InvoiceRow')
    row.add('ArticleName', 'Jäsenmaksu %s - %s' % (cycle.start.strftime('%d.%m.%Y'),
                                                  cycle.end_date().strftime('%d.%m.%Y')))
    row.add('InvoicedQuantity', '1', QuantityUnitCode='kpl', QuantityUnitCodeUN='C62')
    # The guide recommends giving the period on the row (section 10.1)
    row.date('StartDate', cycle.start)
    row.date('EndDate', cycle.end_date())
    row.money('UnitPriceAmount', vat_excluded)
    row.money('UnitPriceNetAmount', vat_excluded)
    row.add('RowPositionIdentifier', '1')
    if vat_rate is not None:
        row.add('RowVatRatePercent', vat_rate)
    row.add('RowVatCode', vat_code)
    row.money('RowVatAmount', vat_amount)
    row.money('RowVatExcludedAmount', vat_excluded)
    row.money('RowAmount', total)

    epi = doc.add('EpiDetails')
    identification = epi.add('EpiIdentificationDetails')
    identification.date('EpiDate', now)
    identification.add('EpiReference', str(bill.id))
    party = epi.add('EpiPartyDetails')
    party.add('EpiBfiPartyDetails').add('EpiBfiIdentifier', settings.BIC_CODE, IdentificationSchemeName='BIC')
    beneficiary = party.add('EpiBeneficiaryPartyDetails')
    beneficiary.add('EpiNameAddressDetails', _text(settings.ORGANIZATION_NAME, 35))
    beneficiary.add('EpiAccountID', settings.IBAN_ACCOUNT_NUMBER.replace(' ', ''), IdentificationSchemeName='IBAN')
    instruction = epi.add('EpiPaymentInstructionDetails')
    if purpose == CONSUMER:
        # The payment reason code of the invoicer notification. It is what
        # makes the bank network handle the message as a consumer e-invoice.
        if not settings.MAVENTA_PAYMENT_INSTRUCTION_ID:
            raise FinvoiceError('MAVENTA_PAYMENT_INSTRUCTION_ID is not set')
        instruction.add('EpiPaymentInstructionId', settings.MAVENTA_PAYMENT_INSTRUCTION_ID)
    instruction.add('EpiRemittanceInfoIdentifier', reference, IdentificationSchemeName='SPY')
    instruction.add('EpiInstructedAmount', amount(due), AmountCurrencyIdentifier='EUR')
    # "For SEPA payments the value is SLEV" (data list)
    instruction.add('EpiCharge', 'SLEV', ChargeOption='SLEV')
    instruction.date('EpiDateOptionDate', bill.due_date)
    if purpose == BUSINESS:
        # Payment means in the code list of the European standard (BT-81):
        # SEPA credit transfer
        instruction.add('EpiPaymentMeansCode', '58')

    return _serialize(root)


def _serialize(root):
    """The message as bytes: ISO-8859-15 (section 9.3), one element on a
    line and indented with spaces only (section 9.2), with the reference to
    the style sheet the guide requires (section 7)."""
    ET.indent(root, space='  ')
    body = ET.tostring(root, encoding='unicode')
    document = ('<?xml version="1.0" encoding="%s"?>\n'
                '<?xml-stylesheet type="text/xsl" href="Finvoice.xsl"?>\n%s\n' % (ENCODING, body))
    return _latin9(document).encode(ENCODING)


def _billing_email():
    from email import utils as emailutils
    return emailutils.parseaddr(settings.BILLING_FROM_EMAIL)[1]


def package(stem, xml, pdf=None):
    """The file to upload and its name. With a PDF, a ZIP in which the
    message and the image of the invoice have the same base name: that is how
    the image is recognised."""
    if pdf is None:
        return '%s.xml' % stem, xml
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('%s.xml' % stem, xml)
        archive.writestr('%s.pdf' % stem, pdf)
    return '%s.zip' % stem, buffer.getvalue()


# Reception notifications


class ReceiverInfo(object):
    """What a reception notification tells: who ordered or ended e-invoices,
    with which identifiers, and the address the e-invoices go to."""

    def __init__(self, **fields):
        self.__dict__.update(fields)

    @property
    def identifier(self):
        return self.identifiers[0] if self.identifiers else ''


def parse_receiver_info(content):
    """Reads a ReceiverInfo message. The message may come wrapped in a SOAP
    envelope in front of the actual document, so the document is searched
    for in the content.
    """
    if isinstance(content, bytes):
        try:
            content = content.decode('utf-8')
        except UnicodeDecodeError:
            content = content.decode('iso-8859-15')
    match = re.search(r'<FinvoiceReceiverInfo\b.*?</FinvoiceReceiverInfo>', content, re.DOTALL)
    if match is None:
        raise FinvoiceError('No FinvoiceReceiverInfo document in the message')
    try:
        root = ET.fromstring(match.group(0))
    except ET.ParseError as error:
        raise FinvoiceError('Unreadable FinvoiceReceiverInfo document: %s' % error)

    def find(path):
        return ' '.join((root.findtext(path) or '').split())

    # The payer may be asked for two identifiers, and they come in the
    # order the payer's bank chose
    identifiers = [' '.join((element.text or '').split())
                   for element in root.findall('InvoiceRecipientDetails/SellerInvoiceIdentifier')]
    info = ReceiverInfo(
        action=find('MessageDetails/MessageActionCode').upper(),
        payer_name=find('BuyerPartyDetails/BuyerOrganisationName'),
        identifiers=[identifier for identifier in identifiers if identifier],
        address=find('InvoiceRecipientDetails/InvoiceRecipientAddress').replace(' ', '').upper(),
        operator=find('InvoiceRecipientDetails/InvoiceRecipientIntermediatorAddress').replace(' ', '').upper(),
        reference=find('InvoiceRecipientDetails/EpiRemittanceIdentifier').replace(' ', ''),
        payment_instruction_id=find('SellerInvoiceDetails/PaymentInstructionIdentifier'),
        # 00 e-invoice, 01 direct payment; e-invoice when not given
        service_code=find('BuyerServiceCode') or '00',
        # When the payer made the notification. Needed to put in order
        # notifications made on the same day in different banks.
        timestamp=find('ReceiverInfoTimeStamp'),
        # Shown to the person who decides on the notification; banks give
        # these only sometimes
        postal_address=', '.join(part for part in (
            find('BuyerPartyDetails/BuyerPostalAddressDetails/BuyerStreetName'),
            find('BuyerPartyDetails/BuyerPostalAddressDetails/BuyerPostOfficeBoxIdentifier'),
            ' '.join(part for part in (
                find('BuyerPartyDetails/BuyerPostalAddressDetails/BuyerPostCodeIdentifier'),
                find('BuyerPartyDetails/BuyerPostalAddressDetails/BuyerTownName')) if part),
            find('BuyerPartyDetails/BuyerPostalAddressDetails/CountryName')
            or find('BuyerPartyDetails/BuyerPostalAddressDetails/CountryCode')) if part),
        buyer_identifier=find('BuyerPartyDetails/BuyerPartyIdentifier'),
        language=find('InvoiceRecipientDetails/InvoiceRecipientLanguageCode').upper(),
        proposed_due_day=find('ProposedDueDate'),
        proposed_period=find('ProposedInvoicePeriod'))
    if info.action not in ('ADD', 'CHANGE', 'DELETE'):
        raise FinvoiceError('Unknown action "%s" in the notification' % info.action)
    return info


# Comparing the payer's name with the member's


def _name_tokens(text):
    text = unicodedata.normalize('NFKC', text or '').casefold()
    return [token for token in re.split(r'[^\w]+', text) if token]


def names_match(payer_name, contact):
    """True when the name in a reception notification can be the member's.

    Banks give the name in different orders and forms ("LASTNAME FIRST",
    "Lastname, First Second"), and long names are cut. So: every word of
    the payer's name has to be one of the member's names or the beginning
    of one (three letters at least), and both the last name and one of the
    first names have to be among them.
    """
    payer = _name_tokens(payer_name)
    first = _name_tokens('%s %s' % (contact.first_name, contact.given_names))
    last = _name_tokens(contact.last_name)
    if not payer or not first or not last:
        return False

    def hits(token, pool):
        return any(name == token or (len(token) >= 3 and name.startswith(token)) for name in pool)

    if not all(hits(token, first + last) for token in payer):
        return False
    # Two different words: one for the last name, another for a first name
    last_hits = [i for i, token in enumerate(payer) if hits(token, last)]
    first_hits = [i for i, token in enumerate(payer) if hits(token, first)]
    return any(i != j for i in last_hits for j in first_hits)
