#!/usr/bin/env python3
"""Fake relay for fx supervised-runs tests (Task 1+).

Accepts the real relay flags (--brief --cd --model --read-only --session
--lane --timeout --out-dir, --effort/--variant; agy: --print-timeout and
--conversation instead of --session) and writes the real relay's
files into --out-dir: argv.json, relay.pid, events.jsonl, result.json,
final.txt (plus stderr.txt). Behaviour comes from FAKE_RELAY_MODE:

  done       events, then result.json completed, exit 0 (sleeps 5 s so the
             run record can be inspected while the relay is still alive)
  dead       exits 1 with no result.json
  failed     result.json status failed ("boom"), exit 1
  silent     sleeps, writes no events.jsonl
  reconnect  {"type":"error","message":"Reconnecting... 2/5 (stream disconnected ...)"} every 100 ms
  busy       normal progress events, never finishes
  limit      an error event "You've hit your usage limit. ...", then sleeps (no result.json)
  output     writes $FAKE_RELAY_OUTPUT (JSON) once, then idles with no
             result.json (stays alive); FAKE_RELAY_OUTPUT_INVALID=1 writes
             non-JSON; FAKE_RELAY_OUTPUT_REWRITE=1 rewrites it every 0.5 s
  toolread   normal run whose tool-output events mention usage-limit/quota/
             reconnect words, then result.json completed, exit 0
  grandchild spawns a detached (own-session) sleeper, writes grandchild.pid;
             with FAKE_RELAY_EXIT_EARLY=1 it writes result.json completed and
             exits, leaving the grandchild behind

With FAKE_RELAY_GARBAGE=1 it appends non-UTF-8 partial bytes as the last
events.jsonl line. Run via FX_RELAY_CMD="<python> tests/fake_relay.py".
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time


def emit(out, obj):
    with open(os.path.join(out, "events.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(obj) + "\n")


def rest(out, total):
    """Sleep, but exit early once the run dir is gone (test teardown). This
    bounds leaked sleepers where the test process cannot kill by pid."""
    end = time.time() + total
    while time.time() < end:
        if not os.path.isdir(out):
            return False
        time.sleep(0.2)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--brief")
    ap.add_argument("--cd")
    ap.add_argument("--model")
    ap.add_argument("--read-only", action="store_true")
    ap.add_argument("--session")
    ap.add_argument("--conversation")
    ap.add_argument("--lane")
    ap.add_argument("--timeout")
    ap.add_argument("--print-timeout")
    ap.add_argument("--out-dir")
    ap.add_argument("--effort")
    ap.add_argument("--variant")
    a = ap.parse_args()
    # Only fx's agy runs carry --print-timeout. Like the real relays: agy's
    # knows only --conversation, the others only --session (issue #108).
    wrong = "session" if a.print_timeout else "conversation"
    if getattr(a, wrong) is not None:
        print(f"relay: unknown option: --{wrong}", file=sys.stderr)
        return 2
    out = a.out_dir or os.getcwd()
    os.makedirs(out, exist_ok=True)
    flags = {k: v for k, v in vars(a).items() if v is not None and v is not False}
    with open(os.path.join(out, "argv.json"), "w", encoding="utf-8") as f:
        json.dump({"argv": sys.argv[1:], "flags": flags}, f, indent=1, sort_keys=True)
    with open(os.path.join(out, "relay.pid"), "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    open(os.path.join(out, "stderr.txt"), "w", encoding="utf-8").write("")
    if os.environ.get("FAKE_RELAY_PRINT_GH_ENV"):
        # Prove exact inheritance without writing a credential to the relay log.
        print(json.dumps({k: hashlib.sha256(os.environ[k].encode()).hexdigest()
                          for k in ("GH_TOKEN", "GITHUB_TOKEN") if k in os.environ}), flush=True)
    mode = os.environ.get("FAKE_RELAY_MODE", "done")

    def result_payload(base):
        if a.read_only:
            base["readOnly"] = True
        if os.environ.get("FAKE_RELAY_STARTED_AT"):
            base["startedAt"] = os.environ["FAKE_RELAY_STARTED_AT"]
        if os.environ.get("FAKE_RELAY_FINISHED_AT"):
            base["finishedAt"] = os.environ["FAKE_RELAY_FINISHED_AT"]
        return base

    def garbage():
        if os.environ.get("FAKE_RELAY_GARBAGE"):
            with open(os.path.join(out, "events.jsonl"), "ab") as f:
                f.write(b'\xff\xfe{"type": "partial"')

    if mode == "silent":
        rest(out, 300)
        return 0
    if mode == "reconnect":
        for _ in range(3000):
            if not os.path.isdir(out):
                return 0
            emit(out, {"type": "error",
                       "message": "Reconnecting... 2/5 (stream disconnected "
                                  "before completion: waiting for network)"})
            time.sleep(0.1)
        return 0
    if mode in ("busy", "grandchild"):
        emit(out, {"type": "start", "message": "fake relay started"})
        if mode == "grandchild":
            gp = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(300)"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True)
            with open(os.path.join(out, "grandchild.pid"), "w", encoding="utf-8") as f:
                f.write(str(gp.pid))
            if os.environ.get("FAKE_RELAY_EXIT_EARLY"):
                with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as f:
                    json.dump(result_payload({"status": "completed", "exitCode": 0,
                               "finalMessage": "did the thing in the fake relay",
                               "touchedFiles": ["a.py"], "error": None}), f)
                with open(os.path.join(out, "final.txt"), "w", encoding="utf-8") as f:
                    f.write("did the thing in the fake relay\n")
                garbage()
                # Linger so a polling `fx wait` observes the grandchild's
                # pgid while this relay is still alive (see the accepted
                # limit noted in test_wait_waits_for_detached_child).
                time.sleep(1.5)
                return 0
        for i in range(3000):
            if not os.path.isdir(out):
                return 0
            emit(out, {"type": "progress", "message": f"working {i}"})
            time.sleep(0.5)
        return 0
    if mode == "limit":
        emit(out, {"type": "error",
                   "message": "You've hit your usage limit. Upgrade or try again later."})
        with open(os.path.join(out, "stderr.txt"), "a", encoding="utf-8") as f:
            f.write("usage limit reached\n")
        rest(out, 300)
        return 0
    if mode == "output":
        emit(out, {"type": "start", "message": "fake relay started"})
        op = os.environ.get("FAKE_RELAY_OUTPUT") or os.path.join(out, "output.json")

        def write_output(n):
            with open(op, "w", encoding="utf-8") as f:
                if os.environ.get("FAKE_RELAY_OUTPUT_INVALID"):
                    f.write("not json{\n")
                else:
                    f.write(json.dumps({"status": "ok", "n": n}) + "\n")

        write_output(0)
        emit(out, {"type": "progress", "message": "wrote output"})
        if os.environ.get("FAKE_RELAY_OUTPUT_REWRITE"):
            for i in range(3000):
                if not os.path.isdir(out):
                    return 0
                time.sleep(0.5)
                write_output(i + 1)
            return 0
        rest(out, 300)
        return 0
    if mode == "toolread":
        emit(out, {"type": "start", "message": "fake relay started"})
        emit(out, {"type": "item.completed",
                   "item": {"type": "command_execution",
                            "aggregated_output": "read docs: the plan mentions usage limit handling"}})
        emit(out, {"type": "item.completed",
                   "item": {"type": "file_read",
                            "aggregated_output": "file content: quota is enforced per project"}})
        emit(out, {"payload_type": "tool.result",
                   "payload": {"output": "tool output: quota exceeded is retried elsewhere"}})
        emit(out, {"payload_type": "tool.result",
                   "payload": {"output": "log: Reconnecting... waiting for network is in the guide"}})
        emit(out, {"type": "item.completed",
                   "item": {"type": "command_execution",
                            "aggregated_output": "docs say usage limit upgrades are manual"}})
        emit(out, {"type": "task.lifecycle",
                   "message": "task notes mention quota and Reconnecting... waiting for network"})
        emit(out, {"type": "progress", "message": "working"})
        with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as f:
            json.dump({"status": "completed", "exitCode": 0,
                       "finalMessage": "did the thing in the fake relay",
                       "touchedFiles": ["a.py"], "error": None}, f)
        with open(os.path.join(out, "final.txt"), "w", encoding="utf-8") as f:
            f.write("did the thing in the fake relay\n")
        garbage()
        rest(out, 5)
        return 0
    if mode == "dead":
        emit(out, {"type": "start", "message": "fake relay started"})
        garbage()
        time.sleep(0.3)
        return 1
    if mode == "failed":
        emit(out, {"type": "start", "message": "fake relay started"})
        with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as f:
            json.dump(result_payload({"status": "failed", "exitCode": 1, "finalMessage": "",
                       "touchedFiles": [], "error": "boom"}), f)
        with open(os.path.join(out, "final.txt"), "w", encoding="utf-8") as f:
            f.write("boom\n")
        garbage()
        time.sleep(0.3)
        return 1
    # done
    emit(out, {"type": "start", "message": "fake relay started"})
    time.sleep(0.3)
    emit(out, {"type": "progress", "message": "working"})
    if os.environ.get("FAKE_RELAY_OUTPUT"):
        with open(os.environ["FAKE_RELAY_OUTPUT"], "w", encoding="utf-8") as f:
            f.write(json.dumps({"status": "ok"}) + "\n")
    with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as f:
        json.dump(result_payload({"status": "completed", "exitCode": 0,
                   "finalMessage": "did the thing in the fake relay",
                   "touchedFiles": ["a.py", "b.py"], "error": None}), f)
    with open(os.path.join(out, "final.txt"), "w", encoding="utf-8") as f:
        f.write("did the thing in the fake relay\n")
    garbage()
    if os.environ.get("FAKE_RELAY_FAST"):
        time.sleep(0.3)
    else:
        rest(out, 5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
