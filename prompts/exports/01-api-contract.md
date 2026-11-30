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
| 銷售訂單 | `GET /api/v1/checkout/orders/export` | `銷售訂單` | `detail` omitted or `false` |
| 訂單明細 | `GET /api/v1/checkout/orders/export?detail=true` | `訂單明細` | `detail=true` |
| 商品庫存 | `GET /api/v1/products/export` | `商品庫存` | — |
| 庫存異動紀錄 | `GET /api/v1/inventory/logs/export` | `庫存異動紀錄` | — |
| 每日報表 | `GET /api/v1/checkout/reports/daily/export` | `每日報表` | `paymentMethod` |
| 會員清單 | `GET /api/v1/customers/export` | `會員清單` | — |
| 門市商品清單 | `GET /api/v1/system/stores/{storeName}/products/export` | `門市商品清單_{storeName}` | — |

The reports page does not have its own list endpoint. It loads `GET /api/v1/checkout/orders` (`startDate`, `endDate`, `storeName`) and summarizes in the browser. The daily file is that summary.

`GET /api/v1/inventory/logs` accepts `type` as an alias of `category` (單據類型). When both are sent, `category` wins. The export accepts the same pair, plus `includeCheckout`.

## 銷售訂單

Same query as `GET /api/v1/checkout/orders`: `customerId`, `orderNumber`, `productId`, `keyword`, `productKeyword`, `startDate`, `endDate`, `businessDate`, `minAmount`, `maxAmount`, `status`, `storeName`. `businessDate` is a Taipei calendar day (`YYYY-MM-DD`) and is ANDed with `startDate` / `endDate`.

One row per order, newest first:

`訂單編號`, `時間`, `門市`, `收銀員`, `會員`, `電話`, `金額`, `商品小計`, `折讓`, `點數折抵`, `運費`, `付款方式`, `退貨狀態`, `退貨件數`, `備註`

- 會員 is `散客` when the order has no member name
- 付款方式 joins tenders with `、`, using the report labels: `現金`, `轉帳(中信)`, `轉帳(聯邦)`, `信用卡`, `官網刷卡`, `LINE Pay`, `貨到付款`, then the amount (`現金 300`)
- 退貨狀態: `正常完成` / `部分已退款` / `已全額退款`
- 退貨件數 is the sum of absolute quantities on negative lines

## 訂單明細

`detail=true`. Same filters. One row per order line, orders newest first:

`訂單編號`, `時間`, `門市`, `會員`, `SKU`, `條碼`, `品名`, `數量`, `單價`, `小計`, `點數折抵`, `預購取貨`, `退貨`

- 條碼 comes from the current product row (blank if that product is gone)
- 點數折抵 is `(原價 − 單價) × 數量` when the line flag is set, otherwise `0`
- 預購取貨 and 退貨 are `是` or `否` (退貨 is `是` when quantity is negative)

## 商品庫存

Same query as `GET /api/v1/products`: `keyword`, `scale`, `brand`, `barcode`, `inInventoryOnly`, `loginStoreQuantityMin`, `loginStoreQuantityMax`, `locationId`, `locationQuantityMin`, `locationQuantityMax`, `totalInventoryMin`, `totalInventoryMax`, `allProducts`, `storeName`.

The login store (or `storeName`) still decides the product list and the login-store quantity filters.

`SKU`, `條碼`, `品名`, `廠牌`, `比例`, `門市定價`, then one column per inventory location (location name, `displayOrder` then id), then `合計` (`totalInventory`). A missing stock row is `0`. Sort is `sku` ascending.

## 庫存異動紀錄

Same query as `GET /api/v1/inventory/logs`: `category` or `type` (`all` | `receipt` | `adjustment` | `checkout` | `import`), `includeCheckout` (default `true`; `false` drops sales/returns only when the category is omitted or `all`), `storeName`, `locationId`, `productId`, `keyword`, `startDate`, `endDate`, `startBusinessDate`, `endBusinessDate`. Both business dates are inclusive Taipei calendar days.

One row per log item (not per location change), newest document first:

`單據類型`, `時間`, `單號/訂單編號`, `來源地點`, `目的地點`, `SKU`, `品名`, `數量變化`, `原因`, `操作人`

- 單據類型: `進貨入庫`, `庫存調撥`, `匯入`, `結帳銷售`, `結帳退貨`, `庫存調整`
- 單號/訂單編號 is the checkout `orderNumber`. Other documents leave it blank
- A transfer puts the negative location in 來源地點 and the positive location in 目的地點. 數量變化 is the number of units moved. Other rows use the signed net change (a sale is negative, a return is positive)

## 每日報表

Same order filters as `GET /api/v1/checkout/orders` (including `businessDate`), plus `paymentMethod`: `all` | `cash` | `bank_transfer_ctbc` | `bank_transfer_ubot` | `credit_card_physical` | `credit_card_online` | `line_pay` | `cod`. Omitted is the same as `all`. `businessDate` alone emits that one day, including a zero row when it has no orders.

One row per Asia/Taipei business date, oldest first. When both `startDate` and `endDate` are set and the span is at most 366 days, every date in that half-open range is included (empty days are zeros). `endDate` at Taipei midnight is exclusive.

`日期`, `門市`, `營業額`, `訂單數`, `銷售件數`, `折讓`, `點數折抵`, `退貨件數`, `退貨單數`, `退貨金額`, `現金淨額`, `現金流入`, `現金流出`, `現金`, `轉帳(中信)`, `轉帳(聯邦)`, `信用卡`, `官網刷卡`, `LINE Pay`, `貨到付款`

- 日期 is `YYYY-MM-DD`. 門市 is `storeName`, or `全部門市`
- 營業額 / 訂單數 / 銷售件數 / 折讓 / 點數折抵 and the payment columns follow the reports page: with a `paymentMethod`, only orders that use that tender
- 退貨件數 / 退貨單數 / 退貨金額 / 現金淨額 / 現金流入 / 現金流出 ignore `paymentMethod` (the on-screen “全天” figures) but still honor the other filters
- Payment columns are tender sums. `credit_card` folds into `信用卡` and `bank_transfer` into `轉帳(中信)`

## 會員清單

Same query as `GET /customers`: `keyword`, `vipTier`. Sort is name, then id.

`姓名`, `電話`, `信箱`, `會員等級`, `累積消費`, `備註`, `建檔時間`, `建檔人員`, `更新時間`, `更新人員`

There is no points balance on a member (`rewardPoints` is not stored), so there is no 點數 column. 累積消費 is `totalSpent`. 會員等級 is the display name (`普通`, `待觀察`, `封鎖`).

## 門市商品清單

Same query as `GET /api/v1/system/stores/{storeName}/products`: `keyword`, `inList`.

Columns are the import fields, so the file can be edited and posted back to `POST /api/v1/system/stores/{storeName}/products/import`:

`商品編號`, `商品名稱`, `售價1`, `條碼`, `品牌`, `是否庫存`, `庫存量`

`商品編號` / `商品名稱` / `售價1` / `條碼` / `是否庫存` / `庫存量` are the Excel headers the importer already recognizes. `品牌` is the import row's `brand` (the Excel file gets brand from a separate category sheet; this column carries it directly).

`庫存量` is `0` and `是否庫存` is `1`. Import adds `quantity` to the sellable location, so importing this file unchanged does not move stock. Pass `inList=true` to export only the current list; importing that file does not add unlisted products. To change a price, edit `售價1` and import with `overwriteExisting=true`. Strip one leading `'` from a cell before import when it was added for formula escaping.
