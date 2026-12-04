"""Shrunk champion x role winrates per rank bracket, safe to run while collecting.

    python scripts/bracket_scores.py                      # reads data/hiddenop.db read-only
    python scripts/bracket_scores.py --cache results/cr.pkl   # reuse an earlier extract

Reads the live DB through a read-only connection (WAL readers don't block the
collectors) and pulls one player-level aggregate: games and wins per
champion, role, patch, tier, platform and player. Everything else runs on that.

Per bracket (MASTER+, DIAMOND, EMERALD) it reports:
  shr_wr / shr_lo / shr_hi  hierarchical model with the playrate term switched off:
                            the shrunk winrate with a 90% interval. Primary column.
  adj_wr / adj_lo           same model with the playrate term on, strength read at
                            the role's typical playrate (the v1 "adj_wr").
  pool_wr / pool_lo / pool_hi  one model over all brackets (hiddenop/pooled.py): the
                            pick's strength is shared and each bracket deviates a little.
                            Best held-out fit in scripts/backtest_brackets.py; candidates
                            are ranked by pool_lo.
  eb_wr                     plain beta-binomial empirical Bayes within the role, as
                            a cross-check that needs no archetype pooling.
Counts going into the model are divided by a per-cell design effect
1 + rho * (sum n_i^2 / n - 1), rho = intra-player correlation of results, so a
cell carried by a few grinders doesn't count as a big independent sample.
"""
import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from hiddenop.aggregate import add_playrate  # noqa: E402
from hiddenop.archetypes import load_archetypes  # noqa: E402
from hiddenop.model import Priors, fit  # noqa: E402
from hiddenop.pooled import fit_pooled  # noqa: E402

BRACKET = {"CHALLENGER": "MASTER+", "GRANDMASTER": "MASTER+", "MASTER": "MASTER+"}


def extract(db: str) -> pd.DataFrame:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=120)
    q = """SELECT p.champion, p.role, m.patch, m.tier, m.platform, p.puuid,
                  COUNT(*) AS games, SUM(p.win) AS wins
           FROM participants p JOIN matches m USING (match_id) WHERE p.role != ''
           GROUP BY p.champion, p.role, m.patch, m.tier, m.platform, p.puuid"""
    try:
        return pd.read_sql_query(q, con)
    finally:
        con.close()


def player_clustering(d: pd.DataFrame) -> tuple[float, pd.DataFrame]:
    """Global intra-player correlation and per-cell design effect, players, top-player share."""
    pl = d.groupby(["bracket", "champion", "role", "puuid"], as_index=False)[["games", "wins"]].sum()
    keys = ["bracket", "champion", "role"]
    cell = pl.groupby(keys).agg(n=("games", "sum"), k=("wins", "sum"), players=("puuid", "size"),
                                topn=("games", "max")).reset_index()
    cell["sumsq"] = pl.assign(sq=pl.games ** 2).groupby(keys).sq.sum().to_numpy()
    pl = pl.merge(cell[keys + ["n", "k"]], on=keys)
    p = pl.k / pl.n
    # Moment estimator: excess of per-player squared residuals over binomial variance.
    excess = ((pl.wins - pl.games * p) ** 2).sum() - (pl.games * p * (1 - p)).sum()
    rho = max(excess / (pl.games * (pl.games - 1) * p * (1 - p)).sum(), 0.0)
    cell["deff"] = 1 + rho * (cell.sumsq / cell.n - 1)
    cell["top_share"] = cell.topn / cell.n
    return rho, cell


def beta_binomial_eb(agg: pd.DataFrame) -> pd.Series:
    """Shrink each cell toward its role's mean with a method-of-moments Beta prior."""
    out = pd.Series(index=agg.index, dtype=float)
    for _, g in agg.groupby("role"):
        mu = g.wins.sum() / g.games.sum()
        var_obs = np.average((g.wins / g.games - mu) ** 2, weights=g.games)
        var_noise = np.average(mu * (1 - mu) / g.games, weights=g.games)
        m = mu * (1 - mu) / max(var_obs - var_noise, 1e-6) - 1
        out[g.index] = (g.wins + m * mu) / (g.games + m)
    return out


def score_bracket(db: pd.DataFrame, cell: pd.DataFrame, arch: dict) -> pd.DataFrame:
    t = add_playrate(db.groupby(["champion", "role", "patch"], as_index=False)[["games", "wins"]].sum())
    c = cell.set_index(["champion", "role"])
    deff = t.set_index(["champion", "role"]).index.map(c.deff).to_numpy()
    te = t.assign(games=t.games / deff, wins=t.wins / deff)
    m_adj = fit(te, arch)
    m_shr = fit(te, arch, priors=Priors(sd_beta=1e-4))  # playrate term pinned at 0

    agg = t.groupby(["champion", "role"], as_index=False)[["games", "wins"]].sum()
    agg["pickrate"] = agg.games / agg.groupby("role").games.transform("sum")
    agg["raw_wr"] = agg.wins / agg.games
    agg["eb_wr"] = beta_binomial_eb(agg)
    rows = []
    for r in agg.itertuples():
        s, a, cc = m_shr.strength(r.champion, r.role), m_adj.strength(r.champion, r.role), c.loc[(r.champion, r.role)]
        rows.append({"shr_wr": s["wr"], "shr_lo": s["lo"], "shr_hi": s["hi"],
                     "adj_wr": a["wr"], "adj_lo": a["lo"], "players": int(cc.players),
                     "top_share": cc.top_share, "deff": cc.deff})
    out = pd.concat([agg.drop(columns="wins"), pd.DataFrame(rows)], axis=1)
    beta = m_adj.params[m_adj.index["beta"]["playrate"]]
    print(f"{db.bracket.iat[0]}: {int(agg.games.sum()):,} player-games, playrate slope beta={beta:+.3f}")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/hiddenop.db")
    ap.add_argument("--cache", default=None, help="pickle of the extract; written if missing")
    ap.add_argument("--max-pickrate", type=float, default=0.01)
    ap.add_argument("--out", default="results/bracket_scores.csv")
    args = ap.parse_args()

    if args.cache and Path(args.cache).exists():
        d = pd.read_pickle(args.cache)
    else:
        d = extract(args.db)
        if args.cache:
            Path(args.cache).parent.mkdir(parents=True, exist_ok=True)
            d.to_pickle(args.cache)
    d["bracket"] = d.tier.map(BRACKET).fillna(d.tier)

    rho, cell = player_clustering(d)
    print(f"intra-player correlation rho={rho:.4f}")
    arch = load_archetypes()
    res = pd.concat([score_bracket(g, cell[cell.bracket == b], arch).assign(bracket=b)
                     for b, g in d.groupby("bracket")], ignore_index=True)
    res = res.merge(cell[["bracket", "champion", "role", "deff"]].rename(columns={"deff": "_deff"}),
                    on=["bracket", "champion", "role"])
    pooled = fit_pooled(res.assign(games=res.games / res._deff, wins=res.raw_wr * res.games / res._deff), arch)
    st = [pooled.strength(c, r, b) for c, r, b in zip(res.champion, res.role, res.bracket)]
    res["pool_wr"], res["pool_lo"], res["pool_hi"] = ([x[k] for x in st] for k in ("wr", "lo", "hi"))
    res = res.drop(columns="_deff")
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    res.to_csv(args.out, index=False)

    pd.set_option("display.width", 200)
    cols = ["champion", "role", "games", "players", "top_share", "pickrate",
            "raw_wr", "shr_wr", "pool_wr", "pool_lo"]
    for b, g in res.groupby("bracket"):
        hits = g[(g.pickrate < args.max_pickrate) & (g.pool_lo > 0.5)].sort_values("pool_lo", ascending=False)
        print(f"\n== {b}: {len(hits)} picks under {args.max_pickrate:.0%} pickrate with 90% interval above 50%")
        print(hits[cols].head(20).round(4).to_string(index=False))
    print(f"\nFull table -> {args.out}")


if __name__ == "__main__":
    main()
