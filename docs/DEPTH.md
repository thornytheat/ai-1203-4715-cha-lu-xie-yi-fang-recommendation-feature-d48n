# 深度设计登记：差旅协议房推荐特征引擎

- 领域 / 标准子方向：`AI/ML - 搜索与推荐`
- 核心环节：线上特征版本兼容与兜底
- 业务角色：企业差旅采购系统策略员
- 运行时基线：Python 3.11 纯标准库（零第三方依赖），SQLite WAL 持久化，容器端口映射 `18334:8000`

## 功能模块

| 编号 | 模块名称 | 职责摘要 | 核心文件 | 对应测试 |
|---|---|---|---|---|
| M1 | 差旅差标解析器 (`travel_policy_codec`) | 员工订房上下文解析、`Decimal` 精确费用累加与量化、差标生效区间开闭边界重叠检测 | `src/hotel_corporate_features/travel_policy_codec/contracts.py`、`src/hotel_corporate_features/travel_policy_codec/service.py` | `tests/test_travel_policy_codec.py` |
| M2 | 多版本酒店特征库 (`hotel_feature_vault`) | 酒店房型在线特征与历史履约事件 SQLite WAL 存储、`v1 -> v2` 列改名映射与类型放宽迁移视图 | `src/hotel_corporate_features/hotel_feature_vault/contracts.py`、`src/hotel_corporate_features/hotel_feature_vault/service.py` | `tests/test_hotel_feature_vault.py` |
| M3 | 特征编码兼容层 (`encoder_compat_layer`) | `v1/v2` 词表编码与连续分箱缩放、转换阶段 DAG 拓扑环检测、基于代码版本与配置哈希的缓存自动失效 | `src/hotel_corporate_features/encoder_compat_layer/contracts.py`、`src/hotel_corporate_features/encoder_compat_layer/service.py` | `tests/test_encoder_compat_layer.py` |
| M4 | 冷启协议房回退 (`cold_property_fallback`) | 新签约与缺失特征酒店的商圈/品牌/星级层级先验平滑回退，严格按 `as_of` 时间戳截断历史窗防未来穿越 | `src/hotel_corporate_features/cold_property_fallback/contracts.py`、`src/hotel_corporate_features/cold_property_fallback/service.py` | `tests/test_cold_property_fallback.py` |
| M5 | 合规精排与校准评估 (`compliance_score_eval`) | 差标规则核验、温度缩放置信度校准降低 ECE、马氏距离与能量门限 OOD 拒识、空候选/全负桶零除安全返回 | `src/hotel_corporate_features/compliance_score_eval/contracts.py`、`src/hotel_corporate_features/compliance_score_eval/service.py` | `tests/test_compliance_score_eval.py` |
| M6 | 协议房多路融合排序 (`room_bundle_ranker`) | 协议价余量/含早/退改/通勤四路异构分数分位数校准 + RRF 秩融合，结合 IPS 逆倾向加权纠偏曝光位置偏置 | `src/hotel_corporate_features/room_bundle_ranker/contracts.py`、`src/hotel_corporate_features/room_bundle_ranker/service.py` | `tests/test_room_bundle_ranker.py` |
| M7 | 订房特征审计台账 (`booking_feature_audit`) | 绑定差标规则版本、特征编码哈希与排序回执 SHA-256 的 SQLite WAL 审计记录，支持完整性校验与原子 JSON 快照导出 | `src/hotel_corporate_features/booking_feature_audit/contracts.py`、`src/hotel_corporate_features/booking_feature_audit/service.py` | `tests/test_booking_feature_audit.py` |
| M8 | 参会团补房换房与房量占用 (`team_room_rebalance`) | 逐人差标合规、最小费用最大流集中决定保留/换房/补房、撤房版本指纹守卫、`BEGIN IMMEDIATE` 并发串行化与幂等占房 | `src/hotel_corporate_features/team_room_rebalance/contracts.py`、`src/hotel_corporate_features/team_room_rebalance/planner.py`、`src/hotel_corporate_features/team_room_rebalance/ledger.py`、`src/hotel_corporate_features/team_room_rebalance/service.py` | `tests/test_team_room_rebalance.py` |

## 模块依赖 DAG

- `M1 (travel_policy_codec)` 与 `M2 (hotel_feature_vault)` 为零跨模块依赖基础层。
- `M3 (encoder_compat_layer)` -> 仅导入 `M2` 公开门面。
- `M4 (cold_property_fallback)` -> 仅导入 `M2`、`M3` 公开门面。
- `M5 (compliance_score_eval)` -> 仅导入 `M1`、`M4` 公开门面。
- `M6 (room_bundle_ranker)` -> 仅导入 `M1`、`M5` 公开门面。
- `M7 (booking_feature_audit)` -> 仅导入 `M1`、`M3`、`M4`、`M5`、`M6` 公开门面。
- `M8 (team_room_rebalance)` -> 仅导入 `M1 (travel_policy_codec)` 的时间戳/Decimal 工具；纯规划器 `planner.py` 零外部模块依赖，`ledger.py` 自持 SQLite WAL 台账，与 M2/M7 物理分库。
- 顶层编排 `pipeline.py` 串联 M1..M8，无循环依赖且不穿透子包私有实现。

## 深度陷阱落地矩阵（8 条 TRAP）

| 编号 | 陷阱名称 | 落地机制与防线说明 | 处理位置 | 对应测试文件 |
|---|---|---|---|---|
| TRAP-10 | 浮点累加误差 | 多晚含税房费与批量差旅报销总额全程采用 Decimal 并按 0.01 最小刻度量化，消除二进制浮点累加偏差 | `src/hotel_corporate_features/travel_policy_codec/service.py` | `tests/test_travel_policy_codec.py` |
| TRAP-17 | schema 演进（列改名、类型放宽） | 旧版 v1 列名（corp_price/bfast_flag/cancel_rule/star_lvl 等）映射至 v2 契约并兼容多类型放宽归一，持久化迁移视图 | `src/hotel_corporate_features/hotel_feature_vault/service.py` | `tests/test_hotel_feature_vault.py` |
| TRAP-25 | 版本生效时间重叠 | 显式声明 [)/[]/()/(] 开闭区间语义，检测同城市等级与职级下的区间重叠冲突并启用严格上限确定性兜底 | `src/hotel_corporate_features/travel_policy_codec/service.py` | `tests/test_travel_policy_codec.py` |
| TRAP-42 | 未来时间特征穿越（Data Leakage） | 冷启先验聚合严格按 window_start <= event_timestamp < as_of_timestamp 截断历史窗，屏蔽并记录未来观测样本 | `src/hotel_corporate_features/cold_property_fallback/service.py` | `tests/test_cold_property_fallback.py` |
| TRAP-43 | 空正样本下指标假高与 0/0 崩溃 | 空候选池、全超标零合规与全负样本离线指标显式返回约定状态码（empty_candidates/no_compliant_candidates/no_positive_samples） | `src/hotel_corporate_features/compliance_score_eval/service.py` | `tests/test_compliance_score_eval.py` |
| TRAP-44 | 未校准置信度盲目放行与 OOD 高置信误判 | 温度缩放拟合降低 ECE，联合标准化马氏距离与能量门限拦截分布外离群样本并压低放行置信度 | `src/hotel_corporate_features/compliance_score_eval/service.py` | `tests/test_compliance_score_eval.py` |
| TRAP-50 | 多路异构分数直接相加与曝光位置偏置 | 四路异构分数执行分位数校准 + RRF 秩融合保障正比例缩放不变性，并引入质量门控 IPS 逆倾向加权纠偏低曝光房源 | `src/hotel_corporate_features/room_bundle_ranker/service.py` | `tests/test_room_bundle_ranker.py` |
| TRAP-54 | 计算图环依赖与配置变更后陈旧复用 | Kahn 拓扑排序检测特征转换阶段环依赖，缓存键绑定代码版本、配置哈希与上游输入摘要实现配置变更自动失效重算 | `src/hotel_corporate_features/encoder_compat_layer/service.py` | `tests/test_encoder_compat_layer.py` |
| TRAP-60 | 团队补房误套统一差标、强推超标房 | 合规判定对每位成员独立套用其 `max_nightly_cap`/通勤/退改/专票约束（含税有效费率），最小费用最大流只在合规边内匹配，无法满足时结构化返回 `unassigned` 而非降标强配 | `src/hotel_corporate_features/team_room_rebalance/planner.py` | `tests/test_team_room_rebalance.py` |
| TRAP-61 | 晚到撤房后陈旧房单仍可确认 | 房单绑定库存版本+余量+撤房序列的 SHA-256 指纹；确认事务内重算实时指纹，不一致即抛 `StaleTeamRoomPlanError`（409），撤掉的房不可再占 | `src/hotel_corporate_features/team_room_rebalance/ledger.py` | `tests/test_team_room_rebalance.py` |
| TRAP-62 | 并发抢房超卖与重试重复占房 | 确认走 `BEGIN IMMEDIATE` 写事务串行化并发团，按他团已占余量实时核库，最后一间仅一团成功；幂等键唯一约束使同键重试回放原确认、不产生新 hold | `src/hotel_corporate_features/team_room_rebalance/ledger.py` | `tests/test_team_room_rebalance.py`、`tests/test_e2e_workflow.py` |
