# The web app's company and site choice

Written 19 Dec 2026, chunk 368.
The standalone web app has no sign-in, so the server knows which data space a request names (`X-Customer-Code`) and nothing about the person.
This describes how a user of the web app chooses the company and the site they look at, and how every read follows that choice.

## The rule before

Every operational web route reads through one dependency, `get_company_session` (`app/api/deps.py`), which limits the request's database session.

- One company enabled for the data space: that company, every site.
- No company recorded: the data space is read as it always was.
- Companies recorded but not exactly one enabled: nothing is read, with the note "more than one company is enabled for this data and none has been chosen".

The last case made a test data space with two enabled companies unreadable in the web app.

## The choice

The web app sends two optional request headers with every call.

| Header | Meaning | When it is left out |
| --- | --- | --- |
| `X-Data-Company` | The company the user chose. | The data space's one enabled company, as before. |
| `X-Data-Site` | The site the user chose. | Every site. |

- `get_data_choice` reads them; a blank value is "not chosen"; a value that cannot be a company number or a site id is refused with `400`.
- `space_scope` (`app/services/scoped_data/places.py`) builds the scope from them.
  The choice only ever narrows: a company must be enabled for the data space and a site must be one of its active sites, otherwise nothing is read and the note says why.
- A chosen site becomes the scope's one site, with the company and warehouse pairs that site stands for, exactly as a site selected in the Teams app.
- The assistant routes (`POST /logs/debug`, the analytics agent) build their scope from the same choice.

Nothing is opened that was closed: a caller of the web API could already read every site of the enabled company.

## What may be chosen

`GET /api/v1/logs/data-scope/options` returns the enabled companies and the active sites of the data space.

```json
{
  "companies": [{"company": "701", "name": null}, {"company": "702", "name": "Training"}],
  "sites": [{"site_id": "AAA", "name": "Site AAA"}],
  "needs_company": true
}
```

`needs_company` is true when more than one company is enabled: the web app must then send `X-Data-Company`, or it is shown nothing.

## What the response says

Routes that already report their scope keep doing so: `X-Data-Company` and `X-Data-Scope-Note` on `GET /logs/transactions/view`, `company` and `scope_note` in the at-risk board.

## Handheld telemetry in the web app

Chunk 369 adds the first reader of the telemetry tables.

| Route | What it returns |
| --- | --- |
| `GET /api/v1/logs/handheld/events` | One page of a day's events, newest first. |
| `GET /api/v1/logs/handheld/events/{id}` | One event with everything its line carried (`attrs`). |

- `date` is required and is the customer's local day; `hour` narrows it to one hour.
- Filters: `user`, `device`, `failed_only` (a failed call or a crash).
- Pages: `limit` (up to 500) and `offset`; `has_more` says whether another page exists.
  `total` is counted only with `with_total=true`, because a count reads every matching row.
- `X-Data-Site` limits the list to the warehouses that site stands for.
  A line written before sign-in names no warehouse; it follows its session, so a crash on the sign-in screen stays in its site's list.
- `X-Data-Company` does not limit the list, and the response says so in `scope_note`: the telemetry log carries no company.
- The session is the request's plain one, not the company scope, for the same reason.
- `GET /logs/data-scope/options` gains `has_handheld_logs`, so the web app offers the handheld list only where there is something behind it.

The time in these routes is the handheld's own clock, which can run minutes ahead.

## Not covered

- Handheld telemetry carries a site (`warehouse`) and no company, so a company choice cannot limit it.
- A row that names no company is not read once a company applies, as before.
