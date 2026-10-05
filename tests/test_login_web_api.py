from __future__ import annotations

from types import SimpleNamespace

import pytest
from test_admin_web import FakeAccountPool, client_for, csrf_token, login
from test_admin_web import database as database

START = "/admin/api/accounts/login/start"
COMPLETE = "/admin/api/accounts/login/complete"
CANCEL = "/admin/api/accounts/login/cancel"
PRIVATE_MARKER = "private_input_must_not_appear"


class LoginService:
    def __init__(self):
        self.pool = FakeAccountPool()
        self.start_calls = []
        self.complete_calls = []
        self.cancel_calls = []
        self.start_error = None
        self.complete_error = None
        self.complete_result = {"password_required": False, "account_id": "42", "label": "test"}

    async def start(self, *args):
        self.start_calls.append(args)
        if self.start_error is not None:
            raise self.start_error
        return "test-login-session"

    async def complete(self, login_id, code="", password=""):
        self.complete_calls.append((login_id, code, password))
        if self.complete_error is not None:
            raise self.complete_error
        return self.complete_result

    async def cancel(self, login_id):
        self.cancel_calls.append(login_id)
        return login_id == "test-login-session"


def start_payload(**overrides):
    return {
        "api_id": "12345",
        "api_hash": "a" * 32,
        "phone": "+8613000000000",
        **overrides,
    }


@pytest.fixture
async def api(database):
    service = LoginService()
    client = await client_for(database, account_login=service)
    await login(client)
    headers = {"X-Relay-CSRF": await csrf_token(client)}
    try:
        yield SimpleNamespace(client=client, service=service, headers=headers)
    finally:
        await client.close()


@pytest.mark.parametrize("login_id,cancelled", [("test-login-session", True), ("ended", False)])
async def test_explicit_cancel_reaches_shared_service_and_is_idempotent(api, login_id, cancelled):
    response = await api.client.post(CANCEL, json={"login_id": login_id}, headers=api.headers)
    assert response.status == 200
    assert await response.json() == {"ok": True, "cancelled": cancelled}
    assert api.service.cancel_calls == [login_id]


@pytest.mark.parametrize("value", [None, 12, "", "x" * 101, [], {}])
async def test_invalid_cancel_session_never_reaches_service_or_echoes_input(api, value):
    response = await api.client.post(CANCEL, json={"login_id": value}, headers=api.headers)
    assert response.status == 400
    assert await response.json() == {"ok": False, "error": "invalid_login_input"}
    assert not api.service.cancel_calls


async def test_cancel_requires_csrf_and_authenticated_admin(api):
    response = await api.client.post(CANCEL, json={"login_id": "test-login-session"})
    assert response.status == 403
    assert not api.service.cancel_calls
    api.client.session.cookie_jar.clear()
    response = await api.client.post(
        CANCEL, json={"login_id": "test-login-session"}, headers=api.headers
    )
    assert response.status == 401
    assert not api.service.cancel_calls


@pytest.mark.parametrize(
    "api_id",
    [
        PRIVATE_MARKER,
        True,
        False,
        123.0,
        1.5,
        None,
        0,
        -10,
        "00123",
        "123.0",
        "1" * 30,
        {"value": PRIVATE_MARKER},
        [PRIVATE_MARKER],
    ],
)
async def test_invalid_api_id_is_structured_and_never_echoes_supplied_input(api, api_id):
    response = await api.client.post(START, json=start_payload(api_id=api_id), headers=api.headers)
    assert response.status == 400
    assert await response.json() == {"ok": False, "error": "invalid_api_id"}
    assert PRIVATE_MARKER not in await response.text()
    assert not api.service.start_calls


@pytest.mark.parametrize("api_id", [12345, "12345"])
async def test_valid_api_id_and_optional_empty_label_reach_shared_service(api, api_id):
    response = await api.client.post(
        START,
        json=start_payload(api_id=api_id, api_hash=" " + "a" * 32 + " "),
        headers=api.headers,
    )
    assert response.status == 200
    assert await response.json() == {"ok": True, "login_id": "test-login-session"}
    assert api.service.start_calls == [(12345, "a" * 32, "+8613000000000", "", None)]


async def test_unknown_start_value_error_does_not_echo_sensitive_details(api):
    api.service.start_error = ValueError(PRIVATE_MARKER + " phone/API hash")
    response = await api.client.post(START, json=start_payload(), headers=api.headers)
    assert response.status == 400
    assert await response.json() == {"ok": False, "error": "invalid_account_input"}
    assert PRIVATE_MARKER not in await response.text()


@pytest.mark.parametrize(
    "error",
    [
        "invalid_api_id",
        "invalid_api_hash",
        "invalid_phone",
        "invalid_label",
        "invalid_premium_expiry",
        "too_many_pending_logins",
        "login_service_closed",
        "account_already_exists",
        "phone_login_pending",
        "account_verification_unavailable",
    ],
)
async def test_known_start_validation_errors_keep_structured_identifiers(api, error):
    api.service.start_error = ValueError(error)
    response = await api.client.post(START, json=start_payload(), headers=api.headers)
    assert response.status == 400
    assert await response.json() == {"ok": False, "error": error}


@pytest.mark.parametrize(
    "error",
    [
        "invalid_code",
        "invalid_password",
        "code_expired",
        "login session expired",
        "login_service_closed",
        "account_already_exists",
        "account_verification_unavailable",
    ],
)
async def test_known_complete_errors_keep_structured_identifiers(api, error):
    api.service.complete_error = ValueError(error)
    response = await api.client.post(
        COMPLETE,
        json={"login_id": "test-login-session", "code": "12345"},
        headers=api.headers,
    )
    assert response.status == 400
    assert await response.json() == {"ok": False, "error": error}


async def test_unknown_complete_value_error_is_sanitized(api):
    api.service.complete_error = ValueError(PRIVATE_MARKER + " password")
    response = await api.client.post(
        COMPLETE,
        json={"login_id": "test-login-session", "password": PRIVATE_MARKER},
        headers=api.headers,
    )
    assert response.status == 400
    assert await response.json() == {"ok": False, "error": "invalid_login_input"}
    assert PRIVATE_MARKER not in await response.text()


async def test_password_only_completion_forwards_empty_code_and_preserves_password_spaces(api):
    password = " " + PRIVATE_MARKER + " "
    response = await api.client.post(
        COMPLETE,
        json={"login_id": "test-login-session", "password": password},
        headers=api.headers,
    )
    assert response.status == 200
    assert await response.json() == {"ok": True, **api.service.complete_result}
    assert api.service.complete_calls == [("test-login-session", "", password)]
    assert password not in await response.text()


async def test_code_step_then_password_step_uses_same_session_without_resending_code(api):
    api.service.complete_result = {"password_required": True}
    response = await api.client.post(
        COMPLETE,
        json={"login_id": "test-login-session", "code": " 12345 "},
        headers=api.headers,
    )
    assert await response.json() == {"ok": True, "password_required": True}
    api.service.complete_result = {"password_required": False, "account_id": "42"}
    response = await api.client.post(
        COMPLETE,
        json={"login_id": "test-login-session", "password": PRIVATE_MARKER},
        headers=api.headers,
    )
    assert response.status == 200
    assert api.service.complete_calls == [
        ("test-login-session", "12345", ""),
        ("test-login-session", "", PRIVATE_MARKER),
    ]
    assert api.service.start_calls == []


@pytest.mark.parametrize(
    "path,payload",
    [
        (START, start_payload()),
        (COMPLETE, {"login_id": "test-login-session", "code": "12345"}),
    ],
)
@pytest.mark.parametrize("headers", [{}, {"X-Relay-CSRF": "wrong"}])
async def test_login_mutations_require_csrf_before_calling_service(api, path, payload, headers):
    response = await api.client.post(path, json=payload, headers=headers)
    assert response.status == 403
    assert await response.json() == {"ok": False, "error": "invalid_csrf"}
    assert not api.service.start_calls and not api.service.complete_calls


@pytest.mark.parametrize(
    "path,payload",
    [
        (START, start_payload()),
        (COMPLETE, {"login_id": "test-login-session", "code": "12345"}),
    ],
)
async def test_login_mutations_require_admin_session(api, path, payload):
    api.client.session.cookie_jar.clear()
    response = await api.client.post(path, json=payload, headers=api.headers)
    assert response.status == 401
    assert await response.json() == {"ok": False, "error": "unauthorized"}
    assert not api.service.start_calls and not api.service.complete_calls


@pytest.mark.parametrize(
    "path,payload,expected",
    [
        (START, {"api_id": 12345, "phone": PRIVATE_MARKER}, "invalid_account_input"),
        (COMPLETE, {"password": PRIVATE_MARKER}, "invalid_login_input"),
    ],
)
async def test_missing_required_fields_are_safe_structured_validation_errors(
    api, path, payload, expected
):
    response = await api.client.post(path, json=payload, headers=api.headers)
    assert response.status == 400
    assert await response.json() == {"ok": False, "error": expected}
    assert PRIVATE_MARKER not in await response.text()


@pytest.mark.parametrize(
    "path,payload",
    [
        (START, start_payload()),
        (COMPLETE, {"login_id": "test-login-session", "code": "12345"}),
    ],
)
async def test_telegram_provider_error_exposes_only_type_not_sensitive_message(api, path, payload):
    error = OSError(PRIVATE_MARKER)
    api.service.start_error = api.service.complete_error = error
    response = await api.client.post(path, json=payload, headers=api.headers)
    assert response.status == 400
    assert await response.json() == {"ok": False, "error": "telegram_login_OSError"}
    assert PRIVATE_MARKER not in await response.text()
