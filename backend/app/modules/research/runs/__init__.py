"""Research runs (plan item 2.1, gap G09, TAL-GAP-002 §3-4).

A question becomes a plan of approved steps (plan.py), compiled and checked
before anything executes, then run step by step under fixed limits
(executor.py), with every state change recorded as a numbered event
(service.py). Operators (operators.py) only call deterministic platform
services; no step can write accepted facts or calculation results.
"""
