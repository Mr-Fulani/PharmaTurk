# Документация Mudaroba

Индекс документации репозитория. Актуальное имя продукта — **Mudaroba**; `PharmaTurk` встречается в исторических именах путей, репозитория и мобильного клиента.

## Что считать источником правды

При расхождении документов используйте следующий порядок:

1. исполняемый код, миграции, `pyproject.toml` / `poetry.lock` и `package.json` / `package-lock.json`;
2. `.env.example`, production env example и Compose/Dockerfile текущей ветки;
3. [корневой README](../README.md), [README для разработчика](../README-DEV.md) и [актуальный roadmap](ROADMAP.md);
4. тематические руководства;
5. старые analysis/summary/plan документы — только как исторический контекст.

Документ без даты проверки не следует использовать как production runbook без сверки с кодом.

## Основные документы

| Документ | Назначение | Статус |
| --- | --- | --- |
| [AUDIT_2026-08-09.md](AUDIT_2026-08-09.md) | полный security/architecture/documentation audit, проверки и release gates | итоговый отчёт 2026-08-09 |
| [README.md](../README.md) | продукт, архитектура, быстрый старт и security baseline | актуализирован 2026-08-21 |
| [README-DEV.md](../README-DEV.md) | локальная разработка, тесты, seed и permissions | актуализирован 2026-08-21 |
| [ROADMAP.md](ROADMAP.md) | текущий backlog и отделённый snapshot июня 2026 | актуализирован 2026-08-21, сделанное в октябре — 2026-10-22 |
| [TECH_DEBT.md](TECH_DEBT.md) | реестр подтверждённого открытого технического долга | актуализирован 2026-10-22 (раздел за октябрь 2026) |
| [SOURCE_OFFER_CART_VERIFICATION_PLAN.md](SOURCE_OFFER_CART_VERIFICATION_PLAN.md) | рабочий план проверки цены и наличия первоисточника в корзине и checkout | активен с 2026-08-27 |
| [STALE_PRODUCTS.md](STALE_PRODUCTS.md) | «Неактуальные товары» в админке: скрыть и удалить вместе с файлами только по решению владельца, предохранители, журнал и восстановление | 2026-10-28 |
| [SEO_AI_VISIBILITY.md](SEO_AI_VISIBILITY.md) | ТЗ «SEO и видимость в ИИ-поиске» (09.11.2026): что было, что сделано, что ждёт решения владельца; блок фактов на главной, FAQ препаратов, llms.txt, title, картинки-превью ru/en, единые сроки доставки; что сделано вне кода 10.11 (Cloudflare, Яндекс Бизнес, Search Console) | 2026-11-10 |
| [YANDEX_INDEXING.md](YANDEX_INDEXING.md) | Почему Яндекс почти не индексирует сайт (09.11.2026): сбой Яндекса с 7 октября, данные Вебмастера, проверка сайта роботом, Clean-param, что нажимать в Вебмастере и что уже сделано (переобход, Яндекс Бизнес, Always Use HTTPS) | 2026-11-10 |
| [INDEXNOW.md](INDEXNOW.md) | IndexNow для Bing и Яндекса: какие страницы товаров уходят (без изменений цены), ключ, дневной предел, включение и проверка | 2026-11-02 |
| [PRODUCT_SEARCH.md](PRODUCT_SEARCH.md) | поиск товаров на сайте: подготовленный текст товара (`ProductSearchIndex`), нормализация, поиск по словам, порядок по точности, «Показать ещё», пересчёт и команда `rebuild_product_search_index`, выкатка и откат | 2026-11-05 |
| [PRODUCT_SEARCH_EXPLAIN_2026-11-05.md](PRODUCT_SEARCH_EXPLAIN_2026-11-05.md) | скорость поиска после инцидента 05.11.2026: EXPLAIN было/стало и готовые SQL (COUNT и страница) для проверки на проде только чтением | 2026-11-05 |
| [CROSS_SOURCE_DUPLICATES.md](CROSS_SOURCE_DUPLICATES.md) | одинаковые товары FLO ↔ SuperStep: по штрихкоду (запасной признак — бренд + артикул), показ более дорогого, скрытый дубль, временный редирект 307, команда и включение | 2026-11-04 |
| [ILACFIYATI_DUPLICATES.md](ILACFIYATI_DUPLICATES.md) | дубли лекарств и БАДов ilacfiyati с разными адресами («…-2»): откуда берутся, правка парсера (перенос адреса по штрихкоду, «Pasif» не заводится), команда `hide_ilacfiyati_duplicates` по списку пар с 301 и откатом | 2026-11-09 |
| [ILACFIYATI_TWIN_PAGES.md](ILACFIYATI_TWIN_PAGES.md) | две страницы ilacfiyati одного препарата (служебный номер 1111111…): остаётся страница с ценой, вторая не создаётся или скрывается с 301, сомнения — на проверку; команда `hide_ilacfiyati_twin_pages` | 2026-11-04 |
| [HOSPITAL_MEDICINES.md](HOSPITAL_MEDICINES.md) | больничные препараты (растворы, диализ, пробы, радиофармпрепараты, только госцена): признак `is_hospital`; с ценой — как обычное лекарство с подписью «Больничный препарат» (цену не скрываем, решение 19.11.2026), без цены — «Больничный препарат · цена по запросу», заявка без суммы; правило «похоже на больничный» для новых лекарств из IlacFiyati и сверка `check_hospital_medicines` | 2026-11-19 |
| [DRUG_CHECK.md](DRUG_CHECK.md) | проверка лекарства по SKRS (TİTCK), IlacFiyati и прайсу склада: кнопка «Проверить сейчас», окно по названию или штрихкоду, строка проверки в сообщении о заявке, еженедельная загрузка файлов; на сайте ничего не меняет (TD-044) | 2026-11-13 |
| [NIGHTLY_STOCK_CHECK.md](NIGHTLY_STOCK_CHECK.md) | ночная сверка наличия у бесплатных продавцов (LCW, IKEA, UmmaLand), предохранители, кандидаты «нет у продавца», оценка стоимости FLO/Zara | 2026-10-28 |
| [PRODUCT_CARD_SOURCE_REFRESH_PLAN.md](PRODUCT_CARD_SOURCE_REFRESH_PLAN.md) | план и статус обновления цены/вариантов спарсенной карточки при открытии | активен с 2026-08-29 |
| [SOURCE_OFFER_OPERATIONS_RUNBOOK.md](SOURCE_OFFER_OPERATIONS_RUNBOOK.md) | rollout, метрики, alerting и безопасный повтор source-offer checks; поиск продавца БАДов (`discover_supplement_stock_offers`) | актуализирован 2026-08-31, переменные обновления карточки и поиск продавца БАДов — 2026-10-22 |
| [PRODUCTION_MONITORING_RUNBOOK.md](PRODUCTION_MONITORING_RUNBOOK.md) | synthetic/readiness watchdog, Telegram delivery, дедупликация, внешняя проверка доступности и triage | актуализирован 2026-10-19 |
| [PROD_DISK_AND_REDIS.md](PROD_DISK_AND_REDIS.md) | что занимает диск прода, очистка образов при деплое, лимиты Redis и ротация логов | снимок 2026-10-18 |
| [DB_BACKUP.md](DB_BACKUP.md) | ежедневный бэкап базы в отдельный бакет R2, проверка, включение и восстановление с нуля на новом сервере | 2026-10-19 |
| [PROD_MEMORY.md](PROD_MEMORY.md) | лимиты памяти контейнеров, брокер и кэш в разных Redis, swap, применение без потери очередей | после инцидента 2026-10-19 |
| [PROD_DB_MAINTENANCE.md](PROD_DB_MAINTENANCE.md) | ночная чистка сессий Django и логов парсеров, первая чистка, VACUUM / VACUUM FULL и их блокировки; autovacuum таблиц товаров после массовых правок | снимок 2026-10-19, autovacuum — 2026-10-21 |
| [PROD_ORIGIN_SECURITY.md](PROD_ORIGIN_SECURITY.md) | Cloudflare Full (strict): сертификат Let's Encrypt на 443 и его продление (включено 13.11), закрытие прямого доступа (Hetzner Cloud Firewall), IPv6-обход | 2026-11-13 |
| [SECURITY_CSP.md](SECURITY_CSP.md) | CSP в режиме enforce и откат на Report-Only, приёмник `/api/csp-report/`, refresh JWT в HttpOnly cookie, следующий шаг — nonce (TD-018/TD-033) | 2026-11-13 |
| [PROD_ROOT_MAINTENANCE.md](PROD_ROOT_MAINTENANCE.md) | под root: обновления ОС и Docker, swap, журнал systemd, перезагрузка в тихий час | 2026-10-19 |
| [AUDIT_2026-10-19_PARSERS_CATALOG.md](AUDIT_2026-10-19_PARSERS_CATALOG.md) | почему не запускаются Instagram/UmmaLand/Akakce, товары без картинки и цены, сброс интервалов beat при деплое | отчёт 2026-10-19 |
| [AUDIT_2026-10-20_PARSERS.md](AUDIT_2026-10-20_PARSERS.md) | живые пробы всех парсеров (на 20.10 их было 13; сейчас 11 — ilacabak удалён в #131), найденные и исправленные баги, что решить по Instagram/UmmaLand/akakce | отчёт 2026-10-20 |
| [AUDIT_2026-10-26_PARSERS.md](AUDIT_2026-10-26_PARSERS.md) | проверка всех парсеров (категории + карточки с цветами/размерами): таблица «парсер → что проверено → итог», сбой БАДов у ilacfiyati, исправления LCW/Inditex/Akakçe | отчёт 2026-10-26 |
| [PARSER_MODES.md](PARSER_MODES.md) | три режима каждого парсера (товар, категория до конца, весь сайт / профиль Instagram), как запустить в админке, откуда берутся категории | 2026-10-21 |
| [PAID_WEB_ACCESS_SERVICES.md](PAID_WEB_ACCESS_SERVICES.md) | Платный прокси: Decodo с 02.12.2026 (Bright Data закрыт), тарифы, бюджет, возможности | актуализирован 2026-12-02 |
| [SOURCE_OFFER_CART_API.md](SOURCE_OFFER_CART_API.md) | Cart API: verification fields, issue codes, 409/503 и действия клиента | актуализирован 2026-08-27 |
| [DEPLOY.md](../DEPLOY.md) | production deployment и rollback | проверен 2026-08-21, актуализирован 2026-10-22 (бэкап в R2, origin 443, Redis) |
| [scripts/release/README.md](../scripts/release/README.md) | скрипты релиза: проверка, миграции, выкладка, откат, сокращённый backend-релиз | актуализирован 2026-10-18 |
| [MANAGEMENT_COMMANDS.md](MANAGEMENT_COMMANDS.md) | справочник management-команд, которые не описаны в тематических доках; устаревшие помечены | 2026-10-22 |
| [DEVELOPMENT_RULES.md](DEVELOPMENT_RULES.md) | правила SEO, backend/frontend и e-commerce | актуализирован 2026-11-10 |
| AUDIT_2026-10-15_SEO_GROWTH.md | аудит качества, SEO и воронки 15.10: P0 (фейковая карта в checkout, аналитика, заявка на лекарства, Rx-разметка, картинки под Disallow, сырой контент, пустые категории) закрыты к 17.10 | локальный отчёт владельца, в репозиторий не коммитится (`.gitignore`) |

## Доменная документация

### Каталог, SEO и frontend

- [CATALOG_FAVORITES_PROXY_MEDIA.md](CATALOG_FAVORITES_PROXY_MEDIA.md) — доменные id, избранное, R2 и proxy-media;
- [FURNITURE_ATTRIBUTES_BACKFILL.md](FURNITURE_ATTRIBUTES_BACKFILL.md) — безопасный backfill характеристик мебели;
- [AUTO_PARTS_AI_DESIGN.md](AUTO_PARTS_AI_DESIGN.md) — дизайн домена автозапчастей: OEM-номера, применимость, обработка без LLM;
- [HOW_TO_ORDER_PAGE.md](HOW_TO_ORDER_PAGE.md) — страница «Как заказать»: разделы, SEO, позиция баннеров `how_to_order`;
- [MERCHANT_CENTER_MISREPRESENTATION.md](MERCHANT_CENTER_MISREPRESENTATION.md) — замечание Google Merchant Center «Искажение фактов» (с 23.11.2026): что исправлено в текстах сайта 31.12.2026, что делается руками (порог бесплатной доставки, запрос проверки);
- [BRAND_RIGHTS_HOLDERS.md](BRAND_RIGHTS_HOLDERS.md) — страница «Правообладателям» `/pravoobladatelyam`, строка «не официальный представитель бренда» на карточке, галочка бренда «Не выгружать на товарные площадки» (фиды, разметка, Merchant Center);
- [TURKISH_PHARMACY_PAGE.md](TURKISH_PHARMACY_PAGE.md) — страница «Аптеки Турции» `/turetskaya-apteka`: кластер «аптека в Турции», тексты, FAQPage, поиск, футер;
- [images/og-default/README.md](images/og-default/README.md) — картинка-превью сайта (og:image) ru/en: что на ней, где используется (`lib/ogImage.js`), как пересобрать;
- [images/og-categories/README.md](images/og-categories/README.md) — превью разделов каталога 1200×630 ru/en (og:image разделов и брендов), сборка кодом `build_og_categories.py`;
- [images/logo-seal/README.md](images/logo-seal/README.md) — логотип (сургучная печать с пальмой): исходник, файлы и где они стоят, где логотипа нет, значок вкладки и кэш браузера, пересборка, файлы для соцсетей;
- [MEDICINE_LANDING_PAGES.md](MEDICINE_LANDING_PAGES.md) — посадочные страницы медикаментов: SEO подкатегорий и корня, 17 подборок по правилам АТХ/формы, адреса, админка;
- [MEDICINE_DRUG_PAGES_AND_BLOG.md](MEDICINE_DRUG_PAGES_AND_BLOG.md) — страницы препаратов `/drugs/<slug>` (бренд и все формы), блог, отчёт по товарам со спросом, микроразметка;
- [BRAND_PAGE_PERFORMANCE.md](BRAND_PAGE_PERFORMANCE.md) — скорость страницы бренда: замеры, детоаст `external_data`, частичные индексы 0217, `view=card`;
- [CATALOG_SEARCH_DEMAND.md](CATALOG_SEARCH_DEMAND.md) — порядок «Популярные» по спросу из поиска: таблица «Спрос из поиска», формула `sort_rank`, команды `import_search_demand` и `recompute_sort_ranks`, как обновлять и выключать;
- [CATALOG_LIST_PERFORMANCE.md](CATALOG_LIST_PERFORMANCE.md) — скорость списков разделов и брендов (ноябрь 2026): `view=card` только с полями карточки, копии вариантов подзапросом по индексам 0217, было → стало;
- [PERFORMANCE_CWV_2026-10.md](PERFORMANCE_CWV_2026-10.md) — Core Web Vitals на телефоне: как мерить (PageSpeed, локальный A/B с прокси `/api`), замеры до/после, что отвергли, что осталось;
- [CATALOG_MAINTENANCE_COMMANDS.md](CATALOG_MAINTENANCE_COMMANDS.md) — битые медиа (`repair_broken_media`), бренды производителей лекарств/БАДов, бренды FLO вместо «Другое» (`repair_flo_brands`), доменные записи прежнего типа после смены типа товара (`retire_stale_domain_records`), эфирные масла PHYTOIL из БАДов в «Эфирные масла» (`move_essential_oils_from_supplements`), одежда из «Спорттоваров» в одежду (`move_clothing_out_of_sports`), ложные зачёркнутые цены (`clear_heuristic_old_prices`), названия LC Waikiki (`repair_lcw_names`);
- [CATEGORY_MARKUP_INHERITANCE.md](CATEGORY_MARKUP_INHERITANCE.md) — наследование товарной наценки: бренд → категория → родитель → глобальная;
- [HOME_BLOCKS.md](HOME_BLOCKS.md) — тема оформления и блоки главной в админке: экраны, ключи блоков, API `settings/appearance`, перенос галочки блока отзывов, «Хиты продаж» без лекарств и справочный блок лекарств;
- [brand-counts-cache.md](brand-counts-cache.md) — счётчики товаров брендов: снимок в кэше, Beat раз в 60 с;
- [ANALYTICS_EVENTS.md](ANALYTICS_EVENTS.md) — согласие, события GA4/Метрики и цели, как проверять;
- [DESIGN_THEMES.md](DESIGN_THEMES.md) — темы оформления («Кремовая», «Изник», «Зелёная аптека»): переменные, шрифты, правила;
- [HYDRATION_ERRORS_GUIDE.md](HYDRATION_ERRORS_GUIDE.md) — диагностика hydration;
- [TZ_SEO_PERF_FIXES.md](TZ_SEO_PERF_FIXES.md) — архивное ТЗ и отчёт SEO/performance от 2026-06-12;
- [frontend/LOCALIZATION_GUIDE.md](../frontend/LOCALIZATION_GUIDE.md) — локализация frontend;
- [frontend/FRONTEND-IMPROVEMENTS.md](../frontend/FRONTEND-IMPROVEMENTS.md) — накопленные frontend-идеи, не текущий release plan.

### Заказы, платежи и коммуникации

- [CRYPTO_PAYMENTS.md](../CRYPTO_PAYMENTS.md) — CoinRemitter и жизненный цикл криптоинвойса;
- [notifications-and-receipts.md](notifications-and-receipts.md) — каналы уведомлений и PDF-чеки;
- [ADMIN_PRODUCT_LINKS.md](ADMIN_PRODUCT_LINKS.md) — кнопки «На сайте» и «У продавца» вверху карточки любого товара в админке;
- [ADMIN_TWO_FACTOR.md](ADMIN_TWO_FACTOR.md) — второй фактор входа в админку: код из приложения, запасные коды, включение сотрудником, сброс при потере телефона;
- [ADMIN_HOME_TILES.md](ADMIN_HOME_TILES.md) — плитки частых разделов на главной админки (заявки, пользователи, корзины, цены) и единый вид кнопок-ссылок;
- [ORDER_PROCESSING.md](ORDER_PROCESSING.md) — обработка заявок в админке: отметка «Обработка», ответственный, история, фильтры;
- [CART_REMINDERS.md](CART_REMINDERS.md) — напоминания о неотправленном Списке заявки: включение в админке, кому и когда, отписка, журнал;
- [TELEGRAM_CHANNEL.md](TELEGRAM_CHANNEL.md) — Telegram-канал с карточками лекарств, БАДов и масел: очередь, расписание, что не публикуется, инструкция владельцу;
- [VK_YML_FEED.md](VK_YML_FEED.md) — YML-фид для ВК/Яндекса: фоновая сборка, ссылки разделов, фото в ВК, лимиты ВК и категории;
- [FEEDBACK_TRANSLATIONS.md](FEEDBACK_TRANSLATIONS.md) — переводы отзывов и вопросов: где заполнять в админке;
- [GUEST_TESTIMONIALS.md](GUEST_TESTIMONIALS.md) — отзывы о сервисе без входа в аккаунт: проверка перед показом, защита от спама, выключатель в админке;
- [backend/apps/users/AUTHENTICATION.md](../backend/apps/users/AUTHENTICATION.md) — способы входа, JWT, лимиты частоты, Google/VK/Telegram;
- [SOCIAL_AUTH_PRODUCTION.md](SOCIAL_AUTH_PRODUCTION.md) — production OAuth/social auth;
- [DUPLICATE_MODERATION_GUIDE.md](../DUPLICATE_MODERATION_GUIDE.md) — модерация дублей.

### AI, рекомендации и фоновые задачи

- [AI_GUIDE.md](../AI_GUIDE.md) — основной AI workflow;
- [AI_RUNS_ADMIN_GUIDE.md](AI_RUNS_ADMIN_GUIDE.md) — пошагово: массовый AI-прогон, обслуживание и перевод абзацев инструкций (Batch API) кнопками в админке;
- [MEDICINE_PARAGRAPH_SHIFT_2026-10-20.md](MEDICINE_PARAGRAPH_SHIFT_2026-10-20.md) — сдвинутые переводы в памяти абзацев инструкций: правила без LLM, цифры, `medicine_paragraph_audit` и порядок действий на проде;
- [MEDICINE_TRANSLATION_KNOWLEDGE_BASE.md](MEDICINE_TRANSLATION_KNOWLEDGE_BASE.md) — база переводов инструкций TR/RU/EN (память, словарь веществ, стандартные фразы, глоссарий), проверка памяти агентами Haiku 23.10.2026, словари МНН и брендов и замена строк на сайте 24.10.2026 и как базой пользуются новые лекарства;
- [SEO_MEDICINES.md](SEO_MEDICINES.md) — SEO карточек лекарств кодом: правила, из чего собирается, как менять надёжно;
- [SEO_NONMEDICAL_PRODUCTS.md](SEO_NONMEDICAL_PRODUCTS.md) — названия, title, description и ключевые слова обуви, одежды и аксессуаров правилами, слова из исследования спроса;
- [SUPPLEMENTS_AI.md](SUPPLEMENTS_AI.md) — карточки БАДов: название, SEO и состав кодом, словарь турецких слов состава, описание моделью, проверки модерации;
- [CONTROLLED_SUBSTANCES.md](CONTROLLED_SUBSTANCES.md) — препараты, запрещённые или ограниченные к ввозу в РФ, KZ, UZ: справочник, отметка, админка, что проверить юристу;
- [AI_MODULE_OVERVIEW.md](../AI_MODULE_OVERVIEW.md) — состав AI-модуля;
- [AI_TEMPLATES.md](../AI_TEMPLATES.md) — AI-шаблоны;
- [AI_TEST_COMMANDS.md](../AI_TEST_COMMANDS.md) и [AI_QUICK_TEST.md](../AI_QUICK_TEST.md) — специализированные проверки;
- [PERSONALIZED_RECOMMENDATIONS.md](PERSONALIZED_RECOMMENDATIONS.md) — что требуется до включения настоящей персонализации;
- [CELERY_TASKS.md](../CELERY_TASKS.md) — очереди и расписание Celery.

AI и VAPI HTTP API являются административными и требуют staff-пользователя. Наличие документа с примером endpoint не означает публичный доступ.

### Импорт и парсеры

- [SCRAPERS_GUIDE.md](../SCRAPERS_GUIDE.md) — общий workflow парсеров;
- [PARSER_MODES.md](PARSER_MODES.md) — режимы «товар / категория / весь сайт» и как их запускать;
- [MEDICINE_PARSER_CATEGORIES.md](MEDICINE_PARSER_CATEGORIES.md) — как парсер выбирает категорию медикамента;
- [PARSER_CATALOG_AUDIT_2026-09-14.md](PARSER_CATALOG_AUDIT_2026-09-14.md) — проверка парсеров 14.09 и перенос исправлений в main 17.10;
- [INSTAGRAM_PARSER_GUIDE.md](../INSTAGRAM_PARSER_GUIDE.md) и [quickstart](../backend/INSTAGRAM_PARSER_QUICKSTART.md);
- [UMMALAND_PARSER_GUIDE.md](../UMMALAND_PARSER_GUIDE.md) — доменный parser guide.

Любой реальный запуск парсера сначала выполняйте в dry-run/ограниченном режиме: внешние сайты и их правила меняются независимо от репозитория.

### Валюты и администрирование

- [CURRENCY_ADMIN_GUIDE.md](../CURRENCY_ADMIN_GUIDE.md) — ориентир по работе через admin; перед изменением данных сверять модели и поля с текущим кодом;
- [CATALOG_ADMIN_ACTIONS_GUIDE.md](../CATALOG_ADMIN_ACTIONS_GUIDE.md), [CATEGORY_ADMIN_GUIDE.md](../CATEGORY_ADMIN_GUIDE.md).

## Исторические и проектные материалы

Файлы в [archive/](archive/) (перенесены из корня репозитория 03.11.2026, TD-023) фиксируют анализ или состояние на момент конкретной работы. Они не заменяют текущий roadmap и могут ссылаться на старые версии/архитектуру:

- [ADMIN_BOOKS_ANALYSIS.md](archive/ADMIN_BOOKS_ANALYSIS.md), [ADMIN_IMPROVEMENTS_SUMMARY.md](archive/ADMIN_IMPROVEMENTS_SUMMARY.md);
- [CATALOG_REFACTORING_STATUS.md](archive/CATALOG_REFACTORING_STATUS.md), [REFACTORING_PLAN.md](archive/REFACTORING_PLAN.md);
- [CATEGORY_ARCHITECTURE_ANALYSIS.md](archive/CATEGORY_ARCHITECTURE_ANALYSIS.md);
- [CURRENCY_CONVERSION_PLAN.md](archive/CURRENCY_CONVERSION_PLAN.md), [CURRENCY_SYSTEM_READY.md](archive/CURRENCY_SYSTEM_READY.md);
- [CURRENCY_SYSTEM_GUIDE.md](archive/CURRENCY_SYSTEM_GUIDE.md), [CURRENCY_DEPLOYMENT_GUIDE.md](archive/CURRENCY_DEPLOYMENT_GUIDE.md) и [deployment checklist](archive/CURRENCY_DEPLOYMENT_CHECKLIST.md) — команды не исполнять без пересверки;
- [INSTAGRAM_PARSER_IMPLEMENTATION.md](archive/INSTAGRAM_PARSER_IMPLEMENTATION.md), [INSTAGRAM_PARSER_SUMMARY.md](archive/INSTAGRAM_PARSER_SUMMARY.md);
- [PARSER_R2_GUIDE.md](archive/PARSER_R2_GUIDE.md) — только отсылка к [SCRAPERS_GUIDE.md](../SCRAPERS_GUIDE.md).

Информация о Next.js 14, Django 4.2, 18 категориях, OpenSearch, Coinbase, ЮKassa/CloudPayments, Grafana или ELK в старых материалах не описывает текущий baseline автоматически. Подтверждённый baseline приведён в [README.md](../README.md).

## Правила обновления документации

- новая документация создаётся в `docs/`, если это не главный README или специальный tool-owned файл;
- команды должны указывать контекст: host, Poetry, npm или Docker Compose;
- опасные операции (`down -v`, очистка volumes, массовый backfill) сопровождаются описанием потери данных, backup и dry-run;
- изменение permission, env, route, queue или версии зависимости обновляет связанный документ в том же PR;
- выполненный тест описывается точной командой; Docker/production проверка не заявляется, если она не запускалась;
- исторические отчёты не переписываются как будто они были актуальными всегда — для них указывается дата и ссылка на текущий roadmap.
