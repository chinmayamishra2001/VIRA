"""External "Download" and "Generate and download": the offer, text to Word/PDF, and a slide plan to PowerPoint.
No network: the AI call is replaced by a fixed plan."""
import asyncio
import io
import json

import pytest

import external_files as F

ANSWER = """# Phishing awareness

Phishing emails try to trick you into giving away passwords or money.

## Warning signs

- The sender's address doesn't match the company
- Urgent requests for passwords or payments
- Links that point somewhere unexpected

## What to do

1. Don't click the link.
2. Report the email to IT.
3. Delete it.

Stay alert: **most attacks start with one click**.
"""


def test_offer_only_for_files():
    assert F.offer_for("Make a presentation about phishing") == ["pptx"]
    assert F.offer_for("can you create 6 slides on solar energy") == ["pptx"]
    assert F.offer_for("Write a report on remote work") == ["docx", "pdf"]
    assert F.offer_for("give me a PDF document about first aid") == ["pdf"]
    assert F.offer_for("Explain how solar panels work") == []
    assert F.offer_for("What is a slide in a playground?") == []


def test_title_and_chapters_keep_structure_and_order():
    title = F.title_from("make a presentation about phishing", ANSWER)
    assert title == "Phishing awareness"
    chapters = F.chapters_from(ANSWER, title)
    assert [c["heading"] for c in chapters] == ["Overview", "Warning signs", "What to do"]
    assert chapters[1]["points"]["style"] == "bullets" and len(chapters[1]["points"]["items"]) == 3
    assert chapters[1]["paragraphs"] == []
    # a list followed by more text keeps its order as numbered lines
    assert chapters[2]["points"] is None
    assert chapters[2]["paragraphs"][0].startswith("1.") and chapters[2]["paragraphs"][-1].startswith("Stay alert")
    assert "**" not in json.dumps(chapters)


def test_title_from_question_without_heading():
    assert F.title_from("Please write a report on remote work?", "Remote work is common.") == "Remote work"
    assert F.title_from("", "Just text") == "VIRA answer"


@pytest.mark.parametrize("kind,magic", [("docx", b"PK"), ("pdf", b"%PDF")])
def test_build_document(kind, magic):
    data, name = F.build_document("make a report about phishing", ANSWER, kind, {"name": "Test User"})
    assert data[:len(magic)] == magic and name == f"Phishing awareness.{kind}"


def test_plan_cleaning_and_deck(monkeypatch):
    raw = json.dumps({"title": "Phishing awareness", "subtitle": None, "slides": [
        {"title": "Warning signs", "sections": [{"heading": None, "style": "bullets",
                                                 "items": [{"text": "Odd sender"}, {"text": "Urgent requests"}, ""]}],
         "notes": "Explain the signs."},
        {"title": "", "sections": []},                                  # dropped: no title
        {"title": "What to do", "sections": [{"style": "weird", "items": ["Report it", "Delete it"]}]}]})

    async def fake_chat(messages, thinking=None, json_out=False, **kw):
        assert kw.get("purpose") == "external" and json_out          # counted against the External allowance
        return "```json\n" + raw + "\n```"
    import llm
    monkeypatch.setattr(llm, "call_gemini_chat", fake_chat)
    plan = asyncio.run(F.plan_deck("make a presentation about phishing", ANSWER))
    assert [s["title"] for s in plan["slides"]] == ["Warning signs", "What to do"]
    assert plan["slides"][1]["sections"][0]["style"] == "bullets"
    assert "Report it" in F.plan_text(plan)
    data, name = F.build_deck(plan, {"name": "Test User"})
    from pptx import Presentation
    prs = Presentation(io.BytesIO(data))
    assert name == "Phishing awareness.pptx" and len(prs.slides) == 4   # cover, 2 content, closing


def test_bad_plan_raises():
    with pytest.raises(Exception):
        F._clean_plan('{"slides": []}')
