"""
Paper trading — 고정 모델의 신호를 모의투자 계좌에서 실제로 주문해 백테스트 가정과 비교한다.

흐름 (백테스트와 같은 시간축)
  t일 장 마감 후  make_signals : 고정 모델로 t일 종가까지의 데이터에서 목표 비중을 만든다
  t+1일 시가      PaperTrader  : 목표 비중 → 주문 수량, 시장가 주문 (시가 동시호가)
  이후            slippage_report / pnl_report : 체결가와 t+1일 시가의 차이를 비용 모델과 비교

이 모듈은 키움·PyQt 에 의존하지 않는다. 주문은 broker 객체를 통해 보낸다.
  SimBroker                  : 합성 가격으로 체결하는 dry-run 용 (키움 없이 실행)
  core.paper_broker.KiwoomBroker : 키움 모의투자 계좌 (32비트 Python)

안전장치
  - 모의투자 계좌가 아니면 거부한다 (broker.is_mock()).
  - 장 운영 시간(평일 08:30~15:20, 시가 동시호가 포함) 밖에서는 주문하지 않는다.
  - 같은 신호일·종목·방향의 주문은 한 번만 보낸다 (order_key 로 로그를 확인).
  - 일일 손실 한도에 닿으면 관리 종목을 모두 시장가로 팔고 그날은 더 사지 않는다.
"""
import datetime as _dt
import math
from pathlib import Path

import numpy as np
import pandas as pd

from .backtest import _target_weights

ORDER_COLS = [
    "row_id", "order_key", "run_id", "mode", "signal_date", "signal_time", "trade_date",
    "code", "side", "qty", "held_qty", "target_qty", "target_weight", "ref_close",
    "vol_hat", "adv", "order_time", "api_ret", "order_no", "status", "fill_qty",
    "fill_price", "fill_time", "intended_price", "slippage_bps", "error", "note",
]
EQUITY_COLS = ["time", "date", "event", "equity", "cash", "note"]
# 이 상태의 주문이 이미 있으면 같은 order_key 를 다시 보내지 않는다
ACTIVE = ("sent", "accepted", "partial", "filled")
MARKET_OPEN, MARKET_CLOSE = "08:30", "15:20"   # 시가 동시호가 시작 ~ 종가 동시호가 시작


class RefuseError(RuntimeError):
    """안전장치 위반 — 주문을 시작하지 않는다."""


# ---------------------------------------------------------------------------
# 1. 신호 (t일 장 마감 후)
# ---------------------------------------------------------------------------
def make_signals(bundle, panel, market=None, events=None, asof=None, log=print):
    """
    고정 모델로 asof(기본: 데이터의 마지막 날) 목표 비중을 만든다.
    반환 DataFrame: signal_date, code, raw_score, score, vol_hat, adv, close, target_weight
    목표 비중은 prediction.backtest._target_weights 를 그대로 쓴다 (체결 제약 전 비중).
    """
    from .pipeline import build_dataset     # 순환 import 방지

    codes = set(bundle.codes)
    have = set(panel["code"].astype(str))
    missing = sorted(codes - have)
    extra = sorted(have - codes)
    if missing:
        log(f"경고: 고정 모델 학습 종목 중 데이터가 없는 종목 {len(missing)}개: {missing[:10]}")
    if extra:
        log(f"참고: 고정 모델이 검증하지 않은 종목 {len(extra)}개는 제외합니다: {extra[:10]}")
    panel = panel[panel["code"].astype(str).isin(codes)].reset_index(drop=True)
    if panel.empty:
        raise ValueError("고정 모델의 종목과 겹치는 데이터가 없습니다.")

    ds, meta = build_dataset(panel, market, events, bundle.label_cost, bundle.execution)
    bundle.check_features(ds.feature_names)
    bt = bundle.backtest
    todo = [n for n, on in (("최소 보유기간", getattr(bt, "min_hold_days", 0)),
                            ("순위 선택", getattr(bt, "top_frac", 0)),
                            ("시장 국면 필터", getattr(bt, "regime_filter", False)),
                            ("업종 상한", getattr(bt, "max_sector_weight", 0))) if on]
    if todo:
        log("경고: paper trading 신호는 아직 " + ", ".join(todo) + " 을(를) 적용하지 않습니다 "
            "(매수 임계값·리밸런싱 주기·무거래 구간만 적용). 백테스트와 결과가 다를 수 있습니다.")
    dates = pd.to_datetime(meta["date"])
    asof = dates.max() if asof is None else pd.Timestamp(asof)
    idx = np.where(dates.to_numpy() == np.datetime64(asof))[0]
    if len(idx) == 0:
        raise ValueError(f"{asof.date()} 의 feature 행이 없습니다 (데이터·휴장일 확인).")
    last = panel.groupby("code")["date"].max()
    stale = sorted(last[last < asof].index.astype(str))
    if stale:
        log(f"경고: {asof.date()} 데이터가 없는 종목 {len(stale)}개는 신호에서 빠집니다: {stale[:10]}")

    raw = bundle.raw_score(ds, idx)
    score = bundle.score(ds, idx)
    vh = bundle.vol_hat(ds, idx)
    m = meta.iloc[idx].reset_index(drop=True)
    adv = m["adv"].to_numpy(float)
    inv = m["investable"].to_numpy(bool)
    W = _target_weights(score[None, :], vh[None, :], adv[None, :], inv[None, :],
                        bundle.backtest, bundle.n_codes)[0]
    close = panel.set_index(["date", "code"])["close"]
    sig = pd.DataFrame({
        "signal_date": asof.strftime("%Y-%m-%d"), "code": m["code"].astype(str),
        "raw_score": raw, "score": score, "vol_hat": vh, "adv": adv,
        "close": [float(close.loc[(asof, c)]) for c in m["code"]],
        "target_weight": W, "model": bundle.name,
        "rebalance_every": int(bundle.backtest.rebalance_every),
        "no_trade_band": float(bundle.backtest.no_trade_band),
        "rebalance_day": True,
        "generated_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })
    return sig.sort_values("code").reset_index(drop=True)


# ---------------------------------------------------------------------------
# 2. 주문 계획
# ---------------------------------------------------------------------------
def order_key(signal_date, code, side):
    return f"{signal_date}|{code}|{side}"


def is_rebalance_day(asof, last_rebalance, trading_dates, every):
    """마지막 리밸런싱일 뒤 거래일 수가 every 이상이면 리밸런싱한다 (백테스트와 같은 주기)."""
    if last_rebalance is None or every <= 1:
        return True
    d = pd.DatetimeIndex(pd.to_datetime(trading_dates)).unique()
    n = int(((d > pd.Timestamp(last_rebalance)) & (d <= pd.Timestamp(asof))).sum())
    return n >= every


def plan_orders(signals, holdings, capital, prices=None, managed=None, cash=None,
                cash_buffer=0.98):
    """
    목표 비중 → 주문 목록 (매도 먼저, 그다음 매수).
      holdings : {code: 보유수량}
      capital  : 비중을 곱할 운용 금액 (원)
      prices   : {code: 수량 계산 기준가} — 기본은 신호일 종가 (시가는 아직 모른다)
      managed  : 이 전략이 관리하는 종목. 여기 속하지만 신호가 0 이거나 없는 보유 종목은 판다.
                 기본은 신호에 있는 종목. 그 밖의 보유 종목은 건드리지 않는다.
      cash     : 주문가능금액. 주면 매수 금액이 (cash + 매도 대금) × cash_buffer 를 넘지 않게 줄인다.
    """
    sd = str(signals["signal_date"].iloc[0]) if len(signals) else ""
    # 리밸런싱 주기 사이의 날: 보유를 그대로 둔다 (백테스트와 같은 규칙)
    if "rebalance_day" in signals and len(signals) and not bool(signals["rebalance_day"].iloc[0]):
        return []
    band = float(signals["no_trade_band"].iloc[0]) if "no_trade_band" in signals and len(signals) \
        else 0.0
    sig = signals.set_index("code")
    managed = set(sig.index) if managed is None else set(managed) | set(sig.index)
    prices = prices or {}
    rows = []
    for code in sorted(managed | {c for c in holdings if c in managed}):
        held = int(holdings.get(code, 0))
        if code in sig.index:
            s = sig.loc[code]
            w, ref = float(s["target_weight"]), float(prices.get(code, s["close"]))
            vh, adv = float(s["vol_hat"]), float(s["adv"])
        else:
            w, ref, vh, adv = 0.0, float(prices.get(code, np.nan)), np.nan, np.nan
        tgt = int(math.floor(w * capital / ref)) if w > 0 and ref > 0 else 0
        # 무거래 구간: 계속 보유할 종목은 비중 차이가 band 미만이면 거래하지 않는다
        if band > 0 and w > 0 and held > 0 and ref > 0 and capital > 0 \
                and abs(w - held * ref / capital) < band:
            continue
        d = tgt - held
        if d == 0:
            continue
        side = "BUY" if d > 0 else "SELL"
        rows.append({"order_key": order_key(sd, code, side), "signal_date": sd, "code": code,
                     "side": side, "qty": abs(d), "held_qty": held, "target_qty": tgt,
                     "target_weight": w, "ref_close": ref, "vol_hat": vh, "adv": adv})
    sells = [r for r in rows if r["side"] == "SELL"]
    buys = [r for r in rows if r["side"] == "BUY"]
    if cash is not None and buys:
        budget = (cash + sum(r["qty"] * r["ref_close"] for r in sells
                             if np.isfinite(r["ref_close"]))) * cash_buffer
        need = sum(r["qty"] * r["ref_close"] for r in buys)
        if need > budget > 0:
            k = budget / need
            for r in buys:
                r["qty"] = int(math.floor(r["qty"] * k))
                r["note"] = f"현금 부족으로 {k:.0%} 로 축소"
            buys = [r for r in buys if r["qty"] > 0]
        elif budget <= 0:
            buys = []
    return sells + buys


# ---------------------------------------------------------------------------
# 3. 로그
# ---------------------------------------------------------------------------
class OrderLog:
    """주문 한 건 = 한 행. 체결이 오면 같은 행을 갱신하고 CSV 전체를 다시 쓴다 (건수가 적다)."""

    def __init__(self, path):
        self.path = Path(path)
        if self.path.is_file():
            df = pd.read_csv(self.path, dtype=str, keep_default_na=False)
            self.rows = df.reindex(columns=ORDER_COLS, fill_value="").to_dict("records")
        else:
            self.rows = []

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(self.rows, columns=ORDER_COLS).to_csv(self.path, index=False,
                                                           encoding="utf-8-sig")

    def frame(self):
        return pd.DataFrame(self.rows, columns=ORDER_COLS)

    def add(self, **kw):
        row = {c: "" for c in ORDER_COLS}
        row.update({k: ("" if v is None else v) for k, v in kw.items() if k in row})
        row["row_id"] = f"{kw.get('run_id', '')}-{len(self.rows) + 1:05d}"
        self.rows.append(row)
        self.save()
        return row

    def update(self, row, **kw):
        row.update({k: v for k, v in kw.items() if k in row})
        self.save()

    def is_active(self, key):
        """
        중복 주문 방지: 같은 신호일·종목으로 이미 보냈고 거부·오류가 아닌 주문이 있는가.
        방향은 따지지 않는다. 같은 신호를 다시 돌리면 그사이 바뀐 잔고로 반대 방향 잔주문이
        생기는데, 이것도 막아야 신호 하나에 종목당 주문 하나가 된다. 청산(FLATTEN) 키는 따로 본다.
        """
        sd, code, side = key.split("|")
        if side == "FLATTEN":
            return any(r["order_key"] == key and r["status"] in ACTIVE for r in self.rows)
        prefix = f"{sd}|{code}|"
        return any(r["order_key"].startswith(prefix) and not r["order_key"].endswith("|FLATTEN")
                   and r["status"] in ACTIVE for r in self.rows)

    def pending(self, code, side, trade_date):
        """그날 체결 대기 중인 같은 종목·방향 주문 중 주문번호가 아직 없는 것 (접수 이벤트 매칭용)"""
        for r in self.rows:
            if r["code"] == code and r["side"] == side and r["trade_date"] == trade_date                     and not r["order_no"] and r["status"] in ("sent", "accepted", "partial"):
                return r
        return None

    def by_order_no(self, order_no, trade_date, code):
        """키움 주문번호는 날마다 새로 매겨지므로 같은 거래일·종목 안에서만 찾는다."""
        for r in self.rows:
            if order_no and str(r["order_no"]) == str(order_no) and r["trade_date"] == trade_date                     and r["code"] == code:
                return r
        return None


class EquityLog:
    def __init__(self, path):
        self.path = Path(path)

    def add(self, event, equity, cash=None, note="", now=None):
        now = now or _dt.datetime.now()
        row = pd.DataFrame([{"time": now.strftime("%Y-%m-%d %H:%M:%S"),
                             "date": now.strftime("%Y-%m-%d"), "event": event,
                             "equity": equity, "cash": cash, "note": note}], columns=EQUITY_COLS)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        row.to_csv(self.path, mode="a", header=not self.path.is_file(), index=False,
                   encoding="utf-8-sig")

    def frame(self):
        if not self.path.is_file():
            return pd.DataFrame(columns=EQUITY_COLS)
        return pd.read_csv(self.path, encoding="utf-8-sig")

    def day_start(self, date):
        """그날 처음 기록한 평가금액 (손실 한도 기준). 재시작해도 같은 기준을 쓴다."""
        df = self.frame()
        d = df[(df["date"] == date) & (df["event"] == "start")]
        return float(d["equity"].iloc[0]) if len(d) else None

    def halted(self, date):
        df = self.frame()
        return bool(((df["date"] == date) & (df["event"] == "halt")).any())


# ---------------------------------------------------------------------------
# 4. 안전장치
# ---------------------------------------------------------------------------
def order_window_ok(now, start=MARKET_OPEN, end=MARKET_CLOSE):
    """평일 start ≤ 시각 < end 일 때만 주문한다. 공휴일은 키움이 거부하고 로그에 남는다."""
    if now.weekday() >= 5:
        return False, f"주말 ({now:%Y-%m-%d %a})"
    hm = now.strftime("%H:%M")
    if not (start <= hm < end):
        return False, f"장 운영 시간 밖 ({hm}, 허용 {start}~{end})"
    return True, ""


class LossGuard:
    """그날 시작 평가금액 대비 손실이 limit(예: 0.02 = -2%) 이상이면 breached."""

    def __init__(self, limit):
        if not 0 < limit < 1:
            raise ValueError("손실 한도는 0 과 1 사이 비율이어야 합니다 (예: 0.02)")
        self.limit = limit
        self.start_equity = None

    def start(self, equity):
        self.start_equity = float(equity)

    def loss(self, equity):
        if not self.start_equity:
            return 0.0
        return float(equity) / self.start_equity - 1

    def breached(self, equity):
        return self.loss(equity) <= -self.limit


# ---------------------------------------------------------------------------
# 5. dry-run 브로커 (합성 가격)
# ---------------------------------------------------------------------------
class SimBroker:
    """
    키움 없이 주문 흐름을 시험하는 가상 모의계좌.
      시가   = 신호일 종가 × exp(N(0, gap_sd))   (opens 를 주면 그 값)
      체결가 = 시가 × (1 ± (half_spread + |N(0, noise_bps)|))  — 매수는 위, 매도는 아래
      fill_prob 확률로 체결되고 나머지는 미체결로 남는다.
    수수료·세금은 체결 대금에 CostModel 비율로 현금에서 뺀다.
    """
    account = "SIM-0000"

    def __init__(self, closes, cash=1e8, holdings=None, opens=None, seed=0, gap_sd=0.004,
                 half_spread_bps=5.0, noise_bps=5.0, fill_prob=1.0, fee=0.00015, tax=0.0018,
                 mock=True, order_seq=0):
        self.rng = np.random.default_rng(seed)
        self.closes = {str(k): float(v) for k, v in closes.items()}
        self.opens = {str(k): float(v) for k, v in (opens or {}).items()}
        for c, p in self.closes.items():
            self.opens.setdefault(c, p * float(np.exp(self.rng.normal(0, gap_sd))))
        self.prices = dict(self.opens)
        self.cash = float(cash)
        self.holdings = {str(k): int(v) for k, v in (holdings or {}).items()}
        self.half_spread, self.noise = half_spread_bps / 1e4, noise_bps / 1e4
        self.fill_prob, self.fee, self.tax = fill_prob, fee, tax
        self._mock = mock
        self.on_fill = None
        self.sent = []
        self._n = order_seq          # 주문번호 일련번호 (dry-run 을 이어 돌릴 때 이어 받는다)

    def is_mock(self):
        return self._mock

    def snapshot(self):
        eq = self.cash + sum(q * self.prices.get(c, self.closes.get(c, 0.0))
                             for c, q in self.holdings.items())
        return {"equity": eq, "cash": self.cash, "holdings": dict(self.holdings),
                "prices": dict(self.prices)}

    def open_price(self, code):
        return self.opens.get(code)

    def move_prices(self, ret):
        """모든 가격을 ret 만큼 움직인다 (손실 한도 시험용)"""
        self.prices = {c: p * (1 + ret) for c, p in self.prices.items()}

    def send_order(self, code, side, qty):
        self._n += 1
        order_no = f"S{self._n:06d}"
        self.sent.append((code, side, qty, order_no))
        if code not in self.prices:
            return -302, order_no                         # 키움: 종목 없음 류 오류 흉내
        if self.rng.random() > self.fill_prob:
            if self.on_fill:
                self.on_fill(order_no=order_no, code=code, side=side, status="accepted",
                             cum_qty=0, price=0.0)
            return 0, order_no
        if side == "SELL":
            qty = min(qty, self.holdings.get(code, 0))
        sign = 1 if side == "BUY" else -1
        px = self.prices[code] * (1 + sign * (self.half_spread + abs(self.rng.normal(0, self.noise))))
        val = qty * px
        if side == "BUY":
            self.cash -= val * (1 + self.fee)
            self.holdings[code] = self.holdings.get(code, 0) + qty
        else:
            self.cash += val * (1 - self.fee - self.tax)
            self.holdings[code] = self.holdings.get(code, 0) - qty
            if self.holdings[code] <= 0:
                self.holdings.pop(code)
        if self.on_fill:
            self.on_fill(order_no=order_no, code=code, side=side, status="filled",
                         cum_qty=qty, price=px)
        return 0, order_no

    def process_events(self, ms=0):
        pass


# ---------------------------------------------------------------------------
# 6. 실행기
# ---------------------------------------------------------------------------
class PaperTrader:
    """
    broker 인터페이스
      is_mock() -> bool
      snapshot() -> {equity, cash, holdings{code: qty}, prices{code: price}}
      send_order(code, side, qty) -> (ret, order_no or "")   ret 0 = 접수 성공
      on_fill   : broker 가 체결·접수 때 호출 (order_no, code, side, status, cum_qty, price)
      open_price(code) -> 당일 시가 (모르면 None)
      process_events(ms)
    """

    def __init__(self, broker, order_log, equity_log, loss_limit=0.02, capital=None,
                 managed=None, clock=None, mode="live", run_id=None, log=print):
        self.broker = broker
        self.olog = order_log
        self.elog = equity_log
        self.guard = LossGuard(loss_limit)
        self.capital = capital
        self.managed = set(managed or [])
        self.clock = clock or _dt.datetime.now
        self.mode = mode
        self.run_id = run_id or self.clock().strftime("%Y%m%d%H%M%S")
        self.log = log
        self.halted = False
        broker.on_fill = self.on_fill

    # ── 공통 ─────────────────────────────────────────────────────────────
    def _now(self):
        return self.clock().strftime("%Y-%m-%d %H:%M:%S")

    def _today(self):
        return self.clock().strftime("%Y-%m-%d")

    def _check_mock(self):
        if not self.broker.is_mock():
            raise RefuseError("모의투자 계좌가 아닙니다. paper trading 은 모의투자 서버에서만 주문합니다.")

    def _send(self, plan, signal_time="", note=""):
        """중복·시간 확인 후 주문 1건 전송, 로그 기록. 반환: 로그 행"""
        base = {"run_id": self.run_id, "mode": self.mode, "signal_time": signal_time,
                "trade_date": self._today()}
        base.update(plan)
        base["note"] = "; ".join(x for x in (plan.get("note", ""), note) if x)
        if self.olog.is_active(plan["order_key"]):
            self.log(f"  중복 주문 차단: {plan['order_key']}")
            return self.olog.add(**base, status="duplicate_skipped", order_time=self._now())
        ok, why = order_window_ok(self.clock())
        if not ok:
            self.log(f"  주문 안 함 ({why}): {plan['order_key']}")
            return self.olog.add(**base, status="blocked_hours", error=why, order_time=self._now())
        row = self.olog.add(**base, status="sending", order_time=self._now())
        try:
            ret, order_no = self.broker.send_order(plan["code"], plan["side"], int(plan["qty"]))
        except Exception as e:  # noqa: BLE001 — API 예외도 로그에 남기고 다음 주문으로
            self.olog.update(row, status="error", error=f"{type(e).__name__}: {e}")
            self.log(f"  API 예외 {plan['order_key']}: {e}")
            return row
        if ret != 0:
            self.olog.update(row, status="rejected", api_ret=ret, error=f"SendOrder ret={ret}")
            self.log(f"  주문 거부 {plan['order_key']}: ret={ret}")
        elif row["status"] == "sending":           # 동기 체결 콜백이 이미 갱신했으면 두지 않는다
            self.olog.update(row, status="sent", api_ret=0, order_no=order_no or row["order_no"])
        else:
            self.olog.update(row, api_ret=0, order_no=order_no or row["order_no"])
        return row

    # ── 체결 이벤트 ──────────────────────────────────────────────────────
    def on_fill(self, order_no, code, side, status, cum_qty, price, time=None):
        row = self.olog.by_order_no(order_no, self._today(), code)
        if row is None:
            row = self.olog.pending(code, side, self._today())
            if row is None:
                for r in reversed(self.olog.rows):      # 동기 콜백: send_order 반환 전
                    if r["code"] == code and r["side"] == side and r["status"] == "sending":
                        row = r
                        break
            if row is None:
                return                                   # 이 전략 주문이 아님
        upd = {"order_no": order_no}
        cum = int(cum_qty or 0)
        prev = int(row["fill_qty"] or 0)
        if cum > prev and price:
            prev_px = float(row["fill_price"] or 0)
            avg = (prev_px * prev + float(price) * (cum - prev)) / cum
            upd.update(fill_qty=cum, fill_price=round(avg, 4),
                       fill_time=time or self._now())
        q = int(row["qty"] or 0)
        filled = max(cum, prev)
        if status in ("rejected", "canceled"):
            upd["status"] = status
        elif filled >= q > 0:
            upd["status"] = "filled"
        elif filled > 0:
            upd["status"] = "partial"
        else:
            upd["status"] = "accepted"
        self.olog.update(row, **upd)

    # ── t+1일 시가 주문 ──────────────────────────────────────────────────
    def run_open(self, signals):
        self._check_mock()
        today = self._today()
        sd = str(signals["signal_date"].iloc[0])
        if sd >= today:
            raise RefuseError(f"신호일({sd})이 오늘({today})보다 앞서야 합니다 — t일 신호는 t+1일에 주문")
        ok, why = order_window_ok(self.clock())
        if not ok:
            self.log(f"주문하지 않습니다: {why}")
            return []
        if self.elog.halted(today):
            self.log("오늘 이미 손실 한도로 정지했습니다. 새 주문을 보내지 않습니다.")
            return []
        snap = self.broker.snapshot()
        start = self.elog.day_start(today)
        if start is None:
            start = snap["equity"]
            self.elog.add("start", start, snap["cash"], f"신호일 {sd}", now=self.clock())
        self.guard.start(start)
        if self.guard.breached(snap["equity"]):
            self.flatten(snap, f"시작 전 손실 {self.guard.loss(snap['equity']):.2%}")
            return []
        capital = snap["equity"] if self.capital is None else min(self.capital, snap["equity"])
        managed = self.managed | set(signals["code"].astype(str))
        plans = plan_orders(signals, snap["holdings"], capital, managed=managed, cash=snap["cash"])
        sig_time = str(signals["generated_at"].iloc[0]) if "generated_at" in signals else ""
        self.log(f"운용금액 {capital:,.0f}원, 주문 {len(plans)}건 (신호일 {sd})")
        rows = [self._send(p, signal_time=sig_time) for p in plans]
        snap = self.broker.snapshot()
        self.elog.add("after_orders", snap["equity"], snap["cash"], now=self.clock())
        return rows

    # ── 장중 점검 ────────────────────────────────────────────────────────
    def check_risk(self):
        """평가금액을 기록하고 손실 한도를 넘으면 관리 종목을 모두 판다. 반환: 정지 여부"""
        snap = self.broker.snapshot()
        if self.guard.start_equity is None:
            s = self.elog.day_start(self._today())
            self.guard.start(s if s is not None else snap["equity"])
        self.elog.add("monitor", snap["equity"], snap["cash"],
                      f"손익 {self.guard.loss(snap['equity']):+.2%}", now=self.clock())
        if not self.halted and self.guard.breached(snap["equity"]):
            self.flatten(snap, f"일일 손실 {self.guard.loss(snap['equity']):.2%} ≤ "
                               f"-{self.guard.limit:.2%}")
        return self.halted

    def flatten(self, snap, reason):
        self._check_mock()
        self.halted = True
        self.log(f"손실 한도 도달 — 관리 종목 전량 매도: {reason}")
        self.elog.add("halt", snap["equity"], snap["cash"], reason, now=self.clock())
        today = self._today()
        for code, qty in sorted(snap["holdings"].items()):
            if qty <= 0 or (self.managed and code not in self.managed):
                continue
            plan = {"order_key": f"{today}|{code}|FLATTEN", "signal_date": today, "code": code,
                    "side": "SELL", "qty": int(qty), "held_qty": int(qty), "target_qty": 0,
                    "target_weight": 0.0, "ref_close": snap["prices"].get(code, "")}
            self._send(plan, note=f"손실 한도 청산: {reason}")

    def record_opens(self):
        """체결된 주문에 당일 시가(의도 가격)와 시가 대비 슬리피지를 채운다."""
        for r in self.olog.rows:
            if r["trade_date"] != self._today() or r["intended_price"] not in ("", None)                     or is_flatten(r):
                continue
            try:
                op = self.broker.open_price(r["code"])
            except Exception:  # noqa: BLE001
                op = None
            if op:
                upd = {"intended_price": op}
                if r["fill_price"] not in ("", None):
                    upd["slippage_bps"] = round(slippage_bps(r["side"], float(r["fill_price"]), op), 2)
                self.olog.update(r, **upd)

    def close_day(self):
        snap = self.broker.snapshot()
        self.elog.add("close", snap["equity"], snap["cash"], now=self.clock())


# ---------------------------------------------------------------------------
# 7. 비교 리포트
# ---------------------------------------------------------------------------
def is_flatten(row):
    """손실 한도 청산 주문 — 장중 주문이라 시가 대비 비교에서 뺀다"""
    return str(row["order_key"]).endswith("|FLATTEN")


def slippage_bps(side, fill, intended):
    """시가 대비 불리한 방향을 양수로 (매수는 비싸게, 매도는 싸게 체결되면 +)"""
    s = 1.0 if str(side).upper() == "BUY" else -1.0
    return s * (fill / intended - 1) * 1e4


def fill_opens_from_panel(log_df, panel):
    """intended_price 가 비어 있으면 OHLCV 의 거래일 시가로 채운다."""
    df = log_df.copy()
    df["intended_price"] = pd.to_numeric(df["intended_price"], errors="coerce")
    op = panel.assign(d=pd.to_datetime(panel["date"]).dt.strftime("%Y-%m-%d"),
                      code=panel["code"].astype(str)).set_index(["d", "code"])["open"]
    for i, r in df.iterrows():
        if pd.isna(r["intended_price"]) and r.get("trade_date") and not is_flatten(r):
            key = (str(r["trade_date"]), str(r["code"]))
            if key in op.index:
                df.at[i, "intended_price"] = float(op.loc[key])
    return df


def slippage_report(log_df, cost, margin_bps=10.0):
    """
    주문별 시가 대비 슬리피지 vs 백테스트 비용 모델.
      가정 체결 비용 = 스프레드(cost.slippage) + 시장충격(impact_coef × σ × √(주문금액/ADV))
      flag = 실제 슬리피지 > 가정 체결 비용 + margin_bps
    수수료·거래세는 비율이 정해져 있어 비교하지 않고 assumed_total_bps 에만 더한다.
    반환: (주문별 DataFrame, 요약 dict)
    """
    df = log_df.copy()
    for c in ("qty", "fill_qty", "fill_price", "intended_price", "vol_hat", "adv", "api_ret"):
        df[c] = pd.to_numeric(df.get(c), errors="coerce")
    orders = df[~df["status"].isin(["duplicate_skipped", "blocked_hours"])]
    flat = orders["order_key"].astype(str).str.endswith("|FLATTEN")
    filled = orders[(orders["fill_qty"] > 0) & (orders["fill_price"] > 0) & ~flat].copy()
    filled = filled[filled["intended_price"] > 0]
    is_sell = filled["side"].str.upper() == "SELL"
    filled["slippage_bps"] = [slippage_bps(s, f, o) for s, f, o in
                              zip(filled["side"], filled["fill_price"], filled["intended_price"])]
    value = filled["fill_qty"] * filled["fill_price"]
    part = np.where(filled["adv"] > 0, value / filled["adv"], 0.0)
    vol = filled["vol_hat"].fillna(0.0)
    filled["assumed_spread_bps"] = cost.slippage * 1e4
    filled["assumed_impact_bps"] = cost.impact_coef * vol * np.sqrt(part) * 1e4
    filled["assumed_exec_bps"] = filled["assumed_spread_bps"] + filled["assumed_impact_bps"]
    filled["assumed_total_bps"] = filled["assumed_exec_bps"] + cost.fee * 1e4 + \
        np.where(is_sell, cost.tax * 1e4, 0.0)
    filled["excess_bps"] = filled["slippage_bps"] - filled["assumed_exec_bps"]
    filled["flag"] = filled["excess_bps"] > margin_bps
    filled["value"] = value
    filled["slippage_krw"] = value * filled["slippage_bps"] / 1e4
    filled["assumed_exec_krw"] = value * filled["assumed_exec_bps"] / 1e4

    sent = orders[orders["status"].isin(list(ACTIVE) + ["rejected", "error", "canceled"])]
    lat = (pd.to_datetime(orders["order_time"], errors="coerce") -
           pd.to_datetime(orders["signal_time"], errors="coerce")).dt.total_seconds() / 3600
    v = filled["value"].sum()
    vw = float((filled["slippage_bps"] * filled["value"]).sum() / v) if v > 0 else float("nan")
    vw_assumed = float((filled["assumed_exec_bps"] * filled["value"]).sum() / v) if v > 0 \
        else float("nan")
    summary = {
        "orders_sent": int(len(sent)),
        "filled": int((sent["status"] == "filled").sum()),
        "partial": int((sent["status"] == "partial").sum()),
        "unfilled": int(sent["status"].isin(["sent", "accepted"]).sum()),
        "rejected_or_error": int(sent["status"].isin(["rejected", "error"]).sum()),
        "duplicates_blocked": int((df["status"] == "duplicate_skipped").sum()),
        "blocked_hours": int((df["status"] == "blocked_hours").sum()),
        "fill_rate": float(sent["status"].isin(["filled", "partial"]).mean()) if len(sent)
        else float("nan"),
        "compared": int(len(filled)),
        "mean_slippage_bps": float(filled["slippage_bps"].mean()) if len(filled) else float("nan"),
        "median_slippage_bps": float(filled["slippage_bps"].median()) if len(filled)
        else float("nan"),
        "vw_slippage_bps": vw,
        "vw_assumed_exec_bps": vw_assumed,
        "slippage_krw": float(filled["slippage_krw"].sum()),
        "assumed_exec_krw": float(filled["assumed_exec_krw"].sum()),
        "flagged": int(filled["flag"].sum()),
        "flatten_orders": int(flat.sum()),
        "margin_bps": float(margin_bps),
        "signal_to_order_hours": float(lat.median()) if lat.notna().any() else float("nan"),
    }
    summary["within_tolerance"] = bool(len(filled) > 0 and vw <= vw_assumed + margin_bps)
    cols = ["trade_date", "code", "side", "fill_qty", "fill_price", "intended_price",
            "slippage_bps", "assumed_spread_bps", "assumed_impact_bps", "assumed_exec_bps",
            "assumed_total_bps", "excess_bps", "flag", "value", "order_key"]
    return filled[cols].reset_index(drop=True), summary


def pnl_report(equity_df, signals=None, panel=None, bundle_cfg=None):
    """
    실현 paper 손익 (평가금액 'close' 기록 기준 일간 변화)과,
    같은 신호를 백테스트 엔진에 넣었을 때의 일간 수익(시가→다음 시가, 비용 차감)을 나란히 둔다.
    두 시계열은 측정 시점이 다르다 (paper: 종가 평가, 백테스트: 시가→시가). 합계·추세를 비교한다.
    """
    eq = equity_df.copy()
    out = {}
    if len(eq):
        close = eq[eq["event"] == "close"].groupby("date")["equity"].last()
        start = eq[eq["event"] == "start"].groupby("date")["equity"].first()
        daily = pd.DataFrame({"start_equity": start, "close_equity": close})
        daily["paper_ret"] = daily["close_equity"].pct_change()
        first = daily["start_equity"].dropna()
        if len(first) and len(daily) and pd.notna(daily["close_equity"].iloc[0]):
            daily.iloc[0, daily.columns.get_loc("paper_ret")] = \
                daily["close_equity"].iloc[0] / first.iloc[0] - 1
        daily["halted"] = [bool(((eq["date"] == d) & (eq["event"] == "halt")).any())
                           for d in daily.index]
        out["daily"] = daily
        c = daily["close_equity"].dropna()
        s0 = first.iloc[0] if len(first) else float("nan")
        out["paper_total_return"] = float(c.iloc[-1] / s0 - 1) if len(c) and s0 else float("nan")
        out["paper_pnl_krw"] = float(c.iloc[-1] - s0) if len(c) and s0 else float("nan")
    if signals is not None and panel is not None and bundle_cfg is not None and len(signals):
        from .backtest import run_backtest
        p = panel.assign(code=panel["code"].astype(str)).sort_values(["code", "date"])
        p["fwd_ret_1"] = np.log(p.groupby("code")["open"].shift(-2) /
                                p.groupby("code")["open"].shift(-1))
        p["date"] = pd.to_datetime(p["date"])
        s = signals.assign(date=pd.to_datetime(signals["signal_date"]),
                           code=signals["code"].astype(str))
        pred = s.merge(p[["date", "code", "fwd_ret_1"]], on=["date", "code"], how="left")
        bt = run_backtest(pred[["date", "code", "score", "vol_hat", "adv", "fwd_ret_1"]],
                          bundle_cfg)
        done = set(pred.loc[pred["fwd_ret_1"].notna(), "date"])
        daily = bt["daily"][bt["daily"].index.isin(done)].copy()
        # 신호일 t 의 백테스트 수익은 t+1일 시가에 산 포지션의 몫 → paper 와 같은 주문일로 맞춘다
        days = np.sort(p["date"].unique())
        nxt = dict(zip(days[:-1], days[1:]))
        daily.index = pd.DatetimeIndex([nxt.get(d, pd.NaT) for d in daily.index.to_numpy()])
        out["backtest_daily"] = daily
        out["backtest_total_return"] = float((1 + daily["net"]).prod() - 1)
    return out


def report_text(summary, pnl, flagged):
    f = lambda x, s="": "-" if x is None or (isinstance(x, float) and np.isnan(x)) else f"{x:{s}}"  # noqa: E731,E501
    L = ["═══ paper trading vs 백테스트 가정 ═══",
         f"주문 {summary['orders_sent']}건: 체결 {summary['filled']}, 부분 {summary['partial']}, "
         f"미체결 {summary['unfilled']}, 거부·오류 {summary['rejected_or_error']} "
         f"(체결률 {f(summary['fill_rate'], '.0%')})",
         f"중복 주문 차단 {summary['duplicates_blocked']}건, 장 시간 밖 차단 {summary['blocked_hours']}건, "
         f"손실 한도 청산 주문 {summary['flatten_orders']}건 (시가 비교 제외)",
         f"신호 생성 → 주문 중앙값 {f(summary['signal_to_order_hours'], '.1f')}시간",
         "",
         f"시가 대비 슬리피지 (비교 {summary['compared']}건): 평균 {f(summary['mean_slippage_bps'], '.1f')}bp, "
         f"중앙값 {f(summary['median_slippage_bps'], '.1f')}bp, 금액가중 {f(summary['vw_slippage_bps'], '.1f')}bp",
         f"백테스트 가정 체결비용(스프레드+시장충격) 금액가중 {f(summary['vw_assumed_exec_bps'], '.1f')}bp",
         f"슬리피지 금액 {f(summary['slippage_krw'], ',.0f')}원 / 가정 {f(summary['assumed_exec_krw'], ',.0f')}원",
         f"허용 폭 +{summary['margin_bps']:.0f}bp 를 넘은 주문 {summary['flagged']}건",
         f"판정: {'허용 범위 이내' if summary['within_tolerance'] else '허용 범위 초과 또는 비교 불가'} "
         "(promotion.csv 의 'paper trading' 항목은 이 결과와 로그를 보고 사람이 체크한다)"]
    if pnl.get("daily") is not None:
        L += ["", f"실현 paper 수익률 {f(pnl.get('paper_total_return'), '+.2%')} "
                  f"({f(pnl.get('paper_pnl_krw'), ',.0f')}원)"]
    if "backtest_total_return" in pnl:
        L.append(f"같은 신호의 백테스트 수익률 {f(pnl['backtest_total_return'], '+.2%')} "
                 "(시가→다음 시가, 비용 차감 — 측정 시점이 달라 근사 비교)")
    if len(flagged):
        L += ["", "── 허용 폭 초과 주문 ──",
              flagged[["trade_date", "code", "side", "fill_qty", "slippage_bps",
                       "assumed_exec_bps", "excess_bps"]].to_string(index=False,
                                                                     float_format="%.1f")]
    return "\n".join(L)
