# -*- coding: utf-8 -*-

from django import template

from membership.models import address_lines

register = template.Library()


@register.filter
def address_one_line(street_address):
    """A street address of several lines on one line, for plain text messages"""
    return ', '.join(address_lines(street_address))
