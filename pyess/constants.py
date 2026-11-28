#!/usr/bin/python
# -*- coding: utf-8 -*-
PREFIX = "https://{}/"

# --- Login / TimeSync endpoint handling -------------------------------------
#
# Older LG ESS Home firmware (PMS <= 10.05.6511, April 2020) exposes:
#     PUT /v1/user/setting/login
#     PUT /v1/user/setting/timesync
#
# Newer LG ESS Home firmware (PMS >= 10.05.7438, ~mid 2024 onwards) has
# shortened these to:
#     PUT /v1/login
#     PUT /v1/timesync
#
# `gluap/pyess` historically hard-coded the old paths. On a current device
# this surfaces as "password mismatched" (the device returns 404 for the
# old URL, which the client mis-interprets as a wrong password).
#
# To stay compatible with both firmware generations, ``aio_ess.ESS`` now
# tries the new URL first and falls back to the old URL on 404. The
# constants below expose the full set of candidate URLs in priority
# order; ``aio_ess`` uses them in that order and sticks with whichever
# one the device actually answers.
#
# See https://github.com/gluap/pyess/issues/37 for the original bug
# report and the device-side verification of the new endpoints.

LOGIN_URL = f"{PREFIX}v1/user/setting/login"   # legacy default (kept for back-compat with direct imports)
TIMESYNC_URL = f"{PREFIX}v1/user/setting/timesync"  # legacy default

# Order matters: ESS._login walks this list from index 0 onwards, stopping
# at the first URL that does not return HTTP 404. The first element is
# intentionally the *new* URL so that devices on current firmware are
# served without an extra round trip.
LOGIN_URLS = [
    f"{PREFIX}v1/login",                 # new firmware (PMS 10.05.7438+)
    f"{PREFIX}v1/user/setting/login",    # legacy firmware (PMS <= 10.05.6511)
]

# For TimeSync, the situation is asymmetric: on the new firmware the old
# path 404s *and* the new path 404s as well (the endpoint is simply not
# implemented on the current build). ``aio_ess`` therefore treats a 404
# here as "device has no time sync — skipping is safe" rather than as a
# hard failure, which prevents the tight login-retry loop that used to
# fill Home Assistant logs.
TIMESYNC_URLS = [
    f"{PREFIX}v1/timesync",              # new firmware (currently 404 — harmless)
    f"{PREFIX}v1/user/setting/timesync", # legacy firmware (200)
]
# --- /Login / TimeSync endpoint handling ------------------------------------

STATE_URLS = {
    "network": f"{PREFIX}v1/user/setting/network",
    "systeminfo": f"{PREFIX}v1/user/setting/systeminfo",
    "batt": f"{PREFIX}v1/user/setting/batt",
    "home": f"{PREFIX}v1/essinfo/home",
    "common": f"{PREFIX}v1/essinfo/common",
}
GRAPH_TIMESPANS = {"day", "week", "month", "year"}
GRAPH_DEVICES = {"batt", "load", "pv"}
GRAPH_PARAMS = {"day": "year_month_day",  # "20190929"
                "week": "year_month_day",  # "20190929"
                "month": "year_month",  # "201909"
                "year": "year"}
GRAPH_TFORMATS = {
    "year_month_day": "%Y%m%d",
    "year": "%Y",
    "year_month": "%Y%m"
}
GRAPH_DATA_URL = {
    f"{PREFIX}v1/user/graph/{dev}/{ts}" for ts in GRAPH_TIMESPANS for dev in GRAPH_DEVICES
}

RETRIES=3

SWITCH_URL = f"{PREFIX}/v1/user/operation/status"

BATT_URL = f"{PREFIX}/v1/user/setting/batt"
