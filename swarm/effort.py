"""How hard the model thinks before it answers (`swarm/effort.py`).

    choices(model, spec)     what this model lets you choose; nothing for a model without such a choice
    choose(spec, "high")     remembered for this model in ~/.swax/config.json, for the terminal and the editor alike
    settings(model, spec)    what its requests get

The levels are the ones the provider names for the model: OpenRouter's list says them, for the others Pydantic AI's profile
of the model does, put right by that list for OpenAI and Anthropic (checked with their own pages, December 2026: the highest
is `max` for both, there is no "ultra"). A model for which nobody says so has no choice, rather than one that may do nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from swarm import auth, catalog
from swarm.providers import ONLY_RESPONSES, resolve

ORDER = ("off", "on", "minimal", "low", "medium", "high", "xhigh", "max")
LABELS = {"off": "Off", "on": "On", "minimal": "Minimal", "low": "Low", "medium": "Medium", "high": "High", "xhigh": "Extra high", "max": "Maximum"}
NOTES = {"off": "Answers without thinking first. The fastest", "on": "Thinks before it answers",
         "minimal": "Hardly thinks. Fast", "low": "Thinks a little. For simple tasks", "medium": "Between speed and care",
         "high": "Thinks longer. For hard tasks", "xhigh": "Thinks much longer, and costs more",
         "max": "Thinks as long as it can. The slowest, and costs the most"}
OWN = ("", "auto", "automatic", "default", "reset")                  # the user's words for "as the model likes"
GRADED = ("low", "medium", "high")
ALWAYS_THINK = ("claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-6")       # Anthropic answers "disabled" with an error


@dataclass(frozen=True)
class Choices:
    levels: tuple[str, ...] = ()
    default: str = ""                                       # what the model does when not asked; "" if nobody says


def _key(spec: str) -> str:
    return ":".join(resolve(spec))


def _in_order(levels: Any) -> tuple[str, ...]:
    found = {"off" if x == "none" else x for x in levels}
    return tuple(x for x in ORDER if x in found)


def _default(value: str) -> str:
    d = "off" if value == "none" else value
    return d if d in LABELS else ""


def choices(model: Any, spec: str) -> Choices:
    """Builds the model if that has not happened yet, so call it from a thread."""
    if not spec or getattr(model, "loan", None):            # a borrowed one: its owner decides
        return Choices()
    provider, id = _key(spec).split(":", 1)
    if provider == "openrouter":
        base = next((id.removesuffix(v) for v in catalog.VARIANTS if id.endswith(v)), id)
        found = catalog.find(provider, id) or catalog.find(provider, base)
        return Choices(_in_order(found.efforts or ()), _default(found.effort)) if found else Choices()
    built = getattr(model, "wrapped", model)
    levels = _in_order(_from_profile(built, built.profile))
    if levels and (known := _listed(provider, id)):
        off = ("none",) if "off" in levels and built.profile.get("anthropic_disables_thinking_with_between_tools") else ()     # only known here
        return Choices(_in_order((*known.efforts, *off)), _default(known.effort))
    return Choices(levels)


def _listed(provider: str, id: str) -> Any:
    """The same model in OpenRouter's list, if that names its levels: it has new models sooner than the installed Pydantic AI."""
    if provider not in ("openai", "anthropic"):
        return None
    id = re.sub(r"-(?:\d{8}|\d{4}-\d\d-\d\d|latest)$", "", id)
    if provider == "anthropic":
        id = re.sub(r"(\d)-(\d)", r"\1.\2", id)            # claude-opus-5-6
    found = catalog.find("openrouter", f"{provider}/{id}", fetch=False)
    return found if found and found.efforts and "on" not in found.efforts else None


def _from_profile(model: Any, says: Any) -> Any:
    if not says.get("supports_thinking"):
        return ()
    kinds = {c.__name__ for c in type(model).__mro__}
    off = () if says.get("thinking_always_enabled") else ("off",)
    if "AnthropicModel" in kinds:
        if model.model_name.startswith(ALWAYS_THINK):
            off = ()
        elif re.match(r"claude-3-(?!7)", model.model_name):
            return ()                                       # these can't think
        if not says.get("anthropic_supports_effort"):
            return *off, *GRADED                            # as a budget of tokens
        return (*off, *GRADED, *(("xhigh",) if says.get("anthropic_supports_xhigh_effort") else ()),
                *(("max",) if says.get("anthropic_supports_max_effort", True) else ()))
    if "GoogleModel" in kinds:                              # its newer models can only be asked to think as little as possible
        if says.get("google_supports_thinking_level") is False:
            return *off, *GRADED
        least = ("minimal",) if says.get("google_supports_minimal_thinking_level") else ()
        return *least, *(x.lower() for x in says.get("google_thinking_levels") or GRADED)
    if "GroqModel" in kinds:
        return GRADED if says.get("groq_supports_graded_reasoning_effort") else ("off", "on") if says.get("groq_supports_reasoning_disable") else ()
    on_off = (*off, "on") if off else ()
    if "MistralModel" in kinds:
        return says.get("mistral_reasoning_efforts") or on_off
    if "ZaiModel" in kinds:
        if not says.get("zai_supports_reasoning_effort"):
            return on_off
        same = says.get("zai_reasoning_effort_mapping") or {}
        return *off, *(x for x in ORDER[2:] if same.get(x, x) == x)
    if "CerebrasModel" in kinds:
        return on_off or GRADED
    named = says.get("openai_reasoning_efforts")
    if "OpenAIResponsesModel" in kinds:
        most = says.get("openai_responses_supports_max_reasoning_effort")
        more = ("xhigh",) if says.get(ONLY_RESPONSES) else ()       # GPT-5.4 and later
    elif "OpenAIChatModel" in kinds:
        if says.get(ONLY_RESPONSES):
            return ()                                       # with tools it may not think at all there, and swax has tools
        most, more = says.get("openai_chat_supports_max_reasoning_effort"), ()
        if model.system == "deepseek" and most:
            return *off, "low", "high", "max"               # medium is not one of its own
    else:
        return ()
    return [x for x in named if x != "max" or most] if named else (*off, *GRADED, *more, *(("max",) if most else ()))


def chosen(spec: str) -> str:
    saved = auth.load_config().get("effort")
    return str(saved.get(_key(spec)) or "") if spec and isinstance(saved, dict) else ""


def understood(word: str, can: Choices) -> str:
    """The level someone means, "" for the model's own. Raises ValueError with the levels there are."""
    raw = word.strip()
    if raw.startswith("-"):
        raise ValueError(f"This model has no effort {raw!r}. It has: {', '.join(can.levels)}, or default." if can.levels
                         else "This model has no effort to choose.")
    norm = " ".join(raw.lower().replace("-", " ").split())
    if not raw or norm in OWN[1:]:
        return ""
    names = {"none": "off", "x high": "xhigh", "mid": "medium", **{x: x for x in ORDER}, **{label.lower(): x for x, label in LABELS.items()}}
    if (level := names.get(norm)) and level in can.levels:
        return level
    raise ValueError(f"This model has no effort {norm!r}. It has: {', '.join(can.levels)}, or default." if can.levels
                     else "This model has no effort to choose.")


def view(model: Any, spec: str) -> dict[str, Any]:
    """For a menu: every level with its name and a short note, the model's own, and the chosen one."""
    can, now = choices(model, spec), chosen(spec)
    return {"levels": [{"id": x, "name": LABELS[x], "note": NOTES[x]} for x in can.levels], "default": LABELS.get(can.default, ""),
            "now": now if now in can.levels else ""}


def choose(spec: str, level: str) -> None:
    """From the next message on, in every chat with this model."""
    with auth.changing_config() as config:
        saved = config.get("effort") if isinstance(config.get("effort"), dict) else {}
        saved.pop(_key(spec), None)
        if level:
            saved[_key(spec)] = level
        config["effort"] = saved


def highest(model: Any, spec: str) -> str:
    """The highest reasoning effort level this model supports (for single-turn `ultrathink`), or ''."""
    levels = choices(model, spec).levels
    return levels[-1] if levels else ""


def settings(model: Any, spec: str, room: int = 0, override: str = "") -> dict[str, Any]:
    """The model settings for the chosen level; {} if none was chosen, or the model no longer has it. `room`: how many tokens
    an answer may have. Thinking counts too, so the highest levels get twice that if the model is known to allow it."""
    level = (override or "").strip().lower() or chosen(spec)
    if not level or level not in choices(model, spec).levels:
        return {}
    provider, id = resolve(spec)
    most = getattr(catalog.find(provider, id, fetch=False), "max_output", None) if room and level in ("xhigh", "max") else None
    more = {"max_tokens": min(2 * room, most)} if most and most > room else {}
    if provider == "openrouter":                            # Pydantic AI would turn "xhigh" into "high"
        return {**more, "extra_body": {"reasoning": {"effort": "none"} if level == "off" else {"enabled": True} if level == "on" else {"effort": level}}}
    if provider == "cerebras" and level in GRADED:          # Pydantic AI sends it no "thinking" level
        return {**more, "openai_reasoning_effort": level}
    return {**more, "thinking": {"off": False, "on": True}.get(level, level)}
