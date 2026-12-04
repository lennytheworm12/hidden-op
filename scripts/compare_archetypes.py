"""Which archetype map makes the pooled model predict held-out games best?

    python scripts/compare_archetypes.py --cache results/cr-2026-12-04.pkl

Same splits and score as scripts/backtest_brackets.py (log-likelihood gain over
the role x bracket average, nats per 1,000 held-out games). Archetype maps:
  none              no archetype pooling (one group for everyone)
  ddragon           Riot's primary class tag (the current default)
  ml_classes        Machine LoLing's Season 16 per-role classes where they list the
                    pick, Riot tag otherwise (off-role picks, unclassed top laners)
  ml_carry_over     as ml_classes, but an off-role pick takes the champion's class
                    from the role they list it in (Vel'Koz bot -> "True Mage" in bot)
"""
import argparse
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from backtest_brackets import BRACKET, KEYS, cells, loglik  # noqa: E402
from hiddenop.archetypes import load_archetypes, load_role_classes  # noqa: E402
from hiddenop.pooled import fit_pooled  # noqa: E402

CLASSES = Path(__file__).resolve().parents[1] / "hiddenop" / "classes" / "machineloling_s16.csv"


def archetype_maps(d: pd.DataFrame) -> dict[str, dict]:
    tags = load_archetypes()
    ml = load_role_classes(CLASSES, tags)
    carry = dict(ml)
    listed = pd.read_csv(CLASSES, comment="#")
    games = d.groupby(["champion", "role"]).games.sum()
    # A champion listed in several roles carries over the class of its most-played listed role.
    home = {}
    for c, g in listed.groupby("champion"):
        g = g.assign(n=[games.get((c, r), 0) for r in g.role]).sort_values("n", ascending=False)
        home[c] = f"{g.role.iat[0]}:{g['class'].iat[0]}"
    for c, r in games.index:
        if (c, r) not in ml and c in home:
            carry[(c, r)] = home[c]
    return {"none": {c: "All" for c in tags}, "ddragon": tags, "ml_classes": ml, "ml_carry_over": carry}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", required=True)
    ap.add_argument("--out", default="results/compare_archetypes.csv")
    args = ap.parse_args()
    d = pd.read_pickle(args.cache)
    d["bracket"] = d.tier.map(BRACKET).fillna(d.tier)
    bucket = d.puuid.map(lambda s: zlib.crc32(s.encode()) % 100)
    maps = archetype_maps(d)
    splits = {
        "patch 16.22->16.23": (d[d.patch == "16.22"], d[d.patch == "16.23"]),
        "patch, 20% of train": (d[(d.patch == "16.22") & (bucket < 20)], d[d.patch == "16.23"]),
        "players 50/50": (d[bucket < 50], d[bucket >= 50]),
        "players, 10% vs 50%": (d[bucket < 10], d[bucket >= 50]),
    }
    rows = []
    for name, (tr, te) in splits.items():
        tr, te = cells(tr), cells(te)
        te = te.merge(tr[KEYS + ["pickrate"]].rename(columns={"pickrate": "train_pr"}), on=KEYS, how="left")
        te["train_pr"] = te.train_pr.fillna(0.0)
        base = tr.groupby(["role", "bracket"]).apply(lambda g: g.wins.sum() / g.games.sum())
        ll0 = loglik(te.set_index(["role", "bracket"]).index.map(base).to_numpy(float), te)
        masks = {"all": np.ones(len(te), bool), "rare": (te.train_pr < 0.01).to_numpy()}
        for map_name, arch in maps.items():
            gain = loglik(fit_pooled(tr, arch, with_cov=False).predict(te), te) - ll0
            r = {"split": name, "archetypes": map_name}
            for label, m in masks.items():
                r[label] = 1000 * gain[m].sum() / te.games[m].sum()
            rows.append(r)
            print(r, flush=True)
    out = pd.DataFrame(rows)
    out.to_csv(args.out, index=False)
    print(out.pivot(index="archetypes", columns="split", values=["all", "rare"]).round(3).to_string())


if __name__ == "__main__":
    main()
