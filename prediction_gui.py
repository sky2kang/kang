"""
수익률·변동성 예측 연구 GUI 실행

  python prediction_gui.py        (PyQt5 가 설치된 Python — 보통 키움용 32비트)
  또는 prediction_gui.bat 더블클릭

데이터 받기는 32비트 Python, 분석은 64비트 Python 을 자동으로 찾아 별도 프로세스로 실행한다.
"""
import sys

from gui.prediction_window import main

if __name__ == "__main__":
    sys.exit(main())
