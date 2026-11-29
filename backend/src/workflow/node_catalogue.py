"""CASE — the node catalogue the editor renders.

Kept as a named module (UNIFICATION_PLAN §1) while the definitions stay beside
the schemas they validate, so there is exactly one list.
"""

from .schemas import CATEGORY_LABELS, NODE_BY_TYPE, NODE_CATALOGUE, NodeDefinition, NodeField

__all__ = [
    "NODE_CATALOGUE",
    "NODE_BY_TYPE",
    "CATEGORY_LABELS",
    "NodeDefinition",
    "NodeField",
]
