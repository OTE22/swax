"""Writes docs/commands.md from the manuals that /<command> --describe shows, so the page never says something else.

    uv run python scripts/make_command_docs.py            write it
    uv run python scripts/make_command_docs.py --check    only say whether it is up to date (tests/test_command_docs.py does this)
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "docs" / "commands.md"
sys.path.insert(0, str(ROOT))

HEAD = """# Every command of swax

<!-- Written by scripts/make_command_docs.py from swarm/cli/docs.py and vscode/. Change those, then run the script again. -->

New here? [Build an app with swax](getting-started.md) uses most of these commands one after the other, with pictures.

- Type `/` in the terminal or in the chat of VS Code. VS Code also has a **Commands** button with a search.
- `/<command> --describe` shows the same help inside swax, also while it works.
- `[...]` can be left out, `<...>` is yours to fill in, `|` means one of them.
"""


def groups() -> list[tuple[str, list[str]]]:
    """The groups of the Commands panel in VS Code."""
    code = (ROOT / "vscode" / "media" / "lib.js").read_text("utf-8").split("const COMMAND_GROUPS = [", 1)[1].split("].map", 1)[0]
    return [(title, names.split()) for title, names in re.findall(r"\['([^']+)', '[^']+', '([^']+)'\]", code)]


def editor_only() -> dict[str, str]:
    """The commands that only VS Code has."""
    code = (ROOT / "vscode" / "src" / "commands.js").read_text("utf-8").split("const OWN = {", 1)[1].split("};", 1)[0]
    return dict(re.findall(r"'(/[a-z]+)': '([^']+)'", code))


def cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def anchor(name: str) -> str:
    return name.strip("/")


def page() -> str:
    from swarm.cli.app import ALIASES, BUSY, COMMANDS, IDLE
    from swarm.cli.docs import COMMAND_DOCS

    own = {k: v for k, v in editor_only().items() if k not in COMMANDS and ALIASES.get(k) not in COMMANDS}
    listed = groups()
    known = {n for _, names in listed for n in names}
    left = [n for n in COMMANDS if n not in known]
    if left:
        listed.append(("More commands", left))
    out = [HEAD, "## All of them at a glance\n"]
    for title, names in listed:
        out += [f"**{title}**\n", "| Command | What it does |", "|---|---|"]
        for n in names:
            if n in COMMANDS:
                out.append(f"| [`{n}`](#{anchor(n)}) | {cell(COMMANDS[n][1])} |")
            elif n in own:
                out.append(f"| `{n}` | {cell(own[n].split(': /')[0])} *(only in VS Code)* |")
        out.append("")
    for title, names in listed:
        shown = [n for n in names if n in COMMANDS]
        if not shown:
            continue
        out.append(f"## Details: {title}\n")          # not the bare name: /chat and /model would lose their links
        for n in shown:
            doc, when = COMMAND_DOCS[n], COMMANDS[n][2]
            out += [f"### {n}\n", doc["summary"] + "\n", "```text", *re.split(r"\s{2}\|\s{2}", doc["usage"]), "```\n"]
            if doc.get("options"):
                out += ["| Part | Meaning |", "|---|---|", *(f"| `{cell(k)}` | {cell(v)} |" for k, v in doc["options"]), ""]
            if doc.get("examples"):
                out += ["Examples:\n", *(f"- `{k}`: {v}" if "`" not in k else f"- `` {k} ``: {v}" for k, v in doc["examples"]), ""]
            also = sorted(a for a, c in ALIASES.items() if c == n and a.startswith("/"))
            notes = [doc.get("tips", ""), {IDLE: "Works when swax is not busy.", BUSY: "Works while the agent works."}.get(when, ""),
                     f"Also: {', '.join(f'`{a}`' for a in also)}." if also else ""]
            if any(notes):
                out.append("*Good to know:* " + " ".join(filter(None, notes)) + "\n")
    out += ["## Only in VS Code\n", "| Command | What it does |", "|---|---|", *(f"| `{k}` | {cell(v)} |" for k, v in own.items()), ""]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).rstrip() + "\n"


def main() -> int:
    text = page()
    if "--check" in sys.argv:
        same = PAGE.exists() and PAGE.read_text("utf-8") == text
        print("docs/commands.md is up to date" if same else "docs/commands.md is old: run scripts/make_command_docs.py")
        return 0 if same else 1
    PAGE.write_text(text, encoding="utf-8", newline="\n")
    print(f"{PAGE} written, {len(text.splitlines())} lines")
    return 0


if __name__ == "__main__":
    sys.exit(main())
