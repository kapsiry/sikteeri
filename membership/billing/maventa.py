# -*- coding: utf-8 -*-

"""
Sending bills through the e-invoice operator Maventa: e-invoices to
organizations and to consumers' online banks, and reminders as letters
through the operator's mass printing service.

The client follows the operator's REST API description (AutoXChange API)
and, for letters, the description of the mass printing service. Invoice
printing is not used for letters: it adds a page of its own, and the mass
printing service prints our PDF as it is.
"""

import hashlib
import logging
import re
import time
import traceback
from datetime import datetime, timedelta
from io import BytesIO

import requests
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string

from membership.billing import finvoice
from membership.billing.pdf import recipient_address_data, recipient_address_overflow
from membership.billing.pdf_utils import create_reminder_pdf
from membership.email_utils import billing_message

logger = logging.getLogger("membership.billing.maventa")

SCOPES = 'invoice:send company:read lookup fi_bank_message:send fi_bank_message:receive'
TIMEOUT = 60

# Statuses of an invoice at the operator
PENDING = 'PENDING'
DELIVERED = 'DELIVERED'
FAILED = 'FAILED'

# Statuses of a letter at the printing service
LETTER_PENDING = 'PENDING'
LETTER_DONE = 'DONE'
LETTER_ERROR = 'ERROR'
# The name of the sending system, asked for with every letter
LETTER_CLIENT_VERSION = 'Sikteeri'
# An identifier that is no letter, for trying the login
NO_LETTER = '00000000-0000-0000-0000-000000000000'
LETTERS_OFF = 'Reminders are not sent as letters: MAVENTA_MASS_PRINT_URL is not set'


class MaventaError(Exception):
    """A request to the operator failed or was refused."""

    def __init__(self, message, status_code=None):
        super(MaventaError, self).__init__(message)
        self.status_code = status_code


class NoAnswer(MaventaError):
    """No answer came, so it is not known whether the request was received."""


class MaventaClient(object):
    """The calls Sikteeri needs. A token is fetched when first needed and
    again when it is about to expire or is refused."""

    def __init__(self, api_url=None, company_id=None, user_api_key=None, vendor_api_key=None, session=None,
                 mass_print_url=None):
        self.api_url = (api_url or settings.MAVENTA_API_URL).rstrip('/')
        self.mass_print_url = (mass_print_url or settings.MAVENTA_MASS_PRINT_URL).rstrip('/')
        self.company_id = company_id or settings.MAVENTA_COMPANY_ID
        self.user_api_key = user_api_key or settings.MAVENTA_USER_API_KEY
        self.vendor_api_key = vendor_api_key or settings.MAVENTA_VENDOR_API_KEY
        self.session = session or requests.Session()
        self._token = None
        self._token_expires = 0
        self.granted_scopes = ''

    # Authentication

    def _fetch_token(self):
        if not (self.company_id and self.user_api_key and self.vendor_api_key):
            raise MaventaError('MAVENTA_COMPANY_ID, MAVENTA_USER_API_KEY and MAVENTA_VENDOR_API_KEY '
                               'must be set in the configuration')
        try:
            response = self.session.post(self.api_url + '/oauth2/token', timeout=TIMEOUT, data={
                'grant_type': 'client_credentials',
                'client_id': self.company_id,
                'client_secret': self.user_api_key,
                'vendor_api_key': self.vendor_api_key,
                'scope': SCOPES,
            })
        except requests.RequestException as error:
            raise MaventaError('No connection to the operator: %s' % error.__class__.__name__)
        if response.status_code != 200:
            raise MaventaError('Login refused: %s' % self._error_text(response), response.status_code)
        data = response.json()
        self._token = data['access_token']
        # Renew a little before the server lets the token expire
        self._token_expires = time.time() + int(data.get('expires_in', 3600)) - 60
        self.granted_scopes = data.get('scope', '')

    @staticmethod
    def _error_text(response):
        """The operator's error message, without anything we sent."""
        try:
            data = response.json()
        except ValueError:
            # The printing service answers in plain text. A page of HTML
            # from something in between is not a message.
            text = ' '.join(response.text.split())
            if text and len(text) <= 100 and '<' not in text:
                return 'HTTP %d: %s' % (response.status_code, text)
            return 'HTTP %d' % response.status_code
        if isinstance(data, dict):
            parts = [str(data[key]) for key in ('code', 'message', 'error', 'error_description', 'details')
                     if data.get(key)]
            if parts:
                return 'HTTP %d: %s' % (response.status_code, ' / '.join(parts))
        return 'HTTP %d' % response.status_code

    def _request(self, method, path, expected=(200,), **kwargs):
        for attempt in (1, 2):
            if self._token is None or time.time() >= self._token_expires:
                self._fetch_token()
            headers = {'Authorization': 'Bearer %s' % self._token, 'Accept': 'application/json'}
            try:
                response = self.session.request(method, self.api_url + path, headers=headers,
                                                timeout=TIMEOUT, **kwargs)
            except requests.RequestException as error:
                raise MaventaError('No connection to the operator: %s' % error.__class__.__name__)
            if response.status_code == 401 and attempt == 1:
                # The token may have been revoked early; one new token, one more try
                self._token = None
                continue
            if response.status_code not in expected:
                raise MaventaError(self._error_text(response), response.status_code)
            return response

    # Account

    def current(self):
        return self._request('GET', '/oauth2/current').json()

    def authorization(self):
        return self._request('GET', '/v1/company/authorization').json()

    def profiles(self):
        return self._request('GET', '/v1/company/profiles').json()

    # Invoices

    def send_invoice(self, filename, content, uuid, disabled_routes=(), recipient_type=None,
                     recipient_eia=None, recipient_operator=None):
        """Uploads an invoice: a Finvoice file, or a ZIP of it and its PDF.
        Returns what the operator answers, with the invoice id and status."""
        fields = [('format', 'FINVOICE30'), ('uuid', str(uuid)), ('lang', 'FI')]
        if recipient_type:
            fields.append(('recipient_type', recipient_type))
        if recipient_eia:
            fields.append(('recipient_eia', recipient_eia))
        if recipient_operator:
            fields.append(('recipient_operator', recipient_operator))
        for route in disabled_routes:
            fields.append(('disabled_routes[]', route))
        content_type = 'application/zip' if filename.endswith('.zip') else 'text/xml'
        response = self._request('POST', '/v1/invoices', expected=(200, 201), data=fields,
                                 files={'file': (filename, content, content_type)})
        return response.json()

    def invoice(self, invoice_id):
        return self._request('GET', '/v1/invoices/%s' % invoice_id).json()

    def invoice_actions(self, invoice_id):
        return self._request('GET', '/v1/invoices/%s/actions' % invoice_id,
                             params={'channel_details_version': 1}).json()

    # Bank messages of consumer e-invoicing

    @staticmethod
    def _timeframe(start, end):
        return {'timestamp_start': start.strftime('%Y-%m-%dT%H:%M:%S'),
                'timestamp_end': end.strftime('%Y-%m-%dT%H:%M:%S')}

    def receiver_info_ids(self, start, end):
        return self._request('GET', '/v1/fi_bank_messages/ri_messages', params=self._timeframe(start, end)).json()

    def receiver_info(self, message_id):
        return self._request('GET', '/v1/fi_bank_messages/ri_messages/%s' % message_id).content

    def delete_receiver_info(self, message_id):
        self._request('DELETE', '/v1/fi_bank_messages/ri_messages/%s' % message_id, expected=(200, 204))

    def send_bank_message(self, filename, content):
        self._request('POST', '/v1/fi_bank_messages', expected=(200, 201, 204),
                      files={'file': (filename, content, 'text/xml')})

    def bank_message_status(self, message_id):
        return self._request('GET', '/v1/fi_bank_messages/%s' % message_id).json()

    def bank_error_ids(self, start, end):
        return self._request('GET', '/v1/fi_bank_messages/error_messages', params=self._timeframe(start, end)).json()

    def bank_error(self, message_id):
        return self._request('GET', '/v1/fi_bank_messages/error_messages/%s' % message_id).content

    # Letters. The mass printing service has an address of its own and
    # takes the user key as it is: there is no token to fetch.

    def _letter_request(self, method, path, expected, **kwargs):
        if not self.mass_print_url:
            raise MaventaError(LETTERS_OFF)
        if not (self.company_id and self.user_api_key and self.vendor_api_key):
            raise MaventaError('MAVENTA_COMPANY_ID, MAVENTA_USER_API_KEY and MAVENTA_VENDOR_API_KEY '
                               'must be set in the configuration')
        headers = {'Authorization': 'Bearer %s' % self.user_api_key, 'X-Client-Id': self.company_id}
        try:
            response = self.session.request(method, self.mass_print_url + path, headers=headers,
                                            timeout=TIMEOUT, **kwargs)
        except requests.RequestException as error:
            raise NoAnswer('No connection to the printing service: %s' % error.__class__.__name__)
        if response.status_code not in expected:
            raise MaventaError('Printing service: %s' % self._error_text(response), response.status_code)
        return response

    def send_letter(self, filename, content, recipient, letter_class, color=False, prevent_digital_post=True,
                    sender=None):
        """Gives a PDF to be printed and posted as it is. recipient has the
        name, address, post_code, post_office and country (two-letter code)
        of the address printed on the letter; sender, when given, the name
        and sender_id (OVT code) needed for digital post.

        Returns the identifier the service gives the letter, or '' when the
        service took the letter but its answer has no identifier. The
        service refuses a file it has received before (HTTP 409)."""
        fields = [('hash', hashlib.sha1(content).hexdigest()),
                  ('sw_api_key', self.vendor_api_key),
                  ('version', LETTER_CLIENT_VERSION)]
        for key in ('name', 'address', 'post_code', 'post_office', 'country'):
            fields.append(('recipient[%s]' % key, recipient[key]))
        for key in ('name', 'sender_id'):
            if (sender or {}).get(key):
                fields.append(('sender[%s]' % key, sender[key]))
        fields += [('letter_class', letter_class),
                   ('color_print', 'true' if color else 'false'),
                   ('prevent_digital_post', 'true' if prevent_digital_post else 'false')]
        response = self._letter_request('POST', '/input_json', expected=(200, 201), data=fields,
                                        files={'pdf': (filename, content, 'application/pdf')})
        letter_id = response.text.strip().strip('"')
        return letter_id if re.fullmatch(r'[0-9A-Fa-f-]{36}', letter_id) else ''

    def letter_status(self, letter_id):
        """The status of a letter, and how it was delivered: on paper or
        to a digital mailbox."""
        return self._letter_request('GET', '/file_status/%s/details' % letter_id, expected=(200,)).json()

    def letter_login(self):
        """Tries the keys at the printing service by asking for a letter
        that does not exist: with good keys the answer is that there is no
        such letter. Raises MaventaError when the login is refused, as it
        is until the account of the service has been opened."""
        self._letter_request('GET', '/file_status/%s' % NO_LETTER, expected=(404,))


# Sending


def _models():
    from membership import models  # here to prevent import loop
    return models


def _last_error(actions):
    """The newest error message among the actions of an invoice."""
    errors = [action for action in actions if action.get('type') == 'ERROR' and action.get('message')]
    return errors[-1]['message'] if errors else ''


def _apply_status(delivery, invoice, client=None):
    """Stores what the operator tells about an invoice. Returns True if the
    status changed."""
    models = _models()
    status = {PENDING: models.DELIVERY_PENDING, DELIVERED: models.DELIVERY_DELIVERED,
              FAILED: models.DELIVERY_FAILED}.get(invoice.get('status'))
    if status is None:
        raise MaventaError('Unknown invoice status "%s"' % invoice.get('status'))
    changed = status != delivery.status
    delivery.status = status
    delivery.destination = (invoice.get('destination') or '')[:64]
    delivery.last_checked = datetime.now()
    if status != models.DELIVERY_FAILED:
        delivery.failed = None
    elif delivery.failed is None:
        # The days before the email bill are counted from here
        delivery.failed = datetime.now()
    if status == models.DELIVERY_FAILED:
        actions = invoice.get('actions') or []
        message = _last_error(actions)
        if not message and client is not None:
            message = _last_error(client.invoice_actions(delivery.uuid))
        delivery.message = message or 'Failed, no reason given'
    elif changed:
        delivery.message = ''
    delivery.save()
    return changed


def letters_enabled():
    """Reminders are sent as letters only when the address of the printing
    service is set. It has no default: a letter costs money and reaches a
    member, so the environment it goes to is always chosen on purpose."""
    return bool(settings.MAVENTA_ENABLED and settings.MAVENTA_MASS_PRINT_URL)


def letter_recipient(membership):
    """The address of a letter as the printing service is told it beside
    the PDF: the same lines that are printed. The service uses them to look
    for a digital mailbox when that is allowed; the paper letter is
    delivered by the address on the PDF."""
    from membership.models import address_lines  # here to prevent import loop

    contact = membership.billing_address_contact()
    data = recipient_address_data(membership) if contact is not None else None
    names = data['name'].splitlines() if data else []
    streets = address_lines(data['address']) if data else []
    country = finvoice.country_code(contact.country) if contact is not None else None
    if not (names and streets and data['postal_code'].strip() and data['postal_office'].strip() and country):
        raise MaventaError('Incomplete postal address: street, postal code, post office '
                           'and a recognised country are needed')
    return {
        'name': names[0],
        # The other name lines, such as c/o, belong to the address
        'address': ', '.join(names[1:] + streets),
        'post_code': data['postal_code'].strip(),
        'post_office': data['postal_office'].strip(),
        'country': country,
    }


def _upload_letter(delivery, client):
    """Gives the reminder of a delivery to the printing service as a letter.

    Safe to repeat. The service knows a letter only by its file, and a PDF
    made again is another file. So the file is stored before it is sent and
    kept if no answer comes: the next try sends the same file, and the
    service refuses it if the first try got through after all."""
    models = _models()
    bill = delivery.bill
    membership = bill.billingcycle.membership
    # No cover sheet is added, so the address has to be where the window of
    # the envelope is
    if settings.PDF_PRINT_LAYOUT != 'ipost-jys':
        raise MaventaError('PDF_PRINT_LAYOUT must be "ipost-jys" for letters sent through the operator')
    skipped = _address_too_long(membership)
    if skipped:
        raise MaventaError(skipped)
    recipient = letter_recipient(membership)

    filename = '%s.pdf' % finvoice.file_stem(bill)
    if delivery.letter_file and delivery.letter_file.storage.exists(delivery.letter_file.name):
        with delivery.letter_file.open('rb') as stored:
            content = stored.read()
    else:
        buffer = BytesIO()
        create_reminder_pdf([bill.billingcycle], buffer, payments=models.Payment)
        content = buffer.getvalue()
        delivery.letter_file.save(filename, ContentFile(content))

    digital_post = settings.MAVENTA_PRINT_DIGITAL_POST
    sender = None
    if digital_post:
        sender = {'name': settings.ORGANIZATION_NAME, 'sender_id': finvoice.own_einvoice_address()}
    note = ''
    try:
        letter_id = client.send_letter(
            filename, content, recipient,
            # Abroad only priority letters exist
            letter_class='economy' if recipient['country'] == 'FI' else 'priority',
            color=settings.MAVENTA_PRINT_COLOR, prevent_digital_post=not digital_post, sender=sender)
    except NoAnswer:
        # Received or not? The file stays for the next try.
        raise
    except MaventaError as error:
        if error.status_code != 409:
            # Refused, so the service does not have the letter: the next try
            # makes it anew, with the address and payments of that day
            delivery.letter_file.delete(save=True)
            raise
        # The service has this very file: an earlier try got through
        letter_id = ''
    if not letter_id:
        note = 'Received by the printing service; its identifier is not known, so the status is not followed'
    # What was sent is known now, and the reminder can be made again from
    # the bill: no copy of the letter is kept
    delivery.letter_file.delete(save=False)
    delivery.letter_id = letter_id
    if delivery.sent is None:
        delivery.sent = datetime.now()
    delivery.status = models.DELIVERY_PENDING
    delivery.message = note
    delivery.failed = None
    delivery.last_checked = datetime.now()
    delivery.save()


def _apply_letter_status(delivery, letter):
    """Stores what the printing service tells about a letter. Returns True
    if the status changed."""
    models = _models()
    status = {LETTER_PENDING: models.DELIVERY_PENDING, LETTER_DONE: models.DELIVERY_DELIVERED,
              LETTER_ERROR: models.DELIVERY_FAILED}.get(letter.get('status'))
    if status is None:
        raise MaventaError('Unknown letter status "%s"' % letter.get('status'))
    changed = status != delivery.status
    delivery.status = status
    # On paper or to a digital mailbox
    methods = [item.get('delivery_method') for item in letter.get('letters') or [] if item.get('delivery_method')]
    delivery.destination = (methods[0] if methods else '').upper()[:64]
    delivery.last_checked = datetime.now()
    if status != models.DELIVERY_FAILED:
        delivery.failed = None
        if changed:
            delivery.message = ''
    else:
        if delivery.failed is None:
            delivery.failed = datetime.now()
        # The service gives no reason here: it gets in touch about errors
        delivery.message = 'The printing service could not handle the letter. It tells the reason itself.'
    delivery.save()
    return changed


def _upload(delivery, client):
    """Gives the bill of a delivery to the operator. Safe to repeat: the
    operator refuses a second invoice with the same identifier, and then the
    status of the first one is read instead."""
    models = _models()
    if delivery.route == models.DELIVERY_PRINT:
        return _upload_letter(delivery, client)
    bill = delivery.bill
    membership = bill.billingcycle.membership
    stem = finvoice.file_stem(bill)

    consumer = membership.organization is None
    details = models.InvoicingDetails.objects.filter(membership=membership).first()
    if details is None:
        raise finvoice.FinvoiceError('Member %d has no invoicing details' % membership.id)
    xml = finvoice.bill_to_finvoice(bill, finvoice.CONSUMER if consumer else finvoice.BUSINESS)
    arguments = {
        # If the e-invoice can't be delivered we want to know and decide
        # ourselves: the operator must not email or print the bill
        'disabled_routes': ('email', 'print'),
        'recipient_type': 'consumer' if consumer else 'b2b',
        'recipient_eia': details.einvoice_address,
        'recipient_operator': details.einvoice_operator,
    }
    filename, content = finvoice.package(stem, xml, bill.generate_pdf())

    try:
        invoice = client.send_invoice(filename, content, delivery.uuid, **arguments)
    except MaventaError as error:
        if delivery.sent is None and error.status_code in (400, 409, 422):
            # Was an earlier try received after all? Then the operator knows
            # the identifier. If not, the refusal is the answer.
            try:
                invoice = client.invoice(delivery.uuid)
            except MaventaError:
                raise error
        else:
            raise
    if delivery.sent is None:
        delivery.sent = datetime.now()
    _apply_status(delivery, invoice, client)


def _address_too_long(membership):
    """The reason why a letter is not sent to the member, when the address
    has more lines than fit in the window of the envelope. The codes of the
    delivery company are printed right under the recipient's box, and the
    address may not be made smaller to fit."""
    overflow = recipient_address_overflow(membership)
    if overflow is None:
        return ''
    return ('Not sent: the address is too long for the window of the envelope (%d lines, room for %d)'
            % (len(overflow[0]), overflow[1]))


def _try_upload(delivery, client):
    """Uploads and records a failure on the delivery instead of raising, so
    that one bill can't stop a run. Returns True when the operator has the
    bill."""
    try:
        _upload(delivery, client or MaventaClient())
        logger.info('Bill %d given to the operator, delivery %s' % (delivery.bill_id, delivery.uuid))
        return True
    except Exception as error:
        # Whatever went wrong, the reason is kept on the delivery and the
        # next bill gets its turn
        if not isinstance(error, (MaventaError, finvoice.FinvoiceError)):
            logger.error(traceback.format_exc())
        delivery.message = str(error)[:2000] or error.__class__.__name__
        delivery.last_checked = datetime.now()
        delivery.save()
        logger.error('Bill %d not sent to the operator: %s' % (delivery.bill_id, error))
        return False


def send_bill(bill, client=None):
    """Sends a bill as an e-invoice. Returns the delivery; if sending did not
    succeed it stays waiting with the reason, and retry_unsent tries again."""
    models = _models()
    delivery = models.BillDelivery.objects.create(bill=bill, route=models.DELIVERY_EINVOICE)
    # The bill is an e-invoice from now on, also where the type of a bill is
    # shown; if it is emailed in the end, fall_back_to_email changes it back
    if bill.type != models.BILL_EINVOICE:
        bill.type = models.BILL_EINVOICE
        bill.save()
    _try_upload(delivery, client)
    return delivery


def paper_reminders_due(memberid=None):
    """The billing cycles whose paper reminder can go as a letter now, and
    those that still wait: a letter goes at the earliest
    PAPER_REMINDER_WAIT_DAYS after the latest email reminder. Returns
    (ready, waiting)."""
    models = _models()
    limit = datetime.now() - timedelta(days=settings.PAPER_REMINDER_WAIT_DAYS)
    ready, waiting = [], []
    # Never the list of one member as such: it has every billing cycle of
    # the member, paid ones too
    for cycle in models.BillingCycle.create_paper_reminder_list():
        if memberid is not None and cycle.membership_id != int(memberid):
            continue
        latest = max(bill.created for bill in cycle.bill_set.all())
        (ready if latest <= limit else waiting).append(cycle)
    return ready, waiting


def send_paper_reminders(client=None, memberid=None, dry_run=False):
    """Sends the paper reminders that are due as letters, one per billing
    cycle, and records each as a paper bill the way marking them sent by
    hand does. Returns a list of (billing cycle, delivery or None).

    A reminder whose address does not fit in the window of the envelope is
    recorded in the same way but no letter is sent, now or later: the
    member comes to the list of unpaid paper reminders like the others, and
    the delivery tells why there was no letter."""
    models = _models()
    if not letters_enabled():
        # Before anything is recorded as a paper reminder
        raise MaventaError(LETTERS_OFF)
    client = client or MaventaClient()
    results = []
    for cycle in paper_reminders_due(memberid)[0]:
        if dry_run:
            results.append((cycle, None))
            continue
        with transaction.atomic():
            bill = models.Bill(billingcycle=cycle, type=models.BILL_PAPER)
            bill.reminder_count = cycle.bill_set.count()
            bill.save()
            delivery = models.BillDelivery.objects.create(bill=bill, route=models.DELIVERY_PRINT)
        skipped = _address_too_long(cycle.membership)
        if skipped:
            delivery.status = models.DELIVERY_FAILED
            delivery.message = skipped
            delivery.save()
            logger.warning('Bill %d not sent as a letter: %s' % (bill.id, skipped))
        else:
            _try_upload(delivery, client)
        results.append((cycle, delivery))
    return results


def retry_unsent(client=None):
    """Tries again the deliveries the operator has not received. Returns
    the deliveries tried."""
    models = _models()
    client = client or MaventaClient()
    deliveries = models.BillDelivery.objects.filter(status=models.DELIVERY_NEW, sent__isnull=True)
    if not letters_enabled():
        # Letters wait until sending them is in use again
        deliveries = deliveries.exclude(route=models.DELIVERY_PRINT)
    deliveries = list(deliveries)
    for delivery in deliveries:
        bill = delivery.bill
        closed = None
        if bill.billingcycle.is_paid:
            closed = 'Not sent: paid in the meantime'
        elif bill.is_cancelled():
            closed = 'Not sent: the bill was cancelled'
        elif models.BillDelivery.objects.filter(bill=bill, created__gt=delivery.created).exists():
            # Sent again by hand under a new identifier: trying this one
            # too would give the operator the same bill twice
            closed = 'Not sent: the bill was sent again later'
        elif delivery.route == models.DELIVERY_PRINT:
            # The address was made longer while the letter waited
            closed = _address_too_long(bill.billingcycle.membership)
        if closed:
            delivery.status = models.DELIVERY_FAILED
            delivery.message = closed
            delivery.save()
            continue
        if _try_upload(delivery, client) and delivery.route == models.DELIVERY_EINVOICE:
            # The copy waited for the e-invoice to get through
            bill.send_email_copy()
    return deliveries


def update_statuses(client=None):
    """Asks the operator about deliveries that are on their way, and about
    delivered ones for some weeks, because an invoice can fail after it was
    reported delivered. Returns the deliveries whose status changed."""
    models = _models()
    client = client or MaventaClient()
    recent = datetime.now() - timedelta(days=settings.MAVENTA_STATUS_CHECK_DAYS)
    # A letter that has been printed stays printed
    deliveries = models.BillDelivery.objects.filter(sent__isnull=False).filter(
        Q(status=models.DELIVERY_PENDING) |
        Q(status=models.DELIVERY_DELIVERED, sent__gte=recent, route=models.DELIVERY_EINVOICE))
    if not letters_enabled():
        deliveries = deliveries.exclude(route=models.DELIVERY_PRINT)
    changed = []
    for delivery in deliveries:
        try:
            if delivery.route == models.DELIVERY_PRINT:
                # Without the identifier there is nothing to ask with
                if delivery.letter_id and _apply_letter_status(delivery, client.letter_status(delivery.letter_id)):
                    changed.append(delivery)
            elif _apply_status(delivery, client.invoice(delivery.uuid), client):
                changed.append(delivery)
        except MaventaError as error:
            logger.error('Status of delivery %s not read: %s' % (delivery.uuid, error))
    return changed


def failed_since(delivery):
    """When the waiting for a person started: when the operator reported
    the failure, or when the bill was made if the operator never got it."""
    return delivery.failed or delivery.created


def open_failures():
    """E-invoices that were not delivered and still need something done:
    the newest sending of an unpaid bill, not received by the operator or
    failed."""
    models = _models()
    deliveries = models.BillDelivery.objects.filter(
        route=models.DELIVERY_EINVOICE, status__in=(models.DELIVERY_NEW, models.DELIVERY_FAILED))
    result = []
    for delivery in deliveries.select_related('bill__billingcycle__membership').order_by('created'):
        bill = delivery.bill
        if bill.billingcycle.is_paid or bill.is_cancelled():
            continue
        if models.BillDelivery.objects.filter(bill=bill, created__gt=delivery.created).exists():
            continue
        result.append(delivery)
    return result


def fallback_date(delivery):
    """The day the bill is emailed if nobody gets the e-invoice through,
    or None for a member who accepts nothing but e-invoices."""
    models = _models()
    details = models.InvoicingDetails.objects.filter(membership=delivery.bill.billingcycle.membership).first()
    if details is not None and details.einvoice_only:
        return None
    return (failed_since(delivery) + timedelta(days=settings.EINVOICE_FALLBACK_DAYS)).date()


def fall_back_to_email():
    """Emails the bills whose e-invoice has been undelivered for
    EINVOICE_FALLBACK_DAYS, and pauses e-invoicing for those members: their
    bills go by email until they order the e-invoice again or an
    administrator ends the pause. The membership itself is not touched.

    The bill keeps its number, reference and amount. Its due date moves so
    that the member has the usual time to pay from the email, and reminders
    count from the new due date. Returns the deliveries replaced."""
    models = _models()
    today = datetime.now().date()
    replaced = []
    for delivery in open_failures():
        when = fallback_date(delivery)
        if when is None or when > today:
            continue
        bill = delivery.bill
        cycle = bill.billingcycle
        membership = cycle.membership
        details = models.InvoicingDetails.objects.filter(membership=membership).first()
        try:
            with transaction.atomic():
                # If a reminder has gone out since, the member already has
                # this bill by email
                if cycle.last_bill() == bill:
                    due_date = (datetime.now() + timedelta(days=membership.bill_days_to_due())).replace(
                        hour=23, minute=59, second=0, microsecond=0)
                    if due_date > bill.due_date:
                        bill.due_date = due_date
                        # The stored PDF has the old due date
                        if bill.pdf_file:
                            bill.pdf_file.delete(save=False)
                    # The member gets it by email after all
                    bill.type = models.BILL_EMAIL
                    bill.save()
                    bill.email_preface = render_to_string('membership/einvoice_fallback_note.txt', {
                        'is_organization': membership.organization is not None,
                        'billing_email': finvoice._billing_email()})
                    bill.send_as_email()
                delivery.status = models.DELIVERY_REPLACED
                delivery.save()
                if details is not None and details.channel == models.INVOICING_CHANNEL_EINVOICE:
                    details.einvoice_paused_on = today
                    details.einvoice_paused_reason = ' '.join(
                        ('Bill %d not delivered to %s: %s' % (bill.id, details.einvoice_address,
                                                              delivery.message)).replace(';', ',').split())[:255]
                    details.save()
                    record_event(membership, models.INVOICING_EVENT_PAUSED)
        except Exception as error:
            # Stays open and is tried again on the next run
            logger.error('Bill %d not emailed in place of the e-invoice: %s' % (bill.id, error))
            continue
        logger.info('Bill %d emailed in place of the e-invoice, e-invoicing paused for member %d' % (
            bill.id, membership.id))
        replaced.append(delivery)
    return replaced


# Reception notifications of consumer e-invoicing


def _notify_member(membership, template, subject):
    """Tells the member, at the address we already have, that the way of
    invoicing changed. If somebody else ordered the e-invoice with the
    member's number, this is how the member finds out."""
    try:
        to = membership.billing_email()
    except _models().BillingEmailNotFound as error:
        logger.error('No address to tell member %d about e-invoicing: %s' % (membership.id, error))
        return
    body = render_to_string(template, {'membership': membership, 'member_name': membership.name(),
                                       'billing_email': finvoice._billing_email()})
    try:
        billing_message(subject, body, [to]).send()
    except Exception as error:
        # The change itself is already stored
        logger.error('Member %d not told about e-invoicing (%s): %s' % (membership.id, subject, error))


def einvoice_person_member(number):
    """The person member an e-invoice order with this member number is
    for, or None. A pre-approved member counts too: the pre-approval email
    is where a new member is told how to order, and the first bill is made
    only after the approval."""
    models = _models()
    return models.Membership.objects.filter(
        id=number, status__in=(models.STATUS_PREAPPROVED, models.STATUS_APPROVED),
        person__isnull=False, organization__isnull=True).first()


def handle_receiver_info(message_id, content):
    """Stores one reception notification and acts on it. Each message is
    handled once; a repeated one changes nothing. Returns the stored
    notification, or None if it was already handled."""
    models = _models()
    if models.EinvoiceNotification.objects.filter(message_id=message_id).exists():
        return None
    if isinstance(content, bytes):
        try:
            text = content.decode('utf-8')
        except UnicodeDecodeError:
            text = content.decode('iso-8859-15')
    else:
        text = content
    info = finvoice.parse_receiver_info(text)

    # The member number is among the identifiers the payer gave. All of
    # them have to point to the same member, or to nobody.
    candidates = set()
    for identifier in info.identifiers:
        if identifier.isdigit() and len(identifier) <= 9:
            found = einvoice_person_member(int(identifier))
            if found is not None:
                candidates.add(found)
    membership = candidates.pop() if len(candidates) == 1 else None

    notification = models.EinvoiceNotification(
        message_id=message_id, action=info.action, payer_name=info.payer_name[:128],
        identifier=info.identifier[:64], einvoice_address=info.address[:35],
        einvoice_operator=info.operator[:35], content=text, membership=membership,
        direct_payment=info.service_code != '00')

    with transaction.atomic():
        if membership is None:
            notification.state = models.NOTIFICATION_UNMATCHED
        elif info.action == 'DELETE':
            notification.state = models.NOTIFICATION_ENDED
            details = models.InvoicingDetails.objects.filter(membership=membership).first()
            # Only if it ends the agreement we have: an old address being
            # closed must not end a newer one
            if (details is not None and details.channel == models.INVOICING_CHANNEL_EINVOICE
                    and details.einvoice_address == info.address):
                details.channel = models.INVOICING_CHANNEL_EMAIL
                details.einvoice_address = ''
                details.einvoice_operator = ''
                details.einvoice_only = False
                details.email_copy = False
                details.cancelled_on = datetime.now().date()
                details.save()
                record_event(membership, models.INVOICING_EVENT_ENDED)
        elif not (info.address and info.operator) or info.service_code != '00':
            # No address to send to, or the payer asked for direct payment,
            # which we do not offer
            notification.state = models.NOTIFICATION_WAITING
        elif (settings.MAVENTA_PAYMENT_INSTRUCTION_ID
              and info.payment_instruction_id != settings.MAVENTA_PAYMENT_INSTRUCTION_ID):
            # Ordered for another payment reason than the one our e-invoices
            # carry: the bank would reject them, so a person has to look
            notification.state = models.NOTIFICATION_WAITING
        elif not finvoice.names_match(info.payer_name, membership.person):
            notification.state = models.NOTIFICATION_WAITING
        elif notification.held_by_trial():
            # E-invoicing is tried out with chosen members: an order of
            # anybody else is not lost, a person decides on it
            notification.state = models.NOTIFICATION_WAITING
        else:
            try:
                with transaction.atomic():
                    accept_notification(notification, save=False)
                notification.state = models.NOTIFICATION_MATCHED
            except ValidationError as error:
                # The bank gave an address we can not store as it is: kept
                # for a person to look at, not taken into use
                logger.error('Reception notification %s has details that are not valid: %s' % (message_id, error))
                notification.state = models.NOTIFICATION_WAITING
        notification.save()

    if notification.state == models.NOTIFICATION_MATCHED:
        _notify_member(membership, 'membership/einvoice_ordered_mail.txt', ORDERED_SUBJECT)
    return notification


def record_event(membership, event):
    _models().InvoicingEvent.objects.create(membership=membership, event=event)


def accept_notification(notification, save=True, event=None):
    """Takes the e-invoice address of a notification into use for the
    member: bills go to the online bank from now on."""
    models = _models()
    record_event(notification.membership, event or models.INVOICING_EVENT_ORDERED)
    details, created = models.InvoicingDetails.objects.get_or_create(membership=notification.membership)
    details.channel = models.INVOICING_CHANNEL_EINVOICE
    details.einvoice_address = notification.einvoice_address
    details.einvoice_operator = notification.einvoice_operator
    details.active_since = datetime.now().date()
    details.cancelled_on = None
    # The member ordered again: a pause after a failed e-invoice ends
    details.einvoice_paused_on = None
    details.einvoice_paused_reason = ''
    details.full_clean()
    details.save()
    if save:
        notification.save()


ORDERED_SUBJECT = 'Kapsin jäsenmaksulle on tilattu e-lasku'


def approve_notification(notification, user, comment):
    """An administrator takes a waiting notification into use although the
    name did not match, for example when a parent pays. The reason has to
    be written down. The member is told like after a matching name."""
    models = _models()
    from membership.utils import log_change  # here to prevent import loop
    comment = ' '.join((comment or '').split())
    if not comment:
        raise ValueError('A comment is required')
    if notification.direct_payment:
        raise ValueError('Direct payment is not offered: this notification can only be dismissed')
    if not notification.can_be_approved():
        raise ValueError('This notification can not be approved')
    try:
        with transaction.atomic():
            notification.state = models.NOTIFICATION_APPROVED
            notification.comment = comment[:255]
            accept_notification(notification, event=models.INVOICING_EVENT_APPROVED)
            log_change(notification, user, change_message='Approved: %s' % comment)
            log_change(notification.membership.invoicing_details, user,
                       change_message='E-invoicing started from a reception notification: %s' % comment)
    except ValidationError as error:
        notification.refresh_from_db()
        raise ValueError('The details of this notification can not be taken into use: %s'
                         % ' '.join(error.messages))
    _notify_member(notification.membership, 'membership/einvoice_ordered_mail.txt', ORDERED_SUBJECT)


def dismiss_notification(notification, user, comment=''):
    """Marks a waiting notification as looked at: nothing changes for the
    member. It is removed when its time comes."""
    models = _models()
    from membership.utils import log_change  # here to prevent import loop
    if not notification.is_open():
        raise ValueError('This notification is not waiting')
    notification.state = models.NOTIFICATION_DISMISSED
    notification.comment = ' '.join((comment or '').split())[:255]
    notification.save()
    log_change(notification, user, change_message='Dismissed. %s' % notification.comment)


def notification_in_use(notification):
    """True for the accepted notification whose e-invoice address the
    member's bills go to now."""
    models = _models()
    if notification.state not in (models.NOTIFICATION_MATCHED, models.NOTIFICATION_APPROVED):
        return False
    if notification.membership_id is None or not notification.einvoice_address:
        return False
    details = models.InvoicingDetails.objects.filter(membership_id=notification.membership_id).first()
    if (details is None or details.channel != models.INVOICING_CHANNEL_EINVOICE
            or details.einvoice_address != notification.einvoice_address):
        return False
    newest = models.EinvoiceNotification.objects.filter(
        membership_id=notification.membership_id, einvoice_address=notification.einvoice_address,
        state__in=(models.NOTIFICATION_MATCHED, models.NOTIFICATION_APPROVED)).order_by('-received', '-id').first()
    return newest is not None and newest.id == notification.id


def remove_old_notifications():
    """Keeps no more of the reception notifications than is needed.

    - One that did not start e-invoicing (waiting, no such member,
      dismissed, ended) is removed when its time has passed.
    - An accepted one is the record of the agreement. While its address is
      in use it is kept whole. After that the payer's name, the address and
      the message are emptied, and the row stays to show that the member
      had an agreement.
    - Everything about a deleted member is removed.

    Returns (removed, emptied)."""
    models = _models()
    accepted = (models.NOTIFICATION_MATCHED, models.NOTIFICATION_APPROVED)
    notifications = models.EinvoiceNotification.objects
    old = notifications.filter(remove_after__lt=datetime.now().date()).exclude(state__in=accepted)
    gone = notifications.filter(Q(membership__status=models.STATUS_DELETED) |
                                Q(membership__isnull=True, state__in=accepted))
    removed = old.count() + gone.exclude(id__in=old.values('id')).count()
    old.delete()
    gone.delete()
    emptied = 0
    for notification in notifications.filter(state__in=accepted):
        if notification.has_payer_details() and not notification_in_use(notification):
            notification.payer_name = ''
            notification.einvoice_address = ''
            notification.einvoice_operator = ''
            notification.content = ''
            notification.save()
            emptied += 1
    if removed or emptied:
        logger.info('Reception notifications: %d removed, %d emptied' % (removed, emptied))
    return removed, emptied


# Paper reminders


def payments_are_fresh():
    """Paper reminders cost money and annoy somebody who has paid, so they
    are sent only when payments have been imported lately. Returns
    (fresh, day of the latest payment or None)."""
    latest = _models().Payment.latest_payment_date()
    if latest is None:
        return False, None
    limit = datetime.now() - timedelta(days=settings.PAPER_REMINDER_PAYMENT_MAX_AGE_DAYS)
    return latest >= limit, latest


# Telling members that the e-invoice exists


def next_bill_date(cycle):
    """makebills makes the next bill on the first run of the month in which
    the billing cycle ends."""
    return cycle.end.date().replace(day=1)


def einvoice_offer_candidates():
    """Person members whose next bill comes within EINVOICE_OFFER_DAYS, who
    are invoiced by email and have not been told about the e-invoice.

    Only approved members: never somebody whose dissociation is requested
    (also when it waits for the end of the paid period) or done."""
    models = _models()
    if not (settings.EINVOICE_ORDERING_OPEN and settings.EINVOICE_OFFER_DAYS > 0):
        return []
    today = datetime.now().date()
    result = []
    members = models.Membership.objects.filter(
        status=models.STATUS_APPROVED, person__isnull=False, organization__isnull=True, id__gt=0)
    for membership in members.select_related('person'):
        # Checked here too, so that the rule does not rest on the query alone
        if not membership.can_order_einvoice():
            continue
        cycle = membership.billingcycle_set.order_by('-end').first()
        if cycle is None or cycle.sum <= 0:
            continue
        bill_date = next_bill_date(cycle)
        if not (bill_date - timedelta(days=settings.EINVOICE_OFFER_DAYS) <= today < bill_date):
            continue
        details = models.InvoicingDetails.objects.filter(membership=membership).first()
        if details is not None and (details.einvoice_offer_sent
                                    or details.channel == models.INVOICING_CHANNEL_EINVOICE):
            continue
        result.append(membership)
    return result


def send_einvoice_offers(dry_run=False):
    """Emails each candidate once. Returns the members told (or who would
    be told)."""
    models = _models()
    told = []
    for membership in einvoice_offer_candidates():
        if dry_run:
            told.append(membership)
            continue
        try:
            to = membership.billing_email()
        except models.BillingEmailNotFound:
            continue
        body = render_to_string('membership/einvoice_offer_mail.txt', {
            'membership': membership, 'member_name': membership.name(),
            'billing_email': finvoice._billing_email()})
        with transaction.atomic():
            details, created = models.InvoicingDetails.objects.get_or_create(membership=membership)
            details.einvoice_offer_sent = datetime.now().date()
            details.save()
            billing_message('Kapsin jäsenmaksun saa nyt e-laskuna', body, [to]).send()
        told.append(membership)
    return told


def import_notifications(client=None, days=7):
    """Fetches the reception notifications of the last days and handles the
    new ones. A message is removed from the operator only after it is stored
    here. Returns the notifications stored on this run."""
    client = client or MaventaClient()
    end = datetime.now() + timedelta(days=1)
    start = end - timedelta(days=days + 1)
    # In the order the payers made them: a change of bank comes as an
    # ending and a new order, and the newest has to be handled last
    messages = []
    for message_id in client.receiver_info_ids(start, end):
        message_id = str(message_id)
        try:
            content = client.receiver_info(message_id)
            timestamp = finvoice.parse_receiver_info(content).timestamp
        except (MaventaError, finvoice.FinvoiceError) as error:
            logger.error('Reception notification %s not read: %s' % (message_id, error))
            continue
        messages.append((timestamp, len(messages), message_id, content))
    stored = []
    for timestamp, position, message_id, content in sorted(messages):
        try:
            notification = handle_receiver_info(message_id, content)
        except Exception as error:
            # One message must not stop the others, nor the rest of the
            # daily run. It stays at the operator and is tried again.
            if not isinstance(error, (MaventaError, finvoice.FinvoiceError)):
                logger.error(traceback.format_exc())
            logger.error('Reception notification %s not handled: %s' % (message_id, error))
            continue
        if notification is not None:
            stored.append(notification)
        try:
            client.delete_receiver_info(message_id)
        except MaventaError as error:
            logger.error('Reception notification %s not removed from the operator: %s' % (message_id, error))
    return stored
