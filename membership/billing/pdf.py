# -*- coding: utf-8 -*-

"""
Code to make pdf bills and reminders
"""

from membership.reference_numbers import barcode_4, epc_qr_payload
from membership.utils import group_iban, group_reference

from django.conf import settings

import os
from decimal import Decimal
from datetime import datetime, timedelta

from reportlab.pdfgen import canvas
from reportlab.lib.units import cm
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.graphics.barcode import code128, qr

from email import utils as emailutils

import locale

PROJECT_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), '../..//'))

# One clear typeface for the whole document. Liberation Sans has the same
# metrics as Arial and Helvetica and a free licence (SIL OFL).
pdfmetrics.registerFont(TTFont('LiberationSans', os.path.join(settings.FONT_PATH, 'LiberationSans-Regular.ttf')))
pdfmetrics.registerFont(TTFont('LiberationSans-Bold', os.path.join(settings.FONT_PATH, 'LiberationSans-Bold.ttf')))

LOGO = os.path.join(settings.IMG_PATH, 'kapsi-logo.jpg')
LOGO_WIDTH_CM = 3.0


def print_logo():
    """The logo as a pure black and white image of 300 dpi at its printed size.

    Letters are printed in black and white without greys, and the print
    service turns any grey into a coarse raster. The logo's grey tagline is
    therefore made solid black first, so its thin strokes survive, and the
    picture is then scaled and cut to black and white. The print service
    also wants no image above 300 dpi. Returns the image and its height in cm.
    """
    global _print_logo
    if _print_logo is None:
        from PIL import Image
        image = Image.open(LOGO).convert('L')
        image = image.point(lambda value: 0 if value < 205 else 255)
        width = int(round(LOGO_WIDTH_CM / 2.54 * 300))
        height = int(round(width * image.size[1] / float(image.size[0])))
        image = image.resize((width, height), Image.LANCZOS)
        image = image.point(lambda value: 255 if value > 150 else 0).convert('1')
        _print_logo = (ImageReader(image), LOGO_WIDTH_CM * height / float(width))
    return _print_logo


_print_logo = None


# Unit is centimeter from left upper corner of page

# The top left corner of the first page has to match the window envelope of
# the print service. The two services place the recipient's address at
# different heights, so one layout can't serve both.
#
# postita: Postita.fi letter template. Safe area 110 x 85 mm. Sender in the
#   box 20-85 mm from the left and 10-30 mm from the top, recipient in the box
#   20-85 mm and 40-60 mm. The strip between them is for Posti's marking.
# ipost-jys: Posti's iPost layout design instructions 9.8.2021 together with
#   the additions of Jakeluyhtiö Suomi (JYS), as Maventa's print service
#   requires them: the letter is carried by either company, and the sender
#   can't choose which. Reserved area 110 x 100 mm. Sender in the box 21-80 mm
#   and 20-45 mm, recipient in the box 21-93 mm and 54-74 mm. Under the
#   recipient, 20-94 mm and 75-83 mm, JYS prints its codes: in Posti's own
#   drawing the recipient's box reaches 85 mm, but that part can't be used.
#   The top 17 mm of the page is empty, so the logo is outside the window, on
#   the right.
PRINT_LAYOUTS = {
    'postita': {
        'sender': (1.8, 1.45),
        'sender_width': 6.2,
        'recipient': (1.8, 4.4),
        'recipient_width': 6.4,
        # For the example bill: (label, left, top, right, bottom) in mm from
        # the corner of the page, and the empty margins (top, right, bottom, left)
        'reserved': ('Turva-alue: vain osoitteet', 0, 0, 110, 85),
        'boxes': [('Lähettäjä', 20, 10, 85, 30), ('Vastaanottaja', 20, 40, 85, 60)],
        'keep_empty': [('Postin maksumerkintä', 20, 30, 85, 40)],
        'margins': (0, 0, 0, 0),
    },
    'ipost-jys': {
        'sender': (1.9, 2.4),
        'sender_width': 5.6,
        # The first line's capital letters begin at 54 mm, and the fifth line
        # stands on 73.6 mm
        'recipient': (1.9, 5.67),
        'recipient_width': 7.1,
        'reserved': ('Varattu alue: vain osoitteet', 0, 0, 110, 100),
        'boxes': [('Lähettäjä', 21, 20, 80, 45), ('Vastaanottaja', 21, 54, 93, 74)],
        'keep_empty': [('', 80, 25, 95, 55), ('JYS:n koodit', 20, 75, 94, 83)],
        'margins': (17, 4, 3, 3),
        # Marks the print house adds itself, measured from the drawing of the
        # instructions of 8.2.2024: (label, left, top, right, bottom)
        'marks': [('Kuoritus', 193.4, 4.2, 200.7, 11.5),
                  ('Postimaksu ja seuranta', 82.5, 43.2, 92.3, 52.8),
                  ('Tarkistuskoodi', 84.8, 75.0, 89.7, 79.9)],
        # The letter service data line in the right margin: text and where it starts
        'data_line': ('000000  iPost  240103  1200  12345678  abcdef        2      c1/2    1/1      DEFF    TESTÄ00001',
                      206.2, 85.1),
    },
}


def get_print_layout():
    return PRINT_LAYOUTS[getattr(settings, 'PDF_PRINT_LAYOUT', 'ipost-jys')]


# The recipient's address follows Posti's guide for machine-sorted mail
# (Konelajiteltavien lähetysten opas 2024, page 7): every line in the same
# size of 10-12 points with the same line spacing, and no bold, underlining
# or italics. So an address with too many lines is not made smaller to fit.
RECIPIENT_FONT = 'LiberationSans'
RECIPIENT_FONT_SIZE = 10
RECIPIENT_LINE_SPACING = 1.2


# Spellings that mean a domestic address. The country is not written on
# domestic mail.
DOMESTIC_COUNTRY_NAMES = ('', 'suomi', 'finland', 'fi')


def recipient_name_lines(membership):
    """The name lines of the address, following Posti's and Kielitoimisto's
    instructions: the member first, then on its own line whoever receives the
    bills for the member. For a person that line starts with c/o; c/o is not
    used with organizations."""
    own = membership.primary_contact()
    lines = [membership.name()]

    def person_name(contact):
        return ('%s %s' % (contact.first_name, contact.last_name)).strip()

    if own is not None and own.organization_name and person_name(own):
        lines.append(person_name(own))
    billing = membership.billing_contact
    if billing is not None and billing.name() and billing.name() != membership.name():
        prefix = '' if membership.organization else 'c/o '
        lines.append(prefix + billing.name())
        if billing.organization_name and person_name(billing):
            lines.append(person_name(billing))
    return [line for line in lines if line]



def text_width(text, size, bold=False, font=RECIPIENT_FONT):
    """Width of the text in centimetres at the given size in points."""
    return pdfmetrics.stringWidth(text, font + ('-Bold' if bold else ''), size) / cm


def wrap_text(text, size, width, bold=False, font=RECIPIENT_FONT):
    """Split the text to lines no wider than width centimetres. Breaks
    between words; a word that alone is too wide is cut."""
    lines, line = [], ''
    for word in text.split():
        while text_width(word, size, bold, font) > width:
            if line:
                lines.append(line)
                line = ''
            cut = len(word) - 1
            while cut > 1 and text_width(word[:cut], size, bold, font) > width:
                cut -= 1
            lines.append(word[:cut])
            word = word[cut:]
        candidate = ('%s %s' % (line, word)).strip()
        if line and text_width(candidate, size, bold, font) > width:
            lines.append(line)
            line = word
        else:
            line = candidate
    if line:
        lines.append(line)
    return lines or ['']


def recipient_address_data(membership):
    """The parts of the address a bill of the member is sent to."""
    contact = membership.billing_address_contact()
    return {
        'name': "\n".join(recipient_name_lines(membership)),
        'address': contact.street_address,
        'postal_code': contact.postal_code,
        'postal_office': contact.post_office.upper(),
        'country': ('' if contact.country.strip().lower() in DOMESTIC_COUNTRY_NAMES
                    else contact.country.strip().upper()),
    }


def printed_address_lines(data, layout=None):
    """The lines of the recipient's address as they are printed: a line too
    wide for the window of the envelope is folded."""
    layout = layout or get_print_layout()
    address = data['name'].splitlines() + data['address'].splitlines() + [
        "%(postal_code)s %(postal_office)s" % data, data['country']]
    lines = []
    for line in address:
        if line.strip():
            lines += wrap_text(line.strip(), RECIPIENT_FONT_SIZE, layout['recipient_width'])
    return lines


def recipient_address_room(layout=None):
    """How many lines of address fit in the recipient's box of the layout."""
    layout = layout or get_print_layout()
    first_line, bottom = layout['recipient'][1], layout['boxes'][1][4] / 10.0
    spacing = RECIPIENT_FONT_SIZE * RECIPIENT_LINE_SPACING / 72 * 2.54
    return int((bottom - first_line) / spacing + 0.001) + 1


def recipient_address_overflow(membership):
    """None when the member's address fits in the window of the envelope.
    Otherwise the printed lines and how many of them fit."""
    if membership.billing_address_contact() is None:
        return None
    lines = printed_address_lines(recipient_address_data(membership))
    room = recipient_address_room()
    if len(lines) <= room:
        return None
    return lines, room

# TODO: Unittests for pdf


def qr_modules(payload):
    """The squares of a QR code as rows of booleans, True for a dark square.
    The squares are drawn one by one on the page: the library's own drawing
    would refer to a font that is not embedded."""
    widget = qr.QrCodeWidget(payload, barLevel='M')
    widget.getBounds()  # builds the code
    code = widget.qr
    count = code.getModuleCount()
    return [[bool(code.isDark(row, column)) for column in range(count)] for row in range(count)]


def get_billing_email():
    return emailutils.parseaddr(settings.BILLING_FROM_EMAIL)[1]


# noinspection SpellCheckingInspection
class PDFTemplate(object):
    __type__ = 'invoice'
    title = 'Lasku'

    def __init__(self, filehandle, cycle=None):
        """
        :param filehandle: Filename or file-like object
        :param cycle: optional billingcycle object
        """
        self._dpi = 300.0
        self._scale = float(self._dpi / 72.0)
        self.size = (self.scale(A4[0], False), self.scale(A4[1], False))
        self.font_size = 12
        self.font = 'LiberationSans'
        self.marginleft = 1.0 * cm
        self.margintop = 0.0 * cm
        self._filehandle = filehandle
        self.data = {}
        self.page_count = 0
        self.reset()
        if cycle:
            self.addCycle(cycle)

    def scale(self, n, fromcm=True):
        if fromcm:
            return float(n) * self._scale * cm
        return float(n) * self._scale

    def reset(self):
        # initialFontName: otherwise the file refers to Helvetica, which is not
        # embedded, and print services require every font to be embedded
        self.canvas = canvas.Canvas(self._filehandle, pagesize=A4,
                                    bottomup=1, initialFontName=self.font)

    def addCycle(self, cycle, payments=None):
        self.canvas.scale(72.0 / self._dpi, 72.0 / self._dpi)
        self.createData(cycle, payments=payments)
        self.addTemplate()
        self.addContent()
        self.canvas.showPage()
        self.page_count += 1

    def addBill(self, bill, payments=None):
        self.canvas.scale(72.0 / self._dpi, 72.0 / self._dpi)
        self.createData(cycle=bill.billingcycle, bill=bill, payments=payments)
        self.addTemplate()
        self.addContent()
        self.canvas.showPage()
        self.page_count += 1

    def addCycles(self, cycles, payments=None):
        for cycle in cycles:
            self.addCycle(cycle, payments=payments)

    def real_y(self, y):
        y = self.scale(y)
        y = (self.size[1] - float(y))
        return y

    def real_x(self, x):
        x = self.scale(x)
        return (x) + self.marginleft

    def drawImage(self, x, y, width, height, image):
        x = self.real_x(float(x))
        y = self.real_y(float(y))
        width = self.scale(width)
        height = self.scale(height)
        self.canvas.drawImage(image, x, (y - height), width, height)

    def drawVerticalStroke(self, startx, starty, length,
                           r=0.0, g=0.0, b=0.0, width=1):
        self.canvas.setStrokeColorRGB(r, g, b)
        self.canvas.setLineWidth(width)
        starty = self.real_y(starty)
        startx = self.real_x(startx)
        length = self.scale(length)
        self.canvas.line(startx, starty, startx, starty + length)

    def drawHorizontalStroke(self, startx, starty, length,
                             r=0.0, g=0.0, b=0.0, width=1):
        self.canvas.setStrokeColorRGB(r, g, b)
        self.canvas.setLineWidth(width)
        starty = self.real_y(starty)
        startx = self.real_x(startx)
        length = self.scale(length)
        self.canvas.line(startx, starty, startx + length, starty)

    def drawString(self, x, y, line, font=None, size=None, alignment="left", flip=False):
        if font is None:
            font = self.font
        if size is None:
            size = self.font_size
        size = self.scale(size, False)
        if line.startswith('<b>') and line.endswith("</b>"):
            line = self._strip_format(line)
            self.canvas.setFont("%s-Bold" % font, size)
        else:
            self.canvas.setFont(font, size)
        if flip:
            self.canvas.rotate(90)
            y = -1 * self.scale(y)
        else:
            y = self.real_y(y)
        x = self.real_x(x)
        if alignment == 'left':
            self.canvas.drawString(x, y, line)
        elif alignment == 'center':
            self.canvas.drawCentredString(x, y, line)
        elif alignment == 'right':
            self.canvas.drawRightString(x, y, line)
        else:
            raise RuntimeError("Invalid alignment %s" % alignment)
        if flip:
            self.canvas.rotate(-90)

    def drawBox(self, x, y, width, height, stroke=1):
        width = self.scale(width)
        height = self.scale(height)
        x = self.real_x(x)
        y = (self.real_y(y) - height)
        self.canvas.rect(x, y, width, height, fill=0, stroke=stroke)

    def _strip_format(self, line):
        if line.startswith('<b>'):
            line = line[3:-4]
        return line

    def _add_text(self, line, textobject, font, size):
        if line.startswith('<b>') and line.endswith("</b>"):
            line = self._strip_format(line)
            textobject.setFont("%s-Bold" % font, size)
        textobject.textLine(line)
        textobject.setFont(font, size)

    def drawTable(self, x, y, data, font=None, size=None):
        if font is None:
            font = self.font
        if size is None:
            size = self.font_size
        x = self.real_x(x)
        y = self.real_y(y)
        size = self.scale(size, False)
        keytextobject = self.canvas.beginText()
        valuetextobject = self.canvas.beginText()
        keytextobject.setFont(font, size)
        valuetextobject.setFont(font, size)
        longest_key = 0
        for key, value in data:
            if len(self._strip_format(key)) > longest_key:
                longest_key = len(self._strip_format(key))
        keytextobject.setTextOrigin(x, y)
        valuetextobject.setTextOrigin(x + (longest_key * size) / 1.8 + 10, y)
        for key, value in data:
            self._add_text(key, keytextobject, font, size)
            self._add_text(value, valuetextobject, font, size)
        self.canvas.drawText(keytextobject)
        self.canvas.drawText(valuetextobject)

    def drawText(self, x, y, text, font=None, size=None):
        if font is None:
            font = self.font
        if size is None:
            size = self.font_size
        size = self.scale(size, False)
        textobject = self.canvas.beginText()
        textobject.setFont(font, size)
        y = self.real_y(y)
        x = self.real_x(x)
        textobject.setTextOrigin(x, y)
        textobject.setTextRenderMode(0)
        for line in text.splitlines():
            self._add_text(line, textobject, font, size)
        self.canvas.drawText(textobject)

    def text_width(self, text, size, bold=False):
        return text_width(text, size, bold, self.font)

    def wrap(self, text, size, width, bold=False):
        return wrap_text(text, size, width, bold, self.font)

    # Helpers that take millimetres from the top left corner of the paper,
    # for the parts whose measurements come from a specification
    def mm_x(self, mm):
        return self.scale(mm / 10.0)

    def mm_y(self, mm):
        return self.size[1] - self.scale(mm / 10.0)

    def mm_line(self, x0, y0, x1, y1, width=0.5, dash=None):
        c = self.canvas
        c.saveState()
        c.setStrokeColorRGB(0, 0, 0)
        c.setLineWidth(self.scale(width / 10.0))
        if dash:
            c.setDash([self.scale(d / 10.0) for d in dash])
        c.line(self.mm_x(x0), self.mm_y(y0), self.mm_x(x1), self.mm_y(y1))
        c.restoreState()

    def mm_text(self, x, y, text, size=9, bold=False, align='left', rotate=False):
        c = self.canvas
        c.saveState()
        c.setFont(self.font + ('-Bold' if bold else ''), self.scale(size, False))
        c.translate(self.mm_x(x), self.mm_y(y))
        if rotate:
            c.rotate(90)
        if align == 'right':
            c.drawRightString(0, 0, text)
        elif align == 'center':
            c.drawCentredString(0, 0, text)
        else:
            c.drawString(0, 0, text)
        c.restoreState()

    def addCreditTransferForm(self):
        """The credit transfer form at the bottom of the page.

        A hybrid of two models of the same form:

        - Posti's own form EPL80820 (iPost EPL design guide, appendix), the
          one the print service itself produces: the places of the rows, of
          the two main columns, of the texts and of the bar code, measured
          from its sample.
        - Finance Finland's Tilisiirto-opas 26.8.2014, section 2.16: the
          dash-dot line on top, line weights 0.50 and 0.13 mm, the unbroken
          guide texts ("Allekirjoitus", "Viitenumero", "Förfallodag"), the
          title with its full stop, and no "PANKKI BANKEN".

        Where EPL80820 has the BIC there is the QR code, as Finance Finland's
        QR guide says. The guide texts are 6.5 pt, half a point under the
        guide's 7, so that "Allekirjoitus" fits on one line beside the title.
        """
        top = 195.5
        row_account, row_payee = 210.48, 225.55     # under the payee's account, under the payee
        row_reference, row_payer, row_amount = 251.71, 259.59, 268.31
        signature = 255.86
        left, right = 3.0, 203.1                    # the first 3 mm are the printer's
        labels, middle, values, euro = 20.4, 111.42, 128.0, 156.89
        line, thin, guide = 0.5, 0.13, 6.5

        self.mm_line(left, top, right, top, width=thin, dash=(3, 1, 0.5, 1))
        # Not across the right column: the QR code needs that space clear
        self.mm_line(left, row_account, middle, row_account, width=line)
        self.mm_line(left, row_payee, middle, row_payee, width=line)
        self.mm_line(middle, row_reference, right, row_reference, width=line)
        self.mm_line(left, row_payer, right, row_payer, width=line)
        self.mm_line(left, row_amount, right, row_amount, width=line)
        self.mm_line(labels, top, labels, row_payee, width=line)
        self.mm_line(labels, row_payer, labels, row_amount, width=line)
        self.mm_line(middle, top, middle, row_amount, width=line)
        self.mm_line(values, row_reference, values, row_amount, width=line)
        self.mm_line(euro, row_payer, euro, row_amount, width=line)
        self.mm_line(labels + 4, signature, middle - 2.5, signature, width=thin)

        def guide_texts(texts, first_line):
            for i, text in enumerate(texts):
                self.mm_text(labels - 0.9, first_line + i * 2.85, text, size=guide, align='right')

        guide_texts(["Saajan", "tilinumero", "Mottagarens", "kontonummer"], 199.6)
        guide_texts(["Saaja", "Mottagare"], 217.2)
        guide_texts(["Maksajan", "nimi ja", "osoite", "Betalarens", "namn och", "adress"], 230.5)
        guide_texts(["Allekirjoitus", "Underskrift"], 253.4)
        guide_texts(["Tililtä nro", "Från konto nr"], 263.3)
        self.mm_text(5.5, 257.8, "TILISIIRTO. GIRERING", size=8, bold=True, rotate=True)

        self.mm_text(21.8, 197.6, "IBAN", size=guide)
        self.mm_text(24, 205.3, "%s   %s" % (settings.BANK_NAME, group_iban(settings.IBAN_ACCOUNT_NUMBER)), size=9.5)
        for i, text in enumerate(["Kapsi Internet-käyttäjät ry", "Kaitoväylä 14 B 9", "90570 OULU"]):
            self.mm_text(24, 214.4 + i * 4.23, text, size=9.5)

        payer = self.data['name'].splitlines() + self.data['address'].splitlines() + [
            "%(postal_code)s %(postal_office)s" % self.data, self.data['country'], self.data['email'] or '']
        payer = [text.strip() for text in payer if text.strip()]
        # The lines are folded at the line that ends the payer's box, and the
        # size goes down until they all fit above the signature
        for size in (9.5, 9, 8.5, 8, 7.5, 7, 6.5, 6):
            lines = [part for text in payer for part in self.wrap(text, size, (middle - 2 - 24) / 10.0)]
            step = size * 0.43
            if 230.4 + (len(lines) - 1) * step <= 250.4:
                break
        first = 230.4 if size > 7 else 229.4
        for i, text in enumerate(lines):
            self.mm_text(24, first + i * step, text, size=size)

        self.mm_text(113.1, 254.6, "Viitenumero", size=guide)
        self.mm_text(113.1, 257.6, "Ref. nr", size=guide)
        self.mm_text(values + 3, 257.3, "%(reference_number)s" % self.data, size=10)
        self.mm_text(113.1, 263.1, "Eräpäivä", size=guide)
        self.mm_text(113.1, 266.2, "Förfallodag", size=guide)
        self.mm_text(values + 3, 265.9, "%(due_date)s" % self.data, size=10)
        self.mm_text(158.3, 262.6, "Euro", size=guide)
        self.mm_text(right - 4, 265.9, "%(pretty_sum)s" % self.data, size=10, align='right')

        terms = ["Maksu välitetään saajalle maksujenvälityksen ehtojen",
                 "mukaisesti ja vain maksajan ilmoittaman tilinumeron",
                 "perusteella.",
                 "Betalningen förmedlas till mottagaren enligt villkoren för",
                 "betalningsförmedling och endast till det kontonummer",
                 "som betalaren angivit."]
        for i, text in enumerate(terms):
            self.mm_text(152.9, 273.6 + i * 2.25 + (1.3 if i > 2 else 0), text, size=5.7)

        # Bank bar code where EPL80820 has it: bars from 20.9 mm, top at 279.7 mm
        barcode_string = barcode_4(settings.IBAN_ACCOUNT_NUMBER, self.data['reference_number'],
                                   self.data['barcode_due_date'], self.data['sum'])
        barcode = code128.Code128(str(barcode_string), barWidth=0.12 * cm, barHeight=4.5 * cm)
        barcode.drawOn(self.canvas, self.mm_x(20.9) - barcode.lquiet, self.mm_y(279.7) - barcode.barHeight)

        # QR code: its top right corner in the top right corner of the form,
        # two millimetres clear of everything else, dots of half a millimetre.
        # Drawn as runs of dark dots, to keep the page simple for the printer.
        rows = qr_modules(epc_qr_payload(settings.BIC_CODE, "Kapsi Internet-käyttäjät ry",
                                         settings.IBAN_ACCOUNT_NUMBER, self.data['sum'],
                                         self.data['reference_number'], self.data['barcode_due_date']))
        dot = self.mm_x(0.5)
        x0 = self.mm_x(right - 2) - len(rows) * dot
        y0 = self.mm_y(top + 2)
        self.canvas.saveState()
        self.canvas.setFillColorRGB(0, 0, 0)
        for row, columns in enumerate(rows):
            column = 0
            while column < len(columns):
                if columns[column]:
                    start = column
                    while column < len(columns) and columns[column]:
                        column += 1
                    self.canvas.rect(x0 + start * dot, y0 - (row + 1) * dot, (column - start) * dot, dot,
                                     stroke=0, fill=1)
                else:
                    column += 1
        self.canvas.restoreState()

    def createData(self, cycle, bill=None, payments=None):
        # TODO: use Django SHORT_DATE_FORMAT
        membercontact = cycle.membership.get_billing_contact()
        amount_paid = 0

        # Calculate vat; copied from models.Bill#render_as_text(self)
        vat = Decimal(cycle.get_vat_percentage()) / Decimal(100)
        if self.__type__ == 'reminder':
            amount_paid = cycle.amount_paid()
            sum = cycle.sum - amount_paid
            non_vat_amount = sum / (Decimal(1) + vat)
        else:
            sum = cycle.sum
            non_vat_amount = (cycle.sum / (Decimal(1) + vat))

        # How the first bill of the cycle went out, for the text of a reminder
        original_as_einvoice = ''
        first = cycle.first_bill()
        if first is not None and first.billdelivery_set.filter(route='I').exclude(status='R').exists():
            original_as_einvoice = ('verkkolaskuna' if cycle.membership.organization_id
                                    else 'e-laskuna verkkopankkiin')

        # Select due date. The bar code must carry the same date as the text.
        if self.__type__ == 'reminder':
            barcode_due_date = None
            due_date = "HETI"
        elif bill:
            barcode_due_date = bill.due_date
            due_date = bill.due_date.strftime("%d.%m.%Y")
        else:
            barcode_due_date = datetime.now() + timedelta(days=cycle.membership.bill_days_to_due())
            due_date = barcode_due_date.strftime("%d.%m.%Y")

        lineitems = []
        # ['1', 'Jäsenmaksu', '04.05.2010 - 04.05.2011', '32.74 €','7.26 €','40.00 €']
        cycle_start_date = cycle.start.strftime('%d.%m.%Y')
        cycle_end_date = cycle.end_date().strftime('%d.%m.%Y')
        lineitems.append([
            "Jäsenmaksu %s – %s" % (cycle_start_date, cycle_end_date),
            "1",
            "kpl",
            locale.format_string("%.2f", cycle.sum / (Decimal(1) + vat)),
            locale.format_string("%d", cycle.get_vat_percentage()),
            locale.format_string("%.2f", cycle.sum)
        ])
        # Note any payments attached
        if self.__type__ == 'reminder' and amount_paid > 0:
            lineitems.append(["Maksuja huomioitu yhteensä", "", "", "", "",
                              locale.format_string("%.2f", -amount_paid)])

        first_bill = cycle.first_bill()
        if bill:
            bill_id = bill.id
        elif first_bill:
            bill_id = first_bill.id
        else:
            bill_id = None
        if bill:
            date = bill.created
        else:
            date = datetime.now()
        if payments:
            latest_payment_date = payments.latest_payment_date()
            if latest_payment_date:
                latest_payments = min([payments.latest_payment_date(), datetime.now()])
            else:
                latest_payments = datetime(year=2003, month=1, day=1)
        else:
            latest_payments = datetime.now()
        from membership.models import InvoicingDetails  # here to prevent import loop
        references = []
        if cycle.membership.organization_registration_number:
            references.append(('Jäsenen Y-tunnus', cycle.membership.organization_registration_number))
        invoicing = InvoicingDetails.objects.filter(membership=cycle.membership).first()
        if invoicing is not None:
            for label, field in (('Ostajan viite', 'buyer_reference'), ('Tilausnumero', 'order_number'),
                                 ('Sopimusnumero', 'agreement_number'), ('Tiliöintiviite', 'accounting_reference'),
                                 ('Yhteyshenkilö', 'contact_person')):
                if getattr(invoicing, field):
                    references.append((label, getattr(invoicing, field)))

        self.data = {
            'vat_breakdown': (locale.format_string("%d", cycle.get_vat_percentage()),
                              locale.format_string("%.2f", non_vat_amount),
                              locale.format_string("%.2f", vat * non_vat_amount)),
            'references': references,
            'date': date.strftime("%d.%m.%Y"),
            'latest_payment_date': latest_payments.strftime('%d.%m.%Y'),
            'member_id': cycle.membership.id,
            'einvoice_info': cycle.membership.einvoice_info(),
            'original_as_einvoice': original_as_einvoice,
            'due_date': due_date,
            'barcode_due_date': barcode_due_date,
            'email': membercontact.email,
            'bill_id': bill_id,
            'vat': vat,
            'sum': sum,
            'pretty_sum': locale.format_string('%.2f', sum),
            'notify_period': '%d vrk' % (settings.REMINDER_GRACE_DAYS,),
            'lineitems': lineitems,
            'reference_number': group_reference(cycle.reference_number)
        }
        self.data.update(recipient_address_data(cycle.membership))

    def addTemplate(self):
        layout = get_print_layout()

        # Left: the sender and the recipient, in the boxes of the window envelope
        sender_x, sender_y = layout['sender']
        # No bold in the window of the envelope, in the sender's address either
        self.drawText(sender_x, sender_y, "Kapsi Internet-käyttäjät ry\nKaitoväylä 14 B 9\n90570 OULU", size=7)
        self.drawHorizontalStroke(sender_x, sender_y + 0.78, layout['sender_width'], width=2)

        # Every line alike, as Posti's sorting machines want them. An address
        # of too many lines runs out of the recipient's box: it is not sent
        # as a letter before it is shortened (see recipient_address_overflow).
        self.drawText(layout['recipient'][0], layout['recipient'][1],
                      "\n".join(printed_address_lines(self.data, layout)),
                      font=RECIPIENT_FONT, size=RECIPIENT_FONT_SIZE)

        # Right: the name of the document, the logo and the details of the bill
        left, right = 11.2, 18.8
        self.drawString(left, 2.3, "<b>%s</b>" % self.title, size=14)
        logo, logo_height = print_logo()
        self.drawImage(right - LOGO_WIDTH_CM, 1.75, LOGO_WIDTH_CM, logo_height, logo)
        self.drawHorizontalStroke(left, 3.55, right - left, width=2)
        details = []
        if self.data['bill_id']:
            details.append(('Laskunumero', '%(bill_id)s' % self.data))
        details += [('Päiväys', '%(date)s' % self.data),
                    ('Eräpäivä', '%(due_date)s' % self.data),
                    ('Viitenumero', '%(reference_number)s' % self.data),
                    ('Jäsennumero', '%(member_id)s' % self.data),
                    ('Huomautusaika', '%(notify_period)s' % self.data)]
        details += self.data['references']
        # A value that does not fit beside its label is first made smaller,
        # and if that is not enough, folded to lines of its own under the label
        rows = []
        for label, value in details:
            room = right - left - self.text_width(label, 8.5) - 0.3
            for size in (8.5, 8, 7.5, 7):
                if self.text_width(value, size) <= room:
                    rows.append((label, value, size))
                    break
            else:
                rows.append((label, '', 8.5))
                rows += [('', part, 8.5) for part in self.wrap(value, 8.5, right - left)]
        # Under the details, a box that tells how to get the bills as
        # e-invoices. Its room is taken from the rows above when there are many.
        info = self.data.get('einvoice_info')
        info_lines, info_height = [], 0
        if info:
            info_lines = self.wrap(info['text'], 7.5, right - left - 0.4)
            info_height = 0.62 + 0.31 * len(info_lines) + 0.12
        y = 4.0
        bottom = 10.0 - (info_height + 0.25 if info else 0)
        step = min(0.42, (bottom - y) / len(rows))
        for label, value, size in rows:
            self.drawString(left, y, label, size=8.5)
            self.drawString(right, y, value, size=size, alignment="right")
            y += step
        if info:
            top = y - step + 0.3
            self.canvas.setLineWidth(0.5)
            self.drawBox(left, top, right - left, info_height)
            self.drawString(left + 0.2, top + 0.42, "<b>%s</b>" % info['title'], size=8.5)
            self.drawText(left + 0.2, top + 0.8, "\n".join(info_lines), size=7.5)

        # The middle of the page follows Finance Finland's model invoice
        # (Tilisiirtolasku, versio 3): the rows under plain column headings,
        # the totals at the bottom right with the amount to pay in a box, and
        # the sender's details in columns at the foot. The VAT breakdown
        # is our addition, on the left of the totals.
        left, right = 1.0, 18.9
        columns = [(1.2, "left", "Tuotenimike"), (9.6, "right", "Määrä"), (10.1, "left", "Yksikkö"),
                   (14.0, "right", "Yksikköhinta"), (15.6, "right", "Alv. %"), (18.8, "right", "Yhteensä euroa")]
        self.drawHorizontalStroke(left, 10.45, right - left, width=3)
        for x, alignment, heading in columns:
            self.drawString(x, 10.82, heading, size=7.5, alignment=alignment)
        y = 11.4
        for item in self.data['lineitems']:
            for (x, alignment, heading), value in zip(columns, item):
                self.drawString(x, y, value, size=9.5, alignment=alignment)
            y += 0.45

        # Totals
        percent, base, tax = self.data['vat_breakdown']
        self.drawString(16.4, 16.55, "Arvonlisäveroton hinta yhteensä", size=7.5, alignment="right")
        self.drawString(18.8, 16.55, base, size=9.5, alignment="right")
        self.drawString(16.4, 16.95, "Arvonlisävero yhteensä", size=7.5, alignment="right")
        self.drawString(18.8, 16.95, tax, size=9.5, alignment="right")
        box_left, box_top, box_height = 10.4, 17.15, 0.72
        self.drawBox(box_left, box_top, right - box_left, box_height, stroke=1)
        self.drawVerticalStroke(13.2, box_top + box_height, box_height, width=3)
        self.drawVerticalStroke(16.6, box_top + box_height, box_height, width=3)
        self.drawString(box_left + 0.15, box_top + 0.27, "Viitenumero", size=6.5)
        self.drawString(box_left + 0.15, box_top + 0.6, "%(reference_number)s" % self.data, size=9.5)
        self.drawString(16.45, box_top + 0.48, "<b>Lasku yhteensä euroa</b>", size=7.5, alignment="right")
        self.drawString(18.8, box_top + 0.5, "<b>%(pretty_sum)s</b>" % self.data, size=10.5, alignment="right")

        # VAT breakdown: the base and the tax for the rate and, for a
        # tax-free bill, the reason, as on an e-invoice
        self.drawString(1.2, 16.55, "<b>ALV-erittely</b>", size=7.5)
        for x, heading, value in ((4.2, "Alv. %", percent), (6.6, "Veroton hinta", base), (8.6, "Vero", tax)):
            self.drawString(x, 16.55, heading, size=7.5, alignment="right")
            self.drawString(x, 16.95, value, size=9.5, alignment="right")
        note = getattr(settings, 'BILL_VAT_EXEMPTION_NOTE', '') if not self.data['vat'] else ''
        if note:
            self.drawString(1.2, 17.5, "Verottomuuden peruste: %s" % note, size=7.5)

        # The sender's details
        footer = [
            (1.2, ["Kapsi Internet-käyttäjät ry", "Kaitoväylä 14 B 9", "90570 OULU"]),
            (5.6, ["Sähköposti", get_billing_email(), "Yhdistysrekisterinumero %s" % settings.ORGANIZATION_REG_ID]),
            (10.6, ["Pankki %s" % settings.BANK_NAME, "IBAN %s" % group_iban(settings.IBAN_ACCOUNT_NUMBER),
                    "BIC %s" % settings.BIC_CODE]),
            (15.2, ["www.kapsi.fi", "Y-tunnus %s" % settings.BUSINESS_ID, "Kotipaikka Oulu"]),
        ]
        # One rule above, no lines between the rows: at this size ruled rows
        # crowd the text
        self.drawHorizontalStroke(left, 18.12, right - left, width=3)
        for x, texts in footer:
            for row, text in enumerate(texts):
                if x == 1.2 and row == 0:
                    text = "<b>%s</b>" % text
                self.drawString(x, 18.5 + row * 0.33, text, size=7)

        self.addCreditTransferForm()

    def addContent(self):
        pass

    def generate(self):
        self.canvas.save()


class PDFReminder(PDFTemplate):
    __type__ = 'reminder'
    title = 'Muistutus'

    def addContent(self):
        # A row for the payments already made pushes the text down. The room
        # comes from the gaps between the paragraphs.
        extra = len(self.data['lineitems']) - 1
        if self.data.get('original_as_einvoice'):
            original = """Alkuperäinen lasku on lähetetty %s.
Mikäli et ole saanut sitä, ota yhteyttä laskutukseen. Tarkistathan myös, että sähköpostiosoitteesi on oikein
jäsenrekisterissä (listattu maksajan tiedoissa alla).""" % self.data['original_as_einvoice']
        else:
            original = """Alkuperäinen lasku on lähetetty sähköpostilla.
Mikäli et ole saanut sitä, tarkistathan että sähköpostiosoitteesi on oikein jäsenrekisterissä
(listattu maksajan tiedoissa alla)."""
        self.drawText(1.2, 12.15 + 0.4 * extra,
                      "Hei! Tämä on muistutus puuttuvasta jäsenmaksusuorituksesta. " + original, size=9)
        self.drawText(1.2, 13.67 + 0.2 * extra, """Voit ottaa yhteyttä Kapsin laskutukseen osoitteeseen %s esimerkiksi jos tämä lasku on mielestäsi
virheellinen, haluat erota yhdistyksestä, haluat muuttaa yhteystietojasi, haluat sopia maksuaikataulusta tai sinulla on
muuta kysyttävää jäsenasioista.""" % (get_billing_email(),), size=9)

        self.drawText(1.2, 15.05 + 0.15 * extra, "<b>Muistutuksen maksamatta jättäminen johtaa jäsenpalveluiden lukitsemiseen ja "
                             "erottamiseen yhdistyksestä!</b>", size=9.5)
        self.drawText(1.2, 15.45 + 0.15 * extra, "Jos olet jo maksanut muistutuksen, tämä viesti on aiheeton. Olemme huomioineet meille "
                             "näkyvät jäsenmaksu-\nsuoritukset %(latest_payment_date)s asti." % self.data, size=9)


class PDFInvoice(PDFTemplate):
    __type__ = 'invoice'
    title = 'Lasku'

    def addContent(self):
        self.drawText(1.2, 12.6, "Voit ottaa yhteyttä Kapsin laskutukseen osoitteeseen %s esimerkiksi, jos"
                      % (get_billing_email(),), size=9.5)
        self.drawText(1.7, 13.15, "–  tämä lasku on mielestäsi virheellinen\n"
                                  "–  haluat erota yhdistyksestä\n"
                                  "–  haluat muuttaa yhteystietojasi\n"
                                  "–  haluat sopia maksuaikataulusta\n"
                                  "–  sinulla on muuta kysyttävää jäsenasioista.", size=9.5)


class PDFInvoicePreview(PDFInvoice):
    """An example bill for checking a member's billing details. Marked so it
    is not mistaken for a real bill. The areas of the print service's window
    envelope are drawn on it, so one sees that the addresses are where they
    must be and nothing else is in the protected areas."""

    def _mm(self, x, y):
        return self.scale(x / 10.0), self.size[1] - self.scale(y / 10.0)

    def _zone(self, label, left, top, right, bottom, colour, dash, fill=None, label_above=False):
        x0, y0 = self._mm(left, top)
        x1, y1 = self._mm(right, bottom)
        c = self.canvas
        c.saveState()
        c.setStrokeColorRGB(*colour)
        c.setLineWidth(self.scale(0.5, False))
        c.setDash(*dash)
        if fill:
            c.setFillColorRGB(*fill)
        c.rect(x0, y1, x1 - x0, y0 - y1, stroke=1, fill=1 if fill else 0)
        c.setFillColorRGB(*colour)
        c.setFont(self.font, self.scale(5, False))
        if label_above:
            c.drawString(x0, y0 + self.scale(1.5, False), label)
        else:
            c.drawString(x0 + self.scale(2, False), y1 + self.scale(2, False), label)
        c.restoreState()

    def addTemplate(self):
        layout = get_print_layout()
        red, blue, grey = (0.8, 0.1, 0.1), (0.1, 0.3, 0.8), (0.55, 0.55, 0.55)
        # Under the content: what has to stay empty, in light red
        for label, left, top, right, bottom in layout['keep_empty']:
            self._zone(label, left, top, right, bottom, red, (self.scale(2, False), self.scale(2, False)),
                       fill=(1.0, 0.92, 0.92))
        super(PDFInvoicePreview, self).addTemplate()
        self._zone(*(layout['reserved'] + (red, (self.scale(4, False), self.scale(3, False)))))
        for label, left, top, right, bottom in layout['boxes']:
            self._zone(label, left, top, right, bottom, blue, (1, 0), label_above=True)

        # What the print house adds itself: codes as grey squares, the data
        # line in the right margin, and the edges of the margins as lines
        for label, left, top, right, bottom in layout.get('marks', []):
            self._zone(label, left, top, right, bottom, grey, (1, 0), fill=(0.8, 0.8, 0.8), label_above=True)
        if 'data_line' in layout:
            text, x, y = layout['data_line']
            c = self.canvas
            c.saveState()
            c.setFillColorRGB(*grey)
            c.setFont(self.font, self.scale(6, False))
            c.translate(self.mm_x(x), self.mm_y(y))
            c.rotate(-90)
            c.drawString(0, 0, text)
            c.restoreState()
        top, right, bottom, left = layout['margins']
        dash = (self.scale(3, False), self.scale(2, False))
        c = self.canvas
        c.saveState()
        c.setStrokeColorRGB(*grey)
        c.setLineWidth(self.scale(0.5, False))
        c.setDash(*dash)
        if top:
            c.line(self.mm_x(110), self.mm_y(top), self.mm_x(210 - right), self.mm_y(top))
        if right:
            c.line(self.mm_x(210 - right), self.mm_y(top), self.mm_x(210 - right), self.mm_y(297 - bottom))
        if bottom:
            c.line(self.mm_x(left), self.mm_y(297 - bottom), self.mm_x(210 - right), self.mm_y(297 - bottom))
        if left:
            c.line(self.mm_x(left), self.mm_y(100), self.mm_x(left), self.mm_y(297 - bottom))
        c.restoreState()

    def addContent(self):
        super(PDFInvoicePreview, self).addContent()
        # The name of the document struck through, and what this is under it
        left = 11.2
        width = pdfmetrics.stringWidth(self.title, self.font + '-Bold', 14) / cm
        self.drawHorizontalStroke(left - 0.05, 2.14, width + 0.1, width=4)
        self.drawString(left, 2.95, "<b>Esikatselu</b>", size=14)
