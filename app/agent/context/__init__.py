"""Context and memory: what a conversation is about, kept as small checked records.

`subjects` builds a focus subject from what a run really did. `shortlist` picks the earlier
subjects a new question may refer to. Nothing here stores question text, answer text or a
figure: a subject says what was looked at, and the figures are always fetched again.
"""
