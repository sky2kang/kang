"""
paper trading 용 키움 모의투자 브로커 (prediction.paper.PaperTrader 가 쓰는 인터페이스)

- 모의투자 서버(GetServerGubun == "1")가 아니면 is_mock() 이 False → PaperTrader 가 거부한다.
- 비밀번호는 다루지 않는다. 로그인은 사용자가 키움 로그인 창에서 직접 하고,
  잔고 조회(opw00018)는 '계좌비밀번호 저장(AOD)'에 등록된 값을 쓰도록 빈 값을 넘긴다.
- 주문은 시장가(hoga "03")다. 08:30~09:00 에 넣으면 시가 동시호가로 체결된다.
- TR 데이터는 OnReceiveTrData 콜백 안에서만 읽을 수 있어 KiwoomAPI.comm_rq_data 의
  single_fields / multi_fields 로 읽는다. 체결 정보도 OnReceiveChejanData 안에서 읽는다.
"""
import datetime as _dt

from utils.logger import get_logger

logger = get_logger(__name__)

SCREEN_ORDER = "7100"
SCREEN_BALANCE = "7101"
SCREEN_PRICE = "7102"

# 체결/잔고 FID
FID_ORDER_NO, FID_CODE, FID_STATUS = 9203, 9001, 913
FID_ORDER_QTY, FID_CUM_QTY, FID_PRICE = 900, 911, 910
FID_UNIT_PRICE, FID_SIDE, FID_TIME = 914, 907, 908


def _num(s):
    s = (s or "").replace(",", "").replace("+", "").strip()
    try:
        return abs(float(s))
    except ValueError:
        return 0.0


class KiwoomBroker:
    def __init__(self, kiwoom, account=None):
        self.api = kiwoom
        accounts = kiwoom.get_account_list()
        if not accounts:
            raise RuntimeError("로그인한 계정에 계좌가 없습니다.")
        if account and account not in accounts:
            raise RuntimeError(f"계좌 {account} 가 로그인 계정의 계좌 목록에 없습니다: {accounts}")
        self.account = account or accounts[0]
        self.on_fill = None
        kiwoom.chejan_callback = self._on_chejan

    # ── 안전장치 ─────────────────────────────────────────────────────────
    def server_gubun(self):
        return (self.api.get_login_info("GetServerGubun") or "").strip()

    def is_mock(self):
        return self.server_gubun() == "1"

    # ── 조회 ─────────────────────────────────────────────────────────────
    def snapshot(self):
        a = self.api
        a.set_input_value("계좌번호", self.account)
        a.set_input_value("비밀번호", "")                 # AOD 등록 비밀번호 사용 — 직접 입력하지 않는다
        a.set_input_value("비밀번호입력매체구분", "00")
        a.set_input_value("조회구분", "2")
        ret = a.comm_rq_data("paper잔고", "opw00018", 0, SCREEN_BALANCE,
                             single_fields=["총평가금액", "추정예탁자산", "총매입금액"],
                             multi_fields=["종목번호", "보유수량", "현재가"])
        if ret != 0:
            raise RuntimeError(f"잔고 조회 실패 (opw00018 ret={ret})")
        single, multi = a.tr_data.get("single", {}), a.tr_data.get("multi", [])
        stock_eval = _num(single.get("총평가금액"))
        equity = _num(single.get("추정예탁자산")) or stock_eval
        holdings, prices = {}, {}
        for r in multi:
            code = (r.get("종목번호") or "").replace("A", "").strip()
            q = int(_num(r.get("보유수량")))
            if code and q > 0:
                holdings[code] = q
                prices[code] = _num(r.get("현재가"))
        return {"equity": equity, "cash": max(equity - stock_eval, 0.0),
                "holdings": holdings, "prices": prices}

    def open_price(self, code):
        a = self.api
        a.set_input_value("종목코드", code)
        if a.comm_rq_data("paper시가", "opt10001", 0, SCREEN_PRICE, single_fields=["시가"]) != 0:
            return None
        v = _num(a.tr_data.get("single", {}).get("시가"))
        return v or None

    # ── 주문 ─────────────────────────────────────────────────────────────
    def send_order(self, code, side, qty):
        order_type = 1 if side == "BUY" else 2
        ret = self.api.send_order(f"paper_{side.lower()}", SCREEN_ORDER, self.account,
                                  order_type, code, int(qty), 0, "03")
        return ret, ""          # 주문번호는 체결 이벤트(접수)로 온다

    def _on_chejan(self, ev):
        """KiwoomAPI._on_receive_chejan_data 안에서 호출된다 → 추가 FID 도 여기서 읽는다."""
        if self.on_fill is None:
            return
        g = self.api.get_chejan_data
        side = "SELL" if g(FID_SIDE).strip() == "1" else "BUY"
        status_kr = (self.api.decode_text(g(FID_STATUS)) or "").strip()
        cum = int(_num(g(FID_CUM_QTY)))
        unit_px = _num(g(FID_UNIT_PRICE)) or _num(g(FID_PRICE))
        status = {"접수": "accepted", "확인": "accepted", "체결": "partial"}.get(status_kr,
                                                                            "accepted")
        if "취소" in status_kr:
            status = "canceled"
        elif "거부" in status_kr:
            status = "rejected"
        t = g(FID_TIME).strip()
        ftime = None
        if len(t) == 6:
            ftime = _dt.datetime.now().strftime("%Y-%m-%d ") + f"{t[:2]}:{t[2:4]}:{t[4:]}"
        try:
            self.on_fill(order_no=ev.get("order_no", ""), code=ev.get("code", ""), side=side,
                         status=status, cum_qty=cum, price=unit_px, time=ftime)
        except Exception as e:  # noqa: BLE001 — 콜백 예외가 OCX 이벤트 루프를 깨지 않게
            logger.error(f"paper 체결 처리 오류: {e}")

    def process_events(self, ms=0):
        from PyQt5.QtCore import QEventLoop, QTimer
        loop = QEventLoop()
        QTimer.singleShot(max(int(ms), 1), loop.quit)
        loop.exec_()
