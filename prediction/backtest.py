"""
예측 → 포지션 → 거래비용 차감 백테스트 (롱 온리, 일간 리밸런싱)

시간축 (targets.py 의 execution="open" 기준)
  t일 종가까지의 정보로 목표 비중 결정 → t+1일 시가 체결 → t+2일 시가까지 보유
  pred 의 fwd_ret_1 이 이 보유 수익률이다. 같은 봉 체결(execution="close")은 비교용이다.

체결 제약 (pred 에 열이 있으면 적용)
  can_buy=False  : 상한가·거래정지 → 비중을 늘릴 수 없다
  can_sell=False : 하한가·거래정지 → 비중을 줄일 수 없다
  investable=False : 그날 투자 유니버스 밖 → 목표 비중 0 (보유 중이면 매도)
  adv            : 20일 평균 거래대금 → 주문 비율 상한과 시장충격 비용
  다음 가격이 없는 종목(상장폐지)은 그날 수익률 0 으로 처리한다. 정리매매 손실을 반영하려면
  해당 종목 CSV 에 정리매매 기간 가격까지 넣어야 한다.

비용 (매수·매도 각각, 비중 변화량 기준)
  수수료 fee + 기본 스프레드 slippage + 시장충격 impact
  impact_i = impact_coef × σ_i × sqrt(주문금액_i / ADV_i)     (제곱근 법칙)
  매도에는 거래세 tax 를 더한다.

거래 줄이기
  rebalance_every : N 거래일마다 목표 비중으로 맞춘다. 그 사이에는 보유 비중을 그대로 둔다
                    (상장폐지 등으로 가격이 없어진 종목만 정리). pred 에 rebalance 열이 있으면
                    날짜별로 그 값을 쓴다 (fold 마다 val 로 고른 주기를 이어 붙일 때).
  no_trade_band   : 리밸런싱 날에도 계속 보유할 종목의 목표·현재 비중 차이가 이 값보다 작으면
                    거래하지 않는다. 신규 매수와 전량 매도는 그대로 한다.

매수·보유 규칙 (기본은 모두 꺼져 있다 — run_experiments.py 로 하나씩 켜서 비교)
  hold_score      : pred 에 이 열이 있으면 보유 중인 종목은 hold_score > threshold 이면 계속 보유한다
                    (매수 기준보다 낮은 매도 기준 = 작은 점수 변동으로 사고팔지 않게)
  min_hold_days   : 산 뒤 이 거래일 수가 지나기 전에는 팔지 않는다 (유니버스 이탈·상장폐지는 예외)
  top_frac        : 0 보다 크면 점수 절대값 대신 그날 종목 간 순위로 고른다 (상위 top_frac 비율 매수,
                    보유 종목은 상위 top_frac + hold_gap 안에 있으면 유지)
  regime_filter   : pred 의 mkt_risk_off(시장이 20일 이동평균 아래)인 날 총 비중 상한을 regime_scale 배로,
                    mkt_vol_spike(시장 변동성 급등)인 날은 신규 매수를 하지 않는다
  sector / max_sector_weight : 업종별 총 비중 상한

포지션 크기
  선택 조건: score > threshold, 점수 상위 max_positions 종목까지
  sizing="vol"   : w_i = min(max_weight, target_vol / vol_hat_i / n_codes)
  sizing="equal" : w_i = min(max_weight, 1 / n_codes)
  w_i ≤ max_participation × ADV_i / capital   (하루 거래대금 대비 주문 비율 상한)
  총 비중이 max_gross 를 넘으면 비례 축소한다 (레버리지 없음, 나머지는 현금).
"""
from dataclasses import dataclass, replace

import numpy as np
import pandas as pd

from .metrics import strategy_metrics

COST_SCENARIOS = (0, 0.5, 1, 1.5, 2, 3)


@dataclass
class CostModel:
    fee: float = 0.00015       # 매수·매도 각각 (키움 온라인 약 0.015%)
    tax: float = 0.0018        # 매도 시 증권거래세 — 연도·시장별로 다르므로 확인 후 조정
    slippage: float = 0.0005   # 매수·매도 각각 기본 스프레드
    impact_coef: float = 0.5   # 시장충격 계수 (0 이면 끔)

    def scaled(self, k):
        return CostModel(self.fee * k, self.tax * k, self.slippage * k, self.impact_coef * k)


@dataclass
class BacktestConfig:
    threshold: float = 0.5
    sizing: str = "vol"
    target_vol: float = 0.01   # 종목당 목표 일간 변동성 기여 (sizing="vol")
    max_weight: float = 0.3
    max_gross: float = 1.0
    max_positions: int = 0     # 0 = 제한 없음
    capital: float = 1e8       # 운용 자산 (원) — 주문 비율·시장충격 계산용
    max_participation: float = 0.05   # 주문금액 / 20일 평균 거래대금 상한
    rebalance_every: int = 1   # N 거래일마다 리밸런싱
    no_trade_band: float = 0.0  # 비중 차이가 이보다 작으면 거래하지 않음 (예: 0.02 = 2%p)
    min_hold_days: int = 0     # 최소 보유 거래일
    top_frac: float = 0.0      # > 0 이면 순위 선택 (상위 비율)
    hold_gap: float = 0.0      # 순위 선택에서 보유 유지 여유 (상위 top_frac + hold_gap)
    regime_filter: bool = False
    regime_scale: float = 0.5  # 시장이 20일 이동평균 아래일 때 총 비중 상한 배수
    max_sector_weight: float = 0.0  # 업종별 총 비중 상한 (0 = 제한 없음, pred 에 sector 열 필요)
    cost: CostModel = None

    def __post_init__(self):
        if self.cost is None:
            self.cost = CostModel()

    def with_(self, **kw):
        return replace(self, **kw)


def _pivot(pred, col, fill, dates, codes):
    if col not in pred:
        return np.full((len(dates), len(codes)), fill)
    p = pred.pivot(index="date", columns="code", values=col).reindex(index=dates, columns=codes)
    return p.astype(float).fillna(fill).to_numpy()


def _raw_weights(V, A, cfg, n_codes):
    """선택 여부와 무관한 종목별 비중 (변동성 기준·종목 상한·주문 비율 상한)"""
    if cfg.sizing == "vol":
        raw = cfg.target_vol / np.maximum(V, 1e-4) / n_codes
    else:
        raw = np.full(V.shape, 1.0 / n_codes)
    w = np.minimum(raw, cfg.max_weight)
    if cfg.capital > 0 and cfg.max_participation > 0:
        cap = np.where(np.isnan(A), np.inf, cfg.max_participation * A / cfg.capital)
        w = np.minimum(w, cap)
    return w


def _top_k(sel, S, k):
    """sel 중 점수 상위 k 개만 남긴다 (행별)"""
    s = np.where(sel, S, -np.inf)
    rank = (-s).argsort(axis=-1).argsort(axis=-1)
    return sel & (rank < k)


def _cap_gross(w, cap):
    gross = w.sum(axis=-1, keepdims=True)
    return w * np.where(gross > cap, cap / np.maximum(gross, 1e-12), 1.0)


def _target_weights(S, V, A, inv, cfg, n_codes):
    """날짜 × 종목 목표 비중 (체결 제약 전, 보유 상태와 무관한 규칙만). paper trading 신호용."""
    sel = (S > cfg.threshold) & inv
    if cfg.max_positions and cfg.max_positions < n_codes:
        sel = _top_k(sel, S, cfg.max_positions)
    w = np.where(sel, _raw_weights(V, A, cfg, n_codes), 0.0)
    return _cap_gross(w, cfg.max_gross)


def _xs_pct(S, inv):
    """행별 종목 간 백분위 (0~1, 높을수록 점수가 높다). 투자 불가 종목은 NaN."""
    s = np.where(inv & np.isfinite(S), S, np.nan)
    df = pd.DataFrame(s)
    return df.rank(axis=1, pct=True, method="max").to_numpy()   # 동점(상수 예측)은 모두 상위


def _sector_cap(w, sectors, cap):
    if cap <= 0 or sectors is None:
        return w
    w = w.copy()
    for sec in np.unique(sectors[sectors != ""]):
        m = sectors == sec
        tot = w[m].sum()
        if tot > cap:
            w[m] *= cap / tot
    return w


def run_backtest(pred, cfg=None):
    """
    pred: DataFrame(date, code, score, fwd_ret_1, vol_hat [, can_buy, can_sell, investable, adv])
    반환: dict(daily=DataFrame, metrics=dict, benchmark=dict, bench_daily=Series, contrib=Series)
    """
    cfg = cfg or BacktestConfig()
    dates = np.sort(pred["date"].unique())
    codes = np.sort(pred["code"].unique())
    n_codes = len(codes)
    S = _pivot(pred, "score", -np.inf, dates, codes)
    V = _pivot(pred, "vol_hat", 0.02, dates, codes)
    A = _pivot(pred, "adv", np.nan, dates, codes)
    present = _pivot(pred.assign(_p=1.0), "_p", 0.0, dates, codes) > 0
    inv = (_pivot(pred, "investable", 1.0, dates, codes) > 0) & present
    can_buy = (_pivot(pred, "can_buy", 1.0, dates, codes) > 0) & present
    # 행이 없는 날(상장폐지 후 등)은 마지막 가격에 정리한 것으로 본다 → 매도 허용
    can_sell = (_pivot(pred, "can_sell", 1.0, dates, codes) > 0) | ~present
    R_raw = np.exp(_pivot(pred, "fwd_ret_1", np.nan, dates, codes)) - 1
    R = np.nan_to_num(R_raw, nan=0.0)
    W_raw = _raw_weights(V, A, cfg, n_codes)
    H = _pivot(pred, "hold_score", np.nan, dates, codes) if "hold_score" in pred else S
    H = np.where(np.isnan(H), S, H)
    P = _xs_pct(S, inv) if cfg.top_frac > 0 else None
    risk_off = _pivot(pred, "mkt_risk_off", 0.0, dates, codes).max(axis=1) > 0 \
        if (cfg.regime_filter and "mkt_risk_off" in pred) else np.zeros(len(dates), bool)
    vol_spike = _pivot(pred, "mkt_vol_spike", 0.0, dates, codes).max(axis=1) > 0 \
        if (cfg.regime_filter and "mkt_vol_spike" in pred) else np.zeros(len(dates), bool)
    sectors = None
    if cfg.max_sector_weight > 0 and "sector" in pred:
        sm = pred.drop_duplicates("code").set_index("code")["sector"].astype(str)
        sectors = sm.reindex(codes).fillna("").to_numpy()
    if "rebalance" in pred:
        reb = pred.groupby("date")["rebalance"].max().reindex(dates).fillna(cfg.rebalance_every)
        reb = np.maximum(reb.to_numpy().astype(int), 1)
    else:
        reb = np.full(len(dates), max(int(cfg.rebalance_every), 1))

    c = cfg.cost
    n = len(dates)
    gross, cost, turn, expo, blocked = (np.zeros(n) for _ in range(5))
    contrib = np.zeros(n_codes)
    h = np.zeros(n_codes)                       # 표류 후 현재 비중
    age = np.zeros(n_codes, int)                 # 보유 거래일 수
    since = 10 ** 9                              # 마지막 리밸런싱 뒤 지난 거래일
    n_rebal = 0
    for t in range(n):
        if since >= reb[t]:
            since, rebal = 0, True
            n_rebal += 1
        else:
            rebal = False
        since += 1
        if rebal:
            held = h > 1e-12
            if P is not None:
                pct = np.nan_to_num(P[t], nan=-1.0)
                buy = pct > 1 - cfg.top_frac + 1e-9
                hold = held & (pct > 1 - cfg.top_frac - cfg.hold_gap + 1e-9)
            else:
                buy = S[t] > cfg.threshold
                hold = held & (H[t] > cfg.threshold)
            if vol_spike[t]:
                buy = buy & held                 # 변동성 급등일: 신규 매수 중단
            forced = held & (age < cfg.min_hold_days)    # 최소 보유기간
            sel = (buy | hold | forced) & inv[t]
            if cfg.max_positions and cfg.max_positions < n_codes:
                pri = np.where(forced, np.inf, S[t])     # 최소 보유 종목을 먼저 남긴다
                sel = _top_k(sel, pri, cfg.max_positions)
            tgt = np.where(sel, W_raw[t], 0.0)
            tgt = _sector_cap(tgt, sectors, cfg.max_sector_weight)
            tgt = _cap_gross(tgt, cfg.max_gross * (cfg.regime_scale if risk_off[t] else 1.0))
            new = tgt.copy()
            if cfg.no_trade_band > 0:
                keep = (tgt > 0) & (h > 0) & (np.abs(tgt - h) < cfg.no_trade_band)
                new[keep] = h[keep]
        else:
            new = np.where(present[t], h, 0.0)   # 리밸런싱 사이: 그대로 보유
            tgt = new
        # 체결 제약: 살 수 없으면 늘리지 못하고, 팔 수 없으면 줄이지 못한다
        new = np.where(~can_buy[t] & (new > h), h, new)
        new = np.where(~can_sell[t] & (new < h), h, new)
        excess = new.sum() - cfg.max_gross
        if excess > 1e-12:                       # 매도가 막혀 한도를 넘으면 매수를 줄인다
            inc = np.clip(new - h, 0, None)
            if inc.sum() > 0:
                new -= inc * min(1.0, excess / inc.sum())
        blocked[t] = np.abs(new - tgt).sum()
        d = new - h
        buy, sell = np.clip(d, 0, None), np.clip(-d, 0, None)
        impact = 0.0
        if c.impact_coef > 0 and cfg.capital > 0:
            adv = A[t]
            part = np.where(np.isnan(adv) | (adv <= 0), 0.0, np.abs(d) * cfg.capital / np.maximum(adv, 1))
            impact = c.impact_coef * V[t] * np.sqrt(part)
        cost[t] = (buy * (c.fee + c.slippage + impact)).sum() + \
                  (sell * (c.fee + c.tax + c.slippage + impact)).sum()
        pnl = new * R[t]
        gross[t] = pnl.sum()
        contrib += pnl
        turn[t] = buy.sum() + sell.sum()
        expo[t] = new.sum()
        age = np.where(new > 1e-12, age + 1, 0)
        h = new * (1 + R[t]) / (1 + gross[t])

    idx = pd.DatetimeIndex(dates)
    net = gross - cost
    daily = pd.DataFrame({"gross": gross, "cost": cost, "net": net, "turnover": turn,
                          "exposure": expo, "blocked": blocked}, index=idx)
    m = strategy_metrics(daily["net"], daily["turnover"], daily["gross"], daily["exposure"])
    m["blocked_ann"] = float(blocked.mean() * 252)
    m["rebalances"] = n_rebal
    # 기준: 그날 투자 가능한 전 종목 동일가중 (비용 미반영)
    Rb = np.where(inv, R_raw, np.nan)
    with np.errstate(invalid="ignore"):
        cnt = np.sum(~np.isnan(Rb), axis=1)
        bench_ret = pd.Series(np.where(cnt > 0, np.nansum(Rb, axis=1) / np.maximum(cnt, 1), 0.0),
                              index=idx)
    b = strategy_metrics(bench_ret)
    m["excess_cagr"] = m["cagr"] - b["cagr"]
    return {"daily": daily, "metrics": m, "benchmark": b, "bench_daily": bench_ret,
            "contrib": pd.Series(contrib, index=codes)}


def cost_sensitivity(pred, cfg, multipliers=COST_SCENARIOS):
    """거래비용(수수료·세금·스프레드·시장충격)을 배수로 바꿔가며 성과 변화를 본다."""
    rows = []
    for k in multipliers:
        m = run_backtest(pred, cfg.with_(cost=cfg.cost.scaled(k)))["metrics"]
        rows.append({"cost_x": k, "cagr": m["cagr"], "sharpe": m["sharpe"], "mdd": m["mdd"]})
    return pd.DataFrame(rows)


def select_threshold(pred, cfg, grid, min_exposure=0.05, rebalance_grid=None, hold_grid=None):
    """
    val 예측으로 Sharpe(비용 차감)가 가장 높은 (매수 임계값, 리밸런싱 주기)를 고른다.
    grid      : 매수 임계값 후보 (점수 단위)
    hold_grid : grid 와 같은 길이의 보유 유지 임계값 (매도 기준). None 이면 매수 기준과 같다.
    순위 선택(cfg.top_frac > 0)이면 임계값은 쓰지 않고 리밸런싱 주기만 고른다.
    반환 (매수 임계값, 보유 임계값, 리밸런싱 주기, val Sharpe)
    """
    rebalance_grid = rebalance_grid or (cfg.rebalance_every,)
    if cfg.top_frac > 0:
        grid, hold_grid = [grid[0]], [grid[0]]
    hold_grid = hold_grid if hold_grid is not None else grid
    best, first = None, None
    for rb in rebalance_grid:
        for th, hth in zip(grid, hold_grid):
            p = pred.assign(score=pred["score"] - th, hold_score=pred["score"] - hth)
            m = run_backtest(p, cfg.with_(threshold=0.0, rebalance_every=rb))["metrics"]
            first = first or (th, hth, rb, m["sharpe"])
            if m.get("exposure", 0) < min_exposure:
                continue
            if best is None or m["sharpe"] > best[3]:
                best = (th, hth, rb, m["sharpe"])
    return best or first
