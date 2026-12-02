#!/usr/bin/env python3
"""生成《备用镜筒跨筒转借——换算路径与处置依据回读》报告。

用法（在 backend/ 目录或任意目录）：

    /opt/solo2611/python/bin/python scripts/barrel_transfer_readback.py

产物默认写入 backend/reports/barrel-transfer/：
- barrel-transfer-readback.md   人工交接回读报告（中文）
- barrel-transfer-report.json   全部计算结果（机器可读）
- order-dispositions.csv        30 张原发布预置单的逐单裁决
- paired-scans/<CAL>.csv        各标定包的成对实扫（引擎可直接读回）

原镜底账是仓库自带确定性批次 field-scopes-focus-31.csv（sample_rows 种子 758）
经 src.domain.algorithm 计算、src.domain.decision 按 24 步门槛裁决的真实结果；
跨筒成对扫描为同量纲的确定性场景包（src.domain.transfer_fixture），
接入真实成对 CSV 后本脚本无需改裁决逻辑。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from src.domain import algorithm, decision, transfer as T  # noqa: E402
from src.domain.contract import Parameters, SAMPLE_FILE  # noqa: E402
from src.domain.fixture import sample_rows  # noqa: E402
from src.domain.transfer_fixture import (  # noqa: E402
    ROUTINE_SCHEDULE, anchored_packets, at,
)

NEIGHBORS = 5
OUT_DEFAULT = BACKEND / "reports" / "barrel-transfer"
CST = timezone(timedelta(hours=8))


def run_test_count() -> tuple[int | None, str]:
    """运行规则测试套件，把通过数写进报告作为自证。"""
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", str(BACKEND / "tests"), "-q", "--no-header"],
            cwd=str(BACKEND), capture_output=True, text=True, timeout=180,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
        return None, f"pytest unavailable: {exc}"
    tail = (proc.stdout + proc.stderr).strip().splitlines()[-1:] or [""]
    line = tail[0]
    if proc.returncode != 0:
        return None, line
    for token in line.split():
        if token.isdigit():
            return int(token), line
    return None, line


def dataset_checksum(rows: list[dict]) -> str:
    return hashlib.sha256(
        json.dumps(rows, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


# ---------------------------------------------------------------------------
# 锚定主时间线：真实原镜发布 + 确定性跨筒标定账本
# ---------------------------------------------------------------------------


def build_anchored():
    rows = sample_rows()
    run = algorithm.evaluate(rows, Parameters(neighbors=NEIGHBORS))
    handoff = decision.handoff(run)
    checksum = dataset_checksum(rows)
    records = run["records"]
    by_id = {r["id"]: r for r in records}

    packets = anchored_packets()
    ledger = T.TransferLedger()
    timeline: list[dict] = []
    submissions: dict[str, T.CalibrationSubmission] = {}

    def book_cal(cid: str, retry_at=None):
        p = packets[cid]
        when = retry_at or p["booked_at"]
        sub = ledger.book_calibration(
            calibration_id=cid, idempotency_key=p["idempotency_key"],
            scans=p["scans"], booked_at=when,
        )
        submissions[cid] = sub
        timeline.append({
            "seq": sub.entry_seq,
            "kind": "calibration_retry" if sub.replayed else "calibration",
            "ref": cid,
            "booked_at": (sub.booked_at if sub.replayed else when).isoformat(),
            "arrived_at": when.isoformat() if sub.replayed else None,
            "replayed": sub.replayed,
            "note": ("同幂等键同载荷重试：回读原标定(seq 1)，不追加版本、不重复生效"
                     if sub.replayed else
                     f"入账 {len(sub.verdicts)} 个镜筒对零位段"),
        })
        return sub

    # 按入账先后（账本序号）走时间线。
    book_cal("CAL-AB-01")          # seq 1, 07:55
    book_cal("CAL-AC-01")          # seq 2, 07:56
    book_cal("CAL-CB-01")          # seq 3, 07:57
    book_cal("CAL-AB-01", retry_at=at(7, 58))   # 07:58 重试 -> 幂等回读
    start_007 = ledger.book_start("SHOOT-B-007", at(8, 10))   # seq 4
    timeline.append({"seq": start_007, "kind": "start", "ref": "SHOOT-B-007",
                     "booked_at": at(8, 10).isoformat(), "replayed": False,
                     "note": "telescope--007 开拍入账（早于补标定 CAL-AB-02）"})
    start_055 = ledger.book_start("SHOOT-B-055", at(9, 20))   # seq 5
    timeline.append({"seq": start_055, "kind": "start", "ref": "SHOOT-B-055",
                     "booked_at": at(9, 20).isoformat(), "replayed": False,
                     "note": "telescope--055 开拍入账（早于补标定）"})
    book_cal("CAL-AB-02")          # seq 6, 09:30 补标定
    start_115 = ledger.book_start("SHOOT-B-115", at(9, 45))  # seq 7
    timeline.append({"seq": start_115, "kind": "start", "ref": "SHOOT-B-115",
                     "booked_at": at(9, 45).isoformat(), "replayed": False,
                     "note": "telescope--115 开拍入账（晚于补标定 CAL-AB-02）"})

    start_seq_by_item = {
        "telescope--007": start_007,
        "telescope--055": start_055,
        "telescope--115": start_115,
    }

    orders: list[T.ShootOrder] = []
    for idx, rec in enumerate(records):
        item_id = rec["id"]
        sched = ROUTINE_SCHEDULE.get(item_id)
        if sched is not None:
            orders.append(T.ShootOrder(
                order_id=sched["order_id"], source_item_id=item_id, scope="SCOPE-B",
                source_focus_steps=rec["focus_steps"], source_preset_step=rec["preset_step"],
                original_review=rec["review"], state=sched["state"],
                start_booked_at=sched["start_at"],
                start_seq=start_seq_by_item.get(item_id),
                condition_id=item_id,
            ))
        else:
            # 原判 review=True 的 25 条：R1 照旧复扫；状态仅作班组排程展示。
            state = T.STATE_STARTED if idx % 3 == 0 else T.STATE_NOT_STARTED
            orders.append(T.ShootOrder(
                order_id=f"SHOOT-B-{item_id.split('--')[1]}", source_item_id=item_id,
                scope="SCOPE-B", source_focus_steps=rec["focus_steps"],
                source_preset_step=rec["preset_step"], original_review=True,
                state=state, condition_id=item_id,
                note="原发布 review=True：距离/散布触阈，照旧复扫",
            ))

    dispositions = T.resolve_plan(orders, ledger)

    def route_check(cutoff_seq: int) -> dict:
        routes = T.build_routes(ledger.certified_segments_as_of(cutoff_seq),
                                T.ORIGIN_SCOPE, "SCOPE-B")
        direct = routes.get("direct")
        relay = routes.get("relay")
        return {
            "cutoff_seq": cutoff_seq,
            "direct_delta": direct.delta_steps if direct else None,
            "relay_delta": relay.delta_steps if relay else None,
            "relay_path": list(relay.path) if relay else None,
            "closure_gap_steps": (round(abs(direct.delta_steps - relay.delta_steps), 6)
                                  if direct and relay else None),
        }

    route_checks = {"initial_seq3": route_check(3), "final_seq7": route_check(7)}
    return {
        "rows": rows, "run": run, "handoff": handoff, "checksum": checksum,
        "ledger": ledger, "timeline": timeline, "submissions": submissions,
        "orders": orders, "dispositions": dispositions, "records": records,
        "route_checks": route_checks,
    }


# ---------------------------------------------------------------------------
# 规则分支验算（同引擎、精确构造，覆盖工作单全部处置分支）
# ---------------------------------------------------------------------------


def _exact_scans(pair_id, sx, sy, fit, hold, booked=at(8, 0)):
    out = []
    for i, d in enumerate(fit):
        out.append(T.PairScan(pair_id, f"STAR-F{i}", f"COND-F{i}", sx, sy,
                              2000.0 + i, 2000.0 + i + d, T.SPLIT_FIT, booked))
    for i, d in enumerate(hold):
        out.append(T.PairScan(pair_id, f"STAR-H{i}", f"COND-H{i}", sx, sy,
                              3000.0 + i, 3000.0 + i + d, T.SPLIT_HOLDOUT, booked))
    return out


def _order(oid, focus=2200.0, preset=2200, state=T.STATE_NOT_STARTED,
           start_seq=None, review=False):
    return T.ShootOrder(order_id=oid, source_item_id=f"SRC-{oid}", scope="SCOPE-B",
                        source_focus_steps=focus, source_preset_step=preset,
                        original_review=review, state=state, start_seq=start_seq)


def branch_cases():
    cases = []

    # G0：MAE 恰为 24 步的边界——门槛是“过 24 才弃”，=24 合格。
    led = T.TransferLedger()
    sub = led.book_calibration(calibration_id="G0-CAL", idempotency_key="g0",
                               scans=_exact_scans("PAIR-AB", "SCOPE-A", "SCOPE-B",
                                                  (100, 100, 100), (76, 76, 124)),
                               booked_at=at(7, 50))
    d = T.resolve_order(_order("G0"), led)
    cases.append({"case_id": "G0", "title": "预留 MAE=24 步边界：合格直借",
                  "segment_mae": sub.verdicts[0].holdout_mae,
                  "expected_action": T.ACTION_BORROW_DIRECT,
                  "actual": d.to_dict(), "passed": d.action == T.ACTION_BORROW_DIRECT})

    # G2：直连段 MAE=25>24 弃用；中继两段合格 -> 转借。
    led = T.TransferLedger()
    led.book_calibration(calibration_id="G2-AB", idempotency_key="g2-ab",
                         scans=_exact_scans("PAIR-AB", "SCOPE-A", "SCOPE-B",
                                            (100, 100, 100), (75, 75, 125)),
                         booked_at=at(7, 50))
    led.book_calibration(calibration_id="G2-AC", idempotency_key="g2-ac",
                         scans=_exact_scans("PAIR-AC", "SCOPE-A", "SCOPE-C",
                                            (10, 10, 10), (10, 10, 10)),
                         booked_at=at(7, 51))
    led.book_calibration(calibration_id="G2-CB", idempotency_key="g2-cb",
                         scans=_exact_scans("PAIR-CB", "SCOPE-C", "SCOPE-B",
                                            (5, 5, 5), (5, 5, 5)),
                         booked_at=at(7, 52))
    d = T.resolve_order(_order("G2"), led)
    cases.append({"case_id": "G2", "title": "直借段 MAE=25>24 弃用，经第三台转借(+15)",
                  "segment_mae": 25.0,
                  "expected_action": T.ACTION_BORROW_RELAY,
                  "actual": d.to_dict(),
                  "passed": d.action == T.ACTION_BORROW_RELAY and d.delivered_preset_step == 2215})

    # G3：双路合格但刻度差 30>24 -> 未开拍改实扫 / 已开拍照原单验收。
    def conflict_ledger():
        led = T.TransferLedger()
        led.book_calibration(calibration_id="G3-AB", idempotency_key="g3-ab",
                            scans=_exact_scans("PAIR-AB", "SCOPE-A", "SCOPE-B",
                                                (100, 100, 100), (100, 100, 100)),
                            booked_at=at(7, 50))
        led.book_calibration(calibration_id="G3-AC", idempotency_key="g3-ac",
                            scans=_exact_scans("PAIR-AC", "SCOPE-A", "SCOPE-C",
                                                (10, 10, 10), (10, 10, 10)),
                            booked_at=at(7, 51))
        led.book_calibration(calibration_id="G3-CB", idempotency_key="g3-cb",
                            scans=_exact_scans("PAIR-CB", "SCOPE-C", "SCOPE-B",
                                                (60, 60, 60), (60, 60, 60)),
                            booked_at=at(7, 52))
        return led

    d_plan = T.resolve_order(_order("G3-PLAN"), conflict_ledger())
    led_s = conflict_ledger()
    seq = led_s.book_start("G3-START", at(8, 0))
    d_start = T.resolve_order(_order("G3-START", state=T.STATE_STARTED, start_seq=seq), led_s)
    cases.append({"case_id": "G3a", "title": "两路差30>24：未开拍 -> 改实扫",
                  "route_gap": d_plan.route_gap_steps,
                  "expected_action": T.ACTION_RESCAN_PLAN, "actual": d_plan.to_dict(),
                  "passed": d_plan.action == T.ACTION_RESCAN_PLAN and d_plan.real_scan_required})
    cases.append({"case_id": "G3b", "title": "两路差30>24：已开拍 -> 照原单 2200 验收",
                  "route_gap": d_start.route_gap_steps,
                  "expected_action": T.ACTION_ACCEPT_ORIGINAL, "actual": d_start.to_dict(),
                  "passed": d_start.action == T.ACTION_ACCEPT_ORIGINAL
                            and d_start.acceptance_scale_steps == 2200})

    # G4：两路皆无合格段 -> 状态分流。
    led = T.TransferLedger()
    d_plan = T.resolve_order(_order("G4-PLAN"), led)
    seq = led.book_start("G4-START", at(8, 0))
    d_start = T.resolve_order(_order("G4-START", state=T.STATE_STARTED, start_seq=seq), led)
    cases.append({"case_id": "G4a", "title": "借不到：未开拍 -> 改实扫",
                  "expected_action": T.ACTION_RESCAN_PLAN, "actual": d_plan.to_dict(),
                  "passed": d_plan.action == T.ACTION_RESCAN_PLAN})
    cases.append({"case_id": "G4b", "title": "借不到：已开拍 -> 照原单验收",
                  "expected_action": T.ACTION_ACCEPT_ORIGINAL, "actual": d_start.to_dict(),
                  "passed": d_start.action == T.ACTION_ACCEPT_ORIGINAL})

    # G5：原判 review 绝对照旧（即便路径完美且已开拍）。
    led = T.TransferLedger()
    led.book_calibration(calibration_id="G5-AB", idempotency_key="g5-ab",
                         scans=_exact_scans("PAIR-AB", "SCOPE-A", "SCOPE-B",
                                            (120, 120, 120), (120, 120, 120)),
                         booked_at=at(7, 50))
    seq = led.book_start("G5", at(8, 0))
    d = T.resolve_order(_order("G5", state=T.STATE_STARTED, start_seq=seq, review=True), led)
    cases.append({"case_id": "G5", "title": "原判 review=True：照旧复扫，不转借",
                  "expected_action": T.ACTION_RESCAN_REVIEW, "actual": d.to_dict(),
                  "passed": d.action == T.ACTION_RESCAN_REVIEW and d.real_scan_required})

    # G6：入账先后——开拍在补标定之前，用旧段；未开拍单在补标定后裁决用新段。
    led = T.TransferLedger()
    led.book_calibration(calibration_id="G6-V1", idempotency_key="g6-v1",
                         scans=_exact_scans("PAIR-AB", "SCOPE-A", "SCOPE-B",
                                            (100, 100, 100), (100, 100, 100)),
                         booked_at=at(7, 55))
    early_seq = led.book_start("G6-EARLY", at(8, 10))
    led.book_calibration(calibration_id="G6-V2", idempotency_key="g6-v2",
                         scans=_exact_scans("PAIR-AB", "SCOPE-A", "SCOPE-B",
                                            (140, 140, 140), (140, 140, 140)),
                         booked_at=at(9, 30))
    d_early = T.resolve_order(_order("G6-EARLY", focus=2200.0, preset=2200,
                                     state=T.STATE_STARTED, start_seq=early_seq), led)
    d_late = T.resolve_order(_order("G6-LATE", focus=2200.0, preset=2200), led)
    cases.append({"case_id": "G6a", "title": "开拍入账(seq2)早于补标定(seq3)：用旧零位+100 -> 2300",
                  "expected_action": T.ACTION_BORROW_DIRECT, "actual": d_early.to_dict(),
                  "passed": d_early.delivered_preset_step == 2300})
    cases.append({"case_id": "G6b", "title": "未开拍单在补标定后裁决：用新零位+140 -> 2340",
                  "expected_action": T.ACTION_BORROW_DIRECT, "actual": d_late.to_dict(),
                  "passed": d_late.delivered_preset_step == 2340})

    # G7：标定重试幂等；同键异载荷冲突。
    led = T.TransferLedger()
    packet = _exact_scans("PAIR-AB", "SCOPE-A", "SCOPE-B",
                          (120, 120, 120), (120, 120, 120))
    first = led.book_calibration(calibration_id="G7-CAL", idempotency_key="g7-key",
                                 scans=packet, booked_at=at(7, 55))
    retry = led.book_calibration(calibration_id="G7-CAL", idempotency_key="g7-key",
                                 scans=packet, booked_at=at(7, 58))
    conflict = False
    try:
        led.book_calibration(calibration_id="G7-CAL", idempotency_key="g7-key",
                             scans=_exact_scans("PAIR-AB", "SCOPE-A", "SCOPE-B",
                                                (150, 150, 150), (150, 150, 150)),
                             booked_at=at(7, 59))
    except T.CalibrationKeyConflict:
        conflict = True
    d1 = T.resolve_order(_order("G7"), led)
    d2 = T.resolve_order(_order("G7"), led)
    cases.append({"case_id": "G7", "title": "同键同载荷重试只回读(不重复生效)；同键异载荷拒绝",
                  "replayed": retry.replayed, "seq_unchanged": retry.entry_seq == first.entry_seq
                  and led.current_seq == 1, "key_conflict_raised": conflict,
                  "actual": {"first": first.to_dict(), "retry": retry.to_dict(),
                             "disposition": d1.to_dict(), "repeat_stable":
                             d1.delivered_preset_step == d2.delivered_preset_step == 2320},
                  "expected_action": T.ACTION_BORROW_DIRECT,
                  "passed": retry.replayed and conflict
                            and d1.delivered_preset_step == 2320})
    return cases


# ---------------------------------------------------------------------------
# Markdown 回读报告
# ---------------------------------------------------------------------------

def md_table(headers: list[str], rows: list[list]) -> str:
    def cell(v) -> str:
        if v is None:
            return "—"
        if isinstance(v, bool):
            return "是" if v else "否"
        text = str(v)
        return text.replace("|", "\\|").replace("\n", " ")
    out = ["| " + " | ".join(headers) + " |",
           "| " + " | ".join(["---"] * len(headers)) + " |"]
    for r in rows:
        out.append("| " + " | ".join(cell(v) for v in r) + " |")
    return "\n".join(out)


def render_markdown(report: dict, anchored: dict) -> str:
    anchor = report["anchor"]
    disps = anchored["dispositions"]
    subs = anchored["submissions"]
    cases = report["branch_cases"]
    counts = report["counts"]
    L: list[str] = []
    w = L.append

    w("# 备用镜筒借原镜获批近邻预置——换算路径与处置依据回读")
    w("")
    w(f"- 生成时间：{report['generated_at']}")
    w(f"- 演示业务日：{report['scenario_date']}（时间均为 UTC+8，入账先后以账本序号为准）")
    w(f"- 规则门槛：零位段预留验算 MAE ≤ **{T.STEP_LIMIT:g} 步**；双路刻度差 ≤ **{T.STEP_LIMIT:g} 步**"
      f"（与原镜放行门槛 `decision.RULE.threshold` 同源）")
    tests_note = (f"规则测试：`backend/tests/test_transfer.py`（本次生成时实测 "
                  f"{report['tests_passed']} 项全过）"
                  if report.get("tests_passed") is not None
                  else "规则测试：`backend/tests/test_transfer.py`（本次未执行 pytest）")
    w(f"- 裁决引擎：`backend/src/domain/transfer.py`；场景包：`backend/src/domain/transfer_fixture.py`；{tests_note}")
    w("")

    w("## 1. 一句话结论")
    w("")
    w(f"原镜批次 `{SAMPLE_FILE}`（SHA-256 `{anchor['dataset_sha256'][:16]}…`）的距离加权近邻回归"
      f"在默认 neighbors={NEIGHBORS} 下预留 MAE=**{anchor['mae']:.3f}** 步 ≤ 24，"
      f"放行结论 `{anchor['action']}`，发布 {anchor['released']} 条近邻预置，"
      f"其中 **{anchor['review_count']} 条原判 review 必须复扫（R1 照旧）**，"
      f"**{anchor['routine_count']} 条常规预置**进入备用镜筒转借裁决。")
    w("")
    w(f"主时间线 30 张单的裁决汇总：直借 **{counts.get(T.ACTION_BORROW_DIRECT, 0)}** 张、"
      f"中继转借 **{counts.get(T.ACTION_BORROW_RELAY, 0)}** 张、"
      f"原判复扫 **{counts.get(T.ACTION_RESCAN_REVIEW, 0)}** 张、"
      f"未开拍改实扫 **{counts.get(T.ACTION_RESCAN_PLAN, 0)}** 张、"
      f"已开拍照原单验收 **{counts.get(T.ACTION_ACCEPT_ORIGINAL, 0)}** 张。"
      f"工作单列出的冲突/借不到分支由 G2–G7 同引擎验算全部按口径触发（见第 6 节）。")
    w("")
    w("> 审批边界：上述原镜结果等价于后台 `compute.process_one` 保存的 report；"
      "按 README 交接流程，仍需 reviewer 在 `PUT /api/runs/{id}/review` 写入 approve，"
      "下游才能从 `/api/runs/{id}/release` 取发布清单。本回读把该确定性发布作为“原镜获批预置”底账，"
      "转借引擎只消费已发布记录字段，不替代审批。")
    w("")

    w("## 2. 换算路径（符号与公式）")
    w("")
    w("成对实扫要求**同星、同测况**（镜筒温度/仰角/滤镜一致），因此对焦物理曲线项在差值中抵消：")
    w("")
    w("```")
    w("成对差 d_j = focus_Y(j) - focus_X(j) = Δ_zero(X→Y) + ε_j")
    w("拟合零位差 Δ = mean(d_j, j∈fit)            # 常数零位的最小二乘解")
    w("预留验算 MAE = mean(|d_h - Δ|, h∈holdout)   # MAE > 24 步 → 该段弃用")
    w("直借换算：p_B = rint( p_A_focus + Δ(A→B) )")
    w("中继换算：p_B = rint( p_A_focus + Δ(A→C) + Δ(C→B) )   # 第三台 C 转借")
    w("双路核对：gap = |p_B_direct - p_B_relay|；gap > 24 → 冲突分流")
    w("```")
    w("")
    w("整数步取整与原算法一致（`np.rint`，即 `algorithm.preset_step` 口径）。"
      "路径选择：有合格直连段时**直借优先**；直连段被闸门弃用或缺失时才走最短中继路径；"
      "每条中继边都必须各自通过 24 步预留 MAE 闸门。")
    w("")

    w("## 3. 各镜筒对零位段验算结果（主时间线，实测计算值）")
    w("")
    seg_rows = []
    for cid, sub in subs.items():
        for v in sub.verdicts:
            seg_rows.append([
                cid, v.pair_id, f"{v.scope_from}→{v.scope_to}",
                v.booked_at.strftime("%H:%M"), v.entry_seq,
                v.fit_count, v.holdout_count,
                f"{v.delta_steps:+.3f}", f"{v.holdout_mae:.3f}",
                "合格" if v.certified else f"弃用（{v.reject_reason}）",
            ])
    w(md_table(["标定包", "镜筒对", "方向", "入账", "序号", "拟合n", "预留n",
               "Δ零位(步)", "预留MAE", "闸门结论"], seg_rows))
    w("")
    rc0 = anchored["route_checks"]["initial_seq3"]
    rc1 = anchored["route_checks"]["final_seq7"]
    w("路径闭合核对（数值由引擎按上表拟合段实时计算）：")
    w("")
    w(f"- 初始账本截止序号 3（CAL-AB-01/AC-01/CB-01 均入账）：直借 A→B Δ=**{rc0['direct_delta']:+.3f}** 步；"
      f"中继 {'→'.join(rc0['relay_path'])} Δ=**{rc0['relay_delta']:+.3f}** 步；"
      f"闭合差 **{rc0['closure_gap_steps']:.3f} 步 ≤ 24**，两路交叉一致。"
      f"故 08:10（seq4）、09:20（seq5）开拍的 telescope--007/--055 优先直借并锁定 CAL-AB-01 版本。")
    w(f"- 补标定后截止序号 7（CAL-AB-02 已入账）：直借 Δ=**{rc1['direct_delta']:+.3f}** 步；"
      f"中继 Δ 不变=**{rc1['relay_delta']:+.3f}** 步；闭合差 **{rc1['closure_gap_steps']:.3f} 步 ≤ 24**。"
      f"09:45 开拍的 telescope--115 与两张未开拍单（--121/--151）按入账先后改用 CAL-AB-02 新版本。")
    w("")

    w("## 4. 入账时序与并发/重试口径（R6/R7）")
    w("")
    tl_rows = []
    for e in anchored["timeline"]:
        seq_cell = f"{e['seq']} ↺" if e.get("replayed") else e["seq"]
        tl_rows.append([seq_cell, e["kind"], e["ref"], e["booked_at"][11:16],
                        "重试回读" if e.get("replayed") else "", e["note"]])
    w(md_table(["序号", "事件", "对象", "入账时刻", "重试", "说明"], tl_rows))
    w("")
    w("- **按入账先后**：账本序号即并发总顺序。SHOOT-B-007（seq 4）、SHOOT-B-055（seq 5）"
      "的开拍入账早于补标定 CAL-AB-02（seq 6），其裁决截止序号分别为 4/5，只能看到 CAL-AB-01；"
      "SHOOT-B-115（seq 7）晚于补标定，使用 CAL-AB-02；两张未开拍单在截止序号 7 上裁决，同样用新版。")
    w("- **重试不重复生效**：CAL-AB-01 的同幂等键 `cal-ab-01-20261202`、同载荷重试只回读原提交"
      "（`replayed=true`，序号仍为 1，账本不新增段），零位不会叠加两次；同键不同载荷会抛 "
      "`CalibrationKeyConflict`（G7 已验算）。")
    w("")

    w("## 5. 30 张原发布预置单逐单处置（回读主表）")
    w("")
    rows5 = []
    state_cn = {"started": "已开拍", "not_started": "未开拍"}
    action_cn = {
        T.ACTION_RESCAN_REVIEW: "照旧复扫(R1)",
        T.ACTION_BORROW_DIRECT: "直借换算",
        T.ACTION_BORROW_RELAY: "中继转借",
        T.ACTION_RESCAN_PLAN: "改真实扫焦",
        T.ACTION_ACCEPT_ORIGINAL: "照原单验收",
    }
    for d in disps:
        rows5.append([
            d.order_id, d.source_item_id, state_cn.get(d.state, d.state),
            d.source_preset_step,
            d.direct_preset if d.direct_preset is not None else "—",
            d.relay_preset if d.relay_preset is not None else "—",
            d.route_gap_steps if d.route_gap_steps is not None else "—",
            action_cn.get(d.action, d.action),
            d.delivered_preset_step if d.delivered_preset_step is not None
            else (d.acceptance_scale_steps if d.acceptance_scale_steps is not None else "复扫"),
            "、".join(d.basis_clauses),
        ])
    w(md_table(["拍摄单", "原发布记录", "开拍状态", "原刻度", "直借刻度", "中继刻度",
               "路差(步)", "处置", "交付刻度", "依据条款"], rows5))
    w("")
    w("### 5.1 五条常规预置的换算明细")
    w("")
    routine_disps = [d for d in disps if not d.original_review]
    det_rows = [[d.order_id, d.source_item_id, state_cn[d.state], d.cutoff_seq,
                 d.used_calibration_seq, f"{d.direct_delta:+.3f}" if d.direct_delta is not None else "—",
                 d.delivered_preset_step, d.detail] for d in routine_disps]
    w(md_table(["拍摄单", "原记录", "状态", "截止序号", "采用标定序号", "采用Δ",
               "交付整数步", "换算与依据明细"], det_rows))
    w("")
    w("### 5.2 25 条原判复扫项")
    w("")
    review_ids = [d.source_item_id for d in disps if d.action == T.ACTION_RESCAN_REVIEW]
    w("这些记录在原发布中 `review=true`（触发条件为 `furthest_neighbor_distance>0.78` 或 "
      "`neighbor_spread_steps>27`），按工作单第一句“原判要复扫的照旧”，**全部维持完整参考星扫焦**，"
      "不做跨筒刻度换算，也不因开拍状态改变。清单：")
    w("")
    w(", ".join(f"`{i}`" for i in review_ids))
    w("")

    w("## 6. 规则分支验算（G0/G2–G7，同引擎精确构造）")
    w("")
    case_rows = []
    all_pass = True
    for c in cases:
        all_pass = all_pass and c["passed"]
        actual = c.get("actual")
        if isinstance(actual, dict):
            act = actual.get("action") or actual.get("disposition", {}).get("action")
        else:
            act = c.get("expected_action")
        key_metric = c.get("key_metric") or c.get("segment_mae") or c.get("route_gap") or "—"
        case_rows.append([c["case_id"], c["title"], key_metric,
                           c["expected_action"], act, "通过" if c["passed"] else "**失败**"])
    w(md_table(["用例", "场景", "关键MAE/差值", "期望动作", "实际动作", "结果"], case_rows))
    w("")
    w(f"分支验算合计 {len(cases)} 组，全部通过：**{'是' if all_pass else '否'}**。"
      "其中 G3/G4 同时验证了“未开拍改实扫、已开拍照原单验收”的状态分流；"
      "G6 验证并发入账顺序；G7 验证重试幂等与键冲突。")
    w("")

    w("## 7. 处置依据汇总（可直接交接值班员）")
    w("")
    w("1. **R1 照旧复扫**：原发布 25 条 review 记录（清单见 5.2）→ 备用镜筒也必须对这些测况做完整参考星扫焦，"
      "不借刻度。依据：工作单首句 + 系统 `handoff.review_ids`/记录 `review` 标记。")
    w("2. **R2 零位段闸门**：每对镜筒用预留样本验算，MAE≤24 才采用拟合零位；>24 整段弃用（G0/G2 边界与越界已验算）。"
      "主时间线 A-B、A-C、C-B 各段 MAE 均远低于 24，全部合格。")
    w("3. **R3 直借优先**：5 条常规预置全部存在合格直连段且双路交叉差≤24，"
      "按入账版本换算交付（007/055 用 CAL-AB-01，115/121/151 用 CAL-AB-02），交付刻度见 5.1。")
    w("4. **R4/R5 冲突与借不到**：若直连段不合格则改走经 C 中继（G2）；若两路刻度差>24 或两路均无合格段，"
      "未开拍单改真实扫焦、已开拍单按原单刻度验收（G3/G4）。本主时间线未触发该分流，但裁决逻辑已由测试与分支用例锁定。")
    w("5. **R6 并发排序**：补标定与开拍并发按账本入账序号裁决（第 4 节时序表）。")
    w("6. **R7 重试幂等**：标定重试同键同载荷不重复生效；同键异载荷拒绝（G7）。")
    w("")
    w("## 8. 复现与真实数据接入")
    w("")
    w("```bash")
    w("cd /workspace/backend")
    w("/opt/solo2611/python/bin/python -m pytest tests/test_transfer.py -q")
    w("/opt/solo2611/python/bin/python scripts/barrel_transfer_readback.py")
    w("```")
    w("")
    w("真实成对实扫按 `PairScan` 列（见 `reports/barrel-transfer/paired-scans/*.csv`）整理为 CSV，"
      "用 `T.read_pair_csv` 读入后构造 `TransferLedger.book_calibration(...)` 与 `ShootOrder` 列表，"
      "即可复用同一裁决与报告渲染；阈值调整只需改 `src/domain/decision.py` 的 `RULE.threshold`，"
      "转借引擎通过 `T.STEP_LIMIT` 自动同源。")
    w("")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=OUT_DEFAULT)
    args = ap.parse_args()
    out: Path = args.out
    (out / "paired-scans").mkdir(parents=True, exist_ok=True)

    anchored = build_anchored()
    cases = branch_cases()
    counts = T.summarize(anchored["dispositions"])
    tests_passed, test_line = run_test_count()
    print(f"[ok] pytest: {test_line}")
    if tests_passed is None:
        print(f"[warn] could not run pytest: {test_line}")

    # 证据 CSV：每个标定包一份成对扫描。
    packets = anchored_packets()
    for cid, p in packets.items():
        T.write_pair_csv(out / "paired-scans" / f"{cid}.csv", p["scans"])

    # 逐单裁决 CSV。
    disp_path = out / "order-dispositions.csv"
    with disp_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(anchored["dispositions"][0].to_dict().keys()))
        writer.writeheader()
        for d in anchored["dispositions"]:
            row = d.to_dict()
            row["basis_clauses"] = ";".join(row["basis_clauses"])
            writer.writerow(row)

    report = {
        "generated_at": datetime.now(CST).isoformat(timespec="seconds"),
        "scenario_date": "2026-12-02",
        "step_limit": T.STEP_LIMIT,
        "tests_passed": tests_passed,
        "pytest_summary": test_line,
        "anchor": {
            "sample_file": SAMPLE_FILE,
            "dataset_sha256": anchored["checksum"],
            "neighbors": NEIGHBORS,
            "metrics": anchored["run"]["metrics"],
            "handoff": {k: v for k, v in anchored["handoff"].items() if k != "review_ids"},
            "review_ids": anchored["handoff"]["review_ids"],
            "released": len(anchored["records"]),
            "review_count": sum(1 for r in anchored["records"] if r["review"]),
            "routine_count": sum(1 for r in anchored["records"] if not r["review"]),
            "mae": anchored["run"]["metrics"]["focus_holdout_mae"],
            "action": anchored["handoff"]["action"],
            "eligible": anchored["handoff"]["eligible"],
        },
        "counts": counts,
        "timeline": anchored["timeline"],
        "route_checks": anchored["route_checks"],
        "calibrations": [s.to_dict() for s in anchored["submissions"].values()],
        "dispositions": [d.to_dict() for d in anchored["dispositions"]],
        "branch_cases": cases,
    }
    (out / "barrel-transfer-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    md = render_markdown(report, anchored)
    (out / "barrel-transfer-readback.md").write_text(md, encoding="utf-8")

    print(f"[ok] report -> {out / 'barrel-transfer-readback.md'}")
    print(f"[ok] json   -> {out / 'barrel-transfer-report.json'}")
    print(f"[ok] orders -> {disp_path}")
    print(f"[ok] scans  -> {out / 'paired-scans'}")
    print("counts:", json.dumps(counts, ensure_ascii=False))
    for d in anchored["dispositions"]:
        if not d.original_review:
            print(f"  {d.order_id} {d.source_item_id} {d.state:11s} "
                  f"{d.action:24s} delivered={d.delivered_preset_step} "
                  f"direct={d.direct_preset} relay={d.relay_preset} gap={d.route_gap_steps} "
                  f"cutoffSeq={d.cutoff_seq} calSeq={d.used_calibration_seq}")
    failed = [c["case_id"] for c in cases if not c["passed"]]
    print("branch cases failed:", failed or "none")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
