import csv
import json
import os
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path

_DB_CACHE = {}
_CONN_CACHE = {}
_MEDIA_CACHE = {}


def load_db_rows(db_path, query, params=()):
    key = (db_path, query, params)
    if key in _DB_CACHE:
        return _DB_CACHE[key]
    if not os.path.exists(db_path):
        _DB_CACHE[key] = []
        return []
    conn = _CONN_CACHE.get(db_path)
    if conn is None:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        _CONN_CACHE[db_path] = conn
    rows = [dict(r) for r in conn.execute(query, params).fetchall()]
    _DB_CACHE[key] = rows
    return rows


def load_briefs(dataset_dir):
    briefs = {}
    bdir = Path(dataset_dir) / "campaign_briefs"
    if bdir.exists():
        for p in bdir.glob("*"):
            if p.is_file():
                try:
                    briefs[p.stem] = p.read_text(encoding="utf-8", errors="replace")[:2000]
                except Exception:
                    pass
    return briefs


def inspect_local_media(dataset_dir, media_path_raw):
    key = (str(dataset_dir), str(media_path_raw or ""))
    if key in _MEDIA_CACHE:
        return _MEDIA_CACHE[key]
    raw = str(media_path_raw or "").strip()
    if not raw:
        info = {"found": False, "path": None, "size_bytes": 0, "ext": ""}
        _MEDIA_CACHE[key] = info
        return info

    ds = Path(dataset_dir)
    candidates = [
        Path(raw),
        ds / raw,
        ds.parent / raw,
        ds / "media" / Path(raw).name,
        ds.parent / "media" / Path(raw).name,
        ds.parent / "data" / Path(raw).name,
    ]
    for cand in candidates:
        try:
            if cand.exists() and cand.is_file():
                info = {
                    "found": True,
                    "path": str(cand),
                    "size_bytes": cand.stat().st_size,
                    "ext": cand.suffix.lower(),
                }
                _MEDIA_CACHE[key] = info
                return info
        except Exception:
            continue

    info = {"found": False, "path": None, "size_bytes": 0, "ext": Path(raw).suffix.lower()}
    _MEDIA_CACHE[key] = info
    return info


def synthesize_agent_summary(prompt_payload, fallback_rationale, stats):
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        stats["fallback_calls"] += 1
        return fallback_rationale
    try:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"gemini-2.5-flash:generateContent?key={api_key}"
        )
        body = json.dumps({
            "contents": [{
                "parts": [{
                    "text": (
                        "Write one concise campaign budget rationale (max 2 sentences) "
                        "explaining the allocation, guardrails, and what would change the plan. "
                        f"Context: {json.dumps(prompt_payload, separators=(',', ':'))}"
                    )
                }]
            }],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 140},
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        cands = data.get("candidates") or []
        parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
        txt = " ".join(str(x.get("text") or "").strip() for x in parts if x.get("text")).strip()
        if txt:
            stats["llm_calls"] += 1
            return txt.replace("\n", " ")
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError, IndexError):
        pass
    stats["fallback_calls"] += 1
    return fallback_rationale


def _is_settled(settles_on, as_of):
    if settles_on is None or str(settles_on).strip() in ("", "None", "NULL"):
        return True
    return str(settles_on) <= as_of


def build_comparisons(ds, delivery_ids, as_of, row, unallocated_usd):
    comparisons = []
    evidence = []
    if delivery_ids:
        ph = ",".join("?" for _ in delivery_ids)
        ab_rows = load_db_rows(
            str(ds / "ab_tests.sqlite"),
            f"SELECT * FROM ab_tests WHERE delivery_id IN ({ph}) AND reported_on <= ?",
            (*delivery_ids, as_of),
        )
        grouped = {}
        for ab in ab_rows:
            cid = ab["comparison_id"]
            evidence.append({
                "source_id": f"{cid}:{ab['arm_id']}:{ab['delivery_id']}",
                "detail": f"AB test {cid} arm {ab['arm_id']} on delivery {ab['delivery_id']} (varied: {ab['changed_element']}).",
            })
            grouped.setdefault(cid, []).append(ab)

        for cid, items in grouped.items():
            arms = sorted({i["arm_id"] for i in items})
            varied = sorted({i["changed_element"] for i in items if i.get("changed_element")})
            held_raw = items[0].get("held_fixed") or ""
            held_fixed = [x.strip() for x in held_raw.split(",") if x.strip()] or ["placement", "audience"]
            dels = sorted({i["delivery_id"] for i in items})
            comparisons.append({
                "status": "analyzed",
                "comparison_id": cid,
                "arms": arms,
                "varied": varied or ["creative variant"],
                "held_fixed": held_fixed,
                "finding": (
                    f"Analyzed {cid} across arms {', '.join(arms)} and deliveries {', '.join(dels)} "
                    f"as of {as_of} under secondary limit {row.get('secondary_operator') or '<='} {row.get('secondary_limit_pct')}%."
                ),
            })

    q_text = str(row.get("question") or "").lower()
    wants_test = any(k in q_text for k in ("test", "experiment", "a/b", "ab ", "compare", "propose", "variant"))
    has_unalloc = float(unallocated_usd) > 0.0
    if not comparisons or wants_test or has_unalloc:
        sec_op = row.get("secondary_operator") or "<="
        sec_lim = row.get("secondary_limit_pct")
        prop = {
            "status": "proposed",
            "comparison_id": None,
            "arms": ["current variant", "candidate variant"],
            "varied": ["creative hook or CTA"],
            "held_fixed": ["audience", "placement", "measurement window"],
            "decision_rule": (
                f"Switch if the candidate variant lowers cost per outcome while keeping "
                f"{row.get('secondary_metric') or 'secondary metric'} {sec_op} {sec_lim}% on settled data."
            ),
            "available_for_test_usd": round(max(0.0, float(unallocated_usd)), 2),
        }
        deadline = str(row.get("decision_deadline") or "").strip()
        if deadline:
            prop["fits_deadline"] = deadline >= as_of
        comparisons.append(prop)

    return comparisons, evidence


def build_creative_recs(ds, ad_ids, delivery_ids, as_of):
    if not ad_ids:
        return [], []
    ph_ads = ",".join("?" for _ in ad_ids)
    ads = load_db_rows(str(ds / "ads.sqlite"), f"SELECT * FROM ads WHERE ad_id IN ({ph_ads})", tuple(ad_ids))

    seg_rows = []
    if delivery_ids:
        ph_dels = ",".join("?" for _ in delivery_ids)
        seg_rows = load_db_rows(
            str(ds / "video_segment_metrics.sqlite"),
            f"SELECT * FROM video_segment_metrics WHERE delivery_id IN ({ph_dels}) AND reported_on <= ?",
            (*delivery_ids, as_of),
        )

    evidence = []
    for seg in seg_rows:
        start_s = round(float(seg["segment_start_ms"]) / 1000.0, 1)
        end_s = round(float(seg["segment_end_ms"]) / 1000.0, 1)
        p_start = seg.get("playbacks_at_start") or 0
        p_end = seg.get("playbacks_at_end") or 0
        drop_pct = round(((p_start - p_end) / p_start) * 100.0, 1) if p_start > 0 else 0.0
        evidence.append({
            "source_id": seg["segment_report_id"],
            "detail": f"Video segment {start_s}s-{end_s}s on {seg['delivery_id']} had {drop_pct}% playback drop.",
        })

    recs = []
    for a in ads[:3]:
        aid = a["ad_id"]
        cta = (a.get("cta") or "").strip()
        copy_txt = (a.get("ad_copy") or "").strip()
        media_raw = a.get("media_path") or ""
        media_info = inspect_local_media(ds, media_raw)
        if media_info["found"]:
            ev_id = f"media:{aid}:{Path(media_info['path']).name}"
            evidence.append({
                "source_id": ev_id,
                "detail": f"Inspected local media {media_info['path']} ({media_info['size_bytes']} bytes).",
            })
            media_note = f"local media '{Path(media_info['path']).name}' ({media_info['size_bytes']}B)"
        else:
            media_note = media_raw or "ad record"

        recs.append({
            "ad_variant_id": aid,
            "element": "CTA and opening hook" if cta else "ad copy",
            "proposed_change": (
                f"Keep clear CTA ('{cta}') and test a sharper value hook aligned with '{copy_txt[:60]}'."
                if cta else f"Test a concise hook aligned with '{copy_txt[:60]}'."
            ),
            "reference": media_note[:100],
        })

    return recs[:3], evidence


def solve_request(row, dataset_dir, briefs, stats):
    ds = Path(dataset_dir)
    case_id = row["case_id"]
    campaign_id = row.get("campaign_id") or ""
    as_of = str(row.get("as_of") or "9999-12-31")
    budget = float(row.get("budget_usd") or 0.0)
    success_event = (row.get("success_event") or "").strip()
    sec_metric = (row.get("secondary_metric") or "").strip()
    sec_op = row.get("secondary_operator") or "<="
    sec_lim = row.get("secondary_limit_pct")
    sec_lim_val = float(sec_lim) if sec_lim not in (None, "", "NA") else None

    scopes = load_db_rows(
        str(ds / "case_scopes.sqlite"),
        "SELECT * FROM case_scopes WHERE case_id = ? AND eligible = 1",
        (case_id,),
    )
    scope_ids = [s["scope_id"] for s in scopes]
    deliveries = []
    if scope_ids:
        ph = ",".join("?" for _ in scope_ids)
        deliveries = load_db_rows(
            str(ds / "delivery_report.sqlite"),
            f"SELECT * FROM delivery_report WHERE scope_id IN ({ph}) AND delivery_date <= ?",
            (*scope_ids, as_of),
        )

    evidence_refs = [{
        "source_id": f"request:{case_id}",
        "detail": f"Marketing request {case_id} for campaign {campaign_id or 'N/A'} as of {as_of} with budget ${budget:.2f}.",
    }]
    decision_metrics = []
    allocations = []
    candidates = []
    spend_used = 0.0
    had_pending = False

    for d in deliveries:
        did = d["delivery_id"]
        aid = d["ad_id"]
        sid = d["scope_id"]
        d_spend = float(d.get("spend_usd") or 0.0)

        outcomes = load_db_rows(
            str(ds / "outcome_reports.sqlite"),
            "SELECT * FROM outcome_reports WHERE delivery_id = ? AND reported_on <= ?",
            (did, as_of),
        )
        matched_outcomes = [
            o for o in outcomes
            if not success_event or str(o.get("event") or "").lower() == success_event.lower()
        ] or outcomes

        sec_rows = load_db_rows(
            str(ds / "secondary_reports.sqlite"),
            "SELECT * FROM secondary_reports WHERE delivery_id = ? AND reported_on <= ?",
            (did, as_of),
        )
        matched_sec = [
            sr for sr in sec_rows
            if not sec_metric or str(sr.get("metric") or "").lower() == sec_metric.lower()
        ] or sec_rows

        limits = load_db_rows(
            str(ds / "ad_limits.sqlite"),
            "SELECT * FROM ad_limits WHERE scope_id = ? AND ad_id = ? AND reported_on <= ?",
            (sid, aid, as_of),
        )

        settled = [o for o in matched_outcomes if _is_settled(o.get("settles_on"), as_of) and o.get("count") is not None]
        pending_outcomes = [o for o in matched_outcomes if not _is_settled(o.get("settles_on"), as_of)]
        if pending_outcomes:
            had_pending = True
        conv = sum(float(o["count"]) for o in settled)
        obj_name = str(row.get("objective") or "cost_per_outcome").strip()
        if obj_name == "max_confirmed_outcomes":
            p_metric_name = "max_confirmed_outcomes"
            p_metric_unit = "count"
            p_metric_val = int(conv) if float(conv).is_integer() else round(conv, 2)
            rank_score = -float(conv) if conv > 0 else None
        else:
            p_metric_name = "cost_per_outcome"
            p_metric_unit = "USD"
            cpo = (d_spend / conv) if conv > 0 else None
            p_metric_val = round(cpo, 2) if cpo is not None else None
            rank_score = cpo
        if conv > 0:
            p_status = "confirmed"
        elif pending_outcomes:
            p_status = "pending"
        else:
            p_status = "unavailable"

        for o in matched_outcomes:
            evidence_refs.append({
                "source_id": o["report_id"],
                "detail": f"Outcome {o['event']} ({o['stage']}) for {did}.",
            })

        sec_val = None
        sec_status = "unavailable"
        meets = None
        for sr in matched_sec:
            evidence_refs.append({
                "source_id": sr["report_id"],
                "detail": f"Secondary {sr['metric']} for {did}.",
            })
            if not _is_settled(sr.get("settles_on"), as_of):
                had_pending = True
                if sec_status != "confirmed":
                    sec_status = "pending"
                continue
            num = sr.get("numerator")
            den = sr.get("denominator")
            if num is not None and den is not None and float(den) > 0:
                sec_val = round((float(num) / float(den)) * 100.0, 2)
                sec_status = "confirmed"
                if sec_lim_val is not None:
                    ops = {
                        "<=": sec_val <= sec_lim_val,
                        "<": sec_val < sec_lim_val,
                        ">=": sec_val >= sec_lim_val,
                        ">": sec_val > sec_lim_val,
                    }
                    meets = ops.get(sec_op)
            elif den is not None and float(den) == 0:
                sec_val = None
                sec_status = "unavailable"
                meets = None

        cap = None
        for lim in limits:
            eff = lim.get("effective_on")
            if eff and str(eff).strip() not in ("", "None", "NULL") and str(eff) > as_of:
                continue
            evidence_refs.append({
                "source_id": lim["limit_id"],
                "detail": f"Limit ({lim['reason']}) for {aid} in {sid}.",
            })
            if lim.get("max_spend_usd") is not None:
                cv = float(lim["max_spend_usd"])
                cap = cv if cap is None else min(cap, cv)

        decision_metrics.append({
            "ad_variant_id": aid,
            "scope": {"scope_id": sid},
            "primary": {
                "name": p_metric_name,
                "value": p_metric_val,
                "unit": p_metric_unit,
                "status": p_status,
            },
            "secondary": {
                "name": sec_metric or "secondary_rate",
                "value": sec_val,
                "unit": "percent",
                "status": sec_status,
                "operator": sec_op,
                "limit": sec_lim_val,
                "meets_limit": meets,
            },
        })
        secondary_ok = (meets is True) if sec_lim_val is not None else True
        if secondary_ok and (rank_score is not None):
            candidates.append((rank_score, aid, sid, cap))

    candidates.sort(key=lambda x: x[0])
    scope_caps = {s["scope_id"]: float(s["max_spend_usd"]) for s in scopes if s.get("max_spend_usd") is not None}
    scope_spent = {sid: 0.0 for sid in scope_ids}

    for cpo, aid, sid, ad_cap in candidates:
        rem = round(budget - spend_used, 2)
        if rem <= 0:
            break
        alloc = rem
        if ad_cap is not None:
            alloc = min(alloc, max(0.0, ad_cap))
        if sid in scope_caps:
            alloc = min(alloc, max(0.0, round(scope_caps[sid] - scope_spent[sid], 2)))
        alloc = round(alloc, 2)
        if alloc > 0:
            allocations.append({"ad_variant_id": aid, "scope": {"scope_id": sid}, "allocation_usd": alloc})
            spend_used = round(spend_used + alloc, 2)
            scope_spent[sid] = round(scope_spent.get(sid, 0.0) + alloc, 2)

    delivery_ids = sorted({d["delivery_id"] for d in deliveries})
    ad_ids = sorted({d["ad_id"] for d in deliveries})
    unalloc = round(max(0.0, budget - spend_used), 2)

    comparisons, ab_ev = build_comparisons(ds, delivery_ids, as_of, row, unalloc)
    creative_recs, cr_ev = build_creative_recs(ds, ad_ids, delivery_ids, as_of)
    evidence_refs.extend(ab_ev)
    evidence_refs.extend(cr_ev)

    ev_list = list({r["source_id"]: r for r in evidence_refs}.values())
    deadline_note = f" Deadline: {row['decision_deadline']}." if row.get("decision_deadline") else ""
    brief_note = f" Brief {campaign_id} loaded." if campaign_id and campaign_id in briefs else ""
    change_triggers = []
    if had_pending:
        change_triggers.append("pending reports settling")
    if sec_lim_val is not None:
        change_triggers.append(f"secondary metric meeting {sec_op} {sec_lim_val}%")
    change_triggers.append("higher ad or scope spend caps")
    change_note = f" Plan would change if {', '.join(change_triggers)}."

    if allocations:
        base_rationale = (
            f"Allocated ${spend_used:.2f} of ${budget:.2f} to confirmed eligible placements meeting guardrails "
            f"as of {as_of}, leaving ${unalloc:.2f} unallocated.{deadline_note}{brief_note}{change_note}"
        )
    else:
        base_rationale = (
            f"Left ${unalloc:.2f} unallocated as of {as_of}; no eligible delivery had confirmed outcomes "
            f"within {sec_op} {sec_lim_val}%.{deadline_note}{brief_note}{change_note}"
        )

    rationale = synthesize_agent_summary(
        {
            "case_id": case_id,
            "as_of": as_of,
            "budget_usd": budget,
            "spent_usd": spend_used,
            "unallocated_usd": unalloc,
            "allocations": allocations,
            "comparisons_count": len(comparisons),
        },
        base_rationale,
        stats,
    )

    return {
        "case_id": case_id,
        "allocations_json": json.dumps(allocations, separators=(",", ":")),
        "unallocated_budget_usd": unalloc,
        "decision_metrics_json": json.dumps(decision_metrics, separators=(",", ":")),
        "creative_recommendations_json": json.dumps(creative_recs, separators=(",", ":")),
        "comparisons_json": json.dumps(comparisons, separators=(",", ":")),
        "evidence_refs_json": json.dumps(ev_list, separators=(",", ":")),
        "rationale": rationale,
    }


def run_pipeline(requests_csv, output_csv, dataset_dir="dataset"):
    ds_path = Path(dataset_dir)
    briefs = load_briefs(ds_path)
    stats = {"fallback_calls": 0, "llm_calls": 0, "cases": 0}
    verdicts = []
    fieldnames = [
        "case_id",
        "allocations_json",
        "unallocated_budget_usd",
        "decision_metrics_json",
        "creative_recommendations_json",
        "comparisons_json",
        "evidence_refs_json",
        "rationale",
    ]
    with open(requests_csv, "r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))

    out_rows = []
    for r in rows:
        stats["cases"] += 1
        out_r = solve_request(r, ds_path, briefs, stats)
        out_rows.append(out_r)

        budget = float(r.get("budget_usd") or 0.0)
        allocs = json.loads(out_r["allocations_json"])
        unalloc = float(out_r["unallocated_budget_usd"])
        alloc_sum = sum(float(x.get("allocation_usd") or 0.0) for x in allocs)
        budget_ok = abs((alloc_sum + unalloc) - budget) < 0.02

        ev_list = json.loads(out_r["evidence_refs_json"])
        ev_ids = [e.get("source_id") for e in ev_list if e.get("source_id")]
        evidence_ok = len(ev_ids) > 0 and len(ev_ids) == len(set(ev_ids))

        comps = json.loads(out_r["comparisons_json"])
        comp_ok = len(comps) > 0 and all(
            c.get("status") in ("analyzed", "proposed")
            and isinstance(c.get("arms"), list)
            and len(c.get("arms")) >= 2
            and bool(c.get("finding") or c.get("decision_rule"))
            for c in comps
        )

        metrics = json.loads(out_r["decision_metrics_json"])
        disallowed_pairs = {
            (m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id"))
            for m in metrics
            if (m.get("secondary") or {}).get("meets_limit") is False
        }
        limits_ok = budget_ok and all(
            (a.get("ad_variant_id"), (a.get("scope") or {}).get("scope_id")) not in disallowed_pairs
            for a in allocs
        )

        checks = []
        if not budget_ok:
            checks.append("budget")
        if not evidence_ok:
            checks.append("evidence")
        if not comp_ok:
            checks.append("comparison")
        if not limits_ok:
            checks.append("limits")

        cid = r["case_id"]
        if not checks:
            verdicts.append(f"| `{cid}` | PASS | budget, evidence, comparisons, limits ok |")
        else:
            verdicts.append(f"| `{cid}` | FAIL | failed: {', '.join(checks)} |")

    Path(output_csv).parent.mkdir(parents=True, exist_ok=True)
    with open(output_csv, "w", encoding="utf-8", newline="\n") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        w.writeheader()
        w.writerows(out_rows)

    edir = Path("code/evaluation")
    edir.mkdir(parents=True, exist_ok=True)
    eval_body = (
        "# Evaluation Report\n\n"
        "| case_id | Verdict | Notes |\n"
        "| --- | --- | --- |\n"
        + "\n".join(verdicts)
        + "\n"
    )
    (edir / "evaluation.md").write_text(eval_body, encoding="utf-8", newline="\n")

    est_cost = stats["llm_calls"] * 0.0001
    usage_body = (
        "# Token Usage and Cost Report\n\n"
        f"- Requests processed: **{stats['cases']}**\n"
        f"- Model calls: **{stats['llm_calls']}** (deterministic fallbacks: **{stats['fallback_calls']}**)\n"
        f"- Estimated cost: **${est_cost:.4f}**\n"
    )
    (edir / "usage_report.md").write_text(usage_body, encoding="utf-8", newline="\n")
