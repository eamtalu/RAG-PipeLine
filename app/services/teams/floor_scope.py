"""What a read for the Floor page is limited to, and the name what is held of it goes by (chunk 430).

Two loops hold something of a site's floor: the one of tonight and last night (`floor_page.py`) and
the one of the nights before them (`floor_nights.py`). Both read through one company and the
warehouses its site stands for, and both keep what they hold under the same key, so the first can
list what the second keeps.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import scoped_data
from app.services.teams.sites import Site

#: The data space, the company and the site.
FloorKey = tuple[str, str | None, str]


def places_of(db: AsyncSession, site: Site) -> tuple[scoped_data.Place, ...]:
    """The company and warehouse pairs the session may read, or the site as its own warehouse."""
    scope = scoped_data.scope_in(db)
    return scope.site_places if scope else (scoped_data.Place(None, site.site_id),)


def key_of(customer_code: str, site: Site, places: tuple[scoped_data.Place, ...]) -> FloorKey:
    """The key of what is held of one site: no company's lines can reach another's page.

    >>> key_of("acme", Site("AAA", "Alpha"), (scoped_data.Place("701", "AAA"),)), key_of("acme", Site("AAA", "Alpha"), ())
    (('acme', '701', 'AAA'), ('acme', None, 'AAA'))
    """
    return customer_code, places[0].company if places else None, site.site_id
