"""日報與月報的 pointsRedemption：點數折抵品項、淨件數、折扣金額。"""

from datetime import date

from tests.test_auth import _add_store, _select
from tests.test_daily_report import DAY, OTHER_DAY, _checkout, _place_on_day, _product, _ready

MONTH = "2026-06"
NEXT_DAY = date(2026, 6, 14)
STORE = "奇可門市"
OTHER_STORE = "第二門市"


def _cash(amount: int) -> list:
    name = "現金退款" if amount < 0 else "現金"
    return [{"type": "cash", "name": name, "amount": amount}]


def _daily(client, headers, day: date, **params) -> dict:
    response = client.get(
        "/api/v1/checkout/reports/daily",
        params={"businessDate": day.isoformat(), **params},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()


def _monthly(client, headers, month: str = MONTH, **params) -> dict:
    response = client.get(
        "/api/v1/checkout/reports/monthly",
        params={"month": month, **params},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()


def _assert_matches_points_total(body: dict) -> None:
    redemption = body["pointsRedemption"]
    assert redemption["totalDiscountAmount"] == body["totalPointsDiscountAmount"]
    assert redemption["totalQuantity"] == sum(item["quantity"] for item in redemption["items"])
    assert redemption["totalDiscountAmount"] == sum(item["discountAmount"] for item in redemption["items"])


def _return_one(client, headers, sale: dict, amount: int) -> dict:
    line = sale["items"][0]
    return _checkout(client, headers, {
        "items": [{
            "productId": line["productId"],
            "quantity": -1,
            "originalOrderId": sale["id"],
            "originalOrderItemId": line["id"],
        }],
        "payments": _cash(amount),
    })


def test_empty_reports_include_an_empty_points_block(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    assert client.get("/api/v1/checkout/reports/daily", params={"businessDate": DAY.isoformat()}).status_code == 401

    daily = _daily(client, headers, DAY)
    monthly = _monthly(client, headers)
    for body in (daily, monthly):
        assert body["pointsRedemption"] == {
            "items": [],
            "totalQuantity": 0,
            "totalDiscountAmount": 0,
        }
        _assert_matches_points_total(body)


def test_daily_lists_redeemed_items_and_ignores_other_discounts(client, google_jwks):
    headers, token = _ready(client, google_jwks)
    priced = _product(client, headers, "SKU-PTS-A", 500)
    cheap = _product(client, headers, "SKU-PTS-B", 200)
    cut_again = _product(client, headers, "SKU-PTS-C", 400)
    manual = _product(client, headers, "SKU-PTS-D", 500)

    # 兩件都折點數：折扣 360 × 2。同商品另賣一件沒折點數，不應算進來。
    redeemed = _checkout(client, headers, {
        "items": [{"productId": priced, "quantity": 2, "unitPrice": 140, "pointsDiscountApplied": True}],
        "payments": _cash(280),
    })
    plain = _checkout(client, headers, {
        "items": [{"productId": priced, "quantity": 1}],
        "payments": _cash(500),
    })
    # 原價低於 360：折扣停在原價，不是 360。
    cheap_sale = _checkout(client, headers, {
        "items": [{"productId": cheap, "quantity": 1, "unitPrice": 0, "pointsDiscountApplied": True}],
        "payments": _cash(0),
    })
    # 扣完 360 再手動改到 0：點數折扣只記 360，多出來的 40 留在折讓。
    cut_sale = _checkout(client, headers, {
        "items": [{
            "productId": cut_again,
            "quantity": 1,
            "unitPrice": 0,
            "pointsDiscountApplied": True,
            "isManualPrice": True,
            "priceDiffReason": "再折",
        }],
        "payments": _cash(0),
    })
    manual_sale = _checkout(client, headers, {
        "items": [{"productId": manual, "quantity": 1, "unitPrice": 450, "isManualPrice": True, "priceDiffReason": "議價"}],
        "payments": _cash(450),
    })
    # 沒折點數的那件退貨，不應進點數兌換。
    plain_return = _return_one(client, headers, plain, -500)
    other_day = _checkout(client, headers, {
        "items": [{"productId": priced, "quantity": 1, "unitPrice": 140, "pointsDiscountApplied": True}],
        "payments": _cash(140),
    })
    for order in (redeemed, plain, cheap_sale, cut_sale, manual_sale, plain_return):
        _place_on_day(order["id"], DAY)
    _place_on_day(other_day["id"], OTHER_DAY)

    _add_store(OTHER_STORE)
    _select(client, token, OTHER_STORE)
    elsewhere = _checkout(client, headers, {
        "items": [{"productId": cheap, "quantity": 1, "unitPrice": 0, "pointsDiscountApplied": True}],
        "payments": _cash(0),
    })
    _place_on_day(elsewhere["id"], DAY)
    _select(client, token, STORE)

    body = _daily(client, headers, DAY)
    _assert_matches_points_total(body)
    assert body["totalDiscountAmount"] == 40 + 50
    assert body["pointsRedemption"]["totalQuantity"] == 5
    assert body["pointsRedemption"]["totalDiscountAmount"] == 720 + 400 + 360
    assert body["pointsRedemption"]["items"] == [
        {"productId": priced, "sku": "SKU-PTS-A", "name": "車 SKU-PTS-A", "quantity": 2, "discountAmount": 720},
        {"productId": cheap, "sku": "SKU-PTS-B", "name": "車 SKU-PTS-B", "quantity": 2, "discountAmount": 400},
        {"productId": cut_again, "sku": "SKU-PTS-C", "name": "車 SKU-PTS-C", "quantity": 1, "discountAmount": 360},
    ]

    store = _daily(client, headers, DAY, storeName=STORE)
    _assert_matches_points_total(store)
    assert store["pointsRedemption"]["items"] == [
        {"productId": priced, "sku": "SKU-PTS-A", "name": "車 SKU-PTS-A", "quantity": 2, "discountAmount": 720},
        {"productId": cheap, "sku": "SKU-PTS-B", "name": "車 SKU-PTS-B", "quantity": 1, "discountAmount": 200},
        {"productId": cut_again, "sku": "SKU-PTS-C", "name": "車 SKU-PTS-C", "quantity": 1, "discountAmount": 360},
    ]
    other = _daily(client, headers, OTHER_DAY, storeName=STORE)
    assert other["pointsRedemption"]["items"] == [
        {"productId": priced, "sku": "SKU-PTS-A", "name": "車 SKU-PTS-A", "quantity": 1, "discountAmount": 360},
    ]


def test_returns_hit_the_return_day_and_store_and_drop_full_offsets(client, google_jwks):
    headers, token = _ready(client, google_jwks)
    priced = _product(client, headers, "SKU-RET-A", 500)
    wiped = _product(client, headers, "SKU-RET-B", 500)
    later = _product(client, headers, "SKU-RET-C", 300)

    sale = _checkout(client, headers, {
        "items": [{"productId": priced, "quantity": 2, "unitPrice": 140, "pointsDiscountApplied": True}],
        "payments": _cash(280),
    })
    same_day_return = _return_one(client, headers, sale, -140)

    gone = _checkout(client, headers, {
        "items": [{"productId": wiped, "quantity": 1, "unitPrice": 140, "pointsDiscountApplied": True}],
        "payments": _cash(140),
    })
    gone_return = _return_one(client, headers, gone, -140)

    _add_store(OTHER_STORE)
    _select(client, token, OTHER_STORE)
    next_day_return = _return_one(client, headers, sale, -140)
    _select(client, token, STORE)

    kept = _checkout(client, headers, {
        "items": [{"productId": later, "quantity": 1, "unitPrice": 0, "pointsDiscountApplied": True}],
        "payments": _cash(0),
    })
    may = _checkout(client, headers, {
        "items": [{"productId": later, "quantity": 1, "unitPrice": 0, "pointsDiscountApplied": True}],
        "payments": _cash(0),
    })

    _place_on_day(sale["id"], DAY)
    _place_on_day(same_day_return["id"], DAY)
    _place_on_day(gone["id"], DAY)
    _place_on_day(gone_return["id"], DAY)
    _place_on_day(next_day_return["id"], NEXT_DAY)
    _place_on_day(kept["id"], NEXT_DAY)
    _place_on_day(may["id"], date(2026, 5, 31))

    day = _daily(client, headers, DAY)
    _assert_matches_points_total(day)
    # 賣 2 退 1；同一天整筆退光的品項不列出。隔天在別門市的退貨不算回今天。
    assert day["pointsRedemption"] == {
        "items": [
            {"productId": priced, "sku": "SKU-RET-A", "name": "車 SKU-RET-A", "quantity": 1, "discountAmount": 360},
        ],
        "totalQuantity": 1,
        "totalDiscountAmount": 360,
    }
    store_day = _daily(client, headers, DAY, storeName=STORE)
    assert store_day["pointsRedemption"] == day["pointsRedemption"]

    nxt = _daily(client, headers, NEXT_DAY)
    _assert_matches_points_total(nxt)
    assert nxt["pointsRedemption"]["totalQuantity"] == 0
    assert nxt["pointsRedemption"]["totalDiscountAmount"] == -360 + 300
    assert nxt["pointsRedemption"]["items"] == [
        {"productId": priced, "sku": "SKU-RET-A", "name": "車 SKU-RET-A", "quantity": -1, "discountAmount": -360},
        {"productId": later, "sku": "SKU-RET-C", "name": "車 SKU-RET-C", "quantity": 1, "discountAmount": 300},
    ]
    assert _daily(client, headers, NEXT_DAY, storeName=STORE)["pointsRedemption"]["items"] == [
        {"productId": later, "sku": "SKU-RET-C", "name": "車 SKU-RET-C", "quantity": 1, "discountAmount": 300},
    ]
    assert _daily(client, headers, NEXT_DAY, storeName=OTHER_STORE)["pointsRedemption"]["items"] == [
        {"productId": priced, "sku": "SKU-RET-A", "name": "車 SKU-RET-A", "quantity": -1, "discountAmount": -360},
    ]

    month = _monthly(client, headers)
    _assert_matches_points_total(month)
    # 6 月內 A 賣 2 退 2，淨額 0 不列出；5/31 的 C 不算進 6 月。
    assert month["pointsRedemption"] == {
        "items": [
            {"productId": later, "sku": "SKU-RET-C", "name": "車 SKU-RET-C", "quantity": 1, "discountAmount": 300},
        ],
        "totalQuantity": 1,
        "totalDiscountAmount": 300,
    }
    daily_qty = 0
    daily_discount = 0
    for offset in range(1, 31):
        one = _daily(client, headers, date(2026, 6, offset))
        _assert_matches_points_total(one)
        daily_qty += one["pointsRedemption"]["totalQuantity"]
        daily_discount += one["pointsRedemption"]["totalDiscountAmount"]
    assert (daily_qty, daily_discount) == (1, 300)

    may_body = _monthly(client, headers, "2026-05")
    assert may_body["pointsRedemption"]["items"] == [
        {"productId": later, "sku": "SKU-RET-C", "name": "車 SKU-RET-C", "quantity": 1, "discountAmount": 300},
    ]
    _assert_matches_points_total(may_body)


def test_payment_filter_limits_points_lines_the_same_way_as_the_points_total(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    cash_product = _product(client, headers, "SKU-PAY-CASH", 500)
    line_product = _product(client, headers, "SKU-PAY-LINE", 500)

    sale = _checkout(client, headers, {
        "items": [{"productId": cash_product, "quantity": 2, "unitPrice": 140, "pointsDiscountApplied": True}],
        "payments": _cash(280),
    })
    _return_one(client, headers, sale, -140)
    _checkout(client, headers, {
        "items": [{"productId": line_product, "quantity": 1, "unitPrice": 140, "pointsDiscountApplied": True}],
        "payments": [{"type": "line_pay", "name": "LINE Pay", "amount": 140}],
    })
    listed = client.get("/api/v1/checkout/orders", params={"page": 1, "pageSize": 100}, headers=headers)
    for order in listed.json()["items"]:
        _place_on_day(order["id"], DAY)

    everything = _daily(client, headers, DAY)
    cash = _daily(client, headers, DAY, paymentMethod="cash")
    line = _daily(client, headers, DAY, paymentMethod="line_pay")
    for body in (everything, cash, line):
        _assert_matches_points_total(body)

    assert everything["pointsRedemption"]["totalQuantity"] == 2
    assert everything["pointsRedemption"]["totalDiscountAmount"] == 720
    assert cash["pointsRedemption"] == {
        "items": [
            {"productId": cash_product, "sku": "SKU-PAY-CASH", "name": "車 SKU-PAY-CASH", "quantity": 1, "discountAmount": 360},
        ],
        "totalQuantity": 1,
        "totalDiscountAmount": 360,
    }
    assert line["pointsRedemption"] == {
        "items": [
            {"productId": line_product, "sku": "SKU-PAY-LINE", "name": "車 SKU-PAY-LINE", "quantity": 1, "discountAmount": 360},
        ],
        "totalQuantity": 1,
        "totalDiscountAmount": 360,
    }

    month_cash = _monthly(client, headers, paymentMethod="cash")
    _assert_matches_points_total(month_cash)
    assert month_cash["pointsRedemption"] == cash["pointsRedemption"]
