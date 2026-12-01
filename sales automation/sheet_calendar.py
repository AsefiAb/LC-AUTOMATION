"""Keep the running totals of the daily sales sheets on the owner's fiscal calendar.

Each SALES/Trans sheet has, to the right of the store inputs:
  daily TOTAL | WEEKLY running totals | Period running totals | YEARLY running totals
(one column per store plus a TOTAL in each group). A running total either
restarts on a row (=E10) or adds to the row above (=N9+E10). The calendar is:
  week   = Tuesday to Monday (7 days)
  period = 4 weeks (28 days)
  year   = 13 periods (364 days), fiscal 2026 beginning Tuesday 2025-12-30
The sheets were maintained by hand, so restarts drifted (a second weekly restart
on Wednesdays, period restarts on other dates, rows with dates but no formulas).
From the configured start date onward this makes every dated row follow the
calendar. Only formulas are written, never a store input; a formula that already
agrees with the calendar is left exactly as it is.
"""
import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from lxml import etree as ET

from workbooks import S, cell_value, column_name, column_number, shift_formula, split_ref

REFS = re.compile(r"(?<![A-Za-z0-9_.$'])\$?([A-Z]{1,3})\$?(\d+)(?![A-Za-z0-9_(])")
GROUPS = (('week', 'week_days'), ('period', 'period_days'), ('year', 'year_days'))


def settings_from(config):
    """Validated calendar settings from config.json, or None when not configured."""
    value = (config or {}).get('fiscal_calendar')
    if not value:
        return None
    result = {'year_start': date.fromisoformat(value['year_start']),
              'normalize_from': date.fromisoformat(value['normalize_from'])}
    for key, expected in (('week_days', 7), ('period_days', 28), ('year_days', 364)):
        result[key] = int(value.get(key, expected))
        if result[key] <= 0 or result[key] % result['week_days']:
            raise ValueError('fiscal_calendar lengths must be whole weeks')
    if (result['normalize_from'] - result['year_start']).days % result['period_days']:
        raise ValueError('fiscal_calendar normalize_from must be the first day of a period')
    return result


def normalize(root, strings, date1904, store_count, settings):
    """Make dated rows from settings['normalize_from'] follow the calendar; returns cells written.

    Returns 0 without changing anything when the sheet does not have the expected
    four formula groups, so an unfamiliar layout is never rewritten.
    """
    data = root.find(S + 'sheetData')
    epoch = date(1904, 1, 1) if date1904 else date(1899, 12, 30)
    since, anchor = settings['normalize_from'], settings['year_start']

    def cells(row):
        return {split_ref(c.get('r'))[0]: c for c in row.findall(S + 'c')}

    def day_of(present):
        value = cell_value(present.get('C'), strings)
        if not re.fullmatch(r'\d{5}(?:\.0+)?', value):
            return None
        return epoch + timedelta(days=int(Decimal(value)))

    masters, dependents = {}, defaultdict(list)
    for cell in data.iter(S + 'c'):
        formula = cell.find(S + 'f')
        if formula is not None and formula.get('t') == 'shared':
            if (formula.text or '').strip():
                masters[formula.get('si')] = (split_ref(cell.get('r')), formula.text)
            else:
                dependents[formula.get('si')].append(cell)

    def text_of(cell):
        """The cell's formula as Excel evaluates it, None without one, False if unsupported."""
        formula = cell.find(S + 'f') if cell is not None else None
        if formula is None:
            return None
        text = formula.text or ''
        if formula.get('t') == 'shared' and not text.strip():
            if formula.get('si') not in masters:
                return False
            (master_column, master_row), text = masters[formula.get('si')]
            column, number = split_ref(cell.get('r'))
            return shift_formula(text, number - master_row, column_number(column) - column_number(master_column))
        return text if formula.get('t') in (None, 'shared') else False

    inputs = [column_name(column_number('E') + i) for i in range(store_count)]
    total = column_name(column_number('E') + store_count)
    dated = []
    for row in data.findall(S + 'row'):
        present = cells(row)
        day = day_of(present)
        if day is not None:
            dated.append((int(row.get('r')), day, row, present))
    # Layout from the fullest recent row before the start date.
    recent = [item for item in dated if since - timedelta(days=120) <= item[1] < since]
    if not recent:
        return 0

    def formula_columns(present):
        return [c for c in sorted(present, key=lambda n: (len(n), n))
                if c not in ('A', 'B', 'C', 'D') and c not in inputs and text_of(present[c])]
    template = max(recent, key=lambda item: (len(formula_columns(item[3])), item[0]))
    columns = formula_columns(template[3])
    runs = []
    for column in columns:
        if runs and column_number(column) == column_number(runs[-1][-1]) + 1:
            runs[-1].append(column)
        else:
            runs.append([column])
    if (len(runs) != 4 or runs[0] != [total] or any(len(run) != store_count + 1 for run in runs[1:])):
        return 0
    styles = {column: template[3][column].get('s') for column in columns}
    group_columns = dict(zip(('week', 'period', 'year'), runs[1:]))

    def set_formula(row, present, column, number, text):
        cell = present.get(column)
        if cell is None:
            cell = ET.Element(S + 'c', r=f'{column}{number}')
            if styles.get(column) is not None:
                cell.set('s', styles[column])
            later = [c for c in row.findall(S + 'c')
                     if column_number(split_ref(c.get('r'))[0]) > column_number(column)]
            if later:
                row.insert(row.index(later[0]), cell)
            else:
                row.append(cell)
            present[column] = cell
        old = cell.find(S + 'f')
        if old is not None and old.get('t') == 'shared' and (old.text or '').strip():
            # Other cells take this shared formula from here: give them their own text first.
            for other in dependents.pop(old.get('si'), []):
                resolved = text_of(other)
                formula = other.find(S + 'f')
                for name in ('t', 'si', 'ref'):
                    formula.attrib.pop(name, None)
                formula.text = resolved
            masters.pop(old.get('si'), None)
        for child in list(cell):
            cell.remove(child)
        cell.attrib.pop('t', None)  # Any cached result type goes with the cached value.
        ET.SubElement(cell, S + 'f').text = text
        return 1

    def refs(text):
        return {(column, int(number)) for column, number in REFS.findall(text)}

    # Year-to-date depends on every row since the fiscal year began, so that group
    # is checked from the start of the fiscal year containing normalize_from.
    year_from = anchor + timedelta(days=((since - anchor).days // settings['year_days']) * settings['year_days'])
    starts = {'week': since, 'period': since, 'year': min(since, year_from)}
    written, previous = 0, {number: day for number, day, _, _ in dated}
    for number, day, row, present in dated:
        if day < starts['year'] or previous.get(number - 1) != day - timedelta(days=1):
            continue  # Only rows that directly continue the row above.
        above = number - 1
        if day >= since:
            current = text_of(present.get(total))
            wanted = {(column, number) for column in inputs}
            if (current is False or not current or '!' in current or not current.upper().startswith('SUM(')
                    or refs(current) - wanted):
                written += set_formula(row, present, total, number, f'SUM({inputs[0]}{number}:{inputs[-1]}{number})')
        for (name, length_key) in GROUPS:
            if day < starts[name]:
                continue
            group = group_columns[name]
            restart = (day - anchor).days % settings[length_key] == 0
            marker = {'week': None, 'period': 'B', 'year': 'A'}[name]
            for index, column in enumerate(group):
                current = text_of(present.get(column))
                if index == store_count:
                    # A group's TOTAL is the sum of its store columns, so it can never drift from them.
                    text = f'SUM({group[0]}{number}:{group[-2]}{number})'
                    if not current or current.upper().replace('$', '').replace(' ', '') != text:
                        written += set_formula(row, present, column, number, text)
                    continue
                source = inputs[index]
                found = refs(current) if current else set()
                if current and '!' not in current:
                    if restart and found == {(source, number)}:
                        continue
                    allowed = {(column, above), (source, number)}
                    if marker:
                        allowed |= {(marker, number), (marker, above)}
                    if not restart and {(column, above), (source, number)} <= found <= allowed:
                        continue
                if restart:
                    text = f'{source}{number}'
                elif marker:
                    text = f'IF(${marker}{number}<>${marker}{above},{source}{number},{source}{number}+{column}{above})'
                else:
                    text = f'{column}{above}+{source}{number}'
                written += set_formula(row, present, column, number, text)
    return written
