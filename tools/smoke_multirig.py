#!/usr/bin/env python3
"""
tools/smoke_multirig.py — two fake rigs on one machine, end to end, no Pi needed.

Starts two tools/mock_pi.py (rigs `demo` and `demo2` from rigs/, on different API and
command ports, both sending events to the controller's ONE UDP port) and controller/app.py,
then drives both rigs through connect -> task -> session -> deploy -> go and checks that:

  * each rig's live event stream carries only its own trials (demux by the `rig` field,
    since every mock sender is 127.0.0.1),
  * both sessions end on their own and the fleet view shows both `ended`,
  * `reset` returns both rigs to `connected`,
  * the camera card's values are task parameters: each rig's Deploy uploads its own experiment
    values (also when the other rig saved the same file in between), GO starts the camera with
    the deployed ones, and they are locked while a session runs,
  * a datagram nobody owns is counted under unknown senders instead of vanishing.

    conda activate vrfarm
    python tools/smoke_multirig.py            # ~30 s; exit code 0 on PASS

Options: --port 5055 (controller UI port), --n 6 (trials per rig), --keep (leave the
processes running afterwards so you can open the page).
"""
from __future__ import annotations
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
EVENT_PORT = 5592   # the scratch controller's event port — not 5571, where a real controller may listen

RIGS = [  # name, api port, command port  (must match rigs/demo.yaml and rigs/demo2.yaml)
    ("demo", 5080, 5572),
    ("demo2", 5081, 5582),
]


def _http(method, url, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


class Ctl:
    def __init__(self, port):
        self.base = f"http://127.0.0.1:{port}"

    def get(self, path, **kw):
        return _http("GET", self.base + path, **kw)

    def post(self, path, body=None, **kw):
        try:
            return _http("POST", self.base + path, body or {}, **kw)
        except urllib.error.HTTPError as e:
            return {"ok": False, "error": f"HTTP {e.code}: {e.read()[:200]!r}"}

    def rig(self, name, path, body=None, **kw):
        return self.post(f"/api/rigs/{name}{path}", body, **kw)


def wait_http(url, timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            urllib.request.urlopen(url, timeout=2).read()
            return True
        except Exception:
            time.sleep(0.3)
    return False


def sse_reader(url, sink: list, stop: threading.Event):
    """Collect SSE events from `url` into `sink` until `stop` is set."""
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            while not stop.is_set():
                line = r.readline()
                if not line:
                    break
                if line.startswith(b"data:"):
                    try:
                        sink.append(json.loads(line[5:].strip()))
                    except Exception:
                        pass
    except Exception as e:
        if not stop.is_set():
            sink.append({"type": "_sse_error", "error": str(e)})



def ensure_demo_rigs(root: Path) -> None:
    """rigs/demo.yaml and rigs/demo2.yaml (the mock rigs) are untracked like every real YAML;
    create them from rigs/_demo_template.yaml / _demo2_template.yaml when missing."""
    for name in ("demo", "demo2"):
        dst = root / "rigs" / f"{name}.yaml"
        if not dst.exists():
            shutil.copy(root / "rigs" / f"_{name}_template.yaml", dst)
            print(f"created rigs/{name}.yaml from rigs/_{name}_template.yaml")


def main():
    ensure_demo_rigs(ROOT)
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5055)
    ap.add_argument("--n", type=int, default=6)
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()

    scratch = Path(tempfile.mkdtemp(prefix="vrfarm_smoke_"))
    # Scratch settings: never read, rewrite or migrate the real controller/configs/controller.yaml,
    # and listen on EVENT_PORT so a controller already running on 5571 doesn't collide.
    settings_file = scratch / "controller.yaml"
    settings_file.write_text(f"ui_port: {args.port}\nevent_port: {EVENT_PORT}\n")
    env = dict(os.environ, VRFARM_SETTINGS=str(settings_file), VRFARM_DATA_DIR=str(scratch / "data"),
               PYTHONUNBUFFERED="1")
    logs = {}
    procs = []

    def spawn(name, argv, extra_env=None):
        e = dict(env, **(extra_env or {}))
        logs[name] = open(scratch / f"{name}.log", "w")
        p = subprocess.Popen(argv, cwd=str(ROOT), env=e, stdout=logs[name], stderr=subprocess.STDOUT)
        procs.append(p)
        return p

    failures = []

    def check(cond, msg):
        print(("  ok   " if cond else "  FAIL ") + msg)
        if not cond:
            failures.append(msg)

    try:
        for name, api_port, cmd_port in RIGS:
            spawn(f"mock_{name}", [PY, "tools/mock_pi.py"],
                  {"MOCK_RIG": name, "API_PORT": str(api_port), "CMD_PORT": str(cmd_port),
                   "EVENT_PORT": str(EVENT_PORT), "MOCK_N": str(args.n),
                   "MOCK_ITI": "0.4", "MOCK_TRIAL_S": "0.3"})
        # A scratch experiments folder with one task for both rigs: the test saves the task YAML,
        # which must never be one of the real experiments.
        edir = scratch / "experiments"
        edir.mkdir()
        task = "smoke_task"
        shutil.copy(ROOT / "experiments" / "_template.yaml", edir / f"{task}.yaml")
        spawn("controller", [PY, "controller/app.py", "--port", str(args.port), "--no-browser",
                             "--experiments-dir", str(edir)])

        ctl = Ctl(args.port)
        assert wait_http(ctl.base + "/api/rigs"), "controller did not come up"
        for name, api_port, _ in RIGS:
            assert wait_http(f"http://127.0.0.1:{api_port}/api/status"), f"mock {name} did not come up"
        print(f"controller on {ctl.base}, mocks up, scratch {scratch}")

        rigs = ctl.get("/api/rigs")["rigs"]
        names = {r["name"] for r in rigs}
        check({"demo", "demo2"} <= names, f"rigs listed: {sorted(names)}")

        import yaml
        today = date.today().strftime("%Y%m%d")
        # the camera card's values, one set per rig (what each page sends at Deploy)
        cam = {"demo": {"auto_exposure": False, "exposure_ms": 6.5, "gain": 2.5},
               "demo2": {"auto_exposure": False, "exposure_ms": 3.0, "gain": 4.0}}

        def mock_calls(api_port, endpoint):
            """What this rig's mock Pi was sent on an endpoint since the last look."""
            calls = _http("GET", f"http://127.0.0.1:{api_port}/api/_calls?clear=1")["calls"]
            return [c for c in calls if c.get("endpoint") == endpoint]

        # connect -> task -> session -> the camera card's values saved, per rig
        for i, (name, _, _) in enumerate(RIGS, start=1):
            print(f"[{name}] connect / task / session / save")
            r = ctl.rig(name, "/load_rig")
            check(r.get("all_pis_ok") is True, f"{name}: connect all_pis_ok ({r.get('error')})")
            r = ctl.rig(name, "/load_task", {"task": task})
            check("task" in r, f"{name}: task {task} loaded")
            r = ctl.rig(name, "/update_session",
                        {"subject_id": f"MOCK{i}", "date": today, "session_num": 1, "notes": "smoke"})
            check(r.get("session_id") == f"MOCK{i}_{today}_001", f"{name}: session id {r.get('session_id')}")
            r = ctl.rig(name, "/update_task", {"devices": {"camera": cam[name]}})
            r2 = ctl.rig(name, "/save_task")
            on_disk = (yaml.safe_load((edir / f"{task}.yaml").read_text()).get("devices") or {}).get("camera")
            check(r.get("ok") and r2.get("ok") and on_disk == cam[name],
                  f"{name}: camera values saved in the experiment YAML ({on_disk})")
            r = ctl.rig(name, "/ir_led_level", {"intensity_pct": 40})
            check("HTTP 400" in str(r.get("error")), f"{name}: no IR LED on this rig, the level is refused")

        # deploy, per rig: the experiment file now holds demo2's values (it saved last)
        for name, api_port, _ in RIGS:
            print(f"[{name}] deploy")
            mock_calls(api_port, "")
            r = ctl.rig(name, "/deploy", timeout=180)
            check(r.get("ok") is True, f"{name}: deploy ({r.get('error')})")
            plan = [s for s in r.get("steps") or [] if str(s).startswith("Trials per location")]
            check(len(plan) == 1, f"{name}: Deploy log counts the plan per location ({plan})")
            up = [c for c in mock_calls(api_port, "upload") if c.get("path") == f"experiments/{task}.yaml"]
            sent = ((yaml.safe_load(up[0]["text"]) if len(up) == 1 else {}).get("devices") or {}).get("camera")
            check(sent == cam[name], f"{name}: Deploy uploaded this rig's own camera values ({sent})")
            # a change after Deploy is not what the session records with
            r = ctl.rig(name, "/camera_controls", {"auto_exposure": False, "exposure_ms": 9, "gain": 1})
            check(r.get("ok") is True, f"{name}: exposure change before GO accepted")

        fleet = ctl.get("/api/fleet")["rigs"]
        check(all(fleet[n]["phase"] == "deployed" for n, _, _ in RIGS), "fleet shows both deployed")

        # live streams first, then GO on both
        stop = threading.Event()
        streams = {}
        threads = []
        for name, _, _ in RIGS:
            streams[name] = []
            t = threading.Thread(target=sse_reader, args=(f"{ctl.base}/api/rigs/{name}/events", streams[name], stop),
                                 daemon=True)
            t.start()
            threads.append(t)
        time.sleep(0.5)
        for name, api_port, _ in RIGS:
            mock_calls(api_port, "")
            r = ctl.rig(name, "/go", {"save": {}, "estimate_ms": 0}, timeout=90)
            check(r.get("ok") is True, f"{name}: go ({r.get('error')})")
            started = [c.get("json") or {} for c in mock_calls(api_port, "camera_preview_start")]
            got = {k: started[0].get(k) for k in cam[name]} if len(started) == 1 else None
            check(got == cam[name], f"{name}: GO starts the camera with the deployed values ({got})")
        fleet = ctl.get("/api/fleet")["rigs"]
        check(all(fleet[n]["phase"] == "running" for n, _, _ in RIGS), "fleet shows both running")
        for name, api_port, _ in RIGS:
            r = ctl.rig(name, "/camera_controls", {"auto_exposure": True})
            r2 = ctl.rig(name, "/ir_led_level", {"intensity_pct": 40})
            check("HTTP 409" in str(r.get("error")) and "HTTP 409" in str(r2.get("error")),
                  f"{name}: exposure and IR LED level are locked during the session")
            # the page's own camera start can arrive during the session (its restart after a
            # Deploy, a camera reset): it reopens a camera that is not recording
            mock_calls(api_port, "")
            r = ctl.rig(name, "/camera_start", {})
            started = [c.get("json") or {} for c in mock_calls(api_port, "camera_preview_start")]
            got = {k: started[0].get(k) for k in cam[name]} if len(started) == 1 else None
            check(r.get("ok") is True and got == cam[name],
                  f"{name}: a camera start during the session keeps the deployed values ({got})")

        # wait for both natural ends
        deadline = time.time() + args.n * 1.2 + 25
        while time.time() < deadline:
            fleet = ctl.get("/api/fleet")["rigs"]
            if all(fleet[n]["phase"] == "ended" for n, _, _ in RIGS):
                break
            time.sleep(0.5)
        fleet = ctl.get("/api/fleet")["rigs"]
        check(all(fleet[n]["phase"] == "ended" for n, _, _ in RIGS),
              "both sessions ended by themselves " + str({n: fleet[n]["phase"] for n, _, _ in RIGS}))
        time.sleep(1.0)
        stop.set()

        for name, _, _ in RIGS:
            evs = streams[name]
            trials = [e for e in evs if e.get("type") == "trial"]
            foreign = [e for e in evs if e.get("rig") not in (name, None)]
            check(len(trials) == args.n, f"{name}: {len(trials)} trial events on its stream (expected {args.n})")
            check(not foreign, f"{name}: no events from another rig on its stream ({len(foreign)} foreign)")
            check(all(e.get("_demux") == "rig_field" for e in trials),
                  f"{name}: routed by the rig field (mocks share 127.0.0.1)")
            check(fleet[name]["n_trials"] == args.n, f"{name}: fleet n_trials={fleet[name]['n_trials']}")
            check(any(e.get("type") == "session_end" for e in evs), f"{name}: session_end seen")

        # reset -> connected
        for name, _, _ in RIGS:
            r = ctl.rig(name, "/reset")
            check(r.get("ok") and r.get("phase") == "connected", f"{name}: reset -> {r.get('phase')}")

        # unknown sender: a datagram claiming a rig nobody loaded
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.sendto(json.dumps({"type": "trial", "rig": "nobody", "t": time.time()}).encode(),
                 ("127.0.0.1", EVENT_PORT))
        s.close()
        time.sleep(0.5)
        unk = ctl.get("/api/fleet")["unknown_senders"]
        check("127.0.0.1" in unk and unk["127.0.0.1"]["count"] >= 1,
              f"unknown sender counted: {unk}")

        # subject index written at session end, with the rig name
        subj = scratch / "data" / "subjects" / f"MOCK1.json"
        ok = subj.exists() and json.loads(subj.read_text())["sessions"][-1].get("rig") == "demo"
        check(ok, f"subject index written at session end with rig name ({subj})")

    except Exception as e:
        failures.append(f"exception: {e}")
        print("  EXC  ", e)
    finally:
        if args.keep and not failures:
            print(f"--keep: processes left running (controller {ctl.base}); logs in {scratch}")
        else:
            for p in procs:
                try:
                    p.terminate()
                except Exception:
                    pass
            for p in procs:
                try:
                    p.wait(timeout=5)
                except Exception:
                    p.kill()
        for f in logs.values():
            f.close()

    if failures:
        print(f"\nFAIL ({len(failures)}):")
        for f in failures:
            print("  -", f)
        print(f"logs: {scratch}")
        sys.exit(1)
    print("\nPASS")


if __name__ == "__main__":
    main()
