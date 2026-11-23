"""
controller/experiment.py

The Experiment tab's backend: every route app/app.py had, now under /api/rigs/<rig>/... and
reading a RigState from the registry instead of module globals. Transfer and the folder
picker are gone (the Data tab owns data movement); `reset` is new (Ended -> connected,
which Transfer used to do as a side effect); the UDP listener is no longer started here
(controller/events.py opens it once for every rig).
"""
from __future__ import annotations
import base64
import math
import os
import tempfile
import threading
import time
from datetime import date, datetime
from pathlib import Path

import requests
import yaml
from flask import Blueprint, Response, g, jsonify, request

from shared.config import (load_task, save_task, make_session_id, register_session,
                           get_subject_history, photodiode_init_payload)
from shared.config import validate_opto, rig_opto_device, opto_init_payload
from shared.config import rig_ir_led_device, ir_led_init_payload, save_rig_atomic
from shared.config import load_rig as load_rig_file
from shared.mjpeg_relay import relay
from controller import settings
from controller.registry import registry, RigState
from controller.events import send_command, sse_response

ROOT = settings.ROOT

bp = Blueprint("experiment", __name__, url_prefix="/api/rigs/<rig>")


@bp.url_value_preprocessor
def _pull_rig(endpoint, values):
    g.rig_name = (values or {}).pop("rig", None)


@bp.before_request
def _require_loaded():
    """Every route except load_rig needs the rig in the registry."""
    if request.endpoint == "experiment.load_rig":
        return None
    try:
        g.rs = registry.get(g.rig_name)
    except KeyError:
        return jsonify({"ok": False, "error": f"rig '{g.rig_name}' is not loaded"}), 404
    return None


# ── helpers ──

def _upload_file(ip: str, port: int, local_path: str, remote_path: str):
    """Upload a file to a Pi via its REST API."""
    with open(local_path, "rb") as f:
        requests.post(f"http://{ip}:{port}/api/upload",
                      files={"file": f}, data={"path": remote_path}, timeout=10)


def _upload_task(rs: RigState, ip: str, port: int, remote_path: str):
    """Upload THIS rig's task config: the copy Deploy read back from the experiment file right
    after saving it (_save_task_file), not the file as it is on disk by now. The task YAML is
    shared by every rig that loads it and Deploy reaches this step tens of seconds after the save
    (code upload and pi_api restart come first): another rig's Save or Deploy of the same
    experiment in between would otherwise put that rig's values, camera and IR LED included, on
    this rig's leader."""
    fd, tmp = tempfile.mkstemp(prefix="vrfarm_task_", suffix=".yaml")
    os.close(fd)
    try:
        save_task(rs.task_config, tmp)
        _upload_file(ip, port, tmp, remote_path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


_task_file_lock = threading.Lock()   # one Save / Deploy at a time writes (and reads back) an experiment file


def _save_task_file(rs: RigState, path=None, reload: bool = False) -> str:
    """Save Experiment: stamp `last_saved` and write this rig's task config to its YAML (`path`
    for Save As). With reload the file is read back at once and takes the place of the copy in
    memory: Deploy's way, so what it ships is what the saved file holds. Returns the date."""
    path = path or rs.task_path
    today = date.today().isoformat()
    with _task_file_lock:
        rs.task_config["last_saved"] = today
        save_task(rs.task_config, path)
        if reload:
            loaded = load_task(path)
            if not isinstance(loaded, dict):
                raise ValueError(f"{Path(path).name} does not read back as an experiment")
            rs.task_config = loaded
    return today


def _session_dir(rs: RigState, root: Path) -> Path:
    """<root>/<subject>/<subject>_<date>/<session_id> — the same layout the Data tab syncs
    into, so plots saved at Go land alongside the data once it is synced."""
    subject_id = rs.session["subject_id"]
    date_str = rs.session["date"]
    return Path(root) / subject_id / f"{subject_id}_{date_str}" / rs.session_id


def _warp_path(rs: RigState) -> Path:
    """Per-rig warp map, display_calibration/<rig>/warp_map.npz."""
    from controller import calib_paths
    return calib_paths.warp_path(rs.name)


def _rig_model(rs: RigState):
    """The light model this rig renders with: the one baked into its controller-side warp map
    (the copy Generate Warp / Apply deployed), or identity when apply_warp is off / no warp."""
    import numpy as np
    from shared.stim_generator import light_model
    display_cfg = (rs.config or {}).get("devices", {}).get("display", {})
    wp = _warp_path(rs)
    if display_cfg.get("apply_warp", False) and wp.exists():
        return light_model(np.load(str(wp)))
    return light_model(None)


def _session_azimuths(block_seq) -> list:
    out = set()
    for az in (block_seq or []):
        try:
            out.add(abs(float(az)))
        except (TypeError, ValueError):
            pass
    return sorted(out) or [0.0]


def _task_dev(rs: RigState, name: str) -> dict:
    """The loaded experiment's `devices: <name>:` block ({} without one)."""
    d = ((rs.task_config or {}).get("devices") or {}).get(name)
    return d if isinstance(d, dict) else {}


_CAM_EXPOSURE_DEFAULTS = {"auto_exposure": True, "exposure_ms": 10, "gain": 1.0}


def _cam_exposure(rs: RigState, cam_cfg: dict, for_session: bool = False) -> dict:
    """Camera exposure/gain. Three places can hold a value: the Experiment tab's fields
    (rs.camera_override, pushed by the page on every change), the experiment YAML
    (`devices: camera:`, written from those fields by Deploy and Save Experiment) and the rig
    YAML. The preview follows the fields; the session's recording (for_session) takes what was
    deployed first, like every other task parameter."""
    layers = [rs.camera_override or {}, _task_dev(rs, "camera")]
    if for_session:
        layers.reverse()
    layers.append(cam_cfg or {})
    return {k: next((lay[k] for lay in layers if lay.get(k) is not None), default)
            for k, default in _CAM_EXPOSURE_DEFAULTS.items()}


def _ir_led_pct(rs: RigState, cfg: dict) -> float:
    """IR LED intensity for the camera preview: the Experiment tab's field (rs.ir_led_override),
    else the experiment YAML (`devices: ir_led: intensity_pct`), else the rig YAML. The session
    itself is the engine's: it reads the deployed experiment YAML, then the rig YAML."""
    for v in (rs.ir_led_override, _task_dev(rs, "ir_led").get("intensity_pct"),
              (cfg or {}).get("intensity_pct")):
        try:
            if v is not None:
                return min(100.0, max(0.0, float(v)))
        except (TypeError, ValueError):
            continue
    return 50.0


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


_RIG_CAM_FIELDS = {   # key -> (name in the Deploy log, a value the card can hold, how it is shown)
    "auto_exposure": ("auto exposure", lambda v: isinstance(v, bool), lambda v: "on" if v else "off"),
    "exposure_ms": ("exposure", lambda v: _is_num(v) and v > 0, lambda v: f"{v:g} ms"),
    "gain": ("gain", lambda v: _is_num(v) and v > 0, lambda v: f"{v:g}"),
}


def _rig_take_card_values(rig: dict, task: dict) -> tuple:
    """Deploy keeps the rig YAML current with the camera card: exposure / gain and IR LED
    intensity, as the experiment Deploy just saved carries them (`task`), replace the rig's own
    values where they differ, so Setup's cards and an experiment without these keys start from
    what this rig last deployed. Only for the devices the card shows on this rig (an enabled
    camera; a usable IR LED, rig_ir_led_device) and only for a value the card can hold; anything
    else is left alone with a warning. Changes `rig` in place, the caller writes the file.
    Returns (changed, notes, warnings); changed = {"camera": {...}, "ir_led": {"intensity_pct": v}}
    with only what differed."""
    devices = (rig or {}).get("devices") or {}
    changed, notes, warnings = {}, [], []

    def task_dev(name):
        d = ((task or {}).get("devices") or {}).get(name)
        return d if isinstance(d, dict) else {}

    def show(fmt, v):
        try:
            return fmt(v)
        except (TypeError, ValueError):
            return repr(v)

    cam = devices.get("camera")
    if isinstance(cam, dict) and cam.get("enabled"):
        want = task_dev("camera")
        for k, (label, valid, fmt) in _RIG_CAM_FIELDS.items():
            v, old = want.get(k), cam.get(k, _CAM_EXPOSURE_DEFAULTS[k])
            if v is None or (v == old and isinstance(v, bool) == isinstance(old, bool)):
                continue
            if not valid(v):
                warnings.append(f"camera {label} {v!r} in the experiment is not a usable value: "
                                f"the rig YAML keeps {show(fmt, old)}")
                continue
            cam[k] = v
            changed.setdefault("camera", {})[k] = v
            notes.append(f"camera {label} {show(fmt, old)} → {fmt(v)}")
    ir = rig_ir_led_device(rig)
    if ir is not None:
        v, old = task_dev("ir_led").get("intensity_pct"), ir.get("intensity_pct", 50)

        def pct(x):
            return f"{x:g} %"

        if v is None or (_is_num(old) and _is_num(v) and v == old):
            pass
        elif not (_is_num(v) and 0 <= v <= 100):
            warnings.append(f"IR LED intensity {v!r} in the experiment is not a value 0 to 100: "
                            f"the rig YAML keeps {show(pct, old)}")
        else:
            ir["intensity_pct"] = v
            changed["ir_led"] = {"intensity_pct": v}
            notes.append(f"IR LED {show(pct, old)} → {pct(v)}")
    return changed, notes, warnings


def _camera_ip(rs: RigState):
    return next((pi["ip"] for pi in rs.pis if "camera" in pi.get("devices", [])), None)


def _ir_led_preview(rs: RigState, on: bool):
    """The camera preview lights the IR illuminator and its stop switches it off, so the preview
    shows what the recording will. Returns an error string, or None — also when the rig has no
    usable IR LED (shared.config.rig_ir_led_device) or a session runs (the engine owns the LED)."""
    cfg = rig_ir_led_device(rs.config)
    if cfg is None or rs.phase == "running":
        return None
    ip = next((pi.get("ip") for pi in rs.pis if pi.get("role") == "leader"), None)
    if not ip:
        return None
    try:
        if on:
            # pi_api opens the device from this payload when Connect has not (or a pi_api
            # restart dropped it), and sets the intensity picked for this rig's preview
            r = requests.post(f"http://{ip}:{rs.api_port}/api/monitor_ir_led",
                              json={**ir_led_init_payload(cfg), "intensity_pct": _ir_led_pct(rs, cfg)},
                              timeout=10)
        else:
            r = requests.post(f"http://{ip}:{rs.api_port}/api/stop_monitor_ir_led", json={}, timeout=5)
        d = r.json()
        return None if d.get("ok") else str(d.get("error") or "IR LED did not respond")
    except Exception as e:
        return str(e)


def _fmt_hm(ms) -> str:
    """'1 hour, 15 minutes' from a duration in ms (for the session-start ETA)."""
    total_min = int(round((ms or 0) / 60000))
    h, m = divmod(total_min, 60)
    return f"{h} hour{'' if h == 1 else 's'}, {m} minute{'' if m == 1 else 's'}"


def _save_session_logs(rs: RigState):
    """Fetch engine logs from all Pis into logs/<rig>/engine_<session>.log, plus a copy into
    the session folder when one exists (one file per session, not one truncated file per rig)."""
    api_port = rs.api_port
    log_dir = ROOT / "logs" / rs.name
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"engine_{rs.session_id or 'unknown'}.log"
    lines = [f"# Rig: {rs.name}", f"# Session: {rs.session_id}",
             f"# Saved: {datetime.now().isoformat()}", ""]
    for pi in rs.pis:
        lines.append(f"── {pi['name']} ({pi['ip']}) ──")
        try:
            r = requests.get(f"http://{pi['ip']}:{api_port}/api/logs?n=500", timeout=5)
            lines.extend(r.json().get("lines", []))
        except Exception as e:
            lines.append(f"Error fetching logs: {e}")
        lines.append("")
    text = "\n".join(lines) + "\n"
    try:
        log_path.write_text(text)
    except OSError as e:
        print(f"[logs] could not write {log_path}: {e}")
    if rs.session_dir:
        try:
            Path(rs.session_dir).mkdir(parents=True, exist_ok=True)
            (Path(rs.session_dir) / "engine.log").write_text(text)
        except OSError:
            pass
    print(f"[logs] Engine logs saved to {log_path}")


def _register_session(rs: RigState) -> None:
    """Record the finished session in <data_root>/subjects/<subject>.json. Used to happen at
    Transfer; now at session end, so it no longer depends on syncing."""
    try:
        sess = rs.session or {}
        if not (rs.session_id and sess.get("subject_id")):
            return
        register_session(sess["subject_id"], rs.session_id, int(sess.get("session_num", 0) or 0),
                         str(sess.get("date", "")), rs.task_config or {},
                         settings.data_root() / "subjects",
                         n_trials_completed=len(rs.trials), notes=sess.get("notes", ""),
                         rig=rs.name)
    except Exception as e:
        rs.logger.warning(f"register_session failed: {e}")


def teardown_session(rs: RigState, reason: str) -> bool:
    """End-of-session teardown: stop the cameras, STOP the leader, kill the engine processes,
    save the logs, record the session, and mark it ended.

      reason "manual"      — the STOP button
      reason "session_end" — the leader reported the session finished by itself

    Idempotent: the first caller wins and later ones return False."""
    with rs.teardown_lock:
        if rs.phase != "running":
            return False
        rig = rs.config
        leader = rs.leader()
        api_port = rs.api_port

        # Stop camera recording first (so the video file is finalized). force=True: this is the
        # legitimate end-of-session stop, allowed to finalize a real session recording.
        for pi in rs.pis:
            if "camera" in pi.get("devices", []):
                try:
                    requests.post(f"http://{pi['ip']}:{api_port}/api/camera_preview_stop",
                                  json={"force": True}, timeout=10)
                except Exception:
                    pass

        send_command(leader["ip"], rig["network"]["command_port"], {"cmd": "STOP"})
        time.sleep(3)   # let the leader finalize (HDF5, metadata)

        def _kill_pi(ip):
            try:
                requests.post(f"http://{ip}:{api_port}/api/stop", json={}, timeout=15)
            except Exception:
                pass

        threads = [threading.Thread(target=_kill_pi, args=(pi["ip"],)) for pi in rs.pis]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=16)

        # Opto lines LOW whatever state the engine died in: a SIGKILLed engine (pi_api's 10 s
        # escalation) leaves a pin at its last level. A pin a live engine still owns is reported
        # busy, not forced.
        opto_cfg = rig_opto_device(rig)
        if opto_cfg and leader:
            try:
                requests.post(f"http://{leader['ip']}:{api_port}/api/opto_off",
                              json={"pins": opto_cfg.get("pins") or {},
                                    "gpiochip": opto_cfg.get("gpiochip", 0)}, timeout=5)
            except Exception:
                pass

        _save_session_logs(rs)
        rs.logger.info(f"STOP({reason}) session={rs.session_id} trials={len(rs.trials)}")
        if reason == "manual" and not rs.session_end_seen:
            rs.notify(f"⏹️ {rig['name']} — stopped, but no session_end came from the leader "
                      f"({rs.session_id})")
        rs.phase = "ended"
        _register_session(rs)
        return True


# ── rig lifecycle ──

@bp.route("/load_rig", methods=["POST"])
def load_rig():
    """Load (or re-read) the rig config into the registry and CONNECT: stop any running engine
    processes, release devices on all Pis and initialize each Pi's devices."""
    name = g.rig_name
    try:
        rs = registry.load(name)
    except FileNotFoundError as e:
        return jsonify({"ok": False, "error": str(e)}), 404
    except RuntimeError as e:
        return jsonify({"ok": False, "error": str(e)}), 409

    rs.deployed = False
    rs.phase = "setup"
    rs.trial_table = []
    rs.camera_override = {}   # the page seeds its camera / IR LED fields again and pushes them
    rs.ir_led_override = None

    rig = rs.config
    api_port = rs.api_port
    devices = rig.get("devices", {})
    pi_results = {}
    for pi in rs.pis:
        pname, ip = pi["name"], pi["ip"]
        try:
            requests.post(f"http://{ip}:{api_port}/api/stop", json={}, timeout=5)
        except Exception:
            pass
        try:
            requests.post(f"http://{ip}:{api_port}/api/release_devices", json={}, timeout=5)
        except Exception:
            pass
        try:
            r = requests.get(f"http://{ip}:{api_port}/api/status", timeout=3)
            pi_results[pname] = {"ok": True, "status": r.json()}
        except Exception as e:
            pi_results[pname] = {"ok": False, "error": str(e)}
            continue

        init_errors = []
        for dev_name in pi.get("devices", []):
            dev_cfg = devices.get(dev_name, {})
            if not dev_cfg.get("enabled", True):
                continue
            try:
                if dev_name == "display":
                    requests.post(f"http://{ip}:{api_port}/api/shutdown_display", json={}, timeout=5)
                    r = requests.post(f"http://{ip}:{api_port}/api/init_projector", json={}, timeout=35)
                    if not r.json().get("ok"):
                        init_errors.append(r.json().get(
                            "error", "Projector failed to initialize — is it powered on?"))
                elif dev_name == "lick_sensor":
                    r = requests.post(f"http://{ip}:{api_port}/api/init_lick", json={
                        "i2c_address": dev_cfg.get("i2c_address", "0x5A"),
                        "electrode": dev_cfg.get("electrode", 4),
                    }, timeout=10)
                    if not r.json().get("ok"):
                        init_errors.append(r.json().get("error", "Lick sensor failed — check I2C connection"))
                elif dev_name == "reward":
                    r = requests.post(f"http://{ip}:{api_port}/api/init_reward", json={
                        "pins": dev_cfg.get("pins", {"main": {"gpio": 18}}),
                    }, timeout=10)
                    if not r.json().get("ok"):
                        init_errors.append(r.json().get("error", "Reward valve failed — check GPIO pins/wiring"))
                elif dev_name == "camera":
                    r = requests.post(f"http://{ip}:{api_port}/api/init_camera", json={}, timeout=10)
                    if not r.json().get("ok"):
                        init_errors.append(r.json().get("error", "Camera not detected — check CSI cable"))
                elif dev_name == "photodiode":
                    # No follower_ip here: the experiment path verifies later, at leader-engine
                    # init, over UDP (the setup UI shut this display down at Load Rig).
                    r = requests.post(f"http://{ip}:{api_port}/api/init_photodiode",
                                      json=photodiode_init_payload(dev_cfg), timeout=10)
                    resp = r.json()
                    if not resp.get("ok"):
                        init_errors.append(resp.get("error", "Photodiode failed — check the GPIO pin/wiring"))
                elif dev_name == "encoder":
                    r = requests.post(f"http://{ip}:{api_port}/api/init_encoder", json={
                        "i2c_address": dev_cfg.get("i2c_address", "0x36"),
                        "i2c_bus": dev_cfg.get("i2c_bus", 1),
                        "wheel_diameter_cm": dev_cfg.get("wheel_diameter_cm", 15.0),
                        "sample_hz": dev_cfg.get("sample_hz", 100),
                    }, timeout=10)
                    if not r.json().get("ok"):
                        init_errors.append(r.json().get("error", "Encoder failed — check I2C 0x36 / magnet"))
                elif dev_name == "opto":
                    r = requests.post(f"http://{ip}:{api_port}/api/init_opto",
                                      json=opto_init_payload(dev_cfg), timeout=10)
                    if not r.json().get("ok"):
                        init_errors.append(r.json().get("error", "Opto failed — check the GPIO pins"))
                elif dev_name == "ir_led":
                    # DAC to 0 V, EEPROM to 0: the LED is OFF after Connect (the camera preview
                    # and the session switch it on)
                    r = requests.post(f"http://{ip}:{api_port}/api/init_ir_led",
                                      json=ir_led_init_payload(dev_cfg), timeout=10)
                    if not r.json().get("ok"):
                        init_errors.append(r.json().get(
                            "error", "IR LED failed — check the Qwiic cable / I2C 0x60"))
            except requests.exceptions.Timeout:
                init_errors.append(f"{dev_name}: timed out waiting for response")
            except requests.exceptions.ConnectionError:
                init_errors.append(f"{dev_name}: lost connection to Pi")
            except Exception as e:
                init_errors.append(f"{dev_name}: {e}")
        if init_errors:
            pi_results[pname] = {"ok": False, "error": "; ".join(init_errors)}

    all_pis_ok = bool(pi_results) and all(r["ok"] for r in pi_results.values())
    rs.pi_status = {n: {"ok": r["ok"], "api": r["ok"], "t": time.time()} for n, r in pi_results.items()}
    if all_pis_ok:
        rs.phase = "connected"
    rs.logger.info(f"CONNECT ok={all_pis_ok}")
    return jsonify({"ok": True, "rig": rs.config, "data_dir": str(settings.data_root()),
                    "pi_results": pi_results, "all_pis_ok": all_pis_ok})


@bp.route("/unload", methods=["POST"])
def unload():
    try:
        registry.unload(g.rig_name)
    except RuntimeError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    return jsonify({"ok": True})


@bp.route("/state")
def get_state():
    """Current state for UI polling — and, at page load, for resync after a refresh."""
    rs: RigState = g.rs
    s = rs.snapshot()
    s["rig"] = rs.name
    return jsonify(s)


@bp.route("/connect", methods=["POST"])
def connect():
    """Lightweight: check the Pi REST APIs are online (no device init)."""
    rs: RigState = g.rs
    api_port = rs.api_port
    results = {}
    for pi in rs.pis:
        try:
            r = requests.get(f"http://{pi['ip']}:{api_port}/api/status", timeout=3)
            results[pi["name"]] = {"ok": True, "status": r.json()}
        except Exception as e:
            results[pi["name"]] = {"ok": False, "error": str(e)}
    all_ok = bool(results) and all(r["ok"] for r in results.values())
    if all_ok and rs.phase == "setup":
        rs.phase = "connected"
    return jsonify({"results": results, "all_ok": all_ok})


@bp.route("/reset", methods=["POST"])
def reset():
    """After a session has ended: clear the run and return the rig to 'connected' (Transfer used
    to do this). The session fields stay so the operator can bump the session number and Deploy."""
    rs: RigState = g.rs
    if rs.phase == "running":
        return jsonify({"ok": False, "error": "session is running — STOP first"}), 409
    if rs.phase in ("ended", "deployed"):
        rs.phase = "connected"
    rs.deployed = False
    rs.trials.clear()
    rs.session_end_seen = False
    rs.session_dir = None
    rs.rt_hits_path = None
    return jsonify({"ok": True, **rs.snapshot()})


# ── task / session ──

@bp.route("/load_task", methods=["POST"])
def api_load_task():
    rs: RigState = g.rs
    data = request.json or {}
    task_name = data.get("task")
    task_path = settings.experiments_dir() / f"{task_name}.yaml"
    if not task_path.exists():
        return jsonify({"error": f"Task config not found: {task_path}"}), 404
    rs.task_config = load_task(task_path)
    rs.task_path = str(task_path)
    rs.deployed = False
    # Camera / IR LED values the experiment carries take the place of what was set by hand
    # before (the page does the same with its fields, then pushes them back)
    for k in _task_dev(rs, "camera"):
        rs.camera_override.pop(k, None)
    if _task_dev(rs, "ir_led").get("intensity_pct") is not None:
        rs.ir_led_override = None
    return jsonify({"task": rs.task_config})


@bp.route("/update_session", methods=["POST"])
def update_session():
    rs: RigState = g.rs
    data = request.json or {}
    rs.session = data
    rs.session_id = make_session_id(data["subject_id"], data["date"], int(data["session_num"]))
    rs.deployed = False
    return jsonify({"session_id": rs.session_id})


@bp.route("/update_task", methods=["POST"])
def update_task():
    """Merge task sections. Invalidates deploy. {"stimulus": {"size_deg": 4.0}, ...}"""
    rs: RigState = g.rs
    data = request.json or {}
    if rs.task_config is None:
        return jsonify({"error": "No task config loaded"}), 400
    for section, params in data.items():
        if isinstance(params, dict):
            if not isinstance(rs.task_config.get(section), dict):
                rs.task_config[section] = {}      # absent, or `section:` with nothing under it
            rs.task_config[section].update(params)
        else:
            rs.task_config[section] = params
    rs.deployed = False
    return jsonify({"ok": True})


@bp.route("/save_task", methods=["POST"])
def save_task_route():
    rs: RigState = g.rs
    if rs.task_config is None or not rs.task_path:
        return jsonify({"error": "No task config loaded"}), 400
    today = _save_task_file(rs)
    return jsonify({"ok": True, "last_saved": today})


@bp.route("/save_task_as", methods=["POST"])
def save_task_as_route():
    rs: RigState = g.rs
    if rs.task_config is None:
        return jsonify({"error": "No task config loaded"}), 400
    name = (request.json or {}).get("name", "").strip()
    if not name:
        return jsonify({"error": "No name provided"}), 400
    safe = "".join(c for c in name if c.isalnum() or c in "_-")
    if not safe:
        return jsonify({"error": "Invalid name"}), 400
    new_path = settings.experiments_dir() / f"{safe}.yaml"
    today = _save_task_file(rs, new_path)
    rs.task_path = str(new_path)
    return jsonify({"ok": True, "last_saved": today, "name": safe})


# ── deploy ──

@bp.route("/deploy", methods=["POST"])
def deploy():
    """Save the experiment, then upload code + configs, generate stims on the Leader and push
    them to the Follower(s). Deploy begins the way the Save button does: the task config (the
    page sent its fields through /update_task just before) is written to the experiment YAML,
    and Deploy goes on with that file as read back. The camera card's values in it (exposure /
    gain, IR LED intensity) also go into the rig YAML when it holds something else."""
    rs: RigState = g.rs
    if not rs.config or not rs.task_config or not rs.task_path:
        return jsonify({"error": "Config not loaded"}), 400
    if not rs.session_id:
        return jsonify({"error": "Session not configured"}), 400
    if rs.phase == "running":
        return jsonify({"error": "session is running"}), 409
    if not rs.try_busy("deploy"):
        return jsonify({"error": f"rig is busy ({rs.busy_kind})"}), 409
    steps = []
    wrote = {}     # what this Deploy saved, for the page: last_saved, task, rig_values
    try:
        wrote["last_saved"] = _save_task_file(rs, reload=True)
        wrote["task"] = rs.task_config
        steps.append(f"Saved experiment {Path(rs.task_path).name}; Deploy runs from the saved file")
    except Exception as e:
        rs.release_busy()
        rs.logger.error(f"DEPLOY failed session={rs.session_id} error=experiment save: {e}")
        return jsonify({"ok": False, "error": f"Could not save the experiment: {e}", "steps": steps})
    task = rs.task_config
    # Optogenetics: the one server-side task check. An opto-enabled task needs an enabled opto
    # device on this rig's leader, windows within the rig's cap and a sane pattern — refused
    # BEFORE anything is uploaded (the engine would refuse at START otherwise).
    opto_errors, opto_warnings = validate_opto(task, rs.config)
    if opto_errors:
        rs.release_busy()
        return jsonify({"ok": False, "error": "Opto: " + "; ".join(opto_errors), "steps": steps, **wrote}), 400
    # The rig YAML follows the camera card. Compared with the FILE as it is now (step 1 uploads
    # the file), and written before anything is uploaded.
    try:
        rig_file = load_rig_file(rs.path)
        rig_values, notes, warnings = _rig_take_card_values(rig_file, task)
        steps.extend("WARNING: " + w for w in warnings)
        if rig_values:
            save_rig_atomic(rig_file, rs.path)
            registry.reload_config(rs.name)
            wrote["rig_values"] = rig_values
            steps.append(f"Rig YAML updated ({rs.path.name}): " + ", ".join(notes))
            rs.logger.info(f"rig config saved by Deploy: {', '.join(notes)}")
    except Exception as e:
        rs.release_busy()
        rs.logger.error(f"DEPLOY failed session={rs.session_id} error=rig config save: {e}")
        return jsonify({"ok": False, "error": f"Could not update the rig YAML: {e}", "steps": steps, **wrote})
    rig = rs.config

    api_port = rs.api_port
    leader = rs.leader()
    followers = rs.followers()
    try:
        # 0. Upload code to Pis — the file list is shared/deploy_manifest.py.
        from shared.deploy_manifest import deploy_files
        for pi in rs.pis:
            for local_rel, remote_rel in deploy_files(pi["role"]):
                local = ROOT / local_rel
                if local.exists():
                    _upload_file(pi["ip"], api_port, str(local), remote_rel)
                else:
                    steps.append(f"WARNING: missing local file skipped: {local_rel}")
        steps.append("Uploaded code to all Pis")

        # 0b. Restart pi_api on all Pis so new code takes effect. Timed: the leader's shepherd
        #     gets the measured outage as its api_health grace period, so a Deploy doesn't page
        #     "pi_api not responding"; shepherd is restarted too, so the shepherd.py uploaded
        #     above is what runs (controller/pi_restart.py).
        from controller import pi_restart
        results, restart_steps = pi_restart.restart_timed(rs.pis, api_port, reload_shepherd=True)
        steps.extend(restart_steps)
        for pi in rs.pis:
            if not results[pi["name"]]["ok"]:
                raise RuntimeError(f"{pi['name']} did not come back after restart: {results[pi['name']]['error']}")
        steps.append("Restarted pi_api on all Pis")

        # 0c. Restart displayd on any Pi that runs it (new displayd/renderer code takes effect).
        for pi in rs.pis:
            try:
                r = requests.post(f"http://{pi['ip']}:{api_port}/api/restart_displayd", json={}, timeout=120)
                d = r.json() if r.ok else {}
                if d.get("skipped"):
                    continue
                steps.append(f"displayd restarted on {pi['name']} ({d.get('state', '?')})" if d.get("ok")
                             else f"WARNING: displayd restart failed on {pi['name']}: {d.get('error', r.status_code)}")
            except Exception as e:
                steps.append(f"WARNING: displayd restart error on {pi['name']}: {e}")

        # 0d. Confirm the projector is up on each follower.
        for fpi in followers:
            display_cfg = rig.get("devices", {}).get("display", {})
            if display_cfg.get("enabled", True) and "display" in fpi.get("devices", []):
                try:
                    r = requests.post(f"http://{fpi['ip']}:{api_port}/api/init_projector", json={}, timeout=35)
                    if r.json().get("ok"):
                        steps.append(f"Re-initialized projector on {fpi['name']}")
                    else:
                        steps.append(f"Projector re-init warning on {fpi['name']}: {r.json().get('error', '?')}")
                except Exception as e:
                    steps.append(f"Projector re-init failed on {fpi['name']}: {e}")

        # 1. Rig config to all Pis (under its own filename: pi_api sees rigs/<rig>.yaml)
        for pi in rs.pis:
            _upload_file(pi["ip"], api_port, str(rs.path), f"rigs/{rs.path.name}")
        steps.append("Uploaded rig config to all Pis")

        # 2. Task config to the Leader, then generate stims there (the light model rides in the
        #    Leader's copy of warp_map.npz).
        remote_task_path = f"experiments/{Path(rs.task_path).name}"
        _upload_task(rs, leader["ip"], api_port, remote_task_path)
        steps.append("Uploaded task config to Leader")
        r = requests.post(
            f"http://{leader['ip']}:{api_port}/api/generate_stims",
            json={"task_config": remote_task_path,
                  "session_id": rs.session_id,
                  "apply_warp": rig.get("devices", {}).get("display", {}).get("apply_warp", False),
                  "contrast_metric": rig.get("devices", {}).get("display", {}).get("contrast_metric", "weber")},
            timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"Stim generation failed (HTTP {r.status_code}): {r.text[:500]}")
        try:
            stim_result = r.json()
        except Exception:
            raise RuntimeError(f"Stim generation returned invalid response: {r.text[:500]}")
        if not stim_result.get("ok"):
            raise RuntimeError(f"Stim generation error: {stim_result.get('error', 'unknown')}")
        steps.append(f"Generated stims: {stim_result.get('n_trials', '?')} trials "
                     f"(intensity: {_rig_model(rs).name or 'none'})")

        # 3. NPZ from the Leader to the Follower(s)
        npz_remote = stim_result.get("npz_path", "")
        if npz_remote:
            r = requests.get(f"http://{leader['ip']}:{api_port}/api/download/{npz_remote}",
                             timeout=15, stream=True)
            tmp_npz = Path(tempfile.mktemp(suffix=".npz"))
            with open(tmp_npz, "wb") as f:
                for chunk in r.iter_content(8192):
                    f.write(chunk)
            for fpi in followers:
                try:
                    _upload_file(fpi["ip"], api_port, str(tmp_npz), f"stims/{rs.session_id}/stimuli.npz")
                    steps.append(f"Pushed stims to {fpi['name']}")
                except Exception as e:
                    steps.append(f"Push stims to {fpi['name']} FAILED: {e}")
            tmp_npz.unlink(missing_ok=True)

            # 4. Universal trial table (YAML) from the Leader
            yaml_remote = npz_remote.replace("stimuli.npz", "trials.yaml")
            try:
                r = requests.get(f"http://{leader['ip']}:{api_port}/api/download/{yaml_remote}", timeout=10)
                r.raise_for_status()
                table = yaml.safe_load(r.content)
                if not isinstance(table, list):
                    raise ValueError(f"Expected list, got {type(table).__name__}")
                rs.trial_table = table
                steps.append(f"Trial table: {len(table)} trials")
                from shared.stim_generator import opto_summary, plan_summary
                plan_line = plan_summary(table)       # trials per location x contrast, as planned
                if plan_line:
                    steps.append(plan_line)
                if (task.get("opto") or {}).get("enabled"):
                    n_opto = sum(1 for row in table if isinstance(row, dict) and row.get("opto"))
                    steps.append(opto_summary(task, n_opto, len(table)))
                    for w in opto_warnings:
                        steps.append("Opto WARNING: " + w)
            except Exception as e:
                print(f"Trial table download failed: {e}")
                rs.trial_table = []

        rs.deployed = True
        rs.phase = "deployed"
        rs.logger.info(f"DEPLOY ok session={rs.session_id} steps={len(steps)}")
        return jsonify({"ok": True, "steps": steps, **wrote})
    except Exception as e:
        rs.logger.error(f"DEPLOY failed session={rs.session_id} error={e}")
        return jsonify({"ok": False, "error": str(e), "steps": steps, **wrote})
    finally:
        rs.release_busy()


@bp.route("/correct_contrast", methods=["POST"])
def correct_contrast():
    """Clamp entered contrast fractions to the highest contrast EVERY session azimuth can show on
    this background (drive 1 at the dimmest of them), through the rig's light model."""
    rs: RigState = g.rs
    data = request.get_json(silent=True) or {}
    try:
        values = [float(v) for v in (data.get("values") or [])]
        bg = float(data.get("background_gray") or 0.0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid values or background_gray"}), 400
    metric = ((rs.config or {}).get("devices", {}).get("display", {})).get("contrast_metric", "weber")
    model = _rig_model(rs)
    azs = _session_azimuths(data.get("block_sequence") or [0.0])
    L_b = float(model.L_from_b(bg))
    ceiling = float(model.ceiling(azs, L_b, metric))
    corrected = [round(min(v, ceiling), 4) for v in values]
    note = (f"light model {model.name or 'identity'}"
            + (" — no background light, normalized contrast" if model.degenerate(L_b, metric) else ""))
    return jsonify({"ok": True, "corrected": corrected, "ceiling": round(ceiling, 4),
                    "metric": metric, "note": note})


def contrast_preview(rs: RigState, bg: float, values, azimuths) -> dict:
    """What a background brightness and a contrast list mean on this rig, for the readouts in the
    Setup and Experiment tabs (same function as stimulus generation: stimulus_for).
    Returns {calibration, unit, metric, bg_lux, ceiling, azimuths,
             stims: [{contrast, lux, drive_min, drive_max, clipped}]}
    Light is uniform by design, so bg_lux and each stimulus lux hold at every azimuth; the drive it
    takes varies, hence a min..max over `azimuths`."""
    from shared.stim_generator import stimulus_for
    model = _rig_model(rs)
    metric = ((rs.config or {}).get("devices", {}).get("display", {})).get("contrast_metric", "weber")
    bg = min(max(float(bg), 0.0), 1.0)
    azs = [abs(float(a)) for a in (azimuths or [0.0])]
    stims = []
    for v in values:
        per = [stimulus_for(model, float(v), bg, a, metric) for a in azs]
        stims.append({"contrast": float(v), "lux": per[0]["stim_lum"],
                      "drive_min": min(p["stim_drive"] for p in per),
                      "drive_max": max(p["stim_drive"] for p in per),
                      "clipped": any(p["clipped"] for p in per)})
    L_b = float(model.L_from_b(bg))
    return {"calibration": model.name or model.source or "identity", "unit": model.unit,
            "source": model.source, "metric": metric, "bg_lux": L_b, "azimuths": azs,
            "ceiling": float(model.ceiling(azs, L_b, metric)),
            "degenerate": bool(model.degenerate(L_b, metric)), "stims": stims}


@bp.route("/contrast_preview", methods=["POST"])
def contrast_preview_route():
    """{background_gray, values, block_sequence} -> contrast_preview over the session's azimuths."""
    rs: RigState = g.rs
    data = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, **contrast_preview(
            rs, data.get("background_gray") or 0.0, data.get("values") or [],
            _session_azimuths(data.get("block_sequence") or [0.0]))})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@bp.route("/trial_table")
def get_trial_table():
    return jsonify({"trials": g.rs.trial_table or []})


@bp.route("/drain_events", methods=["POST"])
def drain_events():
    return jsonify({"ok": True, "drained": g.rs.drain()})


# ── run ──

@bp.route("/go", methods=["POST"])
def go():
    """Start engine processes on the Pis, then send UDP START to the Leader."""
    rs: RigState = g.rs
    if not rs.deployed:
        return jsonify({"error": "Not deployed"}), 400
    if rs.phase == "running":
        return jsonify({"error": "already running"}), 409
    subj = (rs.session or {}).get("subject_id")
    other = registry.subject_in_use(subj, exclude=rs.name) if subj else None
    if other:
        return jsonify({"ok": False, "error": f"subject {subj} is already running on rig '{other}'"}), 409
    if not rs.try_busy("go"):
        return jsonify({"error": f"rig is busy ({rs.busy_kind})"}), 409
    try:
        return _go(rs)
    finally:
        rs.release_busy()


def _go(rs: RigState):
    rig = rs.config
    leader = rs.leader()
    followers = rs.followers()
    api_port = rs.api_port
    cmd_port = rig["network"]["command_port"]
    session = rs.session

    _body = request.get_json(silent=True) or {}
    save = _body.get("save", {})
    # Create the session data folder NOW under the controller's data root so the live plots
    # can be saved into it at end/stop; the Data tab later syncs the Pi's files into the same place.
    try:
        sdir = _session_dir(rs, settings.data_root())
        sdir.mkdir(parents=True, exist_ok=True)
        rs.session_dir = str(sdir)
        print(f"[go:{rs.name}] session dir: {sdir}")
    except Exception as e:
        print(f"[go:{rs.name}] could not create session dir: {e}")
        rs.session_dir = None
    rig_filename = rs.path.name
    task_filename = Path(rs.task_path).name
    steps = []

    # Live-RT temp file for this session (hit-trial RTs, appended by the demux).
    rs.rt_hits_path = os.path.join(tempfile.gettempdir(), f"vrfarm_rt_{rs.name}_{rs.session_id}.txt")
    try:
        with open(rs.rt_hits_path, "w") as f:
            f.write("# response_time_ms (hit trials)\n")
    except Exception as e:
        print(f"[go:{rs.name}] could not open RT temp file: {e}")
        rs.rt_hits_path = None

    # Stop leftover processes, release devices on all Pis
    for pi in rs.pis:
        try:
            requests.post(f"http://{pi['ip']}:{api_port}/api/stop", json={}, timeout=5)
        except Exception:
            pass
        try:
            r = requests.post(f"http://{pi['ip']}:{api_port}/api/release_devices", json={}, timeout=3)
            if r.status_code == 200:
                released = r.json().get("released", [])
                if released:
                    steps.append(f"Released devices on {pi['name']}: {', '.join(released)}")
        except Exception:
            pass

    # Projector up on followers, pi_api's display lease released
    for fpi in followers:
        for ep, to in (("shutdown_display", 3), ("init_projector", 35)):
            try:
                requests.post(f"http://{fpi['ip']}:{api_port}/api/{ep}", json={}, timeout=to)
            except Exception:
                pass

    # Follower engine(s)
    for fpi in followers:
        stim_path = f"/home/vruser/rig/stims/{rs.session_id}/stimuli.npz"
        try:
            r = requests.post(f"http://{fpi['ip']}:{api_port}/api/start",
                              json={"script": "follower",
                                    "args": ["--rig", f"/home/vruser/rig/rigs/{rig_filename}",
                                             "--stims", stim_path]}, timeout=10)
            res = r.json()
            if res.get("ok"):
                steps.append(f"Follower started on {fpi['name']} (pid {res.get('pid', '?')})")
            else:
                return jsonify({"ok": False, "error": f"Follower on {fpi['name']}: {res.get('error', 'unknown')}", "steps": steps})
        except Exception as e:
            return jsonify({"ok": False, "error": f"Failed to start follower on {fpi['name']}: {e}", "steps": steps})

    # Leader engine. Behavioral devices the user chose NOT to save -> --no-save.
    skip_save = [d for d in ("lick_sensor", "reward", "photodiode", "encoder", "opto")
                 if not save.get(d, True)]
    leader_args = [
        "--rig", f"/home/vruser/rig/rigs/{rig_filename}",
        "--task", f"/home/vruser/rig/experiments/{task_filename}",
        "--subject", session["subject_id"],
        "--date", session["date"],
        "--session-num", str(int(session["session_num"])),
        "--notes", session.get("notes", ""),
    ]
    if skip_save:
        leader_args += ["--no-save", ",".join(skip_save)]
        steps.append(f"Not saving: {', '.join(skip_save)}")
    try:
        r = requests.post(f"http://{leader['ip']}:{api_port}/api/start",
                          json={"script": "leader", "args": leader_args}, timeout=10)
        res = r.json()
        if res.get("ok"):
            steps.append(f"Leader started on {leader['name']} (pid {res.get('pid', '?')})")
        else:
            return jsonify({"ok": False, "error": f"Leader: {res.get('error', 'unknown')}", "steps": steps})
    except Exception as e:
        return jsonify({"ok": False, "error": f"Failed to start leader: {e}", "steps": steps})

    # Wait for the leader to finish device init ("Waiting for START command..."); surface its
    # error if it exits during init instead.
    leader_ready = False
    for _ in range(60):        # up to ~30 s
        time.sleep(0.5)
        try:
            st = requests.get(f"http://{leader['ip']}:{api_port}/api/status", timeout=3).json()
            lines = requests.get(f"http://{leader['ip']}:{api_port}/api/logs",
                                 params={"n": 80}, timeout=3).json().get("lines", [])
        except Exception:
            continue
        if any("Waiting for START" in ln for ln in lines):
            leader_ready = True
            break
        if not st.get("process_running"):
            err = next((ln for ln in reversed(lines)
                        if "cannot init" in ln.lower() or "Error" in ln or "Traceback" in ln),
                       (lines[-1] if lines else "leader exited during device init"))
            return jsonify({"ok": False, "error": f"Leader init failed — {err}", "steps": steps})
    if not leader_ready:
        steps.append("⚠️  Leader readiness not confirmed after 30 s — proceeding")

    # Camera: RECORD to disk if 'camera' is checked, else PREVIEW-only (livestream, no file).
    cam_cfg = rig.get("devices", {}).get("camera", {})
    save_camera = bool(save.get("camera", True))
    cam_recording = False
    if cam_cfg.get("enabled", False):
        video_dir = (rig.get("data") or {}).get("video_dir") or "/media/vruser/ssd/video"
        payload = {
            "resolution": cam_cfg.get("resolution", [1280, 720]),
            "fps": cam_cfg.get("fps", 50),
            "bitrate_mbps": cam_cfg.get("bitrate_mbps", 4),
            "h264_profile": cam_cfg.get("h264_profile", "main"),
            "gop_s": cam_cfg.get("gop_s", 5.0),
            "sensor_mode": cam_cfg.get("sensor_mode"),
            "bit_depth": cam_cfg.get("bit_depth"),
            "live_preset": cam_cfg.get("live_preset", "med"),
            **_cam_exposure(rs, cam_cfg, for_session=True),
        }
        if save_camera:
            payload.update({"session_id": rs.session_id, "video_dir": video_dir})
        else:
            payload["downsample"] = True
        for pi in rs.pis:
            if "camera" not in pi.get("devices", []):
                continue
            try:
                requests.post(f"http://{pi['ip']}:{api_port}/api/camera_preview_stop", json={}, timeout=5)
                r = requests.post(f"http://{pi['ip']}:{api_port}/api/camera_preview_start",
                                  json=payload, timeout=10)
                ok, err = False, f"HTTP {r.status_code}"
                try:
                    j = r.json()
                    ok, err = bool(j.get("ok")), j.get("error", err)
                except Exception:
                    pass
                if ok and save_camera:
                    cam_recording = True
                    steps.append(f"Camera recording on {pi['name']}")
                elif ok:
                    steps.append(f"Camera livestream (NOT saved) on {pi['name']}")
                elif save_camera:
                    warn = (f"⚠️  CAMERA NOT RECORDING on {pi['name']}: {err} — session runs "
                            f"WITHOUT video. Check the SSD / video_dir ({video_dir}).")
                    steps.append(warn)
                    rs.logger.warning(warn)
                else:
                    steps.append(f"⚠️  Camera livestream failed on {pi['name']}: {err}")
            except Exception as e:
                if save_camera:
                    warn = (f"⚠️  CAMERA NOT RECORDING on {pi['name']}: {e} — session runs "
                            f"WITHOUT video. Check the SSD / video_dir.")
                    steps.append(warn)
                    rs.logger.warning(warn)
                else:
                    steps.append(f"⚠️  Camera livestream failed on {pi['name']}: {e}")
            break
        print(f"[go:{rs.name}] Camera: {'recording' if cam_recording else ('livestream (not saved)' if not save_camera else 'FAILED — no video')}")

    time.sleep(1.5)
    # Whether this session should have video, for the leader's metadata and later the Data tab:
    # camera unchecked, or a recording that never started, means none is expected — not lost.
    camera_requested = bool(cam_cfg.get("enabled", False)) and save_camera
    send_command(leader["ip"], cmd_port, {"cmd": "START", "session_id": rs.session_id,
                                          "camera_requested": camera_requested, "camera_saved": cam_recording})
    steps.append("START command sent")

    rs.phase = "running"
    rs.trials.clear()
    rs.session_end_seen = False
    rs.logger.info(f"GO session={rs.session_id}")
    _now = time.time()
    _when = f" at {time.strftime('%H:%M', time.localtime(_now))}"
    _est_ms = _body.get("estimate_ms")
    if isinstance(_est_ms, (int, float)) and not isinstance(_est_ms, bool) and _est_ms > 0:
        _end = time.strftime('%H:%M', time.localtime(_now + _est_ms / 1000))
        _when += f" and estimated to end at {_end} (in {_fmt_hm(_est_ms)})"
    rs.notify(f"▶️ {rig['name']} — session started: "
              f"{session.get('subject_id', '?')} ({rs.session_id}){_when}")
    return jsonify({"ok": True, "steps": steps})


@bp.route("/stop", methods=["POST"])
def stop():
    teardown_session(g.rs, "manual")
    return jsonify({"ok": True})


@bp.route("/reward", methods=["POST"])
def manual_reward():
    rs: RigState = g.rs
    send_command(rs.leader()["ip"], rs.config["network"]["command_port"], {"cmd": "REWARD"})
    return jsonify({"ok": True})


@bp.route("/save_plots", methods=["POST"])
def save_plots():
    """Write the browser's live-plot PNGs into the session folder (created at Go)."""
    rs: RigState = g.rs
    req = request.get_json(silent=True) or {}
    plots = req.get("plots", {})
    sess_dir = rs.session_dir
    if not sess_dir:
        if not rs.session_id:
            return jsonify({"ok": False, "error": "No active session"}), 400
        sess_dir = str(_session_dir(rs, settings.data_root()))
    d = Path(sess_dir)
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return jsonify({"ok": False, "error": f"Cannot create {d}: {e}"}), 500
    written = []
    for name, dataurl in plots.items():
        if not isinstance(dataurl, str) or "," not in dataurl:
            continue
        try:
            raw = base64.b64decode(dataurl.split(",", 1)[1])
            safe = "".join(c for c in str(name) if c.isalnum() or c in "-_") or "plot"
            (d / f"{safe}.png").write_bytes(raw)
            written.append(f"{safe}.png")
        except Exception:
            pass
    return jsonify({"ok": True, "dir": str(d), "written": written})


@bp.route("/trials")
def get_trials():
    return jsonify(g.rs.trials)


@bp.route("/subject_history/<subject_id>")
def subject_history(subject_id):
    return jsonify(get_subject_history(subject_id, settings.data_root() / "subjects"))


@bp.route("/engine_logs")
def engine_logs():
    rs: RigState = g.rs
    n = request.args.get("n", 50, type=int)
    result = {}
    for pi in rs.pis:
        try:
            r = requests.get(f"http://{pi['ip']}:{rs.api_port}/api/logs?n={n}", timeout=3)
            result[pi["name"]] = r.json().get("lines", [])
        except Exception as e:
            result[pi["name"]] = [f"Error fetching logs: {e}"]
    return jsonify(result)


# ── camera ──

@bp.route("/camera_controls", methods=["POST"])
def camera_controls():
    """The Experiment tab's exposure/gain fields: kept for this rig's preview (rs.camera_override)
    and pushed to a running one. Deploy and Save Experiment write the page's values to the
    experiment YAML (`devices: camera:`); the recording starts with those (_cam_exposure).
    Refused once recording has started (phase 'running')."""
    rs: RigState = g.rs
    if rs.phase == "running":
        return jsonify({"ok": False, "error": "locked during recording"}), 409
    data = request.json or {}
    ov = {k: data[k] for k in ("auto_exposure", "exposure_ms", "gain") if k in data}
    rs.camera_override.update(ov)
    ip = _camera_ip(rs)
    if not ip:
        return jsonify({"ok": True, "stored": ov})
    try:
        r = requests.post(f"http://{ip}:{rs.api_port}/api/camera_controls", json=ov, timeout=5)
        return jsonify(r.json())
    except Exception as e:
        return jsonify({"ok": True, "stored": ov, "warn": str(e)})


@bp.route("/ir_led_level", methods=["POST"])
def ir_led_level():
    """The Experiment tab's IR LED intensity, {"intensity_pct": 0..100}: kept for this rig's
    camera preview (the next /camera_start lights the LED at it) and sent to the device pi_api
    holds, so a lit LED follows at once. Deploy and Save Experiment write the page's value to the
    experiment YAML (`devices: ir_led: intensity_pct`), which is what the engine reads at START.
    Refused during a session: the engine owns the LED."""
    rs: RigState = g.rs
    if rs.phase == "running":
        return jsonify({"ok": False, "error": "locked during a session"}), 409
    if rig_ir_led_device(rs.config) is None:
        return jsonify({"ok": False, "error": "this rig has no usable IR LED"}), 400
    try:
        pct = float((request.get_json(silent=True) or {}).get("intensity_pct"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "intensity_pct must be a number"}), 400
    if not 0 <= pct <= 100:           # a NaN fails this too
        return jsonify({"ok": False, "error": "intensity_pct must be 0..100"}), 400
    rs.ir_led_override = pct
    ip = next((pi.get("ip") for pi in rs.pis if pi.get("role") == "leader"), None)
    try:
        r = requests.post(f"http://{ip}:{rs.api_port}/api/device_set",
                          json={"name": "ir_led", "param": "intensity_pct", "value": pct}, timeout=5)
        d = r.json()
    except Exception as e:
        return jsonify({"ok": True, "stored": pct, "warn": str(e)})
    if d.get("ok"):
        return jsonify({"ok": True, "stored": pct, "state": d.get("state") or {}})
    err = str(d.get("error") or "IR LED did not respond")
    if r.status_code == 400 and "not initialized" in err:
        # pi_api holds no instance (nothing opened it since its last restart, as after a Deploy):
        # not a fault, the next preview opens the LED at the stored level
        return jsonify({"ok": True, "stored": pct,
                        "note": "LED not open on the Pi; the next preview lights it at this level"})
    return jsonify({"ok": True, "stored": pct, "warn": err})


@bp.route("/camera_start", methods=["POST"])
def camera_start():
    rs: RigState = g.rs
    cam_cfg = rs.config.get("devices", {}).get("camera", {})
    ip = _camera_ip(rs)
    if not ip:
        return jsonify({"ok": False, "error": "Camera not assigned"}), 400
    try:
        r = requests.post(f"http://{ip}:{rs.api_port}/api/camera_preview_start",
                          json={"resolution": cam_cfg.get("resolution", [1280, 720]),
                                "fps": cam_cfg.get("fps", 50),
                                "downsample": True,
                                "live_preset": cam_cfg.get("live_preset", "med"),
                                # the page calls this right after GO too: a camera that is not
                                # recording is reopened here, and must keep the deployed values
                                **_cam_exposure(rs, cam_cfg, for_session=(rs.phase == "running"))},
                          timeout=10)
        resp = r.json()
        if resp.get("ok"):
            err = _ir_led_preview(rs, True)       # the preview is lit like the recording
            if err:
                resp["ir_led_error"] = err
                rs.logger.info(f"IR LED not lit for the camera preview: {err}")
        return jsonify(resp)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@bp.route("/camera_stop", methods=["POST"])
def camera_stop():
    rs: RigState = g.rs
    if rs.phase == "running":
        return jsonify({"ok": True})      # never stop the session camera mid-run
    for pi in rs.pis:
        if "camera" in pi.get("devices", []):
            try:
                requests.post(f"http://{pi['ip']}:{rs.api_port}/api/camera_preview_stop", json={}, timeout=5)
            except Exception:
                pass
    err = _ir_led_preview(rs, False)
    if err:
        rs.logger.info(f"IR LED not switched off with the camera preview: {err}")
        return jsonify({"ok": True, "ir_led_error": err})
    return jsonify({"ok": True})


@bp.route("/camera_feed")
def camera_feed():
    rs: RigState = g.rs
    ip = _camera_ip(rs)
    if not ip:
        return "No camera", 400
    return Response(relay(f"http://{ip}:{rs.api_port}/api/camera_stream"),
                    mimetype="multipart/x-mixed-replace; boundary=frame")


@bp.route("/camera_reset", methods=["POST"])
def camera_reset():
    rs: RigState = g.rs
    ip = _camera_ip(rs)
    if not ip:
        return jsonify({"ok": False, "error": "Camera not assigned"}), 400
    try:
        r = requests.post(f"http://{ip}:{rs.api_port}/api/camera_reset", timeout=20)
        return jsonify(r.json()), r.status_code
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ── live events ──

@bp.route("/events")
def event_stream():
    return sse_response(g.rs)
