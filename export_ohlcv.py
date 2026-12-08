"""
키움 일봉(수정주가) → CSV 내보내기 (32비트 Python + 키움 OpenAPI+ 환경에서 실행)

예측 연구(run_prediction.py)는 64비트 Python 에서 돌리므로, 데이터는 이 스크립트로 먼저 받아 둔다.

실행:
  python export_ohlcv.py 005930 000660 035420 --start 20150101
  python export_ohlcv.py --codes-file universe.txt --start 20150101
  python export_ohlcv.py 069500 --out data/market      # 시장 기준 (KODEX 200)

출력: <out>/<종목코드>.csv  (date,open,high,low,close,volume)

생존편향 주의: 지금 상장된 종목만 받으면 상장폐지 종목이 빠진다.
과거 시점의 유니버스(예: 연도별 KOSPI200 구성종목)를 codes-file 에 넣는 편이 좋다.
키움에서 조회되지 않는 상장폐지 종목은 별도 데이터 출처가 필요하다.
"""
import argparse
import os
import sys

from PyQt5.QtWidgets import QApplication

from core.kiwoom import KiwoomAPI
from core.market_data import MarketDataAPI


def main():
    ap = argparse.ArgumentParser(description="키움 일봉 CSV 내보내기")
    ap.add_argument("codes", nargs="*", help="종목코드 목록")
    ap.add_argument("--codes-file", help="한 줄에 종목코드 하나")
    ap.add_argument("--start", default="20150101", help="시작일 YYYYMMDD")
    ap.add_argument("--out", default=os.path.join("data", "ohlcv"))
    a = ap.parse_args()

    codes = list(a.codes)
    if a.codes_file:
        with open(a.codes_file, encoding="utf-8") as f:
            codes += [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
    if not codes:
        ap.error("종목코드를 하나 이상 지정하세요")

    app = QApplication(sys.argv)  # noqa: F841
    kiwoom = KiwoomAPI()
    kiwoom.login()
    mdata = MarketDataAPI(kiwoom)
    os.makedirs(a.out, exist_ok=True)

    for i, code in enumerate(codes, 1):
        df = mdata.get_daily_ohlcv(code, a.start, adj_price=1)
        path = os.path.join(a.out, f"{code}.csv")
        if df.empty:
            print(f"[{i}/{len(codes)}] {code}: 데이터 없음 — 건너뜀")
            continue
        df["date"] = df["date"].dt.strftime("%Y-%m-%d")
        df.to_csv(path, index=False)
        print(f"[{i}/{len(codes)}] {code}: {len(df)}일 "
              f"({df['date'].iloc[0]} ~ {df['date'].iloc[-1]}) → {path}")


if __name__ == "__main__":
    main()
