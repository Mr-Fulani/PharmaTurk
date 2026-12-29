"""Парсер Myvitamins на сохранённых фрагментах настоящих страниц (28.12.2026), без сети.

От страниц оставлены блоки, которые читает парсер: ``ld+json`` (без отзывов покупателей),
``<view-more-pagination>``, раскрывающиеся блоки описания и скрипт с ``masterData``.
Список — страницы 1, 2, 4 (последняя) и 5 (за концом) раздела «все товары A–Z».
Карточки: коллаген (две фасовки, у каждой своя страница), порошок Hydrate (два вкуса),
витамин D3 (четыре фасовки, веганская и желатиновая капсула), берберин и креатин
(одна фасовка, бренд Myprotein), набор и цифровой гид (не загружаются).
Товара «нет в наличии» 28.12.2026 на сайте не нашлось — он получен правкой фикстуры в тесте.
"""

import json
import re
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from apps.catalog.models import Category, Product
from apps.http_errors import SourceRateLimitedError
from apps.scrapers.base.offers import (
    MalformedOfferResponse,
    OfferAvailability,
    OfferCheckContext,
    OfferNotFound,
    OfferSourceUnavailable,
)
from apps.scrapers.base.scraper import CategoryPageNotFoundError, ScraperAccessBlockedError
from apps.scrapers.models import ListingSnapshot, ScraperConfig, ScrapingSession
from apps.scrapers.modes import PARSER_MODES
from apps.scrapers.parsers.myvitamins import (
    SKIP_BUILD_YOUR_OWN,
    SKIP_BUNDLE,
    SKIP_NO_PACK,
    SKIP_SUBSCRIPTION,
    MyvitaminsFormatError,
    MyvitaminsParser,
    facts_description,
    html_to_text,
    main_pack,
    nutrition_facts,
    skip_reason,
)
from apps.scrapers.parsers.registry import get_parser
from apps.scrapers.services import ScraperIntegrationService

FIXTURES = Path(__file__).parent / "test_fixtures" / "myvitamins"
SITE = "https://www.myvitamins.com"
ALL = "/c/product-a-z/"
COLLAGEN = "/p/myvitamins-collagen-capsules/11338775/"
HYDRATE = "/p/sports-nutrition/hydrate-electrolyte-powder/17709009/"
D3 = "/p/sports-nutrition/vitamin-d3-softgels/10530530/"
GUMMIES = "/p/vitamins/multivitamin-gummies/12088106/"
BERBERINE = "/p/sports-nutrition/berberine-capsules/17164965/"
CREAPURE = "/p/sports-nutrition/myprotein-creapure-micronized-creatine/10574930/"
BUNDLE = "/p/sports-nutrition/beauty-basics-bundle/13463054/"
GUIDE = "/p/sports-nutrition/the-beauty-guide/15431783/"
MARINE = "/p/sports-nutrition/myvitamins-marine-collagen/12376959/"
PAGES = {
    ALL: "list_page1.html",
    f"{ALL}?pageNumber=2": "list_page2.html",
    f"{ALL}?pageNumber=4": "list_page4_last.html",
    f"{ALL}?pageNumber=5": "list_page5_past_end.html",
    COLLAGEN: "card_collagen_capsules.html",
    f"{COLLAGEN}?variation=11338776": "card_collagen_capsules.html",
    f"{COLLAGEN}?variation=13715636": "card_collagen_capsules_variation_13715636.html",
    HYDRATE: "card_hydrate_powder.html",
    f"{HYDRATE}?variation=17709013": "card_hydrate_powder_variation_17709013.html",
    D3: "card_vitamin_d3_softgels.html",
    f"{D3}?variation=11041122": "card_vitamin_d3_softgels_variation_11041122.html",
    GUMMIES: "card_multivitamin_gummies.html",
    BERBERINE: "card_berberine_single.html",
    CREAPURE: "card_creapure_myprotein.html",
    BUNDLE: "card_beauty_basics_bundle.html",
    GUIDE: "card_beauty_guide_digital.html",
    MARINE: "card_marine_collagen.html",
}


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    """Паузы парсера (2,5 с между запросами, ожидание на 429) — без настоящего сна."""
    from apps.scrapers.parsers import myvitamins

    waits = []
    monkeypatch.setattr(myvitamins.time, "sleep", waits.append)
    monkeypatch.setattr(myvitamins.MyvitaminsParser, "_last_request_at", 0.0)
    return waits


def _fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def _parser(extra=None):
    """Парсер, который отвечает сохранёнными страницами и запоминает запрошенные адреса.

    Адрес без фикстуры отвечает как снятая страница (None, то есть 404).
    """
    parser = MyvitaminsParser()
    pages = {path: _fixture(name) for path, name in PAGES.items()}
    pages.update(extra or {})
    parser.requested = []

    def fake_request(url, **kwargs):
        parsed = httpx.URL(url)
        key = parsed.path + (f"?{parsed.query.decode()}" if parsed.query else "")
        parser.requested.append(key)
        return pages.get(key)

    parser._make_request = fake_request
    return parser


def _http_parser(handler):
    """Парсер с подменённым транспортом: проверяется настоящий ``_make_request``."""
    parser = MyvitaminsParser()
    parser.client = httpx.Client(transport=httpx.MockTransport(handler), headers=parser.default_headers)
    return parser


def _ld_offers(fixture_name):
    """Цены из ``ld+json`` карточки: номер фасовки → (цена, зачёркнутая цена)."""
    offers = {}
    for raw in re.findall(r'<script type="application/ld\+json">(.*?)</script>', _fixture(fixture_name), re.S):
        for node in json.loads(raw).get("@graph", []):
            for variant in node.get("hasVariant", []):
                specs = variant["offers"]["priceSpecification"]
                struck = [s["price"] for s in specs if s.get("priceType", "").endswith("StrikethroughPrice")]
                offers[variant["sku"]] = (variant["offers"]["price"], struck[0] if struck else None)
    return offers


# --- карточка ----------------------------------------------------------------------


def test_card_with_two_packs_gives_two_products():
    parser = _parser()

    products = parser.parse_product_detail(SITE + COLLAGEN)

    assert parser.requested == [COLLAGEN, f"{COLLAGEN}?variation=13715636"]
    assert [p.external_id for p in products] == ["myvitamins-11338776", "myvitamins-13715636"]
    big, small = products
    assert (big.name, small.name) == ("Myvitamins Collagen Capsules 90Capsules", "Myvitamins Collagen Capsules 30Capsules")
    assert (big.price, big.old_price, small.price, small.old_price) == (8.0, 15.99, 3.0, 5.99)
    assert {p.currency for p in products} == {"GBP"}
    assert (big.barcode, small.barcode) == ("5056104501610", "5059883178868")
    assert big.attributes["barcode"] == big.barcode
    assert (big.sku, small.sku) == ("11338776", "13715636")
    assert big.url == f"{SITE}{COLLAGEN}?variation=11338776"
    assert small.url == f"{SITE}{COLLAGEN}?variation=13715636"
    assert big.is_available is True and big.stock_quantity == 1000
    assert (big.brand, big.category, big.source) == ("Myvitamins", "supplements", "myvitamins")
    assert big.attributes["options"] == {"Amount": "90Capsules"} and big.attributes["pack"] == "90Capsules"
    assert big.attributes["myvitamins_group_id"] == "11338775"
    assert big.attributes["range"] == "Vitamins"
    # Зачёркнутая цена — та же, что магазин сам размечает как StrikethroughPrice.
    assert _ld_offers("card_collagen_capsules.html") == {"11338776": (8, 15.99), "13715636": (3, 5.99)}


def test_gallery_is_the_pack_own_photos_not_recommendations():
    big, small = _parser().parse_product_detail(SITE + COLLAGEN)

    assert len(big.images) == 5 and len(small.images) == 5
    assert all("/productimg/original/11338776-" in url for url in big.images)
    assert all("/productimg/original/13715636-" in url for url in small.images)


def test_texts_go_to_source_tabs_and_description_is_not_empty():
    product = _parser().parse_product_detail(SITE + COLLAGEN)[0]
    tabs = product.attributes["source_tabs"]

    assert set(tabs) == {"product_info", "supplement_indications", "ingredients"}
    assert "400mg of hydrolysed collagen per serving." in tabs["supplement_indications"]["text"]
    assert tabs["ingredients"]["text"].startswith("Ingredients: Hydrolysed Bovine Collagen Peptide")
    assert "May contain Milk" in tabs["ingredients"]["text"]
    info = tabs["product_info"]["text"]
    assert "Suggested Use:\nConsume one capsule daily." in info
    # Строка таблицы «на порцию» — одной строкой, ячейки через тире.
    assert "Collagen — 400.0mg — -" in info
    assert "COLLAGEN FOOD SUPPLEMENT CAPSULES." in info
    assert tabs["product_info"]["url"] == product.url
    # Текст магазина остаётся только в source_tabs; описание карточки — факты (решение владельца 29.12.2026).
    assert "What Are Myvitamins Collagen Capsules?" in info
    assert product.description == (
        "Myvitamins Collagen Capsules — пищевая добавка.\n"
        "Фасовка: 90 Capsules.\n"
        "В порции (1 Capsule): Collagen — 400.0mg."
    )
    assert product.attributes["nutrition_per_serving"] == [{"name": "Collagen", "amount": "400.0mg"}]
    assert product.attributes["serving"] == "1 Capsule"
    assert "<" not in info and "&nbsp;" not in info


def test_each_pack_has_its_own_composition():
    """Желатиновая и веганская капсула витамина D3 — разные составы на разных страницах."""
    parser = _parser()

    products = parser.parse_product_detail(SITE + D3)

    # Две из четырёх фасовок в фикстурах; страницы остальных отвечают 404 и пропускаются.
    assert parser.requested == [
        D3, f"{D3}?variation=10530531", f"{D3}?variation=11041122", f"{D3}?variation=13121921",
    ]
    by_id = {p.external_id: p for p in products}
    assert set(by_id) == {"myvitamins-11041122", "myvitamins-13123307"}
    gelatin, vegan = by_id["myvitamins-11041122"], by_id["myvitamins-13123307"]
    assert gelatin.name == "Myvitamins Vitamin D3 Softgels Non-Vegan 360Softgels"
    assert gelatin.attributes["options"] == {"Flavour": "Non-Vegan", "Amount": "360Softgels"}
    assert "Beef Gelatine" in gelatin.attributes["source_tabs"]["ingredients"]["text"]
    assert "Beef Gelatine" not in vegan.attributes["source_tabs"]["ingredients"]["text"]
    assert "Carrageenan" in vegan.attributes["source_tabs"]["ingredients"]["text"]
    assert "Vitamin D — 63μg — 1260" in gelatin.attributes["source_tabs"]["product_info"]["text"]


def test_variation_link_loads_one_pack_with_one_request():
    parser = _parser()

    products = parser.parse_product_detail(f"{SITE}{D3}?variation=11041122")

    assert parser.requested == [f"{D3}?variation=11041122"]
    assert [p.external_id for p in products] == ["myvitamins-11041122"]
    assert (products[0].price, products[0].old_price) == (8.0, 15.99)


def test_flavours_are_separate_products():
    products = _parser().parse_product_detail(SITE + HYDRATE)

    assert [p.name for p in products] == [
        "Myvitamins Hydrate | Electrolyte Powder Summer Berries 90G",
        "Myvitamins Hydrate | Electrolyte Powder Apple & Kiwi 90G",
    ]
    assert [p.attributes["flavour"] for p in products] == ["Summer Berries", "Apple & Kiwi"]
    # Полная строка фасовки магазина остаётся в атрибутах.
    assert products[0].attributes["pack"] == "90G - 20servings"
    assert products[0].attributes["myvitamins_variant_title"] == (
        "Hydrate | Electrolyte Powder - 90G - 20servings - Summer Berries"
    )
    assert [p.barcode for p in products] == ["5059883569192", "5059883569208"]


def test_single_pack_card_and_brand_from_the_page():
    """У товара с одной фасовкой номер фасовки не равен номеру товара; бренд — как на странице."""
    parser = _parser()

    products = parser.parse_product_detail(SITE + BERBERINE)

    assert parser.requested == [BERBERINE]
    assert len(products) == 1
    product = products[0]
    assert product.external_id == "myvitamins-17164969" and product.attributes["myvitamins_group_id"] == "17164965"
    assert product.name == "Myprotein Berberine Capsules 30CAPSULES"
    assert (product.price, product.old_price, product.barcode) == (10.0, 19.99, "5059883501161")
    assert product.brand == "Myprotein"
    # Состава на странице нет — раздела «ingredients» тоже нет, описание всё равно не пустое.
    assert "ingredients" not in product.attributes["source_tabs"]
    assert product.description


@pytest.mark.parametrize(
    "path, reason",
    [(BUNDLE, SKIP_BUNDLE), (GUIDE, SKIP_NO_PACK)],
)
def test_bundle_and_digital_guide_are_skipped_not_errors(path, reason):
    parser = _parser()

    assert parser.parse_product_detail(SITE + path) is None
    assert parser.skipped == {reason: 1} and parser.item_errors == 0
    assert reason in parser.stop_reason and parser.requested == [path]


def test_main_pack_is_weight_or_piece_count_not_servings():
    assert main_pack("90Capsules") == "90Capsules"
    assert main_pack("90G - 20servings") == "90G"
    assert main_pack("360G, 30servings") == "360G"
    assert main_pack("30CAPSULES, 30servings") == "30CAPSULES"
    assert main_pack("61 servings / 245Capsules") == "245Capsules"
    assert main_pack("20servings") == "20servings"
    assert main_pack("") == ""


def test_skip_rules():
    pack = [{"key": "Amount"}]
    assert skip_reason({"pageTitle": "Collagen Capsules", "options": pack}, "collagen-capsules") == ""
    assert skip_reason({"pageTitle": "Build Your Own", "options": pack, "isAdvancedBYOB": True}, "x") == (
        SKIP_BUILD_YOUR_OWN
    )
    assert skip_reason({"pageTitle": "Skin Duo", "options": pack}, "summer-skin-bundle") == SKIP_BUNDLE
    assert skip_reason({"pageTitle": "Monthly Subscription Box", "options": pack}, "box") == SKIP_SUBSCRIPTION
    assert skip_reason({"pageTitle": "The Wellness Guide", "options": []}, "the-wellness-guide") == SKIP_NO_PACK


def _collagen_with(old, new):
    page = _fixture("card_collagen_capsules.html")
    assert old in page
    return {COLLAGEN: page.replace(old, new)}


def test_out_of_stock_pack_keeps_its_price():
    parser = _parser(_collagen_with('"barcode":"5059883178868","inStock":true', '"barcode":"5059883178868","inStock":false'))

    big, small = parser.parse_product_detail(SITE + COLLAGEN)

    assert big.is_available is True
    assert small.is_available is False and small.stock_quantity == 0 and small.price == 3.0


def test_zero_price_means_not_published():
    parser = _parser(_collagen_with('"amount":"8.0"', '"amount":"0.0"'))

    big = parser.parse_product_detail(SITE + COLLAGEN)[0]

    assert big.price is None and big.old_price is None


def test_strikethrough_not_above_the_price_is_not_a_discount():
    parser = _parser(_collagen_with('"amount":"15.99"', '"amount":"8.0"'))

    assert parser.parse_product_detail(SITE + COLLAGEN)[0].old_price is None


def test_removed_card_is_skipped_not_an_error():
    parser = _parser()

    assert parser.parse_product_detail(f"{SITE}/p/snyat-s-prodazhi/123/") is None
    assert parser.item_errors == 0


@pytest.mark.parametrize(
    "old, new",
    [
        ("const masterData = ", "const pageData = "),  # блок данных пропал
        ('"currency":"GBP"', '"currency":"EUR"'),  # сайт показал цены другой страны
        ("</accordion-item>", "</details>"),  # блоки описания пропали
    ],
)
def test_layout_change_is_a_format_error_not_an_empty_success(old, new):
    parser = _parser(_collagen_with(old, new))

    with pytest.raises(MyvitaminsFormatError):
        parser.parse_product_detail(SITE + COLLAGEN)


def test_pack_page_showing_another_pack_is_a_format_error():
    """Сайт на ?variation=… вернул фасовку по умолчанию — её тексты чужой фасовке не подставляются."""
    parser = _parser({f"{COLLAGEN}?variation=13715636": _fixture("card_collagen_capsules.html")})

    with pytest.raises(MyvitaminsFormatError):
        parser.parse_product_detail(SITE + COLLAGEN)


def _store_sentences(product):
    """Фразы магазина из собранных разделов: строки от пяти слов, кроме строк таблицы."""
    lines = []
    for tab in product.attributes["source_tabs"].values():
        lines += [line.strip() for line in tab["text"].split("\n")]
    return [line for line in lines if len(line.split()) >= 5 and " — " not in line]


@pytest.mark.parametrize("path", [COLLAGEN, HYDRATE, D3, GUMMIES, BERBERINE, CREAPURE, MARINE])
def test_description_before_processing_has_no_store_sentences(path):
    for product in _parser().parse_product_detail(SITE + path):
        sentences = _store_sentences(product)
        assert len(sentences) >= 2
        assert product.description.strip() and "<" not in product.description
        assert not [sentence for sentence in sentences if sentence in product.description]
        assert product.description.startswith(f"{product.brand} ") and "пищевая добавка" in product.description


def test_facts_description_variant_pack_and_actives_without_macros():
    product = _parser().parse_product_detail(SITE + HYDRATE)[0]

    assert product.description == (
        "Myvitamins Hydrate | Electrolyte Powder — пищевая добавка.\n"
        "Вариант: Summer Berries.\n"
        "Фасовка: 90 G - 20 servings.\n"
        "В порции (1 Sachet (4.6g)): Biotin — 1000μg; Chloride — 499mg; Magnesium — 100.0mg; Potassium — 210.0mg; "
        "Sodium — 250mg; Zinc — 10.0mg; Sodium Hyaluronate — 120.0mg; Bamboo Extract — 65.0mg; Vitamin C — 80mg."
    )


def test_card_without_a_table_still_has_a_description():
    product = _parser().parse_product_detail(SITE + BERBERINE)[0]

    assert product.description == "Myprotein Berberine Capsules — пищевая добавка.\nФасовка: 30 CAPSULES, 30 servings."
    assert product.attributes["nutrition_per_serving"] == []


def test_nutrition_takes_the_serving_column_not_per_100g():
    """Морской коллаген: колонки «Per 100g» и «Per Serving» — в описание идёт порция (белок 9 г, а не 90 г)."""
    product = _parser().parse_product_detail(SITE + MARINE)[0]

    assert {"name": "Protein", "amount": "9g"} in product.attributes["nutrition_per_serving"]
    assert "Protein — 9g" in product.description and "90g" not in product.description
    assert "Fat — менее 0.1g" in product.description and "<" not in product.description


def test_nutrition_facts_rules():
    assert nutrition_facts("Per Daily Serving — 1 Capsule — %Reference Intake*\nCollagen — 400.0mg — -\n* NRV") == (
        "1 Capsule", [{"name": "Collagen", "amount": "400.0mg"}],
    )
    # Есть вещества — пищевая ценность не перечисляется; повтор строки не дублируется.
    table = "Typical Values — Per Daily Serving — %RI\nEnergy — 17kJ — -\nZinc — 10mg — 100\nZinc — 10mg — 100"
    assert nutrition_facts(table) == ("", [{"name": "Zinc", "amount": "10mg"}])
    # Только «на 100 г» или таблица без заголовков — фактов нет: чужую колонку за порцию не выдаём.
    assert nutrition_facts("Typical Values — Per 100g\nProtein — 90g") == ("", [])
    assert nutrition_facts("Protein — 90g — 9g") == ("", [])
    assert nutrition_facts("") == ("", [])
    assert facts_description("X Zinc", "", "", "", []) == "X Zinc — пищевая добавка."


def test_html_to_text_keeps_table_rows_together():
    html = "<p>Serving&nbsp;size</p><table><tr><td>Zinc</td>\n<td> 10mg </td><td></td></tr></table><ul><li>One</li><li>Two</li></ul>"

    assert html_to_text(html) == "Serving size\nZinc — 10mg\nOne\nTwo"


# --- список раздела ---------------------------------------------------------------


def test_parse_categories_is_the_all_products_section():
    parser = _parser()

    categories = parser.parse_categories()

    assert categories == [
        {"name": "Все товары (A–Z)", "url": SITE + ALL, "external_id": "product-a-z", "source": "myvitamins"}
    ]
    assert parser.requested == []  # список разделов известен заранее, запрос не нужен
    assert PARSER_MODES["myvitamins"]["category"] == SITE + ALL


def test_listing_page_opens_cards_and_skips_bundles_and_removed():
    """Первая страница: 28 строк, фикстур карточек пять (одна из них — набор), остальные отвечают 404."""
    parser = _parser()
    parser.max_products = None

    products = list(parser.parse_product_list(SITE + ALL, max_pages=1))

    assert parser.requested[0] == ALL
    assert [p.external_id for p in products] == [
        "myvitamins-11338776", "myvitamins-13715636",  # коллаген: две фасовки
        "myvitamins-11041122", "myvitamins-13123307",  # витамин D3: две фасовки из четырёх есть в фикстурах
        "myvitamins-12509513",  # жевательные мультивитамины: страница одной фасовки
        "myvitamins-10574931",  # креатин Myprotein
    ]
    assert len({p.external_id for p in products}) == len(products)
    assert parser.pages_processed == 1 and parser.has_more_pages is True and parser.next_start_page == 2
    assert parser.item_errors == 0 and parser.skipped == {SKIP_BUNDLE: 1}
    assert "набор — 1" in parser.stop_reason
    # Запрещённые robots.txt адреса не запрашиваются.
    assert not any(re.search(r"search=|sortBy=|facetFilters=|basket|checkout", path) for path in parser.requested)


def test_listing_continues_from_the_next_page_without_repeating_cards():
    parser = _parser()
    parser.max_products = None

    products = list(parser.parse_product_list(SITE + ALL, max_pages=1, start_page=2))

    assert parser.requested[0] == f"{ALL}?pageNumber=2"
    assert [p.external_id for p in products] == ["myvitamins-17164969"]
    assert parser.has_more_pages is True and parser.next_start_page == 3


def test_last_page_ends_the_section():
    parser = _parser()
    parser.max_products = None

    products = list(parser.parse_product_list(SITE + ALL, max_pages=3, start_page=4))

    # Морской коллаген: страница открытой фасовки есть, вторая отвечает 404; гид не загружается.
    assert [p.external_id for p in products] == ["myvitamins-16633271"]
    # Бренд уже стоит в названии магазина — второй раз не добавляется.
    assert products[0].name == "Myvitamins Marine Collagen Unflavoured 300G"
    assert parser.has_more_pages is False and "до конца" in parser.stop_reason
    assert parser.skipped == {SKIP_NO_PACK: 1}
    assert f"{ALL}?pageNumber=5" not in parser.requested


def test_page_past_the_end_ends_the_section_without_error():
    parser = _parser()

    assert list(parser.parse_product_list(SITE + ALL, max_pages=2, start_page=5)) == []
    assert parser.has_more_pages is False and "до конца" in parser.stop_reason


def test_listing_stops_at_product_limit():
    parser = _parser()
    parser.max_products = 3

    products = list(parser.parse_product_list(SITE + ALL, max_pages=5))

    assert len(products) == 3
    assert parser.has_more_pages is False and "лимит" in parser.stop_reason


def test_missing_section_and_not_a_section_link():
    with pytest.raises(CategoryPageNotFoundError):
        list(_parser().parse_product_list(f"{SITE}/c/net-takogo-razdela/", max_pages=1))
    with pytest.raises(CategoryPageNotFoundError):
        list(_parser().parse_product_list(SITE + COLLAGEN, max_pages=1))


def test_listing_without_items_block_is_a_format_error():
    parser = _parser({ALL: "<html><body><h1>New design</h1></body></html>"})

    with pytest.raises(MyvitaminsFormatError):
        list(parser.parse_product_list(SITE + ALL, max_pages=1))


def test_first_page_without_products_is_a_format_error():
    parser = _parser({ALL: _fixture("list_page5_past_end.html")})

    with pytest.raises(MyvitaminsFormatError):
        list(parser.parse_product_list(SITE + ALL, max_pages=1))


def test_layout_change_stops_the_listing():
    """Пять карточек подряд без блока данных — обход останавливается, а не «успех с нулём»."""
    broken = "<html><body>New design</body></html>"
    rows = re.findall(r'"url": "(/p/[^"]+)"', _fixture("list_page1.html"))
    parser = _parser({path: broken for path in rows})
    parser.max_products = None

    with pytest.raises(MyvitaminsFormatError):
        list(parser.parse_product_list(SITE + ALL, max_pages=1))
    assert parser.item_errors == 5


def test_url_kinds_and_registry():
    assert MyvitaminsParser.is_product_url(SITE + COLLAGEN)
    assert MyvitaminsParser.is_product_url(f"{SITE}{D3}?variation=11041122")
    assert MyvitaminsParser.is_category_url(SITE + ALL)
    assert MyvitaminsParser.is_category_url(f"{SITE}/c/your-needs/gummies/")
    assert not MyvitaminsParser.is_category_url(SITE + COLLAGEN)
    assert not MyvitaminsParser.is_product_url(SITE + ALL)
    assert not MyvitaminsParser.is_product_url("https://example.com" + COLLAGEN)
    assert get_parser("myvitamins") is MyvitaminsParser
    assert get_parser(SITE + COLLAGEN) is MyvitaminsParser


# --- вежливый режим ---------------------------------------------------------------


def test_requests_are_direct_honest_and_throttled(no_waits):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text="ok")

    parser = _http_parser(handler)
    MyvitaminsParser._last_request_at = __import__("time").monotonic()

    assert parser._make_request(SITE + COLLAGEN) == "ok"
    assert seen[0].headers["user-agent"] == "MudarobaBot/1.0 (+https://mudaroba.com)"
    assert seen[0].headers["accept-encoding"] == "gzip, deflate"
    assert parser.use_proxy is False and not parser.proxy_url
    assert len(no_waits) == 1 and 2.4 < no_waits[0] <= 2.5


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403, text="Forbidden"),
        httpx.Response(403, headers={"cf-mitigated": "challenge"}, text="<title>Just a moment...</title>"),
        httpx.Response(503, text='<script src="/cdn-cgi/challenge-platform/h/b/orchestrate"></script>'),
    ],
)
def test_block_or_cloudflare_check_stops_without_retries(response, no_waits):
    calls = []

    def handler(request):
        calls.append(request)
        return response

    with pytest.raises(ScraperAccessBlockedError):
        _http_parser(handler)._make_request(SITE + COLLAGEN)
    assert len(calls) == 1 and no_waits == []


def test_rate_limit_waits_then_stops(no_waits):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, text="Too Many Requests")

    with pytest.raises(SourceRateLimitedError):
        _http_parser(handler)._make_request(SITE + COLLAGEN)
    assert len(calls) == 3 and [w for w in no_waits if w >= 60] == [60, 180]


def test_removed_card_statuses_return_none():
    assert _http_parser(lambda request: httpx.Response(404))._make_request(SITE + COLLAGEN) is None
    assert _http_parser(lambda request: httpx.Response(410))._make_request(SITE + COLLAGEN) is None


# --- проверка цены и наличия ------------------------------------------------------


def _offer(path, external_id=""):
    return OfferCheckContext(canonical_url=SITE + path, external_product_id=external_id)


def test_offer_check_reads_price_and_stock_with_one_request():
    parser = _parser(
        {
            f"{COLLAGEN}?variation=13715636": _fixture("card_collagen_capsules.html").replace(
                '"barcode":"5059883178868","inStock":true', '"barcode":"5059883178868","inStock":false'
            )
        }
    )

    in_stock = parser.check_offer(_offer(f"{COLLAGEN}?variation=11338776", "myvitamins-11338776"))
    sold_out = parser.check_offer(_offer(f"{COLLAGEN}?variation=13715636"))

    assert parser.requested == [f"{COLLAGEN}?variation=11338776", f"{COLLAGEN}?variation=13715636"]
    assert in_stock.availability_status == OfferAvailability.IN_STOCK
    assert float(in_stock.source_price) == 8.0 and in_stock.source_currency == "GBP"
    assert in_stock.canonical_url == f"{SITE}{COLLAGEN}?variation=11338776" and in_stock.stock_quantity is None
    assert sold_out.availability_status == OfferAvailability.OUT_OF_STOCK
    assert float(sold_out.source_price) == 3.0


def test_offer_check_takes_the_pack_from_the_saved_product_id():
    result = _parser().check_offer(_offer(COLLAGEN, "myvitamins-13715636"))

    assert float(result.source_price) == 3.0


def test_offer_check_removed_card_or_pack_is_not_found():
    with pytest.raises(OfferNotFound):
        _parser().check_offer(_offer("/p/snyat-s-prodazhi/123/?variation=1"))
    with pytest.raises(OfferNotFound):  # карточка есть, фасовки в ней больше нет
        _parser({f"{COLLAGEN}?variation=999": _fixture("card_collagen_capsules.html")}).check_offer(
            _offer(f"{COLLAGEN}?variation=999")
        )
    with pytest.raises(OfferNotFound):
        _parser().check_offer(OfferCheckContext(canonical_url=SITE + ALL))
    with pytest.raises(OfferNotFound):  # неизвестно, какую фасовку проверять
        _parser().check_offer(_offer(COLLAGEN))


def test_offer_check_layout_change_is_malformed_not_out_of_stock():
    parser = _parser({f"{COLLAGEN}?variation=11338776": "<html><body>New design</body></html>"})

    with pytest.raises(MalformedOfferResponse):
        parser.check_offer(_offer(f"{COLLAGEN}?variation=11338776"))


def test_offer_check_does_not_wait_or_pass_a_cloudflare_check(no_waits):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429)
        if len(calls) == 2:
            return httpx.Response(403, headers={"cf-mitigated": "challenge"})
        raise httpx.ReadTimeout("timeout", request=request)

    for _ in range(3):  # 429 без ожиданий, проверка Cloudflare, таймаут — «источник недоступен»
        with pytest.raises(OfferSourceUnavailable):
            _http_parser(handler).check_offer(_offer(f"{COLLAGEN}?variation=11338776"))
    assert len(calls) == 3 and [w for w in no_waits if w > 2.5] == []


def test_live_checks_are_not_enabled_before_the_pilot(settings):
    """Ночная сверка, обновление при открытии карточки и проверка в заявке включаются после пилота."""
    for name in (
        "NIGHTLY_STOCK_CHECK_SOURCES",
        "PRODUCT_CARD_SOURCE_REFRESH_SOURCES",
        "SOURCE_OFFER_VERIFICATION_SOURCES",
        "SUPPLEMENT_STOCK_ADAPTER_SOURCES",
    ):
        assert "myvitamins" not in (getattr(settings, name, None) or ())


# --- запись в каталог -------------------------------------------------------------


@pytest.fixture
def supplements_session(db):
    root, _ = Category.objects.get_or_create(slug="supplements", defaults={"name": "БАДы"})
    config = ScraperConfig.objects.create(
        name="myvitamins-test", parser_class="myvitamins", base_url=SITE, default_category=root, is_multibrand=True,
    )
    session = ScrapingSession.objects.create(scraper_config=config, status="running", start_url=SITE + ALL)
    service = ScraperIntegrationService()
    # Фото не качаем: конвейер медиа проверяется своими тестами (test_parser_media_pipeline).
    service._normalize_scraped_media = lambda *args, **kwargs: None
    service.catalog_normalizer._normalize_product_images = lambda *args, **kwargs: False
    return session, service


def test_service_saves_each_pack_as_a_supplement_in_pounds(supplements_session):
    session, service = supplements_session

    results = service._process_scraped_products(session, _parser().parse_product_detail(SITE + COLLAGEN))

    assert (results["created"], results["errors"]) == (2, 0)
    big = Product.objects.get(external_id="myvitamins-11338776")
    small = Product.objects.get(external_id="myvitamins-13715636")
    assert big.product_type == "supplements" and big.category.slug == "supplements"
    assert big.brand.name == "Myvitamins"
    assert (float(big.price), float(big.old_price), big.currency) == (8.0, 15.99, "GBP")
    assert (float(small.price), small.currency) == (3.0, "GBP")
    assert small.external_data["attributes"]["barcode"] == "5059883178868"
    assert big.slug != small.slug
    tabs = big.external_data["attributes"]["source_tabs"]
    assert set(tabs) == {"product_info", "supplement_indications", "ingredients"}


def test_public_api_shows_facts_not_store_text_before_processing(supplements_session):
    """До обработки карточка видна, но в ответах публичного API нет ни одной фразы магазина."""
    from rest_framework.test import APIClient

    from apps.catalog.models import SupplementProduct

    session, service = supplements_session
    scraped = _parser().parse_product_detail(SITE + COLLAGEN)
    service._process_scraped_products(session, scraped)
    product = Product.objects.get(external_id="myvitamins-11338776")
    supplement = SupplementProduct.objects.get(base_product=product)
    sentences = _store_sentences(scraped[0]) + ["hydrolysed form of collagen", "glue that holds us together"]
    client = APIClient()

    for url in (
        f"/api/catalog/supplements/products/{supplement.slug}",
        "/api/catalog/supplements/products",
        f"/api/catalog/products/{product.slug}",
        "/api/catalog/products",
        f"/api/catalog/products/resolve/{product.slug}",
    ):
        response = client.get(url)
        body = response.content.decode("utf-8")
        assert response.status_code == 200, url
        assert "Myvitamins Collagen Capsules" in body, url
        assert not [sentence for sentence in sentences if sentence in body], url
        assert "source_tabs" not in body, url
    detail = client.get(f"/api/catalog/supplements/products/{supplement.slug}").json()
    assert detail["description"].startswith("Myvitamins Collagen Capsules — пищевая добавка.")
    assert "Collagen — 400.0mg" in detail["description"]
    # Текст магазина сохранён для обработки БАДов, наружу не отдаётся.
    assert "hydrolysed form of collagen" in product.external_data["attributes"]["source_tabs"]["product_info"]["text"]


def test_unchanged_rescrape_updates_nothing(supplements_session):
    session, service = supplements_session
    service._process_scraped_products(session, _parser().parse_product_detail(SITE + COLLAGEN))

    again = service._process_scraped_products(session, _parser().parse_product_detail(SITE + COLLAGEN))

    assert (again["created"], again["updated"], again["skipped"], again["errors"]) == (0, 0, 2, 0)
    assert Product.objects.filter(external_id__startswith="myvitamins-").count() == 2


def test_price_change_updates_only_that_pack(supplements_session):
    session, service = supplements_session
    service._process_scraped_products(session, _parser().parse_product_detail(SITE + COLLAGEN))

    changed = _parser(_collagen_with('"amount":"8.0"', '"amount":"9.5"'))
    again = service._process_scraped_products(session, changed.parse_product_detail(SITE + COLLAGEN))

    assert (again["updated"], again["skipped"]) == (1, 1)
    assert float(Product.objects.get(external_id="myvitamins-11338776").price) == 9.5
    assert float(Product.objects.get(external_id="myvitamins-13715636").price) == 3.0


def test_second_pass_skips_cards_with_the_same_listing_price(supplements_session):
    """Цена в строке списка та же — карточка не открывается (ListingGuard)."""
    from apps.scrapers.base.listing_snapshot import ListingGuard

    session, service = supplements_session
    parser = _parser()
    parser.max_products = None
    parser.listing_guard = ListingGuard("myvitamins")
    with patch.object(MyvitaminsParser, "MAX_FORMAT_ERRORS_IN_ROW", 99):
        for scraped in parser.parse_product_list(SITE + ALL, max_pages=1):
            service._process_scraped_products(session, [scraped])
    # Отпечаток запоминается по товару (группе фасовок): коллаген, D3, мультивитамины, креатин.
    assert ListingSnapshot.objects.filter(parser_key="myvitamins").count() == 4

    second = _parser()
    second.max_products = None
    second.listing_guard = ListingGuard("myvitamins")
    products = list(second.parse_product_list(SITE + ALL, max_pages=1))

    assert products == [] and second.listing_guard.unchanged == 4
    assert COLLAGEN not in second.requested and CREAPURE not in second.requested


def test_migration_creates_a_polite_config_with_sync_off(db):
    """Настройка из миграции 0040: включена, без расписания и прокси, пауза 2,5–4 с, раздел «БАДы»."""
    from importlib import import_module

    from django.apps import apps as django_apps

    migration = import_module("apps.scrapers.migrations.0040_myvitamins_scraper_config")
    ScraperConfig.objects.filter(parser_class="myvitamins").delete()
    Category.objects.get_or_create(slug="supplements", defaults={"name": "БАДы"})

    migration.create_config(django_apps, None)
    migration.create_config(django_apps, None)  # повторный запуск вторую запись не создаёт

    config = ScraperConfig.objects.get(parser_class="myvitamins")
    assert (config.name, config.base_url) == ("myvitamins", SITE)
    assert config.is_enabled is True and config.sync_enabled is False and config.use_proxy is False
    assert (config.delay_min, config.delay_max) == (2.5, 4.0)
    assert config.default_category.slug == "supplements" and config.is_multibrand is True
