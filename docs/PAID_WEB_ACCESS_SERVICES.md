# Платные web-access сервисы: возможности, бюджет и повторное использование

Последняя сверка кода, production-конфигурации и кабинета провайдера: **2026-08-31**  
Правки кода после сверки: окно карточки для обычного прокси и сообщение об отказе — **2026-11-26**  
Владелец: catalog-commerce / infrastructure  
Область: supplier parsers, проверки цены и наличия, CAPTCHA/anti-bot transport

## Смена провайдера: Decodo вместо Bright Data (02.12.2026)

С 01.12.2026 Bright Data навсегда отключил аккаунты, связанные с Турцией (санкционные
ограничения), наш аккаунт деактивирован. На проде с 01.12 14:16 прокси отвечает
`407 Auth failed`, с 02.12 FLO через Web Unlocker не проверяется. Решение владельца:

- **обычный прокси — Decodo residential, турецкие адреса**, оплата за трафик (около $4/GB
  без абонентской платы; наш расход 0,1–3 GB в месяц). Правила Decodo запрещают только
  клиентов из России и Беларуси ([FAQ](https://decodo.com/faq/billing/can-customers-from-russia-and-belarus-use-decodo-services),
  [цены](https://decodo.com/proxies/residential-proxies/pricing));
- **FLO — через тот же прокси**, без отдельного «решателя капчи» (дорого). FLO показывает
  reCAPTCHA в основном адресам дата-центров; если с домашним турецким адресом капча
  останется, покупатели видят последние сохранённые цены, вопрос решается отдельно;
- Web Unlocker Bright Data выключен (`FLO_WEB_UNLOCKER_ENABLED=false`), код клиента
  (`apps/scrapers/base/web_unlocker.py`) пока оставлен, но не используется; переменные
  `BRIGHTDATA_WEB_UNLOCKER_*` устарели;
- CA Bright Data (`backend/certs/brightdata_root_ca_44445.crt`) и особая проверка хоста
  `brd.superproxy.io` удалены: Decodo TLS не инспектирует, `SCRAPER_PROXY_CA_BUNDLE` пустой.

Провайдер меняется одной переменной `SCRAPER_PROXY_URL` (общий «адаптер» — обычный
HTTP-прокси URL, его понимают `httpx`, `requests` и загрузчик фото). Формат Decodo
([документация](https://help.decodo.com/docs/residential-proxy-user-pass-requests)):

```
SCRAPER_PROXY_URL=http://user-ЛОГИН-country-tr:ПАРОЛЬ@gate.decodo.com:7000
SCRAPER_PROXY_CA_BUNDLE=
FLO_WEB_UNLOCKER_ENABLED=false
```

Какие источники ходят через прокси, решает галочка «Использовать прокси» у настройки
парсера в админке (на 02.12: Zara, Bershka, Pull and Bear, Massimodutti, Flo,
akakce-supplement-stock, aloparca). Повторы, таймауты, окна «раз в сутки», оповещение
владельцу и мягкий отказ не менялись. Отказ прокси (`407`) по-прежнему даёт сообщение
владельцу в Telegram, теперь с текстом про Decodo.

### Временный возврат Bright Data (05.12.2026)

04.12.2026 Bright Data снова включил наш аккаунт **на переходный период** (письмо
«Account Reactivation»): доступ могут опять изменить после их проверки. Пока Decodo не
подключён, прокси остаётся прежним (`brd.superproxy.io:44445`). Он инспектирует TLS,
поэтому CA возвращён в образ (`backend/certs/brightdata_root_ca_44445.crt`), а на сервере
задано `SCRAPER_PROXY_CA_BUNDLE=/app/certs/brightdata_root_ca_44445.crt`. Особая проверка
хоста не возвращалась, Web Unlocker остаётся выключенным. При переходе на Decodo:
вписать его `SCRAPER_PROXY_URL` и очистить `SCRAPER_PROXY_CA_BUNDLE`.

Разделы ниже описывают устройство при Bright Data и сохранены как история; цены и
кабинет в них относятся к Bright Data.

Этот документ описывает платные транспортные возможности Bright Data, которые были
подключены к Mudaroba до 01.12.2026. Он не является бухгалтерским отчётом: баланс, фактический
расход и актуальную цену перед новым rollout всегда сверяйте в кабинете провайдера.

## Краткий выбор транспорта

| Возможность | Когда использовать | Единица оплаты | Состояние в Mudaroba |
| --- | --- | --- | --- |
| Decodo Residential proxy (TR) | сайту достаточно другого IP/географии и обычного HTTP-клиента; с 02.12.2026 и FLO | трафик, GB | доступен через `SCRAPER_PROXY_URL` и server-owned `ScraperConfig.use_proxy` |
| Bright Data Web Unlocker API | сайт стабильно возвращает CAPTCHA/anti-bot challenge или неполный JS HTML | запросы/results, CPM | **выключен с 02.12.2026** (аккаунт закрыт); был включён для FLO в card/cart событиях |
| Bright Data Browser API | нужны клики, scroll, формы или полноценная browser session | отдельный Browser API тариф | **не подключён**; требует отдельного решения и бюджета |

Не используйте Web Unlocker как browser automation. Провайдер прямо отделяет
получение разблокированного HTML/JSON от сценариев с кликами и навигацией.

## Текущий тариф и защита от расходов

На дату сверки кабинет показывает:

- account plan: **Pay as you go**, без месячного commitment;
- Web Unlocker Free Tier: **5 000 запросов в месяц**;
- Pay-as-you-go Web Unlocker: **$1.50 за 1 000 запросов**;
- для зоны `flo_unlocker` установлен лимит **4 900 REQ/month** с действием
  `Suspend zone and Alert`;
- auto recharge для Proxy & Web-Scraper API/IDE **выключен**;
- payment methods уже есть в аккаунте, но их реквизиты не хранятся в репозитории;
- premium domains для зоны выключены; FLO не был в premium allowlist на дату сверки.

При полностью платном расходе 4 900 запросов по ставке $1.50/1K верхняя оценка —
**$7.35 за месяц**. Free Tier может покрыть этот объём, но код не должен предполагать,
как провайдер применит credits: источником правды остаются Billing и Cost Explorer.

В зоне доступен Manual `expect`. Это важно для бюджета: при включённых custom
features Bright Data может считать **все запросы, включая неуспешные**, хотя обычный
Web Unlocker PAYG заявлен как pay-only-for-success. Текущий FLO adapter не отправляет
manual `expect`: product-only marker превращал штатный redirect снятого товара в
дорогой timeout. Приложение также не делает свой повтор платного запроса;
внутренними retry/IP rotation управляет сам провайдер.

Официальные источники:

- [Web Unlocker pricing](https://brightdata.com/pricing/web-unlocker);
- [Web Unlocker features и billing custom expect](https://docs.brightdata.com/scraping-automation/web-unlocker/features);
- [Pay as you go и auto recharge](https://docs.brightdata.com/general/account/billing-and-pricing/payment);
- [проверка payment method и free credit](https://docs.brightdata.com/general/account/billing-and-pricing/payment-verification).

Нельзя включать auto recharge, добавлять средства, менять тариф или повышать лимит
зоны без явного подтверждения владельца проекта.

## Native Residential proxy

Возможности:

- турецкий egress и обход блокировок по репутации IP;
- rotation/session средствами провайдера;
- совместимость с обычными `httpx`, `requests` и `curl-cffi` parser adapters;
- единый transport для источников, которым не требуется provider-side CAPTCHA solver.

Текущий код:

- URL и credentials берутся только из server-owned `SCRAPER_PROXY_URL`;
- proxy активируется только совпавшим active/enabled `ScraperConfig.use_proxy`;
- CA провайдера с TLS-инспекцией задаётся `SCRAPER_PROXY_CA_BUNDLE` (нечитаемый файл —
  парсер не стартует); у Decodo инспекции нет, переменная пустая (до 02.12.2026 здесь
  был закреплённый CA Bright Data для порта `44445`);
- `verify=False` запрещён; client-controlled proxy URL не принимается;
- для разных источников пока используется один глобальный proxy URL.

Цена native proxy зависит от account/zone. Кабинет на дату сверки показывал
Residential pay-per-GB **$8/GB**; перед новым источником цену нужно перепроверить.
Этот transport подходит, например, для Zara/Inditex и Akakçe, если одного
residential IP достаточно. CAPTCHA solver он сам по себе не гарантирует.

## Web Unlocker API

Возможности провайдера:

- автоматические proxy rotation и retries;
- CAPTCHA solving и anti-bot обход;
- browser/TLS fingerprint и user-agent rotation;
- геотаргетинг;
- автоматический JavaScript rendering;
- ожидание конкретного элемента или текста (`x-unblock-expect`);
- возврат HTML/JSON; отдельно доступны markdown и screenshot режимы;
- асинхронный API для будущих больших batch workloads.

Текущая реализация намеренно уже возможностей провайдера:

- fixed endpoint `https://api.brightdata.com/request`;
- только HTTPS targets из server-owned host allowlist;
- сейчас разрешены только `flo.com.tr` и `www.flo.com.tr`;
- API key и zone name читаются из secrets, не из request пользователя;
- manual `x-unblock-expect` не отправляется;
- `country=tr`, `format=raw`, browser rendering включён;
- timeout 60 секунд, тело не больше 10 MiB; UI карточки ждёт terminal status
  примерно 78 секунд, чтобы provider response и Celery reconciliation успели завершиться;
- проверяются target status, непустое тело, CAPTCHA markers, product marker и SKU;
- чистая rendered-страница категории без `window.productDetail` означает снятый URL;
- карточка получает только открытый цвет и не обходит sibling colour URLs, поэтому
  одно открытие карточки означает не более одного платного supplier request;
- секреты, response body и provider credentials не пишутся в логи.

Зона провайдера дополнительно ограничена production egress IP и FLO target hosts.
При создании нового adapter этого недостаточно расширить: предпочтительна отдельная
zone или отдельный узкий allowlist с собственным лимитом и canary.

## Где платный запрос разрешён сейчас

Web Unlocker можно активировать только из явного интерактивного события:

1. пользователь открыл карточку — frontend делает один `POST .../source-refresh`;
2. пользователь открыл корзину — frontend делает один `POST /orders/cart/revalidate`,
   backend последовательно проверяет все подходящие строки корзины.

Poll статуса карточки выполняет только `GET` к Mudaroba и не вызывает поставщика.
React Strict Mode дубли подавляются promise/single-flight. Cart GET, add/update,
acknowledge и checkout используют сохранённый snapshot и не делают supplier HTTP.

Фоновая задача `catalog.refresh_source_offers` не зарегистрирована и не присутствует
в `CELERY_BEAT_SCHEDULE`. Полный импорт FLO также не включает Web Unlocker только
из-за environment flag. Это защищает free tier от незаметного batch-расхода.
Ночная сверка наличия ([NIGHTLY_STOCK_CHECK.md](NIGHTLY_STOCK_CHECK.md)) платные
источники не открывает: FLO, Zara/Inditex, Akakçe и Aloparça (с 25.11.2026 — через прокси, только
сбор и проверка при открытии карточки) стоят в `NIGHTLY_STOCK_CHECK_PAID_SOURCES`,
а настройки парсера с прокси останавливают источник до запроса. Там же — оценка
стоимости, если владелец решит их включить.

### Расход зоны `flo_unlocker` (сверка кода 2026-10-21)

- **Карточка.** До окна свежести каждое открытие после завершения предыдущей
  проверки (секунды) делало новый платный запрос: state TTL 300 с и lock 150 с
  повторов не сдерживают, throttle — 30/мин и 1000/сутки на IP. Теперь URL,
  успешно проверенный за `PRODUCT_CARD_SOURCE_REFRESH_FRESHNESS_SECONDS["flo"]`
  (по умолчанию 24 ч, решение владельца 2026-10-21;
  `ProductSourceOffer.last_successful_check_at`), не запрашивается: ответ `idle`,
  сохранённые данные. Успешную проверку пишут
  обновление карточки, полный импорт и проверка корзины. Ошибка окно не
  открывает — следующее открытие снова делает запрос (circuit breaker: 5 временных
  ошибок за 60 с закрывают источник на 60 с). Это касается и отклонённого, но уже
  оплаченного ответа (другая identity, anomaly guard, неполная матрица).
- **Оценка.** 4 900 запросов в месяц ≈ 163 в сутки. При окне 24 ч товар стоит не
  больше 1 запроса в сутки на карточке: ≈ 160 разных товаров FLO в сутки при любой
  частоте открытий. Строка корзины (предложение конкретного размера) тратит
  отдельный запрос, тоже не чаще раза в 24 ч.
- **Корзина.** При `SOURCE_OFFER_CART_ENFORCEMENT_ENABLED=true` и FLO в
  `SOURCE_OFFER_VERIFICATION_SOURCES` открытие `/cart` проверяет строку FLO платно,
  только если её предложение не было успешно проверено за то же окно (24 ч). Иначе
  берётся сохранённый результат без запроса. Checkout поставщика не вызывает.
- **Зона приостановлена, лимит исчерпан, кончился баланс.** Отказ самого Bright Data
  (402/407/401 или 400/403 с `x-brd-error-code`) — `PaidAccessUnavailableError`, код
  проверки `paid_access_unavailable`, не повторяемый (circuit breaker не
  открывается). Данные не меняются. Карточка: `failed/paid_access_unavailable`,
  покупка не блокируется, пометка «Цена будет уточнена менеджером». Корзина: строка
  входит в заявку по сохранённой цене каталога с той же пометкой
  (`manager_price_confirmation`). Заказ — заявка менеджеру, онлайн-оплаты нет.

### Обычный прокси: карточка не чаще раза в сутки (26.11.2026)

Обычный прокси оплачивается за объём, и предела расхода на него в коде нет. Поэтому
карточка источника из `PRODUCT_CARD_SOURCE_REFRESH_CARD_FRESHNESS_SECONDS` (по умолчанию
`zara`, `bershka`, `pullandbear`, `massimodutti`, `akakce` — по 24 ч), успешно проверенная
за это окно, при открытии повторно не запрашивается: ответ `idle`, сохранённые данные.
Раньше каждое открытие карточки Zara/Inditex и БАДа с продавцом Akakçe было новым
запросом через прокси.

- Окно действует **только на карточке**. Список заявки эти источники проверяет заново при
  каждом открытии, как раньше (общее окно карточки и Списка —
  `PRODUCT_CARD_SOURCE_REFRESH_FRESHNESS_SECONDS`, там только `flo` и `aloparca`).
- Ошибка окно не открывает: после неудачной проверки следующее открытие снова делает запрос.
- **Поиск продавца БАДа на Akakçe** (товар, у которого продавец ещё не найден) этим окном
  не ограничивается — предложения ещё нет, сверять время не с чем. У поиска свои сроки:
  «не нашли» — `SUPPLEMENT_STOCK_DISCOVERY_NO_MATCH_TTL_SECONDS` (6 ч), ошибка —
  `SUPPLEMENT_STOCK_DISCOVERY_ERROR_TTL_SECONDS` (5 мин); хранятся в Redis.
- Выключить для источника: убрать его из настройки (пустой объект `{}` — выключить всем).

### Сообщение владельцу об отказе Bright Data (26.11.2026)

Когда Bright Data сам отклоняет запрос — нет денег на балансе, аккаунт или зона
приостановлены, исчерпан лимит (`PaidAccessUnavailableError`, ответ прокси 407, ошибка
прокси с кодом 402/407) — в чат ошибок (`TELEGRAM_CHAT_ID`) уходит одно сообщение:
что случилось, что перестало обновляться, что сделать. Код —
`apps/monitoring/paid_access_alert.py`.

- Проверочных запросов нет: сообщение — реакция на отказ, полученный обычной работой
  (карточка, Список заявки, поиск продавца БАДа, сбор из админки). Пока платными
  источниками никто не пользуется, об остановке аккаунта сообщение не придёт.
- Не чаще раза в сутки на все источники вместе (ключ в Redis); если Telegram недоступен —
  следующая попытка через час.
- Блокировка самим магазином (403, CAPTCHA) и сетевые сбои сообщением не считаются.
- Выключить: `PAID_ACCESS_ALERT_ENABLED=false`.

## Правила повторного использования

Перед подключением другого магазина:

1. Сначала проверить direct HTTP, затем native proxy. Web Unlocker выбирать только
   при подтверждённом challenge/CAPTCHA или неполном JS response.
2. Зафиксировать один business event, который имеет право тратить запрос. Не включать
   scheduled/background обход без отдельного бюджета.
3. Добавить отдельный feature flag и точный parser/source allowlist.
4. Разрешить только точные HTTPS hostnames. URL, zone, country, proxy и credentials
   не должны приходить от клиента.
5. Если нужен manual `expect`, выбрать marker, общий для успешного и штатного
   not-found ответа, но невозможный на CAPTCHA. Product-only marker использовать
   нельзя: он делает корректный not-found неотличимым от provider failure.
6. Проверять identity: supplier SKU/external id должен совпадать с сохранённым offer.
7. Ограничить timeout, response bytes, concurrency, rate и число запросов на событие.
8. Не добавлять app-level retry поверх Web Unlocker. Любое изменение retry требует
   пересчёта worst-case стоимости.
9. Настроить provider target/IP allowlists, monthly `Suspend and Alert` и Cost Explorer.
10. Пройти fixture tests, один staging canary и один bounded production canary.

Подходящие кандидаты для переиспользования: точечные проверки price/stock на
Zara/Inditex, Akakçe и других supplier cards, где обычный proxy стабильно не проходит.
Неподходящие сценарии: логин в аккаунты, social account management, массовый импорт
каталога без бюджета, произвольный URL fetch и действия в браузере.

## Наблюдаемость и аварийное отключение

Проверять:

- application log `flo_web_unlocker_request` — outcome, target host, status и bytes;
- `source_offer_verification_total{source,outcome}`;
- `product_card_source_refresh_total{source,outcome}`;
- Billing → Cost Explorer и usage конкретной zone;
- provider limit alerts и account balance alerts.

При неожиданном росте расхода:

1. `FLO_WEB_UNLOCKER_ENABLED=false` и recreate только application containers;
2. выключить источник в `PRODUCT_CARD_SOURCE_REFRESH_SOURCES` и/или
   `SOURCE_OFFER_VERIFICATION_SOURCES`;
3. suspend zone в Bright Data;
4. сохранить логи и выяснить event/request cardinality до повторного включения;
5. не повышать лимит и не включать auto recharge как способ скрыть runaway traffic.

## Секреты и аудит

Никогда не коммитить API key, proxy password, card data, полный `.env` или raw curl с
credentials. В документации допустимы только имена env, zone и несекретные policy.
Production secret file должен иметь права `0600`; API key следует ротировать после
утечки и не выводить даже в диагностический stdout.
