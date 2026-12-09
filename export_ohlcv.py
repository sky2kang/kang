"""
키움 일봉(수정주가) → CSV 내보내기 (32비트 Python + 키움 OpenAPI+ 환경에서 실행)

예측 연구(run_prediction.py)는 64비트 Python 에서 돌리므로, 데이터는 이 스크립트로 먼저 받아 둔다.

실행:
  python export_ohlcv.py 005930 000660 035420 --start 20150101
  python export_ohlcv.py --codes-file universe.txt --start 20150101
  python export_ohlcv.py 069500 --out data/market      # 시장 기준 (KODEX 200)
  python export_ohlcv.py 005930 000660 --market 069500  # 종목 + 시장 기준을 한 번 로그인으로
  python export_ohlcv.py --index 201 --out data/ohlcv_k200 --sectors-out data/ohlcv_k200/sectors.csv
      # KOSPI200 현재 구성종목(업종코드 201)을 받아 일봉 + 업종 분류까지 저장

출력: <out>/<종목코드>.csv  (date,open,high,low,close,volume)
      <out>/names.csv         (code,name — 키움 종목명. GUI 가 종목명 표시에 쓴다)

생존편향 주의: 지금 상장된 종목만 받으면 상장폐지 종목이 빠진다.
과거 시점의 유니버스(예: 연도별 KOSPI200 구성종목)를 codes-file 에 넣는 편이 좋다.
키움에서 조회되지 않는 상장폐지 종목은 별도 데이터 출처가 필요하다.
"""
import argparse
import csv
import os
import re
import sys
import time

from PyQt5.QtWidgets import QApplication

from core.kiwoom import KiwoomAPI
from core.market_data import MarketDataAPI


NAMES_FILE = "names.csv"


def save_names(out_dir, names):
    """out_dir/names.csv 에 code,name 을 합쳐 쓴다 (기존 항목 유지, 새 이름으로 갱신)."""
    path = os.path.join(out_dir, NAMES_FILE)
    merged = {}
    if os.path.isfile(path):
        with open(path, encoding="utf-8-sig", newline="") as f:
            merged = {r["code"]: r["name"] for r in csv.DictReader(f) if r.get("code")}
    merged.update({c: n for c, n in names.items() if n})
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["code", "name"])
        w.writerows(sorted(merged.items()))


def index_members(kiwoom, index_code, market="0"):
    """업종별주가요청(opt20002) 으로 지수 구성종목 코드를 읽는다 (예: 201 = KOSPI200).

    현재 구성종목만 나온다 (생존편향). 연속 조회로 끝까지 받는다.
    """
    codes, prev_next = [], 0
    for _page in range(20):
        ret = -1
        for attempt in range(3):
            kiwoom.set_input_value("시장구분", market)
            kiwoom.set_input_value("업종코드", index_code)
            ret = kiwoom.comm_rq_data("업종별주가요청", "opt20002", prev_next, "2001",
                                      multi_fields=["종목코드", "종목명"])
            if ret not in (-200, -308, -1):
                break
            time.sleep(1.0 + attempt)
        if ret != 0:
            break
        codes += [r["종목코드"].strip().lstrip("A") for r in kiwoom.tr_data["multi"]
                  if r.get("종목코드", "").strip()]
        if kiwoom.tr_data.get("prev_next") != "2":
            break
        prev_next = 2
    return list(dict.fromkeys(codes))


def stock_sector(kiwoom, code):
    """키움 마스터 정보의 업종구분 (예: '전기전자'). 못 읽으면 '기타'."""
    try:
        raw = kiwoom.dynamicCall("KOA_Functions(QString, QString)", "GetMasterStockInfo", code)
    except Exception:
        return "기타"
    for part in str(raw).split(";"):
        key, _, val = part.partition("|")
        if key.strip() == "업종구분" and val.strip():
            return val.strip()
    return "기타"


def main():
    ap = argparse.ArgumentParser(description="키움 일봉 CSV 내보내기")
    ap.add_argument("codes", nargs="*", help="종목코드 목록")
    ap.add_argument("--codes-file", help="한 줄에 종목코드 하나")
    ap.add_argument("--start", default="20150101", help="시작일 YYYYMMDD")
    ap.add_argument("--out", default=os.path.join("data", "ohlcv"))
    ap.add_argument("--market", help="시장 기준 종목코드 (예: 069500 KODEX 200)")
    ap.add_argument("--market-out", default=os.path.join("data", "market"))
    ap.add_argument("--index", help="지수 구성종목을 받을 키움 업종코드 (예: 201 = KOSPI200)")
    ap.add_argument("--sectors-out", help="업종 분류 CSV(code,sector) 저장 경로")
    ap.add_argument("--skip-existing", action="store_true",
                    help="이미 받은 종목 CSV 는 건너뜀 (중단 후 이어 받기)")
    a = ap.parse_args()

    codes = list(a.codes)
    if a.codes_file:
        with open(a.codes_file, encoding="utf-8") as f:
            # "005930 삼성전자" 처럼 이름이 붙은 줄도 첫 칸(코드)만 쓴다
            codes += [ln.split()[0] for ln in f if ln.strip() and not ln.startswith("#")]
    codes = [c for c in codes if re.fullmatch(r"\d[0-9A-Z]{5}", c)]
    if not codes and not a.market and not a.index:
        ap.error("종목코드를 하나 이상 지정하세요")

    app = QApplication(sys.argv)  # noqa: F841
    kiwoom = KiwoomAPI()
    kiwoom.login()
    mdata = MarketDataAPI(kiwoom)
    print("로그인 성공 — 데이터 수신 시작", flush=True)

    if a.index:
        members = index_members(kiwoom, a.index)
        print(f"지수 {a.index} 구성종목 {len(members)}개", flush=True)
        if not members:
            print("구성종목을 읽지 못했습니다.", flush=True)
            return 1
        codes = list(dict.fromkeys(codes + members))
    if a.sectors_out and codes:
        os.makedirs(os.path.dirname(a.sectors_out) or ".", exist_ok=True)
        with open(a.sectors_out, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["code", "sector"])
            w.writerows((c, stock_sector(kiwoom, c)) for c in codes)
        print(f"업종 분류 저장 → {a.sectors_out}", flush=True)

    jobs = [(c, a.out) for c in codes]
    if a.market:
        jobs.append((a.market, a.market_out))

    n, ok = len(jobs), 0
    names = {}   # out_dir → {code: name}
    for i, (code, out_dir) in enumerate(jobs, 1):
        os.makedirs(out_dir, exist_ok=True)
        name = kiwoom.get_master_code_name(code)
        label = f"{code} {name}" if name else code
        path = os.path.join(out_dir, f"{code}.csv")
        if a.skip_existing and os.path.isfile(path):
            names.setdefault(out_dir, {})[code] = name
            ok += 1
            print(f"[{i}/{n}] {label}: 이미 있음 — 건너뜀", flush=True)
            continue
        df = mdata.get_daily_ohlcv(code, a.start, adj_price=1)
        path = os.path.join(out_dir, f"{code}.csv")
        if df.empty:
            print(f"[{i}/{n}] {label}: 데이터 없음 — 건너뜀", flush=True)
            continue
        names.setdefault(out_dir, {})[code] = name
        df["date"] = df["date"].dt.strftime("%Y-%m-%d")
        df.to_csv(path, index=False)
        ok += 1
        print(f"[{i}/{n}] {label}: {len(df)}일 "
              f"({df['date'].iloc[0]} ~ {df['date'].iloc[-1]}) → {path}", flush=True)
    for out_dir, m in names.items():
        save_names(out_dir, m)
    print(f"완료: {ok}/{n}개 저장", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
