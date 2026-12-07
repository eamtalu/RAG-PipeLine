"""`DataScope`: which customer, sites and data categories one run may read."""

from __future__ import annotations

from dataclasses import dataclass

from app.services import access

#: Everyone who may ask reads operational data; the other categories arrive with their capabilities.
DEFAULT_CATEGORIES = ("operations",)


@dataclass(frozen=True, slots=True)
class Place:
    """One company and warehouse pair, as the data rows carry them; no company means any."""

    company: str | None
    warehouse: str


@dataclass(frozen=True, slots=True)
class DataScope:
    """The limit a run reads within, fixed before the run starts."""

    customer_code: str
    all_sites: bool = False
    site_ids: tuple[str, ...] = ()
    categories: tuple[str, ...] = DEFAULT_CATEGORIES
    #: The pairs the sites stand for (chunk 223); empty means each site is its own warehouse.
    places: tuple[Place, ...] = ()
    #: The one enabled company of the data space (chunk 279). Every table that carries a company
    #: is read by it. None is a caller with no person behind it, which reads as before.
    company: str | None = None
    #: A caller with no sign-in, such as the standalone web app (chunk 293): the server does not
    #: know who is asking, so a log line that belongs to no call, and so to no company, is not read.
    is_unsigned: bool = False
    #: Why nothing may be read, in words for the person; empty when the scope is open.
    closed_reason: str = ""
    #: The one site the person selected in the context bar, when the scope was cut down to it
    #: (chunk 317); None when it holds every site they may see.
    selected_site: str | None = None

    @property
    def site_places(self) -> tuple[Place, ...]:
        """The company and warehouse pairs this scope reads; a site with none is its own warehouse.
        With a company, only the pairs of that company, and a pair with none takes it.

        >>> DataScope("c", site_ids=("BRI", "LON")).site_places
        (Place(company=None, warehouse='BRI'), Place(company=None, warehouse='LON'))
        >>> DataScope("c", site_ids=("B",), places=(Place("911", "BRI"),)).site_places
        (Place(company='911', warehouse='BRI'),)
        >>> DataScope("c", site_ids=("B",), company="701",
        ...           places=(Place("701", "AAA"), Place("702", "AAA"))).site_places
        (Place(company='701', warehouse='AAA'),)
        >>> DataScope("c", site_ids=("AAA",), company="701").site_places
        (Place(company='701', warehouse='AAA'),)
        """
        places = self.places or tuple(Place(None, site) for site in self.site_ids)
        if self.company is None:
            return places
        return tuple(Place(self.company, place.warehouse) for place in places
                     if place.company in (None, self.company))

    @property
    def is_closed(self) -> bool:
        """Whether nothing may be read, because the data space has no one company to read by.

        >>> DataScope("c", closed_reason="no company is enabled").is_closed, DataScope("c").is_closed
        (True, False)
        """
        return bool(self.closed_reason)

    @classmethod
    def from_record(cls, record: access.AccessRecord | None, *,
                    customer_code: str | None = None) -> "DataScope":
        """The scope a person's record gives; no record gives a scope that covers nothing.

        (supervisor of BRI) -> DataScope(sites=("BRI",)) ; (None, customer_code="c") -> no sites
        """
        if record is None:
            return cls(customer_code=customer_code or "")
        return cls(customer_code=record.customer_code, all_sites=record.all_sites,
                   site_ids=tuple(record.site_ids))

    @classmethod
    def for_system(cls, customer_code: str) -> "DataScope":
        """Every site of one customer, for a caller that has no person behind it.

        >>> DataScope.for_system("acme").covers("LON")
        True
        """
        return cls(customer_code=customer_code, all_sites=True)

    def covers(self, site_id: str | None) -> bool:
        """Whether a row of this site may be read; a row with no site needs every site.

        >>> bri = DataScope("c", site_ids=("BRI",))
        >>> bri.covers("BRI"), bri.covers("LON"), bri.covers(None)
        (True, False, False)
        >>> DataScope("c", all_sites=True).covers(None)
        True
        """
        return self.all_sites or (site_id is not None and site_id in self.site_ids)

    def category_is_closed(self, category: str) -> bool:
        """Whether this scope may not read one category of data.

        >>> scope = DataScope("c")
        >>> scope.category_is_closed("people"), scope.category_is_closed("operations")
        (True, False)
        """
        return category not in self.categories

    @property
    def sites_text(self) -> str:
        """The sites as a person reads them, for a tool result and a refusal sentence.

        >>> DataScope("c", site_ids=("BRI", "LON")).sites_text
        'BRI, LON'
        >>> DataScope("c", all_sites=True).sites_text, DataScope("c").sites_text
        ('all sites', 'no sites')
        """
        return "all sites" if self.all_sites else ", ".join(self.site_ids) or "no sites"

    @property
    def note(self) -> str:
        """What the model is told about a limited scope, so it names the limit instead of "no data".

        >>> DataScope("c", site_ids=("BRI",)).note
        '(This person may see data for: BRI. Data of any other site is outside their access; if \
they ask about another site, say that it is outside their sites.)'
        >>> DataScope("c", all_sites=True).note
        ''
        >>> DataScope("c", site_ids=("BRI",), selected_site="BRI").note
        '(This question is about BRI, the site selected. Data of any other site is not read; if \
they ask about another site, say that they choose it in the site picker to ask about it.)'
        """
        if self.is_closed:
            return (f"(No data can be read for this person now: {self.closed_reason}. Say so "
                    "plainly; do not say that there is no data.)")
        if self.selected_site:
            return (f"(This question is about {self.selected_site}, the site selected. Data of any "
                    "other site is not read; if they ask about another site, say that they choose "
                    "it in the site picker to ask about it.)")
        if self.all_sites:
            return ""
        return (f"(This person may see data for: {self.sites_text}. Data of any other site is "
                "outside their access; if they ask about another site, say that it is outside "
                "their sites.)")
