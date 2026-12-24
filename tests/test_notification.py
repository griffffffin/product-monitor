import asyncio
import email
import html
import re
import unicodedata

import pytest

import product_monitor as pm
from product_monitor import email_notifier
from product_monitor.email_notifier import EmailNotifier, bold_terms


def make_ad(site, ad_id, title, price):
    return pm.Advertisement(
        id=f"{site}_{ad_id}",
        title=title,
        price=price,
        url=f"https://example.com/{ad_id}",
        site=site,
        search_id="abc",
        first_seen="2026-01-01T00:00:00",
        last_seen="2026-01-01T00:00:00",
    )


class TestBuildNotification:
    def test_subject_counts_all_ads(self):
        ads = [make_ad("Vatera", "1", "Cím 1", 1000), make_ad("Moly", "2", "Cím 2", 2000)]
        subject, _ = pm.MultiMarketplaceMonitor.build_notification(ads)
        assert subject == "Hirdetések: 2 db"

    def test_body_groups_by_site(self):
        ads = [
            make_ad("Vatera", "1", "Vatera Cím", 1000),
            make_ad("Moly", "2", "Moly Cím", 2000),
        ]
        _, body = pm.MultiMarketplaceMonitor.build_notification(ads)
        assert "Vatera" in body
        assert "Moly" in body
        assert "Vatera Cím" in body
        assert "Moly Cím" in body

    def test_price_formatted_with_space_thousands_separator(self):
        ads = [make_ad("Vatera", "1", "Cím", 15000)]
        _, body = pm.MultiMarketplaceMonitor.build_notification(ads)
        assert "15 000 Ft" in body

    def test_url_included(self):
        ads = [make_ad("Vatera", "1", "Cím", 1000)]
        _, body = pm.MultiMarketplaceMonitor.build_notification(ads)
        assert "https://example.com/1" in body

    def test_multiple_ads_same_site_are_numbered(self):
        ads = [make_ad("Vatera", "1", "Első", 1000), make_ad("Vatera", "2", "Második", 2000)]
        _, body = pm.MultiMarketplaceMonitor.build_notification(ads)
        assert "1. Első" in body
        assert "2. Második" in body

    def test_send_notification_noop_for_empty_list(self):
        monitor = object.__new__(pm.MultiMarketplaceMonitor)
        # should return immediately without touching self.email_notifier etc.
        monitor.send_notification([])


class TestBoldTerms:
    @pytest.mark.parametrize(
        "title, terms, expected",
        [
            ("Kék póló", ["póló"], "Kék <b>póló</b>"),
            ("Kék PÓLÓ", ["polo"], "Kék <b>PÓLÓ</b>"),  # like the searches: no case, no accents
            ("Sötétkék póló", ["kék"], "Sötét<b>kék</b> póló"),
            ("Kék póló, piros póló", ["póló"], "Kék <b>póló</b>, piros <b>póló</b>"),
            ("Kék póló", ["kék", "póló"], "<b>Kék</b> <b>póló</b>"),
            ("Kék póló", ["kék pó", "póló"], "<b>Kék póló</b>"),  # overlapping
            ("anana", ["ana"], "<b>anana</b>"),
            ("Kék póló", ["zöld"], "Kék póló"),
            ("Kék póló", [], "Kék póló"),
            ("Kék póló", [""], "Kék póló"),
            ("", ["póló"], ""),
        ],
    )
    def test_marks_every_occurrence(self, title, terms, expected):
        assert bold_terms(title, terms) == expected

    def test_separate_accents_stay_with_their_letter(self):
        title = unicodedata.normalize("NFD", "Kék póló új")
        expected = unicodedata.normalize("NFD", "Kék <b>póló</b> új")
        assert bold_terms(title, ["polo"]) == expected

    def test_titles_are_escaped(self):
        title = "<img src=x> R&B <b>póló</b>"
        assert bold_terms(title, ["b", "póló"]) == (
            "&lt;img src=x&gt; R&amp;<b>B</b> &lt;<b>b</b>&gt;<b>póló</b>&lt;/<b>b</b>&gt;"
        )

    @pytest.mark.parametrize("title", ["ŐRÜLT jó ÁRVÍZTŰRŐ!", "İstanbul póló", "ﬁnom ½ Ⅳ ß"])
    def test_finds_what_the_searches_match(self, title):
        scraper = pm.VateraScraper(None)
        for start in range(len(title)):
            for end in range(start + 1, len(title) + 1):
                term = title[start:end]
                assert scraper.matches_search_terms(title, [term])
                marked = bold_terms(title, [term])
                assert "<b>" in marked
                assert html.unescape(re.sub("</?b>", "", marked)) == title


class TestHtmlBody:
    def html(self, **fields):
        ad = make_ad("Vatera", "1", "Kék póló", 15000)
        for name, value in fields.items():
            setattr(ad, name, value)
        return pm.MultiMarketplaceMonitor.build_notification_html([ad])

    def test_says_the_same_as_the_text(self):
        ads = [
            make_ad("Vatera", "1", "Kék  póló <új> & szép", 15000),
            make_ad("Moly", "2", "Könyv", 900),
        ]
        ads[0].old_price, ads[0].note, ads[0].matched_terms = 20000, "Nézd meg", ("póló",)
        _, text = pm.MultiMarketplaceMonitor.build_notification(ads)
        markup = pm.MultiMarketplaceMonitor.build_notification_html(ads)
        shown = html.unescape(re.sub("<[^>]+>", "", markup)).replace("\xa0", " ")
        assert shown.strip() == text.strip()
        assert markup.count("<br>") == text.count("\n")

    def test_the_search_term_is_bold_in_the_title(self):
        assert "1. Kék <b>póló</b><br>" in self.html(matched_terms=("póló",))

    def test_the_indent_survives(self):
        assert "<br>\n&nbsp;&nbsp; Ár: 15 000 Ft<br>" in self.html()

    def test_the_link_is_clickable(self):
        link = '<a href="https://example.com/?a=1&amp;b=2">https://example.com/?a=1&amp;b=2</a>'
        assert link in self.html(url="https://example.com/?a=1&b=2")

    @pytest.mark.parametrize("url", ["javascript:alert(1)", '"><script>x</script>'])
    def test_other_urls_are_only_text(self, url):
        markup = self.html(url=url)
        assert "<a " not in markup and "<script" not in markup

    def test_a_quote_cant_leave_the_link(self):
        assert '"https://example.com/&quot;onclick=x"' in self.html(
            url='https://example.com/"onclick=x'
        )


class TestMessage:
    CONFIG = {
        **{"smtp_server": "smtp.example.com", "smtp_port": 587},
        **{"sender_email": "a@example.com", "sender_password": "x"},
        "recipient_email": "b@example.com",
    }

    def sent(self, monkeypatch, *body):
        messages = []

        class FakeSMTP:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def starttls(self):
                pass

            def login(self, *args):
                pass

            def send_message(self, message):
                messages.append(email.message_from_bytes(message.as_bytes()))

        monkeypatch.setattr(email_notifier.smtplib, "SMTP", FakeSMTP)
        assert asyncio.run(EmailNotifier(self.CONFIG).send_notification("Tárgy", *body)) is True
        (message,) = messages
        parts = [
            (part.get_content_type(), part.get_payload(decode=True).decode("utf-8"))
            for part in message.get_payload()
        ]
        return message.get_content_type(), parts

    def test_both_versions_the_html_last(self, monkeypatch):
        # A mail client shows the last version it can display.
        assert self.sent(monkeypatch, "Póló", "<b>Póló</b>") == (
            "multipart/alternative",
            [("text/plain", "Póló"), ("text/html", "<b>Póló</b>")],
        )

    def test_text_only_without_html(self, monkeypatch):
        assert self.sent(monkeypatch, "Póló") == ("multipart/mixed", [("text/plain", "Póló")])
