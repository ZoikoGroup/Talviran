"""The calculation side of the dependency graph (plan item 2.3, TAL-GAP-001
G12, TAL-GAP-002 INT-04.1): which calculation results were derived from
given accepted facts, at any depth.

Two kinds of edge, both relational and indexed:

- calculation.calculation_input: result <- accepted fact (every pipeline);
- calculation.calculation_dependency: result <- result (a gilt's model
  risk metrics from its model price; a scenario from its baseline).

The walk is a recursive query bounded by MAX_DEPTH, so even a cycle
(impossible by construction - a result only ever names an older result -
and refused for self-edges by a CHECK constraint) could not loop forever.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.calculation.models import CalculationDependency

#: Hops from a fact. TAL-GAP-002's run limit is a dependency depth of 6;
#: twice that leaves room without ever being unbounded.
MAX_DEPTH = 12

_DESCENDANTS = text(
    """
    WITH RECURSIVE reach(id, depth) AS (
        SELECT calculation_result_id, 1
        FROM calculation.calculation_input
        WHERE accepted_fact_id = ANY(:fact_ids)
      UNION
        SELECT d.calculation_result_id, r.depth + 1
        FROM calculation.calculation_dependency d
        JOIN reach r ON d.input_calculation_result_id = r.id
        WHERE r.depth < :max_depth
    )
    SELECT id, min(depth) FROM reach GROUP BY id
    """
)


async def descendant_results(
    session: AsyncSession, *, fact_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """Every calculation result derived from `fact_ids`, directly (depth 1)
    or through other results, with its smallest depth."""
    if not fact_ids:
        return {}
    rows = await session.execute(
        _DESCENDANTS, {"fact_ids": list(fact_ids), "max_depth": MAX_DEPTH}
    )
    return {row[0]: int(row[1]) for row in rows}


def record_dependency(
    session: AsyncSession,
    *,
    calculation_result_id: uuid.UUID,
    input_calculation_result_id: uuid.UUID,
    role: str,
) -> None:
    """The edge result <- input result. Call in the same transaction that
    stores the result."""
    session.add(
        CalculationDependency(
            calculation_result_id=calculation_result_id,
            input_calculation_result_id=input_calculation_result_id,
            role=role,
        )
    )
