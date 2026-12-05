import pytest
from sqlalchemy import text

from src.core.exceptions import BusinessException
from src.db.session import SessionFactory, engine
from src.schemas.common import BusinessErrorCode
from src.schemas.inventory import DeleteInventoryLocationRequest, UpdateInventoryLocationRequest
from src.services.inventory_service import (
    COMPANY_LOCATION_ID,
    DEFECTIVE_LOCATION_ID,
    PREORDER_LOCATION_ID,
    RETURNED_LOCATION_ID,
    InventoryService,
    ensure_locations,
)
from tests.test_auth import ADMIN_EMAIL, _add_account, _add_store, _auth, _login, _select, _stock_qty


def _sqlite_foreign_keys(enabled: bool) -> None:
    # PostgreSQL always enforces foreign keys. PRAGMA is SQLite-only.
    if engine.dialect.name != "sqlite":
        return
    db = SessionFactory()
    try:
        db.execute(text(f"PRAGMA foreign_keys={'ON' if enabled else 'OFF'}"))
    finally:
        db.close()


def _product(client, token: str, sku: str = "SKU-INV") -> str:
    response = client.post(
        "/api/v1/products",
        json={"sku": sku, "barcode": sku, "brand": "Brand", "name": "車", "listPrice": 100},
        headers=_auth(token),
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_receipt_transfer_adjust_and_store_quantity(client, google_jwks):
    _add_account(ADMIN_EMAIL)
    shelf = _add_store("奇可門市")
    login = _login(client, google_jwks)
    _select(client, login["token"], "奇可門市")
    headers = _auth(login["token"])
    product_id = _product(client, login["token"])

    locations = client.get("/api/v1/inventory/locations", headers=headers)
    assert locations.status_code == 200
    warehouse = next(row for row in locations.json() if row["name"] == "公司總倉")
    assert shelf in [row["id"] for row in locations.json()]

    receipt = client.post(
        "/api/v1/inventory/receipts",
        json={"locationId": shelf, "supplier": "甲商", "items": [{"productId": product_id, "quantity": 4}]},
        headers=headers,
    )
    assert receipt.status_code == 201, receipt.text
    assert receipt.json()["totalQuantity"] == 4
    assert _stock_qty(product_id, shelf) == 4

    listed = client.get(f"/api/v1/products/{product_id}", headers=headers)
    body = listed.json()
    assert body["loginStoreQuantity"] == 4
    assert body["totalInventory"] == 4
    shelf_row = next(row for row in body["inventories"] if row["location"] == shelf)
    assert shelf_row["quantity"] == 4
    assert body["loginStoreReturnedQuantity"] == 0

    short = client.post(
        "/api/v1/inventory/transfers",
        json={"productId": product_id, "fromLocation": shelf, "toLocation": warehouse["id"], "quantity": 9},
        headers=headers,
    )
    assert short.status_code == 409
    assert short.json()["code"] == "INSUFFICIENT_INVENTORY"

    moved = client.post(
        "/api/v1/inventory/transfers",
        json={
            "productId": product_id,
            "fromLocation": shelf,
            "toLocation": warehouse["id"],
            "quantity": 1,
        },
        headers=headers,
    )
    assert moved.status_code == 200, moved.text
    assert _stock_qty(product_id, shelf) == 3
    assert _stock_qty(product_id, warehouse["id"]) == 1

    adjusted = client.post(
        "/api/v1/inventory/adjustments",
        json={"productId": product_id, "location": shelf, "newQuantity": -2, "reason": "盤點"},
        headers=headers,
    )
    assert adjusted.status_code == 200, adjusted.text
    assert _stock_qty(product_id, shelf) == -2

    duplicate = client.post("/api/v1/inventory/locations", json={"name": warehouse["name"]}, headers=headers)
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "LOCATION_NAME_TAKEN"


def _assert_name_too_long(response) -> None:
    assert response.status_code == 422, response.text
    body = response.json()
    assert "code" not in body
    detail = body["detail"]
    assert detail[0]["loc"][-1] == "name"
    assert detail[0]["type"] == "string_too_long"


def test_location_name_max_length_is_64_after_trim(client, google_jwks):
    _add_account(ADMIN_EMAIL)
    _add_store("奇可門市")
    login = _login(client, google_jwks)
    _select(client, login["token"], "奇可門市")
    headers = _auth(login["token"])
    created_name = "位" * 64
    created = client.post(
        "/api/v1/inventory/locations",
        json={"name": f"  {created_name}  "},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    assert created.json()["name"] == created_name
    location_id = created.json()["id"]

    rejected = client.post(
        "/api/v1/inventory/locations",
        json={"name": f"  {'位' * 65}  "},
        headers=headers,
    )
    _assert_name_too_long(rejected)
    names = [row["name"] for row in client.get("/api/v1/inventory/locations", headers=headers).json()]
    assert "位" * 65 not in names

    renamed_name = "庫" * 64
    renamed = client.put(
        f"/api/v1/inventory/locations/{location_id}",
        json={"name": f"\n{renamed_name}\t"},
        headers=headers,
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == renamed_name

    rename_rejected = client.put(
        f"/api/v1/inventory/locations/{location_id}",
        json={"name": "庫" * 65},
        headers=headers,
    )
    _assert_name_too_long(rename_rejected)
    current = client.get("/api/v1/inventory/locations", headers=headers)
    row = next(item for item in current.json() if item["id"] == location_id)
    assert row["name"] == renamed_name


def test_move_all_then_delete_rebinds_the_store(client, google_jwks):
    # SQLite leaves foreign keys off unless asked. PostgreSQL enforces the
    # product_inventory -> location RESTRICT, which is the case this covers.
    _sqlite_foreign_keys(True)
    try:
        _move_all_then_delete_rebinds_the_store(client, google_jwks)
    finally:
        _sqlite_foreign_keys(False)


def _move_all_then_delete_rebinds_the_store(client, google_jwks):
    _add_account(ADMIN_EMAIL)
    shelf = _add_store("奇可門市")
    login = _login(client, google_jwks)
    _select(client, login["token"], "奇可門市")
    headers = _auth(login["token"])
    product_id = _product(client, login["token"], "SKU-MOVE")
    client.post(
        "/api/v1/inventory/adjustments",
        json={"productId": product_id, "location": shelf, "newQuantity": -3, "reason": "退貨盤點"},
        headers=headers,
    )
    blocked = client.request("DELETE", f"/api/v1/inventory/locations/{shelf}", json={}, headers=headers)
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "LOCATION_NOT_EMPTY"

    locations = client.get("/api/v1/inventory/locations", headers=headers).json()
    warehouse = next(row for row in locations if row["name"] == "公司總倉")
    moved = client.post(
        "/api/v1/inventory/transfers/all",
        json={"fromLocation": shelf, "toLocation": warehouse["id"]},
        headers=headers,
    )
    assert moved.status_code == 200, moved.text
    assert _stock_qty(product_id, shelf) == 0
    assert _stock_qty(product_id, warehouse["id"]) == -3

    missing_target = client.request("DELETE", f"/api/v1/inventory/locations/{shelf}", json={}, headers=headers)
    assert missing_target.status_code == 400
    assert missing_target.json()["code"] == "INVALID_LOCATION_TRANSFER"

    deleted = client.request(
        "DELETE",
        f"/api/v1/inventory/locations/{shelf}",
        json={"rebindToLocation": warehouse["id"]},
        headers=headers,
    )
    assert deleted.status_code == 200, deleted.text
    rebound = deleted.json()["reboundStoreNames"]
    assert rebound[0]["name"] == "奇可門市"
    assert rebound[0]["binding"] == "normal"
    assert rebound[0]["inventoryLocationId"] == warehouse["id"]
    remaining = client.get("/api/v1/inventory/locations", headers=headers)
    assert remaining.status_code == 200, remaining.text
    assert shelf not in [row["id"] for row in remaining.json()]


def test_system_locations_exist_and_cannot_be_deleted(client):
    db = SessionFactory()
    try:
        rows = ensure_locations(db)
        db.commit()
        roles = {row.system_role: row for row in rows if row.system_role}
        assert {role: row.name for role, row in roles.items()} == {
            "company": "公司總倉",
            "preorder": "預購保留",
            "defective": "退貨品",
        }
        assert roles["company"].id == COMPANY_LOCATION_ID
        assert roles["preorder"].id == PREORDER_LOCATION_ID
        assert roles["defective"].id == DEFECTIVE_LOCATION_ID
        # 退貨品就是 defective 系統地點，沿用原本的 id 與名稱。
        assert DEFECTIVE_LOCATION_ID == RETURNED_LOCATION_ID
        service = InventoryService(db)
        for row in rows:
            if not row.system_role:
                service.delete_location(row.id, DeleteInventoryLocationRequest())
        for row in roles.values():
            with pytest.raises(BusinessException) as caught:
                service.delete_location(row.id, DeleteInventoryLocationRequest())
            assert caught.value.code == BusinessErrorCode.SYSTEM_LOCATION
        # 系統地點可以改名、改圖示，角色不變。
        renamed = service.update_location(
            PREORDER_LOCATION_ID, UpdateInventoryLocationRequest(name="預購區", icon="🎁")
        )
        assert renamed.name == "預購區" and renamed.system_role == "preorder"
        assert {row.system_role for row in ensure_locations(db)} == {"company", "preorder", "defective"}
    finally:
        db.close()


def test_condition_change_releases_returned_stock(client, google_jwks):
    _add_account(ADMIN_EMAIL)
    shelf = _add_store("奇可門市")
    login = _login(client, google_jwks)
    _select(client, login["token"], "奇可門市")
    headers = _auth(login["token"])
    product_id = _product(client, login["token"], "SKU-RET")
    sale = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [{"productId": product_id, "quantity": 2}],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金", "amount": 200}],
        },
        headers=headers,
    )
    assert sale.status_code == 201, sale.text
    item_id = sale.json()["order"]["items"][0]["id"]
    order_id = sale.json()["order"]["id"]
    returned = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [{
                "productId": product_id,
                "quantity": -1,
                "originalOrderId": order_id,
                "originalOrderItemId": item_id,
            }],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金", "amount": -100}],
        },
        headers=headers,
    )
    assert returned.status_code == 201, returned.text
    assert returned.json()["order"]["items"][0]["inventoryLocationId"] == shelf
    assert returned.json()["order"]["items"][0]["restock"] is True
    assert _stock_qty(product_id, shelf) == -1
    assert _stock_qty(product_id, RETURNED_LOCATION_ID) == 0

    held = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [{
                "productId": product_id,
                "quantity": -1,
                "originalOrderId": order_id,
                "originalOrderItemId": item_id,
                "restock": False,
            }],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金", "amount": -100}],
        },
        headers=headers,
    )
    assert held.status_code == 201, held.text
    assert held.json()["order"]["items"][0]["inventoryLocationId"] == RETURNED_LOCATION_ID
    assert held.json()["order"]["items"][0]["restock"] is False
    assert _stock_qty(product_id, shelf) == -1
    assert _stock_qty(product_id, RETURNED_LOCATION_ID) == 1

    released = client.post(
        "/api/v1/inventory/transfers",
        json={
            "productId": product_id,
            "fromLocation": RETURNED_LOCATION_ID,
            "toLocation": shelf,
            "quantity": 1,
        },
        headers=headers,
    )
    assert released.status_code == 200, released.text
    assert _stock_qty(product_id, RETURNED_LOCATION_ID) == 0
    assert _stock_qty(product_id, shelf) == 0


def test_store_may_use_one_location_for_normal_and_returned(client, google_jwks):
    _add_account(ADMIN_EMAIL)
    _add_store("奇可門市")
    login = _login(client, google_jwks)
    created = client.post(
        "/api/v1/system/stores",
        json={
            "name": "共用點門市",
            "inventoryLocationId": RETURNED_LOCATION_ID,
            "returnedInventoryLocationId": RETURNED_LOCATION_ID,
        },
        headers=_auth(login["token"]),
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["inventoryLocationId"] == RETURNED_LOCATION_ID
    assert body["returnedInventoryLocationId"] == RETURNED_LOCATION_ID


def test_total_inventory_includes_warehouse_returns_and_negatives(client, google_jwks):
    _add_account(ADMIN_EMAIL)
    shelf = _add_store("奇可門市")
    login = _login(client, google_jwks)
    _select(client, login["token"], "奇可門市")
    headers = _auth(login["token"])
    product_id = _product(client, login["token"], "SKU-SUM")
    locations = client.get("/api/v1/inventory/locations", headers=headers).json()
    warehouse = next(row for row in locations if row["name"] == "公司總倉")
    client.post(
        "/api/v1/inventory/receipts",
        json={"locationId": shelf, "items": [{"productId": product_id, "quantity": 4}]},
        headers=headers,
    )
    client.post(
        "/api/v1/inventory/adjustments",
        json={"productId": product_id, "location": warehouse["id"], "newQuantity": 1, "reason": "入倉"},
        headers=headers,
    )
    adjusted = client.post(
        "/api/v1/inventory/adjustments",
        json={"productId": product_id, "location": RETURNED_LOCATION_ID, "newQuantity": -3, "reason": "退貨盤點"},
        headers=headers,
    )
    assert adjusted.status_code == 200, adjusted.text
    body = client.get(f"/api/v1/products/{product_id}", headers=headers).json()
    assert body["loginStoreQuantity"] == 4
    assert body["loginStoreReturnedQuantity"] == -3
    assert body["totalInventory"] == 2
    listed = client.get("/api/v1/products", params={"inInventoryOnly": True}, headers=headers)
    assert product_id in [row["id"] for row in listed.json()["items"]]

    hidden_id = _product(client, login["token"], "SKU-NEG")
    client.post(
        "/api/v1/inventory/adjustments",
        json={"productId": hidden_id, "location": shelf, "newQuantity": -5, "reason": "盤虧"},
        headers=headers,
    )
    only_negative = client.get("/api/v1/products", params={"inInventoryOnly": True}, headers=headers)
    assert hidden_id not in [row["id"] for row in only_negative.json()["items"]]


def test_batch_adjust_reason_is_optional_and_can_set_returned_location_negative(client, google_jwks):
    _add_account(ADMIN_EMAIL)
    shelf = _add_store("奇可門市")
    login = _login(client, google_jwks)
    _select(client, login["token"], "奇可門市")
    headers = _auth(login["token"])
    product_id = _product(client, login["token"], "SKU-BATCH")

    def adjustment(changes):
        return {
            "productId": product_id,
            "sku": "SKU-BATCH",
            "name": "車",
            "brand": "Brand",
            "summaryText": "調整",
            "changes": changes,
        }

    blank = client.post(
        "/api/v1/inventory/batch-adjustments",
        json={
            "note": "   ",
            "adjustments": [adjustment([{
                "location": RETURNED_LOCATION_ID,
                "locationName": "退貨品",
                "oldQty": 0,
                "newQty": -4,
                "diff": -4,
            }])],
        },
        headers=headers,
    )
    assert blank.status_code == 200, blank.text
    assert _stock_qty(product_id, RETURNED_LOCATION_ID) == -4

    # 調撥（一邊減、一邊加）不填原因也可以。
    transfer = client.post(
        "/api/v1/inventory/batch-adjustments",
        json={
            "adjustments": [adjustment([
                {"location": RETURNED_LOCATION_ID, "locationName": "退貨品", "oldQty": -4, "newQty": -6, "diff": -2},
                {"location": shelf, "locationName": "門市", "oldQty": 0, "newQty": 2, "diff": 2},
            ])],
        },
        headers=headers,
    )
    assert transfer.status_code == 200, transfer.text
    assert _stock_qty(product_id, RETURNED_LOCATION_ID) == -6
    assert _stock_qty(product_id, shelf) == 2

    noted = client.post(
        "/api/v1/inventory/batch-adjustments",
        json={
            "note": "  退貨盤點  ",
            "adjustments": [adjustment([{
                "location": RETURNED_LOCATION_ID,
                "locationName": "退貨品",
                "oldQty": -6,
                "newQty": -7,
                "diff": -1,
            }])],
        },
        headers=headers,
    )
    assert noted.status_code == 200, noted.text

    logs = client.get("/api/v1/inventory/logs", params={"category": "adjustment"}, headers=headers)
    assert logs.status_code == 200, logs.text
    assert sorted(log.get("note") or "" for log in logs.json()["items"]) == ["", "", "退貨盤點"]


def test_checkout_deducts_each_sale_line_and_restock_false_uses_the_returned_location(client, google_jwks):
    _add_account(ADMIN_EMAIL)
    shelf = _add_store("奇可門市")
    login = _login(client, google_jwks)
    _select(client, login["token"], "奇可門市")
    headers = _auth(login["token"])
    product_id = _product(client, login["token"], "SKU-LINES")
    sale = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [
                {"productId": product_id, "quantity": 2},
                {"productId": product_id, "quantity": 3},
            ],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金", "amount": 500}],
        },
        headers=headers,
    )
    assert sale.status_code == 201, sale.text
    assert _stock_qty(product_id, shelf) == -5
    item_id = sale.json()["order"]["items"][0]["id"]
    order_id = sale.json()["order"]["id"]
    kept = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [{
                "productId": product_id,
                "quantity": -1,
                "originalOrderId": order_id,
                "originalOrderItemId": item_id,
                "restock": False,
            }],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金", "amount": -100}],
        },
        headers=headers,
    )
    assert kept.status_code == 201, kept.text
    assert kept.json()["order"]["items"][0]["inventoryLocationId"] == RETURNED_LOCATION_ID
    assert kept.json()["order"]["items"][0]["restock"] is False
    assert _stock_qty(product_id, shelf) == -5
    assert _stock_qty(product_id, RETURNED_LOCATION_ID) == 1

    explicit = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [{
                "productId": product_id,
                "quantity": -1,
                "originalOrderId": order_id,
                "originalOrderItemId": sale.json()["order"]["items"][1]["id"],
                "restock": True,
            }],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金", "amount": -100}],
        },
        headers=headers,
    )
    assert explicit.status_code == 201, explicit.text
    assert explicit.json()["order"]["items"][0]["inventoryLocationId"] == shelf
    assert _stock_qty(product_id, shelf) == -4
    assert _stock_qty(product_id, RETURNED_LOCATION_ID) == 1


def test_return_restocks_the_only_location_when_both_bindings_match(client, google_jwks):
    _add_account(ADMIN_EMAIL)
    _add_store("奇可門市")
    login = _login(client, google_jwks)
    created = client.post(
        "/api/v1/system/stores",
        json={
            "name": "同一點",
            "inventoryLocationId": RETURNED_LOCATION_ID,
            "returnedInventoryLocationId": RETURNED_LOCATION_ID,
        },
        headers=_auth(login["token"]),
    )
    assert created.status_code == 201, created.text
    _select(client, login["token"], "同一點")
    headers = _auth(login["token"])
    product_id = _product(client, login["token"], "SKU-ONE")
    sale = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [{"productId": product_id, "quantity": 2}],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金", "amount": 200}],
        },
        headers=headers,
    )
    assert sale.status_code == 201, sale.text
    item_id = sale.json()["order"]["items"][0]["id"]
    order_id = sale.json()["order"]["id"]
    returned = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [{
                "productId": product_id,
                "quantity": -1,
                "originalOrderId": order_id,
                "originalOrderItemId": item_id,
            }],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金", "amount": -100}],
        },
        headers=headers,
    )
    assert returned.status_code == 201, returned.text
    assert returned.json()["order"]["items"][0]["inventoryLocationId"] == RETURNED_LOCATION_ID
    assert _stock_qty(product_id, RETURNED_LOCATION_ID) == -1


def test_checkout_idempotency_replay_does_not_deduct_again(client, google_jwks):
    _add_account(ADMIN_EMAIL)
    shelf = _add_store("奇可門市")
    login = _login(client, google_jwks)
    _select(client, login["token"], "奇可門市")
    headers = {**_auth(login["token"]), "X-Idempotency-Key": "same-sale"}
    product_id = _product(client, login["token"], "SKU-IDEM")
    payload = {
        "items": [{"productId": product_id, "quantity": 2}],
        "shippingFee": 0,
        "payments": [{"type": "cash", "name": "現金", "amount": 200}],
    }
    first = client.post("/api/v1/checkout/orders", json=payload, headers=headers)
    second = client.post("/api/v1/checkout/orders", json=payload, headers=headers)
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert second.json()["order"]["id"] == first.json()["order"]["id"]
    assert _stock_qty(product_id, shelf) == -2
