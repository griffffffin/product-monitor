import asyncio
import logging
import re
import time
import unicodedata
from contextlib import asynccontextmanager
from datetime import datetime
from typing import AsyncIterator, Dict, List, Optional

import aiohttp
import lru

from ..models import Advertisement, SearchConfig


class BaseScraper:
    """Base scraper class"""

    # Seconds left between two requests to the site (its robots.txt Crawl-delay).
    # 0 = requests are not serialised. Instance-overridable (tests set it to 0).
    crawl_delay: float = 0.0

    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.logger = logging.getLogger(__name__)
        self.price_regex = re.compile(r"[^\d]")
        self.current_time = datetime.now().isoformat()

        # LRU cache for text normalization
        self.normalize_cache: "lru.LRU[str, str]" = lru.LRU(1000)

        # Pre-compiled search term cache
        self.search_terms_cache: Dict[tuple, List[str]] = {}

        self._request_lock = asyncio.Lock()
        self._last_request_end: Optional[float] = None

    @asynccontextmanager
    async def request_slot(self) -> AsyncIterator[None]:
        """Wrap a request to the site in this: with a crawl_delay the requests go
        out one at a time, each at least that long after the previous one ended -
        across every search of the site, since they share the scraper."""
        if not self.crawl_delay:
            yield
            return
        async with self._request_lock:
            if self._last_request_end is not None:
                wait = self._last_request_end + self.crawl_delay - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
            try:
                yield
            finally:
                self._last_request_end = time.monotonic()

    async def get_page(self, url: str) -> str:
        """GET a page of the site, keeping to its crawl_delay. Raises on an error status."""
        async with self.request_slot():
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as response:
                response.raise_for_status()
                return await response.text(encoding="utf-8")

    async def get_search_page(self, url: str) -> str:
        """GET a result list - also what the health check looks at."""
        return await self.get_page(url)

    def normalize_text(self, text: str) -> str:
        """Normalize text using the LRU cache"""
        if text in self.normalize_cache:
            return self.normalize_cache[text]

        normalized = unicodedata.normalize("NFD", text)
        result = "".join(c for c in normalized if unicodedata.category(c) != "Mn").lower()

        self.normalize_cache[text] = result
        return result

    def parse_price(self, price_text: str) -> int:
        """Price parsing"""
        try:
            # Clean up the string
            price_clean = self.price_regex.sub("", price_text.replace(" ", ""))
            return int(price_clean) if price_clean else 0
        except (ValueError, TypeError):
            return 0

    def matches_search_terms(self, title: str, search_terms: List[str]) -> bool:
        """Check the search criteria"""
        if not search_terms:
            return True

        # Cached search terms
        cache_key = tuple(search_terms)
        if cache_key not in self.search_terms_cache:
            self.search_terms_cache[cache_key] = [
                self.normalize_text(term) for term in search_terms if term
            ]

        normalized_terms = self.search_terms_cache[cache_key]
        title_normalized = self.normalize_text(title)

        return all(term in title_normalized for term in normalized_terms)

    def is_excluded(self, title: str, exclude_terms: List[str]) -> bool:
        """True if the title contains any exclude term as a substring.

        Uses the same normalization as matches_search_terms (diacritic- and
        case-insensitive). No exclude terms -> never excludes.
        """
        if not exclude_terms:
            return False

        title_normalized = self.normalize_text(title)
        return any(self.normalize_text(term) in title_normalized for term in exclude_terms if term)

    def price_in_range(self, price: int, max_price: int, min_price: Optional[int] = None) -> bool:
        """Price must be positive, at most max_price, and - if a lower bound is
        set - at least min_price. min_price=None means no lower bound.
        """
        if price <= 0 or price > max_price:
            return False
        if min_price is not None and price < min_price:
            return False
        return True

    def create_advertisement(
        self, ad_id: str, title: str, price: int, url: str, site: str, search_id: str
    ) -> Advertisement:
        """Shared Advertisement object creation"""
        return Advertisement(
            id=f"{site}_{ad_id}",
            title=title,
            price=price,
            url=url,
            site=site,
            search_id=search_id,
            first_seen=self.current_time,
            last_seen=self.current_time,
        )

    def extract_text_safe(
        self,
        element,
        selector: Optional[str] = None,
        attr: Optional[str] = None,
        default: str = "Ismeretlen",
    ) -> str:
        """Safe text extraction"""
        try:
            if selector:
                element = (
                    element.find(*selector.split(",", 1))
                    if "," in selector
                    else element.find(selector)
                )
            if not element:
                return default
            return element.get(attr) if attr else element.get_text(strip=True)
        except (AttributeError, TypeError):
            return default

    async def prepare(self) -> None:
        """Hook for scrapers that must set up session state before fetching
        (e.g. Vinted priming its DataDome cookie). Default: no-op."""
        return None

    async def fetch_advertisements(self, search_config: SearchConfig) -> List[Advertisement]:
        """Async fetch of listings"""
        raise NotImplementedError

    async def fetch_description(self, ad: Advertisement) -> str:
        """The description on the listing's own page, line by line as shown there,
        preceded by the listing's attributes ("Méret: L"), which sellers rely on
        instead of repeating them in the text. Raises DescriptionError when the
        page has none where we expect it. Not needed for a listing whose
        .description the result list already gave."""
        raise NotImplementedError(f"{type(self).__name__}: no description")
