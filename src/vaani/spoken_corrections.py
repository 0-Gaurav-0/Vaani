"""Apply explicit spoken repairs to stitched dictation without a model request."""
from __future__ import annotations

import re
from collections.abc import Iterator

_SEP = r"[\s,.;:!?—–-]+"
_INTRO = r"[\s,;:—–-]*"
_DENIAL = r"i\s+(?:don['’]t|didn['’]t|do\s+not|did\s+not)\s+mean\s+(?:that|it)\b"
_MEANT = rf"i\s+(?:meant|mean)\b{_INTRO}"
_INSTEAD = rf"instead\b{_INTRO}"
_REJECT = r"(?:\boh[,\s]+no(?:[,\s]+no)*|\bno(?:[,\s]+no)+|(?<=[,.;!?—–])\s*no)"
_CUE = re.compile(
    rf"""
    (?P<restart>
        {_REJECT}{_SEP}(?:{_DENIAL}{_SEP})?(?:{_INSTEAD})?{_MEANT}
        | \b{_DENIAL}{_SEP}{_INSTEAD}{_MEANT}
        | (?:\bscratch\s+that\s*[,.;:!?—–-]\s*|\bi\s+take\s+that\s+back\b{_SEP})
          (?:{_INSTEAD})?(?:{_MEANT})?
        | (?<=[,.;!?—–])\s*(?:nahin?|nhi)(?:[,\s]+(?:nahin?|nhi))*{_SEP}
          mera\s+matlab\s+(?:tha|hai)\b{_INTRO}
    )
    | (?P<word>[,—–]\s*no\s*[,—–]\s*)
    """,
    re.IGNORECASE | re.VERBOSE,
)
_WORD = re.compile(r"[^\W_]+(?:['’.-][^\W_]+)*")
_UNIT_END = re.compile(r"[.!?।。]+[\"”’]?(?=\s|$)|\n+")
_QUOTED = re.compile(
    r'''"[^"]*(?:"|$)|“[^”]*(?:”|$)|`[^`\n]*(?:`|$)'''
    r"|(?<!\w)['‘](?:[^'’\n]|(?<=\w)['’](?=\w))*['’](?!\w)"
)
_ABBREVIATIONS = {"dr", "e.g", "i.e", "jr", "mr", "mrs", "ms", "prof", "sr", "vs"}
_AMBIGUOUS_WORDS = {
    "actually", "instead", "it", "maybe", "no", "okay", "perhaps", "sorry",
    "thanks", "that", "this", "wait", "well", "yes",
}
_FRAGMENT_STARTS = {
    "a", "an", "and", "at", "but", "by", "for", "from", "in", "last", "next",
    "on", "or", "probably", "the", "then", "to", "with",
} | (_AMBIGUOUS_WORDS - {"it", "that", "this"})
_REPORTED_SPEECH = re.compile(r"\b(?:said|say|saying|says|replied|shouted|whispered)$", re.IGNORECASE)


def _boundaries(text: str, start: int = 0) -> Iterator[re.Match[str]]:
    for match in _UNIT_END.finditer(text, start):
        if match.group() == ".":
            previous = re.search(r"[\w.]+$", text[max(0, match.start() - 6):match.start()])
            if previous and previous.group().casefold() in _ABBREVIATIONS:
                continue
        yield match


def _repair(text: str, cue: re.Match[str]) -> tuple[str, int] | None:
    if any(quote.start() <= cue.start() < quote.end() for quote in _QUOTED.finditer(text)):
        return None
    before = text[:cue.start()].rstrip(" \t\r\n,;:—–-!.?।。…")
    if not before or (_REPORTED_SPEECH.search(before) and text[len(before):cue.start()].isspace()):
        return None

    end = next(_boundaries(text, cue.end()), None)
    following = _CUE.search(text, cue.end())
    stop = min(
        end.start() if end else len(text),
        following.start() if following else len(text),
    )
    replacement = text[cue.end():stop].strip()
    words = _WORD.findall(replacement)
    if not words:
        return None

    if _WORD.fullmatch(replacement):
        previous = re.search(r"(?<!\S)" + _WORD.pattern + r"$", before)
        if previous is None or replacement.casefold() in _AMBIGUOUS_WORDS:
            return None
        start = previous.start()
    elif len(words) >= 2 and words[0].casefold() not in _FRAGMENT_STARTS:
        start = 0
        for boundary in _boundaries(before):
            start = boundary.end()
        start += len(before[start:]) - len(before[start:].lstrip())
        if start >= len(before):
            return None
        old_first = _WORD.match(before, start)
        if cue.lastgroup == "word" and (
            old_first is None or old_first.group().casefold() != words[0].casefold()
        ):
            return None
        if before[start].isupper():
            replacement = replacement[0].upper() + replacement[1:]
    else:
        return None

    return text[:start] + replacement + text[stop:], start + len(replacement)


def apply_spoken_corrections(text: str) -> str:
    """Resolve explicit restarts and final-word repairs, leaving ambiguous phrases alone."""
    position = 0
    while cue := _CUE.search(text, position):
        repair = _repair(text, cue)
        if repair is None:
            position = cue.end()
        else:
            text, position = repair
    return text
