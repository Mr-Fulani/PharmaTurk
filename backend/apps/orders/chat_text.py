"""Тексты для менеджера внутри сообщения заявки в Telegram-чате заявок.

Готовое сообщение клиенту и «Черновик ИИ» не приходят новым сообщением в конец чата: бот
дописывает блок под текстом заявки (editMessageText) и ставит кнопку «✖ Скрыть текст». Блок
убирается кнопкой или сам — через ORDER_CHAT_INLINE_TEXT_SECONDS. Кнопка «Отправить на почту» под
текстом — apps/orders/chat_email.py.

Текст заявки нигде не хранится насовсем: при нажатии он берётся из самого сообщения (Telegram
присылает его вместе с нажатием), а на время, пока блок раскрыт, лежит в кэше — без него фоновая
задача не смогла бы свернуть блок (прочитать сообщение у Telegram бот не может).

Запасной путь — отдельное сообщение ответом на заявку с кнопкой «🗑 Убрать» и автоудалением:
когда заявка с блоком длиннее 4096 знаков, когда кнопки стоят под чеком или фото с подписью
(предел подписи — 1024) и когда Telegram правку не принял.
Описание — docs/ORDER_PROCESSING.md.
"""

import logging
import uuid
from html import escape

from django.conf import settings
from django.core.cache import cache

from .models import Order

logger = logging.getLogger(__name__)

# Разделитель между текстом заявки и раскрытым блоком; по нему блок и отрезается
BLOCK_MARK = "\n\n┄┄┄┄┄┄┄┄┄┄\n"
HIDE_BUTTON = "✖ Скрыть текст"
REMOVE_BUTTON = "🗑 Убрать"
COPY_HINT = "Нажмите на текст — он скопируется. Клиенту его отправляете вы, бот клиенту не пишет."
NOT_MODIFIED = "message is not modified"
_TAGS = {"bold": "b", "italic": "i", "pre": "pre"}

# Блок — список частей (текст, разметка): "bold", "italic", "pre" или None. Из него получается и
# правка сообщения заявки (entities), и отдельное сообщение запасного пути (HTML).


def seconds() -> int:
    return int(getattr(settings, "ORDER_CHAT_INLINE_TEXT_SECONDS", 600))


def minutes_text() -> str:
    return f"{max(1, round(seconds() / 60))} мин."


def _key(chat_id, message_id) -> str:
    return f"order_chat_text:{chat_id}:{message_id}"


def _plain(parts) -> str:
    return "".join(text for text, _kind in parts)


def _html(parts) -> str:
    return "".join(
        f"<{_TAGS[kind]}>{escape(text, quote=False)}</{_TAGS[kind]}>" if kind else escape(text, quote=False)
        for text, kind in parts
    )


def _entities(parts, offset: int) -> list:
    from .tasks import _tg_length

    entities = []
    for text, kind in parts:
        length = _tg_length(text)
        if kind and length:
            entities.append({"type": kind, "offset": offset, "length": length})
        offset += length
    return entities


def fits(parts, base_text: str = "") -> bool:
    """Влезает ли блок в одно сообщение. Telegram считает длину готового текста, без разметки, в единицах UTF-16."""
    from .tasks import TELEGRAM_MESSAGE_LIMIT, _tg_length

    return _tg_length((base_text + BLOCK_MARK if base_text else "") + _plain(parts)) <= TELEGRAM_MESSAGE_LIMIT


def is_expanded(message: dict) -> bool:
    return BLOCK_MARK in (message.get("text") or "")


def base_of(message: dict) -> dict | None:
    """Текст заявки из самого сообщения, без раскрытого блока, и его разметка.

    None — раскрывать некуда: у сообщения подпись (чек или фото, предел 1024) или нет текста.
    """
    from .tasks import _tg_length
    from .telegram_buttons import KEPT_ENTITIES

    text = message.get("text")
    if not text:
        return None
    head = text.split(BLOCK_MARK)[0]
    return {
        "text": head,
        "entities": [
            entity
            for entity in message.get("entities") or []
            if entity.get("type") in KEPT_ENTITIES and entity["offset"] + entity["length"] <= _tg_length(head)
        ],
        "preview": message.get("link_preview_options") or {"is_disabled": True},
    }


def _edit(chat_id, message_id, base: dict, order, parts=None, rows=None) -> bool:
    """Правит сообщение заявки: текст заявки и, если есть, блок. «Не изменилось» — тоже успех."""
    from .telegram_buttons import _request, order_keyboard

    text, entities = base["text"], list(base["entities"])
    keyboard = order_keyboard(order, hide=parts is not None) if order is not None else {"inline_keyboard": []}
    if parts is not None:
        from .tasks import _tg_length

        entities += _entities(parts, _tg_length(text + BLOCK_MARK))
        text += BLOCK_MARK + _plain(parts)
        # Кнопки чата с набранным текстом — сразу под «Скрыть текст»
        keyboard["inline_keyboard"][1:1] = rows or []
    data = _request(
        "editMessageText", chat_id=chat_id, message_id=message_id, text=text, entities=entities,
        link_preview_options=base["preview"], reply_markup=keyboard,
    )
    return bool(data.get("ok")) or NOT_MODIFIED in str(data.get("description") or "")


def expand(chat_id, message_id, base: dict | None, order, parts, rows_options=((),)) -> str:
    """Раскрывает блок в сообщении заявки. Возвращает метку блока; "" — не получилось, нужен запасной путь.

    rows_options — варианты кнопок чата по убыванию удобства: ссылку с набранным текстом Telegram
    может не принять, тогда пробуется следующий вариант.
    """
    if base is None or not fits(parts, base["text"]):
        return ""
    if not any(_edit(chat_id, message_id, base, order, parts, list(rows)) for rows in rows_options):
        return ""
    token = uuid.uuid4().hex
    # Запас по времени: задача сворачивания должна успеть прочитать снимок
    cache.set(_key(chat_id, message_id), {**base, "token": token, "order_id": order.pk}, seconds() + 600)
    _later("collapse_order_chat_text_task", chat_id, message_id, token)
    return token


def replace(chat_id, message_id, token: str, order, parts, rows_options=((),)) -> str:
    """Ставит новый блок на место раскрытого — только если раскрыт всё ещё блок с меткой token."""
    snapshot = cache.get(_key(chat_id, message_id)) if token else None
    if not snapshot or snapshot.get("token") != token:
        return ""
    return expand(chat_id, message_id, snapshot, order, parts, rows_options)


def collapse(chat_id, message_id, token: str) -> bool:
    """Сворачивает блок, если раскрыт всё ещё он: менеджер мог уже скрыть его или раскрыть другой текст."""
    key = _key(chat_id, message_id)
    snapshot = cache.get(key) if token else None
    if not snapshot or snapshot.get("token") != token:
        return False
    cache.delete(key)
    return _edit(chat_id, message_id, snapshot, Order.objects.filter(pk=snapshot.get("order_id")).first())


def collapse_with_line(chat_id, message_id, *lines: str) -> bool:
    """Сворачивает раскрытый блок и оставляет в тексте заявки строку — перед строкой «Статус».

    lines — варианты строки от полного к короткому: остаётся первый, с которым сообщение влезло.
    False — блока уже нет или ни с одной строкой сообщение не влезло (тогда блок просто свёрнут).
    """
    from .tasks import _tg_length
    from .telegram_buttons import STATUS_MARK

    key = _key(chat_id, message_id)
    snapshot = cache.get(key)
    if not snapshot:
        return False
    cache.delete(key)
    order = Order.objects.filter(pk=snapshot.get("order_id")).first()
    head, mark, status = snapshot["text"].partition(STATUS_MARK)
    entities = [e for e in snapshot["entities"] if e["offset"] + e["length"] <= _tg_length(head)]
    for line in lines:
        if _edit(chat_id, message_id, {**snapshot, "text": head + line + mark + status, "entities": entities}, order):
            return True
    _edit(chat_id, message_id, snapshot, order)
    return False


def hide(message: dict, order) -> bool:
    """Кнопка «Скрыть текст»: сообщение заявки возвращается к виду без блока, кнопки — обычные."""
    chat_id, message_id = (message.get("chat") or {}).get("id"), message.get("message_id")
    forget(chat_id, message_id)
    base = base_of(message)
    if base is None:
        from .telegram_buttons import _call, order_keyboard

        return bool(_call("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id, reply_markup=order_keyboard(order)))
    return _edit(chat_id, message_id, base, order)


def forget(chat_id, message_id) -> None:
    """Блок убран другим путём (кнопка, смена статуса): задаче сворачивания делать нечего."""
    cache.delete(_key(chat_id, message_id))


def send_separate(chat_id, reply_to, order_id, parts, rows_options=((),)) -> bool:
    """Запасной путь: отдельное сообщение ответом на заявку, с кнопкой «Убрать» и автоудалением."""
    from .telegram_buttons import CALLBACK_PREFIX, _call

    payload = {
        "chat_id": chat_id, "text": _html(parts), "parse_mode": "HTML", "link_preview_options": {"is_disabled": True},
    }
    if reply_to:
        payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    remove = [{"text": REMOVE_BUTTON, "callback_data": f"{CALLBACK_PREFIX}{order_id or 0}:-:d"}]
    sent = None
    for rows in rows_options:
        sent = _call("sendMessage", reply_markup={"inline_keyboard": [*rows, remove]}, **payload)
        if sent:
            break
    if isinstance(sent, dict) and sent.get("message_id"):
        _later("delete_order_chat_message_task", chat_id, sent["message_id"])
    return bool(sent)


def _later(task_name: str, *args) -> None:
    """Ставит фоновую задачу на срок сворачивания. Сбой очереди не мешает показать текст."""
    from . import tasks

    try:
        getattr(tasks, task_name).apply_async(args, countdown=seconds())
    except Exception:
        logger.warning("order_chat_text: %s was not queued", task_name, exc_info=True)
