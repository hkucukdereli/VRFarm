# Experiment Setup and Running Protocol

**Rig:** Leader Pi + Follower Pi + Controller/Ubuntu (UI)
**Last updated:** 2026-08-03

---

## Overview

```
Controller (controller/app.py Flask, localhost:5000)
  ↔ REST API (HTTP, port 5080) — deploy, config, start/stop, camera
  ↔ SSH — install, calibration hand-off, and the Data tab (rsync sync, purge, power off)
  ← UDP :5571 — events from Leader (trial, lick, reward, stim, sync)
  → UDP :5572 — commands to Leader (START, STOP, REWARD)

Leader (engine/leader.py)
  - Imperative trial loop + all GPIO devices (lick, reward, camera, photodiode)
  → UDP :5575 — display commands to Follower

Follower (displayd)
  - KMS daemon; renderer child is sole DRM master, draws from the pre-generated stim NPZ
  → UDP :5573 — stim_onset / hb_flash acks and display_health back to the Leader
```

Ports are set in the rig config (`rigs/cheddar.yaml`, `network:` block). Each trial
runs the imperative loop in `engine/leader.py`:
**ITI → pre-stim → stim onset → response delay → response window → post-stim → outcome.**
All timing synchronized via NTP (chrony). Data is saved locally on the Leader Pi and
transferred to the controller after the session ends.

---

## One-Time Setup (do once per rig)

### 1. NTP clock synchronization

All machines must share a common clock.

**On each Pi** (sync to internet NTP; the Setup tab's Install does this, by hand it is):
```bash
sudo apt install chrony -y
chronyc tracking
# "System time" should be <1ms
```

### 2. Passwordless SSH from controller to Pis

Required for initial Pi setup. After that, the REST API is used.

```bash
ssh-keygen -t ed25519   # if you don't have a key yet
ssh-copy-id vruser@192.168.10.101   # leader
ssh-copy-id vruser@192.168.10.102   # follower

# Test:
ssh vruser@192.168.10.101 echo "leader OK"
ssh vruser@192.168.10.102 echo "follower OK"
```

### 3. Install dependencies

**Controller** (`conda activate vrfarm`):
```bash
pip install flask requests scipy matplotlib numpy h5py pyyaml
```

**Leader** (`conda activate rig`):
```bash
pip install flask pyyaml numpy scipy h5py smbus2
```
Optional: `picamera2` (camera, enable in rig config).

**Follower** (`conda activate rig`):
```bash
pip install flask pyyaml numpy pygame
```

Both Pis run Debian trixie. The `rig` conda env's Python **must match the system
Python** (3.13) — the camera and GPIO bindings are apt-built for the system Python and
symlinked into the env, so a version mismatch breaks `import picamera2` / `import lgpio`.

GPIO is **lgpio**, which talks to `/dev/gpiochip*` directly: there is **no daemon**, and
nothing to start before a session. It works on both the Pi 4 (BCM) and the Pi 5 (RP1);
`pigpio`/`pigpiod` are retired and do not work on the Pi 5 at all. `pip install lgpio`
builds from source and needs `swig`, so Install uses `sudo apt install python3-lgpio` plus
a symlink into the env — the same pattern as the camera bindings. See
[INITIAL_SETUP_REFERENCE.md](INITIAL_SETUP_REFERENCE.md) for the details.

### 4. Deploy code and install systemd service

Use the rig setup UI:
```bash
conda activate vrfarm
python controller/app.py    # localhost:5000 -> Setup tab
```

Deploy code to each Pi and install the `pi_api/vrfarm.service` systemd unit
(`restart=always`), so the REST API on port 5080 comes up on boot. (Code is also
re-uploaded automatically on every **Deploy** in the experiment UI — see below.)

### 5. SSD for video (Leader, optional)

Camera video is written to the path in the rig config (`data.video_dir`). Point it at a
mounted SSD when recording sustained sessions — the Leader's SD card is too small to hold
video.

```bash
# On the leader:
sudo mkdir -p /media/vruser/ssd
sudo mount /dev/sda1 /media/vruser/ssd
# Auto-mount:
echo "/dev/sda1 /media/vruser/ssd ext4 defaults,nofail 0 2" | sudo tee -a /etc/fstab
```

Then set `data.video_dir` in the rig YAML (`rigs/<rig>.yaml`, e.g. `rigs/cheddar.yaml`) to the
video directory on the SSD, and `data.video_mount` to the mountpoint (`/media/vruser/ssd`): while
it is not mounted, the Data tab won't treat the rig's folders as synced and won't purge them.

### 6. Screen calibration

See `docs/CALIBRATION_PROTOCOL.md`. Produces the geometry warp map and per-pixel
luminance/intensity correction used by `shared/stim_generator.py` when it renders each
stimulus. The rig is **rear-projected** (projector behind the screen, image viewed from
the front), which the geometry model accounts for.

---

## Before Each Session

### 1. Check hardware

- [ ] Ethernet switch powered on, all devices connected
- [ ] Projector on and warmed up (>15 min for stable brightness)
- [ ] Water reservoir filled and tubing primed
- [ ] Lick spout positioned correctly
- [ ] Mouse weighed and recorded
- [ ] Room lights set to experiment condition

### 2. Confirm the Pis are answering

GPIO needs no daemon (lgpio talks to `/dev/gpiochip*` directly), so the only service that
has to be up is the REST API:
```bash
curl http://192.168.10.101:5080/api/status    # leader
curl http://192.168.10.102:5080/api/status    # follower
```
If either is silent: `ssh vruser@<ip> "sudo systemctl status vrfarm"`. **Load Rig** in the
experiment UI does this check for you and initializes every device — a red dot there tells
you the same thing.

---

## Running an Experiment

The Experiment tab drives the workflow left-to-right:
**Load rig → Connect → Load Experiment → (session params) → Deploy → GO → STOP → New session**,
and the Data tab syncs the data off the Leader afterwards.

### Step 1 — Launch the UI

```bash
conda activate vrfarm
cd ~/VRFarm
python controller/app.py    # opens localhost:5000 -> Experiment tab -> Load rig
```

### Step 2 — Load Rig

Select the rig (`cheddar`) from the dropdown and click **Load Rig**. This connects to
both Pis over the REST API **and initializes every enabled device** (display/projector,
lick sensor, reward valve, camera, photodiode) in one step — there is no separate
"Connect" button. Pis show green when they respond; any device that fails to init reports
its error here.

### Step 3 — Load Experiment

Select the task from the dropdown (e.g. `go_nogo_v1`) and click **Load Experiment**.
Tasks are the YAML files in `experiments/`. Loading populates the editable parameter
panels (stimulus / reward / session). You can tweak any parameter inline; **Save** /
**Save As** write it back to a task YAML.

### Step 4 — Set session params

Fill in: **Subject ID**, **Date**, **Session #**, **Notes**. These form the
`session_id = <subject>_<YYYYMMDD>_<NNN>`. (Note: the paradigm **Level** is a *reward*
task parameter edited in the REWARD panel, not a session field.)

### Step 5 — Choose per-device saving

In the Actions row, one checkbox per data-producing device (Camera, Lick, Reward,
Photodiode) — all checked by default. Read at **GO**:
- **Camera unchecked** → livestreams to the preview but writes **no video file**.
- **A behavioral device unchecked** → the Leader skips that device's detailed HDF5
  datasets. Core per-trial outcomes are always written.

### Step 6 — Deploy

Click **Deploy**. This:
1. Saves the experiment YAML, as **Save** does, and runs from the saved file. Where the camera
   card's exposure / gain or IR intensity differ from the rig YAML's, it updates the rig YAML too.
2. Uploads the current code + configs to both Pis and restarts `pi_api`.
3. Re-initializes the projector on the Follower.
4. Leader generates the stimulus plan (applying the warp/intensity correction).
5. Leader pushes the stim NPZ to the Follower.
6. Controller renders thumbnails for preview.

**GO enables only after a successful deploy**, and one GO is spent per Deploy — after a
session you must Deploy again before you can start another.

Editing any task parameter after a Deploy invalidates it: the phase drops back to
**Connected**, GO greys out and Deploy re-arms, with a note in the Log. The Pis still hold
the previously deployed YAML and stimulus plan, so a re-Deploy is required before GO.

### Step 7 — GO

Click **GO**. The session starts:
- Leader runs the imperative trial loop trial by trial.
- Follower renders stimuli on the projector.
- Camera records to disk (or previews only, per Step 5).
- On a rig with the IR illuminator, the camera's LED is switched on at START (before the
  grace period) and off at the session end; the video opens with ~1.5 s of dark frames
  ([IR_LED.md](IR_LED.md)).
- Events stream to the controller via UDP for the dashboard.

### Step 8 — Monitor

| Indicator | What it means |
|---|---|
| Session monitor | Current trial / block count |
| Lick Sensor | Total lick count |
| Reward | Last pulse duration |
| Display | Current trial on Follower |
| Events raster | Green ticks = licks, blue = rewards, purple = timeouts, stim on/off |
| Trial table | Per-trial outcome (hit/miss) |

The session aborts on its own if `session.global_timeout_trials` is reached (mouse dry
for N consecutive trials — see below).

**To abort manually:** Click **STOP** — ends the trial loop cleanly.

### Step 9 — Sync the data (Data tab)

The session stays on the Leader. In the **Data** tab, load the rig (or its group), then
**Sync Now** and pick the mouse/date folders (unsynced ones are red and pre-selected) — or, at
the end of the day, **Sync & Poweroff**, which copies everything unsynced and then powers off
every Pi of the selected rigs. Consolidation into one self-contained `<session>.h5` and the remux of
the raw video into `video.mp4` happen on the Leader before the copy; the copy is verified with a
second rsync pass and then by content: every file is hashed on the Leader and on the controller, and
a copy that differs is fetched again. A folder turns green only after that check.

**Destination:** the Data root (`data_root` in `controller/configs/controller.yaml`; else `$VRFARM_DATA_DIR`, else
`~/VRFarm/data`), the same tree for every rig:
```
<data root>/<subject>/<subject>_<date>/<session_id>/
  <session_id>.h5      <- consolidated: trials, stim plan, per-device data, camera ts, metadata
  video.mp4            <- behavior video (only if camera was saved; remuxed from the raw .h264 at sync)
```

The subject index `<data root>/subjects/<subject_id>.json` is written when the session ends
(with the rig name), not at sync. **Purge Data** deletes synced, consolidated folders from the
Pi; the **Auto purge** switch does that right after each verified sync. Details:
[MULTI_RIG.md](MULTI_RIG.md).

---

## Task Parameters

A task YAML has five sections (`stimulus`, `reward`, `session`, `adaptive`, `opto`), plus an
optional `devices:` block for per-device overrides (below). Values
below are the current defaults from `experiments/_template.yaml` (the only task file in git);
the code that reads them is `engine/leader.py`, `shared/stim_generator.py`, `devices/reward.py`
and `devices/opto.py`.

### `stimulus:` — what to show

| Param | Meaning |
|---|---|
| `background_gray` | Background **brightness**, 0..1 of the rig intensity calibration's uniform light range (0 = darkest light every azimuth can show, 1 = brightest). |
| `size_deg` | Stimulus size in visual degrees. |
| `shape` | `square` (etc.). |
| `duration_s` | Total projector on-time for the stimulus. |
| `altitude_deg` | Stimulus elevation. |
| `go_rule` | `all` \| `left` \| `right` — which azimuths count as **go**: `left` = az<0, `right` = az>0, `all` = every trial (`engine/leader.py:_classify_go`). |
| `contrast` | `{values: [...], proportions: [...]}` — contrast level(s) and their relative proportions (auto-normalized). Contrast is authored in a **selectable metric** (Weber default / Michelson / Normalized), configured on the display device in the rig. |
| `switch_trial_contrast` | `random` (default) \| `lowest` \| `highest`: the first trial of **every** block (the first one included) is pinned to that contrast — a trial of that contrast is swapped into the block's first slot, so the per-block counts stay as the proportions gave them. Only in force with `block_size` > 1 or a `block_delay` > 0, and ignored when `randomize_blocks` is on (the Experiment tab greys the drop-down out under the same conditions). |
| `photodiode_sync_enabled` | Toggle photodiode stim-onset sync (needs a photodiode in the rig). |
| `photodiode_sync_every_n` | Red sync patch ON every Nth display frame. |

### `reward:` — when to reward

| Param | Default | Meaning |
|---|---|---|
| `level` | 1 | Reward rule, **GO trials only** (no-go is never rewarded): **1** = free reward at response-window start; **2** = operant + Pavlovian rescue at `pav_delay_s`; **3** = pure operant (lick-gated, no rescue); **2.5** = adaptive (per-trial draw between L2 and L3). |
| `amount_mode` | `volume` | `volume` = one pulse, duration interpolated from the reward calibration for `amount_ul`. `count` = `amount_count` repeats of the **base pulse** (first calibration row). |
| `amount_ul` | 4.0 | Reward volume (µL) in `volume` mode. |
| `amount_count` | 1 | `count` mode: number of base pulses per reward. |
| `pulse_gap_ms` | 150 | `count` mode: off-time (ms) between pulses so the valve fully closes. |
| `resp_delay_s` | 0.6 | Delay after (true, photodiode-corrected) stim onset before the response window opens. **(Renamed from `reward_delay_s`; UI label "Resp delay (s)". The Leader still reads the old key as a fallback.)** |
| `response_window` | 1.4 | Response-window duration, after the response delay (may extend past stim off). |
| `pav_delay_s` | 0.5 | **L2 only:** seconds from response-window start to wait for a lick before delivering a free "Pavlovian rescue" reward. **0 = off** (L2 becomes pure operant). L3 ignores this. |
| `timeout_rule` | `rate` / `none` | `none` = no enforcement; `rate` = restart the period if the lick rate in the last 1 s reaches `max_lick_rate`; `count` = restart if licks this period exceed `max_lick_rate × duration`. |
| `max_lick_rate` | 0.3 | Lick-rate threshold (Hz) for the timeout rule. |
| `timeout_phases` | `[iti]` | Which phases the timeout rule enforces: any of `prestim`, `poststim`, `iti`. |

**Reward delivery by level** (`engine/leader.py`, GO trials only — no-go is never rewarded; all
timing is relative to the response-window start): **L1** delivers a free (Pavlovian) reward at
window entry. **L2** is operant — the first in-window lick rewards and ends the window early; if no
lick by `pav_delay_s`, a free "Pavlovian rescue" reward fires and the window runs out. **L3** is
pure operant — the first lick anywhere in the window rewards, no rescue. **L2.5** draws L2-vs-L3
per trial with probability = the adaptive state (P(L3) rises with in-window responses). In every
case a **hit** = any lick in the response window, and **reaction time** = first in-window lick
minus the window start.

### `session:` — trial structure

| Param | Meaning |
|---|---|
| `n_blocks` | Number of blocks (defaults to `n_trials // block_size` if omitted). |
| `block_size` | Trials per block. |
| `block_sequence` | Azimuth (deg) per block, cycled **in the listed order** to fill `n_blocks` — the block order is never shuffled, so a location's share of the session is its share of the blocks (6 blocks over a 4-entry sequence give the first two entries twice the trials of the last two). Within a block the contrasts are shuffled, with per-block counts from the proportions. With `randomize_blocks` it is the list of locations instead (see there). |
| `iti` | `[min, max]` for a random ITI, or a scalar for fixed (seconds). |
| `prestim_duration` | Baseline period before stimulus onset (0 = immediate). |
| `poststim_duration` | Period after the stimulus. |
| `global_delay` | One-time delay at session start (scalar or `[min,max]`). |
| `block_delay` | Delay before each block (scalar or `[min,max]`). |
| `block_delay_skip_first` | Skip the block delay on the first block. |
| `randomize_blocks` | Optional: no blocks — **one shuffled list, balanced over location × contrast**. The `n_blocks × block_size` trials are split over the contrasts by their proportions (largest remainder, ties drawn at random), then dealt contrast by contrast around `block_sequence` from a random entry on, and the whole list is shuffled. Every entry of the sequence gets the same number of trials, and the same number of each contrast, give or take one; an azimuth listed twice gets twice the trials; a contrast with proportion 0 gets none. `n_blocks` and `block_size` only set the trial count. All trials are block 0, so `block_delay` is given once (before the first trial) and `switch_trial_contrast` is off. Opto trials stay stratified per contrast, not per location. *Until 2026-11-12 this shuffled the trials of the blocked plan instead, so a location's share was its share of the blocks, even only when `n_blocks` was a multiple of the sequence length: `ASD110_20261112_001` (3 blocks of 50 over `[80, -80]`) ran 100 trials at +80 and 50 at −80.* The Deploy log prints the plan's counts (`Trials per location …`). Checks: `tools/test_trial_order.py`. |
| `global_timeout_trials` | Abort the session after N consecutive **dry** trials (no licks in the checked phases); 0 = off. |
| `global_timeout_phases` | Phases checked for licks by the global timeout: any of `prestim`, `stim`, `poststim`, `iti`. |

### `adaptive:` — level 2.5 only

| Param | Meaning |
|---|---|
| `enabled` | Turn the adaptive staircase on (used when `reward.level` = 2.5). |
| `initial_state` | Starting P(L3) — probability a trial is drawn as operant. |
| `step_up` | Add to the state after a licked trial. |
| `step_down` | Subtract after an unlicked trial. State is clamped to [0, 1]. |

### `opto:` — optogenetic stimulation

Needs a `devices.opto` block in the rig YAML (laser TTL + optional masking LED on leader GPIOs,
`max_on_s` cap) that is enabled and listed on the leader; the Experiment tab shows the section
only then, and Deploy refuses an opto-enabled task on any other rig. **Which** trials are lit is
drawn at Deploy (`shared/stim_generator.py`: stratified per contrast within each block, written to
`stimuli.npz` `opto_on` and the trial table's `opto`); **when** and **what** the light is comes
from the windows and the pattern below (`devices/opto.py`).

| Param | Default | Meaning |
|---|---|---|
| `enabled` | false | Fire the light in this task. |
| `fraction` | 0.3 | Fraction of trials with light (per contrast value within each block, with a carried remainder). |
| `eligible` | `all` | `all` \| `go` \| `nogo` — which trials may be lit (`stimulus.go_rule` decides go/no-go). |
| `min_gap_trials` | 1 | At least this many unlit trials between lit ones (0 = none; across block boundaries too). |
| `windows.<anchor>` | — | One window per anchor: `iti_start`, `trial_start` (= pre-stim start), `stim_onset`, `response_window`, `reward`; each `{enabled, onset_s, duration_s}`. On a lit trial **every enabled window fires**. `onset_s` is signed seconds from the anchor; a **negative onset is only possible for `stim_onset`** (the light leads the stimulus, timed from the measured display latency, ±25 ms) and is capped at 1 s; `onset_s ≥ 0` on `stim_onset` is **locked to the photodiode edge** of the first stimulus frame (~1 ms) — turn `stimulus.photodiode_sync_enabled` on for opto sessions. `duration_s` must be ≤ the rig's `max_on_s`. A window requested while that pin is still on is dropped and counted (`opto_n_dropped`). |
| `pattern.mode` | `continuous` | `continuous` (one window = one pulse) or `pulsed`. One pattern for every window, mask included. |
| `pattern.pulse_hz` | 20 | pulsed: pulse rate, ≤ 100 Hz (edges are Python-timed `gpio_write`s, ~0.1–1 ms). |
| `pattern.pulse_width_ms` | 5 | pulsed: ≥ 2 ms and shorter than the period. |
| `mask` | true | Flash the masking LED on **every** trial with the same windows and pattern (needs `devices.opto.pins.mask`). |
| `power_mw`, `wavelength_nm` | 0, 473 | Metadata only — the power is set on the driver; both travel with `task_config` into the HDF5. |

What fired is recorded per trial in `/opto` (`opto_on`, `opto_onset_t`, `opto_window_t`,
`opto_window_anchor` with the source `edge` / `pred` / `fallback` / `anchor`) — see
[DATA_FORMAT.md](DATA_FORMAT.md). The live table's **Opto** column shows ✓ and the laser onset
relative to the true stimulus onset. The light is off on STOP, abort and session end, and the
controller drives the pins LOW again at teardown; **the Pi is not an interlock** — see
[LEADER_WIRING.md](LEADER_WIRING.md). Timing model, bench commissioning recipe and status:
[OPTOGENETICS.md](OPTOGENETICS.md).

### `devices: camera:` — exposure and gain (optional)

Written by the Experiment tab: **Deploy**, **Save** and **Save As** store the camera card's
`Auto` / `ms` / `gain` fields here, and the session records with them
([EXPERIMENT_UI.md](EXPERIMENT_UI.md#camera-controls)). Without the block the fields start from
the rig YAML's `devices.camera`. Deploy also writes the three values into the rig YAML's
`devices.camera` when they differ, so the rig holds what it last deployed.

```yaml
devices:
  camera:
    auto_exposure: false
    exposure_ms: 5
    gain: 2.0
```

| Param | Default | Meaning |
|---|---|---|
| `auto_exposure` | the rig's `devices.camera.auto_exposure` | `true` lets the sensor pick exposure and gain; the two below are then not used. |
| `exposure_ms` | the rig's value | Exposure time, at most one frame period (20 ms at 50 fps). |
| `gain` | the rig's value | Analog gain, 1–16. |

Resolution, frame rate, bit depth and bitrate stay rig settings (Setup tab → Camera card).

### `devices: ir_led:` — the camera's IR illuminator (optional)

Only read on a rig whose leader has the `ir_led` device ([IR_LED.md](IR_LED.md)). Without the
block the LED is on for the whole session at the rig's intensity. `intensity_pct` is the
camera card's **IR** field in the Experiment tab, written at Deploy, Save and Save As like the
camera values above (and by Deploy into the rig YAML's `devices.ir_led.intensity_pct` when it
differs); `on_during_session` has no field — write it in the YAML file, the page
keeps it.

```yaml
devices:
  ir_led:
    intensity_pct: 50          # this task's intensity instead of the rig's
    on_during_session: true    # false = the LED stays off for the session
```

| Param | Default | Meaning |
|---|---|---|
| `intensity_pct` | the rig's `devices.ir_led.intensity_pct` | 0–100 % of the LED driver's dimming range for this task (0 % is the dimmest lit level, not off). |
| `on_during_session` | true | `false` keeps the LED off from START to the end. |

What the session ran at is saved in `/ir_led` — see [DATA_FORMAT.md](DATA_FORMAT.md).

---

## Data Output

A transferred session is **one self-contained HDF5 file** (`format_version: 2`) plus the
video. The run-time sidecars (`metadata.yaml`, `stimuli.npz`, `trials.yaml`,
`frame_timestamps.npy`) are merged into `<session>.h5` and deleted when the session ends
(`shared/consolidate.py`); the raw `video.h264` is remuxed into `video.mp4` on the Leader when
the Data tab syncs the folder (`shared/leader_data.py consolidate`, never at the engine's exit).

```
<dest>/<subject>/<subject>_<date>/<session_id>/
├── <session_id>.h5     # trials, stimulus plan, per-device data, camera timestamps, metadata
└── video.mp4           # the recording (only if the camera was saved; stream-copied from the raw .h264)
```

The file groups per-trial data under `/trials`, the plan under `/stimulus`, and each saved
device under `/lick`, `/reward`, `/photodiode`, `/camera`; the full task YAML is stored in
the root `task_config` attribute (and `/opto` when the optogenetics device was saved, `/ir_led`
on a rig with the IR illuminator). **See [`docs/DATA_FORMAT.md`](DATA_FORMAT.md)** for the
complete layout, the loader helpers (`analysis/loaders.py`), and the subject-index format.

All timestamps are Unix time (`time.time()`) in seconds, NTP-synced.

---

## Timing Reference

| Event | Timestamp source | Precision |
|---|---|---|
| Stimulus onset | Follower ack UDP timestamp | ~1ms |
| True onset | Photodiode-corrected (`true_onset_t`). Since 2026-11-06 SHOW is held until a heartbeat flash commanded < 150 ms earlier has landed and photodiode edges < 45 ms after SHOW are ignored — earlier sessions have ~1.2 % mis-locked onsets, see [DATA_FORMAT.md](DATA_FORMAT.md) | ~0.1ms |
| Lick onset | MPR121 touch status (filter period ~9 ms) polled on Leader at 200 Hz; `devices.lick_sensor.debounce_ms` (rig YAML, default 50) is the release debounce = lick refractory period | ~10ms |
| Reward delivery | `time.time()` on Leader after GPIO | <1ms |
| Camera frames | picamera2 callback (`wall_clock_s`) | ~1ms |
| Sync pulses | lgpio alert tick (CLOCK_MONOTONIC ns), NTP-referenced | ~0.1ms |
| Opto light on | `gpio_write` on the Leader (`opto_onset_t`, `/opto/opto_window_t`): the `stim_onset` window with onset ≥ 0 fires on the photodiode edge of the first stimulus frame; a lead (onset < 0) is timed from the latency estimate; other anchors from the engine's own stamp — [OPTOGENETICS.md](OPTOGENETICS.md) | ~1ms (edge-locked); ±25 ms for a lead (display jitter) |

Lick-to-reward is on the same Pi (Leader), so latency is <1ms (no network hop).

---

## Troubleshooting

**Load Rig fails / a Pi is red:**
- Check the Pi is on the network: `ping 192.168.10.101`
- Check the REST API is running: `curl http://192.168.10.101:5080/api/status`
- If the API is not running, SSH in and check: `sudo systemctl status vrfarm`

**No licks detected:**
- Check MPR121 on I2C: `ssh vruser@192.168.10.101 i2cdetect -y 1` — should show `5a`
- Check the electrode number in the rig config matches wiring

**Reward not firing:**
- Check solenoid wiring to the reward GPIO (rig `devices.reward.pins`)
- Re-run **Load Rig** (or the setup UI's **Reinit** on the reward card) and read the error;
  lgpio claims pins exclusively, so a stale handle from a previous process blocks the claim
- Verify the pin from the Pi: `ssh vruser@192.168.10.101 "gpioinfo | grep -w GPIO23"`

**Display not showing stimulus:**
- Check the projector is on and connected to the follower
- Check displayd: `ssh <follower> curl -s :5581/status` — expect `RENDERER_UP` and `optics: ok`
- Re-walk bring-up if not: `curl -sX POST http://127.0.0.1:5581/bringup` on the follower
- Check pi_api: `curl http://192.168.10.102:5080/api/status`

**Video has dropped frames / no file:**
- Check the SSD is mounted: `df -h` on the leader, and that `data.video_dir` points to it
- Confirm the **Camera** save checkbox was checked at GO (unchecked = preview only)
- Reduce the frame rate in the rig config (`devices.camera.fps`)

**Video is dark (rig with the IR illuminator):**
- Read the Log for an *IR LED* line: *did NOT switch on* names the fault; no line at all means
  the rig YAML has no enabled `ir_led` on the leader, or the leader needs a Deploy
- Check the DAC on I2C: `ssh vruser@192.168.10.101 i2cdetect -y 1` — should show `60`
- Check the Qwiic cable and the LED supply on the board's screw terminal J1
- Setup tab → IR Illuminator card → **Live** lights the LED on its own; the first ~1.5 s of
  every video are dark by design ([IR_LED.md](IR_LED.md))

---

## Config Quick Reference

**Task config** (`experiments/*.yaml`) — four sections, tunable in the experiment UI:
```yaml
stimulus:
  background_gray: 0.75
  size_deg: 8.0
  shape: square
  duration_s: 2.0
  go_rule: right
  contrast: {values: [0.25, 0.15, 0.125], proportions: [0.33, 0.33, 0.33]}
reward:
  level: 2
  amount_mode: volume
  amount_ul: 4.0
  resp_delay_s: 0.6
  response_window: 1.4
  timeout_rule: rate
  max_lick_rate: 0.3
  timeout_phases: [iti]
session:
  n_blocks: 6
  block_size: 25
  block_sequence: [80, -40, 40, -80, 80, -40]
  iti: [8, 16]
adaptive:
  enabled: false
```

**Rig config** (`rigs/<rig>.yaml`, e.g. `rigs/cheddar.yaml`): hardware-fixed values (pins, calibrations, Pi
IPs/roles, network ports, `data.video_dir`). Edited in the setup UI, not per-session.
