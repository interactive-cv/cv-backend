"""Генерация PDF из markdown CV для скачивания (отклик на FL.ru и др.).

Подход: markdown → построчный парсинг → fpdf2 multi_cell(markdown=True).
multi_cell(markdown=True) рендерит **bold** inline, без проблем write_html
(бордовые заголовки, уехавшие маркеры, пустые страницы).

Заголовки #–#### и GFM-таблицы (| a | b |) рендерятся по-настоящему:
таблица — через pdf.table() с границами и выделенной шапкой.
"""
import re
from pathlib import Path

from fpdf import FPDF
from fpdf.fonts import FontFace

# Пути поиска шрифта (по приоритету).
_FONT_PATHS = [
    Path(__file__).resolve().parent.parent / "assets" / "fonts",
    Path("/usr/share/fonts/truetype/dejavu"),
    Path("/usr/share/fonts/dejavu"),
    Path("/Library/Fonts"),
    Path("/System/Library/Fonts/Supplemental"),
]


def _find_font(regular: str, bold: str) -> tuple[str | None, str | None]:
    """Ищет TTF-шрифты (regular + bold) по списку путей."""
    reg = bold_path = None
    for d in _FONT_PATHS:
        if reg is None and (d / regular).exists():
            reg = str(d / regular)
        if bold_path is None and (d / bold).exists():
            bold_path = str(d / bold)
        if reg and bold_path:
            break
    if reg is None:
        return None, None
    return reg, bold_path or reg


def _get_fonts() -> tuple[str | None, str | None]:
    """Возвращает пути к regular и bold TTF-шрифтам с поддержкой Unicode."""
    candidates = [
        ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"),
        ("Arial.ttf", "Arial-Bold.ttf"),
        ("Arial.ttf", "Arial Bold.ttf"),
        ("Tahoma.ttf", "Tahoma-Bold.ttf"),
        ("Verdana.ttf", "Verdana-Bold.ttf"),
    ]
    for reg_name, bold_name in candidates:
        reg, bold = _find_font(reg_name, bold_name)
        if reg:
            return reg, bold or reg
    return None, None


def _strip_links(text: str) -> str:
    """[label](url) → label. multi_cell(markdown=True) не парсит ссылки."""
    return re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1", text)


def _strip_md_inline(text: str) -> str:
    """Убирает ссылки и **-маркеры: для контекстов без markdown-парсинга."""
    return _strip_links(text).replace("**", "")


def _render_table(pdf: FPDF, rows: list[list[str]], lh: float) -> None:
    """GFM-таблица → настоящая таблица fpdf2 (границы, серая шапка).

    Ширины колонок — пропорционально длине текста, чтобы длинная первая
    колонка не съедала страницу.
    """
    if not rows:
        return
    ncols = max(len(r) for r in rows)
    rows = [r + [""] * (ncols - len(r)) for r in rows]  # выравниваем длину строк

    maxlens = [1] * ncols
    for r in rows:
        for j, cell in enumerate(r):
            maxlens[j] = max(maxlens[j], min(len(cell), 120))
    total = sum(maxlens)
    col_widths = [max(15.0, w * 100.0 / total) for w in maxlens]
    scale = 100.0 / sum(col_widths)
    col_widths = [w * scale for w in col_widths]

    pdf.set_font("CV", size=9)
    headings = FontFace(emphasis="BOLD", fill_color=(232, 232, 232))
    with pdf.table(
        col_widths=col_widths,
        line_height=lh - 0.5,
        text_align="LEFT",
        headings_style=headings,
    ) as table:
        for r in rows:
            trow = table.row()
            for cell in r:
                trow.cell(cell)
    pdf.ln(2)


def generate_cv_pdf(markdown_text: str, title: str = "CV") -> bytes:
    """Генерирует PDF из markdown CV. Возвращает bytes.

    Кириллица поддерживается через Unicode TTF-шрифт.
    Бросает RuntimeError если шрифт не найден.
    """
    reg_path, bold_path = _get_fonts()
    if not reg_path:
        raise RuntimeError(
            "Unicode TTF-шрифт не найден. Установите fonts-dejavu-core "
            "(apt) или положите TTF в app/assets/fonts/."
        )

    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.set_margins(left=15, top=15, right=15)
    pdf.add_page()

    pdf.add_font("CV", "", reg_path)
    pdf.add_font("CV", "B", bold_path)
    pdf.set_font("CV", size=10)

    # Межстрочный интервал: 6mm — комфортное чтение (не плотно, не разреженно).
    LH = 6.0

    lines = markdown_text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1

        # Пустая строка — небольшой отступ
        if not line:
            pdf.ln(2)
            continue

        # Таблица GFM: собираем весь блок подряд строк с "|" и рендерим целиком
        if line.startswith("|"):
            rows: list[list[str]] = []
            row_line = line  # первая строка блока уже потреблена основным циклом
            while True:
                # Разделитель шапки (|---|---|) — не данные
                if not re.match(r"^\|[-:| ]+\|$", row_line):
                    cells = [c.strip() for c in row_line.strip("|").split("|")]
                    rows.append([_strip_md_inline(c) for c in cells])
                if i >= len(lines) or not lines[i].lstrip().startswith("|"):
                    break
                row_line = lines[i].strip()
                i += 1
            _render_table(pdf, rows, LH)
            continue

        # Заголовки (#### раньше ###, иначе не сработает)
        if line.startswith("#### "):
            pdf.ln(1.5)
            pdf.set_font("CV", "B", 11)
            pdf.multi_cell(0, LH, _strip_links(line[5:].strip()), markdown=True,
                           align="L", new_x="LMARGIN", new_y="NEXT")
            pdf.ln(0.5)
        elif line.startswith("### "):
            pdf.set_font("CV", "B", 11)
            pdf.multi_cell(0, LH, _strip_links(line[4:].strip()), markdown=True,
                           align="L", new_x="LMARGIN", new_y="NEXT")
            pdf.ln(1)
        elif line.startswith("## "):
            pdf.ln(2)
            pdf.set_font("CV", "B", 13)
            pdf.multi_cell(0, LH, _strip_links(line[3:].strip()), markdown=True,
                           align="L", new_x="LMARGIN", new_y="NEXT")
            pdf.ln(1)
        elif line.startswith("# "):
            pdf.set_font("CV", "B", 16)
            pdf.multi_cell(0, LH + 2, _strip_links(line[2:].strip()), markdown=True,
                           align="L", new_x="LMARGIN", new_y="NEXT")
            pdf.ln(3)
        elif line.startswith("- ") or line.startswith("* "):
            # Список: маркер • + текст. **bold** рендерится через markdown=True.
            text = _strip_links(line[2:].strip())
            pdf.set_font("CV", "", 10)
            pdf.multi_cell(0, LH, f"• {text}", markdown=True,
                           align="L", new_x="LMARGIN", new_y="NEXT")
        elif line == "---":
            pdf.ln(3)
        else:
            # Обычный абзац
            text = _strip_links(line)
            pdf.set_font("CV", "", 10)
            pdf.multi_cell(0, LH, text, markdown=True,
                           align="L", new_x="LMARGIN", new_y="NEXT")

    output = pdf.output()
    return bytes(output)
