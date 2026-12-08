"""
데이터 로드

패널 형식: columns = [date, code, open, high, low, close, volume], (code, date) 정렬.
수정주가 기준 일봉을 가정한다.

생존편향 주의: 현재 상장 종목만 모으면 상장폐지 종목이 빠져 성과가 부풀려진다.
상장폐지 종목 CSV 도 같은 폴더에 넣으면 그대로 패널에 포함되고, 마지막 거래일 이후에는
포지션이 자동으로 사라진다 (해당 날짜 행이 없으므로).
"""
from pathlib import Path

import numpy as np
import pandas as pd

OHLCV = ["open", "high", "low", "close", "volume"]
NON_PRICE_FILES = {"names.csv", "universe.csv", "suspensions.csv", "sectors.csv"}


def _normalize(df, code):
    df = df.rename(columns={c: c.strip().lower() for c in df.columns})
    missing = [c for c in ["date"] + OHLCV if c not in df.columns]
    if missing:
        raise ValueError(f"[{code}] 필수 컬럼 없음: {missing}")
    df = df[["date"] + OHLCV].copy()
    df["date"] = pd.to_datetime(df["date"].astype(str))
    for c in OHLCV:
        df[c] = pd.to_numeric(df[c], errors="coerce").abs()
    df = df[df["close"] > 0].dropna(subset=["close"])
    df.insert(1, "code", str(code))
    return df.drop_duplicates("date").sort_values("date").reset_index(drop=True)


def load_csv(path, code=None):
    """CSV 한 개 로드. code 가 없으면 파일명(확장자 제외)을 종목코드로 쓴다."""
    path = Path(path)
    code = code or path.stem
    return _normalize(pd.read_csv(path, dtype={"date": str}), code)


def load_dir(directory, pattern="*.csv"):
    """폴더 안의 종목별 CSV 를 모두 읽어 하나의 패널로 합친다."""
    # export_ohlcv.py 가 남기는 종목명 목록 등 가격 파일이 아닌 CSV 는 뺀다
    files = sorted(f for f in Path(directory).glob(pattern) if f.name not in NON_PRICE_FILES)
    if not files:
        raise FileNotFoundError(f"{directory} 에 {pattern} 파일이 없습니다")
    return to_panel([load_csv(f) for f in files])


def to_panel(frames):
    panel = pd.concat(frames, ignore_index=True)
    return panel.sort_values(["code", "date"]).reset_index(drop=True)


def load_market(path, prefix="mkt"):
    """시장지수/ETF CSV (date, close 필수) → date, {prefix}_close"""
    df = pd.read_csv(path, dtype={"date": str})
    df = df.rename(columns={c: c.strip().lower() for c in df.columns})
    df["date"] = pd.to_datetime(df["date"].astype(str))
    out = df[["date", "close"]].rename(columns={"close": f"{prefix}_close"})
    return out.drop_duplicates("date").sort_values("date").reset_index(drop=True)


def align_events(panel, events, close_time="15:30", value_cols=None):
    """
    뉴스·공시 점수를 '실제로 쓸 수 있게 된 거래일'에 붙인다.

    events: columns = [code, published_at, <점수 컬럼들>]
        published_at 은 시각까지 포함한 공개 시각 (예: 2024-03-05 16:10).
    규칙: 장 마감(close_time) 이전 공개 → 당일 종가 시점에 이용 가능.
          장 마감 이후 또는 휴장일 공개 → 다음 거래일 종가 시점에 이용 가능.
    반환: panel 과 같은 행 순서의 DataFrame
          evt_count, evt_<col>_mean (이벤트 없는 날은 0)
    """
    ev = events.copy()
    ev["code"] = ev["code"].astype(str)
    ev["published_at"] = pd.to_datetime(ev["published_at"])
    if value_cols is None:
        value_cols = [c for c in ev.columns
                      if c not in ("code", "published_at")
                      and np.issubdtype(ev[c].dtype, np.number)]

    hh, mm = (int(x) for x in close_time.split(":"))
    cutoff = ev["published_at"].dt.normalize() + pd.Timedelta(hours=hh, minutes=mm)
    # 공개일 자체(마감 이전) 또는 공개일 다음날부터 사용 가능
    ev["avail_from"] = np.where(ev["published_at"] <= cutoff,
                                ev["published_at"].dt.normalize(),
                                ev["published_at"].dt.normalize() + pd.Timedelta(days=1))
    ev["avail_from"] = pd.to_datetime(ev["avail_from"])

    out = pd.DataFrame(index=panel.index)
    out["evt_count"] = 0.0
    for c in value_cols:
        out[f"evt_{c}_mean"] = 0.0

    for code, idx in panel.groupby("code").groups.items():
        e = ev[ev["code"] == code]
        if e.empty:
            continue
        dates = panel.loc[idx, "date"].to_numpy()
        # avail_from 이상인 첫 거래일에 배정 (휴장일 공개분은 다음 거래일로)
        pos = np.searchsorted(dates, e["avail_from"].to_numpy(), side="left")
        ok = pos < len(dates)
        if not ok.any():
            continue
        g = e[ok].assign(_row=np.asarray(idx)[pos[ok]])
        cnt = g.groupby("_row").size()
        out.loc[cnt.index, "evt_count"] = cnt.to_numpy(dtype=float)
        if value_cols:
            mean = g.groupby("_row")[value_cols].mean()
            for c in value_cols:
                out.loc[mean.index, f"evt_{c}_mean"] = mean[c].fillna(0).to_numpy()
    return out


def make_synthetic(n_days=2500, codes=("A", "B", "C", "D", "E"), start="2015-01-02",
                   seed=0, signal=0.06):
    """
    테스트·데모용 합성 패널.

    GARCH 형태의 변동성 군집과, 직전 5일 수익률에 대한 약한 반전 신호(signal)를 심는다.
    signal=0 이면 예측 불가능한 랜덤워크라서, 모델이 AUC 0.5 근처에 머물러야 정상이다.
    """
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(start, periods=n_days)
    mkt = rng.standard_normal(n_days) * 0.008
    frames = []
    for k, code in enumerate(codes):
        r = np.zeros(n_days)
        var = np.full(n_days, 0.015 ** 2)
        eps = rng.standard_normal(n_days)
        for t in range(1, n_days):
            var[t] = 0.02 ** 2 * 0.05 + 0.10 * r[t - 1] ** 2 + 0.85 * var[t - 1]
            past5 = r[max(0, t - 5):t].sum()
            mu = -signal * past5 / 5
            r[t] = mu + 0.8 * mkt[t] + np.sqrt(var[t]) * eps[t]
        close = 10_000 * (k + 1) * np.exp(np.cumsum(r))
        prev = np.concatenate([[close[0]], close[:-1]])
        gap = rng.standard_normal(n_days) * 0.003
        open_ = prev * np.exp(gap)
        spread = np.abs(rng.standard_normal(n_days)) * np.sqrt(var) * 0.8
        high = np.maximum(open_, close) * (1 + spread)
        low = np.minimum(open_, close) * (1 - spread)
        volume = rng.lognormal(12, 0.4, n_days) * (1 + 20 * np.abs(r))
        frames.append(pd.DataFrame({
            "date": dates, "code": code, "open": open_, "high": high,
            "low": low, "close": close, "volume": volume.round(),
        }))
    market = pd.DataFrame({"date": dates, "mkt_close": 2500 * np.exp(np.cumsum(mkt))})
    return to_panel(frames), market


# ---------------------------------------------------------------------------
# 유니버스 (point-in-time)
# ---------------------------------------------------------------------------
def _read_intervals(path_or_df, start_cols, end_cols):
    df = path_or_df if isinstance(path_or_df, pd.DataFrame) else \
        pd.read_csv(path_or_df, dtype={"code": str})
    df = df.rename(columns={c: c.strip().lower() for c in df.columns})
    df["code"] = df["code"].astype(str).str.strip()
    # Timestamp.min/max 는 numpy 단위 변환에서 넘칠 수 있어 넉넉한 고정 경계를 쓴다
    lo = pd.Series(pd.Timestamp("1900-01-01"), index=df.index)
    hi = pd.Series(pd.Timestamp("2200-12-31"), index=df.index)
    for c in start_cols:
        if c in df:
            v = pd.to_datetime(df[c], errors="coerce")
            lo = lo.where(v.isna() | (v <= lo), v)
    for c in end_cols:
        if c in df:
            v = pd.to_datetime(df[c], errors="coerce")
            hi = hi.where(v.isna() | (v >= hi), v)
    return pd.DataFrame({"code": df["code"], "start": lo, "end": hi})


def load_universe(path_or_df):
    """
    투자 가능 유니버스. 열: code, listed_from, listed_to, universe_start, universe_end (빈칸 = 제한 없음)
    한 종목이 지수에 빠졌다 다시 들어오면 여러 줄로 적는다.
    유효 구간 = [max(listed_from, universe_start), min(listed_to, universe_end)]
    """
    return _read_intervals(path_or_df, ("listed_from", "universe_start"),
                           ("listed_to", "universe_end"))


def load_suspensions(path_or_df):
    """거래정지 구간. 열: code, suspended_from, suspended_to (또는 start, end)"""
    return _read_intervals(path_or_df, ("suspended_from", "start"), ("suspended_to", "end"))


def in_intervals(panel, intervals):
    """panel 행별로 (code, date) 가 intervals 의 어느 구간에 들어가는지 (bool 배열)"""
    out = np.zeros(len(panel), bool)
    if intervals is None or len(intervals) == 0:
        return out
    dates = panel["date"].to_numpy()
    codes = panel["code"].to_numpy()
    for _, r in intervals.iterrows():
        m = codes == r["code"]
        if m.any():
            lo = pd.Timestamp(r["start"]).to_datetime64()
            hi = pd.Timestamp(r["end"]).to_datetime64()
            out |= m & (dates >= lo) & (dates <= hi)
    return out


def survivorship_warning(panel, universe=None):
    """유니버스 정보 없이 모든 종목이 마지막 날까지 살아 있으면 생존편향 경고 문구를 돌려준다."""
    if universe is not None:
        return None
    last = panel.groupby("code")["date"].max()
    if (last == panel["date"].max()).all():
        return ("모든 종목이 마지막 날까지 상장돼 있습니다. 상장폐지 종목과 당시 유니버스가 빠졌다면 "
                "생존편향으로 성과가 부풀려집니다 (--universe 로 유니버스 파일 지정 권장).")
    return None


def load_sectors(path_or_df):
    """업종 분류. 열: code, sector (예: 005930, 반도체). 없는 종목은 '기타'로 본다."""
    df = path_or_df if isinstance(path_or_df, pd.DataFrame) else \
        pd.read_csv(path_or_df, dtype={"code": str}, encoding="utf-8-sig")
    df = df.rename(columns=str.lower)
    if not {"code", "sector"} <= set(df.columns):
        raise ValueError("업종 CSV 에는 code, sector 열이 필요합니다.")
    df["code"] = df["code"].astype(str).str.strip()
    df["sector"] = df["sector"].astype(str).str.strip()
    return df[["code", "sector"]].drop_duplicates("code")
