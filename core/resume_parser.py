"""Resume upload + parsing: offline by default (PyMuPDF/pypdf + regex), optional Gemini on upload only.

Works for any role: software, SAP/ERP/CRM, data/BI, QA/testing, BA/product/design, DevOps.

parse_resume(path) -> {
    raw_text, contact{name,email,phone,linkedin,github,portfolio},
    skills[{name, pattern, weight}]  (core=3, secondary=2, tools=1; most important first),
    experience_years, suggested_queries[]
}
"""

import json
import math
import os
import re
from datetime import date, datetime
from pathlib import Path

import httpx
from pypdf import PdfReader

BASE_DIR = Path(__file__).resolve().parent.parent
UPLOAD_DIR = BASE_DIR / "uploads" / "resumes"

CORE, SECONDARY, TOOL = 3, 2, 1
MAX_SECTION_SKILLS = 25

# (name, regex, weight). Weight = core skill 3 / secondary 2 / tools & practices 1.
# Specific entries come before generic ones (e.g. "SAP FICO" before "SAP"): on a tie
# in position, the earlier entry ranks first.
SKILL_LEXICON = [
    # ---------------- Programming languages
    ("Java", r"\bjava(?:\s*(?:8|11|17|21))?\b(?!\s*script)", CORE),
    ("Python", r"\bpython\b", CORE),
    ("JavaScript", r"\bjavascript\b", SECONDARY),
    ("TypeScript", r"\btypescript\b", SECONDARY),
    ("Kotlin", r"\bkotlin\b", CORE),
    ("Go", r"\bgolang\b|\bgo\s+(?:lang|developer)\b", CORE),
    ("C#", r"\bc#", CORE),
    ("C++", r"\bc\+\+", CORE),
    ("PHP", r"\bphp\b", CORE),
    ("Ruby", r"\bruby\b", CORE),
    ("Scala", r"\bscala\b", CORE),
    ("Rust", r"\brust\b", CORE),
    ("R", r"\br\s+programming\b|\brstudio\b|\btidyverse\b", SECONDARY),
    ("SQL", r"\bsql\b", CORE),
    # ---------------- Backend frameworks & architecture
    ("Spring Boot", r"\bspring\s*boot\b", CORE),
    ("Microservices", r"\bmicroservices?\b", CORE),
    ("REST APIs", r"\brest(?:ful)?\s*(?:apis?|services?|web\s*services?)\b", CORE),
    ("Spring Security", r"\bspring\s*security\b", SECONDARY),
    ("Spring Data JPA / Hibernate", r"\b(?:spring\s*data\s*jpa|hibernate|jpa)\b", SECONDARY),
    ("Spring MVC", r"\bspring\s*mvc\b", SECONDARY),
    ("J2EE / Servlets", r"\b(?:j2ee|jakarta\s*ee|servlets?|jsp)\b", SECONDARY),
    ("Django", r"\bdjango\b", CORE),
    ("Flask", r"\bflask\b", CORE),
    ("FastAPI", r"\bfastapi\b", CORE),
    ("Node.js", r"\bnode(?:\.js|js)?\b", CORE),
    ("Express", r"\bexpress(?:\.js)?\b", SECONDARY),
    (".NET", r"\.net\b|\basp\.net\b|\bdot\s*net\b", CORE),
    ("GraphQL", r"\bgraphql\b", SECONDARY),
    ("gRPC", r"\bgrpc\b", SECONDARY),
    ("JWT / RBAC", r"\b(?:jwt|json\s*web\s*tokens?|rbac|role[- ]based\s*access)\b", SECONDARY),
    ("OAuth", r"\boauth\s*2?\b", SECONDARY),
    ("WebSockets", r"\bwebsockets?\b", SECONDARY),
    ("Event-Driven Architecture", r"\bevent[- ]driven\b", SECONDARY),
    ("OpenFeign", r"\b(?:open)?feign\b", SECONDARY),
    ("System Design", r"\bsystem\s+design\b", SECONDARY),
    ("Apache Kafka", r"\b(?:apache\s+)?kafka\b", CORE),
    ("RabbitMQ", r"\brabbitmq\b", SECONDARY),
    # ---------------- Frontend & mobile
    ("React.js", r"\breact(?:\.js|js)?\b(?!\s+native)", CORE),
    ("Angular", r"\bangular(?:js)?\b", CORE),
    ("Vue.js", r"\bvue(?:\.js)?\b", CORE),
    ("Next.js", r"\bnext\.?js\b", SECONDARY),
    ("Redux", r"\bredux\b", SECONDARY),
    ("HTML5 / CSS3", r"\b(?:html5?|css3?)\b", TOOL),
    ("Tailwind / Bootstrap", r"\btailwind(?:\s*css)?\b|\bbootstrap\b", TOOL),
    ("Android", r"\bandroid\b", CORE),
    ("iOS / Swift", r"\bswift(?:ui)?\b|\bios\s+(?:development|developer|app)", CORE),
    ("Flutter", r"\bflutter\b|\bdart\b", CORE),
    ("React Native", r"\breact\s+native\b", CORE),
    # ---------------- Databases & caching
    ("MySQL", r"\bmysql\b", SECONDARY),
    ("PostgreSQL", r"\bpostgres(?:ql)?\b", SECONDARY),
    ("SQL Server", r"\bsql\s*server\b|\bmssql\b|\bt-?sql\b", SECONDARY),
    ("Oracle DB", r"\boracle\b(?!\s+(?:erp|ebs|e-business|fusion|financials|cloud\s+erp))", SECONDARY),
    ("PL/SQL", r"\bpl\s*/\s*sql\b", SECONDARY),
    ("MongoDB", r"\bmongo\s*db\b", SECONDARY),
    ("Redis", r"\bredis\b", SECONDARY),
    ("Elasticsearch", r"\belastic\s*search\b", SECONDARY),
    ("Cassandra", r"\bcassandra\b", SECONDARY),
    ("DynamoDB", r"\bdynamodb\b", SECONDARY),
    # ---------------- Cloud & DevOps
    ("Terraform", r"\bterraform\b", CORE),
    ("Ansible", r"\bansible\b", CORE),
    ("Docker / Compose", r"\bdocker(?:\s*compose)?\b", SECONDARY),
    ("Kubernetes", r"\bkubernetes\b|\bk8s\b|\bopenshift\b|\beks\b|\baks\b", SECONDARY),
    ("Helm", r"\bhelm\b", SECONDARY),
    ("AWS (EC2/S3/RDS)", r"\b(?:aws|amazon\s+web\s+services|ec2|s3|rds)\b", SECONDARY),
    ("Azure", r"\bazure\b", SECONDARY),
    ("GCP", r"\bgcp\b|\bgoogle\s+cloud\b", SECONDARY),
    ("CI/CD", r"\bci\s*/\s*cd\b|\bjenkins\b|\bgithub\s+actions\b|\bgitlab\s+ci\b|\bazure\s+devops\b", SECONDARY),
    ("Prometheus / Grafana", r"\bprometheus\b|\bgrafana\b", SECONDARY),
    ("Shell Scripting", r"\b(?:bash|shell)\s+script(?:ing|s)?\b|\bpowershell\b", SECONDARY),
    ("Linux", r"\blinux\b|\bunix\b", TOOL),
    # ---------------- SAP / ERP / CRM (specific before generic)
    ("SAP FICO", r"\bfico\b|\bsap\s+fi\b|\bsap\s+co\b|\bfi\s*/\s*co\b|\bfi-co\b", CORE),
    ("SAP MM", r"\bsap\s+mm\b|\bmaterials?\s+management\b", CORE),
    ("SAP SD", r"\bsap\s+sd\b|\bsales\s+(?:and|&)\s+distribution\b", CORE),
    ("SAP PP", r"\bsap\s+pp\b|\bproduction\s+planning\b", CORE),
    ("SAP WM / EWM", r"\bsap\s+e?wm\b|\bextended\s+warehouse\s+management\b", CORE),
    ("SAP HCM / SuccessFactors", r"\bsap\s+hcm\b|\bsuccess\s*factors\b", CORE),
    ("SAP ABAP", r"\babap\b", CORE),
    ("SAP BTP", r"\bsap\s+btp\b|\bbusiness\s+technology\s+platform\b", CORE),
    ("SAP Ariba", r"\bariba\b", CORE),
    ("SAP S/4HANA", r"\bs\s*/\s*4\s*hana\b|\bs4\s*hana\b|\bsap\s+hana\b", CORE),
    ("SAP Functional", r"\bsap\s+functional\b", CORE),
    ("SAP", r"\bsap\b", CORE),
    ("Salesforce", r"\bsalesforce\b|\bsfdc\b", CORE),
    ("Salesforce Apex / LWC", r"\bapex\b|\blwc\b|\blightning\s+web\s+components?\b", SECONDARY),
    ("ServiceNow", r"\bservice\s*now\b", CORE),
    ("Workday", r"\bworkday\b", CORE),
    ("Oracle ERP", r"\boracle\s+(?:erp|ebs|e-business|fusion|financials|cloud\s+erp)\b", CORE),
    ("Dynamics 365", r"\bdynamics\s*365\b|\bd365\b", CORE),
    ("Pega", r"\bpega(?:systems)?\b", CORE),
    ("Guidewire", r"\bguidewire\b", CORE),
    # ---------------- Data / BI / analytics / ML
    ("Data Analysis", r"\bdata\s+analy(?:sis|tics|st)\b", CORE),
    ("Power BI", r"\bpower\s*bi\b", CORE),
    ("Tableau", r"\btableau\b", CORE),
    ("Looker", r"\blooker\b", SECONDARY),
    ("Excel", r"\b(?:ms\s+|microsoft\s+|advanced\s+)?excel\b|\bvlookup\b|\bpivot\s+tables?\b", SECONDARY),
    ("ETL", r"\betl\b|\binformatica\b|\bssis\b|\btalend\b", SECONDARY),
    ("Data Modeling", r"\bdata\s+model(?:l)?ing\b|\bdimensional\s+model", SECONDARY),
    ("Data Warehousing", r"\bdata\s+warehous(?:e|ing)\b", SECONDARY),
    ("Snowflake", r"\bsnowflake\b", CORE),
    ("Databricks", r"\bdatabricks\b", CORE),
    ("Apache Spark", r"\b(?:apache\s+|py)?spark\b", CORE),
    ("Airflow", r"\bairflow\b", SECONDARY),
    ("Pandas / NumPy", r"\bpandas\b|\bnumpy\b", SECONDARY),
    ("Statistics", r"\bstatistic(?:s|al)\b|\bhypothesis\s+testing\b", SECONDARY),
    ("Machine Learning", r"\bmachine\s+learning\b|\bscikit-?learn\b|\bml\s+models?\b", CORE),
    ("Deep Learning", r"\bdeep\s+learning\b|\btensorflow\b|\bpytorch\b|\bkeras\b", SECONDARY),
    ("NLP", r"\bnlp\b|\bnatural\s+language\s+processing\b", SECONDARY),
    # ---------------- QA / testing
    ("QA / Quality Assurance", r"\bqa\b|\bquality\s+assurance\b", CORE),
    ("Selenium", r"\bselenium\b", CORE),
    ("Manual Testing", r"\bmanual\s+testing\b", CORE),
    ("Automation Testing", r"\b(?:test\s+)?automation\s+testing\b|\btest\s+automation\b", CORE),
    ("SDET", r"\bsdet\b", CORE),
    ("Playwright", r"\bplaywright\b", SECONDARY),
    ("Cypress", r"\bcypress\b", SECONDARY),
    ("API Testing", r"\bapi\s+testing\b|\brest\s*assured\b", SECONDARY),
    ("Appium", r"\bappium\b", SECONDARY),
    ("TestNG", r"\btestng\b", SECONDARY),
    ("Cucumber / BDD", r"\bcucumber\b|\bbdd\b|\bgherkin\b", SECONDARY),
    ("JMeter / Performance Testing", r"\bjmeter\b|\bperformance\s+testing\b|\bload\s+testing\b", SECONDARY),
    ("Test Cases / Test Plans", r"\btest\s+(?:cases?|plans?|scenarios?|scripts?)\b", SECONDARY),
    ("Regression Testing", r"\bregression\s+testing\b", SECONDARY),
    ("Defect Tracking", r"\bdefect\s+(?:tracking|management|life\s*cycle|reporting)\b|\bbugzilla\b", TOOL),
    # ---------------- Business analysis / product / design
    ("Business Analysis", r"\bbusiness\s+analy(?:sis|st)\b", CORE),
    ("Requirements Gathering", r"\brequirements?\s+(?:gathering|elicitation|analysis)\b|\bbrd\b|\bfrd\b", SECONDARY),
    ("UAT", r"\buat\b|\buser\s+acceptance\s+testing\b", SECONDARY),
    ("Product Management", r"\bproduct\s+(?:management|roadmap|strategy)\b", CORE),
    ("Stakeholder Management", r"\bstakeholder\s+management\b", SECONDARY),
    ("Figma", r"\bfigma\b", CORE),
    ("UI/UX", r"\bui\s*/\s*ux\b|\bux\s+design\b|\buser\s+experience\b|\bux\s+research\b", CORE),
    ("Wireframing / Prototyping", r"\bwirefram(?:e|es|ing)\b|\bprototyp(?:e|es|ing)\b", SECONDARY),
    ("Adobe XD / Photoshop", r"\badobe\s+xd\b|\bphotoshop\b|\billustrator\b", SECONDARY),
    # ---------------- Tools & practices
    ("Git", r"\bgit\b|\bgithub\b|\bgitlab\b|\bbitbucket\b", TOOL),
    ("Maven", r"\bmaven\b", TOOL),
    ("Gradle", r"\bgradle\b", TOOL),
    ("JUnit", r"\bjunit\b|\bmockito\b", TOOL),
    ("Pytest", r"\bpytest\b", TOOL),
    ("Agile / Scrum", r"\b(?:agile|scrum|kanban)\b", TOOL),
    ("Jira", r"\bjira\b|\bconfluence\b", TOOL),
    ("Postman", r"\bpostman\b", TOOL),
    ("Payment Gateways", r"\b(?:razorpay|paypal|stripe\s+api|payment\s+gateways?)\b", TOOL),
    ("DSA", r"\bdsa\b|\bdata\s+structures\b", TOOL),
]
_LEXICON_REGEX = [(name, re.compile(pattern, re.IGNORECASE), weight) for name, pattern, weight in SKILL_LEXICON]

# Job titles suggested by a resume's most important skills (first match wins per skill).
_SKILL_TITLES = {
    "SAP FICO": ["SAP FICO Consultant"], "SAP MM": ["SAP MM Consultant"], "SAP SD": ["SAP SD Consultant"],
    "SAP PP": ["SAP PP Consultant"], "SAP WM / EWM": ["SAP EWM Consultant"],
    "SAP HCM / SuccessFactors": ["SAP SuccessFactors Consultant"], "SAP Ariba": ["SAP Ariba Consultant"],
    "SAP ABAP": ["SAP ABAP Developer"], "SAP BTP": ["SAP BTP Developer"],
    "SAP S/4HANA": ["SAP S/4HANA Consultant"], "SAP Functional": ["SAP Functional Consultant"],
    "SAP": ["SAP Consultant"],
    "Salesforce": ["Salesforce Developer"], "ServiceNow": ["ServiceNow Developer"],
    "Workday": ["Workday Consultant"], "Oracle ERP": ["Oracle ERP Consultant"],
    "Dynamics 365": ["Dynamics 365 Consultant"], "Pega": ["Pega Developer"], "Guidewire": ["Guidewire Developer"],
    "Data Analysis": ["Data Analyst"], "Power BI": ["Power BI Developer", "Data Analyst"],
    "Tableau": ["Tableau Developer", "Data Analyst"], "Machine Learning": ["Machine Learning Engineer", "Data Scientist"],
    "Apache Spark": ["Data Engineer"], "Databricks": ["Data Engineer"], "Snowflake": ["Data Engineer"],
    "QA / Quality Assurance": ["QA Engineer"], "Selenium": ["QA Automation Engineer"],
    "Automation Testing": ["QA Automation Engineer"], "Manual Testing": ["QA Engineer", "Manual Tester"],
    "SDET": ["SDET"],
    "Business Analysis": ["Business Analyst"], "Product Management": ["Product Manager"],
    "Figma": ["UI/UX Designer"], "UI/UX": ["UI/UX Designer"],
    "Terraform": ["DevOps Engineer"], "Ansible": ["DevOps Engineer"],
    "React.js": ["React Developer", "Frontend Developer"], "Angular": ["Angular Developer", "Frontend Developer"],
    "Vue.js": ["Vue.js Developer", "Frontend Developer"], "Android": ["Android Developer"],
    "iOS / Swift": ["iOS Developer"], "Flutter": ["Flutter Developer"], "React Native": ["React Native Developer"],
}
_LANGUAGES = ("Java", "Python", "Kotlin", "Go", "C#", "PHP", "Ruby", "Scala", "C++", "Rust")
_FRAMEWORKS = ("Spring Boot", "Django", "Node.js", ".NET", "FastAPI", "Flask")

_ROLE_WORDS = (r"(?:developer|engineer|programmer|architect|consultant|analyst|tester|sdet|designer|scientist|"
               r"administrator|admin|specialist|manager|owner|lead|accountant|associate)")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE_RE = re.compile(r"(?:\+?\d{1,3}[\s-]?)?(?:\d[\s-]?){10}")
_URL_RE = re.compile(r"(?:https?://)?(?:www\.)?([a-z0-9-]+(?:\.[a-z0-9-]+)+)(/[\w\-./]*)?", re.IGNORECASE)
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

_SKILL_HEADING = re.compile(
    r"^\s*(?:technical\s+|key\s+|core\s+|it\s+|functional\s+|professional\s+|sap\s+|domain\s+|soft\s+)?"
    r"(?:skills?(?:\s*(?:&|and)\s*(?:tools|technologies|abilities|expertise))?|skill\s*set|competencies|"
    r"tools(?:\s*(?:&|and)\s*technologies)?|technologies|tech\s+stack|areas\s+of\s+expertise|expertise)"
    r"\s*[:\-–]?\s*(.*)$", re.IGNORECASE)
_OTHER_HEADING = re.compile(
    r"^\s*(?:professional\s+|work\s+|career\s+)?(?:experience|employment(?:\s+history)?|work\s+history|projects?|"
    r"education(?:al)?(?:\s+qualifications?)?|academics?|certifications?|achievements|awards|summary|profile|"
    r"objective|languages\s+known|interests|hobbies|personal\s+(?:details|information)|declaration|"
    r"internships?|publications|references|trainings?|accomplishments|responsibilities)\s*:?\s*$",
    re.IGNORECASE)
_BULLETS = "•·▪●◦■□➢►▸✓✔➤-*–"
_JUNK_ITEMS = {"etc", "skills", "tools", "others", "other", "and more", "languages", "frameworks", "databases",
               "technologies", "soft skills", "technical skills", "na", "n/a"}
# Generic words that say nothing about a skill: never stored as a skill on their own, and stripped
# from the front of items ("Basic knowledge of Visio" -> "Visio").
STOP_WORDS = {
    "a", "an", "and", "or", "the", "of", "in", "on", "with", "for", "to", "as", "at", "by", "using", "via",
    "basic", "basics", "good", "strong", "excellent", "great", "solid", "sound", "deep", "advanced",
    "intermediate", "beginner", "expert", "proficient", "proficiency", "familiar", "familiarity",
    "knowledge", "understanding", "experience", "experienced", "exposure", "hands-on", "hands", "working",
    "work", "skills", "skill", "ability", "abilities", "concepts", "concept", "fundamentals", "various",
    "other", "others", "etc", "including", "like", "such", "also", "well", "very", "high", "level",
    "communication", "teamwork", "team", "player", "leadership", "management", "problem", "solving",
    "learning", "quick", "learner", "hardworking", "motivated", "self", "time", "attitude", "positive",
}
# Qualifier words trimmed from either end of an item (never real skill words like "Management").
_QUALIFIERS = {
    "a", "an", "and", "or", "the", "of", "in", "on", "with", "for", "using", "basic", "basics", "good",
    "strong", "excellent", "solid", "sound", "deep", "advanced", "intermediate", "beginner", "expert",
    "proficient", "proficiency", "familiar", "familiarity", "knowledge", "understanding", "experience",
    "experienced", "exposure", "hands-on", "working", "concepts", "fundamentals", "skills", "etc",
}


# ============================================================
# TEXT EXTRACTION (multi-column aware)
# ============================================================

def _reading_order(blocks, width):
    """Order text blocks for reading: detect a 2-column layout (sidebar or split) and read
    header -> left column -> right column -> footer; otherwise top-to-bottom, left-to-right.

    blocks: [(x0, y0, x1, y1, text)].
    """
    best = None
    for percent in range(25, 76):
        split = width * percent / 100
        left = [b for b in blocks if b[2] <= split]
        right = [b for b in blocks if b[0] >= split]
        if len(left) < 2 or len(right) < 2:
            continue
        band_top = max(min(b[1] for b in left), min(b[1] for b in right))
        band_bottom = min(max(b[3] for b in left), max(b[3] for b in right))
        if band_top >= band_bottom:                       # the "columns" never sit side by side
            continue
        crossing = [b for b in blocks if b[0] < split < b[2]]
        if any(b[3] > band_top + 2 and b[1] < band_bottom - 2 for b in crossing):
            continue                                      # a full-width line runs through the columns
        score = min(len(left), len(right))
        if best is None or score > best[0]:
            best = (score, left, right, crossing, band_top)
    if best is None:
        return sorted(blocks, key=lambda b: (round(b[1]), b[0]))
    _, left, right, crossing, band_top = best
    by_y = lambda items: sorted(items, key=lambda b: (b[1], b[0]))  # noqa: E731
    header = [b for b in crossing if b[3] <= band_top + 2]
    footer = [b for b in crossing if b not in header]
    return by_y(header) + by_y(left) + by_y(right) + by_y(footer)


def _extract_with_pymupdf(pdf_path):
    import pymupdf

    pages = []
    with pymupdf.open(str(pdf_path)) as doc:
        for page in doc:
            blocks = [(b[0], b[1], b[2], b[3], b[4].strip()) for b in page.get_text("blocks")
                      if b[6] == 0 and b[4].strip()]
            pages.append("\n".join(b[4] for b in _reading_order(blocks, page.rect.width)))
    return "\n".join(pages).strip()


def extract_text(pdf_path):
    """Clean text in reading order. PyMuPDF (handles multi-column layouts), pypdf fallback."""
    try:
        text = _extract_with_pymupdf(pdf_path)
        if text:
            return text
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001 - damaged/unusual PDF: try the other reader
        print(f"  PyMuPDF could not read the PDF ({exc}); trying pypdf")
    reader = PdfReader(str(pdf_path))
    return "\n".join((page.extract_text() or "") for page in reader.pages).strip()


# ============================================================
# CONTACT + SKILLS
# ============================================================

def extract_contact(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    email = (_EMAIL_RE.search(text) or [None])[0]
    phone_match = _PHONE_RE.search(text)
    phone = re.sub(r"[^\d+]", "", phone_match.group(0)) if phone_match else None
    links = {"linkedin": None, "github": None, "portfolio": None}
    email_domain = email.split("@")[1].lower() if email else ""
    for match in _URL_RE.finditer(text):
        domain, path = match.group(1).lower(), match.group(2) or ""
        if domain == email_domain or domain.endswith((".js", ".net")) and not path:
            continue
        if "linkedin.com" in domain and path:
            links["linkedin"] = links["linkedin"] or f"https://www.linkedin.com{path.rstrip('.')}"
        elif "github.com" in domain and path:
            links["github"] = links["github"] or f"https://github.com{path.rstrip('.')}"
        elif links["portfolio"] is None and re.search(r"\.(?:com|in|io|dev|me|org|app|tech|co)$", domain) \
                and "@" not in text[max(0, match.start() - 1):match.start()]:
            links["portfolio"] = f"https://{domain}"
    name = lines[0].title() if lines and len(lines[0]) < 60 and not _EMAIL_RE.search(lines[0]) else None
    return {"name": name, "email": email, "phone": phone, **links}


def _section_lines(text):
    """Lines under Skills / Technical Skills / Core Competencies / Tools headings."""
    lines, collecting, taken = text.splitlines(), False, 0
    found = []
    for line in lines:
        stripped = line.strip()
        heading = _SKILL_HEADING.match(stripped)
        inline = heading.group(1) if heading else ""
        if heading and (len(stripped) <= 40
                        or inline and ("," in inline or "|" in inline) and len(stripped) <= 300):
            collecting, taken = True, 0
            if heading.group(1):
                found.append(heading.group(1))
            continue
        if not collecting:
            continue
        if _OTHER_HEADING.match(stripped) or taken >= 25:
            collecting = False
            continue
        if stripped:
            found.append(stripped)
            taken += 1
    return found


def _clean_item(item):
    item = item.strip().strip(_BULLETS + " .:;").strip()
    item = re.sub(r"\s+", " ", item)
    words = item.split()
    while words and words[0].lower().strip(".,:") in _QUALIFIERS:     # "Good knowledge of Visio" -> "Visio"
        words.pop(0)
    while words and words[-1].lower().strip(".,:") in _QUALIFIERS:    # "Visio basics" -> "Visio"
        words.pop()
    return " ".join(words)


def extract_section_skills(text, known_skills=()):
    """Custom skills listed in Skills-type sections that the lexicon did not catch (weight 2)."""
    known = {s["name"].lower() for s in known_skills}
    skills = []
    for line in _section_lines(text):
        line = line.strip().lstrip(_BULLETS).strip()
        if ":" in line and len(line.split(":", 1)[0].split()) <= 4:      # "Languages: Java, Python"
            line = line.split(":", 1)[1]
        for raw in re.split(r"[,|;•·▪●◦■➢►▸✓✔➤\t()]|\s{2,}|\s[-–]\s", line):
            item = _clean_item(raw)
            words = item.split()
            if not (2 <= len(item) <= 40 and 1 <= len(words) <= 4 and re.search(r"[A-Za-z]", item)):
                continue
            if item.lower() in _JUNK_ITEMS or item.lower() in known or re.search(r"\d{4}", item):
                continue
            if all(word.lower() in STOP_WORDS for word in re.split(r"[\s\-/]+", item) if word):
                continue
            if words[0][0].islower() and len(words) > 2:                    # a sentence fragment
                continue
            if any(regex.search(item) for _, regex, _ in _LEXICON_REGEX):   # lexicon already covers it
                continue
            known.add(item.lower())
            skills.append({"name": item, "pattern": None, "weight": SECONDARY})
            if len(skills) >= MAX_SECTION_SKILLS:
                return skills
    return skills


MAX_SKILLS = 15

# Generic practices / soft phrases: never auto-extracted as matching skills (they match any JD).
NOISE_SKILLS = {"Agile / Scrum", "Stakeholder Management", "DSA", "Defect Tracking"}
_NOISE_ITEM = re.compile(
    r"\b(?:reviews?|optimi[sz]ation|optimi[sz]ing|deployments?|deploying|backups?|recovery|maintenance|"
    r"documentation|debugging|troubleshooting|collaboration|mentoring|leadership|communication|"
    r"presentation|teamwork|(?:stakeholder|team|people|time|client|relationship|task)\s+management|"
    r"best\s+practices|methodolog(?:y|ies)|"
    r"agile|scrum|kanban|sdlc|problem[\s-]+solving|on[\s-]+prem(?:ise|ises)?|hosting|hostinger|"
    r"analytical|interpersonal|time\s+management|multitasking|ms\s+office|operating\s+systems?|windows)\b",
    re.IGNORECASE)

# Skill families: decides which skills are your primary stack (Core) and which are supporting.
_FAMILIES = {
    "backend": {"Java", "Python", "Kotlin", "Go", "C#", "C++", "PHP", "Ruby", "Scala", "Rust", "SQL",
                "Spring Boot", "Microservices", "REST APIs", "Django", "Flask", "FastAPI", "Node.js", ".NET",
                "Apache Kafka", "Spring Security", "Spring Data JPA / Hibernate", "Spring MVC", "J2EE / Servlets",
                "GraphQL", "gRPC", "RabbitMQ", "Event-Driven Architecture", "System Design", "Express"},
    "frontend": {"React.js", "Angular", "Vue.js", "Next.js", "Redux", "JavaScript", "TypeScript",
                 "HTML5 / CSS3", "Tailwind / Bootstrap"},
    "mobile": {"Android", "iOS / Swift", "Flutter", "React Native", "Kotlin"},
    "sap": {"SAP FICO", "SAP MM", "SAP SD", "SAP PP", "SAP WM / EWM", "SAP HCM / SuccessFactors", "SAP ABAP",
            "SAP BTP", "SAP Ariba", "SAP S/4HANA", "SAP Functional", "SAP"},
    "crm": {"Salesforce", "Salesforce Apex / LWC", "ServiceNow", "Workday", "Oracle ERP", "Dynamics 365", "Pega",
            "Guidewire"},
    "data": {"Data Analysis", "Power BI", "Tableau", "Looker", "Excel", "ETL", "Data Modeling", "Data Warehousing",
             "Snowflake", "Databricks", "Apache Spark", "Airflow", "Pandas / NumPy", "Statistics",
             "Machine Learning", "Deep Learning", "NLP", "SQL", "Python", "SQL Server", "R"},
    "qa": {"QA / Quality Assurance", "Selenium", "Manual Testing", "Automation Testing", "SDET", "Playwright",
           "Cypress", "API Testing", "Appium", "TestNG", "Cucumber / BDD", "JMeter / Performance Testing",
           "Test Cases / Test Plans", "Regression Testing"},
    "ba": {"Business Analysis", "Requirements Gathering", "UAT", "Product Management", "Figma", "UI/UX",
           "Wireframing / Prototyping", "Adobe XD / Photoshop"},
    "devops": {"Terraform", "Ansible", "Docker / Compose", "Kubernetes", "Helm", "AWS (EC2/S3/RDS)", "Azure", "GCP",
               "CI/CD", "Prometheus / Grafana", "Shell Scripting", "Linux"},
}
# Role words in the headline that name a family directly.
_ROLE_FAMILIES = [
    (r"\bback[\s-]?end\b|\bapis?\s+developer\b|\bserver[\s-]side\b", "backend"),
    (r"\bfront[\s-]?end\b|\bui\s+developer\b|\breact\b|\bangular\b", "frontend"),
    (r"\bfull[\s-]?stack\b|\bmern\b|\bmean\b", "backend"),
    (r"\bfull[\s-]?stack\b|\bmern\b|\bmean\b", "frontend"),
    (r"\bandroid\b|\bios\b|\bmobile\b|\bflutter\b", "mobile"),
    (r"\bsap\b", "sap"),
    (r"\bsalesforce\b|\bservicenow\b|\bworkday\b|\bpega\b|\bguidewire\b|\bdynamics\b", "crm"),
    (r"\bdata\b|\bbi\b|\banalytics?\b|\bmachine\s+learning\b", "data"),
    (r"\bqa\b|\btest(?:er|ing)?\b|\bsdet\b|\bquality\b", "qa"),
    (r"\bbusiness\s+analyst\b|\bproduct\b|\bdesigner\b|\bux\b", "ba"),
    (r"\bdevops\b|\bcloud\b|\bsre\b|\bplatform\s+engineer\b|\binfrastructure\b", "devops"),
]
_SUMMARY_HEADING = re.compile(r"^\s*(?:professional\s+|career\s+)?(?:summary|profile|objective|about\s+me|overview)"
                              r"\s*:?\s*(.*)$", re.IGNORECASE)


def _families(name):
    return {family for family, names in _FAMILIES.items() if name in names}


def focus_text(text, summary_lines=8):
    """Headline (first lines) + summary section: where a resume says what the person IS."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    head = []
    for line in lines[:6]:                       # name + headline, up to the first section heading
        if _SUMMARY_HEADING.match(line) and len(line) <= 30 or _OTHER_HEADING.match(line) \
                or _SKILL_HEADING.match(line) and len(line) <= 40:
            break
        if not _EMAIL_RE.search(line):
            head.append(line)
    summary, collecting = [], False
    for line in lines:
        heading = _SUMMARY_HEADING.match(line)
        if heading and len(line) <= 30 + len(heading.group(1)):
            collecting = True
            if heading.group(1):
                summary.append(heading.group(1))
            continue
        if collecting:
            if _OTHER_HEADING.match(line) or _SKILL_HEADING.match(line) and len(line) <= 40 \
                    or len(summary) >= summary_lines:
                break
            summary.append(line)
    return "\n".join(head), "\n".join(summary)


def primary_families(text):
    """Families named by role words in the headline ("Data Analyst" -> data, "Java Backend
    Developer" -> backend), else by the summary; failing that, by the core skills named there."""
    headline, summary = focus_text(text)
    for part in (headline, summary):
        families = {family for pattern, family in _ROLE_FAMILIES if re.search(pattern, part, re.IGNORECASE)}
        if families:
            return families
    for part in (headline, summary):
        families = set()
        for name, regex, weight in _LEXICON_REGEX:
            if weight == CORE and regex.search(part):
                families |= _families(name)
        if families:
            return families
    return set()


def extract_skills(text, limit=MAX_SKILLS):
    """The resume's clean technical/domain skills, most important first, capped at `limit`.

    Core (3) = your primary stack: skills of the families named in the headline/summary (Java +
    Spring Boot + Kafka on a Java backend resume; SAP SD + S/4HANA on an SAP resume).
    Supporting skills from other families (React.js on a backend resume) are at most Secondary (2).
    Generic practices ("Agile", "Code Reviews", "Backup & recovery") are never extracted.
    """
    headline, summary = focus_text(text)
    focus = f"{headline}\n{summary}"
    families = primary_families(text)
    found = []
    for name, regex, weight in _LEXICON_REGEX:
        if name in NOISE_SKILLS:
            continue
        match = regex.search(text)
        if not match:
            continue
        own = _families(name)
        in_focus = bool(regex.search(focus))
        if families and own and not own & families:
            weight = min(weight, SECONDARY)                       # supporting skill from another stack
        elif in_focus and weight == SECONDARY and (not own or own & families):
            weight = CORE                                         # named in your headline / summary
        found.append((weight, 0 if in_focus else 1, match.start(),
                      {"name": name, "pattern": regex.pattern, "weight": weight}))
    names = {skill["name"] for *_, skill in found}
    if "SAP" in names and any(n.startswith("SAP ") for n in names):   # a specific module ranks first
        found = [(min(w, SECONDARY), f, pos, {**s, "weight": min(w, SECONDARY)}) if s["name"] == "SAP"
                 else (w, f, pos, s) for w, f, pos, s in found]
    lexicon = [skill for *_, skill in found]
    lowered = text.lower()
    for skill in extract_section_skills(text, lexicon):
        if _NOISE_ITEM.search(skill["name"]):
            continue
        position = lowered.find(skill["name"].lower())
        found.append((skill["weight"], 0 if skill["name"].lower() in focus.lower() else 1,
                      position if position >= 0 else len(text), skill))
    found.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [skill for *_, skill in found][:limit]


# ============================================================
# EXPERIENCE
# ============================================================

def _month_index(month_text, year_text):
    month = _MONTHS.get(month_text[:3].lower(), 1)
    return int(year_text) * 12 + month - 1


_DATE = (r"(?:([A-Za-z]{3,9})\.?\s*['’]?\s*(\d{4}|\d{2})|(\d{1,2})\s*/\s*(\d{4}))")
_RANGE_RE = re.compile(rf"\b{_DATE}\s*(?:[–—-]|to|till)\s*(?:(present|current|now|date|till\s+date)|{_DATE})",
                       re.IGNORECASE)


def _date_index(month_word, year, month_num, year_num):
    if month_word:
        if month_word[:3].lower() not in _MONTHS:
            return None
        year = int(year) + (2000 if len(year) == 2 else 0)
        return _month_index(month_word, year)
    if month_num and 1 <= int(month_num) <= 12:
        return int(year_num) * 12 + int(month_num) - 1
    return None


def experience_from_dates(text, today=None):
    """Years covered by 'Feb 2025 – Present', "Jun'21 - Mar'23", '04/2021 - 06/2023' ranges (overlaps merged)."""
    today = today or date.today()
    now = today.year * 12 + today.month - 1
    spans = []
    for m in _RANGE_RE.finditer(text):
        start = _date_index(*m.group(1, 2, 3, 4))
        end = now if m.group(5) else _date_index(*m.group(6, 7, 8, 9))
        if start is not None and end is not None and start <= end <= now:
            spans.append((start, end))
    months, last_end = 0, -1
    for start, end in sorted(spans):
        start = max(start, last_end + 1)
        if end >= start:
            months += end - start + 1
            last_end = max(last_end, end)
    return round(months / 12, 1) if months else None


def rounded_experience(years, lowest=1, highest=15):
    """Years for the 'max experience' search setting: a fraction of 0.3 or more counts as a full year
    (1.4 -> 2, so '1-3 yrs' and '2+ yrs' roles are not rejected), less is dropped (2.2 -> 2)."""
    whole = math.floor(years)
    years = whole + 1 if years - whole >= 0.3 - 1e-9 else whole
    return int(min(highest, max(lowest, years)))


def extract_experience_years(text, today=None):
    """Stated 'N years of experience' wins; else computed from date ranges."""
    stated = re.search(
        r"(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)['’]?\s+(?:of\s+)?(?:[\w/&.-]+\s+){0,3}?experience"
        r"|experience\s+of\s+(?:over\s+)?(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)", text, re.IGNORECASE)
    if stated:
        years = float(stated.group(1) or stated.group(2))
        if years <= 40:
            return years
    return experience_from_dates(text, today)


# ============================================================
# JOB TITLES TO SEARCH FOR (any role)
# ============================================================

_DATE_NOISE = re.compile(rf"{_DATE}|\b(?:19|20)\d{{2}}\b|\b(?:present|current|till\s+date)\b|\([^)]*\)",
                         re.IGNORECASE)
_TITLE_PREFIX = re.compile(r"^(?:role|designation|title|position|current\s+role)\s*[:\-]\s*|"
                           r"^(?:worked|working|work)\s+as\s+(?:an?\s+)?", re.IGNORECASE)


def _clean_title(segment):
    segment = _TITLE_PREFIX.sub("", segment.strip().strip(_BULLETS + " ,:"))
    segment = re.sub(r"\s+(?:intern(?:ship)?|trainee)$", "", segment, flags=re.IGNORECASE).strip(" -–,")
    words = segment.split()
    if segment.isupper():           # "QA ENGINEER" -> "QA Engineer" (short acronyms kept)
        words = [w if len(w) <= 4 else w.capitalize() for w in words]
    return " ".join(words)


def _titles_in_line(line):
    if len(line) > 90 or not re.search(rf"\b{_ROLE_WORDS}s?\b", line, re.IGNORECASE):
        return []
    line = _DATE_NOISE.sub(" ", line)
    titles = []
    for segment in re.split(r"\s[|@]\s|[|,]|\s[–—-]\s|\s+at\s+|\t|\s{3,}", line):
        title = _clean_title(segment)
        words = title.split()
        if not (1 <= len(words) <= 5) or not re.search(rf"\b{_ROLE_WORDS}\b", title, re.IGNORECASE):
            continue
        if not title[0].isupper() or re.search(r"[@:/\\]|\bwww\b|\d{3,}", title.replace("UI/UX", "")):
            continue
        if words[0].lower() in ("and", "with", "for", "the", "as", "of", "in", "to"):
            continue
        titles.append(title)
    return titles


def _domain_titles(skills, top=5):
    titles = []
    for skill in skills[:top]:
        titles.extend(_SKILL_TITLES.get(skill["name"], []))
    return titles


_GENERIC_TITLE_WORDS = {
    "associate", "junior", "jr", "senior", "sr", "software", "engineer", "engineers", "developer", "developers",
    "programmer", "analyst", "consultant", "trainee", "intern", "graduate", "member", "technical", "staff",
    "it", "specialist", "executive", "professional", "i", "ii", "iii", "level", "entry", "of", "the",
}
_ENTRY_PREFIX = re.compile(r"^(?:associate|junior|jr\.?|trainee|graduate|entry[\s-]level)\s+", re.IGNORECASE)
_FUNCTIONAL_SAP = {"SAP FICO", "SAP MM", "SAP SD", "SAP PP", "SAP WM / EWM", "SAP HCM / SuccessFactors"}


def is_generic_title(title):
    """'Software Engineer', 'Associate Software Engineer', 'Analyst': says nothing about the stack."""
    words = re.findall(r"[a-z0-9#+./]+", title.lower())
    return not [w for w in words if w not in _GENERIC_TITLE_WORDS]


def _stack_titles(skills, headline, families=()):
    """Multi-way search titles from the top core skills, e.g. Java backend ->
    Java Backend Developer / Java Developer / Spring Boot Developer / Backend Developer Java."""
    core = [s["name"] for s in skills if s["weight"] == CORE]
    titles = []
    sap = [n for n in core if n.startswith("SAP ") and n not in ("SAP S/4HANA", "SAP Functional")
           and n in _SKILL_TITLES]
    if sap:
        module = sap[0]
        short = _SKILL_TITLES[module][0].rsplit(" ", 1)[0]          # "SAP SD Consultant" -> "SAP SD"
        titles.append(_SKILL_TITLES[module][0])
        if module in _FUNCTIONAL_SAP:
            titles.append(f"{short} Functional Consultant")
        if "SAP S/4HANA" in core or re.search(r"s\s*/\s*4\s*hana", headline, re.IGNORECASE):
            titles.append(f"{short} S/4HANA Consultant")
            titles.append("SAP S/4HANA Consultant")
    languages = [n for n in core if n in _LANGUAGES]
    frameworks = [n for n in core if n in _FRAMEWORKS]
    if families and not {"backend", "mobile"} & set(families):
        languages = []                    # e.g. Python on a Data Analyst resume is not "Python Developer"
    if languages:
        language = languages[0]
        backend = re.search(r"\bback[\s-]?end\b", headline, re.IGNORECASE) or frameworks or \
            any(n in core for n in ("Microservices", "REST APIs", "Apache Kafka"))
        full_stack = re.search(r"\bfull[\s-]?stack\b", headline, re.IGNORECASE)
        if full_stack:
            titles.append(f"{language} Full Stack Developer")
        if backend:
            titles.append(f"{language} Backend Developer")
        titles.append(f"{language} Developer")
        if frameworks:
            titles.append(f"{frameworks[0]} Developer")
        if backend:
            titles.append(f"Backend Developer {language}")
        if "Microservices" in core:
            titles.append(f"{language} Microservices Developer")
    if any(n in core for n in ("Selenium", "Automation Testing", "Playwright", "Cypress", "SDET")):
        titles += ["QA Automation Engineer", "Automation Test Engineer", "Software Test Engineer"]
        if "Selenium" in core:
            titles.append("Selenium Automation Tester")
    elif any(n in core for n in ("Manual Testing", "QA / Quality Assurance")):
        titles += ["QA Engineer", "Software Test Engineer", "Manual Tester"]
    return titles


def _extra_titles(skills):
    """Broader variations, tried after the skill-specific titles."""
    core = {s["name"] for s in skills if s["weight"] == CORE}
    if core & {"Power BI", "Tableau", "Data Analysis", "Looker"}:
        return ["Data Analyst", "BI Analyst", "Reporting Analyst"]
    return []


def suggest_queries(text, skills, limit=6):
    """4-6 targeted search titles for any role, most specific first:

    1. titles in the headline,  2. stack variations from the top core skills (Java Backend Developer,
    Spring Boot Developer, SAP SD Functional Consultant ...),  3. titles implied by domain skills
    (Selenium -> QA Automation Engineer, Power BI -> Data Analyst ...),  4. recent job titles.
    Generic titles ("Software Engineer", "Associate Software Engineer", "Analyst") are dropped whenever
    something more specific exists, so searches don't pull unrelated jobs.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    headline_text, _ = focus_text(text)
    headline = [t for line in headline_text.splitlines()[1:] for t in _titles_in_line(line)]   # skip the name
    experience, in_experience = [], False
    for line in lines:
        if re.match(r"^\s*(?:professional\s+|work\s+)?(?:experience|employment|work\s+history)\b", line, re.I) \
                and len(line) <= 40:
            in_experience = True
            continue
        if in_experience and _OTHER_HEADING.match(line):
            break
        if in_experience:
            experience.extend(_titles_in_line(line))
        if len(experience) >= 3:
            break
    families = primary_families(text)
    candidates = headline + _stack_titles(skills, headline_text, families) + _domain_titles(skills)         + _extra_titles(skills) + experience[:3]
    candidates = [_ENTRY_PREFIX.sub("", title).strip() for title in candidates]
    specific = [title for title in candidates if title and not is_generic_title(title)]
    if any(re.match(r"SAP \S+ ", title) and title != "SAP Consultant" for title in specific):
        specific = [title for title in specific if title != "SAP Consultant"]     # a module title says more
    chosen = specific or [title for title in candidates if title]
    unique = {}
    for query in chosen:
        if query.lower() not in unique:
            unique[query.lower()] = query
    return list(unique.values())[:limit]


# ============================================================
# PUBLIC API
# ============================================================

def parse_text(text, today=None):
    """Parse already-extracted resume text (used by parse_resume and the tests)."""
    skills = extract_skills(text)
    return {
        "raw_text": text,
        "contact": extract_contact(text),
        "skills": skills,
        "experience_years": extract_experience_years(text, today),
        "suggested_queries": suggest_queries(text, skills),
    }


def parse_resume(pdf_path, today=None):
    """Offline, deterministic parse of a PDF resume."""
    return parse_text(extract_text(pdf_path), today)


def save_upload(data, original_name, upload_dir=UPLOAD_DIR):
    """Store an uploaded PDF as uploads/resumes/<timestamp>_<safe name>.pdf; returns the path."""
    upload_dir = Path(upload_dir)
    upload_dir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(original_name or "resume").stem).strip("._") or "resume"
    path = upload_dir / f"{datetime.now():%Y%m%d_%H%M%S_%f}_{stem}.pdf"
    path.write_bytes(data)
    return path


# ============================================================
# OPTIONAL GEMINI (upload-time only, never during scraping)
# ============================================================

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
_GEMINI_PROMPT = (
    "Extract from this resume a JSON object with keys: skills (list of skill names, most "
    "important first), roles (list of 2-5 job titles to search for), experience_years (number). "
    "Reply with JSON only.\n\nRESUME:\n"
)


def gemini_available():
    return bool(os.environ.get("GEMINI_API_KEY"))


def parse_with_gemini(text, api_key=None, model=None, transport=None):
    """Ask Gemini for skills/roles/experience. Returns a dict, or raises on any failure."""
    api_key = api_key or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured")
    model = model or os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
    body = {"contents": [{"parts": [{"text": _GEMINI_PROMPT + text[:20000]}]}],
            "generationConfig": {"responseMimeType": "application/json"}}
    with httpx.Client(timeout=60, transport=transport) as client:
        response = client.post(GEMINI_URL.format(model=model), params={"key": api_key}, json=body)
        response.raise_for_status()
    reply = response.json()["candidates"][0]["content"]["parts"][0]["text"]
    return json.loads(re.sub(r"^```(?:json)?|```$", "", reply.strip()).strip())


def merge_ai_result(parsed, ai):
    """Add AI-found skills/roles to the offline parse (offline patterns are kept)."""
    known = {s["name"].lower() for s in parsed["skills"]}
    for item in ai.get("skills", []):        # "Kafka" or {"name": "Kafka", "weight": 2}
        name = item.get("name") if isinstance(item, dict) else item
        if not isinstance(name, str) or not name.strip() or name.strip().lower() in known:
            continue
        weight = item.get("weight", SECONDARY) if isinstance(item, dict) else SECONDARY
        weight = weight if weight in (1, 2, 3) else SECONDARY
        parsed["skills"].append({"name": name.strip(), "pattern": None, "weight": weight})
        known.add(name.strip().lower())
    roles = [r for r in ai.get("roles", []) if isinstance(r, str)]
    parsed["suggested_queries"] = list(dict.fromkeys(roles + parsed["suggested_queries"]))[:6]
    if not parsed.get("experience_years") and isinstance(ai.get("experience_years"), (int, float)):
        parsed["experience_years"] = float(ai["experience_years"])
    return parsed
