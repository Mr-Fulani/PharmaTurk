"""
Единая резолюция карточки товара/услуги по slug для SSR и клиентов.

Контракт ответа 200:
  - product_type: str — нормализованный тип с дефисами (как на фронте).
  - canonical_path: str — путь без префикса локали, с ведущим /product/...
  - payload: dict — тело того же detail, что и у соответствующего ViewSet.retrieve.
  - source: str — откуда взят объект (отладка): generic_product, domain_clothing, ...
  - related_links: list[{name, path}] — до 8 товаров той же категории для SSR-перелинковки
    (см. build_related_links); у услуг пустой.
  - drug_group: {slug, name, latin} | None — страница препарата (/drugs/<slug>) для
    медикамента, форма которого на ней есть (services/medicine_groups.py).
  - shipping_rates: {валюта: сумма} | None — доставка 5 USD в валютах цены для
    OfferShippingDetails (см. build_shipping_rates); у мебели, лекарств и услуг None.
  - origin_country_code: str — страна, из которой товар едет: «TR» у всего каталога, «GB» у
    Myvitamins (см. build_origin_country_code); не «TR» — страница не пишет «из Турции».
  - marketplace_excluded: bool — бренд товара не выгружается на товарные площадки
    (см. build_marketplace_excluded): страница не отдаёт цену в товарной разметке.
  - redirect_permanent: bool — false, когда canonical_path ведёт со скрытого дубля на
    показанный (шаг 5): фронт отдаёт временный редирект, а не 301.
  - redirect_active_variant_slug: str — цвет показанной карточки для такого редиректа.

Порядок поиска (зафиксирован; при смене — обновить тесты и комментарий):
  1) Доменные ViewSet в порядке, согласованном с urls.py. Важно: раньше generic Product
     шёл первым и shadow-строка с тем же slug перекрывала ShoeProduct/ClothingProduct —
     в payload не попадали variants / размерные ряды.
  2) Product (generic каталог): активные, без теневых вариантов в external_data,
     с тем же queryset, что у ProductViewSet.
  3) Service (uslugi).
  4) ProductSlugHistory: старый slug → товар по текущему slug (canonical_path
     отличается от запрошенного → фронт отдаёт 301).
  5) Скрытый дубль у другого продавца (docs/CROSS_SOURCE_DUPLICATES.md): карточка или
     цвет, скрытые как дубль, → показанный товар с временным редиректом (307): цены
     могут поменяться местами, и адрес снова станет основным.

Query-параметры пробрасываются через исходный request (в т.ч. active_variant_slug
для electronics и др., где serializer читает context из view).

Синхронизация с фронтом: BASE_PRODUCT_TYPES и TYPES_NEEDING_PATH должны совпадать
с frontend/src/lib/product.ts; build_canonical_path — с frontend/src/lib/urls.ts buildProductUrl.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.core.cache import cache
from django.http import Http404, HttpRequest
from rest_framework.request import Request as DrfRequest
from rest_framework.response import Response
from rest_framework import status

from apps.catalog.services.medicine_groups import group_link_for_medicine

# Кэш slug → source_key (какой ViewSet отдал товар). Только положительные
# результаты; при смене типа кэш протухает по TTL, а до того отрабатывает
# fallback на полный перебор (см. resolve_product_payload).
RESOLVE_CACHE_TTL = 3600
RESOLVE_CACHE_PREFIX = "resolve_src:v1:"


def _wsgi_request(request: HttpRequest | DrfRequest) -> HttpRequest:
    """DRF Request оборачивает HttpRequest; вложенным as_view нужен именно WSGI-запрос."""
    if isinstance(request, DrfRequest):
        return request._request
    return request

# Синхронно с frontend/src/lib/product.ts
BASE_PRODUCT_TYPES = frozenset(
    {
        "medicines",
        "supplements",
        "medical-equipment",
        "furniture",
        "tableware",
        "accessories",
        "books",
        "perfumery",
        "sports",
        "auto-parts",
        "incense",
        "bags",
        "watches",
        "cosmetics",
        "toys",
        "home-textiles",
        "stationery",
        "pet-supplies",
    }
)

TYPES_NEEDING_PATH = frozenset(
    {
        "clothing",
        "shoes",
        "electronics",
        "jewelry",
        "uslugi",
        "headwear",
        "underwear",
        "islamic-clothing",
    }
)


def deduplicate_slug(raw: str) -> str:
    """Как deduplicateSlug во frontend/src/lib/urls.ts."""
    if not raw:
        return ""
    normalized = str(raw).strip().replace("_", "-")
    parts = normalized.split("-")
    if len(parts) >= 4 and len(parts) % 2 == 0:
        half = len(parts) // 2
        first_half = "-".join(parts[:half])
        second_half = "-".join(parts[half:])
        if first_half == second_half:
            return first_half
    return normalized


def needs_type_in_path(product_type: str | None) -> bool:
    """Как needsTypeInPath() на фронте (frontend/src/lib/product.ts)."""
    normalized = (product_type or "").strip().replace("_", "-").lower()
    return bool(normalized and normalized in TYPES_NEEDING_PATH)


def build_canonical_path(product_type: str | None, slug: str | None) -> str:
    """
    Зеркало buildProductUrl (frontend/src/lib/urls.ts).
    product_type и slug — из payload/модели после нормализации.
    """
    normalized_type = (product_type or "medicines").strip().replace("_", "-").lower()
    raw_slug = (slug or "").strip()
    if normalized_type == "uslugi":
        return f"/product/uslugi/{raw_slug}"
    deduplicated = deduplicate_slug(raw_slug)
    if not needs_type_in_path(normalized_type):
        return f"/product/{deduplicated}"
    prefix = f"{normalized_type}-"
    cleaned = deduplicated
    while cleaned.startswith(prefix):
        cleaned = cleaned[len(prefix) :]
    final_slug = cleaned or deduplicated
    return f"/product/{normalized_type}/{final_slug}"


def _normalize_pt(value: Any) -> str:
    if value is None:
        return "medicines"
    s = str(value).strip().replace("_", "-").lower()
    return s or "medicines"


def _dispatch_retrieve(viewset_class: type, request: HttpRequest | DrfRequest, slug: str) -> dict | None:
    """
    Вызывает тот же retrieve, что и роутер DRF, возвращает data или None при 404.
    """
    handler = viewset_class.as_view({"get": "retrieve"})
    wsgi = _wsgi_request(request)
    try:
        drf_response = handler(wsgi, slug=slug)
    except Http404:
        return None
    if drf_response.status_code != status.HTTP_200_OK:
        return None
    if not hasattr(drf_response, "data"):
        return None
    data = drf_response.data
    if not isinstance(data, dict):
        return None
    return data


def _domain_viewsets_order():
    """Ленивый импорт, чтобы избежать циклов при загрузке views."""
    from apps.catalog import views as v

    return [
        (v.MedicineProductViewSet, "domain_medicines"),
        (v.SupplementProductViewSet, "domain_supplements"),
        (v.ClothingProductViewSet, "domain_clothing"),
        (v.ShoeProductViewSet, "domain_shoes"),
        (v.ElectronicsProductViewSet, "domain_electronics"),
        (v.JewelryProductViewSet, "domain_jewelry"),
        (v.FurnitureProductViewSet, "domain_furniture"),
        (v.BookProductViewSet, "domain_books"),
        (v.PerfumeryProductViewSet, "domain_perfumery"),
        (v.MedicalEquipmentProductViewSet, "domain_medical_equipment"),
        (v.TablewareProductViewSet, "domain_tableware"),
        (v.AccessoryProductViewSet, "domain_accessories"),
        (v.IncenseProductViewSet, "domain_incense"),
        (v.SportsProductViewSet, "domain_sports"),
        (v.AutoPartProductViewSet, "domain_auto_parts"),
        (v.HeadwearProductViewSet, "domain_headwear"),
        (v.UnderwearProductViewSet, "domain_underwear"),
        (v.IslamicClothingProductViewSet, "domain_islamic_clothing"),
    ]


def _viewset_by_source_key() -> dict[str, type]:
    """source_key → ViewSet, для диспатча по закэшированному источнику."""
    from apps.catalog.views import ProductViewSet, ServiceViewSet

    mapping: dict[str, type] = {key: cls for cls, key in _domain_viewsets_order()}
    mapping["domain_service"] = ServiceViewSet
    mapping["generic_product"] = ProductViewSet
    return mapping


def _domain_entry_by_pt() -> dict[str, tuple[type, str]]:
    """Нормализованный product_type → (ViewSet, source_key).

    source_key доменов однозначно отображается в тип: domain_auto_parts → auto-parts.
    """
    return {
        key.removeprefix("domain_").replace("_", "-"): (cls, key)
        for cls, key in _domain_viewsets_order()
    }


def resolve_product_payload(request: HttpRequest | DrfRequest, slug: str) -> tuple[dict, str, str] | None:
    """
    Возвращает (payload, source, product_type_normalized) или None.

    product_type_normalized — дефисы, для canonical_path и фронта.

    Быстрый путь: источник берётся из кэша или определяется одним индексированным
    запросом по Product.slug — вместо последовательного перебора ~20 ViewSet
    (горячий путь SSR каждой карточки). Полный перебор остаётся фолбэком для
    слагов без Product-строки (вариантные слаги доменных моделей).
    """
    if not slug or not str(slug).strip():
        return None

    slug = str(slug).strip()
    resolved = _resolve_live(request, slug)
    if resolved is not None:
        return resolved
    return _resolve_by_slug_history(request, slug)


def _resolve_by_slug_history(request: HttpRequest | DrfRequest, slug: str) -> tuple[dict, str, str] | None:
    """
    Старый slug (ProductSlugHistory) → товар по его текущему slug, один переход.

    payload.slug отличается от запрошенного, поэтому canonical_path ведёт на новый
    URL и getServerSideProps карточки отдаёт 301 (DEVELOPMENT_RULES §5.4).
    """
    from apps.catalog.models import ProductSlugHistory

    current_slug = (
        ProductSlugHistory.objects.filter(old_slug=slug)
        .values_list("product__slug", flat=True)
        .first()
    )
    if not current_slug or current_slug == slug:
        return None
    return _resolve_live(request, current_slug)


def _resolve_live(request: HttpRequest | DrfRequest, slug: str) -> tuple[dict, str, str] | None:
    cache_key = RESOLVE_CACHE_PREFIX + slug
    cached_source = cache.get(cache_key)
    if cached_source:
        view_cls = _viewset_by_source_key().get(cached_source)
        if view_cls is not None:
            data = _dispatch_retrieve(view_cls, request, slug)
            if data is not None:
                pt = "uslugi" if cached_source == "domain_service" else _normalize_pt(data.get("product_type"))
                return data, cached_source, pt
        # Кэш протух (товар удалён/сменил тип) — идём обычным путём

    resolved = _resolve_uncached(request, slug)
    if resolved is not None:
        cache.set(cache_key, resolved[1], RESOLVE_CACHE_TTL)
    return resolved


def _resolve_uncached(request: HttpRequest | DrfRequest, slug: str) -> tuple[dict, str, str] | None:
    from apps.catalog.models import Product
    from apps.catalog.views import ProductViewSet, ServiceViewSet

    # 0) Быстрый путь: тип по slug одним запросом → диспатч сразу в нужный ViewSet.
    #    Доменные товары имеют теневую Product-строку с тем же slug, поэтому
    #    запрос покрывает и generic, и доменные карточки.
    pt_raw = (
        Product.objects.filter(slug=slug, is_active=True)
        .values_list("product_type", flat=True)
        .first()
    )
    if pt_raw is not None:
        entry = _domain_entry_by_pt().get(_normalize_pt(pt_raw))
        if entry is not None:
            data = _dispatch_retrieve(entry[0], request, slug)
            if data is not None:
                return data, entry[1], _normalize_pt(data.get("product_type"))
        data = _dispatch_retrieve(ProductViewSet, request, slug)
        if data is not None:
            return data, "generic_product", _normalize_pt(data.get("product_type"))

    # 1) Услуги — отдельная модель, не пересекается со slug'ами товаров.
    data = _dispatch_retrieve(ServiceViewSet, request, slug)
    if data is not None:
        return data, "domain_service", "uslugi"

    # 2) Домены — полный detail (варианты цвета, размеры и т.д. у обуви/одежды).
    #    Порядок: сначала медикаменты и БАДы, потом остальные.
    for view_cls, source_key in _domain_viewsets_order():
        data = _dispatch_retrieve(view_cls, request, slug)
        if data is not None:
            pt = _normalize_pt(data.get("product_type"))
            return data, source_key, pt

    # 3) Generic Product (нет отдельной доменной строки с этим slug)
    data = _dispatch_retrieve(ProductViewSet, request, slug)
    if data is not None:
        pt = _normalize_pt(data.get("product_type"))
        return data, "generic_product", pt

    return None


RELATED_LINKS_LIMIT = 8


def _domain_translation_model(product_type: str):
    """Модель переводов раздела (её названия видит карточка) или None, если у типа нет своей таблицы."""
    from apps.catalog.models import Product

    pt = str(product_type or "").replace("-", "_")
    for rel in Product._meta.related_objects:
        model = rel.related_model
        if rel.one_to_one and str(getattr(model, "_domain_product_type", "") or "").replace("-", "_") == pt:
            return model._meta.get_field("translations").related_model
    return None


def build_related_links(slug: str, lang: str, limit: int = RELATED_LINKS_LIMIT) -> list[dict]:
    """
    Ссылки на соседние товары той же категории для SSR-перелинковки карточки.

    Берём товары, добавленные раньше текущего, и добираем самыми новыми — цепочка
    по created_at даёт каждой карточке входящую ссылку из HTML. Фильтр видимости —
    ProductViewSet.queryset, чтобы скан шёл по частичному индексу
    catalog_product_public_created_idx (миграция 0208), без детоаста external_data.

    Название не на русском — как на самой карточке: из переводов раздела
    (SupplementProductTranslation и т.п.), затем из ProductTranslation, иначе русское.
    """
    from django.db.models import OuterRef, Subquery

    from apps.catalog.models import Product, ProductTranslation
    from apps.catalog.views import ProductViewSet

    current = (
        Product.objects.filter(slug=slug, is_active=True)
        .values("id", "category_id", "product_type", "created_at")
        .first()
    )
    if not current or not current["category_id"]:
        return []

    siblings = ProductViewSet.queryset.filter(
        category_id=current["category_id"],
        product_type=current["product_type"],
    ).exclude(id=current["id"])
    fields = ["slug", "name", "product_type"]
    if lang != "ru":
        siblings = siblings.annotate(
            translated_name=Subquery(
                ProductTranslation.objects.filter(product=OuterRef("pk"), locale=lang)
                .exclude(name="")
                .values("name")[:1]
            )
        )
        fields.append("translated_name")
        domain_translations = _domain_translation_model(current["product_type"])
        if domain_translations is not None:
            siblings = siblings.annotate(
                domain_name=Subquery(
                    domain_translations.objects.filter(product__base_product=OuterRef("pk"), locale=lang)
                    .exclude(name="")
                    .values("name")[:1]
                )
            )
            fields.append("domain_name")

    rows = list(
        siblings.filter(created_at__lt=current["created_at"]).order_by("-created_at").values(*fields)[:limit]
    )
    if len(rows) < limit:
        rows += list(
            siblings.filter(created_at__gte=current["created_at"])
            .order_by("-created_at")
            .values(*fields)[: limit - len(rows)]
        )

    return [
        {
            "name": (row.get("domain_name") or row.get("translated_name") or row["name"] or "").strip(),
            "path": build_canonical_path(_normalize_pt(row["product_type"]), row["slug"]),
        }
        for row in rows
    ]


# Доставка в разметке Offer (решение владельца 28.10.2026): 7–14 дней, 5 $; у БАДов срок 3–7 дней (09.11.2026,
# buildSchemaShippingDetails во фронте), ставка та же. Мебель
# считает менеджер, у лекарств нет Offer, у услуг доставки нет. Google требует валюту
# доставки как у цены, а цена на странице — в валюте посетителя: отдаём сумму во всех
# валютах сайта по курсу без наценки.
SHIPPING_FLAT_USD = Decimal("5")
SHIPPING_CURRENCIES = ("RUB", "USD", "EUR", "TRY", "KZT")
NO_FLAT_SHIPPING_TYPES = {"furniture", "medicines", "uslugi"}


def build_shipping_rates(product_type: str) -> dict[str, str] | None:
    if product_type in NO_FLAT_SHIPPING_TYPES:
        return None
    from apps.catalog.utils.currency_converter import currency_converter

    rates = {}
    for currency in SHIPPING_CURRENCIES:
        try:
            _, converted, _ = currency_converter.convert_price(
                SHIPPING_FLAT_USD, "USD", currency, apply_margin=False,
            )
        except Exception:  # нет курса — без доставки в этой валюте, разметка её пропустит
            continue
        rates[currency] = str(Decimal(converted).quantize(Decimal("0.01")))
    return rates or None


def build_origin_country_code(slug: str) -> str:
    """Страна, из которой товар едет к покупателю: «TR», если парсер не сказал иного.

    Парсер источника из другой страны отдаёт ``attributes["origin_country_code"]``
    (Myvitamins — «GB»), он лежит в ``Product.external_data``. Читается одной строкой по slug
    и только здесь: условий на ``external_data`` в выборках нет (DEVELOPMENT_RULES §2.9).
    """
    from apps.catalog.models import Product

    code = (
        Product.objects.filter(slug=slug)
        .values_list("external_data__attributes__origin_country_code", flat=True)
        .first()
    )
    return (code if isinstance(code, str) else "").strip().upper() or "TR"


def build_marketplace_excluded(slug: str) -> bool:
    """У бренда товара стоит «Не выгружать на товарные площадки» (``Brand.exclude_from_marketplaces``).

    Страница такого товара не отдаёт цену в товарной разметке, чтобы Google не брал её в Покупки.
    """
    from apps.catalog.models import Product

    return bool(
        Product.objects.filter(slug=slug)
        .values_list("brand__exclude_from_marketplaces", flat=True)
        .first()
    )


def build_resolve_response(request: HttpRequest | DrfRequest, slug: str) -> Response:
    resolved = resolve_product_payload(request, slug)
    duplicate_variant_slug = None
    if resolved is None:
        from apps.catalog.services.cross_source_duplicates import duplicate_redirect_target

        target = duplicate_redirect_target(slug)
        if target is not None:
            resolved = _resolve_live(request, target[0])
            duplicate_variant_slug = target[1]
    if resolved is None:
        return Response({"detail": "Товар не найден."}, status=status.HTTP_404_NOT_FOUND)

    payload, source, product_type = resolved
    slug_for_url = payload.get("slug") or slug
    canonical = build_canonical_path(product_type, str(slug_for_url))

    body = {
        "product_type": product_type,
        "canonical_path": canonical,
        "payload": payload,
        "source": source,
        # Услуги на карточке не показывают похожие — перелинковка только для товаров
        "related_links": (
            []
            if product_type == "uslugi"
            else build_related_links(str(slug_for_url), getattr(request, "LANGUAGE_CODE", "ru") or "ru")
        ),
        "drug_group": (
            group_link_for_medicine(payload, getattr(request, "LANGUAGE_CODE", "ru") or "ru")
            if product_type == "medicines"
            else None
        ),
        "shipping_rates": build_shipping_rates(product_type),
        "origin_country_code": "TR" if product_type == "uslugi" else build_origin_country_code(str(slug_for_url)),
        "marketplace_excluded": product_type != "uslugi" and build_marketplace_excluded(str(slug_for_url)),
        "redirect_permanent": duplicate_variant_slug is None,
        "redirect_active_variant_slug": duplicate_variant_slug or "",
    }
    return Response(body, status=status.HTTP_200_OK)
