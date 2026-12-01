"""Stock Baron pitch-controller behavior, without a running simulator or USB."""

from copy import deepcopy

import pytest
from pydantic import ValidationError
from test_actions import Aircraft
from test_inputs_outputs import lit, telemetry

from ap_panel.actions import ActionError, ActionExecutor
from ap_panel.config import load_hardware
from ap_panel.demo import DemoSimulator
from ap_panel.models import TelemetryValue
from ap_panel.outputs import OutputRenderer
from ap_panel.profiles import Profile, interpret, load_profiles


@pytest.fixture
def baron():
    return next(p for p in load_profiles() if p.id == "baron-b58")


def test_stock_baron_identity_and_unsupported_variants(baron):
    assert baron.compatible("Aircraft\\Laminar Research\\Beechcraft Baron 58\\Baron_58.acf", 0)
    assert baron.compatible("Aircraft/Laminar Research/Baron B58/Baron_58.acf", 0)
    assert not baron.compatible(baron.aircraft_paths[0], 2)  # G1000 conversion.
    assert not baron.matches(baron.aircraft_paths[0].replace("Baron_58.acf", "Baron_G1000.acf"))
    assert not baron.matches("Aircraft/Add-ons/Baron_58.acf")
    assert not baron.simulator_tested and baron.tested_aircraft_path is None
    assert not (baron.gear_verified or baron.flaps_verified or baron.yd_engaged_verified)
    assert all(not ref.simulator_tested for ref in baron.datarefs.values())
    assert all(not action.simulator_tested for action in baron.actions.values())


def test_baron_native_cockpit_bindings_and_no_hidden_preselector(baron):
    assert baron.datarefs["ap"].path == "sim/cockpit2/autopilot/servos_on"
    assert baron.datarefs["pitch"].path == "sim/cockpit2/autopilot/sync_hold_pitch_deg"
    assert baron.fd_selection_key is None and "fd_selected" not in baron.datarefs
    assert baron.vertical_control == "pitch" and not baron.altitude_preselection
    paths = baron.command_paths()
    assert not any("laminar/c90" in path for path in paths)
    assert not {
        "sim/autopilot/vertical_speed",
        "sim/autopilot/vertical_speed_pre_sel",
        "sim/autopilot/vertical_speed_up",
        "sim/autopilot/vertical_speed_down",
        "sim/autopilot/altitude_arm",
        "sim/autopilot/altitude_sync",
        "sim/autopilot/altitude_up",
        "sim/autopilot/altitude_down",
    } & set(paths)


def test_baron_offline_sample_renders_its_pitch_layout(baron):
    simulator = DemoSimulator(baron)
    frame = OutputRenderer(load_hardware()).render(baron, simulator.values, 0)
    assert "ALT ----- PIT +03.5" in frame.rows[1]


@pytest.mark.parametrize(
    "control,command",
    [
        ("AP", "sim/autopilot/servos_toggle"),
        ("FD", "sim/autopilot/fdir_toggle"),
        ("ALT", "sim/autopilot/altitude_hold"),
        ("VS_CW", "sim/autopilot/nose_up_pitch_mode"),
        ("VS_CCW", "sim/autopilot/nose_down_pitch_mode"),
        ("CRS_CW", "sim/radios/obs_HSI_up"),
        ("CRS_CCW", "sim/radios/obs_HSI_down"),
        ("YD", "sim/systems/yaw_damper_toggle"),
        ("GEAR_DOWN", "sim/flight_controls/landing_gear_down"),
        ("GEAR_UP", "sim/flight_controls/landing_gear_up"),
        ("FLAPS_CW", "sim/flight_controls/flaps_down"),
        ("FLAPS_CCW", "sim/flight_controls/flaps_up"),
    ],
)
async def test_baron_controls_request_native_commands_once(baron, control, command):
    simulator = Aircraft(baron)
    await ActionExecutor(simulator, baron).execute(control)
    assert simulator.mutations == [("command", command)]
    assert simulator.values["pitch"].value == 0  # An ACK is not a pitch change.
    assert simulator.values["vs"].value == 600


@pytest.mark.parametrize("control", ["ALT_SEL", "ALT_CW", "ALT_CCW", "ALT_PUSH", "VS", "VS_PUSH"])
async def test_baron_unsupported_controls_never_send_a_command_or_write(baron, control):
    simulator = Aircraft(baron)
    executor = ActionExecutor(simulator, baron)
    assert control not in baron.actions and control in baron.disabled
    with pytest.raises(ActionError, match="stock Baron"):
        await executor.execute(control)
    assert not simulator.mutations and not executor.effects_attempted


@pytest.mark.parametrize("source", [0, 1])
async def test_baron_course_sync_uses_hsi_and_preserves_source(baron, source):
    simulator = Aircraft(baron)
    simulator.backend["source"] = source
    simulator.publish()
    await ActionExecutor(simulator, baron).execute("CRS_PUSH")
    assert simulator.mutations == [("command", "sim/radios/obs_HSI_direct")]
    assert simulator.values["source"].value == source


@pytest.mark.parametrize("mode,on", [(0, False), (1, True), (2, True), (3, False)])
def test_baron_fd_follows_standard_mode_without_c90_efis_selection(baron, mode, on):
    state = interpret(baron, telemetry(fd_mode=mode))
    assert (state.modes["FD"] == 2) is on
    c90 = next(p for p in load_profiles() if p.id == "c90b")
    assert interpret(c90, telemetry(fd_mode=mode, fd_selected=0)).modes["FD"] == 0
    # Recordings predating fd_selection_key keep the original C90 gating.
    old_record = c90.model_dump()
    old_record.pop("fd_selection_key")
    assert interpret(Profile.model_validate(old_record), telemetry(fd_mode=mode)).modes["FD"] == 0


@pytest.mark.parametrize(
    "pitch,status,expected",
    [
        (3.5, 2, "+03.5"),
        (-2.0, 2, "-02.0"),
        (3.5, 0, "-----"),
        (3.5, 1, "-----"),
        (None, 2, "-----"),
        (float("nan"), 2, "-----"),
        (100, 2, "#####"),
    ],
)
def test_baron_lcd_reports_pitch_degrees_and_no_false_vs_lamp(baron, pitch, status, expected):
    hardware = load_hardware()
    values = telemetry(
        pitch=pitch,
        pitch_status=status,
        vs=1700,
        vs_status=2,
        selected_altitude=12000,
        held_altitude=4300,
        alt_status=0,
        alt_armed=1,
        yd_selected=1,
    )
    renderer = OutputRenderer(hardware)
    frame = renderer.render(baron, values, 0)
    assert f"ALT ----- PIT {expected}" in frame.rows[1]
    assert len(frame.text) == 80
    assert all(len(row) == 20 and row.isascii() for row in frame.rows)
    assert not {"VS", "ALT_SEL", "YD"} & lit(frame, hardware)
    values["alt_status"] = TelemetryValue(2)
    assert "ALT 04300" in renderer.render(baron, values, 0.1).rows[1]


def test_baron_gear_and_three_flap_positions_follow_commissioned_actual_state(baron):
    hardware = load_hardware()
    renderer = OutputRenderer(hardware)
    values = telemetry(gear=[1.0, 1.0, 1.0], flap_actual=13 / 30)
    assert not {"GEAR_L", "GEAR_N", "GEAR_R", "FLAPS_1"} & lit(
        renderer.render(baron, values, 0), hardware
    )
    calibrated = baron.model_dump()
    calibrated.update(
        gear_verified=True,
        gear_indices={"N": 0, "L": 1, "R": 2},
        flaps_verified=True,
        flap_detents={"UP": 0.0, "1": 13 / 30, "FULL": 1.0},
    )
    profile = Profile.model_validate(calibrated)
    for label, ratio in profile.flap_detents.items():
        values = telemetry(gear=[1.0, 0.5, 0.0], flap_actual=ratio)
        renderer.reset()
        renderer.render(profile, values, 0)
        lamps = lit(renderer.render(profile, values, 0.101), hardware)
        assert lamps == {"GEAR_N", "FLAPS_" + label}
    transit = telemetry(flap_actual=0.7)
    assert not any(
        name.startswith("FLAPS_") for name in lit(renderer.render(profile, transit, 1), hardware)
    )
    calibrated["flap_detents"]["2"] = 0.75
    with pytest.raises(ValidationError, match="three flap positions"):
        Profile.model_validate(calibrated)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda data: data["datarefs"].pop("pitch"),
        lambda data: data["datarefs"]["pitch_status"].update(value_type="float"),
        lambda data: data.update(fd_selection_key="missing"),
        lambda data: data["actions"].update(VS_PUSH={"kind": "write", "dataref": "vs", "value": 0}),
    ],
)
def test_baron_rejects_incomplete_or_contradictory_pitch_profiles(baron, mutation):
    data = deepcopy(baron.model_dump())
    mutation(data)
    with pytest.raises(ValidationError):
        Profile.model_validate(data)
