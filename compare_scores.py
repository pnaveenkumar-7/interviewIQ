#!/usr/bin/env python3
"""
compare_scores.py
=================
Evaluation study analysis script (read-only on database and input CSVs).
Accepts 1 to 3 blind faculty scoring sheets paired against exported AI results,
optional follow-up relevance rating sheet(s), and reuses admin experiment metrics
for Adaptive vs. Fixed mode summary.

Usage:
    python compare_scores.py <results.csv> <faculty1.csv> [faculty2.csv faculty3.csv]
        [--followups followup_rated.csv ...]
        [--out-dir results]
        [--batch-id 1]
        [--no-db]

Outputs:
    - Clear summary printed to stdout
    - Markdown report: <out-dir>/study_results.md
    - CSV tables:
        <out-dir>/dimension_agreement.csv
        <out-dir>/followup_relevance_summary.csv
        <out-dir>/adaptive_vs_fixed_summary.csv
"""

import argparse
import csv
import math
import os
import sys

DIMENSIONS = [
    "relevance",
    "clarity",
    "completeness",
    "technical_accuracy",
    "communication",
]

MAX_FACULTY_SHEETS = 10
SCORE_MIN = 1.0
SCORE_MAX = 10.0
FOLLOWUP_RATING_MIN = 1
FOLLOWUP_RATING_MAX = 5
NON_TECHNICAL_TYPES = {"hr", "behavioral"}


def clean_cell(val):
    """Strip whitespace and remove CSV formula-injection leading apostrophe if present."""
    if val is None:
        return ""
    s = str(val).strip()
    if s.startswith("'") and len(s) > 1 and s[1] in ("=", "+", "-", "@", "\t", "\r"):
        s = s[1:]
    return s


def parse_float(val, min_val=None, max_val=None):
    """
    Parses a float or returns None if empty, 'N/A', non-numeric, non-finite,
    or outside optional [min_val, max_val] bounds.
    """
    s = clean_cell(val)
    if not s or s.upper() in ("N/A", "NA", "NONE", "-"):
        return None
    try:
        num = float(s)
    except ValueError:
        return None
    if not math.isfinite(num):
        return None
    if min_val is not None and num < min_val:
        return None
    if max_val is not None and num > max_val:
        return None
    return num


def _is_non_technical_type(interview_type):
    return clean_cell(interview_type).lower() in NON_TECHNICAL_TYPES


def read_results_csv(path):
    """
    Reads exported AI results CSV mapping answer_id -> dict with dimension scores
    plus optional 'interview_type'. Handles UTF-8 with or without BOM.
    """
    scores_by_answer = {}
    with open(path, mode="r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            ans_id_raw = clean_cell(row.get("answer_id"))
            if not ans_id_raw:
                continue
            try:
                ans_id = int(ans_id_raw)
            except ValueError:
                continue

            itype = clean_cell(row.get("interview_type"))
            non_tech = _is_non_technical_type(itype)

            dim_scores = {}
            for dim in DIMENSIONS:
                if dim == "technical_accuracy" and non_tech:
                    continue
                score_val = parse_float(row.get(dim), min_val=SCORE_MIN, max_val=SCORE_MAX)
                if score_val is not None:
                    dim_scores[dim] = score_val

            if dim_scores:
                scores_by_answer[ans_id] = {
                    "interview_type": itype,
                    "scores": dim_scores,
                }

    return scores_by_answer


def read_faculty_csv(path):
    """
    Reads a faculty scoring sheet mapping answer_id -> dict with dimension scores,
    optional 'interview_type', and counts of skipped/invalid rubric cells.
    Supports 'faculty_<dim>' or bare '<dim>' columns.
    """
    scores_by_answer = {}
    invalid_cells = 0

    with open(path, mode="r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            ans_id_raw = clean_cell(row.get("answer_id"))
            if not ans_id_raw:
                continue
            try:
                ans_id = int(ans_id_raw)
            except ValueError:
                invalid_cells += 1
                continue

            itype = clean_cell(row.get("interview_type"))
            non_tech = _is_non_technical_type(itype)

            dim_scores = {}
            for dim in DIMENSIONS:
                if dim == "technical_accuracy" and non_tech:
                    continue

                raw_val = row.get(f"faculty_{dim}")
                if raw_val is None:
                    raw_val = row.get(dim)

                cleaned = clean_cell(raw_val)
                if not cleaned or cleaned.upper() in ("N/A", "NA", "NONE", "-"):
                    continue

                score_val = parse_float(cleaned, min_val=SCORE_MIN, max_val=SCORE_MAX)
                if score_val is None:
                    invalid_cells += 1
                else:
                    dim_scores[dim] = score_val

            if dim_scores:
                scores_by_answer[ans_id] = {
                    "interview_type": itype,
                    "scores": dim_scores,
                }

    return scores_by_answer, invalid_cells


def pearson_correlation(xs, ys):
    """
    Calculates Pearson correlation coefficient between two lists of floats.
    Returns 0.0 if length < 2 or standard deviation is zero.
    """
    n = len(xs)
    if n < 2 or len(ys) != n:
        return 0.0

    mean_x = sum(xs) / n
    mean_y = sum(ys) / n

    diff_x = [x - mean_x for x in xs]
    diff_y = [y - mean_y for y in ys]

    sum_sq_x = sum(dx * dx for dx in diff_x)
    sum_sq_y = sum(dy * dy for dy in diff_y)

    denom = math.sqrt(sum_sq_x * sum_sq_y)
    if denom == 0.0:
        return 0.0

    sum_cross = sum(dx * dy for dx, dy in zip(diff_x, diff_y))
    return sum_cross / denom


def mean_absolute_difference(xs, ys):
    """Calculates Mean Absolute Difference (MAD)."""
    n = len(xs)
    if n == 0:
        return 0.0
    return sum(abs(x - y) for x, y in zip(xs, ys)) / n


def percentage_within_threshold(xs, ys, threshold=1.0):
    """Calculates percentage of pairs where |x - y| <= threshold."""
    n = len(xs)
    if n == 0:
        return 0.0
    within = sum(1 for x, y in zip(xs, ys) if abs(x - y) <= threshold + 1e-9)
    return (within / float(n)) * 100.0


def _active_overall_mean(score_dict, is_non_tech):
    """Computes average score across valid active rubric dimensions for one answer."""
    vals = []
    for dim in DIMENSIONS:
        if dim == "technical_accuracy" and is_non_tech:
            continue
        if dim in score_dict:
            vals.append(score_dict[dim])
    if not vals:
        return None
    return sum(vals) / float(len(vals))


def _compute_pair_stats(xs, ys):
    """Returns N, Pearson r (or None if N < 2), MAD (or None if N < 1), % within 1 pt."""
    n = len(xs)
    if n == 0:
        return {"n": 0, "r": None, "mad": None, "within_1pt_pct": None}
    mad = mean_absolute_difference(xs, ys)
    pct = percentage_within_threshold(xs, ys, 1.0)
    r = pearson_correlation(xs, ys) if n >= 2 else None
    return {"n": n, "r": r, "mad": mad, "within_1pt_pct": pct}


def analyze_faculty_agreement(ai_data, faculty_entries):
    """
    Computes AI vs. mean faculty agreement and pairwise inter-faculty agreement
    for all 5 rubric dimensions plus 'overall'.
    faculty_entries: list of dicts {"scores": {...}, "invalid_cells": int, "path": str}
    """
    faculty_datasets = [entry["scores"] for entry in faculty_entries]
    total_invalid = sum(entry["invalid_cells"] for entry in faculty_entries)

    dimension_rows = []
    metrics_keys = list(DIMENSIONS) + ["overall"]

    for metric in metrics_keys:
        ai_vals = []
        fac_mean_vals = []

        for ans_id, ai_entry in sorted(ai_data.items()):
            ai_scores = ai_entry["scores"]
            itype = ai_entry["interview_type"]

            # Also inspect faculty interview_type if results CSV lacked it
            if not itype:
                for f_data in faculty_datasets:
                    if ans_id in f_data and f_data[ans_id]["interview_type"]:
                        itype = f_data[ans_id]["interview_type"]
                        break

            non_tech = _is_non_technical_type(itype)

            if metric == "overall":
                ai_val = _active_overall_mean(ai_scores, non_tech)
                fac_vals = []
                for f_data in faculty_datasets:
                    if ans_id in f_data:
                        fv = _active_overall_mean(f_data[ans_id]["scores"], non_tech)
                        if fv is not None:
                            fac_vals.append(fv)
            else:
                if metric == "technical_accuracy" and non_tech:
                    continue
                if metric not in ai_scores:
                    continue
                ai_val = ai_scores[metric]
                fac_vals = [
                    f_data[ans_id]["scores"][metric]
                    for f_data in faculty_datasets
                    if ans_id in f_data and metric in f_data[ans_id]["scores"]
                ]

            if ai_val is not None and fac_vals:
                ai_vals.append(ai_val)
                fac_mean_vals.append(sum(fac_vals) / float(len(fac_vals)))

        ai_stats = _compute_pair_stats(ai_vals, fac_mean_vals)

        # Inter-faculty pairwise stats when >= 2 raters
        inter_r = None
        inter_mad = None
        inter_within = None
        inter_pairs_n = 0

        if len(faculty_datasets) >= 2:
            pair_rs = []
            pair_mads = []
            pair_withins = []
            for i in range(len(faculty_datasets)):
                for j in range(i + 1, len(faculty_datasets)):
                    f1_vals = []
                    f2_vals = []
                    common_ids = sorted(set(faculty_datasets[i].keys()) & set(faculty_datasets[j].keys()))
                    for ans_id in common_ids:
                        e1 = faculty_datasets[i][ans_id]
                        e2 = faculty_datasets[j][ans_id]
                        itype = (
                            (ai_data[ans_id]["interview_type"] if ans_id in ai_data else "")
                            or e1["interview_type"]
                            or e2["interview_type"]
                        )
                        non_tech = _is_non_technical_type(itype)

                        if metric == "overall":
                            v1 = _active_overall_mean(e1["scores"], non_tech)
                            v2 = _active_overall_mean(e2["scores"], non_tech)
                        else:
                            if metric == "technical_accuracy" and non_tech:
                                continue
                            v1 = e1["scores"].get(metric)
                            v2 = e2["scores"].get(metric)

                        if v1 is not None and v2 is not None:
                            f1_vals.append(v1)
                            f2_vals.append(v2)

                    if f1_vals:
                        inter_pairs_n += len(f1_vals)
                        pair_mads.append(mean_absolute_difference(f1_vals, f2_vals))
                        pair_withins.append(percentage_within_threshold(f1_vals, f2_vals, 1.0))
                        if len(f1_vals) >= 2:
                            pair_rs.append(pearson_correlation(f1_vals, f2_vals))

            if pair_mads:
                inter_mad = sum(pair_mads) / float(len(pair_mads))
                inter_within = sum(pair_withins) / float(len(pair_withins))
            if pair_rs:
                inter_r = sum(pair_rs) / float(len(pair_rs))

        label = "Overall (Active Mean)" if metric == "overall" else metric.replace("_", " ").title()
        dimension_rows.append({
            "metric": metric,
            "label": label,
            "n": ai_stats["n"],
            "ai_vs_fac_r": ai_stats["r"],
            "ai_vs_fac_mad": ai_stats["mad"],
            "ai_vs_fac_within_1pt_pct": ai_stats["within_1pt_pct"],
            "inter_fac_pairs_n": inter_pairs_n,
            "inter_fac_r": inter_r,
            "inter_fac_mad": inter_mad,
            "inter_fac_within_1pt_pct": inter_within,
        })

    return {
        "rows": dimension_rows,
        "ai_scored_answers": len(ai_data),
        "faculty_rater_count": len(faculty_datasets),
        "faculty_response_counts": [len(ds) for ds in faculty_datasets],
        "invalid_cells_skipped": total_invalid,
    }


def summarize_followup_sheets(followup_paths):
    """
    Reads 1 or more rated follow-up relevance CSV sheets (1 to 5 scale).
    Returns valid count, skipped invalid/blank count, mean rating, and 1-5 distribution.
    """
    ratings = []
    skipped_invalid = 0
    per_followup_ratings = {}

    for path in followup_paths:
        with open(path, mode="r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                raw_rating = (
                    row.get("relevance_rating_1_to_5")
                    or row.get("relevance_rating")
                    or row.get("rating")
                )
                cleaned = clean_cell(raw_rating)
                if not cleaned:
                    continue
                val = parse_float(cleaned, min_val=FOLLOWUP_RATING_MIN, max_val=FOLLOWUP_RATING_MAX)
                if val is None or abs(val - round(val)) > 1e-6:
                    skipped_invalid += 1
                    continue
                int_rating = int(round(val))
                ratings.append(int_rating)

                fu_id = clean_cell(row.get("followup_id"))
                if fu_id:
                    per_followup_ratings.setdefault(fu_id, []).append(int_rating)

    distribution = {}
    n = len(ratings)
    for score in range(FOLLOWUP_RATING_MIN, FOLLOWUP_RATING_MAX + 1):
        cnt = sum(1 for r in ratings if r == score)
        pct = (cnt / float(n) * 100.0) if n > 0 else 0.0
        distribution[score] = {"count": cnt, "pct": pct}

    mean_rating = (sum(ratings) / float(n)) if n > 0 else None

    return {
        "files": [os.path.basename(p) for p in followup_paths],
        "n_ratings": n,
        "unique_followups": len(per_followup_ratings) if per_followup_ratings else n,
        "skipped_invalid": skipped_invalid,
        "mean_rating": mean_rating,
        "distribution": distribution,
    }


def load_adaptive_vs_fixed_summary(batch_id=None):
    """
    Reuses admin_service.get_adaptive_vs_fixed_comparison inside the Flask app context.
    Returns None cleanly if the app or database is unavailable.
    """
    try:
        from app import create_app
        from app.services.admin_service import get_adaptive_vs_fixed_comparison

        app = create_app()
        with app.app_context():
            data = get_adaptive_vs_fixed_comparison(batch_id=batch_id)
            return data.get("modes")
    except Exception as exc:
        return {"error": str(exc)}


def _fmt_num(val, fmt="{:.2f}", signed=False, suffix=""):
    if val is None or isinstance(val, str):
        return "—"
    if signed:
        return f"{val:+.3f}{suffix}"
    return fmt.format(val) + suffix


def build_study_markdown(agreement, followup_summary=None, mode_summary=None, study_min_pairs=5):
    """Builds a clean, report-ready markdown summary with sample sizes and reading notes."""
    lines = [
        "# Evaluation Study Results",
        "",
        "## Sample Sizes at a Glance",
        f"- **AI scored answers in results CSV:** {agreement['ai_scored_answers']}",
        f"- **Faculty raters included:** {agreement['faculty_rater_count']}",
        f"- **Invalid / out-of-range cells skipped:** {agreement['invalid_cells_skipped']}",
    ]
    overall_row = next((r for r in agreement["rows"] if r["metric"] == "overall"), None)
    if overall_row:
        lines.append(f"- **Paired answers for Overall AI vs. Faculty comparison:** {overall_row['n']}")
    if followup_summary:
        lines.append(
            f"- **Follow-up relevance ratings:** {followup_summary['n_ratings']} valid "
            f"(across {followup_summary['unique_followups']} follow-up items; "
            f"{followup_summary['skipped_invalid']} invalid skipped)"
        )
    if mode_summary and "adaptive" in mode_summary and "fixed" in mode_summary:
        ad = mode_summary["adaptive"]
        fx = mode_summary["fixed"]
        lines.append(
            f"- **Practice modes (DB cohort):** Adaptive = {ad['total_sessions']} sessions "
            f"({ad['unique_students']} students), Fixed = {fx['total_sessions']} sessions "
            f"({fx['unique_students']} students)"
        )

    lines.extend([
        "",
        "## How to Read This Report",
        "- **Pearson `r` (`-1` to `+1`):** Measures whether AI and faculty scores rise and fall together across answers (higher positive values mean stronger linear agreement). When `N` is small (< "
        + str(study_min_pairs)
        + "), treat `r` as descriptive only.",
        "- **MAD (Mean Absolute Difference):** Average point gap between AI and mean faculty score on the 1–10 scale (smaller is closer).",
        "- **Within ±1 Pt:** Percentage of answers where the AI score is within 1.0 point of the faculty score.",
        "- **Fac vs Fac:** Pairwise agreement between faculty raters (only shown when 2 or 3 faculty sheets are provided), serving as a human benchmark.",
        "- **No statistical significance claims:** Because this is a small single-college evaluation sample, these figures are descriptive summaries only.",
        "",
        "## 1. Gemini vs. Faculty Rubric Agreement (1–10 Scale)",
        "",
        "| Dimension | N Used | AI vs Fac (r) | MAD | Within ±1 Pt | Fac Pairs N | Fac vs Fac (r) | Fac vs Fac MAD |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ])

    for r in agreement["rows"]:
        lines.append(
            f"| {r['label']} | {r['n']} | {_fmt_num(r['ai_vs_fac_r'], signed=True)} | "
            f"{_fmt_num(r['ai_vs_fac_mad'])} | {_fmt_num(r['ai_vs_fac_within_1pt_pct'], fmt='{:.1f}', suffix='%')} | "
            f"{r['inter_fac_pairs_n']} | {_fmt_num(r['inter_fac_r'], signed=True)} | {_fmt_num(r['inter_fac_mad'])} |"
        )

    if followup_summary:
        lines.extend([
            "",
            "## 2. Local AI Follow-Up Relevance Ratings (1–5 Scale)",
            "",
            f"- **Ratings analyzed (N):** {followup_summary['n_ratings']} (skipped invalid: {followup_summary['skipped_invalid']})",
            f"- **Mean relevance rating:** {_fmt_num(followup_summary['mean_rating'])} / 5.0",
            "",
            "| Rating (1–5) | Count | Share (%) |",
            "|---:|---:|---:|",
        ])
        for score in range(FOLLOWUP_RATING_MIN, FOLLOWUP_RATING_MAX + 1):
            d = followup_summary["distribution"][score]
            lines.append(f"| {score} | {d['count']} | {d['pct']:.1f}% |")

    if mode_summary and "adaptive" in mode_summary and "fixed" in mode_summary:
        ad = mode_summary["adaptive"]
        fx = mode_summary["fixed"]
        lines.extend([
            "",
            "## 3. Adaptive vs. Fixed Mode Summary (Cohort Metrics)",
            "",
            "> Descriptive comparison only — no statistical significance or causal effect is claimed.",
            "",
            "| Metric | Adaptive | Fixed |",
            "|---|---:|---:|",
            f"| Unique students | {ad['unique_students']} | {fx['unique_students']} |",
            f"| Finished scored sessions (N) | {ad['total_sessions']} | {fx['total_sessions']} |",
            f"| Average overall score (/10) | {ad['avg_score']} | {fx['avg_score']} |",
            f"| Avg first-to-latest change (>=2 sessions) | {ad['avg_change']} (n={ad['eligible_students']}) | {fx['avg_change']} (n={fx['eligible_students']}) |",
        ])
        ad_dims = ad.get("dimension_averages") or {}
        fx_dims = fx.get("dimension_averages") or {}
        ad_cnts = ad.get("dimension_counts") or {}
        fx_cnts = fx.get("dimension_counts") or {}
        for dim in DIMENSIONS:
            label = dim.replace("_", " ").title()
            suffix = " (Technical only)" if dim == "technical_accuracy" else ""
            ad_val = _fmt_num(ad_dims.get(dim))
            fx_val = _fmt_num(fx_dims.get(dim))
            lines.append(
                f"| Avg {label}{suffix} | {ad_val} (n={ad_cnts.get(dim, 0)}) | {fx_val} (n={fx_cnts.get(dim, 0)}) |"
            )

    return "\n".join(lines) + "\n"


def _write_csv_file(path, header, rows):
    with open(path, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f, lineterminator="\r\n")
        writer.writerow(header)
        writer.writerows(rows)


def write_study_outputs(out_dir, agreement, followup_summary=None, mode_summary=None):
    """Writes study_results.md plus CSV summary tables into out_dir."""
    os.makedirs(out_dir, exist_ok=True)

    md_path = os.path.join(out_dir, "study_results.md")
    with open(md_path, mode="w", encoding="utf-8") as f:
        f.write(build_study_markdown(agreement, followup_summary=followup_summary, mode_summary=mode_summary))

    # 1. Dimension + Overall agreement CSV
    dim_header = [
        "metric",
        "label",
        "n_used",
        "ai_vs_fac_r",
        "ai_vs_fac_mad",
        "ai_vs_fac_within_1pt_pct",
        "inter_fac_pairs_n",
        "inter_fac_r",
        "inter_fac_mad",
        "inter_fac_within_1pt_pct",
    ]
    dim_rows = []
    for r in agreement["rows"]:
        dim_rows.append([
            r["metric"],
            r["label"],
            r["n"],
            f"{r['ai_vs_fac_r']:.4f}" if r["ai_vs_fac_r"] is not None else "",
            f"{r['ai_vs_fac_mad']:.4f}" if r["ai_vs_fac_mad"] is not None else "",
            f"{r['ai_vs_fac_within_1pt_pct']:.2f}" if r["ai_vs_fac_within_1pt_pct"] is not None else "",
            r["inter_fac_pairs_n"],
            f"{r['inter_fac_r']:.4f}" if r["inter_fac_r"] is not None else "",
            f"{r['inter_fac_mad']:.4f}" if r["inter_fac_mad"] is not None else "",
            f"{r['inter_fac_within_1pt_pct']:.2f}" if r["inter_fac_within_1pt_pct"] is not None else "",
        ])
    _write_csv_file(os.path.join(out_dir, "dimension_agreement.csv"), dim_header, dim_rows)

    # 2. Follow-up relevance CSV (if provided)
    if followup_summary is not None:
        fu_header = ["rating", "count", "share_pct", "total_valid_ratings", "mean_rating", "skipped_invalid"]
        fu_rows = []
        for score in range(FOLLOWUP_RATING_MIN, FOLLOWUP_RATING_MAX + 1):
            d = followup_summary["distribution"][score]
            fu_rows.append([
                score,
                d["count"],
                f"{d['pct']:.2f}",
                followup_summary["n_ratings"],
                f"{followup_summary['mean_rating']:.4f}" if followup_summary["mean_rating"] is not None else "",
                followup_summary["skipped_invalid"],
            ])
        _write_csv_file(os.path.join(out_dir, "followup_relevance_summary.csv"), fu_header, fu_rows)

    # 3. Adaptive vs. Fixed mode summary CSV (if available)
    if mode_summary and "adaptive" in mode_summary and "fixed" in mode_summary:
        mode_header = [
            "mode",
            "unique_students",
            "total_sessions",
            "avg_overall_score",
            "avg_change",
            "eligible_students",
            "avg_relevance",
            "avg_clarity",
            "avg_completeness",
            "avg_technical_accuracy",
            "avg_communication",
        ]
        mode_rows = []
        for key in ("adaptive", "fixed"):
            m = mode_summary[key]
            dims = m.get("dimension_averages") or {}
            mode_rows.append([
                m["mode"],
                m["unique_students"],
                m["total_sessions"],
                m["avg_score"],
                m["avg_change"],
                m["eligible_students"],
                dims.get("relevance") if dims.get("relevance") is not None else "",
                dims.get("clarity") if dims.get("clarity") is not None else "",
                dims.get("completeness") if dims.get("completeness") is not None else "",
                dims.get("technical_accuracy") if dims.get("technical_accuracy") is not None else "",
                dims.get("communication") if dims.get("communication") is not None else "",
            ])
        _write_csv_file(os.path.join(out_dir, "adaptive_vs_fixed_summary.csv"), mode_header, mode_rows)


def compare(
    results_file,
    faculty_files,
    followup_files=None,
    out_dir=None,
    include_db=False,
    batch_id=None,
    mode_summary=None,
):
    """
    Main comparison workflow: prints summary to stdout and optionally writes
    Markdown + CSV outputs to out_dir. Returns 0 on success, 1 on input error.
    """
    if not faculty_files or len(faculty_files) > MAX_FACULTY_SHEETS:
        print(f"Error: Please provide between 1 and {MAX_FACULTY_SHEETS} faculty CSV sheets.")
        return 1

    if not os.path.isfile(results_file):
        print(f"Error: Results file '{results_file}' not found.")
        return 1

    for fpath in faculty_files:
        if not os.path.isfile(fpath):
            print(f"Error: Faculty file '{fpath}' not found.")
            return 1

    followup_files = followup_files or []
    for fupath in followup_files:
        if not os.path.isfile(fupath):
            print(f"Error: Follow-up sheet '{fupath}' not found.")
            return 1

    ai_data = read_results_csv(results_file)
    faculty_entries = []
    for p in faculty_files:
        scores_map, invalid_cnt = read_faculty_csv(p)
        faculty_entries.append({"path": p, "scores": scores_map, "invalid_cells": invalid_cnt})

    agreement = analyze_faculty_agreement(ai_data, faculty_entries)
    followup_summary = summarize_followup_sheets(followup_files) if followup_files else None

    if mode_summary is None and include_db:
        mode_summary = load_adaptive_vs_fixed_summary(batch_id=batch_id)

    print("=" * 88)
    print("AI vs. Faculty Scoring Agreement Analysis")
    print(f"Results File:  {os.path.basename(results_file)} ({len(ai_data)} scored answers)")
    print(f"Faculty Files: {len(faculty_files)} sheet(s) loaded (invalid cells skipped: {agreement['invalid_cells_skipped']})")
    for i, entry in enumerate(faculty_entries, start=1):
        print(f"  Faculty #{i}: {os.path.basename(entry['path'])} ({len(entry['scores'])} answers with valid ratings)")
    print("=" * 88)
    print(f"{'Dimension':<23} {'N':<6} {'AI vs Fac r':<14} {'MAD':<9} {'Within 1 Pt':<13} {'Fac vs Fac r':<14}")
    print("-" * 88)
    for r in agreement["rows"]:
        r_str = _fmt_num(r["ai_vs_fac_r"], signed=True)
        mad_str = _fmt_num(r["ai_vs_fac_mad"])
        w_str = _fmt_num(r["ai_vs_fac_within_1pt_pct"], fmt="{:.1f}", suffix="%")
        inter_str = _fmt_num(r["inter_fac_r"], signed=True)
        print(f"{r['label']:<23} {r['n']:<6} {r_str:<14} {mad_str:<9} {w_str:<13} {inter_str:<14}")
    print("=" * 88)

    if followup_summary:
        print(
            f"Follow-Up Relevance (1-5): N={followup_summary['n_ratings']} "
            f"(skipped invalid={followup_summary['skipped_invalid']}), "
            f"Mean={_fmt_num(followup_summary['mean_rating'])}"
        )

    if mode_summary and "adaptive" in mode_summary and "fixed" in mode_summary:
        ad = mode_summary["adaptive"]
        fx = mode_summary["fixed"]
        print(
            f"Mode Summary (descriptive only): "
            f"Adaptive (n={ad['total_sessions']} sessions, avg={ad['avg_score']}) vs. "
            f"Fixed (n={fx['total_sessions']} sessions, avg={fx['avg_score']})"
        )

    if out_dir:
        write_study_outputs(out_dir, agreement, followup_summary=followup_summary, mode_summary=mode_summary)
        print(f"Saved report and CSV tables to: {os.path.abspath(out_dir)}")

    return 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Analyze Gemini vs. blind faculty scores (1-3 raters), follow-up relevance, and Adaptive vs. Fixed cohort metrics."
    )
    parser.add_argument("results_csv", help="Path to exported anonymized results CSV (results_all.csv)")
    parser.add_argument(
        "faculty_csvs",
        nargs="+",
        help="1 to 3 filled blind faculty scoring CSV files",
    )
    parser.add_argument(
        "--followups",
        nargs="*",
        default=[],
        help="Optional filled blind follow-up relevance CSV file(s)",
    )
    parser.add_argument(
        "--out-dir",
        default="results",
        help="Directory to write study_results.md and CSV tables (default: results)",
    )
    parser.add_argument(
        "--batch-id",
        type=int,
        default=None,
        help="Optional batch ID filter for Adaptive vs. Fixed summary",
    )
    parser.add_argument(
        "--no-db",
        action="store_true",
        help="Skip querying the Flask SQLite database for Adaptive vs. Fixed mode summary",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    code = compare(
        results_file=args.results_csv,
        faculty_files=args.faculty_csvs,
        followup_files=args.followups,
        out_dir=args.out_dir,
        include_db=not args.no_db,
        batch_id=args.batch_id,
    )
    sys.exit(code)


if __name__ == "__main__":
    main()
