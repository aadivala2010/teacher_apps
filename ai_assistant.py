"""Shared, server-side AI assistant generation and validation.

Only this module talks to Gemini for the assistant features.  Every response is
validated here before it is returned to the browser.  Provider details, prompts,
keys, and curriculum text are never included in client-facing errors or logs.
"""

from __future__ import annotations

import io
import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DAY_KEYS = ("monday", "tuesday", "wednesday", "thursday", "friday")
DAY_LABELS = {
    "monday": "Monday",
    "tuesday": "Tuesday",
    "wednesday": "Wednesday",
    "thursday": "Thursday",
    "friday": "Friday",
}
CENTER_KEYS = (
    "dramatic_play",
    "construction",
    "music",
    "art",
    "writing",
    "manipulative_center",
    "science",
    "sensory",
    "language_literacy",
)
CENTER_LABELS = {
    "dramatic_play": "Dramatic Play",
    "construction": "Construction",
    "music": "Music",
    "art": "Art",
    "writing": "Writing",
    "manipulative_center": "Manipulative Center",
    "science": "Science",
    "sensory": "Sensory",
    "language_literacy": "Language Literacy",
}
ASSESSMENT_OPTIONS = ("Checklist", "Observation with Notes", "Portfolio")

PLANNER_FIELD_DEFS: list[tuple[str, str]] = []
for _day in DAY_KEYS:
    _label = DAY_LABELS[_day]
    PLANNER_FIELD_DEFS.extend(
        [
            (f"circle_time.{_day}", f"{_label} Circle Time"),
            (f"small_group_1.{_day}", f"{_label} Small Group 1"),
            (f"small_group_2.{_day}", f"{_label} Small Group 2"),
        ]
    )
PLANNER_FIELD_DEFS.append(("outdoor_learning", "Outdoor Learning"))
for _center in CENTER_KEYS:
    PLANNER_FIELD_DEFS.append((f"centers.{_center}", CENTER_LABELS[_center]))

PLANNER_FIELD_KEYS = tuple(key for key, _label in PLANNER_FIELD_DEFS)
PLANNER_FIELD_LABELS = dict(PLANNER_FIELD_DEFS)

WRITING_KINDS = {
    "newsletter": "Classroom newsletter",
    "conference-guide": "Conference guide template",
    "teacher-bio": "Teacher bio",
    "welcome-note": "Welcome note",
    "classroom-jobs": "Classroom jobs",
    "routines": "Classroom routines",
    "co-teacher-notes": "Co-teacher notes",
    "snack-list": "Snack list",
    "supply-list": "Supply list",
    "read-aloud-questions": "Read-aloud questions",
}

MAX_REQUEST_BYTES = 200_000
MAX_CURRICULUM_BYTES = 4 * 1024 * 1024
MAX_CURRICULUM_BLOCKS = 300
MAX_CURRICULUM_TOTAL_CHARS = 180_000
PROVIDER_TIMEOUT_SECONDS = 30
DEFAULT_MODEL = "gemini-2.5-flash-lite"

MAX_OUTPUT_TOKENS = {
    "planner-week": 4096,
    "planner-field": 700,
    "activity-descriptor": 1400,
    "writing-draft": 1500,
    "adapt-week": 4096,
    "materials-list": 1400,
    "coverage-compare": 1400,
    "period-summary": 1200,
    "curriculum-match": 1800,
}

AI_ACTIONS = set(MAX_OUTPUT_TOKENS) | {"repeat-check"}


class AIAuthError(Exception):
    """The request did not include a valid signed-in teacher."""


class AIForbiddenError(Exception):
    """The signed-in teacher is not on the rollout allowlist."""


class AIProviderError(Exception):
    """Gemini failed.  The message is safe to show to the teacher."""


class AIValidationError(ValueError):
    """The request or the model output failed validation."""


def _safe_str(value: object) -> str:
    if value is None:
        return ""
    return str(value)


def _clean_text(value: object, field: str, max_length: int, required: bool = True) -> str:
    text = _safe_str(value).replace("\r\n", "\n").replace("\r", "\n").strip()
    if required and not text:
        raise AIValidationError(f"{field} is required.")
    if len(text) > max_length:
        raise AIValidationError(f"{field} is too long.")
    return text


def _clip(value: str, max_length: int) -> str:
    value = value or ""
    if len(value) <= max_length:
        return value
    return value[: max_length - 1].rstrip() + "…"


def _normalize_match_text(value: object) -> str:
    return re.sub(r"\s+", " ", _safe_str(value)).strip().casefold()


def _safe_int(value: object, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def user_for_token(token: str) -> dict | None:
    """Indirection point for tests and for the Supabase auth lookup."""
    import supabase_sync

    return supabase_sync.get_user(token)


def authorize(auth_token: str) -> dict:
    token = _safe_str(auth_token).strip()
    if not token:
        raise AIAuthError("Sign in to use the AI Assistant.")
    user = user_for_token(token)
    if not user or not user.get("email"):
        raise AIAuthError("Sign in to use the AI Assistant.")

    allowed_raw = os.environ.get("AI_ASSISTANT_ALLOWED_EMAILS", "")
    allowed = [item.strip().lower() for item in allowed_raw.split(",") if item.strip()]
    email = _safe_str(user.get("email")).strip().lower()
    if not allowed or ("*" not in allowed and email not in allowed):
        raise AIForbiddenError("The AI Assistant is not enabled for this account yet.")
    return user


def handle_request(payload: dict, auth_token: str) -> dict:
    if not isinstance(payload, dict):
        raise AIValidationError("Send an AI Assistant request.")
    action = _clean_text(payload.get("action"), "Action", 40)
    if action not in AI_ACTIONS:
        raise AIValidationError("That AI Assistant action is not supported.")

    authorize(auth_token)

    if action == "repeat-check":
        result = _handle_repeat_check(payload)
    else:
        prompt, schema, max_tokens = _build_request(action, payload)
        raw = call_gemini(prompt, schema, max_tokens, action)
        result = _validate_response(action, raw, payload)

    return {"ok": True, "action": action, "result": result}


def _build_request(action: str, payload: dict) -> tuple[str, dict, int]:
    if action == "planner-week":
        return _planner_week_request(payload, adapt=False)
    if action == "adapt-week":
        return _planner_week_request(payload, adapt=True)
    if action == "planner-field":
        return _planner_field_request(payload)
    if action == "activity-descriptor":
        return _activity_descriptor_request(payload)
    if action == "writing-draft":
        return _writing_draft_request(payload)
    if action == "materials-list":
        return _materials_request(payload)
    if action == "coverage-compare":
        return _coverage_request(payload)
    if action == "period-summary":
        return _summary_request(payload)
    if action == "curriculum-match":
        return _curriculum_match_request(payload)
    raise AIValidationError("That AI Assistant action is not supported.")


# ---------------------------------------------------------------------------
# Planner prompts and schemas
# ---------------------------------------------------------------------------


def _planner_activity_schema() -> dict:
    properties = {}
    for key in PLANNER_FIELD_KEYS:
        properties[key] = {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "assessment": {"type": "string"},
            },
            "required": ["text"],
        }
    return {
        "type": "object",
        "properties": {
            "activities": {
                "type": "object",
                "properties": properties,
                "required": list(PLANNER_FIELD_KEYS),
            },
            "books": {
                "type": "array",
                "maxItems": 5,
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "author": {"type": "string"},
                    },
                    "required": ["title"],
                },
            },
            "notes": {"type": "string"},
        },
        "required": ["activities"],
    }


def _planner_week_request(payload: dict, adapt: bool) -> tuple[str, dict, int]:
    theme = _clean_text(payload.get("theme"), "Theme", 160)
    constraints = _clean_text(payload.get("constraints", ""), "Constraints", 1200, required=False)

    source_text = ""
    if adapt:
        plans = _normalize_plans(payload.get("plans"))
        source_text = _plans_prompt_text(plans)

    field_lines = "\n".join(f"- {key}: {label}" for key, label in PLANNER_FIELD_DEFS)
    if adapt:
        task = (
            "Adapt the selected saved plans to the new theme. Keep the same classroom routines and "
            "the same level of detail, but change the activities, materials, and books to fit the new theme."
        )
        source_block = f"\nSelected saved plans (use only these):\n{source_text}\n"
    else:
        task = "Create one complete, original week of activities for the theme."
        source_block = ""

    prompt = (
        "You are an experienced Pre-K teacher assistant. Write classroom-ready activities for "
        "four-year-old children. Keep every activity safe, simple, and practical for a typical Pre-K room.\n\n"
        f"Theme: {theme}\n"
        f"Optional constraints (supplies, books, indoor-only, etc.): {constraints or 'None provided.'}\n"
        f"{source_block}\n"
        f"{task}\n\n"
        "Write every activity in future continuous tense, for example: "
        "\"Children will be sorting objects by shape.\" Use one or two short sentences per field. "
        "Do not use real student names or describe individual children. Do not claim mastery. "
        "If the constraints mention limited supplies, use only those supplies. If the constraints say "
        "indoor-only, keep every activity indoors.\n\n"
        "Return exactly these 25 activity fields and no other field keys:\n"
        f"{field_lines}\n\n"
        "Also suggest three to five real picture books that fit the theme. Suggested book titles may be "
        "unverified, so they will be labeled as suggestions in the app. Do not invent an author if you are "
        "unsure; leave the author empty rather than guessing.\n\n"
        "Assessments are optional. If you suggest one, use exactly one of these values: "
        f"{', '.join(ASSESSMENT_OPTIONS)}. An assessment is a way to observe learning, never a claim "
        "about a child's performance.\n\n"
        "Return only valid JSON in the requested schema."
    )
    return prompt, _planner_activity_schema(), MAX_OUTPUT_TOKENS["adapt-week" if adapt else "planner-week"]


def _planner_field_request(payload: dict) -> tuple[str, dict, int]:
    field_key = _clean_text(payload.get("fieldKey"), "Field", 80)
    if field_key not in PLANNER_FIELD_KEYS:
        raise AIValidationError("That planner field is not supported.")
    theme = _clean_text(payload.get("theme"), "Theme", 160)
    constraints = _clean_text(payload.get("constraints", ""), "Constraints", 1200, required=False)
    current_text = _clean_text(payload.get("currentText", ""), "Current text", 800, required=False)

    prompt = (
        "You are an experienced Pre-K teacher assistant writing for four-year-old children.\n"
        f"Theme: {theme}\n"
        f"Constraints: {constraints or 'None provided.'}\n"
        f"Field key: {field_key}\n"
        f"Field label: {PLANNER_FIELD_LABELS[field_key]}\n"
        f"Current text (rewrite this activity, do not copy it): {current_text or '(empty)'}\n\n"
        "Write one fresh, concise activity in future continuous tense, for example: "
        "\"Children will be sorting objects by shape.\" Use one or two short sentences. "
        "Keep it safe, practical, and appropriate for four-year-olds. Do not use real student names. "
        "Do not claim mastery. Assessments are optional; if you suggest one, use exactly one of: "
        f"{', '.join(ASSESSMENT_OPTIONS)}.\n\n"
        "Return only valid JSON with the requested fieldKey, text, and optional assessment."
    )
    schema = {
        "type": "object",
        "properties": {
            "fieldKey": {"type": "string"},
            "text": {"type": "string"},
            "assessment": {"type": "string"},
        },
        "required": ["fieldKey", "text"],
    }
    return prompt, schema, MAX_OUTPUT_TOKENS["planner-field"]


# ---------------------------------------------------------------------------
# Activity Descriptor
# ---------------------------------------------------------------------------


def _activity_descriptor_request(payload: dict) -> tuple[str, dict, int]:
    plan = _normalize_plan(payload.get("plan"))
    day = _clean_text(payload.get("day"), "Day", 20).lower()
    if day not in DAY_KEYS:
        raise AIValidationError("Choose a weekday for the Activity Descriptor.")
    notes = _clean_text(payload.get("notes", ""), "Class notes", 1200, required=False)

    day_text = _day_plan_text(plan, day)
    prompt = (
        "You are helping a Pre-K teacher turn a saved weekly plan into an Activity Descriptor. "
        "The Activity Descriptor is evidence of what was planned, not a claim about a child's performance.\n\n"
        f"Selected day: {DAY_LABELS[day]}\n"
        f"Theme: {plan['theme'] or '(none)'}\n"
        f"Saved books: {plan['books'] or '(none)'}\n"
        f"Day activities and centers:\n{day_text}\n\n"
        f"Teacher notes about what happened (class-level only): {notes or 'No notes were provided.'}\n\n"
        "Return three arrays of short, plain-text strings:\n"
        "- activities: three to six classroom activities drawn from the plan.\n"
        "- skills: three to six skills the children practiced. Describe skills as practiced, not mastered. "
        "Do not use the word mastered unless the teacher notes explicitly support it.\n"
        "- links: three to six broad learning areas such as Language and Literacy, Mathematical Thinking, "
        "Wellness, Creative Expression, Social-Emotional Learning, Scientific Exploration, or Citizens of the World.\n\n"
        "If teacher notes are provided, you may use past tense to describe what happened. If no notes are "
        "provided, keep the wording planned (for example, \"Children will be...\"). Do not include real student "
        "names, photos, records, or identifiable observations.\n\n"
        "Return only valid JSON in the requested schema."
    )
    schema = {
        "type": "object",
        "properties": {
            "activities": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "string"}},
            "skills": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "string"}},
            "links": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "string"}},
        },
        "required": ["activities", "skills", "links"],
    }
    return prompt, schema, MAX_OUTPUT_TOKENS["activity-descriptor"]


# ---------------------------------------------------------------------------
# Writing tools
# ---------------------------------------------------------------------------


def _writing_draft_request(payload: dict) -> tuple[str, dict, int]:
    kind = _clean_text(payload.get("kind"), "Draft type", 60)
    if kind not in WRITING_KINDS:
        raise AIValidationError("That writing draft type is not supported.")
    topic = _clean_text(payload.get("topic", ""), "Topic", 300, required=False)
    facts = _clean_text(payload.get("facts", ""), "Teacher notes", 4000, required=False)
    audience = _clean_text(payload.get("audience", ""), "Audience", 200, required=False)

    if kind == "teacher-bio" and not facts:
        raise AIValidationError("Add a few teacher-supplied facts before drafting a bio.")

    guidance = {
        "newsletter": "Write a friendly classroom newsletter with a short greeting, a few updates, and a closing.",
        "conference-guide": (
            "Write a generic family conference guide template with sections for strengths, goals, questions, "
            "and next steps. Use generic prompts or clearly fictional examples only. Never include a real "
            "student name or identifiable observation."
        ),
        "teacher-bio": "Write a warm teacher bio using only the teacher-supplied facts provided.",
        "welcome-note": "Write a welcoming note for families at the start of the year.",
        "classroom-jobs": "Write a simple classroom jobs plan suitable for four-year-olds, with a short list of jobs and how to rotate them.",
        "routines": "Write clear, simple classroom routines for arrival, cleanup, transitions, and dismissal.",
        "co-teacher-notes": "Write a professional co-teacher note template for planning and handoff communication.",
        "snack-list": "Write a practical snack list with classroom-friendly options and a short allergy-reminder note.",
        "supply-list": "Write a classroom supply list organized by category.",
        "read-aloud-questions": "Write read-aloud questions for a picture book, including before, during, and after prompts.",
    }[kind]

    prompt = (
        "You are an experienced Pre-K teacher assistant. Write plain text that a teacher can edit and reuse.\n"
        f"Draft type: {WRITING_KINDS[kind]}\n"
        f"Topic or purpose: {topic or '(not provided)'}\n"
        f"Audience: {audience or 'Families and classroom staff'}\n"
        f"Teacher-supplied facts and notes:\n{facts or '(none provided)'}\n\n"
        f"{guidance}\n\n"
        "Rules: Use only the teacher-supplied facts for any personal details. Do not invent credentials, "
        "awards, years of experience, or family details. Do not include real student names, records, photos, "
        "or identifiable observations. For conference guides, use generic templates or clearly fictional "
        "examples. Keep the language concise, kind, and practical. Return a short title and a plain-text body. "
        "Do not return HTML."
    )
    schema = {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "body": {"type": "string"},
        },
        "required": ["title", "body"],
    }
    return prompt, schema, MAX_OUTPUT_TOKENS["writing-draft"]


# ---------------------------------------------------------------------------
# Saved-week tools
# ---------------------------------------------------------------------------


def _materials_request(payload: dict) -> tuple[str, dict, int]:
    plans = _normalize_plans(payload.get("plans"))
    prompt = (
        "You are helping a Pre-K teacher prepare materials for saved weekly plans.\n\n"
        f"Selected plans:\n{_plans_prompt_text(plans)}\n\n"
        "Create a practical materials list grouped by day or center. Only list materials that are mentioned "
        "in the plans or plainly implied by an activity. Do not invent brands or quantities that are not "
        "supported. Label the result as a materials list based on the selected saved plans. "
        "Return a short title and a plain-text body. Do not return HTML."
    )
    return prompt, _text_result_schema(), MAX_OUTPUT_TOKENS["materials-list"]


def _coverage_request(payload: dict) -> tuple[str, dict, int]:
    plans = _normalize_plans(payload.get("plans"))
    stats = _coverage_stats(plans)
    prompt = (
        "You are helping a Pre-K teacher compare planned coverage across saved weeks. "
        "This is coverage of what was planned, not a claim about student performance.\n\n"
        f"Selected plans:\n{_plans_prompt_text(plans)}\n\n"
        f"Deterministic coverage counts (use these exact counts):\n{stats}\n\n"
        "Write a short comparison of themes, filled activity areas, centers, and any obvious gaps. "
        "Call the result \"Planned coverage\" and make clear it is based on the saved plans. "
        "Do not claim that children mastered anything. Return a short title and a plain-text body."
    )
    return prompt, _text_result_schema(), MAX_OUTPUT_TOKENS["coverage-compare"]


def _summary_request(payload: dict) -> tuple[str, dict, int]:
    plans = _normalize_plans(payload.get("plans"))
    prompt = (
        "You are helping a Pre-K teacher summarize a period of saved weekly plans. "
        "This is a summary of planned coverage, not a report on student performance.\n\n"
        f"Selected plans:\n{_plans_prompt_text(plans)}\n\n"
        "Summarize the themes, books, activities, and centers that were planned. Use the heading "
        "\"Planned coverage\" and state that the summary is based on saved plans. Do not claim that children "
        "mastered a skill or that a child met a goal. Do not include real student names. "
        "Return a short title and a plain-text body."
    )
    return prompt, _text_result_schema(), MAX_OUTPUT_TOKENS["period-summary"]


# ---------------------------------------------------------------------------
# Curriculum matching
# ---------------------------------------------------------------------------


def _curriculum_match_request(payload: dict) -> tuple[str, dict, int]:
    excerpts = _normalize_excerpts(payload.get("excerpts"))
    plan_context = _clean_text(payload.get("planContext", ""), "Plan context", 4000, required=False)

    excerpt_text = []
    for index, excerpt in enumerate(excerpts, start=1):
        excerpt_text.append(
            f"[{index}] Document: {excerpt['documentName']} | Location: {excerpt['locator']}\n"
            f"{excerpt['text']}"
        )
    prompt = (
        "You are matching Pre-K curriculum benchmarks to evidence in teacher-approved source text. "
        "Use only the excerpts below. Never invent a benchmark code, document name, or location.\n\n"
        f"Selected plan context:\n{plan_context or '(none provided)'}\n\n"
        "Selected curriculum excerpts:\n"
        + "\n\n".join(excerpt_text)
        + "\n\n"
        "For each match, return the exact benchmark code as it appears in the excerpt, a short supporting "
        "excerpt copied from the source, the document name, the location, and a brief explanation. "
        "If a code is not present in the excerpts, do not return it as a match. If no benchmark code applies, "
        "return a general Pre-K skill suggestion instead and label it as general. General suggestions must not "
        "use a school benchmark code.\n\n"
        "Return only valid JSON in the requested schema."
    )
    schema = {
        "type": "object",
        "properties": {
            "matches": {
                "type": "array",
                "maxItems": 12,
                "items": {
                    "type": "object",
                    "properties": {
                        "code": {"type": "string"},
                        "excerpt": {"type": "string"},
                        "documentName": {"type": "string"},
                        "locator": {"type": "string"},
                        "explanation": {"type": "string"},
                    },
                    "required": ["code", "excerpt", "documentName", "locator"],
                },
            },
            "generalSuggestions": {
                "type": "array",
                "maxItems": 8,
                "items": {
                    "type": "object",
                    "properties": {
                        "skill": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "required": ["skill"],
                },
            },
        },
        "required": ["matches"],
    }
    return prompt, schema, MAX_OUTPUT_TOKENS["curriculum-match"]


def _normalize_excerpts(raw: object) -> list[dict]:
    if not isinstance(raw, list) or not raw:
        raise AIValidationError("Select at least one curriculum excerpt.")
    if len(raw) > 12:
        raise AIValidationError("Select no more than 12 curriculum excerpts at a time.")
    excerpts = []
    total = 0
    for item in raw:
        if not isinstance(item, dict):
            continue
        document_name = _clean_text(item.get("documentName"), "Document name", 240)
        locator = _clean_text(item.get("locator"), "Document location", 240)
        text = _clean_text(item.get("text"), "Excerpt", 4000)
        total += len(text)
        if total > 20_000:
            raise AIValidationError("The selected curriculum excerpts are too long.")
        excerpts.append({"documentName": document_name, "locator": locator, "text": text})
    if not excerpts:
        raise AIValidationError("Select at least one curriculum excerpt.")
    return excerpts


# ---------------------------------------------------------------------------
# Output validation
# ---------------------------------------------------------------------------


def _validate_response(action: str, data: dict, payload: dict) -> dict:
    if not isinstance(data, dict):
        raise AIValidationError("The AI response was not readable.")
    if action in {"planner-week", "adapt-week"}:
        return _validate_planner_week(data)
    if action == "planner-field":
        return _validate_planner_field(data, payload)
    if action == "activity-descriptor":
        return _validate_activity_descriptor(data, payload)
    if action in {"writing-draft", "materials-list", "coverage-compare", "period-summary"}:
        return _validate_text_result(data)
    if action == "curriculum-match":
        return _validate_curriculum_matches(data, payload)
    raise AIValidationError("That AI Assistant action is not supported.")


def _validate_planner_week(data: dict) -> dict:
    activities = data.get("activities")
    if not isinstance(activities, dict):
        raise AIValidationError("The AI response did not include planner activities.")
    unknown = sorted(set(activities) - set(PLANNER_FIELD_KEYS))
    if unknown:
        raise AIValidationError("The AI response included an unknown planner field.")
    missing = [key for key in PLANNER_FIELD_KEYS if key not in activities]
    if missing:
        raise AIValidationError("The AI response was missing required planner fields.")

    clean_activities = {}
    for key in PLANNER_FIELD_KEYS:
        item = activities.get(key)
        if not isinstance(item, dict):
            raise AIValidationError("The AI response included an invalid planner activity.")
        text = _clean_text(item.get("text"), PLANNER_FIELD_LABELS[key], 500)
        assessment = _safe_str(item.get("assessment")).strip()
        if assessment and assessment not in ASSESSMENT_OPTIONS:
            raise AIValidationError("The AI response included an invalid assessment choice.")
        clean_activities[key] = {"text": text, "assessment": assessment}

    books = []
    raw_books = data.get("books")
    if raw_books is not None:
        if not isinstance(raw_books, list):
            raise AIValidationError("The AI response included an invalid book list.")
        for item in raw_books[:5]:
            if not isinstance(item, dict):
                continue
            title = _clean_text(item.get("title"), "Book title", 200)
            author = _clean_text(item.get("author", ""), "Book author", 160, required=False)
            books.append({"title": title, "author": author})

    notes = _clean_text(data.get("notes", ""), "Notes", 1200, required=False)
    return {"activities": clean_activities, "books": books, "notes": notes}


def _validate_planner_field(data: dict, payload: dict) -> dict:
    requested = _clean_text(payload.get("fieldKey"), "Field", 80)
    field_key = _clean_text(data.get("fieldKey"), "Field", 80)
    if field_key != requested:
        raise AIValidationError("The AI response did not match the requested field.")
    text = _clean_text(data.get("text"), "Activity", 500)
    assessment = _safe_str(data.get("assessment")).strip()
    if assessment and assessment not in ASSESSMENT_OPTIONS:
        raise AIValidationError("The AI response included an invalid assessment choice.")
    return {"fieldKey": field_key, "text": text, "assessment": assessment}


def _validate_activity_descriptor(data: dict, payload: dict) -> dict:
    notes = _safe_str(payload.get("notes", "")).lower()
    result = {}
    for key in ("activities", "skills", "links"):
        raw = data.get(key)
        if not isinstance(raw, list) or not raw:
            raise AIValidationError(f"The AI response did not include {key}.")
        if len(raw) > 8:
            raise AIValidationError(f"The AI response included too many {key}.")
        items = []
        for item in raw:
            text = _clean_text(item, key.capitalize(), 400)
            items.append(text)
        result[key] = items

    combined_skills = " ".join(result["skills"]).lower()
    if "mastered" in combined_skills and not re.search(r"\bmaster", notes):
        raise AIValidationError(
            "The AI response claimed mastery without teacher notes. Please try again."
        )
    return result


def _validate_text_result(data: dict) -> dict:
    title = _clean_text(data.get("title"), "Title", 200)
    body = _clean_text(data.get("body"), "Draft", 8000)
    return {"title": title, "body": body}


def _validate_curriculum_matches(data: dict, payload: dict) -> dict:
    excerpts = _normalize_excerpts(payload.get("excerpts"))
    sources = [
        {
            "documentName": item["documentName"],
            "locator": item["locator"],
            "text": item["text"],
            "norm": _normalize_match_text(item["text"]),
        }
        for item in excerpts
    ]

    raw_matches = data.get("matches")
    if not isinstance(raw_matches, list):
        raise AIValidationError("The AI response did not include curriculum matches.")

    matches = []
    unmatched = []
    for item in raw_matches[:12]:
        if not isinstance(item, dict):
            continue
        code = _clean_text(item.get("code"), "Benchmark code", 80)
        excerpt = _clean_text(item.get("excerpt"), "Supporting excerpt", 1000)
        document_name = _clean_text(
            item.get("documentName") or item.get("document"), "Document name", 240
        )
        locator = _clean_text(item.get("locator"), "Document location", 240)
        explanation = _clean_text(item.get("explanation", ""), "Explanation", 500, required=False)

        source = _find_source(sources, document_name, locator)
        if not source:
            unmatched.append(
                {
                    "code": code,
                    "reason": "The document and location were not found in the selected excerpts.",
                }
            )
            continue
        if code not in source["text"]:
            unmatched.append(
                {
                    "code": code,
                    "reason": "That benchmark code was not found in the selected source text.",
                }
            )
            continue
        if not excerpt or _normalize_match_text(excerpt) not in source["norm"]:
            unmatched.append(
                {
                    "code": code,
                    "reason": "The supporting excerpt was not found in the selected source text.",
                }
            )
            continue
        matches.append(
            {
                "code": code,
                "excerpt": excerpt,
                "documentName": source["documentName"],
                "locator": source["locator"],
                "explanation": explanation,
                "verified": True,
            }
        )

    general = []
    raw_general = data.get("generalSuggestions")
    if isinstance(raw_general, list):
        for item in raw_general[:8]:
            if not isinstance(item, dict):
                continue
            skill = _clean_text(item.get("skill"), "General skill", 300)
            reason = _clean_text(item.get("reason", ""), "General reason", 500, required=False)
            general.append({"skill": skill, "reason": reason, "general": True})

    return {"matches": matches, "unmatched": unmatched, "generalSuggestions": general}


def _find_source(sources: list[dict], document_name: str, locator: str) -> dict | None:
    doc = _normalize_match_text(document_name)
    loc = _normalize_match_text(locator)
    for source in sources:
        if _normalize_match_text(source["documentName"]) == doc and _normalize_match_text(source["locator"]) == loc:
            return source
    for source in sources:
        if _normalize_match_text(source["locator"]) == loc:
            return source
    return None


def _text_result_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "body": {"type": "string"},
        },
        "required": ["title", "body"],
    }


# ---------------------------------------------------------------------------
# Plan normalization and deterministic checks
# ---------------------------------------------------------------------------


def _normalize_plan(raw: object) -> dict:
    if not isinstance(raw, dict):
        raise AIValidationError("The selected saved plan could not be read.")
    activities = raw.get("activities") if isinstance(raw.get("activities"), dict) else {}
    clean_activities = {}
    for key in PLANNER_FIELD_KEYS:
        item = activities.get(key)
        if item is None and "." in key:
            section, item_key = key.split(".", 1)
            section_items = activities.get(section)
            if isinstance(section_items, dict):
                item = section_items.get(item_key)
        if isinstance(item, dict):
            text = _clip(_safe_str(item.get("text")).strip(), 600)
            assessment = _safe_str(item.get("assessment")).strip()
            if assessment not in ASSESSMENT_OPTIONS:
                assessment = ""
            if text:
                clean_activities[key] = {"text": text, "assessment": assessment}
    return {
        "year": _safe_int(raw.get("year")),
        "month": _safe_int(raw.get("month")),
        "weekNumber": _safe_int(raw.get("weekNumber")),
        "monthLabel": _clip(_safe_str(raw.get("monthLabel")).strip(), 40),
        "theme": _clip(_safe_str(raw.get("theme")).strip(), 240),
        "books": _clip(_safe_str(raw.get("books")).strip(), 1200),
        "weekStart": _clip(_safe_str(raw.get("weekStart")).strip(), 40),
        "weekEnd": _clip(_safe_str(raw.get("weekEnd")).strip(), 40),
        "outdoorLearning": _clip(_safe_str(raw.get("outdoorLearning")).strip(), 600),
        "activities": clean_activities,
    }


def _normalize_plans(raw: object) -> list[dict]:
    if not isinstance(raw, list) or not raw:
        raise AIValidationError("Select at least one saved week.")
    if len(raw) > 8:
        raise AIValidationError("Select no more than eight saved weeks at a time.")
    plans = [_normalize_plan(item) for item in raw]
    if not plans:
        raise AIValidationError("Select at least one saved week.")
    return plans


def _plan_label(plan: dict) -> str:
    month = plan.get("monthLabel") or str(plan.get("month") or "")
    return f"{plan.get('year') or ''} {month} Week {plan.get('weekNumber') or ''}".strip()


def _plan_prompt_text(plan: dict) -> str:
    lines = [
        f"Plan: {_plan_label(plan)}",
        f"Theme: {plan['theme'] or '(none)'}",
        f"Books: {plan['books'] or '(none)'}",
    ]
    for key, label in PLANNER_FIELD_DEFS:
        if key == "outdoor_learning":
            if plan["outdoorLearning"]:
                lines.append(f"- {label}: {plan['outdoorLearning']}")
            continue
        item = plan["activities"].get(key)
        if item and item["text"]:
            lines.append(f"- {label}: {item['text']}")
    return "\n".join(lines)


def _plans_prompt_text(plans: list[dict]) -> str:
    text = "\n\n".join(_plan_prompt_text(plan) for plan in plans)
    return _clip(text, 24_000)


def _day_plan_text(plan: dict, day: str) -> str:
    lines = []
    for key, label in PLANNER_FIELD_DEFS:
        if key.endswith("." + day) or key == "outdoor_learning" or key.startswith("centers."):
            if key == "outdoor_learning":
                if plan["outdoorLearning"]:
                    lines.append(f"- {label}: {plan['outdoorLearning']}")
                continue
            item = plan["activities"].get(key)
            if item and item["text"]:
                lines.append(f"- {label}: {item['text']}")
    return "\n".join(lines) or "(No activities were saved for this day.)"


def _coverage_stats(plans: list[dict]) -> str:
    lines = []
    for plan in plans:
        filled = 0
        for key in PLANNER_FIELD_KEYS:
            if key == "outdoor_learning":
                if plan["outdoorLearning"]:
                    filled += 1
            elif plan["activities"].get(key, {}).get("text"):
                filled += 1
        empty = [
            PLANNER_FIELD_LABELS[key]
            for key in PLANNER_FIELD_KEYS
            if not (
                plan["outdoorLearning"]
                if key == "outdoor_learning"
                else plan["activities"].get(key, {}).get("text")
            )
        ]
        lines.append(
            f"{_plan_label(plan)}: {filled} of {len(PLANNER_FIELD_KEYS)} activity fields filled. "
            f"Empty: {', '.join(empty) if empty else 'none'}."
        )
    return "\n".join(lines)


def _activity_key(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", text.lower()).strip()


def _handle_repeat_check(payload: dict) -> dict:
    plans = _normalize_plans(payload.get("plans"))
    activity_locations: dict[str, dict] = {}
    book_locations: dict[str, dict] = {}

    for plan in plans:
        label = _plan_label(plan)
        for key, field_label in PLANNER_FIELD_DEFS:
            text = plan["outdoorLearning"] if key == "outdoor_learning" else plan["activities"].get(key, {}).get("text", "")
            text = _safe_str(text).strip()
            if not text:
                continue
            normalized = _activity_key(text)
            if not normalized:
                continue
            entry = activity_locations.setdefault(normalized, {"text": text, "locations": []})
            entry["locations"].append(f"{label} — {field_label}")

        raw_books = plan["books"]
        for line in re.split(r"[\n;]+", raw_books):
            title = line.strip()
            if not title:
                continue
            normalized = _activity_key(title)
            if not normalized:
                continue
            entry = book_locations.setdefault(normalized, {"title": title, "locations": []})
            entry["locations"].append(label)

    repeated_activities = [
        {"text": item["text"], "occurrences": item["locations"]}
        for item in activity_locations.values()
        if len(item["locations"]) > 1
    ]
    repeated_books = [
        {"title": item["title"], "occurrences": item["locations"]}
        for item in book_locations.values()
        if len(item["locations"]) > 1
    ]
    notes = (
        "Exact repeated activity text or book titles were found."
        if repeated_activities or repeated_books
        else "No exact repeated activity text or book titles were found in the selected plans."
    )
    return {
        "repeatedActivities": repeated_activities[:40],
        "repeatedBooks": repeated_books[:40],
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# Gemini call
# ---------------------------------------------------------------------------


def _gemini_model() -> str:
    return (
        os.environ.get("AI_ASSISTANT_MODEL", "").strip()
        or os.environ.get("GEMINI_MODEL", "").strip()
        or DEFAULT_MODEL
    )


def call_gemini(prompt: str, schema: dict, max_tokens: int, action: str = "") -> dict:
    """Call Gemini once with a bounded timeout.  Errors stay generic."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise AIProviderError("The AI Assistant is not configured yet.")

    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.35,
            "maxOutputTokens": max_tokens,
            "responseMimeType": "application/json",
            "responseSchema": schema,
        },
    }
    request = Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{_gemini_model()}:generateContent?key={api_key}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=PROVIDER_TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise AIProviderError(
                "The Gemini API key was rejected. Check GEMINI_API_KEY in the server environment, then redeploy."
            ) from None
        if exc.code == 429:
            raise AIProviderError(
                "The AI service is temporarily at its usage limit. Please wait a moment and try again."
            ) from None
        if exc.code >= 500:
            raise AIProviderError("The AI service is temporarily unavailable. Please try again shortly.") from None
        raise AIProviderError(
            "The AI service could not complete the request. Check the server's Gemini configuration and try again."
        ) from None
    except (URLError, TimeoutError, OSError):
        raise AIProviderError("The AI service took too long to respond. Please try again.") from None
    except (ValueError, json.JSONDecodeError):
        raise AIProviderError("The AI service returned an unreadable response. Please try again.") from None

    text = _extract_response_text(payload)
    if not text:
        raise AIProviderError("The AI service returned an empty response. Please try again.")
    return _parse_json_object(text)


def _extract_response_text(payload: dict) -> str:
    parts = []
    for candidate in payload.get("candidates", []):
        content = candidate.get("content", {})
        for part in content.get("parts", []):
            if "text" in part:
                parts.append(_safe_str(part["text"]))
    return "\n".join(parts).strip()


def _parse_json_object(text: str) -> dict:
    cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.IGNORECASE | re.MULTILINE).strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if not match:
            raise AIProviderError("The AI service returned an unreadable response. Please try again.") from None
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            raise AIProviderError("The AI service returned an unreadable response. Please try again.") from None
    if not isinstance(data, dict):
        raise AIProviderError("The AI service returned an unreadable response. Please try again.")
    return data


# ---------------------------------------------------------------------------
# Curriculum extraction
# ---------------------------------------------------------------------------


def extract_document(filename: object, content: bytes, mime_type: str = "") -> dict:
    name = os.path.basename(_safe_str(filename).strip()) or "curriculum"
    if not content:
        raise AIValidationError("The selected file was empty.")
    if len(content) > MAX_CURRICULUM_BYTES:
        raise AIValidationError("The file is too large for the hosted upload limit. Use a file under 4 MB.")
    extension = os.path.splitext(name)[1].lower()
    if extension == ".pdf":
        blocks = _extract_pdf(content)
        kind = "pdf"
    elif extension == ".docx":
        blocks = _extract_docx(content)
        kind = "docx"
    else:
        raise AIValidationError("Only text-based PDF and DOCX files are supported.")
    if not blocks:
        raise AIValidationError("No extractable text was found in this file.")

    truncated = False
    if len(blocks) > MAX_CURRICULUM_BLOCKS:
        blocks = blocks[:MAX_CURRICULUM_BLOCKS]
        truncated = True
    total = 0
    kept = []
    for block in blocks:
        if total + len(block["text"]) > MAX_CURRICULUM_TOTAL_CHARS:
            truncated = True
            break
        kept.append(block)
        total += len(block["text"])
    if not kept:
        raise AIValidationError("No extractable text was found in this file.")
    return {"name": name, "kind": kind, "blocks": kept, "truncated": truncated}


def _extract_pdf(content: bytes) -> list[dict]:
    try:
        from pypdf import PdfReader
    except ImportError:
        raise AIValidationError("PDF text extraction is not available on this server.") from None
    try:
        reader = PdfReader(io.BytesIO(content))
    except Exception:
        raise AIValidationError("This PDF could not be opened. Try another text-based PDF.") from None

    blocks = []
    for index, page in enumerate(reader.pages, start=1):
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        clean = _normalize_extracted_text(text)
        if clean:
            blocks.append({"locator": f"PDF page {index}", "text": clean})
    if not blocks:
        raise AIValidationError(
            "This PDF has no extractable text. It may be a scanned image. "
            "Try a text-based PDF or paste the relevant excerpt instead."
        )
    return blocks


def _extract_docx(content: bytes) -> list[dict]:
    try:
        from docx import Document
    except ImportError:
        raise AIValidationError("DOCX text extraction is not available on this server.") from None
    try:
        document = Document(io.BytesIO(content))
    except Exception:
        raise AIValidationError("This DOCX could not be opened. Try another Word document.") from None

    blocks = []
    heading = ""
    paragraph_number = 0
    for paragraph in document.paragraphs:
        text = _normalize_extracted_text(paragraph.text)
        if not text:
            continue
        paragraph_number += 1
        style = _safe_str(getattr(getattr(paragraph, "style", None), "name", "")).strip().lower()
        if style.startswith("heading") or style in {"title", "subtitle"}:
            heading = text
            blocks.append({"locator": f"Heading: {_clip(text, 120)}", "text": text})
        else:
            locator = (
                f"Heading: {_clip(heading, 80)} / Paragraph {paragraph_number}"
                if heading
                else f"Paragraph {paragraph_number}"
            )
            blocks.append({"locator": locator, "text": text})

    for table_index, table in enumerate(document.tables, start=1):
        for row_index, row in enumerate(table.rows, start=1):
            cells = [_normalize_extracted_text(cell.text) for cell in row.cells]
            cells = [cell for cell in cells if cell]
            if cells:
                blocks.append(
                    {
                        "locator": f"Table {table_index} / Row {row_index}",
                        "text": " | ".join(cells),
                    }
                )
    if not blocks:
        raise AIValidationError("No extractable text was found in this DOCX file.")
    return blocks


def _normalize_extracted_text(value: object) -> str:
    text = _safe_str(value).replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    text = "\n".join(line for line in lines if line)
    return re.sub(r"\n{3,}", "\n\n", text).strip()
