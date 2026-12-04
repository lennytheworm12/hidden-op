"""Held-out comparison of winrate estimators, per rank bracket.

    python scripts/backtest_brackets.py --cache results/cr-2026-12-04.pkl

Uses the player-level extract written by scripts/bracket_scores.py. Two splits:
  patch    train on 16.22, predict 16.23 (the next patch, the real use case)
  players  train on half the players, predict the other half's games
           (same patch, but no player appears on both sides, so one-tricks
           can't carry a cell from train into test)
Each split is also run with the training set cut to 20%, to mimic thin samples.

Score = held-out log-likelihood gain over the role x bracket baseline, in
nats per 1,000 test games (higher is better), overall and on rare picks
(train pickrate under 1%). Then a flag test: picks each method calls strong and
rare on train, and how they actually did on test.
"""
import argparse
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from hiddenop.aggregate import add_playrate  # noqa: E402
from hiddenop.archetypes import load_archetypes  # noqa: E402
from hiddenop.model import Priors, fit  # noqa: E402
from hiddenop.pooled import PooledPriors, fit_pooled  # noqa: E402

BRACKET = {"CHALLENGER": "MASTER+", "GRANDMASTER": "MASTER+", "MASTER": "MASTER+"}
KEYS = ["champion", "role", "bracket"]
SD_CELL_GRID = [0.01, 0.02, 0.05, 0.10]
SD_FLAG = 0.02  # pooled variant used for the flag test (best held-out fit)


def cells(d: pd.DataFrame) -> pd.DataFrame:
    t = d.groupby(KEYS, as_index=False)[["games", "wins"]].sum()
    t["pickrate"] = t.games / t.groupby(["role", "bracket"]).games.transform("sum")
    return t


def eb_beta_binomial(train: pd.DataFrame, test: pd.DataFrame) -> np.ndarray:
    out = np.empty(len(test))
    for (r, b), g in train.groupby(["role", "bracket"]):
        mu = g.wins.sum() / g.games.sum()
        var_obs = np.average((g.wins / g.games - mu) ** 2, weights=g.games)
        var_noise = np.average(mu * (1 - mu) / g.games, weights=g.games)
        m = mu * (1 - mu) / max(var_obs - var_noise, 1e-6) - 1
        mask = ((test.role == r) & (test.bracket == b)).to_numpy()
        j = test[mask].merge(g, on=KEYS, how="left", suffixes=("", "_tr")).fillna({"wins_tr": 0, "games_tr": 0})
        out[mask] = (j.wins_tr + m * mu) / (j.games_tr + m)
    return out


def estimators(train: pd.DataFrame, test: pd.DataFrame, arch: dict) -> dict[str, tuple[np.ndarray, np.ndarray | None]]:
    """name -> (point winrate per test row, (90% lower bound, point winrate) per train row or None)."""
    base = train.groupby(["role", "bracket"]).apply(lambda g: g.wins.sum() / g.games.sum())
    base_te = test.set_index(["role", "bracket"]).index.map(base).to_numpy(float)
    j = test.merge(train, on=KEYS, how="left", suffixes=("", "_tr")).fillna({"wins_tr": 0, "games_tr": 0})
    out = {"baseline": (base_te, None),
           "raw": (((j.wins_tr + base_te) / (j.games_tr + 1)).to_numpy(), None),
           "eb_per_bracket": (eb_beta_binomial(train, test), None)}

    sep_te, sep_lo, sep_wr = np.empty(len(test)), np.empty(len(train)), np.empty(len(train))
    for b, g in train.groupby("bracket"):
        m = fit(add_playrate(g.assign(patch="x")), arch, priors=Priors(sd_beta=1e-4))
        mt = (test.bracket == b).to_numpy()
        sep_te[mt] = [m.strength(c, r)["wr"] for c, r in zip(test.champion[mt], test.role[mt])]
        ms = (train.bracket == b).to_numpy()
        st = [m.strength(c, r) for c, r in zip(train.champion[ms], train.role[ms])]
        sep_lo[ms], sep_wr[ms] = [x["lo"] for x in st], [x["wr"] for x in st]
    out["hier_per_bracket"] = (sep_te, (sep_lo, sep_wr))

    for sd in SD_CELL_GRID:
        m = fit_pooled(train, arch, priors=PooledPriors(sd_cell=sd), with_cov=(sd == SD_FLAG))
        tr = None
        if sd == SD_FLAG:
            st = [m.strength(c, r, b) for c, r, b in zip(train.champion, train.role, train.bracket)]
            tr = (np.array([x["lo"] for x in st]), np.array([x["wr"] for x in st]))
        out[f"pooled_sd{sd:.2f}"] = (m.predict(test), tr)
    return out


def loglik(p: np.ndarray, test: pd.DataFrame) -> np.ndarray:
    p = np.clip(p, 1e-4, 1 - 1e-4)
    return (test.wins * np.log(p) + (test.games - test.wins) * np.log1p(-p)).to_numpy()


def evaluate(name: str, train: pd.DataFrame, test: pd.DataFrame, arch: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    test = test.merge(train[KEYS + ["pickrate"]].rename(columns={"pickrate": "train_pr"}), on=KEYS, how="left")
    test["train_pr"] = test.train_pr.fillna(0.0)
    est = estimators(train, test, arch)
    ll0 = loglik(est["baseline"][0], test)
    rows = []
    for meth, (p, _) in est.items():
        gain = loglik(p, test) - ll0
        r = {"split": name, "method": meth}
        for label, mask in [("all", np.ones(len(test), bool)), ("rare", (test.train_pr < 0.01).to_numpy())]:
            r[label] = 1000 * gain[mask].sum() / test.games[mask].sum()
            for b in ["EMERALD", "DIAMOND", "MASTER+"]:
                mb = mask & (test.bracket == b).to_numpy()
                r[f"{label}_{b}"] = 1000 * gain[mb].sum() / test.games[mb].sum()
        rows.append(r)

    flags = []
    rare = train.pickrate < 0.01
    raw_wr = (train.wins / train.games).to_numpy()
    candidates = {"naive (raw>53%, >=30 games)": ((rare & (train.games >= 30)).to_numpy() & (raw_wr > 0.53), raw_wr)}
    for meth, (_, tr) in est.items():
        if tr is not None:
            candidates[meth] = (rare.to_numpy() & (tr[0] > 0.5), tr[1])
    for meth, (mask, point) in candidates.items():
        picked = train[mask]
        jt = test.merge(picked[KEYS], on=KEYS)
        flags.append({"split": name, "method": meth, "flagged": len(picked),
                      "train_wr": picked.wins.sum() / max(picked.games.sum(), 1),
                      "predicted_wr": np.average(point[mask], weights=picked.games) if len(picked) else np.nan,
                      "test_wr": jt.wins.sum() / max(jt.games.sum(), 1), "test_games": int(jt.games.sum())})
    return pd.DataFrame(rows), pd.DataFrame(flags)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", required=True, help="player-level extract from bracket_scores.py")
    ap.add_argument("--out", default="results/backtest_brackets.csv")
    args = ap.parse_args()
    d = pd.read_pickle(args.cache)
    d["bracket"] = d.tier.map(BRACKET).fillna(d.tier)
    # Stable per-player bucket 0..99, so splits are reproducible across runs.
    bucket = d.puuid.map(lambda s: zlib.crc32(s.encode()) % 100)
    arch = load_archetypes()

    splits = {
        "patch 16.22->16.23": (d[d.patch == "16.22"], d[d.patch == "16.23"]),
        "patch, 20% of train": (d[(d.patch == "16.22") & (bucket < 20)], d[d.patch == "16.23"]),
        "players 50/50": (d[bucket < 50], d[bucket >= 50]),
        "players, 10% vs 50%": (d[bucket < 10], d[bucket >= 50]),
    }
    scores, flags = [], []
    for name, (tr, te) in splits.items():
        print(f"{name}: train {int(tr.games.sum()):,} / test {int(te.games.sum()):,} player-games", flush=True)
        s, f = evaluate(name, cells(tr), cells(te), arch)
        scores.append(s)
        flags.append(f)
    scores, flags = pd.concat(scores), pd.concat(flags)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    scores.to_csv(args.out, index=False)
    flags.to_csv(Path(args.out).with_name("backtest_flags.csv"), index=False)
    pd.set_option("display.width", 250)
    print("\nLog-likelihood gain over role x bracket baseline, nats per 1,000 test games (higher is better):")
    print(scores.round(2).to_string(index=False))
    print("\nFlag test (rare picks called strong on train; how they did on test):")
    print(flags.round(4).to_string(index=False))


if __name__ == "__main__":
    main()
