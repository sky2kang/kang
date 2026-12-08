"""
예측 대상과 체결 조건 — 미래 값을 쓰는 유일한 모듈. 여기서 만든 컬럼은 절대 feature 로 쓰지 않는다.

체결 시점 (execution)
  "open"  (기본): t일 종가까지의 정보로 신호 → t+1일 시가에 체결 → 다음 리밸런싱(t+2일 시가)까지 보유
                 fwd_ret_1 = log(Open[t+2] / Open[t+1])
  "close" (비교용): t일 종가 정보로 t일 종가에 체결한다고 가정 (같은 봉 체결 — 실제로는 불가능)
                 fwd_ret_1 = log(Close[t+1] / Close[t])

  fwd_ret_h = horizon 일 보유 수익 — 모델이 맞히려는 값 (horizon=1 이면 fwd_ret_1 과 같다)
             open : log(Open[t+1+h] / Open[t+1]),  close : log(Close[t+h] / Close[t])
  fwd_dir   = 1 if fwd_ret_h > cost_threshold else 0
  fwd_vol_5 = std(종가 로그수익률[t+1 .. t+5])

  백테스트의 일간 손익은 항상 fwd_ret_1(하루 보유 수익)로 계산한다. 예측 기간을 길게 잡으면
  하루짜리 잡음이 줄고 신호가 천천히 바뀌어 거래가 줄어든다.

체결 조건 (build_execution) — 백테스트에서만 쓴다
  can_buy  : t+1일 거래가 있고(거래량 > 0, 거래정지 아님) 시가가 상한가가 아님
  can_sell : t+1일 거래가 있고 시가가 하한가가 아님
  adv      : t일까지 20일 평균 거래대금 (시장충격·주문 비율 계산용, t일에 알 수 있는 값)
"""
import numpy as np
import pandas as pd

TARGET_COLS = ["fwd_ret_1", "fwd_ret_h", "fwd_dir", "fwd_vol_5"]
HORIZON = 5  # 변동성 target 이 내다보는 거래일 수 → purge 최소 길이


def purge_length(horizon=1, execution="open"):
    """train·val 끝에서 버릴 거래일 수: 가장 멀리 내다보는 target 의 길이"""
    return max(HORIZON, horizon + (1 if execution == "open" else 0))


EXECUTIONS = ("open", "close")
# 가격제한폭: 2015-06-15 부터 ±30%, 이전 ±15%. 호가 단위 반올림을 감안해 98% 수준에서 판정
LIMIT_CHANGE_DATE = pd.Timestamp("2015-06-15")


def build_targets(panel, cost_threshold=0.0, execution="open", horizon=1):
    if execution not in EXECUTIONS:
        raise ValueError(f"execution 은 {EXECUTIONS} 중 하나여야 합니다: {execution}")
    if horizon < 1:
        raise ValueError("horizon 은 1 이상이어야 합니다")
    parts = []
    for _, g in panel.groupby("code", sort=False):
        lr = np.log(g["close"] / g["close"].shift(1))
        t = pd.DataFrame(index=g.index)
        if execution == "open":
            t["fwd_ret_1"] = np.log(g["open"].shift(-2) / g["open"].shift(-1))
            t["fwd_ret_h"] = np.log(g["open"].shift(-1 - horizon) / g["open"].shift(-1))
        else:
            t["fwd_ret_1"] = lr.shift(-1)
            t["fwd_ret_h"] = np.log(g["close"].shift(-horizon) / g["close"])
        t["fwd_dir"] = (t["fwd_ret_h"] > cost_threshold).astype(float).where(t["fwd_ret_h"].notna())
        t["fwd_vol_5"] = lr.rolling(HORIZON).std().shift(-HORIZON)
        parts.append(t)
    return pd.concat(parts).loc[panel.index]


def limit_rate(dates):
    d = pd.to_datetime(pd.Series(dates))
    return np.where(d < LIMIT_CHANGE_DATE, 0.15, 0.30) * 0.98


def build_execution(panel, execution="open", halted=None, adv_window=20):
    """
    panel 과 같은 행 순서로 can_buy, can_sell, adv 를 돌려준다.
    halted: panel 행별 거래정지 여부 (bool 배열, 선택). 그 날짜에는 사고팔 수 없다.
    execution="close" 면 체결일이 t 자신이므로 t일 기준으로 판정한다.
    """
    halted = np.zeros(len(panel), bool) if halted is None else np.asarray(halted, bool)
    h = pd.Series(halted, index=panel.index)
    parts = []
    for _, g in panel.groupby("code", sort=False):
        e = pd.DataFrame(index=g.index)
        traded = (g["volume"] > 0) & ~h.loc[g.index]
        if execution == "open":
            nxt_open, prev_close = g["open"].shift(-1), g["close"]
            nxt_traded = traded.shift(-1).astype("boolean").fillna(False).astype(bool)
            lim = pd.Series(limit_rate(g["date"].shift(-1).fillna(g["date"].iloc[-1])), index=g.index)
        else:
            nxt_open, prev_close = g["close"], g["close"].shift(1)
            nxt_traded = traded
            lim = pd.Series(limit_rate(g["date"]), index=g.index)
        chg = (nxt_open / prev_close - 1).fillna(0.0)
        e["can_buy"] = nxt_traded & (chg < lim)
        e["can_sell"] = nxt_traded & (chg > -lim)
        e["adv"] = (g["close"] * g["volume"]).rolling(adv_window, min_periods=5).mean()
        parts.append(e)
    return pd.concat(parts).loc[panel.index]
