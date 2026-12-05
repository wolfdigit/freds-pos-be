from datetime import datetime, timedelta, timezone

from src.db.session import SessionFactory
from src.models.location import InventoryMovement
from src.services.inventory_service import COMPANY_LOCATION_ID, PREORDER_LOCATION_ID, RETURNED_LOCATION_ID
from tests.test_auth import ADMIN_EMAIL, _add_account, _add_store, _auth, _login, _select


def _product(client, token: str, sku: str, barcode: str, name: str, brand: str = "MINI GT") -> str:
    res = client.post(
        "/api/v1/products",
        json={"sku": sku, "barcode": barcode, "brand": brand, "name": name, "listPrice": 350},
        headers=_auth(token),
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def test_legacy_inventory_history_endpoints_are_removed(client, google_jwks):
    _add_account(ADMIN_EMAIL)
    _add_store("奇可門市")
    login = _login(client, google_jwks)
    _select(client, login["token"], "奇可門市")
    headers = _auth(login["token"])

    assert client.get("/api/v1/inventory/movements", headers=headers).status_code == 404
    assert client.get("/api/v1/inventory/adjustments/logs", headers=headers).status_code == 404
    # POST /inventory/receipts 保留，GET /inventory/receipts 移除（回 405 Method Not Allowed）
    assert client.get("/api/v1/inventory/receipts", headers=headers).status_code == 405


def test_unified_logs_group_operations_and_support_all_filters(client, google_jwks):
    _add_account(ADMIN_EMAIL, "admin", "王店長")
    shelf = _add_store("奇可門市")
    _add_store("台南快閃店")
    login = _login(client, google_jwks)
    _select(client, login["token"], "奇可門市")
    headers = _auth(login["token"])

    locations = client.get("/api/v1/inventory/locations", headers=headers).json()
    warehouse = client.post("/api/v1/inventory/locations", json={"name": "後方倉庫"}, headers=headers).json()

    car_id = _product(client, login["token"], "MGT-001", "4710000000111", "GT-R R34", "MINI GT")
    bus_id = _product(client, login["token"], "TLV-999", "4710000000222", "都營巴士", "TOMICA")

    # 1. 進貨到公司總倉（不屬於奇可門市的 3 個綁定庫存點）
    rcv = client.post(
        "/api/v1/inventory/receipts",
        json={
            "locationId": COMPANY_LOCATION_ID,
            "supplier": "甲商模型",
            "note": "首批到貨",
            "items": [
                {"productId": car_id, "quantity": 10},
                {"productId": bus_id, "quantity": 5},
            ],
        },
        headers=headers,
    )
    assert rcv.status_code == 201, rcv.text
    rcv_id = rcv.json()["id"]

    # 2. 純倉庫間調撥：公司總倉 -> 後方倉庫（兩邊都不屬於奇可門市）
    wh_trf = client.post(
        "/api/v1/inventory/transfers",
        json={
            "productId": car_id,
            "fromLocation": COMPANY_LOCATION_ID,
            "toLocation": warehouse["id"],
            "quantity": 6,
            "reason": "分倉備貨",
        },
        headers=headers,
    )
    assert wh_trf.status_code == 200, wh_trf.text

    # 3. 補貨調撥到奇可門市：後方倉庫 -> 奇可門市可售庫存點
    store_trf = client.post(
        "/api/v1/inventory/transfers",
        json={
            "productId": car_id,
            "fromLocation": warehouse["id"],
            "toLocation": shelf,
            "quantity": 4,
            "reason": "門市補貨",
        },
        headers=headers,
    )
    assert store_trf.status_code == 200, store_trf.text

    # 4. 結帳銷售（同一商品分兩列結帳，驗證同庫存點連續異動合併為單一 oldQty -> newQty）
    sale = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [
                {"productId": car_id, "quantity": 1},
                {"productId": car_id, "quantity": 2},
            ],
            "shippingFee": 0,
            "note": "VIP自取",
            "payments": [{"type": "cash", "name": "現金", "amount": 1050}],
        },
        headers=headers,
    )
    assert sale.status_code == 201, sale.text
    sale_order = sale.json()["order"]

    # 5. 退貨不回庫（進退貨品庫存點，帶 returnReason）
    ret = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [
                {
                    "productId": car_id,
                    "quantity": -1,
                    "originalOrderId": sale_order["id"],
                    "originalOrderItemId": sale_order["items"][1]["id"],
                    "restock": False,
                    "returnReason": "外盒壓傷",
                }
            ],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金", "amount": -350}],
        },
        headers=headers,
    )
    assert ret.status_code == 201, ret.text
    ret_order = ret.json()["order"]

    # 6. 預購保留盤點調整（奇可門市的預購綁定預設為預購保留）
    adj = client.post(
        "/api/v1/inventory/adjustments",
        json={
            "productId": bus_id,
            "location": PREORDER_LOCATION_ID,
            "newQuantity": 3,
            "reason": "預購配額",
        },
        headers=headers,
    )
    assert adj.status_code == 200, adj.text

    # 全部紀錄共 6 筆單據，最新在前
    all_res = client.get("/api/v1/inventory/logs", headers=headers)
    assert all_res.status_code == 200, all_res.text
    all_body = all_res.json()
    assert all_body["total"] == 6
    assert [row["sourceType"] for row in all_body["items"]] == [
        "adjustment",
        "checkout_order",
        "checkout_order",
        "transfer",
        "transfer",
        "receipt",
    ]

    # 檢查結帳單同商品兩列合併：4 -> 1 (-3)，帶 orderNumber 與 branchName
    sale_log = next(row for row in all_body["items"] if row["id"] == sale_order["id"])
    assert sale_log["category"] == "checkout"
    assert sale_log["orderNumber"] == sale_order["orderNumber"]
    assert sale_log["branchName"] == "奇可門市"
    assert sale_log["note"] == "VIP自取"
    assert sale_log["totalQtyChange"] == -3
    assert len(sale_log["items"]) == 1
    assert sale_log["items"][0]["changes"] == [
        {
            "location": shelf,
            "locationName": "奇可門市",
            "oldQty": 4,
            "newQty": 1,
            "diff": -3,
        }
    ]

    # 檢查退貨單沒有訂單備註時自動帶出明細 returnReason
    ret_log = next(row for row in all_body["items"] if row["id"] == ret_order["id"])
    assert ret_log["note"] == "外盒壓傷"
    assert ret_log["items"][0]["changes"][0]["location"] == RETURNED_LOCATION_ID
    assert ret_log["items"][0]["changes"][0]["diff"] == 1

    # 檢查進貨單帶出 supplier 與兩個品項
    rcv_log = next(row for row in all_body["items"] if row["id"] == rcv_id)
    assert rcv_log["category"] == "receipt"
    assert rcv_log["supplier"] == "甲商模型"
    assert rcv_log["note"] == "首批到貨"
    assert rcv_log["totalQtyChange"] == 15
    assert len(rcv_log["items"]) == 2

    # 檢查 locationId 篩選：查奇可門市庫存點時，調撥單仍完整保留「後方倉庫 -4」與「奇可門市 +4」兩端明細
    loc_res = client.get("/api/v1/inventory/logs", params={"locationId": shelf}, headers=headers).json()
    assert loc_res["total"] == 2  # store_trf + sale
    trf_log = next(row for row in loc_res["items"] if row["sourceType"] == "transfer")
    assert trf_log["totalQtyChange"] == 0
    assert len(trf_log["items"][0]["changes"]) == 2
    assert "後方倉庫 ➔ 奇可門市 調撥 4 台" == trf_log["items"][0]["summaryText"]

    # 檢查 storeName 篩選：包含正常（奇可門市）、退貨（退貨品）、預購（預購保留），排除純總倉與後方倉庫間異動
    store_res = client.get("/api/v1/inventory/logs", params={"storeName": " 奇可門市 "}, headers=headers).json()
    assert store_res["total"] == 4  # store_trf, sale, ret, adj（排除 rcv 與 wh_trf）

    # 未知門市回 404 STORE_NOT_FOUND
    bad_store = client.get("/api/v1/inventory/logs", params={"storeName": "不存在門市"}, headers=headers)
    assert bad_store.status_code == 404
    assert bad_store.json()["code"] == "STORE_NOT_FOUND"

    # category 篩選：adjustment 同時包含 adjustment 與 transfer
    adj_cat = client.get("/api/v1/inventory/logs", params={"category": "adjustment"}, headers=headers).json()
    assert adj_cat["total"] == 3
    assert client.get("/api/v1/inventory/logs", params={"category": "receipt"}, headers=headers).json()["total"] == 1
    assert client.get("/api/v1/inventory/logs", params={"category": "checkout"}, headers=headers).json()["total"] == 2

    # 全部類型不含銷售／退貨：排除兩張結帳單，分頁 total 也跟著變；指定類型時忽略這個參數
    no_checkout = client.get("/api/v1/inventory/logs", params={"includeCheckout": "false"}, headers=headers).json()
    assert no_checkout["total"] == 4
    assert all(row["sourceType"] != "checkout_order" for row in no_checkout["items"])
    no_checkout_all = client.get(
        "/api/v1/inventory/logs", params={"category": "all", "includeCheckout": "false", "pageSize": 2, "page": 2}, headers=headers
    ).json()
    assert no_checkout_all["total"] == 4
    assert [r["id"] for r in no_checkout_all["items"]] == [r["id"] for r in no_checkout["items"]][2:4]
    assert (
        client.get("/api/v1/inventory/logs", params={"category": "checkout", "includeCheckout": "false"}, headers=headers).json()["total"]
        == 2
    )
    assert client.get("/api/v1/inventory/logs", params={"includeCheckout": "true"}, headers=headers).json()["total"] == 6

    # keyword 搜尋（無連字號 SKU、條碼、廠商、訂單號、備註、操作人、% 字面逃逸）
    assert client.get("/api/v1/inventory/logs", params={"keyword": "mgt001"}, headers=headers).json()["total"] == 5
    assert client.get("/api/v1/inventory/logs", params={"keyword": "000222"}, headers=headers).json()["total"] == 2
    assert client.get("/api/v1/inventory/logs", params={"keyword": "甲商"}, headers=headers).json()["total"] == 1
    assert (
        client.get("/api/v1/inventory/logs", params={"keyword": sale_order["orderNumber"][3:].lower()}, headers=headers).json()["total"]
        == 1
    )
    assert client.get("/api/v1/inventory/logs", params={"keyword": "分倉備貨"}, headers=headers).json()["total"] == 1
    assert client.get("/api/v1/inventory/logs", params={"keyword": "王店長"}, headers=headers).json()["total"] == 6
    assert client.get("/api/v1/inventory/logs", params={"keyword": "%"}, headers=headers).json()["total"] == 0

    # 分頁檢查
    p1 = client.get("/api/v1/inventory/logs", params={"page": 1, "pageSize": 4}, headers=headers).json()
    p2 = client.get("/api/v1/inventory/logs", params={"page": 2, "pageSize": 4}, headers=headers).json()
    assert p1["total"] == p2["total"] == 6
    assert [r["id"] for r in p1["items"]] + [r["id"] for r in p2["items"]] == [r["id"] for r in all_body["items"]]


def test_date_range_and_deleted_location_snapshot_name(client, google_jwks):
    _add_account(ADMIN_EMAIL)
    shelf = _add_store("奇可門市")
    login = _login(client, google_jwks)
    _select(client, login["token"], "奇可門市")
    headers = _auth(login["token"])

    temp_loc = client.post("/api/v1/inventory/locations", json={"name": "臨時快閃倉"}, headers=headers).json()
    product_id = _product(client, login["token"], "SKU-DEL", "4710000000999", "測試車")

    rcv = client.post(
        "/api/v1/inventory/receipts",
        json={"locationId": temp_loc["id"], "items": [{"productId": product_id, "quantity": 2}]},
        headers=headers,
    )
    assert rcv.status_code == 201
    rcv_id = rcv.json()["id"]

    moved = client.post(
        "/api/v1/inventory/transfers/all",
        json={"fromLocation": temp_loc["id"], "toLocation": shelf, "reason": "撤倉移回"},
        headers=headers,
    )
    assert moved.status_code == 200

    deleted = client.request("DELETE", f"/api/v1/inventory/locations/{temp_loc['id']}", json={}, headers=headers)
    assert deleted.status_code == 200, deleted.text

    # 把進貨單時間往回調 2 天，測試 +08:00 時區日期篩選
    past = datetime(2026, 11, 25, 17, 0, tzinfo=timezone.utc)  # 台北時間 2026-11-26 01:00+08:00
    db = SessionFactory()
    try:
        for row in db.query(InventoryMovement).filter(InventoryMovement.source_id == rcv_id).all():
            row.created_at = past
        db.commit()
    finally:
        db.close()

    # 用 +08:00 查 2026-11-26 整天，只會命中那張進貨單，且已刪除的「臨時快閃倉」名稱仍保留
    day_logs = client.get(
        "/api/v1/inventory/logs",
        params={
            "startDate": "2026-11-26T00:00:00+08:00",
            "endDate": "2026-11-27T00:00:00+08:00",
        },
        headers=headers,
    ).json()
    assert day_logs["total"] == 1
    assert day_logs["items"][0]["id"] == rcv_id

    all_logs = client.get("/api/v1/inventory/logs", headers=headers).json()
    trf_log = next(row for row in all_logs["items"] if row["sourceType"] == "transfer")
    loc_names = {c["location"]: c["locationName"] for c in trf_log["items"][0]["changes"]}
    assert loc_names[temp_loc["id"]] == "臨時快閃倉"

    # 若舊流水連快照名稱都沒有且庫存點已刪除，絕不回傳原始 UUID，改顯示「已刪除據點」
    db = SessionFactory()
    try:
        for row in db.query(InventoryMovement).filter(InventoryMovement.location_id == temp_loc["id"]).all():
            row.location_name = None
        db.commit()
    finally:
        db.close()

    fallback_logs = client.get("/api/v1/inventory/logs", headers=headers).json()
    fallback_trf = next(row for row in fallback_logs["items"] if row["sourceType"] == "transfer")
    fallback_names = {c["location"]: c["locationName"] for c in fallback_trf["items"][0]["changes"]}
    assert fallback_names[temp_loc["id"]] == "已刪除據點"
