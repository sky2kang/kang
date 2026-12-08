"""
Walk-forward 파이프라인

각 fold 마다
  1. train 으로 모델 학습, val 로 정규화 강도·조기종료·매수 임계값 결정
  2. test 구간 예측 (out-of-sample)
그리고 모든 test 구간을 이어 붙여 모델별로 비용 차감 백테스트를 한다.
"""
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from . import models as M
from .backtest import BacktestConfig, CostModel, cost_sensitivity, run_backtest, select_threshold
from .data import align_events
from .features import add_cross_section_features, add_market_features, build_features
from .metrics import (calibration_table, classification_metrics, rank_ic,
                      regression_metrics, vol_metrics)
from .splits import walk_forward
from .targets import HORIZON, build_targets


@dataclass
class PipelineConfig:
    test_years: tuple = (2022, 2023, 2024)
    first_train_year: int = None
    mode: str = "expanding"
    train_window: int = 6
    models: tuple = ("naive", "momentum", "logit", "lgbm", "gru")
    seeds: tuple = (0, 1, 2)
    label_cost: float = None          # None → 왕복 거래비용
    backtest: BacktestConfig = field(default_factory=BacktestConfig)
    quantile_grid: tuple = (0.5, 0.6, 0.7, 0.8, 0.9)


def build_dataset(panel, market=None, events=None, label_cost=0.0):
    feats = build_features(panel)
    if market is not None:
        feats = add_market_features(panel, feats, market)
    if panel["code"].nunique() >= 3:
        feats = add_cross_section_features(panel, feats)
    if events is not None:
        feats = pd.concat([feats, align_events(panel, events)], axis=1)
    tg = build_targets(panel, label_cost)
    feats = feats.replace([np.inf, -np.inf], np.nan)
    keep = feats.notna().all(axis=1).to_numpy()
    meta = panel.loc[keep, ["date", "code"]].reset_index(drop=True)
    tg = tg.loc[keep].reset_index(drop=True)
    ds = M.Dataset(
        X=feats.loc[keep].to_numpy(dtype=float), feature_names=list(feats.columns),
        y_dir=tg["fwd_dir"].to_numpy(float), y_ret=tg["fwd_ret_1"].to_numpy(float),
        y_vol=tg["fwd_vol_5"].to_numpy(float), code=meta["code"].to_numpy(),
        date=meta["date"].to_numpy())
    return ds, meta


def _fit_predict(cls, ds, fold, seeds):
    """확률적 모델은 seed 별로 학습해 평균(seed 앙상블)하고, seed 별 test AUC 도 남긴다."""
    seeds = seeds if cls.stochastic else (None,)
    vals, tests, seed_aucs, last = [], [], [], None
    for s in seeds:
        m = cls(seed=s) if s is not None else cls()
        m.fit(ds, fold.train_idx, fold.val_idx)
        vals.append(m.predict(ds, fold.val_idx))
        tests.append(m.predict(ds, fold.test_idx))
        y = ds.y_dir[fold.test_idx]
        ok = ~np.isnan(y)
        if cls.kind == "prob":
            seed_aucs.append(classification_metrics(y[ok], tests[-1][ok])["auc"])
        last = m
    return np.mean(vals, axis=0), np.mean(tests, axis=0), seed_aucs, last


def _signal_frame(meta, idx, score, ds, vol_hat):
    return pd.DataFrame({"date": meta["date"].to_numpy()[idx], "code": meta["code"].to_numpy()[idx],
                         "score": score, "fwd_ret_1": ds.y_ret[idx], "vol_hat": vol_hat})


def run(panel, cfg=None, market=None, events=None, log=print):
    cfg = cfg or PipelineConfig()
    c = cfg.backtest.cost
    label_cost = cfg.label_cost if cfg.label_cost is not None \
        else 2 * (c.fee + c.slippage) + c.tax
    ds, meta = build_dataset(panel, market, events, label_cost)
    folds = walk_forward(ds.date, cfg.test_years, cfg.first_train_year, cfg.mode,
                         cfg.train_window, purge=HORIZON)
    if not folds:
        raise ValueError("유효한 fold 가 없습니다. test_years 와 데이터 기간을 확인하세요.")
    log(f"데이터: {len(ds.X):,}행, 종목 {meta['code'].nunique()}개, feature {len(ds.feature_names)}개, "
        f"상승 라벨 기준 > {label_cost:.4f}")

    dir_models = [M.DIRECTION_MODELS[n] for n in cfg.models if n in M.DIRECTION_MODELS]
    skipped = [m.name for m in dir_models if not m.available()]
    dir_models = [m for m in dir_models if m.available()]
    if skipped:
        log(f"설치되지 않아 건너뜀: {', '.join(skipped)}")

    fold_rows, vol_rows, ret_rows, seed_rows = [], [], [], []
    oos, signals = [], {}
    importances = {}
    for fold in folds:
        log(f"\n[{fold.name}] train {fold.train_years[0]}~{fold.train_years[1]} "
            f"({len(fold.train_idx):,}) | val {fold.val_year} ({len(fold.val_idx):,}) | "
            f"test {fold.test_year} ({len(fold.test_idx):,})")
        te = fold.test_idx
        frame = meta.iloc[te].copy()
        frame["fold"] = fold.name
        frame["fwd_ret_1"], frame["fwd_dir"], frame["fwd_vol_5"] = ds.y_ret[te], ds.y_dir[te], ds.y_vol[te]

        # 변동성: 포지션 크기 결정에도 쓰므로 먼저 학습
        vol_val, vol_test = {}, {}
        for cls in M.VOL_MODELS.values():
            m = cls().fit(ds, fold.train_idx, fold.val_idx)
            vol_val[cls.name], vol_test[cls.name] = m.predict(ds, fold.val_idx), m.predict(ds, te)
            frame[f"vol_{cls.name}"] = vol_test[cls.name]
            vol_rows.append({"fold": fold.name, "model": cls.name,
                             **vol_metrics(ds.y_vol[te], vol_test[cls.name], ds.y_ret[te])})
        vh_val, vh_test = vol_val["har_vol"], vol_test["har_vol"]

        # 수익률 회귀
        for cls in M.RETURN_MODELS.values():
            m = cls().fit(ds, fold.train_idx, fold.val_idx)
            pv, pt = m.predict(ds, fold.val_idx), m.predict(ds, te)
            frame[f"score_{cls.name}"] = pt
            ok = ~np.isnan(ds.y_ret[te])
            ret_rows.append({"fold": fold.name, "model": cls.name,
                             **regression_metrics(ds.y_ret[te][ok], pt[ok]),
                             **rank_ic(pt, ds.y_ret[te], ds.date[te])})
            signals.setdefault(cls.name, []).append((fold, pv, pt, vh_val, vh_test))

        # 방향(상승확률)
        probs_val, probs_test = {}, {}
        for cls in dir_models:
            pv, pt, seed_aucs, last = _fit_predict(cls, ds, fold, cfg.seeds)
            probs_val[cls.name], probs_test[cls.name] = pv, pt
            if cls.stochastic and len(seed_aucs) > 1:
                seed_rows.append({"fold": fold.name, "model": cls.name,
                                  "auc_mean": float(np.mean(seed_aucs)),
                                  "auc_std": float(np.std(seed_aucs))})
            if hasattr(last, "importance"):
                importances.setdefault(cls.name, []).append(last.importance(ds))
            elif hasattr(last, "coefficients"):
                importances.setdefault(cls.name, []).append(last.coefficients(ds))
        learned = [n for n in probs_test if n not in ("naive", "momentum")]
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

    # 백테스트: fold 마다 val 로 임계값을 정하고 test 에 적용
    bt, bt_daily, thresholds = {}, {}, []
    for name, items in signals.items():
        parts = []
        for fold, pv, pt, vh_val, vh_test in items:
            val_sig = _signal_frame(meta, fold.val_idx, pv, ds, vh_val)
            if np.ptp(pv) < 1e-12:      # 상수 예측(naive) → 항상 보유 = buy & hold
                th = -np.inf
            else:
                grid = [float(np.quantile(pv, q)) for q in cfg.quantile_grid]
                th = select_threshold(val_sig, cfg.backtest, grid)
            thresholds.append({"fold": fold.name, "model": name, "threshold": th})
            test_sig = _signal_frame(meta, fold.test_idx, pt - th, ds, vh_test)
            parts.append(test_sig)
        sig = pd.concat(parts, ignore_index=True)
        bcfg = BacktestConfig(**{**cfg.backtest.__dict__, "threshold": 0.0})
        res = run_backtest(sig, bcfg)
        bt[name] = res["metrics"]
        bt_daily[name] = res["daily"]
        bt[name]["_sig"] = sig
    benchmark = res["benchmark"]

    best = max((n for n in bt if n != "naive"), key=lambda n: bt[n]["sharpe"], default="naive")
    bcfg = BacktestConfig(**{**cfg.backtest.__dict__, "threshold": 0.0})
    sens = cost_sensitivity(bt[best].pop("_sig"), bcfg)
    for n in bt:
        bt[n].pop("_sig", None)

    return Report(
        fold_metrics=pd.DataFrame(fold_rows), ret_metrics=pd.DataFrame(ret_rows),
        vol_metrics=pd.DataFrame(vol_rows), seed_metrics=pd.DataFrame(seed_rows),
        backtest=pd.DataFrame(bt).T, benchmark=benchmark, backtest_daily=bt_daily,
        thresholds=pd.DataFrame(thresholds), cost_sensitivity=sens, best_model=best,
        predictions=pd.concat(oos, ignore_index=True), importances=importances,
        feature_names=ds.feature_names)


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

    def calibration(self, model):
        p = self.predictions.dropna(subset=["fwd_dir"])
        return calibration_table(p["fwd_dir"], p[f"score_{model}"])

    def text(self):
        fmt = lambda x: f"{x:.4f}" if isinstance(x, float) else str(x)  # noqa: E731
        L = []
        L.append("═══ 1. 상승확률 예측 (out-of-sample, fold 평균) ═══")
        cols = ["auc", "accuracy", "f1", "brier", "logloss", "ic_mean", "ic_t"]
        L.append(self.fold_metrics.groupby("model", sort=False)[cols].mean()
                 .to_string(float_format=fmt))
        L.append("\nAUC 0.5 = 무작위. naive 대비 brier/logloss 가 낮아야 정보가 있는 것이다.")
        if len(self.seed_metrics):
            L.append("\n── seed 별 AUC (재현성) ──")
            L.append(self.seed_metrics.to_string(index=False, float_format=fmt))

        L.append("\n═══ 2. 다음 1일 로그수익률 예측 ═══")
        L.append(self.ret_metrics.drop(columns=["ic_type"]).to_string(index=False, float_format=fmt))
        L.append("mae/rmse 가 *_zero(0 예측) 보다 작아야 의미가 있다.")

        L.append("\n═══ 3. 다음 5일 변동성 예측 ═══")
        L.append(self.vol_metrics.groupby("model", sort=False)[["rmse", "qlike", "coverage90"]]
                 .mean().to_string(float_format=fmt))
        L.append("coverage90 은 ±1.645σ 구간이 다음날 수익률을 담은 비율 (목표 0.90).")

        L.append("\n═══ 4. 비용 차감 백테스트 (test 구간 연결) ═══")
        cols = ["cagr", "sharpe", "sortino", "mdd", "ann_vol", "exposure", "hit_ratio",
                "turnover_ann", "breakeven_cost_bps", "excess_cagr"]
        L.append(self.backtest[[c for c in cols if c in self.backtest]].astype(float)
                 .to_string(float_format=fmt))
        b = self.benchmark
        L.append(f"동일가중 보유(비용 미반영): CAGR {b['cagr']:.2%}  Sharpe {b['sharpe']:.2f}  "
                 f"MDD {b['mdd']:.2%}")
        L.append("naive = 항상 보유(변동성 기준 비중). breakeven_cost_bps = 순수익이 0 이 되는 "
                 "일방향 평균 비용.")

        L.append(f"\n── 거래비용 민감도: {self.best_model} ──")
        L.append(self.cost_sensitivity.to_string(index=False, float_format=fmt))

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
        self.predictions.to_csv(out / "predictions.csv", index=False)
        self.fold_metrics.to_csv(out / "fold_metrics.csv", index=False)
        self.vol_metrics.to_csv(out / "vol_metrics.csv", index=False)
        self.ret_metrics.to_csv(out / "ret_metrics.csv", index=False)
        self.backtest.to_csv(out / "backtest_summary.csv")
        self.thresholds.to_csv(out / "thresholds.csv", index=False)
        self.cost_sensitivity.to_csv(out / "cost_sensitivity.csv", index=False)
        for name, d in self.backtest_daily.items():
            d.to_csv(out / f"backtest_daily_{name}.csv")
        (out / "report.txt").write_text(self.text(), encoding="utf-8")
        return out
