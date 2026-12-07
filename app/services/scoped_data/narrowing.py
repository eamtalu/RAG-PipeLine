"""Narrowing rules: small steps that each cut a base `DataScope` down, applied in order (chunk 317).

A caller builds the base scope a person's record gives (Live or Test) and then applies a list of
rules, such as a group's sites or the site selected in the context bar. A new rule (a company, a
zone, a shift) is one more implementation of `ScopeNarrowing` added to that list, so the caller's
flow does not change. A rule never widens a scope, and a closed scope stays closed.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Iterable, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.repositories.site_repository import SiteRepository
from app.services import access
from app.services.scoped_data.places import narrow
from app.services.scoped_data.scope import DataScope

#: What a person is told when the site selected is not one of the sites they may see.
OUTSIDE_YOUR_SITES = "this site is outside what you may see"


class ScopeNarrowing(Protocol):
    """One rule that cuts a scope down; it never widens it and never opens a closed one."""

    async def narrow(self, db: AsyncSession, scope: DataScope) -> DataScope:
        """The scope cut down by this rule.

        (every site, a rule for BRI) -> BRI only ; (BRI, a rule for LON) -> nothing read
        """
        ...


@dataclass(frozen=True, slots=True)
class SitesNarrowing:
    """Keeps only the sites a scope shares with a set of sites, as a group's channel needs."""

    all_sites: bool
    site_ids: tuple[str, ...] = ()

    async def narrow(self, db: AsyncSession, scope: DataScope) -> DataScope:
        """The scope inside these sites as well: (every site, group BRI) -> BRI ; (BRI, group LON) -> no site."""
        return await narrow(db, scope, all_sites=self.all_sites, site_ids=self.site_ids)


@dataclass(frozen=True, slots=True)
class SelectedSiteNarrowing:
    """Keeps only the site selected in the context bar, or closes the scope when it is not theirs."""

    site_id: str | None
    #: The words a person reads when the site is outside the base scope (Live and Test differ).
    outside_reason: str = OUTSIDE_YOUR_SITES

    async def narrow(self, db: AsyncSession, scope: DataScope) -> DataScope:
        """Exactly the selected site, every site the scope has for "All sites", closed for any other.

        (every site, BRI selected) -> BRI only ; (BRI and LON, "all") -> BRI and LON ;
        (Supervisor of BRI, LON selected) -> closed with `outside_reason`, never every site
        """
        # Step 1: No site, or "All sites", leaves every site the person may see, as before
        if not self.site_id or self.site_id == access.ALL_SITES:
            return scope
        # Step 2: A site outside the base scope closes it, because a forged or foreign site must
        # read nothing instead of falling back to every site (owner, 7 Dec 2026)
        if not await _is_inside(db, scope, self.site_id):
            return replace(scope, all_sites=False, site_ids=(), places=(), closed_reason=self.outside_reason)
        # Step 3: Cut down to that one site with the shared intersection, so its pairs are
        # resolved again and only the scope's company's pairs stay readable
        narrowed = await narrow(db, scope, all_sites=False, site_ids=(self.site_id,))
        return replace(narrowed, selected_site=self.site_id)


async def apply_narrowings(db: AsyncSession, scope: DataScope,
                           rules: Iterable[ScopeNarrowing]) -> DataScope:
    """The scope after each rule in turn; a scope closed on the way stays closed as it is.

    (every site, [group BRI and LON, selected BRI]) -> BRI ; ([]) -> the scope unchanged ;
    (a closed scope, any rules) -> the same closed scope, with its first reason
    """
    for rule in rules:
        # Step 1: Stop at the first closed scope, so that the person reads the first reason and a
        # later rule cannot reopen it
        if scope.is_closed:
            break
        scope = await rule.narrow(db, scope)
    return scope


@dataclass(frozen=True, slots=True)
class HistorySites:
    """Which earlier turns of a conversation a question may be shown, by the site each was asked
    on (chunk 319); a turn asked on All sites, or stored before turns kept a site, has no site."""

    every_site: bool = False
    site_ids: tuple[str, ...] = ()
    with_all_sites_turns: bool = False

    @property
    def is_empty(self) -> bool:
        """Whether no turn at all may be shown.

        >>> HistorySites().is_empty, HistorySites(site_ids=("BRI",)).is_empty
        (True, False)
        """
        return not (self.every_site or self.site_ids or self.with_all_sites_turns)

    def covers(self, turn_site: str | None) -> bool:
        """Whether a turn asked on this site may be shown; "all" and None are both All sites.

        >>> HistorySites(site_ids=("BRI",)).covers("BRI"), HistorySites(site_ids=("BRI",)).covers("LON")
        (True, False)
        >>> HistorySites(with_all_sites_turns=True).covers("all"), HistorySites(site_ids=("BRI",)).covers(None)
        (True, False)
        """
        site = None if not turn_site or turn_site == access.ALL_SITES else turn_site
        if site is None:
            return self.with_all_sites_turns
        return self.every_site or site in self.site_ids


def history_within(scope: DataScope) -> HistorySites:
    """The earlier turns a question may be shown, inside the same narrowed scope as its data: the
    selected site's turns only; on All sites the turns of every site the scope reads and those
    asked on All sites; none for a closed scope.

    >>> history_within(DataScope("c", site_ids=("BRI",), selected_site="BRI"))
    HistorySites(every_site=False, site_ids=('BRI',), with_all_sites_turns=False)
    >>> history_within(DataScope("c", site_ids=("BRI", "LON")))
    HistorySites(every_site=False, site_ids=('BRI', 'LON'), with_all_sites_turns=True)
    >>> history_within(DataScope("c", all_sites=True, closed_reason="no company is enabled")).is_empty
    True
    """
    # Step 1: A scope that reads nothing is shown nothing, because an earlier answer holds the
    # figures the person may no longer read
    if scope.is_closed:
        return HistorySites()
    # Step 2: A selected site shows only what was asked on it, so a London answer is never read
    # back to the model under Brighton (owner, 7 Dec 2026)
    if scope.selected_site:
        return HistorySites(site_ids=(scope.selected_site,))
    # Step 3: All sites shows the sites the scope reads as it is now, so a site lost since is
    # dropped, plus the turns asked on All sites, which only an All sites view may see again
    return HistorySites(every_site=scope.all_sites, site_ids=scope.site_ids, with_all_sites_turns=True)


async def _is_inside(db: AsyncSession, scope: DataScope, site_id: str) -> bool:
    """Whether a site is one the scope may read: one of its sites, or for every site an active
    site of the space whose pairs, if any, include the scope's company.

    (BRI and LON, BRI) -> True ; (BRI, LON) -> False ; (every site, an unknown id) -> False ;
    (every site of company 940, a site that stands only for 920) -> False
    """
    # Step 1: A closed scope reads nothing, so no site is inside it
    if scope.is_closed:
        return False
    # Step 2: A scope of named sites already holds exactly the sites the person may read here
    if not scope.all_sites:
        return site_id in scope.site_ids
    # Step 3: Every site means every active site of this space, because the id comes from the page
    # and could name a site that does not exist or belongs to another company
    repo = SiteRepository(db)
    if site_id not in {row.site_id for row in await repo.list_active(scope.customer_code)}:
        return False
    pairs = (await repo.places_of(scope.customer_code, [site_id])).get(site_id)
    return not pairs or scope.company is None or any(company == scope.company for company, _ in pairs)
