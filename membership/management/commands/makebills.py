# -*- coding: utf-8 -*-


import calendar
import logging
import traceback
from datetime import datetime, timedelta

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import translation

from membership.billing.payments import attach_early_payments
from membership.models import (BillingCycle, Bill, Payment, Membership, BillingEmailNotFound,
                               STATUS_DIS_REQUESTED)

logger = logging.getLogger("membership.makebills")


class MembershipNotApproved(Exception):
    pass


def create_billingcycle(membership):
    """
    Creates a new billing cycle for a membership.

    If a previous billing cycle exists, the end date is used as the start
    date for the new one.  If a previous one doesn't exist, e.g. it is a new
    user, we use the time when they were approved.
    """
    try:
        if membership.status != 'A':
            logger.critical("%s not Approved. Cannot send bill" % repr(membership))
            raise MembershipNotApproved("%s not Approved. Cannot send bill" % repr(membership))
        try:
            newest_existing_billing_cycle = membership.billingcycle_set.latest('end')
        except ObjectDoesNotExist:
            newest_existing_billing_cycle = None

        if newest_existing_billing_cycle is not None:
            cycle_start = newest_existing_billing_cycle.end
        elif membership.approved is not None:
            cycle_start = membership.approved
        else:
            logger.critical("%s is missing the approved timestamp. Cannot send bill" % repr(membership))
            raise MembershipNotApproved("%s is missing the approved timestamp. Cannot send bill" % repr(membership))

        with transaction.atomic():
            billing_cycle = BillingCycle(membership=membership, start=cycle_start)
            billing_cycle.save()
            bill = Bill(billingcycle=billing_cycle)
            bill.save()
        early_payments = attach_early_payments(billing_cycle)
        if early_payments and billing_cycle.is_paid:
            # Paid before the bill existed, for example by a standing order
            # with last year's reference number. Don't ask for the money again.
            logger.info("Bill %s not sent: billing cycle %s of %s was already paid by %s" % (
                bill.id, repr(billing_cycle), repr(membership), repr(early_payments)))
        else:
            bill.send_as_email()
        return billing_cycle
    except Exception as exc:
        logger.critical("%s" % traceback.format_exc())
        logger.critical("Transaction rolled back, billing cycle not created!")
        raise


def can_send_reminder(last_due_date, latest_recorded_payment):
    """
    Determine if we have recent payments so that we can be sure
    recent payments have been imported into the system.
    """
    if not settings.ENABLE_REMINDERS:
        return False
    can_send = True
    if not latest_recorded_payment:
        logger.critical("no payments in the database.")
        can_send = False
    else:
        if latest_recorded_payment > datetime.now():
            latest_recorded_payment = datetime.now()
        due_plus_margin = last_due_date + timedelta(days=settings.REMINDER_GRACE_DAYS)
        if latest_recorded_payment < due_plus_margin:
            can_send = False

    return can_send


def send_reminder(membership):
    billing_cycle = membership.billingcycle_set.latest('end')
    bill = Bill(billingcycle=billing_cycle)
    bill.reminder_count = billing_cycle.bill_set.count()
    bill.save()
    bill.send_as_email()
    return bill


def send_dissociation_reminders():
    """Reminds the members whose dissociation was requested long ago and
    waits for the end of the paid period, which is now near. Returns the
    members reminded. One failing message does not stop the others."""
    reminded = []
    waiting = Membership.objects.filter(status=STATUS_DIS_REQUESTED, id__gt=0,
                                        dissociation_pending_until__gt=datetime.now(),
                                        dissociation_reminder_sent__isnull=True)
    for member in waiting:
        if not member.dissociation_reminder_due():
            continue
        try:
            member.send_dissociation_reminder()
        except BillingEmailNotFound:
            logger.error("No address to remind %s of the dissociation." % repr(member))
            continue
        except Exception:
            logger.critical("%s" % traceback.format_exc())
            logger.critical("%s not reminded of the dissociation; tried again on the next run." % repr(member))
            continue
        logger.info("Reminded %s of the dissociation on %s." % (
            repr(member), member.dissociation_pending_until.strftime("%Y-%m-%d")))
        reminded.append(member)
    return reminded


def makebills():
    logger.info("Running makebills...")
    latest_recorded_payment = Payment.latest_payment_date()

    dt = datetime.now()
    last_of_month = datetime(dt.year, dt.month, calendar.monthrange(dt.year, dt.month)[1], 23, 59, 59)
    for member in Membership.objects.filter(status='A').filter(id__gt=0):
        # Billing cycles and bills
        cycles = member.billingcycle_set
        if cycles.count() == 0:
            cycle = create_billingcycle(member)
            logger.info("Created billing cycle %s for %s" % (repr(cycle), repr(member)))
        else:
            latest_cycle = cycles.latest("end")
            if latest_cycle.end <= last_of_month:
                cycle = create_billingcycle(member)
                logger.info("Created billing cycle %s for %s" %
                            (repr(cycle), repr(member)))

        # Reminders
        latest_cycle = member.billingcycle_set.latest('end')
        if not latest_cycle.is_paid:
            if latest_cycle.is_last_bill_late():
                last_due_date = latest_cycle.last_bill().due_date
                if can_send_reminder(last_due_date, latest_recorded_payment):
                    reminder = send_reminder(member)
                    logger.info("Sent reminder %s to %s." % (repr(reminder), repr(member)))
    send_dissociation_reminders()
    logger.info("Done running makebills.")


class Command(BaseCommand):
    help = 'Find expiring billing cycles, send bills, send reminders'

    def handle(self, *args, **options):
        translation.activate(settings.LANGUAGE_CODE)
        makebills()
