"""The in-memory directory index served to phones.

Built from the database whenever it changes: per directory (a number, or an
additional directory's key), its label and its entries sorted by name, ready to
page through and search; and the keys of deleted directories, to tell a phone that
a directory is gone rather than refuse it.

One index serves every phone whatever its language: an entry keeps its stored name and,
when one person has several numbers, its kind; the name a phone shows (“Dupont Jean
(mob)”) is made when the page is drawn, in that phone's language (Entry.shown). The
order never depends on the language (entry_order).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from voicepdm.contacts import Contact, fold
from voicepdm.numbers import dial_string, national_digits
from voicepdm.phone.xml import fit

NAME_LIMIT = 32  # DirectoryEntry Name on the phone
# One person's numbers, in a fixed order whatever the language: no kind, home, mobile, work
# (the order the French and English suffixes always gave: dom < mob < pro, home < mob < work).
KIND_RANK = {None: 0, "home": 1, "mobile": 2, "work": 3}


@dataclass(frozen=True)
class Entry:
    name: str  # as stored, e.g. "Dupont Jean"
    telephone: str  # what the phone dials
    # The kind a phone names after the name, when one person has several numbers in the
    # directory ("mobile": “Dupont Jean (mob)”); None: the name alone.
    kind: str | None
    words: frozenset[str]  # folded name words and their parts ("jean-pierre" -> also "jean", "pierre")
    digits: str  # the number in several written forms, for search

    def shown(self, kind_names: Mapping[str, str]) -> str:
        """The name a phone shows, its kind named in the phone's language (`kind_names`:
        texts.kind_names()), cut so that the kind stays visible."""
        return with_kind(self.name, self.kind, kind_names)


@dataclass(frozen=True)
class DirectoryIndex:
    labels: Mapping[str, str | None] = field(default_factory=dict)
    entries: Mapping[str, tuple[Entry, ...]] = field(default_factory=dict)
    version: int = -1
    outside_prefix: str = ""
    gone: frozenset[str] = frozenset()  # keys of deleted directories (Store.gone_shared: never reused)

    def label(self, number: str) -> str:
        return self.labels.get(number) or number  # numbers are shown as they are, never reformatted

    def list(self, number: str) -> tuple[Entry, ...]:
        return self.entries.get(number, ())

    def search(self, number: str, query: str) -> list[Entry]:
        """Entries whose name words start with every word of the query, or whose
        number contains the digits typed (at least 2). Accents, case, hyphens and
        apostrophes do not matter; numbers may be typed with the outside-line
        prefix or the international "00"."""
        if any(c.isalpha() for c in query):
            wanted = [p for p in _WORD_SPLIT.split(fold(query)) if p]
            if not wanted:
                return []
            return [e for e in self.list(number) if all(any(w.startswith(q) for w in e.words) for q in wanted)]
        digits = re.sub(r"\D", "", query)
        if len(digits) < 2:
            return list(self.list(number))
        # Typed as is, the digits may appear anywhere in a number. Forms derived from
        # the way it was dialed (without the outside-line prefix, without the
        # international "00") must match the start of a number.
        derived: set[str] = set()
        prefix = self.outside_prefix
        if prefix and digits.startswith(prefix) and digits[len(prefix) :].startswith("0") and len(digits) > len(prefix) + 3:
            derived.add(digits[len(prefix) :])
        derived |= {f[2:] for f in {digits, *derived} if f.startswith("00") and len(f) > 4}
        return [
            e
            for e in self.list(number)
            if digits in e.digits or any(form.startswith(d) for form in e.digits.split() for d in derived)
        ]


_WORD_SPLIT = re.compile(r"[\W_]+")


def _name_words(text: str) -> set[str]:
    """Words of a name, their parts and their joined form: "Jean-Pierre d'Arc" gives
    jean-pierre, jean, pierre, jeanpierre, d'arc, d, arc, darc."""
    words: set[str] = set()
    for word in fold(text).split():
        parts = [p for p in _WORD_SPLIT.split(word) if p]
        words.add(word)
        words.update(parts)
        words.add("".join(parts))
    words.discard("")
    return words


def entry_order(sort: str, folded_name: str, telephone: str, kind: str | None = None) -> tuple:
    """Where an entry goes in its directory: by its (folded) stored name, one person's
    numbers by their kind (KIND_RANK: the same order in every language), then by number;
    or, sorted by "number" (a “Directory of extensions”), by the number's value, then name
    and kind. Entries without digits go last. `kind`: the entry's kind when its phone
    names it (suffix_kind), else None."""
    rank = KIND_RANK.get(kind, 0)
    if sort == "number":
        digits = re.sub(r"\D", "", telephone)
        return (0, int(digits), len(digits), folded_name, rank) if digits else (1, 0, 0, folded_name, rank)
    return (folded_name, rank, telephone)


def suffix_kind(kind: str | None, same_name: int) -> str | None:
    """The kind a phone names after an entry's name: only when one person (the same name,
    folded) has several numbers in the directory (`same_name` > 1), to tell them apart."""
    return kind if same_name > 1 and kind is not None and kind in KIND_RANK else None


def with_kind(name: str, kind: str | None, kind_names: Mapping[str, str]) -> str:
    """“Dupont Jean (mob)”: the name and its kind's short name, cut so that the kind stays
    visible in NAME_LIMIT characters; the name alone without a kind."""
    if kind in kind_names:
        suffix = f" ({kind_names[kind]})"
        return name[: NAME_LIMIT - len(suffix)].rstrip() + suffix
    return name


def phone_name(name: str, kind: str | None, same_name: int, kind_names: Mapping[str, str]) -> str:
    """The name a phone shows for an entry. When one person (the same name, folded)
    has several numbers in the directory (`same_name` > 1), their type tells them
    apart: “Dupont Jean (mob)”, cut so that the suffix stays visible."""
    return with_kind(name, suffix_kind(kind, same_name), kind_names)


def same_name_counts(contacts: Iterable[Contact]) -> Counter[str]:
    """How many different numbers each (folded) name has in a directory."""
    return Counter(folded for folded, _ in {(fold(c.name), c.number) for c in contacts})


def merge_sources(rows: Iterable[tuple[int, Contact]]) -> list[Contact]:
    """A directory's contacts as its phones list them, its sources merged in their order
    (`rows`: (source id, contact), grouped by source, in order). A number an earlier
    source gives is dropped from the later ones: the first source that has a number
    names it (“Accueil;7000” typed above a source that calls 7000 otherwise).
    Within one source, entries stay as they are."""
    taken: set[str] = set()  # the numbers of the sources already merged
    current: object = None
    numbers: set[str] = set()  # the numbers of the source being merged
    merged = []
    for source_id, contact in rows:
        if source_id != current:
            taken |= numbers
            current, numbers = source_id, set()
        if contact.number in taken:
            continue
        numbers.add(contact.number)
        merged.append(contact)
    return merged


def kept_contacts(contacts: Iterable[Contact]) -> dict[tuple[str, str], Contact]:
    """The contacts a phone shows: the same (folded name, number) once, as the first
    source that has it gives it (contacts come in source order, see Store.snapshot)."""
    unique: dict[tuple[str, str], Contact] = {}
    for c in contacts:
        unique.setdefault((fold(c.name), c.number), c)
    return unique


@dataclass(frozen=True)
class PageRow:
    """An entry as phones show it (name and number as displayed), with its sources."""

    name: str
    telephone: str
    sources: tuple[tuple[int, str], ...]  # the sources that have its number (id, name), the first names it
    contact: Contact | None = field(default=None, compare=False, repr=False)  # the contact shown


def page_rows(
    rows: Iterable[tuple[Contact, int, str]],
    *,
    kind_names: Mapping[str, str],
    dial_format: str,
    outside_prefix: str,
    region: str,
    sort: str = "name",
) -> list[PageRow]:
    """A directory's entries for the config pages, exactly as its phones list them:
    sources merged in order (merge_sources: the first source that has a number names
    it), one per (folded name, number), the type added when one person has several
    numbers (`kind_names`: as an English phone names them), cut to 32 characters, in the phone's
    order. Each row lists every source that has its number, the one that names it first.
    `rows`: (contact, source id, source name) in source order (Store.directory_rows)."""
    rows = list(rows)
    kept = kept_contacts(merge_sources((source_id, c) for c, source_id, _ in rows))
    by_number: dict[str, list[tuple[int, str]]] = {}
    for c, source_id, label in rows:
        found = by_number.setdefault(c.number, [])
        if (source_id, label) not in found:
            found.append((source_id, label))
    per_name = same_name_counts(kept.values())
    built = []
    for (folded, _), c in kept.items():
        kind = suffix_kind(c.kind, per_name[folded])
        shown = with_kind(c.name, kind, kind_names)
        telephone = dial_string(c.number, c.e164, dial_format, outside_prefix, region)
        built.append((entry_order(sort, folded, telephone, kind),
                      PageRow(fit(shown, NAME_LIMIT), fit(telephone, NAME_LIMIT), tuple(by_number[c.number]), c)))
    built.sort(key=lambda pair: pair[0])  # the phone's order (build_index)
    return [row for _, row in built]


def build_index(
    labels: Mapping[str, str | None],
    contacts: Mapping[str, Sequence[Contact]],
    *,
    dial_format: str,
    outside_prefix: str,
    region: str,
    version: int,
    gone: frozenset[str] = frozenset(),
    sorts: Mapping[str, str] | None = None,
) -> DirectoryIndex:
    """`sorts`: the directories sorted by "number"; the others are sorted by name."""
    sorts = sorts or {}
    entries: dict[str, tuple[Entry, ...]] = {}
    for number in set(labels) | set(contacts):
        # The same contact in two sources is kept once.
        unique = kept_contacts(contacts.get(number, ()))
        # When one person has several numbers, say which is which.
        per_name = same_name_counts(unique.values())
        order = sorts.get(number, "name")
        built = []
        for (folded, _), c in unique.items():
            forms = {c.number.lstrip("+")}
            if c.e164:
                forms.add(national_digits(c.number, region) or "")
            entry = Entry(
                name=c.name,
                telephone=dial_string(c.number, c.e164, dial_format, outside_prefix, region),
                kind=suffix_kind(c.kind, per_name[folded]),
                words=frozenset(_name_words(c.name)),
                digits=" ".join(sorted(f for f in forms if f)),
            )
            built.append((entry_order(order, folded, entry.telephone, entry.kind), entry))
        built.sort(key=lambda pair: pair[0])
        entries[number] = tuple(entry for _, entry in built)
    return DirectoryIndex(
        labels=dict(labels),
        entries=entries,
        version=version,
        outside_prefix=outside_prefix,
        gone=gone,
    )
