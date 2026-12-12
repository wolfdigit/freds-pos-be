# CSV exports

Every export is `GET <list path>/export`. It uses the same auth as that list (`staff` must already have a store; `admin` may call it with no store). Query filters match the list. `page`, `pageSize`, `limit`, `offset`, and `cursor` are accepted and ignored: the file contains every matching row.

Response:

- `Content-Type: text/csv; charset=utf-8`
- UTF-8 BOM (`EF BB BF`)
- `Content-Disposition: attachment; filename*=UTF-8''<name>_<YYYYMMDD-HHmm>.csv`
- The clock in the filename is Asia/Taipei
- First row is the Traditional Chinese header below
- Timestamps are `YYYY-MM-DD HH:mm:ss` in Asia/Taipei
- A cell whose text starts with `=`, `+`, `-`, or `@` is prefixed with one `'`, except a plain negative number (`-3`, `-3.5`). Re-import strips that one quote when the remainder still starts with one of those four characters and is not a plain negative number
- Order numbers are `orderNumber`. Internal ids (`ord-`, `prod-`, `cust-`, `rcv-`, location ids) are not columns

| Export | Method and path | Filename prefix | Extra query |
| --- | --- | --- | --- |
| 銷售訂單 | `GET /api/v1/checkout/orders/export` | `銷售訂單` | `detail` is accepted and ignored |
| 商品庫存 | `GET /api/v1/products/export` | `商品庫存` | — |
| 庫存異動紀錄 | `GET /api/v1/inventory/logs/export` | `庫存異動紀錄` | — |
| 每日報表 | `GET /api/v1/checkout/reports/daily/export` | `每日報表` | `paymentMethod`, `cashierId` |
| 會員清單 | `GET /api/v1/customers/export` | `會員清單` | — |
| 門市商品清單 | `GET /api/v1/system/stores/{storeName}/products/export` | `門市商品清單_{storeName}` | — |

The reports page does not have its own list endpoint. It loads `GET /api/v1/checkout/orders` (`startDate`, `endDate`, `storeName`) and summarizes in the browser. The daily file is that summary.

`GET /api/v1/inventory/logs` accepts `type` as an alias of `category` (單據類型). When both are sent, `category` wins. The export accepts the same pair, plus `includeCheckout`.

## 銷售訂單

Same query as `GET /api/v1/checkout/orders`: `customerId`, `orderNumber`, `productId`, `keyword`, `productKeyword`, `startDate`, `endDate`, `businessDate`, `minAmount`, `maxAmount`, `status`, `storeName`, `paymentMethod`, `cashierId`. `businessDate` is a Taipei calendar day (`YYYY-MM-DD`) and is ANDed with `startDate` / `endDate`. `storeName`, `paymentMethod`, and `cashierId` may be repeated (OR within one parameter, AND across parameters). Omitted, blank, or `all` means every value. `__none__` matches nothing. Unknown store → `404 STORE_NOT_FOUND`. Unknown cashier id → `404 CASHIER_NOT_FOUND`.

`detail` may be omitted, `false`, or `true`. All three return the same file: one row per order line, newest order first, with the order fields repeated on every line. Filename prefix `銷售訂單`.

Order fields, repeated on each line: `訂單編號`, `建立時間`, `更新時間`, `門市`, `收銀員`, `建檔人員`, `更新人員`, `訂單狀態`, `會員姓名`, `會員電話`, `會員等級`, `商品小計(改價後)`, `手動改價折讓`, `點數折抵總額`, `運費`, `實收總額`, `付款方式`, `現金支付`, `中信轉帳`, `聯邦轉帳`, `信用卡付款`, `官網刷卡`, `LINE Pay`, `貨到付款`, `付款交易參考碼`, `曾更改付款方式`, `訂單退貨總件數`, `訂單備註`.

Line fields: `SKU`, `條碼`, `廠牌`, `比例`, `品名`, `數量`, `定價(改價前)`, `成交單價(改價後)`, `是否手動改價`, `改價原因`, `品項小計(改價後)`, `是否點數折抵`, `品項點數折抵金額`, `預購取貨`, `是否退貨列`, `已退貨數量`, `退貨回補庫存`, `退貨原因`, `原訂單編號`, `扣庫地點`, `品項備註`.

- 訂單狀態: `正常完成` / `部分已退款` / `已全額退款`
- 會員等級 is the bound customer's current tier (`普通` / `待觀察` / `封鎖`). Empty when the order has no `customerId`
- 付款方式 joins tenders with `、` (`現金支付 300、LINE Pay 200`). The seven amount columns are the same tenders split out. Legacy `credit_card` folds into `信用卡付款` and `bank_transfer` into `中信轉帳`
- 付款交易參考碼 joins non-empty `transactionRef` values with `、`
- 曾更改付款方式 is `是` when the order has a payment-change record
- 訂單退貨總件數 is `returnedQuantity` on this order's sale lines, plus the absolute quantity of its return lines
- 條碼 is the current product barcode, blank if the product is gone
- 品項點數折抵金額 is `(定價 − 成交單價) × 數量` when the line flag is set, otherwise `0`
- 預購取貨, 是否手動改價, 是否點數折抵, 是否退貨列 are `是` or `否`
- 退貨回補庫存 is empty on a sale line, `是` when a return restocks the sellable location, `否` when it does not
- 原訂單編號 is the earlier sale's `orderNumber`, never its internal id

## 商品庫存

Same query as `GET /api/v1/products`: `keyword`, `scale`, `brand`, `barcode`, `inInventoryOnly`, `loginStoreQuantityMin`, `loginStoreQuantityMax`, `locationId`, `locationQuantityMin`, `locationQuantityMax`, `totalInventoryMin`, `totalInventoryMax`, `allProducts`, `storeName`.

The login store (or `storeName`) still decides the product list and the login-store quantity filters.

`SKU`, `條碼`, `品名`, `廠牌`, `比例`, `規格`, `材質`, `顏色`, `門市定價`, `VIP價`, `狀態`, `備註`, then one column per inventory location (location name, `displayOrder` then id), then `總庫存`, `建檔時間`, `建檔人員`, `更新時間`, `更新人員`. A missing stock row is `0`. `VIP價` is blank when unset. 狀態 is `上架` or `已下架`. Sort is `sku` ascending.

## 庫存異動紀錄

Same query as `GET /api/v1/inventory/logs`: `category` or `type` (`all` | `receipt` | `adjustment` | `checkout` | `import`), `includeCheckout` (default `true`; `false` drops sales/returns only when the category is omitted or `all`), `storeName`, `locationId`, `productId`, `keyword`, `startDate`, `endDate`, `startBusinessDate`, `endBusinessDate`. Both business dates are inclusive Taipei calendar days.

One row per log item (not per location change), newest document first:

`單據類型`, `來源類型`, `時間`, `單號/訂單編號`, `門市`, `供應商`, `來源地點`, `目的地點`, `SKU`, `條碼`, `廠牌`, `品名`, `異動前數量`, `異動後數量`, `數量變化`, `整單總異動量`, `異動摘要`, `原因/備註`, `操作人`

- 單據類型: `進貨入庫`, `庫存調撥`, `匯入`, `結帳銷售`, `結帳退貨`, `庫存調整`
- 來源類型: `進貨`, `調整`, `調撥`, `結帳`, `匯入`
- 單號/訂單編號 is the checkout `orderNumber`. Other documents leave it blank. 門市 and 供應商 are blank when that document has none
- A transfer puts the negative location in 來源地點 and the positive location in 目的地點. 數量變化 is the number of units moved, and 異動前數量 / 異動後數量 are that source location. Other rows use the signed net change (a sale is negative, a return is positive) and that location's before / after
- 整單總異動量 is the document net. 異動摘要 is the item summary text

## 每日報表

Same order filters as `GET /api/v1/checkout/orders` (including `businessDate`, repeated `storeName`, repeated `paymentMethod`, and repeated `cashierId`). Tender values: `all` | `cash` | `bank_transfer_ctbc` | `bank_transfer_ubot` | `credit_card_physical` | `credit_card_online` | `line_pay` | `cod`. Omitted, blank, or `all` means every value. `__none__` matches nothing. `businessDate` alone emits that one day, including a zero row when it has no orders. A payment subset limits 營業額 / 訂單數 / 銷售件數 / 折讓 and the payment columns to orders that use any selected tender; 退貨 and 現金 stay on the store and cashier scope. `storeName` and `cashierId` limit every figure. Selecting no payment method (`__none__`) clears 退貨 and 現金 too.

One row per Asia/Taipei business date, oldest first. When both `startDate` and `endDate` are set and the span is at most 366 days, every date in that half-open range is included (empty days are zeros). `endDate` at Taipei midnight is exclusive.

`日期`, `門市`, `營業額`, `訂單數`, `銷售件數`, `折讓`, `點數折抵`, `運費總計`, `毛銷售額(改價前)`, `淨銷售件數`, `客單價`, `退貨件數`, `退貨單數`, `退貨金額`, `現金淨額`, `現金流入`, `現金流出`, `現金支付`, `中信轉帳`, `聯邦轉帳`, `信用卡付款`, `官網刷卡`, `LINE Pay`, `貨到付款`

- 日期 is `YYYY-MM-DD`. 門市 is the selected store names joined with `、`, `全部門市` when unrestricted, or `無門市` when `__none__`
- 營業額 / 訂單數 / 銷售件數 / 折讓 / 點數折抵 / 運費總計 / 毛銷售額(改價前) and the payment columns follow the reports page: with selected payment methods, only orders that use any of those tenders. 毛銷售額(改價前) is `originalPrice × quantity` on positive lines
- 淨銷售件數 is 銷售件數 minus 退貨件數. 客單價 is 營業額 / 訂單數 rounded half away from zero, or blank when 訂單數 is 0
- 退貨件數 / 退貨單數 / 退貨金額 / 現金淨額 / 現金流入 / 現金流出 ignore `paymentMethod` (the on-screen “全天” figures) but still honor the other filters
- Payment columns are tender sums. `credit_card` folds into `信用卡付款` and `bank_transfer` into `中信轉帳`

## 會員清單

Same query as `GET /customers`: `keyword`, `vipTier`. Sort is name, then id.

`姓名`, `電話`, `信箱`, `會員等級`, `累積消費`, `備註`, `建檔時間`, `建檔人員`, `更新時間`, `更新人員`, `訂單數`, `退貨單數`, `最近消費時間`, `最後消費門市`

There is no points balance on a member (`rewardPoints` is not stored), so there is no 點數 column. 累積消費 is `totalSpent`. 會員等級 is the display name (`普通`, `待觀察`, `封鎖`). 訂單數 counts this member's sales orders (an order with at least one positive line); a pure return order (every line negative) is not counted. 退貨單數 counts this member's orders with a negative line. 最近消費時間 and 最後消費門市 come from that member's newest order. Walk-in orders are not included. Empty when the member has no orders.

## 門市商品清單

Same query as `GET /api/v1/system/stores/{storeName}/products`: `keyword`, `inList`.

Columns are the import fields, so the file can be edited and posted back to `POST /api/v1/system/stores/{storeName}/products/import`:

The first seven columns are the import fields. Columns after them are extra catalog data and are ignored on import:

`商品編號`, `商品名稱`, `售價1`, `條碼`, `品牌`, `是否庫存`, `庫存量`, `比例`, `規格`, `材質`, `顏色`, `VIP價`, `門市現有庫存`, `總庫存`, `狀態`, `備註`, `建檔時間`, `更新時間`

`商品編號` / `商品名稱` / `售價1` / `條碼` / `是否庫存` / `庫存量` are the Excel headers the importer already recognizes. `品牌` is the import row's `brand` (the Excel file gets brand from a separate category sheet; this column carries it directly). 門市現有庫存 is the quantity at the store's sellable location. 總庫存 sums every location.

`庫存量` is `0` and `是否庫存` is `1`. Import adds `quantity` to the sellable location, so importing this file unchanged does not move stock. Pass `inList=true` to export only the current list; importing that file does not add unlisted products. To change a price, edit `售價1` and import with `overwriteExisting=true`. Strip one leading `'` from a cell before import when it was added for formula escaping.
