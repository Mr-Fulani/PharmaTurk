import { GetServerSideProps } from 'next'
import { useTranslation } from 'next-i18next'
import { serverSideTranslations } from 'next-i18next/serverSideTranslations'

import SEO from '../components/SEO'
import { RIGHTS_HOLDERS_PATH } from '../lib/brandNotice'
import { fetchFooterSettings } from '../lib/footerSettings'

const FALLBACK_EMAIL = 'support@mudaroba.com'

export default function RightsHoldersPage({ email }: { email: string }) {
  const { t } = useTranslation('common')
  const sectionTitle = 'mt-8 text-xl font-bold text-main md:text-2xl'
  const paragraph = 'mt-3 text-base leading-relaxed text-main/80'

  return (
    <>
      <SEO
        title={t('rights_meta_title', 'Правообладателям')}
        description={t('rights_meta_description', 'Mudaroba не является официальным представителем брендов. Куда написать правообладателю и что указать в обращении о товарном знаке или авторских правах.')}
        canonical={RIGHTS_HOLDERS_PATH}
      />
      <main className="mx-auto min-h-screen max-w-3xl px-4 py-6 sm:px-6 sm:py-10">
        <div className="rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-5 shadow-sm sm:p-8">
          <h1 className="text-3xl font-bold text-main md:text-4xl">{t('rights_h1', 'Правообладателям')}</h1>
          <p className={paragraph}>{t('rights_lead', 'Страница для владельцев товарных знаков и авторских прав и их представителей.')}</p>

          <h2 className={sectionTitle}>{t('rights_about_title', 'Mudaroba и бренды')}</h2>
          <p className={paragraph}>{t('rights_about_p1', 'Mudaroba — независимый сайт. Мы не являемся официальным представителем, дистрибьютором или партнёром брендов, товары которых показаны в каталоге, и не связаны с их владельцами.')}</p>
          <p className={paragraph}>{t('rights_about_p2', 'Названия брендов и товарные знаки принадлежат их владельцам. На сайте они указаны только для того, чтобы назвать товар этого бренда.')}</p>
          <p className={paragraph}>{t('rights_about_p3', 'Заказ на сайте — это заявка менеджеру: товар под заявку закупается у продавца.')}</p>

          <h2 className={sectionTitle}>{t('rights_contact_title', 'Если вы считаете, что ваши права нарушены')}</h2>
          <p className={paragraph}>
            {t('rights_contact_before', 'Напишите нам на почту')}{' '}
            <a href={`mailto:${email}`} className="break-all font-semibold text-[var(--accent)] underline">{email}</a>
            {'. '}
            {t('rights_contact_after', 'В обращении укажите:')}
          </p>
          <ul className="mt-3 list-disc space-y-2 pl-5 text-base leading-relaxed text-main/80">
            <li>{t('rights_item_1', 'адрес страницы на mudaroba.com, о которой идёт речь;')}</li>
            <li>{t('rights_item_2', 'что именно нарушает ваши права: название, изображение или текст;')}</li>
            <li>{t('rights_item_3', 'чем подтверждаются ваши права — например, номер и страна регистрации товарного знака;')}</li>
            <li>{t('rights_item_4', 'кто вы — правообладатель или его представитель (представителю нужен документ о полномочиях) — и как с вами связаться.')}</li>
          </ul>

          <h2 className={sectionTitle}>{t('rights_action_title', 'Что мы сделаем')}</h2>
          <p className={paragraph}>{t('rights_action_p1', 'Мы рассматриваем каждое обращение. Если оно обосновано, уберём с сайта карточку товара или спорный материал — название, фото или текст — и сообщим вам об этом.')}</p>
          <p className={paragraph}>{t('rights_action_p2', 'Если сведений недостаточно, попросим их уточнить.')}</p>
        </div>
      </main>
    </>
  )
}

export const getServerSideProps: GetServerSideProps = async (ctx) => {
  const footer = await fetchFooterSettings()
  return {
    props: {
      email: (footer.email || '').trim() || FALLBACK_EMAIL,
      ...(await serverSideTranslations(ctx.locale ?? 'ru', ['common'])),
    },
  }
}
