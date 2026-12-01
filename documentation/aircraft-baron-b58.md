# Laminar Baron B58

[← Project overview](../README.md) · [Commissioning](commissioning.md)

The `baron-b58` profile targets the default **analog Beechcraft Baron 58** in X-Plane 12. It uses the existing full panel configuration and stock MobiFlight firmware. No Pico reflash, GPIO change, or extra X-Plane plugin is needed to add this aircraft.

The bridge selects it automatically for either stock aircraft path:

```text
Aircraft/Laminar Research/Beechcraft Baron 58/Baron_58.acf
Aircraft/Laminar Research/Baron B58/Baron_58.acf
```

The expected `preconfigured_ap_type` is **0**, X-Plane's custom autopilot. Exact path matching and that type check exclude a differently named add-on or G1000 conversion. A modified aircraft installed over the stock path still requires its own verification; path matching cannot detect every third-party modification.

## Controls on this panel

The stock cockpit has an altitude-hold button and a DN/UP **pitch** rocker, without an altitude preselector or a dedicated VS selector. The panel follows those controls.

| Physical control | Baron behavior |
|---|---|
| AP | Native servo toggle |
| FD | Native flight-director toggle |
| HDG / NAV / APR | Native mode requests |
| ALT | Hold current altitude through the native ALT command |
| ALT SEL | Unavailable: no stock selected-altitude preselector |
| HDG encoder / push | Heading bug adjustment / native heading sync |
| ALT encoder / push | Unavailable: no stock selected-altitude preselector |
| VS encoder clockwise / counterclockwise | Native pitch-rocker UP / DN, one request per normal or fast event |
| VS button / VS push | Unavailable: no dedicated VS selection or selected-VS zero function |
| CRS encoder / push | Pilot HSI course adjustment / native HSI course sync on NAV1 or NAV2 |
| BARO encoder / push | Pilot barometer adjustment / 29.92 inHg |
| CDI | Explicit pilot source selection between GPS and NAV1; cockpit-selected NAV2 remains visible |
| YD | Native yaw-damper selector toggle; engagement lamp needs separate qualification |
| Gear toggle | Native gear up/down on a subsequent physical transition |
| FLAPS encoder | Native flap up/down, one detent per accepted event |

The pitch commands select pitch mode, just like the cockpit rocker. Turning the VS encoder can therefore leave altitude hold or another vertical mode. It does not request a selected vertical speed in feet per minute. Course push on GPS is unavailable and does not invoke GPS Direct-To or change the flight plan.

Unsupported controls report a reason without sending a substitute command. The native window and optional browser dashboard display the pitch-control notes for this profile.

## Feedback and LCD

Example while holding a pitch reference of +3.5 degrees:

```text
HDG 274  CRS 143
ALT ----- PIT +03.5
BARO 29.92 CDI GPS
ALT HOLD --GS ---
```

Each physical LCD row is space-padded to 20 characters. `PIT` is degrees nose-up/down from `sim/cockpit2/autopilot/sync_hold_pitch_deg`, displayed only while `pitch_status` reports captured pitch hold. It shows dashes when unavailable or another pitch mode is active. Values that overflow the field show `#####`.

The ALT field displays `altitude_hold_ft` only during actual altitude hold/capture. A hidden generic selected-altitude value is never presented as an available Baron preselector.

The FD lamp follows `flight_director_mode`: on for 1 (FD) or 2 (FD with servos), off for invalid/off feedback. It does not depend on the C90B's EFIS selector. The AP lamp reads `servos_on`, matching the stock cockpit's coupled indication. The physical VS lamp remains off because it is not a pitch-mode indicator; ALT SEL also remains off. HDG/NAV/APR/GS annunciation continues to follow simulator mode feedback.

## Gear, flap, and YD qualification

The shipped profile leaves gear indices, flap detents, and verified engagement feedback unset. Their lamps stay unavailable until the installed aircraft is observed and commissioned.

Static source inspection provides useful starting points:

| Item | Source observation | Required observation in X-Plane |
|---|---|---|
| Gear | Stock aircraft geometry and lighting script use nose index 0, left 1, right 2 | Independently verify all three during extension/retraction, then record `gear_indices: {N: 0, L: 1, R: 2}` and `gear_verified: true` |
| Flaps | Stock aircraft has UP / approach / down, with approach geometry 13° and full 30° | Measure settled actual deployment ratios for `UP`, `1`, `FULL`; do not assume the approach ratio is exactly 0.5 |
| Flaps 2 | No fourth position exists | Leave the physical Flaps 2 lamp unused; the schema rejects a `2` detent for this profile |
| YD | Stock `laminar/b58/annun/yaw_damp_on` is calculated from switch selection and dimming | That annunciator does not independently prove engagement; leave the engagement lamp off unless suitable feedback is found and tested |

Gear ratio lamps mean **fully deployed** at ratio ≥0.99, rather than independently sensed down-and-locked status. Flap lamps use actual system deployment with the existing 0.02 tolerance and 100 ms settling time; they remain off between detents.

Startup, reconnect, and aircraft switching only baseline the gear toggle. They do not reconcile simulator gear with its physical position.

## Bring-up

1. Restore/upload **Full panel** after any partial breadboard session, and complete the physical checks in [commissioning](commissioning.md).
2. Load the stock analog Baron. Start observation using your selected board serial:

   ```bash
   uv run --no-editable ap-panel run --serial SN-YOUR_BOARD_ID --observe
   ```

3. Confirm the automatically selected **Laminar Baron B58** profile. Compare cockpit-driven FD, heading, source, course, barometer, ALT hold, pitch hold, and approach feedback. Check the profile's pitch-control notes in the native window.
4. Restart in explicit commissioning mode:

   ```bash
   uv run --no-editable ap-panel run --serial SN-YOUR_BOARD_ID --commission --record recordings/baron-commission.jsonl
   ```

5. Use **Start physical dispatch**. Verify pitch UP/DN, FD and AP independently, ALT hold, CRS sync with NAV1/NAV2, GPS rejection, CDI, BARO, gear, and flaps. Confirm unsupported ALT/VS controls produce no request. Observe actual GS arm/capture rather than assuming it from APR selection.
6. Check power/failure conditions and interruption/recovery. Switching from the C90B or C172 requires Start again and must not replay their queued controls.
7. Record each binding's result, exact aircraft path, gear/flap measurements, and verification flags before normal operation. Use a new recording filename for each session.

## Reference inspection and testing status

On **November 30, 2026**, the locally installed stock aircraft files were inspected alongside `Resources/plugins/Commands.txt` and `DataRefs.txt`. The installation log identifies **X-Plane 12.4.4-r2, build 124419**. All **24** profile command names and **26** DataRef names/types matched those installed catalogs. This is static reference verification, not a flight test.

Relevant files relative to the X-Plane installation:

- `Aircraft/Laminar Research/Beechcraft Baron 58/Baron_58.acf`: custom AP type and three-position flap geometry.
- `Baron_58_cockpit.obj` in that aircraft directory: FD, pitch-rocker, AP, ALT, YD, heading and HSI course command manipulators.
- `objects/Instruments/KA_285_annunciators/KA_285.obj`: FD, servo and autopilot mode indication sources.
- `plugins/xlua/scripts/B58_90_lighting/B58_90_lighting.lua`: gear index use, flap indication ranges, and selection-derived YD indication.

Source fingerprints (SHA-256):

```text
Baron_58.acf
a4972e5a4f6276fc5ec9c60de8b933e86c4aed6cfc8486a40f37a4b5afba8dcd
Baron_58_cockpit.obj
fcc7b731738a560da13af675d5e058f5cb108399c3a23b1fff7e1dd47b7c5666
```

No Laminar aircraft assets or scripts are distributed here. The [Baron manual](https://x-plane.com/manuals/Baron_Pilot_Operating_Manual.pdf) provides cockpit context; the inspected installed files establish the mappings for this revision. Laminar also documents [autopilot types](https://developer.x-plane.com/article/preconfigured-autopilots-and-other-autopilot-changes-in-11-30/) and [DataRefs](https://developer.x-plane.com/datarefs/).

Automated tests exercise profile matching, unavailable controls, FD interpretation, pitch rendering, command dispatch, calibrated gear/flaps, aircraft switching, native-window notes, recording/replay, and fake USB/Web API integration. The real simulator and Pico were not operated during this change. `simulator_tested` and physical qualification flags remain false.
