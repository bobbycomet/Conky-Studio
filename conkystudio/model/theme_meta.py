"""
theme.json -- the metadata manifest that sits at the root of every theme
folder, e.g.:

    ~/.config/conky/Batman/theme.json

This is what lets the Manager tab show a library of installed themes
without guessing: name/author/version/description for the list view,
resolution + requires[] for a pre-launch dependency check, tags for
search/filter, and (once a theme came from the Store) store_id/sha256
so re-checking for updates doesn't require re-downloading anything.

Directory convention a theme.json describes:

    <ThemeName>/
    |-- theme.json
    |-- start.sh
    |-- preview.png        (optional, shown as a thumbnail in the Manager)
    |-- README.md           (optional, shown in an "Info" panel)
    |-- LICENSE              (optional)
    |-- project.cstudio    (optional, the editable Studio project)
    |-- conky.conf
    |-- render.lua
    |-- images/
    |-- fonts/
    |-- scripts/

Fields (all optional when hand-written; readers fall back to defaults):

    format        layout version of this file. Missing means 1 (any
                  theme.json written before "format" existed); Conky
                  Studio writes THEME_FORMAT.
    name, author, version, description
    resolution    "WxH" of the primary window
    requires      requirement keys a theme needs at runtime ("lua-cairo",
                  plus keys from hardware/deps.py such as "curl")
    tags          free-form search tags
    created_with  "conky-studio" for themes Conky Studio built
    monitor       Manager pin: "auto" | "primary" | output name (DP-1, ...)
    store_id, sha256
                  set only for themes installed from the Store
    windows       (format 2) one entry per Conky process start.sh runs:

        {"id": "main", "name": "Main", "conf": "conky.conf",
         "monitor": "auto", "resolution": "1920x1080",
         "enabled": true, "primary": true}

                  exactly one entry has "primary": true -- that window's
                  conf is the theme's main config. Older files may carry
                  "windows" without "primary"; treat the first entry as
                  primary then.
    project       relative path of the editable .cstudio project shipped
                  with the theme ("project.cstudio"); set only when the
                  build was asked to include it.
"""
from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass, field
from typing import Optional

THEME_META_FILENAME = "theme.json"
THEME_PROJECT_FILENAME = "project.cstudio"
# Bump when the meaning of a field changes or a new required one appears.
THEME_FORMAT = 2


@dataclass
class ThemeMeta:
    name: str = "Untitled HUD"
    author: str = ""
    version: str = "1.0.0"
    description: str = ""
    resolution: str = "1920x1080"
    requires: list[str] = field(default_factory=lambda: ["lua-cairo"])
    tags: list[str] = field(default_factory=list)
    created_with: str = "conky-studio"
    store_id: Optional[str] = None
    sha256: Optional[str] = None
    # Optional Manager pin: "auto" | "primary" | concrete output name (DP-1, HDMI-A-1, …).
    # When set to a concrete output, ThemeProcessManager injects xinerama_head at start.
    monitor: str = "auto"
    # Multi-window bookkeeping written by the builder (see the module docstring).
    windows: list[dict] = field(default_factory=list)
    # Editable project bundled next to theme.json, relative to the theme folder.
    project: str = ""
    format: int = THEME_FORMAT

    def to_dict(self) -> dict:
        d = dataclasses.asdict(self)
        # Keep store-only bookkeeping fields out of manually-authored files
        # unless they're actually set, so a hand-edited theme.json stays tidy.
        if d["store_id"] is None:
            d.pop("store_id")
        if d["sha256"] is None:
            d.pop("sha256")
        # Omit default monitor so older themes stay tidy
        if d.get("monitor") in (None, "", "auto"):
            d.pop("monitor", None)
        if not d["windows"]:
            d.pop("windows")
        if not d["project"]:
            d.pop("project")
        # Version first, so it's the first thing anyone opening the file sees.
        return {"format": d.pop("format"), **d}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    @staticmethod
    def from_dict(d: dict) -> "ThemeMeta":
        return ThemeMeta(
            name=d.get("name", "Untitled HUD"),
            author=d.get("author", ""),
            version=str(d.get("version", "1.0.0")),
            description=d.get("description", ""),
            resolution=d.get("resolution", "1920x1080"),
            requires=list(d.get("requires", ["lua-cairo"])),
            tags=list(d.get("tags", [])),
            created_with=d.get("created_with", "conky-studio"),
            store_id=d.get("store_id"),
            sha256=d.get("sha256"),
            monitor=str(d.get("monitor") or "auto"),
            windows=[dict(w) for w in (d.get("windows") or []) if isinstance(w, dict)],
            project=str(d.get("project") or ""),
            format=_int_or(d.get("format"), 1),
        )

    @staticmethod
    def load(path: str) -> "ThemeMeta":
        with open(path, "r", encoding="utf-8") as f:
            return ThemeMeta.from_dict(json.load(f))

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            f.write(self.to_json())


def _int_or(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
