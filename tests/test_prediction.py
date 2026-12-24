"""Tests for the Day-Based Standby Seat Likelihood Predictor (`standby.prediction`)."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from click.testing import CliRunner

from standby.cli import main
from standby.prediction import (
    Mulberry32,
    PredictionRequest,
    evaluate_walk_forward_calibration,
    fit_predictor_priors,
    load_default_priors,
    predict_standby_day,
)
from standby.prediction.priors import _season_capped_cancel_mult
from standby.prediction.simulator import _run_day_monte_carlo, resolve_hour_block_slots


@pytest.fixture(scope="module")
def fitted_priors(repo_root: Path):
    """Load pre-built priors JSON (or fit from committed Looker extracts)."""
    return load_default_priors(repo_root=repo_root)


def test_mulberry32_deterministic_sequence() -> None:
    """Mulberry32 produces identical uniform, normal, and Poisson sequences for the same seed."""
    r1 = Mulberry32(202604)
    r2 = Mulberry32(202604)
    assert [r1.random() for _ in range(10)] == [r2.random() for _ in range(10)]
    assert [r1.normal() for _ in range(10)] == [r2.normal() for _ in range(10)]
    assert [r1.poisson(4.2) for _ in range(10)] == [r2.poisson(4.2) for _ in range(10)]


def test_priors_cover_all_348_routes_and_international_v1(fitted_priors) -> None:
    """Fitted priors cover all 277 domestic + 71 international ORD destinations."""
    assert len(fitted_priors.routes) == 348
    assert fitted_priors.meta["routes_dom"] == 277
    assert fitted_priors.meta["routes_intl"] == 71
    assert fitted_priors.routes["DEN"]["intl"] == 0
    assert fitted_priors.routes["DEN"]["hub_to_hub"] == 1
    assert fitted_priors.routes["LHR"]["intl"] == 1
    assert fitted_priors.routes["CUN"]["intl"] == 1


def test_predict_determinism_and_probability_bounds(fitted_priors) -> None:
    """Repeated calls with identical request return bit-identical probabilities within [0, 1]."""
    req = PredictionRequest(
        dest="DEN",
        flight_date=date(2026, 11, 29),
        party_size=2,
        priority="BUDDY",
    )
    r1 = predict_standby_day(req, fitted_priors)
    r2 = predict_standby_day(req, fitted_priors)
    assert r1.to_dict() == r2.to_dict()
    assert 0.0 <= r1.ci_low_80 <= r1.whole_day_prob <= r1.ci_high_80 <= 1.0
    assert 0.0 <= r1.whole_day_prob <= r1.seat_only_whole_day_prob <= 1.0
    assert len(r1.hour_blocks) == 6
    assert len(r1.neighbor_days) == 7
    assert any(
        n.flight_date == "2026-11-29" and n.delta_vs_selected == 0.0 for n in r1.neighbor_days
    )


def test_holiday_regime_and_priority_ordering(fitted_priors) -> None:
    """Off-peak Late Jan Tuesday beats Thanksgiving Sunday; SA1P beats BUDDY pass."""
    off_peak = predict_standby_day(
        PredictionRequest(
            dest="DEN", flight_date=date(2027, 1, 19), party_size=2, priority="BUDDY"
        ),
        fitted_priors,
        include_neighbors=False,
    )
    tg_sun = predict_standby_day(
        PredictionRequest(
            dest="DEN", flight_date=date(2026, 11, 29), party_size=2, priority="BUDDY"
        ),
        fitted_priors,
        include_neighbors=False,
    )
    tg_sa1p = predict_standby_day(
        PredictionRequest(
            dest="DEN", flight_date=date(2026, 11, 29), party_size=2, priority="SA1P"
        ),
        fitted_priors,
        include_neighbors=False,
    )
    assert off_peak.whole_day_prob > tg_sun.whole_day_prob
    assert tg_sa1p.whole_day_prob > tg_sun.whole_day_prob
    assert tg_sun.holiday_name == "Thanksgiving"
    assert off_peak.holiday_name is None


def test_international_v1_scope_and_caveat(fitted_priors) -> None:
    """International routes consolidate into a single T-100 route-month bank labeled v1."""
    res = predict_standby_day(
        PredictionRequest(dest="CUN", flight_date=date(2026, 7, 18), party_size=2, priority="SA3"),
        fitted_priors,
        include_neighbors=False,
    )
    assert res.is_international_v1 is True
    assert len(res.hour_blocks) == 1
    assert res.hour_blocks[0].hour_block == "all_day"
    assert res.hour_blocks[0].prior_tier == "TIER3_INTL_T100_V1"
    assert any("v1" in drv.lower() for drv in res.drivers)


def test_employeeres_live_override_sharpens_forecast(fitted_priors) -> None:
    """Live EmployeeRES overrides shift odds monotonically and replace pass-tier queue 1:1."""
    tight = predict_standby_day(
        PredictionRequest(
            dest="EWR",
            flight_date=date(2026, 10, 15),
            party_size=2,
            priority="SA2",
            open_seats_override=2,
            standbys_ahead_override=8,
            hours_until_departure=3.0,
            target_hour_block="evening",
        ),
        fitted_priors,
        include_neighbors=False,
    )
    wide_open = predict_standby_day(
        PredictionRequest(
            dest="EWR",
            flight_date=date(2026, 10, 15),
            party_size=2,
            priority="SA2",
            open_seats_override=25,
            standbys_ahead_override=1,
            hours_until_departure=3.0,
            target_hour_block="evening",
        ),
        fitted_priors,
        include_neighbors=False,
    )
    assert tight.mode == "live_employeeres"
    assert tight.queue_source == "EmployeeRES live input"
    assert tight.estimated_queue_ahead == 8.0
    ev_tight = next(h for h in tight.hour_blocks if h.hour_block == "evening")
    ev_wide = next(h for h in wide_open.hour_blocks if h.hour_block == "evening")
    assert ev_wide.clearance_prob > ev_tight.clearance_prob + 0.50


def test_walk_forward_calibration_metrics_valid(repo_root: Path) -> None:
    """Walk-forward calibration runs strictly out-of-sample with valid Brier, ECE, and ROC-AUC."""
    looker = repo_root / "exports" / "looker"
    flights_df = pd.read_csv(looker / "looker_flights.csv", low_memory=False)
    route_month_df = pd.read_csv(looker / "looker_route_month.csv", low_memory=False)
    route_summary_df = pd.read_csv(looker / "looker_route_summary.csv", low_memory=False)

    # Evaluate on 2025 holdout using strictly prior years (<= 2024) for fast CI execution
    cal = evaluate_walk_forward_calibration(
        flights_df=flights_df,
        route_month_df=route_month_df,
        route_summary_df=route_summary_df,
        thresholds=(1, 5, 10),
        eval_years=(2025,),
    )
    assert cal.eval_years == [2025]
    assert cal.n_eval_flights > 10000
    for key in ("ge_1", "ge_5", "ge_10"):
        th = cal.thresholds[key]
        assert 0.0 <= th.brier_score <= 0.25
        assert 0.0 <= th.ece <= 0.15
        assert th.roc_auc > 0.55
        assert len(th.reliability_bins) >= 2
    # Meaningful positive Brier Skill Score on non-trivial >= 10 open seats threshold
    assert cal.thresholds["ge_10"].brier_skill_score > 0.15


def test_python_and_js_simulator_bit_for_bit_parity(repo_root: Path, fitted_priors) -> None:
    """`dashboard/predictor.js` matches `src/standby/prediction/simulator.py` identically."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node executable not installed in environment")

    priors_path = repo_root / "dashboard" / "data" / "predictor_priors.json"
    if not priors_path.is_file():
        pytest.skip("dashboard/data/predictor_priors.json not built")

    test_cases = [
        {
            "dest": "DEN",
            "flight_date": "2026-11-29",
            "party_size": 2,
            "priority": "BUDDY",
            "carrier_group": "ALL",
        },
        {
            "dest": "EWR",
            "flight_date": "2026-10-15",
            "party_size": 1,
            "priority": "SA2",
            "carrier_group": "MAINLINE",
            "open_seats_override": 6.0,
            "standbys_ahead_override": 4,
            "hours_until_departure": 3.0,
            "target_hour_block": "evening",
        },
        {
            "dest": "MCO",
            "flight_date": "2027-02-10",
            "party_size": 1,
            "priority": "SA2",
            "carrier_group": "ALL",
            "open_seats_override": 2.0,
            "standbys_ahead_override": 6,
            "hours_until_departure": 7.5,
            "target_hour_block": "evening",
        },
        {
            "dest": "ABE",
            "flight_date": "2026-12-24",
            "party_size": 1,
            "priority": "SA2",
            "carrier_group": "ALL",
        },
        {
            "dest": "CUN",
            "flight_date": "2026-07-18",
            "party_size": 2,
            "priority": "SA3",
            "carrier_group": "ALL",
        },
    ]

    js_script = (
        "const fs = require('fs');"
        "const pred = require('./dashboard/predictor.js');"
        "const priors = JSON.parse(fs.readFileSync('./dashboard/data/predictor_priors.json', 'utf8'));"
        "const cases = JSON.parse(process.argv[1]);"
        "const out = cases.map((c) => pred.predictStandbyDay(c, priors, true));"
        "process.stdout.write(JSON.stringify(out));"
    )
    proc = subprocess.run(
        [node, "-e", js_script, json.dumps(test_cases)],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    js_results = json.loads(proc.stdout)

    for case, js_res in zip(test_cases, js_results, strict=True):
        py_res = predict_standby_day(
            PredictionRequest(**case), fitted_priors, include_neighbors=True
        )
        assert js_res["whole_day_prob"] == py_res.whole_day_prob
        assert js_res["ci_low_80"] == py_res.ci_low_80
        assert js_res["ci_high_80"] == py_res.ci_high_80
        assert js_res["seat_only_whole_day_prob"] == py_res.seat_only_whole_day_prob
        assert [b["clearance_prob"] for b in js_res["hour_blocks"]] == [
            b.clearance_prob for b in py_res.hour_blocks
        ]
        assert [n["whole_day_prob"] for n in js_res["neighbor_days"]] == [
            n.whole_day_prob for n in py_res.neighbor_days
        ]


def test_predict_cli_text_json_and_error_handling() -> None:
    """`standby predict` CLI works in text and JSON mode and rejects unknown destinations."""
    runner = CliRunner()
    res_text = runner.invoke(
        main,
        [
            "predict",
            "--dest",
            "DEN",
            "--date",
            "2026-11-29",
            "--party-size",
            "2",
            "--priority",
            "BUDDY",
        ],
    )
    assert res_text.exit_code == 0, res_text.output
    assert "ORD -> DEN" in res_text.output
    assert "Whole-Day Clearance Likelihood" in res_text.output
    assert "Flexible Dates" in res_text.output

    res_json = runner.invoke(
        main,
        ["predict", "--dest", "LHR", "--date", "2026-02-10", "--json"],
    )
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.output)
    assert payload["dest"] == "LHR"
    assert payload["is_international_v1"] is True
    assert 0.0 <= payload["whole_day_prob"] <= 1.0

    res_bad = runner.invoke(main, ["predict", "--dest", "ZZZ", "--date", "2026-02-10"])
    assert res_bad.exit_code != 0
    assert "not found" in res_bad.output.lower()


def test_fit_predictor_priors_strict_max_year_filter(repo_root: Path) -> None:
    """Passing `max_year=2023` strictly restricts fitted training years to `<= 2023`."""
    looker = repo_root / "exports" / "looker"
    flights_df = pd.read_csv(looker / "looker_flights.csv", low_memory=False)
    route_month_df = pd.read_csv(looker / "looker_route_month.csv", low_memory=False)
    route_summary_df = pd.read_csv(looker / "looker_route_summary.csv", low_memory=False)

    priors = fit_predictor_priors(flights_df, route_month_df, route_summary_df, max_year=2023)
    assert all(y <= 2023 for y in priors.meta["trained_years"])


def _live_request(**overrides) -> PredictionRequest:
    kwargs = {
        "dest": "MCO",
        "flight_date": date(2027, 2, 10),
        "open_seats_override": 2,
        "standbys_ahead_override": 6,
        "hours_until_departure": 3.0,
        "target_hour_block": "evening",
    }
    return PredictionRequest(**{**kwargs, **overrides})


def test_live_odds_ignore_departed_hour_blocks(fitted_priors) -> None:
    """With an evening flight 3h out, earlier banks are gone and cannot lift whole-day odds."""
    near = predict_standby_day(_live_request(), fitted_priors, include_neighbors=False)
    assert [h.hour_block for h in near.hour_blocks if h.departed] == [
        "early",
        "morning",
        "midday",
        "afternoon",
    ]
    assert all(h.clearance_prob == 0.0 for h in near.hour_blocks if h.departed)
    assert near.best_hour_block is not None and near.best_hour_block.startswith(("Evening", "Late"))

    # Days ahead, every bank is still catchable, so the odds are higher.
    far = predict_standby_day(
        _live_request(hours_until_departure=96.0), fitted_priors, include_neighbors=False
    )
    assert not any(h.departed for h in far.hour_blocks)
    assert near.whole_day_prob < far.whole_day_prob - 0.30

    # The day's schedule does not shrink as flights leave; only the backups still to come do.
    assert near.expected_daily_flights == far.expected_daily_flights
    assert any("still to come" in drv for drv in near.drivers)
    assert not any("still to come" in drv for drv in far.drivers)


@pytest.mark.parametrize(
    ("target", "hours_out", "expected"),
    [
        ("late", 20.0, []),
        ("late", 12.0, ["early", "morning"]),
        ("evening", 7.0, ["early", "morning"]),
        ("evening", 0.0, ["early", "morning", "midday", "afternoon"]),
        ("evening", None, []),
        (None, 3.0, []),
    ],
)
def test_departed_hour_blocks_follow_exact_hours(
    fitted_priors, target: str | None, hours_out: float | None, expected: list[str]
) -> None:
    """Two flights 6-24h out can have different blocks gone, so exact hours matter."""
    res = predict_standby_day(
        _live_request(target_hour_block=target, hours_until_departure=hours_out),
        fitted_priors,
        include_neighbors=False,
    )
    assert [h.hour_block for h in res.hour_blocks if h.departed] == expected


def test_dashboard_takes_exact_hours_until_departure(repo_root: Path) -> None:
    """The dashboard control is a number, not a range whose stand-in value drops blocks."""
    html = (repo_root / "dashboard" / "index.html").read_text(encoding="utf-8")
    assert '<input id="pred-horizon" type="number"' in html


def test_dashboard_hours_start_blank_and_clear_with_overrides(repo_root: Path) -> None:
    """A pre-filled or left-over hours value would drop flights the user never said had left."""
    html = (repo_root / "dashboard" / "index.html").read_text(encoding="utf-8")
    tag = html[html.index('<input id="pred-horizon"') :]
    assert " value=" not in tag[: tag.index("/>")]

    js = (repo_root / "dashboard" / "app.js").read_text(encoding="utf-8")
    # Initial state plus the three presets without live input; only the live preset sets hours.
    assert js.count('hours_until_departure: ""') == 4
    assert js.count("hours_until_departure: 3,") == 1
    reset = js[js.index('resetLive.addEventListener("click"') :]
    assert 'state.pred.hours_until_departure = "";' in reset[: reset.index("renderPredictor()")]


def test_live_open_seats_imply_a_flight_in_the_target_block(fitted_priors) -> None:
    """Entering live open seats guarantees at least one simulated flight in that block."""
    base = predict_standby_day(
        PredictionRequest(dest="ABE", flight_date=date(2027, 2, 10)),
        fitted_priors,
        include_neighbors=False,
    )
    sparse = min(base.hour_blocks, key=lambda h: h.expected_flights)
    assert sparse.expected_flights < 1.0
    live = predict_standby_day(
        _live_request(
            dest="ABE",
            open_seats_override=40,
            standbys_ahead_override=0,
            hours_until_departure=1.0,
            target_hour_block=sparse.hour_block,
        ),
        fitted_priors,
        include_neighbors=False,
    )
    block = next(h for h in live.hour_blocks if h.hour_block == sparse.hour_block)
    assert block.expected_flights == 1.0
    assert block.seat_avail_prob > 0.85


def test_daily_flight_count_is_steady(fitted_priors) -> None:
    """A route with ~2 daily flights split over 6 banks never simulates a zero-flight day."""
    slots = [
        {
            "hb": hb,
            "expected_flights": 2.0 / 6.0,
            "mean_open": 60.0,
            "std_open": 2.0,
            "mean_seats": 100.0,
            "cancel_rate": 0.0,
            "n_eff": 60.0,
        }
        for hb in ("early", "morning", "midday", "afternoon", "evening", "late")
    ]
    sim = _run_day_monte_carlo(
        slots=slots,
        party_size=1,
        queue_mean=0.0,
        queue_is_exact_override=True,
        open_override=None,
        target_hb=None,
        vol_scale=0.1,
        is_intl=False,
        hub_irrops_corr=0.35,
        spillover_seats=18.0,
        spillover_decay=0.5,
        draws=2000,
        seed=42,
    )
    assert sim["whole_day_prob"] == 1.0


def test_holiday_multipliers_do_not_double_count_season(repo_root: Path, fitted_priors) -> None:
    """Holiday predictions reproduce mean open seats for the same holiday flights."""
    fdf = pd.read_csv(repo_root / "exports" / "looker" / "looker_flights.csv", low_memory=False)
    fdf = fdf.loc[fdf["holiday_name"].notna() & fdf["est_open_seats_adjusted"].notna()]
    fdf = fdf.loc[~fdf["is_cancelled"].astype(bool)]
    cache: dict[tuple[str, str], dict[str, float]] = {}
    predicted = []
    for dest, day, hb in zip(fdf["dest"], fdf["flight_date"], fdf["hour_block"], strict=True):
        key = (dest, day)
        if key not in cache:
            slots, _, _, _ = resolve_hour_block_slots(
                dest, date.fromisoformat(str(day)[:10]), fitted_priors
            )
            cache[key] = {s["hb"]: s["mean_open"] for s in slots}
        predicted.append(cache[key][hb])
    means = (
        fdf.assign(predicted=predicted)
        .groupby("holiday_name")[["est_open_seats_adjusted", "predicted"]]
        .mean()
    )
    assert len(means) == 6
    ratio = means["predicted"] / means["est_open_seats_adjusted"]
    assert ratio.between(0.97, 1.03).all(), ratio.to_dict()


def test_holiday_days_share_their_window_cancel_rate(fitted_priors) -> None:
    """Per-day cancel multipliers would encode single storms, so only open seats vary by day."""
    deltas = fitted_priors.holiday_deltas
    split = [key for key in deltas if "|" in key]
    assert len(split) == 8
    for key in split:
        assert deltas[key]["cancel_mult"] == deltas[key.split("|", 1)[0]]["cancel_mult"], key
    assert deltas["Thanksgiving|0"]["open_mult"] > deltas["Thanksgiving|3"]["open_mult"]


def test_one_storm_season_cannot_set_the_holiday_cancel_rate(fitted_priors) -> None:
    """A season's cancellations stop mattering once its own ratio reaches the cap."""
    calm = [(5.0, 7.2), (0.0, 5.1), (1.0, 4.3)]
    storm = _season_capped_cancel_mult([*calm, (62.0, 9.7)])
    assert storm == pytest.approx(
        (0.6944 * 7.2 + 0.6 * 5.1 + 0.6 * 4.3 + 2.2 * 9.7) / 26.3, abs=1e-3
    )
    assert _season_capped_cancel_mult([*calm, (620.0, 9.7)]) == storm
    assert _season_capped_cancel_mult([(3.0, 2.0)]) == pytest.approx(1.5)
    assert _season_capped_cancel_mult([(0.0, 0.0)]) == 1.0
    assert 1.0 < fitted_priors.holiday_deltas["Thanksgiving"]["cancel_mult"] < 1.5


def test_committed_priors_match_committed_extract(repo_root: Path, fitted_priors) -> None:
    """The committed priors JSON matches a refit on the committed flight extract."""
    refit = load_default_priors(repo_root=repo_root, force_refit=True)
    assert refit.tier3 == fitted_priors.tier3
    assert refit.holiday_deltas == fitted_priors.holiday_deltas
