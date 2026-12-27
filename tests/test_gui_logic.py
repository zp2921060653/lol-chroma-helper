# -*- coding: utf-8 -*-
"""GUI 纯逻辑离线测试（不连接客户端、不下单）。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import gui_logic as g

def row(i, price=2000, eligible=True, owned=False, parent_owned=True, name='测试炫彩', parent='测试皮肤', champion='测试英雄', status=None):
    return {'itemId': i, 'name': name, 'parentSkin': parent, 'champion': champion, 'price': price,
            'eligible': eligible, 'owned': owned, 'parentOwned': parent_owned,
            'status': status or ('可购买' if eligible else ('已拥有' if owned else '当前不可购买')), 'reason': ''}

class GuiLogicTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            row(1, 2000, True, False, True, '白影 炫彩', '幻执事 乐芙兰', '乐芙兰'),
            row(2, 10000, True, False, True, '原初魔女', '星之守护者 佐伊', '佐伊'),
            row(3, None, False, False, True, '赤子之心', '实习护士 阿卡丽', '阿卡丽', '无蓝色精粹报价'),
            row(4, None, False, True, True, '已拥有炫彩', '神龙尊者 李青', '李青'),
            row(5, None, False, False, False, '缺原皮炫彩', '未拥有原皮', '艾克', '缺原皮肤/英雄'),
        ]

    def test_scope_filters(self):
        self.assertEqual([r['itemId'] for r in g.filter_rows(self.rows, g.SCOPE_ELIGIBLE)], [1, 2])
        self.assertEqual([r['itemId'] for r in g.filter_rows(self.rows, g.SCOPE_OWNED_SKIN)], [1, 2, 3, 4])
        self.assertEqual([r['itemId'] for r in g.filter_rows(self.rows, g.SCOPE_OWNED)], [4])
        self.assertEqual([r['itemId'] for r in g.filter_rows(self.rows, g.SCOPE_ALL)], [1, 2, 3, 4, 5])

    def test_search_multi_term_and_fields(self):
        self.assertEqual([r['itemId'] for r in g.filter_rows(self.rows, g.SCOPE_ALL, '乐芙兰 白影')], [1])
        self.assertEqual([r['itemId'] for r in g.filter_rows(self.rows, g.SCOPE_ALL, '神龙尊者')], [4])
        self.assertEqual([r['itemId'] for r in g.filter_rows(self.rows, g.SCOPE_ALL, '艾克')], [5])
        self.assertEqual(g.filter_rows(self.rows, g.SCOPE_ALL, '不存在'), [])
        self.assertEqual([r['itemId'] for r in g.filter_rows(self.rows, g.SCOPE_ALL, '　')], [1, 2, 3, 4, 5])

    def test_price_filters_only_apply_to_eligible_prices(self):
        self.assertEqual([r['itemId'] for r in g.filter_rows(self.rows, g.SCOPE_ALL, '', '2000 蓝色精粹')], [1])
        self.assertEqual([r['itemId'] for r in g.filter_rows(self.rows, g.SCOPE_ALL, '', '10000 蓝色精粹')], [2])
        self.assertEqual(g.filter_rows(self.rows, g.SCOPE_ALL, '', '其他价格'), [])
        custom = [row(9, 3900, True), row(10, 600, True), row(11, None, False, True)]
        self.assertEqual([r['itemId'] for r in g.filter_rows(custom, g.SCOPE_ALL, '', '其他价格')], [9, 10])

    def test_selection_summary(self):
        s = g.selection_summary(self.rows, {1, 2, 3, 4, 5, 999})
        self.assertEqual(s['count'], 2)
        self.assertEqual(s['total'], 12000)
        self.assertEqual(s['byPrice'], {2000: 1, 10000: 1})
        self.assertEqual(sorted(s['itemIds']), [1, 2])
        self.assertEqual(g.selection_summary(self.rows, set()), {'count': 0, 'total': 0, 'byPrice': {}, 'itemIds': []})

    def test_toggle_only_eligible(self):
        s = set()
        s = g.toggle_selection(s, self.rows[0]); self.assertEqual(s, {1})
        s = g.toggle_selection(s, self.rows[0]); self.assertEqual(s, set())
        s = g.toggle_selection(s, self.rows[2]); self.assertEqual(s, set())
        s = g.toggle_selection(s, self.rows[3]); self.assertEqual(s, set())

    def test_select_visible_and_deselect_visible(self):
        s = g.select_visible(set(), self.rows)
        self.assertEqual(s, {1, 2})
        s = g.deselect_visible(s, [self.rows[0], self.rows[3]])
        self.assertEqual(s, {2})
        self.assertEqual(g.select_visible(s, [self.rows[2]]), {2})

    def test_normalize_selection_after_refresh(self):
        rows2 = [row(1, 2000, False, True, True), row(2, 10000, True), row(3, 2000, True)]
        self.assertEqual(g.normalize_selection({1, 2, 3, 999}, rows2), {2, 3})
        self.assertEqual(g.normalize_selection({}, rows2), set())

    def test_sort_order_price_then_name(self):
        rows = [row(5, 10000), row(4, 2000, False, True, True), row(3, None, False), row(2, 2000), row(1, 2000)]
        self.assertEqual([r['itemId'] for r in g.sort_rows(rows)], [1, 2, 5, 4, 3])
        self.assertEqual([r['itemId'] for r in rows], [5, 4, 3, 2, 1])

    def test_status_labels(self):
        self.assertEqual(g.status_label('eligible'), '可购买')
        self.assertEqual(g.status_label('already_owned'), '已拥有')
        self.assertEqual(g.status_label('catalog_requirement_missing'), '缺原皮肤/英雄')
        self.assertEqual(g.status_label('prerequisite_missing', False), '缺原皮肤')
        self.assertEqual(g.status_label('prerequisite_missing', True), '依赖条件未满足')
        self.assertEqual(g.status_label('no_single_ip_price'), '无蓝色精粹报价')
        self.assertEqual(g.status_label('expired'), '限时已过期')
        self.assertEqual(g.status_label('api_failed'), '查询失败')
        for d in ('ambiguous_ip_price', 'invalid_price', 'unexpected_type', 'unexpected_subtype'):
            self.assertEqual(g.status_label(d), '报价异常')
        self.assertEqual(g.status_label('validation_error'), '商店校验不通过')
        self.assertEqual(g.status_label('whatever'), '当前不可购买')

    def test_format_wallet(self):
        self.assertEqual(g.format_wallet(124513), '124,513')
        self.assertEqual(g.format_wallet('460513'), '460,513')
        self.assertEqual(g.format_wallet(None), '—')
        self.assertEqual(g.format_wallet('bad'), '—')

if __name__ == '__main__':
    unittest.main(verbosity=2)
