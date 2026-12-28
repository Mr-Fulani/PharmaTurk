import uuid
import logging
from decimal import Decimal
from django.db import models
from django.db.models import JSONField
from django.utils.translation import gettext_lazy as _
from django.core.validators import MinValueValidator, MaxValueValidator
from django.core.cache import cache
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType


logger = logging.getLogger(__name__)


# v2: у настроек появилось поле шкалы; запись из кэша старого выпуска его не содержит.
GLOBAL_SETTINGS_CACHE_KEY = "global_currency_settings_v2"
MARKUP_SCALES_CACHE_KEY = "markup_scales_v1"


def _clear_margin_caches():
    """Сразу публикует новую маржу во всех расчётах текущего процесса."""
    cache.delete(GLOBAL_SETTINGS_CACHE_KEY)
    try:
        cache.incr("currency_margin_version")
    except (ValueError, TypeError):
        cache.set("currency_margin_version", 2, timeout=None)
    # Поздний импорт исключает цикл currency_models -> currency_converter.
    from .utils.currency_converter import currency_converter

    currency_converter.clear_margin_cache()


def _clear_usdt_rate_caches():
    """Публикует новую USDT-наценку во всех web/celery процессах."""
    try:
        cache.incr("usdt_rate_version")
    except (ValueError, TypeError):
        cache.set("usdt_rate_version", 2, timeout=None)

    # Текущий процесс тоже не должен ждать истечения локального memo TTL.
    from .utils.currency_service import clear_rate_memo

    clear_rate_memo()


class CurrencyRate(models.Model):
    """Модель для хранения курсов валют"""
    
    CURRENCY_CHOICES = [
        ('TRY', 'Турецкая лира'),
        ('RUB', 'Российский рубль'),
        ('KZT', 'Казахстанский тенге'),
        ('USD', 'Доллар США'),
        ('EUR', 'Евро'),
        ('GBP', 'Британский фунт'),
        ('USDT', 'Tether (USDT)'),
    ]
    
    SOURCE_CHOICES = [
        ('centralbank_rf', 'Центробанк РФ'),
        ('nationalbank_kz', 'Нацбанк Казахстана'),
        ('centralbank_tr', 'Центробанк Турции'),
        ('openexchangerates', 'OpenExchangeRates API'),
        ('manual', 'Ручной ввод'),
    ]
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    from_currency = models.CharField(max_length=4, choices=CURRENCY_CHOICES, verbose_name='Из валюты')
    to_currency = models.CharField(max_length=4, choices=CURRENCY_CHOICES, verbose_name='В валюту')
    rate = models.DecimalField(max_digits=10, decimal_places=6, validators=[MinValueValidator(0)], verbose_name='Курс')
    source = models.CharField(max_length=50, choices=SOURCE_CHOICES, verbose_name='Источник')
    is_active = models.BooleanField(default=True, verbose_name='Активен')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Создано')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')
    
    class Meta:
        unique_together = ['from_currency', 'to_currency']
        ordering = ['-updated_at']
        verbose_name = '💰 Курс валют'
        verbose_name_plural = '💰 Валюты — Курсы валют'
    
    def __str__(self):
        return f"{self.from_currency} → {self.to_currency}: {self.rate}"


class GlobalCurrencySettings(models.Model):
    """
    Глобальные настройки валют и товарной маржи интернет-магазина (Singleton).
    """
    
    default_margin_percentage = models.DecimalField(
        max_digits=5, 
        decimal_places=2, 
        default=Decimal('15.00'),
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        verbose_name='Глобальная товарная маржа (%)',
        help_text=(
            "Используется только если у бренда и категории товара маржа равна 0. "
            "Маржа валютных пар настраивается отдельно."
        )
    )
    
    markup_scale = models.ForeignKey(
        'catalog.MarkupScale',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='+',
        verbose_name='Шкала наценки по цене',
        help_text=(
            "Если выбрана — вместо глобального процента наценка берётся из шкалы по цене источника. "
            "На лекарства и услуги не действует: для них остаётся глобальный процент. "
            "Бренд и категория со своим процентом или шкалой по-прежнему сильнее."
        ),
    )

    usdt_markup_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal('3.00'),
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        verbose_name='Наценка USDT (%)',
        help_text=(
            "Наценка магазина к паритету USDT/USD (1:1). Используется при расчёте любых курсов с USDT; "
            "ручные строки USDT в «Курс валют» для ценообразования не применяются. "
            "Дополнительная маржа — в настройках маржи по парам валют."
        ),
    )

    # Дефолты доставки в USD (в корзине конвертируются в валюту клиента без маржи).
    default_air_shipping_usd = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0'),
        validators=[MinValueValidator(0)],
        verbose_name='Дефолт: авиадоставка (USD)',
        help_text="Пустое поле на товаре/варианте — подставляется это значение. 0 на карточке — явная бесплатная доставка.",
    )
    default_sea_shipping_usd = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0'),
        validators=[MinValueValidator(0)],
        verbose_name='Дефолт: морская доставка (USD)',
        help_text="Аналогично авиадоставке.",
    )
    default_ground_shipping_usd = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0'),
        validators=[MinValueValidator(0)],
        verbose_name='Дефолт: наземная доставка (USD)',
        help_text="Пустое поле на товаре/варианте — подставляется это значение.",
    )
    free_shipping_min_subtotal_usd = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
        verbose_name='Бесплатная доставка от суммы заказа (USD)',
        help_text="Порог по сумме товаров в заказе (субтотал без доставки), в USD. Не путать со стоимостью доставки: при субтотале ≥ порога доставка в API = 0. Пусто — правило отключено.",
    )
    shipping_volumetric_divisor = models.PositiveIntegerField(
        default=5000,
        validators=[MinValueValidator(1)],
        verbose_name='Делитель объёмного веса (см³/кг)',
        help_text='Для весового расчёта: объёмный вес = Д×Ш×В в сантиметрах / делитель.',
    )

    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Создано')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')

    class Meta:
        verbose_name = 'глобальная настройка валют'
        verbose_name_plural = '🌐 Настройки: Валюты и товарная маржа'

    def __str__(self):
        return f"Глобальные настройки (Товарная маржа: {self.default_margin_percentage}%, USDT наценка: {self.usdt_markup_percentage}%)"
        
    def save(self, *args, **kwargs):
        """Гарантирует существование только одной записи (Singleton) и очищает кэш при сохранении."""
        previous_usdt_markup = (
            type(self).objects.filter(pk=1)
            .values_list("usdt_markup_percentage", flat=True)
            .first()
        )
        update_fields = kwargs.get("update_fields")
        updates_usdt_markup = (
            update_fields is None or "usdt_markup_percentage" in update_fields
        )
        self.pk = 1
        super().save(*args, **kwargs)
        _clear_margin_caches()
        usdt_markup_changed = (
            updates_usdt_markup
            and previous_usdt_markup is not None
            and previous_usdt_markup != self.usdt_markup_percentage
        )
        if usdt_markup_changed:
            _clear_usdt_rate_caches()
            self._schedule_usdt_snapshot_refresh()

    def delete(self, *args, **kwargs):
        """Предотвращает удаление единственной записи."""
        pass

    @staticmethod
    def _schedule_usdt_snapshot_refresh():
        """После commit обновляет все сохранённые цены, затронутые USDT."""
        from django.db import transaction

        def enqueue():
            try:
                from .tasks import refresh_usdt_price_snapshots_task

                refresh_usdt_price_snapshots_task.delay()
            except Exception:
                logger.exception("Failed to enqueue USDT price snapshot refresh")

        transaction.on_commit(enqueue, robust=True)

    @classmethod
    def load(cls):
        """
        Загружает настройки из кэша. Если в кэше нет — берет из БД (или создает дефолтные).
        """
        if obj := cache.get(GLOBAL_SETTINGS_CACHE_KEY):
            return obj
            
        obj, created = cls.objects.get_or_create(pk=1)
        cache.set(GLOBAL_SETTINGS_CACHE_KEY, obj, timeout=60 * 60 * 24)  # Кэшируем на сутки
        return obj


class GlobalShippingSettings(GlobalCurrencySettings):
    """Отдельный раздел админки доставки, использующий ту же singleton-запись."""

    class Meta:
        proxy = True
        verbose_name = 'глобальная настройка доставки'
        verbose_name_plural = '🚚 Настройки: Доставка'


class MarginSettings(models.Model):
    """Модель для хранения настроек маржи"""
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    currency_pair = models.CharField(
        max_length=10, 
        verbose_name='Пара валют',
        help_text="Формат: ИЗ-В (например, TRY-RUB)"
    )
    margin_percentage = models.DecimalField(
        max_digits=5, 
        decimal_places=2, 
        validators=[
            MinValueValidator(0),
            MaxValueValidator(100)
        ],
        verbose_name='Маржа (%)',
        help_text="Процент маржи (например, 15 для 15%)"
    )
    is_active = models.BooleanField(default=True, verbose_name='Активна')
    description = models.TextField(blank=True, verbose_name='Описание', help_text="Описание настройки маржи")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Создано')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')
    
    class Meta:
        unique_together = ['currency_pair']
        ordering = ['currency_pair']
        verbose_name = '💰 Настройка маржи'
        verbose_name_plural = '💰 Валюты — Настройки маржи'
    
    def __str__(self):
        return f"{self.currency_pair}: {self.margin_percentage}%"

    def save(self, *args, **kwargs):
        self.currency_pair = (self.currency_pair or "").strip().upper()
        super().save(*args, **kwargs)
        _clear_margin_caches()
        self._schedule_snapshot_refresh()

    def delete(self, *args, **kwargs):
        result = super().delete(*args, **kwargs)
        _clear_margin_caches()
        self._schedule_snapshot_refresh()
        return result

    @staticmethod
    def _schedule_snapshot_refresh():
        """После commit ставит тяжёлый пересчёт в Celery, не задерживая admin POST."""
        from django.db import transaction

        def enqueue():
            try:
                from .tasks import refresh_currency_margin_snapshots_task

                refresh_currency_margin_snapshots_task.delay()
            except Exception:
                logger.exception("Failed to enqueue currency margin snapshot refresh")

        transaction.on_commit(enqueue, robust=True)


class ProductPrice(models.Model):
    """Модель для хранения цен товара с конвертацией во все валюты"""
    
    CURRENCY_CHOICES = [
        ('TRY', 'Турецкая лира'),
        ('RUB', 'Российский рубль'),
        ('KZT', 'Казахстанский тенге'),
        ('USD', 'Доллар США'),
        ('EUR', 'Евро'),
        ('GBP', 'Британский фунт'),
        ('USDT', 'Tether (USDT)'),
    ]
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    product = models.OneToOneField(
        'catalog.Product', 
        on_delete=models.CASCADE, 
        related_name='price_info',
        verbose_name='Товар'
    )
    
    # Базовая цена товара
    base_currency = models.CharField(max_length=4, choices=CURRENCY_CHOICES, default='TRY', verbose_name='Базовая валюта')
    base_price = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        default=0,
        verbose_name='Базовая цена',
        help_text="Цена в исходной валюте"
    )
    
    # Цены в разных валютах
    rub_price = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в RUB',
        help_text="Конвертированная цена в рублях"
    )
    rub_price_with_margin = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в RUB с маржой'
    )
    
    usd_price = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в USD',
        help_text="Конвертированная цена в долларах"
    )
    usd_price_with_margin = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в USD с маржой'
    )
    
    kzt_price = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в KZT',
        help_text="Конвертированная цена в тенге"
    )
    kzt_price_with_margin = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в KZT с маржой'
    )
    
    eur_price = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в EUR',
        help_text="Конвертированная цена в евро"
    )
    eur_price_with_margin = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в EUR с маржой'
    )
    
    try_price = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в TRY',
        help_text="Конвертированная цена в турецких лирах"
    )
    try_price_with_margin = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в TRY с маржой'
    )
    
    usdt_price = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в USDT',
        help_text="Конвертированная цена в USDT"
    )
    usdt_price_with_margin = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в USDT с маржой'
    )
    
    # Будущие поля для доставки
    air_shipping_cost = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Стоимость авиадоставки',
        help_text="Фиксированная стоимость за единицу в USD; перекрывает категорию и глобальный тариф"
    )
    sea_shipping_cost = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Стоимость морской доставки',
        help_text="Фиксированная стоимость за единицу в USD; перекрывает категорию и глобальный тариф"
    )
    ground_shipping_cost = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Стоимость наземной доставки',
        help_text="Фиксированная стоимость за единицу в USD; перекрывает категорию и глобальный тариф"
    )
    
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Создано')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')
    
    class Meta:
        verbose_name = '💰 Цены товара'
        verbose_name_plural = '💰 Валюты — Цены товаров'
    
    def __str__(self):
        return f"{self.product.name} - {self.base_price} {self.base_currency}"


class CurrencyUpdateLog(models.Model):
    """Лог обновления курсов валют"""
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source = models.CharField(max_length=50, verbose_name='Источник')
    success = models.BooleanField(default=True, verbose_name='Успешно')
    rates_updated = models.PositiveIntegerField(default=0, verbose_name='Обновлено курсов')
    error_message = models.TextField(blank=True, verbose_name='Ошибка')
    execution_time_seconds = models.FloatField(null=True, blank=True, verbose_name='Время выполнения (сек)')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Создано')
    
    class Meta:
        ordering = ['-created_at']
        verbose_name = '💰 Лог обновления курсов'
        verbose_name_plural = '💰 Валюты — Логи обновления курсов'
    
    def __str__(self):
        status = "Success" if self.success else "Failed"
        return f"{self.source} - {status} - {self.created_at.strftime('%Y-%m-%d %H:%M')}"


class ProductVariantPrice(models.Model):
    """Модель для хранения цен вариантов товаров с конвертацией во все валюты"""
    
    CURRENCY_CHOICES = [
        ('TRY', 'Турецкая лира'),
        ('RUB', 'Российский рубль'),
        ('KZT', 'Казахстанский тенге'),
        ('USD', 'Доллар США'),
        ('EUR', 'Евро'),
        ('GBP', 'Британский фунт'),
        ('USDT', 'Tether (USDT)'),
    ]
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    
    # Полиморфная связь с вариантами разных типов
    content_type = models.ForeignKey('contenttypes.ContentType', on_delete=models.CASCADE, verbose_name='Тип варианта')
    object_id = models.UUIDField(verbose_name='ID варианта')
    variant = GenericForeignKey('content_type', 'object_id')
    
    # Базовая цена варианта
    base_currency = models.CharField(max_length=4, choices=CURRENCY_CHOICES, default='TRY', verbose_name='Базовая валюта')
    base_price = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        default=0,
        verbose_name='Базовая цена',
        help_text="Цена в исходной валюте"
    )
    
    # Цены в разных валютах
    rub_price = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в RUB',
        help_text="Конвертированная цена в рублях"
    )
    rub_price_with_margin = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в RUB с маржой'
    )
    
    usd_price = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в USD',
        help_text="Конвертированная цена в долларах"
    )
    usd_price_with_margin = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в USD с маржой'
    )
    
    kzt_price = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в KZT',
        help_text="Конвертированная цена в тенге"
    )
    kzt_price_with_margin = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в KZT с маржой'
    )
    
    eur_price = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в EUR',
        help_text="Конвертированная цена в евро"
    )
    eur_price_with_margin = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в EUR с маржой'
    )
    
    try_price = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в TRY',
        help_text="Конвертированная цена в турецких лирах"
    )
    try_price_with_margin = models.DecimalField(
        max_digits=12, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в TRY с маржой'
    )
    
    usdt_price = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в USDT',
        help_text="Конвертированная цена в USDT"
    )
    usdt_price_with_margin = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в USDT с маржой'
    )
    
    # Стоимость доставки для варианта
    air_shipping_cost = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Стоимость авиадоставки',
        help_text="Фиксированная стоимость за единицу в USD; перекрывает категорию и глобальный тариф"
    )
    sea_shipping_cost = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Стоимость морской доставки',
        help_text="Фиксированная стоимость за единицу в USD; перекрывает категорию и глобальный тариф"
    )
    ground_shipping_cost = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Стоимость наземной доставки',
        help_text="Фиксированная стоимость за единицу в USD; перекрывает категорию и глобальный тариф"
    )
    
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Создано')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')
    
    class Meta:
        verbose_name = '💰 Цены варианта товара'
        verbose_name_plural = '💰 Валюты — Цены вариантов товаров'
        unique_together = ['content_type', 'object_id']
        indexes = [
            models.Index(fields=['content_type', 'object_id']),
        ]
    
    def __str__(self):
        try:
            return f"{self.variant} - {self.base_price} {self.base_currency}"
        except:
            return f"Вариант {self.object_id} - {self.base_price} {self.base_currency}"


class ServicePrice(models.Model):
    """Модель для хранения цен услуги с конвертацией во все валюты"""

    CURRENCY_CHOICES = [
        ('TRY', 'Турецкая лира'),
        ('RUB', 'Российский рубль'),
        ('KZT', 'Казахстанский тенге'),
        ('USD', 'Доллар США'),
        ('EUR', 'Евро'),
        ('GBP', 'Британский фунт'),
        ('USDT', 'Tether (USDT)'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    service = models.OneToOneField(
        'catalog.Service',
        on_delete=models.CASCADE,
        related_name='price_info',
        verbose_name='Услуга'
    )

    # Базовая цена услуги
    base_currency = models.CharField(max_length=4, choices=CURRENCY_CHOICES, default='TRY', verbose_name='Базовая валюта')
    base_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        default=0,
        verbose_name='Базовая цена',
        help_text="Цена в исходной валюте"
    )

    # Цены в разных валютах
    rub_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в RUB',
        help_text="Конвертированная цена в рублях"
    )
    rub_price_with_margin = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в RUB с маржой'
    )

    usd_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в USD',
        help_text="Конвертированная цена в долларах"
    )
    usd_price_with_margin = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в USD с маржой'
    )

    kzt_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в KZT',
        help_text="Конвертированная цена в тенге"
    )
    kzt_price_with_margin = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в KZT с маржой'
    )

    eur_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в EUR',
        help_text="Конвертированная цена в евро"
    )
    eur_price_with_margin = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в EUR с маржой'
    )

    try_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в TRY',
        help_text="Конвертированная цена в турецких лирах"
    )
    try_price_with_margin = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в TRY с маржой'
    )

    usdt_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в USDT',
        help_text="Конвертированная цена в USDT"
    )
    usdt_price_with_margin = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True, blank=True,
        verbose_name='Цена в USDT с маржой'
    )

    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Создано')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')

    class Meta:
        verbose_name = '💰 Цены услуги'
        verbose_name_plural = '💰 Валюты — Цены услуг'

    def __str__(self):
        return f"{self.service.name} - {self.base_price} {self.base_currency}"


class MarkupScale(models.Model):
    """Шкала товарной наценки: процент зависит от цены источника в лирах."""

    name = models.CharField(max_length=100, unique=True, verbose_name='Название')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Создано')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')

    class Meta:
        ordering = ['name']
        verbose_name = '💰 Шкала наценки'
        verbose_name_plural = '💰 Наценки — Шкалы по цене'

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        cache.delete(MARKUP_SCALES_CACHE_KEY)

    def delete(self, *args, **kwargs):
        result = super().delete(*args, **kwargs)
        cache.delete(MARKUP_SCALES_CACHE_KEY)
        return result

    def step_pairs(self):
        """Ступени как пары (от, процент) для apps.catalog.utils.markup_scale."""
        return [(step.price_from, step.percent) for step in self.steps.all()]


class MarkupScaleStep(models.Model):
    """Ступень шкалы: с какой цены источника в лирах действует процент."""

    scale = models.ForeignKey(
        MarkupScale, on_delete=models.CASCADE, related_name='steps', verbose_name='Шкала'
    )
    price_from = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        verbose_name='От, лир',
        help_text="Цена источника в лирах до наценок. Первая ступень начинается с 0.",
    )
    percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        validators=[MinValueValidator(0), MaxValueValidator(500)],
        verbose_name='Наценка, %',
    )

    class Meta:
        ordering = ['price_from']
        unique_together = ['scale', 'price_from']
        verbose_name = 'ступень шкалы'
        verbose_name_plural = 'ступени шкалы'

    def __str__(self):
        return f"от {self.price_from} лир — {self.percent}%"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        cache.delete(MARKUP_SCALES_CACHE_KEY)

    def delete(self, *args, **kwargs):
        result = super().delete(*args, **kwargs)
        cache.delete(MARKUP_SCALES_CACHE_KEY)
        return result


def load_markup_scales():
    """Все шкалы: {id: (название, ((от, процент), ...))}. Кэш сбрасывается при любой правке."""
    scales = cache.get(MARKUP_SCALES_CACHE_KEY)
    if scales is None:
        scales = {}
        for scale in MarkupScale.objects.prefetch_related('steps'):
            scales[scale.pk] = (scale.name, tuple(scale.step_pairs()))
        cache.set(MARKUP_SCALES_CACHE_KEY, scales, timeout=60 * 60 * 24)
    return scales
