import io
import unittest
import zipfile
from datetime import date

import workbooks

NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
EPOCH = date(1899, 12, 30)


def serial(day):
    return (date.fromisoformat(day) - EPOCH).days


def dated_row(number, day, value='', totals=True, shared=None):
    c = f'<c r="C{number}" s="4"><f>C{number - 1}+1</f><v>{serial(day)}</v></c><c r="D{number}" s="5"><f>C{number}</f><v>{serial(day)}</v></c>'
    e = f'<c r="E{number}" t="n"><v>{value}</v></c>' if value != '' else ''
    if not totals:
        return f'<row r="{number}" spans="3:9">{c}{e}</row>'
    total = (f'<f t="shared" si="1"/>' if shared == 'dependent'
             else f'<f t="shared" ref="G{number}:G{number + 1}" si="1">SUM(E{number}:F{number})</f>' if shared == 'master'
             else f'<f>SUM(E{number}:F{number})</f>')
    return (f'<row r="{number}" spans="3:9">{c}{e}<c r="G{number}" s="7">{total}<v>0</v></c>'
            f'<c r="I{number}" s="8"><f>IF($B{number}&lt;&gt;$B{number - 1},E{number},E{number}+I{number - 1})</f><v>0</v></c></row>')


def workbook(sales_rows, trans_rows):
    def sheet(rows):
        return (f'<worksheet xmlns="{NS}"><dimension ref="A1:I{12 + len(rows)}"/><sheetData>'
                '<row r="2"><c r="E2" t="inlineStr"><is><t>Store 1</t></is></c></row>' + ''.join(rows)
                + '</sheetData></worksheet>')
    root = (f'<workbook xmlns="{NS}" xmlns:r="{REL}"><sheets><sheet name="SALES" sheetId="1" r:id="rId1"/>'
            '<sheet name="Trans" sheetId="2" r:id="rId2"/></sheets></workbook>')
    rels = ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Target="worksheets/sheet2.xml"/></Relationships>')
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w') as z:
        z.writestr('xl/workbook.xml', root)
        z.writestr('xl/_rels/workbook.xml.rels', rels)
        z.writestr('xl/worksheets/sheet1.xml', sheet(sales_rows))
        z.writestr('xl/worksheets/sheet2.xml', sheet(trans_rows))
    return data.getvalue()


def sheet_xml(content, number):
    return zipfile.ZipFile(io.BytesIO(content)).read(f'xl/worksheets/sheet{number}.xml').decode()


FULL = [dated_row(12, '2026-11-04', '10', shared='master'), dated_row(13, '2026-11-05', '11', shared='dependent')]
LONG = FULL + [dated_row(14, '2026-11-06', '12'), dated_row(15, '2026-11-07'), dated_row(16, '2026-11-08')]
ROW = [{'store': '3910-01', 'sales': '500.40', 'transactions': 50}]


class ExtendTests(unittest.TestCase):
    def test_sheet_that_ran_out_of_dated_rows_continues_its_own_pattern(self):
        # SALES stops at Nov 6 and that last row never got its total formulas.
        short = FULL + [dated_row(14, '2026-11-06', '12', totals=False)]
        content = workbook(short, LONG)
        with self.assertRaises(workbooks.WorkbookError):
            workbooks.input_cells(workbook(short[:-1] + ['<row r="14"><c r="A14" t="inlineStr"><is><t>note</t></is></c></row>'], LONG),
                                  ['3910-01'], '2026-11-08')  # Something else follows the dates: never guessed.
        updated, changes = workbooks.update(content, ROW, '2026-11-08', sales_whole_dollars=True)
        self.assertEqual([(c['sheet'], c['cell'], c['value']) for c in changes],
                         [('SALES', 'E16', '500'), ('TRANS', 'E16', '50')])
        sales = sheet_xml(updated, 1)
        # The incomplete last row gains the formulas; its input is untouched.
        self.assertIn('<c r="E14" t="n"><v>12</v></c><c r="G14" s="7"><f>SUM(E14:F14)</f></c>', sales)
        self.assertIn('<c r="I14" s="8"><f>IF($B14&lt;&gt;$B13,E14,E14+I13)</f></c>', sales)
        # New rows carry the date formula with a cached date, styles, and blank inputs.
        self.assertIn(f'<c r="C15" s="4"><f>C14+1</f><v>{serial("2026-11-07")}</v></c>', sales)
        self.assertIn('<c r="G16" s="7"><f>SUM(E16:F16)</f></c>', sales)
        self.assertNotIn('r="E15"', sales)
        self.assertIn('<dimension ref="A1:I', sales)
        last = max(int(n) for n in __import__('re').findall(r'<row [^>]*r="(\d+)"', sales))
        self.assertGreaterEqual(last, 16 + 119)
        # The other sheet already had the rows and is not extended.
        self.assertEqual(sheet_xml(updated, 2).count('<row '), sheet_xml(content, 2).count('<row ') )
        # A later day now finds its row in the extended sheet.
        self.assertEqual(workbooks.input_cells(updated, ['3910-01'], '2026-11-08')[0]['value'], '500')

    def test_rows_with_totals_but_no_date_get_the_date_and_stray_rows_stay(self):
        def undated(number):
            return (f'<row r="{number}" spans="3:9"><c r="G{number}" s="7"><f>SUM(E{number}:F{number})</f><v>0</v></c>'
                    f'<c r="I{number}" s="8"><f>E{number}+I{number - 1}</f><v>0</v></c></row>')
        stray = '<row r="19"><c r="E19" t="n"><v>207</v></c></row>'
        trans = FULL + [dated_row(14, '2026-11-06', '12'), undated(15), undated(16), undated(17), stray]
        content = workbook(LONG, trans)
        updated, changes = workbooks.update(content, ROW, '2026-11-08', sales_whole_dollars=True)
        self.assertEqual([(c['sheet'], c['cell']) for c in changes], [('SALES', 'E16'), ('TRANS', 'E16')])
        sheet = sheet_xml(updated, 2)
        self.assertIn(f'<c r="C15" s="4"><f>C14+1</f><v>{serial("2026-11-07")}</v></c><c r="D15" s="5"><f>C15</f><v>{serial("2026-11-07")}</v></c>', sheet)
        self.assertIn(f'<c r="C17" s="4"><f>C16+1</f><v>{serial("2026-11-09")}</v></c>', sheet)
        self.assertIn('<c r="I16" s="8"><f>E16+I15</f><v>0</v></c>', sheet)  # Existing formulas are kept as they are.
        self.assertIn(stray, sheet)
        self.assertNotIn('<row r="18"', sheet)  # Nothing is added between or after stray rows.
        # Past the filled rows the stray row blocks any guess.
        with self.assertRaisesRegex(workbooks.WorkbookError, 'report-date row'):
            workbooks.input_cells(content, ['3910-01'], '2026-11-12')

    def test_no_extension_for_a_date_before_the_sheet_or_far_beyond_it(self):
        content = workbook(FULL, LONG)
        for day in ('2026-11-01', '2028-02-01'):
            with self.subTest(day=day), self.assertRaisesRegex(workbooks.WorkbookError, 'report-date row'):
                workbooks.input_cells(content, ['3910-01'], day)

    def test_formula_references_move_like_a_fill_down(self):
        self.assertEqual(workbooks.shift_formula('IF($B5<>$B4,E5,E5+R4)', 3), 'IF($B8<>$B7,E8,E8+R7)')
        self.assertEqual(workbooks.shift_formula('SUM(R5:U5)+LOG10(A$1)+CASH!C5', 1, 1), 'SUM(S6:V6)+LOG10(B$1)+CASH!D6')


if __name__ == '__main__':
    unittest.main()
