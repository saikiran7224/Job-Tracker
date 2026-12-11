"""Foundit (formerly Monster India) scraper (Playwright, shared persistent browser_profile/).

Card-first pre-filtering (title, experience range, SeenCache) before opening job pages.
"""

import re
from urllib.parse import quote_plus

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from core.browser import AccessRestricted, StopRequested, check_access
from core.matcher import card_experience_range, evaluate_job, range_too_senior, title_skip_reason
from scrapers import ScrapeContext, human_pause, report_result

SITE = "Foundit"
CARD = ".srpResultCardContainer, [class*='cardContainer'], article[class*='job']"
DESCRIPTION = ".jobDescription, [class*='jobDescription'], [class*='job-desc']"
MAX_PAGES = 4

_CARDS_JS = r"""
cards => cards.map(card => {
    const text = sel => { const el = card.querySelector(sel); return el ? el.innerText.trim() : ""; };
    const link = card.querySelector("a[href*='job/'], a.jobTitle, .jobTitle a, h3 a");
    return {
        title: text(".jobTitle, h3") || (link ? link.innerText.trim() : ""),
        job_url: link ? link.href : "",
        company: text(".companyName, [class*='companyName']"),
        location: text(".details .location, [class*='location']"),
        experience: text(".exp, [class*='experience']"),
        posted_text: text(".postedText, [class*='posted']"),
        snippet: text(".jobDescription, [class*='snippet']"),
    };
})
"""


def search_url(query, opts, page_number=1):
    params = f"query={quote_plus(query)}&experienceRanges=0~{max(1, opts.exp)}"
    location = (opts.location or "").strip()
    if location and location.lower() != "india":
        params += f"&locations={quote_plus(location)}"
    if page_number > 1:
        params += f"&start={(page_number - 1) * 20}"
    if opts.days <= 1:
        params += "&jobFreshness=1"
    elif opts.days <= 3:
        params += "&jobFreshness=3"
    elif opts.days <= 7:
        params += "&jobFreshness=7"
    return f"https://www.foundit.in/srp/results?{params}"


def card_skip_reason(ctx, card):
    if not card.get("title") or not card.get("job_url"):
        return "unreadable card"
    reason = title_skip_reason(card["title"], ctx.opts.allow_intern, ctx.rules)
    if reason:
        return reason
    years = card_experience_range(card.get("experience", ""))
    if years and years[0] > ctx.opts.exp:
        return f"needs {card['experience']}"
    if years and range_too_senior(years[0], years[1], ctx.opts.exp):
        return f"mid-senior range {card['experience']}"
    if ctx.seen.seen(job_url=card["job_url"], title=card["title"], company=card.get("company")):
        return "already seen"
    return None


async def read_cards(page):
    try:
        await page.locator(CARD).first.wait_for(state="visible", timeout=15000)
    except PlaywrightTimeoutError:
        return []
    return await page.locator(CARD).evaluate_all(_CARDS_JS)


async def read_job_page(page, job_url):
    await page.goto(job_url, wait_until="domcontentloaded")
    await check_access(page, SITE)
    desc = page.locator(DESCRIPTION).first
    try:
        await desc.wait_for(state="visible", timeout=12000)
        text = (await desc.inner_text()).strip()
    except PlaywrightTimeoutError:
        text = ""
    apply_btn = page.get_by_role("button", name=re.compile(r"apply", re.IGNORECASE))
    apply_type = "Foundit Direct" if await apply_btn.count() else ""
    return text, apply_type


async def scrape_query(page, ctx, query, limit):
    saved = 0
    for page_number in range(1, MAX_PAGES + 1):
        await page.goto(search_url(query, ctx.opts, page_number), wait_until="domcontentloaded")
        await check_access(page, SITE)
        cards = await read_cards(page)
        if not cards:
            break
        todo = []
        for card in cards:
            reason = card_skip_reason(ctx, card)
            if reason:
                print(f"  skip: {card['title'][:60]} [{reason}]")
            else:
                todo.append(card)
        print(f"[{SITE}] {query!r} page {page_number}: {len(cards)} cards, {len(todo)} to open")
        await ctx.emit("progress", f"[{SITE}] '{query}' page {page_number}: {len(cards)} cards, {len(todo)} to open")
        for card in todo:
            if saved >= limit or ctx.stopped():
                return saved
            try:
                description, apply_type = await read_job_page(page, card["job_url"])
            except AccessRestricted:
                raise
            except Exception as error:  # noqa: BLE001
                print(f"  [{SITE}] could not read {card['job_url']}: {error}")
                continue
            exp_line = f"Experience: {card['experience']}\n" if card.get("experience") else ""
            job = evaluate_job({
                "source": "foundit",
                "title": card["title"],
                "company": card.get("company") or "",
                "location": card.get("location") or "",
                "job_url": card["job_url"],
                "search_query": query,
                "posted_text": card.get("posted_text") or "",
                "apply_type": apply_type,
                "description": f"{exp_line}{description or card.get('snippet') or ''}",
            }, ctx.opts.exp, ctx.rules)
            saved_relevant = ctx.save(job)
            saved += saved_relevant
            await report_result(ctx, SITE, job, saved_relevant)
            await human_pause()
        if saved >= limit or ctx.stopped():
            break
    return saved


async def scrape(page, ctx, queries, limit):
    """Scrape Foundit for every query. Returns relevant new jobs saved (<= limit)."""
    ctx = ctx or ScrapeContext()
    total = 0
    for query in queries:
        if total >= limit or ctx.stopped():
            break
        for _attempt in range(3):
            try:
                total += await scrape_query(page, ctx, query, limit - total)
                break
            except StopRequested:
                return total
            except AccessRestricted as error:
                await ctx.wait_until_clear(page, SITE, error)
            except Exception as error:  # noqa: BLE001
                print(f"[{SITE}] query {query!r} stopped with error: {error}")
                await ctx.emit("error", f"[{SITE}] query '{query}' stopped: {error}")
                break
    print(f"[{SITE}] relevant new jobs: {total}")
    return total
