"""GitHub App authentication (RS256 JWT + cached installation tokens), token fallback,
App Manifest onboarding, and webhook HMAC-SHA256 verification.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import httpx
import jwt

from software_factory.config import FactoryConfig, GitHubConfig

logger = logging.getLogger(__name__)

_GITHUB_API_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}

_TOKEN_REFRESH_MARGIN_SECONDS = 120.0
_DEFAULT_GIT_AUTHOR_NAME = "SoftwareFactory"
_DEFAULT_GIT_AUTHOR_EMAIL = "software-factory@local"


def resolve_github_token() -> str:
    """Resolve personal GitHub token from GITHUB_TOKEN / GH_TOKEN or `gh auth token` fallback."""
    for env_name in ("GITHUB_TOKEN", "GH_TOKEN"):
        value = os.environ.get(env_name, "").strip()
        if value:
            return value

    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (FileNotFoundError, subprocess.SubprocessError):
        pass

    raise RuntimeError(
        "No GitHub credentials found. Configure a GitHub App (`factory github-app setup` or "
        "`github:` in factory.yml), or set GITHUB_TOKEN / authenticate with `gh`."
    )


def has_fallback_github_token() -> bool:
    """Return True if a personal token is available via env var or `gh auth token`."""
    try:
        resolve_github_token()
        return True
    except RuntimeError:
        return False


def normalize_private_key_pem(raw_value: str) -> str:
    """Normalize a GitHub App RSA private key PEM from inline text, escaped \\n, or base64."""
    cleaned = raw_value.strip()
    if not cleaned:
        raise ValueError("GitHub App private key is empty.")

    # Handle .env-style escaped newlines (e.g. "-----BEGIN RSA PRIVATE KEY-----\n...")
    if "\\n" in cleaned and "\n" not in cleaned:
        cleaned = cleaned.replace("\\n", "\n").strip()

    if "-----BEGIN" not in cleaned:
        try:
            decoded = base64.b64decode(cleaned, validate=True).decode("utf-8").strip()
            if "-----BEGIN" in decoded:
                cleaned = decoded
        except Exception:  # noqa: BLE001
            pass

    if "-----BEGIN" not in cleaned or "-----END" not in cleaned:
        raise ValueError(
            "Invalid GitHub App private key format. Expected a PEM RSA private key "
            "(raw PEM or base64-encoded PEM)."
        )
    return cleaned + ("\n" if not cleaned.endswith("\n") else "")


def validate_private_key_pem(private_key_pem: str) -> str:
    """Normalize and verify that the PEM can sign an RS256 JWT."""
    normalized = normalize_private_key_pem(private_key_pem)
    try:
        jwt.encode({"iat": 1, "exp": 2, "iss": "0"}, normalized, algorithm="RS256")
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"GitHub App private key could not sign RS256 JWT: {exc}") from exc
    return normalized


def _parse_github_timestamp(raw: str | None) -> float:
    if not raw:
        return time.time() + 3600.0
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.timestamp()
    except ValueError:
        return time.time() + 3600.0


def _write_secret_file(path: Path, content: str) -> None:
    """Atomically write a secret file with restrictive owner-only permissions (0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    os.chmod(path, 0o600)


@dataclass
class GitHubAppCredentials:
    """Resolved GitHub App credentials ready for RS256 JWT minting."""

    app_id: str
    private_key_pem: str
    installation_id: int | None = None
    app_slug: str | None = None
    app_name: str | None = None
    app_owner: str | None = None
    client_id: str | None = None
    html_url: str | None = None
    private_key_path: str | None = None
    webhook_secret: str | None = None
    webhook_auto_run: bool = False
    bot_user_id: int | None = None
    api_base: str = "https://api.github.com"
    web_base: str = "https://github.com"
    source: str = "config"

    @property
    def jwt_issuer(self) -> str:
        return str(self.app_id)

    @property
    def install_url(self) -> str | None:
        if self.app_slug:
            return f"{self.web_base.rstrip('/')}/apps/{self.app_slug}/installations/new"
        if self.html_url:
            return f"{self.html_url.rstrip('/')}/installations/new"
        return None


class GitHubAppCredentialsStore:
    """Persists GitHub App metadata and private key under `<state_dir>/` with 0600 permissions."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.metadata_path = state_dir / "github_app.json"
        self.default_pem_path = state_dir / "github-app.pem"

    def exists(self) -> bool:
        return self.metadata_path.is_file()

    def load(self) -> dict[str, Any] | None:
        if not self.metadata_path.is_file():
            return None
        try:
            data = json.loads(self.metadata_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            return data
        except (OSError, json.JSONDecodeError):
            return None

    def save(
        self,
        *,
        app_id: int | str,
        private_key_pem: str | None = None,
        private_key_path: Path | str | None = None,
        installation_id: int | None = None,
        app_slug: str | None = None,
        app_name: str | None = None,
        app_owner: str | None = None,
        client_id: str | None = None,
        html_url: str | None = None,
        webhook_secret: str | None = None,
        webhook_auto_run: bool | None = None,
        bot_user_id: int | None = None,
    ) -> dict[str, Any]:
        existing = self.load() or {}
        resolved_key_path: Path

        if private_key_pem is not None and private_key_pem.strip():
            validated_pem = validate_private_key_pem(private_key_pem)
            resolved_key_path = self.default_pem_path.resolve()
            _write_secret_file(resolved_key_path, validated_pem)
        elif private_key_path is not None and str(private_key_path).strip():
            candidate = Path(str(private_key_path)).expanduser().resolve()
            if not candidate.is_file():
                raise ValueError(f"Private key file does not exist: {candidate}")
            validate_private_key_pem(candidate.read_text(encoding="utf-8"))
            resolved_key_path = candidate
        elif existing.get("private_key_path"):
            candidate = Path(str(existing["private_key_path"])).expanduser().resolve()
            if not candidate.is_file():
                raise ValueError(f"Previously saved private key file is missing: {candidate}")
            resolved_key_path = candidate
        else:
            raise ValueError(
                "A GitHub App private key (.pem file path or PEM content) is required."
            )

        payload: dict[str, Any] = {
            "app_id": str(app_id).strip(),
            "client_id": (client_id if client_id is not None else existing.get("client_id")),
            "app_slug": (app_slug if app_slug is not None else existing.get("app_slug")),
            "app_name": (app_name if app_name is not None else existing.get("app_name")),
            "app_owner": (app_owner if app_owner is not None else existing.get("app_owner")),
            "html_url": (html_url if html_url is not None else existing.get("html_url")),
            "installation_id": (
                installation_id
                if installation_id is not None
                else existing.get("installation_id")
            ),
            "private_key_path": str(resolved_key_path),
            "webhook_secret": (
                webhook_secret if webhook_secret is not None else existing.get("webhook_secret")
            ),
            "webhook_auto_run": (
                bool(webhook_auto_run)
                if webhook_auto_run is not None
                else bool(existing.get("webhook_auto_run", False))
            ),
            "bot_user_id": (
                bot_user_id if bot_user_id is not None else existing.get("bot_user_id")
            ),
            "updated_at": datetime.now(UTC).isoformat(),
        }
        _write_secret_file(self.metadata_path, json.dumps(payload, indent=2) + "\n")
        return payload

    def save_from_manifest_conversion(
        self,
        conversion: dict[str, Any],
        *,
        webhook_auto_run: bool = False,
    ) -> dict[str, Any]:
        app_id = conversion.get("id")
        pem = conversion.get("pem")
        if not app_id or not pem:
            raise ValueError("GitHub App Manifest conversion response is missing 'id' or 'pem'.")
        owner_raw = conversion.get("owner")
        app_owner = (
            str(owner_raw.get("login") or "") if isinstance(owner_raw, dict) else ""
        ) or None
        return self.save(
            app_id=str(app_id),
            private_key_pem=str(pem),
            app_slug=str(conversion.get("slug") or "") or None,
            app_name=str(conversion.get("name") or "") or None,
            app_owner=app_owner,
            client_id=str(conversion.get("client_id") or "") or None,
            html_url=str(conversion.get("html_url") or "") or None,
            webhook_secret=str(conversion.get("webhook_secret") or "") or None,
            webhook_auto_run=webhook_auto_run,
        )

    def clear(self) -> bool:
        removed = False
        if self.metadata_path.is_file():
            self.metadata_path.unlink(missing_ok=True)
            removed = True
        if self.default_pem_path.is_file():
            self.default_pem_path.unlink(missing_ok=True)
            removed = True
        return removed


def _parse_optional_int(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError as exc:
        raise ValueError(f"Expected integer value, got: {value!r}") from exc


def resolve_webhook_secret(
    github_config: GitHubConfig | None = None,
    state_dir: Path | None = None,
) -> str | None:
    """Resolve GitHub webhook HMAC secret from config, env var, or persisted App credentials."""
    cfg = github_config or GitHubConfig()
    if cfg.webhook_secret and cfg.webhook_secret.strip():
        return cfg.webhook_secret.strip()
    env_name = cfg.webhook_secret_env or "GITHUB_WEBHOOK_SECRET"
    env_val = os.environ.get(env_name, "").strip()
    if env_val:
        return env_val
    if state_dir is not None:
        stored = GitHubAppCredentialsStore(state_dir).load()
        if stored and stored.get("webhook_secret"):
            val = str(stored["webhook_secret"]).strip()
            if val:
                return val
    return None


def resolve_webhook_auto_run(
    github_config: GitHubConfig | None = None,
    state_dir: Path | None = None,
) -> bool:
    """Resolve whether verified GitHub webhooks should auto-trigger idle runs."""
    cfg = github_config or GitHubConfig()
    if cfg.webhook_auto_run:
        return True
    env_val = os.environ.get("GITHUB_WEBHOOK_AUTO_RUN", "").strip().lower()
    if env_val in {"1", "true", "yes", "on"}:
        return True
    if state_dir is not None:
        stored = GitHubAppCredentialsStore(state_dir).load()
        if stored and stored.get("webhook_auto_run"):
            return True
    return False


def resolve_github_app_credentials(
    github_config: GitHubConfig | None = None,
    state_dir: Path | None = None,
) -> GitHubAppCredentials | None:
    """Resolve GitHub App credentials from factory.yml, environment variables, or state_dir."""
    cfg = github_config or GitHubConfig()
    stored = GitHubAppCredentialsStore(state_dir).load() if state_dir is not None else None

    sources: list[str] = []

    app_id_raw: Any = None
    if cfg.app_id is not None and str(cfg.app_id).strip():
        app_id_raw = str(cfg.app_id).strip()
        sources.append("config")
    elif os.environ.get("GITHUB_APP_ID", "").strip():
        app_id_raw = os.environ["GITHUB_APP_ID"].strip()
        sources.append("env")
    elif stored and stored.get("app_id"):
        app_id_raw = str(stored["app_id"]).strip()
        sources.append("state_dir")

    if not app_id_raw:
        return None

    # Resolve private key PEM from config path -> env inline -> env path -> state_dir path
    pem_text: str | None = None
    key_path_str: str | None = None
    if cfg.private_key_path is not None:
        key_path = cfg.private_key_path.expanduser()
        if not key_path.is_file():
            raise RuntimeError(f"Configured github.private_key_path does not exist: {key_path}")
        pem_text = normalize_private_key_pem(key_path.read_text(encoding="utf-8"))
        key_path_str = str(key_path)
        if "config" not in sources:
            sources.append("config")
    else:
        inline_env = os.environ.get(cfg.private_key_env or "GITHUB_APP_PRIVATE_KEY", "").strip()
        path_env = os.environ.get("GITHUB_APP_PRIVATE_KEY_PATH", "").strip()
        if inline_env:
            pem_text = normalize_private_key_pem(inline_env)
            if "env" not in sources:
                sources.append("env")
        elif path_env:
            key_path = Path(path_env).expanduser()
            if not key_path.is_file():
                raise RuntimeError(f"GITHUB_APP_PRIVATE_KEY_PATH does not exist: {key_path}")
            pem_text = normalize_private_key_pem(key_path.read_text(encoding="utf-8"))
            key_path_str = str(key_path)
            if "env" not in sources:
                sources.append("env")
        elif stored and stored.get("private_key_path"):
            key_path = Path(str(stored["private_key_path"])).expanduser()
            if not key_path.is_file():
                raise RuntimeError(f"Stored GitHub App private key file not found: {key_path}")
            pem_text = normalize_private_key_pem(key_path.read_text(encoding="utf-8"))
            key_path_str = str(key_path)
            if "state_dir" not in sources:
                sources.append("state_dir")

    if not pem_text:
        raise RuntimeError(
            f"GitHub App ID ({app_id_raw}) is configured, but no private key was found. "
            "Set `github.private_key_path`, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_APP_PRIVATE_KEY_PATH`, "
            "or run `factory github-app setup`."
        )

    installation_id = (
        cfg.installation_id
        if cfg.installation_id is not None
        else _parse_optional_int(os.environ.get("GITHUB_APP_INSTALLATION_ID"))
        or _parse_optional_int(stored.get("installation_id") if stored else None)
    )
    app_slug = (
        cfg.app_slug
        or os.environ.get("GITHUB_APP_SLUG", "").strip()
        or (str(stored.get("app_slug") or "").strip() if stored else "")
        or None
    )
    app_name = (str(stored.get("app_name") or "").strip() if stored else "") or None
    app_owner = (str(stored.get("app_owner") or "").strip() if stored else "") or None
    client_id = (
        cfg.client_id
        or os.environ.get("GITHUB_APP_CLIENT_ID", "").strip()
        or (str(stored.get("client_id") or "").strip() if stored else "")
        or None
    )
    html_url = (str(stored.get("html_url") or "").strip() if stored else "") or None
    bot_user_id = (
        cfg.bot_user_id
        if cfg.bot_user_id is not None
        else _parse_optional_int(stored.get("bot_user_id") if stored else None)
    )

    api_base = cfg.api_base
    if api_base == "https://api.github.com" and os.environ.get("GITHUB_API_URL", "").strip():
        api_base = os.environ["GITHUB_API_URL"].strip()
    web_base = cfg.web_base
    if web_base == "https://github.com" and os.environ.get("GITHUB_WEB_URL", "").strip():
        web_base = os.environ["GITHUB_WEB_URL"].strip()

    return GitHubAppCredentials(
        app_id=str(app_id_raw),
        private_key_pem=pem_text,
        installation_id=installation_id,
        app_slug=app_slug,
        app_name=app_name,
        app_owner=app_owner,
        client_id=client_id,
        html_url=html_url,
        private_key_path=key_path_str,
        webhook_secret=resolve_webhook_secret(cfg, state_dir),
        webhook_auto_run=resolve_webhook_auto_run(cfg, state_dir),
        bot_user_id=bot_user_id,
        api_base=api_base.rstrip("/"),
        web_base=web_base.rstrip("/"),
        source=sources[0] if sources else "config",
    )


@runtime_checkable
class GitHubAuthProvider(Protocol):
    """Protocol implemented by GitHub App and personal token auth providers."""

    mode: Literal["app", "token"]
    api_base: str

    def get_token(self, repo: str | None = None, *, force_refresh: bool = False) -> str: ...

    def get_git_author(self) -> tuple[str, str]: ...

    def list_accessible_repos(self, limit: int = 100) -> list[dict[str, Any]]: ...

    def status_summary(self, repo: str | None = None, *, verify: bool = False) -> dict[str, Any]: ...

    def invalidate_caches(self) -> None: ...


class TokenAuthProvider:
    """Fallback authentication provider backed by GITHUB_TOKEN / GH_TOKEN / `gh auth token`."""

    mode: Literal["app", "token"] = "token"

    def __init__(
        self,
        token: str | None = None,
        api_base: str = "https://api.github.com",
        timeout_seconds: float = 20.0,
    ) -> None:
        self._explicit_token = token
        self.api_base = api_base.rstrip("/")
        self._timeout = timeout_seconds

    def get_token(self, repo: str | None = None, *, force_refresh: bool = False) -> str:
        _ = (repo, force_refresh)
        if self._explicit_token:
            return self._explicit_token
        return resolve_github_token()

    def get_git_author(self) -> tuple[str, str]:
        return (_DEFAULT_GIT_AUTHOR_NAME, _DEFAULT_GIT_AUTHOR_EMAIL)

    def invalidate_caches(self) -> None:
        return None

    def list_accessible_repos(self, limit: int = 100) -> list[dict[str, Any]]:
        token = self.get_token()
        with httpx.Client(
            base_url=self.api_base,
            headers={**_GITHUB_API_HEADERS, "Authorization": f"Bearer {token}"},
            timeout=self._timeout,
        ) as client:
            resp = client.get(
                "/user/repos",
                params={
                    "sort": "updated",
                    "direction": "desc",
                    "per_page": min(100, max(1, limit)),
                    "affiliation": "owner,collaborator,organization_member",
                },
            )
            resp.raise_for_status()
            raw = resp.json()

        results: list[dict[str, Any]] = []
        if not isinstance(raw, list):
            return results
        for item in raw:
            if not isinstance(item, dict) or not item.get("full_name"):
                continue
            results.append(
                {
                    "full_name": str(item["full_name"]),
                    "default_branch": str(item.get("default_branch") or "main"),
                    "private": bool(item.get("private", False)),
                    "description": str(item.get("description") or ""),
                    "updated_at": str(item.get("updated_at") or ""),
                    "html_url": str(item.get("html_url") or ""),
                    "source": "github",
                }
            )
        return results

    def status_summary(self, repo: str | None = None, *, verify: bool = False) -> dict[str, Any]:
        token_present = False
        user_login: str | None = None
        error: str | None = None
        try:
            tok = self.get_token()
            token_present = bool(tok)
            if verify and tok:
                with httpx.Client(
                    base_url=self.api_base,
                    headers={**_GITHUB_API_HEADERS, "Authorization": f"Bearer {tok}"},
                    timeout=self._timeout,
                ) as client:
                    resp = client.get("/user")
                    resp.raise_for_status()
                    data = resp.json()
                    user_login = str(data.get("login") or "") or None
        except Exception as exc:  # noqa: BLE001
            error = str(exc)

        bot_name, bot_email = self.get_git_author()
        return {
            "mode": "token",
            "app_configured": False,
            "token_available": token_present,
            "user_login": user_login,
            "app_id": None,
            "app_slug": None,
            "app_name": None,
            "app_html_url": None,
            "install_url": None,
            "installation_id": None,
            "installation_ok": None,
            "source": "token",
            "bot_name": bot_name,
            "bot_email": bot_email,
            "target_repo": repo,
            "error": error,
        }


class GitHubAppAuthProvider:
    """Authenticates via GitHub App RS256 JWTs and auto-refreshing installation tokens."""

    mode: Literal["app", "token"] = "app"

    def __init__(
        self,
        credentials: GitHubAppCredentials,
        *,
        http_client: httpx.Client | None = None,
        timeout_seconds: float = 20.0,
    ) -> None:
        self.credentials = credentials
        self.api_base = credentials.api_base.rstrip("/")
        self._timeout = timeout_seconds
        self._external_client = http_client
        self._lock = threading.RLock()

        # Caches protected by self._lock
        self._repo_installations: dict[str, int] = {}
        self._token_cache: dict[int, tuple[str, float]] = {}
        self._app_info: dict[str, Any] | None = None
        self._bot_identity: tuple[str, str] | None = None

    def _client(self) -> httpx.Client:
        if self._external_client is not None:
            return self._external_client
        return httpx.Client(
            base_url=self.api_base,
            headers=dict(_GITHUB_API_HEADERS),
            timeout=self._timeout,
        )

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        bearer: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        headers = {**_GITHUB_API_HEADERS, "Authorization": f"Bearer {bearer}"}
        if self._external_client is not None:
            resp = self._external_client.request(
                method, path, headers=headers, params=params, json=json_body
            )
            resp.raise_for_status()
            return resp.json() if resp.content else None

        with self._client() as client:
            resp = client.request(method, path, headers=headers, params=params, json=json_body)
            resp.raise_for_status()
            return resp.json() if resp.content else None

    def invalidate_caches(self) -> None:
        with self._lock:
            self._repo_installations.clear()
            self._token_cache.clear()
            self._app_info = None
            self._bot_identity = None

    def create_app_jwt(self, now: int | None = None) -> str:
        """Mint a short-lived RS256 JWT (9-minute lifetime, 60s clock-skew buffer)."""
        ts = int(time.time()) if now is None else int(now)
        payload = {
            "iat": ts - 60,
            "exp": ts + 540,
            "iss": self.credentials.jwt_issuer,
        }
        encoded = jwt.encode(payload, self.credentials.private_key_pem, algorithm="RS256")
        return encoded if isinstance(encoded, str) else encoded.decode("utf-8")

    def get_app_info(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """Fetch and cache `/app` metadata using the App JWT."""
        with self._lock:
            if self._app_info is not None and not force_refresh:
                return dict(self._app_info)

        data = self._request_json("GET", "/app", bearer=self.create_app_jwt())
        if not isinstance(data, dict):
            raise RuntimeError("Unexpected response from GitHub GET /app")

        with self._lock:
            self._app_info = data
            if data.get("slug") and not self.credentials.app_slug:
                self.credentials.app_slug = str(data["slug"])
            if data.get("name") and not self.credentials.app_name:
                self.credentials.app_name = str(data["name"])
            owner_raw = data.get("owner")
            if isinstance(owner_raw, dict) and owner_raw.get("login") and not self.credentials.app_owner:
                self.credentials.app_owner = str(owner_raw["login"])
            if data.get("html_url") and not self.credentials.html_url:
                self.credentials.html_url = str(data["html_url"])
            return dict(self._app_info)

    def resolve_installation_id(
        self,
        repo: str | None = None,
        *,
        force_refresh: bool = False,
    ) -> int:
        """Resolve installation ID (pinned in config, cached per repo, or discovered via API)."""
        if self.credentials.installation_id is not None and (repo is None or not force_refresh):
            if repo is None:
                return self.credentials.installation_id
            # When an installation_id is explicitly pinned, use it directly unless caller asked
            # for dynamic lookup; if no installation_id is pinned, auto-discover per repo.
            return self.credentials.installation_id

        if not repo or "/" not in repo:
            # Discover the first available installation if no repo was specified.
            installations = self.list_installations()
            if not installations:
                install_hint = (
                    f" Install it at {self.credentials.install_url}"
                    if self.credentials.install_url
                    else ""
                )
                raise RuntimeError(
                    f"GitHub App (id={self.credentials.app_id}) has no active installations."
                    f"{install_hint}"
                )
            return int(installations[0]["id"])

        repo_key = repo.lower()
        with self._lock:
            if not force_refresh and repo_key in self._repo_installations:
                return self._repo_installations[repo_key]

        try:
            data = self._request_json(
                "GET",
                f"/repos/{repo}/installation",
                bearer=self.create_app_jwt(),
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                slug = self.credentials.app_slug or f"app-{self.credentials.app_id}"
                install_url = self.credentials.install_url
                hint = f" Install it at {install_url}" if install_url else ""
                raise RuntimeError(
                    f"GitHub App '{slug}' is not installed on repository '{repo}'.{hint}"
                ) from exc
            raise

        inst_id = int(data["id"])
        with self._lock:
            self._repo_installations[repo_key] = inst_id
        return inst_id

    def get_installation_token(
        self,
        installation_id: int,
        *,
        force_refresh: bool = False,
    ) -> str:
        """Return a cached installation access token or mint a fresh 1-hour token."""
        now = time.time()
        with self._lock:
            cached = self._token_cache.get(installation_id)
            if (
                cached is not None
                and not force_refresh
                and (cached[1] - now) > _TOKEN_REFRESH_MARGIN_SECONDS
            ):
                return cached[0]

        data = self._request_json(
            "POST",
            f"/app/installations/{installation_id}/access_tokens",
            bearer=self.create_app_jwt(),
        )
        token = str(data["token"])
        expires_at = _parse_github_timestamp(data.get("expires_at"))
        with self._lock:
            self._token_cache[installation_id] = (token, expires_at)
        return token

    def get_token(self, repo: str | None = None, *, force_refresh: bool = False) -> str:
        """Return a valid installation access token for `repo` (auto-refreshing before expiry)."""
        installation_id = self.resolve_installation_id(repo=repo, force_refresh=force_refresh)
        return self.get_installation_token(installation_id, force_refresh=force_refresh)

    def get_git_author(self) -> tuple[str, str]:
        """Return GitHub App bot git author identity (`<slug>[bot]`, noreply email)."""
        with self._lock:
            if self._bot_identity is not None:
                return self._bot_identity

        slug = self.credentials.app_slug
        if not slug:
            try:
                info = self.get_app_info()
                slug = str(info.get("slug") or "") or None
            except Exception:  # noqa: BLE001
                slug = None

        effective_slug = slug or "software-factory"
        bot_login = f"{effective_slug}[bot]"
        bot_user_id = self.credentials.bot_user_id

        if bot_user_id is None and slug:
            try:
                # Look up numeric bot user ID so GitHub links commits to the App's bot avatar.
                encoded_login = f"{effective_slug}%5Bbot%5D"
                if self._external_client is not None:
                    resp = self._external_client.get(
                        f"/users/{encoded_login}",
                        headers=dict(_GITHUB_API_HEADERS),
                    )
                else:
                    with self._client() as client:
                        resp = client.get(f"/users/{encoded_login}")
                if resp.status_code == 200:
                    user_data = resp.json()
                    if isinstance(user_data, dict) and user_data.get("id"):
                        bot_user_id = int(user_data["id"])
                        self.credentials.bot_user_id = bot_user_id
            except Exception:  # noqa: BLE001
                pass

        if bot_user_id is not None:
            email = f"{bot_user_id}+{bot_login}@users.noreply.github.com"
        else:
            email = f"{bot_login}@users.noreply.github.com"

        identity = (bot_login, email)
        with self._lock:
            self._bot_identity = identity
        return identity

    def list_installations(self) -> list[dict[str, Any]]:
        """List all installations for this GitHub App."""
        installations: list[dict[str, Any]] = []
        page = 1
        while True:
            batch = self._request_json(
                "GET",
                "/app/installations",
                bearer=self.create_app_jwt(),
                params={"per_page": 100, "page": page},
            )
            if not isinstance(batch, list) or not batch:
                break
            installations.extend(item for item in batch if isinstance(item, dict))
            if len(batch) < 100:
                break
            page += 1
        return installations

    def list_accessible_repos(self, limit: int = 100) -> list[dict[str, Any]]:
        """List all repositories accessible across this GitHub App's installations."""
        if self.credentials.installation_id is not None:
            installation_ids = [self.credentials.installation_id]
        else:
            installation_ids = [
                int(inst["id"])
                for inst in self.list_installations()
                if inst.get("id") is not None
            ]

        seen: dict[str, dict[str, Any]] = {}
        for inst_id in installation_ids:
            try:
                token = self.get_installation_token(inst_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Skipping GitHub App installation %s: %s", inst_id, exc)
                continue

            page = 1
            while len(seen) < limit:
                data = self._request_json(
                    "GET",
                    "/installation/repositories",
                    bearer=token,
                    params={"per_page": min(100, limit), "page": page},
                )
                repos = data.get("repositories", []) if isinstance(data, dict) else []
                if not repos:
                    break
                for item in repos:
                    if not isinstance(item, dict) or not item.get("full_name"):
                        continue
                    full_name = str(item["full_name"])
                    key = full_name.lower()
                    if key not in seen:
                        seen[key] = {
                            "full_name": full_name,
                            "default_branch": str(item.get("default_branch") or "main"),
                            "private": bool(item.get("private", False)),
                            "description": str(item.get("description") or ""),
                            "updated_at": str(item.get("updated_at") or ""),
                            "html_url": str(item.get("html_url") or ""),
                            "installation_id": inst_id,
                            "source": "github_app",
                        }
                if len(repos) < 100:
                    break
                page += 1

        results = sorted(seen.values(), key=lambda r: r.get("updated_at", ""), reverse=True)
        return results[:limit]

    def status_summary(self, repo: str | None = None, *, verify: bool = False) -> dict[str, Any]:
        error: str | None = None
        installation_id = self.credentials.installation_id
        installation_ok: bool | None = None
        installations_count: int | None = None
        permissions: dict[str, Any] = {}

        if verify:
            try:
                info = self.get_app_info(force_refresh=True)
                if isinstance(info.get("permissions"), dict):
                    permissions = dict(info["permissions"])
                installations = self.list_installations()
                installations_count = len(installations)
                if repo:
                    try:
                        installation_id = self.resolve_installation_id(repo, force_refresh=True)
                        # Verify we can mint a token for the installation
                        self.get_installation_token(installation_id)
                        installation_ok = True
                    except Exception as exc:  # noqa: BLE001
                        installation_ok = False
                        error = str(exc)
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
                if repo:
                    installation_ok = False

        if self.credentials.app_slug:
            bot_login = f"{self.credentials.app_slug}[bot]"
            bot_email = (
                f"{self.credentials.bot_user_id}+{bot_login}@users.noreply.github.com"
                if self.credentials.bot_user_id is not None
                else f"{bot_login}@users.noreply.github.com"
            )
            bot_name = bot_login
        else:
            bot_name = "software-factory[bot]"
            bot_email = "software-factory[bot]@users.noreply.github.com"

        return {
            "mode": "app",
            "app_configured": True,
            "token_available": True,
            "app_id": self.credentials.app_id,
            "client_id": self.credentials.client_id,
            "app_slug": self.credentials.app_slug,
            "app_name": self.credentials.app_name,
            "app_owner": self.credentials.app_owner,
            "app_html_url": self.credentials.html_url,
            "install_url": self.credentials.install_url,
            "private_key_path": self.credentials.private_key_path,
            "installation_id": installation_id,
            "installation_ok": installation_ok,
            "installations_count": installations_count,
            "permissions": permissions,
            "source": self.credentials.source,
            "bot_name": bot_name,
            "bot_email": bot_email,
            "target_repo": repo,
            "error": error,
        }


def create_github_auth_provider(
    config: FactoryConfig | None = None,
    *,
    github_config: GitHubConfig | None = None,
    state_dir: Path | None = None,
    token: str | None = None,
    http_client: httpx.Client | None = None,
) -> GitHubAuthProvider:
    """Create the appropriate GitHubAuthProvider according to `github.auth_mode`.

    Precedence in `auto` mode (default):
      1. Explicit `token` argument (for callers/tests passing a direct token)
      2. GitHub App credentials (from `factory.yml`, env vars, or `<state_dir>/github_app.json`)
      3. Personal token fallback (`GITHUB_TOKEN` / `GH_TOKEN` / `gh auth token`)
    """
    cfg = github_config or (config.github if config is not None else GitHubConfig())
    resolved_state_dir = state_dir if state_dir is not None else (config.state_dir if config else None)
    api_base = cfg.api_base
    if api_base == "https://api.github.com" and os.environ.get("GITHUB_API_URL", "").strip():
        api_base = os.environ["GITHUB_API_URL"].strip()

    if token:
        return TokenAuthProvider(token=token, api_base=api_base)

    mode = cfg.auth_mode
    if mode == "token":
        return TokenAuthProvider(api_base=api_base)

    creds = resolve_github_app_credentials(cfg, state_dir=resolved_state_dir)
    if creds is not None:
        return GitHubAppAuthProvider(creds, http_client=http_client)

    if mode == "app":
        raise RuntimeError(
            "GitHub auth_mode is set to 'app', but no GitHub App credentials were found. "
            "Run `factory github-app setup`, configure `github:` in factory.yml, or set "
            "GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY(_PATH)."
        )

    return TokenAuthProvider(api_base=api_base)


# ---------------------------------------------------------------------------
# GitHub App Manifest Flow Helpers
# ---------------------------------------------------------------------------

REQUIRED_APP_PERMISSIONS: dict[str, str] = {
    "contents": "write",
    "issues": "write",
    "pull_requests": "write",
    "metadata": "read",
}

DEFAULT_WEBHOOK_EVENTS: list[str] = [
    "issues",
    "issue_comment",
    "pull_request",
    "pull_request_review",
    "pull_request_review_comment",
]


def build_github_app_manifest(
    *,
    redirect_url: str,
    app_name: str = "SoftwareFactory",
    homepage_url: str = "https://github.com/zmad5306/SoftwareFactory",
    webhook_url: str | None = None,
) -> dict[str, Any]:
    """Construct a private, per-account/org GitHub App Manifest (`public: false`).

    Each personal account or GitHub organization creates and owns its own private GitHub App
    so repository permissions stay scoped to that single account/org rather than a shared global app.
    """
    cleaned_webhook = (webhook_url or "").strip()
    return {
        "name": app_name.strip() or "SoftwareFactory",
        "url": homepage_url,
        "redirect_url": redirect_url,
        "public": False,
        "default_permissions": dict(REQUIRED_APP_PERMISSIONS),
        "default_events": list(DEFAULT_WEBHOOK_EVENTS),
        "hook_attributes": {
            "url": cleaned_webhook or "https://example.com/api/webhooks/github",
            "active": bool(cleaned_webhook),
        },
    }


def manifest_creation_url(
    *,
    web_base: str = "https://github.com",
    org: str | None = None,
    state: str | None = None,
) -> str:
    """Return the GitHub App Manifest creation endpoint URL (personal or organization)."""
    base = web_base.rstrip("/")
    cleaned_org = (org or "").strip()
    if cleaned_org:
        url = f"{base}/organizations/{cleaned_org}/settings/apps/new"
    else:
        url = f"{base}/settings/apps/new"
    if state:
        url = f"{url}?state={state}"
    return url


def exchange_manifest_code(
    code: str,
    *,
    api_base: str = "https://api.github.com",
    timeout_seconds: float = 20.0,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Exchange a temporary GitHub App Manifest `code` for App ID, slug, PEM, and webhook secret."""
    cleaned_code = code.strip()
    if not cleaned_code:
        raise ValueError("Missing GitHub App manifest conversion code.")

    path = f"/app-manifests/{cleaned_code}/conversions"
    if http_client is not None:
        resp = http_client.post(path, headers=dict(_GITHUB_API_HEADERS))
        resp.raise_for_status()
        data = resp.json()
    else:
        with httpx.Client(
            base_url=api_base.rstrip("/"),
            headers=dict(_GITHUB_API_HEADERS),
            timeout=timeout_seconds,
        ) as client:
            resp = client.post(path)
            resp.raise_for_status()
            data = resp.json()

    if not isinstance(data, dict):
        raise RuntimeError("Unexpected response from GitHub App manifest conversion endpoint.")
    return data


# ---------------------------------------------------------------------------
# GitHub Webhook Verification
# ---------------------------------------------------------------------------


def verify_github_webhook_signature(
    payload_body: bytes,
    signature_header: str | None,
    secret: str,
) -> bool:
    """Verify GitHub's `X-Hub-Signature-256` HMAC-SHA256 webhook signature in constant time."""
    if not secret or not signature_header:
        return False
    cleaned = signature_header.strip()
    if not cleaned.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        payload_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, cleaned)
