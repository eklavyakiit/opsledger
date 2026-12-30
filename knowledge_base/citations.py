"""Canonical citations resolved only against the checked-in policy index."""

import re

from .retriever import load_policies

_DOCUMENT = re.compile(r"(?<![\w.-])[\w.-]+\.md\s*,", re.I)
_BRACKETS = re.compile(r"\[[^\[\]\n]*\]")
_GROUP = re.compile(r"\[(?:[^\[\]\n]|\[[^\[\]\n]*\])*\]")


def citation_index() -> dict[str, str]:
    return {
        _key(f'{p["document"]}, {p["section"]}'): f'[{p["document"]}, {p["section"]}]'
        for p in load_policies()
    }


def _key(value: str) -> str:
    return " ".join(re.sub(r"\s*,\s*", ", ", value.strip()).split()).casefold()


def normalize_citations(text: str, index: dict[str, str]) -> tuple[str, list[str]]:
    """Split resolvable groups atomically and preserve unresolved citations verbatim."""
    unknown = []

    def replace(match):
        original = match.group()
        if ".md" not in original.casefold():
            return original
        inner = original[1:-1]
        if "[" in inner:
            parts = _BRACKETS.findall(inner)
            remainder = _BRACKETS.sub("", inner)
            if not parts or not re.fullmatch(r"(?:\s|,|;|\band\b)*", remainder, re.I):
                unknown.append(original)
                return original
            values = [index.get(_key(part[1:-1])) for part in parts]
        else:
            starts = [entry.start() for entry in _DOCUMENT.finditer(inner)]
            if not starts or inner[:starts[0]].strip():
                unknown.append(original)
                return original
            ends = starts[1:] + [len(inner)]
            pieces = [inner[start:end].strip() for start, end in zip(starts, ends)]
            if any(not re.search(r"(?:[,;]|\band)\s*$", piece, re.I) for piece in pieces[:-1]):
                unknown.append(original)
                return original
            values = [index.get(_key(re.sub(r"(?:[,;]|\band)\s*$", "", piece, flags=re.I)
                                     if i < len(pieces) - 1 else piece))
                      for i, piece in enumerate(pieces)]
        if not all(values):
            unknown.append(original)
            return original
        return " ".join(values)

    # Scan balanced outer groups, including deeply nested unsupported groups,
    # so an unknown nested citation never gets normalized in fragments.
    depth = start = cursor = 0
    output = []
    for offset, char in enumerate(text):
        if char == "[":
            if not depth:
                start = offset
            depth += 1
        elif char == "]" and depth:
            depth -= 1
            if not depth:
                candidate = text[start:offset + 1]
                output.append(text[cursor:start])
                match = _GROUP.fullmatch(candidate)
                if match:
                    output.append(replace(match))
                else:
                    output.append(candidate)
                    if ".md" in candidate.casefold():
                        unknown.append(candidate)
                cursor = offset + 1
    if depth and ".md" in text[start:].casefold():
        unknown.append(text[start:])
    return "".join(output) + text[cursor:], unknown
