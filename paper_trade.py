"""
Paper trading — 고정 모델 신호를 키움 모의투자 계좌로 주문하고 백테스트 가정과 비교한다.

단계 (t = 신호일, t+1 = 주문일)
  1) t일 장 마감 후: 데이터 갱신 → 신호 생성
       python export_ohlcv.py --codes-file universe.txt --start 20240101 --market 069500   (32비트)
       python paper_trade.py signal --bundle data/prediction/frozen_model.json \\
           --data-dir data/ohlcv --market data/market/069500.csv
     lgbm·gru 고정 모델은 64비트 Python 에서 signal 을 실행한다 (numpy 모델은 어디서나).
  2) t+1일 08:30 이전: 주문 (32비트 Python, 키움 모의투자 로그인은 사용자가 직접)
       python paper_trade.py trade --signals data/paper/signals_20261207.csv --loss-limit 0.02
     --order-at(기본 08:45)까지 기다렸다가 시장가로 주문 → 시가 동시호가 체결.
     --monitor-until(기본 15:20)까지 평가금액을 보며 손실 한도를 넘으면 전량 매도한다.
  3) 비교 리포트 (아무 Python)
       python paper_trade.py report --data-dir data/ohlcv --margin-bps 10

키움 없이 시험
  python paper_trade.py demo                         # 합성 데이터로 1)~3) 전체 (10거래일)
  python paper_trade.py trade --signals ... --dry-run [--sim-shock -0.05]

안전장치: 모의투자 서버가 아니면 거부, 장 시간(평일 08:30~15:20) 밖 주문 안 함,
같은 신호일·종목·방향 중복 주문 차단, 일일 손실 한도 도달 시 전량 매도 후 그날 정지.
비밀번호는 입력하지 않는다 (잔고 조회는 키움 '계좌비밀번호 저장'을 쓴다).
"""
import argparse
import datetime as dt
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from prediction import data as D
from prediction import paper as P
from prediction.freeze import FrozenModel, load_meta

DEFAULT_OUT = Path("data") / "paper"
ORDER_LOG = "orders.csv"
EQUITY_LOG = "equity.csv"
SIM_STATE = "sim_state.json"


def _load_inputs(a):
    panel = D.load_dir(a.data_dir)
    market = D.load_market(a.market) if getattr(a, "market", None) else None
    events = pd.read_csv(a.events, dtype={"code": str}) if getattr(a, "events", None) else None
    return panel, market, events


# ---------------------------------------------------------------------------
# signal
# ---------------------------------------------------------------------------
def write_signals(bundle, bundle_path, panel, market, events, out, asof=None, log=print):
    sig = P.make_signals(bundle, panel, market, events, asof=asof, log=log)
    sig["bundle"] = str(Path(bundle_path).resolve())
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    every = int(bundle.backtest.rebalance_every)
    sd = sig["signal_date"].iloc[0]
    last = _last_rebalance(out, before=sd)
    if not P.is_rebalance_day(sd, last, panel["date"], every):
        sig["rebalance_day"] = False
        log(f"리밸런싱 주기 {every}일: 마지막 리밸런싱 {last} 뒤라 이번 신호는 보유 유지 (주문 없음)")
    f = out / f"signals_{sig['signal_date'].iloc[0].replace('-', '')}.csv"
    sig.to_csv(f, index=False, encoding="utf-8-sig")
    return sig, f


def _last_rebalance(out, before):
    """out 폴더의 이전 신호 중 before 보다 앞선 마지막 리밸런싱 신호일"""
    days = []
    for f in Path(out).glob("signals_*.csv"):
        try:
            s = pd.read_csv(f, dtype={"signal_date": str}, encoding="utf-8-sig",
                            usecols=lambda c: c in ("signal_date", "rebalance_day"))
        except Exception:  # noqa: BLE001
            continue
        if not len(s) or s["signal_date"].iloc[0] >= before:
            continue
        if "rebalance_day" not in s or bool(s["rebalance_day"].iloc[0]):
            days.append(s["signal_date"].iloc[0])
    return max(days) if days else None


def cmd_signal(a):
    bundle = FrozenModel.load(a.bundle)
    print(bundle.summary())
    panel, market, events = _load_inputs(a)
    sig, f = write_signals(bundle, a.bundle, panel, market, events, a.out, a.asof)
    held = sig[sig["target_weight"] > 0]
    print(f"신호일 {sig['signal_date'].iloc[0]}: 매수 대상 {len(held)}/{len(sig)}종목, "
          f"총 비중 {sig['target_weight'].sum():.1%}")
    if len(held):
        print(held[["code", "raw_score", "score", "vol_hat", "target_weight"]]
              .to_string(index=False, float_format="%.4f"))
    print(f"저장: {f}")
    return 0


# ---------------------------------------------------------------------------
# trade
# ---------------------------------------------------------------------------
def _read_signals(path):
    sig = pd.read_csv(path, dtype={"code": str, "signal_date": str}, encoding="utf-8-sig")
    if sig.empty:
        raise SystemExit(f"신호 파일이 비어 있습니다: {path}")
    if sig["signal_date"].nunique() != 1:
        raise SystemExit("신호 파일에는 신호일이 하나만 있어야 합니다.")
    return sig


def _check_age(sig, today, max_age):
    sd = pd.Timestamp(sig["signal_date"].iloc[0]).date()
    age = (today - sd).days
    if age <= 0:
        raise P.RefuseError(f"신호일 {sd} 이 오늘({today}) 이전이 아닙니다.")
    if age > max_age:
        raise P.RefuseError(f"신호가 {age}일 지났습니다 (허용 {max_age}일). 신호를 다시 만드세요.")


def _hm(s):
    h, m = s.split(":")
    return dt.time(int(h), int(m))


def _sim_broker(sig, out, a, opens=None):
    st = Path(out) / SIM_STATE
    state = json.loads(st.read_text(encoding="utf-8")) if st.is_file() else {}
    closes = dict(zip(sig["code"], sig["close"]))
    closes.update({c: p for c, p in state.get("prices", {}).items() if c not in closes})
    return SimState(st, P.SimBroker(closes, cash=state.get("cash", a.sim_cash),
                                    holdings=state.get("holdings"), opens=opens,
                                    order_seq=state.get("order_seq", 0),
                                    seed=a.sim_seed + int(sig["signal_date"].iloc[0]
                                                          .replace("-", ""))))


class SimState:
    """dry-run 계좌 상태를 파일로 이어 간다 (여러 날 dry-run)"""

    def __init__(self, path, broker):
        self.path, self.broker = path, broker

    def save(self):
        b = self.broker
        self.path.write_text(json.dumps({"cash": b.cash, "holdings": b.holdings,
                                         "prices": b.prices, "order_seq": b._n}),
                             encoding="utf-8")


def run_dry(sig, out, a, opens=None, order_at=None, close_prices=None, log=print):
    """키움 없이 SimBroker 로 t+1일 주문 → (선택) 가격 충격 → 손실 점검 → 마감 기록"""
    sd = pd.Timestamp(sig["signal_date"].iloc[0])
    day = (sd + pd.offsets.BDay(1)).date()
    t_order = dt.datetime.combine(day, order_at or _hm(a.order_at))
    clock = {"now": t_order}
    # 합성 시계에서는 신호 생성 시각을 신호일 장 마감 뒤로 둔다 (지연 시간 계산용)
    sig = sig.assign(generated_at=f"{sd:%Y-%m-%d} 15:40:00")
    sim = _sim_broker(sig, out, a, opens)
    tr = P.PaperTrader(sim.broker, P.OrderLog(Path(out) / ORDER_LOG),
                       P.EquityLog(Path(out) / EQUITY_LOG), loss_limit=a.loss_limit,
                       capital=a.capital, clock=lambda: clock["now"], mode="dry-run", log=log)
    tr.run_open(sig)
    tr.record_opens()
    clock["now"] = dt.datetime.combine(day, dt.time(10, 0))
    if a.sim_shock:
        log(f"[dry-run] 가격 충격 {a.sim_shock:+.1%}")
        sim.broker.move_prices(a.sim_shock)
        tr.check_risk()
    if close_prices:
        sim.broker.prices.update(close_prices)
    clock["now"] = dt.datetime.combine(day, dt.time(15, 19))
    tr.check_risk()
    clock["now"] = dt.datetime.combine(day, dt.time(15, 30))
    tr.close_day()
    sim.save()
    return tr


def run_live(sig, out, a):
    from PyQt5.QtWidgets import QApplication

    from core.kiwoom import KiwoomAPI
    from core.paper_broker import KiwoomBroker

    app = QApplication(sys.argv)  # noqa: F841
    kiwoom = KiwoomAPI()
    print("키움 로그인 창에서 모의투자로 직접 로그인하세요 (이 스크립트는 비밀번호를 입력하지 않습니다).")
    kiwoom.login()
    broker = KiwoomBroker(kiwoom, a.account)
    if not broker.is_mock():
        print("거부: 모의투자 서버가 아닙니다 (GetServerGubun != 1). 주문하지 않고 종료합니다.")
        return 2
    print(f"모의투자 계좌 {broker.account} 로 진행합니다.")
    tr = P.PaperTrader(broker, P.OrderLog(Path(out) / ORDER_LOG),
                       P.EquityLog(Path(out) / EQUITY_LOG), loss_limit=a.loss_limit,
                       capital=a.capital, mode="live")
    order_at, until = _hm(a.order_at), _hm(a.monitor_until)
    while dt.datetime.now().time() < order_at:
        broker.process_events(1000)
    if dt.datetime.now().time() >= until:
        print("모니터링 종료 시각이 지났습니다. 주문하지 않습니다.")
        return 1
    tr.run_open(sig)
    opens_done = False
    while dt.datetime.now().time() < until:
        broker.process_events(a.interval * 1000)
        if not opens_done and dt.datetime.now().time() >= dt.time(9, 1):
            tr.record_opens()
            opens_done = True
        try:
            tr.check_risk()
        except Exception as e:  # noqa: BLE001 — 조회 실패는 기록하고 계속 감시
            print(f"평가금액 조회 실패: {e}")
    tr.record_opens()
    tr.close_day()
    return 0


def cmd_trade(a):
    sig = _read_signals(a.signals)
    out = Path(a.out)
    if a.dry_run:
        run_dry(sig, out, a)
        print(f"[dry-run] 로그: {out / ORDER_LOG}, {out / EQUITY_LOG}")
        return 0
    try:
        _check_age(sig, dt.date.today(), a.max_signal_age)
        return run_live(sig, out, a)
    except P.RefuseError as e:
        print(f"거부: {e}")
        return 2


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------
def make_report(out, panel=None, bundle_path=None, margin_bps=10.0, cost=None):
    out = Path(out)
    olog = P.OrderLog(out / ORDER_LOG).frame()
    if olog.empty:
        # 신호가 매수 기준을 넘지 않았거나 리밸런싱 주기 사이라 주문이 없을 수 있다
        print(f"참고: 주문 기록이 없습니다 ({out / ORDER_LOG}). 손익만 비교합니다.")
    sig_files = sorted(out.glob("signals_*.csv"))
    signals = pd.concat([pd.read_csv(f, dtype={"code": str, "signal_date": str},
                                     encoding="utf-8-sig") for f in sig_files],
                        ignore_index=True) if sig_files else None
    if bundle_path is None and signals is not None and "bundle" in signals:
        bundle_path = signals["bundle"].dropna().iloc[-1]
    meta = load_meta(bundle_path) if bundle_path and Path(bundle_path).is_file() else None
    bcfg = meta["backtest"] if meta else None
    cost = cost or (bcfg.cost if bcfg else None)
    if cost is None:
        from prediction.backtest import CostModel
        cost = CostModel()
    if panel is not None:
        olog = P.fill_opens_from_panel(olog, panel)
    detail, summary = P.slippage_report(olog, cost, margin_bps)
    pnl = P.pnl_report(P.EquityLog(out / EQUITY_LOG).frame(), signals, panel, bcfg)
    txt = P.report_text(summary, pnl, detail[detail["flag"]])
    detail.to_csv(out / "slippage_report.csv", index=False, encoding="utf-8-sig")
    pd.Series(summary).to_csv(out / "paper_summary.csv", header=["value"], encoding="utf-8-sig")
    if pnl.get("daily") is not None:
        d = pnl["daily"]
        if "backtest_daily" in pnl:
            bt = pnl["backtest_daily"]["net"].rename("backtest_net")
            bt.index = bt.index.strftime("%Y-%m-%d")
            d = d.join(bt, how="outer")
        d.to_csv(out / "paper_pnl.csv", encoding="utf-8-sig")
    (out / "paper_report.txt").write_text(txt, encoding="utf-8")
    return txt, summary


def cmd_report(a):
    panel = D.load_dir(a.data_dir) if a.data_dir else None
    txt, _ = make_report(a.out, panel, a.bundle, a.margin_bps)
    print(txt)
    print(f"\n저장: {Path(a.out) / 'paper_report.txt'}, slippage_report.csv, paper_pnl.csv")
    return 0


# ---------------------------------------------------------------------------
# demo (합성 데이터, 키움 없음)
# ---------------------------------------------------------------------------
def cmd_demo(a):
    from prediction.pipeline import FROZEN_FILE, PipelineConfig, run

    out = Path(a.out)
    for f in [out / ORDER_LOG, out / EQUITY_LOG, out / SIM_STATE, *out.glob("signals_*.csv")]:
        if f.is_file():
            f.unlink()
    panel, market = D.make_synthetic()
    dates = np.sort(panel["date"].unique())
    cut = dates[-(a.days + 2)]
    print(f"1) 합성 데이터로 walk-forward → 고정 모델 저장 (학습 데이터는 {pd.Timestamp(cut).date()} 까지)")
    hist = panel[panel["date"] <= cut]
    # 데모는 주문 흐름을 보여 주는 용도라 매일 리밸런싱·1일 예측으로 고정한다
    rep = run(hist, PipelineConfig(test_years=(2023, 2024), models=("momentum", "reversal", "logit"),
                                   seeds=(0,), horizon=1, rebalance_grid=(1,)),
              market=market, log=lambda *x: None)
    rep.save(out / "research")
    bpath = out / "research" / FROZEN_FILE
    bundle = FrozenModel.load(bpath)
    print("   " + bundle.summary())
    px = panel.assign(d=panel["date"]).set_index(["d", "code"])
    print(f"2) {a.days}거래일 dry-run: t일 신호 → t+1일 시가 주문 (SimBroker)")
    for i in range(a.days):
        t, t1 = dates[-(a.days + 2) + i], dates[-(a.days + 1) + i]
        sig, _ = write_signals(bundle, bpath, panel[panel["date"] <= t],
                               market[market["date"] <= t], None, out, log=lambda *x: None)
        opens = px.loc[t1, "open"].to_dict()
        closes = px.loc[t1, "close"].to_dict()
        a.sim_shock = a.shock if (a.shock and i == a.days // 2) else 0.0
        run_dry(sig, out, a, opens=opens, close_prices=closes,
                log=(print if a.sim_shock else (lambda *x: None)))
        n = (sig["target_weight"] > 0).sum()
        print(f"   {pd.Timestamp(t).date()} 신호 {n}종목 → {pd.Timestamp(t1).date()} 주문")
    print("3) 비교 리포트\n")
    txt, _ = make_report(out, panel, bpath, a.margin_bps)
    print(txt)
    print(f"\n결과 폴더: {out.resolve()}")
    return 0


# ---------------------------------------------------------------------------
def build_parser():
    ap = argparse.ArgumentParser(description="고정 모델 paper trading (키움 모의투자)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("signal", help="t일 장 마감 후 목표 비중 생성")
    s.add_argument("--bundle", required=True, help="run_prediction.py 가 저장한 frozen_model.json")
    s.add_argument("--data-dir", required=True)
    s.add_argument("--market", help="학습 때 쓴 시장 CSV (feature 구성이 같아야 한다)")
    s.add_argument("--events", help="학습 때 쓴 뉴스·공시 점수 CSV")
    s.add_argument("--asof", help="신호일 YYYY-MM-DD (기본: 데이터 마지막 날)")
    s.add_argument("--out", default=str(DEFAULT_OUT))

    def trade_opts(p):
        p.add_argument("--loss-limit", type=float, default=0.02,
                       help="일일 손실 한도 (시작 평가금액 대비 비율, 기본 0.02 = -2%%)")
        p.add_argument("--capital", type=float, help="운용 금액 상한 (기본: 계좌 평가금액)")
        p.add_argument("--order-at", default="08:45", help="주문 시각 (기본 08:45, 시가 동시호가)")
        p.add_argument("--sim-cash", type=float, default=1e8, help="dry-run 시작 현금")
        p.add_argument("--sim-seed", type=int, default=0)
        p.add_argument("--margin-bps", type=float, default=10.0,
                       help="슬리피지가 가정 비용보다 이만큼(bp) 크면 표시")
        p.add_argument("--out", default=str(DEFAULT_OUT))

    t = sub.add_parser("trade", help="t+1일 시가 주문 (모의투자 전용)")
    t.add_argument("--signals", required=True)
    t.add_argument("--account", help="모의투자 계좌번호 (기본: 첫 계좌)")
    t.add_argument("--monitor-until", default="15:20", help="손실 한도 감시 종료 시각")
    t.add_argument("--interval", type=int, default=60, help="평가금액 점검 주기(초)")
    t.add_argument("--max-signal-age", type=int, default=5, help="신호 유효 기간(달력일)")
    t.add_argument("--dry-run", action="store_true", help="키움 없이 합성 가격으로 체결")
    t.add_argument("--sim-shock", type=float, default=0.0,
                   help="dry-run: 주문 뒤 가격을 이 비율만큼 움직여 손실 한도 시험 (예: -0.05)")
    trade_opts(t)

    r = sub.add_parser("report", help="체결·슬리피지·손익을 백테스트 가정과 비교")
    r.add_argument("--data-dir", help="시가를 채울 OHLCV 폴더 (실거래 로그에 시가가 없을 때)")
    r.add_argument("--bundle", help="비용 모델을 읽을 고정 모델 (기본: 신호 파일에 적힌 경로)")
    r.add_argument("--margin-bps", type=float, default=10.0)
    r.add_argument("--out", default=str(DEFAULT_OUT))

    d = sub.add_parser("demo", help="합성 데이터로 signal → dry-run trade → report")
    d.add_argument("--days", type=int, default=10)
    d.add_argument("--shock", type=float, default=0.0,
                   help="가운데 날 주문 뒤 가격 충격 (예: -0.3 → 손실 한도 청산 시험)")
    trade_opts(d)
    d.set_defaults(out=str(DEFAULT_OUT / "demo"))
    return ap


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    a = build_parser().parse_args(argv)
    return {"signal": cmd_signal, "trade": cmd_trade, "report": cmd_report,
            "demo": cmd_demo}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
