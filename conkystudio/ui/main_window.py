"""Top-level QMainWindow: menu bar + the three tabs."""
from __future__ import annotations

import os
import re
import zipfile

from PyQt6.QtWidgets import (
    QMainWindow, QTabWidget, QFileDialog, QMessageBox, QDialog, QVBoxLayout,
    QLabel, QPlainTextEdit, QPushButton, QInputDialog, QLineEdit, QHBoxLayout,
    QListWidget, QListWidgetItem, QComboBox, QFormLayout, QGroupBox,
    QDialogButtonBox, QWidget,
)
from PyQt6.QtGui import QAction, QGuiApplication
from PyQt6.QtCore import Qt, QDir, QTimer, QRect, QT_TRANSLATE_NOOP

from conkystudio.model.project import Project
from conkystudio.ui.manager_tab import ManagerTab
from conkystudio.ui.studio.studio_tab import StudioTab
from conkystudio.ui.store_tab import StoreTab
from conkystudio.store import OcsLocalServer, handle_ocs_url
from conkystudio.codegen import builder
from conkystudio.hardware import discovery
from conkystudio.fonts import manager as font_manager
from conkystudio.plugins import loader as plugin_loader
from conkystudio.nodes import registry as node_registry
from conkystudio.ui.studio.theme_wizard import ThemeWizardDialog
from conkystudio.ui.studio.studio_tour import StudioTour
from conkystudio.ui.studio.guided_tour import GuidedTour
from conkystudio import update_checker
from conkystudio import settings as app_settings
from conkystudio.ui.deps_dialog import DependenciesDialog, DepsCheckWorker

DEFAULT_INSTALL_ROOT = os.path.expanduser("~/.config/conky")
# Opt-in: draw preview.png after each build (runs the theme, sandboxed).
PREVIEW_SETTING = "build/render_preview"
SUPPORT_DISCORD_URL = "https://discord.gg/kJZCZWg5nw"
SUPPORT_YOUTUBE_URL = "https://www.youtube.com/@BobbyComet"
NODE_VAULT_STORE_URL = "https://bobbycomet.github.io/Conky-Studio-Community-Plugins/#/"
WIKI_URL = "https://github.com/bobbycomet/Conky-Studio/wiki"


class PluginsDialog(QDialog):
    # Categories plugins may use -- display label -> registry category key.
    # "All" is handled separately (maps to None, no filter).
    _CATEGORY_FILTER_KEYS = {
        QT_TRANSLATE_NOOP("PluginsDialog", "Logic"): "logic",
        QT_TRANSLATE_NOOP("PluginsDialog", "Visual"): "visual",
        QT_TRANSLATE_NOOP("PluginsDialog", "Source"): "source",
        QT_TRANSLATE_NOOP("PluginsDialog", "Canvas Ext"): "canvas_ext",
    }
    _CATEGORY_FILTERS = (QT_TRANSLATE_NOOP("PluginsDialog", "All"),) + tuple(_CATEGORY_FILTER_KEYS.keys())

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Plugins"))
        self.resize(620, 620)
        self._manifest = None
        self._installed_cache: list = []  # raw meta dicts, filtered on display
        self._fetch_cache: list = []      # PluginNode instances from last Fetch
        layout = QVBoxLayout(self)

        heading = QLabel(self.tr("Plugins"))
        heading.setProperty("role", "heading")
        layout.addWidget(heading)
        warn = QLabel(
            self.tr("A plugin's Lua runs wherever you use it, inside Conky's own process -- the same trust "
            "level as installing a theme or script. Only load plugins from a source you trust. "
            "Installed plugins are saved under ~/.config/conky-studio/plugins/ and stay available "
            "across restarts and Fetch operations until you uninstall them.")
        )
        warn.setProperty("role", "caption")
        warn.setWordWrap(True)
        layout.addWidget(warn)

        installed_heading = QLabel(self.tr("Installed"))
        installed_heading.setProperty("role", "heading")
        layout.addWidget(installed_heading)

        installed_filter_row = QHBoxLayout()
        installed_filter_row.addWidget(QLabel(self.tr("Category")))
        self.installed_category = QComboBox()
        for name in self._CATEGORY_FILTERS:
            self.installed_category.addItem(self.tr(name), name)
        self.installed_category.setToolTip(
            self.tr("Show only installed plugins in this category (Logic / Visual / Source / Canvas Ext)")
        )
        self.installed_category.currentIndexChanged.connect(self._rebuild_installed_list)
        installed_filter_row.addWidget(self.installed_category)
        installed_filter_row.addStretch(1)
        layout.addLayout(installed_filter_row)

        self.installed_list = QListWidget()
        self.installed_list.setMinimumHeight(120)
        self.installed_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        layout.addWidget(self.installed_list, 1)

        installed_btn_row = QHBoxLayout()
        self.uninstall_btn = QPushButton(self.tr("Uninstall"))
        self.uninstall_btn.setToolTip(
            self.tr("Remove selected or checked plugins from this session and from disk "
            "(only items currently visible under the category filter are considered)")
        )
        self.uninstall_btn.clicked.connect(self._uninstall_selected)
        installed_btn_row.addWidget(self.uninstall_btn)
        installed_btn_row.addStretch(1)
        layout.addLayout(installed_btn_row)

        fetch_heading = QLabel(self.tr("Fetch / install more"))
        fetch_heading.setProperty("role", "heading")
        layout.addWidget(fetch_heading)

        url_row = QHBoxLayout()
        url_row.addWidget(QLabel(self.tr("Manifest URL")))
        self.url_edit = QLineEdit(getattr(plugin_loader, "DEFAULT_PLUGINS_URL", ""))
        url_row.addWidget(self.url_edit, 1)
        fetch_btn = QPushButton(self.tr("Fetch"))
        fetch_btn.setObjectName("primary")
        fetch_btn.clicked.connect(self._fetch)
        url_row.addWidget(fetch_btn)
        visit_store_btn = QPushButton(self.tr("Visit Store \u2197"))
        visit_store_btn.setToolTip(self.tr("Open the Node Vault website in your browser"))
        visit_store_btn.clicked.connect(self._open_node_vault)
        url_row.addWidget(visit_store_btn)
        layout.addLayout(url_row)

        fetch_filter_row = QHBoxLayout()
        fetch_filter_row.addWidget(QLabel(self.tr("Category")))
        self.fetch_category = QComboBox()
        for name in self._CATEGORY_FILTERS:
            self.fetch_category.addItem(self.tr(name), name)
        self.fetch_category.setToolTip(
            self.tr("Show only catalogue plugins in this category before installing")
        )
        self.fetch_category.currentIndexChanged.connect(self._rebuild_fetch_list)
        fetch_filter_row.addWidget(self.fetch_category)
        fetch_filter_row.addStretch(1)
        layout.addLayout(fetch_filter_row)

        self.list_widget = QListWidget()
        layout.addWidget(self.list_widget, 1)

        btn_row = QHBoxLayout()
        self.load_btn = QPushButton(self.tr("Install Checked"))
        self.load_btn.setObjectName("primary")
        self.load_btn.setEnabled(False)
        self.load_btn.setToolTip(
            self.tr("Install checked plugins from the list below "
            "(only the currently filtered category is shown)")
        )
        self.load_btn.clicked.connect(self._load_checked)
        btn_row.addWidget(self.load_btn)
        close_btn = QPushButton(self.tr("Close"))
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

        try:
            self._refresh_installed()
        except Exception as e:
            self.installed_list.clear()
            self.installed_list.addItem(self.tr("(could not list installed plugins: {0})").format(e))
            self.uninstall_btn.setEnabled(False)

    def _open_node_vault(self):
        from PyQt6.QtGui import QDesktopServices
        from PyQt6.QtCore import QUrl
        QDesktopServices.openUrl(QUrl(NODE_VAULT_STORE_URL))

    @staticmethod
    def _category_key(raw) -> str:
        return (str(raw or "")).strip().lower()

    def _filter_category_value(self, combo: QComboBox):
        """None = All; otherwise the registry category key (logic/visual/source/canvas_ext)."""
        text = (combo.currentData() or "All").strip()
        if text == "All":
            return None
        return self._CATEGORY_FILTER_KEYS.get(text, text.lower())

    def _refresh_installed(self):
        try:
            plugins = plugin_loader.loaded_plugins()
        except Exception as e:
            self._installed_cache = []
            self.installed_list.clear()
            item = QListWidgetItem(self.tr("(error listing plugins: {0})").format(e))
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
            self.installed_list.addItem(item)
            self.uninstall_btn.setEnabled(False)
            return
        # Alphabetical by label, then id
        self._installed_cache = sorted(
            [m for m in plugins if isinstance(m, dict)],
            key=lambda m: (
                (m.get("label") or m.get("id") or "").lower(),
                (m.get("id") or "").lower(),
            ),
        )
        self._rebuild_installed_list()

    def _rebuild_installed_list(self):
        self.installed_list.clear()
        cat = self._filter_category_value(self.installed_category)
        filtered = self._installed_cache
        if cat is not None:
            filtered = [
                m for m in self._installed_cache
                if self._category_key(m.get("category")) == cat
            ]
        if not filtered:
            if not self._installed_cache:
                msg = self.tr("(none installed yet)")
            else:
                msg = self.tr("(none in this category)")
            item = QListWidgetItem(msg)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
            self.installed_list.addItem(item)
            self.uninstall_btn.setEnabled(False)
            return
        self.uninstall_btn.setEnabled(True)
        for meta in filtered:
            pid = meta.get("id") or ""
            label = "%s  (%s)  -  %s" % (
                meta.get("label", pid),
                meta.get("category", "?"),
                pid,
            )
            if meta.get("version"):
                label += "  v%s" % meta["version"]
            item = QListWidgetItem(label)
            item.setFlags(
                Qt.ItemFlag.ItemIsEnabled
                | Qt.ItemFlag.ItemIsSelectable
                | Qt.ItemFlag.ItemIsUserCheckable
            )
            item.setCheckState(Qt.CheckState.Unchecked)
            item.setData(Qt.ItemDataRole.UserRole, pid)
            tip = meta.get("description") or ""
            if meta.get("source"):
                tip = (tip + " | " if tip else "") + (self.tr("Source: {0}").format(meta["source"]))
            if tip:
                item.setToolTip(tip)
            self.installed_list.addItem(item)

    def _uninstall_selected(self):
        ids = []
        for i in range(self.installed_list.count()):
            item = self.installed_list.item(i)
            pid = item.data(Qt.ItemDataRole.UserRole)
            if not pid:
                continue
            if item.checkState() == Qt.CheckState.Checked or item.isSelected():
                ids.append(pid)
        seen = set()
        ids = [x for x in ids if not (x in seen or seen.add(x))]
        if not ids:
            QMessageBox.information(
                self,
                self.tr("Plugins"),
                self.tr("Select or check one or more installed plugins, then click Uninstall."),
            )
            return
        try:
            removed, errors = plugin_loader.uninstall_plugins(ids)
        except Exception as e:
            QMessageBox.warning(self, self.tr("Plugins"), self.tr("Uninstall failed: {0}").format(e))
            return
        msg = self.tr("Uninstalled: {0}").format(", ".join(removed)) if removed else self.tr("Nothing uninstalled.")
        if errors:
            msg += self.tr(" | Errors: {0}").format(" ; ".join(errors))
        QMessageBox.information(self, self.tr("Plugins"), msg)
        try:
            self._refresh_installed()
        except Exception:
            pass
        try:
            loaded = plugin_loader.loaded_plugin_ids()
            for i in range(self.list_widget.count()):
                item = self.list_widget.item(i)
                plugin = item.data(Qt.ItemDataRole.UserRole)
                if plugin is None:
                    continue
                pid = getattr(plugin, "id", None)
                if pid and pid not in loaded:
                    item.setFlags(
                        Qt.ItemFlag.ItemIsEnabled
                        | Qt.ItemFlag.ItemIsSelectable
                        | Qt.ItemFlag.ItemIsUserCheckable
                    )
                    item.setCheckState(Qt.CheckState.Checked)
                    item.setText("%s  (%s)" % (plugin.label, plugin.category))
        except Exception:
            pass

    def _fetch(self):
        self.list_widget.clear()
        self.load_btn.setEnabled(False)
        self._fetch_cache = []
        try:
            self._manifest = plugin_loader.fetch_manifest(self.url_edit.text().strip())
        except Exception as e:
            QMessageBox.warning(self, self.tr("Couldn't fetch plugins"), str(e))
            return
        plugins = getattr(self._manifest, "plugins", None) or []
        if not plugins:
            self.list_widget.addItem(self.tr("(manifest has no plugins listed yet)"))
            return
        # Alphabetical by label, then id
        self._fetch_cache = sorted(
            list(plugins),
            key=lambda p: (
                (getattr(p, "label", None) or getattr(p, "id", "") or "").lower(),
                (getattr(p, "id", "") or "").lower(),
            ),
        )
        self._rebuild_fetch_list()

    def _rebuild_fetch_list(self):
        self.list_widget.clear()
        if not self._fetch_cache:
            if self._manifest is not None:
                self.list_widget.addItem(self.tr("(manifest has no plugins listed yet)"))
            self.load_btn.setEnabled(False)
            return
        try:
            loaded = plugin_loader.loaded_plugin_ids()
        except Exception:
            loaded = set()
        cat = self._filter_category_value(self.fetch_category)
        shown = 0
        for plugin in self._fetch_cache:
            try:
                pcat = self._category_key(getattr(plugin, "category", ""))
                if cat is not None and pcat != cat:
                    continue
                already = getattr(plugin, "id", None) in loaded
                label = "%s  (%s)" % (plugin.label, plugin.category)
                if already:
                    label += self.tr("  - already installed")
                item = QListWidgetItem(label)
                flags = (
                    Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsSelectable
                    | Qt.ItemFlag.ItemIsUserCheckable
                )
                if already:
                    flags = Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable
                item.setFlags(flags)
                item.setCheckState(
                    Qt.CheckState.Unchecked if already else Qt.CheckState.Checked
                )
                item.setData(Qt.ItemDataRole.UserRole, plugin)
                desc = getattr(plugin, "description", None)
                if desc:
                    item.setToolTip(desc)
                self.list_widget.addItem(item)
                shown += 1
            except Exception:
                continue
        if shown == 0:
            self.list_widget.addItem(self.tr("(none in this category)"))
            self.load_btn.setEnabled(False)
        else:
            self.load_btn.setEnabled(True)

    def _load_checked(self):
        loaded, errors = [], []
        loaded_nodes = []
        for i in range(self.list_widget.count()):
            item = self.list_widget.item(i)
            plugin = item.data(Qt.ItemDataRole.UserRole)
            if plugin is None or item.checkState() != Qt.CheckState.Checked:
                continue
            try:
                plugin_loader.register_plugin(plugin)
                loaded.append(getattr(plugin, "label", getattr(plugin, "id", "?")))
                loaded_nodes.append(plugin)
            except Exception as e:
                errors.append(str(e))
        if loaded_nodes:
            try:
                src = ""
                if self._manifest is not None:
                    src = getattr(self._manifest, "source", "") or ""
                plugin_loader.persist_plugins(
                    loaded_nodes,
                    source=src or "plugins-dialog",
                )
                try:
                    ids = [getattr(p, "id", None) for p in loaded_nodes]
                    ids = [i for i in ids if i]
                    if ids and hasattr(plugin_loader, "clear_uninstalled"):
                        plugin_loader.clear_uninstalled(ids)
                except Exception:
                    pass
            except OSError as e:
                errors.append(self.tr("Could not save plugins for next launch: {0}").format(e))
        msg = self.tr("Installed: {0}").format(", ".join(loaded)) if loaded else self.tr("Nothing installed.")
        if errors:
            msg += self.tr(" | Errors: {0}").format(" ; ".join(errors))
        QMessageBox.information(self, self.tr("Plugins"), msg)
        try:
            self._refresh_installed()
        except Exception:
            pass
        if loaded:
            try:
                self._rebuild_fetch_list()
            except Exception:
                pass


class GettingStartedDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Getting Started"))
        self.resize(640, 560)
        layout = QVBoxLayout(self)

        heading = QLabel(self.tr("Getting Started with Conky Studio"))
        heading.setProperty("role", "heading")
        layout.addWidget(heading)

        body = QPlainTextEdit()
        body.setReadOnly(True)
        body.setPlainText(self.tr(_GETTING_STARTED_TEXT))
        layout.addWidget(body, 1)

        close = QPushButton(self.tr("Close"))
        close.setObjectName("primary")
        close.clicked.connect(self.accept)
        layout.addWidget(close)


class SupportDialog(QDialog):
    """Always available from Help → Support — not one-shot."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Support"))
        self.resize(480, 280)
        layout = QVBoxLayout(self)

        heading = QLabel(self.tr("Support & guides"))
        heading.setProperty("role", "heading")
        layout.addWidget(heading)

        body = QLabel(
            self.tr("Get help, share HUDs, and watch video guides from the developer.\n\n"
            "These links stay available anytime under Help → Support.")
        )
        body.setWordWrap(True)
        layout.addWidget(body)

        discord_btn = QPushButton(self.tr("Open Discord"))
        discord_btn.setObjectName("primary")
        discord_btn.clicked.connect(lambda: self._open(SUPPORT_DISCORD_URL))
        layout.addWidget(discord_btn)

        yt_btn = QPushButton(self.tr("Open YouTube (@BobbyComet)"))
        yt_btn.clicked.connect(lambda: self._open(SUPPORT_YOUTUBE_URL))
        layout.addWidget(yt_btn)

        layout.addStretch(1)
        close = QPushButton(self.tr("Close"))
        close.clicked.connect(self.accept)
        layout.addWidget(close)

    def _open(self, url: str):
        from PyQt6.QtGui import QDesktopServices
        from PyQt6.QtCore import QUrl
        QDesktopServices.openUrl(QUrl(url))


class UpdateAvailableDialog(QDialog):
    """Shown when a newer release exists on GitHub -- reachable both from
    the silent startup check (only when there's actually something new)
    and from Help -> Check for Updates... ."""

    def __init__(self, result: "update_checker.UpdateCheckResult", parent=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Update Available"))
        self.resize(460, 220)
        self._download_url = result.download_url
        layout = QVBoxLayout(self)

        heading = QLabel(self.tr("A new version of Conky Studio is available"))
        heading.setProperty("role", "heading")
        heading.setWordWrap(True)
        layout.addWidget(heading)

        body = QLabel(
            self.tr("You have v{0}. "
            "v{1} is now available.\n\n"
            "Go to GitHub to get the new release, or if it is installed, use "
            "Griffin Updater to update to the new version.").format(result.current_version, result.latest_version or '?')
        )
        body.setWordWrap(True)
        layout.addWidget(body)

        layout.addStretch(1)

        github_btn = QPushButton(self.tr("Open GitHub Release"))
        github_btn.setObjectName("primary")
        github_btn.clicked.connect(self._open_github)
        layout.addWidget(github_btn)

        close = QPushButton(self.tr("Close"))
        close.clicked.connect(self.accept)
        layout.addWidget(close)

    def _open_github(self):
        from PyQt6.QtGui import QDesktopServices
        from PyQt6.QtCore import QUrl
        QDesktopServices.openUrl(QUrl(self._download_url))


_GETTING_STARTED_TEXT = QT_TRANSLATE_NOOP("GettingStartedDialog", """Welcome to Conky Studio! You can build a live desktop HUD without writing a full theme by hand.


What You’re Building

Conky Studio lets you design a HUD using a visual node graph.
When you Build or use Live Preview, your design is turned into real Conky files (config, Lua, scripts) — the same files people used to write manually.

No mockups. No shortcuts. What you build is what runs.


The 3 Core Ideas

1. Sources — your data

These are values pulled from your system:

    * CPU %, GPU, RAM
    * Network speed
    * Weather
    * Custom scripts

Think of these as the *sensors* of your HUD.


2. Logic — optional processing

Use logic when raw values need adjustment:

    * Smooth jumpy values
    * Convert units (°F → °C)
    * Set thresholds (e.g. “above 80%”)
    * Build multi-step behaviors

If the number isn’t exactly what you want, Logic fixes it.


3. Visuals — what you see

These are what appear on screen:

    * Rings, bars, graphs
    * Text and icons
    * Effects (glow, pulse, radar, etc.)
    * Custom Lua for advanced drawing

This is your actual HUD.


How Nodes Connect

    * Each node is a box with input/output sockets
    * Drag from one socket to another to connect them
    * Data flows like this:

  Source → (optional Logic) → Visual

Examples:

CPU %       → Smooth → Ring
Weather °F  → Convert → Text

If nothing is connected, the value in the property panel is used instead.


Build Your First HUD (30–60 seconds)

    1. Go to the Studio tab
    2. Add a Source (e.g. CPU %)
    3. Add a Visual (e.g. Ring or Bar)
    4. Connect the Source to the Visual
    5. Move and style it using position, size, and color
    6. Click Start in Studio to preview then Build & Install

Alternatively, you can create a starter HUD by using the New HUD feature.

IMPORTANT NOTE: Change the name of the HUD before you build it out!
    * Keeping the name the same will make the manager think this is not a finished HUD.
    * If you launch it without the name change, you will have a blank screen.

That’s it; you’ve made a working widget.


Tabs Overview

    * Manager — Start/stop installed themes (`~/.config/conky/`)
    * Studio — Build and edit your HUD
    * Store — Community themes and assets (when available)


Important Note (Theme Launching)

If a theme appears in Manager but won’t start:

    * It must have a start.sh file
    * Use Import Custom to fix it
    * Then edit anything missing in Studio


Useful Menu Items

    * Project → New/Open/Save
    * Project → Build & Install — exports and adds to Manager
    * Project → Import Custom — imports Lua/sh/conf files as nodes
    * Tools → Plugins — install extra node packs (only trust known sources)
    * Tools → Hardware & Session — check system compatibility
    * Help → Getting Started: this guide


Images and Icons

    * Image/Icon nodes load files (PNG, etc.)
    * Can rotate or change based on triggers
    * Place assets in the theme’s `images/` folder when building

NOTE:

    * Imported themes using Custom Lua draw their own visuals
    * Image/Icon nodes do not control those automatically
    * Weather icons are drawn via Cairo, just move and resize them


If Something Looks Empty

    * Make sure Conky is installed and working
    * Ensure Build/Preview completed successfully
    * Scripts (weather, sensors) may need a moment to cache data
    * Check Tools → Hardware & Session for issues


Final Tip

You don’t need to learn everything at once.

Start with:
→ one Source
→ one Visual

Get that working, then expand.

That’s how you build everything.
""")


class HardwareDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Hardware & Session"))
        self.resize(560, 420)
        layout = QVBoxLayout(self)
        heading = QLabel(self.tr("Hardware & Session Report"))
        heading.setProperty("role", "heading")
        layout.addWidget(heading)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        layout.addWidget(self.text, 1)
        close = QPushButton(self.tr("Close"))
        close.clicked.connect(self.accept)
        layout.addWidget(close)
        self._run()

    def _run(self):
        # Structured session + hardware report (detection, severity, guidance).
        self.text.setPlainText(discovery.format_hardware_report())


def _safe_filename(name: str) -> str:
    """Turn a HUD name into a filesystem-safe filename stem (no extension).

    Strips characters that are illegal or awkward in filenames (path
    separators, quotes, etc.), collapses whitespace, and falls back to
    "hud" if nothing usable is left -- e.g. a name that's empty or is
    made up entirely of stripped characters.
    """
    cleaned = re.sub(r'[\\/:*?"<>|]+', "", name or "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned or "hud"


class SaveProjectDialog(QDialog):
    """Shown on every Save Project.

    Lets the user edit manifest fields, attach font files when custom
    families are used, and choose the .cstudio destination. Skip writes a
    generic manifest and still packs imported images + project.json.
    """

    # result_mode: "save" | "skip" | None (cancel)
    def __init__(self, project: Project, suggested_path: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Save Project"))
        self.setMinimumWidth(520)
        self.project = project
        self.result_mode: str | None = None
        self.font_files: list[str] = []
        self._suggested = suggested_path or (
            _safe_filename(project.name or "Untitled HUD") + ".cstudio"
        )

        root = QVBoxLayout(self)

        intro = QLabel(
            self.tr("Every save creates a portable .cstudio package (project graph + "
            "imported images + manifest). Fill in the package info below, or "
            "click Skip for a generic manifest.")
        )
        intro.setWordWrap(True)
        intro.setProperty("role", "caption")
        root.addWidget(intro)

        # ---- Manifest fields ----------------------------------------------
        manifest_box = QGroupBox(self.tr("Package manifest (manifest.json)"))
        form = QFormLayout(manifest_box)

        self.name_edit = QLineEdit(project.name or "Untitled HUD")
        self.author_edit = QLineEdit(project.author or "")
        self.description_edit = QPlainTextEdit()
        self.description_edit.setPlainText(project.description or "")
        self.description_edit.setMaximumHeight(80)
        self.notes_edit = QPlainTextEdit()
        self.notes_edit.setPlaceholderText(
            self.tr("Optional notes for anyone who opens this package…")
        )
        self.notes_edit.setMaximumHeight(70)

        form.addRow(self.tr("Name"), self.name_edit)
        form.addRow(self.tr("Author"), self.author_edit)
        form.addRow(self.tr("Description"), self.description_edit)
        form.addRow(self.tr("Notes"), self.notes_edit)
        root.addWidget(manifest_box)

        # ---- Fonts --------------------------------------------------------
        font_box = QGroupBox(self.tr("Fonts"))
        font_layout = QVBoxLayout(font_box)
        uncommon = project.collect_uncommon_font_families()
        all_families = project.collect_font_families()
        if uncommon:
            font_layout.addWidget(QLabel(
                self.tr("This HUD uses custom font families that may be missing on "
                "other machines:")
            ))
            fam_label = QLabel("• " + "\n• ".join(uncommon))
            fam_label.setWordWrap(True)
            font_layout.addWidget(fam_label)
        elif all_families:
            font_layout.addWidget(QLabel(
                self.tr("Fonts used: {0} (common system families — no files required).").format(", ".join(all_families))
            ))
        else:
            font_layout.addWidget(QLabel(self.tr("No font families set on nodes.")))

        self.font_list = QListWidget()
        self.font_list.setMinimumHeight(60)
        font_layout.addWidget(self.font_list)

        font_btn_row = QHBoxLayout()
        add_font_btn = QPushButton(self.tr("Add font files…"))
        add_font_btn.setToolTip(self.tr("Choose .ttf / .otf files to embed in the package"))
        add_font_btn.clicked.connect(self._add_fonts)
        remove_font_btn = QPushButton(self.tr("Remove selected"))
        remove_font_btn.clicked.connect(self._remove_selected_fonts)
        font_btn_row.addWidget(add_font_btn)
        font_btn_row.addWidget(remove_font_btn)
        font_btn_row.addStretch(1)
        font_layout.addLayout(font_btn_row)
        root.addWidget(font_box)

        # ---- Destination --------------------------------------------------
        dest_box = QGroupBox(self.tr("Save location"))
        dest_layout = QHBoxLayout(dest_box)
        self.path_edit = QLineEdit(self._suggested)
        browse_btn = QPushButton(self.tr("Browse…"))
        browse_btn.clicked.connect(self._browse_dest)
        dest_layout.addWidget(self.path_edit, 1)
        dest_layout.addWidget(browse_btn)
        root.addWidget(dest_box)

        # ---- Buttons: Save | Skip | Cancel --------------------------------
        buttons = QDialogButtonBox()
        self.save_btn = buttons.addButton(self.tr("Save package"), QDialogButtonBox.ButtonRole.AcceptRole)
        self.skip_btn = buttons.addButton(self.tr("Skip"), QDialogButtonBox.ButtonRole.ActionRole)
        self.cancel_btn = buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        self.skip_btn.setToolTip(
            self.tr("Use a generic manifest.json; still saves project.json and imported images.")
        )
        self.save_btn.clicked.connect(self._on_save)
        self.skip_btn.clicked.connect(self._on_skip)
        self.cancel_btn.clicked.connect(self.reject)
        root.addWidget(buttons)

    def _add_fonts(self):
        # Non-native dialog so we can show hidden dirs like ~/.fonts.
        start_dir = ""
        for candidate in (
            os.path.expanduser("~/.fonts"),
            os.path.expanduser("~/.local/share/fonts"),
            os.path.expanduser("~"),
        ):
            if os.path.isdir(candidate):
                start_dir = candidate
                break

        dialog = QFileDialog(self, self.tr("Choose font files to include in the package"), start_dir)
        dialog.setFileMode(QFileDialog.FileMode.ExistingFiles)
        dialog.setNameFilters([
            self.tr("Fonts (*.ttf *.otf *.ttc *.woff *.woff2)"),
            self.tr("All files (*)"),
        ])
        # Native GTK/KDE dialogs often hide dotfolders; Qt dialog can show them.
        dialog.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        dialog.setFilter(
            QDir.Filter.AllEntries
            | QDir.Filter.NoDotAndDotDot
            | QDir.Filter.AllDirs
            | QDir.Filter.Files
            | QDir.Filter.Hidden
        )
        if not dialog.exec():
            return
        for p in dialog.selectedFiles() or []:
            if p and p not in self.font_files:
                self.font_files.append(p)
                self.font_list.addItem(p)

    def _remove_selected_fonts(self):
        for item in self.font_list.selectedItems():
            path = item.text()
            if path in self.font_files:
                self.font_files.remove(path)
            row = self.font_list.row(item)
            self.font_list.takeItem(row)

    def _browse_dest(self):
        path, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("Save Conky Studio project"),
            self.path_edit.text() or self._suggested,
            self.tr("Conky Studio project (*.cstudio);;Legacy project JSON (*.json)"),
        )
        if path:
            if not path.lower().endswith((".cstudio", ".json")):
                path = path + ".cstudio"
            self.path_edit.setText(path)

    def _resolved_path(self) -> str:
        path = (self.path_edit.text() or "").strip()
        if not path:
            path = self._suggested
        if not path.lower().endswith((".cstudio", ".json")):
            path = path + ".cstudio"
        return path

    def manifest_extra(self) -> dict:
        return {
            "name": self.name_edit.text().strip() or "Untitled HUD",
            "author": self.author_edit.text().strip(),
            "description": self.description_edit.toPlainText().strip(),
            "notes": self.notes_edit.toPlainText().strip(),
        }

    def _on_save(self):
        if not self._resolved_path():
            QMessageBox.warning(self, self.tr("Save Project"), self.tr("Choose where to save the package."))
            return
        self.result_mode = "save"
        self.accept()

    def _on_skip(self):
        # Generic manifest; still need a destination.
        if not self._resolved_path():
            QMessageBox.warning(self, self.tr("Save Project"), self.tr("Choose where to save the package."))
            return
        self.result_mode = "skip"
        self.accept()

    def destination_path(self) -> str:
        return self._resolved_path()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(self.tr("Conky Studio v{0}").format(update_checker.APP_VERSION))

        # Low floor so vertical resize always works. Child docks used to
        # inflate minimumSizeHint so the resize cursor appeared but height
        # would not shrink.
        self.setMinimumSize(640, 360)
        self._geometry_applied = False
        self._apply_initial_geometry()

        self.current_project_path: str | None = None
        # True after any canvas/property/window edit since last successful save
        # or project load. Used by closeEvent to offer Save now.
        self._project_dirty: bool = False

        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)

        self.manager_tab = ManagerTab()
        self.studio_tab = StudioTab()
        self.store_tab = StoreTab()
        self.tabs.addTab(self.manager_tab, self.tr("Manager"))
        self.tabs.addTab(self.studio_tab, self.tr("Studio"))
        self.tabs.addTab(self.store_tab, self.tr("Store"))

        self.studio_tab.project_changed.connect(self._on_project_edited)
        self.manager_tab.edit_requested.connect(self._edit_theme)
        # ocs:// links clicked in the browser while Studio is already open.
        self._ocs_server = OcsLocalServer(self.install_ocs_url)
        self._ocs_server.start()

        # Tours are reusable — Help menu can start them any time
        self._studio_tour = StudioTour(self, self.studio_tab, parent=self)
        self._guided_tour = GuidedTour(self, parent=self)

        self._build_menu()
        self._build_toolbar()
        # Re-register plugins persisted under ~/.config/conky-studio/plugins/
        try:
            # Only restore plugins the user installed (local packs). Remote
            # catalogue is fetched on demand via Tools → Plugins.
            plugin_loader.load_all(include_remote=False)
            self.studio_tab.palette._refresh()
        except Exception:
            pass
        self.statusBar().showMessage(self.tr("Ready"))

        # Silent -- only ever speaks up (via UpdateAvailableDialog) if a
        # newer release actually exists. Kept off the UI thread so a
        # slow/unreachable network never delays showing the window.
        self._update_worker: update_checker.UpdateCheckWorker | None = None
        self._check_for_updates(manual=False)

        # One-time heads-up if packages are missing (never installs anything by itself).
        QTimer.singleShot(1500, self._maybe_show_deps_popup)

    def _maybe_show_deps_popup(self) -> None:
        if os.environ.get("CONKY_STUDIO_NO_DEPS_POPUP"):
            return
        # The check runs subprocesses (conky --version), so keep it off the UI thread.
        self._deps_worker = DepsCheckWorker(self)
        self._deps_worker.done.connect(self._handle_deps_report)
        self._deps_worker.start()

    def _handle_deps_report(self, report) -> None:
        if report is None or not report.missing or app_settings.get_bool("deps/suppress_popup"):
            return                                  # detection must never get in the way
        # Missing *required* packages are shown every launch until fixed or silenced;
        # optional-only gaps are mentioned once per distinct set, so they never nag.
        if not report.missing_required and app_settings.get_str("deps/last_prompted") == report.signature:
            return
        app_settings.set_str("deps/last_prompted", report.signature)
        dlg = DependenciesDialog(report, popup=True, parent=self)
        dlg.exec()
        if dlg.dont_ask_again:
            app_settings.set_bool("deps/suppress_popup", True)
            self.statusBar().showMessage(self.tr("OK \u2014 you can always find the commands under Tools \u2192 Missing packages."), 8000)

    def _apply_initial_geometry(self) -> None:
        """Size and center the window inside the available desktop area.

        Prefer a shorter default height so the title bar stays on-screen on
        common laptop displays. Never exceed ~75% of available height.
        """
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            avail: QRect = screen.availableGeometry()
        else:
            avail = QRect(0, 0, 1280, 720)

        margin = 64
        max_w = max(640, avail.width() - margin)
        max_h = max(360, avail.height() - margin)
        # Width can stay generous; height stays deliberately modest.
        w = min(1100, max_w)
        h = min(800, max_h, int(avail.height() * 0.95))
        w = min(w, avail.width())
        h = min(h, avail.height())
        h = max(h, 360)
        x = avail.x() + max(0, (avail.width() - w) // 2)
        y = avail.y() + max(0, (avail.height() - h) // 2)
        self.setGeometry(x, y, w, h)

    def minimumSizeHint(self):
        from PyQt6.QtCore import QSize
        # Override Qt's aggregated child hint so palette/dock content cannot
        # force a multi-hundred-pixel vertical floor.
        return QSize(640, 360)

    def showEvent(self, event):
        super().showEvent(event)
        # Re-apply once screens are fully known (AppImage / multi-monitor).
        if not self._geometry_applied:
            self._geometry_applied = True
            self._apply_initial_geometry()

    def _build_toolbar(self):
        toolbar = self.addToolBar(self.tr("Main"))
        toolbar.setMovable(False)
        toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)

        import_btn = QPushButton(self.tr("Import Custom Files"))
        import_btn.setToolTip(
            self.tr("Pick Lua / shell script / .conf / conkyrc files and import them as nodes.")
        )
        import_btn.clicked.connect(self._import_custom_files)
        toolbar.addWidget(import_btn)

    def _build_menu(self):
        file_menu = self.menuBar().addMenu(self.tr("&Project"))

        new_action = QAction(self.tr("New HUD\u2026"), self)
        new_action.triggered.connect(self._new_project_wizard)
        file_menu.addAction(new_action)

        blank_action = QAction(self.tr("New Blank HUD"), self)
        blank_action.triggered.connect(self._new_project)
        file_menu.addAction(blank_action)

        open_action = QAction(self.tr("Open Project\u2026"), self)
        open_action.triggered.connect(self._open_project)
        file_menu.addAction(open_action)

        import_cstudio_action = QAction(self.tr("Import .cstudio Project\u2026"), self)
        import_cstudio_action.setToolTip(
            self.tr("Import a shared .cstudio (or .zip) package: unpack it, "
            "save a local .cstudio copy, and open it in Studio.")
        )
        import_cstudio_action.triggered.connect(self._import_cstudio_project)
        file_menu.addAction(import_cstudio_action)

        save_action = QAction(self.tr("Save Project\u2026"), self)
        save_action.triggered.connect(self._save_project)
        file_menu.addAction(save_action)

        file_menu.addSeparator()

        build_action = QAction(self.tr("Build to Folder\u2026"), self)
        build_action.triggered.connect(self._build_to_folder)
        file_menu.addAction(build_action)

        install_action = QAction(self.tr("Build && Install to Manager"), self)
        install_action.triggered.connect(self._build_and_install)
        file_menu.addAction(install_action)

        preview_action = QAction(self.tr("Render preview.png When Building"), self)
        preview_action.setCheckable(True)
        preview_action.setChecked(app_settings.get_bool(PREVIEW_SETTING))
        preview_action.setToolTip(
            self.tr("Draws the thumbnail by running the built theme (its Conky config, Lua "
            "and scripts) on a hidden X server. It runs only inside a bubblewrap sandbox: "
            "no network, an empty home folder, the system read-only. Without bwrap "
            "nothing is run. Off by default.")
        )
        preview_action.toggled.connect(lambda on: app_settings.set_bool(PREVIEW_SETTING, on))
        file_menu.addAction(preview_action)
        file_menu.setToolTipsVisible(True)

        self._include_project_action = QAction(self.tr("Include the editable project"), self)
        self._include_project_action.setToolTip(
            self.tr("Also save the project as project.cstudio in the theme folder, "
            "so the theme can be opened in Studio again.")
        )
        self._include_project_action.setCheckable(True)
        self._include_project_action.setChecked(app_settings.get_bool("build/include_project"))
        self._include_project_action.toggled.connect(
            lambda on: app_settings.set_bool("build/include_project", on)
        )
        file_menu.addAction(self._include_project_action)

        file_menu.addSeparator()

        import_action = QAction(self.tr("Import Custom Files\u2026"), self)
        import_action.triggered.connect(self._import_custom_files)
        file_menu.addAction(import_action)
        self._import_custom_files_action = import_action

        tools_menu = self.menuBar().addMenu(self.tr("&Tools"))
        hw_action = QAction(self.tr("Hardware && Session\u2026"), self)
        hw_action.triggered.connect(lambda: HardwareDialog(self).exec())
        tools_menu.addAction(hw_action)

        deps_action = QAction(self.tr("Missing packages\u2026"), self)
        deps_action.setToolTip(self.tr("Check which packages Conky Studio needs on this distro and get the install commands."))
        deps_action.triggered.connect(lambda: DependenciesDialog(parent=self).exec())
        tools_menu.addAction(deps_action)

        font_action = QAction(self.tr("Install Font\u2026"), self)
        font_action.triggered.connect(self._install_font)
        tools_menu.addAction(font_action)

        plugins_action = QAction(self.tr("Plugins\u2026"), self)
        plugins_action.triggered.connect(self._open_plugins_dialog)
        tools_menu.addAction(plugins_action)

        plugin_create_action = QAction(self.tr("Plugin Creation\u2026"), self)
        plugin_create_action.setToolTip(
            self.tr("Author a logic / visual / source / canvas_ext plugin from the "
            "custom-node model: validate schema, export JSON, or install locally.")
        )
        plugin_create_action.triggered.connect(self._open_plugin_creator)
        tools_menu.addAction(plugin_create_action)

        help_menu = self.menuBar().addMenu(self.tr("&Help"))
        start_action = QAction(self.tr("Getting Started…"), self)
        start_action.triggered.connect(self._open_getting_started)
        help_menu.addAction(start_action)

        full_tour_action = QAction(self.tr("Take the Full Tour…"), self)
        full_tour_action.setToolTip(
            self.tr("Theme Wizard (Minimal + Showcase) → Studio (nodes, sensors, naming) → "
            "Manager → Store. Recommended first run.")
        )
        full_tour_action.triggered.connect(self._open_full_tour)
        help_menu.addAction(full_tour_action)

        tour_action = QAction(self.tr("Learn Studio…"), self)
        tour_action.setToolTip(self.tr("Interactive guided tour of the Studio tab only (can be run anytime)"))
        tour_action.triggered.connect(self._open_studio_tour)
        help_menu.addAction(tour_action)

        wizard_tour_action = QAction(self.tr("Learn Theme Wizard…"), self)
        wizard_tour_action.setToolTip(
            self.tr("Opens Theme Wizard already mid-tour, walking through category, resolution, "
            "panels, extras, and complexity (can be run anytime)")
        )
        wizard_tour_action.triggered.connect(self._open_theme_wizard_tour)
        help_menu.addAction(wizard_tour_action)

        support_action = QAction(self.tr("Support…"), self)
        support_action.setToolTip(self.tr("Discord and YouTube links — always available"))
        support_action.triggered.connect(self._open_support)
        help_menu.addAction(support_action)

        wiki_action = QAction(self.tr("Wiki…"), self)
        wiki_action.setToolTip(self.tr("Open the Conky Studio GitHub wiki in your browser"))
        wiki_action.triggered.connect(self._open_wiki)
        help_menu.addAction(wiki_action)

        help_menu.addSeparator()
        update_action = QAction(self.tr("Check for Updates…"), self)
        update_action.triggered.connect(lambda: self._check_for_updates(manual=True))
        help_menu.addAction(update_action)

    def _open_plugins_dialog(self):
        try:
            dialog = PluginsDialog(self)
            dialog.exec()
        except Exception as e:
            QMessageBox.warning(
                self, self.tr("Plugins"), self.tr("Could not open Plugins dialog: {0}").format(e)
            )
            return
        try:
            self.studio_tab.palette._refresh()
        except Exception:
            pass

    def _open_plugin_creator(self):
        try:
            from conkystudio.ui.plugin_creator import PluginCreatorDialog

            # Optional seed from currently selected Custom Lua / Custom Script
            seed = None
            node = None
            try:
                nid = getattr(self.studio_tab.property_panel, "node_id", "") or ""
                if nid:
                    node = self.studio_tab.project.node(nid)
                if node is not None:
                    ntype = getattr(node, "type", "")
                    props = getattr(node, "props", {}) or {}
                    if ntype == "visual.custom_lua":
                        seed = str(props.get("code") or "")
                    elif ntype == "source.custom_script":
                        seed = str(props.get("script_body") or "")
            except Exception:
                seed = None
                node = None

            dialog = PluginCreatorDialog(self, seed_from_custom_lua=seed)
            if seed and node is not None:
                ntype = getattr(node, "type", "")
                if ntype == "source.custom_script":
                    dialog.category_combo.setCurrentText("source")
                else:
                    dialog.category_combo.setCurrentText("visual")
                dialog._on_category_changed()
                dialog.body_edit.setPlainText(seed)

            dialog.exec()
            if getattr(dialog, "exported_path", None):
                self.statusBar().showMessage(self.tr("Plugin: {0}").format(dialog.exported_path))
            try:
                self.studio_tab.palette._refresh()
            except Exception:
                pass
        except Exception as e:
            QMessageBox.warning(
                self, self.tr("Plugin Creation"), self.tr("Could not open Plugin Creation: {0}").format(e)
            )

    def _open_getting_started(self):
        GettingStartedDialog(self).exec()

    def _open_full_tour(self):
        """Theme Wizard → Studio → Manager → Store. Safe to re-run anytime."""
        try:
            self._guided_tour.stop()
        except Exception:
            pass
        self._guided_tour.start()
        self.statusBar().showMessage(
            self.tr("Full tour — Wizard → Studio → Manager → Store (Help → Take the Full Tour to run again)")
        )

    def _open_studio_tour(self):
        """Always available — no one-shot flag; safe to run repeatedly."""
        self.tabs.setCurrentWidget(self.studio_tab)
        self._studio_tour.start()
        self.statusBar().showMessage(self.tr("Learn Studio tour — Help → Learn Studio to run again anytime"))

    def _open_theme_wizard_tour(self):
        """Opens a fresh Theme Wizard dialog and starts its tour immediately,
        instead of making the person open the wizard and click its own
        'Take the tour' button (which is gated behind picking a category —
        see ThemeWizardDialog._on_category_chosen). The dialog is otherwise
        the normal New HUD flow: Create still builds and loads a project the
        same way _new_project_wizard does."""
        if not self._confirm_unsaved_before_new():
            return
        dialog = ThemeWizardDialog(self)
        # start_tour() measures widget geometry, so it needs the dialog to
        # have actually laid out and painted first — deferred the same way
        # ThemeWizardTour.start() itself defers its first step. The timer
        # still fires once exec()'s nested event loop below starts spinning.
        QTimer.singleShot(50, dialog.start_tour)
        if dialog.exec() and dialog.result_project is not None:
            self.studio_tab.load_project(dialog.result_project)
            self.current_project_path = None
            self._mark_project_clean()
            self.tabs.setCurrentWidget(self.studio_tab)
            self.statusBar().showMessage(self.tr("Created {0}").format(dialog.result_project.name))

    def _open_support(self):
        SupportDialog(self).exec()

    def _open_wiki(self):
        from PyQt6.QtGui import QDesktopServices
        from PyQt6.QtCore import QUrl
        QDesktopServices.openUrl(QUrl(WIKI_URL))

    def _check_for_updates(self, manual: bool):
        """manual=True (Help -> Check for Updates...) always reports a
        result, even "you're up to date" or a network error. manual=False
        (silent startup check) only ever shows anything when an update
        is actually available."""
        if self._update_worker is not None and self._update_worker.isRunning():
            if manual:
                self.statusBar().showMessage(self.tr("Already checking for updates…"))
            return
        if manual:
            self.statusBar().showMessage(self.tr("Checking for updates…"))
        worker = update_checker.UpdateCheckWorker(self)
        worker.finished_check.connect(lambda result: self._on_update_check_finished(result, manual))
        self._update_worker = worker
        worker.start()

    def _on_update_check_finished(self, result, manual: bool):
        if not result.checked_ok:
            self.statusBar().showMessage(self.tr("Ready"))
            if manual:
                QMessageBox.warning(
                    self, self.tr("Check for Updates"),
                    self.tr("Couldn't check for updates: {0}").format(result.error),
                )
            return

        if result.update_available:
            self.statusBar().showMessage(self.tr("Update available: v{0}").format(result.latest_version))
            UpdateAvailableDialog(result, self).exec()
            return

        self.statusBar().showMessage(self.tr("Ready"))
        if manual:
            QMessageBox.information(
                self, self.tr("Check for Updates"),
                self.tr("You're up to date (v{0}).").format(result.current_version),
            )

    # ------------------------------------------------------------------
    def _confirm_unsaved_before_new(self) -> bool:
        """If the current HUD has unsaved edits, ask before replacing it.

        Returns True when it is OK to create/load a new project.
        """
        if not self._project_dirty:
            return True
        box = QMessageBox(self)
        box.setWindowTitle(self.tr("Unsaved changes"))
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText(
            self.tr("You have changes that have not been saved yet.\n"
            "Create new project?")
        )
        save_btn = box.addButton(self.tr("Save now"), QMessageBox.ButtonRole.AcceptRole)
        create_btn = box.addButton(
            self.tr("Yes, create new project"), QMessageBox.ButtonRole.DestructiveRole
        )
        cancel_btn = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(save_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is cancel_btn:
            return False
        if clicked is save_btn:
            return self._save_project()
        # Yes, create new project — discard unsaved work
        return clicked is create_btn

    def _new_project(self):
        if not self._confirm_unsaved_before_new():
            return
        self.studio_tab.new_project()
        self.current_project_path = None
        self._mark_project_clean()
        self.tabs.setCurrentWidget(self.studio_tab)
        self.statusBar().showMessage(self.tr("New blank HUD created"))

    def _new_project_wizard(self):
        if not self._confirm_unsaved_before_new():
            return
        dialog = ThemeWizardDialog(self)
        if dialog.exec() and dialog.result_project is not None:
            self.studio_tab.load_project(dialog.result_project)
            self.current_project_path = None
            self._mark_project_clean()
            self.tabs.setCurrentWidget(self.studio_tab)
            self.statusBar().showMessage(self.tr("Created {0}").format(dialog.result_project.name))

    def _open_project(self):
        # Prefer .cstudio packages; legacy Hud.json / .json still openable.
        path, _ = QFileDialog.getOpenFileName(
            self,
            self.tr("Open Conky Studio project"),
            "",
            self.tr("Conky Studio project (*.cstudio);;Legacy project JSON (*.json);;All files (*)"),
        )
        if not path:
            return
        self.open_project_path(path)

    def open_project_path(self, path: str):
        """Open a .cstudio package or legacy .json project, as File > Open does."""
        try:
            project = Project.load(path)
        except (OSError, ValueError, KeyError, zipfile.BadZipFile) as e:
            QMessageBox.warning(self, self.tr("Couldn't open project"), str(e))
            return
        self.studio_tab.load_project(project)
        # Save on a legacy .json will re-prompt for .cstudio so projects
        # move to the portable format.
        self.current_project_path = path
        self._mark_project_clean()
        self.tabs.setCurrentWidget(self.studio_tab)
        kind = self.tr("package") if path.lower().endswith((".cstudio", ".zip")) else self.tr("legacy JSON")
        self.statusBar().showMessage(self.tr("Opened {0} ({1})").format(os.path.basename(path), kind))

    def _edit_theme(self, project_path: str):
        """Manager's Edit in Studio: open the theme's bundled project, if it has one."""
        if project_path:
            self.open_project_path(project_path)
        else:
            self.tabs.setCurrentWidget(self.studio_tab)

    def install_ocs_url(self, url: str):
        """Install a theme from an ocs:// link (OpenDesktop / Pling "Install" button)."""
        self.raise_()
        self.activateWindow()
        result = handle_ocs_url(url, parent=self)
        if result.success:
            self.manager_tab.refresh()
            self.tabs.setCurrentWidget(self.manager_tab)

    def _import_cstudio_project(self):
        """Import a shared .cstudio / .zip package: unpack, save a local
        .cstudio copy wherever the user chooses, and open it in Studio.
        """
        src, _ = QFileDialog.getOpenFileName(
            self,
            self.tr("Import .cstudio project"),
            "",
            self.tr("Conky Studio package (*.cstudio *.zip);;All files (*)"),
        )
        if not src:
            return

        try:
            if src.lower().endswith(".cstudio"):
                project = Project.load(src)
            elif zipfile.is_zipfile(src):
                project = Project.load_package_from_zip(src)
            else:
                QMessageBox.warning(
                    self,
                    self.tr("Import failed"),
                    self.tr("That file is not a .cstudio package or a zip archive."),
                )
                return
        except (OSError, ValueError, KeyError, zipfile.BadZipFile) as e:
            QMessageBox.warning(self, self.tr("Couldn't import package"), str(e))
            return

        default_name = _safe_filename(project.name or "Imported HUD") + ".cstudio"
        dest, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("Save imported project as"),
            default_name,
            self.tr("Conky Studio project (*.cstudio)"),
        )
        if not dest:
            return
        if not dest.lower().endswith(".cstudio"):
            dest = dest + ".cstudio"

        try:
            warnings = project.save_package(dest)
        except (OSError, ValueError) as e:
            QMessageBox.warning(self, self.tr("Couldn't save imported project"), str(e))
            return

        self.studio_tab.load_project(project)
        self.current_project_path = dest
        self._mark_project_clean()
        self.tabs.setCurrentWidget(self.studio_tab)
        msg = self.tr("Imported {0} → {1}").format(os.path.basename(src), os.path.basename(dest))
        if warnings:
            QMessageBox.warning(
                self,
                self.tr("Imported with warnings"),
                msg + "\n\n" + "\n".join(f"• {w}" for w in warnings[:12]),
            )
        self.statusBar().showMessage(msg)

    def _on_project_edited(self):
        self._project_dirty = True

    def _mark_project_clean(self):
        self._project_dirty = False

    def _save_project(self) -> bool:
        """Always show the Save Project form, then write a .cstudio package.

        Save package — user-edited manifest + optional font files + images.
        Skip — generic manifest.json; still packs project.json and images.
        Cancel — abort.

        Returns True if the project was saved successfully, False if the user
        cancelled or the write failed.
        """
        project = self.studio_tab.project
        suggested = self.current_project_path or ""
        if not suggested or not suggested.lower().endswith(".cstudio"):
            suggested = _safe_filename(project.name or "Untitled HUD") + ".cstudio"

        dialog = SaveProjectDialog(project, suggested_path=suggested, parent=self)
        if not dialog.exec() or not dialog.result_mode:
            return False

        path = dialog.destination_path()
        if path.lower().endswith(".json") and not path.lower().endswith(".cstudio"):
            # Legacy JSON escape hatch from Browse — no package form data.
            try:
                project.save_legacy_json(path)
            except OSError as e:
                QMessageBox.warning(self, self.tr("Couldn't save project"), str(e))
                return False
            self.current_project_path = path
            self._mark_project_clean()
            self.statusBar().showMessage(self.tr("Saved {0} (legacy JSON)").format(os.path.basename(path)))
            return True

        if not path.lower().endswith(".cstudio"):
            path = path + ".cstudio"

        generic = dialog.result_mode == "skip"
        extra_fonts = [] if generic else list(dialog.font_files or [])
        manifest_extra = None if generic else dialog.manifest_extra()

        # Apply identity fields to the in-memory project before pack (Save path).
        if not generic and manifest_extra:
            project.name = manifest_extra.get("name") or project.name
            project.author = manifest_extra.get("author") or ""
            project.description = manifest_extra.get("description") or ""

        try:
            warnings = project.save(
                path,
                extra_font_files=extra_fonts or None,
                manifest_extra=manifest_extra,
                generic_manifest=generic,
            )
        except (OSError, ValueError) as e:
            QMessageBox.warning(self, self.tr("Couldn't save project"), str(e))
            return False

        self.current_project_path = path
        self._mark_project_clean()
        kind = self.tr("generic manifest") if generic else self.tr("package")
        msg = self.tr("Saved {0} ({1})").format(os.path.basename(path), kind)
        if warnings:
            msg += self.tr(" — %n warning(s)", "", len(warnings))
            QMessageBox.warning(
                self,
                self.tr("Saved with warnings"),
                msg + "\n\n" + "\n".join(f"• {w}" for w in warnings[:12]),
            )
        self.statusBar().showMessage(msg)
        return True

    def _build_to_folder(self):
        out_dir = QFileDialog.getExistingDirectory(self, self.tr("Build into folder"))
        if not out_dir:
            return
        project = self.studio_tab.project
        target = os.path.join(out_dir, project.name)
        result = builder.build_project(
            project, target, source_search_dirs=project.search_dirs() or None,
            render_preview=app_settings.get_bool(PREVIEW_SETTING),
            include_project=self._include_project_action.isChecked(),
        )
        msg = self.tr("Built to {0}").format(result.output_dir)
        if result.warnings:
            msg += self.tr("\n\n%n warning(s):\n", "", len(result.warnings)) + "\n".join(f"\u2022 {w}" for w in result.warnings)
        QMessageBox.information(self, self.tr("Build complete"), msg)

    def _build_and_install(self):
        project = self.studio_tab.project
        target = os.path.join(DEFAULT_INSTALL_ROOT, project.name)
        result = builder.build_project(
            project, target, source_search_dirs=project.search_dirs() or None,
            render_preview=app_settings.get_bool(PREVIEW_SETTING),
            include_project=self._include_project_action.isChecked(),
        )
        msg = self.tr("Installed to {0}\n\nSwitch to the Manager tab to launch it.").format(result.output_dir)
        if result.warnings:
            msg += self.tr("\n\n%n warning(s):\n", "", len(result.warnings)) + "\n".join(f"\u2022 {w}" for w in result.warnings)
        QMessageBox.information(self, self.tr("Build complete"), msg)
        self.manager_tab.refresh()

    def _import_custom_files(self):
        """Import a hand-picked set of Lua / sh / conf / conkyrc files into a
        Studio project, then build/install. Unlike the old whole-theme-folder
        importer, this works on individual files: pick just the ones you
        want (or select every file in a folder at once, most file dialogs
        support that) and each gets classified into the node it fits --
        Custom Lua for Cairo draw hooks, Custom Script for shell scripts
        (or a matching built-in source when the name is recognised), and
        the first .conf/conkyrc gets the full canvas + TEXT treatment.
        Python and other non-shell/Lua/Conky files are skipped, never
        guessed at."""
        import traceback
        from conkystudio.importer.legacy_parser import import_custom_files

        paths, _ = QFileDialog.getOpenFileNames(
            self, self.tr("Choose Lua / shell script / conf / conkyrc files to import"),
            "",
            self.tr("Conky Studio importable (*.lua *.sh *.bash *.conf conkyrc *);;All files (*)"),
        )
        if not paths:
            return
        # Search every folder the selected files came from at build time
        # (companion scripts/images referenced by path may live alongside
        # a file picked from a different folder than the .conf/.lua).
        search_dirs = list(dict.fromkeys(os.path.dirname(p) or "." for p in paths))

        try:
            result = import_custom_files(paths)
        except FileNotFoundError as e:
            QMessageBox.warning(self, self.tr("Import failed"), str(e))
            return
        except Exception as e:
            QMessageBox.critical(
                self, self.tr("Import crashed"),
                f"{type(e).__name__}: {e}\n\n{traceback.format_exc()}",
            )
            return

        try:
            self.studio_tab.load_project(result.project)
            self.current_project_path = None
            self._mark_project_clean()
            self.tabs.setCurrentWidget(self.studio_tab)
        except Exception as e:
            QMessageBox.critical(
                self, self.tr("Import loaded but canvas failed"),
                self.tr("The project was parsed ({0} nodes) but Studio "
                "could not display it:\n\n{1}: {2}\n\n{3}").format(len(result.project.nodes), type(e).__name__, e, traceback.format_exc()),
            )
            return

        # Build + install so Manager can Start it. Sanitize the folder name.
        try:
            safe_name = "".join(
                c if (c.isalnum() or c in "-_.") else "_"
                for c in (result.project.name or "imported")
            ).strip("_") or "imported"
            target = os.path.join(DEFAULT_INSTALL_ROOT, safe_name)
            os.makedirs(DEFAULT_INSTALL_ROOT, exist_ok=True)
            build = builder.build_project(
                result.project, target, source_search_dirs=search_dirs,
            )
            try:
                self.manager_tab.refresh()
            except Exception:
                pass

            msg = (
                self.tr("Imported {0} node(s) from {1} file(s).\n\n"
                "This is semantic extraction, not a pixel-perfect recreation — expect to "
                "reposition things. Unrecognised bits became Custom Script or Custom Lua nodes.\n\n"
                "Installed to {2}\n"
                "Switch to the Manager tab and hit Start to launch it.").format(len(result.project.nodes), len(paths), build.output_dir)
            )
            if result.warnings:
                msg += self.tr("\n\n%n import note(s):\n", "", len(result.warnings)) + "\n".join(
                    f"• {w}" for w in result.warnings[:15]
                )
                if len(result.warnings) > 15:
                    msg += self.tr("\n…and %n more.", "", len(result.warnings) - 15)
            if getattr(build, "warnings", None):
                msg += self.tr("\n\n%n build warning(s):\n", "", len(build.warnings)) + "\n".join(
                    f"• {w}" for w in build.warnings[:10]
                )
            QMessageBox.information(self, self.tr("Import complete"), msg)
        except Exception as e:
            QMessageBox.critical(
                self, self.tr("Import partially succeeded"),
                self.tr("The theme is open in Studio, but Build/Install failed:\n\n"
                "{0}: {1}\n\n{2}").format(type(e).__name__, e, traceback.format_exc()),
            )

    def _install_font(self):
        start_dir = ""
        for candidate in (
            os.path.expanduser("~/.fonts"),
            os.path.expanduser("~/.local/share/fonts"),
            os.path.expanduser("~"),
        ):
            if os.path.isdir(candidate):
                start_dir = candidate
                break
        dialog = QFileDialog(self, self.tr("Choose a font file"), start_dir)
        dialog.setFileMode(QFileDialog.FileMode.ExistingFile)
        dialog.setNameFilters([self.tr("Fonts (*.ttf *.otf *.ttc)"), self.tr("All files (*)")])
        dialog.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        dialog.setFilter(
            QDir.Filter.AllEntries
            | QDir.Filter.NoDotAndDotDot
            | QDir.Filter.AllDirs
            | QDir.Filter.Files
            | QDir.Filter.Hidden
        )
        if not dialog.exec():
            return
        selected = dialog.selectedFiles()
        if not selected:
            return
        path = selected[0]
        result = font_manager.install_font(path)
        if result.success:
            self.studio_tab.property_panel.invalidate_font_cache()
            QMessageBox.information(self, self.tr("Font installed"), result.message)
        else:
            QMessageBox.warning(self, self.tr("Font install failed"), result.message)

    def closeEvent(self, event):
        if self._project_dirty:
            if self.current_project_path:
                text = self.tr(
                    "You have made changes since your last save.\n"
                    "Do you want to save now?"
                )
            else:
                text = self.tr(
                    "You have not saved your project.\n"
                    "All progress will be lost if you exit.\n\n"
                    "Save now?"
                )
            box = QMessageBox(self)
            box.setWindowTitle(self.tr("Unsaved changes"))
            box.setIcon(QMessageBox.Icon.Warning)
            box.setText(text)
            save_btn = box.addButton(self.tr("Save now"), QMessageBox.ButtonRole.AcceptRole)
            exit_btn = box.addButton(self.tr("Continue to exit"), QMessageBox.ButtonRole.DestructiveRole)
            cancel_btn = box.addButton(QMessageBox.StandardButton.Cancel)
            box.setDefaultButton(save_btn)
            box.exec()
            clicked = box.clickedButton()
            if clicked is cancel_btn:
                event.ignore()
                return
            if clicked is save_btn:
                if not self._save_project():
                    # User cancelled the save form or save failed — stay open.
                    event.ignore()
                    return
            # Continue to exit (or successful save) falls through to cleanup.

        # Only clean up the live Studio preview. Themes started from the
        # Manager are independent process trees (setsid + lock-file). Detach
        # their QProcess handles so Qt does not terminate them on shutdown.
        self.studio_tab.preview_controller.cleanup()
        self.manager_tab.process_manager.detach_all()
        if self._update_worker is not None and self._update_worker.isRunning():
            self._update_worker.wait(2000)
        super().closeEvent(event)

