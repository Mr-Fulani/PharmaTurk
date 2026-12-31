from django import forms
from datetime import timedelta
from decimal import Decimal
import nested_admin
from django.contrib import admin, messages
from django.contrib.admin import SimpleListFilter
from django.contrib.contenttypes.admin import GenericTabularInline
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Case, When, Value, IntegerField, Q, Count, Exists, OuterRef
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext_lazy as _

from .forms import (
    ProductForm,
    ProductImageInlineFormSet,
    VariantImageInlineFormSet,
    CategoryFormCatalogHints,
    BrandAdminForm,
    CATEGORY_HIERARCHY_DESCRIPTION,
    CATEGORY_PARENT_HELP,
    PRODUCT_CATEGORY_HELP,
)
from .admin_variant_ai import VariantAIAdminMixin
from .admin_media import (
    AdminMediaHelpTextMixin, MainMediaPreviewAdminMixin, main_media_preview_html, resolve_media_url, render_media_preview,
)
from .admin_price import PublicCatalogPriceAdminMixin
from .models import (
    CategoryType, Category, CategoryTranslation, CategoryCollection, CategoryCollectionTranslation, MedicineGroup, MedicineGroupTranslation, CategoryMedicines, CategorySupplements, CategoryMedicalEquipment,
    CategoryTableware, CategoryFurniture, CategoryAccessories, CategoryJewelry,
    CategoryUnderwear, CategoryHeadwear, CategoryServices, CategoryPerfumery, CategoryIncense, MarketingCategory, MarketingRootCategory,
    CategoryClothing, CategoryShoes, CategoryElectronics,
    Brand, BrandTranslation, MarketingBrand, Product, ProductSourceOffer, ProductMarketCheck, ProductTranslation, ProductImage, PriceHistory, Favorite,
    ClothingProduct, ClothingProductTranslation, ClothingProductImage, ClothingVariant, ClothingVariantImage, ClothingVariantSize, ClothingProductSize,
    ShoeProduct, ShoeProductTranslation, ShoeProductImage, ShoeVariant, ShoeVariantImage, ShoeVariantSize, ShoeProductSize,
    ElectronicsProduct, ElectronicsProductTranslation, ElectronicsProductImage,
    FurnitureProduct, FurnitureProductTranslation, FurnitureVariant, FurnitureVariantImage,
    FurnitureProductImage,
    JewelryProduct, JewelryProductTranslation, JewelryProductImage, JewelryVariant, JewelryVariantImage, JewelryVariantSize,
    Service, ServiceTranslation, ServiceImage, ServicePortfolioItem, ServicePortfolioMedia, ServiceAttribute, 
    service_portfolio_translation_fields_ready,
    GlobalAttributeKey, GlobalAttributeKeyTranslation, ProductAttributeValue,
    Banner, BannerMedia, BannerTranslation, BannerMediaTranslation,
    MarketingBanner, MarketingBannerMedia,
    Author, ProductAuthor,
    # Валютные модели
    CurrencyRate, MarginSettings, ProductPrice, ServicePrice, CurrencyUpdateLog,
)


class TopLevelCategoryFilter(SimpleListFilter):
    """Фильтр по иерархии категорий (корневые/дочерние)."""
    title = _("Уровень категории")
    parameter_name = "level"

    def lookups(self, request, model_admin):
        return (
            ("root", _("Корневые")),
            ("child", _("Дочерние")),
        )

    def queryset(self, request, queryset):
        if self.value() == "root":
            return queryset.filter(parent__isnull=True)
        if self.value() == "child":
            return queryset.filter(parent__isnull=False)
        return queryset


class CategoryLevelFilter(SimpleListFilter):
    """Фильтр по уровню иерархии: L1, L2, L3+."""
    title = _("Уровень иерархии")
    parameter_name = "hierarchy_level"

    def lookups(self, request, model_admin):
        return (
            ("l1", _("L1 (корневые)")),
            ("l2", _("L2 (подкатегории)")),
            ("l3", _("L3+ (глубокие)")),
        )

    def queryset(self, request, queryset):
        value = self.value()
        if value == "l1":
            return queryset.filter(parent__isnull=True)
        if value == "l2":
            return queryset.filter(parent__isnull=False, parent__parent__isnull=True)
        if value == "l3":
            return queryset.filter(parent__isnull=False, parent__parent__isnull=False)
        return queryset


class CategoryRootFilter(SimpleListFilter):
    """Фильтр по корневой категории: показывает только категории из выбранного дерева."""
    title = _("Дерево категории")
    parameter_name = "root_id"

    def lookups(self, request, model_admin):
        from .models import Category
        roots = Category.objects.filter(parent__isnull=True, is_active=True).order_by('sort_order', 'name')
        required_type = getattr(model_admin, "required_category_type_slug", None)
        if required_type:
            roots = roots.filter(category_type__slug=required_type)
        return [(str(r.pk), r.name) for r in roots]

    def queryset(self, request, queryset):
        root_id = self.value()
        if not root_id:
            return queryset
        from .models import Category
        root = Category.objects.filter(pk=root_id).first()
        if not root:
            return queryset
        ids = {root.id}
        current = set(Category.objects.filter(parent_id=root.id).values_list('id', flat=True))
        while current:
            ids.update(current)
            current = set(Category.objects.filter(parent_id__in=current).values_list('id', flat=True))
        return queryset.filter(id__in=ids)


class ScopedParentCategoryFilter(SimpleListFilter):
    """Показывает родителей только внутри выбранного/текущего дерева."""

    title = _("Родительская категория")
    parameter_name = "parent_id"

    @staticmethod
    def _tree_ids(root_id):
        ids = {root_id}
        current = {root_id}
        while current:
            current = set(
                Category.objects.filter(parent_id__in=current).values_list("id", flat=True)
            ) - ids
            ids.update(current)
        return ids

    def lookups(self, request, model_admin):
        root_id = request.GET.get(CategoryRootFilter.parameter_name)
        required_type = getattr(model_admin, "required_category_type_slug", None)

        # В общем каталоге без выбранного дерева этот фильтр намеренно скрыт:
        # иначе Django снова построит один огромный плоский список.
        if not root_id and not required_type:
            return ()

        parents = Category.objects.filter(children__isnull=False).distinct()
        if root_id:
            try:
                parents = parents.filter(pk__in=self._tree_ids(int(root_id)))
            except (TypeError, ValueError):
                return ()
        if required_type:
            parents = parents.filter(category_type__slug=required_type)

        parents = parents.select_related(
            "parent", "parent__parent", "parent__parent__parent"
        )
        choices = (
            (str(category.pk), category.get_breadcrumb_path())
            for category in parents
        )
        return sorted(choices, key=lambda item: item[1].casefold())

    def queryset(self, request, queryset):
        if not self.value():
            return queryset
        return queryset.filter(parent_id=self.value())


class ActiveRootFilter(SimpleListFilter):
    """Быстрый фильтр по активности и уровню (активные/активные корневые/неактивные)."""
    title = _("Активность")
    parameter_name = "active_state"

    def lookups(self, request, model_admin):
        return (
            ("active_root", _("Активные корневые")),
            ("active", _("Активные (все)")),
            ("inactive", _("Неактивные")),
        )

    def queryset(self, request, queryset):
        value = self.value()
        if value == "active_root":
            return queryset.filter(is_active=True, parent__isnull=True)
        if value == "active":
            return queryset.filter(is_active=True)
        if value == "inactive":
            return queryset.filter(is_active=False)
        return queryset


from .admin_base import AIStatusFilter, GlobalActivationActionsMixin, MainPhotoGalleryAdminMixin, RunAIActionMixin, ShadowProductCleanupAdminMixin


PRODUCT_TRANSLATION_SEO_FIELDS = (
    'meta_title', 'meta_description', 'meta_keywords',
    'og_title', 'og_description',
)

PRODUCT_TRANSLATION_INLINE_FIELDSETS = (
    (None, {
        'fields': ('locale', 'name', 'description'),
    }),
    (_('Локализованное SEO'), {
        'fields': PRODUCT_TRANSLATION_SEO_FIELDS,
        'description': _('SEO-поля для конкретного языка перевода (например ru или en).'),
    }),
)


@admin.action(description=_("Сделать активными"))
def activate_variants(modeladmin, request, queryset):
    queryset.update(is_active=True)


@admin.action(description=_("Сделать неактивными"))
def deactivate_variants(modeladmin, request, queryset):
    queryset.update(is_active=False)


@admin.register(CategoryType)
class CategoryTypeAdmin(admin.ModelAdmin):
    """Админка для типов категорий."""
    list_display = ('name', 'slug', 'is_active', 'sort_order', 'categories_count', 'created_at')
    list_filter = ('is_active', 'created_at')
    search_fields = ('name', 'slug', 'description')
    ordering = ('sort_order', 'name')
    prepopulated_fields = {'slug': ('name',)}
    
    fieldsets = (
        (None, {'fields': ('name', 'slug', 'description')}),
        (_('Настройки'), {'fields': ('is_active', 'sort_order')}),
    )
    
    def categories_count(self, obj):
        """Количество категорий этого типа."""
        if obj.pk:
            return obj.categories.count()
        return 0
    categories_count.short_description = _("Количество категорий")


CATEGORY_LANDING_SEO_FIELDSET = (
    _('SEO посадочной страницы'),
    {
        'fields': ('h1', 'meta_title', 'meta_description', 'seo_text'),
        'classes': ('collapse',),
        'description': _("Пустые поля — шаблон: H1 = название, title и description собирает сайт. "
                         "SEO-текст выводится внизу страницы."),
    },
)


class CategoryTranslationInline(nested_admin.NestedStackedInline):
    """Inline для редактирования переводов категорий."""
    model = CategoryTranslation
    extra = 1
    fieldsets = (
        (None, {'fields': ('locale', 'name', 'description')}),
        CATEGORY_LANDING_SEO_FIELDSET,
    )
    verbose_name = _("Перевод")
    verbose_name_plural = _("Переводы")


class BrandTranslationInline(admin.TabularInline):
    """Inline для редактирования переводов брендов."""
    model = BrandTranslation
    extra = 1
    fields = ('locale', 'name', 'description')


class ProductTranslationInline(admin.StackedInline):
    """Inline для редактирования переводов товаров."""
    model = ProductTranslation
    extra = 1
    fieldsets = PRODUCT_TRANSLATION_INLINE_FIELDSETS
    verbose_name = _("Перевод")
    verbose_name_plural = _("Переводы")


class ClothingProductTranslationInline(admin.StackedInline):
    """Inline для редактирования переводов товаров одежды."""
    model = ClothingProductTranslation
    extra = 1
    fieldsets = PRODUCT_TRANSLATION_INLINE_FIELDSETS
    verbose_name = _("Перевод")
    verbose_name_plural = _("Переводы")


class ShoeProductTranslationInline(admin.StackedInline):
    """Inline для редактирования переводов товаров обуви."""
    model = ShoeProductTranslation
    extra = 1
    fieldsets = PRODUCT_TRANSLATION_INLINE_FIELDSETS
    verbose_name = _("Перевод")
    verbose_name_plural = _("Переводы")


class ElectronicsProductTranslationInline(admin.StackedInline):
    """Inline для редактирования переводов товаров электроники."""
    model = ElectronicsProductTranslation
    extra = 1
    fieldsets = PRODUCT_TRANSLATION_INLINE_FIELDSETS
    verbose_name = _("Перевод")
    verbose_name_plural = _("Переводы")


class FurnitureProductTranslationInline(admin.StackedInline):
    """Inline для редактирования переводов товаров мебели."""
    model = FurnitureProductTranslation
    extra = 1
    fieldsets = PRODUCT_TRANSLATION_INLINE_FIELDSETS
    verbose_name = _("Перевод")
    verbose_name_plural = _("Переводы")


class FurnitureVariantInline(AdminMediaHelpTextMixin, admin.TabularInline):
    """Инлайн для вариантов мебели (основные поля)."""
    model = FurnitureVariant
    extra = 0
    fields = (
        'name', 'name_en', 'slug',
        'color',
        'price', 'currency',
        'main_image',
        'main_image_file',
        'is_active', 'sort_order',
    )
    readonly_fields = ('slug',)
    show_change_link = True


class FurnitureVariantImageInline(AdminMediaHelpTextMixin, admin.TabularInline):
    """Инлайн изображений варианта мебели."""
    model = FurnitureVariantImage
    extra = 1
    fields = ('image_file', 'image_url', 'alt_text', 'sort_order', 'is_main', 'image_preview')
    readonly_fields = ('image_preview',)
    
    def image_preview(self, obj):
        if obj:
            return render_media_preview(resolve_media_url(obj, 'image_file', 'image_url'), max_width=120, max_height=60)
        return "-"
    image_preview.short_description = _("Превью")

class FurnitureProductImageInline(AdminMediaHelpTextMixin, admin.TabularInline):
    """Инлайн изображений товара мебели (галерея)."""
    model = FurnitureProductImage
    extra = 1
    fields = ('image_file', 'image_url', 'alt_text', 'sort_order', 'is_main', 'image_preview')
    readonly_fields = ('image_preview',)

    def image_preview(self, obj):
        if obj:
            return render_media_preview(resolve_media_url(obj, 'image_file', 'image_url'), max_width=120, max_height=60)
        return "-"
    image_preview.short_description = _("Превью")


class ServiceTranslationInline(nested_admin.NestedTabularInline):
    """Inline для редактирования переводов услуг."""
    model = ServiceTranslation
    extra = 1
    fields = ('locale', 'name', 'description')
    verbose_name = _("Перевод")
    verbose_name_plural = _("Переводы")


class GlobalAttributeKeyTranslationInline(admin.TabularInline):
    model = GlobalAttributeKeyTranslation
    extra = 1

@admin.register(GlobalAttributeKey)
class GlobalAttributeKeyAdmin(admin.ModelAdmin):
    list_display = ('slug', 'name', 'sort_order')
    search_fields = ('slug', 'translations__name')
    inlines = [GlobalAttributeKeyTranslationInline]
    filter_horizontal = ('categories',)


class _DatalistInput(forms.TextInput):
    """TextInput со связанным <datalist>: комбобокс — выбрать из справочника или ввести своё."""

    def __init__(self, options=(), list_id="pav-value-ru", attrs=None):
        self._options = list(options)
        self._list_id = list_id
        super().__init__({**(attrs or {}), "list": list_id})

    def render(self, name, value, attrs=None, renderer=None):
        base = super().render(name, value, attrs, renderer)
        options = format_html_join("", '<option value="{}"></option>', ((opt,) for opt in self._options))
        return format_html('{}<datalist id="{}">{}</datalist>', base, self._list_id, options)


class ProductAttributeValueAdminForm(forms.ModelForm):
    class Meta:
        model = ProductAttributeValue
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .attribute_specs import canonical_ru_values_for_slug
        slug = None
        if getattr(self.instance, "attribute_key_id", None):
            slug = self.instance.attribute_key.slug
        self.fields["value_ru"].widget = _DatalistInput(options=canonical_ru_values_for_slug(slug))
        self.fields["value_ru"].help_text = _("Выберите из списка или впишите своё")
        self.fields["value_en"].help_text = _("Подтянется автоматически для значений из справочника")


class PAVRootCategoryFilter(SimpleListFilter):
    """Фильтр значений атрибутов по корневой категории товара (через GenericForeignKey)."""
    title = _("Корневая категория")
    parameter_name = "root_category"

    def lookups(self, request, model_admin):
        roots = Category.objects.filter(parent__isnull=True).order_by("name")
        return [(c.id, c.name) for c in roots]

    def queryset(self, request, queryset):
        from django.contrib.contenttypes.models import ContentType
        value = self.value()
        if not value:
            return queryset
        # Собираем id всей поддерева выбранной корневой категории.
        cat_ids, stack = [], [int(value)]
        while stack:
            cid = stack.pop()
            cat_ids.append(cid)
            stack.extend(Category.objects.filter(parent_id=cid).values_list("id", flat=True))
        # Для каждого присутствующего content_type берём id товаров в этих категориях.
        ct_ids = list(queryset.values_list("content_type", flat=True).distinct())
        q = Q()
        matched = False
        for ct in ContentType.objects.filter(pk__in=ct_ids):
            model = ct.model_class()
            if model is None or not any(f.name == "category" for f in model._meta.get_fields()):
                continue
            prod_ids = list(model.objects.filter(category_id__in=cat_ids).values_list("pk", flat=True))
            if prod_ids:
                q |= Q(content_type=ct, object_id__in=prod_ids)
                matched = True
        return queryset.filter(q) if matched else queryset.none()


@admin.register(ProductAttributeValue)
class ProductAttributeValueAdmin(admin.ModelAdmin):
    """Сводный список значений из AI и детерминированных parser-синхронизаций."""
    form = ProductAttributeValueAdminForm
    list_display = (
        'attribute_label',
        'value',
        'value_ru',
        'value_en',
        'product_label',
        'product_identity',
        'sort_order',
    )
    list_editable = ('value_ru',)
    list_filter = (PAVRootCategoryFilter, 'content_type', 'attribute_key')
    search_fields = (
        'value',
        'value_ru',
        'value_en',
        '=object_id',
        'attribute_key__slug',
    )
    list_select_related = ('attribute_key', 'content_type')
    ordering = ('attribute_key__sort_order', 'value_ru')

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related('attribute_key', 'content_type')
            .prefetch_related('content_object', 'attribute_key__translations')
        )

    @admin.display(description=_("Тип атрибута"), ordering='attribute_key__sort_order')
    def attribute_label(self, obj):
        key = obj.attribute_key
        translations = list(key.translations.all())
        from django.utils import translation

        lang = (translation.get_language() or 'ru').split('-')[0]
        translated = next((row.name for row in translations if row.locale == lang), None)
        fallback = next((row.name for row in translations if row.locale == 'en'), None)
        fallback_any = translations[0].name if translations else None
        return translated or fallback or fallback_any or key.slug

    @admin.display(description=_("Товар"))
    def product_label(self, obj):
        return str(obj.content_object) if obj.content_object else "—"

    @admin.display(description=_("Идентификаторы"))
    def product_identity(self, obj):
        product = obj.content_object
        if product is None:
            return format_html(
                '<span title="{}">{} #{}</span>',
                _("Связанный объект не найден"),
                obj.content_type.model,
                obj.object_id,
            )

        external_id = str(getattr(product, 'external_id', '') or '').strip()
        base_product_id = getattr(product, 'base_product_id', None)
        external_url = str(getattr(product, 'external_url', '') or '').strip()
        parts = [f"{obj.content_type.model} #{obj.object_id}"]
        if base_product_id:
            parts.append(f"base #{base_product_id}")
        if external_id:
            parts.append(f"ext: {external_id}")
        label = " · ".join(parts)
        if external_url:
            return format_html(
                '<a href="{}" target="_blank" rel="noopener noreferrer">{}</a>',
                external_url,
                label,
            )
        return label

class ServiceImageInline(AdminMediaHelpTextMixin, nested_admin.NestedTabularInline):
    """Inline для галереи изображений услуги."""
    model = ServiceImage
    extra = 1
    fields = ('image_file', 'image_url', 'video_file', 'video_url', 'alt_text', 'sort_order', 'is_main', 'image_preview')
    readonly_fields = ('image_preview',)
    verbose_name = _("Медиа в галерее")
    verbose_name_plural = _("Галерея медиа")

    def image_preview(self, obj):
        if obj:
            url = resolve_media_url(obj, 'image_file', 'image_url') or resolve_media_url(obj, 'video_file', 'video_url')
            return render_media_preview(url, max_width=120, max_height=60)
        return "-"
    image_preview.short_description = _("Превью")


class ServicePortfolioMediaInline(nested_admin.NestedTabularInline):
    """Inline для добавления множества медиа в кейс."""
    model = ServicePortfolioMedia
    extra = 1
    fields = ('media_type', 'badge', 'media_file', 'media_url', 'sort_order')

class ServicePortfolioItemInline(AdminMediaHelpTextMixin, nested_admin.NestedStackedInline):
    """Inline для блока «Наши работы» у категорий услуг."""
    model = ServicePortfolioItem
    extra = 0
    inlines = [ServicePortfolioMediaInline]
    autocomplete_fields = ('service',)
    fieldsets = (
        (None, {
            'fields': (
                'service',
                ('title', 'title_en'),
                ('result_summary', 'result_summary_en'),
                ('city', 'city_en'),
                ('description', 'description_en'),
            ),
            'description': _('Основной контент кейса. Используйте английские поля для EN-версии сайта.'),
        }),
        (_('SEO и порядок'), {
            'fields': (
                ('alt_text', 'alt_text_en'),
                ('sort_order', 'is_active'),
            ),
        }),
    )
    show_change_link = True
    verbose_name = _("Кейс / работа")
    verbose_name_plural = _("Наши работы")
    readonly_fields = ()

    def get_extra(self, request, obj=None, **kwargs):
        if obj:
            # Если родитель — категория (related_name="service_portfolio_items")
            if hasattr(obj, 'service_portfolio_items') and obj.service_portfolio_items.exists():
                return 0
            # Если родитель — конкретная услуга (related_name="portfolio_items")
            if hasattr(obj, 'portfolio_items') and obj.portfolio_items.exists():
                return 0
        return 1

    def get_formset(self, request, obj=None, **kwargs):
        request._current_obj = obj
        return super().get_formset(request, obj, **kwargs)

    def get_queryset(self, request):
        if not service_portfolio_translation_fields_ready():
            return super().get_queryset(request).none()
        return super().get_queryset(request).select_related('service').order_by('sort_order', '-created_at', '-id')

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'service':
            obj = getattr(request, '_current_obj', None)
            queryset = Service.objects.filter(is_active=True)
            if obj:
                if isinstance(obj, Category):
                    # Включаем саму категорию и все её подкатегории (рекурсивно)
                    category_ids = {obj.id}
                    current_parent_ids = [obj.id]
                    while current_parent_ids:
                        child_ids = list(Category.objects.filter(
                            parent_id__in=current_parent_ids
                        ).values_list('id', flat=True))
                        if not child_ids:
                            break
                        category_ids.update(child_ids)
                        current_parent_ids = child_ids
                    queryset = queryset.filter(category_id__in=category_ids)
                elif isinstance(obj, Service):
                    # Если родитель — сама услуга, ограничиваем выбор этой услугой
                    queryset = queryset.filter(id=obj.id)
                
            kwargs['queryset'] = queryset.order_by('name')
        return super().formfield_for_foreignkey(db_field, request, **kwargs)



class ServiceAttributeInline(nested_admin.NestedTabularInline):
    """Inline для атрибутов услуги (площадь, срок, формат и т.д.)."""
    model = ServiceAttribute
    extra = 0
    fields = ('attribute_key', 'value', 'value_ru', 'value_en', 'sort_order')
    verbose_name = _("🛠️ Атрибут услуги")
    verbose_name_plural = _("🛠️ Атрибуты услуг (динамические)")

    def get_formset(self, request, obj=None, **kwargs):
        request._current_obj = obj
        return super().get_formset(request, obj, **kwargs)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "attribute_key":
            from django.db.models import Q
            qs = GlobalAttributeKey.objects.all().order_by('sort_order', 'slug')
            obj = getattr(request, '_current_obj', None)
            if obj and hasattr(obj, 'category') and obj.category_id:
                cat_ids = []
                current = obj.category
                while current:
                    cat_ids.append(current.id)
                    current = current.parent
                qs = qs.filter(Q(categories__in=cat_ids) | Q(categories__isnull=True)).distinct()
            kwargs["queryset"] = qs
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

class ProductAttributeValueInline(GenericTabularInline):
    """Inline для динамических атрибутов товара (через GenericForeignKey)."""
    model = ProductAttributeValue
    extra = 0
    fields = ('attribute_key', 'value', 'value_ru', 'value_en', 'sort_order')
    verbose_name = _("🛠️ Динамический атрибут")
    verbose_name_plural = _("🛠️ Динамические атрибуты товаров")

    def get_formset(self, request, obj=None, **kwargs):
        request._current_obj = obj
        return super().get_formset(request, obj, **kwargs)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "attribute_key":
            from django.db.models import Q
            qs = GlobalAttributeKey.objects.all().order_by('sort_order', 'slug')
            obj = getattr(request, '_current_obj', None)
            if obj and hasattr(obj, 'category') and obj.category_id:
                cat_ids = []
                current = obj.category
                while current:
                    cat_ids.append(current.id)
                    current = current.parent
                qs = qs.filter(Q(categories__in=cat_ids) | Q(categories__isnull=True)).distinct()
            kwargs["queryset"] = qs
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class ServicePriceInline(PublicCatalogPriceAdminMixin, nested_admin.NestedStackedInline):
    """Inline для просмотра итоговых публичных цен услуги."""
    model = ServicePrice
    can_delete = False
    verbose_name = _("Итоговые цены с маржой")
    verbose_name_plural = _(
        "Итоговые цены по валютам — маржа категории/глобальная + маржа валютной пары"
    )
    classes = ('collapse',)
    readonly_fields = (
        'effective_product_markup_display',
        'currency_pair_margin_display',
        'usdt_markup_display',
        'rub_price', 'public_rub_price',
        'usd_price', 'public_usd_price',
        'kzt_price', 'public_kzt_price',
        'eur_price', 'public_eur_price',
        'try_price', 'public_try_price',
        'usdt_price', 'public_usdt_price',
    )
    fieldsets = (
        (_('Маржа'), {
            'fields': (
                'effective_product_markup_display',
                'currency_pair_margin_display',
                'usdt_markup_display',
            ),
        }),
        (_('RUB'), {'fields': ('rub_price', 'public_rub_price')}),
        (_('USD'), {'fields': ('usd_price', 'public_usd_price')}),
        (_('KZT'), {'fields': ('kzt_price', 'public_kzt_price')}),
        (_('EUR'), {'fields': ('eur_price', 'public_eur_price')}),
        (_('TRY'), {'fields': ('try_price', 'public_try_price')}),
        (_('USDT'), {'fields': ('usdt_price', 'public_usdt_price')}),
    )

    def _markup_product(self, obj):
        return getattr(obj, 'service', None)

    def _set_dynamic_margin_titles(self, service):
        if not service:
            return
        from .utils.product_markup import get_effective_product_markup

        margin, source = get_effective_product_markup(service)
        source_label = {
            'brand': 'бренд',
            'category': 'категория',
            'global': 'глобальная настройка',
        }.get(source, 'не задана')
        margin_label = f"{margin}% ({source_label})"
        pair_margin_label = self._currency_pair_margin_summary_for_base(
            service.currency
        )
        usdt_markup_label = self._usdt_markup_summary()
        self.verbose_name = (
            f"Итоговые цены — маржа услуги {margin_label}; "
            f"{pair_margin_label}; {usdt_markup_label}"
        )
        self.verbose_name_plural = (
            f"Итоговые цены по валютам — маржа услуги {margin_label}; "
            f"{pair_margin_label}; {usdt_markup_label}"
        )

    def get_formset(self, request, obj=None, **kwargs):
        self._set_dynamic_margin_titles(obj)
        return super().get_formset(request, obj, **kwargs)

    def has_add_permission(self, request, obj=None):
        return False


def _category_level_display(obj):
    """Показывает уровень: L1 (корневая), L2, L3+."""
    if not obj.parent_id:
        return "L1"
    if not obj.parent or not obj.parent.parent_id:
        return "L2"
    return "L3+"


class CategoryProductCountAdminMixin:
    """Один агрегированный COUNT для всей таблицы категорий, без N+1."""

    @admin.display(description=_("Товаров"), ordering="_products_count")
    def products_count_display(self, obj):
        return getattr(obj, "_products_count", 0)

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _products_count=Count("products", distinct=True)
        )


class BaseCategoryAdmin(CategoryProductCountAdminMixin, AdminMediaHelpTextMixin, nested_admin.NestedModelAdmin):
    """Базовый админ для прокси категорий с фильтром по типу."""
    form = CategoryFormCatalogHints
    required_category_type_slug: str | None = None
    list_display = ('name', 'slug', 'category_type', 'level_display', 'parent', 'products_count_display', 'shipping_calculation', 'is_active', 'sort_order', 'created_at')
    list_filter = (
        ActiveRootFilter,
        'is_active',
        CategoryLevelFilter,
        CategoryRootFilter,
        ScopedParentCategoryFilter,
        'category_type',
        'shipping_calculation',
        'clothing_type',
        'device_type',
        'created_at',
    )
    search_fields = ('name', 'slug', 'description')
    ordering = ('sort_order', 'name')
    prepopulated_fields = {'slug': ('name',)}
    autocomplete_fields = ('category_type',)
    inlines = [CategoryTranslationInline, ServicePortfolioItemInline]
    list_select_related = ('category_type', 'parent', 'parent__parent')
    readonly_fields = ('card_media_preview',)
    fieldsets = (
        (None, {
            'fields': ('name', 'slug', 'description'),
            'description': _('Название: L1 — Одежда, L2 — Пальто, L3 — Пальто женское. Slug генерируется из названия.'),
        }),
        (_('Тип категории'), {
            'fields': ('category_type',),
            'description': _('Выберите тип категории. Если нужного типа нет, создайте его в разделе "Типы категорий".'),
        }),
        (_('Иерархия (L1/L2/L3)'), {
            'fields': ('parent',),
            'description': CATEGORY_HIERARCHY_DESCRIPTION,
        }),
        (_('Медиа карточки'), {
            'fields': ('card_media', 'card_media_external_url', 'card_media_preview'),
            'description': _('Это медиа самой категории. Используется в карточках/hero категории и как fallback для OG image. Можно указать файл или внешнюю ссылку (CDN/S3). Внешняя ссылка приоритетнее.'),
        }),
        (_('Доставка'), {
            'fields': ('shipping_calculation', 'free_shipping_eligible'),
            'description': _(
                'Приоритет ниже товара и варианта, но выше глобального тарифа. Сначала выберите способ расчёта. '
                '«Наследовать» берёт всё правило ближайшей родительской категории, затем глобальные настройки.'
            ),
        }),
        (_('Доставка — фиксированная база за единицу (USD)'), {
            'fields': ('air_shipping_cost_usd', 'sea_shipping_cost_usd', 'ground_shipping_cost_usd'),
            'description': _('Для фиксированной авиадоставки 10 USD укажите здесь «Авиа = 10». Пусто — глобальная база; 0 — бесплатно.'),
        }),
        (_('Доставка — дополнительная ставка за кг (USD)'), {
            'fields': ('air_shipping_rate_per_kg_usd', 'sea_shipping_rate_per_kg_usd', 'ground_shipping_rate_per_kg_usd'),
            'classes': ('collapse',),
            'description': _('Работает только в режиме «По оплачиваемому весу» и только когда у товара заполнен вес или габариты.'),
        }),
        (_('Доставка — дополнительная ставка за м³ (USD)'), {
            'fields': ('air_shipping_rate_per_m3_usd', 'sea_shipping_rate_per_m3_usd', 'ground_shipping_rate_per_m3_usd'),
            'classes': ('collapse',),
            'description': _('Работает только в режиме «По объёму» и только когда у товара заполнены длина, ширина и высота.'),
        }),
        (_('Settings'), {'fields': ('is_active', 'sort_order')}),
        (_('External'), {'fields': ('external_id', 'external_data')}),
        (_('SEO'), {
            'fields': ('meta_title', 'meta_description', 'meta_keywords', 'og_title', 'og_description', 'og_image_url'),
            'classes': ('collapse',),
            'description': _('SEO-поля для поисковой оптимизации категории. Если OG изображение не указано, оно автоматически подставляется из превью медиа категории.'),
        }),
    )

    def level_display(self, obj):
        return _category_level_display(obj)
    level_display.short_description = _("Уровень")

    def card_media_preview(self, obj):
        if obj and hasattr(obj, 'get_card_media_url'):
            return render_media_preview(obj.get_card_media_url())
        return _("Нет медиа")
    card_media_preview.short_description = _("Превью медиа")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if self.required_category_type_slug:
            qs = qs.filter(category_type__slug=self.required_category_type_slug)
        return qs

    def get_inlines(self, request, obj):
        if not service_portfolio_translation_fields_ready():
            return [CategoryTranslationInline]
        if self.required_category_type_slug == 'uslugi':
            return self.inlines
        if obj and getattr(getattr(obj, 'category_type', None), 'slug', None) == 'uslugi':
            return self.inlines
        return [CategoryTranslationInline]

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'parent' and self.required_category_type_slug:
            from .models import Category
            kwargs['queryset'] = Category.objects.filter(
                category_type__slug=self.required_category_type_slug,
                is_active=True,
            ).order_by('sort_order', 'name')
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        # НЕ перезаписываем тип категории, если он уже выбран в форме
        # Автоматическая установка типа только если он не был выбран пользователем
        if self.required_category_type_slug and not change and not obj.category_type_id:
            try:
                category_type = CategoryType.objects.get(slug=self.required_category_type_slug)
                obj.category_type = category_type
            except CategoryType.DoesNotExist:
                pass
        super().save_model(request, obj, form, change)


@admin.register(Category)
class AllCategoriesAdmin(CategoryProductCountAdminMixin, AdminMediaHelpTextMixin, nested_admin.NestedModelAdmin):
    """Единый список всех категорий (корневые и подкатегории)."""
    form = CategoryFormCatalogHints
    list_display = ('name', 'slug', 'category_type', 'level_display', 'parent_display', 'products_count_display', 'margin_percent', 'shipping_calculation', 'is_active', 'sort_order', 'created_at')
    list_filter = (
        ActiveRootFilter,
        'is_active',
        CategoryLevelFilter,
        CategoryRootFilter,
        ScopedParentCategoryFilter,
        'category_type',
        'shipping_calculation',
        'created_at',
    )
    search_fields = ('name', 'slug', 'description')
    ordering = ('sort_order', 'name')
    prepopulated_fields = {'slug': ('name',)}
    autocomplete_fields = ('category_type', 'parent')
    inlines = [CategoryTranslationInline, ServicePortfolioItemInline]
    list_select_related = ('category_type', 'parent', 'parent__parent')

    readonly_fields = ('card_media_preview',)
    fieldsets = (
        (None, {
            'fields': ('name', 'slug', 'description'),
            'description': _('Название: L1 — Одежда, L2 — Пальто, L3 — Пальто женское. Slug генерируется из названия.'),
        }),
        (_('Тип категории'), {
            'fields': ('category_type',),
            'description': _('Выберите тип категории. Если нужного типа нет, создайте его в разделе "Типы категорий".'),
        }),
        (_('Иерархия (L1/L2/L3)'), {
            'fields': ('parent',),
            'description': CATEGORY_HIERARCHY_DESCRIPTION,
        }),
        (_('Медиа карточки'), {
            'fields': ('card_media', 'card_media_external_url', 'card_media_preview'),
            'description': _('Это медиа самой категории. Используется в карточках/hero категории и как fallback для OG image.'),
        }),
        (_('Наценка товара'), {
            'fields': ('margin_percent', 'markup_scale'),
            'description': _(
                'Накладывается поверх маржи валютной пары. Используется, если у бренда товара не задана своя наценка. '
                'Если выбрана шкала, наценка берётся из неё по цене источника, а процент остаётся запасным.'
            ),
        }),
        (_('Доставка'), {
            'fields': ('shipping_calculation', 'free_shipping_eligible'),
            'description': _(
                'Приоритет ниже товара и варианта, но выше глобального тарифа. Сначала выберите способ расчёта. '
                '«Наследовать» берёт всё правило ближайшей родительской категории, затем глобальные настройки.'
            ),
        }),
        (_('Доставка — фиксированная база за единицу (USD)'), {
            'fields': ('air_shipping_cost_usd', 'sea_shipping_cost_usd', 'ground_shipping_cost_usd'),
            'description': _('Для фиксированной авиадоставки 10 USD укажите здесь «Авиа = 10». Пусто — глобальная база; 0 — бесплатно.'),
        }),
        (_('Доставка — дополнительная ставка за кг (USD)'), {
            'fields': ('air_shipping_rate_per_kg_usd', 'sea_shipping_rate_per_kg_usd', 'ground_shipping_rate_per_kg_usd'),
            'classes': ('collapse',),
            'description': _('Работает только в режиме «По оплачиваемому весу» и только когда у товара заполнен вес или габариты.'),
        }),
        (_('Доставка — дополнительная ставка за м³ (USD)'), {
            'fields': ('air_shipping_rate_per_m3_usd', 'sea_shipping_rate_per_m3_usd', 'ground_shipping_rate_per_m3_usd'),
            'classes': ('collapse',),
            'description': _('Работает только в режиме «По объёму» и только когда у товара заполнены длина, ширина и высота.'),
        }),
        (_('Settings'), {'fields': ('is_active', 'sort_order')}),
        (_('External'), {'fields': ('external_id', 'external_data')}),
        (_('SEO'), {
            'fields': ('meta_title', 'meta_description', 'meta_keywords', 'og_title', 'og_description', 'og_image_url'),
            'classes': ('collapse',),
            'description': _('SEO-поля для поисковой оптимизации категории. Если OG изображение не указано, оно автоматически подставляется из превью медиа категории.'),
        }),
    )

    def level_display(self, obj):
        return _category_level_display(obj)
    level_display.short_description = _("Уровень")

    def parent_display(self, obj):
        return obj.parent.name if obj.parent else "—"
    parent_display.short_description = _("Родитель")

    def card_media_preview(self, obj):
        if obj and hasattr(obj, 'get_card_media_url'):
            return render_media_preview(obj.get_card_media_url())
        return _("Нет медиа")
    card_media_preview.short_description = _("Превью медиа")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'parent':
            from .models import Category
            kwargs['queryset'] = Category.objects.filter(
                is_active=True,
            ).order_by('sort_order', 'name')
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_inlines(self, request, obj):
        if not service_portfolio_translation_fields_ready():
            return [CategoryTranslationInline]
        if obj and getattr(getattr(obj, 'category_type', None), 'slug', None) == 'uslugi':
            return self.inlines
        return [CategoryTranslationInline]


@admin.register(CategoryMedicines)
class CategoryMedicinesAdmin(BaseCategoryAdmin):
    required_category_type_slug = "medicines"
    fieldsets = BaseCategoryAdmin.fieldsets + (
        (_('Подсказка'), {'fields': (), 'description': _("Категории для товаров медицины: антибиотики, обезболивающие и т.д.")}),
    )


class CategoryCollectionTranslationInline(admin.StackedInline):
    model = CategoryCollectionTranslation
    extra = 0
    fieldsets = (
        (None, {'fields': ('locale', 'name')}),
        CATEGORY_LANDING_SEO_FIELDSET,
    )
    verbose_name = _("Перевод")
    verbose_name_plural = _("Переводы")


@admin.register(CategoryCollection)
class CategoryCollectionAdmin(admin.ModelAdmin):
    """Подборки: страница /categories/<категория>/<подборка>, товары — по правилу."""

    list_display = ('name', 'slug', 'parent', 'atc_prefixes', 'dosage_forms', 'is_active', 'sort_order')
    list_filter = ('is_active',)
    list_editable = ('is_active', 'sort_order')
    list_select_related = ('parent',)
    search_fields = ('name', 'slug')
    fieldsets = (
        (None, {'fields': ('name', 'slug', 'parent', 'is_active', 'sort_order')}),
        (_('Правило отбора товаров'), {
            'fields': ('atc_prefixes', 'name_keywords', 'dosage_forms', 'exclude_atc_prefixes'),
            'description': _("Товар входит в подборку, если он из категории подборки (или её потомков) и "
                             "(код АТХ начинается с одного из префиксов ИЛИ название содержит одно из слов) "
                             "И форма из списка И код АТХ не из исключений. Пустое поле правило не ограничивает."),
        }),
    )
    inlines = [CategoryCollectionTranslationInline]


class MedicineGroupTranslationInline(admin.StackedInline):
    model = MedicineGroupTranslation
    extra = 0
    fieldsets = (
        (None, {'fields': ('locale', 'name', 'active_ingredient', 'indications', 'usage_summary')}),
        CATEGORY_LANDING_SEO_FIELDSET,
    )
    verbose_name = _("Перевод")
    verbose_name_plural = _("Переводы")


@admin.register(MedicineGroup)
class MedicineGroupAdmin(admin.ModelAdmin):
    """Препараты: страница /drugs/<slug> с формами бренда, товары — по началу названия."""

    list_display = ('name', 'slug', 'name_prefixes', 'is_active', 'sort_order', 'updated_at')
    list_filter = ('is_active',)
    list_editable = ('is_active', 'sort_order')
    search_fields = ('name', 'slug', 'name_prefixes')
    fieldsets = (
        (None, {'fields': ('name', 'slug', 'is_active', 'sort_order')}),
        (_('Правило отбора форм'), {
            'fields': ('name_prefixes',),
            'description': _("Форма входит в препарат, если название медикамента начинается с бренда (или одного "
                             "из начал через запятую), а за ним пробел, запятая или скобка. Формы с отметкой «ввоз "
                             "ограничен» (вещества, запрещённые к ввозу в РФ и СНГ) на страницу не попадают."),
        }),
    )
    inlines = [MedicineGroupTranslationInline]


@admin.register(CategorySupplements)
class CategorySupplementsAdmin(BaseCategoryAdmin):
    required_category_type_slug = "supplements"
    fieldsets = BaseCategoryAdmin.fieldsets + (
        (_('Подсказка'), {'fields': (), 'description': _("Категории БАДов: витамины, минералы, протеин, омега и т.д.")}),
    )


@admin.register(CategoryMedicalEquipment)
class CategoryMedicalEquipmentAdmin(BaseCategoryAdmin):
    required_category_type_slug = "medical-equipment"
    fieldsets = BaseCategoryAdmin.fieldsets + (
        (_('Подсказка'), {'fields': (), 'description': _("Медтехника: тонометры, глюкометры, небулайзеры, ортезы, расходники.")}),
    )


@admin.register(CategoryTableware)
class CategoryTablewareAdmin(BaseCategoryAdmin):
    required_category_type_slug = "tableware"
    fieldsets = BaseCategoryAdmin.fieldsets + (
        (_('Подсказка'), {'fields': (), 'description': _("Посуда: кухонная, сервировка, хранение, медь, фарфор, стекло/керамика.")}),
    )


@admin.register(CategoryFurniture)
class CategoryFurnitureAdmin(BaseCategoryAdmin):
    required_category_type_slug = "furniture"
    fieldsets = BaseCategoryAdmin.fieldsets + (
        (_('Подсказка'), {'fields': (), 'description': _("Мебель: гостиная, спальня, офис, кухня/столовая.")}),
    )


@admin.register(CategoryAccessories)
class CategoryAccessoriesAdmin(BaseCategoryAdmin):
    required_category_type_slug = "accessories"
    fieldsets = BaseCategoryAdmin.fieldsets + (
        (_('Подсказка'), {'fields': (), 'description': _("Аксессуары общего назначения (ремни, брелоки и т.п.), подкатегории добавляются вручную.")}),
    )


@admin.register(CategoryJewelry)
class CategoryJewelryAdmin(BaseCategoryAdmin):
    required_category_type_slug = "jewelry"
    fieldsets = BaseCategoryAdmin.fieldsets + (
        (_('Подсказка'), {'fields': (), 'description': _("Украшения: кольца, цепочки, браслеты, серьги, подвески; есть женские/мужские.")}),
    )


@admin.register(CategoryUnderwear)
class CategoryUnderwearAdmin(BaseCategoryAdmin):
    required_category_type_slug = "underwear"
    fieldsets = BaseCategoryAdmin.fieldsets + (
        (_('Подсказка'), {'fields': (), 'description': _("Нижнее бельё: базовые и вариативные модели, подкатегории добавляются вручную.")}),
    )


@admin.register(CategoryHeadwear)
class CategoryHeadwearAdmin(BaseCategoryAdmin):
    required_category_type_slug = "headwear"
    fieldsets = BaseCategoryAdmin.fieldsets + (
        (_('Подсказка'), {'fields': (), 'description': _("Головные уборы: кепки, шапки, панамы и т.д.; подкатегории вручную.")}),
    )


@admin.register(CategoryServices)
class CategoryServicesAdmin(BaseCategoryAdmin):
    required_category_type_slug = "uslugi"
    fieldsets = BaseCategoryAdmin.fieldsets + (
        (_('Подсказка'), {'fields': (), 'description': _("Категории услуг: ремонт, консультации, диагностика и т.д. Сами услуги добавляются в разделе \"Услуги\".")}),
    )


@admin.register(CategoryPerfumery)
class CategoryPerfumeryAdmin(BaseCategoryAdmin):
    required_category_type_slug = "perfumery"
    fieldsets = BaseCategoryAdmin.fieldsets + (
        (_('Подсказка'), {'fields': (), 'description': _("Парфюмерия: женская, мужская, унисекс, нишевая; ароматы для дома; EDP, EDT.")}),
    )


@admin.register(CategoryIncense)
class CategoryIncenseAdmin(BaseCategoryAdmin):
    required_category_type_slug = "incense"


@admin.register(Brand)
class BrandAdmin(AdminMediaHelpTextMixin, admin.ModelAdmin):
    """Админка для брендов."""
    form = BrandAdminForm
    list_display = ('name', 'slug', 'primary_category_slug', 'margin_percent', 'show_on_homepage', 'homepage_priority', 'is_active', 'created_at')
    list_filter = ('is_active', 'show_on_homepage', 'exclude_from_marketplaces', 'primary_category_slug', 'created_at')
    search_fields = ('name', 'slug', 'description')
    ordering = ('-show_on_homepage', 'homepage_priority', 'name')
    prepopulated_fields = {'slug': ('name',)}
    inlines = [BrandTranslationInline]
    
    readonly_fields = ('card_media_preview',)
    fieldsets = (
        (None, {'fields': ('name', 'slug', 'description')}),
        (_('Media'), {
            'fields': ('logo', 'card_media', 'card_media_external_url', 'card_media_preview', 'website'),
            'description': _('Файл или внешняя ссылка (CDN/S3) для карточки бренда; ссылка приоритетнее файла.'),
        }),
        (_('Наценка товара'), {
            'fields': ('margin_percent',),
            'description': _(
                'Имеет приоритет над наценкой категории и накладывается поверх маржи валютной пары.'
            ),
        }),
        (_('Settings'), {'fields': ('is_active',)}),
        (_('Товарные площадки'), {
            'fields': ('exclude_from_marketplaces',),
            'description': _('Google Покупки, ВК, Яндекс. Включите, если товары бренда не должны попадать на площадки; уже попавшие в Google Merchant Center убираются там вручную.'),
        }),
        (_('Главная страница'), {
            'fields': ('show_on_homepage', 'homepage_priority'),
            'description': _('Включённые бренды показываются первыми в блоке популярных брендов. Меньший приоритет — выше позиция. Остальные места добираются автоматически.'),
        }),
        (_('Категория'), {
            'fields': ('primary_category_slug', 'category_slugs'),
            'description': _('Основная категория — для отображения. Категории бренда — отметьте чекбоксами все категории, в которых представлен бренд (Puma: одежда, обувь, спорт).'),
        }),
        (_('External'), {'fields': ('external_id', 'external_data')}),
    )

    def card_media_preview(self, obj):
        if obj and hasattr(obj, 'get_card_media_url'):
            return render_media_preview(obj.get_card_media_url())
        return _("Нет медиа")
    card_media_preview.short_description = _("Превью медиа")


class ProductImageInline(AdminMediaHelpTextMixin, admin.TabularInline):
    """Инлайн для изображений товара."""
    model = ProductImage
    extra = 1
    fields = ('image_file', 'image_url', 'video_file', 'video_url', 'alt_text', 'sort_order', 'is_main', 'image_preview')
    readonly_fields = ('image_preview',)
    formset = ProductImageInlineFormSet

    def image_preview(self, obj):
        if obj:
            image_url = resolve_media_url(obj, 'image_file', 'image_url')
            video_url = resolve_media_url(obj, 'video_file', 'video_url')
            return render_media_preview(image_url or video_url, max_width=120, max_height=60)
        return "-"
    image_preview.short_description = _("Превью")


class ShoeProductImageInline(AdminMediaHelpTextMixin, admin.TabularInline):
    """Инлайн для изображений обуви."""
    model = ShoeProductImage
    extra = 1
    fields = ('image_file', 'image_url', 'alt_text', 'sort_order', 'is_main', 'image_preview')
    readonly_fields = ('image_preview',)
    formset = ProductImageInlineFormSet

    def image_preview(self, obj):
        if obj:
            return render_media_preview(resolve_media_url(obj, 'image_file', 'image_url'), max_width=120, max_height=60)
        return "-"
    image_preview.short_description = _("Превью")


class ClothingProductImageInline(AdminMediaHelpTextMixin, admin.TabularInline):
    """Инлайн для изображений одежды."""
    model = ClothingProductImage
    extra = 1
    fields = ('image_file', 'image_url', 'alt_text', 'sort_order', 'is_main', 'image_preview')
    readonly_fields = ('image_preview',)
    formset = ProductImageInlineFormSet

    def image_preview(self, obj):
        if obj:
            return render_media_preview(resolve_media_url(obj, 'image_file', 'image_url'), max_width=120, max_height=60)
        return "-"
    image_preview.short_description = _("Превью")


class ElectronicsProductImageInline(AdminMediaHelpTextMixin, admin.TabularInline):
    """Инлайн для изображений электроники."""
    model = ElectronicsProductImage
    extra = 1
    fields = ('image_file', 'image_url', 'alt_text', 'sort_order', 'is_main', 'image_preview')
    readonly_fields = ('image_preview',)
    formset = ProductImageInlineFormSet

    def image_preview(self, obj):
        if obj:
            return render_media_preview(resolve_media_url(obj, 'image_file', 'image_url'), max_width=120, max_height=60)
        return "-"
    image_preview.short_description = _("Превью")


class ClothingVariantImageInline(AdminMediaHelpTextMixin, admin.TabularInline):
    """Инлайн для изображений варианта одежды."""
    model = ClothingVariantImage
    extra = 1
    fields = ('image_file', 'image_url', 'alt_text', 'sort_order', 'is_main', 'image_preview')
    readonly_fields = ('image_preview',)
    formset = VariantImageInlineFormSet

    def image_preview(self, obj):
        if obj:
            return render_media_preview(resolve_media_url(obj, 'image_file', 'image_url'), max_width=120, max_height=60)
        return "-"
    image_preview.short_description = _("Превью")


class ShoeVariantImageInline(AdminMediaHelpTextMixin, admin.TabularInline):
    """Инлайн для изображений варианта обуви."""
    model = ShoeVariantImage
    extra = 1
    fields = ('image_file', 'image_url', 'alt_text', 'sort_order', 'is_main', 'image_preview')
    readonly_fields = ('image_preview',)
    formset = VariantImageInlineFormSet

    def image_preview(self, obj):
        if obj:
            return render_media_preview(resolve_media_url(obj, 'image_file', 'image_url'), max_width=120, max_height=60)
        return "-"
    image_preview.short_description = _("Превью")

# RunAIActionMixin and get_ai_status are now imported from .admin_base


class BaseProductAdmin(MainMediaPreviewAdminMixin, MainPhotoGalleryAdminMixin, AdminMediaHelpTextMixin, RunAIActionMixin, admin.ModelAdmin):
    """Базовый админ для товаров (используется прокси)."""
    form = ProductForm
    list_display = (
        'name', 'slug', 'get_ai_status', 'product_type', 'category', 'brand', 'gender', 'price', 'currency',
        'availability_status', 'is_active', 'created_at'
    )
    list_filter = (
        AIStatusFilter,
        'product_type', 'availability_status', 'country_of_origin',
        'is_active', 'is_new', 'is_featured', 'is_available', 'category', 'brand', 'gender', 'currency', 'created_at'
    )
    search_fields = (
        'name', 'slug', 'description',
        'sku', 'barcode', 'gtin', 'mpn', 'meta_title', 'external_id'
    )
    ordering = ('-created_at',)
    prepopulated_fields = {'slug': ('name',)}
    readonly_fields = ('last_synced_at', 'slug_preview', 'main_media_preview')
    autocomplete_fields = ('category', 'brand')
    
    fieldsets = (
        ('Спец. данные', {
            'fields': (
                'is_active', 'is_featured',
            )
        }),
        (_('Основное'), {
            'fields': (
                'name', 'slug', 'slug_preview',
                'description'
            )
        }),
        (_('Категоризация'), {
            'fields': ('product_type', 'category', 'brand', 'gender'),
            'description': PRODUCT_CATEGORY_HELP,
        }),
        (_('Цены и наличие'), {
            'fields': (
                'price', 'currency', 'old_price',
                'availability_status', 'is_available', 'stock_quantity',
                'min_order_quantity', 'pack_quantity'
            )
        }),
        (_('Логистика'), {
            'fields': (
                'gtin', 'mpn', 'weight_value', 'weight_unit', 'length',
                'width', 'height', 'dimensions_unit', 'country_of_origin'
            )
        }),
        (_('SEO (fallback / EN)'), {
            'fields': (
                'meta_title', 'meta_description', 'meta_keywords',
                'og_title', 'og_description', 'og_image_url'
            ),
            'description': _(
                "Общие fallback/англоязычные SEO-поля. Локализованные SEO редактируются в переводах товара."
            )
        }),
        (_('Медиа'), {
            'fields': ('main_image', 'main_image_file', 'video_url', 'main_video_file', 'main_media_preview'),
            'description': _('Основное медиа товара. Можно использовать внешний URL или загруженный файл.'),
        }),
        (_('Мета'), {'fields': ('sku', 'barcode')}),
        (_('Внешние данные'), {'fields': ('external_id', 'external_url', 'external_data')}),
        (_('Синхронизация'), {'fields': ('last_synced_at',)}),
    )
    
    inlines = [ProductTranslationInline, ProductImageInline, ProductAttributeValueInline]

    def save_formset(self, request, form, formset, change):
        """Правки дополнительных фото переносятся в галерею карточки раздела — её читает страница товара."""
        if formset.model is not ProductImage:
            return super().save_formset(request, form, formset, change)
        from .domain_sync import base_gallery_snapshot, sync_base_gallery_to_domain

        before = base_gallery_snapshot(form.instance)
        super().save_formset(request, form, formset, change)
        if sync_base_gallery_to_domain(form.instance, before) == "variants":
            self.message_user(
                request,
                _(
                    "Дополнительные фото на страницу товара не перенесены: у этого товара фото "
                    "хранятся у цветов (вариантов). Меняйте их в карточке раздела."
                ),
                level=messages.WARNING,
            )

    def slug_preview(self, obj):
        """Предпросмотр slug."""
        if obj:
            return format_html('<code>{}</code>', obj.slug)
        return "-"
    slug_preview.short_description = _("Slug (предпросмотр)")

    def main_media_preview(self, obj):
        if not obj:
            return _("Нет медиа")
        image_url = resolve_media_url(obj, 'main_image_file', 'main_image')
        video_url = resolve_media_url(obj, 'main_video_file', 'video_url')
        return main_media_preview_html(obj, image_url or video_url)
    main_media_preview.short_description = _("Превью медиа")


class CategoryTypeFilterMixin:
    category_type_slug: str | None = None

    def get_category_queryset(self):
        if not self.category_type_slug:
            return None
        from .models import Category
        normalized = self.category_type_slug.replace('_', '-')
        return Category.objects.filter(
            category_type__slug=normalized,
            is_active=True,
        ).order_by('sort_order', 'name')

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'category':
            qs = self.get_category_queryset()
            if qs is not None:
                kwargs['queryset'] = qs
                kwargs['help_text'] = PRODUCT_CATEGORY_HELP
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class CategoryFieldFilterMixin:
    category_field_name: str | None = None

    def get_category_queryset(self):
        if not self.category_field_name:
            return None
        from .models import Category
        field = self.category_field_name
        field_not_empty = Q(**{f"{field}__isnull": False}) & ~Q(**{field: ""})
        parent_field_not_empty = Q(parent__isnull=False) & Q(**{f"parent__{field}__isnull": False}) & ~Q(**{f"parent__{field}": ""})
        return Category.objects.filter(
            field_not_empty | parent_field_not_empty,
            is_active=True,
        ).order_by('sort_order', 'name')

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'category':
            qs = self.get_category_queryset()
            if qs is not None:
                kwargs['queryset'] = qs
                kwargs['help_text'] = PRODUCT_CATEGORY_HELP
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class BaseProductProxyAdmin(CategoryTypeFilterMixin, BaseProductAdmin):
    """Фильтрует по фиксированному product_type и скрывает поле типа."""
    required_product_type: str | None = None
    exclude = ('product_type',)
    autocomplete_fields = ('brand',)  # убираем category из autocomplete, чтобы избежать admin.E039
    inlines = [ProductTranslationInline, ProductImageInline, ProductAttributeValueInline]

    def get_category_queryset(self):
        if not self.required_product_type:
            return None
        from .models import Category
        normalized = self.required_product_type.replace('_', '-')
        return Category.objects.filter(
            category_type__slug=normalized,
            is_active=True,
        ).order_by('sort_order', 'name')

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if self.required_product_type:
            qs = qs.filter(product_type=self.required_product_type)
        return qs

    def save_model(self, request, obj, form, change):
        if self.required_product_type:
            obj.product_type = self.required_product_type
        super().save_model(request, obj, form, change)

    def get_fieldsets(self, request, obj=None):
        fieldsets = list(super().get_fieldsets(request, obj))
        new_fieldsets = []
        for title, opts in fieldsets:
            fields = list(opts.get('fields', ()))
            if 'product_type' in fields:
                fields = [f for f in fields if f != 'product_type']
            new_fieldsets.append((title, {**opts, 'fields': tuple(fields)}))
        return new_fieldsets


class SoldOutAtSourceFilter(SimpleListFilter):
    """Список по ссылке из ночного отчёта: то же число, что в Telegram (docs/NIGHTLY_STOCK_CHECK.md)."""

    title = _("Ночная сверка")
    parameter_name = "sold_out"

    def lookups(self, request, model_admin):
        return (("nightly", _("Закончились у продавца")),)

    def queryset(self, request, queryset):
        if self.value() == "nightly":
            from apps.catalog.services.nightly_stock_check import sold_out_products

            return queryset.filter(pk__in=sold_out_products().values("pk"))
        return queryset


@admin.register(Product)
class ProductAdmin(BaseProductAdmin):
    """Базовые товары (Product). Все типы; здесь же можно удалить «осиротевшие» записи (например после удаления книги)."""
    list_filter = (SoldOutAtSourceFilter,) + BaseProductAdmin.list_filter


def _source_offer_stale_cutoff():
    try:
        stale_seconds = int(
            getattr(settings, "SOURCE_OFFER_BACKGROUND_STALE_SECONDS", 900)
        )
    except (TypeError, ValueError):
        stale_seconds = 900
    stale_seconds = max(60, min(stale_seconds, 86400))
    return timezone.now() - timedelta(seconds=stale_seconds)


class SourceOfferFreshnessFilter(SimpleListFilter):
    title = _("Актуальность проверки")
    parameter_name = "source_freshness"

    def lookups(self, request, model_admin):
        return (
            ("fresh", _("Актуальные")),
            ("stale", _("Устаревшие")),
            ("never", _("Не проверялись")),
        )

    def queryset(self, request, queryset):
        if self.value() == "fresh":
            return queryset.filter(last_checked_at__gt=_source_offer_stale_cutoff())
        if self.value() == "stale":
            return queryset.filter(last_checked_at__lte=_source_offer_stale_cutoff())
        if self.value() == "never":
            return queryset.filter(last_checked_at__isnull=True)
        return queryset


@admin.register(ProductSourceOffer)
class ProductSourceOfferAdmin(admin.ModelAdmin):
    """Read-only диагностика supplier offer; данные меняет только parser/service layer."""

    list_display = (
        "product",
        "parser_key",
        "source_domain",
        "availability_status",
        "stock_precision",
        "stock_quantity",
        "source_price",
        "source_currency",
        "priority",
        "freshness_status",
        "consecutive_failures",
        "last_error_code",
        "circuit_open",
        "last_checked_at",
        "is_active",
    )
    list_filter = (
        "parser_key",
        "source_domain",
        "availability_status",
        "stock_precision",
        SourceOfferFreshnessFilter,
        "is_active",
    )
    search_fields = (
        "product__name",
        "product__slug",
        "external_product_id",
        "external_sku",
        "variant_key",
        "size_key",
        "canonical_url",
    )
    ordering = ("-updated_at",)
    list_select_related = ("product",)
    list_per_page = 50
    readonly_fields = tuple(field.name for field in ProductSourceOffer._meta.fields)

    @admin.display(description=_("Актуальность"), ordering="last_checked_at")
    def freshness_status(self, obj):
        if obj.last_checked_at is None:
            return _("Не проверялось")
        if obj.last_checked_at <= _source_offer_stale_cutoff():
            return _("Устарело")
        return _("Актуально")

    @admin.display(boolean=True, description=_("Circuit открыт"))
    def circuit_open(self, obj):
        from apps.catalog.services.source_offer_verification import (
            SourceOfferVerificationService,
        )

        return SourceOfferVerificationService().circuit_is_open(obj.parser_key)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ProductMarketCheck)
class ProductMarketCheckAdmin(admin.ModelAdmin):
    """Read-only operational view of user-demand market observations."""

    list_display = (
        "product",
        "source",
        "status",
        "observed_price",
        "observed_currency",
        "analog_count",
        "request_count",
        "last_success_at",
        "error_code",
        "requested_at",
    )
    list_filter = ("source", "status", "observed_currency")
    search_fields = ("product__name", "product__slug", "source_url", "task_id")
    ordering = ("-requested_at",)
    list_select_related = ("product",)
    list_per_page = 50
    readonly_fields = tuple(field.name for field in ProductMarketCheck._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False






@admin.register(ProductImage)
class ProductImageAdmin(AdminMediaHelpTextMixin, admin.ModelAdmin):
    """Админка для изображений товаров."""
    autocomplete_fields = ('product',)
    list_display = (
        'product',
        'image_url',
        'video_url',
        'alt_text',
        'sort_order',
        'is_main',
        'image_preview',
        'created_at'
    )
    list_filter = ('is_main', 'sort_order', 'created_at')
    search_fields = ('product__name', 'alt_text')
    ordering = ('product', 'sort_order')
    readonly_fields = ('image_preview',)
    fields = (
        'product',
        'image_file',
        'image_url',
        'video_file',
        'video_url',
        'alt_text',
        'sort_order',
        'is_main',
        'image_preview',
        'created_at',
    )

    def image_preview(self, obj):
        if obj:
            image_url = resolve_media_url(obj, 'image_file', 'image_url')
            video_url = resolve_media_url(obj, 'video_file', 'video_url')
            return render_media_preview(image_url or video_url, max_width=120, max_height=60)
        return "-"
    image_preview.short_description = _("Превью")
@admin.register(PriceHistory)
class PriceHistoryAdmin(admin.ModelAdmin):
    """Админка для истории цен."""
    autocomplete_fields = ('product',)
    list_display = ('product', 'price', 'currency', 'source', 'recorded_at')
    list_filter = ('currency', 'source', 'recorded_at')
    search_fields = ('product__name',)
    ordering = ('-recorded_at',)
    readonly_fields = ('recorded_at',)


@admin.register(Favorite)
class FavoriteAdmin(admin.ModelAdmin):
    """Админка для избранного."""
    list_display = ('user', 'get_product_name', 'content_type', 'session_key', 'created_at')
    list_filter = ('content_type', 'created_at')
    search_fields = ('user__email', 'session_key')
    ordering = ('-created_at',)
    readonly_fields = ('created_at', 'get_product_name')
    raw_id_fields = ('user',)
    
    def get_product_name(self, obj):
        """Получить название товара."""
        if obj.product:
            return getattr(obj.product, 'name', 'Unknown')
        return 'N/A'
    get_product_name.short_description = _("Товар")


# ============================================================================
# АДМИНКА ДЛЯ ОДЕЖДЫ, ОБУВИ И ЭЛЕКТРОНИКИ
# ============================================================================

@admin.register(CategoryClothing)
class ClothingCategoryAdmin(CategoryProductCountAdminMixin, admin.ModelAdmin):
    """Админка для категорий одежды."""
    form = CategoryFormCatalogHints
    list_display = ('name', 'slug', 'category_type', 'level_display', 'clothing_type', 'parent', 'products_count_display', 'is_active', 'sort_order', 'created_at')
    list_filter = (
        'is_active',
        CategoryLevelFilter,
        CategoryRootFilter,
        'clothing_type',
        ('parent', admin.RelatedOnlyFieldListFilter),
        'created_at',
    )
    search_fields = ('name', 'slug', 'description')
    ordering = ('sort_order', 'name')
    prepopulated_fields = {'slug': ('name',)}
    autocomplete_fields = ('category_type',)
    inlines = [CategoryTranslationInline]
    
    fieldsets = (
        (None, {
            'fields': ('name', 'slug', 'description'),
            'description': _('Название: L1 — Одежда, L2 — Пальто, L3 — Пальто женское. Slug генерируется из названия.'),
        }),
        (_('Тип категории'), {
            'fields': ('category_type',),
            'description': _('Выберите тип "Одежда". Исламская одежда — отдельная категория.'),
        }),
        (_('Clothing'), {'fields': ('clothing_type',)}),
        (_('Иерархия (L1/L2/L3)'), {
            'fields': ('parent',),
            'description': CATEGORY_HIERARCHY_DESCRIPTION,
        }),
        (_('Settings'), {'fields': ('is_active', 'sort_order')}),
        (_('External'), {'fields': ('external_id', 'external_data')}),
        (_('SEO'), {
            'fields': ('meta_title', 'meta_description', 'meta_keywords', 'og_title', 'og_description', 'og_image_url'),
            'classes': ('collapse',),
            'description': _('SEO-поля для поисковой оптимизации категории.'),
        }),
    )
    list_select_related = ('category_type', 'parent', 'parent__parent')

    def level_display(self, obj):
        return _category_level_display(obj)
    level_display.short_description = _("Уровень")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'parent':
            from .models import Category
            kwargs['queryset'] = Category.objects.filter(
                category_type__slug='clothing',
                is_active=True,
            ).order_by('sort_order', 'name')
            kwargs['help_text'] = CATEGORY_PARENT_HELP
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_queryset(self, request):
        """Показываем категории одежды (clothing) и подкатегории. Исламская одежда — отдельный тип."""
        return super().get_queryset(request).filter(category_type__slug='clothing')


class ClothingVariantInline(admin.TabularInline):
    """Инлайн для вариантов одежды (основные поля)."""
    model = ClothingVariant
    extra = 0
    fields = ('name', 'name_en', 'slug', 'color', 'price', 'currency', 'main_image', 'main_image_file', 'is_active', 'sort_order')
    readonly_fields = ('slug',)
    show_change_link = True


class ClothingVariantSizeInline(admin.TabularInline):
    """Инлайн размеров варианта одежды."""
    model = ClothingVariantSize
    extra = 0
    fields = ('size', 'is_available', 'stock_quantity', 'sort_order')
    ordering = ('sort_order', 'size')


class ClothingProductSizeInline(admin.TabularInline):
    model = ClothingProductSize
    extra = 0
    fields = ('size', 'is_available', 'stock_quantity', 'sort_order')
    ordering = ('sort_order', 'size')


@admin.register(ClothingVariant)
class ClothingVariantAdmin(MainMediaPreviewAdminMixin, AdminMediaHelpTextMixin, VariantAIAdminMixin, admin.ModelAdmin):
    """Отдельная админка варианта одежды (для картинок)."""
    variant_activation_action_names = ("activate_variants", "deactivate_variants")
    list_display = (
        'name',
        'product',
        'color',
        'price',
        'currency',
        'price_source',
        'effective_base',
        'rub_price_with_margin',
        'usd_price_with_margin',
        'kzt_price_with_margin',
        'eur_price_with_margin',
        'try_price_with_margin',
        'is_active',
        'sort_order',
        'created_at',
    )
    list_filter = ('is_active', 'color', 'currency', 'created_at')
    search_fields = ('name', 'product__name', 'slug', 'color', 'sku', 'barcode', 'gtin', 'mpn')
    ordering = ('product', 'sort_order', '-created_at')
    readonly_fields = ('slug', 'main_media_preview')
    actions = [activate_variants, deactivate_variants]
    fieldsets = (
        (None, {'fields': ('product', 'name', 'name_en', 'slug')}),
        (_('Характеристики'), {
            'fields': ('color',),
            'description': _("Размеры задайте в таблице размеров ниже.")
        }),
        (_('Цены и наличие'), {'fields': ('price', 'currency', 'old_price')}),
        (_('Медиа'), {
            'fields': ('main_image', 'main_image_file', 'main_media_preview'),
            'description': _("Можно использовать внешний URL или загруженный файл."),
        }),
        (_('Идентификаторы'), {'fields': ('sku', 'barcode', 'gtin', 'mpn')}),
        (_('Внешние данные'), {'fields': ('external_id', 'external_url', 'external_data')}),
        (_('Статус'), {'fields': ('is_active', 'sort_order')}),
    )
    inlines = [ClothingVariantSizeInline, ClothingVariantImageInline]

    def _get_effective_price_currency(self, obj):
        if obj.price is not None:
            return obj.price, (obj.currency or obj.product.currency or 'RUB').upper(), 'variant'
        return obj.product.price, (obj.product.currency or 'RUB').upper(), 'base'

    def price_source(self, obj):
        _, _, source = self._get_effective_price_currency(obj)
        return source
    price_source.short_description = _('Источник')

    def effective_base(self, obj):
        price, currency, _ = self._get_effective_price_currency(obj)
        if price is None:
            return '-'
        return f"{price} {currency}"
    effective_base.short_description = _('База')

    def _converted_with_margin(self, obj, target_currency: str):
        price, currency, _ = self._get_effective_price_currency(obj)
        if price is None:
            return None
        from .utils.currency_converter import currency_converter
        try:
            results = currency_converter.convert_to_multiple_currencies(
                Decimal(price),
                currency,
                [target_currency],
                apply_margin=True,
            )
            data = results.get(target_currency)
            if not data:
                return None
            from .utils.product_markup import apply_product_markup
            return apply_product_markup(data.get('price_with_margin'), obj.product, price, currency)
        except Exception:
            return None

    def rub_price_with_margin(self, obj):
        val = self._converted_with_margin(obj, 'RUB')
        return '-' if val is None else val
    rub_price_with_margin.short_description = _('RUB*')

    def usd_price_with_margin(self, obj):
        val = self._converted_with_margin(obj, 'USD')
        return '-' if val is None else val
    usd_price_with_margin.short_description = _('USD*')

    def kzt_price_with_margin(self, obj):
        val = self._converted_with_margin(obj, 'KZT')
        return '-' if val is None else val
    kzt_price_with_margin.short_description = _('KZT*')

    def eur_price_with_margin(self, obj):
        val = self._converted_with_margin(obj, 'EUR')
        return '-' if val is None else val
    eur_price_with_margin.short_description = _('EUR*')

    def try_price_with_margin(self, obj):
        val = self._converted_with_margin(obj, 'TRY')
        return '-' if val is None else val
    try_price_with_margin.short_description = _('TRY*')

    def main_media_preview(self, obj):
        if not obj:
            return _("Нет медиа")
        return main_media_preview_html(obj, resolve_media_url(obj, 'main_image_file', 'main_image'))


def _product_category_path(obj):
    """Путь категории для отображения в списке товаров: L1 › L2 › L3."""
    if obj.category:
        return obj.category.get_breadcrumb_path()
    return "—"


@admin.register(ClothingProduct)
class ClothingProductAdmin(MainMediaPreviewAdminMixin, AdminMediaHelpTextMixin, CategoryFieldFilterMixin, ShadowProductCleanupAdminMixin, RunAIActionMixin, admin.ModelAdmin):
    ai_logs_prefetch_path = "base_product__ai_logs"
    """Админка для товаров одежды."""
    category_field_name = "clothing_type"

    def get_category_queryset(self):
        """Показываем все категории одежды (L1, L2, L3) для выбора при привязке товара."""
        from .models import Category
        return Category.objects.filter(
            category_type__slug='clothing',
            is_active=True,
        ).order_by('sort_order', 'name')

    def category_path(self, obj):
        return _product_category_path(obj)
    category_path.short_description = _("Категория")

    list_display = ('name', 'slug', 'get_ai_status', 'category_path', 'brand', 'gender', 'price', 'currency', 'is_active', 'created_at')
    list_filter = (AIStatusFilter, 'is_active', 'is_new', 'is_featured', 'category', 'brand', 'gender', 'currency', 'created_at')
    list_select_related = ('category', 'category__parent', 'category__parent__parent', 'category__parent__parent__parent')
    search_fields = ('name', 'slug', 'description')
    ordering = ('-created_at',)
    prepopulated_fields = {'slug': ('name',)}
    exclude = ('size', 'color')
    readonly_fields = ('variant_prices_overview', 'variant_prices_converted_overview', 'main_media_preview')
    
    fieldsets = (
        (None, {'fields': ('name', 'slug', 'description')}),
        (_('Categorization'), {
            'fields': ('category', 'brand', 'gender'),
            'description': PRODUCT_CATEGORY_HELP,
        }),
        (_('Pricing'), {'fields': ('price', 'currency', 'old_price', 'variant_prices_overview', 'variant_prices_converted_overview')}),
        (_('Availability'), {'fields': ('is_available', 'stock_quantity')}),
        (_('SEO (fallback / EN)'), {
            'fields': (
                'meta_title', 'meta_description', 'meta_keywords',
                'og_title', 'og_description', 'og_image_url'
            ),
            'description': _("Общие fallback/англоязычные SEO-поля. Локализованные SEO редактируются в переводах товара.")
        }),
        (_('Media'), {
            'fields': ('main_image', 'main_image_file', 'main_media_preview'),
            'description': _("Основное медиа товара. Можно использовать внешний URL или загруженный файл."),
        }),
        (_('Settings'), {'fields': ('is_active', 'is_new', 'is_featured')}),
        (_('External'), {'fields': ('external_id', 'external_url', 'external_data')}),
    )
    inlines = [ClothingProductTranslationInline, ClothingProductSizeInline, ClothingVariantInline, ClothingProductImageInline, ProductAttributeValueInline]

    def variant_prices_overview(self, obj):
        if not obj or not obj.pk:
            return "-"
        variants = obj.variants.filter(is_active=True).order_by('sort_order', 'id')
        if not variants.exists():
            return "-"
        base_price = obj.price
        base_currency = obj.currency
        rows = []
        for v in variants:
            effective_price = v.price if v.price is not None else base_price
            effective_currency = (v.currency or base_currency) if v.price is not None else base_currency
            price_str = '-' if effective_price is None else f"{effective_price} {effective_currency}"
            rows.append((v.color or '-', v.slug, price_str, 'variant' if v.price is not None else 'base'))
        header = format_html(
            '<table style="width:100%; border-collapse:collapse;">'
            '<thead>'
            '<tr>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Цвет</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Slug</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Цена</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Источник</th>'
            '</tr>'
            '</thead><tbody>'
        )
        body = format_html(
            '{}',
            format_html_join(
                '',
                '<tr>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;"><code>{}</code></td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '</tr>',
                ((c, s, p, src) for (c, s, p, src) in rows),
            )
        )
        footer = format_html('</tbody></table>')
        return format_html('{}{}{}', header, body, footer)

    variant_prices_overview.short_description = _('Цены вариантов')

    def variant_prices_converted_overview(self, obj):
        if not obj or not obj.pk:
            return "-"
        variants = obj.variants.filter(is_active=True).order_by('sort_order', 'id')
        if not variants.exists():
            return "-"

        from .utils.currency_converter import currency_converter

        base_price = obj.price
        base_currency = (obj.currency or 'RUB').upper()
        targets = ['RUB', 'USD', 'KZT', 'EUR', 'TRY']

        rows = []
        for v in variants[:25]:
            effective_price = v.price if v.price is not None else base_price
            effective_currency = (v.currency or base_currency).upper() if v.price is not None else base_currency
            if effective_price is None:
                continue
            try:
                results = currency_converter.convert_to_multiple_currencies(
                    Decimal(effective_price),
                    effective_currency,
                    targets,
                    apply_margin=True,
                )
            except Exception:
                results = {}

            def fmt(cur: str) -> str:
                data = results.get(cur)
                if not data:
                    return '-'
                from .utils.product_markup import apply_product_markup
                value = apply_product_markup(
                    data.get('price_with_margin'), obj, effective_price, effective_currency
                )
                return str(value if value is not None else '-')

            rows.append(
                (
                    v.color or '-',
                    v.slug,
                    f"{effective_price} {effective_currency}",
                    fmt('RUB'),
                    fmt('USD'),
                    fmt('KZT'),
                    fmt('EUR'),
                    fmt('TRY'),
                    'variant' if v.price is not None else 'base',
                )
            )

        if not rows:
            return "-"

        header = format_html(
            '<table style="width:100%; border-collapse:collapse;">'
            '<thead>'
            '<tr>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Цвет</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Slug</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">База</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">RUB*</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">USD*</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">KZT*</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">EUR*</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">TRY*</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Источник</th>'
            '</tr>'
            '</thead><tbody>'
        )
        body = format_html(
            '{}',
            format_html_join(
                '',
                '<tr>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;"><code>{}</code></td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '</tr>',
                ((c, s, base, rub, usd, kzt, eur, tr, src) for (c, s, base, rub, usd, kzt, eur, tr, src) in rows),
            )
        )
        footer = format_html('</tbody></table>')
        return format_html('{}{}{}', header, body, footer)

    variant_prices_converted_overview.short_description = _('Цены вариантов (конвертация)')


@admin.register(CategoryShoes)
class ShoeCategoryAdmin(CategoryProductCountAdminMixin, admin.ModelAdmin):
    """Админка для категорий обуви."""
    form = CategoryFormCatalogHints
    list_display = ('name', 'slug', 'level_display', 'parent', 'products_count_display', 'is_active', 'sort_order', 'created_at')
    list_filter = (
        'is_active',
        CategoryLevelFilter,
        CategoryRootFilter,
        ('parent', admin.RelatedOnlyFieldListFilter),
        'created_at',
    )
    search_fields = ('name', 'slug', 'description')
    ordering = ('sort_order', 'name')
    prepopulated_fields = {'slug': ('name',)}
    inlines = [CategoryTranslationInline]
    
    fieldsets = (
        (None, {
            'fields': ('name', 'slug', 'description'),
            'description': _('Название: L1 — Одежда, L2 — Пальто, L3 — Пальто женское. Slug генерируется из названия.'),
        }),
        (_('Иерархия (L1/L2/L3)'), {
            'fields': ('parent',),
            'description': CATEGORY_HIERARCHY_DESCRIPTION,
        }),
        (_('Settings'), {'fields': ('is_active', 'sort_order')}),
        (_('External'), {'fields': ('external_id', 'external_data')}),
        (_('SEO'), {
            'fields': ('meta_title', 'meta_description', 'meta_keywords', 'og_title', 'og_description', 'og_image_url'),
            'classes': ('collapse',),
            'description': _('SEO-поля для поисковой оптимизации категории.'),
        }),
        (_('Подсказка'), {
            'fields': (),
            'description': _(
                "Древо обуви предзаполнено: верхний уровень — Женская/Мужская/Унисекс/Детская обувь; "
                "под ними — Кроссовки, Ботинки, Сандалии, Туфли, Домашняя обувь. "
                "При необходимости добавляйте новые типы или меняйте сортировку."
            )
        }),
    )
    list_select_related = ('parent', 'parent__parent')

    def level_display(self, obj):
        return _category_level_display(obj)
    level_display.short_description = _("Уровень")

    def get_queryset(self, request):
        """Показываем все категории обуви (shoes) — корневые и подкатегории."""
        return super().get_queryset(request).filter(category_type__slug='shoes')

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'parent':
            # Показываем все категории обуви (L1, L2) для выбора родителя — можно создать L3
            kwargs['queryset'] = Category.objects.filter(
                category_type__slug='shoes',
                is_active=True,
            ).order_by('sort_order', 'name')
            kwargs['help_text'] = CATEGORY_PARENT_HELP
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class ShoeVariantInline(admin.TabularInline):
    """Инлайн для вариантов обуви (основные поля)."""
    model = ShoeVariant
    extra = 0
    fields = (
        'name', 'name_en', 'slug',
        'color',
        'price', 'currency',
        'main_image',
        'main_image_file',
        'is_active', 'sort_order',
    )
    readonly_fields = ('slug',)
    show_change_link = True


class ShoeProductSizeInline(admin.TabularInline):
    model = ShoeProductSize
    extra = 0
    fields = ('size', 'is_available', 'stock_quantity', 'sort_order')
    ordering = ('sort_order', 'size')


class ShoeVariantSizeInline(admin.TabularInline):
    """Инлайн размеров варианта обуви."""
    model = ShoeVariantSize
    extra = 0
    fields = ('size', 'is_available', 'stock_quantity', 'sort_order')
    ordering = ('sort_order', 'size')


@admin.register(ShoeVariant)
class ShoeVariantAdmin(MainMediaPreviewAdminMixin, AdminMediaHelpTextMixin, VariantAIAdminMixin, admin.ModelAdmin):
    """Отдельная админка варианта обуви (для картинок)."""
    variant_activation_action_names = ("activate_variants", "deactivate_variants")
    list_display = (
        'name',
        'product',
        'color',
        'price',
        'currency',
        'price_source',
        'effective_base',
        'rub_price_with_margin',
        'usd_price_with_margin',
        'kzt_price_with_margin',
        'eur_price_with_margin',
        'try_price_with_margin',
        'is_active',
        'sort_order',
        'created_at',
    )
    list_filter = ('is_active', 'color', 'currency', 'created_at')
    search_fields = ('name', 'product__name', 'slug', 'color', 'sku', 'barcode', 'gtin', 'mpn')
    ordering = ('product', 'sort_order', '-created_at')
    readonly_fields = ('slug', 'main_media_preview')
    actions = [activate_variants, deactivate_variants]
    fieldsets = (
        (None, {'fields': ('product', 'name', 'name_en', 'slug')}),
        (_('Характеристики'), {
            'fields': ('color',),
            'description': _("Размеры задайте в таблице размеров ниже.")
        }),
        (_('Цены и наличие'), {'fields': ('price', 'currency', 'old_price')}),
        (_('Медиа'), {
            'fields': ('main_image', 'main_image_file', 'main_media_preview'),
            'description': _("Можно использовать внешний URL или загруженный файл."),
        }),
        (_('Идентификаторы'), {'fields': ('sku', 'barcode', 'gtin', 'mpn')}),
        (_('Внешние данные'), {'fields': ('external_id', 'external_url', 'external_data')}),
        (_('Статус'), {'fields': ('is_active', 'sort_order')}),
    )
    inlines = [ShoeVariantSizeInline, ShoeVariantImageInline]

    def _get_effective_price_currency(self, obj):
        if obj.price is not None:
            return obj.price, (obj.currency or obj.product.currency or 'RUB').upper(), 'variant'
        return obj.product.price, (obj.product.currency or 'RUB').upper(), 'base'

    def price_source(self, obj):
        _, _, source = self._get_effective_price_currency(obj)
        return source
    price_source.short_description = _('Источник')

    def effective_base(self, obj):
        price, currency, _ = self._get_effective_price_currency(obj)
        if price is None:
            return '-'
        return f"{price} {currency}"
    effective_base.short_description = _('База')

    def _converted_with_margin(self, obj, target_currency: str):
        price, currency, _ = self._get_effective_price_currency(obj)
        if price is None:
            return None
        from .utils.currency_converter import currency_converter
        try:
            results = currency_converter.convert_to_multiple_currencies(
                Decimal(price),
                currency,
                [target_currency],
                apply_margin=True,
            )
            data = results.get(target_currency)
            if not data:
                return None
            from .utils.product_markup import apply_product_markup
            return apply_product_markup(data.get('price_with_margin'), obj.product, price, currency)
        except Exception:
            return None

    def rub_price_with_margin(self, obj):
        val = self._converted_with_margin(obj, 'RUB')
        return '-' if val is None else val
    rub_price_with_margin.short_description = _('RUB*')

    def usd_price_with_margin(self, obj):
        val = self._converted_with_margin(obj, 'USD')
        return '-' if val is None else val
    usd_price_with_margin.short_description = _('USD*')

    def kzt_price_with_margin(self, obj):
        val = self._converted_with_margin(obj, 'KZT')
        return '-' if val is None else val
    kzt_price_with_margin.short_description = _('KZT*')

    def eur_price_with_margin(self, obj):
        val = self._converted_with_margin(obj, 'EUR')
        return '-' if val is None else val
    eur_price_with_margin.short_description = _('EUR*')

    def try_price_with_margin(self, obj):
        val = self._converted_with_margin(obj, 'TRY')
        return '-' if val is None else val
    try_price_with_margin.short_description = _('TRY*')

    def main_media_preview(self, obj):
        if not obj:
            return _("Нет медиа")
        return main_media_preview_html(obj, resolve_media_url(obj, 'main_image_file', 'main_image'))


def shoe_product_changelist_canonical_queryset(queryset):
    """
    Список «основных» карточек обуви (как ожидает контент):

    1) Исключаем теневые родители, совпадающие с публичным API (см. ShoeProductViewSet).
    2) Исключаем лишние ShoeProduct без единого ShoeVariant, если уже есть другой
       товар с тем же name+brand и с хотя бы одним вариантом (типичный мусор импорта:
       отдельная «карточка» на цвет вместо ShoeVariant).
    """
    qs = queryset.exclude(
        Q(external_data__has_key='source_variant_id')
        | Q(external_data__has_key='source_variant_slug')
    )
    sibling_with_variants = (
        ShoeProduct.objects.filter(
            name=OuterRef('name'),
            brand_id=OuterRef('brand_id'),
        )
        .exclude(pk=OuterRef('pk'))
        .annotate(_svc=Count('variants'))
        .filter(_svc__gt=0)
    )
    return qs.annotate(
        _admin_variant_count=Count('variants'),
        _admin_orphan_duplicate=Exists(sibling_with_variants),
    ).exclude(
        _admin_variant_count=0,
        _admin_orphan_duplicate=True,
    )


class ShoeProductListScopeFilter(SimpleListFilter):
    """Показать все строки ShoeProduct, включая ошибочно созданные дубли-родители."""

    title = _('Объём списка')
    parameter_name = 'shoe_list_scope'

    def lookups(self, request, model_admin):
        return (('all', _('Все записи (включая пустые дубли и теневые)')),)

    def queryset(self, request, queryset):
        return queryset


@admin.register(ShoeProduct)
class ShoeProductAdmin(MainMediaPreviewAdminMixin, AdminMediaHelpTextMixin, ShadowProductCleanupAdminMixin, RunAIActionMixin, admin.ModelAdmin):
    ai_logs_prefetch_path = "base_product__ai_logs"
    """Админка для товаров обуви."""

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if request.GET.get('shoe_list_scope') == 'all':
            return qs
        return shoe_product_changelist_canonical_queryset(qs)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'category':
            from .models import Category
            kwargs['queryset'] = Category.objects.filter(
                category_type__slug='shoes',
                is_active=True,
            ).order_by('sort_order', 'name')
            kwargs['help_text'] = PRODUCT_CATEGORY_HELP
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def category_path(self, obj):
        return _product_category_path(obj)
    category_path.short_description = _("Категория")

    list_display = ('name', 'slug', 'get_ai_status', 'category_path', 'brand', 'gender', 'price', 'currency', 'is_active', 'created_at')
    list_filter = (
        ShoeProductListScopeFilter,
        AIStatusFilter,
        'is_active',
        'is_new',
        'is_featured',
        'category',
        'brand',
        'gender',
        'currency',
        'created_at',
    )
    list_select_related = ('category', 'category__parent', 'category__parent__parent', 'category__parent__parent__parent')
    search_fields = ('name', 'slug', 'description')
    ordering = ('-created_at',)
    prepopulated_fields = {'slug': ('name',)}
    exclude = ('size', 'color')
    readonly_fields = ('variant_prices_overview', 'variant_prices_converted_overview', 'main_media_preview')
    
    fieldsets = (
        (None, {'fields': ('name', 'slug', 'description')}),
        (_('Categorization'), {
            'fields': ('category', 'brand', 'gender'),
            'description': PRODUCT_CATEGORY_HELP,
        }),
        (_('Pricing'), {'fields': ('price', 'currency', 'old_price', 'variant_prices_overview', 'variant_prices_converted_overview')}),
        (_('Availability'), {'fields': ('is_available', 'stock_quantity')}),
        (_('SEO (fallback / EN)'), {
            'fields': (
                'meta_title', 'meta_description', 'meta_keywords',
                'og_title', 'og_description', 'og_image_url'
            ),
            'description': _("Общие fallback/англоязычные SEO-поля. Локализованные SEO редактируются в переводах товара.")
        }),
        (_('Media'), {
            'fields': ('main_image', 'main_image_file', 'main_media_preview'),
            'description': _("Основное медиа товара. Можно использовать внешний URL или загруженный файл."),
        }),
        (_('Settings'), {'fields': ('is_active', 'is_new', 'is_featured')}),
        (_('External'), {'fields': ('external_id', 'external_url', 'external_data')}),
    )
    # Галерея для обуви теперь задается на уровне варианта (цвета), поэтому инлайн изображений товара убран
    inlines = [ShoeProductTranslationInline, ShoeProductSizeInline, ShoeVariantInline, ProductAttributeValueInline]

    def variant_prices_overview(self, obj):
        if not obj or not obj.pk:
            return "-"
        variants = obj.variants.filter(is_active=True).order_by('sort_order', 'id')
        if not variants.exists():
            return "-"
        base_price = obj.price
        base_currency = obj.currency
        rows = []
        for v in variants:
            effective_price = v.price if v.price is not None else base_price
            effective_currency = (v.currency or base_currency) if v.price is not None else base_currency
            price_str = '-' if effective_price is None else f"{effective_price} {effective_currency}"
            rows.append((v.color or '-', v.slug, price_str, 'variant' if v.price is not None else 'base'))
        header = format_html(
            '<table style="width:100%; border-collapse:collapse;">'
            '<thead>'
            '<tr>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Цвет</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Slug</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Цена</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Источник</th>'
            '</tr>'
            '</thead><tbody>'
        )
        body = format_html(
            '{}',
            format_html_join(
                '',
                '<tr>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;"><code>{}</code></td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '</tr>',
                ((c, s, p, src) for (c, s, p, src) in rows),
            )
        )
        footer = format_html('</tbody></table>')
        return format_html('{}{}{}', header, body, footer)

    variant_prices_overview.short_description = _('Цены вариантов')

    def variant_prices_converted_overview(self, obj):
        if not obj or not obj.pk:
            return "-"
        variants = obj.variants.filter(is_active=True).order_by('sort_order', 'id')
        if not variants.exists():
            return "-"

        from .utils.currency_converter import currency_converter

        base_price = obj.price
        base_currency = (obj.currency or 'RUB').upper()
        targets = ['RUB', 'USD', 'KZT', 'EUR', 'TRY']

        rows = []
        for v in variants[:25]:
            effective_price = v.price if v.price is not None else base_price
            effective_currency = (v.currency or base_currency).upper() if v.price is not None else base_currency
            if effective_price is None:
                continue

            try:
                results = currency_converter.convert_to_multiple_currencies(
                    Decimal(effective_price),
                    effective_currency,
                    targets,
                    apply_margin=True,
                )
            except Exception:
                results = {}

            def fmt(cur: str) -> str:
                data = results.get(cur)
                if not data:
                    return '-'
                from .utils.product_markup import apply_product_markup
                value = apply_product_markup(
                    data.get('price_with_margin'), obj, effective_price, effective_currency
                )
                return str(value if value is not None else '-')

            rows.append(
                (
                    v.color or '-',
                    v.slug,
                    f"{effective_price} {effective_currency}",
                    fmt('RUB'),
                    fmt('USD'),
                    fmt('KZT'),
                    fmt('EUR'),
                    fmt('TRY'),
                    'variant' if v.price is not None else 'base',
                )
            )

        if not rows:
            return "-"

        header = format_html(
            '<table style="width:100%; border-collapse:collapse;">'
            '<thead>'
            '<tr>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Цвет</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Slug</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">База</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">RUB*</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">USD*</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">KZT*</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">EUR*</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">TRY*</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Источник</th>'
            '</tr>'
            '</thead><tbody>'
        )
        body = format_html(
            '{}',
            format_html_join(
                '',
                '<tr>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;"><code>{}</code></td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '</tr>',
                ((c, s, base, rub, usd, kzt, eur, tr, src) for (c, s, base, rub, usd, kzt, eur, tr, src) in rows),
            )
        )
        footer = format_html('</tbody></table>')
        return format_html('{}{}{}', header, body, footer)

    variant_prices_converted_overview.short_description = _('Цены вариантов (конвертация)')


@admin.register(CategoryElectronics)
class ElectronicsCategoryAdmin(CategoryProductCountAdminMixin, admin.ModelAdmin):
    """Админка для категорий электроники."""
    form = CategoryFormCatalogHints
    list_display = ('name', 'slug', 'level_display', 'device_type', 'parent', 'products_count_display', 'is_active', 'sort_order', 'created_at')
    list_filter = (
        'is_active',
        CategoryLevelFilter,
        CategoryRootFilter,
        'device_type',
        ('parent', admin.RelatedOnlyFieldListFilter),
        'created_at',
    )
    search_fields = ('name', 'slug', 'description')
    ordering = ('sort_order', 'name')
    prepopulated_fields = {'slug': ('name',)}
    inlines = [CategoryTranslationInline]
    list_select_related = ('parent', 'parent__parent')
    
    def level_display(self, obj):
        return _category_level_display(obj)
    level_display.short_description = _("Уровень")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'parent':
            from .models import Category
            kwargs['queryset'] = Category.objects.filter(
                category_type__slug='electronics',
                is_active=True,
            ).order_by('sort_order', 'name')
            kwargs['help_text'] = CATEGORY_PARENT_HELP
        return super().formfield_for_foreignkey(db_field, request, **kwargs)
    
    fieldsets = (
        (None, {
            'fields': ('name', 'slug', 'description'),
            'description': _('Название: L1 — Одежда, L2 — Пальто, L3 — Пальто женское. Slug генерируется из названия.'),
        }),
        (_('Electronics'), {'fields': ('device_type',)}),
        (_('Иерархия (L1/L2/L3)'), {
            'fields': ('parent',),
            'description': CATEGORY_HIERARCHY_DESCRIPTION,
        }),
        (_('Settings'), {'fields': ('is_active', 'sort_order')}),
        (_('External'), {'fields': ('external_id', 'external_data')}),
        (_('SEO'), {
            'fields': ('meta_title', 'meta_description', 'meta_keywords', 'og_title', 'og_description', 'og_image_url'),
            'classes': ('collapse',),
            'description': _('SEO-поля для поисковой оптимизации категории.'),
        }),
    )
    
    def get_queryset(self, request):
        """Показываем все категории электроники (electronics) — корневые и подкатегории."""
        return super().get_queryset(request).filter(category_type__slug='electronics')


@admin.register(ElectronicsProduct)
class ElectronicsProductAdmin(MainMediaPreviewAdminMixin, MainPhotoGalleryAdminMixin, AdminMediaHelpTextMixin, CategoryFieldFilterMixin, ShadowProductCleanupAdminMixin, RunAIActionMixin, admin.ModelAdmin):
    ai_logs_prefetch_path = "base_product__ai_logs"
    """Админка для товаров электроники."""
    category_field_name = "device_type"

    def get_category_queryset(self):
        """Показываем все категории электроники (L1, L2, L3) для выбора при привязке товара."""
        from .models import Category
        return Category.objects.filter(
            category_type__slug='electronics',
            is_active=True,
        ).order_by('sort_order', 'name')

    def category_path(self, obj):
        return _product_category_path(obj)
    category_path.short_description = _("Категория")

    list_display = ('name', 'slug', 'get_ai_status', 'category_path', 'brand', 'gender', 'model', 'price', 'currency', 'is_available', 'is_active', 'created_at')
    list_filter = (AIStatusFilter, 'is_active', 'is_available', 'is_new', 'is_featured', 'category', 'brand', 'gender', 'currency', 'created_at')
    list_select_related = ('category', 'category__parent', 'category__parent__parent', 'category__parent__parent__parent')
    search_fields = ('name', 'slug', 'description', 'model')
    ordering = ('-created_at',)
    prepopulated_fields = {'slug': ('name',)}
    readonly_fields = ('main_media_preview',)
    
    fieldsets = (
        (None, {'fields': ('name', 'slug', 'description')}),
        (_('Categorization'), {
            'fields': ('category', 'brand', 'gender'),
            'description': PRODUCT_CATEGORY_HELP,
        }),
        (_('Electronics'), {'fields': ('model', 'specifications', 'warranty', 'power_consumption')}),
        (_('Pricing'), {'fields': ('price', 'currency', 'old_price')}),
        (_('Availability'), {'fields': ('is_available', 'stock_quantity')}),
        (_('SEO (fallback / EN)'), {
            'fields': (
                'meta_title', 'meta_description', 'meta_keywords',
                'og_title', 'og_description', 'og_image_url'
            ),
            'description': _("Общие fallback/англоязычные SEO-поля. Локализованные SEO редактируются в переводах товара.")
        }),
        (_('Media'), {
            'fields': ('main_image', 'main_image_file', 'main_media_preview'),
            'description': _("Основное медиа товара. Можно использовать внешний URL или загруженный файл."),
        }),
        (_('Settings'), {'fields': ('is_active', 'is_new', 'is_featured')}),
        (_('External'), {'fields': ('external_id', 'external_url', 'external_data')}),
    )
    inlines = [ElectronicsProductTranslationInline, ElectronicsProductImageInline, ProductAttributeValueInline]


@admin.register(FurnitureVariant)
class FurnitureVariantAdmin(MainMediaPreviewAdminMixin, AdminMediaHelpTextMixin, VariantAIAdminMixin, admin.ModelAdmin):
    """Отдельная админка варианта мебели (для картинок)."""
    variant_activation_action_names = ("activate_variants", "deactivate_variants")
    list_display = ('name', 'product', 'color', 'price', 'currency', 'is_active', 'sort_order', 'created_at')
    list_filter = ('is_active', 'color', 'currency', 'created_at')
    search_fields = ('name', 'product__name', 'slug', 'color', 'sku', 'barcode', 'gtin', 'mpn', 'external_id')
    ordering = ('product', 'sort_order', '-created_at')
    readonly_fields = ('slug', 'main_media_preview')
    actions = [activate_variants, deactivate_variants]
    fieldsets = (
        (None, {'fields': ('product', 'name', 'name_en', 'slug')}),
        (_('Характеристики'), {
            'fields': ('color',),
        }),
        (_('Цены и наличие'), {'fields': ('price', 'currency', 'old_price')}),
        (_('Медиа'), {
            'fields': ('main_image', 'main_image_file', 'main_media_preview'),
            'description': _("Можно использовать внешний URL или загруженный файл."),
        }),
        (_('Идентификаторы'), {'fields': ('sku', 'barcode', 'gtin', 'mpn')}),
        (_('Внешние данные'), {'fields': ('external_id', 'external_url', 'external_data')}),
        (_('Статус'), {'fields': ('is_active', 'sort_order')}),
    )
    inlines = [FurnitureVariantImageInline]


@admin.register(FurnitureProduct)
class FurnitureProductAdmin(MainMediaPreviewAdminMixin, AdminMediaHelpTextMixin, CategoryTypeFilterMixin, ShadowProductCleanupAdminMixin, RunAIActionMixin, admin.ModelAdmin):
    ai_logs_prefetch_path = "base_product__ai_logs"
    """Админка для товаров мебели."""
    category_type_slug = "furniture"
    list_display = ('name', 'slug', 'get_ai_status', 'category', 'brand', 'gender', 'price', 'currency', 'is_active', 'created_at')
    list_filter = (AIStatusFilter, 'is_active', 'is_new', 'is_featured', 'category', 'brand', 'gender', 'furniture_type', 'currency', 'created_at')
    search_fields = ('name', 'slug', 'description', 'material', 'furniture_type', 'external_id')
    ordering = ('-created_at',)
    prepopulated_fields = {'slug': ('name',)}
    readonly_fields = ('main_media_preview',)
    
    fieldsets = (
        (None, {'fields': ('name', 'slug', 'description')}),
        (_('Categorization'), {
            'fields': ('category', 'brand', 'gender'),
            'description': PRODUCT_CATEGORY_HELP,
        }),
        (_('Furniture'), {'fields': ('material', 'furniture_type', 'dimensions')}),
        (_('Pricing'), {'fields': ('price', 'currency', 'old_price')}),
        (_('Availability'), {'fields': ('is_available', 'stock_quantity')}),
        (_('SEO (fallback / EN)'), {
            'fields': (
                'meta_title', 'meta_description', 'meta_keywords',
                'og_title', 'og_description', 'og_image_url'
            ),
            'description': _("Общие fallback/англоязычные SEO-поля. Локализованные SEO редактируются в переводах товара.")
        }),
        (_('Media'), {
            'fields': ('main_image', 'main_image_file', 'main_media_preview'),
            'description': _("Основное медиа товара. Можно использовать внешний URL или загруженный файл."),
        }),
        (_('Settings'), {'fields': ('is_active', 'is_new', 'is_featured')}),
        (_('External'), {'fields': ('external_id', 'external_url', 'external_data')}),
    )
    inlines = [FurnitureProductTranslationInline, FurnitureVariantInline, FurnitureProductImageInline, ProductAttributeValueInline]


# ============================================================================
# АДМИНКА ДЛЯ УКРАШЕНИЙ (JewelryProduct с вариантами и размерами)
# ============================================================================

class JewelryProductTranslationInline(admin.StackedInline):
    model = JewelryProductTranslation
    extra = 1
    fieldsets = PRODUCT_TRANSLATION_INLINE_FIELDSETS


class JewelryProductImageInline(AdminMediaHelpTextMixin, admin.TabularInline):
    model = JewelryProductImage
    extra = 1
    fields = ('image_file', 'image_url', 'alt_text', 'sort_order', 'is_main', 'image_preview')
    readonly_fields = ('image_preview',)
    formset = ProductImageInlineFormSet

    def image_preview(self, obj):
        if obj and (obj.image_file or obj.image_url):
            return render_media_preview(resolve_media_url(obj, 'image_file', 'image_url'), max_width=120, max_height=60)
        return "-"
    image_preview.short_description = _("Превью")


class JewelryVariantSizeInline(admin.TabularInline):
    """Инлайн размеров варианта украшения (кольца, браслеты и т.д.)."""
    model = JewelryVariantSize
    extra = 0
    fields = ('size_display', 'is_available', 'stock_quantity', 'sort_order')
    ordering = ('sort_order', 'size_display')


class JewelryVariantImageInline(AdminMediaHelpTextMixin, admin.TabularInline):
    model = JewelryVariantImage
    extra = 0
    fields = ('image_file', 'image_url', 'alt_text', 'sort_order', 'is_main', 'image_preview')
    readonly_fields = ('image_preview',)
    formset = VariantImageInlineFormSet

    def image_preview(self, obj):
        if obj:
            return render_media_preview(resolve_media_url(obj, 'image_file', 'image_url'), max_width=120, max_height=60)
        return "-"


class JewelryVariantInline(admin.TabularInline):
    """Инлайн вариантов украшения (цвет/материал). Размеры — в отдельной админке варианта."""
    model = JewelryVariant
    extra = 0
    fields = ('name', 'name_en', 'slug', 'gender', 'price', 'currency', 'is_available', 'is_active', 'sort_order')
    readonly_fields = ('slug',)
    show_change_link = True


@admin.register(JewelryVariant)
class JewelryVariantAdmin(VariantAIAdminMixin, admin.ModelAdmin):
    """Админка варианта украшения — здесь добавляются размеры (кольца, браслеты)."""
    variant_activation_action_names = ("activate_variants", "deactivate_variants")
    list_display = ('name', 'product', 'gender', 'price', 'currency', 'is_available', 'is_active', 'sort_order', 'created_at')
    list_filter = ('is_active', 'is_available', 'gender', 'currency', 'created_at')
    search_fields = ('name', 'product__name', 'slug')
    ordering = ('product', 'sort_order', '-created_at')
    readonly_fields = ('slug',)
    actions = [activate_variants, deactivate_variants]
    fieldsets = (
        (None, {'fields': ('product', 'name', 'slug')}),
        (_('Украшение'), {'fields': ('gender',)}),
        (_('Цены и наличие'), {'fields': ('price', 'currency', 'old_price', 'is_available')}),
        (_('Статус'), {'fields': ('is_active', 'sort_order')}),
    )
    inlines = [JewelryVariantSizeInline]


@admin.register(JewelryProduct)
class JewelryProductAdmin(MainMediaPreviewAdminMixin, MainPhotoGalleryAdminMixin, AdminMediaHelpTextMixin, CategoryTypeFilterMixin, ShadowProductCleanupAdminMixin, RunAIActionMixin, admin.ModelAdmin):
    ai_logs_prefetch_path = "base_product__ai_logs"
    """Товары украшений с вариантами и размерами (кольца, браслеты и т.д.)."""
    category_type_slug = "jewelry"
    list_display = ('name', 'slug', 'get_ai_status', 'category', 'brand', 'jewelry_type', 'gender', 'material', 'price', 'currency', 'is_active', 'created_at')
    list_filter = (AIStatusFilter, 'is_active', 'is_new', 'is_featured', 'jewelry_type', 'gender', 'category', 'brand', 'currency', 'created_at')
    search_fields = ('name', 'slug', 'description', 'material', 'metal_purity', 'stone_type')
    ordering = ('-created_at',)
    prepopulated_fields = {'slug': ('name',)}
    readonly_fields = ('variant_prices_overview', 'variant_prices_converted_overview', 'main_media_preview')
    fieldsets = (
        (None, {'fields': ('name', 'slug', 'description')}),
        (_('Категоризация'), {
            'fields': ('category', 'brand'),
            'description': PRODUCT_CATEGORY_HELP,
        }),
        (_('Украшение'), {'fields': ('jewelry_type', 'gender', 'material', 'metal_purity', 'stone_type', 'carat_weight')}),
        (_('Цены'), {'fields': ('price', 'currency', 'old_price', 'variant_prices_overview', 'variant_prices_converted_overview')}),
        (_('Наличие'), {'fields': ('is_available', 'stock_quantity')}),
        (_('SEO (fallback / EN)'), {
            'fields': (
                'meta_title', 'meta_description', 'meta_keywords',
                'og_title', 'og_description', 'og_image_url'
            ),
            'description': _("Общие fallback/англоязычные SEO-поля. Локализованные SEO редактируются в переводах товара.")
        }),
        (_('Медиа'), {
            'fields': ('main_image', 'main_image_file', 'video_url', 'main_video_file', 'main_media_preview'),
            'description': _("Основное медиа товара. Можно использовать внешний URL или загруженные файлы."),
        }),
        (_('Настройки'), {'fields': ('is_active', 'is_new', 'is_featured')}),
        (_('Внешние данные'), {'fields': ('external_id', 'external_url', 'external_data')}),
    )
    inlines = [JewelryProductTranslationInline, JewelryVariantInline, JewelryProductImageInline, ProductAttributeValueInline]

    def variant_prices_overview(self, obj):
        if not obj or not obj.pk:
            return "-"
        variants = obj.variants.filter(is_active=True).order_by('sort_order', 'id')
        if not variants.exists():
            return "-"
        base_price = obj.price
        base_currency = obj.currency
        rows = []
        for v in variants:
            effective_price = v.price if v.price is not None else base_price
            effective_currency = (v.currency or base_currency) if v.price is not None else base_currency
            price_str = '-' if effective_price is None else f"{effective_price} {effective_currency}"
            label = v.material or v.color or v.name or '-'
            rows.append((label, v.slug, price_str, 'variant' if v.price is not None else 'base'))
        header = format_html(
            '<table style="width:100%; border-collapse:collapse;">'
            '<thead>'
            '<tr>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Материал</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Slug</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Цена</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Источник</th>'
            '</tr>'
            '</thead><tbody>'
        )
        body = format_html(
            '{}',
            format_html_join(
                '',
                '<tr>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;"><code>{}</code></td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '</tr>',
                ((c, s, p, src) for (c, s, p, src) in rows),
            )
        )
        footer = format_html('</tbody></table>')
        return format_html('{}{}{}', header, body, footer)

    variant_prices_overview.short_description = _('Цены вариантов')

    def variant_prices_converted_overview(self, obj):
        if not obj or not obj.pk:
            return "-"
        variants = obj.variants.filter(is_active=True).order_by('sort_order', 'id')
        if not variants.exists():
            return "-"

        from .utils.currency_converter import currency_converter

        base_price = obj.price
        base_currency = (obj.currency or 'RUB').upper()
        targets = ['RUB', 'USD', 'KZT', 'EUR', 'TRY']

        rows = []
        for v in variants[:25]:
            effective_price = v.price if v.price is not None else base_price
            effective_currency = (v.currency or base_currency).upper() if v.price is not None else base_currency
            if effective_price is None:
                continue

            try:
                results = currency_converter.convert_to_multiple_currencies(
                    Decimal(effective_price),
                    effective_currency,
                    targets,
                    apply_margin=True,
                )
            except Exception:
                results = {}

            def fmt(cur: str) -> str:
                data = results.get(cur)
                if not data:
                    return '-'
                from .utils.product_markup import apply_product_markup
                value = apply_product_markup(
                    data.get('price_with_margin'), obj, effective_price, effective_currency
                )
                return str(value if value is not None else '-')

            label = v.material or v.color or v.name or '-'
            rows.append(
                (
                    label,
                    v.slug,
                    f"{effective_price} {effective_currency}",
                    fmt('RUB'),
                    fmt('USD'),
                    fmt('KZT'),
                    fmt('EUR'),
                    fmt('TRY'),
                    'variant' if v.price is not None else 'base',
                )
            )

        if not rows:
            return "-"

        header = format_html(
            '<table style="width:100%; border-collapse:collapse;">'
            '<thead>'
            '<tr>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Материал</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Slug</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">База</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">RUB*</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">USD*</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">KZT*</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">EUR*</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">TRY*</th>'
            '<th style="text-align:left; padding:6px; border-bottom:1px solid #ddd;">Источник</th>'
            '</tr>'
            '</thead><tbody>'
        )
        body = format_html(
            '{}',
            format_html_join(
                '',
                '<tr>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;"><code>{}</code></td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '<td style="padding:6px; border-bottom:1px solid #f0f0f0;">{}</td>'
                '</tr>',
                ((c, s, base, rub, usd, kzt, eur, tr, src) for (c, s, base, rub, usd, kzt, eur, tr, src) in rows),
            )
        )
        footer = format_html('</tbody></table>')
        return format_html('{}{}{}', header, body, footer)

    variant_prices_converted_overview.short_description = _('Цены вариантов (конвертация)')


@admin.register(Service)
class ServiceAdmin(MainMediaPreviewAdminMixin, AdminMediaHelpTextMixin, GlobalActivationActionsMixin, nested_admin.NestedModelAdmin):
    """Админка для услуг."""
    declared_admin_actions = ()
    admin_action_order = GlobalActivationActionsMixin.global_activation_action_names
    list_display = ('name', 'slug', 'category', 'price', 'currency', 'is_active', 'created_at')
    list_filter = ('is_active', 'is_featured', 'category', 'currency', 'created_at')
    search_fields = ('name', 'slug', 'description')
    ordering = ('-created_at',)
    prepopulated_fields = {'slug': ('name',)}
    autocomplete_fields = ('category',)

    readonly_fields = ('main_media_preview',)
    fieldsets = (
        (None, {'fields': ('name', 'slug', 'description')}),
        (_('Категория'), {
            'fields': ('category',),
            'description': _('Выберите категорию услуги (ремонт, отделка, сантехника и т.д.).'),
        }),
        (_('Pricing'), {'fields': ('price', 'currency')}),
        (_('Media Assets'), {
            'fields': ('main_image', 'main_image_file', 'video_url', 'main_video_file', 'gif_file', 'main_media_preview'),
            'description': _('Основное медиа услуги. Можно использовать внешний URL или загруженные файлы.'),
        }),
        (_('Settings'), {'fields': ('is_active', 'is_featured')}),
        (_('External'), {'fields': ('external_id', 'external_url', 'external_data')}),
        (_('SEO'), {
            'fields': ('meta_title', 'meta_description', 'meta_keywords', 'og_title', 'og_description', 'og_image_url'),
            'classes': ('collapse',),
            'description': _('SEO-поля для поисковой оптимизации услуги.'),
        }),
    )
    inlines = [ServiceTranslationInline, ServiceImageInline, ServiceAttributeInline, ServicePriceInline, ServicePortfolioItemInline]

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        """Ограничиваем выбор категории только категориями типа «Услуги»."""
        if db_field.name == 'category':
            kwargs['queryset'] = Category.objects.filter(
                category_type__slug='uslugi',
                is_active=True,
            ).order_by('sort_order', 'name')
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def main_media_preview(self, obj):
        if not obj:
            return _("Нет медиа")
        image_url = resolve_media_url(obj, 'main_image_file', 'main_image')
        video_url = resolve_media_url(obj, 'main_video_file', 'video_url')
        gif_field = getattr(obj, 'gif_file', None)
        gif_url = ''
        if gif_field:
            try:
                gif_url = gif_field.url
            except Exception:
                gif_url = ''
        return render_media_preview(image_url or video_url or gif_url)
    main_media_preview.short_description = _("Превью медиа")


class BannerTranslationNestedInline(nested_admin.NestedTabularInline):
    """Переводы заголовка, описания и текста кнопки баннера (ru/en)."""
    model = BannerTranslation
    extra = 0
    fields = ('locale', 'title', 'description', 'link_text')
    verbose_name = _("Перевод баннера")
    verbose_name_plural = _("Переводы баннера")


class BannerMediaTranslationNestedInline(nested_admin.NestedTabularInline):
    """Переводы текстов этого слайда (внутри блока медиа на странице баннера)."""
    model = BannerMediaTranslation
    extra = 0
    fields = ('locale', 'title', 'description', 'link_text')
    verbose_name = _("Перевод слайда")
    verbose_name_plural = _("Переводы слайда (ru / en)")


class BannerMediaNestedInline(nested_admin.NestedStackedInline):
    """Медиа-слайд баннера с вложенными переводами."""
    model = BannerMedia
    extra = 1
    inlines = [BannerMediaTranslationNestedInline]
    fieldsets = (
        (None, {'fields': ('content_type', 'sort_order')}),
        (_('Изображение'), {'fields': ('image', 'image_url')}),
        (_('Видео'), {'fields': ('video_file', 'video_url', 'video_poster')}),
        (_('GIF'), {'fields': ('gif_file', 'gif_url')}),
        (_('Текст и ссылка (fallback)'), {
            'fields': ('title', 'description', 'link_text', 'link_url'),
            'description': _(
                'Запасные тексты, если для языка не заполнена строка в таблице «Переводы слайда» ниже. '
                'Обычно заголовок/описание/кнопку для ru и en удобнее задавать именно в переводах.'
            ),
        }),
    )
    verbose_name = _("Медиа-файл")
    verbose_name_plural = _("Медиа-файлы")


class BannerMediaTranslationInline(admin.TabularInline):
    """Переводы слайда на отдельной странице «Маркетинг — Медиа баннеров»."""
    model = BannerMediaTranslation
    extra = 0
    fields = ('locale', 'title', 'description', 'link_text')
    verbose_name = _("Перевод слайда")
    verbose_name_plural = _("Переводы слайда")


@admin.register(MarketingBanner)
class BannerAdmin(nested_admin.NestedModelAdmin):
    """Админка для баннеров."""
    list_display = ('title', 'get_position_display', 'get_media_count', 'is_active', 'sort_order', 'created_at')
    list_filter = ('position', 'is_active', 'created_at')
    search_fields = ('title',)
    ordering = ('sort_order', '-created_at')
    inlines = [BannerTranslationNestedInline, BannerMediaNestedInline]

    def get_queryset(self, request):
        """Сортировка по позиции: 1—Главный, 2—Второй, 3—Третий, 4—Четвертый, 5—«Как заказать». Не вызываем super(),
        т.к. родитель применяет order_by до аннотации — строим queryset сами."""
        qs = self.model._default_manager.get_queryset()
        return qs.annotate(
            position_order=Case(
                When(position='main', then=Value(1)),
                When(position='after_brands', then=Value(2)),
                When(position='before_footer', then=Value(3)),
                When(position='after_popular_products', then=Value(4)),
                When(position='how_to_order', then=Value(5)),
                default=Value(99),
                output_field=IntegerField()
            )
        )

    def get_ordering(self, request):
        """Сортировка по позиции: 1—Главный, 2—Второй, 3—Третий, 4—Четвертый, 5—«Как заказать»."""
        return ('position_order', 'sort_order', '-created_at')
    
    fieldsets = (
        (None, {
            'fields': ('title', 'description', 'position', 'is_active', 'sort_order'),
            'description': _(
                'Заголовок и описание баннера — fallback, если нет перевода для языка или пусто у слайда. '
                'Переводы уровня баннера — в таблице «Переводы баннера». У каждого медиа-слайда ниже своя '
                'таблица «Переводы слайда (ru / en)».'
            ),
        }),
        (_('Ссылка'), {
            'fields': ('link_url', 'link_text'),
            'description': _(
                'Ссылка общая для всех языков. Текст кнопки для ru/en настраивается в переводах баннера; '
                'поле «Текст кнопки» здесь — запасной вариант, если перевод пуст.'
            ),
        }),
    )
    
    def get_position_display(self, obj):
        """Отображение позиции. Сортировка по position_order (1,2,3,4)."""
        return obj.get_position_display()
    get_position_display.short_description = _("Позиция баннера")
    get_position_display.admin_order_field = 'position_order'

    def get_media_count(self, obj):
        """Количество медиа-файлов в баннере."""
        if obj.pk:
            return obj.media_files.count()
        return 0
    get_media_count.short_description = _("Количество медиа")


@admin.register(MarketingBannerMedia)
class BannerMediaAdmin(admin.ModelAdmin):
    """Админка для медиа-файлов баннеров (для прямого доступа)."""
    list_display = ('banner', 'content_type', 'get_content_preview', 'sort_order', 'created_at')
    list_filter = ('content_type', 'banner__position', 'created_at')
    search_fields = ('banner__title',)
    ordering = ('banner', 'sort_order', '-created_at')
    inlines = [BannerMediaTranslationInline]

    fieldsets = (
        (None, {'fields': ('banner', 'content_type', 'sort_order')}),
        (_('Изображение'), {
            'fields': ('image', 'image_url'),
            'description': _('Загрузите изображение локально или укажите внешний URL')
        }),
        (_('Видео'), {
            'fields': ('video_file', 'video_url', 'video_poster'),
            'description': _('Загрузите видеофайл локально или укажите внешний URL')
        }),
        (_('GIF'), {
            'fields': ('gif_file', 'gif_url'),
            'description': _('Загрузите GIF файл локально или укажите внешний URL')
        }),
        (_('Текст и ссылка'), {
            'fields': ('title', 'description', 'link_text', 'link_url'),
            'description': _('Текст и ссылка для этого медиа-элемента. Если пусто, используются данные баннера.')
        }),
    )
    
    def get_fieldsets(self, request, obj=None):
        """Динамически показываем только нужные поля в зависимости от типа контента."""
        # Базовые поля, которые всегда показываются
        base_fields = (None, {'fields': ('banner', 'content_type', 'sort_order')})
        text_fields = (_('Текст и ссылка'), {
            'fields': ('title', 'description', 'link_text', 'link_url'),
            'description': _('Текст и ссылка для этого медиа-элемента. Если пусто, используются данные баннера.')
        })
        
        if obj:
            # Для существующего объекта показываем поля в зависимости от типа контента
            if obj.content_type == 'image':
                return [
                    base_fields,
                    (_('Изображение'), {
                        'fields': ('image', 'image_url'),
                        'description': _('Загрузите изображение локально или укажите внешний URL')
                    }),
                    text_fields,
                ]
            elif obj.content_type == 'video':
                return [
                    base_fields,
                    (_('Видео'), {
                        'fields': ('video_file', 'video_url', 'video_poster'),
                        'description': _('Загрузите видеофайл локально или укажите внешний URL')
                    }),
                    text_fields,
                ]
            elif obj.content_type == 'gif':
                return [
                    base_fields,
                    (_('GIF'), {
                        'fields': ('gif_file', 'gif_url'),
                        'description': _('Загрузите GIF файл локально или укажите внешний URL')
                    }),
                    text_fields,
                ]
        
        # Для нового объекта показываем все поля
        return [
            base_fields,
            (_('Изображение'), {
                'fields': ('image', 'image_url'),
                'description': _('Загрузите изображение локально или укажите внешний URL')
            }),
            (_('Видео'), {
                'fields': ('video_file', 'video_url', 'video_poster'),
                'description': _('Загрузите видеофайл локально или укажите внешний URL')
            }),
            (_('GIF'), {
                'fields': ('gif_file', 'gif_url'),
                'description': _('Загрузите GIF файл локально или укажите внешний URL')
            }),
            text_fields,
        ]
    
    def get_content_preview(self, obj):
        """Превью контента."""
        url = obj.get_content_url()
        if url:
            if obj.content_type == 'image' or obj.content_type == 'gif':
                return f'<img src="{url}" style="max-width: 100px; max-height: 50px;" />'
            return url[:50] + '...' if len(url) > 50 else url
        return _("Нет контента")
    get_content_preview.short_description = _("Превью")
    get_content_preview.allow_tags = True


@admin.register(MarketingBrand)
class MarketingBrandAdmin(admin.ModelAdmin):
    """Админка для карточек популярных брендов (раздел «Маркетинг»).
    Редактирует те же записи, что и «Бренды» (proxy-модель). Ориентирована на
    медиа карточки. Используйте list_filter «С медиа» для фокуса на брендах с карточками.
    """
    form = BrandAdminForm
    list_display = ('name', 'primary_category_slug', 'show_on_homepage', 'homepage_priority', 'card_media_preview', 'has_card_media', 'is_active', 'created_at')
    list_filter = ('is_active', 'show_on_homepage', 'primary_category_slug', 'created_at')
    search_fields = ('name', 'slug', 'description')
    ordering = ('-show_on_homepage', 'homepage_priority', 'name')
    prepopulated_fields = {'slug': ('name',)}
    readonly_fields = ('card_media_preview',)

    def has_card_media(self, obj):
        return bool(obj.card_media or (obj.card_media_external_url or "").strip())
    has_card_media.boolean = True
    has_card_media.short_description = _("С медиа")

    fieldsets = (
        (None, {'fields': ('name', 'slug', 'description')}),
        (_('Медиа карточки'), {
            'fields': ('card_media', 'card_media_external_url', 'card_media_preview', 'logo'),
            'description': _('Изображение, GIF или видео для карточки бренда или внешняя ссылка (CDN/S3). Внешняя ссылка приоритетнее.'),
        }),
        (_('Категория'), {'fields': ('primary_category_slug', 'category_slugs')}),
        (_('Главная страница'), {
            'fields': ('show_on_homepage', 'homepage_priority'),
            'description': _('Включённые бренды показываются первыми в блоке популярных брендов. Меньший приоритет — выше позиция. Остальные места добираются автоматически.'),
        }),
        (_('Ссылки'), {'fields': ('website',)}),
        (_('Settings'), {'fields': ('is_active',)}),
        (_('External'), {'fields': ('external_id', 'external_data')}),
    )

    def card_media_preview(self, obj):
        """Отображает превью медиа-файла карточки бренда."""
        url = obj.get_card_media_url()
        if not url:
            return _("Нет медиа")
        lower_url = url.split('?')[0].lower()

        # YouTube превью (если ссылка не на файл с расширением)
        import re
        match = re.search(
            r'(?:youtube\.com\/(?:[^\/]+\/.+\/|(?:v|e(?:mbed)?)\/|.*[?&]v=)|youtu\.be\/|m\.youtube\.com\/watch\?v=)([^"&?\/\s]{11})',
            url,
            re.IGNORECASE,
        ) or re.search(
            r'(?:youtube\.com\/shorts\/|m\.youtube\.com\/shorts\/)([^"&?\/\s]+)',
            url,
            re.IGNORECASE,
        )
        if match and match.group(1):
            thumb = f"https://img.youtube.com/vi/{match.group(1)}/hqdefault.jpg"
            return format_html(
                '<img src="{}" style="max-width: 180px; max-height: 100px;" />',
                thumb,
            )

        if lower_url.endswith(("mp4", "mov", "webm", "m4v")):
            return format_html(
                '<video src="{}" style="max-width: 180px; max-height: 100px;" muted loop playsinline></video>',
                url,
            )
        return format_html(
            '<img src="{}" style="max-width: 180px; max-height: 100px;" />',
            url,
        )
    card_media_preview.short_description = _("Превью медиа")


@admin.register(MarketingCategory)
class MarketingCategoryAdmin(admin.ModelAdmin):
    """Админка для карточек категорий (раздел «Маркетинг»)."""
    from .forms import CategoryForm
    form = CategoryForm
    list_display = ('name', 'slug', 'category_type', 'parent', 'card_media_preview', 'is_active', 'sort_order', 'created_at')
    list_filter = (
        'is_active',
        CategoryLevelFilter,
        CategoryRootFilter,
        'category_type',
        ('parent', admin.RelatedOnlyFieldListFilter),
        'created_at',
    )
    search_fields = ('name', 'slug', 'description')
    ordering = ('sort_order', 'name')
    prepopulated_fields = {'slug': ('name',)}
    readonly_fields = ('card_media_preview',)
    autocomplete_fields = ('category_type',)
    inlines = [CategoryTranslationInline]
    
    def get_queryset(self, request):
        """Фильтруем только подкатегории (не корневые)."""
        qs = super().get_queryset(request)
        return qs.filter(parent__isnull=False)

    fieldsets = (
        (_('Основная информация'), {
            'fields': ('name', 'slug', 'description'),
            'description': _('Название: L1 — Одежда, L2 — Пальто, L3 — Пальто женское. Slug генерируется автоматически.'),
        }),
        (_('Тип категории (обязательно)'), {
            'fields': ('category_type',),
            'description': _(
                '⚠️ ВАЖНО: Выберите тип категории из списка. Если нужного типа нет, создайте его в разделе "Типы категорий".\n'
                'Это определяет, к какому разделу товаров относится категория.'
            ),
        }),
        (_('Иерархия (L1/L2/L3)'), {
            'fields': ('parent',),
            'description': CATEGORY_HIERARCHY_DESCRIPTION,
        }),
        (_('Медиа карточки'), {
            'fields': ('card_media', 'card_media_external_url', 'card_media_preview'),
            'description': _('Это медиа самой категории. Используется в карточках/hero категории и как fallback для OG image. Можно задать изображение, GIF, видео или внешнюю ссылку (CDN/S3).'),
        }),
        (_('Настройки'), {
            'fields': ('is_active', 'sort_order'),
            'description': _('Активируйте категорию, чтобы она отображалась на сайте. Порядок сортировки определяет последовательность отображения.'),
        }),
        (_('Внешние данные'), {
            'fields': ('external_id', 'external_data'),
            'classes': ('collapse',),
        }),
    )

    def card_media_preview(self, obj):
        """Отображает превью медиа-файла карточки категории."""
        url = obj.get_card_media_url()
        if not url:
            return _("Нет медиа")
        lower_url = url.split('?')[0].lower()

        # YouTube превью (если ссылка не на файл с расширением)
        import re
        match = re.search(
            r'(?:youtube\.com\/(?:[^\/]+\/.+\/|(?:v|e(?:mbed)?)\/|.*[?&]v=)|youtu\.be\/|m\.youtube\.com\/watch\?v=)([^"&?\/\s]{11})',
            url,
            re.IGNORECASE,
        ) or re.search(
            r'(?:youtube\.com\/shorts\/|m\.youtube\.com\/shorts\/)([^"&?\/\s]+)',
            url,
            re.IGNORECASE,
        )
        if match and match.group(1):
            thumb = f"https://img.youtube.com/vi/{match.group(1)}/hqdefault.jpg"
            return format_html(
                '<img src="{}" style="max-width: 180px; max-height: 100px;" />',
                thumb,
            )

        if lower_url.endswith(("mp4", "mov", "webm", "m4v")):
            return format_html(
                '<video src="{}" style="max-width: 180px; max-height: 100px;" muted loop playsinline></video>',
                url,
            )
        return format_html(
            '<img src="{}" style="max-width: 180px; max-height: 100px;" />',
            url,
        )
    card_media_preview.short_description = _("Превью медиа")


@admin.register(MarketingRootCategory)
class MarketingRootCategoryAdmin(admin.ModelAdmin):
    """Отдельный раздел для корневых маркетинговых категорий."""
    from .forms import CategoryForm
    form = CategoryForm
    list_display = ('name', 'slug', 'category_type', 'card_media_preview', 'is_active', 'sort_order', 'created_at')
    list_filter = (ActiveRootFilter, 'is_active', 'category_type', 'created_at')
    search_fields = ('name', 'slug', 'description')
    ordering = ('sort_order', 'name')
    prepopulated_fields = {'slug': ('name',)}
    readonly_fields = ('card_media_preview',)
    exclude = ('parent',)
    autocomplete_fields = ('category_type',)
    inlines = [CategoryTranslationInline]
    
    fieldsets = (
        (_('Основная информация'), {
            'fields': ('name', 'slug', 'description'),
            'description': _('Введите название новой корневой категории. Slug будет автоматически сгенерирован из названия.'),
        }),
        (_('Тип категории (обязательно)'), {
            'fields': ('category_type',),
            'description': _(
                '⚠️ ВАЖНО: Выберите тип категории из списка. Если нужного типа нет, создайте его в разделе "Типы категорий".\n'
                'Это определяет, к какому разделу товаров относится категория.'
            ),
        }),
        (_('Медиа карточки'), {
            'fields': ('card_media', 'card_media_external_url', 'card_media_preview'),
            'description': _('Это медиа самой категории. Используется в карточках/hero категории и как fallback для OG image. Можно задать изображение, GIF, видео или внешнюю ссылку (CDN/S3).'),
        }),
        (_('Настройки'), {
            'fields': ('is_active', 'sort_order'),
            'description': _('Активируйте категорию, чтобы она отображалась на сайте. Порядок сортировки определяет последовательность отображения.'),
        }),
        (_('Внешние данные'), {
            'fields': ('external_id', 'external_data'),
            'classes': ('collapse',),
        }),
    )

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs.filter(parent__isnull=True)

    def save_model(self, request, obj, form, change):
        # Всегда сохраняем как корневую категорию
        obj.parent = None
        # Проверяем, что тип категории выбран (из формы или объекта)
        category_type = form.cleaned_data.get('category_type') or obj.category_type
        if not category_type:
            raise ValidationError(_('Необходимо выбрать тип категории! Создайте тип в разделе "Типы категорий", если его нет.'))
        # Убеждаемся, что тип категории установлен (из формы)
        if form.cleaned_data.get('category_type'):
            obj.category_type = form.cleaned_data['category_type']
        super().save_model(request, obj, form, change)

    def card_media_preview(self, obj):
        """Отображает превью медиа-файла карточки категории."""
        url = obj.get_card_media_url()
        if not url:
            return _("Нет медиа")
        lower_url = url.split('?')[0].lower()

        # YouTube превью (если ссылка не на файл с расширением)
        import re
        match = re.search(
            r'(?:youtube\.com\/(?:[^\/]+\/.+\/|(?:v|e(?:mbed)?)\/|.*[?&]v=)|youtu\.be\/|m\.youtube\.com\/watch\?v=)([^"&?\/\s]{11})',
            url,
            re.IGNORECASE,
        ) or re.search(
            r'(?:youtube\.com\/shorts\/|m\.youtube\.com\/shorts\/)([^"&?\/\s]+)',
            url,
            re.IGNORECASE,
        )
        if match and match.group(1):
            thumb = f"https://img.youtube.com/vi/{match.group(1)}/hqdefault.jpg"
            return format_html(
                '<img src="{}" style="max-width: 180px; max-height: 100px;" />',
                thumb,
            )

        if lower_url.endswith(("mp4", "mov", "webm", "m4v")):
            return format_html(
                '<video src="{}" style="max-width: 180px; max-height: 100px;" muted loop playsinline></video>',
                url,
            )
        return format_html(
            '<img src="{}" style="max-width: 180px; max-height: 100px;" />',
            url,
        )
    card_media_preview.short_description = _("Превью медиа")




# Импортируем админки для книг
from .admin_books import *

# Импортируем админки для доменов Волны 2
from .admin_wave2 import *
from .admin_wave3 import *

# Импортируем и регистрируем админки для валютных моделей
from .admin_currency import *

# Админки для новых доменных моделей с вариантами
from .admin_headwear import *
from .admin_underwear import *
from .admin_islamic_clothing import *
