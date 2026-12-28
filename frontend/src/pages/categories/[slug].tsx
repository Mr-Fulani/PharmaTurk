import Head from 'next/head'
import { categoryOgImagePath, defaultOgImagePath, INDEXABLE_ROBOTS } from '../../lib/ogImage'
import Link from 'next/link'
import { useRouter } from 'next/router'
import { serverSideTranslations } from 'next-i18next/serverSideTranslations'
import { useTranslation } from 'next-i18next'
import {
  findCategoryTranslation,
  getLocalizedCategoryName,
  getLocalizedCategoryDescription,
  type CategoryTranslation,
  type ProductTranslation,
  type BrandTranslation,
  stripHtml,
} from '../../lib/i18n'
import { getSiteOrigin, buildProductUrl } from '../../lib/urls'
import { resolveMediaUrl } from '../../lib/media'
import { buildProductIdentityKey, isBaseProductType } from '../../lib/product'
import { SITE_NAME } from '../../lib/siteMeta'
import { formatPrice, parseMoneyNumber as parseNumber, parsePriceWithCurrency } from '../../lib/price'
import {
  buildCategoryBrandParams,
  buildCatalogPageQuery,
  getDefaultCatalogSort,
  normalizeCatalogFacets,
  parseBrandIds,
  parseCatalogFiltersQuery,
} from '../../lib/catalogQuery'
import { shouldShowGenderFilter } from '../../lib/brandCatalog'
import {
  buildCatalogSeoState,
  buildCategoryLandingLinkGroups,
  isCatalogPageOutOfRange,
  selectExactCategory,
} from '../../lib/categoryRouting'
import { buildCategoryDescription, fitTitle, truncateAtWord } from '../../lib/seoText'
import { GetServerSideProps } from 'next'
import { useState, useEffect, useMemo, useRef, useCallback } from 'react'
import axios, { type AxiosRequestConfig } from 'axios'
import { getSingleFlight } from '../../lib/api'
import ProductCard from '../../components/ProductCard'
import CategorySidebar, { FilterState, SidebarTreeItem, SidebarTreeSection, AvailableAttribute } from '../../components/CategorySidebar'
import Pagination from '../../components/Pagination'
import CategoryHero from '../../components/CategoryHero'
import CategoryLandingBlock, { type CategoryLandingLinkGroup } from '../../components/CategoryLandingBlock'
import ServicePortfolioGallery, { ServicePortfolioItem } from '../../components/ServicePortfolioGallery'
import { ProductCardGalleryImage } from '../../components/ProductCardImageGallery'
import { useViewMode } from '../../hooks/useViewMode'
import { useViewItemList } from '../../hooks/useViewItemList'
import { gtmProductItem } from '../../lib/gtm'
import { safeJsonLd } from '../../lib/sanitizeHtml'
import dynamic from 'next/dynamic'
import { defaultCurrencyForLocale } from '../../lib/requestCurrency'

const SourcingRequestForm = dynamic(() => import('../../components/SourcingRequestForm'), { ssr: false })

interface Product {
  id: number
  name: string
  slug: string
  description: string
  product_type?: string
  price: number
  price_formatted: string
  old_price?: number
  old_price_formatted?: string
  currency: string
  active_variant_price?: string | number | null
  active_variant_currency?: string | null
  active_variant_old_price_formatted?: string | null
  final_price_rub?: number
  final_price_usd?: number
  main_image?: string
  main_image_url?: string
  images?: ProductCardGalleryImage[] | null
  video_url?: string
  main_video_url?: string
  main_gif_url?: string | null
  is_available: boolean
  is_featured: boolean
  is_new?: boolean
  rating?: number | string | null
  reviews_count?: number | null
  created_at?: string
  publication_date?: string | null
  category?: {
    id: number
    name: string
    slug: string
  }
  brand?: {
    id: number
    name: string
    slug: string
  }
  brand_id?: number | null
  size?: string
  color?: string
  material?: string
  furniture_type?: string
  season?: string
  heel_height?: string
  sole_type?: string
  model?: string
  specifications?: any
  warranty?: string
  power_consumption?: string
  meta_title?: string | null
  meta_description?: string | null
  meta_keywords?: string | null
  og_title?: string | null
  og_description?: string | null
  og_image_url?: string | null
  translations?: ProductTranslation[]
  gender?: string | null
}

interface Category {
  id: number
  name: string
  slug: string
  description: string
  card_media_url?: string | null
  children_count: number
  product_count?: number
  products_count?: number
  parent?: number | null
  sort_order?: number
  gender?: string
  gender_display?: string
  clothing_type?: string
  translations?: CategoryTranslation[]
  device_type?: string
  ancestors?: Array<{ id: number; name: string; slug: string }>
  meta_title?: string | null
  meta_description?: string | null
  meta_keywords?: string | null
  og_title?: string | null
  og_description?: string | null
  og_image_url?: string | null
  portfolio_items?: ServicePortfolioItem[]
}

interface Brand {
  id: number
  name: string
  slug: string
  description: string
  logo?: string
  product_count?: number
  translations?: BrandTranslation[]
}

// SEO посадочной страницы (категории или подборки) на языке запроса
interface CategoryLandingSeo {
  h1?: string
  meta_title?: string
  meta_description?: string
  seo_text?: string
}

interface CategoryCollectionLink {
  slug: string
  parentSlug: string
  name: string
}

interface CategoryPageProps {
  products: Product[]
  categories: Category[]
  brands: Brand[]
  bookAuthors?: Array<{ id: number; name: string }>
  bookGenres?: Category[]
  bookPublishers?: string[]
  bookLanguages?: string[]
  subcategories?: Category[]
  availableAttributes?: AvailableAttribute[]
  availableGenders?: string[]
  availableFragranceTypes?: string[]
  categoryName: string
  categoryDescription?: string
  totalCount: number
  currentPage: number
  totalPages: number
  initialRouteSlug?: string
  categoryType: string
  categoryTypeSlug?: string // Реальный тип категории из API (может быть кастомным)
  landingSeo?: CategoryLandingSeo | null
  // Страница подборки /categories/<категория>/<подборка>: та же категория, товары сужены правилом подборки
  collection?: { slug: string; name: string } | null
  collectionLinks?: CategoryCollectionLink[]
}

type CategoryTypeKey = string

const brandProductTypeMap: Record<string, string> = {
  medicines: 'medicines',
  supplements: 'supplements',
  clothing: 'clothing',
  shoes: 'shoes',
  electronics: 'electronics',
  'medical-equipment': 'medical_equipment',
  furniture: 'furniture',
  tableware: 'tableware',
  accessories: 'accessories',
  jewelry: 'jewelry',
  perfumery: 'perfumery',
  underwear: 'underwear',
  headwear: 'headwear',
  books: 'books',
}

const resolveBrandProductType = (type: string) => brandProductTypeMap[type] || 'medicines'

const normalizeSlug = (value: any) =>
  (value || '')
    .toString()
    .trim()
    .toLowerCase()
    .replace(/_/g, '-')

const extractResults = (data: any) => {
  if (Array.isArray(data)) return data
  return data?.results || data?.data?.results || []
}

const ensureOtherBrand = (items: Brand[]) => {
  const otherTranslations: BrandTranslation[] = [
    { locale: 'ru', name: 'Другое', description: '' },
    { locale: 'en', name: 'Other', description: '' }
  ]
  const normalized = items.map((brand) => {
    if (brand.id !== 0 && brand.slug !== 'other') return brand
    if (brand.translations && brand.translations.length > 0) return brand
    return { ...brand, translations: otherTranslations }
  })
  if (normalized.some((brand) => brand.id === 0 || brand.slug === 'other')) {
    return normalized
  }
  return [
    {
      id: 0,
      name: 'Другое',
      slug: 'other',
      description: '',
      product_count: undefined,
      translations: otherTranslations
    },
    ...normalized
  ]
}

const toAbsoluteUrl = (siteUrl: string, value?: string | null) => {
  if (!value) return ''
  const resolved = resolveMediaUrl(value)
  if (resolved.startsWith('http://') || resolved.startsWith('https://')) return resolved
  return `${siteUrl}${resolved.startsWith('/') ? resolved : `/${resolved}`}`
}

const filterBrandsByProducts = (
  brands: any[],
  categoryType: CategoryTypeKey,
  routeSlug?: string
) => {
  const allowedForMedicines = ['medicines', 'supplements', 'medical-equipment']
  const normalizedCategoryType = normalizeSlug(categoryType)
  const normalizedRouteSlug = normalizeSlug(routeSlug || '')
  const categorySlug = (categoryType === 'perfumery' ? 'perfumery' : normalizeSlug(routeSlug || categoryType))

  const matchesCategory = (value?: string | null) => {
    const v = normalizeSlug(value)
    if (!v) return false
    if (categoryType === 'medicines') {
      return allowedForMedicines.includes(v)
    }
    if (normalizedRouteSlug && normalizedRouteSlug !== normalizedCategoryType) {
      return v === categorySlug || v === normalizedCategoryType
    }
    return v === categorySlug
  }

  const allowedSlugs = [categorySlug, normalizedCategoryType, normalizedRouteSlug].filter(Boolean)

  return brands.filter((b: any) => {
    const bPrim = normalizeSlug(b.primary_category_slug)
    const bType = normalizeSlug((b as any).product_type)
    const bSlug = normalizeSlug(b.slug || b.name)
    if (matchesCategory(bPrim) || matchesCategory(bType) || matchesCategory(bSlug)) return true
    // Бренд в нескольких категориях: category_slugs (Puma: clothing, shoes, sports)
    const bCategorySlugs = Array.isArray(b.category_slugs) ? b.category_slugs : []
    if (bCategorySlugs.some((s: string) => allowedSlugs.includes(normalizeSlug(s)))) return true
    return false
  })
}

const resolveCategoryTypeFromSlug = (slugRaw: string | string[] | undefined): string => {
  const slug = Array.isArray(slugRaw) ? slugRaw[0] : slugRaw || ''
  const norm = slug.toLowerCase().replace(/_/g, '-')

  // Известные специальные типы
  if (norm.startsWith('shoes') || norm.endsWith('shoes') || norm.includes('-shoes')) return 'shoes'
  if (norm.startsWith('clothing')) return 'clothing'
  if (norm.startsWith('electronics')) return 'electronics'
  if (norm.startsWith('furniture')) return 'furniture'
  if (norm.startsWith('jewelry')) return 'jewelry'

  // Для всех остальных возвращаем нормализованный слаг как тип
  return norm || 'medicines'
}

// Возвращает API-эндпоинт для листинга товаров по типу категории.
// Типы с выделенным доменным вьюсетом используют свой эндпоинт;
// все остальные — универсальный /api/catalog/products с фильтром category_slug.
const resolveProductsEndpoint = (categoryType: string) => {
  const t = (categoryType || '').toLowerCase().replace(/_/g, '-')
  switch (t) {
    case 'clothing': return '/api/catalog/clothing/products'
    case 'shoes': return '/api/catalog/shoes/products'
    case 'electronics': return '/api/catalog/electronics/products'
    case 'furniture': return '/api/catalog/furniture/products'
    case 'jewelry': return '/api/catalog/jewelry/products'
    case 'headwear': return '/api/catalog/headwear/products'
    case 'underwear': return '/api/catalog/underwear/products'
    case 'islamic-clothing': return '/api/catalog/islamic-clothing/products'
    case 'uslugi': return '/api/catalog/services'
    case 'medicines': return '/api/catalog/medicines/products'
    case 'supplements': return '/api/catalog/supplements/products'
    default: return '/api/catalog/products'
  }
}

const parseFirstNumber = (value: string | number | null | undefined) => {
  if (value === null || typeof value === 'undefined') return null
  const compact = String(value).replace(/\s+/g, '')
  const match = compact.match(/(\d+(?:[.,]\d+)?)/)
  if (!match) return null
  const num = Number(match[1].replace(',', '.'))
  return Number.isFinite(num) ? num : null
}

const areFilterArraysEqual = (left: Array<string | number>, right: Array<string | number>) =>
  left.length === right.length && left.every((value, index) => value === right[index])

const areAttributesEqual = (a?: Record<string, string[]>, b?: Record<string, string[]>) => {
  const keysA = Object.keys(a || {})
  const keysB = Object.keys(b || {})
  if (keysA.length !== keysB.length) return false
  return keysA.every((k) => areFilterArraysEqual(a![k] || [], b?.[k] || []))
}

const areFiltersEqual = (left: FilterState, right: FilterState) =>
  areFilterArraysEqual(left.categories, right.categories) &&
  areFilterArraysEqual(left.categorySlugs, right.categorySlugs) &&
  areFilterArraysEqual(left.brands, right.brands) &&
  areFilterArraysEqual(left.brandSlugs, right.brandSlugs) &&
  areFilterArraysEqual(left.subcategories, right.subcategories) &&
  areFilterArraysEqual(left.subcategorySlugs, right.subcategorySlugs) &&
  areFilterArraysEqual(left.genders || [], right.genders || []) &&
  areFilterArraysEqual(left.fragranceTypes || [], right.fragranceTypes || []) &&
  areFilterArraysEqual(left.authorIds || [], right.authorIds || []) &&
  areFilterArraysEqual(left.genreIds || [], right.genreIds || []) &&
  areFilterArraysEqual(left.publishers || [], right.publishers || []) &&
  areFilterArraysEqual(left.languages || [], right.languages || []) &&
  areAttributesEqual(left.attributes, right.attributes) &&
  left.inStock === right.inStock &&
  left.isNew === right.isNew &&
  left.sortBy === right.sortBy &&
  left.priceMin === right.priceMin &&
  left.priceMax === right.priceMax

const createTreeItem = (category: Category, allCategories: Category[], depth: number = 0): SidebarTreeItem => {
  const children = allCategories
    .filter((c) => c.parent === category.id)
    .sort((a, b) => (a.sort_order ?? 0) - (b.sort_order ?? 0) || a.name.localeCompare(b.name, 'ru'))
  
  return {
    id: `cat-${category.id}`,
    name: category.name,
    slug: category.slug,
    dataId: category.id,
    count: category.product_count,
    // Корневой пункт группы (L2) — category, вложенные уровни — subcategory.
    // Это нужно, чтобы дочерние чекбоксы сужали выборку, а не расширяли её как родитель.
    type: depth === 0 ? 'category' : 'subcategory',
    translations: category.translations,
    children: children.length > 0 ? children.map(c => createTreeItem(c, allCategories, depth + 1)) : undefined
  }
}

// =============================================================================
// Динамическое построение разделов сайдбара на основе иерархии из БД
// Логика: категории 2-го уровня (дети корня) → заголовки групп,
//         категории 3-го уровня (внуки корня) → пункты фильтра.
// =============================================================================

/**
 * Динамически строит разделы сайдбара для одежды.
 * Группирует категории 2-го уровня по полю `gender` (men/women/kids),
 * а их детей показывает как вложенные пункты.
 */
const buildClothingSections = (categories: Category[]): SidebarTreeSection[] => {
  const roots = categories.filter((c) => !c.parent)
  const rootIds = new Set(roots.map((r) => r.id))
  // Прямые дети корня (L2: Куртка, Платья и т.д.)
  const level2 = categories
    .filter((c) => c.parent != null && rootIds.has(c.parent as number))
    .sort((a, b) => (a.sort_order ?? 0) - (b.sort_order ?? 0) || a.name.localeCompare(b.name, 'ru'))

  if (level2.length === 0) return []

  // Строим полное дерево: L2 → L3 → L4... (рекурсивно через createTreeItem)
  const treeItems: SidebarTreeItem[] = level2.map((cat) => createTreeItem(cat, categories))

  return [{
    title: 'Предметы одежды',
    titleKey: 'sidebar_clothing_items',
    items: treeItems,
  } as SidebarTreeSection]
}

/**
 * Динамически строит разделы сайдбара для медикаментов.
 * Категории 2-го уровня (дети «Медицины») → группы,
 * их потомки → вложенные пункты фильтра (рекурсивно).
 */
const buildMedicineSections = (categories: Category[]): SidebarTreeSection[] => {
  const roots = categories.filter((c) => !c.parent)
  const rootIds = new Set(roots.map((r) => r.id))
  
  // Категории 2-го уровня (напр. "Антибиотики", "Витамины")
  const level2 = categories
    .filter((c) => c.parent != null && rootIds.has(c.parent as number))
    .sort((a, b) => (a.sort_order ?? 0) - (b.sort_order ?? 0) || a.name.localeCompare(b.name, 'ru'))

  if (level2.length === 0) return []

  const dosageKeywords = [
    'tablet', 'capsule', 'syrup', 'drops', 'ointment', 'cream', 'gel', 'injection', 'powder', 'spray',
    'таблет', 'капсул', 'сироп', 'капл', 'мазь', 'крем', 'гель', 'инъекц', 'порошок', 'спрей', 'суппозитор'
  ]

  const isDosageForm = (cat: Category) => {
    const s = normalizeSlug(cat.slug)
    const n = cat.name.toLowerCase()
    return dosageKeywords.some(kw => s.includes(kw) || n.includes(kw))
  }

  const therapeutic = level2.filter(c => !isDosageForm(c))
  const dosageForms = level2.filter(c => isDosageForm(c))

  const sections: SidebarTreeSection[] = []

  if (therapeutic.length > 0) {
    sections.push({
      title: 'Категории',
      titleKey: 'sidebar_categories',
      items: therapeutic.map(cat => createTreeItem(cat, categories))
    })
  }

  if (dosageForms.length > 0) {
    sections.push({
      title: 'Вид препарата',
      titleKey: 'sidebar_medicine_dosage_form',
      items: dosageForms.map(cat => createTreeItem(cat, categories))
    })
  }

  return sections
}

/**
 * Строит разделы сайдбара для обуви: полное дерево L2 → L3 → ...
 */
const buildShoesSections = (categories: Category[]): SidebarTreeSection[] => {
  return buildGenericTreeSections(categories, 'Типы обуви', 'sidebar_shoe_types')
}

/**
 * Универсальное построение дерева категорий: L2 → L3 → ...
 * Используется для electronics, furniture, jewelry, accessories и др.
 */
const buildGenericTreeSections = (
  categories: Category[],
  defaultTitle: string,
  titleKey?: string
): SidebarTreeSection[] => {
  const roots = categories.filter((c) => !c.parent)
  const rootIds = new Set(roots.map((r) => r.id))
  const level2 = categories
    .filter((c) => c.parent != null && rootIds.has(c.parent as number))
    .sort((a, b) => (a.sort_order ?? 0) - (b.sort_order ?? 0) || a.name.localeCompare(b.name, 'ru'))

  if (level2.length === 0) return []

  const treeItems: SidebarTreeItem[] = level2.map((cat) => createTreeItem(cat, categories))

  return [{
    title: defaultTitle,
    titleKey: titleKey || undefined,
    items: treeItems,
  } as SidebarTreeSection]
}

const getCategorySections = (type: CategoryPageProps['categoryType'], categories: Category[]): SidebarTreeSection[] => {
  if (type === 'clothing') {
    return buildClothingSections(categories)
  }
  if (type === 'shoes') {
    return buildShoesSections(categories)
  }
  if (type === 'medicines') {
    return buildMedicineSections(categories)
  }
  if (type === 'perfumery') {
    return []
  }
  // Электроника, мебель, украшения, аксессуары, посуда, БАДы, медтехника, нижнее бельё, головные уборы
  const genericTypes: Record<string, { title: string; key?: string }> = {
    electronics: { title: 'Категории', key: 'sidebar_electronics_categories' },
    furniture: { title: 'Категории', key: 'sidebar_furniture_categories' },
    jewelry: { title: 'Категории', key: 'sidebar_jewelry_categories' },
    accessories: { title: 'Категории', key: 'sidebar_accessories_categories' },
    tableware: { title: 'Категории', key: 'sidebar_tableware_categories' },
    supplements: { title: 'Категории', key: 'sidebar_supplements_categories' },
    'medical-equipment': { title: 'Категории', key: 'sidebar_medical_equipment_categories' },
    underwear: { title: 'Категории', key: 'sidebar_underwear_categories' },
    headwear: { title: 'Категории', key: 'sidebar_headwear_categories' },
    incense: { title: 'Категории', key: 'sidebar_incense_categories' },
    uslugi: { title: 'Категории', key: 'sidebar_services_categories' },
  }
  const normalizedType = (type || '').toString().replace(/_/g, '-')
  const config = genericTypes[normalizedType]
  if (config) {
    return buildGenericTreeSections(categories, config.title, config.key)
  }
  return []
}

const normalizePageParam = (value: string | string[] | undefined): number => {
  if (!value) {
    return 1
  }
  const raw = Array.isArray(value) ? value[0] : value
  const parsed = parseInt(raw ?? '', 10)
  if (Number.isNaN(parsed) || parsed < 1) {
    return 1
  }
  return parsed
}

const mapJewelryTypeFromSlug = (slug: string): string | null => {
  const s = normalizeSlug(slug)
  if (!s) return null
  if (s.includes('ring') || s.includes('кольц') || s.includes('obruch') || s.includes('wedding')) return 'ring'
  if (s.includes('bracelet') || s.includes('браслет')) return 'bracelet'
  if (s.includes('necklace') || s.includes('chain') || s.includes('цеп') || s.includes('цепоч')) return 'necklace'
  if (s.includes('earring') || s.includes('серьг')) return 'earrings'
  if (s.includes('pendant') || s.includes('подвес')) return 'pendant'
  return null
}

const mapJewelryTypesFromSlugs = (slugs: string[]): string[] => {
  const out = new Set<string>()
  slugs.forEach((slug) => {
    const mapped = mapJewelryTypeFromSlug(slug)
    if (mapped) out.add(mapped)
  })
  return Array.from(out)
}

// Фронтовая фильтрация по цене и isNew (attr_* и категории обрабатываются на бэкенде)
const filterProductsByExtraFilters = (products: Product[], filters: FilterState, _categoryType: CategoryTypeKey) => {
  const getDisplayPriceNumber = (product: Product) => {
    const candidate = product.active_variant_price ?? product.price_formatted ?? product.price
    const parsed = parsePriceWithCurrency(candidate)
    const primary = parseNumber(parsed.price ?? product.price)
    if (primary !== null) return primary
    return parseFirstNumber(candidate ?? product.price)
  }

  let result = products
  if (filters.isNew) {
    const isNewValue = (value: unknown) => {
      if (typeof value === 'boolean') return value
      if (typeof value === 'number') return value === 1
      if (typeof value === 'string') return ['true', '1', 'yes', 'on'].includes(value.toLowerCase())
      return false
    }
    const normalizeDateValue = (value: unknown) => {
      if (value instanceof Date) return value.getTime()
      if (typeof value === 'number') {
        const normalized = value < 1_000_000_000_000 ? value * 1000 : value
        return Number.isFinite(normalized) ? normalized : NaN
      }
      const time = new Date(value as any).getTime()
      return time
    }
    const isRecentDate = (value: unknown) => {
      if (!value) return false
      const time = normalizeDateValue(value)
      if (Number.isNaN(time)) return false
      const threshold = Date.now() - 30 * 24 * 60 * 60 * 1000
      return time >= threshold
    }
    const getIsNewRaw = (p: any) =>
      p?.is_new ??
      p?.isNew ??
      p?.is_new_product ??
      p?.new
    const getDateRaw = (p: any) =>
      p?.created_at ??
      p?.createdAt ??
      p?.created ??
      p?.published_at ??
      p?.publishedAt ??
      p?.publication_date ??
      p?.updated_at ??
      p?.updatedAt ??
      p?.release_date ??
      p?.releaseDate
    const hasIsNew = result.some((p) => typeof getIsNewRaw(p) !== 'undefined')
    result = result.filter((p) => {
      const byFlag = isNewValue(getIsNewRaw(p))
      const byDate = isRecentDate(getDateRaw(p))
      return hasIsNew ? byFlag : byDate
    })
  }

  if (filters.priceMin !== undefined || filters.priceMax !== undefined) {
    const min = filters.priceMin
    const max = filters.priceMax
    result = result.filter((p) => {
      const price = getDisplayPriceNumber(p)
      if (price === null) return false
      if (min !== undefined && price < min) return false
      if (max !== undefined && price > max) return false
      return true
    })
  }

  return result
}

const withoutUndefined = <T extends Record<string, any>>(value: T): T =>
  Object.fromEntries(
    Object.entries(value).filter(([, fieldValue]) => typeof fieldValue !== 'undefined')
  ) as T

const compactProductForCard = (product: Product & Record<string, any>): Product => {
  const compactImages = Array.isArray(product.images)
    ? product.images.map((image: ProductCardGalleryImage & Record<string, any>) => withoutUndefined({
        id: image.id,
        image_url: image.image_url,
        alt_text: image.alt_text,
        sort_order: image.sort_order,
        is_main: image.is_main,
        // Эти поля нужны свотчам вариантов в ProductCard, хотя базовый тип галереи
        // их не объявляет: API добавляет их только для вариативных товаров.
        variant_slug: image.variant_slug,
        color: image.color,
      }))
    : product.images
  const compactTranslations = Array.isArray(product.translations)
    ? product.translations.map((translation: ProductTranslation) => withoutUndefined({
        locale: translation.locale,
        name: translation.name,
        description: typeof translation.description === 'string'
          ? translation.description.slice(0, 240)
          : translation.description,
      }))
    : product.translations

  return withoutUndefined({
    id: product.id,
    base_product_id: product.base_product_id,
    name: product.name,
    slug: product.slug,
    description: typeof product.description === 'string'
      ? product.description.slice(0, 240)
      : '',
    product_type: product.product_type,
    price: product.price,
    price_formatted: product.price_formatted,
    old_price: product.old_price,
    old_price_formatted: product.old_price_formatted,
    active_variant_price: product.active_variant_price,
    active_variant_currency: product.active_variant_currency,
    active_variant_old_price_formatted: product.active_variant_old_price_formatted,
    currency: product.currency,
    main_image: product.main_image,
    main_image_url: product.main_image_url,
    images: compactImages as ProductCardGalleryImage[] | null | undefined,
    video_url: product.video_url,
    main_video_url: product.main_video_url,
    main_gif_url: product.main_gif_url,
    has_manual_main_image: product.has_manual_main_image,
    is_available: product.is_available,
    is_featured: product.is_featured,
    is_new: product.is_new,
    created_at: product.created_at,
    publication_date: product.publication_date,
    translations: compactTranslations,
    rating: product.rating,
    reviews_count: product.reviews_count,
    brand_id: product.brand_id ?? product.brand?.id,
    isbn: product.isbn,
    publisher: product.publisher,
    pages: product.pages,
    language: product.language,
    book_authors: Array.isArray(product.book_authors)
      ? product.book_authors.map((author: Record<string, any>) => withoutUndefined({
          id: author.id,
          author: author.author && withoutUndefined({
            id: author.author.id,
            full_name: author.author.full_name,
            full_name_en: author.author.full_name_en,
          }),
        }))
      : product.book_authors,
    is_bestseller: product.is_bestseller,
    // Медикаменты: действующее вещество и производитель для карточки
    active_ingredient: product.active_ingredient,
    manufacturer: product.manufacturer,
  }) as Product
}

const compactCategoryForListing = (
  category: Category & Record<string, any>,
  includeDetails: boolean = false,
  includePortfolio: boolean = false,
  locale?: string
): Category => withoutUndefined({
  id: category.id,
  name: category.name,
  slug: category.slug,
  description: includeDetails && typeof category.description === 'string'
    ? category.description.slice(0, 1200)
    : undefined,
  card_media_url: includeDetails ? (category.card_media_url || undefined) : undefined,
  product_count: category.product_count,
  products_count: category.products_count,
  parent: category.parent,
  sort_order: category.sort_order,
  translations: Array.isArray(category.translations)
    ? category.translations
      .filter((translation: CategoryTranslation) => {
        if (!locale) return true
        const expected = locale.toLowerCase().split('-')[0]
        return translation.locale?.toLowerCase().split('-')[0] === expected
      })
      .map((translation: CategoryTranslation) => withoutUndefined({
        locale: translation.locale,
        name: translation.name,
        description: includeDetails && typeof translation.description === 'string'
          ? translation.description.slice(0, 1200)
          : undefined,
      }))
    : category.translations,
  ancestors: includeDetails && Array.isArray(category.ancestors)
    ? category.ancestors.map((ancestor: Record<string, any>) => withoutUndefined({
        id: ancestor.id,
        name: ancestor.name,
        slug: ancestor.slug,
      }))
    : undefined,
  meta_title: includeDetails ? category.meta_title : undefined,
  meta_description: includeDetails ? category.meta_description : undefined,
  meta_keywords: includeDetails ? category.meta_keywords : undefined,
  og_title: includeDetails ? category.og_title : undefined,
  og_description: includeDetails ? category.og_description : undefined,
  og_image_url: includeDetails ? category.og_image_url : undefined,
  portfolio_items: includePortfolio ? category.portfolio_items : undefined,
}) as Category

const compactBrandForFilter = (brand: Brand & Record<string, any>): Brand =>
  withoutUndefined({
    id: brand.id,
    name: brand.name,
    slug: brand.slug,
    description: typeof brand.description === 'string'
      ? brand.description.slice(0, 300)
      : '',
    logo: brand.logo,
    product_count: brand.product_count ?? brand.products_count,
    translations: Array.isArray(brand.translations)
      ? brand.translations.map((translation: BrandTranslation) => withoutUndefined({
          locale: translation.locale,
          name: translation.name,
        }))
      : brand.translations,
  }) as Brand

export default function CategoryPage({
  products: initialProducts,
  categories,
  brands,
  bookAuthors = [],
  bookGenres = [],
  bookPublishers = [],
  bookLanguages = [],
  subcategories = [],
  availableAttributes: initialAvailableAttributes = [],
  availableGenders: initialAvailableGenders = [],
  availableFragranceTypes: initialAvailableFragranceTypes = [],
  categoryName,
  categoryDescription,
  totalCount: initialTotalCount,
  currentPage: initialCurrentPage,
  totalPages: initialTotalPages,
  categoryType,
  initialRouteSlug,
  categoryTypeSlug,
  landingSeo = null,
  collection = null,
  collectionLinks = [],
}: CategoryPageProps) {
  const { t, i18n } = useTranslation('common')
  const router = useRouter()
  const { slug } = router.query
  const normalizedCategoryType = (categoryType || '').toString().replace(/_/g, '-')
  const routeSlugForState = initialRouteSlug || (Array.isArray(slug) ? slug[0] : slug) || categoryType
  const categoryStateKey = [
    normalizeSlug(routeSlugForState),
    normalizeSlug(categoryTypeSlug || categoryType),
    normalizeSlug(router.locale || i18n.language),
    collection?.slug || '',
  ].join(':')

  // Сохранение и восстановление позиции скролла при возврате на страницу
  useEffect(() => {
    if (typeof window === 'undefined') return

    const scrollKey = `scroll_${router.asPath}`
    let shouldRestoreScroll = false

    // Сохраняем позицию скролла при уходе со страницы
    const handleRouteChangeStart = (url: string) => {
      if (url !== router.asPath) {
        sessionStorage.setItem(scrollKey, String(window.scrollY))
      }
    }

    const handleRouteChangeComplete = (url: string) => {
      if (url === router.asPath) {
        shouldRestoreScroll = true
        const savedScroll = sessionStorage.getItem(scrollKey)
        if (savedScroll) {
          const scrollY = parseInt(savedScroll, 10)
          // Используем requestAnimationFrame для восстановления после рендера
          requestAnimationFrame(() => {
            requestAnimationFrame(() => {
              window.scrollTo({ top: scrollY, behavior: 'auto' })
            })
          })
        }
      }
    }

    const handleBeforeUnload = () => {
      sessionStorage.setItem(scrollKey, String(window.scrollY))
    }

    const handleVisibilityChange = () => {
      if (document.hidden) {
        sessionStorage.setItem(scrollKey, String(window.scrollY))
      } else if (shouldRestoreScroll) {
        const savedScroll = sessionStorage.getItem(scrollKey)
        if (savedScroll) {
          const scrollY = parseInt(savedScroll, 10)
          requestAnimationFrame(() => {
            requestAnimationFrame(() => {
              window.scrollTo({ top: scrollY, behavior: 'auto' })
            })
          })
        }
      }
    }

    // Восстанавливаем позицию скролла при монтировании (если это возврат на страницу)
    const savedScroll = sessionStorage.getItem(scrollKey)
    if (savedScroll && router.isReady) {
      const scrollY = parseInt(savedScroll, 10)
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          window.scrollTo({ top: scrollY, behavior: 'auto' })
        })
      })
    }

    router.events.on('routeChangeStart', handleRouteChangeStart)
    router.events.on('routeChangeComplete', handleRouteChangeComplete)
    window.addEventListener('beforeunload', handleBeforeUnload)
    document.addEventListener('visibilitychange', handleVisibilityChange)

    return () => {
      router.events.off('routeChangeStart', handleRouteChangeStart)
      router.events.off('routeChangeComplete', handleRouteChangeComplete)
      window.removeEventListener('beforeunload', handleBeforeUnload)
      document.removeEventListener('visibilitychange', handleVisibilityChange)
    }
  }, [router.asPath, router.isReady, router.events])

  // Получаем текущую категорию с переводами из API
  const currentCategory = useMemo(() => {
    const routeSlug = Array.isArray(slug) ? slug[0] : slug
    if (!routeSlug) return null
    const normalizedSlug = routeSlug.toLowerCase().replace(/_/g, '-')
    return categories.find((c: Category) => (c.slug || '').toLowerCase().replace(/_/g, '-') === normalizedSlug) || null
  }, [categories, slug])

  // Локализация названия категории на клиенте (обновляется при смене языка)
  const localizedCategoryName = useMemo(() => {
    const routeSlug = Array.isArray(slug) ? slug[0] : slug
    const normalizedSlug = routeSlug ? routeSlug.toLowerCase().replace(/_/g, '-') : null

    // API-перевод имеет приоритет, JSON и базовое имя — fallback.
    if (currentCategory) {
      return getLocalizedCategoryName(
        currentCategory.slug,
        currentCategory.name,
        t,
        currentCategory.translations,
        router.locale
      )
    }

    // Fallback на старый подход, если категория не найдена
    if (normalizedSlug) {
      const slugKey = `category_${normalizedSlug}_name`
      const translatedBySlug = t(slugKey, { defaultValue: null })
      if (translatedBySlug && translatedBySlug !== slugKey) {
        return translatedBySlug
      }
    }

    // Fallback на статический маппинг по categoryType
    const categoryNameKeys: Record<string, string> = {
      medicines: 'category_medicines',
      supplements: 'category_supplements',
      clothing: 'category_clothing',
      shoes: 'category_shoes',
      electronics: 'category_electronics',
      tableware: 'category_tableware',
      furniture: 'category_furniture',
      accessories: 'category_accessories',
      jewelry: 'category_jewelry',
      underwear: 'category_underwear',
      headwear: 'category_headwear',
      'medical-equipment': 'category_medical_equipment',
      'medical_equipment': 'category_medical_equipment', // поддержка формата с подчеркиванием
      uslugi: 'category_uslugi_name' // услуги
    }
    const normalizedType = categoryType?.replace(/_/g, '-')
    const key = categoryNameKeys[normalizedType] || categoryNameKeys[categoryType]
    if (key) {
      const translated = t(key, { defaultValue: categoryName })
      return translated
    }
    return categoryName
  }, [categoryType, categoryName, t, router.locale, slug, currentCategory])

  const localizedCategoryDescription = useMemo(() => {
    const routeSlug = Array.isArray(slug) ? slug[0] : slug
    const normalizedSlug = routeSlug ? routeSlug.toLowerCase().replace(/_/g, '-') : null

    if (currentCategory) {
      return getLocalizedCategoryDescription(
        currentCategory.slug,
        currentCategory.description,
        t,
        currentCategory.translations,
        router.locale
      )
    }

    if (normalizedSlug) {
      const descKey = `category_${normalizedSlug}_description`
      const translatedBySlug = t(descKey, { defaultValue: null })
      if (translatedBySlug && translatedBySlug !== descKey) {
        return translatedBySlug
      }
    }

    return categoryDescription || ''
  }, [categoryDescription, t, router.locale, slug, currentCategory])

  const [products, setProducts] = useState(initialProducts)
  useViewItemList(
    { id: `category:${routeSlugForState}`, name: categoryName || routeSlugForState },
    products.map((product) => {
      const productType = (product.product_type || categoryType).replace(/_/g, '-')
      return gtmProductItem(product, productType, isBaseProductType(productType))
    }),
  )
  const [totalCount, setTotalCount] = useState(initialTotalCount)
  const [currentPage, setCurrentPage] = useState(initialCurrentPage)
  const [totalPages, setTotalPages] = useState(initialTotalPages)
  const [loading, setLoading] = useState(false)
  const [facetState, setFacetState] = useState<{
    categoryKey: string
    attributes: AvailableAttribute[]
    genders: string[]
    fragranceTypes: string[]
  }>(() => ({
    categoryKey: categoryStateKey,
    attributes: initialAvailableAttributes,
    genders: initialAvailableGenders,
    fragranceTypes: initialAvailableFragranceTypes,
  }))
  const activeFacetState = facetState.categoryKey === categoryStateKey
    ? facetState
    : {
        categoryKey: categoryStateKey,
        attributes: initialAvailableAttributes,
        genders: initialAvailableGenders,
        fragranceTypes: initialAvailableFragranceTypes,
      }
  const availableAttributes = activeFacetState.attributes
  const availableGenders = activeFacetState.genders
  const availableFragranceTypes = activeFacetState.fragranceTypes
  const genderFilterAllowed = useMemo(
    () => shouldShowGenderFilter([categoryTypeSlug, categoryType]),
    [categoryTypeSlug, categoryType]
  )
  const showGenderFilter = genderFilterAllowed && (availableGenders || []).length > 0
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const [isMounted, setIsMounted] = useState(false)
  const [letterFilter, setLetterFilter] = useState('')
  const [letterMode, setLetterMode] = useState<'name' | 'ingredient'>('name')

  useEffect(() => {
    setIsMounted(true)
  }, [])

  const [viewMode, setViewMode] = useViewMode()
  const [brandState, setBrandState] = useState<{ categoryKey: string; options: Brand[] }>(() => ({
    categoryKey: categoryStateKey,
    options: brands || [],
  }))
  const brandOptions = useMemo(
    () => brandState.categoryKey === categoryStateKey
      ? brandState.options
      : (brands || []),
    [brandState, brands, categoryStateKey]
  )
  const brandNameById = useMemo(
    () => new Map(brandOptions.map((brand) => [brand.id, brand.name])),
    [brandOptions]
  )
  const defaultFilters = useMemo<FilterState>(() => ({
    categories: [],
    categorySlugs: [],
    brands: [],
    brandSlugs: [],
    subcategories: [],
    subcategorySlugs: [],
    genders: [],
    fragranceTypes: [],
    authorIds: [],
    genreIds: [],
    publishers: [],
    languages: [],
    priceMin: undefined,
    priceMax: undefined,
    inStock: false,
    isNew: false,
    sortBy: getDefaultCatalogSort(categoryType),
    attributes: {}
  }), [categoryType])
  const [filters, setFilters] = useState<FilterState>(defaultFilters)
  const categoryGroups = useMemo(() => {
    const sections = getCategorySections(categoryType, categories)
    return sections.map((s) => ({
      ...s,
      // Prioritize title (from DB) over titleKey (static)
      title: s.title ? s.title : ((s as any).titleKey ? t((s as any).titleKey) : s.title)
    }))
  }, [categoryType, categories, t])
  // Используем реальный тип из API если есть, иначе fallback на маппинг
  const resolvedBrandType = useMemo(() => categoryTypeSlug || resolveBrandProductType(categoryType), [categoryTypeSlug, categoryType])
  const isFurnitureCategory = normalizeSlug(resolvedBrandType || categoryType) === 'furniture'
  const sidebarAvailableAttributes = useMemo(
    () => availableAttributes.filter((attribute) =>
      !(isFurnitureCategory && normalizeSlug(attribute.key) === 'material')
    ),
    [availableAttributes, isFurnitureCategory]
  )

  const updatePageQuery = useCallback((
    page: number,
    options: { replace?: boolean; filters?: FilterState } = {}
  ) => {
    if (!router.isReady) return
    const nextQuery = buildCatalogPageQuery(router.query, page, {
      ...options,
      defaultSortBy: defaultFilters.sortBy,
    })
    const navigate = options.replace ? router.replace : router.push
    navigate(
      {
        pathname: router.pathname,
        query: nextQuery
      },
      undefined,
      { shallow: true, scroll: false }
    ).catch((error) => {
      console.error('Не удалось обновить параметр страницы в URL:', error)
    })
  }, [router, defaultFilters.sortBy])

  const resetFilters = useCallback(() => {
    setFilters(defaultFilters)
    setCurrentPage(1)
    updatePageQuery(1, { replace: true, filters: defaultFilters })
  }, [defaultFilters, updatePageQuery])

  useEffect(() => {
    if (!router.isReady) return
    const nextPage = normalizePageParam(router.query.page)
    setCurrentPage((prev) => (prev === nextPage ? prev : nextPage))
  }, [router.isReady, router.query.page])

  // URL является источником состояния фильтров для пагинации и истории браузера.
  useEffect(() => {
    if (!router.isReady) return
    const nextFilters = parseCatalogFiltersQuery(router.query, defaultFilters) as FilterState
    if (!genderFilterAllowed) {
      nextFilters.genders = []
    }
    if (isFurnitureCategory && nextFilters.attributes?.material) {
      const remainingAttributes = { ...nextFilters.attributes }
      delete remainingAttributes.material
      nextFilters.attributes = remainingAttributes
    }
    setFilters((prev) => {
      if (areFiltersEqual(prev, nextFilters)) return prev
      return nextFilters
    })
  }, [router.isReady, router.asPath, router.query, defaultFilters, genderFilterAllowed, isFurnitureCategory])

  useEffect(() => {
    let isCancelled = false

    const loadBrands = async () => {
      try {
        const params = buildCategoryBrandParams({
          productType: resolvedBrandType,
          categoryType: categoryTypeSlug || categoryType,
          routeSlug,
          categorySlugs: filters.categorySlugs,
          categoryIds: filters.categories,
          inStock: filters.inStock,
        })
        const response = await getSingleFlight('/catalog/brands', { params })
        const list = Array.isArray(response.data) ? response.data : response.data.results || []
        const normalizedList = ensureOtherBrand(list)
        if (isCancelled) return
        setBrandState({
          categoryKey: categoryStateKey,
          options: normalizedList,
        })
        // НЕ обновляем filters.brands если brand_id есть в URL - он должен быть установлен через инициализацию
        const brandIdsFromUrl = parseBrandIds(router.query.brand_id)
        if (brandIdsFromUrl.length > 0) {
          // Если brand_id есть в URL, не трогаем фильтры - они должны быть установлены через инициализацию
          const allowedIds = new Set(normalizedList.map((brand: any) => brand.id))
          if (brandIdsFromUrl.some((brandId) => allowedIds.has(brandId))) {
            return
          }
        }

        // Если нет brand_id в URL, очищаем только несуществующие бренды
        setFilters((prev) => {
          const allowedIds = new Set(normalizedList.map((brand: any) => brand.id))
          const allowedSlugs = new Set(normalizedList.map((brand: any) => brand.slug))
          const nextBrandIds = prev.brands.filter((id) => allowedIds.has(id))
          const nextBrandSlugs = prev.brandSlugs.filter((slug) => !slug || allowedSlugs.has(slug))

          // Обновляем только если действительно изменилось
          if (nextBrandIds.length === prev.brands.length &&
            nextBrandSlugs.length === prev.brandSlugs.length &&
            nextBrandIds.every((id, idx) => prev.brands[idx] === id)) {
            return prev
          }

          return {
            ...prev,
            brands: nextBrandIds,
            brandSlugs: nextBrandSlugs
          }
        })
      } catch (error) {
        console.error('Error loading brands:', error)
      }
    }

    loadBrands()
    return () => {
      isCancelled = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [resolvedBrandType, filters.categories, filters.categorySlugs, filters.inStock, router.query.brand_id, router.locale, categoryStateKey])

  const gendersFilterKey = (filters.genders || []).join(',')
  const fragranceTypesFilterKey = (filters.fragranceTypes || []).join(',')
  const attributesFilterKey = JSON.stringify(filters.attributes || {})

  // Загрузка товаров с фильтрами
  useEffect(() => {
    let isCancelled = false

    const loadProducts = async () => {
      if (!router.isReady) return

      // Если brand_id есть в URL, используем его напрямую, даже если фильтры еще не инициализированы
      const brandIdsFromUrl = parseBrandIds(router.query.brand_id)

      // Если brand_id в URL, но его нет в фильтрах, используем brand_id из URL
      // Это нужно для случая, когда фильтры еще не инициализированы
      const effectiveBrandIds = brandIdsFromUrl.length > 0 ? brandIdsFromUrl : filters.brands

      setLoading(true)
      try {
        const params: any = {
          page: currentPage,
          page_size: 12,
          view: 'card',
        }

        // Ограничиваем выдачу конкретным слагом категории из URL, чтобы не падать в default (medicines)
        const routeSlug = Array.isArray(router.query.slug) ? router.query.slug[0] : (router.query.slug as string | undefined)
        if (routeSlug) {
          // Для книг используем product_type чтобы показать все книги из всех жанров
          if (categoryType === 'books') {
            params.product_type = 'books'
      } else if (categoryType === 'shoes' && normalizeSlug(routeSlug) === 'shoes') {
        params.category_slug = 'shoes'
      } else {
        params.category_slug = routeSlug
      }
        }

        if (filters.categorySlugs.length > 0) {
          params.category_slug = filters.categorySlugs.join(',')
        } else if (filters.categories.length > 0) {
          params.category_id = filters.categories
        }
        if (effectiveBrandIds.length > 0) {
          params.brand_id = effectiveBrandIds
        }
        if (filters.brandSlugs.length > 0) {
          params.brand_slug = filters.brandSlugs.join(',')
        }
        if (genderFilterAllowed && (filters.genders || []).length > 0) {
          params.gender = filters.genders!.join(',')
        }
        if ((filters.fragranceTypes || []).length > 0) {
          params.fragrance_type = filters.fragranceTypes!.join(',')
        }
        if (filters.subcategories.length > 0) {
          params.subcategory_id = filters.subcategories
        }
        const normalizedSubSlugs = filters.subcategorySlugs.map((s) => normalizeSlug(s))
        const jewelryTypeFilters = categoryType === 'jewelry'
          ? mapJewelryTypesFromSlugs(filters.subcategorySlugs)
          : []
        const genderSet = new Set(['women', 'men', 'kids', 'unisex'])
        const nonGenderSubSlugs = normalizedSubSlugs.filter((s) => !genderSet.has(s))
        if (nonGenderSubSlugs.length > 0) {
          // Важно для всех деревьев: подкатегория должна сужать выборку.
          // Если оставить category_slug/category_id вместе с subcategory_slug,
          // многие backend ViewSet'ы возьмут category_slug (или сделают OR) и сужение не сработает.
          delete params.category_slug
          delete params.category_id

          if (categoryType === 'jewelry' && jewelryTypeFilters.length > 0) {
            params.jewelry_type = jewelryTypeFilters.join(',')
            params.subcategory_slug = nonGenderSubSlugs.join(',')
          } else if (categoryType === 'books' || categoryType === 'furniture' || categoryType === 'uslugi') {
            params.category_slug = nonGenderSubSlugs.join(',')
          } else {
            params.subcategory_slug = nonGenderSubSlugs.join(',')
          }
        }
        if (filters.attributes && Object.keys(filters.attributes).length > 0) {
          for (const [key, values] of Object.entries(filters.attributes)) {
            if (isFurnitureCategory && normalizeSlug(key) === 'material') continue
            if (values && values.length > 0) {
              params[`attr_${key}`] = values.join(',')
            }
          }
        }
        if (filters.priceMin !== undefined) {
          params.price_min = filters.priceMin
          params.min_price = filters.priceMin
        }
        if (filters.priceMax !== undefined) {
          params.price_max = filters.priceMax
          params.max_price = filters.priceMax
        }
        if (filters.inStock) {
          params.in_stock = true
        }
        if (filters.isNew) {
          params.is_new = true
          params.isNew = true
          params.is_new_product = true
          params.is_new_arrival = true
          params.new = true
          params.new_arrival = true
        }
        if (filters.sortBy) {
          params.ordering = filters.sortBy
        }
        if (filters.isNew && (!filters.sortBy || filters.sortBy === defaultFilters.sortBy)) {
          params.ordering = '-created_at'
        }
        if (categoryType === 'books') {
          if (filters.authorIds && filters.authorIds.length > 0) {
            params.author_id = filters.authorIds
          }
          if (filters.genreIds && filters.genreIds.length > 0) {
            params.genre_id = filters.genreIds
          }
          if (filters.publishers && filters.publishers.length > 0) {
            params.publisher = filters.publishers.join(',')
          }
          if (filters.languages && filters.languages.length > 0) {
            params.language = filters.languages.join(',')
          }
        }

        if (collection) {
          params.collection = collection.slug
        }

        if (categoryType === 'medicines' && letterFilter) {
          if (letterMode === 'name') {
            params.name_starts_with = letterFilter
          } else {
            params.active_ingredient_starts_with = letterFilter
          }
          if (!params.ordering) params.ordering = 'name'
        }

        // Используем тот же эндпоинт, что и SSR — это гарантирует согласованность
        // между серверным рендером и клиентской перезагрузкой при смене фильтров.
        const productsEndpoint = resolveProductsEndpoint(categoryType).replace('/api/', '')

        console.log('Loading products with params:', params)
        const response = await getSingleFlight(productsEndpoint, { params })
        const data = response.data
        const productsList = Array.isArray(data) ? data : (data.results || [])
        const filteredList = filterProductsByExtraFilters(productsList, filters, categoryType)
        const cardProducts = filteredList.map((product: Product) =>
          compactProductForCard(product as Product & Record<string, any>)
        )
        const count = data.count ?? filteredList.length
        const {
          attributes: attrs,
          genders,
          fragranceTypes,
        } = normalizeCatalogFacets(data) as {
          attributes: AvailableAttribute[]
          genders: string[]
          fragranceTypes: string[]
        }

        if (isCancelled) return
        setFacetState({
          categoryKey: categoryStateKey,
          attributes: attrs,
          genders,
          fragranceTypes,
        })

        console.log(`Loaded ${productsList.length} products (after filters: ${filteredList.length}), total count: ${count}`)
        console.log('Category type:', categoryType)
        console.log('Sample product:', productsList[0])
        setProducts(cardProducts)
        setTotalCount(count)
        setTotalPages(Math.ceil(count / 12))
      } catch (error) {
        if (!isCancelled) {
          console.error('Error loading products:', error)
        }
      } finally {
        if (!isCancelled) {
          setLoading(false)
        }
      }
    }

    loadProducts()

    return () => {
      isCancelled = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    router.isReady,
    router.query.brand_id,
    filters.categories,
    filters.categorySlugs,
    filters.brands,
    filters.brandSlugs,
    filters.subcategories,
    filters.subcategorySlugs,
    gendersFilterKey,
    fragranceTypesFilterKey,
    filters.authorIds,
    filters.genreIds,
    filters.publishers,
    filters.languages,
    filters.priceMin,
    filters.priceMax,
    filters.inStock,
    filters.isNew,
    filters.sortBy,
    defaultFilters.sortBy,
    attributesFilterKey,
    currentPage,
    categoryType,
    categoryStateKey,
    genderFilterAllowed,
    letterFilter,
    letterMode,
  ])

  const handlePageChange = (page: number) => {
    const total = Math.max(totalPages, 1)
    const safePage = Math.min(Math.max(page, 1), total)
    setCurrentPage((prev) => (prev === safePage ? prev : safePage))
    const currentQueryPage = router.isReady ? normalizePageParam(router.query.page) : safePage
    if (safePage !== currentQueryPage) {
      updatePageQuery(safePage)
      // Скроллим в начало только при явной смене страницы пагинации
      if (typeof window !== 'undefined') {
        window.scrollTo({ top: 0, behavior: 'smooth' })
      }
    }
  }

  const handleFilterChange = useCallback((newFilters: FilterState) => {
    setFilters(newFilters)
    if (areFiltersEqual(newFilters, filters)) {
      return
    }
    setCurrentPage((prev) => (prev === 1 ? prev : 1))
    updatePageQuery(1, { replace: true, filters: newFilters })
  }, [filters, updatePageQuery])

  const routeSlugFromQuery = useMemo(() => {
    const slugParam = router.query.slug
    return Array.isArray(slugParam) ? slugParam[0] : slugParam || ''
  }, [router.query.slug])

  // Используем серверный slug на первом рендере, чтобы избежать «all categories» до гидратации
  const [routeSlug, setRouteSlug] = useState(initialRouteSlug || routeSlugFromQuery)
  useEffect(() => {
    if (routeSlugFromQuery && routeSlugFromQuery !== routeSlug) {
      setRouteSlug(routeSlugFromQuery)
    }
  }, [routeSlugFromQuery, routeSlug])
  const isRootCategoryPage = useMemo(() => {
    if (!routeSlug) return false
    return normalizeSlug(routeSlug) === normalizeSlug(categoryType)
  }, [routeSlug, categoryType])
  const [resolvedSubcategories, setResolvedSubcategories] = useState<Category[]>(subcategories)
  useEffect(() => {
    if (subcategories.length > 0) {
      setResolvedSubcategories(subcategories)
    }
  }, [subcategories])
  useEffect(() => {
    if (!isRootCategoryPage || resolvedSubcategories.length > 0) return
    let active = true
    const loadRootSubcategories = async () => {
      try {
        let candidates: any[] = []
        if (routeSlug) {
          const childRes = await getSingleFlight('/catalog/categories', { params: { parent_slug: routeSlug, page_size: 200 } })
          candidates = extractResults(childRes.data)
        }
        if (candidates.length === 0) {
          const res = await getSingleFlight('/catalog/categories', { params: { top_level: true, page_size: 200 } })
          const allList = extractResults(res.data)
          const normalizedType = normalizeSlug(categoryType)
          const root = allList.find((c: any) => normalizeSlug(c.slug) === normalizeSlug(routeSlug))
          candidates = root ? allList.filter((c: any) => c.parent === root.id) : []
          if (candidates.length === 0) {
            candidates = allList.filter((c: any) => {
              const cType = normalizeSlug(c.category_type_slug || c.category_type)
              return cType === normalizedType && (c.parent === null || typeof c.parent === 'undefined')
            })
          }
          if (candidates.length === 0 && normalizedType === 'shoes') {
            candidates = allList.filter((c: any) => {
              const gender = normalizeSlug(c.gender)
              const isTopLevel = c.parent === null || typeof c.parent === 'undefined'
              return isTopLevel && ['women', 'men', 'kids', 'unisex'].includes(gender)
            })
          }
          if (candidates.length === 0) {
            candidates = allList.filter((c: any) => {
              const slugVal = normalizeSlug(c.slug)
              return (c.parent === null || typeof c.parent === 'undefined') && slugVal.endsWith(`-${normalizedType}`)
            })
          }
        }
        const next = candidates.filter((c: any) => normalizeSlug(c.slug) !== normalizeSlug(routeSlug))
        if (active) setResolvedSubcategories(next)
      } catch {
      }
    }
    loadRootSubcategories()
    return () => {
      active = false
    }
  }, [isRootCategoryPage, resolvedSubcategories.length, categoryType, routeSlug])
  const displaySubcategories = useMemo(() => {
    if (categoryType === 'books') return []
    if (resolvedSubcategories.length > 0) return resolvedSubcategories
    return []
  }, [resolvedSubcategories, categoryType])

  // Фиксируем список категорий для сайтбара на первом рендере, чтобы он не затирался гидрацией
  const initialSidebarCategoriesRef = useRef<Category[]>(categories)
  const sidebarCategoriesData = useMemo(() => {
    const base = initialSidebarCategoriesRef.current || []
    if (!base.length) return base

    const normSlug = (routeSlug || '').toLowerCase().replace(/_/g, '-')
    const main = base.find((c) => (c.slug || '').toLowerCase().replace(/_/g, '-') === normSlug)

    if (main) {
      // Возвращаем саму категорию и ВСЕХ её потомков из base
      return base.filter((c) => 
        c.id === main.id || 
        (c.parent !== null && c.parent !== undefined)
      )
    }

    // Если не нашли категорию по slug — как fallback берём только корневые
    return base.filter((c) => c.parent === null)
  }, [routeSlug])

  const brandLabel = useMemo(() => {
    const brandIdParam = router.query.brand_id
    const brandSlugParam = router.query.brand
    let found = null
    if (brandIdParam) {
      const brandId = Array.isArray(brandIdParam) ? parseInt(brandIdParam[0]) : parseInt(String(brandIdParam))
      if (!isNaN(brandId)) {
        found = brands.find((b) => b.id === brandId)?.name || null
      }
    }
    if (!found && brandSlugParam) {
      const slug = Array.isArray(brandSlugParam) ? brandSlugParam[0] : String(brandSlugParam)
      found = brands.find((b) => b.slug === slug)?.name || null
    }
    return found
  }, [brands, router.query.brand, router.query.brand_id])

  const breadcrumbs = useMemo(() => {
    const items = [
      { href: '/', label: t('breadcrumb_home', 'Главная') },
      { href: '/categories', label: t('breadcrumb_categories', 'Категории') },
    ]

    // Добавляем предков, если они есть
    if (currentCategory?.ancestors && currentCategory.ancestors.length > 0) {
      currentCategory.ancestors.forEach(ancestor => {
        const ancestorName = getLocalizedCategoryName(
          ancestor.slug,
          ancestor.name,
          t,
          undefined,
          router.locale
        )
        items.push({
          href: `/categories/${ancestor.slug}`,
          label: ancestorName
        })
      })
    }

    // Сама текущая категория
    items.push({
      href: `/categories/${routeSlug}`,
      label: localizedCategoryName || t('category', 'Категория')
    })

    if (collection) {
      items.push({ href: `/categories/${routeSlug}/${collection.slug}`, label: collection.name })
    }

    if (brandLabel) {
      items.push({ href: router.asPath, label: brandLabel })
    }
    return items
  }, [brandLabel, localizedCategoryName, routeSlug, router.asPath, t, currentCategory, router.locale, collection])

  const siteUrl = useMemo(() => getSiteOrigin(), [])
  const categoryPath = useMemo(
    () => `/categories/${routeSlug || categoryType}${collection ? `/${collection.slug}` : ''}`,
    [routeSlug, categoryType, collection]
  )
  const localePrefix = router.locale === router.defaultLocale ? '' : `/${router.locale}`
  const catalogSeo = useMemo(
    () => buildCatalogSeoState(categoryPath, router.query, currentPage, totalPages, totalCount),
    [categoryPath, router.query, currentPage, totalPages, totalCount]
  )
  const canonicalUrl = useMemo(
    () => `${siteUrl}${localePrefix}${catalogSeo.canonicalPath}`,
    [siteUrl, localePrefix, catalogSeo.canonicalPath]
  )
  const ruUrl = useMemo(() => `${siteUrl}${catalogSeo.canonicalPath}`, [siteUrl, catalogSeo.canonicalPath])
  const enUrl = useMemo(() => `${siteUrl}/en${catalogSeo.canonicalPath}`, [siteUrl, catalogSeo.canonicalPath])
  const previousUrl = catalogSeo.previousPath
    ? `${siteUrl}${localePrefix}${catalogSeo.previousPath}`
    : null
  const nextUrl = catalogSeo.nextPath
    ? `${siteUrl}${localePrefix}${catalogSeo.nextPath}`
    : null
  const isDefaultLocale = router.locale === router.defaultLocale
  // title принимает только текст
  const titleText = useMemo(() => {
    const v = localizedCategoryName as unknown
    if (typeof v === 'string') return v
    if (Array.isArray(v)) return (v as any[]).map((x) => (typeof x === 'string' ? x : '')).join('')
    return v != null ? String(v) : ''
  }, [localizedCategoryName])
  // Название страницы: подборка или сама категория
  const pageName = collection?.name || titleText
  // SEO посадочной страницы из API (по языку) важнее шаблона; мета категории
  // в БД есть только на русском, поэтому на EN и у подборок — шаблон.
  const ogTitle = useMemo(() => {
    if (landingSeo?.meta_title) return fitTitle(landingSeo.meta_title, SITE_NAME)
    if (!isDefaultLocale || collection) return fitTitle(`${pageName} — ${SITE_NAME}`, SITE_NAME)
    return fitTitle(currentCategory?.og_title || currentCategory?.meta_title || `${titleText} — ${SITE_NAME}`, SITE_NAME)
  }, [currentCategory, titleText, pageName, isDefaultLocale, collection, landingSeo])

  const metaTitle = useMemo(() => {
    const baseTitle = landingSeo?.meta_title || (!isDefaultLocale || collection
      ? `${pageName} — ${SITE_NAME}`.trim()
      : (currentCategory?.meta_title || currentCategory?.og_title || `${titleText} — ${SITE_NAME}`).trim())
    // Не длиннее 70 символов (DEVELOPMENT_RULES §1.10); номер страницы не режется
    if (currentPage <= 1 || catalogSeo.hasFilters) return fitTitle(baseTitle, SITE_NAME)
    const pageLabel = router.locale === 'en' ? ` — Page ${currentPage}` : ` — Страница ${currentPage}`
    return `${fitTitle(baseTitle, SITE_NAME, 70 - pageLabel.length)}${pageLabel}`
  }, [currentCategory, titleText, pageName, isDefaultLocale, collection, landingSeo, currentPage, catalogSeo.hasFilters, router.locale])

  // Услуга — не товар: без «с доставкой», счётчик «N услуг», свой хвост и подписи.
  const isServiceCategory = categoryType === 'uslugi'
  // Описание для поиска и превью: короткие описания категорий («Кроссовки») дополняем
  // числом товаров и главными подкатегориями (buildCategoryDescription).
  const metaDescription = useMemo(() => {
    if (landingSeo?.meta_description) return truncateAtWord(landingSeo.meta_description, 200)
    // У подборки описание и подкатегории родителя к ней не относятся
    const base = collection ? '' : stripHtml(isDefaultLocale
      ? (currentCategory?.meta_description || currentCategory?.og_description || localizedCategoryDescription || '')
      : (localizedCategoryDescription || ''))
    const subcategoryNames = collection ? [] : displaySubcategories.map((sub) =>
      getLocalizedCategoryName(sub.slug, sub.name, t, sub.translations, router.locale)
    )
    return buildCategoryDescription({
      base,
      lead: isServiceCategory
        ? (pageName || '')
        : t('category_meta_lead', '{{category}} из Турции с доставкой', { category: pageName || '' }),
      countText: totalCount > 0
        ? t(isServiceCategory ? 'service_category_meta_count' : 'category_meta_count', {
          count: totalCount,
          formattedCount: totalCount.toLocaleString(router.locale === 'en' ? 'en-US' : 'ru-RU'),
          defaultValue: isServiceCategory ? '{{formattedCount}} услуг' : '{{formattedCount}} товаров',
        })
        : '',
      subcategories: subcategoryNames,
      tail: isServiceCategory
        ? t('service_category_meta_tail', 'Опишите задачу — менеджер Mudaroba подберёт исполнителя и назовёт стоимость')
        : t('category_meta_tail', 'Оригинальные товары, актуальные цены, заказ через менеджера Mudaroba'),
    })
  }, [currentCategory, localizedCategoryDescription, pageName, t, isDefaultLocale, displaySubcategories, router.locale, totalCount, collection, landingSeo, isServiceCategory])

  // Превью в соцсетях и мессенджерах — то же развёрнутое описание, а не одно слово
  const ogDescription = metaDescription

  // Превью 1200×630 главного раздела (подразделы и подборки — картинка своего главного раздела);
  // карточка раздела из админки квадратная или вертикальная — Google просит широкую от 1200 px
  const sectionOgImage = categoryOgImagePath(
    currentCategory?.ancestors?.[0]?.slug || currentCategory?.slug,
    router.locale
  )
  const ogImageUrl = useMemo(() => {
    const raw = sectionOgImage
      || currentCategory?.og_image_url
      || currentCategory?.card_media_url
      || defaultOgImagePath(router.locale)
    return toAbsoluteUrl(siteUrl, raw)
  }, [sectionOgImage, currentCategory, siteUrl, router.locale])
  const ogImageIsWide = Boolean(sectionOgImage) || ogImageUrl.endsWith(defaultOgImagePath(router.locale))
  const breadcrumbSchema = useMemo(() => {
    const items = breadcrumbs.map((item, idx) => ({
      '@type': 'ListItem',
      position: idx + 1,
      name: item.label,
      item: `${siteUrl}${item.href}`
    }))
    return {
      '@context': 'https://schema.org',
      '@type': 'BreadcrumbList',
      itemListElement: items
    }
  }, [breadcrumbs, siteUrl])
  const collectionPageSchema = useMemo(() => ({
    '@context': 'https://schema.org',
    '@type': 'CollectionPage',
    name: metaTitle,
    description: metaDescription,
    url: canonicalUrl,
    image: ogImageUrl,
    isPartOf: {
      '@type': 'WebSite',
      name: SITE_NAME,
      url: siteUrl,
    },
  }), [metaTitle, metaDescription, canonicalUrl, ogImageUrl, siteUrl])
  const itemListSchema = useMemo(() => ({
    '@context': 'https://schema.org',
    '@type': 'ItemList',
    itemListElement: products.slice(0, 10).map((product, index) => {
      const effectiveProductType = product.product_type && isBaseProductType(product.product_type)
        ? product.product_type
        : categoryType
      const productPath = buildProductUrl(effectiveProductType, product.slug)
      return {
        '@type': 'ListItem',
        position: index + 1,
        url: `${siteUrl}${productPath}`,
        name: product.name,
      }
    }),
  }), [products, categoryType, siteUrl])
  const portfolioSchema = useMemo(() => {
    const items = currentCategory?.portfolio_items || []
    if (!items.length) return null
    return {
      '@context': 'https://schema.org',
      '@type': 'ItemList',
      name: `${titleText} — ${t('service_portfolio_title', 'Примеры выполненных работ')}`,
      itemListElement: items.slice(0, 12).map((item, index) => ({
        '@type': 'ListItem',
        position: index + 1,
        name: item.title,
        url: item.service_slug ? `${siteUrl}${buildProductUrl('uslugi', item.service_slug)}` : canonicalUrl,
        image: item.after_image_url || item.image_url || item.before_image_url || undefined,
        description: item.description || item.result_summary || undefined,
      })),
    }
  }, [currentCategory, titleText, t, siteUrl, canonicalUrl])

  // Перелинковка внизу страницы: разделы — дочерние категории (buildCategoryLandingLinkGroups),
  // подборки — с корня все подборки дерева, с подкатегории и подборки — подборки этой категории.
  const landingLinkGroups = useMemo<CategoryLandingLinkGroup[]>(() => buildCategoryLandingLinkGroups({
    sections: displaySubcategories.map((sub) => ({
      href: `/categories/${sub.slug}`,
      label: getLocalizedCategoryName(sub.slug, sub.name, t, sub.translations, router.locale),
      productsCount: sub.products_count,
    })),
    collections: collectionLinks.map((link) => ({
      href: `/categories/${link.parentSlug}/${link.slug}`,
      label: link.name,
    })),
    isCollectionPage: Boolean(collection),
    sectionsTitle: t('category_landing_sections', 'Разделы'),
    collectionsTitle: t('category_landing_collections', 'Подборки'),
  }), [collectionLinks, collection, displaySubcategories, t, router.locale])

  return (
    <>
      <Head>
        <title>{metaTitle}</title>
        <meta name="description" content={metaDescription} />
        {currentCategory?.meta_keywords && <meta name="keywords" content={currentCategory.meta_keywords} />}
        <meta name="robots" content={catalogSeo.noindex ? 'noindex, follow' : INDEXABLE_ROBOTS} />
        <link rel="canonical" href={canonicalUrl} />
        {!catalogSeo.noindex && (
          <>
            <link rel="alternate" hrefLang="ru" href={ruUrl} />
            <link rel="alternate" hrefLang="en" href={enUrl} />
            <link rel="alternate" hrefLang="x-default" href={ruUrl} />
          </>
        )}
        {previousUrl && <link rel="prev" href={previousUrl} />}
        {nextUrl && <link rel="next" href={nextUrl} />}
        <meta property="og:title" content={ogTitle} />
        <meta property="og:description" content={ogDescription} />
        <meta property="og:url" content={canonicalUrl} />
        <meta property="og:type" content="website" />
        <meta property="og:image" content={ogImageUrl} />
        {ogImageIsWide && (
          <>
            <meta property="og:image:type" content="image/jpeg" />
            <meta property="og:image:width" content="1200" />
            <meta property="og:image:height" content="630" />
            <meta property="og:image:alt" content={pageName} />
          </>
        )}
        <meta name="twitter:title" content={ogTitle} />
        <meta name="twitter:description" content={ogDescription} />
        <meta name="twitter:image" content={ogImageUrl} />
        <meta name="twitter:card" content="summary_large_image" />
        <script
          type="application/ld+json"
          // eslint-disable-next-line react/no-danger
          dangerouslySetInnerHTML={{ __html: safeJsonLd(breadcrumbSchema) }}
        />
        <script
          type="application/ld+json"
          // eslint-disable-next-line react/no-danger
          dangerouslySetInnerHTML={{ __html: safeJsonLd(collectionPageSchema) }}
        />
        <script
          type="application/ld+json"
          // eslint-disable-next-line react/no-danger
          dangerouslySetInnerHTML={{ __html: safeJsonLd(itemListSchema) }}
        />
        {portfolioSchema ? (
          <script
            type="application/ld+json"
            // eslint-disable-next-line react/no-danger
            dangerouslySetInnerHTML={{ __html: safeJsonLd(portfolioSchema) }}
          />
        ) : null}
      </Head>

      {/* Hero Section */}
      <CategoryHero 
        title={landingSeo?.h1 || pageName}
        description={collection ? null : localizedCategoryDescription}
        totalCount={totalCount}
        categorySlug={isServiceCategory ? 'uslugi' : routeSlug}
        countLabel={isServiceCategory ? t('services_found', 'НАЙДЕНО УСЛУГ') : undefined}
        worksHref={!collection && currentCategory?.portfolio_items && currentCategory.portfolio_items.length > 0
          ? `/categories/${routeSlug}/works`
          : null}
      />

      {/* Breadcrumbs & View Toggles (Desktop) */}
      <div className="mx-auto max-w-page-wide px-3 sm:px-6 lg:px-8 pt-3 pb-0 sm:py-3 flex items-center justify-between">
        <nav className="text-sm text-main flex flex-wrap items-center gap-2">
          {breadcrumbs.map((item, idx) => {
            const isLast = idx === breadcrumbs.length - 1
            return (
              <span key={`${item.href}-${idx}`} className="flex items-center gap-2">
                {!isLast ? (
                  <Link href={item.href} className="hover:text-[var(--accent)] transition-colors">
                    {item.label}
                  </Link>
                ) : (
                  <span className="text-main font-medium">{item.label}</span>
                )}
                {!isLast && <span className="text-main/60">/</span>}
              </span>
            )
          })}
        </nav>

        {/* View mode toggle (Desktop) */}
        <div className="hidden lg:flex items-center gap-2">
          <button
            onClick={() => setViewMode('grid')}
            className={`p-2 rounded-lg transition-colors ${viewMode === 'grid'
              ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
              : 'bg-[var(--surface)] text-main hover:bg-[var(--accent-soft)]'
              }`}
            aria-label={t('category_view_grid', 'Сетка')}
          >
            <svg className="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 6a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2H6a2 2 0 01-2-2V6zM14 6a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2h-2a2 2 0 01-2-2V6zM4 16a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2H6a2 2 0 01-2-2v-2zM14 16a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2h-2a2 2 0 01-2-2v-2z" />
            </svg>
          </button>
          <button
            onClick={() => setViewMode('list')}
            className={`p-2 rounded-lg transition-colors ${viewMode === 'list'
              ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
              : 'bg-[var(--surface)] text-main hover:bg-[var(--accent-soft)]'
              }`}
            aria-label={t('category_view_list', 'Список')}
          >
            <svg className="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 6h16M4 12h16M4 18h16" />
            </svg>
          </button>
        </div>
      </div>

      <div className="mx-auto max-w-page-wide px-3 sm:px-6 lg:px-8 pt-0 pb-8 sm:py-8">
        <div className="flex flex-col lg:flex-row gap-8">
          {/* Sidebar */}
          <div className="lg:w-80 flex-shrink-0">
            <CategorySidebar
              key={routeSlug || categoryType}
              categories={categoryGroups.length > 0 ? [] : sidebarCategoriesData}
              brands={categoryType === 'books' ? [] : brandOptions}
              subcategories={categoryType === 'books' ? [] : displaySubcategories}
              categoryGroups={categoryGroups}
              availableAttributes={categoryType === 'perfumery' ? [] : sidebarAvailableAttributes}
              availableFragranceTypes={categoryType === 'perfumery' ? availableFragranceTypes : []}
              onFilterChange={handleFilterChange}
              isOpen={sidebarOpen}
              onToggle={() => setSidebarOpen(!sidebarOpen)}
              initialFilters={filters}
              bookAuthors={bookAuthors}
              bookGenres={bookGenres}
              bookPublishers={bookPublishers}
              bookLanguages={bookLanguages}
              showSubcategories={categoryType !== 'books' && categoryType !== 'perfumery' && displaySubcategories.length > 0}
              showCategories={!isRootCategoryPage && categoryType !== 'perfumery'}
              showGenderFilter={showGenderFilter}
              categoryType={categoryType}
            />
          </div>

          {/* Main Content */}
          <div className="flex-1 min-w-0">
            {/* Toolbar (Mobile) */}
            <div className="flex lg:hidden items-center justify-between gap-4 mb-6">
              {/* Mobile filter button */}
              <button
                onClick={() => setSidebarOpen(!sidebarOpen)}
                className="lg:hidden flex min-h-11 items-center gap-2 px-4 py-2 bg-[var(--surface)] border border-[var(--border)] rounded-lg hover:bg-[var(--accent-soft)] transition-colors text-main"
              >
                <svg className="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M3 4a1 1 0 011-1h16a1 1 0 011 1v2.586a1 1 0 01-.293.707l-6.414 6.414a1 1 0 00-.293.707V17l-4 4v-6.586a1 1 0 00-.293-.707L3.293 7.293A1 1 0 013 6.586V4z" />
                </svg>
                {t('sidebar_filters', 'Фильтры')}
              </button>

              {/* View mode toggle */}
              <div className="flex items-center gap-2 ml-auto">
                <button
                  onClick={() => setViewMode('grid')}
                  className={`p-3 rounded-lg transition-colors ${viewMode === 'grid'
                    ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
                    : 'bg-[var(--surface)] text-main hover:bg-[var(--accent-soft)]'
                    }`}
                  aria-label={t('category_view_grid', 'Сетка')}
                >
                  <svg className="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 6a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2H6a2 2 0 01-2-2V6zM14 6a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2h-2a2 2 0 01-2-2V6zM4 16a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2H6a2 2 0 01-2-2v-2zM14 16a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2h-2a2 2 0 01-2-2v-2z" />
                  </svg>
                </button>
                <button
                  onClick={() => setViewMode('list')}
                  className={`p-3 rounded-lg transition-colors ${viewMode === 'list'
                    ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
                    : 'bg-[var(--surface)] text-main hover:bg-[var(--accent-soft)]'
                    }`}
                  aria-label={t('category_view_list', 'Список')}
                >
                  <svg className="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 6h16M4 12h16M4 18h16" />
                  </svg>
                </button>
              </div>
            </div>

            {/* Products */}
            {loading && products.length === 0 ? (
              <div className="flex items-center justify-center py-20">
                <div className="animate-spin rounded-full h-12 w-12 border-b-2 border-violet-600"></div>
              </div>
            ) : products.length > 0 ? (
              <>
                <div
                  className={
                    (viewMode === 'grid'
                      ? 'grid grid-cols-2 sm:grid-cols-2 lg:grid-cols-3 gap-3 sm:gap-6 mb-8'
                      : 'space-y-4 mb-8') +
                    (loading ? ' opacity-40 pointer-events-none transition-opacity duration-150' : ' transition-opacity duration-150')
                  }
                >
                  {products.map((product) => {
                    const { price: parsedVariantPrice, currency: parsedVariantCurrency } = parsePriceWithCurrency(product.active_variant_price)
                    const { price: parsedBasePrice, currency: parsedBaseCurrency } = parsePriceWithCurrency(
                      product.price_formatted ?? product.price
                    )
                    const { price: parsedOldPrice, currency: parsedOldCurrency } = parsePriceWithCurrency(
                      product.active_variant_old_price_formatted || product.old_price_formatted || product.old_price
                    )
                    const displayPrice = parsedVariantPrice ?? parsedBasePrice ?? product.price
                    const displayCurrency = product.active_variant_currency || parsedVariantCurrency || parsedBaseCurrency || product.currency
                    const displayOldCurrency = parsedOldCurrency || displayCurrency

                    // Форматируем старую цену, убирая лишние нули
                    let displayOldPrice = displayOldCurrency === displayCurrency ? parsedOldPrice ?? product.old_price : null
                    if (displayOldPrice && typeof displayOldPrice === 'string') {
                      // Убираем лишние нули после запятой
                      displayOldPrice = displayOldPrice.replace(/(\.\d*?[1-9])0+$/, '$1').replace(/\.0+$/, '')
                    }

                    // Форматируем цены для отображения
                    const displayPriceFormatted = displayPrice ? formatPrice(displayPrice, displayCurrency, i18n.language) : null
                    const displayOldPriceFormatted = displayOldPrice ? formatPrice(displayOldPrice, displayCurrency, i18n.language) : null
                    const effectiveProductType = (product.product_type || categoryType).replace(/_/g, '-')
                    const productHref = buildProductUrl(effectiveProductType, product.slug)
                    const isBaseProduct = isBaseProductType(effectiveProductType)

                    return (
                      <ProductCard
                        key={buildProductIdentityKey(product, effectiveProductType)}
                        id={product.id}
                        baseProductId={(product as { base_product_id?: number }).base_product_id}
                        name={product.name}
                        slug={product.slug}
                        price={displayPriceFormatted ? String(displayPriceFormatted) : null}
                        currency={displayCurrency}
                        oldPrice={displayOldPriceFormatted ? String(displayOldPriceFormatted) : null}
                        imageUrl={product.main_image_url || product.main_image}
                        galleryImages={product.images}
                        videoUrl={product.video_url}
                        mainVideoUrl={(product as { main_video_url?: string | null }).main_video_url}
                        mainGifUrl={(product as { main_gif_url?: string | null }).main_gif_url}
                        hasManualMainImage={(product as any).has_manual_main_image}
                        badge={product.is_featured ? t('product_featured', 'Хит') : null}
                        viewMode={viewMode}
                        description={product.description}
                        href={productHref}
                        productType={effectiveProductType as CategoryTypeKey}
                        isBaseProduct={isBaseProduct}
                        translations={product.translations}
                        locale={i18n.language}
                        isbn={effectiveProductType === 'books' ? (product as any).isbn : undefined}
                        publisher={effectiveProductType === 'books' ? (product as any).publisher : undefined}
                        pages={effectiveProductType === 'books' ? (product as any).pages : undefined}
                        language={effectiveProductType === 'books' ? (product as any).language : undefined}
                        authors={effectiveProductType === 'books' ? (product as any).book_authors : undefined}
                        reviewsCount={product.reviews_count}
                        isBestseller={effectiveProductType === 'books' ? (product as any).is_bestseller : undefined}
                        isNew={(product as any).is_new}
                        isFeatured={(product as any).is_featured}
                        rating={product.rating}
                        brandName={
                          // У медикаментов бренд чаще всего «Другое» — производитель информативнее
                          (effectiveProductType === 'medicines' && (product as any).manufacturer) ||
                          product.brand?.name ||
                          (product.brand_id != null ? brandNameById.get(product.brand_id) : undefined)
                        }
                        subtitle={effectiveProductType === 'medicines' ? (product as any).active_ingredient : undefined}
                        note={effectiveProductType === 'medicines' && !(product as any).import_restricted_countries?.length
                          ? t('medicine_card_delivery_note', 'Из Турции · 3–14 дн.')
                          : undefined}
                        importRestrictedCountries={(product as any).import_restricted_countries}
                        isHospital={Boolean((product as any).is_hospital)}
                      />
                    )
                  })}
                </div>

                {/* Pagination */}
                {totalPages > 1 && (
                  <Pagination
                    currentPage={currentPage}
                    totalPages={totalPages}
                    onPageChange={handlePageChange}
                  />
                )}

              </>
            ) : (
              <div className="text-center py-20">
                <div className="text-6xl mb-4">😔</div>
                <h3 className="text-2xl font-semibold text-main mb-2">
                  {t('products_not_found', 'Товары не найдены')}
                </h3>
                <p className="text-main/80 mb-6">
                  {t('products_not_found_description', 'Попробуйте изменить параметры фильтров или выберите другую категорию')}
                </p>
                <button
                  onClick={resetFilters}
                  className="px-6 py-3 bg-accent text-white rounded-lg hover:bg-[var(--accent-strong)] transition-colors"
                >
                  {t('reset_filters', 'Сбросить фильтры')}
                </button>
                <div className="mx-auto mt-10 max-w-4xl text-left">
                  <SourcingRequestForm placement="category" initialComment={titleText || ''} />
                </div>
              </div>
            )}

            {categoryType === 'medicines' && (
              <MedicineAlphabetSection
                activeLetter={letterFilter}
                mode={letterMode}
                onLetterClick={(l) => {
                  setLetterFilter(prev => prev === l ? '' : l)
                  setCurrentPage(1)
                }}
                onModeChange={(m) => {
                  setLetterMode(m)
                  setLetterFilter('')
                  setCurrentPage(1)
                }}
                t={t}
              />
            )}
          </div>
        </div>

        {/* SEO-текст — только на первой странице: ?page=N — срез того же списка */}
        <CategoryLandingBlock linkGroups={landingLinkGroups} seoText={currentPage <= 1 ? landingSeo?.seo_text : ''} />
      </div>
    </>
  )
}

// ─── Alphabet section for medicines ───────────────────────────────────────────

const ALPHABET_LETTERS = '0-9,A,B,C,D,E,F,G,H,I,J,K,L,M,N,O,P,Q,R,S,T,U,V,W,X,Y,Z'.split(',')

function MedicineAlphabetSection({
  activeLetter,
  mode,
  onLetterClick,
  onModeChange,
  t,
}: {
  activeLetter: string
  mode: 'name' | 'ingredient'
  onLetterClick: (l: string) => void
  onModeChange: (m: 'name' | 'ingredient') => void
  t: (key: string, fallback: string) => string
}) {
  return (
    <div className="mt-8 rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-4 sm:p-5 shadow-sm">
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <span className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          {t('medicines_browse_by', 'Поиск по алфавиту')}:
        </span>
        <div className="flex gap-1 rounded-lg border border-[var(--border)] p-0.5 bg-[var(--bg)]">
          <button
            onClick={() => onModeChange('name')}
            className={`rounded-md px-3 py-1 text-xs font-semibold transition-all ${
              mode === 'name'
                ? 'bg-[var(--accent)] text-white shadow-sm'
                : 'text-[var(--text-muted)] hover:text-[var(--text-main)]'
            }`}
          >
            {t('medicines_by_name', 'По названию')}
          </button>
          <button
            onClick={() => onModeChange('ingredient')}
            className={`rounded-md px-3 py-1 text-xs font-semibold transition-all ${
              mode === 'ingredient'
                ? 'bg-[var(--accent)] text-white shadow-sm'
                : 'text-[var(--text-muted)] hover:text-[var(--text-main)]'
            }`}
          >
            {t('medicines_by_active_ingredient', 'По действующему веществу')}
          </button>
        </div>
        {activeLetter && (
          <button
            onClick={() => onLetterClick(activeLetter)}
            className="ml-auto flex items-center gap-1 rounded-lg border border-[var(--border)] px-2.5 py-1 text-xs text-[var(--text-muted)] hover:border-[var(--accent)] hover:text-[var(--accent)] transition-colors"
          >
            <svg className="h-3 w-3" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
            </svg>
            {t('reset_filter', 'Сбросить')}
          </button>
        )}
      </div>
      <div className="flex flex-wrap gap-1.5">
        {ALPHABET_LETTERS.map((l) => (
          <button
            key={l}
            onClick={() => onLetterClick(l)}
            className={`min-w-[2.1rem] rounded-lg border px-1.5 py-1 text-sm font-semibold transition-all focus:outline-none focus:ring-2 focus:ring-[var(--accent)] ${
              activeLetter === l
                ? 'border-[var(--accent)] bg-[var(--accent)] text-white shadow-sm'
                : 'border-[var(--border)] bg-[var(--bg)] text-[var(--text-main)] hover:border-[var(--accent)] hover:text-[var(--accent)]'
            }`}
          >
            {l}
          </button>
        ))}
      </div>
    </div>
  )
}

// Сохраняем оригинальную getServerSideProps для совместимости
const SSR_BRANDS_EXTRA_WAIT_MS = 300

export const getServerSideProps: GetServerSideProps = async (context) => {
  const { slug, page = 1, brand, brand_id } = context.query
  // Маршрут подборки categories/[slug]/[collection] переиспользует эту gSSP
  const collectionParam = context.params?.collection
  const collectionSlug = typeof collectionParam === 'string' ? collectionParam : null
  const pageSize = 12
  const requestLocale = context.locale || context.defaultLocale || 'ru'

  // HTML зависит от валюты из cookie — кэшируем в CDN только дефолтный вариант
  const hasCurrencyCookie = /(?:^|;\s*)currency=/.test(context.req.headers.cookie || '')
  context.res.setHeader('Vary', 'Cookie, Accept-Language')
  context.res.setHeader(
    'Cache-Control',
    hasCurrencyCookie ? 'private, no-store' : 'public, s-maxage=300, stale-while-revalidate=86400'
  )

  try {
    const routeSlug = Array.isArray(slug) ? slug[0] : (slug as string | undefined)
    const requestedPage = Array.isArray(page) ? page[0] : page

    const { getInternalApiUrl } = await import('../../lib/urls')
    const { fetchFooterSettings } = await import('../../lib/footerSettings')
    const { publicServerCache, settleWithin, stablePublicCacheKey } = await import('../../lib/serverPublicCache')
    const languageHeaders = {
      'Accept-Language': requestLocale,
      'X-Language': requestLocale,
    }
    const categoryApiGet = <T = any,>(path: string, config: AxiosRequestConfig = {}) =>
      axios.get<T>(getInternalApiUrl(path), {
        ...config,
        // Cookie запроса намеренно не проксируется во внутренний API. SSR получает
        // только явно выбранные язык и валюту, поэтому публичный кэш не смешивает
        // авторизованные ответы разных пользователей.
        headers: {
          ...(config.headers || {}),
          ...languageHeaders,
        },
      })
    const cachedCategoryApiData = <T = any,>(
      namespace: string,
      path: string,
      config: AxiosRequestConfig = {},
      ttlMs = 300_000
    ): Promise<T> => publicServerCache.get(
      stablePublicCacheKey(namespace, {
        locale: requestLocale,
        path,
        params: config.params || null,
      }),
      () => categoryApiGet<T>(path, config).then((response) => response.data),
      ttlMs
    )

    // Получаем категорию из API чтобы узнать её реальный тип
    let categoryTypeFromApi: string | null = null
    let catData: any = null
    let collectionData: any = null
    if (routeSlug) {
      // Неизвестная подборка — 404 API, его превращает в notFound общий catch
      const [catApiData, collectionApiData] = await Promise.all([
        cachedCategoryApiData<any>('category-exact', 'catalog/categories', {
          params: { slug: routeSlug, include_children: false, include_counts: false, include_seo: true, page_size: 1 }
        }),
        collectionSlug
          ? cachedCategoryApiData<any>('category-collection', `catalog/collections/${encodeURIComponent(collectionSlug)}`)
          : Promise.resolve(null),
      ])
      const exactCategories = extractResults(catApiData)
      catData = selectExactCategory(exactCategories, routeSlug)
      if (!catData) {
        return { notFound: true }
      }
      collectionData = collectionApiData
      if (collectionSlug && normalizeSlug(collectionData?.parent_slug) !== normalizeSlug(routeSlug)) {
        return { notFound: true }
      }
      if (catData.category_type_slug) {
        categoryTypeFromApi = catData.category_type_slug.replace(/_/g, '-')
      }
    } else {
      return { notFound: true }
    }

    // Используем тип из API, если есть, иначе угадываем из слага
    let categoryType: CategoryTypeKey = categoryTypeFromApi as CategoryTypeKey || resolveCategoryTypeFromSlug(routeSlug)

    const brandSlug = Array.isArray(brand) ? brand[0] : brand
    const brandId = Array.isArray(brand_id) ? brand_id[0] : brand_id
    const footerSettingsPromise = fetchFooterSettings()

    // Используем реальный тип из API для запросов, иначе fallback
    const brandProductType = categoryTypeFromApi || resolveBrandProductType(categoryType)

    // Бренды, дерево категорий и footer независимы от товарного листинга.
    // Запускаем их одновременно, чтобы SSR не складывал задержки API.
    let brandsPromise: Promise<any[]> = Promise.resolve([])
    if (categoryType !== 'books') {
      const brandParams = buildCategoryBrandParams({
        productType: brandProductType,
        categoryType: categoryTypeFromApi || categoryType,
        routeSlug,
      })

      brandsPromise = cachedCategoryApiData<any>(
        'category-brands',
        'catalog/brands',
        { params: brandParams },
        60_000
      )
        .then((brandData) => ensureOtherBrand(brandData.results || []))
        .catch(() => [])
    }

    // Подборки для перелинковки: с корня — все в дереве, иначе — этой категории
    const collectionLinksPromise: Promise<any[]> = cachedCategoryApiData<any>(
      'category-collections',
      'catalog/collections',
      {
        params: normalizeSlug(routeSlug) === normalizeSlug(categoryType)
          ? { root_slug: routeSlug, page_size: 100 }
          : { parent_slug: routeSlug, page_size: 100 },
      }
    )
      .then((data) => extractResults(data))
      .catch(() => [])

    const categoriesPromise: Promise<any[]> = (() => {
      const catParams: any = {}
      if (routeSlug) {
        catParams.slug = routeSlug
        catParams.include_children = true
      } else {
        catParams.top_level = true
      }
      catParams.page_size = routeSlug ? 500 : 200
      return cachedCategoryApiData<any>('category-tree', 'catalog/categories', { params: catParams })
        .then((categoryData) => extractResults(categoryData))
        .catch(() => [])
    })()

    const bookFiltersPromise: Promise<any | null> = categoryType === 'books'
      ? cachedCategoryApiData<any>(
          'book-filters',
          'catalog/products/book-filters',
          { params: routeSlug ? { category_slug: routeSlug } : {} },
          300_000
        ).catch(() => null)
      : Promise.resolve(null)

    // Legacy brand=slug требует справочник до товарного запроса. Обычный путь
    // и brand_id не блокируются на нём.
    let brands: any[] = brandSlug && !brandId ? await brandsPromise : []

    // --- Товары: доменный endpoint для известных типов, общий — для остальных ---
    // Match the filter UI's default order during SSR. Otherwise hydration
    // immediately refetches the default order and visibly replaces the server
    // list with a different page of products.
    const productParams: any = {
      page: requestedPage,
      page_size: pageSize,
      view: 'card',
      ordering: getDefaultCatalogSort(categoryType),
    }
    if (routeSlug) {
      // Для книг используем product_type чтобы показать все книги из всех жанров
      if (categoryType === 'books') {
        productParams.product_type = 'books'
      } else if (categoryType === 'shoes' && normalizeSlug(routeSlug) === 'shoes') {
        productParams.category_slug = 'shoes'
      } else {
        productParams.category_slug = routeSlug
      }
    }
    if (collectionSlug) {
      productParams.collection = collectionSlug
    }
    if (brandId) {
      productParams.brand_id = brandId
    } else if (brandSlug) {
      const selectedBrand = brands.find((b: any) => b.slug === brandSlug)
      if (selectedBrand) {
        productParams.brand_id = selectedBrand.id
      }
    }

    const cookieHeader: string = context.req.headers.cookie || ''
    const currencyMatch = cookieHeader.match(/(?:^|;\s*)currency=([^;]+)/)
    const currency = currencyMatch ? currencyMatch[1] : defaultCurrencyForLocale(requestLocale)

    const productsEndpoint = resolveProductsEndpoint(categoryType)
    const prodRes = await categoryApiGet(productsEndpoint.replace(/^\/api\//, ''), {
      params: productParams,
      headers: {
        'X-Currency': currency,
      }
    })
    const productsData: any = prodRes.data || {}

    const rawProducts = Array.isArray(productsData) ? productsData : (productsData.results || [])
    const products = rawProducts.map((product: Product) =>
      compactProductForCard(product as Product & Record<string, any>)
    )
    const totalCount = productsData.count || rawProducts.length
    if (isCatalogPageOutOfRange(requestedPage, totalCount, pageSize)) {
      return { notFound: true }
    }
    // Бренды нужны только сайдбару, и клиент всё равно перезапрашивает их после
    // монтирования. Холодный запрос брендов медикаментов идёт ~7 с — не держим
    // на нём HTML: даём немного времени после товаров, иначе SSR без брендов.
    brands = await settleWithin(brandsPromise, SSR_BRANDS_EXTRA_WAIT_MS, [])
    const availableAttributes: AvailableAttribute[] = Array.isArray(productsData?.available_attributes)
      ? productsData.available_attributes
      : []
    const availableGenders: string[] = Array.isArray(productsData?.available_genders)
      ? productsData.available_genders
      : []
    const availableFragranceTypes: string[] = Array.isArray(productsData?.available_fragrance_types)
      ? productsData.available_fragrance_types
      : []

    // --- Фильтры книг ---
    let bookAuthors: Array<{ id: number; name: string }> = []
    let bookGenres: Category[] = []
    let bookPublishers: string[] = []
    let bookLanguages: string[] = []
    if (categoryType === 'books') {
      const bookData = await bookFiltersPromise
      bookAuthors = bookData?.authors || []
      bookGenres = bookData?.genres || []
      bookPublishers = bookData?.publishers || []
      bookLanguages = bookData?.languages || []
    }

    // --- Категории: фильтрованные на бэке ---
    let categories: any[] = await categoriesPromise
    let subcategories: any[] = []

    // Если детей не вернулось, пытаемся догрузить по parent_slug
    if (routeSlug) {
      const hasChildren = categories.some((c: any) => c.parent !== null && typeof c.parent !== 'undefined')
      if (!hasChildren) {
        try {
          const childData = await cachedCategoryApiData<any>('category-children', 'catalog/categories', {
            params: { parent_slug: routeSlug, page_size: 500 }
          })
          const childList = extractResults(childData)
          if (childList.length) {
            categories = [...categories, ...childList]
          }
        } catch {
          // ignore
        }
      }
    }

    // Оставляем только текущую категорию и её дочерние, чтобы сайтбар не засорялся
    const routeNorm = routeSlug ? routeSlug.toLowerCase().replace(/_/g, '-') : ''
    const mainCat = categories.find((c: any) => (c.slug || '').toLowerCase().replace(/_/g, '-') === routeNorm)
    const allCategoriesForBrands = [...categories]
    const isGenderCategoryForJewelry = (c: any) => {
      const slug = normalizeSlug(c?.slug || '')
      const name = normalizeSlug(c?.name || '')
      const gender = normalizeSlug(c?.gender || '')
      const keywords = ['women', 'men', 'kids', 'unisex', 'female', 'male', 'zhensk', 'muzh', 'detsk', 'uniseks']
      const hasKeyword = keywords.some((kw) => slug.includes(kw) || name.includes(kw))
      const hasGender = ['women', 'men', 'kids', 'unisex'].includes(gender)
      return hasKeyword || hasGender
    }
    let sidebarCategories: any[] = categories
    if (mainCat) {
      // Включаем ВСЕ категории, которые были возвращены и являются потомками
      const descendants = categories.filter((c: any) => c.id !== mainCat.id && c.parent !== null)
      if (categoryType === 'jewelry') {
        const therapeuticDescendants = descendants.filter((c: any) => !isGenderCategoryForJewelry(c))
        sidebarCategories = [mainCat, ...therapeuticDescendants]
        subcategories = therapeuticDescendants.filter((c: any) => c.parent === mainCat.id)
      } else {
        sidebarCategories = [mainCat, ...descendants]
        subcategories = descendants.filter((c: any) => c.parent === mainCat.id)
      }
    } else if (routeNorm) {
      sidebarCategories = categories.filter((c: any) => (c.slug || '').toLowerCase().replace(/_/g, '-') === routeNorm)
    }

    const isRootCategoryPage = Boolean(routeSlug && normalizeSlug(routeSlug) === normalizeSlug(categoryType))
    if (isRootCategoryPage && subcategories.length === 0) {
      try {
        const allData = await cachedCategoryApiData<any>(
          'category-all',
          'catalog/categories',
          { params: { all: true, page_size: 1000 } },
          300_000
        )
        const allList = extractResults(allData)
        const normalizedType = normalizeSlug(categoryType)
        const rootFromAll = allList.find((c: any) => normalizeSlug(c.slug) === routeNorm)
        let candidates = rootFromAll
          ? allList.filter((c: any) => c.parent === rootFromAll.id)
          : []
        if (candidates.length === 0) {
          candidates = allList.filter((c: any) => {
            const cType = normalizeSlug(c.category_type_slug || c.category_type)
            return cType === normalizedType && (c.parent === null || typeof c.parent === 'undefined')
          })
        }
        if (candidates.length === 0 && normalizedType === 'shoes') {
          candidates = allList.filter((c: any) => {
            const gender = normalizeSlug(c.gender)
            const isTopLevel = c.parent === null || typeof c.parent === 'undefined'
            return isTopLevel && ['women', 'men', 'kids', 'unisex'].includes(gender)
          })
        }
        if (candidates.length === 0) {
          candidates = allList.filter((c: any) => {
            const slugVal = normalizeSlug(c.slug)
            return (c.parent === null || typeof c.parent === 'undefined') && slugVal.endsWith(`-${normalizedType}`)
          })
        }
        subcategories = candidates.filter((c: any) => normalizeSlug(c.slug) !== routeNorm)
      } catch {
      }
    }
    // Перезаписываем categories отфильтрованным набором, чтобы на клиенте не было лишних категорий
    categories = sidebarCategories

    // --- Фильтр брендов ---
    // Для подкатегорий парфюмерии используем perfumery при сопоставлении брендов
    const effectiveCategoryType = (mainCat && mainCat.parent) ? (() => {
      const parentCat = allCategoriesForBrands.find((c: any) => c.id === mainCat.parent)
      return (parentCat?.slug || '').toLowerCase() === 'perfumery' ? 'perfumery' : categoryType
    })() : categoryType
    brands = filterBrandsByProducts(brands, effectiveCategoryType, routeSlug)

    // Локализация названий категорий
    const getCategoryNames = (locale: string = 'ru'): Record<string, { name: string; description: string }> => {
      if (locale.toLowerCase().replace(/_/g, '-').split('-')[0] === 'en') {
        return {
          medicines: { name: 'Medicines', description: 'Medicinal preparations and medicines from Turkey' },
          supplements: { name: 'Supplements', description: 'Dietary supplements' },
          clothing: { name: 'Clothing', description: 'Fashionable clothing for the whole family from Turkey' },
          shoes: { name: 'Shoes', description: 'Quality footwear for the whole family' },
          electronics: { name: 'Electronics', description: 'Modern gadgets and technology' },
          tableware: { name: 'Tableware', description: 'Kitchenware and accessories' },
          furniture: { name: 'Furniture', description: 'Furniture for home and office' },
          accessories: { name: 'Accessories', description: 'Bags, belts, wallets and other accessories' },
          jewelry: { name: 'Jewelry', description: 'Jewelry and costume jewelry from Turkey' },
          perfumery: { name: 'Perfumery', description: 'Perfumes and fragrances' },
          underwear: { name: 'Underwear', description: 'Basic and everyday underwear' },
          headwear: { name: 'Headwear', description: 'Caps, hats and other headwear' },
          'medical-equipment': { name: 'Medical Equipment', description: 'Medical tools and equipment' },
          uslugi: { name: 'Services', description: 'Services and consultations' }
        }
      }
      return {
        medicines: { name: 'Медикаменты', description: 'Лекарственные препараты и медикаменты из Турции' },
        supplements: { name: 'БАДы', description: 'Биологически активные добавки' },
        clothing: { name: 'Одежда', description: 'Модная одежда для всей семьи из Турции' },
        shoes: { name: 'Обувь', description: 'Качественная обувь для всей семьи' },
        electronics: { name: 'Электроника', description: 'Современные гаджеты и техника' },
        tableware: { name: 'Посуда', description: 'Кухонная посуда и аксессуары' },
        furniture: { name: 'Мебель', description: 'Мебель для дома и офиса' },
        accessories: { name: 'Аксессуары', description: 'Сумки, ремни, кошельки и другие аксессуары' },
        jewelry: { name: 'Украшения', description: 'Украшения и бижутерия из Турции' },
        perfumery: { name: 'Парфюмерия', description: 'Парфюмерия и ароматы' },
        underwear: { name: 'Нижнее бельё', description: 'Базовое и повседневное нижнее бельё' },
        headwear: { name: 'Головные уборы', description: 'Кепки, шапки и другие головные уборы' },
        'medical-equipment': { name: 'Медицинский инвентарь', description: 'Инструменты и оборудование для медицины' },
        uslugi: { name: 'Услуги', description: 'Услуги и консультации' }
      }
    }

    const categoryNames = getCategoryNames(requestLocale)
    const fallbackName = requestLocale.toLowerCase().split('-')[0] === 'en' ? 'Products' : 'Товары'
    const categoryFromApi = mainCat || catData
    const apiTranslation = findCategoryTranslation(
      Array.isArray(categoryFromApi?.translations) ? categoryFromApi.translations : [],
      requestLocale
    )
    const legacyInfo = categoryNames[categoryType] || categoryNames[routeSlug || '']

    // CategoryTranslation из API — источник истины. Статическая таблица
    // оставлена только для legacy-категорий без заполненных переводов.
    const categoryInfo = {
      name: apiTranslation?.name || legacyInfo?.name || categoryFromApi?.name || fallbackName,
      description:
        apiTranslation?.description || legacyInfo?.description || categoryFromApi?.description || '',
    }

    // Заменяем categories на уже отфильтрованный и компактный список для сайтбара.
    // Не передаём его второй раз отдельным prop: это удваивало SSR payload.
    categories = sidebarCategories.map((category: Category) =>
      compactCategoryForListing(
        category as Category & Record<string, any>,
        normalizeSlug(category.slug) === routeNorm,
        categoryType === 'uslugi',
        requestLocale
      )
    )
    subcategories = subcategories.map((category: Category) =>
      compactCategoryForListing(
        category as Category & Record<string, any>,
        false,
        false,
        requestLocale
      )
    )
    brands = brands.map((brand: Brand) =>
      compactBrandForFilter(brand as Brand & Record<string, any>)
    )

    // SEO посадочной страницы только на языке запроса: без перевода — шаблон
    const pickLandingSeo = (translations: any): CategoryLandingSeo | null => {
      const entry: any = findCategoryTranslation(Array.isArray(translations) ? translations : [], requestLocale)
      if (!entry) return null
      const seo: CategoryLandingSeo = {}
      for (const key of ['h1', 'meta_title', 'meta_description', 'seo_text'] as const) {
        const value = typeof entry[key] === 'string' ? entry[key].trim() : ''
        if (value) seo[key] = value
      }
      return Object.keys(seo).length > 0 ? seo : null
    }
    const localizedName = (item: any) =>
      findCategoryTranslation(Array.isArray(item?.translations) ? item.translations : [], requestLocale)?.name || item?.name || ''
    const collectionLinks: CategoryCollectionLink[] = (await collectionLinksPromise)
      .filter((item: any) => item?.slug && item.slug !== collectionSlug)
      .map((item: any) => ({ slug: item.slug, parentSlug: item.parent_slug, name: localizedName(item) }))

    const footerSettings = await footerSettingsPromise
    return {
      props: {
        products,
        categories,
        footerSettings,
        brands,
        bookAuthors,
        bookGenres,
        bookPublishers,
        bookLanguages,
        subcategories,
        availableAttributes,
        availableGenders,
        availableFragranceTypes,
        categoryName: categoryInfo.name,
        categoryDescription: categoryInfo.description,
        totalCount,
        currentPage: Number(requestedPage),
        totalPages: Math.ceil(totalCount / pageSize),
        categoryType,
        categoryTypeSlug: categoryTypeFromApi || null,
        initialRouteSlug: routeSlug || '',
        landingSeo: pickLandingSeo(collectionData ? collectionData.translations : catData?.seo),
        collection: collectionData ? { slug: collectionData.slug, name: localizedName(collectionData) } : null,
        collectionLinks,
        ...(await serverSideTranslations(requestLocale, ['common'])),
      },
    }
  } catch (error) {
    // 404 от API (в т.ч. страница пагинации за пределами диапазона) — честный 404;
    // остальное пробрасываем, чтобы бот получил 500 и не выкинул страницу из индекса
    if (axios.isAxiosError(error) && error.response?.status === 404) {
      return { notFound: true }
    }
    throw error
  }
}
