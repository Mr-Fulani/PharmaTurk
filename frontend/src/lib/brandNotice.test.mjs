import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

import { RIGHTS_HOLDERS_PATH, showBrandNotice } from './brandNotice.js'

const read = (path) => readFile(new URL(`../../${path}`, import.meta.url), 'utf8')
const locales = {
  ru: JSON.parse(await read('public/locales/ru/common.json')),
  en: JSON.parse(await read('public/locales/en/common.json')),
}

test('строка о бренде — у товара с брендом, кроме лекарств, услуг, книг и заглушки «Другое»', () => {
  const brand = { name: 'Myvitamins', slug: 'myvitamins' }
  assert.equal(showBrandNotice({ productType: 'supplements', brand }), true)
  assert.equal(showBrandNotice({ productType: 'shoes', brand: { name: 'Nike', slug: 'nike' } }), true)
  for (const productType of ['medicines', 'uslugi', 'books']) {
    assert.equal(showBrandNotice({ productType, brand }), false, productType)
  }
  assert.equal(showBrandNotice({ productType: 'shoes', brand: null }), false)
  assert.equal(showBrandNotice({ productType: 'shoes', brand: { name: ' ', slug: 'x' } }), false)
  assert.equal(showBrandNotice({ productType: 'shoes', brand: { name: 'Другое', slug: 'other' } }), false)
})

test('тексты для правообладателей есть на обоих языках и ничего лишнего не обещают', () => {
  const keys = (locale) =>
    Object.keys(locales[locale]).filter((key) => /^(rights_|brand_notice_|footer_rights_holders$)/.test(key)).sort()
  assert.deepEqual(keys('ru'), keys('en'))
  assert.ok(keys('ru').length >= 15)
  for (const key of keys('ru')) {
    // Не «официальный партнёр/магазин» (кроме отрицания) и без обещанного срока ответа цифрой
    assert.doesNotMatch(locales.ru[key], /оригинал|гарант|в течение \d|\d+\s*(час|дн|рабоч)/i, key)
    assert.doesNotMatch(locales.en[key], /genuine|authentic|guarantee|within \d|\d+\s*(hour|day|business)/i, key)
  }
  assert.match(locales.ru.brand_notice_text, /не является официальным представителем/)
  assert.match(locales.en.brand_notice_text, /not an official representative/)
  assert.ok(locales.ru.rights_meta_title.length + ' | Mudaroba'.length <= 70)
  assert.ok(locales.ru.rights_meta_description.length <= 200)
  assert.ok(locales.en.rights_meta_description.length <= 200)
})

test('страница правообладателям: адрес, SEO, подвал, карта сайта, llms.txt', async () => {
  assert.equal(RIGHTS_HOLDERS_PATH, '/pravoobladatelyam')
  const page = await read('src/pages/pravoobladatelyam.tsx')
  assert.ok(page.includes('<SEO') && page.includes('canonical={RIGHTS_HOLDERS_PATH}'))
  assert.ok(page.includes('mailto:'))
  const footer = await read('src/components/Footer.tsx')
  assert.ok(footer.includes('href={RIGHTS_HOLDERS_PATH}'))
  const sitemap = await read('src/pages/sitemaps/[section].tsx')
  assert.ok(sitemap.includes("['/pravoobladatelyam', '/pravoobladatelyam',"))
  assert.ok((await read('public/llms.txt')).includes('https://mudaroba.com/pravoobladatelyam'))
})

test('карточка: строка о бренде не идёт в сниппет, товар вне площадок не отдаёт цену в разметке', async () => {
  const page = await read('src/pages/product/[[...slug]].tsx')
  assert.match(page, /<p data-nosnippet[^>]*>\s*\{t\('brand_notice_text'/)
  assert.ok(page.includes('marketplaceExcluded: body.marketplace_excluded === true'))
  assert.ok(page.includes("isService || isMedicine || marketplaceExcluded ? 'website' : 'product'"))
})
