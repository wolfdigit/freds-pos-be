"""AGE-13：電話顯示格式、驗證、正規化查重與搜尋。"""

from unittest.mock import patch

import pytest
from sqlalchemy.exc import IntegrityError

from src.db.session import SessionFactory
from src.models.customer import Customer
from src.services.customer_service import CustomerService
from src.services.phone import normalize_phone, validate_phone_format
from tests.test_auth import STAFF_EMAIL, _add_account, _add_store, _auth, _login, _select

STORE = "奇可門市"


def _staff_headers(client, google_jwks) -> dict[str, str]:
    _add_account(STAFF_EMAIL, "staff", "店員乙")
    _add_store(STORE)
    login = _login(client, google_jwks, STAFF_EMAIL)
    _select(client, login["token"], STORE)
    return _auth(login["token"])


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+886912111222", "0912111222"),
        ("+886(0)912111222", "0912111222"),
        ("＋886（０）９１２１１１２２２", "0912111222"),
        ("0912-111-222", "0912111222"),
        ("(02)1234-5678", "0212345678"),
        ("+819012345678", "+819012345678"),
    ],
)
def test_normalize_phone(raw, expected):
    assert normalize_phone(raw) == expected


def test_validate_phone_accepts_fullwidth_and_nbsp():
    validate_phone_format("０９１２３３３４４４")
    validate_phone_format("＋886 912333444")
    validate_phone_format("0912\u00a0333\u00a0444")
    validate_phone_format("（02）1234－5678")
    assert normalize_phone("０９１２－３３３－４４４") == "0912333444"
    assert normalize_phone("＋886（０）９１２３３３４４４") == "0912333444"
    assert normalize_phone("0912\u00a0333444") == "0912333444"


def test_validate_phone_rejects_letters():
    from src.core.exceptions import BusinessException
    from src.schemas.common import BusinessErrorCode

    with pytest.raises(BusinessException) as exc:
        validate_phone_format("0912abc222")
    assert exc.value.status_code == 422
    assert exc.value.code == BusinessErrorCode.CUSTOMER_PHONE_INVALID


def test_validate_phone_rejects_plus_not_at_start():
    from src.core.exceptions import BusinessException

    with pytest.raises(BusinessException):
        validate_phone_format("09+912222")


def test_create_stores_display_phone(client, google_jwks):
    headers = _staff_headers(client, google_jwks)
    response = client.post(
        "/api/v1/customers",
        json={"name": "顯示格式", "phone": "0912-111-222"},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    assert response.json()["phone"] == "0912-111-222"

    db = SessionFactory()
    try:
        row = db.get(Customer, response.json()["id"])
        assert row is not None
        assert row.phone == "0912-111-222"
        assert row.phone_normalized == "0912111222"
    finally:
        db.close()


def test_create_accepts_fullwidth_and_nbsp_phone(client, google_jwks):
    headers = _staff_headers(client, google_jwks)
    fullwidth = client.post(
        "/api/v1/customers",
        json={"name": "全形", "phone": "０９１２－８８８－００１"},
        headers=headers,
    )
    assert fullwidth.status_code == 201, fullwidth.text
    nbsp = client.post(
        "/api/v1/customers",
        json={"name": "不斷行空白", "phone": "0912\u00a0888\u00a0002"},
        headers=headers,
    )
    assert nbsp.status_code == 201, nbsp.text
    plus = client.post(
        "/api/v1/customers",
        json={"name": "全形加號", "phone": "＋886912888003"},
        headers=headers,
    )
    assert plus.status_code == 201, plus.text

    db = SessionFactory()
    try:
        row = db.get(Customer, fullwidth.json()["id"])
        assert row is not None
        assert row.phone_normalized == "0912888001"
        nbsp_row = db.get(Customer, nbsp.json()["id"])
        assert nbsp_row is not None
        assert nbsp_row.phone_normalized == "0912888002"
        plus_row = db.get(Customer, plus.json()["id"])
        assert plus_row is not None
        assert plus_row.phone_normalized == "0912888003"
    finally:
        db.close()


def test_invalid_phone_422(client, google_jwks):
    headers = _staff_headers(client, google_jwks)
    response = client.post(
        "/api/v1/customers",
        json={"name": "壞電話", "phone": "0912abc222"},
        headers=headers,
    )
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "CUSTOMER_PHONE_INVALID"


def test_exact_match_duplicate_409_even_with_flag(client, google_jwks):
    headers = _staff_headers(client, google_jwks)
    first = client.post(
        "/api/v1/customers",
        json={"name": "甲", "phone": "0912333444"},
        headers=headers,
    )
    assert first.status_code == 201, first.text

    duplicate = client.post(
        "/api/v1/customers",
        json={
            "name": "乙",
            "phone": "0912333444",
            "confirmDuplicatePhone": True,
        },
        headers=headers,
    )
    assert duplicate.status_code == 409
    body = duplicate.json()
    assert body["code"] == "CUSTOMER_PHONE_DUPLICATE"
    assert body["exactMatch"] is True
    assert len(body["existingCustomers"]) == 1
    assert body["existingCustomers"][0]["name"] == "甲"
    assert body["existingCustomers"][0]["phone"] == "0912333444"


def test_normalized_duplicate_409_then_confirm(client, google_jwks):
    headers = _staff_headers(client, google_jwks)
    first = client.post(
        "/api/v1/customers",
        json={"name": "甲", "phone": "0912-333-444"},
        headers=headers,
    )
    assert first.status_code == 201, first.text

    blocked = client.post(
        "/api/v1/customers",
        json={"name": "乙", "phone": "+886912333444"},
        headers=headers,
    )
    assert blocked.status_code == 409
    body = blocked.json()
    assert body["exactMatch"] is False
    assert body["existingCustomers"][0]["phone"] == "0912-333-444"

    allowed = client.post(
        "/api/v1/customers",
        json={
            "name": "乙",
            "phone": "+886912333444",
            "confirmDuplicatePhone": True,
        },
        headers=headers,
    )
    assert allowed.status_code == 201, allowed.text
    assert allowed.json()["phone"] == "+886912333444"


def test_update_excludes_self_normalized(client, google_jwks):
    headers = _staff_headers(client, google_jwks)
    created = client.post(
        "/api/v1/customers",
        json={"name": "本人", "phone": "0912444555"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    customer_id = created.json()["id"]

    updated = client.put(
        f"/api/v1/customers/{customer_id}",
        json={"phone": "0912-444-555"},
        headers=headers,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["phone"] == "0912-444-555"


def test_update_without_phone_change_allows_other_fields(client, google_jwks):
    headers = _staff_headers(client, google_jwks)
    created = client.post(
        "/api/v1/customers",
        json={"name": "原名", "phone": "0912555666", "note": ""},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    customer_id = created.json()["id"]

    updated = client.put(
        f"/api/v1/customers/{customer_id}",
        json={"name": "新名", "note": "備註"},
        headers=headers,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["name"] == "新名"
    assert updated.json()["phone"] == "0912555666"


def test_search_uses_phone_normalized(client, google_jwks):
    headers = _staff_headers(client, google_jwks)
    created = client.post(
        "/api/v1/customers",
        json={"name": "搜尋測試", "phone": "+886 (0) 912-777-888"},
        headers=headers,
    )
    assert created.status_code == 201, created.text

    hit = client.get("/api/v1/customers?keyword=0912777888", headers=headers)
    assert hit.status_code == 200, hit.text
    assert hit.json()["total"] == 1
    assert hit.json()["items"][0]["name"] == "搜尋測試"


def test_integrity_error_maps_to_409_exact_match(client, google_jwks):
    from datetime import datetime, timezone

    from src.core.exceptions import BusinessException

    headers = _staff_headers(client, google_jwks)
    first = client.post(
        "/api/v1/customers",
        json={"name": "競態甲", "phone": "0912-666-777"},
        headers=headers,
    )
    assert first.status_code == 201, first.text

    db = SessionFactory()
    try:
        service = CustomerService(db)
        now = datetime.now(timezone.utc)
        pending = Customer(
            id="cust-race-test",
            name="競態乙",
            phone="0912-666-777",
            phone_normalized="0912666777",
            vip_tier="normal",
            total_spent=0,
            created_at=now,
            updated_at=now,
        )
        with patch.object(db, "commit", side_effect=IntegrityError("stmt", {}, Exception("UNIQUE phone"))):
            with pytest.raises(BusinessException) as exc:
                service._commit_customer_or_duplicate(pending, "0912-666-777")
        assert exc.value.status_code == 409
        assert exc.value.exact_match is True
        assert exc.value.existing_customers
        assert exc.value.existing_customers[0]["name"] == "競態甲"
    finally:
        db.close()


def test_migration_backfill_uses_shared_normalizer():
    from pathlib import Path

    migration = Path("alembic/versions/2026_01_02_0215-b4e7a1c93f62_customer_phone_normalized.py")
    text = migration.read_text(encoding="utf-8")
    assert "from src.services.phone import normalize_phone" in text
    assert "normalize_phone(row.phone" in text


def test_update_email_conflict_is_not_phone_duplicate(client, google_jwks):
    headers = _staff_headers(client, google_jwks)
    first = client.post(
        "/api/v1/customers",
        json={"name": "甲", "phone": "0912000001", "email": "a@example.com"},
        headers=headers,
    )
    second = client.post(
        "/api/v1/customers",
        json={"name": "乙", "phone": "0912000002", "email": "b@example.com"},
        headers=headers,
    )
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text

    conflict = client.put(
        f"/api/v1/customers/{second.json()['id']}",
        json={"email": "a@example.com"},
        headers=headers,
    )
    assert conflict.status_code == 409, conflict.text
    body = conflict.json()
    assert body["code"] == "CUSTOMER_EMAIL_DUPLICATE"
    assert body["code"] != "CUSTOMER_PHONE_DUPLICATE"
    assert "exactMatch" not in body
    assert "existingCustomers" not in body


def test_update_keeping_own_phone_ok(client, google_jwks):
    headers = _staff_headers(client, google_jwks)
    created = client.post(
        "/api/v1/customers",
        json={"name": "本人", "phone": "0912000003", "email": "self@example.com"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    customer_id = created.json()["id"]

    updated = client.put(
        f"/api/v1/customers/{customer_id}",
        json={"phone": "0912000003", "name": "本人改名"},
        headers=headers,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["phone"] == "0912000003"
    assert updated.json()["name"] == "本人改名"


def test_update_race_email_unique_maps_to_email_duplicate(client, google_jwks):
    headers = _staff_headers(client, google_jwks)
    first = client.post(
        "/api/v1/customers",
        json={"name": "甲", "phone": "0912000004", "email": "race-a@example.com"},
        headers=headers,
    )
    second = client.post(
        "/api/v1/customers",
        json={"name": "乙", "phone": "0912000005", "email": "race-b@example.com"},
        headers=headers,
    )
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text

    with patch.object(CustomerService, "_ensure_email_unique", lambda *args, **kwargs: None):
        conflict = client.put(
            f"/api/v1/customers/{second.json()['id']}",
            json={"email": "race-a@example.com"},
            headers=headers,
        )
    assert conflict.status_code == 409, conflict.text
    body = conflict.json()
    assert body["code"] == "CUSTOMER_EMAIL_DUPLICATE"
    assert body.get("exactMatch") is None
    assert body.get("existingCustomers") is None


def test_update_race_phone_unique_lists_only_other_customer(client, google_jwks):
    headers = _staff_headers(client, google_jwks)
    first = client.post(
        "/api/v1/customers",
        json={"name": "甲", "phone": "0912000006"},
        headers=headers,
    )
    second = client.post(
        "/api/v1/customers",
        json={"name": "乙", "phone": "0912000007"},
        headers=headers,
    )
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    other_id = first.json()["id"]
    self_id = second.json()["id"]

    with patch.object(CustomerService, "_ensure_phone_allowed", lambda *args, **kwargs: None):
        conflict = client.put(
            f"/api/v1/customers/{self_id}",
            json={"phone": "0912000006"},
            headers=headers,
        )
    assert conflict.status_code == 409, conflict.text
    body = conflict.json()
    assert body["code"] == "CUSTOMER_PHONE_DUPLICATE"
    assert body["exactMatch"] is True
    ids = [row["id"] for row in body["existingCustomers"]]
    assert ids == [other_id]
    assert self_id not in ids


def test_create_race_email_unique_maps_to_email_duplicate(client, google_jwks):
    headers = _staff_headers(client, google_jwks)
    first = client.post(
        "/api/v1/customers",
        json={"name": "甲", "phone": "0912000008", "email": "create-a@example.com"},
        headers=headers,
    )
    assert first.status_code == 201, first.text

    with patch.object(CustomerService, "_ensure_email_unique", lambda *args, **kwargs: None):
        conflict = client.post(
            "/api/v1/customers",
            json={"name": "乙", "phone": "0912000009", "email": "create-a@example.com"},
            headers=headers,
        )
    assert conflict.status_code == 409, conflict.text
    body = conflict.json()
    assert body["code"] == "CUSTOMER_EMAIL_DUPLICATE"
    assert body.get("exactMatch") is None
    assert body.get("existingCustomers") is None