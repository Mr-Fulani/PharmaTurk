from django.db import migrations, models

# Тексты для клиентов вне России: из Стамбула товар везёт курьер в страну клиента, дальше — местная почта.
# Утверждены владельцем 09.12.2026. Обычные text_ru/text_en владелец мог править в админке — их не трогаем.
DELIVERY_RU = """{товары}

Товары: {сумма товаров}
Доставка из Стамбула (%(kind)s): {сумма доставки}
Итого: {итого}

Как всё проходит:
1. Мы выкупаем товар в Турции и передаём его в Стамбуле курьеру, который летит в вашу страну — в ваш город или ближайший к нему.
2. Оттуда отправляем на ваш адрес местной почтой.
3. Доставку внутри вашей страны вы оплачиваете отдельно при получении — в сумму выше она не входит.

Сроки: %(terms)s

Если есть дополнительные вопросы — задавайте, с радостью отвечу. Если всё подходит — напишите, и я пришлю детали по оплате."""

DELIVERY_EN = """{товары}

Items: {сумма товаров}
Delivery from Istanbul (%(kind)s): {сумма доставки}
Total: {итого}

How it works:
1. We buy the items in Turkey and hand them over in Istanbul to a courier flying to your country — to your city or the nearest one.
2. From there we send the parcel to your address by local post.
3. Delivery within your country is paid separately on receipt — it is not included in the amount above.

Delivery time: %(terms)s

If you have any questions, just ask — I will be glad to help. If everything suits you, let me know and I will send the payment details."""

ABROAD_TEXTS = {
    "air": (
        DELIVERY_RU % {"kind": "авиа", "terms": "авиадоставка — от 3 до 14 дней."},
        DELIVERY_EN % {"kind": "air", "terms": "air delivery takes 3 to 14 days."},
    ),
    "ground": (
        DELIVERY_RU % {"kind": "наземная", "terms": "наземная доставка — от 14 до 21 дня."},
        DELIVERY_EN % {"kind": "ground", "terms": "ground delivery takes 14 to 21 days."},
    ),
    "shipped": (
        "Здравствуйте, {имя}! Ваш заказ №{номер} отправлен из Стамбула. Как только он прибудет в вашу страну и уйдёт "
        "на ваш адрес, пришлю трек-номер. Доставка внутри страны оплачивается при получении. Если есть вопросы — пишите.",
        "Hello, {имя}! Your order No. {номер} has been sent from Istanbul. As soon as it arrives in your country and is "
        "forwarded to your address, I will send you the tracking number. Delivery within your country is paid on "
        "receipt. If you have any questions, just write.",
    ),
}


def fill_abroad_texts(apps, schema_editor):
    Template = apps.get_model("orders", "ClientMessageTemplate")
    for key, (text_ru, text_en) in ABROAD_TEXTS.items():
        # Только пустые поля «вне России»; обычные тексты не меняются
        Template.objects.filter(key=key, text_ru_abroad="").update(text_ru_abroad=text_ru)
        Template.objects.filter(key=key, text_en_abroad="").update(text_en_abroad=text_en)


class Migration(migrations.Migration):
    """Второй вариант готовых сообщений — для клиентов вне России. Только база, без сети."""

    dependencies = [
        ('orders', '0028_order_processing_purchased'),
    ]

    operations = [
        migrations.AddField(
            model_name='clientmessagetemplate',
            name='text_ru_abroad',
            field=models.TextField(blank=True, help_text='Если телефон заявки не российский (+7) и в адресе нет «Россия», «Russia», «РФ». Пусто — уйдёт обычный текст по-русски.', verbose_name='Текст по-русски — клиент вне России'),
        ),
        migrations.AddField(
            model_name='clientmessagetemplate',
            name='text_en_abroad',
            field=models.TextField(blank=True, help_text='Английская заявка клиента вне России. Пусто — уйдёт обычный английский текст.', verbose_name='Текст по-английски — клиент вне России'),
        ),
        migrations.RunPython(fill_abroad_texts, migrations.RunPython.noop),
    ]
