"""«Черновик ИИ»: Claude готовит менеджеру черновик ответа клиенту по заявке.

Кнопка под уведомлением о заявке в Telegram-чате заявок (apps/orders/telegram_buttons.py) ставит
фоновую задачу; задача собирает данные заявки без контактов клиента, даёт Claude функции нашего
каталога (только чтение), проверяет ответ кодом и показывает черновик и сводку для менеджера
внутри сообщения заявки (apps/orders/chat_text.py). Клиенту бот не пишет: текст копирует и
отправляет менеджер.

Что уходит в Claude: товары, количества, цены и суммы заявки, язык, «Россия / вне России», страна и
город сохранённого адреса, комментарий без телефонов, e-mail и ников. Имя и номер заявки
подставляются в готовый текст уже у нас. Аналоги лекарств отбирает код (то же вещество, та же
дозировка, та же форма), модель только выбирает из готового списка.

Включение, лимиты и модель — settings.ORDER_AI_DRAFT; расход каждого черновика — запись AIRun
(«AI-прогоны» в админке). Описание — docs/ORDER_PROCESSING.md, «Черновик ИИ».
"""

from __future__ import annotations

import copy
import json
import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

import anthropic
from django.conf import settings
from django.core.cache import cache
from django.db.models import Sum
from django.utils import timezone

from .client_messages import build_client_message, is_abroad
from .contacts import message_locale
from .models import ClientMessageTemplate, Order

logger = logging.getLogger(__name__)

HEADER = "✉️ Черновик ИИ — проверьте перед отправкой"
ANALOGS_HEADER = "✉️ Черновик ИИ: аналоги (второе сообщение, по желанию) — проверьте перед отправкой"
PENDING = "🤖 Готовлю черновик ИИ…"
LOCK_SECONDS = 10 * 60
SEARCH_LIMIT = 8
ANALOG_LIMIT = 5
MAX_TOKENS = 8000
CLIENT_TEXT_LIMIT = 3000
# Модели, у которых есть серверная подстраховка на случай отказа (fallbacks="default")
FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2")
# Запасная цена за 1M токенов, если модели нет в AI_CONFIG["PRICING"]: лимит не должен обнуляться
UNKNOWN_PRICE = {"input": 10.0, "cached_input": 1.0, "output": 50.0}


class DraftError(Exception):
    """Черновик не получился; текст — для менеджера, простыми словами. spent — уже потрачено."""

    def __init__(self, message: str, spent: Decimal = Decimal("0")):
        super().__init__(message)
        self.spent = spent


def draft_settings() -> dict:
    return {
        "ENABLED": False, "MODEL": "claude-sonnet-5-5", "EFFORT": "medium",
        "MAX_USD_PER_DRAFT": 0.5, "MAX_USD_PER_DAY": 5.0, "MAX_STEPS": 8,
        "CHANNEL_URL": "https://t.me/mudaroba_store",
        **(getattr(settings, "ORDER_AI_DRAFT", None) or {}),
    }


def is_enabled() -> bool:
    return bool(draft_settings()["ENABLED"])


def lock_key(order_id) -> str:
    return f"order_ai_draft:{order_id}"


def spent_today() -> Decimal:
    """Сколько черновики стоили с начала суток (по времени сайта)."""
    from apps.ai.models import AIRun

    start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    total = AIRun.objects.filter(kind=AIRun.Kind.ORDER_DRAFT, created_at__gte=start).aggregate(s=Sum("cost_usd"))["s"]
    return total or Decimal("0")


def day_limit_reached() -> bool:
    """Новый черновик не начинается, если вместе с его пределом сутки выйдут за лимит."""
    conf = draft_settings()
    return spent_today() + Decimal(str(conf["MAX_USD_PER_DRAFT"])) > Decimal(str(conf["MAX_USD_PER_DAY"]))


# --- данные заявки без персональных данных ------------------------------------------------------

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_CONTACT_LINK_RE = re.compile(r"(?:https?://)?(?:t\.me|wa\.me|api\.whatsapp\.com|telegram\.me)/\S*", re.IGNORECASE)
_NICK_RE = re.compile(r"(?<![\w.])@[A-Za-z0-9_]{3,}")
# Телефон: 7+ цифр подряд с пробелами, скобками, дефисами, с «+» или без
_PHONE_RE = re.compile(r"\+?\d[\d\s()\-]{5,}\d")


def redact_contacts(text: str) -> str:
    """Комментарий без телефонов, e-mail, ников и ссылок на мессенджеры."""
    text = _EMAIL_RE.sub("[e-mail]", text or "")
    text = _CONTACT_LINK_RE.sub("[контакт]", text)
    text = _NICK_RE.sub("[контакт]", text)
    return _PHONE_RE.sub(
        lambda m: "[телефон]" if len(re.sub(r"\D", "", m.group(0))) >= 7 else m.group(0), text
    )


def _region(order) -> dict:
    """Россия / вне России (как у готовых сообщений) и страна с городом сохранённого адреса — без улицы."""
    region = {"region": "вне России" if is_abroad(order) else "Россия"}
    saved = order.shipping_address if order.shipping_address_id else None
    if saved is not None:
        region.update({k: v for k, v in (("country", saved.country), ("city", saved.city)) if v})
    return region


def delivery_template_key(order) -> str:
    method = (order.shipping_method or "").lower()
    if "air" in method or "авиа" in method:
        return ClientMessageTemplate.Key.DELIVERY_AIR
    if "ground" in method or "назем" in method:
        return ClientMessageTemplate.Key.DELIVERY_GROUND
    return ""


NUMBER_MARK = "{номер}"


def delivery_template(order) -> tuple[str, str]:
    """(ключ, текст готового сообщения о доставке) без имени и номера заявки; ("", "") — шаблона нет.

    Номер заменён меткой {номер}, имя убрано («Здравствуйте!»): их вставляет finalize_text.
    """
    key = delivery_template_key(order)
    if not key:
        return "", ""
    anonymous = copy.copy(order)
    anonymous.contact_name = ""
    anonymous.number = NUMBER_MARK
    text, _abroad = build_client_message(key, anonymous)
    return (key, text) if text else ("", "")


SOURCE_AVAILABILITY = {
    "in_stock": "в наличии", "limited": "ограниченный остаток", "out_of_stock": "нет в наличии",
    "discontinued": "снят с продажи", "unknown": "неизвестно", "source_unreachable": "источник не ответил",
    "unsupported": "проверка не поддерживается",
}


def _source_check(item) -> dict | None:
    """Наличие у источника, проверенное сайтом при оформлении заявки (позиция заявки). Цену источника —
    закупочную — в Claude не отдаём: её клиенту называть нельзя."""
    if not item.source_checked_at and not item.source_availability_status:
        return None
    return {
        "availability": SOURCE_AVAILABILITY.get(item.source_availability_status, item.source_availability_status or "неизвестно"),
        "checked_at": timezone.localtime(item.source_checked_at).strftime("%d.%m.%Y") if item.source_checked_at else None,
        "supplier_confirmation_required": item.supplier_confirmation_required,
    }


def _money(value) -> str | None:
    return None if value in (None, "") else str(value)


def order_payload(order, catalog, analog_groups=None) -> dict:
    """Всё, что о заявке уходит в Claude. Контактов клиента здесь нет — это проверяет тест.

    analog_groups — аналоги, найденные кодом (find_order_analogs): Claude видит только их число,
    сам список уходит вторым черновиком.
    """
    found = {group["for_product"]["id"]: len(group["analogs"]) for group in analog_groups or []}
    items = []
    for item in order.items.all():
        row = {
            "product_name": " ".join(item.product_name.split()),
            "size": item.chosen_size or None,
            "quantity": item.quantity,
            "price_in_order": _money(item.price) if item.price else None,
            "line_total": _money(item.total) if item.price else None,
        }
        row["source_check_at_order"] = _source_check(item)
        row["catalog"] = catalog.card(item.product) if item.product_id and item.product else None
        if row["catalog"]:
            row["analogs_found"] = found.get(item.product_id, 0)
        items.append(row)
    method = (order.shipping_method or "").lower()
    return {
        "kind": "find_product_request" if order.kind == Order.Kind.SOURCING else "cart",
        "language": message_locale(order.locale),
        "currency": order.currency,
        "items": items,
        "subtotal": _money(order.subtotal_amount),
        "shipping": {"method": method or None, "amount": _money(order.shipping_amount) if order.shipping_amount else None},
        "discount": _money(order.discount_amount) if order.discount_amount else None,
        "total": _money(order.total_amount),
        "client_comment": redact_contacts(order.comment).strip() or None,
        **_region(order),
    }


# --- функции каталога (только чтение) ----------------------------------------------------------


def _doses(text) -> list[str]:
    from apps.ai.services.medicine_fact_check import extract_doses

    return sorted(f"{number} {unit}" for number, unit in extract_doses(text))


def _norm(value) -> str:
    return " ".join(str(value or "").casefold().split())


@dataclass
class Catalog:
    """Функции каталога для Claude. Цена — как на витрине, в валюте заявки."""

    currency: str
    analogs: dict = field(default_factory=dict)  # id аналога → {for, cheaper, original_available}

    # Карточка товара

    def _domain(self, product):
        from apps.catalog.domain_sync import domain_models

        model = domain_models().get(str(product.product_type or "").replace("-", "_"))
        if model is None:
            return None
        return model.objects.filter(base_product_id=product.pk).defer("external_data").first()

    def showcase_price(self, priced, product) -> Decimal | None:
        """Цена витрины: курс и наценка сайта, как у корзины (cart_source_verification)."""
        if not priced.price:
            return None
        from apps.catalog.utils.currency_converter import currency_converter
        from apps.catalog.utils.product_markup import apply_product_markup

        source_currency = priced.currency or "TRY"
        try:
            _, _, with_margin = currency_converter.convert_price(priced.price, source_currency, self.currency, apply_margin=True)
            price = apply_product_markup(with_margin, product, priced.price, source_currency)
            return Decimal(str(price)).quantize(Decimal("0.01"))
        except (ValueError, InvalidOperation, ArithmeticError):
            logger.warning("order_ai_draft: no price conversion %s → %s for product %s", source_currency, self.currency, product.pk)
            return None

    def card(self, product) -> dict:
        domain = self._domain(product)
        priced = domain if domain is not None and domain.price else product
        price = self.showcase_price(priced, product)
        available = bool(getattr(domain, "is_available", product.is_available)) and product.is_active
        card = {
            "id": product.pk,
            "name": product.name,
            "brand": getattr(product.brand, "name", None),
            "type": product.product_type,
            "category": getattr(product.category, "name", None),
            "price": str(price) if price is not None else None,
            "currency": self.currency if price is not None else None,
            "availability": "в продаже" if available else "нет в наличии",
        }
        if price is None:
            card["price_note"] = "цена по запросу"
        if product.product_type == "medicines" and domain is not None:
            card.update({
                "active_ingredient": domain.active_ingredient or None,
                "dosage_form": domain.get_dosage_form_display() if domain.dosage_form else None,
                "strength": _doses(f"{domain.name} {product.name}") or None,
                "package": domain.volume or None,
                "prescription_required": domain.prescription_required,
                "hospital_medicine": domain.is_hospital,
                "import_restricted_countries": [c for c in (domain.import_restricted_countries or "").split(",") if c] or None,
            })
        elif domain is not None and getattr(domain, "volume", None):
            card["package"] = domain.volume
        return card

    def _products(self):
        from apps.catalog.models import Product
        from apps.catalog.querysets import non_public_shadow_product_q

        return (
            Product.objects.filter(is_active=True)
            .exclude(id__in=Product.objects.filter(non_public_shadow_product_q()).values("id"))
            .select_related("brand", "category")
        )

    def search(self, query: str) -> list[dict]:
        from apps.catalog.product_search import filter_by_search, order_by_relevance, search_plan

        query = " ".join(str(query or "").split())[:100]
        if len(query) < 2:
            return []
        plan = search_plan(query)
        found = order_by_relevance(filter_by_search(self._products(), query, plan=plan), query, plan=plan)
        return [self.card(product) for product in found[:SEARCH_LIMIT]]

    def get(self, product_id) -> dict | None:
        product = self._products().filter(pk=product_id).first()
        return self.card(product) if product else None

    # Аналоги: отбор делает код

    def find_analogs(self, product_id) -> dict:
        product = self._products().filter(pk=product_id).first()
        if product is None:
            return {"error": "товар не найден"}
        original = self.card(product)
        if product.product_type == "medicines":
            candidates = self._medicine_candidates(product, original)
            rule = "то же действующее вещество, та же дозировка и та же лекарственная форма"
        elif product.product_type == "supplements":
            candidates = self._supplement_candidates(product)
            rule = "БАДы с тем же активным ингредиентом в продаже"
        else:
            # Не лекарства: похожие из той же категории — только если заказанного нет в продаже
            available = original["availability"] == "в продаже"
            candidates = [] if available else self._similar_candidates(product)
            rule = "товары той же категории в продаже"
        cards, names = [], {_norm(original["name"])}
        for candidate in candidates:
            card = self.card(candidate)
            if product.product_type == "medicines" and not self.is_strict_medicine_analog(original, card):
                continue
            # Варианты одной карточки с тем же названием — один раз
            if card["availability"] == "в продаже" and _norm(card["name"]) not in names:
                names.add(_norm(card["name"]))
                cards.append(card)
        cards.sort(key=lambda c: (Decimal(c["price"]) if c["price"] else Decimal("Infinity"), c["id"]))
        cards = cards[:ANALOG_LIMIT]
        original_price = Decimal(original["price"]) if original["price"] else None
        for card in cards:
            price = Decimal(card["price"]) if card["price"] else None
            card["cheaper_than_ordered"] = bool(price is not None and original_price is not None and price < original_price)
            self.analogs[card["id"]] = {
                "for": product.pk, "cheaper": card["cheaper_than_ordered"],
                "original_available": original["availability"] == "в продаже",
            }
        return {"for_product": original, "rule": rule, "analogs": cards}

    def _medicine_candidates(self, product, original) -> list:
        """Кандидаты — аналоги со страницы лекарства (medicine_reference.analog_candidates), в продаже.

        Страница показывает шире (код АТХ, группа SGK, ссылки источника); в черновик идут только
        те, что прошли is_strict_medicine_analog. Без вещества, формы или дозы у заказанного
        аналогов нет: лучше ничего, чем не то.
        """
        from apps.catalog.medicine_reference import analog_candidates

        domain = self._domain(product)
        if domain is None or not (
            _norm(original.get("active_ingredient")) and original.get("strength") and original.get("dosage_form")
        ):
            return []
        candidates, _refs = analog_candidates(domain)
        if candidates is None:
            return []
        ids = list(
            candidates.filter(is_available=True, base_product__isnull=False)
            .exclude(base_product_id=product.pk)
            .order_by("price", "id")
            .values_list("base_product_id", flat=True)[:50]
        )
        return list(self._products().filter(pk__in=ids))

    @staticmethod
    def is_strict_medicine_analog(original: dict, card: dict) -> bool:
        """Аналог лекарства — только то же вещество, та же дозировка и та же лекарственная форма."""
        ingredient = _norm(original.get("active_ingredient"))
        return bool(
            ingredient and ingredient == _norm(card.get("active_ingredient"))
            and original.get("dosage_form") and original.get("dosage_form") == card.get("dosage_form")
            and original.get("strength") and original.get("strength") == card.get("strength")
        )

    def _supplement_candidates(self, product) -> list:
        """БАД: тот же активный ингредиент; без ингредиента у заказанного — аналогов нет."""
        from apps.catalog.models import SupplementProduct

        domain = self._domain(product)
        ingredient = (getattr(domain, "active_ingredient", "") or "").strip()
        if not ingredient:
            return []
        ids = list(
            SupplementProduct.objects.filter(
                is_active=True, is_available=True, active_ingredient__iexact=ingredient, base_product__isnull=False,
            )
            .exclude(base_product_id=product.pk)
            .order_by("price", "id")
            .values_list("base_product_id", flat=True)[:ANALOG_LIMIT * 4]
        )
        return list(self._products().filter(pk__in=ids))

    def _similar_candidates(self, product) -> list:
        if not product.category_id:
            return []
        return list(
            self._products().filter(category_id=product.category_id, is_available=True)
            .exclude(pk=product.pk).order_by("price", "id")[:ANALOG_LIMIT * 2]
        )


# --- проверки ответа кодом ---------------------------------------------------------------------

_NUMBER_RE = re.compile(r"(?<![\w.,])\d+(?:[.,]\d+)?(?![\w])")


def _norm_number(raw: str) -> str:
    try:
        value = Decimal(raw.replace(",", "."))
    except InvalidOperation:
        return raw
    return format(value.normalize(), "f")


def numbers_in(text: str) -> set[str]:
    # «1 250,50» — тысячи через пробел: склеиваем перед поиском
    text = re.sub(r"(?<=\d)[  ](?=\d{3}(?!\d))", "", text or "")
    return {_norm_number(n) for n in _NUMBER_RE.findall(text)}


def conditions_lines(template_text: str) -> list[str]:
    """Строки утверждённых условий («Как всё проходит…» и дальше) — их черновик переносит дословно."""
    lines = [line.strip() for line in (template_text or "").splitlines() if line.strip()]
    for index, line in enumerate(lines):
        if line.startswith(("Как всё проходит", "How it works")):
            return lines[index:]
    return []


def check_draft(client_text: str, allowed_text: str, template_text: str) -> list[str]:
    """Замечания менеджеру: числа не из данных, изменённые условия доставки."""
    warnings = []
    allowed = numbers_in(allowed_text)
    unknown = sorted(numbers_in(client_text) - allowed, key=lambda n: (len(n), n))
    if unknown:
        warnings.append("В тексте числа, которых нет в данных заявки и каталога: " + ", ".join(unknown[:10]) + ". Проверьте их.")
    flat = " ".join(client_text.split())
    missing = [line for line in conditions_lines(template_text) if " ".join(line.split()) not in flat]
    if missing:
        warnings.append("Условия доставки переписаны не дословно, сверьте с готовым сообщением: «" + missing[0][:120] + "»")
    return warnings


def finalize_text(text: str, order) -> str:
    """Подставляет номер заявки и имя клиента — у нас, а не в Claude."""
    text = text.replace(NUMBER_MARK, str(order.number))
    name = " ".join((order.contact_name or "").split())
    if name:
        text = re.sub(r"^(Здравствуйте|Hello)!", lambda m: f"{m.group(1)}, {name}!", text, count=1)
    return text


CHANNEL_LINE = {
    "ru": "Подпишитесь на наш Telegram-канал, чтобы не потерять нас: {url}",
    "en": "Follow our Telegram channel so you don't lose touch with us: {url}",
}


def with_channel_link(text: str, locale: str) -> str:
    """Строка со ссылкой на наш Telegram-канал в конце черновика (просьба владельца 19.12.2026: сайт
    бывает недоступен, клиент не должен потеряться). Ссылка — ORDER_AI_DRAFT["CHANNEL_URL"]; пусто — строки нет."""
    url = str(draft_settings().get("CHANNEL_URL") or "").strip()
    if not url or url in text:
        return text
    return f"{text}\n\n{CHANNEL_LINE['en' if locale == 'en' else 'ru'].format(url=url)}"


def find_order_analogs(order, catalog: Catalog) -> list[dict]:
    """Аналоги к каждой позиции заявки — отбор кодом (Catalog.find_analogs); позиции без аналогов пропускаются."""
    groups, seen = [], set()
    for item in order.items.all():
        if not item.product_id or item.product_id in seen:
            continue
        seen.add(item.product_id)
        group = catalog.find_analogs(item.product_id)
        if group.get("analogs"):
            groups.append(group)
    return groups


ANALOG_WORDS = {
    "ru": {
        "intro_med": "Здравствуйте! По вашей заявке №{номер} в нашем каталоге есть аналоги — с тем же действующим "
                     "веществом, той же дозировкой и той же формой выпуска:",
        "intro": "Здравствуйте! По вашей заявке №{номер} в нашем каталоге есть похожие товары:",
        "for": "Вместо «{name}»{price}:",
        "available": "в продаже", "absent": "нет в продаже",
        "outro": "Цены и наличие — по данным каталога, наличие у поставщика подтвердим. "
                 "Если какой-то из вариантов интересен — напишите, и я пересчитаю заявку.",
    },
    "en": {
        "intro_med": "Hello! For your request No. {номер} our catalogue has equivalents — the same active "
                     "ingredient, the same strength and the same form:",
        "intro": "Hello! For your request No. {номер} our catalogue has similar items:",
        "for": "Instead of “{name}”{price}:",
        "available": "available", "absent": "not available",
        "outro": "Prices and availability are as per our catalogue; we will confirm availability with the supplier. "
                 "If any option interests you, let me know and I will update your request.",
    },
}


def analogs_text(groups: list[dict], locale: str) -> str:
    """Второй черновик — список аналогов. Собирает код из данных каталога, Claude его не пишет."""
    if not groups:
        return ""
    words = ANALOG_WORDS["en" if locale == "en" else "ru"]

    def price(card):
        return f"{card['price']} {card['currency']}" if card.get("price") else ("price on request" if locale == "en" else "цена по запросу")

    names = {}
    if locale == "en":
        # Английские названия, как в «Написать» и готовых сообщениях (order_item_names)
        from types import SimpleNamespace

        from .contacts import order_item_names

        cards = [group["for_product"] for group in groups] + [card for group in groups for card in group["analogs"]]
        rows = [SimpleNamespace(product_id=card["id"], product_name=card["name"]) for card in cards]
        names = {row.product_id: name for row, name in zip(rows, order_item_names(rows, "en"))}

    def name(card):
        return names.get(card["id"]) or card["name"]

    medicine = all(group["for_product"].get("type") == "medicines" for group in groups)
    lines = [words["intro_med" if medicine else "intro"]]
    for group in groups:
        original = group["for_product"]
        own = f" ({price(original)}, {words['available'] if original['availability'] == 'в продаже' else words['absent']})"
        lines += ["", words["for"].format(name=name(original), price=own)]
        for card in group["analogs"]:
            package = card.get("package") or ""
            package = f", {package}" if package and package not in name(card) else ""
            lines.append(f"• {name(card)}{package} — {price(card)}")
    lines += ["", words["outro"]]
    return "\n".join(lines)


# --- Claude ------------------------------------------------------------------------------------

SYSTEM_PROMPT = """Ты помогаешь менеджеру сайта Mudaroba (справочник и заказ товаров из Турции: лекарства, БАДы, одежда и др.) подготовить ответ клиенту по его заявке. Ответ клиенту отправит менеджер после проверки; ты пишешь только черновик.

Правила:
1. Цены, наличие, вещество, дозировку, форму и метку «Ввоз ограничен» бери только из данных заявки и результатов функций каталога. Ничего не придумывай и не пересчитывай новые итоговые суммы. Наличие: если у позиции есть source_check_at_order — это проверка у источника, которую сайт сделал при оформлении заявки, она главнее отметки каталога; иначе — «по данным каталога». Окончательно наличие у поставщика подтверждает менеджер.
2. Цену не скрывай: если она есть, называй её с валютой. Нет цены — «цена по запросу».
3. Лекарства: никогда не предлагай другое действующее вещество, «замену», «похожее действие» или советы по лечению — это медицинский совет, он запрещён.
4. Аналоги в черновик не вписывай — ни названий, ни цен: их список (код отобрал то же вещество, ту же дозировку и ту же форму) менеджер получит отдельным вторым черновиком. Если заказанного товара нет в продаже по данным каталога и у позиции analogs_found больше нуля — одной фразой предложи прислать варианты аналогов. Иначе аналоги не упоминай.
5. Если у товара есть import_restricted_countries и клиент в одной из этих стран (RU — Россия, KZ — Казахстан, UZ — Узбекистан) или страна неизвестна — честно напиши, что ввоз этого товара в страну ограничен законом, и не предлагай обходных путей.
6. Если дан «утверждённый текст о доставке», черновик строй на нём: приветствие и первую строку оставь как есть (метку {номер} не трогай, имя не добавляй), блок товаров замени своим (по каждой позиции: название, количество, цена по данным каталога, наличие, при необходимости метка ввоза), строки сумм оставь как есть, а всё начиная с «Как всё проходит» / «How it works» до конца перенеси дословно. Если текста о доставке нет — об условиях и сроках доставки ничего не пиши, менеджер допишет сам.
7. Язык черновика — язык заявки (ru — по-русски, en — по-английски). Тон вежливый и короткий, без «купить»: сайт не продаёт лекарства, он помогает их заказать.
8. Ответь на вопрос клиента из комментария, если ответ есть в данных; если нет — напиши, что менеджер уточнит.
9. Контактов клиента у тебя нет, и они не нужны.

Порядок работы: карточки заказанных товаров уже в данных заявки. При необходимости вызывай search_catalog и get_product (например, если клиент спрашивает о другом товаре). В конце обязательно вызови submit_draft: client_message — текст клиенту; manager_notes — 2–5 коротких пунктов по-русски для менеджера: что проверено, что найдено, на что обратить внимание (например, рецептурный препарат, метка ввоза, нет цены, нет в продаже)."""


def _tool(name, description, properties, required):
    return {
        "name": name,
        "description": description,
        "strict": True,
        "input_schema": {"type": "object", "properties": properties, "required": required, "additionalProperties": False},
    }


TOOLS = [
    _tool(
        "search_catalog",
        "Поиск в каталоге сайта по названию, бренду или действующему веществу. Возвращает до 8 товаров: id, "
        "название, цена на витрине в валюте заявки, наличие, для лекарств — вещество, дозировка, форма, "
        "упаковка и метка ограничения ввоза.",
        {"query": {"type": "string", "description": "Название, бренд или вещество"}},
        ["query"],
    ),
    _tool("get_product", "Карточка товара каталога по id.", {"product_id": {"type": "integer"}}, ["product_id"]),
    _tool(
        "submit_draft",
        "Сдать готовый черновик. Вызвать один раз в конце.",
        {
            "client_message": {"type": "string", "description": "Текст клиенту на языке заявки"},
            "manager_notes": {"type": "array", "items": {"type": "string"}, "description": "2–5 пунктов для менеджера по-русски"},
        },
        ["client_message", "manager_notes"],
    ),
]


def price_of(model: str) -> dict:
    pricing = settings.AI_CONFIG.get("PRICING") or {}
    price = pricing.get(model)
    if price is None:
        logger.warning("order_ai_draft: no price for %s — counting at the safe upper price", model)
    return price or UNKNOWN_PRICE


def usage_cost(usage, model: str) -> tuple[Decimal, dict]:
    """Стоимость одного ответа: запись в кэш — 1,25 цены входа, чтение — цена кэша."""
    price = price_of(model)
    tokens = {
        "input": int(getattr(usage, "input_tokens", 0) or 0),
        "cache_write": int(getattr(usage, "cache_creation_input_tokens", 0) or 0),
        "cache_read": int(getattr(usage, "cache_read_input_tokens", 0) or 0),
        "output": int(getattr(usage, "output_tokens", 0) or 0),
    }
    cost = (
        tokens["input"] * price["input"]
        + tokens["cache_write"] * price["input"] * 1.25
        + tokens["cache_read"] * price.get("cached_input", price["input"])
        + tokens["output"] * price["output"]
    ) / 1_000_000
    return Decimal(str(round(cost, 6))), tokens


def anthropic_client():
    return anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY, max_retries=2, timeout=120.0)


@dataclass
class Draft:
    client_text: str
    manager_notes: list
    warnings: list
    cost_usd: Decimal
    model: str
    steps: int
    tokens: dict
    analogs_text: str = ""


def _create(client, model: str, effort: str, messages: list):
    params = dict(
        model=model, max_tokens=MAX_TOKENS, system=SYSTEM_PROMPT, tools=TOOLS, messages=messages,
        thinking={"type": "adaptive"}, output_config={"effort": effort},
        # Системный промпт, функции и растущая переписка кэшируются между шагами одного черновика
        cache_control={"type": "ephemeral"},
    )
    if model in FALLBACK_MODELS:
        return client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **params)
    return client.messages.create(**params)


def _run_tool(catalog: Catalog, name: str, args: dict):
    if name == "search_catalog":
        return {"results": catalog.search(args.get("query", ""))}
    if name == "get_product":
        return catalog.get(args.get("product_id")) or {"error": "товар не найден"}
    return {"error": f"нет функции {name}"}


def generate_draft(order, client=None) -> Draft:
    """Черновик по заявке. Ошибки API, отказ и лимиты — DraftError с понятным текстом."""
    conf = draft_settings()
    if not settings.ANTHROPIC_API_KEY and client is None:
        raise DraftError("Не задан ключ Claude (ANTHROPIC_API_KEY) — черновик сделать нельзя.")
    model, effort = conf["MODEL"], conf["EFFORT"]
    per_draft = Decimal(str(conf["MAX_USD_PER_DRAFT"]))
    catalog = Catalog(currency=order.currency or "USD")
    analog_groups = find_order_analogs(order, catalog)
    payload = order_payload(order, catalog, analog_groups)
    template_key, template_text = delivery_template(order)
    intro = (
        "Данные заявки (JSON):\n" + json.dumps(payload, ensure_ascii=False, indent=1)
        + ("\n\nУтверждённый текст о доставке:\n<<<\n" + template_text + "\n>>>" if template_text else
           "\n\nУтверждённого текста о доставке для этого способа нет.")
    )
    allowed_text = intro
    messages = [{"role": "user", "content": intro}]
    client = client or anthropic_client()
    spent, steps = Decimal("0"), 0
    totals = {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
    used_model = model
    while True:
        if steps >= int(conf["MAX_STEPS"]):
            raise DraftError(f"Claude не закончил черновик за {steps} шагов. Расход ${spent:.4f}.", spent)
        if spent >= per_draft:
            raise DraftError(f"Достигнут лимит на один черновик (${per_draft}). Расход ${spent:.4f}.", spent)
        try:
            response = _create(client, model, effort, messages)
        except anthropic.AuthenticationError as exc:
            raise DraftError("Ключ Claude не принят — проверьте ANTHROPIC_API_KEY.", spent) from exc
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as exc:
            logger.warning("order_ai_draft: Claude error %s", type(exc).__name__)
            raise DraftError("Claude сейчас недоступен. Попробуйте позже.", spent) from exc
        steps += 1
        used_model = getattr(response, "model", None) or model
        cost, tokens = usage_cost(response.usage, used_model)
        spent += cost
        for key in totals:
            totals[key] += tokens[key]
        if response.stop_reason == "refusal":
            raise DraftError("Claude отказался готовить этот ответ — напишите клиенту сами.", spent)
        tool_uses = [block for block in response.content if block.type == "tool_use"]
        submit = next((block for block in tool_uses if block.name == "submit_draft"), None)
        if submit is not None:
            args = submit.input or {}
            text = str(args.get("client_message") or "").strip()
            if not text:
                raise DraftError("Claude вернул пустой черновик.", spent)
            first_line = next((line.strip() for line in template_text.splitlines() if line.strip()), "")
            if first_line and first_line not in text:
                # Приветствие шаблона («Здравствуйте! Это Mudaroba, по вашей заявке №…») модель иногда опускает
                # «Здравствуйте!» отдельной строкой заменяется полной строкой шаблона, а не дублируется
                text = re.sub(r"^(Здравствуйте|Hello)\s*!\s*", "", text)
                text = f"{first_line}\n\n{text}"
            warnings = check_draft(text, allowed_text, template_text)
            if spent > per_draft:
                warnings.append(f"Черновик стоил ${spent:.4f} — больше лимита ${per_draft} на один.")
            notes = [str(n).strip() for n in args.get("manager_notes") or [] if str(n).strip()]
            return Draft(
                text[:CLIENT_TEXT_LIMIT], notes[:6], warnings, spent, used_model, steps, totals,
                analogs_text(analog_groups, payload["language"]),
            )
        if response.stop_reason != "tool_use" or not tool_uses:
            if response.stop_reason == "pause_turn":
                messages.append({"role": "assistant", "content": response.content})
                continue
            # Ответ текстом без submit_draft — просим сдать через функцию
            messages.append({"role": "assistant", "content": response.content})
            messages.append({"role": "user", "content": "Сдай черновик вызовом submit_draft."})
            continue
        messages.append({"role": "assistant", "content": response.content})
        results = []
        for block in tool_uses:
            result = json.dumps(_run_tool(catalog, block.name, block.input or {}), ensure_ascii=False)
            # Числа черновика сверяются со всем, что Claude видел: заявка, шаблон, ответы функций
            allowed_text += "\n" + result
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": result})
        messages.append({"role": "user", "content": results})


def record_run(order, draft: Draft | None, error: str = "", spent: Decimal = Decimal("0"), requested_by: str = ""):
    """Запись в существующем учёте AI («AI-прогоны»): стоимость, модель, токены, черновик."""
    from apps.ai.models import AIRun

    now = timezone.now()
    report = {"order_id": order.pk, "order_number": order.number, "requested_by": requested_by}
    if draft is not None:
        report.update({
            "model": draft.model, "steps": draft.steps, "tokens": draft.tokens,
            "warnings": draft.warnings, "manager_notes": draft.manager_notes, "client_text": draft.client_text,
            "analogs_text": draft.analogs_text,
        })
    else:
        report["error"] = error
    return AIRun.objects.create(
        kind=AIRun.Kind.ORDER_DRAFT,
        status=AIRun.Status.FINISHED if draft is not None else AIRun.Status.FAILED,
        cost_usd=draft.cost_usd if draft is not None else spent,
        message=(f"Черновик ИИ по заявке №{order.number}" + (f": {error}" if error else ""))[:1000],
        report=report,
        started_at=now,
        finished_at=now,
    )


# --- Telegram ----------------------------------------------------------------------------------

TG_LIMIT = 4096


def draft_parts(order, draft: Draft, client_text: str) -> tuple[list, list]:
    """Сводка для менеджера и текст клиенту — части блока chat_text (текст, разметка)."""
    summary = [(HEADER, "bold"), (f" · заявка №{order.number}\n\n", None), ("Только для менеджера:", "bold"), ("\n", None)]
    lines = [f"• {note}" for note in draft.manager_notes] or ["• (Claude не оставил заметок)"]
    lines += [f"⚠️ {warning}" for warning in draft.warnings]
    summary += [
        ("\n".join(lines) + "\n", None),
        (
            f"Модель {draft.model}, шагов {draft.steps}, стоимость ${draft.cost_usd:.4f}. "
            "Цены и наличие — по данным каталога; у поставщика их подтверждаете вы.",
            "italic",
        ),
        ("\n\nНажмите на текст ниже — он скопируется. Клиенту отправляете вы, бот клиенту не пишет.", None),
    ]
    return summary, [(client_text, "pre")]


def analogs_parts(order, analogs: str) -> list:
    return [
        (ANALOGS_HEADER, "bold"),
        (
            f" · заявка №{order.number}\n"
            "Список собран кодом: для лекарств — то же вещество, та же дозировка и та же форма, в продаже.\n\n",
            None,
        ),
        (analogs[:TG_LIMIT - 400], "pre"),
    ]


def deliver_draft(order_id, chat_id, reply_to=None, requested_by: str = "", token: str = "") -> bool:
    """Фоновая задача кнопки: черновик в чат заявок. Заявка и её статусы не меняются.

    token — метка строки «Готовлю черновик ИИ…» в сообщении заявки: черновик или сообщение об
    ошибке встаёт на её место. Строки уже нет (скрыли, сменили статус, раскрыли другой текст),
    текст не влезает или кнопки стоят под чеком — уходит отдельным сообщением с кнопкой «Убрать».
    """
    from . import chat_email, chat_text
    from .telegram_buttons import _chat_rows

    order = None

    def inline(parts, rows=((),)) -> bool:
        nonlocal token
        new = chat_text.replace(chat_id, reply_to, token, order, parts, rows) if order is not None else ""
        token = new or token
        return bool(new)

    def separate(parts, rows=((),)) -> bool:
        # Строка «Готовлю…» в заявке больше не нужна: текст уходит отдельным сообщением
        nonlocal token
        chat_text.collapse(chat_id, reply_to, token)
        token = ""
        return chat_text.send_separate(chat_id, reply_to, order_id, parts, rows)

    def show(parts, rows=((),)) -> bool:
        return inline(parts, rows) or separate(parts, rows)

    try:
        order = (
            Order.objects.select_related("shipping_address")
            .prefetch_related("items__product__brand", "items__product__category")
            .filter(pk=order_id).first()
        )
        if order is None:
            show([("Черновик ИИ: заявка не найдена — возможно, её удалили.", None)])
            return False
        if not is_enabled():
            show([("Черновик ИИ выключен в настройках сайта.", None)])
            return False
        if day_limit_reached():
            show([("Черновик ИИ: дневной лимит расходов исчерпан — попробуйте завтра.", None)])
            return False
        try:
            draft = generate_draft(order)
        except DraftError as exc:
            record_run(order, None, str(exc), exc.spent, requested_by)
            show([(f"⚠️ Черновик ИИ по заявке №{order.number} не получился: {exc}\nЗаявка не изменилась.", None)])
            return False
        except Exception:
            logger.exception("order_ai_draft failed for order %s", order_id)
            record_run(order, None, "внутренняя ошибка", requested_by=requested_by)
            show([(f"⚠️ Черновик ИИ по заявке №{order.number} не получился из-за ошибки на сайте. Заявка не изменилась.", None)])
            return False
        record_run(order, draft, requested_by=requested_by)

        client_text = with_channel_link(finalize_text(draft.client_text, order), message_locale(order.locale))
        summary, body = draft_parts(order, draft, client_text)
        # На почту кнопкой уходит только основной текст; аналоги менеджер отправляет сам
        rows = chat_email.with_button(_chat_rows(order, client_text), order, client_text, "Черновик ИИ")
        # Аналоги — второй текст: менеджер отправит его, только если клиенту это нужно
        analogs = finalize_text(draft.analogs_text, order) if draft.analogs_text else ""
        extra = analogs_parts(order, analogs) if analogs else []
        if extra and inline(summary + body + [("\n\n", None)] + extra, rows):
            # Всё в одном блоке внутри сообщения заявки
            return True
        if chat_text.fits(summary + body):
            sent = show(summary + body, rows)
        else:
            # Даже отдельным сообщением не влезает: сводка и текст — два сообщения
            separate(summary)
            sent = separate(body, rows)
        if extra:
            # Аналоги в блок не влезли: отдельным сообщением
            chat_text.send_separate(chat_id, reply_to, order_id, extra, _chat_rows(order, analogs))
        return sent
    finally:
        cache.delete(lock_key(order_id))
