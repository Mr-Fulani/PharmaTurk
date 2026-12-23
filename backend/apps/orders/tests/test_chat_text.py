"""Тексты для менеджера внутри сообщения заявки: раскрытие, «Скрыть», автосворачивание, запасной путь."""

from decimal import Decimal
from itertools import count
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache

from apps.orders import chat_text
from apps.orders.chat_text import BLOCK_MARK, HIDE_BUTTON, REMOVE_BUTTON
from apps.orders.client_messages import render_client_message
from apps.orders.models import Order
from apps.orders.tasks import collapse_order_chat_text_task, delete_order_chat_message_task
from apps.orders.telegram_buttons import STATUS_MARK
from apps.users.telegram_auth import process_telegram_webhook

PS = Order.ProcessingStatus
CHAT = -100777
MEMBER = 111
_seq = count(1)
# Уведомление о заявке: жирный заголовок и строка «Статус»
BASE = "📦 Новая заявка" + STATUS_MARK + "Новая"
BASE_ENTITIES = [{"type": "bold", "offset": 0, "length": 15}]

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _telegram_settings(settings):
    settings.TELEGRAM_BOT_TOKEN = "test-token"
    settings.TELEGRAM_ORDERS_CHAT_ID = str(CHAT)
    settings.SITE_URL = "https://mudaroba.test"
    cache.clear()


@pytest.fixture
def telegram():
    """Подменяет Bot API. telegram.refuse[метод] = описание — Telegram отвечает на метод отказом."""
    calls = []

    def post(url, json=None, **kwargs):
        method = url.rsplit("/", 1)[1]
        calls.append((method, json))
        if method in refuse:
            return SimpleNamespace(json=lambda: {"ok": False, "description": refuse[method]})
        result = True
        if method == "getChatMember":
            result = {"status": "member"}
        if method == "sendMessage":
            result = {"message_id": 77}
        return SimpleNamespace(json=lambda: {"ok": True, "result": result})

    refuse = {}
    with patch("apps.orders.telegram_buttons.requests.post", side_effect=post):
        yield SimpleNamespace(calls=calls, refuse=refuse)


def _order(**extra):
    data = dict(
        number=f"CT{next(_seq):06d}", total_amount=Decimal("750.00"), currency="RUB", contact_name="Иван Петров",
        contact_phone="+79990001122", contact_channel="whatsapp", payment_method="manager",
    )
    data.update(extra)
    return Order.objects.create(**data)


def _message(text=BASE, entities=BASE_ENTITIES, message_id=5, **extra):
    return {"message_id": message_id, "chat": {"id": CHAT}, "text": text, "entities": entities, **extra}


def _press(data, message=None):
    return process_telegram_webhook({"callback_query": {
        "id": "cb1", "from": {"id": MEMBER, "first_name": "Анвар"}, "data": data, "message": message or _message(),
    }})


def _calls(telegram, method):
    return [payload for name, payload in telegram.calls if name == method]


def _texts(keyboard):
    return [button["text"] for row in keyboard["inline_keyboard"] for button in row]


def _answer(telegram):
    return _calls(telegram, "answerCallbackQuery")[-1]


def _as_message(edit):
    """Сообщение заявки, каким Telegram пришлёт его со следующим нажатием."""
    return _message(edit["text"], edit["entities"], reply_markup=edit["reply_markup"])


def _slice(text, entity):
    raw = text.encode("utf-16-le")
    return raw[entity["offset"] * 2:(entity["offset"] + entity["length"]) * 2].decode("utf-16-le")


def _token(message_id=5):
    return cache.get(chat_text._key(CHAT, message_id))["token"]


def test_text_opens_inside_order_message_and_hide_returns_it(telegram, later):
    order = _order()
    client_text = render_client_message("shipped", order)

    _press(f"o:{order.id}:new:t:shipped")

    (shown,) = _calls(telegram, "editMessageText")
    assert shown["text"].startswith(BASE + BLOCK_MARK + "✉️ Заказ отправлен")
    assert shown["entities"][0] == BASE_ENTITIES[0]  # разметка заявки на месте
    title, block = shown["entities"][1:]
    assert (title["type"], _slice(shown["text"], title)) == ("bold", "Заказ отправлен")
    assert (block["type"], _slice(shown["text"], block)) == ("pre", client_text)  # нажатие копирует текст
    assert _texts(shown["reply_markup"])[0] == HIDE_BUTTON
    assert not _calls(telegram, "sendMessage")
    later.assert_called_once_with("collapse_order_chat_text_task", CHAT, 5, _token())

    _press(f"o:{order.id}:new:h", _as_message(shown))

    hidden = _calls(telegram, "editMessageText")[1]
    assert hidden["text"] == BASE and hidden["entities"] == BASE_ENTITIES
    assert HIDE_BUTTON not in _texts(hidden["reply_markup"]) and "🛠 Взять в работу" in _texts(hidden["reply_markup"])
    assert _answer(telegram)["text"] == "Текст скрыт."
    assert cache.get(chat_text._key(CHAT, 5)) is None


def test_auto_collapse_touches_only_its_own_block(telegram):
    order = _order()
    _press(f"o:{order.id}:new:t:shipped")
    first = _token()
    _press(f"o:{order.id}:new:t:review", _as_message(_calls(telegram, "editMessageText")[0]))
    second = _token()
    assert first != second
    assert _calls(telegram, "editMessageText")[1]["text"].count(BLOCK_MARK) == 1  # второй текст заменил первый

    assert collapse_order_chat_text_task(CHAT, 5, first) is False  # раскрыт уже другой текст
    assert len(_calls(telegram, "editMessageText")) == 2

    assert collapse_order_chat_text_task(CHAT, 5, second) is True
    collapsed = _calls(telegram, "editMessageText")[2]
    assert collapsed["text"] == BASE and collapsed["entities"] == BASE_ENTITIES
    assert HIDE_BUTTON not in _texts(collapsed["reply_markup"])

    assert collapse_order_chat_text_task(CHAT, 5, second) is False  # уже свёрнут
    assert len(_calls(telegram, "editMessageText")) == 3


def test_auto_collapse_does_nothing_after_hide_button(telegram):
    order = _order()
    _press(f"o:{order.id}:new:t:shipped")
    token = _token()
    _press(f"o:{order.id}:new:h", _as_message(_calls(telegram, "editMessageText")[0]))

    assert collapse_order_chat_text_task(CHAT, 5, token) is False
    assert len(_calls(telegram, "editMessageText")) == 2


def test_too_long_order_gets_separate_message_with_remove_button(telegram, later):
    order = _order()
    long_text = "З" * 4000  # вместе с блоком — больше 4096 знаков

    _press(f"o:{order.id}:new:t:shipped", _message(long_text, []))

    assert not _calls(telegram, "editMessageText")
    (sent,) = _calls(telegram, "sendMessage")
    assert sent["reply_parameters"]["message_id"] == 5 and sent["parse_mode"] == "HTML"
    assert f"<b>Заказ отправлен</b> · заявка №{order.number}" in sent["text"]
    assert sent["text"].endswith(f"<pre>{render_client_message('shipped', order)}</pre>")
    remove = sent["reply_markup"]["inline_keyboard"][-1][0]
    assert remove["text"] == REMOVE_BUTTON and len(remove["callback_data"].encode()) <= 64
    later.assert_called_once_with("delete_order_chat_message_task", CHAT, 77)
    assert _answer(telegram)["text"].startswith("Текст готов — он ниже.")

    _press(remove["callback_data"], _message("текст", [], message_id=77))

    assert _calls(telegram, "deleteMessage") == [{"chat_id": CHAT, "message_id": 77}]


def test_length_is_counted_as_telegram_does(telegram):
    """Эмодзи — две единицы длины: 2040 эмодзи с блоком не влезают, хотя символов меньше 4096."""
    order = _order()

    _press(f"o:{order.id}:new:t:shipped", _message("😀" * 2040, []))

    assert not _calls(telegram, "editMessageText") and len(_calls(telegram, "sendMessage")) == 1


def test_receipt_with_caption_goes_separately_at_once(telegram):
    order = _order()
    message = {"message_id": 5, "chat": {"id": CHAT}, "caption": "Заявка", "document": {"file_id": "x"}}

    _press(f"o:{order.id}:new:t:shipped", message)

    assert not _calls(telegram, "editMessageText") and not _calls(telegram, "editMessageCaption")
    assert _calls(telegram, "sendMessage")[0]["reply_markup"]["inline_keyboard"][-1][0]["text"] == REMOVE_BUTTON


def test_status_button_collapses_open_text_and_keeps_order_text(telegram):
    order = _order()
    _press(f"o:{order.id}:new:t:shipped")
    token = _token()
    shown = _calls(telegram, "editMessageText")[0]

    _press(f"o:{order.id}:new:s:in_progress", _as_message(shown))

    edit = _calls(telegram, "editMessageText")[1]
    assert edit["text"].startswith("📦 Новая заявка" + STATUS_MARK + "В работе — Анвар")
    assert BLOCK_MARK not in edit["text"] and edit["text"].count(STATUS_MARK) == 1
    assert edit["entities"] == BASE_ENTITIES
    assert HIDE_BUTTON not in _texts(edit["reply_markup"])
    order.refresh_from_db()
    assert order.processing_status == PS.IN_PROGRESS
    # Отложенное сворачивание старый текст заявки (с прежним статусом) не вернёт
    assert collapse_order_chat_text_task(CHAT, 5, token) is False
    assert len(_calls(telegram, "editMessageText")) == 2


def test_menus_keep_hide_button_while_text_is_open(telegram):
    order = _order()
    _press(f"o:{order.id}:new:t:shipped")
    shown = _as_message(_calls(telegram, "editMessageText")[0])

    _press(f"o:{order.id}:new:f", shown)
    _press(f"o:{order.id}:new:b", shown)

    back = _calls(telegram, "editMessageReplyMarkup")[1]["reply_markup"]
    assert _texts(back)[0] == HIDE_BUTTON


def test_telegram_errors_do_not_break_the_handler(telegram):
    order = _order()

    # Тот же текст раскрыт второй раз: «не изменилось» — не ошибка и не повод слать отдельное сообщение
    telegram.refuse["editMessageText"] = "Bad Request: message is not modified"
    assert _press(f"o:{order.id}:new:t:shipped") is True
    assert not _calls(telegram, "sendMessage")
    assert _answer(telegram)["text"].startswith("Текст — в сообщении заявки.")

    # Сообщение заявки удалили: текст уходит отдельным сообщением
    telegram.refuse["editMessageText"] = "Bad Request: message to edit not found"
    assert _press(f"o:{order.id}:new:t:shipped") is True
    assert len(_calls(telegram, "sendMessage")) == 1

    # «Скрыть» не получилось — короткий ответ на нажатие
    assert _press(f"o:{order.id}:new:h") is True
    assert _answer(telegram) == {"callback_query_id": "cb1", "text": "Не получилось скрыть текст. Попробуйте ещё раз.", "show_alert": True}

    # Сообщение старше 48 часов бот удалить не может
    telegram.refuse["deleteMessage"] = "Bad Request: message can't be deleted"
    assert _press(f"o:{order.id}:-:d") is True
    assert "48 часов" in _answer(telegram)["text"] and _answer(telegram)["show_alert"] is True
    assert delete_order_chat_message_task(CHAT, 77) is False  # автоудаление тоже не падает


def test_chat_link_rejected_by_telegram_falls_back_to_plain_chat(telegram):
    order = _order()
    answers = iter([{"ok": False, "description": "Bad Request: BUTTON_URL_INVALID"}, {"ok": True, "result": True}])

    def post(url, json=None, **kwargs):
        method = url.rsplit("/", 1)[1]
        telegram.calls.append((method, json))
        data = next(answers) if method == "editMessageText" else {"ok": True, "result": {"status": "member"}}
        return SimpleNamespace(json=lambda: data)

    with patch("apps.orders.telegram_buttons.requests.post", side_effect=post):
        _press(f"o:{order.id}:new:t:shipped")

    first, second = _calls(telegram, "editMessageText")
    assert "?text=" in first["reply_markup"]["inline_keyboard"][1][0]["url"]
    assert second["reply_markup"]["inline_keyboard"][1][0]["url"] == "https://wa.me/79990001122"
    assert not _calls(telegram, "sendMessage")


def test_timer_takes_seconds_from_settings_and_survives_queue_failure(settings, later):
    settings.ORDER_CHAT_INLINE_TEXT_SECONDS = 120

    with patch.object(collapse_order_chat_text_task, "apply_async") as apply_async:
        later.original("collapse_order_chat_text_task", CHAT, 5, "token")
    apply_async.assert_called_once_with((CHAT, 5, "token"), countdown=120)

    with patch.object(delete_order_chat_message_task, "apply_async", side_effect=OSError("очередь недоступна")):
        later.original("delete_order_chat_message_task", CHAT, 77)  # сбой очереди показу текста не мешает
