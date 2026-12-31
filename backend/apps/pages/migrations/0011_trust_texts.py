"""
Страницы «О нас», «Возврат товара», «Доставка и оплата»: тексты без неподтверждаемых обещаний.

Решение владельца 31.12.2026 по замечанию Google Merchant Center «Искажение фактов» (висит с
23.11.2026): убрать «100% оригинальность» и «официальных дистрибьюторов», не ставить лекарства в
один ряд с товарами, оставить один срок возврата денег (5–10 рабочих дней), убрать фразу о
бесплатной доставке (её нет), показать адрес как в кабинете Google; правила возврата на лекарства
не распространяются.

Меняются только дословно совпадающие фрагменты: правленное в админке миграция не трогает.
Без сети и R2.
"""
from django.db import migrations

ADDRESS_RU = 'Beyazıt, Fatih, Стамбул 34126, Турция'
ADDRESS_EN = 'Beyazıt, Fatih, Istanbul 34126, Türkiye'

# slug → поле → [(было, стало), …]
REPLACEMENTS = {
    'about-us': {
        'content_ru': [
            (
                'от поиска нужного дефицитного препарата до его безопасной доставки прямо к вашей двери.',
                'от поиска нужного товара до его доставки к вашей двери.',
            ),
            (
                'Сделать так, чтобы оригинальные медикаменты, премиальные витамины, брендовая одежда и '
                'техника из Турции были доступны каждому жителю СНГ так же легко и быстро, как если бы вы '
                'сходили в магазин у дома.',
                'Сделать так, чтобы товары из Турции — витамины и БАДы, одежда, обувь, техника — были '
                'доступны жителям СНГ так же просто, как покупка в магазине у дома.',
            ),
            (
                '<strong>Только подлинные товары.</strong> Мы закупаем лекарства исключительно в '
                'лицензированных аптеках Турции, а одежду и технику — у официальных дистрибьюторов. Мы '
                'гарантируем 100% оригинальность каждого отправленного товара.',
                '<strong>Закупка под вашу заявку.</strong> Заказ на сайте — это заявка менеджеру: товар '
                'под заявку закупается у продавца. Mudaroba не является официальным представителем брендов.',
            ),
            (
                '<strong>Бережная и правильная доставка.</strong> Мы прекрасно понимаем, насколько важны '
                'температурные режимы для медикаментов и сохранность хрупких вещей. Каждая посылка '
                'упаковывается с максимальной тщательностью и заботой.',
                '<strong>Бережная доставка.</strong> Каждую посылку упаковываем так, чтобы хрупкие вещи '
                'доехали целыми.',
            ),
            # Строки списка — по одной: на сайте переводы строк \r\n.
            ('<li>Жизненно важные и дефицитные лекарственные препараты.</li>', '<li>БАДы и витамины.</li>'),
            ('<li>Качественные БАДы и витамины мировых брендов.</li>', '<li>Одежду, обувь и электронику.</li>'),
            (
                '<li>Оригинальную одежду, обувь и электронику по ценам ниже рынка СНГ.</li>',
                '<li>Мебель, парфюмерию и другие товары из каталога.</li>',
            ),
            (
                '<h3>Главное для нас — это вы</h3>',
                '<p>Лекарства на сайте не продаются: сведения о них справочные, препарат подбирает '
                'менеджер по заявке.</p>\n<h3>Главное для нас — это вы</h3>',
            ),
            (
                'За каждым заказом, будь то редкое лекарство для близкого человека или долгожданная '
                'покупка для себя, стоит реальная история.',
                'За каждым заказом стоит реальная история.',
            ),
            (
                'Оставьте логистику нам, а сами наслаждайтесь результатом!</em></p>',
                'Оставьте логистику нам, а сами наслаждайтесь результатом!</em></p>\n'
                f'<p><strong>Адрес:</strong> {ADDRESS_RU}.</p>',
            ),
        ],
        'content_en': [
            (
                'from finding that rare medication you need to delivering it safely right to your door.',
                'from finding the product you need to delivering it to your door.',
            ),
            (
                'To make original medicines, premium vitamins, branded clothing, and electronics from '
                'Turkey accessible to everyone as easily and quickly as going to your local store.',
                'To make goods from Turkey — vitamins and supplements, clothing, footwear and electronics '
                '— as easy to get as a purchase at your local store.',
            ),
            (
                '<strong>100% Original Products.</strong> We purchase medicines exclusively from licensed '
                'pharmacies in Turkey, and clothing and electronics from official distributors. We '
                'guarantee the authenticity of every single item we ship.',
                '<strong>Purchased for your request.</strong> An order on the site is a request to a '
                'manager: the product is then purchased from a seller. Mudaroba is not an official '
                'representative of the brands.',
            ),
            (
                '<strong>Careful and Proper Delivery.</strong> We fully understand the critical importance '
                'of temperature control for medications and the safety of fragile items. Every parcel is '
                'packed with the utmost care and attention.',
                '<strong>Careful Delivery.</strong> Every parcel is packed carefully so that fragile items '
                'arrive intact.',
            ),
            ('<li>Vital and hard-to-find medications.</li>', '<li>Supplements and vitamins.</li>'),
            (
                '<li>High-quality supplements and vitamins from global brands.</li>',
                '<li>Clothing, footwear and electronics.</li>',
            ),
            (
                '<li>Original clothing, footwear, and electronics at competitive prices.</li>',
                '<li>Furniture, perfumery and other goods from the catalogue.</li>',
            ),
            (
                '<h3>You are our top priority</h3>',
                '<p>Medicines are not sold on the site: medicine pages are for reference only, and a '
                'manager selects a medicine on request.</p>\n<h3>You are our top priority</h3>',
            ),
            (
                "Behind every order—whether it's a rare medicine for a loved one or a long-awaited "
                'purchase for yourself—there is a real story.',
                'Behind every order there is a real story.',
            ),
            (
                'Leave the logistics to us, and enjoy the results!</em></p>',
                'Leave the logistics to us, and enjoy the results!</em></p>\n'
                f'<p><strong>Address:</strong> {ADDRESS_EN}.</p>',
            ),
        ],
        'meta_description_ru': [
            (
                'Mudaroba — сервис заказа товаров из Турции. Лекарства, БАДы, медицинские товары, одежда, '
                'электроника и многое другое. Доставляем по всей России и СНГ.',
                'Mudaroba — сервис заказа товаров из Турции: БАДы, одежда, обувь, электроника и многое '
                'другое, а также справочник лекарств. Доставляем по России и СНГ.',
            ),
        ],
        'meta_description_en': [
            (
                'Mudaroba — a service for ordering goods from Turkey. Medicines, supplements, medical '
                'products, clothing, electronics and more. Delivery across Russia and CIS.',
                'Mudaroba — a service for ordering goods from Turkey: supplements, clothing, footwear, '
                'electronics and more, plus a medicines reference. Delivery across Russia and the CIS.',
            ),
        ],
    },
    'returns': {
        'content_ru': [
            (
                'Товар должен быть в оригинальном состоянии и упаковке.</p>',
                'Товар должен быть в оригинальном состоянии и упаковке.</p><p>На лекарства эти правила '
                'не распространяются: сведения о лекарствах на сайте справочные.</p>',
            ),
        ],
        'content_en': [
            (
                'Items must be in original condition and packaging.</p>',
                'Items must be in original condition and packaging.</p><p>These rules do not apply to '
                'medicines: medicine pages on the site are for reference only.</p>',
            ),
        ],
        'meta_description_ru': [
            (
                'Условия возврата и обмена товаров, заказанных через Mudaroba. Мы гарантируем качество '
                'каждого заказа и готовы решить любой вопрос.',
                'Условия возврата и обмена товаров, заказанных через Mudaroba: 14 дней с момента '
                'получения, возврат денег — 5–10 рабочих дней.',
            ),
        ],
        'meta_description_en': [
            (
                'Terms for returns and exchanges of goods ordered through Mudaroba. We guarantee the '
                'quality of every order.',
                'Terms for returns and exchanges of goods ordered through Mudaroba: 14 days from receipt, '
                'refunds within 5–10 business days.',
            ),
        ],
    },
    'delivery': {
        'content_ru': [
            (
                'в зависимости от веса, габаритов и адреса. Могут действовать акции с бесплатной доставкой.',
                'в зависимости от веса, габаритов и адреса.',
            ),
        ],
        'content_en': [
            (
                'based on weight, dimensions and destination. Free shipping promotions may apply.',
                'based on weight, dimensions and destination.',
            ),
        ],
    },
}


def _replace(apps, forward):
    Page = apps.get_model('pages', 'Page')
    for slug, fields in REPLACEMENTS.items():
        page = Page.objects.filter(slug=slug).first()
        if page is None:
            continue
        changed = []
        for field, pairs in fields.items():
            value = getattr(page, field) or ''
            for old, new in pairs:
                source, target = (old, new) if forward else (new, old)
                # Дописанная фраза: «было» входит в «стало» (и наоборот для убранной) — если текст
                # уже в нужном виде, повторный запуск ничего не меняет.
                if source in target and target in value:
                    continue
                if source in value:
                    value = value.replace(source, target)
            if value != (getattr(page, field) or ''):
                setattr(page, field, value)
                changed.append(field)
        if changed:
            page.save(update_fields=changed)


def forwards(apps, schema_editor):
    _replace(apps, forward=True)


def backwards(apps, schema_editor):
    _replace(apps, forward=False)


class Migration(migrations.Migration):

    dependencies = [
        ('pages', '0010_about_payment_text'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
