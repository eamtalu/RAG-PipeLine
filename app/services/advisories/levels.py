"""How serious a stock issue is: the limits per unit and the rule that turns a gap into a level.

Chunk 335 (Issues severity program, owner 14 Dec 2026). A count gap used to be judged by its share
of the balance alone, so 2 kg of loose apples (50%) ranked above 40 missing cases (20%). It is now
judged by its size in the item's basic unit, which the "item description" lookup learns from the
live balance calls: a case (CS), an each (EA) or a kilogram (KG). Every level carries the sentence
that explains it, so the page can say why a row is high without reading the rule back.

Items short on several releases are raised from 5 releases in 7 days and levelled by how many.
The limits here are the defaults every site starts with; the stock agent hands in a site's own.
Pure: no database, no clock. Used by `agents/stock.py`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal, InvalidOperation

HIGH, MEDIUM, LOW = "high", "medium", "low"
#: A gap smaller than this is the WMS rounding a kilogram, not stock: live data had a location
#: "counted empty" with 0.000001 kg on the system, raised as high.
DUST = Decimal("0.01")
#: Where high and medium start, per basic unit, in that unit; below medium is low.
COUNT_LIMITS: dict[str, tuple[Decimal, Decimal]] = {
    "CS": (Decimal("2"), Decimal("1")),
    "EA": (Decimal("12"), Decimal("4")),
    "KG": (Decimal("10"), Decimal("2")),
}
#: Where high and medium start, in releases short over the last 7 days. Below medium an item
#: is not raised (owner 15 Dec 2026): 3 or 4 short releases belong in a report, not the queue.
RELEASE_BANDS: tuple[int, int] = (10, 5)
#: The unit as a person reads it after a number.
UNIT_WORDS = {"CS": ("case", "cases"), "EA": ("each", "each"), "KG": ("kg", "kg")}
#: The noise floor: below the high limit a gap under a tenth of the balance is not raised, and a
#: low one under 2 units neither (the units rule decides low only: a medium gap is already over the
#: unit's medium limit, and an item whose unit is unknown is held to both) (one missing case of four is not noise; 2.8 kg of 161 kg is).
MIN_GAP_UNITS = Decimal("2")
MIN_GAP_SHARE = Decimal("0.10")
#: A high gap must also be this share of the balance (chunk 339, owner 15 Dec 2026): 13 lemons
#: short of 1,353 is counting error on a big balance, while 10.5 kg on 193.5 kg is not.
MIN_HIGH_SHARE = Decimal("0.02")


@dataclass(frozen=True)
class Level:
    """A level and the sentence that says why, as the page shows it under the row."""

    severity: str
    reason: str


def amount(value: Decimal, unit: str | None) -> str:
    """A quantity in its unit, as a person reads it.

    >>> amount(Decimal("2"), "CS"), amount(Decimal("1"), "CS"), amount(Decimal("2.50"), "KG")
    ('2 cases', '1 case', '2.5 kg')
    >>> amount(Decimal("3"), None), amount(Decimal("12"), "EA")
    ('3 units', '12 each')
    """
    text = format(value.normalize(), "f")
    one, many = UNIT_WORDS.get(unit or "", ("unit", "units"))
    return f"{text} {one if value == 1 else many}"


#: The words after a number that did not come from the defaults (chunk 336).
SOURCE_WORDS = {"site": "this site", "item": "this item"}
#: The units a site sets size limits for, and the settings each group holds (chunk 336). A size
#: limit of a whole site is per unit (count.KG.high); an item's is in its own unit (count.high).
COUNT_UNITS = ("CS", "EA", "KG")
NOISE_SETTINGS = ("noise.high_share", "noise.gap_share", "noise.gap_units")
RELEASE_SETTINGS = ("release.high", "release.medium")
#: The fewest releases short that the Not raised list still shows (owner 15 Dec 2026: 3-4 short
#: releases belong in a list, not the queue).
NOT_RAISED_FROM_RELEASES = 3


@dataclass(frozen=True)
class LevelRules:
    """Every number that decides a stock level, and where each came from (chunk 336).

    The defaults are the constants above; a site's or an item's own settings replace them one
    by one. `sources` names the level a setting came from ("site" or "item"); a missing key is
    the default.
    """

    count_limits: Mapping[str, tuple[Decimal, Decimal]] = field(default_factory=lambda: dict(COUNT_LIMITS))
    high_share: Decimal = MIN_HIGH_SHARE
    gap_share: Decimal = MIN_GAP_SHARE
    gap_units: Decimal = MIN_GAP_UNITS
    release_bands: tuple[int, int] = RELEASE_BANDS
    sources: Mapping[str, str] = field(default_factory=dict)

    def tag(self, key: str) -> str:
        """The words that say where a setting came from: empty for a default.

        >>> LevelRules().tag("count.KG"), LevelRules(sources={"count.KG": "site"}).tag("count.KG")
        ('', ' (this site)')
        """
        source = self.sources.get(key)
        return f" ({SOURCE_WORDS[source]})" if source in SOURCE_WORDS else ""


DEFAULT_RULES = LevelRules()


@dataclass(frozen=True)
class Judgement:
    """What the rules made of one gap or one item: its level, or None when it is not raised, the
    sentence that says why, and for a raised gap with a balance the share it was judged on."""

    severity: str | None
    reason: str
    share_text: str | None = None
    #: For a hidden gap: the setting that hid it, and how near its line it was (0 to 1), so the Not
    #: raised list shows the nearest first (chunk 336).
    hidden_by: str | None = None
    nearness: float = 0.0

    @property
    def level(self) -> Level | None:
        return Level(self.severity, self.reason) if self.severity else None


def percent(share: Decimal, *, places: int = 1) -> str:
    """A share as a percentage, with the decimals asked for, a rule's trailing zeros dropped.

    >>> percent(Decimal("0.0096")), percent(Decimal("0.02"), places=2), percent(Decimal("0.005"), places=2)
    ('1.0%', '2%', '0.5%')
    """
    text = f"{share * 100:.{places}f}"
    if places != 1:
        text = text.rstrip("0").rstrip(".")
    return f"{text}%"


def _rule(share: Decimal) -> str:
    return percent(share, places=2)


def rules_for(settings: Mapping[tuple[str, str | None], Mapping[str, Decimal]], site_id: str | None,
              item: str | None, unit: str | None) -> LevelRules:
    """The rules for one item at one site: its own settings, then its site's, then the defaults.

    >>> s = {("BRI", None): {"count.KG.high": Decimal("25"), "count.KG.medium": Decimal("5")},
    ...      ("BRI", "104562"): {"noise.high_share": Decimal("0.05")}}
    >>> r = rules_for(s, "BRI", "104562", "KG")
    >>> r.count_limits["KG"], r.high_share, r.sources["count.KG"], r.sources["noise.high_share"]
    ((Decimal('25'), Decimal('5')), Decimal('0.05'), 'site', 'item')
    >>> rules_for(s, "LON", "104562", "KG") == DEFAULT_RULES
    True
    """
    site = settings.get((site_id, None), {}) if site_id else {}
    own = settings.get((site_id, item), {}) if site_id and item else {}
    limits = dict(COUNT_LIMITS)
    sources: dict[str, str] = {}
    # Step 1: The site's size limits per unit, then the item's in its own unit, each as a pair, so
    # a high from one level is never judged against a medium from another
    for u in COUNT_UNITS:
        if f"count.{u}.high" in site:
            limits[u] = (site[f"count.{u}.high"], site[f"count.{u}.medium"])
            sources[f"count.{u}"] = "site"
    if unit in COUNT_UNITS and "count.high" in own:
        limits[unit] = (own["count.high"], own["count.medium"])
        sources[f"count.{unit}"] = "item"
    # Step 2: Each noise rule on its own, and the release pair, the item's over the site's, because
    # a person changes the one number they disagree with
    values: dict[str, Decimal] = {}
    for key in (*NOISE_SETTINGS, *RELEASE_SETTINGS):
        for level, scope in (("item", own), ("site", site)):
            if key in scope:
                values[key] = scope[key]
                sources[key if key in NOISE_SETTINGS else "release"] = level
                break
    if not sources:
        return DEFAULT_RULES
    bands = (int(values["release.high"]), int(values["release.medium"])) if "release.high" in values else RELEASE_BANDS
    return LevelRules(count_limits=limits, high_share=values.get("noise.high_share", MIN_HIGH_SHARE),
                      gap_share=values.get("noise.gap_share", MIN_GAP_SHARE),
                      gap_units=values.get("noise.gap_units", MIN_GAP_UNITS), release_bands=bands, sources=sources)


def _noise(size: Decimal, share: Decimal | None, unit: str | None, rules: LevelRules) -> Judgement | None:
    """Why a small gap is noise, or None when it is not: under the fewest units, or under the share."""
    if size < rules.gap_units:
        return Judgement(None, f"Not raised: under {amount(rules.gap_units, unit)}{rules.tag('noise.gap_units')}",
                         hidden_by="noise.gap_units", nearness=_near(size, rules.gap_units))
    if share is not None and share < rules.gap_share:
        return _under_share(share, rules.gap_share, "noise.gap_share", rules)
    return None


def _near(value: Decimal, line: Decimal) -> float:
    return float(min(Decimal(1), value / line)) if line > 0 else 1.0


def _under_share(share: Decimal, line: Decimal, key: str, rules: LevelRules) -> Judgement:
    """A gap hidden by a share rule; a share that rounds up to the rule shows two decimals, so
    1.96% never reads "2.0%, under 2%"."""
    shown = percent(share)
    if round(share * 100, 1) >= line * 100:
        shown = percent(share, places=2)
    # still on the line at 2 decimals (1.99997%): round down, so it never reads as meeting the rule
    if round(share * 100, 2) >= line * 100:
        shown = f"{(share * 100).quantize(Decimal('0.01'), rounding=ROUND_DOWN)}%"
    return Judgement(None, f"Not raised: {shown} of the balance, under {_rule(line)}{rules.tag(key)}",
                     hidden_by=key, nearness=_near(share, line))


def judge_count(counted: Decimal, balance: Decimal, unit: str | None, rules: LevelRules = DEFAULT_RULES) -> Judgement:
    """The level of a count gap in the item's basic unit, or why it is not raised (chunk 336).

    >>> judge_count(Decimal("1340"), Decimal("1353"), "EA").reason
    'Not raised: 1.0% of the balance, under 2%'
    >>> j = judge_count(Decimal("204"), Decimal("193.5"), "KG")
    >>> j.severity, j.share_text
    ('high', '10.5 kg, 5.4% of the balance, high needs 2%')
    >>> judge_count(Decimal("8"), Decimal("10"), "KG", LevelRules(count_limits={"KG": (Decimal("1"), Decimal("0.5"))},
    ...             sources={"count.KG": "site"})).reason
    'High: 1 kg or more (this site), and 2% of the balance or more'
    """
    limits = rules.count_limits
    gap = counted - balance
    size = abs(gap)
    # Step 1: Drop rounding dust before anything else, otherwise a kilogram's last decimal on
    # the system makes an empty location look like missing stock
    if size < DUST:
        return Judgement(None, f"Not raised: under {plain_amount(DUST)}, rounding")
    # Step 2: An empty location is always raised, because every pick sent there comes back short;
    # it is high from the unit's medium limit and medium below it (owner 15 Dec 2026), so 0.2 kg
    # expected and none found is investigated without the urgency of 2 kg or more. Without a
    # known unit the size cannot be judged, so it is medium and says so: missing data is not
    # proof of urgency (owner 15 Dec 2026)
    if counted == 0 and balance >= DUST:
        if unit not in limits:
            return Judgement(MEDIUM, "Medium: counted empty, unit unknown, so the size cannot be judged")
        tag = rules.tag(f"count.{unit}")
        if balance < limits[unit][1]:
            return Judgement(MEDIUM, f"Medium: counted empty, the system had {amount(balance, unit)}, "
                                     f"under {amount(limits[unit][1], unit)}{tag}")
        return Judgement(HIGH, f"High: counted empty, the system has {amount(balance, unit)}")
    share = size / balance if balance > 0 else None
    # Step 3: Without a known unit the size cannot be judged, so keep the noise floor and go no
    # higher than medium rather than guess
    if unit not in limits:
        noise = _noise(size, share, unit, rules)
        if noise:
            return noise
        return Judgement(MEDIUM, "Medium at most: the unit of this item is not known")
    # Step 4: Judge the size in the item's own unit, and its share of the balance too, because a
    # big balance carries a big counting error: high needs 2% of the balance (chunk 339), so 13
    # lemons of 1,353 is not raised; medium and low need a tenth (chunk 337), so 2.8 kg on 161 kg
    # of squash is not raised; and a small gap under the noise floor is not raised, so the list
    # does not fill with one-each differences. Every number comes from the rules (chunk 336)
    high, medium = limits[unit]
    tag = rules.tag(f"count.{unit}")
    high_tag = rules.tag("noise.high_share")
    # The high share rule decides high only (Codex review of PR #204): a site that raises it to 30%
    # must not hide a 5 kg gap on 25 kg that still meets the medium size and the 10% rule
    if size >= high:
        if share is None or share >= rules.high_share:
            return Judgement(HIGH, f"High: {amount(high, unit)} or more{tag}, and {_rule(rules.high_share)} of the "
                                   f"balance or more{high_tag}", _share_text(size, unit, share, "high", rules.high_share))
        if share >= rules.gap_share:
            return Judgement(MEDIUM, f"Medium: {amount(high, unit)} or more{tag}, but under {_rule(rules.high_share)} "
                                     f"of the balance for high{high_tag}",
                             _share_text(size, unit, share, "medium", rules.gap_share))
        # under both share lines: the lower one is the line it missed by least
        if rules.high_share <= rules.gap_share:
            return _under_share(share, rules.high_share, "noise.high_share", rules)
        return _under_share(share, rules.gap_share, "noise.gap_share", rules)
    if share is not None and share < rules.gap_share:
        return _under_share(share, rules.gap_share, "noise.gap_share", rules)
    if size >= medium:
        return Judgement(MEDIUM, f"Medium: from {amount(medium, unit)}, under {amount(high, unit)}{tag}",
                         _share_text(size, unit, share, "medium", rules.gap_share))
    noise = _noise(size, share, unit, rules)
    if noise:
        return noise
    return Judgement(LOW, f"Low: under {amount(medium, unit)}{tag}", _share_text(size, unit, share, "low", rules.gap_share))


def plain_amount(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _share_text(size: Decimal, unit: str | None, share: Decimal | None, severity: str, rule: Decimal) -> str | None:
    if share is None:
        return None
    return f"{amount(size, unit)}, {percent(share)} of the balance, {severity} needs {_rule(rule)}"


def count_level(counted: Decimal, balance: Decimal, unit: str | None,
                limits: dict[str, tuple[Decimal, Decimal]] | None = None) -> Level | None:
    """The level of a count gap in the item's basic unit, or None when it is not an issue.

    >>> count_level(Decimal("8"), Decimal("10"), "CS")
    Level(severity='high', reason='High: 2 cases or more, and 2% of the balance or more')
    >>> count_level(Decimal("1340"), Decimal("1353"), "EA") is None
    True
    >>> count_level(Decimal("8"), Decimal("10"), "KG")
    Level(severity='medium', reason='Medium: from 2 kg, under 10 kg')
    >>> count_level(Decimal("158"), Decimal("160.8"), "KG") is None
    True
    >>> count_level(Decimal("7"), Decimal("10"), "EA")
    Level(severity='low', reason='Low: under 4 each')
    >>> count_level(Decimal("0"), Decimal("0.000001"), "KG") is None
    True
    >>> count_level(Decimal("0"), Decimal("3"), "EA")
    Level(severity='medium', reason='Medium: counted empty, the system had 3 each, under 4 each')
    >>> count_level(Decimal("0"), Decimal("6"), "EA")
    Level(severity='high', reason='High: counted empty, the system has 6 each')
    >>> count_level(Decimal("0"), Decimal("2"), None)
    Level(severity='medium', reason='Medium: counted empty, unit unknown, so the size cannot be judged')
    >>> count_level(Decimal("2"), Decimal("8"), None)
    Level(severity='medium', reason='Medium at most: the unit of this item is not known')
    """
    rules = DEFAULT_RULES if limits is None else LevelRules(count_limits=limits)
    return judge_count(counted, balance, unit, rules).level


def judge_release(releases: int, rules: LevelRules = DEFAULT_RULES) -> Judgement:
    """The level of an item short on several releases this week, or why it is not raised.

    >>> judge_release(4).reason
    'Not raised: short on 4 releases, medium needs 5'
    >>> judge_release(8, LevelRules(release_bands=(8, 3), sources={"release": "item"})).reason
    'High: short on 8 releases or more (this item)'
    """
    high, medium = rules.release_bands
    tag = rules.tag("release")
    if releases >= high:
        return Judgement(HIGH, f"High: short on {high} releases or more{tag}")
    if releases >= medium:
        return Judgement(MEDIUM, f"Medium: short on {medium} to {high - 1} releases{tag}")
    return Judgement(None, f"Not raised: short on {releases} releases, medium needs {medium}{tag}",
                     hidden_by="release.medium", nearness=_near(Decimal(releases), Decimal(medium)))


def release_level(releases: int, bands: tuple[int, int] = RELEASE_BANDS) -> Level | None:
    """The level of an item short on several releases this week, or None below the medium band.

    >>> release_level(26), release_level(5)
    (Level(severity='high', reason='High: short on 10 releases or more'), \
Level(severity='medium', reason='Medium: short on 5 to 9 releases'))
    >>> release_level(4) is None
    True
    """
    return judge_release(releases, LevelRules(release_bands=bands)).level


#: The largest size limit or fewest-units rule, in the unit, and the most releases, a setting takes.
MAX_LIMIT = Decimal("10000")
MAX_RELEASES = 100
#: The fields of each group as a command names them; shares are given in percent.
GROUP_FIELDS = {"count": ("high", "medium"), "noise": ("high_share", "gap_share", "gap_units"),
                "release": ("high", "medium")}


def _number(name: str, raw) -> Decimal:
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        raise ValueError(f"{name} must be a number, not {raw!r}") from None
    if not value.is_finite():
        raise ValueError(f"{name} must be a number, not {raw!r}")
    return value


def _checked_pair(values: Mapping[str, object], *, whole: bool, ceiling: Decimal) -> tuple[Decimal, Decimal]:
    if set(values) != {"high", "medium"}:
        raise ValueError("high and medium are set together")
    high, medium = _number("high", values["high"]), _number("medium", values["medium"])
    for name, value in (("high", high), ("medium", medium)):
        if whole and value != value.to_integral_value():
            raise ValueError(f"{name} must be a whole number")
        if value.as_tuple().exponent < -3:
            raise ValueError(f"{name} takes at most 3 decimals")
        if value > ceiling:
            raise ValueError(f"{name} must be at most {plain_amount(ceiling)}")
    if medium <= 0:
        raise ValueError("medium must be above 0")
    if high <= medium:
        raise ValueError("high must be above medium")
    return high, medium


def checked_values(group: str, values: Mapping[str, object], *, unit: str | None, scope: str) -> dict[str, Decimal]:
    """One group's settings as a command sends them, checked, under the keys they are stored by.

    >>> checked_values("count", {"high": "25", "medium": "5"}, unit="KG", scope="site")
    {'count.KG.high': Decimal('25'), 'count.KG.medium': Decimal('5')}
    >>> checked_values("noise", {"high_share": "0.5"}, unit=None, scope="item")
    {'noise.high_share': Decimal('0.005')}
    """
    # Step 1: Refuse an unknown group or field first, so a typo never stores half a change
    if group not in GROUP_FIELDS:
        raise ValueError(f"group must be one of {', '.join(GROUP_FIELDS)}")
    unknown = sorted(set(values) - set(GROUP_FIELDS[group]))
    if unknown:
        raise ValueError(f"unknown setting {', '.join(unknown)}; one of {', '.join(GROUP_FIELDS[group])}")
    if not values:
        raise ValueError("nothing to set")
    # Step 2: A size pair is in the unit, whole for cases and each; a site's is per unit, an item's in
    # its own unit, so the key says which
    if group == "count":
        if unit not in COUNT_UNITS:
            raise ValueError(f"unit must be one of {', '.join(COUNT_UNITS)}")
        high, medium = _checked_pair(values, whole=unit in ("CS", "EA"), ceiling=MAX_LIMIT)
        prefix = f"count.{unit}" if scope == "site" else "count"
        return {f"{prefix}.high": high, f"{prefix}.medium": medium}
    # Step 3: A release pair is whole releases
    if group == "release":
        high, medium = _checked_pair(values, whole=True, ceiling=Decimal(MAX_RELEASES))
        return {"release.high": high, "release.medium": medium}
    # Step 4: Noise rules one by one: shares in percent between 0.1 and 100, units in the item's unit
    out: dict[str, Decimal] = {}
    for name, raw in values.items():
        value = _number(name, raw)
        if name.endswith("_share"):
            if not Decimal("0.1") <= value <= Decimal("100"):
                raise ValueError(f"{name} must be between 0.1% and 100%")
            # a share is kept as a fraction with 4 decimals, so 2.005% would be stored as 2.01%
            if value.as_tuple().exponent < -2:
                raise ValueError(f"{name} takes at most 2 decimals")
            out[f"noise.{name}"] = value / 100
        else:
            if not Decimal("0") <= value <= MAX_LIMIT:
                raise ValueError(f"{name} must be between 0 and {plain_amount(MAX_LIMIT)}")
            if value.as_tuple().exponent < -3:
                raise ValueError(f"{name} takes at most 3 decimals")
            out[f"noise.{name}"] = value
    return out
