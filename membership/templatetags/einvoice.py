# -*- coding: utf-8 -*-

import re

from django import template
from django.core.exceptions import ObjectDoesNotExist

register = template.Library()

# The e-invoice address of a person is an account number in the payer's own
# bank. Also found inside the messages of the operator.
ACCOUNT_NUMBER = re.compile(r'\b[A-Z]{2}\d{2}[0-9A-Z]{8,30}\b')


def shortened(address):
    """FI4941452835555555 -> FI***5555"""
    if len(address) <= 8:
        return address
    return '%s***%s' % (address[:2], address[-4:])


@register.filter
def short_for_person(text, membership):
    """The e-invoice address of a person shortened in a text, for lists. It
    comes from the payer's bank and can't be checked or corrected by us, so
    a list needs only enough of it to tell two addresses apart. The address
    of an organization is typed by us and is shown whole."""
    if not text or membership is None or membership.organization_id is not None:
        return text
    text = str(text)
    try:
        own = membership.invoicing_details.einvoice_address
    except ObjectDoesNotExist:
        own = ''
    if own:
        text = text.replace(own, shortened(own))
    return ACCOUNT_NUMBER.sub(lambda match: shortened(match.group(0)), text)
