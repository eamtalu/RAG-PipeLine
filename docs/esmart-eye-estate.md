# eSmart Eye estate: dev and customer installations (short, public version)

This repository is PUBLIC on GitHub, so this file deliberately holds no server addresses, cloud account ids, URLs, directory ids or customer names.
The full version, with all of those, lives in the private repositories `teams-agent-edge` and `matrix-log-explorer` as `docs/esmart-eye-estate.md`, and in the owner's `/info-tmp-esmart-eye` command.
Last verified: 10 Dec 2026, release v0.9.4.

## The product

- This backend (FastAPI, Postgres 16, Qdrant) ingests WMS log files over SSH, runs analytics, forecast and at-risk loops, and answers questions.
- A Next.js web app (`matrix-log-explorer`) is its browser front end.
- A Teams edge on AWS Lambda (`teams-agent-edge`) is its Microsoft Teams front end; the backend's Teams consumer pulls questions from that edge's queue and posts answers back.

## Two environments, one code line

- There is ONE `main` branch and NO per-customer branch.
- Dev runs on our office server with our dev Teams edge; the customer installation (TMP) runs on the customer's own server with its own Teams edge, queue and table.
- Both run the same commits; they differ only in settings (`.env`, `/etc/fastapirag/teams-consumer.env`), which are never committed.
- Releases are annotated tags `vX.Y.Z`: `v0.9.4` marks backend `ddccfc0` (10 Dec 2026), `v0.9.3` marked `b4dbabe` (10 Dec 2026), `v0.9.2` marked `eded92e` (9 Dec 2026).
- The Teams package keeps its own version and changes only when its manifest does.

## Rules

- Never point a server's Teams settings at another environment's edge: questions would be answered from the wrong customer's data.
- Never commit addresses, ids, tokens or env files here; this repository is public.
- After a backend change, restart `fastapirag`, `fastapirag-worker` and `fastapirag-teams-consumer` on the server, and check the consumer's start time.
