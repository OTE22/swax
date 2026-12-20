import math
import re
import warnings

import yaml

from pathlib import Path

import os

SKILL_DIRS = [Path.cwd() / ".agent" / "skills"]
# Set INCLUDE_HOME_SKILLS=0 in .env to load only this project's skills (much smaller prompt)
if os.environ.get("INCLUDE_HOME_SKILLS", "1") != "0":
    SKILL_DIRS.append(Path.home() / ".agents" / "skills")


def parse_frontmatter(text):
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            data = yaml.safe_load("\n".join(lines[1:index]))
            return data if isinstance(data, dict) else None
    return None


def find_skills():
    skills = {}
    paths = {}
    sources = {}
    for skill_dir in SKILL_DIRS:
        if not skill_dir.is_dir():
            continue
        for skill_file in skill_dir.glob("*/SKILL.md"):
            try:
                skill_data = parse_frontmatter(skill_file.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
                warnings.warn(f"Skipping {skill_file}: {exc}", RuntimeWarning, stacklevel=2)
                continue
            if skill_data is None:
                warnings.warn(
                    f"Skipping {skill_file}: missing or invalid frontmatter",
                    RuntimeWarning,
                    stacklevel=2,
                )
                continue
            name = skill_file.parent.name
            if name in skills:  # earlier dirs (project .agent/skills) take priority
                continue
            skills[name] = skill_data
            paths[name] = skill_file
            sources[name] = "project" if skill_dir == SKILL_DIRS[0] else "home"
    return skills, paths, sources


SKILLS, SKILL_PATHS, SKILL_SOURCE = find_skills()
PROJECT_SKILLS = [n for n, src in SKILL_SOURCE.items() if src == "project"]


def skills_prompt():
    """Skills listed in the system prompt.

    Only project skills are listed in full. The others (often 1,000+) would cost
    ~70k tokens per request, so the model finds them with search_skills instead.
    """
    lines = [f"- {name}: {SKILLS[name].get('description', '')}" for name in PROJECT_SKILLS]
    others = len(SKILLS) - len(PROJECT_SKILLS)
    if others:
        lines.append(f"(+ {others} more skills not listed here. Call search_skills with a few "
                     "keywords to find one, then read_skill to load it.)")
    return "\n".join(lines) or "(no skills installed)"


# --------------------------------------------------------------- search ---

_STOP = {"a", "an", "the", "and", "or", "for", "to", "of", "in", "on", "with", "how",
         "i", "me", "my", "is", "it", "use", "using", "skill", "skills", "want", "need"}


def _words(text):
    words = set()
    for w in re.findall(r"[a-z0-9]+", str(text).lower()):
        if len(w) > 3 and w.endswith("s"):
            w = w[:-1]  # browsers -> browser
        if len(w) > 1 and w not in _STOP:
            words.add(w)
    return words


_INDEX = {}  # name -> (name words, description words), built on first search


def _index():
    if not _INDEX:
        for name, data in SKILLS.items():
            _INDEX[name] = (_words(name.replace("-", " ")), _words(data.get("description", "")))
    return _INDEX


def _prefix(q, words):
    return len(q) >= 4 and any(len(w) >= 4 and (w.startswith(q) or q.startswith(w)) for w in words)


def _score(query_words, name, idf):
    """Rare words count more; a skill matching more of the query ranks higher."""
    name_words, desc_words = _index()[name]
    total, matched = 0.0, 0
    for q in query_words:
        if q in name_words:
            hit = 5
        elif _prefix(q, name_words):
            hit = 3
        elif q in desc_words:
            hit = 2
        elif _prefix(q, desc_words):
            hit = 1
        else:
            continue
        total += hit * idf[q]
        matched += 1
    if not matched:
        return 0.0
    total *= matched / len(query_words)
    if SKILL_SOURCE.get(name) == "project":
        total *= 1.2  # prefer this project's own skills
    return total


def _idf(query_words):
    index = _index()
    n = len(index) or 1
    out = {}
    for q in query_words:
        df = sum(1 for nw, dw in index.values() if q in nw or q in dw or _prefix(q, nw))
        out[q] = math.log((n + 1) / (df + 1)) + 1
    return out


def search_skills(query: str, limit: int = 10) -> str:
    """Find skills by keywords in their name and description. Returns the best matches."""
    query_words = _words(query)
    if not query_words:
        return "Give a few keywords, e.g. search_skills('pdf extract tables')."
    idf = _idf(query_words)
    ranked = sorted(
        ((_score(query_words, n, idf), n) for n in SKILLS),
        key=lambda pair: (-pair[0], pair[1]),
    )
    hits = [(s, n) for s, n in ranked if s > 0][: max(1, min(int(limit), 25))]
    if not hits:
        return f"No skills match '{query}'. Try other or fewer keywords."
    out = [f"{len(hits)} skills match '{query}' (best first). Call read_skill with a name to load it."]
    for _, name in hits:
        desc = " ".join(str(SKILLS[name].get("description", "")).split())
        out.append(f"- {name} [{SKILL_SOURCE[name]}]: {desc[:220]}")
    return "\n".join(out)



def read_skill(name: str) -> str:
    """Open a skill and return its full instructions."""
    if name not in SKILL_PATHS:
        raise KeyError(f"Unknown skill: {name}")
    skill_file = SKILL_PATHS[name]
    try:
        return skill_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise OSError(f"Cannot read skill {name} at {skill_file}: {exc}") from exc



if __name__ == "__main__":
    import sys
    print(search_skills(" ".join(sys.argv[1:])) if len(sys.argv) > 1 else skills_prompt())