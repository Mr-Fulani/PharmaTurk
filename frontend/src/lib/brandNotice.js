// Страница для правообладателей и строка на карточке товара «не официальный представитель бренда».
export const RIGHTS_HOLDERS_PATH = '/pravoobladatelyam'

// Бренд-заглушка парсеров («Другое») — не бренд.
const PLACEHOLDER_BRAND_SLUGS = ['other']
// У лекарств «бренд» — производитель, у них свои пометки; у услуг и книг бренда на карточке нет.
const TYPES_WITHOUT_NOTICE = ['medicines', 'uslugi', 'books']

/** Показывать ли на карточке строку «Mudaroba не является официальным представителем бренда». */
export function showBrandNotice({ productType, brand }) {
  if (TYPES_WITHOUT_NOTICE.includes(String(productType || ''))) return false
  if (!brand || !String(brand.name || '').trim()) return false
  return !PLACEHOLDER_BRAND_SLUGS.includes(String(brand.slug || '').toLowerCase())
}
