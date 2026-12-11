"""Unit tests for the pure helpers of the LinkedIn / Naukri scrapers and main.py quota logic."""
from conftest import JAVA_SKILLS
from core import storage
from core.matcher import MatchRules
from main import next_quota
from scrapers import ScrapeContext, SearchOptions, linkedin, naukri


def make_ctx(engine, opts):
    """A Java-resume context (the starter profile treats Java titles as off-stack)."""
    return ScrapeContext(engine=engine, opts=opts, seen=storage.SeenCache.load(engine),
                         rules=MatchRules(skills=JAVA_SKILLS))


# ------------------------------------------------------------------ LinkedIn

def test_linkedin_search_url():
    url = linkedin.search_url("Java Backend Developer", SearchOptions(days=3, location="India"))
    assert "keywords=Java%20Backend%20Developer" in url
    assert "location=India" in url and "f_TPR=r259200" in url and "f_E=2%2C3" in url


def test_linkedin_canonical_url():
    assert linkedin.canonical_job_url(
        "https://www.linkedin.com/jobs/search-results/?currentJobId=4496866304&keywords=x"
    ) == "https://www.linkedin.com/jobs/view/4496866304/"
    assert linkedin.canonical_job_url("https://www.linkedin.com/jobs/view/123/?x=1") == \
        "https://www.linkedin.com/jobs/view/123/"


def linkedin_card(**kw):
    card = {"id": "4496866304", "title": "Java Developer", "company": "Acme", "location": "Pune",
            "posted_text": "1 hour ago", "easy_apply": True}
    card.update(kw)
    return card


def test_linkedin_card_prefilter(conn):
    ctx = make_ctx(conn, SearchOptions())
    assert linkedin.card_skip_reason(ctx, linkedin_card()) is None
    assert "excluded title" in linkedin.card_skip_reason(ctx, linkedin_card(title="Senior Java Developer"))
    assert "excluded title" in linkedin.card_skip_reason(ctx, linkedin_card(title="AVP - Java Developer"))
    assert "off-stack" in linkedin.card_skip_reason(ctx, linkedin_card(title="MERN Stack Developer"))
    storage.save_job(conn, {"source": "linkedin", "title": "X", "company": "Y",
                            "job_url": linkedin.job_view_url("4496866304")})
    assert linkedin.card_skip_reason(ctx, linkedin_card()) is None               # cache loaded before the save
    ctx = make_ctx(conn, SearchOptions())
    assert linkedin.card_skip_reason(ctx, linkedin_card()) == "already seen"     # zero-click skip by id


# ------------------------------------------------------------------ Naukri

def test_naukri_search_url_india_and_city():
    india = naukri.search_url("Java Developer", SearchOptions(days=1, exp=2, location="India"))
    assert india == "https://www.naukri.com/java-developer-jobs?k=Java%20Developer&experience=2&jobAge=1"
    city = naukri.search_url("Java Developer", SearchOptions(days=3, exp=2, location="Bengaluru"), page_number=2)
    assert city == ("https://www.naukri.com/java-developer-jobs-in-bengaluru-2?k=Java%20Developer"
                    "&l=bengaluru&experience=2&jobAge=3")


def naukri_card(**kw):
    card = {"title": "Java Developer", "company": "Acme", "experience": "0-2 Yrs", "location": "Pune",
            "posted_text": "1 day ago", "job_url": "https://www.naukri.com/job-listings-java-developer-1",
            "snippet": "", "tags": []}
    card.update(kw)
    return card


def test_naukri_card_prefilter(conn):
    ctx = make_ctx(conn, SearchOptions(exp=2))
    assert naukri.card_skip_reason(ctx, naukri_card()) is None
    assert naukri.card_skip_reason(ctx, naukri_card(experience="3-6 Yrs")) == "needs 3-6 Yrs"
    assert naukri.card_skip_reason(ctx, naukri_card(experience="2-10 Yrs")) == "mid-senior range 2-10 Yrs"
    assert naukri.card_skip_reason(ctx, naukri_card(experience="2-7 Yrs")) == "mid-senior range 2-7 Yrs"
    for fits in ("0-2 Yrs", "1-3 Yrs", "2-4 Yrs", "1-4 Yrs", "2-5 Yrs", "0-10 Yrs"):
        assert naukri.card_skip_reason(ctx, naukri_card(experience=fits)) is None, fits
    assert naukri.card_skip_reason(ctx, naukri_card(title="Python Developer")).startswith("off-stack")
    assert "excluded title" in naukri.card_skip_reason(ctx, naukri_card(title="Java Trainer"))
    assert "excluded title" in naukri.card_skip_reason(ctx, naukri_card(title="Walk-in Java Developer"))
    ctx.seen.add({"source": "naukri", "title": "Java Developer", "company": "Acme",
                  "job_url": "https://www.naukri.com/job-listings-java-developer-1?src=x"})
    assert naukri.card_skip_reason(ctx, naukri_card()) == "already seen"


# ------------------------------------------------------------------ quota rollover

def test_next_quota_even_split_and_rollover():
    # 50 over 3 sources -> share 17
    assert next_quota(50, 3, 0, 0) == 17
    assert next_quota(50, 3, 1, 17) == 17          # first source hit its quota
    assert next_quota(50, 3, 1, 5) == 29           # 12 unused roll forward
    assert next_quota(50, 3, 2, 34) == 16          # never beyond the total
    assert next_quota(50, 3, 2, 50) == 0
    assert next_quota(10, 1, 0, 0) == 10


def test_linkedin_search_url_experience_filter_only_for_junior_profiles():
    assert "f_E=2%2C3" in linkedin.search_url("QA Engineer", SearchOptions(days=1, exp=3, location="India"))
    assert "f_E" not in linkedin.search_url("SAP FICO Consultant", SearchOptions(days=1, exp=6, location="India"))
