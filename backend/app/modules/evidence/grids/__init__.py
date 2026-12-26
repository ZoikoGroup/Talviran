"""Filing extraction grids (plan item 2.7, INT-03.2, TAL-GAP G11).

A grid is a reproducible reading of filed financial tables: a definition binds
document versions, row subjects, columns (metric, period, unit kind) and the
admissible source classes; extraction turns each bound table cell into a
GridCell that keeps the original text, the source scale, the exact locator
and a state. Empty is never zero, an ambiguous character is never guessed,
and an arithmetic check can flag a cell but never change it. Extraction
establishes a faithful reading of what the filer wrote, not that the
filer's number is economically true.

The reading itself (model, cells, extract, compare) is deterministic and
pure - no database, no network, no model: the same tables and the same
definition always give the same cells. store.py is the only part that touches
the database (evidence.grid_*, migration 0054). Filing text is data -
nothing in a cell or footnote is ever read as an instruction.
"""
