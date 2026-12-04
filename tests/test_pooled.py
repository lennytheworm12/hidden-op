"""Cross-bracket pooling on a synthetic world: does a thin bracket borrow from the others?"""
import numpy as np
import pandas as pd
import pytest
from scipy.special import expit, logit

from hiddenop.aggregate import add_playrate
from hiddenop.model import Priors, fit
from hiddenop.pooled import PooledPriors, fit_pooled

ROLES = ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
BRACKETS = {"EMERALD": 400_000, "DIAMOND": 400_000, "MASTER+": 40_000}  # games per role


@pytest.fixture(scope="module")
def world():
    rng = np.random.default_rng(7)
    champs = [f"C{i:02d}" for i in range(60)]
    arch = {c: ["Mage", "Fighter", "Tank"][i % 3] for i, c in enumerate(champs)}
    pick = {(c, r): rng.normal(0, 0.15) for c in champs for r in ROLES}
    pop = {(c, r): rng.normal(0, 1.5) for c in champs for r in ROLES}
    truth, rows = {}, []
    for b, n_role in BRACKETS.items():
        for r in ROLES:
            w = np.array([np.exp(pop[(c, r)]) for c in champs])
            games = rng.multinomial(n_role, w / w.sum())
            for c, g in zip(champs, games):
                t = pick[(c, r)] + rng.normal(0, 0.03)  # small real bracket differences
                truth[(c, r, b)] = t
                if g:
                    rows.append({"champion": c, "role": r, "bracket": b, "patch": "16.1",
                                 "games": g, "wins": rng.binomial(g, expit(t))})
    return pd.DataFrame(rows), truth, arch


def _rmse(est, truth_logit):
    return float(np.sqrt(np.mean((logit(est) - truth_logit) ** 2)))


def test_pooling_beats_separate_fits_on_thin_bracket(world):
    df, truth, arch = world
    pooled = fit_pooled(df, arch, with_cov=False)
    thin = df[df.bracket == "MASTER+"]
    sep = fit(add_playrate(thin), arch, priors=Priors(sd_beta=1e-4))
    t = np.array([truth[k] for k in zip(thin.champion, thin.role, thin.bracket)])
    e_pooled = _rmse(pooled.predict(thin), t)
    e_sep = _rmse(np.array([sep.strength(c, r)["wr"] for c, r in zip(thin.champion, thin.role)]), t)
    e_raw = _rmse(((thin.wins + 0.5) / (thin.games + 1)).to_numpy(), t)
    assert e_pooled < 0.8 * e_sep < e_raw


def test_unseen_cell_gets_wider_interval(world):
    df, _, arch = world
    dropped = df[~((df.champion == "C00") & (df.role == "TOP") & (df.bracket == "MASTER+"))]
    m = fit_pooled(dropped, arch, priors=PooledPriors())
    seen, unseen = m.strength("C00", "TOP", "DIAMOND"), m.strength("C00", "TOP", "MASTER+")
    assert unseen["logit_sd"] > seen["logit_sd"]
    assert abs(unseen["logit"] - seen["logit"]) < 0.1  # falls back to the shared pick strength
