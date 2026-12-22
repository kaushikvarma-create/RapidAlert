"""
The report PDF's page with autoescape on (step 14): the same text as before, and the model's text can no
longer become markup.

What it pins, on synthetic data (no site value):
  * render_report_html() (autoescape on, written_summary_html marked safe) and the template rendered the way
    it was before step 14 (Environment() without autoescape) give pages whose extracted text is the same,
    with &, quotes, apostrophes and a lone < in the model's text, camera names and settings; the links of
    the written summary to the incident rows stay links;
  * the PDFs WeasyPrint makes from the two pages have the same extracted text (pypdf);
  * text from the model that looks like markup (<b>, <img>, </td>) is shown as written, where before it
    became part of the page.

The mail bodies (watchdog_emailer.py, reporting_service._send_email_smtp) are still f-strings with their
own escaping; they become templates with autoescape in step 30 and are not changed here.
"""
from __future__ import annotations

import html
import io
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List

import pytest
from jinja2 import Environment

from backend.services.reporting_service import ReportingService, render_report_html

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = (ROOT / "backend" / "templates" / "report_template.html").read_text(encoding="utf-8")


class _Text(HTMLParser):
    """The text a reader sees: character data outside <style> and <head>, entities resolved, links kept as marks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self.skip = 0
        self.links: List[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "head"):
            self.skip += 1
        if tag == "a":
            self.links.append(dict(attrs).get("href", ""))
        if tag in ("b", "img", "script"):
            self.parts.append(f"<{tag}>")          # a tag in the page shows here, so markup cannot hide

    def handle_endtag(self, tag):
        if tag in ("style", "head"):
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def extract(page: str) -> Dict[str, Any]:
    parser = _Text()
    parser.feed(page)
    return {"text": " ".join(" ".join(parser.parts).split()), "links": parser.links}


def _events(obs: str) -> List[Dict[str, Any]]:
    return [
        {"id": 11, "no": 1, "ref": "E1", "ts": "10:15:00", "cam": "GATE_1", "sev": "HIGH", "type": "Motion event",
         "obs": obs, "img_path": None, "mtime": 1.0},
        {"id": 12, "no": 2, "ref": "E2", "ts": "11:40:20", "cam": "YARD_2", "sev": "MEDIUM", "type": "Follow-up check",
         "obs": "Two workers carry a ladder; the area is \"tidy\" & dry.", "img_path": None, "mtime": 2.0},
    ]


def _context(obs: str, summary_marked: str, site: str = "North Yard & Store") -> Dict[str, Any]:
    events = _events(obs)
    return dict(
        settings={"title": "Site Monitoring Report", "site_name": site, "provider_name": "Provider 'P' & Co",
                  "site_logo": "", "provider_logo": ""},
        date_str="21 Dec 2026", time_window="06:00 – 12:00", shift_name="6-HOUR (06:00–12:00)",
        stats={"total_analyses": 40, "high_count": 1, "med_count": 1, "peak_workers": 3, "motion_events": 2,
               "active_cameras_count": 2, "total_cameras_count": 3, "sanitation_count": 0},
        general_info=[["GATE_1", "3", "10:15"], ["YARD_2 & annex", "1", "11:40"]],
        all_events=events,
        routines={"GATE_1": "Normal & quiet"},
        zone_activity=[{"cam": "GATE_1", "zone": "Gate 'A'", "summary": "People pass in & out; a < b holds.",
                        "key_frames": []}],
        written_summary=ReportingService._plain_summary(summary_marked),
        written_summary_html=ReportingService._link_summary_to_events(summary_marked, events),
    )


SUMMARY = ("At 10:15 [a worker climbs the ladder](E1) at GATE_1 at 10:15:00 & stays 'about' 2 min; "
           "later [two workers carry it](E2) at YARD_2 at 11:40:20. Nothing else \"notable\"; 3 < 4.")
PLAIN_OBS = "A worker climbs a ladder near the gate & holds the \"rail\"; it's windy, 3 < 5 people."


def _before(context: Dict[str, Any]) -> str:
    """The page as reporting_service built it before step 14: no autoescape, the template as it was (the two
    names in the footer's CSS went in unescaped then, as they still do with `| safe`)."""
    return Environment().from_string(TEMPLATE).render(**context)


def test_same_text_before_and_after_escaping():
    context = _context(PLAIN_OBS, SUMMARY)
    before, after = extract(_before(dict(context))), extract(render_report_html(TEMPLATE, **dict(context)))
    assert after == before
    assert "#ev-11" in after["links"] and "#ev-12" in after["links"]
    assert "& holds the \"rail\"; it's windy, 3 < 5 people" in after["text"]


def test_escaping_changes_only_escaped_characters():
    context = _context(PLAIN_OBS, SUMMARY)
    before, after = _before(dict(context)), render_report_html(TEMPLATE, **dict(context))
    assert before != after
    assert html.unescape(after) == html.unescape(before.replace("&#39;", "'"))


def test_the_footer_names_in_css_are_not_escaped():
    page = render_report_html(TEMPLATE, **_context(PLAIN_OBS, SUMMARY))
    assert 'content: "North Yard & Store • Site Monitoring Report • Provider \'P\' & Co";' in page


def test_markup_from_the_model_is_shown_as_text():
    obs = "Worker <b>falls</b> <img src=x onerror=alert(1)> </td></tr> end"
    context = _context(obs, "[a <b>bold</b> claim](E1) at GATE_1 at 10:15:00.")
    before, after = extract(_before(dict(context))), extract(render_report_html(TEMPLATE, **dict(context)))
    assert "<b> falls" in before["text"] or "<b>falls" in before["text"].replace(" ", "")      # was markup
    assert obs in after["text"]                                                                  # now text
    assert "a <b>bold</b> claim" in after["text"]          # the summary escaped its words already, before and after


def test_pdf_text_is_the_same_before_and_after():
    weasyprint = pytest.importorskip("weasyprint")
    pypdf = pytest.importorskip("pypdf")
    context = _context(PLAIN_OBS, SUMMARY)

    def pdf_text(page: str) -> str:
        data = weasyprint.HTML(string=page).write_pdf()
        reader = pypdf.PdfReader(io.BytesIO(data))
        return " ".join(" ".join(p.extract_text() or "" for p in reader.pages).split())

    before, after = pdf_text(_before(dict(context))), pdf_text(render_report_html(TEMPLATE, **dict(context)))
    assert after == before
    assert "North Yard & Store" in after and "3 < 5 people" in after
