"""The intent classifier: what a message is, decided before any agent runs.

Three layers. Fixed rules settle what needs no model (the host supplies them). One small model
call scores what the rules pass on (`scores.py` checks its reply). Fixed thresholds turn the
scores into an `IntentResult` (`decision.py`). Nothing here picks an agent, a model or a tool:
the orchestrator plans the run from the result.
"""
