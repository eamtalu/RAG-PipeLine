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
)
