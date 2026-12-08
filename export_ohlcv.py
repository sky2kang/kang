"""
키움 일봉(수정주가) → CSV 내보내기 (32비트 Python + 키움 OpenAPI+ 환경에서 실행)

예측 연구(run_prediction.py)는 64비트 Python 에서 돌리므로, 데이터는 이 스크립트로 먼저 받아 둔다.

실행:
  python export_ohlcv.py 005930 000660 035420 --start 20150101
  python export_ohlcv.py --codes-file universe.txt --start 20150101
  python export_ohlcv.py 069500 --out data/market      # 시장 기준 (KODEX 200)
  python export_ohlcv.py 005930 000660 --market 069500  # 종목 + 시장 기준을 한 번 로그인으로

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
    ap.add_argument("--market", help="시장 기준 종목코드 (예: 069500 KODEX 200)")
    ap.add_argument("--market-out", default=os.path.join("data", "market"))
    a = ap.parse_args()

    codes = list(a.codes)
    if a.codes_file:
        with open(a.codes_file, encoding="utf-8") as f:
            codes += [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
    if not codes and not a.market:
        ap.error("종목코드를 하나 이상 지정하세요")
    jobs = [(c, a.out) for c in codes]
    if a.market:
        jobs.append((a.market, a.market_out))

    app = QApplication(sys.argv)  # noqa: F841
    kiwoom = KiwoomAPI()
    kiwoom.login()
    mdata = MarketDataAPI(kiwoom)
    print("로그인 성공 — 데이터 수신 시작", flush=True)

    n, ok = len(jobs), 0
    for i, (code, out_dir) in enumerate(jobs, 1):
        os.makedirs(out_dir, exist_ok=True)
        df = mdata.get_daily_ohlcv(code, a.start, adj_price=1)
        path = os.path.join(out_dir, f"{code}.csv")
        if df.empty:
            print(f"[{i}/{n}] {code}: 데이터 없음 — 건너뜀", flush=True)
            continue
        df["date"] = df["date"].dt.strftime("%Y-%m-%d")
        df.to_csv(path, index=False)
        ok += 1
        print(f"[{i}/{n}] {code}: {len(df)}일 "
              f"({df['date'].iloc[0]} ~ {df['date'].iloc[-1]}) → {path}", flush=True)
    print(f"완료: {ok}/{n}개 저장", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
