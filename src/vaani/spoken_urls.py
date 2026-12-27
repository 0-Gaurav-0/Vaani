"""Turn spoken web and email addresses into written ones.

"open sales handy dot com slash pricing" -> "open saleshandy.com/pricing".
Names are matched against sites the user has visited (the local browser
catalog). Endings that are also words ("in", "app", "me") need more evidence,
so "put a dot in the corner" stays as it is.
"""
from __future__ import annotations

import difflib
import re
import sqlite3
from collections.abc import Collection
from functools import lru_cache
from pathlib import Path

_ENDING = r"(?:com|co|io|in|ai|org|net|dev|app|me|sh|so|xyz|email|gov|edu)"
_WORDLIKE = frozenset("in app me so net dev email".split())
_LEAD_WORDS = frozenset("open visit check website site url link domain browse www to at".split())
# Never part of a site name.
_STOP = frozenset(
    "the a an and or for to of on in is it at my our your this that like with from about both add "
    "have use i we you go open visit check see domain website url link site only get www".split()
)
_ADDRESS = re.compile(
    rf"(?P<before>(?:[A-Za-z0-9-]+\s+){{0,3}}[A-Za-z0-9-]+)(?:\s+dot\s+|\s*\.)"
    rf"(?P<ending>{_ENDING}(?:(?:\s+dot\s+|\.){_ENDING})?)\b"
    r"(?P<path>(?:\s*(?:/|\bslash\b)\s*[A-Za-z0-9_-]+(?:\s+(?:dash|hyphen|underscore)\s+[A-Za-z0-9_-]+)*)*)",
    re.I,
)
_LONE_ENDING = re.compile(r"(?<!\w)dot\s+(com|co|io|ai|org|xyz)\b", re.I)
_AT_THE_RATE = re.compile(rf"\bat the rate(?: of)?\b(?=.{{1,40}}?dot\s+{_ENDING}\b)", re.I)
_HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+")


@lru_cache(maxsize=1)
def _read_hosts(path: Path, _modified: int) -> frozenset[str]:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.2)
    try:
        rows = connection.execute("SELECT DISTINCT host FROM entries").fetchall()
    finally:
        connection.close()
    hosts = {str(host or "").lower().removeprefix("www.") for (host,) in rows}
    return frozenset(h for h in hosts if _HOST.fullmatch(h))


def known_hosts() -> frozenset[str]:
    """Sites in the browser catalog; empty when there is no catalog."""
    from .history_catalog import default_catalog_path

    try:
        path = default_catalog_path()
        return _read_hosts(path, path.stat().st_mtime_ns)
    except (OSError, sqlite3.Error):
        return frozenset()


@lru_cache(maxsize=1)
def _dictionary() -> frozenset[str]:
    try:
        words = Path("/usr/share/dict/words").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return frozenset()
    return frozenset(w.strip().lower() for w in words.splitlines())


def _ordinary_word(word: str) -> bool:
    return word in _dictionary() or not _dictionary()


def _match_host(words: list[str], ending: str, hosts: Collection[str]) -> tuple[int, str, bool] | None:
    """(words used, site name, exact) for the best known host."""
    best: tuple[float, int, str] | None = None
    names = {h[: -len(ending) - 1].split(".")[-1] for h in hosts if h.endswith("." + ending)}
    for count in range(min(3, len(words)), 0, -1):
        if words[-count].lower() in _STOP:
            continue
        spoken = "".join(words[-count:]).lower()
        for name in names:
            ratio = difflib.SequenceMatcher(None, spoken, name).ratio()
            close = ratio == 1 or (ratio >= 0.84 and len(name) >= 6)
            if close and (best is None or ratio > best[0]):
                best = (ratio, count, name)
    return (best[1], best[2], best[0] == 1) if best else None


def _write_path(spoken: str) -> str:
    path = re.sub(r"\s*(?:/|\bslash\b)\s*", "/", spoken, flags=re.I)
    path = re.sub(r"\s+(?:dash|hyphen)\s+", "-", path, flags=re.I)
    return re.sub(r"\s+underscore\s+", "_", path, flags=re.I)


def format_spoken_urls(text: str, hosts: Collection[str] | None = None) -> str:
    if not re.search(r"\bdot\b|\.\s*[a-z]{2,5}\b", text, re.I):
        return text
    hosts = known_hosts() if hosts is None else hosts

    def write(match: re.Match[str]) -> str:
        words = match["before"].split()
        ending = re.sub(r"\s+dot\s+", ".", match["ending"], flags=re.I).lower()
        has_path = bool(match["path"].strip())
        spoken = has_path or re.search(r"\sdot\s", match[0], re.I)
        known = _match_host(words, ending, hosts)
        if not spoken:
            # Already written: only close a gap inside a known name ("sales handy.com").
            glued = match[0][len(match["before"]) :].lower() == "." + ending
            if not (glued and known and known[2] and known[0] > 1):
                return match[0]
        if known:
            count, name = known[0], known[1]
        else:
            count, name = 1, words[-1].lower()
            sure = has_path or (len(words) > 1 and words[-2].lower() in _LEAD_WORDS)
            # "we only include dot com": the word before is not a site name.
            if name in _STOP or (not sure and (ending in _WORDLIKE or _ordinary_word(name))):
                return match[0]
        rest = words[:-count]
        address = f"{name}.{ending}{_write_path(match['path'])}"
        if rest and rest[-1].lower() == "www":
            rest.pop()
            address = "www." + address
        if len(rest) >= 2 and rest[-1].lower() == "at" and not has_path and rest[-2].lower() not in _STOP:
            user = rest[-2].lower()
            return " ".join([*rest[:-2], f"{user}@{address}"])
        return " ".join([*rest, address])

    text = re.sub(r"\bwww\s+dot\s+", "www ", text, flags=re.I)
    text = _AT_THE_RATE.sub("at", text)
    return _LONE_ENDING.sub(lambda m: "." + m[1].lower(), _ADDRESS.sub(write, text))
