"""Cross-bracket pooled model: one fit for all rank brackets.

    logit P(win) = mu[role, bracket]
                 + b[champ]                          shared across roles and brackets
                 + c[champ, bracket]                 e.g. a mechanically hard champ is weaker in Emerald
                 + g[archetype, role]
                 + d[champ, role]                    the pick's strength, shared by all brackets
                 + e[champ, role, bracket]           bracket-specific deviation, tight prior

Fitting brackets separately (model.fit per bracket) throws away the fact that
Vel'Koz bot in Emerald and Vel'Koz bot in Master+ are mostly the same pick.
Here d[champ, role] is learned from every bracket's games, and a thin
Master+ cell moves away from it only as far as its own games justify (sd_cell).

No playrate term: on real data its slope came out positive (rare picks win
less), so "strength at typical playrate" inflated every rare pick. Until a
mastery-based correction exists, the shrunk winrate itself is the estimate.

Fit = MAP via L-BFGS, uncertainty = Laplace (inverse Hessian at the mode), as in model.py.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from scipy import optimize, sparse
from scipy.special import expit


def archetype_of(archetypes: dict, champion: str, role: str) -> str:
    """Archetypes may be per role, keyed (champion, role), with plain champion keys as fallback."""
    return archetypes.get((champion, role)) or archetypes.get(champion, "Unknown")


@dataclass
class PooledPriors:
    sd_base: float = 1.0          # role x bracket intercepts (weak)
    sd_champ: float = 0.15
    sd_champ_bracket: float = 0.05
    sd_arch_role: float = 0.15
    sd_champ_role: float = 0.10
    # champ x role x bracket deviation from the shared pick strength. 0.02 had the best
    # held-out fit of 0.01-0.20 on 16.22-16.23 data (scripts/backtest_brackets.py).
    sd_cell: float = 0.02


# term name -> (key function on (champ, role, bracket, archetype), prior attribute)
TERMS = {
    "base": (lambda c, r, b, a: (r, b), "sd_base"),
    "champ": (lambda c, r, b, a: c, "sd_champ"),
    "champ_bracket": (lambda c, r, b, a: (c, b), "sd_champ_bracket"),
    "arch_role": (lambda c, r, b, a: (a, r), "sd_arch_role"),
    "champ_role": (lambda c, r, b, a: (c, r), "sd_champ_role"),
    "cell": (lambda c, r, b, a: (c, r, b), "sd_cell"),
}


@dataclass
class PooledModel:
    params: np.ndarray
    cov: np.ndarray
    index: dict[str, dict] = field(repr=False)
    archetypes: dict[str, str] = field(repr=False)
    priors: PooledPriors = field(repr=False)

    def strength(self, champion: str, role: str, bracket: str, z: float = 1.645) -> dict:
        """Winrate of the pick in that bracket, with a (default 90%) interval.
        Terms never seen in training sit at their prior mean 0 and add their prior variance."""
        a = archetype_of(self.archetypes, champion, role)
        cols, extra_var = [], 0.0
        for name, (key, sd_attr) in TERMS.items():
            k = key(champion, role, bracket, a)
            if k in self.index[name]:
                cols.append(self.index[name][k])
            elif name != "base":
                extra_var += getattr(self.priors, sd_attr) ** 2
            else:
                raise KeyError(f"no baseline for role {role!r} in bracket {bracket!r}")
        eta = float(self.params[cols].sum())
        sd = float(np.sqrt(max(self.cov[np.ix_(cols, cols)].sum() + extra_var, 0.0)))
        return {"wr": expit(eta), "lo": expit(eta - z * sd), "hi": expit(eta + z * sd),
                "logit": eta, "logit_sd": sd}

    def predict(self, df: pd.DataFrame) -> np.ndarray:
        """Point winrates for rows with champion, role, bracket (no intervals; fast)."""
        out = np.empty(len(df))
        for i, (c, r, b) in enumerate(zip(df.champion, df.role, df.bracket)):
            a = archetype_of(self.archetypes, c, r)
            eta = 0.0
            for name, (key, _) in TERMS.items():
                j = self.index[name].get(key(c, r, b, a))
                if j is not None:
                    eta += self.params[j]
            out[i] = expit(eta)
        return out


def fit_pooled(df: pd.DataFrame, archetypes: dict[str, str],
               priors: PooledPriors | None = None, with_cov: bool = True) -> PooledModel:
    """df needs columns: champion, role, bracket, games, wins (rows may repeat a key,
    e.g. one per patch; games and wins may be fractional after a design-effect deflation)."""
    priors = priors or PooledPriors()
    keys = [(c, r, b, archetype_of(archetypes, c, r)) for c, r, b in zip(df.champion, df.role, df.bracket)]
    index: dict[str, dict] = {name: {} for name in TERMS}
    prior_sd: list[float] = []
    rows, cols = [], []
    for i, k4 in enumerate(keys):
        for name, (key, sd_attr) in TERMS.items():
            k = key(*k4)
            j = index[name].get(k)
            if j is None:
                j = index[name][k] = len(prior_sd)
                prior_sd.append(getattr(priors, sd_attr))
            rows.append(i)
            cols.append(j)
    P = len(prior_sd)
    X = sparse.csr_matrix((np.ones(len(rows)), (rows, cols)), shape=(len(df), P))
    prec = 1.0 / np.asarray(prior_sd) ** 2
    n = df.games.to_numpy(float)
    k = df.wins.to_numpy(float)

    def nlp(theta):
        eta = X @ theta
        ll = k * eta - n * np.logaddexp(0.0, eta)
        grad = X.T @ (k - n * expit(eta)) - prec * theta
        return -(ll.sum() - 0.5 * np.sum(prec * theta ** 2)), -grad

    res = optimize.minimize(nlp, np.zeros(P), jac=True, method="L-BFGS-B",
                            options={"maxiter": 10000})
    theta = res.x
    cov = np.empty((0, 0))
    if with_cov:
        p = expit(X @ theta)
        H = (X.T @ sparse.diags(n * p * (1 - p)) @ X).toarray() + np.diag(prec)
        cov = np.linalg.inv(H)
    return PooledModel(theta, cov, index, archetypes, priors)
