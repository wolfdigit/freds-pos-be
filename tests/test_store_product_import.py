"""匯入門市商品清單：預覽 / 正式匯入、比對規則、整批不寫、庫存異動單據（source_type = import）。"""

from sqlalchemy import select

from src.db.session import SessionFactory
from src.models.location import InventoryMovement
from src.models.product import Product, ProductInventory
from src.models.system import StoreBranch, StoreProduct
from tests.test_auth import (
    ADMIN_EMAIL,
    STAFF_EMAIL,
    _add_account,
    _add_store,
    _auth,
    _login,
    _select,
    _set_location_qty,
)
from tests.test_product_pagination import _create

MAIN = "奇可門市"
TAINAN = "台南門市"


def _setup(client, google_jwks):
    _add_account(ADMIN_EMAIL, "admin", "管理員甲")
    _add_account(STAFF_EMAIL, "staff", "店員乙")
    _add_store(MAIN)
    tainan_shelf = _add_store(TAINAN)
    staff_login = _login(client, google_jwks, STAFF_EMAIL)
    _select(client, staff_login["token"], MAIN)
    return _auth(staff_login["token"]), tainan_shelf


def _import(client, headers, rows, *, dry_run=True, store=TAINAN, **extra):
    body = {"dryRun": dry_run, "fileName": "商品資料-台南.xlsx", "rows": rows, **extra}
    return client.post(f"/api/v1/system/stores/{store}/products/import", json=body, headers=headers)


def _row(n, sku, **fields):
    base = {
        "rowNumber": n,
        "sku": sku,
        "name": f"車 {sku}",
        "listPrice": 560,
        "barcode": f"BC-{sku}",
        "brand": "MINI GT",
        "isInventory": 1,
        "quantity": 1,
    }
    base.update(fields)
    return base


def _by_row(body):
    return {row["rowNumber"]: row for row in body["rows"]}


def test_dry_run_previews_without_writing(client, google_jwks):
    staff, shelf = _setup(client, google_jwks)
    response = _import(client, staff, [_row(2, "MGT00858-R", quantity=3), _row(3, "MGT00859-L", quantity=None)])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["dryRun"] is True and body["committed"] is False
    assert body["locationId"] == shelf
    assert body["productScopeBefore"] == "all" and body["productScopeAfter"] == "list"
    rows = _by_row(body)
    assert rows[2]["action"] == "create" and rows[2]["quantity"] == 3
    assert rows[2]["oldQty"] == 0 and rows[2]["newQty"] == 3
    assert rows[3]["action"] == "create" and rows[3]["quantity"] == 0 and rows[3]["newQty"] is None
    assert body["summary"]["created"] == 2
    assert body["summary"]["listAdded"] == 2
    assert body["summary"]["stockRows"] == 1 and body["summary"]["totalQuantity"] == 3
    db = SessionFactory()
    try:
        assert db.scalars(select(Product)).all() == []
        assert db.get(StoreBranch, TAINAN).product_scope == "all"
    finally:
        db.close()


def test_commit_creates_products_list_scope_stock_and_import_log(client, google_jwks):
    staff, shelf = _setup(client, google_jwks)
    rows = [
        _row(2, "MGT00858-R", quantity=2, barcode=810152149287),
        _row(3, "MGT00859-L", quantity=0),
        _row(4, "KHMG001", isInventory=0, quantity=5, brand="Kaido"),
        {"rowNumber": 5, "brand": "MGT OM"},
    ]
    response = _import(client, staff, rows, dry_run=False)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["committed"] is True
    result = _by_row(body)
    assert result[5]["action"] == "skip"
    assert result[4]["quantity"] == 0
    assert "非庫存品" in result[4]["warnings"][0]
    assert body["summary"]["created"] == 3 and body["summary"]["skipped"] == 1
    log_id = body["logId"]
    assert log_id and log_id.startswith("imp-")

    db = SessionFactory()
    try:
        product = db.scalar(select(Product).where(Product.sku == "MGT00858-R"))
        assert product.barcode == "810152149287"
        assert product.scale == "" and product.list_price == 560 and product.brand == "MINI GT"
        assert db.get(StoreBranch, TAINAN).product_scope == "list"
        listed = set(db.scalars(select(StoreProduct.product_id).where(StoreProduct.store_name == TAINAN)).all())
        assert len(listed) == 3
        stock = db.scalar(
            select(ProductInventory).where(ProductInventory.product_id == product.id, ProductInventory.location == shelf)
        )
        assert stock.quantity == 2
        movements = db.scalars(select(InventoryMovement).where(InventoryMovement.source_id == log_id)).all()
        assert [(m.source_type, m.type, m.quantity_delta) for m in movements] == [("import", "import", 2)]
    finally:
        db.close()

    logs = client.get("/api/v1/inventory/logs", params={"category": "import"}, headers=staff)
    assert logs.status_code == 200, logs.text
    items = logs.json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == log_id
    assert items[0]["category"] == "import" and items[0]["sourceType"] == "import"
    assert items[0]["note"] == "匯入商品清單：商品資料-台南.xlsx"
    assert items[0]["totalQtyChange"] == 2
    assert items[0]["items"][0]["changes"][0]["location"] == shelf
    by_store = client.get("/api/v1/inventory/logs", params={"storeName": TAINAN}, headers=staff).json()
    assert [log["id"] for log in by_store["items"]] == [log_id]
    others = client.get("/api/v1/inventory/logs", params={"category": "receipt"}, headers=staff).json()
    assert others["items"] == []

    # 台南門市切成 list，GET /products?storeName 只看得到匯入的三個商品。
    listed_page = client.get("/api/v1/products", params={"storeName": TAINAN}, headers=staff).json()
    assert sorted(p["sku"] for p in listed_page["items"]) == ["KHMG001", "MGT00858-R", "MGT00859-L"]


def test_quantity_adds_to_existing_stock_and_existing_not_overwritten_by_default(client, google_jwks):
    staff, shelf = _setup(client, google_jwks)
    pid = _create(client, staff, "MGT00858-R", barcode="OLD-BC", brand="Mini GT", name="舊名")
    _set_location_qty(pid, shelf, 4)
    row = _row(2, "MGT00858-R", quantity=3, name="新名", listPrice=600, brand="MINI GT", barcode="OLD-BC")
    preview = _import(client, staff, [row]).json()
    r = preview["rows"][0]
    assert r["action"] == "unchanged" and r["overwrite"] is False
    assert r["productId"] == pid
    assert set(r["diffs"]) == {"name", "listPrice", "brand"}
    assert r["existing"]["name"] == "舊名" and r["existing"]["listPrice"] == 100
    assert r["oldQty"] == 4 and r["newQty"] == 7

    body = _import(client, staff, [row], dry_run=False).json()
    assert body["committed"] is True
    db = SessionFactory()
    try:
        product = db.get(Product, pid)
        assert product.name == "舊名" and product.list_price == 100 and product.brand == "Mini GT"
        stock = db.scalar(
            select(ProductInventory).where(ProductInventory.product_id == pid, ProductInventory.location == shelf)
        )
        assert stock.quantity == 7
    finally:
        db.close()


def test_overwrite_global_and_per_row(client, google_jwks):
    staff, _shelf = _setup(client, google_jwks)
    a = _create(client, staff, "A-1", name="舊A")
    b = _create(client, staff, "B-1", name="舊B")
    rows = [_row(2, "A-1", name="新A", quantity=0), _row(3, "B-1", name="新B", quantity=0, overwrite=False)]
    body = _import(client, staff, rows, dry_run=False, overwriteExisting=True).json()
    result = _by_row(body)
    assert result[2]["action"] == "update" and result[3]["action"] == "unchanged"
    assert body["logId"] is None
    db = SessionFactory()
    try:
        assert db.get(Product, a).name == "新A"
        assert db.get(Product, a).barcode == "BC-A-1"
        assert db.get(Product, b).name == "舊B"
    finally:
        db.close()


def test_any_error_blocks_the_whole_import(client, google_jwks):
    staff, shelf = _setup(client, google_jwks)
    deleted = _create(client, staff, "GONE-1")
    client.put(f"/api/v1/products/{deleted}", json={"status": "deleted"}, headers=staff)
    rows = [
        _row(2, "OK-1", quantity=2),
        _row(3, "DUP-1"),
        _row(4, "DUP-1"),
        _row(5, "NEG-1", quantity=-1),
        _row(6, "FRAC-1", quantity=1.5),
        _row(7, "GONE-1"),
        _row(8, "PRICE-1", listPrice="abc"),
        _row(9, "FLAG-1", isInventory=2),
        _row(10, None),
        _row(11, "NEW-1", name=None, brand=None, barcode=None, listPrice=None),
    ]
    response = _import(client, staff, rows, dry_run=False)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["committed"] is False and body["logId"] is None
    result = _by_row(body)
    assert result[2]["action"] == "create" and result[2]["errors"] == []
    assert "重複" in result[3]["errors"][0] and "重複" in result[4]["errors"][0]
    assert result[5]["errors"] == ["庫存量不可為負數"]
    assert "整數" in result[6]["errors"][0]
    assert "已刪除" in result[7]["errors"][0]
    assert "售價必須是整數" in result[8]["errors"][0]
    assert result[9]["errors"] == ["是否庫存只能填 0 或 1"]
    assert result[10]["errors"] == ["商品編號空白"]
    assert len(result[11]["errors"]) == 4
    assert body["summary"]["errorRows"] == 9
    db = SessionFactory()
    try:
        assert db.scalar(select(Product).where(Product.sku == "OK-1")) is None
        assert db.get(StoreBranch, TAINAN).product_scope == "all"
        assert db.scalars(select(InventoryMovement)).all() == []
    finally:
        db.close()


def test_normalized_sku_and_barcode_are_warnings_only(client, google_jwks):
    staff, _shelf = _setup(client, google_jwks)
    _create(client, staff, "MGT-00858-R", barcode="810152149287", brand="Other")
    rows = [_row(2, "mgt00858r", barcode="810152149287"), _row(3, "X-2", barcode="SAME"), _row(4, "X-3", barcode="SAME")]
    body = _import(client, staff, rows).json()
    result = _by_row(body)
    assert result[2]["action"] == "create"
    assert any("只差大小寫或符號" in w for w in result[2]["warnings"])
    assert any("條碼也用在既有商品 MGT-00858-R" in w for w in result[2]["warnings"])
    assert any("第 4 列" in w for w in result[3]["warnings"])
    assert body["summary"]["warningRows"] == 3


def test_existing_list_items_kept_and_unknown_store(client, google_jwks):
    staff, _shelf = _setup(client, google_jwks)
    pid = _create(client, staff, "KEEP-1")
    client.put(f"/api/v1/system/stores/{TAINAN}/product-scope", json={"productScope": "list"}, headers=staff)
    client.post(f"/api/v1/system/stores/{TAINAN}/products/batch", json={"add": [pid]}, headers=staff)
    body = _import(client, staff, [_row(2, "KEEP-1", quantity=0), _row(3, "NEW-9", quantity=0)]).json()
    result = _by_row(body)
    assert result[2]["inListBefore"] is True and result[3]["inListBefore"] is False
    assert body["summary"]["listAdded"] == 1

    missing = _import(client, staff, [_row(2, "Z")], store="不存在門市")
    assert missing.status_code == 404
    assert missing.json()["code"] == "STORE_NOT_FOUND"


def test_requires_login(client):
    response = client.post(
        f"/api/v1/system/stores/{TAINAN}/products/import", json={"dryRun": True, "rows": [_row(2, "A")]}
    )
    assert response.status_code == 401


def test_parse_errors_from_the_fe_block_the_row(client, google_jwks):
    staff, _shelf = _setup(client, google_jwks)
    rows = [_row(2, "MISS-1", name="X", parseErrors=["查無商品資料（商品名稱為 X）"]), _row(3, "OK-2")]
    body = _import(client, staff, rows, dry_run=False).json()
    assert body["committed"] is False
    result = _by_row(body)
    assert result[2]["action"] == "error"
    assert result[2]["errors"][0] == "查無商品資料（商品名稱為 X）"
    assert result[3]["action"] == "create"


def test_brand_suggestions_are_case_insensitive(client, google_jwks):
    staff, _shelf = _setup(client, google_jwks)
    _create(client, staff, "E-1", brand="Mini GT")
    _create(client, staff, "E-2", brand="KAIDO HOUSE")
    rows = [_row(2, "N-1", brand="MINI GT"), _row(3, "N-2", brand="Kaido"), _row(4, "N-3", brand="Mini GT")]
    body = _import(client, staff, rows).json()
    brands = {b["brand"]: b for b in body["brands"]}
    assert brands["MINI GT"] == {"brand": "MINI GT", "exists": False, "suggestions": ["Mini GT"]}
    assert brands["Kaido"]["suggestions"] == ["KAIDO HOUSE"]
    assert brands["Mini GT"]["exists"] is True and brands["Mini GT"]["suggestions"] == []
