import asyncio
from typing import List, Optional
from urllib.parse import urljoin, urlsplit

import aiohttp
from bs4 import BeautifulSoup

from ..description import DescriptionError, html_to_text
from ..models import Advertisement, SearchConfig
from .base import BaseScraper


class HardverAproScraper(BaseScraper):
    crawl_delay = 1.0  # robots.txt: "crawl-delay: 1" (checked 2026-12-24)

    # A new visitor's searches are redirected to the category's plain front page
    # for the first ~5 seconds (measured 2026-12-24: redirected at 0-4.0 s,
    # served at 5.2 s), i.e. the first searches after every service start. That
    # page is full of listings which have nothing to do with the search, so it
    # must not be taken for the result; the same request simply works a little later.
    SEARCH_ATTEMPTS = 3
    search_retry_delay = 6.0  # seconds; instance-overridable (tests set it to 0)

    async def get_search_page(self, url: str) -> str:
        requested = urlsplit(url).path
        for attempt in range(self.SEARCH_ATTEMPTS):
            if attempt:
                await asyncio.sleep(self.search_retry_delay)
            async with self.request_slot():
                async with self.session.get(
                    url, timeout=aiohttp.ClientTimeout(total=30)
                ) as response:
                    response.raise_for_status()
                    landed_on = response.url.path
                    if landed_on == requested or not requested.endswith("/keres.php"):
                        return await response.text(encoding="utf-8")
        raise RuntimeError(f"a keresés helyett ide irányított át: {landed_on}")

    async def fetch_description(self, ad: Advertisement) -> str:
        return self.parse_description(await self.get_page(ad.url))

    @staticmethod
    def parse_description(html: str) -> str:
        soup = BeautifulSoup(html, "html.parser")
        content = soup.select_one("div.uad-content")
        if content is None:
            raise DescriptionError("nincs leírás az oldalon (div.uad-content)")
        # The inner element is the seller's text; next to it is the share menu
        text = html_to_text(content.select_one("div.rtif-content") or content)
        lines = [  # "Állapot: használt"
            " ".join(cell.get_text(" ", strip=True) for cell in row.select("th, td"))
            for row in soup.select("div.uad-details tr")
        ]
        return "\n".join([*lines, text])

    def build_search_url(self, search_config: SearchConfig) -> str:
        if search_config.url:
            return search_config.url
        search_term = "+".join(search_config.search_terms)
        return f"https://hardverapro.hu/aprok/keres.php?stext={search_term}&stprice={search_config.max_price}"

    def process_ad_item(self, item, search_config: SearchConfig) -> Optional[Advertisement]:
        """Listing processing"""
        try:
            ad_id = item.get("data-uadid")
            if not ad_id:
                return None

            title_element = item.find("h1")
            title_link = title_element.find("a") if title_element else None
            if not title_link:
                return None

            title = title_link.get_text(strip=True)
            if not self.matches_search_terms(title, search_config.search_terms):
                return None
            if self.is_excluded(title, search_config.exclude_terms):
                return None

            price_element = item.find("div", class_="uad-price")
            price_span = price_element.find("span", class_="text-nowrap") if price_element else None
            if not price_span:
                return None

            price = self.parse_price(price_span.get_text(strip=True))
            if not self.price_in_range(price, search_config.max_price, search_config.min_price):
                return None

            url = urljoin("https://hardverapro.hu", title_link.get("href"))

            return self.create_advertisement(
                ad_id, title, price, url, "HardverApro", search_config.get_search_id()
            )

        except Exception as e:
            self.logger.debug(f"Hiba HardverApro hirdetés feldolgozásakor: {e}")
            return None

    async def fetch_advertisements(self, search_config: SearchConfig) -> List[Advertisement]:
        """Async fetch of listings"""
        try:
            html = await self.get_search_page(self.build_search_url(search_config))

            soup = BeautifulSoup(html, "html.parser")
            ad_items = soup.find_all("li", class_="media")

            # Process listings
            advertisements = []
            for item in ad_items:
                ad = self.process_ad_item(item, search_config)
                if ad:
                    advertisements.append(ad)
                    self.logger.info(
                        f"HardverApro: {ad.title} - {f'{ad.price:_}'.replace('_', ' ')} Ft"
                    )

            return advertisements

        except Exception as e:
            self.logger.error(f"Hiba HardverApro hirdetések lekérésekor: {e}")
            return []
