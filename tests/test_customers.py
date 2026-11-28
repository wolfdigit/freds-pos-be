"""會員等級（normal 普通 / watch 待觀察 / blocked 封鎖）CRUD 與篩選測試。"""

from src.db.session import SessionFactory
from src.models.customer import Customer
from tests.test_auth import STAFF_EMAIL, _add_account, _add_store, _auth, _login, _select

STORE = "奇可門市"


def _staff_headers(client, google_jwks) -> dict[str, str]:
    _add_account(STAFF_EMAIL, "staff", "店員乙")
    _add_store(STORE)
    login = _login(client, google_jwks, STAFF_EMAIL)
    _select(client, login["token"], STORE)
    return _auth(login["token"])


def test_customer_vip_tiers_create_update_and_filter(client, google_jwks):
    headers = _staff_headers(client, google_jwks)

    # 未指定 vipTier 預設為 normal（普通）
    r_default = client.post(
        "/api/v1/customers",
        json={"name": "王小明", "phone": "0911000001"},
        headers=headers,
    )
    assert r_default.status_code == 201, r_default.text
    c_default = r_default.json()
    assert c_default["vipTier"] == "normal"
    assert c_default["vipTierName"] == "普通"

    # 建立 watch（待觀察）與 blocked（封鎖）
    r_watch = client.post(
        "/api/v1/customers",
        json={"name": "李觀察", "phone": "0911000002", "vipTier": "watch"},
        headers=headers,
    )
    assert r_watch.status_code == 201, r_watch.text
    assert r_watch.json()["vipTier"] == "watch"
    assert r_watch.json()["vipTierName"] == "待觀察"

    r_blocked = client.post(
        "/api/v1/customers",
        json={"name": "陳封鎖", "phone": "0911000003", "vipTier": "blocked"},
        headers=headers,
    )
    assert r_blocked.status_code == 201, r_blocked.text
    c_blocked = r_blocked.json()
    assert c_blocked["vipTier"] == "blocked"
    assert c_blocked["vipTierName"] == "封鎖"

    # 更新等級 normal -> blocked -> watch
    r_upd = client.put(
        f"/api/v1/customers/{c_default['id']}",
        json={"vipTier": "blocked"},
        headers=headers,
    )
    assert r_upd.status_code == 200, r_upd.text
    assert r_upd.json()["vipTier"] == "blocked"
    assert r_upd.json()["vipTierName"] == "封鎖"

    # 依等級篩選
    res_blocked = client.get("/api/v1/customers?vipTier=blocked", headers=headers)
    assert res_blocked.status_code == 200, res_blocked.text
    assert res_blocked.json()["total"] == 2
    assert {item["name"] for item in res_blocked.json()["items"]} == {"王小明", "陳封鎖"}

    res_watch = client.get("/api/v1/customers?vipTier=watch", headers=headers)
    assert res_watch.status_code == 200, res_watch.text
    assert res_watch.json()["total"] == 1
    assert res_watch.json()["items"][0]["name"] == "李觀察"

    res_all = client.get("/api/v1/customers?vipTier=ALL", headers=headers)
    assert res_all.status_code == 200, res_all.text
    assert res_all.json()["total"] == 3


def test_legacy_vip_tiers_rejected_on_input_and_coerced_on_read(client, google_jwks):
    headers = _staff_headers(client, google_jwks)

    # 舊版等級代碼不可再透過 API 寫入或查詢
    bad_create = client.post(
        "/api/v1/customers",
        json={"name": "舊等級", "phone": "0922000001", "vipTier": "Retail"},
        headers=headers,
    )
    assert bad_create.status_code == 422

    bad_query = client.get("/api/v1/customers?vipTier=Retail", headers=headers)
    assert bad_query.status_code == 422

    # 若資料庫尚有未遷移之舊字串，讀取時安全回退為 normal（普通）
    db = SessionFactory()
    try:
        db.add(
            Customer(
                id="cust-legacy",
                name="舊資料會員",
                phone="0922000002",
                vip_tier="S",
                total_spent=0,
            )
        )
        db.commit()
    finally:
        db.close()

    res = client.get("/api/v1/customers/cust-legacy", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["vipTier"] == "normal"
    assert res.json()["vipTierName"] == "普通"
