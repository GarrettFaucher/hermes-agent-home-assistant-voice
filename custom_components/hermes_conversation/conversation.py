"""Conversation agent that forwards Assist utterances to Hermes Agent."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator
import logging
import re
import time
from typing import Any, Literal

from homeassistant.components import conversation, persistent_notification
from homeassistant.components.assist_satellite import AssistSatelliteEntityFeature
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    EVENT_STATE_CHANGED,
    MATCH_ALL,
    STATE_UNAVAILABLE,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    intent,
    llm,
)
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util.ulid import ulid_now

from . import HermesConfigEntry
from .access import is_allowed
from .api import (
    HermesAuthError,
    HermesClient,
    HermesConnectionError,
    HermesError,
    ToolCall,
)
from .const import (
    CONF_CUE,
    CONF_HANDOFF,
    CONF_MODEL,
    CONF_PROMPT,
    CONF_RESET_PHRASES,
    CONF_STREAM,
    CONF_IDLE_RESET,
    CONF_SESSION_KEY,
    CONF_SILENCE,
    CONF_TIMEOUT,
    DEFAULT_CUE,
    DEFAULT_HANDOFF,
    DEFAULT_IDLE_RESET,
    DEFAULT_PROMPT,
    DEFAULT_RESET_PHRASES,
    DEFAULT_SILENCE,
    DEFAULT_STREAM,
    DEFAULT_TIMEOUT,
    DOMAIN,
    HANDOFF_MESSAGE,
    NOT_ALLOWED_MESSAGE,
    RESET_MESSAGE,
)
from .entity import hermes_device_info

_LOGGER = logging.getLogger(__name__)

# Markdown that TTS engines would read aloud literally.
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_SYMBOLS = re.compile(r"(\*\*|__|\*|`+|^#+\s*|^\s*[-*+]\s+|^>\s*)", re.MULTILINE)

# Endings Home Assistant treats as a question that keeps the mic open
# (see ChatLog.continue_conversation).
_QUESTION_ENDINGS = ("?", ";", "？")
# HA conversations remembered as linked to a different Hermes conversation.
_MAX_LINKED = 64
# How long after a late question was sent to a phone the next request from
# that phone still counts as the answer to it.
_PHONE_ANSWER_WINDOW = 600


# Sentence ends and paragraph breaks in a streamed reply. A sentence counts as
# finished only once something follows it, so "Dr." does not end one; a blank
# line ends the last sentence of a paragraph.
_SENTENCE_END = re.compile(r"[.!?](?=\s)|\n\s*\n")
_CODE_FENCE = "```"
# What ends every sentence handed to text-to-speech. Streaming engines speak a
# sentence once they see it is finished: Wyoming Piper at a blank line,
# wyoming_openai only when something follows the blank line, which is the space.
_SENTENCE_BREAK = "\n\n "


class _SentenceChunker:
    """Hand streamed reply text to TTS in whole, cleaned sentences.

    Streaming TTS finishes a sentence when the next one starts, so every piece
    ends in a sentence break (see _SENTENCE_BREAK); without it each sentence
    waits for the next and speech runs behind the text. Markdown is stripped
    per sentence. Text inside an open code fence is held back until the fence
    closes.
    """

    def __init__(self) -> None:
        self._buf = ""

    @property
    def held(self) -> str:
        """Raw text buffered but not yet handed on."""
        return self._buf

    def feed(self, text: str) -> str:
        """Add streamed text; return the sentences ready to be spoken."""
        self._buf += text
        searchable = self._buf
        if self._buf.count(_CODE_FENCE) % 2:
            # An open code fence: don't cut inside it.
            searchable = self._buf[: self._buf.rindex(_CODE_FENCE)]
        cut = 0
        for match in _SENTENCE_END.finditer(searchable):
            cut = match.end()
        if not cut:
            return ""
        ready, self._buf = self._buf[:cut], self._buf[cut:].lstrip(" \t")
        return self._finish(ready)

    def flush(self) -> str:
        """Return whatever is left."""
        ready, self._buf = self._buf, ""
        return self._finish(ready)

    @staticmethod
    def _finish(text: str) -> str:
        cleaned = _speakable(text)
        return f"{cleaned}{_SENTENCE_BREAK}" if cleaned else ""


class _ReplyStream:
    """Consumes one Hermes reply stream in the background.

    Sentences are cleaned and queued for the chat log while the raw text is
    kept, so a turn that is handed off or cancelled can announce whatever was
    left unsaid. The consumer task outlives the Assist turn.
    """

    def __init__(self, hermes: HermesClient, text: str, **kwargs: Any) -> None:
        self._hermes = hermes
        self._kwargs: dict[str, Any] = {"text": text, **kwargs}
        self._queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self._chunker = _SentenceChunker()
        self._parts: list[str] = []
        self._raw_len = 0
        self._spoken = 0
        self.error: HermesError | None = None
        # The turn ended with the hand-off message while Hermes was working.
        self.handed_off = False
        self.task: asyncio.Task[str] | None = None

    @property
    def spoken(self) -> int:
        """Raw characters of the reply the chat log has received."""
        return self._spoken

    @property
    def remainder(self) -> str:
        """Raw reply text the chat log has not received."""
        return "".join(self._parts)[self._spoken :]

    async def next(self, timeout: float | None = None) -> tuple[str, Any]:
        """Wait for the next event: a sentence, a tool call, the end, or an error.

        With a timeout, raises TimeoutError if nothing arrives in time.
        """
        if timeout is None or not self._queue.empty():
            return await self._queue.get()
        return await asyncio.wait_for(self._queue.get(), max(timeout, 0))

    def mark_spoken(self, raw_len: int) -> None:
        """Record that the chat log got the reply up to this raw position."""
        self._spoken = raw_len

    async def run(self) -> str:
        """Consume the whole stream; returns the full raw reply."""
        try:
            async for event in self._hermes.async_respond_stream(**self._kwargs):
                if isinstance(event, ToolCall):
                    # Hermes writes nothing while a tool runs: what it wrote
                    # before is spoken now, not when the tool is done.
                    if sentence := self._chunker.flush():
                        self._queue.put_nowait(("text", (sentence, self._raw_len)))
                    self._queue.put_nowait(("tool", event))
                    continue
                self._parts.append(event.text)
                self._raw_len += len(event.text)
                if sentence := self._chunker.feed(event.text):
                    self._queue.put_nowait(
                        ("text", (sentence, self._raw_len - len(self._chunker.held)))
                    )
            if sentence := self._chunker.flush():
                self._queue.put_nowait(("text", (sentence, self._raw_len)))
        except HermesError as err:
            self.error = err
            # Whatever was written but not yet spoken still gets spoken.
            if sentence := self._chunker.flush():
                self._queue.put_nowait(("text", (sentence, self._raw_len)))
            self._queue.put_nowait(("error", err))
        else:
            self._queue.put_nowait(("done", None))
        return "".join(self._parts)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HermesConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Hermes conversation entity."""
    async_add_entities([HermesConversationEntity(entry)])


@callback
def _is_satellite_event(data: EventStateChangedData) -> bool:
    return data["entity_id"].startswith("assist_satellite.")


def _speakable(text: str) -> str:
    """Strip markdown so it is not spoken literally."""
    text = _MD_LINK.sub(r"\1", text)
    text = _MD_SYMBOLS.sub("", text)
    return re.sub(r"\n{2,}", "\n", text).strip()


def _time_left(deadline: float | None) -> float | None:
    """Seconds until a monotonic deadline; None when there is none."""
    return None if deadline is None else deadline - time.monotonic()


class HermesConversationEntity(
    conversation.ConversationEntity,
    conversation.AbstractConversationAgent,
):
    """Hermes Agent as an Assist conversation agent."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, entry: HermesConfigEntry) -> None:
        """Initialize the agent."""
        self.entry = entry
        self._attr_unique_id = entry.entry_id
        self._attr_device_info = hermes_device_info(entry)
        # Hermes conversations with a handed-off request still running.
        self._background: set[str] = set()
        # Satellite entity_id -> (question it was asked, Hermes conversation
        # that asked it), for late answers delivered with start_conversation.
        self._follow_ups: dict[str, tuple[str, str]] = {}
        # Device id -> (Hermes conversation that asked a late question the
        # device could not be made to listen for, monotonic time it was sent).
        self._late_questions: dict[str, tuple[str, float]] = {}
        # HA conversation_id -> Hermes conversation name, when not the default.
        self._linked: OrderedDict[str, str] = OrderedDict()
        # Monotonic time of the last turn per Assist conversation.
        self._last_active: dict[str, float] = {}
        # Satellite entity_id -> monotonic time of its last state change, for timing logs.
        self._satellite_changed: dict[str, float] = {}

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Hermes handles any language its model does."""
        return MATCH_ALL

    @property
    def supports_streaming(self) -> bool:
        """Streaming lets Assist start speaking before the whole reply is written."""
        return bool(self.entry.options.get(CONF_STREAM, DEFAULT_STREAM))

    async def async_added_to_hass(self) -> None:
        """Register as an agent when added."""
        await super().async_added_to_hass()
        conversation.async_set_agent(self.hass, self.entry, self)
        self.async_on_remove(
            self.hass.bus.async_listen(
                EVENT_STATE_CHANGED,
                self._log_satellite_state,
                event_filter=_is_satellite_event,
            )
        )

    @callback
    def _log_satellite_state(self, event: Event[EventStateChangedData]) -> None:
        """Log voice pipeline stages as the satellite moves through them.

        Speech-to-text and text-to-speech run inside Home Assistant's Assist
        pipeline, not here. A satellite's state shows where it is:
        listening (mic open, speech-to-text running), processing (speech-to-text
        done, waiting on the agent), responding (text-to-speech playing), idle.
        """
        if not _LOGGER.isEnabledFor(logging.DEBUG):
            return
        now = time.monotonic()
        entity_id = event.data["entity_id"]
        old, new = event.data["old_state"], event.data["new_state"]
        previous = self._satellite_changed.get(entity_id)
        self._satellite_changed[entity_id] = now
        _LOGGER.debug(
            "[timing] %s: %s -> %s%s",
            entity_id,
            old.state if old else None,
            new.state if new else None,
            f" (after {now - previous:.2f} s in {old.state})"
            if previous is not None and old
            else "",
        )

    async def async_will_remove_from_hass(self) -> None:
        """Unregister the agent when removed."""
        conversation.async_unset_agent(self.hass, self.entry)
        await super().async_will_remove_from_hass()

    def _build_instructions(
        self, user_input: conversation.ConversationInput, *, resumed: bool = False
    ) -> str:
        """Combine the configured prompt with per-request context."""
        options = self.entry.options
        parts = [options.get(CONF_PROMPT, DEFAULT_PROMPT)]

        parts.append(self._device_context(user_input))
        parts.append(f"Reply in the language with code '{user_input.language}'.")
        # A resumed conversation already has the question in Hermes' history.
        if user_input.extra_system_prompt and not resumed:
            parts.append(user_input.extra_system_prompt)
        return "\n\n".join(p for p in parts if p)

    def _device_context(self, user_input: conversation.ConversationInput) -> str:
        """Describe the voice device that heard the request, and its music player."""
        device = (
            dr.async_get(self.hass).async_get(user_input.device_id)
            if user_input.device_id
            else None
        )
        if device is None:
            return ""
        name = device.name_by_user or device.name
        area_entry = (
            ar.async_get(self.hass).async_get_area(device.area_id)
            if device.area_id
            else None
        )
        if area_entry is None:
            return f'The user is talking to the voice device "{name}".'

        area = area_entry.name
        lines = [
            f'The user is talking to the voice device "{name}" in the {area}. When '
            f"they say 'here', 'the lights' or 'the music' without naming a room, "
            f"they mean the {area}."
        ]
        if player := self._music_player(area_entry.id):
            entity_id, platform = player
            line = (
                f"For music in the {area} (play, pause, next or previous track, "
                f"volume) use {entity_id}."
            )
            if platform == "music_assistant":
                line += (
                    " To start something new, call music_assistant.play_media on it "
                    "with media_id set to the artist, album, playlist or track."
                )
            lines.append(line)
        return " ".join(lines)

    def _music_player(self, area_id: str) -> tuple[str, str] | None:
        """Pick the best media player in an area for music requests.

        Prefers available players that can search (Music Assistant), then ones
        that can skip tracks, then any that can play media.
        """
        devices = dr.async_get(self.hass)
        best: tuple[tuple[bool, int], str, str] | None = None
        for entry in er.async_get(self.hass).entities.values():
            if entry.domain != "media_player" or entry.disabled:
                continue
            entry_area = entry.area_id
            if entry_area is None and entry.device_id:
                device = devices.async_get(entry.device_id)
                entry_area = device.area_id if device else None
            if entry_area != area_id:
                continue
            state = self.hass.states.get(entry.entity_id)
            if state is None:
                continue
            features = state.attributes.get(ATTR_SUPPORTED_FEATURES, 0)
            if features & MediaPlayerEntityFeature.SEARCH_MEDIA:
                rank = 3
            elif features & MediaPlayerEntityFeature.NEXT_TRACK:
                rank = 2
            elif features & MediaPlayerEntityFeature.PLAY_MEDIA:
                rank = 1
            else:
                continue
            score = (state.state != STATE_UNAVAILABLE, rank)
            if best is None or score > best[0]:
                best = (score, entry.entity_id, entry.platform)
        return (best[1], best[2]) if best else None

    def _hermes_conversation(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
    ) -> tuple[str, bool]:
        """Pick the Hermes conversation for this turn.

        Returns the conversation name and whether it resumes a question that
        was asked after a hand-off.
        """
        conversation_id = chat_log.conversation_id
        resumed = False
        if user_input.satellite_id and (
            follow_up := self._follow_ups.pop(user_input.satellite_id, None)
        ):
            # start_conversation opens a new HA conversation and passes the
            # question as extra_system_prompt on the next turn only.
            question, hermes_conversation = follow_up
            if user_input.extra_system_prompt == question:
                self._link(conversation_id, hermes_conversation)
                resumed = True

        # HA keeps conversation_id stable across follow-ups, so by default an
        # Assist conversation maps onto one Hermes session.
        idle_minutes = float(
            self.entry.options.get(CONF_IDLE_RESET, DEFAULT_IDLE_RESET)
        )
        last_active = self._last_active.get(conversation_id)
        if (
            idle_minutes
            and last_active is not None
            and time.monotonic() - last_active > idle_minutes * 60
        ):
            _LOGGER.debug(
                "No activity in %s for over %g min; starting a new Hermes session",
                conversation_id,
                idle_minutes,
            )
            self._link(
                conversation_id, f"homeassistant-{conversation_id}-{ulid_now()}"
            )
        if user_input.device_id and (
            asked := self._late_questions.pop(user_input.device_id, None)
        ):
            # A phone cannot be made to listen: the answer to a late question
            # comes as that device's next request, in a new HA conversation.
            hermes_conversation, asked_at = asked
            if time.monotonic() - asked_at < _PHONE_ANSWER_WINDOW:
                self._link(conversation_id, hermes_conversation)
        self._last_active[conversation_id] = time.monotonic()
        while len(self._last_active) > _MAX_LINKED:
            self._last_active.pop(next(iter(self._last_active)))

        name = self._linked.get(conversation_id, f"homeassistant-{conversation_id}")
        if name in self._background:
            # Hermes runs one turn per session at a time; don't queue a new
            # request behind a long-running one.
            name = f"{name}-{ulid_now()}"
            self._link(conversation_id, name)
        return name, resumed

    def _link(self, conversation_id: str, hermes_conversation: str) -> None:
        self._linked[conversation_id] = hermes_conversation
        self._linked.move_to_end(conversation_id)
        while len(self._linked) > _MAX_LINKED:
            self._linked.popitem(last=False)

    async def _async_handle_message(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
    ) -> conversation.ConversationResult:
        """Send the utterance to Hermes and speak its reply.

        Agent turns that use many tools can take minutes. If Hermes has not
        answered within the hand-off window, tell the user it is working, keep
        the request running, and announce the answer on the satellite later.
        """
        # Any signed-in user can pick this agent, whatever their default
        # assistant is, and Hermes can't tell them apart. A shared voice device
        # has no user, so it is refused too.
        if not is_allowed(self.entry, user_input.context.user_id):
            _LOGGER.info(
                "Refused a request from user %s, who is not on the list of people "
                "who may use Hermes",
                user_input.context.user_id,
            )
            return self._error(user_input, chat_log, NOT_ALLOWED_MESSAGE)

        turn_started = time.monotonic()
        _LOGGER.debug(
            "[timing] Assist handed over text (speech-to-text finished) %r: "
            "conversation=%s satellite=%s device=%s language=%s",
            user_input.text,
            chat_log.conversation_id,
            user_input.satellite_id,
            user_input.device_id,
            user_input.language,
        )
        options = self.entry.options
        reset_phrases = options.get(CONF_RESET_PHRASES, DEFAULT_RESET_PHRASES)
        if _is_reset(user_input.text, reset_phrases):
            if user_input.satellite_id:
                self._follow_ups.pop(user_input.satellite_id, None)
            conversation_id = chat_log.conversation_id
            self._link(
                conversation_id, f"homeassistant-{conversation_id}-{ulid_now()}"
            )
            _LOGGER.debug("[timing] Reset phrase handled locally, no request to Hermes")
            return self._reply(user_input, chat_log, RESET_MESSAGE)

        hermes_conversation, resumed = self._hermes_conversation(user_input, chat_log)
        instructions = self._build_instructions(user_input, resumed=resumed)
        _LOGGER.debug(
            "[timing] Local preparation done in %.3f s; handing %s to Hermes "
            "(resumed=%s, %d instruction chars)",
            time.monotonic() - turn_started,
            hermes_conversation,
            resumed,
            len(instructions),
        )

        if self.supports_streaming:
            return await self._async_handle_stream(
                user_input, chat_log, hermes_conversation, instructions, turn_started
            )

        request = self.hass.async_create_background_task(
            self.entry.runtime_data.client.async_respond(
                user_input.text,
                conversation=hermes_conversation,
                instructions=instructions,
                model=options.get(CONF_MODEL) or None,
                session_key=options.get(CONF_SESSION_KEY) or None,
                timeout=float(options.get(CONF_TIMEOUT, DEFAULT_TIMEOUT)),
            ),
            name=f"{DOMAIN} request {hermes_conversation}",
        )

        started = time.monotonic()
        try:
            if handoff := float(options.get(CONF_HANDOFF, DEFAULT_HANDOFF)):
                done, _ = await asyncio.wait({request}, timeout=handoff)
                if not done:
                    _LOGGER.info(
                        "Hermes still working after %.0f s; handing off %s",
                        handoff,
                        hermes_conversation,
                    )
                    self._hand_off(request, user_input, hermes_conversation)
                    return self._reply(user_input, chat_log, HANDOFF_MESSAGE)
            # Shield so a cancelled Assist turn doesn't abort the Hermes request.
            reply = await asyncio.shield(request)
        except asyncio.CancelledError:
            _LOGGER.warning(
                "Assist cancelled the turn after %.1f s while waiting for Hermes; "
                "the answer will be announced when it is ready",
                time.monotonic() - started,
            )
            self._hand_off(request, user_input, hermes_conversation)
            raise
        except HermesError as err:
            return self._error(user_input, chat_log, self._failure_message(err))
        self._last_active[chat_log.conversation_id] = time.monotonic()
        _LOGGER.debug(
            "[timing] Hermes answered %s in %.2f s (%d chars)",
            hermes_conversation,
            time.monotonic() - started,
            len(reply),
        )
        result = self._reply(user_input, chat_log, reply)
        # The chat log only looks for a trailing question mark.
        result.continue_conversation = self._needs_follow_up(
            result.response.speech["plain"]["speech"]
        )
        _LOGGER.debug(
            "[timing] Returning reply to Assist for text-to-speech: "
            "continue_conversation=%s, %.2f s since text arrived",
            result.continue_conversation,
            time.monotonic() - turn_started,
        )
        return result

    async def _async_handle_stream(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
        hermes_conversation: str,
        instructions: str,
        turn_started: float,
    ) -> conversation.ConversationResult:
        """Stream the reply into the chat log so speech starts as it is written.

        Hand-off works as for a slow non-streaming turn: if Hermes has not
        started speaking within the hand-off window, the request keeps running
        and its answer is announced later. A turn cancelled mid-reply
        announces whatever was left unsaid.
        """
        options = self.entry.options
        stream = _ReplyStream(
            self.entry.runtime_data.client,
            user_input.text,
            conversation=hermes_conversation,
            instructions=instructions,
            model=options.get(CONF_MODEL) or None,
            session_key=options.get(CONF_SESSION_KEY) or None,
            timeout=float(options.get(CONF_TIMEOUT, DEFAULT_TIMEOUT)),
        )
        stream.task = self.hass.async_create_background_task(
            stream.run(), name=f"{DOMAIN} stream {hermes_conversation}"
        )
        handoff = float(options.get(CONF_HANDOFF, DEFAULT_HANDOFF))
        deadline = turn_started + handoff if handoff else None
        # Once something was said, how long Hermes may work without a word.
        silence = float(options.get(CONF_SILENCE, DEFAULT_SILENCE)) or handoff
        try:
            try:
                kind, payload = await stream.next(_time_left(deadline))
            except TimeoutError:
                _LOGGER.info(
                    "Hermes still working after %.0f s; handing off %s",
                    handoff,
                    hermes_conversation,
                )
                self._hand_off_stream(stream, user_input, hermes_conversation)
                return self._reply(user_input, chat_log, HANDOFF_MESSAGE)
            if kind == "error":
                return self._error(user_input, chat_log, self._failure_message(payload))
            if kind == "done":
                # The stream ended before Hermes said anything.
                return self._reply(user_input, chat_log, "")
            _LOGGER.debug(
                "[timing] Hermes %s %s after %.2f s",
                "started speaking" if kind == "text" else "went to work",
                hermes_conversation,
                time.monotonic() - turn_started,
            )
            async for _content in chat_log.async_add_delta_content_stream(
                user_input.agent_id,
                self._drain_stream(stream, kind, payload, silence, deadline),
            ):
                pass
            if stream.handed_off:
                _LOGGER.info(
                    "Hermes still working, nothing new to say for %.0f s; handing off %s",
                    silence if stream.spoken else handoff,
                    hermes_conversation,
                )
                self._hand_off_stream(stream, user_input, hermes_conversation)
        except asyncio.CancelledError:
            _LOGGER.warning(
                "Assist cancelled the turn after %.1f s while Hermes was answering; "
                "the rest of the answer will be announced",
                time.monotonic() - turn_started,
            )
            self._hand_off_stream(stream, user_input, hermes_conversation)
            raise
        self._last_active[chat_log.conversation_id] = time.monotonic()
        result = conversation.async_get_result_from_chat_log(user_input, chat_log)
        _LOGGER.debug(
            "[timing] Returning streamed reply to Assist for text-to-speech: "
            "continue_conversation=%s, %.2f s since text arrived",
            result.continue_conversation,
            time.monotonic() - turn_started,
        )
        return result

    async def _drain_stream(
        self,
        stream: _ReplyStream,
        kind: str,
        payload: Any,
        silence: float,
        deadline: float | None,
    ) -> AsyncIterator[conversation.AssistantContentDeltaDict]:
        """Hand the reply's sentences and tool calls to the chat log as deltas.

        Assist starts text-to-speech at a tool call that follows some text, so
        what was said before Hermes went to work is heard while it works. If
        Hermes went to work without a word, the working cue is said for it.

        From then on the audio stream is open, and a player that gets no audio
        for longer than its read timeout fetches it again and plays everything
        said so far once more (the Android app before 2026.12.2 waits 30 s). So
        while Hermes works, silence is bounded: nothing new within the allowed
        silence after the last sentence ends the turn with the hand-off
        message, and the rest of the answer is delivered later.
        """
        cue = _speakable(self.entry.options.get(CONF_CUE, DEFAULT_CUE))
        # A tool ran since the current assistant message began: what Hermes
        # writes next is a new message, so the turn's result is the answer
        # without what was said before the work.
        worked = False
        yield {"role": "assistant"}
        while True:
            if kind == "text":
                if worked:
                    yield {"role": "assistant"}
                    worked = False
                sentence, raw_len = payload
                stream.mark_spoken(raw_len)
                yield {"content": sentence}
                if silence:
                    deadline = time.monotonic() + silence
            elif kind == "tool":
                if cue and not stream.spoken:
                    yield {"content": f"{cue}{_SENTENCE_BREAK}"}
                    cue = ""
                    if silence:
                        deadline = time.monotonic() + silence
                worked = True
                yield {
                    "tool_calls": [
                        llm.ToolInput(
                            tool_name=payload.name,
                            tool_args=payload.arguments,
                            id=payload.call_id,
                            external=True,
                        )
                    ]
                }
            elif kind == "error":
                # The reply stopped mid-sentence: end the turn with the
                # spoken error instead of silence.
                if worked:
                    yield {"role": "assistant"}
                yield {"content": self._failure_message(payload)}
                return
            else:
                if not stream.spoken:
                    yield {
                        "role": "assistant",
                        "content": "Hermes didn't return an answer.",
                    }
                return
            try:
                # Mid-answer Hermes is writing, not working: no limit there.
                kind, payload = await stream.next(
                    _time_left(deadline) if worked or not stream.spoken else None
                )
            except TimeoutError:
                stream.handed_off = True
                yield {"role": "assistant", "content": HANDOFF_MESSAGE}
                return

    def _hand_off_stream(
        self,
        stream: _ReplyStream,
        user_input: conversation.ConversationInput,
        hermes_conversation: str,
    ) -> None:
        """Let a streaming request finish in the background and deliver it later."""
        self._background.add(hermes_conversation)
        self.hass.async_create_background_task(
            self._async_announce_stream_when_done(
                stream, user_input, hermes_conversation
            ),
            name=f"{DOMAIN} announce {hermes_conversation}",
        )

    async def _async_announce_stream_when_done(
        self,
        stream: _ReplyStream,
        user_input: conversation.ConversationInput,
        hermes_conversation: str,
    ) -> None:
        """Wait for a handed-off stream and deliver whatever was not spoken."""
        try:
            await stream.task
            if stream.error is not None:
                message = self._failure_message(stream.error)
            elif stream.spoken and not stream.remainder.strip():
                # The whole reply was spoken before the turn ended.
                return
            else:
                message = (
                    _speakable(stream.remainder) or "Hermes didn't return an answer."
                )
        finally:
            self._background.discard(hermes_conversation)
        await self._async_deliver(user_input, message, hermes_conversation)

    def _failure_message(self, err: HermesError) -> str:
        """Spoken text for a failed request; ask for a new key if it was rejected."""
        if isinstance(err, HermesAuthError):
            self.entry.async_start_reauth(self.hass)
        return _error_message(err)

    @staticmethod
    def _needs_follow_up(text: str) -> bool:
        """Whether a reply waits for the user's answer: it ends in a question mark."""
        return text.rstrip().endswith(_QUESTION_ENDINGS)

    def _hand_off(
        self,
        request: asyncio.Task[str],
        user_input: conversation.ConversationInput,
        hermes_conversation: str,
    ) -> None:
        """Let a request finish in the background and deliver it later."""
        self._background.add(hermes_conversation)
        self.hass.async_create_background_task(
            self._async_announce_when_done(request, user_input, hermes_conversation),
            name=f"{DOMAIN} announce {hermes_conversation}",
        )

    async def _async_announce_when_done(
        self,
        request: asyncio.Task[str],
        user_input: conversation.ConversationInput,
        hermes_conversation: str,
    ) -> None:
        """Wait for a handed-off request and deliver its answer."""
        try:
            message = _speakable(await request) or "Hermes didn't return an answer."
        except HermesError as err:
            message = self._failure_message(err)
        finally:
            self._background.discard(hermes_conversation)
        await self._async_deliver(user_input, message, hermes_conversation)

    async def _async_deliver(
        self,
        user_input: conversation.ConversationInput,
        message: str,
        hermes_conversation: str,
    ) -> None:
        """Speak a late answer on the satellite or phone that asked, else notify.

        A question is delivered with start_conversation so the satellite
        listens for the answer, which then continues the same Hermes
        conversation. A phone cannot be made to listen: its next request
        continues that conversation instead.
        """
        satellite_id = user_input.satellite_id
        state = self.hass.states.get(satellite_id) if satellite_id else None
        features = state.attributes.get(ATTR_SUPPORTED_FEATURES, 0) if state else 0

        if features & AssistSatelliteEntityFeature.START_CONVERSATION and (
            self._needs_follow_up(message)
        ):
            # Record before calling: the satellite may start listening before
            # the service call returns.
            self._follow_ups[satellite_id] = (message, hermes_conversation)
            try:
                await self.hass.services.async_call(
                    "assist_satellite",
                    "start_conversation",
                    {
                        ATTR_ENTITY_ID: satellite_id,
                        "start_message": message,
                        "extra_system_prompt": message,
                    },
                    blocking=True,
                )
            except HomeAssistantError as err:
                self._follow_ups.pop(satellite_id, None)
                _LOGGER.warning(
                    "Could not start a conversation on %s: %s", satellite_id, err
                )
            else:
                return

        if features & AssistSatelliteEntityFeature.ANNOUNCE:
            try:
                await self.hass.services.async_call(
                    "assist_satellite",
                    "announce",
                    {ATTR_ENTITY_ID: satellite_id, "message": message},
                    blocking=True,
                )
            except HomeAssistantError as err:
                _LOGGER.warning("Could not announce on %s: %s", satellite_id, err)
            else:
                return
        if device_id := user_input.device_id:
            if self._needs_follow_up(message):
                self._late_questions[device_id] = (hermes_conversation, time.monotonic())
            if self._push_to_phone(device_id, message):
                return
        persistent_notification.async_create(self.hass, message, title="Hermes Agent")

    @callback
    def _push_to_phone(self, device_id: str, message: str) -> bool:
        """Send a late answer to the phone that asked; Android reads it out.

        Only the Home Assistant app's own connection to this server is used
        (its persistent connection setting). Without one the answer would
        travel through the app vendor's cloud push service, so that phone is
        left to the persistent notification, and so is an answer the app
        does not confirm.
        """
        device = dr.async_get(self.hass).async_get(device_id)
        channels = self.hass.data.get("mobile_app", {}).get("push_channel", {})
        for entry_id in device.config_entries if device else ():
            entry = self.hass.config_entries.async_get_entry(entry_id)
            if entry is None or entry.domain != "mobile_app":
                continue
            if (channel := channels.get(entry.data.get("webhook_id"))) is None:
                _LOGGER.info(
                    "%s has no local push connection; its late answer stays a "
                    "persistent notification",
                    entry.title,
                )
                return False

            async def unconfirmed(_data: dict[str, Any]) -> None:
                persistent_notification.async_create(
                    self.hass, message, title="Hermes Agent"
                )

            async def unspoken(_data: dict[str, Any]) -> None:
                """The text notification's own fallback covers this answer."""

            channel.async_send_notification(
                {"message": message, "title": "Hermes Agent"}, unconfirmed
            )
            if entry.data.get("os_name") == "Android":
                channel.async_send_notification(
                    {"message": "TTS", "data": {"tts_text": message}}, unspoken
                )
            _LOGGER.debug("Late answer sent to %s over local push", entry.title)
            return True
        return False

    @staticmethod
    def _reply(
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
        reply: str,
    ) -> conversation.ConversationResult:
        chat_log.async_add_assistant_content_without_tools(
            conversation.AssistantContent(
                agent_id=user_input.agent_id,
                content=_speakable(reply) or "Hermes didn't return an answer.",
            )
        )
        return conversation.async_get_result_from_chat_log(user_input, chat_log)

    @staticmethod
    def _error(
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
        message: str,
    ) -> conversation.ConversationResult:
        response = intent.IntentResponse(language=user_input.language)
        response.async_set_error(intent.IntentResponseErrorCode.UNKNOWN, message)
        return conversation.ConversationResult(
            response=response, conversation_id=chat_log.conversation_id
        )


def _error_message(err: HermesError) -> str:
    """Spoken text for a failed Hermes request."""
    if isinstance(err, HermesAuthError):
        return "Hermes rejected the API key."
    if isinstance(err, HermesConnectionError):
        _LOGGER.warning("Hermes request failed: %s", err)
        return "Sorry, I couldn't reach Hermes in time."
    _LOGGER.error("Hermes returned an error: %s", err)
    return "Sorry, Hermes had a problem."


def _normalize(text: str) -> str:
    """Lowercase and strip punctuation, as STT output varies ("Start over.")."""
    return " ".join(re.sub(r"[^\w\s']", " ", text.lower()).split())


def _is_reset(text: str, phrases: str) -> bool:
    """Whether the utterance is one of the comma-separated reset phrases."""
    wanted = {_normalize(p) for p in phrases.split(",")} - {""}
    return _normalize(text) in wanted
