"""scripts/import_legacy_excel.py：試跑不寫入、確認後同一個交易寫入、重跑不重複加庫存。

測試資料全部是假的（合成的 Excel），不含任何真實會員或商品資料。
"""

from __future__ import annotations

import csv
import importlib.util
import io
import sys
from datetime import datetime, timezone
from pathlib import Path

import openpyxl
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from src.db.base import Base
from src.models.customer import Customer
from src.models.location import InventoryLocation, InventoryMovement
from src.models.product import Product, ProductInventory

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "import_legacy_excel.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("freds_import_legacy_excel", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["freds_import_legacy_excel"] = module
    spec.loader.exec_module(module)
    return module


legacy = _load_script()

PRODUCT_HEADER = [
    "PGM000000", "SKU", "Barcode", "Brand", "Item_Name", "MSRP", "Price_A_Std",
    "Price_A_Threshold", "Price_A_Bulk", "Price_B", "Ref_Cost_FC", "Location",
    "Entry_User", "Entry_Time", "備註 (Note)",
]
STOCK_HEADER = [
    None, "Item_Name", "Total_In", "Total_Out ", "Current_Stock", "Total_In_Value (進貨總額)",
]
CUSTOMER_HEADER = [
    "Customer_Name", "Phone", "Email", "Tier", "Default_Shipping_Fee", "Free_Shipping_Threshold",
    "Preferred_Logistics", "Customer_Group", "Entry_User", "Entry_Time",
]
T0 = datetime(2026, 3, 1, 10, 30, 0)  # 台北時間 → UTC 02:30


def _product(sku, barcode="4710000000001", brand="QA-Brand", name="QA 測試車", msrp=500, std=400, bulk=380, b=350, note=None):
    return [None, sku, barcode, brand, name, msrp, std, 48, bulk, b, "NA", None, "qa", T0, note]


def _workbook(path: Path, products=None, stock=None, customers=None, extra_sheets=True) -> Path:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    if products is not None:
        ws = wb.create_sheet("Product_Master")
        ws.append(PRODUCT_HEADER)
        for row in products:
            ws.append(row)
    if stock is not None:
        ws = wb.create_sheet("Inventory_Snapshot")
        ws.append(STOCK_HEADER)
        for sku, total_in, total_out in stock:
            ws.append([sku, "x", total_in, total_out, None if total_in is None else total_in - total_out, 0])
        ws.append([None, 0, 0, 0, 0, 0])  # 公式往下拉的空白列
    if customers is not None:
        ws = wb.create_sheet("Customer_Master")
        ws.append(CUSTOMER_HEADER)
        for row in customers:
            ws.append(row)
    if extra_sheets:
        ws = wb.create_sheet("Transaction_Log")
        ws.append(["Transaction_Date", "Order_ID", "SKU", "Qty"])
        ws.append([T0, "PAY-QA-1", "QA-SKU-1", -1])
    wb.save(path)
    return path


def _default_workbook(tmp_path: Path) -> Path:
    return _workbook(
        tmp_path / "legacy.xlsx",
        products=[
            _product("QA-SKU-1", note="QA 備註"),
            _product("QA-SKU-2", barcode="4710000000002", msrp=0),
            _product("QA-SKU-3", barcode=None),  # 條碼空白
            _product("QA-SKU-4", barcode="4710000000004", brand=None),  # 品牌空白
            _product("QA-DUP", barcode="4710000000005"),
            _product("QA-DUP", barcode="4710000000006"),
            _product(12345, barcode=4710000000007),  # 數字貨號
            _product(None, barcode="-"),  # 貨號空白
        ],
        stock=[
            ("QA-SKU-1", 10, 3),  # 7
            ("QA-SKU-2", 2, 5),  # -3
            ("QA-SKU-3", 4, 0),  # 商品被拒絕
            ("QA-SKU-4", 1, 0),
            (12345, 0, 0),
            ("QA-MISSING", 5, 0),  # 沒有這個商品
        ],
        customers=[
            ["QA 會員甲", "0900-000-001", "qa-a@example.com", "Retail", None, None, None, None, "qa", T0],
            ["QA 會員乙", 900000002, None, "A", 100, 1000, "順豐", "Group_QA", "qa", None],  # 數字手機
            ["QA 會員丙", None, None, "B", None, None, None, None, None, None],  # 沒有手機
            ["QA 會員丁", "0900000004", "qa-dup@example.com", "Retail", None, None, None, None, None, None],
            ["QA 會員戊", "0900000005", "QA-DUP@example.com", "Retail", None, None, None, None, None, None],
        ],
    )


@pytest.fixture
def db_url(tmp_path):
    path = tmp_path / "import.db"
    url = f"sqlite:///{path}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all(
            [
                InventoryLocation(id="loc-qa", name="QA 總倉", is_default=False, display_order=1),
                InventoryLocation(id="loc-qa-2", name="QA 門市", is_default=False, display_order=2),
            ]
        )
        db.commit()
    engine.dispose()
    return url


def _run(db_url, xlsx, *extra, stdin_text="", report=None):
    out, err = io.StringIO(), io.StringIO()
    report = report or (Path(xlsx).parent / "report.csv")
    argv = [str(xlsx), "--url", db_url, "--report", str(report), *extra]
    code = legacy.main(argv, stdin=io.StringIO(stdin_text), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue(), report


def _target(db_url):
    return db_url[len("sqlite:///"):]


def _counts(db_url):
    engine = create_engine(db_url)
    try:
        with Session(engine) as db:
            return {
                "product": db.scalar(select(func.count()).select_from(Product)),
                "customer": db.scalar(select(func.count()).select_from(Customer)),
                "inventory": db.scalar(select(func.count()).select_from(ProductInventory)),
                "movement": db.scalar(select(func.count()).select_from(InventoryMovement)),
            }
    finally:
        engine.dispose()


def _report(path):
    with open(path, encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def test_dry_run_writes_nothing_and_reports_reasons(tmp_path, db_url):
    xlsx = _default_workbook(tmp_path)
    code, out, err, report = _run(db_url, xlsx, "--location", "loc-qa")
    assert code == 0, err
    assert "Dry run only" in out
    assert _counts(db_url) == {"product": 0, "customer": 0, "inventory": 0, "movement": 0}
    assert "[products] 8 列：新增 3、拒絕 5" in out
    assert "Transaction_Log(1 列)" in out

    rows = _report(report)
    by = {(r["entity"], r["key"]): r for r in rows if r["entity"] != "customers"}
    assert "條碼空白" in by[("products", "QA-SKU-3")]["messages"]
    assert "品牌空白" in by[("products", "QA-SKU-4")]["messages"]
    assert "貨號在檔案中重複" in by[("products", "QA-DUP")]["messages"]
    assert "數字格式" in by[("products", "12345")]["messages"]
    assert by[("products", "QA-SKU-2")]["action"] == "create"
    assert by[("stock", "QA-SKU-1")]["detail"] == "0 → 7"
    assert by[("stock", "QA-SKU-2")]["detail"] == "0 → 0"
    assert "負數" in by[("stock", "QA-SKU-2")]["messages"]
    assert "商品列被拒絕" in by[("stock", "QA-SKU-3")]["messages"]
    assert "找不到這個貨號的商品" in by[("stock", "QA-MISSING")]["messages"]
    assert ("products", "") in by  # 空白貨號那列

    customers = [r for r in rows if r["entity"] == "customers"]
    actions = sorted(r["action"] for r in customers)
    assert actions == ["create", "create", "reject", "reject", "reject"]
    assert any("沒有手機號碼" in r["messages"] for r in customers)
    assert sum("email 在檔案中重複" in r["messages"] for r in customers) == 2
    assert any("補回開頭的 0" in r["messages"] for r in customers)
    # 報告裡的手機只留末三碼。
    assert all("0900" not in r["key"] for r in customers)


def test_execute_refuses_rejects_without_flag(tmp_path, db_url):
    xlsx = _default_workbook(tmp_path)
    code, out, err, _ = _run(db_url, xlsx, "--location", "loc-qa", "--execute", stdin_text=_target(db_url) + "\n")
    assert code == 1
    assert "--allow-rejects" in err
    assert _counts(db_url)["product"] == 0


def test_execute_requires_matching_confirmation(tmp_path, db_url):
    xlsx = _default_workbook(tmp_path)
    for stdin_text in ("", "wrong\n"):
        code, _, err, _ = _run(
            db_url, xlsx, "--location", "loc-qa", "--execute", "--allow-rejects", stdin_text=stdin_text
        )
        assert code == 1
        assert "Nothing written" in err
    assert _counts(db_url) == {"product": 0, "customer": 0, "inventory": 0, "movement": 0}


def test_execute_writes_and_rerun_is_idempotent(tmp_path, db_url):
    xlsx = _default_workbook(tmp_path)
    args = ("--location", "QA 總倉", "--execute", "--allow-rejects")
    code, out, err, _ = _run(db_url, xlsx, *args, stdin_text=_target(db_url) + "\n")
    assert code == 0, err
    assert "products_created=3" in out
    assert "customers_created=2" in out

    engine = create_engine(db_url)
    with Session(engine) as db:
        products = {p.sku: p for p in db.scalars(select(Product))}
        assert set(products) == {"QA-SKU-1", "QA-SKU-2", "12345"}
        p1 = products["QA-SKU-1"]
        assert (p1.brand, p1.barcode, p1.list_price, p1.vip_price, p1.note) == ("QA-Brand", "4710000000001", 500, None, "QA 備註")
        assert p1.normalized_sku == "QASKU1"
        assert p1.created_by == "舊系統匯入"
        assert p1.created_at.replace(tzinfo=timezone.utc) == datetime(2026, 3, 1, 2, 30, tzinfo=timezone.utc)
        assert products["12345"].barcode == "4710000000007"

        stock = {i.product_id: i.quantity for i in db.scalars(select(ProductInventory))}
        assert stock == {p1.id: 7}  # 負數設為 0：0 → 0 沒有變動，不建立庫存列
        moves = list(db.scalars(select(InventoryMovement)))
        assert len(moves) == 1
        m = moves[0]
        assert (m.type, m.source_type, m.quantity_delta, m.quantity_after, m.location_id) == ("import", "import", 7, 7, "loc-qa")
        assert m.sku == "QA-SKU-1" and m.name == "QA 測試車"
        assert m.reason == "舊系統匯入：legacy.xlsx"

        customers = {c.name: c for c in db.scalars(select(Customer))}
        assert set(customers) == {"QA 會員甲", "QA 會員乙"}
        a, b = customers["QA 會員甲"], customers["QA 會員乙"]
        assert (a.phone, a.email, a.vip_tier, a.total_spent) == ("0900000001", "qa-a@example.com", "normal", 0)
        assert a.note == "舊系統等級：Retail"
        assert b.phone == "0900000002"
        assert b.note == "舊系統等級：A；群組：Group_QA；預設運費：100；免運門檻：1000；常用物流：順豐"

        # 有人在新系統改了庫存：重跑會設回檔案數量（不是再加 7）。
        db.scalar(select(ProductInventory)).quantity = 2
        db.commit()
    engine.dispose()

    code, out, err, report = _run(db_url, xlsx, "--location", "loc-qa")
    assert "[products] 8 列：不變 3、拒絕 5" in out
    assert "[customers] 5 列：不變 2、拒絕 3" in out
    code, out, err, _ = _run(db_url, xlsx, *args, stdin_text=_target(db_url) + "\n")
    assert code == 0, err
    assert "stock_rows_set=1" in out
    assert "products_created" not in out
    engine = create_engine(db_url)
    with Session(engine) as db:
        assert db.scalar(select(ProductInventory)).quantity == 7
        deltas = sorted(m.quantity_delta for m in db.scalars(select(InventoryMovement)))
        assert deltas == [5, 7]
    engine.dispose()
    assert _counts(db_url)["product"] == 3

    # 第三次完全沒有變動。
    code, out, err, _ = _run(db_url, xlsx, *args, stdin_text=_target(db_url) + "\n")
    assert code == 0, err
    assert _counts(db_url)["movement"] == 2


def test_updates_existing_rows_by_natural_key(tmp_path, db_url):
    engine = create_engine(db_url)
    with Session(engine) as db:
        db.add(
            Product(
                id="prod-old", sku="QA-SKU-1", normalized_sku="QASKU1", barcode="old", brand="Old",
                name="舊品名", scale="1/64", list_price=1, status="active", deleted=False, note="keep",
            )
        )
        db.add(Customer(id="cust-old", name="舊名字", phone="0900000001", vip_tier="watch", total_spent=999))
        db.commit()
    engine.dispose()
    xlsx = _workbook(
        tmp_path / "u.xlsx",
        products=[_product("QA-SKU-1")],
        stock=[("QA-SKU-1", 3, 0)],
        customers=[["QA 會員甲", "0900000001", None, "Retail", None, None, None, None, None, None]],
    )
    code, out, err, report = _run(
        db_url, xlsx, "--location", "loc-qa-2", "--execute", stdin_text=_target(db_url) + "\n"
    )
    assert code == 0, err
    rows = {r["entity"]: r for r in _report(report)}
    assert rows["products"]["action"] == "update"
    assert rows["products"]["detail"] == "name,brand,barcode,list_price"
    engine = create_engine(db_url)
    with Session(engine) as db:
        p = db.get(Product, "prod-old")
        assert (p.name, p.brand, p.barcode, p.list_price, p.scale, p.note) == ("QA 測試車", "QA-Brand", "4710000000001", 500, "1/64", "keep")
        assert db.scalar(select(ProductInventory)).location == "loc-qa-2"
        c = db.get(Customer, "cust-old")
        assert (c.name, c.vip_tier, c.total_spent, c.note) == ("QA 會員甲", "watch", 999, "舊系統等級：Retail")
    engine.dispose()


def test_flags_fill_and_negative_modes(tmp_path, db_url):
    xlsx = _default_workbook(tmp_path)
    code, out, err, report = _run(
        db_url, xlsx, "--location", "loc-qa", "--barcode-fallback", "sku", "--default-brand", "QA-未分類",
        "--negative-stock", "keep", "--vip-price-column", "Price_B", "--duplicate-email", "drop",
        "--no-customer-note", "--execute", "--allow-rejects", stdin_text=_target(db_url) + "\n",
    )
    assert code == 0, err
    engine = create_engine(db_url)
    with Session(engine) as db:
        products = {p.sku: p for p in db.scalars(select(Product))}
        assert products["QA-SKU-3"].barcode == "QA-SKU-3"
        assert products["QA-SKU-4"].brand == "QA-未分類"
        assert products["QA-SKU-1"].vip_price == 350
        stock = {i.product_id: i.quantity for i in db.scalars(select(ProductInventory))}
        assert stock[products["QA-SKU-2"].id] == -3
        customers = {c.name: c for c in db.scalars(select(Customer))}
        assert set(customers) == {"QA 會員甲", "QA 會員乙", "QA 會員丁", "QA 會員戊"}
        assert customers["QA 會員丁"].email is None and customers["QA 會員戊"].email is None
        assert customers["QA 會員甲"].note is None
    engine.dispose()

    xlsx2 = _workbook(tmp_path / "neg.xlsx", products=[_product("QA-SKU-2")], stock=[("QA-SKU-2", 0, 4)])
    code, out, err, report = _run(
        db_url, xlsx2, "--only", "products,stock", "--location", "loc-qa", "--negative-stock", "skip"
    )
    assert code == 0, err
    assert "略過 1" in out


def test_only_stock_needs_existing_products(tmp_path, db_url):
    xlsx = _default_workbook(tmp_path)
    code, out, err, report = _run(db_url, xlsx, "--only", "stock", "--location", "loc-qa")
    assert code == 0, err
    assert "[products]" not in out and "[customers]" not in out
    assert all(r["action"] == "reject" for r in _report(report))


def test_only_products_does_not_need_location(tmp_path, db_url):
    xlsx = _default_workbook(tmp_path)
    code, out, err, _ = _run(db_url, xlsx, "--only", "products,customers")
    assert code == 0, err
    assert "[stock]" not in out


def test_argument_errors(tmp_path, db_url):
    xlsx = _default_workbook(tmp_path)
    code, _, err, _ = _run(db_url, xlsx)
    assert code == 2 and "--location is required" in err
    code, _, err, _ = _run(db_url, xlsx, "--location", "nope")
    assert code == 2 and "Location not found" in err and "loc-qa" in err
    code, _, err, _ = _run(db_url, xlsx, "--only", "orders")
    assert code == 2 and "Unknown entity" in err
    code, _, err, _ = _run(db_url, tmp_path / "missing.xlsx", "--only", "products")
    assert code == 2 and "File not found" in err
    only_products = _workbook(tmp_path / "p.xlsx", products=[_product("QA-SKU-1")])
    code, _, err, _ = _run(db_url, only_products, "--only", "customers")
    assert code == 2 and "Customer_Master" in err


def test_password_never_printed(tmp_path, monkeypatch):
    xlsx = _workbook(tmp_path / "p.xlsx", products=[_product("QA-SKU-1")])
    out, err = io.StringIO(), io.StringIO()
    code = legacy.main(
        [str(xlsx), "--only", "products", "--url", "postgresql://qa:s3cret-pw@127.0.0.1:1/none"],
        stdin=io.StringIO(""), stdout=out, stderr=err,
    )
    assert code == 1
    assert "Database error" in err.getvalue()
    assert "s3cret-pw" not in out.getvalue() + err.getvalue()
