"""開新門市用的「匯入門市商品清單」：Excel 由前端解析成列，後端驗證後一次寫入。"""

from typing import List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field

# 一次匯入最多幾列（不含前端已略過的空白列）。
MAX_IMPORT_ROWS = 5000

# 前端送來的儲存格原始值：數字欄位交給後端檢查，才能逐列回報錯誤而不是整包 422。
CellValue = Optional[Union[int, float, str]]

ImportRowAction = Literal["create", "update", "unchanged", "skip", "error"]
ImportDiffField = Literal["name", "listPrice", "brand", "barcode"]


class StoreProductImportRow(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    # Excel 原始列號（含表頭那一列），錯誤訊息用。
    row_number: int = Field(..., alias="rowNumber", ge=1)
    sku: CellValue = None
    name: CellValue = None
    list_price: CellValue = Field(None, alias="listPrice")
    barcode: CellValue = None
    # 前端用類別對照表換好的最終品牌字串。
    brand: CellValue = None
    # 是否庫存：1 / 0；空白視為 1。
    is_inventory: CellValue = Field(None, alias="isInventory")
    quantity: CellValue = None
    # 單列覆蓋設定；沒給時用整批的 overwriteExisting。
    overwrite: Optional[bool] = None
    # 前端解析時發現的問題（例如公式查無商品顯示「X」、公式沒有計算結果），一律當這一列的錯誤。
    parse_errors: List[str] = Field(default_factory=list, alias="parseErrors", max_length=20)


class StoreProductImportRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    dry_run: bool = Field(True, alias="dryRun")
    file_name: Optional[str] = Field(None, alias="fileName", max_length=200)
    # 既有商品（貨號完全相同）是否以檔案的名稱、售價、品牌、條碼覆蓋。
    overwrite_existing: bool = Field(False, alias="overwriteExisting")
    rows: List[StoreProductImportRow] = Field(..., min_length=1, max_length=MAX_IMPORT_ROWS)


class StoreProductImportExisting(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    product_id: str = Field(..., alias="productId")
    sku: str
    name: str
    list_price: int = Field(..., alias="listPrice")
    brand: str
    barcode: str


class StoreProductImportRowResult(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    row_number: int = Field(..., alias="rowNumber")
    sku: Optional[str] = None
    name: Optional[str] = None
    brand: Optional[str] = None
    barcode: Optional[str] = None
    list_price: Optional[int] = Field(None, alias="listPrice")
    action: ImportRowAction
    product_id: Optional[str] = Field(None, alias="productId")
    existing: Optional[StoreProductImportExisting] = None
    # 檔案與既有商品不同的欄位（不論是否覆蓋都會列出）。
    diffs: List[ImportDiffField] = Field(default_factory=list)
    overwrite: bool = False
    in_list_before: bool = Field(False, alias="inListBefore")
    is_inventory: bool = Field(True, alias="isInventory")
    # 要加到門市可售庫存點的數量；0 表示不寫庫存。
    quantity: int = 0
    old_qty: Optional[int] = Field(None, alias="oldQty")
    new_qty: Optional[int] = Field(None, alias="newQty")
    errors: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)


class StoreProductImportSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    total_rows: int = Field(..., alias="totalRows")
    created: int
    updated: int
    unchanged: int
    skipped: int
    error_rows: int = Field(..., alias="errorRows")
    warning_rows: int = Field(..., alias="warningRows")
    list_added: int = Field(..., alias="listAdded")
    stock_rows: int = Field(..., alias="stockRows")
    total_quantity: int = Field(..., alias="totalQuantity")


class StoreProductImportBrand(BaseModel):
    """檔案用到的品牌：是否已存在，以及寫法相近（不分大小寫、忽略空白符號、互相包含）的既有品牌。"""

    model_config = ConfigDict(populate_by_name=True)

    brand: str
    exists: bool
    suggestions: List[str] = Field(default_factory=list)


class StoreProductImportResult(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    store_name: str = Field(..., alias="storeName")
    location_id: str = Field(..., alias="locationId")
    location_name: str = Field(..., alias="locationName")
    dry_run: bool = Field(..., alias="dryRun")
    # 有寫入資料庫時為 true；正式匯入但有錯誤列時為 false（整批不寫）。
    committed: bool
    file_name: Optional[str] = Field(None, alias="fileName")
    overwrite_existing: bool = Field(..., alias="overwriteExisting")
    product_scope_before: Literal["all", "list"] = Field(..., alias="productScopeBefore")
    product_scope_after: Literal["all", "list"] = Field(..., alias="productScopeAfter")
    # 庫存異動紀錄的單據 id（source_type = import）；沒有任何庫存異動時為 null。
    log_id: Optional[str] = Field(None, alias="logId")
    summary: StoreProductImportSummary
    brands: List[StoreProductImportBrand] = Field(default_factory=list)
    rows: List[StoreProductImportRowResult]
