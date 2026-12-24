"""Tests for the description / exclude_description filters: the comparison, the
decision table, the config gate, where each site's description comes from, and
when a listing's page is (not) downloaded. Network-free.
"""

import asyncio
import json
import logging
import time
import types

import pytest
from bs4 import BeautifulSoup

import product_monitor as pm
from product_monitor import description, health_check
from product_monitor.config import ConfigError
from product_monitor.description import (
    DescriptionError,
    DescriptionFilter,
    Verdict,
    html_to_text,
    judge,
    normalize,
    parse_filters,
)
from product_monitor.scrapers import vinted

SHIRT = [["kék"], ["L-es", "méret: L"]]


class TestNormalize:
    @pytest.mark.parametrize(
        "a, b",
        [
            ("15 bar", "15bar"),
            ("15\u00a0BAR", "15bar"),  # no-break space
            ("L-es", "L es"),
            ("L\u2011es", "l-es"),  # non-breaking hyphen
            ("KÉK", "kek"),
            ("X20 Ti", "x20ti"),
            ("Méret : L", "méret:L"),
            ("kávé\u00adfőző", "kávéfőző"),  # soft hyphen
            ("X20 (15 bar", "x20 15bar"),  # an opening bracket doesn't separate
        ],
    )
    def test_same_thing_written_differently(self, a, b):
        assert normalize(a) == normalize(b)

    @pytest.mark.parametrize(
        "text",
        [
            "X20, 15 bar",
            "X20/15 bar",
            "X20 / 15 bar",
            "X20\n15 bar",
            "X20\r\n15 bar",
            "X20 - 15 bar",
            "X20 \u2013 15 bar",
            "X20 + 15 bar",
            "(X20) 15 bar",
        ],
    )
    def test_separators_keep_neighbours_apart(self, text):
        assert normalize("x20 15bar") not in normalize(text)
        assert normalize("x20") in normalize(text)
        assert normalize("15bar") in normalize(text)

    def test_words_are_not_run_together(self):
        # "L-es" must not be found inside "széles"
        assert normalize("L-es") not in normalize("M-es póló, széles fazon")
        assert normalize("X20 15bar") not in normalize("x 2015 bar")


class TestJudge:
    @pytest.mark.parametrize("title", ["Sötétkék póló L-es", "Kék póló, XL-es", "KEK POLO, L es"])
    def test_every_group_satisfied(self, title):
        assert judge(title, "", SHIRT, []).verdict is Verdict.MATCH

    @pytest.mark.parametrize("title", ["Piros póló, L-es", "Kék póló, M-es", "Póló"])
    def test_a_group_without_a_hit_rejects(self, title):
        assert judge(title, "", SHIRT, []).verdict is Verdict.REJECT

    def test_title_and_description_count_together(self):
        assert judge("Póló", "Szín: Kék\nMéret: L", SHIRT, []).verdict is Verdict.MATCH
        assert judge("Kék póló", "L-es", SHIRT, []).verdict is Verdict.MATCH

    def test_a_term_does_not_span_title_and_description(self):
        assert judge("Kávéfőző X20", "15 bar", [["x20 15bar"]], []).verdict is Verdict.REJECT

    def test_only_description(self):
        assert judge("Gép", "15 bar", [["15bar", "20bar"]], []).verdict is Verdict.MATCH
        assert judge("Gép", "9 bar", [["15bar", "20bar"]], []).verdict is Verdict.REJECT

    def test_only_exclude_description(self):
        assert judge("Gép", "szép állapotban", [], ["hibás"]).verdict is Verdict.MATCH
        assert judge("Gép", "Hibás a pumpa", [], ["hibás"]).verdict is Verdict.REJECT

    @pytest.mark.parametrize(
        "text, verdict",
        [
            ("X20 15 bar", Verdict.MATCH),  # for it, nothing against it
            ("X20 9 bar", Verdict.REJECT),  # against it, nothing for it
            ("X20, 230 V", Verdict.UNCLEAR),  # neither
            ("X20 15 bar\nX20 9 bar", Verdict.UNCLEAR),  # both (two items in one)
        ],
    )
    def test_both_fields(self, text, verdict):
        assert judge("Kávéfőző", text, [["x20 15bar"]], ["x20 9bar"]).verdict is verdict

    def test_partly_satisfied_groups_are_not_satisfied(self):
        assert judge("Kék póló", "foltos", SHIRT, ["foltos"]).verdict is Verdict.REJECT
        assert judge("Kék póló", "", SHIRT, ["foltos"]).verdict is Verdict.UNCLEAR

    def test_reason_names_the_terms(self):
        result = judge("X20 15 bar", "X20 9 bar", [["x20 15bar", "20bar"]], ["x20 9bar"])
        assert (result.found, result.against) == (("x20 15bar",), ("x20 9bar",))
        assert "x20 15bar" in result.reason() and "x20 9bar" in result.reason()


class TestHtmlToText:
    def text(self, html, **kwargs):
        return html_to_text(BeautifulSoup(html, "html.parser"), **kwargs)

    def test_line_breaks_only_where_the_page_shows_them(self):
        html = "<p>X20 <b>15</b>\n bar</p><div>Szín: <i>kék</i><br/>L-es</div><ul><li>a</li><li>b</li></ul>"
        assert self.text(html) == "X20 15 bar\nSzín: kék\nL-es\na\nb"

    def test_table_cells_are_separate(self):
        assert self.text("<table><tr><td>X20</td><td>15 bar</td></tr></table>") == "X20\n15 bar"

    def test_source_line_breaks_can_be_kept(self):
        assert self.text("<span>X20\n15 bar</span>", keep_newlines=True) == "X20\n15 bar"

    def test_invisible_parts_are_skipped(self):
        html = "a<!-- x --><script>x</script><style>x</style><button>x</button>b"
        assert self.text(html) == "ab"

    def test_deep_nesting(self):
        html = "<span>" * 3000 + "mély" + "</span>" * 3000
        assert self.text(html) == "mély"


class TestConfig:
    def search(self, **extra):
        return {"site": "Vatera", "search_terms": ["póló"], "max_price": 5000, **extra}

    def test_absent_or_empty_means_no_filter(self):
        for extra in ({}, {"description": [], "exclude_description": []}, {"description": None}):
            config = pm.MonitorConfig.from_dict({"searches": [self.search(**extra)]})
            assert config.searches[0].filters_description is False

    def test_flat_list_is_one_group(self):
        assert parse_filters(self.search(description=["a", "b"])) == ([["a", "b"]], [])

    def test_list_of_lists_is_kept(self):
        config = pm.MonitorConfig.from_dict(
            {"searches": [self.search(description=SHIRT, exclude_description=["foltos"])]}
        )
        search = config.searches[0]
        assert (search.description, search.exclude_description) == (SHIRT, ["foltos"])
        assert search.filters_description is True

    @pytest.mark.parametrize(
        "extra",
        [
            {"description": "kék"},  # would be looked up letter by letter
            {"exclude_description": "kék"},
            {"description": [["kék"], "L-es"]},
            {"description": [["kék"], []]},
            {"description": ["kék", ""]},
            {"description": ["kék", " "]},  # would be found in everything
            {"description": ["kék", 5]},
            {"exclude_description": [["kék"]]},
            {"exclude_description": [""]},
        ],
    )
    def test_malformed_filters_are_refused(self, extra):
        with pytest.raises(ConfigError, match="description"):
            pm.MonitorConfig.from_dict({"searches": [self.search(**extra)]})

    @pytest.mark.parametrize("field", ["description", "exclude_description"])
    def test_moly_is_refused_with_the_reason(self, field, tmp_path):
        moly = {"site": "Moly", "url": "https://moly.hu/x", "max_price": 1, field: ["dedikált"]}
        path = tmp_path / "config.json"
        path.write_text(json.dumps({"searches": [self.search(), moly]}), encoding="utf-8")
        with pytest.raises(ConfigError) as error:
            pm.MonitorConfig.from_file(str(path))
        message = str(error.value)
        assert str(path) in message
        assert "2. keresés: Moly" in message and "robots.txt" in message

    def test_moly_without_the_fields_is_fine(self):
        moly = {"site": "Moly", "url": "https://moly.hu/x", "max_price": 1}
        assert pm.MonitorConfig.from_dict({"searches": [moly]}).searches[0].site == "Moly"

    def test_search_id_does_not_depend_on_the_filters(self):
        # it would orphan the listings already seen by an existing search
        plain = pm.SearchConfig("Vatera", ["póló"], 5000)
        filtered = pm.SearchConfig("Vatera", ["póló"], 5000, description=SHIRT)
        assert plain.get_search_id() == filtered.get_search_id()


class TestSites:
    """Each site's description, from fragments mirroring the live markup."""

    def test_hardverapro(self):
        html = """
        <div class="uad"><h1>Kávéfőző</h1>
          <div class="row no-gutters uad-details"><div><h2>9 000 Ft</h2></div><table>
            <tr><th>Állapot:</th><td>használt</td></tr>
            <tr><th>Márka:</th><td><a href="#">Példa</a></td></tr></table></div>
          <div class="rtif-content uad-content">
            <div class="mb-3 rtif-content"><p class="mgt0">Eladó.<br/>X20 15 bar</p><p>L-es</p></div>
            <span class="dropdown"><a>Megosztás</a></span></div>
          <div class="uad-list"><ul><li class="media"><h1>Másik: X20 9 bar</h1></li></ul></div>
        </div>"""
        assert pm.HardverAproScraper.parse_description(html) == (
            "Állapot: használt\nMárka: Példa\nEladó.\nX20 15 bar\nL-es"
        )

    def test_vatera(self):
        panel = """
        <div class="tab-pane active userprodbox" id="description-panel"><div>
          <h3>Termék sajátosságai</h3>
          <div class="tw-grid"><div>Márka:</div><div><a>Példa</a></div></div>
          <div class="tw-grid"><div>Méret:</div><div><a>L</a></div><div>Szín:</div><div>kék</div>
            <div class="tw-col-span-full"></div></div>
          <div class="prodbox" id="basic-info-panel-desktop"><div>
            <div>Fizetési mód:</div><div>Személyesen</div></div></div></div>
          <div><h3>Eladó leírása a termékről</h3><div><p>Szép póló.</p><p>Alig hordott</p></div></div>
        </div>"""
        expected = "Márka: Példa\nMéret: L\nSzín: kék\nSzép póló.\nAlig hordott"
        # the live page holds the panel twice (desktop + mobile)
        assert pm.VateraScraper.parse_description(panel * 2) == expected

    def test_vatera_without_attributes(self):
        html = '<div id="description-panel"><h3>Eladó leírása a termékről</h3><div>Szép</div></div>'
        assert pm.VateraScraper.parse_description(html) == "Szép"

    def test_vinted(self):
        html = """
        <div class="details-list__item u-flexbox" data-testid="item-attributes-size">
          <div class="details-list__item-value"><span>Méret</span></div>
          <div class="details-list__item-value" itemprop="size"><span>L<button>?</button></span></div>
        </div>
        <div class="details-list__item details-list--actions"><button>Vásárlás</button></div>
        <div class="u-text-wrap" itemprop="description"><span>Kék póló.\nAlig hordott</span></div>
        <div>Másik termék: piros</div>"""
        assert vinted.item_description(html) == "Méret: L\nKék póló.\nAlig hordott"

    def test_jofogas_comes_with_the_result_list(self):
        item = {
            "list_id": 1,
            "subject": "Póló",
            "body": "Kék póló<br>Alig <b>hordott</b>",
            "price": {"value": 1000},
            "url": "https://www.jofogas.hu/1.htm",
            "parameters": [
                {"key": "city", "label": "Helység", "values": [{"label": "Kékes"}]},
                {"key": "size", "label": "Méret", "values": [{"label": "L"}]},
                {"key": "type", "label": "Típus", "values": [{"label": "a"}, {"label": "b"}]},
            ],
        }
        scraper = pm.JofogasScraper(session=None)
        search = pm.SearchConfig("Jofogas", ["póló"], 5000)
        ad = scraper.process_ad_item(item, search)
        assert ad.description == "Méret: L\nTípus: a, b\nKék póló\nAlig hordott"

        del item["body"]  # a redesign: must turn into an error, not into ""
        ad = scraper.process_ad_item(item, search)
        assert ad.description is None
        with pytest.raises(DescriptionError):
            asyncio.run(scraper.fetch_description(ad))

    @pytest.mark.parametrize(
        "parse",
        [
            pm.HardverAproScraper.parse_description,
            pm.VateraScraper.parse_description,
            vinted.item_description,
        ],
    )
    def test_a_page_without_a_description_is_an_error(self, parse):
        with pytest.raises(DescriptionError):
            parse("<html><body><h1>Karbantartás</h1></body></html>")

    def test_vinted_reuses_the_page_of_the_seller_check(self):
        html = (
            r"\"feedback_count\":20,\"feedback_reputation\":0.98"
            '<div itemprop="description"><span>L-es</span></div>'
        )
        scraper = pm.VintedScraper(session=None)
        loaded = []

        async def paced_get(url, referer=None):
            loaded.append(url)
            return html

        scraper._paced_get = paced_get
        ad = make_ad(site="Vinted")
        assert asyncio.run(scraper._seller_trusted(ad.url, describe=ad)) is True
        assert (ad.description, len(loaded)) == ("L-es", 1)


def make_ad(ad_id="1", price=1000, title="Kék póló", site="Fake", **extra):
    return pm.Advertisement(
        id=f"{site}_{ad_id}",
        title=title,
        price=price,
        url=f"https://example.com/items/{ad_id}",
        site=site,
        first_seen="2026-01-01T00:00:00",
        last_seen="2026-01-01T00:00:00",
        **extra,
    )


class FakeScraper:
    """Serves descriptions from a dict; an exception instance is raised."""

    def __init__(self, pages, ads=()):
        self.pages = pages
        self.ads = list(ads)
        self.loaded = []

    async def fetch_advertisements(self, search_config):
        return [make_ad(ad.id.split("_")[1], ad.price, ad.title) for ad in self.ads]

    async def fetch_description(self, ad):
        self.loaded.append(ad.id)
        await asyncio.sleep(0)
        page = self.pages[ad.id]
        if isinstance(page, Exception):
            raise page
        return page


SEARCH = pm.SearchConfig(
    "Fake", ["póló"], 5000, description=[["L-es"]], exclude_description=["M-es"]
)


def apply(f, scraper, ads, seen=None, search=SEARCH):
    return asyncio.run(f.apply(scraper, search, ads, seen or {}))


class TestDescriptionFilter:
    def test_keeps_drops_and_marks(self):
        scraper = FakeScraper({"Fake_1": "L-es", "Fake_2": "M-es", "Fake_3": "szép"})
        kept = apply(DescriptionFilter(), scraper, [make_ad("1"), make_ad("2"), make_ad("3")])
        assert [(ad.id, ad.note) for ad in kept] == [
            ("Fake_1", ""),
            ("Fake_3", description.NOTE_UNCLEAR),
        ]

    def test_a_page_is_not_downloaded_in_every_cycle(self):
        f, scraper = DescriptionFilter(), FakeScraper({"Fake_1": "M-es"})
        for _ in range(3):
            assert apply(f, scraper, [make_ad()]) == []
        assert scraper.loaded == ["Fake_1"]

    @pytest.mark.parametrize("edited", [{"price": 900}, {"price": 1100}, {"title": "Kék póló!"}])
    def test_an_edited_listing_is_read_again(self, edited):
        f, scraper = DescriptionFilter(), FakeScraper({"Fake_1": "M-es"})
        apply(f, scraper, [make_ad()])
        scraper.pages["Fake_1"] = "L-es"
        assert len(apply(f, scraper, [make_ad(**edited)])) == 1

    def test_a_cached_description_expires(self, monkeypatch):
        f, scraper = DescriptionFilter(), FakeScraper({"Fake_1": "M-es"})
        apply(f, scraper, [make_ad()])
        now = time.monotonic()
        monkeypatch.setattr(
            description.time, "monotonic", lambda: now + description.CACHE_TTL_SECONDS + 1
        )
        apply(f, scraper, [make_ad()])
        assert len(scraper.loaded) == 2

    def test_the_cache_is_bounded(self, monkeypatch):
        monkeypatch.setattr(description, "_CACHE_MAX_SIZE", 2)
        f = DescriptionFilter()
        scraper = FakeScraper({f"Fake_{i}": "M-es" for i in range(4)})
        apply(f, scraper, [make_ad(str(i)) for i in range(4)])
        assert list(f._cache) == ["Fake_2", "Fake_3"]

    def test_two_searches_finding_the_same_listing_load_it_once(self):
        f, scraper = DescriptionFilter(), FakeScraper({"Fake_1": "L-es"})

        async def both():
            return await asyncio.gather(
                *(f.apply(scraper, SEARCH, [make_ad()], {}) for _ in range(2))
            )

        assert [len(kept) for kept in asyncio.run(both())] == [1, 1]
        assert scraper.loaded == ["Fake_1"]

    def test_a_failed_download_is_retried_not_lost(self, caplog):
        f, scraper = DescriptionFilter(), FakeScraper({"Fake_1": TimeoutError(), "Fake_2": "L-es"})
        with caplog.at_level(logging.WARNING):
            kept = apply(f, scraper, [make_ad("1"), make_ad("2")])
        assert [ad.id for ad in kept] == ["Fake_2"]  # the others still go through
        assert "TimeoutError" in caplog.text and "https://example.com/items/1" in caplog.text
        scraper.pages["Fake_1"] = "L-es"
        assert [ad.id for ad in apply(f, scraper, [make_ad("1")])] == ["Fake_1"]

    def test_a_description_at_hand_is_used(self):
        scraper = FakeScraper({})
        kept = apply(DescriptionFilter(), scraper, [make_ad(description="L-es")])
        assert len(kept) == 1 and scraper.loaded == []

    @pytest.mark.parametrize("price", [1000, 1100])
    def test_a_reported_listing_is_not_looked_at_again(self, price):
        scraper = FakeScraper({})
        ad = make_ad(price=price)
        assert apply(DescriptionFilter(), scraper, [ad], {ad.id: make_ad()}) == [ad]
        assert scraper.loaded == []

    @pytest.mark.parametrize(
        "page, expected",
        [
            ("L-es", [(900, "")]),
            ("szép", [(900, description.NOTE_UNCLEAR)]),
            ("M-es", []),
            (TimeoutError(), []),
        ],
    )
    def test_a_cheaper_reported_listing_is_judged_like_a_new_one(self, page, expected):
        ad = make_ad(price=900)
        for seen in ({}, {ad.id: make_ad()}):
            kept = apply(DescriptionFilter(), FakeScraper({ad.id: page}), [ad], seen)
            assert [(k.price, k.note) for k in kept] == expected


class FakeNotifier:
    def __init__(self):
        self.sent = []

    async def send_notification(self, subject, body, html=None):
        self.sent.append((subject, body))
        self.html = html


def make_monitor(tmp_path, scraper, *searches):
    config = pm.MonitorConfig.from_dict(
        {"searches": [{"site": "Fake", "max_price": 5000, **s} for s in searches]}
    )
    m = pm.MultiMarketplaceMonitor(config, str(tmp_path))
    m.scrapers = {"Fake": scraper}
    m.email_notifier = FakeNotifier()
    return m


def cycle(m):
    """One round of searches; returns the emails it sent."""

    async def run():
        await m.check_new_advertisements()
        await asyncio.gather(*m._email_tasks)

    m.email_notifier.sent.clear()
    asyncio.run(run())
    return [body for _, body in m.email_notifier.sent]


class TestWholeCycle:
    """check_new_advertisements() from the searches to the email."""

    FILTERED = {"description": ["L-es"], "exclude_description": ["M-es"]}

    def test_reported_dropped_and_marked(self, tmp_path):
        ads = [make_ad("1", title="Egy"), make_ad("2", title="Kettő"), make_ad("3", title="Három")]
        scraper = FakeScraper({"Fake_1": "L-es", "Fake_2": "M-es", "Fake_3": "szép"}, ads)
        m = make_monitor(tmp_path, scraper, self.FILTERED)
        (body,) = cycle(m)
        assert "Egy" in body and "Kettő" not in body and "Három" in body
        assert body.count(description.NOTE_UNCLEAR) == 1
        assert body.index(description.NOTE_UNCLEAR) > body.index("Három")
        assert set(m.seen_ads) == {"Fake_1", "Fake_3"}
        assert cycle(m) == []
        assert sorted(scraper.loaded) == ["Fake_1", "Fake_2", "Fake_3"]  # once each

    def test_unreadable_description_comes_up_again(self, tmp_path):
        scraper = FakeScraper({"Fake_1": TimeoutError()}, [make_ad("1")])
        m = make_monitor(tmp_path, scraper, self.FILTERED)
        assert cycle(m) == [] and m.seen_ads == {}
        scraper.pages["Fake_1"] = "L-es"
        assert len(cycle(m)) == 1

    def test_a_search_without_the_fields_loads_nothing(self, tmp_path):
        scraper = FakeScraper({}, [make_ad("1")])
        assert len(cycle(make_monitor(tmp_path, scraper, {}))) == 1
        assert scraper.loaded == []

    @pytest.mark.parametrize("order", [1, -1])
    def test_the_note_stays_if_another_search_had_no_doubt(self, tmp_path, order):
        # e.g. an advert for several items, one of which fits the other search
        scraper = FakeScraper({"Fake_1": "szép"}, [make_ad("1")])
        searches = [self.FILTERED, {"description": ["szép"]}][::order]
        (body,) = cycle(make_monitor(tmp_path, scraper, *searches))
        assert body.count("Kék póló") == 1
        assert body.count(description.NOTE_UNCLEAR) == 1

    def test_the_terms_of_every_search_that_found_it_are_bold(self, tmp_path):
        scraper = FakeScraper({"Fake_1": "M-es"}, [make_ad("1", title="Szép kék póló, új")])
        turned_down = {"search_terms": ["szép"], "description": ["L-es"]}
        searches = [{"search_terms": ["kék"]}, {"search_terms": ["póló"]}, turned_down]
        m = make_monitor(tmp_path, scraper, *searches)
        (body,) = cycle(m)
        assert "1. Szép kék póló, új\n" in body
        assert "1. Szép <b>kék</b> <b>póló</b>, új<br>" in m.email_notifier.html

    def test_every_price_drop_is_emailed(self, tmp_path):
        scraper = FakeScraper({}, [make_ad("1", price=3000)])
        m = make_monitor(tmp_path, scraper, {})
        assert len(cycle(m)) == 1
        for price, emailed in [(2990, True), (2990, False), (3500, False), (3000, True)]:
            before = m.seen_ads["Fake_1"].price
            scraper.ads = [make_ad("1", price=price)]
            bodies = cycle(m)
            assert len(bodies) == emailed
            if emailed:
                now, old = (f"{p:_} Ft".replace("_", " ") for p in (price, before))
                assert f"Ár: {now} (olcsóbb lett, eddig {old})" in bodies[0]

    @pytest.mark.parametrize("page", ["M-es", TimeoutError()])
    def test_a_price_drop_that_no_longer_fits_is_not_emailed(self, tmp_path, page):
        scraper = FakeScraper({"Fake_1": "L-es"}, [make_ad("1", price=3000)])
        m = make_monitor(tmp_path, scraper, self.FILTERED)
        assert len(cycle(m)) == 1

        scraper.ads, scraper.pages["Fake_1"] = [make_ad("1", price=2500)], page
        assert cycle(m) == []
        assert m.seen_ads["Fake_1"].price == 3000  # the last one the user was told

        scraper.ads, scraper.pages["Fake_1"] = [make_ad("1", price=2400)], "L-es"
        (body,) = cycle(m)
        assert "Ár: 2 400 Ft (olcsóbb lett, eddig 3 000 Ft)" in body

    def test_an_unreadable_price_drop_comes_up_again(self, tmp_path):
        scraper = FakeScraper({"Fake_1": "L-es"}, [make_ad("1", price=3000)])
        m = make_monitor(tmp_path, scraper, self.FILTERED)
        cycle(m)
        scraper.ads, scraper.pages["Fake_1"] = [make_ad("1", price=2500)], TimeoutError()
        assert cycle(m) == []
        scraper.pages["Fake_1"] = "L-es"
        (body,) = cycle(m)
        assert "Ár: 2 500 Ft (olcsóbb lett, eddig 3 000 Ft)" in body

    def test_the_saved_file_keeps_its_format(self, tmp_path):
        # An older version can't load a file with keys it doesn't know: it would
        # start with an empty database and email every listing again.
        scraper = FakeScraper({"Fake_1": "szép"}, [make_ad("1")])
        cycle(make_monitor(tmp_path, scraper, self.FILTERED))
        saved = json.loads((tmp_path / "seen-products.json").read_text(encoding="utf-8"))
        assert list(saved["Fake_1"]) == [
            *("id", "title", "price", "url", "site", "search_id", "first_seen", "last_seen")
        ]


class _Response:
    def __init__(self, url, text):
        self.url = types.SimpleNamespace(path=url.split("example.com")[-1].split("?")[0])
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        return None

    async def text(self, encoding=None):
        return self._text


class _Session:
    """Answers with `landings` one after the other (the last one repeats)."""

    def __init__(self, landings):
        self.landings = list(landings)
        self.times = []

    def get(self, url, **kwargs):
        self.times.append(time.monotonic())
        landing = self.landings.pop(0) if len(self.landings) > 1 else self.landings[0]
        return _Response(landing or url, HA_CARD)


HA_CARD = """<ul><li class="media" data-uadid="5"><h1><a href="/apro/x/friss.html">Kék póló</a></h1>
<div class="uad-price"><span class="text-nowrap">1 000 Ft</span></div></li></ul>"""
HA_FRONT = "https://example.com/aprok/index.html"


class TestHardverAproSearchRedirect:
    SEARCH = pm.SearchConfig("HardverApro", [], 5000, url="https://example.com/aprok/keres.php?a=1")

    def fetch(self, landings, url=None):
        scraper = pm.HardverAproScraper(_Session(landings))
        scraper.crawl_delay = scraper.search_retry_delay = 0
        search = pm.SearchConfig("HardverApro", [], 5000, url=url) if url else self.SEARCH
        return asyncio.run(scraper.fetch_advertisements(search)), scraper.session

    def test_front_page_is_not_taken_for_the_result(self):
        ads, session = self.fetch([HA_FRONT, HA_FRONT, None])
        assert len(ads) == 1 and len(session.times) == 3

    def test_gives_up_with_an_error_not_with_the_front_page(self, caplog):
        with caplog.at_level(logging.ERROR):
            ads, session = self.fetch([HA_FRONT])
        assert ads == [] and len(session.times) == 3
        assert "/aprok/index.html" in caplog.text

    def test_a_category_url_may_be_watched_as_is(self):
        ads, session = self.fetch([HA_FRONT], url="https://example.com/aprok/")
        assert len(ads) == 1 and len(session.times) == 1


class TestCrawlDelay:
    def test_the_sites_that_ask_for_it_have_it(self):
        assert pm.HardverAproScraper.crawl_delay >= 1
        assert pm.MolyScraper.crawl_delay >= 1

    def test_requests_go_out_one_by_one(self):
        """Searches and listing pages alike, across concurrent searches."""
        scraper = pm.HardverAproScraper(_Session([None]))
        scraper.crawl_delay = 0.05
        search = TestHardverAproSearchRedirect.SEARCH

        async def run():
            await asyncio.gather(
                scraper.fetch_advertisements(search),
                scraper.fetch_advertisements(search),
                scraper.get_page("https://example.com/apro/x/friss.html"),
            )

        asyncio.run(run())
        times = scraper.session.times
        assert len(times) == 3
        assert all(b - a >= 0.05 for a, b in zip(times, times[1:]))


class TestHealthCheck:
    CHECK = {
        "site": "Fake",
        "raw_counter": lambda html: 1,
        "search_config": pm.SearchConfig("Fake", [], 5000, url="https://example.com"),
    }

    def check(self, page, searches):
        scraper = FakeScraper({"Fake_1": page}, [make_ad("1")])

        async def nothing(*args):
            return ""

        scraper.prepare = scraper.get_search_page = nothing
        config = (
            types.SimpleNamespace()
            if searches is None
            else pm.MonitorConfig.from_dict(
                {"searches": [{"site": "Fake", "max_price": 1, **s} for s in searches]}
            )
        )
        monitor = types.SimpleNamespace(config=config, scrapers={"Fake": scraper})
        return asyncio.run(health_check._check_site_once(monitor, self.CHECK)), scraper.loaded

    @pytest.mark.parametrize("searches", [[{"description": ["L-es"]}], None])
    def test_an_unreadable_description_is_a_failure(self, searches):
        result, _ = self.check(DescriptionError("nincs leírás"), searches)
        assert health_check.is_failure(result) and "nincs leírás" in result["error"]
        result, _ = self.check("szép", searches)
        assert not health_check.is_failure(result)

    def test_not_checked_when_no_search_needs_it(self):
        result, loaded = self.check(DescriptionError("nincs leírás"), [{}])
        assert not health_check.is_failure(result) and loaded == []
