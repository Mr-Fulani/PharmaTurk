"""Фото товара в админке — как на карточке сайта: главное фото, иначе галерея, с учётом раздела.

Позиции заказа, состав в списке заявок, позиции Списка (корзины), «Превью медиа» на странице товара.
"""

from decimal import Decimal
from itertools import count

import pytest
from django.contrib.admin.sites import AdminSite
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.catalog.admin_links import product_photo_url
from apps.catalog.admin_media import main_media_preview_html
from apps.catalog.domain_sync import domain_models
from apps.catalog.models import (
    MedicineProduct,
    MedicineProductImage,
    Product,
    ProductImage,
    SupplementProduct,
    SupplementProductImage,
)
from apps.orders.admin import CartItemAdmin, CartItemInline, OrderAdmin, OrderItemInline
from apps.orders.models import Cart, CartItem, Order, OrderItem
from apps.users.models import User

_seq = count(1)


def _product(product_type="medicines", **extra):
    n = next(_seq)
    data = dict(name=f"Фото {n}", slug=f"ph-{n}-tovar", product_type=product_type, price=Decimal("100"), currency="RUB")
    data.update(extra)
    return Product.objects.create(**data)


def _medicine_with_gallery(*urls):
    """Лекарство без своего фото у Product: фото только в галерее раздела (как у парсерных карточек)."""
    product = _product("medicines")
    medicine = MedicineProduct.objects.get(base_product=product)
    MedicineProductImage.objects.bulk_create([
        MedicineProductImage(product=medicine, image_url=url, sort_order=i) for i, url in enumerate(urls)
    ])
    return product


def _order():
    n = next(_seq)
    return Order.objects.create(
        number=f"PH{n:06d}", total_amount=Decimal("1"), currency="RUB",
        contact_name="Клиент", contact_phone="+79990001122", payment_method="manager",
    )


def _order_item(product, order=None):
    return OrderItem.objects.create(
        order=order or _order(), product=product, product_name="Товар", price=Decimal("1"), quantity=1, total=Decimal("1"),
    )


def _request(rf):
    request = rf.get("/")
    request.user = User(is_superuser=True, is_staff=True)
    return request


@pytest.mark.django_db
def test_photo_order_main_then_gallery_then_section():
    with_main = _product(main_image="https://img.example.test/main.jpg")
    ProductImage.objects.create(product=with_main, image_url="https://img.example.test/g.jpg")
    assert product_photo_url(with_main) == "https://img.example.test/main.jpg"

    # Галерея товара: «главная» картинка важнее порядка
    gallery = _product()
    ProductImage.objects.create(product=gallery, image_url="https://img.example.test/first.jpg", sort_order=0)
    ProductImage.objects.create(product=gallery, image_url="https://img.example.test/marked.jpg", sort_order=1, is_main=True)
    assert product_photo_url(gallery) == "https://img.example.test/marked.jpg"

    # У товара своего фото нет — первое фото галереи раздела (лекарства)
    medicine = _medicine_with_gallery("https://img.example.test/m1.jpg", "https://img.example.test/m2.jpg")
    assert product_photo_url(medicine) == "https://img.example.test/m1.jpg"

    # Главное фото записи раздела важнее её галереи
    MedicineProduct.objects.filter(base_product=medicine).update(main_image="https://img.example.test/m-main.jpg")
    assert product_photo_url(Product.objects.get(pk=medicine.pk)) == "https://img.example.test/m-main.jpg"

    assert product_photo_url(_product()) == ""
    assert product_photo_url(None) == ""


@pytest.mark.django_db
def test_supplement_gallery_is_used():
    product = _product("supplements")
    supplement = SupplementProduct.objects.get(base_product=product)
    SupplementProductImage.objects.bulk_create([
        SupplementProductImage(product=supplement, image_url="https://img.example.test/s.jpg"),
    ])
    assert product_photo_url(product) == "https://img.example.test/s.jpg"


@pytest.mark.django_db
def test_order_item_inline_shows_section_gallery_without_query_per_item(rf):
    order = _order()
    for i in range(3):
        _order_item(_medicine_with_gallery(f"https://img.example.test/{i}.jpg"), order)
    _order_item(_product("supplements"), order)
    inline = OrderItemInline(Order, AdminSite())

    with CaptureQueriesContext(connection) as queries:
        rows = list(inline.get_queryset(_request(rf)).filter(order=order))
        html = "".join(str(inline.item_preview(row)) for row in rows)

    assert len(rows) == 4
    for i in range(3):
        assert f'src="https://img.example.test/{i}.jpg"' in html
    assert html.count("—") == 1  # у БАДа фото нет нигде
    # позиции + галереи товаров + записи разделов (по запросу на тип) + галереи найденных записей
    assert len(queries) == 2 + len(domain_models()) + 2


@pytest.mark.django_db
def test_order_list_items_summary_shows_section_gallery(rf):
    order = _order()
    _order_item(_medicine_with_gallery("https://img.example.test/list-med.jpg"), order)
    supplement = _product("supplements")
    SupplementProductImage.objects.bulk_create([SupplementProductImage(
        product=SupplementProduct.objects.get(base_product=supplement), image_url="https://img.example.test/list-sup.jpg",
    )])
    _order_item(supplement, order)
    admin = OrderAdmin(Order, AdminSite())

    rows = {o.pk: str(admin.items_summary(o)) for o in admin.get_queryset(_request(rf))}

    assert 'src="https://img.example.test/list-med.jpg"' in rows[order.pk]
    assert 'src="https://img.example.test/list-sup.jpg"' in rows[order.pk]


@pytest.mark.django_db
def test_cart_items_show_photo_without_query_per_item(rf):
    cart = Cart.objects.create(session_key="ph-cart")
    for i in range(3):
        CartItem.objects.create(
            cart=cart, product=_medicine_with_gallery(f"https://img.example.test/c{i}.jpg"), quantity=1, price=Decimal("1"),
        )
    request = _request(rf)
    inline = CartItemInline(Cart, AdminSite())
    admin = CartItemAdmin(CartItem, AdminSite())

    assert "item_preview" in inline.fields and "item_preview" in admin.list_display
    for source in (inline, admin):
        with CaptureQueriesContext(connection) as queries:
            html = "".join(str(source.item_preview(row)) for row in source.get_queryset(request))
        for i in range(3):
            assert f'src="https://img.example.test/c{i}.jpg"' in html
        assert len(queries) == 2 + len(domain_models()) + 1


@pytest.mark.django_db
def test_product_page_preview_falls_back_to_gallery_with_note():
    product = _medicine_with_gallery("https://img.example.test/page.jpg")
    medicine = MedicineProduct.objects.get(base_product=product)

    for obj in (product, medicine):
        html = str(main_media_preview_html(obj, ""))
        assert 'src="https://img.example.test/page.jpg"' in html
        assert "Главное фото не задано" in html

    # Заданное главное фото — как раньше, без подписи
    html = str(main_media_preview_html(product, "https://img.example.test/own.jpg"))
    assert 'src="https://img.example.test/own.jpg"' in html and "Главное фото не задано" not in html
    assert str(main_media_preview_html(_product(), "")) == "Нет медиа"
