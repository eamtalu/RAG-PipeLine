"""Report builders: fixed-rule backend calculations of the figures pages, answers and reviews share.

Each builder reads settled data for one window, applies one written rule, and returns the figure
with its window and the evidence behind it, so a page, a Teams answer and the weekly review can
never show two different numbers under one name (plan, Gate 2 chunk I). A model never computes a
figure: it asks for one through a tool, and the tool calls the builder.
"""

#: every fixed-rule builder a published metric may name, with the outputs it returns; the business
#: dictionary refuses a definition that names anything else (chunk 411). A builder's name carries
#: its formula's version: "fill_rate.2" is the line-weighted fill rate with quantities per unit
#: (chunk 419), so a definition written for the earlier formula ("fill_rate") names a builder this
#: build no longer has and is refused, never served the new number under the old meaning.
BUILDERS: dict[str, tuple[str, ...]] = {
    "fill_rate.2": ("fill_rate", "lines_in_full_rate", "units_short", "short_lines"),
    # chunk 422: on time and went over the at-risk rules' judged deliveries
    "delivery_performance.1": ("on_time_rate", "went_rate"),
    # chunk 423: the Scanners page rules; local cut-off minutes and site-wide outages
    "handheld_offline.1": ("offline_minutes", "site_wide_outages"),
}
#: the builder every fill-rate source computes, by the one formula of `fill_rate.py`
FILL_RATE_BUILDER = "fill_rate.2"
#: the builder of the delivery performance figures (`delivery_performance.py`)
DELIVERY_PERFORMANCE_BUILDER = "delivery_performance.1"
#: the builder of the handheld offline figures (`handheld_offline.py`)
HANDHELD_OFFLINE_BUILDER = "handheld_offline.1"
#: the builders whose data carries no company and is read by site alone, whatever company the
#: person has selected (owner, 23 Dec 2026: a scanner moves between companies, not sites)
BY_SITE_ALONE = frozenset({HANDHELD_OFFLINE_BUILDER})
