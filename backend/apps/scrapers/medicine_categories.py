"""Medicine import safeguards and opt-in refinement; no saves or source requests."""

import re
from urllib.parse import urlparse

from django.conf import settings

from apps.catalog.essential_oils import essential_oil_category, essential_oil_category_slug
from apps.catalog.medicine_taxonomy import propose_medicine_category
from apps.catalog.models import Category, MedicineProduct
from apps.catalog.supplement_taxonomy import supplement_category_slug, supplement_substance_slug
from apps.scrapers.ilacfiyati_duplicates import is_real_barcode
from apps.scrapers.ilacfiyati_twins import _fold, _spelling


class MedicineCategoryConflict(Exception):
    """An ambiguous medicine import requires review instead of partial writes."""

    # Упаковка та же — цену и наличие обновить можно, остальное нет: настоящий штрихкод
    # источника совпал со штрихкодом карточки (расходится ATC, вещество или external_id)
    # либо это та же страница источника, но товар у нас уже не лекарство.
    price_refresh_allowed = False


def _mapping(value):
    return value if isinstance(value, dict) else {}


def merge_medicine_attributes(previous, fresh):
    """Omitted/empty sections never erase previously parsed useful content."""
    merged = dict(_mapping(previous))
    for key, value in _mapping(fresh).items():
        if value is None or value == "" or value == [] or value == {}:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        merged[key] = (
            merge_medicine_attributes(merged.get(key), value)
            if isinstance(value, dict) else value
        )
    return merged


def _ingredient_word(word):
    word = _spelling(word.replace("x", "ks"))
    return "asid" if word in ("asit", "asidi") else word  # кислота: asit / asidi / acid


# Соль, гидрат и служебные слова вещества не меняют: «Amoksisilin trihidrat» = «amoksisilin».
# Эфиры (propiyonat, furoat, valerat…) сюда не входят — это разные препараты.
_INGREDIENT_SALTS = frozenset(_ingredient_word(_fold(word)) for word in """
    hcl hidroklorur hidroklorid hydrochloride dihidroklorur dihydrochloride hidrobromur hydrobromide
    klorur chloride bromur bromide sodyum sodium disodyum disodium potasyum potassium dipotasyum
    kalsiyum calcium magnezyum magnesium sulfat sulfate sulphate fosfat phosphate asetat acetate
    maleat maleate fumarat fumarate hemifumarat tartarat tartrat tartrate bitartarat sitrat citrate
    suksinat succinate besilat besylate mesilat mesylate tosilat nitrat nitrate laktat lactate
    glukonat gluconate karbonat carbonate
    hidrat hydrate monohidrat monohydrate dihidrat dihydrate trihidrat trihydrate tetrahidrat
    pentahidrat hemihidrat hemihydrate seskihidrat anhidr anhidrus anhydrous susuz
    baz base mikronize micronized olarak as
""".split())
_INGREDIENT_SPLIT_RE = re.compile(r"[+/;|&]|,(?!\d)|\b(?:ve|and|ile|with)\b")


def ingredient_key(value):
    """Состав без различий написания: набор веществ, у каждого — набор слов.

    Не различаются регистр, турецкие буквы, порядок («A + B» = «B / A», «A ve B»),
    турецкая и латинская запись («Amoksisilin» = «Amoxicillin»), соль и гидрат.
    Вещество из одних «солевых» слов («Sodyum klorür») сравнивается целиком.
    Пусто — состав неизвестен.
    """
    components = set()
    for part in _INGREDIENT_SPLIT_RE.split(_fold(value)):
        words = frozenset(_ingredient_word(word) for word in re.findall(r"[a-z0-9]+", part))
        words = (words - _INGREDIENT_SALTS) or words
        if words:
            components.add(words)
    return frozenset(components)


def same_substances(first, second):
    """Те же вещества, в том числе с другим делением на части: «Sennozid A + Sennozid B» и
    «Sennozid A+B», «Metoklopramid Hidroklorür» и «Metoklopramid + Hidroklorur»."""
    def words(value):
        return frozenset(_ingredient_word(word) for word in re.findall(r"[a-z0-9]+", _fold(value)))

    return ingredient_key(first) == ingredient_key(second) or words(first) == words(second)


def _normalized(value, field):
    value = str(value or "").strip()
    if field == "atc_code":
        return tuple(sorted(set(re.split(r"\s*[/,;|+]\s*", value.upper())))) if value else ()
    if field == "active_ingredient":
        return ingredient_key(value)
    return value


def _validate_identity(scraped, existing, medicine):
    """All populated copies must agree before any price/content/category write.

    Missing fields are not conflicts or deletion instructions. Do not reconcile
    a source/domain/JSON mismatch by picking one of the existing representations.
    """
    attrs = _mapping(scraped.attributes)
    stored = [_mapping(_mapping(existing.external_data).get("attributes"))]
    if medicine is not None:
        stored.append(_mapping(_mapping(medicine.external_data).get("attributes")))
    fields = ("barcode", "atc_code", "active_ingredient")
    if any(
        _mapping(getattr(item, "external_data", None)).get("is_stub") is True
        for item in (existing, medicine) if item is not None
    ):
        # Заглушка аналога наследует МНН и ATC родительского препарата
        # («amoksisilin» против «Amoksisilin trihidrat» в карточке аналога):
        # сверяем только собственный штрихкод аналога.
        fields = ("barcode",)
    same_package = False
    for field in fields:
        fresh = [attrs.get(field)]
        values = [data.get(field) for data in stored]
        if medicine is not None:
            values.append(getattr(medicine, field))
        if field == "barcode":
            fresh.append(scraped.barcode)
        fresh = {_normalized(value, field) for value in fresh if str(value or "").strip()}
        known = {_normalized(value, field) for value in values if str(value or "").strip()}
        # «-» вместо вещества — значения нет, а не расхождение.
        fresh.discard(frozenset())
        known.discard(frozenset())
        if len(fresh | known) > 1:
            conflict = MedicineCategoryConflict(f"{field}_conflict")
            conflict.price_refresh_allowed = same_package
            raise conflict
        if field == "barcode":
            # Служебный номер «1111111…» источник ставит разным упаковкам.
            same_package = bool(fresh) and fresh == known and is_real_barcode(next(iter(fresh)))


def _source_page(url):
    return [part for part in urlparse(str(url or "")).path.casefold().split("/") if part][:2]


def _same_real_barcode(scraped, existing, medicine):
    """Настоящий штрихкод источника — единственный и тот же, что записан у карточки."""
    stored = [_mapping(_mapping(existing.external_data).get("attributes")).get("barcode")]
    if medicine is not None:
        stored += [
            _mapping(_mapping(medicine.external_data).get("attributes")).get("barcode"),
            medicine.barcode,
        ]
    fresh = {str(value).strip() for value in (_mapping(scraped.attributes).get("barcode"), scraped.barcode)
             if str(value or "").strip()}
    known = {str(value).strip() for value in stored if str(value or "").strip()}
    return len(fresh) == 1 and fresh == known and is_real_barcode(next(iter(fresh)))


def validate_existing_medicine(scraped, existing, *, is_variant_update=False):
    if is_variant_update or existing.product_type != "medicines":
        conflict = MedicineCategoryConflict("variant_or_product_type_conflict")
        if is_variant_update:
            # Найден по адресу страницы, external_id другой (старая запись, страница-дубль):
            # цена и наличие — только если штрихкод подтверждает ту же упаковку.
            conflict.price_refresh_allowed = _same_real_barcode(
                scraped, existing, MedicineProduct.objects.filter(base_product_id=existing.pk).first(),
            )
        else:
            # Та же страница источника, но товар у нас не лекарство (БАД, косметика, масло
            # после смены типа): лекарственные поля не пишем, цена и наличие — её же.
            page = _source_page(scraped.url)
            conflict.price_refresh_allowed = len(page) == 2 and page == _source_page(existing.external_url)
        raise conflict
    attrs = _mapping(scraped.attributes)
    if attrs.get("is_stub") is True:
        raise MedicineCategoryConflict("incomplete_source_card")
    medicine = (
        MedicineProduct.objects.filter(base_product_id=existing.pk)
        .select_related("category").first()
    )
    data = [attrs, _mapping(existing.external_data)]
    if medicine is not None:
        data.append(_mapping(medicine.external_data))
    data += [_mapping(value.get("attributes")) for value in data]
    if any(value.get(key) for value in data
           for key in ("source_variant_id", "source_variant_slug")):
        raise MedicineCategoryConflict("variant_requires_review")
    _validate_identity(scraped, existing, medicine)
    return medicine


def validate_new_medicine(scraped):
    attrs = _mapping(scraped.attributes)
    if scraped.barcode and attrs.get("barcode"):
        if str(scraped.barcode).strip() != str(attrs["barcode"]).strip():
            raise MedicineCategoryConflict("barcode_conflict")


# Источники, где каждый товар — БАД (у IlacFiyati БАД узнаётся по адресу карточки).
SUPPLEMENT_SOURCES = frozenset({"myvitamins"})


def prepare_medicine_category_mapping(session, scraped):
    """A task root outranks config defaults, but is not a forced leaf override.

    True — категория IlacFiyati определена здесь (лекарство под корнем или БАД
    по прямой ссылке), остальное сопоставление категорий не нужно. Так же раскладывается
    БАД источника из ``SUPPLEMENT_SOURCES`` (Myvitamins): раздел и вещество — по названию.
    """
    scraped.__dict__.pop("_medicine_category_root", None)
    scraped.__dict__.pop("_medicine_import_skip_reason", None)
    scraped.__dict__.pop("_medicine_price_only_reason", None)
    scraped.__dict__.pop("_medicine_media_deferred", None)
    source = str(scraped.source or "").strip().lower()
    supplement_only = source in SUPPLEMENT_SOURCES
    if source != "ilacfiyati" and not supplement_only:
        return False
    category = session.target_category or session.scraper_config.default_category
    if (supplement_only or _is_supplement_url(scraped.url)) and (
        not category or (category.slug in ("medicines", "supplements") and category.parent_id is None)
    ):
        # БАД по прямой ссылке без своей категории в задаче: корень «Медицина»
        # из конфигурации делал его лекарством — существующий БАД пропускался
        # (конфликт типа), новый создавался лекарством. Категорию уже
        # сохранённого БАДа не трогаем — и задача с корнем «БАДы» не возвращает
        # в корень разложенные по подкатегориям: новый БАД получает раздел
        # и вещество по названию (supplement_taxonomy), иначе раздел или корень.
        supplements = Category.objects.filter(
            slug="supplements", parent__isnull=True, is_active=True,
        ).first()
        if supplements is not None:
            scraped.__dict__.pop("_category_override", None)
            # Эфирные масла и гидролаты (PHYTOIL) источник кладёт в БАДы — у нас
            # это раздел «Эфирные масла» (catalog.essential_oils).
            oils = None if supplement_only else essential_oil_category(essential_oil_category_slug(scraped.name))
            if oils is not None:
                scraped.category = oils.slug
                return True
            slug = supplement_category_slug(scraped.name, scraped.brand)
            subcategory = slug and Category.objects.filter(
                slug=slug, parent=supplements, is_active=True,
            ).first()
            substance = subcategory and supplement_substance_slug(slug, scraped.name, brand=scraped.brand)
            leaf = substance and Category.objects.filter(
                slug=substance, parent=subcategory, is_active=True,
            ).first()
            scraped.category = (leaf or subcategory or supplements).slug
            return True
    if supplement_only:
        # Подкатегория выбрана в задаче — её ставит общее сопоставление категорий.
        return False
    if not category or category.slug != "medicines" or category.parent_id is not None:
        return False
    scraped.__dict__.pop("_category_override", None)
    scraped._medicine_category_root = category
    scraped.category = category.slug
    return True


def _is_supplement_url(url):
    parts = urlparse(str(url or "")).path.strip("/").split("/")
    return len(parts) >= 2 and parts[0] == "takviye-edici-gida"


def resolve_medicine_category(scraped, *, existing=None, is_variant_update=False):
    """Return an existing FK or a conservative ATC proposal without mutations.

    Specific task selections bypass this policy entirely. Config subcategories
    retain their previous fallback-only behavior. Never use a variant's ATC to
    classify the base card, and never create missing taxonomy nodes here.
    """
    root = scraped._medicine_category_root
    current = existing.category if existing is not None else None
    medicine = (
        validate_existing_medicine(scraped, existing, is_variant_update=is_variant_update)
        if existing is not None else None
    )
    domain_category = medicine.category if medicine is not None else None
    current_specific = current is not None and current.pk != root.pk
    domain_specific = domain_category is not None and domain_category.pk != root.pk
    if current_specific and domain_specific and current.pk != domain_category.pk:
        raise MedicineCategoryConflict("Product and MedicineProduct categories disagree")
    if current_specific:
        return current
    if domain_specific:
        # Keep an existing domain assignment when an old shadow still has root/null.
        return domain_category

    attrs = scraped.attributes if isinstance(scraped.attributes, dict) else {}
    previous = existing.external_data if existing is not None else {}
    previous = previous if isinstance(previous, dict) else {}
    old_attrs = previous.get("attributes") or {}
    old_attrs = old_attrs if isinstance(old_attrs, dict) else {}
    domain_data = medicine.external_data if medicine is not None else {}
    domain_data = domain_data if isinstance(domain_data, dict) else {}
    domain_attrs = domain_data.get("attributes") or {}
    domain_attrs = domain_attrs if isinstance(domain_attrs, dict) else {}
    # Unknown existing cards stay exactly where they were, including NULL.
    # Assigning the root as a fallback could silently change their markup.
    fallback = current if existing is not None else root
    if not getattr(settings, "MEDICINE_CATEGORY_AUTOMATION_ENABLED", False):
        return fallback
    if not Category.objects.filter(pk=root.pk, is_active=True, parent__isnull=True).exists():
        return fallback
    if any(value is True for value in (
        attrs.get("is_stub"), previous.get("is_stub"), old_attrs.get("is_stub"),
        domain_data.get("is_stub"), domain_attrs.get("is_stub"),
    )):
        return fallback
    if any(data.get(key) for data in (attrs, previous, old_attrs, domain_data, domain_attrs)
           for key in ("source_variant_id", "source_variant_slug")):
        return current

    source_barcode = attrs.get("barcode") or scraped.barcode
    if scraped.barcode and attrs.get("barcode"):
        if str(scraped.barcode).strip() != str(attrs["barcode"]).strip():
            return fallback
    # Never refine from old stored ATC alone when the fresh page is incomplete.
    if not str(attrs.get("atc_code") or "").strip() or not str(source_barcode or "").strip():
        return fallback
    proposal = propose_medicine_category(
        atc_code=(medicine.atc_code if medicine is not None else "") or old_attrs.get("atc_code"),
        source_atc_code=attrs.get("atc_code"),
        barcode=(medicine.barcode if medicine is not None else "") or old_attrs.get("barcode"),
        source_barcode=source_barcode,
    )
    if proposal.status != "proposed":
        return fallback
    return (
        Category.objects.filter(
            slug=proposal.category_slug, parent=root, is_active=True,
        ).first()
        or fallback
    )
