"""Модели для каталога товаров."""

import hashlib
import logging
import uuid
from urllib.parse import urlparse, urlunparse
from django.conf import settings
from django.db import connection, models
from django.db.utils import OperationalError, ProgrammingError
from django.db.models import Q
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils.translation import gettext_lazy as _
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, FileExtensionValidator
from django.utils.text import slugify
from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.postgres.fields import ArrayField
from .currency_models import CurrencyRate, MarginSettings, ProductPrice, ServicePrice, CurrencyUpdateLog
from .utils.storage_paths import (
    detect_media_type,
    get_category_card_upload_path,
    get_brand_card_upload_path,
    get_product_image_upload_path,
    get_product_upload_path,
    get_domain_main_upload_path,
    get_domain_variant_main_upload_path,
    get_domain_gallery_upload_path,
    get_media_enrichment_candidate_upload_path,
    get_domain_variant_gallery_upload_path,
    get_banner_image_upload_path,
    get_banner_video_upload_path,
    get_banner_poster_upload_path,
    get_banner_gif_upload_path,
    get_jewelry_main_upload_path,
    get_jewelry_gallery_upload_path,
    get_jewelry_variant_upload_path,
    get_jewelry_variant_gallery_upload_path,
    get_service_upload_path,
    get_service_image_upload_path,
    get_service_portfolio_media_upload_path,
    get_book_product_gallery_upload_path,
)

logger = logging.getLogger(__name__)

CURRENCY_CHOICES = [
    ('TRY', 'Турецкая лира'),
    ('RUB', 'Российский рубль'),
    ('KZT', 'Казахстанский тенге'),
    ('USD', 'Доллар США'),
    ('EUR', 'Евро'),
    ('GBP', 'Британский фунт'),
    ('USDT', 'Tether (USDT)'),
]

CARD_MEDIA_ALLOWED_EXTENSIONS = ["jpg", "jpeg", "png", "webp", "gif", "mp4", "mov", "webm"]
CARD_MEDIA_MAX_SIZE_MB = 50
SERVICE_VIDEO_ALLOWED_EXTENSIONS = ["mp4", "mov", "webm", "m4v", "avi", "mkv"]
SERVICE_VIDEO_MAX_SIZE_MB = 100

TOP_CATEGORY_SLUG_CHOICES = [
    ("medicines", "medicines"),
    ("supplements", "supplements"),
    ("medical-equipment", "medical-equipment"),
    ("clothing", "clothing"),
    ("shoes", "shoes"),
    ("electronics", "electronics"),
    ("furniture", "furniture"),
    ("tableware", "tableware"),
    ("accessories", "accessories"),
    ("jewelry", "jewelry"),
    ("underwear", "underwear"),
    ("headwear", "headwear"),
    ("books", "books"),
    ("perfumery", "perfumery"),
    ("uslugi", "uslugi"),
    ("sports", "sports"),
    ("auto-parts", "auto-parts"),
    ("islamic-clothing", "islamic-clothing"),
    ("incense", "incense"),
]


_service_portfolio_fields_ready_memo = False


def service_portfolio_translation_fields_ready() -> bool:
    """
    Проверяет, применены ли миграции EN-полей для ServicePortfolioItem.

    Нужен как безопасный guard на время деплоя, когда код уже обновлён,
    а миграции на проде ещё не применились.

    Положительный результат кэшируется на процесс: колонки не исчезают,
    а интроспекция на каждый вызов давала сотни запросов в списке категорий.
    """
    global _service_portfolio_fields_ready_memo
    if _service_portfolio_fields_ready_memo:
        return True
    try:
        with connection.cursor() as cursor:
            columns = {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor,
                    "catalog_serviceportfolioitem",
                )
            }
    except (OperationalError, ProgrammingError):
        return False

    required_columns = {
        "title_en",
        "description_en",
        "result_summary_en",
        "alt_text_en",
    }
    if required_columns.issubset(columns):
        _service_portfolio_fields_ready_memo = True
        return True
    return False


def _catalog_site_name() -> str:
    for attr in ("SITE_NAME", "PROJECT_NAME", "COMPANY_NAME"):
        value = str(getattr(settings, attr, "") or "").strip()
        if value:
            return value
    return "Mudaroba"


def _plain_text(value: str) -> str:
    return " ".join(str(value or "").strip().split())


def _truncate_text(value: str, max_length: int) -> str:
    clean = _plain_text(value)
    if len(clean) <= max_length:
        return clean
    return clean[: max_length - 1].rstrip(" ,.-") + "…"


def _card_media_folder_from_filename(filename: str) -> str:
    media_type = detect_media_type(filename)
    return {"image": "images", "video": "videos", "gif": "gifs"}.get(media_type, "images")


def _normalize_card_media_path(path: str, category_base: str | None = None) -> str:
    if not path:
        return path

    raw_path = path if path.startswith("/") else f"/{path}"
    parts = raw_path.lstrip("/").split("/")
    if len(parts) < 4:
        return path

    if parts[:3] == ["marketing", "cards", "brands"]:
        if len(parts) >= 5 and parts[3] in {"images", "videos", "gifs"}:
            return path
        filename = "/".join(parts[3:])
        if not filename:
            return path
        folder = _card_media_folder_from_filename(filename)
        new_parts = parts[:3] + [folder] + parts[3:]
        return "/" + "/".join(new_parts)

    if parts[:3] == ["marketing", "cards", "categories"]:
        if len(parts) >= 6 and parts[4] in {"images", "videos", "gifs"}:
            return path
        if len(parts) >= 5 and parts[3] in {"images", "videos", "gifs"}:
            base = category_base or "other"
            filename = "/".join(parts[4:])
            if not filename:
                return path
            new_parts = parts[:3] + [base, parts[3]] + parts[4:]
            return "/" + "/".join(new_parts)

        if "." in parts[3]:
            base = category_base or "other"
            filename = "/".join(parts[3:])
        else:
            base = parts[3]
            filename = "/".join(parts[4:])
        if not filename:
            return path
        folder = _card_media_folder_from_filename(filename)
        new_parts = parts[:3] + [base, folder] + filename.split("/")
        return "/" + "/".join(new_parts)

    return path


def _normalize_card_media_url(url: str, category_base: str | None = None) -> str:
    if not url:
        return url
    if url.startswith("http://") or url.startswith("https://"):
        parsed = urlparse(url)
        new_path = _normalize_card_media_path(parsed.path, category_base=category_base)
        if new_path == parsed.path:
            return url
        return urlunparse(parsed._replace(path=new_path))
    return _normalize_card_media_path(url, category_base=category_base)


def _resolve_category_card_base(category) -> str:
    category_slug = (getattr(category, "slug", "") or "").lower()
    category_type = getattr(category, "category_type", None)
    type_slug = (getattr(category_type, "slug", "") or "").lower()

    if "medic" in type_slug or "medic" in category_slug or type_slug == "medicines":
        return "medicines"
    if "supplement" in type_slug or "supplement" in category_slug or "bad" in category_slug:
        return "supplements"
    if "equipment" in type_slug or "equipment" in category_slug or "medical-equipment" in type_slug:
        return "medical-equipment"
    if type_slug == "clothing" or "clothing" in category_slug:
        return "clothing"
    if type_slug == "shoes" or "shoes" in category_slug:
        return "shoes"
    if type_slug == "jewelry" or "jewelry" in category_slug:
        return "jewelry"
    if type_slug == "perfumery" or "perfum" in category_slug or "perfumery" in category_slug:
        return "perfumery"
    if type_slug == "electronics" or "electronics" in category_slug:
        return "electronics"
    if type_slug == "furniture" or "furniture" in category_slug:
        return "furniture"
    return "other"


def validate_card_media_file_size(value):
    """Проверяет, что размер медиа-файла карточки не превышает допустимый лимит."""
    max_bytes = CARD_MEDIA_MAX_SIZE_MB * 1024 * 1024
    try:
        size = value.size
    except FileNotFoundError:
        # Не роняем admin 500: возвращаем контролируемую ошибку валидации.
        raise ValidationError(_("Файл не найден в хранилище. Обновите медиафайл или очистите поле и сохраните снова."))
    except Exception as e:
        logger.warning("Не удалось проверить размер медиафайла %s: %s", getattr(value, "name", "<unknown>"), e)
        raise ValidationError(_("Не удалось проверить размер медиафайла. Попробуйте заново выбрать файл."))
    if size > max_bytes:
        raise ValidationError(
            _("Размер файла превышает %(size)s МБ"),
            params={"size": CARD_MEDIA_MAX_SIZE_MB},
        )


def validate_service_video_file_size(value):
    """Проверяет, что размер видео услуги не превышает допустимый лимит."""
    max_bytes = SERVICE_VIDEO_MAX_SIZE_MB * 1024 * 1024
    try:
        size = value.size
    except FileNotFoundError:
        raise ValidationError(_("Файл не найден в хранилище. Обновите видеофайл или очистите поле и сохраните снова."))
    except Exception as e:
        logger.warning("Не удалось проверить размер видеофайла %s: %s", getattr(value, "name", "<unknown>"), e)
        raise ValidationError(_("Не удалось проверить размер видеофайла. Попробуйте заново выбрать файл."))
    if size > max_bytes:
        raise ValidationError(
            _("Размер видео превышает %(size)s МБ"),
            params={"size": SERVICE_VIDEO_MAX_SIZE_MB},
        )


class CategoryType(models.Model):
    """Тип категории товаров (можно добавлять через админку)."""
    
    name = models.CharField(_("Название"), max_length=100, unique=True)
    slug = models.SlugField(_("Slug"), max_length=100, unique=True)
    description = models.TextField(_("Описание"), blank=True)
    is_active = models.BooleanField(_("Активен"), default=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Тип категории")
        verbose_name_plural = _("Типы категорий")
        ordering = ['sort_order', 'name']

    def __str__(self):
        return self.name


class Category(models.Model):
    """Единая модель категорий товаров (медицина, БАДы, одежда, обувь, электроника и т.д.)."""
    
    GENDER_CHOICES = [
        ('men', _('Мужская')),
        ('women', _('Женская')),
        ('unisex', _('Унисекс')),
        ('kids', _('Детская')),
    ]

    SHIPPING_CALCULATION_CHOICES = [
        ("inherit", _("Наследовать")),
        ("fixed", _("Фиксированная цена за единицу")),
        ("weight", _("По оплачиваемому весу")),
        ("volume", _("По объёму")),
        ("quote", _("Цена по запросу")),
    ]
    
    # Основные поля
    name = models.CharField(_("Название"), max_length=200)
    slug = models.SlugField(_("Slug"), max_length=200, unique=True)
    description = models.TextField(_("Описание"), blank=True)
    
    # Тип категории (для медицины, БАДов, медтехники и т.д.)
    category_type = models.ForeignKey(
        CategoryType,
        on_delete=models.PROTECT,
        related_name="categories",
        verbose_name=_("Тип категории"),
        db_index=True,
        null=True,
        blank=True,
        help_text=_("Выберите тип категории для медицины/БАДов/медтехники. Для одежды/обуви/электроники не обязательно.")
    )
    
    # Медиа для карточки
    card_media = models.FileField(
        _("Медиа для карточки"),
        upload_to=get_category_card_upload_path,
        null=True,
        blank=True,
        validators=[
            FileExtensionValidator(allowed_extensions=CARD_MEDIA_ALLOWED_EXTENSIONS),
            validate_card_media_file_size,
        ],
        help_text=_("Изображение, GIF или видео для карточки категории (до 50 МБ)."),
    )
    card_media_external_url = models.URLField(
        _("Внешний URL медиа"),
        max_length=500,
        blank=True,
        default="",
        help_text=_("Ссылка на медиа (например, CDN или AWS S3). Если заполнено, приоритетнее файла."),
    )
    
    # Иерархия
    parent = models.ForeignKey(
        "self", 
        on_delete=models.CASCADE, 
        null=True, 
        blank=True, 
        related_name="children",
        verbose_name=_("Родительская категория")
    )
    
    # Специфичные поля для одежды и обуви
    gender = models.CharField(
        _("Пол"), 
        max_length=10, 
        choices=GENDER_CHOICES, 
        blank=True,
        null=True,
        help_text=_("Для категорий одежды и обуви: мужская, женская, унисекс, детская")
    )
    clothing_type = models.CharField(
        _("Тип одежды"),
        max_length=100,
        blank=True,
        help_text=_("Для категорий одежды: платья, блузки, джинсы и т.д.")
    )
    device_type = models.CharField(
        _("Тип устройства"), 
        max_length=100, 
        blank=True,
        help_text=_("Для категорий электроники: телефоны, ноутбуки, планшеты и т.д.")
    )
    
    # Общие поля
    external_id = models.CharField(_("Внешний ID"), max_length=500, blank=True)
    external_data = models.JSONField(_("Внешние данные"), default=dict, blank=True)
    is_active = models.BooleanField(_("Активна"), default=True)
    margin_percent = models.DecimalField(
        _("Маржа, %"), max_digits=5, decimal_places=2, default=0,
        help_text=_("Процент наценки для категории; перекрывается на уровне бренда")
    )
    markup_scale = models.ForeignKey(
        "catalog.MarkupScale",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("Шкала наценки по цене"),
        help_text=_(
            "Если выбрана — действует вместо процента категории и наследуется подкатегориями. "
            "Наценка бренда по-прежнему сильнее."
        ),
    )
    shipping_calculation = models.CharField(
        _("Расчёт доставки"),
        max_length=16,
        choices=SHIPPING_CALCULATION_CHOICES,
        default="inherit",
        help_text=_("Наследуется от ближайшей родительской категории; если нигде не задано — используются глобальные фиксированные тарифы."),
    )
    air_shipping_cost_usd = models.DecimalField(
        _("База авиадоставки, USD"), max_digits=10, decimal_places=2,
        null=True, blank=True, validators=[MinValueValidator(0)],
    )
    sea_shipping_cost_usd = models.DecimalField(
        _("База морской доставки, USD"), max_digits=10, decimal_places=2,
        null=True, blank=True, validators=[MinValueValidator(0)],
    )
    ground_shipping_cost_usd = models.DecimalField(
        _("База наземной доставки, USD"), max_digits=10, decimal_places=2,
        null=True, blank=True, validators=[MinValueValidator(0)],
    )
    air_shipping_rate_per_kg_usd = models.DecimalField(
        _("Авиа за кг, USD"), max_digits=10, decimal_places=2,
        null=True, blank=True, validators=[MinValueValidator(0)],
    )
    sea_shipping_rate_per_kg_usd = models.DecimalField(
        _("Море за кг, USD"), max_digits=10, decimal_places=2,
        null=True, blank=True, validators=[MinValueValidator(0)],
    )
    ground_shipping_rate_per_kg_usd = models.DecimalField(
        _("Наземная за кг, USD"), max_digits=10, decimal_places=2,
        null=True, blank=True, validators=[MinValueValidator(0)],
    )
    air_shipping_rate_per_m3_usd = models.DecimalField(
        _("Авиа за м³, USD"), max_digits=12, decimal_places=2,
        null=True, blank=True, validators=[MinValueValidator(0)],
    )
    sea_shipping_rate_per_m3_usd = models.DecimalField(
        _("Море за м³, USD"), max_digits=12, decimal_places=2,
        null=True, blank=True, validators=[MinValueValidator(0)],
    )
    ground_shipping_rate_per_m3_usd = models.DecimalField(
        _("Наземная за м³, USD"), max_digits=12, decimal_places=2,
        null=True, blank=True, validators=[MinValueValidator(0)],
    )
    free_shipping_eligible = models.BooleanField(
        _("Участвует в бесплатной доставке"), default=True,
        help_text=_("Отключите для лекарств с особым режимом, крупногабаритных и других дорогих отправлений."),
    )
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    # SEO-поля
    meta_title = models.CharField(
        _("SEO заголовок"), max_length=255, blank=True, default="",
        help_text=_("Заголовок для поисковых систем (до 255 символов). Если пусто — используется название категории.")
    )
    meta_description = models.TextField(
        _("SEO описание"), max_length=500, blank=True, default="",
        help_text=_("Описание страницы категории для поисковых систем (до 500 символов).")
    )
    meta_keywords = models.CharField(
        _("Ключевые слова"), max_length=500, blank=True, default="",
        help_text=_("Ключевые слова через запятую.")
    )
    og_title = models.CharField(
        _("OG заголовок"), max_length=255, blank=True, default="",
        help_text=_("Заголовок для социальных сетей (Open Graph). Если пусто — используется SEO заголовок.")
    )
    og_description = models.TextField(
        _("OG описание"), max_length=500, blank=True, default="",
        help_text=_("Описание для социальных сетей (Open Graph).")
    )
    og_image_url = models.URLField(
        _("OG изображение (URL)"), max_length=500, blank=True, default="",
        help_text=_("URL изображения для превью в социальных сетях.")
    )


    class Meta:
        verbose_name = _("Категория")
        verbose_name_plural = _("Категории")
        ordering = ["sort_order", "name"]
        unique_together = [['name', 'parent']]
        indexes = [
            models.Index(fields=['name', 'parent']),
        ]

    def __str__(self):
        return self.name

    def get_breadcrumb_path(self, separator: str = ' › ') -> str:
        """Возвращает путь категории по иерархии: L1 › L2 › L3."""
        parts = []
        obj = self
        while obj:
            parts.insert(0, obj.name)
            obj = obj.parent
        return separator.join(parts) if parts else self.name

    def get_translated_name(self, locale: str = 'ru') -> str:
        """Получает переведенное название категории."""
        translation = self.translations.filter(locale=locale).first()
        if translation:
            return translation.name
        return self.name

    def get_translated_description(self, locale: str = 'ru') -> str:
        """Получает переведенное описание категории."""
        translation = self.translations.filter(locale=locale).first()
        if translation and translation.description:
            return translation.description
        return self.description or ''

    def get_card_media_url(self) -> str:
        """Возвращает URL медиа-файла карточки (или пустую строку)."""
        if self.card_media_external_url:
            return _normalize_card_media_url(
                self.card_media_external_url,
                category_base=_resolve_category_card_base(self),
            )
        if self.card_media:
            try:
                return _normalize_card_media_url(
                    self.card_media.url,
                    category_base=_resolve_category_card_base(self),
                )
            except ValueError:
                return _normalize_card_media_url(
                    self.card_media.name or "",
                    category_base=_resolve_category_card_base(self),
                )
        return ""

    def _seo_name(self) -> str:
        return _plain_text(self.name)

    def _seo_parent_name(self) -> str:
        return _plain_text(getattr(self.parent, "name", ""))

    def _seo_root_name(self) -> str:
        current = self
        root_name = self._seo_name()
        while getattr(current, "parent", None):
            current = current.parent
            root_name = _plain_text(getattr(current, "name", "")) or root_name
        return root_name

    def build_default_meta_title(self) -> str:
        site_name = _catalog_site_name()
        name = self._seo_name()
        parent_name = self._seo_parent_name()

        parts = [name]
        if parent_name and parent_name.lower() not in name.lower():
            parts.append(parent_name)
        parts.append(site_name)
        return _truncate_text(" | ".join(part for part in parts if part), 255)

    def build_default_meta_description(self) -> str:
        site_name = _catalog_site_name()
        name = self._seo_name()
        parent_name = self._seo_parent_name()
        description = _plain_text(self.description)

        if description:
            base = description
        elif parent_name:
            base = (
                f"Каталог товаров категории {name} в разделе {parent_name} на {site_name}. "
                f"Актуальные предложения, цены и доставка."
            )
        else:
            base = (
                f"Каталог товаров категории {name} на {site_name}. "
                f"Актуальные предложения, цены и доставка."
            )

        return _truncate_text(base, 500)

    def build_default_meta_keywords(self) -> str:
        values = []
        for candidate in (
            self._seo_name(),
            self._seo_parent_name(),
            self._seo_root_name(),
            _plain_text((self.slug or "").replace("-", " ")),
            _plain_text(self.clothing_type),
            _plain_text(self.device_type),
            _catalog_site_name(),
        ):
            if candidate and candidate not in values:
                values.append(candidate)
        return _truncate_text(", ".join(values), 500)

    def get_effective_meta_title(self) -> str:
        return _plain_text(self.meta_title) or self.build_default_meta_title()

    def get_effective_meta_description(self) -> str:
        return _plain_text(self.meta_description) or self.build_default_meta_description()

    def get_effective_meta_keywords(self) -> str:
        return _plain_text(self.meta_keywords) or self.build_default_meta_keywords()

    def get_effective_og_title(self) -> str:
        return _plain_text(self.og_title) or self.get_effective_meta_title()

    def get_effective_og_description(self) -> str:
        return _plain_text(self.og_description) or self.get_effective_meta_description()

    def _card_image_url_for_og(self) -> str:
        current = self
        while current:
            media_url = current.get_card_media_url()
            if media_url and detect_media_type(media_url) != "video":
                return media_url
            current = getattr(current, "parent", None)
        return ""

    def get_effective_og_image_url(self) -> str:
        return _plain_text(self.og_image_url) or self._card_image_url_for_og()


class CategoryLandingSeoMixin(models.Model):
    """SEO посадочной страницы каталога (категории или подборки) на одном языке.

    Пустое поле — шаблон страницы: H1 = название, title и description строит фронт.
    """

    h1 = models.CharField(
        _("Заголовок H1"), max_length=255, blank=True, default="",
        help_text=_("Если пусто — название."),
    )
    meta_title = models.CharField(
        _("SEO заголовок"), max_length=255, blank=True, default="",
        help_text=_("До 80 символов вместе с «| Mudaroba»."),
    )
    meta_description = models.CharField(
        _("SEO описание"), max_length=500, blank=True, default="",
        help_text=_("До 200 символов."),
    )
    seo_text = models.TextField(
        _("SEO-текст внизу страницы"), blank=True, default="",
        help_text=_("Обычный текст: абзацы через пустую строку, строка с «## » — подзаголовок."),
    )

    class Meta:
        abstract = True


class CategoryTranslation(CategoryLandingSeoMixin, models.Model):
    """Переводы для категорий товаров."""

    LOCALE_CHOICES = [
        ('ru', _('Русский')),
        ('en', _('Английский')),
    ]
    
    category = models.ForeignKey(
        Category,
        on_delete=models.CASCADE,
        related_name='translations',
        verbose_name=_("Категория")
    )
    locale = models.CharField(
        _("Язык"),
        max_length=10,
        choices=LOCALE_CHOICES,
        default='ru',
        db_index=True
    )
    name = models.CharField(
        _("Название"),
        max_length=200,
        help_text=_("Переведенное название категории")
    )
    description = models.TextField(
        _("Описание"),
        blank=True,
        help_text=_("Переведенное описание категории")
    )
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)
    
    class Meta:
        verbose_name = _("Перевод категории")
        verbose_name_plural = _("Переводы категорий")
        unique_together = [['category', 'locale']]
        ordering = ['category', 'locale']
        indexes = [
            models.Index(fields=['category', 'locale']),
        ]
    
    def __str__(self):
        return f"{self.category.name} ({self.get_locale_display()})"


def _split_csv(value: str) -> list[str]:
    return [part.strip() for part in (value or "").split(",") if part.strip()]


class CategoryCollection(models.Model):
    """Подборка внутри категории: страница /categories/<категория>/<подборка>.

    Товары выбираются правилом по полям медикамента, а не привязкой к категории:
    один препарат бывает и в «Обезболивающих», и в «Мазях, кремах и гелях».
    Правило: (код АТХ начинается с одного из префиксов ИЛИ название содержит
    одно из слов) И форма из списка И код АТХ не из исключений; пустая часть
    правила не ограничивает. Товары берутся только из категории подборки и её
    потомков.
    """

    parent = models.ForeignKey(
        Category,
        on_delete=models.CASCADE,
        related_name="collections",
        verbose_name=_("Категория"),
    )
    name = models.CharField(_("Название"), max_length=200)
    slug = models.SlugField(_("Slug"), max_length=200, unique=True)
    atc_prefixes = models.CharField(
        _("Коды АТХ"), max_length=500, blank=True, default="",
        help_text=_("Начала кодов АТХ через запятую, например: R05X, J05AH."),
    )
    name_keywords = models.CharField(
        _("Слова в названии"), max_length=500, blank=True, default="",
        help_text=_("Части названия товара через запятую, без учёта регистра, например: PEDIATRIK, детск."),
    )
    dosage_forms = models.CharField(
        _("Лекарственные формы"), max_length=200, blank=True, default="",
        help_text=_("Значения через запятую: tablet, capsule, syrup, drops, ointment, cream, gel, "
                    "injection, powder, spray, suppository, other. Пусто — любая форма."),
    )
    exclude_atc_prefixes = models.CharField(
        _("Исключить коды АТХ"), max_length=500, blank=True, default="",
        help_text=_("Начала кодов АТХ через запятую, которые не входят в подборку."),
    )
    is_active = models.BooleanField(_("Активна"), default=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Подборка категории")
        verbose_name_plural = _("Подборки категорий")
        ordering = ["sort_order", "name"]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        allowed_forms = {value for value, _label in DOSAGE_FORM_CHOICES}
        unknown_forms = [form for form in _split_csv(self.dosage_forms) if form not in allowed_forms]
        if unknown_forms:
            raise ValidationError({"dosage_forms": _("Неизвестные формы: %s") % ", ".join(unknown_forms)})
        if not (_split_csv(self.atc_prefixes) or _split_csv(self.name_keywords) or _split_csv(self.dosage_forms)):
            raise ValidationError(_("Заполните коды АТХ, слова в названии или формы — иначе подборка повторит категорию."))

    def medicine_filter(self) -> Q:
        """Условие правила для MedicineProduct (без ограничения категорией)."""
        include = Q()
        for prefix in _split_csv(self.atc_prefixes):
            include |= Q(atc_code__startswith=prefix.upper())
        for word in _split_csv(self.name_keywords):
            include |= Q(name__icontains=word)
        condition = include
        forms = _split_csv(self.dosage_forms)
        if forms:
            condition &= Q(dosage_form__in=forms)
        for prefix in _split_csv(self.exclude_atc_prefixes):
            condition &= ~Q(atc_code__startswith=prefix.upper())
        # Запрещённые к ввозу в РФ/СНГ в подборки не попадают (TD-024).
        condition &= Q(import_restricted_countries="")
        return condition


class CategoryCollectionTranslation(CategoryLandingSeoMixin, models.Model):
    """Переводы подборки: название для крошек и ссылок плюс SEO страницы."""

    collection = models.ForeignKey(
        CategoryCollection,
        on_delete=models.CASCADE,
        related_name="translations",
        verbose_name=_("Подборка"),
    )
    locale = models.CharField(
        _("Язык"), max_length=10, choices=CategoryTranslation.LOCALE_CHOICES, default="ru", db_index=True,
    )
    name = models.CharField(_("Название"), max_length=200)

    class Meta:
        verbose_name = _("Перевод подборки")
        verbose_name_plural = _("Переводы подборок")
        unique_together = [["collection", "locale"]]
        ordering = ["collection", "locale"]

    def __str__(self):
        return f"{self.collection.name} ({self.get_locale_display()})"


class MedicineGroup(models.Model):
    """Препарат: бренд и все его формы и дозировки на странице /drugs/<slug>.

    Формы выбираются правилом, а не списком: название медикамента начинается с
    бренда (или одного из начал через запятую), за которым идёт пробел, запятая
    или скобка. AI-название тоже начинается с бренда латиницей («MAJEZIK 100 мг,
    таблетки»), поэтому правило работает и до, и после обработки. Формы с отметкой
    «ввоз ограничен» (TD-024, ``import_restricted_countries``) на страницу не попадают.
    """

    slug = models.SlugField(_("Slug"), max_length=200, unique=True)
    name = models.CharField(_("Бренд латиницей"), max_length=200, help_text=_("Как на упаковке: MAJEZIK."))
    name_prefixes = models.CharField(
        _("Начала названий"), max_length=500, blank=True, default="",
        help_text=_("Через запятую, без учёта регистра. Пусто — бренд латиницей."),
    )
    is_active = models.BooleanField(_("Активен"), default=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Препарат (страница бренда)")
        verbose_name_plural = _("Препараты (страницы брендов)")
        ordering = ["sort_order", "name"]

    def __str__(self):
        return self.name

    def prefixes(self) -> list[str]:
        return [prefix.upper() for prefix in (_split_csv(self.name_prefixes) or [self.name])]

    def matches_name(self, name: str) -> bool:
        """То же правило, что medicine_filter, для одного названия."""
        upper = str(name or "").strip().upper()
        return any(
            upper == prefix or (upper.startswith(prefix) and upper[len(prefix)] in " ,(")
            for prefix in self.prefixes()
        )

    def medicine_filter(self) -> Q:
        condition = Q(pk__in=[])
        for prefix in self.prefixes():
            condition |= Q(name__iexact=prefix)
            for separator in (" ", ",", "("):
                condition |= Q(name__istartswith=prefix + separator)
        return condition


class MedicineGroupTranslation(CategoryLandingSeoMixin, models.Model):
    """Тексты страницы препарата на одном языке. Пустые H1/title/description — шаблон фронта."""

    group = models.ForeignKey(
        MedicineGroup, on_delete=models.CASCADE, related_name="translations", verbose_name=_("Препарат"),
    )
    locale = models.CharField(
        _("Язык"), max_length=10, choices=CategoryTranslation.LOCALE_CHOICES, default="ru", db_index=True,
    )
    name = models.CharField(_("Название"), max_length=200, help_text=_("Кириллицей для ru: Мажезик."))
    active_ingredient = models.CharField(_("Действующее вещество"), max_length=300, blank=True, default="")
    indications = models.TextField(
        _("От чего помогает"), blank=True, default="",
        help_text=_("Кратко по инструкциям производителя. Абзацы через пустую строку."),
    )
    usage_summary = models.TextField(
        _("Как применять — кратко"), blank=True, default="",
        help_text=_("Без доз: подробности — в инструкции каждой формы. Абзацы через пустую строку."),
    )

    class Meta:
        verbose_name = _("Перевод препарата")
        verbose_name_plural = _("Переводы препаратов")
        unique_together = [["group", "locale"]]
        ordering = ["group", "locale"]

    def __str__(self):
        return f"{self.group.name} ({self.get_locale_display()})"


class CategoryMedicines(Category):
    class Meta:
        proxy = True
        verbose_name = _("Категория — Медицина")
        verbose_name_plural = _("Категории — Медицина")


class CategorySupplements(Category):
    class Meta:
        proxy = True
        verbose_name = _("Категория — БАДы")
        verbose_name_plural = _("Категории — БАДы")


class CategoryMedicalEquipment(Category):
    class Meta:
        proxy = True
        verbose_name = _("Категория — Медтехника")
        verbose_name_plural = _("Категории — Медтехника")


class CategoryTableware(Category):
    class Meta:
        proxy = True
        verbose_name = _("Категория — Посуда")
        verbose_name_plural = _("Категории — Посуда")


class CategoryFurniture(Category):
    class Meta:
        proxy = True
        verbose_name = _("Категория — Мебель")
        verbose_name_plural = _("Категории — Мебель")


class CategoryAccessories(Category):
    class Meta:
        proxy = True
        verbose_name = _("Категория — Аксессуары")
        verbose_name_plural = _("Категории — Аксессуары")


class CategoryJewelry(Category):
    class Meta:
        proxy = True
        verbose_name = _("Категория — Украшения")
        verbose_name_plural = _("Категории — Украшения")


class CategoryUnderwear(Category):
    class Meta:
        proxy = True
        verbose_name = _("Категория — Нижнее бельё")
        verbose_name_plural = _("Категории — Нижнее бельё")


class CategoryHeadwear(Category):
    class Meta:
        proxy = True
        verbose_name = _("Категория — Головные уборы")
        verbose_name_plural = _("Категории — Головные уборы")


class CategoryBooks(Category):
    """Прокси-модель для категорий книг (жанров)."""
    class Meta:
        proxy = True
        verbose_name = _("Категория — Книги")
        verbose_name_plural = _("Категории — Книги (Жанры)")


class CategoryServices(Category):
    """Прокси-модель для категорий услуг."""
    class Meta:
        proxy = True
        verbose_name = _("Категория — Услуги")
        verbose_name_plural = _("Категории — Услуги")


class CategoryPerfumery(Category):
    """Прокси-модель для категорий парфюмерии."""
    class Meta:
        proxy = True
        verbose_name = _("Категория — Парфюмерия")
        verbose_name_plural = _("Категории — Парфюмерия")


class CategoryIncense(Category):
    """Прокси-модель для категорий благовоний."""
    class Meta:
        proxy = True
        verbose_name = _("Категория — Благовония")
        verbose_name_plural = _("Категории — Благовония")


class MarketingCategory(Category):
    class Meta:
        proxy = True
        app_label = "marketing"
        verbose_name = _("Подкатегория товара")
        verbose_name_plural = _("Маркетинг — Подкатегории товаров")


class MarketingRootCategory(Category):
    class Meta:
        proxy = True
        app_label = "marketing"
        verbose_name = _("Корневая категория")
        verbose_name_plural = _("Маркетинг — Корневые категории")


class CategoryClothing(Category):
    """Прокси-модель для категорий одежды."""
    class Meta:
        proxy = True
        verbose_name = _("Категория — Одежда")
        verbose_name_plural = _("Категории — Одежда")


class CategoryShoes(Category):
    """Прокси-модель для категорий обуви."""
    class Meta:
        proxy = True
        verbose_name = _("Категория — Обувь")
        verbose_name_plural = _("Категории — Обувь")


class CategoryElectronics(Category):
    """Прокси-модель для категорий электроники."""
    class Meta:
        proxy = True
        verbose_name = _("Категория — Электроника")
        verbose_name_plural = _("Категории — Электроника")


class BrandTranslation(models.Model):
    """Переводы для брендов."""
    
    LOCALE_CHOICES = [
        ('ru', _('Русский')),
        ('en', _('Английский')),
    ]
    
    brand = models.ForeignKey(
        'Brand',
        on_delete=models.CASCADE,
        related_name='translations',
        verbose_name=_("Бренд")
    )
    locale = models.CharField(
        _("Язык"),
        max_length=10,
        choices=LOCALE_CHOICES,
        default='ru',
        db_index=True
    )
    name = models.CharField(
        _("Название"),
        max_length=200,
        help_text=_("Переведенное название бренда")
    )
    description = models.TextField(
        _("Описание"),
        blank=True,
        help_text=_("Переведенное описание бренда")
    )
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)
    
    class Meta:
        verbose_name = _("Перевод бренда")
        verbose_name_plural = _("Переводы брендов")
        unique_together = [['brand', 'locale']]
        ordering = ['brand', 'locale']
        indexes = [
            models.Index(fields=['brand', 'locale']),
        ]
    
    def __str__(self):
        return f"{self.brand.name} ({self.get_locale_display()})"


class Brand(models.Model):
    """Бренд товаров."""
    
    name = models.CharField(_("Название"), max_length=200)
    slug = models.SlugField(_("Slug"), max_length=200, unique=True)
    description = models.TextField(_("Описание"), blank=True)
    logo = models.URLField(_("Логотип"), blank=True)
    website = models.URLField(_("Сайт"), blank=True)
    external_id = models.CharField(_("Внешний ID"), max_length=500, blank=True)
    external_data = models.JSONField(_("Внешние данные"), default=dict, blank=True)
    is_active = models.BooleanField(_("Активен"), default=True)
    margin_percent = models.DecimalField(
        _("Маржа, %"), max_digits=5, decimal_places=2, default=0,
        help_text=_("Процент наценки для бренда; перекрывает категорию и наследуется товарами")
    )
    primary_category_slug = models.CharField(
        _("Основная категория (slug)"),
        max_length=64,
        blank=True,
        choices=TOP_CATEGORY_SLUG_CHOICES,
        help_text=_("Основная категория для отображения (например, при переходе на страницу бренда)."),
    )
    category_slugs = ArrayField(
        models.CharField(max_length=64, blank=True),
        default=list,
        blank=True,
        verbose_name=_("Категории бренда"),
        help_text=_("Список slug категорий, в которых представлен бренд (clothing, shoes, sports и т.д.). Puma — clothing, shoes, sports."),
    )
    show_on_homepage = models.BooleanField(
        _("Показывать на главной"),
        default=False,
        db_index=True,
        help_text=_("Если включено, бренд получает ручной приоритет в блоке популярных брендов на главной."),
    )
    homepage_priority = models.PositiveIntegerField(
        _("Приоритет на главной"),
        default=100,
        db_index=True,
        help_text=_("Меньшее число показывается выше. Работает только если включено «Показывать на главной»."),
    )
    exclude_from_marketplaces = models.BooleanField(
        _("Не выгружать на товарные площадки"),
        default=False,
        help_text=_(
            "Товары бренда не попадают в фиды для ВК и Яндекса, а страница товара не отдаёт цену "
            "в товарной разметке — Google не берёт её в Покупки. На сайте и в обычном поиске "
            "товары остаются."
        ),
    )
    card_media = models.FileField(
        _("Медиа для карточки"),
        upload_to=get_brand_card_upload_path,
        null=True,
        blank=True,
        validators=[
            FileExtensionValidator(allowed_extensions=CARD_MEDIA_ALLOWED_EXTENSIONS),
            validate_card_media_file_size,
        ],
        help_text=_("Изображение, GIF или видео для карточки бренда (до 50 МБ)."),
    )
    card_media_external_url = models.URLField(
        _("Внешний URL медиа"),
        max_length=500,
        blank=True,
        default="",
        help_text=_("Ссылка на медиа (например, CDN или AWS S3). Если заполнено, приоритетнее файла."),
    )
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Бренд")
        verbose_name_plural = _("Бренды")
        ordering = ["name"]

    def __str__(self):
        return self.name

    def has_category(self, slug: str) -> bool:
        """Проверяет, представлен ли бренд в категории. slug в category_slugs или (если пусто) primary_category_slug."""
        if not slug:
            return False
        slug = str(slug).strip().lower().replace("_", "-")
        if self.category_slugs:
            return slug in [s.strip().lower().replace("_", "-") for s in self.category_slugs if s]
        return self.primary_category_slug and str(self.primary_category_slug).strip().lower().replace("_", "-") == slug

    def get_card_media_url(self) -> str:
        """Возвращает URL медиа-файла карточки (или пустую строку)."""
        if self.card_media_external_url:
            return _normalize_card_media_url(self.card_media_external_url)
        if self.card_media:
            try:
                return _normalize_card_media_url(self.card_media.url)
            except ValueError:
                return _normalize_card_media_url(self.card_media.name or "")
        return ""


class MarketingBrand(Brand):
    class Meta:
        proxy = True
        app_label = "marketing"
        verbose_name = _("Популярный бренд")
        verbose_name_plural = _("Маркетинг — Популярные бренды")


# ============================================================================
# АБСТРАКТНАЯ БАЗА ДЛЯ ВСЕХ ДОМЕННЫХ ТОВАРОВ
# ============================================================================

class AbstractDomainProduct(models.Model):
    """Абстрактная базовая модель для всех доменных товаров.

    Содержит общие поля, которые есть у каждого доменного товара:
    основная информация, цена, статус, медиа, внешние данные.
    Конкретные домены наследуют эту модель и добавляют свои специфичные поля.

    Для работы shadow-sync с generic Product, дочерний класс должен определить:
        _domain_product_type = "books"  # значение product_type для Product
    """

    # Подклассы переопределяют
    _domain_product_type: str = ""

    # Основная информация
    name = models.CharField(_("Название"), max_length=500)
    slug = models.SlugField(_("Slug"), max_length=500, unique=True)
    description = models.TextField(_("Описание"), blank=True)

    # Пол (e-commerce best practice: единое поле на базовой модели, без дублирования в подклассах)
    GENDER_CHOICES = [
        ("men", _("Мужская")),
        ("women", _("Женская")),
        ("unisex", _("Унисекс")),
        ("kids", _("Детская")),
    ]
    gender = models.CharField(
        _("Пол"),
        max_length=10,
        choices=GENDER_CHOICES,
        blank=True,
        null=True,
        db_index=True,
        help_text=_("Мужская, женская, унисекс, детская. При пустом — используется пол категории."),
    )

    # Категоризация
    category = models.ForeignKey(
        Category,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(class)s_products",
        verbose_name=_("Категория"),
    )
    brand = models.ForeignKey(
        Brand,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(class)s_products",
        verbose_name=_("Бренд"),
    )

    # Цена и валюта
    price = models.DecimalField(
        _("Цена"),
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    currency = models.CharField(
        _("Валюта"),
        max_length=5,
        choices=CURRENCY_CHOICES,
        default="RUB",
    )
    old_price = models.DecimalField(
        _("Старая цена"),
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )

    # Наличие и статус
    is_available = models.BooleanField(_("В наличии"), default=True)
    stock_quantity = models.PositiveIntegerField(
        _("Количество на складе"), null=True, blank=True
    )

    # Изображения и Видео
    main_image = models.URLField(
        _("Главное изображение"),
        max_length=2000,
        blank=True,
    )
    main_image_file = models.ImageField(
        _("Главное изображение (файл)"),
        upload_to=get_product_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    video_url = models.URLField(
        _("URL видео"),
        max_length=2000,
        blank=True,
        help_text=_("URL видео для товара (например, из Instagram постов или IKEA).")
    )
    main_video_file = models.FileField(
        _("Главное видео (файл)"),
        upload_to=get_product_upload_path,
        max_length=500,
        blank=True,
        null=True,
        validators=[
            FileExtensionValidator(allowed_extensions=["mp4", "mov", "webm", "avi", "mkv"]),
        ],
    )

    # Идентификаторы и габариты
    gtin = models.CharField(_("GTIN"), max_length=64, blank=True)
    mpn = models.CharField(_("MPN"), max_length=64, blank=True)
    weight_value = models.DecimalField(
        _("Вес"), max_digits=8, decimal_places=3, null=True, blank=True
    )
    weight_unit = models.CharField(_("Единица веса"), max_length=10, default="g")
    length = models.DecimalField(
        _("Длина"), max_digits=8, decimal_places=3, null=True, blank=True
    )
    width = models.DecimalField(
        _("Ширина"), max_digits=8, decimal_places=3, null=True, blank=True
    )
    height = models.DecimalField(
        _("Высота"), max_digits=8, decimal_places=3, null=True, blank=True
    )
    dimensions_unit = models.CharField(
        _("Единица размера"), max_length=10, default="cm"
    )

    # Внешние данные
    external_id = models.CharField(_("Внешний ID"), max_length=500, blank=True)
    external_url = models.URLField(_("Внешняя ссылка"), blank=True, max_length=2000)
    external_data = models.JSONField(_("Внешние данные"), default=dict, blank=True)

    # SEO (EN) & OpenGraph
    meta_title = models.CharField(
        _("Meta Title"),
        max_length=255,
        blank=True,
        help_text=_("Англоязычный SEO title, используется на всех фронтенд-страницах.")
    )
    meta_description = models.CharField(
        _("Meta Description"),
        max_length=500,
        blank=True,
        help_text=_("Англоязычный SEO description для карточки товара.")
    )
    meta_keywords = models.CharField(
        _("Meta Keywords"),
        max_length=500,
        blank=True,
        help_text=_("Ключевые слова для индексации (англ.).")
    )
    og_title = models.CharField(
        _("OG Title"),
        max_length=255,
        blank=True,
        help_text=_("OpenGraph title (англ.), если отличается от meta title.")
    )
    og_description = models.CharField(
        _("OG Description"),
        max_length=500,
        blank=True,
        help_text=_("OpenGraph description (англ.) для социальных сетей.")
    )
    og_image_url = models.CharField(
        _("OG Image URL"),
        blank=True,
        max_length=2000,
        help_text=_("Ссылка на изображение для OpenGraph, если оно отличается от основного.")
    )

    # Динамические атрибуты
    dynamic_attributes = GenericRelation('ProductAttributeValue')

    # Статус
    is_active = models.BooleanField(_("Активен"), default=True)
    is_new = models.BooleanField(_("Новинка"), default=False)
    is_featured = models.BooleanField(_("Рекомендуемый"), default=False)

    # Временные метки
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        abstract = True
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
        ]

    def __str__(self):
        return self.name

    @property
    def domain_item(self):
        """
        Для доменных моделей возвращает саму себя.
        (Переопределено в Product для поиска доменного объекта)
        """
        return self

    def get_translated_description(self, locale: str = "ru") -> str:
        """Получает переведенное описание товара."""
        translation = self.translations.filter(locale=locale).first()
        if translation and translation.description:
            return translation.description
        return self.description or ""

    @property
    def has_manual_main_image(self):
        """True только при загруженном файле главного фото (не галерея is_main — это не «ручной» выбор для видео)."""
        return bool(self.main_image_file and getattr(self.main_image_file, "name", None))

    def _sync_to_base_product(self):
        """Синхронизирует данные с shadow-копией в Product.

        Создаёт или обновляет запись Product, чтобы CartItem, рекомендации
        и поиск продолжали работать через единую модель Product.
        """
        if not self._domain_product_type:
            return

        product = getattr(self, 'base_product', None)
        # Сигнал Product.post_save может связать доменную запись с shadow Product
        # после её первого сохранения. Экземпляр self при этом остаётся со старым
        # base_product=None; перечитываем связь, чтобы повторное save() не создало
        # второй shadow-товар.
        if not product and self.pk:
            base_product_id = (
                self.__class__.objects.filter(pk=self.pk)
                .values_list("base_product_id", flat=True)
                .first()
            )
            if base_product_id:
                product = Product.objects.filter(pk=base_product_id).first()
                self.base_product = product
        if product:
            from .domain_sync import is_retired_domain_record

            # Товару сменили тип: эта запись осталась от прежнего типа и снята
            # с публикации. Её save() не должен вернуть товару старый тип и
            # выключить его (domain_sync.retire_stale_domain_records).
            if is_retired_domain_record(self, product):
                return
        if not product:
            # Создаём новую shadow-копию
            base_slug = self.slug
            slug = base_slug
            i = 2
            while Product.objects.filter(slug=slug).exists():
                suffix = f"-{i}"
                slug = f"{base_slug[:580 - len(suffix)]}{suffix}"
                i += 1
            product = Product(
                name=self.name,
                slug=slug,
                description=self.description,
                category=self.category,
                gender=getattr(self, 'gender', None) or None,
                brand=self.brand,
                price=self.price,
                currency=self.currency,
                old_price=self.old_price,
                is_available=getattr(self, 'is_available', True),
                stock_quantity=getattr(self, 'stock_quantity', None),
                product_type=self._domain_product_type,
                external_id=self.external_id,
                external_url=self.external_url,
                external_data=self.external_data,
                seo_title=self.meta_title,
                seo_description=self.meta_description,
                keywords=[k.strip() for k in (self.meta_keywords or "").split(",") if k.strip()],
                meta_title=self.meta_title,
                meta_description=self.meta_description,
                meta_keywords=self.meta_keywords,
                og_title=self.og_title,
                og_description=self.og_description,
                og_image_url=self.og_image_url,
                is_active=self.is_active,
                is_new=self.is_new,
                is_featured=self.is_featured,
                main_image=self.main_image,
                main_image_file=self.main_image_file,
            )
            if hasattr(self, 'video_url'):
                product.video_url = self.video_url
            if hasattr(self, 'main_video_file'):
                product.main_video_file = self.main_video_file
                
            product.save()
            # Product.post_save может успеть связать новый shadow-товар с другой
            # доменной строкой (например, при совпадении slug во время импорта).
            # OneToOne не позволяет затем привязать его к текущей строке. Текущая
            # доменная запись — источник создания shadow Product, поэтому она
            # должна владеть этой связью.
            self.__class__.objects.filter(base_product=product).exclude(pk=self.pk).update(
                base_product=None
            )
            self.__class__.objects.filter(pk=self.pk).update(base_product=product)
            # Связь поставлена update() без сигнала: пересчёт поискового текста
            # Product.post_save мог пройти раньше и не увидеть доменных полей.
            from .product_search import schedule_reindex

            schedule_reindex([product.pk])
            return

        # Обновляем существующую shadow-копию
        base_slug = self.slug
        slug = base_slug
        i = 2
        while Product.objects.filter(slug=slug).exclude(pk=product.pk).exists():
            suffix = f"-{i}"
            slug = f"{base_slug[:580 - len(suffix)]}{suffix}"
            i += 1
        product.name = self.name
        product.slug = slug
        product.description = self.description
        product.category = self.category
        product.gender = getattr(self, 'gender', None) or None
        product.brand = self.brand
        product.price = self.price
        product.currency = self.currency
        product.old_price = self.old_price
        product.is_available = getattr(self, 'is_available', True)
        product.stock_quantity = getattr(self, 'stock_quantity', None)
        product.external_id = self.external_id
        product.external_url = self.external_url
        product.external_data = self.external_data
        
        # Видео: не затираем main_video_file и video_url на Product, если на домене файла/ссылки нет.
        domain_has_vf = self.main_video_file and getattr(self.main_video_file, "name", None)
        domain_vu = (self.video_url or "").strip()
        
        if domain_vu:
            product.video_url = self.video_url
        if domain_has_vf:
            product.main_video_file = self.main_video_file
        elif domain_vu == "" and not domain_has_vf:
            # Если в админке явно удалили видео на доменном товаре, то нужно удалить и на базовом.
            # Но при авто-синхронизации (когда domain_item только создался) мы не должны затирать
            # уже скачанный файл. Поэтому мы затираем ТОЛЬКО если доменная модель явно "пустая",
            # но это опасно для скраперов. Оставим безопасный вариант:
            pass

        domain_has_imgf = self.main_image_file and getattr(self.main_image_file, "name", None)
        domain_main_u = (self.main_image or "").strip()

        update_fields = [
            "name", "slug", "description", "category", "gender", "brand",
            "price", "currency", "old_price", "is_available", "stock_quantity",
            "external_id", "external_url", "external_data", "product_type",
            "gtin", "mpn", "weight_value", "weight_unit", "length", "width", "height", "dimensions_unit",
            "seo_title", "seo_description", "keywords", "meta_title", "meta_description",
            "meta_keywords", "og_title", "og_description", "og_image_url",
            "is_active", "is_new", "is_featured"
        ]

        if domain_vu:
            product.video_url = self.video_url
            update_fields.append("video_url")
        if domain_has_vf:
            product.main_video_file = self.main_video_file
            update_fields.append("main_video_file")

        # Габариты
        product.gtin = self.gtin
        product.mpn = self.mpn
        product.weight_value = self.weight_value
        product.weight_unit = self.weight_unit
        product.length = self.length
        product.width = self.width
        product.height = self.height
        product.dimensions_unit = self.dimensions_unit
        
        # SEO
        product.seo_title = self.meta_title
        product.seo_description = self.meta_description
        product.keywords = [k.strip() for k in (self.meta_keywords or "").split(",") if k.strip()]
        product.meta_title = self.meta_title
        product.meta_description = self.meta_description
        product.meta_keywords = self.meta_keywords
        product.og_title = self.og_title
        product.og_description = self.og_description
        product.og_image_url = self.og_image_url
        
        product.main_image = self.main_image
        if domain_has_imgf or not domain_main_u:
            product.main_image_file = self.main_image_file
        # main_image_file при «URL есть, файла на домене нет» не трогаем — см. комментарий к видео выше.
        product.is_active = self.is_active
        product.is_new = self.is_new
        product.is_featured = self.is_featured
        
        product.save()
        if hasattr(self, 'stock_quantity'):
            product.stock_quantity = getattr(self, 'stock_quantity', None)
        product.product_type = self._domain_product_type
        product.external_id = self.external_id
        product.external_url = self.external_url
        product.external_data = self.external_data
        product.old_price = self.old_price
        product.seo_title = self.meta_title
        product.seo_description = self.meta_description
        product.keywords = [k.strip() for k in (self.meta_keywords or "").split(",") if k.strip()]
        product.meta_title = self.meta_title
        product.meta_description = self.meta_description
        product.meta_keywords = self.meta_keywords
        product.og_title = self.og_title
        product.og_description = self.og_description
        product.og_image_url = self.og_image_url
        product.is_active = self.is_active
        product.is_new = self.is_new
        product.is_featured = self.is_featured
        product.main_image = self.main_image
        if domain_has_imgf or not domain_main_u:
            product.main_image_file = self.main_image_file
            update_fields.append("main_image_file")
        if domain_main_u:
            update_fields.append("main_image")

        product.save(update_fields=list(set(update_fields)))

    def delete(self, *args, **kwargs):
        """После удаления доменной строки удаляет связанный shadow Product (один источник правды в админке)."""
        skip_shadow = kwargs.pop("skip_shadow_delete", False)
        base_pk = getattr(self, "base_product_id", None)
        super().delete(*args, **kwargs)
        if base_pk and not skip_shadow:
            from django.apps import apps

            ProductModel = apps.get_model("catalog", "Product")
            ProductModel.objects.filter(pk=base_pk).delete()


class Product(models.Model):
    """Товар в каталоге."""

    PRODUCT_TYPE_CHOICES = [
        ("medicines", _("Медицина")),
        ("supplements", _("БАДы")),
        ("medical_equipment", _("Медтехника")),
        ("clothing", _("Одежда")),
        ("underwear", _("Нижнее бельё")),
        ("headwear", _("Головные уборы")),
        ("shoes", _("Обувь")),
        ("electronics", _("Электроника")),
        ("furniture", _("Мебель")),
        ("tableware", _("Посуда")),
        ("accessories", _("Аксессуары")),
        ("jewelry", _("Украшения")),
        ("books", _("Книги")),
        ("perfumery", _("Парфюмерия")),
        ("uslugi", _("Услуги")),
        ("sports", _("Спорттовары")),
        ("auto_parts", _("Автозапчасти")),
        ("islamic_clothing", _("Исламская одежда")),
        ("incense", _("Благовония")),
    ]

    AVAILABILITY_STATUS_CHOICES = [
        ("in_stock", _("В наличии")),
        ("backorder", _("Под заказ")),
        ("preorder", _("Предзаказ")),
        ("out_of_stock", _("Нет в наличии")),
        ("discontinued", _("Снят с производства")),
    ]
    
    # Основная информация
    name = models.CharField(_("Название"), max_length=500)
    slug = models.SlugField(_("Slug"), max_length=500, unique=True)
    description = models.TextField(_("Описание"), blank=True)
    
    # SEO
    seo_title = models.CharField(_("SEO заголовок"), max_length=255, blank=True, null=True)
    seo_description = models.CharField(_("SEO описание"), max_length=500, blank=True, null=True)
    keywords = models.JSONField(_("Ключевые слова"), default=list, blank=True)

    product_type = models.CharField(
        _("Тип товара"),
        max_length=32,
        choices=PRODUCT_TYPE_CHOICES,
        default="medicines",
        db_index=True,
    )
    
    # Категоризация
    category = models.ForeignKey(
        Category, 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True,
        related_name="products",
        verbose_name=_("Категория")
    )
    gender = models.CharField(
        _("Пол"),
        max_length=10,
        choices=Category.GENDER_CHOICES,
        blank=True,
        null=True,
        db_index=True,
        help_text=_("Синхронизируется из доменного товара или берётся из категории."),
    )
    brand = models.ForeignKey(
        Brand, 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True,
        related_name="products",
        verbose_name=_("Бренд")
    )
    
    # Цена и валюта
    # Базовая цена и валюта из внешнего API
    price = models.DecimalField(
        _("Цена"), 
        max_digits=10, 
        decimal_places=2, 
        null=True, 
        blank=True,
        validators=[MinValueValidator(0)]
    )
    currency = models.CharField(
        _("Валюта"),
        max_length=5,
        choices=CURRENCY_CHOICES,
        default="RUB",
        help_text=_("Выбирается из списка расчётных валют, используемых в прайсах.")
    )
    old_price = models.DecimalField(
        _("Старая цена"), 
        max_digits=10, 
        decimal_places=2, 
        null=True, 
        blank=True,
        validators=[MinValueValidator(0)]
    )

    # Конвертированные и финальные цены
    converted_price_rub = models.DecimalField(
        _("Цена в RUB (конверт.)"), max_digits=12, decimal_places=2, null=True, blank=True
    )
    converted_price_usd = models.DecimalField(
        _("Цена в USD (конверт.)"), max_digits=12, decimal_places=2, null=True, blank=True
    )
    final_price_rub = models.DecimalField(
        _("Итоговая цена RUB"), max_digits=12, decimal_places=2, null=True, blank=True
    )
    final_price_usd = models.DecimalField(
        _("Итоговая цена USD"), max_digits=12, decimal_places=2, null=True, blank=True
    )
    availability_status = models.CharField(
        _("Статус доступности"),
        max_length=32,
        choices=AVAILABILITY_STATUS_CHOICES,
        default="in_stock",
        db_index=True,
    )
    min_order_quantity = models.PositiveIntegerField(
        _("Минимальное количество заказа"), default=1
    )
    pack_quantity = models.PositiveIntegerField(
        _("Количество в упаковке"), null=True, blank=True
    )
    country_of_origin = models.CharField(
        _("Страна происхождения"), max_length=100, blank=True, db_index=True
    )
    gtin = models.CharField(_("GTIN"), max_length=64, blank=True)
    mpn = models.CharField(_("MPN"), max_length=64, blank=True)
    weight_value = models.DecimalField(
        _("Вес"), max_digits=8, decimal_places=3, null=True, blank=True
    )
    weight_unit = models.CharField(_("Единица веса"), max_length=10, default="g")
    length = models.DecimalField(
        _("Длина"), max_digits=8, decimal_places=3, null=True, blank=True
    )
    width = models.DecimalField(
        _("Ширина"), max_digits=8, decimal_places=3, null=True, blank=True
    )
    height = models.DecimalField(
        _("Высота"), max_digits=8, decimal_places=3, null=True, blank=True
    )
    dimensions_unit = models.CharField(
        _("Единица размера"), max_length=10, default="cm"
    )
    
    # Наличие и статус
    is_available = models.BooleanField(_("В наличии"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Количество на складе"), null=True, blank=True)
    
    # Изображения
    main_image = models.URLField(
        _("Главное изображение"),
        max_length=2000,
        blank=True,
        help_text=_("URL основного изображения (ссылка на CDN или внутреннее хранилище).")
    )
    main_image_file = models.ImageField(
        _("Главное изображение (файл)"),
        upload_to=get_product_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    video_url = models.URLField(
        _("URL видео"),
        max_length=2000,
        blank=True,
        help_text=_("URL видео для товара (например, из Instagram постов).")
    )
    main_video_file = models.FileField(
        _("Главное видео (файл)"),
        upload_to=get_product_upload_path,
        max_length=500,
        blank=True,
        null=True,
        validators=[
            FileExtensionValidator(allowed_extensions=["mp4", "mov", "webm", "avi", "mkv"]),
        ],
        help_text=_("Видео-файл товара (загружается в R2/локальное хранилище).")
    )
    
    # Внешние данные
    external_id = models.CharField(_("Внешний ID"), max_length=500, blank=True)
    external_url = models.URLField(_("Внешняя ссылка"), blank=True, max_length=2000)
    external_data = models.JSONField(_("Внешние данные"), default=dict, blank=True)
    meta_title = models.CharField(
        _("Meta Title"),
        max_length=255,
        blank=True,
        help_text=_("Англоязычный SEO title, используется на всех фронтенд-страницах.")
    )
    meta_description = models.CharField(
        _("Meta Description"),
        max_length=500,
        blank=True,
        help_text=_("Англоязычный SEO description для карточки товара.")
    )
    meta_keywords = models.CharField(
        _("Meta Keywords"),
        max_length=500,
        blank=True,
        help_text=_("Ключевые слова для индексации (англ.).")
    )
    og_title = models.CharField(
        _("OG Title"),
        max_length=255,
        blank=True,
        help_text=_("OpenGraph title (англ.), если отличается от meta title.")
    )
    og_description = models.CharField(
        _("OG Description"),
        max_length=500,
        blank=True,
        help_text=_("OpenGraph description (англ.) для социальных сетей.")
    )
    og_image_url = models.CharField(
        _("OG Image URL"),
        blank=True,
        max_length=2000,
        help_text=_("Ссылка на изображение для OpenGraph, если оно отличается от основного.")
    )
    

    
    # Метаданные
    sku = models.CharField(_("SKU"), max_length=100, blank=True)
    barcode = models.CharField(_("Штрихкод"), max_length=50, blank=True)
    
    # Статус
    is_active = models.BooleanField(_("Активен"), default=True)
    is_new = models.BooleanField(_("Новинка"), default=False)
    is_featured = models.BooleanField(_("Рекомендуемый"), default=False)
    
    # Временные метки
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)
    last_synced_at = models.DateTimeField(_("Последняя синхронизация"), null=True, blank=True)
    last_external_updated_at = models.DateTimeField(_("Изменён во внешнем API"), null=True, blank=True)

    class Meta:
        verbose_name = _("Товар (медицина/БАДы/медтехника/аксессуары)")
        verbose_name_plural = _("Товары (медицина/БАДы/медтехника/аксессуары)")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
            models.Index(fields=["product_type"]),
            models.Index(fields=["availability_status"]),
            models.Index(fields=["country_of_origin"]),
        ]

    @property
    def has_manual_main_image(self):
        """Ручное главное фото — только загруженный файл на Product или на доменной модели (не is_main в галерее)."""
        if bool(self.main_image_file and getattr(self.main_image_file, "name", None)):
            return True
        domain = self.domain_item
        if domain and domain != self:
            if bool(domain.main_image_file and getattr(domain.main_image_file, "name", None)):
                return True
        return False

    @property
    def domain_item(self):
        """
        Автоматически находит связанный доменный объект (BookProduct, ClothingProduct и т.д.).
        Если доменный объект не найден, возвращает сам Product (self).
        """
        # Сначала пробуем связь, чей _domain_product_type совпадает с product_type:
        # слепой перебор делал запрос на каждую доменную таблицу для каждого товара.
        pt = str(self.product_type or '').replace('-', '_')
        rels = [rel for rel in self._meta.related_objects if rel.one_to_one]
        rels.sort(key=lambda rel: 0 if str(getattr(rel.related_model, '_domain_product_type', '') or '').replace('-', '_') == pt else 1)
        for rel in rels:
            try:
                accessor_name = rel.get_accessor_name()
                # Игнорируем технические связи (например, переводы) и селф-референсы
                if accessor_name.startswith('_'):
                    continue
                obj = getattr(self, accessor_name, None)
                # Доменный объект должен иметь атрибут _domain_product_type
                if obj and hasattr(obj, '_domain_product_type'):
                    return obj
            except Exception:
                continue
        return self

    def __str__(self):
        return self.name

    def get_translated_description(self, locale: str = 'ru') -> str:
        """Получает переведенное описание товара."""
        translation = self.translations.filter(locale=locale).first()
        if translation and translation.description:
            return translation.description
        return self.description or ''
    
    # Методы для работы с системой ценообразования
    def update_currency_prices(self, target_currencies=None):
        """Обновляет цены товара в разных валютах"""
        if target_currencies is None:
            target_currencies = ['RUB', 'USD', 'KZT', 'EUR', 'TRY']
        
        try:
            from apps.catalog.utils.currency_converter import currency_converter
        except ImportError:
            # Если конвертер недоступен, пропускаем обновление
            return
        
        from django.db import transaction
        import traceback

        if self.price is None or not self.currency:
            return
        
        try:
            with transaction.atomic():
                # Конвертируем в целевые валюты
                results = currency_converter.convert_to_multiple_currencies(
                    self.price, self.currency, target_currencies, apply_margin=True
                )
            
            # Обновляем поля в модели
            if 'RUB' in results and results['RUB']:
                self.converted_price_rub = results['RUB']['converted_price']
                self.final_price_rub = results['RUB']['price_with_margin']
            
            if 'USD' in results and results['USD']:
                self.converted_price_usd = results['USD']['converted_price']
                self.final_price_usd = results['USD']['price_with_margin']
            
            # Создаем или обновляем запись в ProductPrice
            from .currency_models import ProductPrice
            
            price_info, created = ProductPrice.objects.get_or_create(
                product=self,
                defaults={
                    'base_currency': self.currency,
                    'base_price': self.price
                }
            )
            
            # Обновляем базовые данные
            price_info.base_currency = self.currency
            price_info.base_price = self.price
            
            # Обновляем цены в разных валютах
            if 'RUB' in results and results['RUB']:
                price_info.rub_price = results['RUB']['converted_price']
                price_info.rub_price_with_margin = results['RUB']['price_with_margin']
            
            if 'USD' in results and results['USD']:
                price_info.usd_price = results['USD']['converted_price']
                price_info.usd_price_with_margin = results['USD']['price_with_margin']
            
            if 'KZT' in results and results['KZT']:
                price_info.kzt_price = results['KZT']['converted_price']
                price_info.kzt_price_with_margin = results['KZT']['price_with_margin']
            
            if 'EUR' in results and results['EUR']:
                price_info.eur_price = results['EUR']['converted_price']
                price_info.eur_price_with_margin = results['EUR']['price_with_margin']
            
            if 'TRY' in results and results['TRY']:
                price_info.try_price = results['TRY']['converted_price']
                price_info.try_price_with_margin = results['TRY']['price_with_margin']
                
            if 'USDT' in results and results['USDT']:
                price_info.usdt_price = results['USDT']['converted_price']
                price_info.usdt_price_with_margin = results['USDT']['price_with_margin']
            
            price_info.save()
            # Не вызываем self.save() чтобы избежать бесконечной рекурсии
            
        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.error(f"Error updating currency prices for product {self.id}: {str(e)}\n{traceback.format_exc()}")
    
    def _get_variant_price_info(self):
        ext = self.external_data or {}
        source_variant_id = ext.get("source_variant_id")
        if not source_variant_id:
            return None
        product_type = (ext.get("effective_type") or ext.get("source_type") or self.product_type or "").lower()
        variant_model_map = {
            "clothing": ClothingVariant,
            "shoes": ShoeVariant,
            "jewelry": JewelryVariant,
            "furniture": FurnitureVariant,
            "books": BookVariant,
        }
        variant_model = variant_model_map.get(product_type)
        if not variant_model:
            return None
        try:
            from django.contrib.contenttypes.models import ContentType
            from .currency_models import ProductVariantPrice

            content_type = ContentType.objects.get_for_model(variant_model)
            return ProductVariantPrice.objects.filter(
                content_type=content_type,
                object_id=source_variant_id
            ).first()
        except Exception:
            return None

    def get_price_in_currency(self, target_currency):
        """Получает цену в указанной валюте"""
        try:
            from .currency_models import ProductPrice

            variant_price = self._get_variant_price_info()
            if variant_price:
                base_currency = (variant_price.base_currency or '').upper()
                target_currency = (target_currency or '').upper()
                if target_currency == base_currency:
                    return variant_price.base_price
                currency_map = {
                    'RUB': variant_price.rub_price_with_margin,
                    'USD': variant_price.usd_price_with_margin,
                    'KZT': variant_price.kzt_price_with_margin,
                    'EUR': variant_price.eur_price_with_margin,
                    'TRY': variant_price.try_price_with_margin,
                    'USDT': variant_price.usdt_price_with_margin,
                }
                price = currency_map.get(target_currency)
                if price is not None:
                    return price
            
            # Пробуем получить из новой структуры
            try:
                price_info = self.price_info
                
                if target_currency == 'RUB' and price_info.rub_price_with_margin:
                    return price_info.rub_price_with_margin
                elif target_currency == 'USD' and price_info.usd_price_with_margin:
                    return price_info.usd_price_with_margin
                elif target_currency == 'KZT' and price_info.kzt_price_with_margin:
                    return price_info.kzt_price_with_margin
                elif target_currency == 'EUR' and price_info.eur_price_with_margin:
                    return price_info.eur_price_with_margin
                elif target_currency == 'TRY' and price_info.try_price_with_margin:
                    return price_info.try_price_with_margin
                elif target_currency == 'USDT' and price_info.usdt_price_with_margin:
                    return price_info.usdt_price_with_margin
                elif target_currency == self.currency:
                    return price_info.base_price
                    
            except ProductPrice.DoesNotExist:
                pass
            
            # Если цены нет в базе, пробуем конвертировать на лету
            from .utils.currency_converter import currency_converter
            
            if self.price is not None and self.currency:
                _, _, price_with_margin = currency_converter.convert_price(
                    self.price, self.currency, target_currency, apply_margin=True
                )
                return price_with_margin
            
        except Exception:
            pass
    
        return None
    
    def get_all_prices(self):
        """Получает цены во всех валютах (с кэшированием в рамках инстанса)"""
        if hasattr(self, '_all_prices_cache'):
            return self._all_prices_cache
            
        from .currency_models import ProductPrice
        
        prices = {}
        
        try:
            variant_price = self._get_variant_price_info()
            if variant_price:
                base_currency = (variant_price.base_currency or 'TRY').upper()
                prices[base_currency] = {
                    'original_price': variant_price.base_price,
                    'converted_price': variant_price.base_price,
                    'price_with_margin': variant_price.base_price,
                    'is_base_price': True
                }
                if variant_price.rub_price_with_margin:
                    prices['RUB'] = {
                        'original_price': variant_price.rub_price,
                        'converted_price': variant_price.rub_price,
                        'price_with_margin': variant_price.rub_price_with_margin,
                        'is_base_price': False
                    }
                if variant_price.usd_price_with_margin:
                    prices['USD'] = {
                        'original_price': variant_price.usd_price,
                        'converted_price': variant_price.usd_price,
                        'price_with_margin': variant_price.usd_price_with_margin,
                        'is_base_price': False
                    }
                if variant_price.kzt_price_with_margin:
                    prices['KZT'] = {
                        'original_price': variant_price.kzt_price,
                        'converted_price': variant_price.kzt_price,
                        'price_with_margin': variant_price.kzt_price_with_margin,
                        'is_base_price': False
                    }
                if variant_price.eur_price_with_margin:
                    prices['EUR'] = {
                        'original_price': variant_price.eur_price,
                        'converted_price': variant_price.eur_price,
                        'price_with_margin': variant_price.eur_price_with_margin,
                        'is_base_price': False
                    }
                if variant_price.try_price_with_margin:
                    prices['TRY'] = {
                        'original_price': variant_price.try_price,
                        'converted_price': variant_price.try_price,
                        'price_with_margin': variant_price.try_price_with_margin,
                        'is_base_price': False
                    }
                if variant_price.usdt_price_with_margin:
                    prices['USDT'] = {
                        'original_price': variant_price.usdt_price,
                        'converted_price': variant_price.usdt_price,
                        'price_with_margin': variant_price.usdt_price_with_margin,
                        'is_base_price': False
                    }
                self._all_prices_cache = prices
                return prices

            price_info = self.price_info
            if price_info:
                # Базовая цена (если price_info только что создан, base_currency может быть из продукта)
                base_currency = (price_info.base_currency or self.currency or 'RUB').upper()
                prices[base_currency] = {
                    'original_price': price_info.base_price,
                    'converted_price': price_info.base_price,
                    'price_with_margin': price_info.base_price,
                    'is_base_price': True
                }
                
                # RUB
                if price_info.rub_price_with_margin:
                    prices['RUB'] = {
                        'original_price': price_info.rub_price,
                        'converted_price': price_info.rub_price,
                        'price_with_margin': price_info.rub_price_with_margin,
                        'is_base_price': False
                    }
                
                # USD
                if price_info.usd_price_with_margin:
                    prices['USD'] = {
                        'original_price': price_info.usd_price,
                        'converted_price': price_info.usd_price,
                        'price_with_margin': price_info.usd_price_with_margin,
                        'is_base_price': False
                    }
                
                # KZT
                if price_info.kzt_price_with_margin:
                    prices['KZT'] = {
                        'original_price': price_info.kzt_price,
                        'converted_price': price_info.kzt_price,
                        'price_with_margin': price_info.kzt_price_with_margin,
                        'is_base_price': False
                    }
                
                # EUR
                if price_info.eur_price_with_margin:
                    prices['EUR'] = {
                        'original_price': price_info.eur_price,
                        'converted_price': price_info.eur_price,
                        'price_with_margin': price_info.eur_price_with_margin,
                        'is_base_price': False
                    }
                    
                # TRY
                if price_info.try_price_with_margin:
                    prices['TRY'] = {
                        'original_price': price_info.try_price,
                        'converted_price': price_info.try_price,
                        'price_with_margin': price_info.try_price_with_margin,
                        'is_base_price': False
                    }

                # USDT
                if price_info.usdt_price_with_margin:
                    prices['USDT'] = {
                        'original_price': price_info.usdt_price,
                        'converted_price': price_info.usdt_price,
                        'price_with_margin': price_info.usdt_price_with_margin,
                        'is_base_price': False
                    }

        except Exception:
            pass

        # Если не нашли запись с ценами (ProductPrice), используем базовую цену товара как fallback
        if not prices and self.price is not None:
            base_curr = (self.currency or 'RUB').upper()
            prices[base_curr] = {
                'original_price': self.price,
                'converted_price': self.price,
                'price_with_margin': self.price,
                'is_base_price': True
            }

        self._all_prices_cache = prices
        return prices
    
    
    def get_current_price(self, preferred_currency='RUB'):
        """Получает текущую цену в предпочитаемой валюте"""
        # Сначала пробуем получить цену в предпочитаемой валюте
        price = self.get_price_in_currency(preferred_currency)
        if price:
            return price, preferred_currency
        
        # Если нет, пробуем базовую валюту товара
        price = self.get_price_in_currency(self.currency)
        if price:
            return price, self.currency
        
        # Если нет ни чего, возвращаем оригинальную цену
        if self.price:
            return self.price, self.currency
        
        return None, None
    
    def get_price_breakdown(self, target_currency):
        """Получает детализацию цены для указанной валюты"""
        from .utils.currency_converter import currency_converter
        
        if not self.price or not self.currency:
            return None
        
        try:
            return currency_converter.get_price_breakdown(
                self.price, self.currency, target_currency
            )
        except Exception:
            return None
    
    def save(self, *args, **kwargs):
        """Переопределенный метод save с автоматическим обновлением цен."""
        is_new = self.pk is None
        super().save(*args, **kwargs)
        
        # Если у товара есть цена и валюта, обновляем цены в разных валютах
        if self.price is not None and self.currency:
            try:
                self.update_currency_prices()
            except Exception as e:
                import logging
                logger = logging.getLogger(__name__)
                logger.error(f"Error updating currency prices for product {self.id}: {str(e)}")


class ProductSourceOffer(models.Model):
    """Проверяемое предложение конкретного поставщика для покупаемой опции товара.

    ``Product`` остаётся единой идентичностью каталога/корзины. Внешние варианты и
    размеры намеренно хранятся как source keys: доменные модели используют разные
    таблицы вариантов, и GenericForeignKey сделал бы критический checkout-контур
    незащищённым внешним ключом.
    """

    class AvailabilityStatus(models.TextChoices):
        IN_STOCK = "in_stock", _("В наличии")
        OUT_OF_STOCK = "out_of_stock", _("Нет в наличии")
        LIMITED = "limited", _("Ограниченный остаток")
        DISCONTINUED = "discontinued", _("Снят с продажи")
        UNKNOWN = "unknown", _("Неизвестно")
        SOURCE_UNREACHABLE = "source_unreachable", _("Источник недоступен")
        UNSUPPORTED = "unsupported", _("Проверка не поддерживается")

    class StockPrecision(models.TextChoices):
        EXACT = "exact", _("Точный остаток")
        BOOLEAN = "boolean", _("Только наличие")
        UNKNOWN = "unknown", _("Неизвестно")

    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name="source_offers",
        verbose_name=_("Товар"),
    )
    parser_key = models.CharField(
        _("Ключ парсера"),
        max_length=100,
        db_index=True,
        help_text=_("Стабильный ключ parser registry, например zara или flo."),
    )
    parser_config = models.JSONField(_("Конфигурация парсера"), default=dict, blank=True)
    source_domain = models.CharField(_("Домен источника"), max_length=255, db_index=True)
    canonical_url = models.URLField(_("Канонический URL"), max_length=2000)

    # Хэш стабильной source-идентичности защищает уникальность без широкого URL-индекса.
    offer_key = models.CharField(_("Ключ предложения"), max_length=64, editable=False)
    external_product_id = models.CharField(_("Внешний ID товара"), max_length=500, blank=True)
    external_sku = models.CharField(_("Внешний SKU"), max_length=500, blank=True)
    variant_key = models.CharField(_("Ключ варианта"), max_length=500, blank=True)
    size_key = models.CharField(_("Ключ размера"), max_length=100, blank=True)
    selected_options = models.JSONField(_("Выбранные опции"), default=dict, blank=True)

    source_price = models.DecimalField(
        _("Цена источника"),
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    source_currency = models.CharField(_("Валюта источника"), max_length=10, blank=True)
    availability_status = models.CharField(
        _("Статус источника"),
        max_length=32,
        choices=AvailabilityStatus.choices,
        default=AvailabilityStatus.UNKNOWN,
        db_index=True,
    )
    stock_precision = models.CharField(
        _("Точность остатка"),
        max_length=16,
        choices=StockPrecision.choices,
        default=StockPrecision.UNKNOWN,
    )
    stock_quantity = models.PositiveIntegerField(_("Остаток источника"), null=True, blank=True)

    priority = models.PositiveSmallIntegerField(
        _("Приоритет"),
        default=100,
        help_text=_("Меньшее значение выбирается первым."),
    )
    is_active = models.BooleanField(_("Активно"), default=True)
    last_checked_at = models.DateTimeField(_("Последняя проверка"), null=True, blank=True)
    last_successful_check_at = models.DateTimeField(
        _("Последняя успешная проверка"), null=True, blank=True
    )
    last_error_code = models.CharField(_("Код последней ошибки"), max_length=64, blank=True)
    last_error_message = models.TextField(_("Последняя ошибка"), blank=True)
    consecutive_failures = models.PositiveIntegerField(_("Ошибок подряд"), default=0)
    response_metadata = models.JSONField(_("Диагностика ответа"), default=dict, blank=True)
    created_at = models.DateTimeField(_("Создано"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Обновлено"), auto_now=True)

    class Meta:
        verbose_name = _("Предложение источника")
        verbose_name_plural = _("Предложения источников")
        ordering = ["product_id", "priority", "id"]
        indexes = [
            models.Index(
                fields=["product", "is_active", "priority"],
                name="catalog_so_prod_active_pri",
            ),
            models.Index(
                fields=["source_domain", "is_active"],
                name="catalog_so_source_active_idx",
            ),
            models.Index(
                fields=["availability_status", "last_checked_at"],
                name="catalog_so_status_checked_idx",
            ),
            models.Index(
                fields=["parser_key", "last_checked_at"],
                name="catalog_so_parser_checked_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["product", "parser_key", "offer_key"],
                name="catalog_sourceoffer_identity_uniq",
            ),
            models.CheckConstraint(
                condition=~Q(offer_key=""),
                name="catalog_sourceoffer_key_nonempty",
            ),
            models.CheckConstraint(
                condition=(
                    Q(stock_precision="exact", stock_quantity__isnull=False)
                    | Q(
                        stock_precision__in=["boolean", "unknown"],
                        stock_quantity__isnull=True,
                    )
                ),
                name="catalog_sourceoffer_stock_precision",
            ),
            models.CheckConstraint(
                condition=(
                    ~Q(
                        stock_precision="exact",
                        availability_status="in_stock",
                        stock_quantity=0,
                    )
                ),
                name="catalog_sourceoffer_instock_nonzero",
            ),
            models.CheckConstraint(
                condition=(
                    ~Q(stock_precision="exact", availability_status="out_of_stock")
                    | Q(stock_quantity=0)
                ),
                name="catalog_sourceoffer_outstock_zero",
            ),
        ]

    @staticmethod
    def build_offer_key(
        *,
        parser_key: str,
        canonical_url: str,
        external_product_id: str = "",
        external_sku: str = "",
        variant_key: str = "",
        size_key: str = "",
    ) -> str:
        """Возвращает стабильный компактный ключ одного buyable source offer."""
        primary_identity = (
            str(external_sku or "").strip()
            or str(external_product_id or "").strip()
            or str(canonical_url or "").strip()
        )
        identity = "\x1f".join(
            (
                str(parser_key or "").strip().casefold(),
                primary_identity,
                str(variant_key or "").strip(),
                str(size_key or "").strip(),
            )
        )
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def _normalize_identity(self) -> None:
        self.parser_key = str(self.parser_key or "").strip().casefold()
        self.source_currency = str(self.source_currency or "").strip().upper()
        self.source_domain = str(self.source_domain or "").strip().casefold().rstrip(".")
        if not self.source_domain and self.canonical_url:
            self.source_domain = (urlparse(self.canonical_url).hostname or "").casefold().rstrip(".")
        if not self.offer_key:
            self.offer_key = self.build_offer_key(
                parser_key=self.parser_key,
                canonical_url=self.canonical_url,
                external_product_id=self.external_product_id,
                external_sku=self.external_sku,
                variant_key=self.variant_key,
                size_key=self.size_key,
            )

    def clean(self):
        super().clean()
        self._normalize_identity()
        errors = {}
        if not self.parser_key:
            errors["parser_key"] = _("Ключ парсера обязателен.")
        if not self.source_domain:
            errors["source_domain"] = _("Не удалось определить домен источника.")
        if self.stock_precision == self.StockPrecision.EXACT and self.stock_quantity is None:
            errors["stock_quantity"] = _("Для точного остатка требуется количество.")
        if self.stock_precision != self.StockPrecision.EXACT and self.stock_quantity is not None:
            errors["stock_quantity"] = _("Количество допустимо только для точного остатка.")
        if (
            self.stock_precision == self.StockPrecision.EXACT
            and self.availability_status == self.AvailabilityStatus.IN_STOCK
            and self.stock_quantity == 0
        ):
            errors["stock_quantity"] = _("Товар в наличии не может иметь нулевой точный остаток.")
        if (
            self.stock_precision == self.StockPrecision.EXACT
            and self.availability_status == self.AvailabilityStatus.OUT_OF_STOCK
            and self.stock_quantity != 0
        ):
            errors["stock_quantity"] = _("Для отсутствующего товара точный остаток должен быть нулевым.")
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self._normalize_identity()
        super().save(*args, **kwargs)

    def __str__(self):
        option = " / ".join(value for value in (self.variant_key, self.size_key) if value)
        suffix = f" ({option})" if option else ""
        return f"{self.product} — {self.parser_key}{suffix}"


class ProductMarketCheck(models.Model):
    """Последняя точечная проверка справочной цены по пользовательскому спросу.

    Модель намеренно привязана к shadow ``Product``: лекарства используют её только
    как информационное наблюдение, а БАДы в будущем смогут переиспользовать историю
    цены. Торговое наличие и остаток сюда не записываются — для них существует
    отдельный строгий ``ProductSourceOffer``.
    """

    class Status(models.TextChoices):
        PENDING = "pending", _("В очереди")
        RUNNING = "running", _("Выполняется")
        SUCCEEDED = "succeeded", _("Успешно")
        SOURCE_UNAVAILABLE = "source_unavailable", _("Источник недоступен")
        FAILED = "failed", _("Ошибка")

    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name="market_checks",
        verbose_name=_("Товар"),
    )
    source = models.CharField(_("Источник"), max_length=100, db_index=True)
    source_url = models.URLField(_("URL источника"), max_length=2000)
    status = models.CharField(
        _("Статус"),
        max_length=32,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    observed_price = models.DecimalField(
        _("Последняя подтверждённая цена"),
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    observed_currency = models.CharField(_("Валюта"), max_length=10, blank=True)
    previous_price = models.DecimalField(
        _("Цена до последнего изменения"),
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    analog_count = models.PositiveIntegerField(_("Найдено аналогов"), default=0)
    request_count = models.PositiveIntegerField(_("Количество запросов"), default=0)
    task_id = models.CharField(_("ID задачи Celery"), max_length=100, blank=True)
    error_code = models.CharField(_("Код ошибки"), max_length=64, blank=True)
    error_message = models.CharField(_("Безопасное сообщение об ошибке"), max_length=500, blank=True)
    requested_at = models.DateTimeField(_("Последний запрос"), null=True, blank=True)
    started_at = models.DateTimeField(_("Начало проверки"), null=True, blank=True)
    finished_at = models.DateTimeField(_("Завершение проверки"), null=True, blank=True)
    last_success_at = models.DateTimeField(_("Последняя успешная проверка"), null=True, blank=True)
    created_at = models.DateTimeField(_("Создано"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Обновлено"), auto_now=True)

    class Meta:
        verbose_name = _("Проверка справочной цены")
        verbose_name_plural = _("Проверки справочных цен")
        ordering = ["-requested_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["product", "source"],
                name="catalog_marketcheck_product_source_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["status", "requested_at"],
                name="catalog_mc_status_req_idx",
            ),
            models.Index(
                fields=["source", "last_success_at"],
                name="catalog_mc_source_ok_idx",
            ),
        ]

    def __str__(self):
        return f"{self.product} — {self.source}: {self.status}"


class SeoTranslationMixin(models.Model):
    """Локализованные SEO-поля для переводов товарных моделей."""

    meta_title = models.CharField(_("Meta Title"), max_length=255, blank=True)
    meta_description = models.CharField(_("Meta Description"), max_length=500, blank=True)
    meta_keywords = models.CharField(_("Meta Keywords"), max_length=500, blank=True)
    og_title = models.CharField(_("OG Title"), max_length=255, blank=True)
    og_description = models.CharField(_("OG Description"), max_length=500, blank=True)

    class Meta:
        abstract = True


class ProductTranslation(SeoTranslationMixin, models.Model):
    """Переводы для товаров."""
    
    LOCALE_CHOICES = [
        ('ru', _('Русский')),
        ('en', _('Английский')),
    ]
    
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name='translations',
        verbose_name=_("Товар")
    )
    locale = models.CharField(
        _("Язык"),
        max_length=10,
        choices=LOCALE_CHOICES,
        default='ru',
        db_index=True
    )
    name = models.CharField(
        _("Название"),
        max_length=500,
        blank=True,
        help_text=_("Переведенное название товара")
    )
    description = models.TextField(
        _("Описание"),
        blank=True,
        help_text=_("Переведенное описание товара")
    )
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)
    
    class Meta:
        verbose_name = _("Перевод товара")
        verbose_name_plural = _("Переводы товаров")
        unique_together = [['product', 'locale']]
        ordering = ['product', 'locale']
        indexes = [
            models.Index(fields=['product', 'locale']),
        ]
    
    def __str__(self):
        return f"{self.product.name} ({self.get_locale_display()})"


class ProductSlugHistory(models.Model):
    """Старый slug товара → товар, для 301 со старого URL (DEVELOPMENT_RULES §5.4).

    Пишется сигналами при смене slug у Product и доменных моделей (signals.py);
    resolve ищет здесь, только если живого товара с таким slug нет. Slug
    глобально уникален среди товаров, поэтому old_slug уникален: если тот же
    slug освобождается повторно, строка переходит к последнему владельцу.
    """

    old_slug = models.CharField(_("Старый slug"), max_length=600, unique=True)
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name="slug_history",
        verbose_name=_("Товар"),
    )
    product_type = models.CharField(_("Тип товара"), max_length=32)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Старый slug товара")
        verbose_name_plural = _("Старые slug товаров")
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.old_slug} → {self.product_id}"








class ProductImage(models.Model):
    """Изображение товара."""
    
    product = models.ForeignKey(
        Product, 
        on_delete=models.CASCADE, 
        related_name="images",
        verbose_name=_("Товар")
    )
    image_url = models.URLField(
        _("URL изображения"),
        max_length=2000,
        blank=True,
        help_text=_("Ссылка на изображение (CDN или медиа-хостинг); файл не сохраняется в проекте.")
    )
    image_file = models.ImageField(
        _("Изображение (файл)"),
        upload_to=get_product_image_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    video_url = models.URLField(
        _("URL видео"),
        max_length=2000,
        blank=True,
        help_text=_("URL видео (Instagram, YouTube и т.д.).")
    )
    video_file = models.FileField(
        _("Видео (файл)"),
        upload_to=get_product_image_upload_path,
        max_length=500,
        blank=True,
        null=True,
        validators=[
            FileExtensionValidator(allowed_extensions=["mp4", "mov", "webm", "avi", "mkv"]),
        ],
        help_text=_("Видео-файл (загружается в R2/локальное хранилище).")
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    image_hash = models.CharField(_("Хэш изображения"), max_length=64, blank=True, null=True, db_index=True)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение товара")
        verbose_name_plural = _("Изображения товаров")
        ordering = ["sort_order", "created_at"]

    def __str__(self):
        return f"Изображение {self.product.name}"


class ClothingVariant(models.Model):
    """Вариант одежды (цвет, цены, остаток, галерея). Размеры хранятся отдельно."""

    product = models.ForeignKey(
        "ClothingProduct",
        on_delete=models.CASCADE,
        related_name="variants",
        verbose_name=_("Товар одежды (родитель)")
    )
    name = models.CharField(_("Название варианта"), max_length=500, blank=True)
    name_en = models.CharField(_("Название (англ.)"), max_length=500, blank=True)
    slug = models.SlugField(_("Slug варианта"), max_length=600, unique=True, help_text=_("Автогенерация по названию/цвету/размеру, можно переопределить."))
    color = models.CharField(_("Цвет"), max_length=50, blank=True)
    # size поле оставлено для обратной совместимости, но не используется как источник доступных размеров
    size = models.CharField(
        _("Размер (устарело)"),
        max_length=50,
        blank=True,
        help_text=_("Используйте таблицу размеров ниже; поле оставлено для совместимости.")
    )
    sku = models.CharField(_("SKU"), max_length=100, blank=True)
    barcode = models.CharField(_("Штрихкод"), max_length=100, blank=True)
    gtin = models.CharField(_("GTIN"), max_length=100, blank=True)
    mpn = models.CharField(_("MPN"), max_length=100, blank=True)
    price = models.DecimalField(_("Цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    currency = models.CharField(_("Валюта"), max_length=5, choices=CURRENCY_CHOICES, default="RUB")
    old_price = models.DecimalField(_("Старая цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    is_available = models.BooleanField(_("В наличии"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Количество на складе"), null=True, blank=True)
    main_image = models.URLField(_("Главное изображение варианта"), blank=True, max_length=2000)
    main_image_file = models.ImageField(
        _("Главное изображение варианта (файл)"),
        upload_to=get_domain_variant_main_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    external_id = models.CharField(_("Внешний ID"), max_length=500, blank=True)
    external_url = models.URLField(_("Внешняя ссылка"), blank=True, max_length=2000)
    external_data = models.JSONField(_("Внешние данные"), default=dict, blank=True)
    is_active = models.BooleanField(_("Активен"), default=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Вариант одежды")
        verbose_name_plural = _("Варианты одежды")
        ordering = ["product", "sort_order", "-created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
            models.Index(fields=["slug"]),
            models.Index(fields=["is_active", "is_available"]),
        ]

    def __str__(self):
        base = self.name or self.product.name
        attrs = f"{self.color or ''} {self.size or ''}".strip()
        return f"{base} ({attrs})" if attrs else base

    def save(self, *args, **kwargs):
        """Автогенерация slug, если не заполнен."""
        if not self.slug:
            base_name = self.name or self.product.name
            composed = f"{base_name}-{self.color or ''}-{self.size or ''}".strip()
            base_slug = (slugify(composed)[:580] or slugify(base_name)[:580]).strip('-')
            if not base_slug:
                base_slug = f"v-{uuid.uuid4().hex[:12]}"
            slug = base_slug
            i = 2
            while self.__class__.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                suffix = f"-{i}"
                slug = f"{base_slug[:580 - len(suffix)]}{suffix}"
                i += 1
            self.slug = slug
        super().save(*args, **kwargs)


class ClothingVariantSize(models.Model):
    """Размер внутри цветового варианта одежды."""

    variant = models.ForeignKey(
        ClothingVariant,
        on_delete=models.CASCADE,
        related_name="sizes",
        verbose_name=_("Вариант одежды")
    )
    size = models.CharField(
        _("Размер"),
        max_length=50,
        blank=True,
        help_text=_("Например S, M, L или 48, 50.")
    )
    is_available = models.BooleanField(_("Доступен"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Остаток"), null=True, blank=True)
    gtin = models.CharField(
        _("GTIN размера"),
        max_length=14,
        blank=True,
        help_text=_("Штрихкод производителя (EAN/UPC), дополненный нулями до 14 цифр. По нему находим тот же товар у другого продавца."),
    )
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Размер варианта одежды")
        verbose_name_plural = _("Размеры варианта одежды")
        ordering = ["variant", "sort_order", "size"]
        indexes = [
            models.Index(fields=["gtin"], name="clothing_vsize_gtin_idx"),
            models.Index(fields=["variant", "sort_order"]),
            models.Index(fields=["variant", "size"]),
        ]

    def __str__(self):
        return f"{self.variant} — {self.size}"


class ClothingVariantImage(models.Model):
    """Изображение варианта одежды."""

    variant = models.ForeignKey(
        ClothingVariant,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Вариант одежды")
    )
    image_url = models.URLField(
        _("URL изображения"),
        max_length=2000,
        help_text=_("Ссылка на изображение (CDN или медиа-хостинг); файл не сохраняется в проекте.")
    )
    image_file = models.ImageField(
        _("Изображение (файл)"),
        upload_to=get_domain_variant_gallery_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение варианта одежды")
        verbose_name_plural = _("Изображения вариантов одежды")
        ordering = ["sort_order", "created_at"]
        indexes = [
            models.Index(fields=["variant", "sort_order"]),
        ]

    def __str__(self):
        return f"Изображение варианта {self.variant}"


class PriceHistory(models.Model):
    """История изменения цен товара."""
    
    product = models.ForeignKey(
        Product, 
        on_delete=models.CASCADE, 
        related_name="price_history",
        verbose_name=_("Товар")
    )
    price = models.DecimalField(_("Цена"), max_digits=10, decimal_places=2)
    currency = models.CharField(
        _("Валюта"),
        max_length=5,
        choices=CURRENCY_CHOICES,
        default="RUB",
        help_text=_("Выбирается из списка расчётных валют, используемых в прайсах.")
    )
    recorded_at = models.DateTimeField(_("Дата записи"), auto_now_add=True)
    source = models.CharField(_("Источник"), max_length=50, default="api")

    class Meta:
        verbose_name = _("История цен")
        verbose_name_plural = _("История цен")
        ordering = ["-recorded_at"]

    def __str__(self):
        return f"{self.product.name} - {self.price} {self.currency} ({self.recorded_at})"


class Favorite(models.Model):
    """Избранное пользователя."""
    
    user = models.ForeignKey(
        'users.User',
        on_delete=models.CASCADE,
        related_name='favorites',
        null=True,
        blank=True,
        verbose_name=_("Пользователь")
    )
    
    # GenericForeignKey для поддержки всех типов товаров
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        verbose_name=_("Тип товара")
    )
    object_id = models.PositiveIntegerField(verbose_name=_("ID товара"))
    product = GenericForeignKey('content_type', 'object_id')
    
    session_key = models.CharField(
        _("Ключ сессии"),
        max_length=100,
        null=True,
        blank=True,
        help_text=_("Для анонимных пользователей")
    )
    chosen_size = models.CharField(
        _("Выбранный размер"),
        max_length=50,
        blank=True,
        default="",
        help_text=_("Для обуви/одежды с сеткой размеров — как в корзине; иначе пусто."),
    )
    created_at = models.DateTimeField(_("Дата добавления"), auto_now_add=True)

    class Meta:
        verbose_name = _("Избранное")
        verbose_name_plural = _("Избранное")
        unique_together = [
            ('user', 'content_type', 'object_id', 'chosen_size'),
            ('session_key', 'content_type', 'object_id', 'chosen_size'),
        ]
        indexes = [
            models.Index(fields=['user', 'created_at']),
            models.Index(fields=['session_key', 'created_at']),
            models.Index(fields=['content_type', 'object_id']),
        ]
        ordering = ['-created_at']

    def __str__(self):
        user_str = self.user.email if self.user else f"Session: {self.session_key}"
        product_name = getattr(self.product, 'name', 'Unknown')
        return f"{user_str} - {product_name}"


# ============================================================================
# МОДЕЛИ ДЛЯ ОДЕЖДЫ, ОБУВИ И ЭЛЕКТРОНИКИ
# ============================================================================

class ClothingProduct(AbstractDomainProduct):
    """Товар одежды."""

    _domain_product_type = "clothing"

    # Связь с generic Product (shadow-копия)
    base_product = models.OneToOneField(
        Product,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="clothing_item",
        verbose_name=_("Базовый товар (shadow)"),
    )
    
    # Специфичные для одежды поля (размер и цвет управляются через Варианты ниже)
    size = models.CharField(_("Размер"), max_length=20, blank=True)
    color = models.CharField(_("Цвет"), max_length=50, blank=True)
    # material и season удалены — используйте Динамические атеры (ProductAttributeValue)
    
    # Изображения и видео (специфичные для одежды, которых нет в базовой)
    video_url = models.URLField(
        _("URL видео"),
        max_length=2000,
        blank=True,
        help_text=_("URL видео для товара (например, из Instagram). При сохранении скачивается в хранилище."),
    )
    main_video_file = models.FileField(
        _("Главное видео (файл)"),
        upload_to=get_domain_main_upload_path,
        max_length=500,
        blank=True,
        null=True,
        validators=[
            FileExtensionValidator(allowed_extensions=["mp4", "mov", "webm", "avi", "mkv"]),
        ],
    )

    class Meta:
        verbose_name = _("Товар одежды")
        verbose_name_plural = _("Товары одежды")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()


class ClothingProductSize(models.Model):
    product = models.ForeignKey(
        ClothingProduct,
        on_delete=models.CASCADE,
        related_name="sizes",
        verbose_name=_("Товар одежды")
    )
    size = models.CharField(
        _("Размер"),
        max_length=50,
        blank=True,
        help_text=_("Например S, M, L или 48, 50.")
    )
    is_available = models.BooleanField(_("Доступен"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Остаток"), null=True, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Размер товара одежды")
        verbose_name_plural = _("Размеры товара одежды")
        ordering = ["product", "sort_order", "size"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
            models.Index(fields=["product", "size"]),
        ]

    def __str__(self):
        return f"{self.product.name} - {self.size}"


class ClothingProductTranslation(SeoTranslationMixin, models.Model):
    """Переводы для товаров одежды."""
    
    LOCALE_CHOICES = [
        ('ru', _('Русский')),
        ('en', _('Английский')),
    ]
    
    product = models.ForeignKey(
        ClothingProduct,
        on_delete=models.CASCADE,
        related_name='translations',
        verbose_name=_("Товар одежды")
    )
    locale = models.CharField(
        _("Язык"),
        max_length=10,
        choices=LOCALE_CHOICES,
        default='ru',
        db_index=True
    )
    name = models.CharField(
        _("Название"),
        max_length=500,
        blank=True,
        help_text=_("Переведенное название товара одежды")
    )
    description = models.TextField(
        _("Описание"),
        blank=True,
        help_text=_("Переведенное описание товара одежды")
    )
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)
    
    class Meta:
        verbose_name = _("Перевод товара одежды")
        verbose_name_plural = _("Переводы товаров одежды")
        unique_together = [['product', 'locale']]
        ordering = ['product', 'locale']
        indexes = [
            models.Index(fields=['product', 'locale']),
        ]
    
    def __str__(self):
        return f"{self.product.name} ({self.get_locale_display()})"


class ClothingProductImage(models.Model):
    """Изображение товара одежды."""

    product = models.ForeignKey(
        ClothingProduct,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Товар одежды")
    )
    image_url = models.URLField(
        _("URL изображения"),
        max_length=2000,
        help_text=_("Ссылка на изображение (CDN или медиа-хостинг); файл не сохраняется в проекте.")
    )
    image_file = models.ImageField(
        _("Изображение (файл)"),
        upload_to=get_domain_gallery_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение товара одежды")
        verbose_name_plural = _("Изображения товаров одежды")
        ordering = ["sort_order", "created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
        ]

    def __str__(self):
        return f"Изображение {self.product.name}"


class ShoeProduct(AbstractDomainProduct):
    """Товар обуви."""

    _domain_product_type = "shoes"

    SHOE_SIZE_CHOICES = [
        ("35", "35"),
        ("36", "36"),
        ("37", "37"),
        ("38", "38"),
        ("39", "39"),
        ("40", "40"),
        ("41", "41"),
        ("42", "42"),
        ("43", "43"),
        ("44", "44"),
        ("45", "45"),
        ("46", "46"),
        ("47", "47"),
        ("48", "48"),
    ]

    # Связь с generic Product (shadow-копия)
    base_product = models.OneToOneField(
        Product,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="shoe_item",
        verbose_name=_("Базовый товар (shadow)"),
    )

    # Специфичные для обуви поля (размер и цвет управляются через Варианты)
    size = models.CharField(
        _("Размер"),
        max_length=20,
        blank=True,
        choices=SHOE_SIZE_CHOICES,
        help_text=_("Выберите размер в EU-формате; при необходимости можно оставить пустым.")
    )
    color = models.CharField(_("Цвет"), max_length=50, blank=True)
    # material, heel_height, sole_type удалены — используйте Динамические атрибуты (ProductAttributeValue)

    class Meta:
        verbose_name = _("Товар обуви")
        verbose_name_plural = _("Товары обуви")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()


class ShoeProductSize(models.Model):
    product = models.ForeignKey(
        ShoeProduct,
        on_delete=models.CASCADE,
        related_name="sizes",
        verbose_name=_("Товар обуви")
    )
    size = models.CharField(
        _("Размер"),
        max_length=20,
        blank=True,
        help_text=_("EU размер, например 40, 41, 42.")
    )
    is_available = models.BooleanField(_("Доступен"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Остаток"), null=True, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Размер товара обуви")
        verbose_name_plural = _("Размеры товара обуви")
        ordering = ["product", "sort_order", "size"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
            models.Index(fields=["product", "size"]),
        ]

    def __str__(self):
        return f"{self.product.name} - {self.size}"


class ShoeProductTranslation(SeoTranslationMixin, models.Model):
    """Переводы для товаров обуви."""
    
    LOCALE_CHOICES = [
        ('ru', _('Русский')),
        ('en', _('Английский')),
    ]
    
    product = models.ForeignKey(
        ShoeProduct,
        on_delete=models.CASCADE,
        related_name='translations',
        verbose_name=_("Товар обуви")
    )
    locale = models.CharField(
        _("Язык"),
        max_length=10,
        choices=LOCALE_CHOICES,
        default='ru',
        db_index=True
    )
    name = models.CharField(
        _("Название"),
        max_length=500,
        blank=True,
        help_text=_("Переведенное название товара обуви")
    )
    description = models.TextField(
        _("Описание"),
        blank=True,
        help_text=_("Переведенное описание товара обуви")
    )
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)
    
    class Meta:
        verbose_name = _("Перевод товара обуви")
        verbose_name_plural = _("Переводы товаров обуви")
        unique_together = [['product', 'locale']]
        ordering = ['product', 'locale']
        indexes = [
            models.Index(fields=['product', 'locale']),
        ]
    
    def __str__(self):
        return f"{self.product.name} ({self.get_locale_display()})"


class ShoeProductImage(models.Model):
    """Изображение товара обуви."""

    product = models.ForeignKey(
        ShoeProduct,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Товар обуви")
    )
    image_url = models.URLField(
        _("URL изображения"),
        max_length=2000,
        help_text=_("Ссылка на изображение (CDN или медиа-хостинг); файл не сохраняется в проекте.")
    )
    image_file = models.ImageField(
        _("Изображение (файл)"),
        upload_to=get_domain_gallery_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение товара обуви")
        verbose_name_plural = _("Изображения товаров обуви")
        ordering = ["sort_order", "created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
        ]

    def __str__(self):
        return f"Изображение {self.product.name}"


class ShoeVariant(models.Model):
    """Вариант обуви (цвет, цены, остаток, галерея). Размеры хранятся отдельно."""

    product = models.ForeignKey(
        ShoeProduct,
        on_delete=models.CASCADE,
        related_name="variants",
        verbose_name=_("Товар (родитель)")
    )
    name = models.CharField(_("Название варианта"), max_length=500, blank=True)
    name_en = models.CharField(_("Название (англ.)"), max_length=500, blank=True)
    slug = models.SlugField(_("Slug варианта"), max_length=600, unique=True, help_text=_("Автогенерация по названию/цвету/размеру, можно переопределить."))
    color = models.CharField(_("Цвет"), max_length=50, blank=True)
    # size поле оставлено для обратной совместимости, но не используется как источник доступных размеров
    size = models.CharField(
        _("Размер (устарело)"),
        max_length=20,
        blank=True,
        help_text=_("Используйте таблицу размеров ниже; поле оставлено для совместимости.")
    )
    sku = models.CharField(_("SKU"), max_length=100, blank=True)
    barcode = models.CharField(_("Штрихкод"), max_length=100, blank=True)
    gtin = models.CharField(_("GTIN"), max_length=100, blank=True)
    mpn = models.CharField(_("MPN"), max_length=100, blank=True)
    price = models.DecimalField(_("Цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    currency = models.CharField(_("Валюта"), max_length=5, choices=CURRENCY_CHOICES, default="RUB")
    old_price = models.DecimalField(_("Старая цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    is_available = models.BooleanField(_("В наличии"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Количество на складе"), null=True, blank=True)
    main_image = models.URLField(_("Главное изображение варианта"), blank=True, max_length=2000)
    main_image_file = models.ImageField(
        _("Главное изображение варианта (файл)"),
        upload_to=get_domain_variant_main_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    external_id = models.CharField(_("Внешний ID"), max_length=500, blank=True)
    external_url = models.URLField(_("Внешняя ссылка"), blank=True, max_length=2000)
    external_data = models.JSONField(_("Внешние данные"), default=dict, blank=True)
    is_active = models.BooleanField(_("Активен"), default=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Вариант обуви")
        verbose_name_plural = _("Варианты обуви")
        ordering = ["product", "sort_order", "-created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
            models.Index(fields=["slug"]),
            models.Index(fields=["is_active", "is_available"]),
        ]

    def __str__(self):
        base = self.name or self.product.name
        attrs = f"{self.color or ''} {self.size or ''}".strip()
        return f"{base} ({attrs})" if attrs else base

    def save(self, *args, **kwargs):
        """Автогенерация slug, если не заполнен."""
        if not self.slug:
            base_name = self.name or self.product.name
            composed = f"{base_name}-{self.color or ''}-{self.size or ''}".strip()
            base_slug = (slugify(composed)[:580] or slugify(base_name)[:580]).strip('-')
            if not base_slug:
                base_slug = f"v-{uuid.uuid4().hex[:12]}"
            slug = base_slug
            i = 2
            while self.__class__.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                suffix = f"-{i}"
                slug = f"{base_slug[:580 - len(suffix)]}{suffix}"
                i += 1
            self.slug = slug
        super().save(*args, **kwargs)


class ShoeVariantSize(models.Model):
    """Размер внутри цветового варианта обуви."""

    variant = models.ForeignKey(
        ShoeVariant,
        on_delete=models.CASCADE,
        related_name="sizes",
        verbose_name=_("Вариант обуви")
    )
    size = models.CharField(
        _("Размер"),
        max_length=20,
        blank=True,
        help_text=_("EU размер, например 40, 41, 42.")
    )
    is_available = models.BooleanField(_("Доступен"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Остаток"), null=True, blank=True)
    gtin = models.CharField(
        _("GTIN размера"),
        max_length=14,
        blank=True,
        help_text=_("Штрихкод производителя (EAN/UPC), дополненный нулями до 14 цифр. По нему находим тот же товар у другого продавца."),
    )
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Размер варианта обуви")
        verbose_name_plural = _("Размеры варианта обуви")
        ordering = ["variant", "sort_order", "size"]
        indexes = [
            models.Index(fields=["gtin"], name="shoe_vsize_gtin_idx"),
            models.Index(fields=["variant", "sort_order"]),
            models.Index(fields=["variant", "size"]),
        ]

    def __str__(self):
        return f"{self.variant} — {self.size}"


class ShoeVariantImage(models.Model):
    """Изображение варианта обуви."""

    variant = models.ForeignKey(
        ShoeVariant,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Вариант обуви")
    )
    image_url = models.URLField(
        _("URL изображения"),
        max_length=2000,
        help_text=_("Ссылка на изображение (CDN или медиа-хостинг); файл не сохраняется в проекте.")
    )
    image_file = models.ImageField(
        _("Изображение (файл)"),
        upload_to=get_domain_variant_gallery_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение варианта обуви")
        verbose_name_plural = _("Изображения вариантов обуви")
        ordering = ["sort_order", "created_at"]
        indexes = [
            models.Index(fields=["variant", "sort_order"]),
        ]

    def __str__(self):
        return f"Изображение варианта {self.variant}"


class JewelryProduct(AbstractDomainProduct):
    """Товар украшений."""

    _domain_product_type = "jewelry"

    JEWELRY_TYPE_CHOICES = [
        ("ring", _("Кольцо")),
        ("bracelet", _("Браслет")),
        ("necklace", _("Цепь/ожерелье")),
        ("earrings", _("Серьги")),
        ("pendant", _("Подвеска")),
    ]

    # Связь с generic Product (shadow-копия)
    base_product = models.OneToOneField(
        Product,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="jewelry_item",
        verbose_name=_("Базовый товар (shadow)"),
    )

    # Специфичные поля для украшений (gender наследуется из AbstractDomainProduct)
    jewelry_type = models.CharField(
        _("Тип украшения"),
        max_length=32,
        choices=JEWELRY_TYPE_CHOICES,
        blank=True,
        help_text=_("ring, bracelet, necklace, earrings, pendant")
    )
    material = models.CharField(_("Материал"), max_length=100, blank=True)
    metal_purity = models.CharField(_("Проба металла"), max_length=50, blank=True)
    stone_type = models.CharField(_("Тип камня"), max_length=100, blank=True)
    carat_weight = models.DecimalField(
        _("Вес камней, карат"),
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True
    )

    # Изображения и видео (переопределяем main_image_file, чтобы сохранить custom upload_to)
    main_image_file = models.ImageField(
        _("Главное изображение (файл)"),
        upload_to=get_jewelry_main_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    video_url = models.URLField(
        _("URL видео"),
        max_length=2000,
        blank=True,
        help_text=_("URL видео (например, Reels из Instagram). При сохранении скачивается в хранилище."),
    )
    main_video_file = models.FileField(
        _("Главное видео (файл)"),
        upload_to=get_jewelry_main_upload_path,
        max_length=500,
        blank=True,
        null=True,
        validators=[
            FileExtensionValidator(allowed_extensions=["mp4", "mov", "webm", "avi", "mkv"]),
        ],
    )

    class Meta:
        verbose_name = _("Товар — Украшения")
        verbose_name_plural = _("Товары — Украшения")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
            models.Index(fields=["jewelry_type"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()


class JewelryProductTranslation(SeoTranslationMixin, models.Model):
    """Переводы для товаров украшений."""

    LOCALE_CHOICES = [
        ('ru', _('Русский')),
        ('en', _('Английский')),
    ]

    product = models.ForeignKey(
        JewelryProduct,
        on_delete=models.CASCADE,
        related_name='translations',
        verbose_name=_("Товар украшений")
    )
    locale = models.CharField(
        _("Язык"),
        max_length=10,
        choices=LOCALE_CHOICES,
        default='ru',
        db_index=True
    )
    name = models.CharField(
        _("Название"),
        max_length=500,
        blank=True,
        help_text=_("Переведенное название товара украшений")
    )
    description = models.TextField(
        _("Описание"),
        blank=True,
        help_text=_("Переведенное описание товара украшений")
    )
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Перевод товара украшений")
        verbose_name_plural = _("Переводы товаров украшений")
        unique_together = [['product', 'locale']]
        ordering = ['product', 'locale']
        indexes = [
            models.Index(fields=['product', 'locale']),
        ]

    def __str__(self):
        return f"{self.product.name} ({self.get_locale_display()})"


class JewelryProductImage(models.Model):
    """Изображение товара украшений."""

    product = models.ForeignKey(
        JewelryProduct,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Товар украшений")
    )
    image_url = models.URLField(
        _("URL изображения"),
        max_length=2000,
        blank=True,
        help_text=_("Ссылка на изображение (CDN или медиа-хостинг); файл не сохраняется в проекте.")
    )
    image_file = models.ImageField(
        _("Изображение (файл)"),
        upload_to=get_jewelry_gallery_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение товара украшений")
        verbose_name_plural = _("Изображения товаров украшений")
        ordering = ["sort_order", "created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
        ]

    def __str__(self):
        return f"Изображение {self.product.name}"


class JewelryVariant(models.Model):
    """Вариант украшения (цвет/материал + цены и остаток)."""

    product = models.ForeignKey(
        JewelryProduct,
        on_delete=models.CASCADE,
        related_name="variants",
        verbose_name=_("Товар украшений (родитель)")
    )
    name = models.CharField(_("Название варианта"), max_length=500, blank=True)
    name_en = models.CharField(_("Название (англ.)"), max_length=500, blank=True)
    slug = models.SlugField(_("Slug варианта"), max_length=600, unique=True, help_text=_("Автогенерация по названию/цвету/материалу, можно переопределить."))
    color = models.CharField(_("Цвет"), max_length=50, blank=True)
    material = models.CharField(_("Материал варианта"), max_length=100, blank=True)
    gender = models.CharField(
        _("Пол"),
        max_length=10,
        choices=Category.GENDER_CHOICES,
        blank=True,
        null=True,
        help_text=_("Для украшений: мужская, женская, унисекс, детская")
    )
    # size поле оставлено для совместимости с фронтом, но реальные размеры в таблице sizes
    size = models.CharField(
        _("Размер (устарело)"),
        max_length=50,
        blank=True,
        help_text=_("Используйте таблицу размеров ниже; поле оставлено для совместимости.")
    )
    sku = models.CharField(_("SKU"), max_length=100, blank=True)
    barcode = models.CharField(_("Штрихкод"), max_length=100, blank=True)
    gtin = models.CharField(_("GTIN"), max_length=100, blank=True)
    mpn = models.CharField(_("MPN"), max_length=100, blank=True)
    price = models.DecimalField(_("Цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    currency = models.CharField(_("Валюта"), max_length=5, choices=CURRENCY_CHOICES, default="RUB")
    old_price = models.DecimalField(_("Старая цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    is_available = models.BooleanField(_("В наличии"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Количество на складе"), null=True, blank=True)
    main_image = models.URLField(_("Главное изображение варианта"), blank=True, max_length=2000)
    main_image_file = models.ImageField(
        _("Главное изображение варианта (файл)"),
        upload_to=get_jewelry_variant_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    external_id = models.CharField(_("Внешний ID"), max_length=500, blank=True)
    external_url = models.URLField(_("Внешняя ссылка"), blank=True, max_length=2000)
    external_data = models.JSONField(_("Внешние данные"), default=dict, blank=True)
    is_active = models.BooleanField(_("Активен"), default=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Вариант украшения")
        verbose_name_plural = _("Варианты украшений")
        ordering = ["product", "sort_order", "-created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
            models.Index(fields=["slug"]),
            models.Index(fields=["is_active", "is_available"]),
        ]

    def __str__(self):
        base = self.name
        if not base:
            try:
                base = self.product.name
            except Exception:
                base = self.slug or f"Variant {self.pk}"
        attrs = f"{self.color or ''} {self.material or ''}".strip()
        return f"{base} ({attrs})" if attrs else base

    def save(self, *args, **kwargs):
        """Автогенерация slug, если не заполнен."""
        if not self.slug:
            base_name = self.name or self.product.name
            composed = f"{base_name}-{self.color or ''}-{self.material or ''}".strip()
            base_slug = (slugify(composed)[:580] or slugify(base_name)[:580]).strip('-')
            if not base_slug:
                base_slug = f"v-{uuid.uuid4().hex[:12]}"
            slug = base_slug
            i = 2
            while self.__class__.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                suffix = f"-{i}"
                slug = f"{base_slug[:580 - len(suffix)]}{suffix}"
                i += 1
            self.slug = slug
        super().save(*args, **kwargs)


class JewelryVariantSize(models.Model):
    """Размер внутри варианта украшения."""

    SIZE_UNIT_CHOICES = [
        ("mm", _("Миллиметры")),
        ("cm", _("Сантиметры")),
        ("standard", _("Стандарт")),
    ]

    SIZE_TYPE_CHOICES = [
        ("ring_size", _("Размер кольца")),
        ("bracelet_length", _("Длина браслета")),
        ("necklace_length", _("Длина цепи/ожерелья")),
        ("standard", _("Стандарт")),
    ]

    variant = models.ForeignKey(
        JewelryVariant,
        on_delete=models.CASCADE,
        related_name="sizes",
        verbose_name=_("Вариант украшения")
    )
    size_value = models.DecimalField(
        _("Значение размера"),
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
        help_text=_("Числовое значение (например 16.5).")
    )
    size_unit = models.CharField(
        _("Единица"),
        max_length=16,
        choices=SIZE_UNIT_CHOICES,
        default="standard"
    )
    size_type = models.CharField(
        _("Тип размера"),
        max_length=32,
        choices=SIZE_TYPE_CHOICES,
        default="standard"
    )
    size_display = models.CharField(
        _("Отображаемый размер"),
        max_length=50,
        blank=True,
        help_text=_("Например: '16 мм', 'US 7', '18 см', 'Стандарт'.")
    )
    is_available = models.BooleanField(_("Доступен"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Остаток"), null=True, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Размер варианта украшения")
        verbose_name_plural = _("Размеры варианта украшения")
        ordering = ["variant", "sort_order", "size_display"]
        indexes = [
            models.Index(fields=["variant", "sort_order"]),
            models.Index(fields=["variant", "size_display"]),
        ]

    def __str__(self):
        return f"{self.variant} — {self.size_display or self.size_value or ''}".strip()

    def save(self, *args, **kwargs):
        """Автогенерация человекочитаемого отображения размера."""
        if not self.size_display:
            parts = []
            if self.size_value is not None:
                parts.append(f"{self.size_value}")
            unit_map = {"mm": "мм", "cm": "см", "standard": ""}
            unit = unit_map.get(self.size_unit, "")
            if unit:
                parts.append(unit)
            self.size_display = " ".join([p for p in parts if p]).strip() or _("Стандарт")
        super().save(*args, **kwargs)


class JewelryVariantImage(models.Model):
    """Изображение варианта украшения."""

    variant = models.ForeignKey(
        JewelryVariant,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Вариант украшения")
    )
    image_url = models.URLField(
        _("URL изображения"),
        max_length=2000,
        blank=True,
        help_text=_("Ссылка на изображение (CDN или медиа-хостинг); файл не сохраняется в проекте.")
    )
    image_file = models.ImageField(
        _("Изображение (файл)"),
        upload_to=get_jewelry_variant_gallery_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение варианта украшения")
        verbose_name_plural = _("Изображения вариантов украшений")
        ordering = ["sort_order", "created_at"]
        indexes = [
            models.Index(fields=["variant", "sort_order"]),
        ]

    def __str__(self):
        return f"Изображение варианта {self.variant}"


class ElectronicsProduct(AbstractDomainProduct):
    """Товар электроники."""

    _domain_product_type = "electronics"

    # Связь с generic Product (shadow-копия)
    base_product = models.OneToOneField(
        Product,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="electronics_item",
        verbose_name=_("Базовый товар (shadow)"),
    )

    # Специфичные для электроники поля
    model = models.CharField(_("Модель"), max_length=100, blank=True)
    specifications = models.JSONField(_("Характеристики"), default=dict, blank=True)
    warranty = models.CharField(_("Гарантия"), max_length=100, blank=True)
    power_consumption = models.CharField(_("Потребление энергии"), max_length=50, blank=True)

    class Meta:
        verbose_name = _("Товар электроники")
        verbose_name_plural = _("Товары электроники")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()


class ElectronicsProductTranslation(SeoTranslationMixin, models.Model):
    """Переводы для товаров электроники."""
    
    LOCALE_CHOICES = [
        ('ru', _('Русский')),
        ('en', _('Английский')),
    ]
    
    product = models.ForeignKey(
        ElectronicsProduct,
        on_delete=models.CASCADE,
        related_name='translations',
        verbose_name=_("Товар электроники")
    )
    locale = models.CharField(
        _("Язык"),
        max_length=10,
        choices=LOCALE_CHOICES,
        default='ru',
        db_index=True
    )
    name = models.CharField(
        _("Название"),
        max_length=500,
        blank=True,
        help_text=_("Переведенное название товара электроники")
    )
    description = models.TextField(
        _("Описание"),
        blank=True,
        help_text=_("Переведенное описание товара электроники")
    )
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)
    
    class Meta:
        verbose_name = _("Перевод товара электроники")
        verbose_name_plural = _("Переводы товаров электроники")
        unique_together = [['product', 'locale']]
        ordering = ['product', 'locale']
        indexes = [
            models.Index(fields=['product', 'locale']),
        ]
    
    def __str__(self):
        return f"{self.product.name} ({self.get_locale_display()})"


class Service(models.Model):
    """Услуга (не товар, а услуга)."""
    
    # Основная информация
    name = models.CharField(_("Название услуги"), max_length=500)
    slug = models.SlugField(_("Slug"), max_length=500, unique=True)
    description = models.TextField(_("Описание"), blank=True)
    
    # Категоризация
    category = models.ForeignKey(
        Category, 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True,
        related_name="services",
        verbose_name=_("Категория")
    )
    
    # Цена и валюта
    price = models.DecimalField(
        _("Цена"), 
        max_digits=10, 
        decimal_places=2, 
        null=True, 
        blank=True,
        validators=[MinValueValidator(0)],
        help_text=_("Стоимость услуги")
    )
    currency = models.CharField(
        _("Валюта"),
        max_length=5,
        choices=CURRENCY_CHOICES,
        default="RUB",
    )
    
    # Изображения
    main_image = models.URLField(
        _("Главное изображение"),
        blank=True,
        help_text=_("URL основного изображения (ссылка на CDN или внутреннее хранилище). Если главным медиа выбрано видео, укажите изображение для превью.")
    )
    main_image_file = models.ImageField(
        _("Главное изображение (файл)"),
        upload_to=get_service_upload_path,
        max_length=500,
        null=True,
        blank=True,
        help_text=_("Загрузите основное изображение для услуги. Можно использовать и GIF. Если главным медиа выбрано видео, это изображение будет использоваться как превью.")
    )
    video_url = models.URLField(
        _("URL видео"),
        blank=True,
        help_text=_("Ссылка на основное видео.")
    )
    main_video_file = models.FileField(
        _("Главное видео (файл)"),
        upload_to=get_service_upload_path,
        max_length=500,
        null=True,
        blank=True,
        validators=[
            FileExtensionValidator(allowed_extensions=SERVICE_VIDEO_ALLOWED_EXTENSIONS),
            validate_service_video_file_size,
        ],
        help_text=_("Загрузите основное видео для услуги. Поддерживаются MP4, MOV, WEBM, M4V, AVI, MKV до 100 МБ. Для корректного превью в карточке также заполните поле главного изображения.")
    )
    gif_file = models.FileField(
        _("GIF (файл)"),
        upload_to=get_service_upload_path,
        null=True,
        blank=True,
        validators=[FileExtensionValidator(allowed_extensions=['gif'])],
        help_text=_("Загрузите GIF для услуги.")
    )
    
    # Внешние данные
    external_id = models.CharField(_("Внешний ID"), max_length=500, blank=True)
    external_url = models.URLField(_("Внешняя ссылка"), blank=True, max_length=2000)
    external_data = models.JSONField(_("Внешние данные"), default=dict, blank=True)
    
    # Статус
    is_active = models.BooleanField(_("Активна"), default=True)
    is_featured = models.BooleanField(_("Рекомендуемая"), default=False)
    
    # Временные метки
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    # SEO-поля
    meta_title = models.CharField(
        _("SEO заголовок"), max_length=255, blank=True, default="",
        help_text=_("Заголовок для поисковых систем (до 255 символов). Если пусто — используется название услуги.")
    )
    meta_description = models.TextField(
        _("SEO описание"), max_length=500, blank=True, default="",
        help_text=_("Описание страницы услуги для поисковых систем (до 500 символов).")
    )
    meta_keywords = models.CharField(
        _("Ключевые слова"), max_length=500, blank=True, default="",
        help_text=_("Ключевые слова через запятую.")
    )
    og_title = models.CharField(
        _("OG заголовок"), max_length=255, blank=True, default="",
        help_text=_("Заголовок для социальных сетей (Open Graph).")
    )
    og_description = models.TextField(
        _("OG описание"), max_length=500, blank=True, default="",
        help_text=_("Описание для социальных сетей (Open Graph).")
    )
    og_image_url = models.URLField(
        _("OG изображение (URL)"), max_length=500, blank=True, default="",
        help_text=_("URL изображения для превью в социальных сетях.")
    )

    class Meta:
        verbose_name = _("Услуга")
        verbose_name_plural = _("Услуги")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active"]),
            models.Index(fields=["category"]),
            models.Index(fields=["price"]),
        ]
    
    def __str__(self):
        return self.name

    def get_translated_description(self, locale: str = 'ru') -> str:
        """Получает переведенное описание услуги."""
        translation = self.translations.filter(locale=locale).first()
        if translation and translation.description:
            return translation.description
        return self.description or ''

    def get_all_prices(self):
        """Получает цены во всех валютах из ServicePrice."""
        prices = {}
        try:
            if hasattr(self, 'price_info'):
                info = self.price_info
                base_currency = (info.base_currency or 'TRY').upper()
                prices[base_currency] = {
                    'original_price': info.base_price,
                    'converted_price': info.base_price,
                    'price_with_margin': info.base_price,
                    'is_base_price': True
                }
                
                currency_fields = [
                    ('RUB', info.rub_price, info.rub_price_with_margin),
                    ('USD', info.usd_price, info.usd_price_with_margin),
                    ('KZT', info.kzt_price, info.kzt_price_with_margin),
                    ('EUR', info.eur_price, info.eur_price_with_margin),
                    ('TRY', info.try_price, info.try_price_with_margin),
                    ('USDT', info.usdt_price, info.usdt_price_with_margin),
                ]
                
                for code, price, price_margin in currency_fields:
                    if price_margin:
                        prices[code] = {
                            'original_price': price,
                            'converted_price': price,
                            'price_with_margin': price_margin,
                            'is_base_price': False
                        }

                # Наценка USDT входит в курс и может быть изменена отдельно от
                # цены услуги. Эти направления считаем по текущей настройке,
                # пока фоновая задача обновляет сохранённые snapshots.
                from .utils.currency_converter import currency_converter

                dynamic_targets = (
                    ['RUB', 'USD', 'KZT', 'EUR', 'TRY', 'USDT']
                    if base_currency == 'USDT'
                    else ['USDT']
                )
                dynamic_prices = currency_converter.convert_to_multiple_currencies(
                    info.base_price,
                    base_currency,
                    dynamic_targets,
                    apply_margin=True,
                )
                for code in dynamic_targets:
                    result = dynamic_prices.get(code)
                    if not result:
                        continue
                    prices[code] = {
                        'original_price': result['original_price'],
                        'converted_price': result['converted_price'],
                        'price_with_margin': result['price_with_margin'],
                        'is_base_price': code == base_currency,
                    }
        except Exception:
            pass
        return prices

    def get_price(self, target_currency):
        """Получает цену в целевой валюте."""
        target_currency = (target_currency or 'RUB').upper()
        
        # 1. Сначала из ServicePrice
        prices = self.get_all_prices()
        if target_currency in prices:
            return prices[target_currency].get('price_with_margin')
            
        # 2. Конвертация на лету
        if self.price is not None:
            from .utils.currency_converter import currency_converter
            try:
                # Из модели Service берем price и currency (базовые)
                from_currency = (self.currency or 'RUB').upper()
                _, _, price_with_margin = currency_converter.convert_price(
                    self.price, from_currency, target_currency, apply_margin=True
                )
                return price_with_margin
            except Exception:
                pass
        return self.price


class GlobalAttributeKey(models.Model):
    """Модель для хранения универсальных ключей атрибутов (например, 'area_sqm', 'material').
    Позволяет администратору создавать новые типы атрибутов через админку для любых товаров и услуг.
    """
    slug = models.SlugField(
        _("Slug"),
        max_length=100,
        unique=True,
        help_text=_("Уникальный идентификатор (например, 'ceiling_height').")
    )
    categories = models.ManyToManyField(
        Category,
        related_name="global_attribute_keys",
        verbose_name=_("Категории"),
        blank=True,
        help_text=_("Категории товаров или услуг, для которых доступен этот атрибут.")
    )
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)

    class Meta:
        verbose_name = _("Тип динамического атрибута")
        verbose_name_plural = _("🛠️ Типы динамических атрибутов")
        ordering = ["sort_order", "slug"]

    def __str__(self):
        return self.name

    @property
    def name(self):
        from django.utils import translation
        lang = translation.get_language()
        if not lang:
            return self.slug

        prefetched = getattr(self, "_prefetched_objects_cache", {}).get("translations")
        if prefetched is not None:
            # Страница бренда prefetch-ит переводы ключей: .filter() бил бы в БД
            # на каждый атрибут каждого товара. Порядок поиска — как ниже.
            by_locale = {t.locale: t for t in prefetched}
            trans = by_locale.get(lang) or by_locale.get(lang.split('-')[0]) or by_locale.get('en')
            if not trans and prefetched:
                trans = min(prefetched, key=lambda t: t.pk)
            return trans.name if trans else self.slug

        trans = self.translations.filter(locale=lang).first()
        
        if not trans and '-' in lang:
            base_lang = lang.split('-')[0]
            trans = self.translations.filter(locale=base_lang).first()
            
        if not trans:
            trans = self.translations.filter(locale='en').first() or self.translations.first()
            
        return trans.name if trans else self.slug


class GlobalAttributeKeyTranslation(models.Model):
    """Перевод для GlobalAttributeKey"""
    LANGUAGE_CHOICES = [
        ('ru', _('Русский')),
        ('en', _('Английский')),
        ('tr', _('Турецкий')),
    ]
    key_obj = models.ForeignKey(
        GlobalAttributeKey,
        on_delete=models.CASCADE,
        related_name="translations",
        verbose_name=_("Тип атрибута")
    )
    locale = models.CharField(
        _("Язык"),
        max_length=10,
        db_index=True,
        choices=LANGUAGE_CHOICES,
        default='ru'
    )
    name = models.CharField(_("Название"), max_length=200)

    class Meta:
        verbose_name = _("Перевод типа атрибута")
        verbose_name_plural = _("Переводы типов атрибутов")
        unique_together = [["key_obj", "locale"]]

    def __str__(self):
        return f"{self.get_locale_display()}: {self.name}"


class ProductAttributeValue(models.Model):
    """Динамические атрибуты для товаров (универсальные через GFK)."""
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey('content_type', 'object_id')

    attribute_key = models.ForeignKey(
        GlobalAttributeKey,
        on_delete=models.CASCADE,
        related_name="product_values",
        verbose_name=_("Тип атрибута")
    )
    value = models.CharField(_("Значение (по умолчанию)"), max_length=500)
    value_ru = models.CharField(_("Значение (RU)"), max_length=500, blank=True, null=True)
    value_en = models.CharField(_("Значение (EN)"), max_length=500, blank=True, null=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)

    def __str__(self):
        val = self.value_ru or self.value_en or self.value
        return f"{self.attribute_key.name}: {val}"

    class Meta:
        verbose_name = _("🛠️ Динамический атрибут товара")
        verbose_name_plural = _("🛠️ Динамические атрибуты товаров")
        ordering = ["sort_order", "attribute_key"]
        constraints = [
            models.UniqueConstraint(
                fields=["content_type", "object_id", "attribute_key"],
                name="catalog_pav_object_key_uniq",
            ),
        ]

    def save(self, *args, **kwargs):
        # Если RU-значение совпадает со справочным (без учёта регистра) — приводим
        # к канонической форме и подтягиваем EN. Так значения из админки не плодят
        # регистровые дубли в фасетах, а EN не нужно вводить руками.
        from apps.catalog.attribute_specs import normalize_canonical_ru, english_for_canonical_ru
        canonical = normalize_canonical_ru(self.value_ru)
        if canonical:
            self.value_ru = canonical
            en = english_for_canonical_ru(canonical)
            if en:
                self.value_en = en
            if not self.value:
                self.value = canonical
        super().save(*args, **kwargs)

    def __str__(self):
        name = getattr(self.attribute_key, 'name', str(self.attribute_key))
        return f"{name}: {self.value}"


class ServiceAttribute(models.Model):
    """Динамические атрибуты конкретно для услуг."""

    service = models.ForeignKey(
        Service,
        on_delete=models.CASCADE,
        related_name="service_attributes",
        verbose_name=_("Услуга")
    )
    attribute_key = models.ForeignKey(
        GlobalAttributeKey,
        on_delete=models.CASCADE,
        related_name="service_values",
        verbose_name=_("Тип атрибута"),
        null=True,
        blank=False
    )
    value = models.CharField(
        _("Значение"),
        max_length=500,
        help_text=_("Например: '50 м²', '3-5 дней', 'онлайн/очно'")
    )
    value_ru = models.CharField(_("Значение (RU)"), max_length=500, blank=True, null=True)
    value_en = models.CharField(_("Значение (EN)"), max_length=500, blank=True, null=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)

    class Meta:
        verbose_name = _("Атрибут услуги")
        verbose_name_plural = _("Атрибуты услуг")
        ordering = ["sort_order", "attribute_key"]
        indexes = [
            models.Index(fields=["service", "sort_order"]),
        ]

    def __str__(self):
        key_name = self.attribute_key.name if self.attribute_key else "Unknown"
        val = self.value_ru or self.value_en or self.value
        return f"{self.service.name} — {key_name}: {val}"


class ServiceImage(models.Model):
    """Медиа в галерее услуги."""

    service = models.ForeignKey(
        Service,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Услуга")
    )
    image_file = models.ImageField(
        _("Изображение (файл)"),
        upload_to=get_service_image_upload_path,
        max_length=500,
        null=True,
        blank=True,
        help_text=_("Изображение или GIF для галереи услуги.")
    )
    image_url = models.URLField(
        _("URL изображения"),
        blank=True,
        help_text=_("Внешняя ссылка на изображение или GIF (если есть)")
    )
    video_url = models.URLField(
        _("URL видео"),
        max_length=2000,
        blank=True,
        help_text=_("Внешняя ссылка на видео для галереи услуги.")
    )
    video_file = models.FileField(
        _("Видео (файл)"),
        upload_to=get_service_image_upload_path,
        max_length=500,
        null=True,
        blank=True,
        validators=[
            FileExtensionValidator(allowed_extensions=SERVICE_VIDEO_ALLOWED_EXTENSIONS),
            validate_service_video_file_size,
        ],
        help_text=_("Загрузите видео для галереи услуги. Поддерживаются MP4, MOV, WEBM, M4V, AVI, MKV до 100 МБ.")
    )
    alt_text = models.CharField(_("Alt текст"), max_length=255, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Медиа услуги")
        verbose_name_plural = _("Медиа услуг")
        ordering = ["sort_order", "created_at"]

    def __str__(self):
        return f"Media for {self.service.name}"


class ServicePortfolioItem(models.Model):
    """Портфолио/кейсы работ для категорий и услуг."""

    category = models.ForeignKey(
        Category,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="service_portfolio_items",
        verbose_name=_("Категория услуг"),
        help_text=_("Если не указана, подтягивается из связанной услуги при сохранении."),
    )
    service = models.ForeignKey(
        Service,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="portfolio_items",
        verbose_name=_("Связанная услуга"),
    )
    title = models.CharField(_("Заголовок кейса"), max_length=255)
    title_en = models.CharField(_("Заголовок кейса (EN)"), max_length=255, blank=True)
    description = models.TextField(_("Описание кейса"), blank=True)
    description_en = models.TextField(_("Описание кейса (EN)"), blank=True)
    result_summary = models.CharField(
        _("Краткий результат"),
        max_length=255,
        blank=True,
        help_text=_("Короткий итог работы, например: Ремонт ванной за 12 дней."),
    )
    result_summary_en = models.CharField(
        _("Краткий результат (EN)"),
        max_length=255,
        blank=True,
        help_text=_("Короткий итог работы на английском языке."),
    )
    city = models.CharField(_("Город"), max_length=120, blank=True)
    city_en = models.CharField(_("Город (EN)"), max_length=120, blank=True)

    alt_text = models.CharField(_("Alt текст"), max_length=255, blank=True)
    alt_text_en = models.CharField(_("Alt текст (EN)"), max_length=255, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_active = models.BooleanField(_("Активно"), default=True)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Кейс / работа услуги")
        verbose_name_plural = _("Кейсы / работы услуг")
        ordering = ["sort_order", "-created_at", "-id"]
        indexes = [
            models.Index(fields=["category", "is_active"]),
            models.Index(fields=["service", "is_active"]),
        ]

    def save(self, *args, **kwargs):
        # Кейс часто заводят под услугой (инлайн в админке услуги), где задаётся
        # только service. Категория нужна works-странице — подтягиваем её из услуги.
        if not self.category_id and self.service_id:
            service_category_id = getattr(self.service, "category_id", None)
            if service_category_id:
                self.category_id = service_category_id
        super().save(*args, **kwargs)

    def __str__(self):
        return self.title or f"Portfolio for {self.category.name if self.category_id else self.service}"


class ServicePortfolioMedia(models.Model):
    """Медиафайлы для кейса (галерея картинок, видео, гифок)."""
    
    MEDIA_TYPE_CHOICES = (
        ('image', _('Изображение/GIF')),
        ('video', _('Видео')),
    )
    
    BADGE_CHOICES = (
        ('none', _('Без плашки')),
        ('before', _('До')),
        ('after', _('После')),
    )

    portfolio_item = models.ForeignKey(
        ServicePortfolioItem,
        on_delete=models.CASCADE,
        related_name="media_items",
        verbose_name=_("Кейс")
    )
    media_type = models.CharField(_("Тип медиа"), max_length=10, choices=MEDIA_TYPE_CHOICES, default='image')
    badge = models.CharField(_("Плашка"), max_length=10, choices=BADGE_CHOICES, default='none')
    
    media_file = models.FileField(
        _("Файл"),
        upload_to=get_service_portfolio_media_upload_path,
        max_length=500,
        null=True,
        blank=True,
        help_text=_("Изображение, GIF или видео.")
    )
    media_url = models.URLField(
        _("Внешний URL"),
        blank=True,
        max_length=2000,
        help_text=_("Ссылка на видео (YouTube) или картинку, если файл не загружается напрямую.")
    )
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)

    class Meta:
        verbose_name = _("Медиафайл кейса")
        verbose_name_plural = _("Медиафайлы кейса")
        ordering = ["sort_order", "id"]

    def __str__(self):
        return f"{self.get_media_type_display()} - {self.get_badge_display()}"



class ServiceTranslation(models.Model):
    """Переводы для услуг."""
    
    LOCALE_CHOICES = [
        ('ru', _('Русский')),
        ('en', _('Английский')),
    ]
    
    service = models.ForeignKey(
        Service,
        on_delete=models.CASCADE,
        related_name='translations',
        verbose_name=_("Услуга")
    )
    locale = models.CharField(
        _("Язык"),
        max_length=10,
        choices=LOCALE_CHOICES,
        default='ru',
        db_index=True
    )
    name = models.CharField(
        _("Название услуги"),
        max_length=500,
        blank=True,
        help_text=_("Переведенное название услуги")
    )
    description = models.TextField(
        _("Описание"),
        blank=True,
        help_text=_("Переведенное описание услуги")
    )
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)
    
    class Meta:
        verbose_name = _("Перевод услуги")
        verbose_name_plural = _("Переводы услуг")
        unique_together = [['service', 'locale']]
        ordering = ['service', 'locale']
        indexes = [
            models.Index(fields=['service', 'locale']),
        ]
    
    def __str__(self):
        return f"{self.service.name} ({self.get_locale_display()})"


class ElectronicsProductImage(models.Model):
    """Изображение товара электроники."""

    product = models.ForeignKey(
        ElectronicsProduct,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Товар электроники")
    )
    image_url = models.URLField(
        _("URL изображения"),
        max_length=2000,
        help_text=_("Ссылка на изображение (CDN или медиа-хостинг); файл не сохраняется в проекте.")
    )
    image_file = models.ImageField(
        _("Изображение (файл)"),
        upload_to=get_domain_gallery_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение товара электроники")
        verbose_name_plural = _("Изображения товаров электроники")
        ordering = ["sort_order", "created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
        ]

    def __str__(self):
        return f"Изображение {self.product.name}"


class FurnitureProduct(AbstractDomainProduct):
    """Товар мебели."""

    _domain_product_type = "furniture"

    # Связь с generic Product (shadow-копия)
    base_product = models.OneToOneField(
        Product,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="furniture_item",
        verbose_name=_("Базовый товар"),
    )

    # Специфичные для мебели поля
    material = models.TextField(_("Материал"), blank=True)
    furniture_type = models.CharField(
        _("Тип мебели"),
        max_length=255,
        blank=True,
    )
    dimensions = models.CharField(_("Размеры"), max_length=500, blank=True, help_text=_("Например: 200x100x80 см"))

    class Meta:
        verbose_name = _("Товар мебели")
        verbose_name_plural = _("Товары мебели")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()

    def get_translated_description(self, locale: str = 'ru') -> str:
        """Получает переведенное описание товара мебели."""
        translation = self.translations.filter(locale=locale).first()
        if translation and translation.description:
            return translation.description
        return self.description or ''


class FurnitureProductTranslation(SeoTranslationMixin, models.Model):
    """Переводы для товаров мебели."""
    
    LOCALE_CHOICES = [
        ('ru', _('Русский')),
        ('en', _('Английский')),
    ]
    
    product = models.ForeignKey(
        FurnitureProduct,
        on_delete=models.CASCADE,
        related_name='translations',
        verbose_name=_("Товар мебели")
    )
    locale = models.CharField(
        _("Язык"),
        max_length=10,
        choices=LOCALE_CHOICES,
        default='ru',
        db_index=True
    )
    name = models.CharField(
        _("Название"),
        max_length=500,
        blank=True,
        help_text=_("Переведенное название товара мебели")
    )
    description = models.TextField(
        _("Описание"),
        blank=True,
        help_text=_("Переведенное описание товара мебели")
    )
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)
    
    class Meta:
        verbose_name = _("Перевод товара мебели")
        verbose_name_plural = _("Переводы товаров мебели")
        unique_together = [['product', 'locale']]
        ordering = ['product', 'locale']
        indexes = [
            models.Index(fields=['product', 'locale']),
        ]
    
    def __str__(self):
        return f"{self.product.name} ({self.get_locale_display()})"


class FurnitureProductImage(models.Model):
    """Изображение товара мебели."""

    product = models.ForeignKey(
        FurnitureProduct,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Товар мебели")
    )
    image_url = models.URLField(
        _("URL изображения"),
        max_length=2000,
        help_text=_("Ссылка на изображение (CDN или медиа-хостинг); файл не сохраняется в проекте.")
    )
    image_file = models.ImageField(
        _("Изображение (файл)"),
        upload_to=get_domain_gallery_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение товара мебели")
        verbose_name_plural = _("Изображения товаров мебели")
        ordering = ["sort_order", "created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
        ]

    def __str__(self):
        return f"Изображение {self.product.name}"


class FurnitureVariant(models.Model):
    """Вариант мебели (цвет, цены, остаток, галерея)."""
    
    product = models.ForeignKey(
        FurnitureProduct,
        on_delete=models.CASCADE,
        related_name="variants",
        verbose_name=_("Товар мебели (родитель)")
    )
    name = models.CharField(_("Название варианта"), max_length=500, blank=True)
    name_en = models.CharField(_("Название (англ.)"), max_length=500, blank=True)
    slug = models.SlugField(_("Slug варианта"), max_length=600, unique=True, help_text=_("Автогенерация по названию/цвету, можно переопределить."))
    color = models.CharField(_("Цвет"), max_length=50, blank=True)
    sku = models.CharField(_("SKU"), max_length=100, blank=True)
    barcode = models.CharField(_("Штрихкод"), max_length=100, blank=True)
    gtin = models.CharField(_("GTIN"), max_length=100, blank=True)
    mpn = models.CharField(_("MPN"), max_length=100, blank=True)
    price = models.DecimalField(_("Цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    currency = models.CharField(_("Валюта"), max_length=5, choices=CURRENCY_CHOICES, default="RUB")
    old_price = models.DecimalField(_("Старая цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    is_available = models.BooleanField(_("В наличии"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Количество на складе"), null=True, blank=True)
    main_image = models.URLField(_("Главное изображение варианта"), blank=True, max_length=2000)
    main_image_file = models.ImageField(
        _("Главное изображение варианта (файл)"),
        upload_to=get_domain_variant_main_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    external_id = models.CharField(_("Внешний ID"), max_length=500, blank=True)
    external_url = models.URLField(_("Внешняя ссылка"), blank=True, max_length=2000)
    external_data = models.JSONField(_("Внешние данные"), default=dict, blank=True)
    is_active = models.BooleanField(_("Активен"), default=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Вариант мебели")
        verbose_name_plural = _("Варианты мебели")
        ordering = ["product", "sort_order", "-created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
            models.Index(fields=["slug"]),
            models.Index(fields=["is_active", "is_available"]),
        ]

    def __str__(self):
        base = self.name or self.product.name
        attrs = f"{self.color or ''}".strip()
        return f"{base} ({attrs})" if attrs else base

    def save(self, *args, **kwargs):
        """Автогенерация slug, если не заполнен."""
        if not self.slug:
            base_name = self.name or self.product.name
            composed = f"{base_name}-{self.color or ''}".strip()
            base_slug = (slugify(composed)[:580] or slugify(base_name)[:580]).strip('-')
            if not base_slug:
                base_slug = f"v-{uuid.uuid4().hex[:12]}"
            slug = base_slug
            i = 2
            while self.__class__.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                suffix = f"-{i}"
                slug = f"{base_slug[:580 - len(suffix)]}{suffix}"
                i += 1
            self.slug = slug
        super().save(*args, **kwargs)


class FurnitureVariantImage(models.Model):
    """Изображение варианта мебели."""
    
    variant = models.ForeignKey(
        FurnitureVariant,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Вариант мебели")
    )
    image_url = models.URLField(_("URL изображения"), help_text=_("Ссылка на изображение (CDN или медиа-хостинг); файл не сохраняется в проекте."), max_length=2000)
    image_file = models.ImageField(
        _("Изображение (файл)"),
        upload_to=get_domain_variant_gallery_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение варианта мебели")
        verbose_name_plural = _("Изображения вариантов мебели")
        ordering = ["sort_order", "created_at"]
        indexes = [
            models.Index(fields=["variant", "sort_order"]),
        ]

    def __str__(self):
        return f"Изображение варианта {self.variant}"


# ============================================================================
# КНИГИ (BookProduct)
# ============================================================================

class BookProduct(AbstractDomainProduct):
    """Товар — Книга."""

    _domain_product_type = "books"

    # Связь с generic Product (shadow-копия)
    base_product = models.OneToOneField(
        Product,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="book_item",
        verbose_name=_("Базовый товар (shadow)"),
    )

    # Книжные поля
    isbn = models.CharField(_("ISBN"), max_length=20, null=True, blank=True)
    publisher = models.CharField(_("Издательство"), max_length=200, null=True, blank=True)
    publication_date = models.DateField(_("Дата публикации"), null=True, blank=True)
    pages = models.PositiveIntegerField(_("Количество страниц"), null=True, blank=True)
    language = models.CharField(_("Язык"), max_length=50, null=True, blank=True)
    cover_type = models.CharField(_("Тип обложки"), max_length=50, null=True, blank=True)
    rating = models.DecimalField(
        _("Рейтинг"), max_digits=3, decimal_places=2,
        null=True, blank=True, validators=[MinValueValidator(0)],
    )
    reviews_count = models.PositiveIntegerField(_("Количество отзывов"), default=0)
    is_bestseller = models.BooleanField(_("Бестселлер"), default=False)

    class Meta:
        verbose_name = _("Товар — Книга")
        verbose_name_plural = _("Товары — Книги")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
            models.Index(fields=["isbn"]),
            models.Index(fields=["publisher"]),
            models.Index(fields=["rating"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()


class BookProductTranslation(SeoTranslationMixin, models.Model):
    """Переводы товара-книги."""

    LOCALE_CHOICES = [("ru", _("Русский")), ("en", _("Английский"))]

    product = models.ForeignKey(
        BookProduct,
        on_delete=models.CASCADE,
        related_name="translations",
        verbose_name=_("Книга"),
    )
    locale = models.CharField(_("Язык"), max_length=10, choices=LOCALE_CHOICES)
    name = models.CharField(_("Название"), max_length=500, blank=True)
    description = models.TextField(_("Описание"), blank=True)

    class Meta:
        verbose_name = _("Перевод книги")
        verbose_name_plural = _("Переводы книг")
        unique_together = [["product", "locale"]]
        ordering = ["product", "locale"]

    def __str__(self):
        return f"{self.product.name} ({self.get_locale_display()})"


class BookProductImage(models.Model):
    """Изображение товара-книги."""

    product = models.ForeignKey(
        BookProduct,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Книга"),
    )
    image_url = models.URLField(
        _("URL изображения"), max_length=2000, blank=True,
    )
    image_file = models.ImageField(
        _("Изображение (файл)"),
        upload_to=get_domain_gallery_upload_path,
        max_length=2000,
        blank=True,
        null=True,
    )
    video_url = models.URLField(
        _("URL видео"),
        max_length=2000,
        blank=True,
        help_text=_("Видео в галерее (парсер кладёт ссылку на R2; без дублирования в main/)."),
    )
    video_file = models.FileField(
        _("Видео (файл)"),
        upload_to=get_book_product_gallery_upload_path,
        max_length=2000,
        blank=True,
        null=True,
        validators=[
            FileExtensionValidator(allowed_extensions=["mp4", "mov", "webm", "avi", "mkv"]),
        ],
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение книги")
        verbose_name_plural = _("Изображения книг")
        ordering = ["sort_order", "created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
        ]

    def __str__(self):
        return f"Изображение {self.product.name}"


# ============================================================================
# ПАРФЮМЕРИЯ (PerfumeryProduct)
# ============================================================================

FRAGRANCE_TYPE_CHOICES = [
    ("edp", _("Eau de Parfum")),
    ("edt", _("Eau de Toilette")),
    ("edc", _("Eau de Cologne")),
    ("parfum", _("Parfum")),
    ("body_mist", _("Body Mist")),
]

FRAGRANCE_FAMILY_CHOICES = [
    ("floral", _("Цветочные")),
    ("woody", _("Древесные")),
    ("oriental", _("Восточные")),
    ("fresh", _("Свежие")),
    ("citrus", _("Цитрусовые")),
    ("aquatic", _("Водные")),
    ("gourmand", _("Гурманские")),
    ("aromatic", _("Ароматические")),
]

PERFUMERY_GENDER_CHOICES = [
    ("men", _("Мужской")),
    ("women", _("Женский")),
    ("unisex", _("Унисекс")),
]


class PerfumeryProduct(AbstractDomainProduct):
    """Товар — Парфюмерия."""

    _domain_product_type = "perfumery"

    # Связь с generic Product (shadow-копия)
    base_product = models.OneToOneField(
        Product,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="perfumery_item",
        verbose_name=_("Базовый товар (shadow)"),
    )

    # Парфюмерные поля
    volume = models.CharField(
        _("Объём"), max_length=50, blank=True,
        help_text=_("Например: '50ml', '100ml'"),
    )
    fragrance_type = models.CharField(
        _("Тип аромата"), max_length=20,
        choices=FRAGRANCE_TYPE_CHOICES, blank=True,
    )
    fragrance_family = models.CharField(
        _("Семейство аромата"), max_length=20,
        choices=FRAGRANCE_FAMILY_CHOICES, blank=True,
    )
    # gender наследуется из AbstractDomainProduct (men, women, unisex, kids)
    top_notes = models.CharField(
        _("Верхние ноты"), max_length=500, blank=True,
    )
    heart_notes = models.CharField(
        _("Средние ноты"), max_length=500, blank=True,
    )
    base_notes = models.CharField(
        _("Базовые ноты"), max_length=500, blank=True,
    )

    class Meta:
        verbose_name = _("Товар — Парфюмерия")
        verbose_name_plural = _("Товары — Парфюмерия")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
            models.Index(fields=["fragrance_type"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()


class PerfumeryProductTranslation(SeoTranslationMixin, models.Model):
    """Переводы товара парфюмерии."""

    LOCALE_CHOICES = [("ru", _("Русский")), ("en", _("Английский"))]

    product = models.ForeignKey(
        PerfumeryProduct,
        on_delete=models.CASCADE,
        related_name="translations",
        verbose_name=_("Парфюмерия"),
    )
    locale = models.CharField(_("Язык"), max_length=10, choices=LOCALE_CHOICES)
    name = models.CharField(_("Название"), max_length=500, blank=True)
    description = models.TextField(_("Описание"), blank=True)

    class Meta:
        verbose_name = _("Перевод парфюмерии")
        verbose_name_plural = _("Переводы парфюмерии")
        unique_together = [["product", "locale"]]
        ordering = ["product", "locale"]

    def __str__(self):
        return f"{self.product.name} ({self.get_locale_display()})"


class PerfumeryProductImage(models.Model):
    """Изображение товара парфюмерии."""

    product = models.ForeignKey(
        PerfumeryProduct,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Парфюмерия"),
    )
    image_url = models.URLField(
        _("URL изображения"), max_length=2000, blank=True,
    )
    image_file = models.ImageField(
        _("Изображение (файл)"),
        upload_to=get_domain_gallery_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение парфюмерии")
        verbose_name_plural = _("Изображения парфюмерии")
        ordering = ["sort_order", "created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
        ]

    def __str__(self):
        return f"Изображение {self.product.name}"


class PerfumeryVariant(models.Model):
    """Вариант парфюмерии (объём, цены, остаток, галерея)."""

    product = models.ForeignKey(
        PerfumeryProduct,
        on_delete=models.CASCADE,
        related_name="variants",
        verbose_name=_("Товар парфюмерии (родитель)"),
    )
    name = models.CharField(_("Название варианта"), max_length=500, blank=True)
    name_en = models.CharField(_("Название (англ.)"), max_length=500, blank=True)
    slug = models.SlugField(
        _("Slug варианта"), max_length=600, unique=True,
        help_text=_("Автогенерация, можно переопределить."),
    )
    volume = models.CharField(
        _("Объём"), max_length=50, blank=True,
        help_text=_("Например: '30ml', '50ml', '100ml'"),
    )
    sku = models.CharField(_("SKU"), max_length=100, blank=True)
    barcode = models.CharField(_("Штрихкод"), max_length=100, blank=True)
    price = models.DecimalField(
        _("Цена"), max_digits=10, decimal_places=2,
        null=True, blank=True, validators=[MinValueValidator(0)],
    )
    currency = models.CharField(
        _("Валюта"), max_length=5, choices=CURRENCY_CHOICES, default="RUB",
    )
    old_price = models.DecimalField(
        _("Старая цена"), max_digits=10, decimal_places=2,
        null=True, blank=True, validators=[MinValueValidator(0)],
    )
    is_available = models.BooleanField(_("В наличии"), default=True)
    stock_quantity = models.PositiveIntegerField(
        _("Количество на складе"), null=True, blank=True,
    )
    main_image = models.URLField(_("Главное изображение варианта"), blank=True, max_length=2000)
    main_image_file = models.ImageField(
        _("Главное изображение варианта (файл)"),
        upload_to=get_domain_variant_main_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    external_id = models.CharField(_("Внешний ID"), max_length=500, blank=True)
    external_url = models.URLField(_("Внешняя ссылка"), blank=True, max_length=2000)
    external_data = models.JSONField(_("Внешние данные"), default=dict, blank=True)
    is_active = models.BooleanField(_("Активен"), default=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Вариант парфюмерии")
        verbose_name_plural = _("Варианты парфюмерии")
        ordering = ["product", "sort_order", "-created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
            models.Index(fields=["slug"]),
            models.Index(fields=["is_active", "is_available"]),
        ]

    def __str__(self):
        base = self.name or self.product.name
        attrs = self.volume or ""
        return f"{base} ({attrs})" if attrs else base

    def save(self, *args, **kwargs):
        """Автогенерация slug, если не заполнен."""
        if not self.slug:
            base_name = self.name or self.product.name
            composed = f"{base_name}-{self.volume or ''}".strip()
            base_slug = (slugify(composed)[:580] or slugify(base_name)[:580]).strip("-")
            if not base_slug:
                base_slug = f"v-{uuid.uuid4().hex[:12]}"
            slug = base_slug
            i = 2
            while self.__class__.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                suffix = f"-{i}"
                slug = f"{base_slug[:580 - len(suffix)]}{suffix}"
                i += 1
            self.slug = slug
        super().save(*args, **kwargs)


class PerfumeryVariantImage(models.Model):
    """Изображение варианта парфюмерии."""

    variant = models.ForeignKey(
        PerfumeryVariant,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Вариант парфюмерии"),
    )
    image_url = models.URLField(
        _("URL изображения"),
        max_length=2000,
        help_text=_("Ссылка на изображение."),
    )
    image_file = models.ImageField(
        _("Изображение (файл)"),
        upload_to=get_domain_variant_gallery_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение варианта парфюмерии")
        verbose_name_plural = _("Изображения вариантов парфюмерии")
        ordering = ["sort_order", "created_at"]
        indexes = [
            models.Index(fields=["variant", "sort_order"]),
        ]

    def __str__(self):
        return f"Изображение варианта {self.variant}"


# ============================================================================
# МЕДИКАМЕНТЫ (MedicineProduct)
# ============================================================================

DOSAGE_FORM_CHOICES = [
    ("tablet", _("Таблетки")),
    ("capsule", _("Капсулы")),
    ("syrup", _("Сироп")),
    ("drops", _("Капли")),
    ("ointment", _("Мазь")),
    ("cream", _("Крем")),
    ("gel", _("Гель")),
    ("injection", _("Инъекция")),
    ("powder", _("Порошок")),
    ("spray", _("Спрей")),
    ("suppository", _("Суппозитории")),
    ("other", _("Прочее")),
]



class MediaEnrichmentStatus(models.TextChoices):
    """Статусы процесса обогащения медиа (картинками)."""
    PENDING = 'pending', _('В очереди')
    PROCESSING = 'processing', _('Обработка')
    MODERATION = 'moderation', _('На модерации')
    COMPLETED = 'completed', _('Завершено')
    FAILED = 'failed', _('Ошибка')


class MediaEnrichmentCandidateStatus(models.TextChoices):
    """Решение модератора по найденному изображению."""

    PENDING = "pending", _("Ожидает модерации")
    APPROVED = "approved", _("Одобрено")
    REJECTED = "rejected", _("Отклонено")


class MedicineProduct(AbstractDomainProduct):
    """Товар — Медикамент."""

    _domain_product_type = "medicines"

    base_product = models.OneToOneField(
        Product,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="medicine_item",
        verbose_name=_("Базовый товар (shadow)"),
    )

    dosage_form = models.CharField(
        _("Лекарственная форма"), max_length=20,
        choices=DOSAGE_FORM_CHOICES, blank=True,
    )
    active_ingredient = models.CharField(
        _("Действующее вещество"), max_length=300, blank=True,
    )
    prescription_required = models.BooleanField(
        _("Требуется рецепт"), default=False,
    )
    volume = models.CharField(
        _("Объем/Количество"), max_length=100, blank=True,
        help_text=_("Например: 50 мл, 20 таб."),
    )
    origin_country = models.CharField(
        _("Страна производства"), max_length=500, blank=True,
    )

    # ── Новые поля (универсальные для всех источников) ────────────
    barcode = models.CharField(
        _("Штрих-код (EAN/GTIN)"), max_length=100, blank=True, db_index=True,
        help_text=_("Ключ для поиска медиа и мёрджа данных из разных источников."),
    )
    atc_code = models.CharField(
        _("Код АТХ"), max_length=100, blank=True, db_index=True,
        help_text=_("Международная классификация (напр.: B02BD08). Объединяет аналоги."),
    )
    administration_route = models.CharField(
        _("Путь введения"), max_length=500, blank=True,
        help_text=_("Например: Интравенозный, Интрамышечный, Перорально, Топикально."),
    )
    shelf_life = models.CharField(
        _("Срок годности"), max_length=200, blank=True,
        help_text=_("Например: 24 месяца."),
    )
    storage_conditions = models.CharField(
        _("Условия хранения"), max_length=500, blank=True,
        help_text=_("Краткое описание условий хранения (температура, свет и т.д.)."),
    )
    sgk_status = models.CharField(
        _("Статус оплаты СГК"), max_length=500, blank=True,
        help_text=_("Например: Bedeli Ödenir / Bedeli Ödenmez."),
    )
    prescription_type = models.CharField(
        _("Тип рецепта"), max_length=500, blank=True,
        help_text=_("Например: Turuncu Reçete, Beyaz Reçete, Mor Reçete."),
    )
    special_notes = models.TextField(
        _("Особые сведения"), blank=True,
        help_text=_("Дополнительные предупреждения (ОЗЕЛ БИЛГИЛЕР)."),
    )
    # Контроль ввоза (TD-024): по действующему веществу и справочнику контролируемых веществ
    # (apps/catalog/controlled_substances.py), пересчитывается при сохранении.
    import_restricted_countries = models.CharField(
        _("Ввоз ограничен"), max_length=50, blank=True, default="", db_index=True,
        help_text=_("Страны, куда ввоз вещества запрещён или ограничен: RU, KZ, UZ. Заполняется автоматически."),
    )
    import_restriction_note = models.TextField(
        _("Ограничение ввоза: основание"), blank=True, default="",
        help_text=_("Вещество и список по каждой стране. Заполняется автоматически."),
    )
    # Больничный препарат (решение владельца 13.11.2026): справочная карточка без цены —
    # плашка «Больничный препарат · цена по запросу», цену называет менеджер
    # (docs/HOSPITAL_MEDICINES.md).
    is_hospital = models.BooleanField(
        _("Больничный препарат"), default=False, db_index=True,
        help_text=_("Цена на сайте не показывается: «цена по запросу», в заявке без суммы, "
                    "не попадает в фиды и хиты."),
    )
    nfc_code = models.CharField(
        _("NFC Код"), max_length=100, blank=True,
    )
    sgk_equivalent_code = models.CharField(
        _("SGK Eşdeğer Kodu"), max_length=100, blank=True,
    )
    sgk_active_ingredient_code = models.CharField(
        _("SGK Etkin Madde Kodu"), max_length=100, blank=True,
    )
    sgk_public_no = models.CharField(
        _("SGK Kamu No"), max_length=100, blank=True,
    )
    manufacturer = models.CharField(
        _("Производитель"), max_length=500, blank=True,
        help_text=_("Фирма-производитель препарата (Firma). Не путать с торговой маркой (Brand)."),
    )

    # Статус обогащения медиа (по аналогии с AI)
    media_enrichment_status = models.CharField(
        _("Статус медиа"),
        max_length=20,
        choices=MediaEnrichmentStatus.choices,
        default=MediaEnrichmentStatus.PENDING,
    )
    media_enrichment_error = models.TextField(
        _("Ошибка обогащения"),
        blank=True,
        null=True,
    )
    media_enrichment_last_at = models.DateTimeField(
        _("Дата последнего обогащения"),
        blank=True,
        null=True,
    )

    sort_rank = models.PositiveIntegerField(
        _("Ранг в каталоге"),
        default=0,
        editable=False,
        help_text=_("Порядок «Популярные». Пересчитывается ночной задачей catalog.recompute_sort_ranks."),
    )

    class Meta:
        verbose_name = _("Товар — Медикамент")
        verbose_name_plural = _("Товары — Медикаменты")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()


class MedicineProductTranslation(SeoTranslationMixin, models.Model):
    LOCALE_CHOICES = [("ru", _("Русский")), ("en", _("Английский"))]

    product = models.ForeignKey(
        MedicineProduct, on_delete=models.CASCADE, related_name="translations",
    )
    locale = models.CharField(_("Локаль"), max_length=10, choices=LOCALE_CHOICES)
    name = models.CharField(_("Название"), max_length=500, blank=True)
    description = models.TextField(_("Описание"), blank=True)
    usage_instructions = models.TextField(_("Способ применения"), blank=True)
    side_effects = models.TextField(_("Побочные действия"), blank=True)
    contraindications = models.TextField(_("Противопоказания"), blank=True)
    storage_conditions = models.TextField(_("Условия хранения"), blank=True)
    indications = models.TextField(_("Показания к применению"), blank=True)

    # Локализованные атрибуты препарата
    dosage_form = models.CharField(
        _("Лекарственная форма"), max_length=20,
        choices=DOSAGE_FORM_CHOICES, blank=True,
    )
    active_ingredient = models.CharField(
        _("Действующее вещество"), max_length=300, blank=True,
    )
    volume = models.CharField(
        _("Объем/Количество"), max_length=100, blank=True,
    )
    origin_country = models.CharField(
        _("Страна производства"), max_length=500, blank=True,
    )
    administration_route = models.CharField(
        _("Путь введения"), max_length=500, blank=True,
    )
    shelf_life = models.CharField(
        _("Срок годности"), max_length=200, blank=True,
    )
    sgk_status = models.CharField(
        _("Статус SGK"), max_length=500, blank=True,
    )
    prescription_type = models.CharField(
        _("Вид рецепта"), max_length=500, blank=True,
    )
    special_notes = models.TextField(
        _("Особые отметки (SUT / Medula)"), blank=True,
    )

    class Meta:
        verbose_name = _("Перевод медикамента")
        verbose_name_plural = _("Переводы медикаментов")
        unique_together = ("product", "locale")

    def __str__(self):
        return f"{self.product.name} ({self.get_locale_display()})"


class MedicineProductImage(models.Model):
    product = models.ForeignKey(
        MedicineProduct, on_delete=models.CASCADE, related_name="gallery_images",
    )
    image_url = models.URLField(_("URL изображения"), max_length=2000, blank=True)
    image_file = models.ImageField(
        _("Изображение (файл)"), upload_to=get_domain_gallery_upload_path,
        blank=True, null=True, max_length=500,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    image_hash = models.CharField(_("Хэш изображения"), max_length=64, blank=True, null=True, db_index=True)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение медикамента")
        verbose_name_plural = _("Изображения медикаментов")
        ordering = ["sort_order", "created_at"]


class MedicineAnalog(models.Model):
    """Аналог препарата (вкладка Eşdeğeri на ilacfiyati.com и др.)"""

    product = models.ForeignKey(
        MedicineProduct,
        on_delete=models.CASCADE,
        related_name="analogs",
        verbose_name=_("Препарат"),
    )
    analog_product = models.ForeignKey(
        MedicineProduct,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="referenced_by_analog_rows",
        verbose_name=_("Связанный товар-аналóг"),
        help_text=_("Заполняется, когда аналог уже найден или создан в каталоге."),
    )
    name = models.CharField(_("Название"), max_length=500)
    barcode = models.CharField(_("Штрих-код"), max_length=50, blank=True, db_index=True)
    atc_code = models.CharField(_("Код АТХ"), max_length=20, blank=True)
    sgk_equivalent_code = models.CharField(_("SGK Eşdeğer Kodu"), max_length=100, blank=True)
    external_id = models.CharField(_("Внешний ID"), max_length=200, blank=True)
    source_url = models.URLField(_("URL аналога в источнике"), max_length=2000, blank=True)
    source = models.CharField(
        _("Источник"), max_length=100, blank=True,
        help_text=_("ilacfiyati, ilacabak, и т.д.")
    )
    source_tab = models.CharField(_("Вкладка источника"), max_length=100, blank=True)
    reference_price = models.DecimalField(
        _("Справочная цена источника"),
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    reference_currency = models.CharField(_("Валюта справочной цены"), max_length=10, blank=True)
    last_observed_at = models.DateTimeField(_("Последнее наблюдение"), null=True, blank=True)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Аналог препарата")
        verbose_name_plural = _("Аналоги препарата")
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["product", "source", "barcode"],
                condition=~models.Q(barcode=""),
                name="uniq_medicine_analog_barcode_per_source",
            ),
            models.UniqueConstraint(
                fields=["product", "source", "external_id"],
                condition=~models.Q(external_id=""),
                name="uniq_medicine_analog_external_per_source",
            ),
        ]

    def __str__(self):
        return f"{self.name} (аналог {self.product.name})"


# ============================================================================
# БАДы (SupplementProduct)
# ============================================================================

class SupplementProduct(AbstractDomainProduct):
    """Товар — БАД."""

    _domain_product_type = "supplements"

    base_product = models.OneToOneField(
        Product,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="supplement_item",
        verbose_name=_("Базовый товар (shadow)"),
    )

    dosage_form = models.CharField(
        _("Форма выпуска"), max_length=20,
        choices=DOSAGE_FORM_CHOICES, blank=True,
    )
    active_ingredient = models.CharField(
        _("Активный ингредиент"), max_length=300, blank=True,
    )
    serving_size = models.CharField(
        _("Размер порции"), max_length=100, blank=True,
        help_text=_("Например: '2 капсулы', '30мл'"),
    )

    # Статус обогащения медиа (по аналогии с MedicineProduct)
    media_enrichment_status = models.CharField(
        _("Статус медиа"),
        max_length=20,
        choices=MediaEnrichmentStatus.choices,
        default=MediaEnrichmentStatus.PENDING,
    )
    media_enrichment_error = models.TextField(
        _("Ошибка обогащения"),
        blank=True,
        null=True,
    )
    media_enrichment_last_at = models.DateTimeField(
        _("Дата последнего обогащения"),
        blank=True,
        null=True,
    )

    sort_rank = models.PositiveIntegerField(
        _("Ранг в каталоге"),
        default=0,
        editable=False,
        help_text=_("Порядок «Популярные». Пересчитывается ночной задачей catalog.recompute_sort_ranks."),
    )

    class Meta:
        verbose_name = _("Товар — БАД")
        verbose_name_plural = _("Товары — БАДы")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()


class SupplementProductTranslation(SeoTranslationMixin, models.Model):
    LOCALE_CHOICES = [("ru", _("Русский")), ("en", _("Английский"))]

    product = models.ForeignKey(
        SupplementProduct, on_delete=models.CASCADE, related_name="translations",
    )
    locale = models.CharField(_("Локаль"), max_length=10, choices=LOCALE_CHOICES)
    name = models.CharField(_("Название"), max_length=500, blank=True)
    description = models.TextField(_("Описание"), blank=True)
    dosage_form = models.CharField(
        _("Форма выпуска"), max_length=100, blank=True,
    )
    active_ingredient = models.CharField(
        _("Активный ингредиент"), max_length=500, blank=True,
    )
    serving_size = models.CharField(
        _("Размер порции"), max_length=200, blank=True,
    )

    class Meta:
        verbose_name = _("Перевод БАДа")
        verbose_name_plural = _("Переводы БАДов")
        unique_together = ("product", "locale")

    def __str__(self):
        return f"{self.product.name} ({self.get_locale_display()})"


class SupplementProductImage(models.Model):
    product = models.ForeignKey(
        SupplementProduct, on_delete=models.CASCADE, related_name="gallery_images",
    )
    image_url = models.URLField(_("URL изображения"), max_length=2000, blank=True)
    image_file = models.ImageField(
        _("Изображение (файл)"), upload_to=get_domain_gallery_upload_path,
        blank=True, null=True, max_length=500,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    image_hash = models.CharField(_("Хэш изображения"), max_length=64, blank=True, null=True, db_index=True)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение БАДа")
        verbose_name_plural = _("Изображения БАДов")
        ordering = ["sort_order", "created_at"]

    def __str__(self):
        return f"Изображение {self.product.name}"


class MediaEnrichmentCandidate(models.Model):
    """Изображение, найденное вручную и ожидающее решения модератора.

    Кандидат намеренно не связан с товарной галереей. Запись в
    ``MedicineProductImage``/``SupplementProductImage`` создаётся только явным
    действием модератора в Django admin.
    """

    medicine_product = models.ForeignKey(
        MedicineProduct,
        on_delete=models.CASCADE,
        related_name="media_enrichment_candidates",
        null=True,
        blank=True,
        verbose_name=_("Препарат"),
    )
    supplement_product = models.ForeignKey(
        SupplementProduct,
        on_delete=models.CASCADE,
        related_name="media_enrichment_candidates",
        null=True,
        blank=True,
        verbose_name=_("БАД"),
    )
    candidate_key = models.CharField(
        _("Ключ кандидата"),
        max_length=64,
        unique=True,
        editable=False,
    )
    source = models.CharField(_("Источник поиска"), max_length=64, db_index=True)
    source_host = models.CharField(_("Домен изображения"), max_length=253, blank=True)
    source_url = models.URLField(_("Исходный URL изображения"), max_length=2000)
    search_query = models.CharField(_("Поисковый запрос"), max_length=1000, blank=True)
    image_file = models.ImageField(
        _("Файл-кандидат"),
        upload_to=get_media_enrichment_candidate_upload_path,
        max_length=500,
    )
    content_hash = models.CharField(_("SHA-256 файла"), max_length=64, db_index=True)
    image_hash = models.CharField(
        _("Перцептивный хэш"),
        max_length=64,
        blank=True,
        null=True,
        db_index=True,
    )
    width = models.PositiveIntegerField(_("Ширина"))
    height = models.PositiveIntegerField(_("Высота"))
    status = models.CharField(
        _("Статус модерации"),
        max_length=20,
        choices=MediaEnrichmentCandidateStatus.choices,
        default=MediaEnrichmentCandidateStatus.PENDING,
        db_index=True,
    )
    moderation_note = models.TextField(_("Комментарий модератора"), blank=True)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="requested_media_enrichment_candidates",
        null=True,
        blank=True,
        verbose_name=_("Инициатор поиска"),
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="reviewed_media_enrichment_candidates",
        null=True,
        blank=True,
        verbose_name=_("Модератор"),
    )
    reviewed_at = models.DateTimeField(_("Дата модерации"), null=True, blank=True)
    created_at = models.DateTimeField(_("Создано"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Обновлено"), auto_now=True)

    class Meta:
        verbose_name = _("Кандидат изображения")
        verbose_name_plural = _("Модерация изображений")
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["status", "created_at"], name="catalog_mec_status_created_idx"),
            models.Index(fields=["medicine_product", "status"], name="catalog_mec_med_status_idx"),
            models.Index(fields=["supplement_product", "status"], name="catalog_mec_sup_status_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(medicine_product__isnull=False, supplement_product__isnull=True)
                    | Q(medicine_product__isnull=True, supplement_product__isnull=False)
                ),
                name="catalog_media_candidate_one_product",
            ),
        ]

    @property
    def product(self):
        return self.medicine_product or self.supplement_product

    def clean(self):
        super().clean()
        if (self.medicine_product_id is None) == (self.supplement_product_id is None):
            raise ValidationError(_("Кандидат должен относиться ровно к одному товару."))

    def __str__(self):
        product = self.product
        return f"{product or 'Удалённый товар'} — {self.get_status_display()}"


# ============================================================================
# МЕДТЕХНИКА (MedicalEquipmentProduct)
# ============================================================================

class MedicalEquipmentProduct(AbstractDomainProduct):
    """Товар — Медицинское оборудование."""

    _domain_product_type = "medical_equipment"

    base_product = models.OneToOneField(
        Product,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="medical_equipment_item",
        verbose_name=_("Базовый товар (shadow)"),
    )

    equipment_type = models.CharField(
        _("Тип оборудования"), max_length=100, blank=True,
    )
    warranty_months = models.PositiveIntegerField(
        _("Гарантия (месяцев)"), null=True, blank=True,
    )

    class Meta:
        verbose_name = _("Товар — Медтехника")
        verbose_name_plural = _("Товары — Медтехника")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()


class MedicalEquipmentProductTranslation(SeoTranslationMixin, models.Model):
    LOCALE_CHOICES = [("ru", _("Русский")), ("en", _("Английский"))]

    product = models.ForeignKey(
        MedicalEquipmentProduct, on_delete=models.CASCADE, related_name="translations",
    )
    locale = models.CharField(_("Локаль"), max_length=10, choices=LOCALE_CHOICES, default="ru")
    name = models.CharField(_("Название"), max_length=500, blank=True)
    description = models.TextField(_("Описание"), blank=True)

    class Meta:
        verbose_name = _("Перевод медтехники")
        verbose_name_plural = _("Переводы медтехники")
        unique_together = ("product", "locale")

    def __str__(self):
        return f"{self.product.name} ({self.get_locale_display()})"


class MedicalEquipmentProductImage(models.Model):
    product = models.ForeignKey(
        MedicalEquipmentProduct, on_delete=models.CASCADE, related_name="gallery_images",
    )
    image_url = models.URLField(_("URL изображения"), max_length=2000, blank=True)
    image_file = models.ImageField(
        _("Изображение (файл)"), upload_to=get_domain_gallery_upload_path,
        blank=True, null=True, max_length=500,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение медтехники")
        verbose_name_plural = _("Изображения медтехники")
        ordering = ["sort_order", "created_at"]

    def __str__(self):
        return f"Изображение {self.product.name}"


# ============================================================================
# ПОСУДА (TablewareProduct)
# ============================================================================

class TablewareProduct(AbstractDomainProduct):
    """Товар — Посуда."""

    _domain_product_type = "tableware"

    base_product = models.OneToOneField(
        Product,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="tableware_item",
        verbose_name=_("Базовый товар (shadow)"),
    )

    material = models.CharField(
        _("Материал"), max_length=100, blank=True,
    )
    set_pieces_count = models.PositiveIntegerField(
        _("Количество предметов в наборе"), null=True, blank=True,
    )

    class Meta:
        verbose_name = _("Товар — Посуда")
        verbose_name_plural = _("Товары — Посуда")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()


class TablewareProductTranslation(SeoTranslationMixin, models.Model):
    LOCALE_CHOICES = [("ru", _("Русский")), ("en", _("Английский"))]

    product = models.ForeignKey(
        TablewareProduct, on_delete=models.CASCADE, related_name="translations",
    )
    locale = models.CharField(_("Локаль"), max_length=10, choices=LOCALE_CHOICES, default="ru")
    name = models.CharField(_("Название"), max_length=500, blank=True)
    description = models.TextField(_("Описание"), blank=True)

    class Meta:
        verbose_name = _("Перевод посуды")
        verbose_name_plural = _("Переводы посуды")
        unique_together = ("product", "locale")

    def __str__(self):
        return f"{self.product.name} ({self.get_locale_display()})"


class TablewareProductImage(models.Model):
    product = models.ForeignKey(
        TablewareProduct, on_delete=models.CASCADE, related_name="gallery_images",
    )
    image_url = models.URLField(_("URL изображения"), max_length=2000, blank=True)
    image_file = models.ImageField(
        _("Изображение (файл)"), upload_to=get_domain_gallery_upload_path,
        blank=True, null=True, max_length=500,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение посуды")
        verbose_name_plural = _("Изображения посуды")
        ordering = ["sort_order", "created_at"]

    def __str__(self):
        return f"Изображение {self.product.name}"


# ============================================================================
# АКСЕССУАРЫ (AccessoryProduct)
# ============================================================================

class AccessoryProduct(AbstractDomainProduct):
    """Товар — Аксессуар."""

    _domain_product_type = "accessories"

    base_product = models.OneToOneField(
        Product,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="accessory_item",
        verbose_name=_("Базовый товар (shadow)"),
    )

    accessory_type = models.CharField(
        _("Тип аксессуара"), max_length=100, blank=True,
    )
    material = models.CharField(
        _("Материал"), max_length=100, blank=True,
    )

    class Meta:
        verbose_name = _("Товар — Аксессуар")
        verbose_name_plural = _("Товары — Аксессуары")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()


class AccessoryProductTranslation(SeoTranslationMixin, models.Model):
    LOCALE_CHOICES = [("ru", _("Русский")), ("en", _("Английский"))]

    product = models.ForeignKey(
        AccessoryProduct, on_delete=models.CASCADE, related_name="translations",
    )
    locale = models.CharField(_("Локаль"), max_length=10, choices=LOCALE_CHOICES, default="ru")
    name = models.CharField(_("Название"), max_length=500, blank=True)
    description = models.TextField(_("Описание"), blank=True)

    class Meta:
        verbose_name = _("Перевод аксессуара")
        verbose_name_plural = _("Переводы аксессуаров")
        unique_together = ("product", "locale")

    def __str__(self):
        return f"{self.product.name} ({self.get_locale_display()})"


class AccessoryProductImage(models.Model):
    product = models.ForeignKey(
        AccessoryProduct, on_delete=models.CASCADE, related_name="gallery_images",
    )
    image_url = models.URLField(_("URL изображения"), max_length=2000, blank=True)
    image_file = models.ImageField(
        _("Изображение (файл)"), upload_to=get_domain_gallery_upload_path,
        blank=True, null=True, max_length=500,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение аксессуара")
        verbose_name_plural = _("Изображения аксессуаров")
        ordering = ["sort_order", "created_at"]

    def __str__(self):
        return f"Изображение {self.product.name}"


# ============================================================================
# БЛАГОВОНИЯ (IncenseProduct)
# ============================================================================

class IncenseProduct(AbstractDomainProduct):
    """Товар — Благовония."""

    _domain_product_type = "incense"

    base_product = models.OneToOneField(
        Product,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="incense_item",
        verbose_name=_("Базовый товар (shadow)"),
    )

    scent_type = models.CharField(
        _("Тип аромата"), max_length=100, blank=True,
    )
    burn_time = models.CharField(
        _("Время горения"), max_length=50, blank=True,
        help_text=_("Например: '30 минут', '1 час'"),
    )
    weight_grams = models.PositiveIntegerField(
        _("Вес (граммы)"), null=True, blank=True,
    )

    class Meta:
        verbose_name = _("Товар — Благовония")
        verbose_name_plural = _("Товары — Благовония")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()


class IncenseProductTranslation(SeoTranslationMixin, models.Model):
    LOCALE_CHOICES = [("ru", _("Русский")), ("en", _("Английский"))]

    product = models.ForeignKey(
        IncenseProduct, on_delete=models.CASCADE, related_name="translations",
    )
    locale = models.CharField(_("Локаль"), max_length=10, choices=LOCALE_CHOICES, default="ru")
    name = models.CharField(_("Название"), max_length=500, blank=True)
    description = models.TextField(_("Описание"), blank=True)

    class Meta:
        verbose_name = _("Перевод благовоний")
        verbose_name_plural = _("Переводы благовоний")
        unique_together = ("product", "locale")

    def __str__(self):
        return f"{self.product.name} ({self.get_locale_display()})"


class IncenseProductImage(models.Model):
    product = models.ForeignKey(
        IncenseProduct, on_delete=models.CASCADE, related_name="gallery_images",
    )
    image_url = models.URLField(_("URL изображения"), max_length=2000, blank=True)
    image_file = models.ImageField(
        _("Изображение (файл)"), upload_to=get_domain_gallery_upload_path,
        blank=True, null=True, max_length=500,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение благовоний")
        verbose_name_plural = _("Изображения благовоний")
        ordering = ["sort_order", "created_at"]

    def __str__(self):
        return f"Изображение {self.product.name}"


class Banner(models.Model):
    """Баннер для главной страницы и страницы «Как заказать»."""
    
    POSITION_CHOICES = [
        ('main', _('1 — Главный')),
        ('after_brands', _('2 — Второй')),
        ('before_footer', _('3 — Третий')),
        ('after_popular_products', _('4 — Четвертый')),
        ('how_to_order', _('Страница «Как заказать»')),
    ]
    
    title = models.CharField(
        max_length=200,
        verbose_name='Заголовок баннера',
        blank=True,
        help_text=_("Заголовок баннера (используется как fallback для медиа-файлов, если у них не указан свой заголовок)")
    )
    description = models.TextField(
        _("Описание баннера"),
        blank=True,
        help_text=_("Описание баннера (используется как fallback для медиа-файлов, если у них не указано свое описание)")
    )
    position = models.CharField(
        max_length=50,
        choices=POSITION_CHOICES,
        default='main',
        verbose_name='Позиция баннера',
        db_index=True
    )
    
    # Ссылка при клике
    link_url = models.URLField(
        _("Ссылка при клике"),
        blank=True,
        help_text=_("URL для перехода при клике на баннер")
    )
    link_text = models.CharField(
        _("Текст кнопки"),
        max_length=100,
        blank=True,
        help_text=_("Текст кнопки, отображаемой поверх медиа-контента")
    )
    
    # Настройки отображения
    is_active = models.BooleanField(_("Активен"), default=True)
    sort_order = models.PositiveIntegerField(
        _("Порядок сортировки"),
        default=0,
        help_text=_("Чем меньше число, тем выше баннер в карусели")
    )
    
    # Метаданные
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)
    
    class Meta:
        verbose_name = _("Баннер")
        verbose_name_plural = _("Баннеры")
        ordering = ['position', 'sort_order', '-created_at']
        indexes = [
            models.Index(fields=['position', 'is_active', 'sort_order']),
        ]
    
    def __str__(self):
        position_display = dict(self.POSITION_CHOICES).get(self.position, self.position)
        title_part = f" - {self.title}" if self.title else ""
        return f"{position_display}{title_part}"


class MarketingBanner(Banner):
    class Meta:
        proxy = True
        app_label = "marketing"
        verbose_name = _("Баннер")
        verbose_name_plural = _("Маркетинг — Баннеры")


class BannerTranslation(models.Model):
    """Переводы текстов баннера (заголовок, описание, кнопка)."""

    LOCALE_CHOICES = [
        ('ru', _('Русский')),
        ('en', _('Английский')),
    ]

    banner = models.ForeignKey(
        Banner,
        on_delete=models.CASCADE,
        related_name='translations',
        verbose_name=_("Баннер"),
    )
    locale = models.CharField(
        _("Язык"),
        max_length=10,
        choices=LOCALE_CHOICES,
        default='ru',
        db_index=True,
    )
    title = models.CharField(
        _("Заголовок"),
        max_length=200,
        blank=True,
        help_text=_("Перевод заголовка баннера"),
    )
    description = models.TextField(
        _("Описание"),
        blank=True,
        help_text=_("Перевод описания баннера"),
    )
    link_text = models.CharField(
        _("Текст кнопки"),
        max_length=100,
        blank=True,
        help_text=_("Перевод текста кнопки"),
    )
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Перевод баннера")
        verbose_name_plural = _("Переводы баннеров")
        unique_together = [['banner', 'locale']]
        ordering = ['banner', 'locale']
        indexes = [
            models.Index(fields=['banner', 'locale']),
        ]

    def __str__(self):
        return f"{self.banner_id} ({self.get_locale_display()})"


class BannerMedia(models.Model):
    """Медиа-файл для баннера (изображение, видео или GIF)."""
    
    CONTENT_TYPE_CHOICES = [
        ('image', _('Изображение')),
        ('video', _('Видео')),
        ('gif', _('GIF анимация')),
    ]
    
    banner = models.ForeignKey(
        Banner,
        on_delete=models.CASCADE,
        related_name='media_files',
        verbose_name=_("Баннер")
    )
    link_url = models.URLField(
        _("Ссылка при клике на медиа"),
        blank=True,
        help_text=_("URL для перехода при клике на этот конкретный медиа-элемент. Если пусто, используется ссылка баннера.")
    )
    title = models.CharField(
        _("Заголовок"),
        max_length=200,
        blank=True,
        help_text=_("Заголовок для этого медиа-элемента (H2). Если пусто, используется заголовок баннера.")
    )
    description = models.TextField(
        _("Описание"),
        blank=True,
        help_text=_("Описание для этого медиа-элемента (H3). Если пусто, используется описание баннера.")
    )
    link_text = models.CharField(
        _("Текст кнопки"),
        max_length=100,
        blank=True,
        help_text=_("Текст для кнопки ссылки. Если пусто, используется текст ссылки баннера.")
    )
    content_type = models.CharField(
        _("Тип контента"),
        max_length=10,
        choices=CONTENT_TYPE_CHOICES,
        default='image',
        help_text=_("Тип медиа-контента")
    )
    
    # Поля для изображения
    image = models.ImageField(
        _("Изображение"),
        upload_to=get_banner_image_upload_path,
        blank=True,
        null=True,
        help_text=_("Изображение для баннера (JPG, PNG)")
    )
    image_url = models.URLField(
        _("URL изображения"),
        blank=True,
        help_text=_("Внешний URL изображения (если не загружено локально)")
    )
    
    # Поля для видео
    video_url = models.URLField(
        _("URL видео"),
        blank=True,
        help_text=_("URL видео (YouTube, Vimeo или прямой ссылка на видеофайл)")
    )
    video_file = models.FileField(
        _("Видеофайл"),
        upload_to=get_banner_video_upload_path,
        max_length=500,
        blank=True,
        null=True,
        help_text=_("Локальный видеофайл (MP4, WebM)")
    )
    video_poster = models.ImageField(
        _("Постер видео"),
        upload_to=get_banner_poster_upload_path,
        max_length=500,
        blank=True,
        null=True,
        help_text=_(
            "Кадр, который виден, пока ролик не играет (миниатюры карусели). "
            "WebP до 1400 px по ширине, 50–100 КБ."
        )
    )

    # Поля для GIF
    gif_url = models.URLField(
        _("URL GIF"),
        blank=True,
        help_text=_("Внешний URL GIF анимации")
    )
    gif_file = models.FileField(
        _("GIF файл"),
        upload_to=get_banner_gif_upload_path,
        blank=True,
        null=True,
        help_text=_("Локальный GIF файл")
    )
    
    # Порядок отображения в карусели
    sort_order = models.PositiveIntegerField(
        _("Порядок сортировки"),
        default=0,
        help_text=_("Чем меньше число, тем раньше отображается в карусели")
    )
    
    # Метаданные
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    
    class Meta:
        verbose_name = _("Медиа баннера")
        verbose_name_plural = _("Медиа баннеров")
        # ВАЖНО: порядок должен быть детерминированным и совпадать в админке и API.
        # Сначала сортируем по баннеру, затем по sort_order, затем по id по возрастанию.
        # Так при одинаковом sort_order медиа идут в том порядке, в каком были созданы.
        ordering = ['banner', 'sort_order', 'id']
        indexes = [
            models.Index(fields=['banner', 'sort_order']),
        ]
    
    def __str__(self):
        content_type_display = dict(self.CONTENT_TYPE_CHOICES).get(self.content_type, self.content_type)
        return f"{self.banner} - {content_type_display} (#{self.sort_order})"
    
    def get_content_url(self):
        """Получить URL контента в зависимости от типа."""
        if self.content_type == 'image':
            if self.image:
                return self.image.url
            return self.image_url or ''
        elif self.content_type == 'video':
            if self.video_file:
                return self.video_file.url
            return self.video_url or ''
        elif self.content_type == 'gif':
            if self.gif_file:
                return self.gif_file.url
            return self.gif_url or ''
        return ''
    
    def get_content_type_for_html(self):
        """Определить MIME-тип для HTML-тега."""
        if self.content_type == 'image':
            if self.image:
                ext = self.image.name.split('.')[-1].lower()
                return f'image/{ext if ext in ["jpg", "jpeg", "png", "webp"] else "jpeg"}'
            return 'image/jpeg'
        elif self.content_type == 'video':
            if self.video_file:
                ext = self.video_file.name.split('.')[-1].lower()
                return f'video/{ext if ext in ["mp4", "webm", "ogg"] else "mp4"}'
            return 'video/mp4'
        elif self.content_type == 'gif':
            return 'image/gif'
        return ''


class BannerMediaTranslation(models.Model):
    """Переводы текстов отдельного слайда баннера."""

    LOCALE_CHOICES = [
        ('ru', _('Русский')),
        ('en', _('Английский')),
    ]

    banner_media = models.ForeignKey(
        'BannerMedia',
        on_delete=models.CASCADE,
        related_name='translations',
        verbose_name=_("Медиа баннера"),
    )
    locale = models.CharField(
        _("Язык"),
        max_length=10,
        choices=LOCALE_CHOICES,
        default='ru',
        db_index=True,
    )
    title = models.CharField(
        _("Заголовок"),
        max_length=200,
        blank=True,
    )
    description = models.TextField(
        _("Описание"),
        blank=True,
    )
    link_text = models.CharField(
        _("Текст кнопки"),
        max_length=100,
        blank=True,
    )
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Перевод медиа баннера")
        verbose_name_plural = _("Переводы медиа баннеров")
        unique_together = [['banner_media', 'locale']]
        ordering = ['banner_media', 'locale']
        indexes = [
            models.Index(fields=['banner_media', 'locale']),
        ]

    def __str__(self):
        return f"{self.banner_media_id} ({self.get_locale_display()})"


class Author(models.Model):
    """Автор книг."""
    
    first_name = models.CharField(_("Имя"), max_length=100)
    last_name = models.CharField(_("Фамилия"), max_length=100)
    first_name_en = models.CharField(_("Имя (англ.)"), max_length=100, blank=True)
    last_name_en = models.CharField(_("Фамилия (англ.)"), max_length=100, blank=True)
    bio = models.TextField(_("Биография"), blank=True)
    photo = models.URLField(_("Фото"), blank=True, help_text=_("URL фотографии автора"))
    birth_date = models.DateField(_("Дата рождения"), null=True, blank=True)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Автор")
        verbose_name_plural = _("Авторы")
        ordering = ['last_name', 'first_name']
        indexes = [
            models.Index(fields=['last_name', 'first_name']),
        ]

    def __str__(self):
        return f"{self.first_name} {self.last_name}"

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}"

    @property
    def full_name_en(self):
        value = f"{self.first_name_en} {self.last_name_en}".strip()
        if value:
            return value
        return self.full_name


class BookVariant(models.Model):
    """Вариант книги (обложка, формат, цена)."""
    
    product = models.ForeignKey(
        BookProduct,
        on_delete=models.CASCADE,
        related_name="book_variants",
        verbose_name=_("Книга (родитель)")
    )
    name = models.CharField(_("Название варианта"), max_length=500, blank=True)
    name_en = models.CharField(_("Название (англ.)"), max_length=500, blank=True)
    slug = models.SlugField(_("Slug варианта"), max_length=600, unique=True, help_text=_("Автогенерация по названию/формату"))
    cover_type = models.CharField(_("Тип обложки"), max_length=50, blank=True, help_text=_("Твердая, мягкая, суперобложка"))
    format_type = models.CharField(_("Формат"), max_length=50, blank=True, help_text=_("Твердый, мягкий, электронный"))
    isbn = models.CharField(_("ISBN"), max_length=20, blank=True, help_text=_("ISBN для конкретного варианта"))
    sku = models.CharField(_("SKU"), max_length=100, blank=True)
    barcode = models.CharField(_("Штрихкод"), max_length=100, blank=True)
    price = models.DecimalField(_("Цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    old_price = models.DecimalField(_("Старая цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    currency = models.CharField(_("Валюта"), max_length=5, choices=CURRENCY_CHOICES, default="RUB")
    is_available = models.BooleanField(_("В наличии"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Количество на складе"), null=True, blank=True)
    main_image = models.URLField(_("Главное изображение варианта"), blank=True, max_length=2000)
    external_id = models.CharField(_("Внешний ID"), max_length=500, blank=True)
    external_url = models.URLField(_("Внешняя ссылка"), blank=True, max_length=2000)
    external_data = models.JSONField(_("Внешние данные"), default=dict, blank=True)
    is_active = models.BooleanField(_("Активен"), default=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Вариант книги")
        verbose_name_plural = _("Варианты книг")
        ordering = ["product", "sort_order", "-created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
            models.Index(fields=["slug"]),
            models.Index(fields=["is_active", "is_available"]),
        ]

    def __str__(self):
        base = self.name or self.product.name
        attrs = f"{self.cover_type or ''} {self.format_type or ''}".strip()
        return f"{base} ({attrs})" if attrs else base

    def save(self, *args, **kwargs):
        """Автогенерация slug, если не заполнен."""
        if not self.slug:
            base_name = self.name or self.product.name
            composed = f"{base_name}-{self.cover_type or ''}-{self.format_type or ''}".strip()
            base_slug = (slugify(composed)[:580] or slugify(base_name)[:580]).strip('-')
            if not base_slug:
                base_slug = f"v-{uuid.uuid4().hex[:12]}"
            slug = base_slug
            i = 2
            while self.__class__.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                suffix = f"-{i}"
                slug = f"{base_slug[:580 - len(suffix)]}{suffix}"
                i += 1
            self.slug = slug
        super().save(*args, **kwargs)


class BookVariantSize(models.Model):
    """Формат/размер внутри варианта книги."""
    
    variant = models.ForeignKey(
        BookVariant,
        on_delete=models.CASCADE,
        related_name="sizes",
        verbose_name=_("Вариант книги")
    )
    size = models.CharField(
        _("Формат/размер"),
        max_length=50,
        blank=True,
        help_text=_("Например: Твердая, Мягкая, Электронная, 130x200, 140x215")
    )
    is_available = models.BooleanField(_("Доступен"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Остаток"), null=True, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("Формат варианта книги")
        verbose_name_plural = _("Форматы вариантов книг")
        ordering = ["variant", "sort_order", "size"]
        indexes = [
            models.Index(fields=["variant", "sort_order"]),
            models.Index(fields=["variant", "size"]),
        ]

    def __str__(self):
        return f"{self.variant} — {self.size}"


class BookVariantImage(models.Model):
    """Изображение варианта книги."""
    
    variant = models.ForeignKey(
        BookVariant,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Вариант книги")
    )
    image_url = models.URLField(_("URL изображения"), help_text=_("Ссылка на изображение (CDN или медиа-хостинг); файл не сохраняется в проекте."), max_length=2000)
    image_file = models.ImageField(
        _("Изображение (файл)"),
        upload_to=get_domain_variant_gallery_upload_path,
        max_length=500,
        blank=True,
        null=True,
    )
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение варианта книги")
        verbose_name_plural = _("Изображения вариантов книг")
        ordering = ["sort_order", "created_at"]
        indexes = [
            models.Index(fields=["variant", "sort_order"]),
        ]

    def __str__(self):
        return f"Изображение варианта {self.variant}"


class ProductAuthor(models.Model):
    """Связь товара с авторами (для книг)."""
    
    product = models.ForeignKey(
        BookProduct,
        on_delete=models.CASCADE,
        related_name="book_authors",
        verbose_name=_("Книга")
    )
    author = models.ForeignKey(
        Author,
        on_delete=models.CASCADE,
        related_name="books",
        verbose_name=_("Автор")
    )
    sort_order = models.IntegerField(_("Порядок сортировки"), default=0, help_text=_("Порядок отображения авторов"))
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Автор книги")
        verbose_name_plural = _("Авторы книг")
        unique_together = [['product', 'author']]
        ordering = ['sort_order', 'created_at']
        indexes = [
            models.Index(fields=['product', 'author']),
            models.Index(fields=['sort_order']),
        ]

    def __str__(self):
        return f"{self.product.name} - {self.author.full_name}"


class ProductGenre(models.Model):
    """Связь книги с жанрами."""

    product = models.ForeignKey(
        BookProduct,
        on_delete=models.CASCADE,
        related_name="book_genres",
        verbose_name=_("Книга")
    )
    genre = models.ForeignKey(
        Category,
        on_delete=models.CASCADE,
        related_name="book_genre_products",
        verbose_name=_("Жанр")
    )
    sort_order = models.IntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)

    class Meta:
        verbose_name = _("Жанр книги")
        verbose_name_plural = _("Жанры книг")
        unique_together = [['product', 'genre']]
        ordering = ['sort_order', 'created_at']
        indexes = [
            models.Index(fields=['product', 'genre']),
            models.Index(fields=['sort_order']),
        ]

    def __str__(self):
        return f"{self.product.name} - {self.genre.name}"


class MarketingBannerMedia(BannerMedia):
    class Meta:
        proxy = True
        app_label = "marketing"
        verbose_name = _("Медиа баннеров")
        verbose_name_plural = _("Маркетинг — Медиа баннеров")


def _cleanup_variant_products(variant):
    external = variant.external_data or {}
    base_product_id = external.get("base_product_id")
    q = Q(external_data__source_variant_id=variant.id) | Q(external_data__source_variant_slug=variant.slug)
    if base_product_id:
        q |= Q(id=base_product_id, external_data__source_variant_id=variant.id)
    Product.objects.filter(q).delete()


@receiver(post_delete, sender=ClothingVariant)
def cleanup_clothing_variant_products(sender, instance, **kwargs):
    _cleanup_variant_products(instance)


@receiver(post_save, sender=ClothingVariant)
def cleanup_clothing_variant_products_on_deactivate(sender, instance, **kwargs):
    if not instance.is_active:
        _cleanup_variant_products(instance)


# Сигналы для автоматического создания цен вариантов
@receiver(post_save, sender=ClothingVariant)
def create_clothing_variant_price(sender, instance, created, **kwargs):
    """Создать цену для варианта одежды при его создании или обновлении"""
    from apps.catalog.utils.currency_converter import currency_converter
    
    # Если у варианта есть цена, создаем запись о цене
    if instance.price is not None and instance.price > 0:
        try:
            currency_converter.update_or_create_variant_price(
                variant_instance=instance,
                base_price=instance.price,
                base_currency=instance.currency or 'TRY'
            )
        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.error(f"Error creating ClothingVariant price for {instance}: {str(e)}")


@receiver(post_save, sender=ShoeVariant)
def create_shoe_variant_price(sender, instance, created, **kwargs):
    """Создать цену для варианта обуви при его создании или обновлении"""
    from apps.catalog.utils.currency_converter import currency_converter
    
    # Если у варианта есть цена, создаем запись о цене
    if instance.price is not None and instance.price > 0:
        try:
            currency_converter.update_or_create_variant_price(
                variant_instance=instance,
                base_price=instance.price,
                base_currency=instance.currency or 'TRY'
            )
        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.error(f"Error creating ShoeVariant price for {instance}: {str(e)}")


@receiver(post_save, sender=JewelryVariant)
def create_jewelry_variant_price(sender, instance, created, **kwargs):
    """Создать цену для варианта украшений при его создании или обновлении"""
    from apps.catalog.utils.currency_converter import currency_converter
    
    # Если у варианта есть цена, создаем запись о цене
    if instance.price is not None and instance.price > 0:
        try:
            currency_converter.update_or_create_variant_price(
                variant_instance=instance,
                base_price=instance.price,
                base_currency=instance.currency or 'TRY'
            )
        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.error(f"Error creating JewelryVariant price for {instance}: {str(e)}")


@receiver(post_save, sender=FurnitureVariant)
def create_furniture_variant_price(sender, instance, created, **kwargs):
    """Создать цену для варианта мебели при его создании или обновлении"""
    from apps.catalog.utils.currency_converter import currency_converter
    
    # Если у варианта есть цена, создаем запись о цене
    if instance.price is not None and instance.price > 0:
        try:
            currency_converter.update_or_create_variant_price(
                variant_instance=instance,
                base_price=instance.price,
                base_currency=instance.currency or 'TRY'
            )
        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.error(f"Error creating FurnitureVariant price for {instance}: {str(e)}")


@receiver(post_save, sender=BookVariant)
def create_book_variant_price(sender, instance, created, **kwargs):
    """Создать цену для варианта книг при его создании или обновлении"""
    from apps.catalog.utils.currency_converter import currency_converter
    
    # Если у варианта есть цена, создаем запись о цене
    if instance.price is not None and instance.price > 0:
        try:
            currency_converter.update_or_create_variant_price(
                variant_instance=instance,
                base_price=instance.price,
                base_currency=instance.currency or 'TRY'
            )
        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.error(f"Error creating BookVariant price for {instance}: {str(e)}")


# Сигнал для очистки цен при удалении вариантов
@receiver(post_delete, sender=ClothingVariant)
@receiver(post_delete, sender=ShoeVariant)
@receiver(post_delete, sender=JewelryVariant)
@receiver(post_delete, sender=FurnitureVariant)
@receiver(post_delete, sender=BookVariant)
def cleanup_variant_prices(sender, instance, **kwargs):
    """Удалить цену варианта при удалении самого варианта"""
    from .currency_models import ProductVariantPrice
    from django.contrib.contenttypes.models import ContentType
    
    try:
        content_type = ContentType.objects.get_for_model(instance)
        ProductVariantPrice.objects.filter(
            content_type=content_type,
            object_id=instance.id
        ).delete()
    except Exception as e:
        import logging
        logger = logging.getLogger(__name__)
        logger.error(f"Error cleaning up variant price for {instance}: {str(e)}")


@receiver(post_delete, sender=ShoeVariant)
def cleanup_shoe_variant_products(sender, instance, **kwargs):
    _cleanup_variant_products(instance)


@receiver(post_save, sender=ShoeVariant)
def cleanup_shoe_variant_products_on_deactivate(sender, instance, **kwargs):
    if not instance.is_active:
        _cleanup_variant_products(instance)

# ============================================================================
# SPORTS
# ============================================================================

class SportsProduct(AbstractDomainProduct):
    """Спортивные товары."""
    
    _domain_product_type = "sports"
    
    base_product = models.OneToOneField(
        Product,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sports_item",
        verbose_name=_("Базовый товар (shadow)"),
    )
    
    sport_type = models.CharField(_("Вид спорта"), max_length=100, blank=True)
    equipment_type = models.CharField(_("Тип инвентаря"), max_length=100, blank=True)
    material = models.CharField(_("Материал"), max_length=100, blank=True)

    class Meta(AbstractDomainProduct.Meta):
        verbose_name = _("Спорттовар")
        verbose_name_plural = _("Спорттовары")
        
    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()


class SportsProductTranslation(SeoTranslationMixin, models.Model):
    """Переводы для спортивных товаров."""
    
    LOCALE_CHOICES = [
        ('ru', _('Русский')),
        ('en', _('Английский')),
        ('tr', _('Турецкий')),
    ]
    
    product = models.ForeignKey(
        SportsProduct,
        on_delete=models.CASCADE,
        related_name="translations",
        verbose_name=_("Товар")
    )
    locale = models.CharField(
        _("Язык"),
        max_length=10,
        choices=LOCALE_CHOICES,
        default="ru"
    )
    name = models.CharField(_("Название"), max_length=255, blank=True)
    description = models.TextField(_("Описание"), blank=True)
    
    class Meta:
        verbose_name = _("Перевод спорттовара")
        verbose_name_plural = _("Переводы спорттоваров")
        unique_together = ("product", "locale")


class SportsProductImage(models.Model):
    """Дополнительные изображения для спорттоваров."""
    
    product = models.ForeignKey(
        SportsProduct,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Товар")
    )
    image_file = models.ImageField(
        _("Файл изображения"),
        upload_to=get_product_upload_path,
        max_length=500,
        null=True,
        blank=True
    )
    image_url = models.URLField(_("URL изображения"), max_length=1000, blank=True)
    alt_text = models.CharField(_("Альтернативный текст"), max_length=255, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное?"), default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        verbose_name = _("Изображение спорттовара")
        verbose_name_plural = _("Изображения спорттоваров")
        ordering = ["-is_main", "-created_at"]


# ============================================================================
# AUTO PARTS
# ============================================================================

class AutoPartProduct(AbstractDomainProduct):
    """Автозапчасти."""
    
    _domain_product_type = "auto_parts"
    
    base_product = models.OneToOneField(
        Product,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="auto_part_item",
        verbose_name=_("Базовый товар (shadow)"),
    )
    
    part_number = models.CharField(_("Артикул"), max_length=100, blank=True)
    part_number_normalized = models.CharField(
        _("Артикул для поиска"),
        max_length=100,
        blank=True,
        db_index=True,
        editable=False,
        help_text=_("Артикул без пробелов и дефисов, заглавными буквами. Заполняется сам."),
    )
    car_brand = models.CharField(_("Марка авто"), max_length=100, blank=True)
    car_model = models.CharField(_("Модель авто"), max_length=100, blank=True)
    compatibility_years = models.CharField(_("Годы совместимости"), max_length=50, blank=True)
    
    class Meta(AbstractDomainProduct.Meta):
        verbose_name = _("Автозапчасть")
        verbose_name_plural = _("Автозапчасти")
        
    def save(self, *args, **kwargs):
        from .utils.part_numbers import normalize_part_number

        self.part_number_normalized = normalize_part_number(self.part_number)[:100]
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "part_number" in update_fields:
            kwargs["update_fields"] = [*update_fields, "part_number_normalized"]
        super().save(*args, **kwargs)
        self._sync_to_base_product()


class AutoPartProductTranslation(SeoTranslationMixin, models.Model):
    """Переводы для автозапчастей."""
    
    LOCALE_CHOICES = [
        ('ru', _('Русский')),
        ('en', _('Английский')),
        ('tr', _('Турецкий')),
    ]
    
    product = models.ForeignKey(
        AutoPartProduct,
        on_delete=models.CASCADE,
        related_name="translations",
        verbose_name=_("Товар")
    )
    locale = models.CharField(
        _("Язык"),
        max_length=10,
        choices=LOCALE_CHOICES,
        default="ru"
    )
    name = models.CharField(_("Название"), max_length=255, blank=True)
    description = models.TextField(_("Описание"), blank=True)
    
    class Meta:
        verbose_name = _("Перевод автозапчасти")
        verbose_name_plural = _("Переводы автозапчастей")
        unique_together = ("product", "locale")


class AutoPartProductImage(models.Model):
    """Дополнительные изображения для автозапчастей."""
    
    product = models.ForeignKey(
        AutoPartProduct,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Товар")
    )
    image_file = models.ImageField(
        _("Файл изображения"),
        upload_to=get_domain_gallery_upload_path,
        max_length=500,
        null=True,
        blank=True
    )
    image_url = models.URLField(_("URL изображения"), max_length=1000, blank=True)
    alt_text = models.CharField(_("Альтернативный текст"), max_length=255, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное?"), default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        verbose_name = _("Изображение автозапчасти")
        verbose_name_plural = _("Изображения автозапчастей")
        ordering = ["-is_main", "-created_at"]

class SportsVariant(models.Model):
    """Вариант спортивного товара (цвет/размер)."""
    product = models.ForeignKey(
        SportsProduct,
        on_delete=models.CASCADE,
        related_name="variants",
        verbose_name=_("Товар")
    )
    color = models.CharField(_("Цвет"), max_length=50, blank=True)
    size = models.CharField(_("Размер"), max_length=50, blank=True)
    sku = models.CharField(_("Артикул"), max_length=100, blank=True)
    
    price = models.DecimalField(_("Цена"), max_digits=10, decimal_places=2, null=True, blank=True)
    old_price = models.DecimalField(_("Старая цена"), max_digits=10, decimal_places=2, null=True, blank=True)
    stock_quantity = models.PositiveIntegerField(_("Количество"), default=0)
    
    is_available = models.BooleanField(_("Доступен"), default=True)
    
    class Meta:
        verbose_name = _("Вариант спорттовара")
        verbose_name_plural = _("Варианты спорттоваров")

class SportsVariantImage(models.Model):
    """Изображение варианта спортивного товара."""
    variant = models.ForeignKey(
        SportsVariant,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Вариант")
    )
    image_file = models.ImageField(
        _("Файл изображения"),
        upload_to=get_product_upload_path,
        max_length=500
    )
    is_main = models.BooleanField(_("Главное?"), default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        verbose_name = _("Изображение варианта")
        verbose_name_plural = _("Изображения вариантов")


class AutoPartVariant(models.Model):
    """Вариант автозапчасти (например, состояние/производитель)."""
    product = models.ForeignKey(
        AutoPartProduct,
        on_delete=models.CASCADE,
        related_name="variants",
        verbose_name=_("Товар")
    )
    condition = models.CharField(
        _("Состояние"), 
        max_length=50, 
        choices=[('new', _('Новая')), ('used', _('Б/У')), ('rebuilt', _('Восстановленная'))],
        default='new'
    )
    sku = models.CharField(_("Артикул"), max_length=100, blank=True)
    manufacturer = models.CharField(_("Производитель"), max_length=100, blank=True)
    
    price = models.DecimalField(_("Цена"), max_digits=10, decimal_places=2, null=True, blank=True)
    old_price = models.DecimalField(_("Старая цена"), max_digits=10, decimal_places=2, null=True, blank=True)
    stock_quantity = models.PositiveIntegerField(_("Количество"), default=0)
    
    is_available = models.BooleanField(_("Доступен"), default=True)
    
    class Meta:
        verbose_name = _("Вариант автозапчасти")
        verbose_name_plural = _("Варианты автозапчастей")

class AutoPartVariantImage(models.Model):
    """Изображение варианта автозапчасти."""
    variant = models.ForeignKey(
        AutoPartVariant,
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name=_("Вариант")
    )
    image_file = models.ImageField(
        _("Файл изображения"),
        upload_to=get_product_upload_path,
        max_length=500
    )
    is_main = models.BooleanField(_("Главное?"), default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        verbose_name = _("Изображение варианта")
        verbose_name_plural = _("Изображения вариантов")


class AutoPartNumber(models.Model):
    """Номер детали: оригинальный (OEM) или номер-аналог другого производителя."""

    class Kind(models.TextChoices):
        OEM = "oem", _("Оригинальный (OEM)")
        CROSS = "cross", _("Аналог")

    product = models.ForeignKey(
        AutoPartProduct,
        on_delete=models.CASCADE,
        related_name="numbers",
        verbose_name=_("Автозапчасть"),
    )
    number = models.CharField(_("Номер"), max_length=100, help_text=_("Как написан у источника."))
    number_normalized = models.CharField(
        _("Номер для поиска"),
        max_length=100,
        db_index=True,
        editable=False,
        help_text=_("Без пробелов и дефисов, заглавными буквами. Заполняется сам."),
    )
    kind = models.CharField(_("Вид номера"), max_length=10, choices=Kind.choices, default=Kind.OEM)
    maker = models.CharField(
        _("Чей номер"),
        max_length=255,
        blank=True,
        help_text=_("Марка автомобиля или производитель, которому принадлежит номер."),
    )
    source = models.CharField(
        _("Откуда"),
        max_length=32,
        blank=True,
        help_text=_("Название парсера; пусто — номер добавлен вручную."),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Номер автозапчасти (OEM, аналог)")
        verbose_name_plural = _("Номера автозапчастей (OEM, аналоги)")
        ordering = ["kind", "number_normalized"]
        constraints = [
            models.UniqueConstraint(
                fields=["product", "kind", "number_normalized"],
                name="autopartnumber_unique_per_product",
            ),
        ]

    def save(self, *args, **kwargs):
        from .utils.part_numbers import normalize_part_number

        self.number_normalized = normalize_part_number(self.number)[:100]
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.number} ({self.maker})" if self.maker else self.number


class AutoPartFitment(models.Model):
    """Применимость: один автомобиль (кузов и двигатель), к которому подходит деталь."""

    product = models.ForeignKey(
        AutoPartProduct,
        on_delete=models.CASCADE,
        related_name="fitments",
        verbose_name=_("Автозапчасть"),
    )
    make = models.CharField(_("Марка"), max_length=64)
    make_slug = models.CharField(_("Марка (для фильтра)"), max_length=64, editable=False)
    model = models.CharField(_("Модель"), max_length=64, blank=True)
    model_slug = models.CharField(_("Модель (для фильтра)"), max_length=64, blank=True, editable=False)
    generation = models.CharField(
        _("Кузов / поколение"),
        max_length=160,
        blank=True,
        help_text=_("Как у источника, с годами выпуска кузова: «Passat B6 (3C2) (03.2005 - 07.2010)»."),
    )
    year_from = models.PositiveSmallIntegerField(_("Год с"), null=True, blank=True)
    month_from = models.PositiveSmallIntegerField(_("Месяц с"), null=True, blank=True)
    year_to = models.PositiveSmallIntegerField(
        _("Год по"), null=True, blank=True, help_text=_("Пусто — выпускается до сих пор или год неизвестен."),
    )
    month_to = models.PositiveSmallIntegerField(_("Месяц по"), null=True, blank=True)
    engine = models.CharField(_("Двигатель"), max_length=128, blank=True)
    power_kw = models.PositiveSmallIntegerField(_("Мощность, кВт"), null=True, blank=True)
    power_hp = models.PositiveSmallIntegerField(_("Мощность, л. с."), null=True, blank=True)
    note = models.CharField(
        _("Примечание"),
        max_length=255,
        blank=True,
        help_text=_("Оговорки источника и строки, которые не удалось разобрать по полям."),
    )
    source = models.CharField(_("Откуда"), max_length=32, blank=True)

    class Meta:
        verbose_name = _("Применимость автозапчасти")
        verbose_name_plural = _("Применимость автозапчастей")
        ordering = ["make", "model", "generation", "year_from", "engine"]
        indexes = [
            models.Index(fields=["make_slug", "model_slug"], name="autopartfit_make_model_idx"),
        ]

    def save(self, *args, **kwargs):
        from .utils.part_numbers import vehicle_slug

        self.make_slug = vehicle_slug(self.make)
        self.model_slug = vehicle_slug(self.model)
        super().save(*args, **kwargs)

    def __str__(self):
        return " ".join(part for part in (self.make, self.model, self.engine) if part)


# ============================================================================
# ДОМЕН Headwear
# ============================================================================

class HeadwearProduct(AbstractDomainProduct):
    """Головной убор."""
    _domain_product_type = "headwear"
    base_product = models.OneToOneField(Product, on_delete=models.SET_NULL, null=True, blank=True, related_name="headwear_item", verbose_name=_("Базовый товар (shadow)"))
    size = models.CharField(_("Размер"), max_length=20, blank=True)
    color = models.CharField(_("Цвет"), max_length=50, blank=True)
    video_url = models.URLField(_("URL видео"), max_length=2000, blank=True)
    main_video_file = models.FileField(_("Главное видео (файл)"), upload_to=get_domain_main_upload_path, max_length=500, blank=True, null=True)

    class Meta:
        verbose_name = _("Головной убор")
        verbose_name_plural = _("Товары — Головные уборы")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()

class HeadwearProductSize(models.Model):
    product = models.ForeignKey(HeadwearProduct, on_delete=models.CASCADE, related_name="sizes", verbose_name=_("Головной убор"))
    size = models.CharField(_("Размер"), max_length=50, blank=True)
    is_available = models.BooleanField(_("Доступен"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Остаток"), null=True, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Размер товара: Головной убор")
        verbose_name_plural = _("Размеры: Головные уборы")
        ordering = ["product", "sort_order", "size"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
            models.Index(fields=["product", "size"]),
        ]

class HeadwearProductTranslation(SeoTranslationMixin, models.Model):
    product = models.ForeignKey(HeadwearProduct, on_delete=models.CASCADE, related_name='translations', verbose_name=_("Головной убор"))
    locale = models.CharField(_("Язык"), max_length=10, choices=[('ru', _('Русский')), ('en', _('Английский'))], default='ru', db_index=True)
    name = models.CharField(_("Название"), max_length=500, blank=True)
    description = models.TextField(_("Описание"), blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name = _("Перевод: Головной убор")
        verbose_name_plural = _("Переводы: Головные уборы")
        unique_together = [['product', 'locale']]
        ordering = ['product', 'locale']

class HeadwearProductImage(models.Model):
    product = models.ForeignKey(HeadwearProduct, on_delete=models.CASCADE, related_name="images", verbose_name=_("Головной убор"))
    image_url = models.URLField(_("URL изображения"), max_length=2000, blank=True)
    image_file = models.ImageField(_("Изображение (файл)"), upload_to=get_domain_gallery_upload_path, max_length=500, blank=True, null=True)
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение Головной убор")
        verbose_name_plural = _("Изображения Головные уборы")
        ordering = ["sort_order", "created_at"]

class HeadwearVariant(models.Model):
    product = models.ForeignKey(HeadwearProduct, on_delete=models.CASCADE, related_name="variants", verbose_name=_("Головной убор (родитель)"))
    name = models.CharField(_("Название варианта"), max_length=500, blank=True)
    name_en = models.CharField(_("Название (англ.)"), max_length=500, blank=True)
    slug = models.SlugField(_("Slug варианта"), max_length=600, unique=True)
    color = models.CharField(_("Цвет"), max_length=50, blank=True)
    size = models.CharField(_("Размер (устарело)"), max_length=50, blank=True)
    sku = models.CharField(_("SKU"), max_length=100, blank=True)
    barcode = models.CharField(_("Штрихкод"), max_length=100, blank=True)
    gtin = models.CharField(_("GTIN"), max_length=100, blank=True)
    mpn = models.CharField(_("MPN"), max_length=100, blank=True)
    price = models.DecimalField(_("Цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    currency = models.CharField(_("Валюта"), max_length=5, choices=CURRENCY_CHOICES, default="RUB")
    old_price = models.DecimalField(_("Старая цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    is_available = models.BooleanField(_("В наличии"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Количество на складе"), null=True, blank=True)
    main_image = models.URLField(_("Главное изображение варианта"), blank=True, max_length=2000)
    main_image_file = models.ImageField(_("Главное изображение варианта (файл)"), upload_to=get_domain_variant_main_upload_path, max_length=500, blank=True, null=True)
    external_id = models.CharField(_("Внешний ID"), max_length=500, blank=True)
    external_url = models.URLField(_("Внешняя ссылка"), blank=True, max_length=2000)
    external_data = models.JSONField(_("Внешние данные"), default=dict, blank=True)
    is_active = models.BooleanField(_("Активен"), default=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Вариант: Головной убор")
        verbose_name_plural = _("Варианты: Головные уборы")
        ordering = ["product", "sort_order", "-created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
            models.Index(fields=["slug"]),
            models.Index(fields=["is_active", "is_available"]),
        ]

    def __str__(self):
        base = self.name or self.product.name
        attrs = f"{self.color or ''} {self.size or ''}".strip()
        return f"{base} ({attrs})" if attrs else base

    def save(self, *args, **kwargs):
        if not self.slug:
            base_name = self.name or self.product.name
            composed = f"{base_name}-{self.color or ''}-{self.size or ''}".strip()
            base_slug = (slugify(composed)[:580] or slugify(base_name)[:580]).strip('-')
            if not base_slug:
                base_slug = f"v-{uuid.uuid4().hex[:12]}"
            slug = base_slug
            i = 2
            while self.__class__.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                suffix = f"-{i}"
                slug = f"{base_slug[:580 - len(suffix)]}{suffix}"
                i += 1
            self.slug = slug
        super().save(*args, **kwargs)

class HeadwearVariantSize(models.Model):
    variant = models.ForeignKey(HeadwearVariant, on_delete=models.CASCADE, related_name="sizes", verbose_name=_("Вариант"))
    size = models.CharField(_("Размер"), max_length=50, blank=True)
    is_available = models.BooleanField(_("Доступен"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Остаток"), null=True, blank=True)
    gtin = models.CharField(
        _("GTIN размера"),
        max_length=14,
        blank=True,
        help_text=_("Штрихкод производителя (EAN/UPC), дополненный нулями до 14 цифр. По нему находим тот же товар у другого продавца."),
    )
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Размер варианта: Головной убор")
        verbose_name_plural = _("Размеры вариантов: Головные уборы")
        ordering = ["variant", "sort_order", "size"]
        # Без db_index: тот поставил бы ещё и ненужный LIKE-индекс varchar_pattern_ops.
        indexes = [models.Index(fields=["gtin"], name="headwear_vsize_gtin_idx")]

class HeadwearVariantImage(models.Model):
    variant = models.ForeignKey(HeadwearVariant, on_delete=models.CASCADE, related_name="images", verbose_name=_("Вариант"))
    image_url = models.URLField(_("URL изображения"), max_length=2000, blank=True)
    image_file = models.ImageField(_("Изображение (файл)"), upload_to=get_domain_variant_gallery_upload_path, max_length=500, blank=True, null=True)
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение варианта: Головной убор")
        verbose_name_plural = _("Изображения вариантов: Головные уборы")
        ordering = ["sort_order", "created_at"]

# ============================================================================
# ДОМЕН Underwear
# ============================================================================

class UnderwearProduct(AbstractDomainProduct):
    """Нижнее бельё (товар)."""
    _domain_product_type = "underwear"
    base_product = models.OneToOneField(Product, on_delete=models.SET_NULL, null=True, blank=True, related_name="underwear_item", verbose_name=_("Базовый товар (shadow)"))
    size = models.CharField(_("Размер"), max_length=20, blank=True)
    color = models.CharField(_("Цвет"), max_length=50, blank=True)
    video_url = models.URLField(_("URL видео"), max_length=2000, blank=True)
    main_video_file = models.FileField(_("Главное видео (файл)"), upload_to=get_domain_main_upload_path, max_length=500, blank=True, null=True)

    class Meta:
        verbose_name = _("Нижнее бельё (товар)")
        verbose_name_plural = _("Товары — Нижнее бельё")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()

class UnderwearProductSize(models.Model):
    product = models.ForeignKey(UnderwearProduct, on_delete=models.CASCADE, related_name="sizes", verbose_name=_("Нижнее бельё (товар)"))
    size = models.CharField(_("Размер"), max_length=50, blank=True)
    is_available = models.BooleanField(_("Доступен"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Остаток"), null=True, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Размер товара: Нижнее бельё (товар)")
        verbose_name_plural = _("Размеры: Нижнее бельё")
        ordering = ["product", "sort_order", "size"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
            models.Index(fields=["product", "size"]),
        ]

class UnderwearProductTranslation(SeoTranslationMixin, models.Model):
    product = models.ForeignKey(UnderwearProduct, on_delete=models.CASCADE, related_name='translations', verbose_name=_("Нижнее бельё (товар)"))
    locale = models.CharField(_("Язык"), max_length=10, choices=[('ru', _('Русский')), ('en', _('Английский'))], default='ru', db_index=True)
    name = models.CharField(_("Название"), max_length=500, blank=True)
    description = models.TextField(_("Описание"), blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name = _("Перевод: Нижнее бельё (товар)")
        verbose_name_plural = _("Переводы: Нижнее бельё")
        unique_together = [['product', 'locale']]
        ordering = ['product', 'locale']

class UnderwearProductImage(models.Model):
    product = models.ForeignKey(UnderwearProduct, on_delete=models.CASCADE, related_name="images", verbose_name=_("Нижнее бельё (товар)"))
    image_url = models.URLField(_("URL изображения"), max_length=2000, blank=True)
    image_file = models.ImageField(_("Изображение (файл)"), upload_to=get_domain_gallery_upload_path, max_length=500, blank=True, null=True)
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение Нижнее бельё (товар)")
        verbose_name_plural = _("Изображения Нижнее бельё")
        ordering = ["sort_order", "created_at"]

class UnderwearVariant(models.Model):
    product = models.ForeignKey(UnderwearProduct, on_delete=models.CASCADE, related_name="variants", verbose_name=_("Нижнее бельё (товар) (родитель)"))
    name = models.CharField(_("Название варианта"), max_length=500, blank=True)
    name_en = models.CharField(_("Название (англ.)"), max_length=500, blank=True)
    slug = models.SlugField(_("Slug варианта"), max_length=600, unique=True)
    color = models.CharField(_("Цвет"), max_length=50, blank=True)
    size = models.CharField(_("Размер (устарело)"), max_length=50, blank=True)
    sku = models.CharField(_("SKU"), max_length=100, blank=True)
    barcode = models.CharField(_("Штрихкод"), max_length=100, blank=True)
    gtin = models.CharField(_("GTIN"), max_length=100, blank=True)
    mpn = models.CharField(_("MPN"), max_length=100, blank=True)
    price = models.DecimalField(_("Цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    currency = models.CharField(_("Валюта"), max_length=5, choices=CURRENCY_CHOICES, default="RUB")
    old_price = models.DecimalField(_("Старая цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    is_available = models.BooleanField(_("В наличии"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Количество на складе"), null=True, blank=True)
    main_image = models.URLField(_("Главное изображение варианта"), blank=True, max_length=2000)
    main_image_file = models.ImageField(_("Главное изображение варианта (файл)"), upload_to=get_domain_variant_main_upload_path, max_length=500, blank=True, null=True)
    external_id = models.CharField(_("Внешний ID"), max_length=500, blank=True)
    external_url = models.URLField(_("Внешняя ссылка"), blank=True, max_length=2000)
    external_data = models.JSONField(_("Внешние данные"), default=dict, blank=True)
    is_active = models.BooleanField(_("Активен"), default=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Вариант: Нижнее бельё (товар)")
        verbose_name_plural = _("Варианты: Нижнее бельё")
        ordering = ["product", "sort_order", "-created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
            models.Index(fields=["slug"]),
            models.Index(fields=["is_active", "is_available"]),
        ]

    def __str__(self):
        base = self.name or self.product.name
        attrs = f"{self.color or ''} {self.size or ''}".strip()
        return f"{base} ({attrs})" if attrs else base

    def save(self, *args, **kwargs):
        if not self.slug:
            base_name = self.name or self.product.name
            composed = f"{base_name}-{self.color or ''}-{self.size or ''}".strip()
            base_slug = (slugify(composed)[:580] or slugify(base_name)[:580]).strip('-')
            if not base_slug:
                base_slug = f"v-{uuid.uuid4().hex[:12]}"
            slug = base_slug
            i = 2
            while self.__class__.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                suffix = f"-{i}"
                slug = f"{base_slug[:580 - len(suffix)]}{suffix}"
                i += 1
            self.slug = slug
        super().save(*args, **kwargs)

class UnderwearVariantSize(models.Model):
    variant = models.ForeignKey(UnderwearVariant, on_delete=models.CASCADE, related_name="sizes", verbose_name=_("Вариант"))
    size = models.CharField(_("Размер"), max_length=50, blank=True)
    is_available = models.BooleanField(_("Доступен"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Остаток"), null=True, blank=True)
    gtin = models.CharField(
        _("GTIN размера"),
        max_length=14,
        blank=True,
        help_text=_("Штрихкод производителя (EAN/UPC), дополненный нулями до 14 цифр. По нему находим тот же товар у другого продавца."),
    )
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Размер варианта: Нижнее бельё (товар)")
        verbose_name_plural = _("Размеры вариантов: Нижнее бельё")
        ordering = ["variant", "sort_order", "size"]
        # Без db_index: тот поставил бы ещё и ненужный LIKE-индекс varchar_pattern_ops.
        indexes = [models.Index(fields=["gtin"], name="underwear_vsize_gtin_idx")]

class UnderwearVariantImage(models.Model):
    variant = models.ForeignKey(UnderwearVariant, on_delete=models.CASCADE, related_name="images", verbose_name=_("Вариант"))
    image_url = models.URLField(_("URL изображения"), max_length=2000, blank=True)
    image_file = models.ImageField(_("Изображение (файл)"), upload_to=get_domain_variant_gallery_upload_path, max_length=500, blank=True, null=True)
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение варианта: Нижнее бельё (товар)")
        verbose_name_plural = _("Изображения вариантов: Нижнее бельё")
        ordering = ["sort_order", "created_at"]

# ============================================================================
# ДОМЕН IslamicClothing
# ============================================================================

class IslamicClothingProduct(AbstractDomainProduct):
    """Исламская одежда."""
    _domain_product_type = "islamic_clothing"
    base_product = models.OneToOneField(Product, on_delete=models.SET_NULL, null=True, blank=True, related_name="islamic_clothing_item", verbose_name=_("Базовый товар (shadow)"))
    size = models.CharField(_("Размер"), max_length=20, blank=True)
    color = models.CharField(_("Цвет"), max_length=50, blank=True)
    video_url = models.URLField(_("URL видео"), max_length=2000, blank=True)
    main_video_file = models.FileField(_("Главное видео (файл)"), upload_to=get_domain_main_upload_path, max_length=500, blank=True, null=True)

    class Meta:
        verbose_name = _("Исламская одежда")
        verbose_name_plural = _("Товары — Исламская одежда")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["external_id"]),
            models.Index(fields=["is_active", "is_available"]),
            models.Index(fields=["category", "brand"]),
            models.Index(fields=["price"]),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self._sync_to_base_product()

class IslamicClothingProductSize(models.Model):
    product = models.ForeignKey(IslamicClothingProduct, on_delete=models.CASCADE, related_name="sizes", verbose_name=_("Исламская одежда"))
    size = models.CharField(_("Размер"), max_length=50, blank=True)
    is_available = models.BooleanField(_("Доступен"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Остаток"), null=True, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Размер товара: Исламская одежда")
        verbose_name_plural = _("Размеры: Исламская одежда")
        ordering = ["product", "sort_order", "size"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
            models.Index(fields=["product", "size"]),
        ]

class IslamicClothingProductTranslation(SeoTranslationMixin, models.Model):
    product = models.ForeignKey(IslamicClothingProduct, on_delete=models.CASCADE, related_name='translations', verbose_name=_("Исламская одежда"))
    locale = models.CharField(_("Язык"), max_length=10, choices=[('ru', _('Русский')), ('en', _('Английский'))], default='ru', db_index=True)
    name = models.CharField(_("Название"), max_length=500, blank=True)
    description = models.TextField(_("Описание"), blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name = _("Перевод: Исламская одежда")
        verbose_name_plural = _("Переводы: Исламская одежда")
        unique_together = [['product', 'locale']]
        ordering = ['product', 'locale']

class IslamicClothingProductImage(models.Model):
    product = models.ForeignKey(IslamicClothingProduct, on_delete=models.CASCADE, related_name="images", verbose_name=_("Исламская одежда"))
    image_url = models.URLField(_("URL изображения"), max_length=2000, blank=True)
    image_file = models.ImageField(_("Изображение (файл)"), upload_to=get_domain_gallery_upload_path, max_length=500, blank=True, null=True)
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение Исламская одежда")
        verbose_name_plural = _("Изображения Исламская одежда")
        ordering = ["sort_order", "created_at"]

class IslamicClothingVariant(models.Model):
    product = models.ForeignKey(IslamicClothingProduct, on_delete=models.CASCADE, related_name="variants", verbose_name=_("Исламская одежда (родитель)"))
    name = models.CharField(_("Название варианта"), max_length=500, blank=True)
    name_en = models.CharField(_("Название (англ.)"), max_length=500, blank=True)
    slug = models.SlugField(_("Slug варианта"), max_length=600, unique=True)
    color = models.CharField(_("Цвет"), max_length=50, blank=True)
    size = models.CharField(_("Размер (устарело)"), max_length=50, blank=True)
    sku = models.CharField(_("SKU"), max_length=100, blank=True)
    barcode = models.CharField(_("Штрихкод"), max_length=100, blank=True)
    gtin = models.CharField(_("GTIN"), max_length=100, blank=True)
    mpn = models.CharField(_("MPN"), max_length=100, blank=True)
    price = models.DecimalField(_("Цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    currency = models.CharField(_("Валюта"), max_length=5, choices=CURRENCY_CHOICES, default="RUB")
    old_price = models.DecimalField(_("Старая цена"), max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    is_available = models.BooleanField(_("В наличии"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Количество на складе"), null=True, blank=True)
    main_image = models.URLField(_("Главное изображение варианта"), blank=True, max_length=2000)
    main_image_file = models.ImageField(_("Главное изображение варианта (файл)"), upload_to=get_domain_variant_main_upload_path, max_length=500, blank=True, null=True)
    external_id = models.CharField(_("Внешний ID"), max_length=500, blank=True)
    external_url = models.URLField(_("Внешняя ссылка"), blank=True, max_length=2000)
    external_data = models.JSONField(_("Внешние данные"), default=dict, blank=True)
    is_active = models.BooleanField(_("Активен"), default=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Вариант: Исламская одежда")
        verbose_name_plural = _("Варианты: Исламская одежда")
        ordering = ["product", "sort_order", "-created_at"]
        indexes = [
            models.Index(fields=["product", "sort_order"]),
            models.Index(fields=["slug"]),
            models.Index(fields=["is_active", "is_available"]),
        ]

    def __str__(self):
        base = self.name or self.product.name
        attrs = f"{self.color or ''} {self.size or ''}".strip()
        return f"{base} ({attrs})" if attrs else base

    def save(self, *args, **kwargs):
        if not self.slug:
            base_name = self.name or self.product.name
            composed = f"{base_name}-{self.color or ''}-{self.size or ''}".strip()
            base_slug = (slugify(composed)[:580] or slugify(base_name)[:580]).strip('-')
            if not base_slug:
                base_slug = f"v-{uuid.uuid4().hex[:12]}"
            slug = base_slug
            i = 2
            while self.__class__.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                suffix = f"-{i}"
                slug = f"{base_slug[:580 - len(suffix)]}{suffix}"
                i += 1
            self.slug = slug
        super().save(*args, **kwargs)

class IslamicClothingVariantSize(models.Model):
    variant = models.ForeignKey(IslamicClothingVariant, on_delete=models.CASCADE, related_name="sizes", verbose_name=_("Вариант"))
    size = models.CharField(_("Размер"), max_length=50, blank=True)
    is_available = models.BooleanField(_("Доступен"), default=True)
    stock_quantity = models.PositiveIntegerField(_("Остаток"), null=True, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Размер варианта: Исламская одежда")
        verbose_name_plural = _("Размеры вариантов: Исламская одежда")
        ordering = ["variant", "sort_order", "size"]

class IslamicClothingVariantImage(models.Model):
    variant = models.ForeignKey(IslamicClothingVariant, on_delete=models.CASCADE, related_name="images", verbose_name=_("Вариант"))
    image_url = models.URLField(_("URL изображения"), max_length=2000, blank=True)
    image_file = models.ImageField(_("Изображение (файл)"), upload_to=get_domain_variant_gallery_upload_path, max_length=500, blank=True, null=True)
    alt_text = models.CharField(_("Alt текст"), max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(_("Порядок сортировки"), default=0)
    is_main = models.BooleanField(_("Главное изображение"), default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Изображение варианта: Исламская одежда")
        verbose_name_plural = _("Изображения вариантов: Исламская одежда")
        ordering = ["sort_order", "created_at"]


# Ночная сверка наличия и неактуальные товары: модели в отдельном модуле, регистрируются здесь,
# чтобы обратная связь Product.stale_candidate была известна до первых запросов.
from .models_stock import DeletedProductSlug, ProductDeletionLog, StaleProductCandidate, StockCheckSourceState  # noqa: E402,F401
# IndexNow: что последний раз отправлено поисковикам (docs/INDEXNOW.md).
from .models_indexnow import IndexNowUrlState  # noqa: E402,F401
# Одинаковые товары разных продавцов (FLO ↔ SuperStep): docs/CROSS_SOURCE_DUPLICATES.md.
from .models_duplicates import CrossSourceDuplicate  # noqa: E402,F401
# Подготовленный текст для поиска товаров на сайте: docs/PRODUCT_SEARCH.md.
from .models_search import ProductSearchIndex  # noqa: E402,F401
