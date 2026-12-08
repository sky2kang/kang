"""
예측 대상 — 미래 값을 쓰는 유일한 모듈. 여기서 만든 컬럼은 절대 feature 로 쓰지 않는다.

  fwd_ret_1 = log(Close[t+1] / Close[t])
  fwd_dir   = 1 if fwd_ret_1 > cost_threshold else 0
  fwd_vol_5 = std(log return[t+1 .. t+5])
"""
import numpy as np
import pandas as pd

TARGET_COLS = ["fwd_ret_1", "fwd_dir", "fwd_vol_5"]
HORIZON = 5  # 가장 긴 target 이 내다보는 거래일 수 → purge 길이


def build_targets(panel, cost_threshold=0.0):
    parts = []
    for _, g in panel.groupby("code", sort=False):
        lr = np.log(g["close"] / g["close"].shift(1))
        t = pd.DataFrame(index=g.index)
        t["fwd_ret_1"] = lr.shift(-1)
        t["fwd_dir"] = (t["fwd_ret_1"] > cost_threshold).astype(float).where(t["fwd_ret_1"].notna())
        t["fwd_vol_5"] = lr.rolling(HORIZON).std().shift(-HORIZON)
        parts.append(t)
    return pd.concat(parts).loc[panel.index]
