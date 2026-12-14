"""Локальный SMTP-заглушка для проверки подмены без внешнего сервера.

Слушает порт, принимает EHLO/HELO, MAIL FROM, RCPT TO, DATA и пишет принятое
письмо в ``outbox/*.eml``. Нужен, чтобы прогнать весь путь «форма → SMTP → MIME»
на ноутбуке, не настраивая реальный релей.

Запуск:  ``./.venv/bin/python fake_smtp.py [--port 1025] [--outbox outbox]``
"""

from __future__ import annotations

import argparse
import re
import socketserver
import threading
from datetime import datetime
from pathlib import Path
from uuid import uuid4

#: Каталог проекта: outbox/ и mailbox/ лежат рядом с модулем по умолчанию.
BASE_DIR = Path(__file__).resolve().parent

#: Порт заглушки по умолчанию (совпадает с ``--port`` в ``main``).
DEFAULT_PORT = 1025

#: Разрешённые SMTP-команды и то, что заглушка отвечает на каждую.
GREETING = "220 fake-smtp ESMTP EmailTester"
QUIT_REPLY = "221 Bye"


class SmtpHandler(socketserver.StreamRequestHandler):
    """Обслуживает одно SMTP-соединение до QUIT."""

    outbox: Path = Path("outbox")
    #: Куда складывать копии по ящикам получателей; пусто = не доставлять.
    mailbox: Path | None = None

    def _send(self, line: str) -> None:
        self.wfile.write((line + "\r\n").encode("utf-8"))
        self.wfile.flush()

    def handle(self) -> None:
        self._send(GREETING)
        mail_from = ""
        rcpt_to: list[str] = []

        while True:
            raw = self.rfile.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            command, _, argument = line.partition(" ")

            keyword = command.split()[0].upper() if command.split() else ""
            if keyword == "EHLO" or keyword == "HELO":
                # AUTH объявляем отдельной continuation-строкой в виде «250-AUTH …»:
                # smtplib разбирает именно такой вид (плюс старый «AUTH=PLAIN»), и
                # без него login() упал бы с SMTPNotSupportedError.
                self._send("250-fake-smtp")
                self._send("250-AUTH PLAIN LOGIN")
                self._send("250 SIZE 10485760")
            elif keyword == "MAIL":
                mail_from = _extract_address(argument)
                self._send("250 Ok")
            elif keyword == "RCPT":
                address = _extract_address(argument)
                if address:
                    rcpt_to.append(address)
                self._send("250 Ok")
            elif keyword == "DATA":
                self._send("354 End data with <CR><LF>.<CR><LF>")
                data_lines: list[str] = []
                while True:
                    data_line = self.rfile.readline()
                    if not data_line:
                        break
                    text = data_line.decode("utf-8", "replace").rstrip("\r\n")
                    if text == ".":
                        break
                    data_lines.append(text)
                path = self._write_message(mail_from, rcpt_to, data_lines)
                self._send(f"250 Ok: queued as {path.stem}")
                mail_from = ""
                rcpt_to = []
            elif keyword == "RSET":
                mail_from = ""
                rcpt_to = []
                self._send("250 Ok")
            elif keyword == "NOOP":
                self._send("250 Ok")
            elif keyword == "QUIT":
                self._send(QUIT_REPLY)
                break
            elif keyword == "AUTH":
                # Acceptим любой AUTH: заглушка не проверяет учётные данные.
                self._send("235 Authentication successful")
            elif keyword == "STARTTLS":
                # Не поддерживаем TLS: говорим «не умею», чтобы клиент не падал
                # с непонятной ошибкой.
                self._send("421 4.7.0 STARTTLS not available on fake-smtp")
            else:
                self._send("250 Ok")

    def _write_message(self, mail_from: str, rcpt_to: list[str], lines: list[str]) -> Path:
        """Сохраняет письмо и возвращает путь к файлу в outbox.

        Имя содержит timestamp + уникальный хвост: без хвоста два письма,
        принятых в пределах одной секунды, перезаписали бы друг друга.
        """
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        self.outbox.mkdir(parents=True, exist_ok=True)
        path = self.outbox / f"{stamp}-{uuid4().hex[:8]}.eml"
        content = self._render(mail_from, rcpt_to, lines)
        path.write_bytes(content)
        self._deliver(content, rcpt_to)
        return path

    @staticmethod
    def _render(mail_from: str, rcpt_to: list[str], lines: list[str]) -> bytes:
        """Служебные заголовки + принятое письмо, как это делает реальный сервер.

        ``Received`` и ``X-Fake-SMTP-*`` добавляются **в начало блока заголовков
        письма**, а не отдельным блоком перед ним: пустая строка между ними
        означала бы конец заголовков, и ``From`` ушёл бы в тело письма — парсер
        (и compat32, и policy.SMTP) вернул бы всего один заголовок.

        Пишем байты, а не текст: ``write_text`` транслирует переводы строк под
        платформу, а MIME требует ровно CRLF.
        """
        prefix = [
            f"Received: from fake-smtp by fake-smtp "
            f"for {'/'.join(rcpt_to) or 'unknown'};",
            f"\twith SMTP id {uuid4().hex[:8]}; "
            f"{datetime.now().strftime('%a, %d %b %Y %H:%M:%S %z')}",
            f"X-Fake-SMTP-MAIL-FROM: {mail_from or '(none)'}",
            f"X-Fake-SMTP-RCPT-TO: {', '.join(rcpt_to) or '(none)'}",
        ]
        message = "\r\n".join(prefix + lines)
        return (message + "\r\n").encode("utf-8")

    def _deliver(self, content: bytes, rcpt_to: list[str]) -> None:
        """Копирует письмо в ``mailbox/<адрес>/`` — «ящик получателя».

        Нужно, чтобы доставку можно было проверить по адресату, а не только по
        тому, что сервер сказал 250: читаем .eml из ящика и смотрим, что в нём.
        """
        if not self.mailbox:
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        for address in rcpt_to:
            box = self.mailbox / re.sub(r"[^A-Za-z0-9._@+-]", "_", address)
            box.mkdir(parents=True, exist_ok=True)
            (box / f"{stamp}-{uuid4().hex[:8]}.eml").write_bytes(content)


def _extract_address(argument: str) -> str:
    """Достаёт адрес из ``MAIL FROM:<a@b>`` / ``RCPT TO:<a@b>``."""
    match = re.search(r"<([^>]+)>", argument)
    if match:
        return match.group(1).strip()
    return argument.partition(":")[2].strip()


class ThreadingTCPServer(socketserver.ThreadingTCPServer):
    """Позволяет переиспользовать порт и обслуживать соединения в потоках."""

    allow_reuse_address = True
    daemon_threads = True


def start_server(host: str = "127.0.0.1",
                 port: int = DEFAULT_PORT,
                 outbox: Path | None = None,
                 mailbox: Path | None = None,
                 daemon: bool = True) -> tuple[ThreadingTCPServer, threading.Thread | None]:
    """Поднимает заглушку и возвращает ``(сервер, поток)``.

    В отличие от ``main`` не блокируется: ``serve_forever`` уходит в поток, поэтому
    заглушку можно поднять изнутри ``app.py`` и сразу отдать управление UI. При
    ``daemon=True`` поток не держит процесс на себе — иначе Ctrl+C в ``app.py``
    не сработал бы, пока работает заглушка.

    Порт занят (например, ``fake_smtp.py`` уже запущен отдельно) — ``OSError``:
    вызывающий решает, падать ему или считать чужой сервер достаточным.
    """
    SmtpHandler.outbox = outbox or BASE_DIR / "outbox"
    SmtpHandler.mailbox = mailbox if mailbox is not None else BASE_DIR / "mailbox"

    server = ThreadingTCPServer((host, port), SmtpHandler)
    thread: threading.Thread | None = None
    if daemon:
        thread = threading.Thread(
            target=server.serve_forever,
            name="fake-smtp",
            daemon=True,
        )
        thread.start()
    return server, thread


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fake-smtp", description="Локальный SMTP-заглушка.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--outbox", type=Path, default=BASE_DIR / "outbox")
    parser.add_argument("--mailbox", type=Path, default=None,
                        help="Куда класть копии по ящикам получателей (по умолчанию mailbox/)")
    parser.add_argument("--no-mailbox", action="store_true", help="Не доставлять по ящикам")
    args = parser.parse_args(argv)

    if args.no_mailbox:
        SmtpHandler.mailbox = None
    else:
        SmtpHandler.mailbox = args.mailbox or BASE_DIR / "mailbox"
    SmtpHandler.outbox = args.outbox

    # Ветки ``serve_forever`` здесь нет: CLI должен стоять до Ctrl+C.
    server = ThreadingTCPServer((args.host, args.port), SmtpHandler)
    boxes = SmtpHandler.mailbox or "(выкл)"
    print(f"fake-smtp: smtp://{args.host}:{args.port}  outbox={args.outbox}  mailbox={boxes}")
    print("Ctrl+C — выйти")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
