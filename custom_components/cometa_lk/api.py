"""HTTP client for the lk.cometa.ru web cabinet (session + CSRF login, HTML pages)."""

from __future__ import annotations

import asyncio
import logging
import re
import time

import aiohttp
from yarl import URL

from .const import BASE_URL, DEVICES_PATH, LOGIN_PATH
from .parser import (
    ParseError,
    find_device_candidates,
    parse_device_ids,
    parse_info,
    parse_last_usage,
)

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT_S = 30
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)
# after a failed login, parallel requests do not repeat it for this long (seconds)
LOGIN_RETRY_PAUSE = 20


class CometaError(Exception):
    """Base error."""


class CometaAuthError(CometaError):
    """Wrong credentials or the session could not be (re)established."""


class CometaConnectionError(CometaError):
    """Network problem or an unexpected response from the site."""


def describe_error(err: BaseException, step: str) -> str:
    """Readable reason for a network error (str() of a timeout is empty)."""
    if isinstance(err, asyncio.TimeoutError):
        reason = f"сайт не ответил за {REQUEST_TIMEOUT_S} с"
    else:
        text = str(err).strip()
        reason = f"{type(err).__name__}: {text}" if text else type(err).__name__
    return f"{step}: {reason}"


class CometaClient:
    """Minimal client. Needs its own session with a cookie jar."""

    def __init__(
        self, session: aiohttp.ClientSession, username: str, password: str
    ) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._logged_in = False
        self._login_count = 0  # grows with every successful login
        self._login_error: tuple[float, CometaError] | None = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ auth
    async def async_login(self) -> None:
        """Log in: GET the form (csrf cookie + hidden token), then POST it."""
        login_url = f"{BASE_URL}{LOGIN_PATH}"
        params = {"next": "/user/devices/"}
        step = "открытие страницы входа"
        try:
            async with self._session.get(
                login_url, params=params, timeout=REQUEST_TIMEOUT
            ) as resp:
                html = await resp.text()
            token = None
            match = re.search(
                r"name=[\"']csrfmiddlewaretoken[\"'][^>]*value=[\"']([^\"']+)", html
            ) or re.search(
                r"value=[\"']([^\"']+)[\"'][^>]*name=[\"']csrfmiddlewaretoken", html
            )
            if match:
                token = match.group(1)
            if not token:
                cookie = self._session.cookie_jar.filter_cookies(
                    URL(BASE_URL)
                ).get("csrftoken")
                token = cookie.value if cookie else None
            if not token:
                raise CometaConnectionError("CSRF token not found on the login page")

            step = "отправка логина и пароля"
            async with self._session.post(
                login_url,
                params=params,
                data={
                    "csrfmiddlewaretoken": token,
                    "username": self._username,
                    "password": self._password,
                },
                headers={"Referer": f"{login_url}?next=/user/devices/", "Origin": BASE_URL},
                timeout=REQUEST_TIMEOUT,
                # On success the cabinet redirects to the device list. For an
                # account with hundreds of meters that page is megabytes and can
                # take longer than the timeout, so it is not followed: the
                # redirect itself (and the session cookie it sets) is enough.
                allow_redirects=False,
            ) as resp:
                status = resp.status
                location = resp.headers.get("Location", "")
                text = "" if 300 <= status < 400 else await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.warning("Login to %s failed (%s)", BASE_URL, describe_error(err, step))
            raise CometaConnectionError(describe_error(err, step)) from err

        if status == 403:
            raise CometaConnectionError("Login rejected (HTTP 403, CSRF?)")
        if status >= 400:
            raise CometaConnectionError(f"Login failed: HTTP {status}")
        if 300 <= status < 400:
            # success = redirect away from the login page
            if URL(location).path.startswith(LOGIN_PATH):
                raise CometaAuthError("Invalid username or password")
        elif 'name="password"' in text and 'name="username"' in text:
            # the form came back: wrong login or password
            raise CometaAuthError("Invalid username or password")
        self._logged_in = True
        self._login_count += 1

    # ------------------------------------------------------------------- GET
    async def async_ensure_login(self, seen_login: int | None = None) -> None:
        """Log in if there is no session (or the session `seen_login` has expired).

        Pages are requested in parallel, so several requests can find out at the
        same moment that a login is needed. Only the first one logs in; the
        others reuse its session, or its error if the login has just failed.
        """
        async with self._lock:
            if self._logged_in and seen_login != self._login_count:
                return
            if self._login_error is not None:
                failed_at, error = self._login_error
                if time.monotonic() - failed_at < LOGIN_RETRY_PAUSE:
                    raise type(error)(str(error))
            self._logged_in = False
            try:
                await self.async_login()
            except CometaError as err:
                self._login_error = (time.monotonic(), err)
                raise
            self._login_error = None

    async def _get(self, path: str, *, xhr: bool = False, _retry: bool = True) -> str:
        if not self._logged_in:
            await self.async_ensure_login()
        headers = {"X-Requested-With": "XMLHttpRequest"} if xhr else {}
        login_count = self._login_count
        try:
            async with self._session.get(
                f"{BASE_URL}{path}", headers=headers, timeout=REQUEST_TIMEOUT
            ) as resp:
                text = await resp.text()
                final_path = resp.url.path
                status = resp.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise CometaConnectionError(describe_error(err, path)) from err

        if final_path.startswith(LOGIN_PATH):  # session expired
            if _retry:
                await self.async_ensure_login(login_count)
                return await self._get(path, xhr=xhr, _retry=False)
            self._logged_in = False
            raise CometaAuthError("Session expired and re-login failed")
        if status >= 400:
            raise CometaConnectionError(f"HTTP {status} for {path}")
        return text

    # ------------------------------------------------------------- endpoints
    async def async_discover_devices(self) -> list[str]:
        """Return ids of devices visible in the account."""
        return parse_device_ids(await self._get(DEVICES_PATH))

    async def async_find_device_by_serial(
        self, serial: str, max_pages: int = 40
    ) -> str | None:
        """Find a device id by the meter's serial number.

        Walks the paginated device list (?page=N), takes ids linked near the
        serial and confirms each on the device info page, so a wrong guess can
        never be returned.
        """
        checked: set[str] = set()
        seen_ids: set[str] = set()
        for page in range(1, max_pages + 1):
            try:
                html = await self._get(f"{DEVICES_PATH}?page={page}")
            except CometaConnectionError:
                break  # past the last page (404) or a broken page
            ids = set(parse_device_ids(html))
            if not ids or ids <= seen_ids:
                break  # empty or repeated page: no more pages
            seen_ids |= ids
            for candidate in find_device_candidates(html, serial):
                if candidate in checked:
                    continue
                checked.add(candidate)
                try:
                    info = parse_info(await self.async_get_info(candidate))
                except CometaConnectionError:
                    continue
                if (info.get("serial") or "").lower() == serial.lower():
                    return candidate
        return None

    async def async_is_meter(self, device_id: str) -> bool:
        """True if the id is a device that serves electricity-meter data.

        The devices page can link to other things (gateways, other meter types,
        groups); those return 404 on the electricity widgets.
        """
        try:
            parse_last_usage(await self.async_get_last_usage(device_id))
        except (CometaConnectionError, ParseError):
            return False
        return True

    async def async_get_info(self, device_id: str) -> str:
        return await self._get(f"/user/devices/{device_id}/info/")

    async def async_get_last_usage(self, device_id: str) -> str:
        return await self._get(
            f"/user/devices/{device_id}/widget/electricity-usage/last-usage-data/",
            xhr=True,
        )

    async def async_get_report(self, device_id: str, kind: str) -> str:
        """kind: hh-hours | hh-days | hh-months | dd-days | dd-months."""
        return await self._get(f"/user/reports/{device_id}/electricity-usage/{kind}/")

    async def async_get_power_quality(self, device_id: str) -> str:
        return await self._get(
            f"/user/devices/{device_id}/widget/power-quality/dashboard/", xhr=True
        )

