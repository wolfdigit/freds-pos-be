"""Row builders for the list CSV exports. Filters match the corresponding list endpoints."""

from __future__ import annotations

from typing import Iterator, Optional, Sequence

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from src.db.session import SessionFactory
from src.models.checkout import CheckoutOrder, CheckoutOrderItem
from src.models.customer import Customer
from src.models.product import Product
from src.models.system import StoreBranch
from src.schemas.customer import VipTier
from src.core.timeutil import parse_year_month
from src.services.checkout_service import (
    CheckoutService,
    CrossPeriodRow,
    DailySummaryRow,
    _points_discount_for_line,
    _sum_summary_rows,
    store_label_text,
)
from src.services.csv_export import csv_response, format_taipei, iter_csv
from src.services.customer_service import VIP_TIER_NAME_MAP, CustomerService
from src.services.inventory_service import InventoryService, ensure_locations
from src.services.product_service import ProductService, StockFilters
from src.services.store_product_service import StoreProductService

_PAGE = 100

# One row per order line. Order fields repeat on every line of that order.
# `detail` is accepted and ignored; both values use this header and filename 銷售訂單.
ORDER_COLUMNS = [
    "訂單編號",
    "建立時間",
    "更新時間",
    "門市",
    "收銀員",
    "建檔人員",
    "更新人員",
    "訂單狀態",
    "會員姓名",
    "會員電話",
    "會員等級",
    "商品小計(改價後)",
    "手動改價折讓",
    "點數折抵總額",
    "運費",
    "實收總額",
    "付款方式",
    "現金支付",
    "中信轉帳",
    "聯邦轉帳",
    "信用卡付款",
    "官網刷卡",
    "LINE Pay",
    "貨到付款",
    "付款交易參考碼",
    "曾更改付款方式",
    "訂單退貨總件數",
    "訂單備註",
    "SKU",
    "條碼",
    "廠牌",
    "比例",
    "品名",
    "數量",
    "定價(改價前)",
    "成交單價(改價後)",
    "是否手動改價",
    "改價原因",
    "品項小計(改價後)",
    "是否點數折抵",
    "品項點數折抵金額",
    "預購取貨",
    "是否退貨列",
    "已退貨數量",
    "退貨回補庫存",
    "退貨原因",
    "原訂單編號",
    "扣庫地點",
    "品項備註",
]
PRODUCT_LEAD = ["SKU", "條碼", "品名", "廠牌", "比例", "規格", "材質", "顏色", "門市定價", "VIP價", "狀態", "備註"]
PRODUCT_TAIL = ["總庫存", "建檔時間", "建檔人員", "更新時間", "更新人員"]
LOG_COLUMNS = [
    "單據類型",
    "來源類型",
    "時間",
    "單號/訂單編號",
    "門市",
    "供應商",
    "來源地點",
    "目的地點",
    "SKU",
    "條碼",
    "廠牌",
    "品名",
    "異動前數量",
    "異動後數量",
    "數量變化",
    "整單總異動量",
    "異動摘要",
    "原因/備註",
    "操作人",
]
DAILY_COLUMNS = [
    "日期",
    "門市",
    "營業額",
    "訂單數",
    "銷售件數",
    "價格調整",
    "點數折抵",
    "運費總計",
    "毛銷售額(改價前)",
    "淨銷售件數",
    "客單價",
    "退貨件數",
    "退貨單數",
    "退貨金額",
    "現金淨額",
    "現金流入",
    "現金流出",
]
# Report labels (freds-pos-fe PAYMENT_METHOD_LABELS). Legacy types fold into the same column.
PAYMENT_COLUMNS = [
    ("現金支付", ("cash",)),
    ("中信轉帳", ("bank_transfer_ctbc", "bank_transfer")),
    ("聯邦轉帳", ("bank_transfer_ubot",)),
    ("信用卡付款", ("credit_card_physical", "credit_card")),
    ("官網刷卡", ("credit_card_online",)),
    ("LINE Pay", ("line_pay",)),
    ("貨到付款", ("cod",)),
]
# 跨日／跨月退款：本期辦理、歸屬營業日在本期外的退貨單。不在上面的加總裡，另外列在最後。
# 付款欄是付款列加總（退款為負數）。門市篩選用辦理門市。
def cross_period_columns(prefix: str) -> list[str]:
    return [
        f"{prefix}單數",
        f"{prefix}件數",
        f"{prefix}金額",
        *[f"{prefix}-{label}" for label, _types in PAYMENT_COLUMNS],
    ]


CROSS_DAY_COLUMNS = cross_period_columns("跨日退款")
CROSS_MONTH_COLUMNS = cross_period_columns("跨月退款")
CUSTOMER_COLUMNS = [
    "姓名",
    "電話",
    "信箱",
    "會員等級",
    "累積消費",
    "備註",
    "建檔時間",
    "建檔人員",
    "更新時間",
    "更新人員",
    "訂單數",
    "退貨單數",
    "最近消費時間",
    "最後消費門市",
]
# The first seven columns are what the store-product import reads.
# 庫存量 is 0: import adds that number to stock, so a re-import of this file does not change quantities.
STORE_PRODUCT_COLUMNS = ["商品編號", "商品名稱", "售價1", "條碼", "品牌", "是否庫存", "庫存量"]
STORE_PRODUCT_EXTRA = ["比例", "規格", "材質", "顏色", "VIP價", "門市現有庫存", "總庫存", "狀態", "備註", "建檔時間", "更新時間"]

_STATUS_LABELS = {
    "completed": "正常完成",
    "partially_refunded": "部分已退款",
    "refunded": "已全額退款",
}
_PRODUCT_STATUS = {"active": "上架", "deleted": "已下架"}
_SOURCE_LABELS = {
    "receipt": "進貨",
    "adjustment": "調整",
    "transfer": "調撥",
    "checkout_order": "結帳",
    "import": "匯入",
}
_PAYMENT_LABELS = {payment_type: label for label, types in PAYMENT_COLUMNS for payment_type in types}


def _enum(value: object) -> str:
    raw = getattr(value, "value", value)
    return "" if raw is None else str(raw)


def _yes(flag: bool) -> str:
    return "是" if flag else "否"


def _payment_text(payments) -> str:
    parts = []
    for payment in payments:
        label = _PAYMENT_LABELS.get(_enum(payment.type), payment.name or _enum(payment.type))
        parts.append(f"{label} {payment.amount}")
    return "、".join(parts)


def _payment_amounts(payments) -> list[int]:
    totals: dict[str, int] = {}
    for payment in payments:
        key = _enum(payment.type)
        totals[key] = totals.get(key, 0) + payment.amount
    return [sum(totals.get(payment_type, 0) for payment_type in types) for _label, types in PAYMENT_COLUMNS]


def _payment_refs(payments) -> str:
    return "、".join(ref for payment in payments if (ref := (payment.transaction_ref or "").strip()))


def _line_points(item) -> int:
    """品項點數折抵金額：與結帳 API 相同，min(原價, 360) × 數量；扣完 360 後的手動改價不算在這裡。"""
    if not item.points_discount_applied:
        return 0
    return _points_discount_for_line(item.original_price, item.quantity)


def _restock_label(item) -> str:
    if item.quantity >= 0:
        return ""
    return "否" if item.restock is False else "是"


def _tier_name(raw: Optional[str]) -> str:
    if not raw:
        return ""
    try:
        return VIP_TIER_NAME_MAP[VipTier(raw)]
    except ValueError:
        return raw


def _product_status(value) -> str:
    raw = _enum(value)
    return _PRODUCT_STATUS.get(raw, raw)


def _lookup_map(db: Session, statement) -> dict:
    return {key: value for key, value in db.execute(statement).all()}


def _order_line_row(order, item, barcode: str, tier: str, original_number: str) -> list:
    # Sale lines: units later returned. Return lines: units this ticket returns.
    returned = sum(line.returned_quantity for line in order.items if line.quantity > 0) + sum(
        abs(line.quantity) for line in order.items if line.quantity < 0
    )
    return [
        order.order_number,
        format_taipei(order.created_at),
        format_taipei(order.updated_at),
        order.branch_name,
        order.cashier_name,
        order.created_by or "",
        order.updated_by or "",
        _STATUS_LABELS.get(_enum(order.status), _enum(order.status)),
        order.customer_name or "",
        order.customer_phone or "",
        tier,
        order.items_subtotal,
        order.discount_amount,
        order.points_discount_amount,
        order.shipping_fee,
        order.total_amount,
        _payment_text(order.payments),
        *_payment_amounts(order.payments),
        _payment_refs(order.payments),
        _yes(bool(order.payment_changes)),
        returned,
        order.note or "",
        item.sku,
        barcode,
        item.brand or "",
        item.scale or "",
        item.name,
        item.quantity,
        item.original_price,
        item.unit_price,
        _yes(bool(item.is_manual_price)),
        item.price_diff_reason or "",
        item.subtotal,
        _yes(bool(item.points_discount_applied)),
        _line_points(item),
        _yes(bool(item.preorder_pickup)),
        _yes(item.quantity < 0),
        item.returned_quantity,
        _restock_label(item),
        item.return_reason or "",
        original_number,
        item.inventory_location_name or "",
        item.note or "",
    ]


def _iter_order_rows(service: CheckoutService, filters: dict) -> Iterator[list]:
    page = 1
    while True:
        result = service.search(**filters, page=page, page_size=_PAGE)
        if not result.items:
            break
        product_ids = {item.product_id for order in result.items for item in order.items}
        customer_ids = {order.customer_id for order in result.items if order.customer_id}
        original_ids = {
            item.original_order_id
            for order in result.items
            for item in order.items
            if item.original_order_id
        }
        barcodes = (
            _lookup_map(service.db, select(Product.id, Product.barcode).where(Product.id.in_(product_ids)))
            if product_ids
            else {}
        )
        tiers = (
            _lookup_map(service.db, select(Customer.id, Customer.vip_tier).where(Customer.id.in_(customer_ids)))
            if customer_ids
            else {}
        )
        original_numbers = (
            _lookup_map(
                service.db,
                select(CheckoutOrder.id, CheckoutOrder.order_number).where(CheckoutOrder.id.in_(original_ids)),
            )
            if original_ids
            else {}
        )
        for order in result.items:
            tier = _tier_name(tiers.get(order.customer_id)) if order.customer_id else ""
            for item in order.items:
                yield _order_line_row(
                    order,
                    item,
                    barcodes.get(item.product_id) or "",
                    tier,
                    original_numbers.get(item.original_order_id, "") if item.original_order_id else "",
                )
        if page * _PAGE >= result.total:
            break
        page += 1
        service.db.expire_all()


def _stream(validate, rows_for, header: Sequence[str], download_name: str):
    validate()

    def chunks():
        db = SessionFactory()
        try:
            yield from iter_csv(header, rows_for(db))
        finally:
            db.close()

    return csv_response(chunks(), download_name)


def export_orders(db: Session, *, detail: bool = False, **filters):
    """`detail` is kept for older clients. Omitted, false, and true all return one row per line."""
    del detail

    def validate() -> None:
        CheckoutService(db).search(**filters, page=1, page_size=1)

    def rows_for(db2: Session):
        return _iter_order_rows(CheckoutService(db2), filters)

    return _stream(validate, rows_for, ORDER_COLUMNS, "銷售訂單")


def _product_header(locations) -> list[str]:
    return [*PRODUCT_LEAD, *[location.name for location in locations], *PRODUCT_TAIL]


def _iter_product_rows(service: ProductService, filters: dict, location_ids: Sequence[str]) -> Iterator[list]:
    page = 1
    while True:
        result = service.search_page(**filters, page=page, page_size=_PAGE)
        if not result.items:
            break
        for product in result.items:
            quantities = {row.location: row.quantity for row in product.inventories}
            yield [
                product.sku,
                product.barcode or "",
                product.name,
                product.brand,
                product.scale or "",
                product.spec or "",
                product.material or "",
                product.color or "",
                product.list_price,
                "" if product.vip_price is None else product.vip_price,
                _product_status(product.status),
                product.note or "",
                *[quantities.get(location_id, 0) for location_id in location_ids],
                product.total_inventory,
                format_taipei(product.created_at),
                product.created_by or "",
                format_taipei(product.updated_at),
                product.updated_by or "",
            ]
        if page * _PAGE >= result.total:
            break
        page += 1
        service.db.expire_all()


def export_products(
    db: Session,
    *,
    login_store: Optional[str],
    store_name: Optional[str],
    keyword: Optional[str],
    scale: Optional[str],
    brand: Optional[str],
    barcode: Optional[str],
    in_inventory_only: bool,
    stock: Optional[StockFilters],
    all_products: bool,
    product_status: str = "active",
):
    service = ProductService(db)
    context_store = service.context_store_name(login_store, store_name)
    filters = dict(
        keyword=keyword,
        scale=scale,
        brand=brand,
        barcode=barcode,
        in_inventory_only=in_inventory_only,
        stock=stock if stock is not None and stock != StockFilters() else None,
        store_name=context_store,
        all_products=all_products,
        product_status=product_status,
    )
    # Validate filters (unknown store / location) before the first byte.
    service.search_page(**filters, page=1, page_size=1)
    locations = ensure_locations(db)
    header = _product_header(locations)
    location_ids = [location.id for location in locations]

    def rows_for(db2: Session):
        return _iter_product_rows(ProductService(db2), filters, location_ids)

    def chunks():
        db2 = SessionFactory()
        try:
            yield from iter_csv(header, rows_for(db2))
        finally:
            db2.close()

    return csv_response(chunks(), "商品庫存")


def _is_transfer(changes) -> bool:
    return len(changes) == 2 and changes[0].diff + changes[1].diff == 0 and changes[0].diff != 0


def _log_type(source_type: str, changes) -> str:
    if source_type == "receipt":
        return "進貨入庫"
    if source_type == "import":
        return "匯入"
    if source_type == "transfer" or (source_type == "adjustment" and _is_transfer(changes)):
        return "庫存調撥"
    if source_type == "checkout_order":
        net = sum(change.diff for change in changes)
        return "結帳退貨" if net > 0 else "結帳銷售"
    return "庫存調整"


def _route(changes) -> tuple[str, str]:
    sources: list[str] = []
    destinations: list[str] = []
    for change in changes:
        if change.diff < 0:
            sources.append(change.location_name or "")
        elif change.diff > 0:
            destinations.append(change.location_name or "")
    return "、".join(sources), "、".join(destinations)


def _qty_change(changes) -> int:
    if _is_transfer(changes):
        return abs(changes[0].diff)
    return sum(change.diff for change in changes)


def _before_after(changes) -> tuple[object, object]:
    if not changes:
        return "", ""
    if len(changes) == 1:
        return changes[0].old_qty, changes[0].new_qty
    source = next((change for change in changes if change.diff < 0), None)
    if source is not None and _is_transfer(changes):
        return source.old_qty, source.new_qty
    primary = max(changes, key=lambda change: abs(change.diff))
    return primary.old_qty, primary.new_qty


def _iter_log_rows(service: InventoryService, filters: dict) -> Iterator[list]:
    page = 1
    while True:
        result = service.search_logs(**filters, page=page, page_size=_PAGE)
        if not result.items:
            break
        for log in result.items:
            source_type = _enum(log.source_type)
            for item in log.items:
                source, destination = _route(item.changes)
                before, after = _before_after(item.changes)
                yield [
                    _log_type(source_type, item.changes),
                    _SOURCE_LABELS.get(source_type, source_type),
                    format_taipei(log.created_at),
                    log.order_number or "",
                    log.branch_name or "",
                    log.supplier or "",
                    source,
                    destination,
                    item.sku,
                    item.barcode or "",
                    item.brand or "",
                    item.name,
                    before,
                    after,
                    _qty_change(item.changes),
                    log.total_qty_change,
                    item.summary_text or "",
                    log.note or "",
                    log.operator_name,
                ]
        if page * _PAGE >= result.total:
            break
        page += 1
        service.db.expire_all()


def export_inventory_logs(db: Session, **filters):
    def validate() -> None:
        InventoryService(db).search_logs(**filters, page=1, page_size=1)

    def rows_for(db2: Session):
        return _iter_log_rows(InventoryService(db2), filters)

    return _stream(validate, rows_for, LOG_COLUMNS, "庫存異動紀錄")


def _daily_row(row: DailySummaryRow) -> list:
    amounts = row.payments
    payment_cells = [sum(amounts.get(payment_type, 0) for payment_type in types) for _label, types in PAYMENT_COLUMNS]
    return [
        row.day.isoformat(),
        row.store_label,
        row.revenue,
        row.orders,
        row.sold_qty,
        # 與結帳、收據的「價格調整」相同：減價為負、加價為正（報表資料 row.discount 減價為正）。
        -row.discount or 0,
        row.points,
        row.shipping,
        row.gross,
        row.net_qty,
        "" if row.average_ticket is None else row.average_ticket,
        row.returned_qty,
        row.return_orders,
        row.refund_amount,
        row.cash_net,
        row.cash_in,
        row.cash_out,
        *payment_cells,
    ]


def _cross_cells(cross: Optional[CrossPeriodRow]) -> list:
    if cross is None:
        cross = CrossPeriodRow()
    amounts = cross.payments or {}
    return [
        cross.count,
        cross.returned_qty,
        cross.refund_amount,
        *[sum(amounts.get(payment_type, 0) for payment_type in types) for _label, types in PAYMENT_COLUMNS],
    ]


def export_daily_report(db: Session, *, payment_method: Optional[str | Sequence[str]] = None, **filters):
    service = CheckoutService(db)
    rows = service.daily_summary_rows(payment_method=payment_method, **filters)
    cross = service.cross_day_refunds_by_day([row.day for row in rows], payment_method=payment_method, **filters)
    header = [*DAILY_COLUMNS, *[label for label, _types in PAYMENT_COLUMNS], *CROSS_DAY_COLUMNS]
    return csv_response(
        iter_csv(header, ([*_daily_row(row), *_cross_cells(cross.get(row.day))] for row in rows)),
        "每日報表",
    )


def _monthly_row(month: str, row: DailySummaryRow) -> list:
    cells = _daily_row(row)
    cells[0] = month
    return cells


def export_monthly_report(db: Session, *, month: str, payment_method: Optional[str | Sequence[str]] = None, **filters):
    first, last = parse_year_month(month)
    service = CheckoutService(db)
    scoped = {**filters, "business_date": None, "business_date_from": first, "business_date_to": last}
    rows = service.daily_summary_rows(payment_method=payment_method, **scoped)
    store_label = store_label_text(filters.get("store_name"))
    row = _sum_summary_rows(rows, store_label=store_label, day=first)
    cross = service.cross_period_refunds(first, last, payment_method=payment_method, **scoped)
    header = [*DAILY_COLUMNS, *[label for label, _types in PAYMENT_COLUMNS], *CROSS_MONTH_COLUMNS]
    cells = [*_monthly_row(f"{first.year:04d}-{first.month:02d}", row), *_cross_cells(cross)]
    return csv_response(iter_csv(header, [cells]), "每月報表")


def _customer_order_stats(db: Session, customer_ids: Sequence[str]) -> dict:
    """訂單數, 退貨單數, 最近消費時間, 最後消費門市. Walk-in orders are not included.

    訂單數 counts sales orders only: an order with at least one sold line (quantity > 0).
    A pure return ticket (every line negative) is left out of 訂單數 and counted in 退貨單數.
    """
    if not customer_ids:
        return {}
    sales = dict(
        db.execute(
            select(CheckoutOrder.customer_id, func.count(func.distinct(CheckoutOrder.id)))
            .join(
                CheckoutOrderItem,
                and_(CheckoutOrderItem.order_id == CheckoutOrder.id, CheckoutOrderItem.quantity > 0),
            )
            .where(CheckoutOrder.customer_id.in_(customer_ids))
            .group_by(CheckoutOrder.customer_id)
        ).all()
    )
    counts = db.execute(
        select(
            CheckoutOrder.customer_id,
            func.count(CheckoutOrder.id),
            func.max(CheckoutOrder.created_at),
        )
        .where(CheckoutOrder.customer_id.in_(customer_ids))
        .group_by(CheckoutOrder.customer_id)
    ).all()
    returns = dict(
        db.execute(
            select(CheckoutOrder.customer_id, func.count(func.distinct(CheckoutOrder.id)))
            .join(
                CheckoutOrderItem,
                and_(CheckoutOrderItem.order_id == CheckoutOrder.id, CheckoutOrderItem.quantity < 0),
            )
            .where(CheckoutOrder.customer_id.in_(customer_ids))
            .group_by(CheckoutOrder.customer_id)
        ).all()
    )
    ranked = (
        select(
            CheckoutOrder.customer_id.label("customer_id"),
            CheckoutOrder.branch_name.label("branch_name"),
            func.row_number()
            .over(
                partition_by=CheckoutOrder.customer_id,
                order_by=(CheckoutOrder.created_at.desc(), CheckoutOrder.id.desc()),
            )
            .label("rn"),
        )
        .where(CheckoutOrder.customer_id.in_(customer_ids))
        .subquery()
    )
    latest = dict(
        db.execute(select(ranked.c.customer_id, ranked.c.branch_name).where(ranked.c.rn == 1)).all()
    )
    return {
        customer_id: (
            int(sales.get(customer_id, 0)),
            int(returns.get(customer_id, 0)),
            last_at,
            latest.get(customer_id, "") or "",
        )
        for customer_id, _all_orders, last_at in counts
    }


def _iter_customer_rows(service: CustomerService, filters: dict) -> Iterator[list]:
    page = 1
    while True:
        result = service.search(**filters, page=page, page_size=_PAGE)
        if not result.items:
            break
        stats = _customer_order_stats(service.db, [customer.id for customer in result.items])
        for customer in result.items:
            order_count, return_count, last_at, last_store = stats.get(customer.id, (0, 0, None, ""))
            tier = customer.vip_tier
            yield [
                customer.name,
                customer.phone or "",
                customer.email or "",
                VIP_TIER_NAME_MAP.get(tier, customer.vip_tier_name),
                customer.total_spent,
                customer.note or "",
                format_taipei(customer.created_at),
                customer.created_by or "",
                format_taipei(customer.updated_at),
                customer.updated_by or "",
                order_count,
                return_count,
                format_taipei(last_at),
                last_store,
            ]
        if page * _PAGE >= result.total:
            break
        page += 1
        service.db.expire_all()


def export_customers(db: Session, **filters):
    def validate() -> None:
        CustomerService(db).search(**filters, page=1, page_size=1)

    def rows_for(db2: Session):
        return _iter_customer_rows(CustomerService(db2), filters)

    return _stream(validate, rows_for, CUSTOMER_COLUMNS, "會員清單")


def _iter_store_product_rows(service: StoreProductService, store_name: str, keyword, in_list) -> Iterator[list]:
    page = 1
    while True:
        result = service.page(store_name, keyword=keyword, in_list=in_list, page=page, page_size=_PAGE)
        if not result.items:
            break
        product_ids = [item.product_id for item in result.items]
        products = {
            product.id: product
            for product in service.db.scalars(select(Product).where(Product.id.in_(product_ids))).unique().all()
        }
        store = service.db.get(StoreBranch, store_name)
        location_id = store.inventory_location_id if store is not None else None
        for item in result.items:
            product = products.get(item.product_id)
            quantities = {row.location: row.quantity for row in (product.inventories if product is not None else [])}
            store_qty = quantities.get(location_id, 0) if location_id else 0
            yield [
                item.sku,
                item.name,
                item.list_price,
                item.barcode or "",
                item.brand,
                1,
                0,
                ((product.scale if product is not None else item.scale) or ""),
                (product.spec or "") if product is not None else "",
                (product.material or "") if product is not None else "",
                (product.color or "") if product is not None else "",
                "" if product is None or product.vip_price is None else product.vip_price,
                store_qty,
                sum(quantities.values()),
                _product_status(product.status) if product is not None else "",
                (product.note or "") if product is not None else "",
                format_taipei(product.created_at) if product is not None else "",
                format_taipei(product.updated_at) if product is not None else "",
            ]
        if page * _PAGE >= result.total:
            break
        page += 1
        service.db.expire_all()


def export_store_products(db: Session, store_name: str, *, keyword: Optional[str], in_list: Optional[bool]):
    def validate() -> None:
        StoreProductService(db).page(store_name, keyword=keyword, in_list=in_list, page=1, page_size=1)

    def rows_for(db2: Session):
        return _iter_store_product_rows(StoreProductService(db2), store_name, keyword, in_list)

    return _stream(validate, rows_for, [*STORE_PRODUCT_COLUMNS, *STORE_PRODUCT_EXTRA], f"門市商品清單_{store_name}")
