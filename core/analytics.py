"""Job-search & application analytics across jobs, pipeline stages, sources, skills, posts, and runs."""

from collections import Counter
from datetime import date, timedelta

from core import pipeline


def _cutoff(days):
    if not days or int(days) <= 0:
        return None
    return (date.today() - timedelta(days=int(days) - 1)).isoformat()


def _base_source(source):
    s = (source or "unknown").strip().lower()
    return s.split(":", 1)[0] if ":" in s else s


def compute_analytics(engine, days=30):
    """Return full analytics payload for the requested lookback window (`days=0` means all time)."""
    cutoff = _cutoff(days)
    where = " WHERE scraped_date >= ?" if cutoff else ""
    params = [cutoff] if cutoff else []

    jobs = engine.fetchall(
        "SELECT id, source, experience_decision, resume_fit, match_score, matched_skills, "
        "apply_status, pipeline_stage, scraped_date, applied_at "
        f"FROM jobs{where}",
        params,
    )

    total_jobs = len(jobs)
    actionable = 0
    strong_matches = 0
    good_matches = 0
    score_sum = 0
    stage_counts = Counter()
    by_source_map = {}
    skill_total = Counter()
    skill_applied = Counter()
    daily_scraped = Counter()
    daily_applied = Counter()
    buckets = {"85-100%": 0, "70-84%": 0, "50-69%": 0, "0-49%": 0}

    for j in jobs:
        fit = j.get("resume_fit") or ""
        dec = j.get("experience_decision") or ""
        status = j.get("apply_status") or "NEW"
        stage = (j.get("pipeline_stage") or ("APPLIED" if status == "APPLIED" else "DISCOVERED")).upper()
        score = int(j.get("match_score") or 0)
        is_actionable = dec in ("SCRAPE_ELIGIBLE", "REVIEW_UNKNOWN") and fit in ("STRONG_MATCH", "GOOD_MATCH") and status != "FILTERED"

        if is_actionable:
            actionable += 1
        if fit == "STRONG_MATCH":
            strong_matches += 1
        elif fit == "GOOD_MATCH":
            good_matches += 1
        score_sum += score
        stage_counts[stage] += 1

        if score >= 85:
            buckets["85-100%"] += 1
        elif score >= 70:
            buckets["70-84%"] += 1
        elif score >= 50:
            buckets["50-69%"] += 1
        else:
            buckets["0-49%"] += 1

        src = _base_source(j.get("source"))
        s_rec = by_source_map.setdefault(src, {
            "source": src, "total": 0, "actionable": 0, "strong": 0, "applied": 0, "_score_sum": 0
        })
        s_rec["total"] += 1
        s_rec["actionable"] += 1 if is_actionable else 0
        s_rec["strong"] += 1 if fit == "STRONG_MATCH" else 0
        s_rec["applied"] += 1 if status == "APPLIED" else 0
        s_rec["_score_sum"] += score

        sdate = j.get("scraped_date")
        if sdate:
            daily_scraped[sdate] += 1
        adate = (j.get("applied_at") or "")[:10]
        if adate and (not cutoff or adate >= cutoff):
            daily_applied[adate] += 1

        for raw_skill in (j.get("matched_skills") or "").split(","):
            sk = raw_skill.strip()
            if sk:
                skill_total[sk] += 1
                if status == "APPLIED":
                    skill_applied[sk] += 1

    shortlisted = stage_counts["SHORTLISTED"]
    applied_stage = stage_counts["APPLIED"]
    screening = stage_counts["SCREENING"]
    interview = stage_counts["INTERVIEW"]
    offer = stage_counts["OFFER"]
    rejected = stage_counts["REJECTED"]
    total_applied = applied_stage + screening + interview + offer + (
        sum(1 for j in jobs if j.get("apply_status") == "APPLIED" and (j.get("pipeline_stage") or "").upper() == "REJECTED")
    )
    responded = screening + interview + offer
    interviewed = interview + offer

    by_source = []
    for rec in sorted(by_source_map.values(), key=lambda r: (-r["total"], r["source"])):
        avg = round(rec.pop("_score_sum") / rec["total"]) if rec["total"] else 0
        rec["avg_score"] = avg
        by_source.append(rec)

    window_days = min(int(days), 30) if days and int(days) > 0 else 14
    today = date.today()
    daily_activity = []
    for offset in range(window_days - 1, -1, -1):
        d = (today - timedelta(days=offset)).isoformat()
        daily_activity.append({"date": d, "scraped": daily_scraped[d], "applied": daily_applied[d]})

    posts_where = " WHERE status != 'FILTERED'" + (" AND scraped_date >= ?" if cutoff else "")
    posts = engine.fetchall(
        f"SELECT status, has_email, has_phone FROM hiring_posts{posts_where}",
        params,
    )
    posts_summary = {
        "total": len(posts),
        "with_email": sum(1 for p in posts if p.get("has_email")),
        "with_phone": sum(1 for p in posts if p.get("has_phone")),
        "contacted": sum(1 for p in posts if p.get("status") == "CONTACTED"),
    }

    runs_where = " WHERE substr(started_at, 1, 10) >= ?" if cutoff else ""
    runs = engine.fetchall(f"SELECT status, total_saved, total_filtered FROM scrape_runs{runs_where}", params)
    runs_summary = {
        "total": len(runs),
        "completed": sum(1 for r in runs if r.get("status") == "COMPLETED"),
        "stopped": sum(1 for r in runs if r.get("status") == "STOPPED"),
        "failed": sum(1 for r in runs if r.get("status") == "FAILED"),
        "total_saved": sum(int(r.get("total_saved") or 0) for r in runs),
        "total_filtered": sum(int(r.get("total_filtered") or 0) for r in runs),
    }

    return {
        "days": int(days or 0),
        "summary": {
            "total_jobs": total_jobs,
            "actionable_jobs": actionable,
            "strong_matches": strong_matches,
            "good_matches": good_matches,
            "avg_match_score": round(score_sum / total_jobs) if total_jobs else 0,
            "shortlisted": shortlisted,
            "applied": total_applied,
            "screening": screening,
            "interview": interview,
            "offer": offer,
            "rejected": rejected,
            "response_rate": round(100 * responded / total_applied, 1) if total_applied else 0.0,
            "interview_rate": round(100 * interviewed / total_applied, 1) if total_applied else 0.0,
            "due_reminders": pipeline.due_reminders_count(engine),
        },
        "funnel": [
            {"stage": "DISCOVERED", "label": "Discovered", "count": total_jobs},
            {"stage": "ACTIONABLE", "label": "Strong / Good Fit", "count": actionable},
            {"stage": "SHORTLISTED", "label": "Shortlisted", "count": shortlisted + total_applied},
            {"stage": "APPLIED", "label": "Applied", "count": total_applied},
            {"stage": "SCREENING", "label": "Screening", "count": screening + interview + offer},
            {"stage": "INTERVIEW", "label": "Interview", "count": interview + offer},
            {"stage": "OFFER", "label": "Offer", "count": offer},
        ],
        "daily_activity": daily_activity,
        "by_source": by_source,
        "score_buckets": [{"label": k, "count": v} for k, v in buckets.items()],
        "top_skills": [
            {"skill": skill, "total": count, "applied": skill_applied[skill]}
            for skill, count in skill_total.most_common(15)
        ],
        "posts_summary": posts_summary,
        "runs_summary": runs_summary,
    }
