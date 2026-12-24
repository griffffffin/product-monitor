from typing import List, Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..description import DescriptionError, html_to_text
from ..models import Advertisement, SearchConfig
from .base import BaseScraper


class VateraScraper(BaseScraper):
    # robots.txt asks for no delay; this is for the description filters, which
    # can load a few dozen listing pages in a row the first time.
    crawl_delay = 1.0

    async def fetch_description(self, ad: Advertisement) -> str:
        return self.parse_description(await self.get_page(ad.url))

    @staticmethod
    def parse_description(html: str) -> str:
        """The panel (the page has two copies, one for mobile) holds label/value
        cells in one or more grids and, under a heading of its own, the seller's
        text."""
        panel = BeautifulSoup(html, "html.parser").select_one("#description-panel")
        lines: List[str] = []
        text = None
        for heading in panel.select("h3") if panel else []:
            if "leírása" in heading.get_text():  # "Eladó leírása a termékről"
                text = "\n".join(html_to_text(e) for e in heading.find_next_siblings())
        for grid in panel.select("h3 ~ div") if panel else []:
            cells = [cell.get_text(" ", strip=True) for cell in grid.select(":scope > div")]
            lines += [
                f"{label} {value}"  # "Méret: 68"
                for label, value in zip(cells[::2], cells[1::2])
                if label.endswith(":")
            ]
        if text is None:
            raise DescriptionError("nincs leírás az oldalon (#description-panel)")
        return "\n".join([*lines, text])

    def build_search_url(self, search_config: SearchConfig) -> str:
        search_term = "+".join(search_config.search_terms)
        return f"https://www.vatera.hu/listings/?q={search_term}&sort=end_time"

    def process_ad_item(self, item, search_config: SearchConfig) -> Optional[Advertisement]:
        try:
            ad_id = item.get("data-product-id")
            if not ad_id:
                return None

            title_link = item.find("a", class_="product_link")
            title_element = title_link.find("h3") if title_link else None
            if not title_element:
                return None

            title = title_element.text.strip()
            if not self.matches_search_terms(title, search_config.search_terms):
                return None
            if self.is_excluded(title, search_config.exclude_terms):
                return None

            price_element = item.find("span", class_="originalVal")
            if not price_element:
                return None

            price = self.parse_price(price_element.text.strip())
            if not self.price_in_range(price, search_config.max_price, search_config.min_price):
                return None

            url = title_link.get("href")
            if not url.startswith("http"):
                url = urljoin("https://www.vatera.hu", url)

            return self.create_advertisement(
                ad_id, title, price, url, "Vatera", search_config.get_search_id()
            )

        except Exception as e:
            self.logger.debug(f"Hiba Vatera hirdetés feldolgozásakor: {e}")
            return None

    async def fetch_advertisements(self, search_config: SearchConfig) -> List[Advertisement]:
        try:
            html = await self.get_search_page(self.build_search_url(search_config))

            soup = BeautifulSoup(html, "html.parser")
            ad_items = soup.find_all("div", class_="gtm-impression")

            advertisements = []
            for item in ad_items:
                ad = self.process_ad_item(item, search_config)
                if ad:
                    advertisements.append(ad)
                    self.logger.info(f"Vatera: {ad.title} - {f'{ad.price:_}'.replace('_', ' ')} Ft")

            return advertisements

        except Exception as e:
            self.logger.error(f"Hiba Vatera hirdetések lekérésekor: {e}")
            return []
