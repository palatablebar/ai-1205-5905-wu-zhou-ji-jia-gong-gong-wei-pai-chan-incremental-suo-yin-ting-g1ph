"""M6: Machining slot query with Welford variance, RRF/Z-Score fusion, and empty-hit protection."""

from cnc_spindle_index.machining_slot_query.contracts import (
    BoundaryMode,
    ChangeoverPolicy,
    RankedSlotHit,
    SlotSearchQuery,
    SlotSearchResponse,
    WelfordSummary,
    WorkWindowCandidate,
)
from cnc_spindle_index.machining_slot_query.service import MachiningSlotQueryService

__all__ = [
    "BoundaryMode",
    "ChangeoverPolicy",
    "MachiningSlotQueryService",
    "RankedSlotHit",
    "SlotSearchQuery",
    "SlotSearchResponse",
    "WelfordSummary",
    "WorkWindowCandidate",
]
