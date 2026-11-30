from enum import Enum
from typing import Optional

from fastapi import APIRouter, Depends, Path, Query, Response, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from src.api.deps import get_db, require_business_user
from src.schemas.customer import (
    CreateCustomerRequest,
    Customer,
    CustomerSearchResponse,
    UpdateCustomerRequest,
)
from src.schemas.inventory import OkResponse
from src.services.csv_exports import export_customers
from src.services.customer_service import CustomerService

router = APIRouter()


class VipTierQuery(str, Enum):
    ALL = "ALL"
    normal = "normal"
    watch = "watch"
    blocked = "blocked"


@router.get(
    "",
    response_model=CustomerSearchResponse,
    response_model_by_alias=True,
    summary="Search customers",
)
def search_customers(
    keyword: Optional[str] = Query(None, description="Name / phone / email fragment"),
    vipTier: Optional[VipTierQuery] = Query(None, description="VipTier or ALL"),
    page: int = Query(1, ge=1, description="1-based page index"),
    pageSize: int = Query(20, ge=1, le=100, description="Page length (max 100)"),
    db: Session = Depends(get_db),
    _user=Depends(require_business_user),
) -> CustomerSearchResponse:
    """Default sort: name ASC, then id ASC. Filters run in SQL."""
    vip_tier = vipTier.value if vipTier is not None else None
    return CustomerService(db).search(
        keyword=keyword,
        vip_tier=vip_tier,
        page=page,
        page_size=pageSize,
    )


@router.get(
    "/export",
    summary="Export customers as CSV",
)
def export_customer_list(
    keyword: Optional[str] = Query(None, description="Name / phone / email fragment"),
    vipTier: Optional[VipTierQuery] = Query(None, description="VipTier or ALL"),
    db: Session = Depends(get_db),
    _user=Depends(require_business_user),
):
    """Same filters as GET /customers. page and pageSize are ignored. Members have no points balance."""
    vip_tier = vipTier.value if vipTier is not None else None
    return export_customers(db, keyword=keyword, vip_tier=vip_tier)


@router.post(
    "",
    response_model=Customer,
    response_model_by_alias=True,
    status_code=status.HTTP_201_CREATED,
    summary="Create customer",
)
def create_customer(
    body: CreateCustomerRequest,
    db: Session = Depends(get_db),
    user=Depends(require_business_user),
) -> Customer:
    return CustomerService(db).create(body, actor_name=str(user["name"]))


@router.get(
    "/{customerId}",
    response_model=Customer,
    response_model_by_alias=True,
    summary="Get customer by ID",
)
def get_customer(
    customerId: str = Path(..., description="Customer id"),
    db: Session = Depends(get_db),
    _user=Depends(require_business_user),
) -> Customer:
    return CustomerService(db).get_by_id(customerId)


@router.put(
    "/{customerId}",
    response_model=Customer,
    response_model_by_alias=True,
    summary="Update customer profile",
)
def update_customer(
    body: UpdateCustomerRequest,
    customerId: str = Path(..., description="Customer id"),
    db: Session = Depends(get_db),
    user=Depends(require_business_user),
) -> Customer:
    return CustomerService(db).update(customerId, body, actor_name=str(user["name"]))


@router.delete(
    "/{customerId}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete customer",
)
def delete_customer(
    customerId: str = Path(..., description="Customer id"),
    db: Session = Depends(get_db),
    _user=Depends(require_business_user),
) -> Response:
    CustomerService(db).delete(customerId)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class UpdateSpendingRequest(BaseModel):
    amount: int


@router.post(
    "/{customerId}/spending",
    response_model=OkResponse,
    summary="Update customer total spending",
)
def update_customer_spending(
    body: UpdateSpendingRequest,
    customerId: str = Path(..., description="Customer id"),
    db: Session = Depends(get_db),
    _user=Depends(require_business_user),
) -> OkResponse:
    CustomerService(db).add_spending(customerId, body.amount)
    return OkResponse()
