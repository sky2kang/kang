"""
Feature 생성 — 모든 값은 t일 종가 시점까지의 데이터만 사용한다.

rolling / ewm / shift(+k) 만 쓰고 shift(-k) 는 쓰지 않는다.
tests/test_prediction.py 의 '미래 절단 테스트'가 이를 검증한다:
뒤쪽 데이터를 잘라내도 앞쪽 행의 feature 값이 바뀌지 않아야 한다.
"""
import numpy as np
import pandas as pd


def _rsi(close, n=14):
    diff = close.diff()
    up = diff.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    down = (-diff.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    rs = up / down.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(100.0).where(down.notna())


def _single(g):
    c, h, l, o, v = g["close"], g["high"], g["low"], g["open"], g["volume"]
    lr = np.log(c / c.shift(1))
    f = pd.DataFrame(index=g.index)

    f["ret_1"] = lr
    f["ret_5"] = lr.rolling(5).sum()
    f["ret_20"] = lr.rolling(20).sum()
    f["ret_60"] = lr.rolling(60).sum()
    f["ret_120"] = lr.rolling(120).sum()          # 장기 모멘텀
    f["mom_12_1"] = f["ret_120"] - f["ret_20"]    # 최근 1개월을 뺀 모멘텀 (단기 반전 분리)
    f["gap"] = np.log(o / c.shift(1))
    f["overnight_5"] = f["gap"].rolling(5).sum()  # 최근 5일 밤사이(전일 종가→시가) 수익
    f["intraday"] = np.log(c / o)
    f["hl_range"] = (h - l) / c

    for n in (5, 20, 60):
        f[f"ma_ratio_{n}"] = c / c.rolling(n).mean() - 1

    f["rsi_14"] = _rsi(c) / 100 - 0.5

    ema12 = c.ewm(span=12, adjust=False, min_periods=12).mean()
    ema26 = c.ewm(span=26, adjust=False, min_periods=26).mean()
    macd = (ema12 - ema26) / c
    sig = macd.ewm(span=9, adjust=False, min_periods=9).mean()
    f["macd"] = macd
    f["macd_hist"] = macd - sig

    tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    f["atr_14"] = tr.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean() / c

    ma20, sd20 = c.rolling(20).mean(), c.rolling(20).std()
    f["bb_pos"] = (c - ma20) / (2 * sd20)
    f["bb_width"] = 4 * sd20 / ma20

    logv = np.log1p(v)
    f["vol_chg_1"] = logv.diff()
    f["vol_ratio_20"] = logv - logv.rolling(20).mean()
    value = c * v
    f["log_value_20"] = np.log1p(value.rolling(20).mean())        # 거래대금 (유동성)
    f["amihud_20"] = np.log1p(1e9 * (lr.abs() / value.replace(0, np.nan)).rolling(20).mean())

    f["rv_5"] = lr.rolling(5).std()
    f["rv_20"] = lr.rolling(20).std()
    f["rv_60"] = lr.rolling(60).std()
    f["rv_ratio"] = f["rv_5"] / f["rv_20"]
    f["rv_regime"] = f["rv_20"] / f["rv_20"].rolling(120).mean()  # 변동성 국면 (평소 대비)
    return f


def build_features(panel):
    """종목별로 기술지표를 계산해 panel 과 같은 인덱스의 DataFrame 을 돌려준다."""
    parts = [_single(g) for _, g in panel.groupby("code", sort=False)]
    return pd.concat(parts).loc[panel.index]


def add_market_features(panel, feats, market, prefix="mkt"):
    """
    시장지수(KOSPI, KODEX200 등) feature 를 붙인다.
    market: date, {prefix}_close
    """
    m = market.sort_values("date").copy()
    lr = np.log(m[f"{prefix}_close"] / m[f"{prefix}_close"].shift(1))
    m[f"{prefix}_ret_1"] = lr
    m[f"{prefix}_ret_5"] = lr.rolling(5).sum()
    m[f"{prefix}_ret_20"] = lr.rolling(20).sum()
    m[f"{prefix}_rv_20"] = lr.rolling(20).std()
    cols = [f"{prefix}_ret_1", f"{prefix}_ret_5", f"{prefix}_ret_20", f"{prefix}_rv_20"]
    # 시장 휴장일과 종목 거래일이 어긋나면 직전 시장값을 쓴다 (asof)
    merged = pd.merge_asof(panel[["date"]].reset_index().sort_values("date"),
                           m[["date"] + cols], on="date", direction="backward")
    merged = merged.set_index("index").loc[panel.index]
    out = feats.copy()
    for col in cols:
        out[col] = merged[col].to_numpy()
    out["excess_ret_5"] = out["ret_5"] - out[f"{prefix}_ret_5"]
    out["excess_ret_20"] = out["ret_20"] - out[f"{prefix}_ret_20"]
    return out


def add_cross_section_features(panel, feats, cols=("ret_5", "ret_20", "vol_ratio_20")):
    """같은 날 종목 간 순위(0~1). 종목이 2개 이상일 때만 의미가 있다."""
    out = feats.copy()
    for c in cols:
        out[f"{c}_xrank"] = feats[c].groupby(panel["date"]).rank(pct=True) - 0.5
    return out


def add_sector_features(panel, feats, sectors):
    """
    업종 상대강도: 종목 수익 - 같은 날 같은 업종 평균 수익 (같은 업종 종목이 하나면 0)
    sectors: code, sector
    """
    sec = panel["code"].astype(str).map(sectors.set_index("code")["sector"].astype(str))
    sec = sec.fillna("기타")
    out = feats.copy()
    for c in ("ret_5", "ret_20"):
        out[f"sector_rel_{c[4:]}"] = feats[c] - feats[c].groupby([panel["date"], sec]).transform("mean")
    return out


def market_state(panel, market=None, ma=20, spike=1.5):
    """
    날짜별 시장 국면 (t일 종가까지의 데이터만 사용 → t+1일 체결 판단에 쓴다)
      mkt_risk_off  : 시장 지수가 ma 일 이동평균 아래
      mkt_vol_spike : 시장 20일 변동성이 직전 1년 중앙값의 spike 배 초과
    시장 지수가 없으면 종목들의 동일가중 지수로 대신한다.
    반환: panel 과 같은 인덱스의 DataFrame
    """
    if market is not None:
        m = market.sort_values("date").set_index("date")["mkt_close"]
        lr = np.log(m / m.shift(1))
    else:
        c = panel.pivot_table(index="date", columns="code", values="close").sort_index()
        lr = np.log(c / c.shift(1)).mean(axis=1)
        m = np.exp(lr.fillna(0).cumsum())
    rv = lr.rolling(20).std()
    st = pd.DataFrame({
        "mkt_risk_off": (m < m.rolling(ma).mean()).astype(float),
        "mkt_vol_spike": (rv > spike * rv.rolling(250, min_periods=60).median()).astype(float),
    })
    st.index.name = "date"
    merged = pd.merge_asof(panel[["date"]].reset_index().sort_values("date"),
                           st.reset_index().sort_values("date"), on="date", direction="backward")
    return merged.set_index("index").loc[panel.index, ["mkt_risk_off", "mkt_vol_spike"]].fillna(0.0)
