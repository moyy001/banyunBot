from types import SimpleNamespace

from relay.telegram_gateway import TelethonGateway


def obj(**values):
    return SimpleNamespace(**values)


def test_broadcast_admin_post_permission_is_recognized() -> None:
    entity = obj(broadcast=True, megagroup=False)
    admin = obj(is_creator=False, is_admin=True, post_messages=True)
    ordinary_member = obj(is_creator=False, is_admin=False, post_messages=False)

    assert TelethonGateway._derive_send_access(entity, admin) == (True, True)
    assert TelethonGateway._derive_send_access(entity, ordinary_member) == (False, False)


def test_megagroup_default_and_member_restrictions_are_respected() -> None:
    open_entity = obj(
        broadcast=False,
        megagroup=True,
        default_banned_rights=obj(send_messages=False, send_plain=False, send_media=False),
    )
    media_restricted = obj(
        broadcast=False,
        megagroup=True,
        default_banned_rights=obj(send_messages=False, send_plain=False, send_docs=True),
    )
    member = obj(
        is_creator=False,
        is_admin=False,
        is_banned=False,
        has_left=False,
        participant=obj(),
    )
    restricted_member = obj(
        is_creator=False,
        is_admin=False,
        is_banned=True,
        has_left=False,
        participant=obj(banned_rights=obj(send_messages=True, send_plain=False, send_media=False)),
    )

    assert TelethonGateway._derive_send_access(open_entity, member) == (True, True)
    assert TelethonGateway._derive_send_access(media_restricted, member) == (True, False)
    assert TelethonGateway._derive_send_access(open_entity, restricted_member) == (False, False)


def test_megagroup_admin_is_writable_despite_member_defaults() -> None:
    entity = obj(
        broadcast=False,
        megagroup=True,
        default_banned_rights=obj(send_messages=True, send_media=True),
    )
    admin = obj(is_creator=False, is_admin=True, has_left=False)
    assert TelethonGateway._derive_send_access(entity, admin) == (True, True)
