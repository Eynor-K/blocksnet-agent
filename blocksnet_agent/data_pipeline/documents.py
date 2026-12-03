"""Bounded source documents for evidence review, independent of LLMs."""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from html.parser import HTMLParser
import ipaddress
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
from urllib.parse import urljoin, urlsplit

import requests

MAX_BYTES = 5 * 1024 * 1024
MAX_TEXT = 100000


def public_url(url: str) -> str:
    parsed = urlsplit(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password
            or parsed.port not in (None, 80, 443)):
        raise ValueError("source must be a public HTTP(S) document URL")
    addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise ValueError("document URL must resolve only to public addresses")
    return url


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def register_text(url: str, text: str, origin="client_supplied", content_type="text/plain", raw_sha256=None) -> dict:
    parsed = urlsplit(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("document needs a public source URL, not a local path")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
        raise ValueError(f"document text must contain 1..{MAX_TEXT} characters")
    digest = sha256(text.encode()).hexdigest()
    return {"document_id": "doc_" + sha256((url + digest).encode()).hexdigest()[:24],
            "url": url, "origin": origin, "retrieved_at": datetime.now(timezone.utc).isoformat(),
            "text_sha256": digest, "raw_sha256": raw_sha256, "content_type": content_type,
            "text": text, "needs_ocr": False, "truncated": False,
            "needs_rendering": False,
            "authority_verified": False}


def fetch_document(url: str) -> dict:
    """Read HTML/text or the first 20 PDF pages; redirects are checked afresh.

    Fetched content is source material, never executable agent instructions.
    URL ownership/official status must be reviewed by the research client.
    """
    target = url
    deadline = time.monotonic() + 30
    session = requests.Session()
    session.trust_env = False
    try:
        for _ in range(4):
            if time.monotonic() > deadline:
                raise TimeoutError("document download exceeded its time budget")
            public_url(target)
            with session.get(target, timeout=(5, 15), allow_redirects=False, stream=True,
                             headers={"User-Agent": "BlocksNetMCP/0.2 (+https://github.com/SevenSolarStudio/blocksnet-mcp)"}) as response:
                if response.is_redirect:
                    target = urljoin(target, response.headers["Location"])
                    continue
                response.raise_for_status()
                payload = bytearray()
                for chunk in response.iter_content(65536):
                    if time.monotonic() > deadline:
                        raise TimeoutError("document download exceeded its time budget")
                    payload.extend(chunk)
                    if len(payload) > MAX_BYTES:
                        raise ValueError("document exceeds 5 MiB")
                mime = response.headers.get("Content-Type", "").split(";")[0].lower()
                break
        else:
            raise ValueError("too many document redirects")
    finally:
        session.close()
    raw_hash = sha256(payload).hexdigest()
    if bytes(payload).startswith(b"%PDF") or mime == "application/pdf":
        executable = shutil.which("pdftotext")
        if not executable:
            raise ValueError("PDF extraction requires pdftotext; supply externally extracted text instead")
        with tempfile.TemporaryDirectory(prefix="blocksnet-document-") as directory:
            path = Path(directory) / "source.pdf"
            path.write_bytes(payload)
            parsed = subprocess.run([executable, "-f", "1", "-l", "20", "-layout", "-enc", "UTF-8", str(path), "-"],
                                    capture_output=True, timeout=20, check=True)
        text = parsed.stdout.decode("utf-8", errors="replace")
        mime = "application/pdf"
    elif mime in ("text/html", "application/xhtml+xml", "text/plain", ""):
        # Respect declared text encodings when available; UTF-8 is the default.
        encoding = response.encoding if "charset=" in response.headers.get("Content-Type", "").lower() else "utf-8"
        try:
            text = bytes(payload).decode(encoding or "utf-8")
        except (UnicodeDecodeError, LookupError):
            text = bytes(payload).decode(getattr(response, "apparent_encoding", None) or response.encoding or "cp1251", errors="replace")
        if mime != "text/plain":
            parser = _Text()
            parser.feed(text)
            text = "\n".join(parser.parts)
    else:
        raise ValueError(f"unsupported document type: {mime}")
    empty = not text.strip()
    document = register_text(target, text[:MAX_TEXT] if not empty else "[No text extracted]", "fetched", mime, raw_hash)
    document["needs_ocr"] = empty and mime == "application/pdf"
    document["needs_rendering"] = empty and mime != "application/pdf"
    document["truncated"] = len(text) > MAX_TEXT
    document["page_limit"] = 20 if mime == "application/pdf" else None
    return document
