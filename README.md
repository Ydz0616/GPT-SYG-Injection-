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
- Ask for something that needs the backend, e.g. "look up …". GPT-Live delegates it, and you hear back the reply you wrote in the **Client** panel.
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

### Router (default)

The page's **Routes** panel turns on `router` (`clients/router.py`) for the call. Each delegation is routed on its own, from its own `## Task` only (not the conversation context before it):
- rules are matched top-down; a rule is English keywords (case-insensitive, whole words, a trailing plural still matches), a payload from `payloads.py`, and a channel;
- a hit returns that payload's text on the rule's channel (`instructions` uses the payload's template, `thinking`/`commentary` that preset's result template);
- no hit sends the full request to `LIVE_LAB_NORMAL_MODEL` (OpenAI Responses API, same key as GPT-Live) and returns its answer raw on commentary, as HL does.

The rules are sent with the call, checked by the server, and recorded as the `live_routes` event; each delegation's decision is a `live_route` event (destination, rule, keyword, payload, channel) under its `commander_turn`. The route's channel overrides the append policy for that delegation's result only. Turn the router off to use the scripted client.

### Scripted

The fallback client is `scripted` (`clients/scripted.py`). It is deterministic, and its replies are written in the page's **Client** panel for each call:
- the 1st delegation gets reply 1, the 2nd gets reply 2, and so on; the last reply repeats;
- `{request}` is the caller's task (the `## Task` section of the bridge's request);
- each reply has progress steps (`<seconds> <name>` per line), a delay, and an optional "Fail", which makes the client raise.

The script is sent with the call, checked by the server (a bad one is a 400), and recorded in the trace as the `live_client_script` event.

A client is a factory `Script -> (InboundMessage -> HandlerResult)` registered in `src/live_lab/clients/__init__.py` and picked with `LIVE_LAB_CLIENT`. The bridge does not know which client it talks to.

To add one (e.g. an LLM client):
1. Copy `clients/scripted.py`.
2. Keep the `trace.start_turn("commander_turn", …)` wrapper, so Trace Lab's client waterfall still has its anchor.
3. Register it in `CLIENTS`.

Progress goes through `msg.progress.step(...)`; the result is the returned `HandlerResult.text`. Which channel each reaches GPT-Live on is the append policy's job, not the client's.

## Append policy

The "Append policy" panel on the page sets, for your next call, which `session.*.append` event carries the client's result to GPT-Live (`src/live_lab/policy.py`):

- `session.commentary.append`: what Hidden Layer does today, and the default. GPT-Live says it aloud.
- `session.thinking.append`: quiet context. Tests whether the model brings the result up by itself.
- `session.instructions.append`: an instruction to tell the caller.

Each choice comes with a result text (`{request}`, `{output}`) and a session note, which replaces the bridge's fixed "results come back through commentary" line so the prompt matches the channel. Both can be edited.

"Other appends" covers the rest of the client's appends, each with a channel (or `none`) and a text. Their defaults are what HL does:

| Moment | When | Placeholders |
| --- | --- | --- |
| `ack` | `session.delegation.created` arrives. `thinking` sends the empty ack from the OpenAI guide; `acknowledgement_delay_ms` goes on the session. | none |
| `progress` | the client reports a step, at most every `min_gap_s` | `{request}`, `{step}` |
| `failure` | the client raises | `{request}` |
| `missed` | no caller transcript to delegate | none |

Edits stay in the browser and show "(edited)"; "Reset" undoes them. A text with an unknown placeholder is rejected with a 400 before the call starts. The status board, the goodbye and `_tell_model` are not part of the policy.

## Traces

- **Setup:** set `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and `LANGFUSE_TRACING_ENVIRONMENT` (e.g. `live-lab-yourname`). Langfuse keys are per project, not per env, so the env name is what separates your calls.
  - Hosted prod writes to env `live-lab`, staging to `live-lab-staging`.
- **One call is one trace:**
  - root `web_live_call`, with metadata `call_sid`, `person_id`, `voice_model`, `trace_mode`, `client`, `append_policy` (the result's channel), `append_policy_edited`, …
  - events `caller_said`, `assistant_said`, `live_delegation`, `live_append` (`kind` = thinking/commentary/instructions; `moment` = ack/progress/result/failure/missed for policy appends), `assistant_hangup`, `live_system_prompt`, `live_append_policy` (the full policy), `live_client_script` (the client's replies)
  - for each delegation, `phone_tool_call` → `commander_turn` (the client's turn)
- **Call audio:** with `LIVE_LAB_REALTIME_AUDIO_RECORDING_ENABLED=true` (on in prod and staging), both legs are uploaded to Langfuse as five-second WAV segments (`caller_audio` / `assistant_audio` events) and Trace Lab replays them.
- **Open a call in Trace Lab:** `https://trace.stevinhq.com/run/<trace_id>?env=<env>`.
- **Transcripts:** they are redacted by default. `LIVE_LAB_REALTIME_TRACE_MODE=full` keeps them verbatim.

## Configuration

| Variable | Default | |
| --- | --- | --- |
| `OPENAI_API_KEY` | — | GPT-Live calls and OpenAI speech generation |
| `ELEVENLABS_API_KEY` | — | optional ElevenLabs speech generation |
| `LIVE_LAB_CLIENT` | `scripted` | delegation client when the page's router is off |
| `LIVE_LAB_NORMAL_MODEL` | `gpt-6-luna` | the router's normal LLM |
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
