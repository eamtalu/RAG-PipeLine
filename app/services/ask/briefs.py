"""Step 39 (chunk 215): /brief and /review, answered from the routine library's reports, no model.

`/brief` is the Daily health check and the Dispatch readiness check for the site the person is on;
`/review` is Site performance, for a record that may see every site; `/logins` (chunk 283) is
the Handheld sign-ins report for the site the person is on. The reports are the ones the
Routines Library shows (`app/services/teams/routine_reports.py`), drawn with Ask's own blocks:
`kpis` for what happened, `findings` for why (findings), what to do (recommendations) and what the
data cannot say yet (limitations). The command is read before the model, as "What can I ask" is, so
no tool and no tool description changes.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import access
from app.services.scoped_data import DataScope
from app.services.teams import routine_reports
from app.services.teams.sites import ALL_SITES_ID, Site, list_sites

#: Which reports each command (slash.REPORT_COMMANDS) answers with, in reading order.
REPORTS_BY_COMMAND: dict[str, tuple[str, ...]] = {
    "/brief": ("health_check", "dispatch_readiness"),
    "/review": ("site_performance",),
    "/logins": ("sign_ins",),
}
#: How the lead line names what came back, after the site's name.
LEAD_WORD = {"/brief": "brief", "/logins": "sign-ins"}
SOURCE = "routine library"
TONE = {"attention": "medium", "good": "good", "neutral": "neutral"}
#: The block limits of the answer contract (KpisBlock, FindingsBlock).
MAX_TILES, MAX_FINDINGS, MAX_ACTIONS, MAX_LIMITS = 6, 6, 4, 4


def _cut(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    return text if len(text) <= limit else text[: limit - 1] + "…"


def blocks_of(report: dict) -> tuple[dict | None, dict]:
    """One report as Ask's blocks: its tiles, then its findings, actions and placeholders, each cut to
    the contract's limits; a report with nothing to flag says its headline as the one finding.

    >>> kpis, f = blocks_of({"title": "T", "headline": "On track", "tiles": [], "findings": [], "actions": ["a"], "placeholders": []})
    >>> kpis, f["findings"][0]["text"], f["recommendations"]
    (None, 'On track', [{'text': 'a', 'reason': None}])
    """
    # Step 1: The tiles as kpis, so the figures read like any analyst answer's
    items = [{"label": _cut(t["label"], 40), "value": _cut(t["value"], 24), "caption": _cut(t.get("sub") or None, 80),
              "tone": TONE.get(t.get("tone"), "neutral")} for t in report["tiles"][:MAX_TILES]]
    kpis = {"type": "kpis", "title": _cut(report["title"], 120), "items": items} if items else None
    # Step 2: The findings, the actions and the placeholders in one findings block, never empty
    findings = [{"text": _cut(f["title"], 300), "reasoning": _cut(f.get("detail") or None, 300), "source": SOURCE}
                for f in report["findings"][:MAX_FINDINGS]]
    if not findings:
        findings = [{"text": _cut(report["headline"], 300), "reasoning": None, "source": SOURCE}]
    block = {"type": "findings", "findings": findings,
             "recommendations": [{"text": _cut(a, 200), "reason": None} for a in report["actions"][:MAX_ACTIONS]],
             "limitations": [_cut(f"{p['label']}: not available yet. {p['note']}", 200)
                             for p in report.get("placeholders", [])[:MAX_LIMITS]]}
    return kpis, block


def report_site(scope: DataScope, site_id: str) -> tuple[str | None, str | None]:
    """The site a report is for inside a data scope, or the sentence that refuses it (chunk 285).

    A report is labelled with its site, so it may only be built for a site the scope covers; a
    scope cut down to a channel's sites must never carry a wider label than its figures.

    >>> every, bri = DataScope("c", all_sites=True), DataScope("c", site_ids=("BRI",))
    >>> report_site(every, "all"), report_site(every, "BRI"), report_site(bri, "all")
    (('all', None), ('BRI', None), ('BRI', None))
    >>> report_site(bri, "LON")[1]
    'LON is outside the sites this answer may use (BRI), so no report is shown.'
    """
    # Step 1: A scope of every site answers what was asked, as it always has
    if scope.all_sites:
        return site_id, None
    covered = ", ".join(scope.site_ids)
    if not scope.site_ids:
        return None, "This answer may use no site, so no report is shown."
    # Step 2: One named site must be one the scope covers, otherwise the report would be empty
    # under a label that promises that site
    if site_id != ALL_SITES_ID:
        if site_id in scope.site_ids:
            return site_id, None
        return None, f"{site_id} is outside the sites this answer may use ({covered}), so no report is shown."
    # Step 3: "All sites" inside one site can only honestly be that site; inside several it has
    # no report of its own, because a report is for one site or for every site
    if len(scope.site_ids) == 1:
        return scope.site_ids[0], None
    return None, (f"This answer may use {covered} only, and the report is for one site or for every site. "
                  f"Choose one of those sites for it.")


async def _site(db: AsyncSession, cc: str, site_id: str) -> Site | None:
    return next((s for s in await list_sites(db, cc) if s.site_id == site_id), None)


async def answer(db: AsyncSession, command: str, customer_code: str, site_id: str | None,
                 record: access.AccessRecord | None, *, now: datetime | None = None,
                 scope: DataScope | None = None) -> tuple[str, list[dict]]:
    """The answer to /brief, /review or /logins: one lead line and the reports' blocks, or one plain
    sentence when the person may not see what it covers. `scope` is the data scope the answer is
    read within (the asker's, cut down to a channel's sites for a routine sent to one): the report
    is built only for a site it covers.

    ("/brief", BRI, a supervisor of BRI) -> ("Brighton brief: …", [kpis, findings, kpis, findings]) ;
    ("/review", BRI, a supervisor of BRI) -> ("Site performance compares every site…", []) ;
    ("/brief", all sites, an Admin, scope cut to BRI) -> ("Brighton brief: …", [...])
    """
    # Step 1: Who may see what: /review covers every site, /brief the site the person is on
    site_id = site_id or ALL_SITES_ID
    if command == "/review":
        if not access.decide(record, "view_all_sites", ALL_SITES_ID).is_allowed:
            return ("Site performance compares every site, so it is for people who may see every site. "
                    "Try /brief for your own site."), []
        if scope is not None and not scope.all_sites:
            return ("Site performance compares every site, so it is not shown where only some sites "
                    "may be used. Try /brief for one of them."), []
        site = None
    else:
        capability = "view_all_sites" if site_id == ALL_SITES_ID else "view_own_site"
        if not access.decide(record, capability, site_id).is_allowed:
            return f"{'All sites' if site_id == ALL_SITES_ID else site_id} is not one of your sites. Choose your site and ask {command} again.", []
        if scope is not None:
            # the owner may see it; now keep the report inside what the answer may use (chunk 285)
            site_id, refusal = report_site(scope, site_id)
            if refusal is not None:
                return refusal, []
        site = None if site_id == ALL_SITES_ID else await _site(db, customer_code, site_id)
    # Step 2: The reports, built as the Library builds them, so the two cannot disagree. The
    # sign-ins report needs no pick release, so it is still answered where the others cannot be
    row = await routine_reports.compute(db, customer_code, site, now=now)
    reports = [row["reports"][rid] for rid in REPORTS_BY_COMMAND[command] if rid in row["reports"]]
    if not reports:
        return f"No figures to report yet: {row.get('note') or 'the data could not be read'}.", []
    blocks: list[dict] = []
    for report in reports:
        kpis, findings = blocks_of(report)
        blocks += ([kpis] if kpis else []) + [findings]
    # Step 3: One lead line that says what came back, so the answer reads before the blocks
    if command == "/review":
        return f"Site performance: {reports[0]['headline']}.", blocks
    scope_name = f"{row['scope'][0].upper()}{row['scope'][1:]}"
    lead = (reports[0]["headline"] if len(reports) == 1
            else " · ".join(f"{r['title']}: {r['headline']}" for r in reports))
    return f"{scope_name} {LEAD_WORD[command]}: {lead}.", blocks
