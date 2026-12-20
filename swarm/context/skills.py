"""Skill discovery and search, across both project and global system-PC skill folders.

Search order (highest priority first — project skills win on duplicate names):
  1. Project skills:   <project>/.agent/skills and <project>/.skills
  2. Global PC skills: ~/.swax/skills, ~/.agent/skills, ~/.skills, and ~/.agents/skills

Because global skills live in the user's PC home directory, running `swax` from ANY
folder on the machine automatically has access to all installed global skills.
"""

import math
import os
import re
import threading
import warnings
from pathlib import Path

import yaml

from swarm import paths as _paths
from swarm import workspace

HOME_SKILLS = Path.home() / ".agents" / "skills"


def _include_home():
    # Set INCLUDE_HOME_SKILLS=0 in .env to load only the project's skills (much smaller prompt)
    return os.environ.get("INCLUDE_HOME_SKILLS", "1") != "0"


def parse_frontmatter(text):
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            data = yaml.safe_load("\n".join(lines[1:index]))
            return data if isinstance(data, dict) else None
    return None


def _scan(skill_dir):
    """{name: (frontmatter, SKILL.md path)} for one folder of skills."""
    found = {}
    if not skill_dir.is_dir():
        return found
    for skill_file in sorted(skill_dir.glob("*/SKILL.md")):
        try:
            data = parse_frontmatter(skill_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            warnings.warn(f"Skipping {skill_file}: {exc}", RuntimeWarning, stacklevel=2)
            continue
        if data is None:
            warnings.warn(f"Skipping {skill_file}: missing or invalid frontmatter", RuntimeWarning, stacklevel=2)
            continue
        found[skill_file.parent.name] = (data, skill_file)
    return found


def _scan_dirs(dirs):
    """Scan an ordered list of skill folders; earlier folders win on duplicate skill names."""
    merged = {}
    for folder in dirs:
        for name, entry in _scan(Path(folder)).items():
            if name not in merged:
                merged[name] = entry
    return merged


class Catalog:
    """The skills one project sees: its own (.agent/skills, .skills) first, then global PC skills."""

    def __init__(self, project_dirs, home):
        self.skills, self.paths, self.sources = {}, {}, {}
        if isinstance(project_dirs, (str, Path)):
            project_dirs = [project_dirs]
        for source, entries in (("project", _scan_dirs(project_dirs)), ("home", home)):
            for name, (data, path) in entries.items():
                if name not in self.skills:        # the project's own skill wins
                    self.skills[name], self.paths[name], self.sources[name] = data, path, source
        self.project = [n for n, src in self.sources.items() if src == "project"]
        self.index = {}                            # name -> (name words, description words), on first search


_lock = threading.Lock()
_home = None
_home_key = None
_catalogs = {}


def reset_cache() -> None:
    """Clear cached skill catalogs (used after installing skills or changing SWAX_HOME in tests)."""
    global _home, _home_key
    with _lock:
        _home = None
        _home_key = None
        _catalogs.clear()


def catalog(root=None):
    """The skills of the project at `root` (default: the current session's root). Cached per root."""
    global _home, _home_key
    root = Path(root or workspace.current().root).resolve()
    inc_home = _include_home()
    global_dirs = tuple(_paths.global_skill_dirs()) if inc_home else ()
    key = (inc_home, global_dirs)
    with _lock:
        if _home is None or _home_key != key:
            _home = _scan_dirs(global_dirs) if inc_home else {}
            _home_key = key
            _catalogs.clear()
        if root not in _catalogs:
            _catalogs[root] = Catalog(_paths.project_skill_dirs(root), _home)
        return _catalogs[root]


def skills_prompt():
    """Skills listed in the system prompt.

    Only project skills are listed in full. The others (often 1,000+) would cost
    ~70k tokens per request, so the model finds them with search_skills instead.
    """
    cat = catalog()
    lines = [f"- {name}: {cat.skills[name].get('description', '')}" for name in cat.project]
    others = len(cat.skills) - len(cat.project)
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


def _index(cat):
    if not cat.index:
        for name, data in cat.skills.items():
            cat.index[name] = (_words(name.replace("-", " ")), _words(data.get("description", "")))
    return cat.index


def _prefix(q, words):
    return len(q) >= 4 and any(len(w) >= 4 and (w.startswith(q) or q.startswith(w)) for w in words)


def _score(cat, query_words, name, idf):
    """Rare words count more; a skill matching more of the query ranks higher."""
    name_words, desc_words = _index(cat)[name]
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
    if cat.sources.get(name) == "project":
        total *= 1.2  # prefer this project's own skills
    return total


def _idf(cat, query_words):
    index = _index(cat)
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
    cat = catalog()
    idf = _idf(cat, query_words)
    ranked = sorted(
        ((_score(cat, query_words, n, idf), n) for n in cat.skills),
        key=lambda pair: (-pair[0], pair[1]),
    )
    hits = [(s, n) for s, n in ranked if s > 0][: max(1, min(int(limit), 25))]
    if not hits:
        return f"No skills match '{query}'. Try other or fewer keywords."
    out = [f"{len(hits)} skills match '{query}' (best first). Call read_skill with a name to load it."]
    for _, name in hits:
        desc = " ".join(str(cat.skills[name].get("description", "")).split())
        out.append(f"- {name} [{cat.sources[name]}]: {desc[:220]}")
    return "\n".join(out)



def read_skill(name: str) -> str:
    """Open a skill and return its full instructions."""
    paths = catalog().paths
    if name not in paths:
        raise KeyError(f"Unknown skill: {name}")
    skill_file = paths[name]
    try:
        return skill_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise OSError(f"Cannot read skill {name} at {skill_file}: {exc}") from exc



if __name__ == "__main__":
    import sys
    print(search_skills(" ".join(sys.argv[1:])) if len(sys.argv) > 1 else skills_prompt())