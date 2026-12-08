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
"""
import argparse
import sys

from prediction import data as D
from prediction.backtest import BacktestConfig, CostModel
from prediction.pipeline import PipelineConfig, run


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
    ap.add_argument("--models", nargs="+", default=["naive", "momentum", "logit", "lgbm", "gru"])
    ap.add_argument("--seeds", type=int, nargs="+", default=[0, 1, 2])
    ap.add_argument("--fee", type=float, default=0.00015)
    ap.add_argument("--tax", type=float, default=0.0018)
    ap.add_argument("--slippage", type=float, default=0.0005)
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
    events = None
    if a.events:
        import pandas as pd
        events = pd.read_csv(a.events, dtype={"code": str})

    cfg = PipelineConfig(
        test_years=tuple(a.test_years), first_train_year=a.first_train_year, mode=a.mode,
        train_window=a.train_window, models=tuple(a.models), seeds=tuple(a.seeds),
        label_cost=a.label_cost,
        backtest=BacktestConfig(sizing=a.sizing, max_weight=a.max_weight,
                                cost=CostModel(a.fee, a.tax, a.slippage)))
    report = run(panel, cfg, market=market, events=events)
    print()
    print(report.text())
    out = report.save(a.out)
    print(f"\n결과 저장: {out}")


if __name__ == "__main__":
    sys.exit(main())
