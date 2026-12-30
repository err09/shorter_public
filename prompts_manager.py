import json
import re
from config import PROMPTS_FILE

DEFAULT_PROMPTS = [
    {
        "id": "watch_or_not",
        "name": "⏱️ Watch or Not? (Time-Saver)",
        "text": """Act as my personal content curator and time-saver. I need to quickly decide what is worth my time, what to skip, and what key details I shouldn't miss.

1. IDENTIFY GENRE: [A] Political/Opinion, [B] Tutorial/How-To/Workout, [C] Tech/Product Review, or [D] Entertainment/Vlog.
2. APPLY BREAKDOWN:
- [A] Verdict ([SKIP - Low Rigor/Ragebait] or [WORTH IT]), 1-sentence Core Thesis, Quality Critique (fallacies/fluff), Rescued Gems.
- [B] Verdict ([WORTH WATCHING] or [GENERIC - SKIP]), Bulleted Action/Step List, Claimed Benefits.
- [C] Verdict ([BUY/RECOMMENDED] or [PASS/OVERHYPED]), Specs & Pros/Cons, Target Audience.
- [D] Verdict ([INTERESTING] or [FILLER]), 3-bullet TL;DR of highlights.

Transcript:"""
    },
    {
        "id": "drama_filter",
        "name": "🧠 Rigor & Drama Filter",
        "text": """Act as an editor focused on INTELLECTUAL RIGOR and ARGUMENTATIVE QUALITY.

FIRST - EVALUATION:
1. VERDICT: [HIGH RIGOR / SUBSTANTIVE], [LOW RIGOR / SURFACE RHETORIC], or [FACTUAL NEWS / INFORMATIONAL].
2. CRITIQUE: Does the speaker engage with real trade-offs & evidence, or rely on banter, hand-waving, and fallacies?

SECOND - CONDITIONAL SUMMARY:
- IF [LOW RIGOR]: Give a 2-bullet TL;DR, state why it lacks depth, and stop.
- IF [HIGH RIGOR] or [INFORMATIONAL]: Structured breakdown of main arguments, counter-arguments, and key takeaways.

Transcript:"""
    },
    {
        "id": "structured",
        "name": "📋 Clean Structured Summary",
        "text": """Create a clear, well-structured summary of the following video transcript. Include:
- 2-sentence overview
- Main topics & key arguments (bulleted)
- Concrete facts, numbers, tools, or actionable takeaways mentioned

Transcript:"""
    },
    {
        "id": "tldr_3",
        "name": "⚡ Ultra-Short (3 Bullets)",
        "text": """Give me the absolute shortest no-fluff TL;DR of this transcript in exactly 3 crisp bullet points plus 1 sentence on whether it's worth watching.

Transcript:"""
    }
]


def _ensure_file():
    if not PROMPTS_FILE.exists():
        PROMPTS_FILE.write_text(
            json.dumps(DEFAULT_PROMPTS, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )


def list_prompts():
    _ensure_file()
    return json.loads(PROMPTS_FILE.read_text(encoding="utf-8"))


def get_prompt(prompt_id):
    for p in list_prompts():
        if p["id"] == prompt_id:
            return p
    return list_prompts()[0]


def save_prompt(name, text, prompt_id=None, overwrite=False):
    prompts = list_prompts()
    if overwrite and prompt_id:
        for p in prompts:
            if p["id"] == prompt_id:
                p["name"] = name or p["name"]
                p["text"] = text
                PROMPTS_FILE.write_text(
                    json.dumps(prompts, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
                return p

    base_slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "custom"
    base_slug = base_slug[:28]
    existing_ids = {p["id"] for p in prompts}
    new_id = base_slug
    n = 2
    while new_id in existing_ids:
        new_id = f"{base_slug}_{n}"
        n += 1

    new_obj = {"id": new_id, "name": name, "text": text}
    prompts.append(new_obj)
    PROMPTS_FILE.write_text(
        json.dumps(prompts, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return new_obj


def delete_prompt(prompt_id):
    prompts = [p for p in list_prompts() if p["id"] != prompt_id]
    if not prompts:
        prompts = DEFAULT_PROMPTS
    PROMPTS_FILE.write_text(
        json.dumps(prompts, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return True
