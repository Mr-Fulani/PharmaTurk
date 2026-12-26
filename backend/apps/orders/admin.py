import logging
from datetime import timedelta
from decimal import Decimal

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Case, Exists, F, Func, IntegerField, OuterRef, Prefetch, Q, Value, When
from django.db.models.functions import Right
from django.http import FileResponse, Http404, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import redirect
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.text import Truncator
from django.utils.translation import gettext_lazy as _

from apps.catalog.admin_links import admin_button, domain_record_prefetches, product_admin_url, product_photo_url
from apps.catalog.admin_media import render_media_preview
from apps.catalog.domain_sync import domain_models
from apps.catalog.services.product_resolve import build_canonical_path
from apps.users.models import User

from .cart_reminders import PLACEHOLDER_EMAIL_SUFFIX, site_url
from .contacts import (
    PHONE_MATCH_DIGITS,
    contact_links,
    contact_message,
    contact_message_subject,
    message_locale,
    phone_tail,
)
from .models import (
    Cart,
    CartItem,
    CartReminderLog,
    CartReminderSettings,
    ClientMessageTemplate,
    Order,
    OrderItem,
    PromoCode,
    SourcingRequest,
)
from .processing import auto_assign, change_processing, log_processing_change
from .tasks import notify_order_status_changed

logger = logging.getLogger(__name__)


class ProductPreviewMixin:
    """Фото товара позиции (заказа или Списка) — как на карточке сайта: главное фото, иначе галерея,
    с учётом раздела (product_photo_url). Без запроса на строку при предзагрузке PRODUCT_PHOTO_PREFETCH."""

    @admin.display(description=_('Фото'))
    def item_preview(self, obj):
        url = product_photo_url(obj.product) if obj and obj.product_id else ''
        return render_media_preview(url, max_width=60, max_height=60) if url else '—'


def product_photo_prefetch(product_path='product'):
    """Предзагрузка для product_photo_url: галерея товара и записи разделов с фото."""
    return (f'{product_path}__images', *domain_record_prefetches(product_path, with_photos=True))


class CartItemInline(ProductPreviewMixin, admin.TabularInline):
    """Инлайн для позиций корзины."""
    # Без поиска по вводу каждая строка строит список из всего каталога (504 и 2 ГБ памяти).
    autocomplete_fields = ("product",)

    model = CartItem
    extra = 0
    readonly_fields = (
        "item_preview",
        "price",
        "currency",
        "source_offer",
        "verification_status",
        "source_checked_at",
        "created_at",
        "updated_at",
    )
    fields = (
        "item_preview",
        "product",
        "chosen_size",
        "quantity",
        "price",
        "currency",
        "source_offer",
        "verification_status",
        "source_checked_at",
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("product").prefetch_related(*product_photo_prefetch())


@admin.register(Cart)
class CartAdmin(admin.ModelAdmin):
    """Админка для корзин."""
    autocomplete_fields = ('user', 'promo_code')
    list_display = ('id', 'user', 'session_key', 'currency', 'items_count', 'total_amount', 'promo_code', 'reminder_sent_at', 'created_at', 'updated_at')
    list_filter = ('currency', 'created_at', 'promo_code')
    search_fields = ('user__email', 'session_key', 'promo_code__code')
    ordering = ('-created_at',)
    readonly_fields = ('items_count', 'total_amount', 'reminder_sent_at', 'reminder_count', 'locale', 'created_at', 'updated_at')
    actions = ('stop_cart_reminders',)
    
    fieldsets = (
        (None, {'fields': ('user', 'session_key', 'currency', 'promo_code')}),
        (_('Statistics'), {'fields': ('items_count', 'total_amount')}),
        (_('Напоминания о заявке'), {'fields': ('reminder_sent_at', 'reminder_count', 'locale')}),
        (_('Timestamps'), {'fields': ('created_at', 'updated_at')}),
    )
    
    inlines = [CartItemInline]

    @admin.action(description=_("Клиент связался с менеджером — не напоминать о текущем Списке"))
    def stop_cart_reminders(self, request, queryset):
        from .cart_reminders import MAX_STEPS

        # Круг считается пройденным; если клиент снова изменит Список — напоминания начнутся заново
        updated = queryset.filter(user__isnull=False).update(reminder_sent_at=timezone.now(), reminder_count=MAX_STEPS)
        self.message_user(request, _("Напоминания остановлены для Списков: %(count)s") % {"count": updated})


@admin.register(CartReminderSettings)
class CartReminderSettingsAdmin(admin.ModelAdmin):
    """Одна запись настроек; на её странице — кнопки «Отправить тестовое мне»."""

    change_form_template = "admin/orders/cartremindersettings/change_form.html"
    readonly_fields = ("due_now", "updated_at")
    fieldsets = (
        (_("Включение"), {"fields": ("enabled", "email_enabled", "telegram_enabled", "due_now")}),
        (_("Когда напоминать"), {
            "fields": ("first_delay_hours", "second_delay_hours", "pause_days", "max_age_days"),
            "description": _(
                "Не больше двух напоминаний на одно состояние Списка заявки. Клиент, отправивший "
                "заявку или «Найдём товар» после изменения Списка, напоминаний не получает."
            ),
        }),
        (_("Служебное"), {"fields": ("updated_at",), "classes": ("collapse",)}),
    )

    def has_add_permission(self, request):
        return not CartReminderSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = CartReminderSettings.load()
        return redirect(reverse("admin:orders_cartremindersettings_change", args=[obj.pk]))

    @admin.display(description=_("Подходят под напоминание сейчас"))
    def due_now(self, obj):
        from .cart_reminders import due_carts

        if obj is None or obj.pk is None:
            return "—"
        count = due_carts(obj).count()
        note = "" if obj.enabled else _(" (напоминания выключены — никому не уходит)")
        return f"{count}{note}"

    def get_urls(self):
        custom_urls = [
            path(
                "send-test/",
                self.admin_site.admin_view(self.send_test_view),
                name="orders_cartremindersettings_send_test",
            ),
        ]
        return custom_urls + super().get_urls()

    def send_test_view(self, request):
        """Тестовое напоминание текущему администратору: его email и Telegram, если привязан."""
        from .cart_reminders import send_test_reminder

        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self.has_change_permission(request):
            raise PermissionDenied
        locale = "en" if request.POST.get("locale") == "en" else "ru"
        logs = send_test_reminder(request.user, locale=locale)
        if not logs:
            self.message_user(
                request,
                _(
                    "Не отправлено: каналы с галочкой («Отправлять на email», «Отправлять в Telegram») "
                    "недоступны вашему аккаунту — нет email или привязанного Telegram — либо обе галочки сняты, "
                    "или в каталоге нет товаров с ценой."
                ),
                messages.WARNING,
            )
        for log in logs:
            if log.status == CartReminderLog.Status.SENT:
                self.message_user(request, _("Отправлено: %(channel)s → %(to)s") % {
                    "channel": log.get_channel_display(), "to": log.recipient,
                })
            else:
                self.message_user(request, _("Ошибка: %(channel)s → %(to)s: %(error)s") % {
                    "channel": log.get_channel_display(), "to": log.recipient, "error": log.error,
                }, messages.ERROR)
        obj = CartReminderSettings.load()
        return redirect(reverse("admin:orders_cartremindersettings_change", args=[obj.pk]))


@admin.register(ClientMessageTemplate)
class ClientMessageTemplateAdmin(admin.ModelAdmin):
    """Тексты, которые бот показывает менеджеру по кнопке «Сообщение клиенту» под заявкой в Telegram."""

    list_display = ("__str__", "updated_at")
    readonly_fields = ("key", "updated_at")

    def get_fieldsets(self, request, obj=None):
        from .client_messages import PLACEHOLDERS_HELP

        return (
            (None, {
                "fields": ("key", "text_ru", "text_en", "text_ru_abroad", "text_en_abroad", "updated_at"),
                "description": _(
                    "Бот клиенту ничего не отправляет: он показывает этот текст менеджеру в чате заявок, "
                    "менеджер копирует и отправляет сам. Тексты «клиент вне России» бот берёт, если в адресе нет "
                    "«Россия», «Russia», «РФ», а телефон не российский (Казахстан +7 6xx и +7 7xx — тоже вне "
                    "России) или в адресе «Казахстан», «Kazakhstan», «KZ». Что можно вставить в текст: "
                ) + PLACEHOLDERS_HELP,
            }),
        )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CartReminderLog)
class CartReminderLogAdmin(admin.ModelAdmin):
    """Журнал напоминаний: только просмотр."""

    list_display = (
        "created_at", "user", "step", "channel", "status", "recipient",
        "items_count", "total_display", "clicked", "returned", "request_sent",
    )
    list_filter = ("status", "channel", "step", "created_at")
    search_fields = ("user__email", "recipient")
    list_select_related = ("user",)
    date_hierarchy = "created_at"

    def get_queryset(self, request):
        # «Вернулся» — менял Список после напоминания; «Отправил заявку» — заявка после напоминания
        return super().get_queryset(request).annotate(
            returned_flag=Exists(Cart.objects.filter(pk=OuterRef("cart_id"), updated_at__gt=OuterRef("created_at"))),
            request_flag=Exists(Order.objects.filter(user_id=OuterRef("user_id"), created_at__gt=OuterRef("created_at"))),
        )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    @admin.display(description=_("Сумма"), ordering="total")
    def total_display(self, obj):
        return f"{obj.total} {obj.currency}" if obj.total is not None else "—"

    @admin.display(description=_("Перешёл по ссылке"), boolean=True, ordering="clicked_at")
    def clicked(self, obj):
        return obj.clicked_at is not None

    @admin.display(description=_("Вернулся к Списку"), boolean=True)
    def returned(self, obj):
        return obj.returned_flag

    @admin.display(description=_("Отправил заявку"), boolean=True)
    def request_sent(self, obj):
        return obj.request_flag


@admin.register(CartItem)
class CartItemAdmin(ProductPreviewMixin, admin.ModelAdmin):
    """Админка для позиций корзины."""
    autocomplete_fields = ("cart", "product")

    list_display = (
        "item_preview",
        "cart",
        "product",
        "chosen_size",
        "quantity",
        "price",
        "currency",
        "verification_status",
        "source_offer",
        "source_checked_at",
        "created_at",
    )
    list_filter = ("verification_status", "currency", "source_checked_at", "created_at")
    search_fields = ("cart__user__email", "product__name")
    ordering = ("-created_at",)
    readonly_fields = (
        "item_preview",
        "price",
        "currency",
        "source_offer",
        "verification_status",
        "source_checked_at",
        "source_availability_status",
        "observed_source_price",
        "observed_source_currency",
        "observed_public_price",
        "observed_public_currency",
        "observed_stock_precision",
        "observed_stock_quantity",
        "verified_quantity",
        "verification_issues",
        "price_change_state",
        "price_acknowledged_at",
        "price_acknowledged_value",
        "price_acknowledged_currency",
        "created_at",
        "updated_at",
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("product").prefetch_related(*product_photo_prefetch())


def _new_tab_link(url: str, label):
    return format_html('<a href="{}" target="_blank" rel="noopener noreferrer">{}</a>', url, label)


class OrderItemLinksMixin(ProductPreviewMixin):
    """Превью товара и кнопки «карточка в админке / на сайте / у продавца» для позиций заказа."""

    @admin.display(description=_('Ссылки'))
    def item_links(self, obj):
        if not obj:
            return '—'
        product = obj.product
        links = []
        if product:
            links.append(admin_button(product_admin_url(product), _('Карточка в админке'), '📝', small=True))
        if product and product.slug:
            # Заказанная расцветка/вариант — теневой Product со slug «<тип>-<вариант>», которого
            # на сайте нет; карточка открывается по slug варианта (как ссылка из корзины).
            # У украшений slug теневого товара — уже slug родителя.
            slug = product.slug
            if product.product_type != 'jewelry':
                slug = (product.external_data or {}).get('source_variant_slug') or slug
            path = build_canonical_path(product.product_type, slug)
            links.append(admin_button(f'{site_url()}{path}', _('На сайте'), '🌐', small=True))
        # Ссылка, сохранённая при оформлении; у старых позиций — текущая ссылка товара
        source = obj.source_url or (product.external_url if product else '')
        if source.startswith(('https://', 'http://')):
            links.append(admin_button(source, _('У продавца'), '🏪', small=True))
        if not links:
            return '—'
        return format_html('<div class="mud-btn-row">{}</div>', format_html_join('', '{}', ((link,) for link in links)))


class OrderItemInline(OrderItemLinksMixin, admin.TabularInline):
    """Инлайн для позиций заказа."""
    model = OrderItem
    extra = 0
    autocomplete_fields = ('product',)
    readonly_fields = (
        'item_preview',
        'item_links',
        'price',
        'total',
        'source_parser',
        'source_external_sku',
        'source_checked_at',
        'supplier_confirmation_text',
    )
    # Кнопки сразу после фото: на телефоне видны без прокрутки таблицы вбок, под названием позиции
    fields = (
        'item_preview',
        'item_links',
        'product',
        'product_name',
        'chosen_size',
        'price',
        'quantity',
        'total',
        'source_parser',
        'source_external_sku',
        'source_checked_at',
        'supplier_confirmation_text',
    )

    @admin.display(description=_('Требуется подтверждение поставщика'))
    def supplier_confirmation_text(self, obj):
        return _('Да') if obj.supplier_confirmation_required else _('Нет')

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj is not None and obj.kind == Order.Kind.SOURCING:
            # «Найти товар»: цену найденного товара вписывает менеджер, сумма считается сама
            return tuple(name for name in fields if name != 'price')
        return fields

    def get_queryset(self, request):
        return (
            super().get_queryset(request)
            .select_related('product')
            .prefetch_related(*product_photo_prefetch())
        )


PS = Order.ProcessingStatus
# Порядок в списке по умолчанию: сначала то, что ждёт менеджера
PROCESSING_RANK = {
    PS.NEW: 0, PS.IN_PROGRESS: 1, PS.WAITING_CLIENT: 2, PS.PRICE_SENT: 3, PS.AGREED: 4, PS.PAID: 5,
    PS.PURCHASED: 6, PS.SHIPPED: 7, PS.DONE: 8, PS.CANCELLED: 9,
}
CLOSED_PROCESSING = (PS.DONE, PS.CANCELLED)
OPEN_PROCESSING = tuple(status for status in PS if status not in CLOSED_PROCESSING)
# Фон и цвет текста метки «Обработка»
PROCESSING_COLORS = {
    PS.NEW: ('#f8d7da', '#842029'),
    PS.IN_PROGRESS: ('#fff3cd', '#664d03'),
    PS.WAITING_CLIENT: ('#cfe2ff', '#084298'),
    PS.PRICE_SENT: ('#cff4fc', '#055160'),
    PS.AGREED: ('#e0cffc', '#3d0a91'),
    PS.PAID: ('#ffe5d0', '#653208'),
    PS.PURCHASED: ('#f7d6e6', '#6b1d42'),
    PS.SHIPPED: ('#d2f4ea', '#0a3622'),
    PS.DONE: ('#d1e7dd', '#0f5132'),
    PS.CANCELLED: ('#e2e3e5', '#41464b'),
}


def _processing_rank():
    return Case(
        *(When(processing_status=status, then=Value(rank)) for status, rank in PROCESSING_RANK.items()),
        output_field=IntegerField(),
    )


def _code_choice_field(field, current: str, labels: dict):
    """Список с русскими названиями вместо кода (ground, manager, unpaid) в поле ввода.

    В базе остаётся код: по нему считаются доставка, чек и письма. Незнакомое значение старой
    заявки остаётся в списке как есть, чтобы его не стёрло сохранение.
    """
    from django import forms

    choices = [*([("", "—")] if not field.required else []), *labels.items()]
    if current and current not in labels:
        choices.append((current, current))
    return forms.ChoiceField(
        choices=choices, required=field.required, label=field.label, help_text=field.help_text,
        initial=field.initial,
    )


def _staff_name(user) -> str:
    if user is None:
        return '—'
    return user.get_full_name() or user.email or user.username


class PaymentMethodFilter(admin.SimpleListFilter):
    """Способ оплаты по-русски вместо кода (manager, card)."""
    title = _('способ оплаты')
    parameter_name = 'payment_method'

    def lookups(self, request, model_admin):
        from .services import PAYMENT_METHOD_TRANSLATIONS

        labels = PAYMENT_METHOD_TRANSLATIONS['ru']
        codes = model_admin.get_queryset(request).exclude(payment_method='').values_list(
            'payment_method', flat=True,
        ).distinct().order_by('payment_method')
        return [(code, labels.get(code, code)) for code in codes]

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(payment_method=self.value())
        return queryset


class ProcessingStatusFilter(admin.SimpleListFilter):
    title = _('обработка')
    parameter_name = 'processing'

    def lookups(self, request, model_admin):
        return [('open', _('Не закрытые (всё до «Завершена» и «Не состоялась»)')), *PS.choices]

    def queryset(self, request, queryset):
        if self.value() == 'open':
            return queryset.filter(processing_status__in=OPEN_PROCESSING)
        if self.value() in PS.values:
            return queryset.filter(processing_status=self.value())
        return queryset


class FailReasonFilter(admin.SimpleListFilter):
    title = _('почему не состоялась')
    parameter_name = 'reason'

    def lookups(self, request, model_admin):
        return [*Order.FailReason.choices, ('none', _('Причина не указана'))]

    def queryset(self, request, queryset):
        value = self.value()
        if value == 'none':
            return queryset.filter(processing_status=PS.CANCELLED, processing_fail_reason='')
        if value in Order.FailReason.values:
            return queryset.filter(processing_status=PS.CANCELLED, processing_fail_reason=value)
        return queryset


class AssignedToFilter(admin.SimpleListFilter):
    title = _('ответственный')
    parameter_name = 'assigned'

    def lookups(self, request, model_admin):
        people = User.objects.filter(assigned_orders__isnull=False).distinct().order_by('email')
        return [('me', _('Мои')), ('none', _('Без ответственного')), *((str(u.pk), _staff_name(u)) for u in people)]

    def queryset(self, request, queryset):
        value = self.value()
        if value == 'me':
            return queryset.filter(assigned_to=request.user)
        if value == 'none':
            return queryset.filter(assigned_to__isnull=True)
        if value and value.isdecimal():
            return queryset.filter(assigned_to_id=int(value))
        return queryset


# «Висит долго» в списке: «Новая» дольше суток с создания; «В работе» и шаги ожидания (написали
# клиенту, назвали цену, ждём оплату, закупаем) дольше 3 дней без изменений (по updated_at).
# «Отправлено» не подсвечивается: доставка идёт до двух недель. Пороги выбраны по умолчанию,
# владелец числа не называл.
NEW_STALE_AFTER = timedelta(hours=24)
IN_PROGRESS_STALE_AFTER = timedelta(days=3)
STALE_WITHOUT_CHANGES = (PS.IN_PROGRESS, PS.WAITING_CLIENT, PS.PRICE_SENT, PS.AGREED, PS.PAID, PS.PURCHASED)

# Сколько позиций показывать в колонке «Состав», остальные — «+N»
ITEMS_SHOWN = 3

# Последние цифры телефона в базе — для поиска других заявок клиента
_PHONE_TAIL_SQL = Right(
    Func(F('contact_phone'), Value(r'\D'), Value(''), Value('g'), function='REGEXP_REPLACE'),
    PHONE_MATCH_DIGITS,
)


def _client_email(order) -> str:
    email = (order.contact_email or '').strip()
    return '' if email.lower().endswith(PLACEHOLDER_EMAIL_SUFFIX) else email


def _client_orders(queryset, order):
    """Другие заявки того же клиента: тот же пользователь, телефон, ник или email."""
    q = Q()
    if order.user_id:
        q |= Q(user_id=order.user_id)
    tail = phone_tail(order.contact_phone)
    # «0000000000», «1111111111» и т. п. — заглушки, а не номер: не склеивать по ним чужих клиентов
    if tail and len(set(tail)) >= 3:
        q |= Q(phone_tail=tail)
    username = (order.contact_username or '').strip().lstrip('@')
    if username:
        # Ник — в том же канале: Telegram «ivan_p» и WhatsApp «ivan_p» — разные люди
        q |= Q(contact_channel=order.contact_channel) & (
            Q(contact_username__iexact=username) | Q(contact_username__iexact=f'@{username}')
        )
    email = _client_email(order)
    if email:
        q |= Q(contact_email__iexact=email)
    if not q:
        return queryset.none()
    return queryset.annotate(phone_tail=_PHONE_TAIL_SQL).filter(q).exclude(pk=order.pk)


def _orders_word(count: int) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return 'заявка'
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return 'заявки'
    return 'заявок'


def _draft_item_name(item, locale) -> str:
    """Название позиции для черновика; в английском — перевод товара (в списке переводы подгружены заранее)."""
    if locale == 'en' and item.product:
        for translation in item.product.translations.all():
            if translation.locale == 'en' and translation.name:
                return translation.name
    return item.product_name


def _contact_links(obj, short=False):
    """Telegram / WhatsApp / звонок / email с черновиком сообщения; выбранный клиентом канал — жирным."""
    if isinstance(obj, SourcingRequest):
        sourcing, number = True, (obj.order.number if obj.order_id else obj.pk)
    else:
        sourcing, number = obj.kind == Order.Kind.SOURCING, obj.number
    locale = message_locale(obj.locale)
    items = () if sourcing else [_draft_item_name(item, locale) for item in obj.items.all()]
    hrefs = contact_links(
        obj.contact_channel, obj.contact_username, obj.contact_phone, _client_email(obj),
        contact_message(obj.contact_name, number, items, sourcing=sourcing, locale=locale),
        contact_message_subject(number, sourcing=sourcing, locale=locale),
    )
    labels = {
        'telegram': ('TG', 'Telegram', True),
        'whatsapp': ('WA', 'WhatsApp', True),
        'phone': ('☎', _('Позвонить'), False),
        'email': ('✉', 'Email', False),
    }
    links = []
    for key, href in hrefs:
        short_label, label, new_tab = labels[key]
        weight = 700 if key == obj.contact_channel else 400
        target = format_html(' target="_blank" rel="noopener noreferrer"') if new_tab else ''
        links.append(format_html(
            '<a href="{}"{} style="font-weight:{};white-space:nowrap">{}</a>',
            href, target, weight, short_label if short else label,
        ))
    return format_html_join(' · ', '{}', ((link,) for link in links)) if links else '—'


class ClientOrdersFilter(admin.SimpleListFilter):
    """Заявки того же клиента, что у заявки ?client_of=<id> (ссылка со страницы заявки)."""

    title = _('клиент')
    parameter_name = 'client_of'

    def _order(self):
        value = self.value()
        if value and value.isdecimal():
            return Order.objects.filter(pk=int(value)).first()
        return None

    def lookups(self, request, model_admin):
        order = self._order()
        # Пункт есть только при переходе по ссылке: иначе фильтр не применится
        return [(str(order.pk), _('Другие заявки клиента %(number)s') % {'number': order.number})] if order else []

    def queryset(self, request, queryset):
        order = self._order()
        return _client_orders(queryset, order) if order else queryset


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    """Админка для заказов."""
    list_display = (
        'number', 'kind_badge', 'processing_badge', 'assigned_to_name', 'import_restriction_badge',
        'items_summary', 'user',
        'status', 'total_amount', 'currency', 'contact_phone', 'contact_channel', 'contact_links_short',
        'payment_method_text', 'created_at',
    )
    list_filter = (
        'kind', ProcessingStatusFilter, FailReasonFilter, AssignedToFilter, ClientOrdersFilter,
        'status', 'currency', PaymentMethodFilter,
        'payment_status', 'promo_code', 'created_at',
    )
    list_select_related = ('user', 'assigned_to')
    search_fields = ('number', 'user__email', 'contact_name', 'contact_phone', 'promo_code__code')
    readonly_fields = (
        'number', 'user', 'subtotal_amount', 'total_amount', 'currency', 'created_at', 'updated_at', 'receipt_link',
        'import_restriction_banner', 'processing_history', 'client_emails_history', 'contact_links',
        'client_orders_link', 'locale_text',
        'kind', 'sourcing_details',
    )
    actions = (
        'take_in_work', 'mark_waiting_client', 'mark_price_sent', 'mark_agreed', 'mark_paid',
        'mark_purchased', 'mark_shipped', 'mark_done',
    )
    # Числа у каждой закладки фильтров: сколько заявок в каждой отметке и по каждой причине
    # (с учётом остальных выбранных фильтров, например «Дата создания»)
    show_facets = admin.ShowFacets.ALWAYS

    fieldsets = (
        (_('Обработка заявки'), {'fields': (
            'processing_status', 'processing_fail_reason', 'assigned_to', 'processing_history',
            'client_emails_history',
        )}),
        (None, {'fields': ('number', 'kind', 'import_restriction_banner', 'user', 'status')}),
        (_('Суммы'), {'fields': ('subtotal_amount', 'shipping_amount', 'discount_amount', 'total_amount', 'currency', 'promo_code')}),
        (_('Контакты'), {'fields': (
            'contact_links', 'client_orders_link',
            'contact_name', 'contact_phone', 'contact_email', 'contact_channel', 'contact_username', 'locale_text',
        )}),
        (_('Доставка'), {'fields': ('shipping_address', 'shipping_address_text', 'shipping_method', 'tracking_number', 'tracking_url')}),
        (_('Оплата и документы'), {'fields': ('payment_method', 'payment_status', 'receipt_link')}),
        (_('Дополнительно'), {'fields': ('comment',)}),
        (_('Даты'), {'fields': ('created_at', 'updated_at')}),
    )
    
    inlines = [OrderItemInline]

    @admin.display(description=_('Способ оплаты'), ordering='payment_method')
    def payment_method_text(self, obj):
        from .services import PAYMENT_METHOD_TRANSLATIONS

        return PAYMENT_METHOD_TRANSLATIONS['ru'].get(obj.payment_method, obj.payment_method) or '—'

    @admin.display(description=_('Язык оформления'))
    def locale_text(self, obj):
        return {'ru': 'Русский', 'en': 'Английский'}.get(obj.locale, obj.locale) or '—'

    @staticmethod
    def _restricted_items(obj):
        """Позиции с лекарствами, запрещёнными к ввозу в РФ/СНГ (TD-024): доставку решает менеджер."""
        # Позиции с product__medicine_item предзагружены в get_queryset — без запроса на строку
        return [
            item for item in obj.items.all()
            if item.product_id and getattr(getattr(item.product, 'medicine_item', None), 'import_restricted_countries', '')
        ]

    @admin.display(description=_('Ввоз'))
    def import_restriction_badge(self, obj):
        items = self._restricted_items(obj)
        if not items:
            return ''
        return format_html(
            '<span style="padding:2px 6px;border-radius:6px;background:#f8d7da;color:#842029;font-weight:700;">'
            '⛔ {} поз.</span>', len(items),
        )

    @admin.display(description=_('Ограничение ввоза'))
    def import_restriction_banner(self, obj):
        items = self._restricted_items(obj) if obj and obj.pk else []
        if not items:
            return '—'
        rows = format_html_join(
            '', '<li>{} — {}</li>',
            ((item.product_name, item.product.medicine_item.import_restricted_countries.replace(',', ', ')) for item in items),
        )
        return format_html(
            '<div style="padding:10px 14px;border-radius:8px;background:#f8d7da;color:#842029;">'
            '<b>⛔ В заявке препараты, запрещённые или ограниченные к ввозу.</b> Проверьте страну доставки: '
            'в страну из списка не отправлять без решения ответственного.<ul style="margin:6px 0 0 18px">{}</ul></div>',
            rows,
        )

    @staticmethod
    def _is_sourcing(obj) -> bool:
        return obj is not None and obj.kind == Order.Kind.SOURCING

    @admin.display(description=_('Тип'), ordering='kind')
    def kind_badge(self, obj):
        if not self._is_sourcing(obj):
            return obj.get_kind_display()
        return format_html(
            '<span style="padding:2px 8px;border-radius:6px;background:#e7f1ff;color:#084298;font-weight:600;'
            'white-space:nowrap;">{}</span>', obj.get_kind_display(),
        )

    @admin.display(description=_('Чек (PDF)'))
    def receipt_link(self, obj):
        if not obj or not obj.pk or not obj.receipt_url:
            return '—'
        return _new_tab_link(reverse('admin:orders_order_receipt_pdf', args=[obj.pk]), _('Открыть чек'))

    def get_urls(self):
        custom_urls = [
            path(
                '<int:pk>/receipt.pdf',
                self.admin_site.admin_view(self.receipt_pdf_view),
                name='orders_order_receipt_pdf',
            ),
        ]
        return custom_urls + super().get_urls()

    def receipt_pdf_view(self, request, pk):
        """Чек отдаёт админка по правам, а не публичная ссылка CDN: в чеке ФИО,
        адрес и состав заявки."""
        from apps.catalog.utils.r2_utils import get_r2_client
        from django.conf import settings

        from .services import get_receipt_filename, get_receipt_storage_key

        order = self.get_object(request, str(pk))
        if order is None or not order.receipt_url:
            raise Http404
        if not self.has_view_permission(request, order):
            raise PermissionDenied
        try:
            stored = get_r2_client().get_object(
                Bucket=settings.R2_CONFIG['bucket_name'], Key=get_receipt_storage_key(order),
            )
        except Exception as exc:
            logger.warning('Receipt PDF is unavailable for order_id=%s: %s', order.pk, type(exc).__name__)
            raise Http404 from exc
        response = HttpResponse(stored['Body'].read(), content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{get_receipt_filename(order)}"'
        response['Cache-Control'] = 'private, no-store'
        return response

    @admin.display(description=_('Что ищет клиент'))
    def sourcing_details(self, obj):
        req = SourcingRequest.objects.filter(order=obj).first() if obj and obj.pk else None
        if req is None:
            return '—'
        rows = []
        if req.source_url:
            rows.append((_('Ссылка'), _new_tab_link(req.source_url, req.source_url)))
        if req.image:
            rows.append((_('Фото'), format_html(
                '<a href="{0}" target="_blank" rel="noopener noreferrer">'
                '<img src="{0}" alt="" style="max-height:240px;max-width:320px"></a>',
                reverse('admin:orders_sourcingrequest_photo', args=[req.pk]),
            )))
        if req.comment:
            rows.append((_('Комментарий клиента'), req.comment))
        rows.append((_('Количество'), req.quantity))
        return format_html_join('', '<div style="margin:4px 0"><b>{}:</b> {}</div>', rows)

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if self._is_sourcing(obj):
            # Ссылка, фото и слова клиента — сразу под блоком обработки
            return (fieldsets[0], (_('Что ищет клиент'), {'fields': ('sourcing_details',)}), *fieldsets[1:])
        return fieldsets

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if self._is_sourcing(obj):
            # Валюту цены найденного товара выбирает менеджер
            return tuple(name for name in fields if name != 'currency')
        return fields

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        order = form.instance
        if not self._is_sourcing(order):
            return
        # Цена позиций вписана вручную: суммы позиций и заявки считаем от неё
        # Запросом, а не order.items: у заявки со страницы позиции предзагружены до сохранения формы
        subtotal = Decimal('0')
        for item in OrderItem.objects.filter(order=order):
            total = item.price * item.quantity
            if item.total != total:
                item.total = total
                item.save(update_fields=['total'])
            subtotal += total
        order.subtotal_amount = subtotal
        order.total_amount = subtotal + order.shipping_amount - order.discount_amount
        order.save(update_fields=['subtotal_amount', 'total_amount'])

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if self._is_sourcing(obj) and 'contact_phone' in form.base_fields:
            # В форме «Найдём товар» телефон необязателен, если клиент оставил ник
            form.base_fields['contact_phone'].required = False
        from .services import (
            PAYMENT_METHOD_TRANSLATIONS, PAYMENT_STATUS_TRANSLATIONS, SHIPPING_METHOD_TRANSLATIONS,
        )
        for name, labels in (
            ('shipping_method', SHIPPING_METHOD_TRANSLATIONS['ru']),
            ('payment_method', PAYMENT_METHOD_TRANSLATIONS['ru']),
            ('payment_status', PAYMENT_STATUS_TRANSLATIONS['ru']),
        ):
            if name in form.base_fields:
                form.base_fields[name] = _code_choice_field(
                    form.base_fields[name], getattr(obj, name, '') if obj else '', labels,
                )
        field = form.base_fields.get('assigned_to')
        if field is not None:
            # Ответственный — по имени; создавать и править пользователей отсюда не нужно
            field.label_from_instance = _staff_name
            widget = field.widget
            widget.can_add_related = widget.can_change_related = widget.can_delete_related = False
            widget.can_view_related = False
            # Сотрудники плюс текущий ответственный, даже если у него сняли доступ в админку:
            # иначе заявку не сохранить, пока не сменят ответственного
            current = obj.assigned_to_id if obj else None
            field.queryset = User.objects.filter(Q(is_staff=True) | Q(pk=current)).order_by('first_name', 'email')
        # Страница, открытая до «Взять в работу» коллеги, не должна откатить его отметку:
        # «изменено» считаем от значения на момент открытия страницы (скрытое поле), а не от базы
        for name in ('processing_status', 'processing_fail_reason', 'assigned_to'):
            if name in form.base_fields:
                form.base_fields[name].show_hidden_initial = True
        return form

    def get_queryset(self, request):
        # Ранг нужен колонке «Обработка» для сортировки по клику; позиции с товаром и фото —
        # колонке «Состав» одним запросом на страницу
        items = (
            OrderItem.objects.select_related('product__medicine_item')
            .prefetch_related(
                'product__images', 'product__translations', 'product__medicine_item__gallery_images',
                # Лекарство уже пришло с select_related; остальные разделы — по запросу на тип
                *domain_record_prefetches(
                    'product', product_types=set(domain_models()) - {'medicines'}, with_photos=True,
                ),
            )
            .order_by('pk')
        )
        return (
            super().get_queryset(request)
            .annotate(processing_rank=_processing_rank())
            .prefetch_related(Prefetch('items', queryset=items))
        )

    def get_ordering(self, request):
        # Выражение, а не имя аннотации: эту сортировку берут и формы других админок со ссылкой
        # на заказ (позиции заказа, криптоплатежи), где аннотации нет
        return (_processing_rank().asc(), '-created_at')

    @admin.display(description=_('Обработка'), ordering='processing_rank')
    def processing_badge(self, obj):
        bg, fg = PROCESSING_COLORS.get(obj.processing_status, ('#e2e3e5', '#41464b'))
        badge = format_html(
            '<span style="padding:2px 8px;border-radius:6px;background:{};color:{};font-weight:600;white-space:nowrap;">'
            '{}</span>', bg, fg, obj.get_processing_status_display(),
        )
        stale = self._stale_for(obj)
        if stale is None:
            return badge
        hours = int(stale.total_seconds() // 3600)
        age = f'{hours} ч' if hours < 48 else f'{hours // 24} д'
        return format_html(
            '{}<br><span title="{}" style="display:inline-block;margin-top:3px;padding:1px 6px;border-radius:6px;'
            'background:#dc3545;color:#fff;font-weight:700;white-space:nowrap;">⏰ висит {}</span>',
            badge, _('Новая дольше суток или шаг в работе без изменений дольше 3 дней'), age,
        )

    @staticmethod
    def _stale_for(obj):
        """Сколько заявка «висит», если дольше порога; иначе None."""
        now = timezone.now()
        if obj.processing_status == PS.NEW and obj.created_at and now - obj.created_at > NEW_STALE_AFTER:
            return now - obj.created_at
        if (
            obj.processing_status in STALE_WITHOUT_CHANGES
            and obj.updated_at
            and now - obj.updated_at > IN_PROGRESS_STALE_AFTER
        ):
            return now - obj.updated_at
        return None

    @admin.display(description=_('Состав'))
    def items_summary(self, obj):
        items = list(obj.items.all())  # предзагружены в get_queryset
        if not items:
            return '—'
        rows = []
        for item in items[:ITEMS_SHOWN]:
            url = product_photo_url(item.product) if item.product_id else ''
            thumb = format_html(
                '<img src="{}" alt="" style="width:32px;height:32px;object-fit:cover;border-radius:4px;">', url,
            ) if url else format_html('<span style="display:inline-block;width:32px;"></span>')
            rows.append((thumb, item.product_name, Truncator(item.product_name).chars(32), item.quantity))
        more = len(items) - ITEMS_SHOWN
        tail = format_html('<div style="color:#666;">+{}</div>', more) if more > 0 else ''
        return format_html(
            '{}{}',
            format_html_join(
                '', '<div style="display:flex;align-items:center;gap:6px;margin:2px 0;white-space:nowrap;">'
                '{}<span title="{}">{} ×{}</span></div>', rows,
            ),
            tail,
        )

    @admin.display(description=_('Связь'))
    def contact_links_short(self, obj):
        return _contact_links(obj, short=True)

    @admin.display(description=_('Связаться'))
    def contact_links(self, obj):
        return _contact_links(obj) if obj and obj.pk else '—'

    @admin.display(description=_('Другие заявки клиента'))
    def client_orders_link(self, obj):
        if not obj or not obj.pk:
            return '—'
        count = _client_orders(Order.objects.all(), obj).count()
        if not count:
            return _('Других заявок нет')
        url = f"{reverse('admin:orders_order_changelist')}?{ClientOrdersFilter.parameter_name}={obj.pk}"
        return _new_tab_link(url, f'У этого клиента ещё {count} {_orders_word(count)}')

    @admin.display(description=_('Ответственный'), ordering='assigned_to__email')
    def assigned_to_name(self, obj):
        return _staff_name(obj.assigned_to)

    @admin.display(description=_('История обработки'))
    def processing_history(self, obj):
        if not obj or not obj.pk:
            return '—'
        events = obj.processing_events.select_related('actor', 'old_assigned_to', 'new_assigned_to')
        rows = []
        for event in events:
            parts = []
            if event.old_status != event.new_status:
                parts.append(f'{event.get_old_status_display()} → {event.get_new_status_display()}')
            if event.old_reason != event.new_reason:
                parts.append(f'причина: {event.get_new_reason_display() or "не указана"}')
            if event.old_assigned_to_id != event.new_assigned_to_id:
                parts.append(f'ответственный: {_staff_name(event.new_assigned_to)}')
            when = timezone.localtime(event.created_at).strftime('%d.%m.%Y %H:%M')
            who = f'{event.actor_label} (из Telegram)' if event.actor_label else _staff_name(event.actor)
            rows.append((when, who, '; '.join(parts)))
        if not rows:
            return _('Пока не менялась')
        return format_html(
            '<ul style="margin:0;padding-left:18px">{}</ul>',
            format_html_join('', '<li>{} — <b>{}</b>: {}</li>', rows),
        )

    @admin.display(description=_('Письма клиенту из чата заявок'))
    def client_emails_history(self, obj):
        if not obj or not obj.pk:
            return '—'
        rows = [
            (
                timezone.localtime(email.sent_at).strftime('%d.%m.%Y %H:%M') if email.sent_at
                else _('отправка не подтверждена'),
                email.sent_by or '—', email.title, email.recipient, email.text,
            )
            for email in obj.client_emails.all()
        ]
        if not rows:
            return _('Писем не было')
        return format_html(
            '<ul style="margin:0;padding-left:18px">{}</ul>',
            format_html_join(
                '',
                '<li>{} — <b>{}</b> (из Telegram): «{}» на {}'
                '<details><summary>Текст письма</summary><div style="white-space:pre-wrap">{}</div></details></li>',
                rows,
            ),
        )

    def _run_processing_action(self, request, queryset, status, take=False):
        changed = change_processing(queryset.values_list('pk', flat=True), actor=request.user, status=status, take=take)
        self.message_user(request, _('Изменено заявок: %(count)s') % {'count': changed})

    @admin.action(description=_('Взять в работу (я ответственный)'), permissions=['change'])
    def take_in_work(self, request, queryset):
        self._run_processing_action(request, queryset, PS.IN_PROGRESS, take=True)

    @admin.action(description=_('Отметить: написали клиенту — ждём ответа'), permissions=['change'])
    def mark_waiting_client(self, request, queryset):
        self._run_processing_action(request, queryset, PS.WAITING_CLIENT)

    @admin.action(description=_('Отметить: назвали цену — ждём решения'), permissions=['change'])
    def mark_price_sent(self, request, queryset):
        self._run_processing_action(request, queryset, PS.PRICE_SENT)

    @admin.action(description=_('Отметить: клиент согласен — ждём оплату'), permissions=['change'])
    def mark_agreed(self, request, queryset):
        self._run_processing_action(request, queryset, PS.AGREED)

    @admin.action(description=_('Отметить: оплачено — закупаем'), permissions=['change'])
    def mark_paid(self, request, queryset):
        self._run_processing_action(request, queryset, PS.PAID)

    @admin.action(description=_('Отметить: закупили — ждём отправки'), permissions=['change'])
    def mark_purchased(self, request, queryset):
        self._run_processing_action(request, queryset, PS.PURCHASED)

    @admin.action(description=_('Отметить: отправлено'), permissions=['change'])
    def mark_shipped(self, request, queryset):
        self._run_processing_action(request, queryset, PS.SHIPPED)

    @admin.action(description=_('Отметить завершённой'), permissions=['change'])
    def mark_done(self, request, queryset):
        self._run_processing_action(request, queryset, PS.DONE)

    def save_model(self, request, obj, form, change):
        changed_data = getattr(form, 'changed_data', [])
        old = (PS.NEW, None, '')
        if change:
            old = Order.objects.filter(pk=obj.pk).values_list(
                'processing_status', 'assigned_to_id', 'processing_fail_reason',
            ).first() or old
            # Страница могла быть открыта до действия из списка: нетронутые поля берём из базы,
            # а не из устаревшей формы, иначе «Взять в работу» коллеги откатится
            if 'processing_status' not in changed_data:
                obj.processing_status = old[0]
            if 'assigned_to' not in changed_data:
                obj.assigned_to_id = old[1]
            if 'processing_fail_reason' not in changed_data:
                obj.processing_fail_reason = old[2]
        auto_assign(obj, actor=request.user, old_status=old[0])
        super().save_model(request, obj, form, change)
        log_processing_change(
            obj, actor=request.user,
            old_status=old[0], old_assigned_to_id=old[1], old_reason=old[2],
        )
        # Менеджер сменил статус — уведомляем клиента (Telegram/email) после коммита.
        # По заявке «Найти товар» клиенту автоматически ничего не уходит: её нет в его профиле
        if change and 'status' in getattr(form, 'changed_data', []) and not self._is_sourcing(obj):
            order_id, status = obj.pk, obj.status
            transaction.on_commit(lambda: notify_order_status_changed.delay(order_id, status))


@admin.register(OrderItem)
class OrderItemAdmin(OrderItemLinksMixin, admin.ModelAdmin):
    """Админка для позиций заказа."""
    autocomplete_fields = ('product',)
    list_display = (
        'item_preview',
        'order',
        'product',
        'item_links',
        'product_name',
        'chosen_size',
        'price',
        'quantity',
        'total',
        'source_parser',
        'supplier_confirmation_required',
    )
    search_fields = (
        'order__number',
        'product__name',
        'product_name',
        'source_external_sku',
        'source_url',
    )
    ordering = ('order',)
    readonly_fields = (
        'item_preview',
        'item_links',
        'price',
        'total',
        'source_parser',
        'source_domain',
        'source_url',
        'source_external_product_id',
        'source_external_sku',
        'source_variant_key',
        'source_size_key',
        'source_selected_options',
        'source_price',
        'source_currency',
        'source_availability_status',
        'source_stock_precision',
        'source_stock_quantity',
        'source_checked_at',
        'supplier_confirmation_required',
    )

    def get_queryset(self, request):
        return (
            super().get_queryset(request)
            .select_related('order', 'product')
            .prefetch_related(*product_photo_prefetch())
        )


@admin.register(PromoCode)
class PromoCodeAdmin(admin.ModelAdmin):
    """Админка для промокодов."""
    list_display = ('code', 'discount_type', 'discount_value', 'min_amount', 'used_count', 'max_uses', 'is_active', 'valid_from', 'valid_to')
    list_filter = ('discount_type', 'is_active', 'valid_from', 'valid_to')
    search_fields = ('code', 'description')
    ordering = ('-created_at',)
    readonly_fields = ('used_count', 'created_at', 'updated_at', 'money_overview')
    
    fieldsets = (
        (None, {'fields': ('code', 'description', 'is_active')}),
        (_('Discount'), {'fields': ('discount_type', 'discount_value', 'max_discount', 'min_amount', 'money_overview')}),
        (_('Usage'), {'fields': ('max_uses', 'used_count')}),
        (_('Validity'), {'fields': ('valid_from', 'valid_to')}),
        (_('Timestamps'), {'fields': ('created_at', 'updated_at')}),
    )

    def money_overview(self, obj: PromoCode):
        currencies = ['RUB', 'USD', 'EUR', 'TRY', 'KZT']
        lines = []

        for cur in currencies:
            try:
                min_amount = obj.get_min_amount(cur)
                max_discount = obj.get_max_discount(cur)
                fixed_value = obj.get_fixed_discount_value(cur)

                parts = [f"min: {min_amount:.2f} {cur}"]
                if obj.discount_type == PromoCode.DiscountType.FIXED and fixed_value is not None:
                    parts.append(f"fixed: {fixed_value:.2f} {cur}")
                if max_discount is not None:
                    parts.append(f"max: {max_discount:.2f} {cur}")
                lines.append(' / '.join(parts))
            except Exception as exc:
                logger.warning(
                    "Promo code %s: amounts in %s unavailable: %s: %s",
                    obj.pk, cur, type(exc).__name__, exc,
                )
                continue

        return "\n".join(lines) if lines else ""

    money_overview.short_description = _('Amounts (converted)')
    
    def get_readonly_fields(self, request, obj=None):
        """Сделать used_count редактируемым только при создании."""
        if obj:
            return self.readonly_fields
        return ('used_count', 'created_at', 'updated_at', 'money_overview')


@admin.register(SourcingRequest)
class SourcingRequestAdmin(admin.ModelAdmin):
    """Заявки «Найдём товар по ссылке или фото»."""

    list_display = ('id', 'state', 'contact_name', 'contact_phone', 'contact_channel', 'short_url', 'quantity', 'created_at')
    list_filter = ('status', 'contact_channel', 'created_at')
    list_select_related = ('order',)
    search_fields = ('contact_name', 'contact_phone', 'contact_email', 'contact_username', 'source_url', 'comment')
    readonly_fields = ('user', 'image_preview', 'contact_links', 'locale', 'created_at', 'updated_at', 'state')
    fieldsets = (
        (None, {'fields': ('state', 'status', 'manager_comment')}),
        (_('Request'), {'fields': ('source_url', 'image_preview', 'comment', 'quantity')}),
        (_('Contact'), {'fields': ('contact_links', 'user', 'contact_name', 'contact_phone', 'contact_email', 'contact_channel', 'contact_username')}),
        (_('Timestamps'), {'fields': ('locale', 'created_at', 'updated_at')}),
    )

    @admin.display(description=_('Где ведётся'))
    def state(self, obj):
        """Новые заявки ведутся в «Заказах»: показываем их отметку и ссылку; у старых — прежний статус."""
        if not obj or not obj.pk:
            return '—'
        if not obj.order_id:
            return obj.get_status_display()
        return format_html(
            '<a href="{}">Заказы: №{}</a> — {}',
            reverse('admin:orders_order_change', args=[obj.order_id]),
            obj.order.number, obj.order.get_processing_status_display(),
        )

    @admin.display(description=_('Ссылка'))
    def short_url(self, obj):
        if not obj.source_url:
            return '—'
        return format_html('<a href="{}" target="_blank" rel="noopener noreferrer">{}</a>', obj.source_url, obj.source_url[:50])

    @admin.display(description=_('Превью'))
    def image_preview(self, obj):
        if not obj.image:
            return '—'
        return format_html(
            '<img src="{}" style="max-height:240px;max-width:320px" />',
            reverse('admin:orders_sourcingrequest_photo', args=[obj.pk]),
        )

    def get_urls(self):
        custom_urls = [
            path(
                '<int:pk>/photo/',
                self.admin_site.admin_view(self.photo_view),
                name='orders_sourcingrequest_photo',
            ),
        ]
        return custom_urls + super().get_urls()

    def photo_view(self, request, pk):
        """Фото клиента отдаёт админка по правам, а не публичная ссылка CDN."""
        if not (self.has_view_permission(request) or request.user.has_perm('orders.view_order')):
            raise PermissionDenied
        req = SourcingRequest.objects.filter(pk=pk).first()
        if req is None or not req.image:
            raise Http404
        try:
            image_file = req.image.open('rb')
        except Exception as exc:
            logger.warning('Sourcing photo is unavailable for request_id=%s: %s', req.pk, type(exc).__name__)
            raise Http404 from exc
        response = FileResponse(image_file, content_type='image/jpeg')
        response['Cache-Control'] = 'private, no-store'
        return response

    @admin.display(description=_('Связаться'))
    def contact_links(self, obj):
        return _contact_links(obj) if obj and obj.pk else '—'
