"""The orchestrator: turns what a message is into how it is answered (agent, tier, tools).

It reads an `IntentResult` and never a model's raw scores; the gateway then picks the model for
the tier it names.
"""
