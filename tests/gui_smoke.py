# -*- coding: utf-8 -*-
"""GUI 自检：live 模式只读加载真实账号；mock 模式用内存假数据验证勾选/费用/筛选。

不会调用购买下单接口，不写入任何游戏状态。
"""
import argparse
import json
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tkinter as tk
import gui_app
from gui_logic import SCOPE_ELIGIBLE, SCOPE_OWNED_SKIN, SCOPE_OWNED, SCOPE_ALL


def pump(root, seconds):
    end = time.time() + seconds
    while time.time() < end:
        root.update()
        time.sleep(0.03)


def wait_for(root, predicate, timeout, what):
    end = time.time() + timeout
    while time.time() < end:
        root.update()
        if predicate():
            return
        time.sleep(0.03)
    raise AssertionError('timeout waiting for ' + what)


def mock_snap():
    rows = [
        {'itemId': 9001, 'name': '白影 测试炫彩', 'champion': '乐芙兰', 'parentSkin': '幻执事 乐芙兰', 'parentSkinId': 9000, 'parentOwned': True, 'owned': False, 'eligible': True, 'price': 2000, 'status': '可购买', 'decision': 'eligible', 'reason': ''},
        {'itemId': 9002, 'name': '原初魔女 测试炫彩', 'champion': '佐伊', 'parentSkin': '星之守护者 佐伊', 'parentSkinId': 9010, 'parentOwned': True, 'owned': False, 'eligible': True, 'price': 10000, 'status': '可购买', 'decision': 'eligible', 'reason': ''},
        {'itemId': 9003, 'name': '赤子之心 测试炫彩', 'champion': '阿卡丽', 'parentSkin': '实习护士 阿卡丽', 'parentSkinId': 9020, 'parentOwned': True, 'owned': False, 'eligible': False, 'price': None, 'status': '无蓝色精粹报价', 'decision': 'no_single_ip_price', 'reason': ''},
        {'itemId': 9004, 'name': '已拥有测试炫彩', 'champion': '李青', 'parentSkin': '神龙尊者 李青', 'parentSkinId': 9030, 'parentOwned': True, 'owned': True, 'eligible': False, 'price': None, 'status': '已拥有', 'decision': 'already_owned', 'reason': ''},
        {'itemId': 9005, 'name': '缺原皮测试炫彩', 'champion': '艾克', 'parentSkin': '未拥有 原皮肤', 'parentSkinId': 9040, 'parentOwned': False, 'owned': False, 'eligible': False, 'price': None, 'status': '缺原皮肤/英雄', 'decision': 'catalog_requirement_missing', 'reason': ''},
    ]
    return {
        'rows': rows,
        'summary': {'scannedAt': '2026-12-27T11:30:00+08:00', 'wallet': 124513, 'identityHash': 'mock',
                    'totalCatalog': 5, 'ownedChromas': 1, 'parentOwnedChromas': 4, 'eligibleCount': 2,
                    'eligibleTotalCost': 12000, 'eligibleByPrice': {2000: 1, 10000: 1}, 'ownedSkinCount': 3, 'ownedChampionCount': 2},
    }


def run_mock(app):
    snap = mock_snap()
    app._on_snapshot(snap)
    assert app.scope_var.get() == SCOPE_ELIGIBLE
    assert len(app.visible_rows) == 2, app.visible_rows
    assert app.wallet_var.get() == '124,513'
    assert app.buy_btn.instate(['disabled'])
    app._select_all_visible()
    assert app.selected_ids == {9001, 9002}, app.selected_ids
    assert app.summary_var.get() == '已选 2 件   预计花费 12,000 蓝色精粹   购买后余额 112,513', app.summary_var.get()
    assert '2000' not in app.breakdown_var.get() or '2,000 × 1 件' in app.breakdown_var.get(), app.breakdown_var.get()
    assert not app.buy_btn.instate(['disabled'])
    # 单项取消 / 重新勾选
    app._toggle_iid('9002')
    assert app.selected_ids == {9001}
    assert '已选 1 件' in app.summary_var.get() and '2,000' in app.summary_var.get(), app.summary_var.get()
    assert app.summary_var.get() == '已选 1 件   预计花费 2,000 蓝色精粹   购买后余额 122,513', app.summary_var.get()
    app._toggle_iid('9002')
    assert app.selected_ids == {9001, 9002}
    # 不可购买的行不能勾选
    app._toggle_iid('9003'); app._toggle_iid('9004'); app._toggle_iid('9005')
    assert app.selected_ids == {9001, 9002}
    # 搜索过滤只影响可见列表，不清除已选
    app.search_var.set('佐伊')
    assert [r['itemId'] for r in app.visible_rows] == [9002], app.visible_rows
    assert app.selected_ids == {9001, 9002}
    app.search_var.set('')
    assert len(app.visible_rows) == 2
    # 查询已拥有皮肤的炫彩
    app.scope_var.set(SCOPE_OWNED_SKIN)
    app._on_scope_changed()
    assert len(app.visible_rows) == 4, [r['itemId'] for r in app.visible_rows]
    app.only_unowned_var.set(True)
    app._apply_filter()
    assert [r['itemId'] for r in app.visible_rows] == [9001, 9002, 9003], [r['itemId'] for r in app.visible_rows]
    # 回到可购买范围，保留已选；取消当前结果
    app.only_unowned_var.set(False)
    app.scope_var.set(SCOPE_ELIGIBLE)
    app._on_scope_changed()
    assert app.selected_ids == {9001, 9002}
    assert '已选 2 件' in app.summary_var.get()
    # 全选/取消当前，仅作用于当前筛选结果
    app.search_var.set('乐芙兰')
    assert [r['itemId'] for r in app.visible_rows] == [9001]
    app._deselect_all_visible()
    assert app.selected_ids == {9002}
    app._select_all_visible()
    assert app.selected_ids == {9001, 9002}
    app.search_var.set('')
    # 价格筛选
    app.price_var.set('10000 蓝色精粹'); app._apply_filter()
    assert [r['itemId'] for r in app.visible_rows] == [9002]
    app.price_var.set('全部价格'); app._apply_filter()
    # 余额不足时禁用购买并显示差额
    app.snapshot['summary']['wallet'] = 11000
    app._update_selection_summary()
    assert app.buy_btn.instate(['disabled'])
    assert '余额不足' in app.buy_btn.cget('text') and '1,000' in app.buy_btn.cget('text'), app.buy_btn.cget('text')
    assert '不足 1,000' in app.summary_var.get(), app.summary_var.get()
    app.snapshot['summary']['wallet'] = 124513
    app._update_selection_summary()
    # 购买弹窗文案与取消路径（只测到确认框取消，不启动线程）
    captured = {}
    orig_ask = gui_app.messagebox.askyesno
    def fake_ask(title, msg, **kw):
        captured['title'] = title; captured['msg'] = msg
        return False
    gui_app.messagebox.askyesno = fake_ask
    try:
        app._on_buy()
    finally:
        gui_app.messagebox.askyesno = orig_ask
    assert captured.get('title') == '确认购买', captured
    assert '已选：2 件炫彩' in captured['msg'] and '预计花费：12,000 蓝色精粹' in captured['msg'], captured
    assert '当前余额：124,513 蓝色精粹' in captured['msg'] and '112,513' in captured['msg'], captured
    assert app.busy is False and '已取消购买' in app.status_var.get()
    # 确认后的完整界面流程：用假 buyer.main 代替真实下单，仅验证线程/事件队列/报告汇报/自动刷新调用。
    tmp_runs = ROOT / 'tests' / '_tmp_selftest_runs'
    if tmp_runs.exists():
        shutil.rmtree(tmp_runs)
    tmp_runs.mkdir(parents=True)
    orig_runs_dir = gui_app.RUNS_DIR
    orig_main = gui_app.buyer_core.main
    orig_info = gui_app.messagebox.showinfo
    orig_ask2 = gui_app.messagebox.askyesno
    purchase_captured = {}
    calls = {}
    def fake_main(argv):
        calls['argv'] = list(argv)
        out = Path(gui_app.RUNS_DIR) / 'buy-selftest'
        out.mkdir(parents=True, exist_ok=True)
        report = {
            'plannedCount': 2, 'successCount': 2, 'successTotalPrice': 12000,
            'start': {'wallet': 124513}, 'finalWallet': 112513,
            'finalEligibleRemainingCount': 0, 'stopReason': None, 'finalError': None,
            'pendingUncertain': [], 'successesMissingFromFinalInventory': [],
            'outcomes': [{'itemId': 9001, 'name': '白影 测试炫彩', 'price': 2000, 'outcome': 'success', 'detail': ''},
                         {'itemId': 9002, 'name': '原初魔女 测试炫彩', 'price': 10000, 'outcome': 'success', 'detail': ''}],
        }
        (out / 'report.json').write_text(json.dumps(report, ensure_ascii=False), encoding='utf-8')
        (out / 'report.md').write_text('# 模拟报告\n', encoding='utf-8')
        return 0
    gui_app.RUNS_DIR = tmp_runs
    gui_app.buyer_core.main = fake_main
    gui_app.messagebox.askyesno = lambda *a, **k: True
    def fake_info(title, msg, **kw):
        purchase_captured['title'] = title; purchase_captured['msg'] = msg
        return 'ok'
    gui_app.messagebox.showinfo = fake_info
    try:
        app._on_buy()
        end = time.time() + 8
        while (app.busy or app._attempted_ids) and time.time() < end:
            app.root.update()
            time.sleep(0.02)
        assert app.busy is False, 'purchase thread did not finish'
        assert calls.get('argv') and '--apply' in calls['argv']
        assert calls['argv'][calls['argv'].index('--only') + 1] == '9001,9002', calls
        assert purchase_captured.get('title') == '购买结果', purchase_captured
        msg = purchase_captured.get('msg', '')
        assert '计划购买：2 件' in msg and '成功购买：2 件，成交花费 12,000 蓝色精粹' in msg, msg
        assert '124,513 → 112,513（本次减少 12,000）' in msg, msg
        assert '仍有 0 件可购买' in msg, msg
        assert not app.selected_ids and app._attempted_ids == set(), (app.selected_ids, app._attempted_ids)
        assert app.buy_btn.instate(['disabled'])
        assert app.conn_var.get() == '● 购买完成', app.conn_var.get()
        # 报告中的未成交结果与不确定结果要展示为警告
        orig_warn2 = gui_app.messagebox.showwarning
        warns = {}
        gui_app.messagebox.showwarning = lambda title, body, **k: (warns.update(title=title, body=body), 'ok')[1]
        try:
            app._show_purchase_summary({'plannedCount': 1, 'successCount': 1, 'successTotalPrice': 2000, 'start': {'wallet': 5000}, 'finalWallet': 3000, 'outcomes': [{'itemId': 1, 'name': '成交款', 'price': 2000, 'outcome': 'success'}, {'itemId': 2, 'name': '被拒款', 'price': 2000, 'outcome': 'rejected_by_store_rpc', 'detail': 'RPC_ERROR'}], 'pendingUncertain': [], 'successesMissingFromFinalInventory': [], 'finalError': None, 'stopReason': None}, 0, {'outdir': None})
        finally:
            gui_app.messagebox.showwarning = orig_warn2
        assert warns.get('title') == '购买结束 · 部分未成交', warns
        assert '购买结束 · 部分未成交' in app.conn_var.get(), app.conn_var.get()
        assert '被拒款：商店后台拒绝（未成交、未扣款）' in warns.get('body', ''), warns
        assert '购买完成' not in app.conn_var.get()
        # 有停止原因（即使部分成交）不得标为购买完成
        orig_warn3 = gui_app.messagebox.showwarning
        gui_app.messagebox.showwarning = lambda *a, **k: 'ok'
        try:
            app._show_purchase_summary({'plannedCount': 2, 'successCount': 1, 'successTotalPrice': 2000, 'start': {'wallet': 5000}, 'finalWallet': 3000, 'outcomes': [{'itemId': 1, 'name': '成交款', 'price': 2000, 'outcome': 'success'}], 'pendingUncertain': [], 'successesMissingFromFinalInventory': [], 'finalError': None, 'stopReason': '订单结果不确定'}, 2, {'outdir': None})
        finally:
            gui_app.messagebox.showwarning = orig_warn3
        assert '购买完成' not in app.conn_var.get(), app.conn_var.get()
        # 恢复快照以展示带勾选/总价的截图
        app.scope_var.set(SCOPE_ELIGIBLE); app._on_scope_changed()
        app.selected_ids = {9001, 9002}; app._refresh_row_glyphs(); app._update_selection_summary()
    finally:
        gui_app.RUNS_DIR = orig_runs_dir
        gui_app.buyer_core.main = orig_main
        gui_app.messagebox.showinfo = orig_info
        gui_app.messagebox.askyesno = orig_ask2
        shutil.rmtree(tmp_runs, ignore_errors=True)
    # 刷新失败时禁止使用旧快照继续下单
    orig_warn = gui_app.messagebox.showwarning
    gui_app.messagebox.showwarning = lambda *a, **k: None
    try:
        app._on_refresh_error('模拟断开')
    finally:
        gui_app.messagebox.showwarning = orig_warn
    assert app.snapshot is None and app.buy_btn.instate(['disabled'])
    assert app.wallet_var.get() == '—'
    # 恢复快照以展示带勾选/总价的截图
    app.snapshot = snap
    app.wallet_var.set('124,513')
    app.overview_var.set('实时可购买 2 件  ·  已拥有炫彩 1 / 5  ·  已拥有皮肤 3  ·  已拥有英雄 2')
    app._set_conn('● 示例数据（自检演示，不连接客户端）', gui_app.GREEN)
    app._apply_filter()
    app.selected_ids = {9001, 9002}
    app._refresh_row_glyphs()
    app._update_selection_summary()
    app.status_var.set('界面自检通过：勾选、筛选与总价实时更新；当前为模拟数据，不会下单。')
    app.log_text.configure(state='normal')
    app.log_text.delete('1.0', 'end')
    app.log_text.insert('end', '示例数据（自检）：2 件可购买，已勾选 2 件，预计花费 12,000 蓝色精粹。\n')
    app.log_text.configure(state='disabled')
    print(json.dumps({'mode': 'mock', 'result': 'PASS', 'selected': sorted(app.selected_ids), 'summary': app.summary_var.get()}, ensure_ascii=False), flush=True)


def run_live(app, root):
    wait_for(root, lambda: app.snapshot is not None and not app.refreshing, 90, 'live snapshot')
    s = app.snapshot['summary']
    assert s.get('totalCatalog', 0) > 0
    assert s.get('wallet') is not None and app.wallet_var.get() == gui_app.format_wallet(s.get('wallet'))
    assert app.conn_var.get().endswith('数据已刷新'), app.conn_var.get()
    assert len(app.rows) == s['totalCatalog']
    print(json.dumps({'mode': 'live', 'step': 'loaded', 'wallet': s.get('wallet'), 'totalCatalog': s.get('totalCatalog'), 'ownedChromas': s.get('ownedChromas'), 'eligibleCount': s.get('eligibleCount'), 'decisions': s.get('decisions')}, ensure_ascii=False), flush=True)
    # 查询已拥有皮肤的炫彩
    app.scope_var.set(SCOPE_OWNED_SKIN)
    app._on_scope_changed()
    root.update()
    assert len(app.visible_rows) == s['parentOwnedChromas'], (len(app.visible_rows), s['parentOwnedChromas'])
    assert all(r.get('parentOwned') for r in app.visible_rows)
    assert any(r.get('owned') for r in app.visible_rows)
    assert '已拥有原皮肤' in app.scope_hint_var.get()
    print(json.dumps({'mode': 'live', 'step': 'owned_skins_chromas', 'visible': len(app.visible_rows), 'ownedChromasShown': sum(1 for r in app.visible_rows if r.get('owned')), 'unownedShown': sum(1 for r in app.visible_rows if not r.get('owned'))}, ensure_ascii=False), flush=True)


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    ap = argparse.ArgumentParser()
    ap.add_argument('--mode', choices=('live', 'mock'), default='live')
    ap.add_argument('--hold', type=float, default=8.0)
    args = ap.parse_args()
    root = tk.Tk()
    try:
        root.iconbitmap(str(gui_app.RESOURCE_DIR / 'assets' / 'app.ico'))
    except Exception:
        pass
    if args.mode == 'mock':
        orig = gui_app.App.start_refresh
        gui_app.App.start_refresh = lambda self: None
        try:
            app = gui_app.App(root)
        finally:
            gui_app.App.start_refresh = orig
        # 让尚未触发的 after 回调找到绑定方法；已被类补丁替换的实例方法需要重新覆盖。
        app.start_refresh = lambda: None
        root.update()
        run_mock(app)
    else:
        app = gui_app.App(root)
        run_live(app, root)
    if args.hold > 0:
        pump(root, args.hold)
    app._closing = True
    root.destroy()

if __name__ == '__main__':
    main()
