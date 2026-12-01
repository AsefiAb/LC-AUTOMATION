import re
import unittest
from datetime import date, timedelta

from lxml import etree as ET

import sheet_calendar
from workbooks import S

NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
EPOCH = date(1899, 12, 30)
SETTINGS = sheet_calendar.settings_from({'fiscal_calendar': {
    'year_start': '2025-12-30', 'week_days': 7, 'period_days': 28, 'year_days': 364, 'normalize_from': '2026-11-03'}})
FIRST = date(2026, 10, 20)  # Row 10; two stores in E and F.


def row_xml(number, day, cells):
    serial = (day - EPOCH).days
    body = f'<c r="C{number}"><f>C{number - 1}+1</f><v>{serial}</v></c><c r="D{number}"><f>C{number}</f><v>{serial}</v></c>'
    for column in sorted(cells, key=lambda name: (len(name), name)):
        body += f'<c r="{column}{number}" s="3"><f>{cells[column]}</f><v>0</v></c>'
    return f'<row r="{number}">{body}</row>'


def good(number, day):
    """A correct hand-built row: G total | I,J,K weekly | M,N,O period | Q,R,S yearly."""
    above = number - 1
    week = (day - date(2025, 12, 30)).days % 7 == 0
    period = (day - date(2025, 12, 30)).days % 28 == 0
    cells = {'G': f'SUM(E{number}:F{number})'}
    for group, restart, marker in (('IJK', week, None), ('MNO', period, 'B'), ('QRS', False, 'A')):
        for column, source in zip(group, ('E', 'F', 'G')):
            if restart:
                cells[column] = f'{source}{number}'
            elif marker:
                cells[column] = f'IF(${marker}{number}&lt;&gt;${marker}{above},{source}{number},{source}{number}+{column}{above})'
            else:
                cells[column] = f'{column}{above}+{source}{number}'
    return cells


def sheet(rows):
    return ET.fromstring(f'<worksheet xmlns="{NS}"><sheetData>{"".join(rows)}</sheetData></worksheet>')


def formulas(root, number):
    row = root.find(f'.//{S}row[@r="{number}"]')
    return {re.match(r'[A-Z]+', c.get('r'))[0]: c.find(S + 'f').text for c in row.findall(S + 'c') if c.find(S + 'f') is not None}


class CalendarTests(unittest.TestCase):
    def build(self, change=None, days=30):
        rows = []
        for i in range(days):
            number, day = 10 + i, FIRST + timedelta(days=i)
            cells = good(number, day)
            if change:
                change(number, day, cells)
            rows.append(row_xml(number, day, cells))
        return sheet(rows)

    def test_rows_already_on_the_calendar_are_left_alone_except_group_totals(self):
        root = self.build()
        before = ET.tostring(root)
        written = sheet_calendar.normalize(root, [], False, 2, SETTINGS)
        # Only group TOTAL columns become sums of their store columns: all three from the
        # start date, and the yearly one from the fiscal year's start (the first row has
        # no row above it here, so it is skipped).
        self.assertEqual(written, sum(3 if FIRST + timedelta(days=i) >= date(2026, 11, 3) else 1 for i in range(1, 30)))
        self.assertEqual(formulas(root, 26)['K'], 'SUM(I26:J26)')
        self.assertEqual(formulas(root, 26)['I'], 'I25+E26')
        self.assertEqual(sheet_calendar.normalize(root, [], False, 2, SETTINGS), 0)  # A second pass changes nothing.
        self.assertNotEqual(before, ET.tostring(root))

    def test_restarts_move_to_the_calendar_and_missing_formulas_are_filled(self):
        def spoil(number, day, cells):
            if day == date(2026, 11, 4):   # A second weekly restart on Wednesday.
                cells['I'], cells['J'] = f'E{number}', f'F{number}'
            if day == date(2026, 11, 3):   # The period never restarted on its first day.
                cells['M'] = f'IF($B{number}&lt;&gt;$B{number - 1},E{number},E{number}+M{number - 1})'
            if day == date(2026, 11, 9):   # Period restarted on the wrong day; a yearly cell reads another sheet.
                cells['N'], cells['Q'] = f'F{number}', f'IF($A{number}&lt;&gt;$A{number - 1},Trans!E{number},Trans!E{number}+Q{number - 1})'
            if day >= date(2026, 11, 12):  # Rows with a date and nothing else.
                cells.clear()
        root = self.build(spoil)
        sheet_calendar.normalize(root, [], False, 2, SETTINGS)
        self.assertEqual(formulas(root, 25)['I'], 'I24+E25')                       # Wed Nov 4 adds to Tuesday.
        self.assertEqual(formulas(root, 24)['M'], 'E24')                           # Tue Nov 3 starts period 12.
        self.assertEqual(formulas(root, 30)['N'], 'IF($B30<>$B29,F30,F30+N29)')    # Nov 9 continues the period.
        self.assertEqual(formulas(root, 30)['Q'], 'IF($A30<>$A29,E30,E30+Q29)')
        filled = formulas(root, 38)                                                # Tue Nov 17: week restarts only.
        self.assertEqual((filled['G'], filled['I'], filled['K'], filled['M'], filled['Q'], filled['S']),
                         ('SUM(E38:F38)', 'E38', 'SUM(I38:J38)', 'IF($B38<>$B37,E38,E38+M37)',
                          'IF($A38<>$A37,E38,E38+Q37)', 'SUM(Q38:R38)'))
        self.assertEqual(root.find(f'.//{S}c[@r="I38"]').get('s'), '3')            # Style from the template row.
        self.assertIsNone(root.find(f'.//{S}c[@r="I25"]').find(S + 'v'))           # Stale cached value removed.

    def test_period_and_year_restart_on_their_first_days(self):
        root = self.build(days=75)  # Through Jan 2, 2027.
        sheet_calendar.normalize(root, [], False, 2, SETTINGS)
        dec1, dec29 = 10 + (date(2026, 12, 1) - FIRST).days, 10 + (date(2026, 12, 29) - FIRST).days
        self.assertEqual((formulas(root, dec1)['I'], formulas(root, dec1)['M']), (f'E{dec1}', f'E{dec1}'))
        self.assertTrue(formulas(root, dec1)['Q'].startswith('IF($A'))             # The year continues on Dec 1.
        self.assertEqual([formulas(root, dec29)[c] for c in 'IMQ'], [f'E{dec29}'] * 3)  # New week, period and year.

    def test_unfamiliar_layout_is_not_touched(self):
        def odd(number, day, cells):
            cells.pop('O', None)   # The period group is one column short.
        root = self.build(odd)
        before = ET.tostring(root)
        self.assertEqual(sheet_calendar.normalize(root, [], False, 2, SETTINGS), 0)
        self.assertEqual(before, ET.tostring(root))

    def test_settings_must_describe_whole_weeks_from_a_period_start(self):
        with self.assertRaises(ValueError):
            sheet_calendar.settings_from({'fiscal_calendar': {'year_start': '2025-12-30', 'normalize_from': '2026-11-04'}})
        with self.assertRaises(ValueError):
            sheet_calendar.settings_from({'fiscal_calendar': {'year_start': '2025-12-30', 'normalize_from': '2026-11-03', 'period_days': 30}})
        self.assertIsNone(sheet_calendar.settings_from({}))


if __name__ == '__main__':
    unittest.main()
