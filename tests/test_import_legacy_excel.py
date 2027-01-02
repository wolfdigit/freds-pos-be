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
TXN_HEADER = [
    "Transaction_Date", "Order_ID", "Order_Group_ID", "Channel", "Customer", "SKU", "Qty", "Unit_Price (Auto)",
    "Negotiated_Price", "Final_Price", "Unit_Cost", "Shipping_Charged", "Shipping_Actual", "Revenue_Date", "`",
    "Payment_Method", "Transaction_Fee", "Total_Cost", "Net_Profit", "Payment_Status", "Shipping_Status",
    "Entry_User", "Entry_Time", "Note",
]


def _txn(group, line, sku, qty, auto, final, method="現金", *, date=T0, channel="門市", customer="Retail",
         negotiated=None, ship=0, status="Paid", shipping="Shipped", user="qa-cashier", note=None):
    revenue = abs((qty or 0) * (final or 0))
    return [
        date, f"{group}-{line}", group, channel, customer, sku, qty, auto, negotiated, final, 0, ship, 0, date,
        revenue, method, 0, 0, revenue + ship, status, shipping, user, date, note,
    ]


def _product(sku, barcode="4710000000001", brand="QA-Brand", name="QA 測試車", msrp=500, std=400, bulk=380, b=350, note=None):
    return [None, sku, barcode, brand, name, msrp, std, 48, bulk, b, "NA", None, "qa", T0, note]


def _workbook(
    path: Path, products=None, stock=None, customers=None, defects=None, orders=None, extra_sheets=True
) -> Path:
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
    if defects is not None:
        ws = wb.create_sheet("Defect_Log")
        ws.append(["Date", "Order_ID", "Customer", "SKU", "Qty", "Original_Price", "Note", "Entry_User"])
        for sku, qty in defects:
            ws.append([T0, "PAY-QA-D", "Retail", sku, qty, 500, "POS新單(瑕疵)", "qa"])
    if orders is not None:
        ws = wb.create_sheet("Transaction_Log")
        ws.append(TXN_HEADER)
        for row in orders:
            ws.append(row)
    if extra_sheets:
        ws = wb.create_sheet("Shipment_Log")
        ws.append(["Batch_ID", "Date", "SKU", "Qty_In"])
        ws.append([T0, "2026-03-01", "QA-SKU-1", 10])
    wb.save(path)
    return path


def _default_workbook(tmp_path: Path) -> Path:
    return _workbook(
        tmp_path / "legacy.xlsx",
        products=[
            _product("QA-SKU-1", note="QA 備註"),
            _product("QA-SKU-2", barcode="4710000000002", msrp=0),
            _product("QA-SKU-3", barcode=None),  # 條碼空白 → 00000000
            _product("QA-SKU-4", barcode="4710000000004", brand=None),  # 品牌空白 → 無
            _product("QA-DUP", barcode="4710000000005"),
            _product("QA-DUP", barcode="4710000000006"),
            _product(12345, barcode=4710000000007),  # 數字貨號
            _product(None, barcode="-"),  # 貨號空白 → 拒絕
            _product("QA-SKU-5", barcode="-", name=None, msrp=None),  # 品名空白、售價空白
        ],
        stock=[
            ("QA-SKU-1", 10, 3),  # 7
            ("QA-SKU-2", 2, 5),  # -3
            ("QA-SKU-3", 4, 0),  # 商品被拒絕
            ("QA-SKU-4", 1, 0),
            (12345, 0, 0),
            ("QA-MISSING", 5, 0),  # 沒有這個商品
        ],
        defects=[("QA-SKU-1", 1), ("QA-SKU-1", 2), ("QA-SKU-2", 1), ("QA-MISSING", 1), (None, 1)],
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
                InventoryLocation(id="loc-qa", name="QA 總倉", is_default=False, display_order=1, system_role="company"),
                InventoryLocation(id="loc-qa-2", name="QA 門市", is_default=False, display_order=2),
                InventoryLocation(
                    id="loc-qa-def", name="QA 退貨品", is_default=False, display_order=3, system_role="defective"
                ),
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
    return legacy.confirmation_target(db_url)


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
    code, out, err, report = _run(db_url, xlsx)
    assert code == 0, err
    assert "Dry run only" in out
    assert _counts(db_url) == {"product": 0, "customer": 0, "inventory": 0, "movement": 0}
    assert "[products] 商品 9 列：新增 6、拒絕 3" in out
    assert "庫存地點：QA 總倉 (loc-qa)" in out  # 預設系統地點「公司總倉」
    assert "瑕疵退貨點：QA 退貨品 (loc-qa-def)" in out  # 沒有預設門市時用系統地點「退貨品」
    assert "==== 失敗（不匯入）的列" in out
    assert "Product_Master 第 7 列 QA-DUP：ERROR：貨號在檔案中重複" in out
    assert "Shipment_Log(1 列)" in out

    rows = _report(report)
    by = {(r["entity"], r["key"]): r for r in rows if r["entity"] != "customers"}
    assert "WARNING：條碼空白，改用「00000000」" in by[("products", "QA-SKU-3")]["messages"]
    assert "WARNING：品牌空白，改用「無」" in by[("products", "QA-SKU-4")]["messages"]
    assert "WARNING：品名空白，改用貨號當品名" in by[("products", "QA-SKU-5")]["messages"]
    assert "WARNING：售價（MSRP）空白，設為 0" in by[("products", "QA-SKU-5")]["messages"]
    assert by[("products", "QA-SKU-5")]["action"] == "create"
    assert "ERROR：貨號在檔案中重複" in by[("products", "QA-DUP")]["messages"]
    assert "數字格式" in by[("products", "12345")]["messages"]
    assert by[("products", "")]["action"] == "reject"  # 空白貨號那列
    assert by[("stock", "QA-SKU-1")]["detail"] == "0 → 7"
    assert by[("stock", "QA-SKU-2")]["detail"] == "0 → 0"
    assert "負數" in by[("stock", "QA-SKU-2")]["messages"]
    assert by[("stock", "QA-SKU-3")]["action"] == "set"
    assert "找不到這個貨號的商品" in by[("stock", "QA-MISSING")]["messages"]
    assert by[("defects", "QA-SKU-1")]["detail"] == "0 → 3"  # 兩列合併
    assert by[("defects", "QA-SKU-2")]["detail"] == "0 → 1"
    assert by[("defects", "QA-MISSING")]["action"] == "reject"
    assert by[("defects", "")]["action"] == "reject"

    customers = [r for r in rows if r["entity"] == "customers"]
    actions = sorted(r["action"] for r in customers)
    assert actions == ["create", "create", "create", "reject", "reject"]
    placeholder = [r for r in customers if "已填入假號 00000001" in r["messages"]]
    assert len(placeholder) == 1 and placeholder[0]["key"] == "(假號 00000001)"
    assert "手機空白，已填入假號 0000NNNN" in out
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
    assert "==== 匯入完成 ====" in out
    assert "[products] 商品：新增 6、拒絕 3" in out
    assert "products_created=6" in out
    assert "customers_created=3" in out
    assert "defect_rows_set=2" in out

    engine = create_engine(db_url)
    with Session(engine) as db:
        products = {p.sku: p for p in db.scalars(select(Product))}
        assert set(products) == {"QA-SKU-1", "QA-SKU-2", "QA-SKU-3", "QA-SKU-4", "QA-SKU-5", "12345"}
        p1 = products["QA-SKU-1"]
        assert (p1.brand, p1.barcode, p1.list_price, p1.vip_price, p1.note) == ("QA-Brand", "4710000000001", 500, None, "QA 備註")
        assert p1.normalized_sku == "QASKU1"
        assert p1.created_by == "舊系統匯入"
        assert p1.created_at.replace(tzinfo=timezone.utc) == datetime(2026, 3, 1, 2, 30, tzinfo=timezone.utc)
        assert products["12345"].barcode == "4710000000007"
        assert products["QA-SKU-3"].barcode == "00000000"
        assert products["QA-SKU-4"].brand == "無"
        p5 = products["QA-SKU-5"]
        assert (p5.name, p5.list_price, p5.barcode) == ("QA-SKU-5", 0, "00000000")

        stock = {(i.product_id, i.location): i.quantity for i in db.scalars(select(ProductInventory))}
        assert stock == {
            (p1.id, "loc-qa"): 7,
            (products["QA-SKU-3"].id, "loc-qa"): 4,
            (products["QA-SKU-4"].id, "loc-qa"): 1,
            (p1.id, "loc-qa-def"): 3,
            (products["QA-SKU-2"].id, "loc-qa-def"): 1,
        }
        moves = list(db.scalars(select(InventoryMovement).where(InventoryMovement.product_id == p1.id, InventoryMovement.location_id == "loc-qa")))
        assert len(moves) == 1
        m = moves[0]
        assert (m.type, m.source_type, m.quantity_delta, m.quantity_after) == ("import", "import", 7, 7)
        assert m.sku == "QA-SKU-1" and m.name == "QA 測試車"
        assert m.reason == "舊系統匯入：legacy.xlsx"
        d = db.scalar(select(InventoryMovement).where(InventoryMovement.location_id == "loc-qa-def", InventoryMovement.product_id == p1.id))
        assert d.reason == "舊系統匯入瑕疵庫存：legacy.xlsx"

        customers = {c.name: c for c in db.scalars(select(Customer))}
        assert set(customers) == {"QA 會員甲", "QA 會員乙", "QA 會員丙"}
        assert customers["QA 會員丙"].phone == "00000001"
        assert customers["QA 會員丙"].phone_normalized == "00000001"
        a, b = customers["QA 會員甲"], customers["QA 會員乙"]
        assert (a.phone, a.phone_normalized, a.email, a.vip_tier, a.total_spent) == (
            "0900-000-001",
            "0900000001",
            "qa-a@example.com",
            "normal",
            0,
        )
        assert a.note == "舊系統等級：Retail"
        assert b.phone == "0900000002"
        assert b.phone_normalized == "0900000002"
        assert b.note == "舊系統等級：A；群組：Group_QA；預設運費：100；免運門檻：1000；常用物流：順豐"

        # 有人在新系統改了庫存：重跑會設回檔案數量（不是再加 7）。
        db.scalar(select(ProductInventory).where(ProductInventory.product_id == p1.id, ProductInventory.location == "loc-qa")).quantity = 2
        db.commit()
    engine.dispose()
    movements_before = _counts(db_url)["movement"]

    code, out, err, report = _run(db_url, xlsx)
    assert "[products] 商品 9 列：不變 6、拒絕 3" in out
    assert "[customers] 會員 5 列：不變 3、拒絕 2" in out
    assert "手機空白，沿用既有假號 0000NNNN" in out
    code, out, err, _ = _run(db_url, xlsx, *args, stdin_text=_target(db_url) + "\n")
    assert code == 0, err
    assert "stock_rows_set=1" in out
    assert "defect_rows_set=0" in out
    assert "products_created" not in out
    engine = create_engine(db_url)
    with Session(engine) as db:
        inv = db.scalar(select(ProductInventory).where(ProductInventory.location == "loc-qa", ProductInventory.quantity == 7))
        assert inv is not None
    engine.dispose()
    assert _counts(db_url)["product"] == 6
    assert _counts(db_url)["movement"] == movements_before + 1

    # 第三次完全沒有變動。
    code, out, err, _ = _run(db_url, xlsx, *args, stdin_text=_target(db_url) + "\n")
    assert code == 0, err
    assert _counts(db_url)["movement"] == movements_before + 1


def test_updates_existing_rows_by_natural_key(tmp_path, db_url):
    engine = create_engine(db_url)
    with Session(engine) as db:
        db.add(
            Product(
                id="prod-old", sku="QA-SKU-1", normalized_sku="QASKU1", barcode="old", brand="Old",
                name="舊品名", scale="1/64", list_price=1, status="active", deleted=False, note="keep",
            )
        )
        db.add(
            Customer(
                id="cust-old",
                name="舊名字",
                phone="0900000001",
                phone_normalized="0900000001",
                vip_tier="watch",
                total_spent=999,
            )
        )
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


def test_flags_and_negative_modes(tmp_path, db_url):
    xlsx = _default_workbook(tmp_path)
    code, out, err, report = _run(
        db_url, xlsx, "--default-brand", "QA-未分類", "--default-barcode", "QA-0000",
        "--negative-stock", "keep", "--vip-price-column", "Price_B", "--defect-location", "QA 門市",
        "--no-customer-note", "--show-warnings", "--execute", "--allow-rejects", stdin_text=_target(db_url) + "\n",
    )
    assert code == 0, err
    assert "==== 有提醒、仍會匯入的列" in out
    engine = create_engine(db_url)
    with Session(engine) as db:
        products = {p.sku: p for p in db.scalars(select(Product))}
        assert products["QA-SKU-3"].barcode == "QA-0000"
        assert products["QA-SKU-4"].brand == "QA-未分類"
        assert products["QA-SKU-1"].vip_price == 350
        stock = {(i.product_id, i.location): i.quantity for i in db.scalars(select(ProductInventory))}
        assert stock[(products["QA-SKU-2"].id, "loc-qa")] == -3
        assert stock[(products["QA-SKU-1"].id, "loc-qa-2")] == 3
        customers = {c.name: c for c in db.scalars(select(Customer))}
        assert set(customers) == {"QA 會員甲", "QA 會員乙", "QA 會員丙"}  # 共用 email 的兩位都拒絕
        assert customers["QA 會員甲"].note is None
    engine.dispose()

    xlsx2 = _workbook(tmp_path / "neg.xlsx", products=[_product("QA-SKU-2")], stock=[("QA-SKU-2", 0, 4)])
    code, out, err, report = _run(
        db_url, xlsx2, "--only", "products,stock", "--negative-stock", "skip"
    )
    assert code == 0, err
    assert "略過 1" in out


def test_defects_default_to_default_store_return_location(tmp_path, db_url):
    from src.models.system import StoreBranch

    engine = create_engine(db_url)
    with Session(engine) as db:
        db.add(
            StoreBranch(
                name="QA 門市", is_default=True, inventory_location_id="loc-qa-2",
                returned_inventory_location_id="loc-qa-2", preorder_inventory_location_id="loc-qa-2",
            )
        )
        db.commit()
    engine.dispose()
    xlsx = _default_workbook(tmp_path)
    code, out, err, _ = _run(db_url, xlsx, "--only", "products,defects")
    assert code == 0, err
    assert "瑕疵退貨點：QA 門市 (loc-qa-2)" in out
    code, out, err, _ = _run(db_url, xlsx, "--only", "stock,defects", "--location", "loc-qa-2")
    assert code == 2 and "must be different" in err


def test_only_stock_needs_existing_products(tmp_path, db_url):
    xlsx = _default_workbook(tmp_path)
    code, out, err, report = _run(db_url, xlsx, "--only", "stock")
    assert code == 0, err
    assert "[products]" not in out and "[customers]" not in out
    assert all(r["action"] == "reject" for r in _report(report))


def test_only_products_does_not_need_location(tmp_path, db_url):
    xlsx = _default_workbook(tmp_path)
    code, out, err, _ = _run(db_url, xlsx, "--only", "products,customers")
    assert code == 0, err
    assert "[stock]" not in out and "[defects]" not in out


def test_argument_errors(tmp_path, db_url):
    xlsx = _default_workbook(tmp_path)
    code, _, err, _ = _run(db_url, xlsx, "--location", "nope")
    assert code == 2 and "Location not found" in err and "loc-qa" in err
    code, _, err, _ = _run(db_url, xlsx, "--only", "bogus")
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


def test_placeholder_phone_skips_existing_numbers_and_matches_by_name(tmp_path, db_url):
    engine = create_engine(db_url)
    with Session(engine) as db:
        db.add(
            Customer(
                id="cust-taken",
                name="QA 已存在",
                phone="00000001",
                phone_normalized="00000001",
                vip_tier="normal",
                total_spent=0,
            )
        )
        db.commit()
    engine.dispose()
    rows = [
        ["QA 假號一", None, None, "B", None, None, None, None, None, None],
        ["QA 假號二", None, None, "A", None, None, None, None, None, None],
    ]
    xlsx = _workbook(tmp_path / "c.xlsx", customers=rows)
    args = ("--only", "customers", "--execute")
    code, out, err, report = _run(db_url, xlsx, *args, stdin_text=_target(db_url) + "\n")
    assert code == 0, err
    msgs = {r["row"]: r["messages"] for r in _report(report)}
    assert "已填入假號 00000002" in msgs["2"] and "已填入假號 00000003" in msgs["3"]
    # 重跑：用姓名對回原本的假號，不會再新增。
    code, out, err, report = _run(db_url, xlsx, *args, stdin_text=_target(db_url) + "\n")
    assert code == 0, err
    assert "customers_created" not in out
    assert "沿用既有假號 00000002" in _report(report)[0]["messages"]
    engine = create_engine(db_url)
    with Session(engine) as db:
        phones = {c.name: c.phone for c in db.scalars(select(Customer))}
    engine.dispose()
    assert phones == {"QA 已存在": "00000001", "QA 假號一": "00000002", "QA 假號二": "00000003"}


def _add_stores(db_url):
    from src.models.system import StoreBranch

    engine = create_engine(db_url)
    with Session(engine) as db:
        db.add_all(
            [
                StoreBranch(name="QA 本店", is_default=True, inventory_location_id="loc-qa-2",
                            returned_inventory_location_id="loc-qa-def", preorder_inventory_location_id="loc-qa-2"),
                StoreBranch(name="官網", is_default=False, inventory_location_id="loc-qa-2",
                            returned_inventory_location_id="loc-qa-def", preorder_inventory_location_id="loc-qa-2"),
            ]
        )
        db.commit()
    engine.dispose()


ORDER_ARGS = ("--only", "products,customers,orders")


def _orders_workbook(tmp_path):
    early = datetime(2026, 3, 1, 1, 0, 0)  # 台北 3/1 01:00 = UTC 2/28 17:00
    return _workbook(
        tmp_path / "orders.xlsx",
        products=[_product("QA-SKU-1"), _product("QA-SKU-2", barcode="4710000000002")],
        customers=[
            ["QA 會員甲", "0900000001", None, "Retail", None, None, None, None, None, None],
            ["QA 會員丙", None, None, "B", None, None, None, None, None, None],
        ],
        orders=[
            _txn("PAY-20260301-0001", 1, "QA-SKU-1", -2, 500, 500, "現金"),
            _txn("PAY-20260301-0001", 2, "QA-SKU-2", -1, 500, 140, "LinePay", note=" (點數折抵)"),
            _txn("PAY-20260301-0001", 3, "QA-UNKNOWN", -1, 300, 250, "LinePay", negotiated=250, ship=65, note="議價"),
            _txn("PAY-20260301-0002", 1, "QA-SKU-1", -1, 0, 600, "官網刷卡結帳", date=early, channel="官網",
                 customer="QA 會員丙", shipping="Pending"),
            _txn("PAY-20260301-0002", 2, None, -1, 100, 100, "賣貨便", date=early, channel="官網",
                 customer="QA 會員丙", shipping="Pending"),
            _txn("PAY-20260301-0003", 1, "QA-SKU-1", -1, 500, 500, None, status="Unpaid"),
            _txn("Pre-20260301-001", 1, "QA-SKU-1", 0, 500, 500, None, channel="Wholesale-Pre", status="Cancelled"),
            _txn("PAY-20260301-0004", 1, "QA-SKU-2", -1, 500, 600, "匯款(中信）", customer="QA 會員甲"),
            _txn("PAY-20260301-0004", 2, "QA-SKU-2", -1, 500, 500, None, status="Unpaid"),
            _txn("TR-20260301-001", 1, None, None, None, 0, None, channel=None, status="Unpaid"),
        ],
    )


def test_orders_import_mapping_and_idempotency(tmp_path, db_url):
    from src.models.checkout import CheckoutOrder, CheckoutOrderItem, CheckoutPayment

    _add_stores(db_url)
    xlsx = _orders_workbook(tmp_path)
    code, out, err, report = _run(db_url, xlsx, *ORDER_ARGS)
    assert code == 0, err
    assert "[orders] 歷史結帳單 6 張：新增 3、略過 3" in out
    assert "待出貨（備註寫「待出貨」）1 張" in out
    assert "品項 10 列：匯入 6、略過 4" in out
    assert "匯入差額 0" in out
    assert "會新增隱藏的佔位商品 2 個" in out
    assert "手動改價品項 3（減價 1、加價 2）" in out
    assert "折讓：減價 50、加價（負折讓）-700、淨額 -650" in out
    rows = [r for r in _report(report) if r["entity"] == "orders"]
    by_key = {r["key"]: r for r in rows}
    assert {r["key"]: r["action"] for r in rows} == {
        "PAY-20260301-0001": "create", "PAY-20260301-0002": "create", "PAY-20260301-0003": "skip",
        "Pre-20260301-001": "skip", "PAY-20260301-0004": "create", "TR-20260301-001": "skip",
    }
    assert "記為手動改價（加價）" in by_key["PAY-20260301-0002"]["messages"]
    assert "記為手動改價（加價）" in by_key["PAY-20260301-0004"]["messages"]

    code, out, err, _ = _run(db_url, xlsx, *ORDER_ARGS, "--execute", stdin_text=_target(db_url) + "\n")
    assert code == 0, err
    assert "orders_created=3" in out and "placeholder_products_created=2" in out
    engine = create_engine(db_url)
    with Session(engine) as db:
        orders = {o.order_number: o for o in db.scalars(select(CheckoutOrder))}
        o1, o2, o4 = orders["PAY-20260301-0001"], orders["PAY-20260301-0002"], orders["PAY-20260301-0004"]
        assert (o1.branch_name, o1.branch_id, o1.cashier_id, o1.cashier_name, o1.status) == (
            "QA 本店", "QA 本店", "legacy-import", "qa-cashier", "completed")
        assert (o1.items_subtotal, o1.shipping_fee, o1.total_amount, o1.discount_amount, o1.note) == (
            1390, 65, 1455, 50, None)
        assert o1.created_at.replace(tzinfo=timezone.utc) == datetime(2026, 3, 1, 2, 30, tzinfo=timezone.utc)
        assert o1.customer_id is None
        items = {i.sku: i for i in db.scalars(select(CheckoutOrderItem).where(CheckoutOrderItem.order_id == o1.id))}
        assert items["QA-SKU-1"].quantity == 2 and items["QA-SKU-1"].subtotal == 1000
        p = items["QA-SKU-2"]
        assert (p.points_discount_applied, p.is_manual_price, p.original_price, p.unit_price) == (True, False, 500, 140)
        m = items["QA-UNKNOWN"]
        assert (m.is_manual_price, m.price_diff_reason, m.original_price, m.unit_price) == (True, "議價", 300, 250)
        pays = {x.type: (x.name, x.amount) for x in db.scalars(select(CheckoutPayment).where(CheckoutPayment.order_id == o1.id))}
        assert pays == {"cash": ("現金支付", 1000), "line_pay": ("LINE Pay", 455)}

        assert (o2.branch_name, o2.note, o2.total_amount, o2.discount_amount) == ("官網", "待出貨", 700, -600)
        assert o2.business_date.isoformat() == "2026-03-01"
        assert o2.created_at.replace(tzinfo=timezone.utc) == datetime(2026, 2, 28, 17, 0, tzinfo=timezone.utc)
        cust = db.scalar(select(Customer).where(Customer.name == "QA 會員丙"))
        assert (o2.customer_id, o2.customer_phone) == (cust.id, "00000001")
        items2 = {i.sku: i for i in db.scalars(select(CheckoutOrderItem).where(CheckoutOrderItem.order_id == o2.id))}
        up = items2["QA-SKU-1"]
        assert (up.is_manual_price, up.price_diff_reason, up.original_price, up.unit_price) == (True, "加價", 0, 600)
        assert set(items2) == {"QA-SKU-1", "LEGACY-NO-SKU"}
        pays2 = {x.type: x.amount for x in db.scalars(select(CheckoutPayment).where(CheckoutPayment.order_id == o2.id))}
        assert pays2 == {"credit_card_online": 600, "cod": 100}

        assert o4.total_amount == 600 and o4.customer_id is not None and o4.discount_amount == -100
        up4 = db.scalar(select(CheckoutOrderItem).where(CheckoutOrderItem.order_id == o4.id))
        assert (up4.is_manual_price, up4.price_diff_reason, up4.original_price, up4.unit_price) == (True, "加價", 500, 600)
        assert {x.type for x in db.scalars(select(CheckoutPayment).where(CheckoutPayment.order_id == o4.id))} == {"bank_transfer_ctbc"}

        # 日報表與匯出 CSV 的折讓欄會帶入負數（加價），營業額仍等於毛銷售額 − 折讓 − 點數折抵 + 運費。
        from src.services.checkout_service import CheckoutService
        from src.services.csv_exports import DAILY_COLUMNS, _daily_row

        empty = dict(customer_id=None, order_number=None, product_id=None, keyword=None, product_keyword=None,
                     start_date=None, end_date=None, min_amount=None, max_amount=None, status=None)
        day = next(r for r in CheckoutService(db).daily_summary_rows(**empty) if r.day.isoformat() == "2026-03-01")
        assert (day.revenue, day.discount, day.gross, day.points, day.shipping) == (2755, -650, 2400, 360, 65)
        assert day.revenue == day.gross - day.discount - day.points + day.shipping
        daily_row = _daily_row(day)
        assert daily_row[DAILY_COLUMNS.index("折讓")] == -650
        assert daily_row[DAILY_COLUMNS.index("營業額")] == 2755
        assert daily_row[DAILY_COLUMNS.index("毛銷售額(改價前)")] == 2400
        assert daily_row[DAILY_COLUMNS.index("點數折抵")] == 360

        placeholders = {p.sku: p for p in db.scalars(select(Product).where(Product.status == "deleted"))}
        assert set(placeholders) == {"QA-UNKNOWN", "LEGACY-NO-SKU"}
        assert all(p.deleted for p in placeholders.values())
        # 歷史訂單不扣庫存、不寫庫存異動、不改累計消費。
        assert db.scalar(select(func.count()).select_from(InventoryMovement)) == 0
        assert db.scalar(select(func.count()).select_from(ProductInventory)) == 0
        assert {c.total_spent for c in db.scalars(select(Customer))} == {0}
    engine.dispose()

    code, out, err, _ = _run(db_url, xlsx, *ORDER_ARGS, "--execute", stdin_text=_target(db_url) + "\n")
    assert code == 0, err
    assert "不變（已匯入過） 3" in out
    assert "orders_created" not in out and "placeholder_products_created" not in out
    engine = create_engine(db_url)
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(CheckoutOrder)) == 3
    engine.dispose()


def test_orders_reject_number_used_by_new_system_and_missing_online_store(tmp_path, db_url):
    from src.models.checkout import CheckoutOrder
    from src.models.system import StoreBranch

    engine = create_engine(db_url)
    with Session(engine) as db:
        db.add(StoreBranch(name="QA 本店", is_default=True, inventory_location_id="loc-qa-2",
                           returned_inventory_location_id="loc-qa-def", preorder_inventory_location_id="loc-qa-2"))
        db.add(CheckoutOrder(
            id="ord-new", order_number="PAY-20260301-0004", branch_id="QA 本店", branch_name="QA 本店",
            cashier_id="acc-real", cashier_name="店員", status="completed", items_subtotal=0, discount_amount=0,
            shipping_fee=0, total_amount=0, business_date=T0.date(),
        ))
        db.commit()
    engine.dispose()
    xlsx = _orders_workbook(tmp_path)
    code, out, err, report = _run(db_url, xlsx, *ORDER_ARGS)
    assert code == 0, err
    rows = {r["key"]: r for r in _report(report) if r["entity"] == "orders"}
    assert rows["PAY-20260301-0004"]["action"] == "reject"
    assert "單號已被新系統的訂單使用" in rows["PAY-20260301-0004"]["messages"]
    assert rows["PAY-20260301-0002"]["action"] == "reject"
    assert "找不到官網門市" in rows["PAY-20260301-0002"]["messages"]
    assert "Transaction_Log 第" in out  # 失敗清單列出被拒絕的單


def test_fallback_to_first_store_when_no_default_store(tmp_path, db_url):
    from src.models.checkout import CheckoutOrder
    from src.models.system import StoreBranch

    engine = create_engine(db_url)
    with Session(engine) as db:
        db.add_all(
            [
                StoreBranch(
                    name="B 門市", is_default=False, created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                    inventory_location_id="loc-qa-2",
                    returned_inventory_location_id="loc-qa-2", preorder_inventory_location_id="loc-qa-2",
                ),
                StoreBranch(
                    name="A 門市", is_default=False, created_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
                    inventory_location_id="loc-qa-2",
                    returned_inventory_location_id="loc-qa-def", preorder_inventory_location_id="loc-qa-2",
                ),
                StoreBranch(
                    name="官網", is_default=False, created_at=datetime(2026, 1, 3, tzinfo=timezone.utc),
                    inventory_location_id="loc-qa-2",
                    returned_inventory_location_id="loc-qa-def", preorder_inventory_location_id="loc-qa-2",
                ),
            ]
        )
        db.commit()
    engine.dispose()

    defects_xlsx = _default_workbook(tmp_path)
    code, out, err, _ = _run(db_url, defects_xlsx, "--only", "products,defects")
    assert code == 0, err
    assert "瑕疵退貨點：QA 門市 (loc-qa-2)" in out

    xlsx = _orders_workbook(tmp_path)
    code, out, err, _ = _run(db_url, xlsx, *ORDER_ARGS, "--execute", stdin_text=_target(db_url) + "\n")
    assert code == 0, err
    engine = create_engine(db_url)
    with Session(engine) as db:
        orders = {o.order_number: o for o in db.scalars(select(CheckoutOrder))}
        assert orders["PAY-20260301-0001"].branch_name == "B 門市"
        assert orders["PAY-20260301-0004"].branch_name == "B 門市"
        assert orders["PAY-20260301-0002"].branch_name == "官網"
    engine.dispose()


def test_orders_blank_date_defaults_to_epoch_zero_with_warning(tmp_path, db_url):
    from src.models.checkout import CheckoutOrder

    _add_stores(db_url)
    xlsx = _workbook(
        tmp_path / "blank_date.xlsx",
        products=[_product("QA-SKU-1")],
        orders=[
            _txn("PAY-NODATE-0001", 1, "QA-SKU-1", -1, 500, 500, "現金", date=None),
            _txn("PAY-NODATE-0001", 2, "QA-SKU-1", -1, 500, 500, "現金", date=None),
        ],
    )
    code, out, err, report = _run(
        db_url, xlsx, "--only", "products,orders", "--execute", stdin_text=_target(db_url) + "\n"
    )
    assert code == 0, err
    assert "orders_created=1" in out
    assert "沒有交易日期，改用 1970/01/01" in out
    order_rows = [r for r in _report(report) if r["entity"] == "orders"]
    assert len(order_rows) == 1
    assert order_rows[0]["action"] == "create"
    assert "ERROR：" not in order_rows[0]["messages"]
    assert "WARNING：沒有交易日期，改用 1970/01/01" in order_rows[0]["messages"]
    assert "WARNING：第 2 列：交易日期空白" in order_rows[0]["messages"]

    engine = create_engine(db_url)
    with Session(engine) as db:
        order = db.scalar(select(CheckoutOrder).where(CheckoutOrder.order_number == "PAY-NODATE-0001"))
        assert order is not None
        assert order.created_at.replace(tzinfo=timezone.utc) == datetime(1970, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        assert order.created_at.replace(tzinfo=timezone.utc).timestamp() == 0
        assert order.business_date.isoformat() == "1970-01-01"
    engine.dispose()


def test_orders_blank_date_and_revenue_headers_fallback_to_col_a_and_o(tmp_path, db_url):
    from src.models.checkout import CheckoutOrder

    _add_stores(db_url)
    path = tmp_path / "blank_headers.xlsx"
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    ws_p = wb.create_sheet("Product_Master")
    ws_p.append(PRODUCT_HEADER)
    ws_p.append(_product("QA-SKU-1"))
    ws_t = wb.create_sheet("Transaction_Log")
    blank_header = list(TXN_HEADER)
    blank_header[0] = None   # A 欄（Transaction_Date）標題空白
    blank_header[14] = None  # O 欄（舊系統營收欄 `）標題空白
    ws_t.append(blank_header)
    ws_t.append(_txn("PAY-20260301-0099", 1, "QA-SKU-1", -2, 500, 500, "現金"))
    wb.save(path)

    code, out, err, report = _run(
        db_url, path, "--only", "products,orders", "--execute", stdin_text=_target(db_url) + "\n"
    )
    assert code == 0, err
    assert "orders_created=1" in out
    assert "匯入差額 0" in out
    order_rows = [r for r in _report(report) if r["entity"] == "orders"]
    assert len(order_rows) == 1
    assert order_rows[0]["action"] == "create"
    assert order_rows[0]["messages"] == ""

    engine = create_engine(db_url)
    with Session(engine) as db:
        order = db.scalar(select(CheckoutOrder).where(CheckoutOrder.order_number == "PAY-20260301-0099"))
        assert order is not None
        assert order.created_at.replace(tzinfo=timezone.utc) == datetime(2026, 3, 1, 2, 30, tzinfo=timezone.utc)
        assert order.business_date.isoformat() == "2026-03-01"
    engine.dispose()


def test_orders_missing_time_falls_back_to_order_number(tmp_path, db_url):
    from src.models.checkout import CheckoutOrder

    _add_stores(db_url)
    xlsx = _workbook(
        tmp_path / "missing_time.xlsx",
        products=[_product("QA-SKU-1")],
        orders=[
            # 有日期但缺少時分秒（00:00:00）→ 用單號的 20:09 補齊時分秒，保留原日期
            _txn("PAY-20261205-2009", 1, "QA-SKU-1", -1, 500, 500, "現金", date=datetime(2026, 12, 5, 0, 0, 0)),
            # 交易日期完全空白，但單號含日期與時間 → 用單號時間 2026/10/23 15:05
            _txn("PAY-20261023-1505", 1, "QA-SKU-1", -1, 500, 500, "現金", date=None),
            # 缺少時分秒但單號後四碼非合法時間（99:99）→ 維持 00:00:00
            _txn("PAY-20261205-9999", 1, "QA-SKU-1", -1, 500, 500, "現金", date=datetime(2026, 12, 5, 0, 0, 0)),
        ],
    )
    code, out, err, report = _run(
        db_url, xlsx, "--only", "products,orders", "--execute", stdin_text=_target(db_url) + "\n"
    )
    assert code == 0, err
    assert "orders_created=3" in out

    by_key = {r["key"]: r for r in _report(report) if r["entity"] == "orders"}
    assert "WARNING：交易時間缺少時分秒，改用單號時間補齊" in by_key["PAY-20261205-2009"]["messages"]
    assert "WARNING：沒有交易日期，改用單號時間" in by_key["PAY-20261023-1505"]["messages"]
    assert "改用單號時間" not in by_key["PAY-20261205-9999"]["messages"]

    engine = create_engine(db_url)
    with Session(engine) as db:
        orders = {o.order_number: o for o in db.scalars(select(CheckoutOrder))}
        # 台北 2026-12-05 20:09 → UTC 2026-12-05 12:09
        o1 = orders["PAY-20261205-2009"]
        assert o1.created_at.replace(tzinfo=timezone.utc) == datetime(2026, 12, 5, 12, 9, 0, tzinfo=timezone.utc)
        assert o1.business_date.isoformat() == "2026-12-05"
        # 台北 2026-10-23 15:05 → UTC 2026-10-23 07:05
        o2 = orders["PAY-20261023-1505"]
        assert o2.created_at.replace(tzinfo=timezone.utc) == datetime(2026, 10, 23, 7, 5, 0, tzinfo=timezone.utc)
        assert o2.business_date.isoformat() == "2026-10-23"
        # 台北 2026-12-05 00:00 → UTC 2026-12-04 16:00
        o3 = orders["PAY-20261205-9999"]
        assert o3.created_at.replace(tzinfo=timezone.utc) == datetime(2026, 12, 4, 16, 0, 0, tzinfo=timezone.utc)
        assert o3.business_date.isoformat() == "2026-12-05"
    engine.dispose()
