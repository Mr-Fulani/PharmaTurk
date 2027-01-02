"""Правки обработки БАДов по повторному пилоту английского источника (01.01.2027, 13 карточек на проде).

Правило владельца 31.12.2026: карточка повторяет источник. Магазин отдаёт бренд, название товара и вариант
(вкус или признак) отдельными полями — код берёт их оттуда, модель переводит только название товара. Случаи
пилота: товар в бренде («Myvitamins Marine Collagen Морской коллаген…»), пропавшие «Vegan» / «Non-Vegan», два
названия у двух вкусов одного товара, добавленное моделью «моногидрат», потерянное предупреждение о витамине B6,
ложный ``title_category_mismatch`` на «для сна» и «креатин». Модель подменена.
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.ai.models import AIProcessingLog
from apps.ai.services import supplement_content as sc
from apps.ai.services import supplement_glossary as sg
from apps.ai.services import supplement_memory as sm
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


def _answer(product_ru, product_en, variant_ru="", brand="Myvitamins"):
    answer = {
        "brand": brand, "brand_ru": "",
        "product": {"ru": product_ru, "en": product_en},
        "ingredients": [], "serving": {"ru": "", "en": ""},
        "description": {"ru": ["Пищевая добавка."], "en": ["Food supplement."]},
    }
    if variant_ru:
        answer["variant"] = {"ru": variant_ru, "en": "x"}
    return answer


def _run(input_data, answer, settings, *more_answers):
    settings.ANTHROPIC_API_KEY = ""  # судья описаний не вызывается
    reply = lambda content: {  # noqa: E731
        "content": content, "tokens": {"prompt": 1, "completion": 1, "total": 2, "cached": 0}, "cost_usd": 0.001,
    }
    llm = SimpleNamespace(
        generate_content=Mock(side_effect=[reply(answer), *map(reply, more_answers)] + [reply(answer)] * 3)
    )
    result = sc.run_supplement_content(None, input_data, llm)
    result["calls"] = llm.generate_content.call_count
    return result, llm.generate_content.call_args_list[0].kwargs


# --- части названия от магазина ----------------------------------------------------

def test_shop_card_takes_the_parts_from_the_parser_fields():
    card = sc.shop_card(HYDRATE_APPLE, HYDRATE_APPLE["name"])

    assert (card.brand, card.trade, card.product, card.variant) == (
        "Myvitamins", "Hydrate", "Electrolyte Powder", "Apple & Kiwi"
    )
    # Модель видит только то, что ей переводить: без торгового названия и вкуса.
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
    result, _ = _run(
        MARINE_PINK, _answer("Морской коллаген", "Marine Collagen", "розовый грейпфрут", brand="Myvitamins Marine Collagen"),
        settings,
    )

    assert result["content"]["ru"]["generated_title"] == "Myvitamins Морской коллаген, розовый грейпфрут, 360 г"
    assert result["content"]["en"]["generated_title"] == "Myvitamins Marine Collagen, Pink Grapefruit, 360 g"
    supplement = result["rule_content"]["supplement"]
    assert supplement["brand"] == "Myvitamins" and supplement["brand_from_model"] is True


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
    result, call = _run(
        _input(name, "Myvitamins", "A-Z Multivitamin Tablets", flavour),
        _answer("Мультивитамины A-Z", "A-Z Multivitamin"), settings,
    )

    assert result["content"]["ru"]["generated_title"] == title_ru
    assert result["content"]["en"]["generated_title"] == title_en
    # Признак переводит словарь: модель о нём не спрашивают.
    assert '"variant"' not in call["user_prompt"] and "variant" not in call["system_prompt"]
    assert sc.log_problems(_log(result, _input(name, "Myvitamins", "A-Z Multivitamin Tablets", flavour))) == {}


@pytest.mark.parametrize("variant, ru", [
    ("Vegan", "для веганов"), ("Non-Vegan", "не для веганов"), ("Sugar Free", "без сахара"),
    ("Unflavoured", "без вкуса"), ("Pink Grapefruit", ""), ("", ""),
])
def test_variant_signs_are_translated_by_the_dictionary(variant, ru):
    assert sg.variant_sign(variant) == ru


@pytest.mark.django_db
def test_flavours_of_one_product_get_one_name(settings):
    """32659 и 32660: «Электролитный порошок, летние ягоды» и «Электролитный напиток со вкусом яблока и киви»."""
    first, call = _run(HYDRATE_BERRIES, _answer("Электролитный порошок", "Electrolyte Powder", "Летние ягоды"), settings)
    second, _ = _run(
        HYDRATE_APPLE, _answer("Электролитный напиток, порошок", "Electrolyte Drink Powder", "яблоко и киви"), settings
    )

    assert first["content"]["ru"]["generated_title"] == "Myvitamins Hydrate Электролитный порошок, летние ягоды, 90 г"
    assert second["content"]["ru"]["generated_title"] == "Myvitamins Hydrate Электролитный порошок, яблоко и киви, 90 г"
    assert second["content"]["en"]["generated_title"] == "Myvitamins Hydrate Electrolyte Powder, Apple & Kiwi, 90 g"
    # Вкус переводит модель — её спрашивают отдельным полем, название ей дано без вкуса и торгового названия.
    assert '"variant": "Summer Berries"' in call["user_prompt"] and '"variant"' in call["system_prompt"]
    assert '"source_name": "Myvitamins Electrolyte Powder 90G"' in call["user_prompt"]
    # Название из памяти взято — слова модели второй карточки («напиток») причиной не считаются.
    assert "title_problems" not in second["rule_content"]["supplement"]


@pytest.mark.django_db
def test_known_flavour_is_not_asked_again(settings):
    _run(HYDRATE_BERRIES, _answer("Электролитный порошок", "Electrolyte Powder", "летние ягоды"), settings)

    again, call = _run(HYDRATE_BERRIES, _answer("Электролитный порошок", "Electrolyte Powder"), settings)

    assert '"variant"' not in call["user_prompt"]
    assert again["content"]["ru"]["generated_title"] == "Myvitamins Hydrate Электролитный порошок, летние ягоды, 90 г"


def _log(result, input_data):
    """Лог обработки с этим результатом — то, что читает ``log_problems``."""
    content = result["content"]
    return SimpleNamespace(
        raw_llm_response={"rule_content": result["rule_content"]}, input_data=input_data,
        generated_title=content["ru"].get("generated_title", ""),
        generated_description=content["ru"].get("generated_description", ""),
        extracted_attributes={"seo_translations": {"en": content["en"]}},
    )


@pytest.mark.django_db
def test_word_added_by_the_model_sends_the_title_to_moderation(settings):
    """32662: «Креатин моногидрат Creapure micronized» — у магазина «моногидрата» в названии нет."""
    result, _ = _run(
        CREAPURE,
        _answer("Креатин моногидрат Creapure micronized", "Creatine Monohydrate Creapure Micronized", brand="Myprotein"),
        settings,
    )
    log = _log(result, CREAPURE)

    assert sc.log_problems(log)["title"] == ["supplement_title_added_words"]
    # В память такое название не идёт: следующая фасовка спросит модель заново.
    assert sc._remembered(sc.PRODUCT_NAME_NAMESPACE, "Creapure® Micronized Creatine") is None
    # Модератор поправил название — причина снята.
    log.generated_title = "Myprotein Микронизированный креатин Creapure®, 245 капсул"
    assert sc.log_problems(log) == {}


@pytest.mark.django_db
def test_faithful_name_passes_and_keeps_the_trademark_sign(settings):
    result, _ = _run(
        CREAPURE, _answer("Микронизированный креатин Creapure", "Micronized Creatine Creapure", brand="Myprotein"),
        settings,
    )

    assert result["content"]["ru"]["generated_title"] == "Myprotein Микронизированный креатин Creapure®, 245 капсул"
    # По-английски — слова магазина.
    assert result["content"]["en"]["generated_title"] == "Myprotein Creapure® Micronized Creatine, 245 capsules"
    assert sc.log_problems(_log(result, CREAPURE)) == {}


@pytest.mark.django_db
@pytest.mark.parametrize("bad_ru, bad_en", [
    ("Creapure® Micronized Creatine", "Creapure® Micronized Creatine"),  # не переведено
    ("Креатин моногидрат Creapure", "Creatine Monohydrate Creapure"),  # лишнее слово
])
def test_name_that_fails_the_checks_is_asked_again_once(bad_ru, bad_en, settings):
    """Пробный прогон 02.01.2027: на то же название модель со второго раза отвечала верно."""
    result, _ = _run(
        CREAPURE, _answer(bad_ru, bad_en, brand="Myprotein"), settings,
        _answer("Микронизированный креатин Creapure®", "Micronized Creatine Creapure®", brand="Myprotein"),
    )

    assert result["calls"] == 2 and result["cost_usd"] == 0.002
    assert result["content"]["ru"]["generated_title"] == "Myprotein Микронизированный креатин Creapure®, 245 капсул"
    assert sc.log_problems(_log(result, CREAPURE)) == {}


@pytest.mark.django_db
def test_adjective_left_without_its_form_word_is_not_a_name(settings):
    """«A-Z мультивитаминные таблетки»: форму снимает фасовка, а «A-Z мультивитаминные» — не название."""
    tablets = _input(
        "Myvitamins A-Z Multivitamin Tablets Non-Vegan 90Tablets", "Myvitamins", "A-Z Multivitamin Tablets", "Non-Vegan"
    )

    result, _ = _run(tablets, _answer("A-Z мультивитаминные таблетки", "A-Z Multivitamin Tablets"), settings)

    assert result["calls"] == 2
    assert "generated_title" not in result["content"]["ru"]
    assert sc._remembered(sc.PRODUCT_NAME_NAMESPACE, "A-Z Multivitamin Tablets") is None


@pytest.mark.django_db
def test_form_stays_in_both_titles_when_the_pack_is_counted_in_servings(settings):
    sleep = _input("Myvitamins Sleep Capsules 30servings", "Myvitamins", "Sleep Capsules")

    result, _ = _run(sleep, _answer("Сон, капсулы", "Sleep Capsules"), settings)

    assert result["calls"] == 1
    assert result["content"]["ru"]["generated_title"] == "Myvitamins Сон, капсулы, 30 порций"
    assert result["content"]["en"]["generated_title"] == "Myvitamins Sleep Capsules, 30 servings"


@pytest.mark.django_db
@pytest.mark.parametrize("product_ru, product_en", [
    ("Креатин моногидрат Creapure", ""),  # без английского ответа сверить не с чем
])
def test_name_without_the_english_answer_is_not_trusted(product_ru, product_en, settings):
    result, _ = _run(CREAPURE, _answer(product_ru, product_en, brand="Myprotein"), settings)

    assert sc.log_problems(_log(result, CREAPURE))["title"] == ["supplement_title_added_words"]
    assert sc._remembered(sc.PRODUCT_NAME_NAMESPACE, "Creapure® Micronized Creatine") is None


@pytest.mark.django_db
def test_flavour_inside_the_product_name_is_not_remembered(settings):
    """Иначе «…порошок со вкусом летних ягод» из памяти получили бы и яблоко с киви."""
    result, _ = _run(
        HYDRATE_BERRIES, _answer("Электролитный порошок со вкусом летних ягод", "Electrolyte Powder", "летние ягоды"),
        settings,
    )

    assert sc.log_problems(_log(result, HYDRATE_BERRIES))["title"] == ["supplement_title_added_words"]
    assert sc._remembered(sc.PRODUCT_NAME_NAMESPACE, "Electrolyte Powder") is None


@pytest.mark.django_db
def test_noun_ending_like_an_adjective_is_a_name(settings):
    recovery = _input("Myvitamins Recovery Vanilla 500G", "Myvitamins", "Recovery", "Vanilla")

    result, _ = _run(recovery, _answer("Восстановление", "Recovery", "ваниль"), settings)

    assert result["calls"] == 1
    assert result["content"]["ru"]["generated_title"] == "Myvitamins Восстановление, ваниль, 500 г"


def test_turkish_names_do_not_get_the_english_name_words():
    """«sleep» и «creatine» нужны только проверке раздела: подсказкой модели и обязательным переводом не становятся."""
    assert "SLEEP" not in sg.glossary_for("OCEAN SLEEP MELATONIN") and "sleep" not in sg.GLOSSARY
    assert sg.missing_terms("CREATINE MONOHYDRATE", "Creatine Monohydrate, порошок", "Creatine Monohydrate Powder") == []
    assert sc._translated("Sleep Well", "ru", "NUTRAXIN SLEEP WELL 60 tablet") == "Sleep Well"
    # Форма в конце «что это» у фасовки в порциях остаётся только у карточки с частями названия от магазина.
    pack = sc.parse_pack("X 30 servings")
    assert sc._without_piece_form("Креатин, таблетки", pack, "ru") == "Креатин"
    assert sc._without_piece_form("Креатин, таблетки", pack, "ru", keep_serving_form=True) == "Креатин, таблетки"


@pytest.mark.parametrize("model_en, source, added", [
    ("Soft Gels Omega 3 1000 mg", "Omega-3 Softgels 1000mg", []),
    ("Pre Workout", "Pre-Workout", []),
    ("Creatine Monohydrate Creapure Micronized", "Creapure® Micronized Creatine", ["monohydrate"]),
    ("Micronised Creatine Creapure", "Creapure® Micronized Creatine", []),
    ("A-Z Multivitamins", "A-Z Multivitamin Tablets", []),
    ("3-in-1 Creatine, Collagen and Electrolytes", "3-in-1 Creatine + Collagen + Electrolytes", []),
    ("Zinc and Magnesium", "Zinc & Magnesium Capsules", []),
    ("Sleep Support Capsules", "Sleep Capsules", ["support"]),
])
def test_added_name_words(model_en, source, added):
    assert sc.added_name_words(model_en, source) == added


@pytest.mark.django_db
@pytest.mark.parametrize("variant_ru", ["", "Mixed Berry Lime", "ягоды и лайм 5"])
def test_untranslated_flavour_sends_the_title_to_moderation(variant_ru, settings):
    result, _ = _run(
        THREE_IN_ONE,
        _answer("Креатин, коллаген и электролиты 3-в-1", "3-in-1 Creatine, Collagen and Electrolytes", variant_ru),
        settings,
    )

    assert result["content"]["ru"]["generated_title"] == "Myvitamins Креатин, коллаген и электролиты 3-в-1, 237 г"
    assert sc.log_problems(_log(result, THREE_IN_ONE))["title"] == ["supplement_variant_lost"]


@pytest.mark.django_db
def test_seo_short_name_is_the_whole_product_name(settings):
    """32663: SEO-заголовок был «Myvitamins Креатин — купить» — название резалось по первой запятой."""
    result, _ = _run(
        THREE_IN_ONE,
        _answer("Креатин, коллаген и электролиты 3-в-1", "3-in-1 Creatine, Collagen and Electrolytes", "ягоды и лайм"),
        settings,
    )

    content, supplement = result["content"], result["rule_content"]["supplement"]
    assert content["ru"]["generated_title"] == "Myvitamins Креатин, коллаген и электролиты 3-в-1, ягоды и лайм, 237 г"
    assert content["ru"]["seo_title"] == "Myvitamins Креатин, коллаген и электролиты 3-в-1 — купить"
    assert "креатин коллаген и электролиты 3-в-1" in content["ru"]["keywords"]
    # Пересборка SEO из лога даёт то же.
    rebuilt = supplement_seo_refresh._new_values(supplement, content["ru"]["generated_title"], "")
    assert rebuilt["ru"]["meta_title"] == content["ru"]["seo_title"]


@pytest.mark.django_db
def test_known_line_of_a_shop_card_is_still_named_by_the_dictionary(settings):
    gummies = _input(
        "Myvitamins Hair, Skin and Nails Gummies Blueberry 60 Gummies", "Myvitamins", "Hair, Skin and Nails Gummies",
        "Blueberry",
    )

    result, _ = _run(gummies, _answer("Волосы, кожа и ногти", "Hair, Skin and Nails"), settings)

    assert result["content"]["ru"]["generated_title"] == (
        "Myvitamins Комплекс для волос, кожи и ногтей, черника, 60 жевательных конфет"
    )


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
