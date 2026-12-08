"""
예측 모델

공통 인터페이스
  fit(ds, train_idx, val_idx)  — val 은 하이퍼파라미터·조기종료에만 쓴다
  predict(ds, idx) -> np.ndarray
    kind == "prob" : 상승 확률 P(fwd_dir = 1)
    kind == "ret"  : 다음 1일 로그수익률 예측
    kind == "vol"  : 다음 5일 실현 변동성 예측

표준화(평균·표준편차)는 train 행으로만 계산한다.
LightGBM, PyTorch 는 선택 의존성이다. 없으면 available() 이 False 를 돌려주고
파이프라인이 해당 모델을 건너뛴다.
"""
from dataclasses import dataclass

import numpy as np


@dataclass
class Dataset:
    X: np.ndarray            # (n, p) feature, 결측 없음
    feature_names: list
    y_dir: np.ndarray        # (n,) 0/1, 마지막 행은 NaN 가능
    y_ret: np.ndarray        # 예측 기간(horizon) 보유 수익 — 모델 target
    y_vol: np.ndarray
    code: np.ndarray
    date: np.ndarray
    y_hold: np.ndarray = None   # 하루 보유 수익 (백테스트용). None 이면 y_ret 과 같다

    def __post_init__(self):
        if self.y_hold is None:
            self.y_hold = self.y_ret

    def col(self, name):
        return self.X[:, self.feature_names.index(name)]


class Scaler:
    def fit(self, X):
        self.mu = X.mean(axis=0)
        self.sd = X.std(axis=0)
        self.sd[self.sd < 1e-12] = 1.0
        return self

    def transform(self, X):
        return np.clip((X - self.mu) / self.sd, -5, 5)


def _labeled(idx, y):
    return idx[~np.isnan(y[idx])]


def _sigmoid(z):
    return 1 / (1 + np.exp(-np.clip(z, -30, 30)))


def _logloss(y, p):
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


# ---------------------------------------------------------------------------
# 기준선
# ---------------------------------------------------------------------------
class NaiveBaseRate:
    """train 기간 상승 비율을 그대로 확률로 쓴다. AUC = 0.5 기준선."""
    name, kind, stochastic = "naive", "prob", False

    @staticmethod
    def available():
        return True

    def fit(self, ds, tr, va):
        tr = _labeled(tr, ds.y_dir)
        self.p = float(ds.y_dir[tr].mean())
        return self

    def predict(self, ds, idx):
        return np.full(len(idx), self.p)


class NaiveMomentum:
    """직전 20일 수익률 부호를 따르는 규칙 (학습 없음). 단순 추세추종 기준선."""
    name, kind, stochastic = "momentum", "prob", False

    @staticmethod
    def available():
        return True

    def fit(self, ds, tr, va):
        return self

    def predict(self, ds, idx):
        r, v = ds.col("ret_20")[idx], ds.col("rv_20")[idx]
        return _sigmoid(r / (v * np.sqrt(20) + 1e-9))


class NaiveReversal:
    """직전 5일 수익률의 반대 방향을 따르는 규칙 (학습 없음). 단순 평균회귀 기준선."""
    name, kind, stochastic = "reversal", "prob", False

    @staticmethod
    def available():
        return True

    def fit(self, ds, tr, va):
        return self

    def predict(self, ds, idx):
        r, v = ds.col("ret_5")[idx], ds.col("rv_20")[idx]
        return _sigmoid(-r / (v * np.sqrt(5) + 1e-9))


class LogisticModel:
    """L2 로지스틱 회귀 (Newton/IRLS, numpy 만 사용). 정규화 강도는 val logloss 로 고른다."""
    name, kind, stochastic = "logit", "prob", False

    def __init__(self, lambdas=(0.1, 1.0, 10.0, 100.0, 1000.0)):
        self.lambdas = lambdas

    @staticmethod
    def available():
        return True

    @staticmethod
    def _fit_irls(X, y, lam, iters=50):
        n, p = X.shape
        Xb = np.hstack([np.ones((n, 1)), X])
        w = np.zeros(p + 1)
        reg = np.full(p + 1, lam)
        reg[0] = 0.0
        for _ in range(iters):
            pr = _sigmoid(Xb @ w)
            g = Xb.T @ (pr - y) + reg * w
            H = (Xb * (pr * (1 - pr))[:, None]).T @ Xb + np.diag(reg) + 1e-8 * np.eye(p + 1)
            step = np.linalg.solve(H, g)
            w -= step
            if np.abs(step).max() < 1e-7:
                break
        return w

    def fit(self, ds, tr, va):
        tr, va = _labeled(tr, ds.y_dir), _labeled(va, ds.y_dir)
        self.scaler = Scaler().fit(ds.X[tr])
        Xtr, Xva = self.scaler.transform(ds.X[tr]), self.scaler.transform(ds.X[va])
        best = None
        for lam in self.lambdas:
            w = self._fit_irls(Xtr, ds.y_dir[tr], lam)
            loss = _logloss(ds.y_dir[va], _sigmoid(Xva @ w[1:] + w[0]))
            if best is None or loss < best[0]:
                best = (loss, lam, w)
        _, self.lam, self.w = best
        return self

    def predict(self, ds, idx):
        Z = self.scaler.transform(ds.X[idx])
        return _sigmoid(Z @ self.w[1:] + self.w[0])

    def coefficients(self, ds):
        order = np.argsort(-np.abs(self.w[1:]))
        return [(ds.feature_names[i], float(self.w[1 + i])) for i in order]


class RidgeReturn:
    """다음 1일 로그수익률 회귀 (ridge). 기준선은 '0 수익률' 예측."""
    name, kind, stochastic = "ridge_ret", "ret", False

    def __init__(self, lambdas=(1.0, 10.0, 100.0, 1000.0, 10000.0)):
        self.lambdas = lambdas

    @staticmethod
    def available():
        return True

    def fit(self, ds, tr, va):
        tr, va = _labeled(tr, ds.y_ret), _labeled(va, ds.y_ret)
        self.scaler = Scaler().fit(ds.X[tr])
        Xtr, Xva = self.scaler.transform(ds.X[tr]), self.scaler.transform(ds.X[va])
        ytr = ds.y_ret[tr]
        self.b0 = float(ytr.mean())
        best = None
        for lam in self.lambdas:
            w = np.linalg.solve(Xtr.T @ Xtr + lam * np.eye(Xtr.shape[1]), Xtr.T @ (ytr - self.b0))
            mse = float(np.mean((ds.y_ret[va] - self.b0 - Xva @ w) ** 2))
            if best is None or mse < best[0]:
                best = (mse, lam, w)
        _, self.lam, self.w = best
        return self

    def predict(self, ds, idx):
        return self.b0 + self.scaler.transform(ds.X[idx]) @ self.w


class LightGBMModel:
    """LightGBM 이진분류. val logloss 기준 조기종료."""
    name, kind, stochastic = "lgbm", "prob", True

    def __init__(self, seed=0, **params):
        self.seed = seed
        self.params = dict(objective="binary", learning_rate=0.02, num_leaves=15,
                           min_data_in_leaf=100, feature_fraction=0.7,
                           bagging_fraction=0.7, bagging_freq=1, lambda_l2=10.0,
                           verbose=-1, seed=seed, deterministic=True, num_threads=1)
        self.params.update(params)

    @staticmethod
    def available():
        try:
            import lightgbm  # noqa: F401
            return True
        except ImportError:
            return False

    def fit(self, ds, tr, va):
        import lightgbm as lgb
        tr, va = _labeled(tr, ds.y_dir), _labeled(va, ds.y_dir)
        dtr = lgb.Dataset(ds.X[tr], ds.y_dir[tr], feature_name=list(ds.feature_names))
        dva = lgb.Dataset(ds.X[va], ds.y_dir[va], reference=dtr)
        self.booster = lgb.train(self.params, dtr, num_boost_round=2000, valid_sets=[dva],
                                 callbacks=[lgb.early_stopping(100, verbose=False)])
        return self

    def predict(self, ds, idx):
        return self.booster.predict(ds.X[idx], num_iteration=self.booster.best_iteration)

    def importance(self, ds):
        gain = self.booster.feature_importance("gain")
        order = np.argsort(-gain)
        return [(ds.feature_names[i], float(gain[i])) for i in order]


class GRUModel:
    """
    GRU 시퀀스 분류기. 같은 종목의 직전 seq_len 일 feature 를 입력으로 쓴다.
    val/test 시퀀스도 앞쪽 구간의 '과거 feature' 는 볼 수 있다 (label 은 보지 않는다).
    """
    name, kind, stochastic = "gru", "prob", True

    def __init__(self, seed=0, seq_len=20, hidden=32, epochs=40, patience=5,
                 lr=1e-3, batch=256, dropout=0.2):
        self.seed, self.seq_len, self.hidden = seed, seq_len, hidden
        self.epochs, self.patience, self.lr, self.batch = epochs, patience, lr, batch
        self.dropout = dropout

    @staticmethod
    def available():
        try:
            import torch  # noqa: F401
            return True
        except ImportError:
            return False

    def _windows(self, ds, idx):
        """각 idx 행에서 끝나는 (seq_len, p) 창. 종목 시작 전은 첫 행으로 채운다."""
        code = ds.code
        start = np.zeros(len(code), dtype=int)
        new = np.r_[True, code[1:] != code[:-1]]
        starts = np.where(new)[0]
        start[:] = starts[np.searchsorted(starts, np.arange(len(code)), side="right") - 1]
        offs = np.arange(-self.seq_len + 1, 1)
        rows = np.maximum(idx[:, None] + offs[None, :], start[idx][:, None])
        return self._Z[rows]

    def _net(self, p):
        import torch.nn as nn

        class Net(nn.Module):
            def __init__(s):
                super().__init__()
                s.gru = nn.GRU(p, self.hidden, batch_first=True)
                s.drop = nn.Dropout(self.dropout)
                s.head = nn.Linear(self.hidden, 1)

            def forward(s, x):
                out, _ = s.gru(x)
                return s.head(s.drop(out[:, -1])).squeeze(-1)
        return Net()

    def fit(self, ds, tr, va):
        import torch
        torch.manual_seed(self.seed)
        rng = np.random.default_rng(self.seed)
        tr, va = _labeled(tr, ds.y_dir), _labeled(va, ds.y_dir)
        self.scaler = Scaler().fit(ds.X[tr])
        self._Z = self.scaler.transform(ds.X).astype(np.float32)
        Xtr = torch.from_numpy(self._windows(ds, tr))
        ytr = torch.from_numpy(ds.y_dir[tr].astype(np.float32))
        Xva = torch.from_numpy(self._windows(ds, va))
        yva = torch.from_numpy(ds.y_dir[va].astype(np.float32))
        self.net = self._net(ds.X.shape[1])
        opt = torch.optim.Adam(self.net.parameters(), lr=self.lr, weight_decay=1e-4)
        lossf = torch.nn.BCEWithLogitsLoss()
        best, best_state, bad = np.inf, None, 0
        for _ in range(self.epochs):
            self.net.train()
            perm = rng.permutation(len(tr))
            for b in range(0, len(perm), self.batch):
                j = torch.from_numpy(perm[b:b + self.batch])
                opt.zero_grad()
                loss = lossf(self.net(Xtr[j]), ytr[j])
                loss.backward()
                opt.step()
            self.net.eval()
            with torch.no_grad():
                vl = float(lossf(self.net(Xva), yva))
            if vl < best - 1e-5:
                best, bad = vl, 0
                best_state = {k: v.clone() for k, v in self.net.state_dict().items()}
            else:
                bad += 1
                if bad >= self.patience:
                    break
        self.net.load_state_dict(best_state)
        return self

    def predict(self, ds, idx):
        import torch
        self.net.eval()
        with torch.no_grad():
            z = self.net(torch.from_numpy(self._windows(ds, idx)))
        return torch.sigmoid(z).numpy().astype(float)


# ---------------------------------------------------------------------------
# 변동성
# ---------------------------------------------------------------------------
class NaiveVol:
    """다음 5일 변동성 = 최근 20일 실현 변동성"""
    name, kind, stochastic = "naive_vol", "vol", False

    @staticmethod
    def available():
        return True

    def fit(self, ds, tr, va):
        return self

    def predict(self, ds, idx):
        return ds.col("rv_20")[idx]


class HARVol:
    """
    HAR 형태 변동성 모델: log(vol_5 미래) ~ log rv_5 + log rv_20 + log rv_60 (+ 시장 변동성).
    log 공간 ridge 회귀 후 지수변환하며, 로그정규 편향을 train 잔차분산으로 보정한다.
    """
    name, kind, stochastic = "har_vol", "vol", False
    inputs = ("rv_5", "rv_20", "rv_60", "atr_14", "hl_range", "mkt_rv_20")

    @staticmethod
    def available():
        return True

    def _design(self, ds, idx):
        cols = [c for c in self.inputs if c in ds.feature_names]
        Z = np.column_stack([np.log(np.maximum(ds.col(c)[idx], 1e-6)) for c in cols])
        return np.hstack([np.ones((len(idx), 1)), Z])

    def fit(self, ds, tr, va):
        tr = tr[~np.isnan(ds.y_vol[tr]) & (ds.y_vol[tr] > 0)]
        A, y = self._design(ds, tr), np.log(ds.y_vol[tr])
        self.w = np.linalg.solve(A.T @ A + 1e-3 * np.eye(A.shape[1]), A.T @ y)
        self.s2 = float(np.var(y - A @ self.w))
        return self

    def predict(self, ds, idx):
        return np.exp(self._design(ds, idx) @ self.w + self.s2 / 2)


DIRECTION_MODELS = {m.name: m for m in (NaiveBaseRate, NaiveMomentum, NaiveReversal, LogisticModel,
                                        LightGBMModel, GRUModel)}
RETURN_MODELS = {RidgeReturn.name: RidgeReturn}
VOL_MODELS = {m.name: m for m in (NaiveVol, HARVol)}

# 학습하지 않는 규칙 기준선 — 앙상블에서 뺀다
BASELINE_MODELS = ("naive", "momentum", "reversal")
