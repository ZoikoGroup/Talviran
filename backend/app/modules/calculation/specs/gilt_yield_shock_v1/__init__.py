"""gilt_yield_shock_v1: a conventional gilt repriced after a yield shock
(plan item 2.2, TAL-GAP-002 §8 INT-03.3).

A scenario is a conditional experiment, never an observation or a forecast:
"if the gilt's yield were Y, its dirty price under the DMO formula would be
P". It never overwrites an observed or calculated value; it records the
baseline it started from and the shock applied to it.

implementation.py is production; shadow_implementation.py is the
independent check (FIN-001 dual-implementation gate); golden/ holds the
corpus scripts/approve_calculation_spec.py runs before this spec may
produce anything.
"""
