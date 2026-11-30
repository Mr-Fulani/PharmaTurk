"""Ссылка «товар в админке»: страница доменной записи (лекарство, БАД, обувь…), иначе общая карточка.

Только на странице доменной записи есть свои панели раздела — например, у лекарства
«Наличие и цена: проверка по источникам» (docs/DRUG_CHECK.md).

Здесь же фото товара для превью в админке (product_photo_url) — по правилу карточки сайта.
"""
from django.db.models import Prefetch
from django.urls import NoReverseMatch, reverse
from django.utils.html import format_html

from .admin_media import resolve_media_url
from .domain_sync import _GALLERY_RELATIONS, _VARIANT_RELATIONS, _child_relation, domain_models


def _accessor(model) -> str:
    return model._meta.get_field("base_product").remote_field.get_accessor_name()


def _photo_lookups(model) -> list:
    """Связи записи, из которых берётся фото: галерея, варианты (цвета) и их галереи."""
    lookups = []
    gallery = _child_relation(model, _GALLERY_RELATIONS)
    if gallery:
        lookups.append(gallery[0])
    variants = _child_relation(model, _VARIANT_RELATIONS)
    if variants:
        lookups.append(variants[0])
        if _child_relation(variants[1], ("images",)):
            lookups.append(f"{variants[0]}__images")
    return lookups


def _record_queryset(model, with_photos: bool):
    if not with_photos:
        return model.objects.only("pk", "base_product_id")
    names = {field.name for field in model._meta.concrete_fields}
    photo_fields = [name for name in ("main_image", "main_image_file") if name in names]
    return model.objects.only("pk", "base_product_id", *photo_fields).prefetch_related(*_photo_lookups(model))


def domain_record_prefetches(product_path: str = "", product_types=None, with_photos: bool = False) -> list:
    """Предзагрузка доменных записей для product_admin_url: по запросу на тип, а не на строку списка.

    product_path — путь до товара от модели списка («product» для позиции заказа).
    product_types — только эти типы товаров (по умолчанию все).
    with_photos — вместе с главным фото, галереей и вариантами записи (для product_photo_url).
    """
    prefix = f"{product_path}__" if product_path else ""
    wanted = None if product_types is None else {str(value or "").replace("-", "_") for value in product_types}
    return [
        Prefetch(f"{prefix}{_accessor(model)}", queryset=_record_queryset(model, with_photos))
        for product_type, model in domain_models().items()
        if wanted is None or product_type in wanted
    ]


def _first_gallery_photo(rows) -> str:
    """Картинка «главная», иначе первая по порядку; строки только с видео пропускаются."""
    urls = [(getattr(row, "is_main", False), resolve_media_url(row, "image_file", "image_url")) for row in rows]
    urls = [(is_main, url) for is_main, url in urls if url]
    return next((url for is_main, url in urls if is_main), urls[0][1] if urls else "")


def record_photo_url(record) -> str:
    """Фото одной записи (Product, доменная запись, вариант): главное фото, иначе галерея,
    иначе первый активный вариант (цвет) с фото. Связи читаются через .all() — из предзагрузки."""
    if record is None:
        return ""
    url = resolve_media_url(record, "main_image_file", "main_image")
    if url:
        return url
    gallery = _child_relation(type(record), _GALLERY_RELATIONS)
    if gallery:
        url = _first_gallery_photo(getattr(record, gallery[0]).all())
        if url:
            return url
    variants = _child_relation(type(record), _VARIANT_RELATIONS)
    if variants:
        for variant in getattr(record, variants[0]).all():
            if getattr(variant, "is_active", True):
                url = record_photo_url(variant)
                if url:
                    return url
    return ""


def product_photo_url(product) -> str:
    """Фото товара для превью в админке — по правилу карточки сайта
    (ProductSerializer.get_main_image_url): главное фото товара → его галерея → главное фото
    записи раздела (лекарства, БАДы, обувь…) → её галерея → варианты (цвета).

    Без запросов на строку списка — при предзагрузке product__images и
    domain_record_prefetches(..., with_photos=True).
    """
    if product is None:
        return ""
    url = record_photo_url(product)
    if url:
        return url
    model = domain_models().get(str(product.product_type or "").replace("-", "_"))
    return record_photo_url(getattr(product, _accessor(model), None)) if model else ""


def product_admin_url(product) -> str:
    """Адрес страницы доменной записи товара (по его текущему типу); если её нет — общей карточки."""
    model = domain_models().get(str(product.product_type or "").replace("-", "_"))
    record = getattr(product, _accessor(model), None) if model else None
    if record is not None:
        try:
            return reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_change", args=[record.pk])
        except NoReverseMatch:  # у типа нет своего раздела в админке
            pass
    return reverse("admin:catalog_product_change", args=[product.pk])


SOURCE_BUTTONS_LIMIT = 5


def admin_button(url, label, icon, title="", small=False):
    """Кнопка-ссылка админки, открывается в новой вкладке: единый вид на карточке товара и в заявке."""
    return format_html(
        '<a href="{}" class="mud-btn{}" target="_blank" rel="noopener noreferrer" title="{}">'
        '<span aria-hidden="true">{}</span> {}</a>',
        url, " mud-btn--small" if small else "", title, icon, label,
    )


def _base_product(obj):
    """Общий Product карточки админки: сам товар или базовый товар доменной записи; иначе None."""
    from .models import AbstractDomainProduct, Product

    if isinstance(obj, Product):
        return obj
    if isinstance(obj, AbstractDomainProduct):
        return getattr(obj, "base_product", None)
    return None


def _is_shadow(product) -> bool:
    """Служебная запись без страницы на сайте (как non_public_shadow_product_q)."""
    data = product.external_data or {}
    if "source_variant_id" in data or "source_variant_slug" in data:
        return True
    return product.product_type == "medicines" and data.get("is_stub") is True


def product_site_url(obj) -> str:
    """Адрес карточки на сайте; пусто — товар скрыт (страницы нет)."""
    from .services.product_resolve import build_canonical_path
    from .services.yml_feed import feed_site_url

    product = _base_product(obj)
    # Страницу сайт находит по slug активного Product (product_resolve)
    if product is None or not product.slug or not product.is_active or not obj.is_active or _is_shadow(product):
        return ""
    return f"{feed_site_url()}{build_canonical_path(product.product_type, product.slug)}"


def product_source_urls(obj) -> list[str]:
    """Адреса товара у продавцов без повторов: ссылка товара, затем предложения источников."""
    product = _base_product(obj)
    urls = [getattr(obj, "external_url", "")]
    if product is not None:
        urls.append(product.external_url)
        urls.extend(
            product.source_offers.order_by("canonical_url").values_list("canonical_url", flat=True).distinct()
        )
    return list(dict.fromkeys(url for url in urls if url and url.startswith(("https://", "http://"))))


def product_view_buttons(obj) -> list[dict]:
    """Кнопки карточки товара в админке: «На сайте» и по кнопке на продавца (kind: site, source, more)."""
    from urllib.parse import urlsplit

    from django.utils.translation import gettext as _

    product = _base_product(obj)
    if product is None:
        return []
    buttons = []
    site_url = product_site_url(obj)
    if site_url:
        buttons.append({"kind": "site", "url": site_url, "label": _("На сайте"), "title": site_url})
    sources = product_source_urls(obj)
    seen = {}
    for url in sources[:SOURCE_BUTTONS_LIMIT]:
        domain = (urlsplit(url).hostname or "").removeprefix("www.")
        seen[domain] = seen.get(domain, 0) + 1
        # Несколько ссылок одного продавца (расцветки) различаются номером
        suffix = f" · {seen[domain]}" if seen[domain] > 1 else ""
        buttons.append({
            "kind": "source", "url": url, "label": _("У продавца: %(domain)s") % {"domain": domain} + suffix,
            "title": url,
        })
    rest = len(sources) - SOURCE_BUTTONS_LIMIT
    if rest > 0:
        offers_url = reverse("admin:catalog_productsourceoffer_changelist")
        buttons.append({
            "kind": "more",
            "url": f"{offers_url}?product__id__exact={product.pk}",
            "label": _("Ещё источников: %(count)s") % {"count": rest},
            "title": _("Все предложения источников этого товара"),
        })
    return buttons
