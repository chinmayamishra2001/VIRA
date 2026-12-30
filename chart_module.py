import asyncio
import base64
import builtins
import hashlib
import json
import re
import time

from microsoft_agents.activity import Activity, ActivityTypes, Attachment

import background
import doc_render
import knowledge_memory
import vira_data
import ppt_module as pm
from ld_module import _is_personal_chat

CHART_WORDS = r"(graph|graphs|chart|charts|plot|plots|visuali[sz]ation|histogram)"
KINDS = r"(line|bar|column|pie|doughnut|donut|area|stacked\s+(?:bar|column)|trend)"
CHART_RE = re.compile(r"\b(create|make|draw|plot|generate|build|give|show|prepare|display|produce|add|include|need|want)\b(?:\s+\w+){0,6}?\s+"
                      r"(?:" + KINDS + r"\s+)?" + CHART_WORDS + r"\b", re.I)
KIND_RE = re.compile(r"\b" + KINDS + r"\b", re.I)
IN_FILE_RE = re.compile(r"\b(slide|slides|deck|ppt|pptx|presentation|section|document|word|docx|pdf|report)\b", re.I)
QUESTION_RE = re.compile(r"\s*(how|what|why|where|when|which|can you explain|do you)\b", re.I)

CHART_PROMPT = ("""You turn the user's request into ONE chart, built strictly from the sources (the user's message and/or
VIRA's last answer). Return ONE JSON object:
{
 "visual": null
   | {"type": "summary_chart", "chart": "<chart type>", "title": "<chart title with unit>", "categories": ["<label>", ...],
      "series": [{"name": "<series name>", "values": [<number copied exactly from the sources>, ...]}],
      "evidence": ["<exact quote(s) from the sources that contain these numbers>"]}
   | {"type": "calculation", "title": "<chart title including the unit>", "chart": "<chart type>",
      "inputs": [{"name": "<python_name>", "value": <number copied exactly from the sources>, "label": "<what it is, with unit>"}],
      "program": "<short program, see CALCULATIONS>"},
 "needs_from_user": ["<a value the user still has to give, with its unit>"],
 "message_to_user": "<one or two sentences: what the chart shows, or exactly what is missing; never claim you can't make charts>"
}
RULES
- Use exactly the chart type the user names (line, bar, column, pie, doughnut, area, stacked_column, stacked_bar).
  "trend" means line. If none is named, pick the best fit.
- Use "summary_chart" when the numbers to plot are written in the sources; use "calculation" when they must be worked out.
- If the sources have no numbers to plot, set "visual" to null and say in message_to_user which numbers are needed.
""" + pm.FAITHFULNESS_RULES + pm.CALCULATION_RULES)


def _wants_chart(text):
    return bool(CHART_RE.search(text or "")) and not QUESTION_RE.match(text or "") and not IN_FILE_RE.search(text or "")


def _latest(conversation_id, owner):
    import doc_module
    items = []
    deck = pm._cache.get(conversation_id)
    if deck and time.time() - deck["at"] < pm.CACHE_SECONDS:
        items.append(("ppt", deck["at"], deck))
    document = doc_module._cache.get(conversation_id)
    if document and time.time() - document["at"] < doc_module.CACHE_SECONDS:
        items.append(("doc", document["at"], document))
    reply = knowledge_memory.recall(conversation_id, owner)
    if reply:
        items.append(("reply", reply["at"], reply))
    return max(items, key=lambda i: i[1]) if items else None


async def handle_chart_activity(context, gemini_key) -> bool:
    activity = context.activity
    text = (getattr(activity, "text", None) or "").strip()
    if not text or pm._attachments(activity) or not _wants_chart(text):
        return False
    conversation_id = getattr(getattr(activity, "conversation", None), "id", None)
    owner = getattr(getattr(activity, "from_property", None), "aad_object_id", None)
    latest = _latest(conversation_id, owner)
    if latest and latest[0] in ("ppt", "doc") and knowledge_memory.REFERS_RE.search(text):
        return False
    if not _is_personal_chat(activity) or not owner:
        await context.send_activity("Charts can only be created in a 1:1 chat with VIRA.")
        return True
    sources = [{"name": "your message", "text": text, "size": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest()}]
    if vira_data.wanted(text):            # "a chart of my tickets by status": VIRA looks the data up itself
        from employees import get_current_user_email
        email = await get_current_user_email(context, [])
        await background.run(context, lambda chat: _make_chart_from_data(chat, text, sources, gemini_key, email), "Chart")
        return True
    if latest and latest[0] == "reply":
        sources += knowledge_memory.as_sources(latest[2])
    elif latest:
        sources += list(latest[2].get("sources") or [])
    await background.run(context, lambda chat: _make_chart(chat, text, sources, gemini_key), "Chart")
    return True


async def _make_chart_from_data(chat, request, sources, gemini_key, email):
    await background.status(chat, "Looking up your data.")
    await _make_chart(chat, request, sources + await vira_data.sources_for(request, email), gemini_key)


async def _make_chart(chat, request, sources, gemini_key):
    await background.status(chat, "Creating your chart.")
    try:
        parts = [{"text": CHART_PROMPT}, {"text": f"USER REQUEST:\n{request}\n\nSOURCES:\n{pm._source_block(sources)}"}]
        for attempt in range(2):
            raw = await pm._gemini(parts, gemini_key, json_out=True)
            answer = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
            proposed = answer.get("visual") if isinstance(answer.get("visual"), dict) else None
            plan = {"title": "Chart", "needs_from_user": list(answer.get("needs_from_user") or []),
                    "slides": [{"title": (proposed or {}).get("title") or "Chart", "sections": [], "visual": proposed}]}
            warnings = []
            if proposed:
                quiet = builtins.print
                builtins.print = lambda *a, **k: None
                try:
                    warnings = pm.verify_plan(plan, sources, [], [])
                except ValueError:
                    warnings = ["The chart's figures couldn't be traced to your message or my last answer."]
                    plan["slides"] = []
                finally:
                    builtins.print = quiet
            slide = (plan.get("slides") or [{}])[0]
            visual = slide.get("visual")
            if visual or not proposed:
                break
            parts.append({"text": "Your previous answer was rejected by the checks: " + " ".join(warnings)
                                  + " Every number must be copied exactly from the sources, and a calculation program may only "
                                  "use number literals 0, 1, 2, 12, 24, 52, 60, 100, 365, 1000, 1000000, 1000000000; put every "
                                  "other number in 'inputs'. Return the corrected JSON."})
        if proposed and not visual:
            reasons = " ".join(w for w in warnings if w)
            await chat.send_activity("I couldn't build that chart only from the figures you gave"
                                     + (f" ({reasons.rstrip('.')})" if reasons else "")
                                     + ". Please check the figures, or include them in your message, and ask again.")
            return True
        if not visual:
            note = str(answer.get("message_to_user") or "").strip()
            needs = pm._needs_message(plan)
            reply = note or "I couldn't find numbers to chart in your message or my last answer."
            if needs:
                reply += "\n\n" + needs
            elif not note:
                reply += " Please include the figures, e.g. *\"line graph of tickets: Jan 120, Feb 135, Mar 150\"*."
            await chat.send_activity(reply)
            return True
        png, note = await asyncio.to_thread(_render, visual, slide)
    except Exception as ex:
        print(f"[CHART] Failed: {type(ex).__name__}: {ex}")
        await chat.send_activity("I couldn't create the chart this time. Please try again, or include the figures in your message.")
        return True
    text = str(answer.get("message_to_user") or "Here is your chart.").strip()
    if note:
        text += "\n\n" + note.replace("\n", "  \n")
    if warnings:
        text += "\n\nPlease note:\n" + "\n".join(f"- {w}" for w in warnings[:4])
    text += "\n\nTo put it in a file, say *\"create a PPT of this\"* or *\"create a Word document of this\"*."
    png = await asyncio.to_thread(_fit_for_teams, png)
    image = Attachment(content_type="image/png", name="chart.png", content_url="data:image/png;base64," + base64.b64encode(png).decode())
    await chat.send_activity(Activity(type=ActivityTypes.message, text=text, attachments=[image]))
    knowledge_memory.remember(chat.activity, request, f"{text}\n\nChart data:\n{_data_lines(visual, slide)}",
                              [{"snippet": s["text"], "files": [s["name"]]} for s in sources if s["name"] != "your message"])
    return True


def _data_lines(visual, slide):
    if visual["type"] == "calculation":
        result = slide.get("_calc") or pm.run_calculation(visual)
        labels, series = result["labels"], result["series"]
    else:
        labels = [str(c) for c in visual["categories"]]
        series = [(str(s.get("name") or "Value"), s["values"]) for s in visual["series"]]
    return "\n".join(f"{name}: " + ", ".join(f"{l} {pm._fmt(v)}" for l, v in zip(labels, values) if v is not None)
                     for name, values in series)


def _fit_for_teams(png):
    import io
    from PIL import Image
    image = Image.open(io.BytesIO(png))
    image.thumbnail((1000, 1000))
    out = io.BytesIO()
    image.save(out, "PNG", optimize=True)
    return out.getvalue()


def _render(visual, slide):
    if visual["type"] == "calculation":
        result = slide.get("_calc") or pm.run_calculation(visual)
        return doc_render.chart_png(visual.get("chart") or "line", result["labels"], result["series"], visual.get("title") or ""), \
            pm._calc_note(visual, result)
    categories = [str(c) for c in visual["categories"]][:12]
    series = [(str(s.get("name") or visual.get("title") or "Value"), [pm._number(v) for v in s["values"]][:len(categories)])
              for s in visual["series"][:pm.MAX_SERIES]]
    return doc_render.chart_png(visual.get("chart") or "column", categories, series, visual.get("title") or ""), ""
