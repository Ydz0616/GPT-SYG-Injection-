"""Trace Lab finds voice runs by these names; renaming any of them hides lab calls from it."""

from live_lab.channels.voice.gpt_live import vocab


def test_root_trace_name_is_web_live_call():
    assert vocab.TRACE_NAME == "web_live_call"


def test_redaction_masks_contacts_in_redacted_mode():
    text = "call me at +1 415 555 0101 or ada@example.com"
    redacted = vocab.redact(text, "redacted")
    assert "ada@example.com" not in redacted and "555 0101" not in redacted
