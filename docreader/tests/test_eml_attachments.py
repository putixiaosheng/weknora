import base64
import importlib
import sys
from email import policy
from email.message import EmailMessage
from pathlib import Path
from types import ModuleType
from unittest.mock import patch
import struct
import zlib

import pytest


def eml_parser():
    # This parser does not need the package's optional Office and OCR engines.
    package = ModuleType("docreader.parser")
    package.__path__ = [str(Path(__file__).resolve().parents[1] / "parser")]
    with patch.dict(sys.modules, {"docreader.parser": package}):
        return importlib.import_module("docreader.parser.eml_parser").EMLParser()


def png(red):
    def chunk(kind, data):
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack("!2I5B", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes([0, red, 0, 0])))
        + chunk(b"IEND", b"")
    )


@pytest.mark.parametrize("wire_format", ["eml", "data", "bdat"])
def test_same_named_inline_images_and_attachments(wire_format):
    email = EmailMessage()
    email["From"] = "sender@example.test"
    email["Subject"] = "Attachment preview"
    email.set_content("Visible message body")
    images = [png(red) for red in (20, 70, 120, 170)]
    for i, image in enumerate(images):
        email.add_attachment(
            image, maintype="image", subtype="png", filename="AttachedImage",
            disposition="inline", cid=f"<image-{i}>",
        )

    other = [
        ("%PDF-1.7".encode(), "pdf", "报告.pdf"),
        (b"docx test bytes", "vnd.openxmlformats-officedocument.wordprocessingml.document", "report.docx"),
        (b"private attachment contents", "octet-stream", "unknown.bin"),
        (b"", "octet-stream", "empty.bin"),
    ]
    for payload, subtype, name in other:
        email.add_attachment(payload, maintype="application", subtype=subtype, filename=name)
    email.add_attachment(b"corrupt me", maintype="application", subtype="octet-stream", filename="broken.bin")
    original = email.as_bytes(policy=policy.SMTP).replace(base64.b64encode(b"corrupt me"), b"%%%")
    envelope = b"MAIL FROM:<sender@example.test>\r\nRCPT TO:<recipient@example.test>\r\n"
    if wire_format == "data":
        original = envelope + b"DATA\r\n" + original + b".\r\n"
    elif wire_format == "bdat":
        a, b = original[:100], original[100:]
        original = envelope + b"BDAT %d\r\n" % len(a) + a + b"BDAT %d LAST\r\n" % len(b) + b

    result = eml_parser().parse_into_text(original)
    assert "Visible message body" in result.content
    assert len({file.part_id for file in result.files}) == 9
    for i in (3, 1, 4, 2):
        file = result.files[i - 1]
        assert file.data == images[i - 1]
        assert file.filename == "AttachedImage"
        assert file.inline and file.mime_type == "image/png"
        assert f"[AttachedImage（{i}）](eml-file://{file.part_id})" in result.content
    for file, (payload, mime, name) in zip(result.files[4:8], other):
        assert (file.data, file.mime_type, file.filename, file.inline) == (payload, "application/" + mime, name, False)
    assert "private attachment contents" not in result.content
    assert "broken.bin（文件内容不可用）" in result.content
    assert result.files[-1].data is None
    assert f"eml-file://{result.files[-1].part_id}" not in result.content


def test_attached_message_body_is_not_used_as_outer_body():
    outer = EmailMessage()
    outer["From"] = "sender@example.test"
    outer["Subject"] = "Outer"
    nested = EmailMessage()
    nested.set_content("Inner message content")
    outer.add_attachment(nested, filename="forwarded.eml")
    result = eml_parser().parse_into_text(outer.as_bytes(policy=policy.SMTP))
    assert "Inner message content" not in result.content
    assert b"Inner message content" in result.files[0].data


def test_related_plain_text_resource_does_not_replace_html_root():
    root = EmailMessage()
    root.set_content("<p>Mailbox body</p>", subtype="html")
    root["Content-ID"] = "<html-root>"
    resource = EmailMessage()
    resource.set_content("private inline text")
    resource["Content-ID"] = "<text-resource>"
    mail = EmailMessage()
    mail["From"] = "sender@example.test"
    mail["Subject"] = "Related document"
    mail.make_related()
    mail.set_param("start", "<html-root>")
    mail.attach(resource)
    mail.attach(root)

    result = eml_parser().parse_into_text(mail.as_bytes(policy=policy.SMTP))
    assert "Mailbox body" in result.content
    assert "private inline text" not in result.content
    assert len(result.files) == 1
    assert result.files[0].data.strip() == b"private inline text"
