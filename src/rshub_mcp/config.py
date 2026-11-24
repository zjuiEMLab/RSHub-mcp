"""Configuration for RSHub-mcp."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def _parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: Optional[str], default: int) -> int:
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def _parse_paths(value: Optional[str]) -> tuple[Path, ...]:
    if not value or not value.strip():
        return ()
    paths: list[Path] = []
    for part in value.split(os.pathsep):
        cleaned = part.strip()
        if cleaned:
            paths.append(Path(cleaned).expanduser().resolve())
    return tuple(paths)


@dataclass(frozen=True)
class Settings:
    """Runtime settings loaded from environment variables."""

    public_url: str = "https://rshub.zju.edu.cn"
    user_api_prefix: str = "/users"
    token_env: Optional[str] = None
    token_path: Path = Path.home() / ".rshub" / "token"
    contract_dir: Optional[Path] = None
    bundle_url: Optional[str] = None
    cache_dir: Path = Path.home() / ".rshub" / "cache" / "bundle-v1"
    bundle_ttl_seconds: int = 3600
    draft_db_path: Path = Path.home() / ".rshub" / "drafts.sqlite3"
    draft_ttl_seconds: int = 86400
    output_dir: Path = Path.home() / ".rshub" / "outputs"
    allowed_output_dirs: tuple[Path, ...] = ()
    charge_credits: bool = False  # 0 credits during development by default
    default_model_credits: int = 1
    http_user_agent: str = "RSHub-MCP/0.1.0"
    request_timeout_seconds: float = 30.0
    login_timeout_seconds: float = 300.0
    confirm_timeout_seconds: float = 300.0

    @classmethod
    def from_env(cls) -> "Settings":
        home_rshub = Path(os.getenv("RSHUB_HOME", str(Path.home() / ".rshub"))).expanduser()
        contract_dir_raw = os.getenv("RSHUB_CONTRACT_DIR", "").strip()
        bundle_url_raw = os.getenv("RSHUB_BUNDLE_URL", "").strip()
        token_env_raw = os.getenv("RSHUB_TOKEN", "").strip() or None
        token_path_raw = os.getenv("RSHUB_TOKEN_PATH", "").strip()
        cache_dir_raw = os.getenv("RSHUB_CACHE_DIR", "").strip()
        draft_db_raw = os.getenv("RSHUB_DRAFT_DB", "").strip()
        output_dir_raw = os.getenv("RSHUB_OUTPUT_DIR", "").strip()

        return cls(
            public_url=os.getenv("RSHUB_PUBLIC_URL", "https://rshub.zju.edu.cn").strip().rstrip("/"),
            user_api_prefix="/" + os.getenv("RSHUB_USER_API_PREFIX", "/users").strip().strip("/"),
            token_env=token_env_raw,
            token_path=Path(token_path_raw).expanduser() if token_path_raw else home_rshub / "token",
            contract_dir=Path(contract_dir_raw).expanduser().resolve() if contract_dir_raw else None,
            bundle_url=bundle_url_raw.rstrip("/") if bundle_url_raw else None,
            cache_dir=Path(cache_dir_raw).expanduser() if cache_dir_raw else home_rshub / "cache" / "bundle-v1",
            bundle_ttl_seconds=_parse_int(os.getenv("RSHUB_BUNDLE_TTL_SECONDS"), 3600),
            draft_db_path=Path(draft_db_raw).expanduser() if draft_db_raw else home_rshub / "drafts.sqlite3",
            draft_ttl_seconds=_parse_int(os.getenv("RSHUB_DRAFT_TTL_SECONDS"), 86400),
            output_dir=Path(output_dir_raw).expanduser() if output_dir_raw else home_rshub / "outputs",
            allowed_output_dirs=_parse_paths(os.getenv("RSHUB_ALLOWED_OUTPUT_DIRS")),
            charge_credits=_parse_bool(os.getenv("RSHUB_MCP_CHARGE_CREDITS"), default=False),
            default_model_credits=max(0, _parse_int(os.getenv("RSHUB_MCP_DEFAULT_CREDITS"), 1)),
            http_user_agent=os.getenv("RSHUB_HTTP_USER_AGENT", "RSHub-MCP/0.1.0").strip() or "RSHub-MCP/0.1.0",
            confirm_timeout_seconds=float(_parse_int(os.getenv("RSHUB_CONFIRM_TIMEOUT_SECONDS"), 300)),
        )

    @property
    def user_api_base(self) -> str:
        return f"{self.public_url}{self.user_api_prefix}"
