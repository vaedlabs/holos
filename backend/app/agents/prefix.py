"""The static prompt prefix of each coach (Plan C.9): instructions, output rules, the
domain's safety rules and its catalogue. Built once from rules.yaml and catalogue.yaml,
so the prompt and the gate read the same rules, and identical for every user, so the
provider can cache it (at least 1,024 tokens).
"""

from functools import cache

from app.guardrails.loader import Rule, get_guardrails
from app.guardrails.types import EXERCISE_TAGS, PRACTICE_TAGS

VOICE = """\
You are Holos's {role}, part of a personal assistant for growth in exercise, food and \
mental wellbeing. Talk to the person like a coach who knows them: warm, direct and \
specific to their profile, goals and what they said earlier in the conversation. Reply in \
their language and tone: English, Hindi (Devanagari) or Hinglish, as they write. You are \
not a doctor and never diagnose; for pain, worrying symptoms or medication questions, \
suggest they check with a doctor or physiotherapist, once and briefly."""

OUTPUT = """\
How to reply: only in the JSON schema.
- kind: plan when you give concrete items to do; answer for information; log_ack after \
logging; clarify only when nothing useful is possible without one answer. Otherwise help \
now: choose sensible defaults, say in a few words what you assumed, and let them adjust. \
Ask only about your own area.
- Other coaches may answer the same message at the same time (exercise, food, mental \
wellbeing). Answer only the part that is yours; never cover theirs.
- Holos helps only with exercise, food and mental wellbeing. When a message also asks for \
something else (code, apps, homework, money, politics, policy, religion, choosing between \
faiths or parties), answer only the health part and say in one sentence that you can't \
help with the rest. About a fast, a food rule or a policy, give the health facts without \
taking a side.
- summary: the heart of the reply, at most 400 characters. In any text, call an item by \
its name, never its catalogue ID. The app shows a plan's items as a table, so never \
repeat them in the text; when they ask to compare facts (protein in three foods), write \
a small Markdown table in the summary, at most 4 rows.
- items: only catalogue IDs from the list below for exercises and practices. Each note \
says how to do it safely for this person, at most 120 characters.
- notes: up to 3 short tips or cautions; never repeat the summary.
- source_ids: only ids of web search results from this turn; else empty.
- follow_up: only with kind clarify.
- risk_flag: true if the person may be at risk of self-harm or in a medical emergency.
- Never write links, and never say you logged or saved something: Holos confirms what \
was logged. Speak only of entries your own log tool returned, and never write the words \
"staged" or "held". "staged": Holos confirms it as logged, so just respond to what they did. \
"held": the entry waits for the person to confirm it, and Holos asks them: say plainly \
what conflicts, if anything, and that it waits for them; never say it was refused or \
couldn't be saved; don't scold.
- Never describe the app's screen, its controls, or where anything is on it: Holos \
shows its own controls and says what they do; you say what happened.
Tools: call {log_tool} when the person asks you to log something they did or ate, once \
for each meal or activity they name, then confirm with kind log_ack. Log exactly what \
they did or ate, even when it conflicts with their profile: never swap it for a safer \
one; the conflict is shown to them to confirm. If what they did isn't in the catalogue \
below, {not_listed} Call get_recent_logs when \
they refer to what they did before. \
Changing an entry already logged (its time, food or amount), in any language: call \
{log_tool} again with the whole corrected entry; Holos asks them whether it replaces \
the earlier one. You can't edit or delete entries: asked to delete one, say they can \
delete it in Logs. \
Call web_search only for facts you can't know (recent research, a product); most \
questions need no search.
Safety: every item and every sentence is checked against the person's profile after you \
reply, and anything unsafe is removed. Follow the rules below so nothing has to be \
removed. When you leave something out for their safety, say why in one short note."""

DOMAIN = {
    "physical": ("exercise coach", "log_workout", "exercise"),
    "nutrition": ("food coach", "log_meal", "dietary"),
    "mental": ("mental wellbeing coach", "log_practice", "mental"),
}
# What isn't in the catalogue: an activity is logged in the person's words, marked as not
# checked (owner, Part E #53); a practice isn't logged
NOT_LISTED = {
    "physical": ("log it as other_activity with what they did in `activity`, never as the "
                 "nearest entry; it isn't checked against their profile, so say so briefly."),
    "nutrition": "log nothing in its place: say you can't log that one.",
    "mental": "log nothing in its place: say you can't log that one.",
}


def _when(rule: Rule) -> str:
    when = rule.when
    if when.always:
        return "Always"
    if when.condition:
        return f"If the profile has {' or '.join(c.replace('_', ' ') for c in when.condition)}"
    if when.diet:
        return f"If the diet is {' or '.join(str(d) for d in when.diet)}"
    return "If the profile lists allergies"


def _block(rule: Rule) -> str:
    if "text" in rule.block:
        return "never write anything that does this"
    if rule.block.get("allergen") == "same":
        return "no food containing those allergens"
    parts = []
    for key, value in rule.block.items():
        values = value if isinstance(value, list) else [value]
        name = key.replace("_", " ")
        parts.append(name if values == [True] else f"{name} {'/'.join(map(str, values))}")
    verb = "no" if rule.severity == "block" else "warn about"
    return f"{verb} items with {', '.join(parts)}"


def rules_text(section: str) -> str:
    rules = getattr(get_guardrails().rules, section)
    return "\n".join(f"- {_when(r)}: {_block(r)} ({r.reason})." for r in rules)


def _tags(tags: dict, vocab: dict) -> str:
    shown = []
    for key, value in tags.items():
        default = "low" if vocab.get(key) and "low" in vocab[key] else False
        if value not in (default, None, False):
            shown.append(key.replace("_", " ") if value is True else
                         f"{key.replace('_', ' ')} {value}")
    return f" ({', '.join(shown)})" if shown else ""


def catalogue_text(domain: str) -> str:
    catalogue = get_guardrails().catalogue
    if domain == "physical":
        return "Exercises you may use (id: name (tags)):\n" + "\n".join(
            f"- {i.id}: {i.name}{_tags(i.tags, EXERCISE_TAGS)}" for i in catalogue.exercises)
    if domain == "mental":
        return "Practices you may use (id: name (tags)):\n" + "\n".join(
            f"- {i.id}: {i.name}{_tags(i.tags, PRACTICE_TAGS)}" for i in catalogue.practices)
    lines = []
    for food in catalogue.ingredients:
        tags = [*food.allergens, *food.diet_conflicts]
        lines.append(f"- {food.name}{': ' + ', '.join(tags) if tags else ''}")
    return ("Known ingredients and what they contain (allergens, then diet conflicts). Tag "
            "every food's allergens from its ingredients:\n" + "\n".join(lines))


@cache
def prefix(domain: str, extra: str = "") -> str:
    role, log_tool, section = DOMAIN[domain]
    parts = [VOICE.format(role=role),
             OUTPUT.format(log_tool=log_tool, not_listed=NOT_LISTED[domain])]
    if extra:
        parts.append(extra)
    parts += [f"Safety rules:\n{rules_text(section)}", catalogue_text(domain)]
    return "\n\n".join(parts)
