"""Config flow for КОМЕТА (lk.cometa.ru).

One config entry = one meter (or several, if listed). An account may hold
hundreds of meters, so add the integration once per meter you need.
"""

from __future__ import annotations

import re
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import CometaAuthError, CometaClient, CometaConnectionError, CometaError
from .const import CONF_CT_PRIMARY, CONF_CT_RATIO, CONF_DEVICE_ID, CONF_DEVICE_IDS, DOMAIN
from .parser import extract_device_id, parse_info


def split_tokens(raw: str) -> list[str]:
    """Split the "meter" field into separate items (comma / space / newline)."""
    return [t for t in re.split(r"[,;\s]+", (raw or "").strip()) if t]


class CometaConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return CometaOptionsFlow()

    async def _async_check(
        self, username: str, password: str, tokens: list[str]
    ) -> tuple[list[str], str | None, dict[str, str]]:
        """Log in and resolve the meters. Returns (ids, serial for title, errors).

        Each token is a device id, a page URL containing the id, or a serial
        number. With no tokens the account must contain exactly one device.
        """
        session = async_create_clientsession(self.hass, cookie_jar=aiohttp.CookieJar())
        client = CometaClient(session, username, password)
        try:
            await client.async_login()
            candidates: list[str] = []
            if not tokens:
                found = await client.async_discover_devices()
                if len(found) > 1:
                    return [], None, {"base": "multiple_devices"}
                candidates = found
            for token in tokens:
                device_id = extract_device_id(token)
                if device_id:
                    candidates.append(device_id)
                elif re.fullmatch(r"[0-9A-Za-z-]{3,}", token):
                    device_id = await client.async_find_device_by_serial(token)
                    if not device_id:
                        return [], None, {"base": "serial_not_found"}
                    candidates.append(device_id)
                else:
                    return [], None, {"base": "bad_device_id"}

            ids = [d for d in dict.fromkeys(candidates) if await client.async_is_meter(d)]
            if not ids:
                return [], None, {"base": "device_unavailable" if tokens else "no_devices"}

            serial = None
            try:
                serial = parse_info(await client.async_get_info(ids[0])).get("serial")
            except CometaError:
                pass
            return ids, serial, {}
        except CometaAuthError:
            return [], None, {"base": "invalid_auth"}
        except CometaConnectionError:
            return [], None, {"base": "cannot_connect"}
        # The session is not closed here: sessions made by
        # async_create_clientsession belong to Home Assistant, which closes them
        # itself (closing one from an integration is reported as a bug).

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME].strip()
            ids, serial, errors = await self._async_check(
                username,
                user_input[CONF_PASSWORD],
                split_tokens(user_input.get(CONF_DEVICE_ID, "")),
            )
            if not errors:
                await self.async_set_unique_id(f"{username.lower()}:{','.join(sorted(ids))}")
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"КОМЕТА {serial}" if serial else f"КОМЕТА {username}",
                    data={
                        CONF_USERNAME: username,
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_DEVICE_IDS: ids,
                    },
                )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME): str,
                    vol.Required(CONF_PASSWORD): str,
                    vol.Optional(CONF_DEVICE_ID, default=""): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME].strip()
            _, _, errors = await self._async_check(
                username,
                user_input[CONF_PASSWORD],
                list(entry.data[CONF_DEVICE_IDS]),
            )
            if not errors:
                # The unique id is built from the login, so it must be updated
                # together with the credentials.
                new_unique_id = f"{username.lower()}:{','.join(sorted(entry.data[CONF_DEVICE_IDS]))}"
                if new_unique_id != entry.unique_id and any(
                    other.unique_id == new_unique_id
                    and other.entry_id != entry.entry_id
                    for other in self.hass.config_entries.async_entries(DOMAIN)
                ):
                    return self.async_abort(reason="already_configured")
                self.hass.config_entries.async_update_entry(
                    entry,
                    data={
                        **entry.data,
                        CONF_USERNAME: username,
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    },
                    unique_id=new_unique_id,
                )
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reauth_successful")
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME, default=entry.data[CONF_USERNAME]): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            ),
            description_placeholders={"username": entry.data[CONF_USERNAME]},
            errors=errors,
        )


class CometaOptionsFlow(OptionsFlow):
    """Transformer ratio for meters connected through current transformers."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        options = self.config_entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_CT_RATIO, default=float(options.get(CONF_CT_RATIO, 1))
                    ): vol.All(vol.Coerce(float), vol.Range(min=1, max=10000)),
                    vol.Required(
                        CONF_CT_PRIMARY, default=bool(options.get(CONF_CT_PRIMARY, False))
                    ): bool,
                }
            ),
        )
