"""The searches' optional "description" / "exclude_description" filters: terms
looked up in a listing's title AND description, for any product on any site
that lets us read the description.

    "description": ["a", "b"]          one of them is enough
    "description": [["a"], ["b", "c"]] one from every group
    "exclude_description": ["d"]       terms that speak against the listing

The decision (judge()):
  - only description:         reported if it's satisfied;
  - only exclude_description: reported if none of its terms occurs;
  - both: satisfied and nothing against it -> reported; something against it and
    not satisfied -> dropped; neither or both (the listing doesn't say, or it
    covers several items) -> reported with a "check the description" note.

Comparison (normalize()) is a plain substring search, like search_terms: "L-es"
is found in "XL-es" too. Lower case, no diacritics, "15 bar" = "15bar",
"L-es" = "L es". A comma, a slash, a line break - any punctuation, and a dash
with a space next to it - separates: "X20, 15 bar" does not contain "x20 15bar".
The one exception is an opening bracket: "X20 (15 bar)" does contain it.

Where the description comes from is the scrapers' business: either the result
list already carries it (Advertisement.description), or
BaseScraper.fetch_description() loads the listing's page.
"""

import asyncio
import logging
import re
import time
import unicodedata
from dataclasses import dataclass, replace
from enum import Enum
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Tuple

from bs4 import NavigableString, Tag

from .config import ConfigError

if TYPE_CHECKING:
    from .models import Advertisement, SearchConfig
    from .scrapers import BaseScraper

# Sites where the two fields are refused at startup, and why.
UNSUPPORTED_SITES = {
    "Moly": "a moly.hu robots.txt-je tiltja a példányok oldalainak letöltését, "
    "ezért a leírás ott nem olvasható",
}

NOTE_UNCLEAR = "Nézd meg a leírást: nem derül ki, hogy megfelel-e"

# How long a downloaded description is reused. A listing that was turned down
# stays in the result list for weeks; its page is read again only after this, or
# at once if its title or price changes (the seller edited it).
CACHE_TTL_SECONDS = 7 * 24 * 3600
_CACHE_MAX_SIZE = 1000


class DescriptionError(Exception):
    """The page has no description where we expect one (removed listing, redesign)."""


# --- text ---------------------------------------------------------------------

_DASHES = re.compile("[\u2010-\u2015\u2212]")
_INNER_DASH = re.compile(r"(?<=\S)-(?=\S)")
_OPENING_BRACKETS = re.compile(r"[(\[]")
_SPACES = re.compile(r"[^\S\n]+")
_SPACES_AROUND_SEPARATOR = re.compile(r" ?([^\w\s]|_|\n) ?")
_SPACE_BETWEEN_DIGIT_AND_LETTER = re.compile(r"(?<=\d) (?=[^\W\d_])|(?<=[^\W\d_]) (?=\d)")


def normalize(text: str) -> str:
    """The form terms and texts are compared in (see the module docstring)."""
    text = unicodedata.normalize("NFKD", text).replace("\r\n", "\n").replace("\r", "\n")
    # Mn = combining accents, Cf = invisible characters (soft hyphen, zero-width space)
    text = "".join(c for c in text if unicodedata.category(c) not in ("Mn", "Cf")).lower()
    text = _INNER_DASH.sub(" ", _DASHES.sub("-", text))
    text = _OPENING_BRACKETS.sub(" ", text)
    text = _SPACES.sub(" ", text)
    text = _SPACES_AROUND_SEPARATOR.sub(r"\1", text)
    return _SPACE_BETWEEN_DIGIT_AND_LETTER.sub("", text).strip()


_normalize_term = lru_cache(maxsize=1000)(normalize)

_BLOCK_TAGS = frozenset(
    "address article blockquote dd div dl dt fieldset figure footer form h1 h2 h3 h4 h5 h6 "
    "header hr li main ol p pre section table tbody td tfoot th thead tr ul".split()
)
_SKIPPED_TAGS = frozenset(["button", "script", "style", "svg", "template"])


def html_to_text(element: Any, keep_newlines: bool = False) -> str:
    """The text of a bs4 element with a line break where a browser shows one: at
    <br> and around block elements, but not at inline tags (<b>, <span>) and not
    at line breaks in the source - unless keep_newlines, for elements styled to
    show those. get_text() can't tell the two kinds of tags apart, and here a
    line break separates terms."""
    parts: List[str] = []
    stack: List[Any] = [element]  # no recursion: sellers' HTML can nest deeply
    while stack:
        node = stack.pop()
        if isinstance(node, Tag):
            if node.name in _SKIPPED_TAGS:
                continue
            if node.name == "br":
                parts.append("\n")
                continue
            children: List[Any] = list(node.children)
            if node.name in _BLOCK_TAGS:
                children = ["\n", *children, "\n"]
            stack.extend(reversed(children))
        elif type(node) is NavigableString:  # not its subclasses (comments etc.)
            parts.append(str(node) if keep_newlines else re.sub(r"\s+", " ", node))
        elif type(node) is str:
            parts.append(node)
    lines = (re.sub(r"\s+", " ", line).strip() for line in "".join(parts).split("\n"))
    return "\n".join(line for line in lines if line)


# --- config -------------------------------------------------------------------


def _terms(value: Any, field: str) -> List[str]:
    if not isinstance(value, list) or not value:
        raise ConfigError(f"a(z) {field} kifejezések nem üres listája legyen, nem ez: {value!r}")
    for term in value:
        if not isinstance(term, str) or not normalize(term):
            raise ConfigError(f"a(z) {field} minden eleme nem üres szöveg legyen, nem ez: {term!r}")
    return value


def parse_filters(search: Mapping[str, Any]) -> Tuple[List[List[str]], List[str]]:
    """(description groups, exclude_description terms) of one entry of the
    config's "searches"; both empty when the entry has neither. A flat
    description list becomes a single group. Raises ConfigError - a mistake here
    would silently drop, or let through, every listing."""
    description, exclude = search.get("description"), search.get("exclude_description")
    if description in (None, []) and exclude in (None, []):
        return [], []
    site = search["site"]
    if site in UNSUPPORTED_SITES:
        raise ConfigError(
            f"{site}: a description és az exclude_description itt nem használható "
            f"({UNSUPPORTED_SITES[site]})"
        )
    groups: List[List[str]] = []
    if description not in (None, []):
        if isinstance(description, list) and any(isinstance(g, list) for g in description):
            groups = [_terms(group, "description csoportja") for group in description]
        else:
            groups = [_terms(description, "description")]
    return groups, _terms(exclude, "exclude_description") if exclude not in (None, []) else []


# --- decision -----------------------------------------------------------------


class Verdict(Enum):
    MATCH = "megfelel"
    UNCLEAR = "nem derül ki"
    REJECT = "nem felel meg"


@dataclass(frozen=True)
class Judgement:
    verdict: Verdict
    found: Tuple[str, ...]  # the description terms that occur
    against: Tuple[str, ...]  # the exclude_description terms that occur

    def reason(self) -> str:
        found = ", ".join(self.found) or "-"
        against = ", ".join(self.against) or "-"
        return f"{self.verdict.value}; mellette: {found}; ellene: {against}"


def judge(title: str, description: str, groups: List[List[str]], exclude: List[str]) -> Judgement:
    """Apply the two filters to one listing (see the module docstring)."""
    text = normalize(f"{title}\n{description}")

    def occurring(terms: List[str]) -> List[str]:
        return [term for term in terms if _normalize_term(term) in text]

    hits = [occurring(group) for group in groups]
    satisfied = all(hits)  # True without groups: nothing is asked for
    against = occurring(exclude)
    if satisfied and not against:
        verdict = Verdict.MATCH
    elif groups and exclude and satisfied == bool(against):
        verdict = Verdict.UNCLEAR  # both, or neither
    else:
        verdict = Verdict.REJECT
    found = tuple(term for group in hits for term in group)
    return Judgement(verdict, found, tuple(against))


# --- filtering a search's results ---------------------------------------------


@dataclass(frozen=True)
class _CachedDescription:
    title: str
    price: int
    text: str
    read_at: float  # time.monotonic()


class DescriptionFilter:
    """Applies the two filters to the listings a scraper returned, i.e. to those
    whose title and price already fit - only their pages are ever downloaded.

    A reported listing that got cheaper is judged like a new one; if it's turned
    down, its stored price stays the last reported one.

    A page is not downloaded again in every cycle: a listing that was reported
    is not looked at again (unless it got cheaper), and the text of the others
    is cached. The cache is in memory: a restart costs one more read of each."""

    def __init__(self) -> None:
        self._cache: Dict[str, _CachedDescription] = {}
        # One page at a time per site; also keeps two searches that found the
        # same listing from both downloading it.
        self._locks: Dict[str, asyncio.Lock] = {}

    async def apply(
        self,
        scraper: "BaseScraper",
        search: "SearchConfig",
        ads: List["Advertisement"],
        seen: Mapping[str, "Advertisement"],
    ) -> List["Advertisement"]:
        """The listings to pass on, with .note set where the user should look."""
        kept = []
        for ad in ads:
            known = seen.get(ad.id)
            if known is not None and ad.price >= known.price:
                kept.append(ad)  # already reported, nothing to decide
                continue

            try:
                text = await self._description(scraper, ad)
            except Exception as e:
                reason = f"{type(e).__name__}: {e}".rstrip(": ")
                # Not passed on, so neither the listing nor its new price counts
                # as seen: the next cycle finds it again and retries.
                logging.warning(
                    f"{ad.site}: a leírás nem olvasható, újra a következő körben "
                    f"({reason}): {ad.title} - {ad.url}"
                )
                continue

            result = judge(ad.title, text, search.description, search.exclude_description)
            logging.info(f"{ad.site} leírás: {ad.title} - {result.reason()}")
            if result.verdict is Verdict.MATCH:
                kept.append(ad)
            elif result.verdict is Verdict.UNCLEAR:
                kept.append(replace(ad, note=NOTE_UNCLEAR))
        return kept

    async def _description(self, scraper: "BaseScraper", ad: "Advertisement") -> str:
        if ad.description is not None:  # the scraper had it at hand: current
            self._remember(ad, ad.description)
            return ad.description
        async with self._locks.setdefault(ad.site, asyncio.Lock()):
            cached = self._cache.get(ad.id)
            if (
                cached is not None
                and (cached.title, cached.price) == (ad.title, ad.price)
                and time.monotonic() - cached.read_at < CACHE_TTL_SECONDS
            ):
                return cached.text
            text = await scraper.fetch_description(ad)
            self._remember(ad, text)
            return text

    def _remember(self, ad: "Advertisement", text: str) -> None:
        self._cache.pop(ad.id, None)  # re-insert at the end, so the oldest is first
        self._cache[ad.id] = _CachedDescription(ad.title, ad.price, text, time.monotonic())
        while len(self._cache) > _CACHE_MAX_SIZE:
            del self._cache[next(iter(self._cache))]
