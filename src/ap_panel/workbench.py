"""Progressive breadboard diagnostics with no simulator transport or flight actions."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .board import BoardClient
from .config import Hardware, Settings
from .models import PanelFrame
from .protocol import lcd_command

LOG = logging.getLogger(__name__)


def hardware_fingerprint(hardware: Hardware) -> str:
    return hashlib.sha256(
        json.dumps(hardware.model_dump(exclude={"bench_verified"}), sort_keys=True).encode()
    ).hexdigest()


@dataclass(frozen=True)
class BenchPlan:
    """Installed firmware devices and the individual connected signals to observe."""

    encoders: frozenset[str] = field(default_factory=frozenset)
    input_chips: int = 0
    output_chips: int = 0
    inputs: frozenset[int] = field(default_factory=frozenset)
    lamps: frozenset[int] = field(default_factory=frozenset)
    lcd: bool = False
    lcd_address: int = 39

    def validate(self, hardware: Hardware) -> None:
        if not all(
            isinstance(value, frozenset) for value in (self.encoders, self.inputs, self.lamps)
        ):
            raise ValueError("Device selections must be immutable sets")
        if (
            type(self.input_chips) is not int
            or self.input_chips not in (0, 1, 2)
            or type(self.output_chips) is not int
            or self.output_chips not in (0, 1, 2, 3)
        ):
            raise ValueError("Select zero to two input chips and zero to three output chips")
        if not self.encoders <= {e.name for e in hardware.encoders}:
            raise ValueError("Unknown encoder")
        if any(type(i) is not int or not 0 <= i < self.input_chips * 8 for i in self.inputs):
            raise ValueError("Monitored input is outside the installed input chain")
        if any(type(i) is not int or not 0 <= i < self.output_chips * 8 for i in self.lamps):
            raise ValueError("Lamp is outside the installed output chain")
        if type(self.lcd) is not bool or self.lcd_address not in (39, 63):
            raise ValueError("LCD address must be 0x27 or 0x3F")

    def records(self, hardware: Hardware) -> list[str]:
        self.validate(hardware)
        records = [
            f"8.{e.gpio_a}.{e.gpio_b}.{e.decoder_type}.{e.name}:"
            for e in hardware.encoders
            if e.name in self.encoders
        ]
        i, o = hardware.input_chain, hardware.output_chain
        if self.input_chips:
            records.append(f"12.{i.load}.{i.clock}.{i.data}.{self.input_chips}.IN:")
        if self.output_chips:
            records.append(f"10.{o.latch}.{o.clock}.{o.data}.{self.output_chips}.OUT:")
        if self.lcd:
            records.append(f"7.{self.lcd_address}.20.4.LCD:")
        return records

    def configuration(self, hardware: Hardware) -> str:
        return "".join(self.records(hardware))

    def to_dict(self) -> dict:
        return {
            "encoders": sorted(self.encoders),
            "input_chips": self.input_chips,
            "output_chips": self.output_chips,
            "inputs": sorted(self.inputs),
            "lamps": sorted(self.lamps),
            "lcd": self.lcd,
            "lcd_address": self.lcd_address,
        }

    @classmethod
    def from_dict(cls, data: dict, hardware: Hardware) -> "BenchPlan":
        keys = {"encoders", "input_chips", "output_chips", "inputs", "lamps", "lcd", "lcd_address"}
        if not isinstance(data, dict) or set(data) != keys:
            raise ValueError("Invalid saved breadboard setup")
        for key in ("encoders", "inputs", "lamps"):
            if not isinstance(data[key], list):
                raise ValueError("Invalid saved device selection")
        plan = cls(
            **{
                **data,
                "encoders": frozenset(data["encoders"]),
                "inputs": frozenset(data["inputs"]),
                "lamps": frozenset(data["lamps"]),
            }
        )
        plan.validate(hardware)
        return plan

    def devices(self, hardware: Hardware) -> list[dict]:
        """Labels and wiring all come from the canonical hardware map."""
        self.validate(hardware)
        devices = []
        i, o = hardware.input_chain, hardware.output_chain
        input_bus = (
            f"Load GP{i.load} (Pico pin {i.physical_load}), clock GP{i.clock} "
            f"(pin {i.physical_clock}), IC1 QH pin 9 → GP{i.data} (pin {i.physical_data}). "
            + (
                "IC1 SER pin 10 → GND."
                if self.input_chips == 1
                else "IC2 QH pin 9 → IC1 SER pin 10; IC2 SER pin 10 → GND."
            )
        )
        output_bus = (
            f"Data GP{o.data} (Pico pin {o.physical_data}) → U2 SER pin 14, "
            f"clock GP{o.clock} (pin {o.physical_clock}), latch GP{o.latch} (pin {o.physical_latch})."
        )
        for e in hardware.encoders:
            if e.name in self.encoders:
                devices.append(
                    {
                        "id": f"encoder:{e.name}",
                        "kind": "encoder",
                        "name": e.name,
                        "wiring": f"{e.connector} · A GP{e.gpio_a} (pin {e.physical_a}), "
                        f"B GP{e.gpio_b} (pin {e.physical_b}) · common GND",
                        "expected": "Turn both ways. Each decoded detent adds one event; fast events replace slow events.",
                    }
                )
        for i in sorted(hardware.inputs, key=lambda x: x.index):
            if i.index in self.inputs:
                devices.append(
                    {
                        "id": f"input:{i.index}",
                        "kind": "input",
                        "name": i.name,
                        "wiring": f"{i.connector} · {i.chip} {i.channel} (pin {i.physical_pin}) · input {i.index}\n{input_bus}",
                        "expected": "Open = HIGH / released; closed to GND = LOW / pressed. Operate and release the switch.",
                    }
                )
        for o in sorted(hardware.outputs, key=lambda x: x.index):
            if o.index in self.lamps:
                devices.append(
                    {
                        "id": f"lamp:{o.index}",
                        "kind": "lamp",
                        "name": o.name,
                        "wiring": f"{o.connector} · {o.chip} Q{o.q} (pin {o.physical_pin}) → "
                        f"{o.uln_chip} input {o.uln_input} / sink pin {o.uln_output}\n{output_bus}",
                        "expected": "Pulse this channel and confirm only this physical lamp lights. Connector pin 1 = +5 V; pin 2 = sink.",
                    }
                )
        if self.lcd:
            devices.append(
                {
                    "id": "lcd",
                    "kind": "lcd",
                    "name": "20 × 4 LCD",
                    "wiring": f"SDA GP{hardware.lcd.sda}, SCL GP{hardware.lcd.scl} · address 0x{self.lcd_address:02X}",
                    "expected": "Send the four-row pattern and verify all rows, contrast, and replacement of old text.",
                }
            )
        return devices


class Workbench:
    """One explicitly connected partial board; never imports/creates X-Plane clients."""

    def __init__(
        self,
        hardware: Hardware,
        settings: Settings,
        plan: BenchPlan,
        board_factory: Callable = BoardClient,
        progress_path: Path | None = None,
        record_path: Path | None = None,
    ):
        plan.validate(hardware)
        self.hardware, self.settings, self.plan = hardware, settings, plan
        self.board_factory = board_factory
        self.board: Any = None
        self.identity = None
        self.connected = False
        self.error: str | None = None
        self.frame = PanelFrame.message()
        self.events: deque[dict] = deque(maxlen=100)
        self.samples: dict[str, dict] = {}
        self.results: dict[str, dict] = {}
        self.backup_path: str | None = None
        self.progress_path = progress_path or Path(".ap-panel/breadboard-progress.json")
        self._tasks: list[asyncio.Task] = []
        self._pulse: asyncio.Task | None = None
        self._pending: dict[int, tuple[bool, float]] = {}
        self._operation_lock = asyncio.Lock()
        self._output_lock = asyncio.Lock()
        self._closed = False
        self.config_hash = hashlib.sha256(plan.configuration(hardware).encode()).hexdigest()
        self._device_ids = {d["id"] for d in plan.devices(hardware)}
        self._record = None
        if record_path is not None:
            record_path.parent.mkdir(parents=True, exist_ok=True)
            self._record = record_path.open("x", encoding="utf-8")
            self._record_line(
                "metadata",
                {
                    "schema_version": 1,
                    "mode": "workbench",
                    "hardware": hardware.model_dump(),
                    "configuration_hash": hardware.configuration_hash,
                    "plan": plan.to_dict(),
                    "bench_configuration_hash": self.config_hash,
                },
            )

    def _new_board(self):
        return self.board_factory(
            expected_config=self.plan.configuration(self.hardware),
            serial_number=self.settings.serial_number,
            port=self.settings.port,
            allow_partial=True,
            observed_inputs=self.plan.inputs,
        )

    async def connect(self, provision: bool = False) -> None:
        async with self._operation_lock:
            if self.connected:
                raise ValueError("Disconnect before changing or uploading the installed setup")
            await self._dispose_board()
            self._closed = False
            self.error = None
            self.board = self._new_board()
            try:
                if provision:
                    backup = Path(".ap-panel") / f"breadboard-backup-{time.time_ns()}.json"
                    self.backup_path = str(backup)
                    report = await self.board.provision(backup)
                    self.backup_path = report["backup_path"]
                    self.identity = self.board.identity
                    self._event(
                        "configuration", f"Test configuration uploaded; backup: {self.backup_path}"
                    )
                else:
                    self.identity = await self.board.connect()
                await self.board.clear()
                baseline = await self.board.snapshot()
                self.samples.clear()
                self._pending.clear()
                for i, pressed in baseline.items():
                    self.samples[f"input:{i}"] = self._input_sample(pressed)
                for e in self.plan.encoders:
                    self.samples[f"encoder:{e}"] = self._encoder_sample()
                self.connected = True
                self._event("snapshot", "Observed inputs baselined", baseline)
                self._load_progress()
                self._tasks = [
                    asyncio.create_task(self._inputs()),
                    asyncio.create_task(self._heartbeat()),
                ]
                self._event("connection", "Breadboard connected; simulator commands are disabled")
            except BaseException as exc:
                self.error = str(exc)
                self._event("fault", str(exc))
                await self._dispose_board()
                raise

    @staticmethod
    def _input_sample(pressed: bool) -> dict:
        return {
            "pressed": pressed,
            "raw_pressed": pressed,
            "presses": 0,
            "releases": 0,
            "raw_events": 0,
            "updated_at": time.time(),
        }

    @staticmethod
    def _encoder_sample() -> dict:
        return {
            "count": 0,
            "cw": 0,
            "ccw": 0,
            "fast": 0,
            "raw_events": 0,
            "last_code": None,
            "updated_at": None,
        }

    async def _inputs(self) -> None:
        try:
            while self.connected:
                try:
                    event = await asyncio.wait_for(self.board.read_event(), 0.01)
                except TimeoutError:
                    event = None
                if event is not None:
                    self._record_line("physical_input", vars(event))
                    if event.kind == "button" and event.index in self.plan.inputs:
                        key = f"input:{event.index}"
                        sample = self.samples[key]
                        pressed = event.value == 0
                        sample.update(
                            raw_pressed=pressed,
                            raw_events=sample["raw_events"] + 1,
                            updated_at=time.time(),
                        )
                        if pressed == sample["pressed"]:
                            self._pending.pop(event.index, None)
                        elif self._pending.get(event.index, (None,))[0] != pressed:
                            self._pending[event.index] = pressed, event.timestamp
                        self._event(
                            "input", f"{key}: {'LOW / closed' if pressed else 'HIGH / open'}"
                        )
                    elif event.kind == "encoder" and event.name in self.plan.encoders:
                        sample = self.samples[f"encoder:{event.name}"]
                        clockwise = event.value in (2, 3)
                        encoder = next(e for e in self.hardware.encoders if e.name == event.name)
                        if encoder.inverted:
                            clockwise = not clockwise
                        sample["count"] += 1 if clockwise else -1
                        sample["cw" if clockwise else "ccw"] += 1
                        sample["fast"] += int(event.value in (1, 3))
                        sample["raw_events"] += 1
                        sample.update(last_code=event.value, updated_at=time.time())
                        self._event(
                            "encoder",
                            f"{event.name}: {'CW' if clockwise else 'CCW'} (firmware {event.value})",
                        )
                for index, (pressed, since) in list(self._pending.items()):
                    if time.monotonic() - since >= 0.03:
                        sample = self.samples[f"input:{index}"]
                        sample["pressed"] = pressed
                        sample["presses" if pressed else "releases"] += 1
                        del self._pending[index]
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._lost(str(exc))

    async def _heartbeat(self) -> None:
        try:
            while self.connected:
                await self.board.heartbeat()
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._lost(str(exc))

    async def _lost(self, reason: str) -> None:
        if not self.connected:
            return
        self.connected = False
        self.error = reason
        self.frame = PanelFrame.message()
        self._event("fault", reason)
        if self._pulse and self._pulse is not asyncio.current_task():
            self._pulse.cancel()
        with contextlib.suppress(Exception):
            await self.board.clear()
        for task in self._tasks:
            if task is not asyncio.current_task():
                task.cancel()
        with contextlib.suppress(Exception):
            await self._dispose_board()

    def _require_connected(self) -> None:
        if not self.connected or not self.board or not self.board.connected:
            raise ValueError("Connect the selected breadboard setup first")

    async def pulse_lamp(self, index: int, duration: float = 0.5) -> None:
        self._require_connected()
        if type(index) is not int or index not in self.plan.lamps:
            raise ValueError("Select an installed lamp channel")
        if not math.isfinite(duration) or not 0.1 <= duration <= 5:
            raise ValueError("Pulse duration must be 0.1 to 5 seconds")
        await self.stop_outputs()
        await self._set_output(lamps=1 << index)
        self.samples[f"lamp:{index}"] = {
            "pulses": self.samples.get(f"lamp:{index}", {}).get("pulses", 0) + 1
        }

        async def expire():
            try:
                await asyncio.sleep(duration)
                if self.connected:
                    # Cancelling a serial transaction poisons its untagged
                    # protocol session. Drain an in-flight OFF write before
                    # cancelling this pulse or starting another output test.
                    write = asyncio.create_task(self._set_output(lamps=0))
                    try:
                        await asyncio.shield(write)
                    except asyncio.CancelledError:
                        await write
                        raise
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self._lost(str(exc))

        self._pulse = asyncio.create_task(expire())
        self._event("output", f"Lamp {index} pulsed for {duration:g} seconds")

    async def _set_output(self, lamps: int | None = None, rows: tuple | None = None) -> None:
        async with self._output_lock:
            self._require_connected()
            frame = PanelFrame(
                self.frame.lamps if lamps is None else lamps,
                self.frame.rows if rows is None else rows,
            )
            try:
                await self.board.write_frame(frame, force=True)
                self.frame = frame
                self._record_line("output", asdict(frame))
            except Exception as exc:
                await self._lost(str(exc))
                raise

    async def stop_outputs(self, clear_lcd: bool = False) -> None:
        if self._pulse:
            self._pulse.cancel()
            await asyncio.gather(self._pulse, return_exceptions=True)
            self._pulse = None
        if self.connected:
            await self._set_output(lamps=0, rows=PanelFrame.message().rows if clear_lcd else None)

    async def test_lcd(self, text: str | None = None) -> None:
        self._require_connected()
        if not self.plan.lcd:
            raise ValueError("The LCD is not installed in this setup")
        text = (
            text
            if text is not None
            else (
                "ROW 1: 0123456789   ROW 2: ABCDEFGHIJ   ROW 3: abcdefghij   ROW 4: LCD TEST OK  "
            )
        )
        if len(text) > 80 or any(not 32 <= ord(c) <= 126 for c in text):
            raise ValueError("Use up to 80 printable ASCII characters")
        padded = text.ljust(80)
        rows = tuple(padded[i : i + 20] for i in range(0, 80, 20))
        lcd_command(rows)  # Validate escaped frame size before changing the preview.
        await self._set_output(rows=rows)
        self.samples["lcd"] = {"writes": self.samples.get("lcd", {}).get("writes", 0) + 1}
        self._event("output", "LCD test pattern sent")

    def reset_counts(self, device_id: str) -> None:
        self._require_connected()
        if device_id not in self._device_ids:
            raise ValueError("Select an installed device")
        if device_id.startswith("input:"):
            self.samples[device_id].update(presses=0, releases=0, raw_events=0)
        elif device_id.startswith("encoder:"):
            self.samples[device_id] = self._encoder_sample()
        else:
            self.samples.pop(device_id, None)

    def mark_result(self, device_id: str, result: str, note: str = "") -> None:
        self._require_connected()
        if device_id not in self._device_ids or result not in {"passed", "failed", "untested"}:
            raise ValueError("Unknown device or result")
        if not isinstance(note, str) or len(note) > 2000:
            raise ValueError("Test notes must contain at most 2000 characters")
        sample = self.samples.get(device_id, {})
        if result == "passed":
            if device_id.startswith("input:") and not (
                sample.get("presses") and sample.get("releases")
            ):
                raise ValueError("Operate and release the switch before marking it passed")
            if device_id.startswith("encoder:") and not (sample.get("cw") and sample.get("ccw")):
                raise ValueError("Turn the encoder both ways before marking it passed")
            if device_id.startswith("lamp:") and not sample.get("pulses"):
                raise ValueError("Pulse the physical lamp before marking it passed")
            if device_id == "lcd" and not sample.get("writes"):
                raise ValueError("Send an LCD test pattern before marking it passed")
        previous = self.results.get(device_id)
        self.results[device_id] = {
            "result": result,
            "note": note,
            "time": time.time(),
            "config_hash": self.config_hash,
            "sample": dict(self.samples.get(device_id, {})),
        }
        try:
            self._save_progress()
        except Exception:
            if previous is None:
                self.results.pop(device_id, None)
            else:
                self.results[device_id] = previous
            raise
        self._event("result", f"{device_id}: {result} (manual breadboard check)")

    def _load_progress(self) -> None:
        self.results = {}
        if not self.progress_path.exists():
            return
        try:
            saved = json.loads(self.progress_path.read_text())
            key = self._progress_key()
            if not isinstance(saved, dict) or saved.get("schema_version") != 1:
                raise ValueError("Unsupported progress version")
            boards = saved.get("boards")
            if not isinstance(boards, dict) or not isinstance(boards.get(key, {}), dict):
                raise ValueError("Invalid saved board record")
            results = boards.get(key, {}).get("results", {})
            if not isinstance(results, dict):
                raise ValueError("Invalid progress results")
            for value in results.values():
                if (
                    not isinstance(value, dict)
                    or value.get("result") not in {"passed", "failed", "untested"}
                    or not isinstance(value.get("note"), str)
                    or not isinstance(value.get("config_hash"), str)
                    or not isinstance(value.get("sample"), dict)
                ):
                    raise ValueError("Invalid saved device result")
            self.results = results
        except (ValueError, OSError) as exc:
            self._event("progress", f"Could not load prior progress: {exc}")

    def _progress_key(self) -> str:
        return f"{self.identity.serial}:{hardware_fingerprint(self.hardware)}"

    def _save_progress(self) -> None:
        saved = {"schema_version": 1, "boards": {}}
        if self.progress_path.exists():
            saved = json.loads(self.progress_path.read_text())
            if (
                not isinstance(saved, dict)
                or saved.get("schema_version") != 1
                or not isinstance(saved.get("boards"), dict)
            ):
                raise ValueError(
                    "Existing progress file is invalid; preserve it before starting a new record"
                )
        saved["boards"][self._progress_key()] = {"results": self.results}
        self.progress_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.progress_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(saved, indent=2) + "\n")
        temporary.replace(self.progress_path)

    def _event(self, kind: str, message: str, data=None) -> None:
        event = {"time": time.time(), "kind": kind, "message": message}
        if data is not None:
            event["data"] = data
        self.events.append(event)
        self._record_line("event", event)
        LOG.info("%s: %s", kind, message)

    def _record_line(self, kind: str, data) -> None:
        if self._record is not None:
            self._record.write(
                json.dumps(
                    {
                        "time": time.time(),
                        "monotonic": time.monotonic(),
                        "kind": kind,
                        "data": data,
                    },
                    allow_nan=False,
                )
                + "\n"
            )
            self._record.flush()

    def status(self) -> dict:
        return {
            "mode": "workbench",
            "connected": self.connected,
            "error": self.error,
            "identity": asdict(self.identity) if self.identity else None,
            "config_hash": self.config_hash,
            "backup_path": self.backup_path,
            "devices": self.plan.devices(self.hardware),
            "samples": self.samples,
            "results": self.results,
            "events": list(self.events),
            "panel": {"lamps": self.frame.lamps, "rows": list(self.frame.rows)},
        }

    async def _dispose_board(self) -> None:
        if self.board is not None:
            await self.board.close()
            self.board = None

    async def close(self) -> None:
        self._closed = True
        try:
            await self.stop_outputs()
            if self.connected:
                await self.board.clear()
                self.frame = PanelFrame.message()
                self._record_line("output", asdict(self.frame))
        finally:
            self.connected = False
            self.frame = PanelFrame.message()
            for task in self._tasks:
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks.clear()
            await self._dispose_board()
            if self._record is not None:
                self._record.close()
                self._record = None
