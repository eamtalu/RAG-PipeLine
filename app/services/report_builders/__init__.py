"""Report builders: fixed-rule backend calculations of the figures pages, answers and reviews share.

Each builder reads settled data for one window, applies one written rule, and returns the figure
with its window and the evidence behind it, so a page, a Teams answer and the weekly review can
never show two different numbers under one name (plan, Gate 2 chunk I). A model never computes a
figure: it asks for one through a tool, and the tool calls the builder.
"""

#: every fixed-rule builder a published metric may name, with the outputs it returns; the business
#: dictionary refuses a definition that names anything else (chunk 411)
BUILDERS: dict[str, tuple[str, ...]] = {
    "fill_rate": ("fill_rate", "lines_in_full_rate", "units_short", "short_lines"),
}
