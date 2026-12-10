"""日報與月報的門市、付款方式、收銀員可以各選多個。同一種篩選是 OR，三種之間是 AND。"""

from tests.test_auth import ADMIN_EMAIL, STAFF_EMAIL, _add_account, _add_store, _auth, _login, _select
from tests.test_daily_report import DAY, _checkout, _place_on_day, _product


def test_report_filters_accept_several_values_or_none(client, google_jwks):
    admin_id = _add_account(ADMIN_EMAIL, "admin", "管理員甲")
    staff_id = _add_account(STAFF_EMAIL, "staff", "店員乙")
    _add_store("奇可門市")
    _add_store("台南快閃店")
    admin = _login(client, google_jwks, ADMIN_EMAIL)
    staff = _login(client, google_jwks, STAFF_EMAIL, sub="staff-sub")
    _select(client, admin["token"], "奇可門市")
    _select(client, staff["token"], "台南快閃店")
    admin_headers = _auth(admin["token"])
    staff_headers = _auth(staff["token"])

    product = _product(client, admin_headers, "SKU-MULTI", 100)
    cash_sale = _checkout(client, admin_headers, {
        "items": [{"productId": product, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 100}],
    })
    card_sale = _checkout(client, staff_headers, {
        "items": [{"productId": product, "quantity": 1}],
        "payments": [{"type": "line_pay", "name": "LINE Pay", "amount": 100}],
    })
    _place_on_day(cash_sale["id"], DAY, hour=10)
    _place_on_day(card_sale["id"], DAY, hour=11)

    day = "2026-06-13"
    both_stores = client.get(
        "/api/v1/checkout/orders",
        params={"businessDate": day, "storeName": ["奇可門市", "台南快閃店"]},
        headers=admin_headers,
    )
    assert both_stores.status_code == 200, both_stores.text
    assert both_stores.json()["total"] == 2

    one_store = client.get(
        "/api/v1/checkout/orders",
        params={"businessDate": day, "storeName": "奇可門市"},
        headers=admin_headers,
    )
    assert one_store.status_code == 200, one_store.text
    assert one_store.json()["total"] == 1
    assert one_store.json()["items"][0]["id"] == cash_sale["id"]

    no_store = client.get(
        "/api/v1/checkout/reports/daily",
        params={"businessDate": day, "storeName": "__none__"},
        headers=admin_headers,
    )
    assert no_store.status_code == 200, no_store.text
    assert no_store.json()["totalOrdersCount"] == 0
    assert no_store.json()["storeLabel"] == "無門市"

    labeled = client.get(
        "/api/v1/checkout/reports/daily",
        params={"businessDate": day, "storeName": ["台南快閃店", "奇可門市"]},
        headers=admin_headers,
    )
    assert labeled.status_code == 200, labeled.text
    assert labeled.json()["storeLabel"] == "台南快閃店、奇可門市"
    assert labeled.json()["totalOrdersCount"] == 2

    both_pays = client.get(
        "/api/v1/checkout/reports/daily",
        params={"businessDate": day, "paymentMethod": ["cash", "line_pay"]},
        headers=admin_headers,
    )
    assert both_pays.status_code == 200, both_pays.text
    assert both_pays.json()["totalOrdersCount"] == 2
    assert both_pays.json()["totalRevenue"] == 200

    cash_only = client.get(
        "/api/v1/checkout/reports/monthly",
        params={"month": "2026-06", "paymentMethod": "cash"},
        headers=admin_headers,
    )
    assert cash_only.status_code == 200, cash_only.text
    assert cash_only.json()["totalOrdersCount"] == 1
    assert cash_only.json()["totalRevenue"] == 100

    no_pay = client.get(
        "/api/v1/checkout/reports/daily",
        params={"businessDate": day, "paymentMethod": "__none__"},
        headers=admin_headers,
    )
    assert no_pay.status_code == 200, no_pay.text
    assert no_pay.json()["totalOrdersCount"] == 0
    assert no_pay.json()["totalCashAmount"] == 0
    assert no_pay.json()["totalReturnedQuantity"] == 0

    both_cashiers = client.get(
        "/api/v1/checkout/orders",
        params={"businessDate": day, "cashierId": [admin_id, staff_id]},
        headers=admin_headers,
    )
    assert both_cashiers.status_code == 200, both_cashiers.text
    assert both_cashiers.json()["total"] == 2

    crossed = client.get(
        "/api/v1/checkout/orders",
        params={"businessDate": day, "storeName": "奇可門市", "cashierId": staff_id},
        headers=admin_headers,
    )
    assert crossed.status_code == 200, crossed.text
    assert crossed.json()["total"] == 0

    matched = client.get(
        "/api/v1/checkout/orders",
        params={"businessDate": day, "storeName": "台南快閃店", "cashierId": staff_id, "paymentMethod": "line_pay"},
        headers=admin_headers,
    )
    assert matched.status_code == 200, matched.text
    assert matched.json()["total"] == 1
    assert matched.json()["items"][0]["id"] == card_sale["id"]

    missing_store = client.get(
        "/api/v1/checkout/orders",
        params={"businessDate": day, "storeName": ["奇可門市", "不存在門市"]},
        headers=admin_headers,
    )
    assert missing_store.status_code == 404
    assert missing_store.json()["code"] == "STORE_NOT_FOUND"

    bad_pay = client.get(
        "/api/v1/checkout/reports/daily",
        params={"businessDate": day, "paymentMethod": "gift_card"},
        headers=admin_headers,
    )
    assert bad_pay.status_code == 422
    assert bad_pay.json()["code"] == "INVALID_PAYMENT"
