"""下架／重新上架：GET /products 的 status 篩選、重新上架不衝突、結帳阻擋、匯出一致。"""

import csv
import io

from tests.test_checkout_payments import _ready, _sale_body
from tests.test_product_pagination import _create, _get


def _skus(body) -> list[str]:
    return [row["sku"] for row in body["items"]]


def _set_status(client, headers, product_id: str, status: str):
    return client.put(f"/api/v1/products/{product_id}", json={"status": status}, headers=headers)


def test_status_filter_lists_listed_delisted_or_all(client, google_jwks):
    headers, _product_id = _ready(client, google_jwks, "SKU-A")
    delisted = _create(client, headers, "SKU-B")
    _create(client, headers, "SKU-C")
    assert _set_status(client, headers, delisted, "deleted").status_code == 200

    assert _skus(_get(client, headers)) == ["SKU-A", "SKU-C"]
    assert _skus(_get(client, headers, status="active")) == ["SKU-A", "SKU-C"]
    gone = _get(client, headers, status="deleted")
    assert _skus(gone) == ["SKU-B"]
    assert gone["total"] == 1
    assert gone["items"][0]["status"] == "deleted"
    assert gone["items"][0]["deleted"] is True
    assert _skus(_get(client, headers, status="all")) == ["SKU-A", "SKU-B", "SKU-C"]
    assert client.get("/api/v1/products", params={"status": "bogus"}, headers=headers).status_code == 422


def test_status_filter_combines_with_keyword_and_barcode(client, google_jwks):
    headers, _product_id = _ready(client, google_jwks, "SKU-A")
    delisted = _create(client, headers, "SKU-OLD", barcode="4711")
    _create(client, headers, "SKU-NEW", barcode="4711")
    assert _set_status(client, headers, delisted, "deleted").status_code == 200

    assert _skus(_get(client, headers, barcode="4711")) == ["SKU-NEW"]
    assert _skus(_get(client, headers, barcode="4711", status="deleted")) == ["SKU-OLD"]
    assert _skus(_get(client, headers, keyword="OLD", status="all")) == ["SKU-OLD"]
    assert _skus(_get(client, headers, keyword="OLD")) == []


def test_delist_and_relist_round_trip_keeps_the_sku_and_never_collides(client, google_jwks):
    headers, product_id = _ready(client, google_jwks, "SKU-A")
    assert _set_status(client, headers, product_id, "deleted").status_code == 200

    # SKU 全域唯一（含已下架）：已下架的貨號不能被新商品佔走，所以重新上架不會撞貨號。
    again = client.post(
        "/api/v1/products",
        json={"sku": "SKU-A", "barcode": "1", "brand": "B", "name": "車", "listPrice": 1},
        headers=headers,
    )
    assert again.status_code == 409
    assert again.json()["code"] == "PRODUCT_SKU_DUPLICATE"

    relisted = _set_status(client, headers, product_id, "active")
    assert relisted.status_code == 200
    assert relisted.json()["status"] == "active"
    assert relisted.json()["deleted"] is False
    assert _skus(_get(client, headers)) == ["SKU-A"]
    assert _get(client, headers, status="deleted")["total"] == 0
    # 重複送出也沒事。
    assert _set_status(client, headers, product_id, "active").status_code == 200


def test_relist_is_allowed_even_when_the_barcode_matches_a_listed_product(client, google_jwks):
    headers, _product_id = _ready(client, google_jwks, "SKU-A")
    first = _create(client, headers, "SKU-1", barcode="4711")
    _create(client, headers, "SKU-2", barcode="4711")
    assert _set_status(client, headers, first, "deleted").status_code == 200
    assert _set_status(client, headers, first, "active").status_code == 200
    assert _skus(_get(client, headers, barcode="4711")) == ["SKU-1", "SKU-2"]


def test_delisted_product_cannot_be_sold_until_relisted(client, google_jwks):
    headers, product_id = _ready(client, google_jwks, "SKU-SALE")
    assert _set_status(client, headers, product_id, "deleted").status_code == 200
    blocked = client.post(
        "/api/v1/checkout/orders",
        json=_sale_body(product_id, "cash", "現金"),
        headers={**headers, "X-Idempotency-Key": "idem-delisted"},
    )
    assert blocked.status_code == 404, blocked.text
    assert blocked.json()["code"] == "PRODUCT_NOT_FOUND"

    assert _set_status(client, headers, product_id, "active").status_code == 200
    sold = client.post(
        "/api/v1/checkout/orders",
        json=_sale_body(product_id, "cash", "現金"),
        headers={**headers, "X-Idempotency-Key": "idem-relisted"},
    )
    assert sold.status_code == 201, sold.text


def test_product_export_follows_the_status_filter(client, google_jwks):
    headers, _product_id = _ready(client, google_jwks, "SKU-A")
    delisted = _create(client, headers, "SKU-B")
    assert _set_status(client, headers, delisted, "deleted").status_code == 200

    def exported(**params) -> list[list[str]]:
        response = client.get("/api/v1/products/export", params=params, headers=headers)
        assert response.status_code == 200, response.text
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
        header = rows[0]
        return [[row[0], row[header.index("狀態")]] for row in rows[1:]]

    assert exported() == [["SKU-A", "上架"]]
    assert exported(status="deleted") == [["SKU-B", "已下架"]]
    assert exported(status="all") == [["SKU-A", "上架"], ["SKU-B", "已下架"]]
