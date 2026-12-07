"""Fail-fast configuration for herdr-bridge."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import tomllib
from typing import Any

DEFAULT_SOURCE_ID = "herdr-bridge"
VALID_MODES = ("auto", "opt-in")
VALID_CLOSE_POLICIES = ("keep", "kill")
VALID_ERROR_MODES = ("blocked", "unknown")
TEMPLATE_VARS = {"ws_slug": "w", "pane_short": "p", "ws_id": "w"}
_ALLOWED_KEYS = frozenset({
    "mode", "on_pane_close", "hc_keep", "notify_on_blocked", "sync_mobile_spaces",
    "error_as", "name_template", "exclude_workspaces",
    "herdr_bin", "hc_bin", "herdr_socket", "state_dir", "source_id",
})


class ConfigError(ValueError):
    """Raised on invalid or unknown configuration settings."""


def default_config_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "herdr-bridge" / "config.toml"


def validate_name_template(template: str) -> str:
    """Validate hc name_template placeholders up front (empty string disables static --name)."""
    if not isinstance(template, str):
        raise ConfigError(f"name_template must be a string, got {type(template).__name__}")
    if template == "":
        return template
    if not template.strip():
        raise ConfigError("name_template must be empty or a valid template (e.g. '{ws_slug}-{pane_short}')")
    try:
        rendered = template.format(**TEMPLATE_VARS)
    except (KeyError, IndexError, ValueError, AttributeError) as exc:
        allowed = ", ".join(f"{{{k}}}" for k in TEMPLATE_VARS)
        raise ConfigError(f"Invalid name_template {template!r}: {exc}. Allowed: {allowed}") from exc
    if not rendered.strip():
        raise ConfigError(f"name_template {template!r} renders empty")
    return template


@dataclass(slots=True)
class BridgeConfig:
    """Validated runtime settings loaded from config.toml."""

    mode: str = "auto"
    on_pane_close: str = "keep"
    hc_keep: bool = True
    notify_on_blocked: bool = True
    sync_mobile_spaces: bool = True
    error_as: str = "blocked"
    name_template: str = ""
    exclude_workspaces: list[str] = field(default_factory=list)
    herdr_bin: str = field(default_factory=lambda: os.environ.get("HERDR_BIN_PATH", "herdr"))
    hc_bin: str = "hc"
    herdr_socket: Path = field(default_factory=lambda: Path(os.environ["HERDR_SOCKET_PATH"]) if os.environ.get("HERDR_SOCKET_PATH") else Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "herdr" / "herdr.sock")
    state_dir: Path = field(default_factory=lambda: Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "herdr-bridge")
    source_id: str = DEFAULT_SOURCE_ID

    def __post_init__(self) -> None:
        for k, v, ok in (("mode", self.mode, VALID_MODES), ("on_pane_close", self.on_pane_close, VALID_CLOSE_POLICIES), ("error_as", self.error_as, VALID_ERROR_MODES)):
            if not isinstance(v, str) or v not in ok:
                raise ConfigError(f"Invalid {k}={v!r}; expected one of: {', '.join(ok)}")
        for k, v in (("hc_keep", self.hc_keep), ("notify_on_blocked", self.notify_on_blocked), ("sync_mobile_spaces", self.sync_mobile_spaces)):
            if not isinstance(v, bool):
                raise ConfigError(f"Invalid {k}={v!r}; expected bool, got {type(v).__name__}")
        for k, v in (("herdr_bin", self.herdr_bin), ("hc_bin", self.hc_bin), ("source_id", self.source_id)):
            if not isinstance(v, str) or not v.strip():
                raise ConfigError(f"Invalid {k}={v!r}; expected non-empty string")
        validate_name_template(self.name_template)
        if not isinstance(self.exclude_workspaces, list) or not all(isinstance(x, str) for x in self.exclude_workspaces):
            raise ConfigError("exclude_workspaces must be a list of strings")
        self.herdr_socket = Path(os.path.expanduser(str(self.herdr_socket)))
        self.state_dir = Path(os.path.expanduser(str(self.state_dir)))

    @property
    def bindings_path(self) -> Path:
        return self.state_dir / "bindings.db"

    @property
    def pid_path(self) -> Path:
        return self.state_dir / "daemon.pid"

    @property
    def log_path(self) -> Path:
        return self.state_dir / "daemon.log"

    @property
    def status_path(self) -> Path:
        return self.state_dir / "daemon-status.json"


def load_config(path: Path | None = None) -> BridgeConfig:
    """Load and strictly validate BridgeConfig from TOML."""
    cfg_path = path or default_config_path()
    if not cfg_path.exists():
        return BridgeConfig()
    try:
        with cfg_path.open("rb") as f:
            raw: dict[str, Any] = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to parse {cfg_path}: {exc}") from exc
    if unknown := sorted(set(raw) - _ALLOWED_KEYS):
        raise ConfigError(f"{cfg_path}: unknown key(s): {', '.join(unknown)}. Valid: {', '.join(sorted(_ALLOWED_KEYS))}")
    for pk in ("herdr_socket", "state_dir"):
        if pk in raw and (not isinstance(raw[pk], str) or not raw[pk].strip()):
            raise ConfigError(f"{cfg_path}: {pk} must be a non-empty path string")
    try:
        return BridgeConfig(**raw)
    except ConfigError as exc:
        raise ConfigError(f"{cfg_path}: {exc}") from exc
