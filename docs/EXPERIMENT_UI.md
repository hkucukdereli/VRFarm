# Experiment UI — running a session

**Last updated:** 2026-08-17

This is the tab you use every experiment day: pick a subject and a task, push it to the
rig, run the session, and watch the animal behave in real time. Pulling the data back is the
**Data** tab's job ([MULTI_RIG.md](MULTI_RIG.md)); building or servicing the rig itself happens
in the [Setup tab](SETUP_UI.md). Each loaded rig is a sub-tab; the **Load rig** menu also loads
whole groups.

```bash
conda activate vrfarm
python controller/app.py     # http://localhost:5000 -> Experiment tab
python controller/app.py --port 5055 --no-browser    # if AirPlay owns 5000 (macOS)
```

For the scientific protocol — what the levels mean, what to check before an animal goes
in, what each task parameter does — read [EXPERIMENT_PROTOCOL.md](EXPERIMENT_PROTOCOL.md).
This page is about the interface.

> Screenshots are the hardware-free `demo` rig driven by `tools/mock_pi.py`.
> Regenerate with `python tools/capture_ui_shots.py`.

---

## The page at a glance

![Experiment UI, session running](images/exp-07-running.png)

The **phase bar** under the title is the source of truth for what you can do next:

```
Rig Setup ──> Connected ──> Experiment Deployed ──> Running ──> Ended
             Load Rig        Deploy                  GO         STOP / session_end
```

| Region | What it holds |
|---|---|
| Sidebar | RIG (+ per-Pi dots) · SESSION identity · EXPERIMENT selector and the full parameter form |
| Top bar | Session #, Elapsed, Estimated remaining, Trial n/N, Trial and ITI timers |
| Actions | Deploy · GO · STOP · Live, then New session and the per-device save checkboxes |
| Middle | Camera preview · Stimulus scene · four Live plots |
| Lower | EVENTS / SYNC / RUNNING rasters · Trials table · Log |

Panels appear only if the rig has the device: no encoder in the rig, no RUNNING strip.

On a cold start nothing is loaded yet — every action is greyed, the plots draw their axes
with placeholder text, and the phase bar sits at **Rig Setup**:

![Experiment UI on first load](images/exp-01-fresh.png)

---

## Running a session

### 1. Load Rig

![Connected: both Pis green, every device initialized](images/exp-04-connected.png)

Pick the rig and press **Load Rig**. This is the connect step — there is no Connect
button. It contacts both Pis *and initializes every enabled device*, reporting each in the
Log. The phase only advances to **Connected** if every Pi and every device reports OK; a
failure shows a red dot and a plain-English reason ("Projector failed to initialize — is
it powered on?").

The per-Pi dots turn green as each answers:

![Per-Pi status](images/exp-05-pi-status.png)

Loading a rig **keeps** whatever experiment is already loaded — but it does drop the
deployed state, so you always need a fresh **Deploy** before GO.

### 2. Load Experiment

![Task parameter form](images/exp-02-task-params.png)

Pick a task from `experiments/` and press **Load Experiment**. The parameter form appears,
grouped into STIMULUS, REWARD, TIMEOUT, TRIAL STRUCTURE, ADAPTIVE, OPTOGENETICS (only on a rig
with an opto device) and GLOBAL TIMEOUT. Everything here is live-editable and round-trips to YAML:

- **Save** overwrites the same file; **Save As** creates a new one and selects it.
- **N trials** is computed (`N blocks × Block size`) and read-only.
- **Trial order** is drawn at Deploy, new every time. The blocks follow **Block sequence** in the
  listed order (cycled, never shuffled); only the contrasts are shuffled, inside each block.
  **Randomize blocks** drops the blocks: every location of the Block sequence gets the same number
  of trials, the contrasts follow **Proportions** within each location (every count within one
  trial of exact), and the whole list is shuffled. `N blocks × Block size` then only sets N trials.
- **Correct** clamps contrast to what the display can reach at the current background,
  and is the one control that explicitly invalidates a Deploy.
- **Contrast is typed in percent** (`[25, 15, 12.5]`, 100 = 100 %); the task file and the data keep
  fractions (0.25). Contrast is defined on **light** through the rig's intensity calibration
  (Setup → INTENSITY → Apply), in the rig's metric; it may exceed 100 % (on a background near the
  black floor, Weber gets large).
- **Background is a brightness**, 0..1 of the calibration's uniform range (0 = darkest light every
  azimuth can show, 1 = brightest).
- Under the boxes: the background's light, and per contrast value the stimulus light (the same at
  every azimuth) and the drive it takes over the session's azimuths; "(clips)" = needs more than
  full drive somewhere. The hint shows the ceiling; **Correct** clamps to it. The NPZ and trial
  table record `stim_brightness`, `stim_lum`, `stim_drive`, `contrast_measured` and the
  calibration's name.
- Level `2.5` forces Adaptive on and locks the checkbox; Amount `Count` swaps the value
  field to a pulse count and enables **Gap (ms)**.
- **OPTOGENETICS** appears only when the loaded rig has a usable opto device (enabled and on the
  leader — Setup tab); its fields are greyed out until **Enabled** is ticked, each window row
  until its own box is, Hz / Width unless the pattern is pulsed, Mask LED unless the rig's device
  has a mask pin. **Trials lit (%)** draws the lit trials at Deploy (stratified per contrast within
  each block; the trial table gets an `opto` flag), the five window rows pick WHEN the light is on
  relative to trial events (a negative onset is only possible for Stim onset), and the pattern is
  continuous or pulsed. On a rig without the device the section is hidden and the task is saved
  with opto **disabled**, so what you see is what runs. Deploy refuses windows longer than the
  rig's cap and warns when photodiode sync is off (the laser is then timed from the SHOW command,
  ±25 ms). During the session the EVENTS raster shows the light as a cyan band (dim for the mask
  alone) and the trial table's **Opto** column shows ✓ with the laser onset relative to the true
  stimulus onset. Timing model, bench recipe and status: [OPTOGENETICS.md](OPTOGENETICS.md).

This step needs no rig at all — you can open the UI on a laptop and read or edit any task.

> **Saving strips comments from the task YAML.** Save, Save As and Deploy (which saves
> first) all rewrite the file through the YAML dumper: values survive, but `#` comments are
> deleted and inline lists like `iti: [8, 16]` are reflowed to block style. Keep any
> explanation you care about outside the task file, or expect to lose it the first time
> that task is deployed.

### 3. Fill in the session

![Session card](images/exp-03-session-card.png)

**Subject ID**, **Date** (pre-filled), **Session #** and free-text **Notes**. These form
`session_id = <subject>_<YYYYMMDD>_<NNN>`, which names the data folder. Deploy refuses to
run with any of the first three blank and focuses the offending field.

### 4. Deploy

![Deployed, with the step log](images/exp-06-deployed.png)

**Deploy** begins as **Save** does: every field of the page, the [camera card's](#camera-controls)
values included, is written to the experiment YAML, *Last saved* shows today's date, and Deploy runs
from that file as saved — the Log's first line is `Saved experiment <name>.yaml; Deploy runs from the
saved file`. Where the camera card's exposure, gain or IR intensity differ from the rig YAML's, Deploy
updates the rig YAML too ([Camera controls](#camera-controls)). Then it uploads code and configs to
both Pis, restarts `pi_api`, re-initializes the projector, generates the stimulus plan on the Leader, pushes
the NPZ to the Follower and downloads the trial table. Each step appears in the Log, and one line
counts the plan — `Trials per location (contrast 300/40/15 %): -80°: 75 (26/25/24) · 80°: 75
(25/25/25)` — so an uneven split between locations is seen before GO.

On success the **Estimated** clock and **Session #** appear and the Stimulus canvas
initializes with the correct rulers.

Editing any task parameter after a Deploy drops the phase back to **Connected**: GO greys
out, Deploy re-arms, and the Log says *"Parameter changed after Deploy — re-Deploy before
GO."* This is deliberate — the Pis still hold the previously deployed YAML and the
pre-generated stimulus plan, so running without a re-Deploy would use the old values.

### 5. GO

Runs the session. The GO button label becomes the grace-period countdown until the first
trial starts. Live mode starts automatically, so the rasters and plots begin filling.

Before pressing GO, decide what gets saved: the **Save:** checkboxes next to New session are
read once, at GO. Unchecking **Camera** still livestreams but writes no video file;
unchecking a behavioural device skips its detailed HDF5 datasets while keeping per-trial
outcomes.

On a rig with the **IR illuminator** ([IR_LED.md](IR_LED.md)) GO first darkens the camera's
LED for a few seconds, also when the preview had lit it, and the engine switches it on at
START — before the grace period — and off when the session ends. The Log says *IR LED on at
50 %* and *IR LED off*. The video therefore opens with about 1.5 s of dark frames; the step
to lit is the recorded switch-on time. If the board fails at START the Log says *IR LED did
NOT switch on: … — the video will be dark*, Slack gets a 🔴 line, and **the session runs
on**: stop it if the video matters.

### 6. Monitor

![Events raster](images/exp-08-events-raster.png)

The **EVENTS** raster is a sliding 30-second window with a "now" play-head: green ticks
are licks, blue are rewards, purple are timeout restarts, the blue block is the stimulus
and the amber block is the response window. Dashed markers ahead of the play-head are
*predictions* of the next stimulus and Pavlovian reward; they solidify when the real event
lands. The checkboxes filter what is drawn.

**SYNC** shows photodiode pulses against stimulus windows — the fastest way to see that
optical sync is alive. **RUNNING** shows wheel speed.

![Live plots](images/exp-09-live-plots.png)

The four **Live plots** update once per trial: the RT histogram over hit trials with its
median; Performance carrying cumulative and sliding hit rate (plus false-alarm rate and
d′ when the task has no-go trials); the lick raster aligned to stimulus onset, filling
top-down over the full planned trial count; and the pooled lick PSTH.

![Trials table](images/exp-10-trial-table.png)

The **Trials** table adds a row per completed trial, newest first — hit in green, miss in
red, operant purple, Pavlovian orange.

### 6b. Health alerts

If the Leader is running [shepherd](../shepherd/README.md) (the **Monitor** toggle in the
setup UI), rig-health alerts arrive in the Log prefixed with 🐑 — **orange** for a warning,
**red** for critical, plain for a recovery:

```
🐑 cheddar: SoC temperature 72 °C — throttling
🐑 cheddar: camera encode 28 fps — dropping frames
```

These matter mid-session because the Pi 5 software-encodes H.264 with no fan: when it
throttles, the encoder drops frames and corrupts frame timing, and nothing in the preview
or the live plots shows it. An alert here is a reason to stop and check before the session
is wasted.

### 7. End and transfer

![Ended](images/exp-11-ended.png)

A session ends by itself after the planned trials, or aborts on the global timeout if the
animal is dry for too many consecutive trials. **STOP** ends it early. Either way the four
live plots are saved as PNGs into the session folder and the phase becomes **Ended**.

The data stays on the Leader until the **Data** tab syncs it (Sync Now, or Sync & Poweroff at
the end of the day — [MULTI_RIG.md](MULTI_RIG.md)); consolidation into one self-contained
`<session_id>.h5` happens when the session ends, and the raw video is remuxed into `video.mp4`
on the Leader before the copy. **New session** clears the run and
returns the rig to Connected. The subject index is written when the session ends. Synced files
land at:

```
<data root>/<subject>/<subject>_<date>/<session_id>/
├── <session_id>.h5     # trials, stimulus plan, per-device data, camera timestamps, metadata
└── video.mp4           # only if Camera was checked at GO
```

The destination defaults to `$VRFARM_DATA_DIR` (else `~/VRFarm/data`); the field next to
the button overrides it for one transfer. Layout details: [DATA_FORMAT.md](DATA_FORMAT.md).

For the next session, bump **Session #** and **Deploy** again — GO requires a fresh
deploy every time.

---

## Button enablement

Almost every "why is this greyed out" answer is here.

| Control | Enabled when |
|---|---|
| Load Rig / Load Experiment | Not busy. Load Experiment needs no rig |
| Save / Save As / Correct | A task is loaded |
| **Deploy** | Rig **and** task loaded, and phase is at least Connected |
| **GO** | Phase is exactly **Deployed** — one GO per Deploy |
| **STOP** | Phase is Running |
| **Live** | A rig is loaded |
| **New session** | Phase is Ended |
| Camera exposure / gain / IR | A rig is loaded and no session is running (locked during recording) |
| **×** Quit | Not running |

---

## Camera controls

The camera card's header holds `Auto` / `ms` / `gain` and, on a rig with an
[IR illuminator](IR_LED.md), an **IR** slider with a number field (0–100 %). They are
**experiment parameters**:

- **Before Deploy** they are free. While the preview runs (**Live**), a change reaches the
  camera or the LED at once, so the image shows it; with the preview off the value is kept
  for the next Live.
- **Deploy** writes what is in the fields into the experiment YAML and uploads it —
  `devices: camera: {auto_exposure, exposure_ms, gain}` and `devices: ir_led: intensity_pct`
  ([EXPERIMENT_PROTOCOL.md](EXPERIMENT_PROTOCOL.md#devices-camera--exposure-and-gain-optional)).
  **Save** and **Save As** write them too. The session records with these values and the
  engine lights the LED at this intensity.
- **Deploy also updates the rig YAML.** Where the saved values differ from the rig's own
  (`devices.camera`: `auto_exposure`, `exposure_ms`, `gain`; `devices.ir_led.intensity_pct`),
  Deploy writes them into the rig YAML before the upload, so both Pis get them and the Setup
  tab's Camera and IR LED cards show them. The Log names each change: `Rig YAML updated
  (cheddar.yaml): camera exposure 10 ms → 6.5 ms, IR LED 50 % → 80 %`. Nothing else in the
  rig YAML changes, and a Deploy with nothing new leaves the file alone. **Save** and
  **Save As** write the experiment YAML only.
- **A change after Deploy** sets the page back to Connected (GO greyed) and the Log says
  *Camera / IR LED setting changed after Deploy — re-Deploy before GO.*
- **During a session** all of them are locked (the server answers 409). They are free again
  once the session has ended.

Where the fields get their values: at **Load Rig** each field takes the loaded experiment's
value, else the rig YAML's (`devices.camera`, `devices.ir_led.intensity_pct` — what the Setup
tab's cards save). **Load Experiment** sets the fields that experiment carries and leaves the
others. The exposure is capped at one frame period (20 ms at 50 fps).

Because the experiment's values come first, an experiment that already carries them brings them
to any rig that loads it, and that rig's Deploy then writes them into its rig YAML — also over a
value saved in the Setup tab since. When an experiment was last deployed on another rig, or the
exposure was changed in Setup, check the card before Deploy; the `Rig YAML updated` line shows
what changed. The rig's Setup page in the same browser window takes the new values at once; one
open in another window has to be reloaded, or its next **Save Rig** puts its old values back.

**⟳ Reset** rebinds the sensor driver on the Pi and restarts the preview; use it if the feed
freezes.

A broken preview image is usually the relay reconnecting after a `pi_api` restart — it
retries on its own. If it persists, **⟳ Reset**, or **Reinit** the camera in the setup UI.

**IR illuminator.** On a rig that has one, the preview and the LED go together: **Live** with
**Camera** ticked lights the LED at the card's **IR** value, so the preview shows what the
recording will, and stopping Live switches it off. If the LED could not be lit the Log says
*IR LED not lit for the preview: …* and the preview still runs. During a session the engine
owns the LED and the preview changes nothing. A preview left running — a closed browser tab —
leaves the LED lit until the next GO, Load Rig or `pi_api` restart. The Setup tab's IR
Illuminator card sets the rig's own value, which an experiment without one starts from.
850 nm is invisible: never look into the LED.

---

## Dry-running without hardware

`tools/mock_pi.py` fakes both the REST API and the Leader's UDP event stream, so it can
drive a whole scripted session — trials, licks, rewards, plots, `session_end`.

```bash
python tools/mock_pi.py       # fake pi_api :5080 + fake leader UDP
python controller/app.py      # Experiment tab -> Load rig demo -> Connect -> Load Experiment -> Deploy -> GO
```

Useful knobs: `MOCK_N` (trials), `MOCK_ITI`, `MOCK_TRIAL_S`, and `MOCK_END=timeout` to
exercise the global-timeout abort path. The camera stays blank — the mock serves no MJPEG.

---

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| **Deploy** greyed | Needs a rig **and** a task loaded, and phase at least Connected. If a Pi is red, Load Rig did not reach Connected |
| **GO** greyed | You are not in the Deployed phase. After a session, and after any Load Rig, you must re-Deploy |
| Deploy refuses with an alert | Subject ID / Date / Session # is blank |
| A Pi is red on Load Rig | `ping` it, then `curl http://<ip>:5080/api/status`, then `sudo systemctl status vrfarm` |
| Phase dropped to Connected on its own | You edited a task parameter, which invalidates the deploy. Press **Deploy** again |
| Rasters empty during a run | Press **Live**; if still empty, inbound UDP 5571 is blocked on the controller ([CONTROLLER_SETUP.md §1](CONTROLLER_SETUP.md#1-network--static-ip-on-the-wired-nic)) |
| ⚠️ *CAMERA NOT RECORDING* in the log | The session runs without video. Check the SSD mount and `data.video_dir` |
| Preview or video is dark on a rig with the IR illuminator | Look for an *IR LED* line in the Log. Then Setup → IR Illuminator card → **Live**: no light means the Qwiic cable, the LED supply on the board's J1, or the board (`i2cdetect -y 1` on the leader shows `60`). A task with `devices: ir_led: on_during_session: false` keeps it off on purpose. [IR_LED.md § When it fails](IR_LED.md#when-it-fails) |
| Load Rig: the leader is red with `MCP4725 at 0x60 on I2C-1: …` | The rig lists the IR illuminator but the Pi cannot reach its DAC: cable or board, or no board fitted — then switch the device off in Setup and Save Rig |
| 🐑 alerts in the log | shepherd health warnings from the Leader — temperature, disk, CPU or encode rate. See [shepherd/README.md](../shepherd/README.md) |
| The Data tab lists no folder for the session | Check the Leader still holds it (`~/data/<subject>/…`), and that the Save checkboxes were set at GO |

---

**Next:** [Experiment protocol](EXPERIMENT_PROTOCOL.md) · [Data format](DATA_FORMAT.md) · [Docs index](README.md)
