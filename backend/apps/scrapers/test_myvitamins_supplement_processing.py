"""Обработка БАДов на английском источнике: десять настоящих карточек Myvitamins (28.12.2026).

Карточки собирает парсер из сохранённых страниц (``test_fixtures/myvitamins/``), дальше —
обычный путь каталога и обработки БАДов. Модель подменена: платных вызовов нет.
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.ai.models import AIProcessingStatus
from apps.ai.services import supplement_content as sc
from apps.ai.services import supplement_glossary as sg
from apps.ai.services import supplement_seo_refresh
from apps.ai.services.content_generator import ContentGenerator
from apps.ai.services.quality_checker import get_moderation_reasons
from apps.ai.services.result_applier import AIResultApplier
from apps.catalog.models import Category, Product
from apps.scrapers.models import ScraperConfig, ScrapingSession
from apps.scrapers.services import ScraperIntegrationService
from apps.scrapers.test_myvitamins_parser import (
    ALL,
    BERBERINE,
    COLLAGEN,
    CREAPURE,
    D3,
    GUMMIES,
    HYDRATE,
    MARINE,
    SITE,
    _parser,
)

# Номер фасовки → (название источника, фасовка по-русски, по-английски).
REAL_CARDS = {
    "11338776": ("Myvitamins Collagen Capsules 90Capsules", "90 капсул", "90 capsules"),
    "13715636": ("Myvitamins Collagen Capsules 30Capsules", "30 капсул", "30 capsules"),
    "11041122": ("Myvitamins Vitamin D3 Softgels Non-Vegan 360Softgels", "360 мягких капсул", "360 soft capsules"),
    "13123307": ("Myvitamins Vitamin D3 Softgels Vegan 60Softgels", "60 мягких капсул", "60 soft capsules"),
    "12509513": ("Myvitamins Multivitamin Gummies Strawberry 60gummies", "60 жевательных конфет", "60 gummies"),
    "17709012": ("Myvitamins Hydrate | Electrolyte Powder Summer Berries 90G", "90 г", "90 g"),
    "17709013": ("Myvitamins Hydrate | Electrolyte Powder Apple & Kiwi 90G", "90 г", "90 g"),
    "17164969": ("Myprotein Berberine Capsules 30CAPSULES", "30 капсул", "30 capsules"),
    "10574931": ("Myprotein Creapure® Micronized Creatine 245Capsules", "245 капсул", "245 capsules"),
    "16633271": ("Myvitamins Marine Collagen Unflavoured 300G", "300 г", "300 g"),
}


@pytest.fixture(scope="module")
def cards():
    """Десять карточек из сохранённых страниц: номер фасовки → ScrapedProduct."""
    found = {}
    for path in (COLLAGEN, D3, GUMMIES, HYDRATE, BERBERINE, CREAPURE, MARINE):
        for product in _parser().parse_product_detail(SITE + path) or []:
            found[product.sku] = product
    return found


# --- фасовка и словарь ------------------------------------------------------------


def test_the_ten_real_cards_are_all_here(cards):
    assert set(cards) == set(REAL_CARDS)
    assert {sku: card.name for sku, card in cards.items()} == {sku: row[0] for sku, row in REAL_CARDS.items()}


@pytest.mark.parametrize("sku", sorted(REAL_CARDS))
def test_english_pack_is_parsed_by_code(cards, sku):
    name, ru, en = REAL_CARDS[sku]

    pack = sc.parse_pack(cards[sku].name)

    assert pack is not None, name
    assert (pack.ru, pack.en) == (ru, en)
    # Название без фасовки — то, что переводит модель: фасовка занимает одно последнее слово.
    assert sc._middle(name, pack) == name.rsplit(" ", 1)[0]


@pytest.mark.parametrize(
    "name, ru, en, form",
    [
        ("Biotin Tablets 90Tablets", "90 таблеток", "90 tablets", ""),
        ("Zinc Tablets 1 tablet", "1 таблетка", "1 tablet", ""),
        ("Krill Oil 62 capsules", "62 капсулы", "62 capsules", ""),
        ("Clear Whey 20servings", "20 порций", "20 servings", ""),
        ("Impact Whey 1kg", "1 кг", "1 kg", ""),
        ("Impact Whey 250 g powder", "250 г", "250 g", "порошок"),
        ("Liquid Iron 500 ml liquid", "500 мл", "500 ml", "жидкость"),
    ],
)
def test_english_pack_words(name, ru, en, form):
    pack = sc.parse_pack(name)

    assert (pack.ru, pack.en, pack.form_ru) == (ru, en, form)


def test_turkish_pack_words_still_work():
    assert sc.parse_pack("SOLGAR ADVANCED MULTI FORMULA KAPSUL 30 kapsül").ru == "30 капсул"
    assert sc.parse_pack("ZADE VITAL ASPIR YAGI YUMUSAK KAPSUL 600 mg 60 kapsül/HDPE şişe").ru == (
        "60 мягких капсул во флаконе HDPE"
    )
    assert sc.parse_pack("SMA OPTIPRO PROBIYOTIK 2 (6-12 AY) DEVAM SUTU 800 g toz").form_ru == "порошок"


def test_glossary_hints_english_form_words(cards):
    hints = sg.glossary_for("Vitamin D3 Softgels Non-Vegan")

    assert hints["SOFTGELS"] == "мягкие капсулы | softgels"
    assert sg.glossary_for("Multivitamin Gummies Strawberry")["GUMMIES"] == "жевательные конфеты | gummies"
    assert sg.glossary_for("Hydrate | Electrolyte Powder")["POWDER"] == "порошок | powder"
    assert sg.glossary_for("Liquid L-Carnitine Capsules")["LIQUID"] == "жидкий | liquid"
    # Слова формы только подсказываются: проверка «вещество потеряно» их не требует.
    assert sg.missing_terms("Collagen Capsules", "Коллаген", "Collagen") == []


# --- SEO: страна ------------------------------------------------------------------


PRODUCT = {"ru": "Коллаген", "en": "Collagen"}


def test_seo_of_a_non_turkish_source_does_not_mention_a_country():
    pack = sc.parse_pack("Myvitamins Collagen Capsules 90Capsules")

    seo = sc.build_seo("Myvitamins", "", PRODUCT, pack, from_turkey=False)

    assert seo["ru"]["seo_title"] == "Myvitamins Коллаген, 90 капсул — купить"
    assert seo["en"]["seo_title"] == "Myvitamins Collagen, 90 capsules — buy online"
    assert seo["ru"]["seo_description"].startswith("Myvitamins Коллаген, 90 капсул. ")
    # Срок доставки «3–14 дней» — турецкий: у товара из другой страны его нет (решение владельца 31.12.2026).
    assert seo["ru"]["seo_description"] == "Myvitamins Коллаген, 90 капсул. Описание и состав на русском. Заявка менеджеру."
    assert seo["en"]["seo_description"].endswith(" Send a request.")
    with_usage = sc.build_seo("Myvitamins", "", PRODUCT, pack, usage=True, from_turkey=False)
    assert with_usage["ru"]["seo_description"].endswith("состав и способ применения. Заявка менеджеру.")
    for locale in ("ru", "en"):
        assert "3–14" not in seo[locale]["seo_description"] + with_usage[locale]["seo_description"]
    for locale in ("ru", "en"):
        text = " ".join([seo[locale]["seo_title"], seo[locale]["seo_description"], *seo[locale]["keywords"]])
        assert "Турци" not in text and "Turkey" not in text and "Британ" not in text and "UK" not in text
        assert len(seo[locale]["seo_title"]) <= 70 and len(seo[locale]["seo_description"]) <= 160
        assert "" not in seo[locale]["keywords"]
    assert "коллаген" in seo["ru"]["keywords"] and "Myvitamins купить" in seo["ru"]["keywords"]


def test_seo_of_turkish_sources_is_unchanged():
    pack = sc.parse_pack("Myvitamins Collagen Capsules 90Capsules")

    seo = sc.build_seo("Myvitamins", "", PRODUCT, pack)

    assert seo == sc.build_seo("Myvitamins", "", PRODUCT, pack, from_turkey=True)
    assert seo["ru"]["seo_title"] == "Myvitamins Коллаген, 90 капсул — купить из Турции"
    assert seo["ru"]["seo_description"].endswith("Заявка менеджеру, доставка 3–14 дней.")
    assert seo["en"]["seo_title"] == "Myvitamins Collagen, 90 capsules — buy from Turkey"
    assert "коллаген из Турции" in seo["ru"]["keywords"]


def test_country_comes_from_the_parser_attribute_not_from_the_source_name(cards):
    assert sc.ships_from_turkey({"attributes": cards["11338776"].attributes}) is False
    assert sc.ships_from_turkey({"attributes": {"origin_country_code": "tr"}}) is True
    # IlacFiyati и остальной каталог атрибута не отдают — товар турецкий.
    assert sc.ships_from_turkey({"attributes": {"origin_country": "İmal"}}) is True
    assert sc.ships_from_turkey({}) is True


def test_seo_refresh_from_log_keeps_the_country_decision():
    """Пересборка SEO из лога: у Myvitamins страны нет, у старых логов без отметки — «из Турции»."""
    data = {"brand": "Myvitamins", "product": PRODUCT, "pack": {"ru": "90 капсул", "en": "90 capsules"}}
    name = "Myvitamins Коллаген, 90 капсул"

    turkish = supplement_seo_refresh._new_values(data, name, "")
    british = supplement_seo_refresh._new_values({**data, "from_turkey": False}, name, "")

    assert turkish["ru"]["meta_title"] == "Myvitamins Коллаген, 90 капсул — купить из Турции"
    assert british["ru"]["meta_title"] == "Myvitamins Коллаген, 90 капсул — купить"
    assert "Turkey" not in british["en"]["meta_title"] + british["en"]["meta_description"]


# --- каталог: название источника и подкатегория -----------------------------------


@pytest.fixture
def supplements_session(db):
    root, _ = Category.objects.get_or_create(slug="supplements", defaults={"name": "БАДы"})
    # В базе-образце «collagen» и «vitamins» уже есть корневыми разделами — ставим их под «БАДы», как на проде.
    tree = (
        ("collagen", "supplements"), ("vitamins", "supplements"), ("sports-nutrition", "supplements"),
        ("herbal-supplements", "supplements"), ("vitamin-d", "vitamins"), ("multivitamins", "vitamins"),
    )
    for slug, parent in tree:
        Category.objects.update_or_create(
            slug=slug, defaults={"name": slug, "parent": Category.objects.get(slug=parent), "is_active": True},
        )
    config = ScraperConfig.objects.create(
        name="myvitamins-test", parser_class="myvitamins", base_url=SITE, default_category=root, is_multibrand=True,
    )
    session = ScrapingSession.objects.create(scraper_config=config, status="running", start_url=SITE + ALL)
    service = ScraperIntegrationService()
    service._normalize_scraped_media = lambda *args, **kwargs: None
    service.catalog_normalizer._normalize_product_images = lambda *args, **kwargs: False
    return session, service


def test_supplement_gets_its_subcategory_by_the_english_name(supplements_session, cards):
    session, service = supplements_session

    results = service._process_scraped_products(session, list(cards.values()))

    assert (results["created"], results["errors"]) == (10, 0)
    slugs = {
        product.external_id.rpartition("-")[2]: product.category.slug
        for product in Product.objects.filter(external_id__startswith="myvitamins-").select_related("category")
    }
    assert slugs == {
        "11338776": "collagen",
        "13715636": "collagen",
        "16633271": "collagen",
        "11041122": "vitamin-d",
        "13123307": "vitamin-d",
        "12509513": "multivitamins",
        "17164969": "herbal-supplements",
        "10574931": "sports-nutrition",
        # Порошок с электролитами: узнаваемого вещества в названии нет — остаётся в корне.
        "17709012": "supplements",
        "17709013": "supplements",
    }
    assert set(Product.objects.filter(external_id__startswith="myvitamins-").values_list("product_type", flat=True)) == {
        "supplements"
    }


def test_subcategory_chosen_in_the_task_wins(supplements_session, cards):
    session, service = supplements_session
    session.target_category = Category.objects.get(slug="sports-nutrition")

    service._process_scraped_products(session, [cards["11338776"]])

    assert Product.objects.get(external_id="myvitamins-11338776").category.slug == "sports-nutrition"


def test_source_name_is_saved_and_survives_the_russian_title(supplements_session, cards):
    session, service = supplements_session
    service._process_scraped_products(session, [cards["11338776"]])
    product = Product.objects.get(external_id="myvitamins-11338776")
    assert product.external_data["source_name"] == "Myvitamins Collagen Capsules 90Capsules"

    # После обработки в name — русское название; повторный сбор оригинал не теряет.
    Product.objects.filter(pk=product.pk).update(
        name="Myvitamins Коллаген, 90 капсул", external_data={**product.external_data, "source_name": ""},
    )
    service._process_scraped_products(session, [cards["11338776"]])

    product.refresh_from_db()
    assert product.external_data["source_name"] == "Myvitamins Collagen Capsules 90Capsules"
    assert sc.supplement_source_name(product) == "Myvitamins Collagen Capsules 90Capsules"


# --- карточка целиком (модель подменена) -------------------------------------------


ANSWER = {
    # Тот же ответ идёт и на отдельный запрос названия товара (``supplement_names``): он читает "ru".
    "ru": "Коллаген",
    "brand": "Myvitamins",
    "brand_ru": "",
    "product": {"ru": "Коллаген", "en": "Collagen"},
    "ingredients": [{"ru": "Гидролизованный коллаген", "en": "Hydrolysed collagen", "dose": "400 мг"}],
    "serving": {"ru": "1 капсула в день", "en": "1 capsule daily"},
    "description": {
        "ru": ["Myvitamins — коллаген в капсулах, 90 капсул в упаковке. Принимается внутрь."],
        "en": ["Myvitamins is collagen in capsules, 90 capsules per pack. It is taken orally."],
    },
}


def _generator(answer):
    generator = ContentGenerator.__new__(ContentGenerator)
    generator.vector_store = None
    generator.result_applier = AIResultApplier()
    generator._get_prompt_template = lambda *_args, **_kwargs: ""
    result = {
        "content": answer,
        "tokens": {"prompt": 900, "completion": 300, "total": 1200, "cached": 0},
        "cost_usd": 0.0,
        "processing_time_ms": 5,
        "model": "test-model",
    }
    generator.llm = SimpleNamespace(model="test-model", generate_content=Mock(return_value=result))
    return generator


def test_russian_card_of_a_real_collagen_pack_is_assembled_by_code(supplements_session, cards):
    session, service = supplements_session
    service._process_scraped_products(session, [cards["11338776"]])
    product = Product.objects.get(external_id="myvitamins-11338776")
    generator = _generator(ANSWER)

    log = generator.process_product(product.id, options={"analyze_images": False, "categorize": False, "force": True})
    log.refresh_from_db()

    assert log.status == AIProcessingStatus.COMPLETED, (get_moderation_reasons(log), log.generated_title)
    assert log.generated_title == "Myvitamins Коллаген, 90 капсул"
    seo = log.extracted_attributes["seo_translations"]
    assert seo["en"]["generated_title"] == "Myvitamins Collagen, 90 capsules"
    assert seo["ru"]["meta_title"] == "Myvitamins Коллаген, 90 капсул — купить"
    for locale in ("ru", "en"):
        text = f"{seo[locale]['meta_title']} {seo[locale]['meta_description']} {seo[locale].get('meta_keywords', '')}"
        assert "Турци" not in text and "Turkey" not in text
    supplement = log.raw_llm_response["rule_content"]["supplement"]
    assert supplement["source_name"] == "Myvitamins Collagen Capsules 90Capsules"
    assert supplement["brand"] == "Myvitamins" and supplement["brand_from_model"] is True
    assert supplement["pack"] == {"ru": "90 капсул", "en": "90 capsules"}
    assert supplement["from_turkey"] is False

    generator.apply_log_to_product(log)
    product.refresh_from_db()
    assert product.name == "Myvitamins Коллаген, 90 капсул"
    assert product.external_data["source_name"] == "Myvitamins Collagen Capsules 90Capsules"
    assert product.category.slug == "collagen"  # обработка раздел не меняет

    # Повторный сбор не возвращает на карточку ни английское название, ни описание парсера.
    applied_description = product.description
    assert applied_description and "пищевая добавка." not in applied_description.split("\n")[0]
    again = service._process_scraped_products(session, [cards["11338776"]])
    product.refresh_from_db()
    assert again["errors"] == 0
    assert product.name == "Myvitamins Коллаген, 90 капсул" and product.description == applied_description
