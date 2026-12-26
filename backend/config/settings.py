"""Базовые настройки Django-проекта.

Проект следует требованиям: Docker-only, Poetry, Swagger, JWT, Celery, Redis, PostgreSQL, Prometheus, JSON-логирование.
"""
from __future__ import annotations

import os
from pathlib import Path

import environ
import sentry_sdk

from .security import (
    validate_production_settings,
    validate_database_url,
    validate_redis_separation,
    validate_telegram_webhook_settings,
)


BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env(
    DJANGO_DEBUG=(bool, False),
)
environ.Env.read_env(os.path.join(BASE_DIR, ".env"))

DEBUG: bool = env("DJANGO_DEBUG")
SECRET_KEY = env("DJANGO_SECRET_KEY", default="please-change-me")
ALLOWED_HOSTS: list[str] = env.list("DJANGO_ALLOWED_HOSTS", default=["*"])
CRYPTO_DUMMY_MODE = env.bool("CRYPTO_DUMMY_MODE", default=False)

validate_production_settings(
    debug=DEBUG,
    secret_key=SECRET_KEY,
    allowed_hosts=ALLOWED_HOSTS,
    crypto_dummy_mode=CRYPTO_DUMMY_MODE,
)
validate_database_url(
    debug=DEBUG,
    database_url=env(
        "DATABASE_URL",
        default="postgres://mudaroba:mudaroba@localhost:5432/mudaroba",
    ),
)


# Приложения
INSTALLED_APPS = [
    # Метрики Prometheus (должны быть первыми)
    "django_prometheus",

    # Django
    "config.apps.MudarobaAdminConfig",
    "nested_admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",

    # Сторонние
    "rest_framework",
    "rest_framework_simplejwt",
    "rest_framework_simplejwt.token_blacklist",
    "drf_spectacular",
    "corsheaders",
    # Второй фактор входа в Django Admin (docs/ADMIN_TWO_FACTOR.md)
    "django_otp",
    "django_otp.plugins.otp_totp",
    "django_otp.plugins.otp_static",

    # Проектные
    "api.apps.ApiConfig",
    "apps.users",
    "apps.catalog",
    "apps.marketing",
    "apps.orders",
    "apps.payments",
    "apps.vapi",
    "apps.scrapers",
    "apps.feedback",
    "apps.settings",
    "apps.pages",
    "apps.ai",
    "apps.recommendations",
    "apps.monitoring.apps.MonitoringConfig",
    "apps.drug_check",
]

# Кастомная модель пользователя
AUTH_USER_MODEL = 'users.User'

# Бэкенды аутентификации (поддержка входа по email, username и телефону)
AUTHENTICATION_BACKENDS = [
    'apps.users.backends.MultiFieldAuthBackend',  # Кастомный бэкенд (email, username, phone)
    'django.contrib.auth.backends.ModelBackend',  # Стандартный бэкенд Django (fallback)
]

MIDDLEWARE = [
    # Метрики Prometheus
    "django_prometheus.middleware.PrometheusBeforeMiddleware",

    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "config.admin.AdminOTPMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",

    # Кастомные middleware
    "apps.users.middleware.LanguageMiddleware",
    "apps.users.middleware.MobileDetectionMiddleware",

    # Метрики Prometheus
    "django_prometheus.middleware.PrometheusAfterMiddleware",
]

ROOT_URLCONF = "config.urls"

# Второй фактор Django Admin. Код спрашивается у сотрудника, у которого есть
# подтверждённое устройство; ADMIN_OTP_REQUIRED=1 требует код у всех.
ADMIN_OTP_REQUIRED = env.bool("ADMIN_OTP_REQUIRED", default=False)
OTP_TOTP_ISSUER = "Mudaroba"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    }
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"


# База данных
DATABASES = {
    "default": env.db(
        "DATABASE_URL",
        default="postgres://mudaroba:mudaroba@localhost:5432/mudaroba",
    )
}
# Переиспользуем соединения с Postgres вместо нового на каждый запрос
DATABASES["default"]["CONN_MAX_AGE"] = env.int("DB_CONN_MAX_AGE", default=60)
DATABASES["default"]["CONN_HEALTH_CHECKS"] = True
DATABASES["default"].setdefault("OPTIONS", {})["connect_timeout"] = env.int(
    "DB_CONNECT_TIMEOUT_SECONDS",
    default=5,
)


# Cache, Celery broker and result backend use separate logical databases. A
# cache eviction/clear must never delete queued tasks or their results.
REDIS_URL = env("REDIS_URL", default="redis://localhost:6379/0")
REDIS_CACHE_URL = env("REDIS_CACHE_URL", default=REDIS_URL)
CELERY_RESULT_BACKEND_URL = env("CELERY_RESULT_BACKEND_URL", default=REDIS_URL)
REDIS_CONNECT_TIMEOUT_SECONDS = env.float("REDIS_CONNECT_TIMEOUT_SECONDS", default=3.0)
REDIS_SOCKET_TIMEOUT_SECONDS = env.float("REDIS_SOCKET_TIMEOUT_SECONDS", default=3.0)
validate_redis_separation(
    debug=DEBUG,
    broker_url=REDIS_URL,
    cache_url=REDIS_CACHE_URL,
    result_url=CELERY_RESULT_BACKEND_URL,
)

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_CACHE_URL,
        "OPTIONS": {
            "socket_connect_timeout": REDIS_CONNECT_TIMEOUT_SECONDS,
            "socket_timeout": REDIS_SOCKET_TIMEOUT_SECONDS,
        },
    }
}

# Celery
CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = CELERY_RESULT_BACKEND_URL
CELERY_TASK_ALWAYS_EAGER = False
PRODUCTION_WATCHDOG_INTERVAL_SECONDS = env.int(
    "PRODUCTION_WATCHDOG_INTERVAL_SECONDS",
    default=300,
)
COINREMITTER_OUTBOX_DISPATCH_INTERVAL_SECONDS = env.int(
    "COINREMITTER_OUTBOX_DISPATCH_INTERVAL_SECONDS",
    default=60,
)
COINREMITTER_OUTBOX_DISPATCH_BATCH_SIZE = env.int(
    "COINREMITTER_OUTBOX_DISPATCH_BATCH_SIZE",
    default=100,
)
COINREMITTER_OUTBOX_REPUBLISH_SECONDS = env.int(
    "COINREMITTER_OUTBOX_REPUBLISH_SECONDS",
    default=300,
)
COINREMITTER_OUTBOX_STALE_SECONDS = env.int(
    "COINREMITTER_OUTBOX_STALE_SECONDS",
    default=180,
)
COINREMITTER_RECONCILIATION_INTERVAL_SECONDS = env.int(
    "COINREMITTER_RECONCILIATION_INTERVAL_SECONDS",
    default=300,
)
COINREMITTER_RECONCILIATION_BATCH_SIZE = env.int(
    "COINREMITTER_RECONCILIATION_BATCH_SIZE",
    default=10,
)
COINREMITTER_RECONCILIATION_MIN_AGE_MINUTES = env.int(
    "COINREMITTER_RECONCILIATION_MIN_AGE_MINUTES",
    default=10,
)
# Глобальный дефолт — 30 минут. Для скрейперов переопределяем ниже через CELERY_TASK_ANNOTATIONS.
CELERY_TASK_TIME_LIMIT = 60 * 30
ANONYMOUS_CART_TTL_DAYS = env.int("ANONYMOUS_CART_TTL_DAYS", default=30)
ANONYMOUS_CART_CLEANUP_BATCH_SIZE = env.int(
    "ANONYMOUS_CART_CLEANUP_BATCH_SIZE",
    default=500,
)
CELERY_TASK_SOFT_TIME_LIMIT = 60 * 25
# cleanup_orphaned_media: больше файлов к удалению — только отчёт админу, без удаления.
ORPHANED_MEDIA_MAX_DELETE = env.int("ORPHANED_MEDIA_MAX_DELETE", default=3000)
ORPHANED_MEDIA_MAX_DELETE_PERCENT = env.float("ORPHANED_MEDIA_MAX_DELETE_PERCENT", default=10.0)
# Чистка products/parsed/<парсер>/ после парсинга: больше файлов — только отчёт
# админу; моложе MIN_AGE_HOURS не трогать (их могла скачать параллельная задача).
PARSED_MEDIA_SWEEP_MAX_DELETE = env.int("PARSED_MEDIA_SWEEP_MAX_DELETE", default=20000)
PARSED_MEDIA_SWEEP_MIN_AGE_HOURS = env.int("PARSED_MEDIA_SWEEP_MIN_AGE_HOURS", default=6)
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
# Redis возвращает неподтверждённую задачу в очередь после visibility timeout.
# Значение должно быть больше hard limit скрейпера, иначе долгий чанк может
# запуститься повторно ещё до завершения первого worker.
CELERY_BROKER_TRANSPORT_OPTIONS = {"visibility_timeout": 60 * 60 * 3}
CELERY_RESULT_BACKEND_TRANSPORT_OPTIONS = {"visibility_timeout": 60 * 60 * 3}
CELERY_VISIBILITY_TIMEOUT = 60 * 60 * 3
# При потере Redis worker прекращает late-ack задачи: их выполнит новый worker,
# вместо параллельной обработки старой и повторно доставленной копии.
CELERY_WORKER_CANCEL_LONG_RUNNING_TASKS_ON_CONNECTION_LOSS = True
# Расширенные лимиты конкретно для scraper-задач (могут парсить сотни товаров с изображениями)
CELERY_TASK_ANNOTATIONS = {
    "apps.scrapers.tasks.run_scraper_task": {
        "time_limit": 60 * 60 * 2,       # hard limit: 2 часа
        "soft_time_limit": 60 * 60 * 1,  # soft limit: 1 час (можно перехватить SoftTimeLimitExceeded)
    },
    "apps.scrapers.tasks.run_instagram_scraper_task": {
        "time_limit": 60 * 60 * 2,
        "soft_time_limit": 60 * 60,
    },
    "apps.scrapers.tasks.run_stub_refresh_task": {
        "time_limit": 60 * 60 * 2,
        "soft_time_limit": 60 * 60,
    },
    "apps.monitoring.tasks.run_production_watchdog": {
        "time_limit": 60,
        "soft_time_limit": 45,
    },
    # pg_dump ≈ 250 МБ потоком в бакет — минуты; пробное восстановление дольше.
    "apps.monitoring.tasks.run_database_backup": {
        "time_limit": 60 * 60,
        "soft_time_limit": 55 * 60,
    },
    "apps.monitoring.tasks.check_database_backup": {
        "time_limit": 2 * 60 * 60,
        "soft_time_limit": 115 * 60,
    },
    # Две страницы и два файла по ~2 МБ; разбор книги — секунды.
    "drug_check.load_reference_files": {
        "time_limit": 10 * 60,
        "soft_time_limit": 9 * 60,
    },
    "apps.payments.tasks.create_coinremitter_invoice_request": {
        "time_limit": 90,
        "soft_time_limit": 75,
    },
    "apps.payments.tasks.reconcile_coinremitter_state": {
        "time_limit": 180,
        "soft_time_limit": 165,
    },
}
from celery.schedules import crontab

# Очереди изолированы: AI и тяжёлая векторизация не должны блокировать друг друга.
CELERY_TASK_ROUTES = {
    "apps.ai.tasks.*": {"queue": "ai"},
    # Точное имя важнее шаблона ниже: поиск по фото не стоит за батчами индексации.
    "apps.recommendations.tasks.encode_search_image": {"queue": "recsys_search"},
    "apps.recommendations.tasks.*": {"queue": "recsys"},
    "apps.payments.tasks.*": {"queue": "celery"},
    "apps.monitoring.tasks.*": {"queue": "celery"},
    "currency.*": {"queue": "celery"},
}
# Расписание Celery Beat. Подробности — см. CELERY_TASKS.md в корне проекта.
CELERY_BEAT_SCHEDULE = {
    "catalog-brand-product-counts": {
        "task": "catalog.refresh_brand_product_counts",
        "schedule": 60,
        "options": {"expires": 60},
    },
    "monitoring-production-watchdog": {
        "task": "apps.monitoring.tasks.run_production_watchdog",
        "schedule": PRODUCTION_WATCHDOG_INTERVAL_SECONDS,
    },
    # Диск и Redis (docs/PROD_DISK_AND_REDIS.md) — каждые 10 минут; без
    # SERVER_RESOURCES_MONITOR_ENABLED задача ничего не делает.
    "monitoring-server-resources": {
        "task": "apps.monitoring.tasks.check_server_resources",
        "schedule": crontab(minute="*/10"),
    },
    "coinremitter-outbox-dispatch": {
        "task": "apps.payments.tasks.dispatch_pending_crypto_invoice_requests",
        "schedule": COINREMITTER_OUTBOX_DISPATCH_INTERVAL_SECONDS,
    },
    "coinremitter-reconciliation": {
        "task": "apps.payments.tasks.reconcile_coinremitter_state",
        "schedule": COINREMITTER_RECONCILIATION_INTERVAL_SECONDS,
    },
    # Валюта: обновление курсов каждые 4 часа (00:05, 04:05, …). Только crontab:
    # состояние beat (celerybeat-schedule) живёт в слое контейнера и теряется при
    # каждом деплое, интервал отсчитывался заново и давал разрывы по 9–12 ч.
    "currency-update-rates": {
        "task": "currency.update_rates",
        "schedule": crontab(hour="*/4", minute=5),
    },
    # Валюта: пересчёт цен товаров по курсам — каждый день в 05:00, после ночного
    # окна 02:15–04:50 и на курсах 04:05. Интервал в 24 ч не доживал до срабатывания.
    "currency-update-prices": {
        "task": "currency.update_product_prices",
        "schedule": crontab(hour=5, minute=0),
        "kwargs": {"batch_size": 200},
    },
    # VAPI: отключено — не используется. Включить при работе с VAPI API.
    # "vapi-sync-products": {"task": "apps.vapi.tasks.pull_products", "schedule": 60*60*6, "args": (1, 100)},
    # "vapi-sync-categories": {"task": "apps.vapi.tasks.sync_categories_and_brands", "schedule": 60*60*24},
    # "vapi-full-sync": {"task": "apps.vapi.tasks.full_catalog_sync", "schedule": 60*60*24*3, "args": (100,)},
    # run-all-scrapers: отключено, доработаем после парсеров
    # "run-all-scrapers": {"task": "apps.scrapers.tasks.run_all_active_scrapers", "schedule": 60 * 60 * 12},
    # Сессии парсинга и логи товаров (scrapedproductlog) старше 30 дней — каждую
    # ночь, пачками. Только crontab: состояние beat (celerybeat-schedule) живёт в
    # слое контейнера и теряется при каждом деплое, интервал в неделю не успевал
    # сработать ни разу.
    "cleanup-scraper-sessions": {
        "task": "apps.scrapers.tasks.cleanup_old_sessions",
        "schedule": crontab(hour=4, minute=20),
        "args": (30,),  # хранить 30 дней
    },
    # Бэкап БД во внешний бакет (docs/DB_BACKUP.md). CELERY_TIMEZONE не задан,
    # поэтому Celery берёт TIME_ZONE = Europe/Moscow и crontab считается по МСК:
    # 01:15 МСК — ночной минимум трафика, до recsys-sync-stale-nightly (02:15).
    # Без DB_BACKUP_ENABLED задачи ничего не делают.
    "monitoring-database-backup": {
        "task": "apps.monitoring.tasks.run_database_backup",
        "schedule": crontab(hour=1, minute=15),
    },
    "monitoring-database-backup-check": {
        "task": "apps.monitoring.tasks.check_database_backup",
        "schedule": crontab(hour=1, minute=45, day_of_week=0),
    },
    # Копия медиа маркетинга, страниц и услуг — после бэкапа БД (crontab по
    # Europe/Moscow, как и он) и до cleanup-orphaned-media (воскресенье 03:30).
    "monitoring-media-backup": {
        "task": "apps.monitoring.tasks.run_media_backup",
        "schedule": crontab(hour=2, minute=0),
    },
    "monitoring-media-backup-check": {
        "task": "apps.monitoring.tasks.check_media_backup",
        "schedule": crontab(hour=2, minute=30, day_of_week=0),
    },
    # Отчёты CSP старше 30 дней (TD-033) — каждую ночь.
    "monitoring-prune-csp-violations": {
        "task": "apps.monitoring.tasks.prune_csp_violations",
        "schedule": crontab(hour=4, minute=5),
    },
    # Просроченные сессии Django (manage.py clearsessions) — каждую ночь.
    "users-clear-expired-sessions": {
        "task": "users.clear_expired_sessions",
        "schedule": crontab(hour=4, minute=0),
    },
    # «Новинка» живёт NEW_BADGE_DAYS дней с момента добавления товара.
    "catalog-expire-new-badges": {
        "task": "catalog.expire_new_badges",
        "schedule": crontab(hour=3, minute=40),
    },
    # Ранг медикаментов и БАДов для порядка «Популярные» (цена, наличие, спрос, карточка).
    "catalog-recompute-sort-ranks": {
        "task": "catalog.recompute_sort_ranks",
        "schedule": crontab(hour=4, minute=50),
    },
    # Копии маленьких фото для фидов, чтобы сборка в 00:35 их взяла (docs/VK_YML_FEED.md).
    "catalog-prepare-feed-pictures": {
        "task": "catalog.prepare_feed_pictures",
        "schedule": crontab(hour=23, minute=50),
    },
    # YML-фиды для ВК Маркета/Яндекса (docs/VK_YML_FEED.md): готовые файлы каждые 6 часов,
    # 00:35 / 06:35 (после пересчёта цен в 05:00) / 12:35 / 18:35 МСК.
    "catalog-generate-yml-feeds": {
        "task": "catalog.generate_yml_feeds",
        "schedule": crontab(hour="*/6", minute=35),
    },
    # Сверка каталога ВК с фидом после утреннего пересчёта цен; без VK_SYNC_ENABLED задача ничего не делает.
    "catalog-sync-vk-catalog": {
        "task": "catalog.sync_vk_catalog",
        "schedule": crontab(hour=7, minute=15),
        "kwargs": {"apply": True, "scheduled": True},
    },
    # Напоминания о неотправленном Списке заявки; включаются в админке, без этого задача ничего не делает.
    "orders-remind-abandoned-carts": {
        "task": "orders.remind_abandoned_carts",
        "schedule": crontab(minute=20),
    },
    # Посты Telegram-канала по времени из настроек админки; выключено — задача ничего не делает.
    "marketing-publish-telegram-channel": {
        "task": "marketing.publish_telegram_channel",
        "schedule": crontab(minute="*/10"),
    },
    # Ограничиваем storage amplification от брошенных гостевых корзин.
    "orders-cleanup-stale-anonymous-carts": {
        "task": "orders.cleanup_stale_anonymous_carts",
        "schedule": crontab(hour=4, minute=10),
        "kwargs": {
            "days": ANONYMOUS_CART_TTL_DAYS,
            "batch_size": ANONYMOUS_CART_CLEANUP_BATCH_SIZE,
        },
    },
    # Ночная сверка наличия у продавцов (docs/NIGHTLY_STOCK_CHECK.md): пачки по ≤ 8 минут
    # раз в 10 минут, работают только в окне NIGHTLY_STOCK_CHECK_START–END (01:00–06:30 МСК);
    # 05:xx пропускается — в 05:00 пересчёт цен. Итог владельцу в Telegram в 06:45.
    # Без NIGHTLY_STOCK_CHECK_ENABLED ничего не делают.
    "catalog-nightly-stock-check": {
        "task": "catalog.nightly_stock_check",
        "schedule": crontab(hour="1-4,6", minute="*/10"),
    },
    "catalog-nightly-stock-check-report": {
        "task": "catalog.nightly_stock_check_report",
        "schedule": crontab(hour=6, minute=45),
    },
    # IndexNow (docs/INDEXNOW.md): новые, изменённые и снятые страницы товаров — Bing и
    # Яндексу, раз в час. Без INDEXNOW_ENABLED ничего не делает.
    "catalog-indexnow-submit": {
        "task": "catalog.indexnow_submit",
        "schedule": crontab(minute=45),
    },
    # Одинаковые товары FLO ↔ SuperStep (docs/CROSS_SOURCE_DUPLICATES.md): полный пересчёт
    # после ночной сверки. Без CROSS_SOURCE_DUPLICATES_ENABLED ничего не делает.
    "catalog-resolve-cross-source-duplicates": {
        "task": "catalog.resolve_cross_source_duplicates",
        "schedule": crontab(hour=7, minute=5),
    },
    # Файлы и МБ неактуальных товаров для страницы удаления (docs/STALE_PRODUCTS.md).
    "catalog-stale-products-media-stats": {
        "task": "catalog.stale_products_media_stats",
        "schedule": crontab(hour=6, minute=55),
    },
    # Поиск кандидатов в дубликаты товаров — раз в неделю, с уведомлением админа
    "scrapers-weekly-duplicate-candidates": {
        "task": "apps.scrapers.tasks.find_and_merge_duplicates",
        "schedule": crontab(hour=4, minute=30, day_of_week=1),  # понедельник в 4:30
    },
    # TD-044: списки SKRS (TİTCK, выходит по вторникам) и прайс склада для проверки лекарств —
    # среда 10:20, вне тихих часов. Только новые файлы, без прокси; каталог не меняется.
    "drug-check-load-reference-files": {
        "task": "drug_check.load_reference_files",
        "schedule": crontab(hour=10, minute=20, day_of_week=3),
    },
    # Очистка неиспользуемых медиа из R2 раз в неделю: воскресенье 03:30, тихий
    # час, после recsys-sync-stale-nightly (02:15, ≤ 200 товаров, несколько минут).
    "cleanup-orphaned-media": {
        "task": "catalog.cleanup_orphaned_media",
        "schedule": crontab(hour=3, minute=30, day_of_week=0),
    },
    # AI: задачи, тратящие токены OpenAI, отключены — только ручной запуск через админку /admin/ai/manual-tasks/
    # Крипто: пометить истёкшие инвойсы (каждые 10 мин)
    "payments-expire-crypto-invoices": {
        "task": "apps.payments.tasks.expire_pending_crypto_payments",
        "schedule": 60 * 10,
    },
    # AI: очистка старых логов (раз в неделю, не тратит токены) — воскресенье 04:40.
    "ai-cleanup-old-logs": {
        "task": "apps.ai.tasks.cleanup_old_ai_logs",
        "schedule": crontab(hour=4, minute=40, day_of_week=0),
        "kwargs": {"days": 30},
    },
    # RecSys: каждую ночь индексируем только новые/изменённые товары малыми пакетами.
    # Полная переиндексация остаётся только ручной операцией.
    "recsys-sync-stale-nightly": {
        "task": "apps.recommendations.tasks.sync_stale_products_to_qdrant",
        "schedule": crontab(hour=2, minute=15),
        "kwargs": {"batch_size": 25, "max_products": 200},
    },
    # Очистка временных файлов поиска по фото (каждый час)
    "cleanup-temp-images": {
        "task": "apps.recommendations.tasks.cleanup_temp_images",
        "schedule": 60 * 60,  # 1 hour
    },
}


# i18n и локализация
LANGUAGE_CODE = "en"
LANGUAGES = [
    ("en", "English"),
    ("ru", "Russian"),
]
TIME_ZONE = "Europe/Moscow"
USE_I18N = True
USE_TZ = True

# Django 6 changes the default URL form-field scheme to HTTPS. Opt in now so
# validation is stable across the supported Django 5.2 -> 6.0 upgrade path.
LOCALE_PATHS = [BASE_DIR / 'locale']


# Статика/медиа
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# Cloudflare R2 (опционально: если не заданы — используется локальное хранилище)
R2_ACCOUNT_ID = env("R2_ACCOUNT_ID", default="")
R2_ACCESS_KEY_ID = env("R2_ACCESS_KEY_ID", default="")
R2_SECRET_ACCESS_KEY = env("R2_SECRET_ACCESS_KEY", default="")
R2_BUCKET_NAME = env("R2_BUCKET_NAME", default="")
R2_PUBLIC_URL = env(
    "R2_PUBLIC_URL",
    default=f"https://{R2_BUCKET_NAME}.r2.dev" if R2_BUCKET_NAME else "",
)
R2_USE_SSL = env.bool("R2_USE_SSL", default=True)

# Storage configuration
USE_R2 = env.bool("USE_R2", default=bool(R2_ACCOUNT_ID and R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY and R2_BUCKET_NAME))
R2_PREFIX = env("R2_PREFIX", default="dev/" if DEBUG else "").strip("/")

if USE_R2:
    # Пул соединений urllib3/botocore к R2: при множестве параллельных proxy_media не заполнять пул (предупреждение «pool is full»).
    from botocore.config import Config as BotoCoreConfig

    R2_BOTO_MAX_POOL_CONNECTIONS = env.int("R2_BOTO_MAX_POOL_CONNECTIONS", default=64)
    _r2_s3_client_config = BotoCoreConfig().merge(
        BotoCoreConfig(
            max_pool_connections=R2_BOTO_MAX_POOL_CONNECTIONS,
            connect_timeout=10,
            read_timeout=300,
        )
    )

    STORAGES = {
        "default": {
            "BACKEND": "storages.backends.s3boto3.S3Boto3Storage",
            "OPTIONS": {
                "access_key": R2_ACCESS_KEY_ID,
                "secret_key": R2_SECRET_ACCESS_KEY,
                "bucket_name": R2_BUCKET_NAME,
                "endpoint_url": f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
                "region_name": "auto",
                "file_overwrite": False,
                "custom_domain": (
                    R2_PUBLIC_URL.replace("https://", "").replace("http://", "") if R2_PUBLIC_URL else None
                ),
                "querystring_auth": False,
                "location": R2_PREFIX,
                "client_config": _r2_s3_client_config,
            },
        },
        "staticfiles": {
            "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
        },
    }
else:
    STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {
                "location": MEDIA_ROOT,
                "base_url": MEDIA_URL,
            },
        },
        "staticfiles": {
            "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
        },
    }


# DRF + JWT
# JWTSafeAuthentication: при невалидном/просроченном токене возвращает None (анонимный доступ),
# чтобы AllowAny-эндпоинты работали через ngrok при старом токене в cookies
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "api.authentication.JWTSafeAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": (
        "rest_framework.permissions.IsAuthenticated",
    ),
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Mudaroba API",
    "DESCRIPTION": "MVP API для интернет-магазина турецких товаров",
    "VERSION": "0.1.0",
    "SERVE_INCLUDE_SCHEMA": False,
    # Описание API — только сотрудникам, вошедшим в админку.
    "SERVE_PERMISSIONS": ["rest_framework.permissions.IsAdminUser"],
    "PREPROCESSING_HOOKS": ["api.schema.canonicalize_compatibility_routes"],
    "ENUM_NAME_OVERRIDES": {
        "AIProcessingStatusEnum": "apps.ai.models.AIProcessingStatus",
        "CatalogCurrencyEnum": "apps.catalog.models.CURRENCY_CHOICES",
        "CatalogLocaleEnum": "apps.catalog.models.CategoryTranslation.LOCALE_CHOICES",
        "ExtendedCatalogLocaleEnum": (
            "apps.catalog.models.SportsProductTranslation.LOCALE_CHOICES"
        ),
    },
}


# Настройки SSL/Proxy
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True

# CORS и CSRF для продакшена (задать в .env)
CSRF_TRUSTED_ORIGINS = env.list(
    "CSRF_TRUSTED_ORIGINS",
    default=["https://mudaroba.com", "https://www.mudaroba.com", "https://localhost", "http://localhost"] if DEBUG else ["https://mudaroba.com", "https://www.mudaroba.com"],
)
CORS_ALLOW_ALL_ORIGINS = True if DEBUG else False
CORS_ALLOWED_ORIGINS = env.list("CORS_ALLOWED_ORIGINS", default=[])
# Refresh-токен — HttpOnly cookie (TD-018); в проде API на том же домене, это для dev :3001→:8000.
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_HEADERS = [
    'accept',
    'accept-encoding',
    'authorization',
    'content-type',
    'dnt',
    'origin',
    'user-agent',
    'x-csrftoken',
    'x-requested-with',
    'x-cart-session',  # Разрешаем заголовок для корзины
    'x-currency',  # Разрешаем заголовок для валюты
    'accept-language',  # Разрешаем заголовок для локализации
    'x-language',  # Разрешаем заголовок для локализации
]


# Безопасность (базовые параметры для dev/QA)
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_BROWSER_XSS_PROTECTION = True
SECURE_SSL_REDIRECT = env.bool("SECURE_SSL_REDIRECT", default=False)
SECURE_HSTS_SECONDS = env.int("SECURE_HSTS_SECONDS", default=0)
SECURE_HSTS_INCLUDE_SUBDOMAINS = env.bool(
    "SECURE_HSTS_INCLUDE_SUBDOMAINS",
    default=False,
)
SECURE_HSTS_PRELOAD = env.bool("SECURE_HSTS_PRELOAD", default=False)
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
X_FRAME_OPTIONS = "DENY"
# Opt into Django 6's safer URLField default while this Django 5 transition
# setting still exists. Remove the setting itself during the Django 6 upgrade.
FORMS_URLFIELD_ASSUME_HTTPS = True

# Отключаем автоматическое добавление завершающего слэша, чтобы не ломать POST-запросы
APPEND_SLASH = False

# Email/Company defaults
EMAIL_HOST = env("EMAIL_HOST", default="")
EMAIL_PORT = env.int("EMAIL_PORT", default=587)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = env.bool("EMAIL_USE_TLS", default=True)
EMAIL_USE_SSL = env.bool("EMAIL_USE_SSL", default=False)
EMAIL_TIMEOUT = env.int("EMAIL_TIMEOUT", default=30)
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="no-reply@mudaroba.local")
SERVER_EMAIL = env("SERVER_EMAIL", default=DEFAULT_FROM_EMAIL)
EMAIL_ADMIN = env("EMAIL_ADMIN", default=DEFAULT_FROM_EMAIL)
# Отправка писем через API (SendGrid или SMTP2GO)
EMAIL_API_PROVIDER = env("EMAIL_API_PROVIDER", default="")
EMAIL_API_FROM = env("EMAIL_API_FROM", default="")
EMAIL_API_TIMEOUT = env.int("EMAIL_API_TIMEOUT", default=15)
SENDGRID_API_KEY = env("SENDGRID_API_KEY", default="")
SMTP2GO_API_KEY = env("SMTP2GO_API_KEY", default="")
SMTP2GO_API_URL = env("SMTP2GO_API_URL", default="https://api.smtp2go.com/v3")
RESEND_API_KEY = env("RESEND_API_KEY", default="")
RESEND_API_URL = env("RESEND_API_URL", default="https://api.resend.com")
RESEND_USER_AGENT = env("RESEND_USER_AGENT", default="mudaroba/1.0")
COMPANY_NAME = env("COMPANY_NAME", default="Mudaroba")
COMPANY_SUPPORT_EMAIL = env("COMPANY_SUPPORT_EMAIL", default=DEFAULT_FROM_EMAIL)
COMPANY_SUPPORT_PHONE = env("COMPANY_SUPPORT_PHONE", default="+90 (000) 000-00-00")
COMPANY_ADDRESS = env("COMPANY_ADDRESS", default="Istanbul, Turkey")
COMPANY_SITE_URL = env("COMPANY_SITE_URL", default="https://mudaroba.com")
BOOKS_SEO_SITE_NAME = env("BOOKS_SEO_SITE_NAME", default=COMPANY_NAME)


# Прокси для парсеров: турецкий residential Decodo (с 02.12.2026 вместо Bright Data),
# формат http://user-ЛОГИН-country-tr:ПАРОЛЬ@gate.decodo.com:7000.
# Пусто = прямое соединение. Провайдер меняется только этой переменной.
SCRAPER_PROXY_URL = env("SCRAPER_PROXY_URL", default="")
# PEM bundle of the proxy CA when the provider performs TLS inspection.
# Certificate verification is never disabled automatically. Decodo не инспектирует
# TLS — для него переменная пустая.
SCRAPER_PROXY_CA_BUNDLE = env("SCRAPER_PROXY_CA_BUNDLE", default="")

# УСТАРЕЛО (02.12.2026): аккаунт Bright Data закрыт, держать FLO_WEB_UNLOCKER_ENABLED=false —
# тогда FLO ходит через SCRAPER_PROXY_URL, как остальные источники с use_proxy.
# FLO can opt into Bright Data's CAPTCHA-solving REST transport, but only when
# an interactive caller explicitly requests it (product-card open or cart revalidate).
# Background scraping never opts in merely because this environment flag is true.
FLO_WEB_UNLOCKER_ENABLED = env.bool("FLO_WEB_UNLOCKER_ENABLED", default=False)
BRIGHTDATA_WEB_UNLOCKER_API_KEY = env(
    "BRIGHTDATA_WEB_UNLOCKER_API_KEY", default=""
)
BRIGHTDATA_WEB_UNLOCKER_ZONE = env("BRIGHTDATA_WEB_UNLOCKER_ZONE", default="")
FLO_WEB_UNLOCKER_COUNTRY = env("FLO_WEB_UNLOCKER_COUNTRY", default="tr")
FLO_WEB_UNLOCKER_RENDER = env.bool("FLO_WEB_UNLOCKER_RENDER", default=True)
FLO_WEB_UNLOCKER_EXPECT_TEXT = env(
    "FLO_WEB_UNLOCKER_EXPECT_TEXT", default=""
)
FLO_WEB_UNLOCKER_TIMEOUT_SECONDS = env.float(
    "FLO_WEB_UNLOCKER_TIMEOUT_SECONDS", default=60.0
)
FLO_WEB_UNLOCKER_MAX_RESPONSE_BYTES = env.int(
    "FLO_WEB_UNLOCKER_MAX_RESPONSE_BYTES", default=10 * 1024 * 1024
)

# Phase 2 source-offer recording. Disabled by default for a migration-first rollout:
# enabling the writer must be a separate deploy/config action after migration 0202.
SOURCE_OFFER_RECORDING_ENABLED = env.bool("SOURCE_OFFER_RECORDING_ENABLED", default=False)
SOURCE_OFFER_DEFAULT_PRIORITY = env.int("SOURCE_OFFER_DEFAULT_PRIORITY", default=100)
SOURCE_OFFER_SOURCE_PRIORITIES = env.json("SOURCE_OFFER_SOURCE_PRIORITIES", default={})

# Live supplier checks remain off until source-by-source rollout. Full scraper recording
# above is independent and can be enabled earlier.
SOURCE_OFFER_VERIFICATION_ENABLED = env.bool(
    "SOURCE_OFFER_VERIFICATION_ENABLED", default=False
)
SOURCE_OFFER_VERIFICATION_SOURCES = env.list(
    "SOURCE_OFFER_VERIFICATION_SOURCES", default=[]
)
# Sources in this list are catalogue/manual sources, not reliable live suppliers.
# They must never change cart/card price or availability, even if accidentally
# added to a live verification allowlist.
SOURCE_OFFER_MANUAL_ONLY_SOURCES = env.list(
    "SOURCE_OFFER_MANUAL_ONLY_SOURCES", default=["instagram"]
)
SOURCE_OFFER_REQUEST_TIMEOUT_SECONDS = env.float(
    "SOURCE_OFFER_REQUEST_TIMEOUT_SECONDS", default=5.0
)
SOURCE_OFFER_MAX_RETRIES = env.int("SOURCE_OFFER_MAX_RETRIES", default=1)
SOURCE_OFFER_RETRY_BACKOFF_SECONDS = env.float(
    "SOURCE_OFFER_RETRY_BACKOFF_SECONDS", default=0.1
)
SOURCE_OFFER_SUCCESS_CACHE_TTL = env.int("SOURCE_OFFER_SUCCESS_CACHE_TTL", default=120)
SOURCE_OFFER_ERROR_CACHE_TTL = env.int("SOURCE_OFFER_ERROR_CACHE_TTL", default=15)
SOURCE_OFFER_SINGLEFLIGHT_WAIT_SECONDS = env.float(
    "SOURCE_OFFER_SINGLEFLIGHT_WAIT_SECONDS", default=0.5
)
SOURCE_OFFER_CIRCUIT_FAILURE_THRESHOLD = env.int(
    "SOURCE_OFFER_CIRCUIT_FAILURE_THRESHOLD", default=5
)
SOURCE_OFFER_CIRCUIT_RECOVERY_SECONDS = env.int(
    "SOURCE_OFFER_CIRCUIT_RECOVERY_SECONDS", default=60
)
SOURCE_OFFER_DEFAULT_CONCURRENCY = env.int("SOURCE_OFFER_DEFAULT_CONCURRENCY", default=4)
SOURCE_OFFER_SOURCE_CONCURRENCY = env.json("SOURCE_OFFER_SOURCE_CONCURRENCY", default={})
SOURCE_OFFER_DEFAULT_RATE_PER_MINUTE = env.int(
    "SOURCE_OFFER_DEFAULT_RATE_PER_MINUTE", default=60
)
SOURCE_OFFER_SOURCE_RATE_PER_MINUTE = env.json(
    "SOURCE_OFFER_SOURCE_RATE_PER_MINUTE", default={}
)
# Demand-driven full-card refresh is isolated from checkout verification. It may
# update only importer-owned price/inventory fields of a persisted source offer.
PRODUCT_CARD_SOURCE_REFRESH_ENABLED = env.bool(
    "PRODUCT_CARD_SOURCE_REFRESH_ENABLED", default=False
)
PRODUCT_CARD_SOURCE_REFRESH_SOURCES = env.list(
    "PRODUCT_CARD_SOURCE_REFRESH_SOURCES", default=[]
)
PRODUCT_CARD_SOURCE_REFRESH_TIMEOUT_SECONDS = env.float(
    "PRODUCT_CARD_SOURCE_REFRESH_TIMEOUT_SECONDS", default=12.0
)
PRODUCT_CARD_SOURCE_REFRESH_MAX_RETRIES = env.int(
    "PRODUCT_CARD_SOURCE_REFRESH_MAX_RETRIES", default=1
)
PRODUCT_CARD_SOURCE_REFRESH_STATE_TTL_SECONDS = env.int(
    "PRODUCT_CARD_SOURCE_REFRESH_STATE_TTL_SECONDS", default=300
)
PRODUCT_CARD_SOURCE_REFRESH_ERROR_TTL_SECONDS = env.int(
    "PRODUCT_CARD_SOURCE_REFRESH_ERROR_TTL_SECONDS", default=30
)
PRODUCT_CARD_SOURCE_REFRESH_LOCK_SECONDS = env.int(
    "PRODUCT_CARD_SOURCE_REFRESH_LOCK_SECONDS", default=150
)
# Платный транспорт (FLO и Aloparça через платный прокси, оплата за объём): предложение, успешно проверенное за последние N секунд, повторно не
# запрашивается ни при открытии карточки, ни при открытии корзины. Источник без
# записи проверяется при каждом открытии.
PRODUCT_CARD_SOURCE_REFRESH_FRESHNESS_SECONDS = env.json(
    "PRODUCT_CARD_SOURCE_REFRESH_FRESHNESS_SECONDS", default={"flo": 86400, "aloparca": 86400}
)
# Платный прокси (оплата за объём): карточка, успешно проверенная за это окно, при
# открытии повторно не запрашивается. Только карточка: Список заявки эти источники
# по-прежнему проверяет заново (docs/PAID_WEB_ACCESS_SERVICES.md).
PRODUCT_CARD_SOURCE_REFRESH_CARD_FRESHNESS_SECONDS = env.json(
    "PRODUCT_CARD_SOURCE_REFRESH_CARD_FRESHNESS_SECONDS",
    default={
        "zara": 86400, "bershka": 86400, "pullandbear": 86400, "massimodutti": 86400, "akakce": 86400,
    },
)
# Сообщение владельцу в Telegram, когда платный прокси отклоняет запросы (не чаще раза в сутки).
PAID_ACCESS_ALERT_ENABLED = env.bool("PAID_ACCESS_ALERT_ENABLED", default=True)
PRODUCT_CARD_SOURCE_REFRESH_MIN_PRICE_RATIO = env.float(
    "PRODUCT_CARD_SOURCE_REFRESH_MIN_PRICE_RATIO", default=0.05
)
PRODUCT_CARD_SOURCE_REFRESH_MAX_PRICE_RATIO = env.float(
    "PRODUCT_CARD_SOURCE_REFRESH_MAX_PRICE_RATIO", default=20.0
)
# Repeat full scrapes may still enrich Instagram content/media, but existing
# storefront prices remain manager-owned until a reliable price API is available.
SCRAPER_PRICE_REFRESH_DISABLED_SOURCES = env.list(
    "SCRAPER_PRICE_REFRESH_DISABLED_SOURCES", default=["instagram"]
)
# true — режим «Только изменения» не снимает пропавшие товары сам, а помечает их
# кандидатами (external_data["gone_candidate"]); снимает `review_gone_candidates --apply`.
SCRAPER_GONE_REQUIRES_REVIEW = env.bool("SCRAPER_GONE_REQUIRES_REVIEW", default=False)
# Ночная сверка наличия у продавцов (docs/NIGHTLY_STOCK_CHECK.md). Платные источники
# (платный прокси) из NIGHTLY_STOCK_CHECK_PAID_SOURCES не сверяются, даже если указаны.
NIGHTLY_STOCK_CHECK_ENABLED = env.bool("NIGHTLY_STOCK_CHECK_ENABLED", default=False)
NIGHTLY_STOCK_CHECK_SOURCES = env.list(
    "NIGHTLY_STOCK_CHECK_SOURCES", default=["lcw", "ikea", "ummaland"]
)
NIGHTLY_STOCK_CHECK_PAID_SOURCES = env.list(
    "NIGHTLY_STOCK_CHECK_PAID_SOURCES",
    default=[
        "flo", "zara", "bershka", "pullandbear", "massimodutti", "akakce", "instagram", "ilacfiyati", "aloparca",
    ],
)
# Тихие часы по TIME_ZONE (МСК = Турция); Beat запускает пачки 01:00–04:50 и 06:00–06:50.
NIGHTLY_STOCK_CHECK_START = env("NIGHTLY_STOCK_CHECK_START", default="01:00")
NIGHTLY_STOCK_CHECK_END = env("NIGHTLY_STOCK_CHECK_END", default="06:30")
# Карточек в минуту на сайт; {"default": 6, "lcw": 6}. Карточка LCW — несколько запросов (цвета).
NIGHTLY_STOCK_CHECK_RATE_PER_MINUTE = env.json(
    "NIGHTLY_STOCK_CHECK_RATE_PER_MINUTE", default={"default": 6}
)
NIGHTLY_STOCK_CHECK_BATCH_SECONDS = env.int("NIGHTLY_STOCK_CHECK_BATCH_SECONDS", default=480)
NIGHTLY_STOCK_CHECK_MAX_CONSECUTIVE_ERRORS = env.int(
    "NIGHTLY_STOCK_CHECK_MAX_CONSECUTIVE_ERRORS", default=10
)
# Пропало или закончилось больше этой доли проверенных «в наличии» (не раньше MIN_SAMPLE
# проверок) — пауза источника и тревога: похоже на сбой парсера.
NIGHTLY_STOCK_CHECK_MAX_LOSS_SHARE = env.float("NIGHTLY_STOCK_CHECK_MAX_LOSS_SHARE", default=0.75)
NIGHTLY_STOCK_CHECK_MIN_SAMPLE = env.int("NIGHTLY_STOCK_CHECK_MIN_SAMPLE", default=30)
# IndexNow (docs/INDEXNOW.md). Ключ публичный: тот же лежит в frontend/public/<ключ>.txt,
# при смене ключа менять оба. Предел — URL в сутки (RU и EN-страница товара — два URL).
INDEXNOW_ENABLED = env.bool("INDEXNOW_ENABLED", default=False)
INDEXNOW_KEY = env("INDEXNOW_KEY", default="4fccd8201e121b6208b4c72fea513b6a")
INDEXNOW_DAILY_URL_LIMIT = env.int("INDEXNOW_DAILY_URL_LIMIT", default=10000)
# Одинаковые товары FLO ↔ SuperStep (docs/CROSS_SOURCE_DUPLICATES.md): на сайте одно,
# более дорогое предложение. true — пересчёт после импорта, проверки карточки и ночью;
# команда resolve_cross_source_duplicates работает и без него (по умолчанию только отчёт).
CROSS_SOURCE_DUPLICATES_ENABLED = env.bool("CROSS_SOURCE_DUPLICATES_ENABLED", default=False)
# Удаление неактуальных товаров из админки (docs/STALE_PRODUCTS.md): скрыть можно, когда
# товара нет у продавца MIN_DAYS дней подряд; удалить — через DELETE_AFTER_HIDDEN_DAYS после
# скрытия. За одно действие — не больше MAX_PER_ACTION товаров и MAX_SOURCE_PERCENT % каталога
# источника; при меньше MIN_CATALOG_PRODUCTS товаров в базе действие запрещено.
STALE_PRODUCT_MIN_DAYS = env.int("STALE_PRODUCT_MIN_DAYS", default=7)
STALE_PRODUCT_DELETE_AFTER_HIDDEN_DAYS = env.int("STALE_PRODUCT_DELETE_AFTER_HIDDEN_DAYS", default=14)
STALE_PRODUCT_MAX_PER_ACTION = env.int("STALE_PRODUCT_MAX_PER_ACTION", default=200)
STALE_PRODUCT_MAX_SOURCE_PERCENT = env.int("STALE_PRODUCT_MAX_SOURCE_PERCENT", default=10)
STALE_PRODUCT_MIN_CATALOG_PRODUCTS = env.int("STALE_PRODUCT_MIN_CATALOG_PRODUCTS", default=1000)
# Не больше MAX_PER_DAY окончательных удалений за сутки (вместе с прошлыми действиями).
STALE_PRODUCT_MAX_PER_DAY = env.int("STALE_PRODUCT_MAX_PER_DAY", default=400)
# Задача удаления: soft/hard limit 100/110 минут; перепроверки — не дольше бюджета, затем файлы.
STALE_PRODUCT_DELETE_BUDGET_SECONDS = env.int("STALE_PRODUCT_DELETE_BUDGET_SECONDS", default=75 * 60)
# Fresh successful offer rows may override availability in public detail/YML
# output. Kept separate from cart enforcement and disabled for staged rollout.
SOURCE_OFFER_CATALOG_PROJECTION_ENABLED = env.bool(
    "SOURCE_OFFER_CATALOG_PROJECTION_ENABLED", default=False
)
# Cart enforcement is a separate rollout gate. Operators may exercise/observe the
# verification service before any existing cart behaviour changes.
# Онлайн-оплата (крипта/карта) на checkout. Пока false: каждый заказ — заявка
# менеджеру, способ оплаты согласуется с клиентом по выбранному каналу связи.
# Сколько дней товар считается «Новинкой» с момента добавления.
NEW_BADGE_DAYS = env.int("NEW_BADGE_DAYS", default=30)

ORDER_ONLINE_PAYMENTS_ENABLED = env.bool("ORDER_ONLINE_PAYMENTS_ENABLED", default=False)

SOURCE_OFFER_CART_ENFORCEMENT_ENABLED = env.bool(
    "SOURCE_OFFER_CART_ENFORCEMENT_ENABLED", default=False
)
SOURCE_OFFER_RESERVATION_CAPABLE_SOURCES = env.list(
    "SOURCE_OFFER_RESERVATION_CAPABLE_SOURCES", default=[]
)
# Product types listed here may never fall back to legacy catalog stock when live
# supplier verification is enabled. Supplements are reference-catalog products until
# a dedicated, explicitly allowed stock adapter is configured.
SOURCE_OFFER_CART_REQUIRED_PRODUCT_TYPES = env.list(
    "SOURCE_OFFER_CART_REQUIRED_PRODUCT_TYPES", default=["supplements"]
)
SUPPLEMENT_STOCK_ADAPTER_SOURCES = env.list(
    "SUPPLEMENT_STOCK_ADAPTER_SOURCES", default=[]
)
# Demand-driven seller discovery for supplements.  This remains separate from
# the reference-price flag: only a strict match may create a payable source offer.
SUPPLEMENT_STOCK_DISCOVERY_ENABLED = env.bool(
    "SUPPLEMENT_STOCK_DISCOVERY_ENABLED", default=False
)
SUPPLEMENT_STOCK_DISCOVERY_REQUEST_TIMEOUT_SECONDS = env.int(
    "SUPPLEMENT_STOCK_DISCOVERY_REQUEST_TIMEOUT_SECONDS", default=12
)
SUPPLEMENT_STOCK_DISCOVERY_ENQUEUE_LOCK_SECONDS = env.int(
    "SUPPLEMENT_STOCK_DISCOVERY_ENQUEUE_LOCK_SECONDS", default=60
)
SUPPLEMENT_STOCK_DISCOVERY_NO_MATCH_TTL_SECONDS = env.int(
    "SUPPLEMENT_STOCK_DISCOVERY_NO_MATCH_TTL_SECONDS", default=60 * 60 * 6
)
SUPPLEMENT_STOCK_DISCOVERY_ERROR_TTL_SECONDS = env.int(
    "SUPPLEMENT_STOCK_DISCOVERY_ERROR_TTL_SECONDS", default=300
)

# Roll out only after the taxonomy seed and isolated category tests are approved.
# False disables new assignments, not preservation of existing subcategories.
# Does not affect explicit task subcategories or other parsers.
MEDICINE_CATEGORY_AUTOMATION_ENABLED = env.bool(
    "MEDICINE_CATEGORY_AUTOMATION_ENABLED", default=False
)

# Точечная справочная проверка цены медикамента по пользовательскому intent.
# Она не участвует в корзине и никогда не обновляет наличие/остаток лекарства.
MEDICINE_MARKET_CHECK_ENABLED = env.bool(
    "MEDICINE_MARKET_CHECK_ENABLED", default=False
)
MEDICINE_MARKET_CHECK_SOURCES = env.list(
    "MEDICINE_MARKET_CHECK_SOURCES", default=["ilacfiyati"]
)
MEDICINE_MARKET_CHECK_FRESH_SECONDS = env.int(
    "MEDICINE_MARKET_CHECK_FRESH_SECONDS", default=60 * 60 * 12
)
MEDICINE_MARKET_CHECK_ERROR_FRESH_SECONDS = env.int(
    "MEDICINE_MARKET_CHECK_ERROR_FRESH_SECONDS", default=300
)
MEDICINE_MARKET_CHECK_STALE_RUNNING_SECONDS = env.int(
    "MEDICINE_MARKET_CHECK_STALE_RUNNING_SECONDS", default=180
)
MEDICINE_MARKET_CHECK_ENQUEUE_LOCK_SECONDS = env.int(
    "MEDICINE_MARKET_CHECK_ENQUEUE_LOCK_SECONDS", default=30
)
MEDICINE_MARKET_CHECK_GLOBAL_RATE_PER_MINUTE = env.int(
    "MEDICINE_MARKET_CHECK_GLOBAL_RATE_PER_MINUTE", default=10
)
MEDICINE_MARKET_CHECK_SOURCE_CONCURRENCY = env.int(
    "MEDICINE_MARKET_CHECK_SOURCE_CONCURRENCY", default=2
)
MEDICINE_MARKET_CHECK_REQUEST_TIMEOUT_SECONDS = env.int(
    "MEDICINE_MARKET_CHECK_REQUEST_TIMEOUT_SECONDS", default=15
)
MEDICINE_MARKET_CHECK_MAX_ANALOGS = env.int(
    "MEDICINE_MARKET_CHECK_MAX_ANALOGS", default=50
)

# On-demand reference-price observation for supplements. This deliberately does not
# imply buyable stock: sales require a separate source in
# SUPPLEMENT_STOCK_ADAPTER_SOURCES and the regular source-offer checkout preflight.
SUPPLEMENT_MARKET_CHECK_ENABLED = env.bool(
    "SUPPLEMENT_MARKET_CHECK_ENABLED", default=False
)
SUPPLEMENT_MARKET_CHECK_SOURCES = env.list(
    "SUPPLEMENT_MARKET_CHECK_SOURCES", default=["ilacfiyati"]
)
SUPPLEMENT_MARKET_CHECK_FRESH_SECONDS = env.int(
    "SUPPLEMENT_MARKET_CHECK_FRESH_SECONDS", default=60 * 60 * 12
)
SUPPLEMENT_MARKET_CHECK_ERROR_FRESH_SECONDS = env.int(
    "SUPPLEMENT_MARKET_CHECK_ERROR_FRESH_SECONDS", default=300
)
SUPPLEMENT_MARKET_CHECK_STALE_RUNNING_SECONDS = env.int(
    "SUPPLEMENT_MARKET_CHECK_STALE_RUNNING_SECONDS", default=180
)
SUPPLEMENT_MARKET_CHECK_ENQUEUE_LOCK_SECONDS = env.int(
    "SUPPLEMENT_MARKET_CHECK_ENQUEUE_LOCK_SECONDS", default=30
)
SUPPLEMENT_MARKET_CHECK_GLOBAL_RATE_PER_MINUTE = env.int(
    "SUPPLEMENT_MARKET_CHECK_GLOBAL_RATE_PER_MINUTE", default=10
)
SUPPLEMENT_MARKET_CHECK_SOURCE_CONCURRENCY = env.int(
    "SUPPLEMENT_MARKET_CHECK_SOURCE_CONCURRENCY", default=2
)
SUPPLEMENT_MARKET_CHECK_REQUEST_TIMEOUT_SECONDS = env.int(
    "SUPPLEMENT_MARKET_CHECK_REQUEST_TIMEOUT_SECONDS", default=15
)


# Sentry (неактивен, если DSN пуст)
SENTRY_DSN = env("SENTRY_DSN", default="")
if SENTRY_DSN:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        enable_tracing=True,
        traces_sample_rate=min(
            max(env.float("SENTRY_TRACES_SAMPLE_RATE", default=0.05), 0.0),
            1.0,
        ),
        send_default_pii=False,
    )


# Логирование в JSON
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "json": {
            "()": "pythonjsonlogger.jsonlogger.JsonFormatter",
            "fmt": "%(asctime)s %(levelname)s %(name)s %(message)s",
        }
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "json"}
    },
    "root": {"handlers": ["console"], "level": "INFO"},
}

# Media Enrichment
SERPER_API_KEY = env("SERPER_API_KEY", default="")
MEDICINE_MEDIA_MIN_WIDTH = env.int("MEDICINE_MEDIA_MIN_WIDTH", default=400)
MEDICINE_MEDIA_MIN_HEIGHT = env.int("MEDICINE_MEDIA_MIN_HEIGHT", default=400)
MEDICINE_MEDIA_MAX_PER_PRODUCT = env.int("MEDICINE_MEDIA_MAX_PER_PRODUCT", default=3)


DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# JWT настройки
from datetime import timedelta

SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=60),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'UPDATE_LAST_LOGIN': True,

    'ALGORITHM': 'HS256',
    'SIGNING_KEY': SECRET_KEY,
    'VERIFYING_KEY': None,
    'AUDIENCE': None,
    'ISSUER': None,
    'JWK_URL': None,
    'LEEWAY': 0,

    'AUTH_HEADER_TYPES': ('Bearer',),
    'AUTH_HEADER_NAME': 'HTTP_AUTHORIZATION',
    'USER_ID_FIELD': 'id',
    'USER_ID_CLAIM': 'user_id',
    'USER_AUTHENTICATION_RULE': (
        'rest_framework_simplejwt.authentication.default_user_authentication_rule'
    ),

    'AUTH_TOKEN_CLASSES': ('rest_framework_simplejwt.tokens.AccessToken',),
    'TOKEN_TYPE_CLAIM': 'token_type',
    'TOKEN_USER_CLASS': 'rest_framework_simplejwt.models.TokenUser',

    'JTI_CLAIM': 'jti',

    'SLIDING_TOKEN_REFRESH_EXP_CLAIM': 'refresh_exp',
    'SLIDING_TOKEN_LIFETIME': timedelta(minutes=5),
    'SLIDING_TOKEN_REFRESH_LIFETIME': timedelta(days=1),
}

# WhiteNoise: раздача статики через STORAGES["staticfiles"]

# AI Configuration
AI_CONFIG = {
    'MODEL': env("AI_MODEL", default="gpt-4o-mini"),
    # Основная модель текста при заданном ANTHROPIC_API_KEY; MODEL (OpenAI) — запасная.
    'ANTHROPIC_MODEL': env("AI_ANTHROPIC_MODEL", default="claude-haiku-5-5"),
    # Судья описаний БАДов (apps/ai/services/supplement_judge.py): второй запрос к Claude, только модерация.
    'SUPPLEMENT_JUDGE': env.bool("AI_SUPPLEMENT_JUDGE", default=True),
    # Модель судьи; пусто — ANTHROPIC_MODEL (Haiku). Проба Opus 5.5 — 10.11.2026.
    'SUPPLEMENT_JUDGE_MODEL': env("AI_SUPPLEMENT_JUDGE_MODEL", default=""),
    # Вариант «б»: False — описание БАДа без вводного абзаца модели (строка из названия + блоки памяти).
    # Включает владелец; по умолчанию абзац модели остаётся.
    'SUPPLEMENT_MODEL_PARAGRAPH': env.bool("AI_SUPPLEMENT_MODEL_PARAGRAPH", default=True),
    'VISION_MODEL': env("AI_VISION_MODEL", default="gpt-4o-mini"),
    'EMBEDDING_MODEL': env("AI_EMBEDDING_MODEL", default="text-embedding-3-small"),
    # USD за 1M токенов; cached_input — цена кэшированной части промпта.
    # Переопределяется целиком через AI_PRICING_JSON при смене тарифов/модели.
    'PRICING': env.json(
        "AI_PRICING_JSON",
        default={
            "gpt-4o-mini": {"input": 0.15, "cached_input": 0.075, "output": 0.60},
            "gpt-4o": {"input": 2.50, "cached_input": 1.25, "output": 10.00},
            "claude-haiku-5-5": {"input": 0.10, "cached_input": 0.01, "output": 0.50},
            "claude-opus-5-5": {"input": 4.00, "cached_input": 0.20, "output": 20.00},
            "claude-sonnet-5-5": {"input": 2.00, "cached_input": 0.10, "output": 10.00},
            "text-embedding-3-small": {"input": 0.02, "output": 0},
        },
    ),
}

# R2 Configuration (Used for AI processing and media proxy)
R2_CONFIG = {
    'endpoint_url': f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
    'aws_access_key_id': R2_ACCESS_KEY_ID,
    'aws_secret_access_key': R2_SECRET_ACCESS_KEY,
    'region_name': 'auto',
    'bucket_name': R2_BUCKET_NAME,
    'prefix': R2_PREFIX,
    'public_url': (R2_PUBLIC_URL or '').rstrip('/'),
}

AI_R2_SETTINGS = {
    'original_images_path': 'products/original/',
    'processed_images_path': 'products/processed/',
    'thumbnails_path': 'products/thumbs/',
    'temp_processing_path': 'temp/ai_processing/',
    'cdn_url': R2_PUBLIC_URL,
}

OPENAI_API_KEY = env("OPENAI_API_KEY", default="")
# Claude — основной провайдер генерации текста (apps.ai.services.claude_client); пусто — только OpenAI.
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY", default="")
# false — сайт не обращается к OpenAI совсем: нет запасного пути для текста, RAG-эмбеддингов и анализа картинок.
AI_OPENAI_ENABLED = env.bool("AI_OPENAI_ENABLED", default=True)
# «Черновик ИИ» под заявкой в Telegram (apps/orders/ai_draft.py, docs/ORDER_PROCESSING.md): Claude
# готовит менеджеру черновик ответа клиенту по нашему каталогу. Клиенту бот не пишет. Только Claude.
ORDER_AI_DRAFT = {
    # Выключено, пока владелец не включит: без этого кнопки нет.
    'ENABLED': env.bool("ORDER_AI_DRAFT_ENABLED", default=False),
    # Sonnet 5.5 — выбор владельца 19.12.2026
    'MODEL': env("ORDER_AI_DRAFT_MODEL", default="claude-sonnet-5-5"),
    'EFFORT': env("ORDER_AI_DRAFT_EFFORT", default="medium"),
    # Лимиты расходов в долларах: на один черновик и на сутки (сумма всех черновиков за день).
    'MAX_USD_PER_DRAFT': env.float("ORDER_AI_DRAFT_MAX_USD_PER_DRAFT", default=0.5),
    'MAX_USD_PER_DAY': env.float("ORDER_AI_DRAFT_MAX_USD_PER_DAY", default=5.0),
    # Обращений к Claude за один черновик (каждое — шаг с вызовом функций каталога).
    'MAX_STEPS': env.int("ORDER_AI_DRAFT_MAX_STEPS", default=8),
    # Ссылка на наш Telegram-канал в конце черновика («чтобы не потеряться»); пусто — без строки
    'CHANNEL_URL': env("ORDER_AI_DRAFT_CHANNEL_URL", default="https://t.me/mudaroba_store"),
}
# Тексты для менеджера в чате заявок (готовое сообщение клиенту, «Черновик ИИ») раскрываются внутри
# сообщения заявки и сворачиваются сами через столько секунд (apps/orders/chat_text.py)
ORDER_CHAT_INLINE_TEXT_SECONDS = env.int("ORDER_CHAT_INLINE_TEXT_SECONDS", default=600)
# Кнопка «Отправить на почту» под раскрытым текстом: письмо клиенту после подтверждения менеджера
# (apps/orders/chat_email.py). Выключено, пока владелец не включит: без этого кнопки нет.
ORDER_CHAT_EMAIL_ENABLED = env.bool("ORDER_CHAT_EMAIL_ENABLED", default=False)

# CoinRemitter (crypto payments)
COINREMITTER_API_KEY = env("COINREMITTER_API_KEY", default="")
COINREMITTER_API_PASSWORD = env("COINREMITTER_API_PASSWORD", default="")
COINREMITTER_COIN = env("COINREMITTER_COIN", default="USDTTRC20")
COINREMITTER_WEBHOOK_SECRET = env("COINREMITTER_WEBHOOK_SECRET", default="")
COINREMITTER_WEBHOOK_IP_WHITELIST = env.list("COINREMITTER_WEBHOOK_IP_WHITELIST", default=[])
SITE_URL = env("SITE_URL", default="http://localhost:3000").rstrip("/")
# Для success_url/fail_url: URL фронтенда (checkout-success). По умолчанию = SITE_URL.
FRONTEND_SITE_URL = env("FRONTEND_SITE_URL", default="").rstrip("/") or SITE_URL

# Telegram notifications
TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN", default="")
TELEGRAM_BOT_USERNAME = env("TELEGRAM_BOT_USERNAME", default="") or env("NEXT_PUBLIC_TELEGRAM_BOT_USERNAME", default="")
TELEGRAM_CHAT_ID = env("TELEGRAM_CHAT_ID", default="")
# Заявки и «Найдём товар» — в канал/группу менеджеров; пусто — в TELEGRAM_CHAT_ID.
# Технические уведомления (парсеры, мониторинг, уборка медиа) остаются в TELEGRAM_CHAT_ID.
TELEGRAM_ORDERS_CHAT_ID = env("TELEGRAM_ORDERS_CHAT_ID", default="")
TELEGRAM_WEBHOOK_SECRET = env("TELEGRAM_WEBHOOK_SECRET", default="")
PRODUCTION_WATCHDOG_ENABLED = env.bool("PRODUCTION_WATCHDOG_ENABLED", default=False)
PRODUCTION_WATCHDOG_BASE_URL = env(
    "PRODUCTION_WATCHDOG_BASE_URL",
    default="https://mudaroba.com",
).rstrip("/")
PRODUCTION_WATCHDOG_FAILURE_THRESHOLD = env.int(
    "PRODUCTION_WATCHDOG_FAILURE_THRESHOLD",
    default=2,
)
PRODUCTION_WATCHDOG_REPEAT_SECONDS = env.int(
    "PRODUCTION_WATCHDOG_REPEAT_SECONDS",
    default=3600,
)
PRODUCTION_WATCHDOG_REQUEST_TIMEOUT_SECONDS = env.int(
    "PRODUCTION_WATCHDOG_REQUEST_TIMEOUT_SECONDS",
    default=10,
)
# Диск и Redis (apps/monitoring/resources.py): включается вместе с watchdog,
# алерт в тот же Telegram. 4 ГиБ — меньше pull-images.sh не скачивает образы.
SERVER_RESOURCES_MONITOR_ENABLED = env.bool(
    "SERVER_RESOURCES_MONITOR_ENABLED",
    default=PRODUCTION_WATCHDOG_ENABLED,
)
SERVER_DISK_MIN_FREE_GB = env.float("SERVER_DISK_MIN_FREE_GB", default=4.0)
# Брокер — noeviction: у maxmemory Celery перестаёт ставить задачи. Кэш —
# allkeys-lru и держится у maxmemory, порог выше 100 % ловит только сбой вытеснения.
REDIS_BROKER_MAX_MEMORY_PERCENT = env.float("REDIS_BROKER_MAX_MEMORY_PERCENT", default=70.0)
REDIS_CACHE_MAX_MEMORY_PERCENT = env.float("REDIS_CACHE_MAX_MEMORY_PERCENT", default=110.0)
SERVER_RESOURCES_REPEAT_SECONDS = env.int("SERVER_RESOURCES_REPEAT_SECONDS", default=6 * 3600)
# Ежедневный pg_dump во внешний S3-совместимый бакет (docs/DB_BACKUP.md).
# Отдельный бакет и отдельные ключи, не R2_* медиа.
DB_BACKUP_ENABLED = env.bool("DB_BACKUP_ENABLED", default=False)
DB_BACKUP_S3_ENDPOINT_URL = env("DB_BACKUP_S3_ENDPOINT_URL", default="")
DB_BACKUP_S3_REGION = env("DB_BACKUP_S3_REGION", default="auto")
DB_BACKUP_S3_BUCKET = env("DB_BACKUP_S3_BUCKET", default="")
DB_BACKUP_S3_ACCESS_KEY_ID = env("DB_BACKUP_S3_ACCESS_KEY_ID", default="")
DB_BACKUP_S3_SECRET_ACCESS_KEY = env("DB_BACKUP_S3_SECRET_ACCESS_KEY", default="")
DB_BACKUP_HEARTBEAT_URL = env("DB_BACKUP_HEARTBEAT_URL", default="")
DB_BACKUP_TEST_RESTORE_ENABLED = env.bool("DB_BACKUP_TEST_RESTORE_ENABLED", default=False)
# Ночная копия медиа маркетинга, страниц и услуг в тот же бакет под media/
# (apps/monitoring/media_backup.py); товарные фото не копируются.
MEDIA_BACKUP_ENABLED = env.bool("MEDIA_BACKUP_ENABLED", default=DB_BACKUP_ENABLED)
# С 24.10.2026 и фото товаров (≈ 20 ГБ, TD-013); products/parsed/ — временные файлы парсеров.
MEDIA_BACKUP_PREFIXES = env.list("MEDIA_BACKUP_PREFIXES", default=["marketing/", "pages/", "services/", "products/"])
MEDIA_BACKUP_EXCLUDE_PREFIXES = env.list("MEDIA_BACKUP_EXCLUDE_PREFIXES", default=["products/parsed/"])
# Ночь копии укладывается в лимит задачи (soft 25 мин): первую копию фото добирают следующие ночи.
MEDIA_BACKUP_TIME_BUDGET_SECONDS = env.int("MEDIA_BACKUP_TIME_BUDGET_SECONDS", default=20 * 60)
MEDIA_BACKUP_KEEP_DELETED_DAYS = env.int("MEDIA_BACKUP_KEEP_DELETED_DAYS", default=30)
validate_telegram_webhook_settings(
    debug=DEBUG,
    bot_token=TELEGRAM_BOT_TOKEN,
    webhook_secret=TELEGRAM_WEBHOOK_SECRET,
)

# authenticated: любой авторизованный; purchased: только покупатель доставленного заказа.
PRODUCT_REVIEW_ACCESS_POLICY = env("PRODUCT_REVIEW_ACCESS_POLICY", default="authenticated")

# Google OAuth2 (Sign In With Google / Google One Tap)
GOOGLE_CLIENT_ID = env("GOOGLE_CLIENT_ID", default="")
GOOGLE_CLIENT_SECRET = env("GOOGLE_CLIENT_SECRET", default="")

# VK OAuth (VK ID SDK)
VK_APP_ID = env("VK_APP_ID", default="")
VK_APP_SECRET = env("VK_APP_SECRET", default="")

# VK Market API (управление товарами и фото через API сообщества)
# Токен получить: vk.com/club → Управление → Настройки → Работа с API
VK_API_TOKEN = env("VK_YML_API", default="")
VK_GROUP_ID = env.int("VK_GROUP_ID", default=0)
# Пользовательский токен (нужен для market.get):
# https://oauth.vk.com/authorize?client_id=APP_ID&display=page&redirect_uri=https://oauth.vk.com/blank.html&scope=market,photos,video,offline&response_type=token&v=5.131
VK_USER_TOKEN = env("VK_USER_TOKEN", default="")
# Сверка каталога ВК с фидом (docs/VK_YML_FEED.md). Без VK_SYNC_ENABLED задача по
# расписанию ничего не делает; на отчёт и кнопку в админке настройка не влияет.
VK_SYNC_ENABLED = env.bool("VK_SYNC_ENABLED", default=False)
# Если на удаление попадает большая доля каталога ВК, запуск останавливается.
VK_SYNC_MAX_DELETE_SHARE = env.float("VK_SYNC_MAX_DELETE_SHARE", default=0.3)

# Increase data upload fields because admin uses filter_horizontal for thousands of categories
DATA_UPLOAD_MAX_NUMBER_FIELDS = 10000
