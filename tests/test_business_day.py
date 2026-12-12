"""營業日固定台北：查詢日界用 Asia/Taipei；回應時間一律是帶時區的 UTC。"""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from src.core.timeutil import as_utc, taipei_day_range
from src.db.session import SessionFactory
from src.models.checkout import CheckoutOrder
from src.models.location import InventoryMovement
from tests.test_auth import ADMIN_EMAIL, _add_account, _add_store, _auth, _login, _select

TAIPEI = ZoneInfo("Asia/Taipei")
ORDERS = "/api/v1/checkout/orders"
LOGS = "/api/v1/inventory/logs"


def _utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def _ready(client, google_jwks):
    _add_account(ADMIN_EMAIL)
    _add_store("奇可門市")
    login = _login(client, google_jwks)
    _select(client, login["token"], "奇可門市")
    return _auth(login["token"])


def _product(client, headers, sku="SKU-TZ", barcode="4710000000123"):
    response = client.post(
        "/api/v1/products",
        json={"sku": sku, "barcode": barcode, "brand": "Brand", "name": "時區車", "listPrice": 100},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _sell(client, headers, product_id):
    response = client.post(
        ORDERS,
        json={
            "items": [{"productId": product_id, "quantity": 1}],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金", "amount": 100}],
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["order"]


def _set_order_time(order_id, when):
    db = SessionFactory()
    try:
        order = db.get(CheckoutOrder, order_id)
        order.created_at = when
        # 正常資料的 business_date 就是 created_at 的台北日期。
        order.business_date = as_utc(when).astimezone(TAIPEI).date()
        db.commit()
    finally:
        db.close()


def _is_utc_z(value: str) -> bool:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value.endswith("Z") and parsed.utcoffset().total_seconds() == 0


def test_taipei_day_range_and_as_utc():
    start, end = taipei_day_range(date(2026, 12, 1))
    assert start == _utc(2026, 11, 30, 16, 0)
    assert end == _utc(2026, 12, 1, 16, 0)
    start, end = taipei_day_range(date(2026, 11, 25), date(2026, 12, 1))
    assert (start, end) == (_utc(2026, 11, 24, 16, 0), _utc(2026, 12, 1, 16, 0))
    assert as_utc(datetime(2026, 12, 1, 8, 0)) == _utc(2026, 12, 1, 8, 0)
    assert as_utc(datetime.fromisoformat("2026-12-01T08:00:00+08:00")) == _utc(2026, 12, 1, 0, 0)


def test_business_date_uses_taipei_day_boundaries(client, google_jwks):
    headers = _ready(client, google_jwks)
    product_id = _product(client, headers)
    times = {
        "prev_last": _utc(2026, 11, 30, 15, 59, 59),  # 台北 11/30 23:59:59
        "first": _utc(2026, 11, 30, 16, 0, 0),  # 台北 12/01 00:00:00
        "last": _utc(2026, 12, 1, 15, 59, 59),  # 台北 12/01 23:59:59
        "next_first": _utc(2026, 12, 1, 16, 0, 0),  # 台北 12/02 00:00:00
    }
    ids = {}
    for key, when in times.items():
        order = _sell(client, headers, product_id)
        _set_order_time(order["id"], when)
        ids[key] = order["id"]

    def found(**params):
        response = client.get(ORDERS, params={"pageSize": 100, **params}, headers=headers)
        assert response.status_code == 200, response.text
        return {row["id"] for row in response.json()["items"]}

    assert found(businessDate="2026-12-01") == {ids["first"], ids["last"]}
    assert found(businessDate="2026-11-30") == {ids["prev_last"]}
    assert found(businessDate="2026-12-02") == {ids["next_first"]}
    # 辦理日（createdAt 的台北日期）也用台北日界。
    assert found(processedDate="2026-12-01") == {ids["first"], ids["last"]}
    assert found(processedDate="2026-11-30") == {ids["prev_last"]}
    assert found(processedMonth="2026-12") == {ids["first"], ids["last"], ids["next_first"]}
    # 舊的 startDate/endDate 仍可用，帶 +08:00 會先換成 UTC 再比。
    assert found(startDate="2026-12-01T00:00:00+08:00", endDate="2026-12-02T00:00:00+08:00") == {
        ids["first"],
        ids["last"],
    }
    # 沒帶時區的值視為 UTC。
    assert found(startDate="2026-11-30T16:00:00", endDate="2026-12-01T16:00:00") == {ids["first"], ids["last"]}
    # 與 startDate/endDate 同時給時取交集。
    assert found(businessDate="2026-12-01", endDate="2026-12-01T00:00:00Z") == {ids["first"]}
    bad = client.get(ORDERS, params={"businessDate": "2026-13-01"}, headers=headers)
    assert bad.status_code == 422


def test_order_datetimes_are_utc_z(client, google_jwks):
    headers = _ready(client, google_jwks)
    product_id = _product(client, headers)
    order = _sell(client, headers, product_id)
    assert _is_utc_z(order["createdAt"])
    assert _is_utc_z(order["updatedAt"])

    edited = client.patch(
        f"{ORDERS}/{order['id']}/payments",
        json={"payments": [{"type": "line_pay"}]},
        headers=headers,
    )
    assert edited.status_code == 200, edited.text
    body = edited.json()
    assert _is_utc_z(body["updatedAt"])
    assert _is_utc_z(body["paymentChanges"][0]["changedAt"])

    listed = client.get(ORDERS, headers=headers).json()["items"][0]
    assert _is_utc_z(listed["createdAt"])
    assert _is_utc_z(client.get("/api/v1/auth/me", headers=headers).json()["expiresAt"])
    product = client.get(f"/api/v1/products/{product_id}", headers=headers).json()
    assert _is_utc_z(product["createdAt"]) and _is_utc_z(product["updatedAt"])
    logs = client.get(LOGS, headers=headers).json()
    assert logs["items"] and all(_is_utc_z(row["createdAt"]) for row in logs["items"])


def test_checkout_reads_clock_once(client, google_jwks, monkeypatch):
    headers = _ready(client, google_jwks)
    product_id = _product(client, headers)
    fixed = _utc(2026, 11, 30, 16, 30, 5)  # 台北 2026-12-01 00:30:05
    monkeypatch.setattr("src.services.checkout_service.utc_now", lambda: fixed)
    order = _sell(client, headers, product_id)
    assert order["orderNumber"] == "SO-20261201-003005-0001"
    assert order["createdAt"] == "2026-11-30T16:30:05Z"
    db = SessionFactory()
    try:
        row = db.get(CheckoutOrder, order["id"])
        assert row.business_date == date(2026, 12, 1)
        assert as_utc(row.created_at) == fixed
    finally:
        db.close()


def test_inventory_logs_business_date_range(client, google_jwks):
    headers = _ready(client, google_jwks)
    product_id = _product(client, headers)
    location_id = client.get("/api/v1/inventory/locations", headers=headers).json()[0]["id"]
    receipts = []
    for when in (
        _utc(2026, 11, 24, 15, 59),  # 台北 11/24 23:59
        _utc(2026, 11, 24, 16, 0),  # 台北 11/25 00:00
        _utc(2026, 12, 1, 15, 59),  # 台北 12/01 23:59
        _utc(2026, 12, 1, 16, 0),  # 台北 12/02 00:00
    ):
        created = client.post(
            "/api/v1/inventory/receipts",
            json={"locationId": location_id, "items": [{"productId": product_id, "quantity": 1}]},
            headers=headers,
        )
        assert created.status_code == 201, created.text
        rcv_id = created.json()["id"]
        db = SessionFactory()
        try:
            for row in db.query(InventoryMovement).filter(InventoryMovement.source_id == rcv_id).all():
                row.created_at = when
            db.commit()
        finally:
            db.close()
        receipts.append(rcv_id)

    def found(**params):
        response = client.get(LOGS, params={"pageSize": 100, **params}, headers=headers)
        assert response.status_code == 200, response.text
        return {row["id"] for row in response.json()["items"]}

    assert found(startBusinessDate="2026-11-25", endBusinessDate="2026-12-01") == {receipts[1], receipts[2]}
    assert found(startBusinessDate="2026-12-01", endBusinessDate="2026-12-01") == {receipts[2]}
    assert found(startBusinessDate="2026-12-02") == {receipts[3]}
    assert found(endBusinessDate="2026-11-24") == {receipts[0]}
