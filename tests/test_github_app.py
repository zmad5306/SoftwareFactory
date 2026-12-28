"""Tests for GitHub App authentication, installation token rotation, git auth,
bot commit identity, App Manifest onboarding, and webhook receiver endpoints.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from software_factory.config import FactoryConfig, GitHubConfig
from software_factory.github_auth import (
    GitHubAppAuthProvider,
    GitHubAppCredentials,
    GitHubAppCredentialsStore,
    TokenAuthProvider,
    build_github_app_manifest,
    create_github_auth_provider,
    exchange_manifest_code,
    manifest_creation_url,
    normalize_private_key_pem,
    verify_github_webhook_signature,
)
from software_factory.github_client import InMemoryGitHubControlPlane, RestGitHubClient
from software_factory.ui.runtime import FactoryRuntimeManager
from software_factory.ui.server import create_app
from software_factory.workspace.git_worktree import GitWorktreeRunner, build_command_env


@pytest.fixture(scope="module")
def rsa_keypair() -> tuple[str, str]:
    """Generate a throwaway 2048-bit RSA keypair in memory for RS256 JWT tests."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    public_pem = (
        private_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("utf-8")
    )
    return private_pem, public_pem


def _sign_webhook(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def test_normalize_private_key_pem_formats(rsa_keypair: tuple[str, str]) -> None:
    private_pem, _ = rsa_keypair
    assert normalize_private_key_pem(private_pem).startswith("-----BEGIN PRIVATE KEY-----")

    escaped = private_pem.replace("\n", "\\n")
    assert normalize_private_key_pem(escaped) == private_pem

    b64 = base64.b64encode(private_pem.encode("utf-8")).decode("ascii")
    assert normalize_private_key_pem(b64) == private_pem

    with pytest.raises(ValueError, match="Invalid GitHub App private key"):
        normalize_private_key_pem("not-a-pem-key")


def test_app_jwt_installation_discovery_caching_and_401_retry(
    rsa_keypair: tuple[str, str],
) -> None:
    private_pem, public_pem = rsa_keypair
    mint_calls = 0
    issue_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal mint_calls, issue_calls
        auth_header = request.headers.get("Authorization", "")

        if request.url.path == "/repos/acme/widgets/installation":
            assert auth_header.startswith("Bearer ")
            decoded = jwt.decode(
                auth_header.split(" ", 1)[1],
                public_pem,
                algorithms=["RS256"],
            )
            assert decoded["iss"] == "4242"
            assert decoded["exp"] - decoded["iat"] == 600
            return httpx.Response(200, json={"id": 9001})

        if request.url.path == "/app/installations/9001/access_tokens":
            mint_calls += 1
            expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
            return httpx.Response(
                201,
                json={"token": f"ghs_install_token_{mint_calls}", "expires_at": expires},
            )

        if request.url.path == "/repos/acme/widgets/issues":
            issue_calls += 1
            # Simulate an expired/revoked token on the first call to verify 401 refresh-and-retry
            if issue_calls == 1 and auth_header == "Bearer ghs_install_token_1":
                return httpx.Response(401, json={"message": "Bad credentials"})
            assert auth_header == "Bearer ghs_install_token_2"
            return httpx.Response(
                200,
                json=[
                    {
                        "number": 7,
                        "title": "App auth issue",
                        "body": "Body",
                        "state": "open",
                        "labels": [{"name": "status:ready"}],
                        "html_url": "https://github.com/acme/widgets/issues/7",
                    }
                ],
            )

        return httpx.Response(404, json={"message": f"Unexpected path {request.url.path}"})

    mock_client = httpx.Client(
        base_url="https://api.github.com",
        transport=httpx.MockTransport(handler),
    )
    creds = GitHubAppCredentials(
        app_id="4242",
        private_key_pem=private_pem,
        app_slug="acme-factory",
    )
    auth = GitHubAppAuthProvider(creds, http_client=mock_client)

    # First call discovers installation 9001 and mints token #1; second call hits cache.
    tok1 = auth.get_token("acme/widgets")
    tok1_cached = auth.get_token("acme/widgets")
    assert tok1 == "ghs_install_token_1"
    assert tok1_cached == "ghs_install_token_1"
    assert mint_calls == 1

    # RestGitHubClient uses token #1, receives 401, forces refresh to token #2, and succeeds!
    gh_client = RestGitHubClient(repo="acme/widgets", auth=auth, http_client=mock_client)
    issues = gh_client.list_issues(state="open")
    assert len(issues) == 1
    assert issues[0].number == 7
    assert mint_calls == 2
    assert issue_calls == 2


def test_app_not_installed_on_repo_gives_actionable_install_url(
    rsa_keypair: tuple[str, str],
) -> None:
    private_pem, _ = rsa_keypair

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/uninstalled/installation":
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(500)

    mock_client = httpx.Client(
        base_url="https://api.github.com",
        transport=httpx.MockTransport(handler),
    )
    creds = GitHubAppCredentials(
        app_id="4242",
        private_key_pem=private_pem,
        app_slug="my-factory-app",
    )
    auth = GitHubAppAuthProvider(creds, http_client=mock_client)

    with pytest.raises(RuntimeError, match="https://github.com/apps/my-factory-app/installations/new"):
        auth.get_token("acme/uninstalled")


def test_app_bot_identity_and_multi_installation_repo_discovery(
    rsa_keypair: tuple[str, str],
) -> None:
    private_pem, _ = rsa_keypair

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app":
            return httpx.Response(
                200,
                json={
                    "id": 99,
                    "slug": "sf-bot",
                    "name": "SF Bot",
                    "html_url": "https://github.com/apps/sf-bot",
                },
            )
        if request.url.path in {"/users/sf-bot[bot]", "/users/sf-bot%5Bbot%5D"}:
            return httpx.Response(200, json={"id": 12345678, "login": "sf-bot[bot]"})
        if request.url.path == "/app/installations":
            return httpx.Response(200, json=[{"id": 101}, {"id": 202}])
        if request.url.path == "/app/installations/101/access_tokens":
            return httpx.Response(201, json={"token": "ghs_101", "expires_at": "2099-01-01T00:00:00Z"})
        if request.url.path == "/app/installations/202/access_tokens":
            return httpx.Response(201, json={"token": "ghs_202", "expires_at": "2099-01-01T00:00:00Z"})
        if request.url.path == "/installation/repositories":
            auth_h = request.headers.get("Authorization")
            if auth_h == "Bearer ghs_101":
                return httpx.Response(
                    200,
                    json={
                        "repositories": [
                            {
                                "full_name": "org-a/alpha",
                                "default_branch": "main",
                                "private": True,
                                "description": "Alpha service",
                                "updated_at": "2026-12-20T00:00:00Z",
                                "html_url": "https://github.com/org-a/alpha",
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "repositories": [
                        {
                            "full_name": "org-b/beta",
                            "default_branch": "develop",
                            "private": False,
                            "description": "Beta service",
                            "updated_at": "2026-12-25T00:00:00Z",
                            "html_url": "https://github.com/org-b/beta",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    mock_client = httpx.Client(
        base_url="https://api.github.com",
        transport=httpx.MockTransport(handler),
    )
    creds = GitHubAppCredentials(app_id="99", private_key_pem=private_pem)
    auth = GitHubAppAuthProvider(creds, http_client=mock_client)

    name, email = auth.get_git_author()
    assert name == "sf-bot[bot]"
    assert email == "12345678+sf-bot[bot]@users.noreply.github.com"

    repos = auth.list_accessible_repos()
    assert [r["full_name"] for r in repos] == ["org-b/beta", "org-a/alpha"]
    assert all(r["source"] == "github_app" for r in repos)


def test_auth_mode_precedence_and_store_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rsa_keypair: tuple[str, str],
) -> None:
    private_pem, _ = rsa_keypair
    for env_key in (
        "GITHUB_APP_ID",
        "GITHUB_APP_PRIVATE_KEY",
        "GITHUB_APP_PRIVATE_KEY_PATH",
        "GITHUB_APP_INSTALLATION_ID",
        "GITHUB_TOKEN",
        "GH_TOKEN",
    ):
        monkeypatch.delenv(env_key, raising=False)

    state_dir = tmp_path / "state"
    cfg = FactoryConfig(target_repo="acme/demo", state_dir=state_dir)

    # 1. Auto mode with no App configured falls back to TokenAuthProvider.
    provider_fallback = create_github_auth_provider(cfg)
    assert isinstance(provider_fallback, TokenAuthProvider)

    # 2. Strict `app` mode raises clearly when no App is configured.
    cfg_strict = FactoryConfig(
        target_repo="acme/demo",
        state_dir=state_dir,
        github=GitHubConfig(auth_mode="app"),
    )
    with pytest.raises(RuntimeError, match="auth_mode is set to 'app'"):
        create_github_auth_provider(cfg_strict)

    # 3. Save credentials in state_dir -> owner-only 0600 permissions, auto mode prefers App!
    store = GitHubAppCredentialsStore(state_dir)
    store.save(app_id="777", private_key_pem=private_pem, app_slug="saved-app")
    assert (store.metadata_path.stat().st_mode & 0o777) == 0o600
    assert (store.default_pem_path.stat().st_mode & 0o777) == 0o600

    monkeypatch.setenv("GITHUB_TOKEN", "ghp_should_not_win_over_app")
    provider_app = create_github_auth_provider(cfg)
    assert isinstance(provider_app, GitHubAppAuthProvider)
    assert provider_app.credentials.app_id == "777"
    assert provider_app.credentials.source == "state_dir"

    # 4. Explicit `token` mode forces TokenAuthProvider even when App credentials exist.
    cfg_token = FactoryConfig(
        target_repo="acme/demo",
        state_dir=state_dir,
        github=GitHubConfig(auth_mode="token"),
    )
    provider_tok = create_github_auth_provider(cfg_token)
    assert isinstance(provider_tok, TokenAuthProvider)
    assert provider_tok.get_token() == "ghp_should_not_win_over_app"


def test_git_worktree_transient_http_auth_bot_author_and_env_redaction(
    tmp_path: Path,
    disposable_repo: tuple[Path, Path],
) -> None:
    origin, _ = disposable_repo

    # 1. Transient GIT_CONFIG_* HTTP auth header for HTTPS clone URLs
    https_runner = GitWorktreeRunner(
        clone_url="https://github.com/acme/widgets.git",
        workspaces_dir=tmp_path / "ws-https",
        repo_slug="acme/widgets",
        git_token_provider=lambda: "ghs_ephemeral_token_xyz",
    )
    env: dict[str, str] = {}
    https_runner._apply_git_http_auth_env(env)
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraHeader"
    expected_b64 = base64.b64encode(b"x-access-token:ghs_ephemeral_token_xyz").decode("ascii")
    assert env["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: basic {expected_b64}"
    assert env["GIT_CONFIG_KEY_1"] == "credential.helper"
    assert env["GIT_CONFIG_VALUE_1"] == ""

    # Local filesystem clone URLs do not get HTTP auth headers injected
    local_env: dict[str, str] = {}
    local_runner = GitWorktreeRunner(
        clone_url=str(origin),
        workspaces_dir=tmp_path / "ws-local",
        repo_slug="sandbox/calculator",
        git_token_provider=lambda: "ghs_ephemeral_token_xyz",
        git_author_provider=lambda: (
            "my-factory[bot]",
            "98765+my-factory[bot]@users.noreply.github.com",
        ),
    )
    local_runner._apply_git_http_auth_env(local_env)
    assert local_env == {}

    # 2. Real git commit attributes commit author & committer to the GitHub App bot identity
    handle = local_runner.prepare_issue_workspace(
        issue_number=12,
        branch_name="factory/issue-12-bot-author",
    )
    (handle.worktree_path / "bot_file.txt").write_text("hello from bot\n", encoding="utf-8")
    assert local_runner.commit_all(handle, "feat: commit as github app bot") is True

    log_proc = subprocess.run(
        ["git", "log", "-1", "--format=%an|%ae|%cn|%ce"],
        cwd=handle.worktree_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert (
        log_proc.stdout.strip()
        == "my-factory[bot]|98765+my-factory[bot]@users.noreply.github.com|"
        "my-factory[bot]|98765+my-factory[bot]@users.noreply.github.com"
    )
    # Token must never be written into .git/config
    git_config_text = (local_runner.base_clone_path / ".git" / "config").read_text(encoding="utf-8")
    assert "ghs_ephemeral_token_xyz" not in git_config_text
    local_runner.cleanup_workspace(handle)

    # 3. Agent command env redacts GitHub App private key and webhook secret
    sanitized = build_command_env(
        base_env={
            "PATH": os.environ.get("PATH", ""),
            "GITHUB_APP_PRIVATE_KEY": "secret-pem",
            "GITHUB_APP_PRIVATE_KEY_PATH": "/tmp/key.pem",
            "GITHUB_WEBHOOK_SECRET": "whsec_123",
            "SAFE_VAR": "ok",
        }
    )
    assert "GITHUB_APP_PRIVATE_KEY" not in sanitized
    assert "GITHUB_APP_PRIVATE_KEY_PATH" not in sanitized
    assert "GITHUB_WEBHOOK_SECRET" not in sanitized
    assert sanitized["SAFE_VAR"] == "ok"


def test_manifest_helpers_and_ui_github_app_api_and_webhooks(
    tmp_path: Path,
    factory_config: FactoryConfig,
    rsa_keypair: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_pem, _ = rsa_keypair

    # 1. Manifest structure & URL helpers (always private: public=False)
    manifest = build_github_app_manifest(
        redirect_url="http://127.0.0.1:8420/api/github/app/callback",
        app_name="Acme Factory",
        webhook_url="https://factory.example.com/api/webhooks/github",
    )
    assert manifest["name"] == "Acme Factory"
    assert manifest["public"] is False
    assert manifest["default_permissions"] == {
        "contents": "write",
        "issues": "write",
        "pull_requests": "write",
        "metadata": "read",
    }
    assert manifest["hook_attributes"]["active"] is True
    assert manifest_creation_url(org="acme-corp", state="abc") == (
        "https://github.com/organizations/acme-corp/settings/apps/new?state=abc"
    )

    # 2. Manifest code conversion helper
    def conv_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/app-manifests/temp_code_123/conversions"
        return httpx.Response(
            201,
            json={
                "id": 55501,
                "slug": "acme-factory-app",
                "name": "Acme Factory",
                "owner": {"login": "acme-corp", "type": "Organization"},
                "client_id": "Iv1.abc",
                "pem": private_pem,
                "webhook_secret": "whsec_generated_secret",
                "html_url": "https://github.com/apps/acme-factory-app",
            },
        )

    conv_client = httpx.Client(
        base_url="https://api.github.com",
        transport=httpx.MockTransport(conv_handler),
    )
    converted = exchange_manifest_code("temp_code_123", http_client=conv_client)
    assert converted["id"] == 55501

    # 3. FastAPI UI endpoints: manifest start, callback, manual configure, disconnect, webhook
    cfg = factory_config.model_copy(deep=True)
    cfg.target_repo = "acme/payments"
    cfg.state_dir = tmp_path / "ui-state"
    gh = InMemoryGitHubControlPlane(repo="acme/payments")

    triggered_runs: list[str] = []

    def fake_runner(
        issue_number: int | None,
        force_rework: bool,
        profile: str,
        _on_event: Any,
    ) -> Any:
        triggered_runs.append(f"{issue_number}:{force_rework}:{profile}")
        return None

    runtime = FactoryRuntimeManager(
        config=cfg,
        github=gh,
        demo_mode=False,
        custom_runner=fake_runner,
    )
    try:
        client = TestClient(create_app(runtime))

        # Webhook fails with 503 before any webhook secret is configured
        no_secret = client.post(
            "/api/webhooks/github",
            content=b'{"zen":"keep it logically awesome"}',
            headers={"X-GitHub-Event": "ping"},
        )
        assert no_secret.status_code == 503

        # Start manifest flow
        start_resp = client.post(
            "/api/github/app/manifest-start",
            json={"app_name": "Acme Factory", "webhook_auto_run": True},
        )
        assert start_resp.status_code == 200
        start_data = start_resp.json()
        assert "manifest_json" in start_data
        assert start_data["manifest"]["public"] is False
        state_tok = start_data["state"]

        # Complete callback via mocked exchange_manifest_code
        monkeypatch.setattr(
            "software_factory.ui.runtime.exchange_manifest_code",
            lambda code, **kwargs: {
                "id": 55501,
                "slug": "acme-factory-app",
                "name": "Acme Factory",
                "owner": {"login": "acme-corp", "type": "Organization"},
                "client_id": "Iv1.abc",
                "pem": private_pem,
                "webhook_secret": "whsec_test_123",
                "html_url": "https://github.com/apps/acme-factory-app",
            },
        )
        cb_resp = client.get(
            f"/api/github/app/callback?code=gh_temp_code&state={state_tok}",
            follow_redirects=False,
        )
        assert cb_resp.status_code == 303
        assert "github_app=connected" in cb_resp.headers["location"]
        assert "slug=acme-factory-app" in cb_resp.headers["location"]

        # Overview and /api/github/auth now report active GitHub App mode
        auth_resp = client.get("/api/github/auth").json()
        assert auth_resp["mode"] == "app"
        assert auth_resp["app_id"] == "55501"
        assert auth_resp["app_slug"] == "acme-factory-app"
        assert auth_resp["app_owner"] == "acme-corp"
        assert auth_resp["webhook_configured"] is True
        assert auth_resp["webhook_auto_run"] is True
        assert auth_resp["stored_in_state"] is True

        # Webhook signature verification: bad signature -> 401
        ping_bytes = json.dumps({"zen": "Design for failure."}).encode("utf-8")
        assert verify_github_webhook_signature(
            ping_bytes, _sign_webhook(ping_bytes, "whsec_test_123"), "whsec_test_123"
        )
        bad_sig = client.post(
            "/api/webhooks/github",
            content=ping_bytes,
            headers={
                "X-GitHub-Event": "ping",
                "X-Hub-Signature-256": "sha256=deadbeef",
            },
        )
        assert bad_sig.status_code == 401

        # Valid ping -> 200
        good_ping = client.post(
            "/api/webhooks/github",
            content=ping_bytes,
            headers={
                "X-GitHub-Event": "ping",
                "X-GitHub-Delivery": "deliv-1",
                "X-Hub-Signature-256": _sign_webhook(ping_bytes, "whsec_test_123"),
            },
        )
        assert good_ping.status_code == 200
        assert good_ping.json()["zen"] == "Design for failure."

        # Valid issues event for active repo -> refreshes board and auto-triggers idle run
        issue_payload = json.dumps(
            {
                "action": "labeled",
                "repository": {"full_name": "acme/payments"},
                "issue": {"number": 5},
            }
        ).encode("utf-8")
        issue_hook = client.post(
            "/api/webhooks/github",
            content=issue_payload,
            headers={
                "X-GitHub-Event": "issues",
                "X-GitHub-Delivery": "deliv-2",
                "X-Hub-Signature-256": _sign_webhook(issue_payload, "whsec_test_123"),
            },
        )
        assert issue_hook.status_code == 200
        hook_data = issue_hook.json()
        assert hook_data["board_refreshed"] is True
        assert hook_data["auto_run_started"] is True

        # Event for another repository is ignored cleanly
        other_payload = json.dumps(
            {
                "action": "labeled",
                "repository": {"full_name": "other/repo"},
            }
        ).encode("utf-8")
        other_hook = client.post(
            "/api/webhooks/github",
            content=other_payload,
            headers={
                "X-GitHub-Event": "issues",
                "X-Hub-Signature-256": _sign_webhook(other_payload, "whsec_test_123"),
            },
        )
        assert other_hook.status_code == 200
        assert other_hook.json()["ignored"] is True
        assert other_hook.json()["reason"] == "different_repo"

        # Manual configure endpoint & disconnect endpoint
        manual_resp = client.post(
            "/api/github/app/configure",
            json={
                "app_id": "88888",
                "app_slug": "manual-bot",
                "private_key_pem": private_pem,
                "installation_id": 4444,
                "webhook_auto_run": False,
            },
        )
        assert manual_resp.status_code == 200
        assert manual_resp.json()["app_id"] == "88888"
        assert manual_resp.json()["installation_id"] == 4444

        disc_resp = client.delete("/api/github/app")
        assert disc_resp.status_code == 200
        assert disc_resp.json()["stored_in_state"] is False
    finally:
        runtime.close()
