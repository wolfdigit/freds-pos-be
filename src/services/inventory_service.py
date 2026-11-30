from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from src.core.exceptions import BusinessException
from src.core.timeutil import taipei_day_start, utc_bound
from src.models.checkout import CheckoutOrder
from src.models.location import InventoryLocation, InventoryMovement, InventoryReceipt
from src.models.product import Product, ProductInventory
from src.models.system import StoreBranch
from src.schemas.common import BusinessErrorCode
from src.schemas.inventory import (
    BatchInventoryAdjustRequest,
    CreateInventoryLocationRequest,
    CreateInventoryReceiptRequest,
    DeleteInventoryLocationRequest,
    DeleteInventoryLocationResponse,
    InventoryAdjustRequest,
    InventoryItemAdjustment,
    InventoryLocationChange,
    InventoryLocationDto,
    InventoryLocationStockSummary,
    InventoryLog,
    InventoryLogCategory,
    InventoryLogPage,
    InventoryReceipt as InventoryReceiptSchema,
    InventoryReceiptItem as InventoryReceiptItemSchema,
    InventoryTransferRequest,
    MoveAllStockRequest,
    ReboundStore,
    UpdateInventoryLocationRequest,
)
from src.services.location_integrity import location_delete_blocked_by_store_fk

DEFAULT_LOCATIONS = (
    ("e1a10001-0000-4000-8000-000000000001", "門市現貨", "🏪", True, 1, "store"),
    ("e1a10002-0000-4000-8000-000000000002", "後方倉庫", "📦", False, 2, "warehouse"),
    ("e1a10003-0000-4000-8000-000000000003", "公司總倉", "🏢", False, 3, "company"),
    ("e1a10004-0000-4000-8000-000000000004", "調度暫存", "🚚", False, 4, "other"),
    ("e1a10005-0000-4000-8000-000000000005", "退貨品", "↩️", False, 5, "returned"),
)
DEFAULT_STORE_LOCATION_ID = DEFAULT_LOCATIONS[0][0]
RETURNED_LOCATION_ID = DEFAULT_LOCATIONS[4][0]
LEGACY_LOCATION_IDS = {legacy: loc_id for loc_id, *_rest, legacy in DEFAULT_LOCATIONS}
MIN_LOCATION_COUNT = 1

# 三個系統地點：一開始就存在、不能刪，可以改名和改圖示。系統只認 system_role，不認名稱。
# 公司總倉與退貨品沿用原本的預設地點（同一個 id、不改名）；預購保留是新地點。
# (system_role, 固定 id, 預設名稱, 圖示, 排序, 沿用同 id 的既有地點)
SYSTEM_LOCATIONS = (
    ("company", "e1a10003-0000-4000-8000-000000000003", "公司總倉", "🏢", 3, True),
    ("defective", "e1a10005-0000-4000-8000-000000000005", "退貨品", "↩️", 5, True),
    ("preorder", "e1a10006-0000-4000-8000-000000000006", "預購保留", "📋", 6, False),
)
COMPANY_LOCATION_ID = SYSTEM_LOCATIONS[0][1]
DEFECTIVE_LOCATION_ID = SYSTEM_LOCATIONS[1][1]
PREORDER_LOCATION_ID = SYSTEM_LOCATIONS[2][1]
SYSTEM_ROLE_LABELS = {"company": "公司總倉", "preorder": "預購保留", "defective": "退貨品"}
DEFAULT_LOCATION_NAMES: Dict[str, str] = {
    **{loc_id: name for loc_id, name, *_ in DEFAULT_LOCATIONS},
    **{legacy: name for _loc_id, name, *_r, legacy in DEFAULT_LOCATIONS},
    **{loc_id: name for _role, loc_id, name, *_ in SYSTEM_LOCATIONS},
}


def _is_uuid_like(value: str) -> bool:
    try:
        uuid.UUID(value.strip())
        return True
    except ValueError:
        return False


def _display_location_name(
    location_id: str,
    locations_by_id: Dict[str, str],
    snapshot_name: Optional[str],
) -> str:
    raw = (location_id or "").strip()
    canonical = LEGACY_LOCATION_IDS.get(raw, raw)
    live = locations_by_id.get(canonical) or locations_by_id.get(raw)
    if live and not _is_uuid_like(live):
        return live
    snap = (snapshot_name or "").strip()
    if snap and snap != raw and snap != canonical and not _is_uuid_like(snap):
        return snap
    preset = DEFAULT_LOCATION_NAMES.get(canonical) or DEFAULT_LOCATION_NAMES.get(raw)
    if preset:
        return preset
    if not raw or _is_uuid_like(raw):
        return "已刪除據點"
    return raw


def _raise(status_code: int, code: BusinessErrorCode, message: str) -> None:
    raise BusinessException(status_code=status_code, code=code, message=message)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def list_locations(db: Session) -> List[InventoryLocation]:
    return list(
        db.scalars(select(InventoryLocation).order_by(InventoryLocation.display_order, InventoryLocation.id)).all()
    )


def ensure_locations(db: Session) -> List[InventoryLocation]:
    rows = list_locations(db)
    if not rows:
        for loc_id, name, icon, is_default, order, _legacy in DEFAULT_LOCATIONS:
            db.add(
                InventoryLocation(
                    id=loc_id,
                    name=name,
                    icon=icon,
                    is_default=is_default,
                    display_order=order,
                )
            )
        db.flush()
        rows = list_locations(db)
    if _ensure_system_locations(db, rows):
        rows = list_locations(db)
    return rows


def _ensure_system_locations(db: Session, rows: Sequence[InventoryLocation]) -> bool:
    """確保三個系統地點都在。缺的先接管同 id（公司總倉、退貨品）、再接管同名地點，都沒有才新建。回傳是否有寫入。"""

    by_role = {row.system_role: row for row in rows if row.system_role}
    by_id = {row.id: row for row in rows}
    by_name = {row.name: row for row in rows}
    changed = False
    for role, loc_id, name, icon, order, reuse_id in SYSTEM_LOCATIONS:
        if role in by_role:
            continue
        existing = by_id.get(loc_id) if reuse_id else None
        if existing is not None and existing.system_role is not None:
            existing = None
        if existing is None:
            candidate = by_name.get(name)
            existing = candidate if candidate is not None and candidate.system_role is None else None
        if existing is not None:
            existing.system_role = role
        else:
            row = InventoryLocation(
                id=loc_id if loc_id not in by_id else str(uuid.uuid4()),
                name=name,
                icon=icon,
                is_default=False,
                display_order=order,
                system_role=role,
            )
            db.add(row)
        changed = True
    if changed:
        db.flush()
    return changed


def system_location(db: Session, role: str) -> InventoryLocation:
    ensure_locations(db)
    row = db.scalar(select(InventoryLocation).where(InventoryLocation.system_role == role))
    if row is None:
        _raise(404, BusinessErrorCode.LOCATION_NOT_FOUND, "找不到系統庫存地點")
    return row


def lock_all_locations(db: Session) -> List[InventoryLocation]:
    """Lock every location in id order before a store row.

    Delete, rebind, and checkout share this order, so one waits for the other
    instead of each waiting for the other's row.
    """

    ids = list(db.scalars(select(InventoryLocation.id).order_by(InventoryLocation.id)).all())
    locked: List[InventoryLocation] = []
    for loc_id in ids:
        row = db.scalar(select(InventoryLocation).where(InventoryLocation.id == loc_id).with_for_update())
        if row is not None:
            locked.append(row)
    return locked


def resolve_location_id(db: Session, raw: str) -> InventoryLocation:
    key = LEGACY_LOCATION_IDS.get(raw, raw)
    row = db.get(InventoryLocation, key)
    if row is None:
        _raise(404, BusinessErrorCode.LOCATION_NOT_FOUND, "找不到庫存地點")
    return row


def require_store_locations(
    db: Session, normal_id: str, returned_id: str, preorder_id: Optional[str]
) -> tuple[InventoryLocation, InventoryLocation, Optional[InventoryLocation]]:
    """鎖住全部地點後解析門市的三個綁定。preorder_id 沒給時回傳 None，由呼叫端決定預設。"""

    ensure_locations(db)
    lock_all_locations(db)
    normal = resolve_location_id(db, normal_id)
    returned = resolve_location_id(db, returned_id)
    preorder = resolve_location_id(db, preorder_id) if preorder_id else None
    return normal, returned, preorder


def _is_unique_violation(exc: IntegrityError) -> bool:
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    if sqlstate == "23505":
        return True
    text = str(orig if orig is not None else exc).lower()
    return "unique constraint failed" in text


def _name_taken(db: Session, name: str, *, exclude_id: Optional[str] = None) -> bool:
    stmt = select(InventoryLocation.id).where(InventoryLocation.name == name)
    if exclude_id is not None:
        stmt = stmt.where(InventoryLocation.id != exclude_id)
    return db.scalar(stmt) is not None


def insert_location(
    db: Session,
    name: str,
    *,
    icon: Optional[str] = None,
    display_order: Optional[int] = None,
) -> InventoryLocation:
    ensure_locations(db)
    cleaned = name.strip()
    if not cleaned:
        _raise(400, BusinessErrorCode.INVALID_LOCATION_TRANSFER, "地點名稱不可空白")
    if _name_taken(db, cleaned):
        _raise(409, BusinessErrorCode.LOCATION_NAME_TAKEN, "庫存點名稱已存在")
    current = list_locations(db)
    pending = [obj for obj in db.new if isinstance(obj, InventoryLocation)]
    last_order = max([row.display_order for row in current] + [obj.display_order for obj in pending] + [0])
    row = InventoryLocation(
        id=str(uuid.uuid4()),
        name=cleaned,
        icon=icon or "📍",
        is_default=False,
        display_order=display_order if display_order is not None else last_order + 1,
    )
    db.add(row)
    db.flush()
    return row


def _lock_stock(db: Session, product_id: str, location: InventoryLocation) -> ProductInventory:
    stmt = (
        select(ProductInventory)
        .where(ProductInventory.product_id == product_id, ProductInventory.location == location.id)
        .with_for_update()
    )
    row = db.scalar(stmt)
    if row is None:
        row = ProductInventory(
            product_id=product_id,
            location=location.id,
            location_name=location.name,
            quantity=0,
        )
        db.add(row)
        db.flush()
    return row


def _require_product(db: Session, product_id: str) -> Product:
    product = db.get(Product, product_id)
    if product is None:
        _raise(404, BusinessErrorCode.PRODUCT_NOT_FOUND, "找不到指定商品")
    return product


def _contains_ci(column: ColumnElement, value: str) -> ColumnElement:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return func.lower(column).like(f"%{escaped.lower()}%", escape="\\")


def _format_summary_text(changes: Sequence[InventoryLocationChange]) -> str:
    if len(changes) == 2 and changes[0].diff + changes[1].diff == 0 and changes[0].diff != 0:
        from_loc = next((c for c in changes if c.diff < 0), None)
        to_loc = next((c for c in changes if c.diff > 0), None)
        if from_loc is not None and to_loc is not None:
            return f"{from_loc.location_name} ➔ {to_loc.location_name} 調撥 {to_loc.diff} 台"
    if len(changes) == 1:
        c = changes[0]
        signed = f"+{c.diff}" if c.diff > 0 else str(c.diff)
        return f"{c.location_name} {c.old_qty} → {c.new_qty} ({signed})"
    return "、".join(f"{c.location_name} {c.old_qty} → {c.new_qty}" for c in changes)


def _category_for_source_type(source_type: str) -> InventoryLogCategory:
    if source_type == "receipt":
        return "receipt"
    if source_type == "checkout_order":
        return "checkout"
    if source_type == "import":
        return "import"
    return "adjustment"


def _write_movement(
    db: Session,
    *,
    movement_type: str,
    product_id: str,
    location_id: str,
    location_name: Optional[str] = None,
    quantity_delta: int,
    quantity_after: int,
    reason: Optional[str],
    source_type: str,
    source_id: str,
    operator_name: str,
    sku: Optional[str] = None,
    name: Optional[str] = None,
    seq: int = 0,
) -> None:
    db.add(
        InventoryMovement(
            id=_new_id("mov"),
            type=movement_type,
            product_id=product_id,
            sku=sku,
            name=name,
            location_id=location_id,
            location_name=location_name,
            quantity_delta=quantity_delta,
            quantity_after=quantity_after,
            reason=reason,
            source_type=source_type,
            source_id=source_id,
            seq=seq,
            operator_name=operator_name,
            created_at=datetime.now(timezone.utc),
        )
    )


@dataclass
class CheckoutLocks:
    """Rows locked once for a whole checkout. Kept here so every line reuses them."""

    store: StoreBranch
    locations: Dict[str, InventoryLocation]
    movement_seq: int = 0

    def location(self, db: Session, location_id: str) -> Optional[InventoryLocation]:
        # Holding the rows here also keeps them in the session's (weak) identity
        # map; the old per-line db.get re-queried each time.
        row = self.locations.get(location_id)
        return row if row is not None else db.get(InventoryLocation, location_id)

    def next_seq(self) -> int:
        current = self.movement_seq
        self.movement_seq += 1
        return current


def lock_checkout_store(db: Session, store_name: str) -> CheckoutLocks:
    """Lock every location (id order), then the store row, once per checkout.

    Same order as delete/rebind, so they still wait on each other instead of
    deadlocking. The locks last until the checkout transaction ends, so every
    line of the order can reuse them.
    """

    locked = lock_all_locations(db)
    store = db.scalar(select(StoreBranch).where(StoreBranch.name == store_name).with_for_update())
    if store is None:
        _raise(404, BusinessErrorCode.STORE_NOT_FOUND, "找不到門市")
    return CheckoutLocks(store=store, locations={row.id: row for row in locked})


def apply_checkout_stock(
    db: Session,
    *,
    product_id: str,
    quantity: int,
    restock: Optional[bool],
    store_name: str,
    order_id: str,
    operator_name: str,
    locks: Optional[CheckoutLocks] = None,
    preorder_pickup: bool = False,
    sku: Optional[str] = None,
    name: Optional[str] = None,
    reason: Optional[str] = None,
) -> tuple[str, str]:
    # locks: from lock_checkout_store() earlier in this transaction.
    # Without it this line takes the locks itself (the old per-line behaviour).
    if locks is None:
        locks = lock_checkout_store(db, store_name)
    store = locks.store
    if sku is None or name is None:
        product = db.get(Product, product_id)
        if product is not None:
            sku = sku if sku is not None else product.sku
            name = name if name is not None else product.name
    if quantity > 0:
        # 預購取貨從門市的預購保留地點扣，其他銷售從門市庫存扣。都可以扣到負數。
        if preorder_pickup:
            location = locks.location(db, store.preorder_inventory_location_id)
            missing = "找不到門市的預購保留地點"
        else:
            location = locks.location(db, store.inventory_location_id)
            missing = "找不到門市的正常庫存點"
        if location is None:
            _raise(404, BusinessErrorCode.LOCATION_NOT_FOUND, missing)
        row = _lock_stock(db, product_id, location)
        row.quantity -= quantity
        row.location_name = location.name
        _write_movement(
            db,
            movement_type="sale",
            product_id=product_id,
            sku=sku,
            name=name,
            location_id=location.id,
            location_name=location.name,
            quantity_delta=-quantity,
            quantity_after=row.quantity,
            reason=reason,
            source_type="checkout_order",
            source_id=order_id,
            operator_name=operator_name,
            seq=locks.next_seq(),
        )
        return location.id, location.name
    # A return always adds quantity. Omitted or true puts it back on the
    # sellable location. false keeps it at the returned location.
    if restock is False:
        location = locks.location(db, store.returned_inventory_location_id)
        missing = "找不到門市的退貨庫存點"
    else:
        location = locks.location(db, store.inventory_location_id)
        missing = "找不到門市的正常庫存點"
    if location is None:
        _raise(404, BusinessErrorCode.LOCATION_NOT_FOUND, missing)
    returned = abs(quantity)
    row = _lock_stock(db, product_id, location)
    row.quantity += returned
    row.location_name = location.name
    _write_movement(
        db,
        movement_type="return_restock",
        product_id=product_id,
        sku=sku,
        name=name,
        location_id=location.id,
        location_name=location.name,
        quantity_delta=returned,
        quantity_after=row.quantity,
        reason=reason,
        source_type="checkout_order",
        source_id=order_id,
        operator_name=operator_name,
        seq=locks.next_seq(),
    )
    return location.id, location.name


@dataclass
class _Bindings:
    normal: dict[str, List[str]]
    returned: dict[str, List[str]]
    preorder: dict[str, List[str]]


def _bindings_by_location(db: Session) -> _Bindings:
    bindings = _Bindings(normal={}, returned={}, preorder={})
    rows = db.scalars(select(StoreBranch).order_by(StoreBranch.name)).all()
    for store in rows:
        bindings.normal.setdefault(store.inventory_location_id, []).append(store.name)
        bindings.returned.setdefault(store.returned_inventory_location_id, []).append(store.name)
        bindings.preorder.setdefault(store.preorder_inventory_location_id, []).append(store.name)
    return bindings


def _to_dto(row: InventoryLocation, bindings: Optional[_Bindings] = None) -> InventoryLocationDto:
    bindings = bindings or _Bindings(normal={}, returned={}, preorder={})
    return InventoryLocationDto(
        id=row.id,
        name=row.name,
        icon=row.icon,
        isDefault=row.is_default,
        displayOrder=row.display_order,
        storeNames=list(bindings.normal.get(row.id, [])),
        returnedStoreNames=list(bindings.returned.get(row.id, [])),
        preorderStoreNames=list(bindings.preorder.get(row.id, [])),
        systemRole=row.system_role,
    )


def _pair(source: InventoryLocation, target: InventoryLocation) -> None:
    if source.id == target.id:
        _raise(400, BusinessErrorCode.INVALID_LOCATION_TRANSFER, "調出與調入地點不可相同")


def _move_quantity(
    db: Session,
    *,
    product: Product,
    source: InventoryLocation,
    target: InventoryLocation,
    quantity: int,
    source_id: str,
    reason: Optional[str],
    operator_name: str,
) -> None:
    src_row = _lock_stock(db, product.id, source)
    if src_row.quantity < quantity:
        _raise(409, BusinessErrorCode.INSUFFICIENT_INVENTORY, "調出地點庫存不足")
    dest_row = _lock_stock(db, product.id, target)
    src_row.quantity -= quantity
    dest_row.quantity += quantity
    src_row.location_name = source.name
    dest_row.location_name = target.name
    cleaned_reason = (reason or "").strip() or None
    _write_movement(
        db,
        movement_type="transfer_out",
        product_id=product.id,
        sku=product.sku,
        name=product.name,
        location_id=source.id,
        location_name=source.name,
        quantity_delta=-quantity,
        quantity_after=src_row.quantity,
        reason=cleaned_reason,
        source_type="transfer",
        source_id=source_id,
        operator_name=operator_name,
        seq=0,
    )
    _write_movement(
        db,
        movement_type="transfer_in",
        product_id=product.id,
        sku=product.sku,
        name=product.name,
        location_id=target.id,
        location_name=target.name,
        quantity_delta=quantity,
        quantity_after=dest_row.quantity,
        reason=cleaned_reason,
        source_type="transfer",
        source_id=source_id,
        operator_name=operator_name,
        seq=1,
    )


class InventoryService:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get_locations(self) -> List[InventoryLocationDto]:
        rows = ensure_locations(self.db)
        bindings = _bindings_by_location(self.db)
        return [_to_dto(row, bindings) for row in rows]

    def location_stock_summary(self) -> List[InventoryLocationStockSummary]:
        """One GROUP BY over product_inventory; every location is listed, empty ones as 0."""

        active = Product.status != "deleted"
        non_zero = ProductInventory.quantity != 0
        rows = self.db.execute(
            select(
                ProductInventory.location,
                func.coalesce(func.sum(case((active, ProductInventory.quantity), else_=0)), 0),
                func.coalesce(func.sum(case((and_(active, non_zero), 1), else_=0)), 0),
                func.coalesce(func.sum(case((non_zero, 1), else_=0)), 0),
            )
            .join(Product, Product.id == ProductInventory.product_id)
            .group_by(ProductInventory.location)
        ).all()
        totals = {row[0]: (int(row[1]), int(row[2]), int(row[3]) > 0) for row in rows}
        result: List[InventoryLocationStockSummary] = []
        for location in ensure_locations(self.db):
            total, count, has_stock = totals.get(location.id, (0, 0, False))
            result.append(
                InventoryLocationStockSummary(
                    locationId=location.id,
                    locationName=location.name,
                    totalQuantity=total,
                    productCount=count,
                    hasNonZeroStock=has_stock,
                )
            )
        return result

    def create_location(self, data: CreateInventoryLocationRequest) -> InventoryLocationDto:
        ensure_locations(self.db)
        lock_all_locations(self.db)
        row = insert_location(self.db, data.name, icon=data.icon, display_order=data.display_order)
        self._commit_location_name()
        return _to_dto(row)

    def update_location(self, location_id: str, data: UpdateInventoryLocationRequest) -> InventoryLocationDto:
        # Lock locations before stock rows. Checkout locks in that same order;
        # renaming first would wait on stock while checkout waits on the location.
        locked = lock_all_locations(self.db)
        row = next((item for item in locked if item.id == location_id), None)
        if row is None:
            _raise(404, BusinessErrorCode.LOCATION_NOT_FOUND, "找不到庫存地點")
        if data.name is not None:
            cleaned = data.name.strip()
            if not cleaned:
                _raise(400, BusinessErrorCode.INVALID_LOCATION_TRANSFER, "地點名稱不可空白")
            if cleaned != row.name and _name_taken(self.db, cleaned, exclude_id=row.id):
                _raise(409, BusinessErrorCode.LOCATION_NAME_TAKEN, "庫存點名稱已存在")
            row.name = cleaned
            self.db.execute(
                update(ProductInventory).where(ProductInventory.location == row.id).values(location_name=cleaned)
            )
        if data.icon is not None:
            row.icon = data.icon
        if data.display_order is not None:
            row.display_order = data.display_order
        self._commit_location_name()
        return _to_dto(row, _bindings_by_location(self.db))

    def delete_location(self, location_id: str, data: DeleteInventoryLocationRequest) -> DeleteInventoryLocationResponse:
        locked = lock_all_locations(self.db)
        source = next((row for row in locked if row.id == location_id), None)
        if source is None:
            _raise(404, BusinessErrorCode.LOCATION_NOT_FOUND, "找不到欲刪除的庫存地點")
        if source.system_role:
            label = SYSTEM_ROLE_LABELS.get(source.system_role, source.system_role)
            _raise(409, BusinessErrorCode.SYSTEM_LOCATION, f"系統庫存點（{label}）不能刪除，可以改名")
        if len(locked) <= MIN_LOCATION_COUNT:
            _raise(409, BusinessErrorCode.LAST_LOCATION, "至少要保留一個庫存點")
        stock_rows = list(
            self.db.scalars(
                select(ProductInventory).where(ProductInventory.location == source.id).with_for_update()
            ).all()
        )
        if any(row.quantity != 0 for row in stock_rows):
            _raise(409, BusinessErrorCode.LOCATION_NOT_EMPTY, "庫存點仍有數量（含負數），請先轉移或將數量改為 0")
        stores = list(
            self.db.scalars(
                select(StoreBranch)
                .where(
                    or_(
                        StoreBranch.inventory_location_id == source.id,
                        StoreBranch.returned_inventory_location_id == source.id,
                        StoreBranch.preorder_inventory_location_id == source.id,
                    )
                )
                .order_by(StoreBranch.name)
                .with_for_update()
            ).all()
        )
        rebound: List[ReboundStore] = []
        target: Optional[InventoryLocation] = None
        if stores:
            if not data.rebind_to_location:
                _raise(400, BusinessErrorCode.INVALID_LOCATION_TRANSFER, "請指定這些門市要改綁的庫存點")
            target = resolve_location_id(self.db, data.rebind_to_location)
            if target.id == source.id:
                _raise(400, BusinessErrorCode.INVALID_LOCATION_TRANSFER, "改綁目標不能是即將刪除的庫存點")
            for store in stores:
                if store.inventory_location_id == source.id:
                    store.inventory_location_id = target.id
                    rebound.append(ReboundStore(name=store.name, binding="normal", inventoryLocationId=target.id))
                if store.returned_inventory_location_id == source.id:
                    store.returned_inventory_location_id = target.id
                    rebound.append(ReboundStore(name=store.name, binding="returned", inventoryLocationId=target.id))
                if store.preorder_inventory_location_id == source.id:
                    store.preorder_inventory_location_id = target.id
                    rebound.append(ReboundStore(name=store.name, binding="preorder", inventoryLocationId=target.id))
        for row in stock_rows:
            self.db.delete(row)
        deleted_id = source.id
        try:
            # RESTRICT is checked per statement. Flush the zero rows and the
            # store rebinds first; deleting the location in the same flush
            # emits that DELETE while the rows are still there.
            self.db.flush()
            self.db.delete(source)
            self.db.commit()
        except IntegrityError as exc:
            if location_delete_blocked_by_store_fk(self.db, exc, deleted_id):
                _raise(409, BusinessErrorCode.INVENTORY_LOCATION_IN_USE, "仍有門市對應此地點，請改綁後再刪")
            raise
        return DeleteInventoryLocationResponse(deletedLocation=deleted_id, reboundStoreNames=rebound)

    def _commit_location_name(self) -> None:
        try:
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            if _is_unique_violation(exc):
                _raise(409, BusinessErrorCode.LOCATION_NAME_TAKEN, "庫存點名稱已存在")
            raise

    def transfer(self, data: InventoryTransferRequest, *, operator_name: str) -> None:
        lock_all_locations(self.db)
        product = _require_product(self.db, data.product_id)
        source = resolve_location_id(self.db, data.from_location)
        target = resolve_location_id(self.db, data.to_location)
        _pair(source, target)
        _move_quantity(
            self.db,
            product=product,
            source=source,
            target=target,
            quantity=data.quantity,
            source_id=_new_id("trf"),
            reason=data.reason,
            operator_name=operator_name,
        )
        self.db.commit()

    def move_all(self, data: MoveAllStockRequest, *, operator_name: str) -> None:
        lock_all_locations(self.db)
        source = resolve_location_id(self.db, data.from_location)
        target = resolve_location_id(self.db, data.to_location)
        _pair(source, target)
        rows = list(
            self.db.scalars(
                select(ProductInventory)
                .where(ProductInventory.location == source.id, ProductInventory.quantity != 0)
                .with_for_update()
            ).all()
        )
        product_ids = {row.product_id for row in rows}
        products_by_id = (
            {p.id: p for p in self.db.scalars(select(Product).where(Product.id.in_(product_ids))).all()}
            if product_ids
            else {}
        )
        cleaned_reason = (data.reason or "").strip() or None
        source_id = _new_id("trf")
        seq = 0
        for row in rows:
            moved = row.quantity
            product = products_by_id.get(row.product_id)
            dest = _lock_stock(self.db, row.product_id, target)
            row.quantity = 0
            dest.quantity += moved
            row.location_name = source.name
            dest.location_name = target.name
            _write_movement(
                self.db,
                movement_type="transfer_out",
                product_id=row.product_id,
                sku=product.sku if product else None,
                name=product.name if product else None,
                location_id=source.id,
                location_name=source.name,
                quantity_delta=-moved,
                quantity_after=0,
                reason=cleaned_reason,
                source_type="transfer",
                source_id=source_id,
                operator_name=operator_name,
                seq=seq,
            )
            seq += 1
            _write_movement(
                self.db,
                movement_type="transfer_in",
                product_id=row.product_id,
                sku=product.sku if product else None,
                name=product.name if product else None,
                location_id=target.id,
                location_name=target.name,
                quantity_delta=moved,
                quantity_after=dest.quantity,
                reason=cleaned_reason,
                source_type="transfer",
                source_id=source_id,
                operator_name=operator_name,
                seq=seq,
            )
            seq += 1
        self.db.commit()

    def adjust(self, data: InventoryAdjustRequest, *, operator_name: str) -> None:
        lock_all_locations(self.db)
        product = _require_product(self.db, data.product_id)
        location = resolve_location_id(self.db, data.location)
        row = _lock_stock(self.db, data.product_id, location)
        old_qty = row.quantity
        row.quantity = data.new_quantity
        row.location_name = location.name
        diff = data.new_quantity - old_qty
        log_id = _new_id("adj")
        _write_movement(
            self.db,
            movement_type="adjust",
            product_id=product.id,
            sku=product.sku,
            name=product.name,
            location_id=location.id,
            location_name=location.name,
            quantity_delta=diff,
            quantity_after=row.quantity,
            reason=data.reason,
            source_type="adjustment",
            source_id=log_id,
            operator_name=operator_name,
            seq=0,
        )
        self.db.commit()

    def batch_adjust(self, data: BatchInventoryAdjustRequest, *, operator_name: str) -> None:
        lock_all_locations(self.db)
        logged: List[InventoryItemAdjustment] = []
        log_id = _new_id("adj")
        for item in data.adjustments:
            product = _require_product(self.db, item.product_id)
            changes: List[InventoryLocationChange] = []
            for change in item.changes:
                location = resolve_location_id(self.db, change.location)
                row = _lock_stock(self.db, item.product_id, location)
                old_qty = row.quantity
                row.quantity = change.new_qty
                row.location_name = location.name
                diff = change.new_qty - old_qty
                changes.append(
                    InventoryLocationChange(
                        location=location.id,
                        locationName=location.name,
                        oldQty=old_qty,
                        newQty=change.new_qty,
                        diff=diff,
                    )
                )
            logged.append(
                InventoryItemAdjustment(
                    productId=product.id,
                    sku=product.sku,
                    barcode=product.barcode,
                    name=product.name,
                    brand=product.brand,
                    changes=changes,
                    summaryText=item.summary_text,
                )
            )
        seq = 0
        for item in logged:
            for change in item.changes:
                _write_movement(
                    self.db,
                    movement_type="adjust",
                    product_id=item.product_id,
                    sku=item.sku,
                    name=item.name,
                    location_id=change.location,
                    location_name=change.location_name,
                    quantity_delta=change.diff,
                    quantity_after=change.new_qty,
                    reason=data.note,
                    source_type="adjustment",
                    source_id=log_id,
                    operator_name=operator_name,
                    seq=seq,
                )
                seq += 1
        self.db.commit()

    def create_receipt(self, data: CreateInventoryReceiptRequest, *, operator_name: str) -> InventoryReceiptSchema:
        lock_all_locations(self.db)
        location = resolve_location_id(self.db, data.location_id)
        totals: dict[str, int] = {}
        for line in data.items:
            totals[line.product_id] = totals.get(line.product_id, 0) + line.quantity
        receipt_id = _new_id("rcv")
        cleaned_note = (data.note or "").strip() or None
        item_rows: List[InventoryReceiptItemSchema] = []
        for seq, (product_id, quantity) in enumerate(totals.items()):
            product = _require_product(self.db, product_id)
            row = _lock_stock(self.db, product_id, location)
            row.quantity += quantity
            row.location_name = location.name
            _write_movement(
                self.db,
                movement_type="receipt",
                product_id=product.id,
                sku=product.sku,
                name=product.name,
                location_id=location.id,
                location_name=location.name,
                quantity_delta=quantity,
                quantity_after=row.quantity,
                reason=cleaned_note,
                source_type="receipt",
                source_id=receipt_id,
                operator_name=operator_name,
                seq=seq,
            )
            item_rows.append(
                InventoryReceiptItemSchema(productId=product.id, sku=product.sku, name=product.name, quantity=quantity)
            )
        created_at = datetime.now(timezone.utc)
        supplier = (data.supplier or "").strip() or None
        self.db.add(
            InventoryReceipt(
                id=receipt_id,
                location_id=location.id,
                location_name=location.name,
                supplier=supplier,
                note=cleaned_note,
                operator_name=operator_name,
                created_at=created_at,
            )
        )
        self.db.commit()
        return InventoryReceiptSchema(
            id=receipt_id,
            locationId=location.id,
            locationName=location.name,
            supplier=supplier,
            note=cleaned_note,
            operatorName=operator_name,
            createdAt=created_at,
            items=item_rows,
            totalQuantity=sum(item.quantity for item in item_rows),
        )

    def search_logs(
        self,
        *,
        category: Optional[str] = None,
        include_checkout: bool = True,
        store_name: Optional[str] = None,
        location_id: Optional[str] = None,
        product_id: Optional[str] = None,
        keyword: Optional[str] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        start_business_date: Optional[date] = None,
        end_business_date: Optional[date] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> InventoryLogPage:
        op_created_at = func.min(InventoryMovement.created_at).label("op_created_at")
        stmt = select(
            InventoryMovement.source_type.label("source_type"),
            InventoryMovement.source_id.label("source_id"),
            op_created_at,
        )

        cat = (category or "").strip()
        if cat and cat != "all":
            if cat == "receipt":
                stmt = stmt.where(InventoryMovement.source_type == "receipt")
            elif cat == "adjustment":
                stmt = stmt.where(InventoryMovement.source_type.in_(("adjustment", "transfer")))
            elif cat == "checkout":
                stmt = stmt.where(InventoryMovement.source_type == "checkout_order")
            elif cat == "import":
                stmt = stmt.where(InventoryMovement.source_type == "import")
        elif not include_checkout:
            # 「全部類型」不含銷售／退貨：在分頁與 total 之前就排除結帳異動。
            stmt = stmt.where(InventoryMovement.source_type != "checkout_order")

        store_text = (store_name or "").strip()
        store_loc_ids: Optional[set[str]] = None
        if store_text:
            store = self.db.get(StoreBranch, store_text)
            if store is None:
                _raise(404, BusinessErrorCode.STORE_NOT_FOUND, "找不到門市")
            store_loc_ids = {
                store.inventory_location_id,
                store.returned_inventory_location_id,
                store.preorder_inventory_location_id,
            }

        loc_text = (location_id or "").strip()
        resolved_loc_id = LEGACY_LOCATION_IDS.get(loc_text, loc_text) if loc_text else None

        prod_text = (product_id or "").strip()
        kw_text = (keyword or "").strip()

        if kw_text:
            stmt = (
                stmt.outerjoin(Product, Product.id == InventoryMovement.product_id)
                .outerjoin(
                    InventoryReceipt,
                    and_(
                        InventoryMovement.source_type == "receipt",
                        InventoryReceipt.id == InventoryMovement.source_id,
                    ),
                )
                .outerjoin(
                    CheckoutOrder,
                    and_(
                        InventoryMovement.source_type == "checkout_order",
                        CheckoutOrder.id == InventoryMovement.source_id,
                    ),
                )
            )

        stmt = stmt.group_by(InventoryMovement.source_type, InventoryMovement.source_id)

        if store_loc_ids is not None:
            stmt = stmt.having(
                func.max(case((InventoryMovement.location_id.in_(store_loc_ids), 1), else_=0)) == 1
            )
        if resolved_loc_id:
            stmt = stmt.having(
                func.max(case((InventoryMovement.location_id == resolved_loc_id, 1), else_=0)) == 1
            )
        if prod_text:
            stmt = stmt.having(
                func.max(case((InventoryMovement.product_id == prod_text, 1), else_=0)) == 1
            )

        start_utc = utc_bound(start_date)
        end_utc = utc_bound(end_date)
        if start_utc is not None:
            stmt = stmt.having(op_created_at >= start_utc)
        if end_utc is not None:
            stmt = stmt.having(op_created_at < end_utc)
        # 營業日固定台北：起日台北 00:00（含）到迄日隔天台北 00:00（不含）。
        if start_business_date is not None:
            stmt = stmt.having(op_created_at >= taipei_day_start(start_business_date))
        if end_business_date is not None:
            stmt = stmt.having(op_created_at < taipei_day_start(end_business_date + timedelta(days=1)))

        if kw_text:
            alnum = "".join(ch for ch in kw_text if ch.isalnum())
            kw_clauses: List[ColumnElement] = [
                _contains_ci(InventoryMovement.source_id, kw_text),
                _contains_ci(InventoryMovement.operator_name, kw_text),
                _contains_ci(InventoryMovement.reason, kw_text),
                _contains_ci(InventoryMovement.sku, kw_text),
                _contains_ci(InventoryMovement.name, kw_text),
                _contains_ci(InventoryMovement.location_name, kw_text),
                _contains_ci(Product.sku, kw_text),
                _contains_ci(Product.name, kw_text),
                _contains_ci(Product.barcode, kw_text),
                _contains_ci(Product.brand, kw_text),
                _contains_ci(InventoryReceipt.supplier, kw_text),
                _contains_ci(InventoryReceipt.note, kw_text),
                _contains_ci(CheckoutOrder.order_number, kw_text),
                _contains_ci(CheckoutOrder.branch_name, kw_text),
                _contains_ci(CheckoutOrder.note, kw_text),
            ]
            if alnum:
                kw_clauses.append(_contains_ci(Product.normalized_sku, alnum))
            stmt = stmt.having(func.max(case((or_(*kw_clauses), 1), else_=0)) == 1)

        total = self.db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        if total == 0:
            return InventoryLogPage(items=[], page=page, pageSize=page_size, total=0)

        page_ops = self.db.execute(
            stmt.order_by(op_created_at.desc(), InventoryMovement.source_id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        if not page_ops:
            return InventoryLogPage(items=[], page=page, pageSize=page_size, total=total)

        op_keys = [(row[0], row[1]) for row in page_ops]
        source_ids = list({sid for _, sid in op_keys})

        all_movements = list(
            self.db.scalars(
                select(InventoryMovement)
                .where(InventoryMovement.source_id.in_(source_ids))
                .order_by(
                    InventoryMovement.seq.asc(),
                    InventoryMovement.created_at.asc(),
                    InventoryMovement.id.asc(),
                )
            ).all()
        )
        movements_by_op: dict[tuple[str, str], List[InventoryMovement]] = {}
        product_ids: set[str] = set()
        for mov in all_movements:
            movements_by_op.setdefault((mov.source_type, mov.source_id), []).append(mov)
            product_ids.add(mov.product_id)

        locations_by_id = {loc.id: loc.name for loc in list_locations(self.db)}
        products_by_id = (
            {p.id: p for p in self.db.scalars(select(Product).where(Product.id.in_(product_ids))).all()}
            if product_ids
            else {}
        )
        receipt_ids = [sid for stype, sid in op_keys if stype == "receipt"]
        receipts_by_id = (
            {
                r.id: r
                for r in self.db.scalars(select(InventoryReceipt).where(InventoryReceipt.id.in_(receipt_ids))).all()
            }
            if receipt_ids
            else {}
        )
        order_ids = [sid for stype, sid in op_keys if stype == "checkout_order"]
        orders_by_id = (
            {o.id: o for o in self.db.scalars(select(CheckoutOrder).where(CheckoutOrder.id.in_(order_ids))).all()}
            if order_ids
            else {}
        )

        logs: List[InventoryLog] = []
        for source_type, source_id, fallback_created_at in page_ops:
            movs = movements_by_op.get((source_type, source_id), [])
            if not movs:
                continue
            receipt = receipts_by_id.get(source_id) if source_type == "receipt" else None
            order = orders_by_id.get(source_id) if source_type == "checkout_order" else None

            by_product: dict[str, dict[str, List[InventoryMovement]]] = {}
            for mov in movs:
                prod_locs = by_product.setdefault(mov.product_id, {})
                prod_locs.setdefault(mov.location_id, []).append(mov)

            item_schemas: List[InventoryItemAdjustment] = []
            for prod_id, prod_locs in by_product.items():
                product = products_by_id.get(prod_id)
                sample_mov = next(iter(prod_locs.values()))[0]
                changes: List[InventoryLocationChange] = []
                for loc_id, loc_movs in prod_locs.items():
                    first_mov = loc_movs[0]
                    last_mov = loc_movs[-1]
                    old_qty = first_mov.quantity_after - first_mov.quantity_delta
                    new_qty = last_mov.quantity_after
                    diff = sum(m.quantity_delta for m in loc_movs)
                    loc_name = _display_location_name(loc_id, locations_by_id, last_mov.location_name)
                    changes.append(
                        InventoryLocationChange(
                            location=loc_id,
                            locationName=loc_name,
                            oldQty=old_qty,
                            newQty=new_qty,
                            diff=diff,
                        )
                    )
                item_schemas.append(
                    InventoryItemAdjustment(
                        productId=prod_id,
                        sku=(product.sku if product else None) or sample_mov.sku or "",
                        barcode=product.barcode if product else None,
                        name=(product.name if product else None) or sample_mov.name or "",
                        brand=product.brand if product else "",
                        changes=changes,
                        summaryText=_format_summary_text(changes),
                    )
                )

            reasons: List[str] = []
            for mov in movs:
                r = (mov.reason or "").strip()
                if r and r not in reasons:
                    reasons.append(r)
            mov_note = "、".join(reasons) if reasons else None

            if receipt is not None:
                created_at = receipt.created_at
                note = (receipt.note or "").strip() or mov_note
                supplier = (receipt.supplier or "").strip() or None
                order_number = None
                branch_name = None
            elif order is not None:
                created_at = order.created_at
                note = (order.note or "").strip() or mov_note
                supplier = None
                order_number = order.order_number
                branch_name = order.branch_name
            else:
                created_at = movs[0].created_at or fallback_created_at
                note = mov_note
                supplier = None
                order_number = None
                branch_name = None

            total_qty_change = sum(m.quantity_delta for m in movs)
            logs.append(
                InventoryLog(
                    id=source_id,
                    category=_category_for_source_type(source_type),
                    sourceType=source_type,  # type: ignore[arg-type]
                    createdAt=created_at,
                    operatorName=movs[0].operator_name,
                    totalQtyChange=total_qty_change,
                    note=note,
                    orderNumber=order_number,
                    branchName=branch_name,
                    supplier=supplier,
                    items=item_schemas,
                )
            )

        return InventoryLogPage(items=logs, page=page, pageSize=page_size, total=total)
