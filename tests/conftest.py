import httpx
import pytest


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """No test reaches a real host (Powens included): a PowensClient without a fake transport fails loudly."""

    def refuse(self, request):
        raise AssertionError(f"test tried a real request: {request.method} {request.url.host}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
