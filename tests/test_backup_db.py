"""scripts/backup_db.py：URL 轉換、密碼不外洩、pooler／版本檢查，以及本機 pg_dump。"""

from __future__ import annotations

import importlib.util
import io
import os
import shutil
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from src.core.timeutil import TAIPEI

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "backup_db.py"
SECRET = "super-secret"
FAKE_POOLER_HOST = "aws-0-ap-southeast-1.pooler.supabase.com"
FAKE_USER_PROD = "postgres.abcd1234fake"
FAKE_USER_STAGING = "postgres.efgh5678fake"


def _load_script():
    spec = importlib.util.spec_from_file_location("freds_backup_db", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["freds_backup_db"] = module
    spec.loader.exec_module(module)
    return module


backup = _load_script()


def _run(*extra, url: str | None = None, stdin_text: str = ""):
    out, err = io.StringIO(), io.StringIO()
    argv = list(extra)
    if url is not None:
        argv = ["--url", url, *argv]
    code = backup.main(argv, stdin=io.StringIO(stdin_text), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def _fake_pg_url(*, user=FAKE_USER_PROD, password=SECRET, port=5432, database="postgres"):
    return (
        f"postgresql+psycopg2://{user}:{password}@{FAKE_POOLER_HOST}:{port}/{database}"
    )


def test_to_libpq_url_strips_driver_and_password_by_default():
    url = (
        "postgresql+psycopg2://user:super-secret@127.0.0.1:5432/freds?sslmode=require"
    )
    converted = backup.to_libpq_url(url)
    assert converted.startswith("postgresql://")
    assert "+psycopg2" not in converted
    assert SECRET not in converted
    assert "user@127.0.0.1:5432/freds" in converted
    assert "sslmode=require" in converted
    with_password = backup.to_libpq_url(url, include_password=True)
    assert SECRET in with_password
    assert with_password.startswith("postgresql://")


def test_pg_dump_command_keeps_password_only_in_env():
    output = Path("/tmp/freds-pos-example.dump")
    cmd, env = backup.pg_dump_command_and_env(_fake_pg_url(), output)
    joined = " ".join(cmd)
    assert SECRET not in joined
    assert cmd[0] == "pg_dump"
    assert "-Fc" in cmd
    assert "--no-owner" in cmd
    assert "--no-privileges" in cmd
    assert "--schema=public" in cmd
    assert "--no-password" in cmd
    assert "-f" in cmd and str(output) in cmd
    assert env["PGPASSWORD"] == SECRET
    dbname = cmd[cmd.index("--dbname") + 1]
    assert SECRET not in dbname
    assert dbname.startswith("postgresql://")
    assert FAKE_USER_PROD in dbname


def test_default_backup_path_uses_taipei_time_and_user_ref():
    now = datetime(2026, 1, 2, 15, 30, tzinfo=TAIPEI)
    path = backup.default_backup_path(_fake_pg_url(), now=now, root=Path("/repo"))
    assert path == Path(
        f"/repo/backups/freds-pos-{FAKE_USER_PROD}-20260102-1530.dump"
    )
    staging = backup.default_backup_path(
        _fake_pg_url(user=FAKE_USER_STAGING), now=now, root=Path("/repo")
    )
    assert FAKE_USER_STAGING in staging.name
    assert path != staging
    local = backup.default_backup_path(
        "postgresql://box@127.0.0.1:5432/freds_pos", now=now, root=Path("/repo")
    )
    assert local.name == "freds-pos-freds_pos-20260102-1530.dump"


def test_transaction_pooler_port_is_rejected():
    with pytest.raises(backup.BackupError, match="6543"):
        backup.check_transaction_pooler_port(_fake_pg_url(port=6543))
    backup.check_transaction_pooler_port(_fake_pg_url(port=5432))


def test_main_rejects_transaction_pooler_without_running_dump(monkeypatch):
    called = {"dump": False, "connect": False}

    def _should_not_run(*_a, **_k):
        called["dump"] = True
        raise AssertionError("pg_dump should not run for port 6543")

    monkeypatch.setattr(backup, "_run_pg_dump", _should_not_run)
    monkeypatch.setattr(
        backup,
        "fetch_server_version_num",
        lambda url: called.__setitem__("connect", True) or 170012,
    )
    code, out, err = _run("--yes", url=_fake_pg_url(port=6543))
    assert code == 1
    assert "6543" in err
    assert "session pooler" in err or "5432" in err
    assert SECRET not in out and SECRET not in err
    assert FAKE_USER_PROD in out
    assert not called["dump"]
    assert not called["connect"]


def test_version_check_helpers():
    assert backup.parse_pg_dump_major("pg_dump (PostgreSQL) 17.12 (Debian 17.12-0+deb13u1)") == 17
    assert backup.parse_pg_dump_major("pg_dump (PostgreSQL) 16.8") == 16
    assert backup.server_major_from_version_num(170012) == 17
    assert backup.server_major_from_version_num("160008") == 16
    backup.check_pg_dump_version(17, 17)
    backup.check_pg_dump_version(17, 16)
    with pytest.raises(backup.BackupError, match="16"):
        backup.check_pg_dump_version(16, 17)


def test_main_fails_when_pg_dump_is_older_than_server(monkeypatch, tmp_path):
    monkeypatch.setattr(backup, "find_pg_dump", lambda: "/usr/bin/pg_dump")
    monkeypatch.setattr(backup, "read_pg_dump_version", lambda _cmd: "pg_dump (PostgreSQL) 16.8")
    monkeypatch.setattr(backup, "fetch_server_version_num", lambda _url: 170012)
    ran = {"dump": False}

    def _should_not_run(*_a, **_k):
        ran["dump"] = True

    monkeypatch.setattr(backup, "_run_pg_dump", _should_not_run)
    output = tmp_path / "older.dump"
    code, out, err = _run("--yes", "--output", str(output), url=_fake_pg_url())
    assert code == 1
    assert "16" in err and "17" in err
    assert SECRET not in out and SECRET not in err
    assert not ran["dump"]
    assert not output.exists()


def test_main_mocked_dump_hides_password_and_prints_restore_hint(monkeypatch, tmp_path):
    captured = {}

    def _fake_run(cmd, env_updates, stderr):
        captured["cmd"] = list(cmd)
        captured["env"] = dict(env_updates)
        Path(cmd[cmd.index("-f") + 1]).write_bytes(b"FAKE-DUMP")

    monkeypatch.setattr(backup, "find_pg_dump", lambda: "/usr/bin/pg_dump")
    monkeypatch.setattr(backup, "read_pg_dump_version", lambda _cmd: "pg_dump (PostgreSQL) 17.12")
    monkeypatch.setattr(backup, "fetch_server_version_num", lambda _url: 170012)
    monkeypatch.setattr(backup, "_run_pg_dump", _fake_run)
    output = tmp_path / "ok.dump"
    code, out, err = _run("--yes", "--output", str(output), url=_fake_pg_url())
    assert code == 0, err
    assert "Wrote" in out and str(output) in out
    assert "pg_restore --no-owner --clean -d" in out
    assert SECRET not in out and SECRET not in err
    assert SECRET not in " ".join(captured["cmd"])
    assert captured["env"]["PGPASSWORD"] == SECRET
    assert output.read_bytes() == b"FAKE-DUMP"


def test_main_reports_missing_pg_dump(monkeypatch):
    monkeypatch.setattr(backup, "find_pg_dump", backup.find_pg_dump)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    # find_pg_dump was already imported as a function using shutil.which at call time
    monkeypatch.setattr(backup.shutil, "which", lambda _name: None)
    code, out, err = _run("--yes", url=_fake_pg_url())
    assert code == 1
    assert "pg_dump" in err
    assert "postgresql-client" in err
    assert SECRET not in out and SECRET not in err


def test_help_includes_restore_command():
    out, err = io.StringIO(), io.StringIO()
    with pytest.raises(SystemExit) as exc:
        backup.main(["--help"], stdout=out, stderr=err)
    assert exc.value.code == 0
    text = out.getvalue()
    assert "pg_restore --no-owner --clean -d" in text
    assert "--yes" in text


def test_sqlite_copies_file(tmp_path):
    src = tmp_path / "app.db"
    src.write_bytes(b"sqlite-bytes")
    dest = tmp_path / "backups" / "copy.db"
    code, out, err = _run("--yes", "--output", str(dest), url=f"sqlite:///{src}")
    assert code == 0, err
    assert dest.read_bytes() == b"sqlite-bytes"
    assert "Wrote" in out
    assert "複製" in out
    assert SECRET not in out


def test_sqlite_memory_is_rejected():
    code, out, err = _run("--yes", url="sqlite:///:memory:")
    assert code == 1
    assert "記憶體" in err or "SQLite" in err


def _local_postgres_url() -> str | None:
    """Throwaway local server only (unix socket or loopback). Never a remote/prod URL."""
    candidates = [
        "postgresql+psycopg2://box@/postgres?host=/var/run/postgresql",
        "postgresql+psycopg2://postgres@/postgres?host=/var/run/postgresql",
    ]
    for url in candidates:
        engine = None
        try:
            engine = create_engine(url)
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return url
        except Exception:
            continue
        finally:
            if engine is not None:
                engine.dispose()
    return None


@pytest.mark.skipif(shutil.which("pg_dump") is None, reason="pg_dump 未安裝")
def test_real_pg_dump_against_local_throwaway_db(tmp_path):
    admin_url = _local_postgres_url()
    if admin_url is None:
        pytest.skip("本機沒有可連線的測試用 PostgreSQL")
    db_name = f"freds_backup_{uuid.uuid4().hex[:12]}"
    parsed = make_url(admin_url)
    user = parsed.username or "box"
    query = dict(parsed.query)
    host = parsed.host or query.get("host")
    dump_url = str(
        make_url(admin_url).set(database=db_name)
    )
    # Recreate without accidentally copying a password into assertions later.
    if parsed.password:
        pytest.skip("本機管理連線帶有密碼，略過以免寫進測試輸出")
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{db_name}"'))
        try:
            engine = create_engine(dump_url)
            with engine.begin() as conn:
                conn.execute(text("CREATE TABLE qa_backup_marker (id int primary key, note text)"))
                conn.execute(text("INSERT INTO qa_backup_marker (id, note) VALUES (1, 'qa-only')"))
                conn.execute(text("CREATE SCHEMA qa_auth"))
                conn.execute(text("CREATE TABLE qa_auth.qa_backup_other_schema (id int primary key)"))
            engine.dispose()
            output = tmp_path / "local.dump"
            code, out, err = _run("--yes", "--output", str(output), url=dump_url)
            assert code == 0, err
            assert output.is_file() and output.stat().st_size > 0
            assert "pg_restore --no-owner --clean -d" in out
            listed = subprocess.run(
                ["pg_restore", "-l", str(output)],
                check=False,
                capture_output=True,
                text=True,
            )
            assert listed.returncode == 0, listed.stderr
            assert "qa_backup_marker" in listed.stdout
            assert "qa_backup_other_schema" not in listed.stdout
            schemas = [
                line.split()[-2]
                for line in listed.stdout.splitlines()
                if " SCHEMA - " in line
            ]
            assert set(schemas) <= {"public"}, schemas
        finally:
            with admin.connect() as conn:
                conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :n AND pid <> pg_backend_pid()"
                    ),
                    {"n": db_name},
                )
                conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}"'))
    finally:
        admin.dispose()
    # Silence unused if host is only used for debugging
    _ = (user, host)
