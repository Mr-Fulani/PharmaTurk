"""Правки обработки БАДов по повторному пилоту английского источника (01.01.2027, 13 карточек на проде).

Правило владельца 31.12.2026: карточка повторяет источник. Магазин отдаёт бренд, название товара и вариант
(вкус или признак) отдельными полями — код берёт их оттуда, модель переводит только название товара. Случаи
пилота: товар в бренде («Myvitamins Marine Collagen Морской коллаген…»), пропавшие «Vegan» / «Non-Vegan», два
названия у двух вкусов одного товара, добавленное моделью «моногидрат», потерянное предупреждение о витамине B6,
ложный ``title_category_mismatch`` на «для сна» и «креатин».

Прогон всего каталога без записи (02.01.2027, 137 карточек): название и вкус переводятся отдельными короткими
запросами со сверкой (``supplement_names``), частые вкусы и признаки — словарём. Модель подменена.
"""

import json
from types import SimpleNamespace

import pytest

from apps.ai.models import AIProcessingLog
from apps.ai.services import supplement_content as sc
from apps.ai.services import supplement_glossary as sg
from apps.ai.services import supplement_memory as sm
from apps.ai.services import supplement_names as sn
from apps.ai.services import supplement_seo_refresh
from apps.ai.services.semantic_validator import SemanticValidator
from apps.catalog.models import Category, Product


def _input(name, brand, group_title, flavour=""):
    """Вход обработки, как его собирает парсер: название = бренд, товар, вариант, фасовка."""
    return {
        "name": name, "brand": brand,
        "attributes": {"origin_country_code": "GB", "myvitamins_group_title": group_title, "flavour": flavour},
    }


MARINE_PINK = _input(
    "Myvitamins Marine Collagen Pink Grapefruit 360G", "Myvitamins", "Myvitamins Marine Collagen", "Pink Grapefruit"
)
HYDRATE_BERRIES = _input(
    "Myvitamins Hydrate | Electrolyte Powder Summer Berries 90G", "Myvitamins", "Hydrate | Electrolyte Powder",
    "Summer Berries",
)
HYDRATE_APPLE = _input(
    "Myvitamins Hydrate | Electrolyte Powder Apple & Kiwi 90G", "Myvitamins", "Hydrate | Electrolyte Powder",
    "Apple & Kiwi",
)
CREAPURE = _input(
    "Myprotein Creapure® Micronized Creatine 245Capsules", "Myprotein", "Myprotein Creapure® Micronized Creatine"
)
THREE_IN_ONE = _input(
    "Myvitamins 3-in-1 Creatine + Collagen + Electrolytes Mixed Berry Lime 237G", "Myvitamins",
    "3-in-1 Creatine + Collagen + Electrolytes", "Mixed Berry Lime",
)


CARD_ANSWER = {
    "brand": "Что угодно", "brand_ru": "",
    # «Что это» общего запроса у карточки с частями от магазина не используется.
    "product": {"ru": "Не то название с экстрактом 10:1", "en": "Wrong Name with 10:1 Extract"},
    "ingredients": [], "serving": {"ru": "", "en": ""},
    "description": {"ru": ["Пищевая добавка."], "en": ["Food supplement."]},
}
OK = {"added": [], "lost": [], "translit": []}


class FakeLLM:
    """Модель по запросам: названия — ``names`` (значение-список — ответы по очереди), сверка — ``checks``
    (по переводу), вкусы — ``flavours``; общий запрос карточки — ``CARD_ANSWER``."""

    def __init__(self, names=None, flavours=None, checks=None):
        self.names, self.flavours, self.checks = dict(names or {}), dict(flavours or {}), dict(checks or {})
        self.calls = []

    def generate_content(self, system_prompt, user_prompt, **_kwargs):
        if system_prompt.startswith(sn.NAME_PROMPT):
            kind, key = "name", json.loads(user_prompt)["name"]
            answer = self.names.get(key, "")
            if isinstance(answer, list):
                answer = answer.pop(0) if answer else ""
            content = {"ru": answer}
        elif system_prompt == sn.CHECK_PROMPT:
            kind, key = "check", json.loads(user_prompt)["ru"]
            content = self.checks.get(key, OK)
        elif system_prompt == sn.FLAVOUR_PROMPT:
            kind, key = "flavour", json.loads(user_prompt)["flavour"]
            content = {"ru": self.flavours.get(key, "")}
        else:
            kind, key, content = "card", "", CARD_ANSWER
        self.calls.append((kind, key, user_prompt))
        return {"content": content, "tokens": {"prompt": 1, "completion": 1, "total": 2, "cached": 0}, "cost_usd": 0.001}

    def kinds(self):
        return [kind for kind, _key, _prompt in self.calls]


def _run(input_data, settings, **answers):
    settings.ANTHROPIC_API_KEY = ""  # судья описаний не вызывается
    llm = FakeLLM(**answers)
    return sc.run_supplement_content(None, input_data, llm), llm


def _log(result, input_data):
    """Лог обработки с этим результатом — то, что читает ``log_problems``."""
    content = result["content"]
    return SimpleNamespace(
        raw_llm_response={"rule_content": result["rule_content"]}, input_data=input_data,
        generated_title=content["ru"].get("generated_title", ""),
        generated_description=content["ru"].get("generated_description", ""),
        extracted_attributes={"seo_translations": {"en": content["en"]}},
    )


# --- части названия от магазина ----------------------------------------------------

def test_shop_card_takes_the_parts_from_the_parser_fields():
    card = sc.shop_card(HYDRATE_APPLE, HYDRATE_APPLE["name"])

    assert (card.brand, card.trade, card.product, card.variant) == (
        "Myvitamins", "Hydrate", "Electrolyte Powder", "Apple & Kiwi"
    )
    assert card.model_name == "Myvitamins Electrolyte Powder 90G"
    marine = sc.shop_card(MARINE_PINK, MARINE_PINK["name"])
    assert (marine.brand, marine.trade, marine.product, marine.variant) == (
        "Myvitamins", "", "Marine Collagen", "Pink Grapefruit"
    )


@pytest.mark.parametrize("input_data", [
    # Турецкий источник и прежние карточки: полей магазина нет.
    {"name": "SOLGAR VITAMIN D3 1000 IU YUMUSAK KAPSUL 100 kapsül", "brand": "SOLGAR", "attributes": {}},
    {"name": "Myvitamins Collagen Capsules 90Capsules", "attributes": {"origin_country_code": "GB"}},
    # Название собрано не из этих полей — части не угадываются.
    _input("Myvitamins Collagen Capsules 90Capsules", "Myvitamins", "Marine Collagen"),
    _input("Myvitamins Collagenix Vanilla 250G", "Myvitamins", "Collagen"),
])
def test_without_shop_fields_the_name_is_read_as_before(input_data):
    assert sc.shop_card(input_data, input_data["name"]) is None


# --- а) товар не попадает в бренд ---------------------------------------------------

@pytest.mark.django_db
def test_product_words_do_not_get_into_the_brand(settings):
    """32657: модель назвала брендом «Myvitamins Marine Collagen» — вышло «Myvitamins Marine Collagen Морской…»."""
    result, llm = _run(MARINE_PINK, settings, names={"Marine Collagen": "Морской коллаген"})

    assert result["content"]["ru"]["generated_title"] == "Myvitamins Морской коллаген, розовый грейпфрут, 360 г"
    assert result["content"]["en"]["generated_title"] == "Myvitamins Marine Collagen, Pink Grapefruit, 360 g"
    supplement = result["rule_content"]["supplement"]
    assert supplement["brand"] == "Myvitamins" and supplement["brand_from_model"] is True
    # Общий запрос, перевод названия и его сверка; вкус — из словаря, без запроса.
    assert llm.kinds() == ["card", "name", "check"]
    # Расход всех запросов сложен.
    assert result["cost_usd"] == 0.003


# --- б) название, вкус и признаки — кодом -------------------------------------------

@pytest.mark.django_db
@pytest.mark.parametrize("name, flavour, title_ru, title_en", [
    ("Myvitamins A-Z Multivitamin Tablets Non-Vegan 90Tablets", "Non-Vegan",
     "Myvitamins Мультивитамины A-Z, не для веганов, 90 таблеток", "Myvitamins A-Z Multivitamin, Non-Vegan, 90 tablets"),
    ("Myvitamins A-Z Multivitamin Tablets Vegan 60Capsules", "Vegan",
     "Myvitamins Мультивитамины A-Z, для веганов, 60 капсул", "Myvitamins A-Z Multivitamin, Vegan, 60 capsules"),
])
def test_shop_sign_is_kept_in_the_title(name, flavour, title_ru, title_en, settings):
    """32667–32669: модель писала «Мультивитамины A-Z, 90 таблеток» — признак магазина пропадал."""
    data = _input(name, "Myvitamins", "A-Z Multivitamin Tablets", flavour)

    result, llm = _run(data, settings, names={"A-Z Multivitamin Tablets": "Мультивитамины A-Z"})

    assert result["content"]["ru"]["generated_title"] == title_ru
    assert result["content"]["en"]["generated_title"] == title_en
    assert "flavour" not in llm.kinds()
    assert sc.log_problems(_log(result, data)) == {}


@pytest.mark.parametrize("variant, signs, flavour", [
    ("Vegan", ["для веганов"], ""),
    ("Non-Vegan", ["не для веганов"], ""),
    ("Unflavoured", ["без вкуса"], ""),
    ("Sugar Free Strawberry", ["без сахара"], "Strawberry"),
    ("Sugar Free Apple", ["без сахара"], "Apple"),
    ("Red Apple (Sugar Free)", ["без сахара"], "Red Apple"),
    ("Red Apple (Extra Strength)", ["повышенная дозировка"], "Red Apple"),
    ("Orange (High Strength)", ["высокая дозировка"], "Orange"),
    ("Strawberry (Vegan)", ["для веганов"], "Strawberry"),
    ("Pink Grapefruit", [], "Pink Grapefruit"),
    ("", [], ""),
])
def test_variant_is_split_into_signs_and_flavour(variant, signs, flavour):
    assert sg.variant_parts(variant) == (signs, flavour)


@pytest.mark.parametrize("flavour, ru", [
    ("Orange", "апельсин"),  # модель писала «оранжевый»
    ("Cherry Raspberry", "вишня и малина"),
    ("Apple & Kiwi", "яблоко и киви"),
    ("Mixed Berry Lime", "ягодный микс и лайм"),
    ("Red Apple", "красное яблоко"),
    ("Watermelon", "арбуз"),
    ("Vimto", ""),  # незнакомое слово — запрос к модели
    ("Dragon Fruit", ""),
])
def test_common_flavours_come_from_the_dictionary(flavour, ru):
    assert sg.flavour_ru(flavour) == ru


@pytest.mark.django_db
def test_sign_and_flavour_of_one_variant(settings):
    """«Sugar Free Apple» модель переводила «сахарный без сахара, яблоко»."""
    data = _input(
        "Myvitamins Apple Cider Vinegar Gummies Sugar Free Apple 60gummies", "Myvitamins",
        "Apple Cider Vinegar Gummies", "Sugar Free Apple",
    )

    result, llm = _run(data, settings, names={"Apple Cider Vinegar Gummies": "Жевательные конфеты с яблочным уксусом"})

    assert result["content"]["ru"]["generated_title"] == (
        "Myvitamins Жевательные конфеты с яблочным уксусом, яблоко, без сахара, 60 шт."
    )
    assert result["content"]["en"]["generated_title"] == (
        "Myvitamins Apple Cider Vinegar Gummies, Sugar Free Apple, 60 pcs"
    )
    assert "flavour" not in llm.kinds()


@pytest.mark.django_db
def test_unknown_flavour_is_asked_once_and_remembered(settings):
    data = _input("Myvitamins Multivitamin Gummies Vimto 60gummies", "Myvitamins", "Multivitamin Gummies", "Vimto")
    answers = {"names": {"Multivitamin Gummies": "Мультивитамины"}, "flavours": {"Vimto": "Vimto"}}

    first, llm = _run(data, settings, **answers)
    again, llm_again = _run(data, settings, **answers)

    # Торговая марка вкуса остаётся латиницей (модель писала «винто»).
    assert first["content"]["ru"]["generated_title"] == "Myvitamins Мультивитамины, Vimto, 60 жевательных конфет"
    assert llm.kinds() == ["card", "name", "check", "flavour"]
    # Второй раз и название, и вкус — из памяти.
    assert llm_again.kinds() == ["card"]
    assert again["content"]["ru"]["generated_title"] == first["content"]["ru"]["generated_title"]


@pytest.mark.django_db
@pytest.mark.parametrize("answer", ["", "винто 2", "со вкусом винто", "Cola"])
def test_untranslated_flavour_sends_the_title_to_moderation(answer, settings):
    data = _input("Myvitamins Multivitamin Gummies Vimto 60gummies", "Myvitamins", "Multivitamin Gummies", "Vimto")

    result, _ = _run(data, settings, names={"Multivitamin Gummies": "Мультивитамины"}, flavours={"Vimto": answer})

    assert result["content"]["ru"]["generated_title"] == "Myvitamins Мультивитамины, 60 жевательных конфет"
    assert sc.log_problems(_log(result, data))["title"] == ["supplement_variant_lost"]
    assert sc._remembered(sc.VARIANT_NAMESPACE, "Vimto") is None


@pytest.mark.django_db
def test_flavours_of_one_product_get_one_name(settings):
    """32659 и 32660: «Электролитный порошок, летние ягоды» и «Электролитный напиток со вкусом яблока и киви»."""
    first, _ = _run(HYDRATE_BERRIES, settings, names={"Electrolyte Powder": "Электролитный порошок"})
    second, llm = _run(HYDRATE_APPLE, settings, names={"Electrolyte Powder": "Электролитный напиток"})

    assert first["content"]["ru"]["generated_title"] == "Myvitamins Hydrate Электролитный порошок, летние ягоды, 90 г"
    assert second["content"]["ru"]["generated_title"] == "Myvitamins Hydrate Электролитный порошок, яблоко и киви, 90 г"
    assert second["content"]["en"]["generated_title"] == "Myvitamins Hydrate Electrolyte Powder, Apple & Kiwi, 90 g"
    # Название второй карточки — из памяти: модель о нём не спрашивают.
    assert llm.kinds() == ["card"]
    # Общий запрос видит название без торгового названия и вкуса.
    assert '"source_name": "Myvitamins Electrolyte Powder 90G"' in llm.calls[0][2]


@pytest.mark.django_db
def test_form_word_of_the_trade_name_is_dropped(settings):
    """«ZMA Capsules | Zinc, Magnesium & Vitamin B6» — в названии было «ZMA Capsules Цинк…»."""
    data = _input(
        "Myprotein ZMA Capsules | Zinc, Magnesium & Vitamin B6 90Capsules", "Myprotein",
        "ZMA Capsules | Zinc, Magnesium & Vitamin B6",
    )

    result, _ = _run(data, settings, names={"Zinc, Magnesium & Vitamin B6": "Цинк, магний и витамин B6"})

    assert result["content"]["ru"]["generated_title"] == "Myprotein ZMA Цинк, магний и витамин B6, 90 капсул"
    assert result["content"]["en"]["generated_title"] == "Myprotein ZMA Zinc, Magnesium & Vitamin B6, 90 capsules"


@pytest.mark.django_db
def test_number_at_the_start_of_the_name_is_not_a_brand_number(settings):
    """32683: «Myvitamins 6 Комплекс из шести грибов» — «6» из «6 In 1» ушло в бренд."""
    data = _input(
        "Myvitamins 6 In 1 Mushroom Complex Capsules 60CAPSULES", "Myvitamins", "6 In 1 Mushroom Complex Capsules"
    )

    result, _ = _run(data, settings, names={"6 In 1 Mushroom Complex Capsules": "Комплекс грибов 6 в 1"})

    assert result["content"]["ru"]["generated_title"] == "Myvitamins Комплекс грибов 6 в 1, 60 капсул"
    assert result["content"]["en"]["generated_title"] == "Myvitamins 6 In 1 Mushroom Complex, 60 capsules"
    assert result["rule_content"]["supplement"]["brand"] == "Myvitamins"


@pytest.mark.django_db
def test_form_named_in_the_title_is_kept_in_both_languages(settings):
    """«Липид-связывающие, 30 таблеток», «Суставы,, 30 капсул» — форму снимал код; теперь её пишет перевод."""
    data = _input("Myvitamins Sleep Capsules 30servings", "Myvitamins", "Sleep Capsules")

    result, _ = _run(data, settings, names={"Sleep Capsules": "Капсулы для сна"})

    assert result["content"]["ru"]["generated_title"] == "Myvitamins Капсулы для сна, 30 порций"
    assert result["content"]["en"]["generated_title"] == "Myvitamins Sleep Capsules, 30 servings"
    joint = _input("Myvitamins Joint Capsules 30Capsules", "Myvitamins", "Joint Capsules")
    result, _ = _run(joint, settings, names={"Joint Capsules": "Капсулы для суставов"})
    assert result["content"]["ru"]["generated_title"] == "Myvitamins Капсулы для суставов, 30 шт."
    assert result["content"]["en"]["generated_title"] == "Myvitamins Joint Capsules, 30 pcs"


# --- сверка перевода названия ---------------------------------------------------------

@pytest.mark.parametrize("source, ru, problem", [
    ("Creapure® Micronized Creatine", "Creapure® Micronized Creatine", "не переведено"),
    ("Ashwagandha KSM66 Capsules", "Ашваганда", "KSM66"),
    ("BCAA Plus 1000mg Tablets (CEE)", "BCAA Plus 1000 мг", "CEE"),
    ("6 In 1 Mushroom Complex Capsules", "Комплекс из шести грибов", "число 6"),
    ("Essential BCAA 4:1:1 Tablets", "Незаменимые BCAA", "4:1:1"),
    ("Turmeric & Bioperine® Capsules", "Куркума и пиперин", "Bioperine"),
    ("Maca Capsules", "Мака с экстрактом Maca Extract", "Extract"),
    ("Kids Multivitamin Gummies", "Мультивитамины для детей, клубничный вкус", "вкус"),
    ("Joint Capsules", "Суставы,, капсулы", "обрывок"),
    ("Essential BCAA 4:1:1 Tablets", "Незаменимые BCAA 4:1:1 в", "обрывок"),
    ("6 In 1 Mushroom Complex Capsules", "Комплекс из 6 грибов в 1 капсулах", "«6 в 1»"),
])
def test_name_mismatch_is_found_by_code(source, ru, problem):
    assert any(problem in item for item in sn.name_problems(source, ru)), sn.name_problems(source, ru)


@pytest.mark.parametrize("source, ru", [
    ("Creapure® Micronized Creatine", "Микронизированный креатин Creapure®"),
    ("Ashwagandha KSM66 Capsules", "Ашваганда KSM-66"),
    ("BCAA Plus 1000mg Tablets (CEE)", "BCAA Plus 1000 мг (CEE)"),
    ("6 In 1 Mushroom Complex Capsules", "Комплекс грибов 6 в 1"),
    ("3-in-1 Creatine + Collagen + Electrolytes", "Креатин + коллаген + электролиты 3 в 1"),
    ("Vitamin D3 & K2 Capsules", "Витамин D3 и K2"),
    ("A-Z Multivitamin Tablets", "Мультивитамины A-Z"),
    ("Retinol (Vitamin A) Softgels", "Ретинол (витамин A)"),
    ("UTRelief Capsules", "Капсулы UTRelief"),
    ("Recovery", "Восстановление"),
    ("6 In 1 Mushroom Complex Capsules", "6 в 1 комплекс грибов, капсулы"),
])
def test_faithful_name_has_no_mismatch(source, ru):
    assert sn.name_problems(source, ru) == []


@pytest.mark.parametrize("check, ru, problems", [
    # Опущенное слово формы — не пропуск; латиница — не «русскими буквами».
    ({"added": [], "lost": ["Tablets"], "translit": ["Essential", "BCAA"]}, "BCAA 4:1:1 базовые", []),
    ({"added": [], "lost": ["Essential", "Tablets"], "translit": []}, "Витамины группы B", ["пропущено: Essential"]),
    ({"translit": ["Иммунити"], "grammar": ["с ашваганды"]}, "Манука Иммунити с ашваганды",
     ["записано русскими буквами: Иммунити", "грамматическая ошибка: с ашваганды"]),
    ({}, "Коллаген", []),
])
def test_check_remarks_without_false_findings(check, ru, problems):
    assert sn.check_problems(check, ru) == problems


@pytest.mark.django_db
@pytest.mark.parametrize("name, group, flavour, name_ru, title", [
    # Признак и вкус, уже названные товаром, не повторяются.
    ("Myvitamins Sugar-Free Multivitamin Gummies Sugar Free Strawberry 60gummies", "Sugar-Free Multivitamin Gummies",
     "Sugar Free Strawberry", "Мультивитамины без сахара", "Myvitamins Мультивитамины без сахара, клубника, 60 жевательных конфет"),
    ("Myvitamins Vimto Multivitamin Gummies Vimto 60gummies", "Vimto Multivitamin Gummies", "Vimto",
     "Мультивитамины Vimto", "Myvitamins Мультивитамины Vimto, 60 жевательных конфет"),
    # Форму назвало прилагательное — в фасовке остаётся число.
    ("Myvitamins Multivitamin Gummies Strawberry 30gummies", "Multivitamin Gummies", "Strawberry",
     "Мультивитамины жевательные", "Myvitamins Мультивитамины жевательные, клубника, 30 шт."),
])
def test_variant_and_form_are_not_repeated(name, group, flavour, name_ru, title, settings):
    data = _input(name, "Myvitamins", group, flavour)

    result, _ = _run(data, settings, names={group: name_ru}, flavours={"Vimto": "Vimto"})

    assert result["content"]["ru"]["generated_title"] == title
    assert sc.log_problems(_log(result, data)) == {}


def test_tabs_is_a_pack_of_tablets():
    pack = sc.parse_pack("Myprotein Alpha Men Tablets 120tabs")

    assert (pack.ru, pack.en) == ("120 таблеток", "120 tablets")


@pytest.mark.django_db
def test_name_with_a_mismatch_is_asked_again_with_the_remarks(settings):
    """32662: «Креатин моногидрат Creapure micronized» — «моногидрата» в названии магазина нет."""
    result, llm = _run(
        CREAPURE, settings,
        names={"Creapure® Micronized Creatine": ["Креатин моногидрат Creapure", "Микронизированный креатин Creapure"]},
        checks={"Креатин моногидрат Creapure®": {"added": ["моногидрат"], "lost": ["Micronized"], "translit": []}},
    )

    assert llm.kinds() == ["card", "name", "check", "name", "check"]
    # Во втором запросе — прошлый перевод и замечания к нему.
    assert "добавлено: моногидрат" in llm.calls[3][2] and "пропущено: Micronized" in llm.calls[3][2]
    assert result["content"]["ru"]["generated_title"] == "Myprotein Микронизированный креатин Creapure®, 245 капсул"
    assert result["content"]["en"]["generated_title"] == "Myprotein Creapure® Micronized Creatine, 245 capsules"
    assert sc.log_problems(_log(result, CREAPURE)) == {}
    assert sc._remembered(sc.PRODUCT_NAME_NAMESPACE, "Creapure® Micronized Creatine")["ru"] == (
        "Микронизированный креатин Creapure®"
    )


@pytest.mark.django_db
@pytest.mark.parametrize("names, checks", [
    # Сверка вторым запросом дважды нашла лишнее слово.
    ({"Creapure® Micronized Creatine": "Креатин моногидрат Creapure"},
     {"Креатин моногидрат Creapure®": {"added": ["моногидрат"], "lost": [], "translit": []}}),
    # Транслит «Эссншл», «Манука Хани Иммунити» — его видит только сверка.
    ({"Creapure® Micronized Creatine": "Креатин Creapure микронайзд"},
     {"Креатин Creapure® микронайзд": {"added": [], "lost": [], "translit": ["микронайзд"]}}),
    # Расхождение, которое видит код: пропал торговый знак.
    ({"Creapure® Micronized Creatine": "Микронизированный креатин"}, {}),
])
def test_name_that_fails_twice_goes_to_moderation_and_not_to_the_memory(names, checks, settings):
    result, llm = _run(CREAPURE, settings, names=names, checks=checks)
    log = _log(result, CREAPURE)

    assert llm.kinds().count("name") == 2
    assert sc.log_problems(log)["title"] == ["supplement_title_added_words"]
    assert sc._remembered(sc.PRODUCT_NAME_NAMESPACE, "Creapure® Micronized Creatine") is None
    # Модератор поправил название — причина снята.
    log.generated_title = "Myprotein Микронизированный креатин Creapure®, 245 капсул"
    assert sc.log_problems(log) == {}


@pytest.mark.django_db
def test_trademark_sign_the_shop_does_not_have_is_dropped(settings):
    data = _input("Myprotein Thermopure Capsules 90Capsules", "Myprotein", "Thermopure Capsules")

    result, _ = _run(data, settings, names={"Thermopure Capsules": "Thermopure™ в капсулах"})

    assert result["content"]["ru"]["generated_title"] == "Myprotein Thermopure в капсулах, 90 шт."


@pytest.mark.django_db
def test_name_the_model_did_not_give_leaves_the_card_without_a_title(settings):
    result, llm = _run(CREAPURE, settings, names={})

    assert llm.kinds().count("name") == 2
    assert "generated_title" not in result["content"]["ru"]


@pytest.mark.django_db
def test_seo_short_name_is_the_whole_product_name(settings):
    """32663: SEO-заголовок был «Myvitamins Креатин — купить» — название резалось по первой запятой."""
    result, _ = _run(
        THREE_IN_ONE, settings,
        names={"3-in-1 Creatine + Collagen + Electrolytes": "Креатин, коллаген и электролиты 3-в-1"},
    )

    content, supplement = result["content"], result["rule_content"]["supplement"]
    assert content["ru"]["generated_title"] == (
        "Myvitamins Креатин, коллаген и электролиты 3-в-1, ягодный микс и лайм, 237 г"
    )
    assert content["ru"]["seo_title"] == "Myvitamins Креатин, коллаген и электролиты 3-в-1 — купить"
    assert "креатин коллаген и электролиты 3-в-1" in content["ru"]["keywords"]
    # Пересборка SEO из лога даёт то же.
    rebuilt = supplement_seo_refresh._new_values(supplement, content["ru"]["generated_title"], "")
    assert rebuilt["ru"]["meta_title"] == content["ru"]["seo_title"]


@pytest.mark.django_db
@pytest.mark.parametrize("name, group, flavour, title", [
    ("Myvitamins Hair, Skin and Nails Gummies Blueberry 60 Gummies", "Hair, Skin and Nails Gummies", "Blueberry",
     "Myvitamins Комплекс для волос, кожи и ногтей, черника, 60 жевательных конфет"),
    # «&» вместо «and» и признак дважды: было «Без сахара для волос, кожи и ногтей, клубника без сахара».
    ("Myvitamins Sugar-Free Hair, Skin, & Nails Gummies Sugar Free Strawberry 60gummies",
     "Sugar-Free Hair, Skin, & Nails Gummies", "Sugar Free Strawberry",
     "Myvitamins Комплекс для волос, кожи и ногтей, без сахара, клубника, 60 жевательных конфет"),
    ("Myvitamins Hair, Skin & Nails Gummies (Vegan) Strawberry 60gummies", "Hair, Skin & Nails Gummies (Vegan)",
     "Strawberry", "Myvitamins Комплекс для волос, кожи и ногтей, веганский, клубника, 60 жевательных конфет"),
])
def test_known_line_of_a_shop_card_is_named_by_the_dictionary(name, group, flavour, title, settings):
    result, llm = _run(_input(name, "Myvitamins", group, flavour), settings)

    assert result["content"]["ru"]["generated_title"] == title
    assert llm.kinds() == ["card"]


def test_turkish_names_do_not_get_the_english_name_words():
    """«sleep» и «creatine» нужны только проверке раздела: подсказкой модели и обязательным переводом не становятся."""
    assert "SLEEP" not in sg.glossary_for("OCEAN SLEEP MELATONIN") and "sleep" not in sg.GLOSSARY
    assert sg.missing_terms("CREATINE MONOHYDRATE", "Creatine Monohydrate, порошок", "Creatine Monohydrate Powder") == []
    assert sc._translated("Sleep Well", "ru", "NUTRAXIN SLEEP WELL 60 tablet") == "Sleep Well"
    # Форма в конце «что это» у фасовки в порциях остаётся только у карточки с частями названия от магазина.
    pack = sc.parse_pack("X 30 servings")
    assert sc._without_piece_form("Креатин, таблетки", pack, "ru") == "Креатин"
    assert sc._without_piece_form("Креатин, таблетки", pack, "ru", keep_serving_form=True) == "Креатин, таблетки"


# --- в) предупреждение «may lead to» -------------------------------------------------

def test_consequence_warning_is_kept():
    """32665: в блоке «Предупреждения» осталась только строка про молоко."""
    sections = {
        "product_info": (
            "What Are Zinc and Magnesium Capsules?\n\nSuggested Use:\n"
            "Consume 1 capsules in the evening, on an empty stomach, 30 to 60 minutes before you sleep.\n"
            "Store in a cool, dry place away from direct sunlight.\n"
            "Long term intakes of this amount of vitamin B6 may lead to mild tingling and numbness."
        ),
        "ingredients": "Ingredients: Magnesium Citrate, Vitamin B6.\nProduced in a facility which also handles milk.",
    }

    parts = sm.section_parts(sections)

    assert parts["warnings"] == [
        "Long term intakes of this amount of vitamin B6 may lead to mild tingling and numbness.",
        "Produced in a facility which also handles milk.",
    ]
    assert parts["usage"] == ["Consume 1 capsules in the evening, on an empty stomach, 30 to 60 minutes before you sleep."]
    # Обещание пользы с «may» предупреждением не становится.
    claim = {"product_info": "Suggested Use:\nTake 1 capsule daily.\nMagnesium may help to support normal sleep."}
    assert not sm.section_parts(claim).get("warnings")


def test_possibility_of_the_consequence_must_survive_the_translation():
    source = "Long term intakes of this amount of vitamin B6 may lead to mild tingling and numbness."
    good_ru = "Длительный приём такого количества витамина B6 может привести к лёгкому покалыванию и онемению."
    good_en = "Long-term intake of this amount of vitamin B6 may cause mild tingling and numbness."

    assert sm.line_problems(source, good_ru, good_en, "en") == []
    assert "possibility_lost" in sm.line_problems(
        source, "Длительный приём такого количества витамина B6 вызывает покалывание и онемение.", good_en, "en"
    )


# --- г) ложные тревоги проверки раздела ---------------------------------------------

@pytest.fixture
def catalog(db):
    root, _ = Category.objects.get_or_create(slug="supplements", defaults={"name": "БАДы"})
    sports, _ = Category.objects.update_or_create(
        slug="sports-nutrition", defaults={"name": "Спортивное питание", "parent": root, "is_active": True}
    )
    # Чужие разделы с теми же словами: смесь масел «Для сна» и «Креатин» в другом дереве.
    oils = Category.objects.create(name="Эфирные масла", slug="test-essential-oils")
    sleep = Category.objects.create(name="Для сна", slug="test-sleep-blend", parent=oils)
    sleep.translations.create(locale="en", name="Sleep Blend")
    sport = Category.objects.create(name="Спорт", slug="test-sport")
    creatine = Category.objects.create(name="Креатин", slug="test-sports-creatine", parent=sport)
    creatine.translations.create(locale="en", name="Creatine")
    return {"root": root, "sports": sports}


def _reasons(category, source_name, ru_title, en_title):
    product = Product.objects.create(
        name=source_name, slug=f"shop-card-{abs(hash(source_name + ru_title))}", product_type="supplements",
        category=category,
    )
    log = AIProcessingLog.objects.create(
        product=product, processing_type="full", input_data={}, generated_title=ru_title,
        extracted_attributes={"seo_translations": {"en": {"generated_title": en_title}}},
    )
    return SemanticValidator().validate_log(log).reasons


@pytest.mark.django_db
@pytest.mark.parametrize("category, source_name, ru_title, en_title", [
    ("root", "Myvitamins Sleep Capsules 30servings", "Myvitamins Капсулы для сна, 30 порций",
     "Myvitamins Sleep Capsules, 30 servings"),
    ("sports", "Myprotein Creapure® Micronized Creatine 245Capsules",
     "Myprotein Микронизированный креатин Creapure®, 245 капсул", "Myprotein Creapure® Micronized Creatine, 245 capsules"),
])
def test_word_of_the_shop_name_is_not_a_category_conflict(catalog, category, source_name, ru_title, en_title):
    """32666 и 32662: верное название отклонял ``title_category_mismatch``."""
    assert "title_category_mismatch" not in _reasons(catalog[category], source_name, ru_title, en_title)


@pytest.mark.django_db
def test_word_the_shop_name_does_not_have_is_still_a_conflict(catalog):
    reasons = _reasons(
        catalog["root"], "Myvitamins Zinc & Magnesium Capsules 30Capsules", "Myvitamins Капсулы для сна, 30 капсул",
        "Myvitamins Zinc & Magnesium, 30 capsules",
    )

    assert "title_category_mismatch" in reasons
