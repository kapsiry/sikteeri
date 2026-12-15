# -*- coding: utf-8 -*-

from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import logging
from django.core.files.storage import FileSystemStorage
from membership.billing.pdf_utils import get_bill_pdf, create_reminder_pdf

from membership.reference_numbers import barcode_4, group_right,\
    generate_membership_bill_reference_number

import traceback
import textwrap
import uuid
from email import utils as emailutils

from io import StringIO, BytesIO

from django.core.exceptions import ObjectDoesNotExist
from django.db import models
from django.db import transaction
from django.db.models import Q, Sum, Count
from django.utils import formats
from django.utils.translation import gettext_lazy as _
import django.utils.timezone
from django.conf import settings
from django.template.loader import render_to_string
from django.forms import ValidationError
from django.core.validators import RegexValidator, MinValueValidator, MaxValueValidator

from django.db.models.query import QuerySet

from django.contrib.contenttypes.models import ContentType

from .utils import log_change, tupletuple_to_dict

from membership.signals import send_as_email, send_preapprove_email, send_duplicate_payment_notice
from .email_utils import bill_sender, preapprove_email_sender, duplicate_payment_sender, format_email,\
    billing_message


logger = logging.getLogger("membership.models")


class BillingEmailNotFound(Exception):
    pass


class MembershipOperationError(Exception):
    pass


class MembershipAlreadyStatus(MembershipOperationError):
    pass


class PaymentAttachedError(Exception): pass


MEMBER_TYPES = (('P', _('Person')),
                ('J', _('Junior')),
                ('S', _('Supporting')),
                ('O', _('Organization')),
                ('H', _('Honorary')))
MEMBER_TYPES_DICT = tupletuple_to_dict(MEMBER_TYPES)


STATUS_NEW = 'N'
STATUS_PREAPPROVED = 'P'
STATUS_APPROVED = 'A'
STATUS_DIS_REQUESTED = 'S'
STATUS_DISASSOCIATED = 'I'
STATUS_DELETED = 'D'
MEMBER_STATUS = ((STATUS_NEW, _('New')),
                 (STATUS_PREAPPROVED, _('Pre-approved')),
                 (STATUS_APPROVED, _('Approved')),
                 (STATUS_DIS_REQUESTED, _('Dissociation requested')),
                 (STATUS_DISASSOCIATED, _('Dissociated')),
                 (STATUS_DELETED, _('Deleted')))
MEMBER_STATUS_DICT = tupletuple_to_dict(MEMBER_STATUS)

BILL_EMAIL = 'E'
BILL_PAPER = 'P'
BILL_SMS = 'S'
# Given to the e-invoice operator to be delivered as an e-invoice
BILL_EINVOICE = 'I'
BILL_TYPES = (
    (BILL_EMAIL, _('Email bill')),
    (BILL_PAPER, _('Paper')),
    (BILL_SMS, _('SMS')),
    (BILL_EINVOICE, _('E-invoice')),
)
BILL_TYPES_DICT = tupletuple_to_dict(BILL_TYPES)

INVOICING_CHANNEL_EMAIL = 'E'
INVOICING_CHANNEL_EINVOICE = 'I'
INVOICING_CHANNELS = (
    (INVOICING_CHANNEL_EMAIL, _('Email bill')),
    (INVOICING_CHANNEL_EINVOICE, _('E-invoice')),
)

validate_einvoice_address = RegexValidator(
    r'^ *(?:[A-Za-z0-9] *){8,35}$', _('An e-invoice address has 8 to 35 letters and digits.'))
validate_einvoice_operator = RegexValidator(
    r'^ *(?:[A-Za-z0-9] *){4,35}$', _('An operator code has 4 to 35 letters and digits.'))
validate_single_line = RegexValidator(
    r'^[^\r\n;]*$', _('Only one line, without semicolons.'))


def address_lines(street_address):
    """A street address may have several lines. Returns the lines that have text."""
    return [' '.join(line.split()) for line in (street_address or '').splitlines() if line.strip()]


def logging_log_change(sender, instance, created, **kwargs):
    operation = "created" if created else "modified"
    logger.info('%s %s: %s' % (sender.__name__, operation, repr(instance)))


def _get_logs(self):
    '''Gets the log entries related to this object.
    Getter to be used as property instead of GenericRelation'''
    my_class = self.__class__
    ct = ContentType.objects.get_for_model(my_class)
    object_logs = ct.logentry_set.filter(object_id=self.id)
    return object_logs


class Contact(models.Model):
    logs = property(_get_logs)

    last_changed = models.DateTimeField(auto_now=True, verbose_name=_('contact changed'))
    created = models.DateTimeField(auto_now_add=True, verbose_name=_('contact created'))

    first_name = models.CharField(max_length=128, verbose_name=_('First name'), blank=True) # Primary first name
    given_names = models.CharField(max_length=128, verbose_name=_('Given names'), blank=True)
    last_name = models.CharField(max_length=128, verbose_name=_('Last name'), blank=True)
    organization_name = models.CharField(max_length=256, verbose_name=_('Organization name'), blank=True)

    # The postal address is required from a member's own contact. A billing or
    # technical contact may leave it empty and then the member's own address is used.
    street_address = models.CharField(max_length=128, blank=True, verbose_name=_('Street address'))
    postal_code = models.CharField(max_length=10, blank=True, verbose_name=_('Postal code'))
    post_office = models.CharField(max_length=128, blank=True, verbose_name=_('Post office'))
    country = models.CharField(max_length=128, blank=True, verbose_name=_('Country'))
    phone = models.CharField(max_length=64, blank=True, verbose_name=_('Phone'))
    sms = models.CharField(max_length=64, blank=True, verbose_name=_('SMS number'))
    email = models.EmailField(blank=True, verbose_name=_('E-mail'))
    homepage = models.URLField(blank=True, verbose_name=_('Homepage'))

    def save(self, *args, **kwargs):
        if self.homepage:
            if '://' not in self.homepage:
                self.homepage = "http://{homepage}".format(homepage=self.homepage)

        if self.organization_name:
            if len(self.organization_name) < 5:
                raise Exception("Organization's name should be at least 5 characters.")
        super(Contact, self).save(*args, **kwargs)

    def delete_if_no_references(self, user):
        person = Q(person=self)
        org = Q(organization=self)
        billing = Q(billing_contact=self)
        tech = Q(tech_contact=self)
        refs = Membership.objects.filter(person | org | billing | tech)
        if refs.count() == 0:
            logger.info("Deleting contact %s: no more references (by %s)" % (
                str(self), str(user)))
            self.logs.delete()
            self.delete()

    def find_memberid(self):
        # Is there better way to find a memberid?
        try:
            return Membership.objects.get(person_id=self.id).id
        except Membership.DoesNotExist:
            pass
        try:
            return Membership.objects.get(organization_id=self.id).id
        except Membership.DoesNotExist:
            pass
        try:
            return Membership.objects.get(billing_contact_id=self.id).id
        except Membership.DoesNotExist:
            pass
        try:
            return Membership.objects.get(tech_contact_id=self.id).id
        except Membership.DoesNotExist:
            return None

    def email_to(self):
        if self.email:
            return format_email(name=self.name(), email=self.email)
        return None

    def name(self):
        if self.organization_name:
            return self.organization_name
        else:
            return ('%s %s' % (self.first_name, self.last_name)).strip()

    def __str__(self):
        if self.organization_name:
            return self.organization_name
        else:
            return ('%s %s' % (self.last_name, self.first_name)).strip()


class MembershipManager(models.Manager):
    def sort(self, sortkey):
        qs = MembershipQuerySet(self.model)
        return qs.sort(sortkey)

    def get_query_set(self):
        return MembershipQuerySet(self.model)


class MembershipQuerySet(QuerySet):
    def sort(self, sortkey):
        sortkey = sortkey.strip()
        reverse = False
        if sortkey == "name":
            return self.order_by("person__first_name",
                                 "organization__organization_name")
        elif sortkey == "-name":
            return self.order_by("person__first_name",
                                     "organization__organization_name"
                                     ).reverse()
        elif sortkey == "last_name":
            return self.order_by("person__last_name",
                                 "organization__organization_name")
        elif sortkey == "-last_name":
            return self.order_by("person__last_name",
                                 "organization__organization_name").reverse()
        return self.order_by(sortkey)


class Membership(models.Model):
    class Meta:
        permissions = (
            ("read_members", "Can read member details"),
            ("manage_members", "Can change details, pre-/approve"),
            ("delete_members", "Can delete members"),
            ("dissociate_members", "Can dissociate members"),
            ("request_dissociation_for_member", "Can request dissociation for member"),
        )

    logs = property(_get_logs)

    type = models.CharField(max_length=1, choices=MEMBER_TYPES, verbose_name=_('Membership type'))
    status = models.CharField(max_length=1, choices=MEMBER_STATUS, default=STATUS_NEW, verbose_name=_('Membership status'))
    created = models.DateTimeField(auto_now_add=True, verbose_name=_('Membership created'))
    approved = models.DateTimeField(blank=True, null=True, verbose_name=_('Membership approved'))
    last_changed = models.DateTimeField(auto_now=True, verbose_name=_('Membership changed'))
    public_memberlist = models.BooleanField(_('Show in the memberlist'), default=False)

    municipality = models.CharField(_('Home municipality'), max_length=128, blank=True)
    nationality = models.CharField(_('Nationality'), max_length=128)
    birth_year = models.IntegerField(_('Year of birth'), null=True, blank=True)
    organization_registration_number = models.CharField(_('Business ID'),
                                                        blank=True, max_length=15)

    person = models.ForeignKey('Contact', related_name='person_set', verbose_name=_('Person'), blank=True, null=True,
                               on_delete=models.PROTECT)
    billing_contact = models.ForeignKey('Contact', related_name='billing_set', verbose_name=_('Billing contact'),
                                        blank=True, null=True, on_delete=models.PROTECT)
    tech_contact = models.ForeignKey('Contact', related_name='tech_contact_set', verbose_name=_('Technical contact'),
                                     blank=True, null=True, on_delete=models.PROTECT)
    organization = models.ForeignKey('Contact', related_name='organization_set', verbose_name=_('Organization'),
                                     blank=True, null=True, on_delete=models.PROTECT)

    extra_info = models.TextField(blank=True, verbose_name=_('Additional information'))

    locked = models.DateTimeField(blank=True, null=True, verbose_name=_('Membership locked'))
    dissociation_requested = models.DateTimeField(blank=True, null=True, verbose_name=_('Dissociation requested'))
    dissociation_pending_until = models.DateTimeField(blank=True, null=True,
                                                      verbose_name=_('Dissociation pending until'))
    dissociation_reminder_sent = models.DateTimeField(blank=True, null=True,
                                                      verbose_name=_('Reminder of the dissociation sent'))
    dissociated = models.DateTimeField(blank=True, null=True, verbose_name=_('Member dissociated'))

    objects = MembershipManager()

    def dissociation_pending(self):
        """The date a requested dissociation waits for, or None if it can be handled now."""
        if self.status != STATUS_DIS_REQUESTED or self.dissociation_pending_until is None:
            return None
        if self.dissociation_pending_until > datetime.now():
            return self.dissociation_pending_until
        return None

    @staticmethod
    def dissociation_reminder_date(requested, pending_until):
        """The day a member is reminded of a dissociation that was requested
        at `requested` and waits until `pending_until`. None when it is not
        reminded of: the wait is short, or reminding is switched off."""
        if settings.DISSOCIATION_REMINDER_DAYS <= 0 or requested is None or pending_until is None:
            return None
        if pending_until - requested <= timedelta(days=settings.DISSOCIATION_REMINDER_MIN_WAIT_DAYS):
            return None
        return pending_until - timedelta(days=settings.DISSOCIATION_REMINDER_DAYS)

    def dissociation_reminder_planned(self):
        """The day this member is reminded of the waiting dissociation, or
        None: nothing waits, it is not reminded of, or it is already done."""
        if self.dissociation_reminder_sent:
            return None
        return self.dissociation_reminder_date(self.dissociation_requested, self.dissociation_pending())

    def dissociation_reminder_due(self):
        """True when the reminder of the waiting dissociation should go out now."""
        planned = self.dissociation_reminder_planned()
        return planned is not None and planned <= datetime.now()

    def send_dissociation_reminder(self):
        """Emails the member that the membership is about to end as requested,
        and how to take the request back. Each request is reminded of once.

        Raises BillingEmailNotFound when there is no address to write to."""
        contact = self.primary_contact()
        to = contact.email_to() if contact is not None else None
        if not to:
            to = self.billing_email()
        # The last day of the paid period, as bills show it: the day before
        # the moment the dissociation waits for
        last_day = (self.dissociation_pending_until - timedelta(days=1)).date()
        body = render_to_string('membership/dissociation_reminder_mail.txt', {
            'membership': self, 'member_name': self.name(),
            'requested': self.dissociation_requested, 'last_day': last_day,
            'billing_email': emailutils.parseaddr(settings.BILLING_FROM_EMAIL)[1]})
        subject = settings.DISSOCIATION_REMINDER_SUBJECT.format(
            date='%d.%d.%d' % (last_day.day, last_day.month, last_day.year))
        # Marked first: if the message is not sent, the mark is taken back
        with transaction.atomic():
            Membership.objects.filter(pk=self.pk).update(dissociation_reminder_sent=datetime.now())
            billing_message(subject, body, [to]).send()
        self.refresh_from_db()

    def current_billingcycle(self):
        """The billing cycle today belongs to, or None.

        Not the latest one: the next cycle is created before the current one ends.
        """
        now = datetime.now()
        return self.billingcycle_set.filter(start__lte=now, end__gte=now).order_by('-start').first()

    def has_unpaid_bills(self):
        """True if a cycle that has already started is neither paid nor cancelled."""
        started = self.billingcycle_set.filter(start__lte=datetime.now(), is_paid=False)
        return any(not cycle.is_cancelled() for cycle in started)

    def paid_period_end(self):
        """End of the current cycle if dissociation can wait for it, otherwise None."""
        cycle = self.current_billingcycle()
        if cycle is None or self.has_unpaid_bills():
            return None
        return cycle.end

    def primary_contact(self):
        if self.organization:
            return self.organization
        else:
            return self.person

    def name(self):
        if self.primary_contact():
            return self.primary_contact().name()
        else:
            return str(self)

    def email(self):
        return self.primary_contact().email

    def email_to(self):
        return self.primary_contact().email_to()

    def get_billing_contact(self):
        '''Resolves the actual billing contact. Useful for billing details.'''
        if self.billing_contact:
            return self.billing_contact
        elif self.person:
            return self.person
        else:
            return self.organization

    def bill_days_to_due(self):
        """Days from sending a bill to its due date: the member's own payment
        term when one is set in the invoicing details, otherwise the general one."""
        details = InvoicingDetails.objects.filter(membership=self).first()
        if details is not None and details.payment_term_days:
            return details.payment_term_days
        return settings.BILL_DAYS_TO_DUE

    def is_leaving(self):
        """Dissociation is requested (also when it waits for the end of the
        paid period) or done, or the member is deleted: no future bills."""
        return self.status in (STATUS_DIS_REQUESTED, STATUS_DISASSOCIATED, STATUS_DELETED)

    def can_order_einvoice(self):
        """True for a person member when the e-invoice can be ordered in
        online banks. Organizations give their e-invoice address to us.
        A member who is leaving is not told to order anything."""
        return bool(settings.EINVOICE_ORDERING_OPEN and self.person_id and not self.organization_id
                    and not self.is_leaving())

    def einvoice_info(self):
        """What a bill or a reminder tells this member about getting bills
        as e-invoices, or None: nothing for a member who already gets them,
        for a member who is leaving, or when we do not send them."""
        if self.is_leaving():
            return None
        details = InvoicingDetails.objects.filter(membership=self).first()
        if (details is not None and details.channel == INVOICING_CHANNEL_EINVOICE
                and not details.einvoice_paused_on):
            return None
        billing_email = emailutils.parseaddr(settings.BILLING_FROM_EMAIL)[1]
        if self.organization_id:
            if not (settings.MAVENTA_ENABLED and settings.EINVOICE_ORGANIZATION_OFFER):
                return None
            return {'title': 'Verkkolasku',
                    'text': 'Jäsenmaksulaskun saa myös verkkolaskuna. Ilmoita verkkolaskuosoitteenne ja '
                            'välittäjän tunnus sähköpostilla osoitteeseen %s. Muutos koskee seuraavia '
                            'laskuja.' % billing_email}
        if self.can_order_einvoice():
            return {'title': 'E-lasku',
                    'text': 'Jäsenmaksun saa myös e-laskuna verkkopankkiin. Tilaa e-lasku omassa '
                            'verkkopankissasi: valitse laskuttajaksi Kapsi Internet-käyttäjät ry ja anna '
                            'jäsennumerosi %d. Tilaajan nimen on oltava sama kuin jäsenen. Tilaus koskee '
                            'seuraavia laskuja.' % self.id,
                    'note': 'Jos tilasit e-laskun jo aiemmin ja sait tämän viestin silti sähköpostilla, '
                            'tilaajan nimi ei täsmännyt jäsentietoihimme. Ota silloin yhteyttä vastaamalla '
                            'tähän viestiin.'}
        return None

    def billing_address_contact(self):
        """The contact whose postal address bills and paper reminders use.

        A billing contact has an address of its own only when invoices go to
        a different address. Otherwise the member's address is kept in one
        place, the member's own contact.
        """
        billing_contact = self.get_billing_contact()
        if billing_contact is not None and billing_contact.street_address:
            return billing_contact
        return self.primary_contact() or billing_contact

    def paper_address_warning(self):
        """For the staff: tells when the address is too long for the window
        of the envelope of a paper bill or reminder. Such an address can
        still be saved. None when all is well."""
        from membership.billing import pdf
        if self.status == STATUS_DELETED:
            return None
        overflow = pdf.recipient_address_overflow(self)
        if overflow is None:
            return None
        lines, room = overflow
        return {
            'summary': _('Address too long for a paper bill: %(lines)d lines, room for %(room)d')
            % {'lines': len(lines), 'room': room},
            'text': _('On a paper bill the address takes %(lines)d lines, and %(room)d fit in the window of '
                      'the envelope. Shorten the address before a bill or a reminder is sent to it as a letter. '
                      'If the address has both a street address and a PO box, leave the PO box out.')
            % {'lines': len(lines), 'room': room},
            'lines': lines,
            'room': room,
        }

    def billing_email(self):
        '''Finds the best email address for billing'''
        contact_priority_list = [self.billing_contact, self.person,
            self.organization]
        for contact in contact_priority_list:
            if contact:
                if contact.email:
                    return str(contact.email_to())
        raise BillingEmailNotFound("Neither billing or administrative contact "
            "has an email address")

    # https://docs.djangoproject.com/en/dev/ref/models/instances/#django.db.models.Model.clean
    def clean(self):
        if self.type not in list(MEMBER_TYPES_DICT.keys()):
            raise ValidationError("Illegal member type '%s'" % self.type)
        if self.status not in list(MEMBER_STATUS_DICT.keys()):
            raise ValidationError("Illegal member status '%s'" % self.status)
        if self.status != STATUS_DELETED:
            # A supporting member is a person or an organization
            if self.type == 'O' and self.person:
                raise ValidationError("Organization may not have a person contact.")
            if self.type not in ('O', 'S') and self.organization:
                raise ValidationError("Non-organization may not have an organization contact.")

            if self.person and self.organization:
                raise ValidationError("Person-contact and organization-contact are mutually exclusive.")
            if not self.person and not self.organization:
                raise ValidationError("Either Person-contact or organization-contact must be defined.")
            if not self.municipality:
                raise ValidationError("Municipality can't be null.")
        else:
            if self.person or self.organization or self.billing_contact or self.tech_contact:
                raise ValidationError("A membership may not have any contacts if it is deleted.")

    def save(self, *args, **kwargs):
        try:
            self.full_clean()
        except ValidationError as ve:
            raise ve

        super(Membership, self).save(*args, **kwargs)

    def _change_status(self, new_status, dissociation_pending_until=None):
        # Allowed transitions From State: [TO STATES]
        _allowed_transitions = {
            STATUS_NEW: [
                STATUS_PREAPPROVED,
                STATUS_DELETED
            ],
            STATUS_PREAPPROVED: [
                STATUS_APPROVED,
                STATUS_DELETED
            ],
            STATUS_APPROVED: [
                STATUS_DIS_REQUESTED,
                STATUS_DISASSOCIATED
            ],
            STATUS_DISASSOCIATED: [
                STATUS_DELETED
            ],
            STATUS_DIS_REQUESTED: [
                STATUS_DISASSOCIATED,
                STATUS_APPROVED
            ],
        }
        with transaction.atomic():
            me = Membership.objects.select_for_update().filter(pk=self.pk)[0]
            current_status = me.status
            if new_status == current_status:
                raise MembershipAlreadyStatus("Membership is already {status}".format(status=new_status))
            elif new_status not in _allowed_transitions[current_status]:
                raise MembershipOperationError("Membership status can't change from {current} to {new}".format(
                    current=current_status, new=new_status))
            me.status = new_status
            if new_status == STATUS_APPROVED:
                # Preserve original approve time (cancel dissociation)
                if not me.approved:
                    me.approved = datetime.now()
                me.dissociation_requested = None
                me.dissociation_pending_until = None
                me.dissociation_reminder_sent = None
            elif new_status == STATUS_DIS_REQUESTED:
                me.dissociation_requested = datetime.now()
                me.dissociation_pending_until = dissociation_pending_until
                me.dissociation_reminder_sent = None
            elif new_status == STATUS_DISASSOCIATED:
                me.dissociated = datetime.now()
                me.cancel_outstanding_bills()
            elif new_status == STATUS_DELETED:
                me.person = None
                me.billing_contact = None
                me.tech_contact = None
                me.organization = None
                me.municipality = ''
                me.birth_year = None
                me.organization_registration_number = ''

            me.save()
            self.refresh_from_db()

    def preapprove(self, user):
        assert user is not None
        self._change_status(new_status=STATUS_PREAPPROVED)
        log_change(self, user, change_message="Preapproved")

        ret_items = send_preapprove_email.send_robust(self.__class__, instance=self, user=user)
        for item in ret_items:
            sender, error = item
            if error is not None:
                raise error
        logger.info("Membership {membership} preapproved.".format(membership=self))

    def approve(self, user):
        assert user is not None
        self._change_status(new_status=STATUS_APPROVED)
        log_change(self, user, change_message="Approved")

    def request_dissociation(self, user, at_paid_period_end=False):
        """Move the member to dissociation requested.

        With at_paid_period_end the request waits until the current billing
        cycle ends. That is refused when the member has unpaid bills.
        """
        assert user is not None
        if not at_paid_period_end:
            self._change_status(new_status=STATUS_DIS_REQUESTED)
            log_change(self, user, change_message="Dissociation requested")
            return
        if self.current_billingcycle() is None:
            raise MembershipOperationError("Can't wait for the end of the paid period: no current billing cycle")
        pending_until = self.paid_period_end()
        if pending_until is None:
            raise MembershipOperationError("Can't wait for the end of the paid period: member has unpaid bills")
        self._change_status(new_status=STATUS_DIS_REQUESTED, dissociation_pending_until=pending_until)
        log_change(self, user, change_message="Dissociation requested at the end of the paid period (%s)" %
                   pending_until.strftime("%Y-%m-%d"))

    def cancel_dissociation_request(self, user):
        assert user is not None
        if not self.approved:
            raise MembershipOperationError("Can't cancel dissociation request unless approved as member")
        self._change_status(new_status=STATUS_APPROVED)
        log_change(self, user, change_message="Dissociation request state reverted")

    def dissociate(self, user):
        assert user is not None
        if self.dissociation_pending():
            raise MembershipOperationError("Can't dissociate before {date}: dissociation was requested at the end "
                                           "of the paid period".format(
                                               date=self.dissociation_pending_until.strftime("%Y-%m-%d")))
        self._change_status(new_status=STATUS_DISASSOCIATED)
        log_change(self, user, change_message="Dissociated")

    def cancel_outstanding_bills(self):
        try:
            latest_billingcycle = self.billingcycle_set.latest('start')
            if not latest_billingcycle.is_paid:
                bill = latest_billingcycle.first_bill()
                if not bill.is_reminder():
                    CancelledBill.objects.get_or_create(bill=bill)
                    logger.info("Created CancelledBill for Member #{member.pk} bill {bill.pk}".format(
                        bill=bill, member=bill.billingcycle.membership))
        except ObjectDoesNotExist:
            return  # No billing cycle, no need to cancel bills

    @transaction.atomic
    def delete_membership(self, user):
        assert user is not None

        me = Membership.objects.select_for_update().filter(pk=self.pk)[0]
        if me.status == STATUS_DELETED:
            raise MembershipAlreadyStatus("Membership already deleted")
        elif me.status == STATUS_NEW:
            # must be imported here due to cyclic imports
            from services.models import Service
            logger.info("Deleting services of the membership application %s." % repr(self))
            for service in Service.objects.filter(owner=self):
                service.delete()
            logger.info("Deleting aliases of the membership application %s." % repr(self))
            for alias in self.alias_set.all():
                alias.delete()
        else:
            logger.info("Not deleting services of membership %s." % repr(self))
            logger.info("Expiring aliases of membership %s." % repr(self))
            for alias in self.alias_set.all():
                alias.expire()

        contacts = [self.person, self.billing_contact, self.tech_contact,
                    self.organization]

        self._change_status(new_status=STATUS_DELETED)

        InvoicingDetails.objects.filter(membership=self).delete()

        for contact in contacts:
            if contact is not None:
                contact.delete_if_no_references(user)
        log_change(self, user, change_message="Deleted")

    def duplicates(self):
        """
        Finds duplicates of memberships, looks for similar names, emails, phone
        numbers and contact details.  Returns a QuerySet object that doesn't
        include the membership of which duplicates are search for itself.
        """
        matches = Membership.objects.none()

        if self.person and not self.organization:
            # Matches by first or last name
            matches |= Membership.objects.filter(
                person__first_name__icontains=self.person.first_name.strip(),
                person__last_name__icontains=self.person.last_name.strip())

            # Matches by email address
            matches |= Membership.objects.filter(
                person__email__contains=self.person.email.strip())

            # Matches by phone or SMS number
            phone_number = self.person.phone.strip()
            sms_number = self.person.sms.strip()
            if phone_number:
                matches |= Membership.objects.filter(person__phone__icontains=phone_number)
            if sms_number:
                matches |= Membership.objects.filter(person__sms__icontains=sms_number)
        elif self.organization and not self.person:
            organization_name = self.organization.organization_name.strip()
            matches = Membership.objects.filter(
                organization__organization_name__icontains=organization_name)

        return matches.exclude(id=self.id)

    @classmethod
    def search(cls, query):
        person_contacts = Contact.objects
        org_contacts = Contact.objects

        # Split into words and remove duplicates
        words = set(query.split(" "))
        # Each word narrows the search further
        for word in words:
            # Exact match for membership id (for Django admin)
            if word.startswith('#'):
                try:
                    mid = int(word[1:])
                    person_contacts = person_contacts.filter(person_set__id=mid)
                    org_contacts = org_contacts.filter(organization_set__id=mid)
                    continue
                except ValueError:
                    pass  # Continue processing normal search

            # Exact word match when word is "word"
            if word.startswith('"') and word.endswith('"'):
                word = word[1:-1]
                # Search query for people
                f_q = Q(first_name__iexact=word)
                l_q = Q(last_name__iexact=word)
                g_q = Q(given_names__iexact=word)
                person_contacts = person_contacts.filter(f_q | l_q | g_q)

                # Search for organizations
                o_q = Q(organization_name__iexact=word)
                org_contacts = org_contacts.filter(o_q)
            else:
                # Common search parameters
                email_q = Q(email__icontains=word)
                phone_q = Q(phone__icontains=word)
                sms_q = Q(sms__icontains=word)
                common_q = email_q | phone_q | sms_q

                # Search query for people
                f_q = Q(first_name__icontains=word)
                l_q = Q(last_name__icontains=word)
                g_q = Q(given_names__icontains=word)
                person_contacts = person_contacts.filter(f_q | l_q | g_q | common_q)

                # Search for organizations
                o_q = Q(organization_name__icontains=word)
                org_contacts = org_contacts.filter(o_q | common_q)

        # Finally combine matches; all membership for which there are matching
        # contacts or aliases
        person_q = Q(person__in=person_contacts)
        org_q = Q(organization__in=org_contacts)
        alias_q = Q(alias__name__in=words)
        qs = Membership.objects.filter(person_q | org_q | alias_q).distinct()

        qs = qs.order_by("organization__organization_name",
                         "person__last_name",
                         "person__first_name")

        return qs

    @classmethod
    def paper_reminder_sent_unpaid_after(cls, days=14):
        unpaid_filter = Q(billingcycle__is_paid=False)
        type_filter = Q(type=BILL_PAPER)
        date_filter = Q(due_date__lt=datetime.now() - timedelta(days=days))
        not_deleted_filter = Q(billingcycle__membership__status__exact=STATUS_APPROVED)
        bill_qs = Bill.objects.filter(unpaid_filter, type_filter, date_filter,
                                      not_deleted_filter)

        membership_ids = set()
        for bill in bill_qs:
            membership_ids.add(bill.billingcycle.membership.id)

        return Membership.objects.filter(id__in=membership_ids)

    def __repr__(self):
        return "<Membership(%s): %s (%i)>" % (self.type, str(self), self.id)

    def __str__(self):
        if self.organization:
            return str(self.organization)
        else:
            if self.person:
                return str(self.person)
            else:
                return "#%d" % self.id


class Fee(models.Model):
    type = models.CharField(max_length=1, choices=MEMBER_TYPES, verbose_name=_('Fee type'))
    start = models.DateTimeField(_('Valid from date'))
    sum = models.DecimalField(_('Sum'), max_digits=6, decimal_places=2)
    vat_percentage = models.IntegerField(_('VAT percentage'))

    def __str__(self):
        return "Fee for %s, %s euros, %s%% VAT, %s--" % \
               (self.get_type_display(), str(self.sum), str(self.vat_percentage), str(self.start))


class BillingCycleManager(models.Manager):

    def get_query_set(self):
        return BillingCycleQuerySet(self.model)


class BillingCycleQuerySet(QuerySet):
    def sort(self, sortkey):
        sortkey = sortkey.strip()
        reverse = False
        if sortkey == "name":
            return self.order_by("membership__person__first_name",
                                 "membership__organization__organization_name")
        elif sortkey == "-name":
                return self.order_by("membership__person__first_name",
                        "memership__organization__organization_name").reverse()
        elif sortkey == "last_name":
            return self.order_by("membership__person__last_name",
                                 "membership__organization__organization_name")
        elif sortkey == "-last_name":
            return self.order_by("membership__person__last_name",
                                 "membership__organization__organization_name"
                                 ).reverse()
        elif sortkey == "reminder_count":
            return self.annotate(reminder_sum=Sum('bill__reminder_count')
                                ).order_by('reminder_sum')
        elif sortkey == "-reminder_count":
            return self.annotate(reminder_sum=Sum('bill__reminder_count')
                                ).order_by('reminder_sum').reverse()
        return self.order_by(sortkey)


class BillingCycle(models.Model):
    class Meta:
        permissions = (
            ("read_bills", "Can read billing details"),
            ("manage_bills", "Can manage billing"),
        )

    membership = models.ForeignKey('Membership', verbose_name=_('Membership'), on_delete=models.PROTECT)
    start =  models.DateTimeField(default=django.utils.timezone.now, verbose_name=_('Start'))
    end =  models.DateTimeField(verbose_name=_('End'))
    sum = models.DecimalField(_('Sum'), max_digits=6, decimal_places=2) # This limits sum to 9999,99
    is_paid = models.BooleanField(default=False, verbose_name=_('Is paid'))
    # NOT an integer since it can begin with 0 XXX: format
    reference_number = models.CharField(max_length=64, verbose_name=_('Reference number'))
    logs = property(_get_logs)

    objects = BillingCycleManager()

    def first_bill_sent_on(self):
        try:
            first_sent_date = self.bill_set.order_by('created')[0].created
            return first_sent_date
        except IndexError:
            # No bills sent yet
            return None

    def last_bill(self):
        try:
            return self.bill_set.latest("due_date")
        except ObjectDoesNotExist:
            return None

    def first_bill(self):
        try:
            return self.bill_set.order_by('due_date')[0]
        except IndexError:
            return None

    def is_first_bill_late(self):
        if self.is_paid:
            return False
        try:
            first_due_date = self.bill_set.order_by('due_date')[0].due_date
        except IndexError:
            # No bills sent yet
            return False
        if datetime.now() > first_due_date:
            return True
        return False

    def is_last_bill_late(self):
        if self.is_paid or self.last_bill() is None:
            return False
        if datetime.now() > self.last_bill().due_date:
            return True
        return False

    def amount_paid(self):
        data = self.payment_set.aggregate(Sum('amount'))['amount__sum']
        if data is None:
            data = Decimal('0')
        return data

    def update_is_paid(self, user=None):
        was_paid = self.is_paid
        total_paid = self.amount_paid()
        if not was_paid and total_paid >= self.sum:
            self.is_paid = True
            self.save()
            logger.info("BillingCycle %s marked as paid, total paid: %.2f." % (
                repr(self), total_paid))
        elif was_paid and total_paid < self.sum:
            self.is_paid = False
            self.save()
            logger.info("BillingCycle %s marked as unpaid, total paid: %.2f." % (
                repr(self), total_paid))

        if user:
            log_change(self, user, change_message="Marked as paid")

    def get_fee(self):
        for_this_type = Q(type=self.membership.type)
        not_before_start = Q(start__lte=self.start)
        fees = Fee.objects.filter(for_this_type, not_before_start)
        valid_fee = fees.latest('start').sum
        return valid_fee

    def get_vat_percentage(self):
        for_this_type = Q(type=self.membership.type)
        not_before_start = Q(start__lte=self.start)
        fees = Fee.objects.filter(for_this_type, not_before_start)
        vat_percentage = fees.latest('start').vat_percentage
        return vat_percentage

    def is_cancelled(self):
        first_bill = self.first_bill()
        if first_bill:
            return first_bill.is_cancelled()
        return False

    def get_rf_reference_number(self):
        """
        Get reference number in international RFXX format.
        For example 218012 is formatted as RF28218012 where 28 is checksum
        :return: RF formatted reference number
        """
        # Magic 2715 is "RF" in number encoded format and
        # zeros are placeholders for modulus calculation.
        reference_number = ''.join(self.reference_number.split())
        modulo = int(reference_number + '271500') % 97
        return "RF%02d%s" % (98 - modulo, reference_number)

    @classmethod
    def get_reminder_billingcycles(cls, memberid=None):
        """
        Get queryset for BillingCycles with missing payments and witch have 2 or more bills already sent.
        :param memberid:
        :return:
        """
        if not settings.ENABLE_REMINDERS:
            return cls.objects.none()

        qs = cls.objects

        # Single membership case
        if memberid:
            logger.info('memberid: %s' % memberid)
            qs = qs.filter(membership__id=memberid)
            qs = qs.exclude(bill__type=BILL_PAPER)
            return qs

        # For all memberships in Approved state
        qs = qs.annotate(bills=Count('bill'))
        qs = qs.filter(bills__gt=2,
                       is_paid__exact=False,
                       membership__status=STATUS_APPROVED,
                       membership__id__gt=-1)
        qs = qs.exclude(bill__type=BILL_PAPER)
        qs = qs.order_by('start')

        return qs

    @classmethod
    def get_pdf_reminders(cls, memberid=None):
        buffer = BytesIO()
        cycles = cls.create_paper_reminder_list(memberid)
        if len(cycles) == 0:
            return None
        create_reminder_pdf(cycles, buffer, payments=Payment)
        pdf_content = buffer.getvalue()
        buffer.close()
        return pdf_content

    @classmethod
    def create_paper_reminder_list(cls, memberid=None):
        """
        Create list of BillingCycles with missing payments and which already don't have paper bill.
        :param memberid: optional member id
        :return: list of billingcycles
        """
        datalist = []
        for cycle in cls.get_reminder_billingcycles(memberid).all():
            # check if paper reminder already sent
            cont = False
            for bill in cycle.bill_set.all():
                if bill.type == BILL_PAPER:
                    cont = True
                    break
            if cont:
                continue

            datalist.append(cycle)
        return datalist

    def end_date(self):
        """Logical end date

        This is one day before actual end since actual end is a timestamp.
        The end date is the previous day.
        E.g. 2015-01-01 -- 2015-12-31
        """
        day = timedelta(days=1)
        return self.end.date()-day

    def __str__(self):
        return str(self.start.date()) + "--" + str(self.end_date())

    def save(self, *args, **kwargs):
        if not self.end:
            self.end = self.start + timedelta(days=365)
            if (self.end.day != self.start.day):
                # Leap day
                self.end += timedelta(days=1)
        if not self.reference_number:
            self.reference_number = generate_membership_bill_reference_number(self.membership.id, self.start.year)
        if not self.sum:
            self.sum = self.get_fee()
        super(BillingCycle, self).save(*args, **kwargs)


cache_storage = FileSystemStorage(location=settings.CACHE_DIRECTORY)


class CancelledBill(models.Model):
    """List of bills that have been cancelled"""
    bill = models.OneToOneField('Bill', verbose_name=_('Original bill'), on_delete=models.PROTECT)
    created = models.DateTimeField(auto_now_add=True, verbose_name=_('Created'))
    exported = models.BooleanField(default=False)

    logs = property(_get_logs)

    def save(self, *args, **kwargs):
        if self.bill.is_reminder():
            raise ValueError("Can not cancel reminder bills")
        super(CancelledBill, self).save(*args, **kwargs)


class Bill(models.Model):
    billingcycle = models.ForeignKey(BillingCycle, verbose_name=_('Cycle'), on_delete=models.PROTECT)
    reminder_count = models.IntegerField(default=0, verbose_name=_('Reminder count'))
    due_date = models.DateTimeField(verbose_name=_('Due date'))

    created = models.DateTimeField(auto_now_add=True, verbose_name=_('Created'))
    last_changed = models.DateTimeField(auto_now=True, verbose_name=_('Last changed'))
    pdf_file = models.FileField(upload_to="bill_pdfs", storage=cache_storage, null=True)
    type = models.CharField(max_length=1, choices=BILL_TYPES, blank=False, null=False, verbose_name=_('Bill type'),
                            default=BILL_EMAIL)
    logs = property(_get_logs)

    def is_due(self):
        return self.due_date < datetime.now()

    def __str__(self):
        return '{sent_on} {date}'.format(sent_on=_('Sent on'), date=str(self.created))

    def save(self, *args, **kwargs):
        if not self.due_date:
            self.due_date = datetime.now() + timedelta(days=self.billingcycle.membership.bill_days_to_due())
            # Second is from reminder_count so that tests can assume due_date
            # is monotonically increasing
            self.due_date = self.due_date.replace(hour=23, minute=59, second=self.reminder_count % 60)
        super(Bill, self).save(*args, **kwargs)

    def is_reminder(self):
        return self.reminder_count > 0

    def is_cancelled(self):
        try:
            if self.cancelledbill is not None:
                return True
        except CancelledBill.DoesNotExist:
            pass
        return False

    # FIXME: different template based on class? should this code be here?
    def email_context(self):
        """The template (without its ending) and the values for the bill
        as an email, shared by the text and the HTML version."""
        membership = self.billingcycle.membership
        vat = Decimal(self.billingcycle.get_vat_percentage()) / Decimal(100)
        if not self.is_reminder():
            non_vat_amount = (self.billingcycle.sum / (Decimal(1) + vat))
            template, context = 'membership/bill', {
                'membership_type' : MEMBER_TYPES_DICT[membership.type],
                'membership_type_raw' : membership.type,
                'is_organization': membership.organization is not None,
                'bill_id': self.id,
                'member_id': membership.id,
                'member_name': membership.name(),
                'billing_contact': membership.billing_contact,
                'billing_name': str(membership.get_billing_contact()),
                'street_address': (address_lines(membership.billing_address_contact().street_address) or [''])[0],
                'street_address_more': address_lines(membership.billing_address_contact().street_address)[1:],
                'postal_code': membership.billing_address_contact().postal_code,
                'postal_line': ('%s %s' % (membership.billing_address_contact().postal_code,
                                           membership.billing_address_contact().post_office.upper())).strip(),
                'post_office': membership.billing_address_contact().post_office,
                'country': membership.billing_address_contact().country,
                'billingcycle': self.billingcycle,
                'iban_account_number': settings.IBAN_ACCOUNT_NUMBER,
                'bic_code': settings.BIC_CODE,
                'due_date': self.due_date,
                'today': datetime.now(),
                'reference_number': group_right(self.billingcycle.reference_number),
                'sum': self.billingcycle.sum,
                'vat_amount': vat * non_vat_amount,
                'non_vat_amount': non_vat_amount,
                'vat_percentage': self.billingcycle.get_vat_percentage(),
                'barcode': barcode_4(iban = settings.IBAN_ACCOUNT_NUMBER,
                                     refnum = self.billingcycle.reference_number,
                                     duedate = self.due_date,
                                     euros = self.billingcycle.sum)
                }
        else:
            amount_paid = self.billingcycle.amount_paid()
            sum = self.billingcycle.sum - amount_paid
            non_vat_amount = sum / (Decimal(1) + vat)
            template, context = 'membership/reminder', {
                'membership_type' : MEMBER_TYPES_DICT[membership.type],
                'membership_type_raw' : membership.type,
                'is_organization': membership.organization is not None,
                'bill_id': self.id,
                'member_id': membership.id,
                'member_name': membership.name(),
                'billing_contact': membership.billing_contact,
                'billing_name': str(membership.get_billing_contact()),
                'street_address': (address_lines(membership.billing_address_contact().street_address) or [''])[0],
                'street_address_more': address_lines(membership.billing_address_contact().street_address)[1:],
                'postal_code': membership.billing_address_contact().postal_code,
                'postal_line': ('%s %s' % (membership.billing_address_contact().postal_code,
                                           membership.billing_address_contact().post_office.upper())).strip(),
                'post_office': membership.billing_address_contact().post_office,
                'municipality': membership.municipality,
                'billing_email': membership.get_billing_contact().email,
                'email': membership.primary_contact().email,
                'billingcycle': self.billingcycle,
                'iban_account_number': settings.IBAN_ACCOUNT_NUMBER,
                'bic_code': settings.BIC_CODE,
                'today': datetime.now(),
                'latest_recorded_payment': Payment.latest_payment_date(),
                'reference_number': group_right(self.billingcycle.reference_number),
                'original_sum': self.billingcycle.sum,
                'amount_paid': amount_paid,
                'sum': sum,
                'vat_amount': vat * non_vat_amount,
                'non_vat_amount':   non_vat_amount,
                'vat_percentage': self.billingcycle.get_vat_percentage(),
                'barcode': barcode_4(iban = settings.IBAN_ACCOUNT_NUMBER,
                                     refnum = self.billingcycle.reference_number,
                                     duedate = None,
                                     euros = sum)
                }

        # The amounts in one column, their last digits under each other
        width = 70 if not self.is_reminder() else 68

        def row(label, value):
            value = '%s euroa' % formats.number_format(value, 2)
            return label.ljust(width - len(value) - 1) + ' ' + value

        short = lambda day: formats.date_format(day, 'SHORT_DATE_FORMAT')
        period = '%s - %s' % (short(self.billingcycle.start), short(self.billingcycle.end_date()))
        context['period'] = period
        # The rows add up to the total: on a reminder the whole fee, less
        # what has been paid
        # Rounded to cents here, the tax as what is left, so that the text
        # and the HTML part show the same amounts and they add up
        gross = self.billingcycle.sum if self.is_reminder() else context['sum']
        fee = (gross / (Decimal(1) + vat)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        fee_vat = gross - fee
        context['fee_amount'] = fee
        context['fee_vat_amount'] = fee_vat
        context['paid_amount'] = -(context.get('amount_paid') or 0)
        context['rows'] = {
            'fee': row('Jäsenmaksu %s %s' % (str(context['membership_type']).ljust(15), period), fee),
            'vat': row('Arvonlisävero %s %%' % formats.number_format(context['vat_percentage'], 0), fee_vat),
            'paid': row('Aiemmat suoritukset', context['paid_amount']),
            'total': row('Maksettava yhteensä' if self.is_reminder() else 'Loppusumma yhteensä', context['sum']),
        }
        info = membership.einvoice_info()
        if info:
            info = dict(info, wrapped=textwrap.fill(info['text'], width),
                        wrapped_note=textwrap.fill(info['note'], width) if info.get('note') else '')
        context['einvoice_info'] = info
        context['is_reminder'] = self.is_reminder()
        context['preface'] = (getattr(self, 'email_preface', None) or '').strip()
        context['organization_reg_id'] = settings.ORGANIZATION_REG_ID
        context['business_id'] = settings.BUSINESS_ID
        context['billing_from'] = emailutils.parseaddr(settings.BILLING_FROM_EMAIL)[1]
        return template, context

    def render_as_text(self):
        """
        Renders the object as text suitable for sending as e-mail.
        """
        template, context = self.email_context()
        return render_to_string(template + '.txt', context)

    def render_as_html(self):
        """The same bill as HTML, for the email programs that show it."""
        template, context = self.email_context()
        return render_to_string('membership/bill_email.html', context)

    def generate_pdf(self):
        """
        Generate pdf and return pdf content
        """
        return get_bill_pdf(self, payments=Payment)

    # FIXME: Should save sending date
    def send_as_email(self):
        membership = self.billingcycle.membership
        if self.billingcycle.sum > 0:
            ret_items = send_as_email.send_robust(self.__class__, instance=self)
            for item in ret_items:
                sender, error = item
                if error != None:
                    logger.error("%s" % traceback.format_exc())
                    logger.exception("Error while sending email")
                    raise error
        else:
            self.billingcycle.is_paid = True
            logger.info('Bill not sent: membership fee zero for %s: %s' % (
                membership.email, repr(Bill)))
        self.billingcycle.save()

    def uses_einvoice(self):
        """True when this bill goes out as an e-invoice instead of an email.

        Reminders go by email also to e-invoice receivers, except to members
        who accept nothing but e-invoices.
        """
        if not settings.MAVENTA_ENABLED:
            return False
        details = InvoicingDetails.objects.filter(membership=self.billingcycle.membership).first()
        if details is None or details.channel != INVOICING_CHANNEL_EINVOICE:
            return False
        if details.einvoice_paused_on:
            return False
        return details.einvoice_only or not self.is_reminder()

    def send(self):
        """Sends the bill the way the member is invoiced."""
        if self.billingcycle.sum > 0 and self.uses_einvoice():
            from membership.billing import maventa  # here to prevent import loop
            delivery = maventa.send_bill(self)
            # A copy only of an e-invoice the operator has: when sending
            # is tried again and succeeds, the copy goes then
            if delivery.sent:
                self.send_email_copy()
        else:
            self.send_as_email()

    def send_email_copy(self):
        """Emails a bill that went out as an e-invoice, marked as a copy,
        to a member who has asked for that. A copy that can not be sent
        does not stop the e-invoice."""
        membership = self.billingcycle.membership
        details = InvoicingDetails.objects.filter(membership=membership).first()
        if details is None or not details.email_copy or details.einvoice_only:
            return False
        self.email_preface = render_to_string('membership/einvoice_copy_note.txt', {
            'is_organization': membership.organization is not None})
        self.is_email_copy = True
        try:
            self.send_as_email()
        except Exception as error:
            logger.error('Copy of bill %s not emailed: %s' % (self.id, error))
            return False
        finally:
            self.email_preface = ''
            self.is_email_copy = False
        return True

    def bill_subject(self):
        if not self.is_reminder():
            subject = settings.BILL_SUBJECT
        else:
            subject = settings.REMINDER_SUBJECT
        subject = subject.format(id=self.id)
        if getattr(self, 'is_email_copy', False):
            subject = 'Kopio: %s' % subject
        return subject

    def reference_number(self):
        return self.billingcycle.reference_number


class Payment(models.Model):
    class Meta:
        permissions = (
            ("can_import_payments", "Can import payment data"),
        )

    """
    Payment object for billing
    """
    # While Payment refers to BillingCycle, the architecture scales to support
    # recording payments that are not related to any billingcycle for future
    # extension
    billingcycle = models.ForeignKey('BillingCycle', verbose_name=_('Cycle'), null=True, on_delete=models.PROTECT)
    ignore = models.BooleanField(default=False, verbose_name=_('Ignored payment'))
    comment = models.CharField(max_length=64, verbose_name=_('Comment'), blank=True)

    reference_number = models.CharField(max_length=64, verbose_name=_('Reference number'), blank=True)
    message = models.CharField(max_length=256, verbose_name=_('Message'), blank=True)
    transaction_id = models.CharField(max_length=30, verbose_name=_('Transaction id'), unique=True)
    payment_day = models.DateTimeField(verbose_name=_('Payment day'))
    # This limits sum to 9999999.99
    amount = models.DecimalField(max_digits=9, decimal_places=2, verbose_name=_('Amount'))
    type = models.CharField(max_length=64, verbose_name=_('Type'))
    payer_name = models.CharField(max_length=64, verbose_name=_('Payer name'))
    duplicate = models.BooleanField(verbose_name=_('Duplicate payment'), blank=False, null=False, default=False)
    logs = property(_get_logs)

    def __str__(self):
        return "%.2f euros (reference '%s', date '%s')" % (self.amount, self.reference_number, self.payment_day)

    def attach_to_cycle(self, cycle, user=None):
        if self.billingcycle:
            raise PaymentAttachedError("Payment %s already attached to BillingCycle %s." % (repr(self), repr(cycle)))

        self.billingcycle = cycle
        self.ignore = False
        self.save()
        logger.info("Payment %s attached to member %s cycle %s." % (repr(self),
            cycle.membership.id, repr(cycle)))
        if user:
            log_change(self, user, change_message="Attached to billing cycle")
        cycle.update_is_paid(user=user)

    def detach_from_cycle(self, user=None):
        if not self.billingcycle:
            return
        cycle = self.billingcycle
        logger.info("Payment %s detached from cycle %s." % (repr(self),
            repr(cycle)))
        self.billingcycle = None
        self.save()
        if user:
            log_change(self, user, change_message="Detached from billing cycle")
        cycle.update_is_paid()

    def send_duplicate_payment_notice(self, user, **kwargs):
        if not user:
            raise Exception('send_duplicate_payment_notice user objects as parameter')
        billingcycle = BillingCycle.objects.get(reference_number=self.reference_number)
        if billingcycle.sum > 0:
            ret_items = send_duplicate_payment_notice.send_robust(self.__class__, instance=self, user=user,
                                                                  billingcycle=billingcycle)
            for item in ret_items:
                sender, error = item
                if error is not None:
                    logger.error("%s" % traceback.format_exc())
                    raise error
            log_change(self, user, change_message="Duplicate payment notice sent")

    @classmethod
    def latest_payment_date(cls):
        try:
            return Payment.objects.latest("payment_day").payment_day
        except Payment.DoesNotExist:
            return None


class InvoicingDetails(models.Model):
    """How a member wants to be invoiced: by email or as an e-invoice, and
    the references the member's invoice handling requires.

    One per membership, for any member type. A member without one is
    invoiced by email.
    """
    logs = property(_get_logs)

    membership = models.OneToOneField('Membership', related_name='invoicing_details',
                                      verbose_name=_('Membership'), on_delete=models.CASCADE)
    channel = models.CharField(max_length=1, choices=INVOICING_CHANNELS, default=INVOICING_CHANNEL_EMAIL,
                               verbose_name=_('Invoicing channel'))
    einvoice_address = models.CharField(max_length=35, blank=True, validators=[validate_einvoice_address],
                                        verbose_name=_('E-invoice address'))
    einvoice_operator = models.CharField(max_length=35, blank=True, validators=[validate_einvoice_operator],
                                         verbose_name=_('E-invoice operator'))
    buyer_reference = models.CharField(max_length=35, blank=True, validators=[validate_single_line],
                                       verbose_name=_('Buyer reference'))
    order_number = models.CharField(max_length=35, blank=True, validators=[validate_single_line],
                                    verbose_name=_('Order number'))
    accounting_reference = models.CharField(max_length=35, blank=True, validators=[validate_single_line],
                                            verbose_name=_('Accounting reference'))
    agreement_number = models.CharField(max_length=35, blank=True, validators=[validate_single_line],
                                        verbose_name=_('Agreement number'))
    contact_person = models.CharField(max_length=70, blank=True, validators=[validate_single_line],
                                      verbose_name=_('Contact person for invoices'))
    payment_term_days = models.PositiveSmallIntegerField(
        blank=True, null=True, verbose_name=_('Payment term in days'),
        validators=[MinValueValidator(1), MaxValueValidator(90)],
        help_text=_('Only when the member requires another payment term than usual. '
                    'Used for the due date of new bills and reminders.'))
    einvoice_only = models.BooleanField(
        default=False, verbose_name=_('E-invoice only'),
        help_text=_('The member does not accept bills by email.'))
    email_copy = models.BooleanField(
        default=False, verbose_name=_('Copy of the bill by email'),
        help_text=_('Each bill sent as an e-invoice is also emailed, marked as a copy.'))
    active_since = models.DateField(blank=True, null=True, verbose_name=_('E-invoicing active since'))
    cancelled_on = models.DateField(blank=True, null=True, verbose_name=_('E-invoicing cancelled on'))
    # Our own state, separate from the agreement above: an e-invoice could
    # not be delivered, so bills go by email until the member orders again
    # or an administrator empties the date
    einvoice_paused_on = models.DateField(
        blank=True, null=True, verbose_name=_('E-invoicing paused on'),
        help_text=_('Set when an e-invoice could not be delivered. Bills go by email while the date is set.'))
    einvoice_paused_reason = models.CharField(max_length=255, blank=True, validators=[validate_single_line],
                                              verbose_name=_('Reason for the pause'))
    # The member is told once that the fee can be ordered as an e-invoice
    einvoice_offer_sent = models.DateField(blank=True, null=True, editable=False,
                                           verbose_name=_('Told about the e-invoice on'))
    created = models.DateTimeField(auto_now_add=True, verbose_name=_('Invoicing details created'))
    last_changed = models.DateTimeField(auto_now=True, verbose_name=_('Invoicing details changed'))

    def __str__(self):
        if self.channel == INVOICING_CHANNEL_EINVOICE:
            text = '%s %s / %s' % (self.get_channel_display(), self.einvoice_address, self.einvoice_operator)
            if self.einvoice_paused_on:
                text = '%s, %s' % (text, _('paused'))
            return text
        return str(self.get_channel_display())

    def clean_fields(self, exclude=None):
        # People copy these with spaces and in lower case
        self.einvoice_address = (self.einvoice_address or '').replace(' ', '').upper()
        self.einvoice_operator = (self.einvoice_operator or '').replace(' ', '').upper()
        if not self.einvoice_paused_on:
            self.einvoice_paused_reason = ''
        super(InvoicingDetails, self).clean_fields(exclude=exclude)

    def clean(self):
        errors = {}
        if bool(self.einvoice_address) != bool(self.einvoice_operator):
            missing = 'einvoice_operator' if self.einvoice_address else 'einvoice_address'
            errors[missing] = _('Give both the e-invoice address and the operator, or neither.')
        if self.channel == INVOICING_CHANNEL_EINVOICE and not (self.einvoice_address and self.einvoice_operator):
            errors['channel'] = _('The e-invoice channel needs an e-invoice address and an operator.')
        if self.einvoice_only and self.channel != INVOICING_CHANNEL_EINVOICE:
            errors['einvoice_only'] = _('E-invoice only needs the e-invoice channel.')
        if self.einvoice_only and self.email_copy:
            errors['email_copy'] = _('A member who accepts nothing but e-invoices can not get a copy by email.')
        if errors:
            raise ValidationError(errors)

    # The fields that let the receiver match an invoice automatically
    # (kohdistustieto): contract number in the buyer reference, order number,
    # accounting reference
    ALLOCATION_FIELDS = ('buyer_reference', 'order_number', 'accounting_reference')

    def allocation_warning(self):
        """The State Treasury's guidance: an invoice can carry only one piece
        of allocation data to be handled automatically. Returns a warning
        text when more than one is filled in."""
        if len([field for field in self.ALLOCATION_FIELDS if getattr(self, field)]) > 1:
            return _("An invoice can carry only one piece of allocation data for automatic handling: "
                     "buyer reference, order number or accounting reference. More than one is filled in.")
        return None

    def warnings(self):
        return [warning for warning in (self.einvoice_address_warning(), self.allocation_warning()) if warning]

    def einvoice_address_warning(self):
        """A Finnish OVT code is 0037 followed by the business ID without its
        hyphen. Returns a warning text when the address looks like an OVT
        code of some other business ID."""
        business_id = self.membership.organization_registration_number.replace('-', '')
        if self.einvoice_address.startswith('0037') and business_id and business_id not in self.einvoice_address:
            return _("The e-invoice address starts with 0037 but does not contain the member's business ID.")
        return None


DELIVERY_EINVOICE = 'I'
DELIVERY_PRINT = 'P'
DELIVERY_ROUTES = (
    (DELIVERY_EINVOICE, _('E-invoice')),
    (DELIVERY_PRINT, _('Letter')),
)

DELIVERY_NEW = 'N'
DELIVERY_PENDING = 'P'
DELIVERY_DELIVERED = 'D'
DELIVERY_FAILED = 'F'
DELIVERY_REPLACED = 'R'
DELIVERY_STATUSES = (
    (DELIVERY_NEW, _('Not sent yet')),
    (DELIVERY_PENDING, _('Being delivered')),
    (DELIVERY_DELIVERED, _('Delivered')),
    (DELIVERY_FAILED, _('Failed')),
    (DELIVERY_REPLACED, _('Not delivered, replaced by an email bill')),
)


class BillDelivery(models.Model):
    """A bill given to the e-invoice operator to be delivered as an e-invoice
    or as a letter, and what the operator has told about it since."""
    bill = models.ForeignKey('Bill', verbose_name=_('Bill'), on_delete=models.CASCADE)
    # Our identifier for the sending. Sending again with the same identifier
    # can't make a second invoice at the operator.
    uuid = models.UUIDField(unique=True, default=uuid.uuid4, editable=False, verbose_name=_('Identifier'))
    # A letter gets its identifier from the printing service, which tells a
    # second sending from the first by the file alone. So the file is kept
    # while it is not known whether the service got it, and a new try gives
    # the same file.
    letter_id = models.CharField(max_length=36, blank=True, editable=False,
                                 verbose_name=_('Identifier at the printing service'))
    letter_file = models.FileField(upload_to='letters', storage=cache_storage, null=True, blank=True,
                                   editable=False, verbose_name=_('Letter'))
    route = models.CharField(max_length=1, choices=DELIVERY_ROUTES, verbose_name=_('Route'))
    status = models.CharField(max_length=1, choices=DELIVERY_STATUSES, default=DELIVERY_NEW,
                              verbose_name=_('Status'))
    destination = models.CharField(max_length=64, blank=True, verbose_name=_('Destination'))
    message = models.TextField(blank=True, verbose_name=_('Latest message'))
    created = models.DateTimeField(auto_now_add=True, verbose_name=_('Created'))
    sent = models.DateTimeField(blank=True, null=True, verbose_name=_('Sent'))
    last_checked = models.DateTimeField(blank=True, null=True, verbose_name=_('Status checked'))
    failed = models.DateTimeField(blank=True, null=True, verbose_name=_('Failed'))

    class Meta:
        ordering = ('-created',)

    def __str__(self):
        return '%s %s: %s' % (self.get_route_display(), self.bill_id, self.get_status_display())


NOTIFICATION_MATCHED = 'M'
NOTIFICATION_WAITING = 'W'
NOTIFICATION_UNMATCHED = 'U'
NOTIFICATION_ENDED = 'E'
NOTIFICATION_APPROVED = 'A'
NOTIFICATION_DISMISSED = 'D'
NOTIFICATION_STATES = (
    (NOTIFICATION_MATCHED, _('Accepted: the name matches')),
    (NOTIFICATION_WAITING, _('Waits for handling')),
    (NOTIFICATION_UNMATCHED, _('No such member')),
    (NOTIFICATION_ENDED, _('E-invoicing ended by the payer')),
    (NOTIFICATION_APPROVED, _('Approved by an administrator')),
    (NOTIFICATION_DISMISSED, _('Dismissed')),
)


class EinvoiceNotification(models.Model):
    """A reception notification from a bank: somebody ordered, changed or
    ended e-invoices for a member number in their online bank."""
    message_id = models.CharField(max_length=128, unique=True, verbose_name=_('Message identifier'))
    received = models.DateTimeField(auto_now_add=True, verbose_name=_('Received'))
    action = models.CharField(max_length=8, verbose_name=_('Action'))
    payer_name = models.CharField(max_length=128, blank=True, verbose_name=_('Name of the payer'))
    identifier = models.CharField(max_length=64, blank=True, verbose_name=_('Identifier given by the payer'))
    einvoice_address = models.CharField(max_length=35, blank=True, verbose_name=_('E-invoice address'))
    einvoice_operator = models.CharField(max_length=35, blank=True, verbose_name=_('E-invoice operator'))
    content = models.TextField(blank=True, verbose_name=_('Message'))
    membership = models.ForeignKey('Membership', blank=True, null=True, verbose_name=_('Membership'),
                                   on_delete=models.SET_NULL)
    state = models.CharField(max_length=1, choices=NOTIFICATION_STATES, verbose_name=_('State'))
    comment = models.CharField(max_length=255, blank=True, validators=[validate_single_line],
                               verbose_name=_('Comment'))
    # A notification that did not start e-invoicing has the name and the
    # bank address of somebody who is not necessarily a member: it is not
    # kept longer than it is of use
    remove_after = models.DateField(blank=True, null=True, verbose_name=_('Remove after'))
    # The payer has no online bank and asked the bank to pay our bills
    # automatically (suoramaksu). We do not offer that: never taken into use
    direct_payment = models.BooleanField(default=False, verbose_name=_('Direct payment'))
    logs = property(_get_logs)

    class Meta:
        ordering = ('-received',)

    def save(self, *args, **kwargs):
        if not self.remove_after:
            self.remove_after = (self.received or datetime.now()).date() + timedelta(
                days=settings.EINVOICE_NOTIFICATION_KEEP_DAYS)
        super(EinvoiceNotification, self).save(*args, **kwargs)

    def is_open(self):
        return self.state in (NOTIFICATION_WAITING, NOTIFICATION_UNMATCHED)

    def has_payer_details(self):
        return bool(self.payer_name or self.einvoice_address or self.content)

    def can_be_approved(self):
        return (self.state == NOTIFICATION_WAITING and self.membership_id is not None
                and not self.direct_payment
                and self.action != 'DELETE' and bool(self.einvoice_address and self.einvoice_operator))

    def waiting_reason(self):
        """Why a waiting notification did not start e-invoicing by itself.
        Checked in the order they are checked when the notification comes."""
        if self.state != NOTIFICATION_WAITING:
            return ''
        if self.direct_payment:
            return _('the payer asked for direct payment, which we do not offer')
        if not (self.einvoice_address and self.einvoice_operator):
            return _('the notification has no e-invoice address')
        if not self.has_valid_address():
            return _('the e-invoice address in the notification is not valid')
        from membership.billing import finvoice
        try:
            info = finvoice.parse_receiver_info(self.content)
        except finvoice.FinvoiceError:
            info = None
        if (info is not None and settings.MAVENTA_PAYMENT_INSTRUCTION_ID
                and info.payment_instruction_id != settings.MAVENTA_PAYMENT_INSTRUCTION_ID):
            return _('ordered for another payment reason than the one on our e-invoices')
        if self.membership is None or self.membership.person is None \
                or not finvoice.names_match(self.payer_name, self.membership.person):
            return _('the name of the payer does not match the member')
        if self.held_by_trial():
            return _('e-invoicing is on trial, and the member is not in the trial')
        return ''

    def has_valid_address(self):
        """False when the address or the operator the bank gave would not
        be accepted in the invoicing details."""
        details = InvoicingDetails(einvoice_address=self.einvoice_address,
                                   einvoice_operator=self.einvoice_operator)
        checked = ('einvoice_address', 'einvoice_operator')
        try:
            details.clean_fields(exclude=[field.name for field in details._meta.fields
                                          if field.name not in checked])
        except ValidationError:
            return False
        return True

    def held_by_trial(self):
        """True while a trial is on and the member is not one of its members."""
        return bool(settings.EINVOICE_TRIAL_MEMBERS
                    and self.membership_id not in settings.EINVOICE_TRIAL_MEMBERS)

    def action_text(self):
        return {'ADD': _('New order'), 'CHANGE': _('Change to an order'),
                'DELETE': _('Order ended')}.get(self.action, self.action)

    def message_details(self):
        """The rest of what the bank's message tells, as (label, value)
        pairs for the person who decides. Empty when the message has been
        removed."""
        from membership.billing import finvoice
        try:
            info = finvoice.parse_receiver_info(self.content)
        except finvoice.FinvoiceError:
            return []
        made = info.timestamp
        try:
            made = datetime.strptime(info.timestamp[:19], '%Y-%m-%dT%H:%M:%S').strftime('%d.%m.%Y %H:%M')
        except ValueError:
            pass
        periods = {'1': _('once a year'), '2': _('twice a year'), '4': _('four times a year'),
                   '6': _('every second month'), '12': _('every month')}
        rows = [
            (_('Postal address'), info.postal_address),
            (_('Language'), info.language),
            (_('Other identifier given by the payer'), ', '.join(info.identifiers[1:])),
            (_('Identifier of the payer from the bank'), info.buyer_identifier),
            (_('Reference number'), info.reference),
            (_('Notification made in the bank'), made),
            (_('Payment reason'), info.payment_instruction_id),
            (_('Due day wished by the payer'), info.proposed_due_day),
            (_('Billing period wished by the payer'), periods.get(info.proposed_period, info.proposed_period)),
        ]
        return [(label, value) for label, value in rows if value]

    def state_text(self):
        reason = self.waiting_reason()
        if reason:
            return '%s: %s' % (self.get_state_display(), reason)
        return self.get_state_display()

    def __str__(self):
        return '%s %s: %s' % (self.action, self.identifier, self.get_state_display())


INVOICING_EVENT_ORDERED = 'N'
INVOICING_EVENT_APPROVED = 'A'
INVOICING_EVENT_ENDED = 'E'
INVOICING_EVENT_PAUSED = 'F'
INVOICING_EVENT_RESUMED = 'R'
INVOICING_EVENT_CHANGED = 'M'
INVOICING_EVENTS = (
    (INVOICING_EVENT_ORDERED, _('E-invoice ordered in an online bank')),
    (INVOICING_EVENT_APPROVED, _('E-invoice order approved by an administrator')),
    (INVOICING_EVENT_ENDED, _('E-invoice ended in an online bank')),
    (INVOICING_EVENT_PAUSED, _('E-invoicing paused: an e-invoice was not delivered')),
    (INVOICING_EVENT_RESUMED, _('Pause ended: the e-invoice address was corrected')),
    (INVOICING_EVENT_CHANGED, _('Invoicing channel changed by an administrator')),
)


class InvoicingEvent(models.Model):
    """A change in how a member is invoiced, for seeing that e-invoicing
    is alive and which way members are moving. No details of the payer."""
    membership = models.ForeignKey('Membership', verbose_name=_('Membership'), on_delete=models.CASCADE)
    created = models.DateTimeField(auto_now_add=True, verbose_name=_('Created'))
    event = models.CharField(max_length=1, choices=INVOICING_EVENTS, verbose_name=_('Event'))

    class Meta:
        ordering = ('-created', '-id')

    def __str__(self):
        return '%s %s' % (self.membership_id, self.get_event_display())


class ApplicationPoll(models.Model):
    """
    Store statistics taken from membership application "where did you
    hear about us" poll.
    """

    membership = models.ForeignKey('Membership', verbose_name=_('Membership'), on_delete=models.PROTECT)
    date = models.DateTimeField(auto_now=True, verbose_name=_('Timestamp'))
    answer = models.CharField(max_length=512, verbose_name=_('Service specific data'))


models.signals.post_save.connect(logging_log_change, sender=Membership)
models.signals.post_save.connect(logging_log_change, sender=Contact)
models.signals.post_save.connect(logging_log_change, sender=BillingCycle)
models.signals.post_save.connect(logging_log_change, sender=Bill)
models.signals.post_save.connect(logging_log_change, sender=Fee)
models.signals.post_save.connect(logging_log_change, sender=Payment)

# These are registered here due to import madness and general clarity
send_as_email.connect(bill_sender, sender=Bill, dispatch_uid="email_bill")
send_preapprove_email.connect(preapprove_email_sender, sender=Membership,
                              dispatch_uid="preapprove_email")
send_duplicate_payment_notice.connect(duplicate_payment_sender, sender=Payment,
                                      dispatch_uid="duplicate_payment_notice")
