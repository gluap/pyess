#!/usr/bin/python
# -*- coding: utf-8 -*-
import asyncio
import datetime
import logging
import time

from aiohttp.client_exceptions import ContentTypeError

from json import JSONDecodeError

import aiohttp

from pyess.constants import (
    LOGIN_URL,
    TIMESYNC_URL,
    LOGIN_URLS,
    TIMESYNC_URLS,
    GRAPH_TIMESPANS,
    GRAPH_DEVICES,
    GRAPH_PARAMS,
    GRAPH_TFORMATS,
    SWITCH_URL,
    STATE_URLS,
    BATT_URL,
)


class ESSException(Exception):
    pass


class ESSAuthException(ESSException):
    pass


logger = logging.getLogger(__name__)


class ESS:
    @classmethod
    async def create(cls, name=None, password=None, ip=None, session=None):
        """
        Create and log in a new ESS client.

        :param session: Optional pre-built aiohttp ``ClientSession``.
            When supplied (typically by tests using ``aiohttp.test_utils``),
            the client uses it instead of creating its own. The caller
            is then responsible for closing the session.
        """
        ess = cls(name, password, ip, session=session)
        await ess._login()
        return ess

    def __init__(self, name, pw, ip=None, session=None):
        self.name = name
        self.pw = pw
        self.ip = ip
        self.logged_in = False
        self.auth_key = None
        # The endpoint actually answered by the device. Set during _login
        # and reused on subsequent attempts so we don't re-probe every
        # time. Stays None until the first successful login.
        self._login_url = None
        self._timesync_url = None
        if session is not None:
            self.session = session
        else:
            self.session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False),
                                                 timeout=aiohttp.ClientTimeout(connect=60,sock_read=60, sock_connect=60, total=180))

    async def _login(self, retry=1):
        """
        Login to the ESS device. Called by __init__.

        Tries each candidate login URL in ``pyess.constants.LOGIN_URLS``
        in order, sticking with the first one that does not return 404.
        This keeps the library working on both the old PMS firmware
        (``/v1/user/setting/login``) and the new PMS firmware introduced
        somewhere between 10.05.6511 and 10.05.7438
        (``/v1/login``).

        :raises ESSAuthException: if every candidate URL returns 200 but
            the device still reports ``status: password mismatched``.
        """
        # If a previous successful login already pinned an endpoint, use
        # it directly. Otherwise walk the candidate list. We look the
        # list up via ``pyess.constants`` on every call so monkey-patches
        # in tests (and any future re-ordering at runtime) take effect.
        import pyess.constants as _const
        if self._login_url is not None:
            login_candidates = [self._login_url]
        else:
            login_candidates = list(_const.LOGIN_URLS)

        auth_key = None
        for url in login_candidates:
            logger.info("fetching auth key via %s", url)
            async with self.session.put(url, json={"password": self.pw}) as r:
                if r.status == 404:
                    # Endpoint not implemented on this firmware — try
                    # the next candidate.
                    logger.info("login endpoint %s returned 404, trying fallback", url)
                    continue
                try:
                    response_json = await r.json()
                except (JSONDecodeError, ContentTypeError) as e:
                    raise ESSException(
                        f"unexpected non-JSON response from {url}: {e!r}"
                    ) from e

            # We got a JSON body. If the device says the password is
            # wrong, that is a real auth failure (not a URL mismatch) —
            # surface it immediately, do not try other URLs.
            if (
                "status" in response_json
                and response_json["status"] == "password mismatched"
            ):
                raise ESSAuthException("wrong password")

            # The current LG firmware returns either ``auth_key`` (old
            # build) or ``auth`` (new build). Accept both.
            auth_key = response_json.get("auth_key") or response_json.get("auth")
            if auth_key is None:
                raise ESSException(
                    f"login response from {url} missing auth_key: {response_json!r}"
                )

            # Pin the working URL for the lifetime of this client.
            self._login_url = url
            break
        else:
            # Every candidate returned 404 — the device speaks neither
            # old nor new login URL. Surface a clear error instead of
            # the historical misleading "wrong password".
            raise ESSException(
                f"no working login endpoint found; tried: {login_candidates}"
            )

        # TimeSync is best-effort. Both old and new firmware builds
        # answer differently: legacy returns 200, the new PMS 10.05.x
        # build simply does not implement the endpoint and answers 404
        # to both candidate paths. A 404 here is harmless — the device
        # uses its own clock — so we log and continue instead of
        # retrying the whole login. Any other failure (5xx, malformed
        # body, "status != success") still falls through to the
        # historical exponential-backoff retry.
        timesync_info = {
            "auth_key": auth_key,
            "by": "phone",
            "date_time": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
        }
        if self._timesync_url is not None:
            timesync_candidates = [self._timesync_url]
        else:
            timesync_candidates = list(_const.TIMESYNC_URLS)

        for ts_url in timesync_candidates:
            logger.info("syncing device time via %s", ts_url)
            async with self.session.put(ts_url, json=timesync_info) as r:
                if r.status == 404:
                    # Endpoint not implemented on this firmware build —
                    # harmless. Try the other candidate, and if that
                    # also 404s, give up silently.
                    logger.info(
                        "timesync endpoint %s returned 404 (not implemented on this firmware)",
                        ts_url,
                    )
                    self._timesync_url = ts_url
                    continue
                try:
                    response_json = await r.json()
                except (JSONDecodeError, ContentTypeError):
                    time.sleep(retry)
                    return await self._login(retry=retry * 2)

                if response_json.get("status") == "success":
                    self._timesync_url = ts_url
                    break
                # Unknown / unexpected body shape — keep the legacy
                # behaviour and retry the whole login with backoff.
                time.sleep(retry)
                return await self._login(retry=retry * 2)
        else:
            # All candidates returned 404. Time sync is unavailable on
            # this firmware, but we did get an auth_key, so do not loop:
            # just log once and accept the device's own clock.
            logger.info(
                "no working timesync endpoint found on this firmware "
                "(tried: %s); continuing without device time sync",
                timesync_candidates,
            )
            self._timesync_url = None

        self.auth_key = auth_key
        self.logged_in = True
        return auth_key

    async def get_graph(self, device: str, timespan: str, date: datetime.datetime):
        """
        Get the time series data about a device
        :param device: the device in the question ``["batt", "load", "pv"]``
        :param timespan: the timespan in question ``["day", "week", "month", "year"]``
        :param date: the date specifying the time span. (for week, month and year I guess any date within the timespan
                     of interest will suffice)
        :return:
        """
        assert device in GRAPH_DEVICES
        assert timespan in GRAPH_TIMESPANS
        url = f"https://{self.ip}/v1/user/graph/{device}/{timespan}"
        # r = requests.post(url, json=jsondata, verify=False, headers={"Content-Type": "application/json"})
        return await self.post_json_with_auth(url, extra_json_data={
            GRAPH_PARAMS[timespan]: date.strftime(GRAPH_TFORMATS[GRAPH_PARAMS[timespan]])})

    async def post_json_with_auth(self, url: str, retries: int = 15, extra_json_data: dict = None):
        """
        wrapper that posts json data after adding auth data. Optionally takes an extra_json_data argument.
        :param url: URL to fetch
        :param retries: internal parameter for recoursive calls
        :param extra_json_data: extra json data to pass
        :return:
        """
        json = {"auth_key": self.auth_key}
        error = False
        if extra_json_data:
            json.update(extra_json_data)

        async with self.session.post(url, json=json) as r:
            response_json = await r.json()
            response_status = r.status
        # r = requests.post(url, json=json, verify=False, headers={"Content-Type": "application/json"})
        if (response_status == 200 or ((response_json != {'auth': 'auth_key failed'}) and
                                       (response_json != {'auth': 'auth failed'}))):
            return response_json
        logger.info("seems we got logged out, retrying after {} seconds".format(retries))
        await asyncio.sleep(retries)
        await self._login()
        return await self.post_json_with_auth(url, retries=retries * 2, extra_json_data=extra_json_data)

    async def get_network(self):  # pragma: no cover
        return await self.get_state("network")

    async def get_systeminfo(self):  # pragma: no cover
        return await self.get_state("systeminfo")

    async def get_batt(self):  # pragma: no cover
        return await self.get_state("batt")

    async def get_home(self):  # pragma: no cover
        return await self.get_state("home")

    async def get_common(self):  # pragma: no cover
        return await self.get_state("common")

    async def get_state(self, state):
        return await self.post_json_with_auth(STATE_URLS[state].format(self.ip))

    async def switch_on(self):  # pragma: no cover
        """
        switch on operation.
        :return:
        """
        async with self.session.put(SWITCH_URL.format(self.ip), json={"auth_key": self.auth_key, "operation": "start"}) as r:
            response_json = await r.json()

    async def switch_off(self):  # pragma: no cover
        """
        switch off operation.
        :return:
        """
        async with self.session.put(SWITCH_URL.format(self.ip), json={"auth_key": self.auth_key, "operation": "stop"}) as r:
            response_json = await r.json()

    async def get_batt_settings(self):
        """
        fetch current batt settings
        :return: dict with current settings
        """
        return await self.post_json_with_auth(BATT_URL.format(self.ip))

    async def set_batt_settings(self, command):
        command.update({"auth_key": self.auth_key})
        async with self.session.put(BATT_URL.format(self.ip), json=command) as r:
            await r.json()

    async def winter_off(self):  # pragma: no cover
        """
        switch off winter mode
        :return:
        """
        return await self.set_batt_settings({"wintermode": "off"})

    async def winter_on(self):  # pragma:no cover
        """
        switch off winter mode
        :return:
        """
        return await self.set_batt_settings({"wintermode": "on"})

    async def fastcharge_on(self):  # pragma:no cover
        """
        switch off winter mode
        :return:
        """
        return await self.set_batt_settings({"alg_setting": "on"})

    async def fastcharge_off(self):  # pragma:no cover
        """
        switch off winter mode
        :return:
        """
        return await self.set_batt_settings({"alg_setting": "off"})

    # setting winter start and end dates:
    # "startdate" "MMDD"
    # "stopdate" "MMDD"

    def __del__(self, *args):
        """
        tear down connector to avoid warnings, especially in unit tests.
        :return:
        """
        try:
            asyncio.ensure_future(self.session.close())
        except RuntimeError:
            # if there's no event loop we don't have to close the aiohttp session
            pass

    async def destruct(self, *args):
        """
        tear down connector to avoid warnings, especially in unit tests.
        :return:
        """
        await self.session.close()
