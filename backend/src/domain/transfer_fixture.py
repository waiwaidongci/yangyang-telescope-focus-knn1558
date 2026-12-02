"""Deterministic paired-scan packet for the barrel-transfer read-back.

原镜（SCOPE-A）的获批近邻预置表直接来自仓库自带演示批次
``field-scopes-focus-31.csv``（:func:`src.domain.fixture.sample_rows`，
随机种子 758，经 :mod:`src.domain.algorithm` 计算、
:mod:`src.domain.decision` 按 24 步门槛裁决）。

本模块只生成工作单所需的 *跨镜筒成对实扫* 场景包：同星、同测况的
A/B、A/C、C/B 成对读数，使用与 ``fixture.observation`` 相同的对焦物理
量纲（对焦步）与独立固定种子。真实交接时可用
:func:`src.domain.transfer.read_pair_csv` 读入实测成对扫描替换本包，
裁决引擎不变。

时间线固定在演示日 2026-12-02（+08:00），入账顺序即账本序号。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np

from src.domain.transfer import PairScan, SPLIT_FIT, SPLIT_HOLDOUT

CST = timezone(timedelta(hours=8))
SCENARIO_DATE = "2026-12-02"


def at(hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 12, 2, hour, minute, second, tzinfo=CST)


def focus_physics(temperature_c: float, elevation_deg: float, filter_index: int) -> float:
    """与 ``fixture.observation`` 同一确定性对焦曲线（不含观测噪声）。"""
    return (2110.0 + 5.0 * temperature_c + 1.4 * elevation_deg
            + 37.0 * filter_index + 13.0 * np.sin(elevation_deg / 14.0))


def generate_pair(
    *,
    pair_id: str,
    scope_x: str,
    scope_y: str,
    delta_true: float,
    seed: int,
    booked_at: datetime,
    n_fit: int = 24,
    n_holdout: int = 8,
    noise_sigma: float = 2.6,
    star_prefix: str | None = None,
) -> list[PairScan]:
    """生成一对镜筒的同星同测况成对实扫。

    每条记录是一次成对观测：X 读数约为物理曲线加噪声，Y 读数额外带
    真实零位差 ``delta_true``（Y-X）。拟合段/预留段按固定数量切分，
    预留样本专门用于 MAE 闸门验算。
    """
    rng = np.random.default_rng(seed)
    prefix = star_prefix or pair_id.replace("-", "")
    scans: list[PairScan] = []
    total = n_fit + n_holdout
    for k in range(total):
        temperature = float(rng.uniform(-4, 26))
        elevation = float(rng.uniform(22, 83))
        filter_index = int(rng.integers(0, 3))
        base = float(focus_physics(temperature, elevation, filter_index))
        noise_x = float(rng.normal(0, noise_sigma))
        noise_y = float(rng.normal(0, noise_sigma))
        focus_x = base + noise_x
        focus_y = base + delta_true + noise_y
        split = SPLIT_FIT if k < n_fit else SPLIT_HOLDOUT
        scans.append(PairScan(
            pair_id=pair_id,
            star_id=f"STAR-{prefix}-{k + 1:03d}",
            condition_id=(f"cond-t{temperature:.1f}-e{elevation:.1f}-f{filter_index}"),
            scope_x=scope_x, scope_y=scope_y,
            focus_x=focus_x, focus_y=focus_y,
            split=split, booked_at=booked_at,
        ))
    return scans


def anchored_packets() -> dict[str, dict]:
    """锚定回读的主时间线标定包。

    返回结构同时供脚本按入账顺序调用账本：
    - CAL-AB-01 / CAL-AC-01 / CAL-CB-01：07:55-07:57 初始标定，
      直借 A->B 零位约 +120，中继 A->C(+40) + C->B(+88)=+128，
      两路刻度差约 8 步（<=24，交叉一致）。
    - CAL-AB-01 的同键重试在 07:58 到达，必须幂等不重复生效。
    - CAL-AB-02：09:30 补标定（维护后重新对零，真值 +122），
      09:45 之后开拍的工单按入账先后改用新版本。
    """
    return {
        "CAL-AB-01": {
            "idempotency_key": "cal-ab-01-20261202",
            "booked_at": at(7, 55),
            "scans": generate_pair(
                pair_id="PAIR-AB", scope_x="SCOPE-A", scope_y="SCOPE-B",
                delta_true=120.0, seed=3101, booked_at=at(7, 55),
                noise_sigma=2.6, star_prefix="AB1"),
        },
        "CAL-AC-01": {
            "idempotency_key": "cal-ac-01-20261202",
            "booked_at": at(7, 56),
            "scans": generate_pair(
                pair_id="PAIR-AC", scope_x="SCOPE-A", scope_y="SCOPE-C",
                delta_true=40.0, seed=3102, booked_at=at(7, 56),
                noise_sigma=2.2, star_prefix="AC1"),
        },
        "CAL-CB-01": {
            "idempotency_key": "cal-cb-01-20261202",
            "booked_at": at(7, 57),
            "scans": generate_pair(
                pair_id="PAIR-CB", scope_x="SCOPE-C", scope_y="SCOPE-B",
                delta_true=88.0, seed=3103, booked_at=at(7, 57),
                noise_sigma=2.2, star_prefix="CB1"),
        },
        "CAL-AB-02": {
            "idempotency_key": "cal-ab-02-20261202-supplement",
            "booked_at": at(9, 30),
            "scans": generate_pair(
                pair_id="PAIR-AB", scope_x="SCOPE-A", scope_y="SCOPE-B",
                delta_true=122.0, seed=3104, booked_at=at(9, 30),
                noise_sigma=2.4, star_prefix="AB2"),
        },
    }


# 5 条原判 routine（review=False）发布记录的工单排程（确定性）。
# 其余 25 条 review=True 记录一律 R1 照旧复扫，不需要排程参与换算。
ROUTINE_SCHEDULE = {
    "telescope--007": {"order_id": "SHOOT-B-007", "state": "started",
                        "start_at": at(8, 10), "uses": "CAL-AB-01"},
    "telescope--055": {"order_id": "SHOOT-B-055", "state": "started",
                        "start_at": at(9, 20), "uses": "CAL-AB-01"},
    "telescope--115": {"order_id": "SHOOT-B-115", "state": "started",
                        "start_at": at(9, 45), "uses": "CAL-AB-02"},
    "telescope--121": {"order_id": "SHOOT-B-121", "state": "not_started",
                        "start_at": None, "uses": "CAL-AB-02"},
    "telescope--151": {"order_id": "SHOOT-B-151", "state": "not_started",
                        "start_at": None, "uses": "CAL-AB-02"},
}

REPORT_CUTOFF = at(10, 0)
