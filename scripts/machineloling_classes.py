"""Rebuild Machine LoLing's per-role champion classes from our matches and compare.

    python scripts/machineloling_classes.py --games results/games-2026-12-04.pkl

Their recipe (Season 16 class encyclopedia), as far as the post states it:
  - per role, each champion's profile = WR-corrected matchup deltas against every
    enemy (champion, role) plus synergy deltas with every ally (champion, role),
  - deltas shrunk with empirical Bayes, opponents/partners under 0.5% pick rate dropped,
  - similarity = Pearson correlation of profiles, grouped with Ward clustering.
Unstated details filled in here: "WR-corrected" = observed wins minus what the two
champions' overall winrates predict (additive in logits); EB = shrink each delta by
n / (n + k) with k from the method of moments per role pair; Ward runs on
row-standardized profiles, whose squared Euclidean distance is 2d(1 - Pearson r).
Skipped: their PCA step that removes damage type from synergies (not specified).

Output: per role, adjusted Rand index between our clusters (cut at their number of
classes) and their published classes, next to the ARI of Riot's class tags and of
random labels, plus the champion-by-champion table.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from scipy.cluster.hierarchy import fcluster, linkage  # noqa: E402
from scipy.special import expit, logit  # noqa: E402

from hiddenop.archetypes import load_archetypes  # noqa: E402

ROLES = ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
CLASSES = Path(__file__).resolve().parents[1] / "hiddenop" / "classes" / "machineloling_s16.csv"


def to_arrays(g: pd.DataFrame):
    """Matches with a full 5-role lineup per side -> champ codes [m, side, role], side wins [m, side]."""
    g = g[g.role.isin(ROLES)].copy()
    g["side"] = g.win  # teammates share a result, so the result labels the side
    g["r"] = g.role.astype(str).map({r: i for i, r in enumerate(ROLES)})
    ok = g.groupby(["match_id", "side"], observed=True).r.agg(["nunique", "size"])
    full = ok[(ok["nunique"] == 5) & (ok["size"] == 5)].reset_index()
    full = full.groupby("match_id", observed=True).side.nunique()
    g = g[g.match_id.isin(full[full == 2].index)]
    champs = sorted(g.champion.astype(str).unique())
    g["c"] = g.champion.astype(str).map({c: i for i, c in enumerate(champs)})
    m = g.match_id.cat.remove_unused_categories().cat.codes.to_numpy()
    C = np.full((m.max() + 1, 2, 5), -1, np.int32)
    C[m, g.side.to_numpy(), g.r.to_numpy()] = g.c.to_numpy()
    W = np.tile(np.array([0, 1], np.int8), (len(C), 1))
    return C, W, champs


def profiles(C, W, nc: int, min_pickrate: float):
    """Shrunk matchup and synergy deltas per (role, champion); returns {role: (champ ids, matrix)}."""
    n_slot = np.zeros((5, nc))
    w_slot = np.zeros((5, nc))
    for s in (0, 1):
        for r in range(5):
            np.add.at(n_slot[r], C[:, s, r], 1)
            np.add.at(w_slot[r], C[:, s, r], W[:, s])
    wr = (w_slot + 1) / (n_slot + 2)
    pr = n_slot / n_slot.sum(axis=1, keepdims=True)
    keep = pr >= min_pickrate  # partner/opponent slots that enter the profile
    out = {}
    for R in range(5):
        focal = np.flatnonzero(keep[R])
        blocks = []
        for R2 in range(5):
            for kind in ("vs", "with"):
                if kind == "with" and R2 == R:
                    continue
                n = np.zeros((nc, nc))
                k = np.zeros((nc, nc))
                for s in (0, 1):
                    other = 1 - s if kind == "vs" else s
                    a, b = C[:, s, R], C[:, other, R2]
                    np.add.at(n, (a, b), 1)
                    np.add.at(k, (a, b), W[:, s])
                cols = np.flatnonzero(keep[R2])
                n, k = n[np.ix_(focal, cols)], k[np.ix_(focal, cols)]
                sign = -1 if kind == "vs" else 1
                p_exp = expit(logit(wr[R, focal])[:, None] + sign * logit(wr[R2, cols])[None, :])
                resid = k - n * p_exp
                # Method-of-moments prior variance of the true delta for this role pair.
                m = n > 0
                var_true = max(np.sum(resid[m] ** 2 - n[m] * p_exp[m] * (1 - p_exp[m])) / np.sum(n[m] ** 2), 1e-8)
                shrink_k = np.mean(p_exp * (1 - p_exp)) / var_true
                blocks.append(resid / (n + shrink_k))
        out[ROLES[R]] = (focal, np.hstack(blocks))
    return out


def adjusted_rand_score(a, b) -> float:
    """Agreement of two labelings, 0 = chance, 1 = identical (Hubert & Arabie)."""
    _, ai = np.unique(np.asarray(a), return_inverse=True)
    _, bi = np.unique(np.asarray(b), return_inverse=True)
    t = np.zeros((ai.max() + 1, bi.max() + 1))
    np.add.at(t, (ai, bi), 1)

    def pairs(x):
        return (x * (x - 1) / 2).sum()

    idx, ra, rb = pairs(t), pairs(t.sum(1)), pairs(t.sum(0))
    expected = ra * rb / pairs(np.array([len(ai)]))
    top = (ra + rb) / 2
    return float((idx - expected) / (top - expected)) if top != expected else 1.0


def ward_labels(X: np.ndarray, k: int) -> np.ndarray:
    Z = (X - X.mean(axis=1, keepdims=True)) / X.std(axis=1, keepdims=True)
    return fcluster(linkage(Z, method="ward"), k, criterion="maxclust")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--games", required=True, help="match-level extract (match_id, tier, patch, champion, role, win)")
    ap.add_argument("--tiers", default="DIAMOND,MASTER,GRANDMASTER,CHALLENGER", help="their data was Diamond+")
    ap.add_argument("--min-pickrate", type=float, default=0.005)
    ap.add_argument("--out", default="results/machineloling_classes.csv")
    args = ap.parse_args()

    g = pd.read_pickle(args.games)
    g = g[g.tier.astype(str).isin(args.tiers.split(","))]
    C, W, champs = to_arrays(g)
    print(f"{len(C):,} matches with full lineups")
    prof = profiles(C, W, len(champs), args.min_pickrate)
    # Split-half stability: cluster each half of the matches on its own. If our own two
    # halves disagree, the data can't pin the classes down at this sample size.
    half = np.arange(len(C)) % 2 == 0
    halves = [profiles(C[h], W[h], len(champs), args.min_pickrate) for h in (half, ~half)]
    theirs = pd.read_csv(CLASSES, comment="#")
    tags = load_archetypes()
    rng = np.random.default_rng(0)
    rows, summary = [], []
    for role, (ids, X) in prof.items():
        t = theirs[theirs.role == role].set_index("champion")["class"]
        if t.nunique() < 3:
            continue  # top: they published only two partial classes
        names = [champs[i] for i in ids]
        both = [i for i, c in enumerate(names) if c in t.index]
        k = t.nunique()
        ours = ward_labels(X[both], k)
        truth = t.loc[[names[i] for i in both]].to_numpy()
        tag = [tags.get(names[i], "?") for i in both]
        pos = [[list(hp[role][0]).index(ids[i]) if ids[i] in hp[role][0] else None for i in both] for hp in halves]
        ok = [j for j in range(len(both)) if pos[0][j] is not None and pos[1][j] is not None]
        h_lab = [ward_labels(hp[role][1][[p[j] for j in ok]], k) for hp, p in zip(halves, pos)]
        null = np.mean([adjusted_rand_score(truth, rng.permutation(ours)) for _ in range(200)])
        summary.append({"role": role, "champions": len(both), "k": k,
                        "ari_ours_vs_theirs": adjusted_rand_score(truth, ours),
                        "ari_riot_tags_vs_theirs": adjusted_rand_score(truth, tag), "ari_random": null,
                        "ari_our_half_vs_half": adjusted_rand_score(*h_lab)})
        rows += [{"role": role, "champion": names[i], "their_class": truth[j], "our_cluster": ours[j],
                  "riot_tag": tag[j]} for j, i in enumerate(both)]
    pd.DataFrame(rows).to_csv(args.out, index=False)
    pd.set_option("display.width", 200)
    print(pd.DataFrame(summary).round(3).to_string(index=False))
    det = pd.DataFrame(rows)
    for role, d in det.groupby("role"):
        print(f"\n{role}: our cluster -> champions (their class)")
        for cl, dd in d.groupby("our_cluster"):
            print(f"  {cl}: " + ", ".join(f"{c} ({k})" for c, k in zip(dd.champion, dd.their_class)))


if __name__ == "__main__":
    main()
