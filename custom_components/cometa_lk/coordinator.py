"""Data coordinator for the КОМЕТА integration."""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import CometaAuthError, CometaClient, CometaConnectionError
from .const import CONF_CT_PRIMARY, CONF_CT_RATIO, CONF_DEVICE_IDS, DOMAIN, UPDATE_INTERVAL
from .parser import (
    TZ,
    ParseError,
    estimate_current_readings,
    parse_info,
    parse_last_usage,
    parse_power_quality,
    parse_report_table,
)

_LOGGER = logging.getLogger(__name__)

# component name -> (fetch kind, report kind / None)
_REPORTS = {
    "usage_hh": "hh-hours",
    "usage_days": "hh-days",
    "usage_months": "hh-months",
}


class CometaCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Fetches and parses all pages for every configured device."""

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: CometaClient
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client
        self.device_ids: list[str] = list(entry.data[CONF_DEVICE_IDS])

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        now = datetime.now(TZ)
        result: dict[str, dict[str, Any]] = {}
        failures = 0
        # one login up front, so the parallel page requests share the session
        try:
            await self.client.async_ensure_login()
        except CometaAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except CometaConnectionError as err:
            raise UpdateFailed(f"Cannot log in to lk.cometa.ru: {err}") from err
        for device_id in self.device_ids:
            previous = (self.data or {}).get(device_id, {})
            try:
                result[device_id], failed = await self._fetch_device(
                    device_id, now, previous
                )
            except CometaAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            failures += failed
        if failures and failures >= len(self.device_ids) * 5:
            raise UpdateFailed("Could not load any data from lk.cometa.ru")
        return result

    async def _fetch_device(
        self, device_id: str, now: datetime, previous: dict[str, Any]
    ) -> tuple[dict[str, Any], int]:
        """Fetch every page of one device. A failing page keeps its old value."""
        data: dict[str, Any] = dict(previous)
        failed = 0

        async def run(name: str, coro, parse) -> None:
            nonlocal failed
            html: str | None = None
            try:
                html = await coro
                data[name] = parse(html)
            except CometaAuthError:
                raise
            except ParseError as err:
                # The page markup has probably changed: dump a fragment so the
                # new selectors can be written straight from the log.
                failed += 1
                _LOGGER.warning(
                    "%s: cannot update %s: %s. Page fragment: %s",
                    device_id,
                    name,
                    err,
                    (html or "")[:2000],
                )
            except CometaConnectionError as err:
                failed += 1
                _LOGGER.warning("%s: cannot update %s: %s", device_id, name, err)

        async def info() -> None:
            try:
                data["info"] = parse_info(await self.client.async_get_info(device_id))
            except CometaConnectionError as err:
                _LOGGER.debug("%s: info page unavailable: %s", device_id, err)
                data["info"] = {}

        # All pages are requested at once (like the cabinet page itself does), so
        # a slow site delays the update by one request timeout, not by six.
        jobs = [
            run(
                "readings",
                self.client.async_get_last_usage(device_id),
                parse_last_usage,
            ),
            run(
                "power",
                self.client.async_get_power_quality(device_id),
                lambda html: parse_power_quality(html, now),
            ),
        ]
        for name, kind in _REPORTS.items():
            jobs.append(
                run(
                    name,
                    self.client.async_get_report(device_id, kind),
                    lambda html: parse_report_table(html, now),
                )
            )
        if "info" not in data:  # static, fetched once
            jobs.append(info())
        await asyncio.gather(*jobs)

        shown, usage = self._apply_ct_ratio(data.get("readings"), data.get("usage_days"))
        data["readings_shown"] = shown
        data["ct_ratio"], data["ct_primary"] = self.ct_ratio, self.ct_primary
        data["estimate"] = estimate_current_readings(shown, usage)
        data["updated"] = now
        return data, failed

    @property
    def ct_ratio(self) -> float:
        try:
            return max(1.0, float(self.config_entry.options.get(CONF_CT_RATIO, 1)))
        except (TypeError, ValueError):
            return 1.0

    @property
    def ct_primary(self) -> bool:
        return bool(self.config_entry.options.get(CONF_CT_PRIMARY, False))

    def _apply_ct_ratio(self, readings, usage_days):
        """Bring readings and consumption to the same units.

        Raw data stay untouched in `data` (a page that fails to load keeps its
        old raw value, so scaling here never compounds).
        """
        ratio = self.ct_ratio
        if ratio == 1 or not readings:
            return readings, usage_days
        if self.ct_primary:  # real kWh: readings x ratio, consumption as published
            shown = {
                "as_of": readings["as_of"],
                "values": {
                    name: None if value is None else round(value * ratio, 3)
                    for name, value in readings["values"].items()
                },
            }
            return shown, usage_days
        # as on the meter: consumption / ratio
        usage = [
            (stamp, {name: None if v is None else v / ratio for name, v in vals.items()})
            for stamp, vals in (usage_days or [])
        ]
        return readings, usage

