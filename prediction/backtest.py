"""
예측 → 포지션 → 거래비용 차감 백테스트 (롱 온리, 일간 리밸런싱)

가정
  - t일 종가까지의 정보로 신호를 만들고 t일 종가(동시호가)에 체결한다고 본다.
    체결 오차는 slippage 로 반영한다. 다음날 시가 체결이 현실에 더 가깝다면 slippage 를 키운다.
  - 보유 수익률은 t → t+1 종가 수익률(fwd_ret_1)이다.
  - 상장폐지 등으로 다음 종가가 없는 종목은 그날 수익률 0 으로 처리한다.
    정리매매 손실을 반영하려면 해당 종목 CSV 에 정리매매 기간 가격까지 넣어야 한다.

포지션 크기
  선택 조건: score > threshold
  sizing="vol"   : w_i = min(max_weight, target_vol / vol_hat_i / n_codes)
  sizing="equal" : w_i = min(max_weight, 1 / n_codes)
  총 비중이 max_gross 를 넘으면 비례 축소한다 (레버리지 없음).
"""
from dataclasses import dataclass

import numpy as np
import pandas as pd

from .metrics import strategy_metrics


@dataclass
class CostModel:
    fee: float = 0.00015       # 매수·매도 각각 (키움 온라인 약 0.015%)
    tax: float = 0.0018        # 매도 시 증권거래세 — 연도·시장별로 다르므로 확인 후 조정
    slippage: float = 0.0005   # 매수·매도 각각 (호가 스프레드 + 시장충격)

    def scaled(self, k):
        return CostModel(self.fee * k, self.tax * k, self.slippage * k)


@dataclass
class BacktestConfig:
    threshold: float = 0.5
    sizing: str = "vol"
    target_vol: float = 0.01   # 종목당 목표 일간 변동성 기여 (sizing="vol")
    max_weight: float = 0.3
    max_gross: float = 1.0
    cost: CostModel = None

    def __post_init__(self):
        if self.cost is None:
            self.cost = CostModel()


def _target_weights(df, cfg, n_codes):
    sel = df["score"] > cfg.threshold
    if cfg.sizing == "vol":
        raw = cfg.target_vol / np.maximum(df["vol_hat"], 1e-4) / n_codes
    else:
        raw = pd.Series(1.0 / n_codes, index=df.index)
    w = np.minimum(raw, cfg.max_weight).where(sel, 0.0)
    W = df.assign(w=w).pivot(index="date", columns="code", values="w").fillna(0.0)
    gross = W.sum(axis=1)
    scale = np.where(gross > cfg.max_gross, cfg.max_gross / gross.replace(0, 1), 1.0)
    return W.mul(scale, axis=0)


def run_backtest(pred, cfg=None):
    """
    pred: DataFrame(date, code, score, fwd_ret_1, vol_hat)
    반환: dict(daily=DataFrame, metrics=dict, benchmark=dict)
    """
    cfg = cfg or BacktestConfig()
    n_codes = pred["code"].nunique()
    W = _target_weights(pred, cfg, n_codes)
    R_raw = (np.exp(pred.pivot(index="date", columns="code", values="fwd_ret_1")) - 1)
    R_raw = R_raw.reindex(index=W.index, columns=W.columns)
    R = R_raw.fillna(0.0)

    gross = (W * R).sum(axis=1)
    # 전일 비중이 하루 동안 가격 변화로 표류한 뒤의 비중
    drift = (W * (1 + R)).div(1 + gross, axis=0).shift(1).fillna(0.0)
    delta = W - drift
    buys = delta.clip(lower=0).sum(axis=1)
    sells = (-delta.clip(upper=0)).sum(axis=1)
    c = cfg.cost
    cost = buys * (c.fee + c.slippage) + sells * (c.fee + c.tax + c.slippage)
    net = gross - cost

    daily = pd.DataFrame({"gross": gross, "cost": cost, "net": net,
                          "turnover": buys + sells, "exposure": W.sum(axis=1)})
    m = strategy_metrics(net, daily["turnover"], gross, daily["exposure"])
    # 기준: 그날 거래 가능한 전 종목 동일가중 (비용 미반영)
    bench_ret = R_raw.mean(axis=1).fillna(0.0)
    b = strategy_metrics(bench_ret)
    m["excess_cagr"] = m["cagr"] - b["cagr"]
    return {"daily": daily, "metrics": m, "benchmark": b}


def cost_sensitivity(pred, cfg, multipliers=(0, 0.5, 1, 2, 3)):
    """거래비용을 0~3배로 바꿔가며 CAGR·Sharpe 변화를 본다."""
    rows = []
    for k in multipliers:
        c2 = BacktestConfig(**{**cfg.__dict__, "cost": cfg.cost.scaled(k)})
        m = run_backtest(pred, c2)["metrics"]
        rows.append({"cost_x": k, "cagr": m["cagr"], "sharpe": m["sharpe"], "mdd": m["mdd"]})
    return pd.DataFrame(rows)


def select_threshold(pred, cfg, grid, min_exposure=0.05):
    """val 예측으로 Sharpe(비용 차감)가 가장 높은 임계값을 고른다."""
    best = None
    for th in grid:
        c2 = BacktestConfig(**{**cfg.__dict__, "threshold": th})
        res = run_backtest(pred, c2)
        m = res["metrics"]
        if m.get("exposure", 0) < min_exposure:
            continue
        if best is None or m["sharpe"] > best[1]:
            best = (th, m["sharpe"])
    return best[0] if best else grid[0]
