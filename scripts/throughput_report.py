"""Aggregate throughput sweep artifacts, compute SLA Goodput gains, and optionally plot Pareto curves."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
import re


PHASE_RE = re.compile(
    r'^vllm:request_(queue|prefill)_time_seconds_(sum|count)\{[^\n]+\}\s+([\d.eE+-]+)$', re.M
)


def parse_prometheus_phases(point_dir):
    def totals(paths):
        acc = defaultdict(float)
        for path in paths:
            for phase, agg, val in PHASE_RE.findall(path.read_text(errors="replace")):
                acc[phase, agg] += float(val)
        return acc

    pairs = []
    for pre in sorted(point_dir.glob("pre-71*.metrics")):
        post = point_dir / pre.name.replace("pre-", "post-", 1)
        if pre.stat().st_size and post.is_file() and post.stat().st_size:
            pairs.append((pre, post))
    if not pairs:
        return {}
    before = totals(pre for pre, _ in pairs)
    after = totals(post for _, post in pairs)
    result = {}
    for phase in ("queue", "prefill"):
        cnt = after[phase, "count"] - before[phase, "count"]
        sec = after[phase, "sum"] - before[phase, "sum"]
        if cnt > 0 and sec >= 0:
            result[phase] = {"requests": int(round(cnt)), "mean_ms": sec / cnt * 1000.0}
    return result


def collect_arm_points(run_dir, arm):
    points_root = run_dir / f"{arm}-points"
    if not points_root.is_dir():
        return [], []
    rps_points = []
    conc_points = []
    for summary_path in sorted(points_root.glob("*/client/summary.json")):
        point_dir = summary_path.parent.parent
        data = json.loads(summary_path.read_text(encoding="utf-8"))
        metrics = data["steady"] if data.get("steady") else data["full"]
        entry = {
            "point": point_dir.name,
            "mode": data["mode"],
            "target_rps": data.get("target_rps"),
            "target_concurrency": data.get("target_concurrency"),
            "arrival": data.get("arrival"),
            "routing": data.get("routing"),
            "stable": data.get("stable", False),
            "achieved_rps": metrics["achieved_rps"],
            "achieved_input_tok_s": metrics["achieved_input_tok_s"],
            "mean_ttft_ms": metrics["mean_ttft_ms"],
            "median_ttft_ms": metrics["median_ttft_ms"],
            "p95_ttft_ms": metrics["p95_ttft_ms"],
            "p99_ttft_ms": metrics["p99_ttft_ms"],
            "inflight_growth": metrics.get("inflight_growth"),
            "sent": data["full"]["sent"],
            "completed": data["full"]["completed"],
            "failed": data["full"]["failed"],
            "server_phases": parse_prometheus_phases(point_dir),
            "endpoints": data.get("endpoints", {}),
            "used_steady_window": bool(data.get("steady")),
        }
        if data["mode"] == "rps":
            rps_points.append(entry)
        else:
            conc_points.append(entry)
    rps_points.sort(key=lambda p: p["target_rps"])
    conc_points.sort(key=lambda p: p["target_concurrency"])
    return rps_points, conc_points


def sla_goodput(points, metric_key, threshold_ms):
    """Find max throughput meeting metric_key <= threshold_ms (discrete and linearly interpolated)."""
    valid = [p for p in points if p[metric_key] is not None and p["failed"] == 0]
    if not valid:
        return {"discrete_max": None, "interpolated_max": None}

    passing = [p for p in valid if p["stable"] and p[metric_key] <= threshold_ms]
    if not passing:
        return {"discrete_max": None, "interpolated_max": None}

    best = max(passing, key=lambda p: p["achieved_input_tok_s"])
    discrete = {
        "point": best["point"],
        "target_rps": best["target_rps"],
        "achieved_rps": best["achieved_rps"],
        "achieved_input_tok_s": best["achieved_input_tok_s"],
        metric_key: best[metric_key],
    }

    # Linearly interpolate between the highest passing point and the next point crossing threshold.
    ordered = sorted(valid, key=lambda p: p["target_rps"])
    best_idx = ordered.index(best)
    interp = None
    if best_idx + 1 < len(ordered):
        nxt = ordered[best_idx + 1]
        y0, y1 = best[metric_key], nxt[metric_key]
        x0_rps, x1_rps = best["achieved_rps"], nxt["achieved_rps"]
        x0_tok, x1_tok = best["achieved_input_tok_s"], nxt["achieved_input_tok_s"]
        if y1 > threshold_ms and y1 > y0 and x1_tok >= x0_tok:
            frac = (threshold_ms - y0) / (y1 - y0)
            interp = {
                "achieved_rps": x0_rps + frac * (x1_rps - x0_rps),
                "achieved_input_tok_s": x0_tok + frac * (x1_tok - x0_tok),
                "bracket_points": [best["point"], nxt["point"]],
            }
    return {"discrete_max": discrete, "interpolated_max": interp}


def pct_gain(base_val, cand_val):
    if not base_val or cand_val is None:
        return None
    return (cand_val / base_val - 1.0) * 100.0


def build_report(run_dir, mean_slas, p95_slas):
    arms = {}
    for arm in ("baseline", "afd12"):
        rps_pts, conc_pts = collect_arm_points(run_dir, arm)
        if rps_pts or conc_pts:
            arms[arm] = {"rps": rps_pts, "concurrency": conc_pts}

    slas = []
    for metric_key, thresholds in (("mean_ttft_ms", mean_slas), ("p95_ttft_ms", p95_slas)):
        for thresh in thresholds:
            row = {"metric": metric_key, "threshold_ms": thresh, "arms": {}}
            for arm, data in arms.items():
                row["arms"][arm] = sla_goodput(data["rps"], metric_key, thresh)
            if "baseline" in row["arms"] and "afd12" in row["arms"]:
                b_disc = row["arms"]["baseline"]["discrete_max"]
                a_disc = row["arms"]["afd12"]["discrete_max"]
                row["discrete_gain_pct"] = (
                    pct_gain(b_disc["achieved_input_tok_s"], a_disc["achieved_input_tok_s"])
                    if b_disc and a_disc
                    else None
                )
                b_int = row["arms"]["baseline"]["interpolated_max"] or b_disc
                a_int = row["arms"]["afd12"]["interpolated_max"] or a_disc
                row["interpolated_gain_pct"] = (
                    pct_gain(b_int["achieved_input_tok_s"], a_int["achieved_input_tok_s"])
                    if b_int and a_int
                    else None
                )
            slas.append(row)

    peak_concurrency = {}
    for arm, data in arms.items():
        ok_conc = [p for p in data["concurrency"] if p["failed"] == 0]
        if ok_conc:
            best = max(ok_conc, key=lambda p: p["achieved_input_tok_s"])
            peak_concurrency[arm] = {
                "point": best["point"],
                "target_concurrency": best["target_concurrency"],
                "achieved_rps": best["achieved_rps"],
                "achieved_input_tok_s": best["achieved_input_tok_s"],
                "input_tok_s_per_die": best["achieved_input_tok_s"] / 16.0,
                "input_tok_s_per_card": best["achieved_input_tok_s"] / 8.0,
                "mean_ttft_ms": best["mean_ttft_ms"],
                "p95_ttft_ms": best["p95_ttft_ms"],
            }
    if "baseline" in peak_concurrency and "afd12" in peak_concurrency:
        peak_concurrency["afd_gain_pct"] = pct_gain(
            peak_concurrency["baseline"]["achieved_input_tok_s"],
            peak_concurrency["afd12"]["achieved_input_tok_s"],
        )

    env = {}
    for key, filename in (
        ("preflight", "preflight.json"),
        ("prepared", "prepared-runtime.json"),
        ("sweep_config", "sweep-config.json"),
    ):
        path = run_dir / filename
        if path.is_file():
            env[key] = json.loads(path.read_text(encoding="utf-8"))

    same_rps = []
    if "baseline" in arms and "afd12" in arms:
        b_map = {p["target_rps"]: p for p in arms["baseline"]["rps"]}
        a_map = {p["target_rps"]: p for p in arms["afd12"]["rps"]}
        for rps in sorted(b_map.keys() & a_map.keys()):
            bp, ap = b_map[rps], a_map[rps]
            ttft_red = (
                (1.0 - ap["mean_ttft_ms"] / bp["mean_ttft_ms"]) * 100.0
                if bp["mean_ttft_ms"] and ap["mean_ttft_ms"] is not None
                else None
            )
            same_rps.append({
                "target_rps": rps,
                "baseline_achieved_rps": bp["achieved_rps"],
                "afd_achieved_rps": ap["achieved_rps"],
                "rps_gain_pct": pct_gain(bp["achieved_rps"], ap["achieved_rps"]),
                "baseline_input_tok_s": bp["achieved_input_tok_s"],
                "afd_input_tok_s": ap["achieved_input_tok_s"],
                "input_tok_s_gain_pct": pct_gain(bp["achieved_input_tok_s"], ap["achieved_input_tok_s"]),
                "baseline_mean_ttft_ms": bp["mean_ttft_ms"],
                "afd_mean_ttft_ms": ap["mean_ttft_ms"],
                "ttft_reduction_pct": ttft_red,
                "baseline_stable": bp["stable"],
                "afd_stable": ap["stable"],
            })

    return {
        "run_dir": str(run_dir.resolve()),
        "environment": env,
        "arms": arms,
        "same_rps_comparison": same_rps,
        "sla_goodput": slas,
        "peak_concurrency_throughput": peak_concurrency,
    }


def render_markdown(report):
    lines = ["# AFD vs Dual-EP8 Throughput Sweep Report", ""]
    env_p = report["environment"].get("preflight", {})
    prep = report["environment"].get("prepared", {})
    if env_p:
        lines.append(
            f"- **Environment**: vLLM `{str(env_p.get('vllm'))[:8]}` · "
            f"vLLM-Ascend `{str(env_p.get('vllm_ascend'))[:8]}` · "
            f"AFD `{str(prep.get('afd'))[:8]}` · CANN `{env_p.get('cann')}` · Driver `{env_p.get('driver')}`"
        )
        lines.append(f"- **MBT**: `{prep.get('prefill_mbt')}`")
        lines.append("")

    if report.get("same_rps_comparison"):
        lines.extend([
            "## 1. Same-RPS Direct Throughput & TTFT Comparison",
            "",
            "| Target RPS | Baseline Steady Throughput | AFD 12A+4F Steady Throughput | Throughput Gain | Baseline Mean TTFT | AFD Mean TTFT | TTFT Reduction |",
            "| ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for row in report["same_rps_comparison"]:
            tg = f"+{row['input_tok_s_gain_pct']:.1f}%" if row["input_tok_s_gain_pct"] is not None else "N/A"
            tr = f"-{row['ttft_reduction_pct']:.1f}%" if row["ttft_reduction_pct"] is not None else "N/A"
            lines.append(
                f"| {row['target_rps']:.2f} | "
                f"{row['baseline_achieved_rps']:.2f} RPS ({row['baseline_input_tok_s']:,.0f} tok/s) | "
                f"{row['afd_achieved_rps']:.2f} RPS ({row['afd_input_tok_s']:,.0f} tok/s) | "
                f"**{tg}** | {row['baseline_mean_ttft_ms']:.1f} ms | {row['afd_mean_ttft_ms']:.1f} ms | {tr} |"
            )
        lines.append("")

    if report["sla_goodput"]:
        lines.extend([
            "## 2. SLA Goodput Comparison (Same-TTFT Max Throughput)",
            "",
            "| SLA Threshold | Baseline Max (Discrete) | AFD 12A+4F Max (Discrete) | Discrete Gain | Interpolated Gain |",
            "| --- | ---: | ---: | ---: | ---: |",
        ])
        for row in report["sla_goodput"]:
            label = f"{row['metric']} <= {row['threshold_ms']:.0f} ms"
            b_d = row["arms"].get("baseline", {}).get("discrete_max")
            a_d = row["arms"].get("afd12", {}).get("discrete_max")
            b_str = f"{b_d['achieved_rps']:.2f} RPS ({b_d['achieved_input_tok_s']:,.0f} tok/s)" if b_d else "N/A"
            a_str = f"{a_d['achieved_rps']:.2f} RPS ({a_d['achieved_input_tok_s']:,.0f} tok/s)" if a_d else "N/A"
            dg = f"+{row['discrete_gain_pct']:.1f}%" if row.get("discrete_gain_pct") is not None else "N/A"
            ig = f"+{row['interpolated_gain_pct']:.1f}%" if row.get("interpolated_gain_pct") is not None else "N/A"
            lines.append(f"| {label} | {b_str} | {a_str} | {dg} | {ig} |")
        lines.append("")

    has_rps = any(report["arms"].get(arm, {}).get("rps") for arm in ("baseline", "afd12"))
    if has_rps:
        lines.extend(["## 3. Per-Arm Open-Loop Sweep Details", ""])
    for arm in ("baseline", "afd12"):
        pts = report["arms"].get(arm, {}).get("rps", [])
        if not pts:
            continue
        title = "Dual EP8 Baseline (8K MBT)" if arm == "baseline" else "AFD 12A+4F (16K MBT)"
        lines.extend([
            f"### {title}",
            "",
            "| Target RPS | Steady RPS | Steady Input tok/s | Mean TTFT (ms) | P50 (ms) | P95 (ms) | Queue (ms) | Prefill (ms) | Stable |",
            "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
        ])
        for p in pts:
            q_ms = p["server_phases"].get("queue", {}).get("mean_ms")
            pf_ms = p["server_phases"].get("prefill", {}).get("mean_ms")
            q_str = f"{q_ms:.1f}" if q_ms is not None else "-"
            pf_str = f"{pf_ms:.1f}" if pf_ms is not None else "-"
            lines.append(
                f"| {p['target_rps']:.2f} | {p['achieved_rps']:.3f} | {p['achieved_input_tok_s']:,.0f} | "
                f"{p['mean_ttft_ms']:.1f} | {p['median_ttft_ms']:.1f} | {p['p95_ttft_ms']:.1f} | "
                f"{q_str} | {pf_str} | {'yes' if p['stable'] else 'no'} |"
            )
        lines.append("")

    has_conc = any(report["arms"].get(arm, {}).get("concurrency") for arm in ("baseline", "afd12"))
    if has_conc:
        lines.extend([
            "## 4. Closed-Loop Saturation Throughput (Concurrency Sweep)",
            "",
            "| Arm | Concurrency | Steady RPS | Steady Input tok/s | tok/s per Card (8) | Mean TTFT (ms) | P95 TTFT (ms) |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for arm in ("baseline", "afd12"):
            for p in report["arms"].get(arm, {}).get("concurrency", []):
                lines.append(
                    f"| {arm} | {p['target_concurrency']} | {p['achieved_rps']:.3f} | "
                    f"{p['achieved_input_tok_s']:,.0f} | {p['achieved_input_tok_s'] / 8.0:,.0f} | "
                    f"{p['mean_ttft_ms']:.1f} | {p['p95_ttft_ms']:.1f} |"
                )
        gain = report["peak_concurrency_throughput"].get("afd_gain_pct")
        if gain is not None:
            lines.append("")
            lines.append(f"**Peak Concurrency Input Throughput Gain (AFD vs Baseline)**: `+{gain:.2f}%`")
        lines.append("")

    return "\n".join(lines) + "\n"


def maybe_plot(report, run_dir):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("matplotlib not installed; skipping Pareto plot (re-run with --plot offline where matplotlib is available).")
        return

    fig, axes = plt.subplots(1, 2, figsize=(12, 5))
    styles = {
        "baseline": ("Dual EP8 (8K MBT)", "o-", "#d95f02"),
        "afd12": ("AFD 12A+4F (16K MBT)", "s-", "#1b9e77"),
    }
    for ax, metric_key, ylabel, slas in (
        (axes[0], "mean_ttft_ms", "Steady-State Mean TTFT (ms)", (2000, 3000)),
        (axes[1], "p95_ttft_ms", "Steady-State P95 TTFT (ms)", (5000,)),
    ):
        for arm in ("baseline", "afd12"):
            pts = [p for p in report["arms"].get(arm, {}).get("rps", []) if p["failed"] == 0]
            if not pts:
                continue
            label, fmt, color = styles[arm]
            xs = [p["achieved_input_tok_s"] / 1000.0 for p in pts]
            ys = [p[metric_key] for p in pts]
            ax.plot(xs, ys, fmt, color=color, linewidth=2, markersize=6, label=label)
        for sla in slas:
            ax.axhline(sla, color="#666666", linestyle="--", linewidth=1, alpha=0.7)
            ax.text(ax.get_xlim()[0], sla, f" SLA {sla/1000:.1f}s", va="bottom", fontsize=8, color="#555555")
        ax.set_xlabel("Steady-State Input Throughput (k tok/s on 16 DIEs)")
        ax.set_ylabel(ylabel)
        ax.grid(True, linestyle=":", alpha=0.5)
        ax.legend()

    fig.suptitle("Ascend 910C DeepSeek-V4-Flash W4A8: AFD vs Dual-EP8 Throughput-Latency Pareto")
    fig.tight_layout()
    for ext in ("png", "svg"):
        fig.savefig(run_dir / f"ttft-vs-throughput.{ext}", dpi=150)
    plt.close(fig)
    print(f"Wrote Pareto plots to {run_dir / 'ttft-vs-throughput.png'} and .svg")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--mean-slas", default="1500,2000,3000")
    parser.add_argument("--p95-slas", default="3000,5000")
    parser.add_argument("--plot", action="store_true")
    args = parser.parse_args()

    mean_slas = [float(x) for x in args.mean_slas.split(",") if x.strip()]
    p95_slas = [float(x) for x in args.p95_slas.split(",") if x.strip()]
    report = build_report(args.run_dir, mean_slas, p95_slas)

    json_path = args.run_dir / "throughput-summary.json"
    md_path = args.run_dir / "throughput-summary.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_text = render_markdown(report)
    md_path.write_text(md_text, encoding="utf-8")
    print(md_text, end="")
    if args.plot:
        maybe_plot(report, args.run_dir)


if __name__ == "__main__":
    main()
