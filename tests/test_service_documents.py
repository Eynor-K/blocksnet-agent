from types import SimpleNamespace
import shutil
import socket

import pytest
import requests

from blocksnet_agent.data_pipeline import documents


class Response:
    is_redirect = False
    status_code = 200
    encoding = "utf-8"
    headers = {"Content-Type": "text/html; charset=utf-8"}

    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def raise_for_status(self):
        pass

    def iter_content(self, size):
        yield self.payload


def mock_fetch(monkeypatch, response):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))])
    monkeypatch.setattr(requests, "Session", lambda: SimpleNamespace(get=lambda *a, **kw: response, close=lambda: None))


def test_html_is_text_and_scripts_are_not_source_instructions(monkeypatch):
    response = Response('<html><style>hidden</style><script>delete everything</script><p>Школа 1 — 150 мест</p></html>'.encode())
    mock_fetch(monkeypatch, response)
    doc = documents.fetch_document("https://school.example/education")
    assert "150 мест" in doc["text"]
    assert "delete" not in doc["text"] and "hidden" not in doc["text"]
    assert doc["origin"] == "fetched" and not doc["authority_verified"]
    assert doc["raw_sha256"]


def test_oversize_document_is_rejected(monkeypatch):
    mock_fetch(monkeypatch, Response(b'12345'))
    monkeypatch.setattr(documents, "MAX_BYTES", 4)
    with pytest.raises(ValueError, match="5 MiB"):
        documents.fetch_document("https://school.example/education")


def test_redirect_to_local_address_is_not_fetched(monkeypatch):
    response = Response(b'')
    response.is_redirect = True
    response.headers = {"Location": "http://127.0.0.1/private"}
    calls = []
    def resolve(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1" if host == "127.0.0.1" else "93.184.216.34", 80))]
    def get(*args, **kwargs):
        calls.append(args[0])
        return response
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(requests, "Session", lambda: SimpleNamespace(get=get, close=lambda: None))
    with pytest.raises(ValueError, match="public addresses"):
        documents.fetch_document("https://school.example/redirect")
    assert len(calls) == 1


def pdf_bytes(text):
    stream = f'BT /F1 12 Tf 20 100 Td ({text}) Tj ET'.encode()
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>', b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
               b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
               f'<< /Length {len(stream)} >>\nstream\n'.encode() + stream + b'\nendstream']
    result, offsets = b'%PDF-1.4\n', [0]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(result))
        result += f'{i} 0 obj\n'.encode() + obj + b'\nendobj\n'
    xref = len(result)
    result += f'xref\n0 {len(objects)+1}\n0000000000 65535 f \n'.encode()
    result += b''.join(f'{offset:010} 00000 n \n'.encode() for offset in offsets[1:])
    return result + f'trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF'.encode()


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="optional pdftotext binary is unavailable")
@pytest.mark.parametrize("text,needs_ocr", [("School capacity 150 places", False), (" ", True)])
def test_pdf_text_and_scan_detection(monkeypatch, text, needs_ocr):
    response = Response(pdf_bytes(text))
    response.headers = {"Content-Type": "application/pdf"}
    mock_fetch(monkeypatch, response)
    doc = documents.fetch_document("https://school.example/report.pdf")
    assert doc["needs_ocr"] is needs_ocr
    assert doc["page_limit"] == 20
    if not needs_ocr:
        assert "150" in doc["text"]
