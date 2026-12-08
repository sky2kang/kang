"""
prediction 패키지 검증 (표준 라이브러리 unittest — pytest 불필요)

  python -m unittest tests.test_prediction -v

핵심은 '데이터 누수가 없는가'와 '비용 계산이 맞는가'를 확인하는 것이다.
"""
import unittest

import numpy as np
import pandas as pd

from prediction import data as D
from prediction import models as M
from prediction.backtest import BacktestConfig, CostModel, run_backtest
from prediction.features import add_market_features, build_features, market_state
from prediction.metrics import auc, rank_ic
from prediction.pipeline import PipelineConfig, build_dataset, run
from prediction.splits import walk_forward
from prediction.metrics import deflated_sharpe, pbo_cscv
from prediction.targets import build_execution, build_targets, purge_length


class TestNoLookahead(unittest.TestCase):
    def test_truncating_future_does_not_change_features(self):
        panel, market = D.make_synthetic(n_days=400, codes=("A", "B"), seed=1)
        full = add_market_features(panel, build_features(panel), market)
        cut_date = panel["date"].iloc[250]
        p2 = panel[panel["date"] <= cut_date].reset_index(drop=True)
        m2 = market[market["date"] <= cut_date]
        part = add_market_features(p2, build_features(p2), m2)
        keep = (panel["date"] <= cut_date).to_numpy()
        a = full[keep].reset_index(drop=True)
        pd.testing.assert_frame_equal(a, part, check_exact=False, rtol=1e-10)

    def test_open_execution_target_starts_next_day(self):
        """기본(open): t일 신호의 수익은 t+1일 시가 → t+2일 시가. t일 가격은 쓰지 않는다."""
        panel, _ = D.make_synthetic(n_days=30, codes=("A",), seed=2)
        t = build_targets(panel)
        o = panel["open"].to_numpy()
        np.testing.assert_allclose(t["fwd_ret_1"].iloc[:-2], np.log(o[2:] / o[1:-1]))
        self.assertTrue(t["fwd_ret_1"].iloc[-2:].isna().all())

    def test_multi_day_horizon(self):
        """horizon=5: 라벨은 t+1 시가 → t+6 시가 수익, 백테스트용 fwd_ret_1 은 그대로 하루"""
        panel, _ = D.make_synthetic(n_days=40, codes=("A",), seed=4)
        t = build_targets(panel, cost_threshold=0.003, horizon=5)
        o = panel["open"].to_numpy()
        np.testing.assert_allclose(t["fwd_ret_h"].iloc[:-6], np.log(o[6:] / o[1:-5]))
        np.testing.assert_allclose(t["fwd_ret_1"].iloc[:-2], np.log(o[2:] / o[1:-1]))
        self.assertTrue(((t["fwd_ret_h"] > 0.003) == (t["fwd_dir"] == 1)).iloc[:-6].all())
        # purge 는 가장 멀리 보는 target 길이 이상
        self.assertEqual(purge_length(5, "open"), 6)
        self.assertEqual(purge_length(1, "open"), 5)

    def test_targets_are_next_day(self):
        panel, _ = D.make_synthetic(n_days=50, codes=("A",), seed=2)
        t = build_targets(panel, cost_threshold=0.001, execution="close")
        c = panel["close"].to_numpy()
        np.testing.assert_allclose(t["fwd_ret_1"].iloc[:-1], np.log(c[1:] / c[:-1]))
        self.assertTrue(np.isnan(t["fwd_ret_1"].iloc[-1]))
        self.assertTrue(((t["fwd_ret_1"] > 0.001) == (t["fwd_dir"] == 1)).iloc[:-1].all())
        lr = np.log(c[1:] / c[:-1])
        self.assertAlmostEqual(t["fwd_vol_5"].iloc[0], np.std(lr[0:5], ddof=1))
        self.assertTrue(t["fwd_vol_5"].iloc[-5:].isna().all())


class TestExecution(unittest.TestCase):
    def _panel(self):
        dates = pd.bdate_range("2024-01-01", periods=5)
        return pd.DataFrame({"date": dates, "code": "A",
                             "open":  [100, 100, 130, 100, 70],
                             "high":  [100, 130, 130, 100, 70],
                             "low":   [100, 100, 100, 70, 70],
                             "close": [100, 100, 100, 100, 100],
                             "volume": [1, 1, 1, 1, 0]})

    def test_limit_and_halt(self):
        p = self._panel()
        e = build_execution(p, "open")
        # t=1 → t+1 시가 +30% 상한가: 못 산다 / t=2 → 시가 0%: 둘 다 가능
        self.assertFalse(e["can_buy"].iloc[1])
        self.assertTrue(e["can_sell"].iloc[1])
        # t=3 → t+1 거래량 0 (정지): 둘 다 불가 / 마지막 행: 다음날 없음
        self.assertFalse(e["can_buy"].iloc[3] or e["can_sell"].iloc[3])
        self.assertFalse(e["can_buy"].iloc[4])
        susp = D.load_suspensions(pd.DataFrame({"code": ["A"], "suspended_from": ["2024-01-04"],
                                                "suspended_to": ["2024-01-04"]}))
        e2 = build_execution(p, "open", halted=D.in_intervals(p, susp))
        self.assertFalse(e2["can_sell"].iloc[2])      # 체결일 1/4 가 정지

    def test_blocked_buy_keeps_cash(self):
        pred = pd.DataFrame({"date": pd.bdate_range("2024-01-01", periods=2), "code": "A",
                             "score": [1.0, 1.0], "fwd_ret_1": [0.1, 0.1], "vol_hat": 0.02,
                             "can_buy": [False, True], "can_sell": [True, True]})
        d = run_backtest(pred, BacktestConfig(threshold=0.5, sizing="equal", max_weight=1.0))["daily"]
        self.assertEqual(d["exposure"].iloc[0], 0.0)
        self.assertEqual(d["exposure"].iloc[1], 1.0)

    def test_universe_excludes_outside_dates(self):
        dates = pd.bdate_range("2024-01-01", periods=4)
        panel = pd.DataFrame({"date": np.tile(dates, 2), "code": ["A"] * 4 + ["B"] * 4})
        uni = D.load_universe(pd.DataFrame({"code": ["A", "B"], "listed_from": ["", "2024-01-03"],
                                            "listed_to": ["2024-01-02", ""]}))
        m = D.in_intervals(panel, uni)
        np.testing.assert_array_equal(m, [1, 1, 0, 0, 0, 0, 1, 1])

    def test_participation_cap_and_impact(self):
        pred = pd.DataFrame({"date": pd.bdate_range("2024-01-01", periods=1), "code": "A",
                             "score": [1.0], "fwd_ret_1": [0.0], "vol_hat": 0.02, "adv": [1e8]})
        cfg = BacktestConfig(threshold=0.5, sizing="equal", max_weight=1.0, capital=1e8,
                             max_participation=0.1, cost=CostModel(0, 0, 0, impact_coef=0.5))
        d = run_backtest(pred, cfg)["daily"]
        self.assertAlmostEqual(d["exposure"].iloc[0], 0.1)          # ADV 의 10% 까지만
        self.assertAlmostEqual(d["cost"].iloc[0], 0.1 * 0.5 * 0.02 * np.sqrt(0.1))


class TestTradingFrequency(unittest.TestCase):
    def _pred(self, n=10):
        rng = np.random.default_rng(0)
        dates = pd.bdate_range("2024-01-01", periods=n)
        return pd.DataFrame({"date": np.repeat(dates, 2), "code": ["A", "B"] * n,
                             "score": rng.random(2 * n), "fwd_ret_1": 0.0, "vol_hat": 0.02})

    def test_rebalance_every_n_days(self):
        pred = self._pred()
        cfg = BacktestConfig(threshold=0.5, sizing="equal", max_weight=0.5)
        d1 = run_backtest(pred, cfg)["daily"]
        d5 = run_backtest(pred, cfg.with_(rebalance_every=5))["daily"]
        # 5일 주기: 0일·5일에만 거래
        traded = d5.index[d5["turnover"] > 0]
        self.assertTrue(set(traded) <= {d5.index[0], d5.index[5]})
        self.assertLess(d5["turnover"].sum(), d1["turnover"].sum())

    def test_rebalance_column_overrides(self):
        pred = self._pred().assign(rebalance=5)
        d = run_backtest(pred, BacktestConfig(threshold=0.5, sizing="equal", max_weight=0.5))
        self.assertEqual(d["metrics"]["rebalances"], 2)

    def test_no_trade_band_skips_small_changes(self):
        dates = pd.bdate_range("2024-01-01", periods=2)
        pred = pd.DataFrame({"date": dates, "code": "A", "score": 1.0,
                             "fwd_ret_1": [0.01, 0.0], "vol_hat": [0.02, 0.021]})
        cfg = BacktestConfig(threshold=0.5, sizing="vol", target_vol=0.01, max_weight=1.0)
        no_band = run_backtest(pred, cfg)["daily"]
        band = run_backtest(pred, cfg.with_(no_trade_band=0.05))["daily"]
        self.assertGreater(no_band["turnover"].iloc[1], 0)       # 비중 조금 줄이는 거래
        self.assertEqual(band["turnover"].iloc[1], 0)            # 구간 안이라 거래 없음
        self.assertEqual(band["turnover"].iloc[0], no_band["turnover"].iloc[0])  # 신규 매수는 그대로


class TestTradingRules(unittest.TestCase):
    """2차 리뷰: 최소 보유기간, 매수·매도 기준 분리, 순위 선택, 시장 국면, 업종 상한"""
    def _flip(self, n=6):
        # A 의 점수가 매일 기준을 넘었다 내려갔다 한다
        dates = pd.bdate_range("2024-01-01", periods=n)
        return pd.DataFrame({"date": dates, "code": "A",
                             "score": [1.0, -1.0] * (n // 2), "fwd_ret_1": 0.0, "vol_hat": 0.02})

    def _held(self, pred, cfg):
        return run_backtest(pred, cfg)["daily"]["exposure"].round(6).tolist()

    def test_min_hold_days(self):
        cfg = BacktestConfig(threshold=0.0, sizing="equal", max_weight=1.0)
        self.assertEqual(self._held(self._flip(), cfg), [1, 0, 1, 0, 1, 0])
        # 산 다음날은 팔지 않는다 → 거래일이 6일 → 3일
        self.assertEqual(self._held(self._flip(), cfg.with_(min_hold_days=2)), [1, 1, 1, 0, 1, 1])
        d = run_backtest(self._flip(), cfg.with_(min_hold_days=2))["daily"]
        self.assertEqual((d["turnover"] > 0).sum(), 3)

    def test_hold_threshold_lower_than_buy(self):
        pred = self._flip().assign(score=[1.0, 0.3, 0.3, -0.5, 1.0, 0.3])
        cfg = BacktestConfig(threshold=0.5, sizing="equal", max_weight=1.0)
        self.assertEqual(self._held(pred, cfg), [1, 0, 0, 0, 1, 0])
        # 보유 중이면 0.2 만 넘어도 유지 (hold_score = score - 0.2 > 0.5 - 0.5 로 표현)
        ph = pred.assign(score=pred["score"] - 0.5, hold_score=pred["score"] - 0.2)
        self.assertEqual(self._held(ph, cfg.with_(threshold=0.0)), [1, 1, 1, 0, 1, 1])

    def test_rank_selection_top_frac(self):
        dates = pd.bdate_range("2024-01-01", periods=3)
        codes = list("ABCDEFGHIJ")
        rows = [{"date": d, "code": c, "score": -i, "fwd_ret_1": 0.0, "vol_hat": 0.02}
                for d in dates for i, c in enumerate(codes)]
        pred = pd.DataFrame(rows)
        cfg = BacktestConfig(threshold=99.0, sizing="equal", max_weight=1.0, top_frac=0.2)
        r = run_backtest(pred, cfg)
        # 점수 절대값(임계값 99)과 무관하게 상위 20% = 2종목
        self.assertAlmostEqual(r["daily"]["exposure"].iloc[0], 2 / 10)
        self.assertEqual(set(r["contrib"].index[r["contrib"].abs() >= 0]) >= {"A", "B"}, True)

    def test_regime_filter(self):
        dates = pd.bdate_range("2024-01-01", periods=4)
        pred = pd.DataFrame({"date": dates, "code": "A", "score": 1.0, "fwd_ret_1": 0.0,
                             "vol_hat": 0.02, "mkt_risk_off": [0, 1, 0, 0],
                             "mkt_vol_spike": [1, 0, 0, 0]})
        cfg = BacktestConfig(threshold=0.0, sizing="equal", max_weight=1.0)
        self.assertEqual(self._held(pred, cfg), [1, 1, 1, 1])
        # 첫날 변동성 급등 → 신규 매수 없음, 둘째 날 20일선 아래 → 비중 절반
        self.assertEqual(self._held(pred, cfg.with_(regime_filter=True, regime_scale=0.5)),
                         [0, 0.5, 1, 1])

    def test_sector_cap(self):
        dates = pd.bdate_range("2024-01-01", periods=2)
        pred = pd.DataFrame([{"date": d, "code": c, "sector": s, "score": 1.0, "fwd_ret_1": 0.0,
                              "vol_hat": 0.02} for d in dates
                             for c, s in (("A", "반도체"), ("B", "반도체"), ("C", "은행"))])
        cfg = BacktestConfig(threshold=0.0, sizing="equal", max_weight=1.0)
        self.assertAlmostEqual(self._held(pred, cfg)[0], 1.0)
        # 반도체 2/3 → 0.4 로 제한, 은행 1/3 그대로
        self.assertAlmostEqual(self._held(pred, cfg.with_(max_sector_weight=0.4))[0],
                               0.4 + 1 / 3, places=5)

    def test_market_state_uses_past_only(self):
        panel, market = D.make_synthetic(n_days=400, codes=("A", "B"), seed=3)
        full = market_state(panel, market)
        cut = panel["date"] <= panel["date"].iloc[len(panel) // 2]
        part = market_state(panel[cut], market[market["date"] <= panel["date"][cut].max()])
        pd.testing.assert_frame_equal(full[cut], part)
        own = market_state(panel)        # 시장 지수가 없으면 동일가중 지수
        self.assertEqual(list(own.columns), ["mkt_risk_off", "mkt_vol_spike"])


class TestOverfitting(unittest.TestCase):
    def test_pbo_noise_vs_edge(self):
        rng = np.random.default_rng(0)
        noise = np.mean([pbo_cscv(pd.DataFrame(np.random.default_rng(s).normal(0, 0.01, (600, 6))))
                         for s in range(10)])
        self.assertGreater(noise, 0.3)
        x = rng.normal(0, 0.01, (600, 6))
        x[:, 0] += 0.002
        self.assertLess(pbo_cscv(pd.DataFrame(x)), 0.2)

    def test_dsr_penalises_more_trials(self):
        r = pd.Series(np.random.default_rng(1).normal(0.0008, 0.01, 750))
        trials = np.random.default_rng(2).normal(0, 0.03, 50)
        few = deflated_sharpe(r, trials[:3], 3)["dsr"]
        many = deflated_sharpe(r, trials, 50)["dsr"]
        self.assertGreater(few, many)


class TestWalkForward(unittest.TestCase):
    def test_order_and_purge(self):
        dates = pd.bdate_range("2015-01-01", "2024-12-31")
        folds = walk_forward(dates.to_numpy(), [2022, 2023, 2024], purge=5)
        self.assertEqual([f.test_year for f in folds], [2022, 2023, 2024])
        d = dates.to_numpy()
        for f in folds:
            self.assertLess(d[f.train_idx].max(), d[f.val_idx].min())
            self.assertLess(d[f.val_idx].max(), d[f.test_idx].min())
            # purge: val 시작 전 마지막 5 거래일은 train 에서 빠져야 한다
            gap = ((d > d[f.train_idx].max()) & (d < d[f.val_idx].min())).sum()
            self.assertEqual(gap, 5)
            self.assertEqual(f.train_years[0], 2015)

    def test_rolling_window(self):
        dates = pd.bdate_range("2010-01-01", "2024-12-31").to_numpy()
        f = walk_forward(dates, [2024], mode="rolling", train_window=4)[0]
        self.assertEqual(f.train_years, (2019, 2022))


class TestEvents(unittest.TestCase):
    def test_publication_time_alignment(self):
        dates = pd.to_datetime(["2024-03-04", "2024-03-05", "2024-03-06", "2024-03-08"])  # 7일 휴장
        panel = pd.DataFrame({"date": dates, "code": "005930", "close": 1.0})
        ev = pd.DataFrame({
            "code": ["005930"] * 4,
            "published_at": ["2024-03-04 09:00",   # 장중 → 3/4
                             "2024-03-04 18:00",   # 장 마감 후 → 3/5
                             "2024-03-07 10:00",   # 휴장일 → 다음 거래일 3/8
                             "2024-03-09 10:00"],  # 마지막 거래일 이후 → 버림
            "sentiment": [1.0, -1.0, 0.5, 9.0],
        })
        out = D.align_events(panel, ev)
        np.testing.assert_array_equal(out["evt_count"], [1, 1, 0, 1])
        np.testing.assert_array_equal(out["evt_sentiment_mean"], [1.0, -1.0, 0.0, 0.5])


class TestModels(unittest.TestCase):
    def _fold(self, signal):
        panel, market = D.make_synthetic(n_days=1500, codes=("A", "B", "C"), seed=3,
                                         start="2017-01-02", signal=signal)
        ds, _ = build_dataset(panel, market)
        fold = walk_forward(ds.date, [2022])[0]
        return ds, fold

    def _test_auc(self, cls, signal):
        ds, f = self._fold(signal)
        m = cls().fit(ds, f.train_idx, f.val_idx)
        ok = ~np.isnan(ds.y_dir[f.test_idx])
        return auc(ds.y_dir[f.test_idx][ok], m.predict(ds, f.test_idx)[ok])

    def test_logit_finds_planted_signal(self):
        self.assertGreater(self._test_auc(M.LogisticModel, signal=1.0), 0.56)

    def test_logit_no_signal_stays_near_half(self):
        self.assertLess(abs(self._test_auc(M.LogisticModel, signal=0.0) - 0.5), 0.04)

    @unittest.skipUnless(M.LightGBMModel.available(), "lightgbm 미설치")
    def test_lgbm_finds_planted_signal(self):
        self.assertGreater(self._test_auc(M.LightGBMModel, signal=1.0), 0.55)

    @unittest.skipUnless(M.GRUModel.available(), "torch 미설치")
    def test_gru_windows_stay_within_code(self):
        ds, f = self._fold(0.0)
        g = M.GRUModel(seq_len=10)
        g._Z = np.arange(len(ds.X), dtype=np.float32)[:, None]
        starts = np.where(np.r_[True, ds.code[1:] != ds.code[:-1]])[0]
        idx = np.array([starts[1], starts[1] + 3, starts[1] + 20])
        w = g._windows(ds, idx)[:, :, 0]
        self.assertTrue((w >= starts[1]).all())          # 앞 종목 행을 섞지 않음
        self.assertEqual(w[2, -1], idx[2])
        self.assertEqual(w[2, 0], idx[2] - 9)

    def test_har_beats_naive_vol(self):
        ds, f = self._fold(0.0)
        y = ds.y_vol[f.test_idx]
        ok = ~np.isnan(y)
        har = M.HARVol().fit(ds, f.train_idx, f.val_idx).predict(ds, f.test_idx)
        naive = M.NaiveVol().predict(ds, f.test_idx)
        rmse = lambda h: np.sqrt(np.mean((y[ok] - h[ok]) ** 2))  # noqa: E731
        self.assertLess(rmse(har), rmse(naive))


class TestMetrics(unittest.TestCase):
    def test_auc(self):
        self.assertEqual(auc([0, 0, 1, 1], [0.1, 0.2, 0.3, 0.4]), 1.0)
        self.assertEqual(auc([0, 0, 1, 1], [0.4, 0.3, 0.2, 0.1]), 0.0)
        self.assertAlmostEqual(auc([0, 1, 0, 1], [0.1, 0.2, 0.3, 0.4]), 0.75)

    def test_rank_ic_cross_section(self):
        d = np.repeat(np.arange(50), 5)
        r = np.random.default_rng(0).standard_normal(250)
        out = rank_ic(r, r, d)
        self.assertEqual(out["ic_type"], "cross-section")
        self.assertAlmostEqual(out["ic_mean"], 1.0)


class TestBacktest(unittest.TestCase):
    def _pred(self):
        dates = pd.bdate_range("2024-01-01", periods=4)
        return pd.DataFrame({"date": dates, "code": "A",
                             "score": [1.0, 1.0, 0.0, 0.0],
                             "fwd_ret_1": np.log([1.10, 0.95, 1.20, 1.0]),
                             "vol_hat": 0.02})

    def test_cost_accounting(self):
        cost = CostModel(fee=0.001, tax=0.002, slippage=0.0)
        cfg = BacktestConfig(threshold=0.5, sizing="equal", max_weight=1.0, cost=cost)
        res = run_backtest(self._pred(), cfg)
        d = res["daily"]
        # day0: 100% 매수, 수익 +10%, 매수비용 0.1%
        self.assertAlmostEqual(d["gross"].iloc[0], 0.10)
        self.assertAlmostEqual(d["cost"].iloc[0], 0.001)
        # day1: 그대로 보유 → 표류 후에도 비중 1 → 거래 없음
        self.assertAlmostEqual(d["cost"].iloc[1], 0.0)
        self.assertAlmostEqual(d["gross"].iloc[1], -0.05)
        # day2: 전량 매도 → 수수료+세금 0.3%, 수익 0 (미보유)
        self.assertAlmostEqual(d["cost"].iloc[2], 0.003)
        self.assertAlmostEqual(d["gross"].iloc[2], 0.0)
        self.assertAlmostEqual(d["turnover"].sum(), 2.0)

    def test_higher_cost_lower_return(self):
        panel, market = D.make_synthetic(n_days=300, codes=("A", "B"), seed=5)
        rng = np.random.default_rng(0)
        pred = panel[["date", "code"]].copy()
        pred["score"] = rng.random(len(pred))
        pred["fwd_ret_1"] = build_targets(panel)["fwd_ret_1"].to_numpy()
        pred["vol_hat"] = 0.02
        lo = run_backtest(pred, BacktestConfig(cost=CostModel().scaled(0)))["metrics"]
        hi = run_backtest(pred, BacktestConfig(cost=CostModel().scaled(2)))["metrics"]
        self.assertGreater(lo["total_return"], hi["total_return"])


class TestPipelineSmoke(unittest.TestCase):
    def test_runs_end_to_end(self):
        panel, market = D.make_synthetic(n_days=1300, codes=("A", "B", "C"), seed=7,
                                         start="2019-01-02", signal=1.0)
        cfg = PipelineConfig(test_years=(2022, 2023), models=("naive", "logit"), seeds=(0,),
                             horizon=1, rebalance_grid=(1,))
        rep = run(panel, cfg, market=market, log=lambda *_: None)
        self.assertEqual(set(rep.fold_metrics["fold"]), {"test2022", "test2023"})
        self.assertIn("logit", rep.backtest.index)
        self.assertGreater(rep.fold_metrics.query("model == 'logit'")["auc"].mean(), 0.55)
        self.assertIn("상승확률", rep.text())
        # 선택은 val 로만: selection 의 모델로 만든 selected 행이 있고, 승격 기준표가 있다
        self.assertIn("selected", rep.backtest.index)
        self.assertEqual(len(rep.selection), 2)
        self.assertIn("equal_weight", rep.backtest.index)
        self.assertIn("Deflated Sharpe", set(rep.promotion["criterion"]))
        # 노출도를 맞춘 기준선과 회전율 기준
        self.assertIn("equal_weight_matched", rep.backtest.index)
        self.assertAlmostEqual(rep.backtest.loc["equal_weight_matched", "exposure"],
                               rep.backtest.loc["selected", "exposure"])
        self.assertTrue({"노출도 맞춘 기준선", "회전율"} <= set(rep.promotion["criterion"]))

    def test_rank_hysteresis_regime_pipeline(self):
        panel, market = D.make_synthetic(n_days=1300, codes=("A", "B", "C", "D", "E"), seed=9,
                                         start="2019-01-02", signal=1.0)
        sectors = pd.DataFrame({"code": list("ABCDE"), "sector": ["x", "x", "y", "y", "z"]})
        cfg = PipelineConfig(test_years=(2022, 2023), models=("naive", "logit"), seeds=(0,),
                             horizon=5, rebalance_grid=(5,), label_margin=0.005, hold_gap_q=0.1,
                             backtest=BacktestConfig(min_hold_days=5, regime_filter=True,
                                                     max_sector_weight=0.3))
        rep = run(panel, cfg, market=market, log=lambda *_: None, sectors=sectors)
        th = rep.thresholds.query("model == 'logit'")
        self.assertTrue((th["hold_threshold"] <= th["threshold"]).all())
        self.assertIn("sector_rel_20", rep.feature_names)
        self.assertIn("최소 보유 5일", rep.text())
        self.assertGreater(rep.settings["label_cost"], 0.005)
        top = PipelineConfig(test_years=(2022,), models=("logit",), seeds=(0,), horizon=5,
                             rebalance_grid=(5,), backtest=BacktestConfig(top_frac=0.4))
        r2 = run(panel, top, market=market, log=lambda *_: None)
        self.assertLessEqual(r2.backtest.loc["selected", "exposure"], 1.0)

    def test_horizon_and_rebalance_selected_on_val(self):
        panel, market = D.make_synthetic(n_days=1300, codes=("A", "B", "C"), seed=8,
                                         start="2019-01-02", signal=1.0)
        cfg = PipelineConfig(test_years=(2022, 2023), models=("naive", "logit"), seeds=(0,),
                             horizon=5, rebalance_grid=(1, 5))
        rep = run(panel, cfg, market=market, log=lambda *_: None)
        self.assertTrue(set(rep.selection["rebalance"]) <= {1, 5})
        self.assertTrue(set(rep.thresholds["rebalance"].dropna()) <= {1, 5})
        self.assertIn("fwd_ret_h", rep.predictions.columns)
        self.assertIn("예측 기간: 다음 5일", rep.text())
        # OOS 예측 행은 test 연도에만 존재
        years = rep.predictions["date"].dt.year.unique()
        self.assertEqual(sorted(years), [2022, 2023])


if __name__ == "__main__":
    unittest.main()
