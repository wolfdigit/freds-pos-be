"""匯入門市商品清單（開新門市用）。

前端把 Excel 解析成列送來；這裡逐列驗證，dryRun 只回預覽，正式匯入在同一個交易裡：
建立 / 更新商品、加入門市商品清單、門市切成 'list'、把數量加到門市可售庫存點，
庫存異動寫成一張 source_type = 'import' 的單據。任何一列有錯整批不寫。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.core.exceptions import BusinessException
from src.models.location import InventoryLocation
from src.models.product import Product, ProductInventory
from src.models.system import StoreBranch, StoreProduct
from src.schemas.common import BusinessErrorCode
from src.schemas.store_product_import import (
    CellValue,
    StoreProductImportBrand,
    StoreProductImportExisting,
    StoreProductImportRequest,
    StoreProductImportResult,
    StoreProductImportRow,
    StoreProductImportRowResult,
    StoreProductImportSummary,
)
from src.services.inventory_service import _lock_stock, _write_movement, lock_all_locations
from src.services.product_service import normalize_sku

IMPORT_SOURCE_TYPE = "import"
_CHUNK = 500
_SKU_MAX = 128
_NAME_MAX = 256
_BRAND_MAX = 128
_BARCODE_MAX = 128


def _raise(status_code: int, code: BusinessErrorCode, message: str) -> None:
    raise BusinessException(status_code=status_code, code=code, message=message)


def _chunks(values: Sequence[str]) -> Iterable[Sequence[str]]:
    for start in range(0, len(values), _CHUNK):
        yield values[start : start + _CHUNK]


# 儲存格轉字串：去頭尾空白，空字串為 None；Excel 數字 810152149287.0 轉成 "810152149287"。
def _text(value: CellValue) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return repr(value)
    text = str(value).strip()
    return text or None


# 儲存格轉整數。空白回 (None, None)；不是整數回 (None, 錯誤訊息)。
def _int(value: CellValue, label: str) -> Tuple[Optional[int], Optional[str]]:
    if value is None:
        return None, None
    if isinstance(value, bool):
        return None, f"{label}必須是整數"
    if isinstance(value, int):
        return value, None
    if isinstance(value, float):
        if value.is_integer():
            return int(value), None
        return None, f"{label}必須是整數（目前是 {value}）"
    text = str(value).strip().replace(",", "")
    if not text:
        return None, None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None, f"{label}必須是整數（目前是「{str(value).strip()}」）"
    if number != number.to_integral_value():
        return None, f"{label}必須是整數（目前是 {text}）"
    return int(number), None


def _too_long(label: str, value: Optional[str], limit: int) -> Optional[str]:
    if value is not None and len(value) > limit:
        return f"{label}超過 {limit} 個字"
    return None


class StoreProductImportService:
    def __init__(self, db: Session) -> None:
        self.db = db

    def run(self, store_name: str, data: StoreProductImportRequest, *, actor_name: str) -> StoreProductImportResult:
        if data.dry_run:
            store = self.db.get(StoreBranch, store_name)
            if store is None:
                _raise(404, BusinessErrorCode.STORE_NOT_FOUND, "找不到門市")
        else:
            # 與結帳相同的上鎖順序：先所有庫存點，再門市。
            lock_all_locations(self.db)
            store = self.db.scalar(
                select(StoreBranch).where(StoreBranch.name == store_name).with_for_update()
            )
            if store is None:
                _raise(404, BusinessErrorCode.STORE_NOT_FOUND, "找不到門市")
        location = self.db.get(InventoryLocation, store.inventory_location_id)
        if location is None:
            _raise(404, BusinessErrorCode.LOCATION_NOT_FOUND, "找不到門市對應的庫存地點")

        results, existing_by_sku = self._validate(store, location, data)
        scope_before = store.product_scope or "all"
        has_errors = any(row.action == "error" for row in results)
        committed = False
        log_id: Optional[str] = None
        if not data.dry_run and not has_errors:
            log_id = self._apply(store, location, data, results, existing_by_sku, actor_name=actor_name)
            committed = True
        elif not data.dry_run:
            self.db.rollback()

        return StoreProductImportResult(
            storeName=store.name,
            locationId=location.id,
            locationName=location.name,
            dryRun=data.dry_run,
            committed=committed,
            fileName=(data.file_name or "").strip() or None,
            overwriteExisting=data.overwrite_existing,
            productScopeBefore=scope_before,  # type: ignore[arg-type]
            productScopeAfter="list" if (committed or data.dry_run) else scope_before,  # type: ignore[arg-type]
            logId=log_id,
            summary=self._summary(results),
            brands=self._brands(results),
            rows=results,
        )

    # ---- 驗證 ---------------------------------------------------------------

    def _validate(
        self, store: StoreBranch, location: InventoryLocation, data: StoreProductImportRequest
    ) -> Tuple[List[StoreProductImportRowResult], Dict[str, Product]]:
        rows = sorted(data.rows, key=lambda r: r.row_number)
        parsed = [(row, _text(row.sku)) for row in rows]
        skus = sorted({sku for _, sku in parsed if sku})

        existing_by_sku: Dict[str, Product] = {}
        for chunk in _chunks(skus):
            for product in self.db.scalars(select(Product).where(Product.sku.in_(list(chunk)))).all():
                existing_by_sku[product.sku] = product

        # 檔案內重複的貨號：每一列都標錯誤。
        sku_rows: Dict[str, List[int]] = {}
        norm_rows: Dict[str, List[Tuple[int, str]]] = {}
        barcode_rows: Dict[str, List[int]] = {}
        for row, sku in parsed:
            if not sku or self._is_blank(row):
                continue
            sku_rows.setdefault(sku, []).append(row.row_number)
            norm = normalize_sku(sku)
            if norm:
                norm_rows.setdefault(norm, []).append((row.row_number, sku))
            barcode = _text(row.barcode)
            if barcode:
                barcode_rows.setdefault(barcode, []).append(row.row_number)

        # 沒有完全相同貨號、但正規化後撞到既有商品 → 只警告。
        new_norms = sorted({normalize_sku(s) for s in skus if s not in existing_by_sku and normalize_sku(s)})
        similar_by_norm: Dict[str, List[str]] = {}
        for chunk in _chunks(new_norms):
            for product in self.db.scalars(
                select(Product).where(Product.normalized_sku.in_(list(chunk)), Product.status != "deleted")
            ).all():
                similar_by_norm.setdefault(product.normalized_sku, []).append(product.sku)

        # 條碼只做提示：不合併、不依品牌過濾。
        barcodes = sorted(barcode_rows)
        products_by_barcode: Dict[str, List[Product]] = {}
        for chunk in _chunks(barcodes):
            for product in self.db.scalars(
                select(Product).where(Product.barcode.in_(list(chunk)), Product.status != "deleted")
            ).all():
                products_by_barcode.setdefault(product.barcode, []).append(product)

        existing_ids = [p.id for p in existing_by_sku.values()]
        listed: set[str] = set()
        qty_by_product: Dict[str, int] = {}
        for chunk in _chunks(existing_ids):
            listed.update(
                self.db.scalars(
                    select(StoreProduct.product_id).where(
                        StoreProduct.store_name == store.name, StoreProduct.product_id.in_(list(chunk))
                    )
                ).all()
            )
            for inv in self.db.scalars(
                select(ProductInventory).where(
                    ProductInventory.location == location.id, ProductInventory.product_id.in_(list(chunk))
                )
            ).all():
                qty_by_product[inv.product_id] = inv.quantity

        results: List[StoreProductImportRowResult] = []
        for row, sku in parsed:
            results.append(
                self._validate_row(
                    row,
                    sku,
                    data,
                    existing_by_sku=existing_by_sku,
                    sku_rows=sku_rows,
                    norm_rows=norm_rows,
                    barcode_rows=barcode_rows,
                    similar_by_norm=similar_by_norm,
                    products_by_barcode=products_by_barcode,
                    listed=listed,
                    qty_by_product=qty_by_product,
                )
            )
        return results, existing_by_sku

    @staticmethod
    def _is_blank(row: StoreProductImportRow) -> bool:
        # 只有類別（品牌）或是否庫存的列也算空白列。
        return all(
            _text(value) is None for value in (row.sku, row.name, row.list_price, row.barcode, row.quantity)
        )

    def _validate_row(
        self,
        row: StoreProductImportRow,
        sku: Optional[str],
        data: StoreProductImportRequest,
        *,
        existing_by_sku: Dict[str, Product],
        sku_rows: Dict[str, List[int]],
        norm_rows: Dict[str, List[Tuple[int, str]]],
        barcode_rows: Dict[str, List[int]],
        similar_by_norm: Dict[str, List[str]],
        products_by_barcode: Dict[str, List[Product]],
        listed: set[str],
        qty_by_product: Dict[str, int],
    ) -> StoreProductImportRowResult:
        name = _text(row.name)
        brand = _text(row.brand)
        barcode = _text(row.barcode)
        result = StoreProductImportRowResult(
            rowNumber=row.row_number, sku=sku, name=name, brand=brand, barcode=barcode, action="skip"
        )
        if self._is_blank(row):
            return result

        errors: List[str] = [msg.strip()[:200] for msg in row.parse_errors if msg and msg.strip()]
        warnings: List[str] = []

        price, price_error = _int(row.list_price, "售價")
        if price_error:
            errors.append(price_error)
        elif price is not None and price < 0:
            errors.append("售價不可為負數")
            price = None
        result.list_price = price

        flag, flag_error = _int(row.is_inventory, "是否庫存")
        is_inventory = True
        if flag_error or (flag is not None and flag not in (0, 1)):
            errors.append("是否庫存只能填 0 或 1")
        elif flag == 0:
            is_inventory = False
        result.is_inventory = is_inventory

        qty, qty_error = _int(row.quantity, "庫存量")
        quantity = 0
        if qty_error:
            errors.append(qty_error)
        elif qty is not None and qty < 0:
            errors.append("庫存量不可為負數")
        elif qty:
            quantity = qty
        if quantity and not is_inventory:
            warnings.append("非庫存品（是否庫存 = 0），不寫入庫存")
            quantity = 0

        for message in (
            _too_long("商品編號", sku, _SKU_MAX),
            _too_long("商品名稱", name, _NAME_MAX),
            _too_long("品牌", brand, _BRAND_MAX),
            _too_long("條碼", barcode, _BARCODE_MAX),
        ):
            if message:
                errors.append(message)

        product: Optional[Product] = None
        if not sku:
            errors.append("商品編號空白")
        else:
            dup = sku_rows.get(sku, [])
            if len(dup) > 1:
                errors.append("商品編號在檔案中重複（第 " + "、".join(str(n) for n in dup) + " 列）")
            product = existing_by_sku.get(sku)
            if product is not None and (product.status == "deleted" or product.deleted):
                errors.append("這個商品編號的商品已刪除，請先在商品管理恢復後再匯入")
                product = None
            elif product is None:
                norm = normalize_sku(sku)
                similar = [s for s in similar_by_norm.get(norm, []) if s != sku]
                if similar:
                    warnings.append(
                        "與既有商品編號 " + "、".join(sorted(similar)) + " 只差大小寫或符號，會另外建立新商品"
                    )
                same_norm = [n for n, s in norm_rows.get(norm, []) if s != sku]
                if same_norm:
                    warnings.append(
                        "與檔案第 " + "、".join(str(n) for n in same_norm) + " 列的商品編號只差大小寫或符號"
                    )

        if barcode:
            others = [p for p in products_by_barcode.get(barcode, []) if product is None or p.id != product.id]
            if others:
                warnings.append("條碼也用在既有商品 " + "、".join(sorted(p.sku for p in others)))
            in_file = [n for n in barcode_rows.get(barcode, []) if n != row.row_number]
            if in_file:
                warnings.append("條碼與檔案第 " + "、".join(str(n) for n in in_file) + " 列相同")

        if product is not None:
            result.product_id = product.id
            result.existing = StoreProductImportExisting(
                productId=product.id,
                sku=product.sku,
                name=product.name,
                listPrice=product.list_price,
                brand=product.brand,
                barcode=product.barcode,
            )
            diffs = []
            if name is not None and name != product.name:
                diffs.append("name")
            if price is not None and price != product.list_price:
                diffs.append("listPrice")
            if brand is not None and brand != product.brand:
                diffs.append("brand")
            if barcode is not None and barcode != product.barcode:
                diffs.append("barcode")
            result.diffs = diffs  # type: ignore[assignment]
            result.overwrite = row.overwrite if row.overwrite is not None else data.overwrite_existing
            result.in_list_before = product.id in listed
            action = "update" if (result.overwrite and diffs) else "unchanged"
            old_qty = qty_by_product.get(product.id, 0)
        else:
            if not name:
                errors.append("新商品的商品名稱空白")
            if not brand:
                errors.append("新商品的品牌（類別）空白")
            if not barcode:
                errors.append("新商品的條碼空白")
            if price is None and not price_error:
                errors.append("新商品的售價空白")
            action = "create"
            old_qty = 0

        result.quantity = quantity
        if quantity:
            result.old_qty = old_qty
            result.new_qty = old_qty + quantity
        result.errors = errors
        result.warnings = warnings
        result.action = "error" if errors else action  # type: ignore[assignment]
        return result

    def _brands(self, rows: List[StoreProductImportRowResult]) -> List[StoreProductImportBrand]:
        wanted = sorted({r.brand for r in rows if r.brand and r.action != "skip"})
        if not wanted:
            return []
        existing = sorted(
            {b for b in self.db.scalars(select(Product.brand).where(Product.status != "deleted").distinct()).all() if b}
        )

        def key(value: str) -> str:
            return "".join(ch for ch in value.lower() if ch.isalnum())

        result: List[StoreProductImportBrand] = []
        for brand in wanted:
            k = key(brand)
            suggestions = [
                b
                for b in existing
                if b != brand and k and key(b) and (key(b) == k or key(b) in k or k in key(b))
            ]
            result.append(StoreProductImportBrand(brand=brand, exists=brand in existing, suggestions=suggestions[:5]))
        return result

    @staticmethod
    def _summary(rows: List[StoreProductImportRowResult]) -> StoreProductImportSummary:
        valid = [r for r in rows if r.action not in ("skip", "error")]
        return StoreProductImportSummary(
            totalRows=len(rows),
            created=sum(1 for r in rows if r.action == "create"),
            updated=sum(1 for r in rows if r.action == "update"),
            unchanged=sum(1 for r in rows if r.action == "unchanged"),
            skipped=sum(1 for r in rows if r.action == "skip"),
            errorRows=sum(1 for r in rows if r.action == "error"),
            warningRows=sum(1 for r in rows if r.warnings),
            listAdded=sum(1 for r in valid if not r.in_list_before),
            stockRows=sum(1 for r in valid if r.quantity > 0),
            totalQuantity=sum(r.quantity for r in valid),
        )

    # ---- 寫入 ---------------------------------------------------------------

    def _apply(
        self,
        store: StoreBranch,
        location: InventoryLocation,
        data: StoreProductImportRequest,
        results: List[StoreProductImportRowResult],
        existing_by_sku: Dict[str, Product],
        *,
        actor_name: str,
    ) -> Optional[str]:
        now = datetime.now(timezone.utc)
        actor = (actor_name or "").strip() or None
        product_ids: Dict[int, str] = {}
        products_by_row: Dict[int, Product] = {}
        try:
            for row in results:
                if row.action == "create":
                    product = Product(
                        id=f"prod-{uuid.uuid4().hex}",
                        sku=row.sku,
                        normalized_sku=normalize_sku(row.sku or ""),
                        barcode=row.barcode,
                        brand=row.brand,
                        name=row.name,
                        scale="",
                        list_price=row.list_price,
                        status="active",
                        deleted=False,
                        created_at=now,
                        updated_at=now,
                        created_by=actor,
                        updated_by=actor,
                    )
                    self.db.add(product)
                    products_by_row[row.row_number] = product
                    product_ids[row.row_number] = product.id
                    row.product_id = product.id
                elif row.action in ("update", "unchanged"):
                    product = existing_by_sku[row.sku or ""]
                    products_by_row[row.row_number] = product
                    product_ids[row.row_number] = product.id
                    if row.action == "update":
                        if "name" in row.diffs:
                            product.name = row.name
                        if "listPrice" in row.diffs:
                            product.list_price = row.list_price
                        if "brand" in row.diffs:
                            product.brand = row.brand
                        if "barcode" in row.diffs:
                            product.barcode = row.barcode
                        product.updated_at = now
                        product.updated_by = actor
            self.db.flush()

            listed = set(
                self.db.scalars(
                    select(StoreProduct.product_id).where(StoreProduct.store_name == store.name)
                ).all()
            )
            for pid in dict.fromkeys(product_ids.values()):
                if pid not in listed:
                    self.db.add(StoreProduct(store_name=store.name, product_id=pid, created_at=now, created_by=actor or ""))
            store.product_scope = "list"

            log_id: Optional[str] = None
            seq = 0
            import_id = f"imp-{uuid.uuid4().hex[:12]}"
            file_name = (data.file_name or "").strip()
            note = f"匯入商品清單：{file_name}" if file_name else "匯入商品清單"
            for row in results:
                if row.action in ("skip", "error") or row.quantity <= 0:
                    continue
                pid = product_ids[row.row_number]
                stock = _lock_stock(self.db, pid, location)
                stock.quantity += row.quantity
                stock.location_name = location.name
                row.old_qty = stock.quantity - row.quantity
                row.new_qty = stock.quantity
                _write_movement(
                    self.db,
                    movement_type="import",
                    product_id=pid,
                    sku=products_by_row[row.row_number].sku,
                    name=products_by_row[row.row_number].name,
                    location_id=location.id,
                    location_name=location.name,
                    quantity_delta=row.quantity,
                    quantity_after=stock.quantity,
                    reason=note,
                    source_type=IMPORT_SOURCE_TYPE,
                    source_id=import_id,
                    operator_name=actor_name,
                    seq=seq,
                )
                seq += 1
                log_id = import_id
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            _raise(409, BusinessErrorCode.PRODUCT_SKU_DUPLICATE, "匯入時商品編號已被其他人建立，請重新預覽後再匯入")
        for row in results:
            if row.action not in ("skip", "error") and row.product_id is None:
                row.product_id = product_ids.get(row.row_number)
        return log_id
