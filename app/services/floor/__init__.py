"""The Floor page's feed (chunk 426): one site's night, as the handhelds saw it.

`night.py`         when a night starts and ends
`scans.py`         one handheld scan, and a night of them packed small
`stock_ledger.py`  the stock of a place over time, worked out from balances and scans
`order_lines.py`   what each delivery wants, and the pick lists it was picked from
`place_facts.py`   what was known of each place before the night, and the nights before it
`rows.py`          the rows the Teams edge mirrors, built from the parts above
`reader.py`        the reads, inside one company and one site
`window.py`        what was read is kept, so a pass reads only the newest part again

Everything but `reader.py` is pure. `app/services/teams/floor_page.py` runs it each minute.
"""
