"""GET /checkout/reports/daily SQL totals match the previous all-orders calculation."""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from src.db.session import SessionFactory
from src.models.checkout import CheckoutOrder
from src.services.checkout_service import CheckoutService, _points_discount_amount
from tests.test_auth import ADMIN_EMAIL, _add_account, _add_store, _auth, _login, _select

TAIPEI = ZoneInfo("Asia/Taipei")
DAY = date(2026, 6, 13)
OTHER_DAY = date(2026, 6, 12)


def _ready(client, google_jwks, store: str = "奇可門市") -> tuple[dict, str]:
    _add_account(ADMIN_EMAIL)
    _add_store(store)
    login = _login(client, google_jwks)
    _select(client, login["token"], store)
    return _auth(login["token"]), login["token"]


def _product(client, headers, sku: str, list_price: int) -> str:
    response = client.post(
        "/api/v1/products",
        json={"sku": sku, "barcode": sku, "brand": "Brand", "name": f"車 {sku}", "listPrice": list_price},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _checkout(client, headers, body: dict) -> dict:
    response = client.post("/api/v1/checkout/orders", json={"shippingFee": 0, **body}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["order"]


def _place_on_day(order_id: str, day: date, hour: int = 10) -> None:
    created = datetime(day.year, day.month, day.day, hour, 0, tzinfo=TAIPEI).astimezone(timezone.utc)
    with SessionFactory() as db:
        order = db.get(CheckoutOrder, order_id)
        order.created_at = created
        order.updated_at = created
        order.business_date = day
        db.commit()


def _empty_filters(**extra):
    filters = dict(
        customer_id=None,
        order_number=None,
        product_id=None,
        keyword=None,
        product_keyword=None,
        start_date=None,
        end_date=None,
        min_amount=None,
        max_amount=None,
        status=None,
    )
    filters.update(extra)
    return filters


def _all_orders(db, **filters):
    service = CheckoutService(db)
    page = 1
    items = []
    while True:
        result = service.search(**_empty_filters(**filters), page=page, page_size=100)
        items.extend(result.items)
        if len(items) >= result.total or not result.items:
            return items
        page += 1


def _from_orders(orders, payment_method: str | None = None):
    """Same rules as the reports page: cash/returns from the whole day; the rest from filtered orders."""
    cash_in = cash_out = 0
    for order in orders:
        for payment in order.payments:
            if payment.type != "cash":
                continue
            if payment.amount >= 0:
                cash_in += payment.amount
            else:
                cash_out += abs(payment.amount)
    returned_qty = return_orders = refund = 0
    for order in orders:
        has_return = False
        for item in order.items:
            if item.quantity < 0:
                returned_qty += abs(item.quantity)
                refund += abs(item.subtotal)
                has_return = True
        if has_return:
            return_orders += 1
    pay = (payment_method or "").strip()
    filtered = (
        orders
        if not pay or pay == "all"
        else [order for order in orders if any(payment.type == pay for payment in order.payments)]
    )
    revenue = sold = discount = points = 0
    amounts: dict[str, int] = {}
    counts: dict[str, int] = {}
    for order in filtered:
        revenue += order.total_amount
        discount += order.discount_amount
        points += _points_discount_amount(order.items)
        sold += sum(item.quantity for item in order.items if item.quantity > 0)
        for payment in order.payments:
            if pay and pay != "all" and payment.type != pay:
                continue
            amounts[payment.type] = amounts.get(payment.type, 0) + payment.amount
            counts[payment.type] = counts.get(payment.type, 0) + 1
    return {
        "totalCashAmount": cash_in - cash_out,
        "cashInflow": cash_in,
        "cashOutflow": cash_out,
        "totalReturnedQuantity": returned_qty,
        "totalReturnOrdersCount": return_orders,
        "totalRefundAmount": refund,
        "totalOrdersCount": len(filtered),
        "totalRevenue": revenue,
        "totalSoldQuantity": sold,
        "totalDiscountAmount": discount,
        "totalPointsDiscountAmount": points,
        "amounts": amounts,
        "counts": counts,
    }


def _seed(client, headers, token):
    priced = _product(client, headers, "SKU-DAY-500", 500)
    mid = _product(client, headers, "SKU-DAY-400", 400)
    # 現金 + LINE Pay，另有手動減價
    sale = _checkout(client, headers, {
        "items": [
            {"productId": priced, "quantity": 2},
            {"productId": mid, "quantity": 1, "unitPrice": 350, "isManualPrice": True, "priceDiffReason": "議價"},
        ],
        "payments": [
            {"type": "cash", "name": "現金", "amount": 700},
            {"type": "line_pay", "name": "LINE Pay", "amount": 650},
        ],
    })
    # 點數折抵後再減價：原價 400 → 點數 360、折讓 40、成交 0
    points = _checkout(client, headers, {
        "items": [
            {"productId": mid, "quantity": 1, "unitPrice": 0, "pointsDiscountApplied": True, "isManualPrice": True, "priceDiffReason": "再折"},
        ],
        "payments": [{"type": "cash", "name": "現金", "amount": 0}],
    })
    # 加價：原價 500、成交 600，折讓 -100
    markup = _checkout(client, headers, {
        "items": [
            {"productId": priced, "quantity": 1, "unitPrice": 600, "isManualPrice": True, "priceDiffReason": "加價"},
        ],
        "payments": [{"type": "cod", "name": "貨到付款", "amount": 600}],
    })
    # 退貨（對第一張的第一列）
    refund = _checkout(client, headers, {
        "items": [{
            "productId": priced,
            "quantity": -1,
            "originalOrderId": sale["id"],
            "originalOrderItemId": sale["items"][0]["id"],
        }],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -500}],
    })
    for index, order in enumerate((sale, points, markup, refund), start=10):
        _place_on_day(order["id"], DAY, hour=index)

    # 另一天，不應算進 6/13
    other = _checkout(client, headers, {
        "items": [{"productId": priced, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 500}],
    })
    _place_on_day(other["id"], OTHER_DAY, hour=9)

    # 另一間門市同一天
    _add_store("第二門市")
    _select(client, token, "第二門市")
    elsewhere = _checkout(client, headers, {
        "items": [{"productId": priced, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 500}],
    })
    _place_on_day(elsewhere["id"], DAY, hour=15)
    _select(client, token, "奇可門市")
    return sale, points, markup, refund


def test_daily_report_requires_auth_and_business_date(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    assert client.get("/api/v1/checkout/reports/daily", params={"businessDate": "2026-06-13"}).status_code == 401
    missing = client.get("/api/v1/checkout/reports/daily", headers=headers)
    assert missing.status_code == 422
    ok = client.get("/api/v1/checkout/reports/daily", params={"businessDate": "2026-06-13"}, headers=headers)
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["date"] == "2026-06-13"
    assert body["totalOrdersCount"] == 0
    assert body["totalRevenue"] == 0
    assert body["paymentStats"] == []


def test_sql_daily_totals_match_loading_all_orders(client, google_jwks):
    headers, token = _ready(client, google_jwks)
    _seed(client, headers, token)

    with SessionFactory() as db:
        expected_all = _from_orders(_all_orders(db, business_date=DAY))
        expected_cash = _from_orders(_all_orders(db, business_date=DAY), payment_method="cash")
        expected_store = _from_orders(_all_orders(db, business_date=DAY, store_name="奇可門市"))

    report = client.get(
        "/api/v1/checkout/reports/daily",
        params={"businessDate": "2026-06-13"},
        headers=headers,
    )
    assert report.status_code == 200, report.text
    body = report.json()
    for key in (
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
    ):
        assert body[key] == expected_all[key], key
    # 全部門市：含第二門市那張現金單
    assert body["storeLabel"] == "全部門市"
    assert body["totalDiscountAmount"] == expected_store["totalDiscountAmount"] + 0
    assert body["totalPointsDiscountAmount"] == 360
    # 減價 50 + 點數列再折 40 + 加價 -100 = -10
    assert body["totalDiscountAmount"] == -10
    stats = {row["type"]: row for row in body["paymentStats"]}
    assert set(stats) == set(expected_all["amounts"])
    for ptype, amount in expected_all["amounts"].items():
        assert stats[ptype]["totalAmount"] == amount
        assert stats[ptype]["count"] == expected_all["counts"][ptype]
        assert "label" in stats[ptype]
    assert stats["cod"]["label"] == "貨到付款"
    assert stats["cod"]["totalAmount"] == 600

    filtered = client.get(
        "/api/v1/checkout/reports/daily",
        params={"businessDate": "2026-06-13", "paymentMethod": "cash"},
        headers=headers,
    )
    assert filtered.status_code == 200, filtered.text
    cash_body = filtered.json()
    for key in (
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
    ):
        assert cash_body[key] == expected_cash[key], key
    # 現金流水與退貨仍是整天，不隨付款篩選變動
    assert cash_body["cashInflow"] == body["cashInflow"]
    assert cash_body["cashOutflow"] == body["cashOutflow"]
    assert cash_body["totalRefundAmount"] == body["totalRefundAmount"]
    assert [row["type"] for row in cash_body["paymentStats"]] == ["cash"]

    store = client.get(
        "/api/v1/checkout/reports/daily",
        params={"businessDate": "2026-06-13", "storeName": "奇可門市"},
        headers=headers,
    )
    assert store.status_code == 200, store.text
    store_body = store.json()
    for key in expected_store:
        if key in ("amounts", "counts"):
            continue
        assert store_body[key] == expected_store[key], key
    assert store_body["storeLabel"] == "奇可門市"
    # 第二門市的 500 不列入
    assert store_body["totalOrdersCount"] == body["totalOrdersCount"] - 1
    assert store_body["totalRevenue"] == body["totalRevenue"] - 500


def test_order_list_payment_filter_and_pagination(client, google_jwks):
    headers, token = _ready(client, google_jwks)
    _seed(client, headers, token)

    page = client.get(
        "/api/v1/checkout/orders",
        params={"businessDate": "2026-06-13", "storeName": "奇可門市", "page": 1, "pageSize": 2},
        headers=headers,
    )
    assert page.status_code == 200, page.text
    body = page.json()
    assert body["total"] == 4
    assert body["page"] == 1 and body["pageSize"] == 2
    assert len(body["items"]) == 2
    page2 = client.get(
        "/api/v1/checkout/orders",
        params={"businessDate": "2026-06-13", "storeName": "奇可門市", "page": 2, "pageSize": 2},
        headers=headers,
    )
    assert page2.status_code == 200
    assert len(page2.json()["items"]) == 2
    ids = [row["id"] for row in body["items"] + page2.json()["items"]]
    assert len(set(ids)) == 4

    cash = client.get(
        "/api/v1/checkout/orders",
        params={"businessDate": "2026-06-13", "storeName": "奇可門市", "paymentMethod": "cash", "page": 1, "pageSize": 100},
        headers=headers,
    )
    assert cash.status_code == 200, cash.text
    cash_body = cash.json()
    # 銷售（現金+LINE）、點數（現金 0）、退貨（現金）——不含純貨到付款
    assert cash_body["total"] == 3
    assert all(any(p["type"] == "cash" for p in order["payments"]) for order in cash_body["items"])

    missing = client.get(
        "/api/v1/checkout/reports/daily",
        params={"businessDate": "2026-06-13", "storeName": "沒有這間"},
        headers=headers,
    )
    assert missing.status_code == 404
