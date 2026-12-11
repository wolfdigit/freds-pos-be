"""PATCH /checkout/orders/{orderId}/payments：事後更改付款方式。"""
from datetime import datetime
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from sqlalchemy import select

from src.db.session import SessionFactory
from src.models.checkout import CheckoutPayment, CheckoutPaymentChange
from tests.test_auth import (
    ADMIN_EMAIL,
    STAFF_EMAIL,
    _add_account,
    _add_store,
    _auth,
    _login,
    _select,
)
from tests.test_inventory import _product

MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "alembic/versions/2026_11_30_1500-b7e4d2a91c35_checkout_payment_change.py"
)


def _ready(client, google_jwks):
    _add_account(ADMIN_EMAIL, "admin", "管理員甲")
    _add_account(STAFF_EMAIL, "staff", "店員乙")
    _add_store("奇可門市")
    _add_store("台南門市")
    admin = _login(client, google_jwks)
    _select(client, admin["token"], "奇可門市")
    product_id = _product(client, admin["token"], "SKU-EDIT")
    return _auth(admin["token"]), product_id


def _staff(client, google_jwks, store: str) -> dict:
    login = _login(client, google_jwks, STAFF_EMAIL)
    _select(client, login["token"], store)
    return _auth(login["token"])


def _sale(client, headers, product_id, payments=None, quantity=1) -> dict:
    payments = payments or [{"type": "cash", "name": "現金", "amount": 100 * quantity}]
    response = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [{"productId": product_id, "quantity": quantity}],
            "shippingFee": 0,
            "payments": payments,
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["order"]


def _patch(client, headers, order_id, types, reason=None):
    body = {"payments": [{"type": t} for t in types]}
    if reason is not None:
        body["reason"] = reason
    return client.patch(f"/api/v1/checkout/orders/{order_id}/payments", json=body, headers=headers)


def test_change_cash_to_card_records_history(client, google_jwks):
    headers, product_id = _ready(client, google_jwks)
    order = _sale(
        client,
        headers,
        product_id,
        [{"type": "cash", "name": "現金", "amount": 100, "tenderedCash": 500, "changeAmount": 400}],
    )

    response = _patch(client, headers, order["id"], ["credit_card_physical"], "  客人改刷卡 ")
    assert response.status_code == 200, response.text
    body = response.json()
    payment = body["payments"][0]
    assert payment == {
        "type": "credit_card_physical",
        "name": "信用卡付款",
        "amount": 100,
        "transactionRef": None,
    }
    assert body["totalAmount"] == 100
    assert body["updatedBy"] == "管理員甲"

    changes = body["paymentChanges"]
    assert len(changes) == 1
    change = changes[0]
    assert change["changedBy"] == "管理員甲"
    assert change["storeName"] == "奇可門市"
    assert change["reason"] == "客人改刷卡"
    assert change["before"] == [{"lineNo": 1, "type": "cash", "name": "現金", "amount": 100}]
    assert change["after"] == [
        {"lineNo": 1, "type": "credit_card_physical", "name": "信用卡付款", "amount": 100}
    ]
    changed_at = change["changedAt"].replace("Z", "+00:00")
    assert datetime.fromisoformat(changed_at).tzinfo is not None

    fetched = client.get(f"/api/v1/checkout/orders/{order['id']}", headers=headers).json()
    assert fetched["paymentChanges"] == changes
    listed = client.get("/api/v1/checkout/orders", headers=headers).json()["items"]
    assert listed[0]["paymentChanges"] == changes


def test_reason_is_optional_and_blank_reason_is_null(client, google_jwks):
    headers, product_id = _ready(client, google_jwks)
    order = _sale(client, headers, product_id)
    first = _patch(client, headers, order["id"], ["line_pay"])
    assert first.status_code == 200, first.text
    second = _patch(client, headers, order["id"], ["cod"], "   ")
    assert second.status_code == 200, second.text
    changes = second.json()["paymentChanges"]
    assert [c["reason"] for c in changes] == [None, None]
    assert changes[1]["before"][0]["type"] == "line_pay"
    assert changes[1]["after"][0] == {"lineNo": 1, "type": "cod", "name": "貨到付款", "amount": 100}


def test_noop_writes_nothing(client, google_jwks):
    headers, product_id = _ready(client, google_jwks)
    order = _sale(client, headers, product_id)
    response = _patch(client, headers, order["id"], ["cash"], "沒改")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["paymentChanges"] == []
    assert body["updatedAt"] == order["updatedAt"]
    db = SessionFactory()
    try:
        assert db.scalars(select(CheckoutPaymentChange)).all() == []
    finally:
        db.close()


def test_line_count_must_match_and_types_validated(client, google_jwks):
    headers, product_id = _ready(client, google_jwks)
    order = _sale(
        client,
        headers,
        product_id,
        [
            {"type": "cash", "name": "現金", "amount": 60},
            {"type": "line_pay", "name": "LINE Pay", "amount": 40},
        ],
    )
    wrong_count = _patch(client, headers, order["id"], ["cash"])
    assert wrong_count.status_code == 422
    assert wrong_count.json()["code"] == "INVALID_PAYMENT"
    bad_type = _patch(client, headers, order["id"], ["cash", "paypal"])
    assert bad_type.status_code == 422

    split = _patch(client, headers, order["id"], ["cash", "bank_transfer_ubot"])
    assert split.status_code == 200, split.text
    payments = split.json()["payments"]
    assert [(p["type"], p["name"], p["amount"]) for p in payments] == [
        ("cash", "現金", 60),
        ("bank_transfer_ubot", "聯邦轉帳", 40),
    ]


def test_unknown_order_is_404(client, google_jwks):
    headers, _product_id = _ready(client, google_jwks)
    response = _patch(client, headers, "ord-missing", ["cash"])
    assert response.status_code == 404
    assert response.json()["code"] == "ORDER_NOT_FOUND"


def test_staff_only_edits_login_store_orders(client, google_jwks):
    headers, product_id = _ready(client, google_jwks)
    order = _sale(client, headers, product_id)  # 奇可門市

    other_store_staff = _staff(client, google_jwks, "台南門市")
    forbidden = _patch(client, other_store_staff, order["id"], ["line_pay"])
    assert forbidden.status_code == 403
    assert forbidden.json()["code"] == "PAYMENT_EDIT_FORBIDDEN"

    same_store_staff = _staff(client, google_jwks, "奇可門市")
    allowed = _patch(client, same_store_staff, order["id"], ["line_pay"])
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["paymentChanges"][0]["changedBy"] == "店員乙"


def test_admin_edits_any_store_even_without_selected_store(client, google_jwks):
    headers, product_id = _ready(client, google_jwks)
    staff = _staff(client, google_jwks, "台南門市")
    tainan_order = _sale(client, staff, product_id)
    assert tainan_order["branchId"] == "台南門市"

    admin = _login(client, google_jwks)  # 新 session，尚未選門市
    response = _patch(client, _auth(admin["token"]), tainan_order["id"], ["bank_transfer_ctbc"])
    assert response.status_code == 200, response.text
    assert response.json()["paymentChanges"][0]["storeName"] is None


def test_refund_order_and_returned_original_are_editable(client, google_jwks):
    headers, product_id = _ready(client, google_jwks)
    sale = _sale(client, headers, product_id, quantity=2)
    refund = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [{
                "productId": product_id,
                "quantity": -1,
                "originalOrderId": sale["id"],
                "originalOrderItemId": sale["items"][0]["id"],
            }],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金退款", "amount": -100}],
        },
        headers=headers,
    )
    assert refund.status_code == 201, refund.text
    refund_order = refund.json()["order"]

    edited_refund = _patch(client, headers, refund_order["id"], ["line_pay"])
    assert edited_refund.status_code == 200, edited_refund.text
    assert edited_refund.json()["payments"][0]["name"] == "LINE Pay退款"
    assert edited_refund.json()["payments"][0]["amount"] == -100

    edited_sale = _patch(client, headers, sale["id"], ["credit_card_online"])
    assert edited_sale.status_code == 200, edited_sale.text
    body = edited_sale.json()
    assert body["status"] == "partially_refunded"
    assert body["payments"][0]["name"] == "官網刷卡"


def test_zero_amount_exchange_is_editable(client, google_jwks):
    headers, product_id = _ready(client, google_jwks)
    sale = _sale(client, headers, product_id)
    exchange = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [
                {
                    "productId": product_id,
                    "quantity": -1,
                    "originalOrderId": sale["id"],
                    "originalOrderItemId": sale["items"][0]["id"],
                },
                {"productId": product_id, "quantity": 1},
            ],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金", "amount": 0}],
        },
        headers=headers,
    )
    assert exchange.status_code == 201, exchange.text
    order = exchange.json()["order"]
    assert order["totalAmount"] == 0
    response = _patch(client, headers, order["id"], ["cod"])
    assert response.status_code == 200, response.text
    assert response.json()["payments"][0] == {
        "type": "cod",
        "name": "貨到付款",
        "amount": 0,
        "transactionRef": None,
    }


def test_non_cash_to_cash_keeps_amount(client, google_jwks):
    headers, product_id = _ready(client, google_jwks)
    order = _sale(client, headers, product_id, [{"type": "line_pay", "name": "LINE Pay", "amount": 100}])
    response = _patch(client, headers, order["id"], ["cash"])
    assert response.status_code == 200, response.text
    db = SessionFactory()
    try:
        row = db.scalars(select(CheckoutPayment).where(CheckoutPayment.order_id == order["id"])).one()
        assert (row.type, row.name, row.amount) == ("cash", "現金支付", 100)
    finally:
        db.close()


def test_migration_revision_chain():
    spec = spec_from_file_location("payment_change_migration", MIGRATION_PATH)
    module = module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    assert module.revision == "b7e4d2a91c35"
    assert module.down_revision == "a4c9e2f17b30"


DROP_CASH_MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "alembic/versions/2026_12_01_0100-c9a3e5f71d24_drop_payment_tendered_and_change.py"
)


def test_drop_cash_columns_migration_chain():
    spec = spec_from_file_location("drop_cash_columns_migration", DROP_CASH_MIGRATION_PATH)
    module = module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    assert module.revision == "c9a3e5f71d24"
    assert module.down_revision == "b7e4d2a91c35"


def test_tendered_and_change_are_not_stored_or_returned(client, google_jwks):
    headers, product_id = _ready(client, google_jwks)
    # 舊客戶端若還送收現與找零，伺服器忽略，不存也不回傳。
    order = _sale(
        client,
        headers,
        product_id,
        [{"type": "cash", "name": "現金", "amount": 100, "tenderedCash": 500, "changeAmount": 400}],
    )
    assert order["payments"] == [
        {"type": "cash", "name": "現金", "amount": 100, "transactionRef": None}
    ]
    fetched = client.get(f"/api/v1/checkout/orders/{order['id']}", headers=headers).json()
    assert "tenderedCash" not in fetched["payments"][0]
    assert "changeAmount" not in fetched["payments"][0]
    assert not hasattr(CheckoutPayment, "tendered_cash")
    assert not hasattr(CheckoutPayment, "change_amount")
