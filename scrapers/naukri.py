"""Fast card-first Naukri.com scraper (Playwright, shared persistent browser_profile/).

Selectors verified against live naukri.com on 2026-12-08:
  search card  .cust-job-tuple -> a.title, [class*=comp-name], [class*=locWdth],
               [class*=expwdth], [class*=job-post-day], tag list, [class*=job-desc] snippet
  job page     [class*=dang-inner-html] (description), #apply-button (direct apply)
  URLs         /{query}-jobs[-{page}]?k=..&experience=N&jobAge=D
               /{query}-jobs-in-{city}[-{page}]?k=..&l={city}&...   (non-India location)

Every card is checked BEFORE opening its page: title filter, minimum experience
on the card ("3-6 Yrs" > --exp, or a wide "2-7 Yrs" band), and jobs already in jobs.db.
"""

import re
from urllib.parse import quote, unquote

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from core.browser import AccessRestricted, StopRequested, check_access
from core.matcher import card_experience_range, evaluate_job, range_too_senior, title_skip_reason
from scrapers import ScrapeContext, human_pause, report_result

SITE = "Naukri"
CARD = ".cust-job-tuple"
DESCRIPTION = '[class*="dang-inner-html"]'
MAX_PAGES = 5

_CARDS_JS = r"""
cards => cards.map(card => {
    const text = sel => { const el = card.querySelector(sel); return el ? el.innerText.trim() : ""; };
    const link = card.querySelector("a.title");
    return {
        title: link ? link.innerText.trim() : "",
        job_url: link ? link.href : "",
        company: text('[class*="comp-name"]'),
        location: text('[class*="locWdth"]') || text('[class*="loc"]'),
        experience: text('[class*="expwdth"]'),
        posted_text: text('[class*="job-post-day"]'),
        snippet: text('[class*="job-desc"]'),
        tags: Array.from(card.querySelectorAll('[class*="tag"] li')).map(li => li.innerText.trim()),
    };
})
"""


def _slug(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def search_url(query, opts, page_number=1):
    """Naukri search URL with experience, freshness and (non-India) location filters."""
    path = f"{_slug(query)}-jobs"
    params = f"k={quote(query)}"
    location = (opts.location or "").strip()
    if location and location.lower() != "india":
        path += f"-in-{_slug(location)}"
        params += f"&l={quote(location.lower())}"
    if page_number > 1:
        path += f"-{page_number}"
    return f"https://www.naukri.com/{path}?{params}&experience={opts.exp}&jobAge={max(1, opts.days)}"


def card_skip_reason(ctx, card):
    """Why a card can be skipped without opening it (None = open it). No DB query: uses ctx.seen."""
    if not card["title"] or not card["job_url"]:
        return "unreadable card"
    reason = title_skip_reason(card["title"], ctx.opts.allow_intern, ctx.rules)
    if reason:
        return reason
    years = card_experience_range(card["experience"])
    if years and years[0] > ctx.opts.exp:
        return f"needs {card['experience']}"
    if years and range_too_senior(years[0], years[1], ctx.opts.exp):      # "2-7 Yrs" for 2 years
        return f"mid-senior range {card['experience']}"
    if ctx.seen.seen(job_url=card["job_url"], title=card["title"], company=card["company"]):
        return "already seen"
    return None


async def read_cards(page):
    try:
        await page.locator(CARD).first.wait_for(state="visible", timeout=15000)
    except PlaywrightTimeoutError:
        return []
    cards = await page.locator(CARD).evaluate_all(_CARDS_JS)
    for card in cards:
        card["company"] = unquote(card["company"])
    return cards


async def read_job_page(page, job_url):
    """Open a job page. Returns (description, apply_type)."""
    await page.goto(job_url, wait_until="domcontentloaded")
    await check_access(page, SITE)
    description = page.locator(DESCRIPTION).first
    await description.wait_for(state="visible", timeout=15000)
    text = (await description.inner_text()).strip()
    if await page.locator("#apply-button").count():
        apply_type = "Naukri Direct"
    elif await page.get_by_role("button", name=re.compile(r"company site", re.IGNORECASE)).count():
        apply_type = "External"
    else:
        apply_type = ""
    return text, apply_type


async def scrape_card(page, card, query, ctx):
    description, apply_type = await read_job_page(page, card["job_url"])
    job = {
        "source": "naukri",
        "title": card["title"],
        "company": card["company"],
        "location": card["location"],
        "job_url": card["job_url"],
        "search_query": query,
        "posted_text": card["posted_text"],
        "apply_type": apply_type,
        # The card's "0-2 Yrs" is the most reliable experience signal on Naukri.
        "description": f"Experience: {card['experience']}\nSkills: {', '.join(card['tags'])}\n{description}",
    }
    return evaluate_job(job, ctx.opts.exp, ctx.rules)


async def scrape_query(page, ctx, query, limit):
    """Scrape one query page by page until `limit` relevant new jobs are saved."""
    saved, seen_urls = 0, set()
    for page_number in range(1, MAX_PAGES + 1):
        await page.goto(search_url(query, ctx.opts, page_number), wait_until="domcontentloaded")
        await check_access(page, SITE)
        cards = await read_cards(page)
        page_urls = {card["job_url"] for card in cards}
        if not cards or page_urls <= seen_urls:     # Naukri repeats the last page past the end
            break
        seen_urls |= page_urls
        todo = []
        for card in cards:
            reason = card_skip_reason(ctx, card)
            if reason:
                print(f"  skip: {card['title'][:60]} [{reason}]")
            else:
                todo.append(card)
        print(f"[{SITE}] {query!r} page {page_number}: {len(cards)} cards, {len(todo)} to open")
        await ctx.emit("progress", f"[{SITE}] '{query}' page {page_number}: {len(cards)} cards, "
                                   f"{len(todo)} to open")
        for card in todo:
            if saved >= limit or ctx.stopped():
                return saved
            print(f"\n[{SITE}] {card['title']} | {card['company']} | {card['experience']} | {card['location']}")
            try:
                job = await scrape_card(page, card, query, ctx)
            except AccessRestricted:
                raise
            except Exception as error:  # noqa: BLE001 - logged; job skipped
                print(f"  [{SITE}] could not read {card['job_url']}: {error}")
                continue
            saved_relevant = ctx.save(job)
            saved += saved_relevant
            await report_result(ctx, SITE, job, saved_relevant)
            await human_pause()
        if saved >= limit or ctx.stopped():
            break
    return saved


async def scrape(page, ctx, queries, limit):
    """Scrape Naukri for every query. Returns relevant new jobs saved (<= limit)."""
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
                await ctx.wait_until_clear(page, SITE, error)   # then retry this query
            except Exception as error:  # noqa: BLE001 - one query failing must not stop the others
                print(f"[{SITE}] query {query!r} stopped with error: {error}")
                await ctx.emit("error", f"[{SITE}] query '{query}' stopped: {error}")
                break
    print(f"[{SITE}] relevant new jobs: {total}")
    return total
