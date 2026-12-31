import logging
import uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _
from django.core.validators import MinValueValidator
from django.utils import timezone

from apps.users.models import User, UserAddress
from apps.catalog.models import Product
from apps.catalog.utils.currency_converter import currency_converter

logger = logging.getLogger(__name__)


class PromoCode(models.Model):
    """Промокод для скидок."""
    class DiscountType(models.TextChoices):
        PERCENT = "percent", _("Процент")
        FIXED = "fixed", _("Фиксированная сумма")

    code = models.CharField(_("Код"), max_length=50, unique=True, db_index=True)
    description = models.TextField(_("Описание"), blank=True)
    discount_type = models.CharField(_("Тип скидки"), max_length=10, choices=DiscountType.choices, default=DiscountType.PERCENT)
    discount_value = models.DecimalField(_("Значение скидки"), max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    min_amount = models.DecimalField(_("Минимальная сумма заказа (RUB)"), max_digits=12, decimal_places=2, default=0, validators=[MinValueValidator(0)])
    max_discount = models.DecimalField(_("Максимальная скидка (RUB)"), max_digits=12, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    max_uses = models.PositiveIntegerField(_("Максимальное количество использований"), null=True, blank=True)
    used_count = models.PositiveIntegerField(_("Количество использований"), default=0)
    valid_from = models.DateTimeField(_("Действителен с"), default=timezone.now)
    valid_to = models.DateTimeField(_("Действителен до"), null=True, blank=True)
    is_active = models.BooleanField(_("Активен"), default=True)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("🛒 Промокод")
        verbose_name_plural = _("🛒 Заказы — Промокоды")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.code} ({self.discount_value}{'%' if self.discount_type == 'percent' else ''})"

    @property
    def base_currency(self) -> str:
        return 'RUB'

    def _convert_money(self, amount, to_currency: str):
        to_currency = (to_currency or self.base_currency).upper()
        if to_currency == self.base_currency:
            return amount
        _orig, converted, _with_margin = currency_converter.convert_price(
            amount=amount,
            from_currency=self.base_currency,
            to_currency=to_currency,
            apply_margin=False,
        )
        return converted

    def get_min_amount(self, currency: str = None):
        return self._convert_money(self.min_amount, currency or self.base_currency)

    def get_max_discount(self, currency: str = None):
        if self.max_discount is None:
            return None
        return self._convert_money(self.max_discount, currency or self.base_currency)

    def get_fixed_discount_value(self, currency: str = None):
        if self.discount_type != self.DiscountType.FIXED:
            return None
        return self._convert_money(self.discount_value, currency or self.base_currency)

    def is_valid(self, user=None, cart_total=0, cart_currency: str = None):
        """Проверка валидности промокода."""
        if not self.is_active:
            return False, _("Промокод неактивен")
        
        if self.valid_to and timezone.now() > self.valid_to:
            return False, _("Промокод истёк")
        
        if timezone.now() < self.valid_from:
            return False, _("Промокод ещё не действителен")
        
        if self.max_uses and self.used_count >= self.max_uses:
            return False, _("Промокод исчерпан")
        
        cart_currency = (cart_currency or self.base_currency).upper()
        min_amount_in_cart_currency = self.get_min_amount(cart_currency)
        if cart_total < float(min_amount_in_cart_currency):
            return False, _("Минимальная сумма заказа не достигнута")
        
        return True, None

    def calculate_discount(self, amount, currency: str = None):
        """Рассчитать размер скидки для указанной суммы."""
        currency = (currency or self.base_currency).upper()

        try:
            amount_dec = Decimal(str(amount))
        except (InvalidOperation, TypeError, ValueError):
            logger.warning("Promo code %s: invalid amount %r, using 0", self.pk, amount)
            amount_dec = Decimal('0')

        if self.discount_type == self.DiscountType.PERCENT:
            percent = (self.discount_value or Decimal('0')) / Decimal('100')
            discount = amount_dec * percent
            max_discount = self.get_max_discount(currency)
            if max_discount is not None:
                discount = min(discount, Decimal(str(max_discount)))
            return float(discount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))

        fixed_value = self.get_fixed_discount_value(currency)
        if fixed_value is None:
            fixed_value = self.discount_value
        try:
            fixed_dec = Decimal(str(fixed_value))
        except (InvalidOperation, TypeError, ValueError):
            logger.warning("Promo code %s: invalid fixed value %r, using 0", self.pk, fixed_value)
            fixed_dec = Decimal('0')

        discount = min(fixed_dec, amount_dec)
        max_discount = self.get_max_discount(currency)
        if max_discount is not None:
            discount = min(discount, Decimal(str(max_discount)))
        return float(discount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def _source_price(prices, product):
    """(цена источника, валюта) позиции — от неё выбирается ступень шкалы наценки."""
    for currency, data in (prices or {}).items():
        if data.get('is_base_price'):
            amount = data.get('original_price')
            if amount is None:
                amount = data.get('converted_price')
            if amount is not None:
                return amount, currency
    return getattr(product, 'price', None), getattr(product, 'currency', None)


def _live_price(prices, product, currency):
    """Цена в валюте покупателя, для которой нет сохранённой цены (фунт): от цены источника."""
    try:
        amount, source_currency = _source_price(prices, product)
        _, _, price_with_margin = currency_converter.convert_price(
            Decimal(str(amount)), source_currency, currency, apply_margin=True
        )
        return price_with_margin
    except Exception:
        return None


class Cart(models.Model):
    """Корзина товаров пользователя или гостя."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name="carts", verbose_name=_("Пользователь"))
    session_key = models.CharField(_("Ключ сессии"), max_length=64, blank=True, db_index=True)
    currency = models.CharField(_("Валюта"), max_length=10, default="USD")
    promo_code = models.ForeignKey(PromoCode, on_delete=models.SET_NULL, null=True, blank=True, related_name="carts", verbose_name=_("Промокод"))
    # Последнее напоминание о брошенной заявке. Круг напоминаний — пока корзина не менялась
    # после reminder_sent_at; reminder_count — сколько напоминаний ушло в этом круге.
    reminder_sent_at = models.DateTimeField(_("Напоминание отправлено"), null=True, blank=True)
    reminder_count = models.PositiveSmallIntegerField(_("Напоминаний в текущем круге"), default=0)
    # Язык сайта при последнем добавлении товара: на нём пишем напоминание (User.language сайт не обновляет)
    locale = models.CharField(_("Язык сайта"), max_length=8, blank=True)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("🛒 Корзина")
        verbose_name_plural = _("🛒 Заказы — Корзины")
        indexes = [
            models.Index(fields=["user", "session_key"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=~(models.Q(user__isnull=True) & models.Q(session_key="")),
                name="cart_user_or_session",
            ),
            models.UniqueConstraint(
                fields=["user"],
                condition=models.Q(user__isnull=False),
                name="unique_cart_per_user",
            ),
            models.UniqueConstraint(
                fields=["session_key"],
                condition=models.Q(user__isnull=True),
                name="unique_anonymous_cart_session",
            ),
        ]

    def __str__(self) -> str:
        return f"Корзина {self.user_id or self.session_key}"

    @property
    def items_count(self) -> int:
        return sum(item.quantity for item in self.items.all())

    @property
    def total_amount(self):
        """Рассчитать общую сумму корзины в предпочитаемой валюте."""
        # Получаем предпочитаемую валюту (по умолчанию RUB)
        preferred_currency = (self.currency or 'RUB').upper()
        
        # Суммируем цены в предпочитаемой валюте
        total = 0
        for item in self.items.all():
            if not item.is_payable:
                continue
            try:
                needs_product_markup = True
                prices = item.product.get_all_prices()
                if prices and preferred_currency in prices:
                    price = prices[preferred_currency].get('price_with_margin', 0)
                elif prices and (live_price := _live_price(prices, item.product, preferred_currency)) is not None:
                    price = live_price
                elif prices:
                    # Если предпочитаемой валюты нет, используем базовую
                    for currency, data in prices.items():
                        if data.get('is_base_price'):
                            price = data.get('price_with_margin', 0)
                            break
                    else:
                        # Если базовой нет, берем первую
                        first_currency = list(prices.keys())[0]
                        price = prices[first_currency].get('price_with_margin', 0)
                else:
                    # Fallback к старому полю
                    price = item.price
                    needs_product_markup = False
                
                from apps.catalog.utils.product_markup import apply_product_markup
                public_price = (
                    apply_product_markup(price, item.product, lambda: _source_price(prices, item.product))
                    if needs_product_markup else price
                )
                total += public_price * item.quantity
            except Exception as exc:
                # Fallback к старому полю
                logger.warning(
                    "Cart %s item %s: saved price used: %s: %s",
                    self.pk, item.pk, type(exc).__name__, exc,
                )
                total += item.price * item.quantity
        
        return round(total, 2)
    
    @property
    def discount_amount(self):
        """Рассчитать скидку по промокоду."""
        if not self.promo_code:
            return 0
        cart_currency = (self.currency or 'RUB').upper()
        is_valid, error = self.promo_code.is_valid(cart_total=self.total_amount, cart_currency=cart_currency)
        if not is_valid:
            return 0
        return self.promo_code.calculate_discount(self.total_amount, currency=cart_currency)
    
    @property
    def final_amount(self):
        """Итоговая сумма с учётом скидки."""
        return round(self.total_amount - self.discount_amount, 2)


class CartItem(models.Model):
    """Позиция в корзине."""

    class VerificationStatus(models.TextChoices):
        NOT_CHECKED = "not_checked", _("Не проверено")
        PENDING_CONFIRMATION = (
            "pending_confirmation",
            _("Ожидает подтверждения поставщика"),
        )
        VERIFIED = "verified", _("Проверено")
        BLOCKED = "blocked", _("Покупка заблокирована")
        RETRYABLE_ERROR = "retryable_error", _("Источник временно недоступен")
        UNSUPPORTED = "unsupported", _("Проверка не поддерживается")

    class VerificationIssue(models.TextChoices):
        SUPPLIER_CONFIRMATION_REQUIRED = (
            "supplier_confirmation_required",
            _("Наличие и итоговая цена ожидают подтверждения поставщика"),
        )
        SOURCE_OUT_OF_STOCK = "source_out_of_stock", _("Нет в наличии у поставщика")
        SOURCE_QUANTITY_CHANGED = (
            "source_quantity_changed",
            _("Доступное количество изменилось"),
        )
        SOURCE_PRICE_CHANGED = "source_price_changed", _("Цена поставщика изменилась")
        SOURCE_UNREACHABLE = "source_unreachable", _("Источник временно недоступен")
        VERIFICATION_UNSUPPORTED = (
            "verification_unsupported",
            _("Автоматическая проверка не поддерживается"),
        )
        CART_CHANGED = "cart_changed", _("Корзина изменилась во время проверки")
        MANAGER_PRICE_CONFIRMATION = (
            "manager_price_confirmation",
            _("Цена будет уточнена менеджером"),
        )

    class StockPrecision(models.TextChoices):
        EXACT = "exact", _("Точный остаток")
        BOOLEAN = "boolean", _("Только наличие")
        UNKNOWN = "unknown", _("Неизвестно")

    class PriceChangeState(models.TextChoices):
        NONE = "none", _("Без изменения")
        DECREASED = "decreased", _("Цена снизилась")
        INCREASED = "increased", _("Цена повысилась")

    cart = models.ForeignKey(
        Cart, on_delete=models.CASCADE, related_name="items", verbose_name=_("Корзина")
    )
    product = models.ForeignKey(
        Product, on_delete=models.CASCADE, related_name="cart_items", verbose_name=_("Товар")
    )
    quantity = models.PositiveIntegerField(
        _("Количество"), default=1, validators=[MinValueValidator(1)]
    )
    price = models.DecimalField(_("Цена на момент добавления"), max_digits=10, decimal_places=2)
    currency = models.CharField(_("Валюта"), max_length=10, default="USD")
    chosen_size = models.CharField(_("Выбранный размер"), max_length=50, blank=True, default="")
    source_offer = models.ForeignKey(
        "catalog.ProductSourceOffer",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cart_items",
        verbose_name=_("Предложение источника"),
    )
    verification_status = models.CharField(
        _("Статус проверки источника"),
        max_length=32,
        choices=VerificationStatus.choices,
        default=VerificationStatus.NOT_CHECKED,
        db_index=True,
    )
    source_checked_at = models.DateTimeField(
        _("Источник проверен"),
        null=True,
        blank=True,
    )
    source_availability_status = models.CharField(
        _("Наличие по источнику"),
        max_length=32,
        blank=True,
        default="",
    )
    observed_source_price = models.DecimalField(
        _("Проверенная цена источника"),
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    observed_source_currency = models.CharField(
        _("Валюта проверенной цены"),
        max_length=10,
        blank=True,
        default="",
    )
    observed_public_price = models.DecimalField(
        _("Проверенная цена для покупателя"),
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    observed_public_currency = models.CharField(
        _("Валюта проверенной цены для покупателя"),
        max_length=10,
        blank=True,
        default="",
    )
    observed_stock_precision = models.CharField(
        _("Точность проверенного остатка"),
        max_length=16,
        choices=StockPrecision.choices,
        default=StockPrecision.UNKNOWN,
    )
    observed_stock_quantity = models.PositiveIntegerField(
        _("Проверенный остаток источника"),
        null=True,
        blank=True,
    )
    verified_quantity = models.PositiveIntegerField(
        _("Количество позиции при проверке"),
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
    )
    verification_issues = models.JSONField(
        _("Проблемы проверки"),
        default=list,
        blank=True,
    )
    price_change_state = models.CharField(
        _("Изменение цены"),
        max_length=16,
        choices=PriceChangeState.choices,
        default=PriceChangeState.NONE,
    )
    price_acknowledged_at = models.DateTimeField(
        _("Изменение цены подтверждено"),
        null=True,
        blank=True,
    )
    price_acknowledged_value = models.DecimalField(
        _("Подтверждённая цена"),
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    price_acknowledged_currency = models.CharField(
        _("Валюта подтверждённой цены"),
        max_length=10,
        blank=True,
        default="",
    )
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("🛒 Позиция корзины")
        verbose_name_plural = _("🛒 Заказы — Позиции корзины")
        unique_together = ("cart", "product", "chosen_size")
        indexes = [
            models.Index(
                fields=["verification_status", "source_checked_at"],
                name="orders_ci_verify_checked_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        observed_stock_precision="exact",
                        observed_stock_quantity__isnull=False,
                    )
                    | models.Q(
                        observed_stock_precision__in=["boolean", "unknown"],
                        observed_stock_quantity__isnull=True,
                    )
                ),
                name="orders_cartitem_observed_stock",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        price_acknowledged_at__isnull=True,
                        price_acknowledged_value__isnull=True,
                        price_acknowledged_currency="",
                    )
                    | (
                        models.Q(
                            price_acknowledged_at__isnull=False,
                            price_acknowledged_value__isnull=False,
                        )
                        & ~models.Q(price_acknowledged_currency="")
                    )
                ),
                name="orders_cartitem_price_ack_complete",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        observed_public_price__isnull=True,
                        observed_public_currency="",
                    )
                    | (
                        models.Q(observed_public_price__isnull=False)
                        & ~models.Q(observed_public_currency="")
                    )
                ),
                name="orders_cartitem_public_observation",
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        valid_issues = set(self.VerificationIssue.values)
        if not isinstance(self.verification_issues, list) or any(
            issue not in valid_issues for issue in self.verification_issues
        ):
            errors["verification_issues"] = _("Укажите список поддерживаемых кодов проблем.")
        if (
            self.observed_stock_precision == self.StockPrecision.EXACT
            and self.observed_stock_quantity is None
        ):
            errors["observed_stock_quantity"] = _("Для точного остатка требуется количество.")
        if (
            self.observed_stock_precision != self.StockPrecision.EXACT
            and self.observed_stock_quantity is not None
        ):
            errors["observed_stock_quantity"] = _(
                "Количество допустимо только для точного остатка."
            )
        acknowledgement_parts = (
            self.price_acknowledged_at is not None,
            self.price_acknowledged_value is not None,
            bool(self.price_acknowledged_currency),
        )
        if any(acknowledgement_parts) and not all(acknowledgement_parts):
            errors["price_acknowledged_at"] = _(
                "Подтверждение цены должно содержать время, сумму и валюту."
            )
        if errors:
            raise ValidationError(errors)

    def __str__(self) -> str:
        return f"{self.product.name} x{self.quantity}"

    @property
    def is_payable(self) -> bool:
        """Whether this line may participate in totals/checkout without network I/O."""
        if not getattr(settings, "SOURCE_OFFER_CART_ENFORCEMENT_ENABLED", False):
            return True
        if (
            self.source_offer_id is None
            and self.verification_status == self.VerificationStatus.NOT_CHECKED
        ):
            required_types = {
                str(value or "").strip().casefold().replace("-", "_")
                for value in getattr(
                    settings,
                    "SOURCE_OFFER_CART_REQUIRED_PRODUCT_TYPES",
                    ["supplements"],
                )
                if str(value or "").strip()
            }
            product_type = (
                str(self.product.product_type or "")
                .strip()
                .casefold()
                .replace("-", "_")
            )
            return product_type not in required_types
        if self.verification_status != self.VerificationStatus.VERIFIED:
            return False
        if self.verified_quantity is not None and self.verified_quantity != self.quantity:
            return False
        if (
            self.observed_stock_precision == self.StockPrecision.EXACT
            and self.observed_stock_quantity is not None
            and self.quantity > self.observed_stock_quantity
        ):
            return False
        return True

    @property
    def total(self):
        """Рассчитать сумму позиции в предпочитаемой валюте."""
        # Получаем предпочитаемую валюту (по умолчанию RUB)
        preferred_currency = (self.currency or getattr(self.cart, 'currency', None) or 'RUB').upper()
        
        try:
            needs_product_markup = True
            prices = self.product.get_all_prices()
            if prices and preferred_currency in prices:
                price = prices[preferred_currency].get('price_with_margin', 0)
            elif prices and (live_price := _live_price(prices, self.product, preferred_currency)) is not None:
                price = live_price
            elif prices:
                # Если предпочитаемой валюты нет, используем базовую
                for currency, data in prices.items():
                    if data.get('is_base_price'):
                        price = data.get('price_with_margin', 0)
                        break
                else:
                    # Если базовой нет, берем первую
                    first_currency = list(prices.keys())[0]
                    price = prices[first_currency].get('price_with_margin', 0)
            else:
                # Fallback к старому полю
                price = self.price
                needs_product_markup = False
            
            from apps.catalog.utils.product_markup import apply_product_markup
            public_price = (
                apply_product_markup(price, self.product, lambda: _source_price(prices, self.product))
                if needs_product_markup else price
            )
            return round(public_price * self.quantity, 2)
        except Exception as exc:
            # Fallback к старому полю
            logger.warning(
                "Cart item %s: saved price used: %s: %s",
                self.pk, type(exc).__name__, exc,
            )
            return round(self.price * self.quantity, 2)


CONTACT_CHANNEL_CHOICES = (
    ("telegram", "Telegram"),
    ("whatsapp", "WhatsApp"),
    ("phone", _("Звонок")),
    ("email", "Email"),
)


class Order(models.Model):
    """Заказ пользователя."""
    class OrderStatus(models.TextChoices):
        NEW = "new", _("Новый")
        PENDING_PAYMENT = "pending_payment", _("Ожидает оплаты")
        PAID = "paid", _("Оплачен")
        PROCESSING = "processing", _("В обработке")
        SHIPPED = "shipped", _("Отправлен")
        DELIVERED = "delivered", _("Доставлен")
        CANCELLED = "cancelled", _("Отменен")

    class ProcessingStatus(models.TextChoices):
        """Отметка для менеджеров в админке: клиент её не видит, сообщений не получает."""
        NEW = "new", _("Новая")
        IN_PROGRESS = "in_progress", _("В работе")
        WAITING_CLIENT = "waiting_client", _("Написали клиенту — ждём ответа")
        PRICE_SENT = "price_sent", _("Назвали цену — ждём решения")
        AGREED = "agreed", _("Клиент согласен — ждём оплату")
        PAID = "paid", _("Оплачено — закупаем")
        PURCHASED = "purchased", _("Закупили — ждём отправки")
        SHIPPED = "shipped", _("Отправлено")
        DONE = "done", _("Завершена")
        CANCELLED = "cancelled", _("Не состоялась")

    class Kind(models.TextChoices):
        """Откуда заявка: из Списка на сайте или из формы «Найдём товар по ссылке или фото»."""
        CART = "cart", _("Из Списка")
        SOURCING = "sourcing", _("🔎 Найти товар")

    class FailReason(models.TextChoices):
        """Почему заявка не состоялась — для статистики; только при отметке «Не состоялась»."""
        NO_REPLY = "no_reply", _("Клиент не ответил")
        EXPENSIVE = "expensive", _("Дорого")
        SLOW = "slow", _("Долго")
        OUT_OF_STOCK = "out_of_stock", _("Нет в наличии")
        NOT_FOUND = "not_found", _("Не нашли товар")
        CANNOT_DELIVER = (
            "cannot_deliver", _("Не можем доставить (страна, ограничение на ввоз, рецепт)")
        )
        CHANGED_MIND = "changed_mind", _("Передумал")
        SPAM = "spam", _("Спам или тест")

    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="orders", verbose_name=_("Пользователь"))
    number = models.CharField(_("Номер заказа"), max_length=32, unique=True)
    kind = models.CharField(
        _("Тип заявки"), max_length=16, choices=Kind.choices, default=Kind.CART, db_index=True,
    )
    status = models.CharField(_("Статус для клиента"), max_length=32, choices=OrderStatus.choices, default=OrderStatus.NEW)
    review_token = models.CharField(
        _("Ключ личной ссылки на отзыв"),
        max_length=43,
        null=True,
        blank=True,
        unique=True,
        editable=False,
        help_text=_("Создаётся, когда менеджер берёт сообщение «Просьба об отзыве»."),
    )
    processing_status = models.CharField(
        _("Обработка"),
        max_length=16,
        choices=ProcessingStatus.choices,
        default=ProcessingStatus.NEW,
        db_index=True,
        help_text=_("Для менеджеров: клиент эту отметку не видит и сообщений о ней не получает."),
    )
    processing_fail_reason = models.CharField(
        _("Почему не состоялась"),
        max_length=16,
        choices=FailReason.choices,
        blank=True,
        default="",
        help_text=_(
            "Только для отметки «Не состоялась»; при другой отметке очищается. Клиент не видит."
        ),
    )
    assigned_to = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_orders",
        verbose_name=_("Ответственный"),
    )

    # Суммы
    subtotal_amount = models.DecimalField(_("Сумма товаров"), max_digits=12, decimal_places=2, default=0)
    shipping_amount = models.DecimalField(_("Доставка"), max_digits=12, decimal_places=2, default=0)
    discount_amount = models.DecimalField(_("Скидка"), max_digits=12, decimal_places=2, default=0)
    total_amount = models.DecimalField(_("Итого"), max_digits=12, decimal_places=2, default=0)
    currency = models.CharField(_("Валюта"), max_length=10, default="USD")

    # Контакты/доставка
    contact_name = models.CharField(_("Имя получателя"), max_length=150)
    contact_phone = models.CharField(_("Телефон"), max_length=32)
    contact_email = models.EmailField(_("Email"), blank=True)
    contact_channel = models.CharField(
        _("Предпочтительный канал связи"),
        max_length=16,
        choices=CONTACT_CHANNEL_CHOICES,
        blank=True,
    )
    contact_username = models.CharField(_("Юзернейм в Telegram/WhatsApp"), max_length=35, blank=True)
    # Язык сайта при оформлении (ru/en): на нём черновик сообщения покупателю. Пусто у старых заявок — русский
    locale = models.CharField(_("Язык оформления"), max_length=8, blank=True, default="")

    shipping_address = models.ForeignKey(UserAddress, on_delete=models.SET_NULL, null=True, blank=True, related_name="orders", verbose_name=_("Адрес доставки"))
    shipping_address_text = models.TextField(_("Адрес доставки (текст)"), blank=True)
    shipping_method = models.CharField(_("Способ доставки"), max_length=50, blank=True)
    tracking_number = models.CharField(_("Трек-номер"), max_length=64, blank=True)
    tracking_url = models.URLField(_("Ссылка на отслеживание"), max_length=500, blank=True)

    payment_method = models.CharField(_("Способ оплаты"), max_length=50, blank=True)
    payment_status = models.CharField(_("Статус оплаты"), max_length=32, default="unpaid")
    
    promo_code = models.ForeignKey(PromoCode, on_delete=models.SET_NULL, null=True, blank=True, related_name="orders", verbose_name=_("Промокод"))

    comment = models.TextField(_("Комментарий"), blank=True)
    
    receipt_url = models.URLField(_("Ссылка на чек (PDF)"), blank=True, null=True, max_length=1000)

    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("🛒 Заказ")
        verbose_name_plural = _("🛒 Заказы — Заказы")
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if self.status == self.OrderStatus.PAID and self.payment_status != "paid":
            self.payment_status = "paid"
        if self.processing_status != self.ProcessingStatus.CANCELLED:
            self.processing_fail_reason = ""
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"Заказ #{self.number}"


class OrderProcessingEvent(models.Model):
    """Журнал обработки заявки: кто и когда менял отметку «Обработка» и ответственного."""

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="processing_events", verbose_name=_("Заказ"))
    actor = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+", verbose_name=_("Кто изменил"),
    )
    # Кто нажал кнопку под уведомлением в Telegram-чате заявок (имя и ник); пусто у правок из админки
    actor_label = models.CharField(_("Кто изменил (Telegram)"), max_length=150, blank=True, default="")
    old_status = models.CharField(_("Было"), max_length=16, choices=Order.ProcessingStatus.choices)
    new_status = models.CharField(_("Стало"), max_length=16, choices=Order.ProcessingStatus.choices)
    old_reason = models.CharField(
        _("Была причина"), max_length=16, choices=Order.FailReason.choices, blank=True, default="",
    )
    new_reason = models.CharField(
        _("Стала причина"), max_length=16, choices=Order.FailReason.choices, blank=True, default="",
    )
    old_assigned_to = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+", verbose_name=_("Был ответственный"),
    )
    new_assigned_to = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+", verbose_name=_("Стал ответственный"),
    )
    created_at = models.DateTimeField(_("Когда"), auto_now_add=True)

    class Meta:
        verbose_name = _("Изменение обработки заявки")
        verbose_name_plural = _("Изменения обработки заявок")
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"{self.order_id}: {self.old_status} → {self.new_status}"


class OrderItem(models.Model):
    """Позиция заказа."""
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items", verbose_name=_("Заказ"))
    product = models.ForeignKey(Product, on_delete=models.SET_NULL, null=True, blank=True, related_name="order_items", verbose_name=_("Товар"))
    product_name = models.CharField(_("Название товара"), max_length=500)
    chosen_size = models.CharField(_("Выбранный размер"), max_length=50, blank=True, default="")
    price = models.DecimalField(_("Цена"), max_digits=10, decimal_places=2)
    quantity = models.PositiveIntegerField(_("Количество"), default=1)
    total = models.DecimalField(_("Сумма"), max_digits=12, decimal_places=2)

    # Immutable supplier snapshot for fulfillment and later audit. These fields
    # deliberately do not reference ProductSourceOffer: deleting or refreshing an
    # offer must never rewrite the commercial facts accepted for an existing order.
    source_parser = models.CharField(_("Парсер источника"), max_length=100, blank=True)
    source_domain = models.CharField(_("Домен источника"), max_length=255, blank=True)
    source_url = models.URLField(_("URL источника"), max_length=2000, blank=True)
    source_external_product_id = models.CharField(
        _("Внешний ID товара"), max_length=500, blank=True
    )
    source_external_sku = models.CharField(
        _("Внешний SKU"), max_length=500, blank=True
    )
    source_variant_key = models.CharField(
        _("Ключ варианта источника"), max_length=500, blank=True
    )
    source_size_key = models.CharField(
        _("Ключ размера источника"), max_length=100, blank=True
    )
    source_selected_options = models.JSONField(
        _("Выбранные опции источника"), default=dict, blank=True
    )
    source_price = models.DecimalField(
        _("Цена источника при оформлении"),
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    source_currency = models.CharField(
        _("Валюта источника"), max_length=10, blank=True
    )
    source_availability_status = models.CharField(
        _("Наличие у источника при оформлении"), max_length=32, blank=True
    )
    source_stock_precision = models.CharField(
        _("Точность остатка источника"), max_length=16, blank=True
    )
    source_stock_quantity = models.PositiveIntegerField(
        _("Остаток источника при оформлении"), null=True, blank=True
    )
    source_checked_at = models.DateTimeField(
        _("Источник проверен при оформлении"), null=True, blank=True
    )
    supplier_confirmation_required = models.BooleanField(
        _("Требуется подтверждение поставщика"), default=False
    )

    class Meta:
        verbose_name = _("🛒 Позиция заказа")
        verbose_name_plural = _("🛒 Заказы — Позиции заказа")

    def __str__(self) -> str:
        return f"{self.product_name} x{self.quantity}"


def sourcing_request_image_path(instance, filename):
    # Непредсказуемое имя: фото клиента не должно угадываться по номеру заявки
    return f"sourcing_requests/{uuid.uuid4().hex}.jpg"


class SourcingRequest(models.Model):
    """Заявка «Найдём товар по ссылке или фото» — ведёт менеджер."""

    class Status(models.TextChoices):
        NEW = "new", _("Новая")
        IN_PROGRESS = "in_progress", _("В работе")
        DONE = "done", _("Найден / оформлен")
        REJECTED = "rejected", _("Не удалось найти")

    user = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="sourcing_requests", verbose_name=_("Пользователь"),
    )
    source_url = models.URLField(_("Ссылка на товар"), max_length=1000, blank=True)
    image = models.ImageField(_("Фото"), upload_to=sourcing_request_image_path, blank=True)
    comment = models.TextField(_("Комментарий клиента"), max_length=2000, blank=True)
    quantity = models.PositiveIntegerField(_("Количество"), default=1)

    contact_name = models.CharField(_("Имя"), max_length=150)
    # Необязателен, если клиент оставил ник в Telegram/WhatsApp (проверка в сериализаторе)
    contact_phone = models.CharField(_("Телефон"), max_length=32, blank=True)
    contact_email = models.EmailField(_("Email"), blank=True)
    contact_channel = models.CharField(
        _("Предпочтительный канал связи"), max_length=16, choices=CONTACT_CHANNEL_CHOICES, blank=True,
    )
    contact_username = models.CharField(_("Юзернейм в Telegram/WhatsApp"), max_length=35, blank=True)

    # Заявка в «Заказах», по которой менеджер ведёт поиск (docs/ORDER_PROCESSING.md);
    # пусто у заявок, пришедших до объединения списков
    order = models.OneToOneField(
        Order, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="sourcing_request", verbose_name=_("Заявка в «Заказах»"),
    )
    status = models.CharField(_("Статус"), max_length=16, choices=Status.choices, default=Status.NEW)
    manager_comment = models.TextField(_("Комментарий менеджера"), blank=True)
    locale = models.CharField(_("Язык"), max_length=10, blank=True)
    created_at = models.DateTimeField(_("Дата создания"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("🔎 Заявка на поиск товара")
        verbose_name_plural = _("🔎 Заявки на поиск товара")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Поиск #{self.pk} — {self.contact_name}"


class CartReminderSettings(models.Model):
    """Напоминания клиенту о неотправленном Списке заявки — одна запись, правится в админке."""

    enabled = models.BooleanField(
        _("Напоминания включены"),
        default=False,
        help_text=_("Пока выключено, клиентам ничего не уходит. Тестовая отправка себе работает всегда."),
    )
    email_enabled = models.BooleanField(
        _("Отправлять на email"),
        default=True,
        help_text=_("Только на подтверждённый email клиента."),
    )
    telegram_enabled = models.BooleanField(
        _("Отправлять в Telegram"),
        default=True,
        help_text=_("Только если клиент привязал Telegram к аккаунту и не выключил в нём уведомления."),
    )
    first_delay_hours = models.PositiveSmallIntegerField(
        _("Первое напоминание через, часов"),
        default=24,
        validators=[MinValueValidator(1)],
        help_text=_("Сколько часов Список заявки не менялся."),
    )
    second_delay_hours = models.PositiveSmallIntegerField(
        _("Второе напоминание через, часов"),
        default=72,
        help_text=_("Тоже считается от последнего изменения Списка. 0 — второе не отправлять."),
    )
    pause_days = models.PositiveSmallIntegerField(
        _("Пауза перед новым кругом, дней"),
        default=7,
        help_text=_(
            "Если после напоминаний клиент снова изменил Список, следующее придёт "
            "не раньше, чем через столько дней после прошлого."
        ),
    )
    max_age_days = models.PositiveSmallIntegerField(
        _("Не напоминать о Списках старше, дней"),
        default=7,
        validators=[MinValueValidator(1)],
        help_text=_("Списки, которые не менялись дольше, пропускаются — в том числе при первом включении."),
    )
    updated_at = models.DateTimeField(_("Обновлено"), auto_now=True)

    class Meta:
        verbose_name = _("🛒 Напоминания о заявке: настройки")
        verbose_name_plural = _("🛒 Заказы — Напоминания о заявке: настройки")

    def __str__(self) -> str:
        return str(_("Напоминания о заявке: настройки"))

    def clean(self):
        super().clean()
        errors = {}
        if self.second_delay_hours and self.second_delay_hours <= self.first_delay_hours:
            errors["second_delay_hours"] = _("Второе напоминание должно быть позже первого (или 0).")
        if self.max_age_days * 24 <= max(self.first_delay_hours, self.second_delay_hours):
            errors["max_age_days"] = _("Срок должен быть больше задержек напоминаний.")
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls) -> "CartReminderSettings":
        obj, _created = cls.objects.get_or_create(pk=1)
        return obj


class CartReminderLog(models.Model):
    """Журнал напоминаний о Списке заявки: одна строка — одно сообщение в один канал."""

    class Channel(models.TextChoices):
        EMAIL = "email", "Email"
        TELEGRAM = "telegram", "Telegram"

    class Status(models.TextChoices):
        SENDING = "sending", _("Отправляется")
        SENT = "sent", _("Отправлено")
        FAILED = "failed", _("Ошибка")

    class Step(models.IntegerChoices):
        TEST = 0, _("Тест")
        FIRST = 1, _("Первое")
        SECOND = 2, _("Второе")

    user = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="cart_reminder_logs", verbose_name=_("Клиент"),
    )
    cart = models.ForeignKey(
        Cart, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="reminder_logs", verbose_name=_("Корзина"),
    )
    step = models.PositiveSmallIntegerField(_("Напоминание"), choices=Step.choices)
    channel = models.CharField(_("Канал"), max_length=16, choices=Channel.choices)
    status = models.CharField(_("Статус"), max_length=16, choices=Status.choices, default=Status.SENDING)
    recipient = models.CharField(_("Получатель"), max_length=254, blank=True)
    error = models.CharField(_("Ошибка"), max_length=300, blank=True)
    items_count = models.PositiveIntegerField(_("Позиций"), default=0)
    total = models.DecimalField(_("Сумма"), max_digits=14, decimal_places=2, null=True, blank=True)
    currency = models.CharField(_("Валюта"), max_length=10, blank=True)
    clicked_at = models.DateTimeField(_("Перешёл по ссылке"), null=True, blank=True)
    created_at = models.DateTimeField(_("Отправлено"), auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = _("🛒 Напоминание о заявке")
        verbose_name_plural = _("🛒 Заказы — Напоминания о заявке: журнал")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.get_step_display()} · {self.get_channel_display()} · {self.recipient}"


class ClientMessageTemplate(models.Model):
    """Готовое сообщение клиенту: менеджер получает текст кнопкой под заявкой в Telegram и отправляет сам.

    Описание и подстановки — docs/ORDER_PROCESSING.md, сборка текста — apps/orders/client_messages.py.
    """

    class Key(models.TextChoices):
        DELIVERY_AIR = "air", _("Как проходит доставка — авиа")
        DELIVERY_GROUND = "ground", _("Как проходит доставка — наземная")
        SHIPPED = "shipped", _("Заказ отправлен")
        REVIEW = "review", _("Просьба об отзыве")

    key = models.CharField(_("Сообщение"), max_length=16, choices=Key.choices, unique=True)
    text_ru = models.TextField(_("Текст по-русски"))
    text_en = models.TextField(
        _("Текст по-английски"), blank=True,
        help_text=_("Для заявок, оформленных на английской версии сайта. Пусто — уйдёт русский текст."),
    )
    text_ru_abroad = models.TextField(
        _("Текст по-русски — клиент вне России"), blank=True,
        help_text=_(
            "Вне России: в адресе нет «Россия», «Russia», «РФ», а телефон не российский "
            "(Казахстан +7 6xx и +7 7xx — тоже вне России) или в адресе «Казахстан», «Kazakhstan», «KZ». "
            "Пусто — уйдёт обычный текст по-русски."
        ),
    )
    text_en_abroad = models.TextField(
        _("Текст по-английски — клиент вне России"), blank=True,
        help_text=_("Английская заявка клиента вне России. Пусто — уйдёт обычный английский текст."),
    )
    updated_at = models.DateTimeField(_("Дата обновления"), auto_now=True)

    class Meta:
        verbose_name = _("✉️ Готовое сообщение клиенту")
        verbose_name_plural = _("🛒 Заказы — Готовые сообщения клиенту")
        ordering = ["id"]

    def __str__(self) -> str:
        return self.get_key_display()


class OrderClientEmail(models.Model):
    """Письмо клиенту, отправленное кнопкой «Отправить на почту» из Telegram-чата заявок.

    Запись создаётся перед отправкой (метка token уникальна — второе письмо с тем же текстом не уйдёт),
    время «Отправлено» ставится, когда почтовый сервис письмо принял. Код — apps/orders/chat_email.py.
    """

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="client_emails", verbose_name=_("Заказ"))
    token = models.CharField(_("Метка текста"), max_length=32, unique=True, editable=False)
    title = models.CharField(_("Что отправили"), max_length=150)
    recipient = models.EmailField(_("Кому"))
    text = models.TextField(_("Текст письма"))
    sent_by = models.CharField(_("Кто отправил (Telegram)"), max_length=150, blank=True, default="")
    created_at = models.DateTimeField(_("Когда нажали"), auto_now_add=True)
    sent_at = models.DateTimeField(_("Отправлено"), null=True, blank=True)

    class Meta:
        verbose_name = _("Письмо клиенту из чата заявок")
        verbose_name_plural = _("Письма клиентам из чата заявок")
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"{self.order_id}: {self.title}"
