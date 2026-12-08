"""
수익률·상승확률·변동성 예측 연구 파이프라인 (64비트 연구용)

가격 수준 대신 다음을 예측하고, 거래비용을 반영한 walk-forward 백테스트로 검증한다.
  1. 다음 1일 로그수익률            fwd_ret_1
  2. 다음 1일 상승 확률 (비용 초과) fwd_dir
  3. 다음 5일 실현 변동성           fwd_vol_5

구성
  data.py      CSV 로드, 뉴스·공시 이벤트를 공개 시각 기준으로 정렬, 합성 데이터
  features.py  과거 값만 쓰는 기술지표·시장 feature
  targets.py   예측 대상 생성
  splits.py    연 단위 expanding/rolling walk-forward 분할 (purge 포함)
  models.py    Naive / Logistic / LightGBM / GRU / 앙상블 / HAR 변동성 모델
  metrics.py   예측 지표(AUC, rank IC, calibration, coverage)와 전략 지표
  backtest.py  확률·변동성 기반 포지션 결정과 비용 차감 백테스트
  pipeline.py  위 단계를 묶어 모델별 out-of-sample 성과를 비교

키움 OpenAPI 는 32비트 Python 에서만 동작하므로, 데이터는 export_ohlcv.py(32비트)로
CSV 로 내려받고 이 패키지는 64비트 Python 에서 실행한다.
"""
