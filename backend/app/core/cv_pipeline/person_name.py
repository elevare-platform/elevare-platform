"""What may be shown as a candidate's name: the single rule, for a fresh read and for the clean-up
of names saved before it (scripts/clean_cv_names.py).

The name used to be the first thing a small language model took for a person near the top of the
CV, and the job title when it found none, so the pool showed "Palmgroove", "Mphil" and "Head,
Supply Chain Management" as people. A wrong name is worse than none: with no name the screens
say so (never the email instead: it would let an employer contact the person directly), and
someone can type the name in.
"""

import re
import unicodedata

MAX_NAME_LENGTH = 100
MAX_NAME_WORDS = 7

_LABEL = re.compile(
    r"^\s*(?:(?:curriculum\s+vitae|resume|résumé|cv)\s*(?:of|for|[:\-–—])\s*)?"
    r"(?:(?:full\s+)?names?\s*[:\-–—]\s*)?",
    re.IGNORECASE,
)
_HONORIFICS = {"mr", "mrs", "miss", "ms", "dr", "engr", "prof", "barr", "arc", "pharm"}
# Written after a name on the same line: qualifications, and the label of the next detail.
_TRAILING = {
    "bsc", "beng", "btech", "hnd", "ond", "msc", "meng", "mba", "mphil", "phd", "llb",
    "aca", "fca", "acca", "acipm", "cipm", "pmp", "mnse", "coren", "cscp", "cips", "mcips",
    "email", "tel", "telephone", "phone", "mobile", "address",
}  # fmt: skip
# No one is called these, so text holding one is a heading, a job title, a degree or an address.
# Kept to words that are not also names ("Grace", "King", "Bishop", "Head" are left out).
_NEVER_IN_A_NAME = _TRAILING | {
    "curriculum", "vitae", "resume", "cv", "profile", "summary", "objective", "experience",
    "education", "skills", "contact", "personal", "details", "references", "nationality",
    "manager", "management", "engineer", "engineering", "officer", "accountant", "accounting",
    "analyst", "developer", "consultant", "assistant", "administrator", "administrative",
    "supervisor", "coordinator", "director", "executive", "specialist", "technician",
    "representative", "professional", "intern", "graduate", "logistics", "procurement",
    "street", "avenue", "road", "university", "polytechnic", "college", "limited", "ltd", "plc",
    "nigeria", "microsoft", "excel",
}  # fmt: skip


def _letters(text: str) -> str:
    """Only the letters, lower case and without accents, for comparing."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if ch.isalpha()).lower()


def _one_line(raw: str) -> str:
    """The line the name is on. What follows it is usually the address; only a first line of a
    single word is joined to the next (a first name and a surname on separate lines)."""
    lines = [" ".join(line.split()) for line in raw.splitlines() if line.strip()]
    if not lines:
        return ""
    if len(lines) > 1 and len(lines[0].split()) == 1 and len(lines[1].split()) <= 2:
        return f"{lines[0]} {lines[1]}"
    return lines[0]


def clean_name(raw: str | None, *, not_these: tuple[str | None, ...] = ()) -> str | None:
    """``raw`` tidied into a person's name, or None when it is not one.

    ``not_these``: what else the CV was read to hold (job titles); a "name" equal to one of them
    is that, not a name. The capitals are kept as the CV has them.
    """
    if not raw:
        return None
    words = _LABEL.sub("", _one_line(raw)).split()
    while len(words) > 1 and _letters(words[0]) in _HONORIFICS:
        words.pop(0)
    while len(words) > 1 and (not _letters(words[-1]) or _letters(words[-1]) in _TRAILING):
        words.pop()
    name = " ".join(words).strip(" ,;:|-–—•*")

    if not _letters(name) or len(name) > MAX_NAME_LENGTH or len(words) > MAX_NAME_WORDS:
        return None
    if re.search(r"[\d@/\\<>]", name):
        return None
    if any(_letters(part) in _NEVER_IN_A_NAME for part in re.split(r"[\s,\-]+", name)):
        return None
    if _letters(name) in {_letters(other) for other in not_these if other}:
        return None
    return name


def is_written_in(name: str, text: str) -> bool:
    """Every word of ``name`` is in the CV's text, so it was read there and not made up. Letters
    only: a heading can be spaced out ("A M A K A") and a word broken over two lines."""
    letters = _letters(text)
    return all(_letters(word) in letters for word in name.split())
