import base64
import os
import subprocess
import sys

import pytest
from google.genai import errors as genai_errors

import main


def test_route_is_api_analyze_and_old_route_is_missing(client, fake_client):
    fake_client()

    assert client.post("/api/analyze", json={"text": "Oil change $80"}).status_code == 200
    assert client.post("/analyze", json={"text": "Oil change $80"}).status_code in (404, 405)


@pytest.mark.parametrize("payload", [None, {}])
def test_empty_body_returns_400_without_accessing_gemini(client, forbid_gemini, payload):
    response = client.post("/api/analyze") if payload is None else client.post("/api/analyze", json=payload)

    assert response.status_code == 400


def test_bad_base64_returns_400_without_accessing_gemini(client, forbid_gemini):
    response = client.post("/api/analyze", json={"file_base64": "not valid %%%"})

    assert response.status_code == 400


def test_empty_decoded_file_returns_400_without_accessing_gemini(client, forbid_gemini):
    response = client.post("/api/analyze", json={"file_base64": ""})

    assert response.status_code == 400


def test_disallowed_media_type_returns_400_without_accessing_gemini(client, forbid_gemini):
    response = client.post(
        "/api/analyze",
        json={"file_base64": base64.b64encode(b"quote").decode(), "media_type": "text/plain"},
    )

    assert response.status_code == 400


def test_oversized_text_returns_413_without_accessing_gemini(client, forbid_gemini):
    response = client.post("/api/analyze", json={"text": "x" * (main.MAX_TEXT_CHARS + 1)})

    assert response.status_code == 413


def test_oversized_base64_string_returns_413_without_decoding_or_gemini(client, forbid_gemini):
    response = client.post(
        "/api/analyze",
        json={"file_base64": "A" * (main.MAX_BASE64_CHARS + 1)},
    )

    assert response.status_code == 413


def test_oversized_decoded_file_returns_413_without_accessing_gemini(
    client, forbid_gemini, monkeypatch
):
    encoded = base64.b64encode(b"x" * (main.MAX_FILE_BYTES + 1)).decode()
    # Let the string past the pre-decode length check so the decoded-size guard runs.
    monkeypatch.setattr(main, "MAX_BASE64_CHARS", len(encoded))

    response = client.post("/api/analyze", json={"file_base64": encoded})

    assert response.status_code == 413


def test_rate_limit_returns_429_with_retry_after(client, fake_client, monkeypatch):
    gemini = fake_client()
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "2")
    monkeypatch.setenv("RATE_LIMIT_PER_DAY", "0")
    headers = {"X-Forwarded-For": "203.0.113.10, 10.0.0.1"}

    assert client.post("/api/analyze", json={"text": "one"}, headers=headers).status_code == 200
    assert client.post("/api/analyze", json={"text": "two"}, headers=headers).status_code == 200
    response = client.post("/api/analyze", json={"text": "three"}, headers=headers)

    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) >= 1
    assert len(gemini.calls) == 2


def test_missing_api_key_returns_sanitized_503(client):
    response = client.post("/api/analyze", json={"text": "Oil change $80"})

    assert response.status_code == 503
    assert response.json() == {"detail": "Server is not configured"}


def test_upstream_exception_returns_sanitized_502(client, fake_client):
    secret_message = "upstream exploded with secret data"
    fake_client(error=RuntimeError(secret_message))

    response = client.post("/api/analyze", json={"text": "Oil change $80"})

    assert response.status_code == 502
    assert secret_message not in response.text


def test_upstream_429_returns_503(client, fake_client):
    fake_client(error=genai_errors.ClientError(429, {"message": "quota exhausted raw detail"}))

    response = client.post("/api/analyze", json={"text": "Oil change $80"})

    assert response.status_code == 503
    assert "quota exhausted" not in response.text


def test_invalid_model_json_returns_sanitized_502(client, fake_client, caplog):
    raw_output = "not-json private model output"
    fake_client(response_text=raw_output)

    response = client.post("/api/analyze", json={"text": "Oil change $80"})

    assert response.status_code == 502
    assert raw_output not in response.text
    assert raw_output not in caplog.text
    assert "invalid JSON" in caplog.text


@pytest.mark.parametrize(
    ("model_output", "expected"),
    [
        ('{"quoted_total": 80}', {"quoted_total": 80}),
        ('```json\n{"quoted_total": 80}\n```', {"quoted_total": 80}),
    ],
)
def test_success_with_plain_and_fenced_json(client, fake_client, model_output, expected):
    gemini = fake_client(response_text=model_output)

    response = client.post("/api/analyze", json={"text": "Oil change $80"})

    assert response.status_code == 200
    assert response.json() == expected
    assert len(gemini.calls) == 1


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('  {"ok": true}  ', '{"ok": true}'),
        ('```json\n{"ok": true}\n```', '{"ok": true}'),
        ('```\n{"ok": true}\n```', '{"ok": true}'),
        ('```json\n{"ok": true}\n```\n', '{"ok": true}'),
    ],
)
def test_strip_fences(raw, expected):
    assert main.strip_fences(raw) == expected


def test_import_main_succeeds_without_api_key():
    env = os.environ.copy()
    env.pop("GEMINI_API_KEY", None)

    completed = subprocess.run(
        [sys.executable, "-c", "import main; assert main.app is not None"],
        cwd=main.__file__.rsplit("/", 1)[0],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr


def test_minute_only_limit_keeps_only_a_minute_of_history(client, fake_client, monkeypatch):
    fake_client()
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "5")
    monkeypatch.setenv("RATE_LIMIT_PER_DAY", "0")
    clock = [1000.0]
    monkeypatch.setattr(main.time, "monotonic", lambda: clock[0])

    for _ in range(3):
        assert client.post("/api/analyze", json={"text": "Oil change $80"}).status_code == 200
        clock[0] += 61

    assert all(len(timestamps) <= 1 for timestamps in main._rate_limit_entries.values())


def test_empty_file_base64_falls_back_to_legacy_image_base64(client, fake_client):
    fake = fake_client()
    encoded = base64.b64encode(b"fake image bytes").decode()

    response = client.post(
        "/api/analyze",
        json={"file_base64": "", "image_base64": encoded, "media_type": "image/png"},
    )

    assert response.status_code == 200
    assert len(fake.calls) == 1
