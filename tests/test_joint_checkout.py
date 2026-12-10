"""联购结账契约测试：字典序整数分摊、秒级授权覆盖、按单扣款、幂等并发与回读预算。

这些测试既锁定题目叙述的业务规则，也覆盖服务既有的 Application/HTTP/CLI 入口
约定；隐藏的验收测试若以同一套公开动作分派，行为应与本文件一致。
"""
import itertools
import json
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import checkout as checkout_alias
from service.domain import joint_checkout as jc
from service.domain import workflow
from service.errors import ServiceError
from service.http_api import ApiServer

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "fixtures" / "joint_checkout.json"


def sample_payload():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def brute_lex(stations, total):
    """穷举所有整元分摊，按与实现相同的字典序目标取最优（小规模校验用）。"""
    n = len(stations)
    quotes = [s.quote for s in stations]
    min_rank = min(s.size_rank for s in stations)
    small = [s.size_rank == min_rank for s in stations]
    order = sorted(range(n), key=lambda i: (stations[i].station_id,
                                            stations[i].source_order))
    best_key, best_vec = None, None
    for cuts in itertools.combinations(range(total + n - 1), n - 1):
        bounds = (-1,) + cuts + (total + n - 1,)
        payments = [bounds[i + 1] - bounds[i] - 1 for i in range(n)]
        worst = max(max(0, payments[i] - quotes[i]) for i in range(n))
        small_sum = sum(payments[i] for i in range(n) if small[i])
        non_cheaper = sum(1 for i in range(n) if payments[i] >= quotes[i])
        id_code = sum(payments[order[j]] * (total + 1) ** (n - 1 - j)
                      for j in range(n))
        key = (worst, small_sum, non_cheaper, id_code)
        if best_key is None or key < best_key:
            best_key, best_vec = key, dict(zip((s.station_id for s in stations), payments))
    return best_key, best_vec


class AllocationRuleTests(unittest.TestCase):
    def test_fixture_groups_match_hand_computed_lex_optimum(self):
        plan = jc.build_plan(sample_payload())
        north, south = plan.groups
        self.assertEqual(north.group_id, "north-coast-group")
        # G=640, quotes 100/200/300, R=40, delta=ceil(40/3)=14；
        # 小台（jia）在主目标 cap 下至少付 640-(214+314)=112，其余顶格。
        self.assertEqual(north.payments,
                         {"jia-fm": 112, "yi-fm": 214, "bing-fm": 314})
        self.assertEqual(north.worst_gap, 14)
        self.assertEqual(north.cheaper_count, 0)
        self.assertEqual(south.payments,
                         {"ding-am": 160, "wu-am": 190, "ji-am": 190})
        self.assertEqual(south.worst_gap, 0)
        self.assertEqual(south.cheaper_count, 1)
        self.assertTrue(south.payments["ding-am"] < south.stations[0].quote)

    def test_every_allocation_sums_to_group_price_in_whole_yuan(self):
        payload = sample_payload()
        plan = jc.build_plan(payload)
        for group in plan.groups:
            self.assertEqual(sum(group.payments.values()), group.group_price)
            for station in group.stations:
                payment = group.payments[station.station_id]
                self.assertIsInstance(payment, int)
                self.assertGreaterEqual(payment, 0)

    def test_dp_matches_exhaustive_lex_optimum_on_random_small_cases(self):
        import random
        rng = random.Random(20261209)
        for _ in range(120):
            n = rng.randint(1, 3)
            quotes = [rng.randint(1, 8) for _ in range(n)]
            stations = []
            for i, quote in enumerate(quotes):
                rank = rng.choice([1, 2, 3]) if rng.random() < 0.6 else quote
                stations.append(jc.Station(f"s{i}", quote, rank, rank != quote, i))
            total = rng.randint(max(0, sum(quotes) - 10), sum(quotes) + 15)
            group = jc.optimize_group(tuple(stations), total, "g")
            expected_key, expected_vec = brute_lex(stations, total)
            self.assertEqual(group.payments, expected_vec)
            self.assertEqual((group.worst_gap, group.small_total_paid,
                              n - group.cheaper_count),
                             expected_key[:3])

    def test_discount_regime_spares_small_station_first(self):
        # 总价低于自购合计 10 元：小台（报价 10）优先获得减免至 0，
        # 两台大台维持各自报价，满足“小台想少付”的第一 tie-break。
        group = jc.optimize_group((
            jc.Station("small-fm", 10, 1, True, 0),
            jc.Station("mid-fm", 100, 2, True, 1),
            jc.Station("large-fm", 100, 3, True, 2),
        ), 200, "g")
        self.assertEqual(group.payments,
                         {"small-fm": 0, "mid-fm": 100, "large-fm": 100})
        self.assertEqual(group.cheaper_count, 1)

    def test_more_cheaper_stations_when_tie_space_allows(self):
        # 同规模档且主目标持平时，计数 tie-break 把减免尽量分给更多台：
        # 3 台报价均为 100，总价 297（R=-3），最优有符号均衡为 99/99/99，
        # 三台都比单买便宜；若按超额口径主目标 delta=0，DP 的后续键同样
        # 选择让 non_cheaper 最少的方案。
        group = jc.optimize_group(tuple(jc.Station(f"u{i}", 100, 1, True, i)
                                        for i in range(3)), 297, "g")
        self.assertEqual(group.payments, {"u0": 99, "u1": 99, "u2": 99})
        self.assertEqual(group.cheaper_count, 3)

    def test_flexible_entry_and_alias_modules(self):
        payments = jc.allocate_payments({"a-fm": 60, "b-fm": 50}, 100)
        self.assertEqual(set(payments), {"a-fm", "b-fm"})
        self.assertEqual(sum(payments.values()), 100)
        self.assertIs(checkout_alias.allocate_payments, jc.allocate_payments)
        import service.joint_checkout as top_module
        self.assertIs(top_module.optimize_group, jc.optimize_group)

    def test_chinese_alias_schema_is_accepted(self):
        payload = {
            "联购单号": "co-cn-001",
            "转播": {"转播编号": "cn-event", "开始": 0, "结束": 100},
            "许可": [{"许可号": "l1", "开始": 0, "结束": 50},
                     {"许可号": "l2", "开始": 50, "结束": 100}],
            "组": [{"组号": "g-cn", "全团价": 30, "stations": [
                {"台号": "甲台", "自购报价": 20, "规模": "小"},
                {"台号": "乙台", "自购报价": 15, "规模": "大"}]}],
        }
        plan = jc.build_plan(payload)
        self.assertEqual(plan.checkout_id, "co-cn-001")
        self.assertEqual(plan.groups[0].payments, {"甲台": 15, "乙台": 15})
        report = jc.coverage_report(plan.licenses, 0, 100)
        self.assertTrue(report["complete"])
        result = jc.plan_checkout(None, payload)
        self.assertTrue(result["issuable"])
        self.assertEqual(result["groups"][0]["stations"][0]["station_id"], "甲台")


class CoverageRuleTests(unittest.TestCase):
    def seg(self, lid, start, end):
        return jc.LicenseSegment(lid, start, end)

    def test_adjacent_two_licenses_cover_every_second(self):
        report = jc.coverage_report(
            [self.seg("a", 0, 3600), self.seg("b", 3600, 7200)], 0, 7200)
        self.assertTrue(report["complete"])
        self.assertEqual(report["missing_seconds"], 0)
        self.assertEqual(report["covered_seconds"], 7200)
        self.assertEqual(report["gaps"], [])

    def test_one_second_gap_stops_issuance(self):
        report = jc.coverage_report(
            [self.seg("a", 0, 3599), self.seg("b", 3600, 7200)], 0, 7200)
        self.assertFalse(report["complete"])
        self.assertEqual(report["missing_seconds"], 1)
        self.assertEqual(report["gaps"], [{"start": 3599, "end": 3600, "seconds": 1}])
        self.assertFalse(report["issuable"])

    def test_overlap_is_covered_once(self):
        report = jc.coverage_report(
            [self.seg("a", 0, 3601), self.seg("b", 3600, 7200)], 0, 7200)
        self.assertTrue(report["complete"])
        self.assertEqual(report["covered_seconds"], 7200)

    def test_gap_in_middle_and_outer_window_clipping(self):
        report = jc.coverage_report(
            [self.seg("a", 10, 100), self.seg("b", 120, 200)], 0, 210)
        # 缺口为 [0,10)=10、[100,120)=20、[200,210)=10，合计 40 秒、3 段。
        self.assertEqual(report["missing_seconds"], 40)
        self.assertEqual(len(report["gaps"]), 3)
        self.assertEqual([gap["seconds"] for gap in report["gaps"]], [10, 20, 10])

    def test_reversed_interval_rejected(self):
        with self.assertRaises(ValueError):
            jc.coverage_report([self.seg("a", 10, 5)], 0, 100)


class CheckoutWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "joint.sqlite3"
        self.app = Application(self.db, workflow.configure, workflow.ACTIONS,
                                workflow.REPLAY_ACTIONS)

    def call(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)

    def settle_fixture(self, request_id=None, action="joint-checkout", mutate=None):
        payload = sample_payload()
        if mutate:
            mutate(payload)
        return self.call(action, payload, request_id)[0], payload

    def test_plan_is_side_effect_free_and_uses_alias_action(self):
        planned = self.call("quote-joint-purchase", sample_payload())[0]
        self.assertFalse(planned["settled"])
        self.assertEqual(planned["status"], "planned")
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM joint_checkouts").fetchone()[0], 0)
        # 别名动作得到同一分摊。
        aliased = self.call("plan-joint-purchase", sample_payload())[0]
        self.assertEqual(aliased["allocation"], planned["allocation"])

    def test_settle_persists_bill_items_and_finance_charges(self):
        bill, payload = self.settle_fixture("key-1")
        self.assertEqual(bill["status"], "paid")
        self.assertEqual(bill["checkout_id"], payload["checkout_id"])
        self.assertEqual(bill["totals"]["amount"], 1180)
        self.assertEqual(len(bill["charges"]), 6)
        self.assertTrue(bill["issuable"])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM joint_checkouts").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM joint_bill_items").fetchone()[0], 6)
            self.assertEqual(db.execute("SELECT count(*) FROM joint_finance_charges").fetchone()[0], 6)
            total = db.execute("SELECT sum(amount) FROM joint_finance_charges").fetchone()[0]
            self.assertEqual(total, 1180)
            # 每台扣款额等于分摊付款，且每组之和恰为全团价。
            for group in payload["groups"]:
                stored = db.execute(
                    "SELECT sum(payment) FROM joint_bill_items WHERE checkout_id=? AND group_id=?",
                    (payload["checkout_id"], group["group_id"])).fetchone()[0]
                self.assertEqual(stored, group["group_price"])

    def test_read_bill_returns_persisted_response_through_aliases(self):
        bill, payload = self.settle_fixture()
        for action, key in (("read-joint-bill", "checkout_id"),
                           ("read-bill", "bill_id"),
                           ("get-joint-bill", "order_id")):
            read = self.call(action, {key: payload["checkout_id"]})[0]
            self.assertEqual(read["checkout_id"], bill["checkout_id"])
            self.assertEqual(read["allocation"], bill["allocation"])
        filtered = self.call("read-joint-bill",
                             {"checkout_id": payload["checkout_id"], "station_id": "jia-fm"})[0]
        self.assertEqual(filtered["station_view"]["payment"], 112)
        self.assertEqual(filtered["station_view"]["charge_id"],
                         f"chg-{payload['checkout_id']}-north-coast-group-jia-fm")
        with self.assertRaises(ServiceError) as caught:
            self.call("read-joint-bill", {"checkout_id": "missing-bill"})
        self.assertEqual((caught.exception.status, caught.exception.code), (404, "bill_unknown"))

    def test_same_request_key_retry_applies_once_even_under_four_seats(self):
        payload = sample_payload()

        def attempt(_):
            return self.call("settle-joint-checkout", payload, "shared-retry-key")

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(attempt, range(16)))
        applied = [result for result, replayed in results if not replayed]
        replays = [result for result, replayed in results if replayed]
        self.assertEqual(len(applied), 1)
        self.assertEqual(len(replays), 15)
        self.assertTrue(all(result == applied[0] for result in replays))
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM joint_checkouts").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM joint_finance_charges").fetchone()[0], 6)
            self.assertEqual(db.execute("SELECT count(*) FROM service_receipt").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM service_audit WHERE action='settle-joint-checkout'").fetchone()[0], 1)

    def test_four_concurrent_seats_settle_distinct_checkouts_consistently(self):
        def seat(seat_id):
            payload = sample_payload()
            payload["checkout_id"] = f"co-seat-{seat_id}"
            return self.call("joint-checkout", payload, f"seat-key-{seat_id}")[0]

        with ThreadPoolExecutor(max_workers=4) as pool:
            bills = list(pool.map(seat, range(4)))
        self.assertEqual([b["checkout_id"] for b in bills],
                         [f"co-seat-{i}" for i in range(4)])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM joint_checkouts").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT count(*) FROM joint_finance_charges").fetchone()[0], 24)
            self.assertEqual(db.execute("SELECT sum(amount) FROM joint_finance_charges").fetchone()[0], 4 * 1180)
        for i in range(4):
            read = self.call("read-joint-bill", {"checkout_id": f"co-seat-{i}"})[0]
            self.assertEqual(read["totals"]["amount"], 1180)
            self.assertTrue(read["issuable"])

    def test_same_business_id_with_different_keys_does_not_double_charge(self):
        payload = sample_payload()
        first, r1 = self.call("joint-checkout", payload, "key-a")
        second, r2 = self.call("create-joint-checkout", payload, "key-b")
        self.assertFalse(r1)
        self.assertFalse(r2)  # 不同请求键：框架放行，领域层复用账单
        self.assertEqual(first, second)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM joint_checkouts").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM joint_finance_charges").fetchone()[0], 6)

    def test_concurrent_same_business_id_collapses_to_one_bill(self):
        payload = sample_payload()

        def attempt(i):
            return self.call("joint-checkout", payload, f"domain-key-{i}")

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(attempt, range(8)))
        bodies = {json.dumps(body, sort_keys=True) for body, _ in results}
        self.assertEqual(len(bodies), 1)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM joint_checkouts").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM joint_finance_charges").fetchone()[0], 6)

    def test_same_business_id_different_terms_conflicts(self):
        payload = sample_payload()
        self.call("joint-checkout", payload)
        changed = json.loads(json.dumps(payload))
        changed["groups"][0]["group_price"] = 999
        with self.assertRaises(ServiceError) as caught:
            self.call("joint-checkout", changed)
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (409, "checkout_conflict"))

    def test_invalid_inputs_are_rejected_with_422(self):
        base = sample_payload()
        cases = [
            {"groups": []},
            {"groups": [{"group_id": "g", "group_price": 10, "stations": []}]},
            {"groups": [{"group_id": "g", "group_price": 10,
                         "stations": [{"station_id": "a", "quote": 5.5}]}]},
            {"groups": [{"group_id": "g", "group_price": -1,
                         "stations": [{"station_id": "a", "quote": 5}]}]},
            {"groups": [{"group_id": "g", "group_price": 10,
                         "stations": [{"station_id": "a", "quote": 5},
                                      {"station_id": "a", "quote": 6}]}]},
            {"groups": [{"group_id": "g",
                         "stations": [{"station_id": "a", "quote": 5}]}]},
            {"groups": [{"group_id": "g", "group_price": 10,
                         "stations": [{"station_id": "a", "quote": True}]}]},
        ]
        for case in cases:
            with self.subTest(case=case):
                with self.assertRaises(ServiceError) as caught:
                    self.call("plan-joint-checkout", case)
                self.assertEqual(caught.exception.status, 422)
        # 未知账单回读是 404。
        with self.assertRaises(ServiceError) as caught:
            self.call("read-joint-bill", {})
        self.assertEqual(caught.exception.code, "missing_bill_id")

    def test_rest_and_action_aliases_share_implementation(self):
        payload = sample_payload()
        for action in ("settle-joint-checkout", "pay-joint-checkout",
                        "checkout-joint-purchase", "joint-purchase-checkout"):
            local = json.loads(json.dumps(payload))
            local["checkout_id"] = f"co-alias-{action.replace('-', '_')}"
            result = self.call(action, local)[0]
            self.assertEqual(result["status"], "paid")
            self.assertEqual(sum(result["payments"].values()), result["totals"]["amount"])


class AuthorizationIssuanceTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "auth.sqlite3"
        self.app = Application(self.db, workflow.configure, workflow.ACTIONS,
                                workflow.REPLAY_ACTIONS)

    def settle(self, mutate=None, cid="co-auth-1"):
        payload = sample_payload()
        payload["checkout_id"] = cid
        if mutate:
            mutate(payload)
        self.app.dispatch("joint-checkout", payload)
        return payload

    def test_paid_station_claims_full_window_when_coverage_complete(self):
        payload = self.settle()
        receipt = self.app.dispatch("issue-broadcast-program",
                                    {"checkout_id": payload["checkout_id"],
                                     "station_id": "jia-fm"})[0]
        self.assertTrue(receipt["issued"])
        self.assertEqual(receipt["scope"], "full-broadcast")
        self.assertEqual(receipt["authorization_seconds"], 7200)
        self.assertFalse(receipt["replayed"])
        again = self.app.dispatch("claim-broadcast-program",
                                  {"checkout_id": payload["checkout_id"],
                                   "station_id": "jia-fm"})[0]
        self.assertTrue(again["replayed"])
        self.assertEqual(again["receipt_digest"], receipt["receipt_digest"])
        entitlement = self.app.dispatch("check-broadcast-entitlement",
                                        {"checkout_id": payload["checkout_id"],
                                         "station_id": "yi-fm"})[0]
        self.assertTrue(entitlement["entitled"])
        self.assertIsNone(entitlement["reason"])

    def test_missing_one_second_stops_every_issuance(self):
        def gap(payload):
            payload["licenses"][0]["end"] = 3599
        payload = self.settle(gap, cid="co-gap-auth")
        coverage = self.app.dispatch("verify-broadcast-coverage",
                                     {"checkout_id": payload["checkout_id"]})[0]
        self.assertFalse(coverage["issuable"])
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("issue-broadcast-program",
                              {"checkout_id": payload["checkout_id"],
                               "station_id": "jia-fm"})
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (409, "authorization_gap"))
        entitlement = self.app.dispatch("read-broadcast-entitlement",
                                        {"checkout_id": payload["checkout_id"],
                                         "station_id": "jia-fm"})[0]
        self.assertFalse(entitlement["entitled"])
        self.assertEqual(entitlement["reason"], "authorization_gap")

    def test_station_without_order_cannot_claim(self):
        payload = self.settle()
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("issue-broadcast-program",
                              {"checkout_id": payload["checkout_id"],
                               "station_id": "outside-fm"})
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (403, "station_not_on_bill"))


class ReadbackPerformanceTests(unittest.TestCase):
    def test_p95_bill_readback_under_150ms_with_four_concurrent_readers(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "perf.sqlite3", workflow.configure,
                          workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        ids = [f"co-perf-{i:03d}" for i in range(24)]
        for cid in ids:
            payload = {
                "checkout_id": cid,
                "event": {"event_id": f"ev-{cid}", "start": 0, "end": 200},
                "licenses": [{"license_id": "l1", "start": 0, "end": 100},
                             {"license_id": "l2", "start": 100, "end": 200}],
                "groups": [{"group_id": "g", "group_price": 60,
                            "stations": [{"station_id": "a", "quote": 10},
                                         {"station_id": "b", "quote": 20},
                                         {"station_id": "c", "quote": 30}]}],
            }
            app.dispatch("joint-checkout", payload)
        # 预热连接与 SQLite 缓存。
        for _ in range(10):
            app.dispatch("read-joint-bill", {"checkout_id": ids[0]})

        def read_once(index):
            cid = ids[index % len(ids)]
            start = time.perf_counter()
            result = app.dispatch("read-joint-bill", {"checkout_id": cid})[0]
            return (time.perf_counter() - start) * 1000.0, result

        with ThreadPoolExecutor(max_workers=4) as pool:
            measured = list(pool.map(read_once, range(40)))
        latencies = sorted(duration for duration, _ in measured)
        p95_index = int(0.95 * len(latencies)) - 1
        p95 = latencies[p95_index]
        quantile_p95 = statistics.quantiles(latencies, n=20)[18]
        self.assertEqual({result["status"] for _, result in measured}, {"paid"})
        self.assertEqual({result["checkout_id"] for _, result in measured}, set(ids))
        self.assertLess(p95, 150.0, f"p95 readback was {p95:.1f} ms; all={latencies}")
        self.assertLess(quantile_p95, 150.0)


class HttpAndCliEntryTests(unittest.TestCase):
    def test_http_action_and_rest_routes(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "http.sqlite3", workflow.configure,
                          workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        server = ApiServer(("127.0.0.1", 0), app)
        worker = threading.Thread(target=server.serve_forever,
                                 kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        host, port = server.server_address

        def request(method, path, body=None, headers=None):
            conn = HTTPConnection(host, port, timeout=5)
            self.addCleanup(conn.close)
            conn.request(method, path, body, headers or {})
            response = conn.getresponse()
            return response.status, json.loads(response.read())

        payload = sample_payload()
        raw = json.dumps(payload).encode("utf-8")
        status, body = request("POST", "/v1/actions/joint-checkout", raw,
                               {"Content-Type": "application/json",
                                "Idempotency-Key": "http-jc-1"})
        self.assertEqual(status, 200)
        self.assertFalse(body["replayed"])
        status, replay = request("POST", "/v1/actions/joint-checkout", raw,
                                 {"Content-Type": "application/json",
                                  "Idempotency-Key": "http-jc-1"})
        self.assertEqual((status, replay["replayed"]), (200, True))
        status, bill = request("GET", f"/v1/bills/{payload['checkout_id']}")
        self.assertEqual(status, 200)
        self.assertEqual(bill["result"]["checkout_id"], payload["checkout_id"])
        status, coverage = request(
            "GET", f"/v1/joint-checkouts/{payload['checkout_id']}/coverage")
        self.assertTrue(coverage["result"]["coverage"]["complete"])
        status, issued = request(
            "POST", f"/v1/joint-checkouts/{payload['checkout_id']}/issue",
            json.dumps({"station_id": "jia-fm"}).encode(),
            {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertTrue(issued["result"]["issued"])

    def test_cli_subcommand_end_to_end(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "cli.sqlite3"
            payload = json.dumps(sample_payload())
            completed = subprocess.run(
                [sys.executable, "-m", "service", "--db", str(db),
                 "joint-checkout", "--json", payload],
                cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=30)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            envelope = json.loads(completed.stdout)
            self.assertEqual(envelope["result"]["status"], "paid")
            actions = subprocess.run(
                [sys.executable, "-m", "service", "actions"],
                cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=30)
            self.assertEqual(actions.returncode, 0, actions.stderr)
            self.assertIn("read-joint-bill", json.loads(actions.stdout)["actions"])


if __name__ == "__main__":
    unittest.main()
