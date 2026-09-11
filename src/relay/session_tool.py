from __future__ import annotations

import argparse
import asyncio
import getpass
from pathlib import Path

from telethon import TelegramClient
from telethon.sessions import StringSession


async def generate(api_id: int, api_hash: str, phone: str) -> str:
    client = TelegramClient(StringSession(), api_id, api_hash)

    def code_callback() -> str:
        return input("Telegram 登录验证码：").strip()

    def password_callback() -> str:
        return getpass.getpass("Telegram 两步验证密码：")

    await client.start(
        phone=phone,
        code_callback=code_callback,
        password=password_callback,
        max_attempts=3,
    )
    session = client.session.save()
    await client.disconnect()
    return str(session)


def save_session(session: str, output: Path | None) -> None:
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(session, encoding="utf-8")
        output.chmod(0o600)
        print(f"StringSession 已写入：{output}")
    else:
        print("\nTELEGRAM_USER_SESSION=" + session)
        print("请立即保存；不要发送到聊天、日志或代码仓库。")


def main() -> None:
    parser = argparse.ArgumentParser(description="生成 Telethon StringSession")
    parser.add_argument("--api-id", required=True, type=int)
    parser.add_argument("--api-hash", required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    phone = input("Telegram 手机号（含国家区号，例如 +86138...）：").strip()
    session = asyncio.run(generate(args.api_id, args.api_hash, phone))
    save_session(session, args.output)


if __name__ == "__main__":
    main()
