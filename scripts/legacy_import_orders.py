"""import_legacy_excel.py 的歷史結帳單（Transaction_Log）部分。

一個 Order_Group_ID 是一張結帳單（沒有群組編號時用 Order_ID），單號就用這個編號，所以重跑不會重複。
只寫 checkout_order / checkout_order_item / checkout_payment：不扣庫存、不寫庫存異動、
不改會員累計消費。找不到的貨號建立隱藏（status = deleted）的佔位商品。
"""

from __future__ import annotations

import re
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.core.timeutil import TAIPEI
from src.models.checkout import CheckoutOrder, CheckoutOrderItem, CheckoutPayment
from src.models.customer import Customer
from src.models.product import Product
from src.models.system import StoreBranch
from src.services.checkout_service import POINTS_DISCOUNT_AMOUNT, payment_name
from src.services.phone import normalize_phone_or_none
from src.services.product_service import normalize_sku
from src.services.store_product_import_service import _int, _text

LEGACY_CASHIER_ID = "legacy-import"
LEGACY_CASHIER_NAME = "舊系統"
NO_SKU_PLACEHOLDER = "LEGACY-NO-SKU"
NO_SKU_NAME = "舊系統無貨號商品"
PLACEHOLDER_NOTE = "舊系統歷史訂單用的佔位商品（匯入時建立，已隱藏）"
PENDING_NOTE = "待出貨"
RETAIL_CUSTOMERS = {"retail", "散客", "零售"}
EPOCH_ZERO = datetime(1970, 1, 1, tzinfo=timezone.utc)

# 舊系統付款方式 → 新系統 7 種付款方式。
PAYMENT_MAP = {
    "現金": "cash",
    "linepay": "line_pay",
    "line pay": "line_pay",
    "刷卡": "credit_card_physical",
    "官網刷卡結帳": "credit_card_online",
    "官網貨到付款": "cod",
    "官網官網貨到付款": "cod",
    "賣貨便": "cod",
    "匯款(中信)": "bank_transfer_ctbc",
    "匯款(聯邦)": "bank_transfer_ubot",
}
ONLINE_CHANNELS = {"官網"}
_CHUNK = 500
_ORDER_NUMBER_DT_RE = re.compile(r"^[A-Za-z]+-(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})?$")


def _parse_order_number_datetime(order_number: Optional[str]) -> Optional[datetime]:
    if not order_number:
        return None
    m = _ORDER_NUMBER_DT_RE.match(order_number.strip())
    if not m:
        return None
    year, month, day, hour, minute = (int(m.group(i)) for i in range(1, 6))
    second = int(m.group(6)) if m.group(6) else 0
    try:
        return datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None


def _is_missing_time(dt: datetime) -> bool:
    return dt.hour == 0 and dt.minute == 0 and dt.second == 0 and dt.microsecond == 0


def _pay_key(value: str) -> str:
    return value.strip().lower().replace("（", "(").replace("）", ")")


def _chunks(values: Sequence[str]):
    for start in range(0, len(values), _CHUNK):
        yield values[start : start + _CHUNK]


@dataclass
class OrderLine:
    row: int
    order_id: Optional[str] = None
    group: Optional[str] = None
    channel: Optional[str] = None
    customer: Optional[str] = None
    sku: Optional[str] = None
    qty: Optional[int] = None
    auto_price: Optional[int] = None
    negotiated: Optional[int] = None
    final_price: Optional[int] = None
    shipping: int = 0
    revenue: int = 0
    pay_method: Optional[str] = None
    pay_status: Optional[str] = None
    ship_status: Optional[str] = None
    user: Optional[str] = None
    date: Optional[datetime] = None
    note: Optional[str] = None
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    skip_reason: Optional[str] = None
    # 規劃後
    quantity: int = 0
    original_price: int = 0
    unit_price: int = 0
    points: bool = False
    manual: bool = False
    price_reason: Optional[str] = None
    payment_type: Optional[str] = None
    placeholder: bool = False

    @property
    def action(self) -> str:
        return "skip" if self.skip_reason else ("reject" if self.errors else "line")


@dataclass
class OrderGroup:
    order_number: str
    lines: List[OrderLine] = field(default_factory=list)
    row: int = 0
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    action: str = "create"
    skip_reasons: List[str] = field(default_factory=list)
    store: Optional[str] = None
    cashier_name: str = LEGACY_CASHIER_NAME
    customer_name: Optional[str] = None
    customer_key: Optional[str] = None
    created_at: Optional[datetime] = None
    pending: bool = False
    items_subtotal: int = 0
    discount_amount: int = 0
    shipping_fee: int = 0
    total_amount: int = 0
    source_amount: int = 0
    payments: List[Tuple[str, int]] = field(default_factory=list)

    @property
    def included(self) -> List[OrderLine]:
        return [ln for ln in self.lines if not ln.skip_reason]


def _header_index(header) -> Dict[str, int]:
    index: Dict[str, int] = {}
    for i, raw in enumerate(header):
        if raw is None:
            continue
        name = str(raw).strip()
        if not name:
            continue
        for key in {name, name.split("(")[0].strip()}:
            index.setdefault(key.lower(), i)
    return index


def _cell(values, index, *names):
    for name in names:
        i = index.get(name.lower())
        if i is not None and i < len(values):
            return values[i]
    return None


def read_orders(sheet) -> List[OrderLine]:
    header, rows = sheet
    idx = _header_index(header)

    def _is_blank_header(pos: int) -> bool:
        return pos < len(header) and not (header[pos] is not None and str(header[pos]).strip())

    # 舊檔標題列有時 A 欄（Transaction_Date）與 O 欄（舊系統營收欄 `）為空白。
    date_col = idx.get("transaction_date")
    if date_col is None and _is_blank_header(0):
        date_col = 0
    rev_col = idx.get("`")
    if rev_col is None:
        rev_date_col = idx.get("revenue_date")
        candidate = (rev_date_col + 1) if rev_date_col is not None else 14
        if _is_blank_header(candidate):
            rev_col = candidate

    lines: List[OrderLine] = []
    for row_no, values in rows:
        ln = OrderLine(row=row_no)
        ln.order_id = _text(_cell(values, idx, "Order_ID"))
        ln.group = _text(_cell(values, idx, "Order_Group_ID"))
        ln.channel = _text(_cell(values, idx, "Channel"))
        ln.customer = _text(_cell(values, idx, "Customer"))
        ln.sku = _text(_cell(values, idx, "SKU"))
        ln.pay_method = _text(_cell(values, idx, "Payment_Method"))
        ln.pay_status = _text(_cell(values, idx, "Payment_Status"))
        ln.ship_status = _text(_cell(values, idx, "Shipping_Status"))
        ln.user = _text(_cell(values, idx, "Entry_User"))
        ln.note = _text(_cell(values, idx, "Note"))
        raw_date = values[date_col] if date_col is not None and date_col < len(values) else None
        ln.date = raw_date if isinstance(raw_date, datetime) else None
        for attr, col, label in (
            ("qty", "Qty", "數量"),
            ("auto_price", "Unit_Price", "建議價"),
            ("negotiated", "Negotiated_Price", "協商價"),
            ("final_price", "Final_Price", "成交價"),
        ):
            value, err = _int(_cell(values, idx, col), label)
            if err:
                ln.errors.append(err)
            setattr(ln, attr, value)
        ship, err = _int(_cell(values, idx, "Shipping_Charged"), "運費")
        if err:
            ln.errors.append(err)
        ln.shipping = ship or 0
        if rev_col is not None and rev_col < len(values):
            rev, _ = _int(values[rev_col], "")
            ln.revenue = rev or 0

        status = (ln.pay_status or "").lower()
        if status == "unpaid":
            ln.skip_reason = "未付款（Unpaid）"
        elif status == "cancelled":
            ln.skip_reason = "已取消（Cancelled）"
        elif not ln.qty:
            ln.skip_reason = "數量空白或為 0"
        lines.append(ln)

    ids = Counter(ln.order_id for ln in lines if ln.order_id)
    for ln in lines:
        if ln.order_id and ids[ln.order_id] > 1:
            ln.warnings.append("Order_ID 在檔案中重複")
    return lines


@dataclass
class OrderContext:
    default_store: Optional[str]
    online_store: Optional[str]


def resolve_stores(db: Session, online_store_name: str) -> OrderContext:
    default = db.scalar(
        select(StoreBranch.name)
        .where(StoreBranch.is_default.is_(True))
        .order_by(StoreBranch.created_at, StoreBranch.name)
    )
    if default is None:
        default = db.scalar(select(StoreBranch.name).order_by(StoreBranch.created_at, StoreBranch.name))
    online = db.get(StoreBranch, online_store_name)
    return OrderContext(default_store=default, online_store=online.name if online else None)


def plan_orders(
    db: Session,
    lines: List[OrderLine],
    ctx: OrderContext,
    *,
    product_skus_ok: set,
    product_skus_rejected: set,
    customer_names: Dict[str, int],
) -> Tuple[List[OrderGroup], Dict[str, str]]:
    """回傳 (訂單, 要建立的佔位商品 {sku: 名稱})。

    product_skus_ok：資料庫已有、或這次會新增／更新的商品貨號。
    product_skus_rejected：這次商品列被拒絕的貨號。
    customer_names：姓名 → 會員數（資料庫 + 這次會新增），只有剛好一位時才連結。
    """
    groups: Dict[str, OrderGroup] = {}
    for ln in lines:
        key = ln.group or ln.order_id
        if not key:
            if not ln.skip_reason:
                ln.errors.append("沒有單號（Order_Group_ID 與 Order_ID 都空白）")
            key = f"(第 {ln.row} 列)"
        elif not ln.group and not ln.skip_reason:
            ln.warnings.append("Order_Group_ID 空白，用 Order_ID 當單號")
        g = groups.get(key)
        if g is None:
            g = OrderGroup(order_number=key, row=ln.row)
            groups[key] = g
        g.lines.append(ln)

    existing: Dict[str, CheckoutOrder] = {}
    numbers = sorted(groups)
    for chunk in _chunks(numbers):
        for o in db.scalars(select(CheckoutOrder).where(CheckoutOrder.order_number.in_(list(chunk)))).all():
            existing[o.order_number] = o

    db_skus: set = set()
    wanted = sorted({ln.sku for ln in lines if ln.sku})
    for chunk in _chunks(wanted):
        db_skus.update(db.scalars(select(Product.sku).where(Product.sku.in_(list(chunk)))).all())
    known_skus = set(product_skus_ok) | db_skus
    placeholders: Dict[str, str] = {}

    for g in groups.values():
        included = g.included
        if not included:
            g.action = "skip"
            g.skip_reasons = sorted({ln.skip_reason for ln in g.lines if ln.skip_reason})
            continue
        if len(g.order_number) > 32:
            g.errors.append("單號超過 32 個字")
        partial = [ln for ln in g.lines if ln.skip_reason]
        if partial:
            g.warnings.append(
                "部分品項不匯入：" + "、".join(sorted({ln.skip_reason or "" for ln in partial}))
            )
        for ln in included:
            _plan_line(ln, known_skus, product_skus_rejected, placeholders)
            g.errors.extend(f"第 {ln.row} 列：{e}" for e in ln.errors)

        # 門市、收銀員、會員、時間
        channels = Counter(ln.channel for ln in included if ln.channel)
        channel = channels.most_common(1)[0][0] if channels else None
        if len({c in ONLINE_CHANNELS for c in channels}) > 1:
            g.warnings.append("同一張單有官網與門市渠道，用最多的「" + str(channel) + "」")
        if channel in ONLINE_CHANNELS:
            g.store = ctx.online_store
            if g.store is None:
                g.errors.append("找不到官網門市")
        else:
            g.store = ctx.default_store
            if g.store is None:
                g.errors.append("找不到預設門市")
        users = Counter(ln.user for ln in included if ln.user)
        g.cashier_name = users.most_common(1)[0][0] if users else LEGACY_CASHIER_NAME
        if not users:
            g.warnings.append("沒有建檔人，收銀員記為「舊系統」")
        names = [ln.customer for ln in included if ln.customer]
        name = names[0] if names else None
        if name and name.lower() not in RETAIL_CUSTOMERS:
            g.customer_name = name
            n = customer_names.get(name, 0)
            if n == 1:
                g.customer_key = name
            elif n > 1:
                g.warnings.append("有多位同名會員，訂單不連結會員，只保留姓名")
            else:
                g.warnings.append("會員不在新系統，訂單只保留姓名")
        order_dt = _parse_order_number_datetime(g.order_number)
        dates = [ln.date for ln in included if ln.date]
        if not dates:
            if order_dt is not None:
                g.created_at = order_dt.replace(tzinfo=TAIPEI).astimezone(timezone.utc)
                g.warnings.append("沒有交易日期，改用單號時間")
            else:
                g.created_at = EPOCH_ZERO
                g.warnings.append("沒有交易日期，改用 1970/01/01")
        else:
            first = min(dates)
            if _is_missing_time(first) and order_dt is not None:
                first = first.replace(hour=order_dt.hour, minute=order_dt.minute, second=order_dt.second)
                g.warnings.append("交易時間缺少時分秒，改用單號時間補齊")
            g.created_at = (first if first.tzinfo else first.replace(tzinfo=TAIPEI)).astimezone(timezone.utc)
            if len({d.astimezone(TAIPEI).date() if d.tzinfo else d.date() for d in dates}) > 1:
                g.warnings.append("同一張單的品項日期不同，用最早的時間")
            m = re.match(r"^[A-Za-z]+-(\d{8})", g.order_number)
            if m and m.group(1) != first.strftime("%Y%m%d"):
                g.warnings.append("單號日期與交易日期不同")
        g.pending = any((ln.ship_status or "").lower() == "pending" for ln in included)

        # 金額與付款
        g.items_subtotal = sum(ln.unit_price * ln.quantity for ln in included)
        g.shipping_fee = sum(ln.shipping for ln in included)
        g.total_amount = g.items_subtotal + g.shipping_fee
        g.source_amount = sum(ln.revenue + ln.shipping for ln in included)
        discount = 0
        for ln in included:
            if ln.points:
                discount += (max(0, ln.original_price - POINTS_DISCOUNT_AMOUNT) - ln.unit_price) * ln.quantity
            elif ln.manual:
                discount += (ln.original_price - ln.unit_price) * ln.quantity
        g.discount_amount = discount
        mapped = [ln.payment_type for ln in included if ln.payment_type]
        fallback = Counter(mapped).most_common(1)[0][0] if mapped else "cash"
        sums: Dict[str, int] = {}
        for ln in included:
            ptype = ln.payment_type
            if ptype is None:
                ptype = fallback
                ln.warnings.append(f"沒有付款方式，記為「{payment_name(ptype, 1)}」")
            sums[ptype] = sums.get(ptype, 0) + ln.unit_price * ln.quantity + ln.shipping
        g.payments = [(t, a) for t, a in sums.items() if a != 0] or [(fallback, 0)]
        if g.total_amount != g.source_amount:
            g.warnings.append(f"金額 {g.total_amount} 與舊系統營收欄 {g.source_amount} 不同")

        for ln in included:
            g.warnings.extend(f"第 {ln.row} 列：{w}" for w in ln.warnings)

        ex = existing.get(g.order_number)
        if g.errors:
            g.action = "reject"
        elif ex is not None:
            if ex.cashier_id != LEGACY_CASHIER_ID:
                g.errors.append("單號已被新系統的訂單使用")
                g.action = "reject"
            else:
                g.action = "unchanged"
        else:
            g.action = "create"

    # 只有實際要建立的訂單用到的佔位商品才建立。
    used = {ln.sku or NO_SKU_PLACEHOLDER for g in groups.values() if g.action == "create" for ln in g.included if ln.placeholder}
    placeholders = {k: v for k, v in placeholders.items() if k in used}
    return list(groups.values()), placeholders


def _plan_line(ln: OrderLine, known_skus: set, rejected_skus: set, placeholders: Dict[str, str]) -> None:
    if ln.qty is not None and ln.qty > 0:
        ln.errors.append("數量為正（入庫／退貨），不支援")
        return
    ln.quantity = -(ln.qty or 0)
    if ln.final_price is None:
        ln.errors.append("成交價（Final_Price）空白")
        return
    if ln.final_price < 0:
        ln.errors.append("成交價為負數")
        return
    if ln.date is None:
        ln.warnings.append("交易日期空白")
    if ln.sku is None:
        ln.placeholder = True
        placeholders.setdefault(NO_SKU_PLACEHOLDER, NO_SKU_NAME)
        ln.warnings.append(f"沒有貨號，記在佔位商品 {NO_SKU_PLACEHOLDER}")
    elif ln.sku in rejected_skus:
        ln.errors.append("這個貨號的商品列被拒絕")
        return
    elif ln.sku not in known_skus:
        ln.placeholder = True
        placeholders.setdefault(ln.sku, ln.sku)
        ln.warnings.append("貨號不在商品表，已建立隱藏的佔位商品")

    orig = ln.auto_price if ln.auto_price is not None else ln.final_price
    unit = ln.final_price
    ln.original_price, ln.unit_price = orig, unit
    if ln.revenue != unit * ln.quantity:
        ln.warnings.append(f"舊系統營收欄 {ln.revenue} ≠ 數量 × 成交價 {unit * ln.quantity}")
    if ln.negotiated is not None and ln.negotiated < 0:
        ln.warnings.append(f"協商價為 {ln.negotiated}，以成交價為準")
    points_note = bool(ln.note and "點數折抵" in ln.note)
    if points_note:
        expected = max(0, orig - POINTS_DISCOUNT_AMOUNT)
        if unit <= expected:
            ln.points = True
        elif unit == orig:
            ln.warnings.append("備註有點數折抵但價格沒有折抵，不標記點數折抵")
        else:
            ln.manual = True
            ln.price_reason = ln.note
            ln.warnings.append(f"點數折抵金額不是 {POINTS_DISCOUNT_AMOUNT}，改記為手動改價")
    elif unit > orig:
        # 與現場結帳加價相同：原價維持建議價，成交價較高，折讓為負。
        ln.manual = True
        ln.price_reason = ln.note or "加價"
        ln.warnings.append(
            "成交價高於建議價，記為手動改價（加價）" if orig else "建議價為 0，記為手動改價（加價）"
        )
    elif unit < orig:
        ln.manual = True
        ln.price_reason = ln.note or "舊系統議價"

    if ln.pay_method:
        ptype = PAYMENT_MAP.get(_pay_key(ln.pay_method))
        if ptype is None:
            ln.errors.append(f"不認得的付款方式「{ln.pay_method}」")
        ln.payment_type = ptype


def apply_orders(
    db: Session, groups: List[OrderGroup], placeholders: Dict[str, str], *, operator: str
) -> Dict[str, int]:
    now = datetime.now(timezone.utc)
    written: Counter = Counter()
    for sku, name in sorted(placeholders.items()):
        if db.scalar(select(Product.id).where(Product.sku == sku)) is not None:
            continue
        db.add(
            Product(
                id=f"prod-{uuid.uuid4().hex}",
                sku=sku,
                normalized_sku=normalize_sku(sku),
                barcode="00000000",
                brand="無",
                name=name,
                scale="",
                list_price=0,
                status="deleted",
                deleted=True,
                note=PLACEHOLDER_NOTE,
                created_at=now,
                updated_at=now,
                created_by=operator,
                updated_by=operator,
            )
        )
        written["placeholder_products_created"] += 1
    db.flush()

    to_create = [g for g in groups if g.action == "create"]
    skus = sorted({ln.sku or NO_SKU_PLACEHOLDER for g in to_create for ln in g.included})
    products: Dict[str, Product] = {}
    for chunk in _chunks(skus):
        for p in db.scalars(select(Product).where(Product.sku.in_(list(chunk)))).all():
            products[p.sku] = p
    names = sorted({g.customer_key for g in to_create if g.customer_key})
    customers: Dict[str, Customer] = {}
    for chunk in _chunks(names):
        for c in db.scalars(select(Customer).where(Customer.name.in_(list(chunk)))).all():
            customers[c.name] = c

    for g in to_create:
        created = g.created_at or now
        customer = customers.get(g.customer_key or "")
        order_id = f"ord-{uuid.uuid4().hex}"
        db.add(
            CheckoutOrder(
                id=order_id,
                order_number=g.order_number,
                branch_id=g.store,
                branch_name=g.store,
                cashier_id=LEGACY_CASHIER_ID,
                cashier_name=g.cashier_name,
                status="completed",
                customer_id=customer.id if customer else None,
                customer_name=customer.name if customer else g.customer_name,
                customer_phone=customer.phone if customer else None,
                customer_phone_normalized=(
                    normalize_phone_or_none(customer.phone) if customer else None
                ),
                items_subtotal=g.items_subtotal,
                discount_amount=g.discount_amount,
                shipping_fee=g.shipping_fee,
                total_amount=g.total_amount,
                note=PENDING_NOTE if g.pending else None,
                business_date=created.astimezone(TAIPEI).date(),
                created_at=created,
                updated_at=now,
                created_by=operator,
                updated_by=operator,
            )
        )
        for line_no, ln in enumerate(g.included, start=1):
            p = products[ln.sku or NO_SKU_PLACEHOLDER]
            db.add(
                CheckoutOrderItem(
                    id=f"oli-{uuid.uuid4().hex}",
                    order_id=order_id,
                    line_no=line_no,
                    product_id=p.id,
                    sku=p.sku,
                    name=p.name,
                    scale=p.scale or "",
                    brand=p.brand,
                    original_price=ln.original_price,
                    unit_price=ln.unit_price,
                    is_manual_price=ln.manual,
                    price_diff_reason=ln.price_reason if ln.manual else None,
                    quantity=ln.quantity,
                    subtotal=ln.unit_price * ln.quantity,
                    points_discount_applied=ln.points,
                    preorder_pickup=False,
                    returned_quantity=0,
                    note=ln.note,
                )
            )
            written["order_items_created"] += 1
        for pay_no, (ptype, amount) in enumerate(g.payments, start=1):
            db.add(
                CheckoutPayment(
                    id=f"pay-{uuid.uuid4().hex}",
                    order_id=order_id,
                    line_no=pay_no,
                    type=ptype,
                    name=payment_name(ptype, amount),
                    amount=amount,
                )
            )
        written["orders_created"] += 1
    db.flush()
    return dict(written)


def summarize_orders(groups: List[OrderGroup], lines: List[OrderLine]) -> List[str]:
    out: List[str] = []
    counts = Counter(g.action for g in groups)
    labels = {"create": "新增", "unchanged": "不變（已匯入過）", "skip": "略過", "reject": "拒絕"}
    out.append(
        f"[orders] 歷史結帳單 {len(groups)} 張：" + "、".join(f"{labels[a]} {counts[a]}" for a in labels if counts.get(a))
    )
    skip_reasons = Counter(r for g in groups if g.action == "skip" for r in g.skip_reasons)
    for reason, n in skip_reasons.most_common():
        out.append(f"    整張略過 {n:>5}  {reason}")
    ok = [g for g in groups if g.action in ("create", "unchanged")]
    out.append(f"    待出貨（備註寫「{PENDING_NOTE}」）{sum(1 for g in ok if g.pending)} 張")
    line_skip = Counter(ln.skip_reason for ln in lines if ln.skip_reason)
    imported_lines = [ln for g in ok for ln in g.included]
    out.append(
        f"    品項 {len(lines)} 列：匯入 {len(imported_lines)}、略過 {sum(line_skip.values())}、"
        f"在被拒絕的單裡 {sum(len(g.included) for g in groups if g.action == 'reject')}"
    )
    for reason, n in line_skip.most_common():
        out.append(f"    品項略過 {n:>5}  {reason}")
    manuals = [ln for ln in imported_lines if ln.manual]
    markups = [ln for ln in manuals if ln.unit_price > ln.original_price]
    markdowns = [ln for ln in manuals if ln.unit_price < ln.original_price]
    out.append(
        f"    點數折抵品項 {sum(1 for ln in imported_lines if ln.points)}、"
        f"手動改價品項 {len(manuals)}（減價 {len(markdowns)}、加價 {len(markups)}）"
    )
    src_all = sum(ln.revenue + ln.shipping for ln in lines)
    src_skipped = sum(ln.revenue + ln.shipping for ln in lines if ln.skip_reason)
    src_rejected = sum(g.source_amount for g in groups if g.action == "reject")
    total = sum(g.total_amount for g in ok)
    src_ok = sum(g.source_amount for g in ok)
    markup_discount = sum((ln.original_price - ln.unit_price) * ln.quantity for ln in markups)
    markdown_discount = sum((ln.original_price - ln.unit_price) * ln.quantity for ln in markdowns)
    net_discount = sum(g.discount_amount for g in ok)
    out.append(
        f"    金額：匯入合計 {total}（商品 {sum(g.items_subtotal for g in ok)} + 運費 {sum(g.shipping_fee for g in ok)}）"
    )
    out.append(
        f"    折讓：減價 {markdown_discount}、加價（負折讓）{markup_discount}、淨額 {net_discount}"
    )
    out.append(
        f"    舊系統營收欄＋運費：全部 {src_all}＝匯入列 {src_ok}＋略過列 {src_skipped}＋被拒絕 {src_rejected}"
        f"；匯入差額 {total - src_ok}"
    )
    payments = Counter()
    for g in ok:
        for t, a in g.payments:
            payments[t] += a
    out.append("    付款方式合計：" + "、".join(f"{payment_name(t, 1)} {a}" for t, a in payments.most_common()))
    placeholder_lines = [ln for ln in imported_lines if ln.placeholder]
    out.append(
        f"    佔位商品品項 {len(placeholder_lines)} 列（{len({ln.sku or NO_SKU_PLACEHOLDER for ln in placeholder_lines})} 個貨號）"
    )
    reasons = Counter(_generic_order(e) for g in groups for e in g.errors)
    for msg, n in reasons.most_common():
        out.append(f"    拒絕原因 {n:>5}  {msg}")
    warns = Counter(_generic_order(w) for g in groups if g.action != "skip" for w in g.warnings)
    for msg, n in warns.most_common():
        out.append(f"    提醒     {n:>5}  {msg}")
    return out


def _generic_order(msg: str) -> str:
    msg = re.sub(r"^第 \d+ 列：", "", msg)
    if "1970/01/01" in msg:
        return msg
    msg = re.sub(r"-?\d+", "N", msg)
    return msg
