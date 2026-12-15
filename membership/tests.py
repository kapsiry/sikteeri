# -*- coding: utf-8 -*-


import calendar
from datetime import datetime, timedelta
from decimal import Decimal

from io import StringIO, BytesIO

import os
import os.path
from email.utils import parseaddr
from unittest import mock
import logging
import json

from django.core.mail import EmailMessage
from django.core.management import call_command

from membership import unpaid_members
from membership.billing.payments import process_payments, PaymentFromFutureException


from django.contrib.auth.models import User
from django.core import mail
from django.core.exceptions import ValidationError
from django.conf import settings
from django.db.models import Q
from django.test import TestCase
from django.http import HttpResponse, HttpRequest
from django.utils.translation import gettext_lazy as _

from membership import email_utils
from membership.models import (Bill, BillingCycle, Contact, CancelledBill, Membership, STATUS_DIS_REQUESTED,
                               MembershipOperationError, MembershipAlreadyStatus,
                               Fee, Payment, PaymentAttachedError, MEMBER_STATUS)
from membership.models import logger as models_logger
from membership import reference_numbers
from membership.utils import tupletuple_to_dict, log_change, group_iban, admtool_membership_details, group_reference, \
    serializable_membership_info
from django.urls import reverse
from django.forms.models import model_to_dict
from membership.forms import LoginField, PhoneNumberField, OrganizationRegistrationNumber, StreetAddressField
from membership.models import InvoicingDetails
from membership.test_utils import create_dummy_member, MockLoggingHandler
from membership.decorators import trusted_host_required
from sikteeri.iptools import IpRangeList
from services.models import Service, ServiceType, Alias
from membership.billing.procountor_csv import create_csv, csv_text
from procountor.procountor_api import ProcountorBankStatement, ProcountorBankStatementEvent, \
    ProcountorReferencePayment, reference_from_sepa_message
from membership.reference_numbers import generate_membership_bill_reference_number
from membership.reference_numbers import normalize_reference, membership_id_from_reference
from membership.reference_numbers import generate_checknumber, add_checknumber, check_checknumber, group_right
from membership.reference_numbers import barcode_4, canonize_iban, canonize_refnum, canonize_sum, canonize_duedate
from membership.reference_numbers import ReferenceNumberException
from membership.reference_numbers import ReferenceNumberFormatException
from membership.reference_numbers import IBANFormatException, InvalidAmountException
from membership.management.commands.makebills import logger as makebills_logger
from membership.management.commands.makebills import makebills
from membership.management.commands.makebills import create_billingcycle
from membership.management.commands.makebills import send_reminder
from membership.management.commands.makebills import can_send_reminder
from membership.management.commands.makebills import MembershipNotApproved
from membership.billing.payments import  process_op_csv, process_procountor_csv
from membership.billing.payments import RequiredFieldNotFoundException


logger = logging.getLogger("membership.tests")

__test__ = {
    "tupletuple_to_dict": tupletuple_to_dict,
}


def open_test_data(file):
    basedir = os.path.dirname(__file__)
    data_file = os.path.join(basedir, 'test_data', file)
    return open(data_file, 'r', encoding='ISO-8859-1')


class ReferenceNumberTest(TestCase):
    def test_1234(self):
        self.assertEqual(generate_checknumber("1234"), 4)

    def test_1234_add(self):
        self.assertEqual(add_checknumber("1234"), "12344")

    def test_666666_add(self):
        self.assertEqual(add_checknumber("666666"), "6666668")

    def test_check_refnum(self):
        self.assertTrue(check_checknumber("6666668"))
        self.assertTrue(check_checknumber("42"))
        self.assertFalse(check_checknumber("43"))
        self.assertTrue(check_checknumber("7758474790647489"))
        self.assertFalse(check_checknumber("7758474790647480"))

    def test_uniqueness_of_reference_numbers(self):
        numbers = set([])
        for i in range(1, 100):
            for j in range(datetime.now().year, datetime.now().year + 11):
                number = generate_membership_bill_reference_number(i, j)
                self.assertFalse(number in numbers)
                numbers.add(number)

    def test_grouping(self):
        self.assertEqual(group_right('1'), '1')
        self.assertEqual(group_right('12'), '12')
        self.assertEqual(group_right('123'), '123')
        self.assertEqual(group_right('12345'), '12345')
        self.assertEqual(group_right('123456'), '1 23456')
        self.assertEqual(group_right('123456789'), '1234 56789')
        self.assertEqual(group_right('12345 333'), '123 45333')
        self.assertEqual(group_right('1111122222'), '11111 22222')
        self.assertEqual(group_right('1112222233333'), '111 22222 33333')
        self.assertEqual(group_right('15222333', group_size=3), '15 222 333')
        self.assertEqual(group_right('äkstestÖ'), 'äks testÖ')

    def test_canonize_iban(self):
        self.assertEqual(canonize_iban('FI79 4405 2020 0360 82'), '7944052020036082')
        self.assertEqual(canonize_iban('FI16 5741 3620 4069 56'), '1657413620406956')
        self.assertEqual(canonize_iban(' 16 5741 3620 4069 56 '), '1657413620406956')
        self.assertEqual(canonize_iban('1657413620406956'),       '1657413620406956')
        self.assertRaises(IBANFormatException, canonize_iban, '31231231657413620406956')
        self.assertRaises(IBANFormatException, canonize_iban, 'SE16 5741 3620 4069 56')
        self.assertRaises(IBANFormatException, canonize_iban, 'foobar?')

    def test_canonize_refnum(self):
        self.assertEqual(canonize_refnum('42'),                   '00000000000000000042')
        self.assertEqual(canonize_refnum('32287 22205 1'),        '00000000032287222051')
        self.assertEqual(canonize_refnum('86851 62596 19897'),    '00000868516259619897')
        self.assertEqual(canonize_refnum('559582243294671'),      '00000559582243294671')
        self.assertEqual(canonize_refnum('69 87567 20834 35364'), '00069875672083435364')
        self.assertEqual(canonize_refnum('7 75847 47906 47489'),  '00007758474790647489')
        self.assertEqual(canonize_refnum('78 77767 96566 28687'), '00078777679656628687')
        self.assertEqual(canonize_refnum('8 68624'),              '00000000000000868624')
        self.assertEqual(canonize_refnum(None),                   '00000000000000000000')
        self.assertRaises(ReferenceNumberException, canonize_refnum, '32287 22205 0')
        self.assertRaises(ReferenceNumberFormatException, canonize_refnum, '000000000078777679656628687')
        self.assertRaises(ReferenceNumberFormatException, canonize_refnum, 'not refnum')

    def test_canonize_sum(self):
        self.assertEqual(canonize_sum(euros=35, cents=00), '00003500')
        self.assertEqual(canonize_sum(euros=35, cents=15), '00003515')
        self.assertEqual(canonize_sum(30), '00003000')
        self.assertEqual(canonize_sum(123456), '12345600')
        self.assertEqual(canonize_sum(1000000),     '00000000')
        self.assertEqual(canonize_sum("35"), '00003500')
        self.assertEqual(canonize_sum("250", "99"), '00025099')
        self.assertEqual(canonize_sum("2.10"), '00000210')
        self.assertEqual(canonize_sum(Decimal("150.99")), '00015099')
        self.assertRaises(InvalidAmountException, canonize_sum, -1)
        self.assertRaises(InvalidAmountException, canonize_sum, 123456, 101)

    def test_canonize_duedate(self):
        self.assertEqual(canonize_duedate(datetime(2011, 0o3 ,20)), '110320')
        self.assertEqual(canonize_duedate(datetime(2011, 0o3, 31)), '110331')
        self.assertEqual(canonize_duedate(datetime(2021, 12, 31)), '211231')
        self.assertEqual(canonize_duedate(datetime(2010, 10, 10, 16, 52, 30)), '101010')
        self.assertEqual(canonize_duedate(datetime(2010, 10, 10, 23, 59, 59)), '101010')
        self.assertEqual(canonize_duedate(datetime(2010, 10, 10, 0, 1, 0)),    '101010')
        self.assertEqual(canonize_duedate(None), '000000')
        self.assertRaises(ReferenceNumberException, canonize_duedate, ('HETI'))

    # http://www.fkl.fi/www/page/fk_www_1293
    def test_barcode_4(self):
        code = barcode_4('FI79 4405 2020 0360 82', '86851 62596 19897', datetime(2010,6,12), 4883, 15)
        self.assertEqual(code, '479440520200360820048831500000000868516259619897100612')
        code = barcode_4('5810171000000122', '559582243294671', datetime(2012,1,31), 482, 99)
        self.assertEqual(code, '458101710000001220004829900000000559582243294671120131')
        code = barcode_4('FI0250004640001302', '69 87567 20834 35364', datetime(2011,7,24), 693, 80)
        self.assertEqual(code, '402500046400013020006938000000069875672083435364110724')
        code = barcode_4('FI15 6601 0001 5306 41', '7 75847 47906 47489', datetime(2019,12,19), 7444, 54)
        self.assertEqual(code, '415660100015306410074445400000007758474790647489191219')
        code = barcode_4('FI16 8000 1400 0502 67', '78 77767 96566 28687', None, 935, 85)
        self.assertEqual(code, '416800014000502670009358500000078777679656628687000000')
        code = barcode_4('FI73 3131 3001 0000 58', '8 68624', datetime(2013,8,9), 0)
        self.assertEqual(code, '473313130010000580000000000000000000000000868624130809')

        iban = 'FI16 5741 3620 4069 56'
        refnum = '32287 22205 1'
        euros = 35
        cents = 0
        duedate = datetime(2011, 3, 12)
        code = barcode_4(iban, refnum, duedate, euros, cents)
        self.assertEqual(code, '416574136204069560000350000000000000032287222051110312')
        self.assertEqual(len(code), 54)


class MembershipStatusTest(TestCase):
    def setUp(self):
        self.m = create_dummy_member('N')

    def test_status_validations(self):
        for k, v in MEMBER_STATUS:
            if k == 'D':
                continue # deleted memberships don't have contacts
            self.m.status = k
            self.m.save()
        self.m.status = 'X'
        self.assertRaises(ValidationError, self.m.save)

    def test_deleted_should_have_no_contacts(self):
        self.m.status = 'D'
        self.assertRaises(ValidationError, self.m.save)
        self.m.person = None
        self.m.save()


class MembershipTypeTest(TestCase):
    def setUp(self):
        self.m = create_dummy_member('N')

    def test_person_and_organization_contacts_correctly_set(self):
        self.m.organization = self.m.person
        self.assertRaises(ValidationError, self.m.save)
        self.m.type = 'O'
        self.assertRaises(ValidationError, self.m.save)
        self.m.person = None
        self.m.save()


class MembershipFeeTest(TestCase):
    fixtures = ['test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)
        membership_p = create_dummy_member('N')
        membership_o = create_dummy_member('N', type='O')
        membership_o.type='O'
        membership_s = create_dummy_member('N')
        membership_s.type='S'
        membership_h = create_dummy_member('N')
        membership_h.type='H'
        for m in [membership_p, membership_o, membership_s, membership_h]:
            m.save()
            m.preapprove(self.user)
            m.approve(self.user)
        self.membership_p = membership_p
        self.membership_o = membership_o
        self.membership_s = membership_s
        self.membership_h = membership_h

    def test_fees(self):
        """
        Test setting fees and verify that they are set properly
        """
        now = datetime.now() - timedelta(seconds=5)
        week_ago = datetime.now() - timedelta(days=7)
        P_FEE = 30
        S_FEE = 500
        O_FEE = 60
        H_FEE = 0
        soon = datetime.now() + timedelta(hours=1)
        # Old fees
        Fee.objects.create(type='P', start=week_ago, sum=P_FEE/2,
                           vat_percentage=24)
        Fee.objects.create(type='O', start=week_ago, sum=O_FEE/2,
                           vat_percentage=24)
        Fee.objects.create(type='S', start=week_ago, sum=S_FEE/2,
                           vat_percentage=24)
        Fee.objects.create(type='H', start=week_ago, sum=H_FEE/2,
                           vat_percentage=24)
        # Real fees
        p_fee = Fee.objects.create(type='P', start=now, sum=P_FEE,
                                   vat_percentage=24)
        o_fee = Fee.objects.create(type='O', start=now, sum=O_FEE,
                                   vat_percentage=24)
        s_fee = Fee.objects.create(type='S', start=now, sum=S_FEE,
                                   vat_percentage=24)
        h_fee = Fee.objects.create(type='H', start=now, sum=H_FEE,
                                   vat_percentage=24)
        # Future fees that must not interfere
        Fee.objects.create(type='P', start=soon, sum=P_FEE*2,
                           vat_percentage=24)
        Fee.objects.create(type='O', start=soon, sum=O_FEE*2,
                           vat_percentage=24)
        Fee.objects.create(type='S', start=soon, sum=S_FEE*2,
                           vat_percentage=24)
        Fee.objects.create(type='H', start=soon, sum=H_FEE*2,
                           vat_percentage=24)
        makebills()
        c_p = BillingCycle.objects.get(membership__type='P')
        c_o = BillingCycle.objects.get(membership__type='O')
        c_s = BillingCycle.objects.get(membership__type='S')
        c_h = BillingCycle.objects.get(membership__type='H')
        self.assertEqual(c_p.sum, P_FEE)
        self.assertEqual(c_o.sum, O_FEE)
        self.assertEqual(c_s.sum, S_FEE)
        self.assertEqual(c_h.sum, H_FEE)


class BillingTest(TestCase):
    # http://docs.djangoproject.com/en/dev/topics/testing/#fixture-loading
    fixtures = ['membership_fees.json', 'test_user.json']

    # http://docs.djangoproject.com/en/dev/topics/testing/#django.core.mail.django.core.mail.outbox

    def setUp(self):
        self.user = User.objects.get(id=1)
        mail.outbox = []

    def tearDown(self):
        pass

    def test_single_preapproved_no_op(self):
        """
        makebills: preapproved membership no-op
        """
        membership = create_dummy_member('N')
        membership.preapprove(self.user)
        mail.outbox = []
        makebills()

        self.assertEqual(len(mail.outbox), 0)
        cycles = membership.billingcycle_set.all()
        self.assertEqual(len(cycles), 0)
        membership.delete()

    def test_membership_no_approved_time(self):
        """
        makebills: approved_time with no entries
        """
        membership = create_dummy_member('N')
        membership.status = 'A'
        membership.save()

        handler = MockLoggingHandler()
        makebills_logger.addHandler(handler)
        self.assertRaises(MembershipNotApproved, create_billingcycle, membership)

        criticals = handler.messages["critical"]
        self.assertTrue(len(criticals) > 0)

        logged = False
        for critical in criticals:
            if "is missing the approved timestamp. Cannot send bill" in critical:
                logged = True
                break
        self.assertTrue(logged)
        membership.delete()
        makebills_logger.removeHandler(handler)

    def test_membership_approved_time_multiple_entries(self):
        """
        makebills: approved_time multiple entries
        """
        membership = create_dummy_member('N')
        membership.preapprove(self.user)
        membership.approve(self.user)
        log_change(membership, self.user, change_message="Approved")
        approve_entries = membership.logs.filter(change_message="Approved")

        self.assertIsNotNone(membership.approved)

    def test_no_email_if_membership_fee_zero(self):
        membership = create_dummy_member('N', type='H')
        self.assertEqual(len(mail.outbox), 0)
        membership.preapprove(self.user)
        self.assertEqual(len(mail.outbox), 1)
        mail.outbox = []

        membership.approve(self.user)
        makebills()
        bill = Bill.objects.latest('id')
        self.assertEqual(bill.billingcycle.sum, Decimal('0'))

        from .models import logger as models_logger
        models_logger.setLevel(level=logging.INFO)
        handler = MockLoggingHandler()
        models_logger.addHandler(handler)

        bill.send_as_email()
        self.assertTrue(bill.billingcycle.is_paid)
        self.assertEqual(len(mail.outbox), 0)

        models_logger.removeHandler(handler)
        infos = handler.messages["info"]
        properly_logged = False
        for info in infos:
            if "Bill not sent:" in info:
                properly_logged = True
        self.assertTrue(properly_logged)


class SingleMemberBillingTest(TestCase):
    # http://docs.djangoproject.com/en/dev/topics/testing/#fixture-loading
    fixtures = ['membership_fees.json', 'test_user.json']

    # http://docs.djangoproject.com/en/dev/topics/testing/#django.core.mail.django.core.mail.outbox

    def setUp(self):
        settings.BILLING_CC_EMAIL = None
        self.user = User.objects.get(id=1)
        membership = create_dummy_member('N')
        membership.preapprove(self.user)
        membership.approve(self.user)
        self.membership = membership
        mail.outbox = []

    def tearDown(self):
        CancelledBill.objects.all().delete()
        Bill.objects.all().delete()
        BillingCycle.objects.all().delete()
        self.membership.delete()

    def test_sending(self):
        settings.BILLING_CC_EMAIL = None
        makebills()
        self.assertEqual(len(mail.outbox), 1)
        m = mail.outbox[0]
        self.assertEqual(m.to[0], self.membership.billing_email())
        self.assertEqual(m.from_email, settings.BILLING_FROM_EMAIL)
        self.assertEqual(CancelledBill.objects.count(), 0)

    def test_sending_with_cc(self):
        settings.BILLING_CC_EMAIL = "test@example.com"
        makebills()
        self.assertEqual(len(mail.outbox), 1)
        m = mail.outbox[0]
        self.assertEqual(m.to[0], self.membership.billing_email())
        self.assertEqual(m.from_email, settings.BILLING_FROM_EMAIL)
        self.assertEqual(m.extra_headers['CC'], settings.BILLING_CC_EMAIL)
        self.assertTrue(settings.BILLING_CC_EMAIL in m.bcc)

    def test_expired_cycle(self):
        """makebills: before a cycle expires, a new one is created"""
        cycle = create_billingcycle(self.membership)
        cycle.starts = datetime.now() - timedelta(days=365)
        cycle.ends = datetime.now() + timedelta(days=27)
        cycle.save()

        makebills()

        self.assertEqual(len(mail.outbox), 1)
        self.assertFalse(cycle.last_bill().is_reminder())

    def test_approved_cycle_and_bill_creation(self):
        """makebills: cycle and bill creation"""
        makebills()

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(len(self.membership.billingcycle_set.all()), 1)

        membership2 = create_dummy_member('N')
        membership2.preapprove(self.user)
        membership2.approve(self.user)
        mail.outbox = []
        makebills()

        self.assertEqual(len(membership2.billingcycle_set.all()), 1)
        self.assertEqual(len(mail.outbox), 1)

        c = membership2.billingcycle_set.all()[0]
        self.assertEqual(c.bill_set.count(), 1)
        self.assertEqual(c.last_bill().reminder_count, 0)
        self.assertEqual(CancelledBill.objects.count(), 0)

    def test_new_billing_cycle_with_previous_paid(self):
        """makebills: new billing cycle with previous already paid"""
        m = self.membership

        makebills()
        self.assertEqual(len(m.billingcycle_set.all()), 1)
        self.assertEqual(len(mail.outbox), 1)

        dt = datetime.now()
        c = m.billingcycle_set.all()[0]
        c.end = datetime(dt.year, dt.month, calendar.monthrange(dt.year, dt.month)[1], 23, 59, 59)
        c.save()
        b = c.last_bill()
        b.due_date = datetime(dt.year, dt.month, 1) + timedelta(days = 7)
        b.save()
        b.billingcycle.is_paid = True
        b.billingcycle.save()

        makebills()

        self.assertEqual(len(m.billingcycle_set.all()), 2)
        self.assertEqual(len(mail.outbox), 2)


class ProcountorExportTest(TestCase):
    # Allowable bookkeeping account ids
    BOOK_ACCOUNTS = ['9039', '9037', '9038']

    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        settings.BILLING_CC_EMAIL = None
        self.user = User.objects.get(id=1)
        membership = create_dummy_member('N')
        membership.preapprove(self.user)
        membership.approve(self.user)
        self.membership = membership
        mail.outbox = []
        makebills()
        self.assertEqual(len(mail.outbox), 1)

    def get_procountor_email(self):
        TARGET_EMAIL = 'test@example.com'
        mail_count = len(mail.outbox)
        call_command('procountor_export', '--email', TARGET_EMAIL,
                     stdout=StringIO())
        self.assertEqual(len(mail.outbox), mail_count + 1)
        self.assertListEqual(mail.outbox[-1].to, [TARGET_EMAIL])
        message = mail.outbox[-1]
        return message

    def get_procountor_console(self):
        mail_count = len(mail.outbox)
        out = StringIO()
        call_command('procountor_export', stdout=out)
        self.assertEqual(len(mail.outbox), mail_count)
        return out.getvalue()

    def test_procountor_export_email_contains_csv_attachment(self):
        message = self.get_procountor_email()
        self.assertIsInstance(message, EmailMessage)
        self.assertTrue('Sikteerin Procountor-vienti' in message.subject)
        self.assertEqual(len(message.attachments), 1)
        attach_name, attach_content, attach_mime = message.attachments[0]
        self.assertTrue(attach_name.endswith(".csv"))
        # Disabling this test for now. Django 1.11 don't allow non UTF-8 attachment as text/csv
        # self.assertEquals(attach_mime, 'text/csv')

    def check_procountor_csv_contains_two_lines_per_bill(self):
        message = self.get_procountor_email()
        __, attach_content, __ = message.attachments[0]
        # For every one non-reminder billing cycle we expect two lines of CSV
        billingcycle_count = BillingCycle.objects.count()
        csv_lines = attach_content.splitlines()
        self.assertEqual(len(csv_lines), billingcycle_count * 2)

    def test_procountor_csv_contains_bill(self):
        self.assertEqual(Bill.objects.count(), 1)
        self.check_procountor_csv_contains_two_lines_per_bill()

    def test_procountor_csv_contains_bill_only_and_not_reminder(self):
        self.assertEqual(Bill.objects.count(), 1)
        self.check_procountor_csv_contains_two_lines_per_bill()
        send_reminder(self.membership)
        self.assertEqual(Bill.objects.count(), 2)
        self.assertEqual(BillingCycle.objects.count(), 1)
        self.check_procountor_csv_contains_two_lines_per_bill()

    def test_procountor_csv_format_email(self):
        message = self.get_procountor_email()
        __, attach_content, __ = message.attachments[0]
        self.check_procountor_csv_format(attach_content.decode("iso-8859-1"))

    def test_procountor_csv_format_console(self):
        csv_data = self.get_procountor_console()
        self.check_procountor_csv_format(csv_data)

    def test_procountor_csv_format_organization_member(self):
        membership = create_dummy_member('N', type='O')
        membership.preapprove(self.user)
        membership.approve(self.user)
        makebills()
        csv_data = self.get_procountor_console()
        self.check_procountor_csv_format(csv_data)

    def test_procountor_csv_format_supporting_member(self):
        membership = create_dummy_member('N', type='S')
        membership.preapprove(self.user)
        membership.approve(self.user)
        makebills()
        csv_data = self.get_procountor_console()
        self.check_procountor_csv_format(csv_data)

    def test_procountor_csv_format_honorary_member(self):
        membership = create_dummy_member('N', type='H')
        membership.preapprove(self.user)
        membership.approve(self.user)
        makebills()
        csv_data = self.get_procountor_console()
        self.check_procountor_csv_format(csv_data)

    def check_procountor_csv_format(self, csv_data):
        bill_amounts = {}
        lineitem_totals = {}
        current_bill_id = None
        for csv_line in csv_data.splitlines():
            columns = csv_line.split(";")
            self.assertEqual(len(columns), 44)
            if columns[1-1] != '':
                # Laskutietue

                # Format validity checks first
                (
                    bill_type,                  # 1     X
                    currency_code,              # 2
                    reference_number,           # 3
                    iban_account,               # 4
                    organization_id,            # 5
                    payment_type,               # 6
                    other_party_name,           # 7     (X)
                    delivery_method,            # 8
                    discount_percentage,        # 9
                    includes_vat_code,          # 10
                    cancel_bill_code,           # 11
                    interest_percentage,        # 12
                    bill_date,                  # 13
                    delivery_date,              # 14
                    due_date,                   # 15
                    other_party_address,        # 16
                    billing_address,            # 17    (X)
                    delivery_address,           # 18
                    bill_notes_public,          # 19
                    bill_notes_private,         # 20
                    email_address,              # 21
                    payment_date,               # 22
                    currency_rate,              # 23
                    bill_amount,                # 24
                    vat_percentage,             # 25
                    billing_channel,            # 26
                    e_bill_id,                  # 27    (X)
                    order_reference,            # 28
                    book_by_rows_code,          # 29
                    deprecated_1,               # 30  DEPRECATED Finvoice address
                    deprecated_2,               # 31  DEPRECATED Finvoice address2
                    customer_id,                # 32
                    automatic_billing_code,     # 33
                    attachment_file_name,       # 34
                    contact_person,             # 35
                    other_party_swift,          # 36    (X)
                    e_bill_operator,            # 37    (X)
                    other_party_ovt,            # 38    (X)
                    billing_id,                 # 39
                    factoring_finance_id,       # 40
                    vat_country_code,           # 41
                    language_code,              # 42
                    cash_discount_days,         # 43
                    cash_discount_percentage,   # 44
                    ) = columns
                # 1
                self.assertTrue(bill_type in ['O', 'M', 'T', 'K', 'N'], "Bill type is required")
                # 2
                if currency_code != '':
                    self.assertEqual(currency_code, 'EUR')
                # 3
                if reference_number != '':
                    self.assertTrue(reference_numbers.check_checknumber(reference_number))
                    self.assertTrue(len(reference_number) <= 20)
                # 4
                if iban_account != '':
                    self.assertEqual(iban_account, settings.IBAN_ACCOUNT_NUMBER)
                # 5
                if organization_id != '':
                    self.assertTrue(len(organization_id) <= 40)
                # 6
                if payment_type != '':
                    self.assertTrue(
                        payment_type in ['tilisiirto', 'suoraveloitus', 'suoramaksu', 'clearing',
                                         'luottokorttiveloitus', 'ulkomaanmaksu'])
                # 7
                self.assertTrue(0 < len(other_party_name) <= 80,
                                "Business partner name non-empty")
                # 8
                if delivery_method != '':
                    self.assertTrue(
                        delivery_method in ['postitus', 'verkossa', 'rahtikuljetus', 'kuriiripalvelu', 'vr cargo',
                                            'linja-auto', 'noudettava']
                    )
                # 9
                if discount_percentage != '':
                    self.assertTrue(0 <= float(discount_percentage) <= 100)
                # 10
                if includes_vat_code != '':
                    self.assertTrue(includes_vat_code in ['t', 'f'])
                # 11
                if cancel_bill_code != '':
                    self.assertTrue(cancel_bill_code in ['t', 'f'])
                # 12
                if interest_percentage != '':
                    self.assertTrue(0 <= float(interest_percentage) <= 100)
                # 13
                if bill_date != '':
                    bill_date = datetime.strptime(bill_date, "%d.%m.%Y")
                # 14
                if delivery_date != '':
                    delivery_date = datetime.strptime(delivery_date, "%d.%m.%Y")
                # 15
                if due_date != '':
                    due_date = datetime.strptime(due_date, "%d.%m.%Y")
                # 16
                if other_party_address != '':
                    self.assertTrue(len(other_party_address) <= 255)
                    _parts = other_party_address.split("\\")
                    if len(_parts) == 5:
                        _tarkenne, _katuosoite, _postinumero, _kaupunki, _maakoodi = _parts
                    elif len(_parts) == 4:
                        _tarkenne = None
                        _katuosoite, _postinumero, _kaupunki, _maakoodi = _parts
                # 17
                if billing_channel == '2' or billing_address != '':
                    self.assertTrue(len(billing_address) <= 255)
                    _parts = billing_address.split("\\")
                    if len(_parts) == 6:
                        _nimi, _tarkenne, _katuosoite, _postinumero, _kaupunki, _maakoodi = _parts
                    elif len(_parts) == 5:
                        _tarkenne = None
                        _nimi, _katuosoite, _postinumero, _kaupunki, _maakoodi = _parts
                # 18
                if delivery_address != '':
                    self.assertTrue(len(delivery_address) <= 255)
                    _parts = delivery_address.split("\\")
                    if len(_parts) == 6:
                        _nimi, _tarkenne, _katuosoite, _postinumero, _kaupunki, _maakoodi = _parts
                    elif len(_parts) == 5:
                        _tarkenne = None
                        _nimi, _katuosoite, _postinumero, _kaupunki, _maakoodi = _parts
                # 19
                if bill_notes_public != '':
                    self.assertTrue(len(bill_notes_public) <= 500)
                # 20
                if bill_notes_private != '':
                    self.assertTrue(len(bill_notes_private) <= 500)
                # 21
                if email_address != '':
                    self.assertTrue('@' in email_address)
                    self.assertTrue(len(email_address) <= 80)
                # 22
                if payment_date != '':
                    payment_date = datetime.strptime(bill_date, "%d.m.%Y")
                # 23
                if currency_rate != '':
                    float(currency_rate)
                # 24
                self.assertTrue(len(bill_amount) > 0, "Bill total amount non-empty")
                bill_amount = float(bill_amount)
                # 25
                if vat_percentage != '':
                    int(vat_percentage)
                # 26
                if billing_channel != '':
                    self.assertTrue(billing_channel in ['1', '2', '3', '6'],
                                    "Billing channel type known integer")
                else:
                    billing_channel = None
                # 27
                if billing_channel == '3':  # Verkkolasku
                    self.assertTrue(len(e_bill_id) > 0)
                # 28
                self.assertTrue(len(order_reference) <= 255)
                # 29
                if book_by_rows_code != '':
                    self.assertTrue(book_by_rows_code in ['t', 'f'])
                # 30, 31
                self.assertEqual(deprecated_1, '', "Legacy columns, empty")
                self.assertEqual(deprecated_2, '', "Legacy columns, empty")
                # 32
                if customer_id != '':
                    self.assertTrue(len(customer_id) <= 40)
                # 33
                if automatic_billing_code != '':
                    self.assertTrue(automatic_billing_code in ['X', 'M'])
                # 34
                self.assertEqual(attachment_file_name, '', 'Attachments not supported')
                # 35
                if contact_person != '':
                    self.assertTrue(len(contact_person) < 255)
                # 36
                if payment_type == 'ulkomaanmaksu' or other_party_swift != '':
                    self.assertTrue(8 <= len(other_party_swift) <= 11)
                # 37, 38
                if billing_channel == '3' or other_party_ovt:
                    self.assertTrue(12 <= len(other_party_ovt) <= 17)
                    self.assertTrue(e_bill_operator)
                # 39
                self.assertTrue(billing_id)
                # 40 factoring financing ignored
                # 41
                self.assertEqual(vat_country_code, '')
                # 42
                if language_code != '':
                    self.assertTrue(language_code in ['1', '2', '3', '4'])
                # 43
                if cash_discount_days != '':
                    self.assertEqual(cash_discount_days, '0')
                # 44
                if cash_discount_percentage != '':
                    self.assertEqual(cash_discount_percentage, '0')

                # Specific checks
                current_bill_id = billing_id
                if cancel_bill_code == 't':
                    # bill
                    self.assertIsNone(bill_amounts.get(billing_id),
                                      "Same bill id occurs twice")
                    self.assertTrue(float(bill_amount) > 0, "Total amount is positive")
                    bill_amounts[current_bill_id] = bill_amount
                else:
                    # cancel bill
                    self.assertTrue(float(bill_amount) < 0, "Total amount is negative")
                self.assertEqual(billing_channel, '6', "Billing channel is 6: do not send")
                self.assertTrue(Bill.objects.filter(id=int(current_bill_id)).exists(),
                                "Bill for bill ID exists")
            else:
                # Laskurivitietue
                (
                    empty,                      # 1
                    product_description,        # 2
                    product_code,               # 3
                    unit_count,                 # 4
                    unit_type,                  # 5
                    unit_price,                 # 6
                    discount_percentage,        # 7
                    vat_percentage,             # 8
                    line_comment,               # 9
                    order_reference,            # 10
                    customer_order_reference,   # 11
                    order_confirmation,         # 12
                    shipping_list_number,       # 13
                    book_account                # 14
                ) = columns[:14]
                # 1
                self.assertEqual(empty, '')
                self.assertTrue(len(product_description) <= 80)
                self.assertTrue(len(product_code) <= 80)
                unit_count = float(unit_count)
                unit_price = float(unit_price)
                discount_percentage = float(discount_percentage)*0.01 if discount_percentage else 0
                vat_percentage = int(vat_percentage) if columns[8-1] else 0
                self.assertTrue(book_account in self.BOOK_ACCOUNTS)
                line_amount = unit_count * unit_price * (1.0-discount_percentage)
                if unit_count > 0:  # Ignore cancel bills
                    lineitem_totals[current_bill_id] = lineitem_totals.get(current_bill_id, 0.0) + line_amount
        items_for_wrong_bill = set(bill_amounts.keys()).difference(list(lineitem_totals.keys()))
        self.assertEqual(len(items_for_wrong_bill), 0, "Line item bill IDs must match bill IDs")
        for bill_id, amount in list(bill_amounts.items()):
            self.assertEqual(amount, lineitem_totals[bill_id])

    def test_procountor_csv_format_cancelled_bill(self):
        self.membership.dissociate(self.user)
        message = self.get_procountor_email()
        __, attach_content, __ = message.attachments[0]
        self.check_procountor_csv_format(attach_content.decode("iso-8859-1"))

    def test_send_cancelledbill_deleted_member(self):
        self.membership.request_dissociation(self.user)
        self.membership.dissociate(self.user)
        self.assertEqual(CancelledBill.objects.count(), 1)
        self.membership.delete_membership(self.user)
        makebills()
        result_csv = create_csv(mark_cancelled=True)
        self.assertEqual(len(result_csv.splitlines()), 4, "Creating cancelled bill csv failed")
        self.check_procountor_csv_format(result_csv)

    def test_send_cancelledbill_dissociated_member(self):
        self.membership.request_dissociation(self.user)
        self.membership.dissociate(self.user)
        self.assertEqual(CancelledBill.objects.count(), 1)
        makebills()
        result_csv = create_csv(mark_cancelled=True)
        self.assertEqual(len(result_csv.splitlines()), 4, "Creating cancelled bill csv failed")
        self.check_procountor_csv_format(result_csv)

    def test_csv_text(self):
        self.assertEqual(csv_text('Katu 1'), 'Katu 1')
        self.assertEqual(csv_text('1234567890\nPL 123'), '1234567890, PL 123')
        self.assertEqual(csv_text('1234567890\r\n\r\n  PL 123 \n'), '1234567890, PL 123')
        self.assertEqual(csv_text('Yhdistys ry;Förening rf'), 'Yhdistys ry,Förening rf')
        self.assertEqual(csv_text('Kerho "Testi" ry'), "Kerho 'Testi' ry")
        self.assertEqual(csv_text('A\\B'), 'A\\B')
        self.assertEqual(csv_text('A\\B', address_part=True), 'A/B')
        self.assertEqual(csv_text(None), '')

    def test_special_characters_do_not_break_export(self):
        """The CSV has no quoting, so these used to stop the whole export"""
        contact = self.membership.get_billing_contact()
        contact.street_address = '1234567890\nPL 123'
        contact.last_name = 'Meikä;läinen "Matti"'
        contact.post_office = 'Oulu\\Uleåborg'
        contact.save()
        result_csv = create_csv()
        lines = result_csv.splitlines()
        self.assertEqual(len(lines), 2, "A bill is two lines, whatever the address contains")
        self.check_procountor_csv_format(result_csv)
        cells = lines[0].split(';')
        self.assertEqual(len(cells), len(lines[1].split(';')))
        address = cells[16].split('\\')
        self.assertEqual(len(address), 5, "Name, street, postal code, post office and country")
        self.assertEqual(address[1], '1234567890, PL 123')
        self.assertEqual(address[3], 'Oulu/Uleåborg')
        self.assertIn("Meikä,läinen 'Matti'", cells[6])


class SingleMemberBillingModelsTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        settings.ENABLE_REMINDERS = True
        settings.BILL_DAYS_TO_DUE = 5
        self.user = User.objects.get(id=1)
        membership = create_dummy_member('N')
        membership.preapprove(self.user)
        membership.approve(self.user)
        self.membership = membership
        makebills()
        self.cycle = BillingCycle.objects.get(membership=self.membership)
        self.bill = self.cycle.bill_set.order_by('due_date')[0]

    def tearDown(self):
        CancelledBill.objects.all().delete()
        self.bill.delete()
        self.cycle.delete()
        self.membership.delete()

    def test_bill_is_reminder(self):
        """models.bill.is_reminder()"""
        reminder_bill = send_reminder(self.membership)
        self.assertTrue(reminder_bill.is_reminder())
        self.assertEqual(reminder_bill.reminder_count, 1)
        self.assertFalse(self.bill.is_reminder())
        self.assertEqual(self.bill.reminder_count, 0)
        reminder_bill.delete()

    def test_billing_cycle_last_bill(self):
        """models.Bill.last_bill()"""
        reminder_bill = send_reminder(self.membership)
        last_bill = self.cycle.bill_set.latest("due_date")
        self.assertEqual(last_bill.id, reminder_bill.id)
        self.assertNotEqual(last_bill.id, self.bill.id)
        reminder_bill.delete()

    def test_billing_cycle_is_last_bill_late(self):
        """models.Bill.is_last_bill_late()"""
        self.assertFalse(self.cycle.is_last_bill_late())
        self.bill.due_date = datetime.now() - timedelta(days=1)
        self.bill.save()
        self.assertTrue(self.cycle.is_last_bill_late())
        self.bill.billingcycle.is_paid = True
        self.bill.billingcycle.save()
        self.cycle = BillingCycle.objects.get(membership=self.membership)
        self.assertFalse(self.cycle.is_last_bill_late())

    def test_billing_payment_attach(self):
        """models.Payment.attach_to_cycle()"""
        self.assertFalse(self.cycle.is_paid)
        p1 = Payment(billingcycle=None, amount=self.cycle.sum/2, payment_day=datetime.now(),
             transaction_id="test_billing_payment_attach_1")
        p1.save()
        p2 = Payment(billingcycle=None, amount=self.cycle.sum/2+1, payment_day=datetime.now(),
             transaction_id="test_billing_payment_attach_2")
        p2.save()
        p1.attach_to_cycle(self.cycle)
        self.assertFalse(self.cycle.is_paid)
        p2.attach_to_cycle(self.cycle)
        self.assertTrue(self.cycle.is_paid)
        self.assertRaises(PaymentAttachedError, p1.attach_to_cycle, self.cycle)
        p2.detach_from_cycle()
        self.assertFalse(self.cycle.is_paid)
        p1.detach_from_cycle()
        p1.detach_from_cycle() # Nop

    def test_billingcycle_is_cancelled(self):
        self.assertEqual(self.membership.billingcycle_set.first().is_cancelled(), False,
                         "Member billingcycle.is_cancelled didn't return False")
        self.membership.request_dissociation(self.user)
        self.membership.dissociate(self.user)
        self.assertEqual(self.membership.billingcycle_set.first().is_cancelled(), True,
                         "Member billingcycle.is_cancelled returned didn't return True")


class CanSendReminderTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)
        membership = create_dummy_member('N')
        membership.preapprove(self.user)
        membership.approve(self.user)
        self.membership = membership
        makebills()
        self.cycle = BillingCycle.objects.get(membership=self.membership)
        self.bill = self.cycle.bill_set.order_by('due_date')[0]
        settings.ENABLE_REMINDERS = True

    def test_can_send_reminder(self):
        handler = MockLoggingHandler()
        makebills_logger.addHandler(handler)
        now = datetime.now()
        can_send = can_send_reminder(now, Payment.latest_payment_date())
        self.assertFalse(can_send, "Should fail if no payments exist")
        criticals = len(handler.messages['critical'])
        self.assertEqual(criticals, 1, "One log message")
        makebills_logger.removeHandler(handler)

        handler = MockLoggingHandler()
        makebills_logger.addHandler(handler)
        month_ago = datetime.now() - timedelta(days=30)
        p = Payment(billingcycle=self.cycle, amount=5, payment_day=month_ago,
            transaction_id="test_can_send_reminder_1")
        p.save()
        two_weeks_ago = datetime.now() - timedelta(days=14)
        can_send = can_send_reminder(two_weeks_ago, Payment.latest_payment_date())
        self.assertFalse(can_send, "Should fail if payment is old")
        criticals = len(handler.messages['critical'])
        self.assertEqual(criticals, 0, "No critical log messages, got %d" % criticals)
        makebills_logger.removeHandler(handler)

        p = Payment(billingcycle=self.cycle, amount=5, payment_day=now,
            transaction_id="test_can_send_reminder_2")
        p.save()
        can_send = can_send_reminder(month_ago, Payment.latest_payment_date())
        self.assertTrue(can_send, "Should be true with recent payment")


class CSVNoMembersTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def test_file_reading(self):
        """csvbills: test data should have 3 payments, none of which match"""
        with open_test_data("csv-test.csv") as f:
            process_op_csv(f)

        payment_count = Payment.objects.count()
        error = "There should be 3 non-negative payments in the testdata"
        self.assertEqual(payment_count, 3, error)

        no_cycle_q = Q(billingcycle=None)
        nomatch_payments = Payment.objects.filter(~no_cycle_q).count()
        error = "No payments should match without any members in db"
        self.assertEqual(nomatch_payments, 0, error)


class CSVReadingTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)
        membership = create_dummy_member('N', mid=11)
        membership.preapprove(self.user)
        membership.approve(self.user)
        cycle_start = datetime(2010, 6, 6)
        self.cycle = BillingCycle(membership=membership, start=cycle_start)
        self.cycle.save()
        self.bill = Bill(billingcycle=self.cycle)
        self.bill.save()

    def test_import_data(self):
        no_cycle_q = Q(billingcycle=None)

        with open_test_data("csv-test.csv") as f:
            process_op_csv(f)
        payment_count = Payment.objects.filter(~no_cycle_q).count()
        error = "The payment in the sample file should have matched"
        self.assertEqual(payment_count, 1, error)
        payment = Payment.objects.filter(billingcycle=self.cycle).latest("payment_day")
        cycle = BillingCycle.objects.get(pk=self.cycle.pk)
        self.assertEqual(cycle.reference_number, payment.reference_number)
        self.assertTrue(cycle.is_paid)

    def test_duplicate_payment(self):
        no_cycle_q = Q(billingcycle=None)

        with open_test_data("csv-test-duplicate.csv") as f:
            process_op_csv(f)
        payment_match_count = Payment.objects.filter(~no_cycle_q).count()
        error = "The payment in the sample file should have matched"
        self.assertEqual(payment_match_count, 1, error)
        self.assertEqual(Payment.objects.count(), 2)
        payment = Payment.objects.filter(billingcycle=self.cycle).latest("payment_day")
        cycle = BillingCycle.objects.get(pk=self.cycle.pk)
        self.assertEqual(cycle.reference_number, payment.reference_number)
        self.assertTrue(cycle.is_paid)

    def test_future_payment(self):
        error = "Should fail on payment in the future"
        with open_test_data("csv-future.csv") as f:
            self.assertRaises(PaymentFromFutureException, process_op_csv, f)

    def test_csv_header_processing(self):
        error = "Should fail on invalid header"
        with open_test_data("csv-invalid.csv") as f:
            self.assertRaises(RequiredFieldNotFoundException, process_op_csv, f)
        with open_test_data("csv-test.csv") as f:
            process_op_csv(f)  # Valid csv should not raise header error


class ProcountorCSVNoMembersTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def test_file_reading(self):
        """csvbills: test data should have 3 payments, none of which match"""
        with open_test_data("procountor-csv-test.csv") as f:
            process_procountor_csv(f)

        payment_count = Payment.objects.count()
        error = "There should be 3 non-negative payments in the testdata"
        self.assertEqual(payment_count, 3, error)

        no_cycle_q = Q(billingcycle=None)
        nomatch_payments = Payment.objects.filter(~no_cycle_q).count()
        error = "No payments should match without any members in db"
        self.assertEqual(nomatch_payments, 0, error)


class ProcountorCSVReadingTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)
        membership = create_dummy_member('N', mid=11)
        membership.preapprove(self.user)
        membership.approve(self.user)
        cycle_start = datetime(2014, 9, 6)
        self.cycle = BillingCycle(membership=membership, start=cycle_start)
        self.cycle.save()
        self.bill = Bill(billingcycle=self.cycle)
        self.bill.save()

    def test_import_data(self):
        no_cycle_q = Q(billingcycle=None)

        with open_test_data("procountor-csv-test.csv") as f:
            process_procountor_csv(f)
        payment_count = Payment.objects.filter(~no_cycle_q).count()
        error = "The payment in the sample file should have matched"
        self.assertEqual(payment_count, 1, error)
        payment = Payment.objects.filter(billingcycle=self.cycle).latest("payment_day")
        cycle = BillingCycle.objects.get(pk=self.cycle.pk)
        self.assertEqual(cycle.reference_number, payment.reference_number)
        self.assertTrue(cycle.is_paid)

    def test_duplicate_payment(self):
        no_cycle_q = Q(billingcycle=None)

        with open_test_data("procountor-csv-duplicate.csv") as f:
            process_procountor_csv(f)
        payment_match_count = Payment.objects.filter(~no_cycle_q).count()
        error = "The payment in the sample file should have matched"
        self.assertEqual(payment_match_count, 1, error)
        self.assertEqual(Payment.objects.count(), 2)
        payment = Payment.objects.filter(billingcycle=self.cycle).latest("payment_day")
        cycle = BillingCycle.objects.get(pk=self.cycle.pk)
        self.assertEqual(cycle.reference_number, payment.reference_number)
        self.assertTrue(cycle.is_paid)

    def test_future_payment(self):
        error = "Should fail on payment in the future"
        with open_test_data("procountor-csv-future.csv") as f:
            self.assertRaises(PaymentFromFutureException, process_procountor_csv, f)

    def test_csv_header_processing(self):
        error = "Should fail on invalid header"
        with open_test_data("procountor-csv-invalid.csv") as f:
            self.assertRaises(RequiredFieldNotFoundException, process_procountor_csv, f)
        with open_test_data("procountor-csv-test.csv") as f:
            try:
                process_procountor_csv(f)
            except RequiredFieldNotFoundException:
                self.fail("Valid csv should not raise header error.")

    def test_csv_with_null_fields(self):
        with open_test_data("procountor-csv-null-fields.csv") as f:
            process_procountor_csv(f)
        payment_count = Payment.objects.count()
        self.assertEqual(payment_count, 1, "CSV should have contained 1 payment")


class LoginRequiredTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        membership_o = create_dummy_member('N', type='P')
        membership_o.type = 'P'
        membership_o.save()
        user = User.objects.get(id=1)
        membership_o.preapprove(user)
        membership_o.approve(user)
        self.urls = ['/membership/memberships/new/',
                     '/membership/memberships/preapproved/',
                     '/membership/memberships/preapproved-plain/',
                     '/membership/memberships/approved/',
                     '/membership/memberships/approved-emails/',
                     '/membership/memberships/deleted/',
                     '/membership/memberships/convert_to_an_organization/%s/' % membership_o.id,
                     '/membership/memberships/',
                     '/membership/bills/unpaid/',
                     '/membership/bills/',
                     '/membership/payments/unknown/',
                     '/membership/payments/ignored/',
                     '/membership/payments/',
                     '/membership/testemail/',
                     ]


    def test_views_with_login(self):
        """Request a page that is protected with @login_required"""

        # Get the page without logging in. Should result in 302.
        for url in self.urls:
            response = self.client.get(url)
            self.assertRedirects(response, '/login/?next=%s' % url,
                                 msg_prefix="Site %s did not redirect to login" % url
                                 )

        login = self.client.login(username='admin', password='dhtn')
        self.assertTrue(login, 'Could not log in')

        # Request a page that requires a login
        for url in self.urls:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, msg="Site %s did not return code 200" % url)
            self.assertEqual(response.context['user'].username, 'admin')


class TrustedHostTest(TestCase):
    def setUp(self):
        self.urls = ['/membership/admtool/1',
                     '/membership/admtool/lookup/alias/test',
                     '/membership/metrics/',
                     '/membership/public_memberlist/',
                     '/membership/unpaid_members/',
                     ]
        self.oldhosts = settings.TRUSTED_HOSTS

    def tearDown(self):
        settings.TRUSTED_HOSTS = self.oldhosts

    def test_views_with_ipaddr(self):
        """Request a page that is protected with @login_required"""

        # Get the page with an untrusted address 403.
        settings.TRUSTED_HOSTS = ['13.13.13.13']
        for url in self.urls:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 403)

        settings.TRUSTED_HOSTS = ['127.0.0.1']
        # Request a page that requires a trusted client address
        for url in self.urls:
            response = self.client.get(url)
            # Code should be 404 or 200
            if response.status_code == 404:
                continue
            self.assertEqual(response.status_code, 200)


class ContactTest(TestCase):

    def test_short_homepage(self):
        c = Contact(first_name="Aa", given_names="Aa", last_name="Bb")
        c.homepage = "www.kapsi.fi"
        c.save()
        self.assertEqual(c.homepage, "http://www.kapsi.fi")

    def test_short_homepage_create(self):
        c = Contact.objects.create(first_name="Aa", given_names="Aa",
            last_name="Bb", homepage = "www.kapsi.fi")
        c = Contact.objects.get(pk=c.pk)
        self.assertEqual(c.homepage, "http://www.kapsi.fi")

    def test_proper_homepage(self):
        c = Contact(first_name="Aa", given_names="Aa", last_name="Bb")
        c.homepage = "http://www.kapsi.fi"
        c.save()
        self.assertEqual(c.homepage, "http://www.kapsi.fi")

    def test_proper_secure_homepage(self):
        c = Contact(first_name="Aa", given_names="Aa", last_name="Bb")
        c.homepage = "https://www.kapsi.fi"
        c.save()
        self.assertEqual(c.homepage, "https://www.kapsi.fi")


class JuniorMemberApplicationTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.post_data = {
            "first_name": "Yrjö",
            "given_names": "Yrjö Kapsi",
            "last_name": "Äikäs",
            "street_address": "Vasagatan 9",
            "postal_code": "90230",
            "post_office": "VAASA",
            "phone": "0123123123",
            "sms": "0123123123",
            "email": "veijo.invalid@valpas.kapsi.fi",
            "homepage": "",
            "nationality": "Suomi",
            "country": "Suomi",
            "municipality": "Vaasa",
            "extra_info": "Mää oon testikäyttäjä.",
            "unix_login": "luser",
            "birth_year": "1993",
            "email_forward": "y.aikas",
            "mysql_database": "yes",
            "postgresql_database": "yes",
            "login_vhost": "yes",
    }

    def test_do_application_is_junior_1(self):
        post_data = dict(self.post_data)  # Copy data
        post_data['birth_year'] = str(datetime.now().year - 1)
        response = self.client.post('/membership/application/person/', post_data)
        self.assertRedirects(response, '/membership/application/person/success/')
        new = Membership.objects.latest("id")
        self.assertEqual(new.type, "J")

    def test_do_application_is_junior_20(self):
        post_data = dict(self.post_data)  # Copy data
        post_data['birth_year'] = str(datetime.now().year - 20)
        response = self.client.post('/membership/application/person/', post_data)
        self.assertRedirects(response, '/membership/application/person/success/')
        new = Membership.objects.latest("id")
        self.assertEqual(new.type, "J")

    def test_do_application_not_junior(self):
        post_data = dict(self.post_data)  # Copy data
        post_data['birth_year'] = str(datetime.now().year - 21)
        response = self.client.post('/membership/application/person/', post_data)
        self.assertRedirects(response, '/membership/application/person/success/')
        new = Membership.objects.latest("id")
        self.assertEqual(new.type, "P")


class MemberApplicationTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)
        self.post_data = {
            "first_name": "Yrjö",
            "given_names": "Yrjö Kapsi",
            "last_name": "Äikäs",
            "street_address": "Vasagatan 9",
            "postal_code": "90230",
            "post_office": "VAASA",
            "phone": "0123123123",
            "sms": "0123123123",
            "email": "veijo.invalid@valpas.kapsi.fi",
            "homepage": "",
            "nationality": "Suomi",
            "country": "Suomi",
            "municipality": "Vaasa",
            "extra_info": "Mää oon testikäyttäjä.",
            "unix_login": "luser",
            "birth_year": "1993",
            "email_forward": "y.aikas",
            "mysql_database": "yes",
            "postgresql_database": "yes",
            "login_vhost": "yes",
        }

    def test_do_application(self):
        response = self.client.post('/membership/application/person/', self.post_data)
        self.assertRedirects(response, '/membership/application/person/success/')
        new = Membership.objects.latest("id")
        self.assertEqual(new.person.first_name, "Yrjö")


    def test_do_application_with_empty_phone_number(self):
        self.post_data['phone'] = ''
        response = self.client.post('/membership/application/person/', self.post_data)
        self.assertEqual(response.status_code, 200)
        self.assertFormError(response.context['form'], 'phone', _('This field is required.'))

    def test_do_application_with_empty_sms_number(self):
        self.post_data['sms'] = ''
        response = self.client.post('/membership/application/person/', self.post_data)
        self.assertEqual(response.status_code, 200)
        self.assertFormError(response.context['form'], 'sms', _('This field is required.'))

    def test_redundant_email_alias(self):
        self.post_data['unix_login'] = 'fnamelname'
        self.post_data['email_forward'] = 'fname.lname'
        response = self.client.post('/membership/application/person/', self.post_data)
        self.assertRedirects(response, '/membership/application/person/success/')
        new = Membership.objects.latest("id")
        self.assertEqual(new.person.first_name, "Yrjö")

    def test_clean_ajax_output(self):
        post_data = self.post_data.copy()
        post_data['first_name'] = '<b>Yrjö</b>'
        post_data['extra_info'] = '<iframe src="https://www.kapsi.fi" width=200 height=100></iframe>'
        response = self.client.post('/membership/application/person/', post_data)
        self.assertRedirects(response, '/membership/application/person/success/')
        new = Membership.objects.latest("id")
        self.assertEqual(new.person.first_name, "<b>Yrjö</b>")

        login = self.client.login(username='admin', password='dhtn')
        self.assertTrue(login, 'Could not log in')
        json_response = self.client.post('/membership/application/handle_json/',
                                         json.dumps({"requestType": "MEMBERSHIP_DETAIL", "payload": new.id}),
                                         content_type="application/json")
        self.assertEqual(json_response.status_code, 200)
        json_dict = json.loads(json_response.content)
        self.assertEqual(json_dict['contacts']['person']['first_name'],
                         '&lt;b&gt;Yrjö&lt;/b&gt;')
        self.assertEqual(json_dict['extra_info'],
                         '&lt;iframe src=&quot;https://www.kapsi.fi&quot; width=200 height=100&gt;&lt;/iframe&gt;')

    def _validate_alias(self, alias):
        json_response = self.client.post('/membership/application/handle_json/',
            json.dumps({"requestType": "VALIDATE_ALIAS", "payload": alias}),
                       content_type="application/json")
        self.assertEqual(json_response.status_code, 200)
        json_dict = json.loads(json_response.content)
        return json_dict

    def test_validate_alias_ajax(self):
        m = create_dummy_member('A')
        m.save()
        alias = Alias(name='validalias', owner=m)
        alias.save()
        result = self._validate_alias('usernotfound')
        self.assertEqual(result['exists'], False)
        self.assertEqual(result['valid'], True)
        result = self._validate_alias('user-')
        self.assertEqual(result['exists'], False)
        self.assertEqual(result['valid'], False)
        result = self._validate_alias('validalias')
        self.assertEqual(result['exists'], True)
        self.assertEqual(result['valid'], True)
        alias.delete()


class InvoicingDetailsTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)
        self.m = create_dummy_member('N', type='O')
        self.m.organization_registration_number = '1234567-1'
        self.m.save()
        self.url = reverse('invoicing_details_edit', args=[self.m.id])
        self.post = {'channel': 'I', 'einvoice_address': '003712345671', 'einvoice_operator': '003721291126',
                     'buyer_reference': 'VSK1234'}

    def details(self, **kwargs):
        return InvoicingDetails(membership=self.m, **kwargs)

    def test_member_without_details_is_fine(self):
        self.assertFalse(InvoicingDetails.objects.filter(membership=self.m).exists())
        self.details().full_clean()

    def test_address_and_operator_go_together(self):
        with self.assertRaises(ValidationError) as cm:
            self.details(einvoice_address='003712345671').full_clean()
        self.assertIn('einvoice_operator', cm.exception.message_dict)
        with self.assertRaises(ValidationError) as cm:
            self.details(einvoice_operator='NDEAFIHH').full_clean()
        self.assertIn('einvoice_address', cm.exception.message_dict)
        self.details(einvoice_address='003712345671', einvoice_operator='NDEAFIHH').full_clean()

    def test_einvoice_channel_needs_address(self):
        with self.assertRaises(ValidationError) as cm:
            self.details(channel='I').full_clean()
        self.assertIn('channel', cm.exception.message_dict)

    def test_einvoice_only_needs_einvoice_channel(self):
        with self.assertRaises(ValidationError) as cm:
            self.details(channel='E', einvoice_only=True).full_clean()
        self.assertIn('einvoice_only', cm.exception.message_dict)

    def test_no_paper_channel(self):
        with self.assertRaises(ValidationError):
            self.details(channel='P').full_clean()

    def test_address_format(self):
        for bad in ['0037', '0037 1234 5671 x!', 'a' * 36]:
            with self.assertRaises(ValidationError, msg=bad):
                self.details(einvoice_address=bad, einvoice_operator='NDEAFIHH').full_clean()

    def test_spaces_removed_and_upper_cased(self):
        d = self.details(einvoice_address='fi12 3456 7890 1234 56', einvoice_operator='ndeafihh')
        d.full_clean()
        self.assertEqual(d.einvoice_address, 'FI1234567890123456')
        self.assertEqual(d.einvoice_operator, 'NDEAFIHH')

    def test_references_are_single_line(self):
        with self.assertRaises(ValidationError):
            self.details(buyer_reference='a;b').full_clean()
        with self.assertRaises(ValidationError):
            self.details(contact_person='a\nb').full_clean()

    def test_ovt_warning(self):
        ok = self.details(einvoice_address='003712345671', einvoice_operator='003721291126')
        self.assertIsNone(ok.einvoice_address_warning())
        other = self.details(einvoice_address='003776543210', einvoice_operator='003721291126')
        self.assertIsNotNone(other.einvoice_address_warning())
        bank = self.details(einvoice_address='FI1234567890123456', einvoice_operator='NDEAFIHH')
        self.assertIsNone(bank.einvoice_address_warning())

    def test_edit_requires_login(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response['Location'])

    def test_edit_page_creates_details_and_logs(self):
        self.client.login(username='admin', password='dhtn')
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(InvoicingDetails.objects.filter(membership=self.m).exists(),
                         "Looking at the page must not create anything")
        response = self.client.post(self.url, self.post)
        self.assertRedirects(response, self.url)
        d = InvoicingDetails.objects.get(membership=self.m)
        self.assertEqual(d.channel, 'I')
        self.assertEqual(d.buyer_reference, 'VSK1234')
        self.assertEqual(d.logs.count(), 1)

        self.post['buyer_reference'] = 'VSK9999'
        self.client.post(self.url, self.post)
        d.refresh_from_db()
        self.assertEqual(d.buyer_reference, 'VSK9999')
        self.assertEqual(d.logs.count(), 2)
        self.assertIn("'VSK1234' => 'VSK9999'", d.logs.order_by('-id')[0].change_message)

    def test_edit_page_accepts_codes_with_spaces(self):
        self.client.login(username='admin', password='dhtn')
        self.post['einvoice_address'] = '0037 1234 5671'
        self.post['einvoice_operator'] = 'ndeafihh'
        self.assertRedirects(self.client.post(self.url, self.post), self.url)
        d = InvoicingDetails.objects.get(membership=self.m)
        self.assertEqual((d.einvoice_address, d.einvoice_operator), ('003712345671', 'NDEAFIHH'))

    def test_edit_page_refuses_half_filled(self):
        self.client.login(username='admin', password='dhtn')
        del self.post['einvoice_operator']
        response = self.client.post(self.url, self.post)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(InvoicingDetails.objects.filter(membership=self.m).exists())

    def test_member_page_links(self):
        self.client.login(username='admin', password='dhtn')
        response = self.client.get(reverse('membership_edit', args=[self.m.id]))
        self.assertContains(response, self.url)
        self.assertContains(response, 'https://tietopalvelu.ytj.fi/?id=1234567-1')
        self.assertContains(response, 'https://verkkolaskuosoite.fi/client/#/?searchText=1234567-1')
        self.assertContains(response, 'rel="noreferrer noopener"')
        self.assertEqual(response['Referrer-Policy'], 'same-origin')

    def test_payment_term(self):
        other = create_dummy_member('N')
        for m in (self.m, other):
            m.preapprove(self.user)
            m.approve(self.user)
        self.assertEqual(self.m.bill_days_to_due(), settings.BILL_DAYS_TO_DUE)
        self.details(payment_term_days=21).save()
        self.assertEqual(self.m.bill_days_to_due(), 21)
        makebills()

        def days(membership):
            bill = Bill.objects.get(billingcycle__membership=membership)
            return (bill.due_date.date() - bill.created.date()).days

        self.assertEqual(days(self.m), 21)
        self.assertEqual(days(other), settings.BILL_DAYS_TO_DUE)
        bill = Bill.objects.get(billingcycle__membership=self.m)
        self.assertIn(bill.due_date.strftime('%d.%m.%Y'), create_csv())

        with self.assertRaises(ValidationError):
            self.details(payment_term_days=0).full_clean()
        with self.assertRaises(ValidationError):
            self.details(payment_term_days=365).full_clean()

    def test_allocation_warning(self):
        self.assertIsNone(self.details(buyer_reference='VSK1234', agreement_number='HS-1').allocation_warning())
        both = self.details(buyer_reference='VSK1234', accounting_reference='TK1234')
        self.assertIsNotNone(both.allocation_warning())
        both.save()
        self.client.login(username='admin', password='dhtn')
        for attempt in range(2):
            response = self.client.get(self.url)
            self.assertEqual(len(response.context['warnings']), 1, "Shown each time the page is opened")
            self.assertContains(response, 'class="alert"')

    def test_member_details_json(self):
        info = serializable_membership_info(self.m)
        self.assertEqual(info['invoicing']['einvoice_address'], '')
        self.assertEqual(info['invoicing']['billing_email'], self.m.organization.email)
        self.details(einvoice_address='003712345671', einvoice_operator='003721291126', channel='I',
                     buyer_reference='<b>VSK</b>').save()
        c = self.m.organization
        c.street_address = '1234567890\nPL <123>'
        c.save()
        info = serializable_membership_info(self.m)
        self.assertEqual(info['invoicing']['einvoice_address'], '003712345671')
        self.assertEqual(info['invoicing']['einvoice_operator'], '003721291126')
        self.assertEqual(info['invoicing']['buyer_reference'], '&lt;b&gt;VSK&lt;/b&gt;')
        self.assertEqual(info['contacts']['organization']['street_address'], '1234567890<br />PL &lt;123&gt;')
        json.dumps(info)

    def test_example_bill_pdf(self):
        url = reverse('bill_preview_pdf', args=[self.m.id])
        self.assertEqual(self.client.get(url).status_code, 302, "Login required")
        self.client.login(username='admin', password='dhtn')
        before = (BillingCycle.objects.count(), Bill.objects.count(), len(mail.outbox))
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertTrue(response.content.startswith(b'%PDF'))
        self.assertEqual((BillingCycle.objects.count(), Bill.objects.count(), len(mail.outbox)), before,
                         "The example bill must not create or send anything")
        self.assertContains(self.client.get(self.url), url)

    def test_example_bill_link_only_where_billing_is_edited(self):
        url = reverse('bill_preview_pdf', args=[self.m.id])
        tech = Contact.objects.create(last_name='Tekniikka', email='t@example.com')
        self.m.tech_contact = tech
        self.m.save()
        self.client.login(username='admin', password='dhtn')
        own = self.m.organization

        def shown(page):
            return url in self.client.get(page).content.decode('utf-8')

        self.assertFalse(shown(reverse('membership_edit', args=[self.m.id])), "Not on the member page")
        self.assertTrue(shown(self.url), "On the invoicing details page")
        self.assertTrue(shown(reverse('contact_edit', args=[own.id])), "Bills use the member's own contact")
        self.assertFalse(shown(reverse('contact_edit', args=[tech.id])), "Not for the technical contact")

        billing = Contact.objects.create(organization_name='Laskutus Oy', email='laskut@example.com')
        self.m.billing_contact = billing
        self.m.save()
        self.assertTrue(shown(reverse('contact_edit', args=[billing.id])), "For the billing contact")
        self.assertTrue(shown(reverse('contact_edit', args=[own.id])),
                        "Still for the own contact: the bill takes its address from there")
        billing.street_address, billing.postal_code, billing.post_office = 'PL 1', '00021', 'LASKUTUS'
        billing.save()
        self.assertFalse(shown(reverse('contact_edit', args=[own.id])),
                         "The billing contact has its own address, so the own contact no longer affects bills")

    def test_example_bill_pdf_for_person_with_two_address_lines(self):
        m = create_dummy_member('N')
        c = m.person
        c.street_address = '1234567890\nPL 123'
        c.save()
        self.client.login(username='admin', password='dhtn')
        response = self.client.get(reverse('bill_preview_pdf', args=[m.id]))
        self.assertTrue(response.content.startswith(b'%PDF'))

    def test_pdf_bar_code_has_the_bills_own_due_date(self):
        """The bar code and the text must agree, also when the PDF is made later"""
        from membership.billing import pdf
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        makebills()
        bill = Bill.objects.get(billingcycle__membership=m)
        bill.due_date = datetime(2031, 5, 17)
        bill.save()
        p = pdf.PDFInvoice(BytesIO())
        p.createData(cycle=bill.billingcycle, bill=bill)
        self.assertEqual(p.data['due_date'], '17.05.2031')
        self.assertEqual(p.data['barcode_due_date'], datetime(2031, 5, 17))
        code = str(reference_numbers.barcode_4(settings.IBAN_ACCOUNT_NUMBER, p.data['reference_number'],
                                               p.data['barcode_due_date'], p.data['sum']))
        self.assertEqual(len(code), 54)
        self.assertTrue(code.endswith('310517'))
        self.assertTrue(bill.generate_pdf().startswith(b'%PDF'))

    def test_pdf_states_why_there_is_no_vat(self):
        from membership.billing import pdf
        self.assertEqual(settings.BILL_VAT_EXEMPTION_NOTE, 'Yleishyödyllisen yhdistyksen toiminta, AVL 4 §')
        drawn = []

        class Recorder(pdf.PDFInvoice):
            def drawString(self, x, y, line, **kwargs):
                drawn.append(line)
                super(Recorder, self).drawString(x, y, line, **kwargs)

        cycle = BillingCycle(membership=self.m, start=datetime.now())
        cycle.save()
        Recorder(BytesIO()).addCycle(cycle)
        for text in ('Tuotenimike', 'Yksikköhinta', 'Yhteensä euroa', 'Arvonlisäveroton hinta yhteensä',
                     'Arvonlisävero yhteensä', '<b>Lasku yhteensä euroa</b>', 'Viitenumero',
                     '<b>ALV-erittely</b>', 'Veroton hinta', 'Vero',
                     'Verottomuuden peruste: Yleishyödyllisen yhdistyksen toiminta, AVL 4 §'):
            self.assertIn(text, drawn)
        del drawn[:]
        with self.settings(BILL_VAT_EXEMPTION_NOTE=''):
            Recorder(BytesIO()).addCycle(cycle)
        self.assertIn('<b>ALV-erittely</b>', drawn, "The breakdown stays, only the reason is left out")
        self.assertFalse([line for line in drawn if line.startswith('Verottomuuden peruste')])

    def test_pdf_embeds_every_font(self):
        """Print services refuse files that rely on fonts which are not embedded"""
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        makebills()
        content = Bill.objects.get(billingcycle__membership=m).generate_pdf()
        self.assertNotIn(b'/BaseFont /Helvetica', content)
        self.assertIn(b'LiberationSans', content)

    def test_pdf_print_layouts(self):
        """Both window envelope layouts render, and an unknown one is an error"""
        from membership.billing import pdf
        m = create_dummy_member('N')
        c = m.person
        c.street_address = 'c/o Taloushallinto\n1234567890\nPL 123'
        c.save()
        self.client.login(username='admin', password='dhtn')
        url = reverse('bill_preview_pdf', args=[m.id])
        self.assertEqual(settings.PDF_PRINT_LAYOUT, 'ipost-jys')
        for layout in pdf.PRINT_LAYOUTS:
            with self.settings(PDF_PRINT_LAYOUT=layout):
                self.assertTrue(self.client.get(url).content.startswith(b'%PDF'), layout)
        with self.settings(PDF_PRINT_LAYOUT='nonexistent'):
            self.assertRaises(KeyError, pdf.get_print_layout)

    def test_pdf_address_lines(self):
        """Name lines and the country line follow Posti's addressing instructions"""
        from membership.billing import pdf

        def data(membership):
            cycle = BillingCycle(membership=membership, start=datetime.now())
            cycle.save()
            p = pdf.PDFInvoice(BytesIO())
            p.createData(cycle=cycle)
            return p.data

        person = create_dummy_member('N')
        self.assertEqual(data(person)['name'], person.name())
        payer = Contact(first_name='Pekka', last_name='Maksaja', street_address='Maksutie 2',
                        postal_code='00100', post_office='Helsinki', country='suomi')
        payer.save()
        person.billing_contact = payer
        person.save()
        d = data(person)
        self.assertEqual(d['name'].splitlines(), [person.name(), 'c/o Pekka Maksaja'])
        self.assertEqual((d['address'], d['postal_office'], d['country']), ('Maksutie 2', 'HELSINKI', ''))

        accountant = Contact(organization_name='Tilitoimisto Oy', first_name='Tiina', last_name='Tili',
                             email='t@example.com')
        accountant.save()
        self.m.billing_contact = accountant
        self.m.save()
        d = data(self.m)
        self.assertEqual(d['name'].splitlines(), [self.m.name(), 'Tilitoimisto Oy', 'Tiina Tili'],
                         "No c/o with organizations")
        self.assertEqual(d['address'], self.m.organization.street_address)

        abroad = self.m.organization
        abroad.country = 'Sverige'
        abroad.save()
        self.assertEqual(data(Membership.objects.get(pk=self.m.pk))['country'], 'SVERIGE')

    def long_address_member(self):
        """A new application whose address takes six lines on paper"""
        m = create_dummy_member('N')
        c = m.person
        c.first_name, c.last_name = 'Maximilian-Alexander', 'von Wolkenstein-Trostburg'
        c.street_address = 'c/o Asianajotoimisto Lehtonen & Kumpp.\nPohjoinen Makasiinikatu 11 B 27\nPL 12345'
        c.postal_code, c.post_office, c.country = '00130', 'Helsinki', 'Suomi'
        c.save()
        return Membership.objects.get(pk=m.pk)

    def contact_form_data(self, contact):
        return {name: '' if value is None else value for name, value in model_to_dict(contact).items()}

    def test_recipient_address_is_alike_on_every_line(self):
        """Posti's sorting machines: one size on every line, no bold, and an
        address of many lines is not made smaller"""
        from membership.billing import pdf
        m = self.long_address_member()
        cycle = BillingCycle(membership=m, start=datetime.now())
        cycle.save()
        p = pdf.PDFInvoice(BytesIO())
        p.createData(cycle=cycle)
        with mock.patch.object(pdf.PDFTemplate, 'drawText') as draw:
            p.addTemplate()
        address = [call for call in draw.call_args_list if '00130 HELSINKI' in call.args[2]]
        self.assertEqual(len(address), 1)
        x, y, text = address[0].args
        self.assertEqual(address[0].kwargs['size'], 10)
        self.assertNotIn('<b>', text)
        self.assertEqual(len(text.splitlines()), 6)
        self.assertEqual((x, y), pdf.get_print_layout()['recipient'])
        # Nor is the sender's address in the same window bold
        sender = [call for call in draw.call_args_list if '90570 OULU' in call.args[2]]
        self.assertEqual(len(sender), 1)
        self.assertNotIn('<b>', sender[0].args[2])

    def test_recipient_address_room(self):
        """Five lines fit between the top of the recipient's box and the
        codes that the delivery company prints under it"""
        from membership.billing import pdf
        self.assertEqual(pdf.recipient_address_room(pdf.PRINT_LAYOUTS['ipost-jys']), 5)
        self.assertEqual(pdf.recipient_address_room(pdf.PRINT_LAYOUTS['postita']), 4)
        short = create_dummy_member('N')
        self.assertIsNone(pdf.recipient_address_overflow(short))
        self.assertIsNone(short.paper_address_warning())
        lines, room = pdf.recipient_address_overflow(self.long_address_member())
        self.assertEqual(lines, ['Maximilian-Alexander von', 'Wolkenstein-Trostburg',
                                 'c/o Asianajotoimisto Lehtonen & Kumpp.', 'Pohjoinen Makasiinikatu 11 B 27',
                                 'PL 12345', '00130 HELSINKI'])
        self.assertEqual(room, 5)

    def test_too_long_address_warns_the_staff_and_is_saved(self):
        marker = 'class="paper_address_warning"'
        m = self.long_address_member()
        short = create_dummy_member('N')
        self.client.login(username='admin', password='dhtn')
        # Applications that wait for pre-approval, and then for approval
        in_list = 'class="paper_address_warning compact"'
        self.assertContains(self.client.get(reverse('new_memberships')), in_list, count=1)
        m.preapprove(self.user)
        self.assertContains(self.client.get(reverse('preapproved_memberships')), in_list, count=1)
        # The member's page and the page of the contact
        self.assertContains(self.client.get(reverse('membership_edit', args=[m.id])), marker)
        self.assertNotContains(self.client.get(reverse('membership_edit', args=[short.id])), marker)
        url = reverse('contact_edit', args=[m.person.id])
        response = self.client.get(url)
        self.assertContains(response, marker)
        self.assertContains(response, '<span class="over"', count=1)
        self.assertNotContains(self.client.get(reverse('contact_edit', args=[short.person.id])), marker)
        # The warning does not stop saving
        data = self.contact_form_data(m.person)
        data['phone'] = '0401234567'
        self.assertRedirects(self.client.post(url, data), url)
        saved = Contact.objects.get(pk=m.person.pk)
        self.assertEqual(saved.phone, '0401234567')
        self.assertEqual(len(saved.street_address.splitlines()), 3)

    def test_address_is_checked_while_it_is_typed(self):
        marker = 'class="paper_address_warning"'
        m = self.long_address_member()
        contact = m.person
        self.client.login(username='admin', password='dhtn')
        url = reverse('contact_address_check', args=[contact.id])
        data = self.contact_form_data(contact)
        self.assertContains(self.client.post(url, data), marker)
        data['street_address'] = 'Pohjoinen Makasiinikatu 11 B 27'
        self.assertNotContains(self.client.post(url, data), marker)
        # Nothing was saved
        self.assertEqual(len(Contact.objects.get(pk=contact.pk).street_address.splitlines()), 3)
        self.assertEqual(self.client.get(url).status_code, 405)

    def test_text_bill_postal_line(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        c = m.person
        c.postal_code, c.post_office = '90100', 'Oulu'
        c.save()
        makebills()
        text = Bill.objects.get(billingcycle__membership=m).render_as_text()
        self.assertIn('\n90100 OULU ', text)

    def test_qr_code_contents_follow_the_guide(self):
        """Guidelines for the QR code in the Credit Transfer Forms, example 9.1"""
        payload = reference_numbers.epc_qr_payload('OKOYFIHH', 'Asiakas T. Meikäläinen', 'FI79 4405 2020 0360 82',
                                                   Decimal('158.24'), 'RF07663321328510', datetime(2014, 1, 22))
        self.assertEqual(payload.split('\n'),
                         ['BCD', '001', '1', 'SCT', 'OKOYFIHH', 'Asiakas T. Meikäläinen', 'FI7944052020036082',
                          'EUR158.24', '', 'RF07663321328510', '', 'ReqdExctnDt/2014-01-22'])
        without_date = reference_numbers.epc_qr_payload('OKOYFIHH', 'x' * 80, 'FI7944052020036082',
                                                        Decimal('40'), '10 26012')
        lines = without_date.split('\n')
        self.assertEqual((len(lines), lines[5], lines[7], lines[9]), (11, 'x' * 70, 'EUR40.00', '1026012'))
        self.assertLessEqual(len(without_date.encode('utf-8')), 331)

        from membership.billing import pdf
        rows = pdf.qr_modules(payload)
        self.assertTrue(21 <= len(rows) <= 69, "At most QR version 13, as the guide requires")
        self.assertTrue(all(len(row) == len(rows) for row in rows))
        # the three finder patterns: a dark corner square at top left, top right and bottom left
        self.assertTrue(rows[0][0] and rows[0][-1] and rows[-1][0])
        self.assertFalse(rows[-1][-1] and rows[-2][-2] and rows[-3][-3] and rows[-4][-4])

    def test_bank_bar_code_matches_the_guides_test_invoices(self):
        """Bank Bar Code Guide 5.3, section 13.1"""
        cases = [('FI7944052020036082', '86851 62596 19897', datetime(2010, 6, 12), Decimal('4883.15'),
                  '479440520200360820048831500000000868516259619897100612'),
                 ('FI1680001400050267', '78 77767 96566 28687', None, Decimal('935.85'),
                  '416800014000502670009358500000078777679656628687000000'),
                 ('FI9239390001003391', '13 57914', datetime(2099, 12, 24), Decimal('0.02'),
                  '492393900010033910000000200000000000000001357914991224')]
        for iban, reference, due, amount, expected in cases:
            self.assertEqual(str(reference_numbers.barcode_4(iban, reference, due, amount)), expected)

    def test_bills_have_no_note_for_supporting_members(self):
        m = create_dummy_member('N', type='S')
        m.preapprove(self.user)
        m.approve(self.user)
        makebills()
        text = Bill.objects.get(billingcycle__membership=m).render_as_text()
        self.assertNotIn('Huomio', text)

    def test_deleting_member_deletes_details(self):
        self.details(einvoice_address='003712345671', einvoice_operator='003721291126', channel='I').save()
        self.m.delete_membership(self.user)
        self.assertFalse(InvoicingDetails.objects.filter(membership=self.m).exists())


class StreetAddressTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def test_lines_are_tidied(self):
        f = StreetAddressField()
        self.assertEqual(f.clean('Testikatu 1'), 'Testikatu 1')
        self.assertEqual(f.clean(' 1234567890 \r\n\r\n PL   123 \n'), '1234567890\nPL 123')

    def test_limits(self):
        f = StreetAddressField()
        with self.assertRaises(ValidationError):
            f.clean('a\nb\nc\nd')
        with self.assertRaises(ValidationError):
            f.clean('x' * 41)
        with self.assertRaises(ValidationError):
            f.clean('')

    def test_contact_edit_keeps_line_break(self):
        m = create_dummy_member('N', type='O')
        self.client.login(username='admin', password='dhtn')
        c = m.organization
        data = model_to_dict(c)
        data['street_address'] = '1234567890\r\nPL 123'
        response = self.client.post(reverse('contact_edit', args=[c.id]), data)
        self.assertEqual(response.status_code, 302)
        c.refresh_from_db()
        self.assertEqual(c.street_address, '1234567890\nPL 123')

    def test_members_own_contact_needs_an_address(self):
        m = create_dummy_member('N', type='O')
        self.client.login(username='admin', password='dhtn')
        data = model_to_dict(m.organization)
        data.update(street_address='', postal_code='', post_office='')
        response = self.client.post(reverse('contact_edit', args=[m.organization.id]), data)
        self.assertEqual(response.status_code, 200)
        self.assertIn('street_address', response.context['form'].errors)

    def test_billing_contact_may_leave_the_address_empty(self):
        m = create_dummy_member('N', type='O')
        self.client.login(username='admin', password='dhtn')
        url = reverse('contact_add', args=['billing_contact', m.id])
        response = self.client.post(url, {'organization_name': 'Laskutus Oy', 'email': 'laskut@example.com'})
        self.assertEqual(response.status_code, 302)
        m.refresh_from_db()
        self.assertEqual(m.billing_contact.street_address, '')
        self.assertEqual(m.billing_address_contact(), m.organization)

        data = model_to_dict(m.billing_contact)
        data.update(street_address='PL 1')
        response = self.client.post(reverse('contact_edit', args=[m.billing_contact.id]), data)
        self.assertEqual(response.status_code, 200, "Half an address is refused")
        data.update(postal_code='00021', post_office='LASKUTUS')
        response = self.client.post(reverse('contact_edit', args=[m.billing_contact.id]), data)
        self.assertEqual(response.status_code, 302)
        m.refresh_from_db()
        self.assertEqual(m.billing_address_contact(), m.billing_contact)

    def test_contact_needs_a_name(self):
        m = create_dummy_member('N')
        self.client.login(username='admin', password='dhtn')
        url = reverse('contact_add', args=['billing_contact', m.id])
        response = self.client.post(url, {'email': 'laskut@example.com'})
        self.assertEqual(response.status_code, 200)
        m.refresh_from_db()
        self.assertIsNone(m.billing_contact)

        self.client.post(url, {'last_name': 'Maksaja', 'email': 'laskut@example.com'})
        m.refresh_from_db()
        data = model_to_dict(m.billing_contact)
        data.update(last_name='')
        response = self.client.post(reverse('contact_edit', args=[m.billing_contact.id]), data)
        self.assertEqual(response.status_code, 200, "Emptying the name is refused")
        self.assertEqual(Contact.objects.get(id=m.billing_contact.id).last_name, 'Maksaja')

    def test_remove_billing_and_technical_contact(self):
        m = create_dummy_member('N')
        own = m.person
        billing = Contact.objects.create()   # an empty one, as could be made before
        tech = Contact.objects.create(last_name='Tekniikka', email='t@example.com')
        m.billing_contact, m.tech_contact = billing, tech
        m.save()
        url = reverse('contact_remove', args=['billing_contact', m.id])
        self.assertEqual(self.client.get(url).status_code, 302, "Login required")
        self.client.login(username='admin', password='dhtn')
        self.assertContains(self.client.get(reverse('membership_edit', args=[m.id])), url)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertTrue(Contact.objects.filter(id=billing.id).exists(), "Looking does not remove")

        self.assertRedirects(self.client.post(url), reverse('membership_edit', args=[m.id]))
        m.refresh_from_db()
        self.assertIsNone(m.billing_contact)
        self.assertFalse(Contact.objects.filter(id=billing.id).exists())
        self.assertEqual(m.get_billing_contact(), own)
        self.assertEqual(m.tech_contact, tech)
        self.assertEqual(m.logs.count(), 1)

        self.client.post(reverse('contact_remove', args=['tech_contact', m.id]))
        m.refresh_from_db()
        self.assertIsNone(m.tech_contact)
        self.assertEqual(m.person, own)
        self.assertEqual(self.client.post(url).status_code, 302, "Nothing left to remove is not an error")
        self.assertEqual(self.client.get('/membership/contacts/remove/person/%d/' % m.id).status_code, 404)

    def test_pdf_text_is_folded_to_the_width(self):
        from io import BytesIO
        from membership.billing import pdf
        template = pdf.PDFReminder(BytesIO())
        name = 'Pohjois-Pohjanmaan Radioamatöörien ja Tietoliikenneharrastajien Yhdistys ry'
        lines = template.wrap(name, 10, 7.1, bold=True)
        self.assertEqual(' '.join(lines), name)
        self.assertGreater(len(lines), 1)
        for line in lines:
            self.assertLessEqual(template.text_width(line, 10, bold=True), 7.1)
        self.assertEqual(template.wrap('Aino Virta', 10, 7.1), ['Aino Virta'])
        cut = template.wrap('X' * 80, 10, 7.1)
        self.assertEqual(''.join(cut), 'X' * 80, "A word too long alone is cut, nothing is lost")
        self.assertTrue(all(template.text_width(part, 10) <= 7.1 for part in cut))

    def test_reminder_pdf_with_long_texts_and_a_payment(self):
        from io import BytesIO
        from membership.billing.pdf_utils import create_reminder_pdf
        m = create_dummy_member('N', type='O')
        m.organization.organization_name = 'Pohjois-Pohjanmaan Radioamatöörien ja Tietoliikenneharrastajien Yhdistys ry'
        m.organization.street_address = 'Kerhotalo\nTeknologiantie 1\nPL 300'
        m.organization.save()
        m.billing_contact = Contact.objects.create(organization_name='Tilitoimisto Järvenpää & Kumppanit Oy',
                                                   email='ostolaskut@example.com')
        m.save()
        InvoicingDetails.objects.create(
            membership=m, buyer_reference='OSTAJANVIITE-2026-0123456789-ABCDEF',
            contact_person='Taloudenhoitaja Anna-Kaarina Lehtimäki-Rautavaara, puh. 040 123 4567')
        cycle = BillingCycle.objects.create(membership=m, start=datetime.now() - timedelta(days=90))
        Bill.objects.create(billingcycle=cycle)
        Payment.objects.create(billingcycle=cycle, amount=15, payment_day=datetime.now(),
                               transaction_id='long-texts-1')
        for layout in ('ipost-jys', 'postita'):
            with self.settings(PDF_PRINT_LAYOUT=layout):
                output = BytesIO()
                create_reminder_pdf([cycle], output, payments=Payment)
                self.assertTrue(output.getvalue().startswith(b'%PDF'))

    def test_empty_billing_contact_adds_no_line_to_bills(self):
        from membership.billing import pdf
        m = create_dummy_member('N')
        m.billing_contact = Contact.objects.create()
        m.save()
        self.assertEqual(pdf.recipient_name_lines(m), [m.name()])

    def test_text_bill_with_two_address_lines(self):
        m = create_dummy_member('N')
        m.preapprove(User.objects.get(id=1))
        m.approve(User.objects.get(id=1))
        c = m.person
        c.street_address = '1234567890\nPL 123'
        c.save()
        makebills()
        bill = Bill.objects.get(billingcycle__membership=m)
        lines = bill.render_as_text().splitlines()
        first = [i for i, line in enumerate(lines) if line.startswith('1234567890')][0]
        self.assertIn('Laskunnumero', lines[first])
        self.assertEqual(lines[first + 1], 'PL 123')
        self.assertIn('Eräpäivä', lines[first + 2])


class OrganizationApplicationTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    FORM = '/membership/application/organization/'
    REVIEW = '/membership/application/organization/review/'
    SAVE = '/membership/application/organization/save/'
    SUCCESS = '/membership/application/organization/success/'

    def setUp(self):
        self.post_data = {
            "organization_name": "Esimerkkiyhdistys ry",
            "organization_registration_number": "1234567-1",
            "municipality": "Oulu",
            "street_address": "Esimerkkikatu 1",
            "postal_code": "90100",
            "post_office": "Oulu",
            "country": "Suomi",
            "email": "hallitus@example.com",
            "extra_info": "",
            "billing_email": "hallitus@example.com",
            "sms": "+358401234567",
            "unix_login": "esimerkki",
        }

    def apply(self, **changes):
        self.post_data.update(changes)
        response = self.client.post(self.FORM, self.post_data)
        self.assertRedirects(response, self.REVIEW)
        self.assertEqual(Membership.objects.count(), 0, "Nothing is saved before the confirmation")
        response = self.client.post(self.SAVE)
        self.assertRedirects(response, self.SUCCESS)
        return Membership.objects.get()

    def assertFormError_(self, field, **changes):
        self.post_data.update(changes)
        response = self.client.post(self.FORM, self.post_data)
        self.assertEqual(response.status_code, 200)
        self.assertIn(field, response.context['form'].errors)
        self.assertEqual(Membership.objects.count(), 0)

    def test_form_page(self):
        response = self.client.get(self.FORM)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'public_memberlist')
        self.assertNotContains(response, 'name="phone"')
        self.assertContains(response, 'name="einvoice_address"')

    def test_minimal_application(self):
        m = self.apply()
        self.assertEqual((m.type, m.status), ('O', 'N'))
        self.assertEqual(m.organization_registration_number, '1234567-1')
        self.assertFalse(m.public_memberlist)
        self.assertEqual(m.organization.organization_name, 'Esimerkkiyhdistys ry')
        self.assertEqual(m.organization.sms, '+358401234567')
        self.assertEqual(m.organization.phone, '')
        self.assertIsNone(m.billing_contact, "Same e-mail and no invoicing address: no billing contact")
        self.assertIsNone(m.tech_contact)
        self.assertEqual(m.invoicing_details.channel, 'E')
        self.assertEqual([s.servicetype.servicetype for s in Service.objects.filter(owner=m)], ['UNIX account'])
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('1234567-1', mail.outbox[0].body)
        self.assertIn('hallitus@example.com', mail.outbox[0].to[0])

    def test_session_cleared_and_second_send_refused(self):
        self.apply()
        self.assertNotIn('organization_application', self.client.session)
        response = self.client.post(self.SAVE)
        self.assertRedirects(response, self.FORM)
        self.assertEqual(Membership.objects.count(), 1)

    def test_review_page_is_read_only_and_shows_details(self):
        self.client.post(self.FORM, self.post_data)
        response = self.client.get(self.REVIEW)
        self.assertContains(response, 'Esimerkkiyhdistys ry')
        self.assertContains(response, '1234567-1')
        self.assertNotContains(response, '<input type="text"')
        self.assertContains(response, 'Esimerkkikatu 1<br>90100 Oulu')
        self.assertEqual(Membership.objects.count(), 0)

    def test_review_page_shows_invoicing_as_one_section(self):
        self.post_data.update(einvoice_address='003712345671', einvoice_operator='003721291126',
                              buyer_reference='VSK1234', billing_street_address='PL 123',
                              billing_postal_code='00021', billing_post_office='LASKUTUS')
        self.client.post(self.FORM, self.post_data)
        sections = self.client.get(self.REVIEW).context['sections']
        self.assertEqual([section['key'] for section in sections],
                         ['organization', 'address', 'contact', 'invoicing', 'login'])
        values = [row['value'] for row in sections[3]['rows']]
        self.assertEqual(values[0], 'hallitus@example.com')
        self.assertEqual(values[2:], ['003712345671', '003721291126', 'VSK1234', 'PL 123\n00021 LASKUTUS'])

    def test_review_page_leaves_out_empty_sections_and_lists_services(self):
        self.post_data.update(mysql_database='on', login_vhost='on')
        self.client.post(self.FORM, self.post_data)
        response = self.client.get(self.REVIEW)
        keys = [section['key'] for section in response.context['sections']]
        self.assertEqual(keys, ['organization', 'address', 'contact', 'invoicing', 'login', 'services'])
        services = response.context['sections'][-1]['rows'][0]['value']
        self.assertEqual(len(services.splitlines()), 2)

    def test_review_without_application_goes_to_form(self):
        self.assertRedirects(self.client.get(self.REVIEW), self.FORM)
        self.assertRedirects(self.client.post(self.SAVE), self.FORM)

    def test_get_does_not_save(self):
        self.client.post(self.FORM, self.post_data)
        self.assertRedirects(self.client.get(self.SAVE), self.REVIEW)
        self.assertEqual(Membership.objects.count(), 0)

    def test_going_back_keeps_the_details(self):
        self.client.post(self.FORM, self.post_data)
        response = self.client.get(self.FORM)
        self.assertContains(response, 'value="Esimerkkiyhdistys ry"')

    def test_einvoice(self):
        m = self.apply(einvoice_address='0037 1234 5671', einvoice_operator='003721291126',
                       buyer_reference='VSK1234', contact_person='Raha Stonhoitaja')
        d = m.invoicing_details
        self.assertEqual((d.channel, d.einvoice_address, d.einvoice_operator),
                         ('I', '003712345671', '003721291126'))
        self.assertEqual((d.buyer_reference, d.contact_person), ('VSK1234', 'Raha Stonhoitaja'))
        self.assertIn('003712345671', mail.outbox[0].body)

    def test_references_saved_also_for_email_bills(self):
        m = self.apply(order_number='V12345678')
        self.assertEqual((m.invoicing_details.channel, m.invoicing_details.order_number), ('E', 'V12345678'))

    def test_ovt_of_another_business_id_is_a_warning_only(self):
        self.post_data.update(einvoice_address='003776543210', einvoice_operator='003721291126')
        self.assertRedirects(self.client.post(self.FORM, self.post_data), self.REVIEW)
        response = self.client.get(self.REVIEW)
        self.assertEqual(len(response.context['warnings']), 1)
        self.assertContains(response, 'class="review-warning"')

    def test_several_allocation_references_is_a_warning_only(self):
        self.post_data.update(buyer_reference='VSK1234', order_number='V12345678')
        self.assertRedirects(self.client.post(self.FORM, self.post_data), self.REVIEW)
        response = self.client.get(self.REVIEW)
        self.assertEqual(len(response.context['warnings']), 1)
        self.assertRedirects(self.client.post(self.SAVE), self.SUCCESS)
        self.post_data.update(order_number='', agreement_number='HS-1', unix_login='toinen')
        self.client.post(self.FORM, self.post_data)
        self.assertEqual(self.client.get(self.REVIEW).context['warnings'], [],
                         "The agreement number is not allocation data")

    def test_billing_email_makes_billing_contact(self):
        m = self.apply(billing_email='laskut@example.com')
        b = m.billing_contact
        self.assertEqual((b.organization_name, b.email, b.sms),
                         ('Esimerkkiyhdistys ry', 'laskut@example.com', '+358401234567'))
        self.assertEqual((b.street_address, b.postal_code, b.post_office), ('', '', ''),
                         "The organization's address is kept in one place only")
        self.assertEqual(m.get_billing_contact(), b)
        self.assertEqual(m.billing_address_contact(), m.organization)
        self.assertIsNone(m.tech_contact)

    def test_address_is_stored_once_and_bills_follow_it(self):
        m = self.apply(billing_email='laskut@example.com', tech_name='Ylläpito',
                       tech_email='yllapito@example.com')
        self.assertEqual(Contact.objects.filter(street_address='Esimerkkikatu 1').count(), 1)
        self.assertEqual(m.tech_contact.street_address, '')
        user = User.objects.get(id=1)
        m.preapprove(user)
        m.approve(user)
        makebills()
        bill = Bill.objects.get(billingcycle__membership=m)
        self.assertIn('Esimerkkikatu 1', bill.render_as_text())
        self.assertIn('90100', bill.render_as_text())

        organization = m.organization
        organization.street_address = 'Uusikatu 2'
        organization.save()
        bill = Bill.objects.get(pk=bill.pk)
        self.assertIn('Uusikatu 2', bill.render_as_text())
        self.assertIn('Uusikatu 2', create_csv())

    def test_billing_address_makes_billing_contact(self):
        m = self.apply(billing_street_address='1234567890\r\nPL 123', billing_postal_code='00021',
                       billing_post_office='LASKUTUS')
        b = m.billing_contact
        self.assertEqual((b.street_address, b.postal_code, b.post_office),
                         ('1234567890\nPL 123', '00021', 'LASKUTUS'))
        self.assertEqual(b.email, 'hallitus@example.com')
        self.assertEqual(m.organization.street_address, 'Esimerkkikatu 1')
        self.assertEqual(m.billing_address_contact(), b)

    def test_technical_contact(self):
        m = self.apply(tech_name='Teemu Teekkari', tech_email='teemu@example.com')
        self.assertEqual((m.tech_contact.first_name, m.tech_contact.last_name, m.tech_contact.email),
                         ('Teemu', 'Teekkari', 'teemu@example.com'))

    def test_technical_contact_can_be_a_role(self):
        m = self.apply(tech_name='Ylläpito', tech_email='yllapito@example.com')
        self.assertEqual(m.tech_contact.name(), 'Ylläpito')

    def test_services(self):
        m = self.apply(mysql_database='on', postgresql_database='on', login_vhost='on')
        self.assertEqual(sorted(s.servicetype.servicetype for s in Service.objects.filter(owner=m)),
                         ['MySQL database', 'PostgreSQL database', 'UNIX account', 'WWW vhost'])

    def test_validation(self):
        self.assertFormError_('organization_registration_number', organization_registration_number='1234567-8')
        self.post_data['organization_registration_number'] = '1234567-1'
        self.assertFormError_('einvoice_operator', einvoice_address='003712345671')
        self.assertFormError_('einvoice_address', einvoice_address='', einvoice_operator='NDEAFIHH')
        self.post_data['einvoice_operator'] = ''
        self.assertFormError_('billing_postal_code', billing_street_address='PL 1')
        self.post_data['billing_street_address'] = ''
        self.assertFormError_('tech_email', tech_name='Ylläpito')
        self.post_data['tech_name'] = ''
        self.assertFormError_('sms', sms='')
        self.post_data['sms'] = '+358401234567'
        self.assertFormError_('billing_email', billing_email='')
        self.post_data['billing_email'] = 'hallitus@example.com'
        self.assertFormError_('postal_code', postal_code='9010')
        self.post_data['postal_code'] = '90100'
        self.assertFormError_('buyer_reference', buyer_reference='a;b')

    def test_login_taken_before_confirmation(self):
        self.client.post(self.FORM, self.post_data)
        other = create_dummy_member('N')
        Alias(owner=other, name='esimerkki', account=True).save()
        self.assertRedirects(self.client.post(self.SAVE), self.FORM)
        self.assertEqual(Membership.objects.filter(type='O').count(), 0)

    def test_text_bill_prints_organization_name_once(self):
        m = self.apply(billing_email='laskut@example.com')
        user = User.objects.get(id=1)
        m.preapprove(user)
        m.approve(user)
        makebills()
        text = Bill.objects.get(billingcycle__membership=m).render_as_text()
        self.assertEqual(text.count('Esimerkkiyhdistys ry'), 1)


class SupportingOrganizationApplicationTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    FORM = '/membership/application/supporting/organization/'
    REVIEW = FORM + 'review/'
    SAVE = FORM + 'save/'
    SUCCESS = FORM + 'success/'

    def setUp(self):
        self.post_data = {
            "organization_name": "Esimerkki Oy",
            "organization_registration_number": "1234567-1",
            "municipality": "Oulu",
            "street_address": "Esimerkkikatu 1",
            "postal_code": "90100",
            "post_office": "Oulu",
            "country": "Suomi",
            "email": "toimisto@example.com",
            "billing_email": "toimisto@example.com",
        }

    def apply(self, **changes):
        self.post_data.update(changes)
        self.assertRedirects(self.client.post(self.FORM, self.post_data), self.REVIEW)
        self.assertEqual(Membership.objects.count(), 0)
        self.assertEqual(self.client.get(self.REVIEW).status_code, 200)
        self.assertRedirects(self.client.post(self.SAVE), self.SUCCESS)
        return Membership.objects.get()

    def test_form_has_no_account_sections(self):
        response = self.client.get(self.FORM)
        self.assertEqual(response.status_code, 200)
        for name in ['unix_login', 'tech_name', 'mysql_database', 'public_memberlist']:
            self.assertNotContains(response, 'name="%s"' % name)
        self.assertContains(response, 'name="einvoice_address"')

    def test_application(self):
        m = self.apply()
        self.assertEqual((m.type, m.status), ('S', 'N'))
        self.assertIsNone(m.person)
        self.assertEqual(m.organization.organization_name, 'Esimerkki Oy')
        self.assertEqual(m.organization.sms, '')
        self.assertEqual(m.organization_registration_number, '1234567-1')
        self.assertEqual(m.invoicing_details.channel, 'E')
        self.assertEqual(Alias.objects.count(), 0)
        self.assertEqual(Service.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn('Pyydetyt jäsenpalvelut', mail.outbox[0].body)
        self.assertNotIn('supporting_organization_application', self.client.session)

    def test_einvoice_and_billing_contact(self):
        m = self.apply(einvoice_address='003712345671', einvoice_operator='003721291126',
                       billing_email='laskut@example.com', sms='0401234567')
        self.assertEqual(m.invoicing_details.channel, 'I')
        self.assertEqual(m.billing_contact.email, 'laskut@example.com')
        self.assertEqual(m.billing_contact.sms, '0401234567')

    def test_business_id_is_required(self):
        self.post_data['organization_registration_number'] = ''
        response = self.client.post(self.FORM, self.post_data)
        self.assertEqual(response.status_code, 200)
        self.assertIn('organization_registration_number', response.context['form'].errors)

    def test_does_not_mix_with_the_organization_member_form(self):
        self.client.post(self.FORM, self.post_data)
        self.assertRedirects(self.client.get('/membership/application/organization/review/'),
                             '/membership/application/organization/')

    def test_approval_and_bill(self):
        m = self.apply()
        user = User.objects.get(id=1)
        mail.outbox = []
        m.preapprove(user)
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn('Pyydetyt jäsenpalvelut', mail.outbox[0].body)
        m.approve(user)
        makebills()
        bill = Bill.objects.get(billingcycle__membership=m)
        text = bill.render_as_text()
        self.assertNotIn('c/o', text)
        self.assertIn('Esimerkki Oy', text)
        self.assertIn('Kannatusjäsen', text)


class SupportingPersonApplicationTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    FORM = '/membership/application/supporting/person/'
    REVIEW = FORM + 'review/'
    SAVE = FORM + 'save/'
    SUCCESS = FORM + 'success/'

    def setUp(self):
        self.post_data = {
            "first_name": "Yrjö",
            "given_names": "Yrjö Kapsi",
            "last_name": "Äikäs",
            "municipality": "Vaasa",
            "nationality": "Suomi",
            "street_address": "Vasagatan 9",
            "postal_code": "65100",
            "post_office": "VAASA",
            "country": "Suomi",
            "email": "yrjo@example.com",
        }

    def apply(self, **changes):
        self.post_data.update(changes)
        self.assertRedirects(self.client.post(self.FORM, self.post_data), self.REVIEW)
        self.assertEqual(Membership.objects.count(), 0)
        self.assertContains(self.client.get(self.REVIEW), 'Vasagatan 9<br>65100 VAASA')
        self.assertRedirects(self.client.post(self.SAVE), self.SUCCESS)
        return Membership.objects.get()

    def test_form_asks_only_what_is_needed(self):
        response = self.client.get(self.FORM)
        self.assertEqual(response.status_code, 200)
        for name in ['birth_year', 'unix_login', 'phone', 'homepage', 'email_forward', 'poll',
                     'organization_registration_number', 'einvoice_address']:
            self.assertNotContains(response, 'name="%s"' % name)

    def test_application(self):
        m = self.apply()
        self.assertEqual((m.type, m.status), ('S', 'N'))
        self.assertIsNone(m.organization)
        self.assertEqual((m.person.first_name, m.person.last_name), ('Yrjö', 'Äikäs'))
        self.assertEqual((m.municipality, m.nationality), ('Vaasa', 'Suomi'))
        self.assertIsNone(m.birth_year)
        self.assertEqual((m.person.sms, m.person.phone), ('', ''))
        self.assertFalse(InvoicingDetails.objects.exists())
        self.assertEqual(Alias.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Äikäs', mail.outbox[0].body)

    def test_mobile_number_is_optional_and_saved(self):
        m = self.apply(sms='040 123 4567')
        self.assertEqual((m.person.sms, m.person.phone), ('0401234567', '0401234567'))

    def test_validation(self):
        self.post_data['postal_code'] = '6510'
        response = self.client.post(self.FORM, self.post_data)
        self.assertEqual(response.status_code, 200)
        self.assertIn('postal_code', response.context['form'].errors)

    def test_approval_and_bill(self):
        m = self.apply()
        user = User.objects.get(id=1)
        m.preapprove(user)
        m.approve(user)
        makebills()
        text = Bill.objects.get(billingcycle__membership=m).render_as_text()
        self.assertIn('Äikäs', text)
        self.assertIn('Kannatusjäsen', text)


class SupportingMemberModelTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def test_supporting_member_is_a_person_or_an_organization(self):
        person = create_dummy_member('N', type='S')
        self.assertIsNotNone(person.person)
        organization = create_dummy_member('N', type='O')
        organization.type = 'S'
        organization.save()
        self.assertIsNotNone(organization.organization)

    def test_other_types_keep_their_contact_kind(self):
        organization = create_dummy_member('N', type='O')
        organization.type = 'P'
        self.assertRaises(ValidationError, organization.save)
        person = create_dummy_member('N')
        person.type = 'O'
        self.assertRaises(ValidationError, person.save)

    def test_membership_type_page_links(self):
        response = self.client.get('/membership/application/')
        self.assertContains(response, '/membership/application/supporting/person/')
        self.assertContains(response, '/membership/application/supporting/organization/')

    def test_edit_page_shows_birth_year_for_a_supporting_person(self):
        self.client.login(username='admin', password='dhtn')
        person = create_dummy_member('N', type='S')
        response = self.client.get(reverse('membership_edit', args=[person.id]))
        self.assertNotContains(response, 'type="hidden" name="birth_year"')
        organization = create_dummy_member('N', type='O')
        organization.type = 'S'
        organization.save()
        response = self.client.get(reverse('membership_edit', args=[organization.id]))
        self.assertContains(response, 'type="hidden" name="birth_year"')


class PersonApplicationMemberListTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def test_no_member_list_question(self):
        response = self.client.get('/membership/application/person/')
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'public_memberlist')
        self.assertNotContains(response, 'name="homepage"')
        self.assertNotContains(response, 'name="poll"')


class PhoneNumberFieldTest(TestCase):
    def setUp(self):
        self.field = PhoneNumberField()

    def test_too_short(self):
        self.assertRaises(ValidationError, self.field.clean, "012")

    def test_too_long(self):
        self.assertRaises(ValidationError, self.field.clean, "012345678901234567890")

    def test_begins_with_bad_char(self):
        self.assertRaises(ValidationError, self.field.clean, "12345")

    def test_number(self):
        self.assertEqual("0123456", self.field.clean("0123456"))

    def test_parens(self):
        self.assertEqual("0400123123", self.field.clean("(0400) 123123"))

    def test_dash_delimiter(self):
        self.assertEqual("0400123123", self.field.clean("0400-123123"))

    def test_space_delimiter(self):
        self.assertEqual("0400123123", self.field.clean("0400 123123"))

    def test_strippable_spaces(self):
        self.assertEqual("0400123123", self.field.clean(" 0400 123123  "))

    def test_begins_with_plus(self):
        self.assertEqual("+358401231111", self.field.clean("+358 40 123 1111"))

    def test_dash_delimiter_begins_with_plus(self):
        self.assertEqual("+358400123123", self.field.clean("+358-400-123123 "))


class OrganizationRegistrationTest(TestCase):
    def setUp(self):
        self.field = OrganizationRegistrationNumber()

    def test_valid(self):
        self.assertEqual("1234567-1", self.field.clean("12345671"))
        self.assertEqual("1234567-1", self.field.clean("1234567-1"))
        self.assertEqual("1234567-1", self.field.clean(" 1234567-1 "))
        self.assertEqual("0102788-9", self.field.clean("0102788-9"))
        self.assertEqual("2447894-9", self.field.clean("2447894-9"))

    def test_wrong_check_digit(self):
        self.assertRaises(ValidationError, self.field.clean, "1234567-8")
        self.assertRaises(ValidationError, self.field.clean, "2447894-8")
        # A remainder of one has no valid check digit at all
        self.assertRaises(ValidationError, self.field.clean, "1000003-1")

    def test_invalid(self):
        self.assertRaises(ValidationError, self.field.clean, "str")
        self.assertRaises(ValidationError, self.field.clean, "1234567")
        self.assertRaises(ValidationError, self.field.clean, "123456789")
        self.assertRaises(ValidationError, self.field.clean, "123456-78")
        self.assertRaises(ValidationError, self.field.clean, "1234567-")


class LoginFieldTest(TestCase):
    def setUp(self):
        self.field = LoginField()

    def test_valid(self):
        self.assertEqual("testuser", self.field.clean("testuser"))
        self.assertEqual("testuser2", self.field.clean("testuser2"))
        self.assertEqual("a1b2c4", self.field.clean("a1b2c4"))
    def test_uppercase(self):
        self.assertEqual("testuser", self.field.clean("TestUser"))

    def test_bad_chars(self):
        self.assertRaises(ValidationError, self.field.clean, "user.name")
        self.assertRaises(ValidationError, self.field.clean, "user-name")

    def test_too_short(self):
        self.assertRaises(ValidationError, self.field.clean, "a")

    def test_too_long(self):
        self.assertRaises(ValidationError, self.field.clean, "abcdabcdabcdabbafoobar")

    def test_begins_with_bad_char(self):
        self.assertRaises(ValidationError, self.field.clean, "_foo")
        self.assertRaises(ValidationError, self.field.clean, " foo")

    def test_ends_with_bad_char(self):
        self.assertRaises(ValidationError, self.field.clean, "user!")
        self.assertRaises(ValidationError, self.field.clean, "user-")
        self.assertRaises(ValidationError, self.field.clean, "user.")
        self.assertRaises(ValidationError, self.field.clean, "user_")

    def test_number(self):
        self.assertRaises(ValidationError, self.field.clean, "1234")
        self.assertRaises(ValidationError, self.field.clean, "1foobar")

    def test_parens(self):
        self.assertRaises(ValidationError, self.field.clean, "abcd(foo)")

    def test_space(self):
        self.assertRaises(ValidationError, self.field.clean, "test user")


class MemberListTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)
        self.m1 = create_dummy_member('N')
        self.m1.preapprove(self.user)
        self.m1.approve(self.user)
        self.m2 = create_dummy_member('N')
        self.m2.preapprove(self.user)
        self.m3 = create_dummy_member('N')
        login = self.client.login(username='admin', password='dhtn')
        self.assertTrue(login, 'Could not log in')

    def test_renders_member_id(self):
        response = self.client.get('/membership/memberships/approved/')
        self.assertEqual(response.status_code, 200)
        self.assertTrue('<span class="member_id">#%i</span>' % self.m1.id in response.content.decode("utf-8"))

        response = self.client.get('/membership/memberships/preapproved/')
        self.assertEqual(response.status_code, 200)
        self.assertTrue('<span class="member_id">#%i</span>' % self.m2.id in response.content.decode("utf-8"))

        response = self.client.get('/membership/memberships/new/')
        self.assertEqual(response.status_code, 200)
        self.assertTrue('<li class="list_item preapprovable" id="%i">' % self.m3.id in response.content.decode("utf-8"))

    def test_memberlist_pagination(self):
        response = self.client.get('/membership/memberships/approved/?page=1')
        self.assertEqual(response.status_code, 200)
        self.assertTrue('<span class="member_id">#%i</span>' % self.m1.id in response.content.decode("utf-8"))

        response = self.client.get('/membership/memberships/approved/?page=2')
        self.assertEqual(response.status_code, 404)

    def test_memberlist_sort_by_name(self):
        response = self.client.get('/membership/memberships/approved/?sort=name')
        self.assertEqual(response.status_code, 200)
        self.assertTrue('<span class="member_id">#%i</span>' % self.m1.id in response.content.decode("utf-8"))

    def test_memberlist_sort_by_id(self):
        response = self.client.get('/membership/memberships/approved/?sort=id')
        self.assertEqual(response.status_code, 200)
        self.assertTrue('<span class="member_id">#%i</span>' % self.m1.id in response.content.decode("utf-8"))


class MemberDeletionTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)

    def test_application_deletion(self):
        m = create_dummy_member('N')
        a = Alias(owner=m, name=Alias.email_forwards(m)[0])
        a.save()
        self.assertEqual(Alias.objects.all().count(), 1)

        s = Service(servicetype=ServiceType.objects.get(servicetype='Email alias'),
                    alias=a, owner=m, data=a.name)
        s.save()
        self.assertEqual(Service.objects.all().count(), 1)

        m.delete_membership(self.user)
        self.assertEqual(Service.objects.all().count(), 0)
        self.assertEqual(Alias.objects.all().count(), 0)

    def test_preapproved_deletion(self):
        m = create_dummy_member('N')
        a = Alias(owner=m, name=Alias.email_forwards(m)[0])
        a.save()
        s = Service(servicetype=ServiceType.objects.get(servicetype='Email alias'),
                    alias=a, owner=m, data=a.name)
        s.save()
        self.assertEqual(Service.objects.all().count(), 1)
        self.assertEqual(Alias.objects.all().count(), 1)
        m.preapprove(self.user)

        m.delete_membership(self.user)
        self.assertEqual(Service.objects.all().count(), 1)
        self.assertEqual(Alias.objects.all().count(), 1)
        self.assertFalse(Alias.objects.all()[0].is_valid())


class MemberDissociationRequestedTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)

    def test_application_request_dissociation(self):
        m = create_dummy_member('N')
        self.assertRaises(MembershipOperationError, m.request_dissociation, self.user)

    def test_preapproved_request_dissociation(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        self.assertRaises(MembershipOperationError, m.request_dissociation, self.user)

    def test_preapprove_twice(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        self.assertRaises(MembershipOperationError, m.preapprove, self.user)

    def test_approved_request_dissociation(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)

        self.assertIsNone(m.dissociation_requested)
        before = datetime.now()
        m.request_dissociation(self.user)
        after = datetime.now()

        self.assertIsNotNone(m.dissociation_requested)
        self.assertTrue(m.dissociation_requested > before)
        self.assertTrue(m.dissociation_requested < after)

    def test_approved_request_dissociate_delete(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        m.request_dissociation(self.user)
        m.dissociate(self.user)
        m.delete_membership(self.user)

    def test_disassociation_cancels_outstanding_bills_db(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        makebills()
        m.request_dissociation(self.user)
        self.assertEqual(CancelledBill.objects.count(), 0)
        m.dissociate(self.user)
        self.assertEqual(CancelledBill.objects.count(), 1,
                          "Outstanding bills are cancelled")

    def test_disassociation_cancels_outstanding_bills_logging(self):
        handler = MockLoggingHandler()
        models_logger.addHandler(handler)

        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        makebills()
        m.request_dissociation(self.user)
        m.dissociate(self.user)

        canceled_msg = 'Created CancelledBill for Member'
        message_logged = any([canceled_msg in x for x in handler.messages['info']])
        self.assertTrue(message_logged)
        makebills_logger.removeHandler(handler)

    def test_approved_request_dissociate_delete_twice(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        m.request_dissociation(self.user)
        m.dissociate(self.user)
        m.delete_membership(self.user)
        self.assertRaises(MembershipAlreadyStatus, m.delete_membership, self.user)

    def test_dissociated_request_dissociation(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        m.request_dissociation(self.user)
        m.dissociate(self.user)
        self.assertRaises(MembershipOperationError, m.request_dissociation, self.user)


class DissociationAtPaidPeriodEndTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)
        self.client.login(username='admin', password='dhtn')

    def approved_member(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        return m

    def member_with_cycle(self, is_paid=True, start_days_ago=100):
        """An approved member whose current cycle started some days ago."""
        m = self.approved_member()
        start = datetime.now() - timedelta(days=start_days_ago)
        cycle = BillingCycle.objects.create(membership=m, start=start, end=start + timedelta(days=365),
                                            sum=Decimal('40.00'), is_paid=is_paid)
        Bill.objects.create(billingcycle=cycle, due_date=start + timedelta(days=14))
        return m, cycle

    def add_next_cycle(self, cycle, is_paid=False):
        """The cycle makebills creates during the last month of the current one."""
        next_cycle = BillingCycle.objects.create(membership=cycle.membership, start=cycle.end,
                                                 end=cycle.end + timedelta(days=365),
                                                 sum=Decimal('40.00'), is_paid=is_paid)
        Bill.objects.create(billingcycle=next_cycle, due_date=datetime.now() + timedelta(days=14))
        return next_cycle

    def make_pending_date_pass(self, m):
        Membership.objects.filter(pk=m.pk).update(dissociation_pending_until=datetime.now() - timedelta(days=1))
        m.refresh_from_db()

    def test_waits_for_the_end_of_the_current_cycle(self):
        m, cycle = self.member_with_cycle()
        m.request_dissociation(self.user, at_paid_period_end=True)
        self.assertEqual(m.status, STATUS_DIS_REQUESTED)
        self.assertIsNotNone(m.dissociation_requested)
        self.assertEqual(m.dissociation_pending_until, cycle.end)
        self.assertEqual(m.dissociation_pending(), cycle.end)

    def test_uses_current_cycle_when_next_one_is_already_billed(self):
        m, cycle = self.member_with_cycle(start_days_ago=350)
        self.add_next_cycle(cycle)
        m.request_dissociation(self.user, at_paid_period_end=True)
        self.assertEqual(m.dissociation_pending_until, cycle.end)

    def test_refused_when_current_cycle_is_unpaid(self):
        m, cycle = self.member_with_cycle(is_paid=False)
        self.assertTrue(m.has_unpaid_bills())
        self.assertIsNone(m.paid_period_end())
        self.assertRaises(MembershipOperationError, m.request_dissociation, self.user, at_paid_period_end=True)
        self.assertEqual(Membership.objects.get(pk=m.pk).status, 'A')

    def test_refused_when_an_earlier_cycle_is_unpaid(self):
        m, cycle = self.member_with_cycle()
        BillingCycle.objects.create(membership=m, start=cycle.start - timedelta(days=365), end=cycle.start,
                                    sum=Decimal('40.00'), is_paid=False)
        self.assertRaises(MembershipOperationError, m.request_dissociation, self.user, at_paid_period_end=True)

    def test_cancelled_bill_does_not_count_as_unpaid(self):
        m, cycle = self.member_with_cycle()
        old = BillingCycle.objects.create(membership=m, start=cycle.start - timedelta(days=365), end=cycle.start,
                                          sum=Decimal('40.00'), is_paid=False)
        old_bill = Bill.objects.create(billingcycle=old, due_date=old.start + timedelta(days=14))
        CancelledBill.objects.create(bill=old_bill)
        self.assertFalse(m.has_unpaid_bills())
        m.request_dissociation(self.user, at_paid_period_end=True)
        self.assertEqual(m.dissociation_pending_until, cycle.end)

    def test_refused_without_a_current_cycle(self):
        m = self.approved_member()
        self.assertRaises(MembershipOperationError, m.request_dissociation, self.user, at_paid_period_end=True)
        self.assertEqual(Membership.objects.get(pk=m.pk).status, 'A')

    def test_immediate_request_is_not_pending(self):
        m, cycle = self.member_with_cycle(is_paid=False)
        m.request_dissociation(self.user)
        self.assertIsNone(m.dissociation_pending_until)
        self.assertIsNone(m.dissociation_pending())

    def test_not_pending_after_the_date(self):
        m, cycle = self.member_with_cycle()
        m.request_dissociation(self.user, at_paid_period_end=True)
        self.make_pending_date_pass(m)
        self.assertIsNone(m.dissociation_pending())

    def test_cannot_dissociate_before_the_date(self):
        m, cycle = self.member_with_cycle()
        m.request_dissociation(self.user, at_paid_period_end=True)
        self.assertRaises(MembershipOperationError, m.dissociate, self.user)
        self.assertEqual(Membership.objects.get(pk=m.pk).status, STATUS_DIS_REQUESTED)

    def test_can_dissociate_after_the_date(self):
        m, cycle = self.member_with_cycle()
        m.request_dissociation(self.user, at_paid_period_end=True)
        self.make_pending_date_pass(m)
        m.dissociate(self.user)
        self.assertEqual(m.status, 'I')

    def test_nobody_is_dissociated_automatically(self):
        m, cycle = self.member_with_cycle()
        m.request_dissociation(self.user, at_paid_period_end=True)
        self.make_pending_date_pass(m)
        makebills()
        self.assertEqual(Membership.objects.get(pk=m.pk).status, STATUS_DIS_REQUESTED)

    def test_next_bill_is_cancelled_at_dissociation(self):
        m, cycle = self.member_with_cycle(start_days_ago=350)
        next_cycle = self.add_next_cycle(cycle)
        m.request_dissociation(self.user, at_paid_period_end=True)
        self.assertFalse(next_cycle.is_cancelled())
        self.make_pending_date_pass(m)
        m.dissociate(self.user)
        self.assertTrue(BillingCycle.objects.get(pk=next_cycle.pk).is_cancelled())

    def test_cancelling_the_request_clears_the_date(self):
        m, cycle = self.member_with_cycle()
        m.request_dissociation(self.user, at_paid_period_end=True)
        m.cancel_dissociation_request(self.user)
        self.assertEqual(m.status, 'A')
        self.assertIsNone(m.dissociation_pending_until)

    def test_view_requests_at_paid_period_end(self):
        m, cycle = self.member_with_cycle()
        url = '/membership/memberships/request_dissociation/%s/' % m.id
        self.assertContains(self.client.get(url), 'value="paid_period_end"')
        response = self.client.post(url, {'when': 'paid_period_end', 'confirm': True})
        self.assertRedirects(response, '/membership/memberships/edit/%s/' % m.id)
        m.refresh_from_db()
        self.assertEqual(m.status, STATUS_DIS_REQUESTED)
        self.assertEqual(m.dissociation_pending_until, cycle.end)

    def test_view_requests_right_away(self):
        m, cycle = self.member_with_cycle()
        url = '/membership/memberships/request_dissociation/%s/' % m.id
        self.client.post(url, {'when': 'now', 'confirm': True})
        m.refresh_from_db()
        self.assertEqual(m.status, STATUS_DIS_REQUESTED)
        self.assertIsNone(m.dissociation_pending_until)

    def test_view_requires_confirmation(self):
        m, cycle = self.member_with_cycle()
        url = '/membership/memberships/request_dissociation/%s/' % m.id
        self.client.post(url, {'when': 'paid_period_end'})
        self.assertEqual(Membership.objects.get(pk=m.pk).status, 'A')

    def test_view_does_not_offer_the_option_with_unpaid_bills(self):
        m, cycle = self.member_with_cycle(is_paid=False)
        url = '/membership/memberships/request_dissociation/%s/' % m.id
        self.assertNotContains(self.client.get(url), 'value="paid_period_end"')
        self.client.post(url, {'when': 'paid_period_end', 'confirm': True})
        self.assertEqual(Membership.objects.get(pk=m.pk).status, 'A')

    def test_list_shows_pending_request_outside_the_cart(self):
        pending, cycle = self.member_with_cycle()
        pending.request_dissociation(self.user, at_paid_period_end=True)
        ready, cycle = self.member_with_cycle()
        ready.request_dissociation(self.user)
        response = self.client.get('/membership/memberships/dissociation_requested/')
        self.assertContains(response, '<li class="list_item dissociation_pending" id="%s">' % pending.id)
        self.assertContains(response, '<li class="list_item disassociatable" id="%s">' % ready.id)

    def test_list_works_with_requests_made_before_the_date_existed(self):
        m = self.approved_member()
        m.request_dissociation(self.user)
        self.assertIsNone(m.dissociation_pending_until)
        response = self.client.get('/membership/memberships/dissociation_requested/')
        self.assertContains(response, '<li class="list_item disassociatable" id="%s">' % m.id)

    def test_plain_list_leaves_out_pending_requests_until_the_date(self):
        pending, cycle = self.member_with_cycle()
        pending.request_dissociation(self.user, at_paid_period_end=True)
        ready, cycle = self.member_with_cycle()
        ready.request_dissociation(self.user)
        url = '/membership/memberships/dissociation_requested-plain/'
        response = self.client.get(url)
        self.assertContains(response, '#%s ' % ready.id)
        self.assertNotContains(response, '#%s ' % pending.id)
        self.make_pending_date_pass(pending)
        self.assertContains(self.client.get(url), '#%s ' % pending.id)

    def test_cart_request_cannot_dissociate_before_the_date(self):
        m, cycle = self.member_with_cycle()
        m.request_dissociation(self.user, at_paid_period_end=True)
        response = self.client.post('/membership/handle_json/',
                                    json.dumps({"requestType": "DISASSOCIATE", "payload": m.id}),
                                    content_type='application/json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(Membership.objects.get(pk=m.pk).status, STATUS_DIS_REQUESTED)

    def test_member_page_hides_dissociate_link_while_pending(self):
        m, cycle = self.member_with_cycle()
        m.request_dissociation(self.user, at_paid_period_end=True)
        response = self.client.get('/membership/memberships/edit/%s/' % m.id)
        self.assertNotContains(response, '/membership/memberships/dissociate/%s/' % m.id)
        self.assertNotContains(response, 'name="dissociation_pending_until"')


class DissociationReminderTest(TestCase):
    """A member who asked long ago to leave when the paid period ends is
    reminded of it once, shortly before that day."""
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)
        self.client.login(username='admin', password='dhtn')

    def waiting_member(self, requested_days_before=200, days_left=44):
        """A member whose dissociation waits for a day `days_left` days ahead
        and was requested `requested_days_before` days before that day."""
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        mail.outbox = []
        end = datetime.now() + timedelta(days=days_left, hours=1)
        cycle = BillingCycle.objects.create(membership=m, start=end - timedelta(days=365), end=end,
                                            sum=Decimal('40.00'), is_paid=True)
        Bill.objects.create(billingcycle=cycle, due_date=cycle.start + timedelta(days=14))
        mail.outbox = []
        m.request_dissociation(self.user, at_paid_period_end=True)
        Membership.objects.filter(pk=m.pk).update(
            dissociation_requested=end - timedelta(days=requested_days_before))
        m.refresh_from_db()
        return m

    def test_billing_gets_a_copy_of_the_reminder(self):
        m = self.waiting_member()
        with self.settings(BILLING_CC_EMAIL='laskutus-kopio@example.com'):
            makebills()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [m.email_to()])
        self.assertEqual(mail.outbox[0].bcc, ['laskutus-kopio@example.com'])
        self.assertEqual(mail.outbox[0].extra_headers['CC'], 'laskutus-kopio@example.com')

    def test_reminded_once_when_the_day_is_near(self):
        m = self.waiting_member()
        self.assertTrue(m.dissociation_reminder_due())
        makebills()
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        # The last day of the paid period, the same day the bill shows
        end = BillingCycle.objects.get(membership=m).end_date()
        self.assertEqual(end, (m.dissociation_pending_until - timedelta(days=1)).date())
        self.assertEqual(message.to, [m.email_to()])
        self.assertEqual(message.from_email, settings.BILLING_FROM_EMAIL)
        self.assertEqual(message.subject, 'Test dissociation reminder %d.%d.%d, ignore' % (
            end.day, end.month, end.year))
        self.assertEqual(message.bcc, [])
        self.assertNotIn('CC', message.extra_headers)
        self.assertIn('päättyy %d.%d.%d.' % (end.day, end.month, end.year), message.body)
        self.assertIn('(jäsennumero %d)' % m.id, message.body)
        # How to take the request back: the billing address
        self.assertIn('jatkaa jäsenenä', message.body)
        self.assertIn(parseaddr(settings.BILLING_FROM_EMAIL)[1], message.body)
        m.refresh_from_db()
        self.assertIsNotNone(m.dissociation_reminder_sent)
        self.assertFalse(m.dissociation_reminder_due())
        # Nothing else changed, and the next runs are silent
        self.assertEqual(m.status, STATUS_DIS_REQUESTED)
        self.assertEqual(m.dissociation_pending_until, BillingCycle.objects.get(membership=m).end)
        makebills()
        makebills()
        self.assertEqual(len(mail.outbox), 1)

    def test_subject_is_a_setting(self):
        m = self.waiting_member()
        end = BillingCycle.objects.get(membership=m).end_date()
        with self.settings(DISSOCIATION_REMINDER_SUBJECT='Yhdistyksen jäsenyytesi päättyy {date}'):
            makebills()
        self.assertEqual(mail.outbox[0].subject, 'Yhdistyksen jäsenyytesi päättyy %d.%d.%d' % (
            end.day, end.month, end.year))

    def test_not_reminded_before_the_reminder_day(self):
        m = self.waiting_member(days_left=46)
        self.assertFalse(m.dissociation_reminder_due())
        self.assertEqual(m.dissociation_reminder_planned().date(),
                         (m.dissociation_pending_until - timedelta(days=45)).date())
        makebills()
        self.assertEqual(len(mail.outbox), 0)
        self.assertIsNone(Membership.objects.get(pk=m.pk).dissociation_reminder_sent)

    def test_not_reminded_of_a_request_made_shortly_before(self):
        # Exactly 120 days is not "over 120 days"
        for days in (30, 119, 120):
            m = self.waiting_member(requested_days_before=days, days_left=20)
            self.assertIsNone(m.dissociation_reminder_planned(), days)
            self.assertFalse(m.dissociation_reminder_due(), days)
        makebills()
        self.assertEqual(len(mail.outbox), 0)
        m = self.waiting_member(requested_days_before=121, days_left=20)
        self.assertTrue(m.dissociation_reminder_due())
        makebills()
        self.assertEqual(len(mail.outbox), 1)

    def test_reminded_late_when_the_reminder_day_was_missed(self):
        m = self.waiting_member(days_left=3)
        makebills()
        self.assertEqual(len(mail.outbox), 1)

    def test_not_reminded_after_the_paid_period_has_ended(self):
        m = self.waiting_member()
        Membership.objects.filter(pk=m.pk).update(dissociation_pending_until=datetime.now() - timedelta(days=1))
        makebills()
        self.assertEqual(len(mail.outbox), 0)

    def test_not_reminded_of_a_request_that_does_not_wait(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        m.request_dissociation(self.user)
        Membership.objects.filter(pk=m.pk).update(dissociation_requested=datetime.now() - timedelta(days=300))
        mail.outbox = []
        makebills()
        self.assertEqual(len(mail.outbox), 0)

    def test_days_come_from_the_settings(self):
        m = self.waiting_member(requested_days_before=200, days_left=44)
        with self.settings(DISSOCIATION_REMINDER_DAYS=0):
            self.assertIsNone(m.dissociation_reminder_planned())
            makebills()
        with self.settings(DISSOCIATION_REMINDER_DAYS=30):
            makebills()
        with self.settings(DISSOCIATION_REMINDER_MIN_WAIT_DAYS=200):
            makebills()
        self.assertEqual(len(mail.outbox), 0)
        with self.settings(DISSOCIATION_REMINDER_DAYS=60, DISSOCIATION_REMINDER_MIN_WAIT_DAYS=199):
            makebills()
        self.assertEqual(len(mail.outbox), 1)

    def test_a_new_request_is_reminded_of_again(self):
        m = self.waiting_member()
        makebills()
        self.assertEqual(len(mail.outbox), 1)
        m.refresh_from_db()
        m.cancel_dissociation_request(self.user)
        self.assertIsNone(m.dissociation_reminder_sent)
        m.request_dissociation(self.user, at_paid_period_end=True)
        self.assertIsNone(m.dissociation_reminder_sent)
        # The new request was made just now, 44 days before the day: no reminder
        self.assertEqual(len(mail.outbox), 1)
        makebills()
        self.assertEqual(len(mail.outbox), 1)
        Membership.objects.filter(pk=m.pk).update(dissociation_requested=datetime.now() - timedelta(days=200))
        makebills()
        self.assertEqual(len(mail.outbox), 2)

    def test_organization_is_reminded_at_its_own_address(self):
        m = self.waiting_member()
        person = m.person
        person.organization_name = 'Yhdistys ry'
        person.save()
        Membership.objects.filter(pk=m.pk).update(type='O', person=None, organization=person)
        makebills()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [person.email_to()])
        self.assertIn('Hei Yhdistys ry,', mail.outbox[0].body)

    def test_billing_address_is_used_when_the_member_has_no_address(self):
        m = self.waiting_member()
        billing = Contact.objects.create(first_name='Maksaja', last_name='Meikäläinen',
                                         email='maksaja@example.com', street_address='Katu 1',
                                         postal_code='00100', post_office='Helsinki', country='Finland')
        Contact.objects.filter(pk=m.person_id).update(email='')
        Membership.objects.filter(pk=m.pk).update(billing_contact=billing)
        makebills()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [billing.email_to()])

    def test_member_without_any_address_does_not_stop_the_others(self):
        without = self.waiting_member()
        Contact.objects.filter(pk=without.person_id).update(email='')
        other = self.waiting_member()
        handler = MockLoggingHandler()
        makebills_logger.addHandler(handler)
        try:
            makebills()
        finally:
            makebills_logger.removeHandler(handler)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [other.email_to()])
        self.assertIsNone(Membership.objects.get(pk=without.pk).dissociation_reminder_sent)
        self.assertTrue(any('No address to remind' in message for message in handler.messages['error']))

    def test_failed_sending_is_tried_again(self):
        m = self.waiting_member()
        with mock.patch('django.core.mail.EmailMessage.send', side_effect=OSError('no mail server')):
            makebills()
        self.assertEqual(len(mail.outbox), 0)
        self.assertIsNone(Membership.objects.get(pk=m.pk).dissociation_reminder_sent)
        makebills()
        self.assertEqual(len(mail.outbox), 1)

    def test_pages_tell_about_the_reminder(self):
        # The request page tells the day beforehand, when the wait is long
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        start = datetime.now() - timedelta(days=100)
        cycle = BillingCycle.objects.create(membership=m, start=start, end=start + timedelta(days=365),
                                            sum=Decimal('40.00'), is_paid=True)
        Bill.objects.create(billingcycle=cycle, due_date=start + timedelta(days=14))
        day = cycle.end - timedelta(days=45)
        day_text = '%d.%d.%d' % (day.day, day.month, day.year)
        url = '/membership/memberships/request_dissociation/%s/' % m.id
        self.assertContains(self.client.get(url), 'muistutus sähköpostilla %s.' % day_text)
        with self.settings(DISSOCIATION_REMINDER_DAYS=0):
            self.assertNotContains(self.client.get(url), 'muistutus sähköpostilla')
        # The member page tells the day, and afterwards that it was done
        m.request_dissociation(self.user, at_paid_period_end=True)
        page = '/membership/memberships/edit/%s/' % m.id
        self.assertContains(self.client.get(page), 'Muistutetaan siitä sähköpostilla %s' % day_text)
        Membership.objects.filter(pk=m.pk).update(dissociation_pending_until=datetime.now() + timedelta(days=40),
                                                  dissociation_requested=datetime.now() - timedelta(days=225))
        makebills()
        today = datetime.now()
        response = self.client.get(page)
        self.assertContains(response, 'Muistutettu siitä sähköpostilla %d.%d.%d' % (
            today.day, today.month, today.year))
        self.assertNotContains(response, 'Muistutetaan siitä')
        # The date is not a field of the edit form
        self.assertNotContains(response, 'name="dissociation_reminder_sent"')

    def test_request_page_is_silent_when_the_wait_is_short(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        start = datetime.now() - timedelta(days=300)
        cycle = BillingCycle.objects.create(membership=m, start=start, end=start + timedelta(days=365),
                                            sum=Decimal('40.00'), is_paid=True)
        Bill.objects.create(billingcycle=cycle, due_date=start + timedelta(days=14))
        url = '/membership/memberships/request_dissociation/%s/' % m.id
        response = self.client.get(url)
        self.assertContains(response, 'value="paid_period_end"')
        self.assertNotContains(response, 'muistutus sähköpostilla')


class MemberCancelDissociationRequestTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)

    def test_application_request_dissociation(self):
        m = create_dummy_member('N')
        self.assertRaises(MembershipOperationError, m.cancel_dissociation_request, self.user)

    def test_preapproved_request_dissociation(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        self.assertRaises(MembershipOperationError, m.cancel_dissociation_request, self.user)

    def test_approved_request_cancel_dissociation_before_dissociation(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        self.assertRaises(MembershipOperationError, m.cancel_dissociation_request, self.user)

    def test_approved_request_dissociation(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        m.request_dissociation(self.user)
        m.cancel_dissociation_request(self.user)
        self.assertIsNone(m.dissociation_requested)

    def test_dissociated_request_dissociation(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        m.request_dissociation(self.user)
        m.dissociate(self.user)
        self.assertRaises(MembershipOperationError, m.cancel_dissociation_request, self.user)


class MemberDissociationTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)

    def test_application_dissociation(self):
        m = create_dummy_member('N')
        self.assertRaises(MembershipOperationError, m.dissociate, self.user)

    def test_preapproved_dissociation(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        self.assertRaises(MembershipOperationError, m.dissociate, self.user)

    def test_dissociation_request_dissociation(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)
        m.request_dissociation(self.user)
        m.dissociate(self.user)

    def test_approved_dissociation(self):
        m = create_dummy_member('N')
        m.preapprove(self.user)
        m.approve(self.user)

        self.assertIsNone(m.dissociated)
        before = datetime.now()
        m.dissociate(self.user)
        after = datetime.now()

        self.assertIsNotNone(m.dissociated)
        self.assertTrue(m.dissociated > before)
        self.assertTrue(m.dissociated < after)


class MetricsInterfaceTest(TestCase):
    def setUp(self):
        self.orig_trusted = settings.TRUSTED_HOSTS
        settings.TRUSTED_HOSTS = ['127.0.0.1']

    def tearDown(self):
        settings.TRUSTED_HOSTS = self.orig_trusted

    def test_membership_statuses(self):
        response = self.client.get('/membership/metrics/')
        self.assertEqual(response.status_code, 200)
        d = json.loads(response.content)
        self.assertTrue('memberships' in d)
        for key in ['new', 'preapproved', 'approved', 'deleted']:
            self.assertTrue(key in d['memberships'])
        self.assertTrue('bills' in d)
        for key in ['unpaid_count', 'unpaid_sum']:
            self.assertTrue(key in d['bills'])


class IpRangeListTest(TestCase):
    def test_rangelist(self):
        list1 = IpRangeList('127.0.0.1', '10.0.0.0/8', '127.0.0.2')
        self.assertTrue('127.0.0.1' in list1)
        self.assertTrue('10.0.0.0' in list1)
        self.assertTrue('10.0.0.1' in list1)
        self.assertTrue('10.1.232.255' in list1)
        self.assertFalse('11.0.0.0' in list1)
        self.assertTrue('127.0.0.2' in list1)
        self.assertFalse('127.0.0.3' in list1)
        iplist = ['127.0.0.1', '1.2.3.4']
        self.assertFalse('11.0.0.0' in IpRangeList(*iplist))
        self.assertTrue('1.2.3.4' in IpRangeList(*iplist))
        self.assertFalse('127.0.0.1' in IpRangeList())

    def test_rangelist_IPv4(self):
        a = IpRangeList("1.1.1.1")
        self.assertTrue("1.1.1.1" in a)

    def test_rangelist_IPv6(self):
        a = IpRangeList("::1", "2001:8db:1234:1234:1234:da:1:2", "2001:8db:1234:1234::2")
        self.assertTrue("0:0:0:0:0:0:0:1" in a)
        self.assertTrue("2001:8db:1234:1234:1234:da:1:2" in a)
        self.assertTrue("2001:8db:1234:1234:0:0:0:2" in a)

    def test_rangelist_IPv4_and_IPv6(self):
        a = IpRangeList("::1",  "1.1.1.1")
        self.assertTrue("0:0:0:0:0:0:0:1" in a)
        self.assertTrue("1.1.1.1" in a)


@trusted_host_required
def dummyView(request, *args, **kwargs):
    return HttpResponse('OK', content_type='text/plain')


class DecoratorTest(TestCase):
    def setUp(self):
        settings.TRUSTED_HOSTS = ['127.0.0.1', '10.0.0.0/8']

    def test_require_host(self):
        request = HttpRequest()
        request.META['REMOTE_ADDR'] = '127.0.0.1'
        response1 = dummyView(request)
        self.assertEqual(response1.status_code, 200)

        request.META['REMOTE_ADDR'] = '99.99.99.99'
        response2 = dummyView(request)
        self.assertEqual(response2.status_code, 403)


class DuplicateMembershipDetectionTest(TestCase):
    def test_has_duplicate_membership(self):
        m1 = create_dummy_member('N')
        m1.save()

        m2 = create_dummy_member('N')
        m2.save()
        m2.person.first_name = m1.person.first_name
        m2.person.last_name = m1.person.last_name
        m2.person.save()

        self.assertEqual(len(m1.duplicates()), 1)
        self.assertEqual(m1.duplicates()[0].id, m2.id)
        self.assertEqual(len(m2.duplicates()), 1)
        self.assertEqual(m2.duplicates()[0].id, m1.id)

    def test_same_last_name(self):
        m1 = create_dummy_member('N')
        m1.save()
        m1.person.first_name = "Aino"
        m1.person.save()

        m2 = create_dummy_member('N')
        m2.save()
        m2.person.last_name = m1.person.last_name
        m2.person.first_name = "Esko"
        m2.person.save()

        self.assertEqual(len(m1.duplicates()), 0)

    def test_has_duplicate_organization(self):
        m1 = create_dummy_member('N', type='O')
        m1.save()

        m2 = create_dummy_member('N', type='O')
        m2.save()
        m2.organization.organization_name = m1.organization.organization_name
        m2.organization.save()

        self.assertEqual(len(m1.duplicates()), 1)
        self.assertEqual(m1.duplicates()[0].id, m2.id)
        self.assertEqual(len(m2.duplicates()), 1)
        self.assertEqual(m2.duplicates()[0].id, m1.id)

    def test_duplicate_phone(self):
        m1 = create_dummy_member('N')
        m1.save()

        m2 = create_dummy_member('N')
        m2.save()
        m2.person.phone = m1.person.phone
        m2.person.save()

        self.assertEqual(len(m1.duplicates()), 1)

    def test_empty_phone_is_not_duplicate(self):
        m1 = create_dummy_member('N')
        m1.save()
        m1.person.phone = ''
        m1.person.save()

        m2 = create_dummy_member('N')
        m2.save()
        m2.person.phone = ''
        m2.person.save()

        self.assertEqual(len(m1.duplicates()), 0)


class MembershipSearchTest(TestCase):
    def setUp(self):
        self.m = create_dummy_member('N')
        self.m.save()

        self.o = create_dummy_member('N', type='O')
        # The test organization is named after a random person. With the same
        # first or last name as the member, a search by name would find both.
        self.o.organization.organization_name = 'Yhdistys 7 ry'
        self.o.organization.save()
        self.o.save()

    def test_find_by_first_name(self):
        self.assertEqual(len(Membership.search(self.m.person.first_name)), 1)

    def test_find_by_last_name(self):
        self.assertEqual(len(Membership.search(self.m.person.last_name)), 1)

    def test_find_by_organization_name(self):
        self.assertEqual(len(Membership.search(self.o.organization.organization_name)), 1)

    def test_find_by_membership_id(self):
        self.assertEqual(len(Membership.search("#{id}".format(id=self.m.id))), 1)

    def test_find_by_membership_id_org(self):
        self.assertEqual(len(Membership.search("#{id}".format(id=self.o.id))), 1)

    def test_find_by_membership_id_does_not_exist(self):
        self.assertEqual(len(Membership.search("#{id}".format(id=12765))), 0)

    def test_find_by_alias(self):
        alias = Alias(owner=self.m,
                      name="this.alias.should.be.unique")
        alias.save()
        self.assertEqual(len(Membership.search(alias.name)), 1)


class MembershipPaperReminderSentTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)

        self.m = create_dummy_member('N')
        self.m.save()
        self.m.preapprove(self.user)
        self.m.approve(self.user)

        self.m2 = create_dummy_member('N')
        self.m2.save()
        self.m2.preapprove(self.user)
        self.m2.approve(self.user)

        self.m3 = create_dummy_member('N')
        self.m3.save()
        self.m3.preapprove(self.user)
        self.m3.approve(self.user)

        self.m4 = create_dummy_member('N')
        self.m4.save()
        self.m4.preapprove(self.user)
        self.m4.approve(self.user)

        # Positive #1
        cycle_start = datetime.now() - timedelta(days=60)
        cycle = BillingCycle(membership=self.m, start=cycle_start)
        cycle.save()
        bill = Bill(billingcycle=cycle, type='P',
                    due_date=datetime.now() - timedelta(days=20))
        bill.save()

        # Positive #2
        cycle_start = datetime.now() - timedelta(days=60)
        cycle = BillingCycle(membership=self.m2, start=cycle_start)
        cycle.save()
        bill = Bill(billingcycle=cycle, type='P',
                    due_date=datetime.now() - timedelta(days=10))
        bill.save()

        # Negative #1
        cycle_start = datetime.now() - timedelta(days=60)
        cycle = BillingCycle(membership=self.m3, start=cycle_start)
        cycle.save()
        bill = Bill(billingcycle=cycle,
                    due_date=datetime.now() - timedelta(days=20))
        bill.save()

        # Negative #2
        cycle_start = datetime.now() - timedelta(days=60)
        cycle = BillingCycle(membership=self.m4, start=cycle_start)
        cycle.save()
        bill = Bill(billingcycle=cycle, type='P',
                    due_date=datetime.now() - timedelta(days=5))
        bill.save()

    def test_membership_found_for_late_paper_reminder(self):
        qs = Membership.paper_reminder_sent_unpaid_after()
        self.assertEqual(1, len(qs))
        self.assertIn(self.m, qs)

        qs = Membership.paper_reminder_sent_unpaid_after(days=9)
        self.assertEqual(2, len(qs))
        self.assertIn(self.m, qs)
        self.assertIn(self.m2, qs)


class CorrectVatAmountInBillTest(TestCase):
    """
    Test with cycle starting in 2013 and 2014. 2013 should have VAT 0% while
    2013 24%.

    SingleMemberBillingTest has an example of how to catch e-mails.
    """
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)

        self.m = create_dummy_member('N')
        self.m.save()
        self.m.preapprove(self.user)
        self.m.approve(self.user)

        cycle_start = datetime(year=2012, month=10, day=10)
        self.cycle = BillingCycle(membership=self.m, start=cycle_start)
        self.cycle.save()
        cycle_start_2014 = datetime(year=2014, month=1, day=10)
        self.cycle_2014 = BillingCycle(membership=self.m,
                                       start=cycle_start_2014)
        self.cycle_2014.save()
        self.bill_2013 = Bill(billingcycle=self.cycle, type='P',
                         due_date=cycle_start)
        self.bill_2014 = Bill(billingcycle=self.cycle_2014, type='P',
                         due_date=cycle_start_2014)

    def tearDown(self):
        self.cycle.delete()
        self.cycle_2014.delete()
        self.m.delete()

    def test_should_contain_vat_percentage(self):
        self.assertIn("vero 24", self.bill_2014.render_as_text())

    def test_should_not_contain_vat_percentage(self):
        self.assertNotIn("vero 24", self.bill_2013.render_as_text())


class EmailUtilsTests(TestCase):
    def test_unicode_in_name(self):
        res = email_utils.format_email('räyh', 'foo@bar')
        self.assertEqual(res, '"räyh" <foo@bar>')

    def test_clean_ascii_name(self):
        res = email_utils.format_email('rauh', 'foo@bar')
        self.assertEqual(res, '"rauh" <foo@bar>')

    def test_comma_in_name(self):
        res = email_utils.format_email('rauh,joo', 'foo@bar')
        self.assertEqual(res, '"rauh,joo" <foo@bar>')

    def test_semicolon_in_name(self):
        res = email_utils.format_email('rauh;joo', 'foo@bar')
        self.assertEqual(res, '"rauh;joo" <foo@bar>')

    def test_dquote_in_name(self):
        res = email_utils.format_email('rauh\"joo', 'foo@bar')
        self.assertEqual(res, '"rauhjoo" <foo@bar>')

    def test_quote_in_name(self):
        res = email_utils.format_email('rauh\'joo', 'foo@bar')
        self.assertEqual(res, '"rauh\'joo" <foo@bar>')


class TestMembersToLock(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)
        self.m = create_dummy_member('N')
        self.m.save()
        self.m.preapprove(self.user)
        self.m.approve(self.user)
        alias = Alias(account=True, name="veijo", owner=self.m)
        alias.save()

    def testStatuses(self):
        self.assertTrue(len(unpaid_members.unpaid_members_data()) == 0,
                        "Approved member without outstanding bills should not be listed")

        cycle_start = datetime.now() - timedelta(days=120)
        cycle = BillingCycle(membership=self.m, start=cycle_start)
        cycle.save()
        bill = Bill(billingcycle=cycle, type='E',
                    due_date=datetime.now() - timedelta(days=120))
        bill.save()
        bill2 = Bill(billingcycle=cycle, type='E',
                     due_date=datetime.now() - timedelta(days=80), reminder_count=1)
        bill2.save()
        bill3 = Bill(billingcycle=cycle, type='E',
                     due_date=datetime.now() - timedelta(days=60), reminder_count=2)
        bill3.save()
        self.assertTrue(len(unpaid_members.members_to_lock()) == 1,
                        "Approved member with two reminders should be listed")
        self.m.request_dissociation(self.user)
        self.m.save()
        self.assertTrue(len(unpaid_members.members_to_lock()) == 0,
                        "Disassociation requested member with two reminders should not be listed")
        self.m.dissociate(self.user)
        self.m.save()
        self.assertTrue(len(unpaid_members.members_to_lock()) == 1,
                        "Disassociated member should be listed")

        self.m.delete_membership(self.user)
        self.m.save()
        self.assertTrue(len(unpaid_members.members_to_lock()) == 0,
                        "Deleted member should not be listed")


class TestGroupIBAN(TestCase):

    def testGroupIBAN(self):
        self.assertEqual(group_iban("123456781234567812"), "1234 5678 1234 5678 12",
                        "Group function failed to group IBAN")


class TestAdmtoolJsonView(TestCase):
    fixtures = ['test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)
        self.m = create_dummy_member('N')
        self.m.save()
        alias = Alias(name='validalias2', owner=self.m)
        alias.save()
        unixuser = Alias(name='validuser', owner=self.m, account=True)
        unixuser.save()
        self.m.preapprove(self.user)
        self.m.approve(self.user)

    def test_basic_information(self):
        details = admtool_membership_details(self.m)
        self.assertEqual(details["id"], str(self.m.id))
        self.assertEqual(details["status"], self.m.status)
        self.assertEqual(details['contacts']["person"]["first_name"], self.m.person.first_name)
        self.assertEqual(details['contacts']["person"]["last_name"], self.m.person.last_name)

    def test_unix_users(self):
        details = admtool_membership_details(self.m)
        self.assertTrue(len(details["unix_users"]) == 1, "details contain wrong number of unix users")
        self.assertIn("validuser", details["unix_users"])

    def test_aliases(self):
        details = admtool_membership_details(self.m)
        self.assertTrue(len(details["aliases"]) == 2, "details contain wrong number of unix users")
        self.assertIn("validalias2", details["aliases"])
        self.assertIn("validuser", details["aliases"])


class TestHandleJson(TestCase):
    fixtures = ['test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)

        self.m = create_dummy_member('N')
        self.m.save()

        self.o = create_dummy_member('N', type='O')
        self.o.save()

        login = self.client.login(username='admin', password='dhtn')
        self.assertTrue(login, 'Could not log in')

    def test_preapprove(self):
        self.client.post('/membership/application/handle_json/',
                         json.dumps({"requestType": "PREAPPROVE", "payload": self.m.id}),
                         content_type="application/json")
        self.assertEqual(Membership.objects.get(id=self.m.id).status, 'P')

    def test_preapprove_org(self):
        self.client.post('/membership/application/handle_json/',
                         json.dumps({"requestType": "PREAPPROVE", "payload": self.o.id}),
                         content_type="application/json")
        self.assertEqual(Membership.objects.get(id=self.o.id).status, 'P')

    def test_approve(self):
        self.m.preapprove(self.user)
        self.m.save()
        self.client.post('/membership/application/handle_json/',
                         json.dumps({"requestType": "APPROVE", "payload": self.m.id}),
                         content_type="application/json")
        self.assertEqual(Membership.objects.get(id=self.m.id).status, 'A')

    def test_approve_org(self):
        self.o.preapprove(self.user)
        self.o.save()
        self.client.post('/membership/application/handle_json/',
                         json.dumps({"requestType": "APPROVE", "payload": self.o.id}),
                         content_type="application/json")
        self.assertEqual(Membership.objects.get(id=self.o.id).status, 'A')

    def test_disassociate(self):
        self.m.preapprove(self.user)
        self.m.approve(self.user)
        self.m.request_dissociation(self.user)
        self.m.save()
        self.client.post('/membership/application/handle_json/',
                         json.dumps({"requestType": "DISASSOCIATE", "payload": self.m.id}),
                         content_type="application/json")
        self.assertEqual(Membership.objects.get(id=self.m.id).status, 'I')

    def test_disassociate_org(self):
        self.o.preapprove(self.user)
        self.o.approve(self.user)
        self.o.request_dissociation(self.user)
        self.o.save()
        self.client.post('/membership/application/handle_json/',
                         json.dumps({"requestType": "DISASSOCIATE", "payload": self.o.id}),
                         content_type="application/json")
        self.assertEqual(Membership.objects.get(id=self.o.id).status, 'I')


class TestGenerateTestData(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def test_create_all(self):
        call_command('generate_test_data', '--new', "5", "--deleted", "6", "--preapproved", "7", "--approved", "8",
                     "--duplicates", "0", stdout=StringIO())
        self.assertEqual(Membership.objects.filter(status="N").count(), 5)
        self.assertEqual(Membership.objects.filter(status="D").count(), 6)
        self.assertEqual(Membership.objects.filter(status="P").count(), 7)
        self.assertEqual(Membership.objects.filter(status="A").count(), 8)


class TestProcountorApi(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        self.user = User.objects.get(id=1)
        self.m = create_dummy_member('N', mid=11)
        self.m.preapprove(self.user)
        self.m.approve(self.user)
        cycle_start = datetime(2014, 9, 6)
        self.cycle = BillingCycle(membership=self.m, start=cycle_start)
        self.cycle.save()
        self.bill = Bill(billingcycle=self.cycle)
        self.bill.save()

    def tearDown(self):
        CancelledBill.objects.all().delete()
        self.bill.delete()
        Bill.objects.all().delete()
        Payment.objects.all().delete()
        BillingCycle.objects.all().delete()
        self.cycle.delete()
        self.m.delete()

    def test_parse_bankstatement(self):
        """
        Test parsing Procountor bank statement JSON messages
        :return:
        """
        statement = ProcountorBankStatement(json.loads("""
        {
          "id": 1,
          "accountNumber": "string",
          "startDate": "2018-06-02",
          "endDate": "2018-06-02",
          "currency": "EUR",
          "numberOfDeposits": 1,
          "depositSum": 1,
          "numberOfWithdrawals": 1,
          "withdrawalSum": 1,
          "startBalance": 1,
          "endBalance": 1,
          "events": [
            {
              "id": 2,
              "payDate": "2018-06-02",
              "valueDate": "2018-06-02",
              "sum": 1,
              "accountNumber": "string",
              "name": "string",
              "explanationCode": 1,
              "archiveCode": "string",
              "message": "string",
              "reference": "string",
              "allocated": true,
              "invoiceId": 1,
              "productId": 1,
              "endToEndId": 1,
              "attachments": [
                {
                  "id": 1,
                  "name": "Picture.jpg",
                  "referenceType": "INVOICE",
                  "referenceId": 1,
                  "mimeType": "string"
                }
              ]
            }
          ]
        }
        """))

        self.assertEqual(len(statement.events), 1)

        event = statement.events[0]

        self.assertEqual(statement.id, 1)
        self.assertEqual(statement.accountNumber, "string")
        self.assertEqual(statement.startDate, datetime.strptime("2018-06-02", "%Y-%m-%d"))
        self.assertEqual(statement.endDate, datetime.strptime("2018-06-02", "%Y-%m-%d"))
        self.assertEqual(statement.currency, "EUR")
        self.assertEqual(statement.numberOfDeposits, 1)
        self.assertEqual(statement.numberOfDeposits, 1)
        self.assertEqual(statement.withdrawalSum, 1)
        self.assertEqual(statement.startBalance, 1)
        self.assertEqual(statement.endBalance, 1)
        self.assertEqual(event.id, 2)
        self.assertEqual(event.payDate, datetime.strptime("2018-06-02", "%Y-%m-%d"))
        self.assertEqual(event.valueDate, datetime.strptime("2018-06-02", "%Y-%m-%d"))
        self.assertEqual(event.sum, 1)
        self.assertEqual(event.accountNumber, "string")
        self.assertEqual(event.name, "string")
        self.assertEqual(event.explanationCode, 1)
        self.assertEqual(event.archiveCode, "string")
        self.assertEqual(event.message, "string")
        self.assertEqual(event.reference, "string")
        self.assertEqual(event.allocated, True)
        self.assertEqual(event.invoiceId, 1)
        self.assertEqual(event.productId, 1)
        self.assertEqual(event.endToEndId, 1)

    def test_process_payments(self):
        """
        Test marking bill paid by imported bank statement from Procountor
        :return:
        """
        makebills()
        billing_cycle = self.m.billingcycle_set.first()
        bill = billing_cycle.first_bill()

        # Convert to JSON to verify type conversions
        row = json.dumps({
                "id": 2,
                "payDate": bill.created.strftime("%Y-%m-%d"),
                "valueDate": bill.created.strftime("%Y-%m-%d"),
                "sum": float(billing_cycle.sum),
                "accountNumber": "FI12345678901",
                "name": self.m.name(),
                "explanationCode": 705,
                "archiveCode": "ABC123456789",
                "message": "",
                "reference": billing_cycle.reference_number,
                "allocated": True,
                "invoiceId": 0,
                "productId": 0,
                "endToEndId": 0,
                "attachments": []
        })

        event = ProcountorBankStatementEvent(row=json.loads(row))

        # Process payments
        process_payments([event])

        # Refresh billing cycle
        billing_cycle = self.m.billingcycle_set.first()

        self.assertEqual(billing_cycle.payment_set.count(), 1, "Payment not imported")

        payment = billing_cycle.payment_set.first()

        self.assertEqual(payment.reference_number, billing_cycle.reference_number)
        self.assertTrue(billing_cycle.is_paid, "Payment is not paid?")

    def test_process_payment_correct(self):
        today = datetime.now().strftime("%Y-%m-%d")
        payment = {
            "id": 42,
            "accountNumber": "FI2112345600000785",
            "valueDate": today,
            "paymentDate": today,
            "sum": Decimal(self.cycle.get_fee()),
            "name": "TEST USER",
            "bankReference": self.bill.reference_number(),
            "archiveId": "ABC123",
            "allocated": True,
            "invoiceId": 0,
        }
        payments = [ProcountorReferencePayment(payment)]
        process_payments(payments, user=self.user)
        cycle = BillingCycle.objects.get(id=self.cycle.id)
        self.assertTrue(cycle.is_paid)

    def test_process_payment_correct_with_padding(self):
        today = datetime.now().strftime("%Y-%m-%d")
        payment = {
            "id": 42,
            "accountNumber": "FI2112345600000785",
            "valueDate": today,
            "paymentDate": today,
            "sum": Decimal(self.cycle.get_fee()),
            "name": "TEST USER",
            "bankReference": "000 " + self.bill.reference_number(),
            "archiveId": "ABC123",
            "allocated": True,
            "invoiceId": 0,
        }
        payments = [ProcountorReferencePayment(payment)]
        cycle = BillingCycle.objects.get(id=self.cycle.id)
        self.assertFalse(cycle.is_paid)
        process_payments(payments, user=self.user)
        cycle = BillingCycle.objects.get(id=self.cycle.id)
        self.assertTrue(cycle.is_paid)

    def test_process_payment_negative_sum(self):
        today = datetime.now().strftime("%Y-%m-%d")
        payment = {
            "id": 42,
            "accountNumber": "FI2112345600000785",
            "valueDate": today,
            "paymentDate": today,
            "sum": Decimal(-40),
            "name": "TEST USER",
            "bankReference": self.bill.reference_number(),
            "archiveId": "ABC123",
            "allocated": True,
            "invoiceId": 0,
        }
        payments = [ProcountorReferencePayment(payment)]

        payments_at_start = Payment.objects.count()

        process_payments(payments, user=self.user)
        cycle = BillingCycle.objects.get(id=self.cycle.id)
        self.assertFalse(cycle.is_paid)

        payments_at_end = Payment.objects.count()

        self.assertEqual(payments_at_start, payments_at_end, "No new payments should be imported")

    def test_process_payment_payment_in_future(self):
        tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        payment = {
            "id": 42,
            "accountNumber": "FI2112345600000785",
            "valueDate": tomorrow,
            "paymentDate": tomorrow,
            "sum": Decimal(-40),
            "name": "TEST USER",
            "bankReference": self.bill.reference_number(),
            "archiveId": "ABC123",
            "allocated": True,
            "invoiceId": 0,
        }
        payments = [ProcountorReferencePayment(payment)]

        payments_at_start = Payment.objects.count()

        process_payments(payments, user=self.user)
        cycle = BillingCycle.objects.get(id=self.cycle.id)
        self.assertFalse(cycle.is_paid)

        payments_at_end = Payment.objects.count()

        self.assertEqual(payments_at_start, payments_at_end, "No new payments should be imported")

    def test_process_payment_unknown_payment(self):
        today = datetime.now().strftime("%Y-%m-%d")
        payment = {
            "id": 42,
            "accountNumber": "FI2112345600000785",
            "valueDate": today,
            "paymentDate": today,
            "sum": Decimal(40),
            "name": "TEST USER",
            "bankReference": "66666",
            "archiveId": "ABC123",
            "allocated": True,
            "invoiceId": 0,
        }

        payments_at_start = Payment.objects.count()

        payments = [ProcountorReferencePayment(payment)]
        process_payments(payments, user=self.user)
        cycle = BillingCycle.objects.get(id=self.cycle.id)
        self.assertFalse(cycle.is_paid)

        payments_at_end = Payment.objects.count()

        self.assertEqual(payments_at_start, payments_at_end-1, "One new unknown payment should be imported")

    def test_process_payment_sepa_payment_reference(self):
        today = datetime.now().strftime("%Y-%m-%d")
        event = {
                    "invoiceId": 0,
                    "name": "Firstname Lastname",
                    "payDate": today,
                    "sum": 40.0,
                    "message": "SEPA-MAKSU                         %s                         OKOYFIHH\n" %
                               group_reference(self.bill.reference_number()),
                    "endToEndId": 0,
                    "explanationCode": 710,
                    "valueDate": today,
                    "archiveCode": "1810015UTZ00000000",
                    "allocated": False,
                    "id": 1234,
                    "productId": 0
                }

        payments_at_start = Payment.objects.count()

        payments = [ProcountorBankStatementEvent(event)]
        process_payments(payments, user=self.user)
        cycle = BillingCycle.objects.get(id=self.cycle.id)
        self.assertTrue(cycle.is_paid, "Billing cycle should be paid")

        payments_at_end = Payment.objects.count()

        self.assertEqual(payments_at_start, payments_at_end -1, "One new known SEPA payment should be imported")


    def test_process_payment_sepa_payment_no_reference(self):
        today = datetime.now().strftime("%Y-%m-%d")
        event = {
                    "invoiceId": 0,
                    "name": "Firstname Lastname",
                    "payDate": today,
                    "sum": 40.0,
                    "message": "SEPA-MAKSU                         Ehka jasenmaksu                         OKOYFIHH\n",
                    "endToEndId": 0,
                    "explanationCode": 710,
                    "valueDate": today,
                    "archiveCode": "1810015UTZ00000000",
                    "allocated": False,
                    "id": 1234,
                    "productId": 0
                }

        payments_at_start = Payment.objects.count()

        payments = [ProcountorBankStatementEvent(event)]
        process_payments(payments, user=self.user)
        cycle = BillingCycle.objects.get(id=self.cycle.id)
        self.assertFalse(cycle.is_paid, "Billing cycle should not be paid")

        payments_at_end = Payment.objects.count()

        self.assertEqual(payments_at_start, payments_at_end - 1, "One new unknown SEPA payment should be imported")

    def test_process_payment_with_null_name(self):
        """
        Test event with null name field
        :return:
        """
        today = datetime.now().strftime("%Y-%m-%d")
        event = {
            "invoiceId": 0,
            "name": None,
            "payDate": today,
            "sum": 40.0,
            "message": "SEPA-MAKSU                         Ehka jasenmaksu                         OKOYFIHH\n",
            "endToEndId": 0,
            "explanationCode": 710,
            "valueDate": today,
            "archiveCode": "1810015UTZ00000000",
            "allocated": False,
            "id": 1234,
            "productId": 0
        }

        payments_at_start = Payment.objects.count()

        payments = [ProcountorBankStatementEvent(event)]
        process_payments(payments, user=self.user)
        cycle = BillingCycle.objects.get(id=self.cycle.id)
        self.assertFalse(cycle.is_paid, "Billing cycle should not be paid")

        payments_at_end = Payment.objects.count()

        self.assertEqual(payments_at_start, payments_at_end - 1, "One new unknown SEPA payment should be imported")
        self.assertEqual(payments[0].name, "")


class ReferenceParsingTest(TestCase):
    def setUp(self):
        self.reference = generate_membership_bill_reference_number(1234, 2026)

    def test_normalize_national_reference(self):
        self.assertEqual(normalize_reference(group_right(self.reference)), self.reference)
        self.assertEqual(normalize_reference("000" + self.reference), self.reference)

    def test_rf_reference_number(self):
        self.assertEqual(BillingCycle(reference_number="218012").get_rf_reference_number(), "RF28218012")
        self.assertEqual(BillingCycle(reference_number="21 8012").get_rf_reference_number(), "RF28218012")

    def test_normalize_rf_reference(self):
        cycle = BillingCycle(reference_number=self.reference)
        rf_reference = cycle.get_rf_reference_number()
        self.assertEqual(normalize_reference(rf_reference), self.reference)
        self.assertEqual(normalize_reference(group_right(rf_reference, group_size=4).lower()), self.reference)

    def test_normalize_rejects_invalid(self):
        wrong_check = self.reference[:-1] + str((int(self.reference[-1]) + 1) % 10)
        for text in [None, "", "Ehka jasenmaksu", "OKOYFIHH", wrong_check, "RF00" + self.reference, "RFXX123", "123"]:
            self.assertIsNone(normalize_reference(text), "%r should not be a reference" % text)

    def test_membership_id_from_reference(self):
        self.assertEqual(membership_id_from_reference(self.reference), 1234)
        self.assertEqual(membership_id_from_reference(group_right(self.reference)), 1234)
        # Valid reference number that is not in the membership fee format
        self.assertIsNone(membership_id_from_reference(reference_numbers.add_checknumber("1234567")))
        self.assertIsNone(membership_id_from_reference("not a reference"))

    def test_sepa_message_with_country_column(self):
        message = "SEPA-MAKSU".ljust(35) + group_right(self.reference).ljust(35) + "HANDSESSXXX".ljust(35) + "FI"
        self.assertEqual(reference_from_sepa_message(message), self.reference)

    def test_sepa_instant_payment_message(self):
        message = "SEPA PIKASIIRTO".ljust(35) + group_right(self.reference).ljust(35) + "REVOLT21XXX"
        self.assertEqual(reference_from_sepa_message(message), self.reference)

    def test_sepa_message_with_rf_reference(self):
        rf_reference = BillingCycle(reference_number=self.reference).get_rf_reference_number()
        message = "SEPA-MAKSU".ljust(35) + rf_reference.ljust(35) + "OKOYFIHH\n"
        self.assertEqual(reference_from_sepa_message(message), self.reference)

    def test_sepa_message_without_reference(self):
        for message in ["SEPA-MAKSU".ljust(35) + "Ehka jasenmaksu".ljust(35) + "OKOYFIHH",
                        "SEPA-MAKSU".ljust(35) + "HANDSESSXXX".ljust(35) + "FI",
                        "SEPA-MAKSU", "Jasenmaksu " + self.reference, "", None]:
            self.assertIsNone(reference_from_sepa_message(message), "%r has no reference" % message)


class PaymentMatchingTest(TestCase):
    fixtures = ['membership_fees.json', 'test_user.json']

    def setUp(self):
        settings.BILLING_CC_EMAIL = None
        self.user = User.objects.get(id=1)
        self.m = create_dummy_member('N')
        self.m.preapprove(self.user)
        self.m.approve(self.user)
        self.transaction_counter = 0
        mail.outbox = []

    def create_cycle(self, start, paid=False):
        cycle = BillingCycle(membership=self.m, start=start)
        cycle.save()
        Bill(billingcycle=cycle).save()
        if paid:
            self.transaction_counter += 1
            payment = Payment(billingcycle=cycle, amount=cycle.sum, payment_day=start + timedelta(days=5),
                              transaction_id="PAID%d" % self.transaction_counter, type="Viitesiirto",
                              reference_number=cycle.reference_number, payer_name="TEST USER")
            payment.save()
            cycle.update_is_paid()
        return cycle

    def reference_payment(self, reference, amount=None, days_ago=0):
        self.transaction_counter += 1
        day = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")
        return ProcountorReferencePayment({
            "id": self.transaction_counter,
            "accountNumber": "FI2112345600000785",
            "valueDate": day,
            "paymentDate": day,
            "sum": Decimal(40) if amount is None else amount,
            "name": "TEST USER",
            "bankReference": reference,
            "archiveId": "MATCH%d" % self.transaction_counter,
            "allocated": True,
            "invoiceId": 0,
        })

    def bank_statement_event(self, message, explanation_code=700, amount=40.0):
        self.transaction_counter += 1
        today = datetime.now().strftime("%Y-%m-%d")
        return ProcountorBankStatementEvent({
            "invoiceId": 0,
            "name": "Firstname Lastname",
            "payDate": today,
            "sum": amount,
            "message": message,
            "endToEndId": 0,
            "explanationCode": explanation_code,
            "valueDate": today,
            "archiveCode": "MATCHEVENT%d" % self.transaction_counter,
            "allocated": False,
            "id": self.transaction_counter,
            "productId": 0,
        })

    def imported_payment(self):
        """The payment that the test imported, as opposed to the ones that paid earlier cycles"""
        return Payment.objects.get(transaction_id__startswith="MATCH")

    def assert_paid_by(self, cycle, payment_count=1):
        cycle = BillingCycle.objects.get(id=cycle.id)
        self.assertTrue(cycle.is_paid, "Billing cycle should be paid")
        self.assertEqual(cycle.payment_set.count(), payment_count)
        return cycle

    def assert_unpaid(self, cycle):
        cycle = BillingCycle.objects.get(id=cycle.id)
        self.assertFalse(cycle.is_paid, "Billing cycle should not be paid")
        self.assertEqual(cycle.payment_set.count(), 0)

    def test_sepa_payment_by_payment_service(self):
        """Reference inside the message of an event with explanation code 700"""
        cycle = self.create_cycle(datetime.now())
        message = "SEPA-MAKSU".ljust(35) + group_right(cycle.reference_number).ljust(35) + \
                  "HANDSESSXXX".ljust(35) + "FI"
        process_payments([self.bank_statement_event(message)], user=self.user)
        cycle = self.assert_paid_by(cycle)
        self.assertEqual(cycle.payment_set.first().reference_number, cycle.reference_number)

    def test_sepa_instant_payment_by_payment_service(self):
        cycle = self.create_cycle(datetime.now())
        message = "SEPA PIKASIIRTO".ljust(35) + group_right(cycle.reference_number).ljust(35) + "REVOLT21XXX"
        process_payments([self.bank_statement_event(message)], user=self.user)
        self.assert_paid_by(cycle)

    def test_sepa_payment_with_invalid_reference(self):
        cycle = self.create_cycle(datetime.now())
        wrong = cycle.reference_number[:-1] + str((int(cycle.reference_number[-1]) + 1) % 10)
        message = "SEPA-MAKSU".ljust(35) + wrong.ljust(35) + "HANDSESSXXX".ljust(35) + "FI"
        process_payments([self.bank_statement_event(message)], user=self.user)
        self.assert_unpaid(cycle)
        payment = self.imported_payment()
        self.assertEqual(payment.reference_number, "")
        self.assertFalse(payment.duplicate)

    def test_old_reference_pays_unpaid_cycle(self):
        old_cycle = self.create_cycle(datetime.now() - timedelta(days=365), paid=True)
        new_cycle = self.create_cycle(datetime.now())
        messages = process_payments([self.reference_payment(old_cycle.reference_number)], user=self.user)
        new_cycle = self.assert_paid_by(new_cycle)
        payment = new_cycle.payment_set.first()
        self.assertEqual(payment.reference_number, old_cycle.reference_number)
        self.assertFalse(payment.duplicate)
        self.assertEqual(BillingCycle.objects.get(id=old_cycle.id).payment_set.count(), 1)
        self.assertTrue(any("old reference" in entry.change_message for entry in payment.logs.all()))
        self.assertTrue(any(str(_("old reference")) in str(message[2]) for message in messages))

    def test_old_reference_with_wrong_amount_is_duplicate(self):
        old_cycle = self.create_cycle(datetime.now() - timedelta(days=365), paid=True)
        new_cycle = self.create_cycle(datetime.now())
        process_payments([self.reference_payment(old_cycle.reference_number, amount=Decimal(35))],
                         user=self.user)
        self.assert_unpaid(new_cycle)
        payment = self.imported_payment()
        self.assertTrue(payment.duplicate)
        self.assertIsNone(payment.billingcycle)

    def test_old_reference_without_unpaid_cycle_is_duplicate(self):
        old_cycle = self.create_cycle(datetime.now() - timedelta(days=365), paid=True)
        new_cycle = self.create_cycle(datetime.now(), paid=True)
        process_payments([self.reference_payment(old_cycle.reference_number)], user=self.user)
        payment = self.imported_payment()
        self.assertTrue(payment.duplicate)
        self.assertIsNone(payment.billingcycle)
        self.assertEqual(BillingCycle.objects.get(id=new_cycle.id).payment_set.count(), 1)

    def test_old_reference_pays_oldest_unpaid_cycle(self):
        paid_cycle = self.create_cycle(datetime.now() - timedelta(days=730), paid=True)
        older_unpaid = self.create_cycle(datetime.now() - timedelta(days=365))
        newer_unpaid = self.create_cycle(datetime.now())
        process_payments([self.reference_payment(paid_cycle.reference_number)], user=self.user)
        self.assert_paid_by(older_unpaid)
        self.assert_unpaid(newer_unpaid)

    def test_reference_of_cycle_not_in_database(self):
        """A reference from a year for which there is no billing cycle still identifies the member"""
        cycle = self.create_cycle(datetime.now())
        legacy_reference = generate_membership_bill_reference_number(self.m.id, 2009)
        self.assertNotEqual(legacy_reference, cycle.reference_number)
        process_payments([self.reference_payment(legacy_reference)], user=self.user)
        self.assert_paid_by(cycle)

    def test_old_reference_of_unknown_member(self):
        cycle = self.create_cycle(datetime.now())
        reference = generate_membership_bill_reference_number(self.m.id + 1000, 2009)
        process_payments([self.reference_payment(reference)], user=self.user)
        self.assert_unpaid(cycle)
        payment = self.imported_payment()
        self.assertFalse(payment.duplicate)

    def test_old_reference_of_dissociated_member(self):
        old_cycle = self.create_cycle(datetime.now() - timedelta(days=365), paid=True)
        new_cycle = self.create_cycle(datetime.now())
        self.m.request_dissociation(self.user)
        process_payments([self.reference_payment(old_cycle.reference_number)], user=self.user)
        self.assert_unpaid(new_cycle)
        self.assertTrue(self.imported_payment().duplicate)

    def test_old_payment_is_not_moved_to_new_bill(self):
        """A payment made long before the bill was created is not paying that bill"""
        old_cycle = self.create_cycle(datetime.now() - timedelta(days=365), paid=True)
        new_cycle = self.create_cycle(datetime.now())
        too_old = settings.EARLY_PAYMENT_MAX_DAYS + 5
        process_payments([self.reference_payment(old_cycle.reference_number, days_ago=too_old)],
                         user=self.user)
        self.assert_unpaid(new_cycle)
        self.assertTrue(self.imported_payment().duplicate)

    def expiring_paid_cycle(self):
        """A paid billing cycle that ends this month, so that makebills creates the next one"""
        now = datetime.now()
        cycle = self.create_cycle(now - timedelta(days=365))
        cycle.end = datetime(now.year, now.month, calendar.monthrange(now.year, now.month)[1], 23, 59, 59)
        cycle.save()
        first_payment = Payment(billingcycle=cycle, amount=cycle.sum, payment_day=now - timedelta(days=340),
                                transaction_id="FIRSTPAYMENT", reference_number=cycle.reference_number,
                                type="Viitesiirto", payer_name="TEST USER")
        first_payment.save()
        cycle.update_is_paid()
        self.assertTrue(cycle.is_paid)
        return cycle

    def test_early_payment_pays_new_cycle(self):
        """Standing order pays with last year's reference before this year's bill exists"""
        old_cycle = self.expiring_paid_cycle()
        messages = process_payments([self.reference_payment(old_cycle.reference_number, days_ago=10)],
                                    user=self.user)

        # The payment is set aside as handled, to wait for the next bill
        early_payment = self.imported_payment()
        self.assertIsNone(early_payment.billingcycle)
        self.assertTrue(early_payment.ignore)
        self.assertFalse(early_payment.duplicate)
        self.assertEqual(early_payment.comment, str(_("possible early payment")))
        self.assertTrue(any(str(early_payment) in str(message[2]) for message in messages))
        mail.outbox = []

        makebills()

        self.assertEqual(self.m.billingcycle_set.count(), 2)
        new_cycle = self.m.billingcycle_set.latest('end')
        self.assertTrue(new_cycle.is_paid)
        self.assertEqual(new_cycle.bill_set.count(), 1, "The bill exists for bookkeeping")
        self.assertEqual(len(mail.outbox), 0, "A bill that is already paid is not sent")
        early_payment = self.imported_payment()
        self.assertEqual(early_payment.billingcycle, new_cycle)
        self.assertFalse(early_payment.ignore)
        self.assertEqual(early_payment.comment, "")
        self.assertTrue(any("early payment" in entry.change_message for entry in early_payment.logs.all()))

    def test_early_payment_is_not_imported_twice(self):
        old_cycle = self.expiring_paid_cycle()
        payments = [self.reference_payment(old_cycle.reference_number, days_ago=10)]
        process_payments(payments, user=self.user)
        process_payments(payments, user=self.user)
        self.assertEqual(self.imported_payment().logs.count(), 1)

    def test_old_duplicate_is_not_an_early_payment(self):
        old_cycle = self.expiring_paid_cycle()
        too_old = settings.EARLY_PAYMENT_MAX_DAYS + 40
        process_payments([self.reference_payment(old_cycle.reference_number, days_ago=too_old)],
                         user=self.user)
        payment = self.imported_payment()
        self.assertTrue(payment.duplicate)
        self.assertFalse(payment.ignore)
        mail.outbox = []

        makebills()

        new_cycle = self.m.billingcycle_set.latest('end')
        self.assertFalse(new_cycle.is_paid)
        self.assertEqual(len(mail.outbox), 1, "The bill is sent as usual")
        self.assertIsNone(self.imported_payment().billingcycle)

    def test_payment_made_twice_on_same_day_is_duplicate(self):
        cycle = self.expiring_paid_cycle()
        first_payment = cycle.payment_set.get()
        first_payment.payment_day = datetime.now() - timedelta(days=10)
        first_payment.save()
        process_payments([self.reference_payment(cycle.reference_number, days_ago=10)], user=self.user)
        payment = self.imported_payment()
        self.assertTrue(payment.duplicate)
        self.assertFalse(payment.ignore)

    def test_early_payment_with_other_sum_is_duplicate(self):
        old_cycle = self.expiring_paid_cycle()
        process_payments([self.reference_payment(old_cycle.reference_number, amount=Decimal(35), days_ago=10)],
                         user=self.user)
        payment = self.imported_payment()
        self.assertTrue(payment.duplicate)
        self.assertFalse(payment.ignore)

    def test_early_payment_with_reference_of_cycle_not_in_database(self):
        self.expiring_paid_cycle()
        legacy_reference = generate_membership_bill_reference_number(self.m.id, 2009)
        process_payments([self.reference_payment(legacy_reference, days_ago=10)], user=self.user)
        self.assertTrue(self.imported_payment().ignore)
        mail.outbox = []

        makebills()

        self.assertTrue(self.m.billingcycle_set.latest('end').is_paid)
        self.assertEqual(len(mail.outbox), 0)

    def test_payment_handled_by_administrator_does_not_pay_new_cycle(self):
        """A payment that an administrator has marked as ignored, for example after a refund"""
        old_cycle = self.expiring_paid_cycle()
        too_old = settings.EARLY_PAYMENT_MAX_DAYS + 40
        process_payments([self.reference_payment(old_cycle.reference_number, days_ago=too_old)],
                         user=self.user)
        Payment.objects.filter(billingcycle=None).update(ignore=True, comment="palautettu TN#123")
        mail.outbox = []

        makebills()

        self.assertFalse(self.m.billingcycle_set.latest('end').is_paid)
        self.assertEqual(len(mail.outbox), 1)

    def test_early_payment_with_changed_comment_does_not_pay_new_cycle(self):
        """An administrator takes over a payment that was set aside by changing its comment"""
        old_cycle = self.expiring_paid_cycle()
        process_payments([self.reference_payment(old_cycle.reference_number, days_ago=10)], user=self.user)
        Payment.objects.filter(billingcycle=None).update(comment="palautettu TN#123")
        mail.outbox = []

        makebills()

        self.assertFalse(self.m.billingcycle_set.latest('end').is_paid)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIsNone(self.imported_payment().billingcycle)

    def test_early_payment_smaller_than_new_bill(self):
        """If the fee has changed, the payment is attached and the bill is still sent"""
        old_cycle = self.expiring_paid_cycle()
        process_payments([self.reference_payment(old_cycle.reference_number, days_ago=10)], user=self.user)
        Payment.objects.filter(billingcycle=None).update(amount=Decimal(35))
        mail.outbox = []

        makebills()

        new_cycle = self.m.billingcycle_set.latest('end')
        self.assertFalse(new_cycle.is_paid)
        self.assertEqual(self.imported_payment().billingcycle, new_cycle)
        self.assertEqual(len(mail.outbox), 1)

    def test_early_payment_of_other_member(self):
        self.expiring_paid_cycle()
        other_reference = generate_membership_bill_reference_number(self.m.id + 1000, 2009)
        process_payments([self.reference_payment(other_reference, days_ago=10)], user=self.user)
        self.assertFalse(self.imported_payment().ignore)
        mail.outbox = []

        makebills()

        self.assertFalse(self.m.billingcycle_set.latest('end').is_paid)
        self.assertEqual(len(mail.outbox), 1)
