# VRFarm — Claude Code Handoff

This document is for Claude Code to pick up the VRFarm project.
Read this entire file before touching anything.

---

## What is VRFarm

A behavioral neuroscience experiment system for mice. Two Raspberry Pis per rig
(Leader + Follower), controlled from the Controller via Flask web UIs. Paradigms are
tuned via task YAML (stimulus/reward/session/adaptive params); the trial engine is the
imperative loop in `engine/leader.py`. Devices are pluggable. Named after cheese.

**Current rig:** `cheddar` — Leader `cheddar` (192.168.10.101, **Pi 5**),
Follower `cheddar-dlp` (192.168.10.102, **Pi 4**, drives the projector).
Live rig config is `rigs/cheddar.yaml` — gitignored (it carries the Slack webhook), so the live
config has no copy in git; `rigs/_template.yaml` is the tracked template.

**Controller:** `fystyk` (192.168.10.1), **Ubuntu 26.04 LTS** (Linux, not a Mac), env `vrfarm`
(Python 3.11) at `~/miniforge3/envs/vrfarm`. Rig link is the 10G SFP+ card (netplan `rig0`, matched by MAC) — see Network.
ONE web app runs everything: `python controller/app.py` → http://localhost:5000 with
four tabs, Network / Setup / Experiment / Data. Controller-wide settings (data root, auto purge, rig
groups) live in `controller/configs/controller.yaml` (gitignored; template `controller_template.yaml`
in the same folder). Full guide: `docs/MULTI_RIG.md`.
**Both Pis:** Debian 13 (trixie), conda env `rig`, user `vruser`. The `rig` env Python
**must match the system Python** (3.13 on trixie) — the camera bindings
(`python3-libcamera`/`python3-picamera2`) are apt-built for the system Python and symlinked
into the env, so a version mismatch breaks `import picamera2`. Create with
`conda create -n rig python=$(python3 -c 'import sys;print(f"{sys.version_info[0]}.{sys.version_info[1]}")')`.

> **The display does NOT run in the conda env.** The projector runs under full KMS, and the
> conda env's SDL has **no kmsdrm backend** — it silently falls back to a null driver that
> renders nothing at all. Everything that opens the display (`displayd/renderer.py`,
> `display_calibration/calib_geo.py`) runs on the **system `/usr/bin/python3`**.

---

## Project structure

```
~/VRFarm/                              <- project root on the Controller
├── rigs/
│   ├── cheddar.yaml                   <- rig hardware config (pins, cal, ports, roles) — YAML, one per rig
│   └── _template.yaml                 <- new-rig template (Network tab -> Add rig); '_' files are not rigs
├── experiments/
│   └── *.yaml                         <- task/paradigm configs (stimulus/reward/session/adaptive/opto)
├── devices/                           <- one file per device type (base.py = Device, DEVICE_REGISTRY)
│   ├── lick_sensor.py  reward.py  camera.py  photodiode.py  encoder.py  display.py  opto.py  ir_led.py
├── engine/
│   └── leader.py                      <- Leader Pi main process (imperative trial loop)
├── displayd/                          <- KMS display daemon (owns the projector)
│   ├── displayd.py                    <- control daemon: lifecycle, L1 poll, supervisor, REST
│   ├── renderer.py                    <- renderer child, sole DRM master (system python3)
│   ├── dlpc.py                        <- defensive DLPC3436 I2C wrapper
│   ├── PROTOCOL.md                    <- THE interface contract — read before changing anything
│   └── displayd.service
├── controller/                        <- THE controller UI, localhost:5000 (replaced app/ and setup/)
│   ├── app.py                         <- shell (4 tabs) + global routes; opens the ONE UDP socket (5571)
│   ├── registry.py  events.py         <- a RigState per loaded rig; UDP demux by sender IP; SSE fan-out
│   ├── experiment.py  setup.py        <- /api/rigs/<rig>/...  and  /api/rigs/<rig>/setup/...
│   ├── network.py  data.py            <- rigs/Pis/groups CRUD; Data tab (SSH/rsync sync, purge, poweroff)
│   ├── sync.py  jobs.py  ssh.py       <- Data-tab engine, background jobs, ssh/scp helpers
│   ├── configs/                       <- controller.yaml (controller-wide settings, gitignored) + controller_template.yaml
│   └── templates/ static/             <- shell.html + one page per tab (per-rig pages run in iframes)
├── pi_api/api.py                      <- Flask REST API on each Pi, port 5080
├── shared/
│   ├── config.py  stim_generator.py  notify.py
│   ├── leader_data.py                 <- Pi-side inventory / consolidate / purge / hash / read for the Data tab (over SSH)
│   └── deploy_manifest.py             <- single deploy file list (Install and Deploy)
├── display_calibration/               <- calibration scripts + <rig>/{geometry,intensity}/ + <rig>/warp_map.npz
├── shepherd/                          <- Pi-side health monitor
└── data/subjects/                     <- session history JSONs
```

**On the Leader (.101):** `~/rig/` (code), `~/data/<subject>/<subject_date>/<session_id>/`
(HDF5; sidecars are folded into the .h5 by the consolidate step), video on the SSD.
**On the Follower (.102):** `~/rig/` (code incl. `displayd/`), `~/rig/calibration/`,
`~/rig/stims/<session_id>/stimuli.npz`.

---

## Network

```
Zyxel XGS1210-12 switch (experiment traffic) — web UI http://192.168.10.254
├── port 11    10G SFP+ (DAC)  Controller  192.168.10.1    rig0 (MAC-matched; enp4s0 today)
├── ports 1-2  1G RJ45         Leader      192.168.10.101  (eth0 static)
│                              Follower    192.168.10.102  (eth0 static)
└── port 12    10G SFP+        spare — reserved for a 10G link to a second switch
```
Both Pis are also on institute WiFi for internet/NTP. Passwordless SSH + sudo from the
Controller to both Pis.

**Address plan (192.168.10.0/24):** `.1` Controller · `.101`–`.250` rig IP pairs, handed out by
the Network tab (`controller/network.py` `api_suggest_ips`: leaders `.101, .103 … .249`, follower =
leader + 1) · `.251`–`.254` infrastructure, never allocated — `.254` is the switch. The allocator
only checks rig YAMLs, so nothing else may sit in `.101`–`.250`.

**Controller NIC.** The rig link is an Intel 82599ES single-port 10G SFP+ card (Argus ST-7211,
in-kernel `ixgbe` — Intel's vendor driver pack is NOT needed; its out-of-tree ixgbe
5.16.5 only shims kernels up to 5.11, this one is 7.0), DAC to switch port 11. Any passive/active DAC is accepted; third-party *optics* would need
`ixgbe allow_unsupported_sfp=1`. Config: `/etc/netplan/99-vrfarm-rig.yaml`, netplan id `rig0`
**matched by MAC** (`c4:62:37:0c:16:68`), static `192.168.10.1/24`, **no gateway** (it must never
become the default route). **Never key that stanza by interface name:** `enpXsY` follows the card's PCI slot,
so it changed on its own (`enp6s0` → `enp4s0` after a reboot on 2026-09-15), the stanza then matched
nothing, and every rig was unreachable while the card and its 10G link were healthy.

**Internet.** Since 2026-10-27 the onboard 1G port `enp0s31f6` (Intel e1000e, MAC `30:9c:23:53:11:57`)
is cabled to the institute wired LAN and is the controller's internet path: `/etc/netplan/
00-installer-config.yaml` (MAC match + `set-name` + `dhcp4: true`) gets a DHCP lease in
`10.24.210.0/24` (gateway `.254`, institute DNS `10.17.21.1/.2`, domain `ista.ac.at`), and its
default route (metric 101) beats WiFi's (600), so WiFi is only the fallback. Right after activation
NM parks the wired default route at metric 20101 until its connectivity check passes (a few seconds);
that is normal. Before that date the port was uncabled and WiFi carried the default route. Why 10G: the
Data tab syncs up to `parallel_rigs` leaders at once; on a 1G controller port that saturates the
one link every running rig's UDP also needs (`_rig_guard` only protects the rig being synced).

**Switch.** Management is static `192.168.10.254/24`, DHCP off, gateway `0.0.0.0` (factory default
is `192.168.1.3` — after a reset, reach it with a temporary `sudo ip addr add 192.168.1.200/24 dev
enp4s0`, the rig NIC's current kernel name from `ip -br addr`). All ports untagged VLAN 1. **Loop Prevention on — keep it** (it guards every rig once a
second switch is chained); Broadcast Storm Control off. Capacity: 10 RJ45 ports = 5 rigs of two
Pis; beyond that, chain a second switch on port 12. The password is not recorded here.

| Port | Direction | Purpose |
|------|-----------|---------|
| 5000 | browser → Controller | the one controller UI (Network / Setup / Experiment / Data) |
| 22 | Controller → Pi | SSH: Install, calibration hand-off, and the Data tab (rsync sync, purge, poweroff) |
| 5080 | Controller → Pi | pi_api REST (deploy, start/stop, device init, camera) |
| 5571 | Leader → Controller | events (trial, lick, reward, sync, display_health, display_abort) from EVERY rig — one socket, sorted by sender IP (+ the `rig` field each event carries) |
| 5572 | Controller → Leader | commands (START, STOP, REWARD) |
| 5575 | Leader → displayd | session channel (SHOW, LOAD_STIMS, HB_FLASH, SYNC_TEST) |
| 5573 | displayd → Leader | acks: stim_onset, hb_flash (flip times), display_health |
| 5581 | localhost only | displayd control REST (/status /bringup /standby /resume /render /lease) |
| 5582 | Leader → displayd | photodiode ingest + hb_verdict (drives `optics` in /status) |
| 5091 | browser → Follower | calib_geo sliders, only while calibrating |
| 80 | browser → switch | Zyxel XGS1210-12 web UI at 192.168.10.254 |

---

## Display architecture (KMS)

The projector is a TI **DLPDLCR230NPEVM** (DLPC3436 controller, DLP230NP DMD, XPR-4 pixel
shift). Video is **DPI parallel RGB666 on GPIO0-21 — not HDMI**. The DLPC is configured over
a bit-banged software I2C bus (GPIO23=SDA, GPIO22=SCL) at 8-bit address 0x36.

Full KMS (`vc4-kms-v3d` + `vc4-kms-dpi-generic`), 1920×1080 @ **57.46 Hz**, 125 MHz pixel
clock. There is **no X server anywhere** on the rig.

> **pygame needs the `SCALED` (or `OPENGL`) flag for `vsync=1` to be honored.** Without it
> `vsync=1` is silently ignored — this was the root cause of years of unlocked flips
> (44 fps against a 57.46 Hz scanout). See `devices/display.py`.

**displayd** owns the display: a control daemon plus a renderer child that is the sole DRM
master. Two DRM masters is a black screen, so there is deliberately **no second path** to
the framebuffer — pi_api's display endpoints forward to displayd or return 503.

Health layers:
- **L1** — DLPC I2C poll at 1 Hz (LED/DMD/sequencer status; fault bits latch and clear-on-read).
  Live input-loss detector is `ActuatorWatchdogTimerTimeout`, *not* AutoFraming.
- **L2** — renderer flip watchdog + startup self-test (backend, fps, flip-block).
- **L3** — photodiode heartbeat: the leader flashes the sync square on **its own clock** every
  5 s between stimuli and correlates the pulse against the arrival of displayd's flip report
  (the leader's clock at both ends — the follower's clock takes no part, see Pi clocks).
  Counts alone are not enough (mains flicker ~100 Hz and ground-fault hum ~50 Hz both fake them).
- **L4** — camera arbiter. Not built.

A lost heartbeat is localized from the Teensy's 1 Hz `B <floor> <ceil>` idle line, which reports
the analog front end independently of pulse detection: `sensor_dead` (B absent), `ttl_dead`
(light seen, no TTL edge), `no_light` (front end alive, genuinely dark), `no_telemetry`.
`no_light` does **not** claim the projector failed — a covered diode is equally dark; only L4
could separate those. Alarms reach Slack via the Controller and, if `session.abort_on_display_fault`
is set (default true), end the session at a **trial boundary** with `end_reason: display_fault`.

---

## Config system

| What | Where | Example |
|------|-------|---------|
| Pins, I2C addresses, calibration tables, roles, IPs, ports | rig YAML | `gpio: 16`, `refresh_hz: 57.46` |
| Paradigm / trial params, adaptive rules | task YAML | `stimulus.duration_s`, `reward.amount_ul` |
| Camera exposure / gain, IR LED intensity of a session | task YAML `devices:` (the Experiment tab's camera card, written at Deploy) | `devices.camera.exposure_ms`, `devices.ir_led.intensity_pct` |
| Subject, date, session # | runtime (UI) | set in the experiment UI |

## Device abstraction

Adding a device = one file in `devices/`, subclassing `Device` from `devices/base.py`:
`info`, `init()`, `check()`, `task_params_schema()`, `hdf5_datasets()`/`hdf5_trial_data()`,
`start_stream()`/`stop_stream()`, optional `needs_calibration`/`calibrate()`.
`@register_device` adds it to `DEVICE_REGISTRY`. Two optional hooks (2026-11-18, first used by
`ir_led`): `safe_state(rig_config)` — a classmethod that puts the hardware in its safe state without
an instance; pi_api calls it after any engine exit, at its own start-up and on SIGTERM — and
`live_params()` / `set_live()` — parameters the Setup card changes on a running device through
`/api/device_set`.

---

## Experiment workflow

Setup → Connect → **Deploy** → Go → Ended → New session; the data is pulled later from the **Data** tab.
Deploy uploads code (list lives in `shared/deploy_manifest.py`), generates stimuli on the
Leader, pushes the NPZ to the Follower, and renders thumbnails. Any parameter change
invalidates the deploy and greys out Go.

**The camera card's fields are task parameters** (2026-11-23): Auto / ms / gain and, on a rig with
an IR LED, the IR slider + number. Free and live while the preview runs before Deploy; Deploy (and
Save Experiment / Save As) writes them to the experiment YAML as `devices: camera: {auto_exposure,
exposure_ms, gain}` and `devices: ir_led: intensity_pct`; a change after Deploy sets the page back
to Connected; locked during a session (`/camera_controls` and `/ir_led_level` answer 409). The
fields start from the loaded experiment, else the rig YAML. The session's camera start (`_go`, and a
`/camera_start` that arrives while running) takes the deployed values first; the engine reads
`devices.ir_led` from the deployed YAML as before. Controller-only change: no Deploy needed for the
code, an app restart is.

**Deploy saves the experiment first and keeps the rig YAML current with the camera card**
(2026-11-23, `controller/experiment.py` `deploy`). Deploy begins as the Save button does
(`_save_task_file`: stamps `last_saved`, writes the experiment YAML, reads it back) and runs from the
file as read back (Log: `Saved experiment <name>.yaml; Deploy runs from the saved file`). That copy is
what `_upload_task` ships, not the file as it is on disk tens of seconds later, so two rigs on one
experiment file each get their own values. Then `_rig_take_card_values` compares the saved
experiment's `devices.camera` `auto_exposure` / `exposure_ms` / `gain` and `devices.ir_led.intensity_pct`
with the rig FILE as it is now and writes the ones that differ (`save_rig_atomic`; only for an enabled
camera and a usable IR LED; a value the card cannot hold is a `WARNING:` step and the rig keeps its
own; nothing differs → the file is not rewritten). It is written before the upload, so both Pis get
it; Log: `Rig YAML updated (cheddar.yaml): camera exposure 10 ms → 6.5 ms, IR LED 50 % → 80 %`. Save /
Save As never touch the rig YAML. The rig's Setup page in the same window takes the values
(`vrfarm:rig-values`, relayed by `shell.js`), so its next Save Rig does not put the old ones back; a
Setup page in another browser window is not told and must be reloaded first. Both files stay written
when a later Deploy step fails. **The experiment's values come first when the card is filled**, so an
experiment that carries a `devices:` block brings its values to any rig that loads it, and that rig's
Deploy writes them into its rig YAML — over a value saved in Setup since, or tuned for that rig, unless
the card is corrected before Deploy (the Log line names every change).

Several rigs run side by side: each loaded rig is a sub-tab of Setup and Experiment, and a rig
**group** (Network tab) loads several at once. Rigs do NOT need different ports: the controller
opens ONE UDP socket and sorts datagrams by the sender's IP (falling back to the `rig` field every
leader event carries). Pi identity (name / IP / role / user) is edited in the Network tab.

**Data tab** (SSH only, talks to leaders through `shared/leader_data.py` protocol 3, which ships with
Deploy): a date folder `<mouse>/<mouse>_<date>` is **green** when every tree that holds it (data dir,
video dir) has nothing left to copy in a strict rsync dry run and the content of the copy was checked
against the Pi's files as they are now (next paragraph), **red** when something is pending (files to
copy, or a complete copy with *content not checked*),
**missing** when a session recorded `camera_saved: true` but its video is not on the Pi, **grey**
when the check can't be trusted (a failed dry run, an unmounted `data.video_mount`, a leader that
needs a Deploy). No nonzero rsync exit counts as clean. A folder with no video folder is normal —
the camera was unchecked (GO sends `camera_requested`/`camera_saved` in START; the engine records
them). **Sync Now** copies chosen folders (consolidate + remux raw video on the Pi first, copy only the trees that
hold the folder, verify against a fresh inventory plus a second dry run, ledger at
`<data root>/.vrfarm_sync_ledger.json`, then the content check); **Sync & Poweroff** copies everything not green, then
`sudo poweroff`s every Pi of each rig whose folders all verified; **Purge Data** deletes green +
consolidated folders on the Pi, each tree's copy re-verified right before and named to the Pi with
`--verified`, which refuses anything else; **Auto purge** runs that same purge after each verified
sync. Data lands subject-first in one tree for all rigs: `<data root>/<mouse>/<mouse>_<date>/<session_id>/`.

**Content check** (2026-11-13, `controller/sync.py` `content_check`): rsync compares size and mtime and
reads through the Pi's page cache, so neither proves the bytes. After the copy the leader hashes every
file from an `O_DIRECT` read (`leader_data hash`, SHA-256), the controller hashes its copy the same way
(`leader_data.file_digest`), and a copy that differs is fetched again through `leader_data read` (a
second direct read, accepted only when size + hash equal the first); the copy it replaced is kept under
`<data root>/.vrfarm_replaced/<folder>/`. The ledger entry then carries `verified` with the leader's
per-tree fingerprint `fp` (names, sizes, mtime_ns). Green needs `verified.fp` equal to the `fp` in the
current inventory, so a ledger entry from before the check, or a file touched on the Pi since, is red
until the next sync, and only green folders can be purged. `sync.verify_checksum_before_purge: true`
(set on fystyk) makes Purge Data hash both sides once more, without repair, right before deleting.
Limits: bytes that were already wrong when written on the Pi match; a controller copy altered after its
check with the same size and mtime stays green until that purge-time hash; a repaired file keeps its
size and mtime, so the nightly drive upload does not refresh it. Why it exists: the Pi 5 read fault
under Known issues. Full description: `docs/MULTI_RIG.md` "The content check".

---

## Packages

**Controller** (`conda activate vrfarm`): `flask requests scipy matplotlib numpy h5py pyyaml`, plus
a real `rsync` >= 3.1 for the Data tab. `rsync_path: null` resolves to **the env's rsync only**
(`controller/settings.py` `rsync_path()` → `sys.prefix/bin/rsync`, no PATH fallback), and the
`vrfarm` env on fystyk has none — so either `conda install -n vrfarm -c conda-forge rsync` or set
`rsync_path: /usr/bin/rsync` in `controller/configs/controller.yaml` (Ubuntu's is real rsync,
3.4.1). Only on macOS is `/usr/bin/rsync` Apple's openrsync, which the Data tab rejects.
**Leader** (`rig` env): `flask pyyaml numpy scipy h5py smbus2 pigpio lgpio pyserial` + `picamera2`;
`rsync` and `chrony` from apt on every Pi (the Install step adds both; chrony replaces the image's
`systemd-timesyncd`, see Known issues). The Pi that owns the photodiode also gets the
**Teensy toolchain** (`teensy-loader-cli` apt, `~/bin/arduino-cli`, core `teensy:avr` in `~/.arduino15`,
PJRC udev rules from `teensy/00-teensy.rules`): the Setup UI compiles + flashes the sync sketch THERE,
and Upload installs any missing part itself (`docs/TEENSY_INSTRUCTIONS.md`).
**Follower**: `rig` env for pi_api; **system python3** for displayd/renderer and calib_geo
(`python3-pygame`, `python3-numpy`, `python3-yaml` from apt — no Flask, and calib_geo's web
UI is stdlib `http.server` for exactly that reason) plus the Mesa EGL/GLES stack (`libegl1`,
`libegl-mesa0`, `libgles2`, `libgl1`, `libgl1-mesa-dri`): a Lite image ships without it, and then
SDL's kmsdrm backend fails with `NULL_BACKEND: EGL not initialized` while KMS itself looks fine.
`libgl1` is not optional either: without desktop GL, SDL silently falls back to its GLES2
renderer, which on the Pi 4 flips vsync-locked but **all-black** frames — 57 fps, DLPC happy,
projector lit, and the 18 DPI data pins (`pinctrl get 4-21`) never read high (morbier-dlp,
2026-09-29). Install adds all of these.

pigpiod is built from source (`/usr/local/bin/pigpiod`, unit at
`/etc/systemd/system/pigpiod.service`, enabled) — the apt package is gone on trixie.

```bash
conda activate vrfarm
python controller/app.py            # the controller UI, localhost:5000 (on macOS: --port 5055 if AirPlay squats 5000)
python tools/smoke_multirig.py      # two fake rigs end to end (mock Pis)
python tools/smoke_data.py          # the Data tab against a scratch data tree
python tools/test_leader_hash.py    # the Data tab's content check, piece by piece
python tools/test_photodiode_serial.py   # the photodiode's Teensy serial side (firmware v2_3 lines, Debug ring) on a fake port
python tools/test_install_time_sync.py   # Install's chrony step and its log line, ssh replaced by a recorder
python tools/test_heartbeat_clock.py     # display heartbeat + onset ack against a follower whose clock is off (loopback displayd, Linux)
python tools/test_ir_led.py         # the IR illuminator end to end on a fake MCP4725 (driver, pi_api, engine, controller); run it alone
```
Slack comes from the rig YAML's `slack:` block (`enabled` + `webhook_url`).

---

## Known issues / gotchas

- `conda` is not in PATH for non-interactive SSH — use
  `source ~/miniforge3/etc/profile.d/conda.sh && conda activate rig`
- **Never run the display from the conda env** (no kmsdrm backend; silent null driver).
- **Never start X on the display Pi.** It takes DRM master from displayd and blacks the rig.
  Geometry calibration hands over properly instead: `cal_start.sh` POSTs `:5581/standby`,
  `cal_stop.sh` POSTs `/resume`. The setup UI refuses any X path while displayd is alive.
- `pkill -f PATTERN` **self-matches** any wrapper whose command line mentions the literal —
  always issue the kill separately from commands that name the file. (The Data tab's
  engine-running check therefore scans `/proc` from inside Python, `shared/leader_data.py`.)
- **Every new package or Pi-side file goes through Install / Deploy**: apt packages in the Install
  step (`controller/setup.py`), Pi-side files in `shared/deploy_manifest.py`, controller packages
  in the list above. A leader installed before the multi-rig work needs a Deploy (ships
  `shared/leader_data.py`) and a re-Install or `sudo apt install rsync`. A leader last deployed before
  2026-11-13 (protocol 2) needs a Deploy too: until then its Data-tab card says **Deploy needed**, its
  folders are grey, and sync and purge are refused.
- **shepherd's "pi_api not responding" has a measured grace period.** Deploy and Restart API time
  each pi_api restart (`controller/pi_restart.py`) and write the outage ×1.5 (5–60 s) to
  `~/rig/shepherd/api_grace.json` on the leader through `/api/shepherd_grace`; shepherd alerts only
  once pi_api has been away that long, but at once if a session was running. Deploy also restarts
  shepherd, which a `shepherd.py` change otherwise never reached. The Pi's `config.yaml` is seeded
  once (`cp -n`), so new shepherd settings need code defaults.
- Install sets every Pi's time zone to `Europe/Vienna` (`timedatectl`); before that the leader ran on
  Europe/London, so its log times read an hour behind the follower's. Recorded data is Unix time.
- **Pi clocks: a session is timed on the leader's clock alone (2026-11-20); chrony on every Pi**
  (Install adds it since 2026-11-19 and logs `Time sync: …`). The engine takes the moment displayd's
  flip reports (`hb_flash`, `stim_onset`) ARRIVE on the leader as the flip time — the kernel's receive
  stamp (`SO_TIMESTAMPNS`), so a busy trial loop does not shift it — and judges the display heartbeat
  (L3) against that: window −20 / +70 ms around the arrival, light 32–59 ms after it on cheddar and
  morbier (median 43 ms). The follower's own time inside a report is only compared with the
  arrival: more than 10 ms apart and the session log says `[clock] the follower's clock is N ms behind
  …` once (🟡 in the Experiment log, no Slack), and every session's `display_heartbeat` block
  (`metadata.yaml`, a JSON root attribute in the .h5) carries `follower_clock_offset_ms` and
  `report_to_light_ms`. `onset_source: ack` and `onset_ack_latency_s` are the leader's clock too, so
  `display_latency_s − onset_ack_latency_s` (flip → light) no longer shows a clock offset; in older
  sessions it does. **An engine deployed before 2026-11-20 still compares the photodiode edge with the
  FOLLOWER's flip time**: a follower more than ~20–30 ms behind its leader (or ~50–60 ms ahead) raises
  `[heartbeat] ALARM` (worded `DIGITAL leg fault` or `NO LIGHT`, both meaningless there) while every
  stimulus stays photodiode-confirmed — morbier, 2026-11-16 and 11-18, 34 ms apart on the image's
  `systemd-timesyncd` (one server over WiFi, polled up to 34 min apart). So each leader needs a Deploy.
  chrony is still wanted, for displayd's log and anything compared between Pis: `chronyc tracking`
  (`System time` under 1 ms); a Pi installed before 2026-11-19 needs a re-Install or `sudo apt-get
  install -y chrony`, with no session on the rig (apt removes timesyncd; chrony may step the clock).
  Bench numbers: `displayd/PROTOCOL.md` "Leader-clocked L3 heartbeats"; check: `tools/test_heartbeat_clock.py`.
- Calibration files are per rig: `display_calibration/<rig>/geometry/rig_geometry_<stamp>.yaml`
  (the rig YAML's `display.geometry_file` picks one; dated files are never rewritten, an edit saves
  a new one), `display_calibration/<rig>/intensity/intensity_cal_*.yaml` (ONE intensity calibration per
  measurement: light vs drive at 2+ user-chosen azimuths (3+ recommended), one altitude — a
  per-level light table, no response shape shared between azimuths; plus theoretical/none mocks
  with two levels per column, 0->0, 1->gain), and
  `display_calibration/<rig>/warp_map.npz`, which carries the light model (`shared/intensity_model.py`)
  of the rig's `devices.display.intensity_calibration` (Setup → INTENSITY → Apply). Background /
  Bg is a BRIGHTNESS (0..1 of the uniform light range) and contrast is contrast of light — in the
  renderer, the Leader's generator and the controller alike. See `display_calibration/README.md`.
- **One serial reader.** The Teensy's `/dev/ttyACM0` gives its bytes to exactly one process;
  a second reader silently steals them. Release pi_api's devices before bench tools.
- The Teensy sync output is **pin 16** (scope-verified), analog in is **A1** — cheddar and the stock
  sketch; morbier and pecorino use pin 3 and A0 (each rig's copy under `teensy/<rig>/`).
- **Photodiode card / Teensy firmware v2_3** (Setup tab, 2026-11-17). The sketch path is in the rig
  YAML (`devices.photodiode.teensy_sketch`). **Upload** writes the card's five tunables (`MIN_PULSE_V`,
  `START_FRAC`, `END_FRAC`, `STEADY_US`, `HOLDOFF_US`) into that file and flashes the production build;
  **Debug** flashes a `DEBUG 1` copy (file untouched) and opens a live trace: V from the Teensy's `D`
  lines plus a line per rising edge on the Pi's sync GPIO; **Update** sends the tunables to the DEBUG
  build over serial (`S`, RAM only, gone at the next upload or power cycle). Debug Mode is what the
  Teensy reports (`I` line), not what the page remembers. A failed flash check at Initialize is an init
  failure (red dot), but the photodiode stays open, so Debug / Flash Test / Update still work. Sessions
  run on the production build — a DEBUG build streams ~130 kB/s. A leader needs a Deploy (device +
  pi_api) and an Upload of v2_3 before the Debug window works. Tested against a mock Teensy only; not
  yet tried on hardware as of 2026-11-17. `docs/TEENSY_INSTRUCTIONS.md`.
- **Lick double counts (morbier, 2026-10-27):** 16 % of inter-lick intervals were < 20 ms, quantized at
  the ~6 ms poll period — threshold chatter at the edge of a lick, not the mouse (cheddar: 1 %).
  `devices.lick_sensor.debounce_ms` (default 50; Setup → Lick card) is the MPR121 **release** debounce,
  i.e. a lick refractory period, in units of the chip's filter period (ESI × SFI; ~9 ms with all 12
  channels scanned). The driver measures that period at init and re-picks the registers if the chip
  disagrees with the model; the init log / session log prints the effective value. Changing it needs
  Save Rig + Reinit (Setup) and a Deploy (sessions).
- **Optogenetics** (`devices/opto.py`, task `opto:` section, 2026-11-06): laser TTL + optional masking
  LED on leader GPIOs (17 / 27), windows anchored to trial events; the `stim_onset` window is locked to
  the photodiode edge on lgpio's notify thread (~1 ms), so turn photodiode sync on for opto sessions.
  The Experiment tab shows the OPTOGENETICS section only for a rig whose `devices.opto` is enabled and
  on the leader (`shared/config.rig_opto_device`, the engine's own test); Deploy refuses anything else.
  **Never time a pulse with `lgpio.tx_pulse`**: it is a phase-locked PWM engine (the first edge waits
  for the next cycle-grid boundary — up to a whole cycle late) — `gpio_write` at absolute deadlines.
  Found on the way: the engine now holds SHOW until a heartbeat flash commanded < 150 ms earlier has
  landed and ignores edges < 45 ms after SHOW (`SYNC_MIN_LATENCY_S`); before that, 1.2 % of
  photodiode-confirmed trials had anchored on a heartbeat sub-pulse (`display_latency_s` < 40 ms in
  the archive marks them). Full doc, bench recipe and status: `docs/OPTOGENETICS.md`.
- **IR illuminator** (`devices/ir_led.py`, rig `devices.ir_led`, 2026-11-18; ported from `dev-catchme`):
  the camera's 850 nm LED on the IRDriver board, an MCP4725 DAC at `0x60` on the leader's I2C-1 (one
  Qwiic cable, no GPIO; DAC 0 V = off, 0.5–2.5 V = 0–100 % of the driver's dimming range). Off after
  Load Rig / Initialize; lit by the Setup card's **Live** (the intensity is a live parameter: slider +
  number field, the same pair in the Camera card once the LED is initialized, also while it streams),
  by the Experiment tab's camera preview (`/camera_start` → `/api/monitor_ir_led`), and by the engine
  from START (before the grace period) to the session end — the camera starts ~1.5 s earlier, so a
  video opens dark. A board that fails at START does **not** stop the session (Log + Slack: the video
  will be dark); a board missing at Load Rig or GO is an init failure like any device, so keep
  `enabled: false` (the template's default) until one is fitted. While pi_api's engine runs,
  `/api/init_ir_led` and `/api/monitor_ir_led` answer 409: a second instance would write 0 V. **A
  crashed owner leaves the DAC, and so the LED, as it was**: pi_api writes 0 V after any engine exit
  (SIGKILL included), at its own start-up and on its SIGTERM, from `~/rig/safe_state.json`; not covered
  are a SIGKILL of pi_api itself, a kernel hang, a board that stopped answering, and a leader where the
  device was never opened. The EEPROM (power-up value) is only ever written with 0 — a factory-fresh
  MCP4725 powers up at ~60 % LED. Task override: `devices: ir_led: {intensity_pct, on_during_session}`
  (`intensity_pct` is the Experiment tab's IR field, written at Deploy — see Experiment workflow;
  `on_during_session` YAML only). Data: five session scalars in `/ir_led`, `Session.ir_led` in the loaders. A rig needs
  the YAML block enabled and on the leader, a Deploy, and the bench bring-up. **Tested against a fake
  MCP4725 and in a headless browser only — nothing has run on a board or a Pi as of 2026-11-18.**
  `docs/IR_LED.md`; board handoff: `docs/assets/IRDriver_HANDOFF.md`.
- **Video remux happens at the Data-tab sync, never at the engine's exit** (2026-11-09). The controller's
  teardown has pi_api SIGKILL the engine 10 s after SIGTERM, so the exit-time ffmpeg remux was cut short
  on every recording over ~75 min (≥ ~6 GB at 10 Mbit/s): `video.h264` stayed next to a complete but
  never renamed `video.mp4.part`, and both were rsynced (11 cheddar sessions 2026-09-18..11-07, 77 GB of
  duplicates). Now `shared/leader_data.py consolidate` (run by Sync before the copy) remuxes, adopts a
  complete leftover `.part` and prunes leftovers; the inventory reports `n_raw_video`; rsync excludes
  `*.part`. `tools/repair_stranded_video.py` (dry run; `--apply`) does the same over the controller's
  copies. shepherd's `camera_fps` skips the first two samples of a recording: pi_api reports
  `camera_recording` ~0.5 s before the first frame, which faked a CRITICAL at the GO second.
- **Trial order is drawn at Deploy** (`shared/stim_generator.py` `build_block_trial_list`, no seed; the
  engine only replays the plan). Blocked tasks cycle `block_sequence` **in the listed order** — the block
  order is never shuffled, only the contrasts inside each block (per-block counts from the proportions:
  34/33/33 of 50 is 18/16/16). **Randomize blocks** is one shuffled list balanced over location ×
  contrast (2026-11-12): contrast totals by largest remainder, dealt around `block_sequence`, every entry
  and every entry × contrast cell within one trial of its exact share; `n_blocks × block_size` only sets
  the trial count. Before that date it shuffled the trials of the blocked plan, so a location's share was
  its share of the blocks: `ASD110_20261112_001` (3 blocks of 50 over `[80, -80]`) ran 100 trials at +80
  and 50 at −80. The Deploy log prints `Trials per location …` for every plan. Checks:
  `tools/test_trial_order.py`.
- **Pi 5 page-cache read fault (found 2026-11-12, gone with the kernel).** On `6.18.34+rpt-rpi-2712` the
  morbier and pecorino leaders returned wrong bytes from buffered reads once the page cache had to
  recycle pages: each damaged spot starts on a 16 KiB page boundary, is at most ~2.6 KiB long and holds
  bytes of another file. The disk and every `O_DIRECT` read were right, a second read was right again,
  and the kernel log shows nothing. rsync reads buffered, so a copy made then can be wrong and still
  verify by size, mtime and `--checksum`. Read test on fystyk, only with no session on that rig:
  `ssh vruser@<ip> 'python3 - <GB> 1200' < ~/pi_read_test/readtest.py` — morbier 75 of 102 files wrong,
  pecorino 196 of 1600 (186 after a plain reboot); on `6.18.39+rpt-rpi-2712`, the kernel cheddar already
  ran, 0 in three runs each (installed 2026-11-12: `sudo apt-get install --no-install-recommends
  linux-image-6.18.39+rpt-rpi-2712 linux-image-6.18.39+rpt-rpi-v8`, reboot). The followers (Pi 4) read
  correctly on either kernel. A new Pi 5 from the same image comes with the old kernel: run the read
  test before its first session. The kernel meta packages still name 6.18.34 and `apt upgrade` would
  bring a newer, untested kernel (6.18.60 on 2026-11-12): rerun the test after any kernel change. The
  Data tab's content check (above) no longer trusts a buffered read on any kernel. Rollback recipe:
  `docs/MULTI_RIG.md` "The Pi 5 kernel".
- Leader is on a small SD card — reclaim with `conda clean -a -y` / `pip cache purge`.
- Pis are firewall-gated off the institute WiFi. To install packages, run a proxy on the
  Controller (`python -m proxy --hostname 192.168.10.1 --port 8899`) and set
  `HTTPS_PROXY=http://192.168.10.1:8899` on the Pi. (2026-11-12: the morbier and pecorino leaders
  installed straight from the apt mirrors over WiFi, no proxy, and `proxy.py` is not in the `vrfarm`
  env on fystyk — `pip install proxy.py` first if a Pi is gated again.)
- **Never `netplan apply` or `netplan try` on fystyk.** Both restart NetworkManager, disconnect
  WiFi and flush addresses (observed: WiFi dropped ~4.5 s and rejoined a different SSID), and
  `try`'s auto-revert leaves the edited YAML on disk. Apply rig-link changes surgically — only files
  are rewritten, WiFi is never touched: `sudo netplan generate && sudo nmcli connection reload &&
  sudo nmcli connection up netplan-rig0`.
- **NetworkManager auto-creates a DHCP `Wired connection N`** for any ethernet port it has no
  profile for, bound to that port with autoconnect on. Delete it (`sudo nmcli connection delete
  "Wired connection N"`) *before* the new rig NIC gets a link, or it starts DHCP there; NM then
  remembers the MAC and doesn't recreate it. The installer's `00-installer-config.yaml` names
  `enp0s31f6` (MAC match + `set-name`, `dhcp4: true` since 2026-10-27) — keep it: that profile is
  what owns the onboard port, so NM never invents a `Wired connection N` for it.
- **Don't recable the switch during a session.** When the DAC first went in, the Follower's link
  dropped and the switch stopped delivering to the Leader's port for several minutes with its link
  up — no trace on either host, and not reproduced by a later DAC replug (~2 s recovery) or a switch
  power cycle (~35 s).
- A barrel-jack pull on the EVM has been observed to take out DLPC I2C as well as the light
  (L1 goes unreachable). Suite A documented the opposite — logic back-feeding through the Pi
  header while the room went dark — so do not assume either signature.

---

## Style / conventions

- **Git tracks only `*_template.yaml`** — one template per YAML kind, next to where the real
  files live (`rigs/_template.yaml`, `experiments/_template.yaml`,
  `controller/configs/controller_template.yaml`, `shepherd/config_template.yaml`,
  `display_calibration/_template/{geometry,intensity}/`, plus the mock rigs
  `rigs/_demo_template.yaml` / `_demo2_template.yaml`). Every real rig, task, calibration and
  settings YAML is gitignored and lives only on the controller, so back them up separately.

- UDP datagrams for all real-time Pi communication; REST (Flask) for management; SSE to browsers
- systemd for Pi process lifecycle (`vrfarm.service`, `displayd.service`, `pigpiod.service`)
- HDF5 for trial data, written incrementally per trial on the Leader
- All timestamps `time.time()` Unix seconds, NTP-synced
- Trial engine: imperative loop in `engine/leader.py`, tuned by task-YAML params
- `displayd/PROTOCOL.md` is the interface contract — update it in the same commit as the code
