"""Tests for how long Assist listens."""

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.components.assist_pipeline.vad import VoiceCommandSegmenter
from homeassistant.core import HomeAssistant

from custom_components.hermes_conversation.const import CONF_LISTEN_MAX, CONF_LISTEN_PAUSE

CHUNK = 0.01


def listen(*parts: tuple[float, float], **settings: float) -> float | None:
    """Feed (seconds, speech probability) parts; return when listening ended, if it did."""
    segmenter = VoiceCommandSegmenter(**settings)
    heard = 0
    for seconds, probability in parts:
        for _ in range(round(seconds / CHUNK)):
            heard += 1
            if not segmenter.process(CHUNK, probability):
                return round(heard * CHUNK, 2)
    return None


async def test_long_request_is_not_cut_off(
    hass: HomeAssistant, setup_entry: MockConfigEntry
) -> None:
    """A minute of talking with thinking pauses is one request."""
    talk = [(1.5, 0.0)] + [(8, 1.0), (1.2, 0.0)] * 7
    assert listen(*talk) is None
    assert listen(*talk, (3, 0.0)) == pytest.approx(66.2, abs=0.1)


async def test_listening_still_ends(
    hass: HomeAssistant, setup_entry: MockConfigEntry
) -> None:
    """Silence ends at 15 s, a short command after the pause, noise at the maximum."""
    assert listen((60, 0.0)) == pytest.approx(15, abs=0.05)
    assert listen((2, 1.0), (10, 0.0)) == pytest.approx(3.5, abs=0.05)
    assert listen((300, 1.0)) == pytest.approx(120.3, abs=0.05)


async def test_satellite_pause_setting_is_kept(
    hass: HomeAssistant, setup_entry: MockConfigEntry
) -> None:
    """A satellite set to "aggressive" still ends quickly."""
    assert listen((2, 1.0), (10, 0.0), silence_seconds=0.25) == pytest.approx(2.25, abs=0.05)


async def test_zero_and_unload_leave_assist_alone(
    hass: HomeAssistant, setup_entry: MockConfigEntry
) -> None:
    """0 means Assist's own limits, and so does removing the integration."""
    hass.config_entries.async_update_entry(
        setup_entry, options={**setup_entry.options, CONF_LISTEN_MAX: 0, CONF_LISTEN_PAUSE: 0}
    )
    await hass.config_entries.async_reload(setup_entry.entry_id)
    assert listen((60, 1.0)) == pytest.approx(15, abs=0.05)
    assert listen((2, 1.0), (10, 0.0)) == pytest.approx(2.7, abs=0.05)

    hass.config_entries.async_update_entry(
        setup_entry, options={**setup_entry.options, CONF_LISTEN_MAX: 60, CONF_LISTEN_PAUSE: 2}
    )
    await hass.config_entries.async_reload(setup_entry.entry_id)
    assert listen((300, 1.0)) == pytest.approx(60.3, abs=0.05)

    assert await hass.config_entries.async_unload(setup_entry.entry_id)
    assert listen((60, 1.0)) == pytest.approx(15, abs=0.05)
