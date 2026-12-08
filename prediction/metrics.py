"""
평가 지표 (numpy/pandas 만 사용)

예측: accuracy, F1, AUC, Brier, logloss, calibration, rank IC, MAE/RMSE, QLIKE, coverage
전략: CAGR, Sharpe, Sortino, MDD, turnover, hit ratio, 손익분기 거래비용
"""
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
    mdd = float((equity / equity.cummax() - 1).min())
    out = {
        "total_return": float(equity.iloc[-1] - 1),
        "cagr": float(cagr),
        "ann_vol": float(vol),
        "sharpe": float(r.mean() * TRADING_DAYS / vol) if vol > 0 else 0.0,
        "sortino": float(r.mean() * TRADING_DAYS / downside) if downside > 0 else 0.0,
        "mdd": mdd,
    }
    if exposure is not None:
        e = pd.Series(exposure).fillna(0)
        active = r[e > 0]
        out["exposure"] = float(e.mean())
        out["hit_ratio"] = float((active > 0).mean()) if len(active) else 0.0
    if turnover is not None:
        t = pd.Series(turnover).fillna(0)
        out["turnover_ann"] = float(t.mean() * TRADING_DAYS)
        if gross_ret is not None and t.sum() > 0:
            # 일방향 비용 c 에서 순수익 0: mean(gross) - c × mean(turnover) = 0
            out["breakeven_cost_bps"] = float(pd.Series(gross_ret).mean() / t.mean() * 1e4)
    return out
