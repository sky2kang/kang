"""
평가 지표 (numpy/pandas 만 사용)

예측: accuracy, F1, AUC, Brier, logloss, calibration, rank IC, MAE/RMSE, QLIKE, coverage
전략: CAGR, Sharpe, Sortino, MDD, Calmar, 손실 기간, turnover, 승률, 손익비, 손익분기 거래비용
검증: 연도·월·시장국면별 수익, 종목·월 집중도, Deflated Sharpe Ratio, PBO(CSCV)
"""
import itertools
import math
from statistics import NormalDist

import numpy as np
import pandas as pd

TRADING_DAYS = 252


def _rank(x):
    return pd.Series(x).rank().to_numpy()


def auc(y, p):
    """Mann-Whitney U 기반 ROC AUC (동점은 평균순위)"""
    y = np.asarray(y)
    pos, neg = (y == 1).sum(), (y == 0).sum()
    if pos == 0 or neg == 0:
        return np.nan
    r = _rank(p)
    return float((r[y == 1].sum() - pos * (pos + 1) / 2) / (pos * neg))


def classification_metrics(y, p, threshold=0.5):
    y, p = np.asarray(y, float), np.asarray(p, float)
    pred = (p >= threshold).astype(float)
    tp = float(((pred == 1) & (y == 1)).sum())
    prec = tp / max(pred.sum(), 1)
    rec = tp / max(y.sum(), 1)
    pc = np.clip(p, 1e-6, 1 - 1e-6)
    return {
        "n": int(len(y)),
        "base_rate": float(y.mean()),
        "accuracy": float((pred == y).mean()),
        "f1": float(2 * prec * rec / (prec + rec)) if prec + rec > 0 else 0.0,
        "auc": auc(y, p),
        "brier": float(np.mean((p - y) ** 2)),
        "logloss": float(-np.mean(y * np.log(pc) + (1 - y) * np.log(1 - pc))),
    }


def calibration_table(y, p, bins=10):
    """확률 구간별 평균 예측 vs 실제 상승 비율 (분위수 구간)"""
    df = pd.DataFrame({"y": y, "p": p})
    df["bin"] = pd.qcut(df["p"].rank(method="first"), bins, labels=False)
    return df.groupby("bin").agg(p_mean=("p", "mean"), y_rate=("y", "mean"), n=("y", "size"))


def rank_ic(score, fwd_ret, dates):
    """
    날짜별 (예측 점수, 실제 수익률) Spearman 상관의 평균과 t-stat.
    하루 종목 수가 3 미만이면 cross-sectional IC 를 정의할 수 없어 전체 시계열 상관을 대신 쓴다.
    """
    df = pd.DataFrame({"s": score, "r": fwd_ret, "d": dates}).dropna()
    counts = df.groupby("d").size()
    if counts.median() >= 3:
        # groupby.apply 대신 반복문: pandas 2.0(32비트 키움 환경)~2.2+ 모두 동작
        ics = pd.Series([np.corrcoef(_rank(g["s"]), _rank(g["r"]))[0, 1]
                         for _, g in df.groupby("d")
                         if g["s"].nunique() > 1 and g["r"].nunique() > 1]).dropna()
        if len(ics) > 1:
            return {"ic_mean": float(ics.mean()),
                    "ic_t": float(ics.mean() / (ics.std(ddof=1) + 1e-12) * np.sqrt(len(ics))),
                    "ic_type": "cross-section"}
    if df["s"].nunique() <= 1:
        return {"ic_mean": np.nan, "ic_t": np.nan, "ic_type": "time-series"}
    ic = np.corrcoef(_rank(df["s"]), _rank(df["r"]))[0, 1]
    return {"ic_mean": float(ic), "ic_t": float(ic * np.sqrt(len(df))), "ic_type": "time-series"}


def regression_metrics(y, yhat):
    y, yhat = np.asarray(y, float), np.asarray(yhat, float)
    return {"mae": float(np.mean(np.abs(y - yhat))),
            "rmse": float(np.sqrt(np.mean((y - yhat) ** 2))),
            "mae_zero": float(np.mean(np.abs(y))),
            "rmse_zero": float(np.sqrt(np.mean(y ** 2))),
            "dir_acc": float(np.mean(np.sign(yhat) == np.sign(y)))}


def vol_metrics(y_vol, vol_hat, fwd_ret_1, z=1.645):
    """
    변동성 예측: RMSE, QLIKE(낮을수록 좋음), 그리고 다음 1일 수익률의 90% 예측구간 coverage.
    구간 = ±z × 일간 변동성 예측. coverage 가 0.90 에 가까울수록 보정이 잘 된 것이다.
    """
    y, h = np.asarray(y_vol, float), np.maximum(np.asarray(vol_hat, float), 1e-8)
    ok = ~np.isnan(y) & (y > 0)
    r = np.asarray(fwd_ret_1, float)
    okr = ~np.isnan(r)
    return {"rmse": float(np.sqrt(np.mean((y[ok] - h[ok]) ** 2))),
            "qlike": float(np.mean(y[ok] ** 2 / h[ok] ** 2 - np.log(y[ok] ** 2 / h[ok] ** 2) - 1)),
            "coverage90": float(np.mean(np.abs(r[okr]) <= z * h[okr]))}


def strategy_metrics(daily_ret, turnover=None, gross_ret=None, exposure=None):
    """
    daily_ret: 비용 차감 후 일간 단순수익률 Series (날짜 인덱스)
    turnover:  일간 회전율 (매수+매도 금액 / 자산)
    gross_ret: 비용 차감 전 일간 수익률 → 손익분기 비용 계산용
    """
    r = pd.Series(daily_ret).fillna(0.0)
    n = len(r)
    if n == 0:
        return {}
    equity = (1 + r).cumprod()
    years = n / TRADING_DAYS
    cagr = equity.iloc[-1] ** (1 / years) - 1 if equity.iloc[-1] > 0 else -1.0
    vol = r.std(ddof=1) * np.sqrt(TRADING_DAYS)
    downside = np.sqrt(np.mean(np.minimum(r, 0) ** 2)) * np.sqrt(TRADING_DAYS)
    dd = equity / equity.cummax() - 1
    mdd = float(dd.min())
    out = {
        "total_return": float(equity.iloc[-1] - 1),
        "cagr": float(cagr),
        "ann_vol": float(vol),
        "sharpe": float(r.mean() * TRADING_DAYS / vol) if vol > 0 else 0.0,
        "sortino": float(r.mean() * TRADING_DAYS / downside) if downside > 0 else 0.0,
        "mdd": mdd,
        "calmar": float(cagr / -mdd) if mdd < 0 else 0.0,
        "max_dd_days": int(_longest_run(dd.to_numpy() < 0)),
    }
    if exposure is not None:
        e = pd.Series(exposure).fillna(0)
        active = r[e > 0]
        out["exposure"] = float(e.mean())
        out["hit_ratio"] = float((active > 0).mean()) if len(active) else 0.0
        wins, losses = active[active > 0], active[active < 0]
        out["payoff"] = float(wins.mean() / -losses.mean()) if len(wins) and len(losses) else 0.0
        out["expectancy_bps"] = float(active.mean() * 1e4) if len(active) else 0.0
    if turnover is not None:
        t = pd.Series(turnover).fillna(0)
        out["turnover_ann"] = float(t.mean() * TRADING_DAYS)
        if gross_ret is not None and t.sum() > 0:
            # 일방향 비용 c 에서 순수익 0: mean(gross) - c × mean(turnover) = 0
            out["breakeven_cost_bps"] = float(pd.Series(gross_ret).mean() / t.mean() * 1e4)
    return out


def _longest_run(mask):
    best = cur = 0
    for v in mask:
        cur = cur + 1 if v else 0
        best = max(best, cur)
    return best


# ---------------------------------------------------------------------------
# 기간·국면·집중도
# ---------------------------------------------------------------------------
def period_returns(daily_ret, freq="Y"):
    """일간 수익률 → 연(Y)·월(M) 단위 누적 수익률"""
    r = pd.Series(daily_ret).fillna(0.0)
    key = r.index.year if freq == "Y" else [r.index.year, r.index.month]
    return (1 + r).groupby(key).prod() - 1


def monthly_table(daily_ret):
    m = period_returns(daily_ret, "M")
    m.index.names = ["year", "month"]
    t = m.unstack("month")
    t["연간"] = period_returns(daily_ret, "Y").reindex(t.index).to_numpy()
    return t


def market_regimes(market_ret, window=60, band=0.05):
    """
    직전 window 거래일 시장 누적수익으로 국면을 나눈다 (그날 알 수 있는 값만 사용).
    > +band 상승장, < -band 하락장, 나머지 횡보장
    """
    r = pd.Series(market_ret).fillna(0.0)
    trail = (1 + r).rolling(window, min_periods=20).apply(np.prod, raw=True).shift(1) - 1
    reg = pd.Series("횡보장", index=r.index)
    reg[trail > band] = "상승장"
    reg[trail < -band] = "하락장"
    reg[trail.isna()] = "판단 불가"
    return reg


def regime_table(daily_rets, regimes):
    """{이름: 일간 수익률} × 국면 → 연환산 수익률, Sharpe, 일수"""
    rows = []
    for name, r in daily_rets.items():
        r = pd.Series(r).reindex(regimes.index).fillna(0.0)
        for reg in ("상승장", "횡보장", "하락장"):
            x = r[regimes == reg]
            if len(x) < 5:
                continue
            sd = x.std(ddof=1)
            rows.append({"strategy": name, "regime": reg, "days": len(x),
                         "ann_return": float(x.mean() * TRADING_DAYS),
                         "sharpe": float(x.mean() / sd * np.sqrt(TRADING_DAYS)) if sd > 0 else 0.0,
                         "worst_day": float(x.min())})
    return pd.DataFrame(rows)


def concentration(contrib, daily_ret):
    """
    성과 집중도.
    top2_code_share : 수익 기여 상위 2종목이 총 순이익(양수 기여 합)에서 차지하는 비율
    top_month_share : 가장 좋은 한 달 수익이 전체 월수익 합에서 차지하는 비율 (전체가 손실이면 NaN)
    """
    c = pd.Series(contrib)
    pos = c[c > 0].sort_values(ascending=False)
    top2 = float(pos.iloc[:2].sum() / pos.sum()) if pos.sum() > 0 else float("nan")
    m = period_returns(daily_ret, "M")
    total = m.sum()
    top_m = float(m.max() / total) if total > 0 else float("nan")
    return {"top2_code_share": top2, "top_month_share": top_m,
            "top_codes": ", ".join(pos.index[:2].astype(str))}


# ---------------------------------------------------------------------------
# 과최적화 보정
# ---------------------------------------------------------------------------
_EULER = 0.5772156649


def deflated_sharpe(daily_ret, trial_sharpes, n_trials=None):
    """
    Deflated Sharpe Ratio (Bailey & López de Prado, 2014).
    여러 전략을 시험한 뒤 가장 좋은 것을 골랐을 때 기대되는 최대 Sharpe(SR0)를 넘을 확률.
    daily_ret     : 평가할 전략의 일간 수익률
    trial_sharpes : 시험한 전략들의 일간(비연환산) Sharpe → 분산 추정용
    n_trials      : 시험 횟수 (기본 len(trial_sharpes))
    반환 dict(dsr, sr0_ann, sr_ann, n_trials). dsr ≥ 0.95 면 우연이 아닐 가능성이 높다.
    """
    r = pd.Series(daily_ret).dropna()
    T = len(r)
    sd = r.std(ddof=1)
    if T < 30 or sd <= 0:
        return {"dsr": float("nan"), "sr0_ann": float("nan"), "sr_ann": 0.0, "n_trials": 0}
    sr = r.mean() / sd
    trials = np.asarray([x for x in trial_sharpes if np.isfinite(x)], float)
    N = max(int(n_trials or len(trials)), 1)
    var_sr = trials.var(ddof=1) if len(trials) > 1 else 0.0
    nd = NormalDist()
    if N > 1 and var_sr > 0:
        sr0 = math.sqrt(var_sr) * ((1 - _EULER) * nd.inv_cdf(1 - 1 / N)
                                   + _EULER * nd.inv_cdf(1 - 1 / (N * math.e)))
    else:
        sr0 = 0.0
    z = ((r - r.mean()) / sd)
    skew, kurt = float((z ** 3).mean()), float((z ** 4).mean())
    denom = math.sqrt(max(1 - skew * sr + (kurt - 1) / 4 * sr ** 2, 1e-12))
    dsr = nd.cdf((sr - sr0) * math.sqrt(T - 1) / denom)
    k = math.sqrt(TRADING_DAYS)
    return {"dsr": float(dsr), "sr0_ann": float(sr0 * k), "sr_ann": float(sr * k), "n_trials": N}


def pbo_cscv(returns, n_blocks=10):
    """
    Probability of Backtest Overfitting (CSCV, Bailey et al. 2015).
    returns: DataFrame (날짜 × 후보 전략) 일간 수익률.
    기간을 n_blocks 로 나눠 절반을 in-sample, 나머지를 out-of-sample 로 쓰는 모든 조합에서
    in-sample 1등 전략이 out-of-sample 에서 중앙값 아래로 떨어지는 비율. 0.5 이상이면 선택이 무의미하다.
    """
    R = pd.DataFrame(returns).fillna(0.0)
    if R.shape[1] < 2 or len(R) < n_blocks * 5:
        return float("nan")
    blocks = np.array_split(np.arange(len(R)), n_blocks)
    X = R.to_numpy()
    logits = []
    for is_ids in itertools.combinations(range(n_blocks), n_blocks // 2):
        is_rows = np.concatenate([blocks[i] for i in is_ids])
        oos_rows = np.concatenate([blocks[i] for i in range(n_blocks) if i not in is_ids])

        def _sr(rows):
            x = X[rows]
            return x.mean(axis=0) / (x.std(axis=0, ddof=1) + 1e-12)
        best = int(np.argmax(_sr(is_rows)))
        oos = _sr(oos_rows)
        w = (pd.Series(oos).rank().iloc[best]) / (len(oos) + 1)
        logits.append(math.log(w / (1 - w)))
    return float(np.mean(np.asarray(logits) <= 0))
