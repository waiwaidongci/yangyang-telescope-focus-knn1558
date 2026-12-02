# 备用镜筒借原镜获批近邻预置——换算路径与处置依据回读

- 生成时间：2026-12-03T02:38:44+08:00
- 演示业务日：2026-12-02（时间均为 UTC+8，入账先后以账本序号为准）
- 规则门槛：零位段预留验算 MAE ≤ **24 步**；双路刻度差 ≤ **24 步**（与原镜放行门槛 `decision.RULE.threshold` 同源）
- 裁决引擎：`backend/src/domain/transfer.py`；场景包：`backend/src/domain/transfer_fixture.py`；规则测试：`backend/tests/test_transfer.py`（本次生成时实测 14 项全过）

## 1. 一句话结论

原镜批次 `field-scopes-focus-31.csv`（SHA-256 `f161924efed70cac…`）的距离加权近邻回归在默认 neighbors=5 下预留 MAE=**8.885** 步 ≤ 24，放行结论 `preset_field_scope_focus`，发布 30 条近邻预置，其中 **25 条原判 review 必须复扫（R1 照旧）**，**5 条常规预置**进入备用镜筒转借裁决。

主时间线 30 张单的裁决汇总：直借 **5** 张、中继转借 **0** 张、原判复扫 **25** 张、未开拍改实扫 **0** 张、已开拍照原单验收 **0** 张。工作单列出的冲突/借不到分支由 G2–G7 同引擎验算全部按口径触发（见第 6 节）。

> 审批边界：上述原镜结果等价于后台 `compute.process_one` 保存的 report；按 README 交接流程，仍需 reviewer 在 `PUT /api/runs/{id}/review` 写入 approve，下游才能从 `/api/runs/{id}/release` 取发布清单。本回读把该确定性发布作为“原镜获批预置”底账，转借引擎只消费已发布记录字段，不替代审批。

## 2. 换算路径（符号与公式）

成对实扫要求**同星、同测况**（镜筒温度/仰角/滤镜一致），因此对焦物理曲线项在差值中抵消：

```
成对差 d_j = focus_Y(j) - focus_X(j) = Δ_zero(X→Y) + ε_j
拟合零位差 Δ = mean(d_j, j∈fit)            # 常数零位的最小二乘解
预留验算 MAE = mean(|d_h - Δ|, h∈holdout)   # MAE > 24 步 → 该段弃用
直借换算：p_B = rint( p_A_focus + Δ(A→B) )
中继换算：p_B = rint( p_A_focus + Δ(A→C) + Δ(C→B) )   # 第三台 C 转借
双路核对：gap = |p_B_direct - p_B_relay|；gap > 24 → 冲突分流
```

整数步取整与原算法一致（`np.rint`，即 `algorithm.preset_step` 口径）。路径选择：有合格直连段时**直借优先**；直连段被闸门弃用或缺失时才走最短中继路径；每条中继边都必须各自通过 24 步预留 MAE 闸门。

## 3. 各镜筒对零位段验算结果（主时间线，实测计算值）

| 标定包 | 镜筒对 | 方向 | 入账 | 序号 | 拟合n | 预留n | Δ零位(步) | 预留MAE | 闸门结论 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| CAL-AB-01 | PAIR-AB | SCOPE-A→SCOPE-B | 07:55 | 1 | 24 | 8 | +121.170 | 2.570 | 合格 |
| CAL-AC-01 | PAIR-AC | SCOPE-A→SCOPE-C | 07:56 | 2 | 24 | 8 | +40.038 | 1.960 | 合格 |
| CAL-CB-01 | PAIR-CB | SCOPE-C→SCOPE-B | 07:57 | 3 | 24 | 8 | +88.233 | 2.615 | 合格 |
| CAL-AB-02 | PAIR-AB | SCOPE-A→SCOPE-B | 09:30 | 6 | 24 | 8 | +122.403 | 2.734 | 合格 |

路径闭合核对（数值由引擎按上表拟合段实时计算）：

- 初始账本截止序号 3（CAL-AB-01/AC-01/CB-01 均入账）：直借 A→B Δ=**+121.170** 步；中继 SCOPE-A→SCOPE-C→SCOPE-B Δ=**+128.271** 步；闭合差 **7.101 步 ≤ 24**，两路交叉一致。故 08:10（seq4）、09:20（seq5）开拍的 telescope--007/--055 优先直借并锁定 CAL-AB-01 版本。
- 补标定后截止序号 7（CAL-AB-02 已入账）：直借 Δ=**+122.403** 步；中继 Δ 不变=**+128.271** 步；闭合差 **5.867 步 ≤ 24**。09:45 开拍的 telescope--115 与两张未开拍单（--121/--151）按入账先后改用 CAL-AB-02 新版本。

## 4. 入账时序与并发/重试口径（R6/R7）

| 序号 | 事件 | 对象 | 入账时刻 | 重试 | 说明 |
| --- | --- | --- | --- | --- | --- |
| 1 | calibration | CAL-AB-01 | 07:55 |  | 入账 1 个镜筒对零位段 |
| 2 | calibration | CAL-AC-01 | 07:56 |  | 入账 1 个镜筒对零位段 |
| 3 | calibration | CAL-CB-01 | 07:57 |  | 入账 1 个镜筒对零位段 |
| 1 ↺ | calibration_retry | CAL-AB-01 | 07:55 | 重试回读 | 同幂等键同载荷重试：回读原标定(seq 1)，不追加版本、不重复生效 |
| 4 | start | SHOOT-B-007 | 08:10 |  | telescope--007 开拍入账（早于补标定 CAL-AB-02） |
| 5 | start | SHOOT-B-055 | 09:20 |  | telescope--055 开拍入账（早于补标定） |
| 6 | calibration | CAL-AB-02 | 09:30 |  | 入账 1 个镜筒对零位段 |
| 7 | start | SHOOT-B-115 | 09:45 |  | telescope--115 开拍入账（晚于补标定 CAL-AB-02） |

- **按入账先后**：账本序号即并发总顺序。SHOOT-B-007（seq 4）、SHOOT-B-055（seq 5）的开拍入账早于补标定 CAL-AB-02（seq 6），其裁决截止序号分别为 4/5，只能看到 CAL-AB-01；SHOOT-B-115（seq 7）晚于补标定，使用 CAL-AB-02；两张未开拍单在截止序号 7 上裁决，同样用新版。
- **重试不重复生效**：CAL-AB-01 的同幂等键 `cal-ab-01-20261202`、同载荷重试只回读原提交（`replayed=true`，序号仍为 1，账本不新增段），零位不会叠加两次；同键不同载荷会抛 `CalibrationKeyConflict`（G7 已验算）。

## 5. 30 张原发布预置单逐单处置（回读主表）

| 拍摄单 | 原发布记录 | 开拍状态 | 原刻度 | 直借刻度 | 中继刻度 | 路差(步) | 处置 | 交付刻度 | 依据条款 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| SHOOT-B-001 | telescope--001 | 已开拍 | 2350 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-007 | telescope--007 | 已开拍 | 2178 | 2299 | 2307 | 8 | 直借换算 | 2299 | R2_GATE_PASS、R3_DIRECT、R6_ORDERING |
| SHOOT-B-013 | telescope--013 | 未开拍 | 2167 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-019 | telescope--019 | 已开拍 | 2253 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-025 | telescope--025 | 未开拍 | 2283 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-031 | telescope--031 | 未开拍 | 2309 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-037 | telescope--037 | 已开拍 | 2209 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-043 | telescope--043 | 未开拍 | 2341 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-049 | telescope--049 | 未开拍 | 2312 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-055 | telescope--055 | 已开拍 | 2177 | 2298 | 2305 | 7 | 直借换算 | 2298 | R2_GATE_PASS、R3_DIRECT、R6_ORDERING |
| SHOOT-B-061 | telescope--061 | 未开拍 | 2219 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-067 | telescope--067 | 未开拍 | 2198 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-073 | telescope--073 | 已开拍 | 2289 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-079 | telescope--079 | 未开拍 | 2250 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-085 | telescope--085 | 未开拍 | 2212 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-091 | telescope--091 | 已开拍 | 2267 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-097 | telescope--097 | 未开拍 | 2333 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-103 | telescope--103 | 未开拍 | 2253 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-109 | telescope--109 | 已开拍 | 2312 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-115 | telescope--115 | 已开拍 | 2197 | 2320 | 2326 | 6 | 直借换算 | 2320 | R2_GATE_PASS、R3_DIRECT、R6_ORDERING |
| SHOOT-B-121 | telescope--121 | 未开拍 | 2270 | 2393 | 2398 | 5 | 直借换算 | 2393 | R2_GATE_PASS、R3_DIRECT、R6_ORDERING |
| SHOOT-B-127 | telescope--127 | 已开拍 | 2335 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-133 | telescope--133 | 未开拍 | 2233 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-139 | telescope--139 | 未开拍 | 2264 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-145 | telescope--145 | 已开拍 | 2246 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-151 | telescope--151 | 未开拍 | 2203 | 2325 | 2331 | 6 | 直借换算 | 2325 | R2_GATE_PASS、R3_DIRECT、R6_ORDERING |
| SHOOT-B-157 | telescope--157 | 未开拍 | 2201 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-163 | telescope--163 | 已开拍 | 2348 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-169 | telescope--169 | 未开拍 | 2312 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |
| SHOOT-B-175 | telescope--175 | 未开拍 | 2280 | — | — | — | 照旧复扫(R1) | 复扫 | R1_REVIEW |

### 5.1 五条常规预置的换算明细

| 拍摄单 | 原记录 | 状态 | 截止序号 | 采用标定序号 | 采用Δ | 交付整数步 | 换算与依据明细 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| SHOOT-B-007 | telescope--007 | 已开拍 | 4 | 1 | +121.170 | 2299 | 截止入账序号 4 可见 A->B 合格零位段 delta=+121.169532 步（预留 MAE=2.569798<=24）；换算发布刻度 2178.330174 + (+121.169532) = 2299.499706，与 algorithm.preset_step 同口径 np.rint 取整 -> 2299 步。 中继路径 SCOPE-A->SCOPE-C->SCOPE-B 给出 2307 步，两路相差 8 步（<=24），交叉一致，仍优先直借。 |
| SHOOT-B-055 | telescope--055 | 已开拍 | 5 | 1 | +121.170 | 2298 | 截止入账序号 5 可见 A->B 合格零位段 delta=+121.169532 步（预留 MAE=2.569798<=24）；换算发布刻度 2176.960126 + (+121.169532) = 2298.129658，与 algorithm.preset_step 同口径 np.rint 取整 -> 2298 步。 中继路径 SCOPE-A->SCOPE-C->SCOPE-B 给出 2305 步，两路相差 7 步（<=24），交叉一致，仍优先直借。 |
| SHOOT-B-115 | telescope--115 | 已开拍 | 7 | 6 | +122.403 | 2320 | 截止入账序号 7 可见 A->B 合格零位段 delta=+122.403393 步（预留 MAE=2.734210<=24）；换算发布刻度 2197.297324 + (+122.403393) = 2319.700717，与 algorithm.preset_step 同口径 np.rint 取整 -> 2320 步。 中继路径 SCOPE-A->SCOPE-C->SCOPE-B 给出 2326 步，两路相差 6 步（<=24），交叉一致，仍优先直借。 |
| SHOOT-B-121 | telescope--121 | 未开拍 | 7 | 6 | +122.403 | 2393 | 截止入账序号 7 可见 A->B 合格零位段 delta=+122.403393 步（预留 MAE=2.734210<=24）；换算发布刻度 2270.189228 + (+122.403393) = 2392.592621，与 algorithm.preset_step 同口径 np.rint 取整 -> 2393 步。 中继路径 SCOPE-A->SCOPE-C->SCOPE-B 给出 2398 步，两路相差 5 步（<=24），交叉一致，仍优先直借。 |
| SHOOT-B-151 | telescope--151 | 未开拍 | 7 | 6 | +122.403 | 2325 | 截止入账序号 7 可见 A->B 合格零位段 delta=+122.403393 步（预留 MAE=2.734210<=24）；换算发布刻度 2202.844082 + (+122.403393) = 2325.247475，与 algorithm.preset_step 同口径 np.rint 取整 -> 2325 步。 中继路径 SCOPE-A->SCOPE-C->SCOPE-B 给出 2331 步，两路相差 6 步（<=24），交叉一致，仍优先直借。 |

### 5.2 25 条原判复扫项

这些记录在原发布中 `review=true`（触发条件为 `furthest_neighbor_distance>0.78` 或 `neighbor_spread_steps>27`），按工作单第一句“原判要复扫的照旧”，**全部维持完整参考星扫焦**，不做跨筒刻度换算，也不因开拍状态改变。清单：

`telescope--001`, `telescope--013`, `telescope--019`, `telescope--025`, `telescope--031`, `telescope--037`, `telescope--043`, `telescope--049`, `telescope--061`, `telescope--067`, `telescope--073`, `telescope--079`, `telescope--085`, `telescope--091`, `telescope--097`, `telescope--103`, `telescope--109`, `telescope--127`, `telescope--133`, `telescope--139`, `telescope--145`, `telescope--157`, `telescope--163`, `telescope--169`, `telescope--175`

## 6. 规则分支验算（G0/G2–G7，同引擎精确构造）

| 用例 | 场景 | 关键MAE/差值 | 期望动作 | 实际动作 | 结果 |
| --- | --- | --- | --- | --- | --- |
| G0 | 预留 MAE=24 步边界：合格直借 | 24.0 | borrow_direct | borrow_direct | 通过 |
| G2 | 直借段 MAE=25>24 弃用，经第三台转借(+15) | 25.0 | borrow_relay | borrow_relay | 通过 |
| G3a | 两路差30>24：未开拍 -> 改实扫 | 30 | rescan_real_scan | rescan_real_scan | 通过 |
| G3b | 两路差30>24：已开拍 -> 照原单 2200 验收 | 30 | accept_original_sheet | accept_original_sheet | 通过 |
| G4a | 借不到：未开拍 -> 改实扫 | — | rescan_real_scan | rescan_real_scan | 通过 |
| G4b | 借不到：已开拍 -> 照原单验收 | — | accept_original_sheet | accept_original_sheet | 通过 |
| G5 | 原判 review=True：照旧复扫，不转借 | — | rescan_original_review | rescan_original_review | 通过 |
| G6a | 开拍入账(seq2)早于补标定(seq3)：用旧零位+100 -> 2300 | — | borrow_direct | borrow_direct | 通过 |
| G6b | 未开拍单在补标定后裁决：用新零位+140 -> 2340 | — | borrow_direct | borrow_direct | 通过 |
| G7 | 同键同载荷重试只回读(不重复生效)；同键异载荷拒绝 | — | borrow_direct | borrow_direct | 通过 |

分支验算合计 10 组，全部通过：**是**。其中 G3/G4 同时验证了“未开拍改实扫、已开拍照原单验收”的状态分流；G6 验证并发入账顺序；G7 验证重试幂等与键冲突。

## 7. 处置依据汇总（可直接交接值班员）

1. **R1 照旧复扫**：原发布 25 条 review 记录（清单见 5.2）→ 备用镜筒也必须对这些测况做完整参考星扫焦，不借刻度。依据：工作单首句 + 系统 `handoff.review_ids`/记录 `review` 标记。
2. **R2 零位段闸门**：每对镜筒用预留样本验算，MAE≤24 才采用拟合零位；>24 整段弃用（G0/G2 边界与越界已验算）。主时间线 A-B、A-C、C-B 各段 MAE 均远低于 24，全部合格。
3. **R3 直借优先**：5 条常规预置全部存在合格直连段且双路交叉差≤24，按入账版本换算交付（007/055 用 CAL-AB-01，115/121/151 用 CAL-AB-02），交付刻度见 5.1。
4. **R4/R5 冲突与借不到**：若直连段不合格则改走经 C 中继（G2）；若两路刻度差>24 或两路均无合格段，未开拍单改真实扫焦、已开拍单按原单刻度验收（G3/G4）。本主时间线未触发该分流，但裁决逻辑已由测试与分支用例锁定。
5. **R6 并发排序**：补标定与开拍并发按账本入账序号裁决（第 4 节时序表）。
6. **R7 重试幂等**：标定重试同键同载荷不重复生效；同键异载荷拒绝（G7）。

## 8. 复现与真实数据接入

```bash
cd /workspace/backend
/opt/solo2611/python/bin/python -m pytest tests/test_transfer.py -q
/opt/solo2611/python/bin/python scripts/barrel_transfer_readback.py
```

真实成对实扫按 `PairScan` 列（见 `reports/barrel-transfer/paired-scans/*.csv`）整理为 CSV，用 `T.read_pair_csv` 读入后构造 `TransferLedger.book_calibration(...)` 与 `ShootOrder` 列表，即可复用同一裁决与报告渲染；阈值调整只需改 `src/domain/decision.py` 的 `RULE.threshold`，转借引擎通过 `T.STEP_LIMIT` 自动同源。
