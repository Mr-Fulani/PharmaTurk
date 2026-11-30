import re
from urllib.parse import quote, urlparse

from django.conf import settings
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from .utils.media_path import normalize_duplicated_media_path


MEDIA_HELP_TEXTS = {
    "card_media": _("Загрузите файл медиа для карточки. Поддерживаются изображение, видео или GIF."),
    "card_media_external_url": _("Укажите внешнюю ссылку на медиа (CDN/S3). Если заполнено, ссылка приоритетнее файла."),
    "main_image": _("Внешняя ссылка на основное изображение. Можно оставить пустым и загрузить файл рядом."),
    "main_image_file": _("Загрузите основное изображение файлами, если не используете внешний URL."),
    "video_url": _("Внешняя ссылка на видео. Можно оставить пустым и загрузить видеофайл."),
    "main_video_file": _("Загрузите видеофайл, если не используете внешний URL."),
    "image_url": _("Внешняя ссылка на изображение. Можно оставить пустым и загрузить файл."),
    "image_file": _("Загрузите изображение файлами, если не используете внешний URL."),
    "video_file": _("Загрузите видеофайл, если не используете внешний URL."),
    "before_image_url": _("Внешняя ссылка на фото до начала работ."),
    "before_image_file": _("Загрузите фото до начала работ."),
    "after_image_url": _("Внешняя ссылка на фото после завершения работ."),
    "after_image_file": _("Загрузите фото после завершения работ."),
    "alt_text": _("Короткое описание изображения для SEO и доступности."),
    "alt_text_en": _("Английское описание изображения для SEO и доступности."),
    "logo": _("URL логотипа бренда. Используется в карточках и на витрине брендов."),
    "gif_file": _("Загрузите GIF файл, если не используете внешний URL."),
    "gif_url": _("Внешняя ссылка на GIF. Можно оставить пустым и загрузить файл."),
}


def _append_help_text(current, extra):
    current = str(current or "").strip()
    extra = str(extra or "").strip()
    if not extra:
        return current
    if not current:
        return extra
    if extra in current:
        return current
    return f"{current} {extra}"


def resolve_media_url(obj, file_attr: str, url_attr: str) -> str:
    file_field = getattr(obj, file_attr, None)
    file_name = str(getattr(file_field, "name", "") or "").strip()
    if file_name:
        path = normalize_duplicated_media_path(file_name.lstrip("/"))
        return f"/api/catalog/proxy-media/?path={quote(path, safe='')}"

    url = str(getattr(obj, url_attr, "") or "").strip()
    if not url or url.startswith("/api/catalog/proxy-media"):
        return url

    r2_public = (
        (getattr(settings, "R2_CONFIG", {}) or {}).get("public_url")
        or getattr(settings, "R2_PUBLIC_URL", "")
        or ""
    ).rstrip("/")
    internal_prefixes = tuple(
        prefix for prefix in (r2_public, "https://cdn.mudaroba.com") if prefix
    )
    if internal_prefixes and url.startswith(internal_prefixes):
        path = normalize_duplicated_media_path(urlparse(url).path.lstrip("/"))
        if path:
            return f"/api/catalog/proxy-media/?path={quote(path, safe='')}"
    return url


def render_media_preview(url: str, *, max_width: int = 180, max_height: int = 100):
    if not url:
        return _("Нет медиа")

    lower_url = url.split("?")[0].lower()
    match = re.search(
        r'(?:youtube\.com\/(?:[^\/]+\/.+\/|(?:v|e(?:mbed)?)\/|.*[?&]v=)|youtu\.be\/|m\.youtube\.com\/watch\?v=)([^"&?\/\s]{11})',
        url,
        re.IGNORECASE,
    ) or re.search(
        r'(?:youtube\.com\/shorts\/|m\.youtube\.com\/shorts\/)([^"&?\/\s]+)',
        url,
        re.IGNORECASE,
    )
    if match and match.group(1):
        thumb = f"https://img.youtube.com/vi/{match.group(1)}/hqdefault.jpg"
        return format_html(
            '<img src="{}" style="max-width:{}px; max-height:{}px; border-radius:8px;" />',
            thumb,
            max_width,
            max_height,
        )

    if lower_url.endswith(("mp4", "mov", "webm", "m4v", "avi", "mkv")):
        return format_html(
            '<video src="{}" style="max-width:{}px; max-height:{}px; border-radius:8px;" muted loop playsinline controls></video>',
            url,
            max_width,
            max_height,
        )

    return format_html(
        '<a href="{}" target="_blank" rel="noopener">'
        '<img src="{}" style="max-width:{}px; max-height:{}px; border-radius:8px;" />'
        '</a>',
        url,
        url,
        max_width,
        max_height,
    )


def main_media_preview_html(obj, url: str):
    """«Превью медиа» на странице товара: заданное главное фото или видео; если их нет — фото,
    которое показывает сайт (первое из галереи, у товара с цветами — фото цвета), с подписью."""
    if url or not obj:
        return render_media_preview(url)
    from .admin_links import product_photo_url, record_photo_url
    from .models import Product

    fallback = product_photo_url(obj) if isinstance(obj, Product) else record_photo_url(obj)
    if not fallback:
        return render_media_preview("")
    return format_html(
        '<div style="color:#666;margin-bottom:4px;">{}</div>{}',
        _("Главное фото не задано — на сайте показывается это фото из галереи"),
        render_media_preview(fallback),
    )


class AdminMediaHelpTextMixin:
    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        extra_help = MEDIA_HELP_TEXTS.get(db_field.name)
        if extra_help and field:
            field.help_text = _append_help_text(getattr(field, "help_text", ""), extra_help)
        return field


class MainMediaPreviewAdminMixin:
    def main_media_preview(self, obj):
        if not obj:
            return _("Нет медиа")
        image_url = resolve_media_url(obj, 'main_image_file', 'main_image') if hasattr(obj, 'main_image_file') else ""
        video_url = resolve_media_url(obj, 'main_video_file', 'video_url') if hasattr(obj, 'main_video_file') else ""
        return main_media_preview_html(obj, image_url or video_url)
    main_media_preview.short_description = _("Превью медиа")
