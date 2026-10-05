from __future__ import annotations

import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher, Router
from aiogram.client.session.base import BaseSession
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageText,
    GetMe,
    SendMessage,
)
from aiogram.types import CallbackQuery, Chat, Contact, InlineKeyboardMarkup, Message, Update, User
from pydantic import SecretStr

from relay.account_pool import WebAccountLoginService
from relay.bot_login import (
    BotLoginCoordinator,
    build_bot_login_router,
    login_error,
    normalize_phone,
)

ADMIN = User(id=7, first_name="admin", is_bot=False)
OTHER_ADMIN = User(id=8, first_name="other", is_bot=False)
CLIENT = User(id=99, first_name="client", is_bot=False)
NOW = datetime.now(UTC)
HASH = "a" * 32
PHONE = "+8613800138000"


class RecordingSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.requests = []
        self.deletion_fails = False

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109
        self.requests.append(method)
        if isinstance(method, DeleteMessage):
            if self.deletion_fails:
                raise OSError("test deletion refused")
            return True
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, GetMe):
            return User(id=1234567890, first_name="bot", is_bot=True)
        if isinstance(method, (SendMessage, EditMessageText)):
            return Message(
                message_id=getattr(method, "message_id", 100),
                date=NOW,
                chat=Chat(id=method.chat_id, type="private"),
                text=method.text,
                reply_markup=method.reply_markup
                if isinstance(method.reply_markup, InlineKeyboardMarkup)
                else None,
            )
        raise AssertionError(type(method).__name__)

    async def stream_content(self, url, **kwargs):
        raise AssertionError("login must not download")
        yield b""


class FakeLoginService:
    def __init__(self):
        self.start_calls = []
        self.complete_calls = []
        self.cancel_calls = []
        self.pending = {}
        self.accounts = []
        self.stored = []
        self.password_required = False
        self.complete_error = None
        self.start_error = None
        self.pool = SimpleNamespace(store=SimpleNamespace(load=self.load))

    async def load(self):
        return self.stored

    async def start(self, api_id, api_hash, phone, label, premium_expires_at=None):
        self.start_calls.append((api_id, api_hash, phone, label))
        if self.start_error:
            raise self.start_error
        key = f"pending-{len(self.start_calls)}"
        self.pending[key] = {"phone": phone}
        return key

    async def complete(self, login_id, code, password=""):
        self.complete_calls.append((login_id, code, password))
        if self.complete_error:
            raise self.complete_error
        if self.password_required and not password:
            return {"password_required": True}
        self.pending.pop(login_id)
        self.accounts.append({"id": "123", "label": "真实账号昵称"})
        return {"password_required": False, "account_id": "123", "label": "真实账号昵称"}

    async def cancel(self, login_id):
        self.pending.pop(login_id, None)
        self.cancel_calls.append(login_id)


@pytest.fixture
async def env():
    session = RecordingSession()
    bot = Bot("1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", session=session)
    login = FakeLoginService()
    settings = SimpleNamespace(
        admin_user_ids=frozenset({7, 8}),
        telegram_api_id=123,
        telegram_api_hash=SecretStr(HASH),
    )
    coordinator = BotLoginCoordinator(settings, login)
    dispatcher = Dispatcher(storage=MemoryStorage())
    combined = Router(name="test-combined")
    combined.message.outer_middleware(coordinator.middleware)
    combined.callback_query.outer_middleware(coordinator.middleware)
    combined.include_router(build_bot_login_router(coordinator))
    fallback = Router(name="test-fallback")

    @fallback.message()
    async def fallback_message(message):
        await message.answer("原功能继续处理")

    @fallback.callback_query()
    async def fallback_callback(callback):
        await callback.answer("原按钮继续处理")

    combined.include_router(fallback)
    dispatcher.include_router(combined)
    yield SimpleNamespace(
        session=session,
        bot=bot,
        dispatcher=dispatcher,
        coordinator=coordinator,
        login=login,
        settings=settings,
    )
    await coordinator.close()
    await dispatcher.storage.close()
    await bot.session.close()


async def send(env, text=None, *, user=ADMIN, chat_id=None, contact=None):
    before = len(env.session.requests)
    await env.dispatcher.feed_update(
        env.bot,
        Update(
            update_id=100,
            message=Message(
                message_id=10,
                date=NOW,
                chat=Chat(
                    id=chat_id if chat_id is not None else user.id,
                    type="supergroup" if chat_id is not None and chat_id < 0 else "private",
                ),
                from_user=user,
                text=text,
                contact=contact,
            ),
        ),
    )
    return env.session.requests[before:]


async def click(env, action, *, user=ADMIN, nonce=None, chat_id=None):
    before = len(env.session.requests)
    if nonce is None:
        nonce = env.coordinator.sessions[user.id].nonce
    await env.dispatcher.feed_update(
        env.bot,
        Update(
            update_id=101,
            callback_query=CallbackQuery(
                id="query",
                from_user=user,
                chat_instance="private-chat",
                data=f"acctlogin:{nonce}:{action}",
                message=Message(
                    message_id=100,
                    date=NOW,
                    chat=Chat(
                        id=chat_id if chat_id is not None else user.id,
                        type="supergroup" if chat_id is not None and chat_id < 0 else "private",
                    ),
                    text="请输入验证码",
                ),
            ),
        ),
    )
    return env.session.requests[before:]


async def navigate(env, action, *, user=ADMIN, chat_id=None):
    """Press an existing business button rather than the temporary login keyboard."""
    before = len(env.session.requests)
    await env.dispatcher.feed_update(
        env.bot,
        Update(
            update_id=102,
            callback_query=CallbackQuery(
                id="navigation-query",
                from_user=user,
                chat_instance="test-chat",
                data=action,
                message=Message(
                    message_id=90,
                    date=NOW,
                    chat=Chat(
                        id=chat_id if chat_id is not None else user.id,
                        type="supergroup" if chat_id is not None and chat_id < 0 else "private",
                    ),
                    text="原功能菜单",
                ),
            ),
        ),
    )
    return env.session.requests[before:]


async def submit(env, value="12345", *, user=ADMIN):
    for digit in value:
        await click(env, "digit" + digit, user=user)
    return await click(env, "submit", user=user)


def responses(requests):
    return "\n".join(
        str(method.text)
        for method in requests
        if isinstance(method, (SendMessage, EditMessageText, AnswerCallbackQuery)) and method.text
    )


async def test_configured_login_matches_video_phone_code_success_without_web(env):
    requests = await send(env, "🟢 登录账号")
    assert "手机号" in responses(requests) and "API ID" not in responses(requests)
    assert "http://127.0.0.1" not in responses(requests)
    await send(env, "86 138 0013 8000")
    assert env.login.start_calls == [(123, HASH, PHONE, "")]
    assert env.coordinator.sessions[7].phase == "code"
    requests = await submit(env)
    assert len(env.login.accounts) == 1 and not env.coordinator.sessions
    assert env.login.complete_calls[-1] == ("pending-1", "12345", "")
    output = responses(requests)
    assert "账号已登录" in output and "真实账号昵称" in output and "***8000" in output
    assert PHONE not in output and "12345" not in output and HASH not in output
    markup = next(item.reply_markup for item in requests if isinstance(item, SendMessage))
    assert [button.callback_data for row in markup.inline_keyboard for button in row] == [
        "ref:directory:sources:0",
        "ref:directory:receivers:0",
        "ch:add:source",
        "ch:add:receiver",
        "acct:list:0",
        "ref:menu",
    ]


async def test_first_login_asks_api_once_then_keeps_all_secrets_out_of_fsm(env):
    env.settings.telegram_api_id = 0
    env.settings.telegram_api_hash = SecretStr("")
    await send(env, "🟢 登录账号")
    assert env.coordinator.sessions[7].phase == "api_id"
    await send(env, "321")
    await send(env, HASH)
    await send(env, PHONE)
    state = env.dispatcher.fsm.get_context(bot=env.bot, user_id=7, chat_id=7)
    assert await state.get_state() is None and await state.get_data() == {}
    assert HASH not in repr(env.coordinator.sessions[7]) and PHONE not in repr(
        env.coordinator.sessions[7]
    )
    assert sum(isinstance(item, DeleteMessage) for item in env.session.requests) == 3
    assert env.login.start_calls[-1] == (321, HASH, PHONE, "")


@pytest.mark.parametrize("as_dict", [True, False])
async def test_reuses_saved_account_api_when_env_has_no_api(env, as_dict):
    env.settings.telegram_api_id = 0
    account = {"api_id": 456, "api_hash": "b" * 32}
    env.login.stored = [account if as_dict else SimpleNamespace(**account)]
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    assert env.login.start_calls[-1][:2] == (456, "b" * 32)


async def test_two_factor_completes_existing_code_session_without_resending_code(env):
    env.login.password_required = True
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    requests = await submit(env)
    assert env.coordinator.sessions[7].phase == "password"
    assert env.coordinator.sessions[7].code == ""
    assert "两步验证密码" in responses(requests)
    requests = await send(env, "super_secret_password")
    assert env.login.complete_calls == [
        ("pending-1", "12345", ""),
        ("pending-1", "", "super_secret_password"),
    ]
    assert any(isinstance(item, DeleteMessage) for item in requests)
    assert "super_secret_password" not in responses(env.session.requests)
    assert not env.coordinator.sessions


async def test_keyboard_masks_code_and_supports_backspace_clear_and_bounded_length(env):
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    for digit in "123":
        await click(env, "digit" + digit)
    assert env.coordinator.sessions[7].code == "123"
    await click(env, "back")
    assert env.coordinator.sessions[7].code == "12"
    await click(env, "clear")
    assert env.coordinator.sessions[7].code == ""
    for digit in "12345678901":
        await click(env, "digit" + digit)
    assert env.coordinator.sessions[7].code == "1234567890"
    assert "1234567890" not in responses(env.session.requests)
    assert not env.login.complete_calls
    requests = await click(env, "digit1")
    assert "最多 10 位" in responses(requests)


async def test_complete_code_sent_as_chat_text_is_deleted_and_never_used(env):
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    requests = await send(env, "12345")
    assert any(isinstance(item, DeleteMessage) for item in requests)
    assert "数字键盘" in responses(requests)
    assert env.login.complete_calls == [] and env.coordinator.sessions[7].code == ""


@pytest.mark.parametrize(
    "navigation", ["/start", "/tasks", "/start login", "/login", "📩 接收频道", "菜单"]
)
async def test_navigation_preserves_login_instead_of_running_other_function(env, navigation):
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    await click(env, "digit1")
    session = env.coordinator.sessions[7]
    nonce, expires_at = session.nonce, session.expires_at
    requests = await send(env, navigation)
    assert env.coordinator.sessions[7] is session
    assert (session.nonce, session.expires_at, session.login_id, session.code) == (
        nonce,
        expires_at,
        "pending-1",
        "1",
    )
    assert not env.login.cancel_calls and len(env.login.start_calls) == 1
    assert "原功能继续处理" not in responses(requests)
    assert "验证码" in responses(requests) and "取消" in responses(requests)


@pytest.mark.parametrize("phase", ["api_id", "api_hash", "phone", "code", "password"])
@pytest.mark.parametrize("as_callback", [False, True])
async def test_accidental_navigation_preserves_every_login_step(env, phase, as_callback):
    if phase in {"api_id", "api_hash"}:
        env.settings.telegram_api_id = 0
        env.settings.telegram_api_hash = SecretStr("")
    await send(env, "🟢 登录账号")
    if phase == "api_hash":
        await send(env, "321")
    if phase in {"code", "password"}:
        await send(env, PHONE)
        if phase == "password":
            env.login.password_required = True
            await submit(env)
        else:
            await click(env, "digit1")
            await click(env, "digit2")
    session = env.coordinator.sessions[7]
    assert session.phase == phase
    snapshot = (
        session.nonce,
        session.expires_at,
        session.api_id,
        session.api_hash,
        session.phone,
        session.login_id,
        session.code,
    )
    start_count, complete_count = len(env.login.start_calls), len(env.login.complete_calls)
    if as_callback:
        requests = await navigate(env, "ref:directory:receivers:0")
    else:
        requests = await send(env, "📩 接收频道")
    assert env.coordinator.sessions[7] is session and session.phase == phase
    assert (
        session.nonce,
        session.expires_at,
        session.api_id,
        session.api_hash,
        session.phone,
        session.login_id,
        session.code,
    ) == snapshot
    assert len(env.login.start_calls) == start_count
    assert len(env.login.complete_calls) == complete_count and not env.login.cancel_calls
    output = responses(requests)
    assert "原功能继续处理" not in output and "原按钮继续处理" not in output
    assert "取消" in output and "当前登录" in output
    assert PHONE not in output and HASH not in output


async def test_cancel_command_removes_pending_and_all_memory_credentials(env):
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    session = env.coordinator.sessions[7]
    requests = await send(env, "/cancel")
    assert not env.coordinator.sessions and env.login.cancel_calls == ["pending-1"]
    assert session.phone == session.api_hash == session.code == session.login_id == ""
    assert "已取消" in responses(requests)


async def test_repeated_login_clicks_resume_same_nonce_code_and_client(env):
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    await click(env, "digit1")
    session = env.coordinator.sessions[7]
    nonce, expires_at = session.nonce, session.expires_at
    for action in ("🟢 登录账号", "/login", "/login_account", "/start login"):
        requests = await send(env, action)
        assert "验证码" in responses(requests)
    # The entrypoint itself must be idempotent, including callers outside the message router.
    event = Message(message_id=20, date=NOW, chat=Chat(id=7, type="private"), from_user=ADMIN)
    await env.coordinator.begin(event.as_(env.bot))
    assert env.coordinator.sessions[7] is session
    assert (session.nonce, session.expires_at, session.login_id, session.code) == (
        nonce,
        expires_at,
        "pending-1",
        "1",
    )
    assert len(env.login.start_calls) == 1 and not env.login.cancel_calls
    requests = await click(env, "digit2", nonce=nonce)
    assert "已失效" not in responses(requests) and session.code == "12"


@pytest.mark.parametrize("action", ["home:cancel", "ref:menu", "ref:nav:login", "home:add"])
async def test_business_cancel_and_navigation_callbacks_continue_login(env, action):
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    await click(env, "digit1")
    session = env.coordinator.sessions[7]
    requests = await navigate(env, action)
    assert env.coordinator.sessions[7] is session and session.code == "1"
    assert not env.login.cancel_calls and len(env.login.start_calls) == 1
    assert "原按钮继续处理" not in responses(requests)
    assert "当前登录" in responses(requests)


async def test_explicit_cancel_button_ends_login_and_new_login_rejects_old_nonce(env):
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    old_session = env.coordinator.sessions[7]
    old_nonce = old_session.nonce
    requests = await click(env, "cancel", nonce=old_nonce)
    assert "已取消" in responses(requests)
    assert not env.coordinator.sessions and env.login.cancel_calls == ["pending-1"]
    assert (
        old_session.phone == old_session.api_hash == old_session.code == old_session.login_id == ""
    )
    await send(env, "🟢 登录账号")
    session = env.coordinator.sessions[7]
    assert session.nonce != old_nonce and session.phase == "phone"
    requests = await click(env, "cancel", nonce=old_nonce)
    assert "已失效" in responses(requests)
    assert env.coordinator.sessions[7] is session and len(env.login.cancel_calls) == 1


async def test_admin_sessions_are_isolated_and_cross_user_keyboard_is_rejected(env):
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    await send(env, "🟢 登录账号", user=OTHER_ADMIN)
    await send(env, "+12125550000", user=OTHER_ADMIN)
    owner_nonce = env.coordinator.sessions[7].nonce
    requests = await click(env, "digit5", nonce=owner_nonce, user=OTHER_ADMIN)
    assert "已失效" in responses(requests)
    assert env.coordinator.sessions[8].code == ""
    await submit(env, user=ADMIN)
    assert 7 not in env.coordinator.sessions and 8 in env.coordinator.sessions
    assert "pending-2" in env.login.pending


async def test_timeout_disconnects_pending_and_old_callback_reports_expired(env):
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    nonce = env.coordinator.sessions[7].nonce
    env.coordinator.sessions[7].expires_at = time.monotonic() - 1
    await env.coordinator.expire()
    assert env.login.cancel_calls == ["pending-1"] and not env.coordinator.sessions
    requests = await click(env, "submit", nonce=nonce)
    assert "已失效" in responses(requests)


async def test_close_disconnects_all_in_progress_logins(env):
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    await send(env, "🟢 登录账号", user=OTHER_ADMIN)
    await send(env, "+12125550000", user=OTHER_ADMIN)
    await env.coordinator.close()
    assert not env.coordinator.sessions and not env.login.pending
    assert sorted(env.login.cancel_calls) == ["pending-1", "pending-2"]


async def test_group_and_non_admin_login_do_not_accept_credentials(env):
    requests = await send(env, "🟢 登录账号", chat_id=-1001)
    assert "私聊机器人" in responses(requests) and not env.coordinator.sessions
    requests = await send(env, "🟢 登录账号", user=CLIENT)
    assert "仅管理员" in responses(requests) and not env.coordinator.sessions
    assert not env.login.start_calls


async def test_group_login_returns_telegram_private_deep_link_without_local_url(env, monkeypatch):
    async def get_me():
        return User(id=1234567890, first_name="test", is_bot=True, username="test_bot")

    monkeypatch.setattr(env.bot, "get_me", get_me)
    requests = await send(env, "🟢 登录账号", chat_id=-1001)
    result = next(item for item in requests if isinstance(item, SendMessage))
    assert result.reply_markup.inline_keyboard[0][0].url == "https://t.me/test_bot?start=login"
    assert "http://127.0.0.1" not in result.text
    assert not env.coordinator.sessions and not env.login.start_calls


async def test_login_deep_link_starts_phone_flow_in_private_chat(env):
    requests = await send(env, "/start login")
    assert env.coordinator.sessions[7].phase == "phone"
    assert "手机号" in responses(requests) and "原功能继续处理" not in responses(requests)


async def test_private_login_session_does_not_hijack_messages_from_a_group(env):
    await send(env, "🟢 登录账号")
    requests = await send(env, "normal group input", chat_id=-1001)
    assert "原功能继续处理" in responses(requests)
    assert not env.login.start_calls and env.coordinator.sessions[7].phase == "phone"


async def test_group_business_callbacks_leave_private_login_and_code_untouched(env):
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    await click(env, "digit1")
    session = env.coordinator.sessions[7]
    nonce, expires_at = session.nonce, session.expires_at
    for action in ("ref:nav:receivers", "ref:permissions:12", "home:cancel"):
        requests = await navigate(env, action, chat_id=-1001)
        assert "原按钮继续处理" in responses(requests)
        assert env.coordinator.sessions[7] is session
        assert (session.nonce, session.expires_at, session.login_id, session.code) == (
            nonce,
            expires_at,
            "pending-1",
            "1",
        )
    assert not env.login.cancel_calls and len(env.login.start_calls) == 1
    requests = await send(env, "/cancel", chat_id=-1001)
    assert "原功能继续处理" in responses(requests) and env.coordinator.sessions[7] is session


async def test_other_admin_business_callback_does_not_touch_owner_login(env):
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    session = env.coordinator.sessions[7]
    requests = await navigate(env, "ref:directory:sources:0", user=OTHER_ADMIN)
    assert "原按钮继续处理" in responses(requests)
    assert env.coordinator.sessions[7] is session and not env.login.cancel_calls


async def test_only_own_contact_can_provide_phone(env):
    await send(env, "🟢 登录账号")
    await send(env, contact=Contact(phone_number=PHONE, first_name="other", user_id=99))
    assert not env.login.start_calls and env.coordinator.sessions[7].phase == "phone"
    await send(env, contact=Contact(phone_number=PHONE, first_name="owner", user_id=7))
    assert env.login.start_calls[-1][2] == PHONE


async def test_sensitive_message_deletion_failure_does_not_prevent_login(env):
    env.session.deletion_fails = True
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    await submit(env)
    assert len(env.login.accounts) == 1


async def test_invalid_code_is_safe_recoverable_and_can_be_entered_again(env):
    class PhoneCodeInvalidError(Exception):
        pass

    env.login.complete_error = PhoneCodeInvalidError("sensitive raw details")
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    requests = await submit(env)
    assert "验证码不正确" in responses(requests)
    assert "sensitive raw details" not in responses(requests)
    assert env.coordinator.sessions[7].phase == "code" and env.coordinator.sessions[7].code == ""
    env.login.complete_error = None
    await submit(env, "54321")
    assert len(env.login.accounts) == 1


async def test_expired_code_error_cancels_login_without_leaking_exception(env):
    class PhoneCodeExpiredError(Exception):
        pass

    env.login.complete_error = PhoneCodeExpiredError(PHONE)
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    requests = await submit(env)
    assert "验证码已过期" in responses(requests) and PHONE not in responses(requests)
    assert not env.coordinator.sessions and env.login.cancel_calls == ["pending-1"]


@pytest.mark.parametrize("ending", ["cancel", "expired"])
async def test_login_terminal_result_has_retry_account_and_menu_buttons(env, ending):
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    if ending == "cancel":
        requests = await click(env, "cancel")
    else:
        env.login.complete_error = ValueError("code_expired")
        requests = await submit(env)
    output = [item for item in requests if isinstance(item, SendMessage)]
    assert len(output) == 1
    actions = {
        button.callback_data for row in output[0].reply_markup.inline_keyboard for button in row
    }
    assert {"ref:login", "acct:list:0", "ref:menu"} <= actions
    assert not env.coordinator.sessions
    await send(env, "🟢 登录账号")
    assert env.coordinator.sessions[7].phase == "phone"
    assert len(env.login.start_calls) == 1


async def test_wrong_password_can_retry_and_password_starting_slash_is_not_navigation(env):
    class PasswordHashInvalidError(Exception):
        pass

    env.login.password_required = True
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    await submit(env)
    env.login.complete_error = PasswordHashInvalidError("wrong secret")
    requests = await send(env, "/my_private_password")
    assert "密码不正确" in responses(requests) and env.coordinator.sessions[7].phase == "password"
    assert env.login.complete_calls[-1][2] == "/my_private_password"
    env.login.complete_error = None
    await send(env, "right password")
    assert len(env.login.accounts) == 1


@pytest.mark.parametrize("value", [PHONE, "86 13800138000", "+86 (138) 0013-8000"])
def test_phone_normalization(value):
    assert normalize_phone(value) == PHONE


@pytest.mark.parametrize("value", ["13800138000+", "abc", "00123456", "+123", "１２３４５６７８"])
def test_invalid_phone_is_rejected(value):
    with pytest.raises(ValueError, match="invalid_phone"):
        normalize_phone(value)


def test_flood_wait_network_and_unknown_error_messages_do_not_use_raw_details():
    class FloodWaitError(Exception):
        seconds = 45

    assert login_error(FloodWaitError("secret")) == (
        "Telegram 请求过于频繁，请等待 45 秒后重新登录。",
        True,
    )
    assert "连接 Telegram 失败" in login_error(OSError("private secret"))[0]
    assert "private secret" not in login_error(RuntimeError("private secret"))[0]


@pytest.fixture
async def sdk_login(env, monkeypatch):
    """Exercise the shared login service, replacing only the Telegram network client."""
    from telethon.errors import SessionPasswordNeededError

    created = []

    class TelegramClient:
        def __init__(self, session, api_id, api_hash):
            self.api_id, self.api_hash = api_id, api_hash
            self.session = SimpleNamespace(save=lambda: "fake-test-session")
            self.calls = []
            self.connected = False
            self.needs_password = False
            self.expected_password = "correct password"
            created.append(self)

        async def connect(self):
            self.connected = True

        async def disconnect(self):
            self.connected = False
            self.calls.append(("disconnect", {}))

        def is_connected(self):
            return self.connected

        async def send_code_request(self, phone):
            self.calls.append(("send_code_request", {"phone": phone}))
            return SimpleNamespace(phone_code_hash="test-code-hash")

        async def sign_in(self, **kwargs):
            from telethon.errors import PasswordHashInvalidError, PhoneCodeInvalidError

            self.calls.append(("sign_in", kwargs))
            if "password" in kwargs:
                if kwargs["password"] != self.expected_password:
                    raise PasswordHashInvalidError(request=None)
                return
            if kwargs.get("code") != "12345":
                raise PhoneCodeInvalidError(request=None)
            if self.needs_password:
                raise SessionPasswordNeededError(request=None)

        async def get_me(self):
            return SimpleNamespace(id=456, first_name="真实 SDK 昵称", username="demo")

    class Pool:
        def __init__(self):
            self.accounts = []
            self.store = SimpleNamespace(load=self.load)

        async def load(self):
            return self.accounts

        async def add_account(self, account):
            self.accounts.append(account)

    monkeypatch.setattr("relay.account_pool.TelegramClient", TelegramClient)
    pool = Pool()
    service = WebAccountLoginService(pool)
    env.coordinator.account_login = service
    yield SimpleNamespace(env=env, service=service, pool=pool, clients=created)
    await env.coordinator.close()
    await service.close()


async def test_real_shared_service_bot_login_adds_actual_account_config(sdk_login):
    env = sdk_login.env
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    await submit(env)
    account = sdk_login.pool.accounts[0]
    assert account.id == "456" and account.label == "真实 SDK 昵称"
    assert account.api_id == 123 and account.api_hash == HASH
    assert account.string_session == "fake-test-session" and account.phone_hint == "***8000"
    assert not sdk_login.service.pending and not sdk_login.clients[0].connected
    assert [item for item in sdk_login.clients[0].calls if item[0] == "sign_in"] == [
        ("sign_in", {"phone": PHONE, "code": "12345", "phone_code_hash": "test-code-hash"})
    ]


async def test_real_shared_service_two_factor_retries_password_without_resending_code(sdk_login):
    env = sdk_login.env
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    sdk_login.clients[0].needs_password = True
    await submit(env)
    requests = await send(env, "wrong password")
    assert "密码不正确" in responses(requests) and env.coordinator.sessions[7].phase == "password"
    await send(env, "correct password")
    assert len(sdk_login.pool.accounts) == 1
    calls = [args for name, args in sdk_login.clients[0].calls if name == "sign_in"]
    assert calls == [
        {"phone": PHONE, "code": "12345", "phone_code_hash": "test-code-hash"},
        {"password": "wrong password"},
        {"password": "correct password"},
    ]


async def test_real_shared_service_navigation_resumes_partial_code_then_completes(sdk_login):
    env = sdk_login.env
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    for digit in "123":
        await click(env, "digit" + digit)
    session = env.coordinator.sessions[7]
    nonce, expires_at, login_id = session.nonce, session.expires_at, session.login_id
    pending = sdk_login.service.pending[login_id]
    await navigate(env, "ref:menu")
    await send(env, "🟢 登录账号")
    await navigate(env, "home:tasks")
    assert env.coordinator.sessions[7] is session
    assert (session.nonce, session.expires_at, session.login_id, session.code) == (
        nonce,
        expires_at,
        login_id,
        "123",
    )
    assert sdk_login.service.pending[login_id] is pending and sdk_login.clients[0].connected
    assert len(sdk_login.clients) == 1
    assert [name for name, _ in sdk_login.clients[0].calls] == ["send_code_request"]
    for digit in "45":
        await click(env, "digit" + digit, nonce=nonce)
    requests = await click(env, "submit", nonce=nonce)
    assert "账号已登录" in responses(requests)
    assert len(sdk_login.pool.accounts) == 1 and not sdk_login.service.pending
    assert not env.coordinator.sessions
    assert [name for name, _ in sdk_login.clients[0].calls].count("send_code_request") == 1


async def test_real_shared_service_two_factor_navigation_keeps_password_stage(sdk_login):
    env = sdk_login.env
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    sdk_login.clients[0].needs_password = True
    await submit(env)
    session = env.coordinator.sessions[7]
    assert session.phase == "password"
    nonce, expires_at, login_id = session.nonce, session.expires_at, session.login_id
    pending = sdk_login.service.pending[login_id]
    for action in ("ref:directory:sources:0", "home:cancel", "ref:nav:login"):
        requests = await navigate(env, action)
        assert "两步验证" in responses(requests)
    await send(env, "/start")
    assert env.coordinator.sessions[7] is session and session.phase == "password"
    assert (session.nonce, session.expires_at, session.login_id) == (nonce, expires_at, login_id)
    assert sdk_login.service.pending[login_id] is pending and sdk_login.clients[0].connected
    assert len(sdk_login.clients) == 1
    assert [name for name, _ in sdk_login.clients[0].calls].count("send_code_request") == 1
    assert [args for name, args in sdk_login.clients[0].calls if name == "sign_in"] == [
        {"phone": PHONE, "code": "12345", "phone_code_hash": "test-code-hash"}
    ]
    await send(env, "correct password")
    assert len(sdk_login.pool.accounts) == 1
    assert not env.coordinator.sessions and not sdk_login.service.pending
    assert not sdk_login.clients[0].connected
    assert [args for name, args in sdk_login.clients[0].calls if name == "sign_in"] == [
        {"phone": PHONE, "code": "12345", "phone_code_hash": "test-code-hash"},
        {"password": "correct password"},
    ]


async def test_real_service_five_wrong_codes_end_session_and_disconnect(sdk_login):
    env = sdk_login.env
    await send(env, "🟢 登录账号")
    await send(env, PHONE)
    for _ in range(5):
        requests = await submit(env, "00000")
    assert "重新点击登录账号" in responses(requests)
    assert not env.coordinator.sessions and not sdk_login.service.pending
    assert not sdk_login.clients[0].connected and not sdk_login.pool.accounts
