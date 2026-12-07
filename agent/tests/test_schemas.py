"""schemas 目录的查找规则。

重点测一件事：`pip install -e` 装完之后，用户在**自己的项目目录**里跑
`serve` 也要能找到 schema，不能强求他站在仓库根目录。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pact_agent.cli import resolve_schemas

REPO = Path(__file__).resolve().parents[2]


def test_explicit_path_wins(tmp_path: Path) -> None:
    for name in ("message.schema.json",):
        (tmp_path / name).write_text("{}", encoding="utf-8")
    assert resolve_schemas(str(tmp_path)) == tmp_path


def test_env_var_is_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "message.schema.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("PACT_SCHEMAS", str(tmp_path))
    assert resolve_schemas(None) == tmp_path


def test_falls_back_to_source_tree_from_any_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不在仓库根目录、也没设 PACT_SCHEMAS 时，靠包位置反推回仓库。"""
    monkeypatch.delenv("PACT_SCHEMAS", raising=False)
    monkeypatch.chdir(tmp_path)
    found = resolve_schemas(None)
    assert (found / "message.schema.json").is_file()
    assert found == REPO / "schemas"


def test_clear_error_when_nothing_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PACT_SCHEMAS", raising=False)
    monkeypatch.chdir(tmp_path)
    # 把源码树那条路堵掉，模拟装坏了/拷走了一半
    monkeypatch.setattr(
        "pact_agent.cli.__file__", str(tmp_path / "pact_agent" / "cli.py")
    )
    with pytest.raises(SystemExit) as exc:
        resolve_schemas(None)
    assert "找不到 schemas" in str(exc.value)
