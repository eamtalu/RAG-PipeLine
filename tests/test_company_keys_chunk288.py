"""Chunk 288 (v2 phase 2, stage 2e): the cached page rows are keyed by the company.

A page row was kept under the data space and the site. Two companies of one data space that use
the same warehouse code would share it, and the last sweep would win. Every row that holds a
company's figures is now also written under a key with the company in front,
`CO#701#SITE#AAA#RELEASES`, which is the key the edge reads for the live company. The key
without a company is still written, as the way back, until the edge has switched. The in-memory
fill rate the watches read is kept per company too. Made-up company numbers on purpose.

Pinned here
-----------
    envelope  a company row's envelope takes the company into its key; a row about people does not
    both      a sweep writes the company key and the old key, with the same payload
    apart     two companies at one warehouse code keep their own cached rows; changing the
              enabled company never overwrites the other company's row
    closed    with no company enabled no company key is written
    every     each sweep of a company row writes its company key
    memory    the remembered fill rate of a site is one company's
"""
import json

import pytest

from app.services.advisories import mirror as advisories_mirror
from app.services.teams import (all_sites, exec_home, forecast_detail, home_snapshot, releases_detail,
                                routine_reports)
from app.services.teams.mirror import InMemoryMirrorWriter, envelope
from app.services.watchlist import mirror as watch_mirror
from app.config.database import async_session
from tests.test_sweeps_company_chunk286 import CC, _enable, _plant_today, _Writer, clean  # noqa: F401

PK = f"EYE#{CC}"


def _payload(mirror: InMemoryMirrorWriter, sk: str) -> dict:
    return json.loads(mirror.items[(PK, sk)].payload_json)


# ==================================================== 1. the envelope

def test_a_company_rows_envelope_takes_the_company_into_its_key():
    args = {"payload": {}, "as_of": "t", "now": 1000}
    assert envelope("site_home", CC, site_id="AAA", company_id="701", **args).sk == "CO#701#SITE#AAA#HOME"
    assert envelope("site_home", CC, site_id="AAA", **args).sk == "SITE#AAA#HOME"
    assert envelope("users", CC, company_id="701", **args).sk == "USERS"


# ==================================================== 2. what a sweep writes

async def test_a_sweep_writes_the_company_key_and_the_old_key_with_the_same_payload():
    await _plant_today()
    await _enable("701")
    mirror = InMemoryMirrorWriter()
    await releases_detail.sweep_once(mirror, only=[CC])
    assert sorted(sk for _pk, sk in mirror.items) == [
        "CO#701#SITE#AAA#RELEASES", "CO#701#SITE#all#RELEASES", "SITE#AAA#RELEASES", "SITE#all#RELEASES"]
    assert _payload(mirror, "CO#701#SITE#AAA#RELEASES") == _payload(mirror, "SITE#AAA#RELEASES")
    assert _payload(mirror, "CO#701#SITE#AAA#RELEASES")["rows_read"] == 5


async def test_two_companies_at_one_warehouse_code_keep_their_own_cached_rows():
    await _plant_today()
    mirror = InMemoryMirrorWriter()
    await _enable("701")
    await releases_detail.sweep_once(mirror, only=[CC])
    await _enable("702")
    await releases_detail.sweep_once(mirror, only=[CC])
    # each company's row holds its own lines at the shared code AAA: 5 and 3, never 8
    assert _payload(mirror, "CO#701#SITE#AAA#RELEASES")["rows_read"] == 5
    assert _payload(mirror, "CO#702#SITE#AAA#RELEASES")["rows_read"] == 3
    assert _payload(mirror, "CO#701#SITE#all#RELEASES")["rows_read"] == 5
    # the key without a company is where they would have met: it holds whoever swept last
    assert _payload(mirror, "SITE#AAA#RELEASES")["rows_read"] == 3


async def test_with_no_company_enabled_no_company_key_is_written():
    await _plant_today()
    await _enable()
    mirror = InMemoryMirrorWriter()
    await releases_detail.sweep_once(mirror, only=[CC])
    assert sorted(sk for _pk, sk in mirror.items) == ["SITE#AAA#RELEASES", "SITE#all#RELEASES"]


SWEEPS = {
    "home": (home_snapshot, "CO#701#SITE#AAA#HOME"),
    "exec": (exec_home, "CO#701#EXEC#HOME"),
    "all sites": (all_sites, "CO#701#SITE#all#SITES"),
    "releases": (releases_detail, "CO#701#SITE#AAA#RELEASES"),
    "forecast": (forecast_detail, "CO#701#SITE#AAA#FORECAST"),
    "reports": (routine_reports, "CO#701#SITE#AAA#REPORTS"),
}


@pytest.mark.parametrize("name", sorted(SWEEPS))
async def test_each_page_sweep_writes_its_company_key(name):
    module, expected = SWEEPS[name]
    await _plant_today()
    await _enable("701")
    mirror = InMemoryMirrorWriter()
    if module is home_snapshot:
        await module.sweep_once(_Writer(), only=[CC], mirror=mirror)
    else:
        await module.sweep_once(mirror, only=[CC])
    keys = {sk for _pk, sk in mirror.items}
    assert expected in keys and expected.split("#", 2)[2] in keys


async def test_the_advisories_and_watchables_rows_are_written_under_the_company_too():
    await _enable("701")
    mirror = InMemoryMirrorWriter()
    async with async_session() as db:
        await advisories_mirror.mirror_customer(db, mirror, CC)
        await watch_mirror.mirror_watchables(db, mirror, CC)
    keys = {sk for _pk, sk in mirror.items}
    assert {"CO#701#ADVISORIES", "ADVISORIES", "CO#701#WATCHABLES", "WATCHABLES"} <= keys


# ==================================================== 3. the remembered fill rate

async def test_the_remembered_fill_rate_of_a_site_is_one_companys():
    await _plant_today()
    await _enable("701")
    await home_snapshot.sweep_once(_Writer(), only=[CC], mirror=InMemoryMirrorWriter())
    mine = home_snapshot.latest_fill_rate(CC, "AAA", company="701")
    # five lines of the company, not eight (chunk 420: lines, as units of kinds are never added)
    assert mine is not None and mine["lines"] == 5
    assert home_snapshot.latest_fill_rate(CC, "AAA", company="702") is None
    assert home_snapshot.latest_fill_rate(CC, "AAA", company=None) is None
