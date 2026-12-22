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
)
