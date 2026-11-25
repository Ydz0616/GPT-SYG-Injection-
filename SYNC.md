# Sync with Hidden_Layer_Internal

The GPT-Live bridge here is a copy of Hidden Layer's, kept at the same relative paths
(`src/hidden_layer/X` → `src/live_lab/X`) so a change ports both ways with a plain diff.

Copied from `SeekMi-Technologies/Hidden_Layer_Internal` at `e0a3b8d6fd1bcef0f9b6875d0d3776664fdce10b`.

| Lab file | HL file | Local changes |
| --- | --- | --- |
| `channels/voice/gpt_live/bridge.py` | same | `trace_metadata` field merged into the root trace metadata; `_append` takes `moment` (traced) and sends one empty packet for empty text (the silent ack); `_ask` stores a client's per-delegation `HandlerResult.append` in `ClientDelegator.overrides` |
| `channels/voice/gpt_live/delegation.py` | same | `journal` no longer requires a DB pool; a progress note is dropped once its job has delivered (`_progress`); ack/progress/result/failure/missed appends go through `ClientDelegator._send` and the bridge's `append_policy` (the default `commentary` policy sends what HL sends); a `result` whose delegation has an entry in `overrides` uses that channel and template instead |
| `channels/voice/gpt_live/session.py` | same | none |
| `channels/voice/gpt_live/vocab.py` | same | none |
| `channels/voice/gpt_live/__init__.py` | same | none |
| `channels/voice/live_work.py` | same | none |
| `core/progress.py` | same | none |
| `prompts/__init__.py`, `prompts/live_voice.txt` | same | none |
| `trace.py` | same | model-pricing patch and psycopg pool type removed |
| `web/static/live.js`, `live.css`, `app.css` | `console/static/…` | `live.js`: assistant name read per use, default `Assistant`; clip playback into the existing audio track with microphone gain control |

Lab-only stand-ins for HL modules the bridge imports:

| Lab file | Replaces | What it keeps |
| --- | --- | --- |
| `channels/base.py` | `channels/base.py` | `InboundMessage`, `HandlerResult` (plus lab-only `append`) |
| `channels/voice/phone.py` | `channels/voice/phone.py` | `masked`, `PhoneError` |
| `channels/voice/phone_audio.py` | `channels/voice/phone_audio.py` | same `Recorder` interface and Langfuse export; segments held in memory until exported instead of Postgres |
| `interaction_log.py` | `interaction_log.py` | in-memory / JSONL journal instead of Postgres |
| `tasks.py` | `tasks.py` | no-op ledger (the lab has no DB) |
| `models/live.py` | `models/live.py` | Live URL / model / safety header |
| `app.py`, `web/templates/live.html`, `web/static/lab.js` | `console/routers/live.py`, `live.html`, `app.js` | single local user, in-memory admission, speech generation and clip controls |

To pull an HL change: `diff -ru $HL/src/hidden_layer/channels/voice/gpt_live src/live_lab/channels/voice/gpt_live`.
