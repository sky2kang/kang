# 키움증권 OpenAPI+ 자동매매 프로그램

Python + PyQt5 기반 키움증권 자동매매 시스템입니다.

## 시스템 요구사항

| 항목 | 내용 |
|------|------|
| OS | **Windows 10/11 64bit** (키움 OpenAPI+ 는 Windows 전용) |
| Python | 3.8 ~ 3.11 (32bit 또는 64bit) |
| 키움 계좌 | 키움증권 계좌 개설 필요 |

---

## 빠른 시작 (초보자용) ⭐

키움 OpenAPI+ 설치 후, **딱 2개 파일만** 더블클릭하면 됩니다.

1. **`setup.bat`** 더블클릭 → 패키지 설치 + 설정 마법사가 질문으로 `.env` 자동 생성
2. **`run.bat`** 더블클릭 → 자동매매 시작 (비정상 종료 시 자동 재시작)

> 처음에는 무조건 **모의투자**로 시작됩니다. 충분히 테스트한 뒤 실거래로 전환하세요.

---

## 설치 순서 (수동)

### 1. 키움증권 OpenAPI+ 설치
1. [키움증권 홈페이지](https://www.kiwoom.com) → 트레이딩 → Open API+ 메뉴
2. `KHOpenAPI.exe` 다운로드 및 설치
3. **모의투자 신청** (홈페이지 → 트레이딩 → 모의투자 신청)

### 2. Python 패키지 설치
```bash
pip install -r requirements.txt
```

### 3. 환경 변수 설정 (둘 중 택1)
```bash
# 방법 A: 설정 마법사 (초보자 추천 - 질문에 답하면 자동 생성)
python setup_wizard.py

# 방법 B: 직접 편집
cp .env.example .env   # .env 를 열어 계좌번호 등 입력
```

### 4. 실행
```bash
# 모의투자 (기본) - MA 골든크로스 전략
python main.py

# RSI 전략으로 실행
python main.py --strategy rsi

# 조건검색식 기반 매매 (HTS에서 만든 조건식 이름 지정)
python main.py --mode condition --condition "급등주포착"

# 여러 조건식 동시 운영 (쉼표로 구분)
python main.py --mode condition --condition "급등주포착,눌림목공략"

# GUI 대시보드 실행
python main.py --gui

# 개별 종목 상세 분석
python main.py --analyze 005930

# 전략 백테스트 (실전 투입 전 검증)
python run_backtest.py 005930 --days 365

# 실거래 모드 (주의!)
python main.py --simul false
```

---

## 초보자 보호 기능

| 기능 | 설명 |
|------|------|
| **설정 마법사** | `setup_wizard.py` — 질문-답변으로 `.env` 자동 생성 |
| **모의투자 우선** | 마법사 기본값이 모의투자, 실거래 전환 시 경고 |
| **실거래 이중확인** | GUI에서 실거래 시작 시 재확인 팝업 |
| **일일 손실 한도** | 하루 -10%(기본) 도달 시 신규 매수 자동 중단 |
| **일일 주문 한도** | 하루 20회(기본) 초과 시 주문 차단 (무한반복 방지) |
| **장외 시간 차단** | 평일 09:00~15:30 외 주문 차단 |
| **잔고 부족 경고** | 주문가능액 부족 시 매수 차단 |
| **한글 오류 안내** | 키움 오류코드를 한글 + 해결방법으로 변환 (`utils/errors.py`) |
| **자동 재시작** | `run.bat` 이 비정상 종료 시 자동 재실행 |
| **로그 자동 정리** | 30일 지난 로그 자동 삭제 |
| **시작프로그램 등록** | `install_autostart.bat` 으로 PC 부팅 시 자동 실행 |

### GUI 대시보드
`python main.py --gui` 로 실행. 코드 수정 없이 화면에서:
- 계좌 현황 / 보유종목 / 수익률 실시간 확인
- 손절·익절·매수금액·종목수를 입력창으로 조절
- 매매 시작/중지 버튼, 실시간 로그, 안전장치 상태 표시

### 개별 종목 상세 분석
`python main.py --analyze 005930` — 이동평균·RSI·MACD·볼린저밴드·거래량·
지지/저항선을 종합해 **매수/중립/매도 의견**을 점수와 함께 제시합니다.

### 백테스트
`python run_backtest.py 005930` — MA vs RSI 전략을 과거 데이터로 시뮬레이션하여
수익률·승률·최대낙폭(MDD)을 비교하고 추천 전략을 알려줍니다.

### 수익률·변동성 예측 연구 (64비트)
`prediction_gui.bat` (GUI) 또는 `python run_prediction.py --demo` — 가격 대신 다음날 수익률·상승확률·5일 변동성을 예측하고,
Naive·로지스틱·LightGBM·GRU 를 연 단위 walk-forward 와 거래비용 차감 백테스트로 비교합니다.
사용법과 결과 해석은 [docs/예측모델_연구파이프라인.md](docs/예측모델_연구파이프라인.md) 를 보세요.

---

## 조건검색식 기반 자동매매 (실전형) ⭐

HTS(영웅문)에서 직접 만든 **조건검색식**을 실시간으로 받아 매매하는 방식입니다.
국내 자동매매에서 가장 많이 쓰이는 실전 패턴입니다.

### 동작 방식
| 이벤트 | 동작 |
|--------|------|
| 종목이 조건식에 **편입(I)** | 자동 **매수** |
| 보유 종목이 조건식에서 **이탈(D)** | 자동 **매도** |
| 손절(-5%) / 익절(+10%) | 3분마다 보유종목 점검 후 매도 |

### 사용 순서
1. **영웅문HTS [0150] 조건검색** 화면에서 원하는 조건식 작성
2. 조건식을 **"내 조건식"으로 저장** (예: `급등주포착`)
3. 저장한 조건식 이름으로 실행:
   ```bash
   python main.py --mode condition --condition "급등주포착"
   ```

> 조건식은 서버에 저장되어야 API가 불러올 수 있습니다.
> 로컬에만 있는 조건식은 인식되지 않으니 반드시 **저장** 하세요.

### 조건검색 모드 전용 리스크 설정
지표 전략 모드와 별개로 조건검색 모드만의 매수금액/종목수/손절·익절을 `.env`에서 지정할 수 있습니다.
미지정 시 일반 설정값을 그대로 사용합니다.

```
COND_MAX_BUY_AMOUNT=500000   # 조건검색 1회 매수금액
COND_MAX_STOCK_COUNT=10      # 조건검색 최대 보유 종목수
COND_STOP_LOSS_RATE=-0.03    # 조건검색 손절 (-3%)
COND_TAKE_PROFIT_RATE=0.05   # 조건검색 익절 (+5%)
```

### 여러 조건식 동시 운영
쉼표로 여러 조건식을 넘기면 각각 별도 화면번호로 동시에 실시간 감시합니다.
어느 조건식이든 종목이 편입되면 매수, 매수했던 조건에서 이탈하면 매도합니다.

---

## 매매 알림 (슬랙 / 텔레그램)

매수·매도 체결 시 슬랙 또는 텔레그램으로 실시간 알림을 받을 수 있습니다.
`.env`에 사용할 채널 정보만 입력하면 자동 활성화됩니다 (둘 다 비우면 비활성화).

### 슬랙 설정
1. Slack → Apps → **Incoming Webhooks** 추가
2. 채널 선택 후 Webhook URL 복사
3. `.env`에 입력:
   ```
   SLACK_WEBHOOK_URL=https://hooks.slack.com/services/XXX/YYY/ZZZ
   ```

### 텔레그램 설정
1. 텔레그램에서 **@BotFather** 로 봇 생성 → 토큰 발급
2. 봇과 대화 시작 후 `@userinfobot` 으로 본인 Chat ID 확인
3. `.env`에 입력:
   ```
   TELEGRAM_BOT_TOKEN=123456:ABC-DEF...
   TELEGRAM_CHAT_ID=987654321
   ```

> 알림 전송 실패(네트워크 오류 등)는 매매 로직에 영향을 주지 않고 로그만 남깁니다.

---

## 프로젝트 구조

```
kang/
├── main.py                  # 메인 실행 진입점
├── run_backtest.py          # 전략 백테스트 실행
├── export_ohlcv.py          # 키움 일봉 → CSV (예측 연구용 데이터 수집)
├── run_prediction.py        # 수익률·변동성 예측 walk-forward 검증 (64비트)
├── prediction_gui.py/.bat   # 예측 연구 GUI (데이터 받기·분석·결과 보기)
├── requirements-research.txt # 예측 연구용 패키지 (64비트)
├── setup_wizard.py          # 설정 마법사 (.env 자동생성)
├── setup.bat                # 초기 설치 (더블클릭)
├── run.bat                  # 자동매매 실행 (자동 재시작)
├── install_autostart.bat    # 시작프로그램 등록
├── requirements.txt
├── .env.example             # 환경변수 예시
│
├── config/
│   └── settings.py          # 전역 설정 (계좌, 한도, 안전장치, 알림)
│
├── core/
│   ├── kiwoom.py            # 키움 OpenAPI+ 래퍼 (조건검색 포함)
│   ├── market_data.py       # 시세·계좌 조회 (TR 조회)
│   ├── trader.py            # 주문 실행 + 리스크 관리
│   ├── condition_trader.py  # 조건검색식 기반 실시간 매매
│   ├── safety_guard.py      # 안전장치 (손실한도/주문한도/장시간)
│   └── analyzer.py          # 개별 종목 상세 기술적 분석
│
├── strategy/
│   ├── base_strategy.py     # 전략 추상 기본 클래스
│   ├── ma_strategy.py       # 이동평균 골든/데드크로스 전략
│   └── rsi_strategy.py      # RSI 과매수/과매도 전략
│
├── backtest/
│   └── engine.py            # 백테스트 엔진 (수익률/승률/MDD)
│
├── prediction/              # 예측 연구 파이프라인 (feature/모델/walk-forward/비용 백테스트)
├── tests/
│   └── test_prediction.py   # 누수·비용 계산 검증 (python -m unittest)
│
├── gui/
│   ├── dashboard.py         # PyQt5 GUI 대시보드
│   └── prediction_window.py # 예측 연구 GUI 창
│
├── utils/
│   ├── logger.py            # 로테이팅 파일 로거
│   ├── notifier.py          # 슬랙/텔레그램 매매 알림
│   ├── report.py            # 일일 매매 리포트
│   ├── errors.py            # 키움 오류코드 한글 변환
│   ├── log_cleaner.py       # 오래된 로그 자동 정리
│   └── db.py                # SQLite 매매 기록 DB
│
├── logs/                    # 실행 로그 저장
└── data/
    └── trades.db            # 매매 기록 SQLite DB
```

---

## 주요 기능

| 기능 | 설명 |
|------|------|
| 자동 로그인 | 키움 OpenAPI+ 팝업 로그인 |
| 시세 조회 | 현재가, 일봉/분봉 OHLCV |
| 계좌 조회 | 잔고, 보유종목, 수익률 |
| 매수 주문 | 시장가 자동 매수 |
| 매도 주문 | 손절/익절/전략 신호 시 자동 매도 |
| 리스크 관리 | 최대 보유 종목수, 손절(-5%), 익절(+10%) |
| 기록 저장 | SQLite에 주문 이력 + 일일 결산 저장 |

---

## 매매 전략

### MA 골든크로스 (기본)
- **매수**: 5일 이동평균이 20일 이동평균을 상향 돌파
- **매도**: 데드크로스 또는 손절/익절 조건

### RSI 전략
- **매수**: RSI가 30 이하에서 30 이상으로 반등
- **매도**: RSI 70 이상 또는 손절/익절 조건

### 커스텀 전략 추가
`strategy/base_strategy.py`의 `BaseStrategy`를 상속 후 `should_buy()`, `should_sell()` 구현

---

## 리스크 관리 설정 (`.env`)

```
STOP_LOSS_RATE=-0.05      # 손절 기준 (-5%)
TAKE_PROFIT_RATE=0.10     # 익절 기준 (+10%)
MAX_BUY_AMOUNT=1000000    # 1회 최대 매수금액 1,000,000원
MAX_STOCK_COUNT=5         # 최대 동시 보유 종목수
```

---

## 주의사항

> **실거래 모드 전 반드시 모의투자로 충분히 테스트하세요.**
> 자동매매에 의한 손실에 대한 책임은 사용자 본인에게 있습니다.

- 키움 OpenAPI+는 **1초 5회, 1분 100회** TR 요청 제한이 있습니다
- 장 운영 시간: 09:00 ~ 15:30 (기본 매매 시간: 09:05 ~ 15:20)
- 모의투자와 실거래는 서버가 다르므로 `.env`의 `KIWOOM_SIMUL` 값을 반드시 확인하세요
