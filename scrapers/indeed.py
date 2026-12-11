"""Indeed scraper (Playwright, shared persistent browser_profile/).

Uses in.indeed.com when location is India (or an Indian city), else www.indeed.com.
Checks title & seen-cache before opening/clicking cards, and pauses via
check_access() if Cloudflare / CAPTCHA appears (never bypassed).
"""

import re
from urllib.parse import quote_plus

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from core.browser import AccessRestricted, StopRequested, check_access
from core.matcher import card_experience_range, evaluate_job, range_too_senior, title_skip_reason
from scrapers import ScrapeContext, human_pause, report_result

SITE = "Indeed"
CARD = 'div.job_seen_beacon, li[class*="css-"] div[data-jk], td.resultContent'
DETAIL_BOX = "#jobDescriptionText"
MAX_PAGES = 3

_CARDS_JS = r"""
cards => cards.map(card => {
    const text = sel => { const el = card.querySelector(sel); return el ? el.innerText.trim() : ""; };
    const link = card.querySelector("a[data-jk], h2.jobTitle a, a.jcs-JobTitle");
    const jk = (link && link.getAttribute("data-jk")) || card.getAttribute("data-jk") || "";
    const titleEl = card.querySelector("h2.jobTitle span[title], h2.jobTitle");
    return {
        id: jk,
        title: titleEl ? (titleEl.getAttribute("title") || titleEl.innerText.trim()) : (link ? link.innerText.trim() : ""),
        job_url: link ? link.href : (jk ? `${location.origin}/viewjob?jk=${jk}` : ""),
        company: text('[data-testid="company-name"], .companyName'),
        location: text('[data-testid="text-location"], .companyLocation'),
        posted_text: text('[data-testid="myJobsStateDate"], .date'),
        snippet: text('.job-snippet, [class*="job-snippet"], ul'),
        salary_text: text('[data-testid="attribute_snippet_testid"], .salary-snippet-container'),
    };
})
"""


def _base_domain(location):
    loc = (location or "").strip().lower()
    if not loc or "india" in loc or any(c in loc for c in (
        "bengaluru", "bangalore", "pune", "mumbai", "hyderabad", "chennai", "delhi", "noida", "gurgaon", "kolkata"
    )):
        return "https://in.indeed.com"
    return "https://www.indeed.com"


def search_url(query, opts, page_number=1):
    """Indeed search URL with location, freshness (`fromage=days`), and pagination (`start`)."""
    base = _base_domain(opts.location)
    start = max(0, (page_number - 1) * 10)
    params = f"q={quote_plus(query)}&l={quote_plus(opts.location or 'India')}&fromage={max(1, opts.days)}"
    if start:
        params += f"&start={start}"
    return f"{base}/jobs?{params}"


def canonical_job_url(url, location="India"):
    match = re.search(r"[?&](?:jk|vjk)=([a-zA-Z0-9]+)", url or "")
    if match:
        return f"{_base_domain(location)}/viewjob?jk={match.group(1)}"
    return url or ""


def card_skip_reason(ctx, card):
    """Why a card can be skipped without opening it (None = open it)."""
    if not card.get("title") or not card.get("job_url"):
        return "unreadable card"
    reason = title_skip_reason(card["title"], ctx.opts.allow_intern, ctx.rules)
    if reason:
        return reason
    years = card_experience_range(card.get("snippet", ""))
    if years and years[0] > ctx.opts.exp:
        return f"needs {years[0]}+ yrs"
    if years and range_too_senior(years[0], years[1], ctx.opts.exp):
        return f"mid-senior range {years[0]}-{years[1]} yrs"
    url = canonical_job_url(card["job_url"], ctx.opts.location)
    if ctx.seen.seen(job_url=url, title=card["title"], company=card.get("company")):
        return "already seen"
    return None


async def read_cards(page):
    try:
        await page.locator(CARD).first.wait_for(state="visible", timeout=15000)
    except PlaywrightTimeoutError:
        return []
    cards = await page.locator(CARD).evaluate_all(_CARDS_JS)
    unique = {}
    for card in cards:
        key = card.get("id") or card.get("job_url")
        if key:
            unique.setdefault(key, card)
    return list(unique.values())


async def read_job_page(page, job_url):
    await page.goto(job_url, wait_until="domcontentloaded")
    await check_access(page, SITE)
    desc = page.locator(DETAIL_BOX).first
    try:
        await desc.wait_for(state="visible", timeout=12000)
        text = (await desc.inner_text()).strip()
    except PlaywrightTimeoutError:
        text = ""
    apply_type = "Indeed Apply" if await page.locator("#indeedApplyButton, button[id*='indeedApply']").count() else "External"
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
            url = canonical_job_url(card["job_url"], ctx.opts.location)
            try:
                description, apply_type = await read_job_page(page, url)
            except AccessRestricted:
                raise
            except Exception as error:  # noqa: BLE001
                print(f"  [{SITE}] could not read {url}: {error}")
                continue
            job = evaluate_job({
                "source": "indeed",
                "title": card["title"],
                "company": card.get("company") or "",
                "location": card.get("location") or "",
                "job_url": url,
                "search_query": query,
                "posted_text": card.get("posted_text") or "",
                "apply_type": apply_type,
                "salary_text": card.get("salary_text") or "",
                "description": description or card.get("snippet") or "",
            }, ctx.opts.exp, ctx.rules)
            saved_relevant = ctx.save(job)
            saved += saved_relevant
            await report_result(ctx, SITE, job, saved_relevant)
            await human_pause()
        if saved >= limit or ctx.stopped():
            break
    return saved


async def scrape(page, ctx, queries, limit):
    """Scrape Indeed for every query. Returns relevant new jobs saved (<= limit)."""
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
