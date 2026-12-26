"""查原單退貨：純退貨單不可作為原單，換貨單只有正數量的購買列可以退。"""

from tests.test_daily_report import _checkout, _product, _ready
from tests.test_returns_rework import ORDERS, _post, _return_line, _sale


def _page(client, headers, **params) -> dict:
    response = client.get(ORDERS, params={"pageSize": 100, **params}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _setup(client, google_jwks):
    headers, _token = _ready(client, google_jwks)
    car = _product(client, headers, "SKU-LOOKUP-1000", 1000)
    sale = _sale(client, headers, car, 1000, qty=3)
    linked_return = _checkout(client, headers, {
        "items": [_return_line(sale)],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -1000}],
    })
    unlinked_return = _checkout(client, headers, {
        "items": [{"productId": car, "quantity": -1}],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -1000}],
    })
    exchange = _checkout(client, headers, {
        "items": [_return_line(sale), {"productId": car, "quantity": 1}],
        "payments": [{"type": "cash", "name": "現金", "amount": 0}],
    })
    assert linked_return["kind"] == "return"
    assert unlinked_return["kind"] == "return"
    assert exchange["kind"] == "exchange"
    return headers, car, sale, linked_return, unlinked_return, exchange


def test_returnable_only_excludes_pure_return_orders(client, google_jwks):
    headers, _car, sale, linked_return, unlinked_return, exchange = _setup(client, google_jwks)

    everything = _page(client, headers)
    assert {row["id"] for row in everything["items"]} == {
        sale["id"], linked_return["id"], unlinked_return["id"], exchange["id"],
    }
    assert everything["total"] == 4

    lookup = _page(client, headers, returnableOnly="true")
    ids = {row["id"] for row in lookup["items"]}
    assert ids == {sale["id"], exchange["id"]}
    assert lookup["total"] == 2
    # 換貨單仍在清單中，且保留正數量的購買列。
    exchange_row = next(row for row in lookup["items"] if row["id"] == exchange["id"])
    assert any(item["quantity"] > 0 for item in exchange_row["items"])


def test_returnable_only_total_and_pages_ignore_return_orders(client, google_jwks):
    headers, _car, sale, _linked, _unlinked, exchange = _setup(client, google_jwks)
    seen = []
    for page in (1, 2):
        body = _page(client, headers, returnableOnly="true", page=page, pageSize=1)
        assert body["total"] == 2
        seen.extend(row["id"] for row in body["items"])
    assert sorted(seen) == sorted([sale["id"], exchange["id"]])


def test_returnable_only_combines_with_order_number_search(client, google_jwks):
    headers, _car, _sale, linked_return, _unlinked, _exchange = _setup(client, google_jwks)
    body = _page(client, headers, returnableOnly="true", orderNumber=linked_return["orderNumber"])
    assert body["items"] == []
    assert body["total"] == 0
    # 不帶參數時報表／歷史查詢行為不變。
    body = _page(client, headers, orderNumber=linked_return["orderNumber"])
    assert [row["id"] for row in body["items"]] == [linked_return["id"]]


def _line_of(order: dict, positive: bool) -> dict:
    return next(item for item in order["items"] if (item["quantity"] > 0) == positive)


def _return_against(client, headers, order: dict, item: dict):
    return _post(client, headers, {
        "items": [{
            "productId": item["productId"],
            "quantity": -1,
            "originalOrderId": order["id"],
            "originalOrderItemId": item["id"],
        }],
        "payments": [{"type": "cash", "name": "現金退款", "amount": -item["unitPrice"]}],
    })


def test_cannot_link_pure_return_order_as_original(client, google_jwks):
    headers, _car, _sale, linked_return, unlinked_return, _exchange = _setup(client, google_jwks)
    for return_order in (linked_return, unlinked_return):
        response = _return_against(client, headers, return_order, return_order["items"][0])
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "RETURN_QTY_EXCEEDED"


def test_cannot_link_negative_exchange_line_but_can_return_exchange_purchase(client, google_jwks):
    headers, _car, _sale, _linked, _unlinked, exchange = _setup(client, google_jwks)
    negative = _line_of(exchange, positive=False)
    response = _return_against(client, headers, exchange, negative)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "RETURN_QTY_EXCEEDED"

    positive = _line_of(exchange, positive=True)
    response = _return_against(client, headers, exchange, positive)
    assert response.status_code == 201, response.text
    assert response.json()["order"]["kind"] == "return"
