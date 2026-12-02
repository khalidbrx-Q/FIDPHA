"""
tests-suite/unit/test_analytics.py
----------------------------------
Server-side tests for the /control/analytics/ Points dashboard: permission
gating, response shapes of each endpoint, filter plumbing, and the numeric
correctness of _compute_analytics (totals + awarded baseline).
"""

import csv
import io
import json
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.test import Client, TestCase
from django.utils import timezone

from fidpha.models import Account, Contract, Contract_Product, Product
from fidpha.services import STATUS_ACTIVE
from sales.models import Sale, SaleImport


def _mk_sale(cp, when, qty=2, ppv="10.00", status=Sale.STATUS_ACCEPTED):
    """Create a SaleImport + Sale pair at `when`; defaults to ACCEPTED."""
    si = SaleImport.objects.create(
        batch_id=f"B-{when.isoformat()}-{qty}",
        account_code=cp.contract.account.code,
        external_designation=cp.external_designation,
        sale_datetime=when,
        creation_datetime=when,
        quantity=qty,
        ppv=Decimal(ppv),
        status=SaleImport.STATUS_ACCEPTED,
        contract_product=cp,
    )
    return Sale.objects.create(
        sale_import=si,
        contract_product=cp,
        sale_datetime=when,
        creation_datetime=when,
        quantity=qty,
        ppv=si.ppv,
        product_ppv=cp.product.ppv,
        status=status,
    )


class AnalyticsBaseFixture(TestCase):
    """Shared setup for analytics tests: one account, one product, one
    active contract linking them, and three accepted Sales — two in the
    current month, one 90 days ago (for baseline tests)."""

    @classmethod
    def setUpTestData(cls):
        cls.account = Account.objects.create(
            code="PH-AN", name="Analytics Pharmacy", city="C", location="L",
            phone="0600000000", email="an@p.ma",
            pharmacy_portal=True, status=STATUS_ACTIVE,
        )
        cls.product = Product.objects.create(
            code="P-AN", designation="Analytics Product",
            status=STATUS_ACTIVE, ppv=Decimal("10.00"),
        )
        now = timezone.now()
        cls.contract = Contract.objects.create(
            title="Analytics Contract",
            designation="Analytics test contract.",
            start_date=now - timedelta(days=120),
            end_date=now + timedelta(days=30),
            account=cls.account,
            status=STATUS_ACTIVE,
        )
        cls.cp = Contract_Product.objects.create(
            contract=cls.contract, product=cls.product,
            external_designation="PANX", points_per_unit=Decimal("1.00"),
        )
        # Three accepted sales: two recent (within last 10 days),
        # one 90 days ago (baseline material).
        _mk_sale(cls.cp, now - timedelta(days=1), qty=2)   # 2*10*1 = 20
        _mk_sale(cls.cp, now - timedelta(days=3), qty=5)   # 5*10*1 = 50
        _mk_sale(cls.cp, now - timedelta(days=90), qty=4)  # 4*10*1 = 40 (baseline)

    def _mk_staff(self, with_analytics=True):
        user = User.objects.create_user(
            username=f"staff_{with_analytics}_{self.id()}",
            password="pw", is_staff=True,
        )
        if with_analytics:
            user.user_permissions.add(
                Permission.objects.get(codename="view_analytics")
            )
        return user


class AnalyticsPermissionTests(AnalyticsBaseFixture):
    """The dashboard + its sibling endpoints all require view_analytics."""

    def test_dashboard_denied_without_perm(self):
        user = self._mk_staff(with_analytics=False)
        c = Client()
        c.force_login(user)
        # @perm_required renders control/403.html with status 403.
        self.assertEqual(c.get("/control/analytics/").status_code, 403)

    def test_dashboard_allowed_with_perm(self):
        user = self._mk_staff(with_analytics=True)
        c = Client()
        c.force_login(user)
        self.assertEqual(c.get("/control/analytics/").status_code, 200)

    def test_data_endpoint_denied_without_perm(self):
        user = self._mk_staff(with_analytics=False)
        c = Client()
        c.force_login(user)
        self.assertEqual(c.get("/control/analytics/data/").status_code, 403)

    def test_csv_export_denied_without_perm(self):
        user = self._mk_staff(with_analytics=False)
        c = Client()
        c.force_login(user)
        self.assertEqual(c.get("/control/analytics/export/").status_code, 403)


class AnalyticsDataEndpointTests(AnalyticsBaseFixture):
    """JSON shape + filter plumbing for /control/analytics/data/."""

    def setUp(self):
        self.user = self._mk_staff(with_analytics=True)
        self.client = Client()
        self.client.force_login(self.user)

    def test_json_contains_required_keys(self):
        resp = self.client.get("/control/analytics/data/")
        self.assertEqual(resp.status_code, 200)
        payload = json.loads(resp.content)
        # Sample of mandatory keys consumed by the template.
        for key in ("kpi_total_points", "kpi_daily_avg", "kpi_total_products",
                    "kpi_total_accounts", "kpi_pending_points",
                    "chart_timeline_lbls", "chart_timeline_keys",
                    "chart_timeline_pts", "chart_submissions",
                    "awarded_lbls", "awarded_vals",
                    "heatmap_data", "heatmap_range",
                    "chart_top_products", "chart_acct_labels",
                    "chart_acct_data", "breakdown", "breakdown_total"):
            self.assertIn(key, payload, f"missing key: {key}")

    def test_total_points_matches_accepted_sum(self):
        resp = self.client.get("/control/analytics/data/")
        payload = json.loads(resp.content)
        # 20 + 50 + 40 = 110 across all three sales.
        self.assertEqual(payload["kpi_total_points"], 110)

    def test_account_filter_narrows_to_scope(self):
        # Second account + contract + sale that we expect to be filtered out.
        other = Account.objects.create(
            code="PH-OTHER", name="Other", city="C", location="L",
            phone="0611111111", email="o@p.ma",
            pharmacy_portal=True, status=STATUS_ACTIVE,
        )
        now = timezone.now()
        ocontract = Contract.objects.create(
            title="Other", designation="d",
            start_date=now - timedelta(days=5),
            end_date=now + timedelta(days=10),
            account=other, status=STATUS_ACTIVE,
        )
        ocp = Contract_Product.objects.create(
            contract=ocontract, product=self.product,
            external_designation="OTHX",
        )
        _mk_sale(ocp, now - timedelta(days=1), qty=10)  # 10*10*1 = 100

        # Unfiltered sees everything.
        unfiltered = json.loads(self.client.get("/control/analytics/data/").content)
        self.assertEqual(unfiltered["kpi_total_points"], 210)

        # Filtered by original account excludes the other row.
        scoped = json.loads(
            self.client.get(f"/control/analytics/data/?account={self.account.pk}").content
        )
        self.assertEqual(scoped["kpi_total_points"], 110)

    def test_awarded_baseline_seeds_cumulative_line(self):
        """Pre-filter cumulative baseline seeds the first value of
        awarded_vals when the filter window excludes earlier sales."""
        now = timezone.now()
        # Date range: last 10 days only — the 90-day-old sale (40 pts) is
        # outside the window and must become the awarded_baseline.
        date_from = (now - timedelta(days=10)).strftime("%Y-%m-%d")
        date_to   = now.strftime("%Y-%m-%d")
        resp = self.client.get(
            f"/control/analytics/data/?date_from={date_from}&date_to={date_to}"
        )
        payload = json.loads(resp.content)
        # The last value of awarded_vals = baseline (40) + in-scope points (70) = 110.
        self.assertEqual(payload["awarded_vals"][-1], 110)
        # And the first value must be at least the baseline (40) — i.e. the
        # cumulative does NOT restart from zero when a baseline exists.
        self.assertGreaterEqual(payload["awarded_vals"][0], 40)


class AnalyticsBreakdownEndpointTests(AnalyticsBaseFixture):
    """/control/analytics/breakdown/ — table-only page (DB-side pagination)."""

    def setUp(self):
        self.user = self._mk_staff(with_analytics=True)
        self.client = Client()
        self.client.force_login(self.user)

    def _get(self, qs=""):
        resp = self.client.get(f"/control/analytics/breakdown/{qs}")
        self.assertEqual(resp.status_code, 200)
        return json.loads(resp.content)

    def test_denied_without_perm(self):
        c = Client()
        c.force_login(self._mk_staff(with_analytics=False))
        self.assertEqual(c.get("/control/analytics/breakdown/").status_code, 403)

    def test_returns_only_table_keys(self):
        payload = self._get("?group=none")
        self.assertEqual(payload["breakdown_total"], 3)
        self.assertNotIn("kpi_total_points", payload)
        self.assertNotIn("chart_timeline_pts", payload)

    def test_default_mode_is_by_account(self):
        payload = self._get()
        self.assertEqual(payload["breakdown_group"], "account_product")
        self.assertEqual(payload["breakdown_total"], 1)

    def test_pagination_slices_newest_first(self):
        page1 = self._get("?group=none&page_size=10&page=1")
        self.assertEqual(page1["breakdown_pages"], 1)
        dates = [r["sale_datetime"] for r in page1["breakdown"]]
        self.assertEqual(dates, sorted(dates, reverse=True))

    def test_page_beyond_last_is_clamped(self):
        payload = self._get("?group=none&page=99")
        self.assertEqual(payload["breakdown_page"], 1)
        self.assertEqual(len(payload["breakdown"]), 3)

    def test_unknown_page_size_falls_back_to_default(self):
        self.assertEqual(self._get("?page_size=5000")["breakdown_page_size"], 25)

    def test_grouped_mode_sums_per_account_contract_product(self):
        payload = self._get("?group=account_product")
        self.assertEqual(payload["breakdown_total"], 1)
        row = payload["breakdown"][0]
        self.assertEqual(row["total_qty"], 11)    # 2 + 5 + 4
        self.assertEqual(row["total_pts"], 110)   # 20 + 50 + 40

    def test_grouped_pages_are_disjoint_when_points_tie(self):
        # 12 products with identical points: without a unique sort key the
        # LIMIT/OFFSET pages could repeat or skip rows.
        now = timezone.now()
        for i in range(12):
            p = Product.objects.create(code=f"TIE-{i:02d}", designation=f"Tie {i:02d}",
                                       status=STATUS_ACTIVE, ppv=Decimal("10.00"))
            cp = Contract_Product.objects.create(contract=self.contract, product=p,
                                                 external_designation=f"TIEX{i:02d}")
            _mk_sale(cp, now - timedelta(days=2, minutes=i), qty=1)
        p1 = self._get("?page_size=10&page=1")["breakdown"]
        p2 = self._get("?page_size=10&page=2")["breakdown"]
        codes = [r["product_code"] for r in p1 + p2]
        self.assertEqual(len(codes), 13)
        self.assertEqual(len(set(codes)), 13)

    def test_search_filters_in_database(self):
        self.assertEqual(self._get("?group=none&tbl_q=analytics")["breakdown_total"], 3)
        self.assertEqual(self._get("?group=none&tbl_q=no-such-thing")["breakdown_total"], 0)
        self.assertEqual(self._get("?tbl_q=analytics")["breakdown_total"], 1)
        self.assertEqual(self._get("?tbl_q=no-such-thing")["breakdown_total"], 0)


class AnalyticsCityFilterTests(AnalyticsBaseFixture):
    """?city= accepts several comma-separated cities, case-insensitively."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.account.city = "Casablanca"
        cls.account.save()
        now = timezone.now()
        other = Account.objects.create(
            code="PH-RBT", name="Rabat Pharmacy", city="Rabat", location="L",
            phone="0622222222", email="r@p.ma", pharmacy_portal=True, status=STATUS_ACTIVE,
        )
        ocontract = Contract.objects.create(
            title="Rabat Contract", designation="d", start_date=now - timedelta(days=30),
            end_date=now + timedelta(days=30), account=other, status=STATUS_ACTIVE,
        )
        ocp = Contract_Product.objects.create(contract=ocontract, product=cls.product,
                                              external_designation="RBTX")
        _mk_sale(ocp, now - timedelta(days=2), qty=10)   # 100 pts in Rabat

    def setUp(self):
        self.client = Client()
        self.client.force_login(self._mk_staff(with_analytics=True))

    def _points(self, qs):
        return json.loads(self.client.get(f"/control/analytics/data/{qs}").content)["kpi_total_points"]

    def test_single_city(self):
        self.assertEqual(self._points("?city=Casablanca"), 110)
        self.assertEqual(self._points("?city=rabat"), 100)

    def test_several_cities_are_combined(self):
        self.assertEqual(self._points("?city=casablanca&city=Rabat"), 210)
        self.assertEqual(self._points(""), 210)

    def test_city_name_with_comma_is_not_split(self):
        Account.objects.filter(pk=self.account.pk).update(city="Casablanca, Maarif")
        self.assertEqual(self._points("?city=Casablanca%2C%20Maarif"), 110)
        self.assertEqual(self._points("?city=Casablanca"), 0)

    def test_unknown_city_matches_nothing(self):
        self.assertEqual(self._points("?city=Nowhere"), 0)

    def test_city_narrows_points_per_account_chart(self):
        payload = json.loads(self.client.get("/control/analytics/data/?city=Rabat").content)
        self.assertEqual(payload["chart_acct_labels"], ["Rabat Pharmacy"])

    def test_dashboard_lists_distinct_cities(self):
        resp = self.client.get("/control/analytics/")
        self.assertEqual(resp.context["all_cities"], ["Casablanca", "Rabat"])


class AnalyticsDateBoundaryTests(AnalyticsBaseFixture):
    """Date filters are inclusive of the whole local day on both ends."""

    def setUp(self):
        self.user = self._mk_staff(with_analytics=True)
        self.client = Client()
        self.client.force_login(self.user)

    def test_last_day_included_next_midnight_excluded(self):
        day = (timezone.localtime() - timedelta(days=20)).date()
        late = timezone.make_aware(datetime.combine(day, time(23, 30)))
        _mk_sale(self.cp, late, qty=1)                         # 10 pts, inside
        _mk_sale(self.cp, late + timedelta(minutes=30), qty=3)  # 00:00 next day, outside
        qs = f"?date_from={day.isoformat()}&date_to={day.isoformat()}"
        payload = json.loads(self.client.get(f"/control/analytics/data/{qs}").content)
        self.assertEqual(payload["kpi_total_points"], 10)
        self.assertEqual(payload["breakdown_total"], 1)


class AnalyticsDashboardShellTests(AnalyticsBaseFixture):
    """The page itself renders without aggregating sales (data loads via JSON)."""

    def test_shell_is_deferred_and_lightweight(self):
        c = Client()
        c.force_login(self._mk_staff(with_analytics=True))
        resp = c.get("/control/analytics/")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["analytics_deferred"])
        self.assertNotIn("kpi_total_points", resp.context)


class AnalyticsSectionTests(AnalyticsBaseFixture):
    """?section= returns one part of the dashboard; results are cached."""

    def setUp(self):
        self.client = Client()
        self.client.force_login(self._mk_staff(with_analytics=True))

    def _get(self, qs):
        return self.client.get(f"/control/analytics/data/{qs}")

    def test_each_section_returns_only_its_keys(self):
        expected = {
            "kpis": "kpi_total_points", "heat": "heatmap_data", "timeline": "chart_timeline_pts",
            "products": "chart_top_products", "accounts": "chart_acct_labels",
        }
        for section, key in expected.items():
            payload = json.loads(self._get(f"?section={section}").content)
            self.assertIn(key, payload, section)
            for other, other_key in expected.items():
                if other != section:
                    self.assertNotIn(other_key, payload, f"{section} leaked {other}")
            self.assertNotIn("breakdown", payload)
            self.assertIn("f_date_from", payload)   # filters always included

    def test_several_sections_and_full_payload_agree(self):
        full = json.loads(self._get("").content)
        part = json.loads(self._get("?section=kpis,heat").content)
        self.assertEqual(part["kpi_total_points"], full["kpi_total_points"])
        self.assertEqual(part["awarded_vals"], full["awarded_vals"])
        self.assertIn("breakdown", full)

    def test_unknown_section_is_rejected(self):
        resp = self._get("?section=kpis,nope")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("nope", json.loads(resp.content)["error"])

    def test_second_request_is_served_from_cache(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as cold:
            self._get("?section=heat")
        with CaptureQueriesContext(connection) as warm:
            self._get("?section=heat")
        self.assertLess(len(warm.captured_queries), len(cold.captured_queries))
        self.assertFalse(any("SUBSTR" in q["sql"] or "django_datetime" in q["sql"]
                             for q in warm.captured_queries))

    def test_new_sale_refreshes_cached_results(self):
        from django.core.cache import cache
        before = json.loads(self._get("?section=kpis").content)["kpi_total_points"]
        _mk_sale(self.cp, timezone.now() - timedelta(days=4), qty=1)   # +10 pts
        cache.delete("anl:fp")   # skip the 15 s fingerprint reuse window
        after = json.loads(self._get("?section=kpis").content)["kpi_total_points"]
        self.assertEqual(after, before + 10)

    def test_accepting_a_sale_changes_the_fingerprint(self):
        from django.core.cache import cache
        from control.views import _analytics_fingerprint
        sale = _mk_sale(self.cp, timezone.now() - timedelta(days=6), qty=1, status=Sale.STATUS_PENDING)
        cache.delete("anl:fp")
        fp1 = _analytics_fingerprint()
        Sale.objects.filter(pk=sale.pk).update(status=Sale.STATUS_ACCEPTED, reviewed_at=timezone.now())
        cache.delete("anl:fp")
        self.assertNotEqual(_analytics_fingerprint(), fp1)


class LocalBucketsTests(AnalyticsBaseFixture):
    """_local_buckets must match Django's own TruncDay / TruncMonth in local time."""

    def _compare(self, granularity):
        from django.db.models import Sum
        from django.db.models.functions import TruncDay, TruncMonth
        from control.views import _local_buckets
        qs = Sale.objects.filter(contract_product=self.cp)
        fmt = "%Y-%m-%d" if granularity == "day" else "%Y-%m"
        trunc = TruncDay("sale_datetime") if granularity == "day" else TruncMonth("sale_datetime")
        expected = {r["b"].strftime(fmt): r["q"] for r in
                    qs.annotate(b=trunc).values("b").annotate(q=Sum("quantity"))}
        got = {k: int(v["sum"]) for k, v in _local_buckets(qs, granularity, sum_field="quantity").items()}
        self.assertEqual(got, expected)

    def test_matches_trunc_around_midnight_and_month_end(self):
        utc = timezone.get_fixed_timezone(0)
        # 23:30 UTC is already the next day in Casablanca (UTC+1 outside Ramadan).
        for when in (datetime(2026, 1, 31, 23, 30, tzinfo=utc), datetime(2026, 2, 1, 0, 30, tzinfo=utc),
                     datetime(2026, 2, 28, 22, 59, tzinfo=utc), datetime(2026, 2, 28, 23, 0, tzinfo=utc),
                     datetime(2025, 3, 15, 23, 30, tzinfo=utc)):   # during the 2025 Ramadan switch to UTC+0
            _mk_sale(self.cp, when, qty=1)
        self._compare("day")
        self._compare("month")

    def test_distinct_counts_per_bucket(self):
        from control.views import _local_buckets
        utc = timezone.get_fixed_timezone(0)
        _mk_sale(self.cp, datetime(2026, 4, 2, 9, 0, tzinfo=utc), qty=1)
        _mk_sale(self.cp, datetime(2026, 4, 2, 15, 0, tzinfo=utc), qty=1)
        qs = Sale.objects.filter(sale_datetime__date="2026-04-02")
        out = _local_buckets(qs, "day", distinct_field="contract_product__product")
        self.assertEqual(out["2026-04-02"]["distinct"], 1)   # same product twice → 1


class AnalyticsCsvExportTests(AnalyticsBaseFixture):
    """Exports (CSV / Excel / JSON) mirror the breakdown table."""

    def setUp(self):
        self.user = self._mk_staff(with_analytics=True)
        self.client = Client()
        self.client.force_login(self.user)

    def _csv_rows(self, qs=""):
        resp = self.client.get(f"/control/analytics/export/{qs}")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp["Content-Type"])
        body = b"".join(resp.streaming_content).decode("utf-8-sig")
        return list(csv.reader(io.StringIO(body)))

    def test_csv_streams_with_expected_headers(self):
        rows = self._csv_rows("?group=none")
        # Spot-check a few headers that must stay stable (external consumers).
        for col in ("Sale Date", "Account Code", "Product Code", "Qty", "Points"):
            self.assertIn(col, rows[0])
        self.assertEqual(len(rows) - 1, 3)   # 3 accepted sales → 3 data rows

    def test_csv_default_is_by_account(self):
        rows = self._csv_rows()
        for col in ("Account Code", "Contract", "Product Code", "Qty", "Points"):
            self.assertIn(col, rows[0])
        self.assertEqual(len(rows) - 1, 1)
        self.assertEqual(rows[1][rows[0].index("Points")], "110")

    def test_csv_follows_table_search(self):
        self.assertEqual(len(self._csv_rows("?group=none&tbl_q=no-such-thing")) - 1, 0)

    def test_json_export(self):
        resp = self.client.get("/control/analytics/export-json/?group=none")
        self.assertEqual(resp.status_code, 200)
        data = json.loads(b"".join(resp.streaming_content))
        self.assertEqual(len(data), 3)
        self.assertEqual(sum(r["Points"] for r in data), 110)
        self.assertIn('.json"', resp["Content-Disposition"])

    def test_xlsx_export(self):
        from openpyxl import load_workbook
        resp = self.client.get("/control/analytics/export-xlsx/")
        self.assertEqual(resp.status_code, 200)
        rows = list(load_workbook(io.BytesIO(resp.content), read_only=True).active.iter_rows(values_only=True))
        self.assertEqual(rows[0][0], "Account Code")
        self.assertEqual(len(rows) - 1, 1)
        self.assertEqual(rows[1][-1], 110)

    def test_exports_neutralise_formula_cells(self):
        self.account.name = "=HYPERLINK(\"http://x\")"
        self.account.save()
        rows = self._csv_rows()
        self.assertTrue(rows[1][rows[0].index("Account Name")].startswith("'="))

    def test_exports_denied_without_perm(self):
        c = Client()
        c.force_login(self._mk_staff(with_analytics=False))
        for url in ("export/", "export-xlsx/", "export-json/"):
            self.assertEqual(c.get(f"/control/analytics/{url}").status_code, 403)
