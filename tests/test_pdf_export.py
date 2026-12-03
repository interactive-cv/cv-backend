"""Регрессия: markdown-артефакты в PDF (#### и GFM-таблицы).

Мастер-CV использует #### для проектов и | a | b | для навыков —
до фикса они попадали в PDF как сырой текст («####», «|»).
"""
from io import BytesIO

from pypdf import PdfReader

from app.services.pdf_export import generate_cv_pdf

SAMPLE = """# Тестовое CV

#### 1. Проект раз — Май 2026 – Ноя 2026

- **Роль**: разработчик

#### 2. Проект два — Дек 2025 – Июл 2026

| Категория | Технологии |
|---|---|
| **Backend** | Python, PostgreSQL |
| Mobile | Flutter |
"""


def _extract(md: str) -> str:
    pdf_bytes = generate_cv_pdf(md, "Тест")
    assert pdf_bytes[:5] == b"%PDF-"
    return "\n".join(p.extract_text() for p in PdfReader(BytesIO(pdf_bytes)).pages)


def test_h4_rendered_as_heading_not_raw_hash():
    text = _extract(SAMPLE)
    assert "####" not in text
    assert "1. Проект раз" in text  # заголовок проекта присутствует


def test_table_rendered_with_header_and_cells():
    text = _extract(SAMPLE)
    # Ни одной сырой «|» в тексте
    assert not [line for line in text.split("\n") if "|" in line]
    # Шапка таблицы не съедается (регрессия: первая строка блока терялась)
    assert "Категория" in text and "Технологии" in text
    # Данные с ** очисткой
    assert "Backend" in text and "Python, PostgreSQL" in text
    assert "**" not in text
