"""
고정 모델 (paper trading 용)

pipeline.run 의 마지막 fold 에서 val 로 고른 모델('selected')과 그 임계값을 그대로 저장한다.
이 모델은 마지막 test 연도에서 out-of-sample 로 평가된 바로 그 모델이다.
더 최근 데이터로 다시 학습하면 검증하지 않은 모델이 되므로 여기서는 재학습하지 않는다.
최신 모델이 필요하면 test_years 에 최근 연도를 넣어 파이프라인을 다시 돌린다.

저장 형식은 JSON 이다. pickle 은 64비트(numpy 2.x)에서 만든 파일을 32비트(numpy 1.x)에서
읽지 못하므로 쓰지 않는다. 모델 파라미터를 숫자 목록으로 풀어 저장하고 불러올 때 다시 조립한다.
  - naive / momentum / reversal / logit / ridge_ret / har_vol : numpy 만 있으면 어디서나 실행
  - lgbm : lightgbm 필요 (64비트)   - gru : torch 필요 (64비트)
32비트에서 lgbm·gru 고정 모델을 쓰려면 신호 생성(paper_trade.py signal)만 64비트로 돌린다.
"""
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np

from . import models as M
from .backtest import BacktestConfig, CostModel

FORMAT_VERSION = 1


# ---------------------------------------------------------------------------
# 모델 ↔ 숫자 상태
# ---------------------------------------------------------------------------
def _arr(x):
    return np.asarray(x, dtype=float).tolist()


def _scaler_state(s):
    return {"mu": _arr(s.mu), "sd": _arr(s.sd)}


def _scaler_from(d):
    s = M.Scaler()
    s.mu, s.sd = np.asarray(d["mu"], float), np.asarray(d["sd"], float)
    return s


def model_state(m):
    """학습된 모델 → JSON 으로 쓸 수 있는 dict"""
    name = m.name
    if isinstance(m, M.NaiveBaseRate):
        st = {"p": float(m.p)}
    elif isinstance(m, (M.NaiveMomentum, M.NaiveReversal, M.NaiveVol)):
        st = {}
    elif isinstance(m, M.LogisticModel):
        st = {"scaler": _scaler_state(m.scaler), "w": _arr(m.w), "lam": float(m.lam)}
    elif isinstance(m, M.RidgeReturn):
        st = {"scaler": _scaler_state(m.scaler), "w": _arr(m.w), "b0": float(m.b0),
              "lam": float(m.lam)}
    elif isinstance(m, M.HARVol):
        st = {"w": _arr(m.w), "s2": float(m.s2)}
    elif isinstance(m, M.LightGBMModel):
        b = m.booster
        st = {"model_str": b.model_to_string(num_iteration=b.best_iteration or None)}
    elif isinstance(m, M.GRUModel):
        st = {"scaler": _scaler_state(m.scaler), "seq_len": m.seq_len, "hidden": m.hidden,
              "dropout": m.dropout, "n_features": int(len(m.scaler.mu)),
              "state_dict": {k: {"shape": list(v.shape), "data": v.detach().cpu().numpy()
                                 .astype(float).ravel().tolist()}
                             for k, v in m.net.state_dict().items()}}
    else:
        raise TypeError(f"고정할 수 없는 모델: {type(m).__name__}")
    return {"name": name, "state": st}


def _registry():
    reg = {}
    for d in (M.DIRECTION_MODELS, M.RETURN_MODELS, M.VOL_MODELS):
        reg.update(d)
    return reg


def model_from_state(d):
    cls = _registry()[d["name"]]
    st = d["state"]
    m = cls.__new__(cls)
    if cls is M.NaiveBaseRate:
        m.p = st["p"]
    elif cls in (M.LogisticModel, M.RidgeReturn):
        m.scaler, m.w, m.lam = _scaler_from(st["scaler"]), np.asarray(st["w"], float), st["lam"]
        if cls is M.RidgeReturn:
            m.b0 = st["b0"]
    elif cls is M.HARVol:
        m.w, m.s2 = np.asarray(st["w"], float), st["s2"]
    elif cls is M.LightGBMModel:
        import lightgbm as lgb
        m.booster = lgb.Booster(model_str=st["model_str"])
        m.booster.best_iteration = 0       # 저장 시 best_iteration 까지만 남겼다
    elif cls is M.GRUModel:
        import torch
        m.seq_len, m.hidden, m.dropout = st["seq_len"], st["hidden"], st["dropout"]
        m.scaler = _scaler_from(st["scaler"])
        m.net = m._net(st["n_features"])
        m.net.load_state_dict({k: torch.tensor(np.asarray(v["data"], np.float32)
                                               .reshape(v["shape"]))
                               for k, v in st["state_dict"].items()})
        m.net.eval()
    return m


REQUIRES = {"lgbm": "lightgbm", "gru": "torch"}


# ---------------------------------------------------------------------------
# 고정 모델 묶음
# ---------------------------------------------------------------------------
@dataclass
class FrozenModel:
    """
    name       : 고른 모델 이름 (ensemble 이면 components 를 평균)
    members    : {구성 모델 이름: [seed 별 학습 모델]}  — 같은 이름 안에서는 seed 평균
    vol_model  : 포지션 크기용 변동성 모델 (HAR)
    threshold  : val 로 정한 매수 임계값. score = 예측 - threshold, score > 0 이면 매수 후보
    n_codes    : 백테스트의 종목 수 (vol sizing 의 분모). paper 에서도 같은 값을 쓴다
    """
    name: str
    members: dict
    vol_model: object
    threshold: float
    backtest: BacktestConfig
    feature_names: list
    label_cost: float
    execution: str
    n_codes: int
    codes: list
    fold: dict = field(default_factory=dict)
    val_sharpe: float = float("nan")
    created_at: str = ""
    source: str = ""

    # ── 예측 ────────────────────────────────────────────────────────────
    def requirements(self):
        return sorted({REQUIRES[n] for n in self.members if n in REQUIRES})

    def _predict_one(self, m, ds, idx):
        if isinstance(m, M.GRUModel):
            m._Z = m.scaler.transform(ds.X).astype(np.float32)
        return m.predict(ds, idx)

    def raw_score(self, ds, idx):
        """모델 출력 (확률 또는 수익률). 구성 모델별 seed 평균 → 구성 모델 평균"""
        parts = [np.mean([self._predict_one(m, ds, idx) for m in ms], axis=0)
                 for ms in self.members.values()]
        return np.mean(parts, axis=0)

    def score(self, ds, idx):
        """백테스트와 같은 정의: 예측 - 임계값 (임계값 0 과 비교)"""
        th = self.threshold
        return self.raw_score(ds, idx) - (th if np.isfinite(th) else -1e9)

    def vol_hat(self, ds, idx):
        return self.vol_model.predict(ds, idx)

    def check_features(self, names):
        if list(names) != list(self.feature_names):
            missing = [f for f in self.feature_names if f not in names]
            extra = [f for f in names if f not in self.feature_names]
            raise ValueError(
                "feature 구성이 고정 모델과 다릅니다. 학습 때와 같은 --market / --events 를 주세요."
                f" 없는 feature: {missing[:8]}  추가 feature: {extra[:8]}")

    # ── 저장 ────────────────────────────────────────────────────────────
    def to_dict(self):
        bt = asdict(self.backtest)
        return {
            "format_version": FORMAT_VERSION, "name": self.name,
            "threshold": None if not np.isfinite(self.threshold) else float(self.threshold),
            "backtest": bt, "feature_names": list(self.feature_names),
            "label_cost": float(self.label_cost), "execution": self.execution,
            "n_codes": int(self.n_codes), "codes": [str(c) for c in self.codes],
            "fold": self.fold, "val_sharpe": float(self.val_sharpe),
            "created_at": self.created_at, "source": self.source,
            "requires": self.requirements(),
            "members": {n: [model_state(m) for m in ms] for n, ms in self.members.items()},
            "vol_model": model_state(self.vol_model),
        }

    def save(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path):
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        if d.get("format_version") != FORMAT_VERSION:
            raise ValueError(f"지원하지 않는 고정 모델 형식: {d.get('format_version')}")
        missing = [r for r in d.get("requires", []) if not _importable(r)]
        if missing:
            raise ImportError(
                f"이 고정 모델({d['name']})은 {', '.join(missing)} 가 필요합니다. "
                "신호 생성(paper_trade.py signal)은 64비트 Python 에서 실행하고, "
                "주문(paper_trade.py trade)만 32비트에서 실행하세요.")
        bt = dict(d["backtest"])
        bt["cost"] = CostModel(**bt["cost"])
        th = d["threshold"]
        return cls(
            name=d["name"],
            members={n: [model_from_state(s) for s in ms] for n, ms in d["members"].items()},
            vol_model=model_from_state(d["vol_model"]),
            threshold=float("-inf") if th is None else float(th),
            backtest=BacktestConfig(**bt), feature_names=d["feature_names"],
            label_cost=d["label_cost"], execution=d["execution"], n_codes=d["n_codes"],
            codes=d["codes"], fold=d.get("fold", {}), val_sharpe=d.get("val_sharpe", float("nan")),
            created_at=d.get("created_at", ""), source=d.get("source", ""))

    def summary(self):
        th = "항상 보유" if not np.isfinite(self.threshold) else f"{self.threshold:.4f}"
        f = self.fold
        return (f"고정 모델 {self.name} (임계값 {th}, val Sharpe {self.val_sharpe:.2f}) — "
                f"train {f.get('train_years')} / val {f.get('val_year')} / "
                f"test {f.get('test_year')}, 종목 {self.n_codes}개, 체결 {self.execution}")


def _importable(mod):
    try:
        __import__(mod)
        return True
    except ImportError:
        return False


def load_meta(path):
    """모델을 조립하지 않고 메타데이터만 읽는다 (lightgbm·torch 없는 환경의 리포트용).
    반환 dict 의 'backtest' 는 BacktestConfig 로 바꿔 둔다."""
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    bt = dict(d["backtest"])
    bt["cost"] = CostModel(**bt["cost"])
    d["backtest"] = BacktestConfig(**bt)
    d.pop("members", None)
    d.pop("vol_model", None)
    return d
