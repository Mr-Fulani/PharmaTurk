import { CATEGORY_OG_SLUGS } from './categoryOgImages.js'

/**
 * Картинка-превью сайта по умолчанию (og:image, 1200×630, JPEG): русская — для ru, английская — для en.
 * Исходник и пересборка — docs/images/og-default/README.md.
 */
export function defaultOgImagePath(locale) {
  return locale === 'en' ? '/og-default-en.jpg' : '/og-default.jpg'
}

export function defaultOgImageAlt(locale) {
  return locale === 'en'
    ? 'Mudaroba: medicines, supplements and goods from Turkey delivered to Russia, the CIS and worldwide'
    : 'Mudaroba: лекарства, БАДы и товары из Турции с доставкой в Россию, СНГ и по всему миру'
}

/**
 * robots для индексируемых страниц: разрешаем Google показывать большую картинку-превью
 * (в том числе в ответах ИИ), полный сниппет и превью видео. На noindex-страницах — свой robots.
 */
export const INDEXABLE_ROBOTS = 'max-image-preview:large, max-snippet:-1, max-video-preview:-1'

/**
 * Превью раздела 1200×630 по главному разделу (подразделы и подборки берут картинку своего
 * главного раздела). Нет картинки — null. Сборка — docs/images/og-categories/README.md.
 */
export function categoryOgImagePath(rootSlug, locale) {
  if (!rootSlug || !CATEGORY_OG_SLUGS.includes(rootSlug)) return null
  return `/og/categories/${rootSlug}-${locale === 'en' ? 'en' : 'ru'}.jpg`
}
