import concurrent.futures
import os
import time

import pytest
from PySide6.QtCore import QObject, Signal

from ap_panel.config import Settings, load_hardware
from ap_panel.desktop import DesktopEngine, MainWindow, create_application
from ap_panel.profiles import load_profiles
from ap_panel.runtime import Runtime
from ap_panel.workbench import BenchPlan


@pytest.fixture(scope="module")
def application():
    previous = os.environ.get("QT_QPA_PLATFORM")
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = create_application()
    app.setQuitOnLastWindowClosed(False)
    yield app
    if previous is None:
        os.environ.pop("QT_QPA_PLATFORM", None)
    else:
        os.environ["QT_QPA_PLATFORM"] = previous


def pump(application, predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while not predicate():
        application.processEvents()
        if time.monotonic() >= deadline:
            raise AssertionError("Desktop state did not arrive")
        time.sleep(0.01)


class StubEngine(QObject):
    updated = Signal(dict)
    completed = Signal(str, str)

    def __init__(self):
        super().__init__()
        self.calls = []
        self.closed = False

    def submit(self, name, *args):
        self.calls.append((name, args))
        future = concurrent.futures.Future()
        future.set_result(None)
        self.completed.emit(name, "")
        return future

    def shutdown(self):
        self.closed = True
        future = concurrent.futures.Future()
        future.set_result(None)
        return future

    def join(self):
        pass


def window(application, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    hardware = load_hardware()
    engine = StubEngine()
    instance = MainWindow(engine, hardware, Settings(port="fake"))
    instance.show()
    pump(application, lambda: instance.plan().inputs == frozenset({0}))
    return instance, engine, hardware


def close(application, instance):
    instance.close()
    pump(application, lambda: not instance.isVisible())
    instance.deleteLater()
    application.processEvents()


def test_first_button_preset_and_full_restore_use_canonical_records(
    application, tmp_path, monkeypatch
):
    instance, engine, hardware = window(application, tmp_path, monkeypatch)
    try:
        assert instance.plan().configuration(hardware) == "12.14.15.16.1.IN:"
        assert instance.devices.rowCount() == 1
        assert "JP8" in instance.wiring.text()
        assert "GP16" in instance.wiring.text()
        assert not instance.test_device.isVisible()
        assert not instance.lcd_preview.isVisible()
        instance.preset("full")
        assert instance.plan().configuration(hardware) == hardware.raw_config
        assert (
            instance.devices.rowCount() == 42
        )  # Six encoders + sixteen inputs + nineteen lamps + LCD.
        instance.preset("pico")
        assert instance.plan().configuration(hardware) == ""
        assert instance.devices.rowCount() == 0
    finally:
        close(application, instance)
    assert engine.closed


def test_selected_lamp_pulse_and_disconnect_invalidate_live_states(
    application, tmp_path, monkeypatch
):
    instance, engine, hardware = window(application, tmp_path, monkeypatch)
    try:
        instance.output_chips.setCurrentIndex(1)
        instance.lamp_checks[0].setChecked(True)
        plan = instance.plan()
        state = {
            "mode": "workbench",
            "connected": True,
            "identity": {"serial": "SN-TEST", "firmware": "3.1.4"},
            "devices": plan.devices(hardware),
            "samples": {"input:0": {"pressed": True}},
            "results": {},
            "config_hash": "test",
            "events": [],
            "panel": {"lamps": 0, "rows": [" " * 20] * 4},
        }
        engine.updated.emit(state)
        instance.devices.selectRow(1)
        assert "input 8 / sink pin 11" in instance.wiring.text()
        assert instance.test_device.isEnabled()
        instance.test_device.click()
        assert engine.calls[-1] == ("pulse_lamp", (0, 0.5))
        instance.off.click()
        assert engine.calls[-1] == ("stop_outputs", (True,))
        state["connected"] = False
        engine.updated.emit(state)
        assert not instance.test_device.isEnabled()
        assert instance.devices.item(0, 1).text() == "Not connected"
    finally:
        close(application, instance)


def test_saved_partial_setup_restores_without_auto_connect(application, tmp_path, monkeypatch):
    instance, engine, hardware = window(application, tmp_path, monkeypatch)
    instance.preset("pico")
    instance.encoder_checks["BARO"].setChecked(True)
    instance.lcd_installed.setChecked(True)
    instance.address.setCurrentIndex(1)
    instance._save_setup()
    close(application, instance)
    second = MainWindow(engine, hardware, Settings(port="fake"))
    second.show()
    try:
        pump(application, lambda: second.plan().lcd_address == 63)
        assert second.plan().encoders == frozenset({"BARO"})
        assert second.plan().lcd
        assert not engine.calls
    finally:
        close(application, second)


def test_real_worker_demo_shuts_down_and_partial_mode_has_no_web_server(
    application, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    hardware, settings = load_hardware(), Settings()
    engine = DesktopEngine(hardware, load_profiles(), settings, initial_mode="demo")
    instance = MainWindow(engine, hardware, settings, initial_mode="demo")
    instance.show()
    try:
        pump(application, lambda: instance.status.get("mode") == "demo")
        assert instance.tabs.currentIndex() == 1
        assert "HDG 274" in instance.bridge_lcd.text()
        assert not instance.start_bridge.isEnabled()
        assert not hasattr(engine, "runner")
        engine.submit("disconnect").result(timeout=3)
        pump(application, lambda: instance.status.get("mode") == "idle")
    finally:
        close(application, instance)
    assert not engine._thread.is_alive()


def test_plan_serialization_round_trip_and_rejects_unknown_fields():
    hardware = load_hardware()
    plan = BenchPlan(encoders=frozenset({"HDG"}), output_chips=2, lamps=frozenset({8}), lcd=True)
    assert BenchPlan.from_dict(plan.to_dict(), hardware) == plan
    with pytest.raises(ValueError):
        BenchPlan.from_dict({**plan.to_dict(), "extra": True}, hardware)


def test_baron_control_notes_are_visible_in_native_bridge(application, tmp_path, monkeypatch):
    instance, engine, hardware = window(application, tmp_path, monkeypatch)
    runtime = Runtime(hardware, load_profiles(), Settings(), mode="observe")
    runtime.profile = next(p for p in runtime.profiles if p.id == "baron-b58")
    try:
        engine.updated.emit(runtime.status())
        assert "VS encoder controls the native pitch" in instance.bridge_summary.text()
        assert "VS button and VS push are unavailable" in instance.bridge_summary.text()
    finally:
        close(application, instance)
