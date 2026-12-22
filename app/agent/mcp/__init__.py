"""MCP: outside tool servers, offered to the model only as tools a person approved (plan C8, C5).

`pins.py` holds what was approved: a server per tenant and each of its tools pinned to the
exact name, description and input schema that were reviewed, with its effect (read or write)
decided here, never by the server. `connection.py` is the port to a live server, with the
adapter over the official `mcp` SDK. `namespace.py` turns a tenant's pinned tools into a
capability namespace `mcp.<server>`: a read tool runs after the executor rechecks the pin; a
write tool only proposes the action. `approvals.py` binds a proposed write to one person and
one exact action, and `executor.py` runs an approved write once, from backend code, never from
a model. Nothing here imports the database: the Postgres rows live in `app/services/mcp/`.
"""
