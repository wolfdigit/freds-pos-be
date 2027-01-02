# Customers — API Contract

HTTP contract for the five member-catalog endpoints. The YAML is [`../openapi.yaml`](../openapi.yaml). Where the contract narrows vs today’s FE, FE adapts later ([`05-fe-changes.md`](./05-fe-changes.md)).

Base path: `/api/v1`.

## Shared response: `Customer`

| Field | Type | Notes |
|-------|------|--------|
| `id` | string | Server-assigned PK; `cust-{uuid4}` without dashes |
| `name` | string | Required |
| `phone` | string | **Required.** Stored as the trimmed display value. UNIQUE on this raw `phone`. The API does **not** return `phoneNormalized`. |
| `email` | string \| `null` | **Optional.** Unique among non-null values after trim + lowercase. Valid email when set. Always present on the response; JSON `null` when unset |
| `vipTier` | `VipTier` | `Retail` \| `B` \| `A` \| `S` |
| `vipTierName` | string | Derived map from `vipTier` |
| `totalSpent` | integer | TWD ≥ 0; server-owned after create (always `0` on create) |
| `note` | string | **Optional string.** Omit or `""`. Not OpenAPI `nullable` |
| `createdAt` | string | Server-assigned ISO 8601 |
| `updatedAt` | string | Server-assigned ISO 8601; set on insert and every profile update |

**Not in the contract:** `rewardPoints`, `phoneNormalized`.

### Phone display, validation, and normalization

Write path (`POST` / `PUT`):

1. `phone` is required. Empty / whitespace-only is rejected.
2. Convert to halfwidth first: fullwidth digits `０-９`, fullwidth `＋－（）`, and ideographic space `U+3000` become their ASCII counterparts. Then validate the converted string.
3. Allowed characters after that conversion: ASCII digits, a leading `+` only, any Unicode whitespace (including NBSP `U+00A0`, treated like a space), `-`, and parentheses `()`. Letters and other symbols → `422` `CUSTOMER_PHONE_INVALID`.
4. Stored `phone` is the **trimmed input**. Hyphens and spaces the client sent are kept. Raw `phone` stays UNIQUE.
5. Internal `phone_normalized` (not in the JSON response) is the search / duplicate key:
   - fullwidth digits and `＋－（）` → halfwidth
   - strip Unicode whitespace, hyphens, parentheses
   - `+886` and `+886(0)` become a local number with a leading `0` (`+886912111222` → `0912111222`)
   - other country codes keep `+` and the country code (`+819012345678` stays `+819012345678`)

Uniqueness is two-step:

- Same trimmed display `phone` as another member → `409` `CUSTOMER_PHONE_DUPLICATE` with `exactMatch: true`. `confirmDuplicatePhone: true` does **not** allow this.
- Different display form, same `phone_normalized` → `409` with `exactMatch: false` and `existingCustomers`. Retry with `confirmDuplicatePhone: true` to proceed.
- Concurrent UNIQUE collisions on raw `phone` also return this `409`, not `500`.

### `VipTier` → `vipTierName` map

| `vipTier` | `vipTierName` |
|-----------|----------------|
| `S` | S 級特約經銷 |
| `A` | A 級批發經銷 |
| `B` | B 級批發經銷 |
| `Retail` | 零售客戶 (Retail) |

### Server-owned / response-only

Not on create or update request schemas: `id`, `createdAt`, `updatedAt`, `vipTierName`, `totalSpent`.

---

## `GET /customers` — `searchCustomers`

**Maps to:** `ICustomerService.searchCustomers`

Phone lookup for checkout bind uses this endpoint (`keyword` = phone fragment). There is **no** `GET /customers/by-phone/{phone}`.

Keyword phone matching uses `phone_normalized`: the query is normalized with the same rule as writes (`+886…` → local `0…`, separators stripped), then SQL `LIKE` against `phone_normalized`. Display `phone` is not the search key.

### Query parameters

| Name | Type | Default / missing | Behavior |
|------|------|-------------------|----------|
| `keyword` | string | empty / missing | No keyword filter |
| `vipTier` | `VipTier` \| `ALL` | missing or `ALL` | No VIP filter; otherwise exact match |
| `page` | integer ≥ 1 | `1` | 1-based page index |
| `pageSize` | integer 1–100 | `20` | Page length; `> 100` → `422` |

All filters run **in SQL** (`WHERE` + `ORDER BY` + `LIMIT`/`OFFSET`). Do not load the full table then filter in Python.

### Response `200` — `CustomerSearchResponse`

| Field | Type | Notes |
|-------|------|--------|
| `items` | `Customer[]` | Current page, sort `name ASC`, tie-break `id ASC` |
| `page` | integer | Echo of the request page (clamped to ≥ 1) |
| `pageSize` | integer | Echo of the request page size |
| `total` | integer | Total rows matching filters (not just this page) |

Empty page: `items: []`, `total` still set.

---

## `POST /customers` — `createCustomer`

**Required:** `name`, `phone`

**Optional:** `email` (omit / `null` → `NULL`), `vipTier` (default `Retail`), `note`, `confirmDuplicatePhone`

**Not in request schema:** `id`, `createdAt`, `updatedAt`, `vipTierName`, `totalSpent`, `rewardPoints`

### Create-time defaults

- `totalSpent: 0`
- `vipTierName` from the map; missing `vipTier` → `Retail`
- `createdAt` / `updatedAt` = UTC now
- `id` = `cust-{uuid4}` no dashes

### Validation

- `phone` omitted, `null`, or whitespace-only → `422` (required). Illegal characters or empty after normalize → `422` `CUSTOMER_PHONE_INVALID`.
- Store trimmed display `phone`. Exact display duplicate → `409` `CUSTOMER_PHONE_DUPLICATE` (`exactMatch: true`, `existingCustomers`). Normalized-only duplicate → `409` (`exactMatch: false`) unless `confirmDuplicatePhone: true`.
- `email` omitted, `null`, or whitespace-only → store `NULL` (not 422).
- Non-null email: trim + lowercase; invalid format → `422`; duplicate among non-null → `409` `CUSTOMER_EMAIL_DUPLICATE`.
- `name` required non-empty.

### Responses

| Status | Body |
|--------|------|
| `201` | `Customer` |
| `409` | `CUSTOMER_PHONE_DUPLICATE` (`exactMatch`, `existingCustomers`) or `CUSTOMER_EMAIL_DUPLICATE` |
| `422` | `CUSTOMER_PHONE_INVALID` or other validation errors |

---

## `GET /customers/{customerId}` — `getCustomerById`

| Status | Body |
|--------|------|
| `200` | `Customer` |
| `404` | `CUSTOMER_NOT_FOUND` |

---

## `PUT /customers/{customerId}` — `updateCustomer`

Partial: `name`, `phone`, `email`, `vipTier`, `note`, `confirmDuplicatePhone`

**Excluded:** `id`, `createdAt`, `updatedAt`, `vipTierName`, `totalSpent`, `rewardPoints`

Rules:

- Phone: omit → unchanged. `null` or whitespace → `422` `CUSTOMER_PHONE_INVALID` (`電話不可清空`). When the trimmed display value changes, apply the same validation and two-step duplicate rules as create.
- Email: omit → unchanged. `null` or whitespace → clear to `NULL`. Non-null must be valid unique (trim + lowercase).
- `vipTier` change: name derived on read.
- Never mutate `totalSpent` / `id` / `createdAt`. Bump `updatedAt`.
- `note`: optional string; omit → unchanged; `""` is a valid empty string.

| Status | Body |
|--------|------|
| `200` | `Customer` |
| `404` | `CUSTOMER_NOT_FOUND` |
| `409` | `CUSTOMER_PHONE_DUPLICATE` (`exactMatch`, `existingCustomers`) or email duplicate |
| `422` | `CUSTOMER_PHONE_INVALID` or other validation errors |

---

## `DELETE /customers/{customerId}` — `deleteCustomer`

Hard-delete. **FE API-only** this phase.

Unfinished order → `409` `CUSTOMER_HAS_UNFINISHED_ORDERS` (cannot fire until those tables exist). Terminal history: `SET NULL` + keep name/phone snapshots.

| Status | Body |
|--------|------|
| `204` | Empty |
| `404` | `CUSTOMER_NOT_FOUND` |
| `409` | `CUSTOMER_HAS_UNFINISHED_ORDERS` |

---

## Removed from this phase

| Path | Reason |
|------|--------|
| `GET /customers/by-phone/{phone}` | Phone lookup is `GET /customers?keyword=` |
| `POST /customers/{customerId}/reward-points` | No member `rewardPoints` |

---

## Errors

```json
{ "code": "CUSTOMER_NOT_FOUND", "message": "找不到指定的會員" }
```

Phone duplicate `409` body (from the handler; extra fields are omitted on other business errors):

```json
{
  "code": "CUSTOMER_PHONE_DUPLICATE",
  "message": "手機號碼已存在",
  "exactMatch": false,
  "existingCustomers": [{ "id": "cust-…", "name": "甲", "phone": "0912-333-444" }]
}
```

| HTTP | `code` | When |
|------|--------|------|
| `404` | `CUSTOMER_NOT_FOUND` | Missing `customerId` on get/update/delete |
| `409` | `CUSTOMER_PHONE_DUPLICATE` | Exact display `phone` (`exactMatch: true`, cannot confirm) or normalized-only duplicate (`exactMatch: false`, confirm with `confirmDuplicatePhone`) |
| `409` | `CUSTOMER_EMAIL_DUPLICATE` | Duplicate non-null lowercased email |
| `409` | `CUSTOMER_HAS_UNFINISHED_ORDERS` | Delete blocked (after checkout exists) |
| `422` | `CUSTOMER_PHONE_INVALID` | Illegal phone characters, empty phone after normalize, or update that clears phone |
| `422` | (FastAPI default) | Invalid body, empty name, malformed email, bad page/pageSize, invalid enums |

Auth: optional/dummy.

---

## OpenAPI

Keep [`../openapi.yaml`](../openapi.yaml) in sync with this file.

- Search returns `CustomerSearchResponse`; params `keyword`, `vipTier`, `page`, `pageSize`. Keyword phone matching uses the normalized key.
- No `by-phone`, no `reward-points`, no `rewardPoints` / `minPoints`.
- `phone` required on create and on the `Customer` response. `email` optional; OpenAPI 3.1 type `[string, null]` (always present on response, value may be `null`).
- Create/update accept optional `confirmDuplicatePhone`.
- `409` `CUSTOMER_PHONE_DUPLICATE` includes `exactMatch` and `existingCustomers` (`id`, `name`, `phone`).
- `422` `CUSTOMER_PHONE_INVALID` is a `BusinessErrorCode`.
- Do **not** add `phoneNormalized` to the `Customer` response schema.
- `note` optional `string` only — do **not** mark `nullable: true` / `null` in the type.
- `createdAt` and `updatedAt` on `Customer`.
- Do not add spending paths.
