"""Кнопка «✉️ Отправить на почту» под текстом для клиента в Telegram-чате заявок.

Под раскрытым текстом (готовое сообщение клиенту, «Черновик ИИ») стоит кнопка, если у заявки есть
адрес почты. Нажатие ничего не отправляет: кнопки сменяются подтверждением с адресом получателя.
После «Да» фоновая задача шлёт клиенту ровно показанный текст — он лежит в кэше под меткой кнопки
и заново не собирается. Отправка записывается в OrderClientEmail (видно в админке заявки), в
сообщении заявки остаётся строка «✉️ Отправлено на почту с <адрес отправителя> …». Статусы заявки не меняются.
Включается переменной ORDER_CHAT_EMAIL_ENABLED. Описание — docs/ORDER_PROCESSING.md.
"""

import logging
import uuid
from email.utils import parseaddr

from django.conf import settings
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone

from . import chat_text
from .contacts import message_locale
from .models import Order, OrderClientEmail
from .services import get_order_customer_email

logger = logging.getLogger(__name__)

BUTTON = "✉️ Отправить на почту"
CONFIRM_BUTTON = "✅ Да, отправить на {}"
CANCEL_BUTTON = "✖ Отмена"
SENT_MARK = "\n\n✉️ Отправлено на почту "
SUBJECTS = {"ru": "Mudaroba: заявка №{}", "en": "Mudaroba: your request No. {}"}
GONE = "Этот текст уже свёрнут. Раскройте его заново и нажмите «Отправить на почту»."


def is_enabled() -> bool:
    return bool(getattr(settings, "ORDER_CHAT_EMAIL_ENABLED", False))


def _key(token: str) -> str:
    return f"order_chat_email:{token}"


def _lock(token: str) -> str:
    return f"order_chat_email_lock:{token}"


def _ttl() -> int:
    # Как у раскрытого блока: текст нужен, пока он на экране
    return chat_text.seconds() + 600


def masked(address: str) -> str:
    """a…@domain — адрес для подтверждения и журнала: целиком он нигде не показывается."""
    name, _, domain = address.partition("@")
    return f"{name[:1]}…@{domain}"


def sender() -> str:
    """Адрес, с которого письмо реально уйдёт (как в _send): его видит менеджер до и после отправки."""
    address = ""
    if getattr(settings, "EMAIL_API_PROVIDER", ""):
        address = (getattr(settings, "EMAIL_API_FROM", "") or "").strip()
    return parseaddr(address or getattr(settings, "DEFAULT_FROM_EMAIL", ""))[1]


def with_button(rows_options, order, text: str, title: str) -> list:
    """Добавляет к вариантам кнопок под текстом кнопку «Отправить на почту».

    Без изменений — отправка выключена или у заявки нет адреса почты (способ связи при этом не
    важен). text — ровно тот текст, что показан менеджеру; title — что это за текст, для учёта.
    """
    if not is_enabled() or not text or not get_order_customer_email(order):
        return rows_options
    token = uuid.uuid4().hex[:16]
    cache.set(_key(token), {"order_id": order.pk, "text": text, "title": title}, _ttl())
    button = [{"text": BUTTON, "callback_data": f"o:{order.pk}:-:e:{token}"}]
    return [[*rows, button] for rows in rows_options]


def _usual_keyboard(message: dict, order) -> dict:
    """Кнопки под текстом, какими они были до подтверждения, если их снимок не сохранился."""
    from .telegram_buttons import order_keyboard

    if chat_text.is_expanded(message):
        return order_keyboard(order, hide=True)
    return {"inline_keyboard": [[{"text": chat_text.REMOVE_BUTTON, "callback_data": f"o:{order.pk}:-:d"}]]}


def press(message: dict, order, action: str, token: str, sent_by: str) -> tuple[str, bool]:
    """Нажатия «Отправить на почту» (e), «Да, отправить» (y) и «Отмена» (n): ответ и показать ли его окном."""
    from .tasks import send_order_chat_email_task
    from .telegram_buttons import _call

    chat_id, message_id = (message.get("chat") or {}).get("id"), message.get("message_id")
    entry = cache.get(_key(token)) if token else None
    if entry and entry.get("order_id") != order.pk:
        entry = None
    if action == "n":
        keyboard = (entry or {}).get("keyboard") or _usual_keyboard(message, order)
        _call("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id, reply_markup=keyboard)
        return "Письмо не отправлено.", False
    if not is_enabled():
        return "Отправка на почту выключена в настройках сайта.", True
    if not entry:
        return GONE, True
    address = get_order_customer_email(order)
    if not address:
        return "У заявки нет адреса почты — письмо отправить некуда.", True
    if action == "e":
        # Снимок кнопок — чтобы «Отмена» вернула их как были; место текста — чтобы оставить строку «Отправлено»
        entry.update(
            keyboard=message.get("reply_markup"),
            inline=chat_text.is_expanded(message),
            reply_to=(message.get("reply_to_message") or {}).get("message_id"),
        )
        cache.set(_key(token), entry, _ttl())
        data = f"o:{order.pk}:-"
        _call("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id, reply_markup={"inline_keyboard": [
            [{"text": CONFIRM_BUTTON.format(masked(address)), "callback_data": f"{data}:y:{token}"}],
            [{"text": CANCEL_BUTTON, "callback_data": f"{data}:n:{token}"}],
        ]})
        return f"Письмо уйдёт с {sender()} на {masked(address)}. Подтвердите кнопкой под текстом.", True
    # «Да, отправить»: второе нажатие, пока письмо уходит или уже ушло, ничего не запускает
    if not cache.add(_lock(token), True, _ttl()):
        return "Это письмо уже отправляется или отправлено.", True
    try:
        send_order_chat_email_task.delay(order.pk, token, chat_id, message_id, sent_by)
    except Exception:
        cache.delete(_lock(token))
        logger.exception("order_chat_email: task was not queued for order %s", order.pk)
        return "Не получилось запустить отправку. Попробуйте ещё раз позже.", True
    return f"Отправляю письмо на {masked(address)}…", False


def _send(recipient: str, subject: str, text: str) -> None:
    """Письмо тем же путём и с того же адреса, что остальные письма сайта; не ушло — исключение.

    Если настроен API-провайдер (Resend), запасной SMTP не пробуем: письмо ушло бы с другого адреса.
    """
    from .tasks import _send_email_via_api, _send_plain_email

    if not getattr(settings, "EMAIL_API_PROVIDER", ""):
        _send_plain_email(recipient, subject, text)
        return
    message = EmailMultiAlternatives(
        subject=subject, body=text, from_email=getattr(settings, "DEFAULT_FROM_EMAIL", ""), to=[recipient],
    )
    if not _send_email_via_api(message):
        raise RuntimeError("email API did not accept the message")


def deliver(order_id, token: str, chat_id, message_id, sent_by: str = "") -> bool:
    """Фоновая задача кнопки «Да, отправить»: письмо клиенту, запись об отправке, строка в чате.

    Повтор задачи второе письмо не шлёт: запись с меткой текста уже есть. Ошибка — запись
    убирается, кнопки возвращаются, менеджер получает сообщение; пометки «Отправлено» нет.
    """
    from .telegram_buttons import _call

    entry = cache.get(_key(token)) or {}
    order = Order.objects.select_related("user").filter(pk=order_id).first()
    address = get_order_customer_email(order) if order is not None else None

    def fail(reason: str) -> bool:
        cache.delete(_lock(token))
        if entry.get("keyboard"):
            _call("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id, reply_markup=entry["keyboard"])
        number = f" по заявке №{order.number}" if order is not None else ""
        chat_text.send_separate(
            chat_id, message_id, order_id, [(f"⚠️ Письмо{number} не отправлено: {reason} Заявка не изменилась.", None)],
        )
        return False

    if not entry.get("text") or not address:
        return fail("текст уже свёрнут или у заявки нет адреса почты.")
    record, created = OrderClientEmail.objects.get_or_create(
        token=token,
        defaults={
            "order": order, "title": entry.get("title", "")[:150], "recipient": address,
            "text": entry["text"], "sent_by": sent_by[:150],
        },
    )
    if not created:
        logger.info("order_chat_email: order %s, repeated task skipped", order.number)
        return False
    try:
        _send(address, SUBJECTS[message_locale(order.locale)].format(order.number), entry["text"])
    except Exception as exc:
        record.delete()
        logger.warning("order_chat_email: order %s was not sent: %s", order.number, type(exc).__name__)
        return fail("почтовый сервис письмо не принял. Попробуйте ещё раз чуть позже.")
    record.sent_at = timezone.now()
    record.save(update_fields=["sent_at"])
    cache.delete(_key(token))
    logger.info("order_chat_email: order %s sent to %s", order.number, masked(address))

    when = f"{timezone.localtime(record.sent_at):%d.%m %H:%M}"
    line = SENT_MARK + f"с {sender()} {when}"
    # С адресом отправителя сообщение заявки не влезло в лимит Telegram — строка без него
    if entry.get("inline") and chat_text.collapse_with_line(chat_id, message_id, line, SENT_MARK + when):
        return True
    reply_to = message_id
    if not entry.get("inline"):
        # Текст был отдельным сообщением: оно убирается, строка остаётся ответом на заявку
        _call("deleteMessage", chat_id=chat_id, message_id=message_id)
        reply_to = entry.get("reply_to")
    payload = {"chat_id": chat_id, "text": f"{line.strip()} · заявка №{order.number}"}
    if reply_to:
        payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    _call("sendMessage", **payload)
    return True
