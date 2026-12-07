"""Work-window construction: changeover prep deduction, adjacent-shift chaining, and time bounds.

The retrieval pipeline never treats a booked shift as fully usable: when a shift follows an
adjacent shift on the same machine, the fixture handover preparation (pallet quick-change or
manual swap) is deducted *before* usable work minutes are evaluated. Long workorders may span
a chain of contiguous same-machine shifts, provided every spanned shift keeps the required
tooling and the whole usable segment still satisfies the duration and time-bound constraints.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable, Sequence

from cnc_spindle_index.machining_slot_query.contracts import (
    BoundaryMode,
    ChangeoverPolicy,
    SlotSearchQuery,
    WorkWindowCandidate,
)
from cnc_spindle_index.mill_slot_stream.contracts import NormalizedSlotRecord


def _entry_changeover(
    predecessor: NormalizedSlotRecord | None,
    first: NormalizedSlotRecord,
    policy: ChangeoverPolicy,
    apply_prep: bool,
) -> tuple[int, str]:
    """Preparation minutes owed before the first chained shift can start machining."""
    if predecessor is None or not apply_prep:
        return 0, "SHIFT_START"
    prep = policy.prep_between(predecessor, first)
    mode = "PALLET_QUICK_CHANGE" if prep == policy.pallet_quick_change_min else "MANUAL_SWAP"
    return prep, mode


def _internal_changeover(
    previous: NormalizedSlotRecord,
    current: NormalizedSlotRecord,
    policy: ChangeoverPolicy,
    apply_prep: bool,
) -> tuple[int, str]:
    """Preparation minutes owed at an internal boundary inside a chained run."""
    if not apply_prep:
        return 0, "CONTIGUOUS_SHIFT"
    prep = policy.prep_between(previous, current)
    return prep, ("PALLET_QUICK_CHANGE" if prep == policy.pallet_quick_change_min else "MANUAL_SWAP")


def _build_chain_window(
    chain: Sequence[NormalizedSlotRecord],
    start_idx: int,
    end_idx: int,
    policy: ChangeoverPolicy,
    apply_prep: bool,
) -> WorkWindowCandidate:
    """Build one usable window for chain[start_idx:end_idx + 1], deducting every prep segment."""
    spanned = chain[start_idx : end_idx + 1]
    first = spanned[0]
    last = spanned[-1]

    predecessor = chain[start_idx - 1] if start_idx > 0 else None
    entry_prep, entry_mode = _entry_changeover(predecessor, first, policy, apply_prep)

    total_prep = entry_prep
    modes: list[str] = [entry_mode]
    for idx in range(start_idx, end_idx):
        boundary_prep, boundary_mode = _internal_changeover(
            chain[idx], chain[idx + 1], policy, apply_prep
        )
        total_prep += boundary_prep
        modes.append(boundary_mode)

    raw_start = first.start_min
    raw_end = last.end_min
    usable_start = raw_start + entry_prep
    usable_minutes = max(0, (raw_end - raw_start) - total_prep)

    return WorkWindowCandidate(
        anchor_slot_id=first.slot_id,
        machine_id=first.machine_id,
        slot_ids=tuple(s.slot_id for s in spanned),
        start_min=usable_start,
        end_min=raw_end,
        raw_start_min=raw_start,
        raw_end_min=raw_end,
        usable_minutes=usable_minutes,
        prep_minutes=total_prep,
        changeover_modes=tuple(modes),
        available_tools=min(s.available_tools for s in spanned),
        spindle_load_pct=max(s.spindle_load_pct for s in spanned),
        thermal_offset_um=max(s.thermal_offset_um for s in spanned),
        x_travel_mm=min(s.x_travel_mm for s in spanned),
        y_travel_mm=min(s.y_travel_mm for s in spanned),
        z_travel_mm=min(s.z_travel_mm for s in spanned),
        a_tilt_deg=min(s.a_tilt_deg for s in spanned),
        max_rpm=min(s.max_rpm for s in spanned),
        repeat_pos_um=max(s.repeat_pos_um for s in spanned),
        span_shift_count=len(spanned),
    )


def _chain_keeps_tooling(
    spanned: Sequence[NormalizedSlotRecord],
    query: SlotSearchQuery,
) -> bool:
    """Every shift in a chained run must carry the full required fixture/probe/tool envelope."""
    required_fixtures = set(query.required_fixtures)
    required_probes = set(query.required_probes)
    for slot in spanned:
        if not required_fixtures.issubset(set(slot.active_fixtures)):
            return False
        if not required_probes.issubset(set(slot.active_probes)):
            return False
        if slot.available_tools < query.required_tools:
            return False
    return True


def _window_meets_time_constraints(
    window: WorkWindowCandidate,
    query: SlotSearchQuery,
    mode: BoundaryMode,
) -> bool:
    """Apply duration, full-window containment, and single-sided earliest/latest bounds."""
    if query.required_duration_min > 0 and window.usable_minutes < int(query.required_duration_min):
        return False

    # Legacy full containment: the usable window must fully cover [window_start, window_end).
    if query.window_start_min is not None and query.window_end_min is not None:
        if window.start_min > query.window_start_min or window.end_min < query.window_end_min:
            return False

    if query.earliest_start_min is not None:
        if mode is BoundaryMode.CONTAIN:
            if window.start_min < int(query.earliest_start_min):
                return False
        elif window.end_min <= int(query.earliest_start_min):
            return False

    if query.latest_finish_min is not None:
        if mode is BoundaryMode.CONTAIN:
            if window.end_min > int(query.latest_finish_min):
                return False
        elif window.start_min >= int(query.latest_finish_min):
            return False

    return True


def build_work_windows(
    slots: Iterable[NormalizedSlotRecord],
    query: SlotSearchQuery,
    policy: ChangeoverPolicy | None = None,
) -> list[WorkWindowCandidate]:
    """Produce every dispatchable single-shift and chained-shift usable window for a query."""
    active_policy = policy or ChangeoverPolicy()
    try:
        mode = BoundaryMode(query.boundary_mode)
    except ValueError as exc:
        raise ValueError(
            f"boundary_mode must be one of {[m.value for m in BoundaryMode]}, got {query.boundary_mode!r}"
        ) from exc

    by_machine: dict[str, list[NormalizedSlotRecord]] = defaultdict(list)
    for slot in slots:
        by_machine[slot.machine_id].append(slot)

    windows: list[WorkWindowCandidate] = []
    for machine_id in sorted(by_machine):
        timeline = sorted(by_machine[machine_id], key=lambda s: (s.start_min, s.end_min, s.slot_id))

        # Split the per-machine timeline into maximal runs of back-to-back shifts.
        chains: list[list[NormalizedSlotRecord]] = []
        current: list[NormalizedSlotRecord] = []
        for slot in timeline:
            if current and current[-1].end_min != slot.start_min:
                chains.append(current)
                current = []
            current.append(slot)
        if current:
            chains.append(current)

        for chain in chains:
            max_extension = len(chain) if query.allow_shift_chaining else 1
            for start_idx in range(len(chain)):
                for end_idx in range(start_idx, min(len(chain), start_idx + max_extension)):
                    spanned = chain[start_idx : end_idx + 1]
                    if not _chain_keeps_tooling(spanned, query):
                        continue
                    window = _build_chain_window(
                        chain,
                        start_idx,
                        end_idx,
                        active_policy,
                        bool(query.apply_changeover_prep),
                    )
                    if not _window_meets_time_constraints(window, query, mode):
                        continue
                    windows.append(window)

    return windows
