"""КОМЕТА (lk.cometa.ru): electricity meter data from the cloud cabinet."""

from __future__ import annotations

import asyncio

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import CometaClient
from .coordinator import CometaCoordinator

PLATFORMS = [Platform.SENSOR]

CometaConfigEntry = ConfigEntry["CometaCoordinator"]

# Home Assistant writes a newly added entry to disk only after its setup has
# finished. If the cabinet is slow and setup is interrupted (e.g. by a restart),
# the entry is lost. So setup never waits longer than this: if the cabinet is
# slow, it ends with "not ready" and Home Assistant retries in the background.
SETUP_TIMEOUT = 15


async def async_setup_entry(hass: HomeAssistant, entry: CometaConfigEntry) -> bool:
    """Set up from a config entry."""
    # A private session: the cabinet uses a cookie session, which must not be
    # shared with other integrations.
    session = async_create_clientsession(hass, cookie_jar=aiohttp.CookieJar())
    client = CometaClient(session, entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD])
    coordinator = CometaCoordinator(hass, entry, client)
    try:
        async with asyncio.timeout(SETUP_TIMEOUT):
            await coordinator.async_config_entry_first_refresh()
    except TimeoutError as err:
        raise ConfigEntryNotReady(
            f"lk.cometa.ru не ответил за {SETUP_TIMEOUT} с, повторю позже"
        ) from err

    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_options_updated(hass: HomeAssistant, entry: CometaConfigEntry) -> None:
    """Options (transformer ratio) changed: reload to apply them."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: CometaConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

