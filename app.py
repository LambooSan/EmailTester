"""Веб-интерфейс EmailTester: форма подмены отправителя + журнал отправок.

Запуск:  ``./.venv/bin/python app.py [--port 8765] [--no-browser]``
UI открывается в браузере на ``http://127.0.0.1:<port>`` — работает на macOS без
системных зависимостей (в отличие от tkinter, которому нужны libtk/libtcl).

Состояние живёт в ``config.json`` рядом с файлом, журнал отправок — в
``sent_log.json`` (последние N записей). Оба читаются на старте, так что профиль
и история переживают перезапуск тула.
"""

from __future__ import annotations

import argparse
import json
import threading
import webbrowser
from dataclasses import asdict
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request

import fake_smtp
import spoofmail
from spoofmail import (
    MailError,
    SendResult,
    SmtpSettings,
    SpoofedMail,
    build_message,
    config_from_parts,
    format_extra_headers,
    format_paths,
    load_config,
    mail_from_dict,
    parse_extra_headers,
    parse_paths,
    save_config,
    send_message,
    smtp_from_dict,
)

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "sent_log.json"
MAX_LOG_ENTRIES = 50

app = Flask(__name__)

#: Журнал и config.json читаются и пишутся из HTTP-потока — держим один замок.
_lock = threading.Lock()

#: Состояние локальной SMTP-заглушки, поднятой вместе с тулом: ``(сервер, порт)``
#: либо ``None``, если заглушка не поднималась или порт был занят.
_smtp_backend: tuple[fake_smtp.ThreadingTCPServer, int] | None = None

#: Порт, который просили для заглушки (``--smtp-port``). Живёт отдельно от
#: ``_smtp_backend``: если порт занят чужим сервером, backend пуст, но порт
#: знать надо — иначе /api/smtp лез бы на ``DEFAULT_PORT`` и поднимал дубль.
_smtp_port: int = fake_smtp.DEFAULT_PORT


def smtp_backend() -> tuple[fake_smtp.ThreadingTCPServer, int] | None:
    """Копия состояния заглушки — читается из HTTP-потока."""
    return _smtp_backend


def _start_smtp_backend(port: int) -> bool:
    """Поднимает ``fake_smtp`` рядом с UI; ``True`` — если слушает наш сервер.

    Порт может быть занят отдельным ``fake_smtp.py``: это не ошибка, а рабочая
    ситуация (заглушка уже есть — просто не наша). Тогда возвращаем ``False`` и
    оставляем ``_smtp_backend`` пустым, чтобы UI не показывал «наш» порт.
    """
    global _smtp_backend, _smtp_port
    _smtp_port = port
    try:
        server, _thread = fake_smtp.start_server(port=port)
    except OSError as exc:
        print(f"fake-smtp: порт {port} занят ({exc}) — использую внешний сервер")
        return False
    _smtp_backend = (server, port)
    return True


def _stop_smtp_backend() -> None:
    """Гасит заглушку при выходе — иначе её поток переживёт ``app.run``."""
    global _smtp_backend
    if _smtp_backend:
        server, _port = _smtp_backend
        server.shutdown()
        server.server_close()
        _smtp_backend = None


def _log_entries() -> list[dict[str, Any]]:
    """Читает журнал отправок; битый файл не роняет приложение."""
    if not LOG_PATH.is_file():
        return []
    try:
        data = json.loads(LOG_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    if isinstance(data, list):
        return [entry for entry in data if isinstance(entry, dict)]
    return []


def _append_log(entry: dict[str, Any]) -> None:
    """Дописывает запись в журнал, обрезая его до ``MAX_LOG_ENTRIES``."""
    entries = _log_entries()
    entries.insert(0, entry)
    del entries[MAX_LOG_ENTRIES:]
    LOG_PATH.write_text(json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _clear_log() -> None:
    LOG_PATH.write_text("[]\n", encoding="utf-8")


def _read_smtp(form: dict[str, Any]) -> SmtpSettings:
    """Собирает SmtpSettings из полей формы, сохраняя пароль, если поле пустое.

    Пустое поле пароля значит «не менять»: иначе пароль стирался бы при правке
    любого соседнего поля.
    """
    data = {
        "host": str(form.get("host", "")).strip() or "localhost",
        "port": form.get("port", 25),
        "username": str(form.get("username", "")).strip(),
        "security": str(form.get("security", "none")).strip() or "none",
        "timeout": form.get("timeout", 20.0),
        "local_hostname": str(form.get("local_hostname", "")).strip(),
    }
    password = str(form.get("password", "") or "")
    if password and password != "•" * 8:
        data["password"] = password
    else:
        data["password"] = str(load_config(CONFIG_PATH).get("smtp", {}).get("password", ""))
    return smtp_from_dict(data)


def _read_mail(form: dict[str, Any]) -> SpoofedMail:
    """Собирает SpoofedMail из полей формы."""
    return SpoofedMail(
        from_display=str(form.get("from_display", "") or ""),
        from_address=str(form.get("from_address", "") or "").strip(),
        sender_address=str(form.get("sender_address", "") or "").strip(),
        to=str(form.get("to", "") or "").strip(),
        cc=str(form.get("cc", "") or "").strip(),
        subject=str(form.get("subject", "") or ""),
        body=str(form.get("body", "") or ""),
        html=bool(form.get("html")),
        reply_to=str(form.get("reply_to", "") or "").strip(),
        return_path=str(form.get("return_path", "") or "").strip(),
        message_id_domain=str(form.get("message_id_domain", "") or "").strip(),
        extra_headers=parse_extra_headers(str(form.get("extra_headers", "") or "")),
        attachments=parse_paths(str(form.get("attachments", "") or "")),
    )


def _mail_payload(mail: SpoofedMail) -> dict[str, Any]:
    """Письмо для формы: списки превращаются в текст полей."""
    data = asdict(mail)
    data["extra_headers"] = format_extra_headers(mail.extra_headers)
    data["attachments"] = format_paths(mail.attachments)
    return data


def _smtp_form_fields(smtp: SmtpSettings) -> dict[str, Any]:
    """SMTP-поля без пароля — для записи в config.json."""
    data = asdict(smtp)
    data.pop("password", None)
    return data


def _persist(smtp: SmtpSettings, mail: SpoofedMail) -> None:
    """Пишет текущие поля формы в config.json как рабочий профиль."""
    save_config(
        CONFIG_PATH,
        config_from_parts(
            {"password": smtp.password, **_smtp_form_fields(smtp)},
            {**asdict(mail),
             "extra_headers": format_extra_headers(mail.extra_headers),
             "attachments": format_paths(mail.attachments)},
        ),
    )


@app.get("/")
def index() -> str:
    """Главная страница: форма, заполненная текущим профилем.

    Профиль из config.json может быть записан вручную или предыдущей версией
    тула, поэтому ``security``/прочие поля проверяются на пригодность: битое
    значение не должно превращать всю страницу в HTTP 500 — достаточно отката
    к значениям по умолчанию.
    """
    config = load_config(CONFIG_PATH)
    try:
        smtp = smtp_from_dict(config["smtp"])
    except MailError:
        smtp = smtp_from_dict({})
    return render_template(
        "index.html",
        smtp=smtp.redacted(),
        mail=_mail_payload(mail_from_dict(config["mail"])),
        entries=_log_entries(),
        security_options=SmtpSettings.SECURITY_OPTIONS,
        spoofable_headers=spoofmail.SPOOFABLE_HEADERS,
    )


@app.get("/api/smtp")
def api_smtp_status():
    """Состояние локальной SMTP-заглушки; при отсутствии — поднимает её.

    Ленивый старт осознанный: UI обращается сюда при загрузке страницы, поэтому
    заглушка появляется сама, без второго терминала. Порт берём тот, который
    задали при запуске (``_smtp_port``), а не ``DEFAULT_PORT``: иначе ``--smtp-port``
    терялся бы уже на первом же запросе из браузера.

    Если порт занят внешним ``fake_smtp.py``, отдаём ``ok: false`` — отправлять
    всё равно будет куда надо, просто гасить при выходе не будем.
    """
    backend = smtp_backend()
    port = _smtp_port
    started = backend is not None or _start_smtp_backend(port)
    return jsonify({
        "ok": smtp_backend() is not None,
        "started": started,
        "port": port,
        "host": "127.0.0.1",
        "outbox": str(fake_smtp.BASE_DIR / "outbox"),
        "mailbox": str(fake_smtp.BASE_DIR / "mailbox"),
    })


@app.post("/api/send")
def api_send():
    """Собирает и отправляет письмо; возвращает результат и обновлённый журнал."""
    payload = request.get_json(silent=True) or {}
    try:
        smtp = _read_smtp(payload.get("smtp") or {})
    except MailError as exc:
        # Невалидный ``security`` в форме — ошибка ввода (400), а не падение сервера.
        return jsonify({"ok": False, "error": str(exc)}), 400
    mail = _read_mail(payload.get("mail") or {})
    dry_run = bool(payload.get("dry_run"))

    try:
        result: SendResult = send_message(mail, smtp, dry_run=dry_run)
    except MailError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    with _lock:
        _append_log(result.as_log_entry())
        # Реальная отправка считается рабочим профилем: следующие письма
        # стартуют с этих же параметров. Dry-run профиль не перетирает.
        if not dry_run:
            _persist(smtp, mail)

    return jsonify(
        {
            "ok": result.ok,
            "dry_run": result.dry_run,
            "error": result.error,
            "envelope_from": result.envelope_from,
            "envelope_to": result.envelope_to,
            "message_id": result.message_id,
            "server_response": result.server_response,
            "transcript": result.transcript,
            "attachments": result.attachments,
            "headers": result.headers,
            "raw": result.raw,
            "sent_at": result.sent_at,
            "entries": _log_entries(),
        }
    )


@app.post("/api/preview")
def api_preview():
    """Собирает письмо без отправки и отдаёт envelope, content-type и raw-вид."""
    payload = request.get_json(silent=True) or {}
    mail = _read_mail(payload.get("mail") or {})
    try:
        message, raw, recipients = build_message(mail)
    except MailError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify(
        {
            "ok": True,
            "envelope_from": mail.effective_return_path(),
            "envelope_to": recipients,
            "content_type": message.get_content_type(),
            "attachments": [path.name for path in mail.attachment_paths()],
            "raw": raw,
        }
    )


@app.get("/api/log")
def api_log():
    """Журнал отправок."""
    return jsonify({"entries": _log_entries()})


@app.post("/api/log/clear")
def api_log_clear():
    """Очищает журнал отправок."""
    with _lock:
        _clear_log()
    return jsonify({"ok": True, "entries": []})


@app.post("/api/config")
def api_config_save():
    """Сохраняет поля формы как профиль, не отправляя письмо."""
    payload = request.get_json(silent=True) or {}
    try:
        smtp = _read_smtp(payload.get("smtp") or {})
    except MailError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    mail = _read_mail(payload.get("mail") or {})
    with _lock:
        _persist(smtp, mail)
    return jsonify({"ok": True})


def main(argv: list[str] | None = None) -> int:
    """Запускает сервер, локальный SMTP и (по умолчанию) открывает браузер."""
    parser = argparse.ArgumentParser(
        prog="emailtester",
        description="Локальная тула для тестирования подмены отправителя в email.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Адрес для привязки")
    parser.add_argument("--port", type=int, default=8765, help="Порт")
    parser.add_argument("--no-browser", action="store_true", help="Не открывать браузер")
    parser.add_argument("--debug", action="store_true", help="Flask debug-режим")
    parser.add_argument("--smtp-port", type=int, default=fake_smtp.DEFAULT_PORT,
                        help=f"Порт локальной SMTP-заглушки (по умолчанию {fake_smtp.DEFAULT_PORT})")
    parser.add_argument("--no-smtp", action="store_true",
                        help="Не поднимать SMTP-заглушку (для реального релея)")
    args = parser.parse_args(argv)

    smtp_note = ""
    if not args.no_smtp:
        # Поднимаем сразу, а не по первому запросу из браузера: отправка может
        # прийти до загрузки страницы (curl, smoke-проверка).
        if _start_smtp_backend(args.smtp_port):
            smtp_note = (
                f"  fake-smtp: smtp://127.0.0.1:{args.smtp_port}"
                f"  outbox={BASE_DIR / 'outbox'}"
            )
        else:
            smtp_note = f"  fake-smtp: порт {args.smtp_port} занят — использую внешний"

    url = f"http://{args.host}:{args.port}/"
    print(f"EmailTester: {url}  (Ctrl+C — выйти)")
    if smtp_note:
        print(smtp_note)
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        app.run(host=args.host, port=args.port, debug=args.debug, threaded=True)
    finally:
        # Гасим заглушку здесь же, иначе её поток переживёт ``app.run`` и Ctrl+C
        # в вызывающей оболочке не сработает.
        _stop_smtp_backend()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
