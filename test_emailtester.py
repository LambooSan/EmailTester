"""Тесты EmailTester: сборка письма, envelope, конфиг, CLI и Flask-эндпоинты.

Запуск:  ``./.venv/bin/python -m unittest discover -v``
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

import app as app_module
import fake_smtp
import spoofmail
from spoofmail import (
    MailError,
    SmtpSettings,
    SpoofedMail,
    build_message,
    guess_mime_type,
    load_config,
    mail_from_dict,
    parse_extra_headers,
    parse_paths,
    save_config,
    send_message,
    smtp_from_dict,
)


def sample_mail(**overrides) -> SpoofedMail:
    data = {
        "from_display": "IT Support",
        "from_address": "support@corp.example.com",
        "to": "victim@example.com",
        "subject": "Password reset",
        "body": "Click the link.",
    }
    data.update(overrides)
    return SpoofedMail(**data)


class BuildMessageTests(unittest.TestCase):
    def test_basic_headers_present(self):
        message, raw, recipients = build_message(sample_mail())
        self.assertEqual(message["From"], "IT Support <support@corp.example.com>")
        self.assertEqual(message["To"], "victim@example.com")
        self.assertEqual(recipients, ["victim@example.com"])
        self.assertIn("Subject: Password reset", raw)
        self.assertIn("Click the link.", raw)

    def test_empty_optional_headers_omitted(self):
        _message, raw, _recipients = build_message(sample_mail())
        self.assertNotIn("Sender:", raw)
        self.assertNotIn("Reply-To:", raw)
        self.assertNotIn("Cc:", raw)

    def test_optional_headers_appear_when_filled(self):
        _message, raw, _recipients = build_message(
            sample_mail(
                sender_address="relay@corp.example.com",
                reply_to="ops@corp.example.com",
                cc="a@b.co",
            )
        )
        self.assertIn("Sender: relay@corp.example.com", raw)
        self.assertIn("Reply-To: ops@corp.example.com", raw)
        self.assertIn("Cc: a@b.co", raw)

    def test_non_ascii_display_name_encoded(self):
        message, _raw, _recipients = build_message(sample_mail(from_display="Босс", from_address="a@b.co"))
        self.assertIn("a@b.co", message["From"])
        self.assertIn("Босс", message["From"])  # policy.SMTP кодирует в RFC 2047

    def test_header_injection_neutralised(self):
        _message, raw, recipients = build_message(sample_mail(subject="Hi\nBcc: evil@example.com"))
        self.assertNotIn("\nBcc: evil@example.com", raw)
        self.assertEqual(recipients, ["victim@example.com"])

    def test_message_id_domain_follows_from(self):
        message, _raw, _recipients = build_message(sample_mail())
        self.assertTrue(str(message["Message-ID"]).endswith("@corp.example.com>"))

    def test_message_id_domain_override(self):
        message, _raw, _recipients = build_message(sample_mail(message_id_domain="spoofed.test"))
        self.assertTrue(str(message["Message-ID"]).endswith("@spoofed.test>"))

    def test_html_body(self):
        message, raw, _recipients = build_message(sample_mail(body="<b>hi</b>", html=True))
        self.assertEqual(message.get_content_subtype(), "html")
        self.assertIn("text/html", raw)

    def test_extra_headers(self):
        message, raw, _recipients = build_message(sample_mail(extra_headers={"X-Priority": "1"}))
        self.assertEqual(message["X-Priority"], "1")
        self.assertIn("X-Priority: 1", raw)

    def test_cc_goes_to_envelope_and_header(self):
        message, _raw, recipients = build_message(sample_mail(to="a@b.co", cc="c@d.co, e@f.co"))
        self.assertEqual(recipients, ["a@b.co", "c@d.co", "e@f.co"])
        self.assertEqual(message["Cc"], "c@d.co, e@f.co")

    def test_extra_headers_overriding_form_headers_do_not_crash(self):
        """Регрессия: ``extra_headers`` с именем Form-заголовка ронял сборку.

        ``EmailMessage`` держит не больше одного экземпляра From/To/Subject/Cc/…
        и на ``message[name] = value`` для уже существующего заголовка бросает
        ValueError — раньше это был трейсбек вместо письма или ошибки ввода.
        """
        message, raw, _recipients = build_message(
            sample_mail(
                cc="cc@corp.example.com",
                sender_address="sender@corp.example.com",
                reply_to="ops@corp.example.com",
                extra_headers={
                    "From": "hacker@evil.test",
                    "Subject": "Overridden",
                    "Cc": "cc2@corp.example.com",
                    "Sender": "sender2@corp.example.com",
                    "Reply-To": "ops2@corp.example.com",
                },
            )
        )
        self.assertEqual(message["From"], "hacker@evil.test")
        self.assertEqual(message["Subject"], "Overridden")
        self.assertEqual(message["Cc"], "cc2@corp.example.com")
        # Каждый заголовок встречается ровно один раз — дублей в raw нет.
        for name in ("From", "To", "Subject", "Cc", "Sender", "Reply-To"):
            lines = [line for line in raw.splitlines() if line.startswith(name + ":")]
            self.assertEqual(len(lines), 1, f"{name} продублирован: {lines}")

    def test_extra_headers_add_absent_singleton_without_crash(self):
        """Заголовка ещё нет в письме — он добавляется, а не падает с KeyError."""
        message, raw, _recipients = build_message(
            sample_mail(extra_headers={"Bcc": "hidden@corp.example.com", "Keywords": "urgent"})
        )
        self.assertEqual(message["Bcc"], "hidden@corp.example.com")
        self.assertEqual(message["Keywords"], "urgent")
        self.assertIn("Bcc: hidden@corp.example.com", raw)


class AttachmentBuildTests(unittest.TestCase):
    """Сборка письма с вложением и без — до отправки, на уровне MIME."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.files = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _file(self, name: str, payload: bytes = b"data") -> Path:
        path = self.files / name
        path.write_bytes(payload)
        return path

    def test_without_attachments_is_single_part(self):
        message, raw, _recipients = build_message(sample_mail())
        self.assertEqual(message.get_content_type(), "text/plain")
        self.assertNotIn("multipart/", raw)
        self.assertEqual(len(list(message.walk())), 1)  # только тело, без частей

    def test_with_attachment_becomes_multipart_mixed(self):
        attachment = self._file("doc.txt", b"hello")
        message, raw, _recipients = build_message(sample_mail(attachments=[str(attachment)]))
        self.assertEqual(message.get_content_type(), "multipart/mixed")
        self.assertIn("Content-Disposition: attachment", raw)
        self.assertIn("base64", raw)
        # Тело отделено от вложения: у части-вложения есть disposition.
        dispositions = [part.get_content_disposition() for part in message.walk()]
        self.assertIn("attachment", dispositions)
        self.assertIn(None, dispositions)

    def test_attachment_filename_non_ascii_roundtrips(self):
        attachment = self._file("отчёт.pdf", b"%PDF-1.4")
        message, _raw, _recipients = build_message(sample_mail(attachments=[str(attachment)]))
        parts = [p for p in message.walk() if p.get_filename()]
        self.assertEqual(parts[0].get_filename(), "отчёт.pdf")

    def test_mime_type_from_extension(self):
        self.assertEqual(guess_mime_type(Path("a.png")), ("image", "png"))
        self.assertEqual(guess_mime_type(Path("a.pdf")), ("application", "pdf"))
        self.assertEqual(guess_mime_type(Path("a.txt")), ("text", "plain"))

    def test_unknown_extension_falls_back_to_octet_stream(self):
        self.assertEqual(guess_mime_type(Path("archive.weirdext")), ("application", "octet-stream"))
        self.assertEqual(guess_mime_type(Path("noext")), ("application", "octet-stream"))

    def test_missing_attachment_file_raises(self):
        mail = sample_mail(attachments=[str(self.files / "nope.txt")])
        with self.assertRaises(MailError) as ctx:
            build_message(mail)
        self.assertIn("не найден", str(ctx.exception))

    def test_directory_as_attachment_raises(self):
        with self.assertRaises(MailError):
            build_message(sample_mail(attachments=[str(self.files)]))

    def test_empty_strings_ignored(self):
        attachment = self._file("ok.txt")
        mail = sample_mail(attachments=["", "   ", str(attachment), ""])
        self.assertTrue(mail.has_attachments)
        self.assertEqual([p.name for p in mail.attachment_paths()], ["ok.txt"])

    def test_has_attachments_flag(self):
        self.assertFalse(sample_mail().has_attachments)
        self.assertTrue(sample_mail(attachments=[str(self._file("x.txt"))]).has_attachments)

    def test_result_reports_attachment_names(self):
        attachment = self._file("report.csv", b"a,b\n")
        result = send_message(sample_mail(attachments=[str(attachment)]), SmtpSettings(), dry_run=True)
        self.assertTrue(result.ok)
        self.assertEqual(result.attachments, ["report.csv"])

    def test_dry_run_with_attachment_touches_no_network(self):
        result = send_message(
            sample_mail(attachments=[str(self._file("z.bin", b"\x00"))]),
            SmtpSettings(host="127.0.0.1", port=1),  # порт почти наверняка закрыт
            dry_run=True,
        )
        self.assertTrue(result.ok)


class ValidationTests(unittest.TestCase):
    def test_missing_from(self):
        with self.assertRaises(MailError):
            build_message(sample_mail(from_address=""))

    def test_bad_from(self):
        with self.assertRaises(MailError):
            build_message(sample_mail(from_address="no-at-sign"))

    def test_no_recipients(self):
        with self.assertRaises(MailError):
            build_message(sample_mail(to=""))

    def test_bad_recipient(self):
        with self.assertRaises(MailError):
            build_message(sample_mail(to="victim"))

    def test_bad_reply_to(self):
        with self.assertRaises(MailError):
            build_message(sample_mail(reply_to="no-at"))

    def test_unknown_security(self):
        with self.assertRaises(MailError):
            SmtpSettings(security="tls-maybe")


class EnvelopeTests(unittest.TestCase):
    def test_return_path_explicit_wins(self):
        self.assertEqual(sample_mail(return_path="bounce@other.test").effective_return_path(),
                         "bounce@other.test")

    def test_return_path_defaults_to_from_address(self):
        self.assertEqual(sample_mail(from_address="ceo@corp.example.com").effective_return_path(),
                         "ceo@corp.example.com")

    def test_return_path_header_mirrors_envelope(self):
        result = send_message(sample_mail(return_path="bounce@other.test"), SmtpSettings(), dry_run=True)
        self.assertEqual(result.headers["Return-Path"], "<bounce@other.test>")
        self.assertEqual(result.envelope_from, "bounce@other.test")


class DryRunTests(unittest.TestCase):
    def test_dry_run_does_not_touch_network(self):
        result = send_message(sample_mail(), SmtpSettings(host="127.0.0.1", port=1), dry_run=True)
        self.assertTrue(result.ok)
        self.assertTrue(result.dry_run)
        self.assertIn("dry-run", result.server_response)

    def test_dry_run_result_is_loggable(self):
        result = send_message(sample_mail(), SmtpSettings(), dry_run=True)
        entry = result.as_log_entry()
        self.assertTrue(entry["ok"])
        self.assertIn("From", entry["headers"])
        self.assertTrue(entry["raw"].startswith("From:"))

    def test_connection_refused_is_reported_not_raised(self):
        result = send_message(sample_mail(), SmtpSettings(host="127.0.0.1", port=1, timeout=2.0))
        self.assertFalse(result.ok)
        self.assertTrue(result.error)


class ConfigTests(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            save_config(path, {
                "smtp": {"host": "mail.test", "port": 587, "security": "starttls"},
                "mail": {"from_address": "a@b.co", "to": "c@d.co"},
            })
            loaded = load_config(path)
            self.assertEqual(loaded["smtp"]["host"], "mail.test")
            self.assertEqual(loaded["smtp"]["port"], 587)
            self.assertEqual(loaded["smtp"]["security"], "starttls")
            self.assertEqual(loaded["mail"]["from_address"], "a@b.co")
            # Значения по умолчанию подмешались, а не потерялись.
            self.assertEqual(loaded["mail"]["subject"], "EmailTester: spoofed message")

    def test_missing_file_gives_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_config(Path(tmp) / "nope.json")["smtp"]["host"], "localhost")

    def test_broken_file_gives_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(load_config(path)["smtp"]["host"], "localhost")

    def test_extra_headers_roundtrip(self):
        parsed = parse_extra_headers("X-Priority: 1\nX-Mailer: EmailTester\n")
        self.assertEqual(parsed, {"X-Priority": "1", "X-Mailer": "EmailTester"})
        self.assertIn("X-Priority: 1", spoofmail.format_extra_headers(parsed))

    def test_parse_extra_headers_skips_garbage(self):
        self.assertEqual(parse_extra_headers("no-colon-here\n\nA: 1 "), {"A": "1"})

    def test_smtp_from_dict_casts_and_drops_unknown(self):
        smtp = smtp_from_dict({"host": "h", "port": "2525", "timeout": "3.5", "bogus": 1})
        self.assertEqual(smtp.port, 2525)
        self.assertEqual(smtp.timeout, 3.5)
        self.assertFalse(hasattr(smtp, "bogus"))

    def test_smtp_from_dict_bad_port_falls_back(self):
        self.assertEqual(smtp_from_dict({"port": "abc"}).port, SmtpSettings.port)

    def test_mail_from_dict_html_is_bool(self):
        self.assertTrue(mail_from_dict({"from_address": "a@b.co", "to": "c@d.co", "html": "on"}).html)

    def test_mail_from_dict_bad_extra_headers_dropped(self):
        mail = mail_from_dict({"from_address": "a@b.co", "to": "c@d.co", "extra_headers": "oops"})
        self.assertEqual(mail.extra_headers, {})

    def test_attachments_roundtrip_via_text(self):
        text = "/tmp/one.txt\n/tmp/отчёт.pdf"
        self.assertEqual(parse_paths(text), ["/tmp/one.txt", "/tmp/отчёт.pdf"])
        mail = mail_from_dict({"from_address": "a@b.co", "to": "c@d.co", "attachments": text})
        self.assertEqual(mail.attachments, ["/tmp/one.txt", "/tmp/отчёт.pdf"])
        self.assertEqual(spoofmail.format_paths(mail.attachments), text)

    def test_attachments_bad_type_dropped(self):
        self.assertEqual(mail_from_dict({"from_address": "a@b.co", "to": "c@d.co",
                                         "attachments": 42}).attachments, [])


class FakeSmtpEndToEndTests(unittest.TestCase):
    """Поднимает fake_smtp и гоняет через него реальную отправку."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.server = fake_smtp.ThreadingTCPServer(("127.0.0.1", 0), fake_smtp.SmtpHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        # Свой outbox и mailbox на каждый тест: иначе файлы одного теста видны другому.
        self.outbox = Path(self.tmp.name) / f"outbox-{self._testMethodName}"
        self.mailbox = Path(self.tmp.name) / f"mailbox-{self._testMethodName}"
        fake_smtp.SmtpHandler.outbox = self.outbox
        fake_smtp.SmtpHandler.mailbox = self.mailbox

    def delivered(self, address: str) -> list[Path]:
        """Письма, доставленные в «ящик» получателя."""
        box = self.mailbox / address
        return sorted(box.glob("*.eml")) if box.is_dir() else []

    def test_spoofed_mail_reaches_outbox(self):
        mail = sample_mail(
            from_display="CEO",
            from_address="ceo@corp.example.com",
            reply_to="attacker@evil.test",
            return_path="bounce@bounce.test",
        )
        result = send_message(mail, SmtpSettings(host="127.0.0.1", port=self.port, timeout=5.0))
        self.assertTrue(result.ok, msg=result.error)
        self.assertEqual(result.envelope_from, "bounce@bounce.test")

        files = sorted(self.outbox.glob("*.eml"))
        self.assertEqual(len(files), 1)
        content = files[0].read_text(encoding="utf-8")
        self.assertIn("From: CEO <ceo@corp.example.com>", content)
        self.assertIn("Reply-To: attacker@evil.test", content)
        # Заглушка записала envelope-адреса в свои служебные заголовки.
        self.assertIn("X-Fake-SMTP-MAIL-FROM: bounce@bounce.test", content)
        self.assertIn("X-Fake-SMTP-RCPT-TO: victim@example.com", content)
        self.assertIn("Click the link.", content)

    def test_second_send_appends_to_outbox(self):
        smtp = SmtpSettings(host="127.0.0.1", port=self.port, timeout=5.0)
        self.assertTrue(send_message(sample_mail(to="x@y.co"), smtp).ok)
        self.assertTrue(send_message(sample_mail(to="z@w.co"), smtp).ok)
        self.assertGreaterEqual(len(list(self.outbox.glob("*.eml"))), 2)


def parse_delivered(path: Path):
    """Читает доставленный .eml обратно — так его увидит почтовый клиент."""
    from email import message_from_bytes, policy

    return message_from_bytes(path.read_bytes(), policy=policy.SMTP)


class DeliveryTests(unittest.TestCase):
    """Проверяет, что письмо с подставным From реально уходит и доходит.

    Отправляем в fake_smtp, затем читаем копию из «ящика» получателя и
    разбираем её тем же email-парсером, что и почтовый клиент. Проверяются оба
    варианта: без вложений (одиночное text/*) и с вложением (multipart/mixed).
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.server = fake_smtp.ThreadingTCPServer(("127.0.0.1", 0), fake_smtp.SmtpHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        self.root = Path(self.tmp.name) / self._testMethodName
        self.outbox = self.root / "outbox"
        self.mailbox = self.root / "mailbox"
        fake_smtp.SmtpHandler.outbox = self.outbox
        fake_smtp.SmtpHandler.mailbox = self.mailbox
        self.smtp = SmtpSettings(host="127.0.0.1", port=self.port, timeout=5.0)

    def delivered(self, address: str) -> list[Path]:
        box = self.mailbox / address
        return sorted(box.glob("*.eml")) if box.is_dir() else []

    def _attachment(self, name: str = "отчёт.txt", payload: bytes = b"invoice #4711\n") -> Path:
        root = self.root / "files"
        root.mkdir(parents=True, exist_ok=True)
        path = root / name
        path.write_bytes(payload)
        return path

    # --- вариант без вложений ------------------------------------------------

    def test_plain_mail_without_attachment_is_delivered(self):
        mail = sample_mail(
            from_display="CEO",
            from_address="ceo@corp.example.com",
            reply_to="attacker@evil.test",
            to="victim@example.com",
            body="Payment urgent, click the link.",
        )
        result = send_message(mail, self.smtp)
        self.assertTrue(result.ok, msg=result.error)
        self.assertEqual(result.attachments, [])

        boxes = self.delivered("victim@example.com")
        self.assertEqual(len(boxes), 1, "письмо не дошло до ящика получателя")

        message = parse_delivered(boxes[0])
        # Подставной From доехал нетронутым.
        self.assertEqual(message["From"], "CEO <ceo@corp.example.com>")
        self.assertEqual(message["Reply-To"], "attacker@evil.test")
        # Без вложений — одиночное письмо, не multipart.
        self.assertEqual(message.get_content_type(), "text/plain")
        self.assertIn("Payment urgent", message.get_body(preferencelist=("plain",)).get_content())
        # Envelope-адрес зафиксирован сервером.
        self.assertEqual(message["X-Fake-SMTP-MAIL-FROM"], "ceo@corp.example.com")

    def test_html_mail_without_attachment_is_delivered(self):
        mail = sample_mail(
            from_display="IT Support",
            from_address="support@corp.example.com",
            to="victim@example.com",
            body="<b>Reset your password</b>",
            html=True,
        )
        self.assertTrue(send_message(mail, self.smtp).ok)

        boxes = self.delivered("victim@example.com")
        self.assertEqual(len(boxes), 1)
        message = parse_delivered(boxes[0])
        self.assertEqual(message.get_content_type(), "text/html")
        self.assertIn("<b>Reset your password</b>",
                      message.get_body(preferencelist=("html",)).get_content())

    # --- вариант с вложением -------------------------------------------------

    def test_mail_with_attachment_is_delivered(self):
        mail = sample_mail(
            from_display="CEO",
            from_address="ceo@corp.example.com",
            to="victim@example.com",
            body="Смотрите вложение.",
            attachments=[str(self._attachment())],
        )
        result = send_message(mail, self.smtp)
        self.assertTrue(result.ok, msg=result.error)
        self.assertEqual(result.attachments, ["отчёт.txt"])

        boxes = self.delivered("victim@example.com")
        self.assertEqual(len(boxes), 1)
        message = parse_delivered(boxes[0])

        # С вложением — multipart/mixed, и подставной From по-прежнему цел.
        self.assertEqual(message.get_content_type(), "multipart/mixed")
        self.assertEqual(message["From"], "CEO <ceo@corp.example.com>")

        bodies = [
            part for part in message.walk()
            if part.get_content_type() == "text/plain"
            and part.get_content_disposition() != "attachment"
        ]
        self.assertEqual(len(bodies), 1)
        self.assertIn("Смотрите вложение.", bodies[0].get_content())

        parts = [p for p in message.walk() if p.get_filename()]
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].get_filename(), "отчёт.txt")
        self.assertEqual(parts[0].get_payload(decode=True), b"invoice #4711\n")

    def test_binary_attachment_survives_roundtrip(self):
        # Бинарные данные (магия PNG) не должны повреждаться base64-кодировкой.
        payload = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe"
        mail = sample_mail(
            from_address="ceo@corp.example.com",
            to="victim@example.com",
            attachments=[str(self._attachment("pic.png", payload))],
        )
        self.assertTrue(send_message(mail, self.smtp).ok)

        boxes = self.delivered("victim@example.com")
        self.assertEqual(len(boxes), 1)
        parts = [p for p in parse_delivered(boxes[0]).walk() if p.get_filename()]
        self.assertEqual(parts[0].get_content_type(), "image/png")
        self.assertEqual(parts[0].get_payload(decode=True), payload)

    def test_multiple_attachments_all_delivered(self):
        mail = sample_mail(
            from_address="ceo@corp.example.com",
            to="victim@example.com",
            attachments=[str(self._attachment("one.txt", b"first")),
                         str(self._attachment("two.bin", b"\x00\x01\x02"))],
        )
        self.assertTrue(send_message(mail, self.smtp).ok)

        boxes = self.delivered("victim@example.com")
        self.assertEqual(len(boxes), 1)
        parts = {p.get_filename(): p.get_payload(decode=True)
                 for p in parse_delivered(boxes[0]).walk() if p.get_filename()}
        self.assertEqual(parts, {"one.txt": b"first", "two.bin": b"\x00\x01\x02"})

    def test_attachment_to_cc_receives_copy(self):
        mail = sample_mail(
            from_address="ceo@corp.example.com",
            to="victim@example.com",
            cc="copy@example.com",
            attachments=[str(self._attachment())],
        )
        self.assertTrue(send_message(mail, self.smtp).ok)
        self.assertEqual(len(self.delivered("victim@example.com")), 1)
        self.assertEqual(len(self.delivered("copy@example.com")), 1)

    def test_auth_path_works_against_fake_smtp(self):
        # Заглушка объявляет AUTH в EHLO, поэтому login() должен пройти, а
        # envelope-адрес взяться из логина (серверы с проверкой MAIL FROM
        # против авторизации иначе откажут).
        result = send_message(
            sample_mail(),
            SmtpSettings(host="127.0.0.1", port=self.port, username="tester",
                         password="secret", timeout=5.0),
        )
        self.assertTrue(result.ok, msg=result.error)
        self.assertEqual(result.envelope_from, "support@corp.example.com")  # адрес из From
        files = sorted(self.outbox.glob("*.eml"))
        self.assertEqual(len(files), 1)
        # По проводу MAIL FROM ушёл из auth-логина.
        self.assertIn("X-Fake-SMTP-MAIL-FROM: tester", files[0].read_text(encoding="utf-8"))

    def test_server_response_is_captured(self):
        # smtplib в Python 3.12+ не оставляет ответ в client.reply — тула берёт
        # его из возвращаемых пар (code, message). Проверяем, что transcript
        # и server_response заполнены, а не пустые.
        result = send_message(
            sample_mail(), SmtpSettings(host="127.0.0.1", port=self.port, timeout=5.0)
        )
        self.assertTrue(result.ok, msg=result.error)
        self.assertTrue(result.server_response.strip())
        self.assertIn("250", result.server_response)
        self.assertGreaterEqual(len(result.transcript), 3)  # MAIL, RCPT, DATA
        self.assertTrue(all(line.startswith("250") for line in result.transcript))
        # Ответы должны быть читаемым текстом, а не bytes-repr вида b'Ok'.
        self.assertTrue(all("b'" not in line for line in result.transcript))


class FlaskApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._config = app_module.CONFIG_PATH
        self._log = app_module.LOG_PATH
        app_module.CONFIG_PATH = Path(self.tmp.name) / "config.json"
        app_module.LOG_PATH = Path(self.tmp.name) / "sent_log.json"
        self.client = app_module.app.test_client()

    def tearDown(self):
        app_module.CONFIG_PATH = self._config
        app_module.LOG_PATH = self._log
        self.tmp.cleanup()

    def test_index_renders_with_defaults(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("EmailTester", body)
        self.assertIn('id="from_address"', body)
        self.assertIn('id="log-body"', body)

    def test_preview_returns_raw(self):
        resp = self.client.post(
            "/api/preview",
            json={"mail": {"from_address": "a@b.co", "to": "c@d.co", "subject": "T"}},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertIn("From: a@b.co", data["raw"])

    def test_preview_error_is_400(self):
        resp = self.client.post("/api/preview", json={"mail": {"from_address": "", "to": ""}})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("error", resp.get_json())

    def test_send_dry_run_logs_entry(self):
        resp = self.client.post(
            "/api/send",
            json={
                "dry_run": True,
                "smtp": {"host": "127.0.0.1", "port": 1},
                "mail": {"from_address": "a@b.co", "to": "c@d.co"},
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["dry_run"])
        self.assertEqual(len(data["entries"]), 1)
        self.assertTrue(app_module.LOG_PATH.is_file())

    def test_config_save_persists_profile(self):
        resp = self.client.post(
            "/api/config",
            json={
                "smtp": {"host": "stored.test", "port": 2525, "security": "starttls"},
                "mail": {"from_address": "who@where.test", "to": "there@nowhere.test"},
            },
        )
        self.assertEqual(resp.status_code, 200)
        stored = json.loads(app_module.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(stored["smtp"]["host"], "stored.test")
        self.assertEqual(stored["mail"]["from_address"], "who@where.test")

    def test_index_reflects_saved_profile(self):
        self.client.post(
            "/api/config",
            json={"smtp": {"host": "again.test"}, "mail": {"from_address": "z@z.test", "to": "y@y.test"}},
        )
        body = self.client.get("/").get_data(as_text=True)
        self.assertIn("again.test", body)
        self.assertIn("z@z.test", body)

    def test_preview_reports_multipart_when_attachment_present(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "att.txt"
        path.write_bytes(b"payload")
        resp = self.client.post(
            "/api/preview",
            json={"mail": {"from_address": "a@b.co", "to": "c@d.co",
                           "attachments": str(path)}},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["content_type"], "multipart/mixed")
        self.assertEqual(data["attachments"], ["att.txt"])

    def test_preview_reports_plain_without_attachment(self):
        resp = self.client.post(
            "/api/preview",
            json={"mail": {"from_address": "a@b.co", "to": "c@d.co", "attachments": ""}},
        )
        data = resp.get_json()
        self.assertEqual(data["content_type"], "text/plain")
        self.assertEqual(data["attachments"], [])

    def test_missing_attachment_file_is_400(self):
        resp = self.client.post(
            "/api/preview",
            json={"mail": {"from_address": "a@b.co", "to": "c@d.co",
                           "attachments": "/definitely/not/here.txt"}},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("не найден", resp.get_json()["error"])

    def test_log_clear(self):
        self.client.post("/api/send", json={"dry_run": True, "mail": {"from_address": "a@b.co", "to": "c@d.co"}})
        self.assertEqual(len(self.client.get("/api/log").get_json()["entries"]), 1)
        self.assertEqual(self.client.post("/api/log/clear").get_json()["entries"], [])

    def test_password_masked_in_index(self):
        self.client.post(
            "/api/config",
            json={"smtp": {"host": "h", "password": "secret"}, "mail": {"from_address": "a@b.co", "to": "c@d.co"}},
        )
        body = self.client.get("/").get_data(as_text=True)
        self.assertNotIn("secret", body)
        self.assertIn("••••••••", body)

    def test_bad_security_in_form_is_400_not_500(self):
        """Регрессия: невалидный ``security`` из формы давал HTTP 500 с трейсбеком."""
        mail = {"from_address": "a@b.co", "to": "c@d.co"}
        for endpoint in ("/api/send", "/api/config"):
            resp = self.client.post(endpoint, json={"smtp": {"security": "weird"}, "mail": mail})
            self.assertEqual(resp.status_code, 400, msg=endpoint)
            self.assertIn("security", resp.get_json()["error"])

    def test_broken_security_in_config_does_not_break_index(self):
        """Регрессия: битый ``security`` в config.json ронял главную страницу."""
        app_module.CONFIG_PATH.write_text(
            json.dumps({"smtp": {"security": "weird", "host": "h"},
                        "mail": {"from_address": "z@z.test", "to": "y@y.test"}}),
            encoding="utf-8",
        )
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("z@z.test", resp.get_data(as_text=True))


class FakeSmtpBackendTests(unittest.TestCase):
    """``start_server`` — заглушка, поднятая из чужого процесса без своего main."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._outbox = fake_smtp.SmtpHandler.outbox
        self._mailbox = fake_smtp.SmtpHandler.mailbox

    def tearDown(self):
        fake_smtp.SmtpHandler.outbox = self._outbox
        fake_smtp.SmtpHandler.mailbox = self._mailbox
        self.tmp.cleanup()

    def test_start_server_does_not_block(self):
        """``start_server`` обязан вернуться сразу — иначе ``app.py`` встанет."""
        outbox, mailbox = self.root / "outbox", self.root / "mailbox"
        server, thread = fake_smtp.start_server(port=0, outbox=outbox, mailbox=mailbox)
        self.addCleanup(server.server_close)
        self.assertIsNotNone(thread, "ожидали поток с serve_forever")
        self.assertTrue(thread.daemon, "поток должен быть daemon, иначе Ctrl+C не сработает")
        self.assertTrue(thread.is_alive())
        self.assertGreater(server.server_address[1], 0, "порт 0 должен выдать свободный")

    def test_start_server_actually_serves(self):
        """Поднятая заглушка принимает письмо — то есть живая, не только поток."""
        outbox, mailbox = self.root / "outbox", self.root / "mailbox"
        server, _thread = fake_smtp.start_server(port=0, outbox=outbox, mailbox=mailbox)
        self.addCleanup(server.server_close)
        port = server.server_address[1]

        result = send_message(sample_mail(to="victim@example.com"),
                              SmtpSettings(host="127.0.0.1", port=port, timeout=5.0))
        self.assertTrue(result.ok, msg=result.error)
        self.assertEqual(len(list(mailbox.glob("victim@example.com/*.eml"))), 1)
        self.assertEqual(len(list(outbox.glob("*.eml"))), 1)

    def test_busy_port_raises_oserror(self):
        """Занятый порт — ``OSError``, чтобы вызывающий решил: падать или терпеть."""
        outbox, mailbox = self.root / "outbox", self.root / "mailbox"
        server, _thread = fake_smtp.start_server(port=0, outbox=outbox, mailbox=mailbox)
        self.addCleanup(server.server_close)
        with self.assertRaises(OSError):
            fake_smtp.start_server(port=server.server_address[1], outbox=outbox, mailbox=mailbox)

    def test_outbox_and_mailbox_default_to_project_dir(self):
        """Без аргументов пути берутся из каталога проекта, а не из cwd."""
        outbox, mailbox = self.root / "o", self.root / "m"
        server, _thread = fake_smtp.start_server(port=0, outbox=outbox, mailbox=mailbox)
        self.addCleanup(server.server_close)
        self.assertEqual(fake_smtp.SmtpHandler.outbox, outbox)
        self.assertEqual(fake_smtp.SmtpHandler.mailbox, mailbox)
        self.assertEqual(fake_smtp.BASE_DIR, Path(__file__).resolve().parent)


class SmtpStatusApiTests(unittest.TestCase):
    """``/api/smtp``: ленивый старт заглушки и сохранение заданного порта."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._config = app_module.CONFIG_PATH
        self._log = app_module.LOG_PATH
        self._backend = app_module._smtp_backend
        self._port = app_module._smtp_port
        app_module.CONFIG_PATH = Path(self.tmp.name) / "config.json"
        app_module.LOG_PATH = Path(self.tmp.name) / "sent_log.json"
        app_module._smtp_backend = None
        self.client = app_module.app.test_client()

    def tearDown(self):
        app_module._stop_smtp_backend()
        app_module._smtp_backend = self._backend
        app_module._smtp_port = self._port
        app_module.CONFIG_PATH = self._config
        app_module.LOG_PATH = self._log
        self.tmp.cleanup()

    def test_status_starts_backend_and_reports_its_port(self):
        """Ленивый старт: запрос поднимает заглушку и сообщает её порт."""
        data = self.client.get("/api/smtp").get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["started"])
        self.assertGreater(data["port"], 0)
        self.assertIn("outbox", data)
        self.assertIn("mailbox", data)

    def test_status_keeps_requested_port(self):
        """Регрессия: ``--smtp-port`` терялся, и эндпоинт лез на DEFAULT_PORT.

        Порт задают до первого запроса (в ``main``), поэтому проверяем именно
        связку «задали порт → спросили статус → получили тот же порт».
        """
        outbox = Path(self.tmp.name) / "o"
        mailbox = Path(self.tmp.name) / "m"
        server, _thread = fake_smtp.start_server(port=0, outbox=outbox, mailbox=mailbox)
        self.addCleanup(server.server_close)
        requested = server.server_address[1]
        app_module._smtp_port = requested
        app_module._smtp_backend = (server, requested)

        data = self.client.get("/api/smtp").get_json()
        self.assertEqual(data["port"], requested)
        self.assertNotEqual(data["port"], fake_smtp.DEFAULT_PORT,
                            "порт не должен схлопнуться в DEFAULT_PORT")
        self.assertTrue(data["ok"])

    def test_status_is_idempotent(self):
        """Повторный запрос не поднимает вторую заглушку на другом порту."""
        first = self.client.get("/api/smtp").get_json()
        second = self.client.get("/api/smtp").get_json()
        self.assertEqual(first["port"], second["port"])
        self.assertTrue(second["ok"])

    def test_occupied_port_reports_not_running(self):
        """Порт занят чужим сервером — не ошибка, а ``ok: false``."""
        outbox, mailbox = Path(self.tmp.name) / "o", Path(self.tmp.name) / "m"
        server, _thread = fake_smtp.start_server(port=0, outbox=outbox, mailbox=mailbox)
        self.addCleanup(server.server_close)
        app_module._smtp_port = server.server_address[1]

        data = self.client.get("/api/smtp").get_json()
        self.assertFalse(data["ok"])
        self.assertFalse(data["started"])
        self.assertEqual(data["port"], server.server_address[1])

    def test_index_contains_smtp_state_placeholder(self):
        """В шаблоне есть место под индикатор — иначе JS упадёт на null."""
        body = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="smtp-state"', body)


class CliTests(unittest.TestCase):
    def test_dry_run_exit_code_zero(self):
        code = spoofmail.main([
            "--from-address", "ceo@corp.example.com",
            "--from-display", "CEO",
            "--to", "victim@example.com",
            "--body", "urgent",
            "--dry-run",
        ])
        self.assertEqual(code, 0)

    def test_bad_input_exit_code_two(self):
        code = spoofmail.main(["--from-address", "no-at-sign", "--to", "victim@example.com", "--dry-run"])
        self.assertEqual(code, 2)

    def test_header_option_accepted(self):
        code = spoofmail.main([
            "--from-address", "a@b.co", "--to", "c@d.co",
            "--header", "X-Priority: 1", "--dry-run",
        ])
        self.assertEqual(code, 0)

    def test_save_config_writes_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            code = spoofmail.main([
                "--from-address", "a@b.co", "--to", "c@d.co",
                "--host", "cli.test", "--port", "2525",
                "--dry-run", "--config", str(path), "--save-config",
            ])
            self.assertEqual(code, 0)
            stored = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(stored["smtp"]["host"], "cli.test")
            self.assertEqual(stored["smtp"]["port"], 2525)


if __name__ == "__main__":
    unittest.main()
