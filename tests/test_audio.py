import asyncio
import base64
import io
import wave
from types import SimpleNamespace

from live_lab import trace
from live_lab.channels.voice import phone_audio
from live_lab.config import Settings


def _recorder(**keys):
    settings = Settings(_env_file=None, langfuse_public_key=keys.get("pk", ""),
                        langfuse_secret_key=keys.get("sk", ""))
    root = SimpleNamespace(settings=settings, pool=None)
    return phone_audio.Recorder(root, "WEBcall", "ada", "trace-1", "span-1", codec="pcm16")


def _frame(seconds: float) -> str:
    return base64.b64encode(b"\x01\x00" * int(24_000 * seconds)).decode()


def test_segments_are_five_second_playable_wavs():
    rec = _recorder()
    rec.feed("input", _frame(6))
    rec.feed("output", _frame(1))
    assert rec.stored == 1
    rec.flush()
    assert rec.stored == 3
    first = rec._pending[0]
    with wave.open(io.BytesIO(first.content)) as w:
        assert (w.getframerate(), w.getsampwidth(), w.getnframes()) == (24_000, 2, 120_000)
    assert [(s.direction, s.sequence) for s in rec._pending] == [("input", 0), ("input", 1), ("output", 0)]


def test_export_uploads_and_emits_trace_lab_events(monkeypatch):
    uploads, events = [], []
    monkeypatch.setattr(trace, "upload_media", lambda settings, **kw: uploads.append(kw) or
                        f"@@@langfuseMedia:type=audio/wav|id=m{len(uploads)}|source=bytes@@@")

    class _Obs:
        def __init__(self, name, **kw):
            events.append((name, kw))

        def __enter__(self):
            return None

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(trace, "start_observation", _Obs)
    rec = _recorder(pk="pk", sk="sk")
    rec.feed("input", _frame(5))
    rec.feed("output", _frame(2))
    rec.flush()
    asyncio.run(rec.export_pending())
    assert rec.exported == 2 and not rec._pending
    assert [u["field"] for u in uploads] == ["input", "output"]
    assert [e[0] for e in events] == ["caller_audio", "assistant_audio"]
    assert events[0][1]["input"].startswith("@@@langfuseMedia:type=audio/wav|id=m1")
    assert events[1][1]["metadata"]["seconds"] == 2.0


def test_without_langfuse_nothing_is_kept():
    rec = _recorder()
    rec.feed("input", _frame(5))
    asyncio.run(rec.export_pending())
    assert rec.exported == 0 and not rec._pending
