"""Сервисы для интеграции парсеров с каталогом товаров."""

import logging
import re
import hashlib
import threading
from contextlib import contextmanager
from urllib.parse import urlparse
from celery.exceptions import SoftTimeLimitExceeded
from decimal import Decimal, InvalidOperation
from typing import Dict, List, Optional, Any, Tuple
from django.utils import timezone
from django.db import transaction
from django.db.models import Q
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.conf import settings

# Флаг потока — True во время активного парсинга.
# Используется ai/signals.py чтобы не запускать AI во время сохранения спарсенных товаров.
_scraping_thread_local = threading.local()


def is_scraping_in_progress() -> bool:
    """Возвращает True, если текущий поток находится в процессе парсинга."""
    return getattr(_scraping_thread_local, "in_progress", False)


@contextmanager
def scraping_in_progress_context():
    """Контекстный менеджер: устанавливает флаг парсинга на время блока."""
    _scraping_thread_local.in_progress = True
    try:
        yield
    finally:
        _scraping_thread_local.in_progress = False


from .models import (
    InstagramScraperTask,
    ProductDuplicateCandidate,
    ScraperConfig,
    ScrapingSession,
    ScrapedProductLog,
    SiteScraperTask,
)
from .parsers.registry import get_parser
from .parsers.lcw import LcwParser
from .parsers.zara import ZaraParser
from .parsers.flo import FloParser
from .base.catalog_state import CatalogTraversalState
from .base.listing_snapshot import ListingGuard, record_listing_snapshot
from .base.offers import OfferGone, OfferNotFound
from .listing_changes import mark_products_gone
from . import ilacfiyati_duplicates, ilacfiyati_twins
from .store_twins import hide_store_twin, is_pricier
from .base.scraper import (
    CategoryPageNotFoundError,
    ScrapedProduct,
    ScraperAccessBlockedError,
    _json_safe_scraped_value,
)
from apps.catalog.services import CatalogNormalizer, build_image_alt_text
from apps.http_errors import SourceRateLimitedError
from .auto_parts import enqueue_auto_part_card, sync_auto_part_data
from apps.catalog.utils.tr_vocab import (
    match_turkish_product_term,
    normalize_ascii_text as normalize_tr_ascii_text,
    translate_turkish_color,
    translate_turkish_product_term,
)
from apps.catalog.models import (
    Category,
    Product,
    BookProduct,
    JewelryProduct,
    MedicineAnalog,
    MedicineProduct,
    Author,
    ProductAuthor,
)
from apps.catalog.constants import get_or_create_root_category
from apps.catalog.domain_sync import MOVED_FROM_SUPPLEMENTS_KEY
from apps.catalog.scraper_category_mapping import (
    _resolve_product_type,
    resolve_category_and_product_type,
    route_categories,
)
from apps.catalog.ikea_category_mapping import resolve_ikea_category
from apps.catalog.utils.parser_media_handler import (
    download_and_optimize_parsed_media,
    parsed_media_fingerprint,
    source_url_fingerprint,
)
from apps.catalog.utils.manufacturer_brands import OTHER_BRAND_SLUG, ensure_brand_category
from apps.catalog.utils.parsed_originals import collect_parsed_originals
from apps.catalog.utils.default_variant import default_fashion_variant
from apps.catalog.utils.old_price import source_old_price
from apps.catalog.services.cross_source_duplicates import (
    SOURCES as DUPLICATE_SOURCES,
    forget_hidden_variants,
    hidden_variant_ids,
    normalize_gtin,
    resolve_for_products as resolve_duplicates_for_products,
)
import datetime


# Типы товаров, для которых при парсинге обнуляется бренд (например книги)
BRAND_CLEAR_PRODUCT_TYPES = {"books"}
DEFAULT_ASSUMED_STOCK_QUANTITY = 1000
SCRAPER_TASK_SEEN_TTL = 7 * 24 * 60 * 60
# Парсер сам выбирает раздел товара (``attributes["<source>_category_slugs"]``).
SELF_ROUTED_SOURCES = frozenset({"superstep", "intersport", "seniorah", "spx", "aloparca"})
# Название источника хранится в ``external_data["source_name"]``: AI пишет в ``name`` перевод,
# а шаблон названия лекарства и фасовка БАДа разбираются по оригиналу.
SOURCE_NAME_SOURCES = frozenset({"ilacfiyati", "myvitamins"})
# Магазины с общими кодами товаров (артикул и цвет производителя): «intersport-J1008254.855»,
# «superstep-J1008254.855» и «spx-J1008254.855» — один и тот же мяч. На сайте остаётся более
# дорогой (решение владельца 13.11.2026, ``store_twins``): новый не создаётся, если у соседа
# такой же не дешевле, а более дорогой новый скрывает соседа. Касается товаров без вариантов
# цвета (спорттовары, посуда): у обуви и одежды код карточки — модель, их сводит поиск дублей
# (docs/CROSS_SOURCE_DUPLICATES.md).
SIBLING_STORE_SOURCES = {
    "intersport": ("superstep", "spx"),
    "superstep": ("intersport", "spx"),
    "spx": ("intersport", "superstep"),
}


def _price_refresh_disabled_source_keys() -> set[str]:
    return {
        str(value or "").strip().casefold()
        for value in (
            getattr(settings, "SCRAPER_PRICE_REFRESH_DISABLED_SOURCES", ["instagram"])
            or []
        )
        if str(value or "").strip()
    }


def _scraper_task_product_cache_key(
    site_task_id: int, identity: str, run_token: Optional[str] = None,
) -> str:
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    if run_token:
        return f"scraper:site-run:v2:{site_task_id}:{run_token}:product:{digest}"
    # Existing paused runs can finish in their original namespace. New starts
    # receive a token in the admin; legacy keys expire without a cache flush.
    return f"scraper:site-task:{site_task_id}:product:{digest}"


def _instagram_task_product_cache_key(run_token: str, identity: str) -> str:
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return f"scraper:instagram-run:{run_token}:product:{digest}"


def _catalog_scope(site_task_id, site_run_token, start_url: str) -> Optional[str]:
    """Пространство состояния обхода категории (CatalogTraversalState).

    Живёт в пределах прохода: resume продолжает его, новый запуск (новый
    run_token) — с нуля. У каждой категории своё: в режиме «Весь сайт»
    категории пересекаются, и общий набор «уже видели» останавливал бы
    категорию после трёх страниц товаров соседней (её остальные товары
    терялись). Повтор товара из соседней категории просто обновляет его.
    """
    if not site_task_id:
        return None
    listing = hashlib.sha256(str(start_url or "").encode()).hexdigest()[:16]
    return f"{site_task_id}:{site_run_token or 'legacy'}:{listing}"


def _scraped_product_identity(product: ScrapedProduct) -> str:
    """Stable identity used to prevent the same catalog card crossing chunks twice."""
    source = str(getattr(product, "source", "") or "").strip().casefold()
    external_id = str(getattr(product, "external_id", "") or "").strip().casefold()
    url = str(getattr(product, "url", "") or "").split("?", 1)[0].rstrip("/").casefold()
    return f"{source}:{external_id or url}" if external_id or url else ""


class ScraperTaskCancelled(Exception):
    """Задача парсинга была отменена пользователем."""


class ScraperTaskPaused(Exception):
    """Задача парсинга поставлена на паузу пользователем (можно продолжить)."""


class ScraperTaskSuperseded(Exception):
    """Запуск заменён новым Celery task и больше не имеет права писать данные."""


# Реестр: product_type → метод получения/создания доменного объекта
_DOMAIN_GETTER_NAMES = {
    "books": "_get_book_product",
    "jewelry": "_get_jewelry_product",
    "medicines": "_get_medicine_product",
    "furniture": "_get_furniture_product",
    "accessories": "_get_accessory_product",
    "perfumery": "_get_perfumery_product",
    "clothing": "_get_clothing_product",
    "shoes": "_get_shoe_product",
    "headwear": "_get_headwear_product",
    "underwear": "_get_underwear_product",
    "islamic_clothing": "_get_islamic_clothing_product",
}

# Реестр: product_type → метод обновления атрибутов доменной модели из attrs
_ATTRIBUTE_UPDATE_HANDLER_NAMES = {
    "books": "_update_book_attributes",
    "jewelry": "_update_jewelry_attributes",
    "medicines": "_update_medicine_attributes",
    "furniture": "_update_furniture_attributes",
    "accessories": "_update_accessory_attributes",
    "perfumery": "_update_perfumery_attributes",
    "clothing": "_update_clothing_attributes",
    "shoes": "_update_shoe_attributes",
    "headwear": "_update_headwear_attributes",
    "underwear": "_update_underwear_attributes",
    "islamic_clothing": "_update_islamic_clothing_attributes",
}


def _category_changes_domain(product: Product, category: Category) -> bool:
    """Категория задачи другого типа у существующего товара — смена типа, а не категории.

    Тип от категории задачи не меняется (кроме лекарств, signals.auto_set_product_type_from_category):
    перенесённое в «Эфирные масла» масло задача с разделом БАДов вернула бы в БАДы
    с типом incense. Смена типа — отдельным шагом (move_essential_oils_from_supplements).
    Лекарство, перенесённое из БАДов владельцем (move_supplements_to_medicines), — не исключение:
    подраздел БАДов в задаче вернул бы ему категорию БАДов, а сигнал — и тип.
    """
    current = str(product.product_type or "").replace("-", "_")
    target = _resolve_product_type(category)
    # Категория без типа даёт slug корня («existing-category-root») — это не другой тип.
    known = dict(Product.PRODUCT_TYPE_CHOICES)
    if current == "medicines" and not (
        isinstance(product.external_data, dict) and product.external_data.get(MOVED_FROM_SUPPLEMENTS_KEY)
    ):
        return False
    return bool(current and target in known and target != current)


def _make_unique_brand_slug(name: str) -> str:
    """Генерирует уникальный slug для бренда по его имени."""
    from django.utils.text import slugify as _slugify

    base_slug = ""
    try:
        from transliterate import slugify as _trans_slugify
        base_slug = _trans_slugify(name, language_code='ru') or ""
    except Exception:
        pass

    if not base_slug or len(base_slug) < 2:
        base_slug = _slugify(name, allow_unicode=False) or _slugify(name, allow_unicode=True) or ""

    if not base_slug or len(base_slug) < 2:
        base_slug = "brand"

    from apps.catalog.models import Brand
    slug = base_slug
    counter = 1
    while Brand.objects.filter(slug=slug).exists():
        slug = f"{base_slug}-{counter}"
        counter += 1
    return slug


# Служебные значения вместо бренда на страницах магазинов: бренд из них не создаётся.
_PLACEHOLDER_BRAND_NAMES = frozenset({
    "другое", "other", "others", "diğer", "diger", "marka", "markasız", "markasiz",
    "brand", "no brand", "nobrand", "unbranded", "generic", "unknown", "bilinmiyor",
    "yok", "none", "null", "undefined", "n/a", "na", "-",
})


def clean_scraped_brand_name(raw) -> str:
    """Название бренда со страницы или "", если там пусто или служебное значение."""
    name = " ".join(str(raw or "").split())
    if (
        len(name) < 2
        or len(name) > 100
        or name.casefold() in _PLACEHOLDER_BRAND_NAMES
        or name.isdigit()
        or "://" in name
    ):
        return ""
    return name


def get_or_create_scraped_brand(raw, product_type: Optional[str] = None):
    """Бренд каталога для названия со страницы: существующий или новый.

    Бренду добавляется раздел товара — по нему строится фильтр брендов
    в категории. Для пустых и служебных названий возвращает None.
    """
    from apps.catalog.models import Brand

    name = clean_scraped_brand_name(raw)
    if not name:
        return None
    category_slug = (product_type or "").replace("_", "-")
    brand = Brand.objects.filter(name__iexact=name).exclude(slug=OTHER_BRAND_SLUG).order_by("pk").first()
    if brand is None:
        return Brand.objects.create(
            name=name,
            slug=_make_unique_brand_slug(name),
            category_slugs=[category_slug] if category_slug else [],
            primary_category_slug=category_slug,
        )
    if ensure_brand_category(brand, category_slug):
        brand.save(update_fields=["category_slugs", "primary_category_slug", "updated_at"])
    return brand


# Прежние адреса товара ilacfiyati, с которых он переехал на новый (источник переименовал страницу).
ILACFIYATI_PREVIOUS_URLS_KEY = "ilacfiyati_previous_urls"


def _ilacfiyati_canonical_url(url: str) -> str:
    """Адрес страницы ilacfiyati без www, вкладки, параметров и «/» в конце — для сравнения."""
    parsed = urlparse(str(url or ""))
    parts = [part for part in parsed.path.split("/") if part][:2]
    host = (parsed.hostname or "").removeprefix("www.")
    return f"https://{host}/{'/'.join(parts)}" if host and parts else str(url or "").rstrip("/")


def _ilacfiyati_page_regex(url_marker: str) -> str:
    """Адрес именно этой страницы: «/ilaclar/x» не должен находить чужую «/ilaclar/x-2»."""
    return re.escape(url_marker) + r"([/?#]|$)"


class ScraperIntegrationService:
    """Сервис интеграции парсеров с каталогом."""

    PRODUCT_DOMAIN_RELATED_NAMES = (
        "accessory_item",
        "auto_part_item",
        "book_item",
        "clothing_item",
        "electronics_item",
        "furniture_item",
        "headwear_item",
        "incense_item",
        "islamic_clothing_item",
        "jewelry_item",
        "medical_equipment_item",
        "medicine_item",
        "perfumery_item",
        "shoe_item",
        "sports_item",
        "supplement_item",
        "tableware_item",
        "underwear_item",
    )

    ILACFIYATI_DETAIL_TAB_EXTERNAL_IDS = {
        "ilac-bilgileri",
        "ilac-sinifi",
        "sgk-odeme-durumu",
        "recete-kurali",
        "sut-aciklama",
        "sgk-esdegeri",
        "esdegeri",
        "ac-tok-bilgisi",
        "besin-etkilesimi",
        "ozet",
        "ne-icin-kullanilir",
        "kullanmadan-dikkat-edilecekler",
        "nasil-kullanilir",
        "yan-etkileri",
        "saklanmasi",
    }

    PERFUMERY_GENDER_MAP = {
        "erkek": "men",
        "male": "men",
        "man": "men",
        "men": "men",
        "kadin": "women",
        "kadın": "women",
        "bayan": "women",
        "female": "women",
        "woman": "women",
        "women": "women",
        "unisex": "unisex",
        "unisex": "unisex",
        "cocuk": "kids",
        "çocuk": "kids",
        "kids": "kids",
        "kid": "kids",
    }
    PERFUMERY_TYPE_ALIASES = {
        "edp": "edp",
        "eau de parfum": "edp",
        "edt": "edt",
        "eau de toilette": "edt",
        "edc": "edc",
        "eau de cologne": "edc",
        "parfum": "parfum",
        "perfume": "parfum",
        "body mist": "body_mist",
        "mist": "body_mist",
    }
    PERFUMERY_FAMILY_ALIASES = {
        "floral": ("floral", "flower", "ciceksi", "çiçeksi"),
        "woody": ("woody", "wood", "odunsu"),
        "oriental": ("oriental", "amber", "dogu", "doğu", "baharatli", "baharatlı"),
        "fresh": ("fresh", "ferah", "temiz"),
        "citrus": ("citrus", "narenciye", "bergamot", "limon", "portakal", "greyfurt"),
        "aquatic": ("aquatic", "su", "marine", "okyanus", "deniz"),
        "gourmand": ("gourmand", "tatli", "tatlı", "vanilya", "karamel", "cikolata", "çikolata"),
        "aromatic": ("aromatic", "aromatik", "herbal"),
    }
    PERFUMERY_NOTE_STOP_MARKERS = (
        "üst not",
        "orta not",
        "kalp not",
        "temel not",
        "alt not",
        "base note",
        "heart note",
        "top note",
        "hacim",
        "volume",
        "türü",
        "turu",
        "ürün kodu",
        "urun kodu",
        "deodorant hacim",
        "duş jeli hacim",
        "dus jeli hacim",
        "özel hediye kutusu",
        "ozel hediye kutusu",
    )
    ACCESSORY_TYPE_TRANSLATIONS = {
        "sal": "Шаль",
        "şal": "Шаль",
        "esarp": "Платок",
        "eşarp": "Платок",
    }
    ACCESSORY_MATERIAL_TRANSLATIONS = {
        "hakiki deri": "Натуральная кожа",
        "gercek deri": "Натуральная кожа",
        "gerçek deri": "Натуральная кожа",
        "suni deri": "Искусственная кожа",
        "vegan deri": "Искусственная кожа",
        "pamuk": "Хлопок",
        "kumas": "Ткань",
        "kumaş": "Ткань",
        "metal": "Металл",
        "polar": "Флис",
        "hasir": "Соломка",
        "hasır": "Соломка",
        "tekstil": "Текстиль",
        "textile": "Текстиль",
        "rezin": "Резина",
        "rubber": "Резина",
        "kaucuk": "Каучук",
        "kauçuk": "Каучук",
        "eva": "EVA",
        "poliuretan": "Полиуретан",
        "polyurethane": "Полиуретан",
    }
    SHOE_CLOSURE_TRANSLATIONS = {
        "bagcik": "Шнуровка",
        "bağcık": "Шнуровка",
        "lace": "Шнуровка",
        "lace-up": "Шнуровка",
        "laces": "Шнуровка",
        "schnur": "Шнуровка",
        "шнур": "Шнуровка",
        "fermuar": "Молния",
        "zip": "Молния",
        "zipper": "Молния",
        "молн": "Молния",
        "cirt cirt": "Липучка",
        "cırt cırt": "Липучка",
        "velcro": "Липучка",
        "липуч": "Липучка",
        "tokali": "Пряжка",
        "tokalı": "Пряжка",
        "buckle": "Пряжка",
        "пряж": "Пряжка",
        "slip on": "Без застёжки",
        "slip-on": "Без застёжки",
        "gecirmeli": "Без застёжки",
        "geçirmeli": "Без застёжки",
        "без заст": "Без застёжки",
        "lastik": "Резинка",
        "elastic": "Резинка",
        "резин": "Резинка",
    }
    FASHION_PRODUCT_TYPES = {
        "clothing",
        "shoes",
        "headwear",
        "underwear",
        "islamic_clothing",
    }

    def __init__(self):
        self.logger = logging.getLogger(__name__)
        self.catalog_normalizer = CatalogNormalizer()

    def _normalize_and_get_author(self, name: str) -> Optional[Author]:
        lowered = name.lower().strip()
        if lowered in [
            "не указано", "нет", "unknown", "not specified", "неизвестен", "нет автора",
        ]:
            return None
        
        # Очищаем от лишних пробелов и кавычек
        clean_name = re.sub(r'[\"\'«»]', '', name)
        clean_name = re.sub(r'\s+', ' ', clean_name).strip()
        if not clean_name:
            return None
            
        parts = clean_name.split()
        if len(parts) >= 2:
            first_name = parts[0].title()
            last_name = " ".join(parts[1:]).title()
        else:
            first_name = clean_name.title()
            last_name = ""
            
        # Поиск независимый от регистра для предотвращения дублей
        author = Author.objects.filter(
            first_name__iexact=first_name, 
            last_name__iexact=last_name
        ).first()
        
        if not author:
            author = Author.objects.create(
                first_name=first_name, 
                last_name=last_name, 
                bio=""
            )
        return author

    def _strip_variant_noise(self, name: str) -> str:
        value = str(name or "").strip()
        if not value:
            return ""
        value = re.sub(r"\b\d[\d.,]*\s*(TL|TRY|USD|EUR|RUB|KZT)\b", "", value, flags=re.IGNORECASE)
        value = re.sub(r"\bSKU[:\s-]*[A-Z0-9-]+\b", "", value, flags=re.IGNORECASE)
        value = re.sub(r"\s+-\s+$", "", value)
        value = re.sub(r"\s{2,}", " ", value)
        return value.strip(" -")

    def _translate_variant_color(self, color: str, locale: str = "ru") -> str:
        normalized = str(color or "").strip()
        if not normalized:
            return ""
        return translate_turkish_color(normalized, locale) or normalized

    def _build_variant_names(self, base_name: str, color: str) -> Tuple[str, str]:
        cleaned_base = self._strip_variant_noise(base_name)
        ru_color = self._translate_variant_color(color, "ru")
        en_color = self._translate_variant_color(color, "en")
        ru_name = f"{cleaned_base} - {ru_color}".strip(" -") if cleaned_base and ru_color else cleaned_base or ru_color
        en_name = f"{cleaned_base} - {en_color}".strip(" -") if cleaned_base and en_color else cleaned_base or en_color
        return ru_name[:500], en_name[:500]

    def _normalize_ascii_text(self, value: str) -> str:
        return normalize_tr_ascii_text(value)

    def _normalize_perfume_gender(self, value: str) -> str:
        normalized = self._normalize_ascii_text(value)
        if not normalized:
            return ""
        for token in re.split(r"[^a-z]+", normalized):
            if token in self.PERFUMERY_GENDER_MAP:
                return self.PERFUMERY_GENDER_MAP[token]
        return ""

    def _extract_perfume_gender_candidates(self, value: str) -> List[str]:
        normalized = self._normalize_ascii_text(value)
        if not normalized:
            return []
        found: List[str] = []
        for token in re.split(r"[^a-z]+", normalized):
            mapped = self.PERFUMERY_GENDER_MAP.get(token)
            if mapped and mapped not in found:
                found.append(mapped)
        return found

    def _normalize_perfume_type(self, value: str) -> str:
        normalized = self._normalize_ascii_text(value)
        if not normalized:
            return ""
        for key, target in self.PERFUMERY_TYPE_ALIASES.items():
            if key in normalized:
                return target
        return ""

    def _normalize_perfume_family(self, value: str) -> str:
        normalized = self._normalize_ascii_text(value)
        if not normalized:
            return ""

        best_match = ("", None)
        for family, aliases in self.PERFUMERY_FAMILY_ALIASES.items():
            positions = [normalized.find(alias) for alias in aliases if alias in normalized]
            if not positions:
                continue
            position = min(positions)
            if best_match[1] is None or position < best_match[1]:
                best_match = (family, position)
        return best_match[0]

    def _normalize_volume_text(self, value: str) -> str:
        match = re.search(r"(\d{1,4}(?:[.,]\d{1,2})?)\s*ml\b", str(value or ""), flags=re.IGNORECASE)
        if not match:
            return ""
        raw_number = match.group(1).replace(",", ".")
        if raw_number.endswith(".0"):
            raw_number = raw_number[:-2]
        return f"{raw_number} ml"

    def _extract_perfume_note_value(self, description: str, labels: Tuple[str, ...]) -> str:
        source = str(description or "")
        if not source:
            return ""
        for label in labels:
            pattern = rf"{label}\s*:\s*(.+?)(?=(?:{'|'.join(re.escape(marker) for marker in self.PERFUMERY_NOTE_STOP_MARKERS)})\s*:|$)"
            match = re.search(pattern, source, flags=re.IGNORECASE | re.DOTALL)
            if not match:
                continue
            value = re.sub(r"\s+", " ", match.group(1)).strip(" ,;-")
            if value:
                return value[:500]
        return ""

    def _enrich_perfumery_attrs(
        self,
        attrs: Dict[str, Any],
        *,
        name: str = "",
        description: str = "",
        category: str = "",
        url: str = "",
    ) -> Dict[str, Any]:
        enriched = dict(attrs or {})
        text_parts = [
            str(name or ""),
            str(category or ""),
            str(description or ""),
            str(url or ""),
            str(enriched.get("description") or ""),
        ]
        full_text = " ".join(part for part in text_parts if part)
        normalized_text = self._normalize_ascii_text(full_text)

        gender_candidates = self._extract_perfume_gender_candidates(str(enriched.get("gender") or ""))
        if not gender_candidates:
            gender_candidates = self._extract_perfume_gender_candidates(full_text)
        if len(gender_candidates) > 1:
            enriched["gender"] = "unisex"
            enriched["gender_options"] = gender_candidates
        elif gender_candidates:
            enriched["gender"] = gender_candidates[0]

        type_candidates = []
        explicit_type = self._normalize_perfume_type(str(enriched.get("fragrance_type") or enriched.get("type") or ""))
        raw_type_match = re.search(r"(?<![A-Za-z])(?:Turu|Türü)\s*:\s*([A-Za-z ]+)", full_text, flags=re.IGNORECASE)
        if raw_type_match:
            mapped = self._normalize_perfume_type(raw_type_match.group(1))
            if mapped:
                explicit_type = mapped
        raw_component_types = re.findall(
            r"\b(edp|edt|edc|parfum|extrait|body\s*mist|vucut\s*spreyi|vücut\s*spreyi|deodorant|dus\s*jeli|duş\s*jeli)\b",
            normalized_text,
            flags=re.IGNORECASE,
        )
        normalized_component_types = []
        for raw in raw_component_types:
            normalized_component_types.append(raw.lower())
        is_mixed_set = any(keyword in normalized_text for keyword in ("set", "hediye kutusu", "gift set"))
        if any(token in normalized_text for token in ("deodorant", "dus jeli", "duş jeli")):
            is_mixed_set = True
        if explicit_type:
            type_candidates.append(explicit_type)
        inferred_component_fragrance_types = []
        for raw in normalized_component_types:
            mapped = self._normalize_perfume_type(raw)
            if mapped and mapped not in {"parfum"} and mapped not in inferred_component_fragrance_types:
                inferred_component_fragrance_types.append(mapped)
        if not explicit_type and len(inferred_component_fragrance_types) == 1:
            type_candidates.append(inferred_component_fragrance_types[0])
        unique_type_candidates = list(dict.fromkeys(candidate for candidate in type_candidates if candidate))
        if len(unique_type_candidates) == 1:
            enriched["fragrance_type"] = unique_type_candidates[0]
        elif unique_type_candidates and "fragrance_type" not in enriched:
            enriched["fragrance_type"] = ""

        if normalized_component_types:
            enriched["component_types"] = list(dict.fromkeys(normalized_component_types))
        if is_mixed_set:
            enriched["is_perfume_set"] = True

        family_source = str(enriched.get("fragrance_family") or "")
        if not family_source:
            # Явная метка LCW «Koku Tipi: Odunsu/Fresh/Vanilya» надёжнее, чем скан всего текста.
            family_match = re.search(
                r"\b(?:Koku\s*Tipi|grup)\s*:\s*([^,;\n]+)", full_text, flags=re.IGNORECASE
            )
            if family_match:
                family_source = family_match.group(1)
        normalized_family = self._normalize_perfume_family(family_source or full_text)
        if normalized_family:
            enriched["fragrance_family"] = normalized_family

        all_volume_matches = [
            self._normalize_volume_text(match)
            for match in re.findall(r"\b\d{1,4}(?:[.,]\d{1,2})?\s*ml\b", full_text, flags=re.IGNORECASE)
        ]
        unique_volumes = list(dict.fromkeys(volume for volume in all_volume_matches if volume))
        if len(unique_volumes) > 1:
            enriched["volume_options"] = unique_volumes

        if not enriched.get("volume"):
            explicit_volume_match = re.search(
                r"(?<![A-Za-z])(?:Hacim|Volume)\s*:\s*(\d{1,4}(?:[.,]\d{1,2})?\s*ml\b)",
                full_text,
                flags=re.IGNORECASE,
            )
            if explicit_volume_match:
                normalized_volume = self._normalize_volume_text(explicit_volume_match.group(1))
                if normalized_volume:
                    enriched["volume"] = normalized_volume
        if not enriched.get("volume"):
            if len(unique_volumes) == 1 and not is_mixed_set:
                enriched["volume"] = unique_volumes[0]
            elif len(unique_volumes) > 1 and is_mixed_set:
                enriched["volume"] = " / ".join(unique_volumes)[:50]

        note_fields = {
            "top_notes": ("üst notalar", "ust notalar", "top notes"),
            "heart_notes": ("orta notalar", "heart notes", "kalp notalar"),
            "base_notes": ("temel notalar", "alt notalar", "base notes"),
        }
        for field_name, labels in note_fields.items():
            if enriched.get(field_name):
                continue
            note_value = self._extract_perfume_note_value(full_text, labels)
            if note_value:
                enriched[field_name] = note_value

        return enriched

    def _normalize_accessory_type(self, value: str) -> str:
        raw_value = str(value or "").strip()
        if not raw_value:
            return ""
        translated_term = translate_turkish_product_term(raw_value, "ru")
        if translated_term in {"Сумка", "Кошелек", "Ремень", "Часы", "Очки", "Шапка", "Кепка", "Берет"}:
            if translated_term == "Ремень":
                return "Пояс / ремень"
            return translated_term
        normalized = self._normalize_ascii_text(raw_value)
        for key, label in self.ACCESSORY_TYPE_TRANSLATIONS.items():
            if key in normalized:
                return label
        return raw_value[:100]

    def _normalize_accessory_material(self, value: str) -> str:
        raw_value = str(value or "").strip()
        if not raw_value:
            return ""
        normalized = self._normalize_ascii_text(raw_value)
        for key, label in self.ACCESSORY_MATERIAL_TRANSLATIONS.items():
            if key in normalized:
                return label
        cleaned = re.sub(r"\s+", " ", raw_value).strip(" ,.;-")
        return cleaned[:100]

    def _find_attribute_value(self, attrs: Dict[str, Any], keys: tuple[str, ...], contains: tuple[str, ...] = ()) -> str:
        for key in keys:
            value = attrs.get(key)
            if value:
                clean = str(value).strip()
                if clean:
                    return clean
        if not contains:
            return ""
        for raw_key, value in attrs.items():
            normalized_key = self._normalize_ascii_text(str(raw_key or "")).replace(" ", "_")
            if any(marker in normalized_key for marker in contains):
                clean = str(value or "").strip()
                if clean:
                    return clean
        return ""

    def _normalize_shoe_closure_type(self, value: str) -> str:
        raw_value = str(value or "").strip()
        if not raw_value:
            return ""
        normalized = self._normalize_ascii_text(raw_value)
        for key, label in self.SHOE_CLOSURE_TRANSLATIONS.items():
            if key in normalized:
                return label
        cleaned = re.sub(r"\s+", " ", raw_value).strip(" ,.;-")
        return cleaned[:100]

    def _enrich_accessory_attrs(
        self,
        attrs: Dict[str, Any],
        *,
        name: str = "",
        description: str = "",
        category: str = "",
    ) -> Dict[str, Any]:
        enriched = dict(attrs or {})
        full_text = " ".join(
            part for part in (str(name or ""), str(category or ""), str(description or "")) if part
        )
        normalized_text = self._normalize_ascii_text(full_text)

        accessory_type_source = (
            enriched.get("accessory_type")
            or enriched.get("urun_tipi")
            or enriched.get("ürün_tipi")
            or category
        )
        accessory_type = self._normalize_accessory_type(str(accessory_type_source or ""))
        if accessory_type:
            enriched["accessory_type"] = accessory_type

        material_source = (
            enriched.get("material")
            or enriched.get("malzeme")
            or enriched.get("kumaş")
            or enriched.get("kumas")
        )
        if not material_source:
            material_match = re.search(
                r"\b(hakiki deri|gercek deri|gerçek deri|suni deri|vegan deri|pamuk|metal|polar|hasir|hasır)\b",
                normalized_text,
                flags=re.IGNORECASE,
            )
            if material_match:
                material_source = material_match.group(1)
        material = self._normalize_accessory_material(str(material_source or ""))
        if material:
            enriched["material"] = material

        inferred_gender = self._normalize_perfume_gender(
            " ".join(
                part
                for part in (
                    str(enriched.get("gender") or ""),
                    str(enriched.get("cinsiyet") or ""),
                    str(name or ""),
                    str(category or ""),
                    str(description or ""),
                )
                if part
            )
        )
        if inferred_gender:
            enriched["gender"] = inferred_gender

        return enriched

    def _extract_single_size_from_variant_payload(self, attrs: Dict[str, Any]) -> str:
        variants = attrs.get("fashion_variants") or []
        if not isinstance(variants, list):
            return ""
        unique_sizes: List[str] = []
        seen = set()
        for variant in variants:
            if not isinstance(variant, dict):
                continue
            for row in variant.get("sizes") or []:
                if isinstance(row, dict):
                    raw_size = row.get("size")
                else:
                    raw_size = row
                size_value = re.sub(r"\s+", " ", str(raw_size or "")).strip()
                if not size_value or size_value in seen:
                    continue
                seen.add(size_value)
                unique_sizes.append(size_value)
        return unique_sizes[0] if len(unique_sizes) == 1 else ""

    def _enrich_gendered_fashion_attrs(
        self,
        attrs: Dict[str, Any],
        *,
        name: str = "",
        description: str = "",
        category: str = "",
        product_type: str = "",
    ) -> Dict[str, Any]:
        enriched = dict(attrs or {})
        full_text = " ".join(
            part
            for part in (
                str(name or ""),
                str(category or ""),
                str(description or ""),
                str(enriched.get("cinsiyet") or ""),
            )
            if part
        )
        normalized_gender = self._normalize_perfume_gender(
            str(enriched.get("gender") or enriched.get("cinsiyet") or full_text)
        )
        if normalized_gender:
            enriched["gender"] = normalized_gender

        if product_type in {"headwear", "underwear"} and not enriched.get("default_size"):
            default_size = self._extract_single_size_from_variant_payload(enriched)
            if default_size:
                enriched["default_size"] = default_size[:50]

        return enriched

    def _prepare_scraped_attributes(
        self,
        scraped_product: ScrapedProduct,
        product_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        attrs = dict(scraped_product.attributes or {})
        if str(scraped_product.source or "").strip().lower() == "ilacfiyati":
            from .medicine_categories import merge_medicine_attributes

            attrs = merge_medicine_attributes({}, attrs)
        effective_type = product_type
        if not effective_type and scraped_product.category:
            _, effective_type = resolve_category_and_product_type(scraped_product.category)
        if effective_type == "perfumery":
            attrs = self._enrich_perfumery_attrs(
                attrs,
                name=scraped_product.name,
                description=scraped_product.description or "",
                category=scraped_product.category or "",
                url=scraped_product.url or "",
            )
        elif effective_type == "accessories":
            attrs = self._enrich_accessory_attrs(
                attrs,
                name=scraped_product.name,
                description=scraped_product.description or "",
                category=scraped_product.category or "",
            )
        elif effective_type in self.FASHION_PRODUCT_TYPES:
            attrs = self._enrich_gendered_fashion_attrs(
                attrs,
                name=scraped_product.name,
                description=scraped_product.description or "",
                category=scraped_product.category or "",
                product_type=effective_type,
            )
        return attrs

    # Оригиналы products/parsed/, перенесённые за прогон в читаемые пути, удаляются
    # в его конце, а не копятся до ночной cleanup_orphaned_media (08.11.2026).
    @collect_parsed_originals()
    def run_scraper(
        self,
        scraper_config: ScraperConfig,
        start_url: Optional[str] = None,
        max_pages: int = None,
        max_products: int = None,
        max_images_per_product: int = None,
        target_category=None,
        target_brand=None,
        gender: str = "",
        start_page: int = 1,
        site_task_id: Optional[int] = None,
        total_scraped: int = 0,
        total_created: int = 0,
        total_updated: int = 0,
        total_skipped: int = 0,
        celery_task_id: Optional[str] = None,
        total_analogs_found: int = 0,
        total_analog_links_saved: int = 0,
        total_analog_stubs_created: int = 0,
        total_analog_stubs_upgraded: int = 0,
        total_analog_errors: int = 0,
        instagram_task_id: Optional[int] = None,
        instagram_run_token: str = "",
        total_posts_processed: int = 0,
        total_errors_count: int = 0,
        site_run_token: Optional[str] = None,
        changes_only: bool = False,
        full_site_pass: bool = False,
    ) -> ScrapingSession:
        """Запускает парсер и создает сессию.

        Args:
            scraper_config: Конфигурация парсера
            start_url: Начальный URL (если не указан, берется из конфигурации)
            max_pages: Максимальное количество страниц
            max_products: Максимальное количество товаров
            target_category: Категория для сохранения товаров (переопределяет default_category)
            target_brand: Бренд для товаров задачи (переопределяет default_brand)

        Returns:
            Сессия парсинга
        """
        # Создаем сессию
        session = ScrapingSession.objects.create(
            scraper_config=scraper_config,
            start_url=start_url or scraper_config.base_url,
            max_pages=max_pages or scraper_config.max_pages_per_run,
            max_products=max_products or scraper_config.max_products_per_run,
            max_images_per_product=max_images_per_product or scraper_config.max_images_per_product,
            target_category=target_category,
            status="running",
            task_id=celery_task_id or "",
            started_at=timezone.now(),
        )
        # Привязываем сессию к задаче сразу, а не только после завершения чанка:
        # админка должна показывать живой запуск и его логи с первого товара.
        if site_task_id:
            task_query = SiteScraperTask.objects.filter(id=site_task_id)
            if site_run_token is not None:
                task_query = task_query.filter(run_token=site_run_token or None)
            task_query.update(session=session)
        if instagram_task_id:
            InstagramScraperTask.objects.filter(id=instagram_task_id).update(session=session)
        # Пол из настроек задачи (men/women/unisex или пусто). Транзиентно: применяется
        # в _process_scraped_products как явный override, в БД сессии не хранится.
        session._override_gender = gender or ""
        # Бренд задачи хранится транзиентно, аналогично полу: он нужен только во
        # время этой обработки и не изменяет конфигурацию парсера.
        session._override_brand = target_brand

        try:
            # Получаем класс парсера
            parser_class = get_parser(scraper_config.parser_class)
            if not parser_class:
                raise ValueError(f"Парсер {scraper_config.parser_class} не найден")

            # Создаем экземпляр парсера
            with parser_class(
                base_url=scraper_config.base_url,
                timeout=scraper_config.timeout,
                max_retries=scraper_config.max_retries,
                use_proxy=scraper_config.use_proxy,
                username=scraper_config.scraper_username,
            ) as parser:

                # Устанавливаем задержки после создания
                parser.delay_range = (scraper_config.delay_min, scraper_config.delay_max)

                # Устанавливаем дополнительные настройки
                parser.configure_request_identity(
                    user_agent=scraper_config.user_agent,
                    headers=scraper_config.headers,
                    cookies=scraper_config.cookies,
                )

                # max_products — общий лимит всей цепочки, а не каждого
                # чанка. Поэтому парсеру можно отдать только остаток; иначе
                # последний чанк может перешагнуть лимит на размер страницы.
                remaining_products = max(0, session.max_products - total_scraped)
                parser.max_products = remaining_products

                scraped_products, incremental_results = self._run_parser_scraping(
                    parser, session, start_url or scraper_config.base_url,
                    start_page=start_page,
                    site_task_id=site_task_id,
                    total_scraped=total_scraped,
                    total_created=total_created,
                    total_updated=total_updated,
                    total_skipped=total_skipped,
                    total_analogs_found=total_analogs_found,
                    total_analog_links_saved=total_analog_links_saved,
                    total_analog_stubs_created=total_analog_stubs_created,
                    total_analog_stubs_upgraded=total_analog_stubs_upgraded,
                    total_analog_errors=total_analog_errors,
                    celery_task_id=celery_task_id,
                    instagram_task_id=instagram_task_id,
                    instagram_run_token=instagram_run_token,
                    total_posts_processed=total_posts_processed,
                    total_errors_count=total_errors_count,
                    site_run_token=site_run_token,
                    changes_only=changes_only,
                    full_site_pass=full_site_pass,
                )

                # Если _run_parser_scraping обработал товары инкрементально, берём его счётчики;
                # иначе обрабатываем накопленный список как раньше.
                if incremental_results is not None:
                    results = incremental_results
                else:
                    results = self._process_scraped_products(session, scraped_products)

                # Ошибки дополнительных вкладок не отменяют сохранение основной
                # карточки, но входят в общий итог и видны отдельным счётчиком.
                results["errors"] += int(getattr(session, "analog_errors", 0) or 0)

                # Обновляем сессию
                session.status = "completed"
                session.finished_at = timezone.now()
                session.products_found = results["found"]
                session.products_created = results["created"]
                session.products_updated = results["updated"]
                session.products_skipped = results["skipped"]
                session.errors_count = results["errors"]
                session.save()

                # Обновляем статистику конфигурации
                self._update_scraper_stats(scraper_config, session, success=True)

        except ScraperTaskCancelled as e:
            self.logger.info("Парсер %s был остановлен: %s", scraper_config.name, e)
            session.status = "cancelled"
            session.finished_at = timezone.now()
            session.error_message = str(e)
            session.save(update_fields=["status", "finished_at", "error_message"])
            raise

        except ScraperTaskPaused as e:
            # Пауза: уже спарсенные в чанке товары сохранены инкрементально,
            # позиция (resume_page) хранится на SiteScraperTask. Сессия — артефакт
            # одного чанка, помечаем её завершённой досрочно.
            self.logger.info("Парсер %s поставлен на паузу: %s", scraper_config.name, e)
            session.status = "cancelled"
            session.finished_at = timezone.now()
            session.error_message = str(e)
            session.save(update_fields=["status", "finished_at", "error_message"])
            raise

        except (OfferNotFound, OfferGone) as e:
            # Карточку убрали у источника (404/410) — сайт и парсер исправны,
            # поэтому статус конфигурации не переводим в «Ошибка».
            self.logger.info("Парсер %s: страница снята у источника: %s", scraper_config.name, e)
            session.status = "failed"
            session.finished_at = timezone.now()
            session.error_message = f"Страница снята у источника (HTTP 404/410), парсер исправен: {e}"
            session.save()
            self._update_scraper_stats(
                scraper_config, session, success=False, source_item_gone=True,
            )
            raise

        except SourceRateLimitedError as e:
            # Магазин ограничил частоту запросов (429/503), повторы с ожиданием не помогли:
            # временное состояние источника, а не поломка парсера — «Ошибку» в настройки
            # не ставим, сессия завершается с понятной причиной.
            self.logger.warning("Парсер %s: %s", scraper_config.name, e)
            session.status = "failed"
            session.finished_at = timezone.now()
            session.error_message = str(e)
            session.save()
            self._update_scraper_stats(
                scraper_config, session, success=False, source_item_gone=True,
            )
            raise

        except CategoryPageNotFoundError as e:
            # Неверная ссылка раздела (404, нет ?celement=) — ошибка адреса в
            # задаче, а не поломка парсера. «Ошибка» в конфигурации выключила бы
            # проверку цены при открытии карточки и в корзине у всего источника.
            self.logger.info("Парсер %s: раздел не найден: %s", scraper_config.name, e)
            session.status = "failed"
            session.finished_at = timezone.now()
            session.error_message = str(e)
            session.save()
            self._update_scraper_stats(
                scraper_config, session, success=False, source_item_gone=True,
            )
            raise

        except Exception as e:
            self.logger.error(f"Ошибка при запуске парсера {scraper_config.name}: {e}")

            # Обновляем сессию с ошибкой
            session.status = "failed"
            session.finished_at = timezone.now()
            session.error_message = str(e)
            session.save()

            # Обновляем статистику конфигурации
            self._update_scraper_stats(scraper_config, session, success=False)

            raise

        return session

    @staticmethod
    def _extend_from_product_detail(scraped_products: List[ScrapedProduct], detail_result) -> None:
        """Результат parse_product_detail: один товар, список вариантов (IKEA) или None."""
        if detail_result is None:
            return
        if isinstance(detail_result, list):
            scraped_products.extend(p for p in detail_result if p is not None)
        else:
            scraped_products.append(detail_result)

    def _run_parser_scraping(
        self, parser, session: ScrapingSession, start_url: str,
        start_page: int = 1, site_task_id: Optional[int] = None, total_scraped: int = 0,
        total_created: int = 0, total_updated: int = 0, total_skipped: int = 0,
        celery_task_id: Optional[str] = None,
        total_analogs_found: int = 0, total_analog_links_saved: int = 0,
        total_analog_stubs_created: int = 0, total_analog_stubs_upgraded: int = 0,
        total_analog_errors: int = 0,
        instagram_task_id: Optional[int] = None,
        instagram_run_token: str = "",
        total_posts_processed: int = 0,
        total_errors_count: int = 0,
        site_run_token: Optional[str] = None,
        changes_only: bool = False,
        full_site_pass: bool = False,
    ):
        """Выполняет парсинг с помощью парсера.

        Returns:
            (scraped_products, incremental_results): для категорий — пустой список и словарь
            со счётчиками (товары уже сохранены); для остальных — список товаров и None.
        """
        scraped_products = []
        incremental_results = None

        try:
            if site_task_id and site_run_token is None:
                token = SiteScraperTask.objects.filter(pk=site_task_id).values_list(
                    "run_token", flat=True,
                ).first()
                site_run_token = str(token or "")
            self._ensure_site_task_not_cancelled(site_task_id, celery_task_id, site_run_token)
            self._ensure_instagram_task_active(instagram_task_id, celery_task_id)
            # Анализируем URL
            parsed_url = urlparse(start_url)
            path_parts = [p for p in parsed_url.path.strip('/').split('/') if p]

            host = (parsed_url.netloc or "").lower()
            is_ikea_host = host == "ikea.com.tr" or host.endswith(".ikea.com.tr")
            is_lcw_host = host == "lcw.com" or host.endswith(".lcw.com")
            is_zara_host = host == "zara.com" or host.endswith(".zara.com")
            is_flo_host = host == "flo.com.tr" or host.endswith(".flo.com.tr")
            parser_is_category = getattr(parser, "is_category_url", None)
            parser_is_product = getattr(parser, "is_product_url", None)
            is_parser_category = bool(parser_is_category(start_url)) if callable(parser_is_category) else False
            is_parser_product = bool(parser_is_product(start_url)) if callable(parser_is_product) else False

            is_category = (
                "/category/" in start_url or "/kategori/" in start_url or
                (len(path_parts) == 1 and path_parts[0] in ('ilaclar', 'takviye-edici-gida')) or
                (is_lcw_host and LcwParser.is_lcw_category_url(start_url)) or
                (is_zara_host and ZaraParser.is_zara_category_url(start_url)) or
                (is_flo_host and FloParser.is_flo_category_url(start_url)) or
                is_parser_category
            )
            is_search = "/search" in start_url or "/arama" in start_url
            # IKEA TR/COM: карточка товара — /urun/, /product/ или /p/
            is_ikea_product = (
                is_ikea_host
                and any(p in path_parts for p in ("urun", "product", "p"))
            )
            is_lcw_product = is_lcw_host and LcwParser.is_lcw_product_url(start_url)
            is_zara_product = is_zara_host and ZaraParser.is_zara_product_url(start_url)
            is_flo_product = is_flo_host and FloParser.is_flo_product_url(start_url)
            is_product = (
                "/product/" in start_url or
                ("/p/" in start_url and "instagram.com" not in start_url) or
                (len(path_parts) >= 2 and path_parts[0] in ('ilaclar', 'takviye-edici-gida')) or
                is_ikea_product or
                is_lcw_product or
                is_zara_product or
                is_flo_product or
                is_parser_product
            )

            # Определяем тип парсинга по URL
            if is_category:
                # Парсинг категории — инкрементальная обработка: каждый товар
                # сохраняется в БД сразу после парсинга, не накапливается в памяти.
                incremental_results = {"found": 0, "created": 0, "updated": 0, "skipped": 0, "errors": 0}
                checkpoint = 0
                # start_page передаём только парсерам с настоящей пагинацией,
                # иначе остальные упадут на неизвестном аргументе (TypeError).
                list_kwargs = {"max_pages": session.max_pages}
                supports_url_chunking = getattr(parser, "supports_page_chunking_for_url", None)
                if callable(supports_url_chunking):
                    supports_chunking = bool(supports_url_chunking(start_url))
                else:
                    supports_chunking = bool(getattr(parser, "SUPPORTS_PAGE_CHUNKING", False))
                if supports_chunking:
                    list_kwargs["start_page"] = start_page
                catalog_managed = bool(getattr(parser, "SUPPORTS_CATALOG_STATE", False))
                if catalog_managed:
                    parser.catalog_state = CatalogTraversalState(
                        _catalog_scope(site_task_id, site_run_token, start_url)
                    )
                    parser.catalog_result_count = lambda: incremental_results["found"]
                if changes_only:
                    # «Только изменения»: парсер открывает лишь карточки, строка
                    # листинга которых отличается от запомненной (apps/scrapers/listing_changes.py).
                    from .listing_changes import ListingChangeTracker

                    parser.change_tracker = ListingChangeTracker(
                        parser.get_name(), site_run_token or None,
                    )
                elif full_site_pass and hasattr(parser, "site_pass_tracker"):
                    # «Весь сайт»: sitemap-этап откроет только то, чего листинг не показал.
                    from .listing_changes import ListingChangeTracker

                    parser.site_pass_tracker = ListingChangeTracker(
                        parser.get_name(), site_run_token or None,
                    )
                listing_guard = None
                if getattr(parser, "SUPPORTS_LISTING_GUARD", False):
                    open_all = bool(site_task_id) and SiteScraperTask.objects.filter(
                        pk=site_task_id, open_all_cards=True,
                    ).exists()
                    listing_guard = ListingGuard(parser.get_name(), open_all=open_all)
                    parser.listing_guard = listing_guard
                try:
                    for product in parser.parse_product_list(start_url, **list_kwargs):
                        parser_limit = getattr(parser, "max_products", None)
                        if parser_limit is not None and incremental_results["found"] >= parser_limit:
                            break
                        self._ensure_site_task_not_cancelled(
                            site_task_id, celery_task_id, site_run_token,
                        )
                        product_identity = _scraped_product_identity(product)
                        product_cache_key = (
                            _scraper_task_product_cache_key(
                                site_task_id, product_identity, site_run_token,
                            )
                            if site_task_id and product_identity
                            else None
                        )
                        if product_cache_key and cache.get(product_cache_key):
                            incremental_results["skipped"] += 1
                            if catalog_managed:
                                parser.mark_catalog_product(product)
                            self.logger.warning(
                                "Повторная карточка внутри прохода пропущена: %s (task=%s run=%s)",
                                product_identity,
                                site_task_id,
                                site_run_token or "legacy",
                            )
                            continue
                        r = self._process_scraped_products(session, [product])
                        for k in incremental_results:
                            incremental_results[k] += r.get(k, 0)
                        if product_cache_key and r.get("errors", 0) == 0:
                            cache.set(
                                product_cache_key,
                                True,
                                timeout=SCRAPER_TASK_SEEN_TTL,
                            )
                        if catalog_managed and not r.get("errors"):
                            parser.mark_catalog_product(product)
                        checkpoint += 1
                        session.products_found = incremental_results["found"]
                        session.products_created = incremental_results["created"]
                        session.products_updated = incremental_results["updated"]
                        session.products_skipped = incremental_results["skipped"]
                        session.errors_count = incremental_results["errors"] + int(
                            getattr(session, "analog_errors", 0) or 0
                        )
                        # IKEA и другие media-heavy источники могут обрабатывать один
                        # товар несколько минут. Фиксируем checkpoint после каждого
                        # товара: это два коротких UPDATE без дополнительных SELECT и
                        # без заметной стоимости на фоне HTTP/R2 обработки.
                        session_id = getattr(session, "id", None)
                        if session_id:
                            ScrapingSession.objects.filter(id=session_id).update(
                                products_found=incremental_results["found"],
                                products_created=incremental_results["created"],
                                products_updated=incremental_results["updated"],
                                products_skipped=incremental_results["skipped"],
                                analogs_found=int(getattr(session, "analogs_found", 0) or 0),
                                analog_links_saved=int(
                                    getattr(session, "analog_links_saved", 0) or 0
                                ),
                                analog_stubs_created=int(
                                    getattr(session, "analog_stubs_created", 0) or 0
                                ),
                                analog_stubs_upgraded=int(
                                    getattr(session, "analog_stubs_upgraded", 0) or 0
                                ),
                                analog_errors=int(getattr(session, "analog_errors", 0) or 0),
                                errors_count=session.errors_count,
                            )
                        if site_task_id:
                            SiteScraperTask.objects.filter(
                                id=site_task_id, run_token=site_run_token or None,
                            ).update(
                                session_id=session_id,
                                products_found=total_scraped + incremental_results["found"],
                                products_created=total_created + incremental_results["created"],
                                products_updated=total_updated + incremental_results["updated"],
                                products_skipped=total_skipped + incremental_results["skipped"],
                                analogs_found=total_analogs_found + int(
                                    getattr(session, "analogs_found", 0) or 0
                                ),
                                analog_links_saved=total_analog_links_saved + int(
                                    getattr(session, "analog_links_saved", 0) or 0
                                ),
                                analog_stubs_created=total_analog_stubs_created + int(
                                    getattr(session, "analog_stubs_created", 0) or 0
                                ),
                                analog_stubs_upgraded=total_analog_stubs_upgraded + int(
                                    getattr(session, "analog_stubs_upgraded", 0) or 0
                                ),
                                analog_errors=total_analog_errors + int(
                                    getattr(session, "analog_errors", 0) or 0
                                ),
                                errors_count=incremental_results["errors"],
                            )
                except SoftTimeLimitExceeded:
                    # Мягкий лимит времени Celery: завершаем чанк штатно — уже спарсенные
                    # товары сохранены инкрементально, а tasks.run_scraper_task поставит
                    # следующий чанк (для парсеров с пагинацией). Без этого hard-лимит
                    # убивал воркер SIGKILL и обрывал всю цепочку.
                    self.logger.warning(
                        "Достигнут мягкий лимит времени — чанк завершён досрочно "
                        "(спарсено %s товаров, цепочка продолжится).",
                        incremental_results["found"],
                    )
                    session._chunk_interrupted = True
                parser_item_errors = max(0, int(getattr(parser, "item_errors", 0) or 0))
                incremental_results["errors"] += parser_item_errors
                if catalog_managed:
                    incremental_results["skipped"] += int(getattr(parser, "catalog_skipped", 0))
                unchanged = listing_guard.unchanged if listing_guard is not None else 0
                if unchanged:
                    # Строка списка не изменилась — карточка не открывалась.
                    incremental_results["skipped"] += unchanged
                    self.logger.info(
                        "%s: карточек без изменений в списке (не открывались): %s",
                        parser.get_name(),
                        unchanged,
                    )
                if getattr(parser, "REPORTS_PAGES_PROCESSED", False):
                    session.pages_processed += parser.pages_processed
                elif incremental_results["found"] or unchanged:
                    # Чанк из одних неизменившихся строк — тоже пройденные страницы,
                    # иначе цепочка чанков сочла бы его пустым и остановилась.
                    session.pages_processed += (incremental_results["found"] + unchanged) // 20 + 1
                session._has_more_pages = getattr(parser, "has_more_pages", None)
                session._stop_reason = str(getattr(parser, "stop_reason", "") or "")
                tracker = getattr(parser, "change_tracker", None)
                if tracker is not None and tracker.counts:
                    session._stop_reason = (
                        f"{session._stop_reason} Строк листинга: без изменений "
                        f"{tracker.counts['skip']}, открыто {tracker.counts['open']}, "
                        f"снято с продажи {tracker.counts['gone']}."
                    ).strip()
                session._reports_next_start_page = bool(
                    getattr(parser, "REPORTS_NEXT_START_PAGE", False)
                )
                session._next_start_page = (
                    getattr(parser, "next_start_page", start_page)
                    if session._reports_next_start_page
                    else start_page + session.max_pages
                )

            elif is_search:
                # Поиск товаров
                self._ensure_site_task_not_cancelled(site_task_id, celery_task_id)
                query = self._extract_search_query(start_url)
                if query:
                    products = parser.search_products(query, session.max_products)
                    scraped_products.extend(products)
                    session.pages_processed += 1

            elif is_product:
                # Парсинг отдельного товара (не Instagram); IKEA может вернуть список цветов
                self._ensure_site_task_not_cancelled(site_task_id, celery_task_id)
                detail_result = parser.parse_product_detail(start_url)
                self._extend_from_product_detail(scraped_products, detail_result)
                session.pages_processed += 1

            elif "instagram.com" in start_url:
                # --- Instagram: три варианта URL ---
                # 1. Конкретный пост:  instagram.com/p/SHORTCODE/
                # 2. Reels:            instagram.com/reel/SHORTCODE/
                # 3. Профиль:          instagram.com/username/
                # 4. Хештег:           instagram.com/explore/tags/tag/
                if instagram_task_id:
                    # В управляемой Instagram-задаче каждый пост сразу сохраняется в
                    # БД. Так пауза/остановка не теряет уже скачанные карточки, а
                    # админка получает live-счётчики и построчный журнал.
                    incremental_results = {
                        "found": 0,
                        "created": 0,
                        "updated": 0,
                        "skipped": 0,
                        "errors": 0,
                    }
                    run_token = instagram_run_token or str(instagram_task_id)
                    remaining_limit = max(0, int(getattr(parser, "max_products", 0) or 0))
                    post_outcomes: Dict[str, str] = {}

                    def ensure_active() -> None:
                        self._ensure_instagram_task_active(
                            instagram_task_id,
                            celery_task_id,
                        )

                    def process_product(product: ScrapedProduct) -> bool:
                        ensure_active()
                        identity = _scraped_product_identity(product)
                        shortcode = str(getattr(product, "external_id", "") or "")
                        product_cache_key = (
                            _instagram_task_product_cache_key(run_token, identity)
                            if identity
                            else None
                        )
                        if product_cache_key and cache.get(product_cache_key):
                            post_outcomes[shortcode] = "уже сохранён до паузы"
                            return True
                        if incremental_results["found"] >= remaining_limit:
                            post_outcomes[shortcode] = "достигнут лимит товаров"
                            return False

                        result = self._process_scraped_products(session, [product])
                        for key in incremental_results:
                            incremental_results[key] += int(result.get(key, 0) or 0)
                        if product_cache_key and result.get("errors", 0) == 0:
                            cache.set(product_cache_key, True, timeout=SCRAPER_TASK_SEEN_TTL)

                        if result.get("created"):
                            post_outcomes[shortcode] = "товар создан"
                        elif result.get("updated"):
                            post_outcomes[shortcode] = "товар обновлён"
                        elif result.get("skipped"):
                            post_outcomes[shortcode] = "товар пропущен"
                        else:
                            post_outcomes[shortcode] = "ошибка сохранения"
                        return incremental_results["found"] < remaining_limit

                    def publish_progress(
                        processed: int,
                        total: int,
                        shortcode: str,
                        valid: bool,
                        error_message: str,
                    ) -> None:
                        if error_message:
                            incremental_results["errors"] += 1
                            outcome = f"ошибка разбора: {error_message}"
                        elif not valid:
                            outcome = "пропущен: недостаточно данных"
                        else:
                            outcome = post_outcomes.pop(shortcode, "товар обработан")

                        session.posts_processed = max(
                            total_posts_processed,
                            int(processed or 0),
                        )
                        session.pages_processed = int(processed or 0)
                        session.products_found = incremental_results["found"]
                        session.products_created = incremental_results["created"]
                        session.products_updated = incremental_results["updated"]
                        session.products_skipped = incremental_results["skipped"]
                        session.errors_count = incremental_results["errors"]
                        ScrapingSession.objects.filter(id=session.id).update(
                            pages_processed=session.pages_processed,
                            products_found=session.products_found,
                            products_created=session.products_created,
                            products_updated=session.products_updated,
                            products_skipped=session.products_skipped,
                            errors_count=session.errors_count,
                        )
                        self._checkpoint_instagram_task(
                            instagram_task_id=instagram_task_id,
                            expected_task_id=celery_task_id,
                            posts_processed=max(total_posts_processed, int(processed or 0)),
                            products_found=total_scraped + incremental_results["found"],
                            products_created=total_created + incremental_results["created"],
                            products_updated=total_updated + incremental_results["updated"],
                            products_skipped=total_skipped + incremental_results["skipped"],
                            errors_count=total_errors_count + incremental_results["errors"],
                            log_line=(
                                f"[{timezone.now().isoformat()}] Пост "
                                f"{processed}/{total} {shortcode or '-'}: {outcome}. "
                                f"Товаров: {total_scraped + incremental_results['found']}"
                            ),
                        )

                    configure_callbacks = getattr(parser, "configure_task_callbacks", None)
                    if callable(configure_callbacks):
                        configure_callbacks(
                            control_callback=ensure_active,
                            product_callback=process_product,
                            progress_callback=publish_progress,
                        )

                    if "/p/" in start_url or "/reel/" in start_url:
                        self.logger.info("Instagram: парсинг отдельного поста %s", start_url)
                        ensure_active()
                        detail_result = parser.parse_product_detail(start_url)
                        ensure_active()
                        detail_products = (
                            [p for p in detail_result if p is not None]
                            if isinstance(detail_result, list)
                            else ([detail_result] if detail_result is not None else [])
                        )
                        valid = False
                        shortcode = path_parts[-1] if path_parts else ""
                        for product in detail_products:
                            valid = True
                            process_product(product)
                            shortcode = str(product.external_id or shortcode)
                        publish_progress(1, 1, shortcode, valid, "")
                    else:
                        self.logger.info(
                            "Instagram: парсинг профиля/хештега %s (макс. %d постов)",
                            start_url,
                            session.max_pages,
                        )
                        ensure_active()
                        products = parser.parse_product_list(
                            start_url,
                            max_pages=session.max_pages,
                        )
                        # Обратная совместимость: если иной Instagram parser не
                        # поддерживает callbacks, сохраняем его результат здесь.
                        for product in products:
                            if not process_product(product):
                                break
                    session.pages_processed = max(
                        session.pages_processed,
                        min(session.max_pages, total_posts_processed),
                    )
                elif "/p/" in start_url or "/reel/" in start_url:
                    # Неуправляемый вызов (CLI/старый код) остаётся без изменений.
                    self.logger.info("Instagram: парсинг отдельного поста %s", start_url)
                    self._ensure_site_task_not_cancelled(site_task_id, celery_task_id)
                    detail_result = parser.parse_product_detail(start_url)
                    self._extend_from_product_detail(scraped_products, detail_result)
                    session.pages_processed += 1
                else:
                    self.logger.info(
                        "Instagram: парсинг профиля/хештега %s (макс. %d постов)",
                        start_url,
                        session.max_pages,
                    )
                    self._ensure_site_task_not_cancelled(site_task_id, celery_task_id)
                    products = parser.parse_product_list(start_url, max_pages=session.max_pages)
                    scraped_products.extend(products)
                    session.pages_processed += 1

            else:
                # Парсинг всех категорий
                categories = parser.parse_categories()
                for category in categories[
                    : session.max_pages
                ]:  # Ограничиваем количество категорий
                    try:
                        self._ensure_site_task_not_cancelled(site_task_id, celery_task_id)
                        products = parser.parse_product_list(
                            category["url"], max_pages=max(1, session.max_pages // len(categories))
                        )
                        scraped_products.extend(products)
                        session.pages_processed += 1

                        # Проверяем лимиты
                        if len(scraped_products) >= session.max_products:
                            break

                    except ScraperAccessBlockedError:
                        raise
                    except Exception as e:
                        self.logger.warning(f"Ошибка парсинга категории {category['url']}: {e}")
                        session.errors_count += 1

            # Обновляем сессию
            session.save()

        except Exception as e:
            self.logger.error(f"Ошибка при парсинге: {e}")
            session.errors_count += 1
            session.save()
            raise

        return scraped_products, incremental_results

    @staticmethod
    def _ensure_site_task_not_cancelled(
        site_task_id: Optional[int], expected_task_id: Optional[str] = None,
        expected_run_token: Optional[str] = None,
    ) -> None:
        """Периодически проверяет, не остановили/не поставили ли задачу на паузу."""
        if not site_task_id:
            return
        row = SiteScraperTask.objects.filter(id=site_task_id).values(
            "status", "task_id", "run_token",
        ).first()
        if expected_run_token is not None and (
            not row or str(row["run_token"] or "") != str(expected_run_token)
        ):
            raise ScraperTaskSuperseded("Проход каталога заменён новым проходом.")
        status = row.get("status") if row else None
        current_task_id = row.get("task_id") if row else ""
        if expected_task_id and current_task_id and current_task_id != expected_task_id:
            raise ScraperTaskSuperseded(
                f"Запуск {expected_task_id} заменён новым запуском {current_task_id}."
            )
        if status == "cancelled":
            raise ScraperTaskCancelled("Задача остановлена пользователем.")
        if status == "paused":
            raise ScraperTaskPaused("Задача поставлена на паузу пользователем.")

    @staticmethod
    def _ensure_instagram_task_active(
        instagram_task_id: Optional[int], expected_task_id: Optional[str] = None
    ) -> None:
        """Проверяет stop/pause и защищает задачу от старого Celery worker."""
        if not instagram_task_id:
            return
        row = InstagramScraperTask.objects.filter(id=instagram_task_id).values(
            "status",
            "task_id",
        ).first()
        status = row.get("status") if row else None
        current_task_id = row.get("task_id") if row else ""
        if expected_task_id and current_task_id and current_task_id != expected_task_id:
            raise ScraperTaskSuperseded(
                f"Запуск {expected_task_id} заменён новым запуском {current_task_id}."
            )
        if status == "cancelled":
            raise ScraperTaskCancelled("Instagram-задача остановлена пользователем.")
        if status == "paused":
            raise ScraperTaskPaused("Instagram-задача поставлена на паузу пользователем.")

    @staticmethod
    def _checkpoint_instagram_task(
        *,
        instagram_task_id: int,
        expected_task_id: Optional[str],
        posts_processed: int,
        products_found: int,
        products_created: int,
        products_updated: int,
        products_skipped: int,
        errors_count: int,
        log_line: str,
    ) -> None:
        """Атомарно сохраняет live-progress и строку журнала Instagram."""
        with transaction.atomic():
            task = (
                InstagramScraperTask.objects.select_for_update()
                .filter(id=instagram_task_id)
                .first()
            )
            if not task:
                return
            if expected_task_id and task.task_id != expected_task_id:
                return
            task.posts_processed = posts_processed
            task.products_found = products_found
            task.products_created = products_created
            task.products_updated = products_updated
            task.products_skipped = products_skipped
            task.errors_count = errors_count
            task.log_output = "\n".join(
                part for part in (task.log_output.rstrip(), log_line) if part
            )
            task.save(
                update_fields=[
                    "posts_processed",
                    "products_found",
                    "products_created",
                    "products_updated",
                    "products_skipped",
                    "errors_count",
                    "log_output",
                ]
            )

    @staticmethod
    def _sibling_store_product(scraped_product: ScrapedProduct) -> str:
        """``external_id`` того же товара у магазина-соседа или пусто.

        Только для нового товара: свой, уже загруженный, обновляется как обычно.
        Сосед, снятый с сайта (``is_active=False``), не мешает загрузить товар.
        """
        source = str(scraped_product.source or "").strip().lower()
        own = str(scraped_product.external_id or "")
        siblings = SIBLING_STORE_SOURCES.get(source)
        if not siblings or not own.startswith(f"{source}-"):
            return ""
        if Product.objects.filter(external_id=own).exists():
            return ""
        code = own[len(source) + 1:]
        candidates = [f"{sibling}-{code}" for sibling in siblings]
        return (
            Product.objects.filter(external_id__in=candidates, is_active=True)
            .values_list("external_id", flat=True)
            .first()
            or ""
        )

    def _process_scraped_products(
        self, session: ScrapingSession, products: List[ScrapedProduct]
    ) -> Dict[str, int]:
        """Обрабатывает спарсенные товары и сохраняет в каталог."""
        results = {"found": len(products), "created": 0, "updated": 0, "skipped": 0, "errors": 0}

        for scraped_product in products:
            try:
                self._apply_category_mapping(session, scraped_product)
                unrouted = getattr(scraped_product, "_unrouted_reason", None)
                if unrouted:
                    # Не загружаем и фото не качаем: раздела для товара нет.
                    self.logger.warning("Не разложено: %s — %s", scraped_product.url, unrouted)
                    results["skipped"] += 1
                    ScrapedProductLog.objects.create(
                        session=session,
                        external_id=scraped_product.external_id,
                        external_url=scraped_product.url,
                        product_name=scraped_product.name,
                        action="skipped",
                        message=f"Не разложено (не загружен): {unrouted}",
                        scraped_data=scraped_product.to_dict(),
                    )
                    continue
                sibling = self._sibling_store_product(scraped_product)
                sibling_product = Product.objects.filter(external_id=sibling).first() if sibling else None
                if sibling_product is not None and is_pricier(scraped_product.price, sibling_product.price):
                    # Новый дороже: создаётся, а соседний скрывается после сохранения (ниже).
                    scraped_product._store_twin_to_hide = sibling_product
                elif sibling:
                    # Тот же товар уже есть от магазина-соседа и не дешевле: второй карточки не создаём.
                    results["skipped"] += 1
                    ScrapedProductLog.objects.create(
                        session=session,
                        external_id=scraped_product.external_id,
                        external_url=scraped_product.url,
                        product_name=scraped_product.name,
                        action="skipped",
                        message=f"Уже есть из другого магазина, не дешевле (не загружен): {sibling}",
                        scraped_data=scraped_product.to_dict(),
                    )
                    continue
                self._apply_brand_mapping(session, scraped_product)
                self._apply_gender_override(session, scraped_product)
                if str(scraped_product.source or "").strip().lower() == "ilacfiyati":
                    # Validate identity before downloading anything for a skipped card.
                    scraped_product._medicine_media_deferred = True
                else:
                    self._normalize_scraped_media(session, scraped_product)
                # Блокируем авто-запуск AI во время сохранения — используем потоковый контекст
                with scraping_in_progress_context():
                    action, product = self._process_single_product(session, scraped_product)

                # Phase 2 dual-write is isolated from the established catalog import.
                # A writer failure must be observable, but must not turn a successfully
                # imported product into a scraper error or change the old storefront readers.
                self._record_source_offers(session, scraped_product, product)
                if not getattr(scraped_product, "_medicine_import_skip_reason", None):
                    record_listing_snapshot(scraped_product, product)
                twin = getattr(scraped_product, "_store_twin_to_hide", None)
                if twin is not None and product is not None and action == "created":
                    hidden_slugs = hide_store_twin(twin, product)
                    self.logger.info(
                        "Двойник %s скрыт: дороже новый %s; адреса %s ведут на него",
                        twin.external_id, product.external_id, ", ".join(hidden_slugs),
                    )

                # Цены и наличие сохранены — сравнить с тем же товаром у другого продавца.
                if (
                    product is not None
                    and action in ("created", "updated")
                    and str(scraped_product.source or "").strip().lower() in DUPLICATE_SOURCES
                ):
                    resolve_duplicates_for_products([product.pk])

                # Обновляем счетчики
                if action == "created":
                    results["created"] += 1
                elif action == "updated":
                    results["updated"] += 1
                elif action == "skipped":
                    results["skipped"] += 1

                # Логируем результат
                ScrapedProductLog.objects.create(
                    session=session,
                    product=product,
                    external_id=scraped_product.external_id,
                    external_url=scraped_product.url,
                    product_name=scraped_product.name,
                    action=action,
                    message=(
                        f"Пропущен без изменений: {scraped_product._medicine_import_skip_reason}"
                        if getattr(scraped_product, "_medicine_import_skip_reason", None)
                        else f"Товар {action}{getattr(scraped_product, '_ilacfiyati_twin_review', '')}"
                        + (
                            "; обновлены только цена и наличие: упаковка та же, но карточка"
                            f" расходится с источником ({scraped_product._medicine_price_only_reason})"
                            if getattr(scraped_product, "_medicine_price_only_reason", None) else ""
                        )
                    ),
                    scraped_data=scraped_product.to_dict(),
                )

            except Exception as e:
                self.logger.error(f"Ошибка обработки товара {scraped_product.name}: {e}")
                results["errors"] += 1

                # Логируем ошибку
                ScrapedProductLog.objects.create(
                    session=session,
                    external_id=scraped_product.external_id,
                    external_url=scraped_product.url,
                    product_name=scraped_product.name,
                    action="error",
                    message=str(e),
                    scraped_data=scraped_product.to_dict(),
                )

        return results

    def _record_source_offers(
        self,
        session: ScrapingSession,
        scraped_product: ScrapedProduct,
        product: Optional[Product],
    ) -> None:
        from django.conf import settings

        if (product is None or getattr(scraped_product, "_medicine_import_skip_reason", None)
                or not getattr(settings, "SOURCE_OFFER_RECORDING_ENABLED", False)):
            return

        try:
            from .source_offers import record_scraped_product_offers

            record_scraped_product_offers(
                product=product,
                scraped_product=scraped_product,
                scraper_config=getattr(session, "scraper_config", None),
            )
        except Exception:
            self.logger.exception(
                "Source-offer dual-write failed without rolling back product %s (source=%s)",
                product.pk,
                scraped_product.source,
            )

    def _apply_gender_override(
        self, session: ScrapingSession, scraped_product: ScrapedProduct
    ) -> None:
        """Проставляет пол из настроек задачи (men/women/unisex), если он указан.

        Override авторитетен: записывается в attributes['gender'], откуда его
        подхватывает существующая логика сохранения для всех типов товаров.
        Если пол в задаче не выбран — ничего не делаем (работает авто-определение).
        """
        gender = getattr(session, "_override_gender", "") or ""
        if not gender:
            return
        if not isinstance(scraped_product.attributes, dict):
            scraped_product.attributes = {}
        scraped_product.attributes["gender"] = gender

    def _apply_category_mapping(
        self, session: ScrapingSession, scraped_product: ScrapedProduct
    ) -> None:
        """
        Устанавливает категорию товара по выбору администратора.
        Приоритет:
        1. session.target_category — категория из конкретной задачи
        2. scraper_config.default_category — категория по умолчанию из конфигурации парсера
        Для медикаментов доступно отдельное opt-in уточнение общего корня.
        """
        # Явно выбранная конечная подкатегория всегда имеет высший приоритет.
        category = session.target_category
        source = (scraped_product.source or "").strip().lower()

        from .medicine_categories import prepare_medicine_category_mapping

        if prepare_medicine_category_mapping(session, scraped_product):
            return

        # Корень «Обувь» в задаче FLO задаёт тип товара, но не должен стирать
        # более точный тип из breadcrumb/названия карточки.
        if category and category.slug == "shoes" and source == "flo":
            from apps.scrapers.parsers.flo import resolve_flo_shoe_category_slug

            flo_slug = resolve_flo_shoe_category_slug(
                scraped_product.category,
                scraped_product.name,
                scraped_product.url,
            )
            flo_category = Category.objects.filter(slug=flo_slug, is_active=True).first()
            if flo_category:
                scraped_product.category = flo_slug
                scraped_product._category_override = flo_category
                return

        # SuperStep, Intersport и Seniorah раскладывают товар сами — по подгруппе
        # источника или виду товара в названии. Корень в задаче или категория по умолчанию
        # их не перебивают, явно выбранная подкатегория — да. Нет точного раздела
        # в каталоге — ближайший родитель; нет ни одного — товар не загружается
        # (не в раздел задачи «наугад»).
        if source in SELF_ROUTED_SOURCES and (category is None or category.parent_id is None):
            attrs = scraped_product.attributes if isinstance(scraped_product.attributes, dict) else {}
            route = [str(slug) for slug in attrs.get(f"{source}_category_slugs") or []]
            found = route_categories(route)
            slug = next((slug for slug in route if slug in found), None)
            if slug:
                scraped_product.category = slug
                scraped_product._category_override = found[slug]
            else:
                scraped_product._unrouted_reason = (
                    f"нет активного раздела каталога для подгруппы "
                    f"«{attrs.get(f'{source}_subgroup') or scraped_product.name or '—'}» "
                    f"({', '.join(route) or 'маршрут пуст'})"
                )
            return

        # Задачи Zara/Inditex сохраняют в «Одежду», но сумку, ремень, украшение
        # или шапку парсер узнаёт по семейству товара в API. Категорию другого
        # типа, выбранную в задаче, не перебиваем. Override не ставим: у
        # существующего товара категория и тип не меняются (это смена домена,
        # см. domain_sync.retire_stale_domain_records).
        accessory_category = self._inditex_accessory_category(session, scraped_product, category)
        if accessory_category:
            scraped_product.category = accessory_category.slug
            return

        if category and category.slug != "furniture":
            scraped_product.category = category.slug or category.name
            scraped_product._category_override = category
            return

        # Для IKEA корень «Мебель» является fallback, а не запретом на более
        # точное определение по категории и функции из API.
        if source == "ikea":
            attrs = scraped_product.attributes if isinstance(scraped_product.attributes, dict) else {}
            match = resolve_ikea_category(
                source_category_slug=attrs.get("ikea_source_category_slug", ""),
                raw_category=attrs.get("ikea_category"),
                raw_function=attrs.get("ikea_function"),
                furniture_type=attrs.get("furniture_type", ""),
                external_url=scraped_product.url,
            )
            matched_category = (
                Category.objects.filter(slug=match.category_slug, is_active=True).first()
                if match else None
            )
            if matched_category:
                scraped_product.category = match.category_slug
                scraped_product._category_override = matched_category
                attrs["ikea_category_match"] = {
                    "slug": match.category_slug,
                    "reason": match.reason,
                    "confidence": match.confidence,
                }
                scraped_product.attributes = attrs
                return

        # Категория задачи (включая корень) либо настройка конфигурации — fallback.
        if not category:
            category = session.scraper_config.default_category

        if category:
            scraped_product.category = category.slug or category.name
            if getattr(session, "target_category_id", None):
                scraped_product._category_override = category

    @staticmethod
    def _inditex_accessory_category(
        session: ScrapingSession, scraped_product: ScrapedProduct, category
    ) -> Optional[Category]:
        """Первая существующая категория из подсказки парсера, если задача — «Одежда»."""
        attrs = scraped_product.attributes if isinstance(scraped_product.attributes, dict) else {}
        slugs = attrs.get("inditex_category_slugs") or []
        if not slugs:
            return None
        effective = category or session.scraper_config.default_category
        if effective is not None and _resolve_product_type(effective) != "clothing":
            return None
        found = {row.slug: row for row in Category.objects.filter(slug__in=slugs, is_active=True)}
        # Последний slug — корень типа (accessories, jewelry, headwear).
        return next((found[slug] for slug in slugs if slug in found), None) or get_or_create_root_category(slugs[-1])

    def _apply_brand_mapping(
        self, session: ScrapingSession, scraped_product: ScrapedProduct
    ) -> None:
        """
        Устанавливает бренд товара.
        Приоритет:
        1. Бренд конкретной задачи
        2. Магазин одного бренда: scraper_config.default_brand, затем бренд со страницы
        3. Мультибрендовый магазин (is_multibrand): бренд со страницы, затем default_brand
        """
        override_brand = getattr(session, "_override_brand", None)
        config = session.scraper_config
        page_brand = clean_scraped_brand_name(scraped_product.brand)
        if override_brand:
            brand = override_brand
        elif config.is_multibrand and page_brand:
            brand = None
        else:
            brand = config.default_brand

        if brand:
            scraped_product.brand = brand.name
        # Сохраняем сам объект только для явного выбора в задаче. Это позволяет
        # авторитетно заменить бренд существующего товара без повторного поиска по имени.
        scraped_product._brand_override = override_brand
        # Если оба поля пусты, сохраняем бренд, который нашел парсер.

    @staticmethod
    def _apply_authoritative_product_overrides(
        product: Product, scraped_product: ScrapedProduct
    ) -> bool:
        """Apply exact task-selected FK values after normalizer create/update logic."""
        changed_fields = []
        category = getattr(scraped_product, "_category_override", None)
        brand = getattr(scraped_product, "_brand_override", None)
        if category and product.category_id != category.pk and not _category_changes_domain(product, category):
            product.category = category
            changed_fields.append("category")
        if brand and product.brand_id != brand.pk:
            product.brand = brand
            changed_fields.append("brand")
        if changed_fields:
            product.save(update_fields=changed_fields)
            return True
        return False

    def _get_first_image_url(self, media_urls: List[str]) -> Optional[str]:
        for media_url in media_urls or []:
            if self.catalog_normalizer._resolve_media_type(media_url) == "image":
                return media_url
        return media_urls[0] if media_urls else None

    @staticmethod
    def _lcw_canonical_media_url(url: str) -> str:
        canonical = re.sub(r"/mnpadding/\d+/\d+/ffffff/", "/", str(url or ""))
        canonical = re.sub(r"/mnpadding/\d+/\d+/", "/", canonical)
        return canonical

    @staticmethod
    def _lcw_media_resolution_score(url: str) -> int:
        match = re.search(r"/mnpadding/(\d+)/(\d+)/", str(url or ""))
        if not match:
            return 0
        return int(match.group(1)) * int(match.group(2))

    def _collapse_lcw_media_urls(self, urls: List[str]) -> List[str]:
        """Убирает LCW preview/OG-дубли и оставляет самую крупную версию изображения."""
        result: List[str] = []
        index_by_key: Dict[str, int] = {}
        score_by_key: Dict[str, int] = {}

        for raw_url in urls or []:
            if not isinstance(raw_url, str) or not raw_url:
                continue
            parsed = urlparse(raw_url)
            host = (parsed.netloc or "").lower()
            if "img-lcwaikiki.mncdn.com" not in host:
                if raw_url not in result:
                    result.append(raw_url)
                continue

            key = self._lcw_canonical_media_url(raw_url)
            score = self._lcw_media_resolution_score(raw_url)
            if key not in index_by_key:
                index_by_key[key] = len(result)
                score_by_key[key] = score
                result.append(raw_url)
                continue

            if score > score_by_key.get(key, -1):
                result[index_by_key[key]] = raw_url
                score_by_key[key] = score

        return result

    def _download_parsed_media_urls(
        self,
        session: ScrapingSession,
        *,
        source_urls: List[str],
        parser_name: str,
        product_id: str,
        sub_folder: Optional[str],
        reuse_map: Optional[Dict[str, str]] = None,
    ) -> Tuple[List[str], Dict[str, str]]:
        """Скачивает внешние URL в хранилище parsed-медиа (как у основной карточки).

        Возвращает (список URL в порядке обработки, карта исходный_URL → итоговый_URL),
        чтобы синхронизировать attributes (video_url и т.д.) с R2 и не дублировать файлы в main/.

        reuse_map — уже скачанные в этом же проходе нормализации пары исходный→R2: те же URL
        не качаются повторно с другим product_id (иначе дублируется первая картинка у вариантов).
        """
        scraper_config = session.scraper_config
        max_images = session.max_images_per_product or scraper_config.max_images_per_product or 0
        urls = list(source_urls)
        if (parser_name or "").strip().lower() == "lcw":
            urls = self._collapse_lcw_media_urls(urls)
        if max_images:
            urls = urls[:max_images]
        headers = dict(scraper_config.headers or {})
        if scraper_config.user_agent:
            headers.setdefault("User-Agent", scraper_config.user_agent)
        # Фото источника серверу закрыты (Aloparça): при включённом прокси — через него.
        media_proxy_user_agent = (
            getattr(get_parser(scraper_config.parser_class), "MEDIA_PROXY_USER_AGENT", "")
            if getattr(scraper_config, "use_proxy", False)
            else ""
        )
        if media_proxy_user_agent:
            headers.setdefault("User-Agent", media_proxy_user_agent)
        out: List[str] = []
        url_map: Dict[str, str] = {}
        reuse_map = reuse_map or {}
        for index, url in enumerate(urls):
            if not isinstance(url, str) or not url:
                continue
            if url in url_map:
                out.append(url_map[url])
                continue
            if url in reuse_map:
                resolved = reuse_map[url]
                out.append(resolved)
                url_map[url] = resolved
                continue
            parsed = urlparse(url)
            if "/products/parsed/" in parsed.path:
                out.append(url)
                url_map[url] = url
                continue
            r2_url = download_and_optimize_parsed_media(
                url=url,
                parser_name=parser_name,
                product_id=product_id,
                index=index,
                headers=headers or None,
                sub_folder=sub_folder,
                **({"use_proxy": True} if media_proxy_user_agent else {}),
            )
            if r2_url:
                out.append(r2_url)
                url_map[url] = r2_url
        return out, url_map

    @staticmethod
    def _remap_attribute_urls(attributes: dict, url_map: Dict[str, str]) -> None:
        """Подменяет в attributes известные медиа-URL на версии из R2 (после парсерной загрузки)."""
        if not url_map:
            return
        vu = attributes.get("video_url")
        if isinstance(vu, str) and vu in url_map:
            attributes["video_url"] = url_map[vu]
        vus = attributes.get("video_urls")
        if isinstance(vus, list):
            attributes["video_urls"] = [
                url_map.get(x, x) for x in vus if isinstance(x, str)
            ]
        for key in ("main_video_url", "main_media_url"):
            val = attributes.get(key)
            if isinstance(val, str) and val in url_map:
                attributes[key] = url_map[val]

    @staticmethod
    def _reused_copy(scraped_product: ScrapedProduct, url: Any) -> Any:
        """Parsed-URL прошлого прохода, взятый без скачивания → его читаемая копия."""
        return (getattr(scraped_product, "_reused_copies", None) or {}).get(url, url)

    @staticmethod
    def _media_owner_product(scraped_product: ScrapedProduct) -> Optional[Product]:
        """Товар, чьи медиа прошлых проходов берутся до _process_single_product.

        Только единственный товар с этим external_id: его же обновит _process_single_product
        (и как товар API, и как товар парсера). Иначе медиа качаются, как раньше.
        """
        if not scraped_product.external_id:
            return None
        rows = list(Product.objects.filter(external_id=scraped_product.external_id)[:2])
        return rows[0] if len(rows) == 1 else None

    @staticmethod
    def _index_media_manifest(index: Dict[str, Tuple[str, str, str]], manifest: Any) -> None:
        """parser_media_manifest (parsed-URL → читаемая копия) → индекс по отпечатку исходного URL."""
        from apps.catalog.signals import _get_path_from_storage_url

        if not isinstance(manifest, dict):
            return
        for parsed_url, readable_url in manifest.items():
            fingerprint = parsed_media_fingerprint(parsed_url)
            key = _get_path_from_storage_url(str(readable_url or "")) if fingerprint else None
            if key:
                index.setdefault(fingerprint, (parsed_url, readable_url, key))

    def _stored_parser_media(
        self, product: Optional[Product]
    ) -> Tuple[Dict[str, Tuple[str, str, str]], Dict[str, Dict[str, Tuple[str, str, str]]]]:
        """Медиа товара из прошлых проходов по отпечатку исходного URL: (галерея, {цвет: …}).

        Галерея — parser_media_manifest товара, цвета — parser_media_manifest варианта и
        строки, сохранённые сигналом из внешнего URL. Значение: (URL, по которому строку
        узнаёт синхронизация галереи, читаемая копия, ключ хранилища).
        """
        from apps.catalog.signals import is_internal_storage_url

        gallery: Dict[str, Tuple[str, str, str]] = {}
        variants: Dict[str, Dict[str, Tuple[str, str, str]]] = {}
        if product is None:
            return gallery, variants
        if product.product_type == "furniture":
            from apps.catalog.models import FurnitureVariant as variant_model
        else:
            config = self._fashion_model_config(product.product_type)
            variant_model = config["variant_model"] if config else None

        external = product.external_data if isinstance(product.external_data, dict) else {}
        self._index_media_manifest(gallery, external.get("parser_media_manifest"))
        if variant_model is None:
            return gallery, variants
        for variant in variant_model.objects.filter(product__base_product=product).prefetch_related("images"):
            entries = variants.setdefault(str(variant.external_id or ""), {})
            variant_external = variant.external_data if isinstance(variant.external_data, dict) else {}
            self._index_media_manifest(entries, variant_external.get("parser_media_manifest"))
            for row in variant.images.all():
                url = row.image_url or ""
                key = getattr(row.image_file, "name", "") or ""
                if url and key and not is_internal_storage_url(url):
                    entries.setdefault(source_url_fingerprint(url), (url, row.image_file.url, key))
        return gallery, variants

    @staticmethod
    def _stored_media_reuse(
        source_urls: List[str],
        own: Dict[str, Tuple[str, str, str]],
        fallback: Tuple[Dict[str, Tuple[str, str, str]], ...] = (),
    ) -> Tuple[Dict[str, str], Dict[str, str]]:
        """Исходные URL, копия которых на месте → (URL вместо скачивания, читаемая копия).

        Своя запись (галерея товара или этот цвет) отдаёт URL, по которому её узнаёт
        синхронизация галереи; запись другого владельца — читаемую копию.
        """
        from django.core.files.storage import default_storage

        reuse: Dict[str, str] = {}
        copies: Dict[str, str] = {}
        for url in source_urls:
            if not isinstance(url, str) or not url or url in reuse:
                continue
            fingerprint = source_url_fingerprint(url)
            entry = own.get(fingerprint)
            is_own = entry is not None
            if not is_own:
                entry = next((index[fingerprint] for index in fallback if fingerprint in index), None)
            if entry is None:
                continue
            sync_url, readable_url, key = entry
            try:
                if not default_storage.exists(key):
                    continue
            except Exception:
                continue
            reuse[url] = sync_url if is_own else readable_url
            copies[url] = readable_url
        return reuse, copies

    def _normalize_scraped_media(
        self,
        session: ScrapingSession,
        scraped_product: ScrapedProduct,
        product: Optional[Product] = None,
    ) -> None:
        if not isinstance(scraped_product.attributes, dict):
            scraped_product.attributes = dict(scraped_product.attributes or {})
        attributes = scraped_product.attributes

        media_urls = list(scraped_product.images or [])
        video_url = attributes.get("video_url")
        if isinstance(video_url, str) and video_url:
            media_urls.append(video_url)
        video_urls = attributes.get("video_urls")
        if isinstance(video_urls, list):
            media_urls.extend([url for url in video_urls if isinstance(url, str) and url])
        video_posters = attributes.get("video_posters") or attributes.get("video_poster")
        poster_urls = []
        if isinstance(video_posters, list):
            poster_urls.extend([url for url in video_posters if isinstance(url, str) and url])
        elif isinstance(video_posters, str) and video_posters:
            poster_urls.append(video_posters)

        if poster_urls and (video_url or video_urls):
            media_urls = [url for url in media_urls if url not in set(poster_urls)]

        unique_media_urls = []
        seen_urls = set()
        for url in media_urls:
            if not isinstance(url, str) or not url:
                continue
            if url in seen_urls:
                continue
            unique_media_urls.append(url)
            seen_urls.add(url)
        media_urls = unique_media_urls

        # Определяем sub_folder для группировки медиа (Instagram: username)
        sub_folder = attributes.get("username")

        if not sub_folder and scraped_product.category:
            sub_folder = scraped_product.category

        scraper_config = session.scraper_config
        parser_name = scraped_product.source or scraper_config.parser_class

        product_id = scraped_product.external_id or ""
        if not product_id:
            parsed_url = urlparse(scraped_product.url or "")
            last_segment = parsed_url.path.rstrip("/").split("/")[-1]
            if last_segment:
                product_id = last_segment
            else:
                raw_hash = hashlib.md5(
                    (scraped_product.url or scraped_product.name or "").encode("utf-8")
                ).hexdigest()
                product_id = raw_hash[:12]

        # Общая карта исходный_URL→R2: корень карточки и все варианты делят одни файлы при совпадении URL.
        shared_source_to_r2: Dict[str, str] = {}

        # Парсеры, чьё медиа кладётся СРАЗУ в читаемый доменный путь через сигналы
        # авто-скачивания (image_url/video_url остаются внешними → сигнал качает в
        # image_file/video_file по доменному upload_to). Для них parsed-промежуток не
        # нужен — не плодим products/parsed/. Требование: доменные *Image модели парсера
        # подключены к сигналу галереи (BookProductImage и т.п.).
        DIRECT_READABLE_PARSERS = ("ummaland",)
        skip_parsed = any(p in (parser_name or "").lower() for p in DIRECT_READABLE_PARSERS)

        # Медиа, уже сохранённые у товара прошлыми проходами, не качаются заново
        # (HEAD + GET + Pillow + PUT в R2 на каждый проход): parsed-копия к этому
        # моменту перенесена в читаемый путь, и проверка её имени их не находит.
        stored_gallery, stored_variants = self._stored_parser_media(
            product if product is not None else self._media_owner_product(scraped_product)
        )

        if media_urls and not skip_parsed:
            # Корень одежды без своей галереи (фото только у цветов) берёт копии цветов.
            reuse_map, stored_copies = self._stored_media_reuse(
                media_urls, stored_gallery, tuple(stored_variants.values())
            )
            new_images, url_map = self._download_parsed_media_urls(
                session,
                source_urls=media_urls,
                parser_name=parser_name,
                product_id=product_id,
                sub_folder=sub_folder,
                reuse_map=reuse_map,
            )
            scraped_product.images = new_images
            shared_source_to_r2.update(url_map)
            # Другим владельцам — только существующие файлы, не parsed-ключи прошлых проходов.
            shared_source_to_r2.update(stored_copies)
            self._remap_attribute_urls(attributes, url_map)
            # Свой файл прошлого прохода взят по parsed-URL (по нему галерея узнаёт строку),
            # а оригинал после переноса удалён (utils/parsed_originals.py): в главное фото
            # и видео товара пишется читаемая копия (_reused_copy).
            scraped_product._reused_copies = {
                reuse_map[url]: stored_copies[url] for url in reuse_map if url in stored_copies
            }
            for key in ("video_url", "video_urls"):
                value = attributes.get(key)
                if isinstance(value, str):
                    attributes[key] = self._reused_copy(scraped_product, value)
                elif isinstance(value, list):
                    attributes[key] = [self._reused_copy(scraped_product, x) for x in value]

        # Медиа цветовых вариантов: IKEA (furniture_variants — отдельные sprCode под одной
        # карточкой мебели) и одежда/обувь (fashion_variants — LCW, FLO, Zara, Bershka,
        # Pull&Bear, Massimo Dutti). Тот же лимит, оптимизация и общая карта URL, что у
        # корневой галереи; иначе внешние URL цветов синхронно качал pre_save-сигнал.
        for variants_key in ("furniture_variants", "fashion_variants"):
            variants = attributes.get(variants_key)
            if not isinstance(variants, list):
                continue
            for spec in variants:
                if not isinstance(spec, dict):
                    continue
                vid = str(spec.get("external_id") or product_id).strip() or product_id
                raw_imgs = spec.get("images") or []
                if not raw_imgs:
                    continue
                own_reuse, stored_copies = self._stored_media_reuse(
                    list(raw_imgs), stored_variants.get(vid, {})
                )
                variant_images, variant_map = self._download_parsed_media_urls(
                    session,
                    source_urls=list(raw_imgs),
                    parser_name=parser_name,
                    product_id=vid,
                    sub_folder=sub_folder,
                    reuse_map={**shared_source_to_r2, **own_reuse},
                )
                spec["images"] = variant_images
                shared_source_to_r2.update(variant_map)
                shared_source_to_r2.update(stored_copies)

    def _process_single_product(
        self, session: ScrapingSession, scraped_product: ScrapedProduct
    ) -> Tuple[str, Optional[Product]]:
        """Обрабатывает один товар."""
        # Проверяем, есть ли товар с таким external_id из API
        api_product = Product.objects.filter(
            external_id=scraped_product.external_id, external_data__source="api"  # Только из API
        ).first()

        if api_product:
            # Товар уже есть из API - пропускаем или обновляем дополнительные данные
            return self._handle_api_conflict(session, scraped_product, api_product)

        # Для парсеров (не API) тоже привязываемся по external_id, если он уже есть
        if scraped_product.external_id:
            existing_by_external_id = Product.objects.filter(
                external_id=scraped_product.external_id
            ).first()

            if not existing_by_external_id:
                from apps.catalog.models import FurnitureVariant
                variant = FurnitureVariant.objects.filter(
                    external_id=scraped_product.external_id
                ).select_related('product__base_product').first()
                if variant and variant.product and variant.product.base_product:
                    existing_by_external_id = variant.product.base_product

            if not existing_by_external_id:
                existing_by_external_id = self._find_product_by_fashion_variants(scraped_product)
                if existing_by_external_id is not None:
                    # Группа пришла с другим составом цветов: объединяем, а не
                    # снимаем цвета, которых нет в этой выдаче.
                    existing_by_external_id._fashion_variant_owner_match = True

            if existing_by_external_id:
                return self._update_existing_product(
                    session,
                    scraped_product,
                    existing_by_external_id,
                )

        existing_by_source_url = self._find_existing_product_by_source_url(
            scraped_product
        )
        if existing_by_source_url:
            return self._update_existing_product(
                session,
                scraped_product,
                existing_by_source_url,
                source_identity_match=True,
            )

        existing_by_ilacfiyati_url = self._find_ilacfiyati_medicine_product_by_source_url(scraped_product)
        if existing_by_ilacfiyati_url:
            return self._update_existing_product(
                session,
                scraped_product,
                existing_by_ilacfiyati_url,
            )

        legacy_ilacfiyati_product = self._find_legacy_ilacfiyati_medicine_product(scraped_product)
        if legacy_ilacfiyati_product:
            return self._update_existing_product(
                session,
                scraped_product,
                legacy_ilacfiyati_product,
            )

        # Проверяем дубликаты по названию и бренду
        similar_products = Product.objects.filter(
            name__iexact=scraped_product.name, brand__name__iexact=scraped_product.brand
        )[
            :5
        ]  # Ограничиваем поиск

        for similar_product in similar_products:
            similarity = self._calculate_product_similarity(scraped_product, similar_product)
            if similarity > 0.8:  # 80% похожести
                # Если external_id точно разные, значит это РАЗНЫЕ товары с одинаковым именем. Не сливаем.
                if scraped_product.external_id and similar_product.external_id and scraped_product.external_id != similar_product.external_id:
                    continue
                # Обновляем существующий товар
                return self._update_existing_product(
                    session,
                    scraped_product,
                    similar_product,
                )

        if self._is_ilacfiyati(scraped_product) and getattr(scraped_product, "source_inactive", False):
            # Снятый препарат («İlaç Durumu: Pasif»; часто старая страница «…-2» со старым
            # штрихкодом) новым товаром не заводим — как строку PASİF в «Только изменения».
            # До переноса адреса: снятая страница не должна забрать адрес показанного товара.
            scraped_product._medicine_import_skip_reason = "снят у источника (İlaç Durumu: Pasif), новый товар не заводим"
            return "skipped", None

        moved_product = self._find_ilacfiyati_moved_page(scraped_product)
        if moved_product is not None:
            return self._move_ilacfiyati_page(session, scraped_product, moved_product)

        twin_decisions = self._ilacfiyati_twin_decisions(scraped_product)
        for decision in twin_decisions:
            if decision.page.pk is None and decision.action == ilacfiyati_twins.HIDE:
                scraped_product._medicine_import_skip_reason = (
                    f"вторая страница препарата, на сайте товар {decision.keep.pk}: {decision.reason}"
                )
                # Режим «Только изменения» не открывает её снова, пока строка списка та же.
                scraped_product._ilacfiyati_twin_skipped = True
                return "skipped", None

        # Создаем новый товар
        action, product = self._create_new_product(session, scraped_product)
        if product is None:
            return action, product
        for decision in twin_decisions:
            if decision.page.pk is not None and decision.keep.pk is not None:
                continue  # пара уже сохранённых товаров — её покажет команда
            if decision.action == ilacfiyati_twins.REVIEW:
                other = decision.keep if decision.page.pk is None else decision.page
                scraped_product._ilacfiyati_twin_review = (
                    f"; на проверку: тот же штрихкод у товара {other.pk} — {decision.reason}"
                )
                self.logger.warning(
                    "IlacFiyati: %s и товар %s со штрихкодом %s не объединены: %s",
                    scraped_product.url, other.pk, scraped_product.barcode, decision.reason,
                )
            elif decision.keep.pk is None:
                # Новая страница с ценой заменяет показанную без цены.
                ilacfiyati_twins.hide_twin(decision.page.product, product)
        return action, product

    @staticmethod
    def _is_ilacfiyati(scraped_product: ScrapedProduct) -> bool:
        return str(scraped_product.source or "").strip().lower() == "ilacfiyati"

    def _find_ilacfiyati_moved_page(self, scraped_product: ScrapedProduct) -> Optional[Product]:
        """Показанное лекарство с тем же настоящим штрихкодом и тем же названием в источнике.

        Настоящий штрихкод (не служебный «1111111…») — одна упаковка: новая страница с ним —
        тот же товар, которому источник сменил адрес. Служебный номер разбирает правило
        близнецов (ilacfiyati_twins), расхождение в названии — тоже оно («на проверку»).
        """
        if not self._is_ilacfiyati(scraped_product):
            return None
        barcode = str(scraped_product.barcode or "").strip()
        if not ilacfiyati_duplicates.is_real_barcode(barcode):
            return None
        new_page = ilacfiyati_twins.page_from_scraped(scraped_product)
        new_currency = str(scraped_product.currency or "")
        for product in ilacfiyati_twins.active_twins(barcode):
            page = ilacfiyati_twins.page_from_product(product)
            if ilacfiyati_twins.mismatch_reason(page, new_page):
                continue
            if page.has_price != new_page.has_price or (page.has_price and (page.price, product.currency or "") != (
                new_page.price, new_currency or product.currency or "",
            )):
                # Другая цена (или у одной её нет) — возможно, другая упаковка или страница TEB
                # «0,00 TL»: решает правило близнецов, иначе товар с ценой стал бы «по запросу».
                continue
            if _ilacfiyati_canonical_url(scraped_product.url) in self._ilacfiyati_previous_urls(product):
                # С этого адреса товар уже переехал, а страница снова открылась — живы обе:
                # адрес назад не переносим (иначе он прыгал бы между страницами).
                continue
            return product
        return None

    @staticmethod
    def _ilacfiyati_previous_urls(product: Product) -> list:
        external = product.external_data if isinstance(product.external_data, dict) else {}
        previous = external.get(ILACFIYATI_PREVIOUS_URLS_KEY)
        return [_ilacfiyati_canonical_url(url) for url in previous] if isinstance(previous, list) else []

    def _move_ilacfiyati_page(self, session, scraped_product: ScrapedProduct, product: Product):
        """Перенос товара на новый адрес той же страницы источника и обновление по ней."""
        from apps.catalog.models import ProductSourceOffer

        with transaction.atomic():
            # Свежая строка под блокировкой: снимок из поиска мог устареть (товар скрыли,
            # записали пометку) — перенос не затирает чужую запись и не трогает скрытый товар.
            product = Product.objects.select_for_update().get(pk=product.pk)
            if not product.is_active:
                scraped_product._medicine_import_skip_reason = (
                    f"товар {product.pk} с тем же штрихкодом скрыт во время обработки — решит следующий проход"
                )
                return "skipped", None
            old_external_id = str(product.external_id or "")
            new_url = _ilacfiyati_canonical_url(scraped_product.url)
            previous = [url for url in self._ilacfiyati_previous_urls(product) if url != new_url]
            old_url = _ilacfiyati_canonical_url(product.external_url)
            if old_url and old_url not in previous:
                previous.append(old_url)
            external = dict(product.external_data) if isinstance(product.external_data, dict) else {}
            external[ILACFIYATI_PREVIOUS_URLS_KEY] = previous[-5:]
            # Обновление перечитывает товар из БД — новый адрес пишем в обе записи заранее.
            Product.objects.filter(pk=product.pk).update(
                external_id=scraped_product.external_id, external_data=external,
            )
            MedicineProduct.objects.filter(base_product_id=product.pk).update(
                external_id=scraped_product.external_id,
            )
            # Предложение старого адреса больше не действует (новое запишет этот же проход).
            ProductSourceOffer.objects.filter(
                product_id=product.pk, external_product_id=old_external_id, is_active=True,
            ).update(is_active=False)
            product.external_id = scraped_product.external_id
            product.external_data = external
            action, updated = self._update_existing_product(
                session, scraped_product, product, source_identity_match=True,
            )
            if getattr(scraped_product, "_medicine_import_skip_reason", None):
                transaction.set_rollback(True)  # обновление отказало — адрес не переносим
        return action, updated

    def _ilacfiyati_twin_decisions(self, scraped_product: ScrapedProduct) -> list:
        """Решения по новой странице ilacfiyati и показанным товарам с тем же штрихкодом."""
        if not self._is_ilacfiyati(scraped_product):
            return []
        twins = ilacfiyati_twins.active_twins(scraped_product.barcode)
        if not twins:
            return []
        return ilacfiyati_twins.decide_group(
            [ilacfiyati_twins.page_from_product(product) for product in twins]
            + [ilacfiyati_twins.page_from_scraped(scraped_product)]
        )

    def _find_existing_product_by_source_url(
        self,
        scraped_product: ScrapedProduct,
    ) -> Optional[Product]:
        """Точный URL того же парсера — стабильный fallback внешнего ID.

        Некоторые источники меняют ID группы вариантов, хотя URL карточки
        остаётся прежним. Матч ограничен тем же source; если старых строк уже
        несколько, используем самую раннюю как стабильную каноническую запись,
        но ничего автоматически не удаляем.
        """
        source_url = str(scraped_product.url or "").strip()
        source = str(scraped_product.source or "").strip()
        if not source_url or not source:
            return None

        return (
            Product.objects.filter(
                external_url=source_url,
                external_data__source=source,
            )
            .order_by("pk")
            .first()
        )

    def _find_ilacfiyati_medicine_product_by_source_url(
        self, scraped_product: ScrapedProduct
    ) -> Optional[Product]:
        """Находит medicine-заглушку по исходному ilacfiyati URL, даже если external_id пустой."""
        if scraped_product.source != "ilacfiyati" or not scraped_product.external_id:
            return None
        source_slug = str(scraped_product.external_id or "").strip()
        if not source_slug:
            return None
        url_marker = f"/ilaclar/{source_slug}"
        return Product.objects.filter(
            product_type="medicines",
            external_url__regex=_ilacfiyati_page_regex(url_marker),
        ).first()

    def _find_legacy_ilacfiyati_medicine_product(
        self, scraped_product: ScrapedProduct
    ) -> Optional[Product]:
        """Находит старую medicine-запись, если раньше external_id был slug вкладки."""
        if scraped_product.source != "ilacfiyati" or not scraped_product.external_id:
            return None
        source_slug = str(scraped_product.external_id or "").strip()
        if source_slug:
            url_marker = f"/ilaclar/{source_slug}"
            by_source_url = Product.objects.filter(
                product_type="medicines",
                external_id__in=self.ILACFIYATI_DETAIL_TAB_EXTERNAL_IDS,
                external_url__regex=_ilacfiyati_page_regex(url_marker),
            ).first()
            if by_source_url:
                return by_source_url

        if not scraped_product.name:
            return None
        return Product.objects.filter(
            product_type="medicines",
            name__iexact=scraped_product.name,
            external_id__in=self.ILACFIYATI_DETAIL_TAB_EXTERNAL_IDS,
        ).first()

    def _handle_api_conflict(
        self,
        session: ScrapingSession,
        scraped_product: ScrapedProduct,
        api_product: Product,
    ) -> Tuple[str, Product]:
        """Обрабатывает конфликт с товаром из API."""
        # API данные имеют приоритет, но можем обновить дополнительную информацию
        updated = False

        # Обновляем изображения, если их нет
        if not api_product.main_image and scraped_product.images:
            main_image_url = self._get_first_image_url(scraped_product.images)
            if main_image_url:
                api_product.main_image = main_image_url
                updated = True

        # Обновляем описание, если его нет
        if not api_product.description and scraped_product.description:
            api_product.description = scraped_product.description
            updated = True

        # Добавляем информацию о парсере в external_data
        if not isinstance(api_product.external_data, dict):
            api_product.external_data = {}
        if "scraped_sources" not in api_product.external_data:
            api_product.external_data["scraped_sources"] = []

        source_info = {
            "source": scraped_product.source,
            "url": scraped_product.url,
            "last_seen": timezone.now().isoformat(),
        }

        if source_info not in api_product.external_data["scraped_sources"]:
            api_product.external_data["scraped_sources"].append(source_info)
            updated = True

        if updated:
            api_product.save()

        # API остаётся приоритетным источником полей карточки, но явные связи
        # Eşdeğeri/SGK Eşdeğeri относятся к отдельной сущности и не должны теряться.
        if api_product.product_type == "medicines" and self._has_medicine_analog_work(scraped_product):
            self._process_medicine_analogs(api_product, scraped_product, session)

        return ("updated" if updated else "skipped"), api_product

    def _calculate_product_similarity(
        self, scraped_product: ScrapedProduct, existing_product: Product
    ) -> float:
        """Вычисляет похожесть товаров."""
        if (
            scraped_product.external_id 
            and existing_product.external_id 
            and scraped_product.external_id != existing_product.external_id
        ):
            # Если внешние ID присутствуют и различаются - это разные товары
            return 0.0

        score = 0.0

        # Сравниваем названия
        if scraped_product.name.lower() == existing_product.name.lower():
            score += 0.4
        elif scraped_product.name.lower() in existing_product.name.lower():
            score += 0.2

        # Сравниваем бренды
        if (
            scraped_product.brand
            and existing_product.brand
            and scraped_product.brand.lower() == existing_product.brand.name.lower()
        ):
            score += 0.3

        # Сравниваем цены (если есть)
        if (
            scraped_product.price
            and existing_product.price
            and abs(float(scraped_product.price) - float(existing_product.price)) < 100
        ):
            score += 0.2

        # Сравниваем категории
        if (
            scraped_product.category
            and existing_product.category
            and scraped_product.category.lower() in existing_product.category.name.lower()
        ):
            score += 0.1

        return score

    def _get_furniture_product(self, product: Product) -> "FurnitureProduct":
        """Находит или создаёт FurnitureProduct для Product с product_type='furniture'."""
        from apps.catalog.models import FurnitureProduct
        item = getattr(product, "furniture_item", None)
        if item:
            return item
            
        # Создаём FurnitureProduct, привязанный к shadow Product
        from django.utils.text import slugify
        import uuid

        base_slug = product.slug or slugify(product.name)
        slug = f"furn-{base_slug}"
        if len(slug) > 490:
            slug = slug[:490]
        
        i = 2
        while FurnitureProduct.objects.filter(slug=slug).exists():
            suffix = f"-{i}"
            slug = f"{slug[:500-len(suffix)]}{suffix}"
            i += 1
            
        # Базовые поля от Product
        item = FurnitureProduct(
            base_product=product,
            name=product.name,
            slug=slug,
            description=product.description or "",
            gender=getattr(product, "gender", None) or "",
            category=product.category,
            brand=product.brand,
            price=product.price,
            currency=product.currency or "RUB",
            old_price=product.old_price,
            external_id=product.external_id or "",
            external_url=product.external_url or "",
            external_data=product.external_data or {},
            is_active=product.is_active,
            is_available=product.is_available,
            main_image=product.main_image or "",
            video_url=product.video_url or "",
        )
        item.save()
        # Обновляем кеш
        product.furniture_item = item
        return item

    def _get_perfumery_product(self, product: Product):
        return self._get_or_create_domain_product(
            product,
            cache_attr="perfumery_item",
            model_path="apps.catalog.models.PerfumeryProduct",
            slug_prefix="perfumery",
        )

    def _get_accessory_product(self, product: Product):
        return self._get_or_create_domain_product(
            product,
            cache_attr="accessory_item",
            model_path="apps.catalog.models.AccessoryProduct",
            slug_prefix="accessory",
        )

    def _get_or_create_domain_product(
        self,
        product: Product,
        *,
        cache_attr: str,
        model_path: str,
        slug_prefix: str,
    ):
        item = getattr(product, cache_attr, None)
        if item:
            return item

        module_path, class_name = model_path.rsplit(".", 1)
        module = __import__(module_path, fromlist=[class_name])
        DomainModel = getattr(module, class_name)

        from django.utils.text import slugify

        base_slug = product.slug or slugify(product.name)
        slug = f"{slug_prefix}-{base_slug}"
        if len(slug) > 490:
            slug = slug[:490]

        i = 2
        while DomainModel.objects.filter(slug=slug).exists():
            suffix = f"-{i}"
            slug = f"{slug[:500-len(suffix)]}{suffix}"
            i += 1

        item = DomainModel(
            base_product=product,
            name=product.name,
            slug=slug,
            description=product.description or "",
            gender=getattr(product, "gender", None) or "",
            category=product.category,
            brand=product.brand,
            price=product.price,
            currency=product.currency or "RUB",
            old_price=product.old_price,
            external_id=product.external_id or "",
            external_url=product.external_url or "",
            external_data=product.external_data or {},
            is_active=product.is_active,
            is_available=product.is_available,
            main_image=product.main_image or "",
            video_url=product.video_url or "",
        )
        if hasattr(item, "stock_quantity"):
            item.stock_quantity = product.stock_quantity
        item.save()
        setattr(product, cache_attr, item)
        return item

    def _get_clothing_product(self, product: Product):
        return self._get_or_create_domain_product(
            product,
            cache_attr="clothing_item",
            model_path="apps.catalog.models.ClothingProduct",
            slug_prefix="clothing",
        )

    def _get_shoe_product(self, product: Product):
        return self._get_or_create_domain_product(
            product,
            cache_attr="shoe_item",
            model_path="apps.catalog.models.ShoeProduct",
            slug_prefix="shoe",
        )

    def _get_headwear_product(self, product: Product):
        return self._get_or_create_domain_product(
            product,
            cache_attr="headwear_item",
            model_path="apps.catalog.models.HeadwearProduct",
            slug_prefix="headwear",
        )

    def _get_underwear_product(self, product: Product):
        return self._get_or_create_domain_product(
            product,
            cache_attr="underwear_item",
            model_path="apps.catalog.models.UnderwearProduct",
            slug_prefix="underwear",
        )

    def _get_islamic_clothing_product(self, product: Product):
        return self._get_or_create_domain_product(
            product,
            cache_attr="islamic_clothing_item",
            model_path="apps.catalog.models.IslamicClothingProduct",
            slug_prefix="islamic-clothing",
        )

    def _safe_decimal(self, val: Any) -> Optional[Decimal]:
        if val is None:
            return None
        try:
            return Decimal(str(val))
        except (InvalidOperation, TypeError, ValueError):
            return None

    @staticmethod
    def _media_storage_key(value: Any) -> str:
        """Return an R2/storage key for parser-owned media URLs and FileFields."""
        raw = str(getattr(value, "name", value) or "").strip()
        if not raw:
            return ""
        path = urlparse(raw).path or raw
        marker = "products/"
        pos = path.find(marker)
        return path[pos:].lstrip("/") if pos >= 0 else ""

    def _storage_digest(self, key: str) -> str:
        if not key:
            return ""
        cache = getattr(self, "_media_digest_cache", None)
        if cache is None:
            cache = self._media_digest_cache = {}
        if key in cache:
            return cache[key]
        try:
            from django.core.files.storage import default_storage

            digest = hashlib.sha256()
            with default_storage.open(key, "rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    digest.update(chunk)
            cache[key] = digest.hexdigest()
        except Exception:
            cache[key] = ""
        return cache[key]

    def _same_parser_media(self, existing_image: Any, incoming_url: str) -> bool:
        """Match parsed and readable copies even though their URLs are different."""
        from apps.catalog.signals import is_internal_storage_url

        existing_url = getattr(existing_image, "image_url", "") or ""
        if existing_url == incoming_url:
            return True
        # Строка, сохранённая сигналом из внешнего URL (галереи цветов одежды до общего
        # конвейера), и parsed-копия того же URL: имя parsed-файла хранит его отпечаток.
        fingerprint = parsed_media_fingerprint(incoming_url)
        if (
            fingerprint
            and existing_url
            and getattr(getattr(existing_image, "image_file", None), "name", "")
            and not is_internal_storage_url(existing_url)
            and source_url_fingerprint(existing_url) == fingerprint
        ):
            return True
        incoming_key = self._media_storage_key(incoming_url)
        existing_key = self._media_storage_key(getattr(existing_image, "image_file", None))
        if not existing_key:
            existing_key = self._media_storage_key(getattr(existing_image, "image_url", ""))
        incoming_digest = self._storage_digest(incoming_key)
        return bool(incoming_digest and incoming_digest == self._storage_digest(existing_key))

    @staticmethod
    def _stored_variant_copy(manifest: Dict[str, Any], url: str) -> str:
        """Читаемая копия parsed-URL из parser_media_manifest цвета, если файл на месте."""
        from django.core.files.storage import default_storage

        from apps.catalog.signals import _get_path_from_storage_url

        readable_url = str(manifest.get(url) or "")
        key = _get_path_from_storage_url(readable_url) if readable_url else None
        if not key:
            return url
        try:
            return readable_url if default_storage.exists(key) else url
        except Exception:
            return url

    @staticmethod
    def _remember_variant_media(variant: Any, image_urls: List[str], rows: List[Any]) -> None:
        """parser_media_manifest цвета: parsed-URL → читаемая копия, как у товара в
        CatalogNormalizer._normalize_product_images; следующий проход берёт её без скачивания."""
        from apps.catalog.signals import is_internal_storage_url

        manifest = {}
        for url, row in zip(image_urls, rows):
            stored = getattr(row, "image_url", "") or ""
            if (
                parsed_media_fingerprint(url)
                and "/products/parsed/" not in stored
                and is_internal_storage_url(stored)
            ):
                manifest[url] = stored
        external = dict(variant.external_data) if isinstance(variant.external_data, dict) else {}
        if (external.get("parser_media_manifest") or {}) == manifest:
            return
        if manifest:
            external["parser_media_manifest"] = manifest
        else:
            external.pop("parser_media_manifest", None)
        # Служебная запись: без сигналов save() и без признака «товар изменился».
        variant.__class__.objects.filter(pk=variant.pk).update(external_data=external)
        variant.external_data = external

    def _sync_variant_images(
        self,
        *,
        variant: Any,
        image_model: Any,
        image_urls: List[str],
        product_name: str,
        color: str,
    ) -> Tuple[bool, str]:
        """Synchronize a variant gallery without recreating identical media rows."""
        external = variant.external_data if isinstance(variant.external_data, dict) else {}
        manifest = external.get("parser_media_manifest")
        manifest = manifest if isinstance(manifest, dict) else {}
        # parsed-URL прошлого прохода (взят без скачивания) → читаемая копия этого цвета.
        resolved_urls = [self._stored_variant_copy(manifest, url) for url in image_urls]
        existing = list(variant.images.all().order_by("sort_order", "id"))
        same_media = len(existing) == len(resolved_urls) and all(
            self._same_parser_media(row, url)
            for row, url in zip(existing, resolved_urls)
        )
        changed = False

        if same_media:
            for index, row in enumerate(existing):
                desired = {
                    "alt_text": build_image_alt_text(product_name, index=index, color=color),
                    "sort_order": index,
                    "is_main": index == 0,
                }
                updates = {
                    field: value
                    for field, value in desired.items()
                    if hasattr(row, field) and getattr(row, field) != value
                }
                if updates:
                    row.__class__.objects.filter(pk=row.pk).update(**updates)
                    for field, value in updates.items():
                        setattr(row, field, value)
                    changed = True
            first_url = (
                (getattr(existing[0], "image_url", "") if existing else "")
                or (getattr(getattr(existing[0], "image_file", None), "url", "") if existing else "")
            )
            self._remember_variant_media(variant, image_urls, existing)
            return changed, first_url

        # Новые строки — до удаления старых: post_delete удаляет файл без ссылок,
        # а новые строки могут ссылаться на ту же читаемую копию.
        # Строка, сохранённая сигналом из внешнего URL, приходит с тем же URL
        # (_stored_media_reuse): её файл переходит новой строке. Без этого pre_save
        # качал файл заново, а при отказе источника (403, таймаут) строка оставалась
        # со ссылкой на сайт продавца без своей копии.
        stored_files = {
            row.image_url: row.image_file.name
            for row in existing
            if row.image_url and getattr(row.image_file, "name", "")
        }
        saved_images = []
        for index, url in enumerate(resolved_urls):
            image = image_model(
                variant=variant,
                image_url=url,
                image_file=stored_files.get(url),
                alt_text=build_image_alt_text(product_name, index=index, color=color),
                sort_order=index,
                is_main=index == 0,
            )
            image.save()
            saved_images.append(image)
        variant.images.filter(pk__in=[row.pk for row in existing]).delete()
        self._remember_variant_media(variant, image_urls, saved_images)
        first_url = (
            (getattr(saved_images[0], "image_url", "") if saved_images else "")
            or (getattr(getattr(saved_images[0], "image_file", None), "url", "") if saved_images else "")
            or (image_urls[0] if image_urls else "")
        )
        return True, first_url

    def _sync_furniture_color_variants(
        self, furniture_product: "FurnitureProduct", product: Product, variants: List[Dict[str, Any]]
    ) -> bool:
        """Создаёт/обновляет FurnitureVariant (цвета) под одной карточкой мебели — как при ручном вводе."""
        from apps.ai.services.ownership import has_applied_ai_content
        from apps.catalog.models import FurnitureProductImage, FurnitureVariant, FurnitureVariantImage

        changed = False
        # Как у одежды: название варианта товара с AI-результатом не перетираем.
        keep_variant_names = has_applied_ai_content(product)
        for spec in variants:
            if not isinstance(spec, dict):
                continue
            ext = str(spec.get("external_id") or "").strip()
            if not ext:
                continue
            avail = bool(spec.get("is_available", True))
            raw_sq = spec.get("stock_quantity")
            if raw_sq is not None:
                try:
                    v_stock = int(raw_sq)
                except (TypeError, ValueError):
                    v_stock = DEFAULT_ASSUMED_STOCK_QUANTITY if avail else 0
            else:
                v_stock = DEFAULT_ASSUMED_STOCK_QUANTITY if avail else 0

            price_dec = self._safe_decimal(spec.get("price"))
            raw_color = (spec.get("color") or "").strip()
            if not raw_color:
                from apps.catalog.services.ikea_service import extract_ikea_color_from_variant_info

                raw_color = extract_ikea_color_from_variant_info(spec.get("variant_info"))
            defaults = {
                "name": (spec.get("display_name") or furniture_product.name or "")[:500],
                "color": raw_color[:50],
                "sku": ext[:100],
                "price": price_dec,
                "currency": (spec.get("currency") or furniture_product.currency or "TRY")[:5],
                "external_url": (spec.get("external_url") or "")[:2000],
                "sort_order": int(spec.get("sort_order") or 0),
                "stock_quantity": v_stock,
                "is_available": bool(avail and v_stock > 0),
                "is_active": True,
            }

            variant, created = FurnitureVariant.objects.get_or_create(
                product=furniture_product,
                external_id=ext,
                defaults=defaults,
            )
            if not created:
                variant_dirty = False
                for field in (
                    "name",
                    "color",
                    "sku",
                    "price",
                    "currency",
                    "external_url",
                    "sort_order",
                    "is_available",
                    "stock_quantity",
                    "is_active",
                ):
                    if keep_variant_names and field == "name" and variant.name:
                        continue
                    nv = defaults.get(field)
                    if nv is not None and getattr(variant, field) != nv:
                        setattr(variant, field, nv)
                        changed = True
                        variant_dirty = True
                if variant_dirty:
                    variant.save()

            imgs = [u for u in (spec.get("images") or []) if isinstance(u, str) and u]
            if imgs:
                images_changed, main_image_url = self._sync_variant_images(
                    variant=variant,
                    image_model=FurnitureVariantImage,
                    image_urls=imgs,
                    product_name=variant.name or furniture_product.name or product.name or "",
                    color=raw_color,
                )
                if variant.main_image != main_image_url:
                    variant.main_image = main_image_url
                    # Полный save(): pre_save может заполнить main_image_file.
                    variant.save()
                    changed = True
                changed = changed or images_changed

            existing_external = (
                dict(variant.external_data) if isinstance(variant.external_data, dict) else {}
            )
            next_external = dict(existing_external)
            source_parser = str((product.external_data or {}).get("source") or "").strip()
            if source_parser:
                next_external["source_parser"] = source_parser
            next_external["source_offer_product_id"] = product.pk
            next_external["source_offer_variant_key"] = ext
            vinfo = spec.get("variant_info")
            if vinfo is not None:
                next_external["ikea_variant_info"] = vinfo
            if next_external != existing_external:
                variant.external_data = next_external
                variant.save(update_fields=["external_data"])
                changed = True

            changed = changed or created

        # Дубликат галереи на товаре: убираем строки с теми же URL, что уже на вариантах (в т.ч. без /products/parsed/).
        qs = furniture_product.variants.filter(is_active=True)
        variant_urls = set()
        for v in qs:
            for u in v.images.values_list("image_url", flat=True):
                s = (u or "").strip()
                if s:
                    variant_urls.add(s)
        n_rm = 0
        if variant_urls:
            n_rm, _ = FurnitureProductImage.objects.filter(
                product=furniture_product,
                image_url__in=list(variant_urls),
            ).delete()
        elif any(v.images.exists() for v in qs):
            n_rm, _ = FurnitureProductImage.objects.filter(
                product=furniture_product,
                image_url__contains="/products/parsed/",
            ).delete()
        if n_rm:
            changed = True

        default_v = qs.order_by("sort_order", "id").first()
        if default_v:
            if furniture_product.price != default_v.price:
                furniture_product.price = default_v.price
                changed = True
            if (default_v.currency or "") and furniture_product.currency != default_v.currency:
                furniture_product.currency = default_v.currency
                changed = True
            if default_v.main_image and furniture_product.main_image != default_v.main_image:
                furniture_product.main_image = default_v.main_image
                changed = True

        any_avail = qs.filter(is_available=True).exists()
        total_stock = sum((v.stock_quantity or 0) for v in qs if v.stock_quantity)
        if furniture_product.is_available != any_avail:
            furniture_product.is_available = any_avail
            changed = True
        new_sq = DEFAULT_ASSUMED_STOCK_QUANTITY if any_avail else (total_stock if total_stock > 0 else None)
        if default_v and new_sq is None and default_v.stock_quantity:
            new_sq = default_v.stock_quantity
        if furniture_product.stock_quantity != new_sq:
            furniture_product.stock_quantity = new_sq
            changed = True

        if changed:
            furniture_product.save()
        product_dirty = False
        if product.price != furniture_product.price:
            product.price = furniture_product.price
            product_dirty = True
        if product.currency != furniture_product.currency:
            product.currency = furniture_product.currency
            product_dirty = True
        if product.is_available != furniture_product.is_available:
            product.is_available = furniture_product.is_available
            product_dirty = True
        if product.stock_quantity != furniture_product.stock_quantity:
            product.stock_quantity = furniture_product.stock_quantity
            product_dirty = True
        if furniture_product.main_image and product.main_image != furniture_product.main_image:
            product.main_image = furniture_product.main_image
            product_dirty = True
        if product_dirty:
            product.save()
        return changed or product_dirty

    def _fashion_model_config(self, product_type: str) -> Optional[Dict[str, Any]]:
        from apps.catalog import models as catalog_models

        configs = {
            "clothing": {
                "getter": self._get_clothing_product,
                "variant_model": catalog_models.ClothingVariant,
                "variant_image_model": catalog_models.ClothingVariantImage,
                "variant_size_model": catalog_models.ClothingVariantSize,
                "product_size_model": catalog_models.ClothingProductSize,
            },
            "shoes": {
                "getter": self._get_shoe_product,
                "variant_model": catalog_models.ShoeVariant,
                "variant_image_model": catalog_models.ShoeVariantImage,
                "variant_size_model": catalog_models.ShoeVariantSize,
                "product_size_model": catalog_models.ShoeProductSize,
            },
            "headwear": {
                "getter": self._get_headwear_product,
                "variant_model": catalog_models.HeadwearVariant,
                "variant_image_model": catalog_models.HeadwearVariantImage,
                "variant_size_model": catalog_models.HeadwearVariantSize,
                "product_size_model": catalog_models.HeadwearProductSize,
            },
            "underwear": {
                "getter": self._get_underwear_product,
                "variant_model": catalog_models.UnderwearVariant,
                "variant_image_model": catalog_models.UnderwearVariantImage,
                "variant_size_model": catalog_models.UnderwearVariantSize,
                "product_size_model": catalog_models.UnderwearProductSize,
            },
            "islamic_clothing": {
                "getter": self._get_islamic_clothing_product,
                "variant_model": catalog_models.IslamicClothingVariant,
                "variant_image_model": catalog_models.IslamicClothingVariantImage,
                "variant_size_model": catalog_models.IslamicClothingVariantSize,
                "product_size_model": catalog_models.IslamicClothingProductSize,
            },
        }
        return configs.get(product_type)

    FASHION_VARIANT_PRODUCT_TYPES = ("clothing", "shoes", "headwear", "underwear", "islamic_clothing")

    def _find_product_by_fashion_variants(self, scraped_product: ScrapedProduct) -> Optional[Product]:
        """Товар, которому уже принадлежит цвет из пришедшей группы.

        id группы LCW/FLO — минимальный id цвета: он меняется, когда цвет
        пропадает или страницы цветов ссылаются друг на друга несимметрично
        (живой листинг LCW 20.10). id цвета стабилен — по нему находим уже
        сохранённую карточку вместо создания дубля.
        """
        from django.db.models import Count

        attrs = scraped_product.attributes if isinstance(scraped_product.attributes, dict) else {}
        variant_ids = [
            str(row.get("external_id") or "").strip()
            for row in attrs.get("fashion_variants") or []
            if isinstance(row, dict)
        ]
        variant_ids = [value for value in variant_ids if value]
        if not variant_ids:
            return None
        for product_type in self.FASHION_VARIANT_PRODUCT_TYPES:
            variant_model = self._fashion_model_config(product_type)["variant_model"]
            owner = (
                variant_model.objects.filter(
                    external_id__in=variant_ids, product__base_product__isnull=False,
                )
                .values("product__base_product_id")
                .annotate(colors=Count("id"))
                .order_by("-colors", "product__base_product_id")
                .first()
            )
            if owner:
                return Product.objects.filter(pk=owner["product__base_product_id"]).first()
        return None

    def _normalize_variant_sizes_payload(self, raw_sizes: Any) -> List[Dict[str, Any]]:
        normalized: List[Dict[str, Any]] = []
        if not raw_sizes:
            return normalized

        for idx, raw in enumerate(raw_sizes):
            if isinstance(raw, dict):
                size_value = str(raw.get("size") or "").strip()
                if not size_value:
                    continue
                normalized.append(
                    {
                        "size": size_value[:50],
                        "is_available": bool(raw.get("is_available", True)),
                        "stock_quantity": raw.get("stock_quantity"),
                        "sort_order": int(raw.get("sort_order") or idx),
                        # Штрихкод производителя размера — по нему находим тот же
                        # товар у другого продавца (docs/CROSS_SOURCE_DUPLICATES.md).
                        "gtin": normalize_gtin(raw.get("gtin") or raw.get("barcode")),
                    }
                )
                continue

            if isinstance(raw, str):
                size_value = raw.strip()
                if not size_value:
                    continue
                normalized.append(
                    {
                        "size": size_value[:50],
                        "is_available": True,
                        "stock_quantity": None,
                        "sort_order": idx,
                        "gtin": "",
                    }
                )
        return normalized

    def _sync_product_size_rows(
        self,
        product_item,
        product_size_model,
        *,
        variants: List[Any],
    ) -> bool:
        aggregate: Dict[str, Dict[str, Any]] = {}
        for variant in variants:
            for size_row in variant.sizes.all().order_by("sort_order", "id"):
                size_key = (size_row.size or "").strip()
                if not size_key:
                    continue
                bucket = aggregate.setdefault(
                    size_key,
                    {
                        "size": size_key,
                        "is_available": False,
                        "stock_quantity": 0,
                        "sort_order": len(aggregate),
                    },
                )
                bucket["is_available"] = bucket["is_available"] or bool(size_row.is_available)
                if size_row.stock_quantity is not None:
                    bucket["stock_quantity"] = (bucket["stock_quantity"] or 0) + size_row.stock_quantity

        desired = []
        for idx, row in enumerate(aggregate.values()):
            stock_value = row["stock_quantity"] if row["stock_quantity"] > 0 else None
            desired.append(
                {
                    "size": row["size"],
                    "is_available": bool(row["is_available"] or stock_value),
                    "stock_quantity": stock_value,
                    "sort_order": idx,
                }
            )
        existing = [
            {
                "size": row.size,
                "is_available": row.is_available,
                "stock_quantity": row.stock_quantity,
                "sort_order": row.sort_order,
            }
            for row in product_item.sizes.all().order_by("sort_order", "id")
        ]
        if existing == desired:
            return False
        product_item.sizes.all().delete()
        if desired:
            product_size_model.objects.bulk_create(
                [product_size_model(product=product_item, **row) for row in desired]
            )
        return True

    def _colour_variants(self, product: Product, scraped_product: ScrapedProduct) -> list:
        """Цвета ответа, по которым ``_sync_fashion_variants`` считает цену товара; [] — нет."""
        attrs = scraped_product.attributes if isinstance(scraped_product.attributes, dict) else {}
        variants = attrs.get("fashion_variants")
        if isinstance(variants, list) and variants and self._fashion_model_config(product.product_type):
            return variants
        return []

    @staticmethod
    def variants_carry_old_price(variants) -> bool:
        """Парсер передаёт зачёркнутую цену по цветам (FLO, Zara, SuperStep)."""
        return any(isinstance(spec, dict) and "old_price" in spec for spec in variants or [])

    def _sync_fashion_variants(
        self,
        product: Product,
        *,
        variants: List[Dict[str, Any]],
    ) -> bool:
        config = self._fashion_model_config(product.product_type)
        if not config:
            return False

        domain_product = config["getter"](product)
        VariantModel = config["variant_model"]
        VariantImageModel = config["variant_image_model"]
        VariantSizeModel = config["variant_size_model"]
        ProductSizeModel = config["product_size_model"]

        changed = False
        seen_external_ids: List[str] = []
        # Цвет принадлежит одной карточке: цвет, уже сохранённый у другого
        # товара, не копируем сюда вторым вариантом.
        incoming_ids = [
            str(spec.get("external_id") or "").strip()
            for spec in variants
            if isinstance(spec, dict) and spec.get("external_id")
        ]
        owned_elsewhere = set(
            VariantModel.objects.filter(external_id__in=incoming_ids)
            .exclude(product=domain_product)
            .values_list("external_id", flat=True)
        )
        # Названия вариантов пишет и AI (sync_variant_titles_from_parent): у
        # товара с применённым AI-результатом повторный парсинг их не трогает,
        # иначе EN-название снова становится «русское название - Black».
        from apps.ai.services.ownership import has_applied_ai_content

        keep_variant_names = has_applied_ai_content(product)

        # Цвет, скрытый как дубль у другого продавца, повторный парсинг на сайт не
        # возвращает: показать его снова решает пересчёт дублей после сохранения.
        existing_variant_ids = dict(
            VariantModel.objects.filter(product=domain_product).values_list("external_id", "id")
        )
        hidden_ids = hidden_variant_ids(product.product_type, existing_variant_ids.values())
        hidden_external_ids = {e for e, vid in existing_variant_ids.items() if vid in hidden_ids}
        sizes_have_gtin = any(f.name == "gtin" for f in VariantSizeModel._meta.concrete_fields)

        for idx, spec in enumerate(variants):
            if not isinstance(spec, dict):
                continue

            ext = str(spec.get("external_id") or "").strip()
            if not ext or ext in owned_elsewhere:
                continue
            seen_external_ids.append(ext)

            avail = bool(spec.get("is_available", True))
            raw_stock = spec.get("stock_quantity")
            if raw_stock is not None:
                try:
                    stock_quantity = int(raw_stock)
                except (TypeError, ValueError):
                    stock_quantity = DEFAULT_ASSUMED_STOCK_QUANTITY if avail else 0
            else:
                stock_quantity = DEFAULT_ASSUMED_STOCK_QUANTITY if avail else 0

            price_dec = self._safe_decimal(spec.get("price"))
            color_value = str(spec.get("color") or "").strip()[:50]
            variant_name_ru, variant_name_en = self._build_variant_names(
                str(domain_product.name or ""),
                color_value,
            )
            defaults = {
                "name": variant_name_ru or self._strip_variant_noise(spec.get("display_name") or domain_product.name or "")[:500],
                "name_en": variant_name_en,
                "color": color_value,
                "sku": str(spec.get("sku") or ext)[:100],
                "barcode": str(spec.get("barcode") or "")[:100],
                "gtin": str(spec.get("gtin") or "")[:100],
                "mpn": str(spec.get("mpn") or "")[:100],
                "price": price_dec,
                "currency": (spec.get("currency") or domain_product.currency or "TRY")[:5],
                "external_url": (spec.get("external_url") or "")[:2000],
                "sort_order": int(spec.get("sort_order") or idx),
                "stock_quantity": stock_quantity,
                "is_available": bool(avail and stock_quantity > 0),
                "is_active": ext not in hidden_external_ids,
            }
            # Зачёркнутая цена цвета — только та, что показывает источник, и
            # только выше текущей (source_old_price): акция кончилась — пусто.
            # Без ключа парсер её не знает (LCW) — поле не трогаем.
            sets_old_price = "old_price" in spec and hasattr(VariantModel, "old_price")
            variant_old_price = (
                source_old_price(self._safe_decimal(spec.get("old_price")), price_dec)
                if sets_old_price
                else None
            )
            if sets_old_price:
                defaults["old_price"] = variant_old_price

            variant, created = VariantModel.objects.get_or_create(
                product=domain_product,
                external_id=ext,
                defaults=defaults,
            )
            if not created:
                variant_dirty = False
                for field, value in defaults.items():
                    if keep_variant_names and field in ("name", "name_en") and getattr(variant, field):
                        continue
                    if value is not None and getattr(variant, field) != value:
                        setattr(variant, field, value)
                        changed = True
                        variant_dirty = True
                if sets_old_price and variant.old_price != variant_old_price:
                    variant.old_price = variant_old_price
                    changed = True
                    variant_dirty = True
                if variant_dirty:
                    variant.save()
            changed = changed or created

            images = [u for u in (spec.get("images") or []) if isinstance(u, str) and u]
            if images:
                images_changed, main_image_url = self._sync_variant_images(
                    variant=variant,
                    image_model=VariantImageModel,
                    image_urls=images,
                    product_name=defaults["name"] or getattr(domain_product, "name", "") or getattr(product, "name", ""),
                    color=color_value,
                )
                if variant.main_image != main_image_url:
                    variant.main_image = main_image_url
                    # Полный save(): pre_save может заполнить main_image_file.
                    variant.save()
                    changed = True
                changed = changed or images_changed

            size_payload = self._normalize_variant_sizes_payload(spec.get("sizes") or [])
            if not sizes_have_gtin:
                size_payload = [{k: v for k, v in row.items() if k != "gtin"} for row in size_payload]
            existing_sizes = [
                {
                    "size": row.size,
                    "is_available": row.is_available,
                    "stock_quantity": row.stock_quantity,
                    "sort_order": row.sort_order,
                    **({"gtin": row.gtin} if sizes_have_gtin else {}),
                }
                for row in variant.sizes.all().order_by("sort_order", "id")
            ]
            if existing_sizes != size_payload:
                variant.sizes.all().delete()
                VariantSizeModel.objects.bulk_create(
                    [
                        VariantSizeModel(
                            variant=variant,
                            size=row["size"],
                            is_available=row["is_available"],
                            stock_quantity=row["stock_quantity"],
                            sort_order=row["sort_order"],
                            **({"gtin": row["gtin"]} if sizes_have_gtin else {}),
                        )
                        for row in size_payload
                    ]
                )
                changed = True

            variant_external = (
                dict(variant.external_data) if isinstance(variant.external_data, dict) else {}
            )
            next_external = dict(variant_external)
            next_external.update(
                {
                    "source": "scraper",
                    "source_variant_id": ext,
                    "source_offer_product_id": product.pk,
                    "source_offer_variant_key": ext,
                    "sizes_payload": size_payload,
                }
            )
            source_parser = str((product.external_data or {}).get("source") or "").strip()
            if source_parser:
                next_external["source_parser"] = source_parser
            if color_value:
                next_external["color"] = color_value
            if variant_external != next_external:
                variant.external_data = next_external
                variant.save(update_fields=["external_data"])
                changed = True

        stale_qs = domain_product.variants.exclude(external_id__in=seen_external_ids)
        merge_only = getattr(product, "_fashion_variant_owner_match", False)
        # Цвет, скрытый нами как дубль, тоже снимается: иначе он остался бы «в наличии» и
        # пересчёт дублей мог бы вернуть на сайт предложение, которого у продавца нет.
        retired_ids = list(
            stale_qs.filter(Q(is_active=True) | Q(id__in=hidden_ids)).values_list("id", flat=True)
        )
        if not merge_only and retired_ids:
            stale_qs.filter(id__in=retired_ids).update(is_active=False, is_available=False, stock_quantity=0)
            forget_hidden_variants(product.product_type, retired_ids)
            changed = True

        active_variants = list(domain_product.variants.filter(is_active=True).order_by("sort_order", "id"))
        if active_variants:
            default_variant = default_fashion_variant(active_variants)
            if domain_product.price != default_variant.price:
                domain_product.price = default_variant.price
                changed = True
            if self.variants_carry_old_price(variants):
                # Зачёркнутая — того же цвета, что и цена: иначе пара из разных
                # цветов (749,70 при зачёркнутой 1 249,50 другого цвета).
                variant_old_price = source_old_price(default_variant.old_price, default_variant.price)
                if domain_product.old_price != variant_old_price:
                    domain_product.old_price = variant_old_price
                    changed = True
            if (default_variant.currency or "") and domain_product.currency != default_variant.currency:
                domain_product.currency = default_variant.currency
                changed = True
            if default_variant.main_image and domain_product.main_image != default_variant.main_image:
                domain_product.main_image = default_variant.main_image
                changed = True

            any_avail = any(v.is_available for v in active_variants)
            total_stock = sum((v.stock_quantity or 0) for v in active_variants if v.stock_quantity)
            new_sq = DEFAULT_ASSUMED_STOCK_QUANTITY if any_avail else (total_stock if total_stock > 0 else None)
            if domain_product.is_available != any_avail:
                domain_product.is_available = any_avail
                changed = True
            if getattr(domain_product, "stock_quantity", None) != new_sq:
                domain_product.stock_quantity = new_sq
                changed = True

        if changed:
            domain_product.save()

        self._sync_product_size_rows(
            domain_product,
            ProductSizeModel,
            variants=active_variants if active_variants else [],
        )

        product_dirty = False
        if product.price != domain_product.price:
            product.price = domain_product.price
            product_dirty = True
        if product.currency != domain_product.currency:
            product.currency = domain_product.currency
            product_dirty = True
        if active_variants and self.variants_carry_old_price(variants):
            if product.old_price != domain_product.old_price:
                product.old_price = domain_product.old_price
                product_dirty = True
        if product.is_available != domain_product.is_available:
            product.is_available = domain_product.is_available
            product_dirty = True
        if getattr(product, "stock_quantity", None) != getattr(domain_product, "stock_quantity", None):
            product.stock_quantity = getattr(domain_product, "stock_quantity", None)
            product_dirty = True
        if domain_product.main_image and product.main_image != domain_product.main_image:
            product.main_image = domain_product.main_image
            product_dirty = True
        if product_dirty:
            product.save()

        return changed or product_dirty

    def _update_furniture_attributes(
        self,
        product: Product,
        attrs: Dict[str, Any],
        *,
        session: Optional[ScrapingSession] = None,  # зарезервировано для единообразия вызова
    ) -> bool:
        """Обновляет специфичные поля FurnitureProduct из атрибутов парсера."""
        item = self._get_furniture_product(product)
        updated = False
        has_color_variants = bool(
            isinstance(attrs.get("furniture_variants"), list) and attrs.get("furniture_variants")
        )

        # Синхронизация базовых полей, которые могли измениться в Product (через default_brand или парсер)
        if not item.brand and product.brand != item.brand:
            item.brand = product.brand
            updated = True
        if not item.category and product.category != item.category:
            item.category = product.category
            updated = True
        if product.name and not item.name:
            item.name = product.name
            updated = True
        if product.description and not item.description:
            item.description = product.description or ""
            updated = True
        if product.external_url != item.external_url:
            item.external_url = product.external_url or ""
            updated = True

        if "dimensions" in attrs and attrs["dimensions"] and not item.dimensions:
            item.dimensions = attrs["dimensions"]
            updated = True
        if "material" in attrs and attrs["material"] and not item.material:
            item.material = attrs["material"]
            updated = True
        if "furniture_type" in attrs and attrs["furniture_type"] and not item.furniture_type:
            item.furniture_type = attrs["furniture_type"]
            updated = True

        # Остаток с shadow Product — только если нет цветовых вариантов (иначе считаем из вариантов)
        if not has_color_variants:
            if product.is_available != item.is_available:
                item.is_available = product.is_available
                updated = True
            if product.stock_quantity != item.stock_quantity:
                item.stock_quantity = product.stock_quantity
                item.is_available = (item.stock_quantity or 0) > 0
                updated = True

        # Если есть видео
        if "video_url" in attrs and attrs["video_url"]:
            # Сохраняем в external_data или если есть поле video_url в модели
            if hasattr(item, "video_url") and not item.video_url:
                item.video_url = attrs["video_url"]
                updated = True

        # Если есть информация о вариантах от IKEA, сохраняем в external_data
        if "variant_info" in attrs and attrs["variant_info"]:
            if not isinstance(item.external_data, dict):
                item.external_data = {}
            if "variants" not in item.external_data:
                item.external_data["variants"] = attrs["variant_info"]
                updated = True

        if updated:
            item.save()

        if has_color_variants:
            if self._sync_furniture_color_variants(item, product, attrs["furniture_variants"]):
                updated = True

        return updated

    def _update_fashion_attributes_common(
        self,
        product: Product,
        attrs: Dict[str, Any],
        *,
        color_variants_key: str = "fashion_variants",
    ) -> bool:
        domain_config = self._fashion_model_config(product.product_type)
        if not domain_config:
            return False

        domain_product = domain_config["getter"](product)
        updated = False

        if not domain_product.brand and product.brand != domain_product.brand:
            domain_product.brand = product.brand
            updated = True
        if not domain_product.category and product.category != domain_product.category:
            domain_product.category = product.category
            updated = True
        if product.name and not domain_product.name:
            domain_product.name = product.name
            updated = True
        if product.description and not domain_product.description:
            domain_product.description = product.description or ""
            updated = True
        if product.external_url != domain_product.external_url:
            domain_product.external_url = product.external_url or ""
            updated = True

        color_value = str(attrs.get("color") or "").strip()
        if color_value and not getattr(domain_product, "color", ""):
            domain_product.color = color_value[:50]
            updated = True

        gender_value = self._normalize_perfume_gender(str(attrs.get("gender") or attrs.get("cinsiyet") or ""))
        if gender_value and not getattr(domain_product, "gender", ""):
            domain_product.gender = gender_value
            updated = True

        default_size = str(attrs.get("default_size") or "").strip()
        if (
            default_size
            and product.product_type in {"headwear", "underwear"}
            and hasattr(domain_product, "size")
            and not getattr(domain_product, "size", "")
        ):
            domain_product.size = default_size[:20]
            updated = True

        if "video_url" in attrs and attrs["video_url"] and not getattr(domain_product, "video_url", ""):
            domain_product.video_url = attrs["video_url"]
            updated = True

        if updated:
            domain_product.save()

        variants = attrs.get(color_variants_key) or []
        if isinstance(variants, list) and variants:
            if self._sync_fashion_variants(product, variants=variants):
                updated = True
            # Дедуп: main варианта/товара ссылается на файл галереи, без отдельной копии.
            self._dedupe_main_into_gallery(product)

        return updated

    def _media_key_referenced(self, key: str) -> bool:
        """Есть ли в БД хоть одна ссылка на R2-ключ (чтобы не удалить нужный файл).

        Ошибка проверки — «есть»: удалять файл вслепую нельзя, резервной копии нет.
        """
        from apps.catalog.utils.media_references import MediaReferenceCheckError, referenced_media_paths
        if not key:
            return True
        try:
            return bool(referenced_media_paths(key))
        except MediaReferenceCheckError as exc:
            self.logger.warning("Ссылки на %s не проверены, файл оставлен: %s", key, exc)
            return True

    def _point_main_to_image(self, obj, gallery_img) -> None:
        """main_image_file объекта → файл галереи (тот же ключ). Старую копию,
        если на неё больше нет ссылок, удаляем — чтобы не дублировать фото."""
        if obj is None or not hasattr(obj, "main_image_file"):
            return
        key = getattr(gallery_img.image_file, "name", "") or ""
        cur = getattr(obj.main_image_file, "name", "") or ""
        if not key or cur == key:
            return
        old = cur
        obj.main_image_file = key
        fields = ["main_image_file"]
        if hasattr(obj, "main_image"):
            try:
                obj.main_image = gallery_img.image_url or gallery_img.image_file.url
            except Exception:
                obj.main_image = gallery_img.image_url or ""
            fields.append("main_image")
        obj.save(update_fields=fields)
        if old and old != key and not self._media_key_referenced(old):
            try:
                from django.core.files.storage import default_storage
                default_storage.delete(old)
            except Exception:
                pass

    def _dedupe_main_into_gallery(self, product: Product) -> None:
        """Убирает дублирование: main_image товара и вариантов ссылается на файл
        галереи (gallery[0]) того же цвета, а не качается отдельной копией."""
        try:
            config = self._fashion_model_config(product.product_type)
            if not config:
                return
            domain = config["getter"](product)
            if domain is None:
                return
            VModel = config["variant_model"]
            VImg = config["variant_image_model"]
            first_img = None
            for v in VModel.objects.filter(product=domain).order_by("sort_order", "id"):
                img = (
                    VImg.objects.filter(variant=v)
                    .exclude(image_file="")
                    .order_by("sort_order", "id")
                    .first()
                )
                if img is None or not getattr(img.image_file, "name", ""):
                    continue
                if first_img is None:
                    first_img = img
                self._point_main_to_image(v, img)
            if first_img is not None:
                self._point_main_to_image(domain, first_img)
                self._point_main_to_image(product, first_img)
        except Exception as exc:  # noqa: BLE001 — дедуп не должен ронять сохранение
            self.logger.warning(
                "dedupe main media для product %s не удался: %s",
                getattr(product, "id", "?"), exc,
            )

    def _update_clothing_attributes(
        self,
        product: Product,
        attrs: Dict[str, Any],
        *,
        session: Optional[ScrapingSession] = None,
    ) -> bool:
        return self._update_fashion_attributes_common(product, attrs)

    def _update_shoe_attributes(
        self,
        product: Product,
        attrs: Dict[str, Any],
        *,
        session: Optional[ScrapingSession] = None,
    ) -> bool:
        updated = self._update_fashion_attributes_common(product, attrs)
        return updated

    def _update_headwear_attributes(
        self,
        product: Product,
        attrs: Dict[str, Any],
        *,
        session: Optional[ScrapingSession] = None,
    ) -> bool:
        return self._update_fashion_attributes_common(product, attrs)

    def _update_underwear_attributes(
        self,
        product: Product,
        attrs: Dict[str, Any],
        *,
        session: Optional[ScrapingSession] = None,
    ) -> bool:
        return self._update_fashion_attributes_common(product, attrs)

    def _update_islamic_clothing_attributes(
        self,
        product: Product,
        attrs: Dict[str, Any],
        *,
        session: Optional[ScrapingSession] = None,
    ) -> bool:
        return self._update_fashion_attributes_common(product, attrs)

    def _update_existing_product(
        self, session, scraped_product, existing_product, *, source_identity_match=False,
    ):
        # Only IlacFiyati acquires locks. Re-read both rows before
        # deciding, so an already committed manual category choice is preserved.
        if (str(scraped_product.source or "").strip().lower() == "ilacfiyati"
                and (existing_product.product_type == "medicines"
                     or getattr(scraped_product, "_medicine_category_root", None) is not None)):
            with transaction.atomic():
                current = Product.objects.select_for_update().get(pk=existing_product.pk)
                list(MedicineProduct.objects.select_for_update().filter(
                    base_product_id=current.pk,
                ).values_list("pk", flat=True))
                return self._update_existing_product_impl(
                    session, scraped_product, current,
                    source_identity_match=source_identity_match,
                )
        return self._update_existing_product_impl(
            session, scraped_product, existing_product,
            source_identity_match=source_identity_match,
        )

    def _update_existing_product_impl(
        self,
        session: ScrapingSession,
        scraped_product: ScrapedProduct,
        existing_product: Product,
        *,
        source_identity_match: bool = False,
    ) -> Tuple[str, Product]:
        """Обновляет существующий товар.

        Возвращает action="updated", если реально изменилось хоть одно содержательное
        поле (цена/наличие/описание/медиа-ссылки/категория/атрибуты), иначе "skipped" —
        товар встретился повторно без изменений. Служебные поля (scraped_sources,
        last_synced_at) сами по себе «обновлением» не считаются.
        """
        updated = False
        content_changed = False
        remove_from_sale = False
        stub_upgraded = False
        gone_review = None
        prepared_attrs = self._prepare_scraped_attributes(scraped_product, existing_product.product_type)
        should_repair_ilacfiyati_external_id = self._should_repair_ilacfiyati_external_id(
            existing_product,
            scraped_product,
        )
        external_id_for_variant_check = (
            scraped_product.external_id
            if should_repair_ilacfiyati_external_id
            else existing_product.external_id
        )

        # Флаг, указывающий, что мы обновляем базовый товар пришедшими данными его варианта
        # В этом случае мы НЕ должны перезатирать общие поля базового товара (фото, цену, url)
        # специфичными данными конкретного варианта (цвета/ножек), чтобы не "создавать дублей/миксов"
        is_variant_update = bool(
            not source_identity_match
            and scraped_product.external_id
            and external_id_for_variant_check
            and str(scraped_product.external_id) != str(external_id_for_variant_check)
        )
        source_key = str(scraped_product.source or "").strip().casefold()
        price_refresh_disabled = source_key in _price_refresh_disabled_source_keys()

        medicine_root = getattr(scraped_product, "_medicine_category_root", None)
        medicine_category = None
        if source_key == "ilacfiyati" and (
            existing_product.product_type == "medicines" or medicine_root is not None
        ):
            from .medicine_categories import (
                MedicineCategoryConflict, resolve_medicine_category, validate_existing_medicine,
            )

            try:
                if medicine_root is not None:
                    medicine_category = resolve_medicine_category(
                        scraped_product, existing=existing_product,
                        is_variant_update=is_variant_update,
                    )
                else:
                    validate_existing_medicine(
                        scraped_product, existing_product, is_variant_update=is_variant_update,
                    )
            except MedicineCategoryConflict as exc:
                if not exc.price_refresh_allowed:
                    # Saving Product would otherwise overwrite the domain assignment.
                    self.logger.warning(
                        "Medicine import skipped: product=%s reason=%s", existing_product.pk, exc
                    )
                    scraped_product._medicine_import_skip_reason = str(exc)
                    return "skipped", existing_product
                # Упаковка та же (штрихкод либо та же страница у товара другого типа),
                # расходится ATC, вещество, external_id или тип: до 10.11.2026 такая
                # карточка пропускалась целиком и месяцами стояла со старой ценой.
                # Дальше идёт копия ответа без содержимого — меняются только цена,
                # наличие и служебные отметки синхронизации.
                self.logger.warning(
                    "Medicine import: price and stock only: product=%s reason=%s",
                    existing_product.pk, exc,
                )
                scraped_product._medicine_price_only_reason = str(exc)
                scraped_product = self._medicine_price_only_copy(scraped_product, existing_product)
                prepared_attrs = {}
                medicine_root = None
                should_repair_ilacfiyati_external_id = False
                is_variant_update = False

        if getattr(scraped_product, "_medicine_media_deferred", False):
            self._normalize_scraped_media(session, scraped_product, product=existing_product)
            scraped_product._medicine_media_deferred = False
            prepared_attrs = self._prepare_scraped_attributes(
                scraped_product, existing_product.product_type,
            )

        if should_repair_ilacfiyati_external_id:
            existing_product.external_id = scraped_product.external_id
            updated = True

        if not is_variant_update:
            # Парсер хранит только исходную цену источника. Сумма и валюта — одна
            # пара: одинаковое число в другой валюте является изменением. Маржа и
            # конвертация выполняются отдельно CurrencyConverter и здесь не участвуют.
            # Manual-only sources (Instagram by default) may enrich content on a
            # repeat scrape, but their existing storefront price stays frozen.
            # Цену товара с цветами задаёт один раз _sync_fashion_variants
            # (default_fashion_variant): цена главного цвета парсера здесь
            # переписывалась бы ещё раз, и товар каждый проход был бы «обновлён».
            colour_variants = self._colour_variants(existing_product, scraped_product)
            if not price_refresh_disabled and colour_variants:
                if not self.variants_carry_old_price(colour_variants):
                    # Зачёркнутой по цветам нет (LCW) — как раньше, из товара.
                    new_old_price = source_old_price(
                        getattr(scraped_product, "old_price", None), existing_product.price,
                    )
                    if existing_product.old_price != new_old_price:
                        existing_product.old_price = new_old_price
                        updated = True
            elif not price_refresh_disabled:
                source_currency = str(scraped_product.currency or "").strip().upper()
                current_currency = str(existing_product.currency or "").strip().upper()
                if getattr(scraped_product, "price_unpublished", False) and (
                    existing_product.price is not None or existing_product.old_price is not None
                ):
                    # Источник показывает 0,00 — цена снята: старую на витрине не держим.
                    existing_product.price = None
                    existing_product.old_price = None
                    updated = True
                source_price = scraped_product.price
                if source_price is not None and source_price <= 0:
                    # 0 у источника — «цена не опубликована», а не бесплатно:
                    # ноль на витрину не пишем (DEVELOPMENT_RULES §5.1), как и
                    # при создании товара.
                    source_price = None
                price_changed = (
                    source_price is not None
                    and source_price != existing_product.price
                )
                currency_changed = bool(source_currency and source_currency != current_currency)
                if price_changed or currency_changed:
                    if source_price is not None:
                        existing_product.price = source_price
                    if source_currency:
                        existing_product.currency = source_currency
                    updated = True
                if source_price is not None:
                    # Зачёркнутая цена — только та, что показывает источник, и
                    # только выше текущей. Прежняя цена в old_price давала
                    # бессрочные ложные скидки (у лекарств цены регулируются,
                    # источник её не отдаёт — значит, пусто).
                    new_old_price = source_old_price(
                        getattr(scraped_product, "old_price", None), existing_product.price,
                    )
                    if existing_product.old_price != new_old_price:
                        existing_product.old_price = new_old_price
                        updated = True

            # Обновляем наличие
            if getattr(scraped_product, "source_inactive", False):
                # Карточка «Pasif»: снятое не возвращаем, а товар в продаже снимает
                # только mark_products_gone (на проде — пометка на проверку). Заглушка
                # аналога скрыта с витрины: в продаже её не было, проверять нечего.
                remove_from_sale = existing_product.is_available
                if (existing_product.external_data or {}).get("is_stub"):
                    gone_review = False
            elif colour_variants:
                # Наличие и остаток товара с цветами, как и цену, один раз считает
                # _sync_fashion_variants: сумма остатков цветов из парсера (Zara,
                # LCW — по 1000 на цвет) здесь давала бы 2000, там — 1000.
                pass
            elif scraped_product.is_available != existing_product.is_available:
                existing_product.is_available = scraped_product.is_available
                updated = True
                
            # Обновляем количество на складе
            if (
                not colour_variants
                and scraped_product.stock_quantity is not None
                and scraped_product.stock_quantity != existing_product.stock_quantity
            ):
                existing_product.stock_quantity = scraped_product.stock_quantity
                existing_product.is_available = (existing_product.stock_quantity or 0) > 0
                updated = True

        # Явный бренд задачи авторитетен и заменяет текущее значение. Обычный
        # бренд конфигурации/парсера заполняет только пустое поле или заглушку
        # «Другое», чтобы повторный парсинг не стирал ручной выбор бренда.
        brand_override = getattr(scraped_product, "_brand_override", None)
        if brand_override and existing_product.brand_id != brand_override.pk:
            existing_product.brand = brand_override
            updated = True
        elif (
            scraped_product.brand
            and existing_product.product_type not in BRAND_CLEAR_PRODUCT_TYPES
            and (not existing_product.brand_id or existing_product.brand.slug == OTHER_BRAND_SLUG)
        ):
            brand = get_or_create_scraped_brand(scraped_product.brand, existing_product.product_type)
            if brand and existing_product.brand_id != brand.pk:
                existing_product.brand = brand
                updated = True

        if scraped_product.description is not None:
            from apps.ai.services.ownership import (
                SOURCE_DESCRIPTION_KEY,
                has_applied_ai_content,
                remember_source_description,
            )

            next_description = str(scraped_product.description).strip()
            current_description = (existing_product.description or "").strip()
            if not isinstance(existing_product.external_data, dict):
                existing_product.external_data = {}
            # Тексты товара с применённым AI-результатом принадлежат AI/менеджеру:
            # повторный парсинг их не трогает, а только запоминает исходник.
            ai_owned = has_applied_ai_content(existing_product)
            previous_source = existing_product.external_data.get(SOURCE_DESCRIPTION_KEY)
            if (
                next_description
                and not ai_owned
                and (
                    not current_description
                    or self._should_replace_existing_description(
                        existing_product,
                        scraped_product,
                        current_description,
                        next_description,
                        previous_source=previous_source,
                    )
                )
                and (not is_variant_update or not current_description)
            ):
                existing_product.description = next_description
                updated = True
            if not is_variant_update:
                # Служебная запись (сохранится вместе с last_synced_at ниже):
                # идентичный повторный парсинг по-прежнему считается «пропущен».
                remember_source_description(
                    existing_product.external_data,
                    next_description,
                    current_description=existing_product.description or "",
                    ai_owned=ai_owned,
                    now_iso=timezone.now().isoformat(),
                )

        if not is_variant_update:
            # Обновляем изображения, если их нет
            if not existing_product.main_image and scraped_product.images:
                main_image_url = self._reused_copy(
                    scraped_product, self._get_first_image_url(scraped_product.images)
                )
                if main_image_url:
                    existing_product.main_image = main_image_url
                    updated = True

            # Обновляем video_url: приоритет R2 из images, иначе attributes
            if not existing_product.video_url:
                first_vid = None
                if scraped_product.images:
                    first_vid = self._reused_copy(
                        scraped_product,
                        self.catalog_normalizer._first_video_url_from_images(scraped_product.images),
                    )
                if first_vid:
                    existing_product.video_url = first_vid
                    updated = True
                    self.logger.info(
                        "Updated video_url for existing product %s from gallery images",
                        existing_product.id,
                    )
                elif prepared_attrs and prepared_attrs.get("video_url"):
                    existing_product.video_url = prepared_attrs["video_url"]
                    updated = True
                    self.logger.info(
                        f"Updated video_url for existing product {existing_product.id} to {existing_product.video_url}"
                    )
            if scraped_product.url and scraped_product.url != existing_product.external_url:
                existing_product.external_url = scraped_product.url
                updated = True

        category_override = getattr(scraped_product, "_category_override", None)
        if medicine_root is not None:
            if medicine_category and existing_product.category_id != medicine_category.pk:
                self.logger.info(
                    "Medicine category refined: product=%s from=%s to=%s",
                    existing_product.pk, existing_product.category_id, medicine_category.pk,
                )
                existing_product.category = medicine_category
                updated = True
        elif (
            category_override
            and existing_product.category_id != category_override.pk
            and not _category_changes_domain(existing_product, category_override)
        ):
            existing_product.category = category_override
            updated = True
        elif scraped_product.category:
            category, product_type = resolve_category_and_product_type(scraped_product.category)
            if category is not None and not existing_product.category_id:
                existing_product.category = category
                updated = True
            if product_type is not None and not existing_product.product_type:
                existing_product.product_type = product_type
                updated = True

        # Обновляем external_data
        if not isinstance(existing_product.external_data, dict):
            existing_product.external_data = {}
        if "scraped_sources" not in existing_product.external_data:
            existing_product.external_data["scraped_sources"] = []

        if scraped_product.source:
            existing_product.external_data.setdefault("source", scraped_product.source)
        if scraped_product.scraped_at:
            existing_product.external_data["scraped_at"] = scraped_product.scraped_at
        if scraped_product.source in SOURCE_NAME_SOURCES and not is_variant_update:
            from apps.ai.services.ownership import remember_source_name

            # name у товара с AI-результатом переведён, а шаблон названия
            # лекарства и фасовка БАДа строятся только из оригинала источника.
            remember_source_name(existing_product.external_data, scraped_product.name)
        if prepared_attrs:
            if is_variant_update:
                variant_content = existing_product.external_data.get("variant_content") or {}
                if not isinstance(variant_content, dict):
                    variant_content = {}
                snapshot = dict(variant_content.get(str(scraped_product.external_id)) or {})
                safe_attrs = _json_safe_scraped_value(prepared_attrs)
                if snapshot.get("attributes") != safe_attrs:
                    snapshot["attributes"] = safe_attrs
                if scraped_product.description:
                    next_description = str(scraped_product.description).strip()
                    if next_description and snapshot.get("description") != next_description:
                        snapshot["description"] = next_description
                if scraped_product.url and snapshot.get("url") != scraped_product.url:
                    snapshot["url"] = scraped_product.url
                snapshot["updated_at"] = timezone.now().isoformat()
                if variant_content.get(str(scraped_product.external_id)) != snapshot:
                    variant_content[str(scraped_product.external_id)] = snapshot
                    existing_product.external_data["variant_content"] = variant_content
                    updated = True
            else:
                new_attrs = _json_safe_scraped_value(prepared_attrs)
                if scraped_product.source == "ilacfiyati":
                    # An omitted source field is not a deletion instruction.
                    # Keep known clinical data if a page/optional section is incomplete.
                    old_attrs = existing_product.external_data.get("attributes") or {}
                    from .medicine_categories import merge_medicine_attributes

                    new_attrs = merge_medicine_attributes(old_attrs, new_attrs)
                    if not prepared_attrs.get("is_stub"):
                        new_attrs.pop("is_stub", None)
                if existing_product.external_data.get("attributes") != new_attrs:
                    content_changed = True
                existing_product.external_data["attributes"] = new_attrs
                if (
                    existing_product.product_type == "medicines"
                    and scraped_product.source == "ilacfiyati"
                    and not prepared_attrs.get("is_stub")
                    and existing_product.external_data.get("is_stub")
                ):
                    existing_product.external_data["is_stub"] = False
                    self._increment_session_counter(session, "analog_stubs_upgraded")
                    updated = True
                    stub_upgraded = True

        # Всё значимое выше уже выставило updated=True (цена/наличие/описание/медиа-ссылки/
        # категория/варианты/is_stub). Фиксируем это как реальное изменение ДО служебных
        # полей ниже, которые пишутся всегда и сами «обновлением» не считаются.
        if updated:
            content_changed = True

        source_info = {
            "source": scraped_product.source,
            "url": scraped_product.url,
            # Цена из normalize_price() может быть Decimal — JSONField не сериализует её.
            "price": float(scraped_product.price)
            if scraped_product.price is not None
            else None,
            "last_updated": timezone.now().isoformat(),
        }

        # Одна актуальная запись на источник+URL. Заодно схлопываем исторические
        # дубли, накопленные старой логикой повторных запусков.
        source_rows = existing_product.external_data["scraped_sources"]
        source_key = (source_info["source"], source_info["url"])
        deduped_source_rows = []
        seen_source_keys = set()
        for row in source_rows:
            if not isinstance(row, dict):
                continue
            row_key = (row.get("source"), row.get("url"))
            if row_key == source_key:
                continue
            if row_key in seen_source_keys:
                continue
            seen_source_keys.add(row_key)
            deduped_source_rows.append(row)
        deduped_source_rows.append(source_info)
        existing_product.external_data["scraped_sources"] = deduped_source_rows
        existing_product.last_synced_at = timezone.now()
        updated = True

        # Сначала сохраняем базовую карточку. Доменные модели при save()
        # синхронизируют себя обратно в Product, поэтому им нужно видеть уже
        # обновленные общие поля, иначе старая заглушка может затереть описание/цену.
        if updated:
            existing_product.save()
            self._clear_product_domain_cache(existing_product)
            updated = False

        # Обновляем доменные и общие атрибуты (ISBN, medicine-коды и т.д.)
        if stub_upgraded:
            self._replace_stub_inherited_identity(existing_product, prepared_attrs)
            # Заглушка аналога впервые получила карточку — для правила это новое лекарство.
            self._flag_new_hospital_medicine(existing_product, scraped_product)
        if prepared_attrs:
            if self._update_product_attributes(
                existing_product, prepared_attrs, session=session
            ):
                updated = True
                content_changed = True

        if updated:
            existing_product.save()

        # Автозапчасти: артикул, OEM-номера и применимость — в свои таблицы.
        if sync_auto_part_data(existing_product, scraped_product):
            content_changed = True
        enqueue_auto_part_card(existing_product)

        # Обрабатываем аналоги, если это медицина
        if existing_product.product_type == "medicines" and self._has_medicine_analog_work(scraped_product):
            self._process_medicine_analogs(existing_product, scraped_product, session)

        # Всегда нормализуем медиа (обновляем галереи) независимо от того,
        # поменялись ли текстовые атрибуты, так как могли измениться лимиты или тип продукта
        if scraped_product.images:
            try:
                media_changed = self.catalog_normalizer._normalize_product_images(
                    existing_product, scraped_product.images
                )
                if media_changed:
                    content_changed = True
            except Exception as e:
                self.logger.warning(
                    f"Ошибка при нормализации изображений для товара {existing_product.id}: {e}"
                )

            # Обновляем авторов, только если их сейчас нет (или перенесли на проверку)
            if (
                prepared_attrs
                and "author" in prepared_attrs
                and existing_product.product_type == "books"
            ):
                try:
                    book_product = self._get_book_product(existing_product)
                    if not book_product.book_authors.exists():
                        author_str = prepared_attrs["author"]
                        if author_str:
                            author_names = [a.strip() for a in author_str.split(",") if a.strip()]
                            for idx, name in enumerate(author_names):
                                author = self._normalize_and_get_author(name)
                                if author:
                                    # Связываем с BookProduct
                                    ProductAuthor.objects.create(
                                        product=book_product, author=author, sort_order=idx
                                    )
                except Exception as e:
                    self.logger.error(
                        f"Ошибка при обновлении авторов для товара {existing_product.id}: {e}"
                )

        if remove_from_sale:
            # Последним шагом: save() доменной записи пишет её наличие обратно в Product.
            mark_products_gone(
                [existing_product.pk], parser_key=scraped_product.source,
                reason="inactive", review=gone_review,
            )
            existing_product.refresh_from_db(fields=["is_available", "external_data"])

        return ("updated" if content_changed else "skipped"), existing_product

    @staticmethod
    def _medicine_price_only_copy(scraped_product: ScrapedProduct, existing_product: Product) -> ScrapedProduct:
        """Ответ источника без содержимого: только цена, валюта, наличие и остаток."""
        item = ScrapedProduct(
            name="",
            description=None,
            price=scraped_product.price,
            old_price=getattr(scraped_product, "old_price", None),
            currency=scraped_product.currency,
            url=existing_product.external_url or scraped_product.url,
            external_id=existing_product.external_id or scraped_product.external_id,
            barcode=scraped_product.barcode,
            is_available=scraped_product.is_available,
            stock_quantity=scraped_product.stock_quantity,
            source=scraped_product.source,
            scraped_at=scraped_product.scraped_at,
        )
        for flag in ("price_unpublished", "source_inactive"):
            setattr(item, flag, getattr(scraped_product, flag, False))
        return item

    def _replace_stub_inherited_identity(self, product: Product, attrs: Dict[str, Any]) -> None:
        """Заглушка аналога стала полной карточкой: ATC и вещество — свои, из источника.

        Заглушка получает их от родительского препарата (_process_medicine_analogs), а
        _update_medicine_attributes заполняет только пустые поля. Чужой код оставался в
        поле, и следующий проход пропускал карточку: «atc_code_conflict».
        """
        medicine = self._get_medicine_product(product)
        changed = False
        for field, max_len in (("atc_code", 100), ("active_ingredient", 300)):
            value = str(attrs.get(field) or "").strip()[:max_len]
            if value and getattr(medicine, field) != value:
                setattr(medicine, field, value)
                changed = True
        if changed:
            medicine.save()

    def _clear_product_domain_cache(self, product: Product) -> None:
        fields_cache = getattr(getattr(product, "_state", None), "fields_cache", None)
        if not isinstance(fields_cache, dict):
            return
        for related_name in self.PRODUCT_DOMAIN_RELATED_NAMES:
            fields_cache.pop(related_name, None)

    def _should_repair_ilacfiyati_external_id(
        self,
        existing_product: Product,
        scraped_product: ScrapedProduct,
    ) -> bool:
        if existing_product.product_type != "medicines":
            return False
        if scraped_product.source != "ilacfiyati" or not scraped_product.external_id:
            return False
        current_external_id = str(existing_product.external_id or "").strip()
        if not current_external_id:
            return True
        return (
            current_external_id in self.ILACFIYATI_DETAIL_TAB_EXTERNAL_IDS
            and current_external_id != str(scraped_product.external_id).strip()
        )

    def _should_replace_existing_description(
        self,
        existing_product: Product,
        scraped_product: ScrapedProduct,
        current_description: str,
        next_description: str,
        previous_source: str | None = None,
    ) -> bool:
        """Разрешает безопасно обновить source-описание для расширенных medicine tabs.

        Заменяется только «сырой» текст источника: с маркерами ilacfiyati,
        непереведённый турецкий или совпадающий с прошлым исходником. Текст,
        написанный менеджером или AI, длиной исходника не перебивается.
        """
        if existing_product.product_type != "medicines":
            return False
        if scraped_product.source != "ilacfiyati":
            return False
        attrs = scraped_product.attributes if isinstance(scraped_product.attributes, dict) else {}
        if not isinstance(attrs.get("source_tabs"), dict) or not attrs["source_tabs"]:
            return False

        tab_titles = (
            "Ne İçin Kullanılır:",
            "Kullanmadan Dikkat Edilecekler:",
            "Nasıl Kullanılır:",
            "Yan Etkileri:",
            "Saklanması:",
        )
        next_tab_count = sum(1 for title in tab_titles if title in next_description)
        current_tab_count = sum(1 for title in tab_titles if title in current_description)
        if next_tab_count <= current_tab_count:
            return False

        source_markers = (
            "İLAÇ DURUMU:",
            "SGK Ödeme Durumu:",
            "İLAÇ FİYATI:",
            "Özet:",
            "KULLANMA TALİMATI",
        )
        from apps.catalog.product_semantics import looks_untranslated_turkish

        return (
            any(marker in current_description for marker in source_markers)
            or looks_untranslated_turkish(current_description)
            or (previous_source or "").strip() == current_description
        )

    def _get_book_product(self, product: Product) -> "BookProduct":
        """Находит или создаёт BookProduct для Product с product_type='books'."""
        book = getattr(product, "book_item", None)
        if book:
            return book
        # Создаём BookProduct, привязанный к shadow Product
        from django.utils.text import slugify

        base_slug = product.slug or slugify(product.name)
        slug = f"book-{base_slug}"
        i = 2
        while BookProduct.objects.filter(slug=slug).exists():
            slug = f"book-{base_slug}-{i}"
            i += 1
        book = BookProduct(
            base_product=product,
            name=product.name,
            slug=slug,
            description=product.description or "",
            category=product.category,
            brand=product.brand,
            price=product.price,
            currency=product.currency or "RUB",
            old_price=product.old_price,
            external_id=product.external_id or "",
            external_url=product.external_url or "",
            external_data=product.external_data or {},
            is_active=product.is_active,
            is_available=product.is_available,
            main_image=product.main_image or "",
            video_url=product.video_url or "",
        )
        book.save()
        # Обновляем кеш, чтобы product.book_item возвращал созданный объект
        product.book_item = book
        return book

    def _get_jewelry_product(self, product: Product) -> JewelryProduct:
        """Находит или создаёт JewelryProduct для Product с product_type='jewelry'."""
        jewelry = getattr(product, "jewelry_item", None)
        if jewelry:
            return jewelry
        from django.utils.text import slugify

        base_slug = product.slug or slugify(product.name)
        slug = f"jewelry-{base_slug}"
        i = 2
        while JewelryProduct.objects.filter(slug=slug).exists():
            slug = f"jewelry-{base_slug}-{i}"
            i += 1
        jewelry = JewelryProduct(
            base_product=product,
            name=product.name,
            slug=slug,
            description=product.description or "",
            category=product.category,
            brand=product.brand,
            price=product.price,
            currency=product.currency or "RUB",
            old_price=product.old_price,
            external_id=product.external_id or "",
            external_url=product.external_url or "",
            external_data=product.external_data or {},
            is_active=product.is_active,
            is_available=product.is_available,
            main_image=product.main_image or "",
            video_url=product.video_url or "",
        )
        jewelry.save()
        product.jewelry_item = jewelry
        return jewelry

    def _get_medicine_product(self, product: Product) -> "MedicineProduct":
        """Находит или создаёт MedicineProduct для Product с product_type='medicines'."""
        from apps.catalog.models import MedicineProduct
        from django.utils.text import slugify

        medicine = getattr(product, "medicine_item", None)
        if medicine:
            return medicine

        base_slug = product.slug or slugify(product.name)
        slug = f"medicine-{base_slug}"
        i = 2
        while MedicineProduct.objects.filter(slug=slug).exists():
            slug = f"medicine-{base_slug}-{i}"
            i += 1
            
        medicine = MedicineProduct(
            base_product=product,
            name=product.name,
            slug=slug,
            description=product.description or "",
            category=product.category,
            brand=product.brand,
            price=product.price,
            currency=product.currency or "RUB",
            old_price=product.old_price,
            external_id=product.external_id or "",
            external_url=product.external_url or "",
            external_data=product.external_data or {},
            is_active=product.is_active,
            is_available=product.is_available,
            main_image=product.main_image or "",
            video_url=product.video_url or "",
        )
        medicine.save()
        product.medicine_item = medicine
        return medicine

    def _update_book_attributes(
        self, product: Product, attrs: Dict[str, Any], *, session: Optional[ScrapingSession] = None
    ) -> bool:
        """Обновляет книжные атрибуты в BookProduct."""
        if not any(
            k in attrs
            for k in ("isbn", "publisher", "pages", "cover_type", "language", "publication_year")
        ):
            return False
        book_product = self._get_book_product(product)
        updated = False
        if "isbn" in attrs and attrs["isbn"]:
            new_isbn = str(attrs["isbn"]).strip()
            digits = re.sub(r"\D", "", new_isbn)
            if (
                len(digits) in (10, 13)
                and "00000" not in new_isbn
                and "..." not in new_isbn
                and not book_product.isbn
            ):
                book_product.isbn = new_isbn
                updated = True
        if "publisher" in attrs and attrs["publisher"] and not book_product.publisher:
            book_product.publisher = attrs["publisher"]
            updated = True
        if "pages" in attrs and not book_product.pages:
            try:
                pages_val = int(attrs["pages"])
                if 0 < pages_val < 10000:
                    book_product.pages = pages_val
                    updated = True
            except (ValueError, TypeError):
                pass
        if "cover_type" in attrs and attrs["cover_type"] and not book_product.cover_type:
            book_product.cover_type = attrs["cover_type"]
            updated = True
        if "language" in attrs and attrs["language"] and not book_product.language:
            book_product.language = attrs["language"]
            updated = True
        if "publication_year" in attrs and attrs["publication_year"] and not book_product.publication_date:
            try:
                year = int(attrs["publication_year"])
                new_date = datetime.date(year, 1, 1)
                book_product.publication_date = new_date
                updated = True
            except (ValueError, TypeError):
                pass
        if updated:
            book_product.save()
        return updated

    def _update_jewelry_attributes(
        self, product: Product, attrs: Dict[str, Any], *, session: Optional[ScrapingSession] = None
    ) -> bool:
        """Обновляет атрибуты украшений в JewelryProduct."""
        if not any(
            k in attrs
            for k in (
                "jewelry_type",
                "material",
                "metal_purity",
                "stone_type",
                "carat_weight",
                "gender",
            )
        ):
            return False
        jewelry_product = self._get_jewelry_product(product)
        updated = False
        from decimal import Decimal

        valid_types = {"ring", "bracelet", "necklace", "earrings", "pendant"}
        if "jewelry_type" in attrs and attrs["jewelry_type"] and not jewelry_product.jewelry_type:
            v = str(attrs["jewelry_type"]).strip().lower()
            if v in valid_types:
                jewelry_product.jewelry_type = v
                updated = True
        if (
            "material" in attrs
            and attrs["material"]
            and not jewelry_product.material
        ):
            jewelry_product.material = str(attrs["material"]).strip()[:100]
            updated = True
        if (
            "metal_purity" in attrs
            and attrs["metal_purity"]
            and not jewelry_product.metal_purity
        ):
            jewelry_product.metal_purity = str(attrs["metal_purity"]).strip()[:50]
            updated = True
        if (
            "stone_type" in attrs
            and attrs["stone_type"]
            and not jewelry_product.stone_type
        ):
            jewelry_product.stone_type = str(attrs["stone_type"]).strip()[:100]
            updated = True
        if "carat_weight" in attrs and attrs["carat_weight"] is not None and jewelry_product.carat_weight is None:
            try:
                v = Decimal(str(attrs["carat_weight"]).strip().replace(",", "."))
                if v >= 0:
                    jewelry_product.carat_weight = v
                    updated = True
            except (ValueError, TypeError):
                pass
        if (
            "gender" in attrs
            and attrs["gender"]
            and not jewelry_product.gender
        ):
            jewelry_product.gender = str(attrs["gender"]).strip()[:10]
            updated = True
        if updated:
            jewelry_product.save()
        return updated

    def _update_medicine_attributes(
        self, product: Product, attrs: Dict[str, Any], *, session: Optional[ScrapingSession] = None
    ) -> bool:
        """Обновляет медицинские атрибуты в MedicineProduct."""
        medicine_keys = (
            "dosage_form", "active_ingredient", "prescription_required", "volume",
            "origin_country", "sgk_status", "administration_route", "prescription_type",
            "barcode", "atc_code", "nfc_code", "sgk_equivalent_code",
            "sgk_active_ingredient_code", "sgk_public_no", "shelf_life",
            "storage_conditions", "special_notes", "manufacturer"
        )
        if not any(k in attrs for k in medicine_keys):
            return False

        medicine_product = self._get_medicine_product(product)
        updated = False

        field_mapping = [
            ("dosage_form", "dosage_form", 100),
            ("active_ingredient", "active_ingredient", 300),
            ("volume", "volume", 100),
            ("origin_country", "origin_country", 500),
            ("sgk_status", "sgk_status", 500),
            ("administration_route", "administration_route", 500),
            ("prescription_type", "prescription_type", 500),
            ("barcode", "barcode", 100),
            ("atc_code", "atc_code", 100),
            ("nfc_code", "nfc_code", 100),
            ("sgk_equivalent_code", "sgk_equivalent_code", 100),
            ("sgk_active_ingredient_code", "sgk_active_ingredient_code", 100),
            ("sgk_public_no", "sgk_public_no", 100),
            ("shelf_life", "shelf_life", 200),
            ("storage_conditions", "storage_conditions", 500),
            ("special_notes", "special_notes", None),
            ("manufacturer", "manufacturer", 500),
        ]
        for attr_key, model_field, max_len in field_mapping:
            if attr_key not in attrs or not attrs[attr_key]:
                continue
            v = str(attrs[attr_key]).strip()
            if max_len:
                v = v[:max_len]
            if v and not getattr(medicine_product, model_field):
                setattr(medicine_product, model_field, v)
                updated = True

        if "prescription_required" in attrs:
            val = bool(attrs["prescription_required"])
            if val != medicine_product.prescription_required:
                medicine_product.prescription_required = val
                updated = True
                
        if updated:
            medicine_product.save()
        return updated

    def _update_perfumery_attributes(
        self, product: Product, attrs: Dict[str, Any], *, session: Optional[ScrapingSession] = None
    ) -> bool:
        perfumery_keys = (
            "volume",
            "fragrance_type",
            "fragrance_family",
            "gender",
            "top_notes",
            "heart_notes",
            "base_notes",
        )
        if not any(attrs.get(key) for key in perfumery_keys):
            return False

        perfumery_product = self._get_perfumery_product(product)
        updated = False

        simple_fields = {
            "volume": 50,
            "top_notes": 500,
            "heart_notes": 500,
            "base_notes": 500,
        }
        for field_name, max_length in simple_fields.items():
            value = str(attrs.get(field_name) or "").strip()
            if value and not getattr(perfumery_product, field_name):
                setattr(perfumery_product, field_name, value[:max_length])
                updated = True

        fragrance_type = self._normalize_perfume_type(str(attrs.get("fragrance_type") or ""))
        if fragrance_type and not perfumery_product.fragrance_type:
            perfumery_product.fragrance_type = fragrance_type
            updated = True

        fragrance_family = self._normalize_perfume_family(str(attrs.get("fragrance_family") or ""))
        if fragrance_family and not perfumery_product.fragrance_family:
            perfumery_product.fragrance_family = fragrance_family
            updated = True

        gender = self._normalize_perfume_gender(str(attrs.get("gender") or ""))
        if gender and not perfumery_product.gender:
            perfumery_product.gender = gender
            updated = True

        if attrs.get("volume_options") or attrs.get("component_types") or attrs.get("is_perfume_set") or attrs.get("gender_options"):
            external_data = (
                dict(perfumery_product.external_data)
                if isinstance(perfumery_product.external_data, dict)
                else {}
            )
            perfumery_meta = dict(external_data.get("perfumery_meta") or {})
            changed = False
            if attrs.get("volume_options") and perfumery_meta.get("volume_options") != attrs.get("volume_options"):
                perfumery_meta["volume_options"] = attrs.get("volume_options")
                changed = True
            if attrs.get("component_types") and perfumery_meta.get("component_types") != attrs.get("component_types"):
                perfumery_meta["component_types"] = attrs.get("component_types")
                changed = True
            if attrs.get("is_perfume_set") and perfumery_meta.get("is_perfume_set") is not True:
                perfumery_meta["is_perfume_set"] = True
                changed = True
            if attrs.get("gender_options") and perfumery_meta.get("gender_options") != attrs.get("gender_options"):
                perfumery_meta["gender_options"] = attrs.get("gender_options")
                changed = True
            if changed:
                external_data["perfumery_meta"] = perfumery_meta
                perfumery_product.external_data = external_data
                updated = True

        if updated:
            perfumery_product.save()
        return updated

    def _update_accessory_attributes(
        self, product: Product, attrs: Dict[str, Any], *, session: Optional[ScrapingSession] = None
    ) -> bool:
        if not any(attrs.get(key) for key in ("accessory_type", "material", "gender", "cinsiyet")):
            return False

        accessory_product = self._get_accessory_product(product)
        updated = False

        gender_value = self._normalize_perfume_gender(str(attrs.get("gender") or attrs.get("cinsiyet") or ""))
        if gender_value and not accessory_product.gender:
            accessory_product.gender = gender_value
            accessory_product.save(update_fields=["gender"])
            updated = True
        return updated

    def _upsert_medicine_analog_reference(
        self,
        product: MedicineProduct,
        *,
        name: str,
        barcode: str,
        atc_code: str,
        sgk_equivalent_code: str,
        external_id: str,
        source: str,
        source_tab: str,
        analog_product: Optional[MedicineProduct] = None,
    ) -> MedicineAnalog:
        """Сохраняет явную строку аналога из Eşdeğeri / SGK Eşdeğeri."""
        barcode = str(barcode or "").strip()
        external_id = str(external_id or "").strip()
        source = str(source or "").strip()
        atc_code = str(atc_code or "").strip()
        sgk_equivalent_code = str(sgk_equivalent_code or "").strip()
        source_tab = str(source_tab or "").strip()
        name = str(name or "").strip()

        qs = MedicineAnalog.objects.filter(product=product, source=source[:100])
        analog = None
        if external_id:
            analog = qs.filter(external_id=external_id[:200]).first()
        if analog is None and barcode:
            analog = qs.filter(barcode=barcode[:50]).first()
        if analog is None and name:
            analog = qs.filter(name=name[:500], source_tab=source_tab[:100]).first()
        if analog is None:
            analog = MedicineAnalog(product=product, source=source[:100])

        changed = False
        field_values = {
            "name": name[:500],
            "barcode": barcode[:50],
            "atc_code": atc_code[:20],
            "sgk_equivalent_code": sgk_equivalent_code[:100],
            "external_id": external_id[:200],
            "source_tab": source_tab[:100],
        }
        if analog_product is not None:
            field_values["analog_product"] = analog_product

        # Штрихкод или ссылку, занятые другой строкой этого товара, не переносим: у двух упаковок
        # IBUCOLD источник поменял штрихкоды местами (04.11.2026), и запись падала на уникальности.
        analog.conflicting_fields = []
        for field_name in ("barcode", "external_id"):
            value = field_values[field_name]
            if (value and getattr(analog, field_name) != value
                    and qs.filter(**{field_name: value}).exclude(pk=analog.pk).exists()):
                self.logger.warning(
                    "Аналог %s товара %s: %s %s уже у другой строки, не переносится",
                    name, product.pk, field_name, value,
                )
                field_values[field_name] = ""
                analog.conflicting_fields.append(field_name)

        for field_name, value in field_values.items():
            if value and getattr(analog, field_name) != value:
                setattr(analog, field_name, value)
                changed = True

        if analog.pk is None:
            analog.save()
        elif changed:
            analog.save(
                update_fields=[
                    "name",
                    "barcode",
                    "atc_code",
                    "sgk_equivalent_code",
                    "external_id",
                    "source_tab",
                    "analog_product",
                ]
            )
        return analog

    def _link_medicine_analog_reference(
        self,
        analog: MedicineAnalog,
        analog_product: MedicineProduct,
        *,
        barcode: str,
        atc_code: str,
        sgk_equivalent_code: str,
    ) -> None:
        changed = False
        if analog.analog_product_id != analog_product.pk:
            analog.analog_product = analog_product
            changed = True
        if barcode and not analog.barcode:
            analog.barcode = barcode[:50]
            changed = True
        if atc_code and not analog.atc_code:
            analog.atc_code = atc_code[:20]
            changed = True
        if sgk_equivalent_code and not analog.sgk_equivalent_code:
            analog.sgk_equivalent_code = sgk_equivalent_code[:100]
            changed = True
        if changed:
            analog.save(update_fields=["analog_product", "barcode", "atc_code", "sgk_equivalent_code"])

    def _find_existing_medicine_analog_product(
        self,
        *,
        name: str,
        barcode: str,
        external_id: str,
        url: str = "",
    ) -> Optional[Product]:
        if barcode:
            med = MedicineProduct.objects.filter(barcode=barcode).select_related("base_product").first()
            if med and med.base_product:
                return med.base_product
            product = Product.objects.filter(barcode=barcode, product_type="medicines").first()
            if product:
                return product

        if external_id:
            product = Product.objects.filter(external_id=external_id, product_type="medicines").first()
            if product:
                return product
            med = MedicineProduct.objects.filter(external_id=external_id).select_related("base_product").first()
            if med and med.base_product:
                return med.base_product
            url_marker = f"/ilaclar/{external_id}"
            product = Product.objects.filter(
                product_type="medicines",
                external_url__regex=_ilacfiyati_page_regex(url_marker),
            ).first()
            if product:
                return product

        if url:
            product = Product.objects.filter(
                product_type="medicines",
                external_url=url,
            ).first()
            if product:
                return product

        return Product.objects.filter(name__iexact=name, product_type="medicines").first()

    def _process_medicine_analogs(
        self, product: Product, scraped_product: ScrapedProduct, session: ScrapingSession
    ) -> None:
        """Обрабатывает спарсенные аналоги (создает заглушки, если их нет)."""
        analogs = list(getattr(scraped_product, "analogs", None) or [])
        fetch_errors = max(0, int(getattr(scraped_product, "analog_fetch_errors", 0) or 0))
        self._increment_session_counter(session, "analog_errors", fetch_errors)
        if not analogs:
            return

        medicine_product = self._get_medicine_product(product)
        active_ingredient = medicine_product.active_ingredient
        atc_code = medicine_product.atc_code

        for analog_data in analogs:
            self._increment_session_counter(session, "analogs_found")
            analog_name = analog_data.get('name')
            if not analog_name:
                self._increment_session_counter(session, "analog_errors")
                continue

            try:
                # Своя точка сохранения: без неё ошибка одного аналога ломает транзакцию
                # обновления IlacFiyati, и вся карточка молча откатывается (04.11.2026).
                with transaction.atomic():
                    analog_url = analog_data.get('url', '')
                    analog_external_id = str(
                        analog_data.get("external_id")
                        or (urlparse(analog_url).path.rstrip("/").split("/")[-1] if analog_url else "")
                        or ""
                    ).strip()
                    analog_barcode = str(analog_data.get("barcode") or "").strip()
                    analog_atc_code = str(analog_data.get("atc_code") or "").strip()
                    analog_sgk_code = str(analog_data.get("sgk_equivalent_code") or "").strip()
                    analog_source_tab = str(analog_data.get("source_tab") or "").strip()

                    analog_ref = self._upsert_medicine_analog_reference(
                        medicine_product,
                        name=analog_name,
                        barcode=analog_barcode,
                        atc_code=analog_atc_code or atc_code,
                        sgk_equivalent_code=analog_sgk_code,
                        external_id=analog_external_id,
                        source=scraped_product.source,
                        source_tab=analog_source_tab,
                    )
                    # Связь по отброшенному штрихкоду/ссылке привязала бы строку к чужой упаковке.
                    if getattr(analog_ref, "conflicting_fields", None):
                        continue

                    # Проверяем, существует ли уже такой препарат. Коды надежнее названия:
                    # названия на ilacfiyati часто отличаются процентами, пробелами и упаковкой.
                    existing = self._find_existing_medicine_analog_product(
                        name=analog_name,
                        barcode=analog_barcode,
                        external_id=analog_external_id,
                        url=analog_url,
                    )
                    if existing:
                        med = self._get_medicine_product(existing)
                        updated = False
                        # ATC и вещество родителя — только заглушке (полная карточка их
                        # заменит своими). У готовой карточки чужой код в пустом поле
                        # позже расходился с источником, и парсер её пропускал.
                        inherit = (existing.external_data or {}).get("is_stub") is True
                        own_atc_code = analog_atc_code or (atc_code if inherit else "")
                        if analog_barcode and not med.barcode:
                            med.barcode = analog_barcode[:100]
                            updated = True
                        if inherit and active_ingredient and not med.active_ingredient:
                            med.active_ingredient = active_ingredient
                            updated = True
                        if own_atc_code and not med.atc_code:
                            med.atc_code = own_atc_code[:100]
                            updated = True
                        if analog_sgk_code and not med.sgk_equivalent_code:
                            med.sgk_equivalent_code = analog_sgk_code[:100]
                            updated = True
                        if updated:
                            med.save()
                        self._link_medicine_analog_reference(
                            analog_ref,
                            med,
                            barcode=analog_barcode,
                            atc_code=analog_atc_code or atc_code,
                            sgk_equivalent_code=analog_sgk_code,
                        )
                        self._increment_session_counter(session, "analog_links_saved")
                        continue

                    # Если не существует, создаем базовую заглушку. Явная ссылка
                    # достаточна для связи даже без active_ingredient/ATC у основной карточки.
                    stub_scraped = ScrapedProduct(
                        name=analog_name,
                        price=analog_data.get('price'),
                        url=analog_url,
                        category=scraped_product.category,
                        source=scraped_product.source,
                        external_id=analog_external_id,
                        barcode=analog_barcode,
                        is_available=True,
                        attributes={
                            'is_stub': True,
                            'active_ingredient': active_ingredient,
                            'atc_code': analog_atc_code or atc_code,
                            'barcode': analog_barcode,
                            'sgk_equivalent_code': analog_sgk_code,
                        }
                    )
                    _, created_product = self._create_new_product(session, stub_scraped)
                    created_med = self._get_medicine_product(created_product)
                    self._link_medicine_analog_reference(
                        analog_ref,
                        created_med,
                        barcode=analog_barcode,
                        atc_code=analog_atc_code or atc_code,
                        sgk_equivalent_code=analog_sgk_code,
                    )
                    self._increment_session_counter(session, "analog_stubs_created")
                    self._increment_session_counter(session, "analog_links_saved")
            except Exception as e:
                self._increment_session_counter(session, "analog_errors")
                self.logger.exception("Ошибка сохранения аналога %s: %s", analog_name, e)

    @staticmethod
    def _has_medicine_analog_work(scraped_product: ScrapedProduct) -> bool:
        return bool(
            getattr(scraped_product, "analogs", None)
            or getattr(scraped_product, "analog_fetch_errors", 0)
        )

    @staticmethod
    def _increment_session_counter(
        session: Optional[ScrapingSession],
        field_name: str,
        amount: int = 1,
    ) -> None:
        if session is None or amount <= 0:
            return
        setattr(session, field_name, int(getattr(session, field_name, 0) or 0) + amount)

    def _update_product_attributes(
        self,
        product: Product,
        attrs: Dict[str, Any],
        *,
        session: Optional[ScrapingSession] = None,
    ) -> bool:
        """Обновляет атрибуты товара из словаря.

        Специфичные поля типа (книги, украшения) — через реестр _ATTRIBUTE_UPDATE_HANDLER_NAMES.
        Общие поля (weight, SEO, OG) записываются в Product.
        """
        updated = False
        handler_name = _ATTRIBUTE_UPDATE_HANDLER_NAMES.get(product.product_type)
        if handler_name:
            handler = getattr(self, handler_name, None)
            if handler:
                updated = handler(product, attrs, session=session)

        if product.product_type == "furniture":
            from apps.catalog.models import FurnitureProduct
            from apps.catalog.services.furniture_attributes import sync_furniture_dynamic_attributes

            target = product.domain_item
            if isinstance(target, FurnitureProduct):
                updated = bool(sync_furniture_dynamic_attributes(target, attrs)) or updated

        if product.product_type in ("medicines", "supplements"):
            updated = self._assign_manufacturer_brand(product, attrs) or updated

        # --- Общие поля → Product ---

        # Weight (e.g. "0,441" kg from ummaland)
        if "weight" in attrs and attrs["weight"] and product.weight_value is None:
            try:
                weight_str = str(attrs["weight"]).strip().replace(",", ".")
                weight_val = float(weight_str)
                if weight_val >= 0:
                    product.weight_value = weight_val
                    product.weight_unit = "kg"
                    updated = True
            except (ValueError, TypeError):
                pass

        gender_value = self._normalize_perfume_gender(str(attrs.get("gender") or attrs.get("cinsiyet") or ""))
        if gender_value and not product.gender:
            product.gender = gender_value
            updated = True

        # SEO источника может быть турецким, русским или смешанным. Не выдаём его за
        # RU/EN SEO магазина: сохраняем отдельно как сырьё для AI и аудита.
        og_keys = {
            "og_image_url": "source_og_image_url",
            "og_title": "source_og_title",
            "og_description": "source_og_description",
            "meta_title": "source_meta_title",
            "meta_description": "source_meta_description",
            "meta_keywords": "source_meta_keywords",
        }
        og_has_data = any(k in attrs and attrs[k] for k in og_keys)
        if og_has_data:
            if "seo_data" not in product.external_data:
                product.external_data["seo_data"] = {}
            for attr_key, data_key in og_keys.items():
                if attr_key in attrs and attrs[attr_key] and product.external_data["seo_data"].get(data_key) != attrs[attr_key]:
                    product.external_data["seo_data"][data_key] = attrs[attr_key]
                    updated = True

        return updated

    def _assign_manufacturer_brand(self, product: Product, attrs: Dict[str, Any]) -> bool:
        """Лекарства и БАДы: бренд = производитель, если бренда нет или стоит «Другое»."""
        from apps.catalog.utils.manufacturer_brands import (
            OTHER_BRAND_SLUG,
            get_or_create_manufacturer_brand,
        )

        manufacturer = str(attrs.get("manufacturer") or "").strip()
        if not manufacturer or (product.brand_id and product.brand.slug != OTHER_BRAND_SLUG):
            return False
        brand = get_or_create_manufacturer_brand(manufacturer, product.product_type)
        if brand is None:
            return False
        product.brand = brand
        domain = product.domain_item
        if domain is not product and (not domain.brand_id or domain.brand.slug == OTHER_BRAND_SLUG):
            type(domain).objects.filter(pk=domain.pk).update(brand=brand)
            domain.brand = brand
        return True

    def _create_new_product(
        self, session: ScrapingSession, scraped_product: ScrapedProduct
    ) -> Tuple[str, Product]:
        """Создает новый товар."""
        # Преобразуем в формат ProductData для CatalogNormalizer
        from apps.vapi.client import ProductData

        if str(scraped_product.source or "").strip().lower() == "ilacfiyati":
            from .medicine_categories import MedicineCategoryConflict, validate_new_medicine

            try:
                validate_new_medicine(scraped_product)
            except MedicineCategoryConflict as exc:
                scraped_product._medicine_import_skip_reason = str(exc)
                self.logger.warning("New medicine import skipped: reason=%s", exc)
                return "skipped", None

        medicine_category = None
        if getattr(scraped_product, "_medicine_category_root", None) is not None:
            from .medicine_categories import resolve_medicine_category

            medicine_category = resolve_medicine_category(scraped_product)

        if getattr(scraped_product, "_medicine_media_deferred", False):
            self._normalize_scraped_media(session, scraped_product)
            scraped_product._medicine_media_deferred = False

        if medicine_category is not None:
            scraped_product.category = medicine_category.slug

        resolved_product_type = None
        if scraped_product.category:
            _, resolved_product_type = resolve_category_and_product_type(scraped_product.category)
        prepared_attrs = self._prepare_scraped_attributes(scraped_product, resolved_product_type)

        # Новый бренд со страницы создаётся заранее: нормализатор только ищет
        # существующий, и без этого товар получал заглушку «Другое».
        brand_name = None
        if scraped_product.brand and resolved_product_type not in BRAND_CLEAR_PRODUCT_TYPES:
            brand = get_or_create_scraped_brand(scraped_product.brand, resolved_product_type)
            brand_name = brand.name if brand else None

        product_data = ProductData(
            id=scraped_product.external_id,
            name=scraped_product.name,
            description=scraped_product.description,
            price=float(scraped_product.price) if scraped_product.price else None,
            old_price=getattr(scraped_product, "old_price", None),
            currency=scraped_product.currency,
            category=scraped_product.category,
            brand=brand_name,
            images=scraped_product.images,
            url=scraped_product.url,
            availability=scraped_product.is_available,
            metadata={
                "source": scraped_product.source,
                "scraped_at": scraped_product.scraped_at,
                "attributes": prepared_attrs,
                "stock_quantity": scraped_product.stock_quantity,
                # Оригинал источника для шаблона названия (см. _update_existing_product_impl).
                **({"source_name": scraped_product.name} if scraped_product.source in SOURCE_NAME_SOURCES else {}),
            },
            barcode=scraped_product.barcode,
        )

        # Создаем товар через CatalogNormalizer
        product = self.catalog_normalizer.normalize_product(product_data)

        if product.product_type == "medicines" and prepared_attrs.get("is_stub"):
            if not isinstance(product.external_data, dict):
                product.external_data = {}
            if product.external_data.get("is_stub") is not True:
                product.external_data["is_stub"] = True
                product.save(update_fields=["external_data"])

        # «Новинка» — только для недавно добавленного товара: повторный парсинг
        # старого товара не должен снова вешать бейдж (было ~20 тыс. «новинок»).
        new_badge_cutoff = timezone.now() - datetime.timedelta(days=int(getattr(settings, "NEW_BADGE_DAYS", 30)))
        if not product.is_new and product.created_at and product.created_at >= new_badge_cutoff:
            product.is_new = True
            product.save(update_fields=["is_new"])

        # Дефолтный остаток для parser-driven товаров: 1000, если парсер не передал точный stock.
        if (product.is_available and not product.stock_quantity
                and scraped_product.source != "ilacfiyati"):
            product.stock_quantity = DEFAULT_ASSUMED_STOCK_QUANTITY
            product.save(update_fields=["stock_quantity"])

        # Для типов из BRAND_CLEAR_PRODUCT_TYPES убираем бренд, если проставился
        if product.product_type in BRAND_CLEAR_PRODUCT_TYPES and product.brand:
            product.brand = None
            product.save(update_fields=["brand"])

        # Обновляем дополнительные атрибуты (ISBN, SEO, вес и т.д.)
        # normalize_product уже вызвал _sync_product_fields_from_metadata, но
        # _update_product_attributes дополнительно заполняет SEO поля и вес,
        # а также создаёт доменные объекты (BookProduct, JewelryProduct и т.д.).
        if prepared_attrs:
            if self._update_product_attributes(product, prepared_attrs, session=session):
                product.save()

        # Нормализатор резолвит категорию/бренд по строкам. Для явно выбранных
        # значений задачи этого недостаточно: закрепляем точные FK после всей
        # create-логики, включая очистку бренда для отдельных типов товаров.
        self._apply_authoritative_product_overrides(product, scraped_product)

        self._flag_new_hospital_medicine(product, scraped_product)

        # Автозапчасти: артикул, OEM-номера и применимость — в свои таблицы.
        sync_auto_part_data(product, scraped_product)
        enqueue_auto_part_card(product)

        # Обрабатываем аналоги, если это медицина
        if product.product_type == "medicines" and self._has_medicine_analog_work(scraped_product):
            self._process_medicine_analogs(product, scraped_product, session)

        # После создания доменной модели нужно переназначить галерею на неё, а не на Product.
        # normalize_product вызывал _normalize_product_images до появления domain_item,
        # поэтому изображения могли сохраниться как ProductImage и быть невидимыми для BookProduct и др.
        # Здесь повторно вызываем нормализацию медиа: теперь product.domain_item указывает
        # на конкретную доменную модель, и все изображения попадут в её gallery (BookProductImage и т.п.).
        if scraped_product.images:
            try:
                self.catalog_normalizer._normalize_product_images(product, scraped_product.images)
            except Exception as e:
                self.logger.warning(
                    "Failed to re-normalize media for new product %s (external_id=%s): %s",
                    product.pk,
                    scraped_product.external_id,
                    e,
                )

        # Авторы привязаны к BookProduct — сохраняем всегда, не зависит от updated
        if (
            prepared_attrs
            and "author" in prepared_attrs
            and product.product_type == "books"
        ):
            try:
                author_str = prepared_attrs["author"]
                if author_str:
                    book_product = self._get_book_product(product)
                    book_product.book_authors.all().delete()

                    author_names = [a.strip() for a in author_str.split(",") if a.strip()]
                    for idx, name in enumerate(author_names):
                        author = self._normalize_and_get_author(name)
                        if author:
                            ProductAuthor.objects.create(
                                product=book_product, author=author, sort_order=idx
                            )
            except Exception as e:
                self.logger.error(
                    f"Ошибка при добавлении авторов для нового товара {product.id}: {e}"
                )

        return "created", product

    def _flag_new_hospital_medicine(self, product: Product, scraped_product: ScrapedProduct) -> None:
        """Новое лекарство IlacFiyati, похожее на больничное, получает «Больничный препарат».

        Только при создании (TD-047): у существующих лекарств флажок парсер не ставит и не
        снимает — ручная отметка владельца главнее. Правило — apps.catalog.hospital_rule.
        """
        if product.product_type != "medicines" or not self._is_ilacfiyati(scraped_product):
            return
        from apps.catalog.hospital_rule import hospital_medicine_group

        attrs = scraped_product.attributes or {}
        # У заглушки аналога ATC унаследован от родителя — ей верим только по названию.
        atc_code = "" if attrs.get("is_stub") else attrs.get("atc_code")
        group = hospital_medicine_group(scraped_product.name, atc_code)
        if not group:
            return
        medicine = self._get_medicine_product(product)
        if medicine.is_hospital:
            return
        MedicineProduct.objects.filter(pk=medicine.pk).update(is_hospital=True)
        medicine.is_hospital = True
        self.logger.info("Новое лекарство %s отмечено как больничное: %s", product.pk, group)

    def _update_scraper_stats(
        self,
        config: ScraperConfig,
        session: ScrapingSession,
        success: bool,
        source_item_gone: bool = False,
    ):
        """Обновляет статистику парсера.

        Пишет только поля статистики: config загружен в начале задачи, и полный
        save() через десятки минут откатывал бы правки админа (включение,
        прокси, cookies). Успех снимает «Ошибку» и её текст — статус «Активен»
        нужен проверкам наличия и обновлению карточек, — но не трогает
        «Обслуживание»/«Неактивен», выставленные вручную.
        """
        from django.db.models import F

        now = timezone.now()
        updates: Dict[str, Any] = {
            "total_runs": F("total_runs") + 1,
            "last_run_at": now,
        }
        if success:
            updates.update(
                successful_runs=F("successful_runs") + 1,
                last_success_at=now,
                total_products_scraped=F("total_products_scraped") + session.products_found,
                last_error_at=None,
                last_error_message="",
            )
        elif not source_item_gone:
            updates.update(
                last_error_at=now,
                last_error_message=session.error_message,
                status="error",
            )

        configs = ScraperConfig.objects.filter(pk=config.pk)
        configs.update(**updates)
        if success:
            configs.filter(status="error").update(status="active")
        config.refresh_from_db(
            fields=[
                "total_runs", "last_run_at", "successful_runs", "last_success_at",
                "total_products_scraped", "last_error_at", "last_error_message", "status",
            ]
        )

    def _extract_search_query(self, url: str) -> Optional[str]:
        """Извлекает поисковый запрос из URL."""
        from urllib.parse import urlparse, parse_qs

        try:
            parsed = urlparse(url)
            query_params = parse_qs(parsed.query)

            # Пробуем разные параметры поиска
            for param in ["q", "query", "search", "searchTerm", "arama"]:
                if param in query_params:
                    return query_params[param][0]
        except Exception:
            pass

        return None


class DeduplicationService:
    """Сервис дедупликации товаров между API и парсерами."""

    SCORE_THRESHOLD = 60.0
    STRONG_MATCH_FIELDS = ("external_id", "external_url", "barcode", "sku", "gtin", "mpn")

    def __init__(self):
        self.logger = logging.getLogger(__name__)

    # Поля, которые реально нужны сравнению. Полная загрузка всех товаров
    # (описания, external_data лекарств) не помещалась в лимит воркера.
    SCAN_FIELDS = (
        "id", "name", "product_type", "category_id", "brand_id", "created_at", "updated_at",
        *STRONG_MATCH_FIELDS,
    )
    SCAN_EXTERNAL_KEYS = ("source", "source_variant_id", "source_variant_slug")

    @staticmethod
    def _safe_external_data(product: Product) -> Dict[str, Any]:
        light = getattr(product, "_dedup_external_data", None)
        if light is not None:
            return light
        return product.external_data if isinstance(product.external_data, dict) else {}

    @classmethod
    def _is_shadow_variant_product(cls, product: Product) -> bool:
        external = cls._safe_external_data(product)
        return bool(external.get("source_variant_id") or external.get("source_variant_slug"))

    @staticmethod
    def _normalize_text(value: str) -> str:
        return re.sub(r"\s+", " ", (value or "").strip()).casefold()

    def _source_priority(self, product: Product) -> int:
        source = str(self._safe_external_data(product).get("source") or "").strip().casefold()
        if source == "api":
            return 300
        if source:
            return 200
        return 100

    def _choose_canonical_product(self, left: Product, right: Product) -> Tuple[Product, Product]:
        left_priority = self._source_priority(left)
        right_priority = self._source_priority(right)
        if left_priority != right_priority:
            return (left, right) if left_priority > right_priority else (right, left)
        if (left.updated_at or left.created_at) != (right.updated_at or right.created_at):
            left_dt = left.updated_at or left.created_at
            right_dt = right.updated_at or right.created_at
            return (left, right) if left_dt <= right_dt else (right, left)
        return (left, right) if left.pk <= right.pk else (right, left)

    def _build_pair_key(self, left: Product, right: Product) -> str:
        low_id, high_id = sorted([left.pk, right.pk])
        return f"{low_id}:{high_id}"

    def _compare_products(self, left: Product, right: Product) -> Optional[Dict[str, Any]]:
        score = 0.0
        reasons: List[str] = []
        signals: Dict[str, Any] = {}

        left_name = self._normalize_text(left.name)
        right_name = self._normalize_text(right.name)
        if left_name and left_name == right_name:
            score += 35.0
            reasons.append("Совпадает нормализованное название")
            signals["normalized_name"] = left_name

        for field_name, field_score, reason in (
            ("external_id", 100.0, "Совпадает внешний ID"),
            ("external_url", 90.0, "Совпадает внешняя ссылка"),
            ("barcode", 95.0, "Совпадает штрихкод"),
            ("sku", 75.0, "Совпадает SKU"),
            ("gtin", 95.0, "Совпадает GTIN"),
            ("mpn", 85.0, "Совпадает MPN"),
        ):
            left_value = self._normalize_text(getattr(left, field_name, ""))
            right_value = self._normalize_text(getattr(right, field_name, ""))
            if left_value and left_value == right_value:
                score += field_score
                reasons.append(reason)
                signals[field_name] = left_value

        if left.brand_id and right.brand_id and left.brand_id == right.brand_id:
            score += 15.0
            reasons.append("Совпадает бренд")
            signals["brand_id"] = left.brand_id

        if left.category_id and right.category_id and left.category_id == right.category_id:
            score += 10.0
            reasons.append("Совпадает категория")
            signals["category_id"] = left.category_id

        if left.product_type and right.product_type and left.product_type == right.product_type:
            score += 10.0
            reasons.append("Совпадает тип товара")
            signals["product_type"] = left.product_type

        left_source = str(self._safe_external_data(left).get("source") or "").strip()
        right_source = str(self._safe_external_data(right).get("source") or "").strip()
        if left_source and right_source and left_source != right_source:
            score += 5.0
            reasons.append("Товары пришли из разных источников")
            signals["source_pair"] = sorted([left_source, right_source])

        has_strong_identifier = any(field in signals for field in self.STRONG_MATCH_FIELDS)
        has_contextual_match = any(field in signals for field in ("brand_id", "category_id", "product_type"))

        qualifies = has_strong_identifier or (
            signals.get("normalized_name") and has_contextual_match and score >= self.SCORE_THRESHOLD
        )
        if not qualifies:
            return None

        canonical_product, duplicate_product = self._choose_canonical_product(left, right)
        return {
            "pair_key": self._build_pair_key(left, right),
            "score": score,
            "reasons": reasons,
            "signals": signals,
            "canonical_product": canonical_product,
            "duplicate_product": duplicate_product,
        }

    def find_duplicates(self) -> List[Dict[str, Any]]:
        """Находит кандидатов в дубликаты товаров по набору сигналов."""
        candidates: List[Dict[str, Any]] = []
        seen_pair_keys: set[str] = set()
        from django.db.models.fields.json import KT

        queryset = Product.objects.only(*self.SCAN_FIELDS).annotate(
            **{f"dedup_{key}": KT(f"external_data__{key}") for key in self.SCAN_EXTERNAL_KEYS}
        )
        products = []
        for product in queryset.iterator(chunk_size=2000):
            # Только нужные ключи external_data, без загрузки всего JSON.
            product._dedup_external_data = {
                key: getattr(product, f"dedup_{key}")
                for key in self.SCAN_EXTERNAL_KEYS
                if getattr(product, f"dedup_{key}")
            }
            if not self._is_shadow_variant_product(product):
                products.append(product)

        buckets: Dict[Tuple[str, str], List[Product]] = {}
        for product in products:
            for field_name in ("external_id", "external_url", "barcode", "sku", "gtin", "mpn"):
                value = self._normalize_text(getattr(product, field_name, ""))
                if value:
                    buckets.setdefault((field_name, value), []).append(product)

            normalized_name = self._normalize_text(product.name)
            if normalized_name:
                buckets.setdefault(("name", normalized_name), []).append(product)

        for grouped_products in buckets.values():
            if len(grouped_products) < 2:
                continue
            unique_products = {product.pk: product for product in grouped_products}
            products_list = list(unique_products.values())
            for index, left in enumerate(products_list):
                for right in products_list[index + 1 :]:
                    pair_key = self._build_pair_key(left, right)
                    if pair_key in seen_pair_keys:
                        continue
                    seen_pair_keys.add(pair_key)
                    comparison = self._compare_products(left, right)
                    if comparison:
                        candidates.append(comparison)

        candidates.sort(key=lambda item: (-item["score"], item["pair_key"]))
        return candidates

    def store_candidates(self, duplicates: List[Dict[str, Any]]) -> Dict[str, int]:
        """Создаёт/обновляет кандидатов в дубликаты для ручной модерации."""
        created = 0
        updated = 0

        for duplicate in duplicates:
            pair_key = duplicate["pair_key"]
            defaults = {
                "canonical_product": duplicate["canonical_product"],
                "duplicate_product": duplicate["duplicate_product"],
                "canonical_product_name": duplicate["canonical_product"].name,
                "duplicate_product_name": duplicate["duplicate_product"].name,
                "score": duplicate["score"],
                "reasons": duplicate["reasons"],
                "signals": duplicate["signals"],
            }
            candidate, was_created = ProductDuplicateCandidate.objects.get_or_create(
                pair_key=pair_key,
                defaults=defaults,
            )
            if was_created:
                created += 1
                continue

            for field_name, value in defaults.items():
                setattr(candidate, field_name, value)
            if candidate.status == "merged":
                candidate.status = "pending"
                candidate.reviewer = None
                candidate.reviewed_at = None
                candidate.merged_at = None
                candidate.moderator_note = ""
            candidate.save(
                update_fields=[
                    "canonical_product",
                    "duplicate_product",
                    "canonical_product_name",
                    "duplicate_product_name",
                    "score",
                    "reasons",
                    "signals",
                    "status",
                    "reviewer",
                    "reviewed_at",
                    "merged_at",
                    "moderator_note",
                    "updated_at",
                ]
            )
            updated += 1

        return {"created": created, "updated": updated}

    def merge_duplicates(self, api_product_id: int, scraped_product_ids: List[int]) -> bool:
        """Объединяет дубликаты товаров, оставляя основной товар."""
        try:
            with transaction.atomic():
                api_product = Product.objects.get(id=api_product_id)
                if self._is_shadow_variant_product(api_product):
                    self.logger.warning(
                        "Нельзя объединять теневой variant Product как основной товар: %s",
                        api_product_id,
                    )
                    return False
                scraped_products = Product.objects.filter(id__in=scraped_product_ids)

                # Собираем дополнительную информацию из спарсенных товаров
                additional_images = []
                additional_sources = []
                merged_any = False

                for scraped_product in scraped_products:
                    if self._is_shadow_variant_product(scraped_product):
                        self.logger.warning(
                            "Пропускаем объединение теневого variant Product %s в товар %s",
                            scraped_product.pk,
                            api_product.pk,
                        )
                        continue

                    # Собираем изображения
                    if (
                        scraped_product.main_image
                        and scraped_product.main_image != api_product.main_image
                    ):
                        additional_images.append(scraped_product.main_image)

                    # Собираем информацию об источниках
                    additional_sources.append(
                        {
                            "source": scraped_product.external_data.get("source"),
                            "url": scraped_product.external_url,
                            "last_seen": scraped_product.updated_at.isoformat(),
                        }
                    )

                    # Удаляем спарсенный товар
                    scraped_product.delete()
                    merged_any = True

                if not merged_any:
                    self.logger.warning(
                        "Объединение дублей остановлено: для товара %s не найдено допустимых кандидатов",
                        api_product.pk,
                    )
                    return False

                # Обновляем API товар дополнительной информацией
                if "additional_images" not in api_product.external_data:
                    api_product.external_data["additional_images"] = []
                api_product.external_data["additional_images"].extend(additional_images)

                if "scraped_sources" not in api_product.external_data:
                    api_product.external_data["scraped_sources"] = []
                api_product.external_data["scraped_sources"].extend(additional_sources)

                api_product.save()

                self.logger.info(f"Объединены дубликаты для товара {api_product.name}")
                return True

        except Exception as e:
            self.logger.error(f"Ошибка при объединении дубликатов: {e}")
            return False

    def merge_candidate(self, candidate: ProductDuplicateCandidate, *, reviewer=None) -> bool:
        """Объединяет кандидата, если он был одобрен модератором."""
        if candidate.status != "approved":
            self.logger.warning(
                "Попытка объединить кандидата %s без статуса approved", candidate.pk
            )
            return False
        if not candidate.canonical_product_id or not candidate.duplicate_product_id:
            self.logger.warning(
                "Кандидат %s не может быть объединён: потеряна ссылка на товары", candidate.pk
            )
            return False

        success = self.merge_duplicates(candidate.canonical_product_id, [candidate.duplicate_product_id])
        if not success:
            return False

        candidate.status = "merged"
        candidate.reviewer = reviewer
        candidate.reviewed_at = timezone.now()
        candidate.merged_at = timezone.now()
        candidate.save(update_fields=["status", "reviewer", "reviewed_at", "merged_at", "updated_at"])
        return True
