"""Built-in web research tools (`web_search` and `web_fetch`) — stdlib-only, guardrail-protected.

`web_search(query, max_results=5)`:
  - Automatically uses `TAVILY_API_KEY`, `BRAVE_API_KEY`, or `EXA_API_KEY` if configured in `.env`.
  - Falls back to zero-key DuckDuckGo HTML search out of the box.

`web_fetch(url, max_chars=12000)`:
  - Validates URL through `SSRFGuard` (blocks cloud metadata / link-local IPs).
  - Fetches HTML/JSON/text cleanly and strips scripts/styles/tags into readable plain text.
  - Both tools are classified as untrusted outputs in `GuardrailEngine` so indirect prompt
    injection in web pages is automatically quarantined.
"""

from __future__ import annotations

import html
import json
import os
import re
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Any

from swarm.security.guardrails import SSRFGuard, safe_urlopen

USER_AGENT = "swax/0.1 (+https://github.com/OTE22/swax)"
MAX_FETCH_BYTES = 1_500_000
DEFAULT_FETCH_CHARS = 12_000


class _ReadableHTMLParser(HTMLParser):
    """Lightweight stdlib HTML -> readable text extractor (skips script/style/noscript/svg)."""

    SKIP_TAGS = {"script", "style", "noscript", "svg", "head"}
    BLOCK_TAGS = {"p", "div", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "br", "pre", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._title_in = False
        self.title = ""
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "title":
            self._title_in = True
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and t in self.BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._title_in = False
        if t in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and t in self.BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._title_in:
            self.title += data
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [re.sub(r"[ \t]+", " ", l).strip() for l in raw.splitlines()]
        compact: list[str] = []
        blank = False
        for l in lines:
            if not l:
                if not blank and compact:
                    compact.append("")
                blank = True
            else:
                compact.append(l)
                blank = False
        return "\n".join(compact).strip()


def html_to_text(raw_html: str) -> tuple[str, str]:
    """Convert raw HTML into `(title, clean_text)`."""
    parser = _ReadableHTMLParser()
    parser.feed(raw_html)
    parser.close()
    return parser.title.strip(), parser.get_text()


def _http_get_json(url: str, *, headers: dict[str, str] | None = None,
                   body: dict[str, Any] | None = None, timeout: float = 15.0) -> Any:
    hdrs = {"User-Agent": USER_AGENT, **(headers or {})}
    data = None
    method = "GET"
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
        method = "POST"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read(MAX_FETCH_BYTES).decode("utf-8", errors="replace"))


def _format_results(query: str, provider: str, items: list[dict[str, str]]) -> str:
    if not items:
        return f"No web results found for {query!r} (provider: {provider})."
    lines = [f"Web search ({provider}) for {query!r} — {len(items)} result(s):"]
    for i, it in enumerate(items, 1):
        title = (it.get("title") or "(untitled)").strip()
        url = (it.get("url") or "").strip()
        snippet = " ".join((it.get("snippet") or "").split())[:240]
        lines.append(f"{i}. {title}\n   {url}" + (f"\n   {snippet}" if snippet else ""))
    return "\n".join(lines)


def _search_tavily(query: str, max_results: int, api_key: str) -> list[dict[str, str]]:
    data = _http_get_json(
        "https://api.tavily.com/search",
        body={"api_key": api_key, "query": query, "max_results": max_results},
    )
    return [
        {"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("content", "")}
        for r in (data.get("results") or [])[:max_results]
    ]


def _search_brave(query: str, max_results: int, api_key: str) -> list[dict[str, str]]:
    qs = urllib.parse.urlencode({"q": query, "count": max_results})
    data = _http_get_json(
        f"https://api.search.brave.com/res/v1/web/search?{qs}",
        headers={"X-Subscription-Token": api_key, "Accept": "application/json"},
    )
    results = (data.get("web") or {}).get("results") or []
    return [
        {"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("description", "")}
        for r in results[:max_results]
    ]


def _search_exa(query: str, max_results: int, api_key: str) -> list[dict[str, str]]:
    data = _http_get_json(
        "https://api.exa.ai/search",
        headers={"x-api-key": api_key},
        body={"query": query, "numResults": max_results},
    )
    return [
        {"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("text", "")}
        for r in (data.get("results") or [])[:max_results]
    ]


_DDG_LINK_RE = re.compile(
    r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_DDG_SNIP_RE = re.compile(
    r'class="result__snippet"[^>]*>(.*?)</(?:a|div|span)>',
    re.IGNORECASE | re.DOTALL,
)
_TAG_RE = re.compile(r"<[^>]+>")


def parse_ddg_html(raw_html: str, max_results: int = 5) -> list[dict[str, str]]:
    links = _DDG_LINK_RE.findall(raw_html)
    snips = _DDG_SNIP_RE.findall(raw_html)
    items: list[dict[str, str]] = []
    for idx, (href, raw_title) in enumerate(links[:max_results]):
        url = html.unescape(href)
        if "uddg=" in url:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            if qs.get("uddg"):
                url = qs["uddg"][0]
        title = html.unescape(_TAG_RE.sub("", raw_title)).strip()
        snippet = html.unescape(_TAG_RE.sub("", snips[idx])).strip() if idx < len(snips) else ""
        items.append({"title": title, "url": url, "snippet": snippet})
    return items


class SearchRefused(Exception):
    """The search engine wants a person to solve a puzzle. swax does not get around that."""


REFUSED_START = "Error: DuckDuckGo did not search:"
REFUSED = (REFUSED_START + " it asks for a check that only a person can do. This does not mean that there are no results. "
           "Don't search again in this turn: read a page you know with web_fetch, or answer from what you know and say so. "
           "These answer programs, with web_fetch: https://en.wikipedia.org/w/api.php?action=query&list=search&format=json&srsearch=WORDS, https://hn.algolia.com/api/v1/search?query=WORDS, "
           "https://api.stackexchange.com/2.3/search/advanced?site=stackoverflow&q=WORDS, https://api.github.com/search/repositories?q=WORDS, https://pypi.org/pypi/NAME/json, "
           "https://registry.npmjs.org/-/v1/search?text=WORDS. More in the skill web-research. "
           "Tell the user once how to make searching reliable: a free key of Tavily, Brave or Exa, saved as TAVILY_API_KEY, BRAVE_API_KEY or EXA_API_KEY in {env}.")


REFUSED_CARD = ("DuckDuckGo wants a check that only a person can do, so it gave swax no results. Nothing is broken.\n"
                "A free key of Tavily, Brave or Exa makes searching reliable: save it as TAVILY_API_KEY, BRAVE_API_KEY or EXA_API_KEY in {env}")


def for_person(result: str) -> str:
    """What the card of a tool shows. The model gets more: where it can still look."""
    if not result.startswith(REFUSED_START):
        return result
    from swarm import paths
    return REFUSED_CARD.format(env=paths.swax_home() / ".env")


_WEB = r"web|internet|online|google|bing|brave|tavily|exa|duckduckgo|ddg|serp|perplexity|searx|kagi"
_SEARCHES = re.compile(rf"(?:^|[_\W])(?:{_WEB})[a-z]*[_\W]*search|search[a-z]*[_\W]+(?:the[_\W]+)?(?:{_WEB})", re.I)


def searched_for(tool: str, args: dict[str, Any]) -> str:
    """The words of a search of the web, whichever way it goes: swax's own, that of an MCP server, or the address of a search page."""
    if _SEARCHES.search(tool):
        return next((str(args[k]) for k in ("query", "q", "search_query", "search_term", "keywords", "objective") if isinstance(args.get(k), str)), "")
    address = str(args.get({"web_fetch": "url", "computer_open": "name", "http_request": "url"}.get(tool, "")) or "")
    try:
        at = urllib.parse.urlsplit(address)
        asked = urllib.parse.parse_qs(at.query)
    except ValueError:
        return ""
    if at.scheme not in ("http", "https") or not re.search(rf"search|results|{_WEB}|yahoo|ecosia|startpage|qwant|yandex|baidu", at.netloc + at.path, re.I):
        return ""
    return next((asked[k][0] for k in ("q", "query", "search_query", "p", "text", "wd") if k in asked), "")


OLD_YEAR_START = "Not searched yet:"


def _years(text: str) -> set[int]:
    return {int(y) for y in re.findall(r"(?<![\w.-])\d{4}(?![\w-])", text) if 1990 <= int(y) <= 2100}


def old_year(query: str, known: str, year: int) -> str:
    """What to tell a model that searches with a year from its training; "" when the search is fine. `known`: what the user wrote and what
    was read, where such a year may come from. It looks at no words, so it is the same in every language and for every model.
    Nemotron 3 Ultra did so in 21 of 21 searches, although the date stood in front of it."""
    years = _years(query)
    if not years or max(years) >= year - 1 or years & _years(known):
        return ""
    return (f"{OLD_YEAR_START} it is {year} now, and this asks for {' and '.join(map(str, sorted(years)))}, which nobody mentioned. What you remember as the newest is old. "
            f"If this is about how things are now, search again without a year or with {year}, and without names of products from your memory. "
            "If you do mean the old year, send the same search again.")


def _search_ddg(query: str, max_results: int) -> list[dict[str, str]]:
    qs = urllib.parse.urlencode({"q": query})
    req = urllib.request.Request(
        f"https://html.duckduckgo.com/html/?{qs}",
        headers={"User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=15.0) as resp:
        raw = resp.read(MAX_FETCH_BYTES).decode("utf-8", errors="replace")
    found = parse_ddg_html(raw, max_results=max_results)
    if not found and re.search(r"anomaly\.js|challenge-form|anomaly-modal", raw):
        raise SearchRefused
    return found


def web_search(query: str, max_results: int = 5) -> str:
    """Search the web for documentation, errors, or references (Tavily/Brave/Exa if key set, else DuckDuckGo)."""
    q = (query or "").strip()
    if not q:
        return "Error: search query cannot be empty."
    limit = max(1, min(int(max_results), 10))

    if key := os.environ.get("TAVILY_API_KEY", "").strip():
        return _format_results(q, "tavily", _search_tavily(q, limit, key))
    if key := os.environ.get("BRAVE_API_KEY", "").strip():
        return _format_results(q, "brave", _search_brave(q, limit, key))
    if key := os.environ.get("EXA_API_KEY", "").strip():
        return _format_results(q, "exa", _search_exa(q, limit, key))
    try:
        return _format_results(q, "duckduckgo", _search_ddg(q, limit))
    except SearchRefused:
        from swarm import paths
        return REFUSED.format(env=paths.swax_home() / ".env")


def web_fetch(url: str, max_chars: int = DEFAULT_FETCH_CHARS, timeout: int = 15) -> str:
    """Fetch a web page (HTML/JSON/text) and return clean readable text. Protected by SSRFGuard."""
    target = (url or "").strip()
    ok, reason = SSRFGuard.check_url(target)
    if not ok:
        return f"Error: {reason}"

    req = urllib.request.Request(target, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/json,text/plain,*/*"})
    with safe_urlopen(req, timeout=max(1, min(int(timeout), 60))) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        data = resp.read(MAX_FETCH_BYTES)
        try:
            raw = data.decode(resp.headers.get_content_charset() or "utf-8", errors="replace")
        except LookupError:             # a charset Python doesn't know
            raw = data.decode("utf-8", errors="replace")

    limit = max(500, min(int(max_chars), 50_000))
    if "html" in ctype or raw.lstrip().lower().startswith(("<!doctype", "<html")):
        title, text = html_to_text(raw)
        header = f"# {title}\nURL: {target}\n\n" if title else f"URL: {target}\n\n"
        body = header + text
    else:
        body = f"URL: {target}\n\n{raw.strip()}"

    if len(body) > limit:
        body = body[:limit] + f"\n… [truncated at {limit} chars]"
    return body
