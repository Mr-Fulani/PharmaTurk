"""Фото позиций в профиле покупателя и в Списке — по правилу карточки сайта (как product_photo_url в админке).

У парсерных лекарств и БАДов фото лежит только в галерее раздела, у общего Product его нет.
"""

from decimal import Decimal
from itertools import count

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from apps.catalog.models import MedicineProduct, MedicineProductImage, Product, ProductImage
from apps.orders.models import Cart, CartItem, Order, OrderItem
from apps.orders.serializers import CartItemSerializer
from apps.orders.views import _get_cart_with_prefetch
from apps.users.models import User

_seq = count(1)


def _medicine_with_gallery(url):
    n = next(_seq)
    product = Product.objects.create(
        name=f"Лекарство {n}", slug=f"api-ph-{n}", product_type="medicines", price=Decimal("100"), currency="RUB",
    )
    MedicineProductImage.objects.create(product=MedicineProduct.objects.get(base_product=product), image_url=url)
    return product


def _order(user, products):
    n = next(_seq)
    order = Order.objects.create(
        user=user, number=f"API{n:06d}", total_amount=Decimal("1"), currency="RUB",
        contact_name="Клиент", contact_phone="+79990001122", payment_method="manager",
    )
    for product in products:
        OrderItem.objects.create(
            order=order, product=product, product_name="Товар", price=Decimal("1"), quantity=1, total=Decimal("1"),
        )
    return order


def _photo_queries(ctx) -> int:
    return sum("image" in q["sql"] for q in ctx.captured_queries)


@pytest.mark.django_db
def test_profile_orders_show_section_gallery_photo_without_query_per_item():
    user = User.objects.create_user(username="api-photo", email="api-photo@example.test", password="x")
    client = APIClient()
    client.force_authenticate(user=user)
    _order(user, [_medicine_with_gallery("https://img.example.test/one.jpg")])
    client.get("/api/orders/orders")  # курсы валют и прочее, что грузится один раз
    with CaptureQueriesContext(connection) as single:
        assert client.get("/api/orders/orders").status_code == 200

    own = Product.objects.create(name="Свой", slug="api-own", product_type="medicines", price=Decimal("1"), currency="RUB")
    ProductImage.objects.create(product=own, image_url="https://img.example.test/own.jpg")
    order = _order(user, [_medicine_with_gallery(f"https://img.example.test/m{i}.jpg") for i in range(4)] + [own])
    with CaptureQueriesContext(connection) as many:
        response = client.get("/api/orders/orders")

    items = next(o for o in response.data if o["number"] == order.number)["items"]
    urls = [item["product_image_url"] for item in items]
    for i in range(4):
        assert any(url and url.endswith(f"/m{i}.jpg") for url in urls)
    assert any(url and url.endswith("/own.jpg") for url in urls)
    # Запросы фото (галереи, записи разделов) не растут с числом позиций
    assert _photo_queries(many) == _photo_queries(single) > 0

    for url in (f"/api/orders/orders/{order.pk}", f"/api/orders/orders/by-number/{order.number}"):
        data = client.get(url).data
        assert all(item["product_image_url"] for item in data["items"])


@pytest.mark.django_db
def test_cart_item_shows_section_gallery_photo():
    cart = Cart.objects.create(session_key="api-photo-cart")
    CartItem.objects.create(
        cart=cart, product=_medicine_with_gallery("https://img.example.test/cart.jpg"), quantity=1, price=Decimal("1"),
    )
    item = _get_cart_with_prefetch(cart).items.all()[0]

    assert CartItemSerializer(item).data["product_image_url"].endswith("/cart.jpg")
