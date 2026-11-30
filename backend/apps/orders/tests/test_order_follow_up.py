"""Сопровождение заявки: уведомления о статусе, трек-номер (напоминания о Списке заявки — test_cart_reminders.py)."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.orders.models import Order
from apps.users.models import User


def _user(**extra):
    defaults = dict(username=f"fu-{timezone.now().timestamp()}", email="client@example.test", password="x")
    defaults.update(extra)
    return User.objects.create_user(**defaults)


def _order(user, **extra):
    data = dict(
        user=user,
        number=f"FU{int(timezone.now().timestamp() * 1000)}",
        status=Order.OrderStatus.NEW,
        total_amount=Decimal("1500.00"),
        currency="RUB",
        contact_name="Клиент",
        contact_phone="+79990001122",
        contact_email="client@example.test",
        payment_method="manager",
    )
    data.update(extra)
    return Order.objects.create(**data)


def _run_email(order_id, status):
    from apps.orders.tasks import send_order_status_email

    send_order_status_email.run(order_id, status)


@pytest.mark.django_db
def test_shipped_status_message_contains_tracking(settings):
    from apps.orders.tasks import notify_order_status_changed

    settings.TELEGRAM_BOT_TOKEN = "token"
    user = _user(telegram_id="777", telegram_notifications=True)
    order = _order(
        user,
        status=Order.OrderStatus.SHIPPED,
        tracking_number="RB123456789TR",
        tracking_url="https://track.example/RB123456789TR",
    )
    with patch("apps.orders.tasks.requests.post", return_value=SimpleNamespace(ok=True, status_code=200)) as post, \
            patch("apps.orders.tasks._send_email_with_ipv4_fallback") as send, \
            patch("apps.orders.tasks.send_order_status_email.delay", side_effect=_run_email):
        notify_order_status_changed.run(order.pk, Order.OrderStatus.SHIPPED)

    text = post.call_args.kwargs["json"]["text"]
    assert post.call_args.kwargs["json"]["chat_id"] == "777"
    assert order.number in text
    assert "RB123456789TR" in text
    send.assert_called_once()


@pytest.mark.django_db
def test_delivered_status_asks_for_review(settings):
    from apps.orders.tasks import build_order_status_message

    user = _user()
    order = _order(user, status=Order.OrderStatus.DELIVERED)

    text = build_order_status_message(order, "ru")

    assert "отзыв" in text.lower()
    assert "/testimonials" in text


@pytest.mark.django_db
def test_status_without_message_sends_nothing(settings):
    from apps.orders.tasks import notify_order_status_changed

    settings.TELEGRAM_BOT_TOKEN = "token"
    user = _user(telegram_id="777", telegram_notifications=True)
    order = _order(user, status=Order.OrderStatus.NEW)
    with patch("apps.orders.tasks.requests.post") as post, \
            patch("apps.orders.tasks._send_email_with_ipv4_fallback") as send, \
            patch("apps.orders.tasks.send_order_status_email.delay") as email_delay:
        notify_order_status_changed.run(order.pk)

    post.assert_not_called()
    send.assert_not_called()
    email_delay.assert_not_called()


@pytest.mark.django_db
def test_admin_status_change_schedules_notification(rf):
    from django.contrib.admin.sites import AdminSite

    from apps.orders.admin import OrderAdmin

    order = _order(_user())
    order.status = Order.OrderStatus.PROCESSING
    form = SimpleNamespace(changed_data=["status"])
    request = rf.post("/admin/")
    request.user = _user(username="fu-admin", email="admin@example.test", is_staff=True, is_superuser=True)
    with patch("apps.orders.admin.notify_order_status_changed.delay") as delay, \
            patch("apps.orders.admin.transaction.on_commit", side_effect=lambda fn: fn()):
        OrderAdmin(Order, AdminSite()).save_model(request, order, form, change=True)

    delay.assert_called_once_with(order.pk, Order.OrderStatus.PROCESSING)


@pytest.mark.django_db
def test_status_email_goes_through_api_provider_path(settings):
    """Письмо о статусе — тем же путём, что и чек (Resend), а не прямым SMTP: с сервера SMTP недоступен."""
    from apps.orders.tasks import send_order_status_email

    order = _order(_user(), status=Order.OrderStatus.SHIPPED)
    with patch("apps.orders.tasks._send_email_via_api", return_value=True) as api, \
            patch("apps.orders.tasks.EmailMultiAlternatives.send") as smtp:
        send_order_status_email.run(order.pk, Order.OrderStatus.SHIPPED)

    message = api.call_args.args[0]
    assert message.to == ["client@example.test"] and order.number in message.body
    smtp.assert_not_called()


@pytest.mark.django_db
def test_email_failure_does_not_resend_telegram(settings):
    """Ошибка почты повторяет только письмо: Telegram уходит один раз."""
    from apps.orders.tasks import notify_order_status_changed

    settings.TELEGRAM_BOT_TOKEN = "token"
    user = _user(telegram_id="777", telegram_notifications=True)
    order = _order(user, status=Order.OrderStatus.PROCESSING)
    with patch("apps.orders.tasks.requests.post", return_value=SimpleNamespace(ok=True, status_code=200)) as post, \
            patch("apps.orders.tasks.send_order_status_email.delay") as email_delay:
        notify_order_status_changed.run(order.pk, Order.OrderStatus.PROCESSING)

    post.assert_called_once()
    email_delay.assert_called_once_with(order.pk, Order.OrderStatus.PROCESSING)
    assert not getattr(notify_order_status_changed, "autoretry_for", ())

    with patch("apps.orders.tasks._send_email_with_ipv4_fallback", side_effect=OSError(101, "Network is unreachable")), \
            patch("apps.orders.tasks.requests.post") as post_again, pytest.raises(OSError):
        from apps.orders.tasks import send_order_status_email

        send_order_status_email.run(order.pk, Order.OrderStatus.PROCESSING)
    post_again.assert_not_called()


@pytest.mark.django_db
def test_outdated_status_is_not_sent(settings):
    """Менеджер сменил статус ещё раз до отправки — старый текст не уходит ни в Telegram, ни письмом."""
    from apps.orders.tasks import notify_order_status_changed, send_order_status_email

    settings.TELEGRAM_BOT_TOKEN = "token"
    user = _user(telegram_id="777", telegram_notifications=True)
    order = _order(user, status=Order.OrderStatus.SHIPPED)
    with patch("apps.orders.tasks.requests.post") as post, \
            patch("apps.orders.tasks._send_email_with_ipv4_fallback") as send, \
            patch("apps.orders.tasks.send_order_status_email.delay") as email_delay:
        notify_order_status_changed.run(order.pk, Order.OrderStatus.PROCESSING)
        send_order_status_email.run(order.pk, Order.OrderStatus.PROCESSING)

    post.assert_not_called()
    send.assert_not_called()
    email_delay.assert_not_called()


@pytest.mark.django_db
def test_telegram_result_is_logged_without_secrets(settings, caplog):
    from apps.orders.tasks import notify_order_status_changed

    settings.TELEGRAM_BOT_TOKEN = "secret-token"
    user = _user(telegram_id="987654321", telegram_notifications=True)
    order = _order(user, status=Order.OrderStatus.SHIPPED)
    failed = SimpleNamespace(ok=False, status_code=400, json=lambda: {"description": "Bad Request: chat not found"})
    with caplog.at_level("INFO", logger="apps.orders.tasks"), \
            patch("apps.orders.tasks.requests.post", return_value=failed), \
            patch("apps.orders.tasks.send_order_status_email.delay"):
        notify_order_status_changed.run(order.pk, Order.OrderStatus.SHIPPED)

    assert "chat not found" in caplog.text
    assert f"Order {order.number} status notification: Telegram not sent" in caplog.text
    assert "secret-token" not in caplog.text and "987654321" not in caplog.text


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("order_locale", "user_language", "expected"),
    [("ru", "en", "ru"), ("en", "ru", "en"), ("", "en", "en"), ("", "", "ru")],
)
def test_status_message_language_follows_order_then_profile(settings, order_locale, user_language, expected):
    """Язык уведомления: язык оформления заявки, иначе язык профиля, иначе русский — Telegram, письмо и тема."""
    from apps.orders.tasks import notify_order_status_changed

    settings.TELEGRAM_BOT_TOKEN = "token"
    user = _user(telegram_id="777", telegram_notifications=True, language=user_language)
    order = _order(user, status=Order.OrderStatus.SHIPPED, locale=order_locale)
    with patch("apps.orders.tasks.requests.post", return_value=SimpleNamespace(ok=True, status_code=200)) as post, \
            patch("apps.orders.tasks._send_email_with_ipv4_fallback") as send, \
            patch("apps.orders.tasks.send_order_status_email.delay", side_effect=_run_email):
        notify_order_status_changed.run(order.pk, Order.OrderStatus.SHIPPED)

    telegram = post.call_args.kwargs["json"]["text"]
    message = send.call_args.args[0]
    if expected == "ru":
        assert "отправлен" in telegram and "отправлен" in message.body
        assert message.subject == f"Заказ {order.number}: новый статус"
    else:
        assert "has been shipped" in telegram and "has been shipped" in message.body
        assert message.subject == f"Order {order.number}: status update"
