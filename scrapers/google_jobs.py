"""Google Jobs (google.com/search?...&udm=8) scraper.

Google's Jobs panel aggregates LinkedIn, Indeed, Shine, Foundit, Glassdoor, Apna and
company career sites. Selectors verified against the live page on 2026-12-08
(Google's CSS class names are obfuscated, so only structural hooks are used):
  * card:   div[data-share-url*="htidocid"]   (htidocid = stable Google job id)
            -> [role=button][aria-haspopup=dialog] with child divs [title, company, "Location • via X"]
            -> a line like "6 hours ago" / "3 days ago"
  * date:   Google's own "Date posted" chips rewrite the query text:
            "since yesterday" / "in the last 3 days" / "in the last week" / "in the last month"
  * click a card -> a visible [data-encoded-docid="<id>"] group with h2 "Job description"
            and visible a[title^="Apply"] links ("Apply on LinkedIn", "Apply directly on Shine")
  * scrolling to the last card loads 10 more cards
  * blocked: google.com/sorry/ "unusual traffic" page -> AccessRestricted -> user solves it
"""

import re
from urllib.parse import quote_plus, unquote

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from core.browser import AccessRestricted, StopRequested, check_access
from core.matcher import evaluate_job, is_fresh, title_skip_reason
from scrapers import ScrapeContext, human_pause, report_result

SITE = "Google Jobs"
CARD = 'div[data-share-url*="htidocid"]'
CARD_BUTTON = '[role="button"][aria-haspopup="dialog"]'
MAX_CARDS_PER_QUERY = 60

KNOWN_BOARDS = {
    "linkedin": "linkedin", "indeed": "indeed", "naukri": "naukri", "shine": "shine",
    "foundit": "foundit", "monster": "foundit", "glassdoor": "glassdoor", "apna": "apna",
    "wellfound": "wellfound", "instahyre": "instahyre", "timesjobs": "timesjobs",
    "cutshort": "cutshort", "hirist": "hirist", "bebee": "bebee", "jobrapido": "jobrapido",
    "iimjobs": "iimjobs", "freshersworld": "freshersworld", "ziprecruiter": "ziprecruiter",
}

_CARDS_JS = r"""
cards => cards.map(card => {
    const share = card.getAttribute("data-share-url") || "";
    const match = share.match(/htidocid=([^&#]+)/);
    const button = card.querySelector('[role="button"][aria-haspopup="dialog"]');
    return {
        id: match ? decodeURIComponent(match[1]) : "",
        share_url: share,
        header: button ? Array.from(button.children).map(d => d.innerText.trim()) : [],
        lines: card.innerText.split("\n").map(s => s.trim()).filter(Boolean),
    };
})
"""

# Detail of the clicked job: description from its visible group, visible Apply links.
_DETAIL_JS = r"""
id => {
    const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    const group = Array.from(document.querySelectorAll("[data-encoded-docid]"))
        .find(g => g.getAttribute("data-encoded-docid") === id && visible(g)
                   && Array.from(g.querySelectorAll("h2")).some(h => /job description/i.test(h.textContent)));
    if (!group) return null;
    const h2 = Array.from(group.querySelectorAll("h2")).find(h => /job description/i.test(h.textContent));
    const parts = Array.from(h2.parentElement.children)
        .filter(el => el !== h2 && !/^\s*(\.\.\.|…)\s*$/.test(el.textContent))
        .map(el => { const c = el.cloneNode(true); c.querySelectorAll("br").forEach(b => b.replaceWith("\n")); return c.textContent; });
    const links = Array.from(document.querySelectorAll('a[title^="Apply"]')).filter(visible)
        .map(a => ({label: a.title, url: a.href}));
    return {description: parts.join("").trim(), links};
}
"""

_VISIBLE_GROUP_JS = r"""
id => Array.from(document.querySelectorAll("[data-encoded-docid]"))
    .some(g => g.getAttribute("data-encoded-docid") === id && (g.offsetWidth || g.offsetHeight))
"""


# ============================================================
# PURE HELPERS (unit-tested)
# ============================================================

def date_phrase(days):
    """Google's own date-filter wording for the query text."""
    if days <= 1:
        return "since yesterday"
    if days <= 3:
        return "in the last 3 days"
    if days <= 7:
        return "in the last week"
    return "in the last month"


def search_url(query, opts):
    q = f"{query} jobs in {opts.location} {date_phrase(opts.days)}"
    return f"https://www.google.com/search?q={quote_plus(q)}&udm=8"


_POSTED_RE = re.compile(r"\b(?:ago|yesterday|today|just posted)\b", re.IGNORECASE)


def parse_card(raw):
    """Raw card data from the page -> {id, title, company, location, via, posted_text, share_url}."""
    header = [h for h in raw.get("header", []) if h]
    title = header[0] if header else ""
    company = header[1] if len(header) > 1 else ""
    place = header[2] if len(header) > 2 else ""
    location, _, via = place.partition("•")
    via = re.sub(r"^\s*via\s+", "", via.strip(), flags=re.IGNORECASE)
    posted = next((line for line in raw.get("lines", []) if _POSTED_RE.search(line) and len(line) < 30), "")
    return {
        "id": raw.get("id", ""),
        "title": title,
        "company": company,
        "location": location.strip(),
        "via": via,
        "posted_text": posted,
        "share_url": raw.get("share_url", ""),
    }


def source_name(via, company, apply_label=""):
    """'google:linkedin', 'google:indeed', 'google:company', ... from the 'via X' text."""
    text = f"{via} {apply_label}".lower()
    for word, board in KNOWN_BOARDS.items():
        if word in text:
            return f"google:{board}"
    company_words = [w for w in re.findall(r"[a-z]{3,}", (company or "").lower())
                     if w not in ("pvt", "ltd", "private", "limited", "inc", "india", "the", "technologies")]
    if "career" in text or any(w in text for w in company_words):
        return "google:company"
    return "google" if not via else "google:" + re.sub(r"[^a-z0-9]+", "", via.lower())[:20]


def google_key(job_id):
    return f"google:{job_id}"


def card_skip_reason(ctx, card):
    """Why a card can be skipped without clicking (None = open it). No DB query: uses ctx.seen."""
    if not card["id"] or not card["title"]:
        return "unreadable card"
    reason = title_skip_reason(card["title"], ctx.opts.allow_intern, ctx.rules)
    if reason:
        return reason
    if ctx.rules.is_ignored_board(card["via"]):
        return f"ignored board ({card['via']})"
    if not is_fresh(card["posted_text"], ctx.opts.days):
        return f"too old ({card['posted_text']})"
    if ctx.seen.seen(key=google_key(card["id"]), title=card["title"], company=card["company"]):
        return "already seen"
    return None


def build_job(card, detail, query):
    links = detail.get("links") or []
    direct = [l for l in links if "directly" in l["label"].lower()]
    best = (direct or links or [{"label": "", "url": ""}])[0]
    return {
        "job_key": google_key(card["id"]),
        "source": source_name(card["via"], card["company"], best["label"]),
        "title": card["title"],
        "company": card["company"],
        "location": card["location"],
        "job_url": best["url"] or card["share_url"],
        "search_query": query,
        "posted_text": card["posted_text"],
        "apply_type": "External" if links else "",
        "description": detail.get("description", ""),
    }


# ============================================================
# BROWSER FLOW
# ============================================================

async def read_cards(page):
    try:
        await page.locator(CARD).first.wait_for(state="visible", timeout=15000)
    except PlaywrightTimeoutError:
        return []
    return [parse_card(raw) for raw in await page.locator(CARD).evaluate_all(_CARDS_JS)]


async def load_more(page, current_count):
    """Scroll to the last card; True if Google loaded more cards."""
    await page.locator(CARD).last.scroll_into_view_if_needed()
    for _ in range(8):
        await page.wait_for_timeout(500)
        if await page.locator(CARD).count() > current_count:
            return True
    return False


async def open_card(page, card):
    """Click a card and return the detail dict for that job id."""
    target = page.locator(f'{CARD}[data-share-url*="{quote_plus(card["id"])}"] {CARD_BUTTON}')
    if await target.count() == 0:   # share URL encodes '=' as %3D; fall back to a text match
        target = page.locator(CARD_BUTTON).filter(has_text=card["title"])
    await target.first.scroll_into_view_if_needed()
    await target.first.click()
    await page.wait_for_function(_VISIBLE_GROUP_JS, arg=card["id"], timeout=10000)
    await page.wait_for_timeout(400)
    await check_access(page, SITE)
    detail = await page.evaluate(_DETAIL_JS, card["id"])
    if not detail or not detail["description"]:
        raise PlaywrightTimeoutError(f"no detail panel for {card['title']!r}")
    return detail


async def scrape_query(page, ctx, query, limit):
    """Scrape one query (with infinite scroll) until `limit` relevant new jobs are saved."""
    await page.goto(search_url(query, ctx.opts), wait_until="domcontentloaded")
    await check_access(page, SITE)
    saved, seen_ids = 0, set()
    while saved < limit and len(seen_ids) < MAX_CARDS_PER_QUERY and not ctx.stopped():
        cards = [c for c in await read_cards(page) if c["id"] not in seen_ids]
        if not cards:
            break
        todo = []
        for card in cards:
            seen_ids.add(card["id"])
            reason = card_skip_reason(ctx, card)
            if reason:
                print(f"  skip: {card['title'][:60]} [{reason}]")
            else:
                todo.append(card)
        print(f"[{SITE}] {query!r}: {len(cards)} new cards, {len(todo)} to open")
        await ctx.emit("progress", f"[{SITE}] '{query}': {len(cards)} new cards, {len(todo)} to open")
        for card in todo:
            if saved >= limit or ctx.stopped():
                break
            print(f"\n[{SITE}] {card['title']} | {card['company']} | {card['location']} | via {card['via']}")
            try:
                detail = await open_card(page, card)
            except AccessRestricted:
                raise
            except Exception as error:  # noqa: BLE001 - logged; card skipped
                print(f"  [{SITE}] could not open card: {error}")
                continue
            job = evaluate_job(build_job(card, detail, query), ctx.opts.exp, ctx.rules)
            saved_relevant = ctx.save(job)
            saved += saved_relevant
            await report_result(ctx, SITE, job, saved_relevant)
            await human_pause(0.8, 1.8)
        if saved >= limit or ctx.stopped() or not await load_more(page, len(seen_ids)):
            break
    return saved


async def scrape(page, ctx, queries, limit):
    """Scrape Google Jobs for every query. Returns relevant new jobs saved (<= limit)."""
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
                await ctx.wait_until_clear(page, SITE, error)   # user solves Google's check, then retry
            except Exception as error:  # noqa: BLE001 - one query failing must not stop the others
                print(f"[{SITE}] query {query!r} stopped with error: {error}")
                await ctx.emit("error", f"[{SITE}] query '{query}' stopped: {error}")
                break
    print(f"[{SITE}] relevant new jobs: {total}")
    return total
