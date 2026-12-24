"""treasury_yield_shock_v1: a fixed-coupon US Treasury Note or Bond repriced
after a yield shock (plan item 2.2, TAL-GAP-002 §8 INT-03.3).

The US Treasury counterpart of gilt_yield_shock_v1: the same typed shocks
and the same rejections, priced with treasury_risk_metrics_v1's US Treasury
price/yield formula (31 CFR 356 Appendix B) instead of the DMO formula. A
scenario is a conditional experiment, never an observation or a forecast,
and it never overwrites an observed or calculated value.

implementation.py is production; shadow_implementation.py is the
independent check (FIN-001 dual-implementation gate); golden/ holds the
corpus scripts/approve_calculation_spec.py runs before this spec may
produce anything.
"""
