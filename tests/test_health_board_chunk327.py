"""Chunk 327: a person's Health check board, per company and site, kept exactly as the Issues board.

Health check is one screen of sections (edge step 132, owner 10 Dec 2026), with Customize to choose
them. Which sections a person shows is their own choice, kept per live WMS company and per site
under `health_board.boards`, keyed "<company>|<site>", with the same rules as `issues_board`
(chunk 323): a key that is not there means "never customized", and the page shows every section.

Pinned here
-----------
    shape      {"boards": {"915|BRI": {"kinds": ["glance", ...]}}}, every key "<company>|<site>"
    own        a person's alone: a role or the whole customer cannot hold it
    devices    stored on the server, so a second read returns it, and it reaches the mirror
    refused    a bad key or kind: refused, nothing stored
    apart      the Health check board and the Issues board never touch each other
"""
import json

import pytest

from app.services.preferences import areas
from app.services.teams.command_outcome import Refused
from app.services.teams.mirror import InMemoryMirrorWriter
from tests.test_issues_board_chunk323 import _resolved, _save, people  # noqa: F401  (autouse fixture)

CC = "test_c323"
BRI = {"kinds": ["glance", "issues", "checks_stock"]}
ALL = {"kinds": ["forecast", "shape"]}


def test_a_health_board_is_kinds_per_company_and_site_and_starts_empty():
    assert areas.defaults("health_board") == {"boards": {}}
    board = {"boards": {"915|BRI": BRI, "915|all": ALL}}
    assert areas.validate("health_board", board) == board


def test_the_health_board_is_a_persons_own():
    assert areas.holders("health_board") == ("user",)
    with pytest.raises(ValueError, match="belongs to a person"):
        areas.validate("health_board", {"boards": {}}, "role")


@pytest.mark.parametrize("boards", [{"BRI": BRI}, {"915|BRI": {"kinds": ["Glance Tiles"]}}, {f"915|S{n}": ALL for n in range(61)}])
def test_a_bad_health_board_is_refused(boards):
    with pytest.raises(ValueError):
        areas.validate("health_board", {"boards": boards})


async def test_a_person_saves_a_health_board_and_another_device_reads_it():
    mirror = InMemoryMirrorWriter()
    await _save("u-pic", "health_board", {"boards": {"915|BRI": BRI}}, mirror)
    assert (await _resolved("u-pic"))["health_board"]["boards"] == {"915|BRI": BRI}
    row = json.loads(mirror.items[(f"EYE#{CC}", "USER#u-pic#PREFS")].payload_json)
    assert row["areas"]["health_board"]["boards"]["915|BRI"] == BRI
    assert (await _resolved("u-adm"))["health_board"] == {"boards": {}}
    with pytest.raises(Refused):
        await _save("u-pic", "health_board", {"boards": {"BRI": BRI}})


async def test_the_health_and_issues_boards_never_touch_each_other():
    issues = {"kinds": ["count_gap"]}
    await _save("u-adm", "issues_board", {"boards": {"915|BRI": issues}})
    await _save("u-adm", "health_board", {"boards": {"915|BRI": BRI}})
    resolved = await _resolved("u-adm")
    assert resolved["issues_board"]["boards"] == {"915|BRI": issues}
    assert resolved["health_board"]["boards"] == {"915|BRI": BRI}
