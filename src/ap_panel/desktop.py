"""Native Qt Widgets application; hardware/asyncio stays off the GUI thread."""

from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import json
import logging
import os
import signal
import stat
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QLibraryInfo, QObject, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .board import list_devices
from .config import Hardware, Settings
from .profiles import Profile
from .runtime import Runtime
from .workbench import BenchPlan, Workbench, hardware_fingerprint

LOG = logging.getLogger(__name__)


class DesktopEngine(QObject):
    """A single asyncio owner for either the bridge or the breadboard workbench."""

    updated = Signal(dict)
    completed = Signal(str, str)

    def __init__(
        self,
        hardware: Hardware,
        profiles: list[Profile],
        settings: Settings,
        initial_mode: str | None = None,
        record_path: Path | None = None,
    ):
        super().__init__()
        self.hardware, self.profiles, self.settings = hardware, profiles, settings
        self.record_path = record_path
        self._loop = asyncio.new_event_loop()
        self._service: Runtime | Workbench | None = None
        self._ready = threading.Event()
        self._closing = False
        self._initial_mode = initial_mode
        self._thread = threading.Thread(target=self._run, name="ap-panel-runtime", daemon=False)
        self._thread.start()
        if not self._ready.wait(5):
            raise RuntimeError("Application worker did not start")

    def _run(self):
        asyncio.set_event_loop(self._loop)
        self._lock = asyncio.Lock()
        self._ready.set()
        self._loop.run_until_complete(self._lifetime())
        self._loop.run_until_complete(self._loop.shutdown_asyncgens())
        self._loop.close()

    async def _lifetime(self):
        self._shutdown = asyncio.Event()
        if self._initial_mode:
            try:
                await self._open_bridge(self._initial_mode, self.settings)
            except Exception as exc:
                self.completed.emit("bridge", str(exc))
        publisher = asyncio.create_task(self._publish())
        await self._shutdown.wait()
        publisher.cancel()
        await asyncio.gather(publisher, return_exceptions=True)

    async def _publish(self):
        while True:
            try:
                status = self._service.status() if self._service else {"mode": "idle"}
                self.updated.emit(copy.deepcopy(status))
            except Exception:
                LOG.exception("Could not publish desktop status")
            await asyncio.sleep(0.1)

    async def _close_service(self):
        previous, self._service = self._service, None
        if previous:
            await previous.close()

    async def _open_bridge(self, mode: str, settings: Settings):
        await self._close_service()
        self._service = Runtime(
            self.hardware, self.profiles, settings, mode=mode, record_path=self.record_path
        )
        await self._service.launch()

    def submit(self, name: str, *args) -> concurrent.futures.Future:
        if self._closing:
            raise RuntimeError("Application is closing")
        return asyncio.run_coroutine_threadsafe(self._execute(name, *args), self._loop)

    async def _execute(self, name: str, *args):
        async with self._lock:
            try:
                if name == "workbench":
                    plan, settings, provision = args
                    await self._close_service()
                    self._service = Workbench(
                        self.hardware, settings, plan, record_path=self.record_path
                    )
                    await self._service.connect(provision=provision)
                elif name == "bridge":
                    await self._open_bridge(*args)
                elif name == "disconnect":
                    await self._close_service()
                elif name in {
                    "pulse_lamp",
                    "test_lcd",
                    "stop_outputs",
                    "reset_counts",
                    "mark_result",
                }:
                    if not isinstance(self._service, Workbench):
                        raise ValueError("Start a breadboard test session first")
                    method = getattr(self._service, name)
                    result = method(*args)
                    if asyncio.iscoroutine(result):
                        await result
                elif name in {"start", "stop", "select_profile"}:
                    if not isinstance(self._service, Runtime):
                        raise ValueError("Open the simulator bridge first")
                    await getattr(self._service, name)(*args)
                else:
                    raise ValueError("Unknown desktop action")
                if self._service:
                    self.updated.emit(copy.deepcopy(self._service.status()))
                else:
                    self.updated.emit({"mode": "idle"})
                self.completed.emit(name, "")
            except Exception as exc:
                LOG.info("Desktop action %s failed: %s", name, exc)
                self.completed.emit(name, str(exc))

    def shutdown(self) -> concurrent.futures.Future:
        self._closing = True

        async def finish():
            try:
                async with self._lock:
                    await self._close_service()
            finally:
                self._shutdown.set()

        return asyncio.run_coroutine_threadsafe(finish(), self._loop)

    def join(self):
        self._thread.join(5)


def button(text: str, callback) -> QPushButton:
    result = QPushButton(text)
    result.clicked.connect(callback)
    return result


class MainWindow(QMainWindow):
    def __init__(
        self,
        engine: DesktopEngine,
        hardware: Hardware,
        settings: Settings,
        initial_mode: str | None = None,
    ):
        super().__init__()
        self.engine, self.hardware, self.settings = engine, hardware, settings
        self.setWindowTitle("AP Panel — Breadboard Workbench")
        self.resize(1240, 880)
        self.setMinimumSize(960, 680)
        self.status: dict = {"mode": "idle"}
        self.busy = False
        self._close_future = None
        self._can_close = False
        self._row_ids: list[str] = []
        self._display_signature = None
        self._notes_device = None
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(24, 18, 24, 18)
        heading = QLabel("AP PANEL  /  HARDWARE LAB")
        heading.setObjectName("heading")
        layout.addWidget(heading)
        self.connection = QLabel("Select the parts installed on your breadboard, then connect.")
        self.connection.setWordWrap(True)
        layout.addWidget(self.connection)
        toolbar = QHBoxLayout()
        self.board_select = QComboBox()
        self.board_select.setMinimumWidth(310)
        self.refresh = button("Refresh USB", self.refresh_boards)
        self.disconnect = button("Disconnect / clear outputs", lambda: self.act("disconnect"))
        toolbar.addWidget(QLabel("Pico 2"))
        toolbar.addWidget(self.board_select, 1)
        toolbar.addWidget(self.refresh)
        toolbar.addWidget(self.disconnect)
        layout.addLayout(toolbar)
        self.message = QLabel("")
        self.message.setObjectName("message")
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._workbench_tab(), "Breadboard tests")
        self.tabs.addTab(self._bridge_tab(initial_mode), "Simulator bridge")
        if initial_mode:
            self.tabs.setCurrentIndex(1)
        layout.addWidget(self.tabs, 1)
        self.footer = QLabel(
            "Breadboard results are local observations, not aircraft qualification. Closing this window clears reachable outputs."
        )
        self.footer.setWordWrap(True)
        self.footer.setObjectName("muted")
        layout.addWidget(self.footer)
        self.setCentralWidget(root)
        engine.updated.connect(self.update_status)
        engine.completed.connect(self.completed)
        self.refresh_boards()
        self._close_timer = QTimer(self)
        self._close_timer.timeout.connect(self._check_close)
        self._enable_controls()

    def _workbench_tab(self) -> QWidget:
        container = QWidget()
        outer = QVBoxLayout(container)
        intro = QLabel(
            "Add one part at a time. Only the selected devices are configured and monitored; X-Plane is not used."
        )
        intro.setWordWrap(True)
        outer.addWidget(intro)
        split = QSplitter(Qt.Orientation.Horizontal)
        setup = QWidget()
        setup_layout = QVBoxLayout(setup)
        presets = QHBoxLayout()
        presets.addWidget(button("Pico only", lambda: self.preset("pico")))
        presets.addWidget(button("First button", lambda: self.preset("button")))
        presets.addWidget(button("Full panel", lambda: self.preset("full")))
        setup_layout.addLayout(presets)
        self.setup_group = QGroupBox("Installed on this breadboard")
        form = QFormLayout(self.setup_group)
        self.input_chips = QComboBox()
        self.input_chips.addItems(
            ["No input registers", "1 × 74HC165 (IC1, 0–7)", "2 × 74HC165 (IC1 + IC2, 0–15)"]
        )
        self.output_chips = QComboBox()
        self.output_chips.addItems(
            [
                "No output registers",
                "1 × 74HC595 (U2, 0–7)",
                "2 × 74HC595 (U2 + U3, 0–15)",
                "3 × 74HC595 (U2–U4, 0–23)",
            ]
        )
        form.addRow("Input chain", self.input_chips)
        form.addRow("Output chain", self.output_chips)
        self.lcd_installed = QCheckBox("20 × 4 LCD connected")
        self.address = QComboBox()
        self.address.addItem("0x27", 39)
        self.address.addItem("0x3F", 63)
        form.addRow(self.lcd_installed)
        form.addRow("LCD address", self.address)
        self.encoder_checks = {}
        encoder_group = QWidget()
        encoder_grid = QGridLayout(encoder_group)
        encoder_grid.setContentsMargins(0, 0, 0, 0)
        for index, e in enumerate(self.hardware.encoders):
            check = QCheckBox(f"{e.name} · GP{e.gpio_a}/{e.gpio_b}")
            self.encoder_checks[e.name] = check
            encoder_grid.addWidget(check, index // 2, index % 2)
            check.toggled.connect(self._plan_changed)
        form.addRow("Encoders", encoder_group)
        self.input_checks = {}
        inputs = QWidget()
        grid = QGridLayout(inputs)
        grid.setContentsMargins(0, 0, 0, 0)
        for p in sorted(self.hardware.inputs, key=lambda x: x.index):
            check = QCheckBox(f"{p.index:02} {p.name}")
            self.input_checks[p.index] = check
            grid.addWidget(check, p.index // 2, p.index % 2)
            check.toggled.connect(self._plan_changed)
        form.addRow("Monitor switches", inputs)
        self.lamp_checks = {}
        lamps = QWidget()
        grid = QGridLayout(lamps)
        grid.setContentsMargins(0, 0, 0, 0)
        for p in sorted(self.hardware.outputs, key=lambda x: x.index):
            check = QCheckBox(f"{p.index:02} {p.name}")
            self.lamp_checks[p.index] = check
            grid.addWidget(check, p.index // 2, p.index % 2)
            check.toggled.connect(self._plan_changed)
        form.addRow("Connected lamps", lamps)
        setup_layout.addWidget(self.setup_group)
        hint = QLabel(
            "Wire chains nearest the Pico first: IC1 → IC2 and U2 → U3 → U4. Keep unused 165 inputs at a defined HIGH level with pull-ups. Disconnect USB/power before rewiring."
        )
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        setup_layout.addWidget(hint)
        self.records = QPlainTextEdit()
        self.records.setReadOnly(True)
        self.records.setMaximumHeight(140)
        self.records.setPlaceholderText("Pico-only setup: no device records")
        actions = QHBoxLayout()
        self.connect_test = button("Connect existing setup", lambda: self.connect_workbench(False))
        self.upload_test = button("Upload selected setup…", lambda: self.connect_workbench(True))
        actions.addWidget(self.connect_test)
        actions.addWidget(self.upload_test)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(setup)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(scroll, 1)
        left_layout.addWidget(QLabel("Proposed firmware device records"))
        left_layout.addWidget(self.records)
        left_layout.addLayout(actions)
        split.addWidget(left)
        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        detail_split = QSplitter(Qt.Orientation.Vertical)
        detail_layout.addWidget(detail_split)
        self.devices = QTableWidget(0, 4)
        self.devices.setMinimumHeight(180)
        self.devices.setHorizontalHeaderLabels(["Device", "Live state", "Events", "Result"])
        self.devices.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.devices.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.devices.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.devices.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.devices.itemSelectionChanged.connect(self._show_device)
        detail_split.addWidget(self.devices)
        tools = QWidget()
        tools_layout = QVBoxLayout(tools)
        tools_layout.setContentsMargins(0, 0, 0, 0)
        self.wiring = QLabel("Select a device to see its connector and pin path.")
        self.wiring.setWordWrap(True)
        tools_layout.addWidget(self.wiring)
        self.expected = QLabel("")
        self.expected.setWordWrap(True)
        self.expected.setObjectName("muted")
        tools_layout.addWidget(self.expected)
        test_actions = QHBoxLayout()
        self.pulse_duration = QDoubleSpinBox()
        self.pulse_duration.setRange(0.1, 5.0)
        self.pulse_duration.setSingleStep(0.1)
        self.pulse_duration.setValue(0.5)
        self.pulse_duration.setSuffix(" s")
        self.test_device = button("Pulse selected lamp", self.test_selected)
        self.reset = button("Reset counts", self.reset_selected)
        self.off = button("All outputs off", lambda: self.act("stop_outputs", True))
        test_actions.addWidget(self.test_device)
        test_actions.addWidget(self.pulse_duration)
        test_actions.addWidget(self.reset)
        test_actions.addWidget(self.off)
        tools_layout.addLayout(test_actions)
        self.lcd_preview = QLabel("\n".join([" " * 20] * 4))
        self.lcd_preview.setObjectName("lcd")
        self.lcd_preview.setFont(QFont("Menlo", 14))
        tools_layout.addWidget(self.lcd_preview)
        self.lcd_text = QLineEdit()
        self.lcd_text.setMaxLength(80)
        self.lcd_text.setPlaceholderText("Optional LCD text; blank sends the four-row test pattern")
        tools_layout.addWidget(self.lcd_text)
        self.notes = QPlainTextEdit()
        self.notes.setMaximumHeight(60)
        self.notes.setPlaceholderText(
            "Observations for the selected device (saved with its result)"
        )
        tools_layout.addWidget(self.notes)
        result_actions = QHBoxLayout()
        self.pass_button = button("Mark passed", lambda: self.mark_selected("passed"))
        self.fail_button = button("Mark failed", lambda: self.mark_selected("failed"))
        self.untest_button = button("Clear result", lambda: self.mark_selected("untested"))
        for w in (self.pass_button, self.fail_button, self.untest_button):
            result_actions.addWidget(w)
        tools_layout.addLayout(result_actions)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(75)
        tools_layout.addWidget(self.log)
        tools_layout.addStretch()
        tool_scroll = QScrollArea()
        tool_scroll.setWidgetResizable(True)
        tool_scroll.setWidget(tools)
        detail_split.addWidget(tool_scroll)
        detail_split.setSizes([240, 400])
        split.addWidget(detail)
        split.setSizes([440, 700])
        outer.addWidget(split, 1)
        self.input_chips.currentIndexChanged.connect(self._plan_changed)
        self.output_chips.currentIndexChanged.connect(self._plan_changed)
        self.lcd_installed.toggled.connect(self._plan_changed)
        self.address.currentIndexChanged.connect(self._plan_changed)
        QTimer.singleShot(0, self._restore_setup)
        return container

    def _bridge_tab(self, initial_mode: str | None) -> QWidget:
        result = QWidget()
        layout = QVBoxLayout(result)
        controls = QHBoxLayout()
        self.bridge_mode = QComboBox()
        for name, key in (
            ("Offline demo", "demo"),
            ("Observe simulator", "observe"),
            ("Commission aircraft", "commission"),
            ("Normal operation", "run"),
        ):
            self.bridge_mode.addItem(name, key)
        if initial_mode:
            self.bridge_mode.setCurrentIndex(max(0, self.bridge_mode.findData(initial_mode)))
        controls.addWidget(self.bridge_mode)
        self.open_bridge = button("Open bridge", self.connect_bridge)
        self.start_bridge = button("Start physical dispatch", lambda: self.act("start"))
        self.stop_bridge = button("Stop / clear", lambda: self.act("stop"))
        for w in (self.open_bridge, self.start_bridge, self.stop_bridge):
            controls.addWidget(w)
        layout.addLayout(controls)
        self.bridge_summary = QLabel(
            "Demo runs without hardware. Other modes require the full panel configuration."
        )
        self.bridge_summary.setWordWrap(True)
        layout.addWidget(self.bridge_summary)
        self.bridge_lcd = QLabel("\n".join([" " * 20] * 4))
        self.bridge_lcd.setObjectName("lcd")
        self.bridge_lcd.setFont(QFont("Menlo", 22))
        self.bridge_lcd.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.bridge_lcd)
        self.bridge_lamps = QLabel("")
        self.bridge_lamps.setWordWrap(True)
        layout.addWidget(self.bridge_lamps)
        self.telemetry = QTableWidget(0, 3)
        self.telemetry.setHorizontalHeaderLabels(["Signal", "Value", "Validity"])
        self.telemetry.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.telemetry.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.telemetry, 1)
        self.bridge_log = QPlainTextEdit()
        self.bridge_log.setReadOnly(True)
        self.bridge_log.setMaximumHeight(150)
        layout.addWidget(self.bridge_log)
        return result

    def refresh_boards(self):
        previous = self.board_select.currentData()
        self.board_select.clear()
        self.board_select.addItem("Select a Pico 2…", None)
        for item in list_devices():
            if item["mobiflight_pico2"]:
                self.board_select.addItem(
                    f"{item['port']} · {item['serial_number'] or 'no USB serial'}", item["port"]
                )
        selected = previous or self.settings.port
        if selected and self.board_select.findData(selected) < 0:
            self.board_select.addItem(selected, selected)
        if selected:
            self.board_select.setCurrentIndex(self.board_select.findData(selected))
        elif self.board_select.count() == 2:
            self.board_select.setCurrentIndex(1)
        self._enable_controls()

    def selected_settings(self, demo: bool = False) -> Settings:
        data = self.settings.model_dump()
        port = self.board_select.currentData()
        if port:
            data["port"] = port
        elif not self.settings.serial_number and not demo:
            raise ValueError(
                "Select a Pico 2 first. Flash stock MobiFlight 3.1.4, connect USB, then Refresh USB."
            )
        return Settings.model_validate(data)

    def plan(self) -> BenchPlan:
        return BenchPlan(
            encoders=frozenset(n for n, c in self.encoder_checks.items() if c.isChecked()),
            input_chips=self.input_chips.currentIndex(),
            output_chips=self.output_chips.currentIndex(),
            inputs=frozenset(
                i
                for i, c in self.input_checks.items()
                if c.isChecked() and i < self.input_chips.currentIndex() * 8
            ),
            lamps=frozenset(
                i
                for i, c in self.lamp_checks.items()
                if c.isChecked() and i < self.output_chips.currentIndex() * 8
            ),
            lcd=self.lcd_installed.isChecked(),
            lcd_address=self.address.currentData(),
        )

    def preset(self, kind: str):
        if self.busy or self.status.get("connected"):
            return
        controls = [
            self.input_chips,
            self.output_chips,
            self.lcd_installed,
            self.address,
            *self.encoder_checks.values(),
            *self.input_checks.values(),
            *self.lamp_checks.values(),
        ]
        for control in controls:
            control.blockSignals(True)
        full = kind == "full"
        self.input_chips.setCurrentIndex(2 if full else 1 if kind == "button" else 0)
        self.output_chips.setCurrentIndex(3 if full else 0)
        for check in self.encoder_checks.values():
            check.setChecked(full)
        for i, check in self.input_checks.items():
            check.setChecked(full or kind == "button" and i == 0)
        for i, check in self.lamp_checks.items():
            check.setChecked(
                full and not next(o for o in self.hardware.outputs if o.index == i).reserved
            )
        self.lcd_installed.setChecked(full)
        self.address.setCurrentIndex(self.address.findData(self.hardware.lcd.address))
        for control in controls:
            control.blockSignals(False)
        self._plan_changed()

    def _restore_setup(self):
        self.preset("button")
        path = Path(".ap-panel/breadboard-setup.json")
        if not path.is_file():
            return
        try:
            saved = json.loads(path.read_text())
            if saved.get("schema_version") != 1 or saved.get(
                "hardware_hash"
            ) != hardware_fingerprint(self.hardware):
                raise ValueError("Pin map changed; select the currently installed devices again")
            plan = BenchPlan.from_dict(saved["plan"], self.hardware)
            self.input_chips.setCurrentIndex(plan.input_chips)
            self.output_chips.setCurrentIndex(plan.output_chips)
            for name, check in self.encoder_checks.items():
                check.setChecked(name in plan.encoders)
            for index, check in self.input_checks.items():
                check.setChecked(index in plan.inputs)
            for index, check in self.lamp_checks.items():
                check.setChecked(index in plan.lamps)
            self.lcd_installed.setChecked(plan.lcd)
            self.address.setCurrentIndex(self.address.findData(plan.lcd_address))
            self._plan_changed()
        except (KeyError, TypeError, ValueError, OSError) as exc:
            self.message.setText(f"Saved setup could not be restored: {exc}")

    def _save_setup(self):
        path = Path(".ap-panel/breadboard-setup.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "hardware_hash": hardware_fingerprint(self.hardware),
                    "plan": self.plan().to_dict(),
                },
                indent=2,
            )
            + "\n"
        )
        temporary.replace(path)

    def _plan_changed(self, *_):
        for i, check in self.input_checks.items():
            check.setEnabled(i < self.input_chips.currentIndex() * 8)
        for i, check in self.lamp_checks.items():
            check.setEnabled(i < self.output_chips.currentIndex() * 8)
        self.address.setEnabled(self.lcd_installed.isChecked())
        plan = self.plan()
        self.lcd_preview.setVisible(plan.lcd)
        self.lcd_text.setVisible(plan.lcd)
        self.records.setPlainText("\n".join(plan.records(self.hardware)))
        if self.status.get("mode") != "workbench" or not self.status.get("connected"):
            self._fill_devices(plan.devices(self.hardware), {}, {}, "")

    def connect_workbench(self, provision: bool):
        try:
            plan, settings = self.plan(), self.selected_settings()
            if provision:
                records = (
                    "\n".join(plan.records(self.hardware)) or "(Pico only — no configured devices)"
                )
                answer = QMessageBox.question(
                    self,
                    "Upload breadboard setup",
                    "This replaces the board's saved device configuration. "
                    "A recovery backup is saved under .ap-panel before any change.\n\n"
                    + f"Target: {settings.port or settings.serial_number}\n\n"
                    + records
                    + "\n\nUpload this setup?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
            self.act("workbench", plan, settings, provision)
        except (ValueError, RuntimeError) as exc:
            self.message.setText(str(exc))

    def connect_bridge(self):
        try:
            mode = self.bridge_mode.currentData()
            self.act("bridge", mode, self.selected_settings(demo=mode == "demo"))
        except ValueError as exc:
            self.message.setText(str(exc))

    def act(self, name: str, *args):
        if self.busy:
            return
        self.busy = True
        self.message.setText("Working…")
        self._enable_controls()
        self.engine.submit(name, *args)

    @Slot(str, str)
    def completed(self, name: str, error: str):
        self.busy = False
        if name == "workbench" and not error:
            try:
                self._save_setup()
            except OSError as exc:
                error = f"Connected, but setup could not be saved: {exc}"
        self.message.setText(error or "Done")
        self._enable_controls()

    @Slot(dict)
    def update_status(self, status: dict):
        self.status = status
        bench = status.get("mode") == "workbench"
        if bench:
            identity = status.get("identity") or {}
            self.connection.setText(
                (
                    f"Connected · {identity.get('serial', '')} · MobiFlight {identity.get('firmware', '')} · breadboard tests"
                    if status.get("connected")
                    else "Breadboard disconnected"
                )
                + (f" — {status['error']}" if status.get("error") else "")
            )
            self._fill_devices(
                status["devices"], status["samples"], status["results"], status["config_hash"]
            )
            self.lcd_preview.setText("\n".join(status["panel"]["rows"]))
            self.log.setPlainText(self._event_text(status))
            if status.get("backup_path") and status.get("error"):
                self.message.setText(
                    f"{status['error']} · recovery backup: {status['backup_path']}"
                )
        elif status.get("mode") != "idle":
            self.connection.setText(
                f"Simulator bridge · {status.get('mode')} · {status.get('state')}"
            )
            self.bridge_lcd.setText("\n".join(status["panel"]["rows"]))
            self.bridge_lamps.setText(
                "   ".join(
                    f"{'●' if lamp['on'] else '○'} {lamp['name']}"
                    for lamp in status["panel"]["indicators"]
                    if lamp["index"] < 19
                )
            )
            profile = status.get("profile") or {}
            self.bridge_summary.setText(
                f"{profile.get('name', 'No compatible aircraft profile')} · "
                f"hardware checked: {status['commissioning']['hardware_verified']} · "
                f"aircraft checked: {status['commissioning']['aircraft_verified']}"
                + "".join(f"\n{note}" for note in profile.get("control_notes", []))
                + (f"\n{status['error']}" if status.get("error") else "")
            )
            telemetry = status["telemetry"]
            self.telemetry.setRowCount(len(telemetry))
            for row, (key, value) in enumerate(sorted(telemetry.items())):
                for col, text in enumerate(
                    (key, str(value["value"]), "Current" if value["valid"] else "Invalid")
                ):
                    self.telemetry.setItem(row, col, QTableWidgetItem(text))
            self.bridge_log.setPlainText(self._event_text(status))
        else:
            self.connection.setText("Disconnected · select the installed parts and connect")
            self._fill_devices(self.plan().devices(self.hardware), {}, {}, "")
            self.lcd_preview.setText("\n".join([" " * 20] * 4))
        self._enable_controls()

    @staticmethod
    def _event_text(status: dict) -> str:
        return "\n".join(
            f"{event['kind']}: {event['message']}" for event in status.get("events", [])[-30:]
        )

    def _fill_devices(self, devices: list, samples: dict, results: dict, config_hash: str):
        selected = self.selected_device_id()
        signature = tuple(d["id"] for d in devices)
        if signature != self._display_signature:
            self.devices.setRowCount(len(devices))
            self._row_ids = list(signature)
            self._display_signature = signature
        self._device_details = {d["id"]: d for d in devices}
        self.devices.blockSignals(True)
        for row, device in enumerate(devices):
            key = device["id"]
            sample = samples.get(key, {})
            if device["kind"] == "input":
                state = (
                    ("LOW · closed" if sample["pressed"] else "HIGH · open")
                    if self.status.get("connected") and "pressed" in sample
                    else "Not connected"
                )
                events = f"↓ {sample.get('presses', 0)} / ↑ {sample.get('releases', 0)} · raw {sample.get('raw_events', 0)}"
            elif device["kind"] == "encoder":
                state = f"{sample.get('count', 0):+d} detent events"
                events = f"CW {sample.get('cw', 0)} / CCW {sample.get('ccw', 0)}"
            else:
                if not self.status.get("connected"):
                    state = "Not connected"
                elif device["kind"] == "lamp":
                    index = int(key.split(":")[1])
                    state = (
                        "ON · test pulse"
                        if self.status.get("panel", {}).get("lamps", 0) & (1 << index)
                        else "OFF"
                    )
                else:
                    state = "Pattern sent" if sample.get("writes") else "Ready"
                events = str(sample.get("pulses", sample.get("writes", 0)))
            record = results.get(key, {})
            result = record.get("result", "untested")
            if record and record.get("config_hash") != config_hash:
                result += " · earlier setup"
            for col, text in enumerate((device["name"], state, events, result)):
                item = self.devices.item(row, col)
                if item is None:
                    item = QTableWidgetItem()
                    self.devices.setItem(row, col, item)
                item.setText(text)
                if col == 3:
                    item.setForeground(
                        QColor(
                            "#85c99a"
                            if record.get("result") == "passed"
                            else "#ee9b8b"
                            if record.get("result") == "failed"
                            else "#aab6bd"
                        )
                    )
        self.devices.blockSignals(False)
        if selected in self._row_ids and self.devices.currentRow() < 0:
            self.devices.selectRow(self._row_ids.index(selected))
        elif self._row_ids and self.devices.currentRow() < 0:
            self.devices.selectRow(0)
        self._show_device()

    def selected_device_id(self) -> str | None:
        if not hasattr(self, "devices"):
            return None
        row = self.devices.currentRow()
        return self._row_ids[row] if 0 <= row < len(self._row_ids) else None

    def _show_device(self):
        key = self.selected_device_id()
        detail = getattr(self, "_device_details", {}).get(key, {})
        self.wiring.setText(
            detail.get("wiring", "Select a device to see its connector and pin path.")
        )
        self.expected.setText(detail.get("expected", ""))
        if key != self._notes_device:
            self._notes_device = key
            record = self.status.get("results", {}).get(key, {})
            self.notes.setPlainText(record.get("note", ""))
        if hasattr(self, "test_device"):
            self.test_device.setText(
                "Send LCD pattern" if detail.get("kind") == "lcd" else "Pulse selected lamp"
            )
            output = detail.get("kind") in {"lamp", "lcd"}
            self.test_device.setVisible(output)
            self.pulse_duration.setVisible(detail.get("kind") == "lamp")
        self._enable_controls()

    def test_selected(self):
        key = self.selected_device_id()
        if key and key.startswith("lamp:"):
            self.act("pulse_lamp", int(key.split(":")[1]), self.pulse_duration.value())
        elif key == "lcd":
            self.act("test_lcd", self.lcd_text.text() or None)

    def reset_selected(self):
        if key := self.selected_device_id():
            self.act("reset_counts", key)

    def mark_selected(self, result: str):
        if key := self.selected_device_id():
            self.act("mark_result", key, result, self.notes.toPlainText())

    def _enable_controls(self):
        if not hasattr(self, "setup_group") or not hasattr(self, "open_bridge"):
            return
        connected = self.status.get("mode") == "workbench" and self.status.get("connected", False)
        bridge = self.status.get("mode") not in {None, "workbench", "idle"}
        self.setup_group.setEnabled(not self.busy and not connected)
        self.board_select.setEnabled(not self.busy and not connected and not bridge)
        self.refresh.setEnabled(not self.busy and not connected and not bridge)
        self.connect_test.setEnabled(not self.busy and not connected)
        self.upload_test.setEnabled(not self.busy and not connected)
        self.disconnect.setEnabled(not self.busy and self.status.get("mode") != "idle")
        key = self.selected_device_id()
        can_test = bool(connected and not self.busy and key)
        self.test_device.setEnabled(can_test and (key == "lcd" or key.startswith("lamp:")))
        for control in (
            self.reset,
            self.pass_button,
            self.fail_button,
            self.untest_button,
            self.notes,
        ):
            control.setEnabled(can_test)
        self.off.setEnabled(bool(connected and not self.busy))
        self.lcd_text.setEnabled(
            bool(connected and not self.busy and self.lcd_installed.isChecked())
        )
        self.open_bridge.setEnabled(not self.busy)
        self.bridge_mode.setEnabled(not self.busy)
        qualified = self.status.get("commissioning", {})
        dispatch_qualified = (
            self.status.get("mode") == "commission"
            or qualified.get("hardware_verified")
            and qualified.get("aircraft_verified")
        )
        self.start_bridge.setEnabled(
            bool(
                bridge
                and self.status.get("ready")
                and dispatch_qualified
                and not self.busy
                and self.status.get("mode") in {"run", "commission"}
                and not self.status.get("running")
            )
        )
        self.stop_bridge.setEnabled(bool(bridge and not self.busy))

    def closeEvent(self, event):
        if self._can_close:
            event.accept()
            return
        event.ignore()
        if self._close_future is None:
            self.centralWidget().setEnabled(False)
            self.message.setText("Clearing outputs and closing USB…")
            self._close_future = self.engine.shutdown()
            self._close_timer.start(50)

    def _check_close(self):
        if self._close_future and self._close_future.done():
            self._close_timer.stop()
            try:
                self._close_future.result()
            except Exception as exc:
                LOG.error("Hardware shutdown failed: %s", exc)
            self.engine.join()
            self._can_close = True
            self.close()


STYLE = """
QWidget { font-family: 'Helvetica Neue'; font-size: 13px; color: #e5ecef; }
QMainWindow, QTabWidget::pane { background: #131b20; }
QGroupBox { border: 1px solid #3b4b55; border-radius: 7px; margin-top: 12px; padding-top: 12px; }
QGroupBox::title { subcontrol-origin: margin; left: 12px; }
QLabel#heading { font-size: 24px; font-weight: 650; padding-bottom: 4px; color: #b9d6bd; }
QLabel#muted { color: #a7b6bd; }
QLabel#message { color: #e5c98d; min-height: 22px; }
QLabel#lcd { font-family: 'Menlo'; font-size: 16px; background: #c3d3a7; color: #263f29; border: 6px solid #0d1418; border-radius: 7px; padding: 16px; }
QPushButton { background: #2a3b45; border: 1px solid #50636e; border-radius: 5px; padding: 8px 10px; }
QPushButton:hover { background: #3a505d; }
QPushButton:disabled { color: #73838d; border-color: #34414a; }
QComboBox, QLineEdit, QPlainTextEdit, QDoubleSpinBox { background: #1d2a32; border: 1px solid #415560; border-radius: 4px; padding: 5px; }
QTableWidget { background: #19252c; alternate-background-color: #22323a; gridline-color: #334750; border: 1px solid #415560; }
QHeaderView::section { background: #283b45; color: #c4d2da; padding: 7px; border: 0px; }
QTabBar::tab { background: #253741; padding: 10px 22px; }
QTabBar::tab:selected { background: #3c5758; color: #d8eddb; }
QScrollArea { border: none; }
"""


def prepare_qt_plugins() -> None:
    """Qt ignores UF_HIDDEN plugins on macOS; repair visibility in this install only."""
    if sys.platform != "darwin" or not hasattr(os, "chflags"):
        return
    import PySide6

    package = Path(PySide6.__file__).resolve().parent
    plugins = Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath)).resolve()
    if not plugins.is_relative_to(package):
        return  # Never change a separate system/user Qt installation.
    for path in (plugins, *plugins.rglob("*")):
        if path.is_dir() or path.suffix == ".dylib":
            flags = path.stat().st_flags
            if flags & stat.UF_HIDDEN:
                try:
                    os.chflags(path, flags & ~stat.UF_HIDDEN)
                except OSError as exc:
                    raise RuntimeError(
                        "Qt's bundled plugins are hidden and could not be made visible; reinstall the project in a writable virtual environment"
                    ) from exc


def create_application() -> QApplication:
    prepare_qt_plugins()
    app = QApplication.instance() or QApplication(["ap-panel"])
    app.setApplicationName("AP Panel")
    app.setOrganizationName("ap-panel")
    app.setStyle("Fusion")
    palette = QPalette()
    for role, color in (
        (QPalette.ColorRole.Window, "#131b20"),
        (QPalette.ColorRole.WindowText, "#e5ecef"),
        (QPalette.ColorRole.Base, "#19252c"),
        (QPalette.ColorRole.AlternateBase, "#22323a"),
        (QPalette.ColorRole.Text, "#e5ecef"),
        (QPalette.ColorRole.Button, "#2a3b45"),
        (QPalette.ColorRole.ButtonText, "#e5ecef"),
        (QPalette.ColorRole.Highlight, "#3c6156"),
        (QPalette.ColorRole.HighlightedText, "#ffffff"),
    ):
        palette.setColor(role, QColor(color))
    app.setPalette(palette)
    app.setStyleSheet(STYLE)
    return app


def launch(
    hardware: Hardware,
    profiles: list[Profile],
    settings: Settings,
    initial_mode: str | None = None,
    record_path: Path | None = None,
) -> int:
    app = create_application()
    engine = DesktopEngine(hardware, profiles, settings, record_path=record_path)
    window = MainWindow(engine, hardware, settings, initial_mode)
    previous = {
        sig: signal.signal(sig, lambda *_: window.close())
        for sig in (signal.SIGINT, signal.SIGTERM)
    }
    # Keep Python signal processing active while Qt owns the main thread.
    timer = QTimer()
    timer.timeout.connect(lambda: None)
    timer.start(100)
    window.show()
    if initial_mode:
        QTimer.singleShot(0, lambda: window.act("bridge", initial_mode, settings))
    try:
        return app.exec()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if not engine._closing:
            engine.shutdown().result(timeout=10)
            engine.join()
