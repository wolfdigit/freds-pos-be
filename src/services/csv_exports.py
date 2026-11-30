"""Row builders for the list CSV exports. Filters match the corresponding list endpoints."""

from __future__ import annotations

from typing import Iterator, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.db.session import SessionFactory
from src.models.product import Product
from src.services.checkout_service import CheckoutService, DailySummaryRow
from src.services.csv_export import csv_response, format_taipei, iter_csv
from src.services.customer_service import VIP_TIER_NAME_MAP, CustomerService
from src.services.inventory_service import InventoryService, ensure_locations
from src.services.product_service import ProductService, StockFilters
from src.services.store_product_service import StoreProductService

_PAGE = 100

ORDER_COLUMNS = [
    "訂單編號",
    "時間",
    "門市",
    "收銀員",
    "會員",
    "電話",
    "金額",
    "商品小計",
    "折讓",
    "點數折抵",
    "運費",
    "付款方式",
    "退貨狀態",
    "退貨件數",
    "備註",
]
ORDER_DETAIL_COLUMNS = [
    "訂單編號",
    "時間",
    "門市",
    "會員",
    "SKU",
    "條碼",
    "品名",
    "數量",
    "單價",
    "小計",
    "點數折抵",
    "預購取貨",
    "退貨",
]
PRODUCT_COLUMNS = ["SKU", "條碼", "品名", "廠牌", "比例", "門市定價"]
LOG_COLUMNS = [
    "單據類型",
    "時間",
    "單號/訂單編號",
    "來源地點",
    "目的地點",
    "SKU",
    "品名",
    "數量變化",
    "原因",
    "操作人",
]
DAILY_COLUMNS = [
    "日期",
    "門市",
    "營業額",
    "訂單數",
    "銷售件數",
    "折讓",
    "點數折抵",
    "退貨件數",
    "退貨單數",
    "退貨金額",
    "現金淨額",
    "現金流入",
    "現金流出",
]
# Report labels (freds-pos-fe PAYMENT_METHOD_LABELS). Legacy types fold into the same column.
PAYMENT_COLUMNS = [
    ("現金", ("cash",)),
    ("轉帳(中信)", ("bank_transfer_ctbc", "bank_transfer")),
    ("轉帳(聯邦)", ("bank_transfer_ubot",)),
    ("信用卡", ("credit_card_physical", "credit_card")),
    ("官網刷卡", ("credit_card_online",)),
    ("LINE Pay", ("line_pay",)),
    ("貨到付款", ("cod",)),
]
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
]
# Same columns the store-product import reads (Excel headers plus 品牌, which the API row carries).
# 庫存量 is 0: import adds that number to stock, so a re-import of this file does not change quantities.
STORE_PRODUCT_COLUMNS = ["商品編號", "商品名稱", "售價1", "條碼", "品牌", "是否庫存", "庫存量"]

_STATUS_LABELS = {
    "completed": "正常完成",
    "partially_refunded": "部分已退款",
    "refunded": "已全額退款",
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


def _order_row(order) -> list:
    returned = sum(abs(item.quantity) for item in order.items if item.quantity < 0)
    return [
        order.order_number,
        format_taipei(order.created_at),
        order.branch_name,
        order.cashier_name,
        order.customer_name or "散客",
        order.customer_phone or "",
        order.total_amount,
        order.items_subtotal,
        order.discount_amount,
        order.points_discount_amount,
        order.shipping_fee,
        _payment_text(order.payments),
        _STATUS_LABELS.get(_enum(order.status), _enum(order.status)),
        returned,
        order.note or "",
    ]


def _line_points(item) -> int:
    if not item.points_discount_applied:
        return 0
    return (item.original_price - item.unit_price) * item.quantity


def _detail_row(order, item, barcode: str) -> list:
    return [
        order.order_number,
        format_taipei(order.created_at),
        order.branch_name,
        order.customer_name or "散客",
        item.sku,
        barcode,
        item.name,
        item.quantity,
        item.unit_price,
        item.subtotal,
        _line_points(item),
        _yes(bool(item.preorder_pickup)),
        _yes(item.quantity < 0),
    ]


def _barcodes(db: Session, product_ids: set[str]) -> dict[str, str]:
    if not product_ids:
        return {}
    rows = db.execute(select(Product.id, Product.barcode).where(Product.id.in_(product_ids))).all()
    return {product_id: barcode or "" for product_id, barcode in rows}


def _iter_order_rows(service: CheckoutService, filters: dict, detail: bool) -> Iterator[list]:
    page = 1
    while True:
        result = service.search(**filters, page=page, page_size=_PAGE)
        if not result.items:
            break
        barcodes: dict[str, str] = {}
        if detail:
            barcodes = _barcodes(
                service.db,
                {item.product_id for order in result.items for item in order.items},
            )
        for order in result.items:
            if detail:
                for item in order.items:
                    yield _detail_row(order, item, barcodes.get(item.product_id, ""))
            else:
                yield _order_row(order)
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


def export_orders(db: Session, *, detail: bool, **filters):
    header = ORDER_DETAIL_COLUMNS if detail else ORDER_COLUMNS
    name = "訂單明細" if detail else "銷售訂單"

    def validate() -> None:
        CheckoutService(db).search(**filters, page=1, page_size=1)

    def rows_for(db2: Session):
        return _iter_order_rows(CheckoutService(db2), filters, detail)

    return _stream(validate, rows_for, header, name)


def _product_header(locations) -> list[str]:
    return [*PRODUCT_COLUMNS, *[location.name for location in locations], "合計"]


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
                product.list_price,
                *[quantities.get(location_id, 0) for location_id in location_ids],
                product.total_inventory,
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


def _iter_log_rows(service: InventoryService, filters: dict) -> Iterator[list]:
    page = 1
    while True:
        result = service.search_logs(**filters, page=page, page_size=_PAGE)
        if not result.items:
            break
        for log in result.items:
            for item in log.items:
                source, destination = _route(item.changes)
                yield [
                    _log_type(log.source_type, item.changes),
                    format_taipei(log.created_at),
                    log.order_number or "",
                    source,
                    destination,
                    item.sku,
                    item.name,
                    _qty_change(item.changes),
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
        row.discount,
        row.points,
        row.returned_qty,
        row.return_orders,
        row.refund_amount,
        row.cash_net,
        row.cash_in,
        row.cash_out,
        *payment_cells,
    ]


def export_daily_report(db: Session, *, payment_method: Optional[str], **filters):
    rows = CheckoutService(db).daily_summary_rows(payment_method=payment_method, **filters)
    header = [*DAILY_COLUMNS, *[label for label, _types in PAYMENT_COLUMNS]]
    return csv_response(iter_csv(header, (_daily_row(row) for row in rows)), "每日報表")


def _iter_customer_rows(service: CustomerService, filters: dict) -> Iterator[list]:
    page = 1
    while True:
        result = service.search(**filters, page=page, page_size=_PAGE)
        if not result.items:
            break
        for customer in result.items:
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
        for item in result.items:
            yield [item.sku, item.name, item.list_price, item.barcode or "", item.brand, 1, 0]
        if page * _PAGE >= result.total:
            break
        page += 1
        service.db.expire_all()


def export_store_products(db: Session, store_name: str, *, keyword: Optional[str], in_list: Optional[bool]):
    def validate() -> None:
        StoreProductService(db).page(store_name, keyword=keyword, in_list=in_list, page=1, page_size=1)

    def rows_for(db2: Session):
        return _iter_store_product_rows(StoreProductService(db2), store_name, keyword, in_list)

    return _stream(validate, rows_for, STORE_PRODUCT_COLUMNS, f"門市商品清單_{store_name}")
