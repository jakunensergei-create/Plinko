import json
import time
import logging
import threading
from telebot import types

logger = logging.getLogger("gift-payment")
_PAYMENT_EVENT_SCHEMA_LOCK = threading.RLock()


def _reserve_successful_payment_event(charge_id: str, user_id: int, payload: str) -> bool:
    charge_id = str(charge_id or "").strip()
    if not charge_id:
        return False

    now = int(time.time())
    with connect() as conn:
        cur = conn.cursor()
        with _PAYMENT_EVENT_SCHEMA_LOCK:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS telegram_payment_events(
                    charge_id TEXT PRIMARY KEY,
                    user_id BIGINT NOT NULL DEFAULT 0,
                    payload TEXT NOT NULL DEFAULT '',
                    created_at BIGINT NOT NULL DEFAULT 0
                )
                """
            )
        cur.execute(
            """
            INSERT INTO telegram_payment_events(charge_id, user_id, payload, created_at)
            VALUES(?,?,?,?)
            ON CONFLICT(charge_id) DO NOTHING
            """,
            (charge_id, int(user_id or 0), str(payload or ""), now),
        )
        inserted = int(cur.rowcount or 0) > 0
        conn.commit()
        return inserted

def register_telegram_handlers(bot, deps):
    globals().update(deps)
    if not bot:
        return

    @bot.message_handler(commands=["start"])
    def start_handler(message):
        try:
            if not message or not message.from_user:
                return

            user_id = int(message.from_user.id)
            ensure_user(user_id)
            try:
                save_telegram_profile(user_id, message.from_user)
            except Exception:
                pass

            if not should_send_start_welcome(user_id):
                return

            welcome_text = (
                "🔥 Добро пожаловать в YAKZEN GAMES🔥\n\n"
                "Здесь решает не только удача… но и твой стиль игры ⚡\n\n"
                "🎮 Что тебя ждёт:\n"
                "• 💥 Crash — поймай множитель и не сгорите\n"
                "• 🎯 Plinko — проверь свою удачу\n"
                "• ⚔️ PvP — сразись с другими игроками\n"
                "• 🎡 Lucky — крути и забирай призы\n\n"
                "💎 Зарабатывай, рискуй, побеждай — всё в одном месте\n\n"
                "YAKZEN — баланс разума и азарта❤️"
            )

            markup = types.InlineKeyboardMarkup()
            markup.add(
                types.InlineKeyboardButton(
                    text="Открыть YAKZEN GAMES",
                    web_app=types.WebAppInfo(WEBAPP_URL),
                )
            )
            bot.send_message(user_id, welcome_text, reply_markup=markup)
            mark_start_welcome_sent(user_id)
        except Exception as e:
            logger.exception("start_handler failed: %s", e)

    @bot.pre_checkout_query_handler(func=lambda q: True)
    def process_pre_checkout_query(pre_checkout_query):
        try:
            bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)
        except Exception as e:
            print("pre_checkout_query error:", e)

    @bot.message_handler(content_types=["successful_payment"])
    def successful_payment_handler(message):
        try:
            sp = message.successful_payment
            if not sp:
                return

            if str(sp.currency) != "XTR":
                return

            payload = str(sp.invoice_payload or "")

            if payload.startswith("casecreate:"):
                token = payload.split(":", 1)[1].strip()
                intent = mark_case_create_intent_paid(
                    token,
                    payment_payload=f"telegram_payment_charge_id={sp.telegram_payment_charge_id};payload={payload}",
                )
                if not intent:
                    return
                user_id = int(intent.get("user_id") or 0)
                result = finalize_case_create_intent(token, rarity_exp=CASES_DROP_RARITY_EXP)
                if not result.get("ok"):
                    update_balance(user_id, int(intent.get("fee_stars") or 50))
                    add_transaction(
                        user_id,
                        "case_create_fee_refund",
                        int(intent.get("fee_stars") or 50),
                        "done",
                        f"payload={payload};reason={result.get('error', 'unknown')}",
                    )
                    set_case_intent_error(token, result.get("error") or "case_create_failed")
                    try:
                        bot.send_message(user_id, "❌ Не удалось создать кейс после оплаты. Комиссия автоматически возвращена на баланс Stars.")
                    except Exception:
                        pass
                    return

                case_id = int(result.get("case_id") or 0)
                add_transaction(
                    user_id,
                    "case_create_fee",
                    -int(intent.get("fee_stars") or 50),
                    "done",
                    f"telegram_payment_charge_id={sp.telegram_payment_charge_id};payload={payload};case_id={case_id}",
                )
                publish_result = publish_case_announcement(case_id)
                try:
                    if publish_result.get("ok"):
                        bot.send_message(user_id, "✅ Комиссия оплачена. Кейс создан и опубликован в канале.")
                    else:
                        bot.send_message(user_id, f"✅ Кейс создан, но пост в канал не отправился: {publish_result.get('message') or publish_result.get('error')}.")
                except Exception:
                    pass
                return

            if payload.startswith("caseopen:"):
                token = payload.split(":", 1)[1].strip()
                intent = mark_case_open_intent_paid(
                    token,
                    payment_payload=f"telegram_payment_charge_id={sp.telegram_payment_charge_id};payload={payload}",
                )
                if not intent:
                    return
                if str(intent.get("status") or "") in {"completed", "failed"}:
                    return

                user_id = int(intent.get("opener_user_id") or 0)
                result = finalize_case_open_intent(token)
                if not result.get("ok"):
                    logger.warning("case_open_finalize_failed user_id=%s token=%s error=%s", user_id, token, result.get("error"))
                    refund_stars = int(intent.get("price_stars") or 0)
                    if refund_stars > 0:
                        update_balance(user_id, refund_stars)
                        add_transaction(
                            user_id,
                            "case_open_refund_stars",
                            refund_stars,
                            "done",
                            f"payload={payload};reason={result.get('error', 'unknown')};case_id={int(intent.get('case_id') or 0)}",
                        )
                    set_case_open_intent_error(token, result.get("error") or "case_open_failed")
                    try:
                        bot.send_message(
                            user_id,
                            "❌ Не удалось открыть кейс после оплаты. Сумма автоматически возвращена на игровой баланс Stars.",
                        )
                    except Exception:
                        pass
                else:
                    logger.info("case_open_completed user_id=%s token=%s open_id=%s", user_id, token, result.get("open_id"))
                return

            if payload.startswith("giftwithdraw:"):
                token = payload.split(":", 1)[1].strip()
                intent = mark_gift_withdraw_payment_intent_paid(
                    token,
                    payment_payload=f"telegram_payment_charge_id={sp.telegram_payment_charge_id};payload={payload}",
                )
                if not intent:
                    return

                user_id = int(intent.get("user_id") or 0)
                payload_items = []
                try:
                    payload_data = json.loads(str(intent.get("payload") or "").strip() or "{}")
                except Exception:
                    payload_data = {}
                if isinstance(payload_data, dict) and payload_data.get("type") == "gift_withdraw_batch":
                    payload_items = payload_data.get("items") or []
                if not payload_items:
                    payload_items = [{
                        "gift_code": str(intent.get("gift_code") or ""),
                        "gift_name": str(intent.get("gift_name") or ""),
                        "qty": int(intent.get("qty") or 1),
                        "fee_stars": int(intent.get("fee_stars") or 25),
                    }]

                created_request_ids = []
                failed_items = []
                already_paid = bool(intent.get("_already_paid"))
                for item in payload_items:
                    request_id, error_code = create_gift_withdrawal(
                        user_id,
                        str(item.get("gift_code") or ""),
                        str(item.get("gift_name") or ""),
                        qty=max(1, int(item.get("qty") or 1)),
                        fee_stars=max(0, int(item.get("fee_stars") or 0)),
                        charge_fee_from_balance=False,
                        user_message=str(intent.get("message_text") or ""),
                    )
                    if error_code == "gift_withdraw_already_pending":
                        existing = get_active_gift_withdrawal(user_id, str(item.get("gift_code") or ""))
                        if existing and int(existing.get("id") or 0) > 0:
                            created_request_ids.append(int(existing.get("id") or 0))
                        else:
                            failed_items.append({"gift_code": str(item.get("gift_code") or ""), "error": error_code})
                    elif error_code:
                        failed_items.append({"gift_code": str(item.get("gift_code") or ""), "error": error_code})
                    elif request_id:
                        request_id_value = 0
                        if isinstance(request_id, dict):
                            request_id_value = int(request_id.get("id") or 0)
                        else:
                            request_id_value = int(request_id or 0)
                        if request_id_value > 0:
                            created_request_ids.append(request_id_value)
                        else:
                            failed_items.append({"gift_code": str(item.get("gift_code") or ""), "error": "invalid_request_id"})

                if not created_request_ids:
                    logger.warning(
                        "Gift withdraw request creation failed after payment: user_id=%s token=%s failed_items=%s",
                        user_id,
                        token,
                        failed_items,
                    )
                    try:
                        bot.send_message(user_id, 'Не удалось создать заявку на вывод подарка. Попробуйте ещё раз.')
                    except Exception:
                        pass
                    return

                if not already_paid:
                    add_transaction(
                        user_id,
                        "gift_withdraw_fee",
                        -int(intent.get("fee_stars") or 25),
                        "done",
                        f"telegram_payment_charge_id={sp.telegram_payment_charge_id};payload={payload};request_ids={','.join(str(x) for x in created_request_ids)}",
                    )

                try:
                    if failed_items:
                        bot.send_message(user_id, f"Комиссия оплачена. Создано заявок на вывод: {len(created_request_ids)}. Ошибок: {len(failed_items)}.")
                    elif len(created_request_ids) > 1:
                        bot.send_message(user_id, f"Комиссия оплачена. Создано заявок на вывод: {len(created_request_ids)}.")
                    else:
                        bot.send_message(user_id, 'Комиссия оплачена. Заявка на вывод подарка успешно создана.')
                except Exception:
                    pass
                return

            parts = payload.split(":")
            if len(parts) < 4 or parts[0] != "stars":
                return

            user_id = int(parts[1])
            amount = int(parts[2])
            charge_id = str(sp.telegram_payment_charge_id or "").strip()

            ensure_user(user_id)
            if charge_id:
                if not _reserve_successful_payment_event(charge_id, user_id, payload):
                    logger.info(
                        "successful_payment duplicate ignored user_id=%s charge_id=%s payload=%s",
                        user_id,
                        charge_id,
                        payload,
                    )
                    return

            update_balance(user_id, amount)

            add_transaction(
                user_id,
                "buy_stars",
                amount,
                "done",
                f"telegram_payment_charge_id={sp.telegram_payment_charge_id};payload={payload}",
            )

            try:
                bot.send_message(
                    user_id,
                    f"✅ Оплата прошла успешно\nНачислено: {amount}⭐"
                )
            except Exception:
                pass

        except Exception as e:
            print("successful_payment error:", e)




    @bot.message_handler(commands=["gift", "deposit_gift"])
    def create_gift_request_handler(message):
        try:
            if not message.from_user:
                return
            parts = (message.text or '').split(maxsplit=3)
            if len(parts) < 2:
                bot.reply_to(message, "Формат: /gift Название | количество | цена_в_stars\nПример: /gift Teddy Bear | 1 | 250")
                return
            raw = parts[1] if len(parts) == 2 else ' '.join(parts[1:])
            chunks = [chunk.strip() for chunk in raw.split('|')]
            gift_name = chunks[0] if chunks else ''
            qty = int(chunks[1]) if len(chunks) > 1 and chunks[1].isdigit() else 1
            stars_value = int(chunks[2]) if len(chunks) > 2 and chunks[2].isdigit() else 0
            request_id = create_gift_request(message.from_user.id, gift_name, qty=qty, stars_value=stars_value, source_bot=GIFT_BANK_USERNAME)
            bot.reply_to(message, f"✅ Заявка #{request_id} создана. После подтверждения подарок появится в инвентаре Mini App.")
        except Exception as e:
            bot.reply_to(message, f"Ошибка: {e}")

    @bot.message_handler(commands=["mygifts"])
    def my_gifts_handler(message):
        try:
            if not message.from_user:
                return
            items = get_gift_inventory(message.from_user.id)
            if not items:
                bot.reply_to(message, "У тебя пока нет подарков в инвентаре.")
                return
            lines = ["🎁 Твой инвентарь:"]
            for item in items[:20]:
                value = int(item.get('stars_value') or 0)
                value_text = f" • {value}⭐" if value else ''
                lines.append(f"• {item.get('gift_name')} ×{item.get('qty')}{value_text}")
            bot.reply_to(message, "\n".join(lines))
        except Exception as e:
            bot.reply_to(message, f"Ошибка: {e}")
