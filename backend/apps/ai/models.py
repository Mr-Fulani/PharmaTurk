from django.db import models
from django.conf import settings
from apps.catalog.models import Product, Category

class AIProcessingStatus(models.TextChoices):
    PENDING = 'pending', 'В очереди'
    PROCESSING = 'processing', 'Обработка'
    COMPLETED = 'completed', 'Завершено'
    FAILED = 'failed', 'Ошибка'
    MODERATION = 'moderation', 'На модерации'
    APPROVED = 'approved', 'Одобрено'
    REJECTED = 'rejected', 'Отклонено'


class AIApplicationStatus(models.TextChoices):
    """Отдельное состояние переноса AI-результата в карточку товара.

    ``AIProcessingStatus`` оставлен без изменений для обратной совместимости:
    его используют очередь, API, Celery и существующие отчёты. Это поле отвечает
    только на отдельный вопрос — были ли данные реально записаны в товар.
    """

    UNKNOWN = 'unknown', 'Неизвестно (старый лог)'
    NOT_APPLIED = 'not_applied', 'Не применено'
    PARTIAL = 'partial', 'Применено частично'
    APPLIED = 'applied', 'Применено'
    FAILED = 'failed', 'Ошибка применения'

class AIProcessingLog(models.Model):
    """
    Полный лог AI обработки товара.
    Хранит входные данные, результаты, метрики для аудита.
    """
    PROCESSING_TYPES = [
        ('description_only', 'Только описание'),
        ('categorization_only', 'Только категоризация'),
        ('full', 'Полная обработка'),
        ('image_analysis', 'Анализ изображений'),
    ]

    # Связи
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name='ai_logs',
        verbose_name='Товар'
    )
    processed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ai_processed',
        verbose_name='Обработал (модератор)'
    )

    # Тип и статус обработки
    processing_type = models.CharField(
        max_length=20,
        choices=PROCESSING_TYPES,
        default='full',
        verbose_name='Тип обработки'
    )
    status = models.CharField(
        max_length=20,
        choices=AIProcessingStatus.choices,
        default=AIProcessingStatus.PENDING,
        verbose_name='Статус'
    )
    application_status = models.CharField(
        max_length=20,
        choices=AIApplicationStatus.choices,
        default=AIApplicationStatus.NOT_APPLIED,
        db_index=True,
        verbose_name='Применение к товару',
    )
    application_report = models.JSONField(
        default=dict,
        blank=True,
        verbose_name='Отчёт применения',
        help_text='Итог применения: изменён ли товар, отклонённые поля и причины.',
    )
    applied_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Дата применения',
    )

    # Входные данные (сохраняем полностью для воспроизводимости)
    input_data = models.JSONField(
        verbose_name='Входные данные',
        help_text='Сырые данные от парсера: title, description, specs, images_urls и т.д.'
    )
    input_images_urls = models.JSONField(
        default=list,
        blank=True,
        verbose_name='URL изображений (вход)',
        help_text='Ссылки на R2 или оригинальные URL'
    )

    # Результаты генерации описания
    generated_title = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        verbose_name='Сгенерированный заголовок'
    )
    generated_description = models.TextField(
        null=True,
        blank=True,
        verbose_name='Сгенерированное описание'
    )
    generated_seo_title = models.CharField(
        max_length=70,
        null=True,
        blank=True,
        verbose_name='SEO заголовок'
    )
    generated_seo_description = models.CharField(
        max_length=160,
        null=True,
        blank=True,
        verbose_name='SEO описание'
    )
    generated_keywords = models.JSONField(
        default=list,
        verbose_name='Ключевые слова'
    )

    # Результаты категоризации
    suggested_category = models.ForeignKey(
        Category,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ai_suggestions',
        verbose_name='Предложенная категория'
    )
    category_confidence = models.FloatField(
        null=True,
        blank=True,
        verbose_name='Уверенность в категории',
        help_text='0.0 - 1.0'
    )
    category_alternatives = models.JSONField(
        default=list,
        blank=True,
        verbose_name='Альтернативные категории',
        help_text='Топ-3 альтернативы с confidence score'
    )

    # Атрибуты, извлеченные AI
    extracted_attributes = models.JSONField(
        default=dict,
        verbose_name='Извлеченные атрибуты',
        help_text='{"color": "красный", "material": "хлопок", "size": "M-L"}'
    )

    # Анализ изображений (если применялся)
    image_analysis = models.JSONField(
        default=dict,
        blank=True,
        verbose_name='Анализ изображений',
        help_text='{"dominant_colors": ["#FF0000"], "detected_objects": ["dress"], "quality_score": 0.85}'
    )

    # Технические метаданные
    llm_model = models.CharField(
        max_length=50,
        default='gpt-4o-mini',
        verbose_name='Использованная модель'
    )
    tokens_used = models.JSONField(
        default=dict,
        verbose_name='Использовано токенов',
        help_text='{"prompt": 150, "completion": 200, "total": 350}'
    )
    processing_time_ms = models.IntegerField(
        null=True,
        blank=True,
        verbose_name='Время обработки (мс)'
    )
    cost_usd = models.DecimalField(
        max_digits=10,
        decimal_places=6,
        null=True,
        blank=True,
        verbose_name='Стоимость ($)'
    )

    # Полный raw response для отладки
    raw_llm_response = models.JSONField(
        null=True,
        blank=True,
        verbose_name='Полный ответ LLM'
    )
    error_message = models.TextField(
        null=True,
        blank=True,
        verbose_name='Сообщение об ошибке'
    )
    stack_trace = models.TextField(
        null=True,
        blank=True,
        verbose_name='Stack trace (при ошибке)'
    )

    # Модерация
    moderation_notes = models.TextField(
        null=True,
        blank=True,
        verbose_name='Заметки модератора'
    )
    moderation_date = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Дата модерации'
    )

    # Таймстампы
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Лог AI обработки'
        verbose_name_plural = 'Логи AI обработки'
        indexes = [
            models.Index(fields=['status', 'created_at']),
            models.Index(fields=['product', 'created_at']),
            models.Index(fields=['suggested_category', 'category_confidence']),
        ]

    def __str__(self):
        return f"#{self.id} {self.product.name[:30]} - {self.status}"

class AITemplate(models.Model):
    """
    Шаблоны для few-shot learning и промптов
    """
    TEMPLATE_TYPES = [
        ('description', 'Описание товара'),
        ('category_example', 'Пример категории'),
        ('attribute_extraction', 'Извлечение атрибутов'),
        ('image_prompt', 'Анализ изображения'),
        ('category_instruction', 'Инструкция для категории'),
    ]

    name = models.CharField(max_length=100, unique=True)
    template_type = models.CharField(
        max_length=20,
        choices=TEMPLATE_TYPES,
        help_text='«Инструкция для категории» и «Анализ изображения» подставляются по категории товара; остальные — через RAG по похожести текста.',
    )
    category = models.ForeignKey(
        Category,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='ai_templates',
        verbose_name='Категория',
        help_text='Если указана: шаблон используется только для товаров с этой категорией. Пусто = общий шаблон для всех.',
    )

    # Контент для RAG
    content = models.TextField(help_text='Текст шаблона или примера')
    embedding_vector = models.JSONField(
        null=True,
        blank=True,
        help_text='Кеш эмбеддинга (опционально)'
    )

    # Метаданные
    language = models.CharField(max_length=10, default='ru')
    is_active = models.BooleanField(default=True)
    usage_count = models.PositiveIntegerField(default=0)
    success_rate = models.FloatField(default=0.0)  # На основе модерации

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'AI шаблон'
        verbose_name_plural = 'AI шаблоны'

class AIModerationQueue(models.Model):
    """
    Очередь на модерацию для сомнительных результатов
    """
    PRIORITY_CHOICES = [
        (1, 'Низкий'),
        (2, 'Средний'),
        (3, 'Высокий'),
    ]

    log_entry = models.OneToOneField(
        AIProcessingLog,
        on_delete=models.CASCADE,
        related_name='moderation_queue'
    )
    priority = models.PositiveSmallIntegerField(choices=PRIORITY_CHOICES, default=2)
    reason = models.CharField(
        max_length=100,
        help_text='Причина отправки на модерацию: low_confidence, sensitive_content и т.д.'
    )
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ai_moderation_tasks'
    )

    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-priority', 'created_at']


class AITranslationMemory(models.Model):
    """Память переводов: одинаковый исходный текст переводится моделью один раз.

    Ключ — namespace + sha256 нормализованного текста источника (схлопнутые
    пробелы, регистр сохранён; см. ``apps/ai/services/translation_memory.py``).
    ru_text/en_text — источник правды: ручная правка в админке применяется
    везде, где встречается тот же текст.
    """

    namespace = models.CharField(max_length=50, verbose_name="Пространство")
    source_hash = models.CharField(max_length=64, verbose_name="Хэш источника")
    source_text = models.TextField(blank=True, default="", verbose_name="Исходный текст")
    ru_text = models.TextField(blank=True, default="", verbose_name="Текст RU")
    en_text = models.TextField(blank=True, default="", verbose_name="Текст EN")
    source_log = models.ForeignKey(
        AIProcessingLog,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Исходный AI-лог",
    )
    hits = models.PositiveIntegerField(default=0, verbose_name="Повторных использований")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Память переводов AI"
        verbose_name_plural = "Память переводов AI"
        constraints = [
            models.UniqueConstraint(
                fields=["namespace", "source_hash"],
                name="ai_translation_memory_unique_source",
            )
        ]

    def __str__(self):
        return f"{self.namespace}:{self.source_hash[:12]}"


class AIRun(models.Model):
    """Массовый AI-прогон или обслуживающая операция, запущенные из админки.

    Прогон товаров ставит их в AI-очередь партиями фоновой задачей
    ``advance_ai_run`` (services/ai_runs.py); обслуживающие операции
    повторяют команды retry_ai_titles и close_resolved_ai_moderation.
    Перевод абзацев инструкций отправляет их в OpenAI Batch API частями
    (задача ``advance_medicine_paragraph_run``, как команда
    medicine_paragraph_batch); настройки, оценка и список частей — в ``report``.
    """

    class Kind(models.TextChoices):
        PRODUCTS = 'products', 'Обработка товаров'
        RETRY_TITLES = 'retry_titles', 'Перегенерация отклонённых названий БАДов'
        CLOSE_MODERATION = 'close_moderation', 'Закрытие решённых записей модерации'
        MEDICINE_PARAGRAPHS = 'medicine_paragraphs', 'Перевод абзацев инструкций (Batch API)'
        # Учёт «Черновика ИИ» по заявке (apps/orders/ai_draft.py): одна запись — один черновик
        ORDER_DRAFT = 'order_draft', 'Черновик ответа клиенту по заявке'

    class Status(models.TextChoices):
        DRAFT = 'draft', 'Черновик'
        RUNNING = 'running', 'Идёт'
        STOPPED = 'stopped', 'Остановлен'
        FINISHED = 'finished', 'Завершён'
        FAILED = 'failed', 'Ошибка'

    kind = models.CharField('Что делаем', max_length=20, choices=Kind.choices, default=Kind.PRODUCTS)
    status = models.CharField(
        'Состояние', max_length=20, choices=Status.choices, default=Status.DRAFT, db_index=True
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ai_runs',
        verbose_name='Кто запустил',
    )

    # Условия отбора
    product_type = models.CharField(
        'Тип товара', max_length=32, choices=Product.PRODUCT_TYPE_CHOICES, blank=True
    )
    category = models.ForeignKey(
        Category,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        verbose_name='Категория',
    )
    limit = models.PositiveIntegerField('Лимит товаров', default=0)
    missing_description = models.BooleanField('Только без описания', default=False)
    auto_apply = models.BooleanField('Сразу применять к товарам', default=False)

    # Ход прогона (заполняет фоновая задача)
    pending_product_ids = models.JSONField('Ещё не поставлены', default=list, blank=True)
    current_batch_log_ids = models.JSONField('Текущая партия', default=list, blank=True)
    batch_started_at = models.DateTimeField('Партия начата', null=True, blank=True)
    tick_token = models.CharField(max_length=36, blank=True, editable=False)
    heartbeat_at = models.DateTimeField('Последняя проверка', null=True, blank=True)
    logs = models.ManyToManyField(
        AIProcessingLog, related_name='ai_runs', blank=True, verbose_name='Логи прогона'
    )

    # Счётчики
    selected_count = models.PositiveIntegerField('Отобрано', default=0)
    queued_count = models.PositiveIntegerField('Поставлено', default=0)
    done_count = models.PositiveIntegerField('Готово', default=0)
    moderation_count = models.PositiveIntegerField('На модерации', default=0)
    failed_count = models.PositiveIntegerField('Ошибки', default=0)
    cancelled_count = models.PositiveIntegerField('Отменено', default=0)
    skipped_count = models.PositiveIntegerField('Пропущено', default=0)
    estimated_cost_usd = models.DecimalField('Оценка ($)', max_digits=10, decimal_places=4, default=0)
    cost_usd = models.DecimalField('Потрачено ($)', max_digits=10, decimal_places=6, default=0)

    message = models.TextField('Пояснение', blank=True)
    report = models.JSONField('Отчёт', default=dict, blank=True)

    created_at = models.DateTimeField('Создан', auto_now_add=True)
    started_at = models.DateTimeField('Запущен', null=True, blank=True)
    finished_at = models.DateTimeField('Закончен', null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'AI-прогон'
        verbose_name_plural = 'AI-прогоны'
        constraints = [
            # Второй прогон того же типа не стартует, пока идёт первый
            # (защита и от двойного клика).
            models.UniqueConstraint(
                fields=['kind', 'product_type'],
                condition=models.Q(status='running'),
                name='ai_run_one_running_per_type',
            ),
        ]

    def __str__(self):
        return f"Прогон #{self.pk}: {self.get_kind_display()}"
