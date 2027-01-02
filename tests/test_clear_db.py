"""scripts/clear_db.py：試跑不刪資料，確認失敗也不刪，成功執行後只保留帳號與 migration 版本。"""

from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from src.models.auth import AuthSession
from src.models.checkout import (
    CheckoutOrder,
    CheckoutOrderItem,
    CheckoutPayment,
    CheckoutPaymentChange,
)
from src.models.customer import Customer
from src.models.location import InventoryLocation, InventoryMovement, InventoryReceipt
from src.models.product import Product, ProductInventory
from src.models.system import OAuthAccount, StoreBranch, StoreProduct

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "clear_db.py"

EXPECTED_CLEARED = frozenset(
    {
        "auth_session",
        "checkout_order",
        "checkout_order_item",
        "checkout_payment",
        "checkout_payment_change",
        "customer",
        "inventory_location",
        "inventory_movement",
        "inventory_receipt",
        "product",
        "product_inventory",
        "store_branch",
        "store_product",
    }
)
PRESERVED = frozenset({"oauth_account", "alembic_version"})
ADMIN_EMAIL = "keep-admin@example.com"
STAFF_EMAIL = "keep-staff@example.com"
ADMIN_ID = "acc-keep-admin"
STAFF_ID = "acc-keep-staff"
ALEMBIC_STAMP = "testrev000000000000000000000000"


def _load_script():
    spec = importlib.util.spec_from_file_location("freds_clear_db", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # dataclass + future annotations 需要模組先掛上 sys.modules。
    sys.modules["freds_clear_db"] = module
    spec.loader.exec_module(module)
    return module


clear_db = _load_script()


def _utc() -> datetime:
    return datetime(2026, 12, 1, 4, 0, 0, tzinfo=timezone.utc)


def _prepare_sqlite(path: Path):
    engine = create_engine(f"sqlite:///{path}")
    from src.db.base import Base

    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE alembic_version ("
                "version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            )
        )
        conn.execute(
            text("INSERT INTO alembic_version (version_num) VALUES (:v)"),
            {"v": ALEMBIC_STAMP},
        )
    return engine


def _seed_all_tables(engine) -> None:
    """每一張應用資料表都至少寫一列，含 store_branch 對 inventory_location 的外鍵、
    結帳明細自我參照，以及 auth_session 指向 oauth_account。"""
    now = _utc()
    SessionLocal = sessionmaker(bind=engine)
    db: Session = SessionLocal()
    try:
        db.add_all(
            [
                OAuthAccount(
                    email=ADMIN_EMAIL, id=ADMIN_ID, role="admin", name="保留管理員"
                ),
                OAuthAccount(
                    email=STAFF_EMAIL, id=STAFF_ID, role="staff", name="保留店員"
                ),
                InventoryLocation(
                    id="loc-main", name="清空測試-門市倉", is_default=False, display_order=91
                ),
                InventoryLocation(
                    id="loc-ret", name="清空測試-退貨倉", is_default=False, display_order=92
                ),
                InventoryLocation(
                    id="loc-pre", name="清空測試-預購倉", is_default=False, display_order=93
                ),
            ]
        )
        db.flush()
        db.add(
            StoreBranch(
                name="清空測試門市",
                is_default=True,
                inventory_location_id="loc-main",
                returned_inventory_location_id="loc-ret",
                preorder_inventory_location_id="loc-pre",
                product_scope="list",
            )
        )
        db.add(
            Product(
                id="prod-1",
                sku="SKU-1",
                normalized_sku="sku-1",
                barcode="4710000000001",
                brand="品牌",
                name="測試車",
                scale="1/64",
                list_price=1000,
                status="active",
                deleted=False,
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        db.add_all(
            [
                StoreProduct(
                    store_name="清空測試門市",
                    product_id="prod-1",
                    created_at=now,
                    created_by="保留管理員",
                ),
                ProductInventory(
                    product_id="prod-1",
                    location="loc-main",
                    location_name="門市倉庫",
                    quantity=8,
                ),
                Customer(
                    id="cus-1",
                    name="測試會員",
                    phone="0911111111",
                    phone_normalized="0911111111",
                    vip_tier="normal",
                    total_spent=1000,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        db.flush()
        db.add(
            CheckoutOrder(
                id="ord-1",
                order_number="SO-20261201-0001",
                branch_id="清空測試門市",
                branch_name="清空測試門市",
                cashier_id=ADMIN_ID,
                cashier_name="保留管理員",
                status="completed",
                customer_id="cus-1",
                customer_name="測試會員",
                customer_phone="0911111111",
                items_subtotal=1000,
                discount_amount=0,
                shipping_fee=0,
                total_amount=1000,
                business_date=date(2026, 12, 1),
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        db.add(
            CheckoutOrderItem(
                id="item-1",
                order_id="ord-1",
                line_no=1,
                product_id="prod-1",
                sku="SKU-1",
                name="測試車",
                scale="1/64",
                brand="品牌",
                original_price=1000,
                unit_price=1000,
                is_manual_price=False,
                quantity=1,
                subtotal=1000,
                points_discount_applied=False,
                preorder_pickup=False,
                returned_quantity=0,
            )
        )
        db.flush()
        db.add(
            CheckoutOrderItem(
                id="item-2",
                order_id="ord-1",
                line_no=2,
                product_id="prod-1",
                sku="SKU-1",
                name="測試車（退）",
                scale="1/64",
                brand="品牌",
                original_price=1000,
                unit_price=1000,
                is_manual_price=False,
                quantity=-1,
                subtotal=-1000,
                points_discount_applied=False,
                preorder_pickup=False,
                returned_quantity=0,
                original_order_item_id="item-1",
            )
        )
        db.add_all(
            [
                CheckoutPayment(
                    id="pay-1",
                    order_id="ord-1",
                    line_no=1,
                    type="cash",
                    name="現金",
                    amount=0,
                ),
                CheckoutPaymentChange(
                    id="chg-1",
                    order_id="ord-1",
                    changed_at=now,
                    changed_by_account_id=ADMIN_ID,
                    changed_by_name="保留管理員",
                    store_name="清空測試門市",
                    before_json='[{"type":"cash"}]',
                    after_json='[{"type":"line_pay"}]',
                    reason="測試",
                ),
                InventoryReceipt(
                    id="rcpt-1",
                    location_id="loc-main",
                    location_name="門市倉庫",
                    supplier="供應商",
                    operator_name="保留管理員",
                    created_at=now,
                ),
                InventoryMovement(
                    id="mov-1",
                    type="restock",
                    product_id="prod-1",
                    sku="SKU-1",
                    name="測試車",
                    location_id="loc-main",
                    location_name="門市倉庫",
                    quantity_delta=8,
                    quantity_after=8,
                    source_type="receipt",
                    source_id="rcpt-1",
                    seq=0,
                    operator_name="保留管理員",
                    created_at=now,
                ),
                AuthSession(
                    id="sess-1",
                    account_id=ADMIN_ID,
                    email=ADMIN_EMAIL,
                    store_name="清空測試門市",
                    created_at=now,
                    expires_at=datetime(2026, 12, 2, 4, 0, 0, tzinfo=timezone.utc),
                ),
            ]
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _counts(engine) -> dict[str, int]:
    inspector = inspect(engine)
    result = {}
    with engine.connect() as conn:
        for name in inspector.get_table_names():
            quoted = conn.dialect.identifier_preparer.quote(name)
            result[name] = int(conn.execute(text(f"SELECT COUNT(*) FROM {quoted}")).scalar() or 0)
    return result


def _oauth_rows(engine) -> list[tuple[str, str, str, str | None]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT email, id, role, name FROM oauth_account ORDER BY email")
        ).fetchall()
    return [(row[0], row[1], row[2], row[3]) for row in rows]


def _alembic_versions(engine) -> list[str]:
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT version_num FROM alembic_version ORDER BY version_num")).fetchall()
    return [row[0] for row in rows]


class _TtyStdin(io.StringIO):
    def isatty(self) -> bool:
        return True


def _run(url: str, *extra: str, confirm: str | None = None, menu: str | None = None, tty: bool = False, env_file: str | None = None, argv_url: bool = True):
    stdout = io.StringIO()
    stderr = io.StringIO()
    parts: list[str] = []
    if menu is not None:
        parts.append(menu)
    if confirm is not None:
        parts.append(confirm)
    stdin_text = ("\n".join(parts) + "\n") if parts else ""
    stdin = _TtyStdin(stdin_text) if tty else io.StringIO(stdin_text)
    argv: list[str] = []
    if argv_url:
        argv.extend(["--url", url])
    if env_file is not None:
        argv.extend(["--env-file", env_file])
    argv.extend(extra)
    code = clear_db.main(
        argv,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
    )
    return code, stdout.getvalue(), stderr.getvalue()


def _assert_seeded(engine) -> None:
    counts = _counts(engine)
    for name in EXPECTED_CLEARED | {"oauth_account"}:
        assert name in counts, f"missing table {name}"
        assert counts[name] >= 1, f"{name} should have been seeded"
    assert counts["oauth_account"] == 2
    assert "alembic_version" in counts
    assert counts["alembic_version"] >= 1


def _assert_wiped(engine, expected_alembic: list[str]) -> None:
    counts = _counts(engine)
    for name in EXPECTED_CLEARED:
        assert counts.get(name, 0) == 0, f"{name} should be empty, got {counts.get(name)}"
    assert _oauth_rows(engine) == [
        (ADMIN_EMAIL, ADMIN_ID, "admin", "保留管理員"),
        (STAFF_EMAIL, STAFF_ID, "staff", "保留店員"),
    ]
    assert _alembic_versions(engine) == expected_alembic
    assert counts["oauth_account"] == 2
    assert counts["alembic_version"] == len(expected_alembic)


def test_normalize_postgres_schemes():
    assert clear_db.normalize_database_url("postgres://u:p@h/db").startswith(
        "postgresql+psycopg2://"
    )
    assert clear_db.normalize_database_url("postgresql://u:p@h/db").startswith(
        "postgresql+psycopg2://"
    )
    assert "postgres://" not in clear_db.normalize_database_url("postgres://u:p@h/db")


def test_redact_database_url_hides_password():
    redacted = clear_db.redact_database_url("postgresql://user:super-secret@127.0.0.1:5432/freds")
    assert "super-secret" not in redacted
    assert "user" in redacted
    assert "127.0.0.1" in redacted
    assert "freds" in redacted
    target = clear_db.confirmation_target("postgresql://user:super-secret@127.0.0.1:5432/freds")
    assert "super-secret" not in target
    assert target == "user@127.0.0.1:5432/freds"


def test_confirmation_target_includes_username_and_hides_password():
    # Fake Supabase-style pooler URLs that share host/port/dbname and differ only by user.
    prod = (
        "postgresql://postgres.abcd1234fake:super-secret@"
        "aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres"
    )
    staging = (
        "postgresql://postgres.efgh5678fake:super-secret@"
        "aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres"
    )
    prod_target = clear_db.confirmation_target(prod)
    staging_target = clear_db.confirmation_target(staging)
    assert prod_target != staging_target
    assert prod_target == (
        "postgres.abcd1234fake@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres"
    )
    assert staging_target == (
        "postgres.efgh5678fake@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres"
    )
    assert "super-secret" not in prod_target
    assert "super-secret" not in staging_target


def test_confirmation_target_decodes_urlencoded_username_and_omits_password():
    url = "postgresql://postgres%2Eabcd1234fake:p%40ssword@host.example:6543/postgres"
    target = clear_db.confirmation_target(url)
    assert target == "postgres.abcd1234fake@host.example:6543/postgres"
    assert "p@ssword" not in target
    assert "p%40ssword" not in target


def test_confirmation_target_omits_missing_user_and_port():
    assert clear_db.confirmation_target("postgresql://127.0.0.1/freds") == "127.0.0.1/freds"
    assert clear_db.confirmation_target("postgresql://user@127.0.0.1/freds") == "user@127.0.0.1/freds"


def test_confirmation_target_sqlite_unchanged():
    assert clear_db.confirmation_target("sqlite:////tmp/freds.db") == "/tmp/freds.db"
    assert clear_db.confirmation_target("sqlite:///relative.db") == "relative.db"
    assert clear_db.confirmation_target("sqlite://") == "sqlite"
    assert clear_db.confirmation_target("sqlite:///:memory:") == ":memory:"


def test_resolve_url_prefers_cli_then_sqlalchemy_then_database_url(monkeypatch, tmp_path):
    monkeypatch.setattr(clear_db, "repo_root", lambda: tmp_path)
    monkeypatch.delenv("SQLALCHEMY_DATABASE_URI", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    env = {}
    env["DATABASE_URL"] = "sqlite:///from-database-url.db"
    assert clear_db.resolve_database_url(None, environ=env).endswith("from-database-url.db")
    env["SQLALCHEMY_DATABASE_URI"] = "sqlite:///from-sqlalchemy.db"
    assert clear_db.resolve_database_url(None, environ=env).endswith("from-sqlalchemy.db")
    assert clear_db.resolve_database_url("sqlite:///from-cli.db", environ=env).endswith("from-cli.db")


def test_missing_url_returns_2(monkeypatch, tmp_path):
    monkeypatch.setattr(clear_db, "repo_root", lambda: tmp_path)
    monkeypatch.delenv("SQLALCHEMY_DATABASE_URI", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    stdout, stderr = io.StringIO(), io.StringIO()
    code = clear_db.main([], stdin=io.StringIO(), stdout=stdout, stderr=stderr)
    assert code == 2
    assert "SQLALCHEMY_DATABASE_URI" in stderr.getvalue()


def test_execute_wipe_does_not_use_cascade():
    import inspect as inspect_module

    source = inspect_module.getsource(clear_db.execute_wipe)
    assert "TRUNCATE" in source
    assert "CASCADE" not in source.replace("without CASCADE", "")


@pytest.fixture
def sqlite_db(tmp_path):
    path = tmp_path / "freds.db"
    engine = _prepare_sqlite(path)
    _seed_all_tables(engine)
    _assert_seeded(engine)
    url = f"sqlite:///{path}"
    try:
        yield engine, url
    finally:
        engine.dispose()


def test_dry_run_leaves_sqlite_data_and_reports_counts(sqlite_db):
    engine, url = sqlite_db
    before = _counts(engine)
    oauth_before = _oauth_rows(engine)
    alembic_before = _alembic_versions(engine)
    code, stdout, stderr = _run(url)
    assert code == 0
    assert stderr == ""
    assert "Dry run only" in stdout
    assert "Preserve:" in stdout
    assert "oauth_account" in stdout
    assert "alembic_version" in stdout
    assert "Clear:" in stdout
    for name in EXPECTED_CLEARED:
        assert name in stdout
        assert f"{before[name]} rows" in stdout or str(before[name]) in stdout
    assert "2 rows" in stdout  # two oauth accounts
    assert _counts(engine) == before
    assert _oauth_rows(engine) == oauth_before
    assert _alembic_versions(engine) == alembic_before


def test_confirmation_mismatch_aborts_without_deleting_sqlite(sqlite_db):
    engine, url = sqlite_db
    before = _counts(engine)
    code, stdout, stderr = _run(url, "--execute", confirm="wrong-target")
    assert code == 1
    assert "Confirmation did not match" in stderr
    assert "Done." not in stdout
    assert _counts(engine) == before


def test_execute_without_confirmation_aborts_sqlite(sqlite_db):
    engine, url = sqlite_db
    before = _counts(engine)
    code, stdout, stderr = _run(url, "--execute", confirm=None)
    assert code == 1
    assert "No confirmation received" in stderr
    assert _counts(engine) == before


def test_execute_with_valid_confirmation_wipes_sqlite_and_preserves_accounts(sqlite_db):
    engine, url = sqlite_db
    target = clear_db.confirmation_target(url)
    code, stdout, stderr = _run(url, "--execute", confirm=target)
    assert code == 0, stderr
    assert "Done." in stdout
    assert "super-secret" not in stdout
    assert stderr == ""
    _assert_wiped(engine, [ALEMBIC_STAMP])


def test_cli_subprocess_dry_run_sqlite(sqlite_db):
    engine, url = sqlite_db
    before = _counts(engine)
    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--url", url],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Dry run only" in result.stdout
    assert _counts(engine) == before


def _postgres_admin_url() -> str | None:
    explicit = os.environ.get("CLEAR_DB_PG_ADMIN_URL", "").strip()
    candidates = [explicit] if explicit else []
    candidates.append("postgresql+psycopg2:///postgres")
    for url in candidates:
        engine = create_engine(url)
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return url
        except Exception:
            continue
        finally:
            engine.dispose()
    return None


def _alembic_upgrade(url: str) -> None:
    env = os.environ.copy()
    env["SQLALCHEMY_DATABASE_URI"] = url
    env.pop("ENV_FILE", None)
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "alembic upgrade head failed\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )


@pytest.fixture
def postgres_db():
    admin_url = _postgres_admin_url()
    if not admin_url:
        pytest.skip("local PostgreSQL is not available for peer-auth / CLEAR_DB_PG_ADMIN_URL")
    name = f"freds_clear_{uuid.uuid4().hex[:16]}"
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    # Unix-socket URL as the current OS user (password-less peer auth).
    url = f"postgresql+psycopg2:///{name}"
    engine = None
    try:
        _alembic_upgrade(url)
        engine = create_engine(url)
        _seed_all_tables(engine)
        _assert_seeded(engine)
        present = set(inspect(engine).get_table_names())
        assert EXPECTED_CLEARED <= present
        assert PRESERVED <= present
        yield engine, url
    finally:
        if engine is not None:
            engine.dispose()
        with admin.connect() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :name AND pid <> pg_backend_pid()"
                ),
                {"name": name},
            )
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        admin.dispose()


def test_postgres_dry_run_leaves_data(postgres_db):
    engine, url = postgres_db
    before = _counts(engine)
    code, stdout, stderr = _run(url)
    assert code == 0, stderr
    assert "Dry run only" in stdout
    assert "oauth_account" in stdout and "alembic_version" in stdout
    for name in EXPECTED_CLEARED:
        assert name in stdout
    assert _counts(engine) == before


def test_postgres_confirmation_mismatch_aborts(postgres_db):
    engine, url = postgres_db
    before = _counts(engine)
    code, stdout, stderr = _run(url, "--execute", confirm="127.0.0.1/wrong")
    assert code == 1
    assert "Confirmation did not match" in stderr
    assert _counts(engine) == before


def test_postgres_execute_wipes_all_clear_tables_and_preserves_accounts(postgres_db):
    engine, url = postgres_db
    versions_before = _alembic_versions(engine)
    assert versions_before  # alembic upgrade head wrote at least the current revision
    target = clear_db.confirmation_target(url)
    # Peer-auth URL has no host; target should still be typable and must not include a password.
    assert "/" in target
    assert "password" not in target.lower()
    code, stdout, stderr = _run(url, "--execute", confirm=target)
    assert code == 0, stderr
    assert "Done." in stdout
    _assert_wiped(engine, versions_before)
    # 外鍵仍在：重新寫入 oauth_account 以外的資料時，空的門市／據點可以被再建。
    counts = _counts(engine)
    assert counts["store_branch"] == 0
    assert counts["inventory_location"] == 0
    assert counts["auth_session"] == 0


def _order_customer(engine, order_id="ord-1"):
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT customer_id FROM checkout_order WHERE id = :id"),
            {"id": order_id},
        ).scalar()


def test_env_file_overrides_shell_env(tmp_path, monkeypatch):
    env_file = tmp_path / ".env.local"
    env_file.write_text("SQLALCHEMY_DATABASE_URI=sqlite:////tmp/from-env-file.db\n")
    monkeypatch.setenv("SQLALCHEMY_DATABASE_URI", "sqlite:////tmp/from-shell.db")
    monkeypatch.setenv("DATABASE_URL", "sqlite:////tmp/from-database-url.db")
    url = clear_db.resolve_database_url(env_file=env_file, environ=os.environ)
    assert url.endswith("from-env-file.db")
    assert "from-shell" not in url


def test_url_flag_overrides_env_file(tmp_path, monkeypatch):
    env_file = tmp_path / ".env.prod"
    env_file.write_text("SQLALCHEMY_DATABASE_URI=sqlite:////tmp/from-env-file.db\n")
    monkeypatch.setenv("SQLALCHEMY_DATABASE_URI", "sqlite:////tmp/from-shell.db")
    url = clear_db.resolve_database_url(
        "sqlite:////tmp/from-cli.db", env_file=env_file, environ=os.environ
    )
    assert url.endswith("from-cli.db")


def test_missing_env_file_returns_2(tmp_path, monkeypatch):
    monkeypatch.delenv("SQLALCHEMY_DATABASE_URI", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    missing = tmp_path / "no-such.env"
    stdout, stderr = io.StringIO(), io.StringIO()
    code = clear_db.main(
        ["--env-file", str(missing)],
        stdin=io.StringIO(),
        stdout=stdout,
        stderr=stderr,
    )
    assert code == 2
    assert "not found" in stderr.getvalue().lower()
    assert "no-such.env" in stderr.getvalue()


def test_env_file_without_url_returns_2(tmp_path, monkeypatch):
    monkeypatch.delenv("SQLALCHEMY_DATABASE_URI", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    env_file = tmp_path / ".env.empty"
    env_file.write_text("DEBUG=true\n")
    stdout, stderr = io.StringIO(), io.StringIO()
    code = clear_db.main(
        ["--env-file", str(env_file)],
        stdin=io.StringIO(),
        stdout=stdout,
        stderr=stderr,
    )
    assert code == 2
    assert "SQLALCHEMY_DATABASE_URI" in stderr.getvalue() or "DATABASE_URL" in stderr.getvalue()


def test_main_uses_env_file_url(sqlite_db, tmp_path, monkeypatch):
    engine, url = sqlite_db
    env_file = tmp_path / ".env.local"
    env_file.write_text(f"SQLALCHEMY_DATABASE_URI={url}\n")
    monkeypatch.setenv("SQLALCHEMY_DATABASE_URI", "sqlite:////tmp/should-not-use.db")
    code, stdout, stderr = _run(url, argv_url=False, env_file=str(env_file))
    assert code == 0, stderr
    assert "Dry run only" in stdout
    assert "checkout_order" in stdout


def test_only_unknown_group_returns_2(sqlite_db):
    engine, url = sqlite_db
    before = _counts(engine)
    code, stdout, stderr = _run(url, "--only", "widgets")
    assert code == 2
    assert "Unknown group" in stderr
    assert "orders" in stderr
    assert _counts(engine) == before


def test_only_orders_clears_order_tables_only(sqlite_db):
    engine, url = sqlite_db
    before = _counts(engine)
    target = clear_db.confirmation_target(url)
    code, stdout, stderr = _run(url, "--only", "orders", "--execute", confirm=target)
    assert code == 0, stderr
    assert "Auto-included:" not in stdout
    counts = _counts(engine)
    for name in ("checkout_order", "checkout_order_item", "checkout_payment", "checkout_payment_change"):
        assert counts[name] == 0, name
        assert name in stdout
    for name in (
        "customer",
        "product",
        "store_product",
        "store_branch",
        "inventory_location",
        "product_inventory",
        "inventory_receipt",
        "inventory_movement",
        "auth_session",
        "oauth_account",
        "alembic_version",
    ):
        assert counts[name] == before[name], name
    assert _oauth_rows(engine)[0][0] == ADMIN_EMAIL


def _assert_customers_cleared_orders_kept(engine, stdout: str) -> None:
    counts = _counts(engine)
    assert counts["customer"] == 0
    assert counts["checkout_order"] >= 1
    assert counts["checkout_order_item"] >= 1
    assert _order_customer(engine) is None
    assert "customer" in stdout
    assert "Method: DELETE" in stdout
    assert "checkout_order.customer_id" in stdout
    assert counts["product"] >= 1
    assert counts["oauth_account"] == 2


def test_only_customers_nulls_order_customer_id_sqlite(sqlite_db):
    engine, url = sqlite_db
    assert _order_customer(engine) == "cus-1"
    target = clear_db.confirmation_target(url)
    code, stdout, stderr = _run(url, "--only", "customers", "--execute", confirm=target)
    assert code == 0, stderr
    assert "Auto-included:" not in stdout
    _assert_customers_cleared_orders_kept(engine, stdout)


def test_only_products_auto_includes_orders_and_inventory(sqlite_db):
    engine, url = sqlite_db
    before = _counts(engine)
    target = clear_db.confirmation_target(url)
    code, stdout, stderr = _run(url, "--only", "products", "--execute", confirm=target)
    assert code == 0, stderr
    assert "Auto-included:" in stdout
    assert "orders" in stdout
    assert "inventory" in stdout
    assert "product_inventory" in stdout and "→ product" in stdout
    assert "checkout_order_item" in stdout and "→ product" in stdout
    counts = _counts(engine)
    for name in (
        "product",
        "store_product",
        "checkout_order",
        "checkout_order_item",
        "checkout_payment",
        "checkout_payment_change",
        "product_inventory",
        "inventory_receipt",
        "inventory_movement",
    ):
        assert counts[name] == 0, name
    for name in ("store_branch", "inventory_location", "customer", "auth_session", "oauth_account", "alembic_version"):
        assert counts[name] == before[name], name


def test_only_locations_auto_includes_stores_and_inventory(sqlite_db):
    engine, url = sqlite_db
    before = _counts(engine)
    target = clear_db.confirmation_target(url)
    code, stdout, stderr = _run(url, "--only", "locations", "--execute", confirm=target)
    assert code == 0, stderr
    assert "Auto-included:" in stdout
    assert "stores" in stdout
    assert "inventory" in stdout
    counts = _counts(engine)
    for name in (
        "inventory_location",
        "store_branch",
        "store_product",
        "product_inventory",
        "inventory_receipt",
        "inventory_movement",
    ):
        assert counts[name] == 0, name
    for name in (
        "product",
        "customer",
        "checkout_order",
        "checkout_order_item",
        "auth_session",
        "oauth_account",
        "alembic_version",
    ):
        assert counts[name] == before[name], name


def test_interactive_empty_input_aborts(sqlite_db):
    engine, url = sqlite_db
    before = _counts(engine)
    code, stdout, stderr = _run(url, "--interactive", menu="")
    assert code == 1
    assert "Selection aborted" in stderr
    assert "Choice:" in stdout
    assert "1) orders" in stdout
    assert _counts(engine) == before


def test_interactive_invalid_input_aborts(sqlite_db):
    engine, url = sqlite_db
    before = _counts(engine)
    code, stdout, stderr = _run(url, "--interactive", menu="99")
    assert code == 1
    assert "Invalid menu choice" in stderr
    assert "Selection aborted" in stderr
    assert _counts(engine) == before


def test_interactive_pick_customers_by_number(sqlite_db):
    engine, url = sqlite_db
    index = [name for name, _label, _tables in clear_db.ENTITY_GROUPS].index("customers") + 1
    target = clear_db.confirmation_target(url)
    code, stdout, stderr = _run(
        url, "--interactive", "--execute", menu=str(index), confirm=target
    )
    assert code == 0, stderr
    _assert_customers_cleared_orders_kept(engine, stdout)


def test_interactive_pick_all(sqlite_db):
    engine, url = sqlite_db
    target = clear_db.confirmation_target(url)
    code, stdout, stderr = _run(url, "--interactive", "--execute", menu="all", confirm=target)
    assert code == 0, stderr
    assert "Selected: all" in stdout
    _assert_wiped(engine, [ALEMBIC_STAMP])


def test_tty_without_only_shows_menu_and_can_abort(sqlite_db):
    engine, url = sqlite_db
    before = _counts(engine)
    code, stdout, stderr = _run(url, menu="", tty=True)
    assert code == 1
    assert "1) orders" in stdout
    assert "Selection aborted" in stderr
    assert _counts(engine) == before


def test_non_tty_without_only_defaults_to_all_dry_run(sqlite_db):
    engine, url = sqlite_db
    before = _counts(engine)
    code, stdout, stderr = _run(url)
    assert code == 0, stderr
    assert "Choice:" not in stdout
    assert "Selected: all" in stdout
    assert _counts(engine) == before


def test_postgres_only_customers_nulls_order_customer_id(postgres_db):
    engine, url = postgres_db
    assert _order_customer(engine) == "cus-1"
    before_orders = _counts(engine)["checkout_order"]
    target = clear_db.confirmation_target(url)
    code, stdout, stderr = _run(url, "--only", "customers", "--execute", confirm=target)
    assert code == 0, stderr
    _assert_customers_cleared_orders_kept(engine, stdout)
    assert _counts(engine)["checkout_order"] == before_orders


def test_postgres_only_products_auto_includes_and_preserves_stores(postgres_db):
    engine, url = postgres_db
    before = _counts(engine)
    target = clear_db.confirmation_target(url)
    code, stdout, stderr = _run(url, "--only", "products", "--execute", confirm=target)
    assert code == 0, stderr
    assert "Auto-included:" in stdout
    assert "orders" in stdout and "inventory" in stdout
    counts = _counts(engine)
    assert counts["product"] == 0
    assert counts["checkout_order"] == 0
    assert counts["product_inventory"] == 0
    assert counts["store_branch"] == before["store_branch"]
    assert counts["inventory_location"] == before["inventory_location"]
    assert counts["customer"] == before["customer"]
    assert counts["oauth_account"] == before["oauth_account"]


def test_postgres_only_locations_auto_includes_stores_and_inventory(postgres_db):
    engine, url = postgres_db
    before = _counts(engine)
    target = clear_db.confirmation_target(url)
    code, stdout, stderr = _run(url, "--only", "locations", "--execute", confirm=target)
    assert code == 0, stderr
    assert "stores" in stdout and "inventory" in stdout
    counts = _counts(engine)
    assert counts["inventory_location"] == 0
    assert counts["store_branch"] == 0
    assert counts["store_product"] == 0
    assert counts["product"] == before["product"]
    assert counts["checkout_order"] == before["checkout_order"]
    assert counts["oauth_account"] == before["oauth_account"]
