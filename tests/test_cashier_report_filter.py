"""收銀員篩選：跟門市一樣整筆訂單一起留，日報、月報、訂單列表與匯出都用同一個 cashierId。"""

from tests.test_auth import ADMIN_EMAIL, STAFF_EMAIL, _add_account, _add_store, _auth, _login, _select
from tests.test_daily_report import DAY, _checkout, _place_on_day, _product


def test_cashier_filter_limits_orders_daily_and_monthly_reports(client, google_jwks):
    admin_id = _add_account(ADMIN_EMAIL, "admin", "管理員甲")
    staff_id = _add_account(STAFF_EMAIL, "staff", "")
    _add_store("奇可門市")
    admin = _login(client, google_jwks, ADMIN_EMAIL)
    staff = _login(client, google_jwks, STAFF_EMAIL, sub="staff-sub")
    _select(client, admin["token"], "奇可門市")
    _select(client, staff["token"], "奇可門市")
    admin_headers = _auth(admin["token"])
    staff_headers = _auth(staff["token"])

    product = _product(client, admin_headers, "SKU-CASHIER", 100)
    sale = _checkout(client, admin_headers, {
        "items": [{"productId": product, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 100}],
    })
    refund = _checkout(client, staff_headers, {
        "items": [{
            "productId": product,
            "quantity": -1,
            "originalOrderId": sale["id"],
            "originalOrderItemId": sale["items"][0]["id"],
        }],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -100}],
    })
    _place_on_day(sale["id"], DAY, hour=10)
    _place_on_day(refund["id"], DAY, hour=11)

    choices = client.get("/api/v1/auth/cashiers", headers=staff_headers)
    assert choices.status_code == 200, choices.text
    assert choices.json() == [
        {"id": admin_id, "email": ADMIN_EMAIL, "name": "管理員甲"},
        {"id": staff_id, "email": STAFF_EMAIL, "name": None},
    ]

    day = "2026-06-13"
    month = "2026-06"
    everyone = client.get("/api/v1/checkout/orders", params={"businessDate": day}, headers=admin_headers)
    assert everyone.status_code == 200, everyone.text
    assert everyone.json()["total"] == 2

    staff_orders = client.get(
        "/api/v1/checkout/orders",
        params={"businessDate": day, "cashierId": staff_id},
        headers=admin_headers,
    )
    assert staff_orders.status_code == 200, staff_orders.text
    assert staff_orders.json()["total"] == 1
    assert staff_orders.json()["items"][0]["id"] == refund["id"]
    assert staff_orders.json()["items"][0]["cashierId"] == staff_id

    admin_day = client.get(
        "/api/v1/checkout/reports/daily",
        params={"businessDate": day, "cashierId": admin_id},
        headers=admin_headers,
    )
    assert admin_day.status_code == 200, admin_day.text
    assert admin_day.json()["totalOrdersCount"] == 1
    assert admin_day.json()["totalRevenue"] == 100
    assert admin_day.json()["totalReturnedQuantity"] == 0

    staff_day = client.get(
        "/api/v1/checkout/reports/daily",
        params={"businessDate": day, "cashierId": staff_id},
        headers=admin_headers,
    )
    assert staff_day.status_code == 200, staff_day.text
    assert staff_day.json()["totalOrdersCount"] == 1
    assert staff_day.json()["totalRevenue"] == -100
    assert staff_day.json()["totalReturnedQuantity"] == 1
    assert staff_day.json()["totalCashAmount"] == -100

    staff_month = client.get(
        "/api/v1/checkout/reports/monthly",
        params={"month": month, "cashierId": staff_id},
        headers=admin_headers,
    )
    assert staff_month.status_code == 200, staff_month.text
    assert staff_month.json()["month"] == month
    assert staff_month.json()["totalOrdersCount"] == 1
    assert staff_month.json()["totalReturnedQuantity"] == 1

    missing = client.get(
        "/api/v1/checkout/reports/daily",
        params={"businessDate": day, "cashierId": "acct-missing"},
        headers=admin_headers,
    )
    assert missing.status_code == 404
    assert missing.json()["code"] == "CASHIER_NOT_FOUND"

    exported = client.get(
        "/api/v1/checkout/orders/export",
        params={"businessDate": day, "cashierId": admin_id},
        headers=admin_headers,
    )
    assert exported.status_code == 200, exported.text
    body = exported.content.decode("utf-8-sig")
    assert sale["orderNumber"] in body
    assert refund["orderNumber"] not in body
