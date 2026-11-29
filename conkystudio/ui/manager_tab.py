"""
The Manager tab: "Discover installed themes. Install by drag-and-drop.
Launch and stop themes." Everything here operates on real folders under
~/.config/conky and ~/.conky (see manager/scanner.py, installer.py,
process.py) -- Conky Studio never needs to be running for an installed
theme to keep working, this tab is just a convenient front end for the
same start.sh anyone could run by hand.
"""
from __future__ import annotations

import json
import os
import subprocess

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QListWidget, QListWidgetItem, QLabel, QPushButton,
    QSplitter, QTextEdit, QFileDialog, QInputDialog, QMessageBox, QFrame, QComboBox,
    QCheckBox, QSpinBox,
)
from PyQt6.QtGui import QPixmap, QIcon, QDragEnterEvent, QDropEvent, QFont
from PyQt6.QtCore import Qt, QSize, pyqtSignal

from conkystudio.sysenv import system_env

from conkystudio.manager import scanner, installer, autostart
from conkystudio.manager.process import ThemeProcessManager
from conkystudio.model.theme_meta import ThemeMeta, THEME_META_FILENAME
from conkystudio.hardware import discovery
from conkystudio.preview import snapshot

THUMB_SIZE = QSize(96, 96)


class _DropArea(QFrame):
    def __init__(self, on_files, parent=None):
        super().__init__(parent)
        self._on_files = on_files
        self.setAcceptDrops(True)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setMinimumHeight(56)
        layout = QVBoxLayout(self)
        label = QLabel(self.tr("Drop a .zip, .tar.gz, or .tar theme here to install it, or click to browse"))
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setWordWrap(True)
        layout.addWidget(label)
        self.setStyleSheet("_DropArea { border: 1px dashed #3a4048; border-radius: 8px; }")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, event):
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            self.tr("Choose theme archive(s)"),
            "",
            self.tr("Theme archives (*.zip *.tar.gz *.tgz *.tar);;All files (*)"),
        )
        if paths:
            self._on_files(paths)

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent):
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self._on_files(paths)


class ManagerTab(QWidget):
    # Path of the theme's bundled .cstudio project, or "" when it has none.
    edit_requested = pyqtSignal(str)
    # (theme folder, ok) from the preview worker thread; queued to the GUI.
    preview_done = pyqtSignal(str, bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.preview_done.connect(self._on_preview_done)
        emit = self.preview_done.emit
        snapshot.add_listener(emit)
        self.destroyed.connect(lambda *_: snapshot.remove_listener(emit))
        self.process_manager = ThemeProcessManager(self)
        self.process_manager.state_changed.connect(self._on_state_changed)
        self.process_manager.log_line.connect(self._on_log_line)
        self.themes: list = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(10)

        heading_row = QHBoxLayout()
        heading = QLabel(self.tr("Theme Manager"))
        heading.setProperty("role", "heading")
        heading_row.addWidget(heading)
        heading_row.addStretch(1)
        refresh_btn = QPushButton(self.tr("Refresh"))
        refresh_btn.clicked.connect(self.refresh)
        heading_row.addWidget(refresh_btn)
        outer.addLayout(heading_row)

        self.drop_area = _DropArea(self._install_files)
        outer.addWidget(self.drop_area)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        outer.addWidget(splitter, 1)

        self.list_widget = QListWidget()
        self.list_widget.setIconSize(THUMB_SIZE)
        self.list_widget.currentItemChanged.connect(self._on_selection_changed)
        splitter.addWidget(self.list_widget)

        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        self.detail_name = QLabel("\u2014")
        self.detail_name.setProperty("role", "heading")
        detail_layout.addWidget(self.detail_name)
        self.detail_meta = QLabel("")
        self.detail_meta.setProperty("role", "caption")
        self.detail_meta.setWordWrap(True)
        detail_layout.addWidget(self.detail_meta)

        # Per-theme monitor pin (saved into theme.json, applied at Start)
        pin_row = QHBoxLayout()
        pin_row.addWidget(QLabel(self.tr("Pin to monitor")))
        self.monitor_combo = QComboBox()
        self.monitor_combo.setToolTip(
            self.tr("Pin this theme to a specific output when you press Start. "
            "Saved into theme.json. 'Auto' leaves placement to the conf / alignment.")
        )
        self._fill_monitor_combo()
        self.monitor_combo.currentIndexChanged.connect(self._on_monitor_changed)
        pin_row.addWidget(self.monitor_combo, 1)
        rescan_mon_btn = QPushButton(self.tr("Rescan"))
        rescan_mon_btn.setToolTip(self.tr("Rescan connected monitors"))
        rescan_mon_btn.clicked.connect(self._rescan_monitors)
        pin_row.addWidget(rescan_mon_btn)
        detail_layout.addLayout(pin_row)

        btn_row = QHBoxLayout()
        self.start_btn = QPushButton(self.tr("\u25b6 Start"))
        self.start_btn.setObjectName("primary")
        self.start_btn.clicked.connect(self._start_selected)
        self.stop_btn = QPushButton(self.tr("\u25a0 Stop"))
        self.stop_btn.clicked.connect(self._stop_selected)
        btn_row.addWidget(self.start_btn)
        btn_row.addWidget(self.stop_btn)
        detail_layout.addLayout(btn_row)

        # Start at login (plain XDG autostart; no lock-in -- see manager/autostart.py)
        as_row = QHBoxLayout()
        self.autostart_chk = QCheckBox(self.tr("Start at login"))
        self.autostart_chk.setToolTip(
            self.tr("Adds a standard autostart entry for this theme (~/.config/autostart). Untick to remove it; "
            "the theme itself is never modified."))
        self.autostart_chk.toggled.connect(self._on_autostart_toggled)
        self.autostart_delay = QSpinBox()
        self.autostart_delay.setRange(0, autostart.MAX_DELAY)
        self.autostart_delay.setValue(autostart.DEFAULT_DELAY)
        self.autostart_delay.setSuffix(self.tr(" s"))
        self.autostart_delay.setToolTip(self.tr("Wait this long after login so the desktop is ready before the theme starts."))
        self.autostart_delay.valueChanged.connect(self._on_autostart_delay_changed)
        as_row.addWidget(self.autostart_chk)
        as_row.addWidget(QLabel(self.tr("after")))
        as_row.addWidget(self.autostart_delay)
        as_row.addStretch(1)
        detail_layout.addLayout(as_row)
        self.autostart_note = QLabel("")
        self.autostart_note.setProperty("role", "caption")
        self.autostart_note.setWordWrap(True)
        self.autostart_note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.autostart_note.setVisible(False)
        detail_layout.addWidget(self.autostart_note)

        btn_row2 = QHBoxLayout()
        edit_btn = QPushButton(self.tr("Edit in Studio"))
        edit_btn.setToolTip(self.tr("Open the project this theme was built from, if it was included."))
        edit_btn.clicked.connect(self._edit_selected)
        open_folder_btn = QPushButton(self.tr("Open Folder"))
        open_folder_btn.clicked.connect(self._open_folder_selected)
        duplicate_btn = QPushButton(self.tr("Duplicate"))
        duplicate_btn.clicked.connect(self._duplicate_selected)
        export_btn = QPushButton(self.tr("Export .zip"))
        export_btn.clicked.connect(self._export_selected)
        self.render_preview_btn = QPushButton(self.tr("Render Preview"))
        self.render_preview_btn.setToolTip(
            self.tr("Run this theme on a hidden X server and save what it draws as preview.png. "
            "This runs the theme's Conky config and scripts.")
        )
        self.render_preview_btn.clicked.connect(self._render_preview_selected)
        uninstall_btn = QPushButton(self.tr("Uninstall"))
        uninstall_btn.setObjectName("danger")
        uninstall_btn.clicked.connect(self._uninstall_selected)
        for b in (edit_btn, open_folder_btn, duplicate_btn, export_btn, uninstall_btn):
            btn_row2.addWidget(b)
        detail_layout.addLayout(btn_row2)

        # Shown only when the selected theme has no theme.json yet.
        self.generate_meta_btn = QPushButton(self.tr("Generate theme.json for this theme"))
        self.generate_meta_btn.setObjectName("primary")
        self.generate_meta_btn.clicked.connect(self._generate_theme_json)
        self.generate_meta_btn.setVisible(False)
        detail_layout.addWidget(self.generate_meta_btn)

        # theme.json — collapsible viewer/editor (same pattern as README).
        # Always visible when a theme is selected so you can edit at any time.
        meta_row = QHBoxLayout()
        self.meta_toggle = QPushButton("\u25b8 theme.json")
        self.meta_toggle.setCheckable(True)
        self.meta_toggle.clicked.connect(self._toggle_meta)
        meta_row.addWidget(self.meta_toggle)
        meta_row.addStretch(1)
        self.meta_edit_btn = QPushButton(self.tr("Edit"))
        self.meta_edit_btn.clicked.connect(self._start_editing_meta)
        meta_row.addWidget(self.meta_edit_btn)
        self.meta_save_btn = QPushButton(self.tr("Save"))
        self.meta_save_btn.setObjectName("primary")
        self.meta_save_btn.clicked.connect(self._save_meta)
        self.meta_save_btn.setVisible(False)
        meta_row.addWidget(self.meta_save_btn)
        self.meta_cancel_btn = QPushButton(self.tr("Cancel"))
        self.meta_cancel_btn.clicked.connect(self._cancel_editing_meta)
        self.meta_cancel_btn.setVisible(False)
        meta_row.addWidget(self.meta_cancel_btn)
        detail_layout.addLayout(meta_row)

        self.meta_view = QTextEdit()
        self.meta_view.setReadOnly(True)
        self.meta_view.setVisible(False)
        self.meta_view.setFont(QFont("monospace"))
        self.meta_view.setPlaceholderText(
            '{\n  "name": "My Theme",\n  "author": "",\n  "version": "1.0",\n'
            '  "description": "",\n  "resolution": ""\n}'
        )
        detail_layout.addWidget(self.meta_view, 1)

        # README stays collapsed by default -- a long one previously pushed
        # the action buttons above out of reach on shorter windows; now the
        # buttons are always at a fixed position and README only takes
        # space once you ask for it.
        readme_row = QHBoxLayout()
        self.readme_toggle = QPushButton("\u25b8 README")
        self.readme_toggle.setCheckable(True)
        self.readme_toggle.clicked.connect(self._toggle_readme)
        readme_row.addWidget(self.readme_toggle)
        readme_row.addStretch(1)
        self.readme_edit_btn = QPushButton(self.tr("Edit"))
        self.readme_edit_btn.clicked.connect(self._start_editing_readme)
        readme_row.addWidget(self.readme_edit_btn)
        self.readme_save_btn = QPushButton(self.tr("Save"))
        self.readme_save_btn.setObjectName("primary")
        self.readme_save_btn.clicked.connect(self._save_readme)
        self.readme_save_btn.setVisible(False)
        readme_row.addWidget(self.readme_save_btn)
        self.readme_cancel_btn = QPushButton(self.tr("Cancel"))
        self.readme_cancel_btn.clicked.connect(self._cancel_editing_readme)
        self.readme_cancel_btn.setVisible(False)
        readme_row.addWidget(self.readme_cancel_btn)
        detail_layout.addLayout(readme_row)

        self.readme_view = QTextEdit()
        self.readme_view.setReadOnly(True)
        self.readme_view.setVisible(False)
        detail_layout.addWidget(self.readme_view, 1)

        splitter.addWidget(detail)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)

        self.refresh()

    # ------------------------------------------------------------------
    def refresh(self):
        current_path = self._selected_path()
        self.themes = scanner.scan_installed_themes()
        self.list_widget.clear()
        for t in self.themes:
            item = QListWidgetItem(t.meta.name)
            if t.has_preview:
                item.setIcon(QIcon(QPixmap(t.preview_path).scaled(
                    THUMB_SIZE, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)))
            item.setData(Qt.ItemDataRole.UserRole, t.path)
            running = self.process_manager.is_running(t.path)
            marker = "\u25cf " if running else ""
            item.setText(f"{marker}{t.meta.name}")
            self.list_widget.addItem(item)
            if t.path == current_path:
                self.list_widget.setCurrentItem(item)
        if self.list_widget.currentItem() is None and self.list_widget.count():
            self.list_widget.setCurrentRow(0)

    def _selected_path(self) -> str:
        item = self.list_widget.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else ""

    def _selected_theme(self):
        path = self._selected_path()
        for t in self.themes:
            if t.path == path:
                return t
        return None

    def _on_selection_changed(self, *_args):
        t = self._selected_theme()
        if t is None:
            self.detail_name.setText("\u2014")
            self.detail_meta.setText("")
            self.readme_view.setPlainText("")
            self.meta_view.setPlainText("")
            self.generate_meta_btn.setVisible(False)
            self.meta_toggle.setEnabled(False)
            self.meta_edit_btn.setEnabled(False)
            self.readme_toggle.setEnabled(False)
            self.readme_edit_btn.setEnabled(False)
            self.monitor_combo.setEnabled(False)
            self._load_autostart_for_theme(None)
            return

        self.meta_toggle.setEnabled(True)
        self.meta_edit_btn.setEnabled(True)
        self.readme_toggle.setEnabled(True)
        self.readme_edit_btn.setEnabled(True)
        self.monitor_combo.setEnabled(True)

        self.detail_name.setText(t.meta.name)
        self.detail_meta.setText(
            self.tr("by {0} \u00b7 v{1} \u00b7 {2}\n{3}").format(t.meta.author or self.tr('unknown'), t.meta.version, t.meta.resolution, t.meta.description)
        )

        # --- monitor pin ---
        self._load_monitor_for_theme(t)
        self._load_autostart_for_theme(t)

        # --- README ---
        readme_path = os.path.join(t.path, "README.md")
        if os.path.isfile(readme_path):
            with open(readme_path, "r", encoding="utf-8", errors="replace") as f:
                self.readme_view.setPlainText(f.read())
        else:
            self.readme_view.setPlainText(self.tr("(no README.md in this theme)"))
        self.readme_toggle.setChecked(False)
        self.readme_view.setVisible(False)
        self.readme_toggle.setText("\u25b8 README")
        self.readme_view.setReadOnly(True)
        self.readme_edit_btn.setVisible(True)
        self.readme_save_btn.setVisible(False)
        self.readme_cancel_btn.setVisible(False)

        # --- theme.json ---
        meta_path = os.path.join(t.path, THEME_META_FILENAME)
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8", errors="replace") as f:
                    raw = f.read()
                try:
                    raw = json.dumps(json.loads(raw), indent=2, ensure_ascii=False) + "\n"
                except json.JSONDecodeError:
                    pass
                self.meta_view.setPlainText(raw)
            except OSError:
                self.meta_view.setPlainText(self.tr("(could not read theme.json)"))
        else:
            self.meta_view.setPlainText(
                self.tr("(no theme.json yet; use Generate above, or Edit and Save to create one)")
            )
        self.meta_toggle.setChecked(False)
        self.meta_view.setVisible(False)
        self.meta_toggle.setText("\u25b8 theme.json")
        self.meta_view.setReadOnly(True)
        self.meta_edit_btn.setVisible(True)
        self.meta_save_btn.setVisible(False)
        self.meta_cancel_btn.setVisible(False)

        self.generate_meta_btn.setVisible(not t.has_theme_json)

        running = self.process_manager.is_running(t.path)
        self.start_btn.setEnabled(not running)
        self.stop_btn.setEnabled(running)

    def _toggle_readme(self, checked: bool):
        self.readme_view.setVisible(checked)
        self.readme_toggle.setText(("\u25be" if checked else "\u25b8") + " README")

    def _start_editing_readme(self):
        t = self._selected_theme()
        if t is None:
            return
        self.readme_toggle.setChecked(True)
        self._toggle_readme(True)
        self.readme_view.setReadOnly(False)
        self.readme_view.setFocus()
        self.readme_edit_btn.setVisible(False)
        self.readme_save_btn.setVisible(True)
        self.readme_cancel_btn.setVisible(True)

    def _save_readme(self):
        t = self._selected_theme()
        if t is None:
            return
        with open(os.path.join(t.path, "README.md"), "w", encoding="utf-8") as f:
            f.write(self.readme_view.toPlainText())
        self.readme_view.setReadOnly(True)
        self.readme_edit_btn.setVisible(True)
        self.readme_save_btn.setVisible(False)
        self.readme_cancel_btn.setVisible(False)

    def _cancel_editing_readme(self):
        self._on_selection_changed()  # reloads README.md from disk, discarding unsaved edits
        self.readme_view.setReadOnly(True)
        self.readme_edit_btn.setVisible(True)
        self.readme_save_btn.setVisible(False)
        self.readme_cancel_btn.setVisible(False)

    def _toggle_meta(self, checked: bool):
        self.meta_view.setVisible(checked)
        self.meta_toggle.setText(("\u25be" if checked else "\u25b8") + " theme.json")

    def _start_editing_meta(self):
        t = self._selected_theme()
        if t is None:
            return
        # If there is no file yet, seed a sensible template from the scanned meta
        # so the user is not staring at the "(no theme.json yet…)" placeholder.
        meta_path = os.path.join(t.path, THEME_META_FILENAME)
        if not os.path.isfile(meta_path):
            seed = {
                "name": t.meta.name or "",
                "author": t.meta.author or "",
                "version": getattr(t.meta, "version", None) or "1.0",
                "description": t.meta.description or "",
                "resolution": t.meta.resolution or "",
            }
            self.meta_view.setPlainText(json.dumps(seed, indent=2, ensure_ascii=False) + "\n")
        self.meta_toggle.setChecked(True)
        self._toggle_meta(True)
        self.meta_view.setReadOnly(False)
        self.meta_view.setFocus()
        self.meta_edit_btn.setVisible(False)
        self.meta_save_btn.setVisible(True)
        self.meta_cancel_btn.setVisible(True)

    def _save_meta(self):
        t = self._selected_theme()
        if t is None:
            return
        text = self.meta_view.toPlainText().strip()
        if not text:
            QMessageBox.warning(self, "theme.json", self.tr("Content is empty, nothing saved."))
            return
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            QMessageBox.warning(
                self,
                self.tr("Invalid JSON"),
                self.tr("theme.json must be valid JSON before it can be saved:\n\n{0}").format(e),
            )
            return
        if not isinstance(data, dict):
            QMessageBox.warning(self, self.tr("Invalid theme.json"), self.tr("Root value must be a JSON object."))
            return
        pretty = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        path = os.path.join(t.path, THEME_META_FILENAME)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(pretty)
        except OSError as e:
            QMessageBox.warning(self, self.tr("Couldn't save theme.json"), str(e))
            return
        self.meta_view.setPlainText(pretty)
        self.meta_view.setReadOnly(True)
        self.meta_edit_btn.setVisible(True)
        self.meta_save_btn.setVisible(False)
        self.meta_cancel_btn.setVisible(False)
        # Refresh list + detail so name/author/version pick up the new values.
        self.refresh()

    def _cancel_editing_meta(self):
        self._on_selection_changed()  # reloads theme.json from disk, discarding unsaved edits
        self.meta_view.setReadOnly(True)
        self.meta_edit_btn.setVisible(True)
        self.meta_save_btn.setVisible(False)
        self.meta_cancel_btn.setVisible(False)

    def _generate_theme_json(self):
        t = self._selected_theme()
        if t is None:
            return
        name, ok = QInputDialog.getText(self, self.tr("Generate theme.json"), self.tr("Theme name:"), text=t.meta.name)
        if not ok or not name.strip():
            return
        author, _ok2 = QInputDialog.getText(self, self.tr("Generate theme.json"), self.tr("Author (optional):"), text=t.meta.author)
        description, _ok3 = QInputDialog.getText(
            self, self.tr("Generate theme.json"), self.tr("Description (optional):"), text=t.meta.description or ""
        )
        meta = ThemeMeta(
            name=name.strip(),
            author=(author or "").strip(),
            description=(description or "").strip(),
            resolution=t.meta.resolution,
            created_with="conky-studio (generated after the fact)",
        )
        meta.save(os.path.join(t.path, THEME_META_FILENAME))
        self.refresh()

    # ------------------------------------------------------------------
    def _install_files(self, paths: list):
        notes = []
        for path in paths:
            lower = path.lower()
            if not lower.endswith((".zip", ".tar.gz", ".tgz", ".tar")):
                notes.append(self.tr("{0}: unsupported type (use .zip / .tar.gz / .tgz / .tar)").format(os.path.basename(path)))
                continue
            result = installer.install_theme_archive(path)
            notes.append(result.message)
            if not result.success:
                QMessageBox.warning(self, self.tr("Install failed"), result.message)
        self.refresh()
        if notes:
            # Always surface what happened (including whether start.sh was generated)
            QMessageBox.information(self, self.tr("Install"), "\n".join(notes))

    def _fill_monitor_combo(self):
        self.monitor_combo.blockSignals(True)
        self.monitor_combo.clear()
        for value, label in discovery.monitor_choices_for_ui():
            self.monitor_combo.addItem(label, value)
        self.monitor_combo.blockSignals(False)

    def _rescan_monitors(self):
        self._fill_monitor_combo()
        t = self._selected_theme()
        if t is not None:
            self._load_monitor_for_theme(t)

    def _load_monitor_for_theme(self, t):
        """Sync combo from theme.json monitor field."""
        mon = "auto"
        meta_path = os.path.join(t.path, THEME_META_FILENAME)
        if os.path.isfile(meta_path):
            try:
                mon = (ThemeMeta.load(meta_path).monitor or "auto").strip() or "auto"
            except Exception:
                mon = getattr(t.meta, "monitor", None) or "auto"
        else:
            mon = getattr(t.meta, "monitor", None) or "auto"
        self.monitor_combo.blockSignals(True)
        idx = self.monitor_combo.findData(mon)
        self.monitor_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.monitor_combo.blockSignals(False)

    def _on_monitor_changed(self, *_args):
        t = self._selected_theme()
        if t is None:
            return
        mon = self.monitor_combo.currentData()
        if mon is None:
            return
        mon = str(mon)
        meta_path = os.path.join(t.path, THEME_META_FILENAME)
        try:
            if os.path.isfile(meta_path):
                meta = ThemeMeta.load(meta_path)
            else:
                meta = ThemeMeta(
                    name=t.meta.name or os.path.basename(t.path),
                    author=t.meta.author or "",
                    description=t.meta.description or "",
                    resolution=t.meta.resolution or "",
                )
            meta.monitor = mon
            meta.save(meta_path)
            t.meta.monitor = mon
            t.has_theme_json = True
            self.generate_meta_btn.setVisible(False)
        except Exception as e:
            QMessageBox.warning(self, self.tr("Monitor pin"), self.tr("Could not save monitor pin: {0}").format(e))

    def _start_selected(self):
        t = self._selected_theme()
        if t:
            mon = self.monitor_combo.currentData()
            self.process_manager.start(t.path, monitor=str(mon) if mon else None)

    def _stop_selected(self):
        t = self._selected_theme()
        if t:
            self.process_manager.stop(t.path)

    def _on_state_changed(self, theme_path: str, running: bool):
        self.refresh()

    def _on_log_line(self, theme_path: str, line: str):
        pass  # surfaced via a future "logs" panel; kept quiet for now to avoid noisy popups

    def _edit_selected(self):
        t = self._selected_theme()
        if not t:
            return
        path = ""
        if t.meta.project and not os.path.isabs(t.meta.project):
            path = os.path.join(t.path, t.meta.project)
        self.edit_requested.emit(path if os.path.isfile(path) else "")

    def _open_folder_selected(self):
        t = self._selected_theme()
        if t:
            subprocess.Popen(["xdg-open", t.path], env=system_env())

    def _duplicate_selected(self):
        t = self._selected_theme()
        if not t:
            return
        name, ok = QInputDialog.getText(self, self.tr("Duplicate theme"), self.tr("New name:"), text=f"{t.meta.name} copy")
        if ok and name.strip():
            result = installer.duplicate_theme(t.path, name.strip())
            if not result.success:
                QMessageBox.warning(self, self.tr("Duplicate failed"), result.message)
            self.refresh()

    def _export_selected(self):
        t = self._selected_theme()
        if not t:
            return
        out_path, _ = QFileDialog.getSaveFileName(self, self.tr("Export theme as"), f"{t.meta.name}.zip", self.tr("Zip archive (*.zip)"))
        if out_path:
            if snapshot.is_running(t.path):
                self._status(self.tr("Waiting for the preview to finish…"))
            installer.export_theme_zip(t.path, out_path)  # waits for a running preview

    # ---- preview.png -------------------------------------------------------
    def _render_preview_selected(self):
        t = self._selected_theme()
        if not t:
            return
        if not snapshot.available():
            QMessageBox.information(self, self.tr("Render Preview"),
                                    self.tr("Rendering a preview needs Xvfb and conky."))
            return
        if snapshot.is_running(t.path):
            return
        confs = [w.get("conf") for w in t.meta.windows if w.get("enabled", True) and w.get("conf")]
        confs = [c for c in confs if os.path.isfile(os.path.join(t.path, c))]
        if not confs and os.path.isfile(os.path.join(t.path, "conky.conf")):
            confs = ["conky.conf"]
        if not confs:
            QMessageBox.information(self, self.tr("Render Preview"),
                                    self.tr("No Conky config found in this theme."))
            return
        sandbox = snapshot.sandbox_available()
        if sandbox:
            text = self.tr("This runs the theme's Conky config and scripts to draw preview.png. "
                           "They run in a bubblewrap sandbox: no network, an empty home folder "
                           "and a read-only system.")
        else:
            text = self.tr("bubblewrap (bwrap) is not installed, so the theme would run with "
                           "your own rights: its scripts could read your files and use the "
                           "network. Only continue for a theme you trust.")
        if t.has_preview:
            text += "\n\n" + self.tr("The theme's current preview picture will be replaced.")
        if QMessageBox.question(self, self.tr("Render Preview"), text) != QMessageBox.StandardButton.Yes:
            return
        try:
            w, h = (int(v) for v in (t.meta.resolution or "").lower().split("x", 1))
        except ValueError:
            w, h = 1920, 1080
        job = snapshot.start_job(t.path, confs, os.path.join(t.path, "preview.png"),
                                 screen=(max(w, 320), max(h, 240)), sandbox=sandbox)
        if job is not None:
            self.render_preview_btn.setEnabled(False)
            self._status(self.tr("Rendering the preview…"))

    def _on_preview_done(self, theme_dir: str, ok: bool):
        self.render_preview_btn.setEnabled(True)
        self._status(self.tr("Preview saved") if ok else self.tr("No preview could be drawn"), 5000)
        self.refresh()

    def _status(self, text: str, ms: int = 0) -> None:
        win = self.window()
        if hasattr(win, "statusBar"):
            win.statusBar().showMessage(text, ms)

    # ---- start at login ----------------------------------------------------
    def _load_autostart_for_theme(self, t) -> None:
        self.autostart_chk.blockSignals(True)
        self.autostart_delay.blockSignals(True)
        try:
            ok = t is not None and t.has_start_sh
            self.autostart_chk.setEnabled(ok)
            self.autostart_delay.setEnabled(ok)
            self.autostart_chk.setChecked(bool(ok and autostart.is_enabled(t.path)))
            self.autostart_delay.setValue(autostart.configured_delay(t.path) if ok and self.autostart_chk.isChecked()
                                          else autostart.DEFAULT_DELAY)
        finally:
            self.autostart_chk.blockSignals(False)
            self.autostart_delay.blockSignals(False)
        self.autostart_note.setVisible(False)
        if t is not None and not t.has_start_sh:
            self.autostart_chk.setToolTip(self.tr("This theme has no start.sh, so there is nothing to start at login."))

    def _apply_autostart(self, enable: bool) -> None:
        t = self._selected_theme()
        if t is None:
            return
        res = (autostart.enable(t.path, t.meta.name, self.autostart_delay.value())
               if enable else autostart.disable(t.path))
        if not res.ok:
            self.autostart_chk.blockSignals(True)
            self.autostart_chk.setChecked(not enable)
            self.autostart_chk.blockSignals(False)
            QMessageBox.warning(self, self.tr("Start at login"), res.message)
            return
        note = "\n".join(res.notes)
        self.autostart_note.setText(note)
        self.autostart_note.setVisible(bool(note))

    def _on_autostart_toggled(self, checked: bool) -> None:
        self._apply_autostart(checked)

    def _on_autostart_delay_changed(self, _v: int) -> None:
        if self.autostart_chk.isChecked():
            self._apply_autostart(True)       # rewrite the launcher with the new delay

    def _uninstall_selected(self):
        t = self._selected_theme()
        if not t:
            return
        confirm = QMessageBox.question(self, self.tr("Uninstall theme"), self.tr("Delete '{0}' permanently? This can't be undone.").format(t.meta.name))
        if confirm == QMessageBox.StandardButton.Yes:
            self.process_manager.stop(t.path)
            autostart.disable(t.path)          # never leave a broken login item behind
            installer.uninstall_theme(t.path)
            self.refresh()


