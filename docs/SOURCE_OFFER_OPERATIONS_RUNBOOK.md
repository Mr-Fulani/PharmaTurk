# Source offer: эксплуатация и диагностика

Последняя проверка по коду: 2026-08-31
Владелец: catalog-commerce
Контур: parser adapters → `ProductSourceOffer` → открытие карточки/корзины → snapshot checkout

> Фоновый refresh удалён. Сетевые проверки допустимы только при открытии карточки
> товара и один раз при открытии корзины. Add/update/acknowledge/checkout не обращаются
> к поставщику и используют сохранённый snapshot.
>
> Исключение с 28.10.2026 — ночная сверка наличия бесплатных источников (LCW, IKEA,
> UmmaLand) с 01:00 до 06:30 тем же путём, что обновление карточки:
> [NIGHTLY_STOCK_CHECK.md](NIGHTLY_STOCK_CHECK.md). Платные источники она не трогает.

Этот runbook относится только к лёгкой проверке одного сохранённого supplier offer.
Он не разрешает запуск полного импорта всех парсеров и не заменяет подтверждение
заказа у поставщика.

## Безопасный порядок включения

Все новые флаги по умолчанию выключены. Включайте их отдельными deploy/config шагами:

1. применить migrations `catalog 0202`, `orders 0010` и `orders 0011` на копии
   production data, затем в staging;
2. включить `SOURCE_OFFER_RECORDING_ENABLED=true`, выполнить dry-run backfill и
   проверить заполненность admin без изменения корзины;
3. включить `SOURCE_OFFER_VERIFICATION_ENABLED=true` и один источник в
   `SOURCE_OFFER_VERIFICATION_SOURCES`; оставить cart/background/catalog projection
   выключенными;
4. проверить latency, error outcomes, price/stock changes и circuit breaker;
5. включить cart enforcement, выполнить обычный и crypto staging smoke;
6. только после стабильного окна включить catalog/YML projection.
7. отдельно включить `PRODUCT_CARD_SOURCE_REFRESH_ENABLED=true` сначала для одного
   parser key. Этот reader/writer не зависит от background refresh и не должен
   включаться сразу для всего allowlist.

Не включайте пустой allowlist как первый rollout: при включённой verification пустое
значение означает все зарегистрированные adapters.

## Флаги и ограничения

| Переменная | Безопасное начальное значение | Назначение |
| --- | --- | --- |
| `SOURCE_OFFER_VERIFICATION_ENABLED` | `false` | главный выключатель сетевой проверки |
| `SOURCE_OFFER_VERIFICATION_SOURCES` | один parser key | allowlist источников; пусто = все |
| `SOURCE_OFFER_MANUAL_ONLY_SOURCES` | `instagram` | жёсткий denylist live-проверки/проекции; источник не меняет цену и наличие карточки/корзины |
| `SOURCE_OFFER_CART_ENFORCEMENT_ENABLED` | `false` | применение snapshot-проверки в cart/checkout |
| `SOURCE_OFFER_CATALOG_PROJECTION_ENABLED` | `false` | DB-only projection свежего status в detail/YML |
| `PRODUCT_CARD_SOURCE_REFRESH_ENABLED` | `false` | async обновление спарсенной карточки при открытии |
| `PRODUCT_CARD_SOURCE_REFRESH_SOURCES` | один parser key | обязательный allowlist; пусто означает, что ни один товар не eligible |
| `PRODUCT_CARD_SOURCE_REFRESH_STATE_TTL_SECONDS` | `300` | freshness/success TTL и защита от повторных запросов |
| `PRODUCT_CARD_SOURCE_REFRESH_ERROR_TTL_SECONDS` | `30` | короткий cooldown retryable source errors |
| `PRODUCT_CARD_SOURCE_REFRESH_LOCK_SECONDS` | `150` | singleflight одной карточки, дольше hard timeout task |
| `PRODUCT_CARD_SOURCE_REFRESH_TIMEOUT_SECONDS` | `12` | таймаут одного запроса к поставщику, 1..30 с; для FLO при включённом Web Unlocker вместо него `FLO_WEB_UNLOCKER_TIMEOUT_SECONDS` |
| `PRODUCT_CARD_SOURCE_REFRESH_MAX_RETRIES` | `1` | повторы запроса внутри одного refresh, 0..2; слот concurrency держится `timeout × (retries + 1) + 5` с |
| `PRODUCT_CARD_SOURCE_REFRESH_FRESHNESS_SECONDS` | `{"flo":86400}` | JSON по источникам, до 7 суток: предложение, успешно проверенное в этом окне, не запрашивается повторно ни на карточке, ни в корзине (бережёт лимит платного FLO); у остальных источников 0 |
| `PRODUCT_CARD_SOURCE_REFRESH_CARD_FRESHNESS_SECONDS` | `{"zara":86400,"bershka":86400,"pullandbear":86400,"massimodutti":86400,"akakce":86400}` | то же окно, но только для карточки (источники через платный прокси); Список заявки эти источники проверяет заново |
| `PAID_ACCESS_ALERT_ENABLED` | `true` | сообщение в чат ошибок, когда платный прокси (Decodo) отклоняет запросы; не чаще раза в сутки (`docs/PAID_WEB_ACCESS_SERVICES.md`) |
| `PRODUCT_CARD_SOURCE_REFRESH_MIN_PRICE_RATIO` | `0.05` | anomaly guard: новая цена дешевле `0.05 ×` текущей цены товара (или цены offer в той же валюте) отклоняется как `invalid_payload` и не сохраняется; 0.001..1 |
| `PRODUCT_CARD_SOURCE_REFRESH_MAX_PRICE_RATIO` | `20` | та же проверка сверху: новая цена дороже `20 ×` текущей отклоняется; 1..1000 |
| `SCRAPER_PRICE_REFRESH_DISABLED_SOURCES` | `instagram` | повторный полный импорт может обновить контент/медиа, но не сохранённую цену |
| `FLO_WEB_UNLOCKER_TIMEOUT_SECONDS` | `60` | устарело с 02.12.2026 (Web Unlocker выключен); было окно одного provider request |

On-demand verifier сохраняет timeout/retry, per-source rate/concurrency, single-flight
и circuit breaker. Планового batch-прохода больше нет.

Instagram является manual-only источником: отсутствие цены в подписи поста не означает
отсутствие товара. Такие карточки считаются доступными по сохранённым данным, не
выбираются для live-проверки карточки/корзины и не получают автоматическое обновление
цены при повторном Instagram-импорте. Чтобы включить цену в будущем, источник нужно
одновременно удалить из обоих denylist только после появления надёжного price/stock API.

## Платный transport и бюджет

`SCRAPER_PROXY_URL` (с 02.12.2026 — Decodo) является тарифицируемым внешним
transport; Bright Data Web Unlocker выключен (аккаунт закрыт), абзац о нём ниже — история. Их возможности, актуальная модель оплаты, лимит зоны, правила выбора и
чек-лист повторного использования описаны в
[`PAID_WEB_ACCESS_SERVICES.md`](PAID_WEB_ACCESS_SERVICES.md).

Для FLO Web Unlocker допустим только из product-card-open и cart-revalidate. Один
business event не должен превращаться в batch crawl или app-level retry. FLO
использует browser rendering без manual `expect`: product-only expectation делал
redirect снятого товара дорогим timeout. Карточка проверяет только один сохранённый
цвет; provider limit `Suspend zone and Alert` обязателен, а auto recharge не
включается без отдельного подтверждения владельца.

Async API зоны не используется в интерактивных карточке и корзине: production-canary
оставался `202 pending` дольше пяти минут. Интерактивный путь остаётся синхронным и
ограниченным одним 60-секундным запросом; async пригоден только для будущих batch jobs,
где многоминутное ожидание допустимо.

## Read-only rollout audit

До изменения feature flags выполните отчёт на копии production data, затем тем же
artifact — в staging:

```bash
docker compose exec backend poetry run python manage.py \
  audit_source_offer_rollout --format json --fail-on-blockers
```

Команда выполняет только aggregate SELECT и чтение `django_migrations`. Она не пишет
в catalog/cart/orders, не вызывает parser и не использует Redis. JSON содержит:

- применённость `catalog.0202`, `orders.0010` и `orders.0011`;
- число source-кандидатов, покрытие active offers и legacy fake stock `3/1000`;
- availability/stock precision, freshness, errors и разбивку по parser key;
- состояние CartItem/OrderItem source columns, если их миграции применены;
- текущие feature flags, `blockers`, `warnings` и `ready_for_source_rollout`.

`--fail-on-blockers` предназначен для release job. Не продолжайте rollout при missing
migration, нулевом покрытии кандидатов, cart/background без общего verification flag
или verification с пустым allowlist. Fake stock, never-checked и stale offers выводятся
как warnings: их нужно разобрать до enforcement, но они не меняются этой командой.

Текстовый формат удобен для ручного просмотра:

```bash
docker compose exec backend poetry run python manage.py audit_source_offer_rollout
```

Cart API, issue codes и конфликтные ответы описаны в
`docs/SOURCE_OFFER_CART_API.md`.

## Что смотреть

В Django admin откройте «Предложения источников». Таблица read-only показывает parser,
domain, status/stock/price, актуальность, число ошибок подряд, последний error code и
текущее состояние circuit breaker. Фильтры позволяют отделить never checked и stale.

Prometheus endpoint проекта — `/metrics`. Основные ряды:

- `source_offer_verification_total{source,outcome}` — результат каждой проверки;
- `source_offer_verification_seconds` — latency histogram;
- `source_offer_verification_changes_total{source,field}` — price/availability/stock drift;
- `source_offer_stale_backlog` — число stale active offers в allowlist;
- `source_offer_background_refresh_total{outcome}` — состояние scheduled runs.
- `product_card_source_refresh_total{source,outcome}` — результат полного card refresh;
- `product_card_source_refresh_seconds{source}` — latency полного card refresh;
- `product_card_source_refresh_changes_total{source,field}` — изменения raw price и
  созданные/обновлённые variants/sizes.

Репозиторные alert rules находятся в
`ops/prometheus/source_offer_alerts.yml`. В Compose проекта Prometheus/Alertmanager не
развёрнуты, поэтому production monitoring должен подключить этот файл, заменить
`runbook_url` на абсолютный URL и проверить правила штатным `promtool check rules`.
Наличие файла в репозитории само по себе не доставляет уведомления.

## Диагностика алертов

### Error rate или открытый circuit

1. Сгруппируйте `source_offer_verification_total` по `source,outcome`.
2. Отличайте `not_found/gone` от `timeout/access_blocked/source_unreachable`.
3. Проверьте один offer в admin: trusted HTTPS domain, parser key, SKU/variant/size,
   `last_error_code` и `consecutive_failures`.
4. Проверьте изменения supplier HTML/API на staging fixture, не на cart GET.
5. Не очищайте весь Redis. Circuit сам закрывается после recovery timeout. Если
   исправление подтверждено и требуется срочная проверка, дождитесь recovery и
   поставьте один bounded task.

### Burst изменения цен

1. Сверьте валюту supplier offer и курс; не сравнивайте TRY и публичный RUB напрямую.
2. Выберите несколько offers из одного source и подтвердите цену на первоисточнике.
3. Проверьте parser selector/API field на ошибочную old/list price.
4. При массовом неверном результате выключите конкретный source в allowlist. Не
   переписывайте цены каталога массовой командой до исправления adapter и dry-run.

## Безопасный ручной повтор

Сначала выполните task как синхронный bounded вызов в staging. Он уважает общий lock,
batch, allowlist, circuit и rate limits:

```bash
docker compose exec backend poetry run python manage.py shell -c \
  "from apps.catalog.services.source_offer_background_refresh import refresh_stale_source_offers as r; print(r())"
```

Ожидаемые статусы: `disabled`, `already_running` или `completed`. Поля `selected`,
`checked`, `successful`, `retryable_errors`, `permanent_errors`, `outcomes` и
`stale_total` нужны для решения, можно ли продолжать rollout. Повторный вызов не
создаёт offers и не запускает media/AI/dedup pipelines.

Для проверки регистрации без запуска supplier HTTP:

```bash
docker compose exec celeryworker poetry run celery -A config inspect registered
```

## Поиск продавца БАДов: `discover_supplement_stock_offers`

БАД продаётся по живой цене, только если у товара есть активный offer `akakce` (цена
продавца и наличие да/нет); `ilacfiyati` даёт лишь справочную цену. Offer появляется двумя
путями:

- **Автоматически, по требованию.** Кнопка «Проверить цену и наличие» на карточке БАДа,
  кроме справочной проверки цены, ставит Celery-задачу
  `catalog.discover_supplement_stock_offer` (очередь `celery`, soft/hard limit 55/60 с,
  до 2 повторов через 60 с при временной ошибке). Задача ставится, только если
  `SUPPLEMENT_STOCK_DISCOVERY_ENABLED=true`, `SOURCE_OFFER_VERIFICATION_ENABLED=true`,
  `akakce` есть в `SOURCE_OFFER_VERIFICATION_SOURCES` и в `SUPPLEMENT_STOCK_ADAPTER_SOURCES`,
  в БД есть активный `ScraperConfig` akakce с `use_proxy=True`, у товара ещё нет активного
  offer akakce и нет отрицательного кэша.
- **Вручную** — командой ниже: первый canary, разбор конкретного товара, небольшой прогон.

Что делает: ищет турецкое название БАДа (`external_data["source_name"]`, а не
русское AI-название из `name` — по нему Akakce ничего не находит) на Akakce (до 5 кандидатов) и принимает кандидата только
при строгом совпадении названия (все числа — дозировка, количество — должны совпасть) и
с отрывом от второго кандидата не меньше 0.05. Затем открывает страницу товара и берёт
самого дешёвого продавца в наличии из JSON-LD. С `--apply` сохраняет один
`ProductSourceOffer` (`parser_key=akakce`, `priority=20`, продавец в `response_metadata`);
уже существующий активный offer никогда не перезаписывает. На товар — до двух запросов
через платный прокси; действуют лимиты `akakce` в `SOURCE_OFFER_SOURCE_CONCURRENCY` и
`SOURCE_OFFER_SOURCE_RATE_PER_MINUTE` и circuit breaker источника.

| Флаг | Что делает |
| --- | --- |
| без `--apply` | dry-run: ищет и показывает кандидата (`matched_dry_run`), ничего не пишет, в том числе отрицательный кэш |
| `--apply` | сохраняет найденные offers и отрицательный кэш |
| `--create-config` | только с `--apply`: создаёт `ScraperConfig` `akakce-supplement-stock` (прокси, `sync_enabled=False`), если активного нет |
| `--supplement-id N`, `--slug S` | конкретные `SupplementProduct`; флаги можно повторять |
| `--limit N` | 1..100, по умолчанию 10; товары берутся по возрастанию id |

Команда не смотрит на `SUPPLEMENT_STOCK_DISCOVERY_ENABLED` и отрицательный кэш (они нужны
только автоматическому пути), но без активного `ScraperConfig` akakce завершается ошибкой,
если не указан `--create-config`. Товар с уже найденным offer возвращает `existing` без
запросов к источнику, но занимает место в `--limit`, поэтому для разбора указывайте
`--supplement-id`/`--slug`.

```bash
docker compose exec backend poetry run python manage.py \
  discover_supplement_stock_offers --supplement-id 123            # dry-run одного БАДа
docker compose exec backend poetry run python manage.py \
  discover_supplement_stock_offers --supplement-id 123 --apply    # сохранить offer
```

Статусы в выводе: `created`, `existing`, `matched_dry_run`, `no_match` (нет уверенного
совпадения), `missing_product_identity`, `error:<код>` с `retryable=true|false`
(`source_not_configured`, `source_circuit_open`, `rate_limited`, `source_busy`, коды
парсера). Последняя строка — `DRY-RUN: {...}` или `APPLY: {...}` со счётчиками.

Связанные переменные (`backend/config/settings.py`):

| Переменная | Default | Назначение |
| --- | --- | --- |
| `SUPPLEMENT_STOCK_DISCOVERY_ENABLED` | `false` | автоматический поиск по кнопке на карточке |
| `SUPPLEMENT_STOCK_DISCOVERY_REQUEST_TIMEOUT_SECONDS` | `12` | таймаут запроса к Akakce, 3..20 с |
| `SUPPLEMENT_STOCK_DISCOVERY_ENQUEUE_LOCK_SECONDS` | `60` | повторно не ставить задачу для того же товара, 10..300 с |
| `SUPPLEMENT_STOCK_DISCOVERY_NO_MATCH_TTL_SECONDS` | `21600` | отрицательный кэш после `no_match` и окончательной ошибки, 60..86400 с |
| `SUPPLEMENT_STOCK_DISCOVERY_ERROR_TTL_SECONDS` | `300` | отрицательный кэш после временной ошибки, 60..86400 с |

Отрицательный кэш — ключ `supplement-stock-discovery:v1:negative:<product_id>` в кэше
Django; успешный `--apply` его снимает. Массовые прогоны идут через платный прокси —
только с согласия владельца (`PAID_WEB_ACCESS_SERVICES.md`).

## Согласованность витрины и feed

Catalog projection читает только свежие строки БД и никогда не вызывает parser. Один
свежий sellable offer подтверждает supplier availability, но не отменяет ручной
`is_available=false` магазина. Чтобы выставить out-of-stock или discontinued, все
активные enabled offers должны иметь свежий окончательный статус.
Stale/unknown/unreachable/unsupported сохраняет старое catalog-состояние.

Detail API проецирует `availability_status` и `is_available`; frontend использует их
в публичном Offer JSON-LD и скрывает кнопки покупки при `is_available=false`. YML
использует тот же resolver. Sitemap продолжает включать активную страницу независимо
от наличия, поэтому out-of-stock/discontinued карточка остаётся HTTP 200 и показывает
блок рекомендаций/аналогов.

## Rollback

Откатывайте readers, не данные:

1. `SOURCE_OFFER_CATALOG_PROJECTION_ENABLED=false`;
2. `PRODUCT_CARD_SOURCE_REFRESH_ENABLED=false`;
3. `SOURCE_OFFER_CART_ENFORCEMENT_ENABLED=false`;
4. удалите проблемный parser key из allowlist или выключите verification полностью;
5. оставьте offer history и immutable order snapshots для аудита.

Paid webhook не запускает parser и не должен меняться при этом rollback. Откат таблиц
после production orders требует экспорта source snapshots и отдельного change plan.
