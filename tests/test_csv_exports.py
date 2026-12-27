"""CSV exports: headers, BOM, filters, permissions, injection escaping, store-list round trip."""

import csv
import io
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from src.db.session import SessionFactory
from src.models.checkout import CheckoutOrder
from src.services.csv_export import sanitize_cell, undo_injection_escape
from src.services.csv_exports import (
    CUSTOMER_COLUMNS,
    CROSS_DAY_COLUMNS,
    DAILY_COLUMNS,
    LOG_COLUMNS,
    ORDER_COLUMNS,
    PAYMENT_COLUMNS,
    PRODUCT_LEAD,
    PRODUCT_TAIL,
    STORE_PRODUCT_COLUMNS,
    STORE_PRODUCT_EXTRA,
)
from tests.test_auth import (
    ADMIN_EMAIL,
    STAFF_EMAIL,
    _add_account,
    _add_store,
    _auth,
    _login,
    _select,
    _set_location_qty,
    _stock_qty,
)
from tests.test_inventory import _product
from tests.test_store_products import POPUP, _setup as _store_setup

TAIPEI = ZoneInfo("Asia/Taipei")
STAMP = re.compile(r"^\d{8}-\d{4}$")


def _rows(response) -> list[list[str]]:
    assert response.status_code == 200, response.text
    assert response.content.startswith(b"\xef\xbb\xbf")
    content_type = response.headers["content-type"]
    assert content_type.lower().startswith("text/csv")
    assert "charset=utf-8" in content_type.lower()
    text = response.content.decode("utf-8-sig")
    parsed = list(csv.reader(io.StringIO(text)))
    assert parsed, "csv is empty"
    assert all(len(row) == len(parsed[0]) for row in parsed)
    return parsed


def _filename(response, name: str) -> str:
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment; filename*=UTF-8''")
    filename = unquote(disposition.split("''", 1)[1])
    prefix = f"{name}_"
    assert filename.startswith(prefix) and filename.endswith(".csv")
    stamp = filename[len(prefix) : -4]
    assert STAMP.fullmatch(stamp), filename
    parsed = datetime.strptime(stamp, "%Y%m%d-%H%M").replace(tzinfo=TAIPEI)
    assert abs((datetime.now(TAIPEI) - parsed).total_seconds()) < 180
    return filename


def _index(header: list[str]) -> dict[str, int]:
    return {name: index for index, name in enumerate(header)}


def _ready(client, google_jwks, store: str = "奇可門市"):
    _add_account(ADMIN_EMAIL, "admin", "=OP")
    shelf = _add_store(store)
    login = _login(client, google_jwks)
    _select(client, login["token"], store)
    return _auth(login["token"]), shelf, login["token"]


def test_injection_escape_keeps_plain_negative_numbers():
    assert sanitize_cell("=1+1") == "'=1+1"
    assert sanitize_cell("+886") == "'+886"
    assert sanitize_cell("-alert") == "'-alert"
    assert sanitize_cell("@cmd") == "'@cmd"
    assert sanitize_cell("-3") == "-3"
    assert sanitize_cell("-3.5") == "-3.5"
    assert sanitize_cell("-0") == "-0"
    assert sanitize_cell("100") == "100"
    assert sanitize_cell(None) == ""
    assert undo_injection_escape(sanitize_cell("=GT")) == "=GT"
    assert undo_injection_escape("-3") == "-3"
    assert undo_injection_escape("'-3") == "'-3"


def test_exports_require_the_same_session_as_the_lists(client, google_jwks):
    _add_account(ADMIN_EMAIL, "admin", "管理員")
    _add_account(STAFF_EMAIL, "staff", "店員")
    _add_store("奇可門市")
    admin = _auth(_login(client, google_jwks, ADMIN_EMAIL)["token"])
    staff_login = _login(client, google_jwks, STAFF_EMAIL)
    staff = _auth(staff_login["token"])
    paths = [
        "/api/v1/checkout/orders/export",
        "/api/v1/checkout/orders/export?detail=true",
        "/api/v1/checkout/reports/daily/export",
        "/api/v1/products/export",
        "/api/v1/inventory/logs/export",
        "/api/v1/customers/export",
        "/api/v1/system/stores/奇可門市/products/export",
    ]
    for path in paths:
        assert client.get(path).status_code == 401, path
        assert client.get(path, headers=staff).status_code == 403, path
        opened = client.get(path, headers=admin)
        assert opened.status_code == 200, (path, opened.text)
        _rows(opened)


def test_cross_origin_export_exposes_content_disposition(client, google_jwks):
    """The Vercel FE reads the filename cross-origin, so CORS must expose Content-Disposition."""
    headers, _shelf, _token = _ready(client, google_jwks)
    origin = "https://freds-pos.vercel.app"
    response = client.get("/api/v1/customers/export", headers={**headers, "Origin": origin})
    _rows(response)
    _filename(response, "會員清單")
    assert response.headers.get("access-control-allow-origin") == origin
    exposed = [name.strip().lower() for name in response.headers.get("access-control-expose-headers", "").split(",")]
    assert "content-disposition" in exposed


def test_order_export_filters_detail_and_injection(client, google_jwks):
    headers, shelf, token = _ready(client, google_jwks)
    dangerous = _product(client, token, "SKU-EQ")
    renamed = client.put(
        f"/api/v1/products/{dangerous}",
        json={"name": "=1+1", "barcode": "BC-EQ"},
        headers=headers,
    )
    assert renamed.status_code == 200, renamed.text
    other = _product(client, token, "SKU-OTHER")
    member = client.post(
        "/api/v1/customers",
        json={"name": "=cmd", "phone": "+886900111222"},
        headers=headers,
    )
    assert member.status_code == 201, member.text
    customer_id = member.json()["id"]
    sale = client.post(
        "/api/v1/checkout/orders",
        json={
            "customerId": customer_id,
            "items": [
                {"productId": dangerous, "quantity": 1},
                {"productId": other, "quantity": 2},
            ],
            "shippingFee": 0,
            "note": "=SUM(A1)",
            "payments": [{"type": "cash", "name": "現金", "amount": 300}],
        },
        headers=headers,
    )
    assert sale.status_code == 201, sale.text
    order = sale.json()["order"]
    refund = client.post(
        "/api/v1/checkout/orders",
        json={
            "customerId": customer_id,
            "items": [{
                "productId": dangerous,
                "quantity": -1,
                "originalOrderId": order["id"],
                "originalOrderItemId": order["items"][0]["id"],
            }],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金退款", "amount": -100}],
        },
        headers=headers,
    )
    assert refund.status_code == 201, refund.text
    _add_store("第二門市")
    _select(client, token, "第二門市")
    elsewhere = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [{"productId": other, "quantity": 1}],
            "shippingFee": 0,
            "payments": [{"type": "line_pay", "name": "LINE Pay", "amount": 100}],
        },
        headers=headers,
    )
    assert elsewhere.status_code == 201, elsewhere.text

    exported = client.get(
        "/api/v1/checkout/orders/export",
        params={"storeName": "奇可門市", "page": 1, "pageSize": 1, "limit": 1, "offset": 99},
        headers=headers,
    )
    table = _rows(exported)
    _filename(exported, "銷售訂單")
    assert table[0] == ORDER_COLUMNS
    body = exported.content.decode("utf-8")
    assert order["id"] not in body and customer_id not in body and dangerous not in body
    assert "ord-" not in body and "prod-" not in body and "cust-" not in body
    assert len(table) == 4  # header + 2 sale lines + 1 return line; the other store is filtered out
    columns = _index(table[0])
    sale_rows = [row for row in table[1:] if row[columns["訂單編號"]] == order["orderNumber"]]
    assert len(sale_rows) == 2
    sale_row = sale_rows[0]
    assert sale_row[columns["門市"]] == "奇可門市"
    assert sale_row[columns["會員姓名"]] == "'=cmd"
    assert sale_row[columns["會員電話"]] == "'+886900111222"
    assert sale_row[columns["會員等級"]] == "普通"
    assert sale_row[columns["付款方式"]] == "現金支付 300"
    assert sale_row[columns["現金支付"]] == "300"
    assert sale_row[columns["實收總額"]] == "300"
    assert sale_row[columns["訂單狀態"]] == "部分已退款"
    assert sale_row[columns["訂單備註"]] == "'=SUM(A1)"
    assert sale_row[columns["曾更改付款方式"]] == "否"
    assert sale_row[columns["訂單退貨總件數"]] == "1"
    assert {row[columns["SKU"]] for row in sale_rows} == {"SKU-EQ", "SKU-OTHER"}
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", sale_row[columns["建立時間"]])
    returned = next(row for row in table[1:] if row[columns["是否退貨列"]] == "是")
    assert returned[columns["實收總額"]] == "-100"
    assert returned[columns["數量"]] == "-1"
    assert returned[columns["訂單狀態"]] == "正常完成"
    assert returned[columns["品名"]] == "'=1+1"
    assert returned[columns["條碼"]] == "BC-EQ"
    assert returned[columns["SKU"]] == "SKU-EQ"
    assert returned[columns["預購取貨"]] == "否"
    assert returned[columns["品項點數折抵金額"]] == "0"
    assert returned[columns["原訂單編號"]] == order["orderNumber"]
    assert returned[columns["退貨回補庫存"]] == "是"

    detail = client.get(
        "/api/v1/checkout/orders/export",
        params={"storeName": "奇可門市", "detail": "true"},
        headers=headers,
    )
    lines = _rows(detail)
    _filename(detail, "銷售訂單")
    assert lines[0] == ORDER_COLUMNS
    assert len(lines) == len(table)
    assert order["id"] not in detail.content.decode("utf-8")
    assert client.get(
        "/api/v1/checkout/orders/export", params={"storeName": "沒有這間"}, headers=headers
    ).status_code == 404
    assert shelf


def test_product_export_locations_and_stock_filters(client, google_jwks):
    _admin, staff, _token, ids, main_shelf, popup_shelf = _store_setup(client, google_jwks)
    _set_location_qty(ids["A"], popup_shelf, 5)
    _set_location_qty(ids["B"], popup_shelf, 0)
    locations = client.get("/api/v1/inventory/locations", headers=staff).json()
    exported = client.get(
        "/api/v1/products/export",
        params={"page": 1, "pageSize": 1},
        headers=staff,
    )
    table = _rows(exported)
    _filename(exported, "商品庫存")
    assert table[0][: len(PRODUCT_LEAD)] == PRODUCT_LEAD
    assert table[0][len(PRODUCT_LEAD) : -len(PRODUCT_TAIL)] == [row["name"] for row in locations]
    assert table[0][-len(PRODUCT_TAIL) :] == PRODUCT_TAIL
    columns = _index(table[0])
    assert [row[columns["SKU"]] for row in table[1:]] == ["A", "B", "D"]
    row_a = table[1]
    assert row_a[columns["品名"]] == "車"
    assert row_a[columns["廠牌"]] == "牌A"
    assert row_a[columns["門市定價"]] == "100"
    assert row_a[columns["狀態"]] == "上架"
    assert row_a[columns["總庫存"]] == "5"
    assert ids["A"] not in exported.content.decode("utf-8")

    low = _rows(client.get("/api/v1/products/export", params={"loginStoreQuantityMax": 0}, headers=staff))
    assert [row[0] for row in low[1:]] == ["B", "D"]
    named = _rows(client.get("/api/v1/products/export", params={"keyword": "牌A"}, headers=staff))
    assert [row[0] for row in named[1:]] == ["A"]
    everything = _rows(client.get("/api/v1/products/export", params={"allProducts": "true"}, headers=staff))
    assert [row[0] for row in everything[1:]] == ["A", "B", "C", "D", "E"]
    assert client.get("/api/v1/products/export", params={"storeName": "沒有這間"}, headers=staff).status_code == 404
    assert main_shelf


def test_inventory_log_export_filters_type_and_checkout(client, google_jwks):
    headers, shelf, token = _ready(client, google_jwks, "奇可門市")
    product_id = _product(client, token, "SKU-LOG")
    renamed = client.put(f"/api/v1/products/{product_id}", json={"name": "=1+1"}, headers=headers)
    assert renamed.status_code == 200, renamed.text
    locations = client.get("/api/v1/inventory/locations", headers=headers).json()
    warehouse = client.post("/api/v1/inventory/locations", json={"name": "後方倉庫"}, headers=headers).json()["id"]
    receipt = client.post(
        "/api/v1/inventory/receipts",
        json={"locationId": shelf, "supplier": "甲商", "note": "進貨備註", "items": [{"productId": product_id, "quantity": 5}]},
        headers=headers,
    )
    assert receipt.status_code == 201, receipt.text
    moved = client.post(
        "/api/v1/inventory/transfers",
        json={
            "productId": product_id,
            "fromLocation": shelf,
            "toLocation": warehouse,
            "quantity": 2,
            "reason": "調去倉庫",
        },
        headers=headers,
    )
    assert moved.status_code == 200, moved.text
    adjusted = client.post(
        "/api/v1/inventory/adjustments",
        json={"productId": product_id, "location": shelf, "newQuantity": 2, "reason": "=DROP"},
        headers=headers,
    )
    assert adjusted.status_code == 200, adjusted.text
    sale = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [{"productId": product_id, "quantity": 1}],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金", "amount": 100}],
        },
        headers=headers,
    )
    assert sale.status_code == 201, sale.text
    order_number = sale.json()["order"]["orderNumber"]

    exported = client.get("/api/v1/inventory/logs/export", params={"pageSize": 1}, headers=headers)
    table = _rows(exported)
    _filename(exported, "庫存異動紀錄")
    assert table[0] == LOG_COLUMNS
    columns = _index(table[0])
    kinds = {row[columns["單據類型"]] for row in table[1:]}
    assert {"進貨入庫", "庫存調撥", "庫存調整", "結帳銷售"} <= kinds
    text = exported.content.decode("utf-8")
    assert "rcv-" not in text and "ord-" not in text and product_id not in text
    assert order_number in text
    checkout = next(row for row in table[1:] if row[columns["單據類型"]] == "結帳銷售")
    assert checkout[columns["單號/訂單編號"]] == order_number
    assert checkout[columns["品名"]] == "'=1+1"
    assert checkout[columns["數量變化"]] == "-1"
    assert checkout[columns["來源地點"]] == "奇可門市"
    assert checkout[columns["目的地點"]] == ""
    assert checkout[columns["操作人"]] == "'=OP"
    transfer = next(row for row in table[1:] if row[columns["單據類型"]] == "庫存調撥")
    assert transfer[columns["數量變化"]] == "2"
    assert transfer[columns["來源地點"]] == "奇可門市"
    assert transfer[columns["目的地點"]] == "後方倉庫"
    adjustment = next(row for row in table[1:] if row[columns["原因/備註"]] == "'=DROP")
    assert adjustment[columns["單據類型"]] == "庫存調整"
    assert adjustment[columns["數量變化"]].startswith("-")
    assert not adjustment[columns["數量變化"]].startswith("'")

    today = datetime.now(TAIPEI).date().isoformat()
    today_logs = _rows(
        client.get("/api/v1/inventory/logs/export", params={"startBusinessDate": today, "endBusinessDate": today}, headers=headers)
    )
    assert len(today_logs) == len(table)
    empty_logs = _rows(
        client.get(
            "/api/v1/inventory/logs/export",
            params={"startBusinessDate": "2026-01-15", "endBusinessDate": "2026-01-15"},
            headers=headers,
        )
    )
    assert empty_logs == [LOG_COLUMNS]
    hidden = _rows(client.get("/api/v1/inventory/logs/export", params={"includeCheckout": "false"}, headers=headers))
    assert all(row[0] != "結帳銷售" for row in hidden[1:])
    receipts = _rows(client.get("/api/v1/inventory/logs/export", params={"category": "receipt"}, headers=headers))
    assert {row[0] for row in receipts[1:]} == {"進貨入庫"}
    by_type = _rows(client.get("/api/v1/inventory/logs/export", params={"type": "receipt"}, headers=headers))
    assert [row[2] for row in by_type[1:]] == [row[2] for row in receipts[1:]]
    category_wins = _rows(
        client.get(
            "/api/v1/inventory/logs/export",
            params={"category": "receipt", "type": "adjustment"},
            headers=headers,
        )
    )
    assert {row[0] for row in category_wins[1:]} == {"進貨入庫"}
    matched = _rows(client.get("/api/v1/inventory/logs/export", params={"keyword": "=DROP"}, headers=headers))
    assert len(matched) == 2
    assert client.get("/api/v1/inventory/logs/export", params={"storeName": "沒有這間"}, headers=headers).status_code == 404


def test_daily_report_matches_report_fields_and_payment_filter(client, google_jwks):
    headers, _shelf, token = _ready(client, google_jwks)
    product_id = _product(client, token, "SKU-DAY")
    def sell(payment_type: str, name: str):
        response = client.post(
            "/api/v1/checkout/orders",
            json={
                "items": [{"productId": product_id, "quantity": 1}],
                "shippingFee": 0,
                "payments": [{"type": payment_type, "name": name, "amount": 100}],
            },
            headers=headers,
        )
        assert response.status_code == 201, response.text
        return response.json()["order"]

    cash_order = sell("cash", "現金")
    line_order = sell("line_pay", "LINE Pay")
    db = SessionFactory()
    try:
        stored = db.get(CheckoutOrder, cash_order["id"])
        stored.created_at = datetime(2026, 1, 15, 2, 0, tzinfo=timezone.utc)
        stored.business_date = date(2026, 1, 15)
        # A return on that older ticket so the summary has refund figures.
        db.commit()
    finally:
        db.close()
    refund = client.post(
        "/api/v1/checkout/orders",
        json={
            "items": [{
                "productId": product_id,
                "quantity": -1,
                "originalOrderId": cash_order["id"],
                "originalOrderItemId": cash_order["items"][0]["id"],
            }],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金退款", "amount": -100}],
        },
        headers=headers,
    )
    assert refund.status_code == 201, refund.text

    day = client.get(
        "/api/v1/checkout/reports/daily/export",
        params={"startDate": "2026-01-15T00:00:00+08:00", "endDate": "2026-01-16T00:00:00+08:00", "pageSize": 1},
        headers=headers,
    )
    table = _rows(day)
    _filename(day, "每日報表")
    assert table[0] == [*DAILY_COLUMNS, *[label for label, _types in PAYMENT_COLUMNS], *CROSS_DAY_COLUMNS]
    assert len(table) == 2
    columns = _index(table[0])
    row = table[1]
    assert row[columns["日期"]] == "2026-01-15"
    assert row[columns["門市"]] == "全部門市"
    assert row[columns["營業額"]] == "100"
    assert row[columns["訂單數"]] == "1"
    assert row[columns["銷售件數"]] == "1"
    assert row[columns["現金支付"]] == "100"
    assert row[columns["LINE Pay"]] == "0"
    assert line_order["orderNumber"] not in day.content.decode("utf-8")
    by_business_day = _rows(
        client.get(
            "/api/v1/checkout/reports/daily/export",
            params={"businessDate": "2026-01-15"},
            headers=headers,
        )
    )
    assert len(by_business_day) == 2
    business_columns = _index(by_business_day[0])
    assert by_business_day[1][business_columns["日期"]] == "2026-01-15"
    # 今天辦的退貨綁 1/15 的原單，歸屬營業日是 1/15，所以從 1/15 扣掉。
    assert by_business_day[1][business_columns["營業額"]] == "0"
    assert by_business_day[1][business_columns["退貨單數"]] == "1"
    assert by_business_day[1][business_columns["退貨金額"]] == "100"
    assert by_business_day[1][business_columns["跨日退款單數"]] == "0"
    orders_that_day = _rows(
        client.get(
            "/api/v1/checkout/orders/export",
            params={"businessDate": "2026-01-15"},
            headers=headers,
        )
    )
    assert {line[0] for line in orders_that_day[1:]} == {cash_order["orderNumber"], refund.json()["order"]["orderNumber"]}

    today = datetime.now(TAIPEI).date()
    start = datetime(today.year, today.month, today.day, tzinfo=TAIPEI)
    period = client.get(
        "/api/v1/checkout/reports/daily/export",
        params={
            "startDate": start.isoformat(),
            "endDate": (start + timedelta(days=1)).isoformat(),
            "paymentMethod": "line_pay",
            "storeName": "奇可門市",
        },
        headers=headers,
    )
    filtered = _rows(period)
    assert len(filtered) == 2
    current = _index(filtered[0])
    # The moved cash sale is outside this day, and so is the refund (attributed to 1/15).
    # Today's totals are the LINE Pay sale only; the refund is listed in the 跨日退款 columns.
    assert filtered[1][current["營業額"]] == "100"
    assert filtered[1][current["訂單數"]] == "1"
    assert filtered[1][current["LINE Pay"]] == "100"
    assert filtered[1][current["現金支付"]] == "0"
    assert filtered[1][current["現金流出"]] == "0"
    assert filtered[1][current["退貨單數"]] == "0"
    assert filtered[1][current["門市"]] == "奇可門市"
    # The LINE Pay filter also applies to the 跨日退款 columns: the cash refund is not shown.
    assert filtered[1][current["跨日退款單數"]] == "0"
    unfiltered = _rows(
        client.get(
            "/api/v1/checkout/reports/daily/export",
            params={"businessDate": today.isoformat(), "storeName": "奇可門市"},
            headers=headers,
        )
    )
    cross = _index(unfiltered[0])
    assert unfiltered[1][cross["退貨單數"]] == "0"
    assert unfiltered[1][cross["跨日退款單數"]] == "1"
    assert unfiltered[1][cross["跨日退款件數"]] == "1"
    assert unfiltered[1][cross["跨日退款金額"]] == "100"
    assert unfiltered[1][cross["跨日退款-現金支付"]] == "-100"
    empty = _rows(
        client.get(
            "/api/v1/checkout/reports/daily/export",
            params={"startDate": "2026-02-01T00:00:00+08:00", "endDate": "2026-02-02T00:00:00+08:00"},
            headers=headers,
        )
    )
    assert len(empty) == 2
    assert empty[1][0] == "2026-02-01"
    assert empty[1][2] == "0"
    assert client.get(
        "/api/v1/checkout/reports/daily/export", params={"storeName": "沒有這間"}, headers=headers
    ).status_code == 404


def test_customer_export_filters_existing_fields(client, google_jwks):
    headers, _shelf, _token = _ready(client, google_jwks)
    created = client.post(
        "/api/v1/customers",
        json={"name": "=cmd", "phone": "+886900111222", "email": "a@example.com", "vipTier": "blocked", "note": "@keep"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    customer_id = created.json()["id"]
    spent = client.post(f"/api/v1/customers/{customer_id}/spending", json={"amount": 80}, headers=headers)
    assert spent.status_code == 200, spent.text
    other = client.post(
        "/api/v1/customers",
        json={"name": "王小明", "phone": "0912000111", "vipTier": "normal"},
        headers=headers,
    )
    assert other.status_code == 201, other.text

    exported = client.get("/api/v1/customers/export", params={"page": 1, "pageSize": 1}, headers=headers)
    table = _rows(exported)
    _filename(exported, "會員清單")
    assert table[0] == CUSTOMER_COLUMNS
    assert "點數" not in table[0]
    assert customer_id not in exported.content.decode("utf-8")
    columns = _index(table[0])
    blocked = next(row for row in table[1:] if row[columns["姓名"]] == "'=cmd")
    assert blocked[columns["電話"]] == "'+886900111222"
    assert blocked[columns["信箱"]] == "a@example.com"
    assert blocked[columns["會員等級"]] == "封鎖"
    assert blocked[columns["累積消費"]] == "80"
    assert blocked[columns["備註"]] == "'@keep"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", blocked[columns["建檔時間"]])
    found = _rows(client.get("/api/v1/customers/export", params={"keyword": "王小明"}, headers=headers))
    assert [row[0] for row in found[1:]] == ["王小明"]
    tier = _rows(client.get("/api/v1/customers/export", params={"vipTier": "blocked"}, headers=headers))
    assert [row[0] for row in tier[1:]] == ["'=cmd"]


def test_customer_export_order_count_leaves_out_pure_return_tickets(client, google_jwks):
    headers, _shelf, token = _ready(client, google_jwks)
    product_id = _product(client, token, "SKU-CNT")
    member = client.post("/api/v1/customers", json={"name": "退貨測試", "phone": "0912000222"}, headers=headers)
    assert member.status_code == 201, member.text
    customer_id = member.json()["id"]
    orders = []
    for _ in range(2):
        sale = client.post(
            "/api/v1/checkout/orders",
            json={
                "customerId": customer_id,
                "items": [{"productId": product_id, "quantity": 1}],
                "shippingFee": 0,
                "payments": [{"type": "cash", "name": "現金", "amount": 100}],
            },
            headers=headers,
        )
        assert sale.status_code == 201, sale.text
        orders.append(sale.json()["order"])
    refund = client.post(
        "/api/v1/checkout/orders",
        json={
            "customerId": customer_id,
            "items": [{
                "productId": product_id,
                "quantity": -1,
                "originalOrderId": orders[0]["id"],
                "originalOrderItemId": orders[0]["items"][0]["id"],
            }],
            "shippingFee": 0,
            "payments": [{"type": "cash", "name": "現金退款", "amount": -100}],
        },
        headers=headers,
    )
    assert refund.status_code == 201, refund.text

    table = _rows(client.get("/api/v1/customers/export", params={"keyword": "退貨測試"}, headers=headers))
    columns = _index(table[0])
    assert len(table) == 2
    row = table[1]
    assert row[columns["訂單數"]] == "2"
    assert row[columns["退貨單數"]] == "1"


def test_store_product_export_round_trips_through_import(client, google_jwks):
    _admin, staff, _token, ids, _main, popup_shelf = _store_setup(client, google_jwks)
    renamed = client.put(f"/api/v1/products/{ids['A']}", json={"name": "=GT"}, headers=staff)
    assert renamed.status_code == 200, renamed.text
    _set_location_qty(ids["A"], popup_shelf, 4)
    exported = client.get(
        f"/api/v1/system/stores/{POPUP}/products/export",
        params={"inList": "true", "page": 1, "pageSize": 1},
        headers=staff,
    )
    table = _rows(exported)
    _filename(exported, f"門市商品清單_{POPUP}")
    assert table[0][: len(STORE_PRODUCT_COLUMNS)] == STORE_PRODUCT_COLUMNS
    assert table[0][len(STORE_PRODUCT_COLUMNS) :] == STORE_PRODUCT_EXTRA
    assert [row[0] for row in table[1:]] == ["A", "B", "D"]
    columns = _index(table[0])
    assert table[1][columns["商品名稱"]] == "'=GT"
    assert table[1][columns["售價1"]] == "100"
    assert table[1][columns["是否庫存"]] == "1"
    assert table[1][columns["庫存量"]] == "0"
    assert table[1][columns["門市現有庫存"]] == "4"
    assert table[1][columns["總庫存"]] == "4"
    outside = _rows(
        client.get(
            f"/api/v1/system/stores/{POPUP}/products/export",
            params={"inList": "false"},
            headers=staff,
        )
    )
    assert [row[0] for row in outside[1:]] == ["C", "E"]
    named = _rows(
        client.get(
            f"/api/v1/system/stores/{POPUP}/products/export",
            params={"keyword": "牌D", "inList": "true"},
            headers=staff,
        )
    )
    assert [row[0] for row in named[1:]] == ["D"]

    def as_import(parsed: list[list[str]], *, price_override: dict[str, int] | None = None):
        header = {name: index for index, name in enumerate(parsed[0])}
        rows = []
        for offset, row in enumerate(parsed[1:], start=2):
            sku = row[header["商品編號"]]
            price = row[header["售價1"]]
            if price_override and sku in price_override:
                price = price_override[sku]
            rows.append(
                {
                    "rowNumber": offset,
                    "sku": sku,
                    "name": undo_injection_escape(row[header["商品名稱"]]),
                    "listPrice": int(price),
                    "barcode": row[header["條碼"]],
                    "brand": row[header["品牌"]],
                    "isInventory": int(row[header["是否庫存"]]),
                    "quantity": int(row[header["庫存量"]]),
                }
            )
        return rows

    first = client.post(
        f"/api/v1/system/stores/{POPUP}/products/import",
        json={"dryRun": False, "overwriteExisting": False, "fileName": "export.csv", "rows": as_import(table)},
        headers=staff,
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["committed"] is True
    assert body["summary"]["listAdded"] == 0
    assert body["summary"]["stockRows"] == 0
    assert body["summary"]["updated"] == 0
    listed = client.get(
        f"/api/v1/system/stores/{POPUP}/products", params={"inList": "true", "pageSize": 50}, headers=staff
    ).json()
    assert [row["sku"] for row in listed["items"]] == ["A", "B", "D"]
    assert listed["items"][0]["name"] == "=GT"
    assert _stock_qty(ids["A"], popup_shelf) == 4

    edited = client.post(
        f"/api/v1/system/stores/{POPUP}/products/import",
        json={
            "dryRun": False,
            "overwriteExisting": True,
            "fileName": "export.csv",
            "rows": as_import(table, price_override={"A": 777}),
        },
        headers=staff,
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["summary"]["updated"] == 1
    refreshed = client.get(f"/api/v1/products/{ids['A']}", headers=staff).json()
    assert refreshed["name"] == "=GT"
    assert refreshed["listPrice"] == 777
    assert _stock_qty(ids["A"], popup_shelf) == 4
    assert client.get("/api/v1/system/stores/沒有這間/products/export", headers=staff).status_code == 404


def test_csv_points_discount_matches_checkout_split(client, google_jwks):
    """每日報表與訂單 CSV 的點數折抵與結帳 API 相同：min(原價, 360)×數量；多出來的手動改價留在折讓。"""
    headers, _shelf, _token = _ready(client, google_jwks)

    def priced(sku: str, list_price: int) -> str:
        response = client.post(
            "/api/v1/products",
            json={"sku": sku, "barcode": sku, "brand": "Brand", "name": sku, "listPrice": list_price},
            headers=headers,
        )
        assert response.status_code == 201, response.text
        return response.json()["id"]

    def checkout(items, amount: int, payments=None):
        response = client.post(
            "/api/v1/checkout/orders",
            json={
                "items": items,
                "shippingFee": 0,
                "payments": payments or [{"type": "cash", "name": "現金" if amount >= 0 else "現金退款", "amount": amount}],
            },
            headers=headers,
        )
        assert response.status_code == 201, response.text
        return response.json()["order"]

    extra = priced("SKU-PTS-EXTRA", 400)
    qty2 = priced("SKU-PTS-QTY2", 500)
    cheap = priced("SKU-PTS-CHEAP", 200)
    ret_src = priced("SKU-PTS-RET", 500)

    markdown = checkout(
        [{"productId": extra, "quantity": 1, "unitPrice": 0, "isManualPrice": True, "pointsDiscountApplied": True}],
        0,
    )
    assert markdown["pointsDiscountAmount"] == 360
    assert markdown["discountAmount"] == 40

    doubled = checkout(
        [{"productId": qty2, "quantity": 2, "unitPrice": 140, "pointsDiscountApplied": True}],
        280,
    )
    assert doubled["pointsDiscountAmount"] == 720
    assert doubled["discountAmount"] == 0

    under = checkout(
        [{"productId": cheap, "quantity": 1, "unitPrice": 0, "pointsDiscountApplied": True}],
        0,
    )
    assert under["pointsDiscountAmount"] == 200
    assert under["discountAmount"] == 0

    sale = checkout(
        [{"productId": ret_src, "quantity": 1, "unitPrice": 140, "pointsDiscountApplied": True}],
        140,
    )
    refund = checkout(
        [{
            "productId": ret_src,
            "quantity": -1,
            "originalOrderId": sale["id"],
            "originalOrderItemId": sale["items"][0]["id"],
        }],
        -140,
    )
    assert refund["pointsDiscountAmount"] == -360
    assert refund["discountAmount"] == 0
    assert refund["items"][0]["pointsDiscountApplied"] is True

    today = datetime.now(TAIPEI).date().isoformat()
    export_params = {"businessDate": today, "storeName": "奇可門市"}

    order_table = _rows(client.get("/api/v1/checkout/orders/export", params=export_params, headers=headers))
    order_cols = _index(order_table[0])

    def line_for(sku: str) -> list[str]:
        rows = [row for row in order_table[1:] if row[order_cols["SKU"]] == sku]
        assert len(rows) == 1, sku
        return rows[0]

    extra_row = line_for("SKU-PTS-EXTRA")
    assert extra_row[order_cols["品項點數折抵金額"]] == "360"
    assert extra_row[order_cols["點數折抵總額"]] == "360"
    assert extra_row[order_cols["手動改價折讓"]] == "40"
    assert extra_row[order_cols["是否點數折抵"]] == "是"

    qty_row = line_for("SKU-PTS-QTY2")
    assert qty_row[order_cols["品項點數折抵金額"]] == "720"
    assert qty_row[order_cols["點數折抵總額"]] == "720"
    assert qty_row[order_cols["手動改價折讓"]] == "0"
    assert qty_row[order_cols["數量"]] == "2"

    cheap_row = line_for("SKU-PTS-CHEAP")
    assert cheap_row[order_cols["品項點數折抵金額"]] == "200"
    assert cheap_row[order_cols["點數折抵總額"]] == "200"
    assert cheap_row[order_cols["手動改價折讓"]] == "0"

    # 同一 SKU 有銷售列與退貨列
    ret_rows = [row for row in order_table[1:] if row[order_cols["SKU"]] == "SKU-PTS-RET"]
    assert len(ret_rows) == 2
    returned = next(row for row in ret_rows if row[order_cols["是否退貨列"]] == "是")
    sold = next(row for row in ret_rows if row[order_cols["是否退貨列"]] == "否")
    assert sold[order_cols["品項點數折抵金額"]] == "360"
    assert sold[order_cols["點數折抵總額"]] == "360"
    assert returned[order_cols["品項點數折抵金額"]] == "-360"
    assert returned[order_cols["點數折抵總額"]] == "-360"
    assert returned[order_cols["手動改價折讓"]] == "0"
    assert returned[order_cols["是否點數折抵"]] == "是"
    assert returned[order_cols["數量"]] == "-1"

    daily = _rows(client.get("/api/v1/checkout/reports/daily/export", params=export_params, headers=headers))
    daily_cols = _index(daily[0])
    assert len(daily) == 2
    row = daily[1]
    # 折讓只留下 400→0 那 40 元，不與點數折抵重複計算。
    # 點數：360（改價列）+ 720（兩件）+ 200（低於 360）+ 360（退貨原單）− 360（退貨）= 1280。
    # 營業額：0 + 280 + 0 + 140 − 140 = 280。
    # CSV 的「價格調整」與結帳相同：減價 40 顯示 -40。
    assert row[daily_cols["價格調整"]] == "-40"
    assert row[daily_cols["點數折抵"]] == "1280"
    assert row[daily_cols["營業額"]] == "280"
    assert row[daily_cols["訂單數"]] == "5"
    assert row[daily_cols["退貨件數"]] == "1"
