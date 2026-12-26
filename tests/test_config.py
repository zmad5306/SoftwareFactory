"""Tests for FactoryConfig profiles and TargetRepoConfig stack auto-detection."""

from __future__ import annotations

from pathlib import Path

import pytest

from software_factory.config import FactoryConfig, TargetRepoConfig
from software_factory.models import RoleName


def test_example_config_loads_deepseek_and_mac_mini_profiles() -> None:
    example_path = Path(__file__).resolve().parents[1] / "factory.example.yml"
    cfg = FactoryConfig.from_yaml(example_path)

    assert cfg.active_profile == "deepseek"
    assert cfg.role_config(RoleName.PRODUCT_OWNER).model == "deepseek/deepseek-reasoner"
    assert cfg.role_config(RoleName.ARCHITECT).model == "deepseek/deepseek-reasoner"
    assert cfg.role_config(RoleName.CODE_REVIEWER).model == "deepseek/deepseek-reasoner"
    assert cfg.role_config(RoleName.INTERNAL_UAT).model == "deepseek/deepseek-reasoner"
    assert cfg.role_config(RoleName.DEVELOPER).model == "deepseek/deepseek-chat"
    assert cfg.role_config(RoleName.QA_TESTER).model == "deepseek/deepseek-chat"

    cfg.active_profile = "local-mac-mini"
    dev_cfg = cfg.role_config(RoleName.DEVELOPER)
    arch_cfg = cfg.role_config(RoleName.ARCHITECT)
    assert dev_cfg.model == "openai/qwen2.5-coder:32b"
    assert dev_cfg.api_base == "http://mac-mini.local:11434/v1"
    assert arch_cfg.model == dev_cfg.model


def test_invalid_profile_raises() -> None:
    cfg = FactoryConfig(target_repo="owner/repo", active_profile="missing")
    with pytest.raises(ValueError, match="not found"):
        cfg.get_active_profile()


def test_target_repo_config_loads_factory_yml(tmp_path: Path) -> None:
    (tmp_path / ".factory.yml").write_text(
        "stack: python\n"
        "commands:\n"
        "  lint: 'ruff check .'\n"
        "  test: 'pytest -q'\n"
        "timeouts:\n"
        "  command_seconds: 45\n",
        encoding="utf-8",
    )
    target = TargetRepoConfig.load_or_detect(tmp_path)
    assert target.stack == "python"
    assert target.source == ".factory.yml"
    assert target.timeouts.command_seconds == 45
    assert target.commands.ordered_verification_steps() == [
        ("lint", "ruff check ."),
        ("test", "pytest -q"),
    ]


def test_target_repo_auto_detects_python_node_rust_go(tmp_path: Path) -> None:
    py_dir = tmp_path / "py"
    py_dir.mkdir()
    (py_dir / "pyproject.toml").write_text("[tool.ruff]\n[tool.mypy]\n", encoding="utf-8")
    py_cfg = TargetRepoConfig.load_or_detect(py_dir)
    assert py_cfg.stack == "python"
    assert py_cfg.commands.test == "pytest -q"
    assert py_cfg.commands.lint == "ruff check ."

    node_dir = tmp_path / "node"
    node_dir.mkdir()
    (node_dir / "package.json").write_text(
        '{"scripts": {"test": "vitest", "build": "tsc"}}',
        encoding="utf-8",
    )
    node_cfg = TargetRepoConfig.load_or_detect(node_dir)
    assert node_cfg.stack == "node"
    assert node_cfg.commands.test == "npm test"
    assert node_cfg.commands.build == "npm run build"

    go_dir = tmp_path / "go"
    go_dir.mkdir()
    (go_dir / "go.mod").write_text("module example.com/app\n", encoding="utf-8")
    go_cfg = TargetRepoConfig.load_or_detect(go_dir)
    assert go_cfg.stack == "go"
    assert go_cfg.commands.test == "go test ./..."
