"""
수익률·변동성 예측 연구 GUI

탭 구성
  1. 데이터  — 키움 일봉 내려받기 (export_ohlcv.py 를 32비트 Python 으로 실행)
  2. 분석    — walk-forward 예측·백테스트 (run_prediction.py 를 64비트 Python 으로 실행)
  3. 결과    — 백테스트 요약, 누적수익 차트, 비용 민감도, 전체 리포트

키움 OpenAPI 는 32비트 전용이고 LightGBM·PyTorch 는 64비트에만 설치돼 있어서,
두 작업은 각각 맞는 Python 으로 별도 프로세스(QProcess)를 띄워 실행한다.
GUI 자체는 키움 모듈을 import 하지 않으므로 어느 Python 에서 띄워도 된다(PyQt5 필요).

실행: python prediction_gui.py   (또는 prediction_gui.bat)
"""
import datetime
import glob
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pandas as pd
from PyQt5.QtCore import QDate, QProcess, QProcessEnvironment, Qt, QUrl
from PyQt5.QtGui import QColor, QDesktopServices, QFont
from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDateEdit, QDoubleSpinBox, QFileDialog,
    QFormLayout, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QScrollArea, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout,
    QWidget,
)

ROOT = Path(__file__).resolve().parent.parent
SETTINGS_PATH = ROOT / "config" / "prediction_gui.json"

# config/settings.py 기본 관심종목과 같다
DEFAULT_CODES = ["005930", "000660", "035420", "051910",
                 "006400", "035720", "207940", "005490"]
BUILTIN_NAMES = {
    "005930": "삼성전자", "000660": "SK하이닉스", "035420": "NAVER", "051910": "LG화학",
    "006400": "삼성SDI", "035720": "카카오", "207940": "삼성바이오로직스",
    "005490": "POSCO홀딩스", "069500": "KODEX 200",
}
NAMES_FILE = "names.csv"   # export_ohlcv.py 가 저장 폴더에 남기는 code,name 목록
CODE_RE = re.compile(r"\d[0-9A-Z]{5}")   # 005930, 0000J0 같은 6자리 종목코드
MODELS = [("naive", "Naive (항상 보유)"), ("momentum", "모멘텀"), ("reversal", "평균회귀"),
          ("logit", "로지스틱"), ("lgbm", "LightGBM"), ("gru", "GRU")]
MODEL_DEPS = {"lgbm": "lightgbm", "gru": "torch"}

# ── 다크 테마 (gui/main_window.py 와 같은 팔레트) ──────────────────────────
C_BG, C_PANEL, C_PANEL2 = "#0d1117", "#161b22", "#1c2128"
C_BORDER, C_TEXT, C_DIM = "#30363d", "#e6edf3", "#8b949e"
C_ACCENT, C_GREEN, C_RED, C_YELLOW = "#58a6ff", "#3fb950", "#f85149", "#d29922"

QSS = f"""
QMainWindow, QWidget {{ background:{C_BG}; color:{C_TEXT}; font-size:12px; }}
QGroupBox {{ border:1px solid {C_BORDER}; border-radius:4px; margin-top:10px;
            padding-top:8px; font-weight:bold; }}
QGroupBox::title {{ subcontrol-origin:margin; left:8px; padding:0 4px; }}
QTabWidget::pane {{ border:1px solid {C_BORDER}; background:{C_PANEL}; }}
QTabBar::tab {{ background:{C_PANEL2}; color:{C_DIM}; padding:7px 16px;
               border:1px solid {C_BORDER}; border-bottom:none; }}
QTabBar::tab:selected {{ background:{C_PANEL}; color:{C_TEXT};
                        border-bottom:2px solid {C_ACCENT}; }}
QLineEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox, QComboBox, QDateEdit {{
    background:{C_PANEL2}; color:{C_TEXT}; border:1px solid {C_BORDER};
    border-radius:3px; padding:3px 6px; }}
QPushButton {{ background:{C_PANEL2}; color:{C_TEXT}; border:1px solid {C_BORDER};
              border-radius:4px; padding:6px 14px; }}
QPushButton:hover {{ border-color:{C_ACCENT}; }}
QPushButton:disabled {{ color:{C_DIM}; background:{C_PANEL}; }}
QPushButton#primary {{ background:#1f6feb; border:none; font-weight:bold; color:white; }}
QPushButton#primary:hover {{ background:#388bfd; }}
QPushButton#primary:disabled {{ background:#1c2d4a; color:{C_DIM}; }}
QTableWidget {{ background:{C_PANEL}; gridline-color:{C_BORDER};
               border:1px solid {C_BORDER}; }}
QHeaderView::section {{ background:#21262d; color:{C_DIM}; border:none;
                       border-right:1px solid {C_BORDER}; padding:4px 6px; }}
QProgressBar {{ background:{C_PANEL2}; border:1px solid {C_BORDER}; border-radius:3px;
               text-align:center; height:16px; }}
QProgressBar::chunk {{ background:{C_ACCENT}; }}
QCheckBox {{ spacing:6px; }}
QPushButton#browse {{ padding:3px 8px; }}
QSplitter::handle {{ background:{C_BG}; }}
"""


# ---------------------------------------------------------------------------
# Python 인터프리터 탐색
# ---------------------------------------------------------------------------
_PROBE = (
    "import importlib.util as u, json, struct, sys;"
    "print(json.dumps({'bits': struct.calcsize('P') * 8, 'version': sys.version.split()[0],"
    "'mods': {m: u.find_spec(m) is not None for m in "
    "('pandas', 'numpy', 'PyQt5', 'lightgbm', 'torch')}}))"
)


def probe_python(path):
    """인터프리터의 비트 수와 설치 모듈을 확인한다. 실행 불가면 None."""
    if not path or not os.path.isfile(path):
        return None
    try:
        out = subprocess.run([path, "-c", _PROBE], capture_output=True, text=True,
                             timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return json.loads(out.stdout.strip().splitlines()[-1])
    except Exception:
        return None


def candidate_pythons():
    cands = [sys.executable]
    base = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Python")
    cands += sorted(glob.glob(os.path.join(base, "Python3*", "python.exe")), reverse=True)
    for p in os.environ.get("PATH", "").split(os.pathsep):
        exe = os.path.join(p, "python.exe")
        if os.path.isfile(exe) and "WindowsApps" not in exe:
            cands.append(exe)
    seen, out = set(), []
    for c in cands:
        key = os.path.normcase(os.path.abspath(c))
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out


def find_python(bits, need=()):
    """조건에 맞는 첫 인터프리터 경로. 못 찾으면 ''."""
    for c in candidate_pythons():
        info = probe_python(c)
        if info and info["bits"] == bits and all(info["mods"].get(m) for m in need):
            return c
    return ""


# ---------------------------------------------------------------------------
# 종목명
# ---------------------------------------------------------------------------
def _abs(d):
    return Path(d) if os.path.isabs(d) else ROOT / d


def load_names(*dirs):
    """종목코드 → 종목명. 내장 목록 < config.json 관심종목 < 각 폴더의 names.csv 순으로 덮어쓴다."""
    names = dict(BUILTIN_NAMES)
    try:
        cfg = json.loads((ROOT / "config" / "config.json").read_text(encoding="utf-8"))
        for it in cfg.get("watch_list", []):
            if it.get("code") and it.get("name"):
                names[str(it["code"])] = it["name"]
    except Exception:  # noqa: BLE001 — 설정 파일이 없거나 깨져도 이름만 못 쓸 뿐
        pass
    for d in dirs:
        if not d:
            continue
        f = _abs(d) / NAMES_FILE
        if f.is_file():
            try:
                df = pd.read_csv(f, dtype=str, encoding="utf-8-sig").dropna()
                names.update(zip(df["code"], df["name"]))
            except Exception:  # noqa: BLE001
                pass
    return names


def parse_codes(text):
    """'005930 삼성전자' 같은 줄에서도 종목코드만 뽑는다 (순서 유지, 중복 제거)."""
    out = []
    for tok in re.split(r"[\s,;]+", text):
        if CODE_RE.fullmatch(tok) and tok not in out:
            out.append(tok)
    return out


def auc_score(y, s):
    """순위 기반 AUC (sklearn 없이). 한쪽 클래스만 있으면 NaN."""
    m = y.notna() & s.notna()
    y, s = y[m].astype(int), s[m]
    n1 = int(y.sum())
    n0 = len(y) - n1
    if n1 == 0 or n0 == 0:
        return float("nan")
    r = s.rank()
    return (r[y == 1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0)


# ---------------------------------------------------------------------------
# 공용 위젯
# ---------------------------------------------------------------------------
def mono_font(size=9):
    """고정폭 + 한글 대체 글꼴 (Consolas 에는 한글이 없다)"""
    f = QFont("Consolas", size)
    if hasattr(f, "setFamilies"):
        f.setFamilies(["D2Coding", "Consolas", "Malgun Gothic"])
    return f


def _num_item(text, align=Qt.AlignRight | Qt.AlignVCenter, color=None, bold=False):
    it = QTableWidgetItem(text)
    it.setTextAlignment(align)
    it.setFlags(it.flags() & ~Qt.ItemIsEditable)
    if color:
        it.setForeground(QColor(color))
    if bold:
        f = it.font()
        f.setBold(True)
        it.setFont(f)
    return it


class _SortItem(QTableWidgetItem):
    """표시는 서식 문자열, 정렬은 숫자 값으로"""

    def __lt__(self, other):
        a, b = self.data(Qt.UserRole), other.data(Qt.UserRole)
        if a is None or b is None:
            return super().__lt__(other)
        return a < b


def _sort_item(text, value, color=None):
    it = _SortItem(text)
    it.setData(Qt.UserRole, float(value))
    it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
    it.setFlags(it.flags() & ~Qt.ItemIsEditable)
    if color:
        it.setForeground(QColor(color))
    return it


def _make_table(headers):
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.verticalHeader().setVisible(False)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
    t.setEditTriggers(QTableWidget.NoEditTriggers)
    t.setSelectionBehavior(QTableWidget.SelectRows)
    return t


def _split_panels(root, left, right, left_width):
    """왼쪽 설정·오른쪽 결과 패널을 마우스로 폭을 바꿀 수 있는 splitter 로 묶는다."""
    inner, rw = QWidget(), QWidget()
    inner.setLayout(left)
    rw.setLayout(right)
    # 설정 항목이 창 높이보다 많으면 세로 스크롤
    lw = QScrollArea()
    lw.setWidget(inner)
    lw.setWidgetResizable(True)
    lw.setFrameShape(QScrollArea.NoFrame)
    lw.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    lw.setMinimumWidth(left.sizeHint().width() + lw.verticalScrollBar().sizeHint().width() + 4)
    sp = QSplitter(Qt.Horizontal)
    sp.addWidget(lw)
    sp.addWidget(rw)
    sp.setStretchFactor(0, 0)
    sp.setStretchFactor(1, 1)
    sp.setChildrenCollapsible(False)
    sp.setSizes([max(left_width, lw.minimumWidth()), 2000])
    root.setContentsMargins(6, 6, 6, 6)
    root.addWidget(sp)


class PathEdit(QWidget):
    """경로 입력 + 찾아보기 버튼"""

    def __init__(self, text="", mode="dir", filt="", parent=None):
        super().__init__(parent)
        self.mode, self.filt = mode, filt
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.edit = QLineEdit(text)
        self.edit.textChanged.connect(lambda t: self.edit.setToolTip(t))
        btn = QPushButton("찾기")
        btn.setObjectName("browse")
        btn.setToolTip("찾아보기")
        # 글자 폭 + 좌우 여백. 고정 폭을 쓰면 배율·글꼴에 따라 글자가 잘린다
        btn.setMinimumWidth(btn.fontMetrics().width("찾기") + 24)
        btn.clicked.connect(self._browse)
        lay.addWidget(self.edit)
        lay.addWidget(btn)

    def _browse(self):
        start = str(ROOT / self.text()) if self.text() and not os.path.isabs(self.text()) \
            else (self.text() or str(ROOT))
        if self.mode == "dir":
            p = QFileDialog.getExistingDirectory(self, "폴더 선택", start)
        else:
            p, _ = QFileDialog.getOpenFileName(self, "파일 선택", start, self.filt)
        if p:
            try:
                p = os.path.relpath(p, ROOT) if self.mode != "exe" else p
            except ValueError:
                pass
            self.edit.setText(p.replace("\\", "/") if self.mode != "exe" else p)

    def text(self):
        return self.edit.text().strip()

    def setText(self, t):
        self.edit.setText(t)
        self.edit.setCursorPosition(0)


class ProcessRunner(QWidget):
    """QProcess 실행 + 로그 표시. line_cb 로 출력 줄을 넘겨준다."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.proc = None
        self.line_cb = None
        self.done_cb = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setFont(mono_font())
        self.log.setMaximumBlockCount(5000)
        lay.addWidget(self.progress)
        lay.addWidget(self.log)
        self._buf = ""

    def running(self):
        return self.proc is not None and self.proc.state() != QProcess.NotRunning

    def start(self, python, args, line_cb=None, done_cb=None):
        self.line_cb, self.done_cb = line_cb, done_cb
        self.log.clear()
        self._buf = ""
        self.append(f"$ {os.path.basename(python)} {' '.join(args)}")
        self.proc = QProcess(self)
        self.proc.setWorkingDirectory(str(ROOT))
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONIOENCODING", "utf-8")
        env.insert("PYTHONUNBUFFERED", "1")
        self.proc.setProcessEnvironment(env)
        self.proc.setProcessChannelMode(QProcess.MergedChannels)
        self.proc.readyReadStandardOutput.connect(self._read)
        self.proc.finished.connect(self._finished)
        self.proc.errorOccurred.connect(self._error)
        self.progress.setRange(0, 0)   # 진행 중 표시 (값을 모를 때)
        self.proc.start(python, ["-u"] + args)

    def stop(self):
        if self.running():
            self.proc.kill()
            self.append("[중지됨]")

    def append(self, text):
        self.log.appendPlainText(text)
        sb = self.log.verticalScrollBar()
        sb.setValue(sb.maximum())

    def set_progress(self, value, total):
        self.progress.setRange(0, max(total, 1))
        self.progress.setValue(value)

    def _read(self):
        data = bytes(self.proc.readAllStandardOutput()).decode("utf-8", errors="replace")
        self._buf += data.replace("\r\n", "\n")
        *lines, self._buf = self._buf.split("\n")
        for ln in lines:
            self.append(ln)
            if self.line_cb:
                self.line_cb(ln)

    def _finished(self, code, status):
        if self._buf:
            self.append(self._buf)
            if self.line_cb:
                self.line_cb(self._buf)
            self._buf = ""
        ok = status == QProcess.NormalExit and code == 0
        self.progress.setRange(0, 1)
        self.progress.setValue(1 if ok else 0)
        self.append(f"\n[종료] 코드 {code} — {'성공' if ok else '실패'}")
        if self.done_cb:
            self.done_cb(ok)

    def _error(self, err):
        if err == QProcess.FailedToStart:
            self.append("[오류] Python 을 실행할 수 없습니다. 경로를 확인하세요.")
            self.progress.setRange(0, 1)
            if self.done_cb:
                self.done_cb(False)


# ---------------------------------------------------------------------------
# 1. 데이터 탭
# ---------------------------------------------------------------------------
class DataTab(QWidget):
    def __init__(self, win):
        super().__init__()
        self.win = win
        root = QHBoxLayout(self)

        left = QVBoxLayout()
        box = QGroupBox("내려받을 종목")
        form = QFormLayout(box)
        self.codes = QPlainTextEdit("\n".join(f"{c}  {BUILTIN_NAMES[c]}" for c in DEFAULT_CODES))
        self.codes.setPlaceholderText("한 줄에 하나씩: 005930  삼성전자\n(종목명은 생략 가능, 쉼표·공백 구분도 가능)")
        self.codes.setFont(mono_font())
        self.codes.setMinimumHeight(150)
        self.codes.setMaximumHeight(200)
        self.codes.textChanged.connect(self._update_code_count)
        cw = QWidget()
        cl = QVBoxLayout(cw)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.addWidget(self.codes)
        crow = QHBoxLayout()
        self.code_count = QLabel("")
        self.code_count.setStyleSheet(f"color:{C_DIM};")
        crow.addWidget(self.code_count, 1)
        b_names = QPushButton("종목명 붙이기")
        b_names.setToolTip("아는 종목명을 코드 옆에 채운다 (내장 목록·config.json·받아 둔 names.csv)")
        b_names.clicked.connect(self.fill_names)
        crow.addWidget(b_names)
        cl.addLayout(crow)
        form.addRow("종목", cw)
        self.market = QLineEdit("069500")
        self.market.setToolTip("시장 기준 feature 용. 비우면 받지 않는다 (069500 = KODEX 200)")
        self.market_name = QLabel("")
        self.market_name.setStyleSheet(f"color:{C_DIM};")
        self.market.textChanged.connect(self._update_market_name)
        mrow = QHBoxLayout()
        mrow.addWidget(self.market, 1)
        mrow.addWidget(self.market_name, 1)
        form.addRow("시장 기준", mrow)
        self.start = QDateEdit(QDate(2015, 1, 1))
        self.start.setCalendarPopup(True)
        self.start.setDisplayFormat("yyyy-MM-dd")
        form.addRow("시작일", self.start)
        self.out_dir = PathEdit("data/ohlcv")
        form.addRow("종목 저장 폴더", self.out_dir)
        self.market_dir = PathEdit("data/market")
        form.addRow("시장 저장 폴더", self.market_dir)
        left.addWidget(box)

        pybox = QGroupBox("키움용 32비트 Python")
        pl = QVBoxLayout(pybox)
        self.py32 = PathEdit("", mode="exe", filt="python.exe (python.exe)")
        self.py32_status = QLabel("")
        self.py32_status.setWordWrap(True)
        self.py32.edit.editingFinished.connect(self.check_python)
        pl.addWidget(self.py32)
        pl.addWidget(self.py32_status)
        left.addWidget(pybox)

        btns = QHBoxLayout()
        self.btn_run = QPushButton("키움 로그인 후 데이터 받기")
        self.btn_run.setObjectName("primary")
        self.btn_run.clicked.connect(self.run)
        self.btn_stop = QPushButton("중지")
        self.btn_stop.clicked.connect(lambda: self.runner.stop())
        self.btn_stop.setEnabled(False)
        btns.addWidget(self.btn_run, 3)
        btns.addWidget(self.btn_stop, 1)
        left.addLayout(btns)
        self.hint = QLabel("")
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet(f"color:{C_YELLOW};")
        left.addWidget(self.hint)
        left.addStretch()

        right = QVBoxLayout()
        files_box = QGroupBox("받아 둔 데이터")
        fl = QVBoxLayout(files_box)
        self.files = _make_table(["구분", "종목코드", "종목명", "일수", "시작", "끝"])
        fl.addWidget(self.files)
        rb = QHBoxLayout()
        b = QPushButton("새로고침")
        b.clicked.connect(self.refresh_files)
        rb.addStretch()
        rb.addWidget(b)
        fl.addLayout(rb)
        right.addWidget(files_box, 1)
        log_box = QGroupBox("진행 로그")
        ll = QVBoxLayout(log_box)
        self.runner = ProcessRunner()
        ll.addWidget(self.runner)
        right.addWidget(log_box, 1)

        _split_panels(root, left, right, 440)
        self._update_code_count()
        self._update_market_name()

    def names(self):
        return load_names(self.out_dir.text(), self.market_dir.text())

    def code_list(self):
        return parse_codes(self.codes.toPlainText())

    def _update_code_count(self):
        self.code_count.setText(f"{len(self.code_list())}개 종목")

    def _update_market_name(self):
        self.market_name.setText(self.names().get(self.market.text().strip(), ""))

    def fill_names(self):
        names = self.names()
        lines = [f"{c}  {names[c]}" if c in names else c for c in self.code_list()]
        self.codes.setPlainText("\n".join(lines))

    def check_python(self):
        info = probe_python(self.py32.text())
        if not info:
            self.py32_status.setText("실행할 수 없는 경로입니다.")
            self.py32_status.setStyleSheet(f"color:{C_RED};")
            return False
        ok = info["bits"] == 32 and info["mods"]["PyQt5"] and info["mods"]["pandas"]
        msg = f"Python {info['version']} · {info['bits']}비트 · PyQt5 {'O' if info['mods']['PyQt5'] else 'X'}"
        if info["bits"] != 32:
            msg += " — 키움 OpenAPI 는 32비트 Python 이 필요합니다"
        self.py32_status.setText(msg)
        self.py32_status.setStyleSheet(f"color:{C_GREEN if ok else C_RED};")
        return ok

    def run(self):
        codes = self.code_list()
        mcode = self.market.text().strip()
        if not codes and not mcode:
            QMessageBox.warning(self, "확인", "종목코드를 하나 이상 입력하세요.")
            return
        if not self.check_python():
            QMessageBox.warning(self, "확인", "키움용 32비트 Python 경로를 확인하세요.")
            return
        args = ["export_ohlcv.py", *codes, "--start", self.start.date().toString("yyyyMMdd"),
                "--out", self.out_dir.text()]
        if mcode:
            args += ["--market", mcode, "--market-out", self.market_dir.text()]
        self.total = len(codes) + (1 if mcode else 0)
        self.hint.setText("키움 로그인 창이 뜨면 직접 로그인하세요. "
                          "(비밀번호·인증서는 프로그램이 입력하지 않습니다)")
        self.hint.setStyleSheet(f"color:{C_YELLOW};")
        self.btn_run.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.win.save_settings()
        self.runner.start(self.py32.text(), args, self._on_line, self._on_done)

    def _on_line(self, ln):
        m = re.match(r"\[(\d+)/(\d+)\]", ln)
        if m:
            self.runner.set_progress(int(m.group(1)), int(m.group(2)))
        if "로그인 성공" in ln:
            self.hint.setText("로그인 성공 — 데이터를 받는 중입니다.")
            self.hint.setStyleSheet(f"color:{C_GREEN};")
        if "errCode=-100" in ln:
            self.hint.setText(
                "로그인 실패 (errCode=-100, 사용자 정보 교환 실패).\n"
                "· 로그인 창을 닫았거나 입력 시간이 지났는지\n"
                "· 버전 업데이트가 중간에 멈췄는지 (영웅문/키움 로그인 프로그램으로 한 번 로그인)\n"
                "· 비밀번호·인증서·모의투자 체크가 맞는지 확인 후 다시 시도하세요.")
            self.hint.setStyleSheet(f"color:{C_RED};")

    def _on_done(self, ok):
        self.btn_run.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.refresh_files()
        if ok:
            self.hint.setText("데이터 받기 완료 — [분석] 탭에서 실행하세요.")
            self.hint.setStyleSheet(f"color:{C_GREEN};")
            self.win.analysis_tab.sync_from_data_tab()

    def refresh_files(self):
        rows = []
        names = self.names()
        for kind, d in (("종목", self.out_dir.text()), ("시장", self.market_dir.text())):
            for f in sorted(glob.glob(str(_abs(d) / "*.csv"))):
                if Path(f).name == NAMES_FILE:
                    continue
                try:
                    df = pd.read_csv(f, usecols=["date"], dtype=str)
                    rows.append((kind, Path(f).stem, len(df), df["date"].min(), df["date"].max()))
                except Exception as e:  # noqa: BLE001
                    rows.append((kind, Path(f).stem, 0, "읽기 실패", str(e)[:30]))
        self.files.setRowCount(len(rows))
        for i, (k, c, n, s, e) in enumerate(rows):
            self.files.setItem(i, 0, _num_item(k, Qt.AlignCenter))
            self.files.setItem(i, 1, _num_item(c, Qt.AlignCenter))
            self.files.setItem(i, 2, _num_item(names.get(c, "-"), Qt.AlignLeft | Qt.AlignVCenter))
            self.files.setItem(i, 3, _num_item(f"{n:,}"))
            self.files.setItem(i, 4, _num_item(str(s), Qt.AlignCenter))
            self.files.setItem(i, 5, _num_item(str(e), Qt.AlignCenter))
        self._update_market_name()


# ---------------------------------------------------------------------------
# 2. 분석 탭
# ---------------------------------------------------------------------------
class AnalysisTab(QWidget):
    def __init__(self, win):
        super().__init__()
        self.win = win
        self.py_info = None
        root = QHBoxLayout(self)
        left = QVBoxLayout()

        dbox = QGroupBox("입력 데이터")
        df_ = QFormLayout(dbox)
        self.data_dir = PathEdit("data/ohlcv")
        df_.addRow("종목 CSV 폴더", self.data_dir)
        self.market_csv = PathEdit("data/market/069500.csv", mode="file", filt="CSV (*.csv)")
        df_.addRow("시장 기준 CSV", self.market_csv)
        self.events_csv = PathEdit("", mode="file", filt="CSV (*.csv)")
        self.events_csv.edit.setPlaceholderText("없으면 비워 두기")
        self.events_csv.setToolTip("선택 사항. 뉴스·공시 점수 CSV (열: code, published_at, 점수…)\n"
                                   "15:30 이후 발표분은 다음 거래일 feature 로 넣는다")
        df_.addRow("뉴스·공시 (선택)", self.events_csv)
        self.universe_csv = PathEdit("", mode="file", filt="CSV (*.csv)")
        self.universe_csv.edit.setPlaceholderText("없으면 생존편향 경고")
        self.universe_csv.setToolTip("선택 사항. 날짜별 투자 가능 종목 (point-in-time)\n"
                                     "열: code, listed_from, listed_to, universe_start, universe_end\n"
                                     "구간 밖 날짜에는 사지 않고, 보유 중이면 판다")
        df_.addRow("유니버스 (선택)", self.universe_csv)
        self.susp_csv = PathEdit("", mode="file", filt="CSV (*.csv)")
        self.susp_csv.edit.setPlaceholderText("거래량 0 인 날은 자동 판정")
        self.susp_csv.setToolTip("선택 사항. 거래정지 구간 (열: code, suspended_from, suspended_to)\n"
                                 "정지일에는 사고팔 수 없다")
        df_.addRow("거래정지 (선택)", self.susp_csv)
        self.sectors_csv = PathEdit("", mode="file", filt="CSV (*.csv)")
        self.sectors_csv.edit.setPlaceholderText("업종 상한·업종 상대강도에 사용")
        self.sectors_csv.setToolTip("선택 사항. 업종 분류 (열: code, sector)\n"
                                    "업종 상대강도 feature 와 업종별 비중 상한에 쓴다")
        df_.addRow("업종 (선택)", self.sectors_csv)
        left.addWidget(dbox)

        vbox = QGroupBox("검증 기간 (walk-forward)")
        vg = QGridLayout(vbox)
        this_year = datetime.date.today().year
        self.test_from = QSpinBox()
        self.test_from.setRange(2005, 2100)
        self.test_from.setValue(2022)
        self.test_to = QSpinBox()
        self.test_to.setRange(2005, 2100)
        self.test_to.setValue(this_year)
        self.mode = QComboBox()
        self.mode.addItems(["expanding", "rolling"])
        self.train_window = QSpinBox()
        self.train_window.setRange(2, 20)
        self.train_window.setValue(6)
        self.first_train = QSpinBox()
        self.first_train.setRange(0, 2100)
        self.first_train.setSpecialValueText("자동 (데이터 시작)")
        vg.addWidget(QLabel("테스트 연도"), 0, 0)
        yr = QHBoxLayout()
        yr.addWidget(self.test_from)
        yr.addWidget(QLabel("~"))
        yr.addWidget(self.test_to)
        vg.addLayout(yr, 0, 1)
        vg.addWidget(QLabel("학습 방식"), 1, 0)
        vg.addWidget(self.mode, 1, 1)
        vg.addWidget(QLabel("rolling 학습 연수"), 2, 0)
        vg.addWidget(self.train_window, 2, 1)
        vg.addWidget(QLabel("첫 학습 연도"), 3, 0)
        vg.addWidget(self.first_train, 3, 1)
        self.holdout = QSpinBox()
        self.holdout.setRange(2005, 2100)
        self.holdout.setValue(this_year)
        self.holdout.setToolTip("[실험 비교] 에서 끝까지 남겨 둘 연도.\n"
                                "실험은 이 연도 앞의 테스트 연도로만 비교하고, 이 연도 데이터는 읽지 않는다")
        vg.addWidget(QLabel("holdout 연도 (실험용)"), 4, 0)
        vg.addWidget(self.holdout, 4, 1)
        self.split_hint = QLabel("")
        self.split_hint.setStyleSheet(f"color:{C_DIM};")
        self.split_hint.setWordWrap(True)
        vg.addWidget(self.split_hint, 5, 0, 1, 2)
        for w in (self.test_from, self.test_to, self.train_window, self.first_train):
            w.valueChanged.connect(self._update_split_hint)
        self.mode.currentIndexChanged.connect(self._update_split_hint)
        left.addWidget(vbox)

        mbox = QGroupBox("모델")
        ml = QGridLayout(mbox)
        self.model_checks = {}
        for i, (key, label) in enumerate(MODELS):
            cb = QCheckBox(label)
            cb.setChecked(True)
            self.model_checks[key] = cb
            ml.addWidget(cb, i // 2, i % 2)
        self.seeds = QSpinBox()
        self.seeds.setRange(1, 5)
        self.seeds.setValue(3)
        self.seeds.setToolTip("LightGBM·GRU 를 seed 별로 학습해 평균하고 편차를 보고한다")
        srow = QHBoxLayout()
        srow.addWidget(QLabel("seed 수"))
        srow.addWidget(self.seeds)
        srow.addStretch()
        ml.addLayout(srow, 3, 0, 1, 2)
        left.addWidget(mbox)

        cbox = QGroupBox("거래비용·포지션")
        cf = QFormLayout(cbox)
        self.fee = self._pct_spin(0.015, 0.001)
        self.tax = self._pct_spin(0.18, 0.01)
        self.slip = self._pct_spin(0.05, 0.01)
        cf.addRow("수수료 (매수·매도 각각, %)", self.fee)
        cf.addRow("거래세 (매도, %)", self.tax)
        cf.addRow("슬리피지 (각각, %)", self.slip)
        self.sizing = QComboBox()
        self.sizing.addItem("변동성 기준", "vol")
        self.sizing.addItem("동일 비중", "equal")
        cf.addRow("비중 방식", self.sizing)
        self.max_weight = self._pct_spin(30, 5, maximum=100)
        cf.addRow("종목당 최대 비중 (%)", self.max_weight)
        left.addWidget(cbox)

        xbox = QGroupBox("체결·유동성")
        xf = QFormLayout(xbox)
        self.execution = QComboBox()
        self.execution.addItem("다음날 시가 체결 (권장)", "open")
        self.execution.addItem("당일 종가 체결 (비교용)", "close")
        self.execution.setToolTip("t일 종가까지의 정보로 신호를 만들고 언제 체결하는지.\n"
                                  "당일 종가 체결은 같은 봉 정보로 같은 봉에 사는 가정이라 실제로는 불가능하다")
        xf.addRow("체결 시점", self.execution)
        self.capital = QDoubleSpinBox()
        self.capital.setRange(0.1, 10000)
        self.capital.setDecimals(1)
        self.capital.setValue(1.0)
        self.capital.setSuffix(" 억원")
        self.capital.setToolTip("주문 비율 상한과 시장충격 비용 계산에 쓴다")
        xf.addRow("운용 자산", self.capital)
        self.participation = self._pct_spin(5, 1, maximum=100)
        self.participation.setToolTip("종목별 주문금액이 20일 평균 거래대금의 이 비율을 넘지 않게 한다")
        xf.addRow("거래대금 대비 주문 상한 (%)", self.participation)
        self.impact = QDoubleSpinBox()
        self.impact.setRange(0, 5)
        self.impact.setSingleStep(0.1)
        self.impact.setValue(0.5)
        self.impact.setToolTip("시장충격 = 계수 × 변동성 × √(주문금액 / 평균 거래대금). 0 이면 끔")
        xf.addRow("시장충격 계수", self.impact)
        self.max_positions = QSpinBox()
        self.max_positions.setRange(0, 500)
        self.max_positions.setSpecialValueText("제한 없음")
        xf.addRow("최대 보유 종목 수", self.max_positions)
        left.addWidget(xbox)

        tbox = QGroupBox("예측 기간·거래 빈도")
        tf = QFormLayout(tbox)
        self.horizon = QSpinBox()
        self.horizon.setRange(1, 20)
        self.horizon.setValue(5)
        self.horizon.setSuffix(" 일")
        self.horizon.setToolTip("다음 N 거래일 보유 수익의 상승 여부를 예측한다.\n"
                                "길게 잡을수록 하루짜리 잡음이 줄고 신호가 천천히 바뀌어 거래가 줄어든다")
        tf.addRow("예측 기간", self.horizon)
        self.rebalance = QLineEdit("1 5 10")
        self.rebalance.setToolTip("리밸런싱 주기 후보(거래일, 공백 구분).\n"
                                  "fold 마다 검증 연도 성과로 하나를 고른다 (test 는 보지 않음)")
        tf.addRow("리밸런싱 주기 후보 (일)", self.rebalance)
        self.band = self._pct_spin(2, 0.5, maximum=20)
        self.band.setDecimals(1)
        self.band.setToolTip("리밸런싱 날에도 목표 비중과 현재 비중 차이가 이 값(%p)보다 작으면 거래하지 않는다.\n"
                             "신규 매수와 전량 매도는 그대로 한다")
        tf.addRow("무거래 구간 (%p)", self.band)
        self.label_margin = self._pct_spin(0, 0.1, maximum=5)
        self.label_margin.setDecimals(2)
        self.label_margin.setToolTip("상승 라벨 기준 = 왕복 거래비용 + 이 값(%).\n"
                                     "비용을 겨우 넘는 상승은 실거래에서 남지 않으므로 여유를 둔다 (예: 0.5)")
        tf.addRow("라벨 안전 마진 (%)", self.label_margin)
        left.addWidget(tbox)

        rbox = QGroupBox("매수·보유 규칙·위험 한도")
        rf = QFormLayout(rbox)
        self.min_hold = QSpinBox()
        self.min_hold.setRange(0, 60)
        self.min_hold.setSuffix(" 일")
        self.min_hold.setSpecialValueText("없음")
        self.min_hold.setToolTip("산 뒤 이 거래일 수가 지나기 전에는 팔지 않는다 (유니버스 이탈은 예외)")
        rf.addRow("최소 보유기간", self.min_hold)
        self.hold_gap_q = QDoubleSpinBox()
        self.hold_gap_q.setRange(0, 0.4)
        self.hold_gap_q.setSingleStep(0.05)
        self.hold_gap_q.setDecimals(2)
        self.hold_gap_q.setSpecialValueText("없음 (매수 = 매도 기준)")
        self.hold_gap_q.setToolTip("보유 중인 종목은 매수 기준 분위수보다 이만큼 낮은 점수까지 계속 보유한다.\n"
                                   "예: 매수 기준 상위 30%(분위수 0.7), 0.1 이면 상위 40%까지 유지")
        rf.addRow("매도 기준 완화 (분위수)", self.hold_gap_q)
        self.top_frac = self._pct_spin(0, 5, maximum=100)
        self.top_frac.setDecimals(0)
        self.top_frac.setSpecialValueText("끔 (점수 임계값 방식)")
        self.top_frac.setToolTip("점수 절대값 대신 그날 종목 간 순위로 고른다. 예: 20 = 상위 20% 종목 매수")
        rf.addRow("순위 선택 상위 (%)", self.top_frac)
        self.hold_gap = self._pct_spin(10, 5, maximum=50)
        self.hold_gap.setDecimals(0)
        self.hold_gap.setToolTip("순위 선택에서 보유 중인 종목은 상위 (선택 비율 + 이 값)% 안이면 유지한다")
        rf.addRow("순위 보유 유지 여유 (%p)", self.hold_gap)
        self.regime = QCheckBox("시장 국면 필터")
        self.regime.setToolTip("시장 지수가 20일 이동평균 아래면 총 비중을 줄이고,\n"
                               "시장 변동성이 평소(직전 1년 중앙값)의 1.5배를 넘으면 신규 매수를 하지 않는다.\n"
                               "시장 기준 CSV 가 없으면 종목 동일가중 지수로 판단한다")
        self.regime_scale = self._pct_spin(50, 10, maximum=100)
        self.regime_scale.setDecimals(0)
        self.regime_scale.setToolTip("시장이 20일선 아래일 때 총 비중 상한 (%)")
        rrow = QHBoxLayout()
        rrow.addWidget(self.regime)
        rrow.addWidget(QLabel("20일선 아래 비중"))
        rrow.addWidget(self.regime_scale)
        rrow.addWidget(QLabel("%"))
        rf.addRow(rrow)
        self.max_gross = self._pct_spin(100, 5, maximum=100)
        self.max_gross.setDecimals(0)
        self.max_gross.setToolTip("총 투자 비중 상한. 80 이면 현금을 20% 이상 남긴다")
        rf.addRow("총 비중 상한 (%)", self.max_gross)
        self.max_sector = self._pct_spin(0, 5, maximum=100)
        self.max_sector.setDecimals(0)
        self.max_sector.setSpecialValueText("제한 없음")
        self.max_sector.setToolTip("업종별 총 비중 상한. 업종 CSV 가 있어야 쓴다 (데모에서는 무시)")
        rf.addRow("업종 상한 (%)", self.max_sector)
        left.addWidget(rbox)
        left.addStretch()

        right = QVBoxLayout()
        pybox = QGroupBox("분석용 Python (64비트 권장)")
        pl = QVBoxLayout(pybox)
        self.py64 = PathEdit("", mode="exe", filt="python.exe (python.exe)")
        self.py64.edit.editingFinished.connect(self.check_python)
        self.py64_status = QLabel("")
        self.py64_status.setWordWrap(True)
        pl.addWidget(self.py64)
        pl.addWidget(self.py64_status)
        right.addWidget(pybox)

        obox = QHBoxLayout()
        obox.addWidget(QLabel("결과 폴더"))
        self.out_dir = PathEdit("data/prediction")
        obox.addWidget(self.out_dir, 1)
        right.addLayout(obox)

        btns = QHBoxLayout()
        self.btn_run = QPushButton("분석 실행")
        self.btn_run.setObjectName("primary")
        self.btn_run.clicked.connect(lambda: self.run(demo=False))
        self.btn_demo = QPushButton("합성 데이터로 실행 (데모)")
        self.btn_demo.clicked.connect(lambda: self.run(demo=True))
        self.btn_stop = QPushButton("중지")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(lambda: self.runner.stop())
        btns.addWidget(self.btn_run, 2)
        btns.addWidget(self.btn_demo, 2)
        btns.addWidget(self.btn_stop, 1)
        right.addLayout(btns)
        ebtns = QHBoxLayout()
        self.btn_exp = QPushButton("실험 비교 (기준 + A~H)")
        self.btn_exp.setToolTip("지금 설정을 기준으로 규칙을 하나씩 바꿔 비교한다 (run_experiments.py).\n"
                                "A 주간 리밸런싱, B 최소 보유 5일, C 매도 기준 완화, D 라벨 마진 0.5%,\n"
                                "E 순위 상위 20%, F 시장 국면 필터, G 위험 한도, H 모두 결합.\n"
                                "holdout 연도는 쓰지 않는다. 결과: <결과 폴더>/experiments")
        self.btn_exp.clicked.connect(lambda: self.run(demo=self.exp_demo.isChecked(), experiments=True))
        self.exp_demo = QCheckBox("합성 데이터로")
        ebtns.addWidget(self.btn_exp, 3)
        ebtns.addWidget(self.exp_demo, 1)
        right.addLayout(ebtns)
        log_box = QGroupBox("진행 로그")
        ll = QVBoxLayout(log_box)
        self.runner = ProcessRunner()
        ll.addWidget(self.runner)
        right.addWidget(log_box, 1)

        _split_panels(root, left, right, 460)
        self._update_split_hint()

    @staticmethod
    def _pct_spin(value, step, maximum=5.0):
        s = QDoubleSpinBox()
        s.setDecimals(3)
        s.setRange(0, maximum)
        s.setSingleStep(step)
        s.setValue(value)
        return s

    def _update_split_hint(self):
        a, b = self.test_from.value(), self.test_to.value()
        if a > b:
            self.split_hint.setText("테스트 시작 연도가 끝 연도보다 큽니다.")
            return
        ft = self.first_train.value() or None
        lines = []
        for ty in (a, b) if b - a >= 1 else (a,):
            if self.mode.currentText() == "rolling":
                s = ty - 1 - self.train_window.value()
                s = max(s, ft) if ft else s
            else:
                s = ft or "시작"
            lines.append(f"Train {s}~{ty - 2} | Val {ty - 1} | Test {ty}")
        sep = "\n…\n" if b - a > 1 else "\n"
        self.split_hint.setText(sep.join(lines) + f"\n(총 {b - a + 1}개 구간)")

    def sync_from_data_tab(self):
        dt = self.win.data_tab
        self.data_dir.setText(dt.out_dir.text())
        m = dt.market.text().strip()
        if m:
            self.market_csv.setText(f"{dt.market_dir.text()}/{m}.csv")

    def check_python(self):
        self.py_info = probe_python(self.py64.text())
        info = self.py_info
        if not info:
            self.py64_status.setText("실행할 수 없는 경로입니다.")
            self.py64_status.setStyleSheet(f"color:{C_RED};")
            return False
        m = info["mods"]
        ok = m["pandas"] and m["numpy"]
        mark = lambda k: "O" if m.get(k) else "X"  # noqa: E731
        msg = (f"Python {info['version']} · {info['bits']}비트 · "
               f"LightGBM {mark('lightgbm')} · PyTorch {mark('torch')}")
        missing = [label for key, label in MODELS
                   if key in MODEL_DEPS and not m.get(MODEL_DEPS[key])]
        if missing:
            msg += f"\n미설치 모델은 건너뜀: {', '.join(missing)}"
        if not ok:
            msg += "\npandas/numpy 가 없어 분석할 수 없습니다."
        self.py64_status.setText(msg)
        self.py64_status.setStyleSheet(f"color:{C_GREEN if ok and not missing else (C_YELLOW if ok else C_RED)};")
        return ok

    def rebalance_days(self):
        days = sorted({int(x) for x in re.findall(r"\d+", self.rebalance.text()) if int(x) >= 1})
        return [str(d) for d in days] or ["1"]

    def _common_args(self):
        models = [k for k, cb in self.model_checks.items() if cb.isChecked()]
        args = ["--models", *models,
                "--seeds", *[str(i) for i in range(self.seeds.value())],
                "--fee", f"{self.fee.value() / 100:.6f}",
                "--tax", f"{self.tax.value() / 100:.6f}",
                "--slippage", f"{self.slip.value() / 100:.6f}",
                "--sizing", self.sizing.currentData(),
                "--max-weight", f"{self.max_weight.value() / 100:.4f}",
                "--execution", self.execution.currentData(),
                "--capital", f"{self.capital.value() * 1e8:.0f}",
                "--max-participation", f"{self.participation.value() / 100:.4f}",
                "--impact", f"{self.impact.value():.3f}",
                "--max-positions", str(self.max_positions.value()),
                "--horizon", str(self.horizon.value()),
                "--rebalance", *self.rebalance_days(),
                "--no-trade-band", f"{self.band.value() / 100:.4f}",
                "--label-margin", f"{self.label_margin.value() / 100:.5f}",
                "--min-hold", str(self.min_hold.value()),
                "--hold-gap-q", f"{self.hold_gap_q.value():.3f}",
                "--top-frac", f"{self.top_frac.value() / 100:.4f}",
                "--hold-gap", f"{self.hold_gap.value() / 100:.4f}",
                "--regime-scale", f"{self.regime_scale.value() / 100:.4f}",
                "--max-gross", f"{self.max_gross.value() / 100:.4f}",
                "--max-sector-weight", f"{self.max_sector.value() / 100:.4f}"]
        if self.regime.isChecked():
            args.append("--regime-filter")
        return models, args

    def exp_dir(self):
        return str(Path(self.out_dir.text()) / "experiments")

    def run(self, demo=False, experiments=False):
        if not self.check_python():
            QMessageBox.warning(self, "확인", "분석용 Python 경로를 확인하세요.")
            return
        models, common = self._common_args()
        if not models:
            QMessageBox.warning(self, "확인", "모델을 하나 이상 선택하세요.")
            return
        a, b = self.test_from.value(), self.test_to.value()
        if a > b:
            QMessageBox.warning(self, "확인", "테스트 연도 범위를 확인하세요.")
            return
        script = "run_experiments.py" if experiments else "run_prediction.py"
        out = self.exp_dir() if experiments else self.out_dir.text()
        common = [*common, "--out", out]
        self.experiments = experiments
        if demo:
            args = [script, "--demo", *common]
            self.n_folds = 3
        else:
            d = self.data_dir.text()
            if not [f for f in glob.glob(str(_abs(d) / "*.csv")) if Path(f).name != NAMES_FILE]:
                QMessageBox.warning(self, "확인", f"{d} 에 CSV 가 없습니다. [데이터] 탭에서 먼저 받으세요.")
                return
            years = [str(y) for y in range(a, b + 1)]
            args = [script, "--data-dir", d, "--test-years", *years,
                    "--mode", self.mode.currentText(),
                    "--train-window", str(self.train_window.value())]
            mk = self.market_csv.text()
            if mk:
                if not (ROOT / mk).is_file() and not os.path.isfile(mk):
                    QMessageBox.warning(self, "확인", f"시장 기준 CSV 가 없습니다: {mk}\n비우면 시장 feature 없이 실행합니다.")
                    return
                args += ["--market", mk]
            ev = self.events_csv.text()
            if ev:
                args += ["--events", ev]
            for flag, w in (("--universe", self.universe_csv), ("--suspensions", self.susp_csv),
                            ("--sectors", self.sectors_csv)):
                if w.text():
                    args += [flag, w.text()]
            if experiments:
                if self.holdout.value() <= a:
                    QMessageBox.warning(self, "확인", "holdout 연도가 테스트 시작 연도보다 뒤여야 합니다.")
                    return
                args += ["--holdout-year", str(self.holdout.value())]
            if self.first_train.value():
                args += ["--first-train-year", str(self.first_train.value())]
            args += common
            self.n_folds = len(years)
        self.fold_i = 0
        for b in (self.btn_run, self.btn_demo, self.btn_exp):
            b.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.win.save_settings()
        self.runner.start(self.py64.text(), args, self._on_line, self._on_done)

    def _on_line(self, ln):
        if getattr(self, "experiments", False):
            if ln.startswith("━━━ 실험"):
                self.fold_i += 1
                self.runner.set_progress(self.fold_i - 1, 9)
            return
        if re.match(r"\[test\d{4}\]", ln):
            self.fold_i += 1
            self.runner.set_progress(self.fold_i - 1, self.n_folds + 1)
        elif ln.startswith("═══ 1."):
            self.runner.set_progress(self.n_folds, self.n_folds + 1)

    def _on_done(self, ok):
        for b in (self.btn_run, self.btn_demo, self.btn_exp):
            b.setEnabled(True)
        self.btn_stop.setEnabled(False)
        if ok:
            self.win.results_tab.out_dir.setText(self.out_dir.text())
            self.win.results_tab.load()
            if getattr(self, "experiments", False):
                self.win.results_tab.sub.setCurrentWidget(self.win.results_tab.exp_w)
            self.win.tabs.setCurrentWidget(self.win.results_tab)


# ---------------------------------------------------------------------------
# 3. 결과 탭
# ---------------------------------------------------------------------------
PCT_COLS = {"cagr", "mdd", "ann_vol", "exposure", "hit_ratio", "excess_cagr", "total_return"}
BT_COLS = [("cagr", "CAGR"), ("sharpe", "Sharpe"), ("mdd", "MDD"), ("calmar", "Calmar"),
           ("max_dd_days", "최장 손실(일)"), ("exposure", "평균 투자비중"), ("hit_ratio", "승률"),
           ("payoff", "손익비"), ("turnover_ann", "연 회전율"),
           ("breakeven_cost_bps", "손익분기 비용(bps)"), ("excess_cagr", "초과 CAGR")]
ROW_LABELS = {"selected": "선택 전략", "cash": "현금", "equal_weight": "동일가중 보유",
              "market": "시장 ETF 보유", "equal_weight_matched": "동일가중 (같은 비중)",
              "market_matched": "시장 ETF (같은 비중)"}
BASE_ROWS = ("cash", "equal_weight", "market", "equal_weight_matched", "market_matched")
EXP_COLS = [("exp", "실험"), ("change", "바꾼 것"), ("cagr", "CAGR"), ("gross_cagr", "비용 전 CAGR"),
            ("sharpe", "Sharpe"), ("mdd", "MDD"), ("turnover_ann", "연 회전율"),
            ("exposure", "평균 비중"), ("matched_cagr", "같은 비중 기준선 CAGR"),
            ("top2_share", "상위 2종목 기여"), ("dsr", "DSR"), ("pbo", "PBO"),
            ("years_positive", "양수 연도"), ("goals_met", "1단계 목표")]


def _fmt(col, v):
    if pd.isna(v):
        return "-"
    if col in PCT_COLS:
        return f"{v:+.2%}" if col in ("cagr", "excess_cagr", "total_return") else f"{v:.2%}"
    if col in ("turnover_ann", "breakeven_cost_bps"):
        return f"{v:,.1f}"
    if col == "max_dd_days":
        return f"{v:,.0f}"
    return f"{v:.3f}"


class ResultsTab(QWidget):
    def __init__(self, win):
        super().__init__()
        self.win = win
        root = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(QLabel("결과 폴더"))
        self.out_dir = PathEdit("data/prediction")
        top.addWidget(self.out_dir, 1)
        b = QPushButton("불러오기")
        b.clicked.connect(self.load)
        b2 = QPushButton("폴더 열기")
        b2.clicked.connect(lambda: QDesktopServices.openUrl(
            QUrl.fromLocalFile(str(ROOT / self.out_dir.text()))))
        top.addWidget(b)
        top.addWidget(b2)
        root.addLayout(top)
        self.summary = QLabel("분석을 실행하거나 결과 폴더를 불러오세요.")
        self.summary.setWordWrap(True)
        self.summary.setStyleSheet(f"color:{C_DIM}; padding:4px;")
        root.addWidget(self.summary)

        self.sub = QTabWidget()
        root.addWidget(self.sub, 1)

        # 요약
        w = QWidget()
        v = QVBoxLayout(w)
        v.addWidget(QLabel("비용 차감 백테스트 (test 구간 연결) — 굵은 '선택 전략'(fold 마다 val 로 고른 모델)만 "
                           "검증된 성과, 모델별 행은 참고용 (test 로 고르면 과최적화)"))
        self.bt_table = _make_table(["모델"] + [h for _, h in BT_COLS])
        v.addWidget(self.bt_table, 1)
        split = QSplitter(Qt.Horizontal)
        pw = QWidget()
        pv = QVBoxLayout(pw)
        pv.setContentsMargins(0, 0, 0, 0)
        pv.addWidget(QLabel("상승확률 예측 (fold 평균)"))
        self.pred_table = _make_table(["모델", "AUC", "정확도", "Brier", "Rank IC", "IC t"])
        pv.addWidget(self.pred_table)
        vw = QWidget()
        vv = QVBoxLayout(vw)
        vv.setContentsMargins(0, 0, 0, 0)
        vv.addWidget(QLabel("5일 변동성 예측 (fold 평균)"))
        self.vol_table = _make_table(["모델", "RMSE", "QLIKE", "90% 구간 coverage"])
        vv.addWidget(self.vol_table)
        split.addWidget(pw)
        split.addWidget(vw)
        v.addWidget(split, 1)
        self.sub.addTab(w, "요약")

        # 누적수익 차트
        self.chart_w = QWidget()
        self.chart_l = QVBoxLayout(self.chart_w)
        self.canvas = None
        self.sub.addTab(self.chart_w, "누적수익")

        # 승격 기준
        w4 = QWidget()
        v4 = QVBoxLayout(w4)
        lab4 = QLabel("실거래 승격 기준. 미통과가 하나라도 있으면 paper trading 으로 넘어가지 않는다. "
                      "'확인 필요'는 자동 판정할 수 없는 항목이다.")
        lab4.setWordWrap(True)
        lab4.setStyleSheet(f"color:{C_DIM};")
        v4.addWidget(lab4)
        self.promo_table = _make_table(["결과", "항목", "값", "기준"])
        hh = self.promo_table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        v4.addWidget(self.promo_table, 3)
        split2 = QSplitter(Qt.Horizontal)
        sw = QWidget()
        sv = QVBoxLayout(sw)
        sv.setContentsMargins(0, 0, 0, 0)
        sv.addWidget(QLabel("fold 별 모델 선택 (validation 기준)"))
        self.sel_table = _make_table(["test 연도", "선택 모델", "리밸런싱", "val Sharpe"])
        sv.addWidget(self.sel_table)
        yw = QWidget()
        yv = QVBoxLayout(yw)
        yv.setContentsMargins(0, 0, 0, 0)
        yv.addWidget(QLabel("연도별 수익률"))
        self.year_table = _make_table(["전략"])
        yv.addWidget(self.year_table)
        rw_ = QWidget()
        rv = QVBoxLayout(rw_)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.addWidget(QLabel("시장국면별 연환산 수익 (직전 60일 시장 ±5%)"))
        self.regime_table = _make_table(["전략", "상승장", "횡보장", "하락장"])
        rv.addWidget(self.regime_table)
        for x in (sw, yw, rw_):
            split2.addWidget(x)
        v4.addWidget(split2, 2)
        self.sub.addTab(w4, "승격 기준")

        # 종목별
        w3 = QWidget()
        v3 = QVBoxLayout(w3)
        lab = QLabel("test 구간 종목별 결과. 보유 수익 = 기간 내내 들고 있었을 때 수익(비용 제외), "
                     "상승 라벨 비율 = 예측 기간 수익이 왕복 비용을 넘은 날의 비율, "
                     "AUC = 그 종목에서 상승 여부를 맞힌 정도 (0.5 = 동전 던지기)")
        lab.setWordWrap(True)
        lab.setStyleSheet(f"color:{C_DIM};")
        v3.addWidget(lab)
        self.stock_table = _make_table(["종목코드", "종목명"])
        self.stock_table.setSortingEnabled(True)
        v3.addWidget(self.stock_table, 1)
        self.sub.addTab(w3, "종목별")

        # 비용 민감도
        w2 = QWidget()
        v2 = QVBoxLayout(w2)
        self.cost_label = QLabel("")
        v2.addWidget(self.cost_label)
        self.cost_table = _make_table(["비용 배수", "CAGR", "Sharpe", "MDD"])
        v2.addWidget(self.cost_table)
        self.sub.addTab(w2, "비용 민감도")

        # 실험 비교
        self.exp_w = QWidget()
        ve = QVBoxLayout(self.exp_w)
        labe = QLabel("규칙을 하나씩 바꾼 실험 (holdout 연도 제외, 비용 차감). 1단계 목표 = 연 회전율 ≤ 5배, "
                      "비용 후 CAGR > 0, 같은 평균 비중의 동일가중·시장 보유보다 CAGR 높음, 상위 2종목 기여 < 60%. "
                      "Sharpe 는 비중을 줄여도 같으므로 평균 비중이 낮은 실험은 CAGR·MDD 를 같은 비중 기준선과 비교한다. "
                      "결과 폴더/experiments 에서 읽는다.")
        labe.setWordWrap(True)
        labe.setStyleSheet(f"color:{C_DIM};")
        ve.addWidget(labe)
        self.exp_table = _make_table([h for _, h in EXP_COLS])
        ve.addWidget(self.exp_table, 3)
        self.holdout_label = QLabel("holdout: 아직 확인하지 않음 — 연구를 마친 뒤 실험 하나만 골라 "
                                    "python run_experiments.py ... --final <실험> 으로 한 번 확인")
        self.holdout_label.setWordWrap(True)
        ve.addWidget(self.holdout_label)
        self.sub.addTab(self.exp_w, "실험 비교")

        # 리포트
        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        self.report.setFont(mono_font())
        self.report.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.sub.addTab(self.report, "전체 리포트")

    def _path(self, name):
        d = self.out_dir.text()
        base = Path(d) if os.path.isabs(d) else ROOT / d
        return base / name

    def _load_experiments(self):
        self.exp_table.setRowCount(0)
        f = self._path("experiments/experiments.csv")
        if not f.is_file():
            f = self._path("experiments.csv")
        if not f.is_file():
            return False
        df = pd.read_csv(f, encoding="utf-8-sig").drop_duplicates("exp", keep="last")
        self.exp_table.setRowCount(len(df))
        for i, (_, r) in enumerate(df.iterrows()):
            for j, (c, _) in enumerate(EXP_COLS):
                v = r.get(c, float("nan"))
                color = None
                if c in ("cagr", "gross_cagr", "mdd", "matched_cagr"):
                    txt = "-" if pd.isna(v) else f"{v:+.1%}"
                    if c == "cagr" and not pd.isna(v):
                        color = C_RED if v > 0 else C_ACCENT
                elif c in ("exposure", "top2_share"):
                    txt = "-" if pd.isna(v) else f"{v:.0%}"
                elif c in ("sharpe", "turnover_ann", "dsr", "pbo"):
                    txt = "-" if pd.isna(v) else f"{v:.2f}"
                    if c == "turnover_ann" and not pd.isna(v):
                        color = C_GREEN if v <= 5 else C_DIM
                else:
                    txt = str(v)
                    if c == "goals_met" and txt.startswith("4/"):
                        color = C_GREEN
                align = Qt.AlignLeft | Qt.AlignVCenter if c == "change" else Qt.AlignCenter
                self.exp_table.setItem(i, j, _num_item(txt, align, color=color, bold=c == "exp"))
        hf = f.parent / "holdout.csv"
        if hf.is_file():
            h = pd.read_csv(hf, encoding="utf-8-sig").iloc[-1]
            self.holdout_label.setText(
                f"holdout {int(h['holdout_year'])} (실험 {h['exp']}): CAGR {h['cagr']:+.1%}, "
                f"Sharpe {h['sharpe']:.2f}, 회전율 {h['turnover_ann']:.1f}배, "
                f"같은 비중 기준선 {h['matched_cagr']:+.1%}, 목표 {h['goals_met']}")
        return True

    def load(self):
        has_exp = self._load_experiments()
        p = self._path("backtest_summary.csv")
        if not p.is_file():
            self.summary.setText(f"결과가 없습니다: {p}" + (" ([실험 비교] 탭에 실험 결과가 있습니다)"
                                                         if has_exp else ""))
            return
        bt = pd.read_csv(p, index_col=0)
        if "selected" in bt.index:
            best = "selected"
        else:   # 이전 형식 결과 (val 선택 이전 버전)
            rest = bt.drop(index="naive", errors="ignore")
            best = rest["sharpe"].idxmax() if len(rest) else None
        ref = "equal_weight" if "equal_weight" in bt.index else "naive"
        ref_sharpe = bt.loc[ref, "sharpe"] if ref in bt.index else None

        self.bt_table.setRowCount(len(bt))
        for i, (name, row) in enumerate(bt.iterrows()):
            self.bt_table.setItem(i, 0, _num_item(ROW_LABELS.get(name, name), Qt.AlignCenter,
                                                  color=C_DIM if name in BASE_ROWS else None,
                                                  bold=name == best))
            for j, (col, _) in enumerate(BT_COLS, 1):
                v = row.get(col, float("nan"))
                color = None
                if col == "sharpe" and ref_sharpe is not None and name not in (ref, "cash"):
                    # 기준선(동일가중 보유)보다 나으면 초록, 못하면 흐리게
                    color = C_GREEN if v > ref_sharpe else C_DIM
                elif col in ("cagr", "excess_cagr") and not pd.isna(v):
                    color = C_RED if v > 0 else C_ACCENT   # 한국식: 수익 빨강, 손실 파랑
                self.bt_table.setItem(i, j, _num_item(_fmt(col, v), color=color, bold=name == best))

        fm = self._path("fold_metrics.csv")
        if fm.is_file():
            f = pd.read_csv(fm).groupby("model", sort=False)[
                ["auc", "accuracy", "brier", "ic_mean", "ic_t"]].mean()
            self.pred_table.setRowCount(len(f))
            for i, (name, r) in enumerate(f.iterrows()):
                self.pred_table.setItem(i, 0, _num_item(name, Qt.AlignCenter))
                for j, c in enumerate(["auc", "accuracy", "brier", "ic_mean", "ic_t"], 1):
                    color = (C_GREEN if r[c] > 0.5 else None) if c == "auc" and name != "naive" else None
                    self.pred_table.setItem(i, j, _num_item("-" if pd.isna(r[c]) else f"{r[c]:.4f}",
                                                            color=color))
        vm = self._path("vol_metrics.csv")
        if vm.is_file():
            f = pd.read_csv(vm).groupby("model", sort=False)[["rmse", "qlike", "coverage90"]].mean()
            self.vol_table.setRowCount(len(f))
            for i, (name, r) in enumerate(f.iterrows()):
                self.vol_table.setItem(i, 0, _num_item(name, Qt.AlignCenter))
                for j, c in enumerate(["rmse", "qlike", "coverage90"], 1):
                    self.vol_table.setItem(i, j, _num_item(f"{r[c]:.4f}"))

        cs = self._path("cost_sensitivity.csv")
        if cs.is_file():
            c = pd.read_csv(cs)
            self.cost_label.setText(f"{ROW_LABELS.get(best, best)} 기준. 비용 = 수수료·거래세·스프레드·"
                                    "시장충격, 배수 1 = 현재 설정. 2배에서 무너지면 실거래 안정성이 낮다")
            self.cost_table.setRowCount(len(c))
            for i, r in c.iterrows():
                self.cost_table.setItem(i, 0, _num_item(f"{r['cost_x']:g}배", Qt.AlignCenter))
                self.cost_table.setItem(i, 1, _num_item(f"{r['cagr']:+.2%}",
                                                        color=C_RED if r["cagr"] > 0 else C_ACCENT))
                self.cost_table.setItem(i, 2, _num_item(f"{r['sharpe']:.3f}"))
                self.cost_table.setItem(i, 3, _num_item(f"{r['mdd']:.2%}"))

        self._load_stocks()
        promo = self._load_promotion(bt)

        rp = self._path("report.txt")
        self.report.setPlainText(rp.read_text(encoding="utf-8") if rp.is_file() else "")
        text = self.report.toPlainText()

        msg = [f"불러온 결과: {self._path('')}"]
        m = re.search(r"체결 가정: (.*)", text)
        if m:
            msg.append(f"체결 가정: {m.group(1)}")
        if best == "selected" and ref_sharpe is not None:
            s = bt.loc["selected"]
            msg.append(f"val 로 고른 전략: CAGR {s['cagr']:+.2%}, Sharpe {s['sharpe']:.2f} "
                       f"(동일가중 보유 Sharpe {ref_sharpe:.2f})")
        if promo is not None:
            n_fail = int((promo["result"] == "미통과").sum())
            msg.append("승격 기준 모두 통과 — 다음 단계는 paper trading" if n_fail == 0
                       else f"승격 기준 미통과 {n_fail}개 — 실거래 후보가 아닙니다 ([승격 기준] 탭)")
        for w in re.findall(r"경고: (.*)", text):
            msg.append(f"경고: {w}")
        self.summary.setText("\n".join(msg))
        self.summary.setStyleSheet(f"color:{C_TEXT}; padding:4px;")
        self._draw_chart(bt.index.tolist(), best)

    def _load_promotion(self, bt):
        for t in (self.promo_table, self.sel_table, self.year_table, self.regime_table):
            t.setRowCount(0)
        promo = None
        pf = self._path("promotion.csv")
        if pf.is_file():
            promo = pd.read_csv(pf)
            self.promo_table.setRowCount(len(promo))
            colors = {"통과": C_GREEN, "미통과": C_RED, "확인 필요": C_YELLOW}
            for i, r in promo.iterrows():
                self.promo_table.setItem(i, 0, _num_item(r["result"], Qt.AlignCenter,
                                                         color=colors.get(r["result"]), bold=True))
                for j, c in enumerate(["criterion", "value", "rule"], 1):
                    self.promo_table.setItem(i, j, _num_item(str(r[c]), Qt.AlignLeft | Qt.AlignVCenter))
        sf = self._path("selection.csv")
        if sf.is_file():
            sel = pd.read_csv(sf)
            self.sel_table.setRowCount(len(sel))
            for i, r in sel.iterrows():
                self.sel_table.setItem(i, 0, _num_item(str(r["test_year"]), Qt.AlignCenter))
                self.sel_table.setItem(i, 1, _num_item(r["selected"], Qt.AlignCenter))
                rb = r.get("rebalance")
                self.sel_table.setItem(i, 2, _num_item("-" if pd.isna(rb) else f"{int(rb)}일마다",
                                                       Qt.AlignCenter))
                self.sel_table.setItem(i, 3, _num_item(f"{r['val_sharpe']:.2f}"))
        yf = self._path("yearly_returns.csv")
        if yf.is_file():
            y = pd.read_csv(yf, index_col=0)
            keep = [n for n in ("selected", "equal_weight", "market", "cash") if n in y.index]
            y = y.loc[keep]
            t = self.year_table
            t.setColumnCount(1 + len(y.columns))
            t.setHorizontalHeaderLabels(["전략"] + [str(c) for c in y.columns])
            t.setRowCount(len(y))
            for i, (name, r) in enumerate(y.iterrows()):
                t.setItem(i, 0, _num_item(ROW_LABELS.get(name, name), Qt.AlignCenter))
                for j, v in enumerate(r, 1):
                    t.setItem(i, j, _num_item("-" if pd.isna(v) else f"{v:+.1%}",
                                              color=None if pd.isna(v) else (C_RED if v > 0 else C_ACCENT)))
        rf = self._path("regimes.csv")
        if rf.is_file():
            g = pd.read_csv(rf).pivot(index="strategy", columns="regime", values="ann_return")
            t = self.regime_table
            t.setRowCount(len(g))
            for i, (name, r) in enumerate(g.iterrows()):
                t.setItem(i, 0, _num_item(ROW_LABELS.get(name, name), Qt.AlignCenter))
                for j, reg in enumerate(["상승장", "횡보장", "하락장"], 1):
                    v = r.get(reg, float("nan"))
                    t.setItem(i, j, _num_item("-" if pd.isna(v) else f"{v:+.1%}",
                                              color=None if pd.isna(v) else (C_RED if v > 0 else C_ACCENT)))
        return promo

    def _load_stocks(self):
        pp = self._path("predictions.csv")
        t = self.stock_table
        t.setSortingEnabled(False)
        t.setRowCount(0)
        if not pp.is_file():
            return
        pr = pd.read_csv(pp, dtype={"code": str})
        models = [c[len("score_"):] for c in pr.columns
                  if c.startswith("score_") and c not in ("score_naive", "score_ridge_ret")]
        heads = ["종목코드", "종목명", "test 일수", "기간", "보유 수익", "상승 라벨 비율"] + \
                [f"AUC {m}" for m in models]
        t.setColumnCount(len(heads))
        t.setHorizontalHeaderLabels(heads)
        t.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        t.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        names = load_names(self.win.analysis_tab.data_dir.text(),
                           self.win.data_tab.out_dir.text(), self.win.data_tab.market_dir.text())
        groups = list(pr.groupby("code", sort=True))
        t.setRowCount(len(groups))
        for i, (code, g) in enumerate(groups):
            g = g.drop_duplicates("date").sort_values("date")
            ret = (1 + g["fwd_ret_1"].fillna(0)).prod() - 1
            items = [
                _num_item(code, Qt.AlignCenter),
                _num_item(names.get(code, "-" if CODE_RE.fullmatch(code) else "합성 데이터"),
                          Qt.AlignLeft | Qt.AlignVCenter),
                _sort_item(f"{len(g):,}", len(g)),
                _num_item(f"{g['date'].iloc[0]} ~ {g['date'].iloc[-1]}", Qt.AlignCenter),
                _sort_item(f"{ret:+.1%}", ret, color=C_RED if ret > 0 else C_ACCENT),
                _sort_item(f"{g['fwd_dir'].mean():.1%}", g["fwd_dir"].mean()),
            ]
            for m in models:
                a = auc_score(g["fwd_dir"], g[f"score_{m}"])
                items.append(_sort_item("-" if pd.isna(a) else f"{a:.3f}", -1 if pd.isna(a) else a,
                                        color=(C_GREEN if a > 0.5 else C_DIM) if not pd.isna(a) else None))
            for j, it in enumerate(items):
                t.setItem(i, j, it)
        t.setSortingEnabled(True)
        t.sortByColumn(0, Qt.AscendingOrder)

    def _draw_chart(self, models, best):
        try:
            from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg
            from matplotlib.figure import Figure
        except ImportError:
            if self.canvas is None:
                self.chart_l.addWidget(QLabel("차트에는 matplotlib 이 필요합니다 (pip install matplotlib)."))
                self.canvas = False
            return
        import matplotlib
        from matplotlib import font_manager
        names = {f.name for f in font_manager.fontManager.ttflist}
        for fn in ("Malgun Gothic", "NanumGothic", "AppleGothic"):
            if fn in names:
                matplotlib.rcParams["font.family"] = fn
                break
        matplotlib.rcParams["axes.unicode_minus"] = False
        if not self.canvas:
            self.fig = Figure(figsize=(10, 5), facecolor=C_PANEL)
            self.canvas = FigureCanvasQTAgg(self.fig)
            self.chart_l.addWidget(self.canvas)
        self.fig.clear()
        ax = self.fig.add_subplot(111, facecolor=C_PANEL2)
        for name in models:
            if name == "cash":
                continue
            p = self._path(f"backtest_daily_{name}.csv")
            if not p.is_file():
                continue
            d = pd.read_csv(p, index_col=0, parse_dates=True)
            eq = (1 + d["net"].fillna(0)).cumprod()
            style = dict(lw=2.4, color=C_YELLOW, zorder=5) if name == best \
                else dict(lw=0.9, alpha=0.6)
            if name == "equal_weight":
                style = dict(lw=1.5, ls="--", color=C_DIM)
            elif name == "market":
                style = dict(lw=1.2, ls=":", color=C_DIM)
            ax.plot(eq.index, eq.values, label=ROW_LABELS.get(name, name), **style)
        ax.axhline(1.0, color=C_BORDER, lw=0.8)
        ax.set_title("비용 차감 누적수익 (test 구간 연결, 시작=1)", color=C_TEXT)
        ax.tick_params(colors=C_DIM)
        for sp in ax.spines.values():
            sp.set_color(C_BORDER)
        ax.grid(color=C_BORDER, lw=0.5, alpha=0.6)
        leg = ax.legend(facecolor=C_PANEL, edgecolor=C_BORDER, fontsize=9)
        for t in leg.get_texts():
            t.set_color(C_TEXT)
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.fig.tight_layout()
        self.canvas.draw()


# ---------------------------------------------------------------------------
# 메인 윈도우
# ---------------------------------------------------------------------------
class PredictionWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("수익률·변동성 예측 연구")
        self.resize(1280, 820)
        self.setStyleSheet(QSS)
        self.tabs = QTabWidget()
        self.data_tab = DataTab(self)
        self.analysis_tab = AnalysisTab(self)
        self.results_tab = ResultsTab(self)
        self.tabs.addTab(self.data_tab, "1. 데이터")
        self.tabs.addTab(self.analysis_tab, "2. 분석")
        self.tabs.addTab(self.results_tab, "3. 결과")
        self.setCentralWidget(self.tabs)
        self.statusBar().showMessage("Python 인터프리터 확인 중…")
        self.load_settings()
        QApplication.processEvents()
        self._detect_pythons()
        self.data_tab.refresh_files()
        if self.results_tab._path("backtest_summary.csv").is_file():
            self.results_tab.load()

    def _detect_pythons(self):
        if not self.data_tab.py32.text():
            self.data_tab.py32.setText(find_python(32, need=("PyQt5", "pandas")))
        if not self.analysis_tab.py64.text():
            p = find_python(64, need=("pandas", "numpy")) or find_python(32, need=("pandas",))
            self.analysis_tab.py64.setText(p)
        ok32 = self.data_tab.check_python()
        ok64 = self.analysis_tab.check_python()
        self.statusBar().showMessage(
            f"데이터용 Python: {'준비됨' if ok32 else '확인 필요'} · "
            f"분석용 Python: {'준비됨' if ok64 else '확인 필요'} · 작업 폴더: {ROOT}")

    # ── 설정 저장/복원 ────────────────────────────────────────────────────
    def _fields(self):
        d, a = self.data_tab, self.analysis_tab
        return {
            "codes": (lambda: d.codes.toPlainText(), d.codes.setPlainText),
            "market": (d.market.text, d.market.setText),
            "start": (lambda: d.start.date().toString("yyyy-MM-dd"),
                      lambda v: d.start.setDate(QDate.fromString(v, "yyyy-MM-dd"))),
            "ohlcv_dir": (d.out_dir.text, d.out_dir.setText),
            "market_dir": (d.market_dir.text, d.market_dir.setText),
            "py32": (d.py32.text, d.py32.setText),
            "py64": (a.py64.text, a.py64.setText),
            "data_dir": (a.data_dir.text, a.data_dir.setText),
            "market_csv": (a.market_csv.text, a.market_csv.setText),
            "events_csv": (a.events_csv.text, a.events_csv.setText),
            "test_from": (a.test_from.value, a.test_from.setValue),
            "test_to": (a.test_to.value, a.test_to.setValue),
            "mode": (a.mode.currentText, a.mode.setCurrentText),
            "train_window": (a.train_window.value, a.train_window.setValue),
            "first_train": (a.first_train.value, a.first_train.setValue),
            "models": (lambda: [k for k, cb in a.model_checks.items() if cb.isChecked()],
                       lambda v: [cb.setChecked(k in v) for k, cb in a.model_checks.items()]),
            "seeds": (a.seeds.value, a.seeds.setValue),
            "fee": (a.fee.value, a.fee.setValue),
            "tax": (a.tax.value, a.tax.setValue),
            "slip": (a.slip.value, a.slip.setValue),
            "sizing": (a.sizing.currentData,
                       lambda v: a.sizing.setCurrentIndex(max(0, a.sizing.findData(v)))),
            "max_weight": (a.max_weight.value, a.max_weight.setValue),
            "universe_csv": (a.universe_csv.text, a.universe_csv.setText),
            "susp_csv": (a.susp_csv.text, a.susp_csv.setText),
            "execution": (a.execution.currentData,
                          lambda v: a.execution.setCurrentIndex(max(0, a.execution.findData(v)))),
            "capital": (a.capital.value, a.capital.setValue),
            "participation": (a.participation.value, a.participation.setValue),
            "impact": (a.impact.value, a.impact.setValue),
            "max_positions": (a.max_positions.value, a.max_positions.setValue),
            "horizon": (a.horizon.value, a.horizon.setValue),
            "rebalance": (a.rebalance.text, a.rebalance.setText),
            "band": (a.band.value, a.band.setValue),
            "label_margin": (a.label_margin.value, a.label_margin.setValue),
            "min_hold": (a.min_hold.value, a.min_hold.setValue),
            "hold_gap_q": (a.hold_gap_q.value, a.hold_gap_q.setValue),
            "top_frac": (a.top_frac.value, a.top_frac.setValue),
            "hold_gap": (a.hold_gap.value, a.hold_gap.setValue),
            "regime": (a.regime.isChecked, a.regime.setChecked),
            "regime_scale": (a.regime_scale.value, a.regime_scale.setValue),
            "max_gross": (a.max_gross.value, a.max_gross.setValue),
            "max_sector": (a.max_sector.value, a.max_sector.setValue),
            "sectors_csv": (a.sectors_csv.text, a.sectors_csv.setText),
            "holdout": (a.holdout.value, a.holdout.setValue),
            "out_dir": (a.out_dir.text, a.out_dir.setText),
        }

    def save_settings(self):
        try:
            data = {k: get() for k, (get, _) in self._fields().items()}
            SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:  # noqa: BLE001 — 설정 저장 실패는 무시
            pass

    def load_settings(self):
        if not SETTINGS_PATH.is_file():
            return
        try:
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return
        for k, (_, setter) in self._fields().items():
            if k in data:
                try:
                    setter(data[k])
                except Exception:  # noqa: BLE001
                    pass
        self.results_tab.out_dir.setText(self.analysis_tab.out_dir.text())

    def closeEvent(self, e):
        busy = self.data_tab.runner.running() or self.analysis_tab.runner.running()
        if busy and QMessageBox.question(
                self, "종료", "작업이 진행 중입니다. 중지하고 종료할까요?") != QMessageBox.Yes:
            e.ignore()
            return
        self.data_tab.runner.stop()
        self.analysis_tab.runner.stop()
        self.save_settings()
        e.accept()


def main():
    if not QApplication.instance():
        # 화면 배율(125%·150%)에서도 글자와 위젯 크기를 함께 키운다
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication.instance() or QApplication(sys.argv)
    win = PredictionWindow()
    win.show()
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
