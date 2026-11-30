"""Runtime configuration."""

from __future__ import annotations

import ipaddress
import secrets
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def is_loopback(host: str) -> bool:
    if host in ("localhost", ""):
        return host == "localhost"
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MEMORY_", extra="ignore")

    db_path: Path = Path("./data/memory.db")
    token: str = Field(min_length=16, description="Bearer token used by MCP clients")
    ui_password: str | None = None
    ui_auth: bool = True
    bind_host: str = "127.0.0.1"
    port: int = 8765
    max_body_bytes: int = 256 * 1024
    session_secret: str | None = None
    session_max_age: int = 8 * 3600
    log_level: str = "info"
    trusted_origins: str = ""
    llm_url: str = ""
    llm_api_key: str = ""
    llm_models: str = ""
    llm_timeout: float = 90.0
    llm_write_check: bool = True
    # Per-model limit for the write check, so a slow model falls back to the next one quickly.
    llm_write_timeout: float = 20.0
    llm_parallel: int = Field(default=6, ge=1, le=32)
    backup_dir: Path | None = None
    backup_keep: int = Field(default=7, ge=0)
    backup_interval_hours: float = Field(default=24.0, gt=0)
    history_days: int = Field(default=180, ge=0)
    projects_dir: str = ""
    repo_paths: str = ""

    @field_validator("db_path")
    @classmethod
    def _expand(cls, value: Path) -> Path:
        return value.expanduser()

    @model_validator(mode="after")
    def _guard_exposure(self) -> Settings:
        if not self.ui_auth and not is_loopback(self.bind_host):
            raise ValueError(
                "MEMORY_UI_AUTH=off is only allowed when MEMORY_BIND_HOST is a loopback "
                f"address (got {self.bind_host!r})"
            )
        if self.ui_auth and not (self.ui_password or self.token):
            raise ValueError("MEMORY_UI_PASSWORD or MEMORY_TOKEN is required when UI auth is on")
        return self

    @property
    def data_dir(self) -> Path:
        return self.db_path.parent

    @property
    def backup_path(self) -> Path:
        return (self.backup_dir or self.data_dir / "backups").expanduser()

    @property
    def llm_model_list(self) -> list[str]:
        return [item.strip() for item in self.llm_models.split(",") if item.strip()]

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_url and self.llm_api_key and self.llm_model_list)

    def repo_root(self, scope: str) -> str | None:
        """Local checkout for a `repo:<name>` scope, used to build editor links."""
        if not scope.startswith("repo:"):
            return None
        name = scope.removeprefix("repo:")
        for item in self.repo_paths.split(","):
            key, _, path = item.partition("=")
            if key.strip() == name and path.strip():
                return path.strip().rstrip("/")
        if self.projects_dir and name and "/" not in name and name not in (".", ".."):
            return f"{self.projects_dir.rstrip('/')}/{name}"
        return None

    @property
    def ui_credential(self) -> str:
        return self.ui_password or self.token

    @property
    def allowed_origins(self) -> list[str]:
        host = "127.0.0.1" if self.bind_host in ("0.0.0.0", "::") else self.bind_host
        origins = [
            f"http://{host}:{self.port}",
            f"http://localhost:{self.port}",
        ]
        extra = [item.strip() for item in self.trusted_origins.split(",") if item.strip()]
        return [*origins, *extra]

    @property
    def allowed_hosts(self) -> list[str]:
        return [
            f"127.0.0.1:{self.port}",
            f"localhost:{self.port}",
            f"[::1]:{self.port}",
        ]

    def resolve_session_secret(self) -> str:
        """Use the configured secret, or persist a generated one next to the database."""
        if self.session_secret:
            return self.session_secret
        self.data_dir.mkdir(parents=True, exist_ok=True)
        secret_file = self.data_dir / ".session_secret"
        if secret_file.exists():
            return secret_file.read_text(encoding="utf-8").strip()
        secret = secrets.token_urlsafe(48)
        secret_file.write_text(secret, encoding="utf-8")
        secret_file.chmod(0o600)
        return secret


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
