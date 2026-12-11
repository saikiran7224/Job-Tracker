"""core/contacts.py: emails, phones, hiring-post detection, role detection and optional OCR.
All names, emails and numbers are fictional."""
import json
import subprocess
from pathlib import Path

import httpx
import pytest

from core import contacts
from core.contacts import (OCR_SKIPPED, detect_post_role, extract_contacts, extract_emails, extract_phones,
                           extract_image_text, is_hiring_post, needs_ocr, ocr_image_bytes)


# ------------------------------------------------------------------ emails

def test_emails_lowercased_deduplicated_in_order():
    text = "Send CV to HR.Team@Acme-Corp.in, cc jobs@acme.in; again hr.team@acme-corp.in."
    assert extract_emails(text) == ("hr.team@acme-corp.in", "hr.team@acme-corp.in, jobs@acme.in")


def test_email_placeholders_and_image_names_ignored():
    text = "logo@2x.png icon@3x.webp you@example.com name@domain.com someone@linkedin.com yourname@acme.in"
    assert extract_emails(text) == ("", "")


def test_obfuscated_email_is_recovered():
    assert extract_emails("mail: careers [at] example-tech [dot] in")[0] == "careers@example-tech.in"
    assert extract_emails("careers(at)sample(dot)co")[0] == "careers@sample.co"


# ------------------------------------------------------------------ phones

@pytest.mark.parametrize("text, expected", [
    ("Call 9876543210", "+919876543210"),
    ("WhatsApp: +91 98765 43210", "+919876543210"),
    ("Ph: +91-98765-43210", "+919876543210"),
    ("098765 43210", "+919876543210"),
    ("91 9876543210", "+919876543210"),
    ("US office +1 (415) 555-0123", "+14155550123"),
    ("UK +44 20 7946 0958", "+442079460958"),
])
def test_phone_formats_are_normalized(text, expected):
    assert extract_phones(text)[0] == expected


@pytest.mark.parametrize("text", [
    "Batch 2025-2026 and 2024 - 2025 graduates",       # years
    "CTC 1200000 per annum, salary 9500000",           # salaries
    "Salary: ₹ 8500000",
    "Office pin code: 560001, Pune 411014",            # pin codes
    "Landline 020 2567 8910",                          # landline without + code
    "Ref id 5123456789 / 1234567890",                  # 10 digits not starting 6-9
    "9999999999",                                      # placeholder
])
def test_non_phone_numbers_are_rejected(text):
    assert extract_phones(text) == ("", "")


def test_multiple_phones_deduplicated():
    primary, everything = extract_phones("Call 9876543210 or +91 98765 43210 or 8123456789")
    assert primary == "+919876543210" and everything == "+919876543210, +918123456789"


def test_extract_contacts_tracks_source():
    caption_only = extract_contacts("Mail jobs@acme.in", "")
    assert caption_only["contact_source"] == "Caption" and caption_only["has_email"] and not caption_only["has_phone"]
    image_only = extract_contacts("We are hiring! Details in the poster.", "Call 9876543210, hr@acme.in")
    assert image_only["contact_source"] == "Image OCR"
    assert image_only["primary_email"] == "hr@acme.in" and image_only["primary_phone"] == "+919876543210"
    both = extract_contacts("Mail jobs@acme.in", "Call 9876543210 or mail jobs@acme.in")
    assert both["contact_source"] == "Caption + Image OCR"
    assert both["all_emails"] == "jobs@acme.in"                       # caption first, no duplicates
    none = extract_contacts("We are hiring", "")
    assert none["contact_source"] == "" and not none["has_email"] and not none["has_phone"]


# ------------------------------------------------------------------ hiring posts

@pytest.mark.parametrize("text", [
    "We are hiring Java Developers! Share your resume at jobs@acme.in",
    "#hiring SAP SD Consultant, immediate joiners preferred",
    "Urgent requirement: QA Engineer. Send your CV to 9876543210",
    "Openings for Data Analyst in Pune. Interested candidates DM me.",
    "Looking for an experienced Spring Boot developer for our team",
    "Java Developer role - mail hr@acme.in",                         # contact + role keyword
])
def test_hiring_posts_detected(text):
    assert is_hiring_post(text)


@pytest.mark.parametrize("text", [
    "#OpenToWork I am looking for a Java Developer role. Please refer me!",
    "Actively looking for new opportunities as a QA Engineer. My resume is attached.",
    "I'm seeking a new role in data analytics, immediate joiner",
    "Congrats to the team on the product launch!",
    "",
])
def test_job_seeker_and_other_posts_rejected(text):
    assert not is_hiring_post(text)


def test_recruiter_hashtags_mentioning_open_to_work_still_count_when_clearly_hiring():
    assert is_hiring_post("We are hiring Java developers. Candidates #opentowork welcome. Send your CV.")


# ------------------------------------------------------------------ roles

def test_role_prefers_your_target_titles():
    text = "We are hiring a Java Backend Developer (Spring Boot) in Pune"
    assert detect_post_role(text, ["Java Developer", "Java Backend Developer"]) == "Java Backend Developer"


def test_target_title_keeps_seniority_from_the_post():
    assert detect_post_role("We are hiring Senior Java Developer!", ["Java Developer"]) == "Senior Java Developer"
    assert detect_post_role("Hiring Sr. Java-Developer", ["Java Developer"]) == "Sr. Java Developer"
    assert detect_post_role("Hiring Senior QA Lead", ["Senior QA Lead"]) == "Senior QA Lead"


@pytest.mark.parametrize("text, role", [
    ("WE ARE HIRING – Sr. Developer (Databricks + AWS)\nLocation: Pune", "Sr. Developer"),
    ("Dear candidates,\n\nWe are hiring Role - Senior Test Engineer\nExp 3-5 yrs", "Senior Test Engineer"),
    ("URGENT HIRING\nRole: SAP SD Consultant\nMail resume to a@b.in", "SAP SD Consultant"),
    ("Position: Data Analyst | Bangalore | 2-4 yrs", "Data Analyst"),
    ("Hiring for QA Automation Engineer with 2+ years", "QA Automation Engineer"),
    ("We need a strong Java Spring Boot Microservices Developer!", "Java Spring Boot Microservices Developer"),
    ("WE ARE HIRING SENIOR JAVA DEVELOPER", "Senior Java Developer"),
])
def test_role_patterns(text, role):
    assert detect_post_role(text) == role


def test_generic_hiring_phrases_give_no_role():
    assert detect_post_role("Hiring for specialized roles in Tech, Data, or Ops") == ""
    assert detect_post_role("Congrats team!") == ""


# ------------------------------------------------------------------ OCR

@pytest.fixture
def no_ocr_tools(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("TESSERACT_CMD", raising=False)
    monkeypatch.setattr(contacts.shutil, "which", lambda name: None)
    monkeypatch.setattr(contacts, "WINDOWS_TESSERACT", ())


def test_ocr_skipped_gracefully_without_tools(no_ocr_tools, tmp_path):
    image = tmp_path / "poster.png"
    image.write_bytes(b"\x89PNG fake")
    assert extract_image_text(image) == ("", OCR_SKIPPED)
    assert ocr_image_bytes(b"\x89PNG fake") == ("", OCR_SKIPPED)
    assert not contacts.ocr_available()


def test_tesseract_cli_is_used_and_temp_file_removed(no_ocr_tools, monkeypatch):
    monkeypatch.setattr(contacts.shutil, "which", lambda name: "/usr/bin/tesseract")
    seen = {}

    def fake_run(args, capture_output, timeout, check):
        seen["args"], seen["path"] = args, Path(args[1])
        assert seen["path"].exists() and seen["path"].read_bytes() == b"PNGDATA"
        return subprocess.CompletedProcess(args, 0, stdout=b"Mail hr@acme.in\nCall 9876543210\n", stderr=b"")

    text, note = ocr_image_bytes(b"PNGDATA", runner=fake_run)
    assert note == "Tesseract" and "hr@acme.in" in text
    assert seen["args"][0] == "/usr/bin/tesseract" and seen["args"][2] == "stdout"
    assert not seen["path"].exists()                                  # temp PNG always cleaned up


def test_tesseract_failure_falls_back_to_gemini(no_ocr_tools, monkeypatch, tmp_path):
    monkeypatch.setattr(contacts.shutil, "which", lambda name: "tesseract")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    image = tmp_path / "poster.png"
    image.write_bytes(b"PNGDATA")

    def broken_run(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"Error opening data file")

    def handler(request):
        body = json.loads(request.content)
        parts = body["contents"][0]["parts"]
        assert parts[1]["inline_data"]["mime_type"] == "image/png" and request.url.params["key"] == "test-key"
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "Role: QA Engineer\njobs@acme.in"}]}}]})

    text, note = extract_image_text(image, runner=broken_run, transport=httpx.MockTransport(handler))
    assert note == "Gemini Vision" and "jobs@acme.in" in text


def test_ocr_errors_never_raise(no_ocr_tools, monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    image = tmp_path / "poster.png"
    image.write_bytes(b"PNGDATA")
    transport = httpx.MockTransport(lambda request: httpx.Response(500))
    text, note = extract_image_text(image, transport=transport)
    assert text == "" and note.startswith("OCR failed")


def test_needs_ocr_only_for_hiring_posts_with_image_and_missing_contacts():
    hiring = "We are hiring QA Engineers, details in the image"
    assert needs_ocr(hiring, has_image=True)
    assert not needs_ocr(hiring, has_image=False)
    assert not needs_ocr("Happy Diwali everyone!", has_image=True)
    assert needs_ocr(hiring + " mail jobs@acme.in", has_image=True)            # phone still missing
    assert not needs_ocr(hiring + " mail jobs@acme.in or call 9876543210", has_image=True)
