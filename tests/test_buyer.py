# -*- coding: utf-8 -*-
"""离线测试：用本地 mock LCU HTTP 服务验证资格判定、预算与异常安全。不访问真实客户端。"""
import base64
import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
import buyer  # noqa: E402
import verify  # noqa: E402
from lcu_client import Lcu, LcuError, parse_lockfile, parse_process_args  # noqa: E402

PASSWORD = "unit-test-secret-token"
PUUID = "unit-test-puuid-do-not-log"


def make_item(iid, price=2000, **kwargs):
    row = {
        "itemId": iid,
        "name": f"测试炫彩{iid}",
        "price": price,
        "api_deps": [("CHAMPION", 1), ("CHAMPION_SKIN", 900)],
        "catalog_requirements": [{"inventoryType": "CHAMPION_SKIN", "itemId": 900}],
        "purchase_mode": "ok",
    }
    row.update(kwargs)
    return row


class MockState:
    def __init__(self, items, wallet=30000, owned_skins=None, owned_champs=None):
        self.items = {int(x["itemId"]): dict(x) for x in items}
        self.originally_owned = set(owned_skins or [])
        self.owned_skins = {900, *self.originally_owned}
        self.owned_champs = {1, *(owned_champs or [])}
        self.wallet = int(wallet)
        self.lock = threading.RLock()
        self.calls = {}
        self.posts = []
        self.purchase_headers = []
        self.heal_uncertain = False
        self.identity = "first"

    def owned_or(self, iid):
        return iid in self.owned_skins

    def catalog(self):
        rows = []
        for iid, it in self.items.items():
            rows.append({
                "inventoryType": "CHAMPION_SKIN", "subInventoryType": "RECOLOR",
                "itemId": iid, "name": it["name"], "ip": it["price"], "rp": 2000,
                "inactiveDate": it.get("inactiveDate", "2099-12-31T02:00:00.000+00:00"),
                "requirements": it.get("catalog_requirements") or [],
                "owned": False,
            })
        return rows

    def purchasable(self, iid):
        it = self.items[iid]
        n = self.calls.get(iid, 0)
        self.calls[iid] = n + 1
        prices = it.get("prices_by_call")
        price = prices[min(n, len(prices) - 1)] if prices else it["price"]
        inactive = it.get("inactiveDate", "2099-12-31T02:00:00.000+00:00")
        deps = []
        for kind, dep_id in it.get("api_deps", []):
            owned = dep_id in self.owned_skins if kind == "CHAMPION_SKIN" else dep_id in self.owned_champs
            deps.append({"inventoryType": kind, "itemId": dep_id, "owned": owned, "name": f"依赖{dep_id}"})
        options = []
        if it.get("combined_price"):
            options.append({"priceDetails": [
                {"itemKey": {"inventoryType": "CHAMPION_SKIN", "itemId": iid, "subInventoryType": "RECOLOR"}, "price": {"currencyType": "IP", "price": price, "purchasable": False}},
                {"itemKey": {"inventoryType": "CHAMPION_SKIN", "itemId": 900}, "price": {"currencyType": "IP", "price": 0, "purchasable": True}},
            ]})
        elif price is not None:
            options.append({"priceDetails": [
                {"itemKey": {"inventoryType": "CHAMPION_SKIN", "itemId": iid, "subInventoryType": "RECOLOR"}, "price": {"currencyType": "IP", "price": price, "purchasable": False}},
            ]})
        if it.get("also_rp") or price is None:
            options.append({"priceDetails": [
                {"itemKey": {"inventoryType": "CHAMPION_SKIN", "itemId": iid, "subInventoryType": "RECOLOR"}, "price": {"currencyType": "RP", "price": 2000, "purchasable": True}},
            ]})
        if it.get("ambiguous_ip"):
            options.append({"priceDetails": [
                {"itemKey": {"inventoryType": "CHAMPION_SKIN", "itemId": iid, "subInventoryType": "RECOLOR"}, "price": {"currencyType": "IP", "price": price, "purchasable": False}},
            ]})
        return {
            "item": {"inventoryType": "CHAMPION_SKIN", "subInventoryType": "RECOLOR", "itemId": iid, "name": it["name"], "owned": iid in self.owned_skins, "inactiveDate": inactive},
            "dependencies": deps,
            "validationErrors": it.get("validation_errors", []),
            "purchaseOptions": options,
        }

    def purchase(self, body, header):
        with self.lock:
            self.purchase_headers.append(header)
            self.posts.append(body)
            rows = (body or {}).get("items")
            if not isinstance(rows, list) or len(rows) != 1:
                return 400, {"errorCode": "BAD_BODY", "message": "exactly one item per order"}
            row = rows[0]
            key = row.get("itemKey") or {}
            iid = int(key.get("itemId"))
            it = self.items.get(iid)
            if key.get("inventoryType") != "CHAMPION_SKIN" or it is None:
                return 400, {"errorCode": "BAD_ITEM", "message": "unknown item"}
            currency = row.get("purchaseCurrencyInfo") or {}
            price = it["price"] if it.get("prices_by_call") is None else it["prices_by_call"][-1]
            if currency.get("currencyType") != "IP" or currency.get("price") != price or row.get("quantity") != 1:
                return 400, {"errorCode": "BAD_OFFER", "message": "offer mismatch"}
            mode = it.get("purchase_mode", "ok")
            if mode == "rpc":
                return 500, {"errorCode": "RPC_ERROR", "message": "store.storefrontserver failed"}
            if mode == "tx_only" and not self.heal_uncertain:
                return 200, {"items": [], "transactions": [{"id": "tx-unconfirmed"}], "useRMSConfirmation": False}
            if mode == "http500_no_tx" and not self.heal_uncertain:
                return 500, {"errorCode": "INTERNAL", "message": "temporary"}
            if iid in self.owned_skins:
                return 400, {"errorCode": "ALREADY_OWNED", "message": "already owned"}
            if self.wallet < price:
                return 400, {"errorCode": "NOT_ENOUGH_CURRENCY", "message": "not enough"}
            self.owned_skins.add(iid)
            if mode != "owned_no_charge":
                self.wallet -= price + int(it.get("extra_debit", 0))
            return 200, {"items": [{"itemId": iid}], "transactions": [{"id": f"tx-{iid}"}], "useRMSConfirmation": price >= 10000}


class Handler(BaseHTTPRequestHandler):
    server_version = "MockLCU/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self):
        want = "Basic " + base64.b64encode(("riot:" + PASSWORD).encode()).decode()
        return self.headers.get("Authorization") == want

    def do_GET(self):
        if not self._authorized():
            self._send(401, {"errorCode": "AUTH", "message": "unauthorized"}); return
        state = self.server.state
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        with state.lock:
            if path == "/lol-gameflow/v1/gameflow-phase":
                self._send(200, "Lobby")
            elif path == "/lol-store/v1/store-ready":
                self._send(200, True)
            elif path == "/lol-inventory/v1/wallet":
                q = urllib.parse.parse_qs(parsed.query)
                if q.get("currencyTypes") != [json.dumps(["IP"])]:
                    self._send(400, {"errorCode": "BAD_WALLET_QUERY", "message": "expected currencyTypes IP vector"})
                else:
                    self._send(200, {"lol_blue_essence": state.wallet, "RP": 0})
            elif path == "/lol-summoner/v1/current-summoner":
                self._send(200, {"puuid": PUUID + state.identity, "summonerLevel": 30})
            elif path == "/lol-store/v1/skins":
                self._send(200, {"catalog": state.catalog()})
            elif path == "/lol-inventory/v2/inventory/CHAMPION_SKIN":
                self._send(200, [{"itemId": i, "owned": True} for i in sorted(state.owned_skins)])
            elif path == "/lol-inventory/v2/inventory/CHAMPION":
                self._send(200, [{"itemId": i, "owned": True} for i in sorted(state.owned_champs)])
            elif path == "/lol-purchase-widget/v1/purchasable-item":
                q = urllib.parse.parse_qs(parsed.query)
                try:
                    iid = int(q["itemId"][0])
                    if q.get("inventoryType") != ["CHAMPION_SKIN"] or iid not in state.items:
                        raise KeyError(iid)
                except (KeyError, ValueError, IndexError):
                    self._send(404, {"errorCode": "NOT_FOUND", "message": "unknown item"}); return
                self._send(200, state.purchasable(iid))
            else:
                self._send(404, {"errorCode": "NOT_FOUND", "message": path})

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        if not self._authorized():
            self._send(401, {"errorCode": "AUTH", "message": "unauthorized"}); return
        if parsed.path != "/lol-purchase-widget/v2/purchaseItems":
            self._send(404, {"errorCode": "NOT_FOUND", "message": parsed.path}); return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else None
        except ValueError:
            self._send(400, {"errorCode": "BAD_JSON", "message": "invalid json"}); return
        status, payload = self.server.state.purchase(body, self.headers.get("Authorization"))
        self._send(status, payload)


class MockServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class BuyerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        p = patch.object(buyer, "LOCK_FILE", self.root / ".buyer.lock")
        p.start()
        self.addCleanup(p.stop)

    def start(self, items, wallet=30000, **kwargs):
        state = MockState(items, wallet=wallet, **kwargs)
        server = MockServer(("127.0.0.1", 0), Handler)
        server.state = state
        t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        t.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        lockfile = self.root / "lockfile"
        lockfile.write_text(f"LeagueClient:4242:{server.server_port}:{PASSWORD}:http\n", encoding="utf-8")
        return state, server, lockfile

    def run_main(self, lockfile, runs, *extra, confirm="0.15"):
        argv = ["--lockfile", str(lockfile), "--runs-dir", str(runs), "--workers", "1",
                "--delay-min", "0", "--delay-max", "0", "--request-timeout", "1",
                "--confirm-timeout", confirm, *extra]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = buyer.main(argv)
        return code, out.getvalue()

    def reports(self, runs, prefix="buy-"):
        return sorted(Path(runs).glob(prefix + "*"))

    # ---------------- 连接层 / 纯函数 ----------------
    def test_lockfile_parse_and_lcu_discovers_with_masked_secret(self):
        state, server, lockfile = self.start([make_item(101)])
        self.assertEqual(parse_lockfile(lockfile), {"protocol": "http", "port": server.server_port, "password": PASSWORD})
        parsed = parse_process_args('LeagueClientUx.exe --app-port=12345 --remoting-auth-token=abc-DEF_1 --foo bar')
        self.assertEqual(parsed, {"protocol": "https", "port": 12345, "password": "abc-DEF_1"})
        lcu = Lcu(lockfile=lockfile, timeout=1)
        self.assertIn("lockfile", lcu.source)
        self.assertNotIn(PASSWORD, lcu.source)
        self.assertNotIn(PASSWORD, repr(lcu))
        status, phase = lcu.call("/lol-gameflow/v1/gameflow-phase")
        self.assertEqual((status, phase), (200, "Lobby"))
        status, phase2 = lcu.clone().call("/lol-gameflow/v1/gameflow-phase")
        self.assertEqual((status, phase2), (200, "Lobby"))
        with self.assertRaises(LcuError) as ctx:
            Lcu(lockfile=self.root / "missing.lockfile", timeout=1)
        self.assertNotIn(PASSWORD, str(ctx.exception))

    def test_is_expired_formats(self):
        now = 2_000_000_000
        self.assertFalse(buyer.is_expired(None, now))
        self.assertFalse(buyer.is_expired("", now))
        self.assertFalse(buyer.is_expired("2038-01-01T00:00:00Z", now))
        self.assertTrue(buyer.is_expired("2000-01-01T00:00:00Z", now))
        self.assertTrue(buyer.is_expired((now - 1) * 1000, now))
        self.assertFalse(buyer.is_expired((now + 60) * 1000, now))
        self.assertTrue(buyer.is_expired(str((now - 1) * 1000), now))
        self.assertTrue(buyer.is_expired("2000-01-01T00:00:00", now))
        self.assertFalse(buyer.is_expired("not-a-date", now))

    def test_evaluate_item_rules(self):
        base = {"inventoryType": "CHAMPION_SKIN", "subInventoryType": "RECOLOR", "itemId": 101, "name": "A", "owned": False, "inactiveDate": "2099-01-01T00:00:00Z"}
        key = {"inventoryType": "CHAMPION_SKIN", "itemId": 101, "subInventoryType": "RECOLOR"}
        def offer(currency="IP", price=2000, extra=None):
            pds = [{"itemKey": key, "price": {"currencyType": currency, "price": price, "purchasable": False}}]
            if extra:
                pds += extra
            return {"purchaseOptions": [{"priceDetails": pds}]}
        deps = [{"inventoryType": "CHAMPION_SKIN", "itemId": 900, "owned": True, "name": "base"}]
        ok = {"item": dict(base), "dependencies": deps, "validationErrors": [], **offer()}
        ev = buyer.evaluate_item(ok, 101)
        self.assertTrue(ev["eligible"], ev)
        self.assertEqual(ev["price"], 2000)
        self.assertEqual(ev["itemKey"], key)
        self.assertEqual(buyer.evaluate_item(ok, 101, now=5_000_000_000)["decision"], "expired")
        self.assertEqual(buyer.evaluate_item({"item": dict(base, inactiveDate=4102444800000), "dependencies": deps, **offer()}, 101)["eligible"], True)
        self.assertEqual(buyer.evaluate_item({**ok, **offer(currency="RP")}, 101)["decision"], "no_single_ip_price")
        other = {"itemKey": {"inventoryType": "CHAMPION_SKIN", "itemId": 900}, "price": {"currencyType": "IP", "price": 0, "purchasable": True}}
        self.assertEqual(buyer.evaluate_item({**ok, **offer(extra=[other])}, 101)["decision"], "no_single_ip_price")
        self.assertEqual(buyer.evaluate_item({**ok, "dependencies": [dict(deps[0], owned=False)]}, 101)["decision"], "prerequisite_missing")
        self.assertEqual(buyer.evaluate_item({**ok, "validationErrors": [{"id": "validation.item.not.enough.currency"}]}, 101)["decision"], "validation_error")
        self.assertEqual(buyer.evaluate_item({"item": dict(base, owned=True), "dependencies": deps, **offer()}, 101)["decision"], "already_owned")
        wrong = {**ok, **offer(price=2000)}
        self.assertEqual(buyer.evaluate_item(wrong, 102)["decision"], "no_single_ip_price")
        self.assertEqual(buyer.evaluate_item({**ok, "purchaseOptions": [{"priceDetails": [{"itemKey": key, "price": {"currencyType": "IP", "price": "2000"}}]}]}, 101)["decision"], "invalid_price")
        self.assertEqual(buyer.evaluate_item({**ok, "purchaseOptions": ok["purchaseOptions"] + ok["purchaseOptions"]}, 101)["decision"], "ambiguous_ip_price")
        self.assertEqual(buyer.evaluate_item({"item": dict(base, subInventoryType="DEFAULT"), "dependencies": deps, **offer()}, 101)["decision"], "unexpected_subtype")
        self.assertEqual(buyer.evaluate_item(None, 101)["decision"], "api_failed")

    def test_build_plan_reserve_budget_order_and_limits(self):
        eligible = [
            {"itemId": 3, "price": 10000, "name": "C"},
            {"itemId": 1, "price": 500, "name": "A"},
            {"itemId": 2, "price": 2000, "name": "B"},
        ]
        plan = buyer.build_plan(eligible, wallet=30000, reserve=27000)
        self.assertEqual([(x["itemId"], x["price"]) for x in plan], [(1, 500), (2, 2000)])
        self.assertEqual(buyer.build_plan(eligible, wallet=30000, max_total=7000, reserve=5000), [x for x in sorted(eligible, key=lambda r: r["price"]) if x["price"] < 10000])
        self.assertEqual([x["itemId"] for x in buyer.build_plan(eligible, only_ids=[2, 3], limit=1, wallet=30000)], [2])
        self.assertEqual(buyer.build_plan(eligible, max_price=1000, wallet=30000), [eligible[1]])
        self.assertEqual(buyer.build_plan(eligible, wallet=100, reserve=0), [])
        self.assertEqual(buyer.build_plan(eligible, wallet=0, limit=0), [])

    # ---------------- 预览 / 购买 / 幂等 ----------------
    def preview_state(self):
        return [
            make_item(101, 2000, name="可买A"),
            make_item(102, 10000, name="可买B"),
            make_item(103, None, also_rp=True),
            make_item(104, 2000, combined_price=True),
            make_item(105, None),
            make_item(106, 2000, catalog_requirements=[{"inventoryType": "CHAMPION_SKIN", "itemId": 998}], api_deps=[("CHAMPION", 1)]),
            make_item(107, 2000, purchase_mode="ok"),
            make_item(108, 2000, purchase_mode="rpc"),
        ]

    def test_preview_is_read_only_and_screen_filters(self):
        state, server, lockfile = self.start(self.preview_state(), wallet=30000, owned_skins=[900, 107])
        runs = self.root / "runs"
        code, out = self.run_main(lockfile, runs)
        self.assertEqual(code, 0, out)
        self.assertEqual(state.posts, [])
        dirs = self.reports(runs, "preview-")
        self.assertEqual(len(dirs), 1)
        plan = json.loads((dirs[0] / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual([p["itemId"] for p in plan], [101, 108, 102])
        scan = json.loads((dirs[0] / "scan_start.json").read_text(encoding="utf-8"))
        decisions = scan["summary"]["decisions"]
        self.assertEqual(decisions.get("no_single_ip_price"), 3)
        self.assertEqual(decisions.get("catalog_requirement_missing"), 1)
        self.assertNotIn(107, [r["itemId"] for r in scan["rows"]])
        self.assertTrue((dirs[0] / "report.md").is_file())
        self.assertIn("预览模式：未下单", out)
        self.assertNotIn(PASSWORD, out)
        self.assertNotIn(PUUID, out)

    def test_apply_buys_all_then_second_run_is_idempotent(self):
        state, server, lockfile = self.start([make_item(202, 2000), make_item(201, 10000), make_item(203, 2000)], wallet=30000)
        runs = self.root / "runs"
        code, out = self.run_main(lockfile, runs, "--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual([p["items"][0]["itemKey"]["itemId"] for p in state.posts], [202, 203, 201])
        self.assertEqual(state.wallet, 16000)
        self.assertEqual(state.owned_skins, {900, 201, 202, 203})
        for i, body in enumerate(state.posts):
            row = body["items"][0]
            self.assertEqual(len(body["items"]), 1)
            self.assertEqual(row["quantity"], 1)
            self.assertEqual(row["source"], "cdp")
            self.assertEqual(row["itemKey"]["inventoryType"], "CHAMPION_SKIN")
            self.assertEqual(row["purchaseCurrencyInfo"]["currencyType"], "IP")
            self.assertTrue(row["purchaseCurrencyInfo"]["purchasable"])
        self.assertEqual(len(state.posts), 3)
        first = self.reports(runs)[0]
        report = json.loads((first / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["successCount"], 3)
        self.assertEqual(report["successTotalPrice"], 14000)
        self.assertEqual(report["finalWallet"], 16000)
        self.assertEqual(report["finalEligibleRemainingCount"], 0)
        self.assertEqual(report["pendingUncertain"], [])
        self.assertFalse((first / "pending.json").exists())
        code2, out2 = self.run_main(lockfile, runs, "--apply")
        self.assertEqual(code2, 0, out2)
        self.assertEqual(len(state.posts), 3)
        second = self.reports(runs)[-1]
        self.assertNotEqual(first, second)
        report2 = json.loads((second / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report2["successCount"], 0)
        self.assertEqual(report2["finalWallet"], 16000)
        self.assertEqual(report2["plannedCount"], 0)

    def test_apply_respects_max_total_limit_and_reserve(self):
        state, server, lockfile = self.start([make_item(201, 2000), make_item(202, 3000), make_item(203, 1000)], wallet=10000)
        runs = self.root / "runs"
        code, out = self.run_main(lockfile, runs, "--apply", "--max-total", "2500", "--reserve", "6000")
        self.assertEqual(code, 0, out)
        self.assertEqual([p["items"][0]["itemKey"]["itemId"] for p in state.posts], [203])
        self.assertEqual(state.wallet, 9000)
        code, out = self.run_main(lockfile, runs, "--apply", "--limit", "1")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(state.posts), 2)
        self.assertEqual(state.posts[-1]["items"][0]["itemKey"]["itemId"], 201)
        self.assertEqual(state.wallet, 7000)
        code, out = self.run_main(lockfile, runs, "--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual(state.posts[-1]["items"][0]["itemKey"]["itemId"], 202)
        self.assertEqual(state.wallet, 4000)
        self.assertEqual(len(state.posts), 3)

    def test_full_run_insufficient_wallet_stops_without_negative_balance(self):
        state, server, lockfile = self.start([make_item(301, 2000, extra_debit=4000), make_item(302, 5000)], wallet=10000)
        runs = self.root / "runs"
        code, out = self.run_main(lockfile, runs, "--apply")
        self.assertEqual(code, 2, out)
        self.assertEqual(state.wallet, 4000)
        self.assertEqual(len(state.posts), 1)
        report = json.loads((self.reports(runs)[0] / "report.json").read_text(encoding="utf-8"))
        self.assertIn("蓝色精粹不足", report["stopReason"])
        self.assertEqual(report["successCount"], 1)

    def test_store_rpc_reject_is_not_retried_and_other_items_continue(self):
        state, server, lockfile = self.start([make_item(401, 2000, purchase_mode="rpc"), make_item(402, 2000)], wallet=10000)
        runs = self.root / "runs"
        code, out = self.run_main(lockfile, runs, "--apply")
        self.assertEqual(code, 1, out)
        self.assertEqual([p["items"][0]["itemKey"]["itemId"] for p in state.posts], [401, 402])
        self.assertEqual(state.wallet, 8000)
        report = json.loads((self.reports(runs)[0] / "report.json").read_text(encoding="utf-8"))
        outcomes = {o["itemId"]: o["outcome"] for o in report["outcomes"]}
        self.assertEqual(outcomes, {401: "rejected_by_store_rpc", 402: "success"})
        self.assertFalse((self.reports(runs)[0] / "pending.json").exists())

    def test_uncertain_order_writes_pending_blocks_retry_until_resolved(self):
        state, server, lockfile = self.start([make_item(301, 2000, purchase_mode="tx_only")], wallet=10000)
        runs = self.root / "runs"
        code, out = self.run_main(lockfile, runs, "--apply")
        self.assertEqual(code, 2, out)
        self.assertEqual(len(state.posts), 1)
        self.assertEqual(state.wallet, 10000)
        first = self.reports(runs)[0]
        self.assertTrue((first / "pending.json").is_file())
        report = json.loads((first / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["outcomes"][0]["outcome"], "uncertain_stop")
        self.assertEqual([x["itemId"] for x in report["pendingUncertain"]], [301])
        code2, out2 = self.run_main(lockfile, runs, "--apply")
        self.assertEqual(code2, 2, out2)
        self.assertEqual(len(state.posts), 1, "未确认订单在下一轮不得自动重试")
        report2 = json.loads((self.reports(runs)[-1] / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report2["outcomes"][0]["outcome"], "blocked_by_previous_uncertain")
        self.assertEqual(report2["successCount"], 0)
        self.assertEqual([x["itemId"] for x in report2["pendingUncertain"]], [301])
        code3, out3 = self.run_main(lockfile, runs)
        self.assertEqual(code3, 0, out3)
        self.assertEqual(len(state.posts), 1)
        report3 = json.loads((self.reports(runs, "preview-")[-1] / "report.json").read_text(encoding="utf-8"))
        self.assertEqual([x["itemId"] for x in report3["pendingUncertain"]], [301])
        # 人工核实后若库存已到账，下一轮应自动解除占用
        state.owned_skins.add(301)
        code4, out4 = self.run_main(lockfile, runs, "--apply")
        self.assertEqual(code4, 0, out4)
        self.assertEqual(len(state.posts), 1)
        report4 = json.loads((self.reports(runs)[-1] / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report4["plannedCount"], 0)
        self.assertEqual(report4["pendingUncertain"], [])

    def test_retry_uncertain_flag_resolves_after_server_recovers(self):
        state, server, lockfile = self.start([make_item(301, 2000, purchase_mode="http500_no_tx")], wallet=10000)
        runs = self.root / "runs"
        code, out = self.run_main(lockfile, runs, "--apply")
        self.assertEqual(code, 2, out)
        self.assertEqual(len(state.posts), 1)
        self.assertTrue((self.reports(runs)[0] / "pending.json").is_file())
        code2, out2 = self.run_main(lockfile, runs, "--apply")
        self.assertEqual(code2, 2, out2)
        self.assertEqual(len(state.posts), 1)
        state.heal_uncertain = True
        code3, out3 = self.run_main(lockfile, runs, "--apply", "--retry-uncertain")
        self.assertEqual(code3, 0, out3)
        self.assertEqual(len(state.posts), 2)
        self.assertEqual(state.wallet, 8000)
        self.assertIn(301, state.owned_skins)
        report = json.loads((self.reports(runs)[-1] / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["successCount"], 1)
        self.assertEqual(report["pendingUncertain"], [])

    def test_final_verification_fails_if_wallet_not_debited(self):
        state, server, lockfile = self.start([make_item(501, 2000, purchase_mode="owned_no_charge")], wallet=10000)
        runs = self.root / "runs"
        code, out = self.run_main(lockfile, runs, "--apply")
        self.assertEqual(code, 2, out)
        self.assertEqual(state.wallet, 10000)
        report = json.loads((self.reports(runs)[0] / "report.json").read_text(encoding="utf-8"))
        self.assertIn("余额对账不一致", report["finalError"] or "")
        self.assertIn(501, state.owned_skins)

    def test_price_change_before_attempt_stops_without_posting(self):
        state, server, lockfile = self.start([make_item(601, prices_by_call=[2000, 3000, 3000]), make_item(602, 2000)], wallet=10000)
        runs = self.root / "runs"
        code, out = self.run_main(lockfile, runs, "--apply")
        self.assertEqual(code, 2, out)
        self.assertEqual(state.posts, [])
        self.assertEqual(state.wallet, 10000)
        report = json.loads((self.reports(runs)[0] / "report.json").read_text(encoding="utf-8"))
        self.assertIn("价格变化", report["stopReason"])
        self.assertEqual(report["successCount"], 0)

    def test_account_change_stops_without_posting(self):
        state, server, lockfile = self.start([make_item(701, 2000)], wallet=10000)
        # 第一次扫描、precheck 前各返回同一身份；在 apply 首次 precheck 时切换身份。
        original = state.purchasable
        calls = {"n": 0}
        def switching(iid):
            calls["n"] += 1
            if calls["n"] == 1:
                state.identity = "second"
            return original(iid)
        state.purchasable = switching
        runs = self.root / "runs"
        code, out = self.run_main(lockfile, runs, "--apply")
        self.assertEqual(code, 2, out)
        self.assertEqual(state.posts, [])
        report = json.loads((self.reports(runs)[0] / "report.json").read_text(encoding="utf-8"))
        self.assertIn("账号发生变化", report["stopReason"])

    def test_single_instance_lock_blocks_second_and_recovers(self):
        path = self.root / ".lock"
        a = buyer.SingleInstanceLock(path)
        b = buyer.SingleInstanceLock(path)
        self.assertTrue(a.acquire())
        self.addCleanup(a.release)
        self.assertFalse(b.acquire())
        a.release()
        self.assertTrue(b.acquire())
        b.release()
        self.assertTrue(path.exists(), "释放后保留锁文件；是否占用由操作系统锁判断")
        self.assertTrue(b.acquire())
        b.release()

    def test_pending_loader_keeps_latest_per_item_and_ignores_bad_files(self):
        runs = self.root / "runs"
        a = runs / "buy-20260101-000001"; b = runs / "buy-20260102-000001"; bad = runs / "buy-20260103-000001"
        for d in (a, b, bad): d.mkdir(parents=True)
        (a / "pending.json").write_text(json.dumps({"items": [{"itemId": 1, "name": "old"}, {"itemId": 2, "name": "keep"}]}), encoding="utf-8")
        (b / "pending.json").write_text(json.dumps({"items": [{"itemId": 1, "name": "new"}]}), encoding="utf-8")
        (bad / "pending.json").write_text("{broken", encoding="utf-8")
        got = buyer.load_pending_uncertain(runs)
        self.assertEqual(set(got), {1, 2})
        self.assertEqual(got[1]["name"], "new")
        self.assertEqual(got[2]["name"], "keep")
        self.assertIn("buy-20260102-000001", got[1]["runDir"])

    def run_verify(self, lockfile, runs, out):
        argv = ["--lockfile", str(lockfile), "--runs-dir", str(runs), "--output-dir", str(out),
                "--workers", "1", "--request-timeout", "1"]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = verify.main(argv)
        return code, buf.getvalue()

    def test_standalone_verify_passes_after_mock_purchases_and_is_read_only(self):
        state, server, lockfile = self.start([make_item(801, 2000), make_item(802, 3000)], wallet=10000)
        runs = self.root / "runs"
        code, out = self.run_main(lockfile, runs, "--apply")
        self.assertEqual(code, 0, out)
        outdir = self.root / "audit"
        code, out = self.run_verify(lockfile, runs, outdir)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(state.posts), 2, "对账过程不得提交订单")
        rep = json.loads((outdir / "FINAL_REPORT.json").read_text(encoding="utf-8"))
        self.assertTrue(rep["allChecksPassed"])
        self.assertEqual(rep["successCount"], 2)
        self.assertEqual(rep["successTotalPrice"], 5000)
        self.assertEqual(rep["finalStrictEligibleCount"], 0)
        self.assertEqual((rep["initialWallet"], rep["finalWallet"]), (10000, 5000))
        self.assertTrue((outdir / "FINAL_REPORT.md").is_file())

    def test_standalone_verify_reports_unresolved_pending_and_fails(self):
        state, server, lockfile = self.start([make_item(811, 2000, purchase_mode="tx_only")], wallet=10000)
        runs = self.root / "runs"
        code, out = self.run_main(lockfile, runs, "--apply")
        self.assertEqual(code, 2, out)
        outdir = self.root / "audit"
        code, out = self.run_verify(lockfile, runs, outdir)
        self.assertEqual(code, 1, out)
        self.assertEqual(len(state.posts), 1)
        rep = json.loads((outdir / "FINAL_REPORT.json").read_text(encoding="utf-8"))
        self.assertFalse(rep["allChecksPassed"])
        self.assertFalse(rep["checks"]["no_unresolved_pending_orders"])
        self.assertFalse(rep["checks"]["no_strict_eligible_remaining"])
        self.assertEqual([x["itemId"] for x in rep["pendingUncertain"]], [811])


if __name__ == "__main__":
    unittest.main(verbosity=2)
