# Inventory — API Contract

Prefix `/api/v1`. Amounts and quantities are integers. A business failure uses `BusinessError` (`code` + `message`). The operator comes from the login session. A cashier name in the body is ignored.

`staff` and `admin` may both read and write inventory. `staff` must already have selected a store (`403` `AUTH_STORE_REQUIRED` otherwise). `admin` may do the same with no store selected. Creating, deleting, and rebinding stores stays admin-only. Unauthenticated calls stay `401`.

## Store binding

`POST /system/stores` and `PUT /system/stores/{storeName}` both require:

| Field | Required | Notes |
| --- | --- | --- |
| `name` | create only | New store name |
| `inventoryLocationId` | yes | Existing location for normal goods |
| `returnedInventoryLocationId` | yes | Existing location for returned goods |
| `preorderInventoryLocationId` | no | Existing location for preorder stock. Create: omitted → 預購保留. Update: omitted → unchanged. |

An unknown location id is `404` `LOCATION_NOT_FOUND`; an unknown `{storeName}` on `PUT` is `404` `STORE_NOT_FOUND`. The same id may be sent for both bindings. There is no `newLocation` field, and the server does not create a location during store create. `PUT /system/stores/{storeName}` is admin-only.

`GET /system/stores` and `GET /auth/stores` include `inventoryLocationId`, `inventoryLocationName`, `returnedInventoryLocationId`, `returnedInventoryLocationName`, `preorderInventoryLocationId`, and `preorderInventoryLocationName`.

A typed location name on `POST /inventory/locations` or a rename is trimmed first. After trimming it must be at most 64 characters. A longer name is a `422` validation error (`detail`, not `BusinessError`). That width matches `product_stock.location_name` before the column was widened, so `alembic downgrade` can narrow the copied name. The stored columns stay wider. A trimmed name must not match an existing name. A match is `409` `LOCATION_NAME_TAKEN`.

## Stock locations

### `GET /inventory/locations`

Returns every location. Order by `displayOrder`, then `id`. The list is not filtered by the login store. An admin with no selected store can call it, including before the first store exists, and use the ids on `POST /system/stores`.

| Field | Type | Notes |
| --- | --- | --- |
| `id` | string | |
| `name` | string | Unique |
| `icon` | string | |
| `isDefault` | boolean | |
| `displayOrder` | number | |
| `storeNames` | string[] | Stores that use this id as `inventoryLocationId` |
| `returnedStoreNames` | string[] | Stores that use this id as `returnedInventoryLocationId` |
| `preorderStoreNames` | string[] | Stores that use this id as `preorderInventoryLocationId` |
| `systemRole` | `company` \| `preorder` \| `defective` \| null | System locations cannot be deleted |

There is no `isActive` field.

### `GET /inventory/locations/summary`

Stock totals per location, computed with one `GROUP BY` in SQL, for the settings page. Every location is listed, in the same order as `GET /inventory/locations`; a location with no rows is all zero.

| Field | Type | Notes |
| --- | --- | --- |
| `locationId` | string | |
| `locationName` | string | |
| `totalQuantity` | number | Signed sum of `quantity` over products that are not `deleted` (the products `GET /products` lists) |
| `productCount` | number | Not-deleted products whose `quantity` here is not `0` (negatives count) |
| `hasNonZeroStock` | boolean | Any row here is not `0`, deleted products included. This is the `LOCATION_NOT_EMPTY` rule of `DELETE /inventory/locations/{locationId}` |

### `POST /inventory/locations` and `PUT /inventory/locations/{locationId}`

`name` is required on create. Optional `icon` and `displayOrder`. Creating a location does not bind a store. `name` is trimmed and then limited to 64 characters on create and on rename.

### `DELETE /inventory/locations/{locationId}`

Body: optional `rebindToLocation`. This call does not move quantity.

`409` `SYSTEM_LOCATION` for a system location. `409` `LAST_LOCATION` when this is the only location. `409` `LOCATION_NOT_EMPTY` when any quantity is not exactly `0`. A negative quantity blocks the delete. Transfer it or set it to `0` first. A returned location may be set to a negative quantity with the same adjustment calls.

When every quantity is `0` or missing and another location exists, each store that used this id for normal goods, returned goods, or both is bound to `rebindToLocation` on that same role. The field is required in this case and must be a different existing location. The same location may then hold both roles. A missing or invalid target is `400` `INVALID_LOCATION_TRANSFER`. The response `reboundStoreNames` lists `{ name, binding, inventoryLocationId }` where `binding` is `normal` or `returned`.

If a store mapping still lands after the locks, the delete rolls back and returns `409` `INVENTORY_LOCATION_IN_USE`.

## Product inventory

`inventories[]` has one entry per location:

| Field | Notes |
| --- | --- |
| `location` | Location id |
| `locationName` | |
| `quantity` | That location's quantity. A missing row is `0`. May be negative. |

`totalInventory` sums `quantity` at every location, including warehouses, returned locations, and negatives. `inInventoryOnly` keeps products whose `totalInventory` is greater than `0`. `loginStoreQuantity` is the session store's normal location. `loginStoreReturnedQuantity` is the session store's returned location. Both are `null` when the session has no selected store. With a store selected, a missing row is `0` and the value may be negative. Product create accepts no quantities.

## `POST /inventory/receipts`

Adds quantity at `locationId`. Repeated lines for the same product add together. Optional `supplier` and `note`. Deleted products can still be received. Each line is stored as an `inventory_movement` with `type=receipt`, plus `sku`, `name`, and `location_name`.

## `POST /inventory/transfers`

| Field | Required | Notes |
| --- | --- | --- |
| `productId` | yes | |
| `fromLocation` | yes | |
| `toLocation` | yes | Must differ |
| `quantity` | yes | Integer ≥ 1 |
| `reason` | no | |

A short source is `409` `INSUFFICIENT_INVENTORY`. There is no partial move.

## `POST /inventory/transfers/all`

`fromLocation`, `toLocation`, optional `reason`. Every row whose quantity is not `0` moves, including negatives. The source location and its store bindings stay.

## `POST /inventory/adjustments`

| Field | Required | Notes |
| --- | --- | --- |
| `productId` | yes | |
| `location` | yes | |
| `newQuantity` | yes | Absolute. May be negative. |
| `reason` | yes | Blank is rejected |

## `POST /inventory/batch-adjustments`

Each `changes[]` entry sets one location to `newQty`. `note` is optional; omitted or blank text is stored as null. `operatorName` and `timestamp` are ignored; the server uses the session operator and the server clock. One bad row rolls the whole batch back.

## `GET /inventory/logs`

Unified paginated operation log replacing `GET /inventory/movements`, `GET /inventory/adjustments/logs`, and `GET /inventory/receipts`. Groups `inventory_movement` rows by `(source_type, source_id)` newest first, returning product-grouped `items[].changes[]` (`oldQty`, `newQty`, `diff`).

Filters:
- `category`: `all` | `receipt` | `adjustment` (includes `adjustment` and `transfer`) | `checkout` (`checkout_order`) | `import` (store product import)
- `type`: alias of `category`. When both are sent, `category` wins
- `includeCheckout` (default `true`): only with `category` omitted or `all`; `false` excludes sales/returns (`checkout_order`) before paging
- `storeName`: operations touching any of this store's 3 bound locations (`inventoryLocationId`, `returnedInventoryLocationId`, `preorderInventoryLocationId`); blank = all; unknown store = `404` `STORE_NOT_FOUND`
- `locationId`: operations touching this location (full `items[].changes[]` across all locations in the operation are still returned)
- `productId`: operations touching this product (full operation items are still returned)
- `keyword`: case-insensitive match on SKU, normalized SKU, product name, barcode, brand, `orderNumber`, `branchName`, `supplier`, `note`/`reason`, `operatorName`, or `sourceId`
- `startDate` (`>=`), `endDate` (`<`); ISO 8601, converted to UTC (no offset = UTC)
- `startBusinessDate`, `endBusinessDate` (`YYYY-MM-DD`, both inclusive): Taipei business days, `>=` start day 00:00 `Asia/Taipei` and `<` the day after the end day 00:00 `Asia/Taipei`
- `page` (default 1), `pageSize` (default 20, max 100)

Each `InventoryLog` carries `id`, `category`, `sourceType` (`receipt` | `adjustment` | `transfer` | `checkout_order` | `import`), `createdAt`, `operatorName`, `totalQtyChange`, `note`, `orderNumber`, `branchName`, `supplier`, and `items[]`.

`GET /inventory/logs/export` writes those items as CSV. See [`../exports/01-api-contract.md`](../exports/01-api-contract.md).

## Checkout stock

1. Lock locations (id order), then the login store, once per order. Every line reuses those locks until the transaction ends.
2. A positive line deducts `inventoryLocationId`. The result may be negative. The line snapshots that location.
3. A negative line with `restock` omitted or `true` adds the count to `inventoryLocationId` and snapshots that location.
4. `restock: false` adds the count to `returnedInventoryLocationId` and snapshots that location. A return always changes quantity.
5. A positive line with `preorderPickup: true` deducts `preorderInventoryLocationId` instead of `inventoryLocationId` and snapshots that location.

There is no condition-change endpoint.
