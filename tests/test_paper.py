"""
paper trading 검증 (키움 없이 실행)

  python -m unittest tests.test_paper -v

고정 모델 저장·복원, 신호가 백테스트와 같은지, 주문 수량, 중복 주문 차단, 장 시간,
모의계좌 확인, 일일 손실 한도 청산, 슬리피지 리포트를 확인한다.
"""
import datetime as dt
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from prediction import data as D
from prediction import models as M
from prediction import paper as P
from prediction.backtest import CostModel, _target_weights
from prediction.freeze import FrozenModel, load_meta, model_from_state, model_state
from prediction.pipeline import FROZEN_FILE, PipelineConfig, build_dataset, run
from prediction.splits import walk_forward

MON_0845 = dt.datetime(2024, 7, 1, 8, 45)        # 월요일


def _signals(weights, closes, sd="2024-06-28"):
    codes = list(weights)
    return pd.DataFrame({"signal_date": sd, "code": codes,
                         "target_weight": [weights[c] for c in codes],
                         "close": [closes[c] for c in codes], "vol_hat": 0.02, "adv": 1e10,
                         "generated_at": f"{sd} 15:40:00"})


class _Env:
    """임시 폴더의 로그 + SimBroker + PaperTrader"""

    def __init__(self, tmp, closes, now=MON_0845, mock=True, loss_limit=0.02, cash=1e7,
                 holdings=None, managed=None, **kw):
        self.now = now
        opts = {"half_spread_bps": 0, "noise_bps": 0, **kw}
        self.broker = P.SimBroker(closes, cash=cash, holdings=holdings, opens=closes, mock=mock,
                                  **opts)
        self.trader = self.make(tmp, loss_limit, managed)

    def make(self, tmp, loss_limit=0.02, managed=None):
        return P.PaperTrader(self.broker, P.OrderLog(Path(tmp) / "orders.csv"),
                             P.EquityLog(Path(tmp) / "equity.csv"), loss_limit=loss_limit,
                             managed=managed, clock=lambda: self.now, mode="test",
                             log=lambda *a: None)


class TestFreeze(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.panel, cls.market = D.make_synthetic(n_days=1600, codes=("A", "B", "C", "D"), seed=3)
        cls.cfg = PipelineConfig(test_years=(2020, 2021), models=("momentum", "reversal", "logit"),
                                 seeds=(0,))
        cls.rep = run(cls.panel, cls.cfg, market=cls.market, log=lambda *a: None)

    def test_frozen_is_last_fold_selection(self):
        fz = self.rep.frozen
        sel = self.rep.selection.iloc[-1]
        self.assertEqual(fz.name, sel["selected"])
        th = self.rep.thresholds
        self.assertAlmostEqual(fz.threshold, th[(th["fold"] == sel["fold"]) &
                                                 (th["model"] == fz.name)]["threshold"].iloc[0])
        self.assertEqual(fz.fold["test_year"], 2021)

    def test_save_load_roundtrip_and_matches_backtest_scores(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.rep.save(tmp)
            fz = FrozenModel.load(Path(tmp) / FROZEN_FILE)
            self.assertEqual(load_meta(Path(tmp) / FROZEN_FILE)["name"], fz.name)
        ds, meta = build_dataset(self.panel, self.market, None, fz.label_cost, fz.execution)
        last = walk_forward(ds.date, self.cfg.test_years, purge=5)[-1]
        te = last.test_idx
        # 복원한 모델의 test 예측 = 파이프라인이 백테스트에 쓴 예측
        pred = self.rep.predictions[self.rep.predictions["fold"] == last.name]
        np.testing.assert_allclose(fz.raw_score(ds, te), pred[f"score_{fz.name}"].to_numpy(),
                                   rtol=1e-9, atol=1e-12)
        np.testing.assert_allclose(fz.vol_hat(ds, te), pred["vol_har_vol"].to_numpy(), rtol=1e-9)

    def test_signal_weights_equal_backtest_target_weights(self):
        fz = self.rep.frozen
        sig = P.make_signals(fz, self.panel, self.market, log=lambda *a: None)
        ds, meta = build_dataset(self.panel, self.market, None, fz.label_cost, fz.execution)
        idx = np.where(meta["date"] == meta["date"].max())[0]
        W = _target_weights(fz.score(ds, idx)[None], fz.vol_hat(ds, idx)[None],
                            meta["adv"].to_numpy(float)[idx][None], np.ones((1, len(idx)), bool),
                            fz.backtest, fz.n_codes)[0]
        np.testing.assert_allclose(sig["target_weight"].to_numpy(), W)
        self.assertLessEqual(sig["target_weight"].sum(), fz.backtest.max_gross + 1e-12)
        self.assertTrue((sig.loc[sig["score"] <= 0, "target_weight"] == 0).all())

    def test_feature_mismatch_is_refused(self):
        with self.assertRaises(ValueError):
            P.make_signals(self.rep.frozen, self.panel, market=None, log=lambda *a: None)

    def test_numpy_models_roundtrip(self):
        panel, market = D.make_synthetic(n_days=600, codes=("A", "B"), seed=4)
        ds, _ = build_dataset(panel, market)
        tr, va, te = np.arange(0, 600), np.arange(600, 900), np.arange(900, len(ds.X))
        for cls in (M.LogisticModel, M.NaiveBaseRate, M.RidgeReturn, M.HARVol):
            m = cls().fit(ds, tr, va)
            m2 = model_from_state(model_state(m))
            np.testing.assert_allclose(m.predict(ds, te), m2.predict(ds, te), rtol=1e-12)

    @unittest.skipUnless(M.LightGBMModel.available(), "lightgbm 없음")
    def test_lgbm_roundtrip(self):
        panel, market = D.make_synthetic(n_days=600, codes=("A", "B"), seed=4)
        ds, _ = build_dataset(panel, market)
        tr, va, te = np.arange(0, 600), np.arange(600, 900), np.arange(900, len(ds.X))
        m = M.LightGBMModel(seed=0).fit(ds, tr, va)
        m2 = model_from_state(model_state(m))
        np.testing.assert_allclose(m.predict(ds, te), m2.predict(ds, te), rtol=1e-9)


class TestPlanOrders(unittest.TestCase):
    def test_quantities_sells_first_and_unmanaged_untouched(self):
        sig = _signals({"A": 0.3, "B": 0.0, "C": 0.2}, {"A": 10_000, "B": 5_000, "C": 33_000})
        plans = P.plan_orders(sig, {"B": 10, "C": 100, "Z": 7}, capital=1e7)
        got = [(p["code"], p["side"], p["qty"]) for p in plans]
        # A: floor(3e6/1e4)=300 매수, B: 전량 매도, C: floor(2e6/33000)=60 → 40 매도, Z: 관리 밖
        self.assertEqual(got, [("B", "SELL", 10), ("C", "SELL", 40), ("A", "BUY", 300)])
        self.assertEqual(plans[0]["order_key"], "2024-06-28|B|SELL")

    def test_managed_holding_without_signal_is_sold(self):
        sig = _signals({"A": 0.1}, {"A": 10_000})
        plans = P.plan_orders(sig, {"B": 5}, capital=1e6, managed={"B"})
        self.assertIn(("B", "SELL", 5), [(p["code"], p["side"], p["qty"]) for p in plans])

    def test_cash_limit_scales_buys(self):
        sig = _signals({"A": 0.5, "B": 0.5}, {"A": 1_000, "B": 1_000})
        plans = P.plan_orders(sig, {}, capital=1e6, cash=5e5, cash_buffer=1.0)
        self.assertLessEqual(sum(p["qty"] * 1_000 for p in plans), 5e5)
        self.assertEqual([p["qty"] for p in plans], [250, 250])


class TestSafety(unittest.TestCase):
    closes = {"A": 10_000, "B": 20_000}

    def test_duplicate_orders_are_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = _Env(tmp, self.closes, fill_prob=0.0)        # 미체결로 남는 주문
            sig = _signals({"A": 0.3, "B": 0.3}, self.closes)
            env.trader.run_open(sig)
            self.assertEqual(len(env.broker.sent), 2)
            # 같은 날 재실행 (새 프로세스처럼 로그를 다시 읽는다)
            t2 = env.make(tmp)
            t2.run_open(sig)
            self.assertEqual(len(env.broker.sent), 2)
            st = P.OrderLog(Path(tmp) / "orders.csv").frame()["status"]
            self.assertEqual((st == "duplicate_skipped").sum(), 2)

    def test_rerun_after_fills_sends_no_churn(self):
        """체결 뒤 같은 신호를 다시 돌려도 바뀐 잔고로 반대 방향 잔주문을 내지 않는다"""
        with tempfile.TemporaryDirectory() as tmp:
            env = _Env(tmp, self.closes, half_spread_bps=50)       # 비용으로 평가금액이 줄어든다
            sig = _signals({"A": 0.3, "B": 0.3}, self.closes)
            env.trader.run_open(sig)
            n = len(env.broker.sent)
            env.make(tmp).run_open(sig)
            self.assertEqual(len(env.broker.sent), n)

    def test_rejected_order_can_be_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = _Env(tmp, {"A": 10_000})
            sig = _signals({"A": 0.3, "X": 0.3}, {"A": 10_000, "X": 1_000})   # X: 브로커에 없음
            env.trader.run_open(sig)
            rows = env.trader.olog.frame().set_index("code")
            self.assertEqual(rows.loc["X", "status"], "rejected")
            self.assertTrue(env.trader.olog.is_active("2024-06-28|A|BUY"))
            self.assertFalse(env.trader.olog.is_active("2024-06-28|X|BUY"))

    def test_order_window(self):
        ok = lambda t: P.order_window_ok(t)[0]  # noqa: E731
        self.assertTrue(ok(dt.datetime(2024, 7, 1, 8, 30)))
        self.assertTrue(ok(dt.datetime(2024, 7, 1, 15, 19)))
        self.assertFalse(ok(dt.datetime(2024, 7, 1, 8, 29)))
        self.assertFalse(ok(dt.datetime(2024, 7, 1, 15, 20)))
        self.assertFalse(ok(dt.datetime(2024, 6, 29, 10, 0)))      # 토요일

    def test_no_orders_outside_market_hours(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = _Env(tmp, self.closes, now=dt.datetime(2024, 7, 1, 7, 0))
            self.assertEqual(env.trader.run_open(_signals({"A": 0.3}, self.closes)), [])
            self.assertEqual(env.broker.sent, [])

    def test_real_account_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = _Env(tmp, self.closes, mock=False)
            with self.assertRaises(P.RefuseError):
                env.trader.run_open(_signals({"A": 0.3}, self.closes))
            self.assertEqual(env.broker.sent, [])

    def test_signal_must_precede_trade_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = _Env(tmp, self.closes)
            with self.assertRaises(P.RefuseError):
                env.trader.run_open(_signals({"A": 0.3}, self.closes, sd="2024-07-01"))

    def test_loss_limit_flattens_and_halts(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = _Env(tmp, self.closes, holdings={"Z": 10}, managed={"A", "B"}, cash=1e7,
                       loss_limit=0.02)
            env.broker.closes["Z"] = env.broker.prices["Z"] = 1_000
            sig = _signals({"A": 0.4, "B": 0.4}, self.closes)
            env.trader.run_open(sig)
            self.assertEqual(env.broker.holdings["A"], 400)
            env.now = dt.datetime(2024, 7, 1, 10, 0)
            self.assertFalse(env.trader.check_risk())               # 아직 손실 없음
            env.broker.move_prices(-0.05)                           # 80% × -5% = -4%
            self.assertTrue(env.trader.check_risk())
            self.assertNotIn("A", env.broker.holdings)
            self.assertNotIn("B", env.broker.holdings)
            self.assertEqual(env.broker.holdings["Z"], 10)          # 관리 밖 종목은 그대로
            self.assertTrue(env.trader.elog.halted("2024-07-01"))
            n = len(env.broker.sent)
            env.trader.check_risk()                                 # 두 번 청산하지 않는다
            self.assertEqual(len(env.broker.sent), n)
            # 같은 날 다시 시작해도 새 주문을 내지 않는다
            t2 = env.make(tmp, managed={"A", "B"})
            self.assertEqual(t2.run_open(_signals({"A": 0.4}, self.closes, sd="2024-06-27")), [])
            self.assertEqual(len(env.broker.sent), n)

    def test_loss_guard_threshold(self):
        g = P.LossGuard(0.02)
        g.start(100.0)
        self.assertFalse(g.breached(98.01))
        self.assertTrue(g.breached(98.0))
        with self.assertRaises(ValueError):
            P.LossGuard(2)

    def test_partial_fills_average_price(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = _Env(tmp, self.closes, fill_prob=0.0)
            env.trader.run_open(_signals({"A": 0.1}, self.closes))
            row = env.trader.olog.rows[-1]
            on = row["order_no"]
            env.trader.on_fill(on, "A", "BUY", "partial", cum_qty=40, price=10_000)
            env.trader.on_fill(on, "A", "BUY", "partial", cum_qty=100, price=10_100)
            self.assertEqual(row["status"], "filled")
            self.assertAlmostEqual(float(row["fill_price"]), 10_060.0)


class TestSlippageReport(unittest.TestCase):
    def _log(self):
        base = {c: "" for c in P.ORDER_COLS}
        rows = [
            # 매수: 시가 10,000 → 10,010 체결 = +10bp
            dict(base, order_key="d|A|BUY", trade_date="2024-07-01", code="A", side="BUY",
                 qty="100", status="filled", fill_qty="100", fill_price="10010",
                 intended_price="10000", vol_hat="0.02", adv="1e12"),
            # 매도: 시가 20,000 → 19,900 체결 = +50bp (불리)
            dict(base, order_key="d|B|SELL", trade_date="2024-07-01", code="B", side="SELL",
                 qty="10", status="filled", fill_qty="10", fill_price="19900",
                 intended_price="20000", vol_hat="0.02", adv=""),
            # 매수가 시가보다 싸게 = -20bp (유리)
            dict(base, order_key="d|C|BUY", trade_date="2024-07-01", code="C", side="BUY",
                 qty="10", status="filled", fill_qty="10", fill_price="4990",
                 intended_price="5000", vol_hat="0.02", adv="1e12"),
            dict(base, order_key="d|A|BUY", code="A", side="BUY", status="duplicate_skipped"),
            dict(base, order_key="d|D|BUY", code="D", side="BUY", qty="5", status="sent"),
            dict(base, order_key="d|E|BUY", code="E", side="BUY", qty="5", status="rejected"),
            dict(base, order_key="2024-07-01|A|FLATTEN", trade_date="2024-07-01", code="A",
                 side="SELL", qty="100", status="filled", fill_qty="100", fill_price="9000"),
        ]
        return pd.DataFrame(rows)

    def test_slippage_sign_flags_and_counts(self):
        cost = CostModel(fee=0.00015, tax=0.0018, slippage=0.0005, impact_coef=0.5)
        det, s = P.slippage_report(self._log(), cost, margin_bps=10)
        det = det.set_index("code")
        self.assertAlmostEqual(det.loc["A", "slippage_bps"], 10.0)
        self.assertAlmostEqual(det.loc["B", "slippage_bps"], 50.0)
        self.assertAlmostEqual(det.loc["C", "slippage_bps"], -20.0)
        # A: 주문 약 1e6 / ADV 1e12 → 충격 0.5×0.02×√1e-6×1e4 = 0.1bp, 스프레드 5bp
        self.assertAlmostEqual(det.loc["A", "assumed_exec_bps"], 5.1, places=3)
        self.assertAlmostEqual(det.loc["B", "assumed_exec_bps"], 5.0)     # ADV 없음 → 충격 0
        self.assertAlmostEqual(det.loc["B", "assumed_total_bps"], 5.0 + 1.5 + 18.0)
        self.assertEqual(det["flag"].to_dict(), {"A": False, "B": True, "C": False})
        self.assertNotIn("2024-07-01|A|FLATTEN", set(det["order_key"]))
        self.assertEqual(s["flagged"], 1)
        self.assertEqual(s["duplicates_blocked"], 1)
        self.assertEqual(s["unfilled"], 1)
        self.assertEqual(s["rejected_or_error"], 1)
        self.assertEqual(s["flatten_orders"], 1)
        self.assertAlmostEqual(s["vw_slippage_bps"], (10 * 1.001e6 + 50 * 1.99e5 - 20 * 4.99e4) /
                               (1.001e6 + 1.99e5 + 4.99e4))
        self.assertFalse(s["within_tolerance"])           # 금액가중 16bp > 5bp + 10bp
        _, s2 = P.slippage_report(self._log(), cost, margin_bps=20)
        self.assertTrue(s2["within_tolerance"])

    def test_fill_opens_from_panel(self):
        log = self._log()
        log.loc[0, "intended_price"] = ""
        panel = pd.DataFrame({"date": pd.to_datetime(["2024-07-01"]), "code": ["A"],
                              "open": [10_000.0]})
        out = P.fill_opens_from_panel(log, panel)
        self.assertEqual(out.loc[0, "intended_price"], 10_000.0)
        self.assertTrue(pd.isna(out.loc[6, "intended_price"]))        # 청산 주문은 비우고 둔다


class _FakeKiwoom:
    """KiwoomAPI 대역 — 서버 구분과 체결 FID 만 흉내 낸다"""

    def __init__(self, gubun):
        self.gubun, self.chejan_callback, self.orders, self.fids = gubun, None, [], {}

    def get_account_list(self):
        return ["8000000011"]

    def get_login_info(self, tag):
        return self.gubun if tag == "GetServerGubun" else ""

    def decode_text(self, s):
        return s

    def get_chejan_data(self, fid):
        return self.fids.get(fid, "")

    def send_order(self, *args):
        self.orders.append(args)
        return 0


class TestKiwoomBroker(unittest.TestCase):
    def test_real_server_is_not_mock(self):
        from core.paper_broker import KiwoomBroker
        self.assertTrue(KiwoomBroker(_FakeKiwoom("1")).is_mock())
        self.assertFalse(KiwoomBroker(_FakeKiwoom("")).is_mock())
        self.assertFalse(KiwoomBroker(_FakeKiwoom("0")).is_mock())

    def test_market_order_and_chejan_mapping(self):
        from core.paper_broker import KiwoomBroker
        k = _FakeKiwoom("1")
        b = KiwoomBroker(k)
        self.assertEqual(b.send_order("005930", "SELL", 3)[0], 0)
        _, _, acct, otype, code, qty, price, hoga = k.orders[0][:8]
        self.assertEqual((otype, code, qty, price, hoga), (2, "005930", 3, 0, "03"))
        got = []
        b.on_fill = lambda **kw: got.append(kw)
        k.fids = {907: "2", 913: "체결", 911: "7", 914: "71,200", 908: "090001"}
        k.chejan_callback({"order_no": "0012345", "code": "005930"})
        self.assertEqual(got[0]["side"], "BUY")
        self.assertEqual((got[0]["cum_qty"], got[0]["price"]), (7, 71200.0))
        self.assertTrue(got[0]["time"].endswith("09:00:01"))


class TestDryRunCli(unittest.TestCase):
    def test_demo_runs_without_kiwoom(self):
        import paper_trade
        with tempfile.TemporaryDirectory() as tmp:
            rc = paper_trade.main(["demo", "--days", "3", "--out", tmp])
            self.assertEqual(rc, 0)
            for f in ("orders.csv", "equity.csv", "paper_report.txt", "slippage_report.csv",
                      "research/frozen_model.json"):
                self.assertTrue((Path(tmp) / f).is_file(), f)


class TestTradingFrequency(unittest.TestCase):
    def _sig(self, **kw):
        base = {"signal_date": "2024-07-01", "code": ["A", "B"], "target_weight": [0.30, 0.0],
                "close": [1000.0, 1000.0], "vol_hat": 0.02, "adv": 1e9}
        base.update(kw)
        return pd.DataFrame(base)

    def test_no_trade_band_skips_small_resize(self):
        # 보유 비중 0.29 → 목표 0.30: 차이 1%p < 구간 2%p → 주문 없음
        plans = P.plan_orders(self._sig(no_trade_band=0.02), {"A": 290}, capital=1e6)
        self.assertEqual([p for p in plans if p["code"] == "A"], [])
        plans = P.plan_orders(self._sig(no_trade_band=0.0), {"A": 290}, capital=1e6)
        self.assertEqual([p["qty"] for p in plans if p["code"] == "A"], [10])

    def test_band_does_not_block_exit_or_entry(self):
        plans = P.plan_orders(self._sig(no_trade_band=0.02), {"B": 10}, capital=1e6)
        sides = {(p["code"], p["side"]) for p in plans}
        self.assertIn(("A", "BUY"), sides)       # 신규 매수
        self.assertIn(("B", "SELL"), sides)      # 전량 매도

    def test_hold_day_places_no_orders(self):
        plans = P.plan_orders(self._sig(rebalance_day=False), {"B": 10}, capital=1e6)
        self.assertEqual(plans, [])

    def test_rebalance_day_counts_trading_days(self):
        days = pd.bdate_range("2024-07-01", periods=10)
        self.assertTrue(P.is_rebalance_day(days[0], None, days, 5))
        self.assertFalse(P.is_rebalance_day(days[4], days[0], days, 5))
        self.assertTrue(P.is_rebalance_day(days[5], days[0], days, 5))
        self.assertTrue(P.is_rebalance_day(days[1], days[0], days, 1))


if __name__ == "__main__":
    unittest.main()
