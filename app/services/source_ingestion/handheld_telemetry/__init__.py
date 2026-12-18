"""The handheld telemetry log: one JSON object per line, written by the handheld app.

`parser.py` reads lines into typed records and `event_names.py` files each event under an
`area.action` name. Nothing in this package touches the database or the network.
"""
