#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""英雄联盟自动购买当前真正可用蓝色精粹（IP）购买的未拥有炫彩（CN 已实测，其他地区同一 LCU 接口可尝试）。

仅通过本机 LCU 接口操作当前登录账号，不读写游戏内存、不注入、不购买 RP 商品。
默认只预览；加 --apply 才会真实下单。
安全策略：
  * 只接受「仅含该炫彩一件、币种为 IP」的实时单项报价；
  * 必须未拥有、目录 requirements 与接口 dependencies 中列出的英雄/原皮肤均已拥有、无 validationErrors；
  * 每单前重新获取 purchasable-item、余额、库存与账号身份，余额不足或规则不符即跳过/停止；
  * 一单一件、串行下单；任何网络/服务端不确定结果先查库存与余额，不盲目重试。

用法：
  python buyer.py                     # 预览当前可买清单（默认，不下单）
  python buyer.py --apply             # 逐单购买全部可买项（无单价上限）
  python buyer.py --apply --max-price 2000   # 仅购买单价 <= 2000 的
  python buyer.py --apply --reserve 50000    # 始终保留至少 50000 蓝色精粹
  python buyer.py --apply --max-total 100000 # 本次最多花费 100000
  python buyer.py --client-dir "D:\\Riot Games\\League of Legends"  # 显式指定客户端
  python buyer.py --apply --only 350003 --limit 1  # 只买指定一件（调试/首单验证）
"""
import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
from lcu_client import Lcu  # noqa: E402

PURCHASE_PATH = "/lol-purchase-widget/v2/purchaseItems"
ITEM_PATH = "/lol-purchase-widget/v1/purchasable-item?inventoryType=CHAMPION_SKIN&itemId={}"
WALLET_PATH = "/lol-inventory/v1/wallet?currencyTypes=" + urllib.parse.quote(json.dumps(["IP"]))
LOCK_FILE = BASE / ".buyer.lock"


class SingleInstanceLock:
    """跨进程排他锁，由操作系统在进程退出/崩溃时自动释放；遗留锁文件不会阻塞下次运行。"""

    def __init__(self, path):
        self.path = Path(path)
        self.fh = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+", encoding="utf-8")
        try:
            fh.seek(0)
            if not fh.read(1):
                fh.write("\n")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.seek(0)
            fh.truncate()
            fh.write(f"pid={os.getpid()} started={now_iso()}\n")
            fh.flush()
            self.fh = fh
            return True
        except (OSError, IOError):
            fh.close()
            return False

    def release(self):
        if self.fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        except (OSError, IOError):
            pass
        try:
            self.fh.close()
        except (OSError, IOError):
            pass
        self.fh = None


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def now_tag():
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


def log(msg):
    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def write_json(path, obj):
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


class JsonlLogger:
    def __init__(self, path):
        self.path = Path(path)
        self.fh = open(self.path, "a", encoding="utf-8")

    def event(self, kind, **fields):
        row = {"time": now_iso(), "event": kind}
        row.update(fields)
        self.fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.fh.flush()
        os.fsync(self.fh.fileno())
        return row

    def close(self):
        try:
            self.fh.close()
        except Exception:
            pass


# ---------------------------------------------------------------- LCU 读取与判定
def get_json(lcu, path, attempts=4, pause=0.25):
    last = ""
    for n in range(attempts):
        try:
            status, data = lcu.call(path)
            if status == 200:
                return data
            last = f"HTTP {status}: {str(data)[:200]}"
            if 400 <= status < 500 and status != 429:
                break
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"
        if n + 1 < attempts:
            time.sleep(pause * (n + 1))
    raise RuntimeError(f"GET {path} 失败: {last}")


def fetch_wallet(lcu, attempts=4):
    for n in range(attempts):
        try:
            data = get_json(lcu, WALLET_PATH, attempts=1)
            return int(data["lol_blue_essence"])
        except Exception:
            if n + 1 >= attempts:
                raise
            time.sleep(0.25 * (n + 1))
    raise RuntimeError("读取钱包失败")


def owned_sets_from_inventories(skin_inv, champ_inv):
    def collect(rows):
        return {
            int(x["itemId"])
            for x in (rows or [])
            if x.get("owned") is True and not x.get("rental") and not x.get("f2p")
        }
    return collect(skin_inv), collect(champ_inv)


def fetch_owned(lcu):
    skin_inv = get_json(lcu, "/lol-inventory/v2/inventory/CHAMPION_SKIN")
    champ_inv = get_json(lcu, "/lol-inventory/v2/inventory/CHAMPION")
    return owned_sets_from_inventories(skin_inv, champ_inv)


def fetch_owned_skins(lcu, attempts=3):
    for n in range(attempts):
        try:
            skin_inv = get_json(lcu, "/lol-inventory/v2/inventory/CHAMPION_SKIN", attempts=1)
            return {int(x["itemId"]) for x in skin_inv if x.get("owned") is True and not x.get("rental") and not x.get("f2p")}
        except Exception:
            if n + 1 >= attempts:
                raise
            time.sleep(0.25 * (n + 1))
    raise RuntimeError("读取皮肤库存失败")


def fetch_identity(lcu):
    """只用不可逆哈希作为账号一致性标识，不保存或输出任何凭据/账号明文。"""
    data = get_json(lcu, "/lol-summoner/v1/current-summoner")
    puuid = str(data.get("puuid") or "")
    if not puuid:
        raise RuntimeError("当前账号标识为空")
    return hashlib.sha256(puuid.encode("utf-8")).hexdigest()[:16], int(data.get("summonerLevel") or 0)


def fetch_purchasable(lcu, item_id):
    return get_json(lcu, ITEM_PATH.format(item_id))


def is_expired(value, now=None):
    """inactiveDate 可能是毫秒时间戳，也可能是 ISO 字符串；无期限/无法解析不当作过期。"""
    if value is None or value == "":
        return False
    now = time.time() if now is None else now
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts > 1e11:
            ts /= 1000.0
        return 0 < ts <= now
    if isinstance(value, str):
        text = value.strip()
        try:
            if re.fullmatch(r"\d+(?:\.\d+)?", text):
                return is_expired(float(text), now)
            dt = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp() <= now
        except (ValueError, OverflowError, OSError):
            return False
    return False


def evaluate_item(data, item_id, now=None):
    """根据 purchasable-item 实时响应判定；返回 dict，eligible=True 才可下单。"""
    if not isinstance(data, dict):
        return {"eligible": False, "decision": "api_failed", "reason": "响应不是JSON对象"}
    now = time.time() if now is None else now
    item = data.get("item") or {}
    deps = data.get("dependencies") or []
    dep_rows = [
        {
            "inventoryType": d.get("inventoryType"),
            "itemId": d.get("itemId"),
            "owned": d.get("owned") is True,
            "name": d.get("name"),
        }
        for d in deps
    ]
    errors = [(e.get("id") if isinstance(e, dict) else str(e)) for e in (data.get("validationErrors") or [])]
    ip_options = []
    for opt in (data.get("purchaseOptions") or []):
        pds = opt.get("priceDetails") or []
        # 只接受单项报价：恰好一件，且就是本炫彩本身；拒绝混有原皮肤/礼包的组合报价。
        if len(pds) != 1:
            continue
        pd = pds[0] or {}
        key = pd.get("itemKey") or {}
        price = pd.get("price") or {}
        if (
            key.get("inventoryType") == "CHAMPION_SKIN"
            and key.get("itemId") == item_id
            and key.get("subInventoryType") in ("RECOLOR", "", None)
            and price.get("currencyType") == "IP"
        ):
            ip_options.append({"price": price.get("price"), "key": key, "originalPrice": price.get("originalPrice"), "purchasableFlag": price.get("purchasable")})
    info = {
        "eligible": False,
        "itemId": item_id,
        "name": item.get("name"),
        "apiOwned": item.get("owned") is True,
        "apiInactiveDate": item.get("inactiveDate"),
        "dependencies": dep_rows,
        "validationErrors": errors,
        "ipOptions": ip_options,
    }
    if item.get("inventoryType") not in ("CHAMPION_SKIN", None):
        info.update(decision="unexpected_type", reason=f"非CHAMPION_SKIN: {item.get('inventoryType')}")
        return info
    if item.get("subInventoryType") not in ("RECOLOR", None, ""):
        info.update(decision="unexpected_subtype", reason=f"非RECOLOR: {item.get('subInventoryType')}")
        return info
    if item.get("owned") is True:
        info.update(decision="already_owned", reason="接口标记为已拥有")
        return info
    if not ip_options:
        info.update(decision="no_single_ip_price", reason="没有该炫彩的蓝色精粹单项报价")
        return info
    missing = [f"{d['inventoryType']}:{d['itemId']}" for d in dep_rows if not d["owned"]]
    if missing:
        info.update(decision="prerequisite_missing", reason="依赖未拥有: " + ", ".join(missing))
        return info
    if errors:
        info.update(decision="validation_error", reason="接口校验错误: " + ", ".join(errors))
        return info
    if is_expired(item.get("inactiveDate"), now):
        info.update(decision="expired", reason="限时报价已过期")
        return info
    if len(ip_options) > 1:
        info.update(decision="ambiguous_ip_price", reason="存在多个单项IP报价")
        return info
    price = ip_options[0]["price"]
    if not isinstance(price, int) or isinstance(price, bool) or price <= 0:
        info.update(decision="invalid_price", reason=f"价格异常: {price!r}")
        return info
    info.update(eligible=True, decision="eligible", price=price, itemKey=ip_options[0]["key"], reason="")
    return info


def unmet_catalog_requirements(requirements, owned_skins, owned_champs):
    """目录 requirements 中的原皮肤/英雄必须已拥有。

    实测：部分商品的 purchasable-item 的 dependencies 漏列原皮肤，只校验接口会误以为可买，
    但商店后台会以 RPC_ERROR 拒绝。因此同时核对目录要求与实时库存。
    """
    unmet = []
    for req in (requirements or []):
        itype = req.get("inventoryType")
        iid = req.get("itemId")
        try:
            iid = int(iid)
        except (TypeError, ValueError):
            unmet.append(f"{itype}:{iid}")
            continue
        if itype == "CHAMPION_SKIN":
            owned = iid in owned_skins
        elif itype == "CHAMPION":
            owned = iid in owned_champs
        else:
            owned = False
        if not owned:
            unmet.append(f"{itype}:{iid}")
    return unmet


def scan_all(lcu, workers=6):
    """实时全量扫描所有未拥有炫彩；只读。返回 (summary, rows)。"""
    store_ready = get_json(lcu, "/lol-store/v1/store-ready")
    if store_ready is not True:
        raise RuntimeError(f"商店未就绪: {store_ready!r}")
    wallet = fetch_wallet(lcu)
    identity, level = fetch_identity(lcu)
    catalog = get_json(lcu, "/lol-store/v1/skins")
    skin_inv = get_json(lcu, "/lol-inventory/v2/inventory/CHAMPION_SKIN")
    champ_inv = get_json(lcu, "/lol-inventory/v2/inventory/CHAMPION")
    owned_skins, owned_champs = owned_sets_from_inventories(skin_inv, champ_inv)
    recolors = [
        c for c in (catalog.get("catalog") or [])
        if c.get("inventoryType") == "CHAMPION_SKIN" and c.get("subInventoryType") == "RECOLOR"
    ]
    unowned = [c for c in recolors if int(c["itemId"]) not in owned_skins]
    log(f"扫描：未拥有炫彩 {len(unowned)} 个，已拥有炫彩 {len(recolors) - len(unowned)} 个；实时查询购买资格…")
    tl = threading.local()

    def query(c):
        if not hasattr(tl, "lcu"):
            tl.lcu = lcu.clone()
        iid = int(c["itemId"])
        last = ""
        for attempt in range(4):
            try:
                status, data = tl.lcu.call(ITEM_PATH.format(iid))
                if status == 200 and isinstance(data, dict):
                    return iid, evaluate_item(data, iid)
                last = f"HTTP {status}: {str(data)[:200]}"
                if 400 <= status < 500 and status != 429:
                    break
            except Exception as exc:
                last = f"{type(exc).__name__}: {exc}"
            time.sleep(0.25 * (attempt + 1))
        return iid, {"eligible": False, "decision": "api_failed", "reason": last or "未知错误"}

    t0 = time.time()
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(query, c) for c in unowned]
        done = 0
        for fut in concurrent.futures.as_completed(futs):
            iid, ev = fut.result()
            results[iid] = ev
            done += 1
            if done % 200 == 0 or done == len(unowned):
                log(f"资格查询进度 {done}/{len(unowned)}（{time.time() - t0:.1f} 秒）")
    rows = []
    for c in recolors:
        iid = int(c["itemId"])
        if iid in owned_skins:
            continue
        ev = dict(results.get(iid) or {"eligible": False, "decision": "api_failed", "reason": "无结果"})
        ev.update(
            catalogIp=c.get("ip"),
            catalogRp=c.get("rp"),
            catalogInactiveDate=c.get("inactiveDate"),
            catalogRequirements=c.get("requirements") or [],
            ownedByInventory=False,
        )
        unmet = unmet_catalog_requirements(c.get("requirements") or [], owned_skins, owned_champs)
        ev["catalogRequirementsMet"] = not unmet
        if ev.get("eligible") and unmet:
            ev["apiEligible"] = True
            ev["eligible"] = False
            ev["decision"] = "catalog_requirement_missing"
            ev["reason"] = "目录要求的原皮肤/英雄未拥有: " + ", ".join(unmet) + "（商店后台会拒绝单独购买）"
        rows.append(ev)
    eligible = sorted(
        [r for r in rows if r.get("eligible")],
        key=lambda r: (r["price"], r["itemId"]),
    )
    summary = {
        "scannedAt": now_iso(),
        "storeReady": store_ready,
        "wallet": wallet,
        "identityHash": identity,
        "summonerLevel": level,
        "catalogRecolors": len(recolors),
        "ownedRecolors": len(recolors) - len(unowned),
        "unownedQueried": len(unowned),
        "eligibleCount": len(eligible),
        "eligibleTotalCost": sum(r["price"] for r in eligible),
        "eligibleByPrice": count_by_price(eligible),
        "decisions": count_decisions(rows),
        "ownedSkinCount": len(owned_skins),
        "ownedChampionCount": len(owned_champs),
    }
    return summary, rows, eligible


def count_by_price(rows):
    out = {}
    for r in rows:
        k = str(r.get("price"))
        out[k] = out.get(k, 0) + 1
    return out


def count_decisions(rows):
    out = {}
    for r in rows:
        k = r.get("decision", "unknown")
        out[k] = out.get(k, 0) + 1
    return out


def build_plan(eligible, only_ids=(), max_price=0, max_total=0, reserve=0, wallet=None, limit=0):
    """按价格升序选单；只控制本次支出，绝不把余额花到 reserve 以下。"""
    rows = sorted(eligible, key=lambda r: (int(r["price"]), int(r["itemId"])))
    allowed = set(int(x) for x in only_ids) if only_ids else None
    if wallet is not None:
        budget = int(wallet) - max(0, int(reserve))
        if max_total > 0:
            budget = min(budget, int(max_total))
    else:
        budget = int(max_total) if max_total > 0 else None
    planned = []
    remaining = budget
    for row in rows:
        if allowed is not None and int(row["itemId"]) not in allowed:
            continue
        price = int(row["price"])
        if max_price > 0 and price > max_price:
            continue
        if remaining is not None and price > remaining:
            # rows 已按价格升序，后面的更贵；仍保留 continue 以兼容未排序调用方的传入。
            continue
        planned.append(row)
        if remaining is not None:
            remaining -= price
        if limit > 0 and len(planned) >= limit:
            break
    return planned


def load_pending_uncertain(runs_dir):
    """读取历史运行留下的未确认订单；同一 itemId 保留最新记录。只读。"""
    latest = {}
    for p in sorted(Path(runs_dir).glob("buy-*/pending.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            for row in data.get("items") or []:
                iid = int(row["itemId"])
                item = dict(row)
                item["itemId"] = iid
                item["runDir"] = str(p.parent)
                latest[iid] = item
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return latest


# ---------------------------------------------------------------- 下单与核对
def compact_purchase_response(status, body):
    if isinstance(body, dict):
        info = {"httpStatus": status, "responseKeys": sorted(body.keys())}
        for k in ("errorCode", "message", "errors", "type"):
            if k in body:
                info[k] = body[k]
        txs = body.get("transactions")
        if isinstance(txs, list):
            info["transactionCount"] = len(txs)
            info["transactions"] = txs[:5]
        for k, v in body.items():
            if k not in ("transactions",) and isinstance(v, (str, int, float, bool)) and len(str(v)) < 200:
                if k not in info and k not in ("message", "errorCode"):
                    info[k] = v
        return info
    return {"httpStatus": status, "bodyPreview": str(body)[:800]}


def raw_preview(body, limit=1600):
    text = json.dumps(body, ensure_ascii=False) if isinstance(body, (dict, list)) else str(body)
    return text[:limit] + ("…" if len(text) > limit else "")


def poll_owned(lcu, item_id, timeout):
    deadline = time.time() + timeout
    while True:
        try:
            if item_id in fetch_owned_skins(lcu, attempts=2):
                return True
        except Exception:
            pass
        if time.time() >= deadline:
            return False
        time.sleep(0.35)


def wait_balance(lcu, before, expected_spent, timeout=6.0):
    """等待钱包反映本次扣款；返回 (观察到的余额, 是否看到预期扣款)。"""
    deadline = time.time() + timeout
    last = None
    while True:
        try:
            last = fetch_wallet(lcu)
            if before - last >= expected_spent:
                return last, True
        except Exception:
            pass
        if time.time() >= deadline:
            return (before if last is None else last), False
        time.sleep(0.3)


def make_report(outdir, run_info, summary_start, planned, outcomes, final_summary, final_rows, final_eligible, final_wallet, final_identity, bought_total_price, stop_reason, final_error=None):
    successes = [o for o in outcomes if o["outcome"] == "success"]
    not_bought = [o for o in outcomes if o["outcome"] != "success"]
    failed_verify = [o for o in successes if o.get("itemId") not in set(final_summary.get("owned_skin_ids", []))] if final_summary else []
    report = {
        "generatedAt": now_iso(),
        "run": run_info,
        "stopReason": stop_reason,
        "finalError": final_error,
        "start": summary_start,
        "plannedCount": len(planned),
        "plannedTotalCost": sum(p["price"] for p in planned),
        "successCount": len(successes),
        "successTotalPrice": sum(o["price"] for o in successes),
        "boughtThisRunPrice": bought_total_price,
        "outcomes": outcomes,
        "finalWallet": final_wallet,
        "finalIdentityHash": final_identity,
        "finalIdentityMatches": (final_identity == summary_start.get("identityHash")) if final_identity is not None else None,
        "pendingUncertain": run_info.get("pendingUncertain", []),
        "walletDelta": (summary_start["wallet"] - final_wallet) if (summary_start.get("wallet") is not None and final_wallet is not None) else None,
        "final": final_summary,
        "finalEligibleRemainingCount": len(final_eligible) if final_eligible is not None else None,
        "finalEligibleRemaining": final_eligible,
        "successesMissingFromFinalInventory": failed_verify,
    }
    write_json(Path(outdir) / "report.json", report)
    lines = []
    lines.append("# 英雄联盟炫彩蓝色精粹自动购买报告")
    lines.append("")
    lines.append(f"- 运行目录：{outdir}")
    lines.append(f"- 开始：{run_info['startedAt']}　结束：{run_info['finishedAt']}")
    lines.append(f"- 模式：{'实际购买' if run_info['apply'] else '仅预览'}")
    if run_info.get("only"):
        lines.append(f"- 指定范围（--only）：{run_info['only']}")
    if run_info.get("limit"):
        lines.append(f"- 本次单数上限（--limit）：{run_info['limit']}")
    lines.append(f"- 计划购买：{len(planned)} 件，按报价合计 {sum(p['price'] for p in planned):,} 蓝色精粹")
    lines.append(f"- 本次成功购买：{len(successes)} 件，成交价合计 {sum(o['price'] for o in successes):,} 蓝色精粹")
    lines.append(f"- 开始余额：{summary_start.get('wallet'):,}　期末余额：{final_wallet:,}" if isinstance(final_wallet, int) else f"- 开始余额：{summary_start.get('wallet')}　期末余额：未知")
    if isinstance(final_wallet, int):
        lines.append(f"- 钱包实际减少：{summary_start['wallet'] - final_wallet:,} 蓝色精粹")
    if final_summary:
        lines.append(f"- 最终实时复核：仍可购买但未拥有 **{len(final_eligible)}** 件（合计 {sum(x['price'] for x in final_eligible):,} 蓝色精粹）")
        lines.append(f"- 最终目录口径：未拥有炫彩 {final_summary.get('unownedQueried')} 个；有蓝色精粹单项报价且满足依赖/校验的可购买 {final_summary.get('eligibleCount')} 个")
        lines.append(f"- 最终资格分类：{json.dumps(final_summary.get('decisions'), ensure_ascii=False)}")
    if stop_reason:
        lines.append(f"- 停止原因：{stop_reason}")
    if final_error:
        lines.append(f"- 最终复核异常：{final_error}")
    if run_info.get("pendingUncertain"):
        lines.append("- 上一轮仍有未确认订单（本次未自动重试）：" + "、".join(f"{x.get('itemId')} {x.get('name','')}" for x in run_info["pendingUncertain"]))
    if failed_verify:
        lines.append(f"- ⚠ 已报告成功但最终库存未见：{failed_verify}")
    lines.append("")
    lines.append("## 本次成功购买清单")
    lines.append("")
    lines.append("| itemId | 名称 | 蓝色精粹 |")
    lines.append("| --- | --- | ---: |")
    for o in successes:
        lines.append(f"| {o['itemId']} | {str(o.get('name','')).replace('|','\\|')} | {o['price']:,} |")
    if not_bought:
        lines.append("")
        lines.append("## 本次未成交/跳过")
        lines.append("")
        lines.append("| itemId | 名称 | 报价 | 结果 | 说明 |")
        lines.append("| --- | --- | ---: | --- | --- |")
        for o in not_bought:
            lines.append(f"| {o['itemId']} | {str(o.get('name','')).replace('|','\\|')} | {o.get('price','')} | {o['outcome']} | {str(o.get('detail','')).replace('|','\\|')[:200]} |")
    lines.append("")
    lines.append("说明：只购买实时接口确认的蓝色精粹（IP）单件报价；RP 商品、缺原皮肤/英雄的炫彩、缺少蓝色精粹单项报价的炫彩均未下单。逐单原始记录见 journal.jsonl，最终库存/钱包复核见 report.json。")
    (Path(outdir) / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


# ---------------------------------------------------------------- 主流程
def main(argv=None):
    ap = argparse.ArgumentParser(description="英雄联盟炫彩蓝色精粹自动购买（默认仅预览）")
    ap.add_argument("--apply", action="store_true", help="真实下单；不加则只预览")
    ap.add_argument("--max-price", type=int, default=0, help="单价上限（蓝色精粹），0 表示不设上限；默认0")
    ap.add_argument("--max-total", type=int, default=0, help="本次运行总花费上限（蓝色精粹），0 表示不限制")
    ap.add_argument("--reserve", type=int, default=0, help="购买后至少保留的蓝色精粹余额，默认0")
    ap.add_argument("--only", default="", help="仅处理这些 itemId（逗号分隔），用于首单验证/补买")
    ap.add_argument("--limit", type=int, default=0, help="本次最多购买件数，0 表示不限制")
    ap.add_argument("--delay-min", type=float, default=0.65, help="相邻订单最短间隔秒数")
    ap.add_argument("--delay-max", type=float, default=1.0, help="相邻订单最长间隔秒数")
    ap.add_argument("--workers", type=int, default=6, help="只读资格扫描并发数")
    ap.add_argument("--confirm-timeout", type=float, default=30.0, help="下单后等待库存/余额确认的秒数，默认30")
    ap.add_argument("--request-timeout", type=float, default=20.0, help="单次 LCU 请求超时秒数，默认20")
    ap.add_argument("--client-dir", default=None, help="LeagueClient 安装目录；默认自动发现")
    ap.add_argument("--lockfile", default=None, help="显式 LCU lockfile 路径；默认自动发现")
    ap.add_argument("--runs-dir", default=None, help="报告/日志根目录，默认程序旁的 runs")
    ap.add_argument("--retry-uncertain", action="store_true", help="人工确认上一轮未确认订单无风险后，允许自动重试这些商品")
    args = ap.parse_args(argv)
    if args.delay_min < 0 or args.delay_max < args.delay_min:
        ap.error("delay 参数不合法")
    if args.limit < 0 or args.max_price < 0 or args.max_total < 0 or args.reserve < 0:
        ap.error("limit / max-price / max-total / reserve 不能为负数")
    if args.workers < 1 or args.workers > 32:
        ap.error("--workers 必须在 1..32 之间")
    if args.confirm_timeout <= 0 or args.request_timeout <= 0:
        ap.error("confirm-timeout / request-timeout 必须大于 0")
    only_ids = []
    if args.only.strip():
        try:
            only_ids = sorted({int(x.strip()) for x in args.only.split(",") if x.strip()})
        except ValueError:
            ap.error("--only 必须是逗号分隔的数字 itemId")

    runs_dir = Path(args.runs_dir).expanduser().resolve() if args.runs_dir else BASE / "runs"
    lock = SingleInstanceLock(LOCK_FILE)
    if args.apply and not lock.acquire():
        print(f"已有另一个购买程序在运行（排他锁 {LOCK_FILE}）。同一时间只允许一个 --apply 实例。", file=sys.stderr)
        return 3
    outdir = None
    logger = None
    try:
        lcu = Lcu(client_dir=args.client_dir, lockfile=args.lockfile, timeout=args.request_timeout)
        log(f"已连接本机客户端（来源：{getattr(lcu, 'source', '显式地址')}）")
        store_ready = get_json(lcu, "/lol-store/v1/store-ready")
        if store_ready is not True:
            raise RuntimeError(f"客户端商店尚未就绪: {store_ready!r}")
        identity0, _ = fetch_identity(lcu)
        summary_start, rows_start, eligible_start = scan_all(lcu, workers=args.workers)
        if summary_start["identityHash"] != identity0:
            raise RuntimeError("扫描期间账号发生变化，已中止")
        planned = build_plan(eligible_start, only_ids=only_ids, max_price=args.max_price,
                             max_total=args.max_total, reserve=args.reserve,
                             wallet=summary_start["wallet"], limit=args.limit)
        # 上一轮结果不确定的订单不自动重试；先在实际库存里核对，已到账的直接忽略，仍未到账则暂停该商品。
        pending_unowned = {}
        pending = load_pending_uncertain(runs_dir)
        if pending:
            owned_now = fetch_owned_skins(lcu)
            pending_unowned = {iid: p for iid, p in pending.items() if iid not in owned_now}
        pending_blocked = {} if args.retry_uncertain else pending_unowned
        if pending_blocked:
            planned = [r for r in planned if int(r["itemId"]) not in pending_blocked]
            for iid in pending_blocked:
                log(f"⚠ 上一轮订单 {iid} 尚未确认到账，本次不自动重试；人工核对后可加 --retry-uncertain")

        stamp = now_tag()
        prefix = "buy-" if args.apply else "preview-"
        outdir = runs_dir / (prefix + stamp)
        suffix = 1
        while outdir.exists():
            suffix += 1
            outdir = runs_dir / f"{prefix}{stamp}-{suffix}"
        outdir.mkdir(parents=True, exist_ok=False)
        log_path = outdir / "journal.jsonl"
        logger = JsonlLogger(log_path)
        write_json(outdir / "plan.json", planned)
        write_json(outdir / "scan_start.json", {"summary": summary_start, "rows": rows_start})
        log(f"实时可购买 {len(eligible_start)} 件，合计 {summary_start['eligibleTotalCost']:,} 蓝色精粹；当前余额 {summary_start['wallet']:,}")
        if args.max_price > 0 or args.max_total > 0 or args.reserve > 0 or only_ids or args.limit:
            log(f"本次筛选后计划 {len(planned)} 件，合计 {sum(r['price'] for r in planned):,} 蓝色精粹（单价上限={args.max_price or '无'}，总花费上限={args.max_total or '无'}，保留余额={args.reserve}，only={only_ids or '无'}，limit={args.limit or '无'}）")
        price_counts = {}
        for r in planned:
            price_counts[r["price"]] = price_counts.get(r["price"], 0) + 1
        log("计划价格分布：" + ("、".join(f"{price:,}精粹×{count}" for price, count in sorted(price_counts.items())) if price_counts else "无"))
        log(f"本次运行目录：{outdir}")
        for p in planned[:10]:
            log(f"  计划 {p['itemId']} {p['name']}  {p['price']:,} 蓝色精粹")
        if len(planned) > 10:
            log(f"  … 其余 {len(planned)-10} 件见 plan.json")
        if not args.apply:
            log("预览模式：未下单。确认无误后加 --apply 执行。")
            run_info = {"apply": False, "startedAt": summary_start["scannedAt"], "finishedAt": now_iso(), "only": only_ids, "limit": args.limit, "maxPrice": args.max_price, "maxTotal": args.max_total, "reserve": args.reserve, "args": vars(args), "pendingUncertain": list(pending_unowned.values())}
            make_report(outdir, run_info, summary_start, planned, [], summary_start, rows_start, eligible_start, summary_start["wallet"], identity0, 0, "preview", None)
            return 0

        run_started = now_iso()
        logger.event("run_start", args=vars(args), wallet=summary_start["wallet"], eligibleCount=len(eligible_start), plannedCount=len(planned), plannedTotal=sum(p["price"] for p in planned), outdir=str(outdir))
        outcomes = []
        for iid, p in pending_blocked.items():
            o = {"itemId": int(iid), "name": p.get("name") or "", "price": int(p.get("price") or 0), "outcome": "blocked_by_previous_uncertain", "detail": "上一轮订单结果未确认；本次跳过，人工核对后可显式加 --retry-uncertain"}
            outcomes.append(o)
            logger.event("blocked_previous_uncertain", **o)
        bought_total_price = 0
        bought_count = 0
        stop_reason = None
        current_wallet = summary_start["wallet"]
        committed_spend = 0
        for idx, cand in enumerate(planned, 1):
            iid = int(cand["itemId"])
            name = cand.get("name") or ""
            planned_price = int(cand["price"])
            if args.limit and bought_count >= args.limit:
                stop_reason = f"达到本次 --limit={args.limit}"
                break
            try:
                if fetch_identity(lcu)[0] != identity0:
                    stop_reason = "账号发生变化，停止下单"
                    logger.event("stop", reason=stop_reason)
                    break
                owned_now, owned_champs_now = fetch_owned(lcu)
                if iid in owned_now:
                    o = {"itemId": iid, "name": name, "price": planned_price, "outcome": "already_owned_before_attempt", "detail": "下单前库存已拥有，跳过"}
                    outcomes.append(o)
                    logger.event("skip", **o)
                    log(f"[{idx}/{len(planned)}] 已拥有跳过 {iid} {name}")
                    continue
                unmet_now = unmet_catalog_requirements(cand.get("catalogRequirements") or [], owned_now, owned_champs_now)
                if unmet_now:
                    o = {"itemId": iid, "name": name, "price": planned_price, "outcome": "skipped_revalidation", "decision": "catalog_requirement_missing", "detail": "下单前库存核对：目录要求的原皮肤/英雄未拥有: " + ", ".join(unmet_now)}
                    outcomes.append(o)
                    logger.event("skip_revalidation", **o)
                    log(f"[{idx}/{len(planned)}] 复核不可买，跳过 {iid} {name}：{o['detail']}")
                    continue
                # 每单前强制使用实时 purchasable-item 重新核验
                ev = evaluate_item(fetch_purchasable(lcu, iid), iid)
                if not ev.get("eligible"):
                    o = {"itemId": iid, "name": name, "price": planned_price, "outcome": "skipped_revalidation", "decision": ev.get("decision"), "detail": ev.get("reason", "")}
                    outcomes.append(o)
                    logger.event("skip_revalidation", **o, evaluation=ev)
                    log(f"[{idx}/{len(planned)}] 复核不可买，跳过 {iid} {name}：{ev.get('decision')} {ev.get('reason','')}")
                    continue
                if int(ev["price"]) != planned_price:
                    stop_reason = f"价格变化 {iid}: 计划 {planned_price}，实时 {ev['price']}；停止以避免误购"
                    logger.event("price_changed", itemId=iid, name=name, planned=planned_price, live=ev["price"])
                    log(f"[{idx}/{len(planned)}] 价格变化 {iid} {planned_price}->{ev['price']}，停止")
                    break
                price = int(ev["price"])
                try:
                    current_wallet = fetch_wallet(lcu)
                except Exception as exc:
                    stop_reason = f"读取余额失败: {exc}"
                    logger.event("wallet_read_failed", error=str(exc))
                    break
                if current_wallet < price:
                    stop_reason = f"蓝色精粹不足：余额 {current_wallet}，下一件 {iid} 需要 {price}"
                    o = {"itemId": iid, "name": name, "price": price, "outcome": "insufficient_funds", "detail": stop_reason}
                    outcomes.append(o)
                    logger.event("insufficient_funds", **o)
                    log(f"[{idx}/{len(planned)}] {stop_reason}")
                    break
                if current_wallet - price < args.reserve:
                    stop_reason = f"为保留余额 {args.reserve}，停止购买：当前余额 {current_wallet}，下一件 {iid} 需要 {price}"
                    o = {"itemId": iid, "name": name, "price": price, "outcome": "reserve_reached", "detail": stop_reason}
                    outcomes.append(o)
                    logger.event("reserve_reached", **o)
                    log(f"[{idx}/{len(planned)}] {stop_reason}")
                    break
                if args.max_total > 0 and committed_spend + price > args.max_total:
                    stop_reason = f"达到本次总花费上限 {args.max_total}（已成交 {committed_spend}，下一件 {price}）"
                    o = {"itemId": iid, "name": name, "price": price, "outcome": "budget_reached", "detail": stop_reason}
                    outcomes.append(o)
                    logger.event("budget_reached", **o)
                    log(f"[{idx}/{len(planned)}] {stop_reason}")
                    break
            except Exception as exc:
                stop_reason = f"下单前核验异常（{type(exc).__name__}: {exc}），未发送订单"
                logger.event("precheck_error", itemId=iid, error=str(exc))
                log(f"[{idx}/{len(planned)}] {stop_reason}")
                break

            # 仅提交一件、IP 币种、source=cdp；itemKey 与公开实测可用请求一致
            payload = {
                "items": [{
                    "itemKey": {"inventoryType": "CHAMPION_SKIN", "itemId": iid},
                    "purchaseCurrencyInfo": {"currencyType": "IP", "price": price, "purchasable": True},
                    "quantity": 1,
                    "source": "cdp",
                }]
            }
            wallet_before = current_wallet
            started = now_iso()
            t_attempt = time.time()
            http_status = None
            body = None
            error_text = None
            logger.event("purchase_attempt", index=idx, total=len(planned), itemId=iid, name=name, price=price, walletBefore=wallet_before, payload=payload)
            log(f"[{idx}/{len(planned)}] 下单 {iid} {name}  {price:,} 精粹（余额 {wallet_before:,}）…")
            try:
                http_status, body = lcu.call(PURCHASE_PATH, "POST", payload)
            except Exception as exc:
                error_text = f"{type(exc).__name__}: {exc}"
            elapsed = round(time.time() - t_attempt, 3)
            resp_summary = compact_purchase_response(http_status, body) if error_text is None else {"exception": error_text}
            logger.event("purchase_response", itemId=iid, price=price, httpStatus=http_status, elapsedSec=elapsed, response=resp_summary, bodyPreview=raw_preview(body) if error_text is None else None)
            log(f"    响应 HTTP={http_status} elapsed={elapsed}s {json.dumps(resp_summary, ensure_ascii=False)[:500]}")
            txs = body.get("transactions") if isinstance(body, dict) else None
            has_tx = isinstance(txs, list) and len(txs) > 0
            is_store_rpc_reject = (
                http_status == 500
                and isinstance(body, dict)
                and body.get("errorCode") == "RPC_ERROR"
                and "store.storefrontserver" in str(body.get("message") or "")
            )

            # 任何响应后都先查库存（成功以永久库存为准），再查钱包
            owned_wait = args.confirm_timeout
            if not error_text and ((is_store_rpc_reject and not has_tx) or (http_status is not None and 400 <= http_status < 500)):
                owned_wait = min(owned_wait, 1.0)
            owned_after = poll_owned(lcu, iid, timeout=owned_wait)
            if owned_after:
                wallet_after, saw_expected = wait_balance(lcu, wallet_before, price, timeout=min(10.0, args.confirm_timeout))
                spent = wallet_before - wallet_after
                outcome = {
                    "itemId": iid, "name": name, "price": price, "outcome": "success",
                    "walletBefore": wallet_before, "walletAfter": wallet_after, "balanceDropObserved": spent,
                    "expectedPrice": price, "exactBalanceMatch": spent == price, "walletExpectedDropSeen": saw_expected,
                    "httpStatus": http_status, "transactionSeen": has_tx,
                }
                if error_text:
                    outcome["detail"] = "请求异常但库存已到账：" + error_text
                elif not has_tx:
                    outcome["detail"] = "响应未见transactions，但库存已到账"
                outcomes.append(outcome)
                bought_count += 1
                bought_total_price += price
                committed_spend += price
                current_wallet = wallet_after
                logger.event("purchase_success", **outcome)
                log(f"    成功 {iid} {name}：库存已拥有，余额 {wallet_after:,}（变动 {spent:,}）")
                if spent not in (0, price):
                    logger.event("wallet_mismatch", itemId=iid, expected=price, observed=spent)
                if not error_text and http_status == 200 and has_tx and elapsed > 20:
                    pass
                # 成功后的节流
                if idx < len(planned) and not (args.limit and bought_count >= args.limit):
                    time.sleep(random.uniform(args.delay_min, args.delay_max))
                continue

            # 库存未见该炫彩：区分确定失败 / 不确定
            try:
                wallet_after = fetch_wallet(lcu)
                wallet_known = True
            except Exception:
                wallet_after = wallet_before
                wallet_known = False
            balance_dropped = wallet_before - wallet_after
            if is_store_rpc_reject and not has_tx and wallet_known and balance_dropped == 0:
                # 商店后台明确拒绝，且等待后库存未到账、余额未变：本次不成交，不重试同一商品，继续其余商品。
                outcome = {
                    "itemId": iid, "name": name, "price": price, "outcome": "rejected_by_store_rpc",
                    "httpStatus": http_status, "detail": "商店后台 RPC_ERROR 拒绝；库存未到账、余额未变；本次跳过，不重试同一商品",
                    "walletBefore": wallet_before, "walletAfter": wallet_after, "transactionSeen": has_tx,
                }
                outcomes.append(outcome)
                logger.event("purchase_rpc_rejected", **outcome, response=resp_summary)
                log(f"    ✗ 商店后台拒绝（{body.get('errorCode')}），库存未到账、余额未变；记录并跳过 {iid}，继续其余商品")
                if idx < len(planned) and not (args.limit and bought_count >= args.limit):
                    time.sleep(random.uniform(args.delay_min, args.delay_max))
                continue
            if error_text or http_status is None or http_status >= 500 or http_status == 429 or not wallet_known or balance_dropped != 0:
                outcome = {"itemId": iid, "name": name, "price": price, "outcome": "uncertain_stop", "httpStatus": http_status, "detail": error_text or (("余额读取失败，无法确认是否扣款" if not wallet_known else "响应异常且库存未到账，余额变化=" + str(balance_dropped))), "walletBefore": wallet_before, "walletAfter": wallet_after, "transactionSeen": has_tx}
                outcomes.append(outcome)
                stop_reason = f"订单结果不确定：{iid} {name}（HTTP {http_status}，库存未见，余额变化 {balance_dropped}）；已停止，需人工核对，绝不盲目重试"
                logger.event("purchase_uncertain", **outcome, response=resp_summary)
                write_json(outdir / "pending.json", {"createdAt": now_iso(), "items": [outcome]})
                pending_unowned[iid] = dict(outcome, runDir=str(outdir))
                log(f"    ⚠ {stop_reason}")
                break
            if http_status == 200 and has_tx:
                outcome = {"itemId": iid, "name": name, "price": price, "outcome": "uncertain_stop", "httpStatus": http_status, "detail": "HTTP 200 且有 transactions，但库存尚未见；停止等待人工核对", "walletBefore": wallet_before, "walletAfter": wallet_after, "transactionSeen": True}
                outcomes.append(outcome)
                stop_reason = f"订单结果不确定：{iid} {name} 响应含交易但库存未到账；已停止等待核对"
                logger.event("purchase_uncertain", **outcome, response=resp_summary)
                write_json(outdir / "pending.json", {"createdAt": now_iso(), "items": [outcome]})
                pending_unowned[iid] = dict(outcome, runDir=str(outdir))
                log(f"    ⚠ {stop_reason}")
                break
            if http_status == 200:
                outcome = {"itemId": iid, "name": name, "price": price, "outcome": "failed_no_transaction", "httpStatus": http_status, "detail": "HTTP 200 但无 transactions，库存未见，余额未变", "walletBefore": wallet_before, "walletAfter": wallet_after}
                outcomes.append(outcome)
                logger.event("purchase_failed", **outcome, response=resp_summary)
                log(f"    ✗ 未成交（无交易记录，余额未变） {iid} {name}；已跳过，不盲目重试")
                if idx < len(planned) and not (args.limit and bought_count >= args.limit):
                    time.sleep(random.uniform(args.delay_min, args.delay_max))
                continue
            # HTTP 4xx：确认库存未到账且余额未变，按拒绝处理
            outcome = {"itemId": iid, "name": name, "price": price, "outcome": "rejected_http_" + str(http_status), "httpStatus": http_status, "detail": json.dumps(resp_summary, ensure_ascii=False)[:300], "walletBefore": wallet_before, "walletAfter": wallet_after}
            outcomes.append(outcome)
            logger.event("purchase_rejected", **outcome, response=resp_summary)
            log(f"    ✗ 被拒绝 HTTP {http_status}：{str(resp_summary.get('message') or resp_summary.get('errorCode') or '')[:200]}；库存未变，跳过 {iid}")
            if http_status in (401, 403, 404):
                stop_reason = f"接口认证/路径异常 HTTP {http_status}，停止后续下单"
                break
            if idx < len(planned) and not (args.limit and bought_count >= args.limit):
                time.sleep(random.uniform(args.delay_min, args.delay_max))

        run_finished = now_iso()
        logger.event("run_end", started=run_started, finished=run_finished, successCount=bought_count, successTotal=bought_total_price, stopReason=stop_reason)
        # 最终独立复核：重新读取钱包 + 全量扫描
        final_summary = None
        final_rows = None
        final_eligible = None
        final_wallet = None
        final_identity = None
        final_error = None
        pending_still = list(pending_unowned.values())
        try:
            final_identity, _ = fetch_identity(lcu)
            final_wallet = fetch_wallet(lcu)
            final_summary, final_rows, final_eligible = scan_all(lcu, workers=args.workers)
            final_wallet = fetch_wallet(lcu)
            # 将最终库存中拥有的皮肤ID放入final_summary后保存
            owned_final_skins = fetch_owned_skins(lcu)
            final_summary = dict(final_summary)
            final_summary["owned_skin_ids"] = sorted(owned_final_skins)
            write_json(outdir / "scan_final.json", {"summary": final_summary, "rows": final_rows})
            logger.event("final_verify", finalWallet=final_wallet, walletStart=summary_start["wallet"], successCount=bought_count, remainingEligible=len(final_eligible), remainingEligibleCost=sum(x["price"] for x in final_eligible), identitySame=(final_identity == identity0), finalDecisions=final_summary["decisions"])
            log(f"最终复核：余额 {final_wallet:,}（起始 {summary_start['wallet']:,}，实际减少 {summary_start['wallet']-final_wallet:,}）；仍可买但未拥有 {len(final_eligible)} 件")
            pending_still = [p for iid, p in pending_unowned.items() if iid not in owned_final_skins]
            errors = []
            if final_identity != identity0:
                errors.append("最终复核时账号身份与开始时不同")
            expected_wallet = summary_start["wallet"] - bought_total_price
            if final_wallet != expected_wallet:
                errors.append(f"余额对账不一致：期望 {expected_wallet}，实际 {final_wallet}（本次成功 {bought_count} 件，合计 {bought_total_price}）")
            success_ids = {int(o["itemId"]) for o in outcomes if o["outcome"] == "success"}
            missing_ids = sorted(success_ids - owned_final_skins)
            if missing_ids:
                errors.append(f"已报告成功但最终库存未见: {missing_ids}")
            if errors:
                final_error = "；".join(errors)
                logger.event("final_verify_mismatch", error=final_error)
                log(f"最终复核异常：{final_error}")
        except Exception as exc:
            final_error = f"{type(exc).__name__}: {exc}"
            logger.event("final_verify_error", error=final_error)
            log(f"最终复核异常：{final_error}")
            if final_summary is not None:
                try:
                    final_summary["owned_skin_ids"] = sorted(fetch_owned_skins(lcu))
                except Exception:
                    final_summary["owned_skin_ids"] = []
        run_info = {"apply": True, "startedAt": run_started, "finishedAt": now_iso(), "only": only_ids, "limit": args.limit, "maxPrice": args.max_price, "maxTotal": args.max_total, "reserve": args.reserve, "args": vars(args), "pendingUncertain": pending_still}
        report = make_report(outdir, run_info, summary_start, planned, outcomes, final_summary, final_rows, final_eligible, final_wallet, final_identity, bought_total_price, stop_reason, final_error)
        if pending_still:
            log("仍需人工核对：" + "、".join(f"{p['itemId']} {p.get('name','')}" for p in pending_still))
        log(f"报告：{outdir / 'report.md'} ｜ 日志：{log_path}")
        if stop_reason or final_error or pending_still:
            return 2
        if final_eligible is None:
            return 2
        partial = bool(args.limit or only_ids or args.max_price > 0 or args.max_total > 0 or args.reserve > 0)
        if partial:
            return 0
        failures = [o for o in outcomes if o["outcome"] not in ("success", "already_owned_before_attempt")]
        if len(final_eligible) > 0 or failures:
            return 1
        return 0
    except Exception as exc:
        print(f"运行失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        if logger is not None:
            try:
                logger.event("fatal_error", error=f"{type(exc).__name__}: {exc}")
            except Exception:
                pass
        return 1
    finally:
        if logger is not None:
            logger.close()
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
