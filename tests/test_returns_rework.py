"""退換貨規則：依內容分類、退貨歸屬原單營業日、跨日／跨月退款另外列示。"""

from calendar import monthrange
from datetime import date, datetime, timedelta

from src.db.session import SessionFactory
from src.models.checkout import CheckoutOrder, CheckoutOrderItem
from tests.test_auth import _add_store, _select
from tests.test_daily_report import TAIPEI, _checkout, _place_on_day, _product, _ready

ORDERS = "/api/v1/checkout/orders"
DAILY = "/api/v1/checkout/reports/daily"
MONTHLY = "/api/v1/checkout/reports/monthly"
OLD_DAY = date(2026, 3, 10)


def _today() -> date:
    return datetime.now(TAIPEI).date()


def _sale(client, headers, product_id: str, price: int, qty: int = 1, pay: str = "cash", name: str = "現金") -> dict:
    return _checkout(client, headers, {
        "items": [{"productId": product_id, "quantity": qty}],
        "payments": [{"type": pay, "name": name, "amount": price * qty}],
    })


def _return_line(order: dict, index: int = 0, qty: int = 1) -> dict:
    item = order["items"][index]
    return {
        "productId": item["productId"],
        "quantity": -qty,
        "originalOrderId": order["id"],
        "originalOrderItemId": item["id"],
    }


def _post(client, headers, body: dict):
    return client.post(ORDERS, json={"shippingFee": 0, **body}, headers=headers)


def _daily(client, headers, day: date, **params) -> dict:
    response = client.get(DAILY, params={"businessDate": day.isoformat(), **params}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _monthly(client, headers, month: str, **params) -> dict:
    response = client.get(MONTHLY, params={"month": month, **params}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _ids(client, headers, **params) -> set[str]:
    response = client.get(ORDERS, params={"pageSize": 100, **params}, headers=headers)
    assert response.status_code == 200, response.text
    return {row["id"] for row in response.json()["items"]}


def test_order_kind_by_content(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    car = _product(client, headers, "SKU-KIND-1000", 1000)
    cheap = _product(client, headers, "SKU-KIND-300", 300)
    sale = _sale(client, headers, car, 1000, qty=3)
    assert sale["kind"] == "sale"
    assert sale["businessDate"] == _today().isoformat()

    refund = _checkout(client, headers, {
        "items": [_return_line(sale)],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -1000}],
    })
    assert refund["kind"] == "return"

    exchange = _checkout(client, headers, {
        "items": [_return_line(sale), {"productId": car, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 0}],
    })
    assert exchange["kind"] == "exchange"

    negative_exchange = _checkout(client, headers, {
        "items": [_return_line(sale), {"productId": cheap, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -700}],
    })
    assert negative_exchange["kind"] == "exchange"
    assert negative_exchange["totalAmount"] == -700
    # 換貨的負數量列照樣回補原單已退數量。
    original = client.get(f"{ORDERS}/{sale['id']}", headers=headers).json()
    assert original["items"][0]["returnedQuantity"] == 3


def test_return_attributed_to_original_business_date(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    car = _product(client, headers, "SKU-ATTR", 500)
    old = _sale(client, headers, car, 500, qty=2)
    _place_on_day(old["id"], OLD_DAY)

    refund = _checkout(client, headers, {
        "items": [_return_line(old)],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -500}],
        # 有綁原單時忽略店員填的日期。
        "businessDate": "2026-01-01",
    })
    assert refund["businessDate"] == OLD_DAY.isoformat()
    processed = datetime.fromisoformat(refund["createdAt"].replace("Z", "+00:00")).astimezone(TAIPEI).date()
    assert processed == _today()

    # 換貨一律記今天，即使綁的是舊單。
    exchange = _checkout(client, headers, {
        "items": [_return_line(old), {"productId": car, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 0}],
        "businessDate": "2026-01-01",
    })
    assert exchange["businessDate"] == _today().isoformat()

    # 銷售也忽略 businessDate。
    sale = _checkout(client, headers, {
        "items": [{"productId": car, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 500}],
        "businessDate": "2026-01-01",
    })
    assert sale["businessDate"] == _today().isoformat()


def test_unlinked_return_uses_entered_date_or_today(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    car = _product(client, headers, "SKU-UNLINKED", 800)
    dated = _checkout(client, headers, {
        "items": [{"productId": car, "quantity": -1}],
        "payments": [{"type": "line_pay", "name": "LINE Pay退款", "amount": -800}],
        "businessDate": "2025-12-24",
    })
    assert dated["kind"] == "return"
    assert dated["businessDate"] == "2025-12-24"
    # 不檢查日期合理性：未來日期也照收。
    future = _checkout(client, headers, {
        "items": [{"productId": car, "quantity": -1}],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -800}],
        "businessDate": "2030-01-01",
    })
    assert future["businessDate"] == "2030-01-01"
    undated = _checkout(client, headers, {
        "items": [{"productId": car, "quantity": -1}],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -800}],
    })
    assert undated["businessDate"] == _today().isoformat()
    bad = _post(client, headers, {
        "items": [{"productId": car, "quantity": -1}],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -800}],
        "businessDate": "2026-02-30",
    })
    assert bad.status_code == 422


def test_return_from_originals_on_different_days_is_rejected(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    car = _product(client, headers, "SKU-MIXED", 500)
    first = _sale(client, headers, car, 500)
    second = _sale(client, headers, car, 500)
    third = _sale(client, headers, car, 500)
    _place_on_day(first["id"], OLD_DAY)
    _place_on_day(second["id"], OLD_DAY + timedelta(days=1))
    _place_on_day(third["id"], OLD_DAY, hour=15)

    mixed = _post(client, headers, {
        "items": [_return_line(first), _return_line(second)],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -1000}],
    })
    assert mixed.status_code == 422, mixed.text
    assert mixed.json()["code"] == "RETURN_ORIGINAL_DATES_MIXED"
    with SessionFactory() as db:
        assert db.query(CheckoutOrder).count() == 3
        assert all(item.returned_quantity == 0 for item in db.query(CheckoutOrderItem).all())

    # 同一天的兩張原單可以一起退。
    same_day = _checkout(client, headers, {
        "items": [_return_line(first), _return_line(third)],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -1000}],
    })
    assert same_day["businessDate"] == OLD_DAY.isoformat()

    # 換貨不受限制（記今天）。
    exchange = _checkout(client, headers, {
        "items": [_return_line(second), {"productId": car, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 0}],
    })
    assert exchange["kind"] == "exchange"


def test_cross_day_return_deducts_original_day_and_lists_on_processing_day(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    car = _product(client, headers, "SKU-CROSS", 500)
    old = _sale(client, headers, car, 500, qty=2)
    _place_on_day(old["id"], OLD_DAY)
    before = _daily(client, headers, OLD_DAY)
    assert before["totalRevenue"] == 1000

    refund = _checkout(client, headers, {
        "items": [_return_line(old)],
        "payments": [{"type": "credit_card_physical", "name": "信用卡退款", "amount": -500}],
    })
    today_sale = _sale(client, headers, car, 500)

    original_day = _daily(client, headers, OLD_DAY)
    assert original_day["totalRevenue"] == 500
    assert original_day["totalRefundAmount"] == 500
    assert original_day["totalReturnOrdersCount"] == 1
    assert original_day["crossPeriodRefunds"]["count"] == 0
    stats = {row["type"]: row["totalAmount"] for row in original_day["paymentStats"]}
    assert stats["credit_card_physical"] == -500

    today = _daily(client, headers, _today())
    assert today["totalRevenue"] == 500
    assert today["totalRefundAmount"] == 0
    assert today["totalReturnOrdersCount"] == 0
    assert today["cashOutflow"] == 0
    cross = today["crossPeriodRefunds"]
    assert cross["count"] == 1
    assert cross["returnedQuantity"] == 1
    assert cross["refundAmount"] == 500
    assert cross["paymentStats"] == [{
        "type": "credit_card_physical",
        "label": "信用卡付款",
        "count": 1,
        "totalAmount": -500,
        "percentage": 100.0,
    }]
    # 付款篩選也套用到跨日退款。
    assert _daily(client, headers, _today(), paymentMethod="cash")["crossPeriodRefunds"]["count"] == 0

    # 訂單列表：businessDate 用歸屬營業日；跨日退款用 processedDate + crossPeriod。
    assert _ids(client, headers, businessDate=OLD_DAY.isoformat()) == {old["id"], refund["id"]}
    assert _ids(client, headers, businessDate=_today().isoformat()) == {today_sale["id"]}
    assert _ids(client, headers, processedDate=_today().isoformat()) == {refund["id"], today_sale["id"]}
    assert _ids(client, headers, processedDate=_today().isoformat(), crossPeriod="true") == {refund["id"]}
    assert _ids(client, headers, processedDate=OLD_DAY.isoformat(), crossPeriod="true") == set()
    assert client.get(ORDERS, params={"crossPeriod": "true"}, headers=headers).status_code == 422


def test_cross_month_block_and_daily_sum_matches_monthly(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    car = _product(client, headers, "SKU-MONTHSUM", 1000)
    cheap = _product(client, headers, "SKU-MONTHSUM-300", 300)
    month_first = date(2026, 5, 3)
    month_later = date(2026, 5, 20)
    prev_month = date(2026, 4, 28)

    early = _sale(client, headers, car, 1000, qty=3)
    _place_on_day(early["id"], month_first)
    april = _sale(client, headers, car, 1000, qty=1, pay="line_pay", name="LINE Pay")
    _place_on_day(april["id"], prev_month)

    # 同月跨日退貨：5/20 辦理、歸屬 5/3。
    same_month = _checkout(client, headers, {
        "items": [_return_line(early)],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -1000}],
    })
    _move_processed(same_month["id"], month_later)
    # 跨月退貨：5/20 辦理、歸屬 4/28。
    cross_month = _checkout(client, headers, {
        "items": [_return_line(april)],
        "payments": [{"type": "line_pay", "name": "LINE Pay退款", "amount": -1000}],
    })
    _move_processed(cross_month["id"], month_later, hour=12)
    # 5/20 的換貨（淨額為負）。
    exchange = _checkout(client, headers, {
        "items": [_return_line(early), {"productId": cheap, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -700}],
    })
    _place_on_day(exchange["id"], month_later, hour=13)

    may = _monthly(client, headers, "2026-05")
    totals = _sum_month(client, headers, 2026, 5)
    for key, value in totals.items():
        assert may[key] == value, key
    assert may["crossPeriodRefunds"]["count"] == 1
    assert may["crossPeriodRefunds"]["refundAmount"] == 1000
    assert may["crossPeriodRefunds"]["paymentStats"][0]["type"] == "line_pay"
    # 同月跨日退貨在日報另外列，但月報照常加總（原單那天已扣）。
    day_20 = _daily(client, headers, month_later)
    assert day_20["crossPeriodRefunds"]["count"] == 2
    assert day_20["crossPeriodRefunds"]["refundAmount"] == 2000
    assert _daily(client, headers, month_first)["totalRefundAmount"] == 1000
    april_report = _monthly(client, headers, "2026-04")
    assert april_report["totalRevenue"] == 0
    assert april_report["totalRefundAmount"] == 1000
    assert april_report["crossPeriodRefunds"]["count"] == 0

    assert _ids(client, headers, processedMonth="2026-05", crossPeriod="true") == {cross_month["id"]}
    assert _ids(client, headers, month="2026-04") == {april["id"], cross_month["id"]}


def test_exchange_counts_returned_value_as_discount(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    car = _product(client, headers, "SKU-EXCH-1000", 1000)
    big = _product(client, headers, "SKU-EXCH-1500", 1500)
    cheap = _product(client, headers, "SKU-EXCH-300", 300)
    # 原單：一台點數折抵（成交 640）、兩台議價 900。
    original = _checkout(client, headers, {
        "items": [
            {"productId": car, "quantity": 1, "unitPrice": 640, "pointsDiscountApplied": True},
            {"productId": car, "quantity": 2, "unitPrice": 900, "isManualPrice": True, "priceDiffReason": "議價"},
        ],
        "payments": [{"type": "cash", "name": "現金", "amount": 2440}],
    })
    _place_on_day(original["id"], OLD_DAY)

    # 換大台：退議價那台（900），買 1500，補 600。
    up = _checkout(client, headers, {
        "items": [_return_line(original, index=1), {"productId": big, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 600}],
    })
    _place_on_day(up["id"], OLD_DAY + timedelta(days=2))
    day = _daily(client, headers, OLD_DAY + timedelta(days=2))
    assert day["totalRevenue"] == 600
    assert day["totalSoldQuantity"] == 1
    assert day["totalDiscountAmount"] == 900
    assert day["totalPointsDiscountAmount"] == 0
    assert day["totalReturnedQuantity"] == 0
    assert day["totalReturnOrdersCount"] == 0
    assert day["totalRefundAmount"] == 0

    # 換便宜的：退點數那台（640），買 300，退 340。
    down = _checkout(client, headers, {
        "items": [_return_line(original, index=0), {"productId": cheap, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -340}],
    })
    _place_on_day(down["id"], OLD_DAY + timedelta(days=3))
    day = _daily(client, headers, OLD_DAY + timedelta(days=3))
    assert day["totalRevenue"] == -340
    assert day["totalDiscountAmount"] == 640
    assert day["totalPointsDiscountAmount"] == 0
    assert day["totalRefundAmount"] == 0
    assert day["cashOutflow"] == 340
    assert day["crossPeriodRefunds"]["count"] == 0
    # 原單那天不受換貨影響。
    assert _daily(client, headers, OLD_DAY)["totalRevenue"] == 2440


def test_store_attribution(client, google_jwks):
    headers, token = _ready(client, google_jwks)
    _add_store("第二門市")
    car = _product(client, headers, "SKU-STORE-ATTR", 500)
    old = _sale(client, headers, car, 500, qty=2)
    _place_on_day(old["id"], OLD_DAY)

    _select(client, token, "第二門市")
    linked = _checkout(client, headers, {
        "items": [_return_line(old)],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -500}],
    })
    assert linked["branchId"] == "第二門市"
    unlinked = _checkout(client, headers, {
        "items": [{"productId": car, "quantity": -1}],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -500}],
        "businessDate": OLD_DAY.isoformat(),
    })
    exchange = _checkout(client, headers, {
        "items": [_return_line(old), {"productId": car, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 0}],
    })
    _select(client, token, "奇可門市")

    main_old = _daily(client, headers, OLD_DAY, storeName="奇可門市")
    second_old = _daily(client, headers, OLD_DAY, storeName="第二門市")
    # 綁原單的退貨算原單門市；未綁原單的算辦理門市。
    assert main_old["totalRefundAmount"] == 500
    assert main_old["totalRevenue"] == 500
    assert second_old["totalRefundAmount"] == 500
    assert second_old["totalRevenue"] == -500
    assert _ids(client, headers, businessDate=OLD_DAY.isoformat(), storeName="奇可門市") == {old["id"], linked["id"]}
    assert _ids(client, headers, businessDate=OLD_DAY.isoformat(), storeName="第二門市") == {unlinked["id"]}
    # 換貨算現在門市。
    assert _ids(client, headers, businessDate=_today().isoformat(), storeName="第二門市") == {exchange["id"]}

    # 跨日退款區塊用辦理門市。
    second_today = _daily(client, headers, _today(), storeName="第二門市")
    main_today = _daily(client, headers, _today(), storeName="奇可門市")
    assert second_today["crossPeriodRefunds"]["count"] == 2
    assert main_today["crossPeriodRefunds"]["count"] == 0
    assert _ids(
        client, headers, processedDate=_today().isoformat(), crossPeriod="true", storeName="第二門市"
    ) == {linked["id"], unlinked["id"]}


def test_legacy_same_day_refund_unchanged(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    car = _product(client, headers, "SKU-LEGACY", 500)
    old = _sale(client, headers, car, 500, qty=2)
    _place_on_day(old["id"], OLD_DAY)
    refund = _checkout(client, headers, {
        "items": [_return_line(old)],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -500}],
    })
    # 舊規則寫入的退貨：business_date 等於辦理日（不回補）。
    legacy_day = OLD_DAY + timedelta(days=5)
    _place_on_day(refund["id"], legacy_day)

    day = _daily(client, headers, legacy_day)
    assert day["totalRevenue"] == -500
    assert day["totalRefundAmount"] == 500
    assert day["totalReturnOrdersCount"] == 1
    assert day["cashOutflow"] == 500
    assert day["crossPeriodRefunds"]["count"] == 0
    assert _daily(client, headers, OLD_DAY)["totalRevenue"] == 1000
    assert _ids(client, headers, processedDate=legacy_day.isoformat(), crossPeriod="true") == set()


def _move_processed(order_id: str, day: date, hour: int = 11) -> None:
    """只改辦理時間（created_at），保留歸屬營業日。"""
    from datetime import timezone

    created = datetime(day.year, day.month, day.day, hour, 0, tzinfo=TAIPEI).astimezone(timezone.utc)
    with SessionFactory() as db:
        order = db.get(CheckoutOrder, order_id)
        order.created_at = created
        order.updated_at = created
        db.commit()


SUM_KEYS = (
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


def _sum_month(client, headers, year: int, month: int) -> dict:
    totals = {key: 0 for key in SUM_KEYS}
    for day in range(1, monthrange(year, month)[1] + 1):
        body = _daily(client, headers, date(year, month, day))
        for key in SUM_KEYS:
            totals[key] += body[key]
    return totals


def test_unlinked_return_manual_attributed_branch(client, google_jwks):
    """未綁原單退貨手動選歸屬門市：主報表與一般清單歸到歸屬門市，跨期退款歸到辦理門市。"""
    headers, _token = _ready(client, google_jwks, store="門市A")
    _add_store("門市B")
    car = _product(client, headers, "SKU-ATTR-STORE", 600)
    past = _today() - timedelta(days=3)

    refund = _checkout(client, headers, {
        "businessDate": past.isoformat(),
        "attributedBranchId": "門市B",
        "items": [{"productId": car, "quantity": -1, "unitPrice": 600, "restock": True}],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -600}],
    })
    assert refund["kind"] == "return"
    assert refund["branchId"] == "門市A"
    assert refund["attributedBranchId"] == "門市B"
    assert refund["businessDate"] == past.isoformat()

    # 主報表與一般訂單清單：歸屬在門市B（past 日）
    past_b = _daily(client, headers, past, storeName="門市B")
    assert past_b["totalReturnOrdersCount"] == 1
    assert past_b["totalRefundAmount"] == 600
    assert refund["id"] in _ids(client, headers, businessDate=past.isoformat(), storeName="門市B")

    past_a = _daily(client, headers, past, storeName="門市A")
    assert past_a["totalReturnOrdersCount"] == 0
    assert refund["id"] not in _ids(client, headers, businessDate=past.isoformat(), storeName="門市A")

    # 跨日退款區塊與 crossPeriod=true 清單：歸屬在實際辦理門市（門市A，今天）
    today_a = _daily(client, headers, _today(), storeName="門市A")
    assert today_a["crossPeriodRefunds"]["count"] == 1
    assert today_a["crossPeriodRefunds"]["refundAmount"] == 600
    assert refund["id"] in _ids(
        client, headers, processedDate=_today().isoformat(), crossPeriod="true", storeName="門市A"
    )

    today_b = _daily(client, headers, _today(), storeName="門市B")
    assert today_b["crossPeriodRefunds"]["count"] == 0
    assert refund["id"] not in _ids(
        client, headers, processedDate=_today().isoformat(), crossPeriod="true", storeName="門市B"
    )


def test_attributed_branch_ignored_for_linked_return_sale_and_exchange(client, google_jwks):
    """銷售、換貨與有綁原單的退貨皆忽略 attributedBranchId。"""
    headers, _token = _ready(client, google_jwks, store="門市A")
    car = _product(client, headers, "SKU-ATTR-IGNORE", 500)

    sale = _checkout(client, headers, {
        "attributedBranchId": "門市B",
        "items": [{"productId": car, "quantity": 3}],
        "payments": [{"type": "cash", "name": "現金", "amount": 1500}],
    })
    assert sale["attributedBranchId"] is None

    linked_refund = _checkout(client, headers, {
        "attributedBranchId": "門市B",
        "items": [_return_line(sale)],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -500}],
    })
    # 有綁原單的退貨忽略請求的 attributedBranchId，直接寫入原單的 branch_id
    assert linked_refund["attributedBranchId"] == "門市A"

    # 跨門市辦理有綁原單的退貨：branchId 是辦理門市、attributedBranchId 寫入原單門市
    _add_store("門市B")
    _select(client, _token, "門市B")
    cross_store_refund = _checkout(client, headers, {
        "attributedBranchId": "門市C",
        "items": [_return_line(sale)],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -500}],
    })
    assert cross_store_refund["branchId"] == "門市B"
    assert cross_store_refund["attributedBranchId"] == "門市A"
    _select(client, _token, "門市A")

    exchange = _checkout(client, headers, {
        "attributedBranchId": "門市B",
        "items": [_return_line(sale), {"productId": car, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 0}],
    })
    assert exchange["attributedBranchId"] is None


def _set_order_time(order_id: str, business_day: date, created_at) -> None:
    from src.models.checkout import CheckoutOrder
    with SessionFactory() as db:
        row = db.get(CheckoutOrder, order_id)
        assert row is not None
        row.business_date = business_day
        row.created_at = created_at
        db.commit()


def _ordered_ids(client, headers, **params) -> list[str]:
    response = client.get(ORDERS, params={"pageSize": 100, **params}, headers=headers)
    assert response.status_code == 200, response.text
    return [row["id"] for row in response.json()["items"]]


def test_order_list_places_linked_return_immediately_below_original_sale(client, google_jwks):
    """同日與跨日退貨在歸屬期間的訂單列表中皆緊跟原售貨單下一條；多筆退貨按時間正序，未綁原單退貨與換貨維持自身時間倒序。"""
    headers, _token = _ready(client, google_jwks, store="門市A")
    car = _product(client, headers, "SKU-SORT-GROUP", 500)
    today = _today()
    old_day = today - timedelta(days=25)

    # 1) 同日：Sale A (10:00)、Sale B (14:00)、Return A1 (16:00)、Return A2 (18:00)、Unlinked Return (19:00)、Exchange (20:00)
    sale_a = _sale(client, headers, car, 500, qty=3)
    sale_b = _sale(client, headers, car, 500, qty=2)
    ret_a1 = _checkout(client, headers, {
        "items": [_return_line(sale_a)],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -500}],
    })
    ret_a2 = _checkout(client, headers, {
        "items": [_return_line(sale_a)],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -500}],
    })
    unlinked = _checkout(client, headers, {
        "items": [{"productId": car, "quantity": -1, "unitPrice": 500, "restock": True}],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -500}],
    })
    exchange = _checkout(client, headers, {
        "items": [_return_line(sale_a), {"productId": car, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 0}],
    })

    # 明確設定 created_at 以避免同秒撞在一起
    from datetime import datetime, timezone
    base_utc = datetime(today.year, today.month, today.day, 2, 0, 0, tzinfo=timezone.utc)
    _set_order_time(sale_a["id"], today, base_utc)
    _set_order_time(sale_b["id"], today, base_utc + timedelta(hours=4))
    _set_order_time(ret_a1["id"], today, base_utc + timedelta(hours=6))
    _set_order_time(ret_a2["id"], today, base_utc + timedelta(hours=8))
    _set_order_time(unlinked["id"], today, base_utc + timedelta(hours=9))
    _set_order_time(exchange["id"], today, base_utc + timedelta(hours=10))

    today_ids = _ordered_ids(client, headers, businessDate=today.isoformat())
    assert today_ids == [
        exchange["id"],
        unlinked["id"],
        sale_b["id"],
        sale_a["id"],
        ret_a1["id"],
        ret_a2["id"],
    ]

    # 2) 跨日退貨歸回原單日：Old Sale A (10:00)、Old Sale B (14:00)、今天辦理的 Return for Old A (今天 18:00)
    old_a = _sale(client, headers, car, 500, qty=1)
    old_b = _sale(client, headers, car, 500, qty=1)
    old_utc = datetime(old_day.year, old_day.month, old_day.day, 2, 0, 0, tzinfo=timezone.utc)
    _set_order_time(old_a["id"], old_day, old_utc)
    _set_order_time(old_b["id"], old_day, old_utc + timedelta(hours=4))

    cross_ret = _checkout(client, headers, {
        "items": [_return_line(old_a)],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -500}],
    })
    assert cross_ret["businessDate"] == old_day.isoformat()
    _set_order_time(cross_ret["id"], old_day, base_utc + timedelta(hours=11))

    old_ids = _ordered_ids(client, headers, businessDate=old_day.isoformat())
    assert old_ids == [old_b["id"], old_a["id"], cross_ret["id"]]
