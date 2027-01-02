"""會員等級（normal 普通 / watch 待觀察 / blocked 封鎖）CRUD 與篩選測試。"""

from src.db.session import SessionFactory
from src.models.customer import Customer
from tests.test_auth import STAFF_EMAIL, _add_account, _add_store, _auth, _login, _select

STORE = "奇可門市"


def _staff_headers(client, google_jwks) -> dict[str, str]:
    _add_account(STAFF_EMAIL, "staff", "店員乙")
    _add_store(STORE)
    login = _login(client, google_jwks, STAFF_EMAIL)
    _select(client, login["token"], STORE)
    return _auth(login["token"])


def test_customer_vip_tiers_create_update_and_filter(client, google_jwks):
    headers = _staff_headers(client, google_jwks)

    # 未指定 vipTier 預設為 normal（普通）
    r_default = client.post(
        "/api/v1/customers",
        json={"name": "王小明", "phone": "0911000001"},
        headers=headers,
    )
    assert r_default.status_code == 201, r_default.text
    c_default = r_default.json()
    assert c_default["vipTier"] == "normal"
    assert c_default["vipTierName"] == "普通"

    # 建立 watch（待觀察）與 blocked（封鎖）
    r_watch = client.post(
        "/api/v1/customers",
        json={"name": "李觀察", "phone": "0911000002", "vipTier": "watch"},
        headers=headers,
    )
    assert r_watch.status_code == 201, r_watch.text
    assert r_watch.json()["vipTier"] == "watch"
    assert r_watch.json()["vipTierName"] == "待觀察"

    r_blocked = client.post(
        "/api/v1/customers",
        json={"name": "陳封鎖", "phone": "0911000003", "vipTier": "blocked"},
        headers=headers,
    )
    assert r_blocked.status_code == 201, r_blocked.text
    c_blocked = r_blocked.json()
    assert c_blocked["vipTier"] == "blocked"
    assert c_blocked["vipTierName"] == "封鎖"

    # 更新等級 normal -> blocked -> watch
    r_upd = client.put(
        f"/api/v1/customers/{c_default['id']}",
        json={"vipTier": "blocked"},
        headers=headers,
    )
    assert r_upd.status_code == 200, r_upd.text
    assert r_upd.json()["vipTier"] == "blocked"
    assert r_upd.json()["vipTierName"] == "封鎖"

    # 依等級篩選
    res_blocked = client.get("/api/v1/customers?vipTier=blocked", headers=headers)
    assert res_blocked.status_code == 200, res_blocked.text
    assert res_blocked.json()["total"] == 2
    assert {item["name"] for item in res_blocked.json()["items"]} == {"王小明", "陳封鎖"}

    res_watch = client.get("/api/v1/customers?vipTier=watch", headers=headers)
    assert res_watch.status_code == 200, res_watch.text
    assert res_watch.json()["total"] == 1
    assert res_watch.json()["items"][0]["name"] == "李觀察"

    res_all = client.get("/api/v1/customers?vipTier=ALL", headers=headers)
    assert res_all.status_code == 200, res_all.text
    assert res_all.json()["total"] == 3


def test_legacy_vip_tiers_rejected_on_input_and_coerced_on_read(client, google_jwks):
    headers = _staff_headers(client, google_jwks)

    # 舊版等級代碼不可再透過 API 寫入或查詢
    bad_create = client.post(
        "/api/v1/customers",
        json={"name": "舊等級", "phone": "0922000001", "vipTier": "Retail"},
        headers=headers,
    )
    assert bad_create.status_code == 422

    bad_query = client.get("/api/v1/customers?vipTier=Retail", headers=headers)
    assert bad_query.status_code == 422

    # 若資料庫尚有未遷移之舊字串，讀取時安全回退為 normal（普通）
    db = SessionFactory()
    try:
        db.add(
            Customer(
                id="cust-legacy",
                name="舊資料會員",
                phone="0922000002",
                phone_normalized="0922000002",
                vip_tier="S",
                total_spent=0,
            )
        )
        db.commit()
    finally:
        db.close()

    res = client.get("/api/v1/customers/cust-legacy", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["vipTier"] == "normal"
    assert res.json()["vipTierName"] == "普通"


def test_delete_customer_with_partially_refunded_order_keeps_snapshot_and_allows_return(
    client, google_jwks
):
    """部分退貨的訂單不再擋住刪除會員；訂單改為未綁會員，快照仍在，剩餘商品可繼續退。"""
    from src.models.checkout import CheckoutOrder

    headers = _staff_headers(client, google_jwks)
    customer = client.post(
        "/api/v1/customers",
        json={"name": "QA-刪除會員", "phone": "0911000099"},
        headers=headers,
    )
    assert customer.status_code == 201, customer.text
    customer_id = customer.json()["id"]

    product = client.post(
        "/api/v1/products",
        json={
            "sku": "QA-DEL-SKU",
            "barcode": "4710000099999",
            "brand": "Brand",
            "name": "QA-刪除測試車",
            "listPrice": 100,
        },
        headers=headers,
    )
    assert product.status_code == 201, product.text
    product_id = product.json()["id"]

    sale = client.post(
        "/api/v1/checkout/orders",
        json={
            "customerId": customer_id,
            "items": [{"productId": product_id, "quantity": 2}],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金", "amount": 200}],
        },
        headers=headers,
    )
    assert sale.status_code == 201, sale.text
    order = sale.json()["order"]
    item = order["items"][0]
    assert order["customerId"] == customer_id
    assert order["customerName"] == "QA-刪除會員"
    assert order["customerPhone"] == "0911000099"

    refund = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [
                {
                    "productId": product_id,
                    "quantity": -1,
                    "originalOrderId": order["id"],
                    "originalOrderItemId": item["id"],
                }
            ],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金退款", "amount": -100}],
        },
        headers=headers,
    )
    assert refund.status_code == 201, refund.text

    original = client.get(f"/api/v1/checkout/orders/{order['id']}", headers=headers)
    assert original.status_code == 200, original.text
    assert original.json()["status"] == "partially_refunded"

    deleted = client.delete(f"/api/v1/customers/{customer_id}", headers=headers)
    assert deleted.status_code == 204, deleted.text
    assert client.get(f"/api/v1/customers/{customer_id}", headers=headers).status_code == 404

    after = client.get(f"/api/v1/checkout/orders/{order['id']}", headers=headers)
    assert after.status_code == 200, after.text
    body = after.json()
    assert body["customerId"] is None
    assert body["customerName"] == "QA-刪除會員"
    assert body["customerPhone"] == "0911000099"
    assert body["status"] == "partially_refunded"

    db = SessionFactory()
    try:
        row = db.get(CheckoutOrder, order["id"])
        assert row is not None
        assert row.customer_id is None
        assert row.customer_name == "QA-刪除會員"
        assert row.customer_phone == "0911000099"
    finally:
        db.close()

    second_refund = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [
                {
                    "productId": product_id,
                    "quantity": -1,
                    "originalOrderId": order["id"],
                    "originalOrderItemId": item["id"],
                }
            ],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金退款", "amount": -100}],
        },
        headers=headers,
    )
    assert second_refund.status_code == 201, second_refund.text

    final = client.get(f"/api/v1/checkout/orders/{order['id']}", headers=headers)
    assert final.status_code == 200, final.text
    assert final.json()["items"][0]["returnedQuantity"] == 2
    assert final.json()["customerId"] is None
    assert final.json()["customerName"] == "QA-刪除會員"
    assert final.json()["customerPhone"] == "0911000099"
