#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
Regression tests for the new-firmware login URL fallback.

These tests cover the two scenarios reported in
https://github.com/gluap/pyess/issues/37:

  1. Device runs the new PMS firmware (>= 10.05.7438) which only
     exposes the shortened auth endpoints.
  2. Device runs the legacy PMS firmware (<= 10.05.6511) which only
     exposes the original long endpoints.
  3. TimeSync returns 404 on the new firmware and must not trigger the
     historical retry-loop.

Test strategy: build a real aiohttp server in-process, monkey-patch
``pyess.constants.LOGIN_URLS`` / ``TIMESYNC_URLS`` to point at the
local server, run the real ``ESS`` client, and assert behaviour. This
exercises the actual fallback logic and HTTP error handling without
needing a cassette or a real LG device on the network.
"""
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer, TestClient

import pyess.constants as pyess_constants
from pyess.aio_ess import ESS, ESSAuthException, ESSException
from pyess.constants import (
    LOGIN_URL,
    TIMESYNC_URL,
    LOGIN_URLS as ORIGINAL_LOGIN_URLS,
    TIMESYNC_URLS as ORIGINAL_TIMESYNC_URLS,
)
from pyess.constants import LOGIN_URLS, TIMESYNC_URLS  # re-import for direct use in test_url_lists_priority_order


# ---- minimal in-memory "ESS device" apps ----------------------------------

def make_new_firmware_app():
    """
    Mimic LG ESS Home PMS >= 10.05.7438:
      * /v1/login                -> 200 + {auth_key: ...}
      * /v1/user/setting/login   -> 404
      * /v1/timesync             -> 404 (not implemented on this build)
      * /v1/user/setting/timesync-> 404
    """
    async def login_new(request):
        body = await request.json()
        if body.get("password") != "right":
            return web.json_response({"status": "password mismatched"}, status=200)
        return web.json_response({"auth_key": "auth-new-fw"})

    async def legacy_login(request):
        return web.Response(status=404, text="not here")

    async def any_timesync(request):
        return web.Response(status=404, text="timesync not implemented on this firmware")

    async def get_state(request):
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_put("/v1/login", login_new)
    app.router.add_put("/v1/user/setting/login", legacy_login)
    app.router.add_put("/v1/timesync", any_timesync)
    app.router.add_put("/v1/user/setting/timesync", any_timesync)
    app.router.add_post("/v1/user/essinfo/common", get_state)
    app.router.add_post("/v1/essinfo/common", get_state)
    return app


def make_legacy_firmware_app():
    """
    Mimic LG ESS Home PMS <= 10.05.6511:
      * /v1/login                -> 404
      * /v1/user/setting/login   -> 200 + {auth_key: ...}
      * /v1/user/setting/timesync-> 200 + {status: success}
      * /v1/timesync             -> 404
    """
    async def login_new(request):
        return web.Response(status=404, text="not implemented on legacy firmware")

    async def legacy_login(request):
        body = await request.json()
        if body.get("password") != "right":
            return web.json_response({"status": "password mismatched"}, status=200)
        return web.json_response({"auth_key": "auth-legacy-fw"})

    async def timesync_new(request):
        return web.Response(status=404, text="no")

    async def timesync_legacy(request):
        return web.json_response({"status": "success"})

    async def get_state(request):
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_put("/v1/login", login_new)
    app.router.add_put("/v1/user/setting/login", legacy_login)
    app.router.add_put("/v1/timesync", timesync_new)
    app.router.add_put("/v1/user/setting/timesync", timesync_legacy)
    app.router.add_post("/v1/user/essinfo/common", get_state)
    app.router.add_post("/v1/essinfo/common", get_state)
    return app


def make_wrong_password_app():
    """Both URLs return 200 + password_mismatched; the client must raise
    ESSAuthException without trying forever."""
    async def login_any(request):
        return web.json_response({"status": "password mismatched"}, status=200)
    async def timesync_any(request):
        return web.json_response({"status": "success"})

    app = web.Application()
    app.router.add_put("/v1/login", login_any)
    app.router.add_put("/v1/user/setting/login", login_any)
    app.router.add_put("/v1/timesync", timesync_any)
    app.router.add_put("/v1/user/setting/timesync", timesync_any)
    return app


def make_unreachable_app():
    """Both candidate URLs return 404 — the device speaks neither. The
    client must raise a clear ESSException, *not* ESSAuthException."""
    async def none(request):
        return web.Response(status=404, text="no")
    app = web.Application()
    app.router.add_put("/v1/login", none)
    app.router.add_put("/v1/user/setting/login", none)
    app.router.add_put("/v1/timesync", none)
    app.router.add_put("/v1/user/setting/timesync", none)
    return app


# ---- fixtures -------------------------------------------------------------

@pytest_asyncio.fixture
async def redirect_to_http_server(unused_tcp_port):
    """
    Start a TestServer on a free TCP port, then monkey-patch
    ``pyess.constants.LOGIN_URLS`` and ``TIMESYNC_URLS`` so the client
    talks ``http://127.0.0.1:<port>/...`` instead of the production
    ``https://<ess-ip>/...`` URLs. The caller decides which app the
    server runs.

    Yields a callable ``(app) -> (client, port)``; the caller closes the
    client when done.
    """
    servers = []  # keep references for cleanup
    yield unused_tcp_port
    # Cleanup: restore URLs and close any open servers
    pyess_constants.LOGIN_URLS = list(ORIGINAL_LOGIN_URLS)
    pyess_constants.TIMESYNC_URLS = list(ORIGINAL_TIMESYNC_URLS)
    for c in servers:
        await c.close()
    pyess_constants.LOGIN_URLS = list(ORIGINAL_LOGIN_URLS)
    pyess_constants.TIMESYNC_URLS = list(ORIGINAL_TIMESYNC_URLS)


async def run_with_app(app_factory, unused_tcp_port):
    """Spin up a test server, redirect the ESS client at it, and return
    the test client + the redirect helper."""
    server = TestServer(app_factory())
    client = TestClient(server)
    await client.start_server()
    port = server._server.sockets[0].getsockname()[1]
    pyess_constants.LOGIN_URLS = [
        f"http://127.0.0.1:{port}/v1/login",
        f"http://127.0.0.1:{port}/v1/user/setting/login",
    ]
    pyess_constants.TIMESYNC_URLS = [
        f"http://127.0.0.1:{port}/v1/timesync",
        f"http://127.0.0.1:{port}/v1/user/setting/timesync",
    ]
    return client


# ---- the actual tests ------------------------------------------------------

@pytest.mark.asyncio
async def test_new_firmware_login_succeeds(unused_tcp_port_factory):
    """PMS 10.05.7438+: /v1/login answers, /v1/user/setting/login 404s."""
    # Bind the test server to the port the factory just reserved so the
    # client URL monkey-patch and the server socket agree.
    port = unused_tcp_port_factory()
    server = TestServer(make_new_firmware_app(), port=port)
    client = TestClient(server)
    await client.start_server()
    pyess_constants.LOGIN_URLS = [
        f"http://127.0.0.1:{port}/v1/login",
        f"http://127.0.0.1:{port}/v1/user/setting/login",
    ]
    pyess_constants.TIMESYNC_URLS = [
        f"http://127.0.0.1:{port}/v1/timesync",
        f"http://127.0.0.1:{port}/v1/user/setting/timesync",
    ]
    try:
        ess = await ESS.create("user", "right", "127.0.0.1", session=client.session)
        assert ess.logged_in is True
        assert ess.auth_key == "auth-new-fw"
        assert ess._login_url is not None
        assert ess._login_url.endswith("/v1/login")
    finally:
        pyess_constants.LOGIN_URLS = list(ORIGINAL_LOGIN_URLS)
        pyess_constants.TIMESYNC_URLS = list(ORIGINAL_TIMESYNC_URLS)
        await client.close()


@pytest.mark.asyncio
async def test_legacy_firmware_login_succeeds(unused_tcp_port_factory):
    """PMS <= 10.05.6511: /v1/login 404s, /v1/user/setting/login answers."""
    port = unused_tcp_port_factory()
    server = TestServer(make_legacy_firmware_app(), port=port)
    client = TestClient(server)
    await client.start_server()
    pyess_constants.LOGIN_URLS = [
        f"http://127.0.0.1:{port}/v1/login",
        f"http://127.0.0.1:{port}/v1/user/setting/login",
    ]
    pyess_constants.TIMESYNC_URLS = [
        f"http://127.0.0.1:{port}/v1/timesync",
        f"http://127.0.0.1:{port}/v1/user/setting/timesync",
    ]
    try:
        ess = await ESS.create("user", "right", "127.0.0.1", session=client.session)
        assert ess.logged_in is True
        assert ess.auth_key == "auth-legacy-fw"
        assert ess._login_url.endswith("/v1/user/setting/login")
    finally:
        pyess_constants.LOGIN_URLS = list(ORIGINAL_LOGIN_URLS)
        pyess_constants.TIMESYNC_URLS = list(ORIGINAL_TIMESYNC_URLS)
        await client.close()


@pytest.mark.asyncio
async def test_wrong_password_raises_auth_exception(unused_tcp_port_factory):
    """Both endpoints return 200 + password_mismatched. The library must
    raise ESSAuthException, not retry forever, not raise ESSException."""
    port = unused_tcp_port_factory()
    server = TestServer(make_wrong_password_app(), port=port)
    client = TestClient(server)
    await client.start_server()
    pyess_constants.LOGIN_URLS = [
        f"http://127.0.0.1:{port}/v1/login",
        f"http://127.0.0.1:{port}/v1/user/setting/login",
    ]
    pyess_constants.TIMESYNC_URLS = [
        f"http://127.0.0.1:{port}/v1/timesync",
        f"http://127.0.0.1:{port}/v1/user/setting/timesync",
    ]
    try:
        with pytest.raises(ESSAuthException):
            await ESS.create("user", "wrong", "127.0.0.1", session=client.session)
    finally:
        pyess_constants.LOGIN_URLS = list(ORIGINAL_LOGIN_URLS)
        pyess_constants.TIMESYNC_URLS = list(ORIGINAL_TIMESYNC_URLS)
        await client.close()


@pytest.mark.asyncio
async def test_no_endpoint_found_raises_clear_exception(unused_tcp_port_factory):
    """If *every* candidate returns 404, we must get ESSException
    explaining which URLs we tried, not the misleading 'wrong password'."""
    port = unused_tcp_port_factory()
    server = TestServer(make_unreachable_app(), port=port)
    client = TestClient(server)
    await client.start_server()
    pyess_constants.LOGIN_URLS = [
        f"http://127.0.0.1:{port}/v1/login",
        f"http://127.0.0.1:{port}/v1/user/setting/login",
    ]
    pyess_constants.TIMESYNC_URLS = [
        f"http://127.0.0.1:{port}/v1/timesync",
        f"http://127.0.0.1:{port}/v1/user/setting/timesync",
    ]
    try:
        with pytest.raises(ESSException) as exc:
            await ESS.create("user", "right", "127.0.0.1", session=client.session)
        # The error message must mention the URLs we tried so users can
        # debug their network/firmware combination.
        assert "/v1/login" in str(exc.value)
        assert "/v1/user/setting/login" in str(exc.value)
        # And it must *not* claim "wrong password".
        assert "wrong password" not in str(exc.value).lower()
    finally:
        pyess_constants.LOGIN_URLS = list(ORIGINAL_LOGIN_URLS)
        pyess_constants.TIMESYNC_URLS = list(ORIGINAL_TIMESYNC_URLS)
        await client.close()


@pytest.mark.asyncio
async def test_new_firmware_timesync_404_does_not_loop(unused_tcp_port_factory):
    """Regression: when TimeSync 404s on new firmware, login must NOT
    trigger the historical tight retry loop."""
    port = unused_tcp_port_factory()
    server = TestServer(make_new_firmware_app(), port=port)
    client = TestClient(server)
    await client.start_server()
    pyess_constants.LOGIN_URLS = [
        f"http://127.0.0.1:{port}/v1/login",
        f"http://127.0.0.1:{port}/v1/user/setting/login",
    ]
    pyess_constants.TIMESYNC_URLS = [
        f"http://127.0.0.1:{port}/v1/timesync",
        f"http://127.0.0.1:{port}/v1/user/setting/timesync",
    ]
    try:
        ess = await ESS.create("user", "right", "127.0.0.1", session=client.session)
        # If the bug were still there this would either hang or take
        # orders of magnitude longer.
        assert ess.auth_key == "auth-new-fw"
        # And we should have walked both timesync URLs, found both
        # 404, and recorded that no timesync is available — without
        # retrying the login.
        assert ess._timesync_url is None
    finally:
        pyess_constants.LOGIN_URLS = list(ORIGINAL_LOGIN_URLS)
        pyess_constants.TIMESYNC_URLS = list(ORIGINAL_TIMESYNC_URLS)
        await client.close()


def test_url_lists_priority_order():
    """The new URL must come first in LOGIN_URLS so current devices are
    served without an extra round-trip; the legacy URL is the fallback.
    Backward-compat: the module-level LOGIN_URL/TIMESYNC_URL constants
    must still exist and point at the legacy URLs."""
    assert LOGIN_URLS[0].endswith("/v1/login")
    assert LOGIN_URLS[1].endswith("/v1/user/setting/login")
    assert LOGIN_URL.endswith("/v1/user/setting/login")
    assert TIMESYNC_URL.endswith("/v1/user/setting/timesync")
