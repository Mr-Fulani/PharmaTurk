"""DB-free regressions for scraper proxy TLS policy."""

import certifi
import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

from apps.scrapers.base.scraper import BaseScraper
from apps.scrapers.parsers.flo import FloParser
from apps.scrapers.parsers.zara import ZaraParser

# Любой читаемый PEM: проверяется передача пути, а не содержимое.
PROXY_CA = certifi.where()
PROXY_URL = "http://user-customer-country-tr:password@gate.decodo.com:7000"


@override_settings(SCRAPER_PROXY_CA_BUNDLE=PROXY_CA)
def test_proxy_ca_bundle_is_explicitly_propagated():
    assert BaseScraper._resolve_proxy_ca_bundle() == PROXY_CA


@override_settings(SCRAPER_PROXY_CA_BUNDLE="")
def test_proxy_defaults_to_system_certificate_verification():
    assert (BaseScraper._resolve_proxy_ca_bundle() or True) is True


@override_settings(SCRAPER_PROXY_URL=PROXY_URL, SCRAPER_PROXY_CA_BUNDLE="/nonexistent/ca.crt")
def test_unreadable_proxy_ca_is_rejected_before_transport_setup():
    with pytest.raises(ImproperlyConfigured, match="readable CA file"):
        FloParser(use_proxy=True)


@override_settings(SCRAPER_PROXY_URL=PROXY_URL, SCRAPER_PROXY_CA_BUNDLE="")
def test_proxy_without_ca_keeps_system_verification(monkeypatch):
    captured = {}

    class Client:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.headers = {}

        def close(self):
            return None

    monkeypatch.setattr("apps.scrapers.base.scraper.httpx.Client", Client)

    parser = FloParser(use_proxy=True)
    try:
        assert captured["proxy"] == PROXY_URL
        assert captured["verify"] is True
    finally:
        parser.__exit__(None, None, None)


@override_settings(SCRAPER_PROXY_URL=PROXY_URL, SCRAPER_PROXY_CA_BUNDLE=PROXY_CA)
def test_zara_warmup_and_ajax_share_proxy_ca(monkeypatch):
    httpx_kwargs = {}

    class HttpxClient:
        def __init__(self, **kwargs):
            httpx_kwargs.update(kwargs)
            self.headers = {}

        def close(self):
            return None

    class RequestsSession:
        def __init__(self):
            self.headers = {}
            self.proxies = {}
            self.verify = True

        def close(self):
            return None

    ajax_session = RequestsSession()
    monkeypatch.setattr("apps.scrapers.base.scraper.httpx.Client", HttpxClient)
    monkeypatch.setattr(
        "apps.scrapers.parsers.zara.requests.Session",
        lambda: ajax_session,
    )

    parser = ZaraParser(use_proxy=True)
    try:
        assert httpx_kwargs["verify"] == PROXY_CA
        assert ajax_session.proxies["https"] == PROXY_URL
        assert ajax_session.verify == PROXY_CA
    finally:
        parser.__exit__(None, None, None)


@override_settings(
    SCRAPER_PROXY_URL=PROXY_URL,
    SCRAPER_PROXY_CA_BUNDLE="",
    FLO_WEB_UNLOCKER_ENABLED=False,
)
def test_flo_card_check_goes_through_proxy_when_unlocker_is_off(monkeypatch):
    """Карточка и Список просят Web Unlocker, но он выключен — FLO идёт через обычный прокси."""
    captured = {}

    class Client:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.headers = {}

        def close(self):
            return None

    monkeypatch.setattr("apps.scrapers.base.scraper.httpx.Client", Client)

    parser = FloParser(use_proxy=True, use_web_unlocker=True)
    try:
        assert parser.web_unlocker is None
        assert captured["proxy"] == PROXY_URL
    finally:
        parser.__exit__(None, None, None)
