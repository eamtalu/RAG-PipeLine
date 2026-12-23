"""The metric definitions the code proposes, written as drafts by `scripts/business_dictionary.py
seed`. A draft is served to nobody: a Data Publisher approves and publishes it.

The two fill-rate figures follow the owner's decisions of 22 Dec 2026 and the reviews of chunk
410. Whether fill rate may add units of different kinds (EA, KG, CS) is still the owner's open
question, so these stay drafts until it is answered.
"""

from app.services.business_dictionary.metrics import MetricDraft

SEED: tuple[MetricDraft, ...] = (
    MetricDraft(
        key="fill_rate",
        name="Fill rate",
        counts="Units picked of units expected over the pick lines the handhelds confirmed; units "
               "short are summed over short lines only, so an over-pick never cancels a shortage.",
        grain="pick line (one confirmed ReportingNumber)",
        window="event time, [start, end) in the site's time zone",
        missing_data="A line with no expected quantity is left out and marks the result "
                     "incomplete; no judged line gives no figure, never 100%.",
        unit="share of units",
        builder="fill_rate",
        output="fill_rate",
        aliases=("fill rate", "unit fill rate"),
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
        builder="fill_rate",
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
        builder="fill_rate",
        output="short_lines",
        aliases=("short lines", "short picks", "short releases"),
    ),
    MetricDraft(
        key="units_short",
        name="Units short",
        counts="Minus the sum of shortfall over short pick lines only, so an over-pick never "
               "cancels a shortage. Units of different kinds are added (open owner question).",
        grain="pick line (one confirmed ReportingNumber)",
        window="event time, [start, end) in the site's time zone",
        missing_data="A line with no expected quantity is left out and marks the result "
                     "incomplete.",
        unit="units (mixed kinds)",
        builder="fill_rate",
        output="units_short",
        aliases=("units short", "quantity short"),
    ),
)
