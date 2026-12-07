# 数据字典与核心表结构 (`DATA-DICTIONARY.md`)

## 1. 领域实体字段

### WorkcenterProfile（五轴机床静态档案）

| 字段 | 类型 | 约束/单位 | 说明 |
|---|---|---|---|
| `machine_id` | `str` | 非空主键 | 机床唯一编号（如 `WC-5X-DMU50-01`） |
| `x_travel_mm` / `y_travel_mm` / `z_travel_mm` | `float` | `> 0` (mm) | 三直线轴有效加工行程 |
| `a_tilt_deg` / `c_rotary_deg` | `float` | `> 0` (deg) | 摇篮/摆头旋转轴行程 |
| `max_rpm` | `int` | `> 0` (RPM) | 主轴最高额定转速 |
| `repeat_pos_um` | `float` | `> 0` (um) | 重复定位精度 |
| `tool_capacity` | `int` | `> 0` | 刀库总刀位数 |
| `fixtures` / `probes` | `tuple[str, ...]` | 规范化集合 | 零点快换夹具与测头配置 |

### SlotDeltaEvent（排产增量事件）

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `event_id` | `str` | 非空去重键 | 增量事件流水号 |
| `op` | `DeltaOp` | `UPSERT_SLOT` / `CANCEL_SLOT` / `LOCK_SPINDLE` | 增量操作类型 |
| `slot_id` | `str` | 槽位唯一标识 | 排产工位槽 ID |
| `start_min` / `end_min` | `int` | `0 <= start_min < end_min` | 半开排班时间窗 `[start, end)`（分钟） |
| `available_tools` | `int` | `0 <= available_tools <= tool_capacity` | 当前可用刀具槽位数 |
| `spindle_load_pct` | `float` | `0.0 <= load <= 100.0` | 主轴负载百分比 |
| `thermal_offset_um` | `float` | `>= 0.0` (um) | 主轴热漂移补偿值 |
| `recorded_at` | `str` | UTC ISO-8601 | 采样时间 |

## 2. SQLite WAL 持久化表

- `cnc_epoch_meta`：单行活跃世代指针（`id=1`, `revision`, `active_epoch_id`, `active_config_hash`, `updated_at`）。
- `cnc_epoch_snapshots`：世代历史快照表（`epoch_id`, `revision`, `config_hash`, `parent_epoch_id`, `status`, `snapshot_json`, `created_at`）。
- `cnc_quarantined_spindles`：主轴停机隔离单表（`ticket_id`, `machine_id`, `fault_code`, `severity`, `target_epoch_id`, `quarantined_at`, `active`）。
- `cnc_receipts`：链式凭证表（`receipt_id`, `event_type`, `epoch_id`, `revision`, `config_hash`, `prev_receipt_hash`, `receipt_hash`, `payload_json`, `created_at`）。

## 3. 检索侧工时与换型契约（`machining_slot_query`）

### SlotSearchQuery 扩展字段

| 字段 | 类型 | 约束/默认 | 说明 |
|---|---|---|---|
| `required_duration_min` | `int` | `>= 0`，默认 `0` | 工单所需加工分钟数，按扣减准备后的 `usable_minutes` 判定 |
| `earliest_start_min` | `int \| None` | 默认 `None` | 单边最早开工界（分钟） |
| `latest_finish_min` | `int \| None` | 默认 `None` | 单边最晚完工界（分钟） |
| `boundary_mode` | `str` | `contain`（默认）/ `intersect` | 单边界语义：整段含入或时段相交 |
| `allow_shift_chaining` | `bool` | 默认 `true` | 是否允许长工单连用同机相邻班 |
| `apply_changeover_prep` | `bool` | 默认 `true` | 是否在算可用工时前扣减换型准备时间 |

### ChangeoverPolicy（换型准备策略，`cnc_defaults.json -> changeover`）

| 字段 | 默认值 | 说明 |
|---|---|---|
| `pallet_quick_change_min` | `15` | 相邻两班均携带托盘快换夹具（`PALLET_EROWA_148`/`ZERO_POINT_96`/`SCHUNK_VERO_S`）时扣减的托盘快换分钟 |
| `manual_swap_min` | `45` | 其他夹具交接情形扣减的人工换装分钟 |
| `pallet_fixture_keys` | 见配置 | 识别托盘快换能力的夹具键集合 |

### WorkWindowCandidate / RankedSlotHit 工时字段

| 字段 | 说明 |
|---|---|
| `start_min` / `end_min` | 原始半开排班窗（ booked 边界） |
| `usable_start_min` / `usable_end_min` | 扣减准备后的可用半开工时窗；首班 `usable_start = start` |
| `usable_minutes` | 可用工时 = 原始时长 − 累计准备分钟 |
| `prep_minutes` | 该窗累计扣减的换型准备分钟 |
| `changeover_modes` | 各交接点类型：`SHIFT_START` / `PALLET_QUICK_CHANGE` / `MANUAL_SWAP` / `CONTIGUOUS_SHIFT` |
| `slot_ids` / `span_shift_count` | 连用窗覆盖的工位槽 ID 与班次数；单班窗 `span_shift_count = 1` |
