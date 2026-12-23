"""The metric definitions the code proposes, written as drafts by `scripts/business_dictionary.py
seed`. A draft is served to nobody: a Data Publisher approves and publishes it.

The fill-rate figures follow the owner's decisions of 22 and 23 Dec 2026 and the reviews of
chunks 410 and 419: fill rate weighs every pick line alike, and units of different kinds (EA, KG,
CS) are never added. They stay drafts until a Data Publisher publishes them.
"""

from app.services.business_dictionary.metrics import MetricDraft

SEED: tuple[MetricDraft, ...] = (
    MetricDraft(
        key="fill_rate",
        name="Fill rate",
        counts="The average of each pick line's share filled over the pick lines the handhelds "
               "confirmed, each line capped at 100%: 10 milk and 10 bread ordered, 12 milk and 8 "
               "bread picked is (100% + 80%) / 2 = 90%. An over-pick never hides a shortage, and "
               "every line weighs the same whatever its unit.",
        grain="pick line (one confirmed ReportingNumber)",
        window="event time, [start, end) in the site's time zone",
        missing_data="A line with no expected quantity is left out and marks the result "
                     "incomplete; no judged line gives no figure, never 100%.",
        unit="share of lines",
        builder="fill_rate.2",
        output="fill_rate",
        aliases=("fill rate", "line fill rate"),
    ),
    MetricDraft(
        key="lines_in_full",
        name="Pick lines fulfilled in full",
        counts="Pick lines picked in full of the pick lines that can be judged; a line picked "
               "over its order is in full, a partial pick is not.",
        grain="pick line (one confirmed ReportingNumber)",
        window="event time, [start, end) in the site's time zone",
        missing_data="A line with no expected quantity is left out and marks the result "
                     "incomplete; no judged line gives no figure, never 100%.",
        unit="share of lines",
        builder="fill_rate.2",
        output="lines_in_full_rate",
        aliases=("pick lines fulfilled in full", "lines fulfilled in full", "lines in full"),
    ),
    MetricDraft(
        key="short_lines",
        name="Short pick lines",
        counts="Pick lines picked short of their expected quantity (one settled row with "
               "is_short); a line with no expected quantity is not counted.",
        grain="pick line (one confirmed ReportingNumber)",
        window="event time, [start, end) in the site's time zone",
        missing_data="A line with no expected quantity is left out and marks the result "
                     "incomplete.",
        unit="pick lines",
        builder="fill_rate.2",
        output="short_lines",
        aliases=("short lines", "short picks", "short releases"),
    ),
    MetricDraft(
        key="units_short",
        name="Units short",
        counts="Units short on short pick lines only, per unit kind from the item list (2 EA, "
               "3 KG): units of different kinds are never added, an over-pick never cancels a "
               "shortage, and an item with no known unit is shown as unknown.",
        grain="pick line (one confirmed ReportingNumber)",
        window="event time, [start, end) in the site's time zone",
        missing_data="A line with no expected quantity is left out and marks the result "
                     "incomplete.",
        unit="units per kind",
        builder="fill_rate.2",
        output="units_short",
        aliases=("units short", "quantity short"),
    ),
    MetricDraft(
        key="deliveries_on_time",
        name="Deliveries on time",
        counts="Closed deliveries that were fine, of the judged ones (fine, held and missed), "
               "by the at-risk rules with the site's held allowance: fine means on the van "
               "before the route's usual ready time plus that allowance; held means on the van "
               "and complete but later than that, or loaded or picked late; missed means the van "
               "went without it. Unknown deliveries are counted beside the figure, never in it.",
        grain="delivery (one closed at-risk row)",
        window="departure day, [first, last] in the site's time zone",
        missing_data="A delivery the board lost sight of is unknown and left out; no judged "
                     "delivery gives no figure, never 100%.",
        unit="share of deliveries",
        builder="delivery_performance.1",
        output="on_time_rate",
        aliases=("deliveries on time", "on-time deliveries", "delivery performance"),
    ),
    MetricDraft(
        key="deliveries_went",
        name="Deliveries that went",
        counts="Closed deliveries that went on the van, in time or late (fine and held), of the "
               "judged ones: fine, held and missed. Unknown deliveries are counted beside the "
               "figure, never in it.",
        grain="delivery (one closed at-risk row)",
        window="departure day, [first, last] in the site's time zone",
        missing_data="A delivery the board lost sight of is unknown and left out; no judged "
                     "delivery gives no figure, never 100%.",
        unit="share of deliveries",
        builder="delivery_performance.1",
        output="went_rate",
        aliases=("deliveries that went", "deliveries went"),
    ),
    MetricDraft(
        key="handhelds_offline_minutes",
        name="Handheld offline minutes",
        counts="Minutes the site's scanners were cut off from the WMS on their own: a run of calls "
               "the WMS never answered, inside one app run, added up over the scanners. Time a "
               "scanner was switched off or logged out never counts, and a gap during a site-wide "
               "outage (three or more scanners cut off at once) is counted as an outage instead.",
        grain="scanner gap (a run of unanswered calls in one app run)",
        window="the instants [start, end) of the period, in the site's time zone",
        missing_data="A data space with no handheld telemetry has no figure: 'no handheld "
                     "telemetry yet', never 0.",
        unit="minutes",
        builder="handheld_offline.1",
        output="offline_minutes",
        aliases=("handheld offline minutes", "scanner offline time", "scanners offline"),
    ),
    MetricDraft(
        key="handhelds_site_wide_outages",
        name="Handheld site-wide outages",
        counts="Stretches when three or more of the site's scanners were cut off from the WMS at "
               "once, overlapping gaps joined into one outage: the network or the server failed, "
               "not a scanner.",
        grain="outage (overlapping site-wide gaps joined)",
        window="the instants [start, end) of the period, in the site's time zone",
        missing_data="A data space with no handheld telemetry has no figure: 'no handheld "
                     "telemetry yet', never 0.",
        unit="outages",
        builder="handheld_offline.1",
        output="site_wide_outages",
        aliases=("site-wide outages", "scanner outages", "wms outages"),
    ),
)
