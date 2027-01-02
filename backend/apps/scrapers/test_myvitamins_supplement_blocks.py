"""Блоки описания БАДа из английских разделов: десять настоящих карточек Myvitamins (29.12.2026).

Разделы — из сохранённых страниц (``test_fixtures/myvitamins/``), как их отдаёт парсер. Модель
подменена: платных вызовов нет.
"""

import json
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.ai.models import AIProcessingStatus, AITranslationMemory
from apps.ai.services import supplement_content as sc
from apps.ai.services import supplement_memory as sm
from apps.ai.services.content_generator import ContentGenerator
from apps.ai.services.quality_checker import get_moderation_reasons
from apps.ai.services.result_applier import AIResultApplier
from apps.ai.tests.test_supplement_memory import INGREDIENTS as TURKISH_INGREDIENTS
from apps.ai.tests.test_supplement_memory import PRODUCT_INFO as TURKISH_PRODUCT_INFO
from apps.catalog.models import Product
from apps.scrapers import test_myvitamins_supplement_processing as processing
from apps.scrapers.test_myvitamins_supplement_processing import ANSWER, REAL_CARDS

# Фикстуры pytest соседнего файла: десять карточек из сохранённых страниц и задача сбора с деревом разделов.
cards = processing.cards
supplements_session = processing.supplements_session

DO_NOT_EXCEED = "Do not exceed the stated recommended daily dose."
NOT_A_SUBSTITUTE = (
    "This product should not be used as a substitute for a varied, balanced diet and a healthy lifestyle."
)
KEEP_OUT = "Keep out of the reach of young children."
NOT_FOR_VEGETARIANS = "Not suitable for vegetarians."
STORE = "Store in a cool, dry place away from direct sunlight."
COLLAGEN_COMPOSITION = [
    "Hydrolysed Bovine Collagen Peptide",
    "Capsule Shell (Glazing Agent (Hydroxypropyl Methyl Cellulose), Water)",
    "Anti-Caking Agents (Magnesium Stearate, Silicon Dioxide)",
]
HYDRATE_USAGE = ["Add 1 sachet/powder (4.6g) to 500ml of water."]

# Номер фасовки → блоки, которые код должен найти в разделах карточки.
EXPECTED = {
    "11338776": {
        "composition": COLLAGEN_COMPOSITION,
        "usage": ["Consume one capsule daily."],
        "warnings": [DO_NOT_EXCEED, NOT_A_SUBSTITUTE, KEEP_OUT, NOT_FOR_VEGETARIANS, "May contain Milk"],
        "storage": [STORE],
    },
    "13715636": {
        "composition": COLLAGEN_COMPOSITION,
        "usage": ["Consume one capsule daily."],
        "warnings": [NOT_FOR_VEGETARIANS, DO_NOT_EXCEED, NOT_A_SUBSTITUTE, KEEP_OUT, "May contain Milk"],
        "storage": [STORE],
    },
    "11041122": {
        "composition": ["Capsule Shell (Beef Gelatine, Glycerine)", "Vitamin D3"],
        "usage": ["Consume 1 softgel daily.", "Best taken with food."],
        "warnings": [DO_NOT_EXCEED, NOT_A_SUBSTITUTE, KEEP_OUT, NOT_FOR_VEGETARIANS, "May contain Milk"],
        "storage": [STORE],
    },
    "13123307": {
        "composition": [
            "Safflower Oil",
            "Capsule Shell (Modified Starch, Humectant (Glycerol), Gelling Agent (Carrageenan), "
            "Acidity Regulator (Sodium Carbonates))",
            "Vitamin D3",
        ],
        "usage": ["Consume 1 softgel daily.", "Best taken with food."],
        "warnings": [
            DO_NOT_EXCEED,
            "This product should not be used as a substitute for a varied, balanced diet.",
            KEEP_OUT,
            "Produced in a facility which also handles milk.",
        ],
        "storage": [STORE],
    },
    "12509513": {
        "composition": [
            "Glucose Syrup", "Sucrose", "Water", "Gelling Agents (Beef Gelatine, Pectin, Gellan Gum)",
            "Sweetener (Sorbitol)", "Vitamin C", "Apple Juice Concentrate", "Acid (Citric Acid, Malic Acid)",
            "Vitamin E", "Natural Strawberry Flavouring", "Vitamin B12", "Pantothenic Acid",
            "Vegetable Oils (Coconut, Canola)", "Glazing Agent (Carnauba Wax)", "Vitamin B6", "Vitamin A",
            "Sunflower Seed Oil", "Folic Acid", "Colour (Carmine)", "Biotin", "Potassium Iodide", "Inositol",
            "Vitamin D3", "Zinc Citrate",
        ],
        "usage": ["Consume 1 gummy daily."],
        "warnings": [
            DO_NOT_EXCEED, NOT_A_SUBSTITUTE, KEEP_OUT, NOT_FOR_VEGETARIANS,
            "Produced in a facility which also handles Crustaceans, Fish, Soyabeans and Milk.",
        ],
        "storage": [STORE],
    },
    "17709012": {
        "composition": [
            "Acidity Regulator (Citric Acid)", "Coconut Water Powder", "Salt", "Magnesium Bisglycinate",
            "Natural Flavouring", "Potassium Chloride", "Sodium Hyaluronate",
            "Sweetener (Steviol Glycosides from Stevia)", "Colour (Beetroot Red)", "Vitamin C",
            "Bamboo Leaf Extract (Bambusa vulgaris) with 75% Natural Silica", "Zinc Citrate Dihydrate",
            "Biotin",  # в источнике «Biotin).» — лишняя скобка
        ],
        "usage": HYDRATE_USAGE,
        "storage": [STORE],
    },
    "17709013": {
        "composition": [
            "Acidity Regulator (Citric Acid)", "Coconut Water Powder", "Salt", "Magnesium Bisglycinate",
            "Natural Flavourings", "Potassium Chloride", "Sodium Hyaluronate",
            "Sweetener (Steviol Glycosides from Stevia)", "Vitamin C (Sodium Ascorbate)",
            "Bamboo Leaf Extract (Bambusa vulgaris) with 75% Natural Silica", "Zinc Citrate Dihydrate",
            "Colour (Chlorophylls and Chlorophyllins)", "Biotin",
        ],
        "usage": HYDRATE_USAGE,
        "storage": [STORE],
    },
    # У берберина на странице только описание и «Key Benefits» — блоков нет.
    "17164969": {},
    "10574931": {
        "composition": [
            "Creapure® (Creatine Monohydrate)", "Glazing Agent (Hydroxypropyl Methyl Cellulose)",
            "Bulking Agent (Microcrystalline Cellulose)", "Anti-Caking Agents (Magnesium Stearate, Silicon Dioxide)",
        ],
        "usage": ["Consume 4 capsules once daily."],
        "warnings": [
            DO_NOT_EXCEED,
            "This product is a food supplement and therefore should not be used as a substitute for a varied diet "
            "and a healthy lifestyle.",
            "Produced in a facility which also handles milk.",
        ],
        "storage": ["Store in a cool dry place, out of reach of young children."],
    },
    # Порошок с тремя вкусами на одной странице: состав и порция расписаны по вкусам, а в способе применения
    # стоит порция другого вкуса («based on the Orange & Mango flavour») — эти два блока не показываем.
    "16633271": {
        "warnings": [NOT_FOR_VEGETARIANS, "May also contain milk."],
        "storage": ["Store in a cool, dry place, out of direct sunlight."],
    },
}


def _sections(card):
    return {key: tab["text"] for key, tab in card.attributes["source_tabs"].items()}


def test_expected_blocks_cover_the_ten_real_cards():
    assert set(EXPECTED) == set(REAL_CARDS)


@pytest.mark.parametrize("sku", sorted(EXPECTED))
def test_blocks_are_found_in_english_sections(cards, sku):
    assert sm.section_parts(_sections(cards[sku])) == EXPECTED[sku]


@pytest.mark.parametrize("sku", sorted(EXPECTED))
def test_claims_adverts_and_tables_never_get_into_blocks(cards, sku):
    sections = _sections(cards[sku])
    parts = [part for items in sm.section_parts(sections).values() for part in items]

    for part in parts:
        # Обещания пользы («contributes to…», «supports…») и реклама.
        assert not re.search(
            r"(?i)contribut|support|promot|\bhelps?\b|\baids?\b|boost|maintain|benefit|convenient|easy|trademark", part
        ), part
        # Строки таблицы «Nutritional Information» («Collagen — 400.0mg — -») и сноски «1. Vitamin C …».
        assert " — " not in part and not re.match(r"\d", part), part
    # «Key Benefits» целиком — обещания и реклама: из него в блоки не идёт ничего.
    assert sm.section_parts({"supplement_indications": sections.get("supplement_indications", "")}) == {}


def test_usage_for_another_flavour_is_hidden_with_a_reason(cards):
    _parts, hidden = sm._section_parts(_sections(cards["16633271"]))

    assert hidden == {"usage": "variant_dependent"}


def test_language_is_detected_by_the_text_not_by_the_source_name(cards):
    for sku in EXPECTED:
        assert sm.source_language(_sections(cards[sku])) == "en", sku
    assert sm.source_language({"product_info": TURKISH_PRODUCT_INFO, "ingredients": TURKISH_INGREDIENTS}) == "tr"
    # Турецкая страница с английской копией состава остаётся турецкой.
    assert sm.source_language({
        "ingredients": "İçindekiler: Balık yağı, sığır jelatini, gliserin ve su. Takviye edici gıdadır. "
                       "INGREDIENTS: Fish oil, bovine gelatine, glycerine and water.",
    }) == "tr"
    assert sm.source_language({}) == "tr"
    # Имя источника в коде памяти переводов не упоминается.
    with open(sm.__file__, encoding="utf-8") as source:
        assert "myvitamins" not in source.read().lower()


def test_english_dose_table_gives_active_substances(cards):
    """Таблица «Nutritional Information»: вещества без пищевой ценности (энергия, жиры, соль) и заголовков."""
    assert sm._dose_table_actives(_sections(cards["11041122"])) == ["vitamin d"]
    assert sm._dose_table_actives(_sections(cards["17709012"])) == [
        "biotin", "chloride", "magnesium", "potassium", "sodium", "zinc", "sodium hyaluronate", "bamboo extract",
        "vitamin c",
    ]


def test_composition_of_excipients_with_actives_only_in_the_table_is_hidden():
    sections = {
        "product_info": (
            "Suggested Use:\nConsume 1 capsule daily.\n\nNutritional Information:\nActive Ingredients\n"
            "Typical Values — Per Daily Serving — %Reference Intake*\nMagnesium — 100.0mg — 27\nZinc — 10.0mg — 100\n"
            "Biotin — 30μg — 60"
        ),
        "ingredients": (
            "Ingredients: Marine Minerals, Capsule Shell (Hydroxypropyl Methyl Cellulose), Bulking Agent "
            "(Microcrystalline Cellulose), Anti-Caking Agents (Magnesium Stearate, Silicon Dioxide)."
        ),
    }

    parts, hidden = sm._section_parts(sections)

    assert "composition" not in parts and hidden == {"composition": "partial_list"}


# --- перевод строк (модель подменена) ----------------------------------------------

TRANSLATIONS = {
    "Hydrolysed Bovine Collagen Peptide": "гидролизованный пептид говяжьего коллагена",
    "Capsule Shell (Glazing Agent (Hydroxypropyl Methyl Cellulose), Water)":
        "оболочка капсулы (глазирователь (гидроксипропилметилцеллюлоза), вода)",
    "Anti-Caking Agents (Magnesium Stearate, Silicon Dioxide)":
        "антислёживающие агенты (стеарат магния, диоксид кремния)",
    "Consume one capsule daily.": "Принимать по 1 капсуле в день.",
    DO_NOT_EXCEED: "Не превышайте рекомендуемую суточную дозу.",
    NOT_A_SUBSTITUTE: "Продукт не заменяет разнообразное сбалансированное питание и здоровый образ жизни.",
    KEEP_OUT: "Хранить в недоступном для маленьких детей месте.",
    NOT_FOR_VEGETARIANS: "Не подходит вегетарианцам.",
    "May contain Milk": "Может содержать молоко",
    STORE: "Хранить в прохладном сухом месте, вдали от прямых солнечных лучей.",
    "Capsule Shell (Beef Gelatine, Glycerine)": "оболочка капсулы (говяжий желатин, глицерин)",
    "Vitamin D3": "витамин D3",
    "Consume 1 softgel daily.": "Принимать по 1 мягкой капсуле в день.",
    "Best taken with food.": "Лучше принимать во время еды.",
    "Acidity Regulator (Citric Acid)": "регулятор кислотности (лимонная кислота)",
    "Coconut Water Powder": "порошок кокосовой воды",
    "Salt": "соль",
    "Magnesium Bisglycinate": "бисглицинат магния",
    "Natural Flavouring": "натуральный ароматизатор",
    "Potassium Chloride": "хлорид калия",
    "Sodium Hyaluronate": "гиалуронат натрия",
    "Sweetener (Steviol Glycosides from Stevia)": "подсластитель (стевиолгликозиды из стевии)",
    "Colour (Beetroot Red)": "краситель (свекольный красный)",
    "Vitamin C": "витамин C",
    "Bamboo Leaf Extract (Bambusa vulgaris) with 75% Natural Silica":
        "экстракт листьев бамбука (Bambusa vulgaris) с 75 % природного кремнезёма",
    "Zinc Citrate Dihydrate": "цитрат цинка дигидрат",
    "Biotin": "биотин",
    "Add 1 sachet/powder (4.6g) to 500ml of water.": "Добавьте 1 саше порошка (4,6 г) в 500 мл воды.",
    "Creapure® (Creatine Monohydrate)": "Creapure® (моногидрат креатина)",
    "Glazing Agent (Hydroxypropyl Methyl Cellulose)": "глазирователь (гидроксипропилметилцеллюлоза)",
    "Bulking Agent (Microcrystalline Cellulose)": "наполнитель (микрокристаллическая целлюлоза)",
    "Consume 4 capsules once daily.": "Принимать по 4 капсулы 1 раз в день.",
    "This product is a food supplement and therefore should not be used as a substitute for a varied diet and a "
    "healthy lifestyle.": "Продукт является БАД и не заменяет разнообразное питание и здоровый образ жизни.",
    "Produced in a facility which also handles milk.": "Произведено на предприятии, где также перерабатывают молоко.",
    "Store in a cool dry place, out of reach of young children.":
        "Хранить в прохладном сухом месте, недоступном для маленьких детей.",
}


def _translator(translations=TRANSLATIONS, english=None):
    """«Модель» переводчика строк: RU из словаря; EN — исходная строка, если не задано иное."""

    def generate_content(**kwargs):
        assert kwargs["system_prompt"].startswith(sm.LINE_SYSTEM_PROMPT_EN)
        items = json.loads(kwargs["user_prompt"].split("\n\n", 1)[1])
        content = {key: {"ru": translations[text], "en": (english or {}).get(text, text)} for key, text in items.items()}
        return {"content": content, "tokens": {"prompt": 100, "completion": 80}, "cost_usd": 0.0002}

    return SimpleNamespace(generate_content=Mock(side_effect=generate_content))


def test_english_line_prompt_does_not_translate_from_turkish():
    assert "с английского" in sm.LINE_SYSTEM_PROMPT_EN
    assert "турецк" not in sm.LINE_SYSTEM_PROMPT_EN.lower()
    assert not re.search(r"[ğışçöüĞİŞÇÖÜ]", sm.LINE_SYSTEM_PROMPT_EN)


@pytest.mark.django_db
@pytest.mark.parametrize("sku", ["11338776", "11041122", "17709012", "10574931"])
def test_blocks_of_a_real_card_are_translated_from_english(cards, sku):
    llm = _translator()

    blocks, _usage = sm.translate_blocks(_sections(cards[sku]), llm)

    assert blocks.stats["rejected"] == {} and blocks.stats["incomplete_blocks"] == [], blocks.stats
    assert sorted(blocks.ru) == sorted(EXPECTED[sku])
    for kind, items in EXPECTED[sku].items():
        assert blocks.ru[kind] == [TRANSLATIONS[item] for item in items]


@pytest.mark.django_db
def test_english_card_keeps_substance_names_and_rewords_label_phrases(cards):
    """Тексты свои, не копия магазина: вещества в EN — как в источнике (факты), фразы — словами модели."""
    shell = "Capsule Shell (Beef Gelatine, Glycerine)"
    own_words = {
        shell: "Capsule shell (beef gelatin, glycerin)",
        STORE: "Keep in a cool and dry place, away from direct sunlight.",
        DO_NOT_EXCEED: "Do not take more than the recommended daily amount.",
    }

    blocks, _usage = sm.translate_blocks(_sections(cards["11041122"]), _translator(english=own_words))

    assert blocks.en["composition"] == [shell, "Vitamin D3"]
    assert blocks.en["storage"] == [own_words[STORE]]
    assert blocks.en["warnings"][0] == own_words[DO_NOT_EXCEED]
    memory = AITranslationMemory.objects.filter(namespace=sm.LINE_NAMESPACE)
    assert memory.get(source_text=shell).en_text == shell
    assert memory.get(source_text=STORE).en_text == own_words[STORE]
    assert "не дословная копия" in sm.LINE_SYSTEM_PROMPT_EN


@pytest.mark.django_db
def test_components_start_with_a_lowercase_letter_in_the_list(cards):
    """Пилот 29.12.2026: модель писала компоненты с заглавной — «Состав: Оболочка капсулы (…), Витамин D3»."""
    capitalised = {**TRANSLATIONS, "Vitamin D3": "Витамин D3", "Creapure® (Creatine Monohydrate)": "Creapure® (моногидрат креатина)",
                   "Capsule Shell (Beef Gelatine, Glycerine)": "Оболочка капсулы (говяжий желатин, глицерин)",
                   STORE: "Хранить в прохладном сухом месте, вдали от прямых солнечных лучей."}

    blocks, _usage = sm.translate_blocks(_sections(cards["11041122"]), _translator(capitalised))

    assert blocks.ru["composition"] == ["оболочка капсулы (говяжий желатин, глицерин)", "витамин D3"]
    assert blocks.ru["storage"][0].startswith("Хранить")  # фразы этикетки — как есть


@pytest.mark.django_db
def test_second_card_takes_repeated_lines_from_memory(cards):
    sm.translate_blocks(_sections(cards["11338776"]), _translator())
    llm = _translator()

    blocks, _usage = sm.translate_blocks(_sections(cards["11041122"]), llm)

    # Предупреждения и хранение те же, что у коллагена: из памяти; новые — состав и способ применения.
    assert blocks.stats["cached"] == 6 and blocks.stats["translated"] == 4, blocks.stats
    assert sorted(blocks.ru) == ["composition", "storage", "usage", "warnings"]


@pytest.mark.parametrize(
    "source, ru, problem",
    [
        # Английское слово источника осталось в русском переводе.
        ("Capsule Shell (Beef Gelatine, Glycerine)", "оболочка капсулы (Beef Gelatine, глицерин)", "ru_untranslated"),
        ("Coconut Water Powder", "Coconut Water Powder", "ru_untranslated"),
        ("Salt", "Salt", "ru_untranslated"),
        ("Add 1 sachet/powder (4.6g) to 500ml of water.", "Добавьте 1 саше (4,6 g) в 500 ml воды.", "ru_untranslated"),
        # Запрет переведён разрешением.
        (DO_NOT_EXCEED, "Можно превышать рекомендуемую суточную дозу.", "negation_lost"),
        (NOT_FOR_VEGETARIANS, "Подходит вегетарианцам.", "negation_lost"),
        # «С едой» переведено «натощак» / «после еды».
        ("Best taken with food.", "Лучше принимать натощак.", "meal_timing_mistranslated"),
        ("Best taken with food.", "Лучше принимать после еды.", "meal_timing_mistranslated"),
        ("Take on an empty stomach.", "Принимать во время еды.", "meal_timing_mistranslated"),
        # Возраст перевёрнут.
        ("Not suitable for children under 12.", "Не подходит детям старше 12 лет.", "age_mistranslated"),
        ("For adults over 18 only.", "Только взрослым до 18 лет.", "age_mistranslated"),
        ("Consume one capsule daily.", "Принимать 1 капсула в день.", "ru_grammar"),
    ],
)
def test_english_line_checks_catch_bad_translations(source, ru, problem):
    assert problem in sm.line_problems(source, ru, source, language="en")


def test_mistakes_of_the_real_model_pilot_are_caught():
    """Пилот 29.12.2026 (Claude Haiku, 10 карточек): две ошибки, которые проверки пропустили."""
    assert "ru_untranslated" in sm.line_problems(
        "Colour (Beetroot Red)", "краситель (бетрувый красный)", "Colour (Beetroot Red)", language="en"
    )
    # В английской карточке «может содержать» стало «содержит».
    assert "possibility_lost" in sm.line_problems(
        "May contain Milk", "Может содержать молоко.", "Contains traces of milk.", language="en"
    )
    assert sm.line_problems("May contain Milk", "Может содержать молоко.", "May contain milk as well.", language="en") == []
    assert "possibility_lost" in sm.LINE_PROBLEMS  # отказ по ней — повтор перевода


@pytest.mark.parametrize("source", sorted(TRANSLATIONS))
def test_english_line_checks_accept_good_translations(source):
    # Торговое название с ® («Creapure®») и латинское название растения в скобках остаются латиницей.
    assert sm.line_problems(source, TRANSLATIONS[source], source, language="en") == []


def test_turkish_sections_still_go_the_turkish_way():
    parts = sm.section_parts({"product_info": TURKISH_PRODUCT_INFO, "ingredients": TURKISH_INGREDIENTS})

    assert parts["usage"] == ["Günde 1 tane çiğneyerek tüketilebilir."]
    assert sm.line_problems("Günde 1 tane çiğneyerek tüketilebilir.", "По 1 штуке в день, разжёвывая.", "1 piece a day, chewed.") == []


# --- карточка целиком (модель подменена) -------------------------------------------


def _generator(answer):
    """Одна «модель» на оба вида запросов: перевод строк этикетки и карточка."""
    generator = ContentGenerator.__new__(ContentGenerator)
    generator.vector_store = None
    generator.result_applier = AIResultApplier()
    generator._get_prompt_template = lambda *_args, **_kwargs: ""
    translator = _translator()
    prompts = []

    def generate_content(**kwargs):
        if kwargs["system_prompt"].startswith(sm.LINE_SYSTEM_PROMPT_EN):
            return translator.generate_content(**kwargs)
        prompts.append(kwargs)
        return {
            "content": answer,
            "tokens": {"prompt": 900, "completion": 300, "total": 1200, "cached": 0},
            "cost_usd": 0.0,
            "processing_time_ms": 5,
            "model": "test-model",
        }

    generator.llm = SimpleNamespace(model="test-model", generate_content=Mock(side_effect=generate_content))
    return generator, prompts


def test_card_description_gets_the_four_blocks(supplements_session, cards):
    session, service = supplements_session
    service._process_scraped_products(session, [cards["11338776"]])
    product = Product.objects.get(external_id="myvitamins-11338776")
    generator, prompts = _generator(ANSWER)

    log = generator.process_product(product.id, options={"analyze_images": False, "categorize": False, "force": True})
    log.refresh_from_db()

    assert log.status == AIProcessingStatus.COMPLETED, (get_moderation_reasons(log), log.generated_description)
    description = log.generated_description
    # Решение владельца 30.12.2026: у английского источника вводного абзаца модели нет — строка кодом и блоки.
    assert description.startswith("<p>Myvitamins — пищевая добавка, 90 капсул.</p><p>Состав:")
    assert "коллаген в капсулах" not in description
    assert "Состав: гидролизованный пептид говяжьего коллагена, оболочка капсулы (глазирователь" in description
    assert "Способ применения: Принимать по 1 капсуле в день." in description
    assert "Предупреждения: Не превышайте рекомендуемую суточную дозу." in description
    assert "Может содержать молоко." in description
    assert "Хранение: Хранить в прохладном сухом месте, вдали от прямых солнечных лучей." in description
    english = log.extracted_attributes["seo_translations"]["en"]["generated_description"]
    assert "Ingredients: Hydrolysed Bovine Collagen Peptide, Capsule Shell" in english
    assert "How to use: Consume one capsule daily." in english
    assert english.startswith("<p>Myvitamins — food supplement, 90 capsules.</p>") and "is collagen" not in english
    memory = log.raw_llm_response["rule_content"]["supplement"]["memory"]
    assert memory["blocks"] == ["composition", "storage", "usage", "warnings"] and memory["rejected"] == {}

    # Запрос карточки: модели не говорят «товары из Турции» и «турецкие слова», готовые блоки перечислены.
    # Кроме него — два коротких запроса названия товара: перевод и сверка (``supplement_names``).
    assert len(prompts) == 3 and [p["max_tokens"] for p in prompts[1:]] == [300, 300]
    assert "Турци" not in prompts[0]["system_prompt"] and "турецк" not in prompts[0]["system_prompt"].lower()
    payload = json.loads(prompts[0]["user_prompt"].split("\n", 1)[1])
    assert payload["program_blocks"] == ["Состав", "Способ применения", "Предупреждения", "Хранение"]


def test_card_prompt_of_a_turkish_supplement_is_unchanged():
    assert sc.card_system_prompt({"product_info": TURKISH_PRODUCT_INFO}) == sc.SYSTEM_PROMPT
    assert "товары из Турции" in sc.SYSTEM_PROMPT
    assert sc.card_system_prompt({}) == sc.SYSTEM_PROMPT


# --- названия: ошибки пилота 29.12.2026 (текст «что это» от модели) ---------------------


@pytest.mark.parametrize(
    "source_name,product,expected",
    [
        # Дозы нет в названии магазина: 500 — это % от нормы из таблицы, 400 мг — только у одной фасовки.
        ("Myvitamins Vitamin D3 Softgels Vegan 60Softgels", ("Витамин D3 500 МЕ, веганский", "Vitamin D3 500 IU, Vegan"),
         ("Myvitamins Витамин D3, веганский, 60 мягких капсул", "Myvitamins Vitamin D3, Vegan, 60 soft capsules")),
        ("Myvitamins Vitamin D3 Softgels Non-Vegan 360Softgels", ("Витамин D3, 63 мкг", "Vitamin D3, 63 mcg"),
         ("Myvitamins Витамин D3, 360 мягких капсул", "Myvitamins Vitamin D3, 360 soft capsules")),
        ("Myvitamins Collagen Capsules 90Capsules", ("Коллаген в капсулах, 400 мг", "Collagen Capsules, 400 mg"),
         ("Myvitamins Коллаген, 90 капсул", "Myvitamins Collagen, 90 capsules")),
        # Форма повторена отдельным куском.
        ("Myvitamins Hydrate | Electrolyte Powder Apple & Kiwi 90G",
         ("Hydrate Электролитный порошок с яблоком и киви, порошок", "Hydrate Electrolyte Powder Apple and Kiwi, Powder"),
         ("Myvitamins Hydrate Электролитный порошок с яблоком и киви, 90 г",
          "Myvitamins Hydrate Electrolyte Powder Apple and Kiwi, 90 g")),
        ("Myvitamins Hydrate | Electrolyte Powder Apple & Kiwi 90G",
         ("Hydrate Электролитный порошок с яблоком и киви, стик", "Hydrate Electrolyte Powder Apple and Kiwi, Stick"),
         ("Myvitamins Hydrate Электролитный порошок с яблоком и киви, 90 г",
          "Myvitamins Hydrate Electrolyte Powder Apple and Kiwi, 90 g")),
        # Форма штучной фасовки названа в середине — в фасовке остаётся число.
        ("Myvitamins Multivitamin Gummies Strawberry 60gummies",
         ("Мультивитаминные жевательные конфеты с клубникой", "Multivitamin Gummies Strawberry"),
         ("Myvitamins Мультивитаминные жевательные конфеты с клубникой, 60 шт.",
          "Myvitamins Multivitamin Gummies Strawberry, 60 pcs")),
    ],
)
def test_title_mistakes_of_the_real_model_pilot_are_fixed_by_code(source_name, product, expected):
    pack = sc.parse_pack(source_name)
    texts = sc.english_source_product(dict(zip(("ru", "en"), product)), pack, source_name)

    titles = tuple(sc.assemble_title("Myvitamins", texts[locale], sc.title_pack(texts[locale], pack, locale), locale)
                   for locale in ("ru", "en"))

    assert titles == expected


def test_numbers_of_the_source_name_stay_in_the_title():
    name = "Myvitamins Vitamin C 1000mg Tablets 60Tablets"
    pack = sc.parse_pack(name)
    texts = sc.english_source_product({"ru": "Витамин C 1000 мг", "en": "Vitamin C 1000 mg"}, pack, name)
    assert texts == {"ru": "Витамин C 1000 мг", "en": "Vitamin C 1000 mg"}
    assert sc.title_pack(texts["ru"], pack, "ru") == "60 таблеток"


def test_reworded_negation_is_not_rejected():
    """Пилот 30.12.2026: «Not suitable for vegetarians.» отклонён как negation_lost — блок предупреждений пропал у одной
    карточки. Ответ модели не сохранился; вероятный пересказ своими словами — «Unsuitable …»."""
    assert sm.line_problems(
        "Not suitable for vegetarians.", "Не подходит для вегетарианцев.", "Unsuitable for vegetarians.", language="en"
    ) == []


@pytest.mark.parametrize(
    "source_name,product,expected",
    [
        # Вещества не из названия магазина (модель брала их из описания).
        ("Myprotein Berberine Capsules 30CAPSULES", ("Берберин с хромом", "Berberine with Chromium"),
         {"ru": "Берберин", "en": "Berberine"}),
        ("Myvitamins Hydrate | Electrolyte Powder Summer Berries 90G",
         ("Hydrate Электролитный порошок со вкусом летних ягод с биотином, цинком и гиалуроновой кислотой",
          "Hydrate Electrolyte Powder Summer Berries with Biotin, Zinc and Hyaluronic Acid"),
         {"ru": "Hydrate Электролитный порошок со вкусом летних ягод",
          "en": "Hydrate Electrolyte Powder Summer Berries"}),
        # «with» про слова названия магазина остаётся.
        ("Myvitamins Hydrate | Electrolyte Powder Apple & Kiwi 90G",
         ("Hydrate Электролитный напиток со вкусом яблока и киви", "Hydrate Electrolyte Drink with Apple & Kiwi Flavour"),
         {"ru": "Hydrate Электролитный напиток со вкусом яблока и киви",
          "en": "Hydrate Electrolyte Drink with Apple & Kiwi Flavour"}),
        # Обрывок после снятой формы: «веганские мягкие капсулы» → «веганский».
        ("Myvitamins Vitamin D3 Softgels Vegan 60Softgels", ("Витамин D3, веганские мягкие капсулы", "Vitamin D3 Vegan Softgels"),
         {"ru": "Витамин D3, веганский", "en": "Vitamin D3 Vegan"}),
    ],
)
def test_title_leftovers_of_the_third_pilot_run(source_name, product, expected):
    texts = dict(zip(("ru", "en"), product))
    assert sc.english_source_product(texts, sc.parse_pack(source_name), source_name) == expected
