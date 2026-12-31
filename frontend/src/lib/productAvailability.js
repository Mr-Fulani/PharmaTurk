const SCHEMA_AVAILABILITY_BY_STATUS = {
  backorder: 'https://schema.org/BackOrder',
  preorder: 'https://schema.org/PreOrder',
  out_of_stock: 'https://schema.org/OutOfStock',
  discontinued: 'https://schema.org/Discontinued',
}

export function resolveSchemaAvailability({
  availabilityStatus,
  isAvailable,
  variantAvailable,
  variantStockQuantity,
}) {
  const explicit = SCHEMA_AVAILABILITY_BY_STATUS[String(availabilityStatus || '')]
  if (explicit) return explicit
  if (
    isAvailable === false ||
    variantAvailable === false ||
    variantStockQuantity === 0
  ) {
    return 'https://schema.org/OutOfStock'
  }
  return 'https://schema.org/InStock'
}

// Offer (цена + наличие) в JSON-LD только там, где товар реально можно купить.
// Медикаменты сайт не продаёт (дисклеймер на карточке, кнопки корзины нет) —
// Offer противоречил бы контенту страницы (YMYL).
// Бренд с галочкой «Не выгружать на товарные площадки» (marketplaceExcluded, Myvitamins): без Offer
// Google не берёт товар со страницы в Покупки; обычная выдача остаётся, но без цены в сниппете.
export function canPublishSchemaOffer({ price, isMedicine, isSupplement, canAddToCart, marketplaceExcluded = false }) {
  if (!price || isMedicine || marketplaceExcluded) return false
  if (isSupplement && canAddToCart !== true) return false
  return true
}

// Google требует у Product (и Drug — его подтипа) хотя бы offers, review или aggregateRating:
// без них 222 лекарства в Search Console были «недопустимым значением» (25.10.2026). Цену в
// разметку лекарств не ставим (решение владельца), поэтому такую разметку не выводим вовсе.
export function shouldPublishProductSchema({ type, hasOffer, hasRating }) {
  if (type !== 'Product' && type !== 'Drug') return true
  return Boolean(hasOffer || hasRating)
}

// Google: sku не длиннее 50 символов и без пробелов. Короткий slug не трогаем, чтобы не
// менять идентификатор уже проиндексированных товаров; длинный заменяем на тип + id.
export function resolveSchemaSku({ slug, productType, id }) {
  const value = String(slug || '')
  if (value && value.length <= 50 && !/\s/.test(value)) return value
  return `${productType}-${id}`
}

// Страны доставки в разметке и Merchant Center (решение владельца 28.10.2026):
// Казахстан, Узбекистан, Азербайджан, Турция, ОАЭ, США и страны ЕС.
const EU_COUNTRIES = [
  'AT', 'BE', 'BG', 'HR', 'CY', 'CZ', 'DK', 'EE', 'FI', 'FR', 'DE', 'GR', 'HU', 'IE',
  'IT', 'LV', 'LT', 'LU', 'MT', 'NL', 'PL', 'PT', 'RO', 'SK', 'SI', 'ES', 'SE',
]
export const SCHEMA_SHIPPING_COUNTRIES = ['KZ', 'UZ', 'AZ', 'TR', 'AE', 'US', ...EU_COUNTRIES]

// TD-048: Merchant Center принимает ставку доставки только в валюте страны назначения
// («Неправильная валюта в информации о доставке» у 8,36 тыс. товаров: ставка в рублях для стран,
// где рубль не ходит, а России в списке нет). Поэтому в разметку идут только те страны из списка
// владельца, чья валюта совпадает с валютой цены; для рублей таких нет — блок доставки не выводим.
const NON_EURO_EU_COUNTRIES = ['CZ', 'DK', 'HU', 'PL', 'RO', 'SE']
const SHIPPING_COUNTRIES_BY_CURRENCY = {
  USD: ['US'],
  EUR: EU_COUNTRIES.filter((code) => !NON_EURO_EU_COUNTRIES.includes(code)),
  TRY: ['TR'],
  KZT: ['KZ'],
}

// Доставка 7–14 дней (сборка заказа 1–2 дня + в пути 6–12), 5 $ в валюте цены Offer:
// Google требует ту же валюту, что у price, и чтобы это была валюта страны назначения (TD-048). Суммы по валютам — из resolve
// (shipping_rates, по курсу сайта); у мебели, лекарств и услуг их нет — без доставки.
// БАДы (решение владельца 09.11.2026): в разметке срок авиа — 3–7 дней (сборка 1–2 + в пути 2–5),
// ставка та же.
export function buildSchemaShippingDetails(shippingRates, currency, { supplement = false } = {}) {
  const code = String(currency || '').toUpperCase()
  const value = shippingRates?.[code]
  const countries = SHIPPING_COUNTRIES_BY_CURRENCY[code]
  if (!value || !countries) return undefined
  const days = (minValue, maxValue) => ({ '@type': 'QuantitativeValue', minValue, maxValue, unitCode: 'DAY' })
  return {
    '@type': 'OfferShippingDetails',
    shippingRate: { '@type': 'MonetaryAmount', value: Number(value), currency: code },
    shippingDestination: countries.map((addressCountry) => ({ '@type': 'DefinedRegion', addressCountry })),
    deliveryTime: { '@type': 'ShippingDeliveryTime', handlingTime: days(1, 2), transitTime: supplement ? days(2, 5) : days(6, 12) },
  }
}

// Все фото товара для Merchant Center (поле «изображения на предложение»): главное первым,
// без повторов, не больше 10.
export function buildSchemaImages(urls, max = 10) {
  return [...new Set((urls || []).filter(Boolean))].slice(0, max)
}

/** Картинка лежит на нашем домене (mudaroba.com или его поддомен, например cdn.). */
export function isOwnDomainImage(url, siteUrl) {
  try {
    const host = new URL(url).hostname.toLowerCase()
    const own = new URL(siteUrl).hostname.toLowerCase()
    return host === own || host.endsWith(`.${own}`)
  } catch {
    return false
  }
}

/**
 * Картинки для JSON-LD: свои (копии в R2 через proxy-media) — первыми. Если своих хотя бы две,
 * галерея уже скопирована, и чужой CDN (img-lcwaikiki.mncdn.com и т. п.) — это дубль главного
 * фото: его не отдаём. Своих меньше двух (галерея ещё на чужом CDN) — чужие остаются после своих,
 * чтобы Merchant Center не потерял ракурсы.
 * ТЗ «SEO и видимость в ИИ-поиске», задача 7; сам прокси и картинки в интерфейсе не меняются.
 */
export function preferOwnDomainImages(urls, siteUrl) {
  const list = (urls || []).filter(Boolean)
  const own = list.filter((url) => isOwnDomainImage(url, siteUrl))
  if (own.length >= 2) return own
  return [...own, ...list.filter((url) => !isOwnDomainImage(url, siteUrl))]
}

/**
 * og:image: своя картинка как есть, чужая — первая своя из кандидатов (кроме GIF), если такая
 * есть.
 */
export function pickOwnDomainImage(primary, candidates, siteUrl) {
  if (!primary || isOwnDomainImage(primary, siteUrl)) return primary
  return (candidates || []).find((url) => url && !/\.gif\b/i.test(url) && isOwnDomainImage(url, siteUrl)) || primary
}

/**
 * Превью ссылки (og:image, twitter:image, «Поделиться»): наша картинка — всегда JPEG до 800 px
 * через proxy-media. WebP и тяжёлые оригиналы показывают не все мессенджеры (после замены фото
 * на .webp превью пропадало, 18.11.2026). Чужие адреса, GIF и видео не трогаем.
 */
export function linkPreviewImage(url, siteUrl) {
  try {
    if (!url || !isOwnDomainImage(url, siteUrl)) return url
    const parsed = new URL(url)
    const site = new URL(siteUrl)
    let path = ''
    if (/\/proxy-media\/?$/.test(parsed.pathname)) path = parsed.searchParams.get('path') || ''
    else if (parsed.hostname.toLowerCase() === `cdn.${site.hostname.toLowerCase()}`) path = decodeURIComponent(parsed.pathname.replace(/^\/+/, ''))
    if (!/\.(jpe?g|png|webp)$/i.test(path)) return url
    return `${site.origin}/api/catalog/proxy-media/?path=${encodeURIComponent(path)}&max_width=800&format=jpeg`
  } catch {
    return url
  }
}

// Условия страницы /returns: 14 дней с момента получения, возврат почтой, обратную
// доставку оплачивает покупатель (магазин берёт её на себя только при браке).
// Страны — прежние и все страны доставки.
export const SCHEMA_RETURN_POLICY = {
  '@type': 'MerchantReturnPolicy',
  applicableCountry: [...new Set(['RU', 'BY', 'GE', 'TR', 'GB', 'US', ...SCHEMA_SHIPPING_COUNTRIES])],
  returnPolicyCategory: 'https://schema.org/MerchantReturnFiniteReturnWindow',
  merchantReturnDays: 14,
  returnMethod: 'https://schema.org/ReturnByMail',
  returnFees: 'https://schema.org/ReturnFeesCustomerResponsibility',
}

// Платный доступ к источнику (прокси или Web Unlocker) исчерпан или приостановлен.
// Заказ — заявка менеджеру, онлайн-оплаты нет: покупку не блокируем, цену уточнит
// менеджер.
export const MANAGER_PRICE_REFRESH_ERROR = 'paid_access_unavailable'

export function sourceRefreshNeedsManagerPrice(state) {
  return state?.status === 'failed' && state.error_code === MANAGER_PRICE_REFRESH_ERROR
}

export function sourceRefreshBlocksPurchase(state) {
  return state?.status === 'failed' && !sourceRefreshNeedsManagerPrice(state)
}
