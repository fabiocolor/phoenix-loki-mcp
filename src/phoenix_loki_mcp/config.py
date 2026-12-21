"""Target registry, configuration, and output sanitization."""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path(
    os.environ.get(
        "PHOENIX_LOKI_CONFIG",
        Path.home() / ".config" / "phoenix-loki-mcp" / "targets.json",
    )
)

# Redaction patterns for license keys, RLM secrets, tokens, and credentials.
_REDACT_PATTERNS = [
    # Filmworkz 4x4 activation keys (XXXX-XXXX-XXXX-XXXX)
    re.compile(r"\b[A-Za-z0-9]{4}(?:-[A-Za-z0-9]{4}){3}\b"),
    # Resolve 5x5 keys (XXXXX-XXXXX-XXXXX-XXXXX-XXXXX)
    re.compile(r"\b[A-Za-z0-9]{5}(?:-[A-Za-z0-9]{5}){4}\b"),
    # Explicit key/token/password assignments
    re.compile(
        r"(?i)(password|passwd|secret|token|api[_-]?key|activation[_-]?key|license[_-]?key)\s*[:=]\s*\S+"
    ),
]


def redact_sensitive(text: str) -> str:
    """Redact activation keys, tokens, and credential patterns from tool output."""
    if not text:
        return text
    cleaned = text
    for idx, pattern in enumerate(_REDACT_PATTERNS):
        if idx < 2:
            cleaned = pattern.sub("[REDACTED-KEY]", cleaned)
        else:
            cleaned = pattern.sub(r"\1=[REDACTED]", cleaned)
    return cleaned


def filter_safe_lines(lines: list[str], max_lines: int = 120) -> list[str]:
    """Redact sensitive tokens from output lines and keep the tail bounded."""
    redacted = [redact_sensitive(line) for line in lines]
    if len(redacted) > max_lines:
        return redacted[-max_lines:]
    return redacted


@dataclass
class TargetSpec:
    """Configuration for a Phoenix workstation and/or Loki controller.

    No credentials are ever stored here. Remote Windows execution uses existing
    key-authenticated SSH aliases; Loki WebSocket uses LAN or VPN addresses.
    """

    name: str
    transport: str = "ssh"  # "local" | "ssh"
    ssh_host: str | None = None
    phoenix_version: str | None = None
    phoenix_path: str | None = None
    phoenix_user: str = "Default"
    preferred_app: str = "phoenix"  # "phoenix" | "nucoda"
    loki_url: str | None = None  # e.g. ws://192.0.2.10:9092
    loki_ui_url: str | None = None  # e.g. http://192.0.2.10:8085
    loki_root: str = r"C:\Loki 2.0\root"
    loki_tcp_port: int = 8081
    backend: str = "auto"  # "auto" (Python-first, PowerShell fallback) | "python" | "powershell"
    notes: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if not data.get("extra"):
            data.pop("extra", None)
        return data

    @classmethod
    def from_dict(cls, name: str, raw: dict[str, Any]) -> "TargetSpec":
        known = {
            "transport",
            "ssh_host",
            "phoenix_version",
            "phoenix_path",
            "phoenix_user",
            "preferred_app",
            "loki_url",
            "loki_ui_url",
            "loki_root",
            "loki_tcp_port",
            "backend",
            "notes",
        }
        kwargs: dict[str, Any] = {"name": name}
        extra: dict[str, Any] = {}
        for k, v in raw.items():
            if k in known:
                kwargs[k] = v
            elif k != "name":
                extra[k] = v
        if extra:
            kwargs["extra"] = extra
        return cls(**kwargs)


class TargetRegistry:
    """Loads, resolves, and saves target host configurations."""

    def __init__(self, config_path: Path | None = None):
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH

    def load_all(self) -> dict[str, TargetSpec]:
        if not self.config_path.is_file():
            return {}
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        targets_raw = raw.get("targets", raw) if isinstance(raw, dict) else {}
        result: dict[str, TargetSpec] = {}
        if isinstance(targets_raw, dict):
            for name, entry in targets_raw.items():
                if isinstance(entry, dict):
                    result[name] = TargetSpec.from_dict(name, entry)
        return result

    def get_default_name(self) -> str | None:
        if env_default := os.environ.get("PHOENIX_LOKI_DEFAULT_TARGET"):
            return env_default.strip() or None
        if self.config_path.is_file():
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("default_target"):
                return str(raw["default_target"])
        return None

    def resolve(self, target: str | None = None) -> TargetSpec:
        """Resolve a target by registry name, 'local', ws:// URL, or ad-hoc SSH alias."""
        all_targets = self.load_all()
        chosen = (target or "").strip() or (self.get_default_name() or "")

        if not chosen:
            if os.name == "nt":
                return TargetSpec(
                    name="local",
                    transport="local",
                    loki_url=os.environ.get("LOKI_WS_URL", "ws://127.0.0.1:9092"),
                    loki_ui_url=os.environ.get("LOKI_UI_URL", "http://127.0.0.1:8085"),
                )
            if len(all_targets) == 1:
                return next(iter(all_targets.values()))
            raise ValueError(
                "No target specified and no default_target configured. "
                "Pass target='<ssh-alias-or-local>' or add one: phoenix-loki-cli call targets_manage --args '{\"action\":\"upsert\",\"name\":\"ws1\",\"ssh_host\":\"ws1\",\"set_default\":true}'."
            )

        # Case-insensitive registry lookup
        for key, spec in all_targets.items():
            if key.lower() == chosen.lower():
                return spec

        if chosen.lower() == "local":
            return TargetSpec(
                name="local",
                transport="local",
                loki_url=os.environ.get("LOKI_WS_URL", "ws://127.0.0.1:9092"),
                loki_ui_url=os.environ.get("LOKI_UI_URL", "http://127.0.0.1:8085"),
            )

        if chosen.startswith(("ws://", "wss://")):
            host = chosen.split("://", 1)[1].split("/", 1)[0].split(":", 1)[0]
            return TargetSpec(
                name=host,
                transport="ssh",
                ssh_host=host,
                loki_url=chosen,
                loki_ui_url=f"http://{host}:8085",
            )

        # Ad-hoc SSH alias (e.g. "grade-ws1", "loki-ctl")
        return TargetSpec(
            name=chosen,
            transport="ssh",
            ssh_host=chosen,
            loki_url=f"ws://{chosen}:9092",
            loki_ui_url=f"http://{chosen}:8085",
        )

    def upsert(self, spec: TargetSpec, set_default: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {"targets": {}}
        if self.config_path.is_file():
            existing = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                data = existing
                if "targets" not in data or not isinstance(data["targets"], dict):
                    data["targets"] = {}
        data["targets"][spec.name] = spec.to_dict()
        if set_default:
            data["default_target"] = spec.name
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.config_path)
        return data

    def remove(self, name: str) -> bool:
        if not self.config_path.is_file():
            return False
        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        targets = data.get("targets", {})
        if name not in targets:
            return False
        del targets[name]
        if data.get("default_target") == name:
            data.pop("default_target", None)
        tmp = self.config_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.config_path)
        return True
