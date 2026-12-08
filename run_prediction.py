"""
수익률·상승확률·변동성 예측 walk-forward 검증 (64비트 Python 연구용)

실행 예:
  # 합성 데이터로 파이프라인 동작 확인 (데이터 없이 바로 실행)
  python run_prediction.py --demo

  # export_ohlcv.py 로 받은 CSV 폴더 + 시장지수(KODEX200) + 뉴스 점수
  python run_prediction.py --data-dir data/ohlcv --market data/market/069500.csv \\
      --events data/news_scores.csv --test-years 2022 2023 2024

  # 모델 선택, 비용 조정
  python run_prediction.py --data-dir data/ohlcv --models naive logit lgbm --slippage 0.001

  # point-in-time 유니버스·거래정지, 운용자산 5억·주문 비율 3% 상한
  python run_prediction.py --data-dir data/ohlcv --universe data/universe.csv \\
      --suspensions data/suspensions.csv --capital 5e8 --max-participation 0.03

universe.csv    : code, listed_from, listed_to, universe_start, universe_end (빈칸 = 제한 없음)
suspensions.csv : code, suspended_from, suspended_to
같은 --out 폴더에서 돌린 횟수를 trials.csv 에 기록하고, Deflated Sharpe 에 반영한다.
마지막 fold 에서 val 로 고른 모델·임계값은 <out>/frozen_model.json 으로 저장한다 (paper_trade.py 용).
"""
import argparse
import sys

from prediction import data as D
from prediction.backtest import BacktestConfig, CostModel
from prediction.pipeline import FROZEN_FILE, PipelineConfig, count_trials, run


def main(argv=None):
    # Windows 콘솔(cp949)에서 표현 못 하는 문자가 있어도 멈추지 않게 한다
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="walk-forward 예측·백테스트")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--demo", action="store_true", help="합성 데이터 사용")
    src.add_argument("--data-dir", help="종목별 CSV 폴더 (date,open,high,low,close,volume)")
    ap.add_argument("--market", help="시장지수/ETF CSV (date,close)")
    ap.add_argument("--events", help="뉴스·공시 점수 CSV (code,published_at,<점수...>)")
    ap.add_argument("--test-years", type=int, nargs="+", default=[2022, 2023, 2024])
    ap.add_argument("--first-train-year", type=int)
    ap.add_argument("--mode", choices=["expanding", "rolling"], default="expanding")
    ap.add_argument("--train-window", type=int, default=6, help="rolling 모드 train 연수")
    ap.add_argument("--models", nargs="+",
                    default=["naive", "momentum", "reversal", "logit", "lgbm", "gru"])
    ap.add_argument("--execution", choices=["open", "close"], default="open",
                    help="open = t+1일 시가 체결 (기본), close = 같은 봉 종가 체결 (비교용)")
    ap.add_argument("--horizon", type=int, default=5,
                    help="예측 기간(거래일): 다음 N일 보유 수익의 상승 여부를 맞힌다")
    ap.add_argument("--rebalance", type=int, nargs="+", default=[1, 5, 10],
                    help="리밸런싱 주기 후보(거래일). fold 마다 val 로 고른다")
    ap.add_argument("--no-trade-band", type=float, default=0.02,
                    help="비중 차이가 이보다 작으면 거래하지 않음 (0.02 = 2%%p)")
    ap.add_argument("--universe", help="투자 유니버스 CSV (point-in-time)")
    ap.add_argument("--suspensions", help="거래정지 구간 CSV")
    ap.add_argument("--seeds", type=int, nargs="+", default=[0, 1, 2])
    ap.add_argument("--fee", type=float, default=0.00015)
    ap.add_argument("--tax", type=float, default=0.0018)
    ap.add_argument("--slippage", type=float, default=0.0005, help="기본 스프레드 (매수·매도 각각)")
    ap.add_argument("--impact", type=float, default=0.5, help="시장충격 계수 (0 = 끔)")
    ap.add_argument("--capital", type=float, default=1e8, help="운용 자산 (원)")
    ap.add_argument("--max-participation", type=float, default=0.05,
                    help="주문금액 / 20일 평균 거래대금 상한")
    ap.add_argument("--max-positions", type=int, default=0, help="최대 보유 종목 수 (0 = 제한 없음)")
    ap.add_argument("--sizing", choices=["vol", "equal"], default="vol")
    ap.add_argument("--max-weight", type=float, default=0.3)
    ap.add_argument("--label-cost", type=float, help="상승 라벨 기준 수익률 (기본: 왕복 비용)")
    ap.add_argument("--out", default="data/prediction", help="결과 저장 폴더")
    a = ap.parse_args(argv)

    if a.demo:
        panel, market = D.make_synthetic()
        a.test_years = [y for y in a.test_years if y <= 2024]
    else:
        panel = D.load_dir(a.data_dir)
        market = D.load_market(a.market) if a.market else None
    import pandas as pd
    events = pd.read_csv(a.events, dtype={"code": str}) if a.events else None
    universe = D.load_universe(a.universe) if a.universe else None
    suspensions = D.load_suspensions(a.suspensions) if a.suspensions else None

    cfg = PipelineConfig(
        test_years=tuple(a.test_years), first_train_year=a.first_train_year, mode=a.mode,
        train_window=a.train_window, models=tuple(a.models), seeds=tuple(a.seeds),
        label_cost=a.label_cost, execution=a.execution, n_prior_trials=count_trials(a.out),
        horizon=a.horizon, rebalance_grid=tuple(a.rebalance),
        backtest=BacktestConfig(sizing=a.sizing, max_weight=a.max_weight,
                                max_positions=a.max_positions, capital=a.capital,
                                max_participation=a.max_participation,
                                no_trade_band=a.no_trade_band,
                                cost=CostModel(a.fee, a.tax, a.slippage, a.impact)))
    report = run(panel, cfg, market=market, events=events, universe=universe,
                 suspensions=suspensions)
    print()
    print(report.text())
    out = report.save(a.out)
    print(f"\n결과 저장: {out}")
    if report.frozen is not None:
        print(f"고정 모델 저장: {out / FROZEN_FILE}  (paper_trade.py signal --bundle 에 지정)")


if __name__ == "__main__":
    sys.exit(main())
