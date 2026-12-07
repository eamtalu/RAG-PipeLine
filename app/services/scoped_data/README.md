# Scoped data

The one seam between the agent's data tools and the data tables.
It answers one question: which rows may this run read.

## What it holds

- `scope.py` - `DataScope`: the customer, the sites and the data categories one run may read.
  It is built from a person's access record, or for a system caller that has no person.
- `registry.py` - the rule for every table a data tool may read.
  A table with no rule cannot be read through a scoped session.
- `session.py` - `limit_session` and `open_session`: a database session that adds the scope to every select it runs, wherever the query is built.

## The rules

- `SiteLimited` - rows of one customer and one site, named by a column.
- `SubjectLimited` - forecast rows; a site-limited person reads their sites' subjects and never the customer total.
- `ThroughTransaction` - log lines and their assignment rows, which carry no site; read by whoever may read the transaction they belong to.
- `AllSitesOnly` - operational rows that have no site; only a person who may see every site reads them.
  No table uses it today; a new table without a site starts here.
- `CustomerWide` - settings and reference data.
- `OwnedBy` - a child table with no customer column, limited through the row that owns it.
- `Shared` - a list that is the same for every customer and names no one.

## The company (chunk 279)

- A scope built for a person, or for a group's sites, names one company: the one enabled company of its data space (`access.company_census`).
- A caller that names a data space and nobody in it (the standalone web app, which has no sign-in) gets `space_scope`: the one enabled company, every site.
  It cannot be limited to a person's sites, because the server does not know who is asking.
  A data space with no company recorded has no such scope and is read as before; one with companies recorded but not exactly one enabled is closed.
- `company_for` names the company a lookup by key is about (a delivery number, an advisory key, a watch): the session's own, else the data space's one enabled company.
- Every table that carries a company is then read by it, for a person with every site as well as for a person limited to sites.
  Example: an Admin with every site asks for today's picks and gets company 701's picks, never company 702's that arrived in the same data space.
  Example: a supervisor of a site whose warehouse code exists under two companies reads the rows of the enabled company only.
- A row that names no company is no company's, so a company scope does not read it.
- A data space with no enabled company, or with more than one, gives a closed scope: nothing is read, and `closed_reason` says why.
  A scope is never widened to make a read work.
- A sign-in is tagged with its company and warehouse from the WMS reply when it is written (chunk 281), so it is its company's row like any other.
  One that could not be tagged is read by nobody; there is no exception for it.
- A scope with no company (`DataScope.for_system`, the web's service caller) reads as before.
- A read that must never add two companies together asks the session first: `scoped_data.company_of(db)` names the one company the session reads within, or nothing (chunk 283).
  Example: the library's sweep builds the Handheld sign-ins report through a session of the site's scope, so Brighton's row holds company 701's Brighton sign-ins.
  Example: the same builder given an open session returns no sign-ins report at all, instead of a figure that mixes companies.
- The forecast is made per company (chunk 284): its four tables carry the company, a company scope reads its own company's rows, and a forecast row with no company is read by no company scope.
  Example: an Admin of company 701 opens the forecast and sees 701's lines per day, learned from 701's picks only.
  Example: a supervisor of site AAA in company 701 reads the AAA forecast of 701, never the AAA forecast of 702.
- Tables with no company column (the fact ledger, conversations) are not limited by company.

## Narrowing rules (chunk 317)

- `narrowing.py` holds small rules that each cut a base scope down, applied in order by `apply_narrowings`.
- A rule implements `ScopeNarrowing`: `async narrow(db, scope) -> DataScope`.
  It never widens a scope, and once a scope is closed the later rules are not asked, so the person reads the first reason.
- `SitesNarrowing` keeps the sites a scope shares with a set of sites, as a group's channel needs.
  Example: an Admin's routine posted to the group "BRI · Stock" reads Brighton only.
  Example: a Supervisor of Brighton whose routine goes to a London group reads nothing.
- `SelectedSiteNarrowing` keeps only the site selected in the context bar; "All sites" or no site leaves the scope as it is.
  A site outside the base scope closes it with a reason, never falls back to every site.
  Example: an Admin on Brighton asks how many picks are open and gets company 701's Brighton picks only; on All sites, every site.
  Example: a Supervisor of Brighton whose page sends London reads nothing and is told "this site is outside what you may see".
- `app/teams_consumer.py` builds the base scope (Live, or the test company in Test) and then applies the list `_narrowings` gives for the run.
  The next limit (a company, a zone, a shift) is one more class here and one more line in `_narrowings`.

## Adding a table

Add one line to `RULES` in `registry.py` with the rule that fits.
Access control classifies its own tables in `app/services/access/tables.py`, because no other package imports the access models.

## Boundary

- This package imports access control through its front door, the data models, and SQLAlchemy.
  It imports no feature, no agent code and no web code.
- Other code imports `app.services.scoped_data` itself, never a file inside it.
- `tests/test_scoped_data_boundary_chunk220.py` holds both rules.

## Who calls it

- `app/teams_consumer.py` builds the asker's `DataScope` for every question and every routine run.
- `app/services/analytics_agent/namespaces.py` opens a scoped session for every call of a logs or analytics tool.
- A caller with no person (the web's service token, the golden questions) reads every site of its customer.
