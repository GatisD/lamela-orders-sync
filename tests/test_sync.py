"""Lamela sync testi bez tīkla: python3 -m unittest discover -s tests -v"""
import io
import json
import os
import sys
import unittest
import urllib.error
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import sync  # noqa: E402

TOKEN = "tok-SECRET-123"
URL = "https://example.invalid/api/orders"


def order(oid, status="settled", deleted=False, nr=None, updated="2026-12-18T10:00:00+02:00",
          source=None, coupon=None, company=False, name="Anna", email="a@example.com"):
    return {
        "id": oid, "order_nr": nr or f"A-{oid:06d}", "created_at": "2026-12-18T09:30:00+02:00",
        "paid_at": None, "updated_at": updated, "status": status, "deleted": deleted, "lang": "lv",
        "shipping": {"country": "LV", "country_name": "Latvija", "method": "Piegāde", "method_id": 2073,
                     "parcel_machine": None, "box_storage": None, "price": 20.0},
        "payment": {"method": "Karte", "method_id": 1}, "coupon": coupon,
        "customer": {"name": name, "surname": "Ozola", "email": email, "is_company": company,
                     "company_name": "SIA Koks" if company else None,
                     "reg_no": "40003000000" if company else None},
        "items": [{"name": "Ozola plātne", "sku": "X", "horizon_id": 1, "product_id": 2, "quantity": 2,
                   "price_with_vat": 57.0, "total_with_vat": 114.0}],
        "totals": {"with_vat": 134.0, "without_vat": 110.74, "vat": 23.26, "vat_rate": 21.0,
                   "shipping": 20.0, "discount": 0.0, "currency": "EUR"},
        "source": source or {"first": None, "last": None, "referrer": None, "user_agent": None},
    }


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    """Atgriež iepriekš sagatavotas atbildes; int = HTTP kļūda ar šo kodu."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.urls = []
        self.auth = []

    def __call__(self, req, timeout=None):
        self.urls.append(req.full_url)
        self.auth.append(req.get_header("Authorization"))
        a = self.answers.pop(0)
        if isinstance(a, int):
            body = io.BytesIO(json.dumps({"error": f"kļūda {a}"}).encode())
            raise urllib.error.HTTPError(req.full_url, a, "err", {}, body)
        if isinstance(a, Exception):
            raise a
        return FakeResp(json.dumps(a).encode())


class FakeSheet:
    """Ieraksta katru rakstīšanas mēģinājumu; lasīšana atdod tukšu tabulu."""

    def __init__(self):
        self.writes = []

    def worksheets(self):
        return []

    def batch_update(self, *a, **k):
        self.writes.append(("batch_update", a))

    def add_worksheet(self, *a, **k):
        self.writes.append(("add_worksheet", a))
        raise AssertionError("rakstīšana pirms API ielādes")

    def fetch_sheet_metadata(self):
        self.writes.append(("fetch_sheet_metadata", ()))
        raise AssertionError("ensure_tabs pirms API ielādes")


class ApiTests(unittest.TestCase):
    def test_401_fails_at_once_without_token_in_message(self):
        op = FakeOpener([401])
        api = sync.LamelaApi(TOKEN, url=URL, opener=op, sleep=lambda s: None)
        with self.assertRaises(sync.ApiError) as cm:
            api.since(0)
        self.assertIn("401", str(cm.exception))
        self.assertNotIn(TOKEN, str(cm.exception))
        self.assertEqual(api.requests, 1)
        self.assertEqual(op.auth, [f"Bearer {TOKEN}"])

    def test_500_retries_then_fails(self):
        sleeps = []
        op = FakeOpener([500, 500, 500, 500])
        api = sync.LamelaApi(TOKEN, url=URL, opener=op, sleep=sleeps.append)
        with self.assertRaises(sync.ApiError) as cm:
            api.since(0)
        self.assertEqual(api.requests, 4)
        self.assertEqual(sleeps, list(sync.RETRY_SLEEPS))
        self.assertNotIn(TOKEN, str(cm.exception))

    def test_500_then_ok(self):
        op = FakeOpener([503, {"orders": [order(1)], "has_more": False, "next": None}])
        api = sync.LamelaApi(TOKEN, url=URL, opener=op, sleep=lambda s: None)
        self.assertEqual([o["id"] for o in api.since(0)], [1])

    def test_network_error_retries(self):
        op = FakeOpener([urllib.error.URLError(TimeoutError("timed out")),
                         {"orders": [], "has_more": False, "next": None}])
        api = sync.LamelaApi(TOKEN, url=URL, opener=op, sleep=lambda s: None)
        self.assertEqual(api.since(0), [])
        self.assertEqual(api.requests, 2)

    def test_since_paging(self):
        op = FakeOpener([
            {"orders": [order(1), order(2)], "has_more": True, "next": {"since_id": 2}},
            {"orders": [order(3)], "has_more": False, "next": None},
        ])
        api = sync.LamelaApi(TOKEN, url=URL, opener=op, sleep=lambda s: None)
        self.assertEqual([o["id"] for o in api.since(0)], [1, 2, 3])
        self.assertIn("since_id=2", op.urls[1])
        self.assertIn("limit=500", op.urls[0])

    def test_since_paging_must_advance(self):
        op = FakeOpener([{"orders": [], "has_more": True, "next": {"since_id": 0}}])
        api = sync.LamelaApi(TOKEN, url=URL, opener=op, sleep=lambda s: None)
        with self.assertRaises(sync.ApiError):
            api.since(0)

    def test_updated_paging_and_plus_encoding(self):
        op = FakeOpener([
            {"orders": [order(5)], "has_more": True,
             "next": {"updated_since": "2026-12-18T10:00:00+02:00", "after_id": 5}},
            {"orders": [order(6)], "has_more": False, "next": None},
        ])
        api = sync.LamelaApi(TOKEN, url=URL, opener=op, sleep=lambda s: None)
        got = api.updated("2026-12-18T09:45:00+02:00")
        self.assertEqual([o["id"] for o in got], [5, 6])
        self.assertIn("updated_since=2026-12-18T09%3A45%3A00%2B02%3A00", op.urls[0])
        self.assertIn("after_id=5", op.urls[1])

    def test_not_json(self):
        class Bad:
            def __call__(self, req, timeout=None):
                return FakeResp(b"<html>")
        api = sync.LamelaApi(TOKEN, url=URL, opener=Bad(), sleep=lambda s: None)
        with self.assertRaises(sync.ApiError):
            api.since(0)


class RunTests(unittest.TestCase):
    def test_api_failure_writes_nothing(self):
        sh = FakeSheet()
        with self.assertRaises(sync.ApiError):
            sync.run(TOKEN, "x", url=URL, opener=FakeOpener([500, 500, 500, 500]),
                     sleep=lambda s: None, sheet=sh)
        self.assertEqual(sh.writes, [])

    def test_401_writes_nothing(self):
        sh = FakeSheet()
        with self.assertRaises(sync.ApiError):
            sync.run(TOKEN, "x", url=URL, opener=FakeOpener([401]), sleep=lambda s: None, sheet=sh)
        self.assertEqual(sh.writes, [])


class ClassifyTests(unittest.TestCase):
    def t(self, url, ref=""):
        return sync.classify({"url": url, "ref": ref, "ts": "2026-12-10T08:12:44Z"})

    def test_gclid(self):
        s, tips, *_ = self.t("https://www.lamela.lv/?gclid=abc", "https://www.google.com/")
        self.assertEqual((s, tips), ("google", "Reklāma"))

    def test_utm_cpc_campaign(self):
        s, tips, camp, ad, land = self.t(
            "https://www.lamela.lv/plates?utm_source=fb&utm_medium=paid_social&utm_campaign=Ziema&utm_content=v1&utm_id=123")
        self.assertEqual((s, tips, camp, ad, land),
                         ("facebook", "Reklāma", "Ziema | v1", "123", "https://www.lamela.lv/plates"))

    def test_fbclid_organic(self):
        self.assertEqual(self.t("https://www.lamela.lv/?fbclid=x")[:2], ("facebook", "Organiski"))

    def test_google_seo(self):
        s, tips, *_ = self.t("https://www.lamela.lv/", "https://www.google.lv/")
        self.assertEqual((s, tips), ("google", "Organiski"))
        self.assertEqual(sync.source_label(s, tips), "google (SEO)")

    def test_other_site(self):
        self.assertEqual(self.t("https://www.lamela.lv/", "https://www.ss.com/x")[:2], ("ss", "Cits"))

    def test_direct_and_internal_ref(self):
        self.assertEqual(self.t("https://www.lamela.lv/")[:2], ("tiešā", "Tiešā"))
        self.assertEqual(self.t("https://www.lamela.lv/", "https://www.lamela.lv/grozs")[:2],
                         ("tiešā", "Tiešā"))


class RowTests(unittest.TestCase):
    def test_no_source_is_no_data_not_direct(self):
        r = sync.order_row(order(1))
        c = sync.COL
        self.assertEqual(r[c["Source"]], "nav datu")
        self.assertEqual(r[c["Tips"]], "nav datu")
        self.assertEqual(r[c["Pirmais avots"]], "nav datu")
        self.assertEqual(r[c["Dienas no pirmās vizītes"]], "")
        self.assertEqual(r[c["ID"]], 1)
        self.assertEqual(len(r), len(sync.HEADERS))

    def test_values(self):
        r = sync.order_row(order(7, company=True, coupon="ATLAIDE5"))
        c = sync.COL
        self.assertEqual(r[c["Preces"]], "2× Ozola plātne")
        self.assertEqual(r[c["Daudzums"]], 2)
        self.assertEqual(r[c["Summa ar PVN"]], 134)
        self.assertEqual(r[c["Summa bez PVN"]], 110.74)
        self.assertEqual(r[c["Uzņēmums"]], "SIA Koks")
        self.assertEqual(r[c["Reģ. nr."]], "40003000000")
        self.assertEqual(r[c["Statuss"]], "Apmaksāts (karte/banka)")
        self.assertEqual(r[c["Piegādes veids"]], "Piegāde")
        # 2026-12-18 09:30 Rīgā = sērija 46374.3958333
        self.assertAlmostEqual(r[c["Datums"]], 46374 + 9.5 / 24, places=6)

    def test_private_buyer_has_no_reg_no(self):
        o = order(8)
        o["customer"]["reg_no"] = "010101-12345"
        r = sync.order_row(o)
        self.assertEqual(r[sync.COL["Reģ. nr."]], "")

    def test_deleted_suffix_and_tab(self):
        o = order(9, status="failed", deleted=True)
        self.assertEqual(sync.order_row(o)[sync.COL["Statuss"]], "Maksājums neizdevās, dzēsts")
        self.assertEqual(sync.tab_for(o), sync.TAB_OTHER)
        self.assertEqual(sync.tab_for(order(10, status="settled", deleted=True)), sync.TAB_OTHER)
        self.assertEqual(sync.tab_for(order(11, status="payment_by_invoice")), sync.TAB_DONE)

    def test_formula_guard(self):
        r = sync.order_row(order(12, name="=HYPERLINK(\"x\")", email="@evil"))
        self.assertTrue(r[sync.COL["Vārds, uzvārds"]].startswith("'="))
        self.assertTrue(r[sync.COL["E-pasts"]].startswith("'@"))

    def test_source_first_last_days_device(self):
        src = {"first": {"url": "https://www.lamela.lv/?utm_source=google&utm_medium=cpc&gclid=1",
                         "ref": "https://www.google.com/", "ts": "2026-12-10T08:12:44Z"},
               "last": {"url": "https://www.lamela.lv/?fbclid=2", "ref": "https://l.facebook.com/",
                        "ts": "2026-12-17T08:00:00Z"},
               "referrer": "https://www.lamela.lv/grozs",
               "user_agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Mobile"}
        r = sync.order_row(order(13, source=src))
        c = sync.COL
        self.assertEqual((r[c["Source"]], r[c["Tips"]]), ("facebook", "Organiski"))
        self.assertEqual(r[c["Pirmais avots"]], "google (reklāma)")
        self.assertEqual(r[c["Dienas no pirmās vizītes"]], 7)  # 7 d 23 h
        self.assertEqual(r[c["Ierīce"]], "Mobilais")

    def test_parcel_machine(self):
        o = order(14)
        o["shipping"]["parcel_machine"] = "Omniva Bauska"
        self.assertEqual(sync.order_row(o)[sync.COL["Piegādes veids"]], "Pakomāts: Omniva Bauska")


class PlanTests(unittest.TestCase):
    def test_empty_sheet_all_inserts(self):
        orders = {1: order(1), 2: order(2, status="initial", deleted=True), 3: order(3)}
        p = sync.plan({}, orders)
        self.assertEqual([o["id"] for o in p["insert"][sync.TAB_DONE]], [3, 1])
        self.assertEqual([o["id"] for o in p["insert"][sync.TAB_OTHER]], [2])
        self.assertEqual(p["delete"], {sync.TAB_DONE: [], sync.TAB_OTHER: []})

    def test_update_move_and_dedup(self):
        existing = {sync.TAB_DONE: [5, 4, None, 4], sync.TAB_OTHER: [3, 2]}
        orders = {4: order(4), 3: order(3, status="settled"), 6: order(6, status="initial")}
        p = sync.plan(existing, orders)
        self.assertEqual([(r, o["id"]) for r, o in p["update"][sync.TAB_DONE]], [(3, 4)])
        self.assertEqual(p["delete"][sync.TAB_DONE], [5])          # dublikāts ID 4
        self.assertEqual(p["delete"][sync.TAB_OTHER], [2])         # 3 pārvietots
        self.assertEqual([o["id"] for o in p["insert"][sync.TAB_DONE]], [3])
        self.assertEqual([o["id"] for o in p["insert"][sync.TAB_OTHER]], [6])

    def test_rerun_same_data_no_inserts(self):
        orders = {i: order(i) for i in (1, 2, 3)}
        existing = {sync.TAB_DONE: [3, 2, 1], sync.TAB_OTHER: []}
        p = sync.plan(existing, orders)
        self.assertEqual(sum(len(v) for v in p["insert"].values()), 0)
        self.assertEqual(sum(len(v) for v in p["delete"].values()), 0)

    def test_merge_latest_wins(self):
        a = order(1, status="initial", updated="2026-12-18T10:00:00+02:00")
        b = order(1, status="settled", updated="2026-12-18T11:00:00+02:00")
        self.assertEqual(sync.merge([b], [a])[1]["status"], "settled")
        self.assertEqual(sync.merge([a], [b])[1]["status"], "settled")

    def test_max_updated_mixed_offsets(self):
        o1 = order(1, updated="2026-10-05T14:09:18+03:00")
        o2 = order(2, updated="2026-12-01T10:00:00+02:00")
        self.assertEqual(sync.max_updated([o1, o2]), datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc))


class ColumnsTests(unittest.TestCase):
    def test_single_source(self):
        self.assertEqual(sync.LAST_COL, "Y")
        self.assertEqual(sync.ID_COL, "Y")
        self.assertEqual(len(set(sync.HEADERS)), len(sync.HEADERS))


class FakeWs:
    def __init__(self, sid):
        self.id = sid


class ApiUrlTests(unittest.TestCase):
    def test_missing_url_fails_before_request(self):
        op = FakeOpener([])
        with self.assertRaises(sync.ApiError) as cm:
            sync.LamelaApi(TOKEN, url="", opener=op)
        self.assertIn("LAMELA_API_URL", str(cm.exception))
        self.assertEqual(op.urls, [])


class PruneTests(unittest.TestCase):
    def test_prune_deletes_rows_without_order(self):
        existing = {sync.TAB_DONE: [9, 8, 7], sync.TAB_OTHER: [6]}
        orders = {9: order(9), 7: order(7)}
        p = sync.plan(existing, orders, prune=True)
        self.assertEqual(p["delete"][sync.TAB_DONE], [3])     # ID 8 (3. rinda)
        self.assertEqual(p["delete"][sync.TAB_OTHER], [2])    # ID 6
        self.assertEqual(sorted(r for r, _ in p["update"][sync.TAB_DONE]), [2, 4])

    def test_no_prune_keeps_rows_without_order(self):
        existing = {sync.TAB_DONE: [9, 8], sync.TAB_OTHER: []}
        p = sync.plan(existing, {9: order(9)})
        self.assertEqual(p["delete"][sync.TAB_DONE], [])


class GsRetryTests(unittest.TestCase):
    def setUp(self):
        self.sleeps = []
        self._orig = sync._gs_sleep
        sync._gs_sleep = self.sleeps.append

    def tearDown(self):
        sync._gs_sleep = self._orig

    def api_error(self, code):
        import gspread
        import requests
        r = requests.Response()
        r.status_code = code
        r._content = json.dumps({"error": {"code": code, "message": "x", "status": "UNAVAILABLE"}}).encode()
        return gspread.exceptions.APIError(r)

    def flaky(self, errors, result="ok"):
        errors = list(errors)

        def fn():
            if errors:
                raise errors.pop(0)
            return result
        return fn

    def test_retries_503_then_ok(self):
        self.assertEqual(sync.gs(self.flaky([self.api_error(503)])), "ok")
        self.assertEqual(self.sleeps, [sync.RETRY_SLEEPS[0]])

    def test_retries_requests_connection_error(self):
        import requests
        fn = self.flaky([requests.exceptions.ConnectionError("x"), requests.exceptions.ReadTimeout("y")])
        self.assertEqual(sync.gs(fn), "ok")
        self.assertEqual(len(self.sleeps), 2)

    def test_retries_urllib_errors(self):
        body = io.BytesIO(b"")
        fn = self.flaky([urllib.error.URLError("dns"),
                         urllib.error.HTTPError("u", 502, "bad", {}, body)])
        self.assertEqual(sync.gs(fn), "ok")

    def test_400_not_retried(self):
        with self.assertRaises(Exception):
            sync.gs(self.flaky([self.api_error(400)]))
        self.assertEqual(self.sleeps, [])

    def test_gives_up_after_all_retries(self):
        with self.assertRaises(Exception):
            sync.gs(self.flaky([self.api_error(503)] * 4))
        self.assertEqual(self.sleeps, list(sync.RETRY_SLEEPS))

    def test_verified_lost_response_not_repeated(self):
        calls = []

        def do():
            calls.append(1)
            raise self.api_error(503)
        self.assertIsNone(sync.verified(do, lambda: "after", "before", "after"))
        self.assertEqual(len(calls), 1)

    def test_verified_repeats_when_unchanged(self):
        do = self.flaky([self.api_error(503)], result="done")
        self.assertEqual(sync.verified(do, lambda: "before", "before", "after"), "done")

    def test_verified_stops_when_changed_otherwise(self):
        do = self.flaky([self.api_error(503)])
        with self.assertRaises(RuntimeError):
            sync.verified(do, lambda: "other", "before", "after")

    def test_verified_update_only_is_repeated(self):
        do = self.flaky([self.api_error(503)], result="done")
        self.assertEqual(sync.verified(do, lambda: "same", "same", "same"), "done")


class ApplyRequestTests(unittest.TestCase):
    def test_order_and_content(self):
        existing = {sync.TAB_DONE: [5, 4, 3], sync.TAB_OTHER: [2]}
        orders = {4: order(4), 2: order(2, status="settled"), 6: order(6)}
        p = sync.plan(existing, orders)
        wss = {sync.TAB_DONE: FakeWs(10), sync.TAB_OTHER: FakeWs(20)}
        reqs = sync.apply_requests(wss, p)
        kinds = [next(iter(r)) for r in reqs]
        # pārrakstīšana, dzēšana, ievietošana + vērtības, kārtošana (tikai mainītajās lapās)
        self.assertEqual(kinds, ["updateCells", "deleteDimension", "insertDimension",
                                 "updateCells", "sortRange", "sortRange"])
        self.assertEqual(reqs[0]["updateCells"]["start"]["rowIndex"], 2)   # ID 4 ir 3. rindā
        self.assertEqual(reqs[1]["deleteDimension"]["range"]["sheetId"], 20)
        ins = reqs[2]["insertDimension"]["range"]
        self.assertEqual((ins["sheetId"], ins["startIndex"], ins["endIndex"]), (10, 1, 3))
        ids = [r["values"][sync.ID_IDX]["userEnteredValue"]["numberValue"]
               for r in reqs[3]["updateCells"]["rows"]]
        self.assertEqual(ids, [6, 2])
        self.assertEqual(reqs[4]["sortRange"]["sortSpecs"][0]["dimensionIndex"], sync.ID_IDX)
        self.assertNotIn("endColumnIndex", reqs[4]["sortRange"]["range"])  # visa rinda

    def test_nothing_to_do(self):
        existing = {sync.TAB_DONE: [1], sync.TAB_OTHER: []}
        p = sync.plan(existing, {})
        wss = {sync.TAB_DONE: FakeWs(10), sync.TAB_OTHER: FakeWs(20)}
        self.assertEqual(sync.apply_requests(wss, p), [])

    def test_expected_ids(self):
        existing = {sync.TAB_DONE: [5, 4], sync.TAB_OTHER: [2]}
        p = sync.plan(existing, {2: order(2, status="settled")})
        exp = sync.expected_ids(existing, p)
        self.assertEqual(exp[sync.TAB_DONE], sync.Counter({5: 1, 4: 1, 2: 1}))
        self.assertEqual(exp[sync.TAB_OTHER], sync.Counter())


class CellTests(unittest.TestCase):
    def test_types(self):
        self.assertEqual(sync.cell(None), {})
        self.assertEqual(sync.cell(""), {})
        self.assertEqual(sync.cell(3), {"userEnteredValue": {"numberValue": 3}})
        self.assertEqual(sync.cell(1.5), {"userEnteredValue": {"numberValue": 1.5}})
        # teksts paliek teksts - arī tāds, kas izskatās pēc skaitļa vai formulas
        self.assertEqual(sync.cell("007"), {"userEnteredValue": {"stringValue": "007"}})
        self.assertEqual(sync.cell("'=1+1"), {"userEnteredValue": {"stringValue": "'=1+1"}})
        self.assertEqual(sync.cell(True), {"userEnteredValue": {"stringValue": "True"}})

    def test_row_has_all_columns(self):
        self.assertEqual(len(sync.row_data(order(1))["values"]), sync.NCOLS)


class LayoutTests(unittest.TestCase):
    def test_first_columns_in_agreed_order(self):
        self.assertEqual(sync.HEADERS[:12], [
            "Datums", "Vārds, uzvārds", "E-pasts", "Preces", "Daudzums", "Summa ar PVN",
            "Source", "Tips", "Pirmais avots", "Kampaņa", "Landing URL",
            "Dienas no pirmās vizītes"])
        self.assertEqual(sync.HEADERS[-1], "ID")

    def test_setup_filter_excludes_hidden_id(self):
        reqs = sync.setup_requests({"properties": {"sheetId": 7}, "bandedRanges": [{"bandedRangeId": 1}],
                                    "conditionalFormats": [{}, {}]}, 0)
        kinds = [next(iter(r)) for r in reqs]
        self.assertEqual(kinds[:3], ["deleteBanding", "deleteConditionalFormatRule",
                                     "deleteConditionalFormatRule"])
        flt = [r for r in reqs if "setBasicFilter" in r][0]["setBasicFilter"]["filter"]["range"]
        self.assertEqual(flt["endColumnIndex"], sync.ID_IDX)
        self.assertEqual(sum(1 for r in reqs if "addConditionalFormatRule" in r), 2)


class BriefErrorTests(unittest.TestCase):
    def test_unknown_exception_only_class_name(self):
        e = ValueError("Anna a@example.com A-000123")
        self.assertEqual(sync.brief_error(e), "ValueError")

    def test_api_error_text_kept(self):
        self.assertEqual(sync.brief_error(sync.ApiError("API 401: x")), "API 401: x")


class RelayoutTests(unittest.TestCase):
    """Galvene citā secībā -> pilna ielāde (since_id=0), lai pārrakstītu visas rindas."""

    def test_old_header_forces_full_fetch(self):
        class Ws:
            def __init__(self, title, header, ids):
                self.title, self.header, self.ids = title, header, ids

            def row_values(self, n):
                return self.header

            def get(self, rng, **k):
                return [["updated_since", "2026-12-18T10:00:00+02:00"], ["noformējums", "1"]]

        class Sh:
            def __init__(self):
                self.ws = [Ws(sync.TAB_DONE, ["Nr.", "Datums"], [1]), Ws(sync.TAB_OTHER, [], []),
                           Ws(sync.TAB_SYNC, [], [])]

            def worksheets(self):
                return self.ws

        orig = sync.read_ids
        sync.read_ids = lambda ws: ws.ids
        try:
            st = sync.read_state(Sh())
        finally:
            sync.read_ids = orig
        self.assertEqual(st["layout"], "1")
        self.assertIsNotNone(st["cursor"])
        relayout = any(h and h[:sync.NCOLS] != sync.HEADERS for h in st["headers"].values())
        self.assertTrue(relayout)
        # run(): API kļūda pirms jebkāda ieraksta; pirmais pieprasījums ir since_id=0
        op = FakeOpener([401])
        orig = sync.read_ids
        sync.read_ids = lambda ws: ws.ids
        try:
            with self.assertRaises(sync.ApiError):
                sync.run(TOKEN, "x", url=URL, opener=op, sleep=lambda s: None, sheet=Sh())
        finally:
            sync.read_ids = orig
        self.assertIn("since_id=0", op.urls[0])


class SargsTests(unittest.TestCase):
    def setUp(self):
        import sargs
        self.sargs = sargs
        self.t = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)

    def test_age(self):
        from zoneinfo import ZoneInfo
        now = datetime(2026, 12, 18, 14, 50, tzinfo=ZoneInfo("Europe/Riga"))
        self.assertEqual(self.sargs.vecums_min("18.12.2026 14:05 (Rīgas laiks)", now), 45)

    def test_alert_dedupe(self):
        from datetime import timedelta
        j, t = self.sargs.jazino, self.t
        self.assertFalse(j(False, None, None, t))
        self.assertTrue(j(True, None, t - timedelta(hours=1), t))
        self.assertFalse(j(True, t - timedelta(hours=1), t - timedelta(hours=2), t))
        self.assertTrue(j(True, t - timedelta(hours=6), t - timedelta(hours=7), t))
        # jauns gadījums: pēc iepriekšējās ziņas Workeris bija atdzīvojies
        self.assertTrue(j(True, t - timedelta(hours=2), t - timedelta(hours=1), t))

    def test_dispatch_lookup(self):
        env = {"GITHUB_TOKEN": "gh", "GITHUB_REPOSITORY": "o/r",
               "GITHUB_WORKFLOW_REF": "o/r/.github/workflows/sync.yml@refs/heads/main"}
        seen = []

        def get(url, headers):
            seen.append(url)
            return {"workflow_runs": [{"created_at": "2026-12-18T11:30:00Z"}]}
        got = self.sargs.pedejais_dispatch(env, get)
        self.assertEqual(got, datetime(2026, 12, 18, 11, 30, tzinfo=timezone.utc))
        self.assertIn("/workflows/sync.yml/runs?event=workflow_dispatch", seen[0])
        self.assertIsNone(self.sargs.pedejais_dispatch({}, get))

    def test_telegram_chat_with_thread(self):
        sent = []
        env = {"TG_BOT_TOKEN": "t", "TG_CHAT_ID": "-100123:8"}
        self.assertTrue(self.sargs.telegram("x", env, lambda *a: sent.append(a)))
        body = json.loads(sent[0][2].decode("utf-8"))
        self.assertEqual(body["chat_id"], "-100123")
        self.assertEqual(body["message_thread_id"], 8)

    def test_telegram_chat_without_thread(self):
        sent = []
        env = {"TG_BOT_TOKEN": "t", "TG_CHAT_ID": "-100123"}
        self.assertTrue(self.sargs.telegram("x", env, lambda *a: sent.append(a)))
        body = json.loads(sent[0][2].decode("utf-8"))
        self.assertEqual(body["chat_id"], "-100123")
        self.assertNotIn("message_thread_id", body)

    def test_telegram_without_config_is_quiet(self):
        sent = []
        self.assertFalse(self.sargs.telegram("x", {}, lambda *a: sent.append(a)))
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
