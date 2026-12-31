"""Write spoken numbers as digits in dictation.

"question twenty seven" -> "question 27", "three to one" -> "3 to 1",
"five point five" -> "5.5", "fifty percent" -> "50%", "twenty first" -> "21st".

"one" is usually a pronoun ("which one", "one of them"), so it becomes 1 only
next to another number, after a label ("step one") or before a unit
("one dollar"). Other ordinals, Hindi number words and numbers inside web
addresses are left alone. Two separate digits stay separate ("two three" ->
"2 3"); three or more are read out digit by digit and join ("six zero seven" ->
"607"). A digit before a two-digit number is a hundred ("two fifty" -> 250),
unless it is a time ("at five thirty" -> 5:30). "twenty twenty six" -> 2026.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_UNITS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine".split())}
_TEENS = {
    w: i + 10
    for i, w in enumerate("ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split())
}
_TENS = {w: (i + 2) * 10 for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())}
_ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9,
}
_NUMBER = {*_UNITS, *_TEENS, *_TENS, "hundred", "thousand"}
# Words after which a lone "one" is a number: "step one", "number one".
_LABELS = frozenset(
    "question step phase number option version release chapter level tier round slide line column "
    "room floor gate grade rank sprint iteration milestone episode season stage module lesson unit "
    "ticket bug".split()
)
# Words before which a lone "one" is a number: "one dollar".
_ONE_UNITS = frozenset(
    "dollar dollars rupee rupees rs usd inr percent credit credits gb mb tb kb lakh crore "
    "million billion".split()
)
# After these, a "one" beside another number is still a pronoun:
# "two and one of them failed", "there are three one is for orders".
_PRONOUN_NEXT = frozenset(
    "of more thing things by another other is was has had will can could would should does did "
    "may might must which who that".split()
)
_MONTHS = frozenset(
    "january february march april may june july august september october november december".split()
)
_CONNECTOR = re.compile(r"\s+(?:to|or|and|out of|through|till|until)\s+|\s*-\s*", re.I)
_TIME_BEFORE = frozenset("at by till until".split())
_TIME_AFTER = frozenset("am pm".split())
_DURATION = frozenset("second seconds sec secs minute minutes min mins hour hours hrs".split())
_WORD = re.compile(r"[A-Za-z]+")
_GAP = re.compile(r" +|-")  # what may sit between the words of one number


@dataclass
class _Group:
    first: int  # index of the first word
    last: int  # index of the last word
    value: int
    words: list[str]
    decimals: str = ""
    fixed: str = ""  # digits decided from more than one spoken number

    @property
    def lone_one(self) -> bool:
        return self.words == ["one"] and not self.decimals and not self.fixed

    @property
    def digit(self) -> bool:
        return len(self.words) == 1 and self.words[0] in _UNITS and not self.fixed


def _parse(words: list[str], start: int) -> _Group | None:
    """The longest well-formed number that starts at ``words[start]``."""
    total = 0
    current = 0
    last = ""  # kind of the previous word
    taken: list[str] = []
    end = start
    i = start
    if words[i] == "a" and i + 1 < len(words) and words[i + 1] in ("hundred", "thousand"):
        taken.append("a")
        i += 1
        last = "a"
    while i < len(words):
        w = words[i]
        open_ = last in ("", "a", "hundred", "thousand", "and")
        if w in _UNITS and (open_ or last == "tens") and not (w == "zero" and last):
            current += _UNITS[w]
            last = "unit"
        elif w in _TEENS and open_:
            current += _TEENS[w]
            last = "teen"
        elif w in _TENS and open_:
            current += _TENS[w]
            last = "tens"
        elif w == "hundred" and last in ("", "a", "unit", "teen", "tens") and current < 100:
            current = (current or 1) * 100
            last = "hundred"
        elif w == "thousand" and last in ("", "a", "unit", "teen", "tens", "hundred") and total == 0:
            total = (current or 1) * 1000
            current = 0
            last = "thousand"
        elif (
            w == "and" and last in ("hundred", "thousand")
            and i + 1 < len(words) and words[i + 1] in _UNITS.keys() | _TEENS.keys() | _TENS.keys()
        ):
            last = "and"
        else:
            break
        taken.append(w)
        end = i
        i += 1
    if not taken or last in ("a", "and"):
        return None
    return _Group(start, end, total + current, taken)


def _digits(group: _Group) -> str:
    if group.fixed:
        return group.fixed
    whole = f"{group.value:,}" if group.value >= 10000 else str(group.value)
    return f"{whole}.{group.decimals}" if group.decimals else whole


def format_spoken_numbers(text: str) -> str:
    matches = list(_WORD.finditer(text))
    words = [m[0].casefold() for m in matches]

    def joined(a: int, b: int) -> bool:
        """Words ``a`` and ``b`` (b = a + 1) belong to one spoken number."""
        return _GAP.fullmatch(text[matches[a].end() : matches[b].start()]) is not None

    groups: list[_Group] = []
    i = 0
    while i < len(words):
        if words[i] not in _NUMBER and words[i] != "a":
            i += 1
            continue
        # Stop at punctuation: "two, three" is two numbers.
        j = i
        while j + 1 < len(words) and joined(j, j + 1):
            j += 1
        group = _parse(words[: j + 1], i)
        if group is None:
            i += 1
            continue
        # "five point five": decimals are single digits after "point".
        k = group.last + 1
        if k + 1 <= j and words[k] == "point" and words[k + 1] in _UNITS:
            digits = ""
            k += 1
            while k <= j and words[k] in _UNITS:
                digits += str(_UNITS[words[k]])
                k += 1
            group.decimals, group.last = digits, k - 1
            group.words = group.words + ["point"]
        groups.append(group)
        i = group.last + 1

    def word(index: int) -> str:
        return words[index] if 0 <= index < len(words) else ""

    def between(a: _Group, b: _Group) -> str:
        return text[matches[a.last].end() : matches[b.first].start()]

    def two_digit(g: _Group) -> bool:
        return 10 <= g.value < 100 and not g.decimals and not g.fixed and "hundred" not in g.words

    merged: list[_Group] = []
    for g in groups:
        prev = merged[-1] if merged else None
        if prev is None or not between(prev, g).isspace():
            merged.append(g)
            continue
        run = prev.fixed if prev.fixed.isdigit() and len(prev.fixed) >= 2 and prev.words[0] in _UNITS else ""
        if prev.digit or run:
            # Digit by digit: "one two five" -> 125 once three digits are in.
            digits = (run or str(prev.value)) + (str(g.value) if g.digit else "")
            if g.digit or (run and len(g.words) == 2 and g.words[0] in _UNITS and g.decimals):
                if g.decimals:
                    digits += str(_UNITS[g.words[0]]) + "." + g.decimals
                prev.fixed, prev.last = digits, g.last
                prev.words = prev.words + g.words
                continue
        if (prev.words == ["nineteen"] and two_digit(g)) or (prev.words == ["twenty"] and 20 <= g.value < 30):
            prev.fixed, prev.last, prev.words = f"{prev.value}{g.value}", g.last, prev.words + g.words
            continue
        after = word(g.last + 1)
        counted = after in _DURATION or after in _ONE_UNITS or (len(after) > 3 and after.endswith("s"))
        if len(prev.words) == 1 and not prev.fixed and 1 <= prev.value <= 12 and two_digit(g) and g.value < 60 and (
            after in _TIME_AFTER or (word(prev.first - 1) in _TIME_BEFORE and not counted)
        ):
            prev.fixed, prev.last, prev.words = f"{prev.value}:{g.value}", g.last, prev.words + g.words
            continue
        if prev.digit and prev.value and two_digit(g) and g.value >= 20:
            prev.fixed, prev.last, prev.words = str(prev.value * 100 + g.value), g.last, prev.words + g.words
            continue
        merged.append(g)
    # Two lone digits ("one two") stay separate.
    for g in merged:
        if g.fixed.isdigit() and len(g.words) == 2 and all(w in _UNITS for w in g.words):
            g.fixed = ""
    groups = [
        part
        for g in merged
        for part in (
            [_Group(g.first, g.first, _UNITS[g.words[0]], g.words[:1]),
             _Group(g.last, g.last, _UNITS[g.words[1]], g.words[1:])]
            if not g.fixed and len(g.words) == 2 and all(w in _UNITS for w in g.words) else [g]
        )
    ]

    def inside_address(g: _Group) -> bool:
        before = text[matches[g.first].start() - 1 : matches[g.first].start()]
        after = text[matches[g.last].end() : matches[g.last].end() + 2]
        return before in ("/", "@", "_", ".", ":") or after[:1] in ("/", "@", "_") or (
            after[:1] == "." and after[1:2].isalnum()
        )

    def hyphen_word(g: _Group) -> bool:
        """Part of a word such as "two-factor" or "one-on-one"."""
        start, end = matches[g.first].start(), matches[g.last].end()
        before = text[start - 1 : start] == "-" and word(g.first - 1) not in _NUMBER
        after = text[end : end + 1] == "-" and word(g.last + 1) not in _NUMBER
        return before or after

    def number_beside(g: _Group, index: int) -> bool:
        """Another number sits next to ``g``, alone or across "to"/"or"/"and"."""
        start, end = matches[g.first].start(), matches[g.last].end()
        if re.search(r"\d(?:\s+(?:to|or|and|out of|through|till|until)\s+|\s*-\s*|\s+)$", text[:start], re.I):
            return True
        if re.match(r"(?:\s+(?:to|or|and|out of|through|till|until)\s+|\s*-\s*|\s+)\d", text[end:], re.I):
            return True
        for other in (groups[index - 1] if index else None, groups[index + 1] if index + 1 < len(groups) else None):
            if other is None or other.lone_one:
                continue
            gap = between(other, g) if other.last < g.first else between(g, other)
            if gap.isspace() or _CONNECTOR.fullmatch(gap):
                return True
        return False

    out: list[str] = []
    position = 0
    for index, g in enumerate(groups):
        if inside_address(g) or hyphen_word(g):
            continue
        start, end = matches[g.first].start(), matches[g.last].end()
        replacement = _digits(g)
        if not g.fixed:
            after = word(g.last + 1)
            # "second" is also a unit: "thirty second timeout" stays a duration.
            ordinal_second = word(g.first - 1) in _MONTHS or word(g.last + 2) == "of"
            if (
                after in _ORDINALS and g.value >= 20 and g.value % 10 == 0 and not g.decimals
                and text[end : matches[g.last + 1].start()].isspace()
                and (after != "second" or ordinal_second)
            ):
                # "twenty first" -> 21st
                value = g.value + _ORDINALS[after]
                suffix = {1: "st", 2: "nd", 3: "rd"}.get(value % 10, "th")
                replacement, end = f"{value}{suffix}", matches[g.last + 1].end()
            elif g.lone_one and not (
                (word(g.first - 1) in _LABELS and text[matches[g.first - 1].end() : start].isspace())
                or after in _ONE_UNITS
                or (after not in _PRONOUN_NEXT and number_beside(g, index))
            ):
                continue
        tail = re.match(r"\s+per\s*cent\b", text[end:], re.I)
        if tail:
            replacement, end = replacement + "%", end + tail.end()
        out.append(text[position:start])
        out.append(replacement)
        position = end
    out.append(text[position:])
    return "".join(out)
