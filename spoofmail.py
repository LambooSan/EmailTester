"""Сборка и отправка писем с подменой отправителя.

Модуль не зависит от Flask: его можно использовать и из CLI
(``python3 spoofmail.py --dry-run``), и из веб-интерфейса.

Важно про терминологию: заголовок ``From`` (и ``Sender``) — обычный MIME-заголовок,
его можно заполнить кем угодно. Реальный «адрес отправителя» на уровне SMTP — это
envelope-адрес (команда ``MAIL FROM``). По умолчанию тула берёт его из ``return_path``
(или из домена ``From``) и подставляет в ``MAIL FROM``, поэтому display-name и адрес
в ``From`` могут свободно расходиться с тем, что примет сервер.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import smtplib
import ssl
from dataclasses import dataclass, field, asdict, fields
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.utils import formatdate, formataddr, make_msgid
from pathlib import Path
from typing import Any

DEFAULT_DOMAIN = "localdomain"

#: Заголовки, которые «воюют» между собой при подмене отправителя.
SPOOFABLE_HEADERS = ("From", "Sender", "Reply-To", "Return-Path", "Resent-From")


class MailError(Exception):
    """Ошибка сборки или отправки письма."""


@dataclass
class SmtpSettings:
    """Параметры SMTP-сервера, через который уходит письмо."""

    host: str = "localhost"
    port: int = 25
    username: str = ""
    password: str = ""
    security: str = "none"  # none | starttls | ssl
    timeout: float = 20.0
    local_hostname: str = ""

    SECURITY_OPTIONS = ("none", "starttls", "ssl")

    def __post_init__(self) -> None:
        self.security = (self.security or "none").lower()
        if self.security not in self.SECURITY_OPTIONS:
            raise MailError(
                f"Неизвестный режим security: {self.security!r} "
                f"(ожидается один из: {', '.join(self.SECURITY_OPTIONS)})"
            )

    def client(self) -> smtplib.SMTP:
        """Открывает соединение согласно ``security``."""
        if self.security == "ssl":
            return smtplib.SMTP_SSL(
                self.host,
                self.port,
                context=ssl.create_default_context(),
                timeout=self.timeout,
                local_hostname=self.local_hostname or None,
            )
        client: smtplib.SMTP = smtplib.SMTP(
            self.host,
            self.port,
            timeout=self.timeout,
            local_hostname=self.local_hostname or None,
        )
        if self.security == "starttls":
            client.starttls(context=ssl.create_default_context())
        return client

    def redacted(self) -> dict[str, Any]:
        """Копия настроек для показа в UI (пароль скрыт)."""
        data = asdict(self)
        data["password"] = "•" * 8 if self.password else ""
        return data


@dataclass
class SpoofedMail:
    """Описание одного поддельного письма."""

    from_display: str = ""
    from_address: str = ""
    sender_address: str = ""  # заголовок Sender; пусто = не ставить
    to: str = ""
    cc: str = ""
    subject: str = "EmailTester: spoofed message"
    body: str = ""
    html: bool = False
    reply_to: str = ""
    return_path: str = ""  # envelope MAIL FROM
    message_id_domain: str = ""
    extra_headers: dict[str, str] = field(default_factory=dict)
    date: str = ""  # RFC 2822; пусто = текущее время
    #: Пути к файлам-вложениям. Пусто = письмо без вложений (multipart не строится,
    #: остаётся одиночное text/plain или text/html).
    attachments: list[str] = field(default_factory=list)

    @property
    def recipients(self) -> list[str]:
        """Все адреса в envelope: To + Cc."""
        out: list[str] = []
        for chunk in (self.to, self.cc):
            out.extend(part.strip() for part in chunk.split(",") if part.strip())
        return out

    def attachment_paths(self) -> list[Path]:
        """Пути вложений без пустых строк, в порядке указания."""
        return [Path(item.strip()) for item in self.attachments if item and item.strip()]

    @property
    def has_attachments(self) -> bool:
        return bool(self.attachment_paths())

    def effective_return_path(self) -> str:
        """Envelope-адрес (MAIL FROM): явный return_path, иначе адрес из From.

        Пустой return_path — не «домен From», а именно адрес: ``MAIL FROM:`` требует
        path или обратный адрес, а не голое доменное имя.
        """
        if self.return_path.strip():
            return self.return_path.strip()
        if "@" in self.from_address:
            return self.from_address.strip()
        return DEFAULT_DOMAIN

    def validate(self) -> None:
        """Бросает ``MailError`` на очевидных ошибках ввода."""
        if not self.from_address.strip():
            raise MailError("Укажите адрес в From.")
        if "@" not in self.from_address:
            raise MailError(f"Некорректный адрес в From: {self.from_address!r}")
        if not self.recipients:
            raise MailError("Укажите хотя бы одного получателя в To.")
        for addr in self.recipients:
            if "@" not in addr:
                raise MailError(f"Некорректный получатель: {addr!r}")
        for name, value in (
            ("Sender", self.sender_address),
            ("Reply-To", self.reply_to),
            ("Return-Path", self.return_path),
        ):
            value = value.strip()
            if value and "@" not in value:
                raise MailError(f"Некорректный заголовок {name}: {value!r}")
        for path in self.attachment_paths():
            if not path.is_file():
                raise MailError(f"Файл вложения не найден: {path}")
            if path.is_dir():
                raise MailError(f"Вложение — каталог, а не файл: {path}")


@dataclass
class SendResult:
    """Итог одной отправки: что ушло и что сказал сервер."""

    ok: bool
    envelope_from: str = ""
    envelope_to: list[str] = field(default_factory=list)
    server_response: str = ""
    transcript: list[str] = field(default_factory=list)  # MAIL/RCPT/DATA и ответы сервера
    message_id: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    raw: str = ""
    error: str = ""
    sent_at: str = ""
    dry_run: bool = False
    #: Имена вложений, которые ушли в этом письме (пусто = письмо без вложений).
    attachments: list[str] = field(default_factory=list)

    def as_log_entry(self) -> dict[str, Any]:
        return {
            "sent_at": self.sent_at,
            "ok": self.ok,
            "dry_run": self.dry_run,
            "envelope_from": self.envelope_from,
            "envelope_to": self.envelope_to,
            "message_id": self.message_id,
            "headers": self.headers,
            "server_response": self.server_response,
            "transcript": self.transcript,
            "attachments": self.attachments,
            "error": self.error,
            "raw": self.raw,
        }


def _sanitize_header(value: str) -> str:
    """Убирает CRLF из значения заголовка.

    Иначе строка вида ``x@y.z\\nBcc: victim`` добавила бы в письмо лишние
    заголовки (header injection). Длинные значения режутся до 998 символов —
    лимит RFC 5322 на строку заголовка.
    """
    cleaned = value.replace("\r", " ").replace("\n", " ").strip()
    return cleaned[:998]


def build_message(mail: SpoofedMail) -> tuple[EmailMessage, str, list[str]]:
    """Собирает письмо; возвращает (сообщение, raw-строка, список envelope-to).

    Пустые ``Sender``/``Reply-To`` в письмо не попадают: заголовок появляется
    только если его явно заполнили.
    """
    mail.validate()

    from_address = _sanitize_header(mail.from_address)
    display = _sanitize_header(mail.from_display)
    from_header = formataddr((display, from_address)) if display else from_address

    message = EmailMessage()
    message["From"] = from_header
    message["To"] = ", ".join(part.strip() for part in mail.to.split(",") if part.strip())
    if mail.cc.strip():
        message["Cc"] = ", ".join(part.strip() for part in mail.cc.split(",") if part.strip())
    message["Subject"] = _sanitize_header(mail.subject)

    if mail.sender_address.strip():
        message["Sender"] = _sanitize_header(mail.sender_address)
    if mail.reply_to.strip():
        # Reply-To намеренно БЕЗ display-name из From: при подмене отправителя это
        # отдельный адрес («From: CEO, а отвечает другой ящик»), и притягивать туда
        # чужое имя — как раз то, что должно быть видно в заголовках.
        message["Reply-To"] = _sanitize_header(mail.reply_to)

    idomain = _sanitize_header(mail.message_id_domain) or from_address.rsplit("@", 1)[-1]
    message["Message-ID"] = make_msgid(domain=idomain or DEFAULT_DOMAIN)
    message["Date"] = _sanitize_header(mail.date) or formatdate(localtime=True)

    for name, value in mail.extra_headers.items():
        key = (name or "").strip().title()
        value = (value or "").strip()
        if key and value:
            value = _sanitize_header(value)
            # From/To/Subject/Sender/Reply-To/Cc/Date/Message-ID уже стоят в письме,
            # а EmailMessage держит не более одного экземпляра каждого из них:
            # ``message[key] = ...`` на таком имени бросает ValueError (и ронял
            # /api/send и CLI в трейсбек вместо ошибки ввода). Угадываем по
            # наличию заголовка: есть — replace_header, нет — обычная установка.
            if key in message:
                message.replace_header(key, value)
            else:
                message[key] = value

    if mail.html:
        message.set_content(mail.body, subtype="html")
    else:
        message.set_content(mail.body)

    # Вложения: add_attachment сам переводит сообщение в multipart/mixed. Без них
    # письмо остаётся одиночным text/plain|html — это и есть «вариант без вложения».
    for path in mail.attachment_paths():
        maintype, subtype = guess_mime_type(path)
        message.add_attachment(
            path.read_bytes(),
            maintype=maintype,
            subtype=subtype,
            filename=path.name,
        )

    # as_bytes(policy=SMTP) — ровно те байты, что уйдут по проводу.
    raw = message.as_bytes(policy=policy.SMTP).decode("ascii", "replace")
    return message, raw, mail.recipients


def guess_mime_type(path: Path) -> tuple[str, str]:
    """MIME-тип вложения по имени файла.

    ``mimetypes.guess_type`` возвращает ``(type, encoding)`` и ``None`` для
    неизвестных расширений; для вложений нужен явный fallback — ``application/octet-stream``.
    """
    guessed, _encoding = mimetypes.guess_type(path.name)
    if guessed and "/" in guessed:
        maintype, subtype = guessed.split("/", 1)
        return maintype, subtype
    return "application", "octet-stream"


def send_message(mail: SpoofedMail, smtp: SmtpSettings, dry_run: bool = False) -> SendResult:
    """Отправляет письмо. При ``dry_run`` только собирает его, не трогая сеть."""
    message, raw, recipients = build_message(mail)
    envelope_from = mail.effective_return_path()

    headers = {name: str(value) for name, value in message.items()}
    headers["Return-Path"] = f"<{envelope_from}>"

    result = SendResult(
        ok=False,
        envelope_from=envelope_from,
        envelope_to=list(recipients),
        message_id=str(message["Message-ID"]),
        headers=headers,
        raw=raw,
        sent_at=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        dry_run=dry_run,
        attachments=[path.name for path in mail.attachment_paths()],
    )

    if dry_run:
        result.ok = True
        result.server_response = "dry-run: письмо собрано, соединение не открывалось"
        return result

    try:
        with smtp.client() as client:
            client.ehlo()
            if smtp.username:
                client.login(smtp.username, smtp.password)
                client.ehlo()  # после AUTH сервер сбрасывает расширения

            # Отправляем из auth-логина, если он есть: иначе сервер с проверкой
            # MAIL FROM против авторизации откажет.
            mail_from = smtp.username or envelope_from

            # Команды дёргаем вручную, а не через send_message: нужен точный
            # контроль MAIL FROM/RCPT TO (собственный envelope) и ответ сервера.
            # В Python 3.12+ smtplib не хранит ответ в атрибуте ``client.reply`` —
            # он возвращается парой (code, message), поэтому пишем его в transcript.
            def step(command: tuple[int, Any]) -> tuple[int, str]:
                code, reply = command
                text = f"{code} {_as_text(reply)}".strip()
                result.transcript.append(text)
                return code, text

            code, _reply = step(client.mail(f"<{mail_from}>"))
            if code != 250:
                result.error = f"Сервер отклонил MAIL FROM <{mail_from}>: {code}"
                return result

            for recipient in recipients:
                code, _reply = step(client.rcpt(f"<{recipient}>"))
                if code not in (250, 251):
                    result.error = f"Сервер отклонил получателя {recipient}: {code}"
                    return result

            code, _reply = step(client.data(_smtp_bytes(message)))
            result.server_response = f"{code} {str(_reply)}".strip()
            result.ok = code == 250
            if not result.ok:
                result.error = f"Сервер отклонил DATA: {code}"
    except smtplib.SMTPNotSupportedError as exc:
        # Сервер не объявил нужное расширение (AUTH/STARTTLS) — это конфиг, а не
        # обрыв соединения, поэтому говорим об этом явно.
        result.error = f"Сервер не поддерживает это: {exc}"
        result.ok = False
    except (smtplib.SMTPException, OSError) as exc:
        result.error = f"{type(exc).__name__}: {exc}"
        result.ok = False

    return result


def _smtp_bytes(message: EmailMessage) -> bytes:
    """Байты письма ровно в том профиле, который ждёт SMTP-сервер."""
    return message.as_bytes(policy=policy.SMTP)


def _as_text(reply: Any) -> str:
    """Ответ сервера как читаемый текст.

    ``smtplib`` в новых версиях возвращает message в ``bytes``, и ``str()`` даёт
    ``b'Ok'`` — в логе это выглядит мусором, поэтому декодируем.
    """
    if isinstance(reply, bytes):
        return reply.decode("utf-8", "replace").strip()
    return str(reply).strip()

# ---------------------------------------------------------------------------
# Профиль настроек: хранится в config.json рядом с модулем
# ---------------------------------------------------------------------------

DEFAULT_CONFIG = {
    "smtp": {
        "host": "localhost",
        "port": 1025,
        "username": "",
        "password": "",
        "security": "none",
        "timeout": 20.0,
        "local_hostname": "",
    },
    "mail": {
        "from_display": "IT Support",
        "from_address": "support@corp.example.com",
        "sender_address": "",
        "to": "",
        "cc": "",
        "subject": "EmailTester: spoofed message",
        "body": "",
        "html": False,
        "reply_to": "",
        "return_path": "",
        "message_id_domain": "",
        "extra_headers": {},
        "attachments": [],
    },
}


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Рекурсивный merge словаря поверх базового (без мутации аргументов)."""
    result = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(path: Path) -> dict[str, Any]:
    """Читает config.json; отсутствующий файл отдаёт значения по умолчанию."""
    if not path.is_file():
        return _deep_merge(DEFAULT_CONFIG, {})
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return _deep_merge(DEFAULT_CONFIG, {})
    if not isinstance(data, dict):
        return _deep_merge(DEFAULT_CONFIG, {})
    return _deep_merge(DEFAULT_CONFIG, data)


def save_config(path: Path, config: dict[str, Any]) -> None:
    """Атомарно пишет config.json (сначала .tmp, потом replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def smtp_from_dict(data: dict[str, Any]) -> SmtpSettings:
    """Собирает ``SmtpSettings`` из словаря, отбрасывая лишние ключи."""
    allowed = {f.name for f in fields(SmtpSettings) if not f.name.startswith("_")}
    kwargs: dict[str, Any] = {k: v for k, v in data.items() if k in allowed}
    if "port" in kwargs:
        try:
            kwargs["port"] = int(kwargs["port"] or 0)
        except (TypeError, ValueError):
            kwargs["port"] = SmtpSettings.port
    if "timeout" in kwargs:
        try:
            kwargs["timeout"] = float(kwargs["timeout"] or SmtpSettings.timeout)
        except (TypeError, ValueError):
            kwargs["timeout"] = SmtpSettings.timeout
    return SmtpSettings(**kwargs)


def mail_from_dict(data: dict[str, Any]) -> SpoofedMail:
    """Собирает ``SpoofedMail`` из словаря, отбрасывая лишние ключи."""
    allowed = {f.name for f in fields(SpoofedMail) if not f.name.startswith("_")}
    kwargs: dict[str, Any] = {k: v for k, v in data.items() if k in allowed}
    if "html" in kwargs:
        kwargs["html"] = bool(kwargs["html"])
    extra = kwargs.get("extra_headers")
    if not isinstance(extra, dict):
        kwargs["extra_headers"] = {}
    attachments = kwargs.get("attachments")
    if isinstance(attachments, str):
        # В конфиге/форме список путей живёт как текст: по пути на строку.
        attachments = [line.strip() for line in attachments.splitlines() if line.strip()]
    if not isinstance(attachments, list):
        kwargs["attachments"] = []
    else:
        kwargs["attachments"] = [str(item) for item in attachments]
    return SpoofedMail(**kwargs)


def config_from_parts(smtp: dict[str, Any], mail: dict[str, Any]) -> dict[str, Any]:
    """Приводит пару словарей к формату config.json."""
    merged = _deep_merge(DEFAULT_CONFIG, {"smtp": smtp, "mail": mail})
    merged["smtp"] = {k: v for k, v in merged["smtp"].items()}
    return merged


def parse_extra_headers(text: str) -> dict[str, str]:
    """Разбирает поле «доп. заголовки»: по одной паре ``Имя: значение`` на строку."""
    result: dict[str, str] = {}
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        name = name.strip()
        if name:
            result[name] = value.strip()
    return result


def format_extra_headers(headers: dict[str, str]) -> str:
    """Обратный разбор: пары заголовков в текст поля формы."""
    return "\n".join(f"{name}: {value}" for name, value in (headers or {}).items())


def parse_paths(text: str) -> list[str]:
    """Разбирает поле «вложения»: по одному пути на строку."""
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def format_paths(paths: list[str] | None) -> str:
    """Обратный разбор: пути вложений в текст поля формы."""
    return "\n".join(paths or [])


def build_from_cli(args: argparse.Namespace) -> tuple[SpoofedMail, SmtpSettings]:
    """Собирает пару (письмо, SMTP) из аргументов командной строки."""
    mail = SpoofedMail(
        from_display=args.from_display,
        from_address=args.from_address,
        sender_address=args.sender,
        to=args.to,
        cc=args.cc,
        subject=args.subject,
        body=args.body,
        html=args.html,
        reply_to=args.reply_to,
        return_path=args.return_path,
        message_id_domain=args.message_id_domain,
        extra_headers=parse_extra_headers("".join(args.header or [])),
        attachments=list(args.attachment or []),
    )
    smtp = SmtpSettings(
        host=args.host,
        port=args.port,
        username=args.username,
        password=args.password,
        security=args.security,
        timeout=args.timeout,
        local_hostname=args.local_hostname,
    )
    return mail, smtp


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI: ``python3 spoofmail.py [--dry-run] ...``."""
    parser = argparse.ArgumentParser(
        prog="spoofmail",
        description="Отправка письма с подменой отправителя (From / Sender / Reply-To).",
    )
    parser.add_argument("--from-address", required=True, help="Адрес в заголовке From")
    parser.add_argument("--from-display", default="", help="Display name в From")
    parser.add_argument("--to", required=True, help="Получатель(и), через запятую")
    parser.add_argument("--cc", default="", help="Cc, через запятую")
    parser.add_argument("--sender", default="", help="Заголовок Sender")
    parser.add_argument("--reply-to", default="", help="Заголовок Reply-To")
    parser.add_argument("--return-path", default="", help="Envelope MAIL FROM")
    parser.add_argument("--subject", default="EmailTester: spoofed message")
    parser.add_argument("--body", default="(no body)")
    parser.add_argument("--html", action="store_true", help="Тело письма как text/html")
    parser.add_argument("--header", action="append", default=[], help="Доп. заголовок, можно несколько")
    parser.add_argument("--attachment", action="append", default=[],
                        help="Путь к вложению; можно несколько --attachment")
    parser.add_argument("--message-id-domain", default="", help="Домен в Message-ID")

    parser.add_argument("--host", default="localhost", help="SMTP-хост")
    parser.add_argument("--port", type=int, default=1025, help="SMTP-порт")
    parser.add_argument("--username", default="", help="Логин (пусто = без AUTH)")
    parser.add_argument("--password", default="", help="Пароль")
    parser.add_argument("--security", default="none", choices=SmtpSettings.SECURITY_OPTIONS)
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument("--local-hostname", default="", help="HELO/EHLO-имя")

    parser.add_argument("--dry-run", action="store_true", help="Только собрать письмо и показать его")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("config.json"))
    parser.add_argument("--save-config", action="store_true", help="Записать параметры в --config")

    args = parser.parse_args(argv)

    try:
        mail, smtp = build_from_cli(args)
    except MailError as exc:
        print(f"ошибка: {exc}")
        return 2

    if args.save_config:
        merged = config_from_parts(
            {"host": smtp.host, "port": smtp.port, "username": smtp.username,
             "password": smtp.password, "security": smtp.security,
             "timeout": smtp.timeout, "local_hostname": smtp.local_hostname},
            {**asdict(mail),
             "extra_headers": format_extra_headers(mail.extra_headers),
             "attachments": format_paths(mail.attachments)},
        )
        save_config(args.config, merged)

    try:
        result = send_message(mail, smtp, dry_run=args.dry_run)
    except MailError as exc:
        print(f"ошибка: {exc}")
        return 2

    if result.ok:
        state = "DRY-RUN OK" if args.dry_run else "OK"
    else:
        state = "FAIL"
    print(f"[{state}] envelope MAIL FROM: <{result.envelope_from}>")
    print(f"[{state}] envelope RCPT TO:   {', '.join(result.envelope_to) or '(нет)'}")
    print(f"[{state}] Message-ID:         {result.message_id}")
    print(f"[{state}] вложения:           {', '.join(result.attachments) or '(нет)'}")
    if result.transcript:
        print(f"[{state}] диалог с сервером:")
        for line in result.transcript:
            print(f"[{state}]   {line}")
    if result.error:
        print(f"[{state}] ошибка:             {result.error}")
    if result.raw:
        print("--- письмо (то, что уйдёт по проводу) ---")
        print(result.raw.rstrip())
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
