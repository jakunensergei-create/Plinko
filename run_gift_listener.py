from bot import AUTO_GIFT_SYNC_ENABLED, run_gift_listener


if __name__ == "__main__":
    if not AUTO_GIFT_SYNC_ENABLED:
        print("Gift listener disabled: AUTO_GIFT_SYNC_ENABLED=0")
    else:
        run_gift_listener()
