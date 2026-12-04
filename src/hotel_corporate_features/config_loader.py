from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class RuntimeConfig:
    """Resolved configuration paths and loaded JSON rules for runtime services."""

    config_dir: Path
    data_dir: Path
    vault_db_path: Path
    audit_db_path: Path
    team_room_db_path: Path
    host: str
    port: int
    log_level: str
    policy_rules: dict[str, Any]
    codec_registry: dict[str, Any]

    def to_summary(self) -> dict[str, Any]:
        return {
            "config_dir": str(self.config_dir),
            "data_dir": str(self.data_dir),
            "vault_db_path": str(self.vault_db_path),
            "audit_db_path": str(self.audit_db_path),
            "host": self.host,
            "port": self.port,
            "log_level": self.log_level,
            "policy_bundle_version": self.policy_rules.get("policy_bundle_version", "unknown"),
            "codec_code_version": self.codec_registry.get("codec_code_version", "unknown"),
            "active_schema_version": self.codec_registry.get("active_schema_version", "v2"),
        }


def discover_project_root() -> Path:
    """Locate the project root containing configs/ relative to this package or cwd."""
    package_root = Path(__file__).resolve().parents[2]
    if (package_root / "configs").is_dir():
        return package_root
    cwd = Path.cwd()
    if (cwd / "configs").is_dir():
        return cwd
    return package_root


def read_json_config(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Required configuration file not found: {path}")
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Configuration file must contain a JSON object: {path}")
    return data


def load_runtime_config(
    *,
    config_dir: str | Path | None = None,
    data_dir: str | Path | None = None,
    vault_db_path: str | Path | None = None,
    audit_db_path: str | Path | None = None,
    team_room_db_path: str | Path | None = None,
    host: str | None = None,
    port: int | None = None,
) -> RuntimeConfig:
    """Load policy rules and feature codec registry from configs/ plus environment overrides."""
    root = discover_project_root()
    resolved_config_dir = Path(
        config_dir or os.environ.get("HCF_CONFIG_DIR") or (root / "configs")
    ).resolve()
    resolved_data_dir = Path(
        data_dir or os.environ.get("HCF_DATA_DIR") or (root / "var" / "data")
    ).resolve()
    resolved_data_dir.mkdir(parents=True, exist_ok=True)

    resolved_vault = Path(
        vault_db_path
        or os.environ.get("HCF_VAULT_DB")
        or (resolved_data_dir / "hotel_feature_vault.sqlite3")
    ).resolve()
    resolved_audit = Path(
        audit_db_path
        or os.environ.get("HCF_AUDIT_DB")
        or (resolved_data_dir / "booking_feature_audit.sqlite3")
    ).resolve()
    resolved_team_room = Path(
        team_room_db_path
        or os.environ.get("HCF_TEAM_ROOM_DB")
        or (resolved_data_dir / "team_room_inventory.sqlite3")
    ).resolve()

    resolved_host = str(host or os.environ.get("HCF_HOST") or "0.0.0.0")
    resolved_port = int(port if port is not None else os.environ.get("HCF_PORT", "8000"))
    log_level = str(os.environ.get("HCF_LOG_LEVEL", "INFO")).upper()

    policy_rules = read_json_config(resolved_config_dir / "policy_rules.json")
    codec_registry = read_json_config(resolved_config_dir / "feature_codec_registry.json")
    return RuntimeConfig(
        config_dir=resolved_config_dir,
        data_dir=resolved_data_dir,
        vault_db_path=resolved_vault,
        audit_db_path=resolved_audit,
        team_room_db_path=resolved_team_room,
        host=resolved_host,
        port=resolved_port,
        log_level=log_level,
        policy_rules=policy_rules,
        codec_registry=codec_registry,
    )
