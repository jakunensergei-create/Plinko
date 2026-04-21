# -*- coding: utf-8 -*-
import os
import socket

def prefer_ipv4():
    original_getaddrinfo = socket.getaddrinfo

    def _ipv4_first(host, port, family=0, type=0, proto=0, flags=0):
        results = original_getaddrinfo(host, port, family, type, proto, flags)
        ipv4 = [r for r in results if r[0] == socket.AF_INET]
        others = [r for r in results if r[0] != socket.AF_INET]
        return ipv4 + others

    socket.getaddrinfo = _ipv4_first

def build_pytelegrambot_proxy():
    proxy_url = (os.getenv("TELEGRAM_PROXY") or os.getenv("HTTPS_PROXY") or os.getenv("https_proxy") or "").strip()
    if not proxy_url:
        return None
    return {"https": proxy_url}

def build_telethon_proxy():
    proxy_url = (os.getenv("TG_MTProto_PROXY") or os.getenv("TELEGRAM_PROXY") or "").strip()
    if not proxy_url:
        return None

    # format: socks5://user:pass@host:port  or socks5://host:port
    # telethon accepts tuple: (scheme, host, port, username, password)
    import urllib.parse
    parsed = urllib.parse.urlparse(proxy_url)
    scheme = (parsed.scheme or "socks5").lower()
    host = parsed.hostname
    port = parsed.port
    username = urllib.parse.unquote(parsed.username) if parsed.username else None
    password = urllib.parse.unquote(parsed.password) if parsed.password else None
    if not host or not port:
        return None
    return (scheme, host, int(port), username, password)
