"""Day 27: release gates built from cases people wrote.

`cases` loads the eval set (each case has an author, the exception it came from, the expected
behaviour and why), `contracts` says what each agent may call and do, `scoring` checks one
recorded output against one case with code (no model call), and `gate` turns the results into a
pass or a failed build. `models` holds the pinned model IDs; `spans` reads AgentCore trace spans
for the live evaluator.
"""
