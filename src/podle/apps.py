"""App groups from `apps.toml`: friendly names for sets of .exe files."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from podle.config import home


@dataclass(frozen=True)
class AppGroups:
    groups: dict[str, frozenset[str]]  # group -> lowercase exe names

    def group_of(self, exe: str) -> str | None:
        exe = exe.lower()
        for name, exes in self.groups.items():
            if exe in exes:
                return name
        return None


def load_apps(path: Path | None = None) -> AppGroups:
    path = path or home() / "apps.toml"
    if not path.is_file():
        return AppGroups({})
    with open(path, "rb") as f:
        data = tomllib.load(f)
    groups = {}
    for name, cfg in data.get("apps", {}).items():
        match = cfg.get("match", [])
        if not isinstance(match, list) or not all(isinstance(m, str) for m in match):
            raise ValueError(f"{path}: apps.{name}.match must be a list of .exe names")
        groups[name] = frozenset(m.lower() for m in match)
    return AppGroups(groups)
