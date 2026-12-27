"""Tests for the list of people who may use Hermes."""

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from homeassistant.components import conversation
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import Unauthorized

from .common import ENTITY_ID, RESPONSES, hermes_response, posts
from custom_components.hermes_conversation.const import (
    CONF_ALLOWED_USERS,
    CONF_TIMEOUT,
    DOMAIN,
    NOT_ALLOWED_MESSAGE,
)


async def _say(hass: HomeAssistant, text: str, user_id: str | None) -> str:
    result = await conversation.async_converse(
        hass, text, None, Context(user_id=user_id), agent_id=ENTITY_ID
    )
    return result.response.speech["plain"]["speech"]


async def _ask(hass: HomeAssistant, user_id: str | None):
    return await hass.services.async_call(
        DOMAIN,
        "ask",
        {"message": "What is on my calendar?"},
        blocking=True,
        return_response=True,
        context=Context(user_id=user_id),
    )


@pytest.fixture
async def only_owner(
    hass: HomeAssistant, setup_entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> MockConfigEntry:
    hass.config_entries.async_update_entry(
        setup_entry, options={**setup_entry.options, CONF_ALLOWED_USERS: ["owner"]}
    )
    await hass.async_block_till_done()
    aioclient_mock.post(RESPONSES, json=hermes_response("Two meetings."))
    return setup_entry


@pytest.mark.parametrize("user_id", ["partner", None])
@pytest.mark.parametrize("text", ["What is on my calendar?", "start over"])
async def test_assist_refuses_others(
    hass: HomeAssistant, only_owner, aioclient_mock: AiohttpClientMocker, user_id, text
) -> None:
    assert await _say(hass, text, user_id) == NOT_ALLOWED_MESSAGE
    assert not posts(aioclient_mock)


async def test_assist_lets_the_listed_user_in(
    hass: HomeAssistant, only_owner, aioclient_mock: AiohttpClientMocker
) -> None:
    assert "Two meetings." in await _say(hass, "What is on my calendar?", "owner")


async def test_ask_refuses_others_but_not_automations(
    hass: HomeAssistant, only_owner, aioclient_mock: AiohttpClientMocker
) -> None:
    with pytest.raises(Unauthorized):
        await _ask(hass, "partner")
    assert not posts(aioclient_mock)
    assert (await _ask(hass, "owner"))["text"] == "Two meetings."
    assert (await _ask(hass, None))["text"] == "Two meetings."


async def test_empty_list_lets_everyone_in(
    hass: HomeAssistant, setup_entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(RESPONSES, json=hermes_response("Hello."))
    assert "Hello." in await _say(hass, "Hi", "partner")
    assert (await _ask(hass, "partner"))["text"] == "Hello."


async def test_options_keep_a_deleted_user_listed(
    hass: HomeAssistant, only_owner: MockConfigEntry
) -> None:
    """Saving the form after the only listed user is gone must not open Hermes to all."""
    MockUser(id="partner", name="Partner").add_to_hass(hass)
    result = await hass.config_entries.options.async_init(only_owner.entry_id)
    field = next(k for k in result["data_schema"].schema if k == CONF_ALLOWED_USERS)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_ALLOWED_USERS: field.description["suggested_value"], CONF_TIMEOUT: 60},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert only_owner.options[CONF_ALLOWED_USERS] == ["owner"]
