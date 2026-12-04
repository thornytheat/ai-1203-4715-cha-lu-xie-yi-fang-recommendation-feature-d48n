# 数据契约与配置规范

## 1. 配置文件说明

### `configs/policy_rules.json`

- `policy_bundle_version`: 企业差标规则包版本号（写入每条审计台账）。
- `price_quantization`: 货币最小量化刻度，固定为 `"0.01"`。
- `default_tax_rate` / `default_service_fee_rate`: 默认税费率与服务费率（以字符串表达供 `Decimal` 精确解析）。
- `city_tier_caps`: 未命中显式时间窗时的城市等级 × 职级兜底每晚房费上限。
- `policy_windows`: 含 `rule_id`、`version`、`city_tier`、`employee_grade`、`max_nightly_cap`、`breakfast_allowance`、`max_commute_km`、`require_free_cancel`、`effective_from`、`effective_to`、`interval_bounds` 的规则集合。

### `configs/feature_codec_registry.json`

- `codec_code_version`: 编码器逻辑版本号，变更时会触发缓存键旋转。
- `v1_to_v2_column_map`: `v1` 历史列名到 `v2` 标准列名的映射字典。
- `vocabularies`: `breakfast_tier`、`refund_policy_code`、`chain_group_code` 离散词表索引。
- `continuous_scalers`: `contract_rate_cny`、`commute_distance_km`、`historical_fulfillment_rate` 的分箱边界、均值、标准差与有效值域。
- `calibration`: 温度缩放初值 `temperature`、马氏距离阈值 `ood_mahalanobis_threshold`、能量阈值 `ood_energy_threshold` 及放行门槛 `min_confidence_to_pass`。
- `fusion_ranking`: RRF 常数 `rrf_k`、四路权重 `channel_weights`、IPS 衰减系数 `ips_position_decay` 与最小倾向截断 `ips_clip_min`。
- `fallback_priors`: 经验贝叶斯平滑强度 `smoothing_strength`、全局先验值与 `lookback_days` 历史时间窗长度。

## 2. `v1 -> v2` 特征 Schema 演进映射

| v1 遗留字段 | v2 标准字段 | 类型放宽兼容规则 |
|---|---|---|
| `corp_price` | `contract_rate_cny` | 支持 `Decimal`、数值、带 `¥`/`CNY`/千分位逗号的字符串，统一量化至 `0.01` |
| `bfast_flag` | `breakfast_tier` | 支持 `bool`、`int (0..3)`、中文别名（`无早`/`单早`/`双早`/`行政早`）及标准枚举 |
| `cancel_rule` | `refund_policy_code` | 支持数字编码 `0..3`、`strict`/`free_18h`/`flexible` 等历史别名映射 |
| `dist_km` | `commute_distance_km` | 支持数字及字符串小数转换 |
| `star_lvl` | `property_star_rating` | 支持整数、浮点数及 `三星`/`准四`/`四星`/`五星` 文本归一 |
| `brand_grp` | `chain_group_code` | 统一小写品牌集团编码 |
| `biz_zone` | `district_code` | 商圈代码映射 |
| `invoice_ok` | `vat_invoice_supported` | 支持 `bool`、`0/1`、`yes/no/ok` 布尔归一化 |
| `hist_fulfill` | `historical_fulfillment_rate` | 支持空值（触发冷启回退）、小数或百分号字符串（如 `"96%"`） |
| `corp_score_raw` | `base_compliance_logit` | 支持空值（触发冷启回退）、数值或字符串 |

## 3. SQLite WAL 持久化表结构

- `hotel_feature_vault.sqlite3`（WAL 模式）：
  - `hotel_feature_snapshots`: 主键 `(hotel_id, room_plan_id)`，保存规范化 `v2` 特征及 `evolution_json` 迁移视图。
  - `historical_stay_events`: 主键 `event_id`，按 `(city_code, event_timestamp)` 建索引供点时窗检索。
- `booking_feature_audit.sqlite3`（WAL 模式）：
  - `booking_audit_ledger`: 主键 `audit_id`，索引 `(request_id, recorded_at)` 与 `feature_config_hash`，记录规则版本、编码哈希、降级计数、OOD 计数及规范化载荷 `payload_sha256`。

## 4. 约定状态码语义

- `evaluation_status`: `ok` / `empty_candidates` / `no_compliant_candidates`
- `ranking_status`: `ok` / `empty_eligible_pool`
- `resolution_status`: `matched` / `conflict_detected_strict_cap_applied` / `fallback_tier_cap`
- `OfflineMetricReport.status`: `ok` / `empty_input` / `no_positive_samples`
