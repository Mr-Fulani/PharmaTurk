import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

// Решение владельца 31.12.2026 (замечание Merchant Center «Искажение фактов»): на сайте нет
// неподтверждаемых обещаний, срок возврата денег один, адрес как в кабинете Google.
const read = (path) => readFile(new URL(`../../${path}`, import.meta.url), 'utf8')
const locales = {
  ru: JSON.parse(await read('public/locales/ru/common.json')),
  en: JSON.parse(await read('public/locales/en/common.json')),
}

test('срок возврата денег один — 5–10 рабочих дней', async () => {
  assert.match(locales.ru.return_step_3_text, /5–10 рабочих дней/)
  assert.match(locales.en.return_step_3_text, /5–10 business days/)
  for (const locale of ['ru', 'en']) {
    for (const [key, value] of Object.entries(locales[locale])) {
      if (/^returns?_/.test(key)) assert.doesNotMatch(value, /3\s*[-–]\s*5/, `${locale}.${key}`)
    }
  }
  assert.doesNotMatch(await read('src/pages/returns/index.tsx'), /3\s*[-–]\s*5 дн/)
})

test('адрес в подвале — как в кабинете Google, на обоих языках', () => {
  assert.equal(locales.ru.footer_location, 'Beyazıt, Fatih, Стамбул 34126, Турция')
  assert.equal(locales.en.footer_location, 'Beyazıt, Fatih, Istanbul 34126, Türkiye')
})

test('описание страницы бренда не обещает «оригинальные товары»', async () => {
  assert.doesNotMatch(locales.ru.brand_meta_description_suffix, /оригинал/i)
  assert.doesNotMatch(locales.en.brand_meta_description_suffix, /original|genuine|authentic/i)
  assert.doesNotMatch(await read('src/pages/brand/[slug].tsx'), /оригинальные товары/)
})

test('о лекарствах сайт говорит «сведения справочные», а не «не продаёт»', async () => {
  const files = [
    'public/locales/ru/common.json', 'public/locales/en/common.json', 'public/llms.txt',
    'src/content/turkishPharmacy.js', 'src/content/blog/articles.js', 'src/lib/drugGroup.js',
    'src/components/HomeFactsBlock.tsx', 'src/components/HowToOrderGuide.tsx', 'src/components/DrugGroupView.tsx',
    'src/pages/how-to-order-medicines.tsx', 'src/pages/product/[[...slug]].tsx',
  ]
  // Строки кода без комментариев: в комментариях разработчика прежняя формулировка допустима
  const banned = /не прода[её]т лекарств|лекарства не прода|лекарства сайт не прода|does not sell medicines|medicines are not sold/i
  for (const file of files) {
    const code = (await read(file)).split('\n').filter((line) => !/^\s*(\/\/|\*|\{\/\*)/.test(line)).join('\n')
    assert.doesNotMatch(code, banned, file)
  }
  assert.equal(locales.ru.medicine_disclaimer_line1, 'Сведения о лекарствах на сайте справочные.')
  assert.equal(locales.en.medicine_disclaimer_line1, 'Medicine pages on the site are for reference only.')
  for (const key of ['hto_disclaimer', 'home_facts_medicines_text', 'drug_faq_order_a']) {
    assert.match(locales.ru[key], /^Сведения о лекарствах на сайте справочные/, key)
    assert.match(locales.en[key], /^Medicine pages on the site are for reference only/, key)
  }
})

test('«Конфиденциальность»: без «не передаём третьим лицам», с почтой для обращений', () => {
  assert.doesNotMatch(locales.ru.privacy_secure_desc, /третьим лицам/)
  assert.doesNotMatch(locales.en.privacy_secure_desc, /third parties/)
  assert.match(locales.ru.privacy_info_desc, /support@mudaroba\.com/)
  assert.match(locales.en.privacy_info_desc, /support@mudaroba\.com/)
})

test('страницы не обещают «оригинальные препараты», «официальных дистрибьюторов», «безопасную оплату»', async () => {
  // Решение владельца 01.01.2027: правятся только страницы; шаблон описаний карточек не трогаем.
  const banned = /оригинальн\w* препарат|официальн\w* дистрибьютор|лицензированн\w* аптек|безопасная оплата|100% защита|256-бит|original medicines|official distributors|licensed (turkish )?pharmac|authentic sourcing|secure payment/i
  for (const file of ['src/pages/[slug].tsx', 'src/pages/delivery/index.tsx', 'src/content/istanbulDelivery.js', 'src/components/HowToOrderGuide.tsx']) {
    assert.doesNotMatch(await read(file), banned, file)
  }
  for (const locale of ['ru', 'en']) {
    for (const key of ['hto_source_turkey_text', 'payment_methods', 'payment_cards', 'delivery_payment_text1', 'delivery_payment_text2', 'delivery_payment_security']) {
      assert.doesNotMatch(locales[locale][key], banned, `${locale}.${key}`)
    }
  }
  assert.equal(locales.ru.payment_methods, 'Оплата')
  assert.equal(locales.en.payment_methods, 'Payment')
  // Оплату картой через менеджера сайт принимает (ответ владельца 31.12.2026) — строка остаётся
  assert.equal(locales.ru.payment_cards, 'Банковские карты и переводы')
})
