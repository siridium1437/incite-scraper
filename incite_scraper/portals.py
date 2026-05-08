"""Load portal definitions from bundled portals.json."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Portal:
    id: str
    label: str
    description: str
    access: str
    automate: bool
    requires_auth: bool
    login_url: str | None
    seeds: list[str]
    session_file: str | None
    mirror_dir: str


def _portal_from_dict(raw: dict[str, Any]) -> Portal:
    return Portal(
        id=raw["id"],
        label=raw["label"],
        description=raw.get("description", ""),
        access=raw.get("access", "ready"),
        automate=bool(raw.get("automate", True)),
        requires_auth=bool(raw.get("requires_auth", True)),
        login_url=raw.get("login_url"),
        seeds=list(raw.get("seeds") or []),
        session_file=raw.get("session_file"),
        mirror_dir=raw["mirror_dir"],
    )


def portals_json_path(config_path: Path | None = None) -> Path:
    if config_path is not None:
        return config_path.expanduser().resolve()
    return Path(__file__).resolve().parent / "portals.json"


def load_portals(config_path: Path | None = None) -> tuple[dict[str, Any], dict[str, Portal]]:
    path = portals_json_path(config_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    raw_list = data.get("portals") or []
    portals = [_portal_from_dict(p) for p in raw_list]
    by_id = {p.id: p for p in portals}
    if len(by_id) != len(portals):
        raise ValueError("Duplicate portal id in portals.json")
    return data, by_id


def get_portal(portal_id: str, config_path: Path | None = None) -> Portal:
    _, by_id = load_portals(config_path)
    if portal_id not in by_id:
        raise KeyError(f"Unknown portal id: {portal_id!r}")
    return by_id[portal_id]
