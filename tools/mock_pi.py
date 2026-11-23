#!/usr/bin/env python
"""
tools/mock_pi.py — a fake Pi + fake leader on localhost, for exercising the experiment
UI end-to-end WITHOUT real hardware. Built to test the Slack notifications (dev-slack
branch), but it also drives the live plots so it's a general dry-run harness.

Run it alongside the controller, using the `demo` rig:

    export VRFARM_SLACK_WEBHOOK=...     # else notify() is a silent no-op
    python tools/mock_pi.py            # this fake Pi:  HTTP :5080  + UDP :5572
    python app/app.py                  # the real controller (on the MERGED dev-slack branch)

Then in the browser: rig = demo → Load Rig → Deploy → Go. The mock answers every pi_api
call as OK so Deploy/Go succeed, and on the Go "START" command it plays a scripted session
over UDP that honours the ITI (real countdown between trials) and drives the live plots.

The four Slack messages:
  • ▶️  session started       → automatic on Go (fired by the controller's go())
  • ✅  session ended         → let a MOCK_END=end run finish
  • ⏹️  stopped-no-session_end → press Stop mid-run (we then send NO session_end)
  • ⏱️  global timeout        → MOCK_END=timeout : dry trials, aborts mid-session after
                                MOCK_DRY trials (global_timeout → session_end), like the real engine

Env: MOCK_N=8  MOCK_ITI=2.5  MOCK_TRIAL_S=1.0  MOCK_END=end|timeout  MOCK_DRY=3  MOCK_RIG=<name>
     API_PORT=5080  API_HOST=127.0.0.1  EVENT_PORT=5571  CMD_PORT=5572  CTRL_HOST=127.0.0.1
"""
import json
import os
import socket
import threading
import time

import yaml
from flask import Flask, Response, jsonify, request

API_PORT = int(os.environ.get("API_PORT", 5080))
API_HOST = os.environ.get("API_HOST", "127.0.0.1")     # bind address (a second mock Pi: 127.0.0.2)
EVENT_PORT = int(os.environ.get("EVENT_PORT", 5571))   # controller listens here
CMD_PORT = int(os.environ.get("CMD_PORT", 5572))       # we listen here for START / STOP
N = int(os.environ.get("MOCK_N", 8))                   # trials in the fake session
ITI_S = float(os.environ.get("MOCK_ITI", 2.5))         # ITI: shown AND actually waited (real countdown)
TRIAL_S = float(os.environ.get("MOCK_TRIAL_S", 1.0))   # stim/response phase length per trial
END_MODE = os.environ.get("MOCK_END", "end")           # "end" (normal) or "timeout" (global abort)
DRY_N = int(os.environ.get("MOCK_DRY", 3))             # timeout mode: abort after this many dry trials
CTRL_HOST = os.environ.get("CTRL_HOST", "127.0.0.1")
MOCK_RIG = os.environ.get("MOCK_RIG", "")                # rig name stamped on every event (multi-rig demux)

app = Flask(__name__)
_stop = threading.Event()       # set when the controller sends STOP
_running = threading.Event()    # a session is currently playing

# A fake universal trial table (so the controller/UI get a real N-trial plan — the raster
# y-axis then shows the full planned count and ITI/estimate timers match).
# Keys must match the real table in shared/stim_generator.py ("az"/"alt", not "stim_az") —
# the UI's go/no-go prediction reads trialTable[i].az, and a mismatch silently disables it.
TRIALS = [{"trial": i, "block": 0, "iti_s": ITI_S, "prestim_s": 0.3, "poststim_s": 0.5,
           "duration_s": max(0.5, TRIAL_S), "az": 30.0 if (i % 3) else 90.0, "alt": 0.0,
           "contrast": 0.5, "corr_contrast": 0.5, "level": 1, "opto": (i % 4 == 0)}
          for i in range(N)]


# ── fake pi_api: answer OK to everything the controller asks ──

# What the controller sent, for the tests: every POST with its JSON body, and for an upload its
# destination path plus the text of an experiment YAML or the `devices:` block of a rig YAML (not
# its text: a rig YAML carries the Slack webhook). GET /api/_calls; ?clear=1 empties the list
# afterwards. The last 500 are kept.
_calls = []
_calls_lock = threading.Lock()


@app.before_request
def _record_call():
    if request.method != "POST" or not request.path.startswith("/api/"):
        return
    entry = {"t": time.time(), "endpoint": request.path[len("/api/"):]}
    body = request.get_json(silent=True)
    if body is not None:
        entry["json"] = body
    f = request.files.get("file")
    if f is not None:
        entry["path"] = request.form.get("path", f.filename)
        if str(entry["path"]).startswith(("experiments/", "rigs/")):
            text = f.read().decode("utf-8", "replace")
            f.seek(0)
            if str(entry["path"]).startswith("experiments/"):
                entry["text"] = text
            else:
                try:
                    import yaml
                    entry["devices"] = (yaml.safe_load(text) or {}).get("devices")
                except Exception as e:
                    entry["devices"] = f"unreadable: {e}"
    with _calls_lock:
        _calls.append(entry)
        del _calls[:-500]


@app.route("/api/_calls", methods=["GET"])
def calls():
    with _calls_lock:
        out = list(_calls)
        if request.args.get("clear"):
            _calls.clear()
    return jsonify({"ok": True, "calls": out})


@app.route("/api/generate_stims", methods=["POST"])
def generate_stims():
    sid = (request.get_json(silent=True) or {}).get("session_id", "demo")
    return jsonify({"ok": True, "n_trials": N, "npz_path": f"stims/{sid}/stimuli.npz"})


@app.route("/api/download/<path:p>", methods=["GET"])
def download(p):
    if p.endswith("trials.yaml"):
        return Response(yaml.safe_dump(TRIALS), mimetype="text/yaml")
    return Response(b"", mimetype="application/octet-stream")   # empty NPZ; controller only relays it


@app.route("/api/status", methods=["GET"])
def status():
    # process_running mirrors the real pi_api: the controller's GO refuses to send START if the
    # "engine" is not running, and reads the log for the leader's ready line (below).
    return jsonify({"ok": True, "role": "leader", "running": _running.is_set(),
                    "process_running": True, "camera_recording": False, "hostname": f"mock-{MOCK_RIG or 'pi'}"})


@app.route("/api/logs", methods=["GET"])
def logs():
    return jsonify({"ok": True, "lines": ["[mock-pi] fake leader — no real engine",
                                          "Waiting for START command..."]})


@app.route("/api/<path:endpoint>", methods=["GET", "POST"])
def catchall(endpoint):
    print(f"[mock-pi] {request.method} /api/{endpoint} -> ok")
    return jsonify({"ok": True, "pid": 4242, "lines": [], "files": []})


# ── UDP fake leader: play a scripted session on START ──

def _send(sock, evt):
    evt.setdefault("t", time.time())
    if MOCK_RIG:
        evt.setdefault("rig", MOCK_RIG)
    sock.sendto(json.dumps(evt).encode(), (CTRL_HOST, EVENT_PORT))


def _sleep_stopaware(dur):
    """Sleep `dur` seconds, returning False early if a STOP arrived."""
    end = dur
    slept = 0.0
    while slept < end and not _stop.is_set():
        time.sleep(0.05); slept += 0.05
    return not _stop.is_set()


def play_session(session_id):
    if _running.is_set():
        return
    _running.set(); _stop.clear()
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    timeout_mode = (END_MODE == "timeout")
    try:
        _send(out, {"type": "experiment_start"})
        completed = 0
        aborted = False
        for i in range(N):
            if _stop.is_set():
                break
            tr = TRIALS[i]
            az = tr["az"]        # table key; the trial EVENT below still uses stim_az, like leader.py
            # ITI — send iti_start, then actually WAIT the ITI so the UI countdown runs (and the
            # approaching-stim preview slides in) instead of jumping straight to the trial.
            _send(out, {"type": "iti_start", "trial": i, "duration": ITI_S})
            if not _sleep_stopaware(ITI_S):
                break
            _send(out, {"type": "trial_start", "trial": i})
            t_on = time.time()
            _send(out, {"type": "stim", "on": True, "trial": i, "az": az})
            if tr.get("opto"):   # optogenetic light leading the stimulus by 100 ms (raster band + table column)
                _send(out, {"type": "opto", "on": True, "t": t_on - 0.1, "t_off": t_on + 0.4, "pin": "laser",
                            "trial": i, "anchor": "stim_onset", "source": "pred"})
            # timeout mode → dry trials (no licks) so it mimics the real dry-streak abort
            responded = (not timeout_mode) and (i % 3) != 0 and (i % 4) != 0
            rt = 0.6 + 0.25 + (i % 5) * 0.13                   # within the response window
            if responded:
                _send(out, {"type": "lick", "t": t_on + rt})
                if i % 2:
                    _send(out, {"type": "lick", "t": t_on + rt + 0.25})
                _send(out, {"type": "reward", "on": True, "pulse_ms": 30, "t": t_on + rt + 0.05})
            if not _sleep_stopaware(TRIAL_S):
                break
            _send(out, {"type": "stim", "on": False, "trial": i, "t": t_on + tr["duration_s"]})
            _send(out, {"type": "trial", "trial_num": i, "stim_az": az, "contrast": tr["contrast"],
                        "outcome": "hit" if responded else "miss", "reward_type": "operant",
                        "rt_ms": round(rt * 1000) if responded else None,
                        "resp_licks": (1 if responded else 0), "level": 1, "adaptive_state": 1,
                        "opto": bool(tr.get("opto")), "opto_rel_ms": (-100.0 if tr.get("opto") else None)})
            completed += 1
            # Global timeout: abort mid-session after DRY_N dry trials (matches the engine:
            # publish global_timeout, then finalize → session_end).
            if timeout_mode and completed >= DRY_N:
                _send(out, {"type": "global_timeout", "trial": i, "n_dry": completed,
                            "phases": ["prestim", "stim", "poststim", "iti"]})
                print(f"[mock-pi] global_timeout after {completed} dry trials (tests ⏱️ + mid-session abort)")
                aborted = True
                break

        if _stop.is_set():
            print("[mock-pi] STOP received mid-session — NOT sending session_end (tests ⏹️)")
        else:
            _send(out, {"type": "session_end", "n_completed": completed, "n_planned": N})
            tag = "⏱️→✅ (aborted)" if aborted else "✅"
            print(f"[mock-pi] sent session_end {completed}/{N} (tests {tag})")
    finally:
        out.close(); _running.clear()


def cmd_listener():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", CMD_PORT))
    print(f"[mock-pi] listening for START/STOP on UDP :{CMD_PORT}")
    while True:
        data, _ = sock.recvfrom(4096)
        try:
            msg = json.loads(data)
        except Exception:
            continue
        cmd = msg.get("cmd")
        print(f"[mock-pi] cmd received: {cmd}")
        if cmd == "START":
            threading.Thread(target=play_session, args=(msg.get("session_id"),), daemon=True).start()
        elif cmd == "STOP":
            _stop.set()


if __name__ == "__main__":
    threading.Thread(target=cmd_listener, daemon=True).start()
    print(f"[mock-pi] fake pi_api on http://{API_HOST}:{API_PORT}  (use rig=demo)  "
          f"N={N} iti={ITI_S}s trial={TRIAL_S}s end={END_MODE}"
          + (f" dry={DRY_N}" if END_MODE == "timeout" else ""))
    app.run(host=API_HOST, port=API_PORT, threaded=True)
