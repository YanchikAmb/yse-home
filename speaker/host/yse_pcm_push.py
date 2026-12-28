# -*- coding: utf-8 -*-
"""Шлёт сырой PCM на колонку, у которой нет aplay. stdin — s16le, аргументы: url rate channels role."""
import http.client
import json
import socket
import sys
from urllib.parse import urlparse


def reply_timeout(sent, rate, channels):
    """Секунды ожидания подтверждения: длительность уже отправленного звука и запас."""
    try:
        rate_n = max(8000, int(rate))
        channels_n = max(1, int(channels))
    except (TypeError, ValueError):
        rate_n, channels_n = 48000, 1
    seconds = max(0, int(sent)) / float(rate_n * channels_n * 2)
    return min(60.0, max(10.0, seconds + 5.0))


def main():
    url, rate, channels, role = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
    parsed = urlparse(url)
    host = parsed.hostname
    port = parsed.port or 80
    path = parsed.path or "/"
    sock = socket.create_connection((host, port), 5)
    head = (
        "POST %s HTTP/1.0\r\n"
        "Host: %s\r\n"
        "Content-Type: application/octet-stream\r\n"
        "X-Rate: %s\r\n"
        "X-Channels: %s\r\n"
        "X-Role: %s\r\n"
        "Connection: close\r\n"
        "\r\n" % (path, host, rate, channels, role)
    )
    sock.sendall(head.encode("ascii"))
    sent = 0
    while True:
        chunk = sys.stdin.buffer.read(4800 * 4)
        if not chunk:
            break
        sent += len(chunk)
        sock.sendall(chunk)
    try:
        sock.shutdown(socket.SHUT_WR)
        if role != "voice":
            sock.recv(256)
            return 0
        # Макс отвечает только после проигрывания последнего кадра AudioTrack.
        # Если звук ушёл быстрее эфира, ждать нужно всю длительность ответа.
        sock.settimeout(reply_timeout(sent, rate, channels))
        with http.client.HTTPResponse(sock) as response:
            response.begin()
            if response.status != 200:
                return 1
            result = json.loads(response.read(1024))
            return 0 if isinstance(result, dict) and result.get("ok") is True else 1
    except (OSError, http.client.HTTPException, ValueError):
        return 1 if role == "voice" else 0
    finally:
        sock.close()


if __name__ == "__main__":
    sys.exit(main())
