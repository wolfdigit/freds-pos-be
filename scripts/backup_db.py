#!/usr/bin/env python3
"""備份 Fred's POS 資料庫（唯讀，不會改資料）。

連線字串優先順序與 clear_db.py 相同：--url ＞ --env-file PATH ＞
環境變數 SQLALCHEMY_DATABASE_URI 或 DATABASE_URL ＞ 專案根目錄的 .env。
畫面會顯示確認用的「帳號@host:port/資料庫名稱」（例如
postgres.abcd1234fake@db.example.com:5432/postgres），不會顯示密碼。
正式與測試站若共用同一個 pooler 主機，會靠帳號（Supabase 為
postgres.<project-ref>）區分。

PostgreSQL 使用 pg_dump 自訂格式（-Fc --no-owner --no-privileges），
只備份 public schema（--schema=public），不含 auth、storage 等其他 schema。
預設寫到 backups/freds-pos-<資料庫或帳號>-YYYYMMDD-HHMM.dump
（時間為台北時間），可用 --output 指定路徑。SQLite 則複製資料庫檔，
副檔名為 .db。

Supabase transaction pooler（埠 6543）無法可靠執行 pg_dump，會直接結束
並請改用 session pooler（埠 5432）或直連。pg_dump 主要版本比伺服器舊
時也會結束。找不到 pg_dump 時會提示安裝 PostgreSQL client。

備份是唯讀操作：非終端機（或加上 --yes）會直接開始；在終端機則先
顯示目標，按 Enter 後才執行（Ctrl-C 可取消）。

還原（會先清掉目標庫既有物件，請只對可丟棄的資料庫執行；把連線字串
換成目標庫，不要把密碼寫進指令）：

  pg_restore --no-owner --clean -d postgresql://USER@HOST:PORT/DBNAME backups/freds-pos-example-20260102-1530.dump

用法：
  python scripts/backup_db.py
  python scripts/backup_db.py --env-file .env.local
  python scripts/backup_db.py --url postgresql://user@127.0.0.1:5432/freds_pos --yes
  python scripts/backup_db.py --output /tmp/freds.dump --yes
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence, TextIO

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.engine.url import URL
from sqlalchemy.exc import SQLAlchemyError

_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from clear_db import (  # noqa: E402
    _is_tty,
    _read_line,
    confirmation_target,
    redact_database_url,
    repo_root,
    resolve_database_url,
)
from src.core.timeutil import TAIPEI  # noqa: E402

TRANSACTION_POOLER_PORT = 6543
_SAFE_LABEL = re.compile(r"[^A-Za-z0-9._-]+")
_PG_DUMP_VERSION = re.compile(r"(\d+)\.\d+")


class BackupError(Exception):
    """User-facing backup failure."""


def to_libpq_url(url: URL | str, *, include_password: bool = False) -> str:
    """Convert a SQLAlchemy URL (including postgresql+psycopg2) to libpq form.

    The password is omitted unless include_password=True. Never print a URL
    built with include_password=True.
    """
    parsed = make_url(url) if isinstance(url, str) else url
    if parsed.get_backend_name() == "sqlite":
        raise ValueError("SQLite URLs cannot be converted to libpq form")
    password = parsed.password if include_password else None
    libpq = URL.create(
        drivername="postgresql",
        username=parsed.username,
        password=password,
        host=parsed.host,
        port=parsed.port,
        database=parsed.database,
        query=parsed.query,
    )
    return libpq.render_as_string(hide_password=False)


def backup_label(url: URL | str) -> str:
    """Filename token: postgres.<project-ref> when present, otherwise dbname."""
    parsed = make_url(url) if isinstance(url, str) else url
    if parsed.get_backend_name() == "sqlite":
        raw = Path(parsed.database or "sqlite").stem or "sqlite"
    else:
        user = parsed.username or ""
        database = parsed.database or ""
        if "." in user:
            raw = user
        elif database:
            raw = database
        elif user:
            raw = user
        else:
            raw = "db"
    label = _SAFE_LABEL.sub("-", raw).strip(".-")
    return label or "db"


def default_backup_path(
    url: URL | str,
    *,
    now: Optional[datetime] = None,
    root: Optional[Path] = None,
) -> Path:
    stamp = (now or datetime.now(TAIPEI)).strftime("%Y%m%d-%H%M")
    parsed = make_url(url) if isinstance(url, str) else url
    ext = "db" if parsed.get_backend_name() == "sqlite" else "dump"
    return (root or repo_root()) / "backups" / f"freds-pos-{backup_label(parsed)}-{stamp}.{ext}"


def check_transaction_pooler_port(url: URL | str) -> None:
    parsed = make_url(url) if isinstance(url, str) else url
    if parsed.port == TRANSACTION_POOLER_PORT:
        raise BackupError(
            "這個連線使用 transaction pooler 埠 6543，pg_dump 無法可靠執行。"
            "請改用 session pooler（埠 5432）或資料庫直連。"
        )


def parse_pg_dump_major(version_text: str) -> int:
    match = _PG_DUMP_VERSION.search(version_text or "")
    if not match:
        raise BackupError(f"無法解析 pg_dump 版本：{version_text!r}")
    return int(match.group(1))


def server_major_from_version_num(server_version_num: int | str) -> int:
    return int(server_version_num) // 10000


def check_pg_dump_version(dump_major: int, server_major: int) -> None:
    if dump_major < server_major:
        raise BackupError(
            f"pg_dump 主要版本是 {dump_major}，比伺服器 {server_major} 舊，無法備份。"
            "請安裝與伺服器相同或更新的 PostgreSQL client（postgresql-client）。"
        )


def find_pg_dump(path: Optional[str] = None) -> str:
    found = path or shutil.which("pg_dump")
    if not found:
        raise BackupError(
            "找不到 pg_dump。請先安裝 PostgreSQL client 並確認它在 PATH 裡"
            "（例如：apt install postgresql-client）。"
        )
    return found


def pg_dump_command_and_env(
    url: URL | str,
    output: Path,
    *,
    pg_dump: str = "pg_dump",
) -> tuple[list[str], dict[str, str]]:
    """Build pg_dump argv and env updates. Password only goes into PGPASSWORD."""
    parsed = make_url(url) if isinstance(url, str) else url
    dbname = to_libpq_url(parsed, include_password=False)
    cmd = [
        pg_dump,
        "-Fc",
        "--no-owner",
        "--no-privileges",
        "--schema=public",
        "--no-password",
        "-f",
        str(output),
        "--dbname",
        dbname,
    ]
    env: dict[str, str] = {}
    if parsed.password is not None:
        env["PGPASSWORD"] = parsed.password
    return cmd, env


def fetch_server_version_num(url: str) -> int:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            value = conn.execute(text("SHOW server_version_num")).scalar()
        if value is None:
            raise BackupError("無法讀取伺服器版本（SHOW server_version_num 為空）。")
        return int(value)
    except SQLAlchemyError as exc:
        orig = getattr(exc, "orig", None) or exc
        first = (str(orig).strip().splitlines() or [""])[0]
        raise BackupError(
            f"無法連線以讀取伺服器版本（{type(orig).__name__}）：{first}"
        ) from exc
    finally:
        engine.dispose()


def read_pg_dump_version(pg_dump: str) -> str:
    try:
        completed = subprocess.run(
            [pg_dump, "--version"],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise BackupError(f"無法執行 pg_dump --version：{exc}") from exc
    text_out = (completed.stdout or completed.stderr or "").strip()
    if completed.returncode != 0:
        raise BackupError(f"pg_dump --version 失敗：{text_out or completed.returncode}")
    return text_out


def sqlite_source_path(url: URL | str) -> Path:
    parsed = make_url(url) if isinstance(url, str) else url
    database = parsed.database or ""
    if not database or database == ":memory:":
        raise BackupError("無法備份記憶體中的 SQLite 資料庫，請改用檔案路徑。")
    path = Path(database)
    if not path.is_file():
        raise BackupError(f"找不到 SQLite 資料庫檔：{path}")
    return path


def _print_target(url: str, stdout: TextIO) -> str:
    target = confirmation_target(url)
    print(f"Database: {redact_database_url(url)}", file=stdout)
    print(f"Target:   {target}", file=stdout)
    return target


def _confirm_if_tty(
    target: str,
    *,
    skip: bool,
    stdin: TextIO,
    stdout: TextIO,
    stderr: TextIO,
) -> Optional[int]:
    if skip or not _is_tty(stdin):
        return None
    print(
        f"\nPress Enter to backup '{target}' (read-only), or Ctrl-C to cancel:",
        file=stdout,
    )
    stdout.flush()
    line = _read_line(stdin)
    if line is None:
        print("Cancelled. Nothing written.", file=stderr)
        return 1
    return None


def _run_pg_dump(cmd: Sequence[str], env_updates: dict[str, str], stderr: TextIO) -> None:
    merged = os.environ.copy()
    merged.update(env_updates)
    try:
        completed = subprocess.run(
            list(cmd),
            check=False,
            capture_output=True,
            text=True,
            env=merged,
        )
    except OSError as exc:
        raise BackupError(f"無法執行 pg_dump：{exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip() or str(completed.returncode)
        raise BackupError(f"pg_dump 失敗（exit {completed.returncode}）：{detail}")
    leftover = (completed.stderr or "").strip()
    if leftover:
        print(leftover, file=stderr)


def _restore_hint(url: str, output: Path) -> str:
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite":
        return f"還原 SQLite：把 {output} 複製到要使用的資料庫檔路徑。"
    libpq = to_libpq_url(url, include_password=False)
    return (
        "還原（會先清掉目標庫既有物件，請只對可丟棄的資料庫執行）：\n"
        f"  pg_restore --no-owner --clean -d {libpq} {output}"
    )


def build_parser() -> argparse.ArgumentParser:
    return argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )


def main(
    argv: Optional[Sequence[str]] = None,
    stdin: Optional[TextIO] = None,
    stdout: Optional[TextIO] = None,
    stderr: Optional[TextIO] = None,
) -> int:
    inp = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr

    parser = build_parser()
    parser.add_argument(
        "--url",
        default=None,
        help="database URL (otherwise --env-file, SQLALCHEMY_DATABASE_URI, or DATABASE_URL)",
    )
    parser.add_argument(
        "--env-file",
        dest="env_file",
        default=None,
        metavar="PATH",
        help="read SQLALCHEMY_DATABASE_URI / DATABASE_URL from this file (overrides env vars)",
    )
    parser.add_argument(
        "--output",
        default=None,
        metavar="PATH",
        help="backup file path (default: backups/freds-pos-<name>-YYYYMMDD-HHMM.dump)",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="skip the Enter prompt on a TTY",
    )
    argv_list = list(argv) if argv is not None else None
    try:
        # argparse writes --help to sys.stdout; keep it on the injected streams.
        old_out, old_err = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = out, err
        args = parser.parse_args(argv_list)
    finally:
        sys.stdout, sys.stderr = old_out, old_err

    try:
        raw_url = resolve_database_url(args.url, env_file=args.env_file)
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=err)
        return 2

    target = _print_target(raw_url, out)
    parsed = make_url(raw_url)
    output = Path(args.output) if args.output else default_backup_path(raw_url)

    try:
        if parsed.get_backend_name() == "sqlite":
            source = sqlite_source_path(raw_url)
            cancelled = _confirm_if_tty(
                target, skip=args.yes, stdin=inp, stdout=out, stderr=err
            )
            if cancelled is not None:
                return cancelled
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, output)
        else:
            check_transaction_pooler_port(raw_url)
            pg_dump = find_pg_dump()
            dump_major = parse_pg_dump_major(read_pg_dump_version(pg_dump))
            server_major = server_major_from_version_num(fetch_server_version_num(raw_url))
            check_pg_dump_version(dump_major, server_major)
            cancelled = _confirm_if_tty(
                target, skip=args.yes, stdin=inp, stdout=out, stderr=err
            )
            if cancelled is not None:
                return cancelled
            output.parent.mkdir(parents=True, exist_ok=True)
            cmd, env_updates = pg_dump_command_and_env(
                raw_url, output, pg_dump=pg_dump
            )
            _run_pg_dump(cmd, env_updates, err)
    except BackupError as exc:
        print(f"Error: {exc}", file=err)
        return 1

    size = output.stat().st_size if output.is_file() else 0
    print(f"Wrote {output} ({size} bytes)", file=out)
    print(_restore_hint(raw_url, output), file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
