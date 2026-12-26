"""Кнопка «Отправить на почту» в чате заявок: показ, подтверждение, отправка, повторы, ошибка, права."""

import logging
import re
from decimal import Decimal
from itertools import count
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib import admin
from django.core.cache import cache

from apps.orders import chat_email
from apps.orders.chat_email import BUTTON, CANCEL_BUTTON, SENT_MARK
from apps.orders.chat_text import BLOCK_MARK, HIDE_BUTTON, REMOVE_BUTTON
from apps.orders.client_messages import render_client_message
from apps.orders.models import Order, OrderClientEmail
from apps.orders.telegram_buttons import NO_ACCESS, STATUS_MARK
from apps.users.telegram_auth import process_telegram_webhook

CHAT = -100777
MEMBER = 111
EMAIL = "anna.client@example.com"
MASKED = "a…@example.com"
_seq = count(1)
BASE = "📦 Новая заявка" + STATUS_MARK + "Новая"
BASE_ENTITIES = [{"type": "bold", "offset": 0, "length": 15}]

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _settings(settings):
    settings.TELEGRAM_BOT_TOKEN = "test-token"
    settings.TELEGRAM_ORDERS_CHAT_ID = str(CHAT)
    settings.SITE_URL = "https://mudaroba.test"
    settings.ORDER_CHAT_EMAIL_ENABLED = True
    settings.EMAIL_API_PROVIDER = "resend"
    settings.RESEND_API_KEY = "test-key"
    settings.EMAIL_API_FROM = "support@mudaroba.com"
    cache.clear()


@pytest.fixture
def net():
    """Подменяет Bot API и Resend. net.mail_status — ответ почтового сервиса, net.member — статус в чате."""
    state = SimpleNamespace(calls=[], mails=[], mail_status=200, member="member", too_long="")

    def post(url, json=None, **kwargs):
        method = url.rsplit("/", 1)[1]
        if method == "emails":
            state.mails.append(json)
            return SimpleNamespace(status_code=state.mail_status, text="")
        state.calls.append((method, json))
        if state.too_long and method == "editMessageText" and state.too_long in json["text"]:
            return SimpleNamespace(json=lambda: {"ok": False, "description": "Bad Request: message is too long"})
        result = True
        if method == "getChatMember":
            result = {"status": state.member}
        if method == "sendMessage":
            result = {"message_id": 77}
        return SimpleNamespace(json=lambda: {"ok": True, "result": result})

    with patch("apps.orders.telegram_buttons.requests.post", side_effect=post):
        yield state


def _order(**extra):
    data = dict(
        number=f"CE{next(_seq):06d}", total_amount=Decimal("750.00"), currency="RUB", contact_name="Анна",
        contact_phone="+79990001122", contact_channel="whatsapp", contact_email=EMAIL, payment_method="manager",
    )
    data.update(extra)
    return Order.objects.create(**data)


def _message(text=BASE, entities=BASE_ENTITIES, message_id=5, **extra):
    return {"message_id": message_id, "chat": {"id": CHAT}, "text": text, "entities": entities, **extra}


def _press(data, message=None, user=MEMBER):
    return process_telegram_webhook({"callback_query": {
        "id": "cb1", "from": {"id": user, "first_name": "Анвар"}, "data": data, "message": message or _message(),
    }})


def _calls(net, method):
    return [payload for name, payload in net.calls if name == method]


def _buttons(keyboard):
    return {button["text"]: button.get("callback_data") for row in keyboard["inline_keyboard"] for button in row}


def _answer(net):
    return _calls(net, "answerCallbackQuery")[-1]


def _open(net, order, key="shipped"):
    """Раскрывает текст шаблона; возвращает сообщение заявки с блоком, каким его пришлёт Telegram."""
    _press(f"o:{order.id}:new:t:{key}")
    shown = _calls(net, "editMessageText")[-1]
    return _message(shown["text"], shown["entities"], reply_markup=shown["reply_markup"])


def _confirm(net, message):
    """Нажимает «Отправить на почту»; возвращает сообщение с кнопками подтверждения."""
    _press(_buttons(message["reply_markup"])[BUTTON], message)
    return {**message, "reply_markup": _calls(net, "editMessageReplyMarkup")[-1]["reply_markup"]}


def _yes(message):
    """Нажимает «Да, отправить»; возвращает подмену постановки задачи."""
    data = next(data for text, data in _buttons(message["reply_markup"]).items() if text.startswith("✅"))
    with patch("apps.orders.tasks.send_order_chat_email_task.delay") as delay:
        _press(data, message)
    return delay


def test_button_is_shown_only_with_email_and_enabled_flag(net, settings):
    with_email = _open(net, _order())  # способ связи — WhatsApp, но адрес есть
    keys = list(_buttons(with_email["reply_markup"]))
    assert keys[0] == HIDE_BUTTON and BUTTON in keys
    assert len(_buttons(with_email["reply_markup"])[BUTTON].encode()) <= 64

    assert BUTTON not in _buttons(_open(net, _order(contact_email=""))["reply_markup"])

    settings.ORDER_CHAT_EMAIL_ENABLED = False
    assert BUTTON not in _buttons(_open(net, _order())["reply_markup"])


def test_press_only_asks_for_confirmation_and_cancel_returns_buttons(net):
    order = _order()
    opened = _open(net, order)

    with patch("apps.orders.tasks.send_order_chat_email_task.delay") as delay:
        asking = _confirm(net, opened)

    assert list(_buttons(asking["reply_markup"])) == [f"✅ Да, отправить на {MASKED}", CANCEL_BUTTON]
    # Окно, а не мелькающая строка: в нём видно, с какого адреса уйдёт письмо
    assert _answer(net)["show_alert"] is True
    assert _answer(net)["text"].startswith(f"Письмо уйдёт с support@mudaroba.com на {MASKED}.")
    assert EMAIL not in str(net.calls)  # адрес целиком в чат не попадает
    delay.assert_not_called()
    assert not net.mails and not OrderClientEmail.objects.exists()

    _press(_buttons(asking["reply_markup"])[CANCEL_BUTTON], asking)

    assert _calls(net, "editMessageReplyMarkup")[-1]["reply_markup"] == opened["reply_markup"]
    assert _answer(net)["text"] == "Письмо не отправлено."
    assert not net.mails


def test_yes_sends_exactly_shown_text_and_leaves_mark(net, caplog):
    order = _order()
    client_text = render_client_message("shipped", order)
    asking = _confirm(net, _open(net, order))

    delay = _yes(asking)

    delay.assert_called_once()
    assert delay.call_args[0][0] == order.pk and delay.call_args[0][2:] == (CHAT, 5, "Анвар")
    assert _answer(net)["text"] == f"Отправляю письмо на {MASKED}…"
    assert not net.mails  # письмо шлёт фоновая задача
    with caplog.at_level(logging.INFO), patch("apps.orders.client_messages.build_client_message") as rebuilt:
        assert chat_email.deliver(*delay.call_args[0]) is True
    rebuilt.assert_not_called()  # текст взят сохранённый, заново не собирается

    (mail,) = net.mails
    assert mail["to"] == [EMAIL] and mail["from"] == "support@mudaroba.com"
    assert mail["text"] == client_text and "html" not in mail
    assert mail["subject"] == f"Mudaroba: заявка №{order.number}"
    assert EMAIL not in caplog.text and MASKED in caplog.text

    record = OrderClientEmail.objects.get()
    assert (record.order, record.recipient, record.title, record.text) == (order, EMAIL, "Заказ отправлен", client_text)
    assert record.sent_by == "Анвар" and record.sent_at

    collapsed = _calls(net, "editMessageText")[-1]
    assert re.fullmatch(
        re.escape("📦 Новая заявка" + SENT_MARK + "с support@mudaroba.com ") + r"\d\d\.\d\d \d\d:\d\d"
        + re.escape(STATUS_MARK + "Новая"),
        collapsed["text"],
    )
    assert BLOCK_MARK not in collapsed["text"] and collapsed["entities"] == BASE_ENTITIES
    assert HIDE_BUTTON not in _buttons(collapsed["reply_markup"])
    order.refresh_from_db()
    assert (order.status, order.processing_status) == (Order.OrderStatus.NEW, Order.ProcessingStatus.NEW)

    from apps.orders.admin import OrderAdmin

    history = OrderAdmin(Order, admin.site).client_emails_history(order)
    assert "Заказ отправлен" in history and EMAIL in history and "Анвар" in history


def test_sender_is_the_address_the_mail_really_goes_from(net, settings):
    """Без API-провайдера письмо идёт через SMTP с DEFAULT_FROM_EMAIL — показывается именно он."""
    settings.DEFAULT_FROM_EMAIL = "Mudaroba <no-reply@mudaroba.com>"
    assert chat_email.sender() == "support@mudaroba.com"
    settings.EMAIL_API_FROM = ""
    assert chat_email.sender() == "no-reply@mudaroba.com"
    settings.EMAIL_API_FROM, settings.EMAIL_API_PROVIDER = "support@mudaroba.com", ""
    assert chat_email.sender() == "no-reply@mudaroba.com"


def test_mark_without_sender_when_line_with_sender_does_not_fit(net):
    delay = _yes(_confirm(net, _open(net, _order())))
    net.too_long = "с support@mudaroba.com"

    assert chat_email.deliver(*delay.call_args[0]) is True

    collapsed = _calls(net, "editMessageText")[-1]
    assert re.search(re.escape(SENT_MARK) + r"\d\d\.\d\d \d\d:\d\d", collapsed["text"])
    assert not _calls(net, "sendMessage")


def test_subject_follows_order_language(net):
    order = _order(locale="en")
    delay = _yes(_confirm(net, _open(net, order)))

    chat_email.deliver(*delay.call_args[0])

    assert net.mails[0]["subject"] == f"Mudaroba: your request No. {order.number}"


def test_second_press_and_repeated_task_do_not_send_twice(net):
    asking = _confirm(net, _open(net, _order()))

    first = _yes(asking)
    second = _yes(asking)

    second.assert_not_called()
    assert "уже отправляется" in _answer(net)["text"]
    assert chat_email.deliver(*first.call_args[0]) is True
    assert chat_email.deliver(*first.call_args[0]) is False  # повтор задачи celery
    assert len(net.mails) == 1 and OrderClientEmail.objects.count() == 1
    assert not _yes(asking).called  # и после отправки третье нажатие ничего не шлёт


def test_mail_error_is_reported_without_sent_mark_and_can_be_retried(net):
    order = _order()
    opened = _open(net, order)
    asking = _confirm(net, opened)
    net.mail_status = 500

    delay = _yes(asking)
    assert chat_email.deliver(*delay.call_args[0]) is False

    assert not OrderClientEmail.objects.exists()
    assert not any(SENT_MARK in (payload.get("text") or "") for _name, payload in net.calls)
    assert _calls(net, "editMessageReplyMarkup")[-1]["reply_markup"] == opened["reply_markup"]  # кнопки вернулись
    (error,) = _calls(net, "sendMessage")
    assert f"Письмо по заявке №{order.number} не отправлено" in error["text"] and EMAIL not in error["text"]

    net.mail_status = 200
    retry = _yes(_confirm(net, opened))
    assert chat_email.deliver(*retry.call_args[0]) is True
    assert len(net.mails) == 2 and OrderClientEmail.objects.count() == 1


def test_outsider_cannot_ask_or_send(net):
    asking = _confirm(net, _open(net, _order()))
    cache.clear()  # «свой» помнится 5 минут; текст письма при этом тоже забыт — проверяем именно права
    net.member = "left"

    for text, data in _buttons(asking["reply_markup"]).items():
        with patch("apps.orders.tasks.send_order_chat_email_task.delay") as delay:
            _press(data, asking, user=999)
        delay.assert_not_called()
        assert _answer(net)["text"] == NO_ACCESS
    assert not net.mails


def test_collapsed_text_is_not_sent(net):
    asking = _confirm(net, _open(net, _order()))
    cache.clear()  # срок хранения текста вышел

    assert not _yes(asking).called
    assert _answer(net)["text"] == chat_email.GONE


def test_separate_message_gets_button_and_leaves_reply_with_mark(net):
    """Запасной путь: кнопки под чеком — текст отдельным сообщением; после отправки оно убирается."""
    order = _order()
    receipt = {"message_id": 5, "chat": {"id": CHAT}, "caption": "Заявка", "document": {"file_id": "x"}}
    _press(f"o:{order.id}:new:t:shipped", receipt)
    (sent,) = _calls(net, "sendMessage")
    assert list(_buttons(sent["reply_markup"]))[-2:] == [BUTTON, REMOVE_BUTTON]
    separate = _message("текст", [], message_id=77, reply_markup=sent["reply_markup"], reply_to_message=receipt)

    delay = _yes(_confirm(net, separate))
    assert chat_email.deliver(*delay.call_args[0]) is True

    assert net.mails[0]["text"] == render_client_message("shipped", order)
    assert _calls(net, "deleteMessage") == [{"chat_id": CHAT, "message_id": 77}]
    mark = _calls(net, "sendMessage")[-1]
    assert mark["text"].startswith("✉️ Отправлено на почту с support@mudaroba.com ")
    assert mark["text"].endswith(f"· заявка №{order.number}")
    assert mark["reply_parameters"]["message_id"] == 5 and "reply_markup" not in mark
