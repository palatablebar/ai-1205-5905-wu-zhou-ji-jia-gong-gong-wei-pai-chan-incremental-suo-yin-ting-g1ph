"""Unit tests for prep-deducted work windows, adjacent-shift chaining, and bound handling."""

from __future__ import annotations

import unittest

from cnc_spindle_index.axis_spec_inverted import AxisSpecInvertedService
from cnc_spindle_index.fixture_bitmap_seg import FixtureBitmapSegService
from cnc_spindle_index.machining_slot_query import (
    BoundaryMode,
    ChangeoverPolicy,
    MachiningSlotQueryService,
    SlotSearchQuery,
)
from cnc_spindle_index.mill_slot_stream import NormalizedSlotRecord


def _slot(
    slot_id: str,
    machine_id: str,
    start_min: int,
    end_min: int,
    *,
    tools: int = 80,
    load_pct: float = 30.0,
    fixtures: tuple[str, ...] = ("ZERO_POINT_96",),
    probes: tuple[str, ...] = ("PROBE_OMP60",),
    x: float = 800.0,
    rpm: int = 20000,
    repeat_um: float = 2.5,
) -> NormalizedSlotRecord:
    return NormalizedSlotRecord(
        slot_id=slot_id,
        machine_id=machine_id,
        start_min=start_min,
        end_min=end_min,
        available_tools=tools,
        spindle_load_pct=load_pct,
        thermal_offset_um=1.0,
        active_fixtures=fixtures,
        active_probes=probes,
        x_travel_mm=x,
        y_travel_mm=600.0,
        z_travel_mm=500.0,
        a_tilt_deg=120.0,
        c_rotary_deg=360.0,
        max_rpm=rpm,
        repeat_pos_um=repeat_um,
        tool_capacity=120,
        recorded_at="2026-12-05T00:00:00Z",
    )


class TestWorkWindowPreparationAndChaining(unittest.TestCase):
    """Prep is deducted before usable minutes; same-machine adjacent shifts may chain."""

    def setUp(self) -> None:
        self.policy = ChangeoverPolicy(
            pallet_quick_change_min=10,
            manual_swap_min=30,
            pallet_fixture_keys=("PALLET_EROWA_148", "ZERO_POINT_96", "SCHUNK_VERO_S"),
        )
        self.axis = AxisSpecInvertedService()
        self.bitmap = FixtureBitmapSegService()
        # Two adjacent shifts on WC-A with a manual fixture handover at minute 480, plus a
        # pallet quick-change handover on WC-B, and an isolated single-shift machine WC-C.
        self.slots = [
            _slot("A-SHIFT-1", "WC-A", 0, 480, fixtures=("ZERO_POINT_96",)),
            _slot("A-SHIFT-2", "WC-A", 480, 960, fixtures=("TRUNNION_ROTARY_250",)),
            _slot("B-SHIFT-1", "WC-B", 0, 480, fixtures=("PALLET_EROWA_148",)),
            _slot("B-SHIFT-2", "WC-B", 480, 960, fixtures=("PALLET_EROWA_148",)),
            _slot("C-SHIFT-1", "WC-C", 0, 480, fixtures=("ZERO_POINT_96",)),
        ]
        self.axis.rebuild_segment(self.slots, "EPOCH-0001", 1, "hash-prep-1")
        self.bitmap.rebuild_from_slots(self.slots)
        self.query_svc = MachiningSlotQueryService(
            self.axis, self.bitmap, changeover_policy=self.policy
        )
        self.query_svc.refresh_epoch_binding("EPOCH-0001", 1, "hash-prep-1")

    def _hit_by_anchor(self, response, anchor: str, span_shift_count: int = 1):
        hits = [
            h
            for h in response.hits
            if h.slot_id == anchor and h.span_shift_count == span_shift_count
        ]
        self.assertEqual(len(hits), 1, f"expected exactly one window anchored at {anchor}")
        return hits[0]

    def test_adjacent_shift_prep_deducted_before_usable_minutes(self) -> None:
        """Second shift loses manual/pallet prep minutes; first shift keeps its full booked span."""
        res = self.query_svc.search_single(
            SlotSearchQuery(query_id="Q-PREP", top_k=20, fusion_mode="rrf")
        )
        self.assertIsNone(res.degraded_reason)

        first_a = self._hit_by_anchor(res, "A-SHIFT-1")
        second_a = self._hit_by_anchor(res, "A-SHIFT-2")
        first_b = self._hit_by_anchor(res, "B-SHIFT-1")
        second_b = self._hit_by_anchor(res, "B-SHIFT-2")

        # First shifts have no predecessor shift, so no changeover prep is owed.
        self.assertEqual(first_a.prep_minutes, 0)
        self.assertEqual(first_a.usable_minutes, 480)
        self.assertEqual(first_a.usable_start_min, 0)
        self.assertEqual(first_b.prep_minutes, 0)

        # Manual swap on WC-A: 30 minutes are reserved before usable time is computed.
        self.assertEqual(second_a.prep_minutes, 30)
        self.assertEqual(second_a.usable_start_min, 510)
        self.assertEqual(second_a.usable_end_min, 960)
        self.assertEqual(second_a.usable_minutes, 450)
        self.assertIn("MANUAL_SWAP", second_a.changeover_modes)

        # Pallet quick-change on WC-B: only the 10-minute quick-change reserve is deducted.
        self.assertEqual(second_b.prep_minutes, 10)
        self.assertEqual(second_b.usable_minutes, 470)
        self.assertEqual(second_b.usable_start_min, 490)
        self.assertIn("PALLET_QUICK_CHANGE", second_b.changeover_modes)

        # Raw booked boundaries remain visible alongside the usable window.
        self.assertEqual((second_a.start_min, second_a.end_min), (480, 960))

    def test_prep_toggle_restores_full_booked_minutes(self) -> None:
        """apply_changeover_prep=False evaluates the raw shift span without any reserve."""
        res = self.query_svc.search_single(
            SlotSearchQuery(query_id="Q-NO-PREP", top_k=20, apply_changeover_prep=False)
        )
        second_a = self._hit_by_anchor(res, "A-SHIFT-2")
        self.assertEqual(second_a.prep_minutes, 0)
        self.assertEqual(second_a.usable_minutes, 480)
        self.assertEqual(second_a.usable_start_min, 480)

    def test_duration_filter_uses_prep_adjusted_minutes(self) -> None:
        """A 470-minute workorder fits the pallet second shift (470) but not the manual one (450)."""
        res = self.query_svc.search_single(
            SlotSearchQuery(query_id="Q-DUR", top_k=20, required_duration_min=470)
        )
        anchors = {h.slot_id for h in res.hits}
        self.assertIn("B-SHIFT-2", anchors)  # 480 - 10 = 470 usable
        self.assertNotIn("A-SHIFT-2", anchors)  # 480 - 30 = 450 usable
        self.assertIn("A-SHIFT-1", anchors)  # 480 usable, no predecessor

    def test_earliest_start_bound_is_honored_contain_mode(self) -> None:
        """Single-sided earliest-start bound participates in retrieval (contain semantics)."""
        res = self.query_svc.search_single(
            SlotSearchQuery(
                query_id="Q-EARLIEST",
                top_k=20,
                earliest_start_min=500,
                boundary_mode=BoundaryMode.CONTAIN.value,
            )
        )
        anchors = {h.slot_id for h in res.hits}
        # WC-A second shift becomes usable at 510 >= 500; WC-B second shift at 490 < 500 is out.
        self.assertIn("A-SHIFT-2", anchors)
        self.assertNotIn("B-SHIFT-2", anchors)
        self.assertNotIn("A-SHIFT-1", anchors)

    def test_latest_finish_bound_is_honored(self) -> None:
        """Single-sided latest-finish bound participates in retrieval."""
        res = self.query_svc.search_single(
            SlotSearchQuery(
                query_id="Q-LATEST",
                top_k=20,
                latest_finish_min=520,
            )
        )
        anchors = {h.slot_id for h in res.hits}
        # First shifts finish at 480; every second shift finishes at 960 and is excluded.
        self.assertEqual(anchors, {"A-SHIFT-1", "B-SHIFT-1", "C-SHIFT-1"})

    def test_intersect_boundary_keeps_overlapping_windows(self) -> None:
        """intersect mode keeps any window sharing time with the bounded horizon."""
        res = self.query_svc.search_single(
            SlotSearchQuery(
                query_id="Q-INTERSECT",
                top_k=20,
                earliest_start_min=500,
                boundary_mode=BoundaryMode.INTERSECT.value,
            )
        )
        # Restrict to single-shift windows so the long chained runs do not dominate the anchors.
        single = {h.slot_id for h in res.hits if h.span_shift_count == 1}
        # WC-B second shift [490, 960) overlaps minute 500 even though it starts earlier.
        self.assertIn("B-SHIFT-2", single)
        self.assertIn("A-SHIFT-2", single)
        # A first shift ending at 480 cannot intersect a horizon beginning at 500.
        self.assertNotIn("A-SHIFT-1", single)

    def test_long_workorder_chains_adjacent_same_machine_shifts(self) -> None:
        """A long workorder may consume adjacent shifts on one machine as a single usable run."""
        res = self.query_svc.search_single(
            SlotSearchQuery(query_id="Q-CHAIN", top_k=20, required_duration_min=800)
        )
        chained = [h for h in res.hits if h.span_shift_count == 2]
        self.assertEqual(len(chained), 2)
        by_machine = {h.machine_id: h for h in chained}

        chain_a = by_machine["WC-A"]
        self.assertEqual(list(chain_a.slot_ids), ["A-SHIFT-1", "A-SHIFT-2"])
        # 960 raw minutes minus the 30-minute manual swap between the two shifts.
        self.assertEqual(chain_a.prep_minutes, 30)
        self.assertEqual(chain_a.usable_minutes, 930)
        self.assertEqual(chain_a.usable_start_min, 0)
        self.assertEqual(chain_a.usable_end_min, 960)

        chain_b = by_machine["WC-B"]
        # 960 raw minutes minus the 10-minute pallet quick-change.
        self.assertEqual(chain_b.prep_minutes, 10)
        self.assertEqual(chain_b.usable_minutes, 950)

        # No chain can exceed the actual contiguous span.
        self.assertTrue(all(h.usable_minutes >= 800 for h in chained))

    def test_chaining_disallowed_only_returns_single_shift_windows(self) -> None:
        res = self.query_svc.search_single(
            SlotSearchQuery(
                query_id="Q-NO-CHAIN",
                top_k=20,
                required_duration_min=800,
                allow_shift_chaining=False,
            )
        )
        self.assertEqual(res.total_candidates, 0)
        self.assertEqual(res.hits, ())
        self.assertEqual(res.degraded_reason, "NO_MATCHING_SLOTS")

    def test_chain_requires_tooling_on_every_spanned_shift(self) -> None:
        """A chained run is rejected when a middle shift loses a required fixture."""
        res = self.query_svc.search_single(
            SlotSearchQuery(
                query_id="Q-CHAIN-FIX",
                top_k=20,
                required_fixtures=("ZERO_POINT_96",),
                required_duration_min=800,
            )
        )
        # WC-A's second shift drops ZERO_POINT_96 and WC-B never carried it: no chain qualifies.
        self.assertEqual(res.degraded_reason, "NO_MATCHING_SLOTS")

        # Without the long-duration demand, the tooling-valid single WC-A first shift still hits.
        relaxed = self.query_svc.search_single(
            SlotSearchQuery(
                query_id="Q-CHAIN-FIX-SOLO",
                top_k=20,
                required_fixtures=("ZERO_POINT_96",),
            )
        )
        single_anchors = {h.slot_id for h in relaxed.hits if h.span_shift_count == 1}
        self.assertIn("A-SHIFT-1", single_anchors)
        self.assertNotIn("A-SHIFT-2", single_anchors)

    def test_non_adjacent_shifts_are_not_chained(self) -> None:
        """A gap between same-machine shifts breaks chaining even when combined time would fit."""
        slots = [
            _slot("G-1", "WC-GAP", 0, 480),
            _slot("G-2", "WC-GAP", 600, 1080),
        ]
        axis = AxisSpecInvertedService()
        bitmap = FixtureBitmapSegService()
        axis.rebuild_segment(slots, "E-GAP", 1, "hash-gap")
        bitmap.rebuild_from_slots(slots)
        svc = MachiningSlotQueryService(axis, bitmap, changeover_policy=self.policy)
        svc.refresh_epoch_binding("E-GAP", 1, "hash-gap")

        res = svc.search_single(
            SlotSearchQuery(query_id="Q-GAP", top_k=20, required_duration_min=800)
        )
        # Each isolated shift offers at most 480 minutes; no chain bridges the 120-minute gap.
        self.assertEqual(res.degraded_reason, "NO_MATCHING_SLOTS")

    def test_index_refresh_invalidates_cached_candidate_ordering(self) -> None:
        """After the schedule index is rebuilt under a new config_hash, old cached rankings lapse."""
        query = SlotSearchQuery(query_id="Q-CACHE-PREP", top_k=20)
        first = self.query_svc.search_single(query)
        self.assertEqual(first.config_hash, "hash-prep-1")
        self.assertIn("A-SHIFT-2", {h.slot_id for h in first.hits})

        # Rebuild without the second WC-A shift: index update must invalidate cached responses.
        reduced = [s for s in self.slots if s.slot_id != "A-SHIFT-2"]
        self.bitmap.rebuild_from_slots(reduced)
        self.axis.refresh_epoch_binding("EPOCH-0002", 2, "hash-prep-2", reduced)
        self.query_svc.refresh_epoch_binding("EPOCH-0002", 2, "hash-prep-2")

        second = self.query_svc.search_single(query)
        self.assertEqual(second.config_hash, "hash-prep-2")
        self.assertNotIn("A-SHIFT-2", {h.slot_id for h in second.hits})
        self.assertNotIn(
            "A-SHIFT-1",
            {h.slot_id for h in second.hits if h.span_shift_count == 2},
        )


if __name__ == "__main__":
    unittest.main()
