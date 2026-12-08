"""
Walk-forward 파이프라인 (nested: 선택은 validation, 평가는 손대지 않은 test)

각 fold 마다
  1. train 으로 모델 학습, val 로 정규화 강도·조기종료를 정한다
  2. val 예측으로 모델별 매수 임계값을 정하고, val Sharpe(비용 차감)가 가장 높은 모델을 고른다
  3. 고른 모델·임계값을 그대로 test 구간에 적용한다
test 결과는 어떤 선택에도 쓰지 않는다. 'selected' 행이 이렇게 만든 전략의 성과이고,
모델별 test 성과는 참고용이다 (그중 가장 좋은 것을 고르면 다시 과최적화가 된다).

체결: 기본은 t일 종가 신호 → t+1일 시가 체결 (targets.py 참고)
"""
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from . import models as M
from .backtest import (COST_SCENARIOS, BacktestConfig, CostModel, cost_sensitivity,
                       run_backtest, select_threshold)
from .data import align_events, in_intervals, survivorship_warning
from .freeze import FrozenModel
from .features import (add_cross_section_features, add_market_features, add_sector_features,
                       build_features, market_state)
from .metrics import (calibration_table, classification_metrics, concentration, deflated_sharpe,
                      market_regimes, monthly_table, pbo_cscv, period_returns, rank_ic,
                      regime_table, regression_metrics, strategy_metrics, vol_metrics)
from .splits import walk_forward
from .targets import build_execution, build_targets, purge_length

EXEC_COLS = ["can_buy", "can_sell", "adv", "investable"]
REGIME_COLS = ["mkt_risk_off", "mkt_vol_spike"]   # 백테스트 시장 국면 필터용 (t일 종가 기준)
FROZEN_FILE = "frozen_model.json"   # paper_trade.py 가 읽는 고정 모델


@dataclass
class PipelineConfig:
    test_years: tuple = (2022, 2023, 2024)
    first_train_year: int = None
    mode: str = "expanding"
    train_window: int = 6
    models: tuple = ("naive", "momentum", "reversal", "logit", "lgbm", "gru")
    seeds: tuple = (0, 1, 2)
    label_cost: float = None          # None → 왕복 거래비용
    label_margin: float = 0.0         # 라벨 기준에 더할 안전 마진 (예: 0.005 = 비용 + 0.5%)
    hold_gap_q: float = 0.0           # 보유 유지 기준 = 매수 기준 분위수 - hold_gap_q (예: 0.1)
    execution: str = "open"           # "open" = 다음날 시가 체결, "close" = 같은 봉 종가 체결(비교용)
    horizon: int = 5                  # 예측 기간(거래일): 다음 horizon 일 보유 수익의 상승 여부를 맞힌다
    rebalance_grid: tuple = (1, 5, 10)  # 리밸런싱 주기 후보 — fold 마다 val 로 고른다
    backtest: BacktestConfig = field(default_factory=BacktestConfig)
    quantile_grid: tuple = (0.5, 0.6, 0.7, 0.8, 0.9)
    n_prior_trials: int = 0           # 같은 결과 폴더에서 이전에 돌린 횟수 → Deflated Sharpe 보정


def build_dataset(panel, market=None, events=None, label_cost=0.0, execution="open",
                  universe=None, suspensions=None, horizon=1, sectors=None):
    feats = build_features(panel)
    if market is not None:
        feats = add_market_features(panel, feats, market)
    if panel["code"].nunique() >= 3:
        feats = add_cross_section_features(panel, feats)
    if sectors is not None:
        feats = add_sector_features(panel, feats, sectors)
    if events is not None:
        feats = pd.concat([feats, align_events(panel, events)], axis=1)
    tg = build_targets(panel, label_cost, execution, horizon)
    ex = build_execution(panel, execution, halted=in_intervals(panel, suspensions))
    ex["investable"] = in_intervals(panel, universe) if universe is not None else True
    ex = pd.concat([ex, market_state(panel, market)], axis=1)
    cols = EXEC_COLS + REGIME_COLS
    if sectors is not None:
        ex["sector"] = panel["code"].astype(str).map(
            sectors.set_index("code")["sector"].astype(str)).fillna("기타")
        cols = cols + ["sector"]
    feats = feats.replace([np.inf, -np.inf], np.nan)
    keep = feats.notna().all(axis=1).to_numpy()
    meta = pd.concat([panel.loc[keep, ["date", "code"]], ex.loc[keep, cols]], axis=1)
    meta = meta.reset_index(drop=True)
    tg = tg.loc[keep].reset_index(drop=True)
    ds = M.Dataset(
        X=feats.loc[keep].to_numpy(dtype=float), feature_names=list(feats.columns),
        y_dir=tg["fwd_dir"].to_numpy(float), y_ret=tg["fwd_ret_h"].to_numpy(float),
        y_vol=tg["fwd_vol_5"].to_numpy(float), code=meta["code"].to_numpy(),
        date=meta["date"].to_numpy(), y_hold=tg["fwd_ret_1"].to_numpy(float))
    return ds, meta


def _fit_predict(cls, ds, fold, seeds):
    """확률적 모델은 seed 별로 학습해 평균(seed 앙상블)하고, seed 별 test AUC 도 남긴다."""
    seeds = seeds if cls.stochastic else (None,)
    vals, tests, seed_aucs, fitted = [], [], [], []
    for s in seeds:
        m = cls(seed=s) if s is not None else cls()
        m.fit(ds, fold.train_idx, fold.val_idx)
        vals.append(m.predict(ds, fold.val_idx))
        tests.append(m.predict(ds, fold.test_idx))
        y = ds.y_dir[fold.test_idx]
        ok = ~np.isnan(y)
        if cls.kind == "prob":
            seed_aucs.append(classification_metrics(y[ok], tests[-1][ok])["auc"])
        fitted.append(m)
    return np.mean(vals, axis=0), np.mean(tests, axis=0), seed_aucs, fitted


def _signal_frame(meta, idx, score, ds, vol_hat, hold_score=None):
    f = meta.iloc[idx].reset_index(drop=True)
    f["score"] = score
    if hold_score is not None:
        f["hold_score"] = hold_score
    f["fwd_ret_1"] = ds.y_hold[idx]
    f["vol_hat"] = vol_hat
    return f


def _market_daily(market, dates, execution):
    """시장 ETF 보유 수익률 (종가 기준). open 체결이면 하루 늦춰 보유 구간에 맞춘다 (근사)."""
    if market is None:
        return None
    m = market.set_index("date")["mkt_close"].sort_index()
    r = m.pct_change().shift(-2 if execution == "open" else -1)
    return r.reindex(pd.DatetimeIndex(dates)).fillna(0.0)


def run(panel, cfg=None, market=None, events=None, universe=None, suspensions=None, log=print,
        sectors=None):
    cfg = cfg or PipelineConfig()
    c = cfg.backtest.cost
    label_cost = (cfg.label_cost if cfg.label_cost is not None
                  else 2 * (c.fee + c.slippage) + c.tax) + cfg.label_margin
    ds, meta = build_dataset(panel, market, events, label_cost, cfg.execution, universe,
                             suspensions, cfg.horizon, sectors)
    folds = walk_forward(ds.date, cfg.test_years, cfg.first_train_year, cfg.mode,
                         cfg.train_window, purge=purge_length(cfg.horizon, cfg.execution))
    if not folds:
        raise ValueError("유효한 fold 가 없습니다. test_years 와 데이터 기간을 확인하세요.")
    exec_label = "t+1일 시가 체결" if cfg.execution == "open" else "t일 종가 체결(같은 봉, 비교용)"
    log(f"데이터: {len(ds.X):,}행, 종목 {meta['code'].nunique()}개, feature {len(ds.feature_names)}개, "
        f"예측 기간 {cfg.horizon}일, 상승 라벨 기준 > {label_cost:.4f}, {exec_label}")
    warnings = []
    w = survivorship_warning(panel, universe)
    if w:
        warnings.append(w)
        log("경고: " + w)

    dir_models = [M.DIRECTION_MODELS[n] for n in cfg.models if n in M.DIRECTION_MODELS]
    skipped = [m.name for m in dir_models if not m.available()]
    dir_models = [m for m in dir_models if m.available()]
    if skipped:
        log(f"설치되지 않아 건너뜀: {', '.join(skipped)}")

    fold_rows, vol_rows, ret_rows, seed_rows = [], [], [], []
    oos, signals = [], {}
    importances = {}
    fitted = {}          # 마지막 fold 의 학습 모델 — 고정 모델(paper trading)로 저장
    for fold in folds:
        fitted = {}
        log(f"\n[{fold.name}] train {fold.train_years[0]}~{fold.train_years[1]} "
            f"({len(fold.train_idx):,}) | val {fold.val_year} ({len(fold.val_idx):,}) | "
            f"test {fold.test_year} ({len(fold.test_idx):,})")
        te = fold.test_idx
        frame = meta.iloc[te][["date", "code"]].copy()
        frame["fold"] = fold.name
        frame["fwd_ret_1"], frame["fwd_ret_h"] = ds.y_hold[te], ds.y_ret[te]
        frame["fwd_dir"], frame["fwd_vol_5"] = ds.y_dir[te], ds.y_vol[te]

        # 변동성: 포지션 크기 결정에도 쓰므로 먼저 학습
        vol_val, vol_test = {}, {}
        for cls in M.VOL_MODELS.values():
            m = cls().fit(ds, fold.train_idx, fold.val_idx)
            vol_val[cls.name], vol_test[cls.name] = m.predict(ds, fold.val_idx), m.predict(ds, te)
            fitted[cls.name] = [m]
            frame[f"vol_{cls.name}"] = vol_test[cls.name]
            vol_rows.append({"fold": fold.name, "model": cls.name,
                             **vol_metrics(ds.y_vol[te], vol_test[cls.name], ds.y_hold[te])})
        vh_val, vh_test = vol_val["har_vol"], vol_test["har_vol"]

        # 수익률 회귀
        for cls in M.RETURN_MODELS.values():
            m = cls().fit(ds, fold.train_idx, fold.val_idx)
            pv, pt = m.predict(ds, fold.val_idx), m.predict(ds, te)
            fitted[cls.name] = [m]
            frame[f"score_{cls.name}"] = pt
            ok = ~np.isnan(ds.y_ret[te])
            ret_rows.append({"fold": fold.name, "model": cls.name,
                             **regression_metrics(ds.y_ret[te][ok], pt[ok]),
                             **rank_ic(pt, ds.y_ret[te], ds.date[te])})
            signals.setdefault(cls.name, []).append((fold, pv, pt, vh_val, vh_test))

        # 방향(상승확률)
        probs_val, probs_test = {}, {}
        for cls in dir_models:
            pv, pt, seed_aucs, ms = _fit_predict(cls, ds, fold, cfg.seeds)
            fitted[cls.name] = ms
            last = ms[-1]
            probs_val[cls.name], probs_test[cls.name] = pv, pt
            if cls.stochastic and len(seed_aucs) > 1:
                seed_rows.append({"fold": fold.name, "model": cls.name,
                                  "auc_mean": float(np.mean(seed_aucs)),
                                  "auc_std": float(np.std(seed_aucs))})
            if hasattr(last, "importance"):
                importances.setdefault(cls.name, []).append(last.importance(ds))
            elif hasattr(last, "coefficients"):
                importances.setdefault(cls.name, []).append(last.coefficients(ds))
        learned = [n for n in probs_test if n not in M.BASELINE_MODELS]
        if len(learned) >= 2:
            probs_val["ensemble"] = np.mean([probs_val[n] for n in learned], axis=0)
            probs_test["ensemble"] = np.mean([probs_test[n] for n in learned], axis=0)

        y = ds.y_dir[te]
        ok = ~np.isnan(y)
        for name, pt in probs_test.items():
            frame[f"score_{name}"] = pt
            row = {"fold": fold.name, "model": name,
                   # 라벨 기준이 '비용 초과 상승'이라 상승 비율이 0.5 보다 낮다.
                   # accuracy/F1 의 분류 기준은 val 예측 중앙값으로 둔다.
                   **classification_metrics(y[ok], pt[ok], float(np.median(probs_val[name]))),
                   **rank_ic(pt, ds.y_ret[te], ds.date[te])}
            fold_rows.append(row)
            signals.setdefault(name, []).append((fold, probs_val[name], pt, vh_val, vh_test))
            log(f"  {name:10s} AUC {row['auc']:.3f}  acc {row['accuracy']:.3f}  "
                f"IC {row['ic_mean']:+.3f}")
        oos.append(frame)

    # ── 백테스트: fold 마다 val 로 임계값·모델을 고르고 test 에 그대로 적용 ──────────
    bcfg = cfg.backtest.with_(threshold=0.0)
    test_sigs, thresholds = {}, []
    by_fold = {}
    for name, items in signals.items():
        parts = []
        for fold, pv, pt, vh_val, vh_test in items:
            val_sig = _signal_frame(meta, fold.val_idx, pv, ds, vh_val)
            if np.ptp(pv) < 1e-12:      # 상수 예측(naive) → 항상 보유 = buy & hold
                th = hth = -np.inf
                rb, val_sharpe = None, -np.inf
                for r in cfg.rebalance_grid:   # 항상 보유도 비중 조정 주기는 val 로 고른다
                    sh = run_backtest(val_sig.assign(score=1.0),
                                      bcfg.with_(rebalance_every=r))["metrics"]["sharpe"]
                    if sh > val_sharpe:
                        rb, val_sharpe = r, sh
            else:
                grid = [float(np.quantile(pv, q)) for q in cfg.quantile_grid]
                hgrid = [float(np.quantile(pv, max(q - cfg.hold_gap_q, 0.0)))
                         for q in cfg.quantile_grid]
                th, hth, rb, val_sharpe = select_threshold(val_sig, cfg.backtest, grid,
                                                           rebalance_grid=cfg.rebalance_grid,
                                                           hold_grid=hgrid)
            thresholds.append({"fold": fold.name, "model": name, "threshold": th,
                               "hold_threshold": hth, "rebalance": rb, "val_sharpe": val_sharpe})
            ts = _signal_frame(meta, fold.test_idx, pt - th, ds, vh_test, pt - hth)
            ts["rebalance"] = rb
            parts.append(ts)
            by_fold.setdefault(fold.name, {})[name] = (val_sharpe, ts)
        test_sigs[name] = pd.concat(parts, ignore_index=True)

    selection, sel_parts = [], []
    for fold in folds:
        cands = by_fold[fold.name]
        pick = max(cands, key=lambda n: cands[n][0])
        rb = int(cands[pick][1]["rebalance"].iloc[0])
        selection.append({"fold": fold.name, "test_year": fold.test_year, "selected": pick,
                          "rebalance": rb, "val_sharpe": cands[pick][0]})
        sel_parts.append(cands[pick][1])
        log(f"[{fold.name}] val 기준 선택: {pick}, {rb}일마다 리밸런싱 "
            f"(val Sharpe {cands[pick][0]:.2f})")
    test_sigs = {"selected": pd.concat(sel_parts, ignore_index=True), **test_sigs}

    bt, bt_daily, contribs = {}, {}, {}
    for name, sig in test_sigs.items():
        res = run_backtest(sig, bcfg)
        bt[name], bt_daily[name], contribs[name] = res["metrics"], res["daily"], res["contrib"]
    bench_daily = res["bench_daily"]
    benchmark = res["benchmark"]
    dates = bench_daily.index
    mkt_daily = _market_daily(market, dates, cfg.execution)

    # 기준선 행: 현금, 동일가중 보유, 시장 ETF 보유 (모두 비용 미반영)
    # *_matched = 전략의 평균 투자 비중만큼만 보유하고 나머지는 현금 (노출도를 맞춘 비교)
    expo = float(bt["selected"].get("exposure", 1.0))
    base = {"cash": pd.Series(0.0, index=dates), "equal_weight": bench_daily,
            "equal_weight_matched": expo * bench_daily}
    if mkt_daily is not None:
        base["market"] = mkt_daily
        base["market_matched"] = expo * mkt_daily
    for name, r in base.items():
        bt[name] = strategy_metrics(r)
        e = 0.0 if name == "cash" else (expo if name.endswith("_matched") else 1.0)
        bt[name]["exposure"] = e
        bt_daily[name] = pd.DataFrame({"gross": r, "cost": 0.0, "net": r, "turnover": 0.0,
                                       "exposure": e})
    for n in bt:
        if n not in ("cash", "equal_weight"):
            bt[n]["excess_cagr"] = bt[n]["cagr"] - benchmark["cagr"]

    sens = cost_sensitivity(test_sigs["selected"], bcfg)

    # ── 검증: 연도·월·국면·집중도·과최적화 ─────────────────────────────────
    sel_net = bt_daily["selected"]["net"]
    yearly = pd.DataFrame({n: period_returns(bt_daily[n]["net"], "Y")
                           for n in ["selected", *signals, *base]}).T
    # 국면은 그날까지 실현된 시장 수익으로만 판정한다. 보유 수익 시계열은 앞으로 당겨져 있으므로
    # (open 체결: t+1→t+2) 그만큼 뒤로 밀어 과거 수익으로 바꾼다.
    lag = 2 if cfg.execution == "open" else 1
    regimes = market_regimes((mkt_daily if mkt_daily is not None else bench_daily).shift(lag))
    reg_tab = regime_table({"selected": sel_net, "equal_weight": bench_daily,
                            **({"market": mkt_daily} if mkt_daily is not None else {})}, regimes)
    conc = concentration(contribs["selected"], sel_net)
    cand_names = list(signals)
    cand_daily = pd.DataFrame({n: bt_daily[n]["net"] for n in cand_names})
    trial_sr = [r.mean() / r.std(ddof=1) for _, r in cand_daily.items() if r.std(ddof=1) > 0]
    # 임계값 격자는 서로 강하게 상관돼 독립 시험으로 세지 않는다
    n_trials = len(cand_names) + cfg.n_prior_trials
    dsr = deflated_sharpe(sel_net, trial_sr, n_trials)
    pbo = pbo_cscv(cand_daily)

    rep = Report(
        fold_metrics=pd.DataFrame(fold_rows), ret_metrics=pd.DataFrame(ret_rows),
        vol_metrics=pd.DataFrame(vol_rows), seed_metrics=pd.DataFrame(seed_rows),
        backtest=pd.DataFrame(bt).T, benchmark=benchmark, backtest_daily=bt_daily,
        thresholds=pd.DataFrame(thresholds), cost_sensitivity=sens, best_model="selected",
        predictions=pd.concat(oos, ignore_index=True), importances=importances,
        feature_names=ds.feature_names, selection=pd.DataFrame(selection), yearly=yearly,
        monthly=monthly_table(sel_net), regimes=reg_tab, concentration=conc, dsr=dsr, pbo=pbo,
        warnings=warnings, execution=cfg.execution, universe_given=universe is not None,
        horizon=cfg.horizon, rebalance_grid=tuple(cfg.rebalance_grid),
        no_trade_band=cfg.backtest.no_trade_band, settings=_settings(cfg, label_cost))
    rep.promotion = promotion_checklist(rep)
    try:
        rep.frozen = _freeze(folds[-1], selection[-1], thresholds, fitted, learned, test_sigs,
                             ds, cfg, label_cost)
    except Exception as e:  # noqa: BLE001 — 고정 모델 저장 실패가 연구 결과를 막지 않게
        rep.frozen = None
        log(f"경고: 고정 모델을 만들지 못했습니다 ({e})")
    return rep


def _settings(cfg, label_cost):
    """보고서·실험 기록에 남길 매매 규칙"""
    b = cfg.backtest
    return {"horizon": cfg.horizon, "rebalance_grid": " ".join(map(str, cfg.rebalance_grid)),
            "label_cost": round(label_cost, 5), "label_margin": cfg.label_margin,
            "hold_gap_q": cfg.hold_gap_q, "no_trade_band": b.no_trade_band,
            "min_hold_days": b.min_hold_days, "top_frac": b.top_frac, "hold_gap": b.hold_gap,
            "max_positions": b.max_positions, "max_weight": b.max_weight, "max_gross": b.max_gross,
            "regime_filter": b.regime_filter, "regime_scale": b.regime_scale,
            "max_sector_weight": b.max_sector_weight}


def _freeze(fold, sel, thresholds, fitted, learned, test_sigs, ds, cfg, label_cost):
    """마지막 fold 에서 val 로 고른 모델·임계값을 paper trading 용으로 묶는다."""
    name = sel["selected"]
    th = next(r["threshold"] for r in thresholds
              if r["fold"] == fold.name and r["model"] == name)
    members = {n: fitted[n] for n in learned} if name == "ensemble" else {name: fitted[name]}
    # 백테스트 vol sizing 의 분모 = test 구간 신호의 종목 수
    n_codes = int(test_sigs[name]["code"].nunique())
    test_codes = np.unique(ds.code[fold.test_idx])
    return FrozenModel(
        name=name, members=members, vol_model=fitted["har_vol"][0], threshold=float(th),
        # val 로 고른 리밸런싱 주기를 그대로 고정한다 (무거래 구간은 cfg.backtest 에 들어 있다)
        backtest=cfg.backtest.with_(threshold=0.0, rebalance_every=int(sel.get("rebalance") or 1)),
        feature_names=list(ds.feature_names),
        label_cost=float(label_cost), execution=cfg.execution, n_codes=n_codes,
        codes=[str(c) for c in test_codes],
        fold={"name": fold.name, "train_years": list(fold.train_years),
              "val_year": fold.val_year, "test_year": fold.test_year},
        val_sharpe=float(sel["val_sharpe"]),
        created_at=pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"))


# ---------------------------------------------------------------------------
# 실거래 승격 기준
# ---------------------------------------------------------------------------
def promotion_checklist(rep):
    """
    사전에 정한 기준. 하나라도 통과하지 못하면 paper trading 으로 넘어가지 않는다.
    Sharpe·CAGR 의 보편적 합격선은 없으므로 기준선 대비 비교와 안정성 위주로 본다.
    """
    bt = rep.backtest
    s = bt.loc["selected"]
    ew = bt.loc["equal_weight"]
    sens = rep.cost_sensitivity.set_index("cost_x")
    years = rep.yearly.loc["selected"].dropna()
    rows = []

    def add(name, value, rule, ok):
        res = "확인 필요" if ok is None else ("통과" if bool(ok) else "미통과")
        rows.append({"criterion": name, "value": value, "rule": rule, "result": res})

    add("체결 시점", "t+1일 시가" if rep.execution == "open" else "t일 종가(같은 봉)",
        "다음날 시가 체결로 검증", rep.execution == "open")
    add("유니버스", "지정함" if rep.universe_given else "지정 안 함",
        "상장폐지·당시 구성종목 포함 (point-in-time)", True if rep.universe_given else None)
    add("test 순수익", f"{s['total_return']:+.2%}", "> 0 (비용 차감, val 로만 선택)",
        s["total_return"] > 0)
    add("기준선 대비", f"Sharpe {s['sharpe']:.2f} / 동일가중 {ew['sharpe']:.2f}",
        "동일가중 보유보다 Sharpe 높음", s["sharpe"] > ew["sharpe"])
    matched = [n for n in ("equal_weight_matched", "market_matched") if n in bt.index]
    if matched:
        best = max(matched, key=lambda n: bt.loc[n, "cagr"])
        add("노출도 맞춘 기준선", f"CAGR {s['cagr']:+.2%} / {best} {bt.loc[best, 'cagr']:+.2%} "
            f"(평균 비중 {s.get('exposure', float('nan')):.0%})",
            "같은 평균 비중의 동일가중·시장 보유보다 CAGR 높음",
            all(s["cagr"] > bt.loc[n, "cagr"] for n in matched))
    if "turnover_ann" in s:
        add("회전율", f"연 {s['turnover_ann']:.1f}배", "≤ 5배", s["turnover_ann"] <= 5)
    for k in (1.5, 2):
        if k in sens.index:
            v = sens.loc[k, "cagr"]
            add(f"비용 {k:g}배", f"CAGR {v:+.2%}", "> 0", v > 0)
    add("연도별 성과", f"{(years > 0).sum()}/{len(years)}년 양수", "모든 test 연도 양수",
        len(years) > 0 and bool((years > 0).all()))
    reg = rep.regimes
    if len(reg):
        r = reg[reg["strategy"] == "selected"]
        worst = r["worst_day"].min() if len(r) else float("nan")
        add("시장국면", ", ".join(f"{x.regime} {x.ann_return:+.1%}" for x in r.itertuples()),
            "하락장 연환산 손실이 동일가중보다 작음",
            _regime_ok(reg) if len(r) else None)
    c = rep.concentration
    add("종목 집중도", f"상위 2종목 {c['top2_code_share']:.0%} ({c['top_codes']})",
        "상위 2종목 기여 < 60%",
        None if pd.isna(c["top2_code_share"]) else c["top2_code_share"] < 0.6)
    add("월 집중도", "-" if pd.isna(c["top_month_share"]) else f"최고 한 달 {c['top_month_share']:.0%}",
        "최고 한 달 < 전체 월수익 합의 30%",
        None if pd.isna(c["top_month_share"]) else c["top_month_share"] < 0.3)
    add("MDD", f"{s['mdd']:.1%} / 동일가중 {ew['mdd']:.1%}",
        "동일가중보다 MDD 작거나 Sharpe 높음", s["mdd"] > ew["mdd"] or s["sharpe"] > ew["sharpe"])
    d = rep.dsr
    add("Deflated Sharpe", "-" if pd.isna(d["dsr"]) else
        f"{d['dsr']:.2f} (시험 {d['n_trials']}회, 우연 기대 Sharpe {d['sr0_ann']:.2f})",
        "≥ 0.95", None if pd.isna(d["dsr"]) else d["dsr"] >= 0.95)
    add("PBO", "-" if pd.isna(rep.pbo) else f"{rep.pbo:.2f}", "< 0.5 (모델 선택이 의미 있음)",
        None if pd.isna(rep.pbo) else rep.pbo < 0.5)
    add("paper trading", "-", "신호 시각·체결·슬리피지가 백테스트와 허용 범위 이내", None)
    return pd.DataFrame(rows)


def _regime_ok(reg):
    def ann(strat, regime):
        x = reg[(reg["strategy"] == strat) & (reg["regime"] == regime)]["ann_return"]
        return float(x.iloc[0]) if len(x) else None
    s, b = ann("selected", "하락장"), ann("equal_weight", "하락장")
    if s is None or b is None:
        return None
    return s > b


@dataclass
class Report:
    fold_metrics: pd.DataFrame
    ret_metrics: pd.DataFrame
    vol_metrics: pd.DataFrame
    seed_metrics: pd.DataFrame
    backtest: pd.DataFrame
    benchmark: dict
    backtest_daily: dict
    thresholds: pd.DataFrame
    cost_sensitivity: pd.DataFrame
    best_model: str
    predictions: pd.DataFrame
    importances: dict
    feature_names: list
    selection: pd.DataFrame = None
    yearly: pd.DataFrame = None
    monthly: pd.DataFrame = None
    regimes: pd.DataFrame = None
    concentration: dict = None
    dsr: dict = None
    pbo: float = float("nan")
    warnings: list = field(default_factory=list)
    execution: str = "open"
    universe_given: bool = False
    promotion: pd.DataFrame = None
    horizon: int = 1
    rebalance_grid: tuple = (1,)
    no_trade_band: float = 0.0
    frozen: FrozenModel = None
    settings: dict = field(default_factory=dict)

    def calibration(self, model):
        p = self.predictions.dropna(subset=["fwd_dir"])
        return calibration_table(p["fwd_dir"], p[f"score_{model}"])

    def text(self):
        fmt = lambda x: f"{x:.4f}" if isinstance(x, float) else str(x)  # noqa: E731
        pct = lambda x: "-" if pd.isna(x) else f"{x:+.1%}"  # noqa: E731
        L = []
        exec_label = "t일 종가 신호 → t+1일 시가 체결" if self.execution == "open" \
            else "t일 종가 신호 → t일 종가 체결 (같은 봉, 실제로는 불가능 — 비교용)"
        L.append(f"체결 가정: {exec_label}")
        L.append(f"예측 기간: 다음 {self.horizon}일 보유 수익 / 리밸런싱 주기 후보: "
                 f"{', '.join(f'{r}일' for r in self.rebalance_grid)} (val 로 선택) / "
                 f"무거래 구간: {self.no_trade_band * 100:.1f}%p")
        st = self.settings or {}
        if st:
            L.append("매매 규칙: " + _settings_text(st))
        for w in self.warnings:
            L.append(f"경고: {w}")

        L.append("\n═══ 0. 실거래 승격 기준 (val 로 고른 전략 'selected' 기준) ═══")
        if self.promotion is not None:
            for r in self.promotion.itertuples():
                L.append(f"  [{r.result:^5s}] {r.criterion}: {r.value}   (기준: {r.rule})")
            n_fail = (self.promotion["result"] == "미통과").sum()
            L.append(f"  → 미통과 {n_fail}개. 미통과가 하나라도 있으면 paper trading 으로 넘어가지 않는다.")
        if self.frozen is not None:
            L.append(f"  paper trading 용 {self.frozen.summary()} → {FROZEN_FILE}")

        L.append("\n═══ 1. 상승확률 예측 (out-of-sample, fold 평균) ═══")
        cols = ["auc", "accuracy", "f1", "brier", "logloss", "ic_mean", "ic_t"]
        L.append(self.fold_metrics.groupby("model", sort=False)[cols].mean()
                 .to_string(float_format=fmt))
        L.append("\nAUC 0.5 = 무작위. naive 대비 brier/logloss 가 낮아야 정보가 있는 것이다.")
        ic = self.fold_metrics.pivot(index="model", columns="fold", values="ic_mean")
        L.append("\n── fold 별 rank IC (안정성) ──")
        L.append(ic.to_string(float_format=fmt))
        if len(self.seed_metrics):
            L.append("\n── seed 별 AUC (재현성) ──")
            L.append(self.seed_metrics.to_string(index=False, float_format=fmt))

        L.append(f"\n═══ 2. 다음 {self.horizon}일 로그수익률 예측 ═══")
        L.append(self.ret_metrics.drop(columns=["ic_type"]).to_string(index=False, float_format=fmt))
        L.append("mae/rmse 가 *_zero(0 예측) 보다 작아야 의미가 있다.")

        L.append("\n═══ 3. 다음 5일 변동성 예측 ═══")
        L.append(self.vol_metrics.groupby("model", sort=False)[["rmse", "qlike", "coverage90"]]
                 .mean().to_string(float_format=fmt))
        L.append("coverage90 은 ±1.645σ 구간이 다음날 수익률을 담은 비율 (목표 0.90).")

        L.append("\n═══ 4. 모델 선택 (validation 기준, test 는 보지 않음) ═══")
        if self.selection is not None:
            L.append(self.selection.to_string(index=False, float_format=fmt))
            freq = self.selection["selected"].value_counts()
            L.append("선택 빈도: " + ", ".join(f"{k} {v}회" for k, v in freq.items()))

        L.append("\n═══ 5. 비용 차감 백테스트 (test 구간 연결) ═══")
        cols = ["cagr", "sharpe", "sortino", "mdd", "calmar", "max_dd_days", "ann_vol", "exposure",
                "hit_ratio", "payoff", "expectancy_bps", "turnover_ann", "rebalances",
                "breakeven_cost_bps",
                "excess_cagr"]
        L.append(self.backtest[[c for c in cols if c in self.backtest]].astype(float)
                 .to_string(float_format=fmt))
        L.append("selected = fold 마다 val 로 고른 모델의 test 성과 (이 행만 '검증된' 성과다).\n"
                 "나머지 모델 행은 참고용이다. 그중 가장 좋은 것을 고르면 test 로 선택한 셈이 된다.\n"
                 "cash = 현금, equal_weight = 투자 가능 종목 동일가중 보유, market = 시장 ETF 보유 "
                 "(셋 다 비용 미반영). max_dd_days = 가장 긴 손실 기간(거래일).\n"
                 "*_matched = selected 의 평균 투자 비중만큼만 보유하고 나머지는 현금. "
                 "Sharpe 는 비중을 줄여도 같으므로 CAGR·MDD 를 이 행과 비교한다.")

        L.append("\n── 거래비용 시나리오: selected ──")
        L.append(self.cost_sensitivity.to_string(index=False, float_format=fmt))
        L.append("비용 = 수수료·거래세·스프레드·시장충격. 2배에서 무너지면 실거래 안정성이 낮다.")

        if self.yearly is not None:
            L.append("\n═══ 6. 연도별 수익률 ═══")
            L.append(self.yearly.apply(lambda col: col.map(pct)).to_string())
        if self.monthly is not None and len(self.monthly):
            L.append("\n── 월별 수익률: selected ──")
            L.append(self.monthly.apply(lambda col: col.map(pct)).to_string())
        if self.regimes is not None and len(self.regimes):
            L.append("\n── 시장국면별 (직전 60일 시장 수익 ±5% 기준) ──")
            L.append(self.regimes.to_string(index=False, float_format=fmt))
        if self.concentration:
            c = self.concentration
            L.append(f"\n집중도: 상위 2종목({c['top_codes']}) 기여 {c['top2_code_share']:.0%}, "
                     f"최고 한 달 비중 {c['top_month_share']:.0%}")
        if self.dsr:
            d = self.dsr
            L.append(f"Deflated Sharpe {d['dsr']:.2f} — 시험 {d['n_trials']}회 기준 우연히 나올 "
                     f"최대 Sharpe {d['sr0_ann']:.2f}, 실제 {d['sr_ann']:.2f}")
        L.append(f"PBO {self.pbo:.2f} — val 1등 모델이 이후 중앙값 아래로 떨어질 확률 (0.5 이상이면 선택이 무의미)")

        for name, imps in self.importances.items():
            agg = {}
            for imp in imps:
                for f, v in imp:
                    agg[f] = agg.get(f, 0.0) + abs(v) / len(imps)
            top = sorted(agg.items(), key=lambda kv: -kv[1])[:8]
            L.append(f"\n── {name} 주요 feature: " + ", ".join(f for f, _ in top))
        return "\n".join(L)

    def save(self, out_dir):
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        for old in out.glob("backtest_daily_*.csv"):     # 이전 실행의 모델 파일이 섞이지 않게
            old.unlink()
        self.predictions.to_csv(out / "predictions.csv", index=False)
        self.fold_metrics.to_csv(out / "fold_metrics.csv", index=False)
        self.vol_metrics.to_csv(out / "vol_metrics.csv", index=False)
        self.ret_metrics.to_csv(out / "ret_metrics.csv", index=False)
        self.backtest.to_csv(out / "backtest_summary.csv")
        self.thresholds.to_csv(out / "thresholds.csv", index=False)
        self.cost_sensitivity.to_csv(out / "cost_sensitivity.csv", index=False)
        if self.selection is not None:
            self.selection.to_csv(out / "selection.csv", index=False)
        if self.yearly is not None:
            self.yearly.to_csv(out / "yearly_returns.csv")
        if self.monthly is not None:
            self.monthly.to_csv(out / "monthly_returns.csv")
        if self.regimes is not None:
            self.regimes.to_csv(out / "regimes.csv", index=False)
        if self.promotion is not None:
            self.promotion.to_csv(out / "promotion.csv", index=False)
        for name, d in self.backtest_daily.items():
            d.to_csv(out / f"backtest_daily_{name}.csv")
        (out / "report.txt").write_text(self.text(), encoding="utf-8")
        if self.frozen is not None:
            self.frozen.source = str(out.resolve())
            self.frozen.save(out / FROZEN_FILE)
        self._log_trial(out)
        return out

    def _log_trial(self, out):
        """시험 횟수 기록 — 다음 실행의 Deflated Sharpe 가 이 횟수만큼 더 엄격해진다."""
        s = self.backtest.loc["selected"]
        row = pd.DataFrame([{"run_at": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
                             "execution": self.execution, "horizon": self.horizon,
                             "rebalance_grid": " ".join(map(str, self.rebalance_grid)),
                             "no_trade_band": self.no_trade_band, "sharpe": s["sharpe"],
                             "cagr": s["cagr"], "dsr": (self.dsr or {}).get("dsr"),
                             **{k: v for k, v in (self.settings or {}).items()
                                if k not in ("horizon", "rebalance_grid", "no_trade_band")}}])
        f = out / "trials.csv"
        if f.exists():      # 열이 늘어난 경우에도 기록이 깨지지 않게 다시 쓴다
            try:
                row = pd.concat([pd.read_csv(f), row], ignore_index=True)
            except Exception:  # noqa: BLE001
                pass
        row.to_csv(f, index=False)


def count_trials(out_dir):
    f = Path(out_dir) / "trials.csv"
    if not f.is_file():
        return 0
    try:
        return len(pd.read_csv(f))
    except Exception:  # noqa: BLE001
        return 0


def _settings_text(st):
    parts = [f"라벨 기준 > {st.get('label_cost', 0):.4f}"
             + (f" (안전 마진 {st['label_margin']:.4f} 포함)" if st.get("label_margin") else "")]
    if st.get("top_frac"):
        parts.append(f"순위 선택 상위 {st['top_frac']:.0%}"
                     + (f" (보유 유지 +{st['hold_gap']:.0%})" if st.get("hold_gap") else ""))
    elif st.get("hold_gap_q"):
        parts.append(f"보유 유지 기준 = 매수 분위수 - {st['hold_gap_q']:.2f}")
    if st.get("min_hold_days"):
        parts.append(f"최소 보유 {st['min_hold_days']}일")
    if st.get("max_positions"):
        parts.append(f"최대 {st['max_positions']}종목")
    parts.append(f"종목 상한 {st.get('max_weight', 0):.0%}, 총 비중 상한 {st.get('max_gross', 1):.0%}")
    if st.get("regime_filter"):
        parts.append(f"시장 국면 필터 (20일선 아래 비중 x{st['regime_scale']:g}, 변동성 급등일 신규 매수 중단)")
    if st.get("max_sector_weight"):
        parts.append(f"업종 상한 {st['max_sector_weight']:.0%}")
    return ", ".join(parts)
