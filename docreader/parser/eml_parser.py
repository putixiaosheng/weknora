"""WeKnora EML parser v4 (Python standard library only).

Public integration point: EMLParser(BaseParser).parse_into_text(content: bytes) -> Document.
Supports regular RFC822/MIME mail and exported SMTP DATA / BDAT transcripts.
Attachments are listed in Markdown and returned separately for preview.
"""

import codecs
import re
from collections import Counter
from string import punctuation
from uuid import uuid4
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from html import unescape
from html.parser import HTMLParser
from typing import List, Optional, Tuple

from docreader.models.document import Document, DocumentFile
from docreader.parser.base_parser import BaseParser


# Defend against pathological input, without limiting ordinary emails.
MAX_SMTP_COMMANDS = 80
MAX_BDAT_CHUNKS = 1024
MAX_BDAT_BYTES = 256 * 1024 * 1024
MAX_BODY_CHARS = 2_000_000
MAX_WARNINGS = 20

_BDAT_COMMAND = re.compile(rb"BDAT\s+(\d+)(?:\s+(LAST))?\s*", re.I)
_SMTP_COMMAND = re.compile(rb"(?:MAIL\s+FROM:|RCPT\s+TO:|EHLO\b|HELO\b|RSET\b|NOOP\b)", re.I)
_DATA_END = re.compile(rb"(?m)^\.(?:\r?\n|\Z)")
_BASE64_LINE = re.compile(r"^[A-Za-z0-9+/]{70,}={0,2}$", re.M)
_QP_ESCAPES = re.compile(r"(?:=[0-9A-Fa-f]{2}){8,}")


@dataclass
class SMTPResult:
    content: bytes
    warnings: List[str]
    kind: str = "rfc822"


def _line_at(data: bytes, pos: int) -> Tuple[bytes, int]:
    """Read one protocol command line; return stripped contents and next offset."""
    end = data.find(b"\n", pos)
    if end < 0:
        return data[pos:].strip(), len(data)
    return data[pos:end].strip(), end + 1


def normalize_smtp(content: bytes) -> SMTPResult:
    """Unwrap SMTP DATA or one/multiple BDAT chunks when present.

    BDAT framing uses exact declared *byte* counts, not lines or character counts.
    Unknown or malformed SMTP prefixes are left intact and reported.
    """
    if not isinstance(content, bytes):
        raise TypeError("EML content must be bytes")
    raw = content[3:] if content.startswith(b"\xef\xbb\xbf") else content
    # SMTP exports sometimes contain blank lines before MAIL FROM.
    inspected = raw.lstrip(b"\r\n \t")
    first, _ = _line_at(inspected, 0)
    if not first.upper().startswith(b"MAIL FROM:"):
        return SMTPResult(raw, [])

    warnings = []
    pos = 0
    for _ in range(MAX_SMTP_COMMANDS):
        command, pos_next = _line_at(inspected, pos)
        if not command or len(command) > 4096:
            break
        pos = pos_next
        if command.upper() == b"DATA":
            data = inspected[pos:]
            match = _DATA_END.search(data)
            if match:
                data = data[:match.start()]
            else:
                warnings.append("SMTP DATA 没有找到独立的结束行 '.'；按剩余邮件内容尝试解析。")
            # SMTP transparency: leading '..' in the transmitted body means '.'.
            data = re.sub(rb"(?m)^\.\.", b".", data)
            return SMTPResult(data, warnings, "smtp-data")

        first_bdat = _BDAT_COMMAND.fullmatch(command)
        if first_bdat:
            chunks = []
            total_size = 0
            chunk_count = 0
            current = first_bdat
            while current is not None:
                size = int(current.group(1))
                chunk_count += 1
                if chunk_count > MAX_BDAT_CHUNKS or total_size + size > MAX_BDAT_BYTES:
                    warnings.append("SMTP BDAT 数据量或分块数超过安全限制，邮件可能不完整。")
                    break
                available = len(inspected) - pos
                if available < size:
                    chunks.append(inspected[pos:])
                    warnings.append(
                        "SMTP BDAT 声明 %d 字节，但仅剩 %d 字节；内容被截断。" % (size, available)
                    )
                    break
                chunks.append(inspected[pos:pos + size])
                total_size += size
                pos += size
                if current.group(2):
                    return SMTPResult(b"".join(chunks), warnings, "smtp-bdat")
                # A real BDAT transcript has the next command directly after
                # the preceding byte-counted data chunk. Tolerate a blank separator.
                if inspected[pos:pos + 2] == b"\r\n":
                    pos += 2
                elif inspected[pos:pos + 1] == b"\n":
                    pos += 1
                command, pos = _line_at(inspected, pos)
                current = _BDAT_COMMAND.fullmatch(command)
                if not current:
                    warnings.append("SMTP BDAT 分块之后缺少下一条 BDAT 命令或 LAST，已保留可用部分。")
                    break
            return SMTPResult(b"".join(chunks), warnings, "smtp-bdat")

        if not _SMTP_COMMAND.match(command):
            warnings.append("发现 MAIL FROM 前缀，但后续 SMTP 命令不完整或不受支持，未移除原始内容。")
            return SMTPResult(raw, warnings, "smtp-unknown")

    warnings.append("SMTP 命令前缀过长或未找到 DATA/BDAT，未移除原始内容。")
    return SMTPResult(raw, warnings, "smtp-unknown")


def strip_smtp_envelope(content: bytes) -> bytes:
    """Backward-compatible helper retained from v3."""
    return normalize_smtp(content).content


class HTMLTextExtractor(HTMLParser):
    """Extract visible text, without executing scripts or fetching external URLs."""

    SKIP_TAGS = frozenset((
        "script", "style", "head", "noscript", "svg", "iframe", "template",
    ))
    BLOCK_TAGS = frozenset((
        "p", "div", "li", "tr", "br", "hr", "section", "article", "header",
        "footer", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "ul", "ol",
    ))
    VOID_TAGS = frozenset((
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr",
    ))

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self.tag_stack: List[Tuple[str, bool]] = []
        self.hidden_depth = 0
        self.row_has_text = False

    def _is_hidden(self, tag, attrs):
        attrs = dict(attrs)
        style = re.sub(r"\s+", "", (attrs.get("style") or "").lower())
        return (
            tag in self.SKIP_TAGS or "hidden" in attrs or
            (attrs.get("aria-hidden") or "").lower() == "true" or
            "display:none" in style or "visibility:hidden" in style
        )

    def handle_starttag(self, tag, attrs):
        hidden = self._is_hidden(tag, attrs)
        if tag not in self.VOID_TAGS:
            self.tag_stack.append((tag, hidden))
            if hidden:
                self.hidden_depth += 1
        if hidden or self.hidden_depth:
            return
        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")
            if tag == "tr":
                self.row_has_text = False
        elif tag in ("td", "th") and self.row_has_text:
            self.parts.append(" | ")
            self.row_has_text = False

    def handle_startendtag(self, tag, attrs):
        if tag not in self.SKIP_TAGS and not self.hidden_depth and tag in ("br", "hr"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        # Only pop a matching start tag. Misnested HTML is common in email.
        for j in range(len(self.tag_stack) - 1, -1, -1):
            if self.tag_stack[j][0] == tag:
                removed = self.tag_stack[j:]
                del self.tag_stack[j:]
                self.hidden_depth -= sum(hidden for _, hidden in removed)
                break
        if self.hidden_depth == 0 and tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden_depth and data.strip():
            self.parts.append(data)
            self.row_has_text = True

    def text(self):
        text = unescape("".join(self.parts))
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
        lines = []
        for line in text.splitlines():
            line = re.sub(r"[ \t]+", " ", line).strip()
            # Drop visual table scaffolding with no text.
            if line and not re.fullmatch(r"[|\-\s]+", line):
                lines.append(line)
            elif lines and lines[-1] != "":
                lines.append("")
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _decode_part(part) -> Tuple[str, List[str]]:
    warnings: List[str] = []
    raw = part.get_payload(decode=True)
    if raw is None:
        try:
            val = part.get_content()
            if isinstance(val, str):
                return val, warnings
            if isinstance(val, bytes):
                raw = val
            else:
                return str(val or ""), warnings
        except (LookupError, ValueError, UnicodeError, TypeError):
            value = part.get_payload()
            if isinstance(value, str):
                return value, ["正文 MIME 解码失败，已使用原始文本。"]
            return "", ["正文 MIME 解码失败，未获得可读文本。"]

    declared = part.get_content_charset()
    charsets = [declared, "utf-8", "gb18030", "big5", "cp950", "cp1252", "latin-1"]
    used = set()
    for name in charsets:
        if not name:
            continue
        try:
            normalized = codecs.lookup(name).name
        except LookupError:
            if name == declared:
                warnings.append("邮件声明了未知字符集 %s，已尝试自动回退。" % declared)
            continue
        if normalized in used:
            continue
        used.add(normalized)
        try:
            value = raw.decode(normalized, errors="strict")
            if declared and name != declared:
                warnings.append("声明字符集 %s 解码失败，已改用 %s。" % (declared, name))
            if not declared and name != "utf-8":
                warnings.append("正文没有声明字符集，使用 %s 解码。" % name)
            return value, warnings
        except UnicodeError:
            continue
    warnings.append("正文不能按常见字符集完整解码，部分字符以替代符号显示。")
    return raw.decode("utf-8", errors="replace"), warnings


def _is_body_part(part) -> bool:
    return (
        not part.is_multipart()
        and part.get_content_disposition() != "attachment"
        and not part.get_filename()
        and part.get_content_type() in ("text/plain", "text/html")
    )


def _looks_corrupt(text: str) -> bool:
    if not text:
        return False
    replacement_count = text.count("\ufffd")
    return (
        replacement_count >= 3
        or replacement_count / max(len(text), 1) > 0.002
        or len(_BASE64_LINE.findall(text[:8000])) >= 3
        or bool(_QP_ESCAPES.search(text[:8000]))
    )


def extract_body_with_warnings(msg) -> Tuple[str, List[str]]:
    """Prefer readable plain text; fall back to HTML without duplicate alternatives."""
    ordered = []
    for preference in (("plain",), ("html",)):
        try:
            part = msg.get_body(preferencelist=preference)
        except (LookupError, ValueError, TypeError):
            part = None
        if part is not None and _is_body_part(part):
            ordered.append(part)
    ordered.extend(part for part, related in _mail_parts(msg) if not related and _is_body_part(part))

    seen = set()
    plain = None
    html = None
    warnings: List[str] = []
    for part in ordered:
        if id(part) in seen:
            continue
        seen.add(id(part))
        text, notices = _decode_part(part)
        warnings.extend(notices)
        if part.get_content_type() == "text/html":
            extractor = HTMLTextExtractor()
            try:
                extractor.feed(text)
                extractor.close()
                text = extractor.text()
            except (ValueError, TypeError):
                warnings.append("HTML 正文格式异常，已尝试保留可见文本。")
                text = re.sub(r"<[^>]*>", " ", text)
        text = text.strip()
        if not text:
            continue
        if part.get_content_type() == "text/plain" and plain is None:
            plain = text
        elif part.get_content_type() == "text/html" and html is None:
            html = text

    if plain and _looks_corrupt(plain) and html and not _looks_corrupt(html):
        warnings.append("纯文本正文疑似编码异常，已优先使用 HTML 正文。")
        selected = html
    else:
        selected = plain or html or ""
    if not selected:
        warnings.append("邮件正文为空或没有可识别的 text/plain、text/html 部分。")
    if len(selected) > MAX_BODY_CHARS:
        selected = selected[:MAX_BODY_CHARS]
        warnings.append("正文超过 %d 个字符，已截断以保护知识库处理。" % MAX_BODY_CHARS)
    if "\ufffd" in selected:
        warnings.append("正文包含 Unicode 替代字符（�），部分原文可能未正确恢复。")
    if _looks_corrupt(selected):
        warnings.append("正文存在疑似编码残留；请检查原始 EML。")
    return selected, warnings


def extract_body(msg) -> str:
    """Backward-compatible v3 helper."""
    return extract_body_with_warnings(msg)[0]


def _mail_parts(part, related=False):
    """Walk the outer MIME tree, marking non-root multipart/related parts."""
    yield part, related
    if (
        part.get_content_maintype() != "multipart"
        or part.get_content_disposition() == "attachment"
        or part.get_filename()
    ):
        return
    children = list(part.iter_parts())
    if part.get_content_type() != "multipart/related" or not children:
        for child in children:
            yield from _mail_parts(child, related)
        return

    start = part.get_param("start")
    root = next((child for child in children if start and child.get("Content-ID") == start), children[0])
    for child in children:
        yield from _mail_parts(child, related or child is not root)


def _file_bytes(part) -> bytes | None:
    try:
        payload = part.get_payload(decode=True)
        if any(type(defect).__name__.startswith("InvalidBase64") for defect in part.defects):
            return None
        if payload is None and part.get_content_type() == "message/rfc822":
            messages = part.get_payload()
            encoding = (part.get("Content-Transfer-Encoding") or "").lower()
            if encoding in ("", "7bit", "8bit", "binary") and isinstance(messages, list) and len(messages) == 1:
                return messages[0].as_bytes(policy=policy.SMTP)
        return payload
    except (LookupError, ValueError, UnicodeError, TypeError):
        return None


def collect_files(msg) -> List[DocumentFile]:
    files = []
    prefix = uuid4().hex
    for position, (part, related) in enumerate(_mail_parts(msg), 1):
        disposition = part.get_content_disposition()
        filename = part.get_filename()
        inline = disposition != "attachment"
        if inline and not filename:
            if part.get_content_maintype() == "multipart":
                continue
            if not related and (_is_body_part(part) or not (disposition == "inline" or part.get("Content-ID"))):
                continue
        fallback = "（未命名资源）" if inline else "（未命名附件）"
        filename = _single_line(re.split(r"[/\\]", filename or "")[-1]) or fallback
        files.append(DocumentFile(
            part_id=f"{prefix}-{position}",
            filename=filename,
            mime_type=part.get_content_type(),
            inline=inline,
            data=_file_bytes(part),
        ))
    return files


def _file_rows(files):
    totals = Counter(file.filename for file in files)
    seen = Counter()
    for file in files:
        name = "".join(
            f"&#{ord(char)};" if char in punctuation and char not in "._-()" else char
            for char in file.filename
        )
        seen[file.filename] += 1
        label = f"{name}（{seen[file.filename]}）" if totals[file.filename] > 1 else name
        if file.data is None:
            yield f"- {label}（文件内容不可用）"
        else:
            yield f"- [{label}](eml-file://{file.part_id})"


def _unique(items):
    return list(dict.fromkeys(str(item) for item in items if item))[:MAX_WARNINGS]


def parse_warnings(msg, original: bytes, extra=None):
    """Report MIME defects after all payloads have been inspected."""
    warnings = list(extra or [])
    defects = sorted({type(d).__name__ for part in msg.walk() for d in part.defects})
    if defects:
        warnings.append("邮件 MIME 结构/传输编码异常（%s），内容可能不完整。" % ", ".join(defects))
    if b"*" * 128 in original:
        warnings.append("邮件含大量连续星号，疑似脱敏或导出替换，原始数据无法自动恢复。")
    if not msg.get("From") or not msg.get("Subject"):
        warnings.append("缺少 From 或 Subject 邮件头；请确认原始文件没有 SMTP 封装或截断问题。")
    return _unique(warnings)


def _single_line(value) -> str:
    """Prevent multiline headers and filenames from becoming fake Markdown sections."""
    return re.sub(r"\s+", " ", str(value or "")).strip()


class EMLParser(BaseParser):
    def parse_into_text(self, content: bytes) -> Document:
        normalized = normalize_smtp(content)
        msg = BytesParser(policy=policy.default).parsebytes(normalized.content)

        subject = _single_line(msg.get("Subject")) or "无主题"
        sender = _single_line(msg.get("From"))
        recipient = _single_line(msg.get("To"))
        cc = _single_line(msg.get("Cc"))
        date = _single_line(msg.get("Date"))
        body, body_warnings = extract_body_with_warnings(msg)
        files = collect_files(msg)
        attachments = [file for file in files if not file.inline]
        inline_resources = [file for file in files if file.inline]
        warnings = parse_warnings(msg, content, normalized.warnings + body_warnings)

        lines = [
            "# " + subject, "",
            "- 发件人：" + sender,
            "- 收件人：" + recipient,
            "- 抄送：" + cc,
            "- 日期：" + date,
            "", "## 正文", "", body,
        ]
        if files:
            lines += ["", "<!-- weknora:eml-files -->"]
        if attachments:
            lines += ["", "## 附件列表", ""]
            lines.extend(_file_rows(attachments))
        if inline_resources:
            lines += ["", "## 内嵌资源", ""]
            lines.extend(_file_rows(inline_resources))
        if warnings:
            lines += ["", "## 解析提醒", ""]
            lines.extend("- " + msg for msg in warnings)
        return Document(content="\n".join(lines), files=files)

