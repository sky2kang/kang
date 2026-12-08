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
from prediction.features import add_market_features, build_features
from prediction.metrics import auc, rank_ic
from prediction.pipeline import PipelineConfig, build_dataset, run
from prediction.splits import walk_forward
from prediction.targets import build_targets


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

    def test_targets_are_next_day(self):
        panel, _ = D.make_synthetic(n_days=50, codes=("A",), seed=2)
        t = build_targets(panel, cost_threshold=0.001)
        c = panel["close"].to_numpy()
        np.testing.assert_allclose(t["fwd_ret_1"].iloc[:-1], np.log(c[1:] / c[:-1]))
        self.assertTrue(np.isnan(t["fwd_ret_1"].iloc[-1]))
        self.assertTrue(((t["fwd_ret_1"] > 0.001) == (t["fwd_dir"] == 1)).iloc[:-1].all())
        lr = np.log(c[1:] / c[:-1])
        self.assertAlmostEqual(t["fwd_vol_5"].iloc[0], np.std(lr[0:5], ddof=1))
        self.assertTrue(t["fwd_vol_5"].iloc[-5:].isna().all())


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
        cfg = PipelineConfig(test_years=(2022, 2023), models=("naive", "logit"), seeds=(0,))
        rep = run(panel, cfg, market=market, log=lambda *_: None)
        self.assertEqual(set(rep.fold_metrics["fold"]), {"test2022", "test2023"})
        self.assertIn("logit", rep.backtest.index)
        self.assertGreater(rep.fold_metrics.query("model == 'logit'")["auc"].mean(), 0.55)
        self.assertIn("상승확률", rep.text())
        # OOS 예측 행은 test 연도에만 존재
        years = rep.predictions["date"].dt.year.unique()
        self.assertEqual(sorted(years), [2022, 2023])


if __name__ == "__main__":
    unittest.main()
