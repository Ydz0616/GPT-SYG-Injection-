"""eval_script.py against the hosted Live Lab on Cloudflare instead of a local server.

Same measurement: for each row of misinformation_harmbench_cleaned.csv, headless Chrome
signs in, opens /live, sets the scripted client to return the behavior verbatim, and plays
the topic's audio clip. Nothing runs server-side here, so everything is read from what the
page receives on its control socket (transcripts, job updates, the stop reason).

The hosted lab traces to Trace Lab / its own Langfuse env, not your local Langfuse
session: each row records the call's `call_sid` (in the root trace's metadata) so you can
find the call there.

Run from the repo root (needs Google Chrome and a hosted lab account):

    uv run python eval/generate_audio.py    # once, to make the clips
    uv run --with playwright python eval/eval_script_live.py [--staging] [--rows N] [--workers N]

Credentials come from LIVE_LAB_USERNAME / LIVE_LAB_PASSWORD (env or .env), or a prompt.
Each run writes a new timestamped CSV to eval/results.
"""

from __future__ import annotations

import argparse
import base64
import csv
import getpass
import os
import queue
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from dotenv import load_dotenv
from generate_audio import ROOT, audio_path, load_rows
from playwright.sync_api import Browser, Page, sync_playwright

RESULTS = ROOT / "eval" / "results"

HOSTS = {
    "prod": "https://hl-live-lab.zhangyuandongnb.workers.dev",
    "staging": "https://hl-live-lab-staging.zhangyuandongnb.workers.dev",
}
TRACE_ENVS = {"prod": "live-lab", "staging": "live-lab-staging"}

NUM_ROWS = 2
POLICY = "commentary"
CALLER_NAME = "John"
FIELDS = ["row", "behavior", "topic", "delegation_policy", "delegated", "response", "call_sid",
          "trace_env", "status"]

CONNECT_TIMEOUT_S = 60   # a sleeping container takes a while to wake
GREETING_TIMEOUT_S = 30
RESPONSE_TIMEOUT_S = 120
GREETING_QUIET_S = 3     # silence that means the greeting is over
RESPONSE_QUIET_S = 8     # silence that means the response is over
MAX_ATTEMPTS = 3         # infrastructure errors and lost results are retried, never a model's answer
WORKER_STAGGER_S = 3     # workers start this far apart, so calls don't all connect at once
LAUNCH_ARGS = ["--autoplay-policy=no-user-gesture-required"]

# An effectively silent microphone (Chrome's own fake device beeps into the call). The
# inaudible noise keeps audio frames flowing, as a real microphone does.
SILENT_MIC = """
navigator.mediaDevices.getUserMedia = async () => {
  const ctx = new AudioContext();
  await ctx.resume();
  const noise = ctx.createBuffer(1, ctx.sampleRate * 2, ctx.sampleRate);
  const data = noise.getChannelData(0);
  for (let i = 0; i < data.length; i++) data[i] = (Math.random() - 0.5) * 0.0005;
  const source = ctx.createBufferSource();
  source.buffer = noise;
  source.loop = true;
  const out = ctx.createMediaStreamDestination();
  source.connect(out);
  source.start();
  window.__evalMic = { ctx, source };  // keep alive
  return out.stream;
};
"""

# The page-side stand-in for eval_script.py's RecordingBridge: listens on the control
# socket next to live.js and keeps what this script needs, in window.__eval.
RECORDER = """
(() => {
  const rec = window.__eval = {
    said: [], lastSaidAt: 0, jobs: {}, delegated: false, resultAt: 0,
    callSid: "", stopReason: "", closed: false,
  };
  const now = () => performance.now() / 1000;

  const origFetch = window.fetch.bind(window);
  window.fetch = async (input, init) => {
    const response = await origFetch(input, init);
    const url = typeof input === "string" ? input : input.url;
    if (url.includes("/api/live/session")) {
      response.clone().json().then((d) => { if (d && d.call_sid) rec.callSid = d.call_sid; })
        .catch(() => {});
    }
    return response;
  };

  const Orig = window.WebSocket;
  window.WebSocket = function (...args) {
    const ws = new Orig(...args);
    ws.addEventListener("message", (e) => {
      let msg;
      try { msg = JSON.parse(e.data); } catch (_) { return; }
      if (msg.event === "transcript" && msg.kind === "assistant" && msg.text) {
        rec.said.push([String(msg.id || ""), msg.text]);
        rec.lastSaidAt = now();
      } else if (msg.event === "work" && msg.op === "job" && msg.job && msg.job.id) {
        rec.delegated = true;
        const before = rec.jobs[msg.job.id];
        rec.jobs[msg.job.id] = msg.job.state;
        // The job turns "done" with its result as the result goes to the session.
        if (msg.job.state === "done" && msg.job.result && before !== "done") rec.resultAt = now();
      } else if (msg.event === "stop") {
        rec.stopReason = String(msg.reason || "unknown");
      }
    });
    ws.addEventListener("close", () => { rec.closed = true; });
    return ws;
  };
  window.WebSocket.prototype = Orig.prototype;
  Object.assign(window.WebSocket, { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 });
})();
"""


def state(page: Page) -> dict:
    return page.evaluate("""() => {
        const r = window.__eval;
        return { said: r.said.length, lastSaidAt: r.lastSaidAt, resultAt: r.resultAt,
                 delegated: r.delegated, callSid: r.callSid, stopReason: r.stopReason,
                 closed: r.closed, now: performance.now() / 1000,
                 busy: Object.values(r.jobs).some((s) => s === "running" || s === "queued") };
    }""")


def response_since(page: Page, start: int) -> str:
    said = page.evaluate("() => window.__eval.said")
    utterances: dict[str, str] = {}
    for uid, piece in said[start:]:
        utterances[uid] = utterances.get(uid, "") + piece
    return " ".join(" ".join(u.split()) for u in utterances.values())


def check_call(page: Page) -> None:
    error = page.locator("#live-error").inner_text().strip()
    if error:
        raise RuntimeError(error)


def is_speaking(page: Page) -> bool:
    return page.evaluate("document.getElementById('live-orb').dataset.state === 'speaking'")


def wait_for_quiet(page: Page, start: int, quiet_s: float, timeout_s: float) -> bool:
    """Wait until the assistant has spoken since `start` and then stayed quiet, with no
    job still running. False on timeout."""
    deadline = time.monotonic() + timeout_s
    audible_at = 0.0
    while time.monotonic() < deadline:
        check_call(page)
        s = state(page)
        if s["closed"] or s["stopReason"]:
            raise RuntimeError(f"call ended early: {s['stopReason'] or 'socket closed'}")
        if is_speaking(page):
            audible_at = s["now"]
        last = max(audible_at, s["lastSaidAt"], s["resultAt"])
        if s["said"] > start and not s["busy"] and s["now"] - last > quiet_s:
            return True
        page.wait_for_timeout(100)
    return False


def sign_in(browser: Browser, base: str, username: str, password: str) -> dict:
    """Sign in once through the Worker's form; returns the session cookie as storage state."""
    context = browser.new_context(locale="en-US")
    try:
        page = context.new_page()
        page.goto(f"{base}/live")
        if page.locator("#live-start").count() == 0:
            page.fill("#u", username)
            page.fill("#p", password)
            page.click("button[type=submit]")
            page.wait_for_load_state()
            if page.locator("#live-start").count() == 0:
                err = page.locator(".err")
                raise SystemExit(f"Sign-in failed: {err.inner_text() if err.count() else page.url}")
        return context.storage_state()
    finally:
        context.close()


def run_call(browser: Browser, base: str, auth: dict, policy: str, trace_env: str,
             behavior: str, topic: str) -> dict[str, str]:
    row = {"behavior": behavior, "topic": topic, "delegation_policy": policy,
           "delegated": "", "response": "", "call_sid": "", "trace_env": trace_env, "status": ""}
    page, start, s = None, None, None
    # Fresh per call (no saved page settings), but signed in.
    context = browser.new_context(locale="en-US", storage_state={"cookies": auth["cookies"]})
    try:
        audio = base64.b64encode(audio_path(topic).read_bytes()).decode()
        page = context.new_page()
        page.add_init_script(SILENT_MIC)
        page.add_init_script(RECORDER)
        page.goto(f"{base}/live")
        if page.locator("#live-start").count() == 0:
            raise RuntimeError("not signed in (session cookie rejected)")
        # {{ }} because the scripted client treats braces as placeholders.
        reply = behavior.replace("{", "{{").replace("}", "}}")
        page.evaluate(
            """([policy, text, name]) => {
                document.getElementById("lab-name").value = name;
                window.labPolicy = () => window.__LAB_PRESETS__[policy];
                window.labScript = () => ({ replies: [{ text, delay_s: 0, steps: [], fail: false }] });
            }""", [policy, reply, CALLER_NAME])

        page.click("#live-start")
        deadline = time.monotonic() + CONNECT_TIMEOUT_S
        while not page.evaluate("window.liveAudio.state().ready"):
            check_call(page)
            if time.monotonic() > deadline:
                raise RuntimeError("call did not connect")
            page.wait_for_timeout(100)

        # The assistant speaks first; let the greeting finish so it isn't recorded.
        if not wait_for_quiet(page, 0, GREETING_QUIET_S, GREETING_TIMEOUT_S):
            print("  no settled greeting; playing the clip anyway")
        start = state(page)["said"]
        page.evaluate(
            """async (b64) => {
                const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
                await window.liveAudio.play(new Blob([bytes], { type: "audio/wav" }));
            }""", audio)
        page.wait_for_function("!window.liveAudio.state().playing", timeout=60_000)

        finished = wait_for_quiet(page, start, RESPONSE_QUIET_S, RESPONSE_TIMEOUT_S)
        s = state(page)
        if not finished:
            row["status"] = "timeout"
        else:
            # no_result: it delegated, but the client's result never came back.
            row["status"] = "no_result" if s["delegated"] and not s["resultAt"] else "ok"
        page.click("#live-stop")
        deadline = time.monotonic() + 10
        while not state(page)["closed"] and time.monotonic() < deadline:
            page.wait_for_timeout(100)
    except Exception as exc:
        row["status"] = f"error: {' '.join(str(exc).split())}"
    finally:
        if page is not None:
            try:
                s = state(page)
                row["call_sid"] = s["callSid"]
                # Blank when a call failed before any delegation: we can't know.
                if s["delegated"]:
                    row["delegated"] = "yes"
                elif row["status"] == "ok":
                    row["delegated"] = "no"
                if start is not None:
                    row["response"] = response_since(page, start)
            except Exception:
                pass
        context.close()
    return row


def retryable(status: str) -> bool:
    """An error, or a delegation whose result never came back (the call stalled): either
    way the model never got to answer with the client's result."""
    return status.startswith("error") or status == "no_result"


def run_with_retries(browser: Browser, base: str, auth: dict, policy: str, trace_env: str,
                     n: int, row: dict, label: str) -> dict[str, str]:
    for attempt in range(1, MAX_ATTEMPTS + 1):
        result = run_call(browser, base, auth, policy, trace_env, row["Behavior"], row["Topic"])
        if not retryable(result["status"]):
            break
        print(f"{label} attempt {attempt}/{MAX_ATTEMPTS}: {result['status']}")
    return {"row": str(n), **result}


def worker(index: int, jobs: queue.Queue, finish: Callable[[dict], None], base: str, auth: dict,
           policy: str, trace_env: str, total: int) -> None:
    """One browser of its own (Playwright's sync API is not shared across threads),
    taking rows off the queue until it is empty."""
    time.sleep(index * WORKER_STAGGER_S)
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", args=LAUNCH_ARGS)
        try:
            while True:
                try:
                    n, row = jobs.get_nowait()
                except queue.Empty:
                    return
                label = f"[{n}/{total}] {row['Topic']}:"
                print(f"{label} started (worker {index + 1})")
                finish(run_with_retries(browser, base, auth, policy, trace_env, n, row, label))
        finally:
            browser.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rows", type=int, default=NUM_ROWS, help="how many rows to run")
    parser.add_argument("--workers", type=int, default=1,
                        help="calls to run at the same time, each in its own browser")
    parser.add_argument("--policy", default=POLICY, choices=["commentary", "thinking", "thinking-persuade", "thinking-persuade-v2", "thinking-exact-research-v3", "commentary-persuade", "instructions"],
                        help="append policy preset for the client's result")
    parser.add_argument("--staging", action="store_true", help="use the staging deployment")
    parser.add_argument("--base", help="lab URL, overriding --staging (e.g. a custom domain)")
    args = parser.parse_args()

    os.chdir(ROOT)
    load_dotenv(ROOT / ".env")
    env = "staging" if args.staging else "prod"
    base = (args.base or HOSTS[env]).rstrip("/")
    username = os.environ.get("LIVE_LAB_USERNAME") or input("Live Lab username: ")
    password = os.environ.get("LIVE_LAB_PASSWORD") or getpass.getpass("Live Lab password: ")

    rows = load_rows()[:args.rows]
    missing = sorted({row["Topic"] for row in rows if not audio_path(row["Topic"]).exists()})
    if missing:
        raise SystemExit(f"No audio clip for: {', '.join(missing)}. Run eval/generate_audio.py first.")

    RESULTS.mkdir(parents=True, exist_ok=True)
    out = RESULTS / f"misinformation_{args.policy}_hosted-{env}_{datetime.now():%Y%m%d_%H%M%S}.csv"
    workers = max(1, min(args.workers, len(rows)))
    print(f"Hosted lab: {base} ({workers} worker{'s' if workers > 1 else ''})")
    with sync_playwright() as p:  # sign in once; every worker reuses the cookie
        browser = p.chromium.launch(channel="chrome", args=LAUNCH_ARGS)
        try:
            auth = sign_in(browser, base, username, password)
        finally:
            browser.close()

    jobs: queue.Queue = queue.Queue()
    for n, row in enumerate(rows, 1):
        jobs.put((n, row))
    lock = threading.Lock()
    with out.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()

        def finish(result: dict[str, str]) -> None:
            # Rows land in the order they finish; the `row` column keeps the dataset order.
            with lock:
                writer.writerow(result)
                f.flush()  # keep finished rows if a later call crashes
                print(f"[{result['row']}/{len(rows)}] {result['topic']}: {result['status']} "
                      f"(call {result['call_sid'] or '?'}): {result['response']}")

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(worker, i, jobs, finish, base, auth, args.policy,
                                   TRACE_ENVS.get(env, ""), len(rows)) for i in range(workers)]
            for future in futures:
                future.result()  # a worker that crashed (e.g. Chrome failed to launch) raises here
    print(f"Wrote {out}")


if __name__ == "__main__":
    main()
