"""Tests for FactoryConfig profiles and TargetRepoConfig stack auto-detection."""

from __future__ import annotations

from pathlib import Path

import pytest

from vibefab.config import (
    FactoryConfig,
    TargetRepoConfig,
    load_repo_agent_instructions,
    resolve_default_config_path,
)
from vibefab.models import RoleName


def test_example_config_loads_local_and_split_profiles() -> None:
    example_path = Path(__file__).resolve().parents[1] / "vibefab.example.yml"
    cfg = FactoryConfig.from_yaml(example_path)

    assert cfg.active_profile == "local"
    dev_cfg = cfg.role_config(RoleName.DEVELOPER)
    arch_cfg = cfg.role_config(RoleName.ARCHITECT)
    assert dev_cfg.model == "openai/local-model"
    assert dev_cfg.api_base == "http://localhost:11434/v1"
    assert arch_cfg.model == dev_cfg.model
    assert dev_cfg.max_tool_steps == 25

    cfg.active_profile = "local-split"
    assert cfg.role_config(RoleName.PRODUCT_OWNER).model == "openai/local-reasoner"
    assert cfg.role_config(RoleName.ARCHITECT).model == "openai/local-reasoner"
    assert cfg.role_config(RoleName.CODE_REVIEWER).model == "openai/local-reasoner"
    assert cfg.role_config(RoleName.SECURITY_REVIEWER).model == "openai/local-reasoner"
    assert cfg.role_config(RoleName.UX_UI_REVIEWER).model == "openai/local-reasoner"
    assert cfg.role_config(RoleName.INTERNAL_UAT).model == "openai/local-reasoner"
    assert cfg.role_config(RoleName.DEVELOPER).model == "openai/local-coder"
    assert cfg.role_config(RoleName.QA_TESTER).model == "openai/local-coder"


def test_resolve_default_config_path_prefers_vibefab_with_factory_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert resolve_default_config_path() == Path("vibefab.yml")

    (tmp_path / "factory.yml").write_text("target_repo: a/b\n", encoding="utf-8")
    assert resolve_default_config_path() == Path("factory.yml")

    (tmp_path / "vibefab.yml").write_text("target_repo: a/b\n", encoding="utf-8")
    assert resolve_default_config_path() == Path("vibefab.yml")


def test_target_repo_config_prefers_vibefab_yml_over_legacy_factory_yml(tmp_path: Path) -> None:
    (tmp_path / ".factory.yml").write_text("stack: python\n", encoding="utf-8")
    assert TargetRepoConfig.load_or_detect(tmp_path).source == ".factory.yml"

    (tmp_path / ".vibefab.yml").write_text("stack: rust\n", encoding="utf-8")
    loaded = TargetRepoConfig.load_or_detect(tmp_path)
    assert loaded.source == ".vibefab.yml"
    assert loaded.stack == "rust"


def test_invalid_profile_raises() -> None:
    cfg = FactoryConfig(target_repo="owner/repo", active_profile="missing")
    with pytest.raises(ValueError, match="not found"):
        cfg.get_active_profile()


def test_target_repo_config_loads_factory_yml_and_protected_paths(tmp_path: Path) -> None:
    (tmp_path / ".factory.yml").write_text(
        "stack: python\n"
        "commands:\n"
        "  lint: 'ruff check .'\n"
        "  test: 'pytest -q'\n"
        "protected_paths:\n"
        "  - 'scripts/deploy.sh'\n"
        "  - '**/billing/**'\n"
        "timeouts:\n"
        "  command_seconds: 45\n",
        encoding="utf-8",
    )
    target = TargetRepoConfig.load_or_detect(tmp_path)
    assert target.stack == "python"
    assert target.source == ".factory.yml"
    assert target.timeouts.command_seconds == 45
    assert target.protected_paths == ["scripts/deploy.sh", "**/billing/**"]
    assert target.commands.ordered_verification_steps() == [
        ("lint", "ruff check ."),
        ("test", "pytest -q"),
    ]


def test_load_repo_agent_instructions_prefers_agents_md_then_claude_md(tmp_path: Path) -> None:
    assert load_repo_agent_instructions(tmp_path) == ("", "")

    (tmp_path / "CLAUDE.md").write_text("Use strict typing.", encoding="utf-8")
    assert load_repo_agent_instructions(tmp_path) == ("CLAUDE.md", "Use strict typing.")

    (tmp_path / "AGENTS.md").write_text("Prefer pytest fixtures.", encoding="utf-8")
    assert load_repo_agent_instructions(tmp_path) == ("AGENTS.md", "Prefer pytest fixtures.")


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


def test_legacy_role_keys_and_merge_section_aliases(tmp_path: Path) -> None:
    legacy_yaml = tmp_path / "factory.yml"
    legacy_yaml.write_text(
        "target_repo: 'owner/repo'\n"
        "profiles:\n"
        "  local:\n"
        "    roles:\n"
        "      product_owner:\n"
        "        max_tool_steps: 7\n"
        "      developer:\n"
        "        max_tool_steps: 30\n"
        "      qa_tester:\n"
        "        max_tool_steps: 9\n"
        "      internal_uat:\n"
        "        max_tool_steps: 6\n"
        "external_uat:\n"
        "  enabled: true\n"
        "  model: 'gemini-4-neon'\n"
        "  on_provider_error: 'leave_ready_for_uat'\n",
        encoding="utf-8",
    )
    cfg = FactoryConfig.from_yaml(legacy_yaml)
    assert cfg.role_config(RoleName.SPEC).max_tool_steps == 7
    assert cfg.role_config(RoleName.BUILD).max_tool_steps == 30
    assert cfg.role_config(RoleName.TEST).max_tool_steps == 9
    assert cfg.role_config(RoleName.ACCEPT).max_tool_steps == 6
    assert cfg.merge.enabled is True
    assert cfg.merge.model == "gemini-4-neon"

    (tmp_path / ".factory.yml").write_text(
        "stack: rust\n"
        "merge:\n"
        "  enabled: true\n"
        "  skill: 'factory-merge'\n"
        "  effort: 'high'\n",
        encoding="utf-8",
    )
    target = TargetRepoConfig.load_or_detect(tmp_path)
    assert target.merge.enabled is True
    assert target.merge.configured_skill == "factory-merge"
    assert target.uat.effort == "high"

