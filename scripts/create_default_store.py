#!/usr/bin/env python3
"""快速建立預設門市（並確保三個系統庫存地點存在），供匯入舊資料前使用。

預設行為：
  1. 確保三個系統庫存地點存在（公司總倉、退貨品、預購保留）。
  2. 建立一間預設門市（由 --name 指定，未提供時於終端互動輸入），綁定：
     - 正常庫存：公司總倉（可用 --location 指定）
     - 退貨庫存：退貨品（可用 --returned-location 指定）
     - 預購保留：預購保留（可用 --preorder-location 指定）
  3. 冪等：同名門市已存在時不覆蓋、直接回報已存在；若資料庫已有其他門市，新建的門市
     is_default 會設為 False（除非加上 --set-default）。

可選參數：
  --name NAME                   門市名稱（未提供時會提示使用者輸入）
  --online-store NAME           同時建立官網門市（例如 --online-store 官網），讓舊資料「官網」渠道訂單可直接匯入
  --location ID或名稱            正常庫存地點（預設系統地點「公司總倉」）
  --returned-location ID或名稱   退貨庫存地點（預設系統地點「退貨品」）
  --preorder-location ID或名稱   預購保留地點（預設系統地點「預購保留」）
  --product-scope all|list      販售商品範圍（預設 all）
  --set-default                 即使已有其他門市，仍將此門市設為預設門市
  --dry-run                     只試跑顯示結果，不寫入資料庫

連線字串優先順序：--url ＞ --env-file PATH ＞ 環境變數 SQLALCHEMY_DATABASE_URI 或 DATABASE_URL ＞ .env

用法：
  python scripts/create_default_store.py
  python scripts/create_default_store.py --name 本店 --online-store 官網
  python scripts/create_default_store.py --env-file .env.local --dry-run
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional, Sequence, TextIO

_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from sqlalchemy import create_engine, select, update  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from clear_db import (  # noqa: E402
    _read_line,
    redact_database_url,
    resolve_database_url,
)
from src.models.location import InventoryLocation  # noqa: E402
from src.models.system import StoreBranch  # noqa: E402
from src.services.inventory_service import ensure_locations  # noqa: E402


def _find_location(db: Session, query: Optional[str], *, system_role: str) -> Optional[InventoryLocation]:
    rows = list(db.scalars(select(InventoryLocation).order_by(InventoryLocation.display_order, InventoryLocation.id)))
    if not query:
        for loc in rows:
            if loc.system_role == system_role:
                return loc
        return None
    q = query.strip()
    for loc in rows:
        if loc.id == q or loc.name == q:
            return loc
    return None


def _existing_locations(db: Session) -> str:
    rows = list(db.scalars(select(InventoryLocation).order_by(InventoryLocation.display_order, InventoryLocation.id)))
    return ", ".join(f"{r.name} ({r.id})" for r in rows) or "(無)"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="快速建立預設門市（供匯入舊資料前使用）")
    parser.add_argument("--name", default=None, help="門市名稱（未提供時會提示使用者輸入）")
    parser.add_argument(
        "--online-store",
        default=None,
        help="同時建立官網門市（例如：官網），綁定相同庫存地點",
    )
    parser.add_argument("--location", default=None, help="正常庫存地點 ID 或名稱（預設：公司總倉）")
    parser.add_argument("--returned-location", default=None, help="退貨庫存地點 ID 或名稱（預設：退貨品）")
    parser.add_argument("--preorder-location", default=None, help="預購保留地點 ID 或名稱（預設：預購保留）")
    parser.add_argument("--product-scope", choices=["all", "list"], default="all", help="販售商品範圍（預設：all）")
    parser.add_argument("--set-default", action="store_true", help="即使已有其他門市，仍將此門市設為預設門市")
    parser.add_argument("--dry-run", action="store_true", help="只試跑不寫入資料庫")
    parser.add_argument("--url", default=None, help="資料庫連線字串（覆寫環境變數與 .env）")
    parser.add_argument("--env-file", default=None, help="指定 .env 檔案路徑")
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    stdin: Optional[TextIO] = None,
    stdout: Optional[TextIO] = None,
    stderr: Optional[TextIO] = None,
) -> int:
    inp = stdin or sys.stdin
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    args = build_parser().parse_args(list(argv) if argv is not None else None)

    if args.name is None:
        print("請輸入門市名稱：", end="", file=out)
        out.flush()
        entered = _read_line(inp)
        if entered is None or not entered.strip():
            print("未輸入門市名稱，已取消。", file=err)
            return 2
        store_name = entered.strip()
    else:
        store_name = args.name.strip()
        if not store_name:
            print("Error: --name 不可空白", file=err)
            return 2

    online_name = args.online_store.strip() if args.online_store is not None else None
    if args.online_store is not None and not online_name:
        print("Error: --online-store 不可空白", file=err)
        return 2

    try:
        db_url = resolve_database_url(cli_url=args.url, env_file=args.env_file)
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=err)
        return 2

    redacted = redact_database_url(db_url)
    print(f"Database: {redacted}", file=out)

    engine = create_engine(db_url)
    try:
        with Session(engine) as db:
            ensure_locations(db)
            normal = _find_location(db, args.location, system_role="company")
            if normal is None:
                print(
                    f"Error: 找不到正常庫存地點：{args.location or '公司總倉'}。現有地點：{_existing_locations(db)}",
                    file=err,
                )
                db.rollback()
                return 2
            returned = _find_location(db, args.returned_location, system_role="defective")
            if returned is None:
                print(
                    f"Error: 找不到退貨庫存地點：{args.returned_location or '退貨品'}。現有地點：{_existing_locations(db)}",
                    file=err,
                )
                db.rollback()
                return 2
            preorder = _find_location(db, args.preorder_location, system_role="preorder")
            if preorder is None:
                print(
                    f"Error: 找不到預購保留地點：{args.preorder_location or '預購保留'}。現有地點：{_existing_locations(db)}",
                    file=err,
                )
                db.rollback()
                return 2

            targets: List[tuple[str, bool]] = [(store_name, True)]
            if online_name and online_name != store_name:
                targets.append((online_name, False))

            has_any_store = db.scalar(select(StoreBranch.name).limit(1)) is not None
            actions: List[str] = []

            for name, is_primary in targets:
                existing = db.get(StoreBranch, name)
                if existing is not None:
                    if is_primary and args.set_default and not existing.is_default:
                        db.execute(update(StoreBranch).values(is_default=False))
                        existing.is_default = True
                        actions.append(f"更新預設門市：{name}（is_default=True）")
                    else:
                        actions.append(
                            f"已存在（略過）：{name}（is_default={existing.is_default}）"
                        )
                    continue

                make_default = is_primary and (not has_any_store or args.set_default)
                if make_default and has_any_store:
                    db.execute(update(StoreBranch).values(is_default=False))
                db.add(
                    StoreBranch(
                        name=name,
                        is_default=make_default,
                        inventory_location_id=normal.id,
                        returned_inventory_location_id=returned.id,
                        preorder_inventory_location_id=preorder.id,
                        product_scope=args.product_scope,
                    )
                )
                has_any_store = True
                actions.append(
                    f"建立門市：{name}（is_default={make_default}、"
                    f"庫存={normal.name}、退貨={returned.name}、預購={preorder.name}、"
                    f"商品範圍={args.product_scope}）"
                )

            if args.dry_run:
                db.rollback()
                print("[Dry run] 尚未寫入資料庫：", file=out)
            else:
                db.commit()
                print("完成：", file=out)
            for line in actions:
                print(f"  - {line}", file=out)
        return 0
    except SQLAlchemyError as exc:
        orig = getattr(exc, "orig", None) or exc
        first = (str(orig).strip().splitlines() or [""])[0]
        print(f"Database error ({type(orig).__name__}): {first}", file=err)
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
