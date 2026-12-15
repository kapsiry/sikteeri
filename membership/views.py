# -*- coding: utf-8 -*-

import logging
import json
from django.conf import settings
import traceback
from datetime import datetime

from django.template.loader import render_to_string
from django.db.models import Q
from django.db.models.aggregates import Sum

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.mail import send_mail
from django.db import transaction
from django.forms import ChoiceField, ModelForm, Form, EmailField, BooleanField, RadioSelect
from django.forms import ModelChoiceField, CharField, Textarea, HiddenInput, FileField
from django.forms.models import model_to_dict
from django.http import HttpResponse, HttpResponseForbidden, HttpResponseServerError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST
from django.views.generic.list import ListView
from services.models import Alias, Service, ServiceType

from membership.templatetags.sorturl import lookup_sort
from membership.decorators import trusted_host_required
from membership.forms import PersonApplicationForm, OrganizationApplicationForm, ContactForm, \
    InvoicingDetailsForm, SupportingOrganizationApplicationForm, SupportingPersonApplicationForm
from membership.utils import log_change, serializable_membership_info, admtool_membership_details, \
    get_client_ip, bake_log_entries
from membership.public_memberlist import public_memberlist_data
from membership.unpaid_members import unpaid_members_data, members_to_lock
from membership.billing.payments import process_op_csv, process_procountor_csv
from membership.billing.pdf_utils import get_bill_preview_pdf
from membership.models import Contact, Membership, MEMBER_TYPES_DICT, Bill, BillingCycle, Payment, \
    MembershipAlreadyStatus, MembershipOperationError, STATUS_DIS_REQUESTED, InvoicingDetails, \
    INVOICING_CHANNEL_EMAIL, INVOICING_CHANNEL_EINVOICE
from services.views import check_alias_availability, validate_alias

logger = logging.getLogger("membership.views")

ENTRIES_PER_PAGE = settings.ENTRIES_PER_PAGE

# Class based views


class SortListView(ListView):
    """ListView with search query parameter"""
    search_query = ''
    sort = None
    header = ''
    disable_duplicates_header = ''

    def get_context_data(self, **kwargs):
        context = super(SortListView, self).get_context_data(**kwargs)
        context['querystring'] = self.request.GET
        context['header'] = self.header
        context['disable_duplicates_header'] = self.disable_duplicates_header
        return context

    def get_queryset(self):
        qs = super(SortListView, self).get_queryset()
        ordering = lookup_sort(self.request.GET.get('sort'))
        if ordering is not None:
            return qs.order_by(ordering)
        else:
            return qs


# Public access
def new_application(request, template_name='membership/choose_membership_type.html'):
    return render(request, template_name, {})


# Public access
def person_application(request, template_name='membership/new_person_application.html'):
    if settings.MAINTENANCE_MESSAGE is not None:
        return redirect('frontpage')
    chosen_email_forward = None
    if request.method != 'POST':
        application_form = PersonApplicationForm()
    elif request.method == 'POST':
        application_form = PersonApplicationForm(request.POST)

        if not application_form.is_valid():
            try:
                chosen_email_forward = application_form.fields['email_forward'].clean(application_form.data['email_forward'])
            except:
                pass
        else:
            f = application_form.cleaned_data
            with transaction.atomic():
                # Separate a contact dict from the other fields
                contact_dict = {}
                for k, v in list(f.items()):
                    if k not in ['nationality', 'municipality',
                                 'email_forward',
                                 'unix_login', 'extra_info',
                                 'mysql_database', 'postgresql_database',
                                 'login_vhost',
                                 'birth_year']:
                        contact_dict[k] = v

                person = Contact(**contact_dict)
                person.save()
                if (datetime.now().year - int(f['birth_year'])) < 21:
                    membership_type = 'J'
                else:
                    membership_type = 'P'
                membership = Membership(type=membership_type, status='N',
                                        person=person,
                                        nationality=f['nationality'],
                                        municipality=f['municipality'],
                                        birth_year=f['birth_year'],
                                        extra_info=f['extra_info'])
                membership.save()

                # Service handling
                services = []

                login_alias = Alias(owner=membership, name=f['unix_login'], account=True)
                login_alias.save()
                unix_account_service = Service(servicetype=ServiceType.objects.get(servicetype='UNIX account'),
                                               alias=login_alias, owner=membership, data=f['unix_login'])
                unix_account_service.save()
                services.append(unix_account_service)

                if f['email_forward'] != 'no' and f['email_forward'] != f['unix_login']:
                    forward_alias = Alias(owner=membership, name=f['email_forward'])
                    forward_alias.save()
                    forward_alias_service = Service(servicetype=ServiceType.objects.get(servicetype='Email alias'),
                                                    alias=forward_alias, owner=membership, data=f['unix_login'])
                    forward_alias_service.save()
                    services.append(forward_alias_service)

                if f['mysql_database'] == True:
                    mysql_service = Service(servicetype=ServiceType.objects.get(servicetype='MySQL database'),
                                            alias=login_alias, owner=membership, data=f['unix_login'].replace('-', '_'))
                    mysql_service.save()
                    services.append(mysql_service)
                if f['postgresql_database'] == True:
                    postgresql_service = Service(servicetype=ServiceType.objects.get(servicetype='PostgreSQL database'),
                                                 alias=login_alias, owner=membership, data=f['unix_login'])
                    postgresql_service.save()
                    services.append(postgresql_service)
                if f['login_vhost'] == True:
                    login_vhost_service = Service(servicetype=ServiceType.objects.get(servicetype='WWW vhost'),
                                                  alias=login_alias, owner=membership, data=f['unix_login'])
                    login_vhost_service.save()
                    services.append(login_vhost_service)

                logger.debug("Attempting to save with the following services: %s." % ", ".join((str(service) for service in services)))
                # End of services

                logger.info("New application {person} from {ip}:.".format(person=person, ip=get_client_ip(request)))
                send_mail(_('Membership application received'),
                          render_to_string('membership/application_confirmation.txt',
                                           { 'membership': membership,
                                             'membership_type': MEMBER_TYPES_DICT[membership.type],
                                             'person': membership.person,
                                             'billing_contact': membership.billing_contact,
                                             'tech_contact': membership.tech_contact,
                                             'ip': get_client_ip(request),
                                             'services': services}),
                          settings.FROM_EMAIL,
                          [membership.email_to()], fail_silently=False)
                return redirect('new_person_application_success')

    return render(request, template_name, {
        "form": application_form,
        "chosen_email_forward": chosen_email_forward,
        "title": _("Person member application")})


# Session keys of the earlier five-step form, removed when an application is saved
OLD_ORGANIZATION_APPLICATION_SESSION_KEYS = ['membership', 'organization', 'billing_contact', 'tech_contact',
                                             'services']

# The application forms that work as one page and a confirmation page. The
# key is also the session key and the first part of the URL names.
APPLICATION_KINDS = {
    'organization': {
        'form': OrganizationApplicationForm,
        'member_type': 'O',
        'title': _('Organization application'),
        'heading': _("Organization member's application form"),
        # The rules (3 §): an organization member is a non-profit entity with legal capacity
        'intro': _('This is the membership application form for non-profit organizations with legal '
                   'capacity, such as registered associations. A company can apply for supporting '
                   'membership.'),
    },
    'supporting_organization': {
        'form': SupportingOrganizationApplicationForm,
        'member_type': 'S',
        'title': _('Supporting member application'),
        'heading': _("Supporting member's application form for organizations"),
        'intro': _('This is the supporting membership application form for associations, companies and '
                   'other organizations. A supporting member supports the association and gets no user '
                   'account or services.'),
    },
    'supporting_person': {
        'form': SupportingPersonApplicationForm,
        'member_type': 'S',
        'title': _('Supporting member application'),
        'heading': _("Supporting member's application form for persons"),
        'intro': _('This is the supporting membership application form for private persons. A supporting '
                   'member supports the association and gets no user account or services.'),
    },
}


# Public access
def organization_application(request, kind='organization',
                             template_name='membership/new_organization_application.html'):
    """The whole application on one page. Valid data goes to the session
    and the applicant to the confirmation page; nothing is saved yet."""
    if settings.MAINTENANCE_MESSAGE is not None:
        return redirect('frontpage')
    config = APPLICATION_KINDS[kind]
    if request.method == 'POST':
        form = config['form'](request.POST)
        if form.is_valid():
            request.session.set_expiry(0)  # make this expire when the browser exits
            request.session[kind + '_application'] = form.cleaned_data
            return redirect(kind + '_application_review')
    else:
        # Coming back from the confirmation page to change something
        form = config['form'](initial=request.session.get(kind + '_application'))
    return render(request, template_name,
                  {"form": form, "title": config['title'], "heading": config['heading'],
                   "intro": config['intro']})


def _application_from_session(request, kind):
    """The application waiting in the session as a validated form, or None"""
    data = request.session.get(kind + '_application')
    if data is None:
        messages.error(request, _("Required data missing. Maybe attempted to submit application twice?"))
        return None
    form = APPLICATION_KINDS[kind]['form'](data)
    if not form.is_valid():
        # For example the login was taken by someone else in the meantime
        messages.error(request, _("Please check the application."))
        return None
    return form


# Public access
def organization_application_review(request, kind='organization',
                                    template_name='membership/new_organization_application_review.html'):
    """Read-only confirmation page"""
    form = _application_from_session(request, kind)
    if form is None:
        return redirect(kind + '_application')
    warnings = form.warnings() if hasattr(form, 'warnings') else []
    return render(request, template_name,
                  {"sections": form.review_sections(), "warnings": warnings,
                   "form_url_name": kind + '_application', "save_url_name": kind + '_application_save',
                   "title": '{title} - {part}'.format(title=APPLICATION_KINDS[kind]['title'], part=_('Review'))})


def _save_organization(f, member_type):
    """Save an organization's application. Returns the membership, the
    invoicing details and the services that were asked for."""
    address = {'street_address': f['street_address'], 'postal_code': f['postal_code'],
               'post_office': f['post_office'], 'country': f['country']}

    organization = Contact(organization_name=f['organization_name'], email=f['email'], sms=f['sms'],
                           **address)
    organization.save()
    membership = Membership(type=member_type, status='N', organization=organization,
                            nationality=str(_('Finnish nationality')),
                            municipality=f['municipality'],
                            extra_info=f['extra_info'],
                            organization_registration_number=f['organization_registration_number'])

    # Bills go to the billing contact when there is one, so it is made
    # only when the invoicing e-mail or address differs from the organization's own.
    # The organization's address is not copied to it: an empty address means
    # the organization's own, so a change of address is made in one place.
    has_billing_address = bool(f['billing_street_address'])
    if has_billing_address or f['billing_email'].lower() != f['email'].lower():
        billing_address = {}
        if has_billing_address:
            billing_address = {'street_address': f['billing_street_address'],
                               'postal_code': f['billing_postal_code'],
                               'post_office': f['billing_post_office'],
                               'country': f['country']}
        billing_contact = Contact(organization_name=f['organization_name'], email=f['billing_email'],
                                  sms=f['sms'], **billing_address)
        billing_contact.save()
        membership.billing_contact = billing_contact

    if f.get('tech_name'):
        first_name, __, last_name = f['tech_name'].partition(' ')
        tech_contact = Contact(first_name=first_name, last_name=last_name, email=f['tech_email'])
        tech_contact.save()
        membership.tech_contact = tech_contact

    membership.save()

    invoicing_details = InvoicingDetails(
        membership=membership,
        channel=INVOICING_CHANNEL_EINVOICE if f['einvoice_address'] else INVOICING_CHANNEL_EMAIL,
        einvoice_address=f['einvoice_address'], einvoice_operator=f['einvoice_operator'],
        buyer_reference=f['buyer_reference'], order_number=f['order_number'],
        accounting_reference=f['accounting_reference'], agreement_number=f['agreement_number'],
        contact_person=f['contact_person'])
    invoicing_details.full_clean()
    invoicing_details.save()

    services = []
    if f.get('unix_login'):
        login_alias = Alias(owner=membership, name=f['unix_login'], account=True)
        login_alias.save()
        wanted = [('UNIX account', f['unix_login'])]
        if f['mysql_database']:
            wanted.append(('MySQL database', f['unix_login'].replace('-', '_')))
        if f['postgresql_database']:
            wanted.append(('PostgreSQL database', f['unix_login']))
        if f['login_vhost']:
            wanted.append(('WWW vhost', f['unix_login']))
        for servicetype, data in wanted:
            service = Service(servicetype=ServiceType.objects.get(servicetype=servicetype),
                              alias=login_alias, owner=membership, data=data)
            service.save()
            services.append(service)
    return membership, invoicing_details, services


def _save_supporting_person(f):
    """Save a person's supporting membership application"""
    person = Contact(first_name=f['first_name'], given_names=f['given_names'], last_name=f['last_name'],
                     street_address=f['street_address'], postal_code=f['postal_code'],
                     post_office=f['post_office'], country=f['country'], email=f['email'],
                     phone=f['sms'], sms=f['sms'])
    person.save()
    membership = Membership(type='S', status='N', person=person, nationality=f['nationality'],
                            municipality=f['municipality'], extra_info=f['extra_info'])
    membership.save()
    return membership


# Public access
def organization_application_save(request, kind='organization'):
    if request.method != 'POST':
        return redirect(kind + '_application_review')
    form = _application_from_session(request, kind)
    if form is None:
        return redirect(kind + '_application')
    f = form.cleaned_data

    with transaction.atomic():
        invoicing_details, services = None, []
        if kind == 'supporting_person':
            membership = _save_supporting_person(f)
        else:
            membership, invoicing_details, services = _save_organization(
                f, APPLICATION_KINDS[kind]['member_type'])

        send_mail(_('Membership application received'),
                  render_to_string('membership/application_confirmation.txt',
                                   {'membership': membership,
                                    'membership_type': MEMBER_TYPES_DICT[membership.type],
                                    'organization': membership.organization,
                                    'billing_contact': membership.billing_contact,
                                    'tech_contact': membership.tech_contact,
                                    'invoicing_details': invoicing_details,
                                    'billing_email': f.get('billing_email'),
                                    'ip': get_client_ip(request),
                                    'services': services}),
                  settings.FROM_EMAIL,
                  [membership.email_to()], fail_silently=False)

        logger.info("New application {applicant} from {ip}:.".format(applicant=membership.primary_contact(),
                                                                     ip=get_client_ip(request)))
        for key in [kind + '_application'] + OLD_ORGANIZATION_APPLICATION_SESSION_KEYS:
            if key in request.session:
                del request.session[key]
        return redirect(kind + '_application_success')


@permission_required('membership.manage_members')
def contact_add(request, contact_type, memberid, template_name='membership/entity_edit.html'):
    membership = get_object_or_404(Membership, id=memberid)
    forms = ['billing_contact', 'tech_contact']

    if contact_type not in forms:
        return HttpResponseForbidden("Access denied")

    if contact_type == 'billing_contact' and membership.billing_contact:
        return redirect('contact_edit',membership.billing_contact.id)
    elif contact_type == 'tech_contact' and membership.tech_contact:
        return redirect('contact_edit',membership.tech_contact.id)

    if request.method == 'POST':
        form = ContactForm(request.POST)
        if form.is_valid():
            contact = Contact(**form.cleaned_data)
            contact.save()
            if contact_type == 'billing_contact':
                membership.billing_contact = contact
            elif contact_type == 'tech_contact':
                membership.tech_contact = contact
            membership.save()
            messages.success(request,
                             _("Added contact %s.") % contact)
            return redirect('contact_edit', contact.id)
        else:
            messages.error(request,
                           _("New contact not saved."))
    else:
        form = ContactForm()
    return render(request, template_name, {"form": form, 'memberid': memberid})


@permission_required('membership.manage_members')
def contact_remove(request, contact_type, memberid, template_name='membership/contact_remove.html'):
    """Remove the billing or the technical contact of a member, after a
    confirmation. The member's own contact can't be removed this way. Bills
    then go to the member's own contact, which is the normal fallback."""
    membership = get_object_or_404(Membership, id=memberid)
    if contact_type not in ('billing_contact', 'tech_contact'):
        return HttpResponseForbidden("Access denied")
    contact = getattr(membership, contact_type)
    if contact is None:
        return redirect('membership_edit', membership.id)

    if request.method == 'POST':
        with transaction.atomic():
            before = model_to_dict(membership)
            description = str(contact) or '#%d' % contact.id
            setattr(membership, contact_type, None)
            membership.save()
            log_change(membership, request.user, before, model_to_dict(membership))
            contact.delete_if_no_references(request.user)
        messages.success(request, _("Removed contact %s.") % description)
        return redirect('membership_edit', membership.id)
    return render(request, template_name, {'membership': membership, 'contact': contact,
                                           'contact_type': contact_type})


@permission_required('membership.read_members')
def contact_edit(request, id, template_name='membership/entity_edit.html'):
    contact = get_object_or_404(Contact, id=id)

    before = model_to_dict(contact)  # Otherwise save() (or valid?) will change the dict, needs to be here
    if request.method == 'POST':
        if not request.user.has_perm('membership.manage_members'):
            messages.error(request, _("You are not authorized to modify memberships."))
            return redirect('contact_edit', id)

        form = ContactForm(request.POST, instance=contact)

        if form.is_valid():
            form.save()
            after = model_to_dict(contact)
            log_change(contact, request.user, before, after)
            messages.success(request, _("Changes to contact %s saved.") % contact)
            return redirect('contact_edit', id) # form stays as POST otherwise if someone refreshes
        else:
            messages.error(request, _("Changes to contact %s not saved.") % contact)
    else:
        form = ContactForm(instance=contact)
    logentries = bake_log_entries(contact.logs.all())
    # The example bill is offered when this is the contact the member's bills use
    memberid = contact.find_memberid()
    bill_preview_member = None
    paper_address_warning = address_check_url = None
    if memberid is not None:
        member = Membership.objects.get(id=memberid)
        if contact in (member.get_billing_contact(), member.billing_address_contact()):
            bill_preview_member = member
        if _in_bill_address(contact, member):
            paper_address_warning = member.paper_address_warning()
            address_check_url = reverse('contact_address_check', args=[contact.id])
    return render(request, template_name, {'form': form, 'contact': contact,
                  'logentries': logentries, 'memberid': memberid,
                  'bill_preview_member': bill_preview_member,
                  'paper_address_warning': paper_address_warning,
                  'address_check_url': address_check_url})


BILL_ADDRESS_CONTACTS = ('person', 'organization', 'billing_contact')


def _in_bill_address(contact, member):
    """Is the contact one whose name or address is printed on the member's bills?"""
    return contact.id in [getattr(member, name + '_id') for name in BILL_ADDRESS_CONTACTS]


@require_POST
@permission_required('membership.read_members')
def contact_address_check(request, id):
    """The warning about an address too long for a paper bill, for the values
    in the contact form as they are now. Nothing is saved: the page asks
    this while the address is being typed."""
    contact = get_object_or_404(Contact, id=id)
    memberid = contact.find_memberid()
    warning = None
    form = ContactForm(request.POST, instance=contact)
    # Validating the form puts its values to the contact object, but not to the database
    if memberid is not None and form.is_valid():
        member = Membership.objects.get(id=memberid)
        if _in_bill_address(contact, member):
            for name in BILL_ADDRESS_CONTACTS:
                if getattr(member, name + '_id') == contact.id:
                    setattr(member, name, contact)
            warning = member.paper_address_warning()
    return render(request, 'membership/paper_address_warning.html', {'warning': warning})


@permission_required('membership.read_members')
def invoicing_details_edit(request, id, template_name='membership/invoicing_details_edit.html'):
    """Show and edit how a member is invoiced. The details are created on first save."""
    membership = get_object_or_404(Membership, id=id)
    details = InvoicingDetails.objects.filter(membership=membership).first()
    is_new = details is None
    if is_new:
        details = InvoicingDetails(membership=membership)

    before = model_to_dict(details)
    if request.method == 'POST':
        if not request.user.has_perm('membership.manage_members'):
            messages.error(request, _("You are not authorized to modify memberships."))
            return redirect('invoicing_details_edit', id)

        form = InvoicingDetailsForm(request.POST, instance=details)
        if form.is_valid():
            form.save()
            if is_new:
                log_change(details, request.user, change_message="Invoicing details added")
            else:
                log_change(details, request.user, before, model_to_dict(details))
            from membership.billing import maventa
            from membership.models import INVOICING_EVENT_CHANGED, INVOICING_EVENT_RESUMED
            if before['channel'] != details.channel:
                maventa.record_event(membership, INVOICING_EVENT_CHANGED)
            if before.get('einvoice_paused_on') and not details.einvoice_paused_on:
                maventa.record_event(membership, INVOICING_EVENT_RESUMED)
            messages.success(request, _("Invoicing details saved."))
            return redirect('invoicing_details_edit', id)
        else:
            messages.error(request, _("Invoicing details not saved."))
    else:
        form = InvoicingDetailsForm(instance=details)
    logentries = [] if is_new else bake_log_entries(details.logs.all())
    from membership.models import BillDelivery, EinvoiceNotification
    return render(request, template_name, {
        'form': form, 'membership': membership, 'details': details, 'is_new': is_new, 'logentries': logentries,
        # Shown beside the fields every time the page is opened, not only right after saving
        'warnings': [] if is_new else InvoicingDetails.objects.get(pk=details.pk).warnings(),
        'operator_off': (not settings.MAVENTA_ENABLED and not is_new
                         and InvoicingDetails.objects.filter(pk=details.pk, channel='I').exists()),
        'notifications': EinvoiceNotification.objects.filter(membership=membership),
        'deliveries': BillDelivery.objects.filter(bill__billingcycle__membership=membership)[:20]})


@permission_required('membership.read_members')
def bill_preview_pdf(request, id):
    """An example bill as PDF, as it would look with the member's details now.
    Nothing is saved or sent."""
    membership = get_object_or_404(Membership, id=id)
    try:
        content = get_bill_preview_pdf(membership)
    except Exception:
        logger.exception("Failed to generate a preview bill for member %s" % membership.id)
        return HttpResponseServerError("Failed to generate pdf", content_type='text/plain')
    response = HttpResponse(content, content_type='application/pdf')
    response['Content-Disposition'] = 'inline; filename=bill_preview_%s.pdf' % membership.id
    return response


@permission_required('membership.manage_bills')
def bill_edit(request, id, template_name='membership/entity_edit.html'):
    bill = get_object_or_404(Bill, id=id)

    class Form(ModelForm):
        class Meta:
            model = Bill
            exclude = ('billingcycle', 'reminder_count', 'pdf_file')

        def __init__(self, *args, **kwargs):
            super(Form, self).__init__(*args, **kwargs)
            instance = getattr(self, 'instance', None)
            if instance and instance.pk:
                self.fields['type'].widget.attrs['readonly'] = True

        def clean_type(self):
            instance = getattr(self, 'instance', None)
            if instance and instance.pk:
                return instance.type
            else:
                return self.cleaned_data['type']

    before = model_to_dict(bill) # Otherwise save() (or valid?) will change the dict, needs to be here
    if request.method == 'POST':
        form = Form(request.POST, instance=bill)
        if form.is_valid():
            form.save()
            after = model_to_dict(bill)
            log_change(bill, request.user, before, after)
            messages.success(request, _("Changes to bill %s saved.") % bill)
            return redirect('bill_edit', id) # form stays as POST otherwise if someone refreshes
        else:
            messages.error(request, _("Changes to bill %s not saved.") % bill)
    else:
        form = Form(instance=bill)
    logentries = bake_log_entries(bill.logs.all())
    return render(request, template_name, {'form': form, 'bill': bill,
                  'logentries': logentries,'memberid': bill.billingcycle.membership.id})


@permission_required('membership.read_bills')
def bill_pdf(request, bill_id):
    output_messages = []

    bill = get_object_or_404(Bill, id=bill_id)
    try:
        pdf = bill.generate_pdf()
        if pdf:
            response = HttpResponse(pdf, content_type='application/pdf')
            response['Content-Disposition'] = 'inline; filename=bill_%s.pdf' % bill.id
            return response
    except Exception as e:
        logger.exception("Failed to generate pdf for bill %s" % bill.id)
    response = HttpResponseServerError("Failed to generate pdf", content_type='plain/text', )
    return response


@permission_required('membership.manage_bills')
def billingcycle_connect_payment(request, id, template_name='membership/billingcycle_connect_payment.html'):
    billingcycle = get_object_or_404(BillingCycle, id=id)

    class SpeciallyLabeledModelChoiceField(ModelChoiceField):
        def label_from_instance(self, obj):
            return "%s, %s, %s, %s" % (obj.payer_name, obj.reference_number, obj.amount, obj.payment_day)

    class PaymentForm(Form):
        qs = Payment.objects.filter(billingcycle__exact=None, ignore=False).order_by("payer_name")
        payment = SpeciallyLabeledModelChoiceField(queryset=qs,
                                                   empty_label=_("None chosen"), required=True)

    if request.method == 'POST':
        form = PaymentForm(request.POST)
        if form.is_valid():
            f = form.cleaned_data
            payment = f['payment']
            before = model_to_dict(payment)
            oldcycle = payment.billingcycle
            if oldcycle:
                oldcycle_before = model_to_dict(oldcycle)
                payment.detach_from_cycle(user=request.user)
                oldcycle_after = model_to_dict(oldcycle)
                log_change(oldcycle, request.user, oldcycle_before, oldcycle_after)

            newcycle = billingcycle
            newcycle_before = model_to_dict(newcycle)
            payment.attach_to_cycle(newcycle)
            newcycle_after = model_to_dict(newcycle)
            after = model_to_dict(payment)
            log_change(payment, request.user, before, after)
            log_change(newcycle, request.user, newcycle_before, newcycle_after)
            messages.success(request, _("Changes to payment %s saved.") % payment)
            return redirect('billingcycle_edit', id)
        else:
            messages.error(request, _("Changes to BillingCycle %s not saved.") % billingcycle)
    else:
        form =  PaymentForm()
    logentries = bake_log_entries(billingcycle.logs.all())
    return render(request, template_name,
                  {'form': form, 'cycle': billingcycle, 'logentries': logentries})


@permission_required('membership.can_import_payments')
def import_payments(request, template_name='membership/import_payments.html'):
    import_messages = []
    class PaymentCSVForm(Form):
        csv = FileField(label=_('CSV File'),
                         help_text=_('Choose CSV file to upload'))
        format = ChoiceField(choices=(('op', 'Osuuspankki'), ('procountor', 'Procountor')),
                           help_text=_("File type"))

    if request.method == 'POST':
        form = PaymentCSVForm(request.POST, request.FILES)
        if form.is_valid():
            try:
                in_memory_file = request.FILES['csv']
                logger.info("Beginning payment import.")
                if form.cleaned_data['format'] == 'op':
                    import_messages = process_op_csv(in_memory_file, user=request.user)
                elif form.cleaned_data['format'] == 'procountor':
                    import_messages = process_procountor_csv(in_memory_file, user=request.user)
                messages.success(request, _("Payment import succeeded!"))
            except:
                  logger.error("%s" % traceback.format_exc())
                  logger.error("Payment CSV import failed.")
                  messages.error(request, _("Payment import failed."))
        else:
            messages.error(request, _("Payment import failed."))
    else:
        form = PaymentCSVForm()

    return render(request, template_name,
                  {'title': _("Import payments"),
                   'form': form,
                   'import_messages': import_messages})


EINVOICE_PAGES = (
    ('einvoice_status', _("Waiting for handling")),
    ('einvoice_failures', _("Delivery problems")),
    ('einvoice_paused', _("Paused")),
    ('einvoice_handled', _("Handled notifications")),
    ('einvoice_deliveries', _("Sent bills")),
    ('einvoice_events', _("Changes")),
    ('einvoice_statistics', _("Statistics")),
)


def _paginated(request, objects):
    """One page of a list, in the form the paging snippet of the member
    and bill lists expects."""
    from django.core.paginator import Paginator
    paginator = Paginator(objects, settings.ENTRIES_PER_PAGE)
    page_obj = paginator.get_page(request.GET.get('page'))
    return {'object_list': page_obj.object_list, 'page_obj': page_obj, 'paginator': paginator,
            'page': page_obj.number, 'is_paginated': paginator.num_pages > 1, 'querystring': {}}


def _einvoice_context(current, **context):
    """What every e-invoice page shows: the pages to move between, with the
    number of things waiting on each."""
    from membership.billing import maventa
    from membership.models import (EinvoiceNotification, InvoicingDetails,
                                   NOTIFICATION_WAITING, NOTIFICATION_UNMATCHED)
    counts = {
        'einvoice_status': EinvoiceNotification.objects.filter(
            state__in=(NOTIFICATION_WAITING, NOTIFICATION_UNMATCHED)).count(),
        'einvoice_failures': len(maventa.open_failures()),
        'einvoice_paused': InvoicingDetails.objects.filter(einvoice_paused_on__isnull=False).count(),
    }
    context.update({
        'title': _("E-invoices"),
        'enabled': settings.MAVENTA_ENABLED,
        'trial_members': ', '.join(str(number) for number in settings.EINVOICE_TRIAL_MEMBERS),
        'einvoice_pages': [{'name': name, 'title': title, 'count': counts.get(name), 'current': name == current}
                           for name, title in EINVOICE_PAGES],
    })
    return context


@permission_required('membership.read_bills')
def einvoice_status(request, template_name='membership/einvoice_status.html'):
    """Reception notifications that did not start e-invoicing by themselves
    and wait for a person. Each one is opened to decide."""
    from membership.models import EinvoiceNotification, NOTIFICATION_WAITING, NOTIFICATION_UNMATCHED
    waiting = EinvoiceNotification.objects.select_related('membership').filter(
        state__in=(NOTIFICATION_WAITING, NOTIFICATION_UNMATCHED))
    return render(request, template_name, _einvoice_context(
        'einvoice_status', waiting=waiting, keep_days=settings.EINVOICE_NOTIFICATION_KEEP_DAYS))


@permission_required('membership.read_bills')
def einvoice_notification_edit(request, id, template_name='membership/einvoice_notification_edit.html'):
    """One reception notification: when it is removed, and the decision on
    one that waits."""
    from membership.billing import maventa
    from membership.forms import EinvoiceNotificationForm
    from membership.models import (EinvoiceNotification, NOTIFICATION_MATCHED, NOTIFICATION_APPROVED,
                                   NOTIFICATION_WAITING, NOTIFICATION_UNMATCHED)
    notification = get_object_or_404(EinvoiceNotification, id=id)
    # An accepted one is the record of the agreement: kept while in use
    editable = notification.state not in (NOTIFICATION_MATCHED, NOTIFICATION_APPROVED)
    form = None
    if request.method == 'POST':
        if not request.user.has_perm('membership.manage_bills'):
            messages.error(request, _("You are not authorized to modify bills."))
            return redirect('einvoice_notification_edit', id)
        if not editable:
            return redirect('einvoice_notification_edit', id)
        form = EinvoiceNotificationForm(request.POST, notification=notification)
        if form.is_valid():
            data = form.cleaned_data
            try:
                if data['remove_after'] != notification.remove_after:
                    before = model_to_dict(notification, fields=['remove_after'])
                    notification.remove_after = data['remove_after']
                    notification.save()
                    log_change(notification, request.user, before,
                               model_to_dict(notification, fields=['remove_after']))
                    messages.success(request, _("Removal date saved."))
                if 'member' in form.fields and form.membership != notification.membership:
                    # A person corrects whom the notification is for. It
                    # still needs a decision: nothing starts from this.
                    before = model_to_dict(notification, fields=['membership', 'state'])
                    notification.membership = form.membership
                    notification.state = (NOTIFICATION_UNMATCHED if form.membership is None
                                          else NOTIFICATION_WAITING)
                    notification.save()
                    log_change(notification, request.user, before,
                               model_to_dict(notification, fields=['membership', 'state']))
                    messages.success(request, _("Member of the notification changed."))
                decision = data.get('decision')
                if decision == 'approve':
                    maventa.approve_notification(notification, request.user, data['comment'])
                    messages.success(request, _("E-invoicing started for member %s.") % notification.membership_id)
                elif decision == 'dismiss':
                    maventa.dismiss_notification(notification, request.user, data['comment'])
                    messages.success(request, _("Notification dismissed."))
                elif notification.is_open() and data['comment'] != notification.comment:
                    notification.comment = data['comment']
                    notification.save()
                    messages.success(request, _("Comment saved."))
            except (ValueError, maventa.MaventaError) as error:
                messages.error(request, str(error))
            if decision:
                return redirect('einvoice_status')
            return redirect('einvoice_notification_edit', id)
        messages.error(request, _("Changes not saved."))
    elif editable:
        form = EinvoiceNotificationForm(notification=notification)
    return render(request, template_name, _einvoice_context(
        None, notification=notification, form=form,
        logentries=bake_log_entries(notification.logs.all())))


@permission_required('membership.read_bills')
def einvoice_failures(request, template_name='membership/einvoice_failures.html'):
    """E-invoices that were not delivered. One can be sent again as an
    e-invoice; otherwise it is emailed when its time comes."""
    from membership.billing import maventa
    from membership.models import BillDelivery
    if request.method == 'POST':
        if not request.user.has_perm('membership.manage_bills'):
            messages.error(request, _("You are not authorized to modify bills."))
            return redirect('einvoice_failures')
        old = get_object_or_404(BillDelivery, id=request.POST.get('id'))
        try:
            if old not in maventa.open_failures():
                messages.error(request, _("This bill does not wait for sending any more."))
            else:
                delivery = maventa.send_bill(old.bill)
                log_change(old.bill, request.user, change_message="E-invoice sent again")
                if delivery.sent:
                    messages.success(request, _("Bill %s sent again as an e-invoice.") % old.bill_id)
                else:
                    messages.error(request, _("Bill %(bill)s was not sent: %(reason)s")
                                   % {'bill': old.bill_id, 'reason': delivery.message})
        except (ValueError, maventa.MaventaError) as error:
            messages.error(request, str(error))
        return redirect('einvoice_failures')
    failures = [{'delivery': delivery, 'since': maventa.failed_since(delivery),
                 'email_on': maventa.fallback_date(delivery)} for delivery in maventa.open_failures()]
    return render(request, template_name, _einvoice_context(
        'einvoice_failures', failures=failures, fallback_days=settings.EINVOICE_FALLBACK_DAYS))


@permission_required('membership.read_bills')
def einvoice_paused(request, template_name='membership/einvoice_paused.html'):
    """Members whose e-invoices are paused. The pause of a person ends when
    the member orders again in the bank, the pause of an organization when
    its e-invoice address is corrected in the invoicing details."""
    from membership.models import InvoicingDetails
    paused = InvoicingDetails.objects.filter(einvoice_paused_on__isnull=False).select_related(
        'membership').order_by('einvoice_paused_on', 'membership_id')
    return render(request, template_name, _einvoice_context(
        'einvoice_paused',
        paused_persons=paused.filter(membership__organization__isnull=True),
        paused_organizations=paused.filter(membership__organization__isnull=False)))


@permission_required('membership.read_bills')
def einvoice_handled(request, template_name='membership/einvoice_handled.html'):
    """Reception notifications that have been handled, newest first."""
    from membership.models import EinvoiceNotification, NOTIFICATION_WAITING, NOTIFICATION_UNMATCHED
    handled = EinvoiceNotification.objects.select_related('membership').exclude(
        state__in=(NOTIFICATION_WAITING, NOTIFICATION_UNMATCHED))
    return render(request, template_name, _einvoice_context('einvoice_handled', **_paginated(request, handled)))


@permission_required('membership.read_bills')
def einvoice_deliveries(request, template_name='membership/einvoice_deliveries.html'):
    """Bills given to the e-invoice operator, newest first."""
    from membership.models import BillDelivery
    deliveries = BillDelivery.objects.select_related('bill__billingcycle__membership__invoicing_details')
    return render(request, template_name, _einvoice_context('einvoice_deliveries',
                                                            **_paginated(request, deliveries)))


@permission_required('membership.read_bills')
def einvoice_events(request, template_name='membership/einvoice_events.html'):
    """Changes in how members are invoiced, newest first."""
    from membership.models import InvoicingEvent
    events = InvoicingEvent.objects.select_related('membership')
    return render(request, template_name, _einvoice_context('einvoice_events', **_paginated(request, events)))


def _with_change(counts):
    """[(count, change from the month before or None)] for counts given
    oldest first."""
    return [(count, None if index == 0 else count - counts[index - 1]) for index, count in enumerate(counts)]


@permission_required('membership.read_bills')
def einvoice_statistics(request, template_name='membership/einvoice_statistics.html'):
    """Bills sent through the operator and changes in how members are
    invoiced, per month for a year. B2B is organizations, B2C persons."""
    from membership.models import (BillDelivery, InvoicingDetails, InvoicingEvent, INVOICING_EVENTS,
                                   INVOICING_CHANNEL_EINVOICE, DELIVERY_EINVOICE, DELIVERY_PRINT)
    now = datetime.now()
    months = []
    year, month = now.year, now.month
    for i in range(12):
        months.append('%04d-%02d' % (year, month))
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    months.reverse()
    since = datetime(int(months[0][:4]), int(months[0][5:]), 1)

    # A bill counts once in the month it was first given to the operator,
    # however many times it was sent again
    sent = {}
    deliveries = BillDelivery.objects.filter(sent__gte=since).order_by('sent').values_list(
        'bill_id', 'route', 'sent', 'bill__billingcycle__membership__organization_id')
    seen = set()
    for bill_id, route, when, organization_id in deliveries:
        if (bill_id, route) in seen:
            continue
        seen.add((bill_id, route))
        if route == DELIVERY_PRINT:
            kind = 'letter'
        elif route == DELIVERY_EINVOICE:
            kind = 'b2b' if organization_id else 'b2c'
        else:
            continue
        sent.setdefault(when.strftime('%Y-%m'), {}).setdefault(kind, 0)
        sent[when.strftime('%Y-%m')][kind] += 1
    columns = [_with_change([sent.get(name, {}).get(kind, 0) for name in months])
               for kind in ('b2b', 'b2c', 'letter')]
    sent_rows = [(name, [column[index] for column in columns]) for index, name in enumerate(months)]

    events = {}
    for created, event in InvoicingEvent.objects.filter(created__gte=since).values_list('created', 'event'):
        events.setdefault(created.strftime('%Y-%m'), {}).setdefault(event, 0)
        events[created.strftime('%Y-%m')][event] += 1
    columns = [_with_change([events.get(name, {}).get(code, 0) for name in months])
               for code, title in INVOICING_EVENTS]
    event_rows = [(name, [column[index] for column in columns]) for index, name in enumerate(months)]

    using = InvoicingDetails.objects.filter(channel=INVOICING_CHANNEL_EINVOICE)
    return render(request, template_name, _einvoice_context(
        'einvoice_statistics',
        b2b_now=using.filter(membership__organization__isnull=False).count(),
        b2c_now=using.filter(membership__organization__isnull=True).count(),
        paused_now=using.filter(einvoice_paused_on__isnull=False).count(),
        sent_rows=list(reversed(sent_rows)),
        event_rows=list(reversed(event_rows)),
        event_names=[title for code, title in INVOICING_EVENTS]))


@permission_required('membership.read_bills')
def print_reminders(request, **kwargs):
    from membership.billing import maventa
    output_messages = []
    payments_fresh, latest_payment = maventa.payments_are_fresh()
    if request.method == 'POST':
        try:
            if 'sendletters' in request.POST:
                if not maventa.letters_enabled():
                    output_messages.append(_('Sending letters is not in use'))
                elif not request.user.has_perm('membership.manage_bills'):
                    output_messages.append(_('You are not authorized to modify bills.'))
                elif not payments_fresh and 'old_payments_ok' not in request.POST:
                    output_messages.append(_('Not sent: import the payments first, or tick the box to send anyway.'))
                else:
                    try:
                        results = maventa.send_paper_reminders()
                    except maventa.MaventaError as error:
                        results = []
                        output_messages.append(str(error))
                    sent = [delivery for cycle, delivery in results if delivery.sent]
                    output_messages.append(_('Reminders sent as letters: %d') % len(sent))
                    for cycle, delivery in results:
                        if not delivery.sent:
                            output_messages.append(_('Member %(member)s: not sent, tried again on the daily run: '
                                                     '%(reason)s') % {'member': cycle.membership_id,
                                                                      'reason': delivery.message})
            elif 'marksent' in request.POST:
                for billing_cycle in BillingCycle.get_reminder_billingcycles().all():
                    bill = Bill(billingcycle=billing_cycle, type='P')
                    bill.reminder_count = billing_cycle.bill_set.count()
                    bill.save()
                    bill.generate_pdf()
                output_messages.append(_('Reminders marked as sent'))
            else:
                pdf = BillingCycle.get_pdf_reminders()
                if pdf:
                    response = HttpResponse(pdf, content_type='application/pdf')
                    response['Content-Disposition'] = 'attachment; filename=reminders.pdf'
                    return response
                else:
                    output_messages.append(_('Error processing PDF'))
        except RuntimeError:
            output_messages.append(_('Error processing PDF'))
        except IOError:
            output_messages.append(_('Cannot open PDF file'))
    letters_ready, letters_waiting = maventa.paper_reminders_due()
    return render(request, 'membership/print_reminders.html',
                  {'title': _("Print paper reminders"),
                   'output_messages': output_messages,
                   'letters_enabled': maventa.letters_enabled(),
                   'letters_ready': len(letters_ready),
                   'letters_waiting': len(letters_waiting),
                   'letters_wait_days': settings.PAPER_REMINDER_WAIT_DAYS,
                   'payments_fresh': payments_fresh,
                   'latest_payment': latest_payment,
                   'payment_max_age': settings.PAPER_REMINDER_PAYMENT_MAX_AGE_DAYS,
                   'count': BillingCycle.get_reminder_billingcycles().count()})


@permission_required('membership.manage_bills')
def billingcycle_edit(request, id, template_name='membership/entity_edit.html'):
    cycle = get_object_or_404(BillingCycle, id=id)

    class Form(ModelForm):
        is_paid_forced = False
        class Meta:
            model = BillingCycle
            exclude = ('membership', 'start', 'end', 'sum', 'reference_number')

        def disable_fields(self):
            self.fields['is_paid'].required = False
            if cycle.amount_paid() >= cycle.sum and cycle.is_paid:
                self.fields['is_paid'].widget.attrs['readonly'] = 'readonly'
                self.is_paid_forced = True

        def clean_is_paid(self):
            if self.is_paid_forced:
                return cycle.is_paid
            else:
                return self.cleaned_data['is_paid']

    before = model_to_dict(cycle) # Otherwise save() (or valid?) will change the dict, needs to be here
    if request.method == 'POST':
        form = Form(request.POST, instance=cycle)
        form.disable_fields()
        if form.is_valid():
            form.save()
            after = model_to_dict(cycle)
            log_change(cycle, request.user, before, after)
            messages.success(request, _("Changes to billing cycle %s saved.") % cycle)
            return redirect('billingcycle_edit', id) # form stays as POST otherwise if someone refreshes
        else:
            messages.error(request, _("Changes to bill %s not saved.") % cycle)
    else:
        form =  Form(instance=cycle)
        form.disable_fields()
    logentries = bake_log_entries(cycle.logs.all())
    return render(request, template_name,
                  {'form': form, 'cycle': cycle,
                   'logentries': logentries,
                   'memberid': cycle.membership.id})


@permission_required('membership.manage_bills')
def payment_edit(request, id, template_name='membership/entity_edit.html'):
    payment = get_object_or_404(Payment, id=id)

    class SpeciallyLabeledModelChoiceField(ModelChoiceField):
        def label_from_instance(self, obj):
            return "%s, %s" % (obj.membership, str(obj))

    class Form(ModelForm):
        class Meta:
            model = Payment
            fields = '__all__'

        billingcycle = CharField(widget=HiddenInput(), required=False)
        message = CharField(widget=Textarea(attrs={'rows': 5, 'cols': 60}))

        def disable_fields(self):
            if payment.billingcycle:
                self.fields['ignore'].required = False
                self.fields['ignore'].widget.attrs['readonly'] = 'readonly'
            self.fields['billingcycle'].required = False
            self.fields['billingcycle'].widget.attrs['readonly'] = 'readonly'
            self.fields['reference_number'].required = False
            self.fields['reference_number'].widget.attrs['readonly'] = 'readonly'
            self.fields['message'].required = False
            self.fields['message'].widget.attrs['readonly'] = 'readonly'
            self.fields['transaction_id'].required = False
            self.fields['transaction_id'].widget.attrs['readonly'] = 'readonly'
            self.fields['payment_day'].required = False
            self.fields['payment_day'].widget.attrs['readonly'] = 'readonly'
            self.fields['amount'].required = False
            self.fields['amount'].widget.attrs['readonly'] = 'readonly'
            self.fields['type'].required = False
            self.fields['type'].widget.attrs['readonly'] = 'readonly'
            self.fields['payer_name'].required = False
            self.fields['payer_name'].widget.attrs['readonly'] = 'readonly'
            self.fields['comment'].required = False

        def clean_ignore(self):
            if payment.billingcycle:
                return False
            else:
                return self.cleaned_data['ignore']

        def clean_billingcycle(self):
            return payment.billingcycle

        def clean_reference_number(self):
            return payment.reference_number

        def clean_message(self):
            return payment.message

        def clean_transaction_id(self):
            return payment.transaction_id

        def clean_payment_day(self):
            return payment.payment_day

        def clean_amount(self):
            return payment.amount

        def clean_type(self):
            return payment.type

        def clean_payer_name(self):
            return payment.payer_name

    before = model_to_dict(payment) # Otherwise save() (or valid?) will change the dict, needs to be here
    oldcycle = payment.billingcycle
    if request.method == 'POST':
        form = Form(request.POST, instance=payment)
        form.disable_fields()
        if form.is_valid():
            form.save()
            newcycle = payment.billingcycle
            if oldcycle != newcycle:
                if oldcycle:
                    oldcycle.update_is_paid()
            if newcycle:
              newcycle.update_is_paid()
            after = model_to_dict(payment)
            log_change(payment, request.user, before, after)
            messages.success(request, _("Changes to payment %s saved.") % payment)
            return redirect('payment_edit', id) # form stays as POST otherwise if someone refreshes
        else:
            messages.error(request, _("Changes to payment %s not saved.") % payment)
            return redirect('payment_edit', id) # form clears otherwise, this is a borderline acceptable hack
    else:
        form = Form(instance=payment)
        form.disable_fields()

    logentries = bake_log_entries(payment.logs.all())
    if payment.billingcycle:
            memberid = payment.billingcycle.membership.id
    else:
            memberid = None

    return render(request, template_name, {'form': form, 'payment': payment,
                  'logentries': logentries, 'memberid': memberid})


@permission_required('membership.manage_bills')
def send_duplicate_notification(request, payment, **kwargs):
    payment = get_object_or_404(Payment, id=payment)
    payment.send_duplicate_payment_notice(request.user)
    return redirect('payment_edit', payment.id)


@permission_required('membership.read_members')
def membership_edit(request, id, template_name='membership/membership_edit.html'):
    membership = get_object_or_404(Membership, id=id)

    class Form(ModelForm):
        class Meta:
            model = Membership
            exclude = ('person', 'billing_contact', 'tech_contact', 'organization',
                       'dissociation_pending_until', 'dissociation_reminder_sent')

        def clean_status(self):
            return membership.status
        def clean_approved(self):
            return membership.approved

        def disable_fields(self):
            self.fields['status'].required = False
            self.fields['status'].widget.attrs['disabled'] = 'disabled'
            self.fields['status'].widget.attrs['readonly'] = 'readonly'
            self.fields['approved'].required = False
            self.fields['approved'].widget.attrs['readonly'] = 'readonly'
            instance = getattr(self, 'instance', None)
            if instance and instance.organization_id:
                self.fields["birth_year"].widget = HiddenInput()
                self.fields['birth_year'].required = False

    if request.method == 'POST':
        if not request.user.has_perm('membership.manage_members'):
            return HttpResponseForbidden(_("Permission manage required"))
        form = Form(request.POST, instance=membership)
        before = model_to_dict(membership)
        form.disable_fields()
        if form.is_valid():
            form.save()
            after = model_to_dict(membership)
            log_change(membership, request.user, before, after)
            return redirect('membership_edit', id) # form stays as POST otherwise if someone refreshes
    else:
        form = Form(instance=membership)
        form.disable_fields()
    # Pretty print log entries for template
    logentries = bake_log_entries(membership.logs.all())
    return render(request, template_name,
                  {'form': form, 'membership': membership, 'logentries': logentries})


@permission_required('membership.read_members')
def membership_duplicates(request, id):
    membership = get_object_or_404(Membership, id=id)

    view_params = {'queryset': membership.duplicates(),
                   'template_name': 'membership/membership_list.html',
                   'context_object_name': 'member_list',
                   'header':  _("List duplicates for member #%(mid)i %(membership)s" % {"mid":membership.id,
                                                                               "membership":str(membership)}),
                   'disable_duplicates_header': True,
                   'paginate_by': ENTRIES_PER_PAGE}

    return member_object_list(request, **view_params)


@permission_required('membership.read_members')
def unpaid_paper_reminded(request):
    view_params = {'queryset': Membership.paper_reminder_sent_unpaid_after(),
                   'template_name': 'membership/membership_list.html',
                   'context_object_name': 'member_list',
                   'paginate_by': ENTRIES_PER_PAGE
                   }

    return member_object_list(request, **view_params)


@permission_required('membership.read_members')
def unpaid_paper_reminded_plain(request):
    view_params = {'queryset': Membership.paper_reminder_sent_unpaid_after().order_by('id'),
                   'template_name': 'membership/membership_list_plaintext.html',
                   'context_object_name': 'member_list'
                   }

    return member_object_list(request, **view_params)


@permission_required('membership.delete_members')
def membership_delete(request, id, template_name='membership/membership_delete.html'):
    membership = get_object_or_404(Membership, id=id)
    class ConfirmForm(Form):
        confirm = BooleanField(label=_('To confirm deletion, you must check this box:'),
                               required=True)

    if request.method == 'POST':
        form = ConfirmForm(request.POST)
        if form.is_valid():
            f = form.cleaned_data
            membership_str = str(membership)
            membership.delete_membership(request.user)
            messages.success(request, _('Member %s successfully deleted.') % membership_str)
            logger.info("User %s deleted member %s." % (request.user.username, membership))
            return redirect('membership_edit', membership.id)
    else:
        form = ConfirmForm()

    return render(request, template_name, {'form': form, 'membership': membership})


@permission_required('membership.dissociate_members')
def membership_dissociate(request, id, template_name='membership/membership_dissociate.html'):
    membership = get_object_or_404(Membership, id=id)
    class ConfirmForm(Form):
        confirm = BooleanField(label=_('To confirm dissociation, you must check this box:'),
                               required=True)

    if request.method == 'POST':
        form = ConfirmForm(request.POST)
        if form.is_valid():
            f = form.cleaned_data
            membership_str = str(membership)
            try:
                membership.dissociate(request.user)
            except MembershipOperationError as e:
                messages.error(request, str(e))
                return redirect('membership_edit', membership.id)
            messages.success(request, _('Member %s successfully dissociated.') % membership_str)
            logger.info("User %s dissociated member %s." % (request.user.username, membership))
            return redirect('membership_edit', membership.id)
    else:
        form = ConfirmForm()

    return render(request, template_name, {'form': form, 'membership': membership})


@permission_required('membership.request_dissociation_for_member')
def membership_request_dissociation(request, id, template_name='membership/membership_request_dissociation.html'):
    membership = get_object_or_404(Membership, id=id)
    paid_period_end = membership.paid_period_end()

    DISSOCIATE_NOW = 'now'
    DISSOCIATE_AT_PAID_PERIOD_END = 'paid_period_end'
    when_choices = [(DISSOCIATE_NOW, _('Right away'))]
    if paid_period_end:
        when_choices.append((DISSOCIATE_AT_PAID_PERIOD_END,
                             _('When the paid period ends (%s)') % paid_period_end.strftime("%d.%m.%Y")))

    class ConfirmForm(Form):
        when = ChoiceField(label=_('Dissociation can be handled'), choices=when_choices,
                           initial=DISSOCIATE_NOW, widget=RadioSelect)
        confirm = BooleanField(label=_('To confirm state change, you must check this box:'),
                               required=True)

    if request.method == 'POST':
        form = ConfirmForm(request.POST)
        if form.is_valid():
            f = form.cleaned_data
            membership_str = str(membership)
            at_paid_period_end = f['when'] == DISSOCIATE_AT_PAID_PERIOD_END
            try:
                membership.request_dissociation(request.user, at_paid_period_end=at_paid_period_end)
            except MembershipOperationError as e:
                messages.error(request, str(e))
                return redirect('membership_edit', membership.id)
            messages.success(request, _('Member %s successfully transferred to requested dissociation state.') % membership_str)
            logger.info("User %s requested dissociation for member %s." % (request.user.username, membership))
            return redirect('membership_edit', membership.id)
    else:
        form = ConfirmForm()

    return render(request, template_name, {'form': form, 'membership': membership,
                                           'paid_period_end': paid_period_end,
                                           'reminder_date': Membership.dissociation_reminder_date(
                                               datetime.now(), paid_period_end),
                                           'has_unpaid_bills': membership.has_unpaid_bills()})


@permission_required('membership.request_dissociation_for_member')
def membership_cancel_dissociation_request(request, id, template_name='membership/membership_cancel_dissociation_request.html'):
    membership = get_object_or_404(Membership, id=id)
    class ConfirmForm(Form):
        confirm = BooleanField(label=_('To confirm state change, you must check this box:'),
                               required=True)

    if request.method == 'POST':
        form = ConfirmForm(request.POST)
        if form.is_valid():
            f = form.cleaned_data
            membership_str = str(membership)
            membership.cancel_dissociation_request(request.user)
            messages.success(request, _('Member %s successfully transferred back to approved state.') % membership_str)
            logger.info("User %s requested dissociation for member %s." % (request.user.username, membership))
            return redirect('membership_edit', membership.id)
    else:
        form = ConfirmForm()

    return render(request, template_name, {'form': form, 'membership': membership})


@permission_required('membership.manage_members')
def membership_convert_to_organization(request, id, template_name='membership/membership_convert_to_organization.html'):
    membership = get_object_or_404(Membership, id=id)
    class ConfirmForm(Form):
        confirm = BooleanField(label=_('To confirm conversion, you must check this box:'),
                               required=True)

    if request.method == 'POST':
        form = ConfirmForm(request.POST)
        if form.is_valid():
            f = form.cleaned_data
            membership.type = 'O'
            contact = membership.person
            membership.person = None
            membership.organization = contact
            membership.save()
            log_change(membership, request.user, change_message="Converted to an organization")
            messages.success(request, _('Member %s successfully converted to an organization.') % membership)
            logger.info("User %s converted member %s to an organization." % (request.user.username, membership))
            return redirect('membership_edit', membership.id)
    else:
        form = ConfirmForm()

    return render(request, template_name, {'form': form, 'membership': membership})


@permission_required('membership.manage_members')
def membership_preapprove_json(request, id):
    m = get_object_or_404(Membership, id=id)
    try:
        m.preapprove(request.user)
    except MembershipAlreadyStatus:
        pass  # Success if we didn't do anything
    return HttpResponse(id, content_type='text/plain')


@permission_required('membership.manage_members')
def membership_approve_json(request, id):
    m = get_object_or_404(Membership, id=id)
    try:
        m.approve(request.user)
    except MembershipAlreadyStatus:
        pass  # Success if we didn't do anything
    return HttpResponse(id, content_type='text/plain')


@permission_required('membership.read_members')
def membership_detail_json(request, id):
    membership = get_object_or_404(Membership, id=id)
    json_obj = serializable_membership_info(membership)
    return HttpResponse(json.dumps(json_obj, sort_keys=True, indent=4),
                        content_type='application/json')


@permission_required('membership.manage_members')
def membership_disassociate_json(request, id):
    m = get_object_or_404(Membership, id=id)
    try:
        m.dissociate(request.user)
    except MembershipAlreadyStatus:
        pass
    except MembershipOperationError as e:
        return HttpResponse(str(e), status=409, content_type='text/plain')
    return HttpResponse(id, content_type='text/plain')


# Public access
def handle_json(request):
    logger.debug("RAW POST DATA: %s" % request.body)
    msg = json.loads(request.body.decode('utf-8'))
    funcs = {'PREAPPROVE': membership_preapprove_json,
             'APPROVE': membership_approve_json,
             'DISASSOCIATE': membership_disassociate_json,
             'MEMBERSHIP_DETAIL': membership_detail_json,
             'ALIAS_AVAILABLE': check_alias_availability,
             'VALIDATE_ALIAS': validate_alias}
    if msg['requestType'] not in funcs:
        raise NotImplementedError()
    logger.debug("AJAX call %s, payload: %s" % (msg['requestType'],
                                                str(msg['payload'])))
    try:
        return funcs[msg['requestType']](request, msg['payload'])
    except Exception as e:
        logger.critical("%s" % traceback.format_exc())
        raise e


@login_required
def test_email(request, template_name='membership/test_email.html'):
    class RecipientForm(Form):
        recipient = EmailField(label=_('Recipient e-mail address'))

    if request.method == 'POST':
        form = RecipientForm(request.POST)
        if form.is_valid():
            f = form.cleaned_data
        else:
            return render(request, template_name, {'form': form})

        body = render_to_string('membership/test_email.txt', {"user": request.user})
        send_mail("Testisähköposti", body,
                  settings.FROM_EMAIL,
#                  request.user.email,
                  [f["recipient"]], fail_silently=False)
        logger.info("Sent a test e-mail to %s" % f["recipient"])

    return render(request, template_name, {'form': RecipientForm()})


@trusted_host_required
def membership_metrics(request):
    unpaid_cycles = BillingCycle.objects.filter(membership__status='A', is_paid=False)
    unpaid_sum = unpaid_cycles.aggregate(Sum("sum"))['sum__sum']
    if unpaid_sum is None:
        unpaid_sum = "0.0"
    d = {'memberships':
         {'new': Membership.objects.filter(status='N').count(),
          'preapproved': Membership.objects.filter(status='P').count(),
          'approved': Membership.objects.filter(status='A').count(),
          'deleted': Membership.objects.filter(status='D').count(),
          },
         'bills':
         {'unpaid_count': unpaid_cycles.count(),
          'unpaid_sum': float(unpaid_sum),
          },
         }
    return HttpResponse(json.dumps(d, sort_keys=True, indent=4),
                        content_type='application/json')


@trusted_host_required
def public_memberlist(request):
    template_name = 'membership/public_memberlist.xml'
    data = public_memberlist_data()
    return render(request, template_name, data, content_type='text/xml')


@trusted_host_required
def unpaid_members(request):
    json_obj = unpaid_members_data()
    return HttpResponse(json.dumps(json_obj, sort_keys=True, indent=4),
                        content_type='application/json')


@trusted_host_required
def users_to_lock(request):
    json_obj = members_to_lock()
    return HttpResponse(json.dumps(json_obj, sort_keys=True, indent=4),
                        content_type='application/json')


@trusted_host_required
def admtool_membership_detail_json(request, id):
    membership = get_object_or_404(Membership, id=id)
    json_obj = admtool_membership_details(membership)
    return HttpResponse(json.dumps(json_obj, sort_keys=True, indent=4),
                        content_type='application/json')


@trusted_host_required
def admtool_lookup_alias_json(request, alias):
    aliases = Alias.objects.filter(name__iexact=alias)
    if len(aliases) == 1:
        return HttpResponse(aliases[0].owner.id, content_type='text/plain')
    elif not aliases:
        return HttpResponse("No match", content_type='text/plain')
    return HttpResponse("Too many matches", content_type='text/plain')


@permission_required('membership.read_members')
def member_object_list(request, **kwargs):
    return SortListView.as_view(**kwargs)(request)


@permission_required('membership.read_bills')
def billing_object_list(request, **kwargs):
    return SortListView.as_view(**kwargs)(request)

# This should list any bills/cycles that were forcefully set as paid even
# though insufficient payments were paid.
# @permission_required('membership.read_bills')
# def forced_paid_cycles_list(*args, **kwargs):
#     paid_q = Q(is_paid__exact=True)
#     payments_sum_q = Q(payment_set.aggregate(Sum('amount'))__lt=sum)
#     qs = BillingCycle.objects.filter(paid_q, payments_sum_q)
#     return ListView.as_view(**kwargs, queryset=qs)(request))


@permission_required('membership.read_members')
def dissociation_requested_plain_list(request, **kwargs):
    """Dissociation requests that can be handled now.

    Requests waiting for the end of the paid period are left out until their date.
    """
    waiting = Q(dissociation_pending_until__gt=datetime.now())
    kwargs['queryset'] = Membership.objects.filter(status__exact=STATUS_DIS_REQUESTED).exclude(waiting).order_by('id')
    return SortListView.as_view(**kwargs)(request)


@permission_required('membership.read_members')
def search(request, **kwargs):
    query = request.GET.get('query', '')

    # Shorthand for viewing a membership by giving # and the id
    if query.startswith("#"):
        try:
            return redirect('membership_edit', int(query.lstrip("#")))
        except ValueError as ve:
            pass

    qs = Membership.search(query)

    if qs.count() == 1:
        return redirect('membership_edit', qs[0].id)

    kwargs['queryset'] = qs.order_by("organization__organization_name",
                     "person__last_name",
                     "person__first_name")
    kwargs['search_query'] = query
    return SortListView.as_view(**kwargs)(request)
