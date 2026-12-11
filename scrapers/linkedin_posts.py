"""LinkedIn Hiring Posts scraper (content search), with contact extraction and optional image OCR.

Verified against live LinkedIn content search (signed in) on 2026-12-09:
  * results URL: /search/results/content/?keywords=...&datePosted="past-24h"|"past-week"&sortBy="date_posted"
  * post card:   div[role="listitem"][componentkey^="update-card-focus"], more load while scrolling
  * author:      a[data-view-name="feed-actor"] (profile / company / group link); name, headline and the
                 "4m •" time are the card's first <p> elements outside the commentary
  * text:        [data-testid="expandable-text-box"] inside [data-view-name="feed-commentary"];
                 "more" button: [data-testid="expandable-text-button"]
  * image:       [data-view-name="feed-update-image"] img (posters ~700px; avatars are 24-100px, skipped)
  * post id:     not in the DOM attributes: the activity URN sits in the card's React props
                 (group posts also carry it in ?highlightedUpdateUrn=). Post URL =
                 https://www.linkedin.com/feed/update/urn:li:activity:<id>/

Flow per query: open the search, read all visible cards in one evaluate call, skip posts already
stored (post key or same caption), expand + OCR only when needed, score, save, scroll for more.
"""

import asyncio
import random
import re
from urllib.parse import quote

from core.browser import BLOCK_URLS, AccessRestricted, StopRequested, has_captcha, open_url
from core.contacts import (OCR_SKIPPED, detect_post_role, extract_contacts, is_hiring_post, needs_ocr,
                           ocr_available, ocr_image_bytes)
from core.matcher import classify_experience, match_resume, title_skip_reason
from core.storage import make_post_key, save_post
from scrapers.linkedin import ensure_signed_in, is_auth_url, is_signed_in

SITE = "LinkedIn Posts"
CARD = 'div[role="listitem"][componentkey^="update-card-focus"]'
POST_IMAGE = '[data-view-name="feed-update-image"] img'
MORE_BUTTON = '[data-testid="expandable-text-button"]'
MIN_IMAGE_SIDE = 200          # natural px: posters are ~700px, avatars/logos <= 100px
MAX_SCROLLS = 15              # per query: most result batches to load by scrolling
BEST_FITS = ("STRONG_MATCH", "GOOD_MATCH")

_CARDS_JS = r"""
cards => cards.map(card => {
  const re = /urn:li:activity:(\d{15,22})/;
  const scan = (obj, depth, seen) => {
    if (obj == null || depth > 8) return null;
    if (typeof obj === 'string') { const m = obj.match(re); return m ? m[1] : null; }
    if (typeof obj !== 'object' || seen.has(obj)) return null;
    seen.add(obj);
    for (const k of Object.keys(obj)) {
      if (k === 'children' || k === '_owner' || k === 'return' || k === 'stateNode') continue;
      let found = null;
      try { found = scan(obj[k], depth + 1, seen); } catch (e) {}
      if (found) return found;
    }
    return null;
  };
  let urn = null;
  const decoded = [...card.querySelectorAll('a[href*="highlightedUpdateUrn"]')]
      .map(a => decodeURIComponent(a.getAttribute('href') || '')).join(' ');
  const group = decoded.match(re);
  if (group) urn = group[1];
  for (const el of [card, ...card.querySelectorAll('*')].slice(0, 600)) {
    if (urn) break;
    for (const k of Object.keys(el)) {
      if (k.startsWith('__reactProps')) urn = urn || scan(el[k], 0, new WeakSet());
      if (k.startsWith('__reactFiber')) {
        let f = el[k];
        for (let i = 0; f && i < 4 && !urn; i++, f = f.return) urn = scan(f.memoizedProps, 0, new WeakSet());
      }
    }
  }
  const commentary = card.querySelector('[data-view-name="feed-commentary"]');
  const header = [...card.querySelectorAll('p')]
      .filter(p => !(commentary && commentary.contains(p)))
      .map(p => (p.innerText || '').trim()).filter(t => t && t.length < 250);
  const actor = card.querySelector('a[data-view-name="feed-actor"]');
  const textBox = card.querySelector('[data-testid="expandable-text-box"]') || commentary;
  const images = [...card.querySelectorAll('[data-view-name="feed-update-image"] img')]
      .filter(i => Math.max(i.naturalWidth, i.naturalHeight) >= %MIN_SIDE%);
  return {
    key: card.getAttribute('componentkey'),
    urn,
    header,
    author_href: actor ? actor.href : '',
    text: textBox ? textBox.innerText.trim() : '',
    has_more: !!card.querySelector('[data-testid="expandable-text-button"]'),
    has_image: images.length > 0,
  };
})
""".replace("%MIN_SIDE%", str(MIN_IMAGE_SIDE))

_TIME = re.compile(r"^\s*(?:\d+\s*(?:s|m|h|d|w|mo|yr|y)\b|now\b|edited\b)", re.IGNORECASE)
_DEGREE = re.compile(r"^\s*[•·]?\s*(?:1st|2nd|3rd\+?|following|follow)\b", re.IGNORECASE)


# ============================================================
# PURE HELPERS (unit-tested)
# ============================================================

def hiring_keywords(query):
    """'Java Developer' -> 'Java Developer hiring' (kept as is if it already says hiring)."""
    query = (query or "").strip()
    return query if "hiring" in query.lower() else f"{query} hiring"


def search_url(query, days=1):
    date_posted = "past-24h" if days <= 1 else ("past-week" if days <= 7 else "past-month")
    return (f"https://www.linkedin.com/search/results/content/?keywords={quote(hiring_keywords(query))}"
            f"&datePosted=%22{date_posted}%22&sortBy=%22date_posted%22")


def post_url(urn):
    return f"https://www.linkedin.com/feed/update/urn:li:activity:{urn}/" if urn else ""


def clean_profile_url(href):
    """Drop tracking queries from /in/ and /company/ links; keep group links whole."""
    href = (href or "").strip()
    if not href or "/groups/" in href:
        return href
    return href.split("?", 1)[0]


def parse_header(lines):
    """Card header paragraphs -> (author_name, author_headline, posted_text).

    e.g. ["Priya Example", "• 2nd", "Technical Recruiter at Example Tech", "4m •"]."""
    name = headline = posted = ""
    for line in lines:
        text = line.strip()
        if not text or _DEGREE.match(text):
            continue
        if _TIME.match(text):
            posted = posted or text.replace("•", "").strip()
            continue
        if not name:
            name = text.split("\n")[0].strip()
        elif not headline:
            headline = text
    return name, headline, posted


def evaluate_post(post, max_years, rules, targets=(), allow_intern=False, strict=False):
    """Score a post (text + OCR text) and decide NEW (worth contacting) or FILTERED. Updates post in place.

    FILTERED: not a hiring post, an excluded/off-stack role, too senior, or a weak resume match on a
    role that is not one of your target titles."""
    text = "\n".join(t for t in (post.get("post_text"), post.get("image_ocr_text")) if t)
    role = detect_post_role(text, targets)
    decision, evidence = classify_experience(text, max_years)
    fit, score, skills = match_resume(role, text, rules)
    target_role = bool(role) and role.lower() in {t.lower() for t in targets}
    reason = None
    if not is_hiring_post(text):
        reason = "not a hiring post"
    elif role and title_skip_reason(role, allow_intern, rules):
        reason = title_skip_reason(role, allow_intern, rules)
    elif decision == "SKIP_EXPERIENCED" or (strict and decision != "SCRAPE_ELIGIBLE"):
        reason = "experience: " + (evidence or "not stated")
    elif fit not in BEST_FITS and not target_role:
        reason = f"weak resume match ({score}%)"
    post.update(detected_role=role, experience_decision=decision, experience_evidence=evidence,
                resume_fit=fit, match_score=score, matched_skills=skills,
                status="FILTERED" if reason else "NEW")
    post.update(extract_contacts(post.get("post_text"), post.get("image_ocr_text")))
    post["filter_reason"] = reason
    return post


def build_post(card, query):
    """Card data from the page -> a hiring_posts dict (before scoring)."""
    name, headline, posted = parse_header(card.get("header") or [])
    if "/groups/" in (card.get("author_href") or "") and headline:
        # group post: header is [group name, "Person Name • 2nd", ...]
        name, headline = re.sub(r"\s*[•·].*$", "", headline).strip(), f"Posted in group: {name}"
    posted = re.sub(r"\s+", " ", posted).strip()
    post = {
        "post_url": post_url(card.get("urn")),
        "search_query": query,
        "author_name": name,
        "author_headline": headline,
        "author_url": clean_profile_url(card.get("author_href")),
        "posted_text": posted,
        "post_text": (card.get("text") or "").strip(),
        "image_ocr_text": "",
    }
    post["post_key"] = make_post_key(post)
    return post


# ============================================================
# PAGE HELPERS
# ============================================================

async def check_posts_access(page):
    """Login / checkpoint URL or a visible CAPTCHA -> AccessRestricted. (Post text is not scanned:
    recruiters' posts may contain words like 'access denied'.)"""
    if any(marker in page.url.lower() for marker in BLOCK_URLS):
        raise AccessRestricted(f"{SITE} access restriction detected: {page.url}")
    if await has_captcha(page):
        raise AccessRestricted(f"{SITE} CAPTCHA shown")


async def _access_clear(page):
    try:
        await check_posts_access(page)
        return True
    except AccessRestricted:
        return False


async def open_results(page, url, ctx):
    await open_url(page, url)
    if is_auth_url(page.url) or not await is_signed_in(page):
        await ensure_signed_in(page, ctx)
        await open_url(page, url)
    await check_posts_access(page)
    try:
        await page.locator(CARD).first.wait_for(state="visible", timeout=15000)
    except Exception:  # noqa: BLE001 - no results for this query
        return False
    await page.wait_for_timeout(1500)
    return True


async def read_cards(page):
    try:
        return await page.locator(CARD).evaluate_all(_CARDS_JS)
    except Exception as exc:  # noqa: BLE001 - re-render while reading: try again on the next scroll
        print(f"[{SITE}] could not read cards: {exc}")
        return []


def _card_locator(page, key):
    return page.locator(f'{CARD}[componentkey="{key}"]').first


async def expand_text(page, card):
    """Click "…more" and return the full caption (falls back to the text already read)."""
    locator = _card_locator(page, card["key"])
    try:
        more = locator.locator(MORE_BUTTON)
        if await more.count():
            await more.first.click(timeout=3000)
            await page.wait_for_timeout(400)
        box = locator.locator('[data-testid="expandable-text-box"]')
        if await box.count():
            text = (await box.first.inner_text(timeout=3000)).strip()
            if len(text) >= len(card.get("text") or ""):
                return text
    except Exception:  # noqa: BLE001
        pass
    return card.get("text") or ""


async def capture_post_image(page, card):
    """PNG screenshot of the post's poster image (bytes), or None."""
    locator = _card_locator(page, card["key"]).locator(POST_IMAGE)
    try:
        for i in range(await locator.count()):
            image = locator.nth(i)
            size = await image.evaluate("i => Math.max(i.naturalWidth, i.naturalHeight)")
            if size >= MIN_IMAGE_SIDE:
                await image.scroll_into_view_if_needed(timeout=3000)
                return await image.screenshot(type="png", timeout=10000)
    except Exception as exc:  # noqa: BLE001 - OCR is optional
        print(f"  [{SITE}] could not capture the post image: {exc}")
    return None


async def run_ocr(page, card):
    """(text, note) for the card's poster image; never raises."""
    if not ocr_available():
        return "", OCR_SKIPPED
    png = await capture_post_image(page, card)
    if not png:
        return "", "no readable image"
    return await asyncio.to_thread(ocr_image_bytes, png)


async def human_delay(low=1.5, high=3.0):
    await asyncio.sleep(random.uniform(low, high))


# ============================================================
# QUERY LOOP
# ============================================================

def _save(ctx, post):
    """Store (unless dry run) + remember the post. True for a newly saved NEW post."""
    post["run_id"] = ctx.run_id
    note = "; ".join(n for n in (post.pop("filter_reason", None), post.pop("ocr_note", None)) if n)
    post["notes"] = note or None
    if ctx.dry_run or ctx.engine is None:
        inserted = not ctx.seen.seen(post["post_key"], post.get("post_text"))
    else:
        inserted = save_post(ctx.engine, post)
    ctx.seen.add(post)
    relevant = inserted and post["status"] == "NEW"
    if relevant:
        ctx.saved += 1
    else:
        ctx.filtered += 1
    return relevant


async def process_card(page, ctx, card, query, targets):
    post = build_post(card, query)
    if card.get("has_more"):
        post["post_text"] = await expand_text(page, card)
    if needs_ocr(post["post_text"], card.get("has_image")):
        text, note = await run_ocr(page, card)
        post["image_ocr_text"] = text
        post["ocr_note"] = None if text else note
        if text:
            print(f"  [{SITE}] OCR read {len(text)} chars from the image ({note})")
    return evaluate_post(post, ctx.opts.exp, ctx.rules, targets, ctx.opts.allow_intern,
                         ctx.opts.strict_experience)


async def report(ctx, post, relevant):
    contacts = ", ".join(c for c in (post.get("primary_email"), post.get("primary_phone")) if c) or "no contact"
    role = post.get("detected_role") or "role ?"
    tag = "SAVED" if relevant else "filtered"
    print(f"  [{tag}] {role} | {post.get('author_name') or '-'} | {contacts} | {post['resume_fit']} "
          f"({post['match_score']}%){' | ' + post['notes'] if post.get('notes') else ''}")
    await ctx.emit("job_saved" if relevant else "job_filtered",
                   f"[{SITE}] {'Saved' if relevant else 'Filtered'}: {role} by {post.get('author_name') or '?'} "
                   f"({contacts})", saved=ctx.saved, filtered=ctx.filtered)


async def scrape_query(page, ctx, query, limit, targets=()):
    """Collect hiring posts for one query until `limit` NEW posts are saved. Returns that count."""
    url = search_url(query, ctx.opts.days)
    if not await open_results(page, url, ctx):
        print(f"[{SITE}] {query!r}: no posts found")
        await ctx.emit("progress", f"[{SITE}] '{hiring_keywords(query)}': no posts found")
        return 0
    saved, done, idle = 0, set(), 0
    for _ in range(MAX_SCROLLS + 1):
        if saved >= limit or ctx.stopped():
            break
        cards = [c for c in await read_cards(page) if c.get("key") and c["key"] not in done]
        fresh = 0
        for card in cards:
            if saved >= limit or ctx.stopped():
                break
            done.add(card["key"])
            key = make_post_key(build_post(card, query))
            if ctx.seen.seen(key, card.get("text")):
                continue
            fresh += 1
            try:
                post = await process_card(page, ctx, card, query, targets)
            except Exception as exc:  # noqa: BLE001 - one post failing must not stop the query
                print(f"  [{SITE}] could not read a post: {exc}")
                continue
            relevant = _save(ctx, post)
            saved += relevant
            await report(ctx, post, relevant)
            await human_delay()
        print(f"[{SITE}] {query!r}: {len(cards)} new cards, {fresh} not seen before, {saved}/{limit} saved")
        await ctx.emit("progress", f"[{SITE}] '{hiring_keywords(query)}': {len(done)} posts read, "
                                   f"{saved} saved for this query")
        idle = 0 if cards else idle + 1
        if saved >= limit or ctx.stopped() or idle >= 3:     # 3 scrolls without new cards: end of results
            break
        await page.mouse.wheel(0, 2400)
        await page.wait_for_timeout(2000)
        await check_posts_access(page)
    return saved


async def scrape(page, ctx, queries, limit):
    """Hiring posts for every query. Returns NEW posts saved (<= limit)."""
    total = 0
    try:
        await ensure_signed_in(page, ctx)
    except StopRequested:
        return 0
    except AccessRestricted:
        await ctx.emit("action_cleared", f"[{SITE}] not signed in: skipped")
        await ctx.emit("error", f"[{SITE}] skipped: not signed in. Use Setup & Resume -> "
                                "Open Browser to Sign In, then search again.")
        return 0
    targets = [q for q in queries if "hiring" not in q.lower()]
    for query in queries:
        if total >= limit or ctx.stopped():
            break
        try:
            total += await scrape_query(page, ctx, query, limit - total, targets)
        except StopRequested:
            break
        except AccessRestricted as error:
            if is_auth_url(page.url) or not await is_signed_in(page):
                await ensure_signed_in(page, ctx)
            else:
                await ctx.wait_for_user(page, SITE, f"complete the security check in the browser ({error})",
                                        lambda: _access_clear(page))
        except Exception as error:  # noqa: BLE001 - one query failing must not stop the others
            print(f"[{SITE}] query {query!r} stopped with error: {error}")
            await ctx.emit("error", f"[{SITE}] query '{query}' stopped: {error}")
    print(f"[{SITE}] new hiring posts saved: {total}")
    return total
