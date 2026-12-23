from unittest.mock import patch

import pytest

from apps.orders import chat_text


@pytest.fixture(autouse=True)
def later():
    """Отложенные задачи чата заявок (сворачивание текста, удаление сообщения) в очередь не ставятся.

    Возвращает подмену: её вызовы — (имя задачи, *аргументы); original — настоящая функция.
    """
    original = chat_text._later
    with patch("apps.orders.chat_text._later") as mock:
        mock.original = original
        yield mock
