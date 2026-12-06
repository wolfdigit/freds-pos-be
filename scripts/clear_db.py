#!/usr/bin/env python3
"""清空 Fred's POS 資料庫資料，只保留登入帳號與 migration 版本。

預設是試跑（dry-run）：只列出會保留／清空的資料表與列數，不會刪除任何資料。
加上 --execute 才會真正刪除，而且必須手動輸入畫面顯示的「帳號@host:port/資料庫名稱」確認（例如 postgres.abcd1234fake@db.example.com:6543/postgres）。
無法提供確認字串時（例如空的 stdin）會安全中止，不會刪除資料。沒有略過確認的開關。

會永遠保留：
  - oauth_account（Google 登入白名單／帳號）
  - alembic_version（migration 版本）

可選要清空的資料範圍（--only 或互動選單）：
  orders      訂單與付款（checkout_order、checkout_order_item、checkout_payment、checkout_payment_change）
  customers   會員（customer）
  products    商品與門市商品清單（product、store_product）
  inventory   庫存數量與異動紀錄（product_inventory、inventory_receipt、inventory_movement）
  stores      門市與門市商品清單（store_branch、store_product）
  locations   庫存據點（inventory_location）
  sessions    登入 session（auth_session）
  all         以上全部，以及資料庫裡其他未保留、未分組的資料表

若選到的資料表被其他未選資料表以 RESTRICT / NO ACTION / CASCADE 等非 SET NULL 外鍵參照，
會自動一併清空那些相依資料（例如選 products 會帶入 orders 與 inventory；
選 locations 會帶入 stores 與 inventory），並在計畫中說明原因。
只清 customers、保留訂單時，因為 checkout_order.customer_id 是 ON DELETE SET NULL，
PostgreSQL 不能用 TRUNCATE，會改用 DELETE，訂單會留下且 customer_id 會被設成空值。

選取方式：
  --only orders,inventory     指定範圍（可重複、可用逗號分隔；all 代表全部）
  --all                       等同 --only all
  --interactive / -i          顯示編號選單（可輸入 1,4、all，或按 Enter 取消）
  在終端機（TTY）且未指定 --only / --all 時，也會顯示互動選單。
  非 TTY（例如管線、測試）且未指定範圍時，預設清全部，避免卡住：
  python scripts/clear_db.py  仍然可以直接試跑。

連線字串優先順序：
  1. --url
  2. --env-file PATH（明確指定時，會覆寫環境變數；檔案不存在則結束）
  3. 環境變數 SQLALCHEMY_DATABASE_URI 或 DATABASE_URL
  4. 專案根目錄的 .env
支援 postgres:// 與 postgresql://。畫面與紀錄不會顯示資料庫密碼。

用法：
  python scripts/clear_db.py
  python scripts/clear_db.py --only orders
  python scripts/clear_db.py --only customers --execute
  python scripts/clear_db.py --env-file .env.local --interactive
  python scripts/clear_db.py --url postgresql://user@127.0.0.1:5432/freds_pos --all --execute
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional, Sequence, TextIO

from sqlalchemy import MetaData, Table, create_engine, func, inspect, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.engine.url import URL

PRESERVE = frozenset({"oauth_account", "alembic_version"})

# (name, 說明, tables) — store_product 同時屬於 products 與 stores。
ENTITY_GROUPS: list[tuple[str, str, frozenset[str]]] = [
    (
        "orders",
        "訂單與付款",
        frozenset(
            {
                "checkout_order",
                "checkout_order_item",
                "checkout_payment",
                "checkout_payment_change",
            }
        ),
    ),
    ("customers", "會員", frozenset({"customer"})),
    ("products", "商品與門市商品清單", frozenset({"product", "store_product"})),
    (
        "inventory",
        "庫存數量與異動紀錄",
        frozenset({"product_inventory", "inventory_receipt", "inventory_movement"}),
    ),
    ("stores", "門市與門市商品清單", frozenset({"store_branch", "store_product"})),
    ("locations", "庫存據點", frozenset({"inventory_location"})),
    ("sessions", "登入 session", frozenset({"auth_session"})),
]

GROUP_TABLES = {name: tables for name, _label, tables in ENTITY_GROUPS}
GROUP_LABELS = {name: label for name, label, _tables in ENTITY_GROUPS}
GROUP_NAMES = [name for name, _label, _tables in ENTITY_GROUPS]
SET_NULL_ACTIONS = frozenset({"SET NULL", "SETDEFAULT", "SET DEFAULT"})


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def normalize_database_url(uri: str) -> str:
    if uri.startswith("postgres://"):
        return "postgresql+psycopg2://" + uri[len("postgres://") :]
    if uri.startswith("postgresql://"):
        return "postgresql+psycopg2://" + uri[len("postgresql://") :]
    return uri


def _url_from_mapping(values: Optional[dict]) -> str:
    if not values:
        return ""
    return (values.get("SQLALCHEMY_DATABASE_URI") or values.get("DATABASE_URL") or "").strip()


def _load_env_file(path: Path, *, required: bool) -> str:
    if not path.is_file():
        if required:
            raise FileNotFoundError(f"Env file not found: {path}")
        return ""
    from dotenv import dotenv_values

    raw = _url_from_mapping(dotenv_values(path))
    if required and not raw:
        raise ValueError(f"{path} has no SQLALCHEMY_DATABASE_URI or DATABASE_URL")
    return raw


def resolve_database_url(
    cli_url: Optional[str] = None,
    environ: Optional[dict] = None,
    env_file: Optional[str | Path] = None,
) -> str:
    """Resolve the database URL.

    Precedence: --url > --env-file (overrides shell env) > env vars >
    repo-root .env.
    """
    env = environ if environ is not None else os.environ
    raw = (cli_url or "").strip()
    if not raw and env_file is not None:
        raw = _load_env_file(Path(env_file), required=True)
    if not raw:
        raw = _url_from_mapping(env)
    if not raw:
        raw = _load_env_file(repo_root() / ".env", required=False)
    if not raw:
        raise ValueError(
            "Set SQLALCHEMY_DATABASE_URI, DATABASE_URL, --url, or --env-file"
        )
    return normalize_database_url(raw)


def redact_database_url(url: URL | str) -> str:
    parsed = make_url(url) if isinstance(url, str) else url
    return parsed.render_as_string(hide_password=True)


def confirmation_target(url: URL | str) -> str:
    """Operator-typed target that identifies the database. Never includes a password.

    PostgreSQL (including Supabase pooler URLs that share a host) uses
    ``user@host:port/dbname``. The username is URL-decoded, so
    ``postgres.abcd1234fake`` can tell prod and staging apart even when the
    ingress host is the same. A missing user or port is omitted. SQLite keeps
    the existing path (or ``sqlite`` when there is no database name).
    """
    parsed = make_url(url) if isinstance(url, str) else url
    database = parsed.database or ""
    if parsed.get_backend_name() == "sqlite":
        return database or "sqlite"
    host = parsed.host or "local"
    if parsed.port and parsed.host:
        host = f"{parsed.host}:{parsed.port}"
    target = f"{host}/{database}"
    if parsed.username:
        target = f"{parsed.username}@{target}"
    return target


def parse_only_values(values: Sequence[str]) -> list[str]:
    """Split repeated / comma-separated --only arguments into group names."""
    names: list[str] = []
    seen: set[str] = set()
    for value in values:
        for part in value.split(","):
            name = part.strip().lower()
            if not name:
                continue
            if name not in seen:
                names.append(name)
                seen.add(name)
    return names


def groups_for_table(table_name: str) -> list[str]:
    return [name for name, _label, tables in ENTITY_GROUPS if table_name in tables]


def _fk_action(fk) -> str:
    action = (fk.ondelete or "NO ACTION").replace("_", " ").strip().upper()
    return action


def _is_set_null(fk) -> bool:
    return _fk_action(fk) in SET_NULL_ACTIONS


@dataclass(frozen=True)
class AutoInclude:
    group: Optional[str]
    table: str
    via: str


@dataclass
class WipePlan:
    engine: Engine
    metadata: MetaData
    preserved: list[Table]
    kept: list[Table]
    to_clear: list[Table]
    selected_groups: list[str]
    auto_includes: list[AutoInclude] = field(default_factory=list)
    use_delete: bool = False
    delete_reasons: list[str] = field(default_factory=list)


def _reflect(engine: Engine) -> MetaData:
    metadata = MetaData()
    metadata.reflect(bind=engine)
    return metadata


def _existing_names(metadata: MetaData) -> set[str]:
    return {table.name for table in metadata.sorted_tables}


def _tables_in_groups(group_names: Iterable[str], existing: set[str]) -> set[str]:
    tables: set[str] = set()
    for name in group_names:
        tables |= set(GROUP_TABLES[name])
    return tables & existing


def expand_selection(
    metadata: MetaData, selected_groups: Sequence[str]
) -> tuple[set[str], list[AutoInclude], list[str]]:
    """Return (table names to clear, auto-include reasons, resolved groups).

    selected_groups containing 'all' clears every non-preserved table, including
    unknown tables that are not in a named group.
    """
    existing = _existing_names(metadata)
    if "all" in selected_groups:
        return {name for name in existing if name not in PRESERVE}, [], ["all"]

    unknown = [name for name in selected_groups if name not in GROUP_TABLES]
    if unknown:
        valid = ", ".join([*GROUP_NAMES, "all"])
        raise ValueError(f"Unknown group: {', '.join(unknown)}. Choose from: {valid}")

    selected = list(selected_groups)
    to_clear = _tables_in_groups(selected, existing)
    auto: list[AutoInclude] = []
    auto_groups: set[str] = set()

    changed = True
    while changed:
        changed = False
        for table in metadata.sorted_tables:
            if table.name in PRESERVE or table.name in to_clear:
                continue
            for fk in table.foreign_keys:
                referenced = fk.column.table.name
                if referenced not in to_clear:
                    continue
                action = _fk_action(fk)
                if action in SET_NULL_ACTIONS:
                    continue
                via = f"{table.name}.{fk.parent.name} → {referenced} ({action})"
                groups = groups_for_table(table.name)
                if len(groups) == 1:
                    group = groups[0]
                    new_tables = _tables_in_groups([group], existing) - to_clear
                    if group not in selected and group not in auto_groups:
                        auto_groups.add(group)
                        auto.append(AutoInclude(group=group, table=table.name, via=via))
                    if new_tables:
                        to_clear |= new_tables
                        changed = True
                else:
                    # 屬於多個群組（例如 store_product）或尚未分組的資料表：只加這一張。
                    to_clear.add(table.name)
                    auto.append(
                        AutoInclude(
                            group=groups[0] if groups else None,
                            table=table.name,
                            via=via,
                        )
                    )
                    changed = True
                break
    resolved = list(selected) + [name for name in GROUP_NAMES if name in auto_groups]
    return to_clear, auto, resolved


def _kept_fk_reasons(metadata: MetaData, to_clear_names: set[str]) -> list[str]:
    reasons: list[str] = []
    for table in metadata.sorted_tables:
        if table.name in to_clear_names:
            continue
        for fk in table.foreign_keys:
            referenced = fk.column.table.name
            if referenced in to_clear_names:
                reasons.append(
                    f"{table.name}.{fk.parent.name} → {referenced} ({_fk_action(fk)})"
                )
    return reasons


def build_plan(engine: Engine, selected_groups: Optional[Sequence[str]] = None) -> WipePlan:
    metadata = _reflect(engine)
    groups = list(selected_groups) if selected_groups else ["all"]
    to_clear_names, auto_includes, resolved = expand_selection(metadata, groups)
    preserved = [table for table in metadata.sorted_tables if table.name in PRESERVE]
    kept = [
        table
        for table in metadata.sorted_tables
        if table.name not in PRESERVE and table.name not in to_clear_names
    ]
    # 子表在前，DELETE 依此外鍵順序。
    to_clear = [table for table in reversed(metadata.sorted_tables) if table.name in to_clear_names]
    for table in preserved:
        for fk in table.foreign_keys:
            referenced = fk.column.table.name
            if referenced in to_clear_names and not _is_set_null(fk):
                raise RuntimeError(
                    f"Refusing: preserved table {table.name} references {referenced} "
                    f"with {_fk_action(fk)}, which would be cleared"
                )
    delete_reasons = _kept_fk_reasons(metadata, to_clear_names)
    return WipePlan(
        engine=engine,
        metadata=metadata,
        preserved=preserved,
        kept=kept,
        to_clear=to_clear,
        selected_groups=resolved,
        auto_includes=auto_includes,
        use_delete=bool(delete_reasons),
        delete_reasons=delete_reasons,
    )


def _count(conn, table: Table) -> int:
    return int(conn.execute(select(func.count()).select_from(table)).scalar() or 0)


def table_counts(engine: Engine, tables: Iterable[Table]) -> dict[str, int]:
    counts: dict[str, int] = {}
    with engine.connect() as conn:
        for table in tables:
            counts[table.name] = _count(conn, table)
    return counts


def group_row_counts(engine: Engine, metadata: Optional[MetaData] = None) -> dict[str, int]:
    metadata = metadata or _reflect(engine)
    existing = {table.name: table for table in metadata.sorted_tables}
    with engine.connect() as conn:
        counts = {}
        for name, _label, tables in ENTITY_GROUPS:
            present = [existing[table] for table in sorted(tables) if table in existing]
            counts[name] = sum(_count(conn, table) for table in present)
        return counts


def _quote(conn, name: str) -> str:
    return conn.dialect.identifier_preparer.quote(name)


def _delete_rows(conn, tables: Sequence[Table]) -> None:
    if conn.dialect.name == "sqlite":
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
    if conn.dialect.name == "sqlite":
        inspector = inspect(conn)
        if inspector.has_table("sqlite_sequence") and tables:
            names = [table.name for table in tables]
            placeholders = ", ".join(f":n{i}" for i in range(len(names)))
            conn.execute(
                text(f"DELETE FROM sqlite_sequence WHERE name IN ({placeholders})"),
                {f"n{i}": name for i, name in enumerate(names)},
            )


def execute_wipe(engine: Engine, tables: Sequence[Table], *, use_delete: bool = False) -> None:
    """Delete rows from the given tables in a single transaction.

    PostgreSQL uses TRUNCATE ... RESTART IDENTITY without CASCADE when no kept
    table references a cleared table. If a kept table has an FK (including
    ON DELETE SET NULL) to a cleared table, PostgreSQL TRUNCATE is not allowed,
    so this falls back to DELETE in foreign-key order. oauth_account is never
    included in the TRUNCATE list.
    """
    if not tables:
        return
    with engine.connect() as conn:
        if engine.dialect.name == "sqlite":
            conn.execute(text("PRAGMA foreign_keys = ON"))
            conn.commit()
        with conn.begin():
            if engine.dialect.name == "postgresql" and not use_delete:
                names = ", ".join(_quote(conn, table.name) for table in tables)
                conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY"))
                return
            _delete_rows(conn, tables)


def format_report(plan: WipePlan, counts: dict[str, int], target: str, redacted_url: str) -> str:
    selected = ", ".join(plan.selected_groups) if plan.selected_groups else "all"
    lines = [
        f"Database: {target}",
        f"URL: {redacted_url}",
        f"Selected: {selected}",
    ]
    if plan.auto_includes:
        lines.append("Auto-included:")
        for item in plan.auto_includes:
            label = item.group or item.table
            lines.append(f"  {label:32} {item.via}")
    if plan.use_delete:
        lines.append("Method: DELETE (kept tables reference cleared tables; TRUNCATE is not allowed)")
        for reason in plan.delete_reasons:
            lines.append(f"  {reason}")
    else:
        lines.append("Method: TRUNCATE (PostgreSQL) or DELETE (SQLite)")
    lines.append("Preserve:")
    if plan.preserved:
        for table in sorted(plan.preserved, key=lambda item: item.name):
            lines.append(f"  {table.name:32} {counts.get(table.name, 0)} rows")
    else:
        lines.append("  (none of the preserved tables exist in this database)")
    missing_preserved = sorted(PRESERVE - {table.name for table in plan.preserved})
    if missing_preserved:
        lines.append("  missing: " + ", ".join(missing_preserved))
    if plan.kept:
        lines.append("Keep:")
        for table in sorted(plan.kept, key=lambda item: item.name):
            lines.append(f"  {table.name:32} {counts.get(table.name, 0)} rows")
    lines.append("Clear:")
    if plan.to_clear:
        for table in sorted(plan.to_clear, key=lambda item: item.name):
            lines.append(f"  {table.name:32} {counts.get(table.name, 0)} rows")
    else:
        lines.append("  (nothing to clear)")
    return "\n".join(lines)


def format_menu(group_counts: dict[str, int], metadata: MetaData) -> str:
    existing = _existing_names(metadata)
    lines = [
        "Select what to clear (comma-separated numbers, a group name, 'all', or Enter to abort):",
    ]
    for index, (name, label, tables) in enumerate(ENTITY_GROUPS, start=1):
        present = sorted(table for table in tables if table in existing)
        table_note = ", ".join(present) if present else "not in this database"
        rows = group_counts.get(name, 0)
        lines.append(
            f"  {index}) {name:10} {label}  [{table_note}]  {rows} rows"
        )
    lines.append("  all) everything except oauth_account and alembic_version")
    return "\n".join(lines)


def parse_menu_selection(raw: Optional[str]) -> Optional[list[str]]:
    """Return selected groups, or None if the user aborted."""
    if raw is None:
        return None
    text_value = raw.strip()
    if not text_value:
        return None
    if text_value.lower() == "all":
        return ["all"]
    parts = [part.strip() for part in text_value.split(",") if part.strip()]
    if not parts:
        return None
    names: list[str] = []
    seen: set[str] = set()
    for part in parts:
        lowered = part.lower()
        if lowered == "all":
            return ["all"]
        if lowered in GROUP_TABLES:
            name = lowered
        elif part.isdigit():
            index = int(part)
            if index < 1 or index > len(ENTITY_GROUPS):
                raise ValueError(f"Invalid menu choice: {part}")
            name = ENTITY_GROUPS[index - 1][0]
        else:
            raise ValueError(f"Invalid menu choice: {part}")
        if name not in seen:
            names.append(name)
            seen.add(name)
    return names


def _read_line(stdin: TextIO) -> Optional[str]:
    try:
        line = stdin.readline()
    except EOFError:
        return None
    if line == "":
        return None
    return line.strip()


def _is_tty(stream: TextIO) -> bool:
    isatty = getattr(stream, "isatty", None)
    return bool(isatty and isatty())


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
        "--only",
        action="append",
        default=None,
        metavar="GROUPS",
        help="comma-separated groups to clear (repeatable). Use 'all' for every non-preserved table",
    )
    parser.add_argument(
        "--all",
        dest="clear_all",
        action="store_true",
        help="clear every table except oauth_account and alembic_version (same as --only all)",
    )
    parser.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="prompt for entity groups even when stdin is not a TTY",
    )
    args = parser.parse_args(argv)

    if args.clear_all and args.only:
        print("Use either --all or --only, not both.", file=stderr)
        return 2

    try:
        raw_url = resolve_database_url(args.url, env_file=args.env_file)
    except (ValueError, FileNotFoundError) as exc:
        print(str(exc), file=stderr)
        return 2

    url = make_url(raw_url)
    target = confirmation_target(url)
    redacted = redact_database_url(url)
    engine = create_engine(url)
    try:
        metadata = _reflect(engine)
        selected: Optional[list[str]]
        if args.clear_all:
            selected = ["all"]
        elif args.only:
            try:
                selected = parse_only_values(args.only)
            except ValueError as exc:
                print(str(exc), file=stderr)
                return 2
            if not selected:
                print("No groups given to --only.", file=stderr)
                return 2
        elif args.interactive or _is_tty(stdin):
            counts = group_row_counts(engine, metadata)
            print(format_menu(counts, metadata), file=stdout)
            print("Choice: ", end="", file=stdout)
            stdout.flush()
            try:
                selected = parse_menu_selection(_read_line(stdin))
            except ValueError as exc:
                print(str(exc), file=stderr)
                print("Selection aborted. Nothing deleted.", file=stderr)
                return 1
            if selected is None:
                print("Selection aborted. Nothing deleted.", file=stderr)
                return 1
        else:
            # 非 TTY、沒有 --only / --all：維持舊行為，試跑時預設清全部，避免卡住。
            selected = ["all"]

        try:
            plan = build_plan(engine, selected)
        except (RuntimeError, ValueError) as exc:
            print(str(exc), file=stderr)
            return 2

        counts = table_counts(
            engine, list(plan.preserved) + list(plan.kept) + list(plan.to_clear)
        )
        print(format_report(plan, counts, target, redacted), file=stdout)

        if not args.execute:
            print("\nDry run only. Re-run with --execute to delete.", file=stdout)
            return 0

        print(
            f"\nType '{target}' to permanently delete the listed rows:",
            file=stdout,
        )
        stdout.flush()
        typed = _read_line(stdin)
        if typed is None:
            print("No confirmation received. Nothing deleted.", file=stderr)
            return 1
        if typed != target:
            print("Confirmation did not match. Nothing deleted.", file=stderr)
            return 1

        execute_wipe(engine, plan.to_clear, use_delete=plan.use_delete)
        print("Done.", file=stdout)
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
