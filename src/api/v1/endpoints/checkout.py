from datetime import date, datetime
from enum import Enum
from typing import Annotated, Optional, Tuple

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, status
from pydantic import AfterValidator
from sqlalchemy.orm import Session

from src.api.deps import get_db, require_business_user
from src.core.timeutil import parse_year_month
from src.schemas.checkout import (
    CheckoutOrder,
    CheckoutOrderSearchResponse,
    CheckoutReceipt,
    CreateOrderRequest,
    DailyReportResponse,
    MonthlyReportResponse,
    OrderStatus,
    UpdateOrderPaymentsRequest,
)
from src.services.checkout_service import CheckoutService
from src.services.csv_exports import export_daily_report, export_monthly_report, export_orders

router = APIRouter()


def _cashier_id(
    cashierId: Optional[str] = Query(
        None,
        description="Only orders checked out by this cashier (oauth account id). Blank = all cashiers. Unknown id = 404 CASHIER_NOT_FOUND.",
    ),
) -> Optional[str]:
    value = (cashierId or "").strip()
    return value or None


class OrderStatusQuery(str, Enum):
    all = "all"
    completed = OrderStatus.COMPLETED.value
    partially_refunded = OrderStatus.PARTIALLY_REFUNDED.value
    refunded = OrderStatus.REFUNDED.value


class PaymentMethodQuery(str, Enum):
    all = "all"
    cash = "cash"
    bank_transfer_ctbc = "bank_transfer_ctbc"
    bank_transfer_ubot = "bank_transfer_ubot"
    credit_card_physical = "credit_card_physical"
    credit_card_online = "credit_card_online"
    line_pay = "line_pay"
    cod = "cod"


def _require_month(value: str) -> str:
    try:
        parse_year_month(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return value.strip()


def _optional_month(value: Optional[str]) -> Optional[str]:
    if value is None or not str(value).strip():
        return None
    return _require_month(value)


def _valid_month(value: str) -> str:
    parse_year_month(value)
    return value.strip()


YearMonth = Annotated[str, AfterValidator(_valid_month)]


def _intersect_month(
    month: Optional[str],
    date_from: Optional[date],
    date_to: Optional[date],
) -> Tuple[Optional[date], Optional[date]]:
    """month=YYYY-MM 與 businessDateFrom/To 取交集（兩端都含）。"""
    start, end = date_from, date_to
    checked = _optional_month(month)
    if checked:
        first, last = parse_year_month(checked)
        start = first if start is None else max(start, first)
        end = last if end is None else min(end, last)
    return start, end


@router.post(
    "/orders",
    response_model=CheckoutReceipt,
    response_model_by_alias=True,
    status_code=status.HTTP_201_CREATED,
    summary="Create checkout order",
)
def create_checkout_order(
    body: CreateOrderRequest,
    db: Session = Depends(get_db),
    user=Depends(require_business_user),
    idempotency_key: Optional[str] = Header(None, alias="X-Idempotency-Key"),
) -> CheckoutReceipt:
    return CheckoutService(db).create(
        body,
        idempotency_key,
        principal=user,
    )


@router.get(
    "/orders",
    response_model=CheckoutOrderSearchResponse,
    response_model_by_alias=True,
    summary="Search checkout orders",
)
def search_checkout_orders(
    customerId: Optional[str] = Query(None),
    orderNumber: Optional[str] = Query(None),
    productId: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None),
    productKeyword: Optional[str] = Query(None),
    startDate: Optional[datetime] = Query(None),
    endDate: Optional[datetime] = Query(None),
    businessDate: Optional[date] = Query(
        None,
        description="Taipei business day (YYYY-MM-DD): createdAt in [00:00 Asia/Taipei, next day 00:00 Asia/Taipei). Combines with startDate/endDate (AND).",
    ),
    businessDateFrom: Optional[date] = Query(
        None,
        description="Inclusive start of a Taipei business-date range. Combines with businessDate, month, and startDate/endDate (AND).",
    ),
    businessDateTo: Optional[date] = Query(
        None,
        description="Inclusive end of a Taipei business-date range.",
    ),
    month: Optional[YearMonth] = Query(
        None,
        description="Taipei calendar month (YYYY-MM). Equivalent to businessDateFrom/To covering that month; intersects if those are also sent.",
    ),
    minAmount: Optional[int] = Query(None),
    maxAmount: Optional[int] = Query(None),
    status_filter: Optional[OrderStatusQuery] = Query(None, alias="status"),
    storeName: Optional[str] = Query(
        None,
        description="Only orders checked out at this store (branchId). Blank = all stores. Unknown store = 404 STORE_NOT_FOUND",
    ),
    paymentMethod: Optional[PaymentMethodQuery] = Query(
        None,
        description="Only orders that include this tender. Same meaning as the daily report payment filter.",
    ),
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    cashier_id: Optional[str] = Depends(_cashier_id),
    db: Session = Depends(get_db),
    _user=Depends(require_business_user),
) -> CheckoutOrderSearchResponse:
    status_value = status_filter.value if status_filter is not None else None
    date_from, date_to = _intersect_month(month, businessDateFrom, businessDateTo)
    return CheckoutService(db).search(
        customer_id=customerId,
        order_number=orderNumber,
        product_id=productId,
        keyword=keyword,
        product_keyword=productKeyword,
        start_date=startDate,
        end_date=endDate,
        min_amount=minAmount,
        max_amount=maxAmount,
        status=status_value,
        page=page,
        page_size=pageSize,
        store_name=storeName,
        cashier_id=cashier_id,
        business_date=businessDate,
        business_date_from=date_from,
        business_date_to=date_to,
        payment_method=paymentMethod.value if paymentMethod is not None else None,
    )


@router.get(
    "/orders/export",
    summary="Export checkout orders as CSV",
)
def export_checkout_orders(
    customerId: Optional[str] = Query(None),
    orderNumber: Optional[str] = Query(None),
    productId: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None),
    productKeyword: Optional[str] = Query(None),
    startDate: Optional[datetime] = Query(None),
    endDate: Optional[datetime] = Query(None),
    businessDate: Optional[date] = Query(
        None,
        description="Taipei business day (YYYY-MM-DD). Same as GET /checkout/orders.",
    ),
    businessDateFrom: Optional[date] = Query(
        None,
        description="Inclusive start of a Taipei business-date range. Same as GET /checkout/orders.",
    ),
    businessDateTo: Optional[date] = Query(
        None,
        description="Inclusive end of a Taipei business-date range. Same as GET /checkout/orders.",
    ),
    month: Optional[YearMonth] = Query(
        None,
        description="Taipei calendar month (YYYY-MM). Same as GET /checkout/orders.",
    ),
    minAmount: Optional[int] = Query(None),
    maxAmount: Optional[int] = Query(None),
    status_filter: Optional[OrderStatusQuery] = Query(None, alias="status"),
    storeName: Optional[str] = Query(None),
    detail: bool = Query(
        False,
        description="Accepted for compatibility. Omitted, false, and true all return one row per order line (filename 銷售訂單).",
    ),
    cashier_id: Optional[str] = Depends(_cashier_id),
    db: Session = Depends(get_db),
    _user=Depends(require_business_user),
):
    """Same filters as GET /checkout/orders. page, pageSize, limit, offset and cursor are ignored."""
    status_value = status_filter.value if status_filter is not None else None
    date_from, date_to = _intersect_month(month, businessDateFrom, businessDateTo)
    return export_orders(
        db,
        detail=detail,
        customer_id=customerId,
        order_number=orderNumber,
        product_id=productId,
        keyword=keyword,
        product_keyword=productKeyword,
        start_date=startDate,
        end_date=endDate,
        business_date=businessDate,
        business_date_from=date_from,
        business_date_to=date_to,
        min_amount=minAmount,
        max_amount=maxAmount,
        status=status_value,
        store_name=storeName,
        cashier_id=cashier_id,
    )


@router.get(
    "/reports/daily",
    response_model=DailyReportResponse,
    response_model_by_alias=True,
    summary="Daily report totals for one Taipei business day",
)
def get_daily_report(
    customerId: Optional[str] = Query(None),
    orderNumber: Optional[str] = Query(None),
    productId: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None),
    productKeyword: Optional[str] = Query(None),
    startDate: Optional[datetime] = Query(None),
    endDate: Optional[datetime] = Query(None),
    businessDate: date = Query(
        ...,
        description="Taipei business day (YYYY-MM-DD). Required. Same day bounds as GET /checkout/orders.",
    ),
    minAmount: Optional[int] = Query(None),
    maxAmount: Optional[int] = Query(None),
    status_filter: Optional[OrderStatusQuery] = Query(None, alias="status"),
    storeName: Optional[str] = Query(None),
    paymentMethod: Optional[PaymentMethodQuery] = Query(
        None,
        description="Same filter as the reports page. Revenue, order count, sold quantity, discounts and payment totals use orders with this tender; returns and cash stay whole-day.",
    ),
    cashier_id: Optional[str] = Depends(_cashier_id),
    db: Session = Depends(get_db),
    _user=Depends(require_business_user),
) -> DailyReportResponse:
    """SQL 加總的當日報表。訂單明細請用 GET /checkout/orders?businessDate=&page=&pageSize=。"""
    status_value = status_filter.value if status_filter is not None else None
    return CheckoutService(db).daily_report(
        payment_method=paymentMethod.value if paymentMethod is not None else None,
        customer_id=customerId,
        order_number=orderNumber,
        product_id=productId,
        keyword=keyword,
        product_keyword=productKeyword,
        start_date=startDate,
        end_date=endDate,
        business_date=businessDate,
        min_amount=minAmount,
        max_amount=maxAmount,
        status=status_value,
        store_name=storeName,
        cashier_id=cashier_id,
    )


@router.get(
    "/reports/daily/export",
    summary="Export the daily report summary as CSV",
)
def export_daily_summary(
    customerId: Optional[str] = Query(None),
    orderNumber: Optional[str] = Query(None),
    productId: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None),
    productKeyword: Optional[str] = Query(None),
    startDate: Optional[datetime] = Query(None),
    endDate: Optional[datetime] = Query(None),
    businessDate: Optional[date] = Query(
        None,
        description="Taipei business day (YYYY-MM-DD). Same as GET /checkout/orders. Emits that day even when it has no orders.",
    ),
    minAmount: Optional[int] = Query(None),
    maxAmount: Optional[int] = Query(None),
    status_filter: Optional[OrderStatusQuery] = Query(None, alias="status"),
    storeName: Optional[str] = Query(None),
    paymentMethod: Optional[PaymentMethodQuery] = Query(
        None,
        description="Same client-side filter as the reports page. Revenue uses orders with this tender; returns and cash stay whole-period.",
    ),
    cashier_id: Optional[str] = Depends(_cashier_id),
    db: Session = Depends(get_db),
    _user=Depends(require_business_user),
):
    """Daily summary rows the reports page computes from GET /checkout/orders."""
    status_value = status_filter.value if status_filter is not None else None
    return export_daily_report(
        db,
        payment_method=paymentMethod.value if paymentMethod is not None else None,
        customer_id=customerId,
        order_number=orderNumber,
        product_id=productId,
        keyword=keyword,
        product_keyword=productKeyword,
        start_date=startDate,
        end_date=endDate,
        business_date=businessDate,
        min_amount=minAmount,
        max_amount=maxAmount,
        status=status_value,
        store_name=storeName,
        cashier_id=cashier_id,
    )


@router.get(
    "/reports/monthly",
    response_model=MonthlyReportResponse,
    response_model_by_alias=True,
    summary="Monthly report totals for one Taipei calendar month",
)
def get_monthly_report(
    customerId: Optional[str] = Query(None),
    orderNumber: Optional[str] = Query(None),
    productId: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None),
    productKeyword: Optional[str] = Query(None),
    startDate: Optional[datetime] = Query(None),
    endDate: Optional[datetime] = Query(None),
    month: YearMonth = Query(
        ...,
        description="Taipei calendar month (YYYY-MM). Inclusive from the 1st to the last day, using the same day bounds as GET /checkout/orders.",
    ),
    minAmount: Optional[int] = Query(None),
    maxAmount: Optional[int] = Query(None),
    status_filter: Optional[OrderStatusQuery] = Query(None, alias="status"),
    storeName: Optional[str] = Query(None),
    paymentMethod: Optional[PaymentMethodQuery] = Query(
        None,
        description="Same filter as the daily report. Revenue, order count, sold quantity, discounts and payment totals use orders with this tender; returns and cash stay whole-month.",
    ),
    cashier_id: Optional[str] = Depends(_cashier_id),
    db: Session = Depends(get_db),
    _user=Depends(require_business_user),
) -> MonthlyReportResponse:
    """SQL 加總的當月報表。訂單明細請用 GET /checkout/orders?month=&page=&pageSize=。"""
    status_value = status_filter.value if status_filter is not None else None
    return CheckoutService(db).monthly_report(
        month=_require_month(month),
        payment_method=paymentMethod.value if paymentMethod is not None else None,
        customer_id=customerId,
        order_number=orderNumber,
        product_id=productId,
        keyword=keyword,
        product_keyword=productKeyword,
        start_date=startDate,
        end_date=endDate,
        min_amount=minAmount,
        max_amount=maxAmount,
        status=status_value,
        store_name=storeName,
        cashier_id=cashier_id,
    )


@router.get(
    "/reports/monthly/export",
    summary="Export the monthly report summary as CSV",
)
def export_monthly_summary(
    customerId: Optional[str] = Query(None),
    orderNumber: Optional[str] = Query(None),
    productId: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None),
    productKeyword: Optional[str] = Query(None),
    startDate: Optional[datetime] = Query(None),
    endDate: Optional[datetime] = Query(None),
    month: YearMonth = Query(
        ...,
        description="Taipei calendar month (YYYY-MM). Emits one summary row for that month, even when it has no orders.",
    ),
    minAmount: Optional[int] = Query(None),
    maxAmount: Optional[int] = Query(None),
    status_filter: Optional[OrderStatusQuery] = Query(None, alias="status"),
    storeName: Optional[str] = Query(None),
    paymentMethod: Optional[PaymentMethodQuery] = Query(
        None,
        description="Same filter as the reports page. Revenue uses orders with this tender; returns and cash stay whole-period.",
    ),
    cashier_id: Optional[str] = Depends(_cashier_id),
    db: Session = Depends(get_db),
    _user=Depends(require_business_user),
):
    """One monthly summary row, same columns as the daily report CSV. Date column is YYYY-MM."""
    status_value = status_filter.value if status_filter is not None else None
    return export_monthly_report(
        db,
        month=_require_month(month),
        payment_method=paymentMethod.value if paymentMethod is not None else None,
        customer_id=customerId,
        order_number=orderNumber,
        product_id=productId,
        keyword=keyword,
        product_keyword=productKeyword,
        start_date=startDate,
        end_date=endDate,
        min_amount=minAmount,
        max_amount=maxAmount,
        status=status_value,
        store_name=storeName,
        cashier_id=cashier_id,
    )


@router.get(
    "/orders/{orderId}",
    response_model=CheckoutOrder,
    response_model_by_alias=True,
    summary="Get checkout order",
)
def get_checkout_order(
    orderId: str = Path(...),
    db: Session = Depends(get_db),
    _user=Depends(require_business_user),
) -> CheckoutOrder:
    return CheckoutService(db).get_by_id(orderId)


@router.patch(
    "/orders/{orderId}/payments",
    response_model=CheckoutOrder,
    response_model_by_alias=True,
    summary="Change payment methods on a recorded order",
)
def update_checkout_order_payments(
    body: UpdateOrderPaymentsRequest,
    orderId: str = Path(...),
    db: Session = Depends(get_db),
    user=Depends(require_business_user),
) -> CheckoutOrder:
    return CheckoutService(db).update_payments(orderId, body, principal=user)
