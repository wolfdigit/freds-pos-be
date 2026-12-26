from datetime import date
from enum import Enum
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.core.timeutil import UtcDateTime


# Writable types on POST /checkout/orders (sales and refunds). Matches the FE.
class PaymentMethodType(str, Enum):
    CASH = "cash"
    BANK_TRANSFER_CTBC = "bank_transfer_ctbc"
    BANK_TRANSFER_UBOT = "bank_transfer_ubot"
    CREDIT_CARD_PHYSICAL = "credit_card_physical"
    CREDIT_CARD_ONLINE = "credit_card_online"
    LINE_PAY = "line_pay"
    COD = "cod"

class OrderStatus(str, Enum):
    COMPLETED = "completed"
    PARTIALLY_REFUNDED = "partially_refunded"
    REFUNDED = "refunded"


class OrderKind(str, Enum):
    """依品項內容分類：全部是負數量 = 退貨；有任何正數量 = 銷售或換貨（同時有負數量列 = 換貨）。"""

    SALE = "sale"
    RETURN = "return"
    EXCHANGE = "exchange"


class BranchId(str, Enum):
    STORE = "branch-store"
    ONLINE = "branch-online"


class PaymentTender(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    type: PaymentMethodType
    name: str
    amount: int
    transaction_ref: Optional[str] = Field(None, alias="transactionRef")

    @field_validator("name")
    @classmethod
    def name_not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("name must not be empty")
        return stripped


class CheckoutOrderItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    product_id: str = Field(..., alias="productId")
    sku: str
    name: str
    scale: Optional[str] = None
    brand: str
    original_price: int = Field(..., alias="originalPrice")
    unit_price: int = Field(..., alias="unitPrice")
    is_manual_price: bool = Field(..., alias="isManualPrice")
    price_diff_reason: Optional[str] = Field(None, alias="priceDiffReason")
    quantity: int
    subtotal: int
    points_discount_applied: bool = Field(..., alias="pointsDiscountApplied")
    preorder_pickup: bool = Field(False, alias="preorderPickup")
    returned_quantity: int = Field(..., alias="returnedQuantity")
    original_order_id: Optional[str] = Field(None, alias="originalOrderId")
    original_order_item_id: Optional[str] = Field(None, alias="originalOrderItemId")
    restock: Optional[bool] = None
    return_reason: Optional[str] = Field(None, alias="returnReason")
    note: Optional[str] = None
    inventory_location_id: Optional[str] = Field(None, alias="inventoryLocationId")
    inventory_location_name: Optional[str] = Field(None, alias="inventoryLocationName")


class PaymentChangeLine(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    line_no: int = Field(..., alias="lineNo")
    type: str
    name: str
    amount: int


class PaymentChange(BaseModel):
    """一次事後更改付款方式。before/after 是整張單的付款明細，依 lineNo 對應。"""

    model_config = ConfigDict(populate_by_name=True)

    id: str
    changed_at: UtcDateTime = Field(..., alias="changedAt")
    changed_by: str = Field(..., alias="changedBy")
    changed_by_account_id: str = Field(..., alias="changedByAccountId")
    store_name: Optional[str] = Field(None, alias="storeName")
    reason: Optional[str] = None
    before: List[PaymentChangeLine]
    after: List[PaymentChangeLine]


class CheckoutOrder(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    order_number: str = Field(..., alias="orderNumber")
    branch_id: str = Field(..., alias="branchId")
    branch_name: str = Field(..., alias="branchName")
    attributed_branch_id: Optional[str] = Field(None, alias="attributedBranchId")
    cashier_id: str = Field(..., alias="cashierId")
    cashier_name: str = Field(..., alias="cashierName")
    status: OrderStatus
    # 單據類型（依品項內容）：sale / return / exchange。
    kind: OrderKind = OrderKind.SALE
    # 歸屬營業日（台北）。退貨單是原單的營業日（未綁原單時為店員填的日期），其他單是結帳當天。
    # 實際辦理日 = createdAt 的台北日期。
    business_date: Optional[date] = Field(None, alias="businessDate")
    customer_id: Optional[str] = Field(None, alias="customerId")
    customer_name: Optional[str] = Field(None, alias="customerName")
    customer_phone: Optional[str] = Field(None, alias="customerPhone")
    items: List[CheckoutOrderItem]
    items_subtotal: int = Field(..., alias="itemsSubtotal")
    # 折讓：一般手動改價列算 (原價 − 成交單價) × 數量；點數折抵列只算扣完 360 後的差額，不含點數折抵本身。
    discount_amount: int = Field(..., alias="discountAmount")
    # 點數折抵：有點數旗標的列 Σ min(原價, 360) × 數量。由各列計算，不另外存。
    points_discount_amount: int = Field(..., alias="pointsDiscountAmount")
    shipping_fee: int = Field(..., alias="shippingFee")
    total_amount: int = Field(..., alias="totalAmount")
    payments: List[PaymentTender]
    note: str = ""
    created_at: UtcDateTime = Field(..., alias="createdAt")
    created_by: Optional[str] = Field(None, alias="createdBy")
    updated_at: UtcDateTime = Field(..., alias="updatedAt")
    updated_by: Optional[str] = Field(None, alias="updatedBy")
    payment_changes: List[PaymentChange] = Field(default_factory=list, alias="paymentChanges")


class CheckoutReceipt(BaseModel):
    """Recorded order. The client formats the slip from these fields."""

    model_config = ConfigDict(populate_by_name=True)

    order: CheckoutOrder


class CreateOrderItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    product_id: str = Field(..., alias="productId")
    quantity: int
    unit_price: Optional[int] = Field(None, alias="unitPrice")
    is_manual_price: bool = Field(False, alias="isManualPrice")
    price_diff_reason: Optional[str] = Field(None, alias="priceDiffReason")
    points_discount_applied: bool = Field(False, alias="pointsDiscountApplied")
    # 預購取貨：從門市的預購保留地點扣庫存。只能用在銷售列。
    preorder_pickup: bool = Field(False, alias="preorderPickup")
    original_order_id: Optional[str] = Field(None, alias="originalOrderId")
    original_order_item_id: Optional[str] = Field(None, alias="originalOrderItemId")
    restock: Optional[bool] = None
    return_reason: Optional[str] = Field(None, alias="returnReason")
    note: Optional[str] = None

    @field_validator("quantity")
    @classmethod
    def quantity_not_zero(cls, value: int) -> int:
        if value == 0:
            raise ValueError("quantity must not be 0")
        return value


class CreateOrderRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    customer_id: Optional[str] = Field(None, alias="customerId")
    # 舊客戶端可能仍送 branchId。伺服器不採用，訂單門市以登入 session 為準。
    branch_id: Optional[str] = Field(None, alias="branchId")
    items: List[CreateOrderItem] = Field(..., min_length=1)
    shipping_fee: int = Field(..., alias="shippingFee", ge=0)
    payments: List[PaymentTender] = Field(..., min_length=1)
    note: str = ""
    # 未綁原單的退貨（整張只有負數量列）由店員填的歸屬營業日，不填 = 今天（台北）。
    # 有綁原單的退貨一律用原單的營業日；銷售與換貨一律是今天，這兩種情況會忽略此欄位。
    business_date: Optional[date] = Field(None, alias="businessDate")
    # 未綁原單的退貨（整張只有負數量列）由店員手動選的歸屬門市，不填 = 辦理門市。
    # 有綁原單的退貨一律用原單門市；銷售與換貨一律是辦理門市，這兩種情況會忽略此欄位。
    attributed_branch_id: Optional[str] = Field(None, alias="attributedBranchId")


class UpdatePaymentLine(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    type: PaymentMethodType


class UpdateOrderPaymentsRequest(BaseModel):
    """事後更改付款方式。payments 依原單付款順序（lineNo）一一對應，只能改方式，筆數與金額不變。"""

    model_config = ConfigDict(populate_by_name=True)

    payments: List[UpdatePaymentLine] = Field(..., min_length=1)
    reason: Optional[str] = Field(None, max_length=500)

    @field_validator("reason")
    @classmethod
    def blank_reason_is_none(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class CheckoutOrderSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: List[CheckoutOrder]
    page: int
    page_size: int = Field(..., alias="pageSize")
    total: int


class DailyReportPaymentStat(BaseModel):
    """One tender type in the daily report summary."""

    model_config = ConfigDict(populate_by_name=True)

    type: str
    label: str
    count: int
    total_amount: int = Field(..., alias="totalAmount")
    percentage: float


class CrossPeriodRefunds(BaseModel):
    """本期辦理、但歸屬營業日不在本期的退貨單（日報 = 跨日退款，月報 = 跨月退款）。

    不計入本期加總（已從原單那天／那個月扣掉），只另外列示。門市篩選用辦理門市（branchId）。
    """

    model_config = ConfigDict(populate_by_name=True)

    count: int = 0
    returned_quantity: int = Field(0, alias="returnedQuantity")
    # 退款金額（正數）。運費不退，所以等於退貨列小計的絕對值。
    refund_amount: int = Field(0, alias="refundAmount")
    # 依付款方式：totalAmount 為付款列加總（退款為負數），count 為付款列數。
    payment_stats: List[DailyReportPaymentStat] = Field(default_factory=list, alias="paymentStats")


class PointsRedemptionItem(BaseModel):
    """同一商品的兌換或退貨，兩邊分開，不互相抵銷。退貨的數量與折扣為負。"""

    model_config = ConfigDict(populate_by_name=True)

    product_id: str = Field(..., alias="productId")
    sku: str
    name: str
    is_return: bool = Field(..., alias="isReturn")
    quantity: int
    discount_amount: int = Field(..., alias="discountAmount")


class PointsRedemptionReport(BaseModel):
    """點數兌換明細。兌換與退貨分開加總；total* 仍是淨額，與 totalPointsDiscountAmount 相同。"""

    model_config = ConfigDict(populate_by_name=True)

    items: List[PointsRedemptionItem]
    redeemed_quantity: int = Field(..., alias="redeemedQuantity")
    redeemed_discount_amount: int = Field(..., alias="redeemedDiscountAmount")
    returned_quantity: int = Field(..., alias="returnedQuantity")
    returned_discount_amount: int = Field(..., alias="returnedDiscountAmount")
    total_quantity: int = Field(..., alias="totalQuantity")
    total_discount_amount: int = Field(..., alias="totalDiscountAmount")


class DailyReportResponse(BaseModel):
    """GET /checkout/reports/daily：當日加總，不含訂單明細（明細走分頁的 GET /checkout/orders）。"""

    model_config = ConfigDict(populate_by_name=True)

    date: date
    store_label: str = Field(..., alias="storeLabel")
    total_cash_amount: int = Field(..., alias="totalCashAmount")
    cash_inflow: int = Field(..., alias="cashInflow")
    cash_outflow: int = Field(..., alias="cashOutflow")
    total_returned_quantity: int = Field(..., alias="totalReturnedQuantity")
    total_return_orders_count: int = Field(..., alias="totalReturnOrdersCount")
    total_refund_amount: int = Field(..., alias="totalRefundAmount")
    total_orders_count: int = Field(..., alias="totalOrdersCount")
    total_revenue: int = Field(..., alias="totalRevenue")
    total_sold_quantity: int = Field(..., alias="totalSoldQuantity")
    total_discount_amount: int = Field(..., alias="totalDiscountAmount")
    total_points_discount_amount: int = Field(..., alias="totalPointsDiscountAmount")
    payment_stats: List[DailyReportPaymentStat] = Field(..., alias="paymentStats")
    cross_period_refunds: CrossPeriodRefunds = Field(default_factory=CrossPeriodRefunds, alias="crossPeriodRefunds")
    points_redemption: PointsRedemptionReport = Field(..., alias="pointsRedemption")


class MonthlyReportResponse(BaseModel):
    """GET /checkout/reports/monthly：當月加總，語意與日報表相同，不含訂單明細。"""

    model_config = ConfigDict(populate_by_name=True)

    month: str
    store_label: str = Field(..., alias="storeLabel")
    total_cash_amount: int = Field(..., alias="totalCashAmount")
    cash_inflow: int = Field(..., alias="cashInflow")
    cash_outflow: int = Field(..., alias="cashOutflow")
    total_returned_quantity: int = Field(..., alias="totalReturnedQuantity")
    total_return_orders_count: int = Field(..., alias="totalReturnOrdersCount")
    total_refund_amount: int = Field(..., alias="totalRefundAmount")
    total_orders_count: int = Field(..., alias="totalOrdersCount")
    total_revenue: int = Field(..., alias="totalRevenue")
    total_sold_quantity: int = Field(..., alias="totalSoldQuantity")
    total_discount_amount: int = Field(..., alias="totalDiscountAmount")
    total_points_discount_amount: int = Field(..., alias="totalPointsDiscountAmount")
    payment_stats: List[DailyReportPaymentStat] = Field(..., alias="paymentStats")
    cross_period_refunds: CrossPeriodRefunds = Field(default_factory=CrossPeriodRefunds, alias="crossPeriodRefunds")
    points_redemption: PointsRedemptionReport = Field(..., alias="pointsRedemption")
