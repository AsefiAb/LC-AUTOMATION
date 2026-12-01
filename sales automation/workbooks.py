"""Update only dated store input cells in existing XLSX files.

Preserve the original ZIP parts (charts, formulas, styles, drawings, links).
No guessed next-empty row, blanket worksheet rewrite, or overwrite of conflicts.
"""
import io
import posixpath
import re
import zipfile
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_EVEN
from lxml import etree as ET

NS = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main',
      'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'}
S = '{' + NS['s'] + '}'


class WorkbookError(RuntimeError):
    pass


def xml(data):
    return ET.fromstring(data, parser=ET.XMLParser(resolve_entities=False, no_network=True))


def serialize(root):
    return ET.tostring(root, xml_declaration=True, encoding='UTF-8', standalone=True)


def cell_value(cell, strings):
    if cell is None:
        return ''
    if cell.get('t') == 'inlineStr':
        return ''.join(cell.xpath('.//s:t/text()', namespaces=NS))
    val = cell.find(S + 'v')
    value = val.text if val is not None and val.text is not None else ''
    return strings[int(value)] if cell.get('t') == 's' and value else value


def is_date(value, target, date1904=False):
    text = str(value).strip()
    for fmt in ('%Y-%m-%d', '%m/%d/%Y', '%m/%d/%y', '%m.%d.%y', '%m.%d.%Y'):
        from datetime import datetime
        try:
            if datetime.strptime(text, fmt).date() == target:
                return True
        except ValueError:
            pass
    # Only plausible modern Excel serials, with exact whole-date matching.
    if re.fullmatch(r'\d{5}(?:\.0+)?', text):
        epoch = date(1904, 1, 1) if date1904 else date(1899, 12, 30)
        return epoch + timedelta(days=int(Decimal(text))) == target
    return False


def header_matches(value, store, index):
    text = str(value).strip().lower()
    match = re.fullmatch(r'0*(\d+)-0*(\d+)', text)
    if match:
        return tuple(map(int, match.groups())) == tuple(map(int, store.split('-')))
    return text in {str(index), f'store {index}', f'store #{index}', store,
                    f'0{store.split("-")[0]}-{index:05d}', f'#{index}'}


REFERENCE = re.compile(r"(?<![A-Za-z0-9_.$'])(\$?)([A-Z]{1,3})(\$?)(\d+)(?![A-Za-z0-9_(])")


def column_number(name):
    number = 0
    for letter in name:
        number = number * 26 + ord(letter) - 64
    return number


def column_name(number):
    name = ''
    while number:
        number, rest = divmod(number - 1, 26)
        name = chr(65 + rest) + name
    return name


def shift_formula(text, rows, columns=0):
    """Move a formula's relative A1 references, as Excel does when a formula is filled down."""
    def move(match):
        fixed_column, column, fixed_row, row = match.groups()
        if not fixed_column and columns:
            column = column_name(column_number(column) + columns)
        if not fixed_row:
            row = str(int(row) + rows)
        return fixed_column + column + fixed_row + row
    return REFERENCE.sub(move, text)


def split_ref(ref):
    match = re.fullmatch(r'([A-Z]+)(\d+)', ref)
    return match[1], int(match[2])


def extend_dates(root, strings, target, date1904):
    """Continue a sheet whose dated rows stop before target, using its own last complete row.

    The daily sheets carry one row per date: a date formula in C (=C<previous>+1),
    store inputs, then totals and running totals. When nobody has filled that
    pattern down far enough, the report date has no row. This fills it down:
    - dated rows that lack the template's formulas get them;
    - rows directly below that already hold only formulas (totals filled down
      without the date) get the date formulas and any other missing ones;
    - when the sheet ends there, new rows are added to about four months past target.
    Only formulas and styles are written, never an input value, and no existing
    cell is changed. Returns False (changing nothing) unless target can be reached
    this way and every template formula is a plain A1 formula.
    """
    data = root.find(S + 'sheetData')
    rows = data.findall(S + 'row')
    epoch = date(1904, 1, 1) if date1904 else date(1899, 12, 30)

    def cells(row):
        return {split_ref(c.get('r'))[0]: c for c in row.findall(S + 'c')}

    def dated(row):
        cell = cells(row).get('C')
        value = cell_value(cell, strings)
        if cell is None or cell.find(S + 'f') is None or not re.fullmatch(r'\d{5}(?:\.0+)?', value):
            return None
        return epoch + timedelta(days=int(Decimal(value)))

    index = next((i for i in range(len(rows) - 1, -1, -1) if dated(rows[i]) is not None), None)
    if index is None:
        return False
    last, last_day = rows[index], dated(rows[index])
    if not timedelta(0) < target - last_day <= timedelta(days=366):
        return False
    # Rows directly below the dates that hold formulas only: the pattern without its date.
    fill, number = [], int(last.get('r'))
    for row in rows[index + 1:]:
        present = cells(row)
        if (int(row.get('r')) != number + 1 or not present or 'C' in present or 'D' in present
                or any(c.find(S + 'f') is None and cell_value(c, strings) != '' for c in present.values())
                or not any(c.find(S + 'f') is not None for c in present.values())):
            break
        fill.append(row)
        number += 1
    reaches = last_day + timedelta(days=len(fill)) >= target
    if not reaches and len(fill) != len(rows) - index - 1:
        return False  # Something else sits below; new rows cannot be placed safely.
    masters = {}
    for cell in data.iter(S + 'c'):
        formula = cell.find(S + 'f')
        if formula is not None and formula.get('t') == 'shared' and (formula.text or '').strip():
            masters[formula.get('si')] = (split_ref(cell.get('r')), formula.text)

    def formulas(row):
        number, found = int(row.get('r')), {}
        for column, cell in cells(row).items():
            formula = cell.find(S + 'f')
            if formula is None:
                continue
            text = formula.text or ''
            if formula.get('t') == 'shared' and not text.strip():
                if formula.get('si') not in masters:
                    return None
                (master_column, master_row), text = masters[formula.get('si')]
                text = shift_formula(text, number - master_row, column_number(column) - column_number(master_column))
            elif formula.get('t') not in (None, 'shared'):
                return None
            if not text.strip() or '"' in text or '[' in text:
                return None  # Text literals and structured references are not translated here.
            found[column] = (text, cell.get('s'))
        return found

    # The most recent of the last ten dated rows that carries the fullest set of formulas.
    sets = [(row, formulas(row)) for row in rows[max(0, index - 9):index + 1] if dated(row) is not None]
    if any(found is None for _, found in sets):
        return False
    template, pattern = max(reversed(sets), key=lambda item: len(item[1]))
    template_number = int(template.get('r'))
    if not {'C', 'D'} <= set(pattern):
        return False
    order = sorted(pattern, key=lambda name: (len(name), name))

    def formula_cell(column, number, day=None):
        text, style = pattern[column]
        cell = ET.Element(S + 'c', r=f'{column}{number}')
        if style is not None:
            cell.set('s', style)
        ET.SubElement(cell, S + 'f').text = shift_formula(text, number - template_number)
        if day is not None and column in ('C', 'D'):
            # A cached date lets this and later runs find the row before Excel recalculates.
            ET.SubElement(cell, S + 'v').text = str((day - epoch).days)
        return cell

    def complete(row, day=None):
        number, present = int(row.get('r')), cells(row)
        for column in order:
            if column in present:
                continue
            cell = formula_cell(column, number, day)
            later = [c for c in row.findall(S + 'c')
                     if column_number(split_ref(c.get('r'))[0]) > column_number(column)]
            if later:
                row.insert(row.index(later[0]), cell)
            else:
                row.append(cell)

    for row in rows[rows.index(template) + 1:index + 1]:  # Dated rows the pattern was never filled into.
        complete(row)
    day = last_day
    for row in fill:
        day += timedelta(days=1)
        complete(row, day)
    number = int(last.get('r')) + len(fill)
    if len(fill) == len(rows) - index - 1:  # The sheet ends here: add rows.
        while day < target + timedelta(days=120):
            number, day = number + 1, day + timedelta(days=1)
            row = ET.SubElement(data, S + 'row', {**{k: v for k, v in template.attrib.items() if k != 'r'}, 'r': str(number)})
            for column in order:
                row.append(formula_cell(column, number, day))
    dimension = root.find(S + 'dimension')
    if dimension is not None and ':' in dimension.get('ref', ''):
        first, end = dimension.get('ref').split(':')
        column, end_row = split_ref(end)
        dimension.set('ref', f'{first}:{column}{max(end_row, number)}')
    return True


def plan_sheet(root, strings, stores, target, date1904, _extended=False):
    rows = root.findall('.//' + S + 'sheetData/' + S + 'row')
    columns = [chr(ord('E') + i) for i in range(len(stores))]
    by_row = {int(row.get('r')): {c.get('r'): c for c in row.findall(S + 'c')} for row in rows}
    header_rows = []
    date_rows = []
    for row_id, cells in by_row.items():
        if row_id <= 60 and all(header_matches(cell_value(cells.get(f'{col}{row_id}'), strings), store, i + 1)
                                for i, (col, store) in enumerate(zip(columns, stores))):
            header_rows.append(row_id)
        if any(is_date(cell_value(cells.get(f'{col}{row_id}'), strings), target, date1904)
               for col in 'ABCD'):
            date_rows.append(row_id)
    if len(header_rows) != 1:
        raise WorkbookError('Could not verify a unique store-header row in columns E onward.')
    if not date_rows and not _extended and extend_dates(root, strings, target, date1904):
        # The sheet's dated rows had run out; they now continue its own row pattern.
        return plan_sheet(root, strings, stores, target, date1904, _extended=True)
    if len(date_rows) != 1 or date_rows[0] <= header_rows[0]:
        raise WorkbookError('Could not identify a unique report-date row below the headers.')
    row_id = date_rows[0]
    return [(store, f'{col}{row_id}', by_row[row_id].get(f'{col}{row_id}'))
            for store, col in zip(stores, columns)]


def load_workbook(content):
    source = zipfile.ZipFile(io.BytesIO(content))
    if sum(info.file_size for info in source.infolist()) > 100_000_000:
        raise WorkbookError('Workbook expands beyond the supported size.')
    workbook = xml(source.read('xl/workbook.xml'))
    properties = workbook.find(S + 'workbookPr')
    date1904 = properties is not None and properties.get('date1904') in ('1', 'true')
    relationships = {el.get('Id'): el.get('Target') for el in xml(source.read('xl/_rels/workbook.xml.rels'))}
    strings = []
    if 'xl/sharedStrings.xml' in source.namelist():
        strings = [''.join(el.xpath('.//s:t/text()', namespaces=NS))
                   for el in xml(source.read('xl/sharedStrings.xml'))]
    sheets = {}
    for sheet in workbook.find(S + 'sheets'):
        name = sheet.get('name').upper()
        if name in ('SALES', 'TRANS'):
            dest = relationships[sheet.get('{' + NS['r'] + '}id')]
            path = dest.lstrip('/') if dest.startswith('/') else posixpath.normpath('xl/' + dest)
            if name in sheets:
                raise WorkbookError('Ambiguous sales or transaction worksheet names.')
            sheets[name] = (path, xml(source.read(path)))
    if set(sheets) != {'SALES', 'TRANS'}:
        raise WorkbookError('Workbook must contain SALES and Trans worksheets.')
    return source, workbook, sheets, strings, date1904


def inspect_layout(content, stores, report_date):
    """Validate date/store destinations without changing any workbook cells."""
    source, _, sheets, strings, date1904 = load_workbook(content)
    try:
        return {name: [(store, address) for store, address, _ in
                       plan_sheet(root, strings, sorted(stores), date.fromisoformat(report_date), date1904)]
                for name, (_, root) in sheets.items()}
    finally:
        source.close()


def input_cells(content, stores, report_date):
    """Inspect exact dated inputs, so recovery can identify real blank cells."""
    source, _, sheets, strings, date1904 = load_workbook(content)
    try:
        return [{'sheet': name, 'store': store, 'cell': address,
                 'value': cell_value(cell, strings),
                 'formula': cell is not None and cell.find(S + 'f') is not None}
                for name, (_, root) in sheets.items()
                for store, address, cell in plan_sheet(
                    root, strings, sorted(stores), date.fromisoformat(report_date), date1904)]
    finally:
        source.close()


def calendar_settings():
    """The owner's fiscal calendar from config.json; None when it is not configured."""
    import json
    from pathlib import Path
    import sheet_calendar
    path = Path(__file__).resolve().parent / 'config.json'
    try:
        config = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return sheet_calendar.settings_from(config)


def update(content, region_rows, report_date, sales_whole_dollars=False,
           replace_conflicts=False, only_blank=False, store_layout=None):
    if replace_conflicts and only_blank:
        raise WorkbookError('Choose either source correction or blank-cell recovery.')
    target = date.fromisoformat(report_date)
    values = {row['store']: row for row in region_rows}
    stores = sorted(store_layout if store_layout is not None else values)
    if (len(values) != len(region_rows) or not values or len(stores) != len(set(stores))
            or not set(values) <= set(stores)):
        raise WorkbookError('Duplicate or empty store data.')
    source, workbook, sheets, strings, date1904 = load_workbook(content)
    changes, plans = [], []
    # Validate both sheets entirely before changing either.
    for name, (path, root) in sheets.items():
        metric = 'sales' if name == 'SALES' else 'transactions'
        for store, address, cell in plan_sheet(root, strings, stores, target, date1904):
            if store not in values:
                continue  # Explicitly unavailable source; preserve its true column.
            desired = Decimal(str(values[store][metric]))
            if metric == 'sales' and sales_whole_dollars:
                # Match the original automation's round() for workbook inputs.
                # Source records and email retain the full cents.
                desired = desired.quantize(Decimal('1'), rounding=ROUND_HALF_EVEN)
            if cell is not None and cell.find(S + 'f') is not None:
                raise WorkbookError('Refusing to overwrite a formula in ' + name + '!' + address)
            old = cell_value(cell, strings)
            if old != '':
                if only_blank:
                    continue
                try:
                    agrees = Decimal(old) == desired
                except Exception:
                    agrees = False
                if not agrees and not replace_conflicts:
                    raise WorkbookError('Existing value conflicts with source at ' + name + '!' + address)
                if agrees:
                    continue
            plans.append((root, address, cell, desired))
            changes.append({'sheet': name, 'cell': address, 'store': store,
                            'old_value': old, 'value': str(desired)})
    for root, address, cell, desired in plans:
        if cell is None:
            row_num = re.search(r'\d+$', address)[0]
            row = root.find(f'.//{S}sheetData/{S}row[@r="{row_num}"]')
            cell = ET.Element(S + 'c', r=address)
            # Insert in column order, keeping existing cell styles and structure intact.
            def order(ref):
                name = re.match(r'[A-Z]+', ref)[0]
                return len(name), name
            successors = [el for el in row if el.tag == S + 'c' and order(el.get('r')) > order(address)]
            if successors:
                row.insert(row.index(successors[0]), cell)
            else:
                row.append(cell)
        cell.set('t', 'n')
        for child in list(cell):
            if child.tag in (S + 'v', S + 'is'):
                cell.remove(child)
        ET.SubElement(cell, S + 'v').text = str(desired)
    settings = calendar_settings()
    if settings and plans:
        # Keep weekly, period and yearly running totals on the fiscal calendar (formulas only).
        import sheet_calendar
        for _, root in sheets.values():
            sheet_calendar.normalize(root, strings, date1904, len(stores), settings)
    replacements = {path: serialize(root) for path, root in sheets.values()}
    calc = workbook.find(S + 'calcPr')
    if calc is None:
        calc = ET.Element(S + 'calcPr')
        # calcPr belongs before later workbook elements, especially extLst.
        later_tags = {S + tag for tag in ('oleSize', 'customWorkbookViews', 'pivotCaches',
            'smartTagPr', 'smartTagTypes', 'webPublishing', 'fileRecoveryPr',
            'webPublishObjects', 'extLst')}
        later = [element for element in workbook if element.tag in later_tags]
        if later:
            workbook.insert(workbook.index(later[0]), calc)
        else:
            workbook.append(calc)
    calc.set('fullCalcOnLoad', '1')
    calc.set('forceFullCalc', '1')
    replacements['xl/workbook.xml'] = serialize(workbook)
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w') as dest:
        for info in source.infolist():
            dest.writestr(info, replacements.get(info.filename, source.read(info.filename)))
    source.close()
    return output.getvalue(), changes
