"""日報與月報的 pointsRedemption：兌換與退貨分開列，不互相抵銷。"""

from datetime import date, datetime, timezone

from src.db.session import SessionFactory
from src.models.checkout import CheckoutOrder

from tests.test_auth import _add_store, _select
from tests.test_daily_report import DAY, OTHER_DAY, TAIPEI, _checkout, _place_on_day, _product, _ready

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


def _item(product_id: str, sku: str, *, quantity: int, discount: int, is_return: bool) -> dict:
    return {
        "productId": product_id,
        "sku": sku,
        "name": f"車 {sku}",
        "isReturn": is_return,
        "quantity": quantity,
        "discountAmount": discount,
    }


def _expected(items: list[dict]) -> dict:
    redeemed = [item for item in items if not item["isReturn"]]
    returned = [item for item in items if item["isReturn"]]
    redeemed_quantity = sum(item["quantity"] for item in redeemed)
    redeemed_discount = sum(item["discountAmount"] for item in redeemed)
    returned_quantity = sum(item["quantity"] for item in returned)
    returned_discount = sum(item["discountAmount"] for item in returned)
    return {
        "items": items,
        "redeemedQuantity": redeemed_quantity,
        "redeemedDiscountAmount": redeemed_discount,
        "returnedQuantity": returned_quantity,
        "returnedDiscountAmount": returned_discount,
        "totalQuantity": redeemed_quantity + returned_quantity,
        "totalDiscountAmount": redeemed_discount + returned_discount,
    }


def _assert_matches_points_total(body: dict) -> None:
    redemption = body["pointsRedemption"]
    assert redemption == _expected(redemption["items"])
    assert redemption["totalDiscountAmount"] == body["totalPointsDiscountAmount"]
    assert redemption["returnedQuantity"] <= 0
    assert redemption["returnedDiscountAmount"] <= 0


def _process_on(order_id: str, day: date, hour: int = 10) -> None:
    """只改辦理時間（createdAt），不動歸屬營業日，模擬隔天或隔月才辦退貨。"""
    created = datetime(day.year, day.month, day.day, hour, 0, tzinfo=TAIPEI).astimezone(timezone.utc)
    with SessionFactory() as db:
        order = db.get(CheckoutOrder, order_id)
        order.created_at = created
        order.updated_at = created
        db.commit()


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
        assert body["pointsRedemption"] == _expected([])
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
        _item(priced, "SKU-PTS-A", quantity=2, discount=720, is_return=False),
        _item(cheap, "SKU-PTS-B", quantity=2, discount=400, is_return=False),
        _item(cut_again, "SKU-PTS-C", quantity=1, discount=360, is_return=False),
    ]
    assert body["pointsRedemption"]["returnedQuantity"] == 0
    assert body["pointsRedemption"]["returnedDiscountAmount"] == 0

    store = _daily(client, headers, DAY, storeName=STORE)
    _assert_matches_points_total(store)
    assert store["pointsRedemption"]["items"] == [
        _item(priced, "SKU-PTS-A", quantity=2, discount=720, is_return=False),
        _item(cheap, "SKU-PTS-B", quantity=1, discount=200, is_return=False),
        _item(cut_again, "SKU-PTS-C", quantity=1, discount=360, is_return=False),
    ]
    other = _daily(client, headers, OTHER_DAY, storeName=STORE)
    assert other["pointsRedemption"]["items"] == [
        _item(priced, "SKU-PTS-A", quantity=1, discount=360, is_return=False),
    ]


def test_returns_follow_the_original_day_and_store_and_keep_full_offsets(client, google_jwks):
    headers, token = _ready(client, google_jwks)
    priced = _product(client, headers, "SKU-RET-A", 500)
    wiped = _product(client, headers, "SKU-RET-B", 500)
    later = _product(client, headers, "SKU-RET-C", 300)

    sale = _checkout(client, headers, {
        "items": [{"productId": priced, "quantity": 2, "unitPrice": 140, "pointsDiscountApplied": True}],
        "payments": _cash(280),
    })
    gone = _checkout(client, headers, {
        "items": [{"productId": wiped, "quantity": 1, "unitPrice": 140, "pointsDiscountApplied": True}],
        "payments": _cash(140),
    })
    kept = _checkout(client, headers, {
        "items": [{"productId": later, "quantity": 1, "unitPrice": 0, "pointsDiscountApplied": True}],
        "payments": _cash(0),
    })
    may = _checkout(client, headers, {
        "items": [{"productId": later, "quantity": 1, "unitPrice": 0, "pointsDiscountApplied": True}],
        "payments": _cash(0),
    })
    # 退貨歸屬原單營業日，所以先把原單放到它的營業日，再辦退貨。
    _place_on_day(sale["id"], DAY)
    _place_on_day(gone["id"], DAY)
    _place_on_day(kept["id"], NEXT_DAY)
    _place_on_day(may["id"], date(2026, 5, 31))

    same_day_return = _return_one(client, headers, sale, -140)
    gone_return = _return_one(client, headers, gone, -140)
    _add_store(OTHER_STORE)
    _select(client, token, OTHER_STORE)
    next_day_return = _return_one(client, headers, sale, -140)
    _select(client, token, STORE)
    _place_on_day(same_day_return["id"], DAY)
    _place_on_day(gone_return["id"], DAY)
    # 隔天在別門市辦理，歸屬仍是原單的營業日與門市。
    _process_on(next_day_return["id"], NEXT_DAY)

    day = _daily(client, headers, DAY)
    _assert_matches_points_total(day)
    # 同一商品的兌換與退貨各列一筆，整筆退光也不抵銷掉。隔天在別門市辦的退貨算回原單這天。
    assert day["pointsRedemption"] == _expected([
        _item(priced, "SKU-RET-A", quantity=2, discount=720, is_return=False),
        _item(priced, "SKU-RET-A", quantity=-2, discount=-720, is_return=True),
        _item(wiped, "SKU-RET-B", quantity=1, discount=360, is_return=False),
        _item(wiped, "SKU-RET-B", quantity=-1, discount=-360, is_return=True),
    ])
    store_day = _daily(client, headers, DAY, storeName=STORE)
    assert store_day["pointsRedemption"] == day["pointsRedemption"]
    assert _daily(client, headers, DAY, storeName=OTHER_STORE)["pointsRedemption"] == _expected([])

    nxt = _daily(client, headers, NEXT_DAY)
    _assert_matches_points_total(nxt)
    assert nxt["pointsRedemption"] == _expected([
        _item(later, "SKU-RET-C", quantity=1, discount=300, is_return=False),
    ])
    assert _daily(client, headers, NEXT_DAY, storeName=STORE)["pointsRedemption"] == nxt["pointsRedemption"]
    assert _daily(client, headers, NEXT_DAY, storeName=OTHER_STORE)["pointsRedemption"] == _expected([])

    month = _monthly(client, headers)
    _assert_matches_points_total(month)
    # 6 月內 A 賣 2 退 2、B 賣 1 退 1，兩邊都保留；5/31 的 C 不算進 6 月。
    assert month["pointsRedemption"] == _expected([
        _item(priced, "SKU-RET-A", quantity=2, discount=720, is_return=False),
        _item(priced, "SKU-RET-A", quantity=-2, discount=-720, is_return=True),
        _item(wiped, "SKU-RET-B", quantity=1, discount=360, is_return=False),
        _item(wiped, "SKU-RET-B", quantity=-1, discount=-360, is_return=True),
        _item(later, "SKU-RET-C", quantity=1, discount=300, is_return=False),
    ])
    daily_qty = daily_discount = 0
    daily_redeemed_qty = daily_returned_qty = 0
    daily_redeemed_discount = daily_returned_discount = 0
    for offset in range(1, 31):
        one = _daily(client, headers, date(2026, 6, offset))
        _assert_matches_points_total(one)
        block = one["pointsRedemption"]
        daily_qty += block["totalQuantity"]
        daily_discount += block["totalDiscountAmount"]
        daily_redeemed_qty += block["redeemedQuantity"]
        daily_returned_qty += block["returnedQuantity"]
        daily_redeemed_discount += block["redeemedDiscountAmount"]
        daily_returned_discount += block["returnedDiscountAmount"]
    assert (daily_qty, daily_discount) == (1, 300)
    month_block = month["pointsRedemption"]
    assert month_block["redeemedQuantity"] == daily_redeemed_qty == 4
    assert month_block["returnedQuantity"] == daily_returned_qty == -3
    assert month_block["redeemedDiscountAmount"] == daily_redeemed_discount == 1380
    assert month_block["returnedDiscountAmount"] == daily_returned_discount == -1080

    may_body = _monthly(client, headers, "2026-05")
    assert may_body["pointsRedemption"]["items"] == [
        _item(later, "SKU-RET-C", quantity=1, discount=300, is_return=False),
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

    assert everything["pointsRedemption"] == _expected([
        _item(cash_product, "SKU-PAY-CASH", quantity=2, discount=720, is_return=False),
        _item(cash_product, "SKU-PAY-CASH", quantity=-1, discount=-360, is_return=True),
        _item(line_product, "SKU-PAY-LINE", quantity=1, discount=360, is_return=False),
    ])
    assert cash["pointsRedemption"] == _expected([
        _item(cash_product, "SKU-PAY-CASH", quantity=2, discount=720, is_return=False),
        _item(cash_product, "SKU-PAY-CASH", quantity=-1, discount=-360, is_return=True),
    ])
    assert line["pointsRedemption"] == _expected([
        _item(line_product, "SKU-PAY-LINE", quantity=1, discount=360, is_return=False),
    ])

    month_cash = _monthly(client, headers, paymentMethod="cash")
    _assert_matches_points_total(month_cash)
    assert month_cash["pointsRedemption"] == cash["pointsRedemption"]


def test_month_lists_a_later_return_separately_from_the_redemption(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    product = _product(client, headers, "SKU-DEC", 500)
    same_day = _product(client, headers, "SKU-DEC-SAME", 500)
    sale = _checkout(client, headers, {
        "items": [{"productId": product, "quantity": 2, "unitPrice": 140, "pointsDiscountApplied": True}],
        "payments": _cash(280),
    })
    same_sale = _checkout(client, headers, {
        "items": [{"productId": same_day, "quantity": 1, "unitPrice": 140, "pointsDiscountApplied": True}],
        "payments": _cash(140),
    })
    sale_day = date(2026, 12, 3)
    return_day = date(2026, 12, 7)
    _place_on_day(sale["id"], sale_day)
    _place_on_day(same_sale["id"], sale_day)

    partial = _return_one(client, headers, sale, -140)
    same_return = _return_one(client, headers, same_sale, -140)
    _place_on_day(same_return["id"], sale_day)
    # 12/7 才辦的退貨，歸屬原單的 12/3。
    _process_on(partial["id"], return_day)

    opened = _daily(client, headers, sale_day)
    _assert_matches_points_total(opened)
    assert opened["pointsRedemption"] == _expected([
        _item(product, "SKU-DEC", quantity=2, discount=720, is_return=False),
        _item(product, "SKU-DEC", quantity=-1, discount=-360, is_return=True),
        _item(same_day, "SKU-DEC-SAME", quantity=1, discount=360, is_return=False),
        _item(same_day, "SKU-DEC-SAME", quantity=-1, discount=-360, is_return=True),
    ])

    later = _daily(client, headers, return_day)
    _assert_matches_points_total(later)
    assert later["pointsRedemption"] == _expected([])
    # 跨日退款區塊照舊列出這張退貨單，點數兌換區塊不重複列。
    assert later["crossPeriodRefunds"]["count"] == 1

    month = _monthly(client, headers, "2026-12")
    _assert_matches_points_total(month)
    assert month["pointsRedemption"] == _expected([
        _item(product, "SKU-DEC", quantity=2, discount=720, is_return=False),
        _item(product, "SKU-DEC", quantity=-1, discount=-360, is_return=True),
        _item(same_day, "SKU-DEC-SAME", quantity=1, discount=360, is_return=False),
        _item(same_day, "SKU-DEC-SAME", quantity=-1, discount=-360, is_return=True),
    ])
    assert month["pointsRedemption"]["redeemedQuantity"] == 3
    assert month["pointsRedemption"]["redeemedDiscountAmount"] == 1080
    assert month["pointsRedemption"]["returnedQuantity"] == -2
    assert month["pointsRedemption"]["returnedDiscountAmount"] == -720
    assert month["pointsRedemption"]["totalQuantity"] == 1
    assert month["pointsRedemption"]["totalDiscountAmount"] == 360
    assert month["crossPeriodRefunds"]["count"] == 0


def test_cross_month_points_return_hits_the_original_month(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    product = _product(client, headers, "SKU-XMONTH", 500)
    sale = _checkout(client, headers, {
        "items": [{"productId": product, "quantity": 2, "unitPrice": 140, "pointsDiscountApplied": True}],
        "payments": _cash(280),
    })
    sale_day = date(2026, 5, 30)
    _place_on_day(sale["id"], sale_day)
    refund = _return_one(client, headers, sale, -140)
    _process_on(refund["id"], date(2026, 6, 2))

    may = _monthly(client, headers, "2026-05")
    _assert_matches_points_total(may)
    assert may["pointsRedemption"] == _expected([
        _item(product, "SKU-XMONTH", quantity=2, discount=720, is_return=False),
        _item(product, "SKU-XMONTH", quantity=-1, discount=-360, is_return=True),
    ])
    assert may["crossPeriodRefunds"]["count"] == 0

    june = _monthly(client, headers, "2026-06")
    _assert_matches_points_total(june)
    assert june["pointsRedemption"] == _expected([])
    # 跨月退款區塊照舊列出這張退貨單。
    assert june["crossPeriodRefunds"]["count"] == 1
    assert _daily(client, headers, date(2026, 6, 2))["pointsRedemption"] == _expected([])


def test_exchange_return_line_is_not_listed_as_a_points_return(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    redeemed = _product(client, headers, "SKU-EXC-A", 500)
    other = _product(client, headers, "SKU-EXC-B", 500)
    sale = _checkout(client, headers, {
        "items": [{"productId": redeemed, "quantity": 1, "unitPrice": 140, "pointsDiscountApplied": True}],
        "payments": _cash(140),
    })
    _place_on_day(sale["id"], DAY)
    line = sale["items"][0]
    exchange = _checkout(client, headers, {
        "items": [
            {
                "productId": redeemed,
                "quantity": -1,
                "originalOrderId": sale["id"],
                "originalOrderItemId": line["id"],
            },
            {"productId": other, "quantity": 1},
        ],
        "payments": _cash(360),
    })
    _place_on_day(exchange["id"], DAY)

    body = _daily(client, headers, DAY)
    _assert_matches_points_total(body)
    # 換貨單裡的負數量列不算退貨，跟主報表的點數折抵一致。
    assert body["pointsRedemption"] == _expected([
        _item(redeemed, "SKU-EXC-A", quantity=1, discount=360, is_return=False),
    ])
    assert body["totalPointsDiscountAmount"] == 360
