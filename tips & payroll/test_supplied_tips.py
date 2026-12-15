import hashlib
import json
import unittest

import payroll_run

DATES = {'start_date': '2026-12-01', 'end_date': '2026-12-14'}


def document(**changes):
    stores = [{'store': s, 'instore_tips': '10.00', 'prepaid_instore_tips': '1.50', 'total_tips': '11.50'}
              for s in payroll_run.STORES]
    return {'verified': True, 'issues': [], 'period': DATES, 'source': 'Gateway Financial View', 'stores': stores, **changes}


class SuppliedTipsTests(unittest.TestCase):
    def check(self, value, digest=None, dates=DATES):
        text = json.dumps(value, separators=(',', ':'))
        return payroll_run.supplied_tips(text, digest or hashlib.sha256(text.encode()).hexdigest(), dates)

    def test_exact_file_for_this_period_and_every_store_is_used(self):
        self.assertEqual(len(self.check(document())['stores']), 18)

    def test_anything_else_is_refused(self):
        other = {'start_date': '2026-11-17', 'end_date': '2026-11-30'}
        for label, call in (('digest', lambda: self.check(document(), digest='0' * 64)),
                            ('period', lambda: self.check(document(), dates=other)),
                            ('unverified', lambda: self.check(document(verified=False))),
                            ('issues', lambda: self.check(document(issues=['x']))),
                            ('store missing', lambda: self.check(document(stores=document()['stores'][:-1]))),
                            ('store twice', lambda: self.check(document(stores=document()['stores'][:-1] + document()['stores'][:1]))),
                            ('empty', lambda: payroll_run.supplied_tips('', '0' * 64, DATES))):
            with self.subTest(label), self.assertRaises(ValueError):
                call()


if __name__ == '__main__':
    unittest.main()
