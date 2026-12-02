"""Общие ошибки при обращении к внешним HTTP-источникам."""

from urllib.parse import urlparse


class ExternalAccessBlockedError(RuntimeError):
    """Внешний источник явно отклонил авторизацию или доступ."""

    def __init__(
        self,
        message: str = "",
        *,
        source: str = "",
        status_code: int = 0,
        url: str = "",
    ):
        self.source = source
        self.status_code = status_code
        self.url = url
        if message:
            super().__init__(message)
            return
        host = urlparse(url).netloc or url
        reason = "отклонил авторизацию" if status_code in (401, 407) else "запретил доступ"
        super().__init__(f"{source} {reason} (HTTP {status_code}, {host})")


class SourceRateLimitedError(ExternalAccessBlockedError):
    """Источник ограничил частоту запросов (HTTP 429/503), и повторы с ожиданием не помогли.

    Временное состояние магазина, а не поломка парсера: задача останавливается с понятной
    причиной, повтор — позже.
    """

    def __init__(self, *, source: str, status_code: int, url: str, attempts: int):
        host = urlparse(url).netloc or url
        super().__init__(
            f"{source}: магазин ограничил запросы (HTTP {status_code}, {host}) — "
            f"{attempts} попытки с ожиданием не помогли, повторите позже",
            source=source,
            status_code=status_code,
            url=url,
        )


class PaidAccessUnavailableError(ExternalAccessBlockedError):
    """Платный провайдер доступа (прокси или Web Unlocker) отказал сам, а не магазин.

    Лимит зоны исчерпан, зона приостановлена, кончился баланс или отозван
    токен. Запрос не дошёл до источника — о товаре он ничего не говорит.
    """


def raise_for_blocked_status(*, status_code: int, url: str, source: str) -> None:
    """Преобразует отказ источника или прокси в единую ошибку доступа."""
    if status_code in (401, 403, 407):
        raise ExternalAccessBlockedError(
            source=source,
            status_code=status_code,
            url=url,
        )
