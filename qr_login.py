# -*- coding: utf-8 -*-
import asyncio

from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

from config import TG_API_HASH, TG_API_ID, TG_SESSION_NAME


async def main():
    if not TG_API_ID or not TG_API_HASH:
        raise RuntimeError("Укажи TG_API_ID и TG_API_HASH в .env")

    client = TelegramClient(TG_SESSION_NAME, TG_API_ID, TG_API_HASH)
    await client.connect()

    if await client.is_user_authorized():
        me = await client.get_me()
        print(f"Уже авторизован: @{getattr(me, 'username', None) or 'no_username'}")
        await client.disconnect()
        return

    qr = await client.qr_login()

    try:
        import qrcode

        img = qrcode.make(qr.url)
        img.save("telegram_qr_login.png")
        print("QR сохранён в telegram_qr_login.png")

        qr_obj = qrcode.QRCode(border=1)
        qr_obj.add_data(qr.url)
        qr_obj.make(fit=True)
        qr_obj.print_ascii(invert=True)
    except Exception:
        print("Ссылка для QR-входа:")
        print(qr.url)

    print("Открой Telegram → Настройки → Устройства → Подключить устройство и отсканируй QR")

    try:
        await qr.wait(timeout=180)
    except SessionPasswordNeededError:
        password = input("Введите пароль 2FA от Telegram: ").strip()
        await client.sign_in(password=password)

    me = await client.get_me()
    print(f"Готово. Вход выполнен: @{getattr(me, 'username', None) or 'no_username'}")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
