
"""
SENG 533 Group 7 - TeaStore performance evaluation
Reproduces every number, table and figure in the final report from the raw
measurement files in the project repository.

Usage:
    python analyze.py --repo path/to/seng533-final-project-main --out results

Inputs  (inside --repo):
    machineB_results/*.jtl        JMeter result files (one row per HTTP sample)
    machineB_results/bcpu_*.csv   typeperf CPU of the load generator (Machine B)
    machineA_results/stats_*.csv  docker stats log of the TeaStore host (Machine A)

Outputs (inside --out):
    run_summary.csv               one row per run (full-run and steady-state metrics)
    capacity_table.csv            Table 3  (capacity sweep, per user level)
    replication_table.csv         Table 4  (replication vs. same-period reference)
    cpu_by_container.csv          mean CPU % per container and user level
    transactions_50u.csv          per-transaction response times at 50 users
    errors.csv                    failed samples by label and response code
    summary.txt                   the headline numbers quoted in the report

"""
import argparse
import glob
import os
import re

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy import stats

TZ = "America/Mexico_City"          # time zone of both laptops (typeperf header)
WARMUP_AFTER_RAMP_S = 30            # extra warm-up discarded after the ramp-up
FAST_SLOW_THRESHOLD_MS = 19.5       # container CPU ms / request separating the periods
EXCLUDE_PREFIXES = ("check", "sweep")   # pilot / sanity runs (5 Nov and smoke tests)
LABEL_ORDER = ["Home", "Login", "List Products", "Look at Product",
               "Add Product to Cart", "List Products with different page",
               "Add Product 2 to Cart", "Logout"]
CONTAINERS = ["webui", "persistence", "auth", "image", "recommender",
              "db", "registry", "portainer"]

plt.rcParams.update({"figure.dpi": 150, "savefig.dpi": 200, "font.size": 9,
                     "axes.grid": True, "grid.alpha": 0.3,
                     "axes.spines.top": False, "axes.spines.right": False})


# --------------------------------------------------------------------------- IO
def read_jtl(path):
    return pd.read_csv(path, usecols=["timeStamp", "elapsed", "label", "success",
                                      "responseCode", "allThreads"],
                       dtype={"responseCode": str})


def read_docker_stats(path):
    """rows: HH:MM:SS,docker-<name>-1,<cpu>%,<mem> / <limit>"""
    rows = []
    with open(path, "rb") as fh:
        for line in fh.read().decode("utf-8", errors="replace").splitlines():
            p = line.strip().split(",")
            if len(p) < 4:
                continue
            try:
                cpu = float(p[2].strip().rstrip("%"))
                h, m, s = (int(x) for x in p[0].split(":"))
            except ValueError:
                continue
            mm = re.match(r"([\d.]+)\s*(KiB|MiB|GiB|B)", p[3].strip())
            mem = np.nan
            if mm:
                mem = float(mm.group(1)) * {"B": 1 / 1048576, "KiB": 1 / 1024,
                                            "MiB": 1, "GiB": 1024}[mm.group(2)]
            name = re.sub(r"^docker-", "", p[1])
            name = re.sub(r"-\d+$", "", name)
            rows.append((h * 3600 + m * 60 + s, name, cpu, mem))
    return pd.DataFrame(rows, columns=["tod", "ctr", "cpu", "mem"])


def read_typeperf(path):
    """Spanish-locale Windows CSV (cp1252); column 2 is total CPU %."""
    vals = []
    with open(path, "rb") as fh:
        for line in fh.read().decode("cp1252", errors="replace").splitlines()[1:]:
            p = line.replace('"', "").split(",")
            if len(p) >= 2:
                try:
                    vals.append(float(p[1]))
                except ValueError:
                    pass
    return np.array(vals)


# --------------------------------------------------------------------- run level
def users_of(name):
    m = re.search(r"(\d+)u", name)
    return int(m.group(1)) if m else None


def config_of(name):
    if name.startswith("baseline"):
        return "baseline"
    if name.startswith("capacity"):
        return "capacity"
    for key, cfg in (("ref_", "reference"), ("auth2", "auth2"),
                     ("pers2", "pers2"), ("webui2", "webui2")):
        if name.startswith(key):
            return cfg
    return "other"


def analyse_run(name, repo):
    jtl_path = os.path.join(repo, "machineB_results", f"{name}.jtl")
    df = read_jtl(jtl_path)
    t0 = df.timeStamp.min()
    df["t"] = (df.timeStamp - t0) / 1000.0
    df["tc"] = (df.timeStamp + df.elapsed - t0) / 1000.0
    users = int(df.allThreads.max())
    ramp_end = df.loc[df.allThreads == users, "t"].min()
    cut = ramp_end + WARMUP_AFTER_RAMP_S
    dur = df.tc.max()
    ok = df.success.astype(str).str.lower().eq("true")
    ss = df[df.t >= cut]
    ss_ok = ok[df.t >= cut]

    rec = dict(run=name, config=config_of(name), users=users,
               start=pd.to_datetime(t0, unit="ms", utc=True).tz_convert(TZ),
               duration_s=round(dur, 1), ramp_end_s=round(ramp_end, 1), cut_s=round(cut, 1),
               samples=len(df), errors=int((~ok).sum()),
               X_full=len(df) / dur, mean_full=df.elapsed.mean(),
               p95_full=df.elapsed.quantile(.95),
               X=len(ss) / (dur - cut), mean=ss.elapsed.mean(),
               median=ss.elapsed.median(), p95=ss.elapsed.quantile(.95),
               p99=ss.elapsed.quantile(.99), err_pct=100 * (~ss_ok).mean())

    # docker stats of Machine A in the same window
    sp = os.path.join(repo, "machineA_results", f"stats_{name}.csv")
    if os.path.exists(sp):
        s = read_docker_stats(sp)
        st = rec["start"]
        s["t"] = s.tod - (st.hour * 3600 + st.minute * 60 + st.second)
        w = s[(s.t >= cut) & (s.t <= dur)]
        cpu = w.groupby("ctr").cpu.mean()
        mem = w.groupby("ctr").mem.mean()
        for c in CONTAINERS:
            rec[f"cpu_{c}"] = float(sum(cpu.get(k, 0.0) for k in cpu.index
                                        if k == c or re.fullmatch(c + r"\d", k)))
            rec[f"mem_{c}"] = float(sum(mem.get(k, 0.0) for k in mem.index
                                        if k == c or re.fullmatch(c + r"\d", k)))
        rec["cpu_lb"] = float(cpu.get("lb", 0.0))
        rec["cpu_total"] = float(cpu.sum())
        rec["mem_total_MiB"] = float(mem.sum())
        rec["cpu_ms_per_req"] = rec["cpu_total"] / 100.0 / rec["X"] * 1000.0

    bp = os.path.join(repo, "machineB_results", f"bcpu_{name}.csv")
    if os.path.exists(bp):
        v = read_typeperf(bp)
        if len(v):
            rec["gen_cpu_mean"], rec["gen_cpu_max"] = v.mean(), v.max()
    return rec


def timeline(name, repo, bucket=30):
    df = read_jtl(os.path.join(repo, "machineB_results", f"{name}.jtl"))
    t0 = df.timeStamp.min()
    t = (df.timeStamp - t0) // 1000
    return (df.groupby(t // bucket).size() / bucket).rename(name)


# ---------------------------------------------------------------------- helpers
def ci95(x):
    x = np.asarray(x, float)
    if len(x) < 2:
        return np.nan
    return stats.t.ppf(0.975, len(x) - 1) * x.std(ddof=1) / np.sqrt(len(x))


def welch(a, b):
    if len(a) < 2 or len(b) < 2:
        return np.nan
    return stats.ttest_ind(a, b, equal_var=False).pvalue


# -------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--out", default="results")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    out = lambda f: os.path.join(a.out, f)

    names = sorted(os.path.basename(f)[:-4]
                   for f in glob.glob(os.path.join(a.repo, "machineB_results", "*.jtl"))
                   if os.path.getsize(f) > 1000)
    names = [n for n in names if not n.startswith(EXCLUDE_PREFIXES)]
    runs = pd.DataFrame([analyse_run(n, a.repo) for n in names]).sort_values("start")
    runs["period"] = np.where(runs.cpu_ms_per_req < FAST_SLOW_THRESHOLD_MS, "fast", "slow")
    # the 5-user baseline is far below saturation, so its CPU cost per request is not
    # comparable with the saturated runs; do not classify it
    runs.loc[runs.config == "baseline", "period"] = "n/a"
    runs.to_csv(out("run_summary.csv"), index=False, float_format="%.3f")

    summ = []
    P = summ.append

    # ---------------------------------------------------------- capacity table
    cap = runs[runs.config.isin(["capacity"])]
    rows = []
    for u, g in cap.groupby("users"):
        rows.append(dict(users=u, runs=len(g), X=g.X.mean(), X_ci=ci95(g.X),
                         mean=g["mean"].mean(), median=g["median"].mean(),
                         p95=g.p95.mean(), p95_ci=ci95(g.p95), p99=g.p99.mean(),
                         err_pct=g.err_pct.mean(), X_full=g.X_full.mean(),
                         cpu_total=g.cpu_total.mean(),
                         cpu_ms_per_req=g.cpu_ms_per_req.mean(),
                         period=",".join(sorted(set(g.period))),
                         gen_cpu_mean=g.gen_cpu_mean.mean()))
    base = runs[runs.config == "baseline"]
    rows.insert(0, dict(users=5, runs=len(base), X=base.X.mean(), X_ci=ci95(base.X),
                        mean=base["mean"].mean(), median=base["median"].mean(),
                        p95=base.p95.mean(), p95_ci=ci95(base.p95), p99=base.p99.mean(),
                        err_pct=base.err_pct.mean(), X_full=base.X_full.mean(),
                        cpu_total=base.cpu_total.mean(),
                        cpu_ms_per_req=base.cpu_ms_per_req.mean(), period="n/a",
                        gen_cpu_mean=base.gen_cpu_mean.mean()))
    capt = pd.DataFrame(rows)
    capt.to_csv(out("capacity_table.csv"), index=False, float_format="%.2f")

    # ------------------------------------------------------ replication table
    rep = runs[(runs.users == 50) & runs.config.isin(["reference", "auth2", "pers2", "webui2"])].copy()

    tl = timeline("pers2_50u_run2", a.repo)
    straddle = "pers2_50u_run2"
    rep["note"] = np.where(rep.run == straddle, "straddles period change", "")
    clean = rep[rep.note == ""]
    rrows = []
    ref_by_period = {p: clean[(clean.config == "reference") & (clean.period == p)] for p in ("fast", "slow")}
    for cfg in ["reference", "webui2", "pers2", "auth2"]:
        for p in ("fast", "slow"):
            g = clean[(clean.config == cfg) & (clean.period == p)]
            if g.empty:
                continue
            r = ref_by_period[p]
            row = dict(config=cfg, period=p, runs=len(g), X=g.X.mean(), X_sd=g.X.std(ddof=1) if len(g) > 1 else np.nan,
                       X_ci=ci95(g.X), p95=g.p95.mean(), p95_ci=ci95(g.p95), mean=g["mean"].mean(),
                       X_full=g.X_full.mean(), cpu_ms_per_req=g.cpu_ms_per_req.mean())
            if cfg != "reference" and len(r):
                row["dX_pct"] = 100 * (g.X.mean() / r.X.mean() - 1)
                row["dP95_pct"] = 100 * (g.p95.mean() / r.p95.mean() - 1)
                row["p_X_welch"] = welch(g.X, r.X)
                row["ref_runs"] = len(r)
            rrows.append(row)
    rept = pd.DataFrame(rrows)
    rept.to_csv(out("replication_table.csv"), index=False, float_format="%.3f")

    # ------------------------------------------------------- CPU by container
    cpu_rows = runs[runs.config.isin(["baseline", "capacity"])].groupby("users")[
        [f"cpu_{c}" for c in CONTAINERS] + ["cpu_total", "cpu_ms_per_req"]].mean()
    cpu_rows.to_csv(out("cpu_by_container.csv"), float_format="%.1f")

    # ------------------------------------------------- per transaction (50 u)
    tx_rows = []
    for run in ["ref_50u_run2", "ref_50u_run3", "ref_50u_run4", "ref_50u_run5"]:
        df = read_jtl(os.path.join(a.repo, "machineB_results", f"{run}.jtl"))
        t0 = df.timeStamp.min()
        df = df[(df.timeStamp - t0) / 1000 >= runs.set_index("run").loc[run, "cut_s"]]
        g = df.groupby("label").elapsed
        t = pd.DataFrame({"mean": g.mean(), "p95": g.quantile(.95)})
        t["run"] = run
        t["period"] = runs.set_index("run").loc[run, "period"]
        tx_rows.append(t.reset_index())
    tx = pd.concat(tx_rows)
    txs = tx.groupby(["period", "label"])[["mean", "p95"]].mean().reset_index()
    txs.to_csv(out("transactions_50u.csv"), index=False, float_format="%.1f")
    base_tx = []
    for run in base.run:
        df = read_jtl(os.path.join(a.repo, "machineB_results", f"{run}.jtl"))
        t0 = df.timeStamp.min()
        df = df[(df.timeStamp - t0) / 1000 >= runs.set_index("run").loc[run, "cut_s"]]
        base_tx.append(df.groupby("label").elapsed.agg(["mean"]))
    base_tx = sum(base_tx) / len(base_tx)

    # ------------------------------------------------------------ errors table
    err = {}
    for n in names:
        df = read_jtl(os.path.join(a.repo, "machineB_results", f"{n}.jtl"))
        bad = df[df.success.astype(str).str.lower() != "true"]
        for (lab, code), c in bad.groupby(["label", bad.responseCode.fillna("NA").str[:45]]).size().items():
            err[(lab, code)] = err.get((lab, code), 0) + int(c)
    errt = pd.DataFrame([dict(label=k[0], code=k[1], count=v) for k, v in err.items()])
    errt = errt.sort_values("count", ascending=False)
    errt.to_csv(out("errors.csv"), index=False)
    total_samples = int(runs.samples.sum())

    # ================================================================ FIGURES
    # Fig 1: capacity sweep, throughput and p95, coloured by period
    fig, ax = plt.subplots(1, 3, figsize=(11, 3.4))
    col = {"fast": "#1b6ca8", "slow": "#d1495b", "n/a": "#555555",
           "fast,slow": "#7a7a7a", "slow,fast": "#7a7a7a"}
    for _, r in capt.iterrows():
        c = col.get(r.period, "#555")
        ax[0].errorbar(r.users, r.X, yerr=0 if np.isnan(r.X_ci) else r.X_ci, fmt="o", color=c, capsize=3)
        ax[1].errorbar(r.users, r.p95, yerr=0 if np.isnan(r.p95_ci) else r.p95_ci, fmt="o", color=c, capsize=3)
        ax[2].plot(r.users, r["mean"], "o", color=c)
    # connect points only within one host period; the periods are not directly comparable,
    # and the 5-user baseline (unclassified) is left unconnected
    for k, y in enumerate(["X", "p95", "mean"]):
        for grp in ("slow", "fast"):
            sub = capt[capt.period == grp]
            ax[k].plot(sub.users, sub[y], "-", color=col[grp], lw=1, alpha=0.5, zorder=0)
    ax[0].set(xlabel="Concurrent users", ylabel="Throughput (HTTP samples/s)",
              title="(a) Steady-state throughput")
    ax[1].set(xlabel="Concurrent users", ylabel="p95 response time (ms)", title="(b) p95 response time")
    ax[2].set(xlabel="Concurrent users", ylabel="Mean response time (ms)", title="(c) Mean response time")
    from matplotlib.lines import Line2D
    ax[0].legend(handles=[Line2D([], [], marker="o", ls="", color=col["slow"], label="slow host period"),
                          Line2D([], [], marker="o", ls="", color=col["fast"], label="fast host period"),
                          Line2D([], [], marker="o", ls="", color=col["n/a"], label="5-user baseline")],
                 loc="lower right", fontsize=7)
    fig.text(0.5, -0.02, "Lines join points within one host period only. Error bars (panels a and b) are 95% t intervals over runs; "
             "panel c shows means without intervals.", ha="center", fontsize=7)
    fig.tight_layout()
    fig.savefig(out("fig1_capacity.png"), bbox_inches="tight")
    plt.close(fig)

    # Fig 2: replication (same-period comparisons)
    fig, ax = plt.subplots(1, 2, figsize=(9, 3.4), sharey=False)
    lab = {"reference": "Reference", "webui2": "WebUI x2\n+ NGINX", "pers2": "Persistence\nx2", "auth2": "Authentication\nx2"}
    colr = {"reference": "#8d99ae", "webui2": "#6a4c93", "pers2": "#e09f3e", "auth2": "#3a7d5c"}
    for k, p in enumerate(("fast", "slow")):
        d = rept[rept.period == p]
        order = [c for c in ["reference", "webui2", "pers2", "auth2"] if c in set(d.config)]
        d = d.set_index("config").loc[order]
        xs = np.arange(len(d))
        ax[k].bar(xs, d.X, yerr=d.X_ci.fillna(0), color=[colr[c] for c in d.index], capsize=4, width=0.6)
        for x_, (_, r) in zip(xs, d.iterrows()):
            ax[k].text(x_, r.X + (0 if np.isnan(r.X_ci) else r.X_ci) + 4, f"n={int(r.runs)}\n{r.X:.0f}", ha="center", va="bottom", fontsize=7)
        ax[k].set_xticks(xs)
        ax[k].set_xticklabels([lab[c] for c in d.index], fontsize=8)
        ax[k].set_ylim(0, 760)
        ax[k].set_title(f"({'ab'[k]}) {p.capitalize()} host period")
        ax[k].set_ylabel("Steady-state throughput (HTTP samples/s)")
    fig.tight_layout()
    fig.savefig(out("fig2_replication.png"))
    plt.close(fig)

    # Fig 3: CPU per container vs users, aggregate cores, CPU cost per request
    fig, ax = plt.subplots(1, 3, figsize=(11.5, 3.5), gridspec_kw={"width_ratios": [1.5, 1, 1]})
    cm = {"webui": "#6a4c93", "persistence": "#e09f3e", "auth": "#3a7d5c", "image": "#1b6ca8",
          "recommender": "#d1495b", "db": "#8d99ae", "registry": "#222222"}
    for c in ["webui", "persistence", "auth", "image", "recommender", "db", "registry"]:
        ax[0].plot(cpu_rows.index, cpu_rows[f"cpu_{c}"], "o-", ms=3.5, label=c, color=cm[c])
    ax[0].set(xlabel="Concurrent users", ylabel="Mean container CPU (%, 100 % = 1 core)",
              title="(a) CPU per container")
    ax[0].legend(fontsize=7, ncol=2, loc="center right", bbox_to_anchor=(1.0, 0.64))
    cap_runs = runs[runs.config.isin(["baseline", "capacity"])]
    for _, r in cap_runs.iterrows():
        c = {"fast": "#1b6ca8", "slow": "#d1495b"}.get(r.period, "#555555")
        ax[1].plot(r.users, r.cpu_total / 100, "o", color=c, ms=4)
        ax[2].plot(r.users, r.cpu_ms_per_req, "o", color=c, ms=4)
    ax[1].set(xlabel="Concurrent users", ylabel="Cores used (sum of all containers)",
              title="(b) Aggregate container CPU")
    ax[2].set(xlabel="Concurrent users", ylabel="Container CPU per sample (ms)",
              title="(c) CPU cost per HTTP sample")
    for k in (1, 2):
        ax[k].legend(handles=[Line2D([], [], marker="o", ls="", color="#d1495b", label="slow period"),
                              Line2D([], [], marker="o", ls="", color="#1b6ca8", label="fast period"),
                              Line2D([], [], marker="o", ls="", color="#555555", label="5-user baseline")],
                     fontsize=7, loc="lower right")
    ax[2].set_ylim(0, 27)
    fig.tight_layout()
    fig.savefig(out("fig3_cpu.png"))
    plt.close(fig)

    # Fig 4: per-transaction response time (baseline 5u vs 50u fast vs 50u slow)
    fig, ax = plt.subplots(figsize=(8, 3.4))
    w = 0.27
    xs = np.arange(len(LABEL_ORDER))
    short = ["Home", "Login", "List\nProducts", "Look at\nProduct", "Add to\nCart", "List\n(page 2)", "Add 2 to\nCart", "Logout"]
    ax.bar(xs - w, base_tx.reindex(LABEL_ORDER)["mean"], w, label="5 users", color="#8d99ae")
    for k, (p, c) in enumerate((("fast", "#1b6ca8"), ("slow", "#d1495b"))):
        d = txs[txs.period == p].set_index("label").reindex(LABEL_ORDER)
        ax.bar(xs + k * w, d["mean"], w, label=f"50 users, {p} period", color=c)
    for cont in ax.containers:
        ax.bar_label(cont, fmt="%.0f", fontsize=6, padding=1.5)
    ax.set_xticks(xs)
    ax.set_xticklabels(short, fontsize=7.5)
    ax.set_xlabel("Request type (step of the 8-request user session)")
    ax.set_ylabel("Mean response time (ms)")
    ax.set_title("Mean response time per request type: 5 users vs. 50 users (fast and slow host period)", fontsize=9)
    ax.set_ylim(0, 170)
    ax.legend(fontsize=7, loc="upper left")
    fig.tight_layout()
    fig.savefig(out("fig4_transactions.png"))
    plt.close(fig)

    # Fig 5: throughput timeline of the 50-user experiments (shows the period change)
    fig, ax = plt.subplots(figsize=(9, 3.6))
    order = runs[(runs.users == 50) & runs.config.isin(["reference", "auth2", "pers2", "webui2"])].sort_values("start")
    x0 = 0
    ticks, tlabs = [], []
    mk = {"reference": "#8d99ae", "webui2": "#6a4c93", "pers2": "#e09f3e", "auth2": "#3a7d5c"}
    for _, r in order.iterrows():
        s = timeline(r.run, a.repo, 30)
        xs = x0 + np.arange(len(s)) * 30
        ax.plot(xs, s.values, color=mk[r.config], lw=1.2)
        ticks.append(x0 + 150)
        tlabs.append(r.run.replace("_50u", "").replace("_run", "#").replace("reference", "ref"))
        x0 += 330
    ax.set_xticks(ticks)
    ax.set_xticklabels(tlabs, rotation=70, fontsize=6.5)
    ax.set_ylabel("Throughput (samples/s, 30 s bins)")
    ax.set_title("50-user experiments in the order they were run (24 Nov); colour = configuration")
    ax.legend(handles=[Line2D([], [], color=v, label=lab[k].replace("\n", " ")) for k, v in mk.items()],
              fontsize=7, ncol=4, loc="upper center", bbox_to_anchor=(0.5, -0.30))
    fig.tight_layout()
    fig.savefig(out("fig5_timeline.png"))
    plt.close(fig)

    # ------------------------------------------------------------ summary text
    P("=== Capacity table (steady state) ===")
    P(capt.round(1).to_string(index=False))
    P("\n=== Replication table (same-period comparison, runs that straddle a change excluded) ===")
    P(rept.round(2).to_string(index=False))
    P("\n=== pers2_50u_run2 (straddles period change) ===")
    r = runs.set_index("run").loc["pers2_50u_run2"]
    P(f"X_steady={r.X:.1f}  p95={r.p95:.0f}  cpu_ms/req={r.cpu_ms_per_req:.1f}")
    P("\n=== CPU by container ===")
    P(cpu_rows.round(0).to_string())
    P("\n=== Load generator CPU (Machine B) ===")
    P(runs[["run", "gen_cpu_mean", "gen_cpu_max"]].round(1).to_string(index=False))
    P(f"\noverall: mean of run means {runs.gen_cpu_mean.mean():.1f}%, "
      f"min {runs.gen_cpu_mean.min():.1f}%, max of run means {runs.gen_cpu_mean.max():.1f}%, "
      f"peak sample {runs.gen_cpu_max.max():.1f}%")
    P("\n=== Errors ===")
    P(errt.to_string(index=False))
    P(f"total samples {total_samples}, total failures {int(errt['count'].sum())} "
      f"({100*errt['count'].sum()/total_samples:.4f} %)")
    P("\n=== Transactions (mean ms) ===")
    P(txs.round(1).to_string(index=False))
    P(base_tx.round(1).to_string())
    open(out("summary.txt"), "w").write("\n".join(summ))
    print("\n".join(summ))


if __name__ == "__main__":
    main()
