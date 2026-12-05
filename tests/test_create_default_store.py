"""scripts/create_default_store.py 測試：建立預設門市、冪等、官網門市、指定地點與 dry-run。"""

from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from src.db.base import Base
from src.models.location import InventoryLocation
from src.models.system import StoreBranch
from src.services.inventory_service import COMPANY_LOCATION_ID, DEFECTIVE_LOCATION_ID, PREORDER_LOCATION_ID

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "create_default_store.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("freds_create_default_store", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["freds_create_default_store"] = module
    spec.loader.exec_module(module)
    return module


script = _load_script()


@pytest.fixture
def db_url(tmp_path):
    path = tmp_path / "store.db"
    url = f"sqlite:///{path}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    return url


def _run(db_url, *extra, stdin_text=""):
    out, err = io.StringIO(), io.StringIO()
    code = script.main(["--url", db_url, *extra], stdin=io.StringIO(stdin_text), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_creates_default_store_and_system_locations_idempotently(db_url):
    # 未帶 --name 時提示輸入；dry-run 不寫入
    code, out, err = _run(db_url, "--dry-run", stdin_text="總店\n")
    assert code == 0, err
    assert "請輸入門市名稱：" in out
    assert "[Dry run]" in out
    assert "建立門市：總店" in out
    engine = create_engine(db_url)
    with Session(engine) as db:
        assert list(db.scalars(select(StoreBranch))) == []
    engine.dispose()

    # 實際執行：互動輸入名稱並自動確保三個系統庫存地點存在
    code, out, err = _run(db_url, stdin_text="總店\n")
    assert code == 0, err
    assert "建立門市：總店" in out
    engine = create_engine(db_url)
    with Session(engine) as db:
        stores = list(db.scalars(select(StoreBranch)))
        assert len(stores) == 1
        s = stores[0]
        assert s.name == "總店"
        assert s.is_default is True
        assert s.inventory_location_id == COMPANY_LOCATION_ID
        assert s.returned_inventory_location_id == DEFECTIVE_LOCATION_ID
        assert s.preorder_inventory_location_id == PREORDER_LOCATION_ID
        assert s.product_scope == "all"
    engine.dispose()

    # 重跑冪等
    code, out, err = _run(db_url, "--name", "總店")
    assert code == 0, err
    assert "已存在（略過）：總店" in out


def test_creates_custom_store_with_online_store_and_custom_location(db_url):
    engine = create_engine(db_url)
    with Session(engine) as db:
        db.add(InventoryLocation(id="loc-custom", name="台北門市倉", is_default=False, display_order=1))
        db.commit()
    engine.dispose()

    code, out, err = _run(
        db_url, "--name", "台北店", "--online-store", "官網", "--location", "台北門市倉", "--product-scope", "list"
    )
    assert code == 0, err
    assert "建立門市：台北店" in out
    assert "建立門市：官網" in out

    engine = create_engine(db_url)
    with Session(engine) as db:
        stores = {s.name: s for s in db.scalars(select(StoreBranch))}
        assert set(stores) == {"台北店", "官網"}
        assert stores["台北店"].is_default is True
        assert stores["台北店"].inventory_location_id == "loc-custom"
        assert stores["台北店"].product_scope == "list"
        assert stores["官網"].is_default is False
        assert stores["官網"].inventory_location_id == "loc-custom"
    engine.dispose()


def test_set_default_switches_default_when_store_already_exists(db_url):
    code, _, err = _run(db_url, "--name", "一號店")
    assert code == 0, err
    code, _, err = _run(db_url, "--name", "二號店")
    assert code == 0, err

    engine = create_engine(db_url)
    with Session(engine) as db:
        stores = {s.name: s for s in db.scalars(select(StoreBranch))}
        assert stores["一號店"].is_default is True
        assert stores["二號店"].is_default is False
    engine.dispose()

    code, out, err = _run(db_url, "--name", "二號店", "--set-default")
    assert code == 0, err
    assert "更新預設門市：二號店" in out
    engine = create_engine(db_url)
    with Session(engine) as db:
        stores = {s.name: s for s in db.scalars(select(StoreBranch))}
        assert stores["一號店"].is_default is False
        assert stores["二號店"].is_default is True
    engine.dispose()


def test_invalid_arguments_and_missing_location(db_url):
    code, _, err = _run(db_url, stdin_text="\n")
    assert code == 2 and "未輸入門市名稱" in err
    code, _, err = _run(db_url, stdin_text="")
    assert code == 2 and "未輸入門市名稱" in err
    code, _, err = _run(db_url, "--name", "   ")
    assert code == 2 and "--name" in err
    code, _, err = _run(db_url, "--name", "本店", "--location", "不存在的地點")
    assert code == 2 and "找不到正常庫存地點" in err
