# -*- coding: utf-8 -*-

import re
from django import forms
from django.conf import settings
from django.utils.translation import gettext_lazy as _

from services.models import Alias
from membership.models import Contact, InvoicingDetails, address_lines, validate_einvoice_address, \
    validate_einvoice_operator, validate_single_line

from datetime import datetime

# User login format validation regex
VALID_USERNAME_RE = r"^[a-z][a-z0-9_]*[a-z0-9]$"

MAX_AGE = 80


class LoginField(forms.CharField):
    def __init__(self, *args, **kwargs):
        super(LoginField, self).__init__(min_length=2, max_length=16, *args, **kwargs)

    def clean(self, value):
        super(LoginField, self).clean(value)
        value = value.lower()

        errors = []
        if re.match(VALID_USERNAME_RE, value) is None:
            errors.append(_('Login begins with an illegal character or contains an illegal character.'))
        if Alias.objects.filter(name__iexact=value).count() > 0:
            errors.append(_('Login already reserved.'))

        if len(errors) > 0:
            raise forms.ValidationError(errors)

        return value


class PhoneNumberField(forms.RegexField):
    def __init__(self, *args, **kwargs):
        super(PhoneNumberField, self).__init__(regex=r"^ *[+0(][-+\d ()]{5,20} *$",
                                               min_length=4, max_length=20, *args, **kwargs)

    def clean(self, value):
        return super(PhoneNumberField, self).clean(value)\
            .replace("(", "").replace(")", "").replace(" ", "").replace("-", "")


class StreetAddressField(forms.CharField):
    """Street address of one to three lines.

    Some invoice scanning services need a reference line above the PO box.
    """
    MAX_LINES = 3
    MAX_LINE_LENGTH = 40

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('widget', forms.Textarea(attrs={'rows': self.MAX_LINES, 'cols': 30}))
        kwargs.setdefault('max_length', 128)
        super(StreetAddressField, self).__init__(*args, **kwargs)

    def clean(self, value):
        lines = address_lines(value)
        if len(lines) > self.MAX_LINES:
            raise forms.ValidationError(_('A street address can have at most three lines.'))
        if any(len(line) > self.MAX_LINE_LENGTH for line in lines):
            raise forms.ValidationError(_('A line of a street address can have at most 40 characters.'))
        return super(StreetAddressField, self).clean('\n'.join(lines))


def business_id_check_digit_ok(business_id):
    """Check digit of a Finnish business ID (Y-tunnus) given as 1234567-8"""
    digits = [int(c) for c in business_id[:7]]
    remainder = sum(d * w for d, w in zip(digits, [7, 9, 10, 5, 8, 4, 2])) % 11
    if remainder == 1:
        return False
    return (0 if remainder == 0 else 11 - remainder) == int(business_id[-1])


class OrganizationRegistrationNumber(forms.RegexField):
    """Finnish business ID. Returned in the form 1234567-8."""
    def __init__(self, *args, **kwargs):
        super(OrganizationRegistrationNumber, self).__init__(regex=r"^ *[\d]{7}-?\d *$",
                                                             min_length=8, max_length=20, *args, **kwargs)

    def clean(self, value):
        value = super(OrganizationRegistrationNumber, self).clean(value).replace(" ", "").replace("-", "")
        if not value:
            return value
        value = '%s-%s' % (value[:7], value[7:])
        if not business_id_check_digit_ok(value):
            raise forms.ValidationError(_('This is not a valid business ID. Check the number.'))
        return value


class YearOfBirthField(forms.RegexField):
    def __init__(self, *args, **kwargs):
        super(YearOfBirthField, self).__init__(regex=r"^(1[9]|2[01])\d\d$",
                                               min_length=4, max_length=4, *args, **kwargs)
    
    def clean(self, value):
        c = super(YearOfBirthField, self).clean(value)
        try:
            c = int(c)
            if c > datetime.now().year:
                raise forms.ValidationError(_('Invalid year of birth'))
        except ValueError:
            raise forms.ValidationError(_('Invalid year of birth'))
        return c


class PersonMembershipForm(forms.Form):
    nationality = forms.CharField(max_length=30, min_length=5,
                                  label=_('Nationality'),
                                  initial=_('Finnish nationality'),
                                  help_text=_('Your nationality'))
    municipality = forms.CharField(max_length=30, min_length=2,
                                   label=_('Home municipality'),
                                   help_text=_('Finnish municipality'))
    birth_year = YearOfBirthField(label=_("Year of birth"),
                                  help_text=_('Year of birth on format YYYY'),
                                  required=True)
    extra_info = forms.CharField(label=_('Additional information'),
                                 widget=forms.Textarea(attrs={'cols': '40'}),
                                 required=False,
                                 help_text=_('You can write additional questions or details here'),
                                 max_length=1000)

    email_forward = forms.CharField(min_length=2)


class ServiceForm(forms.Form):
    mysql_database = forms.BooleanField(label=_('I want a MySQL database'), required=False)
    postgresql_database = forms.BooleanField(label=_('I want a PostgreSQL database'), required=False)
    login_vhost = forms.BooleanField(label=_('I want a login.kapsi.fi website'), required=False)
    unix_login = LoginField(label=_('UNIX Login'))


class BaseContactForm(forms.Form):
    street_address = StreetAddressField(min_length=4,
                                        error_messages={'required': _('Street address required.')},
                                        label=_('Street address'))
    postal_code = forms.RegexField(regex='^[a-z0-9-]{2,10}$',
                                   error_messages={'required': _('Postal code required.')},
                                   label=_('Postal code'))
    post_office = forms.CharField(max_length=30, min_length=2, label=_('Post office'))
    country = forms.CharField(max_length=128, label=_('Country'), initial=_('Finland'))
    phone = PhoneNumberField(error_messages={'invalid': _('Phone invalid.')},
                             label=_('Phone number'),
                             help_text=_('Phone number that accepts calls'))
    sms = PhoneNumberField(error_messages={'invalid': _('SMS number invalid.')},
                           label=_('SMS number'),
                           help_text=_('Phone number that accepts text messages. Used for sending the password.'))
    email = forms.EmailField(label=_('E-mail'))

    def clean(self):
        if 'postal_code' in self.cleaned_data and (self.cleaned_data['country'] == 'Finland' or
                                                         self.cleaned_data['country'] == 'Suomi'):
            if re.match(r"^[\d]{5}$", self.cleaned_data['postal_code']) is None:
                self._errors["postal_code"] = self.error_class(
                    [_("Postal codes in Finland must consist of 5 numbers.")])
                del self.cleaned_data["postal_code"]
        return self.cleaned_data


class PersonBaseContactForm(forms.Form):
    first_name = forms.CharField(max_length=40, min_length=1,
                                 error_messages={'required': _('First name required.')},
                                 label=_('First name'))
    given_names = forms.CharField(max_length=30, min_length=2,
                                  error_messages={'required': _('Given names required.')},
                                  label=_('Given names'),
                                  help_text=_('Including first name'))
    last_name = forms.CharField(max_length=30, min_length=2,
                                error_messages={'required': _('Last name required.')},
                                label=_('Last name'))


class ContactForm(forms.ModelForm):
    """Contact editing form for authenticated users.

    The postal address is required from a member's own contact. A billing
    or technical contact may leave it empty to use the member's address.
    """
    ADDRESS_FIELDS = ('street_address', 'postal_code', 'post_office', 'country')

    street_address = StreetAddressField(required=False, label=_('Street address'))

    class Meta:
        model = Contact
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super(ContactForm, self).__init__(*args, **kwargs)
        contact = self.instance
        is_members_own = contact.pk is not None and (contact.person_set.exists() or
                                                     contact.organization_set.exists())
        for name in self.ADDRESS_FIELDS:
            self.fields[name].required = is_members_own
            if not is_members_own:
                self.fields[name].help_text = _("Leave empty to use the member's own address.")

    def clean(self):
        cleaned_data = super(ContactForm, self).clean()
        if not (cleaned_data.get('organization_name') or cleaned_data.get('last_name')
                or cleaned_data.get('first_name')):
            raise forms.ValidationError(
                _('A contact needs a name: the name of the organization or the name of a person. '
                  'To get rid of a billing or technical contact, remove it on the member\'s page.'))
        filled = [name for name in self.ADDRESS_FIELDS[:3] if cleaned_data.get(name)]
        if filled and len(filled) < 3:
            for name in self.ADDRESS_FIELDS[:3]:
                if not cleaned_data.get(name) and name not in self.errors:
                    self.add_error(name, _('Fill in the whole address or leave it empty.'))
        return cleaned_data


class InvoicingDetailsForm(forms.ModelForm):
    """Invoicing details editing form for authenticated users"""

    class Meta:
        model = InvoicingDetails
        exclude = ('membership', 'einvoice_offer_sent')

    # A person's e-invoice address is a bank account number that only the
    # member's own bank may give us, in the order the member makes there.
    # An administrator can end or pause the e-invoice, never start or
    # redirect it.
    PERSON_LOCKED = ('einvoice_address', 'einvoice_operator')
    # A pause is set when an e-invoice fails and ends by itself: for an
    # organization when its e-invoice address is corrected here, for a
    # person when the member orders again in the bank. Never typed.
    PAUSE_FIELDS = ('einvoice_paused_on', 'einvoice_paused_reason')
    # When e-invoicing started and ended: kept by the system, not typed
    VALIDITY_FIELDS = ('active_since', 'cancelled_on')

    def __init__(self, *args, **kwargs):
        super(InvoicingDetailsForm, self).__init__(*args, **kwargs)
        self.is_person = self.instance.membership.organization_id is None
        for name in self.PAUSE_FIELDS + self.VALIDITY_FIELDS:
            self.fields[name].disabled = True
        # The usual payment term is shown where another one would be typed
        term = self.fields['payment_term_days']
        term.widget.attrs['placeholder'] = settings.BILL_DAYS_TO_DUE
        term.help_text = _('%(help)s When empty, the usual payment term of %(days)s days is used.') % {
            'help': term.help_text, 'days': settings.BILL_DAYS_TO_DUE}
        if self.is_person:
            for name in self.PERSON_LOCKED:
                self.fields[name].disabled = True

    def clean(self):
        cleaned_data = super(InvoicingDetailsForm, self).clean()
        from membership.models import INVOICING_CHANNEL_EINVOICE
        was_einvoice = self.instance.pk is not None and self.initial.get('channel') == INVOICING_CHANNEL_EINVOICE
        if not self.is_person and 'channel' in cleaned_data:
            # An organization's e-invoicing starts and ends here
            if cleaned_data['channel'] == INVOICING_CHANNEL_EINVOICE and not was_einvoice:
                cleaned_data['active_since'] = datetime.now().date()
                cleaned_data['cancelled_on'] = None
            elif cleaned_data['channel'] != INVOICING_CHANNEL_EINVOICE and was_einvoice:
                cleaned_data['cancelled_on'] = datetime.now().date()
        if self.is_person:
            if cleaned_data.get('channel') == INVOICING_CHANNEL_EINVOICE:
                if not was_einvoice:
                    self.add_error('channel', _("A person's e-invoice starts only from the order the member "
                                                "makes in their own online bank."))
            elif was_einvoice:
                # Ended here: the address is not kept, so that e-invoicing
                # can not be switched back on without a new order
                cleaned_data['einvoice_address'] = ''
                cleaned_data['einvoice_operator'] = ''
                cleaned_data['einvoice_only'] = False
                cleaned_data['email_copy'] = False
                if not cleaned_data.get('cancelled_on'):
                    cleaned_data['cancelled_on'] = datetime.now().date()
        elif self.instance.einvoice_paused_on and any(
                (cleaned_data.get(name) or '') != (self.initial.get(name) or '')
                for name in ('einvoice_address', 'einvoice_operator')):
            # The address of an organization was corrected: e-invoices are
            # tried again
            cleaned_data['einvoice_paused_on'] = None
            cleaned_data['einvoice_paused_reason'] = ''
        return cleaned_data


def finnish_date(day):
    """1.2.2027: the way dates are typed here"""
    return '%d.%d.%d' % (day.day, day.month, day.year) if day else ''


class EinvoiceNotificationForm(forms.Form):
    """When a reception notification is removed, and the decision on one
    that waits for a person."""
    remove_after = forms.DateField(label=_('Remove after'), input_formats=['%d.%m.%Y'],
                                   widget=forms.TextInput(attrs={'size': 10}),
                                   help_text=_('The notification and the details of the payer are removed after '
                                               'this day if e-invoicing has not started from it. Move the day '
                                               'later when the matter is still being looked into.'),
                                   error_messages={'invalid': _('Give the date as day.month.year, '
                                                                'for example 1.2.2027.')})
    member = forms.IntegerField(label=_('Member number'), required=False, min_value=1,
                                widget=forms.TextInput(attrs={'size': 10}),
                                help_text=_('Found by the identifier the payer gave. Change it only when you '
                                            'are sure the payer meant another member, for example when the '
                                            'identifier has a typing error. The e-invoices of the payer go '
                                            'to this member.'))
    decision = forms.ChoiceField(label=_('Decision'), required=False)
    comment = forms.CharField(label=_('Comment'), max_length=255, required=False,
                              widget=forms.TextInput(attrs={'size': 60}),
                              help_text=_('When approving: who ordered the e-invoice and why it is accepted.'))

    def __init__(self, *args, **kwargs):
        notification = kwargs.pop('notification')
        kwargs.setdefault('initial', {'remove_after': finnish_date(notification.remove_after),
                                      'comment': notification.comment, 'member': notification.membership_id})
        super(EinvoiceNotificationForm, self).__init__(*args, **kwargs)
        self.notification = notification
        self.membership = notification.membership
        if notification.is_open():
            choices = [('', _('Waits'))]
            if notification.can_be_approved():
                choices.append(('approve', _('Approve: start e-invoicing for the member')))
            choices.append(('dismiss', _('Dismiss: nothing changes for the member')))
            self.fields['decision'].choices = choices
        else:
            del self.fields['decision']
            del self.fields['comment']
            del self.fields['member']

    def clean_member(self):
        """The member the notification is for: an approved or pre-approved
        person, as when the notification came. Kept in self.membership."""
        from membership.billing import maventa  # here to prevent import loop
        number = self.cleaned_data.get('member')
        if number is None:
            self.membership = None
            return None
        if number == self.notification.membership_id:
            # Not changed: a notification can be dismissed or kept longer
            # also after its member has stopped being an approved member
            self.membership = self.notification.membership
            return number
        self.membership = maventa.einvoice_person_member(number)
        if self.membership is None:
            raise forms.ValidationError(_('No approved or pre-approved person member has this number.'))
        return number

    def clean(self):
        cleaned_data = super(EinvoiceNotificationForm, self).clean()
        if cleaned_data.get('decision') == 'approve' and 'member' in self.fields and self.membership is None:
            self.add_error('member', _('Give the member the e-invoices are for.'))
        cleaned_data['comment'] = ' '.join((cleaned_data.get('comment') or '').split())
        if cleaned_data.get('decision') == 'approve' and not cleaned_data['comment']:
            self.add_error('comment', _('Write in the comment who ordered the e-invoice and why '
                                        'it is accepted.'))
        return cleaned_data


class PersonContactForm(PersonBaseContactForm, BaseContactForm):
    pass


class PersonApplicationForm(PersonContactForm, PersonMembershipForm, ServiceForm):
    pass


class ApplicationSections(object):
    """Groups the fields of an application form into sections, for the form
    page and for the read-only confirmation page. Used by the organization
    and the supporting member application forms."""

    # (key, title, introduction, field names, wide layout)
    SECTIONS = ()

    REVIEWED_WITH_INVOICING = ('einvoice', 'references', 'billing_address')

    def sections(self):
        """The fields grouped for the form page"""
        return [{'key': key, 'title': title, 'intro': intro, 'wide': wide,
                 'fields': [self[name] for name in names]}
                for key, title, intro, names, wide in self.SECTIONS]

    def review_sections(self):
        """What was filled in, grouped for the read-only confirmation page.

        Addresses are shown as one block and the services as one list, the
        way a person reads them, and empty optional sections are left out.
        """
        d = self.cleaned_data

        def address(prefix=''):
            if not d.get(prefix + 'street_address'):
                return ''
            lines = [d[prefix + 'street_address'],
                     '%s %s' % (d[prefix + 'postal_code'], d[prefix + 'post_office'])]
            if d.get('country') not in ('Finland', 'Suomi'):
                lines.append(d['country'])
            return '\n'.join(lines)

        services = [name for field, name in (('mysql_database', _('MySQL database')),
                                             ('postgresql_database', _('PostgreSQL database')),
                                             ('login_vhost', _('Website at account.kapsi.fi')))
                    if d.get(field)]
        special = {
            'address': [(_('Postal address'), address())],
            'billing_address': [(_('Invoicing postal address'), address('billing_'))],
            'invoicing': [(_('Invoicing e-mail'), d.get('billing_email')),
                          (_('Bills are sent'),
                           _('As e-invoices, once sending them starts. Until then by e-mail.')
                           if d.get('einvoice_address') else _('By e-mail'))],
            'services': [(_('Services'), '\n'.join(str(name) for name in services))],
        }

        sections = []
        for key, title, intro, names, wide in self.SECTIONS:
            if key in special:
                rows = special[key]
            else:
                rows = [(self.fields[name].label, d.get(name)) for name in names]
            rows = [{'label': label, 'value': value} for label, value in rows if value not in (None, '', False)]
            if not rows:
                continue
            if key in self.REVIEWED_WITH_INVOICING:
                # Everything about invoicing is read as one box
                [section for section in sections if section['key'] == 'invoicing'][0]['rows'] += rows
            else:
                sections.append({'key': key, 'title': title, 'rows': rows})
        return sections

    def check_finnish_postal_codes(self, *fields):
        d = self.cleaned_data
        if d.get('country') in ('Finland', 'Suomi'):
            for field in fields:
                if d.get(field) and re.match(r"^[\d]{5}$", d[field]) is None:
                    self.add_error(field, _("Postal codes in Finland must consist of 5 numbers."))


class OrganizationApplicationForm(ApplicationSections, forms.Form):
    """Membership application of an organization, on one page.

    Everything about invoicing is a field of its own, because invoices
    are made by a program and nobody reads free text when billing.
    """

    # Organization
    organization_name = forms.CharField(max_length=128, min_length=5, label=_('Organization name'),
                                        help_text=_('The official name, as in the register'))
    organization_registration_number = OrganizationRegistrationNumber(
        label=_('Business ID'), help_text=_('For example 1234567-8'))
    municipality = forms.CharField(max_length=30, min_length=2, label=_('Home municipality'),
                                   help_text=_('Place where your organization is registered to'))
    street_address = StreetAddressField(min_length=4, label=_('Street address'),
                                        error_messages={'required': _('Street address required.')})
    postal_code = forms.RegexField(regex='^[a-zA-Z0-9-]{2,10}$', label=_('Postal code'),
                                   error_messages={'required': _('Postal code required.')})
    post_office = forms.CharField(max_length=30, min_length=2, label=_('Post office'))
    country = forms.CharField(max_length=128, label=_('Country'), initial=_('Finland'))
    email = forms.EmailField(label=_('E-mail'), help_text=_('General address of the organization'))
    sms = PhoneNumberField(error_messages={'invalid': _('SMS number invalid.')}, label=_('Mobile number'),
                           help_text=_('The password of the user account is sent here by SMS. '
                                       'Also used for reminders of unpaid bills.'))
    extra_info = forms.CharField(label=_('Additional information'), widget=forms.Textarea(attrs={'cols': '40'}),
                                 required=False, max_length=1000,
                                 help_text=_('Questions or details for the board. Not for invoicing instructions.'))

    # Invoicing
    billing_email = forms.EmailField(label=_('Invoicing e-mail'),
                                     help_text=_('Bills are sent here unless you use e-invoices. '
                                                 'Payment reminders are always sent here.'))
    einvoice_address = forms.CharField(max_length=35, required=False, validators=[validate_einvoice_address],
                                       label=_('E-invoice address'),
                                       help_text=_('For example an OVT code or an IBAN-form address'))
    einvoice_operator = forms.CharField(max_length=35, required=False, validators=[validate_einvoice_operator],
                                        label=_('E-invoice operator'),
                                        help_text=_("The operator's code, for example 003721291126 or a bank's BIC"))
    buyer_reference = forms.CharField(max_length=35, required=False, validators=[validate_single_line],
                                      label=_('Buyer reference'))
    order_number = forms.CharField(max_length=35, required=False, validators=[validate_single_line],
                                   label=_('Order number'))
    accounting_reference = forms.CharField(max_length=35, required=False, validators=[validate_single_line],
                                           label=_('Accounting reference'))
    agreement_number = forms.CharField(max_length=35, required=False, validators=[validate_single_line],
                                       label=_('Agreement number'))
    contact_person = forms.CharField(max_length=70, required=False, validators=[validate_single_line],
                                     label=_('Contact person for invoices'))
    billing_street_address = StreetAddressField(required=False, label=_('Invoicing street address'))
    billing_postal_code = forms.RegexField(regex='^[a-zA-Z0-9-]{2,10}$', required=False,
                                           label=_('Invoicing postal code'))
    billing_post_office = forms.CharField(max_length=30, min_length=2, required=False,
                                          label=_('Invoicing post office'))
    # Technical contact
    tech_name = forms.CharField(max_length=60, min_length=2, required=False, label=_('Name'),
                                help_text=_('A person or a role, for example a shared mailbox'))
    tech_email = forms.EmailField(required=False, label=_('E-mail'))

    # Services
    unix_login = LoginField(label=_('UNIX Login'))
    mysql_database = forms.BooleanField(label=_('I want a MySQL database'), required=False)
    postgresql_database = forms.BooleanField(label=_('I want a PostgreSQL database'), required=False)
    login_vhost = forms.BooleanField(label=_('I want a login.kapsi.fi website'), required=False)

    # (key, title, introduction, field names, wide layout). The order and the
    # titles follow the person application form.
    SECTIONS = (
        ('organization', _('Organization details'), '',
         ['organization_name', 'organization_registration_number', 'municipality'], False),
        ('address', _('Postal address'), '',
         ['street_address', 'postal_code', 'post_office', 'country'], False),
        ('contact', _('Other contact details'), '',
         ['sms', 'email'], False),
        ('invoicing', _('Invoicing'), '',
         ['billing_email'], False),
        ('einvoice', _('E-invoice'),
         _('Optional. Fill in both fields to receive the bills as e-invoices and not by e-mail. '
           'Sending of e-invoices starts later; until then all bills are sent by e-mail.'),
         ['einvoice_address', 'einvoice_operator'], False),
        ('references', _('References on the invoice'),
         _('Optional. Fill in only what your invoice handling requires.'),
         ['buyer_reference', 'order_number', 'accounting_reference', 'agreement_number', 'contact_person'],
         False),
        ('billing_address', _('Invoicing postal address'),
         _('Optional. Paper reminders are sent here. Leave empty to use the address of the organization.'),
         ['billing_street_address', 'billing_postal_code', 'billing_post_office'], False),
        ('tech', _('Technical contact'),
         _('Optional. Who we contact about technical matters, and who can handle technical matters '
           'on behalf of the organization.'),
         ['tech_name', 'tech_email'], False),
        ('login', _('User account'), '',
         ['unix_login'], True),
        ('services', _('Services'), '',
         ['mysql_database', 'postgresql_database', 'login_vhost'], True),
        ('extra_info', _('Additional details'), '',
         ['extra_info'], True),
    )

    def both_or_neither(self, first, second, message):
        if bool(self.cleaned_data.get(first)) != bool(self.cleaned_data.get(second)) \
                and first not in self.errors and second not in self.errors:
            self.add_error(second if self.cleaned_data.get(first) else first, message)

    def clean_einvoice_address(self):
        return self.cleaned_data['einvoice_address'].replace(' ', '').upper()

    def clean_einvoice_operator(self):
        return self.cleaned_data['einvoice_operator'].replace(' ', '').upper()

    def clean(self):
        d = self.cleaned_data
        self.check_finnish_postal_codes('postal_code', 'billing_postal_code')

        self.both_or_neither('einvoice_address', 'einvoice_operator',
                             _('Give both the e-invoice address and the operator, or neither.'))
        self.both_or_neither('tech_name', 'tech_email',
                             _('Give both the name and the e-mail of the technical contact, or neither.'))

        billing_address = [d.get('billing_street_address'), d.get('billing_postal_code'),
                           d.get('billing_post_office')]
        if any(billing_address) and not all(billing_address):
            for field in ('billing_street_address', 'billing_postal_code', 'billing_post_office'):
                if not d.get(field) and field not in self.errors:
                    self.add_error(field, _('Fill in the whole invoicing address or leave it empty.'))
        return d

    def allocation_warning(self):
        """A warning text when more than one piece of allocation data is given"""
        if len([name for name in InvoicingDetails.ALLOCATION_FIELDS if self.cleaned_data.get(name)]) > 1:
            return _('An invoice can carry only one of these for automatic handling: buyer reference, order '
                     'number or accounting reference. You have filled in more than one. Please check '
                     'which one your invoice handling requires.')
        return None

    def warnings(self):
        return [warning for warning in (self.einvoice_address_warning(), self.allocation_warning()) if warning]

    def einvoice_address_warning(self):
        """A warning text when the address looks like an OVT code of another business ID"""
        address = self.cleaned_data.get('einvoice_address', '')
        business_id = self.cleaned_data.get('organization_registration_number', '').replace('-', '')
        if address.startswith('0037') and business_id and business_id not in address:
            return _('The e-invoice address starts with 0037 but does not contain your business ID. '
                     'Please check it.')
        return None


class SupportingOrganizationApplicationForm(OrganizationApplicationForm):
    """Supporting membership of an association, a company or another
    organization. A supporting member gets no user account, so there is no
    technical contact and there are no services."""

    SECTIONS = tuple(section for section in OrganizationApplicationForm.SECTIONS
                     if section[0] not in ('tech', 'login', 'services'))

    def __init__(self, *args, **kwargs):
        super(SupportingOrganizationApplicationForm, self).__init__(*args, **kwargs)
        for name in ('tech_name', 'tech_email', 'unix_login', 'mysql_database', 'postgresql_database',
                     'login_vhost'):
            del self.fields[name]
        self.fields['sms'].required = False
        self.fields['sms'].help_text = _('Optional. Used for reminders of unpaid bills.')


class SupportingPersonApplicationForm(ApplicationSections, PersonBaseContactForm):
    """Supporting membership of a person: no user account and no services,
    so only what the member register and billing need is asked."""

    municipality = forms.CharField(max_length=30, min_length=2, label=_('Home municipality'),
                                   help_text=_('Finnish municipality'))
    nationality = forms.CharField(max_length=30, min_length=5, label=_('Nationality'),
                                  initial=_('Finnish nationality'), help_text=_('Your nationality'))
    street_address = StreetAddressField(min_length=4, label=_('Street address'),
                                        error_messages={'required': _('Street address required.')})
    postal_code = forms.RegexField(regex='^[a-zA-Z0-9-]{2,10}$', label=_('Postal code'),
                                   error_messages={'required': _('Postal code required.')})
    post_office = forms.CharField(max_length=30, min_length=2, label=_('Post office'))
    country = forms.CharField(max_length=128, label=_('Country'), initial=_('Finland'))
    email = forms.EmailField(label=_('E-mail'), help_text=_('Bills and reminders are sent here.'))
    sms = PhoneNumberField(required=False, error_messages={'invalid': _('SMS number invalid.')},
                           label=_('Mobile number'),
                           help_text=_('Optional. Used for reminders of unpaid bills.'))
    extra_info = forms.CharField(label=_('Additional information'), widget=forms.Textarea(attrs={'cols': '40'}),
                                 required=False, max_length=1000,
                                 help_text=_('You can write additional questions or details here'))

    SECTIONS = (
        ('person', _('Personal details'), '',
         ['given_names', 'first_name', 'last_name', 'municipality', 'nationality'], False),
        ('address', _('Postal address'), '',
         ['street_address', 'postal_code', 'post_office', 'country'], False),
        ('contact', _('Other contact details'), '',
         ['sms', 'email'], False),
        ('extra_info', _('Additional details'), '',
         ['extra_info'], True),
    )

    def clean(self):
        self.check_finnish_postal_codes('postal_code')
        return self.cleaned_data
