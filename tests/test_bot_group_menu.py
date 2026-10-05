from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher, F, Router
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    ChatMemberAdministrator,
    ChatMemberBanned,
    ChatMemberLeft,
    ChatMemberMember,
    ChatMemberUpdated,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from test_admin_web import database as database
from test_bot_login import ADMIN, CLIENT, NOW, RecordingSession, send

from relay.authorization import AuthorizationService
from relay.bot_group_menu import build_bot_group_router, group_input_middleware, group_keyboard
from relay.bot_menu import REPLY_ROWS, BotMenuService

BOT_USER = User(id=1234567890, first_name="test", is_bot=True, username="test_bot")
GROUP_ID = -10001


@pytest.fixture
async def env(database, tmp_path):
    session = RecordingSession()
    bot = Bot("1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", session=session)

    async def get_me():
        return BOT_USER

    bot.get_me = get_me
    menu = BotMenuService(tmp_path / "group-menu.json", sync_interval=0)
    settings = SimpleNamespace(admin_user_ids=frozenset({7}))
    dispatcher = Dispatcher(storage=MemoryStorage())
    combined = Router()
    combined.message.outer_middleware(group_input_middleware)
    combined.callback_query.outer_middleware(group_input_middleware)
    combined.include_router(build_bot_group_router(settings, database, menu))
    inputs = Router()

    @inputs.callback_query(F.data == "input")
    async def begin_input(callback, state):
        await state.set_state("ReferenceInput:content")
        await state.set_data({"public_operation": "suffix"})
        await callback.message.edit_text(
            "请输入后缀文案。",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="取消", callback_data="cancel")]]
            ),
        )

    @inputs.callback_query(F.data == "choose")
    async def begin_choice(callback, state):
        await state.set_state("AddRelay:choosing_mode")
        await callback.message.edit_text("请点按钮选择模式。")

    @inputs.message(F.text == "wrong")
    async def invalid_input(message, state):
        await message.answer("格式不正确，请重新输入。")

    @inputs.message(F.text == "valid")
    async def valid_input(message, state):
        await state.clear()
        await message.answer("已保存。")

    combined.include_router(inputs)
    dispatcher.include_router(combined)
    yield SimpleNamespace(
        session=session,
        bot=bot,
        menu=menu,
        dispatcher=dispatcher,
        database=database,
        settings=settings,
    )
    await dispatcher.storage.close()
    await bot.session.close()


async def grant(env, user=CLIENT, *, enabled=True, expired=False):
    service = AuthorizationService(env.database, env.settings.admin_user_ids)
    await service.save_grant(
        {
            "user_id": user.id,
            "label": "test",
            "max_tasks": 5,
            "daily_post_limit": 10,
            "enabled": enabled,
            "expires_at": (datetime.now(UTC) - timedelta(days=1)).isoformat() if expired else None,
        }
    )


async def added(env, *, user=ADMIN, old="left", new="member", chat_type="supergroup"):
    before = len(env.session.requests)
    members = {
        "left": ChatMemberLeft(user=BOT_USER),
        "kicked": ChatMemberBanned(user=BOT_USER, until_date=NOW),
        "member": ChatMemberMember(user=BOT_USER),
        "administrator": ChatMemberAdministrator(
            user=BOT_USER,
            can_be_edited=False,
            is_anonymous=False,
            can_manage_chat=True,
            can_delete_messages=False,
            can_manage_video_chats=False,
            can_restrict_members=False,
            can_promote_members=False,
            can_change_info=False,
            can_invite_users=False,
            can_post_stories=False,
            can_edit_stories=False,
            can_delete_stories=False,
            can_send_welcome_messages=False,
        ),
    }
    await env.dispatcher.feed_update(
        env.bot,
        Update(
            update_id=300,
            my_chat_member=ChatMemberUpdated(
                chat=Chat(id=GROUP_ID, type=chat_type),
                from_user=user,
                date=NOW,
                old_chat_member=members[old],
                new_chat_member=members[new],
            ),
        ),
    )
    return env.session.requests[before:]


async def click(env, action, *, user=ADMIN, chat_id=GROUP_ID):
    before = len(env.session.requests)
    await env.dispatcher.feed_update(
        env.bot,
        Update(
            update_id=301,
            callback_query=CallbackQuery(
                id="group-callback",
                from_user=user,
                chat_instance="group",
                data=action,
                message=Message(
                    message_id=50,
                    date=NOW,
                    text="group menu",
                    chat=Chat(id=chat_id, type="supergroup" if chat_id < 0 else "private"),
                ),
            ),
        ),
    )
    return env.session.requests[before:]


def callbacks(markup):
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def forced(requests):
    return [
        item
        for item in requests
        if isinstance(item, SendMessage) and isinstance(item.reply_markup, ForceReply)
    ]


def test_default_group_menu_matches_twelve_button_video_layout():
    markup = group_keyboard()
    assert [len(row) for row in markup.inline_keyboard] == [3, 3, 3, 3, 2, 2]
    assert callbacks(markup)[:12] == [f"ref:nav:{action}" for row in REPLY_ROWS for action in row]
    assert callbacks(markup)[12:] == [
        "home:tasks",
        "home:config",
        "home:operations",
        "menuset:home",
    ]
    assert all(len(value.encode()) <= 64 for value in callbacks(markup))


def test_customer_keyboard_hides_account_and_administrator_actions():
    markup = group_keyboard(admin=False)
    assert not set(callbacks(markup)).intersection(
        {"ref:nav:login", "ref:nav:delete_account", "ref:nav:authorization"}
    )
    assert "ref:nav:receivers" in callbacks(markup)


@pytest.mark.parametrize("admin", [True, False])
def test_duplicate_display_labels_and_reordering_keep_distinct_original_actions(tmp_path, admin):
    menu = BotMenuService(tmp_path / "menu.json")
    # Old or externally edited catalogues may contain duplicate labels. Inline callbacks
    # remain unambiguous regardless of the stricter ReplyKeyboard editor validation.
    menu.buttons["reply:sources"].update(label="同名频道入口", row=5, order=1)
    menu.buttons["reply:receivers"].update(label="同名频道入口", row=5, order=0, enabled=False)
    markup = group_keyboard(admin=admin, bot_menu=menu)
    entries = [
        button for row in markup.inline_keyboard for button in row if button.text == "同名频道入口"
    ]
    assert [button.callback_data for button in entries] == ["ref:nav:receivers", "ref:nav:sources"]
    assert callbacks(markup).count("ref:nav:sources") == 1
    assert callbacks(markup).count("ref:nav:receivers") == 1


def test_custom_group_labels_order_and_hidden_buttons_keep_fixed_actions(tmp_path):
    menu = BotMenuService(tmp_path / "menu.json")
    menu.update(
        [
            {**menu.buttons["reply:login"], "label": "自定义账号入口", "row": 6},
            {**menu.buttons["reply:links"], "enabled": False},
            {**menu.buttons["reply:authorization"], "enabled": True},
        ]
    )
    markup = group_keyboard(bot_menu=menu)
    custom = next(
        button
        for row in markup.inline_keyboard
        for button in row
        if button.callback_data == "ref:nav:login"
    )
    assert custom.text == "自定义账号入口"
    assert markup.inline_keyboard[-3][0] == custom
    assert "ref:nav:links" not in callbacks(markup)
    assert "ref:nav:authorization" in callbacks(markup)
    assert "ref:nav:authorization" not in callbacks(group_keyboard(admin=False, bot_menu=menu))


@pytest.mark.parametrize(
    "old,new", [("left", "member"), ("kicked", "member"), ("left", "administrator")]
)
async def test_authorized_admin_adding_bot_posts_working_group_menu(env, old, new):
    requests = await added(env, old=old, new=new)
    message = next(item for item in requests if isinstance(item, SendMessage))
    assert message.chat_id == GROUP_ID and "机器人已加入群组" in message.text
    assert len(callbacks(message.reply_markup)) == 16
    assert "成功批次" not in message.text and "任务数量" not in message.text


async def test_authorized_customer_adding_bot_gets_customer_menu(env):
    await grant(env)
    requests = await added(env, user=CLIENT)
    message = next(item for item in requests if isinstance(item, SendMessage))
    assert "ref:nav:login" not in callbacks(message.reply_markup)
    assert "ref:nav:sources" in callbacks(message.reply_markup)


@pytest.mark.parametrize("disabled,expired", [(False, False), (True, False), (False, True)])
async def test_guest_disabled_or_expired_adder_receives_no_management_menu(env, disabled, expired):
    if disabled or expired:
        await grant(env, enabled=not disabled, expired=expired)
    assert await added(env, user=CLIENT) == []


@pytest.mark.parametrize(
    "old,new", [("member", "administrator"), ("member", "left"), ("left", "kicked")]
)
async def test_existing_membership_changes_do_not_spam_group_menus(env, old, new):
    assert await added(env, old=old, new=new) == []


async def test_channel_membership_is_not_used_as_public_management_menu(env):
    assert await added(env, chat_type="channel", new="administrator") == []


@pytest.mark.parametrize("text", ["菜单", "主菜单", "menu", "MENU", "/menu@test_bot"])
async def test_admin_can_open_group_inline_menu_by_text_or_command(env, text):
    requests = await send(env, text, chat_id=GROUP_ID)
    message = next(item for item in requests if isinstance(item, SendMessage))
    assert isinstance(message.reply_markup, InlineKeyboardMarkup)
    assert "ref:nav:receivers" in callbacks(message.reply_markup)
    assert "http://127.0.0.1" not in message.text


async def test_guest_menu_request_shows_only_authorization_help_without_statistics(env):
    requests = await send(env, "菜单", user=CLIENT, chat_id=GROUP_ID)
    message = next(item for item in requests if isinstance(item, SendMessage))
    assert "未获得操作授权" in message.text
    assert callbacks(message.reply_markup) == ["ref:authorization"]
    assert "成功" not in message.text and "任务" not in message.text


async def test_group_input_uses_selective_reply_and_utf16_actor_mention(env):
    actor = User(id=7, first_name="😀 管理员", last_name="甲", is_bot=False)
    requests = await click(env, "input", user=actor)
    prompt = forced(requests)[0]
    assert prompt.reply_markup.force_reply and prompt.reply_markup.selective
    assert prompt.entities[0].type == "text_mention"
    assert prompt.entities[0].user.id == actor.id
    assert prompt.entities[0].length == len(actor.full_name.encode("utf-16-le")) // 2
    assert prompt.entities[0].offset == 0 and prompt.parse_mode is None
    assert "回复这条消息输入内容" in prompt.text
    original = next(item for item in requests if isinstance(item, EditMessageText))
    assert original.reply_markup.inline_keyboard[0][0].callback_data == "cancel"


async def test_group_validation_failure_prompts_reply_again_but_success_does_not(env):
    await click(env, "input")
    requests = await send(env, "wrong", chat_id=GROUP_ID)
    assert len(forced(requests)) == 1
    requests = await send(env, "valid", chat_id=GROUP_ID)
    assert not forced(requests)
    state = env.dispatcher.fsm.get_context(bot=env.bot, chat_id=GROUP_ID, user_id=7)
    assert await state.get_state() is None and await state.get_data() == {}


async def test_group_input_is_isolated_for_two_users_and_private_chat(env):
    await click(env, "input", user=ADMIN)
    other = User(id=8, first_name="other", is_bot=False)
    requests = await send(env, "wrong", user=other, chat_id=GROUP_ID)
    assert not forced(requests)
    mine = env.dispatcher.fsm.get_context(bot=env.bot, chat_id=GROUP_ID, user_id=7)
    theirs = env.dispatcher.fsm.get_context(bot=env.bot, chat_id=GROUP_ID, user_id=8)
    assert await mine.get_state() == "ReferenceInput:content"
    assert await theirs.get_state() is None
    requests = await click(env, "input", user=other)
    prompt = forced(requests)[0]
    assert prompt.entities[0].user.id == other.id
    private_requests = await click(env, "input", chat_id=7)
    assert not forced(private_requests)
    assert await mine.get_state() == "ReferenceInput:content"


async def test_button_only_choice_steps_do_not_create_force_reply(env):
    requests = await click(env, "choose")
    assert not forced(requests)
    state = env.dispatcher.fsm.get_context(bot=env.bot, chat_id=GROUP_ID, user_id=7)
    assert await state.get_state() == "AddRelay:choosing_mode"


async def test_menu_button_request_cancels_old_group_input_state(env):
    await click(env, "input")
    requests = await send(env, "菜单", chat_id=GROUP_ID)
    assert not forced(requests)
    state = env.dispatcher.fsm.get_context(bot=env.bot, chat_id=GROUP_ID, user_id=7)
    assert await state.get_state() is None
