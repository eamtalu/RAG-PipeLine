"""Release evals: how a classifier model is measured before it is trusted with routing.

`cases` reads the labelled questions, `grading` compares a decision with its label and adds the
errors up, `tuning` picks the thresholds for one model. None of it calls a model: the scripts
in `scripts/` collect a model's scores and hand them in.
"""
