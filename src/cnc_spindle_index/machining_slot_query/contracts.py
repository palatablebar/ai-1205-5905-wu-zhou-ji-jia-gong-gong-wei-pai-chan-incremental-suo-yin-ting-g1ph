"""Public contracts for M6 heterogeneous CNC slot retrieval, Welford normalization, and RRF fusion."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class BoundaryMode(str, Enum):
    """How a single-sided time bound (earliest start or latest finish) restricts candidates."""

    CONTAIN = "contain"
    """The whole usable work window must lie inside [earliest_start_min, latest_finish_min]."""

    INTERSECT = "intersect"
    """The usable work window only has to share time with the bounded horizon."""


@dataclass(frozen=True)
class ChangeoverPolicy:
    """Preparation minutes deducted between adjacent shifts before usable work minutes are computed.

    ``pallet_quick_change_min`` applies when both adjacent shifts carry a zero-point pallet
    quick-change fixture. Every other fixture handover uses ``manual_swap_min``.
    """

    pallet_quick_change_min: int = 15
    manual_swap_min: int = 45
    pallet_fixture_keys: tuple[str, ...] = ("PALLET_EROWA_148", "ZERO_POINT_96", "SCHUNK_VERO_S")

    def prep_between(self, previous: Any, current: Any) -> int:
        """Return the changeover preparation minutes due before ``current`` follows ``previous``."""
        prev_fixtures = set(getattr(previous, "active_fixtures", ()))
        curr_fixtures = set(getattr(current, "active_fixtures", ()))
        pallet_keys = set(self.pallet_fixture_keys)
        if prev_fixtures & pallet_keys and curr_fixtures & pallet_keys:
            return int(self.pallet_quick_change_min)
        return int(self.manual_swap_min)


@dataclass(frozen=True)
class SlotSearchQuery:
    """Workorder dispatch query over 5-axis geometry, RPM, fixtures, and time window."""

    query_id: str = "Q-DEFAULT"
    required_x_mm: float = 0.0
    required_y_mm: float = 0.0
    required_z_mm: float = 0.0
    required_a_deg: float = 0.0
    required_rpm: int = 0
    max_repeat_um: float = 100.0
    required_tools: int = 0
    window_start_min: int | None = None
    window_end_min: int | None = None
    required_fixtures: tuple[str, ...] = field(default_factory=tuple)
    required_probes: tuple[str, ...] = field(default_factory=tuple)
    excluded_machines: tuple[str, ...] = field(default_factory=tuple)
    top_k: int = 5
    fusion_mode: str = "rrf"
    expected_config_hash: str | None = None
    required_duration_min: int = 0
    earliest_start_min: int | None = None
    latest_finish_min: int | None = None
    boundary_mode: str = BoundaryMode.CONTAIN.value
    allow_shift_chaining: bool = True
    apply_changeover_prep: bool = True


@dataclass(frozen=True)
class WelfordSummary:
    """Single-pass online mean, variance, and standard deviation summary."""

    count: int
    mean: float
    m2: float
    variance: float
    stddev: float


@dataclass(frozen=True)
class WorkWindowCandidate:
    """One dispatchable work window: a single shift or a chained run of adjacent same-machine shifts.

    Time fields always describe the *usable* half-open window after changeover preparation has
    been deducted. ``raw_start_min`` / ``raw_end_min`` preserve the original booked boundaries.
    """

    anchor_slot_id: str
    machine_id: str
    slot_ids: tuple[str, ...]
    start_min: int
    end_min: int
    raw_start_min: int
    raw_end_min: int
    usable_minutes: int
    prep_minutes: int
    changeover_modes: tuple[str, ...]
    available_tools: int
    spindle_load_pct: float
    thermal_offset_um: float
    x_travel_mm: float
    y_travel_mm: float
    z_travel_mm: float
    a_tilt_deg: float
    max_rpm: int
    repeat_pos_um: float
    span_shift_count: int = 1

    @property
    def duration_min(self) -> int:
        return self.end_min - self.start_min

    @classmethod
    def from_slot(cls, slot: Any) -> "WorkWindowCandidate":
        """Wrap a single NormalizedSlotRecord as a zero-prep one-shift work window."""
        return cls(
            anchor_slot_id=slot.slot_id,
            machine_id=slot.machine_id,
            slot_ids=(slot.slot_id,),
            start_min=slot.start_min,
            end_min=slot.end_min,
            raw_start_min=slot.start_min,
            raw_end_min=slot.end_min,
            usable_minutes=slot.end_min - slot.start_min,
            prep_minutes=0,
            changeover_modes=("SHIFT_START",),
            available_tools=slot.available_tools,
            spindle_load_pct=slot.spindle_load_pct,
            thermal_offset_um=slot.thermal_offset_um,
            x_travel_mm=slot.x_travel_mm,
            y_travel_mm=slot.y_travel_mm,
            z_travel_mm=slot.z_travel_mm,
            a_tilt_deg=slot.a_tilt_deg,
            max_rpm=slot.max_rpm,
            repeat_pos_um=slot.repeat_pos_um,
            span_shift_count=1,
        )


@dataclass(frozen=True)
class RankedSlotHit:
    """Single ranked machining slot returned by heterogeneous RRF / Z-Score fusion."""

    rank: int
    slot_id: str
    machine_id: str
    start_min: int
    end_min: int
    fused_score: float
    channel_scores: dict[str, float]
    usable_start_min: int | None = None
    usable_end_min: int | None = None
    usable_minutes: int | None = None
    prep_minutes: int = 0
    changeover_modes: tuple[str, ...] = ()
    slot_ids: tuple[str, ...] = ()
    span_shift_count: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "slot_id": self.slot_id,
            "machine_id": self.machine_id,
            "start_min": self.start_min,
            "end_min": self.end_min,
            "fused_score": round(self.fused_score, 8),
            "channel_scores": {k: round(v, 6) for k, v in self.channel_scores.items()},
            "usable_start_min": self.usable_start_min if self.usable_start_min is not None else self.start_min,
            "usable_end_min": self.usable_end_min if self.usable_end_min is not None else self.end_min,
            "usable_minutes": self.usable_minutes if self.usable_minutes is not None else (self.end_min - self.start_min),
            "prep_minutes": self.prep_minutes,
            "changeover_modes": list(self.changeover_modes),
            "slot_ids": list(self.slot_ids) if self.slot_ids else [self.slot_id],
            "span_shift_count": self.span_shift_count,
        }


@dataclass(frozen=True)
class SlotSearchResponse:
    """Structured search response with empty-hit protection and bound epoch hash."""

    query_id: str
    epoch_id: str
    revision: int
    config_hash: str
    fusion_mode: str
    total_candidates: int
    hits: tuple[RankedSlotHit, ...]
    degraded_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "epoch_id": self.epoch_id,
            "revision": self.revision,
            "config_hash": self.config_hash,
            "fusion_mode": self.fusion_mode,
            "total_candidates": self.total_candidates,
            "hits": [h.to_dict() for h in self.hits],
            "degraded_reason": self.degraded_reason,
        }
