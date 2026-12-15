import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient


BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Importing the application must not require configuration or create a Gemini client.
os.environ.pop("GEMINI_API_KEY", None)
import main  # noqa: E402


class FakeGeminiClient:
    def __init__(self, response_text=None, error=None):
        self.response_text = response_text
        self.error = error
        self.calls = []
        self.models = self

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return SimpleNamespace(text=self.response_text)


@pytest.fixture(autouse=True)
def reset_application_state(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("RATE_LIMIT_PER_MINUTE", raising=False)
    monkeypatch.delenv("RATE_LIMIT_PER_DAY", raising=False)
    main.reset_rate_limiter()
    with main._client_lock:
        main._client = None
    yield
    main.reset_rate_limiter()


@pytest.fixture
def client():
    return TestClient(main.app)


@pytest.fixture
def fake_client(monkeypatch):
    def install(response_text='{"ok": true}', error=None):
        fake = FakeGeminiClient(response_text=response_text, error=error)
        monkeypatch.setattr(main, "get_gemini_client", lambda: fake)
        return fake

    return install


@pytest.fixture
def forbid_gemini(monkeypatch):
    def fail_if_called():
        pytest.fail("Gemini client was accessed before request validation completed")

    monkeypatch.setattr(main, "get_gemini_client", fail_if_called)
