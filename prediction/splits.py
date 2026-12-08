"""
Walk-forward 분할 — random split / K-fold 는 쓰지 않는다.

예 (expanding, first_train_year=2015, test_years=2022..2024):
  Train 2015~2020 | Val 2021 | Test 2022
  Train 2015~2021 | Val 2022 | Test 2023
  Train 2015~2022 | Val 2023 | Test 2024

purge: train(또는 val) 마지막 purge 거래일은 label 이 다음 구간의 가격을 보므로 버린다.
"""
from dataclasses import dataclass

import numpy as np


@dataclass
class Fold:
    name: str
    train_years: tuple
    val_year: int
    test_year: int
    train_idx: np.ndarray
    val_idx: np.ndarray
    test_idx: np.ndarray


def _purge(idx, dates, purge):
    """idx 행 중 해당 구간의 마지막 purge 개 거래일에 속하는 행을 제거"""
    if purge <= 0 or len(idx) == 0:
        return idx
    d = dates[idx]
    uniq = np.unique(d)
    if len(uniq) <= purge:
        return idx[:0]
    cut = uniq[-purge]
    return idx[d < cut]


def walk_forward(dates, test_years, first_train_year=None, mode="expanding",
                 train_window=6, purge=5):
    """
    dates: panel 행별 날짜 (datetime64 배열). 반환 Fold 의 *_idx 는 위치 인덱스.
    mode: "expanding" (시작 연도 고정) / "rolling" (train_window 년 고정 길이)
    """
    dates = np.asarray(dates, dtype="datetime64[ns]")
    years = dates.astype("datetime64[Y]").astype(int) + 1970
    first = int(years.min()) if first_train_year is None else first_train_year
    pos = np.arange(len(dates))
    folds = []
    for ty in test_years:
        vy = ty - 1
        start = first if mode == "expanding" else max(first, vy - train_window)
        tr = pos[(years >= start) & (years < vy)]
        va = pos[years == vy]
        te = pos[years == ty]
        tr = _purge(tr, dates, purge)
        va = _purge(va, dates, purge)
        if len(tr) == 0 or len(va) == 0 or len(te) == 0:
            continue
        folds.append(Fold(f"test{ty}", (start, vy - 1), vy, ty, tr, va, te))
    return folds
