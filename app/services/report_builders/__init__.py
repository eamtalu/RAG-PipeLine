"""Report builders: fixed-rule backend calculations of the figures pages, answers and reviews share.

Each builder reads settled data for one window, applies one written rule, and returns the figure
with its window and the evidence behind it, so a page, a Teams answer and the weekly review can
never show two different numbers under one name (plan, Gate 2 chunk I). A model never computes a
figure: it asks for one through a tool, and the tool calls the builder.
"""
