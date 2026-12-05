# -*- coding: utf-8 -*-


from django.conf import settings
from django.utils.translation import gettext_lazy as _
from django.core import mail
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.template.loader import render_to_string

import logging
from datetime import datetime
logger = logging.getLogger("membership.email_utils")


def format_email(name, email):
    clean_name = name.replace('"', '')  # Strip double quotes
    return '"{name}" <{email}>'.format(name=clean_name, email=email)


# Address helper
def unix_email(membership):
    if settings.UNIX_EMAIL_DOMAIN:
        from services.models import valid_aliases, Alias
        try:
            alias = valid_aliases(membership).filter(account=True).earliest('created')
            email = "{user}@{domain}".format(user=alias, domain=settings.UNIX_EMAIL_DOMAIN)
            return format_email(name=membership.name(), email=email)
        except Alias.DoesNotExist:
            pass
    return None


def billing_copies():
    """The bcc list and the headers that copy an email about billing to
    BILLING_CC_EMAIL, when that is set."""
    if not settings.BILLING_CC_EMAIL:
        return [], {}
    return [settings.BILLING_CC_EMAIL], {'CC': settings.BILLING_CC_EMAIL}


def billing_message(subject, body, to):
    """An email to a member from the billing address. A copy goes to
    BILLING_CC_EMAIL like of bills, so that the people who answer members
    see what members have been told."""
    copies, headers = billing_copies()
    return EmailMessage(subject, body, settings.BILLING_FROM_EMAIL, to, copies, headers=headers)


# Signal handlers
def bill_sender(sender, instance=None, **kwargs):
    membership = instance.billingcycle.membership
    to = [membership.billing_email()]
    if instance.is_reminder():
        if membership.billing_contact:
            to.append(membership.email_to())
        local_email = unix_email(membership)
        if local_email:
            to.append(local_email)

    if settings.BILL_ATTACH_PDF:
        pdf = instance.generate_pdf()
        if instance.is_reminder():
            attachments = [("Kapsi_muistutuslasku_%s.pdf" % instance.billingcycle.reference_number, pdf,
                            "application/pdf")]
        else:
            attachments = [("kapsi_jasenlasku_%s.pdf" % instance.billingcycle.reference_number, pdf, "application/pdf")]
    else:
        attachments = []

    # A note before the bill, for example why it comes by email this time,
    # is added by the templates from instance.email_preface
    copies, headers = billing_copies()
    email = EmailMultiAlternatives(instance.bill_subject(), instance.render_as_text(),
                                   settings.BILLING_FROM_EMAIL, to, copies, attachments=attachments,
                                   headers=headers)
    if settings.BILL_HTML_EMAIL:
        email.attach_alternative(instance.render_as_html(), 'text/html')
    connection = mail.get_connection()
    connection.send_messages([email])
    logger.info('A bill sent as email to %s: %s' % (",".join(to),
                                                     str(instance)))


def preapprove_email_sender(sender, instance=None, user=None, **kwargs):
    from services.models import Service
    from .models import MEMBER_TYPES_DICT
    # imported here since on top-level it would lead into a circular import
    email_body = render_to_string('membership/preapprove_mail.txt', {
        'membership': instance,
        'membership_type': MEMBER_TYPES_DICT[instance.type],
        'services': Service.objects.filter(owner=instance),
        'einvoice_instructions': instance.can_order_einvoice(),
        'user': user
        })
    sysadmin_email = EmailMessage(_('Kapsi member application %i') % instance.id,
                                  email_body,
                                  settings.FROM_EMAIL,
                                  [settings.SYSADMIN_EMAIL],
                                  headers = {'Reply-To': instance.email_to()})
    connection = mail.get_connection()
    connection.send_messages([sysadmin_email])
    if instance.can_order_einvoice():
        # The email told how to order the e-invoice: no separate notice later
        from .models import InvoicingDetails
        details, created = InvoicingDetails.objects.get_or_create(membership=instance)
        if not details.einvoice_offer_sent:
            details.einvoice_offer_sent = datetime.now().date()
            details.save()
    logger.info('A preapprove email sent to %s (%s) by %s' % (str(instance),
                                                               instance.billing_email(),
                                                               user))


def duplicate_payment_sender(sender, instance=None, user=None, billingcycle=None, **kwargs):
    """Email to bill payer due to duplicate payment"""
    membership = billingcycle.membership
    to = [membership.billing_email()]
    email_body = render_to_string('membership/duplicate_payment_mail.txt', {
        'membership' : membership,
        'billingcycle' : billingcycle,
        'payment': instance,
        'user': user
    })
    email = EmailMessage(_('Duplicate payment'),
                             email_body,
                             settings.BILLING_FROM_EMAIL,
                             to,
                             [settings.BILLING_CC_EMAIL],
                             headers={'CC': settings.BILLING_CC_EMAIL})
    connection = mail.get_connection()
    connection.send_messages([email])
    logger.info('A duplicate payment notice email sent to %s (%s) by %s' % (str(membership),
                                                               membership.billing_email(),
                                                               user))
