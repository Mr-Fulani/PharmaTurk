"""
Страница «Политика конфиденциальности»: вместо общего шаблона — кто управляет сайтом, какие данные
сайт на самом деле получает, зачем, кому передаёт и как их удалить.

Решение владельца 31.12.2026 (замечание Google Merchant Center «Искажение фактов»): оператор —
«Mudaroba» без имени и юридической формы, адрес как в кабинете Google, почта support@mudaroba.com.
Перечень данных сверен с кодом: заявка, аккаунт, отзывы, рекомендации, согласие на cookies,
GA4 и Метрика только после согласия; данных карт сайт не запрашивает.

Поле заменяется целиком и только если в нём дословно прежний шаблон: правленное в админке
миграция не трогает. Без сети и R2.
"""
from django.db import migrations

# поле → (было, стало)
PRIVACY = {
    "content_ru": (
        "<div class=\"prose max-w-none\"><h2>Политика конфиденциальности</h2><p>Мы ценим вашу конфиденциальность и обрабатываем персональные данные в соответствии с действующим законодательством. На этой странице объясняется, какие данные мы собираем, как мы их используем и защищаем.</p><h3>Какие данные мы собираем</h3><p>Мы можем собирать контактную информацию, историю заказов и данные для оплаты, необходимые для обработки заказов и обслуживания клиентов.</p><h3>Как мы используем данные</h3><p>Ваши данные используются для обработки заказов, отправки служебных сообщений и улучшения сервиса. Мы не продаём персональные данные третьим лицам.</p><h3>Безопасность</h3><p>Мы внедряем соответствующие меры безопасности для защиты данных. Для деталей свяжитесь со службой поддержки.</p></div>",
        "<div class=\"prose max-w-none\"><h2>Политика конфиденциальности</h2><p>Сайтом mudaroba.com управляет Mudaroba. Адрес: Beyazıt, Fatih, Стамбул 34126, Турция. По вопросам о персональных данных пишите на support@mudaroba.com.</p><h3>Какие данные мы получаем</h3><ul><li><strong>Заявка.</strong> Имя, телефон, по желанию email, имя в Telegram или WhatsApp, адрес доставки и комментарий — то, что вы указываете при оформлении. В заявке «Найдём товар» — ещё ссылка или фото товара, если вы их прикладываете.</li><li><strong>Аккаунт.</strong> Email и данные профиля, которые вы заполняете сами: имя, телефон, страна, город, адреса доставки. При входе через Google или привязке Telegram — идентификатор вашего аккаунта в этом сервисе.</li><li><strong>Отзывы и вопросы</strong>, которые вы оставляете на сайте.</li><li><strong>Действия на сайте.</strong> Просмотренные товары — для блока рекомендаций; ваш выбор в окне о cookies вместе с IP-адресом и сведениями о браузере.</li><li><strong>Cookies и статистика.</strong> Необходимые cookies нужны для работы сайта: список заявки, вход, язык и валюта. Статистику посещений — Google Analytics и Яндекс Метрику — мы включаем только после вашего согласия в окне о cookies.</li></ul><p>Данные банковских карт на сайте не запрашиваются и не хранятся: способ оплаты согласуется с менеджером.</p><h3>Зачем они нужны</h3><p>Чтобы обработать заявку, связаться с вами, рассчитать стоимость и организовать доставку, отвечать на обращения и улучшать сайт. Сообщения о заявке и напоминания отправляем на email или в Telegram, которые вы указали; от напоминаний можно отказаться в профиле или по ссылке в письме.</p><h3>Кому мы их передаём</h3><p>Мы не продаём персональные данные. Службе доставки передаём имя, телефон и адрес получателя — без этого заявку не выполнить. Сайт, почта и статистика (при вашем согласии) работают на сторонних сервисах, которые обрабатывают данные по нашему поручению.</p><h3>Хранение и удаление</h3><p>Данные хранятся, пока действует аккаунт или пока они нужны для заявки и учёта. Чтобы узнать, какие данные о вас есть, исправить или удалить их, напишите на support@mudaroba.com.</p><h3>Безопасность</h3><p>Сайт работает по защищённому соединению (HTTPS).</p></div>"
    ),
    "content_en": (
        "<div class=\"prose max-w-none\"><h2>Privacy Policy</h2><p>We value your privacy and handle your personal data in accordance with applicable laws. This page explains how we collect, use and protect your information.</p><h3>Information we collect</h3><p>We may collect contact information, order history and payment details necessary to process orders and provide customer service.</p><h3>How we use data</h3><p>Your data is used to process orders, send transactional emails, and improve our services. We do not sell personal data to third parties.</p><h3>Security</h3><p>We implement appropriate security measures to protect your data. For more details, contact support.</p></div>",
        "<div class=\"prose max-w-none\"><h2>Privacy Policy</h2><p>The website mudaroba.com is operated by Mudaroba. Address: Beyazıt, Fatih, Istanbul 34126, Türkiye. For questions about personal data, write to support@mudaroba.com.</p><h3>What data we receive</h3><ul><li><strong>Request.</strong> Name, phone, optionally email, your Telegram or WhatsApp name, delivery address and comment — what you enter when placing a request. In a “We’ll find it” request — also a link or a photo of the product, if you attach them.</li><li><strong>Account.</strong> Email and the profile details you fill in yourself: name, phone, country, city, delivery addresses. If you sign in with Google or link Telegram — your account identifier in that service.</li><li><strong>Reviews and questions</strong> you leave on the site.</li><li><strong>Activity on the site.</strong> Viewed products — for the recommendations block; your choice in the cookie window together with the IP address and browser details.</li><li><strong>Cookies and statistics.</strong> Necessary cookies keep the site working: request list, sign-in, language and currency. Visit statistics — Google Analytics and Yandex Metrica — are switched on only after your consent in the cookie window.</li></ul><p>Bank card details are not requested or stored on the site: the payment method is agreed with a manager.</p><h3>Why we need it</h3><p>To process your request, contact you, calculate the cost and arrange delivery, answer enquiries and improve the site. Messages about a request and reminders are sent to the email or Telegram you provided; you can turn reminders off in your profile or via the link in the email.</p><h3>Who we share it with</h3><p>We do not sell personal data. A delivery service receives the recipient’s name, phone and address — a request cannot be fulfilled without it. The site, email and statistics (with your consent) run on third-party services that process data on our behalf.</p><h3>Storage and deletion</h3><p>Data is kept while the account is active or while it is needed for a request and records. To find out what data we hold about you, or to correct or delete it, write to support@mudaroba.com.</p><h3>Security</h3><p>The site works over a secure connection (HTTPS).</p></div>"
    ),
    "meta_description_ru": (
        "Политика конфиденциальности Mudaroba. Мы защищаем ваши персональные данные и не передаём их третьим лицам.",
        "Политика конфиденциальности Mudaroba: какие данные сайт получает, зачем они нужны, кому передаются и как их удалить."
    ),
    "meta_description_en": (
        "Mudaroba Privacy Policy. We protect your personal data and do not share it with third parties.",
        "Mudaroba Privacy Policy: what data the site receives, why it is needed, who it is shared with and how to delete it."
    ),
}


def _replace(apps, forward):
    Page = apps.get_model('pages', 'Page')
    page = Page.objects.filter(slug='privacy').first()
    if page is None:
        return
    changed = []
    for field, (old, new) in PRIVACY.items():
        source, target = (old, new) if forward else (new, old)
        if (getattr(page, field) or '') == source:
            setattr(page, field, target)
            changed.append(field)
    if changed:
        page.save(update_fields=changed)


def forwards(apps, schema_editor):
    _replace(apps, forward=True)


def backwards(apps, schema_editor):
    _replace(apps, forward=False)


class Migration(migrations.Migration):

    dependencies = [
        ('pages', '0012_about_medicines_reference'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
