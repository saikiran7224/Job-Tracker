"""One scrape run, shared by the CLI (`main.py scrape`) and the web UI.

  params  = resolve_params(engine, overrides)          # app_config "search" + CLI/UI overrides
  summary = await run_scrape(engine, params, on_status=..., stop_event=..., dry_run=False)

  summary = await run_posts_scrape(engine, resolve_posts_params(engine, overrides), ...)   # hiring posts

A run: creates a scrape_runs row, loads SeenCache once, runs each selected source
in order with its share of --total (unused quota rolls forward), in ONE persistent
browser context, then records COMPLETED / STOPPED / FAILED.
"""

import math

from core import storage
from scrapers import ScrapeContext, SearchOptions

SOURCES = ("linkedin", "naukri", "google", "indeed", "foundit", "remotive")
API_ONLY_SOURCES = {"remotive"}


def next_quota(total, n_sources, index, collected):
    """Quota for source #index: an even share plus whatever earlier sources left unused.

    Equivalent to min(remaining, ceil(total/n) * (index+1) - collected).
    """
    share = math.ceil(total / max(1, n_sources))
    return max(0, min(total - collected, share * (index + 1) - collected))


def resolve_params(engine, overrides=None):
    """Stored search config + non-empty overrides -> validated run parameters."""
    search = storage.get_config(engine, "search", {}) if engine is not None else {}
    overrides = {k: v for k, v in (overrides or {}).items() if v not in (None, "", [])}
    params = {
        "sources": search.get("sources", ["linkedin", "naukri", "google"]),
        "queries": search.get("queries", []),
        "total": search.get("total_jobs", 50),
        "days": search.get("freshness_days", 1),
        "exp": search.get("max_experience_years", 2),
        "location": search.get("location", "India"),
        "allow_intern": search.get("allow_intern", False),
        "strict_experience": search.get("strict_experience", False),
    }
    params.update(overrides)
    params["sources"] = [s for s in params["sources"] if s in SOURCES]
    params["queries"] = [q.strip() for q in params["queries"] if q and q.strip()]
    params["total"], params["days"], params["exp"] = (int(params["total"]), int(params["days"]),
                                                      int(params["exp"]))
    if not params["sources"]:
        raise ValueError("Select at least one source")
    if not params["queries"]:
        raise ValueError("No job titles to search for yet: upload your resume in Setup & Resume, or add a job title")
    if params["total"] < 1:
        raise ValueError("Total jobs must be at least 1")
    return params


async def _run_source(source, page, ctx, queries, quota):
    from scrapers import foundit, google_jobs, indeed, linkedin, naukri, remotive

    module = {
        "linkedin": linkedin,
        "naukri": naukri,
        "google": google_jobs,
        "indeed": indeed,
        "foundit": foundit,
        "remotive": remotive,
    }[source]
    return await module.scrape(page, ctx, queries, quota)


async def run_scrape(engine, params, on_status=None, stop_event=None, dry_run=False, launch=None):
    """Run every selected source. Returns a summary dict (also stored in scrape_runs)."""
    from playwright.async_api import async_playwright

    from core.browser import launch_context

    launch = launch or launch_context
    ctx = ScrapeContext(
        engine=engine, opts=SearchOptions(params["days"], params["exp"], params["location"],
                                          params.get("allow_intern", False),
                                          bool(params.get("strict_experience", False))),
        rules=storage.load_rules(engine, params.get("allow_intern")), seen=storage.SeenCache.load(engine),
        dry_run=dry_run, stop_event=stop_event, on_status=on_status)
    if not dry_run:
        ctx.run_id = storage.create_run(engine, params["sources"], params, params["total"])
    await ctx.emit("run_started", f"Run started: target {params['total']} from {', '.join(params['sources'])} "
                                  f"({len(ctx.seen)} jobs already known)", run_id=ctx.run_id)

    by_source, status, error = {}, "COMPLETED", None
    needs_browser = any(s not in API_ONLY_SOURCES for s in params["sources"])
    try:
        async def _execute(playwright=None):
            context = page = None
            try:
                for index, source in enumerate(params["sources"]):
                    quota = next_quota(params["total"], len(params["sources"]), index, ctx.saved)
                    if quota <= 0 or ctx.stopped():
                        break
                    print(f"\n===== {source.upper()}: target {quota} relevant new job(s) =====")
                    await ctx.emit("source_started", f"{source}: looking for {quota} relevant new job(s)",
                                   source=source, quota=quota, saved=ctx.saved, filtered=ctx.filtered)
                    if source not in API_ONLY_SOURCES and context is None:
                        context, page = await launch(playwright)
                    try:
                        got = await _run_source(source, page if source not in API_ONLY_SOURCES else None,
                                                ctx, params["queries"], quota)
                    except Exception as exc:  # noqa: BLE001 - one source failing must not stop the rest
                        print(f"[{source}] stopped with error: {exc}")
                        await ctx.emit("error", f"{source} stopped with error: {exc}")
                        got = 0
                    by_source[source] = got
                    await ctx.emit("source_finished", f"{source}: {got} relevant new job(s)",
                                   source=source, saved=ctx.saved, filtered=ctx.filtered)
            finally:
                if context:
                    await context.close()

        if needs_browser:
            async with async_playwright() as playwright:
                await _execute(playwright)
        else:
            await _execute(None)
        if ctx.stopped():
            status = "STOPPED"
    except Exception as exc:  # noqa: BLE001 - recorded on the run
        status, error = "FAILED", f"{type(exc).__name__}: {exc}"
        await ctx.emit("error", f"Run failed: {error}")
    if not dry_run:
        storage.finish_run(engine, ctx.run_id, status, ctx.saved, ctx.filtered, error)
    summary = {"run_id": ctx.run_id, "status": status, "saved": ctx.saved, "filtered": ctx.filtered,
               "target": params["total"], "by_source": by_source, "error": error}
    await ctx.emit("run_finished", f"Run {status.lower()}: {ctx.saved}/{params['total']} relevant new jobs, "
                                   f"{ctx.filtered} filtered", **summary)
    return summary


# ============================================================
# LINKEDIN HIRING POSTS
# ============================================================

POSTS_DEFAULT_TOTAL = 30


def resolve_posts_params(engine, overrides=None):
    """Posts run parameters: your target titles (searched as "<title> hiring"), max posts, freshness."""
    search = storage.get_config(engine, "search", {}) if engine is not None else {}
    overrides = {k: v for k, v in (overrides or {}).items() if v not in (None, "", [])}
    params = {
        "queries": search.get("queries", []),
        "total": POSTS_DEFAULT_TOTAL,
        "days": 1,
        "exp": search.get("max_experience_years", 2),
        "allow_intern": search.get("allow_intern", False),
        "strict_experience": search.get("strict_experience", False),
    }
    params.update(overrides)
    params["queries"] = [q.strip() for q in params["queries"] if q and q.strip()]
    params["total"], params["days"], params["exp"] = int(params["total"]), int(params["days"]), int(params["exp"])
    if not params["queries"]:
        raise ValueError("No job titles to search for yet: upload your resume in Setup & Resume, or type a query")
    if not 1 <= params["total"] <= 500:
        raise ValueError("Max posts must be between 1 and 500")
    if params["days"] < 1:
        raise ValueError("Posted within must be at least 1 day")
    return params


async def run_posts_scrape(engine, params, on_status=None, stop_event=None, dry_run=False, launch=None):
    """Collect LinkedIn hiring posts. Returns a summary dict (also stored in scrape_runs, run_type 'posts')."""
    from playwright.async_api import async_playwright

    from core.browser import launch_context
    from scrapers import linkedin_posts

    launch = launch or launch_context
    ctx = ScrapeContext(
        engine=engine, opts=SearchOptions(params["days"], params["exp"], "", params.get("allow_intern", False),
                                          bool(params.get("strict_experience", False))),
        rules=storage.load_rules(engine, params.get("allow_intern")), seen=storage.SeenPosts.load(engine),
        dry_run=dry_run, stop_event=stop_event, on_status=on_status)
    if not dry_run:
        ctx.run_id = storage.create_run(engine, ["linkedin_posts"], params, params["total"], run_type="posts")
    await ctx.emit("run_started", f"Hiring posts run started: target {params['total']} posts "
                                  f"({len(ctx.seen)} posts already known)", run_id=ctx.run_id)
    await ctx.emit("source_started", f"linkedin posts: looking for {params['total']} new hiring post(s)",
                   source="linkedin_posts", quota=params["total"], saved=0, filtered=0)
    status, error = "COMPLETED", None
    try:
        async with async_playwright() as playwright:
            context, page = await launch(playwright)
            try:
                await linkedin_posts.scrape(page, ctx, params["queries"], params["total"])
            finally:
                await context.close()
        if ctx.stopped():
            status = "STOPPED"
    except Exception as exc:  # noqa: BLE001 - recorded on the run
        status, error = "FAILED", f"{type(exc).__name__}: {exc}"
        await ctx.emit("error", f"Run failed: {error}")
    if not dry_run:
        storage.finish_run(engine, ctx.run_id, status, ctx.saved, ctx.filtered, error)
    summary = {"run_id": ctx.run_id, "status": status, "saved": ctx.saved, "filtered": ctx.filtered,
               "target": params["total"], "by_source": {"linkedin_posts": ctx.saved}, "error": error,
               "run_type": "posts"}
    await ctx.emit("run_finished", f"Run {status.lower()}: {ctx.saved}/{params['total']} new hiring posts, "
                                   f"{ctx.filtered} filtered", **summary)
    return summary
