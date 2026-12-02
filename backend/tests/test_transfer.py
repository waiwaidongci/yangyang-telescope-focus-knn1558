"""Rule-level tests for cross-barrel zero-offset transfer policy."""

from datetime import datetime, timezone

import pytest

from src.domain import transfer as T
from src.domain.contract import Parameters
from src.domain.decision import RULE
from src.domain.fixture import sample_rows
from src.domain import algorithm

DT = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)


def scans(pair_id="PAIR-AB", sx="SCOPE-A", sy="SCOPE-B",
          fit_diffs=(10.0, 10.0, 10.0), hold_diffs=(10.0, 10.0, 10.0),
          booked_at=DT):
    """Build paired scans whose Y-X differences are exactly the given values."""
    out = []
    for i, d in enumerate(fit_diffs):
        out.append(T.PairScan(pair_id, f"STAR-F{i}", f"COND-F{i}", sx, sy,
                              2000.0 + i, 2000.0 + i + d, T.SPLIT_FIT, booked_at))
    for i, d in enumerate(hold_diffs):
        out.append(T.PairScan(pair_id, f"STAR-H{i}", f"COND-H{i}", sx, sy,
                              3000.0 + i, 3000.0 + i + d, T.SPLIT_HOLDOUT, booked_at))
    return out


def routine_order(order_id="O1", item="telescope--007", focus=2178.330174,
                  preset=2178, state=T.STATE_NOT_STARTED, start_seq=None,
                  review=False, scope="SCOPE-B"):
    return T.ShootOrder(order_id=order_id, source_item_id=item, scope=scope,
                        source_focus_steps=focus, source_preset_step=preset,
                        original_review=review, state=state, start_seq=start_seq)


def submit(ledger, key="cal-key", scans_=None, cid="CAL-1", at=DT):
    return ledger.book_calibration(calibration_id=cid, idempotency_key=key,
                                 scans=scans_ if scans_ is not None else scans(),
                                 booked_at=at)


# ---------------------------------------------------------------------------
# 门槛口径
# ---------------------------------------------------------------------------

def test_step_limit_is_shared_with_handoff_gate():
    assert RULE["metric"] == "focus_holdout_mae"
    assert RULE["threshold"] == 24
    assert T.STEP_LIMIT == 24.0


def test_offset_fit_and_holdout_gate():
    ledger = T.TransferLedger()
    sub = submit(ledger, scans_=scans(fit_diffs=(100, 100, 100),
                                     hold_diffs=(100, 100, 100)))
    v = sub.verdicts[0]
    assert v.delta_steps == pytest.approx(100.0)
    assert v.holdout_mae == 0.0
    assert v.certified is True


def test_mae_boundary_exactly_24_passes():
    # 拟合零位=100；三个预留差均偏离 24 -> MAE 恰为 24，按 <=24 放行。
    ledger = T.TransferLedger()
    sub = submit(ledger, scans_=scans(fit_diffs=(100, 100, 100),
                                     hold_diffs=(76, 76, 124)))
    v = sub.verdicts[0]
    assert v.holdout_mae == pytest.approx(24.0)
    assert v.certified is True


def test_mae_over_24_discards_segment():
    ledger = T.TransferLedger()
    sub = submit(ledger, scans_=scans(fit_diffs=(100, 100, 100),
                                     hold_diffs=(75, 75, 125)))
    v = sub.verdicts[0]
    assert v.holdout_mae == pytest.approx(25.0)
    assert v.certified is False
    assert "discarded" in v.reject_reason
    # 被弃段不进入可用段图。
    assert ledger.certified_segments_as_of(ledger.current_seq) == {}


def test_insufficient_reserved_samples_rejected():
    ledger = T.TransferLedger()
    sub = submit(ledger, scans_=scans(hold_diffs=(10.0, 10.0)))
    assert sub.verdicts[0].certified is False
    assert "insufficient_holdout" in sub.verdicts[0].reject_reason


# ---------------------------------------------------------------------------
# 路径选择与换算
# ---------------------------------------------------------------------------

def test_direct_borrow_is_preferred_with_consistent_relay():
    ledger = T.TransferLedger()
    submit(ledger, key="ab", cid="CAL-AB",
           scans_=scans("PAIR-AB", "SCOPE-A", "SCOPE-B",
                        fit_diffs=(120, 120, 120), hold_diffs=(120, 120, 120)))
    submit(ledger, key="ac", cid="CAL-AC",
           scans_=scans("PAIR-AC", "SCOPE-A", "SCOPE-C",
                        fit_diffs=(40, 40, 40), hold_diffs=(40, 40, 40)))
    submit(ledger, key="cb", cid="CAL-CB",
           scans_=scans("PAIR-CB", "SCOPE-C", "SCOPE-B",
                        fit_diffs=(88, 88, 88), hold_diffs=(88, 88, 88)))
    d = T.resolve_order(routine_order(focus=2178.330174, preset=2178), ledger)
    assert d.action == T.ACTION_BORROW_DIRECT
    assert d.used_route_kind == "direct"
    assert d.direct_delta == pytest.approx(120.0)
    assert d.relay_delta == pytest.approx(128.0)
    assert d.route_gap_steps == 8
    assert d.direct_preset == 2298      # rint(2178.330174 + 120)
    assert d.relay_preset == 2306       # rint(2178.330174 + 128)
    assert d.delivered_preset_step == 2298  # 优先直借
    assert "R3_DIRECT" in d.basis_clauses


def test_failed_direct_segment_falls_back_to_relay():
    ledger = T.TransferLedger()
    # 直连段预留 MAE=25，弃用。
    submit(ledger, key="ab-bad", cid="CAL-AB-BAD",
           scans_=scans("PAIR-AB", "SCOPE-A", "SCOPE-B",
                        fit_diffs=(100, 100, 100), hold_diffs=(75, 75, 125)))
    submit(ledger, key="ac", cid="CAL-AC",
           scans_=scans("PAIR-AC", "SCOPE-A", "SCOPE-C",
                        fit_diffs=(10, 10, 10), hold_diffs=(10, 10, 10)))
    submit(ledger, key="cb", cid="CAL-CB",
           scans_=scans("PAIR-CB", "SCOPE-C", "SCOPE-B",
                        fit_diffs=(5, 5, 5), hold_diffs=(5, 5, 5)))
    d = T.resolve_order(routine_order(focus=2200.0, preset=2200), ledger)
    assert d.action == T.ACTION_BORROW_RELAY
    assert d.used_route_kind == "relay"
    assert d.direct_preset is None
    assert d.relay_delta == pytest.approx(15.0)
    assert d.delivered_preset_step == 2215


def test_route_conflict_over_24_splits_by_shoot_state():
    def build():
        ledger = T.TransferLedger()
        submit(ledger, key="ab", cid="CAL-AB",
               scans_=scans("PAIR-AB", "SCOPE-A", "SCOPE-B",
                            fit_diffs=(100, 100, 100), hold_diffs=(100, 100, 100)))
        submit(ledger, key="ac", cid="CAL-AC",
               scans_=scans("PAIR-AC", "SCOPE-A", "SCOPE-C",
                            fit_diffs=(10, 10, 10), hold_diffs=(10, 10, 10)))
        submit(ledger, key="cb", cid="CAL-CB",
               scans_=scans("PAIR-CB", "SCOPE-C", "SCOPE-B",
                            fit_diffs=(60, 60, 60), hold_diffs=(60, 60, 60)))
        return ledger

    # 直借 +100 -> 2300；中继 +70 -> 2270；差 30 > 24。
    planned = T.resolve_order(routine_order("O-PLAN", focus=2200.0, preset=2200,
                                            state=T.STATE_NOT_STARTED), build())
    assert planned.action == T.ACTION_RESCAN_PLAN
    assert planned.real_scan_required is True
    assert planned.delivered_preset_step is None
    assert planned.route_gap_steps == 30
    assert "R4_CONFLICT" in planned.basis_clauses and "R5_NOT_STARTED" in planned.basis_clauses

    ledger = build()
    start_seq = ledger.book_start("O-START", DT)
    started = routine_order("O-START", focus=2200.0, preset=2200,
                            state=T.STATE_STARTED, start_seq=start_seq)
    d = T.resolve_order(started, ledger)
    assert d.action == T.ACTION_ACCEPT_ORIGINAL
    assert d.acceptance_scale_steps == 2200
    assert d.real_scan_required is False
    assert "R5_STARTED" in d.basis_clauses


def test_no_route_at_all_state_fallback():
    ledger = T.TransferLedger()
    planned = T.resolve_order(routine_order("O-P", state=T.STATE_NOT_STARTED), ledger)
    assert planned.action == T.ACTION_RESCAN_PLAN
    assert "R4_UNAVAILABLE" in planned.basis_clauses

    seq = ledger.book_start("O-S", DT)
    started = routine_order("O-S", state=T.STATE_STARTED, start_seq=seq)
    d = T.resolve_order(started, ledger)
    assert d.action == T.ACTION_ACCEPT_ORIGINAL
    assert d.acceptance_scale_steps == 2178
    assert "R4_UNAVAILABLE" in d.basis_clauses


def test_original_review_item_always_rescans():
    ledger = T.TransferLedger()
    submit(ledger, key="ab", scans_=scans(fit_diffs=(100, 100, 100),
                                           hold_diffs=(100, 100, 100)))
    order = routine_order(review=True, state=T.STATE_STARTED, start_seq=ledger.current_seq)
    d = T.resolve_order(order, ledger)
    assert d.action == T.ACTION_RESCAN_REVIEW
    assert d.real_scan_required is True
    assert d.used_route_kind is None
    assert d.basis_clauses == ("R1_REVIEW",)


# ---------------------------------------------------------------------------
# 入账先后与幂等
# ---------------------------------------------------------------------------

def test_booking_order_controls_effective_calibration_version():
    ledger = T.TransferLedger()
    submit(ledger, key="ab-v1", cid="CAL-AB-01", at=DT.replace(hour=7),
           scans_=scans("PAIR-AB", fit_diffs=(100, 100, 100), hold_diffs=(100, 100, 100)))
    start_seq = ledger.book_start("O-EARLY", DT.replace(hour=8))
    submit(ledger, key="ab-v2", cid="CAL-AB-02", at=DT.replace(hour=9, minute=30),
           scans_=scans("PAIR-AB", fit_diffs=(140, 140, 140), hold_diffs=(140, 140, 140)))

    early = routine_order("O-EARLY", focus=2200.0, preset=2200,
                          state=T.STATE_STARTED, start_seq=start_seq)
    d_early = T.resolve_order(early, ledger)
    assert d_early.action == T.ACTION_BORROW_DIRECT
    assert d_early.direct_delta == pytest.approx(100.0)
    assert d_early.delivered_preset_step == 2300

    late = routine_order("O-LATE", focus=2200.0, preset=2200,
                         state=T.STATE_NOT_STARTED)
    d_late = T.resolve_order(late, ledger)
    assert d_late.direct_delta == pytest.approx(140.0)
    assert d_late.delivered_preset_step == 2340


def test_calibration_retry_is_idempotent_and_key_conflict_raises():
    ledger = T.TransferLedger()
    packet = scans(fit_diffs=(120, 120, 120), hold_diffs=(120, 120, 120))
    first = submit(ledger, key="cal-ab-01", cid="CAL-AB-01", scans_=packet)
    assert first.replayed is False
    assert first.entry_seq == 1

    retry = ledger.book_calibration(calibration_id="CAL-AB-01",
                                    idempotency_key="cal-ab-01",
                                    scans=packet, booked_at=DT)
    assert retry.replayed is True
    assert retry.entry_seq == first.entry_seq
    assert len(ledger.calibrations) == 1
    assert ledger.current_seq == 1  # 重试不追加入账序号

    order = routine_order(focus=2200.0, preset=2200)
    d1 = T.resolve_order(order, ledger)
    d2 = T.resolve_order(order, ledger)
    assert d1.delivered_preset_step == d2.delivered_preset_step == 2320

    changed = scans(fit_diffs=(150, 150, 150), hold_diffs=(150, 150, 150))
    with pytest.raises(T.CalibrationKeyConflict):
        ledger.book_calibration(calibration_id="CAL-AB-01",
                                 idempotency_key="cal-ab-01",
                                 scans=changed, booked_at=DT)


# ---------------------------------------------------------------------------
# CSV 接入路径
# ---------------------------------------------------------------------------

def test_pair_csv_roundtrip(tmp_path):
    packet = scans()
    path = T.write_pair_csv(tmp_path / "paired.csv", packet,
                            calibration_ids={"PAIR-AB": "CAL-1"})
    loaded = T.read_pair_csv(path)
    assert len(loaded) == len(packet)
    assert loaded[0].pair_id == "PAIR-AB"
    assert loaded[0].focus_y - loaded[0].focus_x == pytest.approx(10.0)
    assert loaded[0].booked_at == DT


# ---------------------------------------------------------------------------
# 锚定仓库真实演示批次
# ---------------------------------------------------------------------------

def test_anchor_fixture_release_table_matches_readback():
    result = algorithm.evaluate(sample_rows(), Parameters(neighbors=5))
    assert result["metrics"]["focus_holdout_mae"] <= RULE["threshold"]
    records = result["records"]
    assert len(records) == 30
    review = [r for r in records if r["review"]]
    routine = [r for r in records if not r["review"]]
    assert len(review) == 25
    assert {r["id"] for r in routine} == {
        "telescope--007", "telescope--055", "telescope--115",
        "telescope--121", "telescope--151",
    }
    # 顺序与阈值口径稳定，供回读报告引用。
    by_id = {r["id"]: r for r in records}
    assert by_id["telescope--007"]["preset_step"] == 2178
    assert by_id["telescope--151"]["preset_step"] == 2203
