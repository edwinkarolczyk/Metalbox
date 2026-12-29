from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sys
import traceback
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from metalbox_core import MetalboxStore, SCHEMA_VERSION, QUALITY_REASON_CODES
from plan_sources import PlanSources
from plan_excel import compare_plan_rows, inspect_plan_snapshot, read_plan_snapshot, safe_snapshot

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QInputDialog,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

APP_NAME = "Metalbox"
APP_VERSION = "0.1.31.0"
LOCAL_DATA_ROOT = Path(
    os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
) / "Metalbox"
CONFIG_DIR = LOCAL_DATA_ROOT / "config"
LOG_DIR = LOCAL_DATA_ROOT / "logs"
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = CONFIG_DIR / "metalbox_client.json"
ACCESS_FILE = CONFIG_DIR / "access.json"
APP_LOG_FILE = LOG_DIR / "metalbox.log"
DEV_ROOT = LOCAL_DATA_ROOT / "dev"
DEV_DATA_DIR = DEV_ROOT / "data"
DEV_DB_FILE = DEV_DATA_DIR / "metalbox-dev.sqlite3"
DEV_UPDATE_STATE_FILE = DEV_ROOT / "update_state.json"
DEV_SOURCE_STATE_FILE = DEV_ROOT / "source_state.json"
INSTALLED_STATE_FILE = LOCAL_DATA_ROOT / "installed.json"
DEV_VIEW_STATE_FILE = CONFIG_DIR / "dev_view.json"
PLAN_SNAPSHOT_DIR = DEV_DATA_DIR / "plan_snapshots"
PLAN_COLUMN_MAPPING_FILE = CONFIG_DIR / "plan_column_mapping.json"
MULTI_PLAN_SOURCES_DIR = DEV_DATA_DIR / "plan_sources"


def resource_file(*parts: str) -> Path:
    """Zwraca plik zasobu zarówno dla źródeł MetalboxDev, jak i gotowego EXE."""
    source_root = Path(__file__).resolve().parent
    source_candidate = source_root.joinpath(*parts)
    if source_candidate.exists():
        return source_candidate

    frozen_root = getattr(sys, "_MEIPASS", None)
    if frozen_root:
        frozen_candidate = Path(frozen_root).joinpath(*parts)
        if frozen_candidate.exists():
            return frozen_candidate

    return source_candidate


PRODUCT_HINTS_FILE = resource_file("data", "product_hints_foldery.txt")

# Tylko na czas developmentu. Ustaw False przed wersją produkcyjną,
# aby całkowicie ukryć przycisk szybkiego zamykania aplikacji.
SHOW_DEV_EXIT_BUTTON = True

# Projekt bazowy UI: 1536x864. Interfejs skaluje się proporcjonalnie
# do dostępnej przestrzeni ekranu, z limitami dla małych i bardzo dużych ekranów.
UI_SCALE = 1.0


def configure_ui_scale(app: QApplication) -> float:
    global UI_SCALE
    screen = app.primaryScreen()
    if screen is None:
        UI_SCALE = 1.0
        return UI_SCALE
    geometry = screen.availableGeometry()
    sx = geometry.width() / 1536.0
    sy = geometry.height() / 864.0
    UI_SCALE = max(0.86, min(1.50, min(sx, sy)))
    return UI_SCALE


def sp(value: int | float) -> int:
    return max(1, int(round(float(value) * UI_SCALE)))


def app_log(message: str, level: str = "INFO") -> None:
    """Lekki log lokalny aplikacji. Nie zapisujemy haseł ani danych uwierzytelniających."""
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with APP_LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(f"[{stamp}] [{level}] {message}\n")
    except OSError:
        pass


def install_exception_logger() -> None:
    original_hook = sys.excepthook

    def _hook(exc_type, exc_value, exc_traceback):
        details = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
        app_log("Nieobsłużony wyjątek:\n" + details, "ERROR")
        original_hook(exc_type, exc_value, exc_traceback)

    sys.excepthook = _hook


def _desktop_directory() -> Path:
    """Zwraca systemowy Pulpit, z bezpiecznym fallbackiem."""
    if sys.platform == "win32":
        try:
            import ctypes
            buffer = ctypes.create_unicode_buffer(260)
            # CSIDL_DESKTOPDIRECTORY = 0x0010
            result = ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buffer)
            if result == 0 and buffer.value:
                path = Path(buffer.value)
                path.mkdir(parents=True, exist_ok=True)
                return path
        except Exception:
            pass

    candidates = [
        Path(os.environ.get("OneDrive", "")) / "Desktop" if os.environ.get("OneDrive") else None,
        Path.home() / "Desktop",
        Path.home(),
    ]
    for candidate in candidates:
        if candidate is not None and candidate.exists():
            return candidate
    return Path.home()


def _safe_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def load_plan_column_mapping(source_name: str) -> dict:
    data = _safe_json(PLAN_COLUMN_MAPPING_FILE)
    mappings = data.get("mappings", {})
    if not isinstance(mappings, dict):
        return {}
    item = mappings.get(str(source_name or "").strip(), {})
    return dict(item) if isinstance(item, dict) else {}


def save_plan_column_mapping(source_name: str, mapping: dict) -> None:
    data = _safe_json(PLAN_COLUMN_MAPPING_FILE)
    mappings = data.get("mappings", {})
    if not isinstance(mappings, dict):
        mappings = {}
    mappings[str(source_name or "").strip()] = dict(mapping)
    payload = {"schema": 1, "mappings": mappings}
    tmp = PLAN_COLUMN_MAPPING_FILE.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, PLAN_COLUMN_MAPPING_FILE)



def _format_elapsed_update_age(value: str, *, now: datetime | None = None) -> str:
    value = str(value or "").strip()
    if not value:
        return "czas aktualizacji nieznany"

    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return "czas aktualizacji nieznany"

    if stamp.tzinfo is None:
        current = now or datetime.now()
    else:
        current = now or datetime.now(timezone.utc)
        current = current.astimezone(stamp.tzinfo)

    elapsed = max(0, int((current - stamp).total_seconds()))
    if elapsed < 60:
        return f"{elapsed} s temu"
    if elapsed < 3600:
        return f"{elapsed // 60} min temu"
    if elapsed < 86400:
        return f"{elapsed // 3600} godz. temu"
    return f"{elapsed // 86400} dni temu"


def last_update_age_text(*, now: datetime | None = None) -> str:
    dev_state = _safe_json(DEV_SOURCE_STATE_FILE)
    value = str(dev_state.get("updated_at", "")).strip()

    if not value:
        installed = _safe_json(INSTALLED_STATE_FILE)
        value = str(installed.get("installed_at", "")).strip()

    if not value:
        update_state = _safe_json(DEV_UPDATE_STATE_FILE)
        value = str(update_state.get("updated_at", "")).strip()

    return _format_elapsed_update_age(value, now=now)


def version_status_text() -> str:
    return f"DEV {APP_VERSION} • {last_update_age_text()}"


UPDATE_CONTROL_TRIGGERS = {
    "update_panel:copy_report",
    "update_panel:ready",
}


def _is_update_control_item(item: dict) -> bool:
    return str(item.get("trigger", "")).strip() in UPDATE_CONTROL_TRIGGERS


def _functional_update_changes(state: dict) -> list[dict]:
    changes = state.get("changes", [])
    if not isinstance(changes, list):
        return []
    return [
        item
        for item in changes
        if isinstance(item, dict) and not _is_update_control_item(item)
    ]


def _tail_log_text(path: Path, *, max_lines: int = 120, max_chars: int = 24000) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "(brak pliku logu)"
    text = "\n".join(lines[-max(1, int(max_lines)):])
    if len(text) > max_chars:
        text = "…[początek logu pominięty]…\n" + text[-max_chars:]
    return text or "(log jest pusty)"


def format_update_report_with_logs(state: dict) -> str:
    source_state = _safe_json(DEV_SOURCE_STATE_FILE)
    launcher_log = LOG_DIR / "dev-runner.log"
    parts = [
        format_update_test_report(state).rstrip(),
        "",
        "=== DIAGNOSTYKA DO RAPORTU ===",
        f"Wersja aplikacji: {APP_VERSION}",
        f"Commit: {source_state.get('commit', 'brak danych')}",
        f"Schemat bazy: {SCHEMA_VERSION}",
        "",
        "--- Ostatnie wpisy metalbox.log ---",
        _tail_log_text(APP_LOG_FILE),
        "",
        "--- Ostatnie wpisy dev-runner.log ---",
        _tail_log_text(launcher_log),
    ]
    return "\n".join(parts) + "\n"


def format_update_test_report(state: dict) -> str:
    if not state:
        return "METALBOX — RAPORT TESTU AKTUALIZACJI\nBrak aktywnego raportu.\n"

    changes = _functional_update_changes(state)

    has_blockers = any(
        str(item.get("note", "")).strip()
        or not bool(item.get("checked", False))
        for item in changes
    )
    ready_for_next = bool(state.get("ready_for_next")) and not has_blockers

    lines = [
        "METALBOX — RAPORT TESTU AKTUALIZACJI",
        f"Wersja: {state.get('old_version', '—')} -> {state.get('new_version', APP_VERSION)}",
        f"Tytuł: {state.get('title', 'Zmiany po aktualizacji')}",
        f"Utworzono: {state.get('updated_at', '—')}",
        f"Gotowy na następne zmiany: {'TAK' if ready_for_next else 'NIE'}",
        f"Zakończono test: {state.get('completed_at', '—')}",
        "",
    ]

    checked = 0
    problems = 0
    for index, item in enumerate(changes, start=1):
        note = str(item.get("note", "")).strip()
        ok = bool(item.get("checked", False)) and not note
        if ok:
            checked += 1
        if note:
            problems += 1

        if note:
            status = "DO POPRAWY"
        elif ok:
            status = "OK"
        else:
            status = "OCZEKUJE"

        lines.append(f"{index}. [{status}] {item.get('text', 'Punkt testu')}")
        if item.get("checked_at"):
            lines.append(f"   Sprawdzono: {item.get('checked_at')}")
        if note:
            lines.append(f"   UWAGA: {note}")

    lines.extend([
        "",
        f"Podsumowanie: {checked}/{len(changes)} OK • uwagi: {problems}",
        "",
        "Uwagi NIE są automatycznie wysyłane poza komputer.",
        "Raport można skopiować z panelu testów lub przekazać w paczce diagnostycznej.",
    ])
    return "\n".join(lines) + "\n"


def export_diagnostics(parent, config: "ClientConfig") -> Path | None:
    """Eksportuje diagnostykę jednym kliknięciem. Plik access.json jest celowo pomijany."""
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    destination = _desktop_directory() / f"Metalbox-diagnostyka-{stamp}.zip"
    launcher_log = LOG_DIR / "launcher.log"
    installed_file = LOCAL_DATA_ROOT / "installed.json"
    launcher_config = CONFIG_DIR / "launcher.json"

    installed = _safe_json(installed_file)
    launcher_settings = _safe_json(launcher_config)

    diagnostic_lines = [
        "METALBOX — DIAGNOSTYKA",
        f"Data: {datetime.now().isoformat(timespec='seconds')}",
        f"Wersja aplikacji: {APP_VERSION}",
        f"Python: {sys.version.split()[0]}",
        f"Platforma: {sys.platform}",
        f"LOCAL_DATA_ROOT: {LOCAL_DATA_ROOT}",
        "",
        "STANOWISKO",
        f"Serwer: {config.server_ip or 'nie ustawiono'}",
        f"Nazwa stanowiska: {config.station_name}",
        f"Tryb testowy: {config.test_mode}",
        f"Powrót po bezczynności: {config.inactivity_seconds} s",
        "",
        "LAUNCHER",
        f"Kanał: {launcher_settings.get('channel', 'brak danych')}",
        f"Tryb aktualizacji: {launcher_settings.get('update_mode', 'brak danych')}",
        f"Zainstalowana wersja: {installed.get('version', 'brak danych')}",
        f"Build: {installed.get('build', 'brak danych')}",
        f"Commit: {installed.get('commit', 'brak danych')}",
        "",
        "BAZA DEVELOPMENT",
        f"Plik: {DEV_DB_FILE}",
        f"Istnieje: {DEV_DB_FILE.exists()}",
        f"Rozmiar: {DEV_DB_FILE.stat().st_size if DEV_DB_FILE.exists() else 0} B",
        "",
        "BEZPIECZEŃSTWO",
        "Hasła i plik access.json NIE są dołączane do paczki.",
    ]

    try:
        app_log(f"Eksport diagnostyki do {destination}")
        with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("diagnostyka.txt", "\n".join(diagnostic_lines))

            if APP_LOG_FILE.exists():
                archive.write(APP_LOG_FILE, "logs/metalbox.log")
            if launcher_log.exists():
                archive.write(launcher_log, "logs/launcher.log")
            if installed_file.exists():
                archive.write(installed_file, "stan/installed.json")

            update_state = _safe_json(DEV_UPDATE_STATE_FILE)
            if update_state:
                archive.writestr(
                    "testy/update_state.json",
                    json.dumps(update_state, ensure_ascii=False, indent=2),
                )
                archive.writestr(
                    "testy/raport_testu.txt",
                    format_update_test_report(update_state),
                )

            # launcher.json nie zawiera haseł, ale filtrujemy tylko znane bezpieczne pola.
            safe_launcher = {
                "channel": launcher_settings.get("channel"),
                "update_mode": launcher_settings.get("update_mode"),
                "auto_launch": launcher_settings.get("auto_launch"),
                "autostart_windows": launcher_settings.get("autostart_windows"),
                "keep_backups": launcher_settings.get("keep_backups"),
            }
            archive.writestr(
                "stan/launcher.json",
                json.dumps(safe_launcher, ensure_ascii=False, indent=2),
            )

        mark_update_check("logs:export")
        QMessageBox.information(
            parent,
            "Logi zapisane",
            f"Gotowe. Paczka diagnostyczna została zapisana na Pulpicie:\n\n{destination.name}",
        )
        return destination
    except Exception as exc:
        app_log(f"Błąd eksportu diagnostyki: {exc}", "ERROR")
        QMessageBox.critical(
            parent,
            "Błąd eksportu",
            f"Nie udało się zapisać paczki diagnostycznej:\n{exc}",
        )
        return None


def load_dev_update_state() -> dict:
    try:
        data = json.loads(DEV_UPDATE_STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def save_dev_update_state(data: dict) -> None:
    DEV_ROOT.mkdir(parents=True, exist_ok=True)
    tmp = DEV_UPDATE_STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, DEV_UPDATE_STATE_FILE)


def refresh_update_test_panel() -> None:
    app = QApplication.instance()
    if app is None:
        return
    for widget in app.topLevelWidgets():
        panel = getattr(widget, "update_test_panel", None)
        if panel is not None:
            try:
                panel.refresh_from_disk()
            except RuntimeError:
                pass


def mark_update_check(trigger: str) -> bool:
    """Automatycznie zalicza punkt testu aktualizacji po wykonaniu realnej czynności."""
    state = load_dev_update_state()
    if (
        not state
        or str(state.get("new_version", "")) != APP_VERSION
        or bool(state.get("ready_for_next", False))
    ):
        return False

    changes = state.get("changes", [])
    if not isinstance(changes, list):
        return False

    changed = False
    for item in changes:
        if str(item.get("trigger", "")) != trigger:
            continue
        if str(item.get("note", "")).strip():
            continue
        if bool(item.get("checked", False)):
            continue

        item["checked"] = True
        item["problem"] = False
        item["checked_at"] = datetime.now().isoformat(timespec="seconds")
        changed = True

    if changed:
        save_dev_update_state(state)
        app_log(f"Automatycznie zaliczono test aktualizacji: {trigger}")
        refresh_update_test_panel()
    return changed


class UpdateChecklistPanel(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.state = load_dev_update_state()
        self.rows: list[dict] = []
        self.collapsed = True

        root = QVBoxLayout(self)
        root.setContentsMargins(sp(12), sp(8), sp(12), sp(8))
        root.setSpacing(sp(6))

        header = QHBoxLayout()
        self.title_label = QLabel("Test zmian po aktualizacji")
        self.title_label.setObjectName("updatePanelTitle")
        header.addWidget(self.title_label)

        self.progress_label = QLabel()
        self.progress_label.setObjectName("hint")
        header.addWidget(self.progress_label)
        header.addStretch(1)

        self.pending_only = QCheckBox("Tylko oczekujące / uwagi")
        self.pending_only.setChecked(True)
        self.pending_only.stateChanged.connect(self.refresh_from_disk)
        header.addWidget(self.pending_only)

        copy_btn = QPushButton("Kopiuj raport + logi")
        copy_btn.setObjectName("secondary")
        copy_btn.clicked.connect(self._copy_report)
        header.addWidget(copy_btn)

        self.collapse_btn = QPushButton("Schowaj")
        self.collapse_btn.setObjectName("secondary")
        self.collapse_btn.clicked.connect(self._toggle_collapsed)
        header.addWidget(self.collapse_btn)

        self.ready_btn = QPushButton("Gotowy na następne zmiany")
        self.ready_btn.setObjectName("primary")
        self.ready_btn.clicked.connect(self._finish_cycle)
        header.addWidget(self.ready_btn)

        root.addLayout(header)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        body = QWidget()
        self.body_layout = QVBoxLayout(body)
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(sp(6))
        self.scroll.setWidget(body)
        root.addWidget(self.scroll)

        self.refresh_from_disk()
        # Domyślnie wąski pasek: nie zasłania pulpitu produkcyjnego.
        # Rozwinięcie pozostaje dostępne przyciskiem „Pokaż”.
        self.scroll.hide()
        self.collapse_btn.setText("Pokaż")
        self.setFixedHeight(sp(50))

    def _clear_rows(self) -> None:
        self.rows.clear()
        while self.body_layout.count():
            item = self.body_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _add_check_row(self, index: int, item: dict) -> None:
        frame = QFrame()
        frame.setObjectName("updateCheckRow")
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(sp(10), sp(7), sp(10), sp(7))
        layout.setSpacing(sp(8))

        checkbox = QCheckBox(str(item.get("text", "Punkt testu")))
        checkbox.stateChanged.connect(
            lambda state, i=index: self._toggle_change(i, bool(state))
        )
        layout.addWidget(checkbox, 1)

        status = QLabel("OCZEKUJE")
        status.setFixedWidth(sp(92))
        layout.addWidget(status)

        note = QLineEdit()
        note.setPlaceholderText("Uwaga / problem…")
        note.setText(str(item.get("note", "")))
        note.setMinimumWidth(sp(300))
        note.editingFinished.connect(
            lambda i=index, field=note: self._save_note(i, field.text())
        )
        layout.addWidget(note, 1)

        self.body_layout.addWidget(frame)
        self.rows.append(
            {
                "index": index,
                "checkbox": checkbox,
                "status": status,
                "note": note,
            }
        )

    def _progress_text(self) -> str:
        changes = _functional_update_changes(self.state)
        if not changes:
            return "0 / 0"

        checked = sum(
            1
            for item in changes
            if bool(item.get("checked", False))
            and not str(item.get("note", "")).strip()
        )
        problems = sum(
            1 for item in changes if str(item.get("note", "")).strip()
        )
        pending = len(changes) - checked - problems
        return (
            f"OK {checked}/{len(changes)}"
            f" • oczekuje {pending}"
            f" • uwagi {problems}"
        )

    def refresh_from_disk(self, *_args) -> None:
        state = load_dev_update_state()
        if not state:
            return
        self.state = state

        old_version = str(state.get("old_version", "—"))
        new_version = str(state.get("new_version", APP_VERSION))
        self.title_label.setText(
            f"TEST ZMIAN  {old_version} → {new_version}"
        )
        self.progress_label.setText(self._progress_text())

        functional_changes = _functional_update_changes(state)
        blockers = [
            item
            for item in functional_changes
            if (
                str(item.get("note", "")).strip()
                or not bool(item.get("checked", False))
            )
        ]
        self.ready_btn.setEnabled(not blockers)
        self.ready_btn.setToolTip(
            ""
            if not blockers
            else "Najpierw zakończ wszystkie oczekujące punkty i usuń uwagi."
        )

        changes = state.get("changes", [])
        if not isinstance(changes, list):
            changes = []

        indexed = [
            pair
            for pair in enumerate(changes)
            if not _is_update_control_item(pair[1])
        ]
        indexed.sort(
            key=lambda pair: (
                0 if str(pair[1].get("note", "")).strip() else
                1 if not bool(pair[1].get("checked", False)) else
                2,
                pair[0],
            )
        )

        if self.pending_only.isChecked():
            indexed = [
                pair
                for pair in indexed
                if (
                    str(pair[1].get("note", "")).strip()
                    or not bool(pair[1].get("checked", False))
                )
            ]

        self._clear_rows()

        if not indexed:
            empty = QLabel(
                "Brak oczekujących punktów. Możesz zakończyć test albo wyłączyć filtr."
            )
            empty.setObjectName("checkOk")
            self.body_layout.addWidget(empty)
        else:
            for index, item in indexed:
                self._add_check_row(index, item)

        self.body_layout.addStretch(1)

        for row in self.rows:
            index = int(row["index"])
            item = changes[index]
            checked = bool(item.get("checked", False))
            problem = bool(str(item.get("note", "")).strip())

            checkbox = row["checkbox"]
            checkbox.blockSignals(True)
            checkbox.setChecked(checked and not problem)
            checkbox.blockSignals(False)

            status = row["status"]
            if problem:
                status.setText("DO POPRAWY")
                status.setObjectName("checkProblem")
            elif checked:
                status.setText("OK")
                status.setObjectName("checkOk")
            else:
                status.setText("OCZEKUJE")
                status.setObjectName("checkWaiting")
            status.style().unpolish(status)
            status.style().polish(status)

    def _toggle_change(self, index: int, checked: bool) -> None:
        state = load_dev_update_state()
        changes = state.get("changes", [])
        if not isinstance(changes, list) or not (0 <= index < len(changes)):
            return

        item = changes[index]
        note = str(item.get("note", "")).strip()
        if checked and note:
            QMessageBox.information(
                self,
                "Punkt ma uwagę",
                "Usuń uwagę albo pozostaw punkt jako DO POPRAWY.",
            )
            self.refresh_from_disk()
            return

        item["checked"] = checked
        item["problem"] = bool(note)
        item["checked_at"] = (
            datetime.now().isoformat(timespec="seconds") if checked else None
        )
        save_dev_update_state(state)
        self.refresh_from_disk()

    def _save_note(self, index: int, text: str) -> None:
        state = load_dev_update_state()
        changes = state.get("changes", [])
        if not isinstance(changes, list) or not (0 <= index < len(changes)):
            return

        item = changes[index]
        note = text.strip()
        item["note"] = text
        item["problem"] = bool(note)
        if note:
            item["checked"] = False
            item["checked_at"] = None
        save_dev_update_state(state)
        app_log(
            f"Zapisano uwagę testową dla punktu {item.get('id', index)}: "
            f"{'tak' if note else 'usunięto'}"
        )
        if note:
            mark_update_check("update_panel:note")
        self.refresh_from_disk()

    def flush_notes(self) -> None:
        for row in list(self.rows):
            try:
                self._save_note(
                    int(row["index"]),
                    str(row["note"].text()),
                )
            except RuntimeError:
                pass

    def _copy_report(self) -> None:
        self.flush_notes()
        state = load_dev_update_state()
        QApplication.clipboard().setText(format_update_report_with_logs(state))
        mark_update_check("update_panel:copy_report_logs")
        QMessageBox.information(
            self,
            "Raport i logi skopiowane",
            "Raport testu wraz z końcówką logów Metalbox i MetalboxDev jest w schowku. "
            "Możesz wkleić całość bezpośrednio do czatu.",
        )

    def _finish_cycle(self) -> None:
        self.flush_notes()
        state = load_dev_update_state()
        changes = _functional_update_changes(state)

        problems = sum(
            1 for item in changes if str(item.get("note", "")).strip()
        )
        pending = sum(
            1
            for item in changes
            if (
                not bool(item.get("checked", False))
                and not str(item.get("note", "")).strip()
            )
        )

        if pending or problems:
            QMessageBox.warning(
                self,
                "Test nie jest zakończony",
                "Nie można oznaczyć aktualizacji jako gotowej.\n\n"
                f"Oczekujące: {pending}\n"
                f"Uwagi / do poprawy: {problems}\n\n"
                "Zakończ wszystkie punkty testu i usuń uwagi przed przejściem dalej.",
            )
            app_log(
                "Zablokowano zakończenie testu aktualizacji: "
                f"uwagi={problems}, oczekujące={pending}."
            )
            return

        message = (
            f"Zakończyć test tej aktualizacji?\n\n"
            f"Oczekujące: {pending}\nUwagi / do poprawy: {problems}\n\n"
            "Po zatwierdzeniu wynik zostanie zapisany, a finalny raport "
            "zostanie automatycznie skopiowany do schowka."
        )
        answer = QMessageBox.question(
            self,
            "Gotowy na następne zmiany",
            message,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        state = load_dev_update_state()
        changes = _functional_update_changes(state)
        problems = sum(
            1 for item in changes if str(item.get("note", "")).strip()
        )
        pending = sum(
            1
            for item in changes
            if (
                not bool(item.get("checked", False))
                and not str(item.get("note", "")).strip()
            )
        )

        state["ready_for_next"] = True
        state["completed_at"] = datetime.now().isoformat(timespec="seconds")
        state["completed_with_problems"] = problems
        state["completed_with_pending"] = pending
        save_dev_update_state(state)

        final_report = format_update_report_with_logs(state)
        QApplication.clipboard().setText(final_report)

        app_log(
            f"Zakończono cykl testów aktualizacji: "
            f"uwagi={problems}, oczekujące={pending}. "
            "Finalny raport skopiowano do schowka."
        )

        QMessageBox.information(
            self,
            "Test zakończony",
            "Test został zamknięty. Finalny raport z wynikiem "
            "„Gotowy na następne zmiany: TAK” jest już w schowku.",
        )

        window = self.window()
        self.hide()
        positioner = getattr(window, "_position_update_test_panel", None)
        if callable(positioner):
            positioner()

    def _toggle_collapsed(self) -> None:
        self.collapsed = not self.collapsed
        self.scroll.setVisible(not self.collapsed)
        self.collapse_btn.setText("Pokaż" if self.collapsed else "Schowaj")
        mark_update_check("update_panel:collapse")

        height = sp(50) if self.collapsed else sp(240)
        self.setFixedHeight(height)

        window = self.window()
        positioner = getattr(window, "_position_update_test_panel", None)
        if callable(positioner):
            positioner()



def _derive_password_hash(password: str, salt: bytes, iterations: int = 240_000) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


def _load_access_record() -> dict:
    try:
        return json.loads(ACCESS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}


def _save_access_record(password: str) -> None:
    salt = secrets.token_bytes(16)
    iterations = 240_000
    digest = _derive_password_hash(password, salt, iterations)
    payload = {
        "schema": 1,
        "iterations": iterations,
        "salt": base64.b64encode(salt).decode("ascii"),
        "hash": base64.b64encode(digest).decode("ascii"),
    }
    tmp = ACCESS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, ACCESS_FILE)


def _verify_password(password: str) -> bool:
    record = _load_access_record()
    try:
        salt = base64.b64decode(record["salt"])
        expected = base64.b64decode(record["hash"])
        iterations = int(record.get("iterations", 240_000))
    except (KeyError, ValueError, TypeError):
        return False
    actual = _derive_password_hash(password, salt, iterations)
    return hmac.compare_digest(actual, expected)


def ensure_access_password(parent=None) -> bool:
    if not ACCESS_FILE.exists():
        while True:
            first, ok = QInputDialog.getText(
                parent,
                "Metalbox — ustaw hasło",
                "Ustaw hasło dostępu do Metalbox:",
                QLineEdit.Password,
            )
            if not ok:
                return False
            first = first.strip()
            if len(first) < 6:
                QMessageBox.warning(
                    parent,
                    "Za krótkie hasło",
                    "Hasło musi mieć co najmniej 6 znaków.",
                )
                continue

            second, ok = QInputDialog.getText(
                parent,
                "Metalbox — potwierdź hasło",
                "Powtórz hasło:",
                QLineEdit.Password,
            )
            if not ok:
                return False
            if first != second:
                QMessageBox.warning(
                    parent,
                    "Hasła różnią się",
                    "Wpisane hasła nie są takie same.",
                )
                continue

            _save_access_record(first)
            app_log("Ustawiono hasło dostępu do aplikacji.")
            QMessageBox.information(
                parent,
                "Hasło zapisane",
                "Hasło dostępu zostało ustawione.",
            )
            return True

    attempts = 0
    while attempts < 5:
        password, ok = QInputDialog.getText(
            parent,
            "Metalbox — dostęp",
            "Podaj hasło:",
            QLineEdit.Password,
        )
        if not ok:
            return False
        if _verify_password(password):
            app_log("Poprawne uwierzytelnienie hasłem.")
            return True
        attempts += 1
        app_log(f"Błędne hasło — próba {attempts}/5.", "WARN")
        QMessageBox.warning(
            parent,
            "Błędne hasło",
            f"Nieprawidłowe hasło. Pozostało prób: {5 - attempts}.",
        )

    QMessageBox.critical(
        parent,
        "Dostęp zablokowany",
        "Przekroczono liczbę prób. Uruchom Metalbox ponownie.",
    )
    return False


def scaled_stylesheet(css: str) -> str:
    return re.sub(
        r"(\d+)px",
        lambda match: f"{sp(int(match.group(1)))}px",
        css,
    )

QUALITY_REASON_LABELS = {
    "NIEZGODNY_WYMIAR": "Niezgodny wymiar",
    "USZKODZENIE_POWIERZCHNI": "Uszkodzenie powierzchni / rysa",
    "BLAD_ZGRZEWU": "Błąd zgrzewu",
    "BLAD_SPAWANIA": "Błąd spawania",
    "BLAD_GIECIA": "Błąd gięcia",
    "BLAD_CIECIA": "Błąd cięcia",
    "BLAD_MALOWANIA": "Błąd malowania",
    "USZKODZENIE_MECHANICZNE": "Uszkodzenie mechaniczne",
    "INNE": "Inne",
}

DEPARTMENTS = [
    "Gilotyna",
    "Laser",
    "Giętarki",
    "Spawalnia",
    "Zgrzewarki",
    "Przygotowanie produkcji",
    "Malarnia",
    "Pakownia",
    "Warsztat mechaniczny (przyg. produkcji)",
    "Magazyn",
]

ORDERS = [
    {
        "code": "ZL-740",
        "client": "Sorta",
        "deadline": "18.10.2026",
        "priority": "WYSOKI",
        "status": "W TRAKCIE",
        "ready": 31,
        "progress": 58,
        "positions": [
            ("1.435.135", "SC600 RP Sorta", 65),
            ("1.325.68", "SC400 RP Sorta", 120),
            ("1.380.100", "SC900 RP Sorta", 40),
            ("1.435.68", "SC500 RP Sorta", 375),
            ("1.380.68", "SC200 RP Sorta", 1800),
        ],
    },
    {
        "code": "ZL-763",
        "client": "Elimger",
        "deadline": "08.10.2026",
        "priority": "NORMALNY",
        "status": "W TRAKCIE",
        "ready": 71,
        "progress": 79,
        "positions": [("1.330.50", "Elimger", 864)],
    },
    {
        "code": "ZL-781",
        "client": "DELKER",
        "deadline": "15.10.2026",
        "priority": "NORMALNY",
        "status": "WSTRZYMANE",
        "ready": 17,
        "progress": 39,
        "positions": [("2.510.240", "DELKER", 48)],
    },
    {
        "code": "ZL-785",
        "client": "WIST",
        "deadline": "16.10.2026",
        "priority": "NORMALNY",
        "status": "W TRAKCIE",
        "ready": 64,
        "progress": 82,
        "positions": [("1.380.68", "WIST", 50)],
    },
]

PRODUCTS = [
    ("1.435.135", "SC600 RP Sorta", "RAL 7042", "5 operacji", "Aktywny"),
    ("1.330.50", "Elimger", "RAL 3020DS", "5 operacji", "Aktywny"),
    ("1.436.70", "VC", "RAL 5010", "5 operacji", "Aktywny"),
    ("1.622.59", "VW", "RAL 7012", "5 operacji", "Aktywny"),
    ("1.380.68", "SC200 RP Sorta", "RAL 9005/7042", "5 operacji", "Aktywny"),
]

EMPLOYEES = [
    ("Jan Kowalski", "Zgrzewarki", "Zgrzewacz", "Brygadzista", "jan.kowalski@metalbox.pl", "Aktywny"),
    ("Piotr Nowak", "Zgrzewarki", "Zgrzewacz", "Pracownik", "", "Aktywny"),
    ("Anna Wiśniewska", "Malarnia", "Malarz", "Pracownik", "", "Aktywny"),
    ("Marek Zieliński", "Kierownictwo", "Planowanie", "Kierownik", "marek.zielinski@metalbox.pl", "Aktywny"),
]

QUALITY_ROWS = [
    ("30.09", "ZL-740", "Zgrzewarki", "SC600", "12", "Do poprawki", "Jan Kowalski"),
    ("30.09", "ZL-763", "Malarnia", "Elimger", "5", "Wstrzymane", "Anna Wiśniewska"),
    ("29.09", "ZL-781", "Pakownia", "DELKER", "2", "Złom", "Piotr Nowak"),
]


class OrderHistoryDialog(QDialog):
    def __init__(self, store: MetalboxStore, code: str, parent=None):
        super().__init__(parent)
        self.store = store
        self.code = code
        self.setWindowTitle(f"Historia {code}")
        self.setModal(True)
        self.setMinimumSize(sp(980), sp(560))

        root = QVBoxLayout(self)
        root.setContentsMargins(sp(20), sp(18), sp(20), sp(18))
        root.setSpacing(sp(12))

        root.addWidget(section_heading(
            f"Historia {code}",
            "Zdarzenia zapisane w audit_events — najnowsze na górze.",
        ))

        events = self.store.list_audit_events(
            entity_type="order",
            entity_id=code,
            limit=300,
        )

        rows = []
        action_labels = {
            "seed_created": "Utworzono dane Development",
            "order_opened": "Otwarto zlecenie",
            "operation_status_changed": "Zmieniono status operacji",
            "good_quantity_added": "Dodano dobrą ilość",
            "order_created": "Utworzono zlecenie",
            "order_updated": "Zaktualizowano zlecenie",
            "session_started": "Rozpoczęto sesję produkcyjną",
            "session_paused": "Wstrzymano sesję",
            "session_resumed": "Wznowiono sesję",
            "session_finished": "Zakończono sesję",
            "session_worker_joined": "Pracownik dołączył do sesji",
            "session_worker_left": "Pracownik zakończył udział w sesji",
            "quality_reported": "Zgłoszono zdarzenie jakościowe",
            "rework_status_changed": "Zmieniono status poprawki",
        }

        for event in events:
            occurred_at = str(event.get("occurred_at", ""))
            try:
                dt = datetime.fromisoformat(occurred_at)
                occurred_at = dt.strftime("%d.%m.%Y %H:%M:%S")
            except ValueError:
                pass

            action = str(event.get("action", ""))
            payload = event.get("payload", {})
            payload_text = json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
            )

            rows.append([
                occurred_at,
                str(event.get("actor", "—")),
                action_labels.get(action, action),
                payload_text,
            ])

        table = compact_table(
            ["Czas", "Użytkownik", "Akcja", "Dane"],
            rows,
            [165, 180, 240, 500],
            390,
        )
        root.addWidget(table)

        footer = QHBoxLayout()
        count = QLabel(f"{len(rows)} zdarzeń")
        count.setObjectName("hint")
        footer.addWidget(count)
        footer.addStretch(1)

        close = QPushButton("Zamknij")
        close.setObjectName("primary")
        close.clicked.connect(self.accept)
        footer.addWidget(close)
        root.addLayout(footer)


@dataclass
class ClientConfig:
    server_ip: str = ""
    station_name: str = "Stanowisko produkcyjne"
    inactivity_seconds: int = 90
    configured: bool = False
    test_mode: bool = False
    lan: bool = False

    @classmethod
    def load(cls) -> "ClientConfig":
        if not CONFIG_FILE.exists():
            return cls()
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            station_name = str(
                data.get("station_name", "Stanowisko produkcyjne")
            )
            if station_name == "TEST — wydmuszka":
                station_name = "TEST — Development"
            return cls(
                server_ip=str(data.get("server_ip", "")),
                station_name=station_name,
                inactivity_seconds=int(data.get("inactivity_seconds", 90)),
                configured=bool(data.get("configured", False)),
                test_mode=bool(data.get("test_mode", False)),
                lan=bool(data.get("lan", False)),
            )
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self) -> None:
        CONFIG_FILE.write_text(
            json.dumps(
                {
                    "server_ip": self.server_ip,
                    "station_name": self.station_name,
                    "inactivity_seconds": self.inactivity_seconds,
                    "configured": True,
                    "test_mode": self.test_mode,
                    "lan": self.lan,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


@dataclass
class DevViewState:
    role: str = "KIEROWNIK"
    department: str = "Zgrzewarki"

    @classmethod
    def load(cls) -> "DevViewState":
        try:
            data = json.loads(DEV_VIEW_STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return cls()

        role = str(data.get("role", "KIEROWNIK")).strip().upper()
        if role not in {"PRACOWNIK", "BRYGADZISTA", "KIEROWNIK", "ADMIN"}:
            role = "KIEROWNIK"

        department = str(data.get("department", "Zgrzewarki")).strip()
        if department not in DEPARTMENTS:
            department = "Zgrzewarki"

        return cls(role=role, department=department)

    def save(self) -> None:
        DEV_VIEW_STATE_FILE.write_text(
            json.dumps(
                {
                    "role": self.role,
                    "department": self.department,
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    @property
    def management(self) -> bool:
        return self.role in {"KIEROWNIK", "ADMIN"}


def mock_message(parent, title: str = "Metalbox Development") -> None:
    QMessageBox.information(
        parent,
        title,
        "Interfejs tej funkcji jest przygotowany.\n"
        "Logika biznesowa zostanie podłączona w kolejnych etapach Development.",
    )


def display_date(value: str) -> str:
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%d.%m.%Y")
    except (TypeError, ValueError):
        return value or "—"


def section_heading(title: str, note: str = "") -> QWidget:
    wrapper = QWidget()
    layout = QVBoxLayout(wrapper)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(sp(2))

    title_label = QLabel(title)
    title_label.setObjectName("sectionHeader")
    layout.addWidget(title_label)

    if note:
        note_label = QLabel(note)
        note_label.setObjectName("hint")
        note_label.setWordWrap(True)
        layout.addWidget(note_label)

    return wrapper


def card(title: str, value: str = "", note: str = "", width: int = 220) -> QFrame:
    frame = QFrame()
    frame.setObjectName("card")
    frame.setFixedWidth(sp(width))
    frame.setMinimumHeight(sp(112))
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(sp(16), sp(13), sp(16), sp(13))
    layout.setSpacing(sp(5))

    label = QLabel(title.upper())
    label.setObjectName("cardTitle")
    layout.addWidget(label)

    if value:
        val = QLabel(value)
        val.setObjectName("cardValue")
        layout.addWidget(val)

    if note:
        hint = QLabel(note)
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        layout.addWidget(hint)

    layout.addStretch(1)
    return frame


def compact_table(headers: list[str], rows: list[list[str]], widths: list[int], height: int | None = None) -> QTableWidget:
    table = QTableWidget(len(rows), len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().setVisible(False)
    table.setAlternatingRowColors(True)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.setSelectionMode(QAbstractItemView.SingleSelection)
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setFocusPolicy(Qt.NoFocus)
    table.setWordWrap(False)
    table.setShowGrid(False)

    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.Fixed)
    header.setFixedHeight(sp(38))
    header.setHighlightSections(False)

    scaled_widths = [sp(width) for width in widths]
    for column, width in enumerate(scaled_widths):
        table.setColumnWidth(column, width)

    green_terms = {"AKTYWNY", "AKTYWNE", "GOTOWE", "ZAKOŃCZONE", "ZGOTOWE", "DOSTĘPNE"}
    yellow_terms = {"WSTRZYMANE", "WYSOKI", "CZĘŚCIOWO GOTOWE", "PLANOWANY", "DO POPRAWKI"}
    red_terms = {"BŁĄD", "ZŁOM", "OPÓŹNIONE", "ALARM", "KRYTYCZNY"}

    for row_index, row in enumerate(rows):
        table.setRowHeight(row_index, sp(38))
        for column_index, value in enumerate(row):
            item = QTableWidgetItem(str(value))
            normalized = str(value).strip().upper()
            if normalized in green_terms:
                item.setForeground(QColor("#67dc8e"))
            elif normalized in yellow_terms:
                item.setForeground(QColor("#e4bd68"))
            elif normalized in red_terms:
                item.setForeground(QColor("#eb7373"))
            table.setItem(row_index, column_index, item)

    total_width = sum(scaled_widths) + sp(24)
    table.setMinimumWidth(min(total_width, sp(1480)))
    table.setMaximumWidth(total_width)
    if height:
        table.setFixedHeight(sp(height))
    return table


class ConnectionDialog(QDialog):
    def __init__(self, config: ClientConfig, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Metalbox — konfiguracja połączenia")
        self.setModal(True)
        self.setFixedWidth(sp(590))
        self.use_test_mode = False
        self.remote = None

        self.ip_edit = QLineEdit(config.server_ip)
        self.ip_edit.setPlaceholderText("np. 192.168.1.20")
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.Password)
        self.password_edit.setPlaceholderText("Klucz konta LAN")
        self.station_edit = QLineEdit(config.station_name)
        self.timeout_spin = QSpinBox()
        self.timeout_spin.setRange(30, 1800)
        self.timeout_spin.setSuffix(" s")
        self.timeout_spin.setValue(config.inactivity_seconds)

        form = QFormLayout()
        form.setHorizontalSpacing(sp(18))
        form.setVerticalSpacing(sp(12))
        form.addRow("IP / nazwa serwera:", self.ip_edit)
        form.addRow("Klucz konta LAN:", self.password_edit)
        form.addRow("Nazwa stanowiska:", self.station_edit)
        form.addRow("Powrót po bezczynności:", self.timeout_spin)

        note = QLabel(
            "Tryb testowy korzysta z lokalnej bazy Development. Do LAN potrzebny jest klucz "
            "konta oraz plik server.crt z serwera w %LOCALAPPDATA%\\Metalbox\\config. "
            "Klucz nie jest zapisywany na dysku."
        )
        note.setWordWrap(True)
        note.setObjectName("hint")

        test_connection = QPushButton("Test połączenia")
        test_connection.clicked.connect(self._test_connection)
        test_mode = QPushButton("Tryb testowy")
        test_mode.setObjectName("ghostGreen")
        test_mode.clicked.connect(self._accept_test_mode)
        save = QPushButton("Połącz LAN")
        save.setObjectName("primary")
        save.clicked.connect(self._accept)

        buttons = QHBoxLayout()
        buttons.addWidget(test_connection)
        buttons.addWidget(test_mode)
        buttons.addStretch(1)
        buttons.addWidget(save)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(sp(24), sp(22), sp(24), sp(22))
        layout.addWidget(QLabel("<h2>Połączenie z serwerem Metalbox</h2>"))
        layout.addLayout(form)
        layout.addSpacing(sp(8))
        layout.addWidget(note)
        layout.addSpacing(sp(8))
        layout.addLayout(buttons)

    def _validate(self) -> bool:
        if not self.ip_edit.text().strip():
            QMessageBox.warning(self, "Brak IP", "Wpisz IP lub nazwę serwera.")
            return False
        if not self.password_edit.text():
            QMessageBox.warning(self, "Brak hasła", "Wpisz klucz konta.")
            return False
        return True

    def _connect_server(self):
        if not self._validate():
            return None
        try:
            from lan_client import RemoteStore
            return RemoteStore(self.ip_edit.text(), self.password_edit.text(), CONFIG_DIR / "server.crt")
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Brak połączenia LAN", str(exc))
            return None

    def _test_connection(self):
        result = self._connect_server()
        if result:
            QMessageBox.information(self, "Połączono", result.identity["name"] + " • " + result.identity["role"])

    def _accept_test_mode(self) -> None:
        self.use_test_mode = True
        self.ip_edit.setText("127.0.0.1")
        self.station_edit.setText("TEST — Development")
        self.password_edit.setText("test")
        self.accept()

    def _accept(self) -> None:
        self.use_test_mode = False
        self.remote = self._connect_server()
        if self.remote is not None:
            self.accept()


class Header(QWidget):
    def __init__(self, title: str, go_home: Callable, subtitle: str = ""):
        super().__init__()
        self.setMaximumWidth(sp(1680))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        titles = QVBoxLayout()
        title_label = QLabel(title)
        title_label.setObjectName("pageTitle")
        titles.addWidget(title_label)
        if subtitle:
            sub = QLabel(subtitle)
            sub.setObjectName("hint")
            sub.setWordWrap(True)
            sub.setMaximumWidth(sp(1050))
            titles.addWidget(sub)

        back = QPushButton("←  Pulpit główny")
        back.setObjectName("secondary")
        back.setMinimumWidth(sp(150))
        back.setFixedHeight(sp(38))
        back.clicked.connect(go_home)

        layout.addLayout(titles)
        layout.addStretch(1)

        self.version_label = QLabel(version_status_text())
        self.version_label.setObjectName("versionChip")
        layout.addWidget(self.version_label)

        self.version_age_timer = QTimer(self)
        self.version_age_timer.timeout.connect(
            lambda: self.version_label.setText(version_status_text())
        )
        self.version_age_timer.start(1000)
        layout.addSpacing(sp(8))
        layout.addWidget(back)


class PageBase(QWidget):
    def __init__(self, title: str, go_home: Callable, subtitle: str = ""):
        super().__init__()
        outer = QHBoxLayout(self)
        outer.setContentsMargins(sp(22), sp(18), sp(22), sp(18))

        self.content = QWidget()
        self.content.setMaximumWidth(sp(1680))
        self.root = QVBoxLayout(self.content)
        self.root.setContentsMargins(0, 0, 0, 0)
        self.root.setSpacing(sp(14))
        self.root.addWidget(Header(title, go_home, subtitle))

        separator = QFrame()
        separator.setObjectName("pageSeparator")
        separator.setFixedHeight(sp(1))
        self.root.addWidget(separator)

        # Zawartość wykorzystuje dostępną szerokość ekranu. Nie dzielimy jej
        # przez boczne stretch-e, które wcześniej zwężały widok do ok. 1/3.
        outer.addWidget(self.content, 1, Qt.AlignTop | Qt.AlignHCenter)


class QualityReportDialog(QDialog):
    def __init__(
        self,
        store: MetalboxStore,
        *,
        code: str | None = None,
        department: str | None = None,
        order_item_id: int | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.store = store
        self.fixed_code = code
        self.fixed_department = department
        self.fixed_order_item_id = order_item_id
        self.saved = False

        self.setWindowTitle("Zgłoszenie jakości")
        self.setModal(True)
        self.setMinimumSize(sp(760), sp(610))

        root = QVBoxLayout(self)
        root.setContentsMargins(sp(20), sp(18), sp(20), sp(18))
        root.setSpacing(sp(12))
        root.addWidget(
            section_heading(
                "Zgłoszenie jakości",
                "Brak, poprawka lub złom nie przechodzą dalej jako dobra sztuka.",
            )
        )

        form_frame = QFrame()
        form_frame.setObjectName("panel")
        form = QFormLayout(form_frame)
        form.setContentsMargins(sp(16), sp(14), sp(16), sp(14))
        form.setHorizontalSpacing(sp(16))
        form.setVerticalSpacing(sp(10))

        self.order_combo = QComboBox()
        orders = self.store.list_orders()
        if not code:
            self.order_combo.addItem("— wybierz ZL —", "")
        for order in orders:
            order_code = str(order["code"])
            self.order_combo.addItem(order_code, order_code)
        if code:
            index = self.order_combo.findData(code)
            if index >= 0:
                self.order_combo.setCurrentIndex(index)
            self.order_combo.setEnabled(False)
        form.addRow("1. Zlecenie:", self.order_combo)

        self.item_combo = QComboBox()
        form.addRow("2. Pozycja / produkt:", self.item_combo)

        self.department_combo = QComboBox()
        form.addRow("3. Dział zgłoszenia:", self.department_combo)

        self.kind_combo = QComboBox()
        self.kind_combo.addItems(["BRAK", "POPRAWKA", "ZŁOM"])
        form.addRow("4. Typ:", self.kind_combo)

        self.reporter_combo = QComboBox()
        form.addRow("5. Zgłaszający:", self.reporter_combo)

        self.rework_target_label = QLabel("6. Cofnij do etapu:")
        self.rework_target_combo = QComboBox()
        form.addRow(self.rework_target_label, self.rework_target_combo)

        self.rework_help_label = QLabel()
        self.rework_help_label.setWordWrap(True)
        self.rework_help_label.setObjectName("hint")
        form.addRow("", self.rework_help_label)

        self.quantity_spin = QSpinBox()
        self.quantity_spin.setRange(1, 1_000_000)
        self.quantity_spin.setSuffix(" szt.")
        form.addRow("7. Ilość:", self.quantity_spin)

        self.reason_combo = QComboBox()
        for code in QUALITY_REASON_CODES:
            self.reason_combo.addItem(
                QUALITY_REASON_LABELS.get(code, code),
                code,
            )
        form.addRow("8. Przyczyna:", self.reason_combo)

        self.note_edit = QLineEdit()
        self.note_edit.setPlaceholderText("Opcjonalna uwaga")
        form.addRow("9. Uwagi:", self.note_edit)

        self.capacity_label = QLabel()
        self.capacity_label.setObjectName("hint")
        form.addRow("Dostępne:", self.capacity_label)

        self.session_label = QLabel()
        self.session_label.setObjectName("hint")
        form.addRow("Sesja:", self.session_label)

        root.addWidget(form_frame)

        instruction = QLabel(
            "Dla POPRAWKI wybierasz wcześniejszy etap, na którym element ma zostać naprawiony. "
            "Przykład testowy: ZL-740 → Zgrzewarki → POPRAWKA → Giętarki."
        )
        instruction.setObjectName("hint")
        instruction.setWordWrap(True)
        root.addWidget(instruction)

        footer = QHBoxLayout()
        footer.addStretch(1)

        cancel = QPushButton("Anuluj")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)

        self.save_button = QPushButton("Zapisz zgłoszenie")
        self.save_button.setObjectName("primary")
        self.save_button.clicked.connect(self._save)
        footer.addWidget(self.save_button)
        root.addLayout(footer)

        self._refresh_items_for_order()
        if order_item_id is not None:
            item_index = self.item_combo.findData(int(order_item_id))
            if item_index >= 0:
                self.item_combo.setCurrentIndex(item_index)
                self.item_combo.setEnabled(False)
        self._refresh_departments_for_order()
        if department:
            self.department_combo.setCurrentText(department)
            self.department_combo.setEnabled(False)

        self.order_combo.currentTextChanged.connect(self._on_order_changed)
        self.item_combo.currentTextChanged.connect(self._on_item_changed)
        self.department_combo.currentTextChanged.connect(self._on_department_changed)
        self.kind_combo.currentTextChanged.connect(self._on_kind_changed)
        self.rework_target_combo.currentTextChanged.connect(
            self._on_rework_target_changed
        )
        self.quantity_spin.valueChanged.connect(self._on_quantity_changed)
        self.reporter_combo.currentIndexChanged.connect(
            self._on_reporter_changed
        )
        self.reason_combo.currentIndexChanged.connect(
            lambda _index: mark_update_check("quality:reason_selected")
        )

        self._refresh_context()
        mark_update_check("quality:dialog_open")

    def _context(self) -> tuple[str, str]:
        return (
            str(self.order_combo.currentData() or "").strip(),
            str(self.department_combo.currentData() or "").strip(),
        )

    def _selected_item_id(self) -> int | None:
        value = self.item_combo.currentData()
        if value in (None, ""):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _selected_reporter_id(self) -> int | None:
        value = self.reporter_combo.currentData()
        if value in (None, ""):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _refresh_items_for_order(self) -> None:
        code = str(self.order_combo.currentData() or "").strip()
        current = self._selected_item_id()

        self.item_combo.blockSignals(True)
        self.item_combo.clear()
        self.item_combo.addItem("— wybierz pozycję produktu —", "")

        if code:
            order = self.store.get_order(code)
            if order:
                for item in order.get("items", []):
                    item_id = int(item["id"])
                    label = (
                        f'{int(item["position_no"])}. {item["symbol"]} • '
                        f'{item["name"]} • {int(item["quantity"])} szt.'
                    )
                    self.item_combo.addItem(label, item_id)

        if current is not None:
            index = self.item_combo.findData(current)
            if index >= 0:
                self.item_combo.setCurrentIndex(index)

        self.item_combo.blockSignals(False)

    def _refresh_departments_for_order(self) -> None:
        code = str(self.order_combo.currentData() or "").strip()
        item_id = self._selected_item_id()
        current = str(self.department_combo.currentData() or "").strip()
        departments: list[str] = []

        if code and item_id is not None:
            for row in self.store.get_order_stage_progress(code):
                name = str(row.get("department", "")).strip()
                if not name or name in departments:
                    continue
                try:
                    self.store.get_item_department_capacity(
                        code,
                        item_id,
                        name,
                    )
                except ValueError:
                    continue
                departments.append(name)

        self.department_combo.blockSignals(True)
        self.department_combo.clear()
        if not self.fixed_department:
            self.department_combo.addItem("— wybierz dział —", "")
        for name in departments:
            self.department_combo.addItem(name, name)

        preferred = self.fixed_department or current
        if preferred in departments:
            index = self.department_combo.findData(preferred)
            if index >= 0:
                self.department_combo.setCurrentIndex(index)
        self.department_combo.blockSignals(False)

    def _on_order_changed(self, _text: str) -> None:
        self._refresh_items_for_order()
        self._refresh_departments_for_order()
        self._refresh_context()
        if str(self.order_combo.currentData() or "").strip():
            mark_update_check("quality:order_selected")

    def _on_item_changed(self, _text: str) -> None:
        self._refresh_departments_for_order()
        self._refresh_context()
        if self._selected_item_id() is not None:
            mark_update_check("quality:item_selected")

    def _on_department_changed(self, _text: str) -> None:
        self._refresh_context()
        if str(self.department_combo.currentData() or "").strip():
            mark_update_check("quality:department_selected")

    def _on_kind_changed(self, kind: str) -> None:
        self._refresh_context()
        if kind.strip().upper() == "POPRAWKA":
            mark_update_check("quality:kind_rework")

    def _on_rework_target_changed(self, target: str) -> None:
        self._refresh_rework_help()
        self._update_save_state()
        if (
            str(self.rework_target_combo.currentData() or "").strip()
            and self.kind_combo.currentText() == "POPRAWKA"
        ):
            mark_update_check("quality:target_selected")

    def _on_reporter_changed(self, _index: int) -> None:
        self._update_save_state()
        if self._selected_reporter_id() is not None:
            mark_update_check("quality:reporter_selected")

    def _on_quantity_changed(self, value: int) -> None:
        if (
            self.kind_combo.currentText() == "POPRAWKA"
            and int(value) > 0
        ):
            mark_update_check("quality:quantity_set")

    def _refresh_rework_help(self) -> None:
        code, department = self._context()
        if self.kind_combo.currentText() != "POPRAWKA":
            self.rework_help_label.clear()
            return

        target = str(self.rework_target_combo.currentData() or "").strip()
        if target:
            self.rework_help_label.setObjectName("checkOk")
            self.rework_help_label.setText(
                f"Element wróci: {department} → {target} → naprawa → kontrola → "
                f"ponowne dopuszczenie do {department}."
            )
        else:
            self.rework_help_label.setObjectName("warningText")
            self.rework_help_label.setText(
                "Brak wcześniejszego etapu do wyboru. Wybierz późniejszy dział procesu. "
                "Do testu wybierz ZL-740 i dział Zgrzewarki — wtedy pojawią się m.in. "
                "Giętarki i Laser."
            )
        self.rework_help_label.style().unpolish(self.rework_help_label)
        self.rework_help_label.style().polish(self.rework_help_label)

    def _update_save_state(self) -> None:
        code, department = self._context()
        item_id = self._selected_item_id()
        kind = self.kind_combo.currentText().strip().upper()

        available = 0
        if code and department and item_id is not None:
            try:
                capacity = self.store.get_item_department_capacity(
                    code,
                    item_id,
                    department,
                )
                available = int(capacity["available_now"])
            except ValueError:
                available = 0

        target_ok = True
        if kind == "POPRAWKA":
            target_ok = bool(
                str(self.rework_target_combo.currentData() or "").strip()
            )

        enabled = (
            bool(code)
            and bool(department)
            and item_id is not None
            and self._selected_reporter_id() is not None
            and available > 0
            and target_ok
        )
        self.save_button.setEnabled(enabled)

        if (
            enabled
            and kind == "POPRAWKA"
            and str(self.rework_target_combo.currentData() or "").strip()
        ):
            mark_update_check("quality:save_enabled")

    def _refresh_context(self) -> None:
        code, department = self._context()
        item_id = self._selected_item_id()
        kind = self.kind_combo.currentText().strip().upper()

        is_rework = kind == "POPRAWKA"
        self.rework_target_label.setVisible(is_rework)
        self.rework_target_combo.setVisible(is_rework)
        self.rework_help_label.setVisible(is_rework)

        if not code or item_id is None or not department:
            self.capacity_label.setText("—")
            self.session_label.setText("—")
            self.reporter_combo.clear()
            self.rework_target_combo.clear()
            self.save_button.setEnabled(False)
            self._refresh_rework_help()
            return

        try:
            capacity = self.store.get_item_department_capacity(
                code,
                item_id,
                department,
            )
            available = int(capacity["available_now"])
        except ValueError:
            available = 0

        self.capacity_label.setText(f"{available} szt. do rozliczenia jakościowego")
        self.quantity_spin.setMaximum(max(1, available))
        self.quantity_spin.setEnabled(available > 0)

        self.rework_target_combo.blockSignals(True)
        current_target = self.rework_target_combo.currentText().strip()
        self.rework_target_combo.clear()
        targets: list[str] = []

        if is_rework:
            targets = self.store.get_rework_target_departments(
                code,
                department,
                item_id,
            )
            self.rework_target_combo.addItem("— wybierz wcześniejszy etap —", "")
            for target in targets:
                self.rework_target_combo.addItem(target, target)
            if current_target in targets:
                index = self.rework_target_combo.findData(current_target)
                if index >= 0:
                    self.rework_target_combo.setCurrentIndex(index)

        self.rework_target_combo.setEnabled(bool(targets))
        self.rework_target_combo.blockSignals(False)

        session = self.store.get_department_session(
            code,
            department,
            item_id,
        )

        current_reporter = self._selected_reporter_id()
        self.reporter_combo.blockSignals(True)
        self.reporter_combo.clear()
        self.reporter_combo.addItem("— wybierz pracownika —", "")
        reporter_ids: set[int] = set()

        if session:
            active_workers = [
                worker
                for worker in session.get("workers", [])
                if not worker.get("left_at")
            ]
            worker_names: list[str] = []
            for worker in active_workers:
                worker_names.append(str(worker.get("worker_name", "—")))
                employee_id = worker.get("employee_id")
                if employee_id is None:
                    continue
                employee_id = int(employee_id)
                if employee_id in reporter_ids:
                    continue
                reporter_ids.add(employee_id)
                self.reporter_combo.addItem(
                    str(worker.get("worker_name", "—")),
                    employee_id,
                )
            self.session_label.setText(
                f"#{session['id']} • {session['status']} • obsada: "
                + (", ".join(worker_names) if worker_names else "brak aktywnej obsady")
            )
            if reporter_ids:
                mark_update_check("quality:session_crew_visible")
        else:
            employees = self.store.list_employees(active_only=True)
            for employee in employees:
                employee_id = int(employee["id"])
                if employee_id in reporter_ids:
                    continue
                reporter_ids.add(employee_id)
                label = str(employee["name"])
                employee_department = str(employee.get("department", "")).strip()
                if employee_department:
                    label += f" • {employee_department}"
                self.reporter_combo.addItem(label, employee_id)
            self.session_label.setText(
                "brak otwartej sesji — zgłaszającego wybierz z aktywnych profili"
            )

        if current_reporter is not None:
            index = self.reporter_combo.findData(current_reporter)
            if index >= 0:
                self.reporter_combo.setCurrentIndex(index)
        if self.reporter_combo.currentIndex() == 0 and self.reporter_combo.count() == 2:
            self.reporter_combo.setCurrentIndex(1)
        self.reporter_combo.setEnabled(self.reporter_combo.count() > 1)
        self.reporter_combo.blockSignals(False)

        self._update_save_state()
        self._refresh_rework_help()

    def _save(self) -> None:
        code, department = self._context()
        item_id = self._selected_item_id()
        if not code or item_id is None or not department:
            QMessageBox.warning(
                self,
                "Zgłoszenie jakości",
                "Wybierz ZL, konkretną pozycję produktu i dział.",
            )
            return

        if (
            self.kind_combo.currentText() == "POPRAWKA"
            and not str(self.rework_target_combo.currentData() or "").strip()
        ):
            QMessageBox.warning(
                self,
                "Brak etapu cofnięcia",
                "Dla POPRAWKI musisz wybrać wcześniejszy etap.\n\n"
                "Do testu: ZL-740 → Zgrzewarki → POPRAWKA → Giętarki.",
            )
            return

        session = self.store.get_department_session(
            code,
            department,
            item_id,
        )
        session_id = int(session["id"]) if session else None

        try:
            result = self.store.report_quality_quantity(
                code,
                department,
                self.kind_combo.currentText(),
                self.quantity_spin.value(),
                reason=self.reason_combo.currentText(),
                note=self.note_edit.text(),
                actor=self.reporter_combo.currentText().split(" • ", 1)[0],
                session_id=session_id,
                rework_target_department=(
                    str(self.rework_target_combo.currentData() or "").strip()
                    if self.kind_combo.currentText() == "POPRAWKA"
                    else None
                ),
                order_item_id=item_id,
                reporter_employee_id=self._selected_reporter_id(),
            )
            self.saved = True
            mark_update_check("quality:report")
            if result["kind"] == "POPRAWKA":
                mark_update_check("rework:create")
            app_log(
                f"Jakość: {code} • {department} • "
                f"{result['kind']} {result['quantity']} szt. • "
                f"zgłosił={result['reporter']} • sesja={session_id}"
            )
            QMessageBox.information(
                self,
                "Jakość",
                f"Zapisano {result['kind']}: {result['quantity']} szt.",
            )
            self.accept()
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można zapisać zgłoszenia", str(exc))


class SessionWorkersDialog(QDialog):
    def __init__(
        self,
        store: MetalboxStore,
        code: str,
        department: str,
        order_item_id: int | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.store = store
        self.code = code
        self.department = department
        self.order_item_id = order_item_id

        self.setWindowTitle(f"Obsada sesji — {code} • {department}")
        self.setModal(True)
        self.setMinimumSize(sp(760), sp(520))

        root = QVBoxLayout(self)
        root.setContentsMargins(sp(20), sp(18), sp(20), sp(18))
        root.setSpacing(sp(12))

        root.addWidget(
            section_heading(
                f"Obsada • {code} • {department}",
                "Dołączenie i wyjście pracownika zapisuje się w sesji oraz audycie.",
            )
        )

        self.session_label = QLabel()
        self.session_label.setObjectName("hint")
        root.addWidget(self.session_label)

        self.table = compact_table(
            ["Pracownik", "Dołączył", "Wyszedł", "Stan"],
            [],
            [230, 180, 180, 120],
            300,
        )
        root.addWidget(self.table)

        buttons = QHBoxLayout()

        add_btn = QPushButton("+ Dodaj pracownika")
        add_btn.setObjectName("primary")
        add_btn.clicked.connect(self._add_worker)
        buttons.addWidget(add_btn)

        remove_btn = QPushButton("Zakończ udział zaznaczonej osoby")
        remove_btn.setObjectName("warningGhost")
        remove_btn.clicked.connect(self._remove_worker)
        buttons.addWidget(remove_btn)

        buttons.addStretch(1)

        close_btn = QPushButton("Zamknij")
        close_btn.clicked.connect(self.accept)
        buttons.addWidget(close_btn)
        root.addLayout(buttons)

        self.refresh_data()

    @staticmethod
    def _display_datetime(value: str | None) -> str:
        if not value:
            return "—"
        try:
            return datetime.fromisoformat(str(value)).strftime("%d.%m.%Y %H:%M:%S")
        except ValueError:
            return str(value)

    def refresh_data(self) -> None:
        session = self.store.get_department_session(
            self.code,
            self.department,
            self.order_item_id,
        )
        if session is None:
            self.session_label.setText("Brak otwartej sesji.")
            self.table.setRowCount(0)
            return

        self.session_label.setText(
            f"Sesja #{session['id']} • {session['status']} • "
            f"start: {self._display_datetime(session['started_at'])}"
        )

        workers = list(session.get("workers", []))
        self.table.setRowCount(len(workers))
        for row_index, worker in enumerate(workers):
            active = not bool(worker.get("left_at"))
            values = [
                worker.get("worker_name", "—"),
                self._display_datetime(worker.get("joined_at")),
                self._display_datetime(worker.get("left_at")),
                "AKTYWNY" if active else "ZAKOŃCZONY",
            ]
            self.table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if column_index == 3:
                    item.setForeground(
                        QColor("#67dc8e") if active else QColor("#727a74")
                    )
                self.table.setItem(row_index, column_index, item)

    def _add_worker(self) -> None:
        employees = self.store.list_employees(active_only=True)
        names = [str(employee["name"]) for employee in employees]
        if not names:
            QMessageBox.warning(
                self,
                "Dodaj pracownika",
                "Brak aktywnych profili pracowników.",
            )
            return

        name, ok = QInputDialog.getItem(
            self,
            "Dodaj pracownika",
            "Wybierz pracownika:",
            names,
            0,
            False,
        )
        if not ok or not str(name).strip():
            return
        try:
            self.store.add_session_worker(
                self.code,
                self.department,
                str(name),
                actor="development-user",
                order_item_id=self.order_item_id,
            )
            mark_update_check("session:worker_join")
            self.refresh_data()
        except ValueError as exc:
            if "jest już przypisany do otwartej sesji" in str(exc):
                mark_update_check("session:worker_conflict")
            QMessageBox.warning(self, "Nie można dodać pracownika", str(exc))

    def _remove_worker(self) -> None:
        row = self.table.currentRow()
        if row < 0:
            QMessageBox.information(
                self,
                "Obsada",
                "Najpierw zaznacz aktywnego pracownika.",
            )
            return

        name_item = self.table.item(row, 0)
        state_item = self.table.item(row, 3)
        if name_item is None or state_item is None:
            return
        if state_item.text() != "AKTYWNY":
            QMessageBox.information(
                self,
                "Obsada",
                "Ta osoba już zakończyła udział w sesji.",
            )
            return

        worker_name = name_item.text()
        try:
            self.store.remove_session_worker(
                self.code,
                self.department,
                worker_name,
                actor="development-user",
                order_item_id=self.order_item_id,
            )
            mark_update_check("session:worker_leave")
            self.refresh_data()
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można usunąć pracownika", str(exc))



class TransportLocationsDialog(QDialog):
    """Opcjonalny rejestr ostatniej potwierdzonej lokalizacji palet."""

    def __init__(
        self, store: MetalboxStore, *,
        order_item_id: int | None = None,
        order_code: str = "", product: str = "", parent=None,
    ):
        super().__init__(parent)
        self.store = store
        self.order_item_id = order_item_id
        self.rows: list[dict] = []
        self.setWindowTitle("Gdzie jest materiał? — lokalizacja palet")
        self.setMinimumSize(sp(920), sp(690))
        layout = QVBoxLayout(self)

        heading = f"{order_code} • {product}" if order_item_id is not None else "Wszystkie zlecenia"
        label = QLabel(
            f"{heading}\nLokalizacja oznacza ostatnie potwierdzone miejsce, nie pomiar GPS."
        )
        label.setWordWrap(True)
        label.setObjectName("hint")
        layout.addWidget(label)

        search_line = QHBoxLayout()
        search_line.addWidget(QLabel("Szukaj ZL / produktu / palety / hali:"))
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Wpisz ZL, symbol, nazwę, paletę lub halę")
        self.search_edit.textChanged.connect(self.refresh_data)
        search_line.addWidget(self.search_edit, 1)
        layout.addLayout(search_line)

        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels([
            "Paleta", "ZL", "Produkt", "Szt.", "Hala", "Strefa",
            "Miejsce", "Przekazanie", "Potwierdzono",
        ])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setMinimumHeight(sp(190))
        self.table.itemSelectionChanged.connect(self._selected)
        layout.addWidget(self.table, 1)

        if self.order_item_id is not None:
            form = QGridLayout()
            self.unit_edit = QLineEdit()
            self.unit_edit.setPlaceholderText("np. PAL-024")
            self.quantity_edit = QSpinBox()
            self.quantity_edit.setRange(1, 100000000)
            self.hall_edit = QLineEdit()
            self.hall_edit.setPlaceholderText("np. Hala 2")
            self.zone_edit = QLineEdit()
            self.zone_edit.setPlaceholderText("np. Przy zgrzewarkach")
            self.place_edit = QLineEdit()
            self.place_edit.setPlaceholderText("np. Regał A / stanowisko 3")
            self.stage_edit = QLineEdit()
            self.stage_edit.setPlaceholderText("np. Po gięciu")
            self.target_edit = QLineEdit()
            self.target_edit.setPlaceholderText("Wypełnij tylko przy podziale partii")
            fields = [
                ("Numer palety:", self.unit_edit),
                ("Ilość sztuk:", self.quantity_edit),
                ("Hala:", self.hall_edit),
                ("Strefa:", self.zone_edit),
                ("Miejsce:", self.place_edit),
                ("Etap:", self.stage_edit),
                ("Nowa paleta (podział):", self.target_edit),
            ]
            for index, (name, field) in enumerate(fields):
                form.addWidget(QLabel(name), index // 2, (index % 2) * 2)
                form.addWidget(field, index // 2, (index % 2) * 2 + 1)
            layout.addLayout(form)
            note = QLabel(
                "Dodawanie lokalizacji jest dobrowolne. Aby przenieść całą paletę, "
                "pozostaw jej ilość i zmień miejsce. Aby przenieść część, "
                "wpisz mniejszą ilość i numer palety docelowej."
            )
            note.setWordWrap(True)
            note.setObjectName("hint")
            layout.addWidget(note)

            actions = QHBoxLayout()
            for title, handler in [
                ("Dodaj paletę", self._register),
                ("Przenieś / podziel", self._move),
                ("Przekaż zmianie", lambda: self._handover("OCZEKUJE NA ODBIÓR")),
                ("Potwierdź odbiór", lambda: self._handover("ODEBRANE")),
            ]:
                button = QPushButton(title)
                if title == "Dodaj paletę":
                    button.setObjectName("primary")
                button.clicked.connect(handler)
                actions.addWidget(button)
            layout.addLayout(actions)

        bottom = QHBoxLayout()
        history_button = QPushButton("Historia zaznaczonej palety")
        history_button.clicked.connect(self._show_history)
        bottom.addWidget(history_button)
        bottom.addStretch(1)
        close_button = QPushButton("Zamknij")
        close_button.clicked.connect(self.accept)
        bottom.addWidget(close_button)
        layout.addLayout(bottom)
        self.refresh_data()

    def refresh_data(self, *_args) -> None:
        self.rows = self.store.list_transport_units(
            search=self.search_edit.text(),
            order_item_id=self.order_item_id,
        )
        self.table.setRowCount(len(self.rows))
        for idx, row in enumerate(self.rows):
            values = [
                row["unit_code"], row["order_code"],
                f'{row["symbol"]} • {row["name"]}', str(row["quantity"]),
                row["hall"] or "NIEPOTWIERDZONA", row["zone"], row["place"],
                row["handover_status"],
                str(row["updated_at"])[:19].replace("T", " "),
            ]
            for col, value in enumerate(values):
                self.table.setItem(idx, col, QTableWidgetItem(str(value)))
        self.table.resizeColumnsToContents()

    def _selected_row(self) -> dict | None:
        index = self.table.currentRow()
        return self.rows[index] if 0 <= index < len(self.rows) else None

    def _selected(self) -> None:
        if self.order_item_id is None:
            return
        row = self._selected_row()
        if row is None:
            return
        self.unit_edit.setText(str(row["unit_code"]))
        self.quantity_edit.setValue(int(row["quantity"]))
        self.hall_edit.setText(str(row["hall"]))
        self.zone_edit.setText(str(row["zone"]))
        self.place_edit.setText(str(row["place"]))
        self.stage_edit.setText(str(row["stage"]))
        self.target_edit.clear()

    def _register(self) -> None:
        try:
            self.store.register_transport_unit(
                order_item_id=int(self.order_item_id),
                unit_code=self.unit_edit.text(),
                quantity=self.quantity_edit.value(),
                hall=self.hall_edit.text(),
                zone=self.zone_edit.text(),
                place=self.place_edit.text(),
                stage=self.stage_edit.text(),
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Nie zapisano palety", str(exc))
            return
        mark_update_check("location:registered")
        self.refresh_data()

    def _move(self) -> None:
        try:
            self.store.move_transport_unit(
                self.unit_edit.text(),
                quantity=self.quantity_edit.value(),
                hall=self.hall_edit.text(),
                zone=self.zone_edit.text(),
                place=self.place_edit.text(),
                stage=self.stage_edit.text(),
                target_unit_code=self.target_edit.text(),
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Nie przeniesiono palety", str(exc))
            return
        mark_update_check("location:moved")
        self.refresh_data()

    def _handover(self, status: str) -> None:
        try:
            self.store.set_transport_handover(
                self.unit_edit.text(), status=status,
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Nie zmieniono przekazania", str(exc))
            return
        mark_update_check("location:handover")
        self.refresh_data()

    def _show_history(self) -> None:
        row = self._selected_row()
        if row is None:
            QMessageBox.information(
                self, "Historia palety", "Najpierw zaznacz paletę na liście."
            )
            return
        records = self.store.list_transport_movements(unit_code=row["unit_code"])
        lines = [
            (
                f'{record["occurred_at"][:19].replace("T", " ")} • '
                f'{record["action"]} • {record["quantity"]} szt.\n'
                f'{record["from_hall"]} / {record["from_zone"]} / {record["from_place"]}'
                f' → {record["to_hall"]} / {record["to_zone"]} / {record["to_place"]}'
                f' • {record["actor"]}'
            )
            for record in records
        ]
        QMessageBox.information(
            self, f'Historia {row["unit_code"]}',
            "\n\n".join(lines[:20]) if lines else "Nie ma zapisanych ruchów.",
        )


class DepartmentPage(PageBase):
    def __init__(self, department: str, go_home: Callable, store: MetalboxStore):
        super().__init__(
            department,
            go_home,
            "Kolejka działu per konkretna pozycja produktu, sesje i bieżąca produkcja.",
        )
        self.department = department
        self.store = store
        self.queue_rows: list[dict] = []
        self.stat_labels: dict[str, QLabel] = {}

        stats = QHBoxLayout()
        stats.setSpacing(sp(12))
        for key, title, note in [
            ("active", "Aktywne", "pozycje"),
            ("waiting", "Oczekuje", "w kolejce"),
            ("paused", "Wstrzymane", "wymaga uwagi"),
            ("remaining_qty", "Do wykonania", "szt."),
        ]:
            metric = card(title, "0", note, 205)
            value_label = metric.findChild(QLabel, "cardValue")
            if value_label is not None:
                self.stat_labels[key] = value_label
            stats.addWidget(metric)
        stats.addStretch(1)
        self.root.addLayout(stats)

        controls = QHBoxLayout()
        controls.setSpacing(sp(8))
        self.status_filter = ""
        for text in ("Aktywne", "Kolejka", "Wstrzymane", "Zakończone"):
            btn = QPushButton(text)
            btn.setFixedHeight(sp(36))
            if text == "Aktywne":
                btn.setObjectName("primary")
            btn.clicked.connect(lambda checked=False, t=text: self.filter_queue(t))
            controls.addWidget(btn)
        if department == "Laser":
            future = QPushButton("Półprodukty na zapas")
            future.setObjectName("ghostGreen")
            future.clicked.connect(lambda: self.window().open_page(self.window().semiproducts_page))
            controls.addWidget(future)
        find_location = QPushButton("Gdzie jest materiał?")
        find_location.setObjectName("ghostGreen")
        find_location.clicked.connect(lambda checked=False: self._show_locations())
        controls.addWidget(find_location)
        controls.addStretch(1)
        self.root.addLayout(controls)

        special = self._special_panel(department)
        if special is not None:
            self.root.addWidget(special, alignment=Qt.AlignLeft)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget()
        body.setMaximumWidth(sp(1580))
        self.cards_layout = QVBoxLayout(body)
        self.cards_layout.setContentsMargins(0, 0, 0, 0)
        self.cards_layout.setSpacing(sp(12))
        scroll.setWidget(body)
        self.root.addWidget(scroll, 1)

        self.refresh_data()

    def _special_panel(self, department: str) -> QFrame | None:
        configs = {
            "Laser": (
                "Laser / półprodukty",
                "Kolejka pokazuje teraz każdą pozycję produktu osobno.",
                "Przyjęcie zapasu jest dostępne w buforach kierownika.",
            ),
            "Zgrzewarki": (
                "Obsada i akord",
                "Sesja i ilość są przypisane do konkretnej pozycji produktu.",
                "Brygadzista zatwierdza dobre sztuki; stawki pieniężne pozostają ukryte.",
            ),
            "Malarnia": (
                "Aktualny kolor",
                "Pozycje są rozdzielone; RAL jest pobierany z konkretnej pozycji planu / ZL.",
                "Planowane: grupowanie po RAL i zużycie farby w kg.",
            ),
            "Pakownia": (
                "Pakowanie",
                "Gotowość będzie liczona per produkt i pozycja ZL.",
                "Planowane: palety, etykiety i częściowe wysyłki.",
            ),
            "Magazyn": (
                "Magazyn / bufory",
                "Surowce • półprodukty • gotowe elementy",
                "Planowane: bufor półproduktów i rezerwacje dla pozycji ZL.",
            ),
            "Spawalnia": (
                "Spawalnia",
                "Sesje pracy i jakość są przypisane do konkretnego produktu.",
                "Planowane: kontrola jakości i cofnięcia do naprawy.",
            ),
        }
        if department not in configs:
            return None
        title, value, note = configs[department]
        frame = QFrame()
        frame.setObjectName("panel")
        frame.setMaximumWidth(sp(1180))
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(sp(14), sp(10), sp(14), sp(10))
        info = QVBoxLayout()
        label = QLabel(title)
        label.setObjectName("sectionTitle")
        info.addWidget(label)
        main = QLabel(value)
        main.setObjectName("orderDetails")
        info.addWidget(main)
        hint = QLabel(note)
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        hint.setMaximumWidth(sp(760))
        info.addWidget(hint)
        layout.addLayout(info)
        layout.addStretch(1)
        button = QPushButton("Szczegóły")
        button.setObjectName("ghostGreen")
        button.clicked.connect(lambda: mock_message(self, title))
        layout.addWidget(button)
        return frame

    @staticmethod
    def _product_label(row: dict) -> str:
        source_kind = str(row.get("source_kind") or "").strip()
        source = f"{source_kind} • " if source_kind else ""
        return (
            f'poz. {int(row["position_no"])} • '
            f'{source}{row["symbol"]} • {row["name"]}'
        )

    def _order_card(self, row: dict, idx: int) -> QFrame:
        code = str(row["code"])
        item_id = int(row["order_item_id"])
        product = self._product_label(row)
        total = int(row["planned_qty"])
        done = int(row["good_qty"])
        status_text = str(row["status"])

        frame = QFrame()
        frame.setObjectName("orderCard")
        frame.setMaximumWidth(sp(1540))

        box = QVBoxLayout(frame)
        box.setContentsMargins(sp(14), sp(12), sp(14), sp(12))
        box.setSpacing(sp(9))

        top = QHBoxLayout()
        code_label = QLabel(code)
        code_label.setObjectName("orderCode")
        product_label = QLabel(product)
        product_label.setObjectName("orderDetails")
        status = QLabel(status_text)
        status.setObjectName(
            "statusPillPaused" if status_text == "WSTRZYMANE" else "statusPill"
        )

        top.addWidget(code_label)
        top.addWidget(product_label)
        operation_name = str(row.get("operation_name") or "").strip()
        if operation_name:
            operation_label = QLabel(f"Operacja: {operation_name}")
            operation_label.setObjectName("hint")
            top.addWidget(operation_label)
        ral = str(row.get("ral") or "").strip()
        if ral:
            ral_label = QLabel(f"RAL {ral}")
            ral_label.setObjectName("statusPill")
            top.addWidget(ral_label)
        top.addSpacing(sp(24))
        top.addWidget(QLabel(f"Plan: {total} szt."))
        top.addWidget(QLabel(f"Wykonano: {done} szt."))
        top.addStretch(1)
        top.addWidget(status)
        box.addLayout(top)

        bar = QProgressBar()
        bar.setObjectName("orderProgress")
        bar.setRange(0, max(total, 1))
        bar.setValue(done)
        bar.setFormat(f"{done} / {total} szt.     %p%")
        bar.setMinimumHeight(sp(30))
        box.addWidget(bar)

        remaining = max(0, total - done)
        try:
            capacity = self.store.get_item_department_capacity(
                code,
                item_id,
                self.department,
            )
            available_now = int(capacity["available_now"])
        except ValueError:
            available_now = 0

        session = self.store.get_department_session(
            code,
            self.department,
            item_id,
        )
        session_status = str(session["status"]) if session else ""
        workers: list[str] = []
        if session:
            workers = [
                str(worker["worker_name"])
                for worker in session.get("workers", [])
                if not worker.get("left_at")
            ]

        info_row = QHBoxLayout()
        info = QLabel(
            f"Pozostało: {remaining} szt. • dostępne teraz: {available_now} szt. • "
            f"kolejność: {idx + 1} • pozycja ID {item_id}"
        )
        info.setObjectName("hint")
        info_row.addWidget(info)
        info_row.addStretch(1)

        if session:
            session_label = QLabel(
                f"SESJA #{session['id']} • {session_status} • "
                f"obsada: {', '.join(workers) if workers else '—'}"
            )
            session_label.setObjectName(
                "sessionPaused" if session_status == "WSTRZYMANA" else "sessionActive"
            )
        else:
            session_label = QLabel("BRAK OTWARTEJ SESJI")
            session_label.setObjectName("sessionNone")
        info_row.addWidget(session_label)
        box.addLayout(info_row)

        bottom = QHBoxLayout()
        for text in (
            "Rozpocznij",
            "Wstrzymaj",
            "Wznów",
            "Dodaj ilość",
            "Jakość",
            "Obsada",
            "Zakończ sesję",
            "Problem",
            "Lokalizacja",
        ):
            btn = QPushButton(text)
            btn.setProperty("orderCode", code)
            btn.setProperty("orderItemId", item_id)

            if text in {"Rozpocznij", "Wznów"}:
                btn.setObjectName("primary")
            elif text in {"Wstrzymaj", "Zakończ sesję"}:
                btn.setObjectName("warningGhost")
            elif text == "Problem":
                btn.setObjectName("dangerGhost")

            if text == "Rozpocznij":
                btn.setEnabled(
                    session is None
                    and remaining > 0
                    and available_now > 0
                )
                btn.clicked.connect(
                    lambda checked=False, z=code, i=item_id, p=product:
                    self._start_session(z, i, p)
                )
            elif text == "Wstrzymaj":
                btn.setEnabled(session_status == "AKTYWNA")
                btn.clicked.connect(
                    lambda checked=False, z=code, i=item_id:
                    self._pause_session(z, i)
                )
            elif text == "Wznów":
                btn.setEnabled(session_status == "WSTRZYMANA")
                btn.clicked.connect(
                    lambda checked=False, z=code, i=item_id:
                    self._resume_session(z, i)
                )
            elif text == "Dodaj ilość":
                btn.setEnabled(
                    session_status == "AKTYWNA"
                    and remaining > 0
                    and available_now > 0
                )
                btn.clicked.connect(
                    lambda checked=False, z=code, i=item_id, p=product:
                    self._add_quantity(z, i, p)
                )
            elif text == "Jakość":
                btn.setEnabled(session is not None and available_now > 0)
                btn.clicked.connect(
                    lambda checked=False, z=code, i=item_id:
                    self._report_quality(z, i)
                )
            elif text == "Obsada":
                btn.setEnabled(session is not None)
                btn.clicked.connect(
                    lambda checked=False, z=code, i=item_id:
                    self._manage_workers(z, i)
                )
            elif text == "Lokalizacja":
                btn.clicked.connect(
                    lambda checked=False, i=item_id, z=code, p=product:
                    self._show_locations(order_item_id=i, code=z, product=p)
                )
            elif text == "Zakończ sesję":
                btn.setEnabled(session is not None)
                btn.clicked.connect(
                    lambda checked=False, z=code, i=item_id:
                    self._finish_session(z, i)
                )
            elif text == "Problem":
                btn.clicked.connect(
                    lambda checked=False, i=item_id: self._issue(i)
                )
            else:
                btn.clicked.connect(
                    lambda checked=False, z=code: self.window().open_order(z)
                )

            bottom.addWidget(btn)

        box.addLayout(bottom)
        return frame

    def _show_locations(
        self, *, order_item_id: int | None = None,
        code: str = "", product: str = "",
    ) -> None:
        dialog = TransportLocationsDialog(
            self.store, order_item_id=order_item_id,
            order_code=code, product=product, parent=self,
        )
        dialog.exec()

    def _issue(self, item_id):
        message, ok = QInputDialog.getText(self, "Problem produkcyjny", "Opis dla kierownika")
        if ok:
            try:
                self.store.report_issue(item_id, self.department, message)
                QMessageBox.information(self, "Zgłoszono", "Problem zapisany w Alertach.")
            except ValueError as exc:
                QMessageBox.warning(self, "Nie zapisano", str(exc))

    def filter_queue(self, label):
        self.status_filter = {"Aktywne":"AKTYWNE", "Wstrzymane":"WSTRZYMANE", "Zakończone":"GOTOWE"}.get(label,"")
        self.refresh_data()

    def refresh_data(self) -> None:
        self.queue_rows = self.store.list_department_queue(self.department)
        if self.status_filter:
            self.queue_rows = [r for r in self.queue_rows if r["status"] == self.status_filter]
        summary = self.store.department_summary(self.department)

        for key in ("active", "waiting", "paused"):
            label = self.stat_labels.get(key)
            if label is not None:
                label.setText(str(summary[key]))

        remaining_label = self.stat_labels.get("remaining_qty")
        if remaining_label is not None:
            remaining_label.setText(
                f'{summary["remaining_qty"]:,}'.replace(",", " ")
            )

        while self.cards_layout.count():
            item = self.cards_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        if not self.queue_rows:
            empty = QFrame()
            empty.setObjectName("panel")
            empty_layout = QVBoxLayout(empty)
            empty_layout.setContentsMargins(sp(18), sp(18), sp(18), sp(18))
            empty_layout.addWidget(section_heading("Brak pozycji w kolejce"))
            hint = QLabel(
                "Dla tego działu nie ma obecnie pozycji produkcyjnych w bazie Development."
            )
            hint.setObjectName("hint")
            empty_layout.addWidget(hint)
            self.cards_layout.addWidget(empty)
        else:
            for idx, row in enumerate(self.queue_rows):
                self.cards_layout.addWidget(
                    self._order_card(row, idx)
                )

        self.cards_layout.addStretch(1)

    def _start_session(
        self,
        code: str,
        order_item_id: int,
        product: str,
    ) -> None:
        employees = self.store.list_employees(active_only=True)
        names = [str(employee["name"]) for employee in employees]
        if not names:
            QMessageBox.warning(
                self,
                "Rozpocznij sesję",
                "Brak aktywnych profili pracowników. Dodaj pracownika w module PRACOWNICY.",
            )
            return

        worker, ok = QInputDialog.getItem(
            self,
            "Rozpocznij sesję",
            f"{code} • {product} • {self.department}\n\n"
            "Wybierz pierwszą osobę z obsady:",
            names,
            0,
            False,
        )
        if not ok or not str(worker).strip():
            return

        workers = [str(worker).strip()]

        try:
            session = self.store.start_production_session(
                code,
                self.department,
                workers,
                actor="development-user",
                order_item_id=order_item_id,
            )
            app_log(
                f"Sesja #{session['id']} rozpoczęta: {code} • {product} • "
                f"{self.department} • {', '.join(workers)}"
            )
            mark_update_check("production:item_session_start")
            self.refresh_data()
        except ValueError as exc:
            if "jest już przypisany do otwartej sesji" in str(exc):
                mark_update_check("session:worker_conflict")
            QMessageBox.warning(self, "Nie można rozpocząć sesji", str(exc))

    def _pause_session(self, code: str, order_item_id: int) -> None:
        try:
            session = self.store.pause_production_session(
                code,
                self.department,
                actor="development-user",
                order_item_id=order_item_id,
            )
            app_log(
                f"Sesja #{session['id']} wstrzymana: "
                f"{code} • pozycja={order_item_id} • {self.department}"
            )
            mark_update_check("production:item_pause")
            self.refresh_data()
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można wstrzymać sesji", str(exc))

    def _resume_session(self, code: str, order_item_id: int) -> None:
        try:
            session = self.store.resume_production_session(
                code,
                self.department,
                actor="development-user",
                order_item_id=order_item_id,
            )
            app_log(
                f"Sesja #{session['id']} wznowiona: "
                f"{code} • pozycja={order_item_id} • {self.department}"
            )
            mark_update_check("production:item_resume")
            self.refresh_data()
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można wznowić sesji", str(exc))

    def _report_quality(self, code: str, order_item_id: int) -> None:
        mark_update_check("production:item_quality_open")
        dialog = QualityReportDialog(
            self.store,
            code=code,
            department=self.department,
            order_item_id=order_item_id,
            parent=self,
        )
        if dialog.exec() == QDialog.Accepted and dialog.saved:
            self.refresh_data()

    def _manage_workers(self, code: str, order_item_id: int) -> None:
        mark_update_check("production:item_workers_open")
        session = self.store.get_department_session(
            code,
            self.department,
            order_item_id,
        )
        if session is None:
            QMessageBox.information(
                self,
                "Obsada",
                "Najpierw rozpocznij sesję produkcyjną dla tej pozycji.",
            )
            return

        dialog = SessionWorkersDialog(
            self.store,
            code,
            self.department,
            order_item_id,
            self,
        )
        dialog.exec()
        self.refresh_data()

    def _finish_session(self, code: str, order_item_id: int) -> None:
        session = self.store.get_department_session(
            code,
            self.department,
            order_item_id,
        )
        if session is None:
            return

        answer = QMessageBox.question(
            self,
            "Zakończ sesję",
            f"Zakończyć sesję #{session['id']} dla {code} • "
            f"pozycja {order_item_id} • {self.department}?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        try:
            session_id = self.store.finish_production_session(
                code,
                self.department,
                actor="development-user",
                order_item_id=order_item_id,
            )
            app_log(
                f"Sesja #{session_id} zakończona: "
                f"{code} • pozycja={order_item_id} • {self.department}"
            )
            mark_update_check("production:item_session_finish")
            self.refresh_data()
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można zakończyć sesji", str(exc))

    def _add_quantity(
        self,
        code: str,
        order_item_id: int,
        product: str,
    ) -> None:
        session = self.store.get_department_session(
            code,
            self.department,
            order_item_id,
        )
        if session is None or str(session["status"]) != "AKTYWNA":
            QMessageBox.information(
                self,
                "Brak aktywnej sesji",
                "Najpierw rozpocznij lub wznów sesję dla tej pozycji produktu.",
            )
            return

        try:
            capacity = self.store.get_item_department_capacity(
                code,
                order_item_id,
                self.department,
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można dodać ilości", str(exc))
            return

        available_now = int(capacity["available_now"])
        demand_remaining = int(capacity["remaining"])
        if available_now <= 0:
            QMessageBox.information(
                self,
                "Brak dostępnych sztuk",
                f"{code} • {product} • {self.department}\n\n"
                "Poprzedni etap nie przekazał jeszcze kolejnych dobrych sztuk.",
            )
            return

        quantity, ok = QInputDialog.getInt(
            self,
            "Dodaj wykonaną ilość",
            f"{code} • {product} • {self.department}\n"
            f"Sesja #{session['id']}\n"
            f"Dostępne teraz: {available_now} szt.\n"
            f"Pozostało wg planu: {demand_remaining} szt.\n\n"
            "Dodaj:",
            1,
            1,
            available_now,
            1,
        )
        if not ok:
            return

        try:
            result = self.store.add_department_good_qty(
                code,
                self.department,
                quantity,
                actor="development-user",
                session_id=int(session["id"]),
                order_item_id=order_item_id,
            )
            app_log(
                f"Dodano ilość: {code} • {product} • {self.department} • +{quantity} "
                f"• sesja={session['id']} • postęp={result['progress']}% "
                f"• gotowe={result['ready_percent']}%"
            )
            mark_update_check("production:item_quantity")
            self.refresh_data()
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można dodać ilości", str(exc))



class OrderEditorDialog(QDialog):
    def __init__(
        self,
        store: MetalboxStore,
        *,
        order_code: str | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.store = store
        self.original_code = order_code
        self.saved_code: str | None = None
        self.item_rows: list[dict] = []
        self.order = self.store.get_order(order_code) if order_code else None
        self.item_edit_states = (
            {int(k):v for k,v in self.store.get_order_item_edit_states(order_code).items()}
            if order_code
            else {}
        )

        self.setWindowTitle(
            f"Edytuj {order_code}" if order_code else "Nowe zlecenie"
        )
        self.setModal(True)
        self.setMinimumSize(sp(980), sp(700))

        root = QVBoxLayout(self)
        root.setContentsMargins(sp(20), sp(18), sp(20), sp(18))
        root.setSpacing(sp(12))

        root.addWidget(
            section_heading(
                "Edycja zlecenia" if order_code else "Nowe zlecenie",
                "Zapis trafia bezpośrednio do bazy Development i audytu.",
            )
        )

        form_frame = QFrame()
        form_frame.setObjectName("panel")
        form = QFormLayout(form_frame)
        form.setContentsMargins(sp(16), sp(14), sp(16), sp(14))
        form.setHorizontalSpacing(sp(16))
        form.setVerticalSpacing(sp(10))

        self.code_edit = QLineEdit()
        self.code_edit.setPlaceholderText("np. ZL-900")
        form.addRow("Numer ZL:", self.code_edit)

        self.client_edit = QLineEdit()
        self.client_edit.setPlaceholderText("Klient")
        form.addRow("Klient:", self.client_edit)

        self.deadline_edit = QLineEdit()
        self.deadline_edit.setPlaceholderText("RRRR-MM-DD")
        form.addRow("Termin wysyłki:", self.deadline_edit)

        self.priority_combo = QComboBox()
        self.priority_combo.addItems(["NORMALNY", "WYSOKI"])
        form.addRow("Priorytet:", self.priority_combo)

        self.status_combo = QComboBox()
        self.status_combo.addItems(
            ["NOWE", "W TRAKCIE", "WSTRZYMANE", "ZAKOŃCZONE", "ANULOWANE"]
        )
        form.addRow("Status:", self.status_combo)

        root.addWidget(form_frame)

        if any(
            bool(state.get("started"))
            for state in self.item_edit_states.values()
        ):
            warning = QLabel(
                "Pozycje z historią produkcji są chronione osobno: symbolu, nazwy "
                "i samej pozycji nie można już usunąć. Ilość można zmienić, ale "
                "nie poniżej ilości już przetworzonej. Pozostałe pozycje ZL "
                "nadal można normalnie edytować."
            )
            warning.setObjectName("warningText")
            warning.setWordWrap(True)
            root.addWidget(warning)
            mark_update_check("order:item_lock_visible")

        items_header = QHBoxLayout()
        items_header.addWidget(section_heading("Pozycje zlecenia"))
        items_header.addStretch(1)

        self.add_item_button = QPushButton("+ Dodaj pozycję")
        self.add_item_button.setObjectName("secondary")
        self.add_item_button.clicked.connect(lambda: self._add_item_row())
        items_header.addWidget(self.add_item_button)
        root.addLayout(items_header)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget()
        self.items_layout = QVBoxLayout(body)
        self.items_layout.setContentsMargins(0, 0, 0, 0)
        self.items_layout.setSpacing(sp(8))
        self.items_layout.addStretch(1)
        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        footer = QHBoxLayout()
        footer.addStretch(1)

        cancel = QPushButton("Anuluj")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)

        save = QPushButton("Zapisz zlecenie")
        save.setObjectName("primary")
        save.clicked.connect(self._save)
        footer.addWidget(save)
        root.addLayout(footer)

        self._load_existing()

    def _load_existing(self) -> None:
        if self.order is None:
            self.status_combo.setCurrentText("NOWE")
            self._add_item_row()
            return

        self.code_edit.setText(str(self.order["code"]))
        self.client_edit.setText(str(self.order["client"]))
        self.deadline_edit.setText(str(self.order["deadline"]))
        self.priority_combo.setCurrentText(str(self.order["priority"]))
        self.status_combo.setCurrentText(str(self.order["status"]))

        for item in self.order.get("items", []):
            item_id = int(item["id"])
            state = self.item_edit_states.get(
                item_id,
                {"started": False, "processed_qty": 0},
            )
            self._add_item_row(
                item_id=item_id,
                symbol=str(item["symbol"]),
                name=str(item["name"]),
                quantity=int(item["quantity"]),
                started=bool(state.get("started", False)),
                minimum_quantity=max(
                    1,
                    int(state.get("processed_qty", 0)),
                ),
            )

    def _add_item_row(
        self,
        *,
        item_id: int | None = None,
        symbol: str = "",
        name: str = "",
        quantity: int = 1,
        started: bool = False,
        minimum_quantity: int = 1,
    ) -> None:
        frame = QFrame()
        frame.setObjectName("orderItemRow")
        row = QHBoxLayout(frame)
        row.setContentsMargins(sp(10), sp(8), sp(10), sp(8))
        row.setSpacing(sp(8))

        position = QLabel(str(len(self.item_rows) + 1))
        position.setObjectName("positionBadge")
        position.setFixedWidth(sp(28))
        row.addWidget(position)

        symbol_edit = QLineEdit()
        symbol_edit.setPlaceholderText("Symbol")
        symbol_edit.setText(symbol)
        symbol_edit.setFixedWidth(sp(170))
        symbol_edit.setEnabled(not started)
        row.addWidget(symbol_edit)

        name_edit = QLineEdit()
        name_edit.setPlaceholderText("Nazwa produktu")
        name_edit.setText(name)
        name_edit.setMinimumWidth(sp(380))
        name_edit.setEnabled(not started)
        row.addWidget(name_edit, 1)

        quantity_spin = QSpinBox()
        minimum_quantity = max(1, int(minimum_quantity))
        quantity_spin.setRange(minimum_quantity, 1_000_000)
        quantity_spin.setValue(max(minimum_quantity, int(quantity)))
        quantity_spin.setSuffix(" szt.")
        quantity_spin.setFixedWidth(sp(140))
        row.addWidget(quantity_spin)

        duplicate = QPushButton("Duplikuj")
        duplicate.setObjectName("secondary")
        row.addWidget(duplicate)

        remove = QPushButton("Usuń")
        remove.setObjectName("dangerGhost")
        remove.setEnabled(not started)
        row.addWidget(remove)

        data = {
            "id": item_id,
            "started": started,
            "minimum_quantity": minimum_quantity,
            "original_quantity": int(quantity),
            "frame": frame,
            "position": position,
            "symbol": symbol_edit,
            "name": name_edit,
            "quantity": quantity_spin,
            "duplicate": duplicate,
            "remove": remove,
        }
        self.item_rows.append(data)

        insert_index = max(0, self.items_layout.count() - 1)
        self.items_layout.insertWidget(insert_index, frame)
        duplicate.clicked.connect(lambda: self._duplicate_item_row(data))
        remove.clicked.connect(lambda: self._remove_item_row(data))
        self._renumber_rows()

    def _duplicate_item_row(self, data: dict) -> None:
        self._add_item_row(
            symbol=data["symbol"].text(),
            name=data["name"].text(),
            quantity=data["quantity"].value(),
        )
        mark_update_check("order:item_duplicate")

    def _remove_item_row(self, data: dict) -> None:
        if bool(data.get("started")):
            QMessageBox.information(
                self,
                "Pozycja z historią produkcji",
                "Nie można usunąć pozycji, która ma historię produkcji.",
            )
            return
        if len(self.item_rows) <= 1:
            QMessageBox.information(
                self,
                "Pozycje zlecenia",
                "Zlecenie musi mieć co najmniej jedną pozycję.",
            )
            return

        if data in self.item_rows:
            self.item_rows.remove(data)
            data["frame"].deleteLater()
            self._renumber_rows()
            mark_update_check("order:item_remove")

    def _renumber_rows(self) -> None:
        for index, row in enumerate(self.item_rows, start=1):
            row["position"].setText(str(index))

    def _collect_items(self) -> list[dict]:
        items: list[dict] = []
        for row in self.item_rows:
            item = {
                "symbol": row["symbol"].text(),
                "name": row["name"].text(),
                "quantity": row["quantity"].value(),
            }
            if row.get("id") is not None:
                item["id"] = int(row["id"])
            items.append(item)
        return items

    def _save(self) -> None:
        try:
            started_quantity_changed = any(
                bool(row.get("started"))
                and row["quantity"].value()
                    != int(row.get("original_quantity", row["quantity"].value()))
                for row in self.item_rows
            )
            kwargs = {
                "code": self.code_edit.text(),
                "client": self.client_edit.text(),
                "deadline": self.deadline_edit.text(),
                "priority": self.priority_combo.currentText(),
                "status": self.status_combo.currentText(),
                "items": self._collect_items(),
                "actor": "development-user",
            }

            if self.original_code:
                result = self.store.update_order(
                    self.original_code,
                    **kwargs,
                )
                mark_update_check("order:update")
                if started_quantity_changed:
                    mark_update_check("order:started_quantity_changed")
                action_text = "Zlecenie zostało zaktualizowane."
            else:
                result = self.store.create_order(**kwargs)
                mark_update_check("order:create")
                action_text = "Zlecenie zostało utworzone."

            self.saved_code = str(result["code"])
            app_log(
                f"{action_text} {self.saved_code} • "
                f"pozycje={len(result.get('items', []))}"
            )
            QMessageBox.information(
                self,
                "Zlecenie zapisane",
                f"{action_text}\n\n{self.saved_code}",
            )
            self.accept()
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można zapisać ZL", str(exc))
        except Exception as exc:
            app_log(
                f"Błąd zapisu ZL: {type(exc).__name__}: {exc}",
                "ERROR",
            )
            QMessageBox.critical(
                self,
                "Błąd zapisu ZL",
                f"{type(exc).__name__}: {exc}",
            )


class OrdersPage(PageBase):
    def __init__(
        self,
        go_home: Callable,
        open_order: Callable[[str], None],
        store: MetalboxStore,
    ):
        super().__init__(
            "Zlecenia",
            go_home,
            "Wszystkie ZL i ich pozycje. Jedno zlecenie może być równolegle na kilku etapach.",
        )
        self.store = store
        self.open_order_callback = open_order
        self.active_filter = "Wszystkie"
        self.visible_rows: list[dict] = []
        self.filter_buttons: dict[str, QPushButton] = {}

        controls = QHBoxLayout()
        controls.setSpacing(sp(8))

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Szukaj ZL, klienta, symbolu lub produktu…")
        self.search_edit.setFixedWidth(sp(360))
        self.search_edit.textChanged.connect(self._reload)
        controls.addWidget(self.search_edit)

        for text in ("Wszystkie", "Aktywne", "Opóźnione", "Wstrzymane", "Zakończone"):
            btn = QPushButton(text)
            btn.setFixedHeight(sp(36))
            btn.clicked.connect(lambda checked=False, t=text: self._set_filter(t))
            self.filter_buttons[text] = btn
            controls.addWidget(btn)

        controls.addStretch(1)

        refresh = QPushButton("Odśwież")
        refresh.setObjectName("secondary")
        refresh.clicked.connect(self._reload)
        controls.addWidget(refresh)

        edit_order = QPushButton("Edytuj zaznaczone")
        edit_order.setObjectName("secondary")
        edit_order.clicked.connect(self._edit_selected)
        controls.addWidget(edit_order)

        new_order = QPushButton("Nowe zlecenie")
        new_order.setObjectName("primary")
        new_order.clicked.connect(self._new_order)
        controls.addWidget(new_order)
        self.root.addLayout(controls)

        self.table = compact_table(
            ["Nr ZL", "Klient", "Termin", "Priorytet", "Status", "Produkcja", "Gotowe", "Szczegóły"],
            [],
            [100, 190, 125, 110, 130, 105, 105, 100],
            300,
        )
        self.table.cellDoubleClicked.connect(self._open_row)
        self.root.addWidget(self.table, alignment=Qt.AlignLeft)

        self.result_note = QLabel()
        self.result_note.setObjectName("hint")
        self.root.addWidget(self.result_note)
        self.root.addStretch(1)

        self._refresh_filter_buttons()
        self._reload()

    def refresh_data(self) -> None:
        self._reload()

    def _new_order(self) -> None:
        dialog = OrderEditorDialog(self.store, parent=self)
        if dialog.exec() == QDialog.Accepted:
            self._reload()
            if dialog.saved_code:
                self.open_order_callback(dialog.saved_code)

    def _edit_selected(self) -> None:
        row = self.table.currentRow()
        if not (0 <= row < len(self.visible_rows)):
            QMessageBox.information(
                self,
                "Edytuj zlecenie",
                "Najpierw zaznacz zlecenie na liście.",
            )
            return

        code = str(self.visible_rows[row]["code"])
        dialog = OrderEditorDialog(
            self.store,
            order_code=code,
            parent=self,
        )
        if dialog.exec() == QDialog.Accepted:
            self._reload()
            if dialog.saved_code:
                self.open_order_callback(dialog.saved_code)

    def _set_filter(self, filter_name: str) -> None:
        self.active_filter = filter_name
        self._refresh_filter_buttons()
        self._reload()

    def _refresh_filter_buttons(self) -> None:
        for name, button in self.filter_buttons.items():
            button.setObjectName("primary" if name == self.active_filter else "secondary")
            button.style().unpolish(button)
            button.style().polish(button)

    def _reload(self, *_args) -> None:
        self.visible_rows = self.store.list_orders(
            search=self.search_edit.text(),
            filter_key=self.active_filter,
        )

        self.table.setRowCount(len(self.visible_rows))
        for row_index, order in enumerate(self.visible_rows):
            values = [
                order["code"],
                order["client"],
                display_date(order["deadline"]),
                order["priority"],
                order["status"],
                f'{order["progress"]}%',
                f'{order["ready_percent"]}%',
                "Otwórz",
            ]
            self.table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                normalized = str(value).strip().upper()
                if normalized in {"W TRAKCIE", "AKTYWNY", "AKTYWNE", "GOTOWE", "ZAKOŃCZONE"}:
                    item.setForeground(QColor("#67dc8e"))
                elif normalized in {"WSTRZYMANE", "WYSOKI"}:
                    item.setForeground(QColor("#e4bd68"))
                elif normalized in {"OPÓŹNIONE", "KRYTYCZNY"}:
                    item.setForeground(QColor("#eb7373"))
                self.table.setItem(row_index, column_index, item)

        query = self.search_edit.text().strip()
        if query:
            mark_update_check("orders:search")
        suffix = f' • wyszukiwanie: „{query}”' if query else ""
        self.result_note.setText(
            f"{len(self.visible_rows)} zleceń • filtr: {self.active_filter}{suffix} • "
            "dwuklik otwiera szczegóły."
        )

    def _open_row(self, row: int, _column: int) -> None:
        if 0 <= row < len(self.visible_rows):
            self.open_order_callback(self.visible_rows[row]["code"])


class OrderDetailPage(PageBase):
    def __init__(self, go_home: Callable, store: MetalboxStore):
        super().__init__(
            "Szczegóły zlecenia",
            go_home,
            "Dane zlecenia i pozycje są ładowane z bazy Development.",
        )
        self.store = store
        self._current_code = ""

        top = QHBoxLayout()
        self.order_title = QLabel("—")
        self.order_title.setObjectName("detailTitle")
        top.addWidget(self.order_title)
        top.addSpacing(sp(24))

        self.deadline_label = QLabel("Termin: —")
        self.client_label = QLabel("Klient: —")
        self.priority_label = QLabel("Priorytet: —")
        top.addWidget(self.deadline_label)
        top.addWidget(self.client_label)
        top.addWidget(self.priority_label)
        top.addStretch(1)

        self.status_label = QLabel("—")
        self.status_label.setObjectName("statusPill")
        top.addWidget(self.status_label)
        self.root.addLayout(top)

        summary = QHBoxLayout()
        progress_card, self.progress_value = self._metric_card(
            "Postęp produkcji", "0%", "wartość z bazy", 230
        )
        ready_card, self.ready_value = self._metric_card(
            "Gotowe do wysyłki", "0%", "wartość z bazy", 230
        )
        forecast_card, self.forecast_value = self._metric_card(
            "Termin", "—", "planowana wysyłka", 230
        )
        item_card, self.item_count_value = self._metric_card(
            "Pozycje", "0", "produkty w ZL", 230
        )
        for widget in (progress_card, ready_card, forecast_card, item_card):
            summary.addWidget(widget)
        summary.addStretch(1)
        self.root.addLayout(summary)

        stages = QFrame()
        stages.setObjectName("panel")
        stages.setMaximumWidth(sp(1320))
        stage_layout = QVBoxLayout(stages)
        stage_layout.addWidget(
            section_heading(
                "Postęp po działach",
                "Agregacja ilości z tabeli operation_progress.",
            )
        )
        self.stage_rows: dict[str, QProgressBar] = {}
        for name in ("Laser", "Giętarki", "Zgrzewarki", "Malarnia", "Pakownia"):
            row = QHBoxLayout()
            label = QLabel(name)
            label.setFixedWidth(sp(130))
            row.addWidget(label)

            bar = QProgressBar()
            bar.setRange(0, 1)
            bar.setValue(0)
            bar.setFormat("Brak danych")
            bar.setFixedWidth(sp(900))
            row.addWidget(bar)
            row.addStretch(1)

            stage_layout.addLayout(row)
            self.stage_rows[name] = bar
        self.root.addWidget(stages, alignment=Qt.AlignLeft)

        self.positions_table = compact_table(
            ["Lp.", "Symbol", "Produkt", "Ilość", "Karta produktu"],
            [],
            [70, 150, 430, 110, 150],
            250,
        )
        self.root.addWidget(
            section_heading("Pozycje zlecenia", "Dane zapisane w tabeli order_items.")
        )
        self.root.addWidget(self.positions_table, alignment=Qt.AlignLeft)

        actions = QHBoxLayout()
        for text in ("Historia", "Jakość / braki", "Dokumentacja", "Wysyłka", "Korekta"):
            btn = QPushButton(text)
            if text == "Korekta":
                btn.setObjectName("warningGhost")

            if text == "Historia":
                btn.clicked.connect(self._open_history)
            else:
                btn.clicked.connect(lambda checked=False, t=text: mock_message(self, t))
            actions.addWidget(btn)
        actions.addStretch(1)
        self.root.addLayout(actions)

    def _metric_card(
        self,
        title: str,
        value: str,
        note: str,
        width: int,
    ) -> tuple[QFrame, QLabel]:
        frame = QFrame()
        frame.setObjectName("card")
        frame.setFixedWidth(sp(width))
        frame.setMinimumHeight(sp(112))
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(sp(16), sp(13), sp(16), sp(13))
        layout.setSpacing(sp(5))

        title_label = QLabel(title.upper())
        title_label.setObjectName("cardTitle")
        layout.addWidget(title_label)

        value_label = QLabel(value)
        value_label.setObjectName("cardValue")
        layout.addWidget(value_label)

        hint = QLabel(note)
        hint.setObjectName("hint")
        layout.addWidget(hint)
        layout.addStretch(1)
        return frame, value_label

    def _open_history(self) -> None:
        if not self._current_code:
            return
        mark_update_check("order:history")
        dialog = OrderHistoryDialog(
            self.store,
            self._current_code,
            self,
        )
        dialog.exec()

    def set_order(self, code: str) -> None:
        order = self.store.get_order(code)
        if order is None:
            QMessageBox.warning(
                self,
                "Nie znaleziono zlecenia",
                f"Zlecenie {code} nie istnieje w bazie Development.",
            )
            return

        self._current_code = code
        self.order_title.setText(code)
        self.deadline_label.setText(f"Termin: {display_date(order['deadline'])}")
        self.client_label.setText(f"Klient: {order['client']}")
        self.priority_label.setText(f"Priorytet: {order['priority']}")
        self.status_label.setText(str(order["status"]))
        self.status_label.setObjectName(
            "statusPillPaused" if order["status"] == "WSTRZYMANE" else "statusPill"
        )
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)

        self.progress_value.setText(f"{order['progress']}%")
        self.ready_value.setText(f"{order['ready_percent']}%")
        self.forecast_value.setText(display_date(order["deadline"]))
        items = order.get("items", [])
        self.item_count_value.setText(str(len(items)))

        self.positions_table.setRowCount(len(items))
        for row_index, item in enumerate(items):
            values = [
                item["position_no"],
                item["symbol"],
                item["name"],
                item["quantity"],
                "Otwórz kartę",
            ]
            self.positions_table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                self.positions_table.setItem(
                    row_index,
                    column_index,
                    QTableWidgetItem(str(value)),
                )

        stage_data = {
            row["department"]: row
            for row in self.store.get_order_stage_progress(code)
        }

        for department, bar in self.stage_rows.items():
            row = stage_data.get(department)
            if row is None:
                bar.setRange(0, 1)
                bar.setValue(0)
                bar.setFormat("Brak danych")
                continue

            planned = max(0, int(row["planned_qty"]))
            good = max(0, int(row["good_qty"]))
            rejects = max(0, int(row["reject_qty"]))
            rework = max(0, int(row["rework_qty"]))
            status = str(row["status"])

            bar.setRange(0, max(planned, 1))
            bar.setValue(min(good, max(planned, 1)))
            bar.setFormat(
                f"{good} / {planned} szt. • braki {rejects} • "
                f"poprawki {rework} • złom {int(row["scrap_qty"])} • {status}"
            )

        self.store.add_audit_event(
            actor="development-user",
            action="order_opened",
            entity_type="order",
            entity_id=code,
            payload={"screen": "OrderDetailPage"},
        )


class PlanColumnMappingDialog(QDialog):
    FIELD_LABELS = (
        ("order_code", "Nr ZL"),
        ("product", "Produkt (symbol + nazwa)"),
        ("symbol", "Symbol"),
        ("name", "Nazwa"),
        ("quantity", "Ilość"),
        ("shipping", "Termin / wysyłka"),
        ("ral", "RAL"),
    )

    def __init__(
        self,
        snapshot_path: Path,
        source_name: str,
        parent=None,
        *,
        saved: dict | None = None,
        reason: str = "",
    ):
        super().__init__(parent)
        self.snapshot_path = Path(snapshot_path)
        self.source_name = source_name
        self.previews = inspect_plan_snapshot(self.snapshot_path, max_rows=60)
        self.saved = dict(saved or {})
        self.result_sheet_name = ""
        self.result_header_row = 1
        self.result_mapping: dict[str, int] = {}
        self.remember_mapping = True

        self.setWindowTitle("Metalbox — dopasuj kolumny planu")
        self.setModal(True)
        self.resize(sp(1080), sp(720))

        root = QVBoxLayout(self)
        root.setContentsMargins(sp(18), sp(18), sp(18), sp(18))
        root.setSpacing(sp(10))

        title = QLabel("Dopasuj kolumny planu Excel")
        title.setObjectName("detailTitle")
        root.addWidget(title)

        info_text = (
            "Wskaż arkusz, wiersz nagłówków i kolumny odpowiadające polom Metalbox. "
            "Mapowanie dotyczy wyłącznie lokalnego snapshotu — oryginalny Excel pozostaje zamknięty."
        )
        if reason:
            info_text += f"\n\nAutomatyczne rozpoznanie: {reason}"
        info = QLabel(info_text)
        info.setObjectName("hint")
        info.setWordWrap(True)
        root.addWidget(info)

        top_form = QFormLayout()
        self.sheet_combo = QComboBox()
        for preview in self.previews:
            suffix = " • aktywny" if preview.get("is_active") else ""
            self.sheet_combo.addItem(
                f'{preview["sheet_name"]}{suffix}',
                preview["sheet_name"],
            )
        top_form.addRow("Arkusz:", self.sheet_combo)

        self.header_spin = QSpinBox()
        self.header_spin.setRange(1, 9999)
        top_form.addRow("Wiersz nagłówków:", self.header_spin)
        root.addLayout(top_form)

        mapping_frame = QFrame()
        mapping_frame.setObjectName("panel")
        mapping_layout = QFormLayout(mapping_frame)
        mapping_layout.setContentsMargins(sp(14), sp(12), sp(14), sp(12))
        mapping_layout.setHorizontalSpacing(sp(18))
        mapping_layout.setVerticalSpacing(sp(7))

        self.mapping_combos: dict[str, QComboBox] = {}
        for field, label in self.FIELD_LABELS:
            combo = QComboBox()
            self.mapping_combos[field] = combo
            mapping_layout.addRow(f"{label}:", combo)
        root.addWidget(mapping_frame)

        hint = QLabel(
            "Wymagane: wskaż co najmniej Produkt, Symbol albo Nazwę oraz kolumnę Ilość. "
            "Jeżeli jedna kolumna zawiera np. „1.435.135 SC600 RP Sorta”, przypisz ją do „Produkt (symbol + nazwa)”."
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        root.addWidget(hint)

        self.preview_table = QTableWidget()
        self.preview_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.preview_table.setSelectionMode(QAbstractItemView.NoSelection)
        self.preview_table.setMinimumHeight(sp(230))
        self.preview_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeToContents
        )
        root.addWidget(self.preview_table, 1)

        self.remember_check = QCheckBox(
            f'Zapamiętaj mapowanie dla pliku „{source_name}”'
        )
        self.remember_check.setChecked(True)
        root.addWidget(self.remember_check)

        footer = QHBoxLayout()
        footer.addStretch(1)
        cancel = QPushButton("Anuluj")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)

        apply_btn = QPushButton("Użyj mapowania")
        apply_btn.setObjectName("primary")
        apply_btn.clicked.connect(self._accept_mapping)
        footer.addWidget(apply_btn)
        root.addLayout(footer)

        self.sheet_combo.currentIndexChanged.connect(self._sheet_changed)
        self.header_spin.valueChanged.connect(self._refresh_columns)

        saved_sheet = str(self.saved.get("sheet_name", ""))
        saved_index = self.sheet_combo.findData(saved_sheet)
        if saved_index >= 0:
            self.sheet_combo.setCurrentIndex(saved_index)
        else:
            best_index = 0
            best_rank = -1
            for index, preview in enumerate(self.previews):
                rank = int(preview.get("score", 0))
                if "plan" in str(preview.get("sheet_name", "")).casefold():
                    rank += 2
                if rank > best_rank:
                    best_rank = rank
                    best_index = index
            if self.sheet_combo.count():
                self.sheet_combo.setCurrentIndex(best_index)

        self._sheet_changed()

        saved_header = int(self.saved.get("header_row", 0) or 0)
        if saved_header > 0:
            self.header_spin.setValue(saved_header)
            self._refresh_columns()

        saved_mapping = self.saved.get("mapping", {})
        if isinstance(saved_mapping, dict):
            self._apply_mapping(saved_mapping)

    @staticmethod
    def _column_name(index: int) -> str:
        result = ""
        value = int(index)
        while value > 0:
            value, remainder = divmod(value - 1, 26)
            result = chr(ord("A") + remainder) + result
        return result or "?"

    def _current_preview(self) -> dict:
        sheet_name = str(self.sheet_combo.currentData() or "")
        for preview in self.previews:
            if preview.get("sheet_name") == sheet_name:
                return preview
        return self.previews[0] if self.previews else {
            "sheet_name": "",
            "rows": [],
            "header_row": 1,
            "detected_mapping": {},
        }

    def _sheet_changed(self, *_args) -> None:
        preview = self._current_preview()
        rows = preview.get("rows", [])
        max_row = max(1, len(rows))
        self.header_spin.blockSignals(True)
        self.header_spin.setRange(1, max_row)
        self.header_spin.setValue(
            max(1, min(int(preview.get("header_row", 1) or 1), max_row))
        )
        self.header_spin.blockSignals(False)
        self._refresh_columns()
        detected = preview.get("detected_mapping", {})
        if isinstance(detected, dict):
            self._apply_mapping(detected)

    def _column_label(
        self,
        column: int,
        rows: list[list],
        header_index: int,
    ) -> str:
        header = ""
        if 0 <= header_index < len(rows) and column - 1 < len(rows[header_index]):
            header = str(rows[header_index][column - 1] or "").strip()

        sample = ""
        for row in rows[header_index + 1: header_index + 8]:
            if column - 1 < len(row):
                value = str(row[column - 1] or "").strip()
                if value:
                    sample = value
                    break

        header_text = header or "<brak nagłówka>"
        label = f"{self._column_name(column)} — {header_text}"
        if sample:
            short = sample if len(sample) <= 55 else sample[:52] + "..."
            label += f" | przykład: {short}"
        return label

    def _refresh_columns(self, *_args) -> None:
        preview = self._current_preview()
        rows = [list(row) for row in preview.get("rows", [])]
        header_index = max(0, self.header_spin.value() - 1)
        max_columns = max((len(row) for row in rows), default=0)

        previous = {
            field: int(combo.currentData() or 0)
            for field, combo in self.mapping_combos.items()
        }

        for field, combo in self.mapping_combos.items():
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("— brak —", 0)
            for column in range(1, max_columns + 1):
                combo.addItem(
                    self._column_label(column, rows, header_index),
                    column,
                )
            column = previous.get(field, 0)
            index = combo.findData(column)
            if index >= 0:
                combo.setCurrentIndex(index)
            combo.blockSignals(False)

        preview_start = max(0, header_index)
        preview_rows = rows[preview_start: preview_start + 8]
        preview_columns = min(max_columns, 14)
        self.preview_table.setColumnCount(preview_columns)
        self.preview_table.setRowCount(len(preview_rows))
        self.preview_table.setHorizontalHeaderLabels(
            [self._column_name(i) for i in range(1, preview_columns + 1)]
        )
        for row_index, row in enumerate(preview_rows):
            for column_index in range(preview_columns):
                value = row[column_index] if column_index < len(row) else ""
                self.preview_table.setItem(
                    row_index,
                    column_index,
                    QTableWidgetItem(str(value or "")),
                )
            self.preview_table.setRowHeight(row_index, sp(30))

    def _apply_mapping(self, mapping: dict) -> None:
        for field, column in mapping.items():
            combo = self.mapping_combos.get(str(field))
            if combo is None:
                continue
            try:
                column = int(column)
            except (TypeError, ValueError):
                continue
            index = combo.findData(column)
            if index >= 0:
                combo.setCurrentIndex(index)

    def _accept_mapping(self) -> None:
        mapping = {
            field: int(combo.currentData() or 0)
            for field, combo in self.mapping_combos.items()
        }
        mapping = {
            field: column
            for field, column in mapping.items()
            if column > 0
        }

        if not any(mapping.get(field) for field in ("product", "symbol", "name")):
            QMessageBox.warning(
                self,
                "Brak kolumny produktu",
                "Wskaż kolumnę Produkt, Symbol albo Nazwa.",
            )
            return
        if not mapping.get("quantity"):
            QMessageBox.warning(
                self,
                "Brak kolumny ilości",
                "Wskaż kolumnę Ilość.",
            )
            return

        self.result_sheet_name = str(self.sheet_combo.currentData() or "")
        self.result_header_row = int(self.header_spin.value())
        self.result_mapping = mapping
        self.remember_mapping = self.remember_check.isChecked()
        self.accept()


class PlanApprovalDialog(QDialog):
    def __init__(self, store: MetalboxStore, snapshot_id: int, parent=None, *, sources=None):
        super().__init__(parent)
        self.store = store
        self.sources = sources
        self.accepted_sources = []
        self.snapshot_id = int(snapshot_id)
        self.preview = self.store.get_plan_acceptance_preview(self.snapshot_id)
        self.accepted_summary: dict | None = None

        self.setWindowTitle("Metalbox — zmiany planu do akceptacji")
        self.setModal(True)
        self.resize(sp(1320), sp(760))

        root = QVBoxLayout(self)
        root.setContentsMargins(sp(18), sp(18), sp(18), sp(18))
        root.setSpacing(sp(10))

        title = QLabel("Zmiany Excel → plan Metalbox")
        title.setObjectName("detailTitle")
        root.addWidget(title)

        info = QLabel(
            "To jest kontrolowany etap po snapshotcie. Akceptacja aktualizuje wyłącznie "
            "wewnętrzny zaakceptowany plan Metalbox. Nie tworzy i nie modyfikuje jeszcze "
            "zleceń produkcyjnych. Excel pozostaje nadrzędnym źródłem podczas pilotażu."
        )
        info.setObjectName("hint")
        info.setWordWrap(True)
        root.addWidget(info)

        summary = QHBoxLayout()
        summary.addWidget(
            card(
                "Zmiany do akceptacji",
                str(self.preview["total_changes"]),
                "nowe + zmienione + usunięte",
                240,
            )
        )
        summary.addWidget(
            card(
                "Dopasowane produkty",
                str(self.preview["matched_count"]),
                "symbol istnieje w katalogu",
                240,
            )
        )
        summary.addWidget(
            card(
                "Do weryfikacji",
                str(self.preview["review_count"]),
                "brak karty produktu",
                240,
            )
        )
        summary.addStretch(1)
        root.addLayout(summary)

        self.table = compact_table(
            [
                "Zmiana",
                "Nr ZL",
                "Symbol",
                "Nazwa",
                "Ilość",
                "Termin",
                "RAL",
                "Produkt",
                "Szczegóły",
            ],
            [],
            [110, 110, 160, 260, 90, 120, 90, 150, 330],
            390,
        )
        root.addWidget(self.table)

        footer_note = QLabel(
            "DOPASOWANY = symbol istnieje już w katalogu produktów. "
            "DO WERYFIKACJI = Metalbox nie tworzy produktu automatycznie; pozycja zostaje "
            "w planie do późniejszego uzupełnienia. RAL pozostaje przy pozycji planu."
        )
        footer_note.setObjectName("hint")
        footer_note.setWordWrap(True)
        root.addWidget(footer_note)

        footer = QHBoxLayout()
        footer.addStretch(1)

        cancel = QPushButton("Zamknij")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)

        self.accept_button = QPushButton("Zaakceptuj zmiany")
        self.accept_button.setObjectName("primary")
        self.accept_button.clicked.connect(self._accept_changes)
        footer.addWidget(self.accept_button)
        root.addLayout(footer)

        self._render()
        mark_update_check("planner:approval_open")
        if int(self.preview.get("total_changes", 0)) == 0:
            mark_update_check("planner:approval_clean")

    @staticmethod
    def _format_quantity(value: object) -> str:
        if value is None:
            return "—"
        number = float(value)
        if number.is_integer():
            return str(int(number))
        return f"{number:.3f}".rstrip("0").rstrip(".")

    @staticmethod
    def _display_value(value: object) -> str:
        if value in (None, ""):
            return "—"
        return str(value)

    def _change_details(self, item: dict) -> str:
        change_type = str(item.get("change_type", ""))
        if change_type == "NOWY":
            return "Nowa pozycja z Excel"
        if change_type == "USUNIĘTY":
            return "Pozycja zniknęła z bieżącego snapshotu"

        parts: list[str] = []
        for change in item.get("changes", {}).values():
            parts.append(
                f'{change["label"]}: '
                f'{self._display_value(change.get("before"))} → '
                f'{self._display_value(change.get("after"))}'
            )
        return " • ".join(parts) or "Zmiana danych"

    def _render(self) -> None:
        items = (
            list(self.preview.get("added", []))
            + list(self.preview.get("changed", []))
            + list(self.preview.get("removed", []))
        )
        items.sort(
            key=lambda row: (
                int(row.get("row_no", 0)),
                str(row.get("change_type", "")),
            )
        )

        self.table.setRowCount(len(items))
        for row_index, item in enumerate(items):
            values = [
                item.get("change_type") or "—",
                item.get("order_code") or "—",
                item.get("symbol") or "—",
                item.get("name") or "—",
                self._format_quantity(item.get("quantity")),
                item.get("shipping") or "—",
                item.get("ral") or "—",
                item.get("product_match_status") or "—",
                self._change_details(item),
            ]
            self.table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                table_item = QTableWidgetItem(str(value))
                self.table.setItem(row_index, column_index, table_item)

        self.accept_button.setEnabled(bool(items))
        if not items:
            self.accept_button.setToolTip("Brak zmian względem zaakceptowanego planu.")

    def _accept_changes(self) -> None:
        total = int(self.preview.get("total_changes", 0))
        if total <= 0:
            return

        answer = QMessageBox.question(
            self,
            "Zaakceptuj zmiany planu",
            f"Zaakceptować {total} zmian do wewnętrznego planu Metalbox?\n\n"
            "To NIE utworzy ani nie zmieni zleceń produkcyjnych. "
            "Excel nadal pozostaje nadrzędnym źródłem podczas pilotażu.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        try:
            snapshot = self.preview["snapshot"]
            if snapshot["source_name"].startswith("WSPÓLNY PLAN: "):
                if self.sources is None:
                    raise ValueError("Brak rejestru źródeł. Otwórz ponownie Planistę.")
                self.accepted_sources = self.sources.validate_preview(snapshot)
            summary = self.store.accept_plan_snapshot(self.snapshot_id)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Wstrzymano akceptację", str(exc))
            return
        except Exception as exc:
            app_log(f"Błąd akceptacji planu: {exc}", "ERROR")
            QMessageBox.critical(
                self,
                "Nie udało się zaakceptować planu",
                "Nie udało się zapisać zaakceptowanego planu. "
                "Szczegóły zapisano w logu.",
            )
            return

        self.accepted_summary = summary
        mark_update_check("planner:approval_accept")
        app_log(
            "Zaakceptowano snapshot planu: "
            f"id={self.snapshot_id}, wiersze={summary['row_count']}, "
            f"dopasowane={summary['matched_count']}, "
            f"do_weryfikacji={summary['review_count']}, "
            "zlecenia_zmienione=nie"
        )
        QMessageBox.information(
            self,
            "Plan zaakceptowany",
            f'Zaakceptowano {summary["row_count"]} pozycji planu.\n'
            f'Dopasowane produkty: {summary["matched_count"]}\n'
            f'Do weryfikacji: {summary["review_count"]}\n\n'
            "Nie utworzono ani nie zmieniono zleceń produkcyjnych.",
        )
        self.accept()


class PlanBomRequirementsDialog(QDialog):
    def __init__(
        self,
        store: MetalboxStore,
        build_summary: dict,
        parent=None,
    ):
        super().__init__(parent)
        self.store = store
        self.build_summary = dict(build_summary)

        self.setWindowTitle("Metalbox — zapotrzebowanie BOM z planu")
        self.setModal(True)
        self.resize(sp(1420), sp(800))

        root = QVBoxLayout(self)
        root.setContentsMargins(sp(18), sp(18), sp(18), sp(18))
        root.setSpacing(sp(10))

        title = QLabel("Zapotrzebowanie BOM zaakceptowanego planu")
        title.setObjectName("detailTitle")
        root.addWidget(title)

        info = QLabel(
            "Metalbox rozwija wyłącznie zaakceptowany plan i wyłącznie produkty "
            "dopasowane do istniejących kart. Półprodukty mogą mieć własny BOM, "
            "dlatego rozwinięcie jest wielopoziomowe. Ten ekran niczego nie wysyła "
            "jeszcze do działów i nie tworzy zleceń produkcyjnych."
        )
        info.setObjectName("hint")
        info.setWordWrap(True)
        root.addWidget(info)

        summary = self.store.get_accepted_plan_bom_summary()

        cards = QHBoxLayout()
        cards.addWidget(
            card(
                "Plan zaakceptowany",
                str(summary["accepted_count"]),
                "pozycji Excel",
                210,
            )
        )
        cards.addWidget(
            card(
                "Dopasowane",
                str(summary["matched_count"]),
                "karta produktu istnieje",
                210,
            )
        )
        cards.addWidget(
            card(
                "Do weryfikacji",
                str(summary["review_count"]),
                "brak dopasowanej karty",
                210,
            )
        )
        cards.addWidget(
            card(
                "Bez BOM",
                str(summary["matched_without_bom_count"]),
                "dopasowane produkty bez struktury",
                210,
            )
        )
        cards.addWidget(
            card(
                "Pozycje BOM",
                str(summary["requirement_count"]),
                "wygenerowane wymagania",
                210,
            )
        )
        cards.addStretch(1)
        root.addLayout(cards)

        self.table = compact_table(
            [
                "Nr ZL",
                "Produkt planu",
                "Poziom",
                "Ścieżka BOM",
                "Typ",
                "Element",
                "Ilość wymagana",
                "Jedn.",
                "Powiązanie",
            ],
            [],
            [110, 170, 75, 320, 145, 230, 135, 80, 120],
            410,
        )
        root.addWidget(self.table)

        requirements = self.store.list_accepted_plan_requirements()
        self.table.setRowCount(len(requirements))
        for row_index, row in enumerate(requirements):
            root_product = str(row.get("root_symbol") or "—")
            component = (
                f'{row.get("symbol") or "—"} • {row.get("name") or ""}'
            ).strip(" •")
            values = [
                row.get("order_code") or "—",
                root_product,
                row.get("level_no") or "—",
                row.get("path") or "—",
                row.get("item_type") or "—",
                component,
                self._format_quantity(row.get("required_quantity")),
                row.get("unit") or "—",
                row.get("link_status") or "—",
            ]
            self.table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                self.table.setItem(
                    row_index,
                    column_index,
                    QTableWidgetItem(str(value)),
                )

        note = QLabel(
            f'Wygenerowano {build_summary.get("requirements", 0)} pozycji BOM. '
            f'Dopasowanych pozycji planu: {build_summary.get("matched_plan_items", 0)}. '
            f'Do weryfikacji: {build_summary.get("review_plan_items", 0)}. '
            f'Dopasowanych bez BOM: {build_summary.get("matched_without_bom", 0)}. '
            "Pozycja „TYLKO BOM” nie ma jeszcze własnej karty produktu/półproduktu."
        )
        note.setObjectName("hint")
        note.setWordWrap(True)
        root.addWidget(note)

        footer = QHBoxLayout()
        footer.addStretch(1)
        close_btn = QPushButton("Zamknij")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        root.addLayout(footer)

        mark_update_check("planner:bom_requirements_open")

    @staticmethod
    def _format_quantity(value: object) -> str:
        if value is None:
            return "—"
        number = float(value)
        if number.is_integer():
            return str(int(number))
        return f"{number:.3f}".rstrip("0").rstrip(".")


class PlanDepartmentLoadDialog(QDialog):
    def __init__(self, store: MetalboxStore, summary: dict, parent=None):
        super().__init__(parent)
        self.store = store
        self.summary = dict(summary)

        self.setWindowTitle("Metalbox — obciążenie działów")
        self.setModal(True)
        self.resize(sp(1500), sp(860))

        root = QVBoxLayout(self)
        root.setContentsMargins(sp(18), sp(18), sp(18), sp(18))
        root.setSpacing(sp(10))

        title = QLabel("Obciążenie działów z zaakceptowanego planu")
        title.setObjectName("detailTitle")
        root.addWidget(title)

        info = QLabel(
            "Obciążenie powstaje z technologii produktu głównego oraz powiązanych "
            "PÓŁPRODUKTÓW/DETALI z BOM. Materiały i elementy kupowane nie obciążają "
            "działów produkcyjnych. Czas = przygotowanie + min/szt. × ilość."
        )
        info.setObjectName("hint")
        info.setWordWrap(True)
        root.addWidget(info)

        cards = QHBoxLayout()
        cards.addWidget(
            card(
                "Działy",
                str(summary.get("department_count", 0)),
                "z operacjami",
                190,
            )
        )
        cards.addWidget(
            card(
                "Operacje",
                str(summary.get("operation_count", 0)),
                "pozycje technologii",
                190,
            )
        )
        cards.addWidget(
            card(
                "Łączny czas",
                self._format_hours(summary.get("total_load_hours", 0)),
                "tylko operacje z normą",
                220,
            )
        )
        cards.addWidget(
            card(
                "Bez normy czasu",
                str(summary.get("untimed_operation_count", 0)),
                "operacji do uzupełnienia",
                210,
            )
        )
        cards.addWidget(
            card(
                "Bez technologii",
                str(summary.get("subjects_without_technology_count", 0)),
                "produkty/półprodukty",
                210,
            )
        )
        cards.addWidget(
            card(
                "Do weryfikacji",
                str(summary.get("review_plan_items_count", 0)),
                "pozycje planu",
                190,
            )
        )
        cards.addStretch(1)
        root.addLayout(cards)

        root.addWidget(section_heading("Podsumowanie działów"))
        self.department_table = compact_table(
            [
                "Dział",
                "Operacje",
                "Z normą czasu",
                "Bez normy",
                "Obciążenie [min]",
                "Obciążenie [h]",
            ],
            [],
            [180, 100, 130, 120, 150, 140],
            230,
        )
        root.addWidget(self.department_table)

        departments = list(summary.get("departments", []))
        self.department_table.setRowCount(len(departments))
        for row_index, row in enumerate(departments):
            values = [
                row.get("department") or "—",
                row.get("operation_count", 0),
                row.get("timed_operation_count", 0),
                row.get("untimed_operation_count", 0),
                self._format_number(row.get("load_minutes", 0)),
                self._format_number(row.get("load_hours", 0)),
            ]
            self.department_table.setRowHeight(row_index, sp(36))
            for column_index, value in enumerate(values):
                self.department_table.setItem(
                    row_index,
                    column_index,
                    QTableWidgetItem(str(value)),
                )

        root.addWidget(section_heading("Szczegóły operacji"))
        self.operation_table = compact_table(
            [
                "Nr ZL",
                "Źródło",
                "Produkt / półprodukt",
                "Dział",
                "Operacja",
                "Ilość",
                "Przygot.",
                "min/szt.",
                "Obciążenie",
                "RAL",
            ],
            [],
            [105, 105, 230, 150, 220, 100, 100, 100, 130, 85],
            330,
        )
        root.addWidget(self.operation_table)

        loads = self.store.list_accepted_plan_operation_loads()
        self.operation_table.setRowCount(len(loads))
        for row_index, row in enumerate(loads):
            subject = (
                f'{row.get("subject_symbol") or "—"} • '
                f'{row.get("subject_name") or ""}'
            ).strip(" •")
            if int(row.get("has_time_norm") or 0):
                load_text = f'{self._format_number(row.get("load_minutes", 0))} min'
            else:
                load_text = "BRAK NORMY"

            values = [
                row.get("order_code") or "—",
                row.get("source_kind") or "—",
                subject,
                row.get("department") or "—",
                row.get("operation_name") or "—",
                self._format_number(row.get("planned_quantity", 0)),
                self._format_minutes(row.get("setup_minutes", 0)),
                self._format_number(row.get("minutes_per_unit", 0)),
                load_text,
                row.get("ral") or "—",
            ]
            self.operation_table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                self.operation_table.setItem(
                    row_index,
                    column_index,
                    QTableWidgetItem(str(value)),
                )

        note = QLabel(
            "Jeżeli operacja nie ma jeszcze czasu przygotowania ani min/szt., "
            "Metalbox pokazuje ją jako „BRAK NORMY” i nie dodaje jej do sumy godzin. "
            "Procent wykorzystania działu pojawi się dopiero po zdefiniowaniu "
            "dostępnej pojemności zmianowej."
        )
        note.setObjectName("hint")
        note.setWordWrap(True)
        root.addWidget(note)

        footer = QHBoxLayout()
        footer.addStretch(1)
        close_btn = QPushButton("Zamknij")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        root.addLayout(footer)

        mark_update_check("planner:department_load_open")

    @staticmethod
    def _format_number(value: object) -> str:
        number = float(value or 0)
        if number.is_integer():
            return str(int(number))
        return f"{number:.2f}".rstrip("0").rstrip(".")

    @classmethod
    def _format_hours(cls, value: object) -> str:
        return f"{cls._format_number(value)} h"

    @classmethod
    def _format_minutes(cls, value: object) -> str:
        number = float(value or 0)
        if number == 0:
            return "—"
        return f"{cls._format_number(number)} min"


class PlanDepartmentScheduleView(QWidget):
    def __init__(self, store: MetalboxStore, summary: dict, parent=None):
        super().__init__(parent)
        self.store = store
        self.summary = dict(summary)

        root = QVBoxLayout(self)
        root.setContentsMargins(sp(8), sp(8), sp(8), sp(8))
        root.setSpacing(sp(12))

        info = QLabel(
            "To jest plan operacji wynikający z zaakceptowanego Excela, BOM i technologii. "
            "Pozycje są jeszcze PLANOWANE — nie są aktywnymi zleceniami dla pracowników. "
            "Dopiero późniejsza publikacja planu utworzy właściwe kolejki produkcyjne."
        )
        info.setObjectName("hint")
        info.setWordWrap(True)
        root.addWidget(info)

        cards = QHBoxLayout()
        cards.addWidget(
            card(
                "Działy",
                str(summary.get("department_count", 0)),
                "z zaplanowanymi operacjami",
                210,
            )
        )
        cards.addWidget(
            card(
                "Operacje",
                str(summary.get("row_count", 0)),
                "pozycji planu działów",
                210,
            )
        )
        cards.addWidget(
            card(
                "Łączny czas",
                self._format_hours(summary.get("total_load_hours", 0)),
                "tylko operacje z normą",
                220,
            )
        )
        cards.addWidget(
            card(
                "Bez normy",
                str(summary.get("untimed_operation_count", 0)),
                "operacji do uzupełnienia",
                210,
            )
        )
        cards.addStretch(1)
        root.addLayout(cards)

        filters = QHBoxLayout()
        filters.addWidget(QLabel("Dział:"))
        self.department_combo = QComboBox()
        self.department_combo.addItem("Wszystkie działy", "")
        present_departments = {
            str(item.get("department") or "")
            for item in summary.get("departments", [])
            if str(item.get("department") or "")
        }
        for department in DEPARTMENTS:
            if department in present_departments:
                self.department_combo.addItem(department, department)
        for department in sorted(present_departments - set(DEPARTMENTS)):
            self.department_combo.addItem(department, department)
        filters.addWidget(self.department_combo)
        filters.addStretch(1)
        root.addLayout(filters)

        self.table = compact_table(
            [
                "Dział",
                "Nr ZL",
                "Termin",
                "RAL",
                "Źródło",
                "Produkt / półprodukt",
                "Operacja",
                "Etap",
                "Ilość",
                "Czas",
                "Status",
            ],
            [],
            [150, 105, 115, 80, 110, 245, 210, 125, 95, 115, 110],
            470,
        )
        root.addWidget(self.table, 1)

        note = QLabel(
            "PIERWSZY ETAP / KOLEJNY ETAP / OSTATNI ETAP pokazuje kolejność technologii "
            "dla danego produktu lub półproduktu. Na tym etapie wszystkie pozycje mają "
            "status PLANOWANE — nie można ich jeszcze rozpocząć z widoku pracownika."
        )
        note.setObjectName("hint")
        note.setWordWrap(True)
        root.addWidget(note)

        self.department_combo.currentIndexChanged.connect(self._render)
        self._render()
        mark_update_check("planner:department_plan_open")

    @staticmethod
    def _format_number(value: object) -> str:
        number = float(value or 0)
        if number.is_integer():
            return str(int(number))
        return f"{number:.2f}".rstrip("0").rstrip(".")

    @classmethod
    def _format_hours(cls, value: object) -> str:
        return f"{cls._format_number(value)} h"

    def _render(self, *_args) -> None:
        department = str(self.department_combo.currentData() or "")
        rows = self.store.list_accepted_department_plan(department)
        self.table.setRowCount(len(rows))

        for row_index, row in enumerate(rows):
            subject = (
                f'{row.get("subject_symbol") or "—"} • '
                f'{row.get("subject_name") or ""}'
            ).strip(" •")
            if int(row.get("has_time_norm") or 0):
                load_text = f'{self._format_number(row.get("load_minutes", 0))} min'
            else:
                load_text = "BRAK NORMY"

            values = [
                row.get("department") or "—",
                row.get("order_code") or "—",
                row.get("shipping") or "—",
                row.get("ral") or "—",
                row.get("source_kind") or "—",
                subject,
                row.get("operation_name") or "—",
                row.get("plan_stage") or "—",
                self._format_number(row.get("planned_quantity", 0)),
                load_text,
                row.get("plan_status") or "PLANOWANE",
            ]
            self.table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                self.table.setItem(
                    row_index,
                    column_index,
                    QTableWidgetItem(str(value)),
                )


class PlanPublicationView(QWidget):
    def __init__(self, store: MetalboxStore, parent=None):
        super().__init__(parent)
        self.store = store
        self.preview: dict = {}
        self.last_result: dict | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(sp(8), sp(8), sp(8), sp(8))
        root.setSpacing(sp(12))

        info = QLabel(
            "Publikacja jest świadomym przejściem z planowania do realnej kolejki produkcyjnej. "
            "Tylko pozycje oznaczone GOTOWE zostaną opublikowane. Pozycje z brakującą kartą "
            "produktu, technologią, numerem ZL albo konfliktem z rozpoczętą produkcją pozostaną "
            "zablokowane. Planista jest modułem Kierownika / Administratora."
        )
        info.setObjectName("hint")
        info.setWordWrap(True)
        root.addWidget(info)

        cards = QHBoxLayout()
        self.ready_card = card("Gotowe", "0", "pozycji planu", 190)
        self.blocked_card = card("Zablokowane", "0", "wymagają poprawy", 200)
        self.subject_card = card("Elementy", "0", "produktów / półproduktów", 210)
        self.stale_card = card("Do wycofania", "0", "stare nieaktywne pozycje", 210)
        self.protected_card = card("Chronione", "0", "rozpoczęta produkcja", 210)
        cards.addWidget(self.ready_card)
        cards.addWidget(self.blocked_card)
        cards.addWidget(self.subject_card)
        cards.addWidget(self.stale_card)
        cards.addWidget(self.protected_card)
        cards.addStretch(1)
        root.addLayout(cards)

        self.table = compact_table(
            [
                "Stan",
                "Akcja",
                "Nr ZL",
                "Symbol",
                "Nazwa",
                "Termin",
                "RAL",
                "Elementy",
                "Powód / uwagi",
            ],
            [],
            [110, 135, 115, 160, 235, 115, 80, 250, 420],
            470,
        )
        root.addWidget(self.table, 1)

        warning = QLabel(
            "Po publikacji pozycje GOTOWE stają się realnymi kolejkami produkcyjnymi. "
            "Pracownik może wtedy rozpocząć pierwszą operację zgodnie z technologią. "
            "Ponowna publikacja tego samego planu aktualizuje nieaktywne pozycje zamiast je dublować. "
            "Pozycja z rozpoczętą produkcją nie jest nadpisywana automatycznie."
        )
        warning.setObjectName("hint")
        warning.setWordWrap(True)
        root.addWidget(warning)

        footer = QHBoxLayout()
        footer.addStretch(1)
        self.publish_button = QPushButton("Publikuj gotowe pozycje")
        self.publish_button.setObjectName("primary")
        self.publish_button.clicked.connect(self._publish)
        footer.addWidget(self.publish_button)
        root.addLayout(footer)

        self._refresh()
        mark_update_check("planner:publication_preview")

    @staticmethod
    def _set_card_value(frame: QFrame, value: object) -> None:
        label = frame.findChild(QLabel, "cardValue")
        if label is not None:
            label.setText(str(value))

    def _refresh(self) -> None:
        try:
            self.preview = self.store.get_plan_publication_preview(rebuild=True)
        except Exception as exc:
            app_log(f"Błąd podglądu publikacji planu: {exc}", "ERROR")
            QMessageBox.critical(
                self,
                "Błąd publikacji planu",
                "Nie udało się przygotować podglądu publikacji. "
                "Szczegóły zapisano w logu.",
            )
            self.preview = {
                "eligible_rows": [],
                "blocked_rows": [],
                "eligible_count": 0,
                "blocked_count": 0,
                "eligible_subject_count": 0,
                "removable_stale_count": 0,
                "protected_stale_count": 0,
            }

        self._set_card_value(self.ready_card, self.preview.get("eligible_count", 0))
        self._set_card_value(self.blocked_card, self.preview.get("blocked_count", 0))
        self._set_card_value(
            self.subject_card,
            self.preview.get("eligible_subject_count", 0),
        )
        self._set_card_value(
            self.stale_card,
            self.preview.get("removable_stale_count", 0),
        )
        self._set_card_value(
            self.protected_card,
            self.preview.get("protected_stale_count", 0),
        )

        rows: list[dict] = []
        for row in self.preview.get("eligible_rows", []):
            rows.append({**row, "_state": "GOTOWE"})
        for row in self.preview.get("blocked_rows", []):
            rows.append({**row, "_state": "BLOKADA"})

        self.table.setRowCount(len(rows))
        for row_index, row in enumerate(rows):
            subjects = ", ".join(
                f'{subject.get("source_kind", "")}: {subject.get("symbol", "")}'
                for subject in row.get("subjects", [])
            ) or "—"
            reasons = " • ".join(row.get("reasons", [])) or (
                "Pozycja gotowa do publikacji."
            )
            values = [
                row.get("_state", "—"),
                row.get("action", "—"),
                row.get("normalized_order_code") or row.get("order_code") or "—",
                row.get("symbol") or "—",
                row.get("name") or "—",
                row.get("deadline") or row.get("shipping") or "—",
                row.get("ral") or "—",
                subjects,
                reasons,
            ]
            self.table.setRowHeight(row_index, sp(40))
            for column_index, value in enumerate(values):
                self.table.setItem(
                    row_index,
                    column_index,
                    QTableWidgetItem(str(value)),
                )

        can_publish = (
            int(self.preview.get("eligible_count", 0)) > 0
            or int(self.preview.get("removable_stale_count", 0)) > 0
        )
        self.publish_button.setEnabled(can_publish)

    def _publish(self) -> None:
        eligible = int(self.preview.get("eligible_count", 0))
        blocked = int(self.preview.get("blocked_count", 0))
        stale = int(self.preview.get("removable_stale_count", 0))

        if eligible <= 0 and stale <= 0:
            return

        answer = QMessageBox.question(
            self,
            "Publikuj plan do produkcji",
            f"Gotowe pozycje: {eligible}\n"
            f"Zablokowane: {blocked}\n"
            f"Stare nieaktywne do wycofania: {stale}\n\n"
            "Po potwierdzeniu gotowe pozycje pojawią się w realnych kolejkach działów "
            "i pracownik będzie mógł rozpocząć produkcję. Kontynuować?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        try:
            result = self.store.publish_accepted_department_plan(
                actor="development-user"
            )
        except ValueError as exc:
            app_log(f"Publikacja planu zablokowana: {exc}", "ERROR")
            QMessageBox.warning(
                self,
                "Publikacja zablokowana",
                str(exc),
            )
            self._refresh()
            return
        except Exception as exc:
            app_log(f"Błąd publikacji planu: {exc}", "ERROR")
            QMessageBox.critical(
                self,
                "Błąd publikacji planu",
                "Nie udało się opublikować planu. Szczegóły zapisano w logu.",
            )
            return

        self.last_result = result
        mark_update_check("planner:publication_done")
        if (
            int(result.get("created_orders", 0)) == 0
            and int(result.get("created_items", 0)) == 0
            and int(result.get("removed_items", 0)) == 0
        ):
            mark_update_check("planner:publication_repeat_safe")

        app_log(
            "Publikacja planu: "
            f"nowe_zl={result['created_orders']}, "
            f"nowe_pozycje={result['created_items']}, "
            f"aktualizacje={result['updated_items']}, "
            f"wycofane={result['removed_items']}, "
            f"operacje={result['operation_count']}, "
            f"blokady={result['blocked_rows']}"
        )

        QMessageBox.information(
            self,
            "Plan opublikowany",
            f'Nowe ZL: {result["created_orders"]}\n'
            f'Nowe pozycje: {result["created_items"]}\n'
            f'Zaktualizowane pozycje: {result["updated_items"]}\n'
            f'Wycofane nieaktywne: {result["removed_items"]}\n'
            f'Operacje w kolejkach: {result["operation_count"]}\n'
            f'Pozycje zablokowane: {result["blocked_rows"]}',
        )
        self._refresh()



class PlanSourcesView(QWidget):
    """Źródła planu: niezależne kopie i podgląd bez publikowania do produkcji."""

    def __init__(self, sources: PlanSources, request_check: Callable, parent=None, prepare_combined: Callable | None = None):
        super().__init__(parent)
        self.sources = sources
        self.request_check = request_check
        self.prepare_combined = prepare_combined
        self.source_ids: list[str] = []
        root = QVBoxLayout(self)
        root.setSpacing(sp(10))
        hint = QLabel(
            "Możesz wskazać dwa lub więcej niezależnych Exceli. Każdy jest czytany tylko "
            "na czas kopiowania do lokalnego snapshotu. Zmiany wykryte automatycznie "
            "NIE trafiają bez akceptacji do zleceń ani kolejek działów."
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        root.addWidget(hint)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["Źródło", "Plik / folder", "Co ile", "Aktywne", "Ostatni odczyt", "Stan", "Zmiany"]
        )
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._select_source)
        root.addWidget(self.table, 1)

        inputs = QGridLayout()
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("np. Plan główny / Plan malarni")
        self.mode_combo = QComboBox()
        self.mode_combo.addItem("Plik Excel", "file")
        self.mode_combo.addItem("Folder z kopiami Excel", "folder")
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("Ścieżka pliku lub folderu źródłowego")
        self.exclude_edit = QLineEdit()
        self.exclude_edit.setPlaceholderText("np. ~$*;*archiwum*;*stary*")
        self.exclude_edit.setText("~$*")
        self.selected_file_edit = QLineEdit()
        self.selected_file_edit.setPlaceholderText("Wybierz właściwą kopię, jeśli jest więcej niż jedna")
        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(30, 86400)
        self.interval_spin.setValue(120)
        self.interval_spin.setSuffix(" s")
        self.enabled_check = QCheckBox("Monitoruj automatycznie")
        self.enabled_check.setChecked(True)
        browse = QPushButton("Wybierz plik / folder…")
        browse.clicked.connect(self._browse)
        choose_file = QPushButton("Wybierz Excela z folderu…")
        choose_file.clicked.connect(self._choose_folder_file)
        inputs.addWidget(QLabel("Typ źródła:"), 0, 0)
        inputs.addWidget(self.mode_combo, 0, 1)
        inputs.addWidget(QLabel("Nazwa źródła:"), 1, 0)
        inputs.addWidget(self.name_edit, 1, 1)
        inputs.addWidget(QLabel("Ścieżka:"), 2, 0)
        inputs.addWidget(self.path_edit, 2, 1)
        inputs.addWidget(browse, 2, 2)
        inputs.addWidget(QLabel("Wyklucz nazwy:"), 3, 0)
        inputs.addWidget(self.exclude_edit, 3, 1)
        inputs.addWidget(QLabel("Wybrana kopia:"), 4, 0)
        inputs.addWidget(self.selected_file_edit, 4, 1)
        inputs.addWidget(choose_file, 4, 2)
        inputs.addWidget(QLabel("Interwał:"), 5, 0)
        inputs.addWidget(self.interval_spin, 5, 1)
        inputs.addWidget(self.enabled_check, 6, 1)
        self.mode_combo.currentIndexChanged.connect(self._mode_changed)
        root.addLayout(inputs)

        actions = QHBoxLayout()
        self.create_button = QPushButton("Dodaj źródło")
        self.create_button.setObjectName("primary")
        self.create_button.clicked.connect(self._add)
        actions.addWidget(self.create_button)
        update = QPushButton("Zapisz zmiany zaznaczonego")
        update.clicked.connect(self._update)
        actions.addWidget(update)
        mapping_button = QPushButton("Dopasuj kolumny źródła")
        mapping_button.clicked.connect(self._configure_source_mapping)
        actions.addWidget(mapping_button)
        check = QPushButton("Sprawdź wszystkie teraz")
        check.clicked.connect(self._check)
        actions.addWidget(check)
        if self.prepare_combined is not None:
            prepare = QPushButton("Przygotuj do akceptacji")
            prepare.clicked.connect(self.prepare_combined)
            actions.addWidget(prepare)
        problems = QPushButton("Pokaż konflikty")
        problems.clicked.connect(self._show_conflicts)
        actions.addWidget(problems)
        resolve = QPushButton("Rozstrzygnij ZL")
        resolve.clicked.connect(self._resolve_conflict)
        actions.addWidget(resolve)
        refresh = QPushButton("Odśwież")
        refresh.clicked.connect(self.refresh_data)
        actions.addWidget(refresh)
        actions.addStretch(1)
        root.addLayout(actions)

        self.conflict_label = QLabel()
        self.conflict_label.setWordWrap(True)
        self.conflict_label.setObjectName("hint")
        root.addWidget(self.conflict_label)
        self.refresh_data()
        self._mode_changed()

    def _mode_changed(self, *_args) -> None:
        folder = self.mode_combo.currentData() == "folder"
        self.exclude_edit.setEnabled(folder)
        self.selected_file_edit.setEnabled(folder)

    def _browse(self) -> None:
        if self.mode_combo.currentData() == "folder":
            path = QFileDialog.getExistingDirectory(
                self, "Wybierz folder z kopiami Excel", ""
            )
        else:
            path, _ = QFileDialog.getOpenFileName(
                self, "Wybierz źródło Excel", "", "Excel (*.xlsx *.xlsm)"
            )
        if path:
            self.path_edit.setText(path)
            self.selected_file_edit.clear()
            if not self.name_edit.text().strip():
                self.name_edit.setText(Path(path).stem if Path(path).suffix else Path(path).name)

    def _choose_folder_file(self) -> None:
        if self.mode_combo.currentData() != "folder":
            QMessageBox.information(
                self, "Plik źródłowy", "Najpierw wybierz typ „Folder z kopiami Excel”."
            )
            return
        try:
            candidates = self.sources.folder_candidates(
                self.path_edit.text(),
                exclude_patterns=self.exclude_edit.text(),
            )
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Lista kopii Excel", str(exc))
            return
        if not candidates:
            QMessageBox.information(
                self, "Lista kopii Excel",
                "Brak pasujących plików. Sprawdź wzorce wykluczenia."
            )
            return
        name, ok = QInputDialog.getItem(
            self, "Wybierz właściwego Excela",
            "Dostępne pliki źródłowe:", candidates, 0, False,
        )
        if ok:
            self.selected_file_edit.setText(name)

    def _configure_source_mapping(self) -> None:
        source_id = self._selected_id()
        if not source_id:
            QMessageBox.information(
                self, "Mapowanie źródła", "Najpierw zapisz i zaznacz źródło Excel."
            )
            return
        try:
            snapshot_path, source_name = self.sources.mapping_snapshot(source_id)
            source = next(
                src for src in self.sources.list_sources() if src["id"] == source_id
            )
            dialog = PlanColumnMappingDialog(
                snapshot_path, source_name, self,
                saved=source.get("column_mapping") or {},
            )
            if dialog.exec() != QDialog.Accepted:
                return
            self.sources.update_source(
                source_id,
                column_mapping={
                    "sheet_name": dialog.result_sheet_name,
                    "header_row": dialog.result_header_row,
                    "mapping": dialog.result_mapping,
                },
            )
            self.refresh_data()
            self.request_check()
        except (OSError, ValueError, TypeError) as exc:
            QMessageBox.warning(self, "Mapowanie źródła", str(exc))

    def _selected_id(self) -> str | None:
        index = self.table.currentRow()
        return self.source_ids[index] if 0 <= index < len(self.source_ids) else None

    def _select_source(self) -> None:
        source_id = self._selected_id()
        if not source_id:
            return
        source = next(
            (item for item in self.sources.list_sources() if item["id"] == source_id), None
        )
        if source is None:
            return
        self.mode_combo.setCurrentIndex(
            max(0, self.mode_combo.findData(source.get("mode", "file")))
        )
        self.name_edit.setText(source["name"])
        self.path_edit.setText(source["path"])
        self.exclude_edit.setText(source.get("exclude_patterns", "~$*"))
        self.selected_file_edit.setText(source.get("selected_file", ""))
        self.interval_spin.setValue(int(source["interval_seconds"]))
        self.enabled_check.setChecked(bool(source["enabled"]))

    def _add(self) -> None:
        try:
            self.sources.add_source(
                name=self.name_edit.text(), path=self.path_edit.text(),
                interval_seconds=self.interval_spin.value(),
                enabled=self.enabled_check.isChecked(),
                mode=str(self.mode_combo.currentData()),
                selected_file=self.selected_file_edit.text(),
                exclude_patterns=self.exclude_edit.text(),
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Źródło Excel", str(exc))
            return
        self.refresh_data()

    def _update(self) -> None:
        source_id = self._selected_id()
        if source_id is None:
            QMessageBox.information(self, "Źródło Excel", "Najpierw zaznacz źródło.")
            return
        try:
            self.sources.update_source(
                source_id, name=self.name_edit.text(), path=self.path_edit.text(),
                interval_seconds=self.interval_spin.value(),
                enabled=self.enabled_check.isChecked(),
                mode=str(self.mode_combo.currentData()),
                selected_file=self.selected_file_edit.text(),
                exclude_patterns=self.exclude_edit.text(),
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Źródło Excel", str(exc))
            return
        self.refresh_data()

    def _check(self) -> None:
        self.request_check()
        QMessageBox.information(
            self, "Kontrola źródeł", "Rozpoczęto kontrolę aktywnych Exceli w tle. "
            "Wybierz „Odśwież”, aby zobaczyć najnowsze wyniki."
        )

    def _show_conflicts(self) -> None:
        conflicts = self.sources.check_conflicts()
        if not conflicts:
            QMessageBox.information(self, "Konflikty planów", "Brak wspólnych pozycji między źródłami.")
            return
        lines = []
        for row in conflicts:
            lines.append(f'{row["status"]}: {row["order_code"]} / {row["symbol"]}')
            for detail in row.get("details", []):
                lines.append(
                    f'    {detail["source"]}: {detail["quantity"]} szt., '
                    f'termin {detail["shipping"] or "—"}, '
                    f'RAL {detail["ral"] or "—"}'
                )
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Konflikty i duplikaty Excel")
        dialog.setText(
            f'Wspólne pozycje: {len(conflicts)}. '
            "Sprawdź szczegóły przed ręczną akceptacją planu."
        )
        dialog.setDetailedText("\n".join(lines))
        dialog.exec()

    def _resolve_conflict(self) -> None:
        unresolved = [
            item for item in self.sources.check_conflicts()
            if not item.get("chosen_source_id") and not item.get("keep_all")
        ]
        if not unresolved:
            QMessageBox.information(
                self, "Konflikty Excel", "Brak nierozstrzygniętych pozycji."
            )
            return
        labels = [
            f'{item["order_code"]} / {item["symbol"]} • {item["status"]}'
            for item in unresolved
        ]
        chosen, ok = QInputDialog.getItem(
            self, "Rozstrzygnij pozycję",
            "Wybierz zlecenie i produkt:", labels, 0, False,
        )
        if not ok:
            return
        item = unresolved[labels.index(chosen)]
        grouped: dict[str, list[dict]] = {}
        for detail in item["details"]:
            grouped.setdefault(detail["source_id"], []).append(detail)
        all_option = "Zachowaj wszystkie — osobne partie z każdego Excela"
        source_ids = list(grouped)
        options = [all_option] + [
            f'{grouped[source_id][0]["source"]} • '
            f'{len(grouped[source_id])} pozycji w tym Excelu'
            for source_id in source_ids
        ]
        selected, ok = QInputDialog.getItem(
            self, "Rozstrzygnij partie produktu",
            "Wybierz źródło nadrzędne lub zachowaj odrębne partie:",
            options, 0, False,
        )
        if not ok:
            return
        keep_all = selected == all_option
        source_id = "" if keep_all else source_ids[options.index(selected) - 1]
        details = "\n".join(
            f'{item_detail["source"]}: {item_detail["quantity"]} szt., '
            f'termin {item_detail["shipping"] or "—"}, '
            f'RAL {item_detail["ral"] or "—"}'
            for item_detail in item["details"]
        )
        warning = (
            "Wszystkie pozycje z obu Exceli zostaną zachowane oddzielnie. "
            "To może podwoić ilość, jeżeli są to w rzeczywistości kopie "
            "tej samej partii. Potwierdź tylko dla rzeczywiście różnych partii."
            if keep_all else
            "We wspólnym podglądzie pozostaną pozycje wyłącznie z wybranego "
            "źródła. Pozostałe wiersze nie będą doliczane."
        )
        confirm = QMessageBox.question(
            self, "Potwierdź rozstrzygnięcie ZL",
            f'Pozycja {item["order_code"]} / {item["symbol"]}\n\n'
            f'{details}\n\n{warning}\n\n'
            "Wybór wygaśnie po zmianie zawartości któregokolwiek Excela. "
            "Sama decyzja nie zatwierdza ani nie publikuje planu.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return
        try:
            self.sources.resolve_conflict(
                order_code=item["order_code"],
                symbol=item["symbol"],
                chosen_source_id=source_id,
                keep_all=keep_all, expected_versions=item["versions"],
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Nie zapisano wyboru", str(exc))
            return
        self.refresh_data()

    def refresh_data(self) -> None:
        sources = self.sources.list_sources()
        self.source_ids = [item["id"] for item in sources]
        self.table.setRowCount(len(sources))
        for row_index, source in enumerate(sources):
            status = self.sources.get_state(source["id"])
            changes = status.get("change_counts") or {}
            info = (
                f'N: {changes.get("added", 0)} '
                f'Z: {changes.get("changed", 0)} '
                f'U: {changes.get("removed", 0)}'
            )
            values = [
                source["name"],
                (f'{source["path"]} / {source.get("selected_file") or "(wybierz kopię)"}'
                 if source.get("mode") == "folder" else source["path"]),
                f'{source["interval_seconds"]} s',
                "TAK" if source["enabled"] else "NIE",
                str(status.get("checked_at") or "—")[:19].replace("T", " "),
                status.get("status") or "NIE SPRAWDZONO", info,
            ]
            for col, value in enumerate(values):
                self.table.setItem(row_index, col, QTableWidgetItem(str(value)))
        self.table.resizeColumnsToContents()
        conflicts = self.sources.check_conflicts()
        pending = sum(
            not c.get("chosen_source_id") and not c.get("keep_all")
            for c in conflicts
        )
        self.conflict_label.setText(
            f"Pozycje wymagające rozstrzygnięcia: {pending} • "
            f"rozstrzygnięte: {len(conflicts) - pending}. "
            "Wybory tracą ważność, gdy zmieni się źródłowy Excel. "
            "Zatwierdzenie planu nadal wymaga osobnej decyzji kierownika."
        )


class PlannerPage(PageBase):
    def __init__(self, go_home: Callable, store: MetalboxStore):
        super().__init__(
            "Planista",
            go_home,
            "Excel pozostaje nadrzędnym źródłem planu. Metalbox analizuje wyłącznie lokalny snapshot.",
        )
        self.store = store
        self.plan_sources = PlanSources(MULTI_PLAN_SOURCES_DIR)
        self._source_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='metalbox-excel')
        self._source_tasks: dict[str, object] = {}
        self.current_snapshot: dict | None = None
        self.current_diff = {"added": [], "changed": [], "removed": []}
        self._inline_view: QWidget | None = None

        self.view_stack = QStackedWidget()
        self.root.addWidget(self.view_stack, 1)

        self.main_view = QWidget()
        main_layout = QVBoxLayout(self.main_view)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(sp(14))
        self.view_stack.addWidget(self.main_view)

        controls = QHBoxLayout()

        self.shipping_filter = QComboBox()
        self.shipping_filter.addItems(["Wszystkie terminy", "Dzisiaj", "Ten tydzień", "Bez terminu"])
        self.shipping_filter.setToolTip("Filtr dotyczy tylko tabeli. Akceptacja obejmuje cały plan.")
        self.shipping_filter.currentIndexChanged.connect(self._filter_shipping)
        controls.addWidget(self.shipping_filter)

        approval_btn = QPushButton("Do akceptacji")
        approval_btn.clicked.connect(self._open_approval)
        controls.addWidget(approval_btn)

        bom_btn = QPushButton("Zapotrzebowanie BOM")
        bom_btn.clicked.connect(self._open_bom_requirements)
        controls.addWidget(bom_btn)

        load_btn = QPushButton("Obciążenie działów")
        load_btn.clicked.connect(self._open_department_load)
        controls.addWidget(load_btn)

        department_plan_btn = QPushButton("Plan działów")
        department_plan_btn.clicked.connect(self._open_department_plan)
        controls.addWidget(department_plan_btn)

        publish_btn = QPushButton("Publikacja planu")
        publish_btn.clicked.connect(self._open_publication)
        controls.addWidget(publish_btn)

        changes_btn = QPushButton("Zmiany Excel")
        changes_btn.clicked.connect(self._show_changes)
        controls.addWidget(changes_btn)

        sources_btn = QPushButton("Źródła Excel (2+)")
        sources_btn.clicked.connect(self._open_excel_sources)
        controls.addWidget(sources_btn)

        mapping_btn = QPushButton("Dopasuj kolumny")
        mapping_btn.clicked.connect(lambda: self._import_snapshot(force_mapping=True))
        controls.addWidget(mapping_btn)

        import_btn = QPushButton("Import snapshot")
        import_btn.setObjectName("primary")
        import_btn.clicked.connect(lambda: self._import_snapshot(force_mapping=False))
        controls.addWidget(import_btn)

        controls.addStretch(1)
        main_layout.addLayout(controls)

        self.snapshot_info = QLabel(
            "Brak snapshotu planu. Oryginalny Excel nie jest analizowany bezpośrednio."
        )
        self.snapshot_info.setObjectName("hint")
        self.snapshot_info.setWordWrap(True)
        self.snapshot_info.setMaximumWidth(sp(1320))
        main_layout.addWidget(self.snapshot_info)

        self.multi_source_status = QLabel("Źródła automatyczne: nieskonfigurowane.")
        self.multi_source_status.setObjectName("hint")
        self.multi_source_status.setWordWrap(True)
        main_layout.addWidget(self.multi_source_status)

        self.table = compact_table(
            ["Nr ZL", "Symbol", "Nazwa", "Ilość", "Wysyłka", "RAL", "Zmiana"],
            [],
            [120, 180, 310, 90, 140, 100, 150],
            330,
        )
        self.table.setToolTip("Dwuklik na pozycji bez symbolu • przypisz produkt z katalogu do tej partii")
        self.table.cellDoubleClicked.connect(self._link_product)
        main_layout.addWidget(self.table, alignment=Qt.AlignLeft)

        lower = QHBoxLayout()
        self.rows_card = card("Pozycje snapshotu", "0", "wierszy planu", 230)
        self.added_card = card("Nowe", "0", "od poprzedniego snapshotu", 230)
        self.changed_card = card("Zmienione", "0", "od poprzedniego snapshotu", 230)
        self.removed_card = card("Usunięte", "0", "od poprzedniego snapshotu", 220)
        self.approval_card = card(
            "Do akceptacji",
            "0",
            "względem zaakceptowanego planu",
            240,
        )
        lower.addWidget(self.rows_card)
        lower.addWidget(self.added_card)
        lower.addWidget(self.changed_card)
        lower.addWidget(self.removed_card)
        lower.addWidget(self.approval_card)
        lower.addStretch(1)
        main_layout.addLayout(lower)

        info = QFrame()
        info.setObjectName("panel")
        info.setMaximumWidth(sp(1180))
        layout = QVBoxLayout(info)
        layout.addWidget(QLabel("<b>Bezpieczny import planu</b>"))
        desc = QLabel(
            "1. Metalbox otwiera źródłowy Excel tylko na czas kopiowania bajtów. "
            "2. Uchwyt źródła zostaje zamknięty. "
            "3. Dopiero lokalny snapshot jest parsowany i porównywany. "
            "4. Ten etap jest wyłącznie podglądem — nie zmienia jeszcze zleceń."
        )
        desc.setWordWrap(True)
        desc.setObjectName("hint")
        layout.addWidget(desc)
        main_layout.addWidget(info, alignment=Qt.AlignLeft)
        main_layout.addStretch(1)

        self._load_latest_snapshot()
        self._excel_timer = QTimer(self)
        self._excel_timer.timeout.connect(self._poll_excel_sources)
        self._excel_timer.start(5000)
        self._poll_excel_sources(force=True)

    def _open_excel_sources(self) -> None:
        view = PlanSourcesView(
            self.plan_sources, lambda: self._poll_excel_sources(force=True),
            prepare_combined=self._prepare_merged_sources,
        )
        self._show_inline_widget(view, "Planista / Monitorowane źródła Excel")

    def _prepare_merged_sources(self) -> None:
        if self._source_tasks:
            QMessageBox.information(
                self, "Planista", "Trwa sprawdzanie źródeł. Przygotuj plan po zakończeniu odczytu."
            )
            return
        try:
            preview = self.plan_sources.build_combined_preview()
        except ValueError as exc:
            QMessageBox.warning(self, "Blokada wspólnego planu", str(exc))
            return
        answer = QMessageBox.question(
            self, "Przygotuj plan do akceptacji",
            f'Zbudować wspólny podgląd z {len(preview["sources"])} źródeł, '
            f'{preview["row_count"]} pozycji?\n\n'
            "To nie zatwierdzi planu i nie zmieni kolejki produkcji. "
            "Dopiero osobna akceptacja kierownika i publikacja zmieniają stan programu.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        try:
            latest_preview = self.plan_sources.build_combined_preview()
            original_versions = {
                item["id"]: item["sha256"] for item in preview["sources"]
            }
            latest_versions = {
                item["id"]: item["sha256"] for item in latest_preview["sources"]
            }
            if original_versions != latest_versions or preview["rows"] != latest_preview["rows"]:
                raise ValueError(
                    "Źródła zmieniły się podczas decyzji. Sprawdź Excele ponownie."
                )
            preview = latest_preview
            content = json.dumps(
                {"schema": 1, **preview}, ensure_ascii=False,
                sort_keys=True, indent=2,
            )
            raw = content.encode("utf-8")
            checksum = hashlib.sha256(raw).hexdigest()
            snapshot_dir = MULTI_PLAN_SOURCES_DIR / "combined_snapshots"
            snapshot_dir.mkdir(parents=True, exist_ok=True)
            combined_path = snapshot_dir / f'combined-{checksum[:24]}.json'
            temp = combined_path.with_suffix(".json.tmp")
            try:
                temp.write_bytes(raw)
                os.replace(temp, combined_path)
            finally:
                temp.unlink(missing_ok=True)
            previous = self.store.get_latest_plan_snapshot()
            previous_rows = (
                self.store.list_plan_snapshot_rows(int(previous["id"]))
                if previous is not None else []
            )
            snapshot = self.store.create_plan_snapshot(
                source_name="WSPÓLNY PLAN: " + ", ".join(
                    x["name"] for x in preview["sources"]
                ),
                snapshot_path=str(combined_path),
                sha256=checksum,
                size_bytes=len(raw),
                sheet_name="WIELE ŹRÓDEŁ",
                header_row=1,
                rows=preview["rows"],
            )
            self.current_diff = compare_plan_rows(previous_rows, preview["rows"])
            self.current_snapshot = snapshot
            self._render_rows(preview["rows"], self.current_diff)
            self._set_card_value(
                self.approval_card,
                self.store.get_plan_acceptance_preview(int(snapshot["id"]))["total_changes"],
            )
            self._return_to_plan()
            QMessageBox.information(
                self, "Wspólny snapshot przygotowany",
                "Wspólny plan zapisano jako PODGLĄD. Teraz wybierz „Do akceptacji”, "
                "aby obejrzeć zmiany i świadomie je zatwierdzić. "
                "Zlecenia produkcyjne nie zostały zmienione.",
            )
        except (OSError, ValueError) as exc:
            app_log(f"Wspólny plan Excel: {exc}", "ERROR")
            QMessageBox.critical(self, "Nie przygotowano planu", str(exc))

    def _poll_excel_sources(self, *_args, force: bool = False) -> None:
        # GUI nie otwiera plików Excel: kopiowanie i parsowanie działa w dwóch wątkach.
        for source_id, future in list(self._source_tasks.items()):
            if not future.done():
                continue
            try:
                result = future.result()
                if result.get("status") == "BŁĄD ODCZYTU":
                    app_log(
                        f'Źródło Excel {source_id}: {result.get("error")}', "WARN"
                    )
            except Exception as exc:
                app_log(f"Nieoczekiwany błąd monitorowania Excel: {exc}", "ERROR")
            del self._source_tasks[source_id]

        now = datetime.now(timezone.utc)
        for source in self.plan_sources.list_sources():
            if not source.get("enabled") or source["id"] in self._source_tasks:
                continue
            state = self.plan_sources.get_state(source["id"])
            checked = state.get("checked_at", "")
            try:
                elapsed = (now - datetime.fromisoformat(checked)).total_seconds()
            except (ValueError, TypeError):
                elapsed = float("inf")
            if not force and elapsed < int(source["interval_seconds"]):
                continue
            self._source_tasks[source["id"]] = self._source_executor.submit(
                self.plan_sources.scan, source["id"]
            )

        sources = self.plan_sources.list_sources()
        active = [s for s in sources if s.get("enabled")]
        errors = [
            s for s in active if self.plan_sources.get_state(s["id"]).get("status") == "BŁĄD ODCZYTU"
        ]
        pending = [
            s for s in active if self.plan_sources.get_state(s["id"]).get("status") == "NOWE ZMIANY"
        ]
        conflicts = self.plan_sources.check_conflicts()
        serious = sum(
            not c.get("chosen_source_id") and not c.get("keep_all")
            for c in conflicts
        )
        self.multi_source_status.setText(
            f'Automatyczne źródła Excel: {len(active)}/{len(sources)} aktywnych '
            f'• w kontroli: {len(self._source_tasks)} '
            f'• nowe zmiany: {len(pending)} '
            f'• błędy: {len(errors)} • konflikty: {serious}. '
            "Są tylko do weryfikacji; nie publikują samodzielnie zleceń."
        )
        if isinstance(self._inline_view, QWidget):
            for view in self._inline_view.findChildren(PlanSourcesView):
                view.refresh_data()

    def _clear_inline_view(self) -> None:
        if self._inline_view is None:
            return
        old = self._inline_view
        self._inline_view = None
        self.view_stack.removeWidget(old)
        old.deleteLater()

    def _return_to_plan(self) -> None:
        self.view_stack.setCurrentWidget(self.main_view)
        self._load_latest_snapshot()
        mark_update_check("planner:inline_return")

    def _show_inline_dialog(self, dialog: QDialog, title: str) -> None:
        self._clear_inline_view()

        wrapper = QWidget()
        root = QVBoxLayout(wrapper)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(sp(10))

        nav = QHBoxLayout()
        back_btn = QPushButton("← Wróć do planu")
        back_btn.clicked.connect(self._return_to_plan)
        nav.addWidget(back_btn)

        label = QLabel(title)
        label.setObjectName("detailTitle")
        nav.addWidget(label)
        nav.addStretch(1)
        root.addLayout(nav)

        dialog.setParent(wrapper)
        dialog.setWindowFlags(Qt.Widget)
        dialog.setModal(False)
        dialog.setVisible(True)
        root.addWidget(dialog, 1)

        dialog.accepted.connect(self._return_to_plan)
        dialog.rejected.connect(self._return_to_plan)

        self._inline_view = wrapper
        self.view_stack.addWidget(wrapper)
        self.view_stack.setCurrentWidget(wrapper)
        mark_update_check("planner:inline_view")

    def _show_inline_widget(self, widget: QWidget, title: str) -> None:
        self._clear_inline_view()

        wrapper = QWidget()
        root = QVBoxLayout(wrapper)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(sp(10))

        nav = QHBoxLayout()
        back_btn = QPushButton("← Wróć do planu")
        back_btn.clicked.connect(self._return_to_plan)
        nav.addWidget(back_btn)

        label = QLabel(title)
        label.setObjectName("detailTitle")
        nav.addWidget(label)
        nav.addStretch(1)
        root.addLayout(nav)

        widget.setParent(wrapper)
        root.addWidget(widget, 1)

        self._inline_view = wrapper
        self.view_stack.addWidget(wrapper)
        self.view_stack.setCurrentWidget(wrapper)
        mark_update_check("planner:inline_view")

    @staticmethod
    def _set_card_value(frame: QFrame, value: object) -> None:
        label = frame.findChild(QLabel, "cardValue")
        if label is not None:
            label.setText(str(value))

    @staticmethod
    def _format_quantity(value: object) -> str:
        if value is None:
            return "—"
        number = float(value)
        if number.is_integer():
            return str(int(number))
        return f"{number:.3f}".rstrip("0").rstrip(".")

    def _load_latest_snapshot(self) -> None:
        if (getattr(self.store,"identity",{}) or {}).get("role")=="PRACOWNIK":
            return
        snapshot = self.store.get_latest_plan_snapshot()
        if snapshot is None:
            self.table.setRowCount(0)
            return

        self.current_snapshot = snapshot
        rows = self.store.list_plan_snapshot_rows(int(snapshot["id"]))
        self.current_diff = {"added": [], "changed": [], "removed": []}
        self._render_rows(rows, self.current_diff)
        approval = self.store.get_plan_acceptance_preview(int(snapshot["id"]))
        self._set_card_value(self.approval_card, approval["total_changes"])
        self.snapshot_info.setText(
            f'Ostatni snapshot: {snapshot["source_name"]} • '
            f'{snapshot["row_count"]} pozycji • arkusz {snapshot["sheet_name"]} • '
            f'status: {snapshot["status"]}. '
            "Oryginalny Excel nie jest utrzymywany otwarty."
        )

    def _complete_snapshot_import(
        self,
        snapshot_info,
        parsed,
        previous_rows: list[dict],
    ) -> None:
        try:
            mark_update_check("planner:snapshot_parsed")
            diff = compare_plan_rows(previous_rows, parsed.rows)
            snapshot = self.store.create_plan_snapshot(
                source_name=snapshot_info.source_name,
                snapshot_path=str(snapshot_info.path),
                sha256=snapshot_info.sha256,
                size_bytes=snapshot_info.size_bytes,
                sheet_name=parsed.sheet_name,
                header_row=parsed.header_row,
                rows=parsed.rows,
            )
        except (OSError, ValueError) as exc:
            app_log(f"Import snapshotu planu nieudany: {exc}", "ERROR")
            QMessageBox.warning(
                self,
                "Nie udało się zaimportować planu",
                str(exc),
            )
            return
        except Exception as exc:
            app_log(f"Nieoczekiwany błąd importu snapshotu planu: {exc}", "ERROR")
            QMessageBox.critical(
                self,
                "Błąd importu planu",
                "Nie udało się utworzyć lub przeanalizować snapshotu. "
                "Szczegóły zapisano w logu.",
            )
            return

        self.current_snapshot = snapshot
        self.current_diff = diff
        self._render_rows(parsed.rows, diff)
        approval = self.store.get_plan_acceptance_preview(int(snapshot["id"]))
        self._set_card_value(self.approval_card, approval["total_changes"])
        self.snapshot_info.setText(
            f'Snapshot lokalny: {snapshot_info.path.name} • źródło: {snapshot_info.source_name} • '
            f'{len(parsed.rows)} pozycji • arkusz {parsed.sheet_name} • '
            f'nowe {len(diff["added"])} • zmienione {len(diff["changed"])} • '
            f'usunięte {len(diff["removed"])}. '
            "Oryginalny Excel został zamknięty przed parsowaniem."
        )

        mark_update_check("planner:snapshot_compared")
        app_log(
            "Plan Excel: utworzono i porównano snapshot "
            f"{snapshot_info.source_name} -> {snapshot_info.path.name}; "
            f"wiersze={len(parsed.rows)}, nowe={len(diff['added'])}, "
            f"zmienione={len(diff['changed'])}, usunięte={len(diff['removed'])}"
        )

    def _open_manual_plan_mapping(
        self,
        snapshot_info,
        previous_rows: list[dict],
        *,
        reason: str = "",
    ) -> None:
        saved = load_plan_column_mapping(snapshot_info.source_name)
        dialog = PlanColumnMappingDialog(
            snapshot_info.path,
            snapshot_info.source_name,
            self,
            saved=saved,
            reason=reason,
        )

        def apply_mapping() -> None:
            try:
                parsed = read_plan_snapshot(
                    snapshot_info.path,
                    sheet_name=dialog.result_sheet_name,
                    header_row=dialog.result_header_row,
                    mapping=dialog.result_mapping,
                )
                if dialog.remember_mapping:
                    save_plan_column_mapping(
                        snapshot_info.source_name,
                        {
                            "sheet_name": dialog.result_sheet_name,
                            "header_row": dialog.result_header_row,
                            "mapping": dialog.result_mapping,
                        },
                    )
                mark_update_check("planner:manual_mapping")
                app_log(
                    "Plan Excel: zapisano ręczne mapowanie kolumn "
                    f"dla {snapshot_info.source_name}: "
                    f"arkusz={dialog.result_sheet_name}, "
                    f"wiersz={dialog.result_header_row}, "
                    f"pola={sorted(dialog.result_mapping)}"
                )
                self._complete_snapshot_import(
                    snapshot_info,
                    parsed,
                    previous_rows,
                )
            except (OSError, ValueError) as exc:
                app_log(f"Ręczne mapowanie planu nieudane: {exc}", "ERROR")
                QMessageBox.warning(
                    self,
                    "Nie udało się odczytać mapowania",
                    str(exc),
                )
            except Exception as exc:
                app_log(
                    f"Nieoczekiwany błąd ręcznego mapowania planu: {exc}",
                    "ERROR",
                )
                QMessageBox.critical(
                    self,
                    "Błąd mapowania planu",
                    "Nie udało się zastosować mapowania kolumn. "
                    "Szczegóły zapisano w logu.",
                )

        dialog.accepted.connect(apply_mapping)
        self._show_inline_dialog(
            dialog,
            "Planista / Dopasuj kolumny",
        )

    def _import_snapshot(self, force_mapping: bool = False) -> None:
        filename, _filter = QFileDialog.getOpenFileName(
            self,
            "Wybierz plan produkcji Excel",
            "",
            "Excel (*.xlsx *.xlsm)",
        )
        if not filename:
            return

        source = Path(filename)
        previous = self.store.get_latest_plan_snapshot()
        previous_rows = (
            self.store.list_plan_snapshot_rows(int(previous["id"]))
            if previous is not None
            else []
        )

        try:
            snapshot_info = safe_snapshot(source, PLAN_SNAPSHOT_DIR)
            mark_update_check("planner:snapshot_created")
        except (OSError, ValueError) as exc:
            app_log(f"Utworzenie snapshotu planu nieudane: {exc}", "ERROR")
            QMessageBox.warning(
                self,
                "Nie udało się utworzyć snapshotu",
                str(exc),
            )
            return

        if force_mapping:
            self._open_manual_plan_mapping(
                snapshot_info,
                previous_rows,
                reason="Mapowanie ręczne wybrane przez użytkownika.",
            )
            return

        parsed = None
        saved = load_plan_column_mapping(snapshot_info.source_name)
        if saved:
            try:
                parsed = read_plan_snapshot(
                    snapshot_info.path,
                    sheet_name=str(saved.get("sheet_name", "")),
                    header_row=int(saved.get("header_row", 0) or 0),
                    mapping=dict(saved.get("mapping", {})),
                )
                app_log(
                    "Plan Excel: użyto zapamiętanego mapowania kolumn "
                    f"dla {snapshot_info.source_name}."
                )
            except (TypeError, ValueError) as exc:
                app_log(
                    "Zapamiętane mapowanie planu nie pasuje do pliku: "
                    f"{exc}",
                    "WARN",
                )
                parsed = None

        if parsed is None:
            try:
                parsed = read_plan_snapshot(snapshot_info.path)
            except ValueError as auto_exc:
                app_log(
                    f"Automatyczne rozpoznanie planu nieudane: {auto_exc}",
                    "WARN",
                )
                self._open_manual_plan_mapping(
                    snapshot_info,
                    previous_rows,
                    reason=str(auto_exc),
                )
                return
            except Exception as exc:
                app_log(
                    f"Nieoczekiwany błąd odczytu snapshotu planu: {exc}",
                    "ERROR",
                )
                QMessageBox.critical(
                    self,
                    "Błąd importu planu",
                    "Nie udało się przeanalizować snapshotu. "
                    "Szczegóły zapisano w logu.",
                )
                return

        self._complete_snapshot_import(
            snapshot_info,
            parsed,
            previous_rows,
        )

    def _link_product(self, index, _column):
        row = self.display_rows[index]
        if not self.current_snapshot or (row.get("symbol") and not row.get("linked")):
            return
        products = self.store.list_products()
        labels = ["Bez przypisania"] + [f'{p["symbol"]} • {p["name"]}' for p in products]
        choice, ok = QInputDialog.getItem(self, "Dopasuj tę partię", str(row.get("name","")), labels, 0, False)
        if not ok:
            return
        symbol = products[labels.index(choice)-1]["symbol"] if choice != labels[0] else ""
        try:
            self.store.link_plan_product(self.current_snapshot["id"],row["row_key"],symbol)
            self._load_latest_snapshot()
        except ValueError as exc:
            QMessageBox.warning(self, "Dopasowanie", str(exc))

    def _filter_shipping(self, *_):
        today = datetime.now().date()
        start = today - timedelta(days=today.weekday())
        mode = self.shipping_filter.currentIndex()
        for index in range(self.table.rowCount()):
            value = self.store._normalize_plan_deadline(self.table.item(index, 4).text())
            due = datetime.fromisoformat(value).date() if value else None
            visible = (not mode or (mode == 1 and due == today)
                       or (mode == 2 and due and start <= due < start + timedelta(days=7))
                       or (mode == 3 and not due))
            self.table.setRowHidden(index, not visible)

    def _render_rows(self, rows: list[dict], diff: dict) -> None:
        added_keys = {str(row["row_key"]) for row in diff.get("added", [])}
        changed_keys = {
            str(row["row_key"]) for row in diff.get("changed", [])
        }
        removed_rows = list(diff.get("removed", []))

        display_rows: list[tuple[dict, str]] = []
        for row in rows:
            key = str(row.get("row_key", ""))
            if key in added_keys:
                state = "NOWY"
            elif key in changed_keys:
                state = "ZMIENIONY"
            else:
                state = "BEZ ZMIAN"
            display_rows.append((row, state))

        for row in removed_rows:
            display_rows.append((row, "USUNIĘTY"))

        self.display_rows = [r for r, _ in display_rows]
        self.table.setRowCount(len(display_rows))
        for row_index, (row, state) in enumerate(display_rows):
            values = [
                row.get("order_code") or "—",
                row.get("symbol") or "—",
                row.get("name") or "—",
                self._format_quantity(row.get("quantity")),
                row.get("shipping") or "—",
                row.get("ral") or "—",
                state,
            ]
            self.table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                self.table.setItem(row_index, column_index, item)

        self._filter_shipping()
        self._set_card_value(self.rows_card, len(rows))
        self._set_card_value(self.added_card, len(diff.get("added", [])))
        self._set_card_value(self.changed_card, len(diff.get("changed", [])))
        self._set_card_value(self.removed_card, len(diff.get("removed", [])))

    def _open_publication(self) -> None:
        accepted = self.store.list_accepted_plan_items()
        if not accepted:
            QMessageBox.information(
                self,
                "Publikacja planu",
                "Najpierw zaakceptuj plan Excel w „Do akceptacji”.",
            )
            return

        view = PlanPublicationView(
            self.store,
            self,
        )
        self._show_inline_widget(
            view,
            "Planista / Publikacja planu",
        )

    def _open_department_plan(self) -> None:
        accepted = self.store.list_accepted_plan_items()
        if not accepted:
            QMessageBox.information(
                self,
                "Plan działów",
                "Najpierw zaakceptuj plan Excel w „Do akceptacji”.",
            )
            return

        before_orders = len(self.store.list_orders())
        try:
            load_summary = self.store.rebuild_accepted_plan_operation_loads()
            summary = self.store.accepted_department_plan_summary()
        except ValueError as exc:
            app_log(f"Nie można zbudować planu działów: {exc}", "ERROR")
            QMessageBox.warning(
                self,
                "Nie można zbudować planu działów",
                str(exc),
            )
            return
        except Exception as exc:
            app_log(f"Błąd planu działów: {exc}", "ERROR")
            QMessageBox.critical(
                self,
                "Błąd planu działów",
                "Nie udało się zbudować planu działów. "
                "Szczegóły zapisano w logu.",
            )
            return

        after_orders = len(self.store.list_orders())
        if before_orders != after_orders:
            raise RuntimeError(
                "Naruszono zasadę bezpieczeństwa: plan działów zmienił liczbę zleceń."
            )

        mark_update_check("planner:department_plan_calculated")
        if not summary.get("orders_changed", True):
            mark_update_check("planner:department_plan_no_orders")

        app_log(
            "Plan działów: zbudowano podgląd z zaakceptowanego planu; "
            f"działy={summary['department_count']}, "
            f"operacje={summary['row_count']}, "
            f"z_normą={summary['timed_operation_count']}, "
            f"bez_normy={summary['untimed_operation_count']}, "
            f"godziny={summary['total_load_hours']:.2f}, "
            f"źródłowe_operacje={load_summary['operation_count']}, "
            "zlecenia_zmienione=nie"
        )

        view = PlanDepartmentScheduleView(
            self.store,
            summary,
            self,
        )
        self._show_inline_widget(
            view,
            "Planista / Plan działów",
        )

    def _open_department_load(self) -> None:
        accepted = self.store.list_accepted_plan_items()
        if not accepted:
            QMessageBox.information(
                self,
                "Obciążenie działów",
                "Najpierw zaakceptuj plan Excel w „Do akceptacji”.",
            )
            return

        before_orders = len(self.store.list_orders())
        try:
            summary = self.store.rebuild_accepted_plan_operation_loads()
        except ValueError as exc:
            app_log(f"Nie można policzyć obciążenia działów: {exc}", "ERROR")
            QMessageBox.warning(
                self,
                "Nie można policzyć obciążenia",
                str(exc),
            )
            return
        except Exception as exc:
            app_log(f"Błąd obciążenia działów: {exc}", "ERROR")
            QMessageBox.critical(
                self,
                "Błąd obciążenia działów",
                "Nie udało się policzyć obciążenia działów. "
                "Szczegóły zapisano w logu.",
            )
            return

        after_orders = len(self.store.list_orders())
        if before_orders != after_orders:
            raise RuntimeError(
                "Naruszono zasadę bezpieczeństwa: obliczenie obciążenia zmieniło liczbę zleceń."
            )

        mark_update_check("planner:department_load_calculated")
        if not summary.get("orders_changed", True):
            mark_update_check("planner:department_load_no_orders")
        app_log(
            "Plan technologie: policzono obciążenie działów; "
            f"działy={summary['department_count']}, "
            f"operacje={summary['operation_count']}, "
            f"z_normą={summary['timed_operation_count']}, "
            f"bez_normy={summary['untimed_operation_count']}, "
            f"bez_technologii={summary['subjects_without_technology_count']}, "
            f"godziny={summary['total_load_hours']:.2f}, "
            "zlecenia_zmienione=nie"
        )

        dialog = PlanDepartmentLoadDialog(
            self.store,
            summary,
            self,
        )
        self._show_inline_dialog(
            dialog,
            "Planista / Obciążenie działów",
        )

    def _open_bom_requirements(self) -> None:
        accepted = self.store.list_accepted_plan_items()
        if not accepted:
            QMessageBox.information(
                self,
                "Zapotrzebowanie BOM",
                "Najpierw zaakceptuj plan Excel w „Do akceptacji”.",
            )
            return

        before_orders = len(self.store.list_orders())
        try:
            summary = self.store.rebuild_accepted_plan_requirements()
        except ValueError as exc:
            app_log(f"Nie można rozwinąć planu przez BOM: {exc}", "ERROR")
            QMessageBox.warning(
                self,
                "Nie można rozwinąć BOM",
                str(exc),
            )
            return
        except Exception as exc:
            app_log(f"Błąd rozwinięcia planu przez BOM: {exc}", "ERROR")
            QMessageBox.critical(
                self,
                "Błąd zapotrzebowania BOM",
                "Nie udało się policzyć zapotrzebowania BOM. "
                "Szczegóły zapisano w logu.",
            )
            return

        after_orders = len(self.store.list_orders())
        if before_orders != after_orders:
            raise RuntimeError(
                "Naruszono zasadę bezpieczeństwa: obliczenie BOM zmieniło liczbę zleceń."
            )

        mark_update_check("planner:bom_requirements_calculated")
        if not summary.get("orders_changed", True):
            mark_update_check("planner:bom_requirements_no_orders")
        app_log(
            "Plan BOM: przeliczono zaakceptowany plan; "
            f"pozycje={summary['accepted_count']}, "
            f"dopasowane={summary['matched_plan_items']}, "
            f"do_weryfikacji={summary['review_plan_items']}, "
            f"bez_bom={summary['matched_without_bom']}, "
            f"wymagania={summary['requirements']}, "
            "zlecenia_zmienione=nie"
        )

        dialog = PlanBomRequirementsDialog(
            self.store,
            summary,
            self,
        )
        self._show_inline_dialog(
            dialog,
            "Planista / Zapotrzebowanie BOM",
        )

    def _open_approval(self) -> None:
        snapshot = self.store.get_latest_plan_snapshot()
        if snapshot is None:
            QMessageBox.information(
                self,
                "Do akceptacji",
                "Najpierw utwórz snapshot planu.",
            )
            return

        dialog = PlanApprovalDialog(
            self.store,
            int(snapshot["id"]),
            self, sources=self.plan_sources,
        )
        dialog.accepted.connect(
            lambda: self._mark_accepted_excel_sources(dialog.accepted_sources)
        )
        self._show_inline_dialog(
            dialog,
            "Planista / Do akceptacji",
        )

    def _mark_accepted_excel_sources(self, versions: list[dict]) -> None:
        if not versions:
            return
        try:
            count = self.plan_sources.acknowledge_accepted_sources(versions)
            app_log(f"Akceptacja wspólnego planu: potwierdzono {count} źródeł.")
            self._poll_excel_sources()
        except (OSError, ValueError, TypeError) as exc:
            app_log(f"Nie potwierdzono źródeł po akceptacji: {exc}", "WARN")

    def _show_changes(self) -> None:
        if self.current_snapshot is None:
            QMessageBox.information(
                self,
                "Zmiany Excel",
                "Najpierw utwórz snapshot planu.",
            )
            return

        panel = QFrame()
        panel.setObjectName("panel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(sp(18), sp(18), sp(18), sp(18))
        layout.setSpacing(sp(12))

        title = QLabel("Zmiany względem poprzedniego snapshotu")
        title.setObjectName("detailTitle")
        layout.addWidget(title)

        summary = QHBoxLayout()
        summary.addWidget(
            card(
                "Nowe",
                str(len(self.current_diff.get("added", []))),
                "pozycji",
                220,
            )
        )
        summary.addWidget(
            card(
                "Zmienione",
                str(len(self.current_diff.get("changed", []))),
                "pozycji",
                220,
            )
        )
        summary.addWidget(
            card(
                "Usunięte",
                str(len(self.current_diff.get("removed", []))),
                "pozycji",
                220,
            )
        )
        summary.addStretch(1)
        layout.addLayout(summary)

        note = QLabel(
            "Zmiany są tylko podglądem i nie zostały jeszcze zastosowane do zleceń. "
            "Akceptacja planu odbywa się osobno w widoku „Do akceptacji”."
        )
        note.setObjectName("hint")
        note.setWordWrap(True)
        layout.addWidget(note)

        layout.addStretch(1)
        self._show_inline_widget(
            panel,
            "Planista / Zmiany Excel",
        )


class ProductEditorDialog(QDialog):
    def __init__(
        self,
        store: MetalboxStore,
        parent=None,
        product: dict | None = None,
    ):
        super().__init__(parent)
        self.store = store
        self.product: dict | None = None
        self.original_product = dict(product) if product is not None else None
        self.selected_hint_id: int | None = None
        self.setWindowTitle("Metalbox — nowy produkt")
        self.setModal(True)
        self.setMinimumWidth(sp(760))

        hints = self.store.list_product_hints(limit=5000)
        self.hints_by_name = {
            str(row["raw_name"]): int(row["id"])
            for row in hints
        }

        root = QVBoxLayout(self)
        root.setContentsMargins(sp(18), sp(18), sp(18), sp(18))
        root.setSpacing(sp(12))

        title = QLabel(
            f'Edytuj produkt {self.original_product["symbol"]}'
            if self.original_product is not None
            else "Dodaj produkt"
        )
        title.setObjectName("detailTitle")
        root.addWidget(title)

        stats = self.store.product_hint_stats()
        info = QLabel(
            f'Podpowiedzi ze starej dokumentacji: {stats["total"]} pozycji źródłowych • '
            f'{stats["unique_names"]} unikalnych nazw. '
            "Podpowiedź nie tworzy produktu — produkt powstaje dopiero po kliknięciu Zapisz."
        )
        info.setObjectName("hint")
        info.setWordWrap(True)
        root.addWidget(info)

        self.hint_combo = QComboBox()
        self.hint_combo.setEditable(True)
        self.hint_combo.addItem("")
        self.hint_combo.addItems(list(self.hints_by_name))
        self.hint_combo.setCurrentIndex(0)
        self.hint_combo.lineEdit().setPlaceholderText(
            "Zacznij wpisywać symbol lub nazwę, np. 1.437.68…"
        )
        self.hint_combo.activated.connect(self._hint_activated)

        self.symbol_edit = QLineEdit()
        self.symbol_edit.setPlaceholderText("np. 1.437.68")
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("Nazwa produktu")

        self.kind_combo = QComboBox()
        self.kind_combo.addItems(["PRODUKT", "PÓŁPRODUKT"])

        self.client_edit = QLineEdit()
        self.client_edit.setPlaceholderText("Opcjonalnie klient / wariant")
        self.material_edit = QLineEdit()
        self.material_edit.setPlaceholderText("Opcjonalnie materiał")
        self.dimensions_edit = QLineEdit()
        self.dimensions_edit.setPlaceholderText("Opcjonalnie wymiary")

        self.quantity_spin = QSpinBox()
        self.quantity_spin.setRange(1, 1_000_000)
        self.quantity_spin.setValue(1)
        self.quantity_spin.setSuffix(" szt.")

        self.department_combo = QComboBox()
        self.department_combo.addItem("— nie przypisano —", "")
        for department in DEPARTMENTS:
            self.department_combo.addItem(department, department)

        self.technology_edit = QLineEdit()
        self.technology_edit.setPlaceholderText("np. Laser → Gięcie → Zgrzewanie")
        self.notes_edit = QLineEdit()
        self.notes_edit.setPlaceholderText("Uwagi")

        self.status_combo = QComboBox()
        self.status_combo.addItems(["AKTYWNY", "DO WERYFIKACJI", "NIEAKTYWNY"])

        form = QFormLayout()
        form.setHorizontalSpacing(sp(18))
        form.setVerticalSpacing(sp(10))
        form.addRow("Podpowiedź ze starej bazy:", self.hint_combo)
        form.addRow("Symbol:", self.symbol_edit)
        form.addRow("Nazwa:", self.name_edit)
        form.addRow("Typ:", self.kind_combo)
        form.addRow("Klient / wariant:", self.client_edit)
        form.addRow("Materiał:", self.material_edit)
        form.addRow("Wymiary:", self.dimensions_edit)
        form.addRow("Ilość na komplet:", self.quantity_spin)
        form.addRow("Dział:", self.department_combo)
        form.addRow("Technologia:", self.technology_edit)
        form.addRow("Uwagi:", self.notes_edit)
        form.addRow("Status:", self.status_combo)
        root.addLayout(form)

        no_ral = QLabel(
            "RAL nie jest danymi produktu. Kolor będzie przypisywany do planu / zlecenia produkcyjnego."
        )
        no_ral.setObjectName("hint")
        no_ral.setWordWrap(True)
        root.addWidget(no_ral)

        if self.original_product is not None:
            product_data = self.original_product
            info.setText(
                "Edycja karty zapisuje zmianę w audycie. "
                "Symbol jest identyfikatorem produktu i w tym widoku pozostaje bez zmian."
            )
            self.hint_combo.setEnabled(False)
            self.symbol_edit.setText(str(product_data["symbol"]))
            self.symbol_edit.setReadOnly(True)
            self.name_edit.setText(str(product_data["name"]))
            self.kind_combo.setCurrentText(str(product_data["kind"]))
            self.client_edit.setText(str(product_data["client_variant"] or ""))
            self.material_edit.setText(str(product_data["material"] or ""))
            self.dimensions_edit.setText(str(product_data["dimensions"] or ""))
            self.quantity_spin.setValue(int(product_data["quantity_per_set"]))
            department_index = self.department_combo.findData(
                str(product_data["department"] or "")
            )
            if department_index >= 0:
                self.department_combo.setCurrentIndex(department_index)
            self.technology_edit.setText(str(product_data["technology"] or ""))
            self.notes_edit.setText(str(product_data["notes"] or ""))
            self.status_combo.setCurrentText(str(product_data["status"]))

        footer = QHBoxLayout()
        footer.addStretch(1)
        cancel = QPushButton("Anuluj")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)

        save = QPushButton(
            "Zapisz zmiany" if self.original_product is not None else "Zapisz produkt"
        )
        save.setObjectName("primary")
        save.clicked.connect(self._save)
        footer.addWidget(save)
        root.addLayout(footer)

    @staticmethod
    def _split_hint(raw_name: str) -> tuple[str, str]:
        raw_name = str(raw_name or "").strip()
        match = re.match(r"^([0-9]+(?:\.[^\s.]+)+)\s*(.*)$", raw_name)
        if not match:
            return "", raw_name
        symbol = match.group(1).strip()
        name = match.group(2).strip().lstrip("-–— ").strip()
        return symbol, name

    def _hint_activated(self, value) -> None:
        raw_name = self.hint_combo.currentText().strip()
        hint_id = self.hints_by_name.get(raw_name)
        if hint_id is None:
            return

        self.selected_hint_id = hint_id
        symbol, name = self._split_hint(raw_name)
        if symbol:
            self.symbol_edit.setText(symbol)
        if name:
            self.name_edit.setText(name)
        mark_update_check("product:hint_selected")

    def _save(self) -> None:
        try:
            if self.original_product is not None:
                product = self.store.update_product(
                    str(self.original_product["symbol"]),
                    name=self.name_edit.text(),
                    kind=self.kind_combo.currentText(),
                    client_variant=self.client_edit.text(),
                    material=self.material_edit.text(),
                    dimensions=self.dimensions_edit.text(),
                    quantity_per_set=self.quantity_spin.value(),
                    department=str(self.department_combo.currentData() or ""),
                    technology=self.technology_edit.text(),
                    notes=self.notes_edit.text(),
                    status=self.status_combo.currentText(),
                )
            else:
                product = self.store.create_product(
                    symbol=self.symbol_edit.text(),
                    name=self.name_edit.text(),
                    kind=self.kind_combo.currentText(),
                    client_variant=self.client_edit.text(),
                    material=self.material_edit.text(),
                    dimensions=self.dimensions_edit.text(),
                    quantity_per_set=self.quantity_spin.value(),
                    department=str(self.department_combo.currentData() or ""),
                    technology=self.technology_edit.text(),
                    notes=self.notes_edit.text(),
                    status=self.status_combo.currentText(),
                    hint_id=self.selected_hint_id,
                )
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można zapisać produktu", str(exc))
            return
        except Exception as exc:
            app_log(f"Błąd zapisu produktu: {exc}", "ERROR")
            QMessageBox.critical(
                self,
                "Błąd zapisu",
                "Nie udało się zapisać produktu. Szczegóły zapisano w logu.",
            )
            return

        self.product = product
        mark_update_check(
            "product:update" if self.original_product is not None else "product:create"
        )
        if (
            self.original_product is not None
            and str(self.original_product.get("status", "")).upper() == "DO WERYFIKACJI"
            and str(product.get("status", "")).upper() == "AKTYWNY"
        ):
            mark_update_check("product:verification_closed")
        self.accept()


class ProductsPage(PageBase):
    def __init__(
        self,
        go_home: Callable,
        open_product: Callable[[str], None],
        store: MetalboxStore,
    ):
        super().__init__(
            "Produkty",
            go_home,
            "Karty produktów, BOM, dokumentacja, technologia i historia.",
        )
        self.store = store
        self.open_product_callback = open_product
        self.verify_only = False

        controls = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Szukaj po symbolu lub nazwie…")
        self.search.setFixedWidth(sp(340))
        self.search.textChanged.connect(self._refresh_table)
        controls.addWidget(self.search)

        new_btn = QPushButton("Nowy produkt")
        new_btn.setObjectName("primary")
        new_btn.clicked.connect(self._new_product)
        controls.addWidget(new_btn)

        import_btn = QPushButton("Import katalogów 2014–2016")
        import_btn.clicked.connect(self._import_hints)
        controls.addWidget(import_btn)

        self.verify_btn = QPushButton("Do weryfikacji")
        self.verify_btn.clicked.connect(self._toggle_verification)
        controls.addWidget(self.verify_btn)

        semi_btn = QPushButton("Półprodukty")
        self.semi_btn = semi_btn
        semi_btn.setCheckable(True)
        semi_btn.clicked.connect(self._refresh_table)
        controls.addWidget(semi_btn)
        controls.addStretch(1)
        self.root.addLayout(controls)

        self.hint_stats = QLabel("")
        self.hint_stats.setObjectName("hint")
        self.root.addWidget(self.hint_stats)

        self.table = compact_table(
            ["Symbol", "Nazwa", "Typ", "Technologia", "Status", "Karta"],
            [],
            [145, 285, 130, 260, 130, 90],
            310,
        )
        self.table.cellDoubleClicked.connect(self._open_selected_product)
        self.root.addWidget(self.table, alignment=Qt.AlignLeft)

        detail = QFrame()
        detail.setObjectName("panel")
        detail.setMaximumWidth(sp(1320))
        layout = QVBoxLayout(detail)
        layout.addWidget(section_heading("Karta produktu — układ docelowy"))
        chips = QGridLayout()
        chips.setHorizontalSpacing(sp(7))
        chips.setVerticalSpacing(sp(7))
        chip_names = (
            "Dane",
            "BOM",
            "Dokumentacja",
            "Technologia",
            "Maszyny",
            "Narzędzia WM",
            "Pakowanie",
            "Jakość",
            "Statystyki",
            "Historia",
        )
        for idx, text in enumerate(chip_names):
            btn = QPushButton(text)
            btn.setFixedHeight(sp(34))
            btn.clicked.connect(lambda checked=False, t=text: mock_message(self, t))
            chips.addWidget(btn, idx // 6, idx % 6)
        layout.addLayout(chips)
        hint = QLabel(
            "Surowe nazwy ze starych folderów są tylko podpowiedziami. "
            "Do właściwego katalogu trafia dopiero produkt zapisany przez użytkownika."
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.root.addWidget(detail, alignment=Qt.AlignLeft)
        self.root.addStretch(1)
        self._refresh_table()

    def _import_hints(self):
        path, _ = QFileDialog.getOpenFileName(self, "Lista nazw folderów", "", "Tekst (*.txt)")
        if not path:
            return
        try:
            data = Path(path).read_bytes()
            try:
                lines = data.decode("utf-8-sig").splitlines()
            except UnicodeDecodeError:
                lines = data.decode("cp1250").splitlines()
            if QMessageBox.question(self, "Surowe podpowiedzi",
                f"Wczytać {len(lines)} wierszy do weryfikacji bez tworzenia produktów?") == QMessageBox.Yes:
                self.store.import_product_hints(lines, source=Path(path).name)
                self._refresh_table()
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self,"Nie zaimportowano",str(exc))

    def _refresh_table(self, *_args) -> None:
        rows = self.store.list_products(
            kind="PÓŁPRODUKT" if self.semi_btn.isChecked() else "",
            search=self.search.text().strip(),
            status="DO WERYFIKACJI" if self.verify_only else "",
        )
        self.table.setRowCount(len(rows))
        for row_index, row in enumerate(rows):
            values = [
                row["symbol"],
                row["name"],
                row["kind"],
                row["technology"] or "—",
                row["status"],
                "Otwórz",
            ]
            self.table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                self.table.setItem(row_index, column_index, item)

        stats = self.store.product_hint_stats()
        self.hint_stats.setText(
            f'Źródło podpowiedzi: {stats["total"]} pozycji • '
            f'{stats["unique_names"]} unikalnych nazw • '
            f'{stats["used_rows"]} wykorzystanych'
        )

    def _toggle_verification(self) -> None:
        self.verify_only = not self.verify_only
        self.verify_btn.setObjectName("primary" if self.verify_only else "")
        self.verify_btn.style().unpolish(self.verify_btn)
        self.verify_btn.style().polish(self.verify_btn)
        mark_update_check("product:verification_filter")
        self._refresh_table()

    def _new_product(self) -> None:
        dialog = ProductEditorDialog(self.store, self)
        mark_update_check("product:dialog_open")
        if dialog.exec() != QDialog.Accepted:
            return
        self._refresh_table()
        if dialog.product is not None:
            symbol = str(dialog.product["symbol"])
            QMessageBox.information(
                self,
                "Produkt zapisany",
                f"Produkt {symbol} został dodany do właściwego katalogu.",
            )

    def _open_selected_product(self, row: int, _column: int) -> None:
        item = self.table.item(row, 0)
        if item is not None:
            self.open_product_callback(item.text())


class ProductBomItemDialog(QDialog):
    def __init__(self, store: MetalboxStore, parent_symbol: str, parent=None):
        super().__init__(parent)
        self.store = store
        self.parent_symbol = parent_symbol
        self.saved_item: dict | None = None
        self.setWindowTitle("Metalbox — pozycja BOM")
        self.setModal(True)
        self.setMinimumWidth(sp(620))

        root = QVBoxLayout(self)
        root.setContentsMargins(sp(18), sp(18), sp(18), sp(18))
        root.setSpacing(sp(12))

        title = QLabel(f"BOM produktu {parent_symbol}")
        title.setObjectName("detailTitle")
        root.addWidget(title)

        info = QLabel(
            "Jeśli wpisany symbol istnieje już w katalogu produktów lub półproduktów, "
            "Metalbox powiąże tę pozycję z istniejącą kartą. Jeśli nie istnieje, pozycja "
            "BOM zostanie zachowana jako niezależny element do późniejszego uzupełnienia."
        )
        info.setObjectName("hint")
        info.setWordWrap(True)
        root.addWidget(info)

        self.type_combo = QComboBox()
        self.type_combo.addItems(
            ["PÓŁPRODUKT", "DETAL", "ELEMENT KUPOWANY", "MATERIAŁ"]
        )

        self.symbol_edit = QLineEdit()
        self.symbol_edit.setPlaceholderText("Symbol / oznaczenie")
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("Nazwa elementu")

        self.quantity_spin = QDoubleSpinBox()
        self.quantity_spin.setDecimals(3)
        self.quantity_spin.setRange(0.001, 1_000_000.0)
        self.quantity_spin.setValue(1.0)

        self.unit_combo = QComboBox()
        self.unit_combo.addItems(["szt.", "kpl.", "kg", "m", "mm", "l"])

        self.notes_edit = QLineEdit()
        self.notes_edit.setPlaceholderText("Opcjonalne uwagi")

        form = QFormLayout()
        form.setHorizontalSpacing(sp(18))
        form.setVerticalSpacing(sp(10))
        form.addRow("Typ:", self.type_combo)
        form.addRow("Symbol:", self.symbol_edit)
        form.addRow("Nazwa:", self.name_edit)
        form.addRow("Ilość na 1 komplet:", self.quantity_spin)
        form.addRow("Jednostka:", self.unit_combo)
        form.addRow("Uwagi:", self.notes_edit)
        root.addLayout(form)

        footer = QHBoxLayout()
        footer.addStretch(1)

        cancel = QPushButton("Anuluj")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)

        save = QPushButton("Dodaj do BOM")
        save.setObjectName("primary")
        save.clicked.connect(self._save)
        footer.addWidget(save)
        root.addLayout(footer)

    def _save(self) -> None:
        try:
            item = self.store.add_product_bom_item(
                self.parent_symbol,
                item_type=self.type_combo.currentText(),
                symbol=self.symbol_edit.text(),
                name=self.name_edit.text(),
                quantity_per_set=self.quantity_spin.value(),
                unit=self.unit_combo.currentText(),
                notes=self.notes_edit.text(),
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można dodać pozycji BOM", str(exc))
            return
        except Exception as exc:
            app_log(f"Błąd zapisu pozycji BOM: {exc}", "ERROR")
            QMessageBox.critical(
                self,
                "Błąd zapisu",
                "Nie udało się zapisać pozycji BOM. Szczegóły zapisano w logu.",
            )
            return

        self.saved_item = item
        mark_update_check("product:bom_item_add")
        if item.get("child_product_id") is not None:
            mark_update_check("product:bom_item_linked")
        self.accept()


class ProductOperationDialog(QDialog):
    def __init__(self, store: MetalboxStore, product_symbol: str, parent=None):
        super().__init__(parent)
        self.store = store
        self.product_symbol = product_symbol
        self.saved_operation: dict | None = None
        self.setWindowTitle("Metalbox — operacja technologiczna")
        self.setModal(True)
        self.setMinimumWidth(sp(640))

        root = QVBoxLayout(self)
        root.setContentsMargins(sp(18), sp(18), sp(18), sp(18))
        root.setSpacing(sp(12))

        title = QLabel(f"Technologia produktu {product_symbol}")
        title.setObjectName("detailTitle")
        root.addWidget(title)

        info = QLabel(
            "Dodaj kolejny etap procesu. Kolejność operacji można później zmieniać "
            "przyciskami W górę / W dół."
        )
        info.setObjectName("hint")
        info.setWordWrap(True)
        root.addWidget(info)

        self.department_combo = QComboBox()
        self.department_combo.addItem("— wybierz dział —", "")
        for department in DEPARTMENTS:
            self.department_combo.addItem(department, department)

        self.operation_edit = QLineEdit()
        self.operation_edit.setPlaceholderText("np. Cięcie laserem, Gięcie, Zgrzewanie")

        self.setup_spin = QDoubleSpinBox()
        self.setup_spin.setDecimals(2)
        self.setup_spin.setRange(0, 100000)
        self.setup_spin.setSuffix(" min")

        self.unit_time_spin = QDoubleSpinBox()
        self.unit_time_spin.setDecimals(4)
        self.unit_time_spin.setRange(0, 100000)
        self.unit_time_spin.setSuffix(" min/szt.")

        self.notes_edit = QLineEdit()
        self.notes_edit.setPlaceholderText("Opcjonalne uwagi technologiczne")

        form = QFormLayout()
        form.setHorizontalSpacing(sp(18))
        form.setVerticalSpacing(sp(10))
        form.addRow("Dział:", self.department_combo)
        form.addRow("Operacja:", self.operation_edit)
        form.addRow("Przygotowanie:", self.setup_spin)
        form.addRow("Czas na sztukę:", self.unit_time_spin)
        form.addRow("Uwagi:", self.notes_edit)
        root.addLayout(form)

        footer = QHBoxLayout()
        footer.addStretch(1)

        cancel = QPushButton("Anuluj")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)

        save = QPushButton("Dodaj operację")
        save.setObjectName("primary")
        save.clicked.connect(self._save)
        footer.addWidget(save)
        root.addLayout(footer)

    def _save(self) -> None:
        try:
            operation = self.store.add_product_operation(
                self.product_symbol,
                department=str(self.department_combo.currentData() or ""),
                operation_name=self.operation_edit.text(),
                setup_minutes=self.setup_spin.value(),
                minutes_per_unit=self.unit_time_spin.value(),
                notes=self.notes_edit.text(),
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można dodać operacji", str(exc))
            return
        except Exception as exc:
            app_log(f"Błąd zapisu operacji technologicznej: {exc}", "ERROR")
            QMessageBox.critical(
                self,
                "Błąd zapisu",
                "Nie udało się zapisać operacji. Szczegóły zapisano w logu.",
            )
            return

        self.saved_operation = operation
        mark_update_check("product:operation_add")
        self.accept()


class ProductDetailPage(PageBase):
    def __init__(self, go_home: Callable, store: MetalboxStore):
        super().__init__(
            "Karta produktu",
            go_home,
            "Cyfrowa teczka produktu — dane, BOM, technologia, dokumentacja i historia.",
        )
        self.store = store
        self.symbol = ""
        self.current_product: dict | None = None
        self.tab_buttons: dict[str, QPushButton] = {}

        top = QHBoxLayout()
        self.symbol_label = QLabel("—")
        self.symbol_label.setObjectName("detailTitle")
        top.addWidget(self.symbol_label)
        top.addSpacing(sp(22))

        self.name_label = QLabel("—")
        self.name_label.setObjectName("orderDetails")
        top.addWidget(self.name_label)
        top.addStretch(1)

        self.edit_data_button = QPushButton("Edytuj dane")
        self.edit_data_button.clicked.connect(self._edit_product)
        self.edit_data_button.setEnabled(False)
        top.addWidget(self.edit_data_button)
        top.addSpacing(sp(8))

        self.status_label = QLabel("—")
        self.status_label.setObjectName("statusPill")
        top.addWidget(self.status_label)
        self.root.addLayout(top)

        summary = QHBoxLayout()
        self.bom_summary_card = card("BOM", "0", "pozycji na komplet", 220)
        summary.addWidget(self.bom_summary_card)
        self.route_summary_card = card("Technologia", "0", "operacji", 220)
        summary.addWidget(self.route_summary_card)
        summary.addWidget(card("Ostatnia produkcja", "—", "brak danych", 220))
        summary.addWidget(card("Dokumentacja", "—", "PDF / rysunki / zdjęcia", 230))
        summary.addStretch(1)
        self.root.addLayout(summary)

        tabs = QGridLayout()
        tabs.setHorizontalSpacing(sp(7))
        tabs.setVerticalSpacing(sp(7))
        tab_names = (
            "Dane",
            "BOM",
            "Dokumentacja",
            "Technologia",
            "Maszyny",
            "Narzędzia WM",
            "Pakowanie",
            "Jakość",
            "Statystyki",
            "Historia",
        )
        for idx, text in enumerate(tab_names):
            btn = QPushButton(text)
            btn.setFixedHeight(sp(34))
            self.tab_buttons[text] = btn
            if text in {"Dane", "BOM", "Technologia"}:
                btn.clicked.connect(
                    lambda checked=False, t=text: self._show_tab(t)
                )
            else:
                btn.clicked.connect(
                    lambda checked=False, t=text: mock_message(
                        self, f"Karta produktu — {t}"
                    )
                )
            tabs.addWidget(btn, idx // 6, idx % 6)
        tabs.setColumnStretch(6, 1)
        self.root.addLayout(tabs)

        self.data_panel = QFrame()
        self.data_panel.setObjectName("panel")
        self.data_panel.setMaximumWidth(sp(1280))
        data_layout = QVBoxLayout(self.data_panel)
        data_layout.setContentsMargins(sp(16), sp(14), sp(16), sp(14))
        data_layout.addWidget(section_heading("Dane produktu"))

        details = QGridLayout()
        details.setHorizontalSpacing(sp(16))
        details.setVerticalSpacing(sp(10))
        self.detail_values: dict[str, QLabel] = {}
        fields = [
            "Symbol",
            "Nazwa",
            "Typ",
            "Klient / wariant",
            "Materiał",
            "Wymiary",
            "Ilość na komplet",
            "Dział",
            "Technologia",
            "Uwagi",
        ]
        for idx, name in enumerate(fields):
            label = QLabel(name)
            label.setObjectName("hint")
            value = QLabel("—")
            value.setObjectName("orderDetails")
            value.setWordWrap(True)
            self.detail_values[name] = value
            details.addWidget(label, idx // 2, (idx % 2) * 2)
            details.addWidget(value, idx // 2, (idx % 2) * 2 + 1)
        data_layout.addLayout(details)

        ral_note = QLabel(
            "RAL nie jest przechowywany na karcie produktu. "
            "Kolor należy do konkretnego planu / zlecenia produkcyjnego."
        )
        ral_note.setObjectName("hint")
        ral_note.setWordWrap(True)
        data_layout.addWidget(ral_note)
        self.root.addWidget(self.data_panel, alignment=Qt.AlignLeft)

        self.bom_panel = QFrame()
        self.bom_panel.setObjectName("panel")
        self.bom_panel.setMaximumWidth(sp(1320))
        bom_layout = QVBoxLayout(self.bom_panel)
        bom_layout.setContentsMargins(sp(16), sp(14), sp(16), sp(14))
        bom_layout.setSpacing(sp(10))

        bom_header = QHBoxLayout()
        bom_header.addWidget(
            section_heading(
                "BOM — struktura produktu",
                "Pozycje i ilości potrzebne na wykonanie 1 kompletu.",
            )
        )
        bom_header.addStretch(1)

        self.add_bom_button = QPushButton("Dodaj pozycję BOM")
        self.add_bom_button.setObjectName("primary")
        self.add_bom_button.clicked.connect(self._add_bom_item)
        bom_header.addWidget(self.add_bom_button)

        self.delete_bom_button = QPushButton("Usuń z BOM")
        self.delete_bom_button.setObjectName("dangerGhost")
        self.delete_bom_button.clicked.connect(self._delete_bom_item)
        bom_header.addWidget(self.delete_bom_button)
        bom_layout.addLayout(bom_header)

        self.bom_table = compact_table(
            [
                "Lp.",
                "Typ",
                "Symbol",
                "Nazwa",
                "Ilość / komplet",
                "Jedn.",
                "Powiązanie",
                "Akcja",
            ],
            [],
            [55, 140, 150, 270, 130, 75, 135, 170],
            310,
        )
        bom_layout.addWidget(self.bom_table)

        bom_hint = QLabel(
            "Półprodukt istniejący w katalogu jest wiązany automatycznie po symbolu. "
            "Plan produkcji będzie później mnożył ilość z BOM przez ilość zamówioną."
        )
        bom_hint.setObjectName("hint")
        bom_hint.setWordWrap(True)
        bom_layout.addWidget(bom_hint)
        self.root.addWidget(self.bom_panel, alignment=Qt.AlignLeft)

        self.technology_panel = QFrame()
        self.technology_panel.setObjectName("panel")
        self.technology_panel.setMaximumWidth(sp(1360))
        technology_layout = QVBoxLayout(self.technology_panel)
        technology_layout.setContentsMargins(sp(16), sp(14), sp(16), sp(14))
        technology_layout.setSpacing(sp(10))

        technology_header = QHBoxLayout()
        technology_header.addWidget(
            section_heading(
                "Technologia — kolejność operacji",
                "Trasa produktu lub półproduktu przez działy produkcyjne.",
            )
        )
        technology_header.addStretch(1)

        self.add_operation_button = QPushButton("Dodaj operację")
        self.add_operation_button.setObjectName("primary")
        self.add_operation_button.clicked.connect(self._add_operation)
        technology_header.addWidget(self.add_operation_button)

        self.move_operation_up_button = QPushButton("W górę")
        self.move_operation_up_button.clicked.connect(
            lambda: self._move_operation(-1)
        )
        technology_header.addWidget(self.move_operation_up_button)

        self.move_operation_down_button = QPushButton("W dół")
        self.move_operation_down_button.clicked.connect(
            lambda: self._move_operation(1)
        )
        technology_header.addWidget(self.move_operation_down_button)

        self.delete_operation_button = QPushButton("Usuń operację")
        self.delete_operation_button.setObjectName("dangerGhost")
        self.delete_operation_button.clicked.connect(self._delete_operation)
        technology_header.addWidget(self.delete_operation_button)
        technology_layout.addLayout(technology_header)

        self.operation_table = compact_table(
            [
                "Lp.",
                "Dział",
                "Operacja",
                "Przygotowanie",
                "min/szt.",
                "Uwagi",
            ],
            [],
            [55, 150, 280, 135, 110, 330],
            310,
        )
        technology_layout.addWidget(self.operation_table)

        technology_hint = QLabel(
            "Czasy są opcjonalne. Gdy je uzupełnisz, Metalbox będzie mógł później "
            "policzyć obciążenie działów dla ilości z planu produkcji."
        )
        technology_hint.setObjectName("hint")
        technology_hint.setWordWrap(True)
        technology_layout.addWidget(technology_hint)
        self.root.addWidget(self.technology_panel, alignment=Qt.AlignLeft)

        self.root.addStretch(1)
        self._show_tab("Dane")

    def _show_tab(self, tab: str) -> None:
        is_data = tab == "Dane"
        is_bom = tab == "BOM"
        is_technology = tab == "Technologia"
        self.data_panel.setVisible(is_data)
        self.bom_panel.setVisible(is_bom)
        self.technology_panel.setVisible(is_technology)

        for name, button in self.tab_buttons.items():
            button.setObjectName("primary" if name == tab else "")
            button.style().unpolish(button)
            button.style().polish(button)

        if is_bom:
            self._refresh_bom()
            mark_update_check("product:bom_open")
        elif is_technology:
            self._refresh_operations()
            mark_update_check("product:technology_open")

    @staticmethod
    def _format_bom_quantity(value: float) -> str:
        number = float(value)
        if number.is_integer():
            return str(int(number))
        return f"{number:.3f}".rstrip("0").rstrip(".")

    def _refresh_bom(self) -> None:
        if not self.symbol or self.current_product is None:
            self.bom_table.setRowCount(0)
            self.add_bom_button.setEnabled(False)
            self.delete_bom_button.setEnabled(False)
            return

        rows = self.store.list_product_bom(self.symbol)
        self.bom_table.setRowCount(len(rows))
        for row_index, row in enumerate(rows):
            linked = (
                "Karta produktu"
                if row.get("child_product_id") is not None
                else "Tylko BOM"
            )
            values = [
                row_index + 1,
                row["item_type"],
                row["symbol"],
                row["name"],
                self._format_bom_quantity(row["quantity_per_set"]),
                row["unit"],
                linked,
            ]
            self.bom_table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if column_index == 0:
                    item.setData(Qt.UserRole, int(row["id"]))
                self.bom_table.setItem(row_index, column_index, item)

            if (
                row.get("child_product_id") is not None
                and str(row.get("linked_kind") or "").upper() == "PÓŁPRODUKT"
            ):
                open_button = QPushButton("Otwórz półprodukt")
                open_button.clicked.connect(
                    lambda checked=False, symbol=str(row["symbol"]): self._open_bom_product(symbol)
                )
                self.bom_table.setCellWidget(row_index, 7, open_button)
            else:
                self.bom_table.setItem(row_index, 7, QTableWidgetItem("—"))

        self.add_bom_button.setEnabled(True)
        self.delete_bom_button.setEnabled(bool(rows))

        label = self.bom_summary_card.findChild(QLabel, "cardValue")
        if label is not None:
            label.setText(str(len(rows)))

    def _open_bom_product(self, symbol: str) -> None:
        product = self.store.get_product(symbol)
        if product is None:
            QMessageBox.warning(
                self,
                "Nie można otworzyć półproduktu",
                f"Nie znaleziono karty półproduktu {symbol}.",
            )
            return

        self.set_product(symbol)
        self._show_tab("Dane")
        mark_update_check("product:bom_child_open")
        app_log(f"Otwarta karta półproduktu z BOM: {symbol}")

    def _add_bom_item(self) -> None:
        if not self.symbol or self.current_product is None:
            return

        dialog = ProductBomItemDialog(self.store, self.symbol, self)
        if dialog.exec() != QDialog.Accepted:
            return
        self._refresh_bom()

    def _delete_bom_item(self) -> None:
        row = self.bom_table.currentRow()
        if row < 0:
            QMessageBox.information(
                self,
                "BOM",
                "Najpierw zaznacz pozycję BOM do usunięcia.",
            )
            return

        id_item = self.bom_table.item(row, 0)
        symbol_item = self.bom_table.item(row, 2)
        if id_item is None:
            return
        bom_item_id = id_item.data(Qt.UserRole)
        if bom_item_id is None:
            return

        symbol = symbol_item.text() if symbol_item is not None else "wybraną pozycję"
        answer = QMessageBox.question(
            self,
            "Usuń pozycję BOM",
            f"Czy usunąć {symbol} z BOM produktu {self.symbol}?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        try:
            self.store.delete_product_bom_item(
                self.symbol,
                int(bom_item_id),
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można usunąć pozycji BOM", str(exc))
            return

        mark_update_check("product:bom_item_delete")
        self._refresh_bom()

    @staticmethod
    def _format_minutes(value: float) -> str:
        number = float(value)
        if number == 0:
            return "—"
        if number.is_integer():
            return f"{int(number)} min"
        return f"{number:.2f}".rstrip("0").rstrip(".") + " min"

    @staticmethod
    def _format_unit_minutes(value: float) -> str:
        number = float(value)
        if number == 0:
            return "—"
        return f"{number:.4f}".rstrip("0").rstrip(".")

    def _selected_operation_id(self) -> int | None:
        row = self.operation_table.currentRow()
        if row < 0:
            return None
        item = self.operation_table.item(row, 0)
        if item is None:
            return None
        value = item.data(Qt.UserRole)
        return int(value) if value is not None else None

    def _refresh_operations(self) -> None:
        if not self.symbol or self.current_product is None:
            self.operation_table.setRowCount(0)
            self.add_operation_button.setEnabled(False)
            self.move_operation_up_button.setEnabled(False)
            self.move_operation_down_button.setEnabled(False)
            self.delete_operation_button.setEnabled(False)
            return

        rows = self.store.list_product_operations(self.symbol)
        self.operation_table.setRowCount(len(rows))
        for row_index, row in enumerate(rows):
            values = [
                row["sequence_no"],
                row["department"],
                row["operation_name"],
                self._format_minutes(row["setup_minutes"]),
                self._format_unit_minutes(row["minutes_per_unit"]),
                row["notes"] or "—",
            ]
            self.operation_table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if column_index == 0:
                    item.setData(Qt.UserRole, int(row["id"]))
                self.operation_table.setItem(row_index, column_index, item)

        enabled = bool(rows)
        self.add_operation_button.setEnabled(True)
        self.move_operation_up_button.setEnabled(enabled)
        self.move_operation_down_button.setEnabled(enabled)
        self.delete_operation_button.setEnabled(enabled)

        label = self.route_summary_card.findChild(QLabel, "cardValue")
        if label is not None:
            label.setText(str(len(rows)))

    def _add_operation(self) -> None:
        if not self.symbol or self.current_product is None:
            return

        dialog = ProductOperationDialog(self.store, self.symbol, self)
        if dialog.exec() != QDialog.Accepted:
            return
        self._refresh_operations()

    def _delete_operation(self) -> None:
        operation_id = self._selected_operation_id()
        if operation_id is None:
            QMessageBox.information(
                self,
                "Technologia",
                "Najpierw zaznacz operację do usunięcia.",
            )
            return

        answer = QMessageBox.question(
            self,
            "Usuń operację",
            "Czy usunąć zaznaczoną operację z technologii?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        try:
            self.store.delete_product_operation(
                self.symbol,
                operation_id,
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można usunąć operacji", str(exc))
            return

        mark_update_check("product:operation_delete")
        self._refresh_operations()

    def _move_operation(self, direction: int) -> None:
        operation_id = self._selected_operation_id()
        if operation_id is None:
            QMessageBox.information(
                self,
                "Technologia",
                "Najpierw zaznacz operację do przesunięcia.",
            )
            return

        try:
            rows = self.store.move_product_operation(
                self.symbol,
                operation_id,
                direction,
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można zmienić kolejności", str(exc))
            return

        mark_update_check("product:operation_move")
        self._refresh_operations()

        for row_index, row in enumerate(rows):
            if int(row["id"]) == operation_id:
                self.operation_table.selectRow(row_index)
                break

    def _edit_product(self) -> None:
        if self.current_product is None:
            return
        mark_update_check("product:edit_open")
        dialog = ProductEditorDialog(
            self.store,
            self,
            product=self.current_product,
        )
        if dialog.exec() != QDialog.Accepted:
            return
        if dialog.product is not None:
            self.set_product(str(dialog.product["symbol"]))

    def set_product(self, symbol: str) -> None:
        self.symbol = str(symbol or "").strip()
        product = self.store.get_product(self.symbol)
        self.current_product = product
        if product is None:
            self.edit_data_button.setEnabled(False)
            self.symbol_label.setText(self.symbol or "—")
            self.name_label.setText("Nie znaleziono produktu")
            self.status_label.setText("BRAK")
            for value in self.detail_values.values():
                value.setText("—")
            self._refresh_bom()
            self._refresh_operations()
            return

        self.edit_data_button.setEnabled(True)
        self.symbol_label.setText(str(product["symbol"]))
        self.name_label.setText(str(product["name"]))
        self.status_label.setText(str(product["status"]))
        values = {
            "Symbol": product["symbol"],
            "Nazwa": product["name"],
            "Typ": product["kind"],
            "Klient / wariant": product["client_variant"] or "—",
            "Materiał": product["material"] or "—",
            "Wymiary": product["dimensions"] or "—",
            "Ilość na komplet": f'{product["quantity_per_set"]} szt.',
            "Dział": product["department"] or "—",
            "Technologia": product["technology"] or "—",
            "Uwagi": product["notes"] or "—",
        }
        for name, value in values.items():
            self.detail_values[name].setText(str(value))

        self._refresh_bom()
        self._refresh_operations()
        self._show_tab("Dane")


class AlertsPage(PageBase):
    def __init__(self, go_home: Callable, store: MetalboxStore):
        super().__init__(
            "Alerty i wymagające uwagi",
            go_home,
            "Opóźnienia i wstrzymane etapy generowane z danych Development.",
        )
        self.store = store
        self.alert_rows: list[dict] = []

        filters = QHBoxLayout()
        self.alert_filter = QComboBox()
        for label, key in [("Wszystkie", ""), ("Terminy", "deadline"), ("Wstrzymane", "paused"), ("Problemy", "problem")]:
            self.alert_filter.addItem(label, key)
        self.alert_filter.currentIndexChanged.connect(self.refresh_data)
        filters.addWidget(self.alert_filter)
        resolve = QPushButton("Zamknij zgłoszenie")
        resolve.clicked.connect(self._resolve)
        filters.addWidget(resolve)
        filters.addStretch(1)
        self.root.addLayout(filters)

        self.table = compact_table(
            ["Priorytet", "ZL", "Obszar", "Komunikat", "Dla"],
            [],
            [110, 100, 150, 430, 160],
            270,
        )
        self.root.addWidget(self.table, alignment=Qt.AlignLeft)

        cards = QHBoxLayout()
        self.critical_card = card("Wysokie", "0", "wymagają uwagi", 220)
        self.warning_card = card("Ostrzeżenia", "0", "do sprawdzenia", 220)
        self.info_card = card("Informacyjne", "0", "bez działania", 220)
        cards.addWidget(self.critical_card)
        cards.addWidget(self.warning_card)
        cards.addWidget(self.info_card)
        cards.addStretch(1)
        self.root.addLayout(cards)
        self.root.addStretch(1)

        self.refresh_data()

    def _resolve(self):
        if not self.table.selectedItems():
            return
        alert = self.alert_rows[self.table.currentRow()]
        if alert["kind"] == "problem":
            confirmed_action(self, "Zamknąć zgłoszenie? " + alert["message"],
                             lambda: self.store.resolve_issue(alert["issue_id"]))

    def refresh_data(self) -> None:
        kind = self.alert_filter.currentData()
        self.alert_rows = [r for r in self.store.list_alerts() if not kind or r["kind"] == kind]
        self.table.setRowCount(len(self.alert_rows))

        severity_counts = {"WYSOKI": 0, "ŚREDNI": 0, "INFO": 0}
        for row_index, alert in enumerate(self.alert_rows):
            values = [
                alert["severity"],
                alert["code"],
                alert["area"],
                alert["message"],
                alert["owner"],
            ]
            self.table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                normalized = str(value).strip().upper()
                if normalized == "WYSOKI":
                    item.setForeground(QColor("#eb7373"))
                elif normalized == "ŚREDNI":
                    item.setForeground(QColor("#e4bd68"))
                elif normalized == "INFO":
                    item.setForeground(QColor("#67dc8e"))
                self.table.setItem(row_index, column_index, item)

            severity = str(alert["severity"]).upper()
            if severity in severity_counts:
                severity_counts[severity] += 1

        mapping = [
            (self.critical_card, str(severity_counts["WYSOKI"])),
            (self.warning_card, str(severity_counts["ŚREDNI"])),
            (self.info_card, str(severity_counts["INFO"])),
        ]
        for frame, value in mapping:
            label = frame.findChild(QLabel, "cardValue")
            if label is not None:
                label.setText(value)


def confirmed_action(page, text, action):
    if QMessageBox.question(page, "Potwierdzenie", text, QMessageBox.Yes | QMessageBox.No,
                            QMessageBox.No) != QMessageBox.Yes:
        return
    try:
        action()
    except ValueError as exc:
        QMessageBox.warning(page, "Nie zapisano", str(exc))
    page.refresh_data()


def action_row(page, fields, label, action):
    layout = QHBoxLayout()
    for title, field in fields:
        layout.addWidget(QLabel(title))
        layout.addWidget(field)
    button = QPushButton(label)
    button.setObjectName("primary")
    button.clicked.connect(action)
    layout.addWidget(button)
    layout.addStretch()
    page.root.addLayout(layout)


def quantity_input():
    box = QSpinBox()
    box.setRange(1, 10000000)
    return box


class SemiProductsPage(PageBase):
    def __init__(self, go_home, store):
        super().__init__("Półprodukty / bufory", go_home,
            "Przyjęcie zwiększa zapas. Zużycie pobiera sztuki z rezerwacji wybranego ZL.")
        self.store = store
        self.symbol, self.movement, self.code = QComboBox(), QComboBox(), QComboBox()
        self.symbol.setEditable(True)
        self.symbol.setMinimumWidth(sp(165))
        self.movement.addItems(["Przyjęcie", "Rezerwacja", "Zwolnienie", "Zużycie"])
        self.code.setEnabled(False)
        self.movement.currentIndexChanged.connect(lambda i: self.code.setEnabled(i != 0))
        self.qty = quantity_input()
        action_row(self, [("Symbol", self.symbol), ("Ruch", self.movement), ("ZL", self.code),
                          ("Szt.", self.qty)], "Zapisz ruch", self.record)
        self.table = compact_table(["Symbol", "Stan", "Rezerwacje", "Wolne"], [], [280,140,150,140], 190)
        self.table.cellClicked.connect(lambda i, _: self.symbol.setCurrentText(self.table.item(i,0).text()))
        self.root.addWidget(self.table)
        self.root.addWidget(QLabel("Historia ruchów • od najnowszego"))
        self.history = compact_table(["Data lokalna", "Symbol", "Ruch", "ZL", "Szt.", "Zapisał"],
                                     [], [200,220,150,160,100,170], 220)
        self.root.addWidget(self.history)

    def refresh_data(self):
        rows = self.store.buffer_overview()
        last = self.symbol.currentText()
        self.symbol.clear()
        self.symbol.addItems(sorted({r["symbol"] for r in rows} |
            {r["symbol"] for r in self.store.list_products(kind="PÓŁPRODUKT")}))
        self.symbol.setCurrentText(last)
        self.code.clear()
        self.code.addItems([r["code"] for r in self.store.list_orders()])
        fill_table(self.table, [[r[k] for k in ("symbol","stock","reserved","free")] for r in rows])
        fill_table(self.history, [[local_stamp(r["stamp"]), r["symbol"], r["movement"],
            r["code"] or "—", r["qty"], r["actor"]] for r in self.store.buffer_history()])

    def record(self):
        code = self.code.currentText() if self.movement.currentIndex() else ""
        args = self.symbol.currentText(), self.movement.currentText(), self.qty.value(), code
        confirmed_action(self, f"{args[1]} • {args[0]} • {args[2]} szt. {code}?",
                         lambda: self.store.buffer_move(*args))


def local_stamp(value):
    return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M")


class PieceworkPage(PageBase):
    def __init__(self, go_home, store):
        super().__init__("Akord • rozliczenie testowe", go_home,
            "Podziel zgłoszenie dobrych sztuk między pracowników. Stawkę wpisz w groszach za sztukę.")
        self.store = store
        self.events = compact_table(["ID", "Wykonanie", "ZL", "Dział", "Dobre", "Do podziału"],
                                    [], [80,190,155,240,100,145], 175)
        self.root.addWidget(self.events)
        self.worker, self.qty, self.cents = QComboBox(), quantity_input(), quantity_input()
        self.worker.setMinimumWidth(sp(200))
        action_row(self, [("Pracownik", self.worker), ("Szt.", self.qty), ("Gr/szt.", self.cents)],
                   "Zatwierdź", self.approve)
        self.summary = QLabel()
        self.root.addWidget(self.summary)
        self.headers = ["ID", "Pracownik", "ZL", "Dział", "Szt.", "Gr/szt.", "Kwota zł", "Stan", "Wykonanie", "Zatwierdził"]
        self.history = compact_table(self.headers, [], [55,160,110,140,65,80,100,110,165,140], 200)
        self.root.addWidget(self.history)
        actions = QHBoxLayout()
        for label, func in [("Anuluj zaznaczone", self.cancel), ("Eksport rozliczeń CSV", self.export)]:
            btn = QPushButton(label)
            btn.clicked.connect(func)
            actions.addWidget(btn)
        actions.addStretch()
        self.root.addLayout(actions)

    def refresh_data(self):
        self.events.clearSelection()
        self.history.clearSelection()
        self.worker.clear()
        for e in self.store.list_employees(active_only=True):
            self.worker.addItem(e["name"], e["id"])
        fill_table(self.events, [[r["id"],local_stamp(r["stamp"]),r["code"],r["department"],
            r["qty"],r["qty"]-r["assigned"]] for r in self.store.piecework_events() if r["qty"]>r["assigned"]])
        self.rows = []
        total = 0
        for r in self.store.piecework_history():
            value = 0 if r["void_at"] else r["qty"] * r["cents"]
            total += value
            self.rows.append([r["id"],r["name"],r["code"],r["department"],r["qty"],r["cents"],
                f"{value//100},{value%100:02d}", "Anulowano" if r["void_at"] else "Aktywne",
                local_stamp(r["work_date"]),r["actor"]])
        self.summary.setText(f"Razem • cała historia • {total//100},{total%100:02d} zł")
        fill_table(self.history, self.rows)

    def approve(self):
        if not self.events.selectedItems() or self.worker.currentData() is None:
            QMessageBox.information(self, "Akord", "Zaznacz zgłoszenie i wybierz pracownika.")
            return
        event = int(self.events.item(self.events.currentRow(),0).text())
        args = event, self.worker.currentData(), self.qty.value(), self.cents.value()
        confirmed_action(self, f"Zgłoszenie {event} • {self.worker.currentText()} • {args[2]} szt. × {args[3]} gr?",
                         lambda: self.store.assign_piecework(*args))

    def cancel(self):
        if self.history.selectedItems():
            entry = int(self.history.item(self.history.currentRow(),0).text())
            confirmed_action(self, f"Anulować rozliczenie {entry} i przywrócić sztuki do podziału?",
                             lambda: self.store.void_piecework(entry))

    def export(self):
        ReportsPage._export(self)


class UserProfilePage(PageBase):
    def __init__(
        self,
        go_home: Callable,
        get_view_state: Callable[[], DevViewState],
        apply_view_state: Callable[[str, str], None],
    ):
        super().__init__(
            "Profil / identyfikacja",
            go_home,
            "Development: przełącz rolę i dział, aby sprawdzić widok kierownika oraz pracownika.",
        )
        self.get_view_state = get_view_state
        self.apply_view_state = apply_view_state

        self.summary = QHBoxLayout()
        self.user_card = card("Użytkownik", "Development", "profil testowy", 260)
        self.role_card = card("Rola", "—", "widok aplikacji", 220)
        self.department_card = card("Dział", "—", "przypisanie operacyjne", 260)
        self.summary.addWidget(self.user_card)
        self.summary.addWidget(self.role_card)
        self.summary.addWidget(self.department_card)
        self.summary.addStretch(1)
        self.root.addLayout(self.summary)

        panel = QFrame()
        panel.setObjectName("panel")
        panel.setMaximumWidth(sp(960))
        pl = QVBoxLayout(panel)
        pl.addWidget(
            section_heading(
                "Widok Development",
                "Docelowo rola będzie wynikać z zalogowanego pracownika. "
                "Na razie możesz ręcznie sprawdzić oba widoki.",
            )
        )

        form = QFormLayout()
        form.setHorizontalSpacing(sp(16))
        form.setVerticalSpacing(sp(10))

        self.role_combo = QComboBox()
        self.role_combo.addItems(
            ["PRACOWNIK", "BRYGADZISTA", "KIEROWNIK", "ADMIN"]
        )
        form.addRow("Rola:", self.role_combo)

        self.department_combo = QComboBox()
        self.department_combo.addItems(list(DEPARTMENTS))
        form.addRow("Dział:", self.department_combo)
        pl.addLayout(form)

        note = QLabel(
            "PRACOWNIK / BRYGADZISTA: tylko własny dział i funkcje operacyjne.\n"
            "KIEROWNIK / ADMIN: pełny pasek zarządzania, wszystkie działy i moduły."
        )
        note.setObjectName("hint")
        note.setWordWrap(True)
        pl.addWidget(note)

        buttons = QHBoxLayout()
        worker = QPushButton("Pokaż widok pracownika")
        worker.setObjectName("secondary")
        worker.clicked.connect(lambda: self._quick_apply("PRACOWNIK"))
        buttons.addWidget(worker)

        manager = QPushButton("Pokaż widok kierownika")
        manager.setObjectName("primary")
        manager.clicked.connect(lambda: self._quick_apply("KIEROWNIK"))
        buttons.addWidget(manager)

        apply_btn = QPushButton("Zastosuj wybraną rolę")
        apply_btn.setObjectName("ghostGreen")
        apply_btn.clicked.connect(self._apply)
        buttons.addWidget(apply_btn)

        buttons.addStretch(1)
        pl.addLayout(buttons)

        pl.addSpacing(sp(12))
        pl.addWidget(section_heading("Identyfikacja docelowa"))
        identity = QLabel(
            "Login + PIN • RFID • QR • wylogowanie. "
            "W kolejnych etapach ta identyfikacja będzie ustalała rolę i dział automatycznie."
        )
        identity.setObjectName("hint")
        identity.setWordWrap(True)
        pl.addWidget(identity)

        self.root.addWidget(panel, alignment=Qt.AlignLeft)
        self.root.addStretch(1)
        self.refresh_data()

    @staticmethod
    def _set_card_value(frame: QFrame, value: str) -> None:
        label = frame.findChild(QLabel, "cardValue")
        if label is not None:
            label.setText(value)

    def refresh_data(self) -> None:
        state = self.get_view_state()
        self.role_combo.setCurrentText(state.role)
        self.department_combo.setCurrentText(state.department)
        self._set_card_value(self.role_card, state.role)
        self._set_card_value(self.department_card, state.department)

    def _quick_apply(self, role: str) -> None:
        self.role_combo.setCurrentText(role)
        self._apply()

    def _apply(self) -> None:
        role = self.role_combo.currentText().strip().upper()
        department = self.department_combo.currentText().strip()
        self.apply_view_state(role, department)
        self.refresh_data()


class DiagnosticsPage(PageBase):
    def __init__(self, go_home: Callable, config: ClientConfig):
        super().__init__("Diagnostyka", go_home, "Stan klienta Metalbox — bez danych produkcyjnych.")
        stats = QHBoxLayout()
        stats.addWidget(card("Wersja", APP_VERSION, "Development", 220))
        stats.addWidget(card("Serwer", config.server_ip or "—", "konfiguracja stanowiska", 260))
        stats.addWidget(card("Tryb", "TEST" if config.test_mode else "NORMALNY", "stan klienta", 220))
        stats.addWidget(card("Dane", "SQLITE DEV", "trwała baza Development", 220))
        stats.addStretch(1)
        self.root.addLayout(stats)

        panel = QFrame()
        panel.setObjectName("panel")
        panel.setMaximumWidth(sp(1000))
        pl = QVBoxLayout(panel)
        for label, value in [
            ("Połączenie z serwerem", "Niepodłączone"),
            ("Import Excel", "Nieaktywny"),
            ("Ostatni snapshot", "—"),
            ("Baza centralna", "Niepodłączona"),
            ("Audyt", "Niepodłączony"),
            ("Backup", "Niepodłączony"),
        ]:
            row_frame = QFrame()
            row_frame.setObjectName("diagnosticRow")
            row = QHBoxLayout(row_frame)
            row.setContentsMargins(sp(10), sp(7), sp(10), sp(7))
            left = QLabel(label)
            left.setFixedWidth(sp(240))
            left.setObjectName("diagnosticLabel")
            right = QLabel(value)
            right.setObjectName("hint")
            row.addWidget(left)
            row.addWidget(right)
            row.addStretch(1)
            pl.addWidget(row_frame)
        buttons = QHBoxLayout()
        for text in ("Test połączenia", "Kopiuj diagnostykę", "Eksport TXT", "Otwórz logi"):
            btn = QPushButton(text)
            btn.clicked.connect(lambda checked=False, t=text: mock_message(self, t))
            buttons.addWidget(btn)
        buttons.addStretch(1)
        pl.addLayout(buttons)
        self.root.addWidget(panel, alignment=Qt.AlignLeft)
        self.root.addStretch(1)


class EmployeesPage(PageBase):
    def __init__(self, go_home: Callable, store: MetalboxStore):
        super().__init__(
            "Pracownicy i obsada",
            go_home,
            "Profile pracowników, bieżące przypisania do sesji i historia czasu pracy.",
        )
        self.store = store
        self.employee_rows: list[dict] = []

        controls = QHBoxLayout()

        add = QPushButton("Dodaj pracownika")
        add.setObjectName("primary")
        add.clicked.connect(self._add_employee)
        controls.addWidget(add)

        refresh = QPushButton("Odśwież")
        refresh.setObjectName("secondary")
        refresh.clicked.connect(self.refresh_data)
        controls.addWidget(refresh)

        controls.addStretch(1)
        self.root.addLayout(controls)

        self.table = compact_table(
            [
                "Pracownik",
                "Dział",
                "Kompetencja",
                "Ranga",
                "Bieżąca sesja",
                "Status",
            ],
            [],
            [200, 160, 170, 130, 310, 110],
            260,
        )
        self.root.addWidget(self.table, alignment=Qt.AlignLeft)

        self.stats = QHBoxLayout()
        self.active_card = card("Aktywni", "0", "profile", 210)
        self.assigned_card = card("W sesji", "0", "pracownicy", 210)
        self.history_card = card("Wpisy pracy", "0", "rejestr", 210)
        self.stats.addWidget(self.active_card)
        self.stats.addWidget(self.assigned_card)
        self.stats.addWidget(self.history_card)
        self.stats.addStretch(1)
        self.root.addLayout(self.stats)

        self.root.addWidget(
            section_heading(
                "Historia pracy",
                "Każde wejście i wyjście z obsady jest przypisane do sesji, ZL i pozycji.",
            )
        )

        self.history_table = compact_table(
            [
                "Pracownik",
                "ZL",
                "Pozycja / produkt",
                "Dział",
                "Dołączył",
                "Wyszedł",
                "Czas",
            ],
            [],
            [180, 100, 290, 130, 160, 160, 105],
            270,
        )
        self.root.addWidget(self.history_table, alignment=Qt.AlignLeft)
        self.root.addStretch(1)

        self.refresh_data()

    @staticmethod
    def _set_card_value(frame: QFrame, value: int) -> None:
        label = frame.findChild(QLabel, "cardValue")
        if label is not None:
            label.setText(str(value))

    @staticmethod
    def _display_datetime(value: str | None) -> str:
        if not value:
            return "—"
        try:
            return datetime.fromisoformat(str(value)).strftime("%d.%m.%Y %H:%M:%S")
        except ValueError:
            return str(value)

    @staticmethod
    def _duration_text(seconds: int) -> str:
        seconds = max(0, int(seconds))
        hours, rem = divmod(seconds, 3600)
        minutes = rem // 60
        if hours:
            return f"{hours} h {minutes:02d} min"
        return f"{minutes} min"

    def _add_employee(self) -> None:
        name, ok = QInputDialog.getText(
            self,
            "Dodaj pracownika",
            "Imię i nazwisko / nazwa:",
        )
        if not ok or not name.strip():
            return

        department, ok = QInputDialog.getItem(
            self,
            "Dział pracownika",
            "Dział:",
            list(DEPARTMENTS),
            0,
            False,
        )
        if not ok:
            return

        competency, ok = QInputDialog.getText(
            self,
            "Kompetencja",
            "Stanowisko / kompetencja:",
        )
        if not ok:
            return

        role, ok = QInputDialog.getItem(
            self,
            "Ranga",
            "Ranga:",
            ["PRACOWNIK", "BRYGADZISTA", "KIEROWNIK", "ADMIN"],
            0,
            False,
        )
        if not ok:
            return

        try:
            self.store.create_employee(
                name=name,
                department=str(department),
                competency=competency,
                role=str(role),
                actor="development-user",
            )
            mark_update_check("employee:create")
            self.refresh_data()
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można dodać pracownika", str(exc))

    def refresh_data(self) -> None:
        self.employee_rows = self.store.list_employees()
        self.table.setRowCount(len(self.employee_rows))

        assigned = 0
        active = 0
        for row_index, employee in enumerate(self.employee_rows):
            assignment = str(employee.get("current_assignment") or "—")
            if assignment != "—":
                assigned += 1
            if str(employee.get("status")) == "AKTYWNY":
                active += 1

            values = [
                employee.get("name", "—"),
                employee.get("department", "—"),
                employee.get("competency", "—"),
                employee.get("role", "—"),
                assignment,
                employee.get("status", "—"),
            ]
            self.table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if column_index == 5:
                    item.setForeground(
                        QColor("#67dc8e")
                        if str(value) == "AKTYWNY"
                        else QColor("#727a74")
                    )
                self.table.setItem(row_index, column_index, item)

        history = ([] if (getattr(self.store, "identity", {}) or {}).get("role") == "PRACOWNIK"
                   else self.store.list_worker_work_log(limit=300))
        self.history_table.setRowCount(len(history))
        for row_index, entry in enumerate(history):
            product = "—"
            if entry.get("order_item_id") is not None:
                product = (
                    f'{entry.get("position_no", "—")}. '
                    f'{entry.get("symbol", "—")} • '
                    f'{entry.get("product_name", "—")}'
                )
            values = [
                entry.get("worker_name", "—"),
                entry.get("code", "—"),
                product,
                entry.get("department", "—"),
                self._display_datetime(entry.get("joined_at")),
                self._display_datetime(entry.get("left_at")),
                self._duration_text(int(entry.get("duration_seconds", 0))),
            ]
            self.history_table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                self.history_table.setItem(
                    row_index,
                    column_index,
                    QTableWidgetItem(str(value)),
                )

        self._set_card_value(self.active_card, active)
        self._set_card_value(self.assigned_card, assigned)
        self._set_card_value(self.history_card, len(history))
        mark_update_check("employees:view")
        if history:
            mark_update_check("employees:history_visible")



class QualityPage(PageBase):
    def __init__(self, go_home: Callable, store: MetalboxStore):
        super().__init__(
            "Jakość / braki / poprawki",
            go_home,
            "Zgłoszenia jakościowe oraz aktywny obieg poprawek.",
        )
        self.store = store
        self.rework_rows: list[dict] = []

        controls = QHBoxLayout()

        new_report = QPushButton("Nowe zgłoszenie")
        new_report.setObjectName("primary")
        new_report.clicked.connect(self._new_report)
        controls.addWidget(new_report)

        refresh = QPushButton("Odśwież")
        refresh.setObjectName("secondary")
        refresh.clicked.connect(self.refresh_data)
        controls.addWidget(refresh)

        controls.addStretch(1)
        self.root.addLayout(controls)

        self.root.addWidget(section_heading("Zdarzenia jakościowe"))

        self.table = compact_table(
            [
                "Data",
                "ZL",
                "Pozycja / produkt",
                "Dział",
                "Typ",
                "Ilość",
                "Przyczyna",
                "Sesja",
                "Zgłosił",
            ],
            [],
            [155, 100, 280, 140, 110, 80, 260, 90, 150],
            250,
        )
        self.root.addWidget(self.table, alignment=Qt.AlignLeft)

        stats = QHBoxLayout()
        self.reject_card = card("Braki", "0", "szt.", 210)
        self.rework_card = card("Do poprawki", "0", "szt.", 210)
        self.scrap_card = card("Złom", "0", "szt.", 210)
        stats.addWidget(self.reject_card)
        stats.addWidget(self.rework_card)
        stats.addWidget(self.scrap_card)
        stats.addStretch(1)
        self.root.addLayout(stats)

        self.root.addWidget(
            section_heading(
                "Poprawki w obiegu",
                "DO NAPRAWY → W NAPRAWIE → DO KONTROLI → ZAMKNIĘTA",
            )
        )

        self.rework_table = compact_table(
            [
                "ID",
                "ZL",
                "Produkt",
                "Źródło",
                "Naprawa w",
                "Ilość",
                "Status",
                "Przyczyna",
            ],
            [],
            [70, 95, 260, 130, 130, 80, 130, 260],
            230,
        )
        self.root.addWidget(self.rework_table, alignment=Qt.AlignLeft)

        actions = QHBoxLayout()
        for text, action in (
            ("Rozpocznij naprawę", "START"),
            ("Oznacz naprawione", "NAPRAWIONE"),
            ("Zaakceptuj poprawkę", "AKCEPTUJ"),
            ("Złom", "ZŁOM"),
        ):
            btn = QPushButton(text)
            if action == "AKCEPTUJ":
                btn.setObjectName("primary")
            elif action == "ZŁOM":
                btn.setObjectName("dangerGhost")
            else:
                btn.setObjectName("secondary")
            btn.clicked.connect(
                lambda checked=False, a=action: self._rework_action(a)
            )
            actions.addWidget(btn)
        actions.addStretch(1)
        self.root.addLayout(actions)
        self.root.addStretch(1)

        self.refresh_data()

    def _set_card_value(self, frame: QFrame, value: int) -> None:
        label = frame.findChild(QLabel, "cardValue")
        if label is not None:
            label.setText(str(value))

    def _new_report(self) -> None:
        dialog = QualityReportDialog(
            self.store,
            parent=self,
        )
        if dialog.exec() == QDialog.Accepted and dialog.saved:
            self.refresh_data()

    def _selected_rework(self) -> dict | None:
        row = self.rework_table.currentRow()
        if not (0 <= row < len(self.rework_rows)):
            QMessageBox.information(
                self,
                "Poprawki",
                "Najpierw zaznacz poprawkę na liście.",
            )
            return None
        return self.rework_rows[row]

    def _rework_action(self, action: str) -> None:
        item = self._selected_rework()
        if item is None:
            return

        employees = self.store.list_employees(active_only=True)
        names = [str(employee["name"]) for employee in employees]
        if not names:
            QMessageBox.warning(
                self,
                "Poprawki",
                "Brak aktywnych profili pracowników. Nie można zapisać wykonawcy akcji.",
            )
            return

        actor, ok = QInputDialog.getItem(
            self,
            "Kto wykonuje tę akcję?",
            "Wybierz pracownika:",
            names,
            0,
            False,
        )
        if not ok or not actor:
            return

        try:
            updated = self.store.transition_rework_job(
                int(item["id"]),
                action,
                actor=str(actor),
            )
            trigger = {
                "START": "rework:start",
                "NAPRAWIONE": "rework:repaired",
                "AKCEPTUJ": "rework:accept",
                "ZŁOM": "rework:scrap",
            }[action]
            mark_update_check(trigger)
            app_log(
                f"Poprawka #{updated['id']}: {action} -> {updated['status']}"
            )
            self.refresh_data()
        except ValueError as exc:
            QMessageBox.warning(self, "Nie można zmienić poprawki", str(exc))

    def refresh_data(self) -> None:
        rows = self.store.list_quality_events(limit=500)
        self.table.setRowCount(len(rows))

        for row_index, event in enumerate(rows):
            occurred_at = str(event.get("occurred_at", ""))
            try:
                occurred_at = datetime.fromisoformat(occurred_at).strftime(
                    "%d.%m.%Y %H:%M"
                )
            except ValueError:
                pass

            product = "—"
            if event.get("order_item_id") is not None:
                product = (
                    f'{event.get("position_no", "—")}. '
                    f'{event.get("symbol", "—")} • {event.get("name", "—")}'
                )

            values = [
                occurred_at,
                event.get("code", "—"),
                product,
                event.get("department", "—"),
                event.get("kind", "—"),
                event.get("quantity", 0),
                event.get("reason", "—"),
                event.get("session_id") or "—",
                event.get("reporter_name") or event.get("actor", "—"),
            ]

            self.table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if column_index == 4:
                    kind = str(value)
                    if kind == "ZŁOM":
                        item.setForeground(QColor("#eb7373"))
                    elif kind == "POPRAWKA":
                        item.setForeground(QColor("#e4bd68"))
                    elif kind == "BRAK":
                        item.setForeground(QColor("#dd8a72"))
                self.table.setItem(row_index, column_index, item)

        summary = self.store.quality_summary()
        self._set_card_value(self.reject_card, int(summary["reject"]))
        self._set_card_value(self.rework_card, int(summary["rework"]))
        self._set_card_value(self.scrap_card, int(summary["scrap"]))

        self.rework_rows = self.store.list_rework_jobs(limit=500)
        self.rework_table.setRowCount(len(self.rework_rows))

        for row_index, item in enumerate(self.rework_rows):
            product = f'{item["symbol"]} {item["name"]}'.strip()
            values = [
                item["id"],
                item["code"],
                product,
                item["source_department"],
                item["target_department"],
                item["quantity"],
                item["status"],
                item["reason"],
            ]
            self.rework_table.setRowHeight(row_index, sp(38))
            for column_index, value in enumerate(values):
                cell = QTableWidgetItem(str(value))
                if column_index == 6:
                    status = str(value)
                    if status == "ZŁOM":
                        cell.setForeground(QColor("#eb7373"))
                    elif status in {"DO_NAPRAWY", "W_NAPRAWIE", "DO_KONTROLI"}:
                        cell.setForeground(QColor("#e4bd68"))
                    elif status == "ZAMKNIĘTA":
                        cell.setForeground(QColor("#67dc8e"))
                self.rework_table.setItem(row_index, column_index, cell)


def fill_table(table, rows):
    table.setRowCount(len(rows))
    for index, row in enumerate(rows):
        table.setRowHeight(index, sp(38))
        for column, value in enumerate(row):
            table.setItem(index, column, QTableWidgetItem(str(value)))


class ShippingPage(PageBase):
    def __init__(self, go_home: Callable, store: MetalboxStore):
        super().__init__("Wysyłki", go_home,
            "Gotowość według ostatniej operacji wyrobu. Jednostki to zgłoszone palety i pojemniki. "
            "Zaznacz ZL i pozycję, aby zarejestrować wydanie.")
        self.store = store
        self.filter = QComboBox()
        self.filter.addItems(["Wszystkie", "Dzisiaj", "Ten tydzień", "Niekompletne", "Z jednostkami"])
        self.filter.currentIndexChanged.connect(self.refresh_data)
        filters = QHBoxLayout()
        filters.addWidget(self.filter)
        reference = QPushButton("Porównaj z arkuszem WYSYŁKI")
        reference.clicked.connect(self.reference)
        filters.addWidget(reference)
        back = QPushButton("Wróć do wydań")
        back.clicked.connect(lambda: self.close_reference() if hasattr(self,"reference_table") else self.refresh_data())
        filters.addWidget(back)
        filters.addStretch()
        self.root.addLayout(filters)
        self.summary = QLabel()
        self.root.addWidget(self.summary)
        self.table = compact_table(
            ["Termin", "ZL", "Klient", "Gotowe / plan", "Jednostki", "Stan ZL", "Kontrola", "Wydano"],
            [], [125, 120, 155, 145, 110, 150, 150, 100], 215)
        self.root.addWidget(self.table)

        self.item, self.qty, self.doc = QComboBox(), quantity_input(), QLineEdit()
        self.item.setMinimumWidth(sp(300))
        self.table.itemSelectionChanged.connect(self.selected)
        action_row(self, [("Pozycja", self.item), ("Szt.", self.qty), ("Nr WZ", self.doc)],
                   "Wydaj", self.issue)
        self.history = compact_table(["Wydanie", "WZ", "Poz.", "Symbol", "Szt.", "Wydał"],
                                     [], [190,165,80,220,90,160], 160)
        self.root.addWidget(self.history)
        self.code = ""

    def reference(self):
        path, _ = QFileDialog.getOpenFileName(self, "Wybierz plan", "", "Excel (*.xlsx *.xlsm)")
        if not path:
            return
        from plan_excel import shipping_reference
        try:
            snapshot = safe_snapshot(Path(path), PLAN_SNAPSHOT_DIR / "wysylki")
            rows = shipping_reference(snapshot.path)
        except (ValueError,OSError) as exc:
            QMessageBox.warning(self,"Podgląd wysyłek",str(exc))
            return
        if not hasattr(self,"reference_table"):
            self.reference_table = compact_table(["Excel • data","ZL","Opis","Szt.","Kol. D","Wydane ZL w bazie"],
                                                  [],[160,115,365,90,100,180],215)
            self.root.insertWidget(self.root.indexOf(self.table)+1,self.reference_table)
            self.reference_table.hide()
        shipped = {r["code"]:r["shipped"] for r in self.store.shipping_overview()}
        fill_table(self.reference_table, [r+[shipped.get(self.store._normalize_plan_order_code(r[1]),"—")] for r in rows])
        self.reference_table.show()
        self.table.hide()
        self.table.clearSelection()
        self.filter.setEnabled(False)
        self.summary.setText("Archiwum Excel • ilość w bazie dotyczy całego ZL. Dwuklik w tabeli wraca do wydań.")
        if not getattr(self,"_ref_connected",False):
            self.reference_table.cellDoubleClicked.connect(self.close_reference)
            self._ref_connected=True

    def close_reference(self, *_):
        self.reference_table.hide()
        self.table.show()
        self.filter.setEnabled(True)
        self.refresh_data()

    def selected(self):
        self.item.clear()
        self.code = ""
        if not self.table.selectedItems():
            self.history.setRowCount(0)
            return
        self.code = self.table.item(self.table.currentRow(),1).text()
        for r in self.store.delivery_items(self.code):
            free = min(r["quantity"],r["ready"]) - r["shipped"]
            self.item.addItem(f'{r["position_no"]}. {r["symbol"]} • do wydania {free}',r["id"])
        fill_table(self.history, [[local_stamp(r["stamp"]),r["document"],r["position_no"],
            r["symbol"],r["qty"],r["actor"]] for r in self.store.delivery_history(self.code)])

    def issue(self):
        if not self.code or not self.item.currentData():
            QMessageBox.information(self, "Wydanie", "Zaznacz zlecenie i pozycję.")
            return
        args = self.code, self.item.currentData(), self.qty.value(), self.doc.text()
        confirmed_action(self, f"Wydanie {args[0]} • {self.item.currentText()} • {args[2]} szt. • {args[3]}?",
                         lambda: self.store.deliver(*args))

    def refresh_data(self, *_):
        if hasattr(self,"reference_table"):
            self.reference_table.hide()
            self.table.show()
            self.filter.setEnabled(True)
        today = datetime.now().date()
        start = today - timedelta(days=today.weekday())
        mode = self.filter.currentText()
        rows = []
        for item in self.store.shipping_overview():
            try:
                due = datetime.fromisoformat(item["deadline"]).date()
            except (TypeError, ValueError):
                due = None
            if mode == "Dzisiaj" and due != today:
                continue
            if mode == "Ten tydzień" and not (due and start <= due < start + timedelta(days=7)):
                continue
            complete = not item["missing"] and item["ready"] >= item["quantity"]
            if mode == "Niekompletne" and complete:
                continue
            if mode == "Z jednostkami" and not item["units"]:
                continue
            check = "Brak technologii" if item["missing"] else ("Komplet" if complete else "Niekompletne")
            rows.append([item["deadline"] or "—", item["code"], item["client"],
                         f'{item["ready"]} / {item["quantity"]}', item["units"], item["status"], check, item["shipped"]])
        self.table.clearSelection()
        fill_table(self.table, rows)
        self.summary.setText(f"Liczba zleceń w widoku: {len(rows)}")


class ReportsPage(PageBase):
    def __init__(self, go_home: Callable, store: MetalboxStore):
        super().__init__("Raport wykonania operacji", go_home,
            "Sztuki liczone na każdej operacji według zgłoszeń. Rozliczenie pracowników otworzysz przyciskiem Akord.")
        self.store = store
        self.rows = []
        filters = QHBoxLayout()
        self.period, self.department, self.kind = QComboBox(), QComboBox(), QComboBox()
        for box, values in [
            (self.period, ["Dzisiaj", "Ten tydzień", "Ten miesiąc"]),
            (self.department, ["Wszystkie", *DEPARTMENTS]),
            (self.kind, ["Wszystkie", "DOBRE", "BRAK", "POPRAWKA", "ZŁOM"]),
        ]:
            box.addItems(values)
            box.currentIndexChanged.connect(self.refresh_data)
            filters.addWidget(box)
        export = QPushButton("Eksport CSV do Excela")
        export.clicked.connect(self._export)
        filters.addWidget(export)
        self.piecework = QPushButton("Akord")
        filters.addWidget(self.piecework)
        filters.addStretch(1)
        self.root.addLayout(filters)
        self.summary = QLabel()
        self.root.addWidget(self.summary)
        self.headers = ["Dział", "ZL", "Zgłoszenie", "Ilość"]
        self.table = compact_table(self.headers, [], [390, 160, 170, 120], 410)
        self.root.addWidget(self.table)

    def refresh_data(self, *_):
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        start = [today, today - timedelta(days=today.weekday()), today.replace(day=1)][self.period.currentIndex()]
        dept = self.department.currentText() if self.department.currentIndex() else ""
        data = self.store.production_report(start, today + timedelta(days=1), dept)
        self.rows = [[r["dept"], r["code"], r["kind"], r["quantity"]] for r in data
                     if not self.kind.currentIndex() or self.kind.currentText() == r["kind"]]
        fill_table(self.table, self.rows)
        totals = {kind: sum(r[3] for r in self.rows if r[2] == kind)
                  for kind in sorted({r[2] for r in self.rows})}
        self.summary.setText("    •    ".join(f"{k}: {v}" for k, v in totals.items()) or "Brak zgłoszeń")

    def _export(self):
        path, _ = QFileDialog.getSaveFileName(self, "Zapisz raport", "Raport.csv", "CSV (*.csv)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.writer(stream, delimiter=";")
                writer.writerow(self.headers)
                for row in self.rows:
                    writer.writerow(["'" + str(v) if str(v).lstrip().startswith(("=", "+", "-", "@"))
                                     else v for v in row])
        except OSError as exc:
            QMessageBox.warning(self, "Nie zapisano raportu", str(exc))


class TVPage(PageBase):
    def __init__(self, go_home: Callable, store: MetalboxStore):
        super().__init__("Widok TV / hala", go_home, "Kolejka operacji działu • tylko do odczytu")
        self.store = store
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._advance)
        self.interval, self.department = QComboBox(), QComboBox()
        self.interval.addItems(["10 s", "20 s", "30 s", "60 s"])
        self.interval.setCurrentIndex(1)
        self.interval.currentTextChanged.connect(self._set_interval)
        self._set_interval(self.interval.currentText())
        self.department.addItems(DEPARTMENTS)
        self.department.currentTextChanged.connect(self._reset)
        controls = QHBoxLayout()
        controls.addWidget(self.department)
        controls.addWidget(self.interval)
        for label, action in [("Start", self._start), ("Pauza", self.timer.stop),
                              ("Pełny ekran / powrót", self._toggle_fullscreen)]:
            button = QPushButton(label)
            button.clicked.connect(action)
            controls.addWidget(button)
        controls.addStretch(1)
        self.root.addLayout(controls)
        self.title = QLabel()
        self.title.setObjectName("tvTitle")
        self.root.addWidget(self.title)
        self.table = compact_table(["ZL", "Produkt", "Operacja", "Dobre / plan", "Status"],
                                   [], [150, 360, 220, 160, 180], 400)
        self.root.addWidget(self.table)
        self.offset = 0
        self.restore = None

    def _set_interval(self, text):
        self.timer.setInterval(int(text.split()[0]) * 1000)

    def _toggle_fullscreen(self):
        window = self.window()
        if self.restore is not None:
            window.setWindowState(self.restore)
            self.restore = None
        elif not window.isFullScreen():
            self.restore = window.windowState()
            window.showFullScreen()
        else:
            window.showNormal()

    def hideEvent(self, event):
        self.timer.stop()
        if self.restore is not None:
            self._toggle_fullscreen()
        super().hideEvent(event)

    def _start(self):
        self.refresh_data()
        self.timer.start()

    def _reset(self, *_):
        self.offset = 0
        self.refresh_data()

    def _advance(self):
        if self.offset + 8 < self.count:
            self.offset += 8
            self.refresh_data()
        else:
            self.department.setCurrentIndex((self.department.currentIndex() + 1) % self.department.count())

    def refresh_data(self):
        dept = self.department.currentText()
        rows = self.store.list_department_queue(dept)
        self.count = len(rows)
        if self.offset >= self.count:
            self.offset = 0
        self.title.setText(f"{dept}   •   {self.count} operacji   •   {datetime.now():%H:%M:%S}")
        fill_table(self.table, [[r["code"], f'{r["symbol"]} {r["name"]}', r["operation_name"],
                                f'{r["good_qty"]} / {r["planned_qty"]}', r["status"]]
                               for r in rows[self.offset:self.offset + 8]])


class SettingsPage(PageBase):
    def __init__(
        self,
        config: ClientConfig,
        go_home: Callable,
        change_connection: Callable,
        open_diagnostics: Callable,
        export_logs: Callable,
    ):
        super().__init__("Ustawienia", go_home, "Konfiguracja stanowiska i przyszłych modułów.")

        grid = QGridLayout()
        grid.setHorizontalSpacing(sp(14))
        grid.setVerticalSpacing(sp(14))
        sections = [
            ("Połączenie / serwer", f"Serwer: {config.server_ip or 'nie ustawiono'}\nStanowisko: {config.station_name}", "Zmień połączenie"),
            ("Plan produkcji Excel", "Snapshot kopii • porównanie zmian • oryginał tylko do odczytu", "Konfiguruj"),
            ("Zmiany i kalendarz", "I 06–14 • II 14–22 • III opcjonalna • sobota opcjonalna", "Edytuj"),
            ("Pracownicy / role", "Kompetencje • rangi • profile • e-mail • RFID/QR/PIN", "Otwórz"),
            ("Widok TV", "Karuzela działów • interwał • kolejność ekranów", "Konfiguruj"),
            ("Pilotaż", "Excel i A4 nadrzędne • Metalbox zbiera dane i porównuje", "Konfiguruj"),
            ("Produkty", "Katalogi • aliasy • karty • półprodukty • BOM", "Konfiguruj"),
            ("Raporty / akord", "Dobre sztuki • współczynniki • eksport • ukryte stawki", "Konfiguruj"),
            ("Jakość", "Braki • poprawki • złom • cofnięcia etapów", "Konfiguruj"),
            ("Wysyłki", "Palety • gotowość • transport • częściowa wysyłka", "Konfiguruj"),
            ("Motyw", "Czerń / biel / grafit + zielone akcenty", "Motywy"),
            ("Diagnostyka i logi", "1 klik → log Metalbox + Launcher + stan wersji • zapis ZIP na Pulpicie", "Pobierz logi"),
        ]
        for idx, (title, desc, action) in enumerate(sections):
            frame = QFrame()
            frame.setObjectName("settingsCard")
            frame.setFixedSize(sp(338), sp(188))
            layout = QVBoxLayout(frame)
            label = QLabel(title.upper())
            label.setObjectName("sectionTitle")
            layout.addWidget(label)
            description = QLabel(desc)
            description.setWordWrap(True)
            description.setObjectName("hint")
            layout.addWidget(description)
            layout.addStretch(1)
            btn = QPushButton(action)
            if idx == 0:
                btn.clicked.connect(change_connection)
            elif title == "Diagnostyka i logi":
                btn.setObjectName("primary")
                btn.clicked.connect(export_logs)
                layout.addWidget(btn)

                details_btn = QPushButton("Podgląd diagnostyki")
                details_btn.clicked.connect(open_diagnostics)
                layout.addWidget(details_btn)
                grid.addWidget(frame, idx // 4, idx % 4)
                continue
            else:
                targets = {"Plan produkcji Excel":"planner_page", "Pracownicy / role":"employees_page",
                           "Widok TV":"tv_page", "Produkty":"products_page", "Raporty / akord":"reports_page",
                           "Jakość":"quality_page", "Wysyłki":"shipping_page", "Pilotaż":"diagnostics_page"}
                if title in targets:
                    btn.clicked.connect(lambda checked=False, target=targets[title]:
                                        self.window().open_page(getattr(self.window(), target)))
                else:
                    btn.setText("W przygotowaniu")
                    btn.setEnabled(False)
            layout.addWidget(btn)
            grid.addWidget(frame, idx // 4, idx % 4)
        grid.setColumnStretch(4, 1)
        self.root.addLayout(grid)
        self.root.addStretch(1)


class MainWindow(QMainWindow):
    def __init__(self, config: ClientConfig, store: MetalboxStore):
        super().__init__()
        self.config = config
        self.store = store
        self.identity = getattr(store, "identity", None)
        self.view_state = (DevViewState(self.identity["role"], self.identity["department"])
                           if self.identity else DevViewState.load())
        self.setWindowTitle(f"{APP_NAME} {APP_VERSION}")
        self.setMinimumSize(sp(1180), sp(720))

        self.stack = QStackedWidget()
        self.setCentralWidget(self.stack)

        self.order_detail_page = OrderDetailPage(self.go_home, self.store)
        self.home = self._build_home()
        self.stack.addWidget(self.home)

        self.department_pages: dict[str, QWidget] = {}
        for department in DEPARTMENTS:
            page = DepartmentPage(department, self.go_home, self.store)
            self.department_pages[department] = page
            self.stack.addWidget(page)

        self.orders_page = OrdersPage(self.go_home, self.open_order, self.store)
        self.planner_page = PlannerPage(self.go_home, self.store)
        self.product_detail_page = ProductDetailPage(self.go_home, self.store)
        self.products_page = ProductsPage(self.go_home, self.open_product, self.store)
        self.alerts_page = AlertsPage(self.go_home, self.store)
        self.semiproducts_page = SemiProductsPage(self.go_home, self.store)
        self.user_profile_page = UserProfilePage(
            self.go_home,
            lambda: self.view_state,
            self.apply_dev_view_state,
        )
        self.diagnostics_page = DiagnosticsPage(self.go_home, self.config)
        self.employees_page = EmployeesPage(self.go_home, self.store)
        self.quality_page = QualityPage(self.go_home, self.store)
        self.shipping_page = ShippingPage(self.go_home, self.store)
        self.piecework_page = PieceworkPage(self.go_home, self.store)
        self.reports_page = ReportsPage(self.go_home, self.store)
        self.reports_page.piecework.clicked.connect(lambda: self.open_page(self.piecework_page))
        self.tv_page = TVPage(self.go_home, self.store)
        self.settings_page = SettingsPage(
            self.config,
            self.go_home,
            self._change_connection,
            lambda: self.open_page(self.diagnostics_page),
            lambda: export_diagnostics(self, self.config),
        )

        for page in (
            self.orders_page,
            self.order_detail_page,
            self.planner_page,
            self.products_page,
            self.product_detail_page,
            self.alerts_page,
            self.semiproducts_page,
            self.user_profile_page,
            self.diagnostics_page,
            self.employees_page,
            self.quality_page,
            self.shipping_page,
            self.reports_page,
            self.piecework_page,
            self.tv_page,
            self.settings_page,
        ):
            self.stack.addWidget(page)

        self.inactivity_timer = QTimer(self)
        self.inactivity_timer.setSingleShot(True)
        self.inactivity_timer.timeout.connect(self.go_home)
        QApplication.instance().installEventFilter(self)

        self.version_age_timer = QTimer(self)
        self.version_age_timer.timeout.connect(self._refresh_version_age)
        self.version_age_timer.start(1000)
        mark_update_check("version:update_age_visible")

        self.dev_exit_button: QPushButton | None = None
        if SHOW_DEV_EXIT_BUTTON:
            self.dev_exit_button = QPushButton("✕", self)
            self.dev_exit_button.setObjectName("devExitButton")
            self.dev_exit_button.setToolTip("Zamknij Metalbox — przycisk developerski")
            self.dev_exit_button.setFixedSize(sp(42), sp(42))
            self.dev_exit_button.clicked.connect(self._close_from_dev_button)
            self.dev_exit_button.raise_()
            self._position_dev_exit_button()

        QTimer.singleShot(0, self._apply_role_view)
        QTimer.singleShot(250, self._setup_update_test_panel)

    def eventFilter(self, obj, event):
        if event.type() in {QEvent.MouseButtonPress, QEvent.KeyPress, QEvent.TouchBegin, QEvent.Wheel}:
            self._restart_inactivity_timer()
        return super().eventFilter(obj, event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._position_dev_exit_button()
        self._position_update_test_panel()
        if hasattr(self, "department_buttons"):
            self._layout_departments()

    def _layout_departments(self) -> None:
        grid = self.grid_wrap.layout()
        columns = 5 if self.width() >= sp(1450) else 4
        if columns == getattr(self, "_department_columns", None):
            return
        self._department_columns = columns
        for index, button in enumerate(self.department_buttons.values()):
            grid.removeWidget(button)
            grid.addWidget(button, index // columns, index % columns)

    def _position_dev_exit_button(self) -> None:
        if self.dev_exit_button is None:
            return
        margin = sp(14)
        self.dev_exit_button.move(
            max(margin, self.width() - self.dev_exit_button.width() - margin),
            max(margin, self.height() - self.dev_exit_button.height() - margin),
        )
        self.dev_exit_button.raise_()

    def _close_from_dev_button(self) -> None:
        app_log("Zamknięcie aplikacji przyciskiem developerskim X.")
        self.close()

    def _restart_inactivity_timer(self) -> None:
        if self.stack.currentWidget() in (self.home, self.tv_page):
            self.inactivity_timer.stop()
        else:
            self.inactivity_timer.start(self.config.inactivity_seconds * 1000)

    def go_home(self) -> None:
        self.refresh_home()
        self.stack.setCurrentWidget(self.home)
        self.inactivity_timer.stop()

    def refresh_home(self) -> None:
        if not hasattr(self, "home_live_layout"):
            return

        while self.home_live_layout.count():
            item = self.home_live_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        rows = self.store.dashboard_live_orders(limit=12)
        if not self.view_state.management:
            rows = [
                row
                for row in rows
                if str(row["department"]) == self.view_state.department
            ]
        rows = rows[:4]
        if not rows:
            empty = QFrame()
            empty.setObjectName("panel")
            layout = QVBoxLayout(empty)
            layout.setContentsMargins(sp(16), sp(12), sp(16), sp(12))
            layout.addWidget(section_heading("Brak aktywnej produkcji"))
            note = QLabel("Brak aktywnych ZL w bazie Development.")
            note.setObjectName("hint")
            layout.addWidget(note)
            self.home_live_layout.addWidget(empty)
        else:
            for row in rows:
                self.home_live_layout.addWidget(
                    self._progress_card(
                        str(row["code"]),
                        str(row["department"]),
                        str(row["product"]),
                        int(row["planned_qty"]),
                        int(row["good_qty"]),
                        str(row["status"]),
                    )
                )
        self.home_live_layout.addStretch(1)

        alert_count = self.store.dashboard_alert_count()
        self.home_alerts_button.setText(
            f"{alert_count} ALERT" if alert_count == 1 else f"{alert_count} ALERTÓW"
        )
        self.home_alerts_button.setEnabled(alert_count > 0)

        for department, button in self.department_buttons.items():
            summary = self.store.department_summary(department)
            button.setText(
                f"{department}\n"
                f"A:{summary['active']}  O:{summary['waiting']}  W:{summary['paused']}"
            )

    def open_page(self, page: QWidget) -> None:
        if (
            not self.view_state.management
            and page in self._management_pages()
        ):
            QMessageBox.information(
                self,
                "Widok pracownika",
                "Ten moduł jest dostępny tylko dla kierownika lub administratora.\n\n"
                f"Twój widok: {self.view_state.role} • {self.view_state.department}",
            )
            return

        if hasattr(page, "refresh_data"):
            try:
                page.refresh_data()
            except Exception as exc:
                app_log(
                    f"Błąd odświeżania {page.__class__.__name__}: {exc}",
                    "ERROR",
                )
        self.stack.setCurrentWidget(page)
        if page is self.orders_page:
            mark_update_check("page:orders")
        elif page is self.products_page:
            mark_update_check("page:products")
        elif page is self.alerts_page:
            mark_update_check("alerts:open")
        elif page is self.quality_page:
            mark_update_check("quality:open")
        elif page is self.user_profile_page:
            mark_update_check("profile:open")
        app_log(f"Otwarty ekran: {page.__class__.__name__}")
        self._restart_inactivity_timer()

    def open_department(self, department: str) -> None:
        if (
            not self.view_state.management
            and department != self.view_state.department
        ):
            QMessageBox.information(
                self,
                "Widok pracownika",
                f"Masz przypisany dział: {self.view_state.department}.",
            )
            return

        mark_update_check("department:open")
        page = self.department_pages[department]
        if hasattr(page, "refresh_data"):
            page.refresh_data()
        if (
            getattr(page, "queue_rows", None)
            and all("order_item_id" in row for row in page.queue_rows)
        ):
            mark_update_check("production:item_cards_visible")
        self.open_page(page)

    def open_order(self, code: str) -> None:
        self.order_detail_page.set_order(code)
        mark_update_check("order:open")
        self.open_page(self.order_detail_page)

    def open_product(self, symbol: str) -> None:
        self.product_detail_page.set_product(symbol)
        self.open_page(self.product_detail_page)

    def _management_pages(self) -> set[QWidget]:
        return {
            self.orders_page,
            self.planner_page,
            self.products_page,
            self.product_detail_page,
            self.semiproducts_page,
            self.employees_page,
            self.quality_page,
            self.shipping_page,
            self.reports_page,
            self.piecework_page,
            self.tv_page,
            self.settings_page,
            self.diagnostics_page,
        }

    def apply_dev_view_state(self, role: str, department: str) -> None:
        if self.identity:
            QMessageBox.information(self, "Konto LAN", "Rolę i dział ustala administrator serwera.")
            return
        role = role.strip().upper()
        if role not in {"PRACOWNIK", "BRYGADZISTA", "KIEROWNIK", "ADMIN"}:
            role = "PRACOWNIK"
        if department not in DEPARTMENTS:
            department = "Zgrzewarki"

        self.view_state = DevViewState(role=role, department=department)
        self.view_state.save()
        self._apply_role_view()
        self.go_home()

        mark_update_check(
            "view:manager" if self.view_state.management else "view:worker"
        )
        app_log(
            f"Zmieniono widok Development: rola={role}, dział={department}"
        )

    def _apply_role_view(self) -> None:
        if not hasattr(self, "management_frame"):
            return

        manager = self.view_state.management
        self.management_frame.setVisible(manager)

        if hasattr(self, "home_subtitle"):
            self._refresh_version_age()

        if hasattr(self, "home_profile_button"):
            self.home_profile_button.setText(
                f"{self.view_state.role} • PROFIL"
            )

        if hasattr(self, "department_section_title"):
            self.department_section_title.setText(
                "Działy"
                if manager
                else f"Działy • Twój dział: {self.view_state.department}"
            )

        for department, button in getattr(self, "department_buttons", {}).items():
            # Układ działów jest zawsze taki sam. Pracownik widzi całą strukturę
            # zakładu, ale może wejść wyłącznie do swojego przypisanego działu.
            button.setVisible(True)
            if manager:
                button.setEnabled(True)
                button.setObjectName("departmentButton")
                button.setToolTip(f"Otwórz dział: {department}")
            elif department == self.view_state.department:
                button.setEnabled(True)
                button.setObjectName("departmentButtonAssigned")
                button.setToolTip("Twój przypisany dział — kliknij, aby otworzyć.")
            else:
                button.setEnabled(False)
                button.setObjectName("departmentButtonLocked")
                button.setToolTip(
                    f"Brak dostępu. Twój przypisany dział: {self.view_state.department}."
                )

            style = button.style()
            style.unpolish(button)
            style.polish(button)
            button.update()

        if not manager:
            mark_update_check("view:all_departments_visible")

        self.refresh_home()

    def _refresh_version_age(self) -> None:
        age = version_status_text()
        for label in self.findChildren(QLabel, "versionChip"):
            label.setText(age)

        if hasattr(self, "home_subtitle"):
            if self.view_state.management:
                self.home_subtitle.setText(f"Pulpit kierownika • {age}")
            else:
                self.home_subtitle.setText(
                    f"Pulpit pracownika • {self.view_state.department} • {age}"
                )


    def _setup_update_test_panel(self) -> None:
        state = load_dev_update_state()
        if not state:
            return
        if bool(state.get("ready_for_next", False)):
            return

        new_version = str(state.get("new_version", ""))
        if new_version and new_version != APP_VERSION:
            return

        self.update_test_panel = UpdateChecklistPanel(self)
        self.update_test_panel.setObjectName("updateTestOverlay")
        self.update_test_panel.setFixedHeight(sp(50))
        self.update_test_panel.show()
        self._position_update_test_panel()
        self.update_test_panel.raise_()
        mark_update_check("update_panel:visible")

        if self.dev_exit_button is not None:
            self.dev_exit_button.raise_()

        app_log(
            "Pokazano nakładkę testów aktualizacji bez zmiany layoutu: "
            f"{state.get('old_version', '—')} -> {state.get('new_version', APP_VERSION)}"
        )

    def _position_update_test_panel(self) -> None:
        panel = getattr(self, "update_test_panel", None)
        if panel is None or not panel.isVisible():
            return

        margin = sp(14)
        width = max(sp(720), self.width() - (margin * 2))
        width = min(width, sp(1500))
        x = max(margin, (self.width() - width) // 2)
        y = max(
            margin,
            self.height() - panel.height() - margin,
        )
        panel.setGeometry(x, y, width, panel.height())
        panel.raise_()

        if self.dev_exit_button is not None:
            self.dev_exit_button.raise_()

    def closeEvent(self, event) -> None:
        panel = getattr(self, "update_test_panel", None)
        if panel is not None:
            try:
                panel.flush_notes()
            except RuntimeError:
                pass
        super().closeEvent(event)


    def _build_home(self) -> QWidget:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(sp(24), sp(16), sp(24), sp(12))
        outer.setSpacing(sp(11))

        top = QHBoxLayout()
        titles = QVBoxLayout()
        brand = QLabel("METALBOX")
        brand.setObjectName("brand")
        self.home_subtitle = QLabel(
            f"Pulpit produkcyjny • {version_status_text()}"
        )
        self.home_subtitle.setObjectName("subtitle")
        titles.addWidget(brand)
        titles.addWidget(self.home_subtitle)

        mode = ("LAN • " + self.identity["name"] if self.identity else "LOKALNY TEST")
        connection = QLabel(f"● {mode} • {self.config.server_ip or 'SERWER'} • {self.config.station_name}")
        connection.setObjectName("connectionWarning" if self.config.test_mode else "connection")

        top.addLayout(titles)
        top.addStretch(1)
        top.addWidget(connection)
        self.home_profile_button = QPushButton("PROFIL / LOGOWANIE")
        self.home_profile_button.setObjectName("ghostGreen")
        self.home_profile_button.clicked.connect(
            lambda: self.open_page(self.user_profile_page)
        )
        top.addWidget(self.home_profile_button)
        outer.addLayout(top)

        self.management_frame = QFrame()
        self.management_frame.setObjectName("managementBar")
        self.management_frame.setFixedHeight(sp(56))
        management = QHBoxLayout(self.management_frame)
        management.setContentsMargins(sp(8), sp(8), sp(8), sp(8))
        management.setSpacing(sp(7))

        # Pages are created after home, therefore callbacks resolve attributes at click time.
        callbacks = [
            ("ZLECENIA", lambda: self.open_page(self.orders_page)),
            ("PLANISTA", lambda: self.open_page(self.planner_page)),
            ("PRODUKTY", lambda: self.open_page(self.products_page)),
            ("PÓŁPRODUKTY", lambda: self.open_page(self.semiproducts_page)),
            ("PRACOWNICY", lambda: self.open_page(self.employees_page)),
            ("JAKOŚĆ", lambda: self.open_page(self.quality_page)),
            ("WYSYŁKI", lambda: self.open_page(self.shipping_page)),
            ("RAPORTY", lambda: self.open_page(self.reports_page)),
            ("TV", lambda: self.open_page(self.tv_page)),
            ("USTAWIENIA", lambda: self.open_page(self.settings_page)),
        ]
        for text, callback in callbacks:
            btn = QPushButton(text)
            btn.setObjectName("managementButton")
            btn.setFixedHeight(sp(38))
            btn.clicked.connect(callback)
            management.addWidget(btn)
        management.addStretch(1)
        outer.addWidget(self.management_frame)

        self.department_section_title = QLabel("Działy")
        self.department_section_title.setObjectName("sectionTitle")
        outer.addWidget(self.department_section_title)

        self.grid_wrap = QFrame()
        self.grid_wrap.setObjectName("gridWrap")
        self.grid_wrap.setMaximumWidth(sp(1680))
        self.grid_wrap.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        grid = QGridLayout(self.grid_wrap)
        grid.setContentsMargins(sp(14), sp(14), sp(14), sp(14))
        grid.setHorizontalSpacing(sp(11))
        grid.setVerticalSpacing(sp(11))

        self.department_buttons: dict[str, QPushButton] = {}
        for department in DEPARTMENTS:
            btn = QPushButton(department)
            btn.setObjectName("departmentButton")
            btn.setFixedSize(sp(270), sp(76))
            btn.clicked.connect(lambda checked=False, d=department: self.open_department(d))
            self.department_buttons[department] = btn

        self._layout_departments()
        outer.addWidget(self.grid_wrap, alignment=Qt.AlignLeft | Qt.AlignTop)

        line = QHBoxLayout()
        title = QLabel("Produkcja na bieżąco")
        title.setObjectName("sectionTitle")
        line.addWidget(title)
        line.addStretch(1)
        self.home_alerts_button = QPushButton("0 ALERTÓW")
        self.home_alerts_button.setObjectName("dangerGhost")
        self.home_alerts_button.clicked.connect(lambda: self.open_page(self.alerts_page))
        line.addWidget(self.home_alerts_button)
        outer.addLayout(line)

        live_scroll = QScrollArea()
        live_scroll.setWidgetResizable(True)
        live_scroll.setFrameShape(QFrame.NoFrame)
        live_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        live_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        live_scroll.setFixedHeight(sp(142))

        live_body = QWidget()
        self.home_live_layout = QHBoxLayout(live_body)
        self.home_live_layout.setContentsMargins(0, 0, 0, 0)
        self.home_live_layout.setSpacing(sp(10))
        live_scroll.setWidget(live_body)
        outer.addWidget(live_scroll)

        QTimer.singleShot(0, self.refresh_home)

        outer.addStretch(1)
        footer = QLabel("Stworzone przez Edwina Karolczyka dla Metalbox sp. z o.o.")
        footer.setObjectName("footer")
        footer.setAlignment(Qt.AlignCenter)
        outer.addWidget(footer)
        return page

    def _progress_card(self, code: str, department: str, product: str, total: int, done: int, status: str) -> QFrame:
        frame = QFrame()
        frame.setObjectName("progressCard")
        frame.setFixedWidth(sp(315))

        layout = QVBoxLayout(frame)
        layout.setContentsMargins(sp(12), sp(9), sp(12), sp(9))
        head = QLabel(f"{code} • {department}")
        head.setObjectName("progressHead")
        product_label = QLabel(product)
        product_label.setObjectName("progressProduct")
        product_label.setWordWrap(True)
        bar = QProgressBar()
        bar.setRange(0, total)
        bar.setValue(done)
        bar.setFormat(f"{done} / {total} szt. • %p%")
        status_label = QLabel(status)
        status_label.setObjectName("statusHintPaused" if status == "WSTRZYMANE" else "statusHint")

        layout.addWidget(head)
        layout.addWidget(product_label)
        layout.addStretch(1)
        layout.addWidget(bar)
        layout.addWidget(status_label)
        return frame

    def _change_connection(self) -> None:
        dialog = ConnectionDialog(self.config, self)
        if dialog.exec() != QDialog.Accepted:
            return
        self.config.server_ip = dialog.ip_edit.text().strip()
        self.config.station_name = dialog.station_edit.text().strip() or "Stanowisko produkcyjne"
        self.config.inactivity_seconds = dialog.timeout_spin.value()
        self.config.test_mode = dialog.use_test_mode
        self.config.lan = dialog.remote is not None
        self.config.configured = True
        self.config.save()
        app_log(
            f"Zmieniono konfigurację stanowiska: serwer={self.config.server_ip or '-'}, "
            f"stanowisko={self.config.station_name}, test_mode={self.config.test_mode}"
        )
        QMessageBox.information(
            self,
            "Zapisano",
            "Konfiguracja została zapisana. Uruchom ponownie Metalbox, aby przełączyć bazę. Do tego czasu pracujesz na dotychczasowych danych.",
        )


STYLESHEET = """
QWidget {
    background: #0b0d0f;
    color: #f3f5f3;
    font-family: "Segoe UI";
    font-size: 13px;
}
QMainWindow, QDialog {
    background: #0b0d0f;
}
QLabel {
    background: transparent;
}
QLabel#brand {
    font-size: 29px;
    font-weight: 900;
    letter-spacing: 2px;
}
QLabel#subtitle, QLabel#hint {
    color: #929892;
}
QLabel#connection {
    color: #45d477;
    font-weight: 800;
}
QLabel#connectionWarning {
    color: #d9b560;
    font-weight: 800;
}
QLabel#pageTitle {
    font-size: 27px;
    font-weight: 900;
}
QLabel#versionChip {
    background: #101814;
    color: #67dc8e;
    border: 1px solid #2d7547;
    border-radius: 7px;
    padding: 5px 9px;
    font-size: 11px;
    font-weight: 850;
}
QFrame#pageSeparator {
    background: #272d29;
    border: none;
}
QLabel#detailTitle {
    font-size: 23px;
    font-weight: 900;
}
QLabel#sectionTitle, QLabel#cardTitle {
    font-size: 14px;
    font-weight: 850;
    letter-spacing: 0.4px;
}
QLabel#sectionHeader {
    font-size: 16px;
    font-weight: 900;
    color: #f4f6f4;
}
QLabel#cardValue {
    font-size: 24px;
    font-weight: 900;
    color: #ffffff;
}
QLabel#footer {
    color: #666c67;
    font-size: 12px;
}
QLabel#tvTitle {
    font-size: 32px;
    font-weight: 900;
    letter-spacing: 2px;
}
QLabel#tvCardTitle {
    font-size: 18px;
    font-weight: 800;
}
QFrame#managementBar,
QFrame#gridWrap,
QFrame#orderCard,
QFrame#progressCard,
QFrame#card,
QFrame#panel,
QFrame#settingsCard,
QFrame#tvCard {
    background: #141719;
    border: 1px solid #292e2b;
    border-radius: 10px;
}
QPushButton {
    background: #171b1d;
    border: 1px solid #343a36;
    border-radius: 7px;
    padding: 8px 12px;
    font-weight: 650;
}
QPushButton:hover {
    background: #202522;
    border-color: #45d477;
}
QPushButton:disabled {
    background: #111315;
    border-color: #252925;
    color: #666d68;
}
QPushButton#primary {
    background: #2aa85a;
    border-color: #43cf73;
    color: #ffffff;
}
QPushButton#primary:hover {
    background: #34bc66;
}
QPushButton#ghostGreen {
    background: #121815;
    border-color: #2d7547;
    color: #65dc8d;
}
QPushButton#warningGhost {
    background: #1d1910;
    border-color: #6c572d;
    color: #e2bd68;
}
QPushButton#warningGhost:hover {
    background: #302715;
    border-color: #b9903f;
}
QPushButton#dangerGhost {
    background: #181313;
    border-color: #693535;
    color: #e77d7d;
}
QPushButton#devExitButton {
    background: #181313;
    border: 1px solid #693535;
    border-radius: 10px;
    color: #e77d7d;
    font-size: 18px;
    font-weight: 900;
    padding: 0px;
}
QPushButton#devExitButton:hover {
    background: #3a1717;
    border-color: #d75e5e;
    color: #ffffff;
}
QPushButton#secondary {
    background: #101315;
}
QPushButton#departmentButton {
    background: #15191b;
    font-size: 15px;
    font-weight: 850;
    text-align: left;
    padding: 14px 16px;
    border-left: 3px solid #2f8f52;
}
QPushButton#departmentButton:hover {
    background: #1a211d;
    border-color: #45d477;
}
QPushButton#departmentButtonAssigned {
    background: #173a25;
    color: #ffffff;
    border: 2px solid #45d477;
    border-left: 5px solid #67dc8e;
    font-size: 15px;
    font-weight: 900;
    text-align: left;
    padding: 14px 16px;
}
QPushButton#departmentButtonAssigned:hover {
    background: #1d4a2f;
    border-color: #72e79a;
}
QPushButton#departmentButtonLocked {
    background: #101214;
    color: #5f6662;
    border: 1px solid #222724;
    border-left: 3px solid #303633;
    font-size: 15px;
    font-weight: 750;
    text-align: left;
    padding: 14px 16px;
}
QPushButton#departmentButtonLocked:disabled {
    background: #101214;
    color: #5f6662;
    border-color: #222724;
}
QPushButton#managementButton {
    background: #101315;
    font-size: 11px;
    font-weight: 850;
    padding-left: 13px;
    padding-right: 13px;
}
QPushButton#managementButton:hover {
    background: #18201b;
}
QLabel#orderCode {
    min-width: 78px;
    font-size: 18px;
    font-weight: 900;
}
QLabel#orderDetails {
    color: #d6dad7;
    font-weight: 650;
}
QLabel#statusPill {
    background: #15331f;
    color: #65dc8d;
    border: 1px solid #2d7547;
    border-radius: 8px;
    padding: 5px 9px;
    font-weight: 850;
}
QLabel#statusPillPaused {
    background: #322716;
    color: #e2bd68;
    border: 1px solid #6b5529;
    border-radius: 8px;
    padding: 5px 9px;
    font-weight: 850;
}
QLabel#progressHead {
    font-weight: 850;
}
QLabel#progressProduct {
    color: #b6bcb7;
}
QLabel#statusHint {
    color: #68dc8e;
    font-size: 11px;
    font-weight: 800;
}
QLabel#statusHintPaused {
    color: #e1b95f;
    font-size: 11px;
    font-weight: 800;
}
QLabel#routeBadge {
    background: #15331f;
    color: #72e79a;
    border: 1px solid #2d7547;
    border-radius: 6px;
    padding: 8px 12px;
    font-weight: 850;
}
QLabel#routeArrow {
    color: #72e79a;
    font-size: 18px;
    font-weight: 900;
}
QProgressBar {
    border: 1px solid #343a36;
    border-radius: 6px;
    text-align: center;
    min-height: 22px;
    background: #0a0c0d;
    font-weight: 750;
}
QProgressBar::chunk {
    background: #32b963;
    border-radius: 5px;
}
QLineEdit, QSpinBox, QComboBox {
    background: #121517;
    border: 1px solid #343a36;
    border-radius: 6px;
    padding: 8px;
    min-height: 18px;
}
QCheckBox {
    spacing: 10px;
    padding: 7px 4px;
}
QCheckBox:hover {
    background: #121815;
}
QWidget#updateTestOverlay {
    background: #0f1213;
    border: 1px solid #47554d;
    border-radius: 10px;
}
QLabel#updatePanelTitle {
    color: #f3f5f3;
    font-weight: 900;
    font-size: 13px;
}
QFrame#updateCheckRow {
    background: #111416;
    border: 1px solid #2a302c;
    border-radius: 8px;
}
QLabel#checkOk {
    color: #67dc8e;
    font-weight: 900;
}
QLabel#checkProblem {
    color: #eb7373;
    font-weight: 900;
}
QLabel#checkWaiting {
    color: #e4bd68;
    font-weight: 850;
}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus {
    border-color: #45d477;
}
QTableWidget {
    background: #101315;
    alternate-background-color: #15191b;
    border: 1px solid #292e2b;
    border-radius: 8px;
    gridline-color: transparent;
    selection-background-color: #1d5b36;
    selection-color: #ffffff;
    padding: 2px;
}
QHeaderView::section {
    background: #171b1d;
    color: #dfe4e0;
    border: none;
    border-right: 1px solid #292e2b;
    border-bottom: 1px solid #343a36;
    padding: 8px;
    font-size: 11px;
    font-weight: 850;
}
QFrame#settingsCard {
    background: #141719;
    border: 1px solid #292e2b;
    border-radius: 10px;
}
QFrame#diagnosticRow {
    background: #101315;
    border: 1px solid #252a27;
    border-radius: 6px;
}
QFrame#orderItemRow {
    background: #111416;
    border: 1px solid #2a302c;
    border-radius: 8px;
}
QLabel#positionBadge {
    background: #173c28;
    color: #72e59a;
    border-radius: 6px;
    padding: 5px;
    font-weight: 900;
}
QLabel#warningText {
    background: #1d1910;
    color: #e2bd68;
    border: 1px solid #6c572d;
    border-radius: 7px;
    padding: 10px;
    font-weight: 750;
}
QLabel#sessionActive {
    color: #67dc8e;
    font-size: 11px;
    font-weight: 900;
}
QLabel#sessionPaused {
    color: #e4bd68;
    font-size: 11px;
    font-weight: 900;
}
QLabel#sessionNone {
    color: #727a74;
    font-size: 11px;
    font-weight: 800;
}
QLabel#diagnosticLabel {
    color: #dfe4e0;
    font-weight: 750;
}
QScrollArea {
    border: none;
}
QScrollBar:vertical {
    background: #0e1112;
    width: 10px;
    margin: 0px;
}
QScrollBar::handle:vertical {
    background: #343b36;
    min-height: 28px;
    border-radius: 5px;
}
QScrollBar::handle:vertical:hover {
    background: #45835b;
}
QScrollBar:horizontal {
    background: #0e1112;
    height: 10px;
}
QScrollBar::handle:horizontal {
    background: #343b36;
    min-width: 28px;
    border-radius: 5px;
}
"""


def isolate_lan_files(host, account):
    global MULTI_PLAN_SOURCES_DIR, PLAN_SNAPSHOT_DIR, PLAN_COLUMN_MAPPING_FILE
    scope = hashlib.sha256(json.dumps([host,account]).encode()).hexdigest()[:20]
    folder = DEV_DATA_DIR / "lan" / scope
    folder.mkdir(parents=True, exist_ok=True)
    MULTI_PLAN_SOURCES_DIR = folder / "sources"
    PLAN_SNAPSHOT_DIR = folder / "snapshots"
    PLAN_COLUMN_MAPPING_FILE = folder / "mapping.json"


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    configure_ui_scale(app)
    app.setStyleSheet(scaled_stylesheet(STYLESHEET))
    install_exception_logger()
    app_log(f"Start Metalbox {APP_VERSION}")

    if not ensure_access_password():
        return 0

    config = ClientConfig.load()
    store = None
    if not config.configured or config.lan:
        dialog = ConnectionDialog(config)
        if dialog.exec() != QDialog.Accepted:
            return 0
        config.server_ip = dialog.ip_edit.text().strip()
        config.station_name = dialog.station_edit.text().strip() or "Stanowisko produkcyjne"
        config.inactivity_seconds = dialog.timeout_spin.value()
        config.test_mode = dialog.use_test_mode
        store = dialog.remote
        config.lan = store is not None
        config.configured = True
        config.save()

    DEV_DATA_DIR.mkdir(parents=True, exist_ok=True)
    if store is not None:
        isolate_lan_files(config.server_ip, store.identity["name"])
    else:
        config.test_mode = True
        if DEV_DB_FILE.exists():
            import sqlite3
            from contextlib import closing
            backup = DEV_DATA_DIR / "before-0.1.31.0.sqlite3"
            if not backup.exists():
                temp = backup.with_suffix(".tmp-" + secrets.token_hex(6))
                with closing(sqlite3.connect(DEV_DB_FILE)) as src, closing(sqlite3.connect(temp)) as dst:
                    src.backup(dst)
                    if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise RuntimeError("Nie można potwierdzić kopii bazy.")
                os.replace(temp, backup)
        store = MetalboxStore(DEV_DB_FILE)
        seeded = store.seed_development_data()
        progress_seeded = store.ensure_development_progress_seeded()
        employees_seeded = store.ensure_development_employees_seeded()
        products_seeded = store.ensure_development_products_seeded()

        hint_import = {"inserted": 0, "total": 0}
        try:
            hint_entries = [
                line.strip()
                for line in PRODUCT_HINTS_FILE.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            hint_import = store.import_product_hints(hint_entries)
        except OSError as exc:
            app_log(f"Brak źródła podpowiedzi produktów: {PRODUCT_HINTS_FILE} • {exc}", "WARN")

        app_log(
            f"Baza Development gotowa: {DEV_DB_FILE} • "
            f"seed={'tak' if seeded else 'nie'} • "
            f"postęp_seed={'tak' if progress_seeded else 'nie'} • "
            f"pracownicy_seed={'tak' if employees_seeded else 'nie'} • "
            f"produkty_seed={'tak' if products_seeded else 'nie'} • "
            f"podpowiedzi={hint_import.get('total', 0)} "
            f"(nowe {hint_import.get('inserted', 0)})"
        )

    window = MainWindow(config, store)
    window.showFullScreen()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
