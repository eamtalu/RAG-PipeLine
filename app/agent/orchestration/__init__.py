"""Orchestration: turns what a message or a schedule asks for into which agents run, and when.

For Ask, `run_plan` reads an `IntentResult` (never a model's raw scores) and picks one agent,
its tier and its tools. For a workflow, `orchestrator` runs a `workflow.WorkflowPlan`'s stages,
keeps every step in `workflow_state`, and resumes a stopped run. Both read the declared agents
in `agents`.
"""
