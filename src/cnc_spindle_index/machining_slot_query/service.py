"""Service facade for M6 machining slot retrieval with batch invariance and epoch hash guard."""

from __future__ import annotations

from typing import Iterable, Sequence

from cnc_spindle_index.axis_spec_inverted.contracts import AxisFilterSpec, StaleEpochHashError
from cnc_spindle_index.axis_spec_inverted.service import AxisSpecInvertedService
from cnc_spindle_index.fixture_bitmap_seg.contracts import FixtureBitmapQuery
from cnc_spindle_index.fixture_bitmap_seg.service import FixtureBitmapSegService
from cnc_spindle_index.machining_slot_query.contracts import (
    ChangeoverPolicy,
    SlotSearchQuery,
    SlotSearchResponse,
    WelfordSummary,
)
from cnc_spindle_index.machining_slot_query.slot_retriever import (
    fuse_work_windows,
    welford_online_stats,
    zscore_normalize,
)
from cnc_spindle_index.machining_slot_query.work_window import build_work_windows


class MachiningSlotQueryService:
    """Executes single and batch slot retrieval bound to the active shop epoch hash."""

    def __init__(
        self,
        axis_service: AxisSpecInvertedService,
        bitmap_service: FixtureBitmapSegService,
        rrf_k: int = 60,
        zero_var_eps: float = 1e-12,
        channel_weights: dict[str, float] | None = None,
        changeover_policy: ChangeoverPolicy | None = None,
    ) -> None:
        self._axis_service = axis_service
        self._bitmap_service = bitmap_service
        self.rrf_k = int(rrf_k)
        self.zero_var_eps = float(zero_var_eps)
        self.channel_weights = dict(channel_weights) if channel_weights else None
        self.changeover_policy = changeover_policy or ChangeoverPolicy()
        self._active_epoch_id = axis_service.active_epoch_id
        self._active_revision = axis_service.active_revision
        self._active_config_hash = axis_service.active_config_hash
        self._query_cache: dict[tuple[object, ...], SlotSearchResponse] = {}

    @property
    def active_epoch_id(self) -> str:
        return self._active_epoch_id

    @property
    def active_revision(self) -> int:
        return self._active_revision

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    def refresh_epoch_binding(self, epoch_id: str, revision: int, config_hash: str) -> None:
        """Synchronize bound epoch hash and invalidate cached query responses."""
        self._active_epoch_id = epoch_id
        self._active_revision = revision
        self._active_config_hash = config_hash
        # Rebuilding the schedule index changes candidate ordering: cached rankings are stale.
        self._query_cache.clear()

    def _cache_key(self, query: SlotSearchQuery) -> tuple[object, ...]:
        return (
            self._active_config_hash,
            query.required_x_mm,
            query.required_y_mm,
            query.required_z_mm,
            query.required_a_deg,
            query.required_rpm,
            query.max_repeat_um,
            query.required_tools,
            query.window_start_min,
            query.window_end_min,
            query.required_fixtures,
            query.required_probes,
            query.excluded_machines,
            query.top_k,
            query.fusion_mode,
            query.required_duration_min,
            query.earliest_start_min,
            query.latest_finish_min,
            query.boundary_mode,
            query.allow_shift_chaining,
            query.apply_changeover_prep,
        )

    def _matching_slots(self, query: SlotSearchQuery) -> list:
        """Axis-inverted kinematic/tool filtering plus fixture bitmap intersection."""
        axis_spec = AxisFilterSpec(
            required_x_mm=query.required_x_mm,
            required_y_mm=query.required_y_mm,
            required_z_mm=query.required_z_mm,
            required_a_deg=query.required_a_deg,
            required_rpm=query.required_rpm,
            max_repeat_um=query.max_repeat_um,
            required_tools=query.required_tools,
        )
        axis_matches = self._axis_service.filter_slots(axis_spec, expected_config_hash=self._active_config_hash)

        bitmap_query = FixtureBitmapQuery(
            required_fixtures=query.required_fixtures,
            required_probes=query.required_probes,
            excluded_machines=query.excluded_machines,
        )
        bitmap_ids = self._bitmap_service.filter_slot_ids(bitmap_query)
        return [slot for slot in axis_matches if slot.slot_id in bitmap_ids]

    def search_single(self, query: SlotSearchQuery) -> SlotSearchResponse:
        """Retrieve ranked work windows for a single workorder without side effects."""
        if query.expected_config_hash is not None and query.expected_config_hash != self._active_config_hash:
            raise StaleEpochHashError(
                expected_hash=query.expected_config_hash,
                active_hash=self._active_config_hash,
                component="machining_slot_query",
            )

        key = self._cache_key(query)
        cached = self._query_cache.get(key)
        if cached is not None:
            return SlotSearchResponse(
                query_id=query.query_id,
                epoch_id=cached.epoch_id,
                revision=cached.revision,
                config_hash=cached.config_hash,
                fusion_mode=cached.fusion_mode,
                total_candidates=cached.total_candidates,
                hits=cached.hits,
                degraded_reason=cached.degraded_reason,
            )

        matched_slots = self._matching_slots(query)

        # Time-bounded reasoning happens only after changeover prep is deducted: pull all
        # kinematically eligible shifts, build prep-adjusted windows, then apply time bounds.
        windows = build_work_windows(matched_slots, query, policy=self.changeover_policy)
        if not windows:
            response = SlotSearchResponse(
                query_id=query.query_id,
                epoch_id=self._active_epoch_id,
                revision=self._active_revision,
                config_hash=self._active_config_hash,
                fusion_mode=query.fusion_mode,
                total_candidates=0,
                hits=(),
                degraded_reason="NO_MATCHING_SLOTS",
            )
            self._query_cache[key] = response
            return response

        hits = fuse_work_windows(
            windows,
            query,
            weights=self.channel_weights,
            rrf_k=self.rrf_k,
            zero_var_eps=self.zero_var_eps,
        )
        response = SlotSearchResponse(
            query_id=query.query_id,
            epoch_id=self._active_epoch_id,
            revision=self._active_revision,
            config_hash=self._active_config_hash,
            fusion_mode=query.fusion_mode,
            total_candidates=len(windows),
            hits=tuple(hits),
            degraded_reason=None,
        )
        self._query_cache[key] = response
        return response

    def search_batch(self, queries: Iterable[SlotSearchQuery]) -> list[SlotSearchResponse]:
        """Execute batch retrieval with strict single-vs-batch inference invariance."""
        return [self.search_single(q) for q in queries]

    def compute_welford_summary(self, values: Sequence[float]) -> WelfordSummary:
        """Expose Welford online variance summary for numeric diagnostics."""
        return welford_online_stats(values)

    def normalize_zscores(self, values: Sequence[float]) -> list[float]:
        """Expose zero-variance-safe Z-Score normalization."""
        return zscore_normalize(values, zero_var_eps=self.zero_var_eps)
