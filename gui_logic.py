# -*- coding: utf-8 -*-
"""界面无关的筛选与费用计算逻辑，便于离线单元测试。"""
from __future__ import annotations

SCOPE_ELIGIBLE = "可购买炫彩"
SCOPE_OWNED_SKIN = "已拥有皮肤的炫彩"
SCOPE_ALL = "全部炫彩"
SCOPE_OWNED = "已拥有的炫彩"
SCOPES = (SCOPE_ELIGIBLE, SCOPE_OWNED_SKIN, SCOPE_ALL, SCOPE_OWNED)

STATUS_OWNED = "已拥有"
STATUS_ELIGIBLE = "可购买"
STATUS_MISSING_REQ = "缺原皮肤/英雄"
STATUS_NO_IP = "无蓝色精粹报价"
STATUS_EXPIRED = "限时已过期"
STATUS_API_FAILED = "查询失败"
STATUS_BAD_QUOTE = "报价异常"
STATUS_OTHER = "当前不可购买"


def status_label(decision, parent_owned=True):
    """把底层判定结果转为界面中文标签（不改变可购买判定）。"""
    if decision == "eligible":
        return STATUS_ELIGIBLE
    if decision == "already_owned":
        return STATUS_OWNED
    if decision == "catalog_requirement_missing":
        return STATUS_MISSING_REQ
    if decision == "prerequisite_missing":
        return "缺原皮肤" if not parent_owned else "依赖条件未满足"
    if decision == "no_single_ip_price":
        return STATUS_NO_IP
    if decision == "expired":
        return STATUS_EXPIRED
    if decision == "api_failed":
        return STATUS_API_FAILED
    if decision in ("ambiguous_ip_price", "invalid_price", "unexpected_type", "unexpected_subtype"):
        return STATUS_BAD_QUOTE
    if decision == "validation_error":
        return "商店校验不通过"
    return STATUS_OTHER


def filter_rows(rows, scope, search="", price_filter="全部价格"):
    """按范围、搜索关键字、价格档位筛选。返回新列表，不修改输入。"""
    keyword = (search or "").strip().lower()
    terms = keyword.split() if keyword else []
    out = []
    for r in rows:
        if scope == SCOPE_ELIGIBLE:
            if not r.get("eligible"):
                continue
        elif scope == SCOPE_OWNED_SKIN:
            if not r.get("parentOwned"):
                continue
        elif scope == SCOPE_OWNED:
            if not r.get("owned"):
                continue
        elif scope != SCOPE_ALL:
            continue
        if terms:
            hay = " ".join(str(r.get(k, "")) for k in ("name", "parentSkin", "champion", "itemId", "status", "reason")).lower()
            if not all(t in hay for t in terms):
                continue
        price = r.get("price") if r.get("eligible") else None
        if price_filter == "2000 蓝色精粹" and price != 2000:
            continue
        if price_filter == "10000 蓝色精粹" and price != 10000:
            continue
        if price_filter == "其他价格" and price is not None and price in (2000, 10000):
            continue
        if price_filter == "其他价格" and price is None:
            continue
        out.append(r)
    return out


def sort_rows(rows):
    """可购买优先，其次已拥有，价格从低到高；返回新列表。"""
    def key(r):
        if r.get("eligible"):
            group = 0
        elif r.get("owned"):
            group = 1
        elif r.get("parentOwned"):
            group = 2
        else:
            group = 3
        price = r.get("price")
        return (group, price if isinstance(price, int) else 10**12, str(r.get("parentSkin") or ""), str(r.get("name") or ""), int(r.get("itemId") or 0))
    return sorted(rows, key=key)


def normalize_selection(selected_ids, rows):
    """刷新数据后只保留仍可购买的已选 id，防止对已拥有/下架商品下单。"""
    eligible_ids = {int(r["itemId"]) for r in rows if r.get("eligible")}
    return {int(i) for i in selected_ids if int(i) in eligible_ids}


def selection_summary(rows, selected_ids):
    """返回已选可购买数量和实时总价（价格取当前行，未知/非可购不计入）。"""
    wanted = {int(i) for i in selected_ids}
    selected = []
    for r in rows:
        if r.get("eligible") and int(r["itemId"]) in wanted:
            selected.append(r)
    by_price = {}
    total = 0
    for r in selected:
        price = int(r["price"])
        total += price
        by_price[price] = by_price.get(price, 0) + 1
    return {"count": len(selected), "total": total, "byPrice": by_price, "itemIds": [int(r["itemId"]) for r in selected]}


def toggle_selection(selected_ids, row):
    """勾选/取消一件；不可购买的行不会被选入。返回新的 set。"""
    out = {int(i) for i in selected_ids}
    iid = int(row["itemId"])
    if not row.get("eligible"):
        return out
    if iid in out:
        out.remove(iid)
    else:
        out.add(iid)
    return out


def select_visible(selected_ids, visible_rows):
    out = {int(i) for i in selected_ids}
    out.update(int(r["itemId"]) for r in visible_rows if r.get("eligible"))
    return out


def deselect_visible(selected_ids, visible_rows):
    out = {int(i) for i in selected_ids}
    out.difference_update(int(r["itemId"]) for r in visible_rows if r.get("eligible"))
    return out


def format_wallet(value):
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "—"
