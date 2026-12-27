"""GET /checkout/reports/monthly totals equal the sum of daily totals in that month."""

from calendar import monthrange
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from src.core.timeutil import parse_year_month
from src.db.session import SessionFactory
from src.models.checkout import CheckoutOrder
from tests.test_daily_report import (
    _from_orders,
    _all_orders,
    _checkout,
    _place_on_day,
    _product,
    _ready,
    _seed,
)

TAIPEI = ZoneInfo("Asia/Taipei")
MONTH = "2026-06"
TOTAL_KEYS = (
    "totalCashAmount",
    "cashInflow",
    "cashOutflow",
    "totalReturnedQuantity",
    "totalReturnOrdersCount",
    "totalRefundAmount",
    "totalOrdersCount",
    "totalRevenue",
    "totalSoldQuantity",
    "totalDiscountAmount",
    "totalPointsDiscountAmount",
)


def _daily(client, headers, day: str, **params) -> dict:
    response = client.get(
        "/api/v1/checkout/reports/daily",
        params={"businessDate": day, **params},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()


def _monthly(client, headers, month: str = MONTH, **params):
    return client.get(
        "/api/v1/checkout/reports/monthly",
        params={"month": month, **params},
        headers=headers,
    )


def _sum_daily(client, headers, year: int, month: int, **params) -> tuple[dict, dict, dict]:
    last = monthrange(year, month)[1]
    reports = [
        _daily(client, headers, date(year, month, day).isoformat(), **params)
        for day in range(1, last + 1)
    ]
    totals = {key: 0 for key in TOTAL_KEYS}
    amounts: dict[str, int] = {}
    counts: dict[str, int] = {}
    for body in reports:
        for key in TOTAL_KEYS:
            totals[key] += body[key]
        for stat in body["paymentStats"]:
            amounts[stat["type"]] = amounts.get(stat["type"], 0) + stat["totalAmount"]
            counts[stat["type"]] = counts.get(stat["type"], 0) + stat["count"]
    return totals, amounts, counts


def _place_at(order_id: str, local: datetime) -> None:
    created = local.astimezone(timezone.utc)
    with SessionFactory() as db:
        order = db.get(CheckoutOrder, order_id)
        order.created_at = created
        order.updated_at = created
        order.business_date = local.date()
        db.commit()


def test_parse_year_month():
    assert parse_year_month("2026-06") == (date(2026, 6, 1), date(2026, 6, 30))
    assert parse_year_month("2024-02") == (date(2024, 2, 1), date(2024, 2, 29))
    assert parse_year_month("2025-02") == (date(2025, 2, 1), date(2025, 2, 28))
    with pytest.raises(ValueError):
        parse_year_month("2026-13")
    with pytest.raises(ValueError):
        parse_year_month("2026-00")
    with pytest.raises(ValueError):
        parse_year_month("2026-6")
    with pytest.raises(ValueError):
        parse_year_month("june")
    with pytest.raises(ValueError):
        parse_year_month("2026-06-01")


def test_monthly_report_requires_auth_and_valid_month(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    assert client.get("/api/v1/checkout/reports/monthly", params={"month": MONTH}).status_code == 401
    missing = client.get("/api/v1/checkout/reports/monthly", headers=headers)
    assert missing.status_code == 422
    for bad in ("2026-13", "2026-00", "2026-6", "june", "2026-06-01", "26-06"):
        response = _monthly(client, headers, bad)
        assert response.status_code == 422, (bad, response.text)
    empty = _monthly(client, headers, MONTH)
    assert empty.status_code == 200, empty.text
    body = empty.json()
    assert body["month"] == MONTH
    assert body["totalOrdersCount"] == 0
    assert body["totalRevenue"] == 0
    assert body["paymentStats"] == []
    assert body["storeLabel"] == "全部門市"


def test_monthly_totals_match_sum_of_daily_and_exclude_adjacent_months(client, google_jwks):
    headers, token = _ready(client, google_jwks)
    _seed(client, headers, token)
    priced = _product(client, headers, "SKU-MONTH-EDGE", 500)

    before = _checkout(client, headers, {
        "items": [{"productId": priced, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 500}],
    })
    _place_at(before["id"], datetime(2026, 5, 31, 23, 59, 59, tzinfo=TAIPEI))

    june_end = _checkout(client, headers, {
        "items": [{"productId": priced, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 500}],
    })
    _place_at(june_end["id"], datetime(2026, 6, 30, 23, 59, 59, tzinfo=TAIPEI))

    after = _checkout(client, headers, {
        "items": [{"productId": priced, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 500}],
    })
    _place_at(after["id"], datetime(2026, 7, 1, 0, 0, 0, tzinfo=TAIPEI))

    expected, amounts, counts = _sum_daily(client, headers, 2026, 6)
    report = _monthly(client, headers)
    assert report.status_code == 200, report.text
    body = report.json()
    assert body["month"] == MONTH
    for key in TOTAL_KEYS:
        assert body[key] == expected[key], key
    # 點數、負折讓、退貨都在 6/13 的種子資料裡
    assert body["totalPointsDiscountAmount"] == 360
    stats = {row["type"]: row for row in body["paymentStats"]}
    assert set(stats) == set(amounts)
    for ptype, amount in amounts.items():
        assert stats[ptype]["totalAmount"] == amount
        assert stats[ptype]["count"] == counts[ptype]
    assert stats["cod"]["label"] == "貨到付款"

    may = _monthly(client, headers, "2026-05").json()
    assert may["totalOrdersCount"] == 1
    assert may["totalRevenue"] == 500
    july = _monthly(client, headers, "2026-07").json()
    assert july["totalOrdersCount"] == 1
    assert july["totalRevenue"] == 500

    with SessionFactory() as db:
        from_orders = _from_orders(_all_orders(db, business_date_from=date(2026, 6, 1), business_date_to=date(2026, 6, 30)))
    for key in TOTAL_KEYS:
        assert body[key] == from_orders[key], key


def test_monthly_store_and_payment_filters(client, google_jwks):
    headers, token = _ready(client, google_jwks)
    _seed(client, headers, token)

    expected_cash, cash_amounts, cash_counts = _sum_daily(client, headers, 2026, 6, paymentMethod="cash")
    all_month = _monthly(client, headers).json()
    cash = _monthly(client, headers, paymentMethod="cash")
    assert cash.status_code == 200, cash.text
    cash_body = cash.json()
    for key in TOTAL_KEYS:
        assert cash_body[key] == expected_cash[key], key
    # 現金流水與退貨仍是整月，不隨付款篩選變動
    assert cash_body["cashInflow"] == all_month["cashInflow"]
    assert cash_body["cashOutflow"] == all_month["cashOutflow"]
    assert cash_body["totalRefundAmount"] == all_month["totalRefundAmount"]
    assert [row["type"] for row in cash_body["paymentStats"]] == ["cash"]
    assert cash_body["paymentStats"][0]["totalAmount"] == cash_amounts["cash"]
    assert cash_body["paymentStats"][0]["count"] == cash_counts["cash"]

    expected_store, _, _ = _sum_daily(client, headers, 2026, 6, storeName="奇可門市")
    store = _monthly(client, headers, storeName="奇可門市")
    assert store.status_code == 200, store.text
    store_body = store.json()
    for key in TOTAL_KEYS:
        assert store_body[key] == expected_store[key], key
    assert store_body["storeLabel"] == "奇可門市"
    assert store_body["totalOrdersCount"] == all_month["totalOrdersCount"] - 1
    assert store_body["totalRevenue"] == all_month["totalRevenue"] - 500

    missing = _monthly(client, headers, storeName="沒有這間")
    assert missing.status_code == 404


def test_order_list_month_and_business_date_range(client, google_jwks):
    headers, token = _ready(client, google_jwks)
    _seed(client, headers, token)
    priced = _product(client, headers, "SKU-MONTH-LIST", 500)
    before = _checkout(client, headers, {
        "items": [{"productId": priced, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 500}],
    })
    _place_at(before["id"], datetime(2026, 5, 31, 23, 59, 59, tzinfo=TAIPEI))
    after = _checkout(client, headers, {
        "items": [{"productId": priced, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 500}],
    })
    _place_at(after["id"], datetime(2026, 7, 1, 0, 0, 0, tzinfo=TAIPEI))

    # _seed：6/13 四張（奇可）+ 第二門市一張，6/12 一張 → 6 張；不含 5/31、7/1
    month = client.get(
        "/api/v1/checkout/orders",
        params={"month": MONTH, "page": 1, "pageSize": 4},
        headers=headers,
    )
    assert month.status_code == 200, month.text
    body = month.json()
    assert body["total"] == 6
    assert body["page"] == 1 and body["pageSize"] == 4
    assert len(body["items"]) == 4
    page2 = client.get(
        "/api/v1/checkout/orders",
        params={"month": MONTH, "page": 2, "pageSize": 4},
        headers=headers,
    )
    assert page2.status_code == 200
    assert len(page2.json()["items"]) == 2
    ids = {row["id"] for row in body["items"] + page2.json()["items"]}
    assert len(ids) == 6
    assert before["id"] not in ids and after["id"] not in ids

    ranged = client.get(
        "/api/v1/checkout/orders",
        params={"businessDateFrom": "2026-06-01", "businessDateTo": "2026-06-30", "page": 1, "pageSize": 100},
        headers=headers,
    )
    assert ranged.status_code == 200, ranged.text
    assert ranged.json()["total"] == 6
    assert {row["id"] for row in ranged.json()["items"]} == ids

    store = client.get(
        "/api/v1/checkout/orders",
        params={"month": MONTH, "storeName": "奇可門市", "page": 1, "pageSize": 100},
        headers=headers,
    )
    assert store.status_code == 200
    assert store.json()["total"] == 5

    cash = client.get(
        "/api/v1/checkout/orders",
        params={"month": MONTH, "storeName": "奇可門市", "paymentMethod": "cash", "page": 1, "pageSize": 100},
        headers=headers,
    )
    assert cash.status_code == 200, cash.text
    # 6/13：銷售（現金+LINE）、點數（現金 0）、退貨（現金）；6/12：現金。不含純貨到付款。
    assert cash.json()["total"] == 4
    assert all(any(p["type"] == "cash" for p in order["payments"]) for order in cash.json()["items"])

    bad = client.get("/api/v1/checkout/orders", params={"month": "2026-13"}, headers=headers)
    assert bad.status_code == 422


def test_monthly_csv_one_summary_row(client, google_jwks):
    from tests.test_csv_exports import DAILY_COLUMNS, PAYMENT_COLUMNS, _filename, _index, _rows
    from src.services.csv_exports import CROSS_MONTH_COLUMNS

    headers, token = _ready(client, google_jwks)
    _seed(client, headers, token)
    response = client.get(
        "/api/v1/checkout/reports/monthly/export",
        params={"month": MONTH, "storeName": "奇可門市"},
        headers=headers,
    )
    table = _rows(response)
    _filename(response, "每月報表")
    assert table[0] == [*DAILY_COLUMNS, *[label for label, _types in PAYMENT_COLUMNS], *CROSS_MONTH_COLUMNS]
    assert len(table) == 2
    columns = _index(table[0])
    row = table[1]
    assert row[columns["日期"]] == MONTH
    assert row[columns["門市"]] == "奇可門市"
    body = _monthly(client, headers, storeName="奇可門市").json()
    assert row[columns["營業額"]] == str(body["totalRevenue"])
    assert row[columns["訂單數"]] == str(body["totalOrdersCount"])
    # CSV 的「價格調整」與 API 的 totalDiscountAmount 反號：API 減價為正，CSV 減價為負（與結帳相同）。
    assert row[columns["價格調整"]] == str(-body["totalDiscountAmount"] or 0)
    assert row[columns["點數折抵"]] == str(body["totalPointsDiscountAmount"])
    assert row[columns["退貨金額"]] == str(body["totalRefundAmount"])
    assert row[columns["現金淨額"]] == str(body["totalCashAmount"])

    missing = client.get(
        "/api/v1/checkout/reports/monthly/export",
        params={"month": "2026-13"},
        headers=headers,
    )
    assert missing.status_code == 422
