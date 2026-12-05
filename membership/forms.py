# -*- coding: utf-8 -*-

import re
from django import forms
from django.conf import settings
from django.utils.translation import gettext_lazy as _

from services.models import Alias
from membership.models import Contact, InvoicingDetails, address_lines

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


class OrganizationRegistrationNumber(forms.RegexField):
    def __init__(self, *args, **kwargs):
        super(OrganizationRegistrationNumber, self).__init__(regex=r"^ *[\d]{7}-?\d *$",
                                                             min_length=8, max_length=20, *args, **kwargs)

    def clean(self, value):
        return super(OrganizationRegistrationNumber, self).clean(value).replace(" ", "")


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

    CHOICES = (('friend', _('From friend'),),('irc', _('From IRC'),),
               ('some',_('From social media'),),('advertisement',_('From advertisement')),
               ('event', _('From event')),('other', _('Other, what?')))
    poll = forms.ChoiceField(widget=forms.RadioSelect, choices=CHOICES, required=False)
    poll_other = forms.CharField(max_length=500, min_length=2,
                                   label=_('Where did you hear about as'),
                                   required=False,
                                   help_text=_('Other, where?'))

    email_forward = forms.CharField(min_length=2)
    public_memberlist = forms.BooleanField(
        label=_('My name (first and last name) and homepage can be shown in the public memberlist'), required=False)


class ServiceForm(forms.Form):
    mysql_database = forms.BooleanField(label=_('I want a MySQL database'), required=False)
    postgresql_database = forms.BooleanField(label=_('I want a PostgreSQL database'), required=False)
    login_vhost = forms.BooleanField(label=_('I want a login.kapsi.fi website'), required=False)
    unix_login = LoginField(label=_('UNIX Login'))


class OrganizationMembershipForm(forms.Form):
    nationality = forms.CharField(max_length=30, min_length=5,
                                  label=_('Nationality'),
                                  initial=_('Finnish nationality'),
                                  help_text=_('Home country of your organization'))
    municipality = forms.CharField(max_length=30, min_length=2,
                                   label=_('Home municipality'),
                                   help_text=_('Place where your organization is registered to'))
    organization_registration_number = OrganizationRegistrationNumber(
                                 label=_('Business ID'),
                                 required=True,
                                 help_text=_('Business ID given by Patentti- ja rekisterihallitus'))
    extra_info = forms.CharField(label=_('Additional information'),
                                 widget=forms.Textarea(attrs={'cols': '40'}),
                                 required=False,
                                 help_text=_('You can write additional questions or details here'),
                                 max_length=1000)
    public_memberlist = forms.BooleanField(
        label=_('Organization information (name and homepage) can be shown in the public memberlist'), required=False)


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
    homepage = forms.URLField(required=False,
                              label=_('Homepage'),
                              help_text=_('Homepage for the public member list'))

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
        exclude = ('membership',)

    # A person's e-invoice address is a bank account number that only the
    # member's own bank may give us, in the order the member makes there.
    # An administrator can end or pause the e-invoice, never start or
    # redirect it.
    PERSON_LOCKED = ('einvoice_address', 'einvoice_operator')
    # When e-invoicing started and ended: kept by the system, not typed
    VALIDITY_FIELDS = ('active_since', 'cancelled_on')

    def __init__(self, *args, **kwargs):
        super(InvoicingDetailsForm, self).__init__(*args, **kwargs)
        self.is_person = self.instance.membership.organization_id is None
        for name in self.VALIDITY_FIELDS:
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
                if not cleaned_data.get('cancelled_on'):
                    cleaned_data['cancelled_on'] = datetime.now().date()
        return cleaned_data


class OrganizationBaseContactForm(forms.Form):
    organization_name = forms.CharField(max_length=50, min_length=6, label=_('Organization name'))


class PersonContactForm(PersonBaseContactForm, BaseContactForm):
    pass


class OrganizationContactForm(OrganizationBaseContactForm, BaseContactForm):
    pass


class PersonApplicationForm(PersonContactForm, PersonMembershipForm, ServiceForm):
    pass


class OrganizationApplicationForm(OrganizationContactForm, OrganizationMembershipForm):
    pass
