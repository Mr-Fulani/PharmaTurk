"""«Черновик ИИ» по заявке: аналоги кодом, персональные данные, лимиты, флаг, кнопка. Claude подменён, сети нет."""

import json
from decimal import Decimal
from itertools import count
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache

from apps.ai.models import AIRun
from apps.catalog.models import MedicineProduct
from apps.orders import ai_draft, chat_text
from apps.orders.ai_draft import Catalog, DraftError, check_draft, generate_draft, redact_contacts
from apps.orders.chat_text import BLOCK_MARK
from apps.orders.models import ClientMessageTemplate, Order, OrderItem
from apps.orders.telegram_buttons import AI_DRAFT_BUTTON, order_keyboard
from apps.users.telegram_auth import process_telegram_webhook

pytestmark = pytest.mark.django_db

CHAT = "-100777"
MEMBER = 111
_seq = count(1)


@pytest.fixture(autouse=True)
def _settings(settings):
    settings.TELEGRAM_BOT_TOKEN = "test-token"
    settings.TELEGRAM_ORDERS_CHAT_ID = CHAT
    settings.ANTHROPIC_API_KEY = ""
    settings.ORDER_AI_DRAFT = {
        "ENABLED": True, "MODEL": "claude-sonnet-5-5", "EFFORT": "medium",
        "MAX_USD_PER_DRAFT": 0.5, "MAX_USD_PER_DAY": 5.0, "MAX_STEPS": 8,
    }
    cache.clear()


@pytest.fixture(autouse=True)
def _plain_prices():
    """Цена витрины = цена записи: курсы и наценки проверяются в своих тестах."""
    with patch.object(Catalog, "showcase_price", lambda self, priced, product: priced.price):
        yield


@pytest.fixture
def telegram():
    calls = []

    def post(url, json=None, **kwargs):
        method = url.rsplit("/", 1)[1]
        calls.append((method, json))
        result = {"status": "member"} if method == "getChatMember" else True
        return SimpleNamespace(json=lambda: {"ok": True, "result": result})

    with patch("apps.orders.telegram_buttons.requests.post", side_effect=post):
        yield calls


def _medicine(name, ingredient="Escitalopram", form="tablet", price="300.00", available=True):
    medicine = MedicineProduct.objects.create(
        name=name, slug=f"med-{next(_seq)}", active_ingredient=ingredient, dosage_form=form,
        price=Decimal(price), currency="TRY", is_available=available,
    )
    medicine.refresh_from_db()
    return medicine


def _order(products=(), **extra):
    data = dict(
        number=f"AI{next(_seq):06d}", subtotal_amount=Decimal("600.00"), shipping_amount=Decimal("50.00"),
        total_amount=Decimal("650.00"), currency="TRY", contact_name="Иван Петров",
        contact_phone="+79990001122", contact_email="ivan.petrov@example.com", contact_channel="telegram",
        contact_username="ivan_petrov_77", shipping_address_text="Россия, Москва, ул. Тверская, д. 7, кв. 12",
        shipping_method="air", payment_method="manager", locale="ru",
        comment="Позвоните +7 999 000-11-22 или ivan.petrov@example.com, @ivan_petrov_77. Есть дешевле?",
    )
    data.update(extra)
    order = Order.objects.create(**data)
    for product in products:
        OrderItem.objects.create(
            order=order, product=product, product_name=product.name, quantity=2,
            price=product.price, total=product.price * 2,
        )
    return order


def _usage(input_tokens=1000, output_tokens=200):
    return SimpleNamespace(
        input_tokens=input_tokens, output_tokens=output_tokens, cache_read_input_tokens=0, cache_creation_input_tokens=0,
    )


def _tool_call(name, args, id_="t1", usage=None):
    return SimpleNamespace(
        content=[SimpleNamespace(type="tool_use", name=name, input=args, id=id_)],
        stop_reason="tool_use", usage=usage or _usage(), model="claude-sonnet-5-5",
    )


def _submit(text="Здравствуйте! Это Mudaroba, по вашей заявке №{номер}.", notes=("Проверено",)):
    return _tool_call("submit_draft", {"client_message": text, "manager_notes": list(notes)})


class FakeClaude:
    """Отдаёт заготовленные ответы и запоминает каждый запрос."""

    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []
        self.messages = SimpleNamespace(create=self._create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(json.loads(json.dumps(kwargs, default=str, ensure_ascii=False)))
        return self.responses.pop(0)


# --- аналоги ---------------------------------------------------------------------------------------


def test_medicine_analogs_only_same_ingredient_dose_and_form():
    original = _medicine("CIPRALEX 10 mg 28 film tablet", price="300.00")
    same = _medicine("ESCITOLAM 10 mg 28 tablet", price="200.00")
    _medicine("ESCITOLAM 20 mg 28 tablet", price="150.00")  # другая доза
    _medicine("ESCITO 10 mg/ml drops", form="drops", price="100.00")  # другая форма
    _medicine("LUSTRAL 10 mg tablet", ingredient="Sertraline", price="90.00")  # другое вещество
    _medicine("ESCITO 10 mg tablet", price="120.00", available=False)  # нет в наличии
    pricier = _medicine("SECITA 10 mg 28 tablet", price="350.00")

    result = Catalog(currency="TRY").find_analogs(original.base_product_id)

    ids = [card["id"] for card in result["analogs"]]
    assert ids == [same.base_product_id, pricier.base_product_id]
    assert [card["cheaper_than_ordered"] for card in result["analogs"]] == [True, False]
    assert all(card["active_ingredient"] == "Escitalopram" for card in result["analogs"])


def test_draft_takes_analogs_from_product_page_logic_but_only_strict_ones():
    """Кандидаты — те же, что на странице лекарства (вещество, АТХ, SGK); в черновик — только строгие."""
    original = _medicine("CIPRALEX 10 mg tablet", price="300.00")
    MedicineProduct.objects.filter(pk=original.pk).update(atc_code="N06AB10", sgk_equivalent_code="E123")
    same_group = _medicine("ESCITOLAM 10 mg tablet", ingredient="Escitalopram oxalate", price="150.00")
    MedicineProduct.objects.filter(pk=same_group.pk).update(sgk_equivalent_code="E123")  # на странице есть, вещество записано иначе
    other_substance = _medicine("CITALOPRAM 10 mg tablet", ingredient="Citalopram", price="80.00")
    MedicineProduct.objects.filter(pk=other_substance.pk).update(atc_code="N06AB10")  # тот же АТХ — на странице есть
    strict = _medicine("ESCITOLAM 10 mg 28 tablet", price="200.00")
    _medicine("NOT RELATED 10 mg tablet", ingredient="Paracetamol", price="10.00")  # не аналог и на странице

    from apps.catalog.medicine_reference import analog_candidates

    page_ids = set(analog_candidates(MedicineProduct.objects.get(pk=original.pk))[0].values_list("pk", flat=True))
    assert page_ids == {same_group.pk, other_substance.pk, strict.pk}
    result = Catalog(currency="TRY").find_analogs(original.base_product_id)
    assert [card["id"] for card in result["analogs"]] == [strict.base_product_id]


def test_no_medicine_analogs_without_known_dose():
    original = _medicine("CIPRALEX film tablet", price="300.00")
    _medicine("ESCITOLAM tablet", price="200.00")

    assert Catalog(currency="TRY").find_analogs(original.base_product_id)["analogs"] == []


def test_strict_analog_rule_rejects_any_difference():
    base = {"active_ingredient": "Escitalopram", "dosage_form": "Таблетки", "strength": ["10 mg"]}
    assert Catalog.is_strict_medicine_analog(base, dict(base, active_ingredient="escitalopram"))
    assert not Catalog.is_strict_medicine_analog(base, dict(base, strength=["20 mg"]))
    assert not Catalog.is_strict_medicine_analog(base, dict(base, dosage_form="Капли"))
    assert not Catalog.is_strict_medicine_analog(base, dict(base, active_ingredient="Sertraline"))
    assert not Catalog.is_strict_medicine_analog(dict(base, strength=None), dict(base, strength=None))


def test_analogs_go_to_a_separate_second_draft_not_to_claude(telegram):
    """Claude видит только число аналогов; список — вторым сообщением, его собирает код."""
    original = _medicine("CIPRALEX 10 mg tablet", price="300.00", available=False)
    _medicine("ESCITOLAM 10 mg tablet", price="200.00")
    _medicine("ESCITOLAM 20 mg tablet", price="150.00")  # другая доза — не попадает
    order = _order([original.base_product])
    claude = FakeClaude(_submit("Здравствуйте! CIPRALEX нет в продаже, можем прислать аналоги."))

    with patch("apps.orders.ai_draft.anthropic_client", return_value=claude), patch.object(ai_draft.settings, "ANTHROPIC_API_KEY", "k"):
        assert ai_draft.deliver_draft(order.pk, CHAT, 5)

    sent = json.dumps(claude.requests, ensure_ascii=False)
    assert "ESCITOLAM" not in sent
    assert '"analogs_found": 1' in claude.requests[0]["messages"][0]["content"]
    main, analogs = [payload["text"] for method, payload in telegram if method == "sendMessage"]
    assert "ESCITOLAM" not in main
    assert analogs.startswith("<b>✉️ Черновик ИИ: аналоги")
    assert "• ESCITOLAM 10 mg tablet — 200.00 TRY" in analogs and "20 mg" not in analogs
    assert f"заявке №{order.number}" in analogs and "Здравствуйте, Иван Петров!" in analogs
    assert AIRun.objects.get().report["analogs_text"].startswith("Здравствуйте! По вашей заявке №{номер}")


def test_invented_numbers_and_changed_conditions_are_flagged():
    template = "Здравствуйте!\n\nКак всё проходит:\n1. Мы выкупаем товар.\n\nСроки: от 3 до 14 дней."
    warnings = check_draft("Цена 1 250 TRY. Сроки: 2 дня.", template + " 1250", template)
    assert any("числа" in w and "2" in w for w in warnings)
    assert any("Условия доставки" in w for w in warnings)


# --- персональные данные ---------------------------------------------------------------------------


def test_redact_contacts_removes_phone_email_and_nick():
    text = redact_contacts("Тел +7 (999) 000-11-22, почта a.b@mail.ru, ник @ivan_77, t.me/ivan_77. Нужно 2 упаковки")
    assert "999" not in text and "mail.ru" not in text and "ivan_77" not in text
    assert "2 упаковки" in text


def test_personal_data_never_reaches_claude():
    ClientMessageTemplate.objects.update_or_create(
        key="air", defaults={"text_ru": "Здравствуйте, {имя}! Это Mudaroba, по вашей заявке №{номер}.\n\n{товары}"},
    )
    medicine = _medicine("CIPRALEX 10 mg tablet")
    order = _order([medicine.base_product])
    claude = FakeClaude(_tool_call("search_catalog", {"query": "escitalopram"}), _submit())

    draft = generate_draft(order, client=claude)

    sent = json.dumps(claude.requests, ensure_ascii=False)
    for secret in ("Иван", "Петров", "+7999", "999 000", "ivan.petrov", "example.com", "ivan_petrov_77", "Тверская", order.number):
        assert secret not in sent, secret
    assert "CIPRALEX" in sent and "Россия" in sent
    assert ai_draft.finalize_text(draft.client_text, order).startswith(f"Здравствуйте, Иван Петров! Это Mudaroba, по вашей заявке №{order.number}.")


# --- лимиты и учёт ---------------------------------------------------------------------------------


def test_per_draft_limit_stops_the_loop(settings):
    settings.ORDER_AI_DRAFT = dict(settings.ORDER_AI_DRAFT, MAX_USD_PER_DRAFT=0.02)
    order = _order([_medicine("CIPRALEX 10 mg tablet").base_product])
    heavy = _usage(input_tokens=10_000, output_tokens=1_000)  # $0.03 у Sonnet 5.5
    claude = FakeClaude(*[_tool_call("search_catalog", {"query": "x"}, usage=heavy) for _ in range(3)])

    with pytest.raises(DraftError) as exc:
        generate_draft(order, client=claude)

    assert "лимит на один черновик" in str(exc.value)
    assert len(claude.requests) == 1
    assert exc.value.spent == Decimal("0.03")


def test_day_limit_blocks_new_drafts(settings):
    AIRun.objects.create(kind=AIRun.Kind.ORDER_DRAFT, status=AIRun.Status.FINISHED, cost_usd=Decimal("4.6"))
    assert ai_draft.day_limit_reached()  # 4,6 + 0,5 на новый > 5
    settings.ORDER_AI_DRAFT = dict(settings.ORDER_AI_DRAFT, MAX_USD_PER_DAY=10)
    assert not ai_draft.day_limit_reached()


def test_successful_draft_is_recorded_and_sent(telegram):
    order = _order([_medicine("CIPRALEX 10 mg tablet").base_product])
    claude = FakeClaude(_submit("Здравствуйте! Цена 300 TRY.", notes=("Цена из каталога",)))
    status_before = (order.status, order.processing_status)

    with patch("apps.orders.ai_draft.anthropic_client", return_value=claude), patch.object(ai_draft.settings, "ANTHROPIC_API_KEY", "k"):
        assert ai_draft.deliver_draft(order.pk, CHAT, 5, "Анвар")

    run = AIRun.objects.get(kind=AIRun.Kind.ORDER_DRAFT)
    assert run.status == AIRun.Status.FINISHED and run.cost_usd == Decimal("0.004")
    assert run.report["order_number"] == order.number and run.report["model"] == "claude-sonnet-5-5"
    (text,) = [payload["text"] for method, payload in telegram if method == "sendMessage"]
    assert text.startswith("<b>✉️ Черновик ИИ — проверьте перед отправкой</b>")
    assert "Цена из каталога" in text and f"<pre>Здравствуйте, Иван Петров! Это Mudaroba, по вашей заявке №{order.number}.\n\nЦена 300 TRY.\n\nПодпишитесь на наш Telegram-канал, чтобы не потерять нас: https://t.me/mudaroba_store</pre>" in text
    order.refresh_from_db()
    assert (order.status, order.processing_status) == status_before
    assert cache.get(ai_draft.lock_key(order.pk)) is None


def test_missing_key_gives_clear_message_and_order_is_untouched(telegram):
    order = _order([_medicine("CIPRALEX 10 mg tablet").base_product])

    assert not ai_draft.deliver_draft(order.pk, CHAT, 5)

    (text,) = [payload["text"] for method, payload in telegram if method == "sendMessage"]
    assert "не получился" in text and "ANTHROPIC_API_KEY" in text and "Заявка не изменилась" in text
    assert AIRun.objects.get(kind=AIRun.Kind.ORDER_DRAFT).status == AIRun.Status.FAILED


# --- кнопка: флаг и повторные нажатия -------------------------------------------------------------


def _texts(keyboard):
    return [button["text"] for row in keyboard["inline_keyboard"] for button in row]


def _press(order):
    data = f"o:{order.pk}:{order.processing_status}:a"
    process_telegram_webhook({"callback_query": {
        "id": "cb1", "from": {"id": MEMBER, "first_name": "Анвар"}, "data": data,
        "message": {"message_id": 5, "chat": {"id": int(CHAT)}, "text": "Заявка"},
    }})


def _answers(telegram):
    return [payload["text"] for method, payload in telegram if method == "answerCallbackQuery"]


def test_disabled_flag_hides_button_and_refuses_press(settings, telegram):
    settings.ORDER_AI_DRAFT = dict(settings.ORDER_AI_DRAFT, ENABLED=False)
    order = _order()
    assert AI_DRAFT_BUTTON not in _texts(order_keyboard(order))

    with patch("apps.orders.tasks.prepare_order_ai_draft_task.delay") as delay:
        _press(order)

    delay.assert_not_called()
    assert _answers(telegram) == ["Черновик ИИ выключен в настройках сайта."]


def test_enabled_button_queues_once_while_draft_is_running(telegram):
    order = _order()
    assert AI_DRAFT_BUTTON in _texts(order_keyboard(order))

    with patch("apps.orders.tasks.prepare_order_ai_draft_task.delay") as delay:
        _press(order)
        _press(order)

    (args, _kwargs) = delay.call_args
    assert delay.call_count == 1 and args[:4] == (order.pk, int(CHAT), 5, "Анвар")
    assert args[4]  # метка строки «Готовлю черновик ИИ…» в сообщении заявки
    assert _answers(telegram)[0].startswith("Готовлю черновик ИИ")
    assert "уже готовится" in _answers(telegram)[1]


def test_press_over_day_limit_does_not_queue(telegram):
    AIRun.objects.create(kind=AIRun.Kind.ORDER_DRAFT, status=AIRun.Status.FINISHED, cost_usd=Decimal("5"))
    with patch("apps.orders.tasks.prepare_order_ai_draft_task.delay") as delay:
        _press(_order())
    delay.assert_not_called()
    assert "лимит" in _answers(telegram)[0]


def test_payload_carries_source_check_from_order_but_not_supplier_price():
    """Наличие у источника, проверенное при оформлении, — в данные Claude; закупочная цена — нет."""
    from django.utils import timezone

    medicine = _medicine("CIPRALEX 10 mg tablet", price="300.00")
    order = _order([medicine.base_product])
    order.items.update(
        source_availability_status="out_of_stock", source_checked_at=timezone.now(),
        source_price=Decimal("123.45"), source_currency="TRY",
    )

    payload = ai_draft.order_payload(order, Catalog(currency="TRY"))

    assert payload["items"][0]["source_check_at_order"]["availability"] == "нет в наличии"
    assert "123.45" not in json.dumps(payload, ensure_ascii=False)


def test_main_draft_ends_with_telegram_channel_link(telegram):
    order = _order([_medicine("CIPRALEX 10 mg tablet").base_product], locale="en")
    claude = FakeClaude(_submit("Hello! Price 300 TRY."))

    with patch("apps.orders.ai_draft.anthropic_client", return_value=claude), patch.object(ai_draft.settings, "ANTHROPIC_API_KEY", "k"):
        assert ai_draft.deliver_draft(order.pk, CHAT, 5)

    (text,) = [payload["text"] for method, payload in telegram if method == "sendMessage"]
    assert "Follow our Telegram channel so you don't lose touch with us: https://t.me/mudaroba_store</pre>" in text
    assert "t.me/mudaroba" not in json.dumps(claude.requests)

    settings_ = ai_draft.draft_settings()
    assert settings_["CHANNEL_URL"] == "https://t.me/mudaroba_store"


def test_dropped_template_greeting_is_restored_once():
    ClientMessageTemplate.objects.update_or_create(
        key="air", defaults={"text_ru": "Здравствуйте, {имя}! Это Mudaroba, по вашей заявке №{номер}.\n\nКак всё проходит:\n1. Шаг."},
    )
    order = _order([_medicine("CIPRALEX 10 mg tablet").base_product])
    claude = FakeClaude(_submit("Здравствуйте!\n\nВаш заказ: CIPRALEX.\n\nКак всё проходит:\n1. Шаг."))

    text = generate_draft(order, client=claude).client_text

    assert text.startswith("Здравствуйте! Это Mudaroba, по вашей заявке №{номер}.\n\nВаш заказ")
    assert text.count("Здравствуйте") == 1


def test_supplement_analogs_need_same_ingredient_and_other_goods_only_when_out_of_stock():
    from apps.catalog.models import SupplementProduct

    def supplement(name, ingredient, price):
        item = SupplementProduct.objects.create(
            name=name, slug=f"sup-{next(_seq)}", active_ingredient=ingredient, price=Decimal(price), currency="TRY",
        )
        item.refresh_from_db()
        return item

    ordered = supplement("NIGEFIX spray", "Nigella sativa", "100.00")
    same = supplement("NIGELLA oil", "Nigella sativa", "80.00")
    supplement("Baby formula", "", "5.00")

    result = Catalog(currency="TRY").find_analogs(ordered.base_product_id)
    assert [card["id"] for card in result["analogs"]] == [same.base_product_id]


# --- черновик внутри сообщения заявки (apps/orders/chat_text.py) ---------------------------------


def _edits(telegram):
    return [payload for method, payload in telegram if method == "editMessageText"]


def _sent(telegram):
    return [payload["text"] for method, payload in telegram if method == "sendMessage"]


def _press_and_get_token(order):
    with patch("apps.orders.tasks.prepare_order_ai_draft_task.delay") as delay:
        _press(order)
    return delay.call_args[0][4]


def _deliver(order, token, *responses):
    claude = FakeClaude(*responses)
    with patch("apps.orders.ai_draft.anthropic_client", return_value=claude), patch.object(ai_draft.settings, "ANTHROPIC_API_KEY", "k"):
        return ai_draft.deliver_draft(order.pk, int(CHAT), 5, "Анвар", token)


def test_draft_replaces_pending_line_inside_order_message(telegram, later):
    order = _order([_medicine("CIPRALEX 10 mg tablet").base_product])

    token = _press_and_get_token(order)

    pending = _edits(telegram)[0]
    assert pending["text"] == "Заявка" + BLOCK_MARK + "🤖 Готовлю черновик ИИ…"
    assert _deliver(order, token, _submit("Здравствуйте! Цена 300 TRY.", notes=("Цена из каталога",)))

    ready = _edits(telegram)[1]
    assert ready["message_id"] == 5 and "Готовлю" not in ready["text"]
    assert ready["text"].startswith("Заявка" + BLOCK_MARK + "✉️ Черновик ИИ — проверьте перед отправкой · заявка №")
    assert "• Цена из каталога" in ready["text"] and "Цена 300 TRY." in ready["text"]
    assert [entity["type"] for entity in ready["entities"]] == ["bold", "bold", "italic", "pre"]
    assert _texts(ready["reply_markup"])[0] == "✖ Скрыть текст"
    assert not _sent(telegram)  # нового сообщения в чате нет
    assert later.call_count == 2  # своё сворачивание и у строки «Готовлю…», и у черновика


def test_draft_gets_email_button_with_exactly_shown_client_text(telegram, settings):
    settings.ORDER_CHAT_EMAIL_ENABLED = True
    order = _order([_medicine("CIPRALEX 10 mg tablet").base_product])

    assert _deliver(order, _press_and_get_token(order), _submit("Здравствуйте! Цена 300 TRY."))

    ready = _edits(telegram)[1]
    (data,) = [
        button["callback_data"] for row in ready["reply_markup"]["inline_keyboard"] for button in row
        if button["text"] == "✉️ Отправить на почту"
    ]
    saved = cache.get(f"order_chat_email:{data.rsplit(':', 1)[1]}")
    shown = ready["entities"][-1]  # блок «pre» — текст клиенту
    raw = ready["text"].encode("utf-16-le")[shown["offset"] * 2:(shown["offset"] + shown["length"]) * 2]
    assert saved["text"] == raw.decode("utf-16-le") and saved["title"] == "Черновик ИИ"


def test_analogs_fit_into_the_same_block(telegram):
    original = _medicine("CIPRALEX 10 mg tablet", price="300.00", available=False)
    _medicine("ESCITOLAM 10 mg tablet", price="200.00")
    order = _order([original.base_product])

    assert _deliver(order, _press_and_get_token(order), _submit("Здравствуйте! CIPRALEX нет в продаже."))

    ready = _edits(telegram)[1]
    assert "✉️ Черновик ИИ: аналоги" in ready["text"] and "• ESCITOLAM 10 mg tablet — 200.00 TRY" in ready["text"]
    assert not _sent(telegram)


def test_error_replaces_pending_line(telegram):
    order = _order([_medicine("CIPRALEX 10 mg tablet").base_product])
    token = _press_and_get_token(order)

    assert not ai_draft.deliver_draft(order.pk, int(CHAT), 5, "Анвар", token)  # ключа Claude нет

    failed = _edits(telegram)[1]
    assert failed["text"].startswith("Заявка" + BLOCK_MARK + "⚠️ Черновик ИИ по заявке №")
    assert "ANTHROPIC_API_KEY" in failed["text"] and "Готовлю" not in failed["text"]
    assert not _sent(telegram)


def test_draft_goes_separately_when_pending_line_is_gone_or_block_does_not_fit(telegram):
    order = _order([_medicine("CIPRALEX 10 mg tablet").base_product])
    token = _press_and_get_token(order)
    chat_text.forget(int(CHAT), 5)  # менеджер скрыл строку или сменил статус
    cache.delete(ai_draft.lock_key(order.pk))

    assert _deliver(order, token, _submit("Здравствуйте! Цена 300 TRY."))

    (text,) = _sent(telegram)
    assert text.startswith("<b>✉️ Черновик ИИ — проверьте перед отправкой</b>")
    assert len(_edits(telegram)) == 1  # только строка «Готовлю…»

    # Заявка длинная: черновик в неё не влезает — строка убирается, черновик отдельным сообщением
    telegram.clear()
    process_telegram_webhook({"callback_query": {
        "id": "cb2", "from": {"id": MEMBER, "first_name": "Анвар"}, "data": f"o:{order.pk}:new:a",
        "message": {"message_id": 6, "chat": {"id": int(CHAT)}, "text": "З" * 4000},
    }})
    snapshot = cache.get(chat_text._key(int(CHAT), 6))
    claude = FakeClaude(_submit("Здравствуйте! Цена 300 TRY."))
    with patch("apps.orders.ai_draft.anthropic_client", return_value=claude), patch.object(ai_draft.settings, "ANTHROPIC_API_KEY", "k"):
        assert ai_draft.deliver_draft(order.pk, int(CHAT), 6, "Анвар", snapshot["token"])

    assert _edits(telegram)[-1]["text"] == "З" * 4000  # заявка вернулась к исходному виду
    assert len(_sent(telegram)) == 1 and cache.get(chat_text._key(int(CHAT), 6)) is None
