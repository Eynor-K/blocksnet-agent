"""Table-aware HTML/PDF document fetcher, sveden link discovery, and optional CPU OCR."""
from __future__ import annotations

from hashlib import sha256
import io
import re
import shutil
import subprocess
import tempfile
import time
import warnings
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup
import requests
from urllib3.exceptions import InsecureRequestWarning

from ..documents import MAX_BYTES, MAX_TEXT, public_url, register_text
from .cache import WebCache

# High-value subpages on Russian official institution websites (Federal Rosobrnadzor Order No. 1493 / GBUZ).
_HIGH_VALUE_LINK_RE = re.compile(
    r"(sveden/(?:common|objects|education|document|struct|employees)|"
    r"самообследован|samoobsled|основные[\s_-]+сведения|материально[\s_-]+техническ|"
    r"проектная[\s_-]+мощность|мощность|вместимость|численность|коечный[\s_-]+фонд|"
    r"педагогическ\w*|структур\w*|struktur|о[\s_-]+поликлинике|о[\s_-]+больнице|"
    r"об[\s_-]+учреждении|о[\s_-]+нас|/about(?:/|$)|/o-poliklinik|/o-bolnic|/o-nas|паспорт)",
    re.I,
)

_LINK_PRIORITY_PATTERNS: tuple[tuple[int, re.Pattern[str]], ...] = (
    (1, re.compile(r"sveden/education", re.I)),
    (2, re.compile(r"sveden/objects", re.I)),
    (3, re.compile(r"sveden/common", re.I)),
    (4, re.compile(r"samoobsled|самообследован", re.I)),
    (5, re.compile(r"sveden/document", re.I)),
    (6, re.compile(r"sveden/employees|педагогическ", re.I)),
    (7, re.compile(r"sveden/struct", re.I)),
    (8, re.compile(r"мощность|вместимость|численность|коечн|о[\s_-]+поликлинике|о[\s_-]+больнице|/o-poliklinik|/o-bolnic|/about", re.I)),
)


def _link_priority(url: str, link_text: str) -> int:
    combined = f"{url} {link_text}"
    for prio, pat in _LINK_PRIORITY_PATTERNS:
        if pat.search(combined):
            return prio
    return 10


_PDF_KEYWORD_RE = re.compile(r"самообследован|samoobsled|паспорт|passport|мощност|численност|otchet|отчет|отчёт", re.I)


def select_pdf_links(links: list[str], limit: int = 1) -> list[str]:
    """Pick the most promising PDF links (self-examination reports, passports, capacity/headcount)."""
    pdfs = [u for u in links if urlsplit(u).path.lower().endswith(".pdf")]
    pdfs.sort(key=lambda u: (0 if _PDF_KEYWORD_RE.search(unquote(u)) else 1))
    return pdfs[:limit]


def build_sveden_probe_urls(base_url: str) -> list[str]:
    """Build standard Rosobrnadzor Order No. 1493 /sveden/* URLs on the same origin."""
    parsed = urlsplit(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return []
    origin = f"{parsed.scheme}://{parsed.netloc}"
    normalized_base = base_url.rstrip("/").lower()
    candidates = [
        f"{origin}/sveden/education",
        f"{origin}/sveden/common",
        f"{origin}/sveden/objects",
        f"{origin}/sveden/employees",
    ]
    return [u for u in candidates if u.rstrip("/").lower() != normalized_base]


def parse_html_table_aware(html: str, base_url: str = "") -> tuple[str, list[str]]:
    """Extract clean text preserving ``<table>`` row alignment and high-value same-domain links."""
    soup = BeautifulSoup(html, "lxml")

    # Discover high-value same-domain links before stripping nav/footer noise.
    scored_links: list[tuple[int, int, str]] = []
    base_host = (urlsplit(base_url).hostname or "").lower() if base_url else ""
    seen_links: set[str] = set()
    if base_url:
        for idx, anchor in enumerate(soup.find_all("a", href=True)):
            href = str(anchor["href"]).strip()
            if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                continue
            full = urljoin(base_url, href)
            parsed = urlsplit(full)
            if parsed.scheme not in ("http", "https"):
                continue
            if base_host and (parsed.hostname or "").lower() != base_host:
                continue
            link_text = " ".join(anchor.get_text(" ", strip=True).split())
            if _HIGH_VALUE_LINK_RE.search(full) or _HIGH_VALUE_LINK_RE.search(link_text):
                if full not in seen_links:
                    seen_links.add(full)
                    scored_links.append((_link_priority(full, link_text), idx, full))
    scored_links.sort(key=lambda item: (item[0], item[1]))
    discovered = [url for _, _, url in scored_links]

    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()

    # Replace <table> elements with pipe-delimited row blocks so address<->capacity stay on one line.
    for table in soup.find_all("table"):
        rows_out: list[str] = []
        for tr in table.find_all("tr"):
            cells = [" ".join(td.get_text(" ", strip=True).split()) for td in tr.find_all(["th", "td"])]
            cells = [c for c in cells if c]
            if cells:
                rows_out.append(" | ".join(cells))
        replacement = "\n" + "\n".join(rows_out) + "\n" if rows_out else ""
        table.replace_with(soup.new_string(replacement))

    lines = [" ".join(line.split()) for line in soup.get_text("\n").splitlines()]
    clean_text = "\n".join(line for line in lines if line)
    return clean_text, discovered


_OCR_ENGINE: Any = None


def _get_ocr_engine() -> Any:
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR

        _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def extract_pdf_text(
    payload: bytes,
    max_pages: int = 20,
    use_ocr: bool = True,
    max_ocr_pages: int = 3,
) -> tuple[str, bool]:
    """Extract text + tables from PDF bytes via pdfplumber -> pdftotext -> optional RapidOCR.

    Returns ``(text_with_formfeeds, used_ocr)``.
    """
    # 1. Try pdfplumber (best table alignment for Russian self-examination reports).
    try:
        import pdfplumber

        pages_text: list[str] = []
        with pdfplumber.open(io.BytesIO(payload)) as pdf:
            for page in pdf.pages[:max_pages]:
                parts: list[str] = []
                raw = page.extract_text() or ""
                if raw.strip():
                    parts.append(raw.strip())
                for tbl in page.extract_tables() or []:
                    for row in tbl:
                        cells = [" ".join(str(c).split()) for c in row if c is not None and str(c).strip()]
                        if cells:
                            parts.append(" | ".join(cells))
                pages_text.append("\n".join(parts))
        combined = "\f".join(pages_text)
        if combined.replace("\f", "").strip():
            return combined, False
    except ImportError:
        pass
    except Exception:
        pass

    # 2. Fallback to pdftotext (poppler-utils).
    executable = shutil.which("pdftotext")
    if executable:
        try:
            with tempfile.TemporaryDirectory(prefix="blocksnet-pdf-") as directory:
                path = Path(directory) / "source.pdf"
                path.write_bytes(payload)
                parsed = subprocess.run(
                    [executable, "-f", "1", "-l", str(max_pages), "-layout", "-enc", "UTF-8", str(path), "-"],
                    capture_output=True,
                    timeout=20,
                    check=True,
                )
            text = parsed.stdout.decode("utf-8", errors="replace")
            if text.replace("\f", "").strip():
                return text, False
        except Exception:
            pass

    # 3. Optional CPU OCR via pypdfium2 + rapidocr-onnxruntime (for scanned PDFs, bounded to 3 pages).
    if use_ocr:
        try:
            import pypdfium2 as pdfium

            ocr = _get_ocr_engine()
            doc = pdfium.PdfDocument(payload)
            try:
                ocr_pages: list[str] = []
                limit = min(len(doc), min(max_pages, max_ocr_pages))
                for idx in range(limit):
                    bitmap = doc[idx].render(scale=2.0)
                    pil_img = bitmap.to_pil()
                    res, _ = ocr(pil_img)
                    page_lines = [item[1] for item in (res or []) if len(item) >= 2 and item[1]]
                    ocr_pages.append("\n".join(page_lines))
            finally:
                doc.close()
            combined = "\f".join(ocr_pages)
            if combined.replace("\f", "").strip():
                return combined, True
        except ImportError:
            pass
        except Exception:
            pass

    return "", False


def _http_get_with_tls_fallback(
    session: requests.Session,
    target: str,
    timeout: tuple[int, int] = (6, 12),
) -> tuple[requests.Response, bool]:
    """Perform a streaming GET with graceful fallback for Russian MinTsifry/National CA TLS errors."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; BlocksNetEnricher/0.2)"}
    try:
        resp = session.get(target, timeout=timeout, allow_redirects=False, stream=True, headers=headers)
        return resp, False
    except requests.exceptions.SSLError:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", InsecureRequestWarning)
            try:
                resp = session.get(
                    target,
                    timeout=timeout,
                    allow_redirects=False,
                    stream=True,
                    headers=headers,
                    verify=False,
                )
                return resp, True
            except requests.exceptions.RequestException as exc:
                raise ValueError(f"TLS/network error fetching {target}: {exc}") from exc


def fetch_rich_document(
    url: str,
    cache: WebCache | None = None,
    offline_only: bool = False,
    max_pdf_pages: int = 20,
    use_ocr: bool = True,
    probe_sveden: bool = True,
) -> dict[str, Any]:
    """Fetch and parse a public HTML/PDF document with table preservation and caching."""
    if cache is not None:
        cached = cache.get_document(url)
        if cached is not None:
            return cached
    if offline_only:
        raise ValueError(f"document not found in offline cache: {url}")

    target = url
    deadline = time.monotonic() + 22
    session = requests.Session()
    session.trust_env = False
    tls_unverified = False
    try:
        for _ in range(4):
            if time.monotonic() > deadline:
                raise TimeoutError("document download exceeded time budget")
            public_url(target)
            response, unverified = _http_get_with_tls_fallback(session, target, timeout=(6, 12))
            tls_unverified = tls_unverified or unverified
            with response:
                if response.is_redirect and response.headers.get("Location"):
                    target = urljoin(target, response.headers["Location"])
                    continue
                response.raise_for_status()
                payload = bytearray()
                for chunk in response.iter_content(65536):
                    if time.monotonic() > deadline:
                        raise TimeoutError("document download exceeded time budget")
                    payload.extend(chunk)
                    if len(payload) > MAX_BYTES:
                        raise ValueError("document exceeds 5 MiB")
                mime = response.headers.get("Content-Type", "").split(";")[0].lower()
                resp_encoding = response.encoding
                content_type_header = response.headers.get("Content-Type", "").lower()
                break
        else:
            raise ValueError("too many redirects")
    finally:
        session.close()

    raw_bytes = bytes(payload)
    raw_hash = sha256(raw_bytes).hexdigest()
    discovered_links: list[str] = []
    used_ocr = False

    if raw_bytes.startswith(b"%PDF") or mime == "application/pdf":
        text, used_ocr = extract_pdf_text(raw_bytes, max_pages=max_pdf_pages, use_ocr=use_ocr)
        mime = "application/pdf"
    elif mime in ("text/html", "application/xhtml+xml", "text/plain", ""):
        encoding = resp_encoding if "charset=" in content_type_header else "utf-8"
        try:
            decoded = raw_bytes.decode(encoding or "utf-8")
        except (UnicodeDecodeError, LookupError):
            try:
                decoded = raw_bytes.decode("cp1251")
            except UnicodeDecodeError:
                decoded = raw_bytes.decode("utf-8", errors="replace")
        if mime != "text/plain":
            text, discovered_links = parse_html_table_aware(decoded, base_url=target)
            if probe_sveden and not discovered_links and "/sveden/" not in target.lower():
                discovered_links = build_sveden_probe_urls(target)[:2]
        else:
            text = decoded
    else:
        raise ValueError(f"unsupported document type: {mime}")

    empty = not text.strip()
    document = register_text(target, text[:MAX_TEXT] if not empty else "[No text extracted]", "fetched", mime, raw_hash)
    document["needs_ocr"] = empty and mime == "application/pdf"
    document["needs_rendering"] = empty and mime != "application/pdf"
    document["truncated"] = len(text) > MAX_TEXT
    document["used_ocr"] = used_ocr
    document["tls_unverified"] = tls_unverified
    document["discovered_links"] = discovered_links[:12]
    document["page_limit"] = max_pdf_pages if mime == "application/pdf" else None

    if cache is not None:
        cache.set_document(url, document)
        if target != url:
            cache.set_document(target, document)
    return document
