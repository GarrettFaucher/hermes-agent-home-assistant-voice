"""Let people talk to Assist for longer than its built-in limits.

Assist stops listening 15 seconds after the microphone opens, in the middle of a
sentence if need be, and takes 0.7 seconds of silence as the end of a request.
Neither can be configured for phones and browsers, so this adjusts the class that
decides it. Every Assist pipeline is affected, not only the ones using Hermes.
"""

from __future__ import annotations

from homeassistant.components.assist_pipeline.vad import VoiceCommandSegmenter
from homeassistant.core import callback

_POST_INIT = VoiceCommandSegmenter.__post_init__
_PROCESS = VoiceCommandSegmenter.process


@callback
def async_set_limits(longest: float, pause: float) -> None:
    """Allow requests of up to `longest` seconds, ended by `pause` seconds of silence.

    0 keeps Assist's own limit. The time to start talking stays at Assist's 15
    seconds, so a microphone opened by accident still closes. A satellite whose
    own setting asks for another pause than the default keeps it.
    """

    def post_init(self: VoiceCommandSegmenter) -> None:
        if pause and self.silence_seconds == VoiceCommandSegmenter.silence_seconds:
            self.silence_seconds = pause
        _POST_INIT(self)

    def process(
        self: VoiceCommandSegmenter,
        chunk_seconds: float,
        speech_probability: float | None,
    ) -> bool:
        waiting = not self.in_command
        listening = _PROCESS(self, chunk_seconds, speech_probability)
        if longest and waiting and self.in_command:
            self._timeout_seconds_left = longest
        return listening

    VoiceCommandSegmenter.__post_init__ = post_init
    VoiceCommandSegmenter.process = process


@callback
def async_restore_limits() -> None:
    """Put Assist's own limits back."""
    VoiceCommandSegmenter.__post_init__ = _POST_INIT
    VoiceCommandSegmenter.process = _PROCESS
