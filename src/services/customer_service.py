from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import Select, and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from src.core.exceptions import BusinessException
from src.models.checkout import CheckoutOrder
from src.models.customer import Customer
from src.schemas.common import BusinessErrorCode
from src.schemas.customer import (
    CreateCustomerRequest,
    Customer as CustomerSchema,
    CustomerSearchResponse,
    UpdateCustomerRequest,
    VipTier,
)
from src.services.phone import normalize_phone, trim_display_phone, validate_phone_format

# 會員等級對應的顯示名稱（與前端 getVipTierName 相同）。
VIP_TIER_NAME_MAP = {
    VipTier.NORMAL: "普通",
    VipTier.WATCH: "待觀察",
    VipTier.BLOCKED: "封鎖",
}


# LIKE 子字串比對：跳脫 % / _ / \，行為對齊 Python `in`。
def _contains_like(column: ColumnElement, value: str) -> ColumnElement:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return column.like(f"%{escaped}%", escape="\\")


# 產生新會員主鍵，格式為 cust-{32 位 hex uuid}（去掉 UUID 中的 dash）。
def _new_customer_id() -> str:
    return f"cust-{uuid.uuid4().hex}"


def _coerce_vip_tier(vip_tier: str) -> VipTier:
    try:
        return VipTier(vip_tier)
    except ValueError:
        return VipTier.NORMAL


# 依 vip_tier 組出回傳用 vipTierName，不落庫，避免與前端文案漂移。
def _vip_tier_name(vip_tier: str) -> str:
    return VIP_TIER_NAME_MAP[_coerce_vip_tier(vip_tier)]


# 將 ORM Customer 轉成 API 的 CustomerSchema（含衍生 vipTierName）。
def _to_customer_schema(customer: Customer) -> CustomerSchema:
    tier = _coerce_vip_tier(customer.vip_tier)
    return CustomerSchema(
        id=customer.id,
        name=customer.name,
        phone=customer.phone or "",
        email=customer.email,
        vipTier=tier,
        vipTierName=VIP_TIER_NAME_MAP[tier],
        totalSpent=customer.total_spent,
        note=customer.note if customer.note is not None else "",
        createdAt=customer.created_at,
        createdBy=customer.created_by,
        updatedAt=customer.updated_at,
        updatedBy=customer.updated_by,
    )


def _customer_summaries(customers: list[Customer]) -> list[dict[str, Any]]:
    return [{"id": c.id, "name": c.name, "phone": c.phone} for c in customers]


# 正規化寫入用電子信箱：None / 空白 → None；其餘 trim + lowercase。
def _normalize_email(value: object) -> Optional[str]:
    if value is None:
        return None
    email = str(value).strip().lower()
    return email or None


def _prepare_phone_fields(raw_phone: str) -> tuple[str, str]:
    validate_phone_format(raw_phone)
    display = trim_display_phone(raw_phone)
    normalized = normalize_phone(display)
    if not normalized:
        raise BusinessException(
            status_code=422,
            code=BusinessErrorCode.CUSTOMER_PHONE_INVALID,
            message="電話為必填",
        )
    return display, normalized


def _integrity_error_parts(exc: IntegrityError) -> tuple[str | None, str | None, str]:
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    diag = getattr(orig, "diag", None)
    name = getattr(diag, "constraint_name", None) if diag is not None else None
    if name is None:
        name = getattr(orig, "constraint_name", None)
    chunks = [str(orig if orig is not None else exc), str(exc)]
    if name:
        chunks.append(str(name))
    if diag is not None:
        for attr in ("message_detail", "message_primary"):
            value = getattr(diag, attr, None)
            if value:
                chunks.append(str(value))
    return sqlstate, name, " ".join(chunks)


def _customer_unique_conflict(exc: IntegrityError) -> str | None:
    """Return 'phone' or 'email' when this IntegrityError is that unique constraint."""
    sqlstate, name, text = _integrity_error_parts(exc)
    if sqlstate not in (None, "23505"):
        return None
    lowered = text.lower()
    named = (name or "").lower()
    if sqlstate is None and "unique" not in lowered and not named:
        return None

    email_hit = (
        named in {"customer_email_key", "uq_customer_email", "ix_customer_email"}
        or "customer.email" in lowered
        or "customer_email_key" in lowered
        or "key (email)=" in lowered
    )
    phone_hit = (
        named in {"customer_phone_key", "uq_customer_phone", "ix_customer_phone"}
        or "customer.phone" in lowered
        or "customer_phone_key" in lowered
        or "key (phone)=" in lowered
        or "unique phone" in lowered
    )
    if "phone_normalized" in lowered and "customer.phone" not in lowered and "key (phone)=" not in lowered:
        phone_hit = named in {"customer_phone_key", "uq_customer_phone", "ix_customer_phone"}

    if email_hit and not phone_hit:
        return "email"
    if phone_hit and not email_hit:
        return "phone"
    if email_hit:
        return "email"
    if phone_hit:
        return "phone"
    return None


class CustomerService:
    # 綁定此 service 使用的資料庫 session，後續 CRUD 都走這個連線。
    def __init__(self, db: Session) -> None:
        self.db = db

    # 依主鍵查會員列；找不到則拋 404 CUSTOMER_NOT_FOUND。
    def _get_by_id_or_raise(self, customer_id: str) -> Customer:
        customer = self.db.get(Customer, customer_id)
        if customer is None:
            raise BusinessException(
                status_code=404,
                code=BusinessErrorCode.CUSTOMER_NOT_FOUND,
                message="找不到指定的會員",
            )
        return customer

    def _find_by_display_phone(
        self, phone: str, *, exclude_id: Optional[str] = None
    ) -> list[Customer]:
        stmt = select(Customer).where(Customer.phone == phone)
        if exclude_id is not None:
            stmt = stmt.where(Customer.id != exclude_id)
        return list(self.db.scalars(stmt).all())

    def _find_by_normalized_phone(
        self, phone_normalized: str, *, exclude_id: Optional[str] = None
    ) -> list[Customer]:
        stmt = select(Customer).where(Customer.phone_normalized == phone_normalized)
        if exclude_id is not None:
            stmt = stmt.where(Customer.id != exclude_id)
        return list(self.db.scalars(stmt).all())

    def _raise_phone_duplicate(
        self,
        *,
        exact_match: bool,
        matches: list[Customer],
    ) -> None:
        raise BusinessException(
            status_code=409,
            code=BusinessErrorCode.CUSTOMER_PHONE_DUPLICATE,
            message="手機號碼已存在",
            exact_match=exact_match,
            existing_customers=_customer_summaries(matches),
        )

    def _ensure_phone_allowed(
        self,
        display_phone: str,
        phone_normalized: str,
        *,
        exclude_id: Optional[str] = None,
        confirm_duplicate_phone: bool = False,
    ) -> None:
        exact = self._find_by_display_phone(display_phone, exclude_id=exclude_id)
        if exact:
            self._raise_phone_duplicate(exact_match=True, matches=exact)

        if confirm_duplicate_phone:
            return

        normalized_matches = self._find_by_normalized_phone(
            phone_normalized, exclude_id=exclude_id
        )
        if normalized_matches:
            self._raise_phone_duplicate(exact_match=False, matches=normalized_matches)

    def _raise_from_customer_integrity(
        self,
        exc: IntegrityError,
        *,
        display_phone: str,
        exclude_id: Optional[str] = None,
    ) -> None:
        conflict = _customer_unique_conflict(exc)
        if conflict == "email":
            raise BusinessException(
                status_code=409,
                code=BusinessErrorCode.CUSTOMER_EMAIL_DUPLICATE,
                message="電子信箱已存在",
            )
        if conflict == "phone":
            matches = self._find_by_display_phone(display_phone, exclude_id=exclude_id)
            if matches:
                self._raise_phone_duplicate(exact_match=True, matches=matches)
        raise exc

    def _commit_customer_or_duplicate(self, customer: Customer, display_phone: str) -> None:
        self.db.add(customer)
        try:
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            self._raise_from_customer_integrity(
                exc,
                display_phone=display_phone,
                exclude_id=customer.id,
            )

    # 確認小寫電子信箱未被其他會員使用；重複則拋 409。
    def _ensure_email_unique(
        self, email: str, exclude_id: Optional[str] = None
    ) -> None:
        stmt = select(Customer.id).where(Customer.email == email)
        if exclude_id is not None:
            stmt = stmt.where(Customer.id != exclude_id)
        existing = self.db.scalar(stmt)
        if existing is not None:
            raise BusinessException(
                status_code=409,
                code=BusinessErrorCode.CUSTOMER_EMAIL_DUPLICATE,
                message="電子信箱已存在",
            )

    # 在 SELECT 上套用 keyword / vipTier 的 SQL WHERE（不在 Python 過濾）。
    def _apply_search_filters(
        self,
        stmt: Select[tuple[Customer]],
        *,
        keyword: Optional[str],
        vip_tier: Optional[str],
    ) -> Select[tuple[Customer]]:
        if vip_tier and vip_tier != "ALL":
            stmt = stmt.where(Customer.vip_tier == vip_tier)

        trimmed = (keyword or "").strip()
        if not trimmed:
            return stmt

        name_match = _contains_like(func.lower(Customer.name), trimmed.lower())

        normalized_query = normalize_phone(trimmed)
        clauses: list[ColumnElement] = [name_match]
        if normalized_query:
            clauses.append(_contains_like(Customer.phone_normalized, normalized_query))

        email_match = and_(
            Customer.email.is_not(None),
            _contains_like(func.lower(Customer.email), trimmed.lower()),
        )
        clauses.append(email_match)
        return stmt.where(or_(*clauses))

    # 新增會員：電話必填。缺 vipTier 則 normal（普通）。email 可省略。
    def create(self, data: CreateCustomerRequest, *, actor_name: Optional[str] = None) -> CustomerSchema:
        display_phone, phone_normalized = _prepare_phone_fields(data.phone)
        self._ensure_phone_allowed(
            display_phone,
            phone_normalized,
            confirm_duplicate_phone=bool(data.confirm_duplicate_phone),
        )
        email = _normalize_email(data.email)
        if email is not None:
            self._ensure_email_unique(email)

        vip_tier = (
            data.vip_tier.value if data.vip_tier is not None else VipTier.NORMAL.value
        )
        now = datetime.now(timezone.utc)
        actor = (actor_name or "").strip() or None
        customer = Customer(
            id=_new_customer_id(),
            name=data.name.strip(),
            phone=display_phone,
            phone_normalized=phone_normalized,
            email=email,
            vip_tier=vip_tier,
            total_spent=0,
            note=data.note,
            created_at=now,
            updated_at=now,
            created_by=actor,
            updated_by=actor,
        )
        self._commit_customer_or_duplicate(customer, display_phone)
        return _to_customer_schema(self._get_by_id_or_raise(customer.id))

    # 依主鍵取得單一會員的 API 資料；找不到則 404。
    def get_by_id(self, customer_id: str) -> CustomerSchema:
        return _to_customer_schema(self._get_by_id_or_raise(customer_id))

    # 部分更新會員基本資料。不接受 id / createdAt / vipTierName / totalSpent。
    # 電話不可清空；email 傳 null 或空白則清成 NULL。
    def update(
        self,
        customer_id: str,
        data: UpdateCustomerRequest,
        *,
        actor_name: Optional[str] = None,
    ) -> CustomerSchema:
        customer = self._get_by_id_or_raise(customer_id)
        updates = data.model_dump(exclude_unset=True)
        confirm_duplicate = bool(updates.pop("confirm_duplicate_phone", False))

        if "phone" in updates:
            raw = updates["phone"]
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                raise BusinessException(
                    status_code=422,
                    code=BusinessErrorCode.CUSTOMER_PHONE_INVALID,
                    message="電話不可清空",
                )
            display_phone, phone_normalized = _prepare_phone_fields(str(raw))
            if display_phone != customer.phone:
                self._ensure_phone_allowed(
                    display_phone,
                    phone_normalized,
                    exclude_id=customer.id,
                    confirm_duplicate_phone=confirm_duplicate,
                )
                customer.phone = display_phone
                customer.phone_normalized = phone_normalized

        if "email" in updates:
            new_email = _normalize_email(updates["email"])
            if new_email != customer.email:
                if new_email is not None:
                    self._ensure_email_unique(new_email, exclude_id=customer.id)
                customer.email = new_email

        if "name" in updates and updates["name"] is not None:
            customer.name = updates["name"]
        if "note" in updates:
            customer.note = updates["note"]
        if "vip_tier" in updates and updates["vip_tier"] is not None:
            vip_tier = updates["vip_tier"]
            customer.vip_tier = vip_tier.value if hasattr(vip_tier, "value") else vip_tier

        customer.updated_at = datetime.now(timezone.utc)
        customer.updated_by = (actor_name or "").strip() or None
        display_for_integrity = customer.phone
        try:
            self.db.add(customer)
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            self._raise_from_customer_integrity(
                exc,
                display_phone=display_for_integrity,
                exclude_id=customer_id,
            )
        return _to_customer_schema(self._get_by_id_or_raise(customer_id))

    # 硬刪除會員列。先把訂單的 customer_id 清空（與外鍵 ON DELETE SET NULL 相同），
    # 姓名與電話快照仍保留。SQLite 預設不執行外鍵，所以由服務層一併處理。
    def delete(self, customer_id: str) -> None:
        customer = self._get_by_id_or_raise(customer_id)
        self.db.execute(
            update(CheckoutOrder)
            .where(CheckoutOrder.customer_id == customer_id)
            .values(customer_id=None)
        )
        self.db.delete(customer)
        self.db.commit()

    def add_spending(self, customer_id: str, amount: int) -> None:
        customer = self._get_by_id_or_raise(customer_id)
        customer.total_spent = max(0, customer.total_spent + amount)
        customer.updated_at = datetime.now(timezone.utc)
        self.db.add(customer)
        self.db.commit()

    # 依條件搜尋會員：SQL WHERE + ORDER BY name ASC, id ASC + LIMIT/OFFSET。
    # 空 keyword 不過濾關鍵字；vipTier 缺省或 ALL 不過濾等級。
    def search(
        self,
        *,
        keyword: Optional[str] = None,
        vip_tier: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> CustomerSearchResponse:
        stmt = self._apply_search_filters(
            select(Customer),
            keyword=keyword,
            vip_tier=vip_tier,
        )
        total = self.db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        rows = self.db.scalars(
            stmt.order_by(Customer.name.asc(), Customer.id.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        return CustomerSearchResponse(
            items=[_to_customer_schema(c) for c in rows],
            page=page,
            pageSize=page_size,
            total=total,
        )