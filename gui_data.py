# -*- coding: utf-8 -*-
"""只读数据读取层：一次读取全部炫彩（含已拥有炫彩）以及原皮肤归属/拥有状态。"""
from __future__ import annotations

import concurrent.futures
import threading
import time

import buyer
from gui_logic import status_label


def _safe_progress(progress, message):
    if progress:
        try:
            progress(message)
        except Exception:
            pass


def _query_chroma(tl, lcu, iid):
    if not hasattr(tl, "lcu"):
        tl.lcu = lcu.clone()
    last = ""
    for attempt in range(4):
        try:
            status, data = tl.lcu.call(buyer.ITEM_PATH.format(iid))
            if status == 200 and isinstance(data, dict):
                return iid, buyer.evaluate_item(data, iid)
            last = f"HTTP {status}: {str(data)[:200]}"
            if 400 <= status < 500 and status != 429:
                break
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(0.25 * (attempt + 1))
    return iid, {"eligible": False, "decision": "api_failed", "reason": last or "未知错误"}


def _fetch_champion_assets(lcu, champion_ids, workers):
    """从客户端自带的只读游戏数据中取“炫彩 -> 原皮肤/英雄”归属映射。"""
    out = {}
    champ_names = {}
    if not champion_ids:
        return out, champ_names

    def fetch(cid):
        try:
            client = lcu.clone()
            status, data = client.call(f"/lol-game-data/assets/v1/champions/{cid}.json")
            if status != 200 or not isinstance(data, dict):
                return []
            local = []
            cname = str(data.get("name") or "")
            for skin in (data.get("skins") or []):
                try:
                    sid = int(skin.get("id"))
                except (TypeError, ValueError):
                    continue
                sname = str(skin.get("name") or "")
                for ch in (skin.get("chromas") or []):
                    try:
                        chid = int(ch.get("id"))
                    except (TypeError, ValueError):
                        continue
                    local.append((chid, sid, sname, int(cid), cname))
            return local
        except Exception:
            return []

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, max(1, len(champion_ids)))) as ex:
        for local in ex.map(fetch, sorted(champion_ids)):
            for chid, sid, sname, cid, cname in local:
                out[chid] = (sid, sname, cid, cname)
                if sname:
                    champ_names.setdefault(chid, cname)
    return out, champ_names


def load_catalog_snapshot(lcu, workers=8, progress=None):
    """实时读取目录、库存、原皮肤归属与未拥有炫彩的购买资格；全程只读。"""
    workers = max(1, int(workers))
    _safe_progress(progress, "正在读取钱包、账号与炫彩目录…")
    store_ready = buyer.get_json(lcu, "/lol-store/v1/store-ready")
    if store_ready is not True:
        raise RuntimeError(f"客户端商店尚未就绪：{store_ready!r}")
    wallet = buyer.fetch_wallet(lcu)
    identity, level = buyer.fetch_identity(lcu)
    catalog = buyer.get_json(lcu, "/lol-store/v1/skins")
    skin_inv = buyer.get_json(lcu, "/lol-inventory/v2/inventory/CHAMPION_SKIN")
    champ_inv = buyer.get_json(lcu, "/lol-inventory/v2/inventory/CHAMPION")
    owned_skins, owned_champs = buyer.owned_sets_from_inventories(skin_inv, champ_inv)
    raw_catalog = catalog.get("catalog") if isinstance(catalog, dict) else None
    if not isinstance(raw_catalog, list):
        raise RuntimeError("炫彩目录响应格式异常")
    recolors = [
        c for c in raw_catalog
        if isinstance(c, dict) and c.get("inventoryType") == "CHAMPION_SKIN" and c.get("subInventoryType") == "RECOLOR"
    ]

    # 所有皮肤名称/拥有情况（包含原皮肤和已拥有皮肤）
    skin_names = {}
    skin_min_owned = set()
    skin_champ = {}
    for c in raw_catalog:
        if c.get("inventoryType") == "CHAMPION_SKIN":
            try:
                skin_names[int(c.get("itemId"))] = str(c.get("name") or "")
            except (TypeError, ValueError):
                pass
    try:
        _safe_progress(progress, "正在读取已拥有皮肤与皮肤名称…")
        me = buyer.get_json(lcu, "/lol-summoner/v1/current-summoner")
        summoner_id = me.get("summonerId")
        if summoner_id is not None:
            skins_min = buyer.get_json(lcu, f"/lol-champions/v1/inventories/{summoner_id}/skins-minimal")
            if isinstance(skins_min, list):
                for s in skins_min:
                    if not isinstance(s, dict):
                        continue
                    try:
                        sid = int(s.get("id"))
                    except (TypeError, ValueError):
                        continue
                    if s.get("name"):
                        skin_names[sid] = str(s.get("name"))
                    if s.get("championId") is not None:
                        try:
                            skin_champ[sid] = int(s.get("championId"))
                        except (TypeError, ValueError):
                            pass
                    if (s.get("ownership") or {}).get("owned") is True:
                        skin_min_owned.add(sid)
    except Exception:
        # 皮肤名称与归属还会由目录/游戏数据补全，不因该只读辅助接口失败而中止
        pass

    # 先按目录 requirements 确定原皮肤；其余通过游戏数据/名称前缀补全
    parent_map = {}
    unresolved = []
    for c in recolors:
        try:
            iid = int(c.get("itemId"))
        except (TypeError, ValueError):
            continue
        parent = None
        for req in (c.get("requirements") or []):
            if isinstance(req, dict) and req.get("inventoryType") == "CHAMPION_SKIN":
                try:
                    parent = int(req.get("itemId"))
                except (TypeError, ValueError):
                    parent = None
                break
        if parent is None:
            p = c.get("parentItem") or {}
            if isinstance(p, dict) and p.get("inventoryType") == "CHAMPION_SKIN":
                try:
                    parent = int(p.get("itemId"))
                except (TypeError, ValueError):
                    parent = None
        if parent is not None:
            parent_map[iid] = parent
        else:
            unresolved.append((iid, c))

    needed_champs = set()
    for iid, c in unresolved:
        p = c.get("parentItem") or {}
        try:
            if isinstance(p, dict) and p.get("inventoryType") == "CHAMPION":
                needed_champs.add(int(p.get("itemId")))
        except (TypeError, ValueError):
            pass
    asset_map = {}
    if needed_champs:
        _safe_progress(progress, "正在读取原皮肤归属信息…")
        try:
            asset_map, _ = _fetch_champion_assets(lcu, needed_champs, workers)
        except Exception:
            asset_map = {}
    for iid, c in unresolved:
        hit = asset_map.get(iid)
        if hit:
            parent_map[iid] = hit[0]
            if hit[1]:
                skin_names.setdefault(hit[0], hit[1])
    # 名称前缀兜底（炫彩名以原皮肤名开头）
    still = [(iid, c) for iid, c in unresolved if iid not in parent_map]
    if still:
        prefixes = sorted(((name, sid) for sid, name in skin_names.items() if name and sid not in {int(x.get("itemId")) for x in recolors}), key=lambda x: len(x[0]), reverse=True)
        for iid, c in still:
            cname = str(c.get("name") or "")
            for name, sid in prefixes:
                if cname.startswith(name + " ") or cname.startswith(name + "·"):
                    parent_map[iid] = sid
                    break

    unowned = [c for c in recolors if int(c["itemId"]) not in owned_skins]
    _safe_progress(progress, f"实时查询购买资格：0/{len(unowned)}")
    tl = threading.local()
    results = {}
    t0 = time.time()
    if unowned:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_query_chroma, tl, lcu, int(c["itemId"])) for c in unowned]
            done = 0
            for fut in concurrent.futures.as_completed(futs):
                iid, ev = fut.result()
                results[iid] = ev
                done += 1
                if done % 50 == 0 or done == len(unowned):
                    _safe_progress(progress, f"实时查询购买资格：{done}/{len(unowned)}（{time.time() - t0:.1f} 秒）")

    rows = []
    for c in recolors:
        iid = int(c["itemId"])
        owned = iid in owned_skins
        pid = parent_map.get(iid)
        if pid is None:
            p = c.get("parentItem") or {}
            if isinstance(p, dict) and p.get("inventoryType") == "CHAMPION_SKIN":
                try:
                    pid = int(p.get("itemId"))
                except (TypeError, ValueError):
                    pid = None
        parent_name = skin_names.get(pid) if pid is not None else None
        if owned:
            ev = {"eligible": False, "decision": "already_owned", "reason": "已拥有，无需购买", "price": None, "itemId": iid}
        else:
            ev = dict(results.get(iid) or {"eligible": False, "decision": "api_failed", "reason": "无查询结果", "price": None})
            # API 依赖中若有原皮肤信息，用于补齐归属映射
            for d in ev.get("dependencies") or []:
                if d.get("inventoryType") == "CHAMPION_SKIN" and pid is None and d.get("itemId") is not None:
                    try:
                        pid = int(d.get("itemId"))
                        parent_name = parent_name or d.get("name")
                        parent_map[iid] = pid
                    except (TypeError, ValueError):
                        pass
            unmet = buyer.unmet_catalog_requirements(c.get("requirements") or [], owned_skins, owned_champs)
            ev["catalogRequirementsMet"] = not unmet
            if ev.get("eligible") and unmet:
                ev["apiEligible"] = True
                ev["eligible"] = False
                ev["decision"] = "catalog_requirement_missing"
                ev["reason"] = "目录要求的原皮肤/英雄未拥有: " + ", ".join(unmet) + "（商店后台会拒绝单独购买）"
        if parent_name is None and pid is not None:
            parent_name = f"皮肤 {pid}"
        parent_owned = bool((pid in owned_skins or pid in skin_min_owned) if pid is not None else False)
        hit = asset_map.get(iid)
        champion = hit[3] if hit else ""
        if not champion:
            tags = c.get("tags") or []
            if tags and isinstance(tags[0], str) and "_" not in tags[0]:
                champion = tags[0]
        decision = ev.get("decision") or "unknown"
        price = ev.get("price") if ev.get("eligible") else None
        rows.append({
            "itemId": iid,
            "name": str(c.get("name") or ev.get("name") or f"炫彩 {iid}"),
            "champion": champion,
            "parentSkinId": pid,
            "parentSkin": parent_name or "未知原皮肤",
            "parentOwned": parent_owned,
            "owned": owned,
            "eligible": bool(ev.get("eligible")),
            "price": price,
            "decision": decision,
            "status": status_label(decision, parent_owned),
            "reason": str(ev.get("reason") or ""),
            "catalogIp": c.get("ip"),
            "catalogRp": c.get("rp"),
            "catalogInactiveDate": c.get("inactiveDate"),
            "catalogRequirements": c.get("requirements") or [],
        })
    from gui_logic import sort_rows
    rows = sort_rows(rows)
    eligible = [r for r in rows if r.get("eligible")]
    by_price = {}
    for r in eligible:
        key = str(r["price"])
        by_price[key] = by_price.get(key, 0) + 1
    summary = {
        "scannedAt": buyer.now_iso(),
        "wallet": wallet,
        "identityHash": identity,
        "summonerLevel": level,
        "totalCatalog": len(recolors),
        "ownedChromas": sum(1 for r in rows if r["owned"]),
        "parentOwnedChromas": sum(1 for r in rows if r["parentOwned"]),
        "eligibleCount": len(eligible),
        "eligibleTotalCost": sum(r["price"] for r in eligible),
        "eligibleByPrice": by_price,
        "ownedSkinCount": len(owned_skins),
        "ownedChampionCount": len(owned_champs),
    }
    _safe_progress(progress, "数据读取完成")
    return {"summary": summary, "rows": rows}
