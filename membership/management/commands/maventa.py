# -*- coding: utf-8 -*-

import logging
from datetime import datetime, timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import translation

from membership.billing import maventa
from membership.models import (Bill, BillDelivery, DELIVERY_FAILED, DELIVERY_NEW, DELIVERY_PRINT,
                               InvoicingDetails,
                               NOTIFICATION_WAITING, NOTIFICATION_UNMATCHED, EinvoiceNotification)

logger = logging.getLogger("membership.maventa")


class Command(BaseCommand):
    help = ('E-invoices and letters through Maventa. Actions: '
            'check (test the connection and show the account), '
            'daily (import reception notifications, retry unsent bills, update statuses), '
            'paper-reminders (send due paper reminders as letters), '
            'offers (list the members who would be told about the e-invoice next), '
            'send (send one bill as an e-invoice, for testing)')

    def add_arguments(self, parser):
        parser.add_argument('action', choices=('check', 'daily', 'paper-reminders', 'send', 'offers'))
        parser.add_argument('--bill', type=int, help='Bill id for the send action')
        parser.add_argument('--member', type=int, help='Only this member, for paper-reminders')
        parser.add_argument('--force', action='store_true',
                            help='paper-reminders: send although payments have not been imported lately')
        parser.add_argument('--dry-run', action='store_true',
                            help='paper-reminders: list what would be sent, send nothing')

    def handle(self, *args, **options):
        translation.activate(settings.LANGUAGE_CODE)
        client = maventa.MaventaClient()
        try:
            getattr(self, 'handle_' + options['action'].replace('-', '_'))(client, options)
        except maventa.MaventaError as error:
            raise CommandError(str(error))

    def handle_check(self, client, options):
        self.stdout.write('Address: %s' % client.api_url)
        current = client.current()
        company = current.get('company') or {}
        self.stdout.write('Logged in. Company: %s' % (company.get('name') or company.get('id') or '?'))
        self.stdout.write('Scopes granted: %s' % client.granted_scopes)
        self.stdout.write('Authorization: %s' % client.authorization())
        networks = ['%s: %s' % (profile.get('network'), profile.get('status') or profile.get('state'))
                    for profile in client.profiles()]
        self.stdout.write('Networks: %s' % (', '.join(networks) or 'none'))
        # Letters go to another service with an account of its own
        if not maventa.letters_enabled():
            self.stdout.write('Printing service: not in use. %s' % maventa.LETTERS_OFF)
            return
        self.stdout.write('Printing service: %s' % client.mass_print_url)
        try:
            client.letter_login()
            self.stdout.write('Logged in to the printing service.')
        except maventa.MaventaError as error:
            if error.status_code != 401:
                raise
            raise CommandError('The printing service refuses the login. Its account is opened once for the '
                               'company, see the mass printing instructions of Maventa. (%s)' % error)

    def handle_daily(self, client, options):
        # Each step by itself: when the operator can not be reached for one
        # of them, the others are still done, and the run ends as failed
        failed = []

        def step(name, function, *arguments):
            try:
                return function(*arguments)
            except maventa.MaventaError as error:
                self.stdout.write('FAILED: %s: %s' % (name, error))
                failed.append(name)
                return None

        for notification in step('reception notifications', maventa.import_notifications, client) or []:
            self.stdout.write('Reception notification %s for identifier %s: %s' % (
                notification.action, notification.identifier, notification.state_text()))
        for delivery in step('sending again', maventa.retry_unsent, client) or []:
            self.stdout.write('Tried again bill %d: %s' % (delivery.bill_id, delivery.get_status_display()))
        for delivery in step('delivery statuses', maventa.update_statuses, client) or []:
            self.stdout.write('Bill %d %s: %s %s' % (delivery.bill_id, delivery.get_route_display(),
                                                    delivery.get_status_display(), delivery.message))
        removed, emptied = maventa.remove_old_notifications()
        if removed or emptied:
            self.stdout.write('Old reception notifications: %d removed, %d emptied' % (removed, emptied))
        for membership in maventa.send_einvoice_offers():
            self.stdout.write('Member %d told about the e-invoice' % membership.id)
        for delivery in maventa.fall_back_to_email():
            self.stdout.write('Bill %d, member %d: e-invoice not delivered in %d days, bill emailed and '
                              'e-invoicing paused' % (delivery.bill_id, delivery.bill.billingcycle.membership_id,
                                                      settings.EINVOICE_FALLBACK_DAYS))
        self.report_open()
        if failed:
            raise CommandError('Not done: %s' % ', '.join(failed))

    def report_open(self):
        """What needs a person: listed on every run until it is dealt with."""
        failures = maventa.open_failures()
        if 0 < settings.EINVOICE_FAILURE_ALERT_COUNT <= len(failures):
            self.stdout.write('MANY E-INVOICES UNDELIVERED: %d. Look for a fault at the operator or a bank '
                              'before the email bills go.' % len(failures))
        if settings.EINVOICE_TRIAL_MEMBERS:
            self.stdout.write('TRIAL: e-invoice orders are taken into use by themselves only for members %s; '
                              'others wait for a person.' % ', '.join(
                                  str(number) for number in settings.EINVOICE_TRIAL_MEMBERS))
            if settings.EINVOICE_ORDERING_OPEN:
                self.stdout.write('TRIAL AND EINVOICE_ORDERING_OPEN ARE BOTH ON: members are told to order '
                                  'the e-invoice, but their orders wait. Empty EINVOICE_TRIAL_MEMBERS.')
        days = settings.EINVOICE_NOTIFICATION_ALERT_DAYS
        if days > 0 and settings.EINVOICE_ORDERING_OPEN:
            newest = EinvoiceNotification.objects.order_by('-received').first()
            if newest is None or newest.received < datetime.now() - timedelta(days=days):
                self.stdout.write('NO RECEPTION NOTIFICATIONS in %d days: check the connection to the operator '
                                  'and that the banks still show the invoicer notification.' % days)
        for delivery in failures:
            when = maventa.fallback_date(delivery)
            self.stdout.write('NOT DELIVERED: bill %d, member %d, %s, %s: %s (%s)' % (
                delivery.bill_id, delivery.bill.billingcycle.membership_id, delivery.get_route_display(),
                delivery.get_status_display(), delivery.message,
                'emailed on %s unless sent again' % when.strftime('%d.%m.%Y') if when
                else 'e-invoice only, no email bill'))
        for delivery in BillDelivery.objects.filter(route=DELIVERY_PRINT,
                                                    status__in=(DELIVERY_NEW, DELIVERY_FAILED)):
            if delivery.bill.billingcycle.is_paid:
                continue
            if BillDelivery.objects.filter(bill=delivery.bill, created__gt=delivery.created).exists():
                continue
            self.stdout.write('NOT DELIVERED: bill %d, member %d, %s, %s: %s' % (
                delivery.bill_id, delivery.bill.billingcycle.membership_id, delivery.get_route_display(),
                delivery.get_status_display(), delivery.message))
        paused = InvoicingDetails.objects.filter(einvoice_paused_on__isnull=False).count()
        if paused:
            self.stdout.write('Members with e-invoicing paused: %d' % paused)
        waiting = EinvoiceNotification.objects.filter(state__in=(NOTIFICATION_WAITING, NOTIFICATION_UNMATCHED))
        if waiting.exists():
            self.stdout.write('Reception notifications waiting for a person: %d' % waiting.count())

    def handle_paper_reminders(self, client, options):
        if not maventa.letters_enabled():
            self.stdout.write('PAPER REMINDERS NOT SENT: %s' % maventa.LETTERS_OFF)
            return
        fresh, latest = maventa.payments_are_fresh()
        if not fresh and not options['dry_run'] and not options['force']:
            # Somebody who has paid must not get a letter
            self.stdout.write('PAPER REMINDERS NOT SENT: the latest imported payment is from %s. Import the '
                              'payments and run again.' % (latest.strftime('%d.%m.%Y') if latest else 'never'))
            return
        results = maventa.send_paper_reminders(client, memberid=options['member'], dry_run=options['dry_run'])
        if not results:
            self.stdout.write('No paper reminders to send')
        for cycle, delivery in results:
            if delivery is None:
                self.stdout.write('Would send: member %d, cycle %s' % (cycle.membership_id, cycle))
            else:
                self.stdout.write('Member %d, bill %d: %s %s' % (
                    cycle.membership_id, delivery.bill_id, delivery.get_status_display(), delivery.message))

    def handle_offers(self, client, options):
        """Who would be told about the e-invoice on the next daily run."""
        if not (settings.EINVOICE_ORDERING_OPEN and settings.EINVOICE_OFFER_DAYS > 0):
            self.stdout.write('Switched off: needs EINVOICE_ORDERING_OPEN and EINVOICE_OFFER_DAYS')
        for membership in maventa.send_einvoice_offers(dry_run=True):
            self.stdout.write('Would tell member %d' % membership.id)

    def handle_send(self, client, options):
        if not options['bill']:
            raise CommandError('Give the bill with --bill')
        try:
            bill = Bill.objects.get(id=options['bill'])
        except Bill.DoesNotExist:
            raise CommandError('No bill %d' % options['bill'])
        delivery = maventa.send_bill(bill, client)
        self.stdout.write('Bill %d: %s %s %s' % (bill.id, delivery.get_status_display(),
                                               delivery.destination, delivery.message))
