"""
tests-suite/e2e/test_control_analytics.py
-----------------------------------------
Playwright E2E tests for the staff Points analytics dashboard at
/control/analytics/. Covers initial render, live AJAX filtering,
account→contract chaining, chip rendering, and CSV export.
"""

import re
from datetime import timedelta
from decimal import Decimal

import pytest
from playwright.sync_api import expect

from django.contrib.auth.models import Permission
from django.utils import timezone

from fidpha.models import Account, Contract, Contract_Product, Product
from fidpha.services import STATUS_ACTIVE
from sales.models import Sale, SaleImport


def _grant_analytics(user):
    user.user_permissions.add(Permission.objects.get(codename="view_analytics"))


def _mk_accepted_sale(cp, when, qty=2):
    si = SaleImport.objects.create(
        batch_id=f"E2E-AN-{when.isoformat()}-{qty}",
        account_code=cp.contract.account.code,
        external_designation=cp.external_designation,
        sale_datetime=when,
        creation_datetime=when,
        quantity=qty,
        ppv=cp.product.ppv,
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
        status=Sale.STATUS_ACCEPTED,
    )


@pytest.fixture
def analytics_data(db):
    """Account + active contract + one product + two accepted sales. The
    staff superuser bypasses the view_analytics permission check."""
    account = Account.objects.create(
        code="PH-ANL", name="Analytics Pharmacy", city="Casablanca",
        location="1 Rue", phone="0600000000", email="anl@p.ma",
        pharmacy_portal=True, status=STATUS_ACTIVE,
    )
    product = Product.objects.create(
        code="P-ANL", designation="Analytics Product",
        status=STATUS_ACTIVE, ppv=Decimal("15.00"),
    )
    now = timezone.now()
    contract = Contract.objects.create(
        title="Analytics Contract", designation="d",
        start_date=now - timedelta(days=30),
        end_date=now + timedelta(days=30),
        account=account, status=STATUS_ACTIVE,
    )
    cp = Contract_Product.objects.create(
        contract=contract, product=product,
        external_designation="ANLX", points_per_unit=Decimal("1.00"),
    )
    _mk_accepted_sale(cp, now - timedelta(days=1), qty=3)
    _mk_accepted_sale(cp, now - timedelta(days=5), qty=4)
    return {"account": account, "contract": contract, "product": product}


@pytest.mark.django_db(transaction=True)
def test_dashboard_loads_with_kpi_cards(
    live_server, page, staff_user, login_as, analytics_data
):
    """Page renders and KPI cards show computed values (not 0)."""
    login_as("staff", "StaffPass123!")
    page.goto(f"{live_server.url}/control/analytics/")
    expect(page.locator("#kpiTotalPoints")).to_be_visible()
    # 3*15 + 4*15 = 105 points.
    expect(page.locator("#kpiTotalPoints")).to_have_text("105")


@pytest.mark.django_db(transaction=True)
def test_date_filter_triggers_ajax_update(
    live_server, page, staff_user, login_as, analytics_data
):
    """Setting a date-from narrows the window and fires analytics_data."""
    login_as("staff", "StaffPass123!")
    page.goto(f"{live_server.url}/control/analytics/")

    with page.expect_response(lambda r: "/control/analytics/data/" in r.url) as resp_info:
        # 10 days ago → encompasses both sales.
        past = (timezone.now() - timedelta(days=10)).strftime("%Y-%m-%d")
        page.fill("#fldDateFrom", past)
        page.locator("#fldDateFrom").dispatch_event("change")
    assert resp_info.value.status == 200


@pytest.mark.django_db(transaction=True)
def test_permission_denied_without_view_analytics(
    live_server, page, db
):
    """Staff user without view_analytics gets 403."""
    from django.contrib.auth.models import User
    user = User.objects.create_user(
        username="limited_an", password="LimPass123!",
        is_staff=True, is_superuser=False,
    )
    user.user_permissions.add(Permission.objects.get(codename="view_sale"))
    page.goto(f"{live_server.url}/portal/login/")
    page.fill("[name=username]", "limited_an")
    page.fill("[name=password]", "LimPass123!")
    page.click("[type=submit]")
    page.wait_for_load_state("networkidle")

    resp = page.goto(f"{live_server.url}/control/analytics/")
    assert resp.status == 403


@pytest.mark.django_db(transaction=True)
def test_csv_export_download(
    live_server, page, staff_user, login_as, analytics_data
):
    """Export menu → CSV downloads a file whose body starts with the
    expected header row."""
    login_as("staff", "StaffPass123!")
    page.goto(f"{live_server.url}/control/analytics/")
    expect(page.locator("#breakdownBody tr").first).to_be_visible()

    page.locator("#exportBtn").click()
    expect(page.locator("#exportMenu")).to_be_visible()
    with page.expect_download() as dl_info:
        page.locator('#exportMenu [data-export="csv"]').click()
    download = dl_info.value
    assert download.suggested_filename.endswith(".csv")
    # Read the saved file and check the header row.
    path = download.path()
    with open(path, "rb") as f:
        head = f.read(300).decode("utf-8-sig")
    assert "Account Code" in head
    assert "Points" in head


@pytest.mark.django_db(transaction=True)
def test_account_filter_renders_chip(
    live_server, page, staff_user, login_as, analytics_data
):
    """Picking an account from the combobox fires a data refresh and the
    corresponding chip appears in the chips bar."""
    login_as("staff", "StaffPass123!")
    page.goto(f"{live_server.url}/control/analytics/")

    acc_pk = analytics_data["account"].pk
    with page.expect_response(lambda r: "/control/analytics/data/" in r.url):
        page.evaluate(
            "pk => { "
            "  const h = document.getElementById('fldAccount'); "
            "  h.value = String(pk); "
            "  h.dispatchEvent(new Event('change', {bubbles:true})); "
            "}",
            acc_pk,
        )
    # Chips bar should now mention the account.
    expect(page.locator("#chipsBar")).to_contain_text("Analytics Pharmacy")


@pytest.mark.django_db(transaction=True)
def test_combo_typing_keeps_every_letter(
    live_server, page, staff_user, login_as, analytics_data
):
    """Regression: typing in a filter combo kept only the last letter."""
    login_as("staff", "StaffPass123!")
    page.goto(f"{live_server.url}/control/analytics/")
    box = page.locator("#comboAccountInput")
    box.click()
    box.press_sequentially("analy")
    expect(box).to_have_value("analy")
    expect(page.locator('#comboAccountList .anl-combo-opt:not(.hidden)[data-value]')).to_have_count(1)


@pytest.mark.django_db(transaction=True)
def test_city_multiselect_filters_and_narrows_accounts(
    live_server, page, staff_user, login_as, analytics_data
):
    """Ticking a city refreshes the data, shows a chip and narrows the
    Account list to that city."""
    now = timezone.now()
    other = Account.objects.create(
        code="PH-RBT", name="Rabat Pharmacy", city="Rabat", location="x",
        phone="0611111111", email="r@p.ma", pharmacy_portal=True, status=STATUS_ACTIVE,
    )
    Contract.objects.create(title="Rabat C", designation="d", start_date=now - timedelta(days=5),
                            end_date=now + timedelta(days=5), account=other, status=STATUS_ACTIVE)
    login_as("staff", "StaffPass123!")
    page.goto(f"{live_server.url}/control/analytics/")
    expect(page.locator("#kpiTotalPoints")).to_have_text("105")

    page.locator("#comboCityInput").click()
    with page.expect_response(lambda r: "/control/analytics/data/" in r.url and "city=Rabat" in r.url):
        page.locator('#comboCityList .anl-multi-opt[data-value="Rabat"]').click()
    expect(page.locator("#kpiTotalPoints")).to_have_text("0")
    expect(page.locator("#chipsBar")).to_contain_text("Rabat")
    visible = page.locator('#comboAccountList .anl-combo-opt:not(.hidden)[data-value]:not([data-value=""])')
    expect(visible).to_have_count(1)
    expect(visible.first).to_contain_text("Rabat Pharmacy")


@pytest.mark.django_db(transaction=True)
def test_breakdown_defaults_to_by_account(
    live_server, page, staff_user, login_as, analytics_data
):
    login_as("staff", "StaffPass123!")
    page.goto(f"{live_server.url}/control/analytics/")
    expect(page.locator('.anl-mode-btn[data-bd-mode="account_product"]')).to_have_class(re.compile(r"\bactive\b"))
    expect(page.locator("#breakdownBody tr")).to_have_count(1)   # 2 sales, 1 account/contract/product


@pytest.mark.django_db(transaction=True)
def test_drill_only_loads_its_card_and_steps_by_month(
    live_server, page, staff_user, login_as, analytics_data
):
    """Drilling the Submission chart into a month only puts that card in the
    loading state, and its arrows then move month by month."""
    login_as("staff", "StaffPass123!")
    page.goto(f"{live_server.url}/control/analytics/")
    expect(page.locator("#kpiTotalPoints")).to_have_text("105")

    with page.expect_response(lambda r: "/control/analytics/data/" in r.url and "date_from" in r.url):
        # Trigger + read the loading classes in the same tick (the local
        # response can arrive before a second round-trip would).
        states = page.evaluate(
            "() => { echarts.getInstanceByDom(document.getElementById('submitChart'))"
            ".trigger('click', {componentType: 'series', dataIndex: 11});"
            " return { sub: document.getElementById('submitChart').closest('.card').classList.contains('anl-loading'),"
            "          kpi: document.getElementById('kpiSection').classList.contains('anl-loading'),"
            "          month: document.getElementById('monthlyChart').closest('.card').classList.contains('anl-loading') }; }")
    assert states == {"sub": True, "kpi": False, "month": False}

    nav = page.locator('[data-tn-chart="sub"] .anl-tn-label')
    expect(nav).not_to_have_text("")
    first_label = nav.inner_text()
    with page.expect_response(lambda r: "/control/analytics/data/" in r.url and "date_from" in r.url):
        page.locator('[data-tn-chart="sub"] [data-tn-step="-1"]').click()
    expect(nav).not_to_have_text(first_label)
    expect(page.locator("#subUnitLbl")).not_to_have_text("batches/month")


@pytest.mark.django_db(transaction=True)
def test_treemap_reset_button(
    live_server, page, staff_user, login_as, analytics_data
):
    login_as("staff", "StaffPass123!")
    page.goto(f"{live_server.url}/control/analytics/")
    expect(page.locator("#kpiTotalPoints")).to_have_text("105")
    reset = page.locator("#prodResetBtn")
    expect(reset).to_be_hidden()
    page.evaluate("() => echarts.getInstanceByDom(document.getElementById('productsChart'))"
                  ".trigger('click', {componentType: 'series', data: {name: 'x'}})")
    expect(reset).to_be_visible()
    reset.click()
    expect(reset).to_be_hidden()
