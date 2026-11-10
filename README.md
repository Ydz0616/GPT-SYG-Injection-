# hl-live-lab

A small harness for experimenting with **GPT-Live (`gpt-live-1`) and client delegation**.
You talk to GPT-Live in the browser over WebRTC. When it delegates work (`session.delegation.created`),
a pluggable **client** answers it. The client can be plain deterministic code; it doesn't have to be an LLM.

Traces use the same names as Hidden Layer, so [Trace Lab](https://trace.stevinhq.com) reads them unchanged.

## Try it

- **Hosted:** https://hl-live-lab.zhangyuandongnb.workers.dev/live (staging: `hl-live-lab-staging…`). Ask Yuandong for an account.
- **Local:**
  ```bash
  cp .env.example .env      # OPENAI_API_KEY with GPT-Live access; Langfuse keys optional
  uv sync
  uv run live-lab           # http://127.0.0.1:8710/live
  ```
  The microphone works on `localhost` without HTTPS.

On the page you can:
- Click **Start**. The assistant greets you first, then you just talk.
- Ask for something that needs the backend, e.g. "look up …". GPT-Live delegates it, and with the `echo` client you hear back "The lab client received: …".
- **Your name** sets who the assistant thinks it is talking to (it greets you in Chinese if the name is Chinese).
- **Assistant name** is the name it introduces itself with. With none, it doesn't use a name.
- **System prompt** opens the base prompt for editing. Your edits apply to your next call and stay in your browser. **Reset to default** restores `src/live_lab/prompts/live_voice.txt`.

## Audio clips

Use the **Audio clips** panel on `/live`:

1. Enter up to 2,000 characters, choose **OpenAI** or **ElevenLabs**, and click **Generate audio**.
2. Preview the AI-generated speech and use **Download clip** to save the WAV (OpenAI) or MP3 (ElevenLabs) file.
3. Start a call, wait for it to connect, then click **Play to GPT-Live**.
4. Use **Stop clip** to stop playback while keeping the call open.

You can also load an existing audio file up to 20 MB. WAV and MP3 are recommended;
other formats depend on your browser. Files stay in the browser until sent into a call.
The microphone pauses while a clip is sent and returns to its previous mute setting
when playback finishes or stops. The existing response audio and transcript work as usual.

Generation goes through `POST /api/audio`, using only the selected provider's server-side key:

| Provider | Model | Fixed voice | Key |
| --- | --- | --- | --- |
| OpenAI | `gpt-4o-mini-tts` | Alloy | `OPENAI_API_KEY` (or `LIVE_LAB_OPENAI_API_KEY`) |
| ElevenLabs | `eleven_v4` | George (`JBFqnCBsd6RMkjVDRZzb`) | `ELEVENLABS_API_KEY` |

Providers without a configured key are disabled in the dropdown. Add the keys to the
local `.env` and restart the app. GPT-Live calls still require the OpenAI key;
ElevenLabs can generate clips independently. Caller voices are separate from the GPT-Live assistant's voice.
Generated clips stay in the current page; download them to keep or reuse them after
reloading. There is no separate evaluation runner, scenario format, cache service, or
automated grading to configure.

## What the model gets

`session.instructions` is built from three parts:
1. the system prompt (your edit, or `live_voice.txt`);
2. per-call context, appended by `GptLiveBridge._live_session`: the assistant name, the caller's name and an identity note;
3. fixed delegation notes, also appended there.

The exact text sent for a call is in its trace as the `live_system_prompt` event.

The fixed parts live in the bridge (`channels/voice/gpt_live/bridge.py`, `vocab.py`). They are copied from Hidden Layer, so edit them knowing that `SYNC.md` tracks the copy.

## Clients

A client is an async function `InboundMessage -> HandlerResult` registered in
`src/live_lab/clients/__init__.py` and picked with `LIVE_LAB_CLIENT`. The bridge does not know which client it talks to.

To add one:
1. Copy `clients/echo.py`.
2. Keep the `trace.start_turn("commander_turn", …)` wrapper, so Trace Lab's client waterfall still has its anchor.
3. Register it in `CLIENTS`.

Progress goes through `msg.progress.step(...)`; the result is the returned `HandlerResult.text`. Which channel each reaches GPT-Live on is the append policy's job, not the client's.

## Append policy

The "Append policy" panel on the page sets, for your next call, how the client's replies reach GPT-Live (`src/live_lab/policy.py`). Each moment gets a `session.*.append` channel (`thinking`, `commentary`, `instructions`, or `none` to send nothing) and a template:

| Moment | When | Placeholders |
| --- | --- | --- |
| `ack` | `session.delegation.created` arrives (`thinking` or `none`) | none |
| `progress` | the client reports a step, at most every `min_gap_s` | `{request}`, `{step}` |
| `result` | the client returns | `{request}`, `{output}` |
| `failure` | the client raises | `{request}` |
| `missed` | no caller transcript to delegate | none |

Two more fields:
- `session_note` replaces the bridge's fixed "results come back through commentary" line at the end of the session instructions, so the prompt can match the channels.
- `ack_delay_ms` sets the session's `delegation.acknowledgement_delay_ms`. Leave it empty to not send one.

Presets:
- `hl-current`: Hidden Layer's behaviour today, and the default.
- `docs`: the OpenAI live-delegation guide. An empty `thinking` ack with an 800 ms delay, then a `commentary` result.
- `instructions-result`: the result goes as `instructions`.
- `thinking-only`: the result also goes as `thinking`, to see whether the model brings it up by itself.

Editing a preset marks it "(edited)"; "Reset to preset" undoes that. Edits stay in the browser. A template with an unknown placeholder is rejected with a 400 before the call starts. The status board, the goodbye and `_tell_model` are not part of the policy.

## Traces

- **Setup:** set `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and `LANGFUSE_TRACING_ENVIRONMENT` (e.g. `live-lab-yourname`). Langfuse keys are per project, not per env, so the env name is what separates your calls.
  - Hosted prod writes to env `live-lab`, staging to `live-lab-staging`.
- **One call is one trace:**
  - root `web_live_call`, with metadata `call_sid`, `person_id`, `voice_model`, `trace_mode`, `client`, `append_policy` (preset name), `append_policy_edited`, …
  - events `caller_said`, `assistant_said`, `live_delegation`, `live_append` (`kind` = thinking/commentary/instructions; `moment` = ack/progress/result/failure/missed for policy appends), `assistant_hangup`, `live_system_prompt`, `live_append_policy` (the full policy)
  - for each delegation, `phone_tool_call` → `commander_turn` (the client's turn)
- **Open a call in Trace Lab:** `https://trace.stevinhq.com/run/<trace_id>?env=<env>`.
- **Transcripts:** they are redacted by default. `LIVE_LAB_REALTIME_TRACE_MODE=full` keeps them verbatim.

## Configuration

| Variable | Default | |
| --- | --- | --- |
| `OPENAI_API_KEY` | — | GPT-Live calls and OpenAI speech generation |
| `ELEVENLABS_API_KEY` | — | optional ElevenLabs speech generation |
| `LIVE_LAB_CLIENT` | `echo` | delegation client |
| `LIVE_LAB_ASSISTANT_NAME` | none | default assistant name |
| `LIVE_LAB_REALTIME_VOICE` | `marin` | GPT-Live voice |
| `LIVE_LAB_REALTIME_TRACE_MODE` | `redacted` | `metadata` / `redacted` / `full` |
| `LIVE_LAB_JOURNAL_DIR` | off | write each call's journal (what the model was told) to JSONL |
| `LANGFUSE_*` | off | see Traces |

## Deploy (Cloudflare)

- **Shape:** a Worker (`worker/index.ts`) handles login and forwards to the FastAPI app in a Cloudflare Container (`Dockerfile`, port 8080).
  - Each deploy starts a fresh container, so calls already in progress on the old one finish.
  - An idle container sleeps after 30 minutes.
- **CD:** pull requests deploy to staging (`.github/workflows/staging.yml`), and `main` deploys to prod (`deploy.yml`). Both need the repo secret `CLOUDFLARE_API_TOKEN`.
- **Worker secrets**, per env (`--env staging` for staging): `OPENAI_API_KEY`, optional `ELEVENLABS_API_KEY`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `SESSION_SECRET`, `LAB_USERS`.
- **ElevenLabs on staging:** run `npx wrangler secret put ELEVENLABS_API_KEY --env staging`, then deploy a new revision so its container receives the secret. The Worker explicitly forwards both providers' keys. Local `.env` files are excluded from Git and the Docker build and do not configure staging.
- **Accounts:** `LAB_USERS` is a JSON map of username to PBKDF2 hash. Secrets can't be read back, so whoever manages accounts keeps `users.json`.
  ```bash
  python scripts/add_user.py alice users.json > users.new && mv users.new users.json   # prompts for a password
  npx wrangler secret put LAB_USERS [--env staging] < users.json
  ```
  Removing a user from the JSON signs them out on their next request.

## Layout

- `src/live_lab/app.py` — the page, one-time call admission, the control socket, and `LabBridge`, which adds the editable prompt.
- `src/live_lab/channels/voice/gpt_live/` — the GPT-Live bridge, copied from Hidden Layer. `SYNC.md` lists the source commit and local changes.
- `src/live_lab/clients/` — delegation clients.
- `src/live_lab/prompts/live_voice.txt` — the default system prompt.
- `worker/`, `wrangler.jsonc`, `Dockerfile` — the Cloudflare deploy.

## Develop

```bash
uv run ruff check src tests
uv run pytest -q
npm ci && npx tsc --noEmit   # Worker
```
