import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from test_board import FakeSerial, reply

import ap_panel.board as board_module
from ap_panel.board import BoardClient, BoardIdentity
from ap_panel.config import Settings, load_hardware
from ap_panel.models import PanelFrame
from ap_panel.protocol import ProtocolError, lamp_commands
from ap_panel.workbench import BenchPlan, Workbench


@pytest.fixture
def hardware():
    return load_hardware()


@pytest.mark.parametrize("chips", [1, 2, 3])
def test_output_masks_match_installed_chain_length(chips):
    frames = lamp_commands(1 << (8 * chips - 1), chips)
    expected_off = [255] * chips
    expected_off[0] = 127
    expected_on = [0] * chips
    expected_on[0] = 128
    assert frames == (
        f"27,0,{chips},0,{','.join(map(str, expected_off))};".encode(),
        f"27,0,{chips},1,{','.join(map(str, expected_on))};".encode(),
    )
    with pytest.raises(ProtocolError):
        lamp_commands(1 << (chips * 8), chips)


def test_partial_records_and_wiring_are_generated_from_pinmap(hardware):
    plan = BenchPlan(
        encoders=frozenset({"HDG"}),
        input_chips=1,
        output_chips=1,
        inputs=frozenset({0}),
        lamps=frozenset({0}),
        lcd=True,
    )
    assert plan.records(hardware) == [
        "8.0.1.0.HDG:",
        "12.14.15.16.1.IN:",
        "10.19.18.17.1.OUT:",
        "7.39.20.4.LCD:",
    ]
    devices = {d["id"]: d for d in plan.devices(hardware)}
    assert "JP8" in devices["input:0"]["wiring"]
    assert "input 8 / sink pin 11" in devices["lamp:0"]["wiring"]
    assert BenchPlan().configuration(hardware) == ""
    full = BenchPlan(
        encoders=frozenset(e.name for e in hardware.encoders),
        input_chips=2,
        output_chips=3,
        lcd=True,
    )
    assert full.configuration(hardware) == hardware.raw_config


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(input_chips=3),
        dict(output_chips=4),
        dict(inputs=frozenset({0})),
        dict(output_chips=1, lamps=frozenset({8})),
        dict(encoders=frozenset({"UNKNOWN"})),
        dict(lcd_address=40),
    ],
)
def test_invalid_partial_plan_is_rejected(hardware, kwargs):
    with pytest.raises(ValueError):
        BenchPlan(**kwargs).configuration(hardware)


@pytest.fixture
def partial_serial(monkeypatch):
    monkeypatch.setattr(board_module, "STARTUP_DELAY", 0)
    monkeypatch.setattr(board_module, "READ_TIMEOUT", 0.005)
    monkeypatch.setattr(board_module, "TRANSACTION_TIMEOUT", 0.1)

    def install(config):
        def snapshot(fake, message):
            if message.command == 23:
                fake.inject(b"".join(reply(29, "IN", i, 1) for i in range(8)) + reply(34))
                return True
            return False

        fake = FakeSerial(config=config, callback=snapshot)
        monkeypatch.setattr(board_module.serial, "Serial", fake.open)
        return fake

    return install


async def test_one_input_ignores_unconnected_slots_and_never_writes_uninstalled_outputs(
    partial_serial,
):
    config = "12.14.15.16.1.IN:"
    fake = partial_serial(config)
    client = BoardClient(config, port="fake", allow_partial=True, observed_inputs=frozenset({0}))
    try:
        await client.connect()
        assert await client.snapshot() == {0: False}
        await client.clear()
        assert not any(m.command in (25, 27) for m in fake.messages)
        fake.inject(reply(29, "IN", 7, 0) + reply(29, "IN", 0, 0))
        event = await asyncio.wait_for(client.read_event(), 0.2)
        assert event.index == 0 and event.value == 0
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(client.read_event(), 0.02)
    finally:
        await client.close()


async def test_one_output_chip_uses_one_mask_byte_and_no_lcd(partial_serial):
    config = "10.19.18.17.1.OUT:"
    fake = partial_serial(config)
    client = BoardClient(config, port="fake", allow_partial=True)
    try:
        await client.connect()
        assert await client.snapshot() == {}
        await client.write_frame(PanelFrame(128, PanelFrame.message().rows))
        assert fake.writes[-2:] == [b"27,0,1,0,127;", b"27,0,1,1,128;"]
        assert not any(m.command in (23, 25) for m in fake.messages)
    finally:
        await client.close()


async def test_pico_only_provision_has_backup_and_no_device_writes(partial_serial, tmp_path):
    fake = partial_serial("8.0.1.0.HDG:")
    client = BoardClient("", port="fake", allow_partial=True)
    try:
        report = await client.provision(tmp_path / "backup.json")
        assert report["verified"] and report["config"] == ""
        await client.clear()
        assert await client.snapshot() == {}
        assert not any(m.command in (11, 23, 25, 27) for m in fake.messages)
        assert json.loads((tmp_path / "backup.json").read_text())["config"] == "8.0.1.0.HDG:"
    finally:
        await client.close()


@pytest.mark.parametrize(
    "config",
    [
        "10.19.18.17.4.OUT:",
        "12.14.15.16.3.IN:",
        "7.39.16.2.LCD:",
        "8.0.1.0.HDG:8.0.1.0.HDG:",
        "8.0.1.0.HDG:12.0.15.16.1.IN:",
    ],
)
def test_partial_transport_still_rejects_unsafe_config(config):
    with pytest.raises(RuntimeError):
        BoardClient(config, allow_partial=True)


class TestBoard:
    __test__ = False

    def __init__(self, **kwargs):
        self.options = kwargs
        self.connected = False
        self.identity = BoardIdentity("MobiFlight RaspiPico2", "Test", "SN-TEST", "3.1.4", "1")
        self.events = asyncio.Queue()
        self.frames = []
        self.clear_calls = 0
        self.fail_heartbeat = False
        self.write_gate = None
        self.write_started = asyncio.Queue()

    async def connect(self):
        self.connected = True
        return self.identity

    async def snapshot(self):
        return {i: False for i in self.options["observed_inputs"]}

    async def clear(self, message=""):
        self.clear_calls += 1
        self.frames.append(PanelFrame.message(message))

    async def read_event(self):
        return await self.events.get()

    async def heartbeat(self):
        if self.fail_heartbeat:
            raise RuntimeError("USB unplugged")

    async def write_frame(self, frame, **kwargs):
        self.write_started.put_nowait(frame)
        if self.write_gate:
            await self.write_gate.wait()
        self.frames.append(frame)

    async def close(self):
        self.connected = False


async def session(hardware, tmp_path, plan):
    wb = Workbench(
        hardware,
        Settings(port="fake"),
        plan,
        board_factory=TestBoard,
        progress_path=tmp_path / "progress.json",
    )
    await wb.connect()
    return wb


def event(kind, name, index, value):
    return SimpleNamespace(
        kind=kind, name=name, index=index, value=value, timestamp=time.monotonic()
    )


async def test_input_cycles_fast_encoder_events_and_saved_results(hardware, tmp_path):
    plan = BenchPlan(encoders=frozenset({"HDG"}), input_chips=1, inputs=frozenset({0}))
    wb = await session(hardware, tmp_path, plan)
    try:
        with pytest.raises(ValueError, match="Operate and release"):
            wb.mark_result("input:0", "passed")
        wb.board.events.put_nowait(event("button", "IN", 0, 0))
        await asyncio.sleep(0.05)
        wb.board.events.put_nowait(event("button", "IN", 0, 1))
        wb.board.events.put_nowait(event("encoder", "HDG", None, 3))
        wb.board.events.put_nowait(event("encoder", "HDG", None, 1))
        await asyncio.sleep(0.05)
        assert wb.samples["input:0"]["presses"] == 1
        assert wb.samples["input:0"]["releases"] == 1
        assert wb.samples["encoder:HDG"]["cw"] == 1
        assert wb.samples["encoder:HDG"]["ccw"] == 1
        assert wb.samples["encoder:HDG"]["count"] == 0
        wb.mark_result("input:0", "passed", "AP correct on JP8")
        assert not hardware.bench_verified  # Individual checks never certify the aircraft/panel.
    finally:
        await wb.close()
    fresh = await session(hardware, tmp_path, plan)
    try:
        assert fresh.results["input:0"]["note"] == "AP correct on JP8"
        assert fresh.samples["input:0"]["presses"] == 0
    finally:
        await fresh.close()


async def test_only_installed_lamps_can_pulse_and_expiry_clears(hardware, tmp_path):
    wb = await session(hardware, tmp_path, BenchPlan(output_chips=1, lamps=frozenset({0})))
    board = wb.board
    try:
        with pytest.raises(ValueError, match="installed"):
            await wb.pulse_lamp(1)
        await wb.pulse_lamp(0, 0.1)
        assert wb.frame.lamps == 1
        wb.mark_result("lamp:0", "passed", "Only AP illuminated")
        await asyncio.sleep(0.13)
        assert wb.frame.lamps == 0
        await wb.pulse_lamp(0, 5)
    finally:
        await wb.close()
    assert board.frames[-1].lamps == 0 and not board.connected


async def test_lcd_only_rejects_unsafe_text_without_losing_connection(hardware, tmp_path):
    wb = await session(hardware, tmp_path, BenchPlan(lcd=True))
    try:
        await wb.test_lcd()
        assert len(wb.frame.text) == 80 and wb.frame.rows[3].startswith("ROW 4")
        with pytest.raises(ValueError):
            await wb.test_lcd("/" * 80)
        assert wb.connected
        await wb.test_lcd("short")
        assert wb.frame.text == "short".ljust(80)
    finally:
        await wb.close()


async def test_lcd_write_cannot_relight_expired_lamp(hardware, tmp_path):
    wb = await session(
        hardware, tmp_path, BenchPlan(output_chips=1, lamps=frozenset({0}), lcd=True)
    )
    try:
        await wb.pulse_lamp(0, 0.1)
        await asyncio.sleep(0.08)
        board = wb.board
        board.write_gate = asyncio.Event()
        await asyncio.sleep(0.04)  # Expiry now holds the output lock while sending OFF.
        lcd = asyncio.create_task(wb.test_lcd("after expiry"))
        board.write_gate.set()
        await lcd
        assert wb.frame.lamps == 0
        assert wb.frame.text.startswith("after expiry")
    finally:
        await wb.close()


async def test_corrupt_progress_is_not_overwritten_or_reported_as_saved(hardware, tmp_path):
    progress = tmp_path / "progress.json"
    progress.write_text("not JSON")
    wb = await session(hardware, tmp_path, BenchPlan(input_chips=1, inputs=frozenset({0})))
    try:
        with pytest.raises(ValueError):
            wb.mark_result("input:0", "failed", "No response")
        assert not wb.results
        assert progress.read_text() == "not JSON"
    finally:
        await wb.close()


async def test_partial_recording_replays_without_simulator_or_full_input_chain(hardware, tmp_path):
    from ap_panel.replay import replay

    path = tmp_path / "partial.jsonl"
    plan = BenchPlan(encoders=frozenset({"HDG"}), input_chips=1, inputs=frozenset({0}), lcd=True)
    wb = Workbench(
        hardware,
        Settings(port="fake"),
        plan,
        board_factory=TestBoard,
        progress_path=tmp_path / "progress.json",
        record_path=path,
    )
    await wb.connect()
    try:
        wb.board.events.put_nowait(event("encoder", "HDG", None, 2))
        await asyncio.sleep(0.03)
        await wb.test_lcd()
    finally:
        await wb.close()
    result = replay(path)
    assert result["logical_inputs"] == 1
    assert result["input_states"] == {"AP": False}
    assert result["transport_actions"] == 0
    assert result["recorded_panel"]["rows"] == (" " * 20,) * 4
