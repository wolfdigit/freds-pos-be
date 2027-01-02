#!/usr/bin/env python3
"""把舊系統（Google Sheets）匯出的 Excel 匯入 Fred's POS 資料庫，正式切換時使用。

預設是試跑（dry-run）：讀 Excel、比對資料庫、印出匯總報告（每種資料新增／更新／不變／拒絕幾筆、
拒絕原因與提醒、逐列列出失敗的列），並把逐列結果寫成 CSV 報告，不會寫入任何資料。
加上 --execute 才會寫入，而且必須手動輸入畫面顯示的「帳號@host:port/資料庫名稱」確認（例如 postgres.abcd1234fake@db.example.com:6543/postgres）。
全部寫入在同一個交易裡，任何錯誤都整批復原。寫入完成後會再印一次匯入結果。沒有略過確認的開關。

可以重複執行（冪等）：
  products   商品（Product_Master）。以「貨號 SKU」完全相同為鍵：沒有就新增，有就更新
             品名、品牌、條碼、售價（MSRP）；備註欄有值才更新備註。不會刪除資料庫裡多的商品。
             貨號空白 → 拒絕；品名空白 → 用貨號並提醒；品牌空白 → 「無」；
             條碼空白 → 「00000000」；售價空白 → 0。
  stock      庫存（Inventory_Snapshot 的 Current_Stock）。寫到 --location（預設系統地點「公司總倉」），
             「設定成」檔案裡的數量（不是加上去），所以重跑不會重複加庫存。
             有變動的才寫一筆庫存異動（類別「匯入」），可在庫存紀錄查到。
  defects    瑕疵庫存（Defect_Log）。依貨號加總數量，「設定成」預設退貨點的庫存：預設門市（找不到時
             取最早建立的門市）綁定的退貨地點，找不到時用系統地點「退貨品」（可用 --defect-location 指定）。
  customers  會員（Customer_Master）。以正規化後的手機號碼為鍵：沒有就新增，有就更新姓名、
             email、備註。沒有手機的會員依工作表順序填入不重複的假號 00000001、00000002…
             （跳過資料庫已用的號碼），並在報告裡提醒；重跑時用「姓名完全相同」對回原本的假號。
             共用同一個 email 的會員全部拒絕並列在報告裡。會員等級（normal）與累計消費不會被改動。
  orders     歷史結帳單（Transaction_Log）。一個 Order_Group_ID 一張單（空白時用 Order_ID），
             單號沿用舊系統編號，重跑時已存在的單「不變」。渠道「官網」→ 官網門市（--online-store），
             其他（門市、Wholesale-Pre）→ 預設門市（找不到時自動套用最早建立的門市）。時間視為台北時間換成 UTC，營業日用台北日期；交易日期空白預設填入 Unix epoch 0（1970/01/01）並提醒。
             付款方式：現金→現金支付、LinePay→LINE Pay、刷卡→信用卡付款、官網刷卡結帳→官網刷卡、
             官網貨到付款／賣貨便→貨到付款、匯款(中信)→中信轉帳、匯款(聯邦)→聯邦轉帳；
             同一張單依付款方式加總（含該列運費）。Unpaid、Cancelled、數量空白的品項略過；
             待出貨（Shipping_Status = Pending）的單照樣匯入成完成單，備註寫「待出貨」。
             備註有「(點數折抵)」且成交價 ≤ 原價 − 360 的品項標記點數折抵；其他低於建議價的品項記為
             手動改價；高於建議價記為手動改價（加價，折讓為負，原價維持建議價）。找不到的貨號建立隱藏（已刪除狀態）的佔位商品，
             沒有貨號的品項記在佔位商品 LEGACY-NO-SKU。收銀員 id 固定 legacy-import，名稱用建檔人。
             不扣庫存、不寫庫存異動、不改會員累計消費。

不會匯入：PreOrder_Log（預購）、
Shipment_Log（進貨）、User_Master（帳號；登入帳號由 oauth_account 管理）、System_Config、點數。
不會建立門市、庫存地點，也不會改門市商品清單（store_product / product_scope）。

有被拒絕的列時，--execute 預設不寫入；確認報告後要略過那些列，請加上 --allow-rejects。

選項：
  FILE                        舊系統匯出的 .xlsx
  --only products,stock       指定範圍（可重複、可用逗號分隔；預設 products,stock,defects,customers,orders）
  --location ID或名稱          庫存要寫入的庫存地點（預設系統地點「公司總倉」）
  --defect-location ID或名稱   瑕疵庫存要寫入的地點（預設：預設門市的退貨地點）
  --negative-stock MODE       舊系統庫存為負數時：zero（預設，設為 0）、keep（照寫負數）、skip（不動）
  --vip-price-column COL      要寫進 VIP 價的欄位：none（預設，不寫）、Price_A_Std、Price_A_Bulk、Price_B
  --default-brand NAME        品牌空白時用的品牌（預設「無」）
  --default-barcode CODE      條碼空白時用的條碼（預設「00000000」）
  --no-customer-note          不把舊系統等級／群組／運費設定寫進會員備註
  --operator NAME             寫進 created_by / 庫存異動操作人（預設「舊系統匯入」）
  --report PATH               逐列報告 CSV 路徑（預設 legacy_import_report_YYYYMMDD-HHMMSS.csv）
  --show-warnings             畫面上也逐列列出有提醒的列（預設只在 CSV）
  --online-store NAME         渠道「官網」的訂單要記在哪個門市（預設「官網」）
  --allow-rejects             有被拒絕的列時仍寫入其他列
  --execute                   真正寫入（預設試跑）

Excel 裡沒有時區的時間（Entry_Time）視為台北時間，換成 UTC 存進 created_at。

連線字串優先順序：--url ＞ --env-file PATH ＞ 環境變數 SQLALCHEMY_DATABASE_URI 或
DATABASE_URL ＞ 專案根目錄的 .env。畫面與紀錄不會顯示資料庫密碼。

用法：
  python scripts/import_legacy_excel.py old.xlsx
  python scripts/import_legacy_excel.py old.xlsx --env-file .env.prod
  python scripts/import_legacy_excel.py old.xlsx --env-file .env.prod --allow-rejects --execute
  python scripts/import_legacy_excel.py old.xlsx --only products,customers --show-warnings
  python scripts/import_legacy_excel.py old.xlsx --location 公司總倉 --defect-location 退貨品 --report report.csv
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, TextIO, Tuple

_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from clear_db import (  # noqa: E402
    _read_line,
    confirmation_target,
    parse_only_values,
    redact_database_url,
    resolve_database_url,
)
from src.core.timeutil import TAIPEI  # noqa: E402
from src.models.customer import Customer  # noqa: E402
from src.models.location import InventoryLocation  # noqa: E402
from src.models.product import Product, ProductInventory  # noqa: E402
from src.services.phone import normalize_phone, trim_display_phone  # noqa: E402
from src.services.inventory_service import _write_movement  # noqa: E402
from src.services.product_service import normalize_sku  # noqa: E402
from src.services.store_product_import_service import _int, _text  # noqa: E402
import legacy_import_orders as orders_mod  # noqa: E402

ENTITIES = ["products", "stock", "defects", "customers", "orders"]
NEGATIVE_MODES = ["zero", "keep", "skip"]
VIP_COLUMNS = ["none", "Price_A_Std", "Price_A_Bulk", "Price_B"]
DEFAULT_OPERATOR = "舊系統匯入"
IMPORT_SOURCE_TYPE = "import"
SKIPPED_SHEETS = {
    "PreOrder_Log": "預購不匯入",
    "Shipment_Log": "進貨紀錄不匯入（庫存以 Inventory_Snapshot 為準）",
    "User_Master": "帳號不匯入（登入帳號由 oauth_account 管理）",
    "Brand": "品牌清單只用來提示",
    "System_Config": "設定不匯入",
    "System_Dashboard": "儀表板不匯入",
    "Sheet0": "欄位說明不匯入",
}
_SKU_MAX, _NAME_MAX, _BRAND_MAX, _BARCODE_MAX = 128, 256, 128, 128
_CUST_NAME_MAX, _EMAIL_MAX, _PHONE_MAX = 256, 256, 64
_CHUNK = 500
_PLACEHOLDER = re.compile(r"^[\s\-_/.#*0]*$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# ---- 讀 Excel ------------------------------------------------------------


@dataclass
class RowMessages:
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


@dataclass
class ProductRow(RowMessages):
    row: int = 0
    sku: Optional[str] = None
    barcode: Optional[str] = None
    brand: Optional[str] = None
    name: Optional[str] = None
    list_price: Optional[int] = None
    vip_price: Optional[int] = None
    note: Optional[str] = None
    created_at: Optional[datetime] = None
    action: str = "create"
    product_id: Optional[str] = None
    diffs: List[str] = field(default_factory=list)


@dataclass
class StockRow(RowMessages):
    row: int = 0
    sku: Optional[str] = None
    quantity: Optional[int] = None
    target: Optional[int] = None
    old_qty: int = 0
    action: str = "set"
    product_id: Optional[str] = None


@dataclass
class CustomerRow(RowMessages):
    row: int = 0
    name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    note: Optional[str] = None
    created_at: Optional[datetime] = None
    action: str = "create"
    customer_id: Optional[str] = None
    diffs: List[str] = field(default_factory=list)
    placeholder_phone: bool = False


@dataclass
class LegacyData:
    file_name: str
    products: List[ProductRow] = field(default_factory=list)
    stock: List[StockRow] = field(default_factory=list)
    defects: List[StockRow] = field(default_factory=list)
    customers: List[CustomerRow] = field(default_factory=list)
    order_lines: list = field(default_factory=list)
    brand_list: List[str] = field(default_factory=list)
    other_sheets: Dict[str, int] = field(default_factory=dict)
    missing_sheets: List[str] = field(default_factory=list)


def _header_index(header: Sequence[object]) -> Dict[str, int]:
    """欄名 → 欄位位置。只取括號前的英文欄名，例如「備註 (Note)」也接受 Note。"""
    index: Dict[str, int] = {}
    for i, raw in enumerate(header):
        if raw is None:
            continue
        name = str(raw).strip()
        if not name:
            continue
        keys = {name, name.split("(")[0].strip()}
        m = re.search(r"\(([^)]*)\)", name)
        if m:
            keys.add(m.group(1).strip())
        for key in keys:
            index.setdefault(key.lower(), i)
    return index


def _cell(values: Sequence[object], index: Dict[str, int], *names: str) -> object:
    for name in names:
        i = index.get(name.lower())
        if i is not None and i < len(values):
            return values[i]
    return None


def _is_blank_row(values: Sequence[object]) -> bool:
    return all(v is None or (isinstance(v, str) and not v.strip()) for v in values)


def _taipei_to_utc(value: object) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=TAIPEI)
    return value.astimezone(timezone.utc)


def _clean_barcode(value: object) -> Optional[str]:
    text = _text(value)  # type: ignore[arg-type]
    if text is None or _PLACEHOLDER.match(text):
        return None
    return text


def _too_long(label: str, value: Optional[str], limit: int) -> Optional[str]:
    if value is not None and len(value) > limit:
        return f"{label}超過 {limit} 個字"
    return None


def _sheet_rows(wb, name: str) -> Optional[Tuple[Sequence[object], List[Tuple[int, Sequence[object]]]]]:
    if name not in wb.sheetnames:
        return None
    rows = wb[name].iter_rows(values_only=True)
    header = next(rows, None) or ()
    data = []
    for offset, values in enumerate(rows, start=2):
        if values is None or _is_blank_row(values):
            continue
        data.append((offset, values))
    return header, data


def read_workbook(
    path: Path,
    *,
    vip_price_column: str = "none",
    default_brand: str = "無",
    default_barcode: str = "00000000",
    customer_note: bool = True,
) -> LegacyData:
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        data = LegacyData(file_name=path.name)
        for sheet in ("Product_Master", "Inventory_Snapshot", "Defect_Log", "Customer_Master", "Transaction_Log"):
            if sheet not in wb.sheetnames:
                data.missing_sheets.append(sheet)

        brand_sheet = _sheet_rows(wb, "Brand")
        if brand_sheet:
            data.brand_list = sorted({t for _, v in brand_sheet[1] if (t := _text(v[0]))})  # type: ignore[arg-type]

        products = _sheet_rows(wb, "Product_Master")
        if products:
            data.products = _read_products(products, vip_price_column, default_brand, default_barcode)

        stock = _sheet_rows(wb, "Inventory_Snapshot")
        if stock:
            data.stock = _read_stock(stock)

        defects = _sheet_rows(wb, "Defect_Log")
        if defects:
            data.defects = _read_defects(defects)

        customers = _sheet_rows(wb, "Customer_Master")
        if customers:
            data.customers = _read_customers(customers, customer_note)

        orders = _sheet_rows(wb, "Transaction_Log")
        if orders:
            data.order_lines = orders_mod.read_orders(orders)

        for name in wb.sheetnames:
            if name in ("Product_Master", "Inventory_Snapshot", "Defect_Log", "Customer_Master", "Transaction_Log"):
                continue
            rows = _sheet_rows(wb, name)
            data.other_sheets[name] = len(rows[1]) if rows else 0
        return data
    finally:
        wb.close()


def _read_products(sheet, vip_price_column, default_brand, default_barcode) -> List[ProductRow]:
    header, rows = sheet
    idx = _header_index(header)
    result: List[ProductRow] = []
    for row_no, values in rows:
        raw_sku = _cell(values, idx, "SKU")
        r = ProductRow(row=row_no)
        r.sku = _text(raw_sku)  # type: ignore[arg-type]
        r.name = _text(_cell(values, idx, "Item_Name"))  # type: ignore[arg-type]
        r.brand = _text(_cell(values, idx, "Brand"))  # type: ignore[arg-type]
        r.barcode = _clean_barcode(_cell(values, idx, "Barcode"))
        r.note = _text(_cell(values, idx, "Note", "備註"))  # type: ignore[arg-type]
        r.created_at = _taipei_to_utc(_cell(values, idx, "Entry_Time"))
        if all(v is None for v in (r.sku, r.name, r.brand, r.barcode)) and _cell(values, idx, "MSRP") is None:
            continue

        if not r.sku:
            r.errors.append("貨號（SKU）空白")
        elif isinstance(raw_sku, (int, float)):
            r.warnings.append("貨號在 Excel 是數字格式；若原本有前導 0 已經遺失")
        if not r.name and r.sku:
            r.name = r.sku
            r.warnings.append("品名空白，改用貨號當品名")
        if not r.brand:
            r.brand = default_brand
            r.warnings.append(f"品牌空白，改用「{default_brand}」")
        if not r.barcode:
            r.barcode = default_barcode
            r.warnings.append(f"條碼空白，改用「{default_barcode}」")

        price, err = _int(_cell(values, idx, "MSRP"), "售價（MSRP）")  # type: ignore[arg-type]
        if err:
            r.errors.append(err)
        elif price is None:
            r.list_price = 0
            r.warnings.append("售價（MSRP）空白，設為 0")
        elif price < 0:
            r.errors.append("售價（MSRP）不可為負數")
        else:
            r.list_price = price
            if price == 0:
                r.warnings.append("售價（MSRP）為 0")

        if vip_price_column != "none":
            vip, err = _int(_cell(values, idx, vip_price_column), vip_price_column)  # type: ignore[arg-type]
            if err:
                r.errors.append(err)
            elif vip is not None and vip < 0:
                r.errors.append(f"{vip_price_column} 不可為負數")
            elif vip:
                r.vip_price = vip

        for msg in (
            _too_long("貨號", r.sku, _SKU_MAX),
            _too_long("品名", r.name, _NAME_MAX),
            _too_long("品牌", r.brand, _BRAND_MAX),
            _too_long("條碼", r.barcode, _BARCODE_MAX),
        ):
            if msg:
                r.errors.append(msg)
        result.append(r)

    # 檔案內重複貨號：每一列都拒絕。正規化後相同只警告（與門市商品匯入一致）。
    by_sku: Dict[str, List[int]] = defaultdict(list)
    by_norm: Dict[str, set] = defaultdict(set)
    by_barcode: Dict[str, List[int]] = defaultdict(list)
    for r in result:
        if r.sku:
            by_sku[r.sku].append(r.row)
            by_norm[normalize_sku(r.sku)].add(r.sku)
        if r.barcode:
            by_barcode[r.barcode].append(r.row)
    for r in result:
        if r.sku and len(by_sku[r.sku]) > 1:
            r.errors.append("貨號在檔案中重複（第 " + "、".join(map(str, by_sku[r.sku])) + " 列）")
        if r.sku:
            others = sorted(by_norm[normalize_sku(r.sku)] - {r.sku})
            if others:
                r.warnings.append("與檔案中的貨號 " + "、".join(others) + " 只差大小寫或符號")
        if r.barcode and r.barcode != default_barcode and len(by_barcode[r.barcode]) > 1:
            rows = [n for n in by_barcode[r.barcode] if n != r.row]
            r.warnings.append("條碼與檔案第 " + "、".join(map(str, rows)) + " 列相同")
    return result


def _read_stock(sheet) -> List[StockRow]:
    header, rows = sheet
    idx = _header_index(header)
    sku_col = idx.get("sku", 0)  # 舊系統這張表的 A 欄沒有標題，就是貨號
    result: List[StockRow] = []
    for row_no, values in rows:
        sku = _text(values[sku_col] if sku_col < len(values) else None)  # type: ignore[arg-type]
        if not sku:
            continue  # 公式往下拉出來的空白列
        r = StockRow(row=row_no, sku=sku)
        qty, err = _int(_cell(values, idx, "Current_Stock"), "目前庫存（Current_Stock）")  # type: ignore[arg-type]
        if err:
            r.errors.append(err)
        elif qty is None:
            r.errors.append("目前庫存（Current_Stock）空白")
        else:
            r.quantity = qty
            total_in, _ = _int(_cell(values, idx, "Total_In"), "")  # type: ignore[arg-type]
            total_out, _ = _int(_cell(values, idx, "Total_Out"), "")  # type: ignore[arg-type]
            if total_in is not None and total_out is not None and total_in - total_out != qty:
                r.warnings.append(f"Current_Stock {qty} ≠ Total_In {total_in} − Total_Out {total_out}")
        result.append(r)
    counts = Counter(r.sku for r in result)
    for r in result:
        if counts[r.sku] > 1:
            r.errors.append("貨號在庫存表中重複")
    return result


def _read_defects(sheet) -> List[StockRow]:
    """瑕疵數量依貨號加總，之後「設定成」退貨點的庫存（不是相加），重跑不會重複。"""
    header, rows = sheet
    idx = _header_index(header)
    by_sku: Dict[str, StockRow] = {}
    result: List[StockRow] = []
    for row_no, values in rows:
        sku = _text(_cell(values, idx, "SKU"))  # type: ignore[arg-type]
        qty, err = _int(_cell(values, idx, "Qty"), "數量（Qty）")  # type: ignore[arg-type]
        if not sku:
            bad = StockRow(row=row_no)
            bad.errors.append("貨號（SKU）空白")
            result.append(bad)
            continue
        if err or qty is None or qty <= 0:
            bad = StockRow(row=row_no, sku=sku)
            bad.errors.append(err or "數量（Qty）必須是正整數")
            result.append(bad)
            continue
        r = by_sku.get(sku)
        if r is None:
            r = StockRow(row=row_no, sku=sku, quantity=0)
            by_sku[sku] = r
            result.append(r)
        else:
            r.warnings.append(f"同一貨號另有第 {row_no} 列，數量合併")
        r.quantity = (r.quantity or 0) + qty
    return result


def _fix_phone(raw: object) -> Tuple[Optional[str], Optional[str]]:
    if raw is None:
        return None, None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        digits = _text(raw)  # type: ignore[arg-type]
        if digits and len(digits) == 9 and digits.startswith("9"):
            return "0" + digits, "手機在 Excel 是數字格式，已補回開頭的 0"
        return digits, None
    text = str(raw).strip()
    return (trim_display_phone(text) if text else None), None


def _read_customers(sheet, customer_note: bool) -> List[CustomerRow]:
    header, rows = sheet
    idx = _header_index(header)
    result: List[CustomerRow] = []
    for row_no, values in rows:
        r = CustomerRow(row=row_no)
        r.name = _text(_cell(values, idx, "Customer_Name"))  # type: ignore[arg-type]
        phone, warn = _fix_phone(_cell(values, idx, "Phone"))
        r.phone = phone
        if warn:
            r.warnings.append(warn)
        email = _text(_cell(values, idx, "Email"))  # type: ignore[arg-type]
        r.email = email.lower() if email else None
        r.created_at = _taipei_to_utc(_cell(values, idx, "Entry_Time"))
        if customer_note:
            parts = []
            for label, col in (
                ("舊系統等級", "Tier"),
                ("群組", "Customer_Group"),
                ("預設運費", "Default_Shipping_Fee"),
                ("免運門檻", "Free_Shipping_Threshold"),
                ("常用物流", "Preferred_Logistics"),
            ):
                value = _text(_cell(values, idx, col))  # type: ignore[arg-type]
                if value is not None:
                    parts.append(f"{label}：{value}")
            r.note = "；".join(parts) or None

        if not r.name:
            r.errors.append("姓名空白")
        r.placeholder_phone = not r.phone
        if r.email and not _EMAIL_RE.match(r.email):
            r.errors.append("email 格式不正確")
        for msg in (
            _too_long("姓名", r.name, _CUST_NAME_MAX),
            _too_long("手機", r.phone, _PHONE_MAX),
            _too_long("email", r.email, _EMAIL_MAX),
        ):
            if msg:
                r.errors.append(msg)
        result.append(r)

    phones = Counter(r.phone for r in result if r.phone)
    emails = Counter(r.email for r in result if r.email)
    nameless_phone = Counter(r.name for r in result if r.placeholder_phone and r.name)
    for r in result:
        if r.placeholder_phone and r.name and nameless_phone[r.name] > 1:
            r.errors.append("手機空白且姓名在檔案中重複，無法辨識是哪一位")
    for r in result:
        if r.phone and phones[r.phone] > 1:
            r.errors.append("手機在檔案中重複")
        if r.email and emails[r.email] > 1:
            r.errors.append("email 在檔案中重複（共用同一個 email 的會員都不匯入）")
    return result


# ---- 比對資料庫 ----------------------------------------------------------


@dataclass
class Plan:
    entities: List[str]
    location: Optional[InventoryLocation]
    negative_stock: str
    vip_price_column: str
    products: List[ProductRow]
    stock: List[StockRow]
    customers: List[CustomerRow]
    defects: List[StockRow] = field(default_factory=list)
    defect_location: Optional[InventoryLocation] = None
    orders: list = field(default_factory=list)
    order_lines: list = field(default_factory=list)
    placeholders: Dict[str, str] = field(default_factory=dict)

    def rows_for(self, entity: str) -> list:
        return {
            "products": self.products,
            "stock": self.stock,
            "defects": self.defects,
            "customers": self.customers,
            "orders": self.orders,
        }[entity]

    def summary(self) -> Dict[str, Counter]:
        result: Dict[str, Counter] = {}
        if "products" in self.entities:
            result["products"] = Counter(r.action for r in self.products)
        if "stock" in self.entities:
            result["stock"] = Counter(r.action for r in self.stock)
        if "defects" in self.entities:
            result["defects"] = Counter(r.action for r in self.defects)
        if "customers" in self.entities:
            result["customers"] = Counter(r.action for r in self.customers)
        if "orders" in self.entities:
            result["orders"] = Counter(g.action for g in self.orders)
        return result

    def rejected(self) -> int:
        return sum(c.get("reject", 0) for c in self.summary().values())


def _chunks(values: Sequence[str]) -> Iterable[Sequence[str]]:
    for start in range(0, len(values), _CHUNK):
        yield values[start : start + _CHUNK]


def find_location(db: Session, key: str) -> Optional[InventoryLocation]:
    loc = db.get(InventoryLocation, key)
    if loc is None:
        loc = db.scalar(select(InventoryLocation).where(InventoryLocation.name == key))
    return loc


def find_defect_location(db: Session, key: Optional[str]) -> Optional[InventoryLocation]:
    """瑕疵庫存要放的退貨點。沒指定時：預設門市（沒有時取最早建立的門市）綁定的退貨地點，再來是系統地點「退貨品」。"""
    if key:
        return find_location(db, key)
    from src.models.system import StoreBranch

    store = db.scalar(
        select(StoreBranch)
        .where(StoreBranch.is_default.is_(True))
        .order_by(StoreBranch.created_at, StoreBranch.name)
    )
    if store is None:
        store = db.scalar(select(StoreBranch).order_by(StoreBranch.created_at, StoreBranch.name))
    if store is not None:
        loc = db.get(InventoryLocation, store.returned_inventory_location_id)
        if loc is not None:
            return loc
    return db.scalar(select(InventoryLocation).where(InventoryLocation.system_role == "defective"))


def build_plan(
    db: Session,
    data: LegacyData,
    entities: Sequence[str],
    *,
    location: Optional[InventoryLocation],
    negative_stock: str = "zero",
    vip_price_column: str = "none",
    defect_location: Optional[InventoryLocation] = None,
    online_store: str = "官網",
) -> Plan:
    # 每次重新規劃都從讀檔結果複製，避免上一次規劃留下的狀態。
    import copy

    products = copy.deepcopy(data.products)
    stock = copy.deepcopy(data.stock)
    customers = copy.deepcopy(data.customers)
    defects = copy.deepcopy(data.defects)
    plan = Plan(
        list(entities), location, negative_stock, vip_price_column, products, stock, customers,
        defects=defects, defect_location=defect_location,
    )

    existing: Dict[str, Product] = {}
    wanted = sorted({r.sku for r in products + stock + defects if r.sku})  # type: ignore[operator]
    for chunk in _chunks(wanted):
        for p in db.scalars(select(Product).where(Product.sku.in_(list(chunk)))).all():
            existing[p.sku] = p

    if "products" in entities:
        _plan_products(db, plan, existing, data.brand_list)
    if "stock" in entities:
        _plan_stock(db, plan, existing, plan.stock, location, plan.negative_stock)
    if "defects" in entities:
        _plan_stock(db, plan, existing, plan.defects, defect_location, "zero")
    if "customers" in entities:
        _plan_customers(db, plan)
    if "orders" in entities:
        _plan_orders(db, plan, data, online_store)
    return plan


def _plan_orders(db: Session, plan: Plan, data: LegacyData, online_store: str) -> None:
    import copy

    lines = copy.deepcopy(data.order_lines)
    importing_products = "products" in plan.entities
    ok = {r.sku for r in plan.products if r.sku and r.action in ("create", "update", "unchanged")} if importing_products else set()
    rejected = {r.sku for r in plan.products if r.sku and r.action == "reject"} if importing_products else set()
    rejected -= ok
    candidates = sorted({ln.customer for ln in lines if ln.customer})
    names: Counter = Counter()
    for chunk in _chunks(candidates):
        names.update(db.scalars(select(Customer.name).where(Customer.name.in_(list(chunk)))).all())
    if "customers" in plan.entities:
        names.update(r.name for r in plan.customers if r.action == "create" and r.name)
    ctx = orders_mod.resolve_stores(db, online_store)
    plan.orders, plan.placeholders = orders_mod.plan_orders(
        db, lines, ctx, product_skus_ok=ok, product_skus_rejected=rejected, customer_names=dict(names)
    )
    plan.order_lines = lines


def _plan_products(db: Session, plan: Plan, existing: Dict[str, Product], brand_list: List[str]) -> None:
    db_brands = {b for b in db.scalars(select(Product.brand).distinct()).all() if b}
    known = set(brand_list) | db_brands
    file_brands = {r.brand for r in plan.products if r.brand}
    by_key: Dict[str, set] = defaultdict(set)
    for b in known | file_brands:
        by_key["".join(ch for ch in b.lower() if ch.isalnum())].add(b)

    new_norms = sorted({normalize_sku(r.sku) for r in plan.products if r.sku and r.sku not in existing})
    similar: Dict[str, List[str]] = defaultdict(list)
    for chunk in _chunks(new_norms):
        for p in db.scalars(select(Product).where(Product.normalized_sku.in_(list(chunk)))).all():
            similar[p.normalized_sku].append(p.sku)

    for r in plan.products:
        if r.brand:
            variants = sorted(by_key["".join(ch for ch in r.brand.lower() if ch.isalnum())] - {r.brand})
            if variants:
                r.warnings.append("品牌與 " + "、".join(variants) + " 只差大小寫或符號")
            elif brand_list and r.brand not in known and not any("品牌空白" in w for w in r.warnings):
                r.warnings.append("品牌不在 Brand 工作表")
        if r.errors:
            r.action = "reject"
            continue
        p = existing.get(r.sku or "")
        if p is None:
            others = [s for s in similar.get(normalize_sku(r.sku or ""), []) if s != r.sku]
            if others:
                r.warnings.append("與資料庫商品 " + "、".join(sorted(others)) + " 只差大小寫或符號，會另外新增")
            r.action = "create"
            continue
        if p.deleted or p.status == "deleted":
            r.errors.append("資料庫裡這個貨號的商品已刪除，請先恢復")
            r.action = "reject"
            continue
        r.product_id = p.id
        diffs = []
        for attr, value in (("name", r.name), ("brand", r.brand), ("barcode", r.barcode), ("list_price", r.list_price)):
            if value is not None and getattr(p, attr) != value:
                diffs.append(attr)
        if r.note is not None and p.note != r.note:
            diffs.append("note")
        if plan.vip_price_column != "none" and p.vip_price != r.vip_price:
            diffs.append("vip_price")
        r.diffs = diffs
        r.action = "update" if diffs else "unchanged"


def _plan_stock(
    db: Session,
    plan: Plan,
    existing: Dict[str, Product],
    rows: List[StockRow],
    loc: Optional[InventoryLocation],
    negative_stock: str,
) -> None:
    importing_products = "products" in plan.entities
    product_rows = {r.sku: r for r in plan.products}
    ids = [p.id for p in existing.values()]
    qty: Dict[str, int] = {}
    if loc is not None:
        for chunk in _chunks(ids):
            for inv in db.scalars(
                select(ProductInventory).where(
                    ProductInventory.location == loc.id, ProductInventory.product_id.in_(list(chunk))
                )
            ).all():
                qty[inv.product_id] = inv.quantity

    for r in rows:
        if loc is None:
            r.errors.append("沒有指定庫存地點")
        p = existing.get(r.sku or "")
        prow = product_rows.get(r.sku)
        if importing_products and prow is not None and prow.action == "reject":
            r.errors.append("商品列被拒絕，庫存不匯入")
        elif p is None and not (importing_products and prow is not None and prow.action == "create"):
            r.errors.append("找不到這個貨號的商品")
        elif p is not None and (p.deleted or p.status == "deleted"):
            r.errors.append("商品已刪除")
        if r.errors:
            r.action = "reject"
            continue
        r.product_id = p.id if p is not None else None
        r.old_qty = qty.get(p.id, 0) if p is not None else 0
        target = r.quantity or 0
        if target < 0:
            if negative_stock == "skip":
                r.warnings.append(f"舊系統庫存為負數（{target}），不更動")
                r.action = "skip"
                continue
            if negative_stock == "zero":
                r.warnings.append(f"舊系統庫存為負數（{target}），設為 0")
                target = 0
            else:
                r.warnings.append(f"舊系統庫存為負數（{target}），照寫負數")
        r.target = target
        r.action = "unchanged" if target == r.old_qty else "set"


PLACEHOLDER_PHONE_RE = re.compile(r"^0000\d{4}$")


def _is_placeholder_phone(phone: Optional[str]) -> bool:
    return bool(phone and PLACEHOLDER_PHONE_RE.match(phone))


def _plan_customers(db: Session, plan: Plan) -> None:
    def _row_normalized(phone: Optional[str]) -> str:
        return normalize_phone(phone or "") if phone else ""

    normalized_keys = sorted(
        {_row_normalized(r.phone) for r in plan.customers if r.phone}  # type: ignore[type-var]
    )
    emails = sorted({r.email for r in plan.customers if r.email})  # type: ignore[type-var]
    by_normalized: Dict[str, Customer] = {}
    by_email: Dict[str, Customer] = {}
    for chunk in _chunks(normalized_keys):
        for c in db.scalars(select(Customer).where(Customer.phone_normalized.in_(list(chunk)))).all():
            by_normalized[c.phone_normalized] = c
    for chunk in _chunks(emails):
        for c in db.scalars(select(Customer).where(Customer.email.in_(list(chunk)))).all():
            if c.email:
                by_email[c.email] = c
    # 沒有手機的會員：之前匯入時填的假號 0000NNNN，重跑時用「姓名完全相同」對回去。
    placeholder_by_name: Dict[str, List[Customer]] = defaultdict(list)
    used_phones = {r.phone for r in plan.customers if r.phone}  # type: ignore[type-var]
    for c in db.scalars(select(Customer).where(Customer.phone.like("0000____"))).all():
        used_phones.add(c.phone)
        if _is_placeholder_phone(c.phone):
            placeholder_by_name[c.name].append(c)
    next_number = 1

    def _next_placeholder() -> str:
        nonlocal next_number
        while True:
            candidate = f"{next_number:08d}"
            next_number += 1
            if candidate not in used_phones:
                used_phones.add(candidate)
                return candidate

    for r in plan.customers:
        if r.errors:
            r.action = "reject"
            continue
        if r.placeholder_phone:
            matches = placeholder_by_name.get(r.name or "", [])
            if len(matches) > 1:
                r.errors.append("資料庫裡有多位同名的假號會員，無法辨識")
                r.action = "reject"
                continue
            if matches:
                r.phone = matches[0].phone
                r.warnings.append(f"手機空白，沿用既有假號 {r.phone}")
                by_normalized[_row_normalized(r.phone)] = matches[0]
            else:
                r.phone = _next_placeholder()
                r.warnings.append(f"手機空白，已填入假號 {r.phone}")
        c = by_normalized.get(_row_normalized(r.phone)) if r.phone else None
        owner = by_email.get(r.email or "") if r.email else None
        if owner is not None and (c is None or owner.id != c.id):
            r.errors.append("email 已被資料庫裡另一位會員使用")
            r.action = "reject"
            continue
        if c is None:
            r.action = "create"
            continue
        r.customer_id = c.id
        diffs = []
        if r.name and c.name != r.name:
            diffs.append("name")
        if r.email and c.email != r.email:
            diffs.append("email")
        if r.note is not None and c.note != r.note:
            diffs.append("note")
        r.diffs = diffs
        r.action = "update" if diffs else "unchanged"


# ---- 寫入 ----------------------------------------------------------------


def apply_plan(db: Session, plan: Plan, *, operator: str, file_name: str) -> Dict[str, int]:
    now = datetime.now(timezone.utc)
    written: Counter = Counter()

    if "products" in plan.entities:
        existing = {}
        skus = [r.sku for r in plan.products if r.action == "update" and r.sku]
        for chunk in _chunks(skus):
            for p in db.scalars(select(Product).where(Product.sku.in_(list(chunk)))).all():
                existing[p.sku] = p
        for r in plan.products:
            if r.action == "create":
                p = Product(
                    id=f"prod-{uuid.uuid4().hex}",
                    sku=r.sku,
                    normalized_sku=normalize_sku(r.sku or ""),
                    barcode=r.barcode,
                    brand=r.brand,
                    name=r.name,
                    scale="",
                    list_price=r.list_price,
                    vip_price=r.vip_price if plan.vip_price_column != "none" else None,
                    note=r.note,
                    status="active",
                    deleted=False,
                    created_at=r.created_at or now,
                    updated_at=now,
                    created_by=operator,
                    updated_by=operator,
                )
                db.add(p)
                written["products_created"] += 1
            elif r.action == "update":
                p = existing[r.sku or ""]
                for attr in r.diffs:
                    setattr(p, attr, getattr(r, attr))
                p.normalized_sku = normalize_sku(p.sku)
                p.updated_at = now
                p.updated_by = operator
                written["products_updated"] += 1
        db.flush()

    if "stock" in plan.entities and plan.location is not None:
        written["stock_rows_set"] += _apply_stock(db, plan.stock, plan.location, operator, f"舊系統匯入：{file_name}")
    if "defects" in plan.entities and plan.defect_location is not None:
        written["defect_rows_set"] += _apply_stock(
            db, plan.defects, plan.defect_location, operator, f"舊系統匯入瑕疵庫存：{file_name}"
        )

    if "customers" in plan.entities:
        ids = [r.customer_id for r in plan.customers if r.action == "update" and r.customer_id]
        existing_c = {}
        for chunk in _chunks(ids):  # type: ignore[arg-type]
            for c in db.scalars(select(Customer).where(Customer.id.in_(list(chunk)))).all():
                existing_c[c.id] = c
        for r in plan.customers:
            if r.action == "create":
                db.add(
                    Customer(
                        id=f"cust-{uuid.uuid4().hex}",
                        name=r.name,
                        phone=r.phone,
                        phone_normalized=normalize_phone(r.phone or ""),
                        email=r.email,
                        vip_tier="normal",
                        total_spent=0,
                        note=r.note,
                        created_at=r.created_at or now,
                        updated_at=now,
                        created_by=operator,
                        updated_by=operator,
                    )
                )
                written["customers_created"] += 1
            elif r.action == "update":
                c = existing_c[r.customer_id or ""]
                for attr in r.diffs:
                    setattr(c, attr, getattr(r, attr))
                c.updated_at = now
                c.updated_by = operator
                written["customers_updated"] += 1
        db.flush()
    if "orders" in plan.entities:
        written.update(orders_mod.apply_orders(db, plan.orders, plan.placeholders, operator=operator))
    return dict(written)




# ---- 報告 ----------------------------------------------------------------


def _apply_stock(
    db: Session, rows: List[StockRow], location: InventoryLocation, operator: str, reason: str
) -> int:
    loc = db.scalar(select(InventoryLocation).where(InventoryLocation.id == location.id).with_for_update())
    if loc is None:
        raise RuntimeError("庫存地點在寫入前被刪除")
    set_rows = [r for r in rows if r.action == "set"]
    products_by_sku: Dict[str, Product] = {}
    for chunk in _chunks(sorted({r.sku for r in set_rows if r.sku})):
        for p in db.scalars(select(Product).where(Product.sku.in_(list(chunk)))).all():
            products_by_sku[p.sku] = p
    # 一次鎖住這個地點要改的庫存列；沒有的才新增。
    stocks: Dict[str, ProductInventory] = {}
    pids = sorted({products_by_sku[r.sku or ""].id for r in set_rows})
    for chunk in _chunks(pids):
        for inv in db.scalars(
            select(ProductInventory)
            .where(ProductInventory.location == loc.id, ProductInventory.product_id.in_(list(chunk)))
            .with_for_update()
        ).all():
            stocks[inv.product_id] = inv
    source_id = f"imp-{uuid.uuid4().hex[:12]}"
    seq = 0
    for r in set_rows:
        product = products_by_sku[r.sku or ""]
        stock = stocks.get(product.id)
        if stock is None:
            stock = ProductInventory(product_id=product.id, location=loc.id, location_name=loc.name, quantity=0)
            db.add(stock)
            stocks[product.id] = stock
        delta = (r.target or 0) - stock.quantity
        if delta == 0:
            continue
        stock.quantity = r.target or 0
        stock.location_name = loc.name
        _write_movement(
            db,
            movement_type="import",
            product_id=product.id,
            sku=product.sku,
            name=product.name,
            location_id=loc.id,
            location_name=loc.name,
            quantity_delta=delta,
            quantity_after=stock.quantity,
            reason=reason,
            source_type=IMPORT_SOURCE_TYPE,
            source_id=source_id,
            operator_name=operator,
            seq=seq,
        )
        seq += 1
    db.flush()
    return seq


def _mask_phone(phone: Optional[str]) -> str:
    if not phone:
        return ""
    return "*" * max(len(phone) - 3, 0) + phone[-3:]


def report_rows(plan: Plan) -> List[List[str]]:
    rows: List[List[str]] = []

    def add(sheet, entity, r, key, detail=""):
        msgs = [f"ERROR：{m}" for m in r.errors] + [f"WARNING：{m}" for m in r.warnings]
        if r.action in ("create", "update", "unchanged", "set", "skip", "reject") or msgs:
            rows.append([sheet, str(r.row), entity, key, r.action, detail, "；".join(msgs)])

    if "products" in plan.entities:
        for r in plan.products:
            add("Product_Master", "products", r, r.sku or "", ",".join(r.diffs))
    if "stock" in plan.entities:
        for r in plan.stock:
            detail = "" if r.target is None else f"{r.old_qty} → {r.target}"
            add("Inventory_Snapshot", "stock", r, r.sku or "", detail)
    if "defects" in plan.entities:
        for r in plan.defects:
            detail = "" if r.target is None else f"{r.old_qty} → {r.target}"
            add("Defect_Log", "defects", r, r.sku or "", detail)
    if "orders" in plan.entities:
        for g in plan.orders:
            msgs = [f"ERROR：{m}" for m in g.errors] + [f"WARNING：{m}" for m in g.warnings]
            if g.action == "skip":
                msgs = [f"略過：{m}" for m in g.skip_reasons]
            detail = f"{len(g.included)} 列／金額 {g.total_amount}" + ("／待出貨" if g.pending else "")
            rows.append(["Transaction_Log", str(g.row), "orders", g.order_number, g.action, detail, "；".join(msgs)])
        for ln in plan.order_lines:
            if ln.skip_reason:
                rows.append(
                    ["Transaction_Log", str(ln.row), "order_lines", ln.order_id or "", "skip", ln.skip_reason, ""]
                )
    if "customers" in plan.entities:
        for r in plan.customers:
            add("Customer_Master", "customers", r, _row_key("customers", r), ",".join(r.diffs))
    return rows


def write_report(path: Path, plan: Plan) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(["sheet", "row", "entity", "key", "action", "detail", "messages"])
        writer.writerows(report_rows(plan))


ACTION_LABELS = {
    "create": "新增",
    "update": "更新",
    "unchanged": "不變",
    "set": "設定庫存",
    "skip": "略過",
    "reject": "拒絕",
}


SHEET_OF = {
    "products": "Product_Master",
    "stock": "Inventory_Snapshot",
    "defects": "Defect_Log",
    "customers": "Customer_Master",
    "orders": "Transaction_Log",
}
ENTITY_LABELS = {"products": "商品", "stock": "庫存", "defects": "瑕疵庫存", "customers": "會員", "orders": "歷史結帳單"}


def _row_key(entity: str, r) -> str:
    if entity == "orders":
        return r.order_number
    if entity == "customers":
        if getattr(r, "placeholder_phone", False):
            return f"(假號 {r.phone})" if r.phone else "(無手機)"
        return _mask_phone(r.phone) or "(無手機)"
    return r.sku or "(無貨號)"


def format_summary(
    plan: Plan, data: LegacyData, target: str, redacted: str, *, title: str = "試跑結果", show_warnings: bool = False
) -> str:
    lines = [f"Database: {redacted}", f"Target:   {target}", f"File:     {data.file_name}"]
    if "stock" in plan.entities and plan.location is not None:
        lines.append(f"庫存地點：{plan.location.name} ({plan.location.id})")
    if "defects" in plan.entities and plan.defect_location is not None:
        lines.append(f"瑕疵退貨點：{plan.defect_location.name} ({plan.defect_location.id})")
    if data.missing_sheets:
        lines.append("Missing sheets: " + ", ".join(data.missing_sheets))
    lines.append("")
    lines.append(f"==== {title} ====")
    for entity, counts in plan.summary().items():
        rows = plan.rows_for(entity)
        if entity == "orders":
            lines.extend(orders_mod.summarize_orders(plan.orders, plan.order_lines))
            if plan.placeholders:
                lines.append(f"    會新增隱藏的佔位商品 {len(plan.placeholders)} 個")
            continue
        parts = [f"{ACTION_LABELS.get(a, a)} {counts[a]}" for a in ACTION_LABELS if counts.get(a)]
        lines.append(f"[{entity}] {ENTITY_LABELS[entity]} {len(rows)} 列：" + ("、".join(parts) or "無資料"))
        if entity in ("stock", "defects"):
            set_rows = [r for r in rows if r.action == "set"]
            lines.append(
                f"    寫入後此地點庫存合計 {sum(r.target or 0 for r in rows if r.target is not None)}"
                f"（異動 {len(set_rows)} 列）"
            )
            lost = sum(r.quantity for r in rows if r.action == "reject" and (r.quantity or 0) > 0)
            if lost:
                lines.append(f"    被拒絕列的正數庫存合計 {lost}（不會寫入）")
        reasons = Counter(_generic(m) for r in rows for m in r.errors)
        for msg, n in reasons.most_common():
            lines.append(f"    拒絕原因 {n:>5}  {msg}")
        warns = Counter(_generic(m) for r in rows for m in r.warnings)
        for msg, n in warns.most_common():
            lines.append(f"    提醒     {n:>5}  {msg}")

    failed = [(e, r) for e in plan.summary() for r in plan.rows_for(e) if r.action == "reject"]
    if failed:
        lines.append("")
        lines.append(f"==== 失敗（不匯入）的列：{len(failed)} 列 ====")
        for entity, r in failed:
            msgs = [f"ERROR：{m}" for m in r.errors] + [f"WARNING：{m}" for m in r.warnings]
            lines.append(f"  {SHEET_OF[entity]} 第 {r.row} 列 {_row_key(entity, r)}：" + "；".join(msgs))
    warned = [
        (e, r) for e in plan.summary() for r in plan.rows_for(e) if r.action not in ("reject", "skip") and r.warnings
    ]
    if warned:
        lines.append("")
        if show_warnings:
            lines.append(f"==== 有提醒、仍會匯入的列：{len(warned)} 列 ====")
            for entity, r in warned:
                lines.append(f"  {SHEET_OF[entity]} 第 {r.row} 列 {_row_key(entity, r)}：" + "；".join(r.warnings))
        else:
            lines.append(f"有提醒、仍會匯入的列：{len(warned)} 列（逐列明細見報告 CSV，或加 --show-warnings）")
    skipped = [f"{k}({v} 列)" for k, v in data.other_sheets.items()]
    if skipped:
        lines.append("")
        lines.append("未匯入的工作表：" + "、".join(skipped))
    return "\n".join(lines)


def _generic(msg: str) -> str:
    """把列號、數字、貨號拿掉，讓同類原因合併計數。"""
    msg = re.sub(r"（第 [^）]*列）", "", msg)
    msg = re.sub(r"第 [\d、]+ 列", "第 N 列", msg)
    msg = re.sub(r"（-?\d+）", "", msg)
    msg = re.sub(r"Current_Stock .*", "Current_Stock ≠ Total_In − Total_Out", msg)
    msg = re.sub(r"與 .* 只差大小寫或符號", "與其他品牌只差大小寫或符號", msg) if msg.startswith("品牌與") else msg
    msg = re.sub(r"與檔案中的貨號 .* 只差", "與檔案中其他貨號只差", msg)
    msg = re.sub(r"假號 \d+", "假號 0000NNNN", msg)
    msg = re.sub(r"與資料庫商品 .* 只差", "與資料庫商品只差", msg)
    return msg


# ---- CLI -----------------------------------------------------------------


def main(
    argv: Optional[Sequence[str]] = None,
    stdin: Optional[TextIO] = None,
    stdout: Optional[TextIO] = None,
    stderr: Optional[TextIO] = None,
) -> int:
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    stderr = stderr if stderr is not None else sys.stderr

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", help="legacy .xlsx export")
    parser.add_argument("--execute", action="store_true", help="actually write (default is dry run)")
    parser.add_argument("--url", default=None, help="database URL")
    parser.add_argument("--env-file", dest="env_file", default=None, metavar="PATH")
    parser.add_argument("--only", action="append", default=None, metavar="ENTITIES")
    parser.add_argument("--location", default=None, help="inventory location id or name for stock (default: 公司總倉 system location)")
    parser.add_argument("--defect-location", default=None, help="location for Defect_Log stock (default: default store's return location)")
    parser.add_argument("--show-warnings", action="store_true")
    parser.add_argument("--online-store", default="官網", help="store for 官網 channel orders (default: 官網)")
    parser.add_argument("--negative-stock", choices=NEGATIVE_MODES, default="zero")
    parser.add_argument("--vip-price-column", choices=VIP_COLUMNS, default="none")
    parser.add_argument("--default-brand", default="無")
    parser.add_argument("--default-barcode", default="00000000")
    parser.add_argument("--no-customer-note", dest="customer_note", action="store_false")
    parser.add_argument("--operator", default=DEFAULT_OPERATOR)
    parser.add_argument("--report", default=None, metavar="PATH")
    parser.add_argument("--allow-rejects", action="store_true")
    args = parser.parse_args(argv)

    entities = parse_only_values(args.only) if args.only else list(ENTITIES)
    unknown = [e for e in entities if e not in ENTITIES]
    if unknown:
        print(f"Unknown entity: {', '.join(unknown)}. Choose from {', '.join(ENTITIES)}.", file=stderr)
        return 2
    entities = [e for e in ENTITIES if e in entities]
    path = Path(args.file)
    if not path.is_file():
        print(f"File not found: {path}", file=stderr)
        return 2

    try:
        raw_url = resolve_database_url(args.url, env_file=args.env_file)
    except (ValueError, FileNotFoundError) as exc:
        print(str(exc), file=stderr)
        return 2
    url = make_url(raw_url)
    target = confirmation_target(url)
    redacted = redact_database_url(url)

    data = read_workbook(
        path,
        vip_price_column=args.vip_price_column,
        default_brand=(args.default_brand or "").strip() or "無",
        default_barcode=(args.default_barcode or "").strip() or "00000000",
        customer_note=args.customer_note,
    )
    if not args.only:
        # 沒有瑕疵表或交易紀錄表時預設略過，不算錯誤。
        optional = {"defects": "Defect_Log", "orders": "Transaction_Log"}
        entities = [e for e in entities if not (e in optional and optional[e] in data.missing_sheets)]
    missing = [SHEET_OF[e] for e in entities if SHEET_OF[e] in data.missing_sheets]
    if missing:
        print("Missing sheet(s): " + ", ".join(missing), file=stderr)
        return 2

    engine = create_engine(url)
    try:
        with Session(engine) as db:
            def _existing() -> str:
                return ", ".join(
                    f"{l.id}（{l.name}）" for l in db.scalars(select(InventoryLocation).order_by(InventoryLocation.id))
                ) or "(none)"

            location = None
            if "stock" in entities:
                if args.location:
                    location = find_location(db, args.location)
                else:
                    location = db.scalar(select(InventoryLocation).where(InventoryLocation.system_role == "company"))
                if location is None:
                    print(f"Location not found: {args.location or '公司總倉'}. Existing: {_existing()}", file=stderr)
                    return 2
            defect_location = None
            if "defects" in entities:
                defect_location = find_defect_location(db, args.defect_location)
                if defect_location is None:
                    print(
                        f"Defect location not found: {args.defect_location or '預設退貨點'}. Existing: {_existing()}",
                        file=stderr,
                    )
                    return 2
            if location is not None and defect_location is not None and location.id == defect_location.id:
                print("Stock location and defect location must be different.", file=stderr)
                return 2
            kwargs = dict(
                location=location,
                defect_location=defect_location,
                negative_stock=args.negative_stock,
                vip_price_column=args.vip_price_column,
                online_store=args.online_store,
            )
            plan = build_plan(db, data, entities, **kwargs)
            for loc in (location, defect_location):
                if loc is not None:
                    db.expunge(loc)  # 摘要還要用到名稱
            db.rollback()

        report_path = Path(args.report or f"legacy_import_report_{datetime.now():%Y%m%d-%H%M%S}.csv")
        write_report(report_path, plan)
        print(
            format_summary(
                plan, data, target, redacted,
                title="試跑結果（尚未寫入）" if not args.execute else "即將寫入",
                show_warnings=args.show_warnings,
            ),
            file=stdout,
        )
        print(f"\nReport: {report_path}", file=stdout)

        if not args.execute:
            print("\nDry run only. Re-run with --execute to write.", file=stdout)
            return 0
        if plan.rejected() and not args.allow_rejects:
            print(
                f"\n{plan.rejected()} row(s) rejected. Fix them or add --allow-rejects to skip them. Nothing written.",
                file=stderr,
            )
            return 1

        print(f"\nType '{target}' to write the rows above:", file=stdout)
        stdout.flush()
        typed = _read_line(stdin)
        if typed is None:
            print("No confirmation received. Nothing written.", file=stderr)
            return 1
        if typed != target:
            print("Confirmation did not match. Nothing written.", file=stderr)
            return 1

        with Session(engine) as db:
            with db.begin():
                fresh_kwargs = dict(
                    kwargs,
                    location=db.get(InventoryLocation, location.id) if location is not None else None,
                    defect_location=(
                        db.get(InventoryLocation, defect_location.id) if defect_location is not None else None
                    ),
                )
                fresh = build_plan(db, data, entities, **fresh_kwargs)
                if fresh.summary() != plan.summary():
                    raise RuntimeError("資料庫在確認期間有變動，請重新試跑。Nothing written.")
                written = apply_plan(db, fresh, operator=args.operator, file_name=data.file_name)
        print("\n==== 匯入完成 ====", file=stdout)
        for entity, counts in fresh.summary().items():
            parts = [f"{ACTION_LABELS.get(a, a)} {counts[a]}" for a in ACTION_LABELS if counts.get(a)]
            print(f"[{entity}] {ENTITY_LABELS[entity]}：" + ("、".join(parts) or "無資料"), file=stdout)
        print(f"失敗（未匯入）共 {fresh.rejected()} 列，明細見上方清單與報告 {report_path}", file=stdout)
        print("Done. " + ", ".join(f"{k}={v}" for k, v in sorted(written.items())), file=stdout)
        return 0
    except RuntimeError as exc:
        print(str(exc), file=stderr)
        return 1
    except SQLAlchemyError as exc:
        # 只印錯誤種類與第一行，不印 SQL 參數（可能含會員資料）也不印連線字串。
        orig = getattr(exc, "orig", None) or exc
        first = (str(orig).strip().splitlines() or [""])[0]
        print(f"Database error ({type(orig).__name__}): {first}. Nothing written.", file=stderr)
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
