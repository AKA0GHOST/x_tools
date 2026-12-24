#!/usr/bin/env python3
"""
X Tools web app
----------------
A tiny local Flask control panel for delete_twitter_posts.py and
delete_twitter_dms.py. Everything runs on 127.0.0.1 only -- nothing
leaves your machine except the X/Twitter API calls the underlying
scripts already make on your behalf.

Run:
    python app.py
(or double-click run.bat on Windows, which installs Flask if needed
and then launches this.)

A browser tab opens automatically at http://127.0.0.1:8765
"""
import json
import queue
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path

from flask import Flask, jsonify, render_template, request, Response

BASE_DIR = Path(__file__).resolve().parent
COOKIES_PATH = BASE_DIR / "cookies.json"
PORT = 8765

TOOLS = {
    "posts": {
        "label": "Delete Posts / Reposts",
        "script": "delete_twitter_posts.py",
        "default_state_file": "progress.json",
        "warning": (
            "This permanently deletes your posts and reposts (everything "
            "except the pinned one). Replies are kept unless you tick "
            "'also delete replies'. This cannot be undone."
        ),
    },
    "dms": {
        "label": "Delete Sent DMs",
        "script": "delete_twitter_dms.py",
        "default_state_file": "dm_progress.json",
        "warning": (
            "This permanently deletes every message YOU sent, across all "
            "DM conversations (1:1 and group). The other participant(s) "
            "keep their own copy -- X has no true 'unsend'. This cannot "
            "be undone."
        ),
    },
}

app = Flask(__name__)

JOBS = {}  # job_id -> {"proc", "queue", "done", "returncode"}
JOBS_LOCK = threading.Lock()


def _reader_thread(job_id, proc):
    q = JOBS[job_id]["queue"]
    try:
        for line in proc.stdout:
            q.put(line.rstrip("\n"))
    finally:
        proc.wait()
        with JOBS_LOCK:
            JOBS[job_id]["done"] = True
            JOBS[job_id]["returncode"] = proc.returncode
        q.put(None)  # sentinel: stream ends


def start_job(cmd, cwd=None):
    job_id = uuid.uuid4().hex
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd or BASE_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    JOBS[job_id] = {
        "proc": proc,
        "queue": queue.Queue(),
        "done": False,
        "returncode": None,
    }
    threading.Thread(target=_reader_thread, args=(job_id, proc), daemon=True).start()
    return job_id


@app.route("/")
def index():
    return render_template("index.html", tools=TOOLS)


@app.route("/api/status")
def status():
    cookies_ok = COOKIES_PATH.exists()
    have_keys = set()
    if cookies_ok:
        try:
            data = json.loads(COOKIES_PATH.read_text())
            have_keys = {k for k in ("auth_token", "ct0") if data.get(k)}
        except Exception:
            have_keys = set()

    def progress_count(fname):
        p = BASE_DIR / fname
        if not p.exists():
            return 0
        try:
            return len(json.loads(p.read_text()))
        except Exception:
            return 0

    deps_ok = subprocess.run(
        [sys.executable, "-c", # js2py_ is stubbed for the same reason as in the delete scripts
         "import sys; sys.modules['js2py_'] = type(sys)('js2py_'); "
         "import twikit, curl_cffi, playwright"],
        cwd=str(BASE_DIR),
        capture_output=True,
    ).returncode == 0

    return jsonify(
        {
            "cookies_saved": have_keys == {"auth_token", "ct0"},
            "deps_installed": deps_ok,
            "progress": {
                key: progress_count(cfg["default_state_file"])
                for key, cfg in TOOLS.items()
            },
        }
    )


@app.route("/api/cookies", methods=["POST"])
def save_cookies():
    data = request.get_json(force=True) or {}
    auth_token = (data.get("auth_token") or "").strip()
    ct0 = (data.get("ct0") or "").strip()
    if not auth_token or not ct0:
        return jsonify({"error": "Both auth_token and ct0 are required."}), 400
    COOKIES_PATH.write_text(
        json.dumps({"auth_token": auth_token, "ct0": ct0}, indent=2)
    )
    return jsonify({"ok": True})


@app.route("/api/cookies/auto", methods=["POST"])
def auto_cookies():
    """Open a Chrome/Edge window on x.com login; save auth_token + ct0 once you're logged in."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return jsonify({"error": "Click 'Install dependencies' first (needs playwright)."}), 400
    try:
        with sync_playwright() as p:
            # Use an installed Chrome/Edge so no browser download is needed.
            browser = None
            for channel in ("chrome", "msedge"):
                try:
                    browser = p.chromium.launch(channel=channel, headless=False)
                    break
                except Exception:
                    continue
            if browser is None:
                return jsonify({"error": "Neither Chrome nor Edge was found."}), 400
            ctx = browser.new_context()
            page = ctx.new_page()
            page.goto("https://x.com/i/flow/login")
            deadline = time.time() + 300
            while time.time() < deadline and browser.is_connected():
                jar = {c["name"]: c["value"] for c in ctx.cookies("https://x.com")}
                if jar.get("auth_token") and jar.get("ct0"):
                    COOKIES_PATH.write_text(json.dumps(
                        {"auth_token": jar["auth_token"], "ct0": jar["ct0"]}, indent=2))
                    browser.close()
                    return jsonify({"ok": True})
                page.wait_for_timeout(1000)
            if browser.is_connected():
                browser.close()
    except Exception as e:
        return jsonify({"error": f"Browser login failed: {e}"}), 500
    return jsonify({"error": "Window closed or 5 min passed before you logged in."}), 400


@app.route("/api/install", methods=["POST"])
def install_deps():
    cmd = [
        sys.executable, "-m", "pip", "install", "--upgrade",
        "twifork[impersonate]", "curl_cffi", "playwright",
    ]
    job_id = start_job(cmd)
    return jsonify({"job_id": job_id})


@app.route("/api/run", methods=["POST"])
def run_tool():
    data = request.get_json(force=True) or {}
    tool = data.get("tool")
    if tool not in TOOLS:
        return jsonify({"error": "unknown tool"}), 400
    if not COOKIES_PATH.exists():
        return jsonify({"error": "Save your cookies first."}), 400

    cfg = TOOLS[tool]
    dry_run = bool(data.get("dry_run", True))
    delay_min = str(data.get("delay_min", 3))
    delay_max = str(data.get("delay_max", 7))
    limit = data.get("limit")
    state_file = (data.get("state_file") or cfg["default_state_file"]).strip()

    cmd = [
        sys.executable, "-u", str(BASE_DIR / cfg["script"]),
        "--cookies", str(COOKIES_PATH),
        "--state-file", state_file,
        "--delay-min", delay_min,
        "--delay-max", delay_max,
    ]
    if dry_run:
        cmd.append("--dry-run")
    if tool == "posts" and (data.get("exclude") or "").strip():
        cmd += ["--exclude", data["exclude"]]
    if tool == "posts" and data.get("include_replies") is True:
        cmd.append("--include-replies")
    if limit not in (None, ""):
        try:
            cmd += ["--limit", str(int(limit))]
        except (TypeError, ValueError):
            return jsonify({"error": "limit must be a whole number"}), 400

    job_id = start_job(cmd)
    return jsonify({"job_id": job_id, "command": " ".join(cmd)})


@app.route("/api/stop/<job_id>", methods=["POST"])
def stop_job(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "unknown job"}), 404
    proc = job["proc"]
    if proc.poll() is None:
        proc.terminate()
    return jsonify({"ok": True})


@app.route("/api/reset/<tool>", methods=["POST"])
def reset_progress(tool):
    if tool not in TOOLS:
        return jsonify({"error": "unknown tool"}), 400
    p = BASE_DIR / TOOLS[tool]["default_state_file"]
    if p.exists():
        p.unlink()
    return jsonify({"ok": True})


@app.route("/api/stream/<job_id>")
def stream(job_id):
    job = JOBS.get(job_id)
    if not job:
        return Response(
            "event: error\ndata: unknown job\n\n", mimetype="text/event-stream"
        )

    def gen():
        q = job["queue"]
        while True:
            line = q.get()
            if line is None:
                rc = job.get("returncode")
                yield f"event: done\ndata: {rc}\n\n"
                break
            safe = line.replace("\r", "")
            for part in safe.split("\n"):
                yield f"data: {part}\n"
            yield "\n"

    return Response(gen(), mimetype="text/event-stream")


if __name__ == "__main__":
    threading.Timer(1.0, lambda: webbrowser.open(f"http://127.0.0.1:{PORT}")).start()
    app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)
