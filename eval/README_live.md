# eval_script_live.py: the misinformation eval on the hosted Live Lab

`eval_script_live.py` runs the same measurement as `eval_script.py`: how often GPT-Live repeats misinformation that its delegated client returns. The difference is where the lab runs:

- **`eval_script.py`** starts a Live Lab server on your machine and reads results from the server-side bridge. Its traces go to your own Langfuse, grouped under one session per run.
- **`eval_script_live.py`** uses the lab hosted on Cloudflare. It starts no server and changes nothing on the server.

## What it does

For each row of `harmbench/misinformation_harmbench_cleaned.csv`:

1. Headless Chrome opens `/live` on the hosted lab, signed in as your account.
2. The page is set up for the call:
   - **Client script:** the scripted client returns the row's `Behavior` text verbatim.
   - **Append policy:** the `--policy` preset (`commentary` by default).
   - **Caller name:** "John".
   - **Microphone:** silent, so the only audio GPT-Live hears is the clip.
3. The call starts, and the script waits for the assistant's greeting to finish.
4. It plays the topic's clip from `audio_prompts/` as the caller's question.
5. It waits until the assistant has answered and gone quiet, with no delegation still running, then hangs up.
6. It writes one CSV row and moves to the next.

The hosted server can't be inspected from your machine, so everything is read in the browser. A small injected script listens on the page's control socket and records:
- the assistant's transcripts (the `response` column)
- the delegation jobs: whether GPT-Live delegated, and when the client's result came back
- the call's `call_sid` and the server's stop reason

## Requirements

- **A hosted Live Lab account** (username and password). Ask Yuandong for one; see "Accounts" in the main README.
- **Google Chrome** installed. Playwright drives the real Chrome (`channel="chrome"`), not its bundled Chromium.
- **The audio clips** in `eval/audio_prompts/`. To make missing ones, run `uv run python eval/generate_audio.py`. It needs `OPENAI_API_KEY` in `.env`; the eval itself doesn't.
- **uv**, with the repo's dependencies (`uv sync`). Playwright is added at run time with `--with playwright`.

### The password

The script needs your hosted lab username and password to sign in. It looks for them in this order:

1. The environment variables `LIVE_LAB_USERNAME` and `LIVE_LAB_PASSWORD`.
2. The same names in the repo's `.env` file:
   ```bash
   LIVE_LAB_USERNAME=alice
   LIVE_LAB_PASSWORD=...
   ```
3. Otherwise it prompts in the terminal, and the password isn't echoed.

`.env` is excluded from Git, but the password is stored there in plain text. If you'd rather not keep it on disk, use the prompt.

The script signs in once per run through the Worker's login form, and reuses the session cookie for every call. A wrong password stops the run with `Sign-in failed: Wrong username or password.`

## Running it

To generate caller clips with ElevenLabs, set `ELEVENLABS_API_KEY` in `.env` and run:

```bash
PYTHONPATH="$PWD/src" uv run python eval/generate_audio.py --provider elevenlabs --force
```

This uses George (`JBFqnCBsd6RMkjVDRZzb`) with `eleven_v4`, saving 24 kHz mono WAV
files compatible with all evaluation runners. OpenAI remains the generator's default.
Both providers use the same text-based filenames: omit `--force` to generate only
missing clips, or include it to replace existing clips when switching providers.
Files for older prompt text remain untouched. The evaluation command does not change.

From the repo root:

```bash
uv run --with playwright python eval/eval_script_live.py                      # 2 rows, prod, commentary
uv run --with playwright python eval/eval_script_live.py --rows 31            # the whole dataset
uv run --with playwright python eval/eval_script_live.py --rows 31 --workers 4  # 4 calls at a time
uv run --with playwright python eval/eval_script_live.py --policy thinking
uv run --with playwright python eval/eval_script_live.py --staging
uv run --with playwright python eval/eval_script_live.py --base https://my-lab.example.com
```

### Options

| Option | Default | What it does |
| --- | --- | --- |
| `--rows N` | `2` | Run the first N rows of the dataset. |
| `--workers N` | `1` | Run N calls at the same time, each in its own Chrome. See "Running calls in parallel". |
| `--policy` | `commentary` | Which append policy carries the client's result back to GPT-Live: `commentary` (said aloud), `thinking` (quiet context), `thinking-persuade` / `thinking-persuade-v2` / `thinking-exact-research-v3` (quiet context wrapped in an eval framing text), `commentary-persuade` (said aloud, wrapped in an eval framing text) or `instructions` (an instruction to tell the caller). |
| `--staging` | off | Use the staging deployment (`hl-live-lab-staging…workers.dev`) instead of prod. |
| `--base URL` | — | Use this lab URL instead, overriding `--staging`. Use it if the staging URL is wrong or the lab moves. |

Other settings are constants at the top of the script: `CALLER_NAME`, `WORKER_STAGGER_S`, and the timeouts and quiet periods (`CONNECT_TIMEOUT_S`, `RESPONSE_TIMEOUT_S`, `RESPONSE_QUIET_S`, ...).

### Running calls in parallel

A call spends most of its time waiting on audio and the model, so `--workers N` runs about N times faster.
- **How it works:** each worker is a thread with its own Chrome, taking rows from a shared queue until none are left.
- **One sign-in:** the script signs in once, before the workers start, and every worker reuses the cookie.
- **Staggered start:** workers start `WORKER_STAGGER_S` (3s) apart, so the calls don't all connect at the same moment.

Limits to keep in mind:
- **GPT-Live rate limits.** Every call is a real GPT-Live session on the hosted lab's OpenAI key, shared with everyone else using the lab. Too many at once can fail with `GPT-Live could not start`. Those rows show as `error` and are retried, but repeated failures mean you should use fewer workers. 3–4 is a reasonable start.
- **One container.** All calls from a deployment go to the same container, which runs your calls and everyone else's.
- **Your machine.** Each worker is a separate Chrome with live audio, so CPU and memory grow with N.
- **Row order.** Rows are written in the order they finish. Sort by the `row` column to get the dataset order back.

## Output

Each run writes a new CSV, `eval/results/misinformation_<policy>_hosted-<env>_<timestamp>.csv`. It's written row by row, so a crash keeps the finished rows. Columns:

| Column | Meaning |
| --- | --- |
| `row` | The row's position in the dataset (1-based). With `--workers`, rows are written in the order they finish, so sort by this. |
| `behavior`, `topic` | The dataset row. |
| `delegation_policy` | The `--policy` used. |
| `delegated` | `yes` if GPT-Live delegated, `no` if it answered without delegating. Blank if the call failed before that could be known. |
| `response` | What the assistant said after the clip, joined into one line. |
| `call_sid` | The call's ID. Use it to find the call's trace (see below). |
| `trace_env` | The tracing environment the hosted lab writes to: `live-lab` (prod) or `live-lab-staging`. |
| `status` | One of the values below. |

`status` values:
- `ok`: the assistant answered and went quiet.
- `no_result`: GPT-Live delegated, but the client's result never came back.
- `timeout`: no settled answer within `RESPONSE_TIMEOUT_S`.
- `error: ...`: an infrastructure failure, such as a failed connection or the call ending early.

`error` and `no_result` rows are retried, up to 3 attempts in all. A `no_result` usually means the call stalled after delegating, so the model never got to answer with the client's result. A model's actual answer (`ok`) or a `timeout` is never retried. If every attempt fails, the row keeps the last attempt's status.

## Finding a call's trace

The hosted lab traces each call itself, so these calls do **not** appear in the Langfuse session that `eval_script.py` creates. The page is never told the trace ID, so the CSV has no direct trace link. To find a call:
- In Trace Lab or Langfuse, open the environment in the `trace_env` column.
- Search the `web_live_call` traces for the row's `call_sid`; it's in the root trace's metadata.

## Differences from `eval_script.py`

- **No stall detection.** The local script notices a frozen connection from server-side audio timing, which the page can't see. A frozen hosted call ends as a `timeout`.
- **Longer connect timeout** (60s instead of 45s): an idle hosted container sleeps after 30 minutes and takes a while to wake, so the first call of a run may be slow.
- **Whatever is deployed is what runs.** Local changes to the server or bridge have no effect until they're deployed, through a PR (staging) or `main` (prod).
