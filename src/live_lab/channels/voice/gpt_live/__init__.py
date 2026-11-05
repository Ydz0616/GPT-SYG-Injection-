"""Browser Live on the Live API (gpt-live-1).

The browser is the WebRTC peer of the Live session; the server creates the session for
the browser's offer, joins its sideband, and runs each client delegation through the
ordinary Hidden Layer pipeline. `session` is the provider connection, `delegation` the
delegated turn, `bridge` the call."""

from .bridge import GptLiveBridge

__all__ = ["GptLiveBridge"]
