# hl-live-lab

A small harness for experimenting with **GPT-Live and client delegation**, cut out of
Hidden Layer. You talk to GPT-Live from the browser (WebRTC). When it delegates work,
a pluggable client answers it. Traces use the same names as Hidden Layer (`web_live_call`,
`live_delegation`, `live_append`, `phone_tool_call` → `commander_turn`), so Trace Lab can read them.

## Run

```bash
cp .env.example .env      # fill in OPENAI_API_KEY (Langfuse is optional)
uv sync
uv run live-lab           # http://127.0.0.1:8710/live
```

The microphone works on `localhost` without HTTPS.

## Layout

- `src/live_lab/channels/voice/gpt_live/` — the GPT-Live bridge, copied from Hidden Layer (see `SYNC.md`).
- `src/live_lab/clients/` — delegation clients. `echo` answers every delegation with the request.
- `src/live_lab/app.py` — the web page, one-time admission, and the control socket.

## Develop

```bash
uv run ruff check src tests
uv run pytest -q
```
