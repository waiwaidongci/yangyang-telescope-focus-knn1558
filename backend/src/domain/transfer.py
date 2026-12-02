"""Cross-barrel zero-offset transfer of approved neighbor presets.

工作单（2026-12-02 交接规则）的可执行口径：

1. 备用镜筒借用原镜已获批的近邻预置；原发布中 ``review=True``（原判要复扫）
   的测况照旧走完整参考星扫焦，不进入转借（``R1``）。
2. 用同星、同测况的成对实扫拟合两镜筒之间的零位差
   ``delta(X->Y) = mean(focus_Y - focus_X)``（常数零位，最小二乘）。
   每对镜筒只用预留样本（``split="holdout"``）验算，
   ``MAE > 24`` 步则该段标定不予采用（``R2-GATE``，阈值与
   :data:`src.domain.decision.RULE` 的放行门槛同源）。
3. 换算路径：直借 ``p_B = p_A + delta(A->B)``，优先直借；
   经第三台 C 转借 ``p_B = p_A + delta(A->C) + delta(C->B)``（``R3``）。
4. 直借不到、或直借/转借两条路给出的整数刻度相差 ``> 24`` 步时（``R4``）：
   未开拍的工单改真实扫焦；已开拍的照原单刻度验收（``R5``）。
5. 补标定与开拍并发时，一律按入账序号（先入账先生效）选取截止时刻可见的
   最新合格段（``R6``）。
6. 标定提交以幂等键去重：同一键同一载荷的重试只回读原记录，不产生新版本、
   不重复叠加零位；同键不同载荷按冲突拒绝（``R7``）。

本模块只做纯计算与账本裁决，不依赖数据库/Redis，便于在宿主 Python 与
pytest 下直接验算。
"""

from __future__ import annotations

import csv
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from src.domain.decision import RULE
from src.domain.numeric import number

# ---------------------------------------------------------------------------
# 规则常量：24 步门槛与原镜放行门槛共用同一来源，避免两套口径漂移。
# ---------------------------------------------------------------------------

STEP_LIMIT: float = float(RULE["threshold"])  # 24.0，单位：对焦步

MIN_FIT_SAMPLES = 3
MIN_HOLDOUT_SAMPLES = 3

SPLIT_FIT = "fit"
SPLIT_HOLDOUT = "holdout"

STATE_NOT_STARTED = "not_started"   # 未开拍
STATE_STARTED = "started"           # 已开拍

ORIGIN_SCOPE = "SCOPE-A"            # 原镜（field-scopes-focus-31 获批批次）

# 处置动作
ACTION_RESCAN_REVIEW = "rescan_original_review"   # R1 原判复扫照旧
ACTION_BORROW_DIRECT = "borrow_direct"            # R3 直借
ACTION_BORROW_RELAY = "borrow_relay"              # R3 第三台转借
ACTION_RESCAN_PLAN = "rescan_real_scan"           # R5 未开拍改实扫
ACTION_ACCEPT_ORIGINAL = "accept_original_sheet"  # R5 已开拍照原单验收

# 条款依据标签（报告/审计逐单回读用）
BASIS = {
    "R1_REVIEW": "原判标记复扫(review=True)，照旧完整扫焦，不参与转借",
    "R2_GATE_PASS": "成对实扫预留样本 MAE<=24 步，零位差段合格",
    "R2_GATE_FAIL": "成对实扫预留样本 MAE>24 步，该零位段弃用",
    "R3_DIRECT": "直借路径合格，优先直借",
    "R3_RELAY": "直借不可用，经第三台转借路径合格",
    "R4_CONFLICT": "直借与转借刻度相差>24步，两路不一致",
    "R4_UNAVAILABLE": "直借与转借均无合格零位段，借不到",
    "R5_NOT_STARTED": "工单未开拍，改真实扫焦",
    "R5_STARTED": "工单已开拍，照原单刻度验收",
    "R6_ORDERING": "补标定/开拍按入账先后取截止序号前最新合格段",
    "R7_IDEMPOTENT": "同一幂等键同一载荷的标定重试不重复生效",
}


class TransferError(ValueError):
    """转借裁决的输入/账本错误。"""


class CalibrationKeyConflict(TransferError):
    """同一幂等键提交了不同标定载荷。"""


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PairScan:
    """一条同星同测况的成对实扫（一行同时含两镜筒读数）。"""

    pair_id: str
    star_id: str
    condition_id: str
    scope_x: str
    scope_y: str
    focus_x: float
    focus_y: float
    split: str
    booked_at: datetime

    def difference(self) -> float:
        """定向差 ``focus_y - focus_x``，即 X->Y 的零位观测。"""
        return float(self.focus_y) - float(self.focus_x)

    def payload(self) -> dict[str, Any]:
        return {
            "pair_id": self.pair_id,
            "star_id": self.star_id,
            "condition_id": self.condition_id,
            "scope_x": self.scope_x,
            "scope_y": self.scope_y,
            "focus_x": number(self.focus_x),
            "focus_y": number(self.focus_y),
            "split": self.split,
        }


@dataclass(frozen=True)
class SegmentVerdict:
    """一对镜筒零位段的拟合与预留验算结论。"""

    pair_id: str
    scope_from: str
    scope_to: str
    delta_steps: float          # 拟合零位差 delta(from->to)，单位步
    fit_count: int
    holdout_count: int
    holdout_mae: float          # 预留样本上的平均绝对误差（步）
    fit_residual_mae: float
    certified: bool
    reject_reason: str | None
    calibration_id: str
    booked_at: datetime
    entry_seq: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "pair_id": self.pair_id,
            "scope_from": self.scope_from,
            "scope_to": self.scope_to,
            "delta_steps": self.delta_steps,
            "fit_count": self.fit_count,
            "holdout_count": self.holdout_count,
            "holdout_mae": self.holdout_mae,
            "fit_residual_mae": self.fit_residual_mae,
            "mae_limit_steps": STEP_LIMIT,
            "certified": self.certified,
            "reject_reason": self.reject_reason,
            "calibration_id": self.calibration_id,
            "booked_at": self.booked_at.isoformat(),
            "entry_seq": self.entry_seq,
        }


@dataclass(frozen=True)
class LedgerEntry:
    seq: int
    kind: str                    # "calibration" | "start"
    booked_at: datetime
    ref: str                     # calibration_id 或 order_id


@dataclass(frozen=True)
class CalibrationSubmission:
    calibration_id: str
    idempotency_key: str
    payload_hash: str
    booked_at: datetime
    entry_seq: int
    verdicts: tuple[SegmentVerdict, ...]
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "calibration_id": self.calibration_id,
            "idempotency_key": self.idempotency_key,
            "payload_hash": self.payload_hash,
            "booked_at": self.booked_at.isoformat(),
            "entry_seq": self.entry_seq,
            "replayed": self.replayed,
            "segments": [v.to_dict() for v in self.verdicts],
        }


@dataclass
class ShootOrder:
    """一张备用镜筒拍摄单，锚定原镜获批发布中的一条近邻预置。"""

    order_id: str
    source_item_id: str          # 原发布记录 id（如 telescope--007）
    scope: str                   # 开拍镜筒（备用镜筒 SCOPE-B）
    source_focus_steps: float    # 原发布 focus_steps（浮点估计）
    source_preset_step: int      # 原发布 preset_step（整数刻度）
    original_review: bool        # 原记录 review 标记
    state: str = STATE_NOT_STARTED
    start_booked_at: datetime | None = None
    start_seq: int | None = None
    star_id: str | None = None
    condition_id: str | None = None
    note: str = ""


@dataclass(frozen=True)
class Route:
    kind: str                    # "direct" | "relay"
    path: tuple[str, ...]
    delta_steps: float
    edge_mae: tuple[float, ...]

    @property
    def hops(self) -> int:
        return len(self.path) - 1

    def scale_for(self, source_focus_steps: float) -> float:
        return float(source_focus_steps) + self.delta_steps

    def preset_for(self, source_focus_steps: float) -> int:
        """换算到备用镜筒刻度盘的整数步。

        与 ``algorithm.evaluate`` 的 ``preset_step = int(np.rint(estimate))``
        同口径：先加零位差，再一次性四舍六入到整数步。
        """
        return int(np.rint(self.scale_for(source_focus_steps)))


@dataclass(frozen=True)
class OrderDisposition:
    order_id: str
    source_item_id: str
    scope: str
    state: str
    original_review: bool
    action: str
    basis_clauses: tuple[str, ...]
    basis_text: str
    cutoff_seq: int
    used_route_kind: str | None
    used_calibration_seq: int | None
    source_preset_step: int
    direct_delta: float | None
    relay_delta: float | None
    direct_preset: int | None
    relay_preset: int | None
    route_gap_steps: int | None
    delivered_preset_step: int | None
    acceptance_scale_steps: int | None
    real_scan_required: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "source_item_id": self.source_item_id,
            "scope": self.scope,
            "state": self.state,
            "original_review": self.original_review,
            "action": self.action,
            "basis_clauses": list(self.basis_clauses),
            "basis_text": self.basis_text,
            "cutoff_seq": self.cutoff_seq,
            "used_route_kind": self.used_route_kind,
            "used_calibration_seq": self.used_calibration_seq,
            "source_preset_step": self.source_preset_step,
            "direct_delta_steps": number(self.direct_delta) if self.direct_delta is not None else None,
            "relay_delta_steps": number(self.relay_delta) if self.relay_delta is not None else None,
            "direct_preset_step": self.direct_preset,
            "relay_preset_step": self.relay_preset,
            "route_gap_steps": self.route_gap_steps,
            "delivered_preset_step": self.delivered_preset_step,
            "acceptance_scale_steps": self.acceptance_scale_steps,
            "real_scan_required": self.real_scan_required,
            "detail": self.detail,
        }


# ---------------------------------------------------------------------------
# 零位差拟合与预留验算
# ---------------------------------------------------------------------------


def payload_hash(scans: Iterable[PairScan]) -> str:
    """标定载荷的稳定哈希（不含入账时间，重试同一批扫描即同载荷）。"""
    canonical = json.dumps(
        [s.payload() for s in sorted(scans, key=lambda s: (s.pair_id, s.star_id, s.condition_id, s.split))],
        sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def fit_segment(
    pair_id: str,
    scans: Sequence[PairScan],
    *,
    calibration_id: str,
    booked_at: datetime,
    entry_seq: int,
) -> SegmentVerdict:
    """对一对镜筒拟合常数零位差，并用预留样本计算 MAE 闸门。

    成对实扫已保证同星同测况，测况项在 ``focus_y - focus_x`` 中抵消，
    差值只含镜筒零位差与测量噪声；常数零位的最小二乘解即拟合差均值。
    """
    group = [s for s in scans if s.pair_id == pair_id]
    if not group:
        raise TransferError(f"pair {pair_id} has no paired scans")
    endpoints = {(s.scope_x, s.scope_y) for s in group}
    if len(endpoints) != 1:
        raise TransferError(f"pair {pair_id} has inconsistent scope endpoints: {endpoints}")
    scope_from, scope_to = next(iter(endpoints))

    fit_diffs = [s.difference() for s in group if s.split == SPLIT_FIT]
    hold_diffs = [(s.difference()) for s in group if s.split == SPLIT_HOLDOUT]
    if len(fit_diffs) < MIN_FIT_SAMPLES:
        return _rejected(pair_id, scope_from, scope_to, calibration_id, booked_at, entry_seq,
                         len(fit_diffs), len(hold_diffs), None, None,
                         f"insufficient_fit_samples(<{MIN_FIT_SAMPLES})")
    if len(hold_diffs) < MIN_HOLDOUT_SAMPLES:
        return _rejected(pair_id, scope_from, scope_to, calibration_id, booked_at, entry_seq,
                         len(fit_diffs), len(hold_diffs), None, None,
                         f"insufficient_holdout_samples(<{MIN_HOLDOUT_SAMPLES})")

    delta = number(sum(fit_diffs) / len(fit_diffs))
    fit_mae = number(sum(abs(d - delta) for d in fit_diffs) / len(fit_diffs))
    holdout_mae = number(sum(abs(d - delta) for d in hold_diffs) / len(hold_diffs))

    if holdout_mae > STEP_LIMIT:
        reason = f"holdout_mae_{holdout_mae}>{STEP_LIMIT:g}_steps_segment_discarded"
        certified = False
    else:
        reason = None
        certified = True
    return SegmentVerdict(
        pair_id=pair_id, scope_from=scope_from, scope_to=scope_to, delta_steps=delta,
        fit_count=len(fit_diffs), holdout_count=len(hold_diffs),
        holdout_mae=holdout_mae, fit_residual_mae=fit_mae,
        certified=certified, reject_reason=reason,
        calibration_id=calibration_id, booked_at=booked_at, entry_seq=entry_seq,
    )


def _rejected(pair_id, scope_from, scope_to, calibration_id, booked_at, entry_seq,
              fit_count, holdout_count, delta, mae, reason) -> SegmentVerdict:
    return SegmentVerdict(
        pair_id=pair_id, scope_from=scope_from, scope_to=scope_to,
        delta_steps=number(delta) if delta is not None else 0.0,
        fit_count=fit_count, holdout_count=holdout_count,
        holdout_mae=number(mae) if mae is not None else 0.0,
        fit_residual_mae=0.0, certified=False, reject_reason=reason,
        calibration_id=calibration_id, booked_at=booked_at, entry_seq=entry_seq,
    )


# ---------------------------------------------------------------------------
# 入账账本：标定提交（幂等）+ 开拍入账，统一序号体现并发先后
# ---------------------------------------------------------------------------


class TransferLedger:
    """按入账序号裁决的标定/开拍账本。

    并发事件的先后以账本追加序号为准（对应数据库 ``created_at``/自增序号
    与 ``ORDER BY created_at,id`` 的领单口径）；时间戳仅用于报表展示。
    """

    def __init__(self) -> None:
        self.entries: list[LedgerEntry] = []
        self._cal_by_key: dict[str, CalibrationSubmission] = {}
        self.calibrations: list[CalibrationSubmission] = []

    @property
    def current_seq(self) -> int:
        return len(self.entries)

    def book_calibration(
        self,
        *,
        calibration_id: str,
        idempotency_key: str,
        scans: Sequence[PairScan],
        booked_at: datetime,
    ) -> CalibrationSubmission:
        """提交一批成对实扫并逐对裁决；重试幂等，冲突键报错。"""
        digest = payload_hash(scans)
        prior = self._cal_by_key.get(idempotency_key)
        if prior is not None:
            if prior.payload_hash != digest:
                raise CalibrationKeyConflict(
                    f"idempotency key {idempotency_key!r} reused with different calibration payload"
                )
            return CalibrationSubmission(
                calibration_id=prior.calibration_id, idempotency_key=idempotency_key,
                payload_hash=digest, booked_at=prior.booked_at, entry_seq=prior.entry_seq,
                verdicts=prior.verdicts, replayed=True,
            )

        seq = self.current_seq + 1
        pair_ids = sorted({s.pair_id for s in scans})
        verdicts = tuple(
            fit_segment(pid, scans, calibration_id=calibration_id,
                        booked_at=booked_at, entry_seq=seq)
            for pid in pair_ids
        )
        submission = CalibrationSubmission(
            calibration_id=calibration_id, idempotency_key=idempotency_key,
            payload_hash=digest, booked_at=booked_at, entry_seq=seq, verdicts=verdicts,
        )
        self.entries.append(LedgerEntry(seq, "calibration", booked_at, calibration_id))
        self._cal_by_key[idempotency_key] = submission
        self.calibrations.append(submission)
        return submission

    def book_start(self, order_id: str, booked_at: datetime) -> int:
        """开拍记录入账，返回其全局序号（并发排序的截止位置）。"""
        seq = self.current_seq + 1
        self.entries.append(LedgerEntry(seq, "start", booked_at, order_id))
        return seq

    def certified_segments_as_of(self, cutoff_seq: int) -> dict[frozenset[str], SegmentVerdict]:
        """截止序号之前（含）每个镜筒对最新一条 *合格* 零位段。

        被 MAE 闸门拒绝的段不进入结果（“不用这段”）；其先前合格段仍有效，
        更新的合格补标定段按序号胜出。
        """
        latest: dict[frozenset[str], SegmentVerdict] = {}
        for submission in self.calibrations:
            if submission.entry_seq > cutoff_seq:
                continue
            for verdict in submission.verdicts:
                if not verdict.certified:
                    continue
                key = frozenset((verdict.scope_from, verdict.scope_to))
                incumbent = latest.get(key)
                if incumbent is None or verdict.entry_seq >= incumbent.entry_seq:
                    latest[key] = verdict
        return latest


# ---------------------------------------------------------------------------
# 路径图与逐单裁决
# ---------------------------------------------------------------------------


def _edge_graph(segments: Mapping[frozenset[str], SegmentVerdict]):
    adj: dict[str, list[tuple[str, float, SegmentVerdict]]] = {}
    for verdict in segments.values():
        a, b, d = verdict.scope_from, verdict.scope_to, verdict.delta_steps
        adj.setdefault(a, []).append((b, d, verdict))
        adj.setdefault(b, []).append((a, -d, verdict))
    return adj


def build_routes(
    segments: Mapping[frozenset[str], SegmentVerdict],
    origin: str,
    target: str,
    max_hops: int = 6,
) -> dict[str, Route]:
    """返回 ``{"direct": Route, "relay": Route}``（存在时）。

    直连边优先；转借取跳数最少的简单路径，同跳数按路径节点字典序确定，
    保证结果确定、可复算。每条边均来自通过预留 MAE 闸门的段。
    """
    adj = _edge_graph(segments)
    routes: dict[str, Route] = {}

    direct_seg = next(
        (v for v in segments.values()
         if {v.scope_from, v.scope_to} == {origin, target}),
        None,
    )
    if direct_seg is not None:
        if direct_seg.scope_from == origin and direct_seg.scope_to == target:
            delta = direct_seg.delta_steps
        else:
            delta = -direct_seg.delta_steps
        routes["direct"] = Route("direct", (origin, target), number(delta),
                                 (direct_seg.holdout_mae,))

    # 枚举从 origin 到 target 的简单路径（镜筒图很小），挑最短且字典序最小者
    # 作为“经第三台转借”路径；直连（1 跳）不计入 relay。
    best: tuple[tuple[str, ...], tuple[float, ...], tuple[float, ...]] | None = None
    stack: list[tuple[str, tuple[str, ...], tuple[float, ...], tuple[float, ...]]] = [
        (origin, (origin,), (), ()),
    ]
    while stack:
        node, path, deltas, maes = stack.pop()
        if node == target and len(path) >= 3:
            candidate = (path, deltas, maes)
            if best is None or (len(path), path) < (len(best[0]), best[0]):
                best = candidate
            continue
        if len(path) - 1 >= max_hops:
            continue
        for nxt, edge_delta, verdict in sorted(adj.get(node, ()), key=lambda e: e[0], reverse=True):
            if nxt in path:
                continue
            stack.append((nxt, path + (nxt,), deltas + (edge_delta,),
                          maes + (verdict.holdout_mae,)))
    if best is not None:
        path, deltas, maes = best
        routes["relay"] = Route("relay", path, number(sum(deltas)), maes)
    return routes


def resolve_order(order: ShootOrder, ledger: TransferLedger) -> OrderDisposition:
    """按工作单口径裁决一张拍摄单，返回完整换算与依据。"""
    started = order.state == STATE_STARTED
    cutoff_seq = order.start_seq if started and order.start_seq is not None else ledger.current_seq

    # R1：原判要复扫的测况照旧，任何转借路径都不覆盖。
    if order.original_review:
        return OrderDisposition(
            order_id=order.order_id, source_item_id=order.source_item_id, scope=order.scope,
            state=order.state, original_review=True, action=ACTION_RESCAN_REVIEW,
            basis_clauses=("R1_REVIEW",), basis_text=BASIS["R1_REVIEW"],
            cutoff_seq=cutoff_seq, used_route_kind=None, used_calibration_seq=None,
            source_preset_step=order.source_preset_step,
            direct_delta=None, relay_delta=None, direct_preset=None, relay_preset=None,
            route_gap_steps=None, delivered_preset_step=None,
            acceptance_scale_steps=None, real_scan_required=True,
            detail=(f"原发布 {order.source_item_id} 的记录 review=True（距离/散布触阈），"
                    f"按交接规则维持完整参考星扫焦，不套用任何零位换算。"),
        )

    segments = ledger.certified_segments_as_of(cutoff_seq)
    routes = build_routes(segments, ORIGIN_SCOPE, order.scope)
    direct = routes.get("direct")
    relay = routes.get("relay")

    direct_preset = direct.preset_for(order.source_focus_steps) if direct else None
    relay_preset = relay.preset_for(order.source_focus_steps) if relay else None
    gap = abs(direct_preset - relay_preset) if direct_preset is not None and relay_preset is not None else None

    used_seq = None
    if direct is not None:
        key = frozenset((ORIGIN_SCOPE, order.scope))
        used_seq = segments[key].entry_seq

    # R4：两条路都给出刻度且相差 > 24 步 -> 按开拍状态分流（R5）。
    if direct is not None and relay is not None and gap is not None and gap > STEP_LIMIT:
        if started:
            return _fallback_started(order, cutoff_seq, direct, relay, direct_preset,
                                      relay_preset, gap, used_seq,
                                      "直借与转借刻度冲突")
        return _fallback_not_started(order, cutoff_seq, direct, relay, direct_preset,
                                     relay_preset, gap, used_seq,
                                     "直借与转借刻度冲突")

    # R3：直借优先；直借合格即采用（即便中继仅作交叉验算且一致）。
    if direct is not None:
        clauses = ["R2_GATE_PASS", "R3_DIRECT", "R6_ORDERING"]
        converted = direct.scale_for(order.source_focus_steps)
        detail = (
            f"截止入账序号 {cutoff_seq} 可见 A->B 合格零位段 "
            f"delta={direct.delta_steps:+.6f} 步（预留 MAE="
            f"{direct.edge_mae[0]:.6f}<=24）；"
            f"换算发布刻度 {order.source_focus_steps:.6f} + ({direct.delta_steps:+.6f}) "
            f"= {converted:.6f}，与 algorithm.preset_step 同口径 np.rint 取整 -> {direct_preset} 步。"
        )
        if relay is not None:
            detail += (f" 中继路径 { '->'.join(relay.path) } 给出 {relay_preset} 步，"
                       f"两路相差 {gap} 步（<=24），交叉一致，仍优先直借。")
        return OrderDisposition(
            order_id=order.order_id, source_item_id=order.source_item_id, scope=order.scope,
            state=order.state, original_review=False, action=ACTION_BORROW_DIRECT,
            basis_clauses=tuple(clauses), basis_text="；".join(BASIS[c] for c in clauses),
            cutoff_seq=cutoff_seq, used_route_kind="direct",
            used_calibration_seq=used_seq, source_preset_step=order.source_preset_step,
            direct_delta=direct.delta_steps, relay_delta=relay.delta_steps if relay else None,
            direct_preset=direct_preset, relay_preset=relay_preset, route_gap_steps=gap,
            delivered_preset_step=direct_preset, acceptance_scale_steps=None,
            real_scan_required=False, detail=detail,
        )

    # 直借不可用：尝试第三台转借。
    if relay is not None:
        clauses = ["R2_GATE_PASS", "R3_RELAY", "R6_ORDERING"]
        used_seq = max(
            segments[frozenset((relay.path[i], relay.path[i + 1]))].entry_seq
            for i in range(len(relay.path) - 1)
        ) if all(frozenset((relay.path[i], relay.path[i + 1])) in segments
                  for i in range(len(relay.path) - 1)) else None
        relay_converted = relay.scale_for(order.source_focus_steps)
        detail = (
            f"截止入账序号 {cutoff_seq} 无合格直连段；中继路径 {'->'.join(relay.path)} "
            f"各段均通过预留 MAE 闸门，链式零位差 delta={relay.delta_steps:+.6f} 步；"
            f"换算发布刻度 {order.source_focus_steps:.6f} + ({relay.delta_steps:+.6f}) "
            f"= {relay_converted:.6f}，np.rint 取整 -> {relay_preset} 步。"
        )
        return OrderDisposition(
            order_id=order.order_id, source_item_id=order.source_item_id, scope=order.scope,
            state=order.state, original_review=False, action=ACTION_BORROW_RELAY,
            basis_clauses=tuple(clauses), basis_text="；".join(BASIS[c] for c in clauses),
            cutoff_seq=cutoff_seq, used_route_kind="relay",
            used_calibration_seq=used_seq, source_preset_step=order.source_preset_step,
            direct_delta=None, relay_delta=relay.delta_steps,
            direct_preset=None, relay_preset=relay_preset, route_gap_steps=None,
            delivered_preset_step=relay_preset, acceptance_scale_steps=None,
            real_scan_required=False, detail=detail,
        )

    # R4/R5：两条路都借不到。
    if started:
        return _fallback_started(order, cutoff_seq, None, None, None, None, None, None,
                                  "直借与转借均无合格段")
    return _fallback_not_started(order, cutoff_seq, None, None, None, None, None, None,
                                 "直借与转借均无合格段")


def _fallback_not_started(order, cutoff_seq, direct, relay, direct_preset, relay_preset,
                          gap, used_seq, reason) -> OrderDisposition:
    clauses = ["R4_CONFLICT" if gap is not None else "R4_UNAVAILABLE", "R5_NOT_STARTED", "R6_ORDERING"]
    return OrderDisposition(
        order_id=order.order_id, source_item_id=order.source_item_id, scope=order.scope,
        state=order.state, original_review=False, action=ACTION_RESCAN_PLAN,
        basis_clauses=tuple(clauses),
        basis_text="；".join(BASIS[c] for c in clauses),
        cutoff_seq=cutoff_seq, used_route_kind=None, used_calibration_seq=used_seq,
        source_preset_step=order.source_preset_step,
        direct_delta=direct.delta_steps if direct else None,
        relay_delta=relay.delta_steps if relay else None,
        direct_preset=direct_preset, relay_preset=relay_preset, route_gap_steps=gap,
        delivered_preset_step=None, acceptance_scale_steps=None,
        real_scan_required=True,
        detail=(f"{reason}（直连刻度 {direct_preset}，中继刻度 {relay_preset}，"
                f"差 {gap} 步，门槛 {STEP_LIMIT:g}）；工单 {order.order_id} 未开拍，"
                f"改按完整参考星扫焦取得本镜筒实测刻度。"),
    )


def _fallback_started(order, cutoff_seq, direct, relay, direct_preset, relay_preset,
                      gap, used_seq, reason) -> OrderDisposition:
    clauses = ["R4_CONFLICT" if gap is not None else "R4_UNAVAILABLE", "R5_STARTED", "R6_ORDERING"]
    return OrderDisposition(
        order_id=order.order_id, source_item_id=order.source_item_id, scope=order.scope,
        state=order.state, original_review=False, action=ACTION_ACCEPT_ORIGINAL,
        basis_clauses=tuple(clauses),
        basis_text="；".join(BASIS[c] for c in clauses),
        cutoff_seq=cutoff_seq, used_route_kind=None, used_calibration_seq=used_seq,
        source_preset_step=order.source_preset_step,
        direct_delta=direct.delta_steps if direct else None,
        relay_delta=relay.delta_steps if relay else None,
        direct_preset=direct_preset, relay_preset=relay_preset, route_gap_steps=gap,
        delivered_preset_step=None, acceptance_scale_steps=order.source_preset_step,
        real_scan_required=False,
        detail=(f"{reason}；工单 {order.order_id} 已开拍，为不中断观众时段按原单 "
                f"{order.source_item_id} 的刻度 {order.source_preset_step} 步验收，"
                f"冲突/缺失的换算留待补标定后复核。"),
    )


def resolve_plan(orders: Sequence[ShootOrder], ledger: TransferLedger) -> list[OrderDisposition]:
    return [resolve_order(order, ledger) for order in orders]


def summarize(dispositions: Sequence[OrderDisposition]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for d in dispositions:
        counts[d.action] = counts.get(d.action, 0) + 1
    counts["total"] = len(dispositions)
    counts["real_scan_required"] = sum(1 for d in dispositions if d.real_scan_required)
    return counts


# ---------------------------------------------------------------------------
# 成对扫描 CSV 读写（真实批次接入路径；列名与 PairScan 对齐）
# ---------------------------------------------------------------------------

PAIR_CSV_COLUMNS = [
    "calibration_id", "pair_id", "star_id", "condition_id",
    "scope_x", "scope_y", "focus_x", "focus_y", "split", "booked_at",
]


def write_pair_csv(path: str | Path, scans: Iterable[PairScan],
                    calibration_ids: dict[str, str] | None = None) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    calibration_ids = calibration_ids or {}
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=PAIR_CSV_COLUMNS)
        writer.writeheader()
        for s in scans:
            writer.writerow({
                "calibration_id": calibration_ids.get(s.pair_id, ""),
                "pair_id": s.pair_id, "star_id": s.star_id, "condition_id": s.condition_id,
                "scope_x": s.scope_x, "scope_y": s.scope_y,
                "focus_x": f"{s.focus_x:.6f}", "focus_y": f"{s.focus_y:.6f}",
                "split": s.split, "booked_at": s.booked_at.isoformat(),
            })
    return path


def read_pair_csv(path: str | Path) -> list[PairScan]:
    scans: list[PairScan] = []
    with Path(path).open("r", newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            scans.append(PairScan(
                pair_id=row["pair_id"], star_id=row["star_id"], condition_id=row["condition_id"],
                scope_x=row["scope_x"], scope_y=row["scope_y"],
                focus_x=float(row["focus_x"]), focus_y=float(row["focus_y"]),
                split=row["split"], booked_at=datetime.fromisoformat(row["booked_at"]),
            ))
    return scans
