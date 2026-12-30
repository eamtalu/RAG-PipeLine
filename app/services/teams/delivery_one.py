"""One delivery in full, for the finder of the Teams Deliveries page (chunk 428).

Pure rules: from the settled facts that carry one delivery number to the row the overlay draws,
which is its lines, its packages, its photos and the three steps the logs can prove (picked,
packed, loaded). The quantities and the state come from `delivery_stats`, so this row and the
page's list can never disagree. Nothing is read or written here; delivery_lookup.py does that.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, tzinfo
from urllib.parse import urlsplit

from app.services.teams import delivery_stats as ds

PICK = "ConfirmPickLine"
LOAD = "LoadDeliveryPackage"
NEW_PACKAGE = "NewDeliveryPackage"
LABEL = "PrintPackageLabel"
PHOTO = "RecordPackingPhoto"
#: The transactions that carry a delivery number and say something about it.
METHODS = (PICK, LOAD, NEW_PACKAGE, LABEL, PHOTO)
#: The attribute each named value of a fact is read from.
ATTRIBUTES = {"order": "OrderNumber", "line": "OrderLine", "package": "PackageNumber", "employee": "EmployeeName",
              "customer": "CustomerName", "postcode": "CustomerPostCode", "route": "Route", "departure": "DepartureDate",
              "packaging": "Packaging", "packaging_type": "PackagingType", "dock": "LoadingDock", "file": "Filename",
              "answer": "resp.value"}
#: A package the WMS made with a warning ("soft") exists just as one it made without.
MADE = ("success", "soft")
#: What one row keeps, so the longest delivery still fits a mirror row.
MAX_LINES = 300
MAX_PACKAGES = 300
MAX_PHOTOS = 150
_text = ds._text


def departure_day(text: str | None) -> date | None:
    """The departure day a label names, or None when it names none that can be read.

    >>> departure_day("20261230"), departure_day("2026-12-30"), departure_day("soon"), departure_day(None)
    (datetime.date(2026, 12, 30), datetime.date(2026, 12, 30), None, None)
    """
    digits = re.sub(r"\D", "", text or "")
    if len(digits) != 8:
        return None
    try:
        return date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
    except ValueError:
        return None


def store_of(answer: str | None) -> str | None:
    """Where the WMS says it kept a photo, from its answer: a cloud file share, a folder of its
    own disk, another web address, or None when the answer names no place.

    >>> store_of("https://x.file.core.windows.net/s/a.jpg"), store_of("C:/Photos/a.jpg"), store_of("OK")
    ('file_share', 'folder', None)
    """
    text = (answer or "").strip()
    if re.match(r"^https?://", text, re.IGNORECASE):
        host = urlsplit(text).hostname or ""
        return "file_share" if host.endswith(".file.core.windows.net") else "web"
    if re.match(r"^[A-Za-z]:[\\/]", text) or text.startswith("\\\\"):
        return "folder"
    return None


def counting_order(package: str) -> tuple[list[int], str]:
    """The key that sorts package numbers the way a person counts them.

    >>> sorted(["35130/1-10", "35130/1-2", "35130/1-1"], key=counting_order)
    ['35130/1-1', '35130/1-2', '35130/1-10']
    """
    return [int(part) for part in re.findall(r"\d+", package)], package


def _who(fact: dict) -> str | None:
    return (fact.get("employee") or fact.get("user") or "").strip() or None


def _accepted(facts: list[dict], method: str, site_id: str) -> list[dict]:
    return [f for f in facts if f["method"] == method and f["status"] == "success" and f["site_id"] == site_id]


def _unique(values) -> list:
    return list(dict.fromkeys(value for value in values if value))


def sites_holding(facts: list[dict]) -> list[str]:
    """The sites that picked this number, the one that picked last first, because two warehouses
    reuse delivery numbers and the newest is the one a person most likely means.

    (BRI picked 9 h ago, LON 2 h ago, BIC only load-scanned) -> ["LON", "BRI"]
    """
    last: dict[str, datetime] = {}
    for fact in facts:
        if fact["method"] == PICK and fact["status"] == "success" and fact["kind"] == "pick" and fact["site_id"]:
            last[fact["site_id"]] = max(last.get(fact["site_id"], fact["at"]), fact["at"])
    return sorted(last, key=last.get, reverse=True)


def label_of(facts: list[dict], site_id: str) -> dict:
    """Who the delivery is for, from its package labels: an accepted label wins over one the WMS
    answered with a warning, and the latest over an earlier one, as on the page's list.

    (accepted "Customer A" 1 h ago, refused "Other" 30 min ago) -> {"customer": "Customer A", ...}
    """
    named = sorted((f for f in facts if f["method"] in (NEW_PACKAGE, LABEL) and f["site_id"] == site_id
                    and (f.get("customer") or "").strip()), key=lambda f: (f["status"] == "success", f["at"]))
    if not named:
        return {}
    last = named[-1]
    return {"customer": last["customer"].strip(), "route": (last.get("route") or "").strip() or None,
            "postcode": (last.get("postcode") or "").strip() or None, "day": departure_day(last.get("departure"))}


def picks_of(delivery: str, site_id: str, facts: list[dict]) -> list[dict]:
    """The picks of one site in the shape `delivery_stats.lines_of` follows, oldest first, each
    with the place it was taken from and who took it.

    (two accepted picks and a try without quantity) -> the two picks
    """
    return [{"site_id": site_id, "company": f["company"], "delivery": delivery, "order": f.get("order") or "",
             "line": f.get("line") or "", "item": f["item"], "quantity": f["quantity"], "package": f.get("package") or None,
             "at": f["at"], "place": f.get("place"), "picker": _who(f), "packaging": f.get("packaging_type")}
            for f in sorted(_accepted(facts, PICK, site_id), key=lambda f: f["at"]) if f["kind"] == "pick"]


def loads_of(facts: list[dict], site_id: str) -> dict[str, dict]:
    """The first accepted load scan of each package: when, by whom and at which dock.

    (P1 scanned at 05:10 and again at 05:12) -> {"P1": {"at": 05:10, "by": "Lee Loader", "dock": "BRI03"}}
    """
    loads: dict[str, dict] = {}
    for fact in sorted(_accepted(facts, LOAD, site_id), key=lambda f: f["at"]):
        if fact.get("package"):
            loads.setdefault(fact["package"], {"at": fact["at"], "by": _who(fact), "dock": fact.get("dock") or None})
    return loads


def lines_of(picks: list[dict], stats: list[dict], names: dict[str, str], units: dict[tuple, str],
             tz: tzinfo) -> list[dict]:
    """Each order line with its quantities from `stats` and, from its picks, where it was taken,
    by whom and into which packages, in order and line order.

    (line 10 picked 10 at A02E into P1 and 14 at JIT into P2) -> one line, picked "24", both places
    """
    # Step 1: Gather what the quantities do not carry, per line, so a line picked in two goes
    # shows both places and both people once
    seen: dict[tuple, dict] = {}
    for pick in picks:
        detail = seen.setdefault((pick["order"], pick["line"], pick["item"]),
                                 {"places": [], "pickers": [], "packages": [], "first": pick["at"]})
        detail["places"].append(pick["place"])
        detail["pickers"].append(pick["picker"])
        detail["packages"].append(pick["package"])
    # Step 2: One row per line; "loaded" is what did not go missing and does not wait, the same
    # sum the page's list shows, otherwise the overlay and the list would disagree
    out = []
    for line in stats:
        detail = seen[(line["order"], line["line"], line["item"])]
        state = ("missing" if line["missing"] > 0 else "waiting" if line["waiting"] > 0
                 else "unfollowed" if line["unfollowed"] > 0 else "loaded")
        out.append({
            "order": line["order"], "line": line["line"], "item": line["item"],
            "name": names.get(str(line["item"])) or str(line["item"]),
            "unit": units.get((line["company"], str(line["item"]))),
            "picked": _text(line["picked"]), "loaded": _text(line["picked"] - line["missing"] - line["waiting"]),
            "state": state, "places": _unique(detail["places"]), "pickers": _unique(detail["pickers"]),
            "packages": _unique(detail["packages"]), "first_pick_at": detail["first"].astimezone(tz).isoformat(),
            "last_pick_at": line["last_pick_at"].astimezone(tz).isoformat()})
    return sorted(out, key=lambda one: (str(one["order"]), str(one["line"]).zfill(8)))


def packages_of(facts: list[dict], picks: list[dict], loads: dict[str, dict], site_id: str, now: datetime,
                tz: tzinfo, *, late_hours: int) -> list[dict]:
    """Each package of the delivery with what became of it: made, filled, photographed, loaded.
    A package not load-scanned `late_hours` after its last pick is missing; before that it waits.

    (P1 made, filled and scanned; P2 filled 30 h ago, never scanned) -> P1 "loaded", P2 "missing"
    """
    # Step 1: Every package the logs name for this delivery, whichever step named it, because a
    # package made and never filled is still a package somebody may be looking for
    made: dict[str, dict] = {}
    for fact in sorted((f for f in facts if f["method"] == NEW_PACKAGE and f["site_id"] == site_id
                        and f["status"] in MADE and (f.get("answer") or "").strip()), key=lambda f: f["at"]):
        made.setdefault(fact["answer"].strip(), fact)
    photos = [f["package"] for f in _accepted(facts, PHOTO, site_id) if f.get("package")]
    filled: dict[str, list[dict]] = {}
    for pick in picks:
        if pick["package"]:
            filled.setdefault(pick["package"], []).append(pick)
    # Step 2: One row per package, in counting order
    out = []
    for package in sorted({*made, *filled, *loads, *photos}, key=counting_order):
        its_picks, load, maker = filled.get(package, []), loads.get(package), made.get(package)
        last_pick = max((p["at"] for p in its_picks), default=None)
        state = ("loaded" if load else "empty" if last_pick is None
                 else "missing" if now - last_pick >= timedelta(hours=late_hours) else "waiting")
        out.append({
            "package": package,
            "packaging": (maker or {}).get("packaging") or next((p["packaging"] for p in its_picks if p["packaging"]), None),
            "made_at": maker["at"].astimezone(tz).isoformat() if maker else None, "made_by": _who(maker) if maker else None,
            "lines": len({(p["order"], p["line"], p["item"]) for p in its_picks}),
            "last_pick_at": last_pick.astimezone(tz).isoformat() if last_pick else None,
            "loaded_at": load["at"].astimezone(tz).isoformat() if load else None,
            "loaded_by": load["by"] if load else None, "dock": load["dock"] if load else None,
            "photos": photos.count(package), "state": state})
    return out


def photos_of(facts: list[dict], site_id: str, tz: tzinfo) -> list[dict]:
    """The photos the warehouse took, oldest first: the file, its package, who took it and when,
    and where the WMS says it kept it. The link is given only when that place is a web address.

    (a photo the WMS kept in a file share) -> {"file": "35130_1-2_....jpg", "store": "file_share", "link": "https://..."}
    """
    out = []
    for fact in sorted(_accepted(facts, PHOTO, site_id), key=lambda f: f["at"]):
        if not fact.get("file"):
            continue
        store = store_of(fact.get("answer"))
        out.append({"file": fact["file"], "package": fact.get("package") or None, "by": _who(fact),
                    "at": fact["at"].astimezone(tz).isoformat(), "store": store,
                    "link": fact["answer"].strip() if store in ("file_share", "web") else None})
    return out


def steps_of(facts: list[dict], picks: list[dict], packages: list[dict], loads: dict[str, dict], site_id: str,
             tz: tzinfo) -> dict:
    """The three steps the logs can prove, each with when it began and ended and how much of it
    there was. What happened at the door is not here: no proof of delivery feed exists.

    (2 lines picked by 1 person, 2 packages made, 1 load-scanned) -> picked 2 lines, packed 2, loaded 1 of 2
    """
    def span(times: list[datetime]) -> dict:
        return {"first": min(times).astimezone(tz).isoformat() if times else None,
                "last": max(times).astimezone(tz).isoformat() if times else None}

    made = [datetime.fromisoformat(p["made_at"]) for p in packages if p["made_at"]]
    return {
        "picked": {**span([p["at"] for p in picks]),
                   "lines": len({(p["order"], p["line"], p["item"]) for p in picks}),
                   "pickers": len({p["picker"] for p in picks if p["picker"]}),
                   "attempts": sum(1 for f in _accepted(facts, PICK, site_id) if f["kind"] == "attempt")},
        "packed": {**span(made), "packages": len(packages)},
        "loaded": {**span([load["at"] for load in loads.values()]),
                   "packages": sum(1 for p in packages if p["state"] == "loaded"),
                   "of": sum(1 for p in packages if p["state"] != "empty")},
    }


def row_of(delivery: str, site_id: str, facts: list[dict], *, names: dict[str, str], units: dict[tuple, str],
           now: datetime, tz: tzinfo, late_hours: int, max_lines: int = MAX_LINES, max_packages: int = MAX_PACKAGES,
           max_photos: int = MAX_PHOTOS) -> dict | None:
    """Everything the logs hold about one delivery of one site, or None when that site has no
    accepted pick of the number.

    (35130 at BRI: 2 lines, 2 packages, one never load-scanned) -> {"found": True, "state": "mismatch",
    "lines": [...], "packages": [...], "photos": [...], "steps": {...}} ; (35130 at LON) -> None
    """
    picks = picks_of(delivery, site_id, facts)
    if not picks:
        return None
    # Step 1: The quantities and the state by the page's own rules, so that the overlay says
    # "1 line short" exactly when the list does
    loads = loads_of(facts, site_id)
    stats = ds.lines_of(picks, {(site_id, package) for package in loads}, now, late_hours=late_hours)
    (head,) = ds.deliveries_of(stats, {(site_id, delivery): label_of(facts, site_id)}, names, units, tz)
    # Step 2: The detail the list has no room for
    lines = lines_of(picks, stats, names, units, tz)
    packages = packages_of(facts, picks, loads, site_id, now, tz, late_hours=late_hours)
    photos = photos_of(facts, site_id, tz)
    return {
        "found": True, "customer": head["customer"], "route": head["route"], "day": head["day"],
        "state": head["state"], "is_never_loaded": head["is_never_loaded"], "missing_words": head["missing_words"],
        "last_pick_at": head["last_pick_at"],
        "counts": {"lines": head["lines"], "lines_loaded": head["lines_loaded"], "lines_missing": head["lines_missing"],
                   "lines_waiting": head["lines_waiting"], "packages": len(packages), "photos": len(photos)},
        "orders": _unique(sorted(str(p["order"]) for p in picks)),
        "steps": steps_of(facts, picks, packages, loads, site_id, tz),
        # Step 3: Keep what fits a row and say how much more there is, never cut silently
        "lines": lines[:max_lines], "lines_more": max(0, len(lines) - max_lines),
        "packages": packages[:max_packages], "packages_more": max(0, len(packages) - max_packages),
        "photos": photos[:max_photos], "photos_more": max(0, len(photos) - max_photos),
    }
