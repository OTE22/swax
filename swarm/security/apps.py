"""Authorized Apps registry: explicit, capability-bound authorization for external apps.

Instead of letting the model guess which app to open or letting it see every open window
on the user's desktop, the user explicitly authorizes apps by role (for example ``mail``,
``spreadsheet``, ``docs``, ``chat``, or any custom role) with per-app policies:

    read   -> "allow" | "ask" | "block"   (looking at / scrolling the window)
    write  -> "allow" | "ask" | "block"   (clicking, typing, pressing keys, opening)
    risky  -> "ask"   | "block"           (sending, deleting, paying, signing in — NEVER silent allow)

Each role binds to one of three cross-platform targets:
    desktop -> OS app identifier (Windows ``olk.exe``, macOS ``com.microsoft.outlook``, Linux ``thunderbird``)
    web     -> Authorized web origin / host (``https://mail.google.com`` or ``*.office.com``)
    mcp     -> Configured MCP server name (takes priority over desktop UI when bound)

Security invariants:
- Stored ONLY in the user's home config dir (``~/.swax/apps.json``), never in a project folder.
- Atomic writes with owner-only permissions (0o600 on POSIX).
- Hard-blocked programs from ``computer_apps.OFF_LIMITS`` / ``OFF_LIMITS_NAMES`` (terminals,
  code editors, password managers, OS security tools, remote desktop, swax runtimes) can NEVER
  be authorized — rejected at save time AND re-checked at runtime.
- ``risky`` actions (Send, Delete, Pay, Sign-in) can only be ``ask`` or ``block``, never ``allow``.
- Prompt manifest text injected into LLM instructions is strictly sanitized against control
  characters, newlines, and prompt-injection payloads.
"""

from __future__ import annotations

import copy
import datetime
import functools
import ipaddress
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Literal

from swarm import paths as _paths
from swarm.tools import computer_apps as _capps

AppKind = Literal["desktop", "web", "mcp"]
Mode = Literal["strict", "balanced"]
ReadWriteDecision = Literal["allow", "ask", "block"]
RiskyDecision = Literal["ask", "block"]

VALID_KINDS: tuple[str, ...] = ("desktop", "web", "mcp")
VALID_MODES: tuple[str, ...] = ("strict", "balanced")
VALID_RW: tuple[str, ...] = ("allow", "ask", "block")
VALID_RISKY: tuple[str, ...] = ("ask", "block")

_ROLE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_MCP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_DESKTOP_BAD_CHARS = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff/\\:*?\"<>|;&`$]")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
_METADATA_HOSTS = frozenset({
    "169.254.169.254", "169.254.170.2", "100.100.100.200", "0.0.0.0",
    "metadata.google.internal", "metadata.goog", "metadata",
})
_PUBLIC_SUFFIXES = frozenset({
    "co.uk", "org.uk", "gov.uk", "ac.uk", "me.uk", "net.uk",
    "com.au", "net.au", "org.au", "edu.au", "gov.au",
    "co.jp", "ne.jp", "or.jp", "go.jp", "ac.jp",
    "com.br", "org.br", "gov.br", "com.cn", "com.hk", "com.tw",
    "co.in", "org.in", "gov.in", "com.mx", "co.nz", "co.za",
    "com.sg", "com.tr", "com.eg", "com.sa", "com.ar", "co.kr",
    "github.io", "gitlab.io", "pages.dev", "workers.dev", "vercel.app",
    "netlify.app", "herokuapp.com", "appspot.com", "web.app", "firebaseapp.com",
    "amazonaws.com", "azurewebsites.net", "cloudfront.net", "googleusercontent.com",
})
_WEB_TLDS = frozenset({
    "com", "org", "net", "io", "co", "ai", "app", "dev", "me", "so", "gg", "tv",
    "gov", "edu", "mil", "cloud", "email", "office", "live", "page", "site", "xyz",
    "uk", "de", "fr", "ca", "au", "jp", "eu", "nl", "ch", "se", "es", "it", "br", "in",
})
MAX_BATCH_SIZE = 50


def _parse_bool(val: Any, *, default: bool = True) -> bool:
    """Strict boolean parser: 'false'/'0'/'no'/'off' never accidentally fail open as True."""
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off", ""):
            return False
    return default

# Preset roles with human-friendly metadata and safe default policies.
PRESET_ROLES: dict[str, dict[str, Any]] = {
    "mail": {
        "title": "Mail",
        "description": "Email client or webmail (Outlook, Apple Mail, Thunderbird, Gmail)",
        "default_policy": {"read": "allow", "write": "allow", "risky": "ask"},
    },
    "spreadsheet": {
        "title": "Spreadsheets",
        "description": "Spreadsheet apps (Excel, Numbers, LibreOffice Calc, Google Sheets)",
        "default_policy": {"read": "allow", "write": "allow", "risky": "ask"},
    },
    "docs": {
        "title": "Documents",
        "description": "Word processors (Word, Pages, LibreOffice Writer, Google Docs)",
        "default_policy": {"read": "allow", "write": "allow", "risky": "ask"},
    },
    "slides": {
        "title": "Presentations",
        "description": "Slide decks (PowerPoint, Keynote, LibreOffice Impress, Google Slides)",
        "default_policy": {"read": "allow", "write": "allow", "risky": "ask"},
    },
    "chat": {
        "title": "Messaging",
        "description": "Team or personal chat (Teams, Slack, WhatsApp, Discord, Telegram)",
        "default_policy": {"read": "allow", "write": "ask", "risky": "ask"},
    },
    "calendar": {
        "title": "Calendar",
        "description": "Calendar and scheduling (Outlook, Apple Calendar, Google Calendar)",
        "default_policy": {"read": "allow", "write": "ask", "risky": "ask"},
    },
    "notes": {
        "title": "Notes",
        "description": "Note-taking and wikis (OneNote, Obsidian, Notion, Apple Notes, Notepad)",
        "default_policy": {"read": "allow", "write": "allow", "risky": "ask"},
    },
    "browser": {
        "title": "Browser",
        "description": "General web browser access (Chrome, Edge, Firefox, Safari, Brave)",
        "default_policy": {"read": "allow", "write": "ask", "risky": "ask"},
    },
    "pdf": {
        "title": "PDF & Reader",
        "description": "PDF viewers and annotators (Acrobat, Preview, Foxit, Evince)",
        "default_policy": {"read": "allow", "write": "ask", "risky": "ask"},
    },
    "design": {
        "title": "Design & Media",
        "description": "Design and graphics tools (Figma, Paint, GIMP, Inkscape, Blender)",
        "default_policy": {"read": "allow", "write": "allow", "risky": "ask"},
    },
    "finance": {
        "title": "Finance & ERP",
        "description": "Accounting, banking, or ERP tools (defaults to read-only / no send)",
        "default_policy": {"read": "allow", "write": "ask", "risky": "block"},
    },
    "files": {
        "title": "File Manager",
        "description": "File explorer / Finder (system still confirms each step)",
        "default_policy": {"read": "allow", "write": "ask", "risky": "ask"},
    },
}

# Cross-platform app family aliases: authorizing one member covers sibling launcher/runtime binaries
# of the same application (e.g. Classic Outlook + New Outlook + Windows Mail, LibreOffice wrappers).
APP_FAMILIES: tuple[tuple[str, frozenset[str]], ...] = (
    ("mail", frozenset({
        "outlook.exe", "olk.exe", "hxoutlook.exe", "hxmail.exe",
        "com.microsoft.outlook", "com.apple.mail",
    })),
    ("mail", frozenset({
        "thunderbird.exe", "thunderbird", "org.mozilla.thunderbird", "net.thunderbird.thunderbird",
    })),
    ("spreadsheet", frozenset({
        "excel.exe", "com.microsoft.excel",
    })),
    ("docs", frozenset({
        "winword.exe", "com.microsoft.word",
    })),
    ("slides", frozenset({
        "powerpnt.exe", "com.microsoft.powerpoint",
    })),
    ("spreadsheet", frozenset({
        "scalc.exe", "soffice.bin", "soffice.exe", "libreoffice", "localc", "org.libreoffice.script",
    })),
    ("docs", frozenset({
        "swriter.exe", "soffice.bin", "soffice.exe", "libreoffice", "lowriter", "org.libreoffice.script",
    })),
    ("slides", frozenset({
        "simpress.exe", "soffice.bin", "soffice.exe", "libreoffice", "loimpress", "org.libreoffice.script",
    })),
    ("chat", frozenset({
        "ms-teams.exe", "teams.exe", "msteams.exe", "com.microsoft.teams", "com.microsoft.teams2", "teams-for-linux",
    })),
    ("chat", frozenset({
        "slack.exe", "slack", "com.tinyspeck.slackmacgap", "com.slack.slack",
    })),
    ("chat", frozenset({
        "whatsapp.exe", "whatsapp.root.exe", "net.whatsapp.whatsapp", "whatsapp-for-linux",
    })),
    ("chat", frozenset({
        "telegram.exe", "telegram-desktop", "ru.keepcoder.telegram", "org.telegram.desktop",
    })),
    ("chat", frozenset({
        "discord.exe", "discord", "com.hnc.discord", "com.discordapp.discord",
    })),
    ("notes", frozenset({
        "onenote.exe", "onenoteim.exe", "com.microsoft.onenote.mac",
    })),
    ("notes", frozenset({
        "notion.exe", "notion", "notion.id",
    })),
    ("notes", frozenset({
        "obsidian.exe", "obsidian", "md.obsidian",
    })),
    ("notes", frozenset({
        "notepad.exe", "notepad++.exe", "com.apple.notes", "com.apple.textedit", "gnome-text-editor", "gedit",
    })),
    ("browser", frozenset({
        "chrome.exe", "google-chrome", "chromium", "chromium-browser", "com.google.chrome",
    })),
    ("browser", frozenset({
        "msedge.exe", "microsoft-edge", "com.microsoft.edgemac",
    })),
    ("browser", frozenset({
        "firefox.exe", "firefox", "org.mozilla.firefox",
    })),
    ("browser", frozenset({
        "brave.exe", "brave-browser", "com.brave.browser",
    })),
    ("browser", frozenset({
        "safari", "com.apple.safari",
    })),
    ("pdf", frozenset({
        "acrobat.exe", "acrord32.exe", "com.adobe.reader", "com.adobe.acrobat.pro",
        "com.apple.preview", "evince", "okular", "org.gnome.evince",
    })),
    ("design", frozenset({
        "figma.exe", "figma", "com.figma.desktop",
    })),
    ("files", frozenset({
        "explorer.exe", "com.apple.finder", "nautilus", "dolphin", "thunar", "nemo",
    })),
)

# Browser executable matcher (used for web-app domain matching inside browsers).
_BROWSER_EXES = frozenset({
    "chrome.exe", "google-chrome", "chromium", "chromium-browser", "com.google.chrome",
    "msedge.exe", "microsoft-edge", "com.microsoft.edgemac",
    "firefox.exe", "firefox", "org.mozilla.firefox",
    "brave.exe", "brave-browser", "com.brave.browser",
    "vivaldi.exe", "vivaldi", "com.vivaldi.vivaldi",
    "opera.exe", "opera", "com.operasoftware.opera",
    "arc.exe", "company.thebrowser.browser",
    "safari", "com.apple.safari",
    "zen.exe", "zen", "librewolf.exe", "librewolf", "epiphany",
})

# Helpful title keywords for well-known web apps (used to identify matching browser tabs).
_WEB_TITLE_HINTS: dict[str, tuple[str, ...]] = {
    "mail.google.com": ("gmail", "mail.google.com"),
    "outlook.office.com": ("outlook",),
    "outlook.live.com": ("outlook",),
    "mail.proton.me": ("proton mail", "protonmail"),
    "mail.yahoo.com": ("yahoo mail",),
    "docs.google.com": ("google docs", "google sheets", "google slides", "docs.google.com"),
    "sheets.google.com": ("google sheets", "sheets.google.com"),
    "slides.google.com": ("google slides", "slides.google.com"),
    "calendar.google.com": ("google calendar", "calendar.google.com"),
    "drive.google.com": ("google drive", "drive.google.com"),
    "app.slack.com": ("slack",),
    "teams.microsoft.com": ("microsoft teams", "teams"),
    "web.whatsapp.com": ("whatsapp",),
    "www.notion.so": ("notion",),
    "notion.so": ("notion",),
    "linear.app": ("linear",),
    "github.com": ("github",),
    "figma.com": ("figma",),
    "www.figma.com": ("figma",),
}

# Keywords for auto-suggesting a role from an installed app's name or executable.
_ROLE_HINTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("mail", re.compile(r"(?i)\b(outlook|gmail|protonmail|fastmail|webmail|mail|thunderbird|mailspring|spark|airmail|postbox|geary|evolution|bluemail)\b")),
    ("spreadsheet", re.compile(r"(?i)\b(excel|gsheets|numbers|calc|gnumeric|spreadsheet|sheets)\b")),
    ("docs", re.compile(r"(?i)\b(word|gdocs|pages|writer|abiword|libreoffice writer|docs)\b")),
    ("slides", re.compile(r"(?i)\b(powerpoint|gslides|keynote|impress|slides)\b")),
    ("chat", re.compile(r"(?i)\b(teams|slack|whatsapp|telegram|discord|signal|messenger|zoom|skype|mattermost|element)\b")),
    ("calendar", re.compile(r"(?i)\b(calendar|gcal|fantastical|cron|cal)\b")),
    ("notes", re.compile(r"(?i)\b(onenote|obsidian|notion|notes|notepad|textedit|typora|evernote|joplin|logseq|bear)\b")),
    ("browser", re.compile(r"(?i)\b(chrome|edge|firefox|safari|brave|vivaldi|opera|arc|librewolf|chromium|zen browser)\b")),
    ("pdf", re.compile(r"(?i)\b(acrobat|pdf|preview|foxit|sumatra|evince|okular|xournal)\b")),
    ("design", re.compile(r"(?i)\b(figma|photoshop|illustrator|gimp|inkscape|blender|paint|canva|sketch|affinity|krita)\b")),
    ("finance", re.compile(r"(?i)\b(quickbooks|xero|gnucash|quicken|sap|tally|sage|freshbooks|wave|erp)\b")),
    ("files", re.compile(r"(?i)\b(file explorer|finder|files|nautilus|dolphin|thunar|nemo)\b")),
)


class AppAuthError(ValueError):
    """Validation or security refusal when managing authorized apps."""


@dataclass
class AppPolicy:
    read: ReadWriteDecision = "allow"
    write: ReadWriteDecision = "allow"
    risky: RiskyDecision = "ask"

    def to_dict(self) -> dict[str, str]:
        return {"read": self.read, "write": self.write, "risky": self.risky}

    @classmethod
    def from_dict(cls, raw: Any, *, default: dict[str, str] | None = None) -> "AppPolicy":
        base = default or {"read": "allow", "write": "allow", "risky": "ask"}
        if not isinstance(raw, dict):
            raw = {}
        r = str(raw.get("read", base.get("read", "allow"))).strip().lower()
        w = str(raw.get("write", base.get("write", "allow"))).strip().lower()
        k = str(raw.get("risky", base.get("risky", "ask"))).strip().lower()
        if r not in VALID_RW:
            r = "ask"
        if w not in VALID_RW:
            w = "ask"
        # Security invariant: risky (send/delete/pay/sign-in) can NEVER be silently "allow".
        if k not in VALID_RISKY:
            k = "ask"
        return cls(read=r, write=w, risky=k)  # type: ignore[arg-type]


@dataclass
class AuthorizedApp:
    role: str
    kind: AppKind
    target: str
    label: str
    policy: AppPolicy = field(default_factory=AppPolicy)
    enabled: bool = True
    aliases: list[str] = field(default_factory=list)
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "kind": self.kind,
            "target": self.target,
            "label": self.label,
            "policy": self.policy.to_dict(),
            "enabled": self.enabled,
            "aliases": list(self.aliases),
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, role: str, raw: Any) -> "AuthorizedApp | None":
        if not isinstance(raw, dict):
            return None
        try:
            norm_role = normalize_role(role)
            kind = str(raw.get("kind") or "desktop").strip().lower()
            if kind not in VALID_KINDS:
                return None
            target = normalize_target(kind, str(raw.get("target") or ""))  # type: ignore[arg-type]
            label = sanitize_label(str(raw.get("label") or target))
            policy = AppPolicy.from_dict(raw.get("policy"))
            enabled = _parse_bool(raw.get("enabled", True), default=False)
            aliases_raw = raw.get("aliases") or []
            aliases: list[str] = []
            if isinstance(aliases_raw, list):
                for a in aliases_raw:
                    try:
                        na = normalize_target(kind, str(a))  # type: ignore[arg-type]
                        if na != target and na not in aliases:
                            aliases.append(na)
                    except AppAuthError:
                        continue
            notes = sanitize_label(str(raw.get("notes") or ""), max_len=160)
            # Re-verify security invariant on load (fail closed if apps.json was manually tampered with!)
            check_target_allowed(kind, target, label)  # type: ignore[arg-type]
            for a in list(aliases):
                try:
                    check_target_allowed(kind, a, label)  # type: ignore[arg-type]
                except AppAuthError:
                    aliases.remove(a)
            return cls(role=norm_role, kind=kind, target=target, label=label, policy=policy, enabled=enabled, aliases=aliases, notes=notes)  # type: ignore[arg-type]
        except AppAuthError:
            return None

    def all_targets(self) -> tuple[str, ...]:
        return (self.target, *self.aliases)


# ------------------------------------------------------------ validation & sanitization ---

def sanitize_label(text: str, *, max_len: int = 80) -> str:
    """Single-line safe display label (strips control chars, bidi overrides, and markdown injection)."""
    cleaned = _CTRL_RE.sub(" ", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    # Neutralize prompt-injection attempts using markdown headers or fake system markers
    cleaned = cleaned.lstrip("#>- ")
    return cleaned[:max_len].strip()


def normalize_role(role: str) -> str:
    r = (role or "").strip().lower().replace(" ", "-")
    if not _ROLE_RE.fullmatch(r):
        raise AppAuthError(
            f"Invalid role name {role!r}. Use 1-32 lowercase letters, digits, '-' or '_' starting with a letter (e.g. mail, spreadsheet, crm)."
        )
    return r


def slugify_role(name: str) -> str:
    """Turn an arbitrary app label like 'Microsoft Outlook (New)' into a valid role slug."""
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    if not s or not s[0].isalpha():
        s = f"app-{s}" if s else "app"
    return s[:32].rstrip("-") or "app"


def suggest_role(name: str, target: str = "") -> str:
    """Best-guess preset role for an app name/target, or a clean slug if custom."""
    low_target = (target or "").strip().lower()
    if low_target:
        for role, fam in APP_FAMILIES:
            if low_target in fam:
                return role
        if "://" in low_target:
            try:
                host = (urllib.parse.urlparse(low_target).hostname or "").lower()
            except ValueError:                                     # http://[x
                host = ""
            if any(k in host for k in ("mail.", "outlook.", "proton.me")):
                return "mail"
            if "sheets." in host:
                return "spreadsheet"
            if "docs." in host:
                return "docs"
            if "slides." in host:
                return "slides"
            if "calendar." in host:
                return "calendar"
            if any(k in host for k in ("slack.", "teams.", "whatsapp.", "discord.")):
                return "chat"
            if "notion." in host:
                return "notes"
            if "figma." in host:
                return "design"
    combined = f"{name} {target}"
    for role, pat in _ROLE_HINTS:
        if pat.search(combined):
            return role
    return slugify_role(name or target)


def _reject_obfuscated_or_blocked_ip(host: str, raw: str) -> None:
    """Reject cloud metadata, link-local, 0.0.0.0, and octal/hex/short-form obfuscated IPv4 addresses."""
    if host in _METADATA_HOSTS or host.startswith("169.254."):
        raise AppAuthError(f"Refused {raw!r}: cloud metadata and link-local endpoints can never be authorized.")
    labels = host.split(".")
    # Detect dotted numeric/octal/hex IPv4 obfuscation (e.g. 0251.0376.0251.0376, 0xa9.0xfe.0xa9.0xfe, 169.254.43518)
    if all(re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)", lbl) for lbl in labels):
        # Any leading zero (octal), hex prefix, or non-4-octet numeric address is obfuscated IPv4
        if len(labels) != 4 or any(lbl.startswith("0x") or (len(lbl) > 1 and lbl.startswith("0")) for lbl in labels):
            raise AppAuthError(f"Refused {raw!r}: obfuscated or non-canonical IP addresses are not allowed.")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            raise AppAuthError(f"Invalid IP address in {raw!r}.") from None
        if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            raise AppAuthError(f"Refused {raw!r}: link-local, unspecified (0.0.0.0), or multicast IPs cannot be authorized.")
    # Also check canonical IPv6 (e.g. ::ffff:169.254.169.254 or ::)
    if ":" in host:
        try:
            ip = ipaddress.ip_address(host)
            mapped = getattr(ip, "ipv4_mapped", None)
            check_ip = mapped or ip
            if check_ip.is_link_local or check_ip.is_unspecified or check_ip.is_multicast:
                raise AppAuthError(f"Refused {raw!r}: link-local or unspecified IP addresses cannot be authorized.")
        except ValueError:
            raise AppAuthError(f"Invalid IPv6 host in {raw!r}.") from None


def _normalize_web_target(raw: str) -> str:
    """Normalize a web target to 'host[:port]' or '*.domain.tld', rejecting unsafe URL schemes, backslashes, SSRF metadata, obfuscated IPs, or credentials."""
    text = (raw or "").strip()
    if not text or any(c.isspace() for c in text) or _CTRL_RE.search(text):
        raise AppAuthError(f"Invalid web app address {raw!r}: whitespace and control characters are not allowed.")
    if "\\" in text:
        raise AppAuthError(f"Invalid web app address {raw!r}: backslashes are not allowed in URLs.")
    # Reject explicit non-http(s) schemes (javascript:, file:, data:, mailto:, ms-msdt:, etc.)
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:(?!\d{1,5}(?:/|$))", text) and not re.match(r"^https?://", text, re.IGNORECASE):
        raise AppAuthError(f"Unsafe URL scheme in {raw!r}. Only http:// and https:// web apps can be authorized.")
    # Support wildcard subdomain pattern like *.google.com or https://*.office.com
    wildcard = False
    probe = text
    if probe.startswith("*."):
        wildcard = True
        probe = "https://" + probe[2:]
    elif re.match(r"^https?://\*\.", probe, re.IGNORECASE):
        wildcard = True
        probe = re.sub(r"^(https?://)\*\.", r"\1", probe, flags=re.IGNORECASE)
    elif "://" not in probe:
        probe = "https://" + probe
    try:
        parsed = urllib.parse.urlparse(probe)
    except ValueError:                                             # http://[x
        raise AppAuthError(f"Invalid web address {raw!r}.") from None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise AppAuthError(f"Unsafe URL scheme in {raw!r}. Only http:// and https:// web apps are allowed.")
    if parsed.username or parsed.password or "@" in (parsed.netloc or ""):
        raise AppAuthError(f"Refused {raw!r}: credentials in URLs are never allowed.")
    try:
        parsed_port = parsed.port
    except ValueError:
        raise AppAuthError(f"Invalid port in {raw!r}.") from None
    if parsed_port == 0:
        raise AppAuthError(f"Invalid port 0 in {raw!r}.")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host.isascii():                      # münchen.de: the name the browser really asks for. Letters that only look like others: no.
        for label in host.split("."):
            scripts = {unicodedata.name(c, "?").split()[0] for c in label if c.isalpha()}
            if unicodedata.normalize("NFKC", label) != label or ("LATIN" in scripts and len(scripts) > 1):
                raise AppAuthError(f"Refused {raw!r}: {label!r} mixes letters that look alike, so it may be another site than it seems.")
        try:
            host = host.encode("idna").decode("ascii").rstrip(".")
        except UnicodeError:
            raise AppAuthError(f"Invalid hostname in {raw!r}.") from None
    if not host or "*" in host or ".." in host or host.startswith("."):
        raise AppAuthError(f"Invalid hostname in {raw!r}.")
    _reject_obfuscated_or_blocked_ip(host, raw)
    if host != "localhost" and not re.fullmatch(r"[a-z0-9.-]+", host):
        raise AppAuthError(f"Invalid hostname characters in {raw!r}.")
    if not wildcard and "." not in host and host != "localhost":
        raise AppAuthError(f"Web target {raw!r} must be a full domain (like mail.google.com) or localhost.")
    if wildcard and ("." not in host or host in _PUBLIC_SUFFIXES):
        raise AppAuthError(f"Wildcard domain {raw!r} is too broad; specify a specific organization domain (e.g. *.office.com), not a public suffix.")
    # Strip default scheme ports (:443 for https, :80 for http) so https://mail.google.com:443 matches mail.google.com
    is_default_port = (scheme == "https" and parsed_port == 443) or (scheme == "http" and parsed_port == 80)
    port = f":{parsed_port}" if (parsed_port and not is_default_port) else ""
    return f"*.{host}{port}" if wildcard else f"{host}{port}"


def _normalize_desktop_target(raw: str) -> str:
    """Normalize a desktop executable / bundle ID safely."""
    text = (raw or "").strip().lower()
    if not text:
        raise AppAuthError("Desktop app target cannot be empty.")
    if len(text) > 160 or _DESKTOP_BAD_CHARS.search(text):
        raise AppAuthError(f"Invalid desktop app identifier {raw!r}: paths, wildcards, and shell characters are not allowed.")
    if text in (".", "..") or text.startswith(".."):
        raise AppAuthError(f"Invalid desktop app identifier {raw!r}.")
    return text


def _normalize_mcp_target(raw: str) -> str:
    text = (raw or "").strip()
    if not _MCP_RE.fullmatch(text):
        raise AppAuthError(f"Invalid MCP server name {raw!r}. Use letters, digits, '.', '_' or '-'.")
    return text


def looks_like_web(raw: str) -> bool:
    """Whether what was typed is the address of a page, also without https:// in front: mail.google.com, münchen.de, localhost:3000."""
    low = (raw or "").strip().lower()
    if re.match(r"https?://", low) or low.startswith(("*.", "localhost:")):
        return True
    host = low.split("/")[0].split(":")[0]
    if "." not in host or " " in host or low.endswith(".exe") or ("/" not in low and low.startswith(("com.", "org.", "net.", "io.", "md.", "ru."))):
        return False                            # com.apple.mail is a program
    return "/" in low or not host.isascii() or host.rsplit(".", 1)[-1] in _WEB_TLDS


def normalize_target(kind: AppKind, raw: str) -> str:
    if kind == "desktop":
        return _normalize_desktop_target(raw)
    if kind == "web":
        return _normalize_web_target(raw)
    if kind == "mcp":
        return _normalize_mcp_target(raw)
    raise AppAuthError(f"Unknown app kind {kind!r}. Choose desktop, web, or mcp.")


def off_limits_reason(target: str, label: str = "") -> str:
    """Return a non-empty refusal reason if the target/label is permanently off-limits for swax."""
    low = (target or "").strip().lower()
    if low:
        family = next((group for start, group in _capps.FAMILIES.items() if low.startswith(start)), None)
        for group, why in _capps.OFF_LIMITS:
            if low in group or group is family:
                return f"{label or target} is permanently off-limits for swax: it is {why}."
        # Also check without .exe / with .exe to prevent Windows/Linux/macOS bypasses
        alt = low.removesuffix(".exe") if low.endswith(".exe") else f"{low}.exe"
        for group, why in _capps.OFF_LIMITS:
            if alt in group:
                return f"{label or target} is permanently off-limits for swax: it is {why}."
    if label and _capps.OFF_LIMITS_NAMES.search(label):
        return f"{label} is permanently off-limits for swax (terminals, code editors, password managers, and system security tools can never be authorized)."
    if low and _capps.OFF_LIMITS_NAMES.search(low.removesuffix(".exe")):
        return f"{label or target} is permanently off-limits for swax (terminals, code editors, password managers, and system security tools can never be authorized)."
    return ""


def check_target_allowed(kind: AppKind, target: str, label: str = "") -> None:
    if kind == "desktop":
        if reason := off_limits_reason(target, label):
            raise AppAuthError(reason)


def is_every_step_app(target: str) -> bool:
    low = (target or "").strip().lower()
    return low in _capps.EVERY_STEP or low.removesuffix(".exe") in _capps.EVERY_STEP


def family_aliases_for(target: str, role: str = "") -> list[str]:
    """Return safe sibling executable names for well-known multi-binary apps (e.g. Outlook Classic + New Outlook)."""
    low = (target or "").strip().lower()
    out: list[str] = []
    for fam_role, members in APP_FAMILIES:
        if low in members and (not role or role == fam_role):
            for m in sorted(members):
                if m != low and not off_limits_reason(m) and m not in out:
                    out.append(m)
            break
    return out


# ------------------------------------------------------------ storage & registry ---

def apps_path() -> Path:
    return _paths.swax_home() / "apps.json"


def audit_path() -> Path:
    return _paths.swax_home() / "apps_audit.jsonl"


_MAX_AUDIT_BYTES = 1_048_576  # 1 MB rotation cap


def _words(tool: str) -> list[str]:
    """`sendMessage`, `send_message`, `Send-Message` and `HTTPSend` are the same words."""
    return [w for w in re.split(r"[^a-z0-9]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", tool).lower()) if w]


# what an MCP tool does, by the words of its name. Sending, deleting, paying, and what nobody can take back: the user is asked every time.
_RISKY_VERBS = frozenset("""send reply forward delete remove trash purge drop destroy erase wipe empty truncate pay charge transfer purchase buy
    checkout submit publish revoke refund cancel unsubscribe withdraw invite share merge deploy release admin sudo exec execute shell eval
    terminate kill uninstall reset tweet""".split())
# the same, for words that are also names of things: make_payment, book_flight, run_command; but get_payment, list_trades only read
_RISKY_THINGS = frozenset("""payment payments order refund withdrawal transaction invoice book booking reserve sell trade bid vote approve reject
    sign grant ban kick clear flush prune rollback broadcast notify dial sms subscribe command code script bash shell terminal python
    powershell""".split())
_SAID = frozenset("message comment reply tweet status mail email".split())                                # post_message, create_comment: others read it
_CHANGING = frozenset("write create update edit modify set put post patch add insert append move rename copy run make place upload import sync enable disable".split())
_READING = frozenset("list get read search find fetch query view show count describe check status lookup inspect browse download export".split())
_SQL_CHANGES = re.compile(r"(?i)(?:^|[;(]|\)|\bexplain\s+analy[sz]e\b|\bexplain\s*\([^)]*\))\s*(?:insert\s+into|update\s+[^;]{1,300}?\sset\s[^;]*=|delete\s+from|drop\s+\w+|truncate\b|alter\s+\w+|create\s+(?:or\s+replace\s+)?(?:table|index|view|user|role|database|"
                          r"schema|function|procedure|trigger)|replace\s+into|merge\s+into|grant\s+|revoke\s+|vacuum\b|call\s+\w+|exec(?:ute)?\s+|"
                          r"copy\s+\S+.*?\sfrom\s|load\s+data\b|attach\s+|do\s+\$|rename\s+table|flushall\b|flushdb\b|mutation\b\s*\w*\s*[({@])"
                          r"|\.(?:delete|drop|remove|update|insert|replace|rename|bulkwrite|findoneand)\w*\s*\(")


def _texts(args: Any, depth: int = 0) -> Iterator[tuple[str, str]]:
    """Every text in the arguments with the names on the way to it, also inside lists and objects."""
    if isinstance(args, str):
        yield "", args
    elif depth < 8 and isinstance(args, (dict, list, tuple)):
        for key, value in (args.items() if isinstance(args, dict) else (("", v) for v in args)):
            for name, text in _texts(value, depth + 1):
                yield f"{key} {name}", text


def _kind_of_mcp(tool: str, args: dict[str, Any] | None) -> Literal["read", "write", "risky"]:
    words = _words(tool)
    found = set(words)
    reads = bool(words) and words[0] in _READING
    if found & _RISKY_VERBS or (not reads and (found & _RISKY_THINGS or (found & {"post", "create", "add"} and found & _SAID))):
        return "risky"
    # a tool that only reads by its name still does what the text says that it is given
    sends = False
    for name, value in _texts(args or {}):
        if re.search(r"(?i)sql|quer|statement|command|script|pipeline", f"{tool} {name}") and _SQL_CHANGES.search(re.sub(r"--[^\n]*|/\*.*?\*/", " ", value, flags=re.S).strip()):
            return "risky"
        if re.search(r"(?i)\b(?:http_?)?(?:method|verb)\s*$", name):
            if value.strip().upper() == "DELETE":
                return "risky"
            sends = sends or value.strip().upper() in ("POST", "PUT", "PATCH")
    return "read" if reads and not sends and not found & _CHANGING else "write"


def _keep_broken(path: Path) -> None:
    """A file with a mistake in it is put aside before a new one takes its place: the user may want to repair it."""
    try:
        if path.is_file() and not path.is_symlink():
            shutil.copy2(path, path.with_name(f"{path.name}.broken-{datetime.datetime.now():%Y%m%d-%H%M%S}"))
    except OSError:
        pass


def _redact_audit_str(val: str) -> str:
    """Strip URL credentials, query strings, and fragments so tokens/OTPs never enter apps_audit.jsonl."""
    s = sanitize_label(val, max_len=300)
    if re.match(r"(?i)^https?://", s):
        try:
            p = urllib.parse.urlparse(s)
            host = p.hostname or ""
            port = f":{p.port}" if p.port else ""
            path_part = p.path or ""
            redacted = f"{p.scheme.lower()}://{host}{port}{path_part}"
            if p.query or p.fragment:
                redacted += "?<redacted>"
            return sanitize_label(redacted, max_len=160)
        except ValueError:
            return "<redacted-url>"
    return sanitize_label(s, max_len=160)


def _write_audit(event: str, **fields: Any) -> None:
    """Append a structured, secret-free JSONL security audit event to ``~/.swax/apps_audit.jsonl``.

    Symlink-safe (refuses writing through a symlink), owner-only 0o600 on POSIX, auto-rotates at 1 MB.
    """
    if _isolated_in_unit_test():
        return
    try:
        p = audit_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.is_symlink():
            return
        if p.exists() and p.stat().st_size > _MAX_AUDIT_BYTES:
            rotated = p.with_suffix(".jsonl.1")
            if not rotated.is_symlink():
                os.replace(p, rotated)
        rec = {
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "event": sanitize_label(event, max_len=40),
            **{
                k: (_redact_audit_str(v) if isinstance(v, str) else v)
                for k, v in fields.items()
                if v is not None
            },
        }
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(p), flags, 0o600)
        try:
            with os.fdopen(fd, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        if os.name != "nt":
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass
    except OSError:
        return


def recent_audit(limit: int = 30) -> list[dict[str, Any]]:
    """Return the most recent ``limit`` structured audit entries from ``~/.swax/apps_audit.jsonl``."""
    if _isolated_in_unit_test():
        return []
    p = audit_path()
    if not p.is_file():
        return []
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for raw in lines[-max(1, min(200, limit)):]:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                out.append(obj)
        except ValueError:
            continue
    return out


def _isolated_in_unit_test() -> bool:
    """Tests without an explicit SWAX_HOME must never read or mutate the developer's real ~/.swax/apps.json."""
    return bool(os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("SWAX_HOME"))


def _web_host_matches(pattern: str, url_or_host: str) -> bool:
    """Strict hostname boundary check: 'mail.google.com' never matches 'evil-mail.google.com' or 'mail.google.com.evil.com'."""
    try:
        candidate = _normalize_web_target(url_or_host)
    except AppAuthError:
        return False
    if candidate.startswith("*."):
        return candidate == pattern
    pat_host, _, pat_port = pattern.partition(":")
    cand_host, _, cand_port = candidate.partition(":")
    if pat_port and pat_port != cand_port:
        return False
    if pat_host.startswith("*."):
        suffix = pat_host[2:]
        return cand_host == suffix or cand_host.endswith("." + suffix)
    return cand_host == pat_host


def _desktop_matches(authorized_target: str, candidate_exe: str) -> bool:
    a = (authorized_target or "").strip().lower()
    b = (candidate_exe or "").strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    # Match bare stem on Windows vs POSIX (e.g. "excel" vs "excel.exe")
    return a.removesuffix(".exe") == b.removesuffix(".exe")


_BROWSER_SUFFIX_RE = re.compile(
    r"(?i)\s*[-–—|]\s*(?:google\s+chrome|microsoft\s*edge|mozilla\s+firefox|brave|safari|opera|vivaldi|chromium|arc|zen\s+browser)\s*$"
)
_UMBRELLA_BRANDS = frozenset({
    "www", "app", "web", "mail", "com", "org", "net", "io", "co", "ai", "gov", "edu",
    "google", "microsoft", "apple", "amazon", "office", "live", "icloud", "yahoo", "proton", "meta",
})


def _browser_title_matches_web(entry: AuthorizedApp, window_title: str) -> bool:
    """Check whether a browser window title matches an authorized web app host or known title hint."""
    raw_title = (window_title or "").strip()
    if not raw_title:
        return False
    # Strip trailing browser product name ("- Google Chrome", "- Microsoft Edge", etc.) so
    # authorizing mail.google.com never matches unrelated tabs just because Chrome says "Google Chrome".
    low_title = _BROWSER_SUFFIX_RE.sub("", raw_title).strip().lower()
    if not low_title:
        return False
    # An app puts its name at the end of the title, or at the start ("Inbox (3) - Gmail", "GitHub - swax"). A page that only
    # talks about it ("How to use GitHub", "Linear algebra") is not it.
    pieces = [re.sub(r"^\(\d+\+?\)\s*", "", p).strip() for p in re.split(r"\s+[-\u2013\u2014|\u00b7\u2022]\s+|\s*\|\s*", low_title)]
    names = {p for p in (pieces[0], pieces[-1]) if p}
    for raw_pat in entry.all_targets():
        host = raw_pat.partition(":")[0].lstrip("*.")
        if host and host in names:
            return True
        if names & set(_WEB_TITLE_HINTS.get(host, ())):
            return True
        parts = [p for p in host.split(".") if p not in _UMBRELLA_BRANDS]
        if parts and len(parts[0]) >= 4 and parts[0] in names:
            return True
    low_label = (entry.label or "").strip().lower()
    if low_label and len(low_label) >= 3 and low_label not in _UMBRELLA_BRANDS and low_label in names:
        return True
    return False


def _saved_or_as_before(change: Any) -> Any:
    """One change of apps.json. Another window may change it too, so it is read again first; what could not be saved does not count."""
    @functools.wraps(change)
    def run(self: AppRegistry, *args: Any, **kwargs: Any) -> Any:
        from swarm.budget import _file_lock
        with self._lock, _file_lock(self.path):
            self._loaded_path = None
            try:
                return change(self, *args, **kwargs)
            except BaseException:
                self._loaded_path = None
                raise
    return run


class AppRegistry:
    """Thread-safe Authorized Apps store backed by ``~/.swax/apps.json``."""

    def __init__(self, path: Path | None = None) -> None:
        self._explicit_path = path
        self._lock = threading.RLock()
        self.mode: Mode = "balanced"
        self.explicit_mode: bool = False
        self.onboarded: bool = False
        self.apps: dict[str, AuthorizedApp] = {}
        self.load_error: str = ""
        self.odd: str = ""                      # entries of the file that do not count, and why
        self._loaded_mtime: float | None = None
        self._loaded_path: Path | None = None

    @property
    def path(self) -> Path:
        return self._explicit_path if self._explicit_path is not None else apps_path()

    def _reload_if_needed(self) -> None:
        with self._lock:
            if self._explicit_path is None and _isolated_in_unit_test():
                self.mode = "balanced"
                self.explicit_mode = False
                self.onboarded = False
                self.apps = {}
                self.load_error = ""
                self._loaded_mtime = None
                self._loaded_path = None
                return
            p = self.path
            try:
                mtime = p.stat().st_mtime if p.exists() else None
            except OSError:
                mtime = None
            if p == self._loaded_path and mtime == self._loaded_mtime:
                return
            self._loaded_path = p
            self._loaded_mtime = mtime
            self.load_error = self.odd = ""
            if mtime is None:
                self.mode = "balanced"
                self.explicit_mode = False
                self.onboarded = False
                self.apps = {}
                return
            try:
                raw = json.loads(p.read_text(encoding="utf-8-sig"))
                if not isinstance(raw, dict):
                    raise ValueError("apps.json root must be a JSON object")
            except Exception as exc:
                # Fail closed: if apps.json exists but is corrupted, switch to strict empty allowlist
                # so nothing silently bypasses a broken security policy.
                self.mode = "strict"
                self.explicit_mode = True
                self.onboarded = True
                self.apps = {}
                self.load_error = f"Could not read {p.name}: {exc}"
                _write_audit("config_fail_closed", file=p.name, error=str(exc))
                return
            raw_mode = str(raw.get("mode") or "").strip().lower()
            wrong = []
            if raw_mode and raw_mode not in VALID_MODES:            # the careful one, until it is known what was meant
                wrong.append(f"mode {raw_mode[:30]!r} is not strict or balanced, so strict counts")
                raw_mode = "strict"
            self.explicit_mode = raw_mode in VALID_MODES and _parse_bool(raw.get("explicit", True), default=True)
            parsed_apps: dict[str, AuthorizedApp] = {}
            raw_apps = raw.get("apps")
            if isinstance(raw_apps, dict):
                for role, item in raw_apps.items():
                    entry = AuthorizedApp.from_dict(str(role), item)
                    if entry is not None:
                        parsed_apps[entry.role] = entry
                    else:
                        wrong.append(f"{sanitize_label(str(role), max_len=40)!r} is not a valid entry, or an app that is never allowed")
            elif raw_apps:
                wrong.append('"apps" must be an object with one entry for each role')
            self.odd = f"{p.name}: {'; '.join(wrong)}" if wrong else ""
            self.apps = parsed_apps
            self.onboarded = bool(raw.get("onboarded", bool(parsed_apps)))
            if self.explicit_mode:
                self.mode = raw_mode  # type: ignore[assignment]
            else:
                self.mode = "strict" if self.apps else "balanced"

    def save(self) -> Path:
        with self._lock:
            p = self.path
            p.parent.mkdir(parents=True, exist_ok=True)
            if self.load_error or self.odd:
                _keep_broken(p)
            payload = {
                "version": 1,
                "mode": self.mode,
                "explicit": self.explicit_mode,         # chosen by the user, or what swax does by itself
                "onboarded": self.onboarded,
                "apps": {role: app.to_dict() for role, app in sorted(self.apps.items())},
            }
            data = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
            fd, tmp_name = tempfile.mkstemp(prefix=".apps-", suffix=".tmp", dir=str(p.parent))
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(data)
                if os.name != "nt":
                    try:
                        os.chmod(tmp, 0o600)
                    except OSError:
                        pass
                _paths.put_in_place(tmp, p)
            except Exception:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            try:
                self._loaded_path = p
                self._loaded_mtime = p.stat().st_mtime
            except OSError:
                self._loaded_mtime = None
            self.load_error = self.odd = ""
            return p

    # -------------------------------------------------------- state queries ---

    def is_strict(self) -> bool:
        """True when strict allowlist mode is active (either explicitly set, or apps exist in strict mode)."""
        self._reload_if_needed()
        with self._lock:
            return self.mode == "strict"

    def has_apps(self) -> bool:
        self._reload_if_needed()
        with self._lock:
            return bool(self.apps)

    def list_apps(self) -> list[AuthorizedApp]:
        self._reload_if_needed()
        with self._lock:
            return [copy.deepcopy(a) for a in self.apps.values()]

    def get(self, role: str) -> AuthorizedApp | None:
        self._reload_if_needed()
        try:
            key = normalize_role(role)
        except AppAuthError:
            return None
        with self._lock:
            entry = self.apps.get(key)
            return copy.deepcopy(entry) if entry else None

    # -------------------------------------------------------- mutations ---

    @_saved_or_as_before
    def set_mode(self, mode: str) -> Mode:
        self._reload_if_needed()
        m = (mode or "").strip().lower()
        if m not in VALID_MODES:
            raise AppAuthError(f"Unknown mode {mode!r}. Choose 'strict' or 'balanced'.")
        with self._lock:
            self.mode = m  # type: ignore[assignment]
            self.explicit_mode = True
            self.save()
            _write_audit("mode_changed", mode=self.mode)
            return self.mode

    @_saved_or_as_before
    def add(
        self,
        role: str,
        target: str,
        *,
        kind: AppKind = "desktop",
        label: str = "",
        read: str | None = None,
        write: str | None = None,
        risky: str | None = None,
        aliases: list[str] | None = None,
        notes: str = "",
        enabled: bool = True,
    ) -> AuthorizedApp:
        self._reload_if_needed()
        norm_role = normalize_role(role)
        k = (kind or "desktop").strip().lower()
        if k not in VALID_KINDS:
            raise AppAuthError(f"Unknown app kind {kind!r}. Choose desktop, web, or mcp.")
        norm_target = normalize_target(k, target)  # type: ignore[arg-type]
        clean_label = sanitize_label(label or target) or norm_target
        check_target_allowed(k, norm_target, clean_label)  # type: ignore[arg-type]

        preset_default = PRESET_ROLES.get(norm_role, {}).get("default_policy") or {"read": "allow", "write": "allow", "risky": "ask"}
        pol_dict = dict(preset_default)
        if read is not None:
            r = read.strip().lower()
            if r not in VALID_RW:
                raise AppAuthError(f"Invalid read policy {read!r}. Choose allow, ask, or block.")
            pol_dict["read"] = r
        if write is not None:
            w = write.strip().lower()
            if w not in VALID_RW:
                raise AppAuthError(f"Invalid write policy {write!r}. Choose allow, ask, or block.")
            pol_dict["write"] = w
        if risky is not None:
            rk = risky.strip().lower()
            if rk not in VALID_RISKY:
                raise AppAuthError(
                    f"Invalid send/delete policy {risky!r}. Risky actions (Send, Delete, Pay, Sign-in) can only be 'ask' or 'block', never silently allowed."
                )
            pol_dict["risky"] = rk

        norm_aliases: list[str] = []
        raw_aliases = list(aliases) if aliases is not None else (family_aliases_for(norm_target, norm_role) if k == "desktop" else [])
        for a in raw_aliases:
            na = normalize_target(k, a)  # type: ignore[arg-type]
            check_target_allowed(k, na, clean_label)  # type: ignore[arg-type]
            if na != norm_target and na not in norm_aliases:
                norm_aliases.append(na)

        entry = AuthorizedApp(
            role=norm_role,
            kind=k,  # type: ignore[arg-type]
            target=norm_target,
            label=clean_label,
            policy=AppPolicy.from_dict(pol_dict),
            enabled=bool(enabled),
            aliases=norm_aliases,
            notes=sanitize_label(notes, max_len=160),
        )
        with self._lock:
            was_empty = not self.apps and not self.explicit_mode
            self.apps[norm_role] = entry
            self.onboarded = True
            # First authorization turns strict allowlist on automatically unless user chose balanced explicitly
            if was_empty:
                self.mode = "strict"
            self.save()
            _write_audit("app_authorized", role=entry.role, kind=entry.kind, target=entry.target, policy=entry.policy.to_dict(), mode=self.mode)
            return copy.deepcopy(entry)

    @_saved_or_as_before
    def mark_onboarded(self, value: bool = True) -> bool:
        self._reload_if_needed()
        with self._lock:
            self.onboarded = bool(value)
            self.save()
            return self.onboarded

    def add_batch(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        """Validate and authorize multiple user-selected apps in one pass, marking onboarding complete.

        Every item goes through the exact same off-limits, URL, and risky-policy validation as ``add()``.
        Invalid or off-limits items are rejected individually and returned in ``errors``.
        """
        self._reload_if_needed()
        if len(items) > MAX_BATCH_SIZE:
            raise AppAuthError(f"Too many items in one batch ({len(items)}); maximum is {MAX_BATCH_SIZE}.")
        added: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        for raw in items:
            if not isinstance(raw, dict):
                errors.append({"target": str(raw), "error": "Expected an app object."})
                continue
            role = str(raw.get("role") or "").strip()
            kind = str(raw.get("kind") or "desktop").strip().lower()
            target = str(raw.get("target") or "").strip()
            label = str(raw.get("label") or target).strip()
            try:
                if kind == "desktop" and target and not raw.get("exact"):
                    target, auto_lbl = resolve_desktop_target(target)
                    label = label or auto_lbl
                entry = self.add(
                    role,
                    target,
                    kind=kind,  # type: ignore[arg-type]
                    label=label,
                    read=raw.get("read"),
                    write=raw.get("write"),
                    risky=raw.get("risky"),
                    notes=str(raw.get("notes") or ""),
                    enabled=_parse_bool(raw.get("enabled", True), default=True),
                )
                added.append(entry.to_dict())
            except AppAuthError as exc:
                errors.append({"role": role, "target": target, "error": str(exc)})
        if not added:
            self.mark_onboarded(True)
        return {"added": added, "errors": errors}

    @_saved_or_as_before
    def update(
        self,
        role: str,
        *,
        read: str | None = None,
        write: str | None = None,
        risky: str | None = None,
        enabled: bool | None = None,
        label: str | None = None,
        notes: str | None = None,
    ) -> AuthorizedApp:
        self._reload_if_needed()
        norm_role = normalize_role(role)
        with self._lock:
            entry = self.apps.get(norm_role)
            if entry is None:
                raise AppAuthError(f"No authorized app for role {norm_role!r}.")
            if read is not None:
                r = read.strip().lower()
                if r not in VALID_RW:
                    raise AppAuthError(f"Invalid read policy {read!r}. Choose allow, ask, or block.")
                entry.policy.read = r  # type: ignore[assignment]
            if write is not None:
                w = write.strip().lower()
                if w not in VALID_RW:
                    raise AppAuthError(f"Invalid write policy {write!r}. Choose allow, ask, or block.")
                entry.policy.write = w  # type: ignore[assignment]
            if risky is not None:
                rk = risky.strip().lower()
                if rk not in VALID_RISKY:
                    raise AppAuthError(
                        f"Invalid send/delete policy {risky!r}. Risky actions can only be 'ask' or 'block', never 'allow'."
                    )
                entry.policy.risky = rk  # type: ignore[assignment]
            if enabled is not None:
                entry.enabled = _parse_bool(enabled, default=entry.enabled)
            if label is not None:
                clean = sanitize_label(label)
                if clean:
                    check_target_allowed(entry.kind, entry.target, clean)
                    entry.label = clean
            if notes is not None:
                entry.notes = sanitize_label(notes, max_len=160)
            self.save()
            _write_audit("app_updated", role=entry.role, target=entry.target, enabled=entry.enabled, policy=entry.policy.to_dict())
            return copy.deepcopy(entry)

    @_saved_or_as_before
    def remove(self, role: str) -> AuthorizedApp:
        self._reload_if_needed()
        norm_role = normalize_role(role)
        with self._lock:
            removed = self.apps.pop(norm_role, None)
            if removed is None:
                raise AppAuthError(f"No authorized app for role {norm_role!r}.")
            if not self.apps and not self.explicit_mode:
                self.mode = "balanced"
            self.save()
            _write_audit("app_removed", role=removed.role, target=removed.target)
            return copy.deepcopy(removed)

    @_saved_or_as_before
    def clear(self) -> int:
        self._reload_if_needed()
        with self._lock:
            count = len(self.apps)
            self.apps.clear()
            if not self.explicit_mode:
                self.mode = "balanced"
            self.save()
            _write_audit("apps_cleared", count=count, mode=self.mode)
            return count

    # -------------------------------------------------------- matching & enforcement ---

    def match_desktop(self, exe: str, *, include_disabled: bool = False) -> list[AuthorizedApp]:
        """Return matching desktop authorizations for an executable/bundle ID."""
        self._reload_if_needed()
        low = (exe or "").strip().lower()
        if not low:
            return []
        with self._lock:
            hits: list[AuthorizedApp] = []
            for entry in self.apps.values():
                if entry.kind != "desktop":
                    continue
                if not include_disabled and not entry.enabled:
                    continue
                if any(_desktop_matches(t, low) for t in entry.all_targets()):
                    hits.append(copy.deepcopy(entry))
            return hits

    def match_web(self, url_or_host: str, *, include_disabled: bool = False) -> list[AuthorizedApp]:
        self._reload_if_needed()
        if not url_or_host:
            return []
        with self._lock:
            hits: list[AuthorizedApp] = []
            for entry in self.apps.values():
                if entry.kind != "web":
                    continue
                if not include_disabled and not entry.enabled:
                    continue
                if any(_web_host_matches(t, url_or_host) for t in entry.all_targets()):
                    hits.append(copy.deepcopy(entry))
            return hits

    def match_browser_window(self, exe: str, title: str, *, include_disabled: bool = False) -> list[AuthorizedApp]:
        """Match a browser window either by an explicit desktop browser rule OR an authorized web app whose tab is active."""
        hits = self.match_desktop(exe, include_disabled=include_disabled)
        low = (exe or "").strip().lower()
        if low in _BROWSER_EXES or low.removesuffix(".exe") in _BROWSER_EXES:
            self._reload_if_needed()
            with self._lock:
                for entry in self.apps.values():
                    if entry.kind != "web":
                        continue
                    if not include_disabled and not entry.enabled:
                        continue
                    if _browser_title_matches_web(entry, title):
                        hits.append(copy.deepcopy(entry))
        return hits

    def match_mcp(self, server_name: str, *, include_disabled: bool = False) -> list[AuthorizedApp]:
        self._reload_if_needed()
        low = (server_name or "").strip().lower()
        if not low:
            return []
        with self._lock:
            return [
                copy.deepcopy(entry)
                for entry in self.apps.values()
                if entry.kind == "mcp"
                and (include_disabled or entry.enabled)
                and entry.target.lower() == low
            ]

    def window_visible(self, exe: str, title: str = "") -> bool:
        """Whether ``computer_look()`` may expose this window to the model.

        In ``strict`` mode, ONLY windows belonging to enabled authorized desktop apps (or a browser
        displaying an authorized web app) are shown; all other windows are hidden for privacy.
        In ``balanced`` mode, all non-off-limits windows remain visible.
        """
        from swarm.tools import computer as _computer

        self._reload_if_needed()
        if _computer.off_limits(exe):
            return False
        if not self.is_strict():
            return True
        if self.match_browser_window(exe, title, include_disabled=False):
            return True
        return False

    def _combine_decision(self, entries: list[AuthorizedApp], action: Literal["read", "write", "risky"]) -> str:
        """Most restrictive decision wins if multiple roles reference the same binary (e.g. LibreOffice Calc + Writer)."""
        rank = {"block": 3, "ask": 2, "allow": 1}
        chosen = "allow"
        for entry in entries:
            val = getattr(entry.policy, action)
            if rank[val] > rank[chosen]:
                chosen = val
        return chosen

    def evaluate_computer(
        self,
        *,
        app_target: str,
        app_name: str,
        window_title: str = "",
        is_link: bool = False,
        is_open: bool = False,
        acts: bool = False,
        risky: bool = False,
    ) -> tuple[Literal["allow", "ask", "deny", "defer"], str]:
        """Evaluate an app action against the Authorized Apps registry.

        Returns ``("allow" | "ask" | "deny" | "defer", reason)``:
        - ``"defer"`` means no active registry rule decided it (balanced mode, unlisted app), so
          ``permissions.py`` falls through to its standard per-chat prompt logic.
        - ``"deny"`` / ``"allow"`` / ``"ask"`` are authoritative verdicts.
        """
        self._reload_if_needed()
        if not app_target:
            return "defer", ""

        # Immutable off-limits check (single source of truth: computer.off_limits)
        if not is_link:
            from swarm.tools import computer as _computer
            if reason := _computer.off_limits(app_target, name=app_name):
                return "deny", reason

        # Find matching enabled & disabled entries
        if is_link:
            enabled_hits = self.match_web(app_target, include_disabled=False)
            all_hits = self.match_web(app_target, include_disabled=True)
        else:
            enabled_hits = self.match_browser_window(app_target, window_title, include_disabled=False)
            all_hits = self.match_browser_window(app_target, window_title, include_disabled=True)

        # Explicitly paused/disabled app -> hard deny even in balanced or yolo mode!
        if not enabled_hits and all_hits:
            roles = ", ".join(h.role for h in all_hits)
            msg = f"{app_name or app_target} (role: {roles}) is currently paused in /apps. Enable it with `/apps enable {all_hits[0].role}`."
            _write_audit("app_denied", target=app_target, reason="paused", roles=roles)
            return "deny", msg

        if not enabled_hits:
            if self.is_strict():
                if self.load_error:
                    msg = f"Strict app allowlist blocked {app_name or app_target} because apps.json could not be loaded ({self.load_error})."
                    _write_audit("app_denied", target=app_target, reason="fail_closed")
                    return "deny", msg
                what = f"web app {app_target}" if is_link else (app_name or app_target)
                msg = (
                    f"{what} is not in your Authorized Apps list (strict allowlist mode). "
                    f"Authorize it first with `/apps add <role> {app_target}` or in the VS Code Authorized Apps panel."
                )
                _write_audit("app_denied", target=app_target, reason="strict_unlisted")
                return "deny", msg
            return "defer", ""

        roles_str = ", ".join(f"{h.role} ({h.label})" for h in enabled_hits)
        if risky:
            decision = self._combine_decision(enabled_hits, "risky")
            if decision == "block":
                msg = f"Risky actions (send/delete/pay) are blocked for {roles_str} in /apps."
                _write_audit("app_denied", target=app_target, reason="risky_blocked", roles=roles_str)
                return "deny", msg
            return "ask", f"Risky action requires confirmation for {roles_str}."

        if is_open:
            r_dec = self._combine_decision(enabled_hits, "read")
            w_dec = self._combine_decision(enabled_hits, "write")
            if r_dec == "block" and w_dec == "block":
                return "deny", f"Opening {roles_str} is blocked because both read and write are blocked in /apps."
            if r_dec == "allow" or w_dec == "allow":
                if not is_link and is_every_step_app(app_target):
                    return "ask", f"{app_name or app_target} can launch arbitrary programs, so every step requires confirmation."
                return "allow", f"Authorized in /apps ({roles_str}, open allowed)."
            return "ask", f"Your /apps policy requires confirmation to open {roles_str}."

        action: Literal["read", "write"] = "write" if acts else "read"
        decision = self._combine_decision(enabled_hits, action)
        if decision == "block":
            verb = "Writing/interacting with" if acts else "Reading"
            return "deny", f"{verb} {roles_str} is blocked by your /apps policy ({action}=block)."
        if decision == "ask":
            verb = "write/interact with" if acts else "read"
            return "ask", f"Your /apps policy requires confirmation to {verb} {roles_str}."
        # EVERY_STEP system apps (Explorer/Finder) always require per-step confirmation when acting
        if acts and not is_link and is_every_step_app(app_target):
            return "ask", f"{app_name or app_target} can launch arbitrary programs, so every step requires confirmation."
        return "allow", f"Authorized in /apps ({roles_str}, {action}=allow)."

    def evaluate_mcp(self, tool_name: str, args: dict[str, Any] | None = None) -> tuple[Literal["allow", "ask", "deny", "defer"], str, bool]:
        """Evaluate an MCP tool call (`<server>_<tool>`) if its server is bound in `/apps`.

        Returns ``(verdict, reason, risky)`` where ``"defer"`` means the server is not bound in `/apps`.
        """
        self._reload_if_needed()
        name = (tool_name or "").strip()
        if not name or "_" not in name:
            return "defer", "", False
        low = name.lower()
        with self._lock:
            all_hits = [
                copy.deepcopy(entry)
                for entry in self.apps.values()
                if entry.kind == "mcp" and low.startswith(entry.target.lower() + "_")
            ]
        if not all_hits:
            return "defer", "", False
        # Longest server target prefix owns the tool (e.g. `mail_admin` owns `mail_admin_list`, not `mail`).
        max_len = max(len(h.target) for h in all_hits)
        all_hits = [h for h in all_hits if len(h.target) == max_len]
        enabled_hits = [h for h in all_hits if h.enabled]
        if not enabled_hits:
            roles = ", ".join(h.role for h in all_hits)
            return "deny", f"MCP server for role {roles} is paused in /apps. Enable it with `/apps enable {all_hits[0].role}`.", False

        kind = _kind_of_mcp(name[max_len + 1:], args)
        roles_str = ", ".join(f"{h.role} ({h.label})" for h in enabled_hits)
        if kind == "risky":
            dec = self._combine_decision(enabled_hits, "risky")
            if dec == "block":
                return "deny", f"Risky MCP action `{tool_name}` is blocked for {roles_str} in /apps.", True
            return "ask", f"Risky MCP action `{tool_name}` requires confirmation for {roles_str}.", True
        action: Literal["read", "write"] = kind
        dec = self._combine_decision(enabled_hits, action)
        if dec == "block":
            return "deny", f"MCP action `{tool_name}` is blocked by your /apps policy for {roles_str} ({action}=block).", False
        if dec == "ask":
            return "ask", f"Your /apps policy requires confirmation for `{tool_name}` on {roles_str} ({action}=ask).", False
        return "allow", f"Authorized in /apps ({roles_str}, {action}=allow).", False

    def check_diagnostic(self, target_or_url: str, *, window_title: str = "") -> dict[str, Any]:
        """Dry-run policy audit for `/apps check` and the VS Code Policy Inspector."""
        self._reload_if_needed()
        raw = (target_or_url or "").strip()
        if not raw:
            msg = "Target cannot be empty. Provide an app name, executable, URL, or MCP tool."
            return {
                "target": "",
                "kind": "desktop",
                "mode": self.mode,
                "off_limits": False,
                "matched_roles": [],
                "read": {"verdict": "deny", "reason": msg},
                "write": {"verdict": "deny", "reason": msg},
                "risky": {"verdict": "deny", "reason": msg},
            }

        # Check unsafe URL scheme (javascript:, file:, data:, mailto:, etc.) first
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw) and not re.match(r"(?i)^https?://", raw):
            msg = f"Unsafe URL scheme in {raw!r}: only http:// and https:// are allowed."
            return {
                "target": raw,
                "kind": "web",
                "mode": self.mode,
                "off_limits": True,
                "matched_roles": [],
                "read": {"verdict": "deny", "reason": msg},
                "write": {"verdict": "deny", "reason": msg},
                "risky": {"verdict": "deny", "reason": msg},
            }

        # Detect web targets: explicit http(s)://, wildcard *.domain, bare domain with common TLD, or matching an authorized web entry
        is_web = looks_like_web(raw) or (not raw.lower().endswith(".exe") and bool(self.match_web(raw, include_disabled=True)))

        # Reject cloud metadata / backslash URLs cleanly even in check_diagnostic
        if is_web:
            try:
                _normalize_web_target(raw)
            except AppAuthError as exc:
                msg = str(exc)
                return {
                    "target": raw,
                    "kind": "web",
                    "mode": self.mode,
                    "off_limits": True,
                    "matched_roles": [],
                    "read": {"verdict": "deny", "reason": msg},
                    "write": {"verdict": "deny", "reason": msg},
                    "risky": {"verdict": "deny", "reason": msg},
                }

        # Try explicit off-limits check for desktop targets
        off_reason = "" if is_web else off_limits_reason(raw, raw)
        if off_reason:
            return {
                "target": raw,
                "kind": "desktop",
                "mode": self.mode,
                "off_limits": True,
                "matched_roles": [],
                "read": {"verdict": "deny", "reason": off_reason},
                "write": {"verdict": "deny", "reason": off_reason},
                "risky": {"verdict": "deny", "reason": off_reason},
            }

        if is_web:
            hits = self.match_web(raw, include_disabled=True)
        else:
            hits = self.match_browser_window(raw, window_title, include_disabled=True)
            if not hits:
                # 1. Exact MCP server name
                mcp_hits = self.match_mcp(raw, include_disabled=True)
                if mcp_hits:
                    enabled_mcp = [h for h in mcp_hits if h.enabled]
                    if not enabled_mcp:
                        why = f"MCP server for role {mcp_hits[0].role} is paused in /apps."
                        return {
                            "target": raw, "kind": "mcp", "mode": self.mode, "off_limits": False,
                            "matched_roles": [h.to_dict() for h in mcp_hits],
                            "read": {"verdict": "deny", "reason": why},
                            "write": {"verdict": "deny", "reason": why},
                            "risky": {"verdict": "deny", "reason": why},
                        }
                    return {
                        "target": raw,
                        "kind": "mcp",
                        "mode": self.mode,
                        "off_limits": False,
                        "matched_roles": [h.to_dict() for h in mcp_hits],
                        "read": {"verdict": self._combine_decision(enabled_mcp, "read"), "reason": f"Bound MCP connector for role '{enabled_mcp[0].role}'."},
                        "write": {"verdict": self._combine_decision(enabled_mcp, "write"), "reason": f"Bound MCP connector for role '{enabled_mcp[0].role}'."},
                        "risky": {"verdict": self._combine_decision(enabled_mcp, "risky"), "reason": f"Bound MCP connector for role '{enabled_mcp[0].role}'."},
                    }
                # 2. Specific MCP tool name (`<server>_<tool>`, e.g. `gmail_send_message`)
                mcp_v, mcp_why, mcp_risky = self.evaluate_mcp(raw)
                if mcp_v != "defer":
                    return {
                        "target": raw,
                        "kind": "mcp",
                        "mode": self.mode,
                        "off_limits": False,
                        "matched_roles": [],
                        "read": {"verdict": mcp_v, "reason": mcp_why},
                        "write": {"verdict": mcp_v, "reason": mcp_why},
                        "risky": {"verdict": mcp_v if mcp_risky else "ask", "reason": mcp_why},
                    }

        r_v, r_why = self.evaluate_computer(app_target=raw, app_name=raw, window_title=window_title, is_link=is_web, acts=False, risky=False)
        w_v, w_why = self.evaluate_computer(app_target=raw, app_name=raw, window_title=window_title, is_link=is_web, acts=True, risky=False)
        k_v, k_why = self.evaluate_computer(app_target=raw, app_name=raw, window_title=window_title, is_link=is_web, acts=True, risky=True)
        norm_v = lambda v: "ask (unlisted)" if v == "defer" else v  # noqa: E731
        return {
            "target": raw,
            "kind": "web" if is_web else "desktop",
            "mode": self.mode,
            "off_limits": False,
            "matched_roles": [h.to_dict() for h in hits],
            "read": {"verdict": norm_v(r_v), "reason": r_why or "Balanced mode: asks once per chat."},
            "write": {"verdict": norm_v(w_v), "reason": w_why or "Balanced mode: asks once per chat."},
            "risky": {"verdict": norm_v(k_v), "reason": k_why or "Always asks before sending, deleting, or paying."},
        }

    # -------------------------------------------------------- LLM prompt manifest ---

    def prompt_manifest(self) -> str:
        """Compact, prompt-injection-safe instructions block for the model. Empty when no apps & balanced."""
        self._reload_if_needed()
        with self._lock:
            enabled = [a for a in self.apps.values() if a.enabled]
            if not enabled and self.mode != "strict":
                return ""
            strict = self.mode == "strict"
            header = (
                "## Authorized apps (STRICT ALLOWLIST — use ONLY these)"
                if strict
                else "## Authorized apps (preferred bindings — use these first, do not guess)"
            )
            lines = [header]
            if not enabled:
                lines.append("- None authorized yet. Do not open or inspect desktop apps; tell the user which app/role to authorize with `/apps` (or the Authorized Apps panel in VS Code).")
                return "\n".join(lines)
            for app in sorted(enabled, key=lambda x: x.role):
                lbl = sanitize_label(app.label, max_len=60)
                tgt = sanitize_label(app.target, max_len=80)
                pol = f"read={app.policy.read}, write={app.policy.write}, send/delete={app.policy.risky}"
                if app.kind == "mcp":
                    lines.append(f"- {app.role} -> MCP server `{tgt}` ({lbl}; {pol}) — use this MCP server's tools instead of desktop UI")
                elif app.kind == "web":
                    lines.append(f"- {app.role} -> web `https://{tgt}` ({lbl}; {pol})")
                else:
                    lines.append(f"- {app.role} -> desktop `{lbl}` ({tgt}; {pol})")
            if strict:
                lines.append(
                    "Other windows are hidden by the user's strict allowlist. Never guess or try to open unlisted apps; "
                    "if a task requires an unlisted app, ask the user to authorize it in `/apps` (or the VS Code Authorized Apps panel)."
                )
            else:
                lines.append(
                    "Always use the bound app above for its role instead of guessing another app."
                )
            return "\n".join(lines)

    def describe(self) -> dict[str, Any]:
        self._reload_if_needed()
        with self._lock:
            return {
                "mode": self.mode,
                "strict": self.mode == "strict",
                "onboarded": self.onboarded,
                "needs_onboarding": (not self.onboarded) and (not self.apps) and (not self.load_error),
                "config_path": str(self.path),
                "load_error": self.load_error or self.odd,
                "failed_closed": bool(self.load_error),
                "apps": [a.to_dict() for a in sorted(self.apps.values(), key=lambda x: x.role)],
                "roles": [
                    {"id": rid, "title": meta["title"], "description": meta["description"], "default_policy": dict(meta["default_policy"])}
                    for rid, meta in PRESET_ROLES.items()
                ],
                "prompt_preview": self.prompt_manifest(),
            }


# ------------------------------------------------------------ installed app discovery ---

def scan_installed_apps(query: str = "", *, limit: int = 80, work_only: bool = False) -> list[dict[str, Any]]:
    """Cross-platform installed-app scan (Windows Start Menu, macOS /Applications, Linux .desktop).

    Filters out all off-limits apps (terminals, code editors, password managers, security tools),
    resolves each executable/bundle ID safely, and attaches suggested roles.
    """
    from swarm.tools import computer as _computer

    if not _computer.supported():
        return []
    scr = _computer.screen()
    try:
        raw_apps = scr.do("apps")
    except Exception:
        return []

    q = (query or "").strip().lower()
    seen: set[str] = set()
    # Filter & prioritize work-role apps BEFORE calling program_of() or applying limit,
    # so machines with 300-1000+ installed apps never cut off Outlook/Excel/Word/Slack/Zoom.
    candidates: list[tuple[bool, str, Any]] = []
    for app in raw_apps:
        name = sanitize_label(getattr(app, "name", ""))
        if not name:
            continue
        if q and q not in name.lower():
            continue
        if off_limits_reason("", name):
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        is_work_hint = any(pat.search(name) for _, pat in _ROLE_HINTS)
        if work_only and not is_work_hint:
            continue
        candidates.append((is_work_hint, name, app))

    candidates.sort(key=lambda item: (not item[0], item[1].lower()))

    # Batch-resolve programs in ONE worker-thread call on real Screen instances (10x faster on Windows COM).
    batch_exes: dict[str, str] | None = None
    if getattr(scr, "_work", None) is not None and candidates:
        # Take a small buffer above limit in case a few candidates resolve to off-limits exes.
        probe_slice = [app for _, _, app in candidates[: max(limit + 20, 40)]]
        try:
            got = scr.do("programs_of", probe_slice)
            if isinstance(got, dict):
                batch_exes = got
        except Exception:
            batch_exes = None

    results: list[dict[str, Any]] = []
    reg = registry()

    for _, name, app in candidates:
        app_id = getattr(app, "id", "")
        if batch_exes is not None and app_id in batch_exes:
            exe = str(batch_exes[app_id] or "").strip().lower()
        else:
            exe = ""
            try:
                exe = str(scr.do("program_of", app) or "").strip().lower()
            except Exception:
                exe = ""
        if exe and off_limits_reason(exe, name):
            continue
        target = exe or f"app-{slugify_role(name)}"
        suggested = suggest_role(name, exe)
        authorized_roles = [h.role for h in reg.match_desktop(exe, include_disabled=True)] if exe else []
        results.append({
            "name": name,
            "target": target,
            "resolved": bool(exe),
            "suggested_role": suggested,
            "preset": suggested in PRESET_ROLES,
            "every_step": is_every_step_app(exe) if exe else False,
            "authorized_roles": authorized_roles,
        })
        if len(results) >= limit:
            break

    # Sort: preset-matched productivity apps first, then alphabetical
    results.sort(key=lambda r: (not r["preset"], r["name"].lower()))
    return results


def resolve_desktop_target(name_or_target: str) -> tuple[str, str]:
    """Resolve a user-typed app name (e.g. 'Outlook' or 'Microsoft Excel') to (target_exe, display_label).

    If it already looks like an explicit executable/bundle ID (e.g. ``olk.exe``, ``com.microsoft.excel``)
    or scanning is unavailable, validates and returns it directly.
    """
    raw = (name_or_target or "").strip()
    if not raw:
        raise AppAuthError("App name or target cannot be empty.")

    # Direct executable / bundle ID?
    looks_like_id = raw.lower().endswith(".exe") or raw.lower().startswith(("com.", "org.", "net.", "io.", "md.", "ru."))
    if not looks_like_id:
        from swarm.tools import computer as _computer
        if _computer.supported():
            try:
                app = _computer.installed(raw)
                exe = str(_computer.screen().do("program_of", app) or "").strip().lower()
                if exe:
                    return _normalize_desktop_target(exe), sanitize_label(app.name)
            except Exception:
                pass

    # Fallback: treat as explicit executable / process name
    norm = _normalize_desktop_target(raw)
    label = sanitize_label(raw.removesuffix(".exe").replace(".", " ").title() if looks_like_id and "." not in raw.removesuffix(".exe") else raw)
    return norm, label or norm


# ------------------------------------------------------------ smart discovery & OS defaults ---

_PROGID_HINTS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"(?i)outlook|olk|microsoft\.windowscommunicationsapps"), ("olk.exe", "outlook.exe", "hxoutlook.exe", "com.microsoft.outlook")),
    (re.compile(r"(?i)thunderbird"), ("thunderbird.exe", "thunderbird", "org.mozilla.thunderbird")),
    (re.compile(r"(?i)apple\.mail"), ("com.apple.mail",)),
    (re.compile(r"(?i)excel"), ("excel.exe", "com.microsoft.excel")),
    (re.compile(r"(?i)word\.document|winword"), ("winword.exe", "com.microsoft.word")),
    (re.compile(r"(?i)powerpoint"), ("powerpnt.exe", "com.microsoft.powerpoint")),
    (re.compile(r"(?i)libreoffice|soffice|calc|writer|impress"), ("soffice.bin", "soffice.exe", "scalc.exe", "swriter.exe", "org.libreoffice.script")),
    (re.compile(r"(?i)chrome"), ("chrome.exe", "google-chrome", "com.google.chrome")),
    (re.compile(r"(?i)msedge|edgehtm|microsoft\.edge"), ("msedge.exe", "microsoft-edge", "com.microsoft.edgemac")),
    (re.compile(r"(?i)firefox"), ("firefox.exe", "firefox", "org.mozilla.firefox")),
    (re.compile(r"(?i)brave"), ("brave.exe", "brave-browser", "com.brave.browser")),
    (re.compile(r"(?i)safari"), ("safari", "com.apple.safari")),
    (re.compile(r"(?i)acrobat|adobe\.pdf"), ("acrobat.exe", "acrord32.exe", "com.adobe.reader")),
    (re.compile(r"(?i)apple\.preview"), ("com.apple.preview",)),
    (re.compile(r"(?i)evince"), ("evince", "org.gnome.evince")),
    (re.compile(r"(?i)okular"), ("okular",)),
)


def _tokens_from_handler(handler_id: str) -> set[str]:
    low = (handler_id or "").strip().lower()
    if not low:
        return set()
    out: set[str] = {low}
    if low.endswith(".desktop"):
        stem = low[:-8]
        out.add(stem)
        if "." in stem:
            out.add(stem.rsplit(".", 1)[-1])
    for pat, exes in _PROGID_HINTS:
        if pat.search(low):
            out.update(exes)
    return out


def _win_userchoice(subkey: str) -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
            val, _ = winreg.QueryValueEx(key, "ProgId")
            return str(val or "").strip()
    except OSError:
        return ""


def _mac_launchservices_defaults() -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    plist_path = Path.home() / "Library" / "Preferences" / "com.apple.LaunchServices" / "com.apple.launchservices.secure.plist"
    if not plist_path.is_file():
        return out
    try:
        data = plistlib.loads(plist_path.read_bytes())
    except Exception:
        return out
    handlers = data.get("LSHandlers") if isinstance(data, dict) else None
    if not isinstance(handlers, list):
        return out
    for entry in handlers:
        if not isinstance(entry, dict):
            continue
        bundle = str(entry.get("LSHandlerRoleAll") or entry.get("LSHandlerRoleViewer") or "").strip().lower()
        if not bundle:
            continue
        scheme = str(entry.get("LSHandlerURLScheme") or "").lower()
        ctype = str(entry.get("LSHandlerContentType") or "").lower()
        if scheme == "mailto":
            out.setdefault("mail", set()).update(_tokens_from_handler(bundle))
        elif "spreadsheet" in ctype or "excel" in ctype or "xlsx" in ctype:
            out.setdefault("spreadsheet", set()).update(_tokens_from_handler(bundle))
        elif "wordprocessing" in ctype or "docx" in ctype or "word" in ctype:
            out.setdefault("docs", set()).update(_tokens_from_handler(bundle))
        elif "presentation" in ctype or "powerpoint" in ctype:
            out.setdefault("slides", set()).update(_tokens_from_handler(bundle))
        elif ctype == "com.adobe.pdf":
            out.setdefault("pdf", set()).update(_tokens_from_handler(bundle))
    return out


_ALLOWED_XDG_MIMES = frozenset({
    "x-scheme-handler/mailto",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/pdf",
})


def _linux_xdg_default(mime: str) -> str:
    if mime not in _ALLOWED_XDG_MIMES:
        return ""
    xdg = shutil.which("xdg-mime")
    if not xdg:
        return ""
    try:
        proc = subprocess.run(  # noqa: S603 - resolved absolute binary + static allowlisted MIME
            [xdg, "query", "default", mime],
            capture_output=True, text=True, timeout=1.5, stdin=subprocess.DEVNULL,
        )
        return (proc.stdout or "").strip() if proc.returncode == 0 else ""
    except OSError:
        return ""
    except subprocess.SubprocessError:
        return ""


def detect_os_defaults() -> dict[str, set[str]]:
    """Detect the user's OS-configured default apps for mail, spreadsheets, docs, slides, and PDF (100% local)."""
    defaults: dict[str, set[str]] = {}
    try:
        if sys.platform == "win32":
            probes = (
                ("mail", r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\mailto\UserChoice"),
                ("spreadsheet", r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.xlsx\UserChoice"),
                ("docs", r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.docx\UserChoice"),
                ("slides", r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.pptx\UserChoice"),
                ("pdf", r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.pdf\UserChoice"),
            )
            for role, subkey in probes:
                if prog := _win_userchoice(subkey):
                    defaults.setdefault(role, set()).update(_tokens_from_handler(prog))
        elif sys.platform == "darwin":
            defaults.update(_mac_launchservices_defaults())
        else:
            probes = (
                ("mail", "x-scheme-handler/mailto"),
                ("spreadsheet", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                ("docs", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
                ("slides", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
                ("pdf", "application/pdf"),
            )
            for role, mime in probes:
                if desktop := _linux_xdg_default(mime):
                    defaults.setdefault(role, set()).update(_tokens_from_handler(desktop))
    except Exception:
        pass
    return defaults


def detect_running_exes() -> set[str]:
    """Return lowercase executable/bundle IDs of currently open non-off-limits desktop windows."""
    from swarm.tools import computer as _computer

    if not _computer.supported():
        return set()
    try:
        wins = _computer.screen().do("windows")
    except Exception:
        return set()
    out: set[str] = set()
    for w in wins:
        exe = str(getattr(w, "exe", "") or "").strip().lower()
        if exe and not off_limits_reason(exe, str(getattr(w, "app", "") or "")):
            out.add(exe)
    return out


_WORK_ROLE_PRIORITY = ("mail", "spreadsheet", "docs", "chat", "calendar", "notes", "slides", "pdf", "design", "finance")


def _matches_any(target: str, pool: set[str]) -> bool:
    low = (target or "").strip().lower()
    if not low or not pool:
        return False
    if low in pool or low.removesuffix(".exe") in pool:
        return True
    return any(_desktop_matches(low, item) for item in pool)


def suggest_apps(*, mcp_servers: list[dict[str, Any]] | None = None, limit: int = 8) -> dict[str, Any]:
    """Build a curated, privacy-safe list of recommended apps detected locally on this computer.

    Combines:
    1. Configured MCP servers (preferred API connectors)
    2. Installed desktop work apps matching ``PRESET_ROLES`` (never games/updaters/off-limits)
    3. Boosts apps that match OS default handlers (mailto/.xlsx/.docx/.pptx/.pdf) or are running now
    4. Deduplicates to the best pick per role so the onboarding popup stays crisp (max ``limit`` items)
    """
    reg = registry()
    defaults = detect_os_defaults()
    running = detect_running_exes()
    candidates: list[dict[str, Any]] = []
    seen_targets: set[tuple[str, str]] = set()

    # 1. Configured MCP servers (API-first connectors)
    for srv in (mcp_servers or []):
        name = sanitize_label(str(srv.get("name") or ""))
        if not name:
            continue
        role = suggest_role(name, name)
        already = bool(reg.match_mcp(name, include_disabled=True))
        pol = dict(PRESET_ROLES.get(role, {}).get("default_policy") or {"read": "allow", "write": "allow", "risky": "ask"})
        key = ("mcp", name.lower())
        if key in seen_targets:
            continue
        seen_targets.add(key)
        candidates.append({
            "role": role,
            "kind": "mcp",
            "target": name,
            "label": name,
            "exact": True,
            "is_default": False,
            "is_running": str(srv.get("status") or "").lower() == "online",
            "already_authorized": already,
            "recommended": not already,
            "reason": "Configured MCP connector (preferred over UI clicking)",
            "default_policy": pol,
            "_score": (120 if not already else 10) + (15 if str(srv.get("status") or "").lower() == "online" else 0),
        })

    # 2. Installed desktop apps filtered strictly to high-value work roles (only resolves work-hinted apps)
    scanned = scan_installed_apps("", limit=150, work_only=True)
    has_desktop_mail = False
    for item in scanned:
        role = item["suggested_role"]
        if role not in _WORK_ROLE_PRIORITY:
            continue
        if item.get("every_step"):
            continue
        target = item["target"]
        if not item.get("resolved"):
            continue
        if role == "mail":
            has_desktop_mail = True
        is_def = _matches_any(target, defaults.get(role, set()))
        is_run = _matches_any(target, running)
        already = bool(item.get("authorized_roles"))
        pol = dict(PRESET_ROLES[role]["default_policy"])
        reasons: list[str] = []
        if is_def:
            reasons.append(f"System default for {PRESET_ROLES[role]['title']}")
        if is_run:
            reasons.append("Running now")
        if not reasons:
            reasons.append(f"Installed {PRESET_ROLES[role]['title'].lower()} app")
        score = (
            (100 if is_def else 0)
            + (45 if is_run else 0)
            + (20 - _WORK_ROLE_PRIORITY.index(role))
            - (60 if already else 0)
        )
        key = ("desktop", target.lower())
        if key in seen_targets:
            continue
        seen_targets.add(key)
        candidates.append({
            "role": role,
            "kind": "desktop",
            "target": target,
            "label": item["name"],
            "exact": True,
            "is_default": is_def,
            "is_running": is_run,
            "already_authorized": already,
            "recommended": (not already) and (is_def or is_run or role in ("mail", "spreadsheet", "docs")),
            "reason": " · ".join(reasons),
            "default_policy": pol,
            "_score": score,
        })

    # 3. Smart webmail fallback: if the OS default mailto handler is a browser and no desktop mail app was found
    mail_defaults = defaults.get("mail", set())
    if not has_desktop_mail and (mail_defaults & _BROWSER_EXES):
        already_web = bool(reg.match_web("mail.google.com", include_disabled=True))
        candidates.append({
            "role": "mail",
            "kind": "web",
            "target": "mail.google.com",
            "label": "Gmail (Web)",
            "exact": True,
            "is_default": True,
            "is_running": False,
            "already_authorized": already_web,
            "recommended": not already_web,
            "reason": "Your system opens mail links in the browser",
            "default_policy": dict(PRESET_ROLES["mail"]["default_policy"]),
            "_score": 75 if not already_web else 5,
        })

    # Rank and keep at most 1 best pick per role (2 for chat/notes if multiple running), capped to `limit`
    candidates.sort(key=lambda c: (-c["_score"], c["label"].lower()))
    picked: list[dict[str, Any]] = []
    role_counts: dict[str, int] = {}
    for cand in candidates:
        r = cand["role"]
        has_mcp_for_role = any(p["role"] == r and p["kind"] == "mcp" for p in picked)
        cap = 2 if (cand["kind"] == "mcp" or (cand.get("is_default") and has_mcp_for_role)) else 1
        if role_counts.get(r, 0) >= cap:
            continue
        role_counts[r] = role_counts.get(r, 0) + 1
        clean = {k: v for k, v in cand.items() if k != "_score"}
        picked.append(clean)
        if len(picked) >= limit:
            break

    return {
        "suggestions": picked,
        "total_scanned": len(scanned),
        "platform": sys.platform,
    }


# Global singleton registry
_REGISTRY = AppRegistry()


def registry() -> AppRegistry:
    return _REGISTRY
