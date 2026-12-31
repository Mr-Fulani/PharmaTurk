"""Правки обработки БАДов по пилоту английского источника (31.12.2026, 10 карточек на проде).

Каждый тест — случай из пилота: линейка «Hair, Skin and Nails Gummies» с пятью разными названиями, SEO «Волосы —
купить», форма в названии дважды, заглавная буква посреди названия, «экстракт плодов монаха», пропавший блок
«Предупреждения», вводный абзац из одной фразы, неразобранный ответ модели. Модель подменена.
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.ai.services import llm_client as llm_module
from apps.ai.services import supplement_content as sc
from apps.ai.services import supplement_glossary as sg
from apps.ai.services import supplement_memory as sm
from apps.ai.services.claude_client import ClaudeUnavailable

LINE_RU = "Комплекс для волос, кожи и ногтей"


# --- 1. линейка: одно название у всех вкусов и фасовок ----------------------------

@pytest.mark.parametrize("middle, ru, en", [
    ("Hair, Skin and Nails Gummies Blueberry", f"{LINE_RU}, черника", "Hair, Skin and Nails, Blueberry"),
    ("Hair, Skin and Nails Gummies Cherry", f"{LINE_RU}, вишня", "Hair, Skin and Nails, Cherry"),
    ("Hair, Skin and Nails Gummies Strawberry (Vegan)", f"{LINE_RU}, клубника, веганский",
     "Hair, Skin and Nails, Strawberry, Vegan"),
    ("Hair, Skin and Nails Gummies Sugar Free Strawberry", f"{LINE_RU}, без сахара, клубника",
     "Hair, Skin and Nails, Sugar Free, Strawberry"),
    ("Hair, Skin and Nails Gummies", LINE_RU, "Hair, Skin and Nails"),
])
def test_known_line_is_named_by_the_dictionary(middle, ru, en):
    assert sg.line_product(middle) == (ru, en)


def test_unknown_word_next_to_the_line_leaves_the_name_to_the_model():
    assert sg.line_product("Hair, Skin and Nails Gummies Dragonfruit") is None
    assert sg.line_product("Collagen Capsules") is None
    assert sg.line_product("BETAGLUKAN SURUP KARA MURVER EKSTRESI") is None


def _answer(product_ru, product_en, description_ru="Myvitamins — жевательные конфеты."):
    return {
        "brand": "Myvitamins", "brand_ru": "",
        "product": {"ru": product_ru, "en": product_en},
        "ingredients": [], "serving": {"ru": "", "en": ""},
        "description": {"ru": [description_ru], "en": ["Myvitamins gummies."]},
    }


def _run(source_name, answer, settings):
    settings.ANTHROPIC_API_KEY = ""  # судья описаний не вызывается
    llm = SimpleNamespace(generate_content=Mock(return_value={
        "content": answer, "tokens": {"prompt": 1, "completion": 1, "total": 2, "cached": 0}, "cost_usd": 0.0,
    }))
    result = sc.run_supplement_content(
        None, {"name": source_name, "attributes": {"origin_country_code": "GB"}}, llm,
    )
    return result["content"]


@pytest.mark.django_db
@pytest.mark.parametrize("source_name, model_ru", [
    # Пять названий модели из пилота — на выходе одно.
    ("Myvitamins Hair, Skin and Nails Gummies Blueberry 60 Gummies", "Волосы, кожа и ногти, жевательные конфеты, черника"),
    ("Myvitamins Hair, Skin and Nails Gummies Blueberry 120 Gummies",
     "Мультивитаминные жевательные конфеты с витамином C, цинком и селеном, вкус черники"),
])
def test_line_title_does_not_depend_on_the_model_wording(source_name, model_ru, settings):
    content = _run(source_name, _answer(model_ru, "Hair, Skin and Nails Gummies, Blueberry"), settings)

    count = source_name.split()[-2]
    assert content["ru"]["generated_title"] == f"Myvitamins {LINE_RU}, черника, {count} жевательных конфет"
    assert content["en"]["generated_title"] == f"Myvitamins Hair, Skin and Nails, Blueberry, {count} gummies"
    assert content["ru"]["generated_title"].count("жевательн") == 1


# --- 2. SEO: название линейки не режется по запятой --------------------------------

def test_seo_short_name_of_a_line_is_not_cut_at_the_first_comma():
    pack = sc.parse_pack("Myvitamins Hair, Skin and Nails Gummies Blueberry 60 Gummies")
    product = {"ru": f"{LINE_RU}, черника", "en": "Hair, Skin and Nails, Blueberry"}

    seo = sc.build_seo("Myvitamins", "Майвитаминс", product, pack, from_turkey=False)

    assert seo["ru"]["seo_title"] == f"Майвитаминс (Myvitamins) {LINE_RU} — купить"
    assert seo["en"]["seo_title"] == "Myvitamins Hair, Skin and Nails, Blueberry, 60 gummies — buy online"
    assert "комплекс для волос кожи и ногтей" in seo["ru"]["keywords"]
    assert "БАД комплекс для волос кожи и ногтей" in seo["ru"]["keywords"]
    assert "Hair Skin and Nails" in seo["en"]["keywords"]
    for locale in ("ru", "en"):
        assert len(seo[locale]["seo_title"]) <= 70
        # Ключевые слова делятся запятыми — внутри фразы запятых нет, обрезков «волосы» / «Hair» нет.
        assert not any("," in keyword for keyword in seo[locale]["keywords"])
        assert "волосы" not in seo[locale]["keywords"] and "Hair" not in seo[locale]["keywords"]


def test_seo_short_name_of_other_products_is_cut_as_before():
    """Турецкие карточки: «что это» по-прежнему режется по первой запятой."""
    pack = sc.parse_pack("MEGA-FARMA BETAGLUKAN SURUP 150 ml şişe")
    product = {"ru": "Бетаглюкан, экстракт чёрной бузины и цинк, сироп", "en": "Beta-Glucan, Black Elderberry Extract and Zinc Syrup"}

    seo = sc.build_seo("MEGA-FARMA", "Мега-Фарма", product, pack)

    assert seo["ru"]["seo_title"] == "Мега-Фарма (MEGA-FARMA) Бетаглюкан — купить из Турции"
    assert "бетаглюкан" in seo["ru"]["keywords"] and "БАД бетаглюкан" in seo["ru"]["keywords"]
    assert seo["ru"]["seo_description"].endswith("Заявка менеджеру, доставка 3–14 дней.")


# --- 3. форма в названии один раз, без заглавной буквы посередине ------------------

def test_piece_form_between_commas_is_not_repeated():
    pack = sc.parse_pack("Myvitamins Multivitamin Gummies Strawberry 60gummies")

    assert sc._without_piece_form("Мультивитамины, жевательные конфеты, клубника", pack, "ru") == "Мультивитамины, клубника"
    assert sc._without_piece_form("Multivitamin, Gummies, Strawberry", pack, "en") == "Multivitamin, Strawberry"
    # Вещество и вкус остаются.
    assert sc._without_piece_form("Витамин C, апельсин", pack, "ru") == "Витамин C, апельсин"


def test_form_stays_when_the_pack_is_counted_in_servings():
    pack = sc.parse_pack("Myvitamins Vitamin D Gummies Orange 60servings")

    assert pack.ru == "60 порций"
    assert sc._without_piece_form("Витамин D, жевательные конфеты, апельсин", pack, "ru") == (
        "Витамин D, жевательные конфеты, апельсин"
    )


@pytest.mark.parametrize("text, expected", [
    ("Витамин D Жевательные конфеты, апельсин", "Витамин D, жевательные конфеты, апельсин"),
    ("Омега-3, Мягкие капсулы", "Омега-3, мягкие капсулы"),
    ("Магний Порошок", "Магний, порошок"),
    # Первое слово и остальной текст не трогаются.
    ("Жевательные конфеты для детей", "Жевательные конфеты для детей"),
    ("Бетаглюкан с экстрактом чёрной бузины и цинком, сироп", "Бетаглюкан с экстрактом чёрной бузины и цинком, сироп"),
    ("Витамин C и Цинк", "Витамин C и Цинк"),
])
def test_form_word_in_the_middle_is_lower_case(text, expected):
    assert sc._form_case(text) == expected


@pytest.mark.django_db
def test_vitamin_d_gummies_title_from_the_pilot(settings):
    content = _run(
        "Myvitamins Vitamin D Gummies Orange 60servings",
        _answer("Витамин D Жевательные конфеты, апельсин", "Vitamin D Gummies, Orange"), settings,
    )

    assert content["ru"]["generated_title"] == "Myvitamins Витамин D, жевательные конфеты, апельсин, 60 порций"
    # С фасовкой заголовок длиннее 70 знаков — без неё, но с «купить» (в пилоте «купить» не было).
    assert content["ru"]["seo_title"] == "Myvitamins Витамин D, жевательные конфеты, апельсин — купить"
    assert "витамин D" in content["ru"]["keywords"]


# --- 4. словарь состава ------------------------------------------------------------

def test_monk_fruit_is_checked_by_the_glossary():
    assert "supplement_ingredient_mistranslated" in sm.line_problems(
        "Monkfruit Extract", "Экстракт плодов монаха", "Monkfruit Extract", "en"
    )
    assert sm.line_problems("Monkfruit Extract", "Экстракт архата (монк-фрут)", "Monkfruit Extract", "en") == []
    assert sm.line_problems("Monk Fruit Extract", "Экстракт архата", "Monk Fruit Extract", "en") == []
    # Остальные строки состава пилота проходят как прежде.
    assert sm.line_problems("Maca Root Powder", "Порошок корня маки", "Maca Root Powder", "en") == []
    assert sm.line_problems("Beef Gelatine", "Говяжий желатин", "Beef Gelatine", "en") == []


def test_english_line_prompt_names_the_terms_from_the_pilot():
    for term in ("пеногаситель", "архат (монк-фрут)", "рапсовое масло"):
        assert term in sm.LINE_SYSTEM_PROMPT_EN
    # Запрос турецких строк не менялся.
    assert "пеногаситель" not in sm.LINE_SYSTEM_PROMPT and "монк" not in sm.LINE_SYSTEM_PROMPT


def test_flavour_preposition_is_fixed_in_blocks():
    assert sc._block_wording("Натуральный ароматизатор с вкусом черники и клубники") == (
        "Натуральный ароматизатор со вкусом черники и клубники"
    )
    assert sc._block_wording("Конфеты со вкусом вишни") == "Конфеты со вкусом вишни"


# --- 6. сбои пилота ----------------------------------------------------------------

@pytest.mark.parametrize("ru, en", [
    ("Не подходит для вегетарианцев.", "Not appropriate for vegetarians."),
    ("Непригоден для вегетарианцев.", "Unsuitable for vegetarians."),
    ("Не подходит вегетарианцам.", "Unsuitable for vegetarians."),
])
def test_correct_translation_of_a_prohibition_is_accepted(ru, en):
    assert sm.line_problems("Not suitable for vegetarians.", ru, en, "en") == []


def test_lost_prohibition_is_still_rejected():
    assert "negation_lost" in sm.line_problems(
        "Not suitable for vegetarians.", "Подходит вегетарианцам.", "Suitable for vegetarians.", "en"
    )
    assert "negation_lost" in sm.line_problems(
        "Do not exceed the stated recommended daily dose.", "Превышайте рекомендуемую дозу.",
        "Exceed the recommended dose.", "en",
    )


def test_intro_line_is_added_when_the_model_text_does_not_name_the_product():
    pack = sc.parse_pack("Myvitamins Hair, Skin and Nails Gummies Blueberry 120 Gummies")
    intro = sc.code_intro("Myvitamins", pack, "ru")
    blocks = ["Состав: Глюкозный сироп, Сахароза."]

    text = sc.build_description(
        ["Продукт подходит для вегетарианцев."], "ru", blocks=blocks, intro=intro, brand="Myvitamins",
    )

    assert text.startswith(
        "<p>Myvitamins — пищевая добавка, 120 жевательных конфет.</p><p>Продукт подходит для вегетарианцев.</p>"
    )


def test_intro_line_is_not_added_when_the_model_names_the_product():
    pack = sc.parse_pack("MEGA-FARMA BETAGLUKAN SURUP 150 ml şişe")
    paragraphs = ["MEGA-FARMA — сироп с бетаглюканом во флаконе 150 мл."]

    with_intro = sc.build_description(
        paragraphs, "ru", intro=sc.code_intro("MEGA-FARMA", pack, "ru"), brand="MEGA-FARMA",
    )

    assert with_intro == sc.build_description(paragraphs, "ru")
    # Все предложения модели выпали, а блоки есть — строка кодом называет товар.
    only_blocks = sc.build_description(
        ["Помогает при простуде."], "ru", blocks=["Состав: вода."], intro="X — пищевая добавка.", brand="X",
    )
    assert only_blocks.startswith("<p>X — пищевая добавка.</p><p>Состав: вода.</p>")
    # Все предложения модели выпали — строка кодом не подставляется, как и раньше.
    assert sc.build_description(["Помогает при простуде."], "ru", intro="X — пищевая добавка.", brand="X") == ""


def _client(side_effect):
    client = llm_module.LLMClient.__new__(llm_module.LLMClient)
    client.claude = object()
    client._generate_with_claude = Mock(side_effect=side_effect)
    return client


def test_unparsed_json_answer_is_asked_again_once(settings):
    settings.AI_OPENAI_ENABLED = False
    client = _client([ClaudeUnavailable("json"), {"content": {"ok": 1}}])

    assert client.generate_content("system", "user") == {"content": {"ok": 1}}
    assert client._generate_with_claude.call_count == 2


def test_second_unparsed_answer_and_other_failures_are_not_repeated(settings):
    settings.AI_OPENAI_ENABLED = False
    twice = _client([ClaudeUnavailable("json"), ClaudeUnavailable("json")])
    with pytest.raises(ClaudeUnavailable):
        twice.generate_content("system", "user")
    assert twice._generate_with_claude.call_count == 2

    refusal = _client([ClaudeUnavailable("refusal")])
    with pytest.raises(ClaudeUnavailable):
        refusal.generate_content("system", "user")
    assert refusal._generate_with_claude.call_count == 1


# --- прогон семи карточек настоящей моделью (31.12.2026) ----------------------------

def test_servings_of_pieces_is_not_a_pack_count():
    pack = sc.parse_pack("Myvitamins Hair, Skin and Nails Gummies Cherry 60 Gummies")

    assert not sc.pack_mismatch("The pack contains 60 gummies, 30 servings of 2 gummies each.", pack)
    assert not sc.pack_mismatch("One pack contains 30 servings of 2 gummies.", pack)
    assert not sc.pack_mismatch("В одной упаковке 30 порций по 2 конфеты.", pack)
    assert sc.pack_mismatch("The pack contains 90 gummies.", pack)
    assert sc.pack_mismatch("В упаковке 90 жевательных конфет.", pack)


def test_mixed_case_of_composition_components_becomes_lower_case():
    blocks = sm.SupplementBlocks(parts={"composition": ["a", "b", "c", "d"]})
    blocks.ru = {"composition": ["глюкозный сироп", "Желирующий агент (пектин)", "Витамин C", "DL-альфа-токоферол"]}
    blocks.en = {"composition": ["Glucose Syrup", "Gelling Agent (Pectin)", "Vitamin C", "DL-Alpha-Tocopherol"]}

    assert sc.memory_block_texts(blocks, "ru") == [
        "Состав: глюкозный сироп, желирующий агент (пектин), витамин C, DL-альфа-токоферол."
    ]
    assert sc.memory_block_texts(blocks, "en") == [
        "Ingredients: Glucose Syrup, Gelling Agent (Pectin), Vitamin C, DL-Alpha-Tocopherol."
    ]
    # Блок, где все компоненты с заглавной, остаётся как был.
    blocks.ru = {"composition": ["Глюкозный сироп", "Желирующий агент (пектин)"]}
    blocks.en = {"composition": ["Glucose Syrup", "Gelling Agent (Pectin)"]}
    blocks.parts = {"composition": ["a", "b"]}
    assert sc.memory_block_texts(blocks, "ru") == ["Состав: Глюкозный сироп, Желирующий агент (пектин)."]


# --- переобработка на проде после выпуска (31.12.2026) -----------------------------

def test_line_words_are_cut_from_the_brand():
    name = "Myvitamins Hair, Skin and Nails Gummies Strawberry (Vegan) 60 Gummies"

    assert sg.brand_before_line("Myvitamins Hair, Skin and Nails", name) == "Myvitamins"
    assert sg.brand_before_line("Myvitamins Hair", name) == "Myvitamins"
    assert sg.brand_before_line("Myvitamins", name) == "Myvitamins"
    # Без линейки в названии бренд не меняется, в том числе турецкий из нескольких слов.
    assert sg.brand_before_line("ZADE VITAL", "ZADE VITAL A VITAMINI KAPSUL 500 mg") == "ZADE VITAL"
    assert sg.brand_before_line("OCEAN SMART GUMMIES DEFENCE", "OCEAN SMART GUMMIES DEFENCE C VITAMINI 60 tablet") == (
        "OCEAN SMART GUMMIES DEFENCE"
    )


@pytest.mark.django_db
def test_line_title_when_the_model_puts_the_line_into_the_brand(settings):
    """32651 на проде: бренд модели «Myvitamins Hair, Skin and Nails», название — «… Витамины для волос…»."""
    answer = _answer(
        "Витамины для волос, кожи и ногтей, жевательные конфеты с клубникой (веганские)",
        "Hair, Skin and Nails Vitamins Strawberry Vegan",
    )
    answer["brand"] = "Myvitamins Hair, Skin and Nails"

    content = _run("Myvitamins Hair, Skin and Nails Gummies Strawberry (Vegan) 60 Gummies", answer, settings)

    assert content["ru"]["generated_title"] == (
        f"Myvitamins {LINE_RU}, клубника, веганский, 60 жевательных конфет"
    )
    assert content["en"]["generated_title"] == "Myvitamins Hair, Skin and Nails, Strawberry, Vegan, 60 gummies"
    assert content["ru"]["seo_title"] == f"Myvitamins {LINE_RU} — купить"
