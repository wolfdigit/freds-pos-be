#!/usr/bin/env python3
"""清空 Fred's POS 資料庫資料，只保留登入帳號。

預設是試跑（dry-run）：只列出會保留／清空的資料表與列數，不會刪除任何資料。
加上 --execute 才會真正刪除，而且必須手動輸入畫面顯示的「host/資料庫名稱」確認。
無法提供確認字串時（例如空的 stdin）會安全中止，不會刪除資料。沒有略過確認的開關。

會保留：
  - oauth_account（Google 登入白名單／帳號）
  - alembic_version（migration 版本）

其餘資料表都會清空，包含門市（store_branch）、庫存據點（inventory_location）
以及所有營運資料。

連線字串由 --url、環境變數 SQLALCHEMY_DATABASE_URI 或 DATABASE_URL 提供
（都沒有設定時，才會讀專案根目錄的 .env）。支援 postgres:// 與 postgresql://。
畫面與紀錄不會顯示資料庫密碼。

用法：
  python scripts/clear_db.py
  python scripts/clear_db.py --execute
  python scripts/clear_db.py --url postgresql://user@127.0.0.1:5432/freds_pos
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Sequence, TextIO

from sqlalchemy import MetaData, Table, create_engine, func, inspect, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.engine.url import URL

PRESERVE = frozenset({"oauth_account", "alembic_version"})


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def normalize_database_url(uri: str) -> str:
    if uri.startswith("postgres://"):
        return "postgresql+psycopg2://" + uri[len("postgres://") :]
    if uri.startswith("postgresql://"):
        return "postgresql+psycopg2://" + uri[len("postgresql://") :]
    return uri


def resolve_database_url(cli_url: Optional[str] = None, environ: Optional[dict] = None) -> str:
    env = environ if environ is not None else os.environ
    raw = (cli_url or "").strip() or (env.get("SQLALCHEMY_DATABASE_URI") or "").strip() or (
        env.get("DATABASE_URL") or ""
    ).strip()
    if not raw:
        env_file = repo_root() / ".env"
        if env_file.is_file():
            from dotenv import dotenv_values

            values = dotenv_values(env_file)
            raw = (values.get("SQLALCHEMY_DATABASE_URI") or values.get("DATABASE_URL") or "").strip()
    if not raw:
        raise ValueError("Set SQLALCHEMY_DATABASE_URI, DATABASE_URL, or pass --url")
    return normalize_database_url(raw)


def redact_database_url(url: URL | str) -> str:
    parsed = make_url(url) if isinstance(url, str) else url
    return parsed.render_as_string(hide_password=True)


def confirmation_target(url: URL | str) -> str:
    """Host/database name the operator must type. Never includes a password."""
    parsed = make_url(url) if isinstance(url, str) else url
    database = parsed.database or ""
    if parsed.get_backend_name() == "sqlite":
        return database or "sqlite"
    host = parsed.host or "local"
    if parsed.port and parsed.host:
        host = f"{parsed.host}:{parsed.port}"
    return f"{host}/{database}"


@dataclass(frozen=True)
class WipePlan:
    engine: Engine
    metadata: MetaData
    preserved: list[Table]
    to_clear: list[Table]


def _reflect(engine: Engine) -> MetaData:
    metadata = MetaData()
    metadata.reflect(bind=engine)
    return metadata


def build_plan(engine: Engine) -> WipePlan:
    metadata = _reflect(engine)
    preserved = [table for table in metadata.sorted_tables if table.name in PRESERVE]
    # 子表在前，SQLite 依此外鍵順序 DELETE。
    to_clear = [table for table in reversed(metadata.sorted_tables) if table.name not in PRESERVE]
    for table in preserved:
        for fk in table.foreign_keys:
            referenced = fk.column.table.name
            if referenced not in PRESERVE:
                raise RuntimeError(
                    f"Refusing: preserved table {table.name} references {referenced}, "
                    "which would be cleared"
                )
    return WipePlan(engine=engine, metadata=metadata, preserved=preserved, to_clear=to_clear)


def _count(conn, table: Table) -> int:
    return int(conn.execute(select(func.count()).select_from(table)).scalar() or 0)


def table_counts(engine: Engine, tables: Iterable[Table]) -> dict[str, int]:
    counts: dict[str, int] = {}
    with engine.connect() as conn:
        for table in tables:
            counts[table.name] = _count(conn, table)
    return counts


def _quote(conn, name: str) -> str:
    return conn.dialect.identifier_preparer.quote(name)


def execute_wipe(engine: Engine, tables: Sequence[Table]) -> None:
    """Delete rows from the given tables in a single transaction.

    PostgreSQL uses TRUNCATE ... RESTART IDENTITY without CASCADE, listing only
    the tables to clear, so preserved tables (oauth_account, alembic_version)
    are never truncated even if a cleared table references them.
    """
    if not tables:
        return
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            names = ", ".join(_quote(conn, table.name) for table in tables)
            conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY"))
            return

        # SQLite 沒有 TRUNCATE。先把自我參照的外鍵設成 NULL，再依相依順序 DELETE。
        if engine.dialect.name == "sqlite":
            conn.execute(text("PRAGMA foreign_keys = ON"))
        for table in tables:
            assignments = []
            for fk in table.foreign_keys:
                if fk.column.table.name == table.name and fk.parent.nullable:
                    assignments.append(fk.parent)
            if assignments:
                values = {column.key: None for column in assignments}
                conn.execute(table.update().values(**values))
        for table in tables:
            conn.execute(table.delete())
        if engine.dialect.name == "sqlite":
            inspector = inspect(conn)
            if inspector.has_table("sqlite_sequence"):
                names = [table.name for table in tables]
                placeholders = ", ".join(f":n{i}" for i in range(len(names)))
                conn.execute(
                    text(f"DELETE FROM sqlite_sequence WHERE name IN ({placeholders})"),
                    {f"n{i}": name for i, name in enumerate(names)},
                )


def format_report(plan: WipePlan, counts: dict[str, int], target: str, redacted_url: str) -> str:
    lines = [
        f"Database: {target}",
        f"URL: {redacted_url}",
        "Preserve:",
    ]
    if plan.preserved:
        for table in sorted(plan.preserved, key=lambda item: item.name):
            lines.append(f"  {table.name:32} {counts.get(table.name, 0)} rows")
    else:
        lines.append("  (none of the preserved tables exist in this database)")
    missing_preserved = sorted(PRESERVE - {table.name for table in plan.preserved})
    if missing_preserved:
        lines.append("  missing: " + ", ".join(missing_preserved))
    lines.append("Clear:")
    if plan.to_clear:
        for table in sorted(plan.to_clear, key=lambda item: item.name):
            lines.append(f"  {table.name:32} {counts.get(table.name, 0)} rows")
    else:
        lines.append("  (nothing to clear)")
    return "\n".join(lines)


def _read_confirmation(stdin: TextIO) -> Optional[str]:
    try:
        line = stdin.readline()
    except EOFError:
        return None
    if line == "":
        return None
    return line.strip()


def main(
    argv: Optional[Sequence[str]] = None,
    stdin: Optional[TextIO] = None,
    stdout: Optional[TextIO] = None,
    stderr: Optional[TextIO] = None,
) -> int:
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    stderr = stderr if stderr is not None else sys.stderr

    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="actually delete (default is dry run)",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="database URL (otherwise SQLALCHEMY_DATABASE_URI or DATABASE_URL)",
    )
    args = parser.parse_args(argv)

    try:
        raw_url = resolve_database_url(args.url)
    except ValueError as exc:
        print(str(exc), file=stderr)
        return 2

    url = make_url(raw_url)
    target = confirmation_target(url)
    redacted = redact_database_url(url)
    engine = create_engine(url)
    try:
        try:
            plan = build_plan(engine)
        except RuntimeError as exc:
            print(str(exc), file=stderr)
            return 2

        counts = table_counts(engine, list(plan.preserved) + list(plan.to_clear))
        print(format_report(plan, counts, target, redacted), file=stdout)

        if not args.execute:
            print("\nDry run only. Re-run with --execute to delete.", file=stdout)
            return 0

        print(
            f"\nType '{target}' to permanently delete the listed rows:",
            file=stdout,
        )
        stdout.flush()
        typed = _read_confirmation(stdin)
        if typed is None:
            print("No confirmation received. Nothing deleted.", file=stderr)
            return 1
        if typed != target:
            print("Confirmation did not match. Nothing deleted.", file=stderr)
            return 1

        execute_wipe(engine, plan.to_clear)
        print("Done.", file=stdout)
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
