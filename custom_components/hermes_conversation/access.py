"""Who may talk to Hermes."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry

from .const import CONF_ALLOWED_USERS


def is_allowed(entry: ConfigEntry, user_id: str | None) -> bool:
    """Whether this Home Assistant user may talk to Hermes; an empty list allows everyone."""
    allowed = entry.options.get(CONF_ALLOWED_USERS)
    return not allowed or user_id in allowed
