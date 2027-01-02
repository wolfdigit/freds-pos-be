from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import List, Optional, Sequence

from sqlalchemy import and_, case, exists, false as sql_false, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased, selectinload
from sqlalchemy.sql.elements import ColumnElement

from src.core.exceptions import BusinessException
from src.core.timeutil import TAIPEI, as_utc, taipei_day_range, utc_bound, utc_now
from src.models.checkout import (
    CheckoutOrder,
    CheckoutOrderItem,
    CheckoutPayment,
    CheckoutPaymentChange,
)
from src.models.customer import Customer
from src.models.product import Product
from src.models.system import OAuthAccount, StoreBranch, StoreProduct
from src.schemas.checkout import (
    CheckoutOrder as CheckoutOrderSchema,
    CheckoutOrderItem as CheckoutOrderItemSchema,
    CheckoutOrderSearchResponse,
    CheckoutReceipt,
    CrossPeriodRefunds,
    DailyReportPaymentStat,
    DailyReportResponse,
    MonthlyReportResponse,
    PointsRedemptionItem,
    PointsRedemptionReport,
    CreateOrderItem,
    CreateOrderRequest,
    OrderKind,
    OrderStatus,
    PaymentChange,
    PaymentChangeLine,
    PaymentMethodType,
    PaymentTender,
    UpdateOrderPaymentsRequest,
)
from src.schemas.common import BusinessErrorCode
from src.services.auth_service import AuthService, Principal
from src.services.phone import normalize_phone, normalize_phone_or_none
from src.services.inventory_service import apply_checkout_stock, lock_checkout_store
from src.services.product_service import normalize_sku

_DAILY_SPAN_CAP = 366


@dataclass
class DailySummaryRow:
    """One calendar day of the reports-page summary. Payment amounts are keyed by tender type."""

    day: date
    store_label: str
    revenue: int
    orders: int
    sold_qty: int
    discount: int
    points: int
    returned_qty: int
    return_orders: int
    refund_amount: int
    cash_net: int
    cash_in: int
    cash_out: int
    payments: dict
    shipping: int
    gross: int
    net_qty: int
    average_ticket: Optional[int]


def _as_taipei(value: datetime) -> datetime:
    return as_utc(value).astimezone(TAIPEI)


def _round_half_away(value: float) -> int:
    if value >= 0:
        return int(value + 0.5)
    return int(value - 0.5)


def _taipei_days(start: Optional[datetime], end: Optional[datetime]) -> Optional[List[date]]:
    """Inclusive Taipei dates for a half-open createdAt range, or None when the range is open or huge.

    `end` at Taipei midnight is exclusive, matching GET /checkout/orders. A span longer than
    a year keeps only days that actually have orders (the caller treats None that way).
    """
    if start is None or end is None:
        return None
    first = _as_taipei(start).date()
    end_local = _as_taipei(end)
    midnight = (
        end_local.hour == 0
        and end_local.minute == 0
        and end_local.second == 0
        and end_local.microsecond == 0
    )
    last_exclusive = end_local.date() if midnight else end_local.date() + timedelta(days=1)
    if last_exclusive <= first:
        return []
    if (last_exclusive - first).days > _DAILY_SPAN_CAP:
        return None
    days: List[date] = []
    cursor = first
    while cursor < last_exclusive:
        days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _inclusive_taipei_days(start: Optional[date], end: Optional[date]) -> Optional[List[date]]:
    """含起迄的台北日曆日。只給一端時回 None（呼叫端再從有訂單的日期過濾）。"""
    if start is None or end is None:
        return None
    if end < start:
        return []
    if (end - start).days + 1 > _DAILY_SPAN_CAP:
        return None
    days: List[date] = []
    cursor = start
    while cursor <= end:
        days.append(cursor)
        cursor += timedelta(days=1)
    return days


# 指向 product.id 的外鍵。結帳寫入時撞到它，代表商品在檢查之後已不存在。
PRODUCT_FKS = (
    "product_inventory_product_id_fkey",
    "checkout_order_item_product_id_fkey",
)
_FK_PRODUCT_ID_RE = re.compile(r"Key \(product_id\)=\(([^)]*)\)")

# 付款方式顯示名稱，跟前端 PAYMENT_METHOD_LABELS 一致。事後更改付款方式時由這裡重新產生 name。
PAYMENT_METHOD_LABELS = {
    PaymentMethodType.CASH.value: "現金支付",
    PaymentMethodType.BANK_TRANSFER_CTBC.value: "中信轉帳",
    PaymentMethodType.BANK_TRANSFER_UBOT.value: "聯邦轉帳",
    PaymentMethodType.CREDIT_CARD_PHYSICAL.value: "信用卡付款",
    PaymentMethodType.CREDIT_CARD_ONLINE.value: "官網刷卡",
    PaymentMethodType.LINE_PAY.value: "LINE Pay",
    PaymentMethodType.COD.value: "貨到付款",
}


def payment_name(payment_type: str, amount: int) -> str:
    """跟結帳畫面相同：退款（負數）加「退款」字尾。"""
    label = PAYMENT_METHOD_LABELS[payment_type]
    return f"{label}退款" if amount < 0 else label


_NONE_FILTER = "__none__"


def scope_values(value: Optional[str | Sequence[str]]) -> Optional[list[str]]:
    """None = 不限。[] = 沒有任何一筆。其餘是選到的值（OR）。空白與 all 忽略。"""
    if value is None:
        return None
    raw = [value] if isinstance(value, str) else list(value)
    if len(raw) == 0:
        return []
    names: list[str] = []
    for item in raw:
        text = (item or "").strip()
        if not text or text == "all":
            continue
        names.append(text)
    if not names:
        return None
    if all(name == _NONE_FILTER for name in names):
        return []
    seen: list[str] = []
    for name in names:
        if name == _NONE_FILTER or name in seen:
            continue
        seen.append(name)
    return seen


def payment_scope(value: Optional[str | Sequence[str]]) -> Optional[list[str]]:
    names = scope_values(value)
    if not names:
        return names
    unknown = [name for name in names if name not in PAYMENT_METHOD_LABELS]
    if unknown:
        _raise(422, BusinessErrorCode.INVALID_PAYMENT, "不支援的付款方式")
    return names


def store_label_text(store_name: Optional[str | Sequence[str]]) -> str:
    names = scope_values(store_name)
    if names is None:
        return "全部門市"
    if not names:
        return "無門市"
    return "、".join(names)


def _with_payment_method(stmt, payment_method: Optional[str | Sequence[str]]):
    pay_types = payment_scope(payment_method)
    if pay_types is None:
        return stmt
    if not pay_types:
        return stmt.where(sql_false())
    return stmt.where(
        exists(
            select(CheckoutPayment.id).where(
                CheckoutPayment.order_id == CheckoutOrder.id,
                CheckoutPayment.type.in_(pay_types),
            )
        )
    )


def _has_positive_line(order_id_col) -> ColumnElement:
    """這張單有任何正數量列（銷售或換貨）。"""
    line = aliased(CheckoutOrderItem)
    return exists(select(line.id).where(line.order_id == order_id_col, line.quantity > 0))


def _has_negative_line(order_id_col) -> ColumnElement:
    line = aliased(CheckoutOrderItem)
    return exists(select(line.id).where(line.order_id == order_id_col, line.quantity < 0))


def _is_return_order(order_id_col) -> ColumnElement:
    """退貨單：整張只有負數量列。有任何正數量列就是換貨（或一般銷售）。"""
    return and_(_has_negative_line(order_id_col), ~_has_positive_line(order_id_col))


def _order_list_ordering(cross_period: bool):
    """訂單列表排序。

    一般列表（cross_period=False）：有綁原單的退貨單緊跟在原售貨單下一條
    （以原單 created_at 作為錨點倒序，原單在前、退貨單在後，同原單多張退貨依時間正序）；
    其他單據（銷售、換貨、未綁原單退貨）仍以自身 created_at 倒序。
    跨期退款列表（cross_period=True）：原單不在清單內，維持依辦理時間 created_at 倒序。
    """
    if cross_period:
        return (CheckoutOrder.created_at.desc(), CheckoutOrder.id.desc())
    line = aliased(CheckoutOrderItem)
    original = aliased(CheckoutOrder)
    original_created_at = (
        select(func.max(original.created_at))
        .select_from(line)
        .join(original, original.id == line.original_order_id)
        .where(line.order_id == CheckoutOrder.id, line.quantity < 0)
        .correlate(CheckoutOrder)
        .scalar_subquery()
    )
    linked_return_anchor = case(
        (_is_return_order(CheckoutOrder.id), original_created_at),
        else_=None,
    )
    anchor_created_at = func.coalesce(linked_return_anchor, CheckoutOrder.created_at)
    is_linked_return = case(
        (linked_return_anchor.is_not(None), 1),
        else_=0,
    )
    return (
        anchor_created_at.desc(),
        is_linked_return.asc(),
        CheckoutOrder.created_at.asc(),
        CheckoutOrder.id.asc(),
    )


def _attributed_store():
    """報表與訂單列表用的歸屬門市。

    有綁原單的退貨單算原單門市（一張退貨單的原單都在同一個營業日，萬一分屬多間門市取名稱最小的一間）；
    未綁原單的退貨若有指定 attributed_branch_id 算該門市，否則算辦理門市；銷售與換貨都算結帳（辦理）門市 branch_id。
    """
    line = aliased(CheckoutOrderItem)
    original = aliased(CheckoutOrder)
    original_store = (
        select(func.min(original.branch_id))
        .select_from(line)
        .join(original, original.id == line.original_order_id)
        .where(line.order_id == CheckoutOrder.id, line.quantity < 0)
        .correlate(CheckoutOrder)
        .scalar_subquery()
    )
    return case(
        (_has_positive_line(CheckoutOrder.id), CheckoutOrder.branch_id),
        else_=func.coalesce(
            CheckoutOrder.attributed_branch_id,
            original_store,
            CheckoutOrder.branch_id,
        ),
    )


def order_kind(items) -> OrderKind:
    quantities = [item.quantity for item in items]
    if quantities and all(quantity < 0 for quantity in quantities):
        return OrderKind.RETURN
    if any(quantity < 0 for quantity in quantities):
        return OrderKind.EXCHANGE
    return OrderKind.SALE


def _payment_stats(row: "DailySummaryRow", counts: dict, payment_types: Optional[list[str]]) -> List[DailyReportPaymentStat]:
    amounts = row.payments or {}
    positive = sum(max(0, int(amount or 0)) for amount in amounts.values())
    stats: List[DailyReportPaymentStat] = []
    for ptype, label in PAYMENT_METHOD_LABELS.items():
        if payment_types is not None and ptype not in payment_types:
            continue
        amount = int(amounts.get(ptype, 0) or 0)
        count = int(counts.get(ptype, 0) or 0)
        if count == 0 and amount == 0:
            continue
        percentage = (max(0, amount) / positive * 100) if positive > 0 else 0.0
        stats.append(
            DailyReportPaymentStat(
                type=ptype,
                label=label,
                count=count,
                totalAmount=amount,
                percentage=percentage,
            )
        )
    return stats


def _report_totals(row: "DailySummaryRow") -> dict:
    return dict(
        storeLabel=row.store_label,
        totalCashAmount=row.cash_net,
        cashInflow=row.cash_in,
        cashOutflow=row.cash_out,
        totalReturnedQuantity=row.returned_qty,
        totalReturnOrdersCount=row.return_orders,
        totalRefundAmount=row.refund_amount,
        totalOrdersCount=row.orders,
        totalRevenue=row.revenue,
        totalSoldQuantity=row.sold_qty,
        totalDiscountAmount=row.discount,
        totalPointsDiscountAmount=row.points,
    )


def _to_daily_report(
    row: "DailySummaryRow",
    counts: dict,
    payment_types: Optional[list[str]],
    cross: CrossPeriodRefunds,
    points: PointsRedemptionReport,
) -> DailyReportResponse:
    return DailyReportResponse(
        date=row.day,
        paymentStats=_payment_stats(row, counts, payment_types),
        crossPeriodRefunds=cross,
        pointsRedemption=points,
        **_report_totals(row),
    )


def _to_monthly_report(
    month: str,
    row: "DailySummaryRow",
    counts: dict,
    payment_types: Optional[list[str]],
    cross: CrossPeriodRefunds,
    points: PointsRedemptionReport,
) -> MonthlyReportResponse:
    return MonthlyReportResponse(
        month=month,
        paymentStats=_payment_stats(row, counts, payment_types),
        crossPeriodRefunds=cross,
        pointsRedemption=points,
        **_report_totals(row),
    )


@dataclass
class CrossPeriodRow:
    """跨日／跨月退款的加總（不進本期加總）。payments 依付款方式：金額（退款為負）與付款列數。"""

    count: int = 0
    returned_qty: int = 0
    refund_amount: int = 0
    payments: Optional[dict] = None
    payment_counts: Optional[dict] = None

    def add(self, order: CheckoutOrder, pay_types: Optional[list[str]]) -> None:
        if self.payments is None:
            self.payments = {}
        if self.payment_counts is None:
            self.payment_counts = {}
        self.count += 1
        self.returned_qty += sum(abs(item.quantity) for item in order.items if item.quantity < 0)
        self.refund_amount += sum(abs(item.subtotal) for item in order.items if item.quantity < 0)
        for payment in order.payments:
            if pay_types is not None and payment.type not in pay_types:
                continue
            self.payments[payment.type] = self.payments.get(payment.type, 0) + int(payment.amount)
            self.payment_counts[payment.type] = self.payment_counts.get(payment.type, 0) + 1

    def to_schema(self) -> CrossPeriodRefunds:
        amounts = self.payments or {}
        counts = self.payment_counts or {}
        refunded = sum(abs(min(0, int(amount))) for amount in amounts.values())
        stats: List[DailyReportPaymentStat] = []
        for ptype, label in PAYMENT_METHOD_LABELS.items():
            amount = int(amounts.get(ptype, 0) or 0)
            count = int(counts.get(ptype, 0) or 0)
            if count == 0 and amount == 0:
                continue
            percentage = (abs(min(0, amount)) / refunded * 100) if refunded > 0 else 0.0
            stats.append(
                DailyReportPaymentStat(type=ptype, label=label, count=count, totalAmount=amount, percentage=percentage)
            )
        return CrossPeriodRefunds(
            count=self.count,
            returnedQuantity=self.returned_qty,
            refundAmount=self.refund_amount,
            paymentStats=stats,
        )


def _sum_summary_rows(rows: List["DailySummaryRow"], *, store_label: str, day: date) -> "DailySummaryRow":
    """把多個營業日的加總列合成一列。客單價用整段營業額／訂單數重算。"""
    revenue = orders = sold = discount = points = 0
    returned = return_orders = refund = 0
    cash_net = cash_in = cash_out = shipping = gross = 0
    payments: dict = {}
    for row in rows:
        revenue += row.revenue
        orders += row.orders
        sold += row.sold_qty
        discount += row.discount
        points += row.points
        returned += row.returned_qty
        return_orders += row.return_orders
        refund += row.refund_amount
        cash_net += row.cash_net
        cash_in += row.cash_in
        cash_out += row.cash_out
        shipping += row.shipping
        gross += row.gross
        for ptype, amount in (row.payments or {}).items():
            payments[ptype] = payments.get(ptype, 0) + int(amount or 0)
    return DailySummaryRow(
        day=day,
        store_label=store_label,
        revenue=revenue,
        orders=orders,
        sold_qty=sold,
        discount=discount,
        points=points,
        returned_qty=returned,
        return_orders=return_orders,
        refund_amount=refund,
        cash_net=cash_net,
        cash_in=cash_in,
        cash_out=cash_out,
        payments=payments,
        shipping=shipping,
        gross=gross,
        net_qty=sold - returned,
        average_ticket=None if orders == 0 else _round_half_away(revenue / orders),
    )


@dataclass
class _DraftLine:
    product: Product
    quantity: int
    unit_price: int
    original_price: int
    is_manual_price: bool
    price_diff_reason: Optional[str]
    points_applied: bool
    preorder_pickup: bool
    subtotal: int
    sku: str
    name: str
    scale: str
    brand: str
    original_item: Optional[CheckoutOrderItem]
    restock: Optional[bool]
    return_reason: Optional[str]
    note: Optional[str]


def _contains_like(column: ColumnElement, value: str) -> ColumnElement:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return column.like(f"%{escaped}%", escape="\\")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def _body_hash(data: CreateOrderRequest) -> str:
    payload = data.model_dump(mode="json", by_alias=True)
    payload.pop("branchId", None)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _order_options():
    return (
        selectinload(CheckoutOrder.items),
        selectinload(CheckoutOrder.payments),
        selectinload(CheckoutOrder.payment_changes),
    )


def _line_subtotal(unit_price: int, quantity: int) -> int:
    return unit_price * quantity


def _price_difference(item) -> int:
    """(原價 − 成交單價) × 數量。減價為正；退貨列數量為負，所以退回的折讓為負。"""
    return (item.original_price - item.unit_price) * item.quantity


POINTS_DISCOUNT_AMOUNT = 360


def _points_discount_for_line(original_price: int, quantity: int) -> int:
    """點數折抵最多扣到 0：min(原價, 360) × 數量。退貨列數量為負。"""
    expected_after_points = max(0, original_price - POINTS_DISCOUNT_AMOUNT)
    return (original_price - expected_after_points) * quantity


def _points_discount_amount(items) -> int:
    """點數折抵 = 有點數旗標的列 Σ min(原價, 360) × 數量。"""
    return sum(
        _points_discount_for_line(item.original_price, item.quantity)
        for item in items
        if item.points_discount_applied
    )


def _points_discount_sql():
    """SQL：min(original_price, 360) × quantity。SQLite 與 PostgreSQL 都可用 CASE，不用 LEAST。"""
    capped = case(
        (CheckoutOrderItem.original_price < POINTS_DISCOUNT_AMOUNT, CheckoutOrderItem.original_price),
        else_=POINTS_DISCOUNT_AMOUNT,
    )
    return capped * CheckoutOrderItem.quantity


def _line_discount_sql():
    """SQL：寫入時這一列算進訂單折讓（discount_amount）的金額，與 _apply_writes 相同。"""
    after_points = case(
        (CheckoutOrderItem.original_price < POINTS_DISCOUNT_AMOUNT, 0),
        else_=CheckoutOrderItem.original_price - POINTS_DISCOUNT_AMOUNT,
    )
    return case(
        (
            CheckoutOrderItem.points_discount_applied.is_(True),
            (after_points - CheckoutOrderItem.unit_price) * CheckoutOrderItem.quantity,
        ),
        (
            CheckoutOrderItem.is_manual_price.is_(True),
            (CheckoutOrderItem.original_price - CheckoutOrderItem.unit_price) * CheckoutOrderItem.quantity,
        ),
        else_=0,
    )


def _exchange_return_discount_sql():
    """換貨單的負數量列要加到報表折讓的金額。

    報表上換回的原貨價（|小計|）算手動折讓；這一列寫入時已算進訂單折讓的部分要扣回，
    點數旗標的部分則在點數折抵那邊排除，所以換貨單的折讓 = 正數量列的折讓 + 換回原貨價。
    """
    return -CheckoutOrderItem.subtotal - _line_discount_sql()


def _to_item_schema(item: CheckoutOrderItem) -> CheckoutOrderItemSchema:
    return CheckoutOrderItemSchema(
        id=item.id,
        productId=item.product_id,
        sku=item.sku,
        name=item.name,
        scale=item.scale or None,
        brand=item.brand,
        originalPrice=item.original_price,
        unitPrice=item.unit_price,
        isManualPrice=item.is_manual_price,
        priceDiffReason=item.price_diff_reason,
        quantity=item.quantity,
        subtotal=item.subtotal,
        pointsDiscountApplied=item.points_discount_applied,
        preorderPickup=item.preorder_pickup,
        returnedQuantity=item.returned_quantity,
        originalOrderId=item.original_order_id,
        originalOrderItemId=item.original_order_item_id,
        restock=item.restock,
        returnReason=item.return_reason,
        note=item.note,
        inventoryLocationId=item.inventory_location_id,
        inventoryLocationName=item.inventory_location_name,
    )


def _to_order_schema(order: CheckoutOrder) -> CheckoutOrderSchema:
    return CheckoutOrderSchema(
        id=order.id,
        orderNumber=order.order_number,
        branchId=order.branch_id,
        branchName=order.branch_name,
        attributedBranchId=order.attributed_branch_id,
        cashierId=order.cashier_id,
        cashierName=order.cashier_name,
        status=OrderStatus(order.status),
        kind=order_kind(order.items),
        businessDate=order.business_date,
        customerId=order.customer_id,
        customerName=order.customer_name,
        customerPhone=order.customer_phone,
        items=[_to_item_schema(item) for item in order.items],
        itemsSubtotal=order.items_subtotal,
        discountAmount=order.discount_amount,
        pointsDiscountAmount=_points_discount_amount(order.items),
        shippingFee=order.shipping_fee,
        totalAmount=order.total_amount,
        payments=[
            PaymentTender(
                type=PaymentMethodType(payment.type),
                name=payment.name,
                amount=payment.amount,
                transactionRef=payment.transaction_ref,
            )
            for payment in order.payments
        ],
        note=order.note or "",
        createdAt=order.created_at,
        createdBy=order.created_by,
        updatedAt=order.updated_at,
        updatedBy=order.updated_by,
        paymentChanges=[_to_change_schema(change) for change in order.payment_changes],
    )


def _change_lines(raw: str) -> List[PaymentChangeLine]:
    return [PaymentChangeLine(**line) for line in json.loads(raw)]


def _to_change_schema(change: CheckoutPaymentChange) -> PaymentChange:
    return PaymentChange(
        id=change.id,
        changedAt=change.changed_at,
        changedBy=change.changed_by_name,
        changedByAccountId=change.changed_by_account_id,
        storeName=change.store_name,
        reason=change.reason,
        before=_change_lines(change.before_json),
        after=_change_lines(change.after_json),
    )


def _payment_snapshot(payments: Sequence[CheckoutPayment]) -> str:
    return json.dumps(
        [
            {"lineNo": p.line_no, "type": p.type, "name": p.name, "amount": p.amount}
            for p in payments
        ],
        ensure_ascii=False,
    )


def _receipt(order: CheckoutOrder) -> CheckoutReceipt:
    return CheckoutReceipt(order=_to_order_schema(order))


def _raise(status_code: int, code: BusinessErrorCode, message: str) -> None:
    raise BusinessException(status_code=status_code, code=code, message=message)


def _missing_product_id(exc: IntegrityError) -> Optional[str]:
    """撞到商品外鍵時回傳商品 ID（取不到時回空字串），其他錯誤回 None。"""
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    if sqlstate != "23503":
        return None
    diag = getattr(orig, "diag", None)
    name = getattr(diag, "constraint_name", None) if diag is not None else None
    text = str(orig if orig is not None else exc)
    if name not in PRODUCT_FKS and not any(fk in text for fk in PRODUCT_FKS):
        return None
    detail = getattr(diag, "message_detail", None) if diag is not None else None
    match = _FK_PRODUCT_ID_RE.search(detail or text)
    return match.group(1) if match else ""


class CheckoutService:
    def __init__(self, db: Session) -> None:
        self.db = db

    def create(
        self,
        data: CreateOrderRequest,
        idempotency_key: Optional[str],
        *,
        principal: Principal,
    ) -> CheckoutReceipt:
        # 在同一個交易裡重讀 session，換門市與結帳會串行。
        current = AuthService(self.db).lock_for_checkout(principal.session_id)
        cashier_id = current.account_id.strip()
        cashier_name = current.name.strip()
        branch_id = (current.store_name or "").strip()
        if not cashier_id or not cashier_name or not branch_id:
            raise RuntimeError("目前使用者沒有收銀員或門市身分")
        key = (idempotency_key or "").strip() or None
        body_hash = _body_hash(data)
        replay = self._replay_or_none(key, body_hash, cashier_id)
        if replay is not None:
            return replay

        customer = self._load_customer(data.customer_id)
        drafts = self._build_lines(data, customer)
        self._check_store_products(branch_id, drafts)
        try:
            self._apply_writes(
                data, customer, drafts, key, body_hash, cashier_id, cashier_name, branch_id, branch_id
            )
        except IntegrityError as exc:
            self.db.rollback()
            if key is not None and "idempotency_key" in str(exc).lower():
                replay = self._replay_or_none(key, body_hash, cashier_id)
                if replay is not None:
                    return replay
                _raise(409, BusinessErrorCode.IDEMPOTENCY_CONFLICT, "重複的結帳請求內容不一致")
            missing = _missing_product_id(exc)
            if missing is not None:
                # 商品在檢查之後被刪除。交易已整筆回滾，沒有寫入任何資料。
                label = f" (ID: {missing})" if missing else ""
                _raise(404, BusinessErrorCode.PRODUCT_NOT_FOUND, f"找不到商品{label}")
            raise
        stored = self._get_by_id_or_raise(self._last_order_id)
        return _receipt(stored)

    def _replay_or_none(
        self,
        key: Optional[str],
        body_hash: str,
        cashier_id: str,
    ) -> Optional[CheckoutReceipt]:
        if key is None:
            return None
        existing = self.db.scalar(
            select(CheckoutOrder)
            .where(CheckoutOrder.idempotency_key == key)
            .options(*_order_options())
        )
        if existing is None:
            return None
        if existing.idempotency_body_hash != body_hash or existing.cashier_id != cashier_id:
            _raise(409, BusinessErrorCode.IDEMPOTENCY_CONFLICT, "重複的結帳請求內容不一致")
        return _receipt(existing)

    def get_by_id(self, order_id: str) -> CheckoutOrderSchema:
        return _to_order_schema(self._get_by_id_or_raise(order_id))

    def _filtered_orders(
        self,
        *,
        customer_id: Optional[str],
        order_number: Optional[str],
        product_id: Optional[str],
        keyword: Optional[str],
        product_keyword: Optional[str],
        start_date: Optional[datetime],
        end_date: Optional[datetime],
        min_amount: Optional[int],
        max_amount: Optional[int],
        status: Optional[str],
        store_name: Optional[str | Sequence[str]] = None,
        business_date: Optional[date] = None,
        business_date_from: Optional[date] = None,
        business_date_to: Optional[date] = None,
        processed_from: Optional[date] = None,
        processed_to: Optional[date] = None,
        cross_period: bool = False,
        cashier_id: Optional[str | Sequence[str]] = None,
    ):
        """Same WHERE as GET /checkout/orders, without sort or pagination.

        business_date* 篩選歸屬營業日（business_date 欄位）。processed_* 篩選實際辦理日
        （created_at 的台北日期，含起迄）。cross_period 只留「辦理日在 processed 區間內、
        歸屬營業日在區間外」的退貨單（報表的跨日／跨月退款），此時門市篩選改用辦理門市。
        """
        if cross_period and (processed_from is None or processed_to is None):
            _raise(422, BusinessErrorCode.INVALID_PAYMENT, "跨期退款必須指定辦理日期或月份")
        stmt = select(CheckoutOrder)
        stores = scope_values(store_name)
        if stores is not None:
            if not stores:
                stmt = stmt.where(sql_false())
            else:
                found = set(self.db.scalars(select(StoreBranch.name).where(StoreBranch.name.in_(stores))).all())
                if any(name not in found for name in stores):
                    raise BusinessException(
                        status_code=404,
                        code=BusinessErrorCode.STORE_NOT_FOUND,
                        message="找不到門市",
                    )
                if cross_period:
                    # 跨期退款是辦理門市當天收銀的錢，算辦理門市。
                    stmt = stmt.where(CheckoutOrder.branch_id.in_(stores))
                else:
                    # 歸屬門市：有綁原單的退貨算原單門市，其他算結帳門市。
                    stmt = stmt.where(_attributed_store().in_(stores))
        cashiers = scope_values(cashier_id)
        if cashiers is not None:
            # 結帳快照的 cashier_id 是 oauth_account.id，不是 email。找不到帳號時跟未知門市一樣拒絕。
            if not cashiers:
                stmt = stmt.where(sql_false())
            else:
                found_ids = set(self.db.scalars(select(OAuthAccount.id).where(OAuthAccount.id.in_(cashiers))).all())
                if any(name not in found_ids for name in cashiers):
                    raise BusinessException(
                        status_code=404,
                        code=BusinessErrorCode.CASHIER_NOT_FOUND,
                        message="找不到收銀員",
                    )
                stmt = stmt.where(CheckoutOrder.cashier_id.in_(cashiers))
        if customer_id:
            stmt = stmt.where(CheckoutOrder.customer_id == customer_id)
        order_text = (order_number or "").strip()
        if order_text:
            # 單號可只輸入後段（例如 20261118-184741-0001），不分大小寫。
            stmt = stmt.where(
                _contains_like(func.upper(CheckoutOrder.order_number), order_text.upper())
            )
        if product_id:
            stmt = stmt.where(
                CheckoutOrder.items.any(CheckoutOrderItem.product_id == product_id)
            )
        if status and status != "all":
            stmt = stmt.where(CheckoutOrder.status == status)
        start_utc = utc_bound(start_date)
        end_utc = utc_bound(end_date)
        if start_utc is not None:
            stmt = stmt.where(CheckoutOrder.created_at >= start_utc)
        if end_utc is not None:
            stmt = stmt.where(CheckoutOrder.created_at < end_utc)
        if business_date is not None:
            # 歸屬營業日：跨日退貨記在原單那天，所以用 business_date 欄位，不用 created_at。
            stmt = stmt.where(CheckoutOrder.business_date == business_date)
        if business_date_from is not None:
            stmt = stmt.where(CheckoutOrder.business_date >= business_date_from)
        if business_date_to is not None:
            stmt = stmt.where(CheckoutOrder.business_date <= business_date_to)
        if processed_from is not None:
            range_start, _ = taipei_day_range(processed_from)
            stmt = stmt.where(CheckoutOrder.created_at >= range_start)
        if processed_to is not None:
            _, range_end = taipei_day_range(processed_to)
            stmt = stmt.where(CheckoutOrder.created_at < range_end)
        if cross_period:
            stmt = stmt.where(
                _is_return_order(CheckoutOrder.id),
                or_(
                    CheckoutOrder.business_date < processed_from,
                    CheckoutOrder.business_date > processed_to,
                ),
            )
        if min_amount is not None:
            stmt = stmt.where(CheckoutOrder.total_amount >= min_amount)
        if max_amount is not None:
            stmt = stmt.where(CheckoutOrder.total_amount <= max_amount)
        trimmed = (keyword or "").strip()
        if trimmed:
            normalized_phone = normalize_phone(trimmed)
            clauses = [
                _contains_like(CheckoutOrder.order_number, trimmed),
                _contains_like(CheckoutOrder.customer_name, trimmed),
            ]
            if normalized_phone:
                clauses.append(
                    and_(
                        CheckoutOrder.customer_phone_normalized.is_not(None),
                        _contains_like(
                            CheckoutOrder.customer_phone_normalized, normalized_phone
                        ),
                    )
                )
            stmt = stmt.where(or_(*clauses))
        product_text = (product_keyword or "").strip()
        if product_text:
            name_match = _contains_like(func.lower(CheckoutOrderItem.name), product_text.lower())
            item_clauses = [name_match]
            normalized = normalize_sku(product_text)
            if normalized:
                normalized_column = func.replace(
                    func.replace(
                        func.replace(func.upper(CheckoutOrderItem.sku), "-", ""),
                        "_",
                        "",
                    ),
                    " ",
                    "",
                )
                item_clauses.append(_contains_like(normalized_column, normalized))
            # 訂單品項沒有存條碼，用商品主檔的條碼找回 product_id。
            item_clauses.append(
                CheckoutOrderItem.product_id.in_(
                    select(Product.id).where(_contains_like(Product.barcode, product_text))
                )
            )
            stmt = stmt.where(CheckoutOrder.items.any(or_(*item_clauses)))
        return stmt

    def search(
        self,
        *,
        customer_id: Optional[str],
        order_number: Optional[str],
        product_id: Optional[str],
        keyword: Optional[str],
        product_keyword: Optional[str],
        start_date: Optional[datetime],
        end_date: Optional[datetime],
        min_amount: Optional[int],
        max_amount: Optional[int],
        status: Optional[str],
        page: int,
        page_size: int,
        store_name: Optional[str | Sequence[str]] = None,
        business_date: Optional[date] = None,
        business_date_from: Optional[date] = None,
        business_date_to: Optional[date] = None,
        processed_from: Optional[date] = None,
        processed_to: Optional[date] = None,
        cross_period: bool = False,
        payment_method: Optional[str | Sequence[str]] = None,
        cashier_id: Optional[str | Sequence[str]] = None,
        returnable_only: bool = False,
    ) -> CheckoutOrderSearchResponse:
        stmt = self._filtered_orders(
            customer_id=customer_id,
            order_number=order_number,
            product_id=product_id,
            keyword=keyword,
            product_keyword=product_keyword,
            start_date=start_date,
            end_date=end_date,
            min_amount=min_amount,
            max_amount=max_amount,
            status=status,
            store_name=store_name,
            business_date=business_date,
            business_date_from=business_date_from,
            business_date_to=business_date_to,
            processed_from=processed_from,
            processed_to=processed_to,
            cross_period=cross_period,
            cashier_id=cashier_id,
        )
        stmt = _with_payment_method(stmt, payment_method)
        if returnable_only:
            # 查原單退貨：純退貨單（整張都是負數量列）不能當原單，先排除再算總數與分頁。
            stmt = stmt.where(_has_positive_line(CheckoutOrder.id))
        total = self.db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        rows = self.db.scalars(
            stmt.options(*_order_options())
            .order_by(*_order_list_ordering(cross_period))
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).unique().all()
        return CheckoutOrderSearchResponse(
            items=[_to_order_schema(row) for row in rows],
            page=page,
            pageSize=page_size,
            total=total,
        )

    def _payment_split(self, payment_method: Optional[str | Sequence[str]], **filters):
        """base 是門市／收銀員範圍。revenue 在有選付款方式時只留含其中任一種的訂單。

        沒有選任何付款方式（[]）時，退貨與現金也一併清空。
        """
        pay_types = payment_scope(payment_method)
        base = self._filtered_orders(**filters).subquery()
        if pay_types == []:
            empty = select(*base.c).where(sql_false()).subquery()
            return empty, empty, pay_types
        if pay_types:
            revenue = (
                select(*base.c)
                .where(
                    exists(
                        select(CheckoutPayment.id).where(
                            CheckoutPayment.order_id == base.c.id,
                            CheckoutPayment.type.in_(pay_types),
                        )
                    )
                )
                .subquery()
            )
            return base, revenue, pay_types
        return base, base, None

    def daily_summary_rows(self, *, payment_method: Optional[str | Sequence[str]] = None, **filters) -> List["DailySummaryRow"]:
        """One row per Asia/Taipei business date, using the same order filters as the list.

        `payment_method` matches the reports page: revenue, order count, sold quantity,
        discounts and payment-method totals use only orders that include any selected tender.
        Returns and cash stay on every order that matches the other filters, unless no tender is selected.
        """
        base, revenue, pay_types = self._payment_split(payment_method, **filters)

        def _as_date(value) -> date:
            if isinstance(value, datetime):
                return value.date()
            if isinstance(value, date):
                return value
            return date.fromisoformat(str(value)[:10])

        def _num(value) -> int:
            return int(value or 0)

        def _by_day(rows) -> dict:
            return {_as_date(row[0]): row[1:] for row in rows}

        # 換貨（有正數量列的單）裡的負數量列不算退貨／退款；換回的原貨價記成折讓。
        revenue_is_exchange = _has_positive_line(revenue.c.id)
        base_is_return = _is_return_order(base.c.id)

        totals = _by_day(
            self.db.execute(
                select(
                    revenue.c.business_date,
                    func.count(revenue.c.id),
                    func.coalesce(func.sum(revenue.c.total_amount), 0),
                    func.coalesce(func.sum(revenue.c.discount_amount), 0),
                    func.coalesce(func.sum(revenue.c.shipping_fee), 0),
                ).group_by(revenue.c.business_date)
            ).all()
        )
        item_stats = _by_day(
            self.db.execute(
                select(
                    revenue.c.business_date,
                    func.coalesce(
                        func.sum(case((CheckoutOrderItem.quantity > 0, CheckoutOrderItem.quantity), else_=0)),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (CheckoutOrderItem.quantity > 0, CheckoutOrderItem.original_price * CheckoutOrderItem.quantity),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    and_(
                                        CheckoutOrderItem.points_discount_applied.is_(True),
                                        or_(CheckoutOrderItem.quantity > 0, ~revenue_is_exchange),
                                    ),
                                    _points_discount_sql(),
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    and_(CheckoutOrderItem.quantity < 0, revenue_is_exchange),
                                    _exchange_return_discount_sql(),
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                )
                .select_from(revenue)
                .join(CheckoutOrderItem, CheckoutOrderItem.order_id == revenue.c.id)
                .group_by(revenue.c.business_date)
            ).all()
        )
        returns = _by_day(
            self.db.execute(
                select(
                    base.c.business_date,
                    func.coalesce(
                        func.sum(case((CheckoutOrderItem.quantity < 0, func.abs(CheckoutOrderItem.quantity)), else_=0)),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case((CheckoutOrderItem.quantity < 0, func.abs(CheckoutOrderItem.subtotal)), else_=0)
                        ),
                        0,
                    ),
                )
                .select_from(base)
                .join(CheckoutOrderItem, CheckoutOrderItem.order_id == base.c.id)
                .where(base_is_return)
                .group_by(base.c.business_date)
            ).all()
        )
        return_orders = _by_day(
            self.db.execute(
                select(base.c.business_date, func.count(func.distinct(base.c.id)))
                .select_from(base)
                .join(
                    CheckoutOrderItem,
                    and_(CheckoutOrderItem.order_id == base.c.id, CheckoutOrderItem.quantity < 0),
                )
                .where(base_is_return)
                .group_by(base.c.business_date)
            ).all()
        )
        cash = _by_day(
            self.db.execute(
                select(
                    base.c.business_date,
                    func.coalesce(func.sum(case((CheckoutPayment.amount > 0, CheckoutPayment.amount), else_=0)), 0),
                    func.coalesce(
                        func.sum(case((CheckoutPayment.amount < 0, func.abs(CheckoutPayment.amount)), else_=0)),
                        0,
                    ),
                    func.coalesce(func.sum(CheckoutPayment.amount), 0),
                )
                .select_from(base)
                .join(
                    CheckoutPayment,
                    and_(CheckoutPayment.order_id == base.c.id, CheckoutPayment.type == "cash"),
                )
                .group_by(base.c.business_date)
            ).all()
        )
        pay_stmt = (
            select(revenue.c.business_date, CheckoutPayment.type, func.coalesce(func.sum(CheckoutPayment.amount), 0))
            .select_from(revenue)
            .join(CheckoutPayment, CheckoutPayment.order_id == revenue.c.id)
        )
        if pay_types:
            pay_stmt = pay_stmt.where(CheckoutPayment.type.in_(pay_types))
        payment_rows = self.db.execute(pay_stmt.group_by(revenue.c.business_date, CheckoutPayment.type)).all()
        payments_by_day: dict[date, dict[str, int]] = {}
        for day_value, payment_type, amount in payment_rows:
            payments_by_day.setdefault(_as_date(day_value), {})[str(payment_type)] = _num(amount)

        span = _taipei_days(filters.get("start_date"), filters.get("end_date"))
        business_day = filters.get("business_date")
        if business_day is not None:
            span = [business_day] if span is None else [day for day in span if day == business_day]
        from_day = filters.get("business_date_from")
        to_day = filters.get("business_date_to")
        range_days = _inclusive_taipei_days(from_day, to_day)
        if range_days is not None:
            span = range_days if span is None else [day for day in span if day in set(range_days)]
        if span is None:
            present = set(totals) | set(item_stats) | set(returns) | set(return_orders) | set(cash) | set(payments_by_day)
            days = sorted(present)
            if from_day is not None:
                days = [day for day in days if day >= from_day]
            if to_day is not None:
                days = [day for day in days if day <= to_day]
        else:
            days = span

        store_label = store_label_text(filters.get("store_name"))
        rows: List[DailySummaryRow] = []
        for day in days:
            order_count, revenue_amount, discount, shipping = totals.get(day, (0, 0, 0, 0))
            sold, gross, points, exchange_discount = item_stats.get(day, (0, 0, 0, 0))
            returned_qty, refund_amount = returns.get(day, (0, 0))
            (return_count,) = return_orders.get(day, (0,))
            cash_in, cash_out, cash_net = cash.get(day, (0, 0, 0))
            orders_n = _num(order_count)
            revenue_n = _num(revenue_amount)
            sold_n = _num(sold)
            returned_n = _num(returned_qty)
            rows.append(
                DailySummaryRow(
                    day=day,
                    store_label=store_label,
                    revenue=revenue_n,
                    orders=orders_n,
                    sold_qty=sold_n,
                    discount=_num(discount) + _num(exchange_discount),
                    points=_num(points),
                    returned_qty=returned_n,
                    return_orders=_num(return_count),
                    refund_amount=_num(refund_amount),
                    cash_net=_num(cash_net),
                    cash_in=_num(cash_in),
                    cash_out=_num(cash_out),
                    payments=payments_by_day.get(day, {}),
                    shipping=_num(shipping),
                    gross=_num(gross),
                    net_qty=sold_n - returned_n,
                    average_ticket=None if orders_n == 0 else _round_half_away(revenue_n / orders_n),
                )
            )
        return rows

    def daily_report(self, *, payment_method: Optional[str | Sequence[str]] = None, **filters) -> DailyReportResponse:
        """SQL 加總的當日報表。必須指定 business_date；明細請用 search 分頁。"""
        if filters.get("business_date") is None:
            _raise(422, BusinessErrorCode.INVALID_PAYMENT, "日報表必須指定營業日 businessDate")
        pay_types = payment_scope(payment_method)
        row = self.daily_summary_rows(payment_method=pay_types, **filters)[0]
        counts = self._payment_line_counts(payment_method=pay_types, **filters)
        day = filters["business_date"]
        cross = self.cross_period_refunds(day, day, payment_method=pay_types, **filters)
        points = self._points_redemption(payment_method=pay_types, **filters)
        return _to_daily_report(row, counts, pay_types, cross.to_schema(), points)

    def monthly_report(self, *, month: str, payment_method: Optional[str | Sequence[str]] = None, **filters) -> MonthlyReportResponse:
        """SQL 加總的當月報表，語意與 daily_report 相同，範圍是該月所有台北營業日。"""
        from src.core.timeutil import parse_year_month

        first, last = parse_year_month(month)
        filters = {
            **filters,
            "business_date": None,
            "business_date_from": first,
            "business_date_to": last,
        }
        pay_types = payment_scope(payment_method)
        rows = self.daily_summary_rows(payment_method=pay_types, **filters)
        store_label = store_label_text(filters.get("store_name"))
        row = _sum_summary_rows(rows, store_label=store_label, day=first)
        counts = self._payment_line_counts(payment_method=pay_types, **filters)
        cross = self.cross_period_refunds(first, last, payment_method=pay_types, **filters)
        points = self._points_redemption(payment_method=pay_types, **filters)
        return _to_monthly_report(
            f"{first.year:04d}-{first.month:02d}", row, counts, pay_types, cross.to_schema(), points
        )

    def _cross_period_orders(self, start: date, end: date, *, payment_method: Optional[str | Sequence[str]], **filters):
        """辦理日在 [start, end]、歸屬營業日在區間外的退貨單（含品項與付款）。"""
        scoped = {
            **filters,
            "business_date": None,
            "business_date_from": None,
            "business_date_to": None,
            "processed_from": start,
            "processed_to": end,
            "cross_period": True,
        }
        stmt = _with_payment_method(self._filtered_orders(**scoped), payment_method)
        return self.db.scalars(
            stmt.options(selectinload(CheckoutOrder.items), selectinload(CheckoutOrder.payments))
        ).unique().all()

    def cross_period_refunds(
        self, start: date, end: date, *, payment_method: Optional[str | Sequence[str]] = None, **filters
    ) -> CrossPeriodRow:
        """報表的跨日（start == end）／跨月退款。付款篩選與明細列表相同：只看含該付款方式的單。"""
        result = CrossPeriodRow()
        pay_types = payment_scope(payment_method)
        for order in self._cross_period_orders(start, end, payment_method=pay_types, **filters):
            result.add(order, pay_types)
        return result

    def cross_day_refunds_by_day(
        self, days: Sequence[date], *, payment_method: Optional[str | Sequence[str]] = None, **filters
    ) -> dict[date, CrossPeriodRow]:
        """多個營業日各自的跨日退款（CSV 匯出用）。只回有跨日退款的日期。"""
        rows: dict[date, CrossPeriodRow] = {}
        for day in days:
            row = self.cross_period_refunds(day, day, payment_method=payment_method, **filters)
            if row.count:
                rows[day] = row
        return rows

    def _points_redemption(self, *, payment_method: Optional[str | Sequence[str]] = None, **filters) -> PointsRedemptionReport:
        """該期間用點數折抵的品項。兌換與退貨分開列，不互相抵銷。

        一列算點數兌換，當且僅當 checkout_order_item.points_discount_applied 為真。
        折扣 = min(原價, 360) × 數量，與 totalPointsDiscountAmount 相同，不含扣完點數後的手動改價。
        數量 > 0 是兌換，數量 < 0 是退貨。同一商品兩邊都有時列成兩筆，兌換在前。
        退貨單（整張只有負數量列）跟主報表同一個規則：算原單的營業日與門市（見 _attributed_store、_attributed_business_date），
        不是辦理當天。換貨單算它自己的營業日，其中的負數量列不算退貨（同 totalPointsDiscountAmount）。數量與折扣維持正負號。
        付款方式篩選跟點數總額一樣。某一邊件數與折扣都是 0 時，那一筆不列出。
        """
        _base, revenue, _pay_types = self._payment_split(payment_method, **filters)
        is_return = case((CheckoutOrderItem.quantity < 0, 1), else_=0)
        rows = self.db.execute(
            select(
                CheckoutOrderItem.product_id,
                CheckoutOrderItem.sku,
                CheckoutOrderItem.name,
                is_return,
                func.coalesce(func.sum(CheckoutOrderItem.quantity), 0),
                func.coalesce(func.sum(_points_discount_sql()), 0),
            )
            .select_from(revenue)
            .join(CheckoutOrderItem, CheckoutOrderItem.order_id == revenue.c.id)
            .where(CheckoutOrderItem.points_discount_applied.is_(True))
            # 換貨單（有正數量列）裡的負數量列不算退貨，跟 totalPointsDiscountAmount 一樣不列。
            .where(or_(CheckoutOrderItem.quantity > 0, ~_has_positive_line(revenue.c.id)))
            .group_by(
                CheckoutOrderItem.product_id,
                CheckoutOrderItem.sku,
                CheckoutOrderItem.name,
                is_return,
            )
            .order_by(
                CheckoutOrderItem.sku,
                CheckoutOrderItem.name,
                CheckoutOrderItem.product_id,
                is_return,
            )
        ).all()
        items: List[PointsRedemptionItem] = []
        redeemed_quantity = 0
        redeemed_discount = 0
        returned_quantity = 0
        returned_discount = 0
        for product_id, sku, name, returned, quantity, discount in rows:
            qty = int(quantity or 0)
            amount = int(discount or 0)
            if qty == 0 and amount == 0:
                continue
            is_return_row = bool(returned)
            items.append(
                PointsRedemptionItem(
                    productId=product_id,
                    sku=sku,
                    name=name,
                    isReturn=is_return_row,
                    quantity=qty,
                    discountAmount=amount,
                )
            )
            if is_return_row:
                returned_quantity += qty
                returned_discount += amount
            else:
                redeemed_quantity += qty
                redeemed_discount += amount
        return PointsRedemptionReport(
            items=items,
            redeemedQuantity=redeemed_quantity,
            redeemedDiscountAmount=redeemed_discount,
            returnedQuantity=returned_quantity,
            returnedDiscountAmount=returned_discount,
            totalQuantity=redeemed_quantity + returned_quantity,
            totalDiscountAmount=redeemed_discount + returned_discount,
        )

    def _payment_line_counts(self, *, payment_method: Optional[str | Sequence[str]] = None, **filters) -> dict[str, int]:
        """付款列數（不是訂單數），篩選規則與 daily_summary_rows 的付款加總相同。"""
        _base, revenue, pay_types = self._payment_split(payment_method, **filters)
        stmt = (
            select(CheckoutPayment.type, func.count(CheckoutPayment.id))
            .select_from(revenue)
            .join(CheckoutPayment, CheckoutPayment.order_id == revenue.c.id)
        )
        if pay_types:
            stmt = stmt.where(CheckoutPayment.type.in_(pay_types))
        rows = self.db.execute(stmt.group_by(CheckoutPayment.type)).all()
        return {str(payment_type): int(count or 0) for payment_type, count in rows}

    def update_payments(
        self,
        order_id: str,
        data: UpdateOrderPaymentsRequest,
        *,
        principal: Principal,
    ) -> CheckoutOrderSchema:
        """事後更改付款方式：只能改每筆付款的方式，筆數與金額不變。沒有變動時不寫入。"""
        # 先鎖訂單列，同時送出的兩次修改依序處理，紀錄的「改前」才會正確。
        order = self.db.scalar(
            select(CheckoutOrder).where(CheckoutOrder.id == order_id).with_for_update()
        )
        if order is None:
            _raise(404, BusinessErrorCode.ORDER_NOT_FOUND, "找不到銷售單據")
        if principal.role != "admin":
            login_store = (principal.store_name or "").strip()
            if not login_store or order.branch_id != login_store:
                _raise(
                    403,
                    BusinessErrorCode.PAYMENT_EDIT_FORBIDDEN,
                    "只能更改目前登入門市的單據付款方式",
                )
        payments = list(
            self.db.scalars(
                select(CheckoutPayment)
                .where(CheckoutPayment.order_id == order.id)
                .order_by(CheckoutPayment.line_no)
            ).all()
        )
        if not payments:
            _raise(422, BusinessErrorCode.INVALID_PAYMENT, "這張單據沒有付款明細，無法更改")
        if len(data.payments) != len(payments):
            _raise(
                422,
                BusinessErrorCode.INVALID_PAYMENT,
                f"付款筆數必須與原單相同（{len(payments)} 筆）",
            )
        if all(p.type == line.type.value for p, line in zip(payments, data.payments)):
            self.db.rollback()
            return self.get_by_id(order_id)

        before = _payment_snapshot(payments)
        for payment, line in zip(payments, data.payments):
            new_type = line.type.value
            if payment.type == new_type:
                continue
            payment.type = new_type
            payment.name = payment_name(new_type, payment.amount)
        after = _payment_snapshot(payments)

        now = utc_now()
        operator = (principal.name or "").strip() or principal.email
        self.db.add(
            CheckoutPaymentChange(
                id=_new_id("pch"),
                order_id=order.id,
                changed_at=now,
                changed_by_account_id=principal.account_id,
                changed_by_name=operator,
                store_name=(principal.store_name or "").strip() or None,
                before_json=before,
                after_json=after,
                reason=data.reason,
            )
        )
        order.updated_at = now
        order.updated_by = operator
        self.db.commit()
        self.db.expire_all()
        return self.get_by_id(order_id)

    def _get_by_id_or_raise(self, order_id: str) -> CheckoutOrder:
        order = self.db.scalar(
            select(CheckoutOrder)
            .where(CheckoutOrder.id == order_id)
            .options(*_order_options())
        )
        if order is None:
            _raise(404, BusinessErrorCode.ORDER_NOT_FOUND, "找不到原始銷售單據")
        return order

    def _load_customer(self, customer_id: Optional[str]) -> Optional[Customer]:
        if not customer_id:
            return None
        customer = self.db.get(Customer, customer_id)
        if customer is None:
            _raise(404, BusinessErrorCode.CUSTOMER_NOT_FOUND, "找不到指定的會員")
        return customer

    def _build_lines(
        self, data: CreateOrderRequest, customer: Optional[Customer]
    ) -> List[_DraftLine]:
        redeemed_products: set[str] = set()
        reserved_return: dict[str, int] = {}
        drafts: List[_DraftLine] = []
        for raw in data.items:
            product = self._lock_product(raw.product_id)
            if product is None:
                _raise(
                    404,
                    BusinessErrorCode.PRODUCT_NOT_FOUND,
                    f"找不到商品 (ID: {raw.product_id})",
                )
            if raw.quantity > 0 and (product.deleted or product.status == "deleted"):
                _raise(
                    404,
                    BusinessErrorCode.PRODUCT_NOT_FOUND,
                    f"商品已下架，無法銷售 (ID: {raw.product_id})",
                )
            original_item = self._lock_original_item(raw, data.customer_id, reserved_return)
            if raw.quantity < 0 and original_item is None:
                # 未關聯原單的退貨（上線前的舊交易沒有歷史資料）：單價用前端帶的，沒帶就用定價。
                if raw.points_discount_applied:
                    _raise(422, BusinessErrorCode.INVALID_PAYMENT, "退貨品項不能使用點數折抵")
                if raw.preorder_pickup:
                    _raise(422, BusinessErrorCode.INVALID_PAYMENT, "退貨品項不能標記預購取貨")
                if raw.unit_price is not None and raw.unit_price < 0:
                    _raise(422, BusinessErrorCode.INVALID_PAYMENT, "退貨單價不能為負數")
                original_price = product.list_price
                unit_price = raw.unit_price if raw.unit_price is not None else product.list_price
                is_manual = unit_price != original_price
                reason = raw.price_diff_reason if is_manual else None
                sku, name, scale, brand = product.sku, product.name, product.scale, product.brand
                points_applied = False
            elif raw.quantity < 0:
                assert original_item is not None
                if raw.points_discount_applied:
                    _raise(422, BusinessErrorCode.INVALID_PAYMENT, "退貨品項不能使用點數折抵")
                if raw.preorder_pickup:
                    _raise(422, BusinessErrorCode.INVALID_PAYMENT, "退貨品項不能標記預購取貨")
                unit_price = original_item.unit_price
                original_price = original_item.original_price
                is_manual = original_item.is_manual_price
                reason = original_item.price_diff_reason
                sku, name, scale, brand = (
                    original_item.sku,
                    original_item.name,
                    original_item.scale,
                    original_item.brand,
                )
                # 退貨列不能送點數旗標，但原單那一列若是點數折抵，退貨列沿用旗標，
                # 這樣退回的差額記在點數折抵而不是折讓，訂單的金額欄位仍能加總。
                points_applied = original_item.points_discount_applied
            else:
                original_price = product.list_price
                points_applied = raw.points_discount_applied
                if points_applied:
                    # 點數折抵不需綁定會員，數量可大於 1（每件都扣過點數）。
                    if raw.product_id in redeemed_products:
                        _raise(422, BusinessErrorCode.INVALID_PAYMENT, "同一商品只能折抵一次")
                    if raw.unit_price is None:
                        _raise(422, BusinessErrorCode.INVALID_PAYMENT, "點數折抵必須提供單價")
                    if raw.unit_price < 0:
                        _raise(422, BusinessErrorCode.INVALID_PAYMENT, "點數折抵後單價不能為負數")
                    redeemed_products.add(raw.product_id)
                    unit_price = raw.unit_price
                    is_manual = raw.is_manual_price
                elif raw.is_manual_price:
                    if raw.unit_price is None or raw.unit_price < 0:
                        _raise(422, BusinessErrorCode.INVALID_PAYMENT, "手動改價必須提供不為負的單價")
                    unit_price = raw.unit_price
                    is_manual = True
                else:
                    unit_price = product.list_price
                    is_manual = False
                reason = raw.price_diff_reason
                sku, name, scale, brand = product.sku, product.name, product.scale, product.brand
            drafts.append(
                _DraftLine(
                    product=product,
                    quantity=raw.quantity,
                    unit_price=unit_price,
                    original_price=original_price,
                    is_manual_price=is_manual,
                    price_diff_reason=reason,
                    points_applied=points_applied,
                    # 預購取貨只在銷售列；退貨列照原本的回庫勾選處理。
                    preorder_pickup=raw.quantity > 0 and raw.preorder_pickup,
                    subtotal=_line_subtotal(unit_price, raw.quantity),
                    sku=sku,
                    name=name,
                    scale=scale,
                    brand=brand,
                    original_item=original_item,
                    restock=raw.restock,
                    return_reason=raw.return_reason,
                    note=(raw.note or "").strip() or None,
                )
            )
        return drafts

    # 'list' 門市只能賣清單裡的商品（數量 > 0 的列）。退貨列不檢查，跟已下架商品一樣可以退。
    def _check_store_products(self, branch_name: str, drafts: Sequence[_DraftLine]) -> None:
        store = self.db.get(StoreBranch, branch_name)
        if store is None or store.product_scope != "list":
            return
        sale_ids = {line.product.id for line in drafts if line.quantity > 0}
        if not sale_ids:
            return
        listed = set(
            self.db.scalars(
                select(StoreProduct.product_id).where(
                    StoreProduct.store_name == store.name,
                    StoreProduct.product_id.in_(sale_ids),
                )
                # 鎖住清單列到結帳交易結束，同時移出清單的請求會排在結帳之後。
                .with_for_update(key_share=True)
            ).all()
        )
        for line in drafts:
            if line.quantity > 0 and line.product.id not in listed:
                _raise(
                    409,
                    BusinessErrorCode.PRODUCT_NOT_IN_STORE,
                    f"本門市未販售此商品：{line.sku} (ID: {line.product.id})",
                )

    def _lock_product(self, product_id: str) -> Optional[Product]:
        """讀商品並加 FOR KEY SHARE 鎖，直到結帳交易結束。

        其他交易在這段期間刪不掉這個商品，所以檢查過的商品寫庫存時一定還在。
        一般的商品修改不會被擋。SQLite 會忽略這個鎖。
        """
        return self.db.scalar(
            select(Product)
            .where(Product.id == product_id)
            .with_for_update(key_share=True)
        )

    def _lock_original_item(
        self,
        raw: CreateOrderItem,
        customer_id: Optional[str],
        reserved_return: dict[str, int],
    ) -> Optional[CheckoutOrderItem]:
        if raw.quantity >= 0:
            return None
        if not raw.original_order_id and not raw.original_order_item_id:
            # 未關聯原單的退貨。
            return None
        if not raw.original_order_id or not raw.original_order_item_id:
            _raise(409, BusinessErrorCode.RETURN_QTY_EXCEEDED, "退貨必須同時指定原始銷售單與品項")
        original = self.db.scalar(
            select(CheckoutOrderItem)
            .where(CheckoutOrderItem.id == raw.original_order_item_id)
            .options(selectinload(CheckoutOrderItem.order))
            .with_for_update()
        )
        if original is None or original.order_id != raw.original_order_id:
            _raise(404, BusinessErrorCode.ORDER_NOT_FOUND, "找不到要退回商品的原始銷售單")
        if original.quantity <= 0:
            _raise(409, BusinessErrorCode.RETURN_QTY_EXCEEDED, "只能退回銷售明細，不能退回退貨明細")
        if original.product_id != raw.product_id:
            _raise(409, BusinessErrorCode.RETURN_QTY_EXCEEDED, "退貨商品與原銷售明細不符")
        already = reserved_return.get(original.id, 0)
        remaining = original.quantity - original.returned_quantity
        if abs(raw.quantity) + already > remaining:
            _raise(
                409,
                BusinessErrorCode.RETURN_QTY_EXCEEDED,
                f"退貨數量超過原銷售明細剩餘可退上限 ({remaining} 件)",
            )
        reserved_return[original.id] = already + abs(raw.quantity)
        original_customer = original.order.customer_id
        if customer_id and original_customer and original_customer != customer_id:
            _raise(
                409,
                BusinessErrorCode.INVALID_RETURN_CUSTOMER,
                "原單屬於其他會員，不可在當前會員的交易中退貨",
            )
        return original

    def _apply_writes(
        self,
        data: CreateOrderRequest,
        customer: Optional[Customer],
        drafts: Sequence[_DraftLine],
        idempotency_key: Optional[str],
        body_hash: str,
        cashier_id: str,
        cashier_name: str,
        branch_id: str,
        branch_name: str,
    ) -> None:
        items_subtotal = sum(line.subtotal for line in drafts)
        # 折讓：一般手動改價列算 (原價 − 成交單價) × 數量；
        # 點數折抵列若在扣完點數後另有改價，只算 (expected_after_points − 成交單價) × 數量，不含點數折抵本身。
        discount_amount = 0
        for line in drafts:
            if line.points_applied:
                expected_after_points = max(0, line.original_price - POINTS_DISCOUNT_AMOUNT)
                discount_amount += (expected_after_points - line.unit_price) * line.quantity
            elif line.is_manual_price:
                discount_amount += (line.original_price - line.unit_price) * line.quantity
        total_amount = items_subtotal + data.shipping_fee
        self._check_payments(data.payments, total_amount)

        # 只讀一次時鐘：created_at、單號與營業日都來自同一個時間點。
        now = utc_now()
        now_taipei = now.astimezone(TAIPEI)
        business_date = self._attributed_business_date(data, drafts, now_taipei.date())
        attributed_branch_id = self._attributed_branch_id(data, drafts)
        order_id = _new_id("ord")
        self._last_order_id = order_id
        order = CheckoutOrder(
            id=order_id,
            order_number=self._next_order_number(now_taipei),
            idempotency_key=idempotency_key,
            idempotency_body_hash=body_hash if idempotency_key else None,
            branch_id=branch_id,
            branch_name=branch_name,
            attributed_branch_id=attributed_branch_id,
            cashier_id=cashier_id,
            cashier_name=cashier_name,
            status=OrderStatus.COMPLETED.value,
            customer_id=customer.id if customer is not None else None,
            customer_name=customer.name if customer is not None else None,
            customer_phone=customer.phone if customer is not None else None,
            customer_phone_normalized=(
                normalize_phone_or_none(customer.phone) if customer is not None else None
            ),
            items_subtotal=items_subtotal,
            discount_amount=discount_amount,
            shipping_fee=data.shipping_fee,
            total_amount=total_amount,
            note=data.note or None,
            business_date=business_date,
            created_at=now,
            updated_at=now,
            created_by=cashier_name,
            updated_by=cashier_name,
        )
        self.db.add(order)

        touched_orders: dict[str, CheckoutOrder] = {}
        # 整張訂單只鎖一次：先依 id 順序鎖全部庫存點、再鎖門市，跟刪除/改綁庫存點同一個順序。
        # 鎖會保持到交易結束，後面每一行直接沿用，不必每個品項重鎖一輪。
        locks = lock_checkout_store(self.db, branch_name) if drafts else None
        for index, line in enumerate(drafts, start=1):
            inventory_location_id, inventory_location_name = apply_checkout_stock(
                self.db,
                product_id=line.product.id,
                quantity=line.quantity,
                restock=line.restock,
                store_name=branch_name,
                order_id=order_id,
                operator_name=cashier_name,
                locks=locks,
                preorder_pickup=line.preorder_pickup,
                sku=line.sku,
                name=line.name,
                reason=line.return_reason if line.quantity < 0 else None,
            )
            if line.original_item is not None:
                line.original_item.returned_quantity += abs(line.quantity)
                touched_orders[line.original_item.order_id] = line.original_item.order
            self.db.add(
                CheckoutOrderItem(
                    id=_new_id("oli"),
                    order_id=order_id,
                    line_no=index,
                    product_id=line.product.id,
                    sku=line.sku,
                    name=line.name,
                    scale=line.scale,
                    brand=line.brand,
                    original_price=line.original_price,
                    unit_price=line.unit_price,
                    is_manual_price=line.is_manual_price,
                    price_diff_reason=line.price_diff_reason,
                    quantity=line.quantity,
                    subtotal=line.subtotal,
                    points_discount_applied=line.points_applied,
                    preorder_pickup=line.preorder_pickup,
                    returned_quantity=0,
                    original_order_id=line.original_item.order_id if line.original_item else None,
                    original_order_item_id=line.original_item.id if line.original_item else None,
                    restock=False if line.quantity < 0 and line.restock is False else (
                        True if line.quantity < 0 else None
                    ),
                    return_reason=line.return_reason,
                    note=line.note,
                    inventory_location_id=inventory_location_id,
                    inventory_location_name=inventory_location_name,
                )
            )
        for index, payment in enumerate(data.payments, start=1):
            self.db.add(
                CheckoutPayment(
                    id=_new_id("pay"),
                    order_id=order_id,
                    line_no=index,
                    type=payment.type.value,
                    name=payment.name,
                    amount=payment.amount,
                    transaction_ref=payment.transaction_ref,
                )
            )
        for original in touched_orders.values():
            positive = list(
                self.db.scalars(
                    select(CheckoutOrderItem).where(
                        CheckoutOrderItem.order_id == original.id,
                        CheckoutOrderItem.quantity > 0,
                    )
                ).all()
            )
            if positive and all(item.returned_quantity >= item.quantity for item in positive):
                original.status = OrderStatus.REFUNDED.value
            elif any(item.returned_quantity > 0 for item in positive):
                original.status = OrderStatus.PARTIALLY_REFUNDED.value
            original.updated_at = now
            original.updated_by = cashier_name
        if customer is not None:
            customer.total_spent = max(0, customer.total_spent + total_amount)
            customer.updated_at = now
        self.db.commit()

    def _attributed_business_date(
        self, data: CreateOrderRequest, drafts: Sequence[_DraftLine], today: date
    ) -> date:
        """訂單的歸屬營業日。

        - 退貨單（整張只有負數量列）：有綁原單用原單的營業日；原單分屬不同營業日時 422，
          請前端拆成多張。完全沒綁原單時用店員填的 businessDate（不檢查合理性），沒填 = 今天。
        - 銷售與換貨（有任何正數量列）：今天。
        """
        if not drafts or any(line.quantity > 0 for line in drafts):
            return today
        original_dates = {
            line.original_item.order.business_date
            for line in drafts
            if line.original_item is not None
        }
        if len(original_dates) > 1:
            _raise(
                422,
                BusinessErrorCode.RETURN_ORIGINAL_DATES_MIXED,
                "一張退貨單只能退同一個營業日的原單，請依原單日期分開退貨",
            )
        if original_dates:
            return next(iter(original_dates))
        return data.business_date or today

    def _attributed_branch_id(
        self, data: CreateOrderRequest, drafts: Sequence[_DraftLine]
    ) -> Optional[str]:
        """退貨單的歸屬門市：有綁原單寫入原單門市（多門市取名稱最小），未綁原單取店員手動指定；銷售與換貨為 None。"""
        if not drafts or any(line.quantity > 0 for line in drafts):
            return None
        original_branches = sorted({
            line.original_item.order.branch_id
            for line in drafts
            if line.original_item is not None and line.original_item.order.branch_id
        })
        if original_branches:
            return original_branches[0]
        raw = (data.attributed_branch_id or "").strip()
        return raw or None

    def _check_payments(self, payments: Sequence[PaymentTender], total_amount: int) -> None:
        paid = sum(payment.amount for payment in payments)
        if total_amount >= 0 and paid < total_amount:
            _raise(409, BusinessErrorCode.PAYMENT_INSUFFICIENT, "支付總額不足")
        if total_amount < 0 and paid != total_amount:
            _raise(409, BusinessErrorCode.PAYMENT_INSUFFICIENT, "退款金額須等於應退總額")

    def _next_order_number(self, now_taipei: datetime) -> str:
        prefix = f"SO-{now_taipei.strftime('%Y%m%d-%H%M%S')}-"
        existing = self.db.scalars(
            select(CheckoutOrder.order_number).where(
                CheckoutOrder.order_number.like(f"{prefix}%")
            )
        ).all()
        seq = 0
        for number in existing:
            suffix = number.rsplit("-", 1)[-1]
            if suffix.isdigit():
                seq = max(seq, int(suffix))
        return f"{prefix}{seq + 1:04d}"
