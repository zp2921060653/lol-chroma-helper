#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""购买结束后的独立对账：实时库存/钱包/资格 + 汇总 buy-* 运行报告。只读，不下单。"""
import argparse
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding='utf-8')
BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
from probe import Lcu  # noqa: E402
from buyer import scan_all, fetch_wallet, fetch_owned, fetch_identity, now_iso, log, load_pending_uncertain  # noqa: E402


def load(p):
    return json.loads(Path(p).read_text(encoding='utf-8'))


def main(argv=None):
    ap = argparse.ArgumentParser(description='只读对账：核对实时库存、余额、剩余可买项，并汇总指定 runs 目录中的 buy-* 报告')
    ap.add_argument('--runs-dir', default=None, help='购买运行记录根目录，默认程序旁 runs')
    ap.add_argument('--output-dir', default=None, help='对账报告输出目录，默认程序旁（生成 FINAL_REPORT.md/json）')
    ap.add_argument('--client-dir', default=None, help='LeagueClient 安装目录；默认自动发现')
    ap.add_argument('--lockfile', default=None, help='显式 LCU lockfile 路径；默认自动发现')
    ap.add_argument('--workers', type=int, default=6, help='只读资格扫描并发数，默认6')
    ap.add_argument('--request-timeout', type=float, default=20.0, help='单次 LCU 请求超时秒数，默认20')
    args = ap.parse_args(argv)
    if args.workers < 1 or args.workers > 32:
        ap.error('--workers 必须在 1..32 之间')
    if args.request_timeout <= 0:
        ap.error('--request-timeout 必须大于 0')
    run_root = Path(args.runs_dir).expanduser().resolve() if args.runs_dir else BASE / 'runs'
    out_root = Path(args.output_dir).expanduser().resolve() if args.output_dir else BASE
    out_root.mkdir(parents=True, exist_ok=True)

    lcu = Lcu(client_dir=args.client_dir, lockfile=args.lockfile, timeout=args.request_timeout)
    log(f'已连接本机客户端（来源：{getattr(lcu, "source", "显式地址")}）')
    summary, rows, eligible = scan_all(lcu, workers=args.workers)
    wallet = fetch_wallet(lcu)
    identity, _ = fetch_identity(lcu)
    owned_skins, owned_champs = fetch_owned(lcu)
    assert summary['wallet'] == wallet and summary['identityHash'] == identity, '扫描期间余额或账号变化'
    run_dirs = sorted(run_root.glob('buy-*'))
    reports = []
    outcomes = []
    events = []
    for d in run_dirs:
        rp = d / 'report.json'
        if not rp.exists():
            continue
        rep = load(rp)
        reports.append((d, rep))
        for o in rep.get('outcomes', []):
            item = dict(o)
            item['run'] = d.name
            outcomes.append(item)
        jp = d / 'journal.jsonl'
        if jp.exists():
            for line in jp.read_text(encoding='utf-8').splitlines():
                ev = json.loads(line)
                ev['run'] = d.name
                events.append(ev)
    started = [(rep['run']['startedAt'], rep['start']['wallet'], d.name) for d, rep in reports if rep.get('run', {}).get('startedAt')]
    if not started:
        print(f'对账失败：{run_root} 中没有找到已完成的 buy-* 运行报告。', file=sys.stderr)
        return 1
    successes = [o for o in outcomes if o.get('outcome') == 'success']
    unique_success = {int(o['itemId']): o for o in successes}
    total_spent = sum(int(o['price']) for o in successes)
    first_start = min(started)
    initial_wallet = int(first_start[1])
    expected_wallet = initial_wallet - total_spent
    missing_success_in_inventory = [iid for iid in unique_success if iid not in owned_skins]
    attempted_non_success = [o for o in outcomes if o.get('outcome') != 'success']
    failed_attempt_events = [e for e in events if e.get('event') in ('purchase_uncertain', 'purchase_rpc_rejected', 'purchase_rejected', 'purchase_failed')]
    pending_unowned = {iid: p for iid, p in load_pending_uncertain(run_root).items() if iid not in owned_skins}
    unbuyable = sorted([r for r in rows if r.get('decision') == 'catalog_requirement_missing'], key=lambda r: (-int(r.get('price') or 0), r['itemId']))
    same_account = all(rep.get('start', {}).get('identityHash') == identity for _, rep in reports)
    checks = {
        'live_wallet_equals_initial_minus_successes': wallet == expected_wallet,
        'all_success_items_permanently_owned': not missing_success_in_inventory,
        'no_strict_eligible_remaining': len(eligible) == 0,
        'no_duplicate_success_ids': len(unique_success) == len(successes),
        'success_event_count_matches': len([e for e in events if e.get('event') == 'purchase_success']) == len(successes),
        'all_success_prices_are_positive_integers': all(isinstance(o.get('price'), int) and not isinstance(o.get('price'), bool) and o.get('price') > 0 for o in successes),
        'all_runs_same_account': same_account,
        'no_unresolved_pending_orders': not pending_unowned,
    }
    all_ok = all(checks.values())
    now = now_iso()
    report = {
        'generatedAt': now, 'allChecksPassed': all_ok, 'checks': checks,
        'runsDir': str(run_root), 'runCount': len(reports),
        'initialWallet': initial_wallet, 'finalWallet': wallet, 'expectedFinalWallet': expected_wallet,
        'totalActualSpent': initial_wallet - wallet, 'successCount': len(successes), 'uniqueSuccessCount': len(unique_success),
        'successTotalPrice': total_spent,
        'catalogRecolors': summary['catalogRecolors'], 'ownedRecolors': summary['ownedRecolors'], 'ownedSkins': len(owned_skins),
        'finalStrictEligibleCount': len(eligible), 'finalStrictEligible': eligible,
        'finalDecisions': summary['decisions'],
        'unbuyableMissingCatalogRequirementCount': len(unbuyable), 'unbuyableMissingCatalogRequirement': [
            {'itemId': r['itemId'], 'name': r.get('name'), 'price': r.get('price'), 'reason': r.get('reason'), 'requirements': r.get('catalogRequirements')} for r in unbuyable],
        'nonSuccessOutcomeCount': len(attempted_non_success), 'nonSuccessOutcomes': attempted_non_success,
        'failedAttemptEvents': [{k: e.get(k) for k in ('run', 'time', 'event', 'itemId', 'name', 'httpStatus', 'detail')} for e in failed_attempt_events],
        'missingSuccessInInventory': missing_success_in_inventory,
        'pendingUncertainCount': len(pending_unowned),
        'pendingUncertain': [{'itemId': iid, **{k: p.get(k) for k in ('name', 'price', 'outcome', 'httpStatus', 'runDir')}} for iid, p in sorted(pending_unowned.items())],
        'successfulItems': [{'itemId': i, 'name': o.get('name'), 'price': o.get('price'), 'run': o.get('run')} for i, o in sorted(unique_success.items(), key=lambda kv: kv[1].get('name') or '')],
    }
    (out_root / 'FINAL_REPORT.json').write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')
    md = []
    md.append('# 英雄联盟炫彩蓝色精粹购买 — 最终对账')
    md.append('')
    md.append(f'- 对账时间：{now}')
    md.append(f'- 自动核对：{"全部通过 ✅" if all_ok else "存在未通过项 ❌"}')
    md.append(f'- 汇总运行数：{len(reports)}（{run_root}）')
    md.append(f'- 初始蓝色精粹：{initial_wallet:,}　最终蓝色精粹：{wallet:,}（实测减少 {initial_wallet - wallet:,}）')
    md.append(f'- 成功购买（库存已到账）：**{len(successes)} 件**，成交价合计 **{total_spent:,}** 蓝色精粹；按初始余额应为 {expected_wallet:,}')
    md.append(f'- 最终严格口径仍可买但未拥有：**{len(eligible)} 件**')
    md.append(f'- 未解决的不确定订单：{len(pending_unowned)} 件')
    md.append(f'- 最终未拥有炫彩：{summary["unownedQueried"]} 件；资格分类：{json.dumps(summary["decisions"], ensure_ascii=False)}')
    md.append(f'- 已拥有炫彩：{summary["ownedRecolors"]} / {summary["catalogRecolors"]}　已拥有皮肤总数：{len(owned_skins)}')
    md.append('')
    md.append('## 核对项')
    md.append('')
    for k, v in checks.items():
        md.append(f'- {"✅" if v else "❌"} `{k}`')
    md.append('')
    md.append('## 无法单独购买：缺少目录要求的原皮肤')
    md.append('')
    if unbuyable:
        md.append(f'共 {len(unbuyable)} 件：实时接口给出了蓝色精粹报价且 `validationErrors` 为空，但目录要求的原皮肤未拥有，实际提交会被商店后台以 `RPC_ERROR` 拒绝，库存未到账、余额不变。这些物品不属于实际能买范围，程序未计入成交。')
        md.append('')
        md.append('| itemId | 名称 | 报价蓝色精粹 | 缺少的原皮肤 itemId |')
        md.append('| --- | --- | ---: | --- |')
        for r in unbuyable:
            reqs = ', '.join(str(q.get('itemId')) for q in (r.get('catalogRequirements') or []))
            md.append(f'| {r["itemId"]} | {str(r.get("name","")).replace("|", "\\|")} | {r.get("price","")} | {reqs} |')
    else:
        md.append('无。')
    md.append('')
    md.append('## 失败请求核对')
    md.append('')
    if attempted_non_success:
        md.append('| 运行 | itemId | 名称 | 结果 | HTTP | 说明 |')
        md.append('| --- | --- | --- | --- | --- | --- |')
        for o in attempted_non_success:
            md.append(f'| {o.get("run","")} | {o.get("itemId")} | {str(o.get("name","")).replace("|", "\\|")} | {o.get("outcome")} | {o.get("httpStatus", "")} | {str(o.get("detail","")).replace("|", "\\|")[:160]} |')
    else:
        md.append('无。')
    md.append('')
    md.append('## 全部成功购买清单')
    md.append('')
    md.append('| itemId | 名称 | 蓝色精粹 | 所在运行 |')
    md.append('| --- | --- | ---: | --- |')
    for o in report['successfulItems']:
        md.append(f'| {o["itemId"]} | {str(o.get("name", "")).replace("|", "\\|")} | {int(o["price"]):,} | {o.get("run", "")} |')
    md.append('')
    md.append('逐单原始记录：各 `buy-*/journal.jsonl`；每次运行汇总：`buy-*/report.md`。')
    (out_root / 'FINAL_REPORT.md').write_text('\n'.join(md) + '\n', encoding='utf-8')
    log(f'对账：{"全部通过" if all_ok else "存在未通过项"}；成功 {len(successes)} 件，共 {total_spent:,}；最终余额 {wallet:,}；严格可买剩余 {len(eligible)}；缺原皮肤 {len(unbuyable)}；未确认订单 {len(pending_unowned)}')
    log(f'报告：{out_root / "FINAL_REPORT.md"}')
    return 0 if all_ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
