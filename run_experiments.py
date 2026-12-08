"""
매매 규칙 실험 — 한 번에 하나만 바꿔 비교하고, 마지막 연도(holdout)는 끝까지 남겨 둔다

  # 기준 설정 + 실험 A~H 를 연구 구간(holdout 앞 3년)에서 돌린다
  python run_experiments.py --demo
  python run_experiments.py --data-dir data/ohlcv --market data/market/069500.csv \\
      --sectors data/sectors.csv --holdout-year 2025

  # 일부만
  python run_experiments.py --demo --only base A E

  # 연구가 끝난 뒤 고른 실험 하나만 holdout 으로 한 번 확인 (다시 돌리려면 --force)
  python run_experiments.py --demo --final E

실험 (기준 설정 대비 한 가지씩 바꾼다. 기준 설정은 run_prediction.py 와 같은 인자로 정한다)
  A 주간 리밸런싱       : 리밸런싱 주기 5일 고정
  B 최소 보유기간       : 산 뒤 5거래일 동안 팔지 않음
  C 매수·매도 기준 분리 : 보유 중이면 매수 기준보다 한 단계(분위수 0.1) 낮아도 유지
  D 비용 반영 라벨      : 상승 라벨 기준 = 왕복 비용 + 0.5%
  E 순위 선택           : 그날 점수 상위 20% 종목 (보유 중이면 상위 30% 까지 유지)
  F 시장 국면 필터      : 시장이 20일선 아래면 총 비중 절반, 변동성 급등일엔 신규 매수 중단
  G 위험 한도           : 종목 15%, 업종 30%(--sectors 가 있을 때), 총 비중 80% (현금 20% 이상)
  H 결합                : A~G 를 모두 적용

결과
  <out>/experiments.csv   실험별 CAGR·Sharpe·MDD·회전율·비용 전후·평균 비중·연도별·집중도·DSR·PBO
  <out>/exp_<이름>/       실험별 전체 보고서 (run_prediction.py 와 같은 형식)
  <out>/trials.csv        시험 기록 — 실험을 돌릴수록 Deflated Sharpe 기준이 엄격해진다
  <out>/holdout.csv       --final 결과
"""
import copy
import sys
from pathlib import Path

import pandas as pd

from prediction.metrics import strategy_metrics
from prediction.pipeline import count_trials, run
from run_prediction import build_parser, load_inputs, make_config

EXPERIMENTS = {
    "base": ("기준 설정", {}),
    "A": ("주간 리밸런싱 (5일 고정)", {"rebalance": [5]}),
    "B": ("최소 보유 5일", {"min_hold": 5}),
    "C": ("매수·매도 기준 분리 (분위수 0.1 차이)", {"hold_gap_q": 0.1}),
    "D": ("라벨 = 비용 + 0.5%", {"label_margin": 0.005}),
    "E": ("순위 상위 20% (보유 30% 까지 유지)", {"top_frac": 0.2, "hold_gap": 0.1}),
    "F": ("시장 국면 필터", {"regime_filter": True}),
    "G": ("위험 한도 (종목 15%·업종 30%·총 80%)",
          {"max_weight": 0.15, "max_sector_weight": 0.3, "max_gross": 0.8}),
}
EXPERIMENTS["H"] = ("A~G 결합", {k: v for key, (_, o) in EXPERIMENTS.items() if key != "base"
                               for k, v in o.items()})

# 1단계 목표 (리뷰 문서): 회전율 5배 이하, 비용 후 CAGR 양수, 노출도 맞춘 기준선보다 높음,
# 상위 2종목 기여 60% 미만. holdout 유지 여부는 --final 로 따로 본다.
GOALS = ("turnover_ok", "net_cagr_ok", "beats_matched", "concentration_ok")


def _apply(a, overrides):
    b = copy.deepcopy(a)
    for k, v in overrides.items():
        setattr(b, k, v)
    if not getattr(b, "sectors", None):
        b.max_sector_weight = 0.0
    return b


def _row(key, desc, rep):
    bt = rep.backtest
    s = bt.loc["selected"]
    gross = strategy_metrics(rep.backtest_daily["selected"]["gross"])["cagr"]
    matched = [n for n in ("equal_weight_matched", "market_matched") if n in bt.index]
    best_matched = max((bt.loc[n, "cagr"] for n in matched), default=float("nan"))
    years = rep.yearly.loc["selected"].dropna()
    c = rep.concentration or {}
    row = {
        "exp": key, "change": desc,
        "cagr": s["cagr"], "gross_cagr": gross, "sharpe": s["sharpe"], "mdd": s["mdd"],
        "turnover_ann": s.get("turnover_ann", float("nan")), "exposure": s.get("exposure"),
        "matched_cagr": best_matched,
        "ew_sharpe": bt.loc["equal_weight", "sharpe"],
        "top2_share": c.get("top2_code_share"), "top_month_share": c.get("top_month_share"),
        "dsr": (rep.dsr or {}).get("dsr"), "pbo": rep.pbo,
        "years_positive": f"{int((years > 0).sum())}/{len(years)}",
        "yearly": " ".join(f"{i.year if hasattr(i, 'year') else i}:{v:+.1%}"
                           for i, v in years.items()),
        "selected_models": " ".join(rep.selection["selected"].astype(str)),
        "promotion_fail": int((rep.promotion["result"] == "미통과").sum()),
    }
    row["turnover_ok"] = bool(row["turnover_ann"] <= 5)
    row["net_cagr_ok"] = bool(row["cagr"] > 0)
    row["beats_matched"] = bool(pd.notna(best_matched) and row["cagr"] > best_matched)
    row["concentration_ok"] = bool(pd.notna(row["top2_share"]) and row["top2_share"] < 0.6)
    row["goals_met"] = f"{sum(row[g] for g in GOALS)}/{len(GOALS)}"
    return row


def _cut(df, before):
    return None if df is None else df[pd.to_datetime(df["date"]) < before].reset_index(drop=True)


def _print_table(df):
    cols = ["exp", "change", "cagr", "gross_cagr", "sharpe", "mdd", "turnover_ann", "exposure",
            "matched_cagr", "top2_share", "dsr", "pbo", "years_positive", "goals_met"]
    show = df[[c for c in cols if c in df]].copy()
    for c in ("cagr", "gross_cagr", "mdd", "matched_cagr"):
        show[c] = show[c].map(lambda x: "-" if pd.isna(x) else f"{x:+.1%}")
    for c in ("exposure", "top2_share"):
        show[c] = show[c].map(lambda x: "-" if pd.isna(x) else f"{x:.0%}")
    for c in ("sharpe", "turnover_ann", "dsr", "pbo"):
        show[c] = show[c].map(lambda x: "-" if pd.isna(x) else f"{x:.2f}")
    print(show.to_string(index=False))


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = build_parser("매매 규칙 실험 (한 번에 하나씩, holdout 분리)")
    ap.set_defaults(out="data/experiments", test_years=None)
    ap.add_argument("--holdout-year", type=int,
                    help="끝까지 남겨 둘 연도 (기본: 데이터의 마지막 연도)")
    ap.add_argument("--only", nargs="+", choices=list(EXPERIMENTS), help="이 실험만 돌린다")
    ap.add_argument("--final", choices=list(EXPERIMENTS),
                    help="연구가 끝난 뒤 고른 실험 하나를 holdout 연도로 한 번 확인한다")
    ap.add_argument("--force", action="store_true", help="holdout 을 이미 본 뒤에도 다시 돌린다")
    a = ap.parse_args(argv)

    a.test_years = a.test_years or [2022, 2023, 2024]     # load_inputs 의 데모 보정용
    panel, market, events, universe, suspensions, sectors = load_inputs(a)
    last_year = int(pd.to_datetime(panel["date"]).dt.year.max())
    holdout = a.holdout_year or last_year
    research = [y for y in (ap.parse_args(argv).test_years or
                            [holdout - 3, holdout - 2, holdout - 1]) if y < holdout]
    if not research:
        raise SystemExit("holdout 연도 앞에 연구용 test 연도가 없습니다.")
    root = Path(a.out)
    root.mkdir(parents=True, exist_ok=True)
    print(f"연구 test 연도 {research}, holdout {holdout} (연구 단계에서는 {holdout}년 데이터를 읽지 않음)")

    if a.final:
        hf = root / "holdout.csv"
        if hf.exists() and not a.force:
            raise SystemExit(f"holdout 을 이미 확인했습니다 ({hf}). holdout 을 여러 번 보면 "
                             "그것도 선택에 쓴 셈이 됩니다. 정말 다시 보려면 --force.")
        desc, ov = EXPERIMENTS[a.final]
        b = _apply(a, ov)
        b.test_years = [holdout]
        cfg = make_config(b, count_trials(root))
        rep = run(panel, cfg, market=market, events=events, universe=universe,
                  suspensions=suspensions, sectors=sectors)
        rep.save(root / f"holdout_{a.final}")
        rep._log_trial(root)
        row = _row(a.final, desc, rep)
        row["holdout_year"] = holdout
        pd.DataFrame([row]).to_csv(hf, mode="a", header=not hf.exists(), index=False,
                                   encoding="utf-8-sig")
        res = root / "experiments.csv"
        if res.exists():
            prev = pd.read_csv(res, encoding="utf-8-sig")
            prev = prev[prev["exp"] == a.final]
            if len(prev):
                p = prev.iloc[-1]
                print(f"\n연구 구간: CAGR {p['cagr']:+.1%}, Sharpe {p['sharpe']:.2f}, "
                      f"회전율 {p['turnover_ann']:.1f}배")
        print(f"holdout {holdout}: CAGR {row['cagr']:+.1%}, Sharpe {row['sharpe']:.2f}, "
              f"회전율 {row['turnover_ann']:.1f}배, 노출도 맞춘 기준선 {row['matched_cagr']:+.1%}")
        print(f"결과: {hf}")
        return 0

    start = pd.Timestamp(f"{holdout}-01-01")
    panel_r, market_r = _cut(panel, start), _cut(market, start)
    rows = []
    for key in (a.only or list(EXPERIMENTS)):
        desc, ov = EXPERIMENTS[key]
        b = _apply(a, ov)
        b.test_years = research
        cfg = make_config(b, count_trials(root))
        print(f"\n━━━ 실험 {key}: {desc} ━━━")
        rep = run(panel_r, cfg, market=market_r, events=events, universe=universe,
                  suspensions=suspensions, sectors=sectors, log=lambda *_: None)
        rep.save(root / f"exp_{key}")
        rep._log_trial(root)
        row = _row(key, desc, rep)
        rows.append(row)
        print(f"  CAGR {row['cagr']:+.1%} (비용 전 {row['gross_cagr']:+.1%}), "
              f"Sharpe {row['sharpe']:.2f}, MDD {row['mdd']:.1%}, 회전율 {row['turnover_ann']:.1f}배, "
              f"평균 비중 {row['exposure']:.0%}, 목표 {row['goals_met']}")

    df = pd.DataFrame(rows)
    df.insert(0, "run_at", pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"))
    res = root / "experiments.csv"
    if res.exists():
        try:
            df = pd.concat([pd.read_csv(res, encoding="utf-8-sig"), df], ignore_index=True)
        except Exception:  # noqa: BLE001
            pass
    df.to_csv(res, index=False, encoding="utf-8-sig")
    print("\n═══ 실험 비교 (연구 구간, 비용 차감) ═══")
    _print_table(pd.DataFrame(rows))
    print("\n목표: 회전율 ≤ 5배, 비용 후 CAGR > 0, 노출도 맞춘 기준선보다 CAGR 높음, 상위 2종목 < 60%")
    print("Sharpe 는 비중을 줄여도 같다. 평균 비중이 낮은 실험은 CAGR·MDD 를 matched_cagr 와 비교한다.")
    print(f"결과 저장: {res}")
    print(f"연구를 마친 뒤 실험 하나만 골라 holdout 확인: python run_experiments.py ... --final <실험>")
    return 0


if __name__ == "__main__":
    sys.exit(main())
