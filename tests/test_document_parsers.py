"""Unit tests for Track A2: table-aware HTML parser, link discovery, TLS fallback, and sveden probing."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import requests

from blocksnet_agent.data_pipeline.web.parsers import (
    build_sveden_probe_urls,
    fetch_rich_document,
    parse_html_table_aware,
)


def test_parse_html_preserves_table_rows_and_discovers_sveden_links():
    html = """
    <html>
      <head><style>.x{color:red}</style><script>alert(1)</script></head>
      <body>
        <nav>
          <a href="/sveden/common">Основные сведения</a>
          <a href="/sveden/objects">Материально-техническое обеспечение</a>
          <a href="/sveden/education">Образование</a>
          <a href="/sveden/document">Документы</a>
          <a href="/sveden/struct">Структура и органы управления</a>
          <a href="/docs/samoobsledovanie_2025.pdf">Отчёт о самообследовании 2025</a>
          <a href="https://external.example.com/sveden/common">Внешняя ссылка</a>
          <a href="/news/123">Новости</a>
        </nav>
        <h1>МБОУ СОШ № 42 г.о. Самара</h1>
        <table>
          <tr><th>Корпус</th><th>Адрес</th><th>Проектная мощность</th></tr>
          <tr><td>Корпус 1</td><td>ул. Советской Армии, д. 5</td><td>825 мест</td></tr>
          <tr><td>Корпус 2</td><td>ул. Советской Армии, д. 11</td><td>825 мест</td></tr>
        </table>
      </body>
    </html>
    """
    text, links = parse_html_table_aware(html, base_url="https://school42.samara.edu.ru/")
    assert "alert(1)" not in text
    assert "Корпус 1 | ул. Советской Армии, д. 5 | 825 мест" in text
    assert "Корпус 2 | ул. Советской Армии, д. 11 | 825 мест" in text
    assert "https://school42.samara.edu.ru/sveden/education" in links
    assert "https://school42.samara.edu.ru/sveden/common" in links
    assert "https://school42.samara.edu.ru/sveden/objects" in links
    assert "https://school42.samara.edu.ru/sveden/document" in links
    assert "https://school42.samara.edu.ru/sveden/struct" in links
    assert "https://school42.samara.edu.ru/docs/samoobsledovanie_2025.pdf" in links
    # Highest-value /sveden/education and /sveden/objects are prioritized first.
    assert links[0].endswith("/sveden/education")
    assert all("external.example.com" not in u for u in links)
    assert all("/news/123" not in u for u in links)


def test_parse_html_discovers_gbuz_links_and_builds_sveden_probes():
    html = """
    <html><body>
      <a href="/o-poliklinike/">О поликлинике</a>
      <a href="/about/moshchnost">Мощность учреждения</a>
      <a href="/contacts">Контакты</a>
    </body></html>
    """
    _, links = parse_html_table_aware(html, base_url="https://gp10.kazan.tatarstan.ru/")
    assert "https://gp10.kazan.tatarstan.ru/o-poliklinike/" in links
    assert "https://gp10.kazan.tatarstan.ru/about/moshchnost" in links

    probes = build_sveden_probe_urls("https://school18.edu.tatar.ru/")
    assert probes[:2] == [
        "https://school18.edu.tatar.ru/sveden/education",
        "https://school18.edu.tatar.ru/sveden/common",
    ]


def test_fetch_rich_document_handles_mintsifry_tls_and_probes_sveden():
    fake_resp = MagicMock()
    fake_resp.is_redirect = False
    fake_resp.headers = {"Content-Type": "text/html; charset=utf-8"}
    fake_resp.encoding = "utf-8"
    fake_resp.raise_for_status.return_value = None
    fake_resp.iter_content.return_value = [
        "<html><body><h1>МБОУ Школа № 18 г. Казани</h1><p>Добро пожаловать</p></body></html>".encode("utf-8")
    ]
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.__exit__.return_value = False

    def fake_get(url, **kwargs):
        assert kwargs["timeout"] == (6, 12)
        if kwargs.get("verify", True) is True:
            raise requests.exceptions.SSLError("MinTsifry Russian Trusted Root CA not in bundle")
        return fake_resp

    with (
        patch("blocksnet_agent.data_pipeline.web.parsers.public_url", return_value=None),
        patch("requests.Session.get", side_effect=fake_get),
    ):
        doc = fetch_rich_document("https://school18.edu.tatar.ru/", probe_sveden=True)

    assert doc["tls_unverified"] is True
    assert "МБОУ Школа № 18 г. Казани" in doc["text"]
    assert doc["discovered_links"] == [
        "https://school18.edu.tatar.ru/sveden/education",
        "https://school18.edu.tatar.ru/sveden/common",
    ]


def test_parse_html_discovers_sveden_employees_and_probe_order():
    html = """
    <html><body>
      <a href="/sveden/employees">Руководство. Педагогический состав</a>
      <a href="/sveden/education">Образование</a>
    </body></html>
    """
    _, links = parse_html_table_aware(html, base_url="https://school42.samara.edu.ru/")
    assert "https://school42.samara.edu.ru/sveden/employees" in links
    assert links[0].endswith("/sveden/education")

    probes = build_sveden_probe_urls("https://school42.samara.edu.ru/")
    assert probes == [
        "https://school42.samara.edu.ru/sveden/education",
        "https://school42.samara.edu.ru/sveden/common",
        "https://school42.samara.edu.ru/sveden/objects",
        "https://school42.samara.edu.ru/sveden/employees",
    ]


def test_extract_pdf_text_cpu_ocr_on_scanned_pdf():
    import io
    from PIL import Image, ImageDraw
    from blocksnet_agent.data_pipeline.web.parsers import extract_pdf_text

    # Create a tiny image-only (scanned) PDF containing clear digits/text.
    img = Image.new("RGB", (600, 180), color="white")
    draw = ImageDraw.Draw(img)
    draw.text((40, 60), "CAPACITY 825 PLACES", fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PDF")
    pdf_bytes = buf.getvalue()

    text, used_ocr = extract_pdf_text(pdf_bytes, max_pages=10, use_ocr=True, max_ocr_pages=3)
    assert used_ocr is True
    assert "825" in text
