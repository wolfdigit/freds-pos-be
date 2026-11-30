from datetime import date, datetime
from enum import Enum
from typing import List, Optional

from fastapi import APIRouter, Depends, Path, Query, status
from sqlalchemy.orm import Session

from src.api.deps import get_db, require_business_user
from src.schemas.inventory import (
    BatchInventoryAdjustRequest,
    CreateInventoryLocationRequest,
    CreateInventoryReceiptRequest,
    DeleteInventoryLocationRequest,
    DeleteInventoryLocationResponse,
    InventoryAdjustRequest,
    InventoryLocationDto,
    InventoryLocationStockSummary,
    InventoryLogPage,
    InventoryReceipt,
    InventoryTransferRequest,
    MoveAllStockRequest,
    OkResponse,
    UpdateInventoryLocationRequest,
)
from src.services.auth_service import Principal
from src.services.csv_exports import export_inventory_logs
from src.services.inventory_service import InventoryService

router = APIRouter()


class InventoryLogCategoryQuery(str, Enum):
    all = "all"
    receipt = "receipt"
    adjustment = "adjustment"
    checkout = "checkout"
    import_ = "import"


@router.get("/locations", response_model=List[InventoryLocationDto], response_model_by_alias=True)
def get_locations(db: Session = Depends(get_db), _user: Principal = Depends(require_business_user)):
    return InventoryService(db).get_locations()


@router.get(
    "/locations/summary",
    response_model=List[InventoryLocationStockSummary],
    response_model_by_alias=True,
    summary="Stock totals per inventory location",
)
def get_location_stock_summary(db: Session = Depends(get_db), _user: Principal = Depends(require_business_user)):
    return InventoryService(db).location_stock_summary()


@router.post("/locations", response_model=InventoryLocationDto, response_model_by_alias=True, status_code=status.HTTP_201_CREATED)
def create_location(
    body: CreateInventoryLocationRequest,
    db: Session = Depends(get_db),
    _user: Principal = Depends(require_business_user),
):
    return InventoryService(db).create_location(body)


@router.put("/locations/{locationId}", response_model=InventoryLocationDto, response_model_by_alias=True)
def update_location(
    body: UpdateInventoryLocationRequest,
    locationId: str = Path(...),
    db: Session = Depends(get_db),
    _user: Principal = Depends(require_business_user),
):
    return InventoryService(db).update_location(locationId, body)


@router.delete("/locations/{locationId}", response_model=DeleteInventoryLocationResponse, response_model_by_alias=True)
def delete_location(
    body: DeleteInventoryLocationRequest,
    locationId: str = Path(...),
    db: Session = Depends(get_db),
    _user: Principal = Depends(require_business_user),
):
    return InventoryService(db).delete_location(locationId, body)


@router.post("/transfers", response_model=OkResponse)
def transfer_stock(
    body: InventoryTransferRequest,
    db: Session = Depends(get_db),
    user: Principal = Depends(require_business_user),
):
    InventoryService(db).transfer(body, operator_name=user.name)
    return OkResponse()


@router.post("/transfers/all", response_model=OkResponse)
def move_all_stock(
    body: MoveAllStockRequest,
    db: Session = Depends(get_db),
    user: Principal = Depends(require_business_user),
):
    InventoryService(db).move_all(body, operator_name=user.name)
    return OkResponse()


@router.post("/adjustments", response_model=OkResponse)
def adjust_stock(
    body: InventoryAdjustRequest,
    db: Session = Depends(get_db),
    user: Principal = Depends(require_business_user),
):
    InventoryService(db).adjust(body, operator_name=user.name)
    return OkResponse()


@router.post("/batch-adjustments", response_model=OkResponse)
def batch_adjust(
    body: BatchInventoryAdjustRequest,
    db: Session = Depends(get_db),
    user: Principal = Depends(require_business_user),
):
    InventoryService(db).batch_adjust(body, operator_name=user.name)
    return OkResponse()


@router.post("/receipts", response_model=InventoryReceipt, response_model_by_alias=True, status_code=status.HTTP_201_CREATED)
def create_receipt(
    body: CreateInventoryReceiptRequest,
    db: Session = Depends(get_db),
    user: Principal = Depends(require_business_user),
):
    return InventoryService(db).create_receipt(body, operator_name=user.name)


def _resolved_log_category(
    category: Optional[InventoryLogCategoryQuery],
    type_filter: Optional[InventoryLogCategoryQuery],
) -> Optional[str]:
    """`type` is an alias of `category` (單據類型). When both are sent, category wins."""
    chosen = category if category is not None else type_filter
    return chosen.value if chosen is not None else None


@router.get(
    "/logs",
    response_model=InventoryLogPage,
    response_model_by_alias=True,
    summary="Search unified inventory operation logs",
)
def search_inventory_logs(
    category: Optional[InventoryLogCategoryQuery] = Query(
        None,
        description="Operation category: all | receipt | adjustment (includes transfers) | checkout | import",
    ),
    type_filter: Optional[InventoryLogCategoryQuery] = Query(
        None,
        alias="type",
        description="Alias of category (單據類型). When both are sent, category wins.",
    ),
    includeCheckout: bool = Query(
        True,
        description="Only when category is omitted or all: false excludes checkout sales/returns (checkout_order). Ignored for a specific category.",
    ),
    storeName: Optional[str] = Query(
        None,
        description="Filter logs touching any of this store's 3 bound locations. Blank = all. Unknown store = 404 STORE_NOT_FOUND",
    ),
    locationId: Optional[str] = Query(None),
    productId: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None),
    startDate: Optional[datetime] = Query(None),
    endDate: Optional[datetime] = Query(None),
    startBusinessDate: Optional[date] = Query(
        None,
        description="Taipei business day (YYYY-MM-DD), inclusive: createdAt >= that day 00:00 Asia/Taipei",
    ),
    endBusinessDate: Optional[date] = Query(
        None,
        description="Taipei business day (YYYY-MM-DD), inclusive: createdAt < the next day 00:00 Asia/Taipei",
    ),
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    _user: Principal = Depends(require_business_user),
):
    return InventoryService(db).search_logs(
        category=_resolved_log_category(category, type_filter),
        include_checkout=includeCheckout,
        store_name=storeName,
        location_id=locationId,
        product_id=productId,
        keyword=keyword,
        start_date=startDate,
        end_date=endDate,
        start_business_date=startBusinessDate,
        end_business_date=endBusinessDate,
        page=page,
        page_size=pageSize,
    )


@router.get(
    "/logs/export",
    summary="Export inventory logs as CSV",
)
def export_inventory_log_items(
    category: Optional[InventoryLogCategoryQuery] = Query(None),
    type_filter: Optional[InventoryLogCategoryQuery] = Query(None, alias="type"),
    includeCheckout: bool = Query(True),
    storeName: Optional[str] = Query(None),
    locationId: Optional[str] = Query(None),
    productId: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None),
    startDate: Optional[datetime] = Query(None),
    endDate: Optional[datetime] = Query(None),
    startBusinessDate: Optional[date] = Query(None),
    endBusinessDate: Optional[date] = Query(None),
    db: Session = Depends(get_db),
    _user: Principal = Depends(require_business_user),
):
    """Same filters as GET /inventory/logs, one row per log item. page and pageSize are ignored."""
    return export_inventory_logs(
        db,
        category=_resolved_log_category(category, type_filter),
        include_checkout=includeCheckout,
        store_name=storeName,
        location_id=locationId,
        product_id=productId,
        keyword=keyword,
        start_date=startDate,
        end_date=endDate,
        start_business_date=startBusinessDate,
        end_business_date=endBusinessDate,
    )
