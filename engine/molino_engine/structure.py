"""La estructura de un PDF (titulos, parrafos, listas, tablas, enlaces e imagenes)
para exportarlo a una pagina web o a Markdown.

Un PDF no guarda «esto es un titulo»: solo letras en posiciones. Aqui se deduce
como lo haria quien lo lee:

* el **cuerpo** es el tamano de letra con mas caracteres; los tamanos claramente
  mayores son **titulos** (el mayor, nivel 1, y asi hasta 6);
* una linea que empieza por una vineta (•, -, –…) o por «1.», «a)»… es un
  elemento de **lista**; las lineas que la siguen sin vineta, su continuacion;
* las **tablas**, las que encuentra MuPDF (``find_tables``), con su texto por
  celdas; lo que cae dentro de una tabla no se repite como parrafo;
* negrita, cursiva y letra monoespaciada, por la fuente de cada tramo; los
  **enlaces**, los de la pagina (solo web y correo);
* se saltan los numeros de pagina sueltos arriba o abajo de la pagina.

Todo es contenido de fuera: quien lo escribe (export.py) lo escapa.
"""

from __future__ import annotations

import base64
import html
import logging
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import pymupdf

log = logging.getLogger("molino.engine.structure")

_FLAGS = pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_MEDIABOX_CLIP
# Caracteres que no deben llegar a la salida (se dejan el tabulador y el salto de linea).
_CONTROL = {code: None for code in (*range(0, 9), 11, 12, *range(14, 32), 127)}
_BULLET = re.compile(r"^\s*([•◦▪▫‣⁃●○■□►▸–—\-*·])\s+")
_NUMBERED = re.compile(r"^\s*(\(?\d{1,3}[.)]|\(?[a-zA-Z][.)])\s+")
_PAGE_NUMBER = re.compile(
    r"^\s*(?:[-–—]\s*)?(?:(?:p[áa]gina|page|p[áa]g\.?|p\.)\s*)?\d{1,5}(?:\s*(?:/|de|of)\s*\d{1,5})?(?:\s*[-–—])?\s*$",
    re.IGNORECASE,
)
_MONO_FONT = re.compile(r"mono|courier|consol|menlo|inconsolata|source ?code|fira ?code|cascadia", re.IGNORECASE)
_BOLD_FONT = re.compile(r"bold|black|heavy|semibold|demibold", re.IGNORECASE)
_ITALIC_FONT = re.compile(r"italic|oblique", re.IGNORECASE)
_SAFE_URI = re.compile(r"^(?:https?://|mailto:)[^\s\x00-\x1f\x7f<>\"]{1,2000}$", re.IGNORECASE)

MAX_IMAGE_BYTES = 20 * 1024**2  # cada imagen de la pagina web
MAX_IMAGES_TOTAL = 150 * 1024**2  # y todas juntas
MAX_IMAGE_PIXELS = 40_000_000
MAX_TABLES_PER_PAGE = 50


@dataclass
class Span:
    text: str
    bold: bool = False
    italic: bool = False
    mono: bool = False
    link: str | None = None


@dataclass
class Block:
    kind: str  # "heading", "paragraph", "item", "table", "image"
    spans: list[Span] = field(default_factory=list)
    level: int = 0  # titulo: 1-6; elemento de lista: sangria (0, 1, 2)
    ordered: bool = False
    rows: list[list[str]] = field(default_factory=list)
    image: bytes = b""
    mime: str = ""
    width: float = 0.0  # imagen: ancho en % del de la pagina


def clean(text: str) -> str:
    return text.translate(_CONTROL)


def _safe_uri(uri: Any) -> str | None:
    if not isinstance(uri, str):
        return None
    uri = uri.strip()
    return uri if _SAFE_URI.match(uri) else None


def _size_key(size: float) -> float:
    return round(size * 2) / 2


def font_levels(pages: Iterable[pymupdf.Page], tick: Callable[[], None] | None = None) -> tuple[float, dict[float, int]]:
    """El tamano de letra del cuerpo (el que mas caracteres tiene) y el nivel de
    titulo de cada tamano claramente mayor (el mayor, 1; hasta 6)."""
    chars: Counter[float] = Counter()
    for page in pages:
        if tick is not None:
            tick()
        for block in page.get_text("dict", flags=_FLAGS)["blocks"]:
            for line in block.get("lines", ()):
                for span in line.get("spans", ()):
                    text = str(span.get("text", "")).strip()
                    if text:
                        chars[_size_key(float(span.get("size", 0)))] += len(text)
    body = chars.most_common(1)[0][0] if chars else 11.0
    ranked = sorted((size for size in chars if size >= body * 1.15), reverse=True)[:6]
    return body, {size: n + 1 for n, size in enumerate(ranked)}


def _links(page: pymupdf.Page) -> list[tuple[pymupdf.Rect, str]]:
    found: list[tuple[pymupdf.Rect, str]] = []
    try:
        for link in page.get_links()[:2000]:
            uri = _safe_uri(link.get("uri")) if link.get("kind") == pymupdf.LINK_URI else None
            if uri and isinstance(link.get("from"), pymupdf.Rect):
                found.append((link["from"], uri))
    except Exception:  # noqa: BLE001 - enlaces rotos: el texto va sin ellos
        return []
    return found


def _tables(page: pymupdf.Page) -> list[tuple[pymupdf.Rect, list[list[str]]]]:
    try:
        found = page.find_tables()
    except Exception as exc:  # noqa: BLE001 - una pagina rara: sin tablas, su texto va como parrafos
        log.debug("no se pudieron buscar tablas (%s)", type(exc).__name__)
        return []
    tables: list[tuple[pymupdf.Rect, list[list[str]]]] = []
    for table in found.tables[:MAX_TABLES_PER_PAGE]:
        try:
            rows = [[clean(cell or "").replace("\n", " ").strip() for cell in row] for row in table.extract()]
        except Exception:  # noqa: BLE001
            continue
        rows = [row for row in rows if any(row)]
        if len(rows) >= 1 and max(len(r) for r in rows) >= 2:
            tables.append((pymupdf.Rect(table.bbox), rows))
    return tables


def page_tables(page: pymupdf.Page) -> list[list[list[str]]]:
    """Solo las tablas de una pagina (filas de celdas de texto), para Excel."""
    return [rows for _rect, rows in _tables(page)]


def _inside(rect: pymupdf.Rect, boxes: list[pymupdf.Rect]) -> bool:
    area = max(rect.get_area(), 1e-6)
    return any((rect & box).get_area() / area > 0.6 for box in boxes)


def _span_of(raw: dict[str, Any], links: list[tuple[pymupdf.Rect, str]]) -> Span:
    font = str(raw.get("font", ""))
    flags = int(raw.get("flags", 0))
    box = pymupdf.Rect(raw.get("bbox", (0, 0, 0, 0)))
    centre = pymupdf.Point((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
    link = next((uri for rect, uri in links if centre in rect), None)
    return Span(
        clean(str(raw.get("text", ""))),
        bold=bool(flags & 16) or bool(_BOLD_FONT.search(font)),
        italic=bool(flags & 2) or bool(_ITALIC_FONT.search(font)),
        mono=bool(flags & 8) or bool(_MONO_FONT.search(font)),
        link=link,
    )


def _merge(spans: list[Span]) -> list[Span]:
    """Une los tramos seguidos con el mismo formato (y quita los vacios de los bordes)."""
    out: list[Span] = []
    for span in spans:
        if not span.text:
            continue
        last = out[-1] if out else None
        if last and (last.bold, last.italic, last.mono, last.link) == (span.bold, span.italic, span.mono, span.link):
            last.text += span.text
        elif last and not span.text.strip():
            last.text += span.text  # un espacio entre dos formatos va con el anterior
        else:
            out.append(Span(span.text, span.bold, span.italic, span.mono, span.link))
    if out:
        out[0].text = out[0].text.lstrip()
        out[-1].text = out[-1].text.rstrip()
    return [s for s in out if s.text]


def _join(lines: list[list[Span]]) -> list[Span]:
    """Las lineas de un parrafo en una sola: con un espacio, o sin el guion de partir palabras."""
    spans: list[Span] = []
    for line in lines:
        if not line:
            continue
        if spans:
            previous = spans[-1]
            first = line[0]
            if previous.text.endswith("-") and not previous.text.endswith(" -") and first.text[:1].islower():
                previous.text = previous.text[:-1]
            elif not previous.text.endswith((" ", "\t")):
                previous.text += " "
        spans.extend(Span(s.text, s.bold, s.italic, s.mono, s.link) for s in line)
    return _merge(spans)


def _text_of(spans: list[Span]) -> str:
    return "".join(s.text for s in spans)


def _strip_marker(spans: list[Span], marker: re.Pattern[str]) -> list[Span]:
    """Quita la vineta o el numero del principio de un elemento de lista."""
    if not spans:
        return spans
    match = marker.match(spans[0].text)
    if match is None:
        return spans
    first = Span(spans[0].text[match.end():], spans[0].bold, spans[0].italic, spans[0].mono, spans[0].link)
    return _merge([first, *spans[1:]])


def _image_block(raw: dict[str, Any], budget: list[int], page_width: float) -> Block | None:
    data = raw.get("image")
    ext = str(raw.get("ext", "")).lower()
    width, height = int(raw.get("width", 0) or 0), int(raw.get("height", 0) or 0)
    if not isinstance(data, (bytes, bytearray)) or not data or width < 1 or height < 1 or width * height > MAX_IMAGE_PIXELS:
        return None
    if ext in ("jpg", "jpeg") and data[:3] == b"\xff\xd8\xff":
        payload, mime = bytes(data), "image/jpeg"
    elif ext == "png" and data[:8] == b"\x89PNG\r\n\x1a\n":
        payload, mime = bytes(data), "image/png"
    else:
        try:
            pix = pymupdf.Pixmap(bytes(data))
            if pix.alpha or pix.colorspace is None or pix.colorspace.n not in (1, 3):
                pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
            payload, mime = pix.tobytes("png"), "image/png"
        except Exception:  # noqa: BLE001 - imagen que no se sabe convertir: se omite
            return None
    if len(payload) > MAX_IMAGE_BYTES or budget[0] + len(payload) > MAX_IMAGES_TOTAL:
        return None
    budget[0] += len(payload)
    box = pymupdf.Rect(raw.get("bbox", (0, 0, 0, 0)))
    # Lo que ocupa en la pagina, en %: asi se ve del mismo tamano relativo.
    return Block("image", image=payload, mime=mime, width=min(100.0, max(5.0, round(box.width / max(page_width, 1.0) * 100, 1))))


def page_blocks(
    page: pymupdf.Page,
    body: float,
    levels: dict[float, int],
    *,
    images: bool = False,
    budget: list[int] | None = None,
) -> list[Block]:
    """Los bloques de una pagina, en orden de lectura."""
    tables = _tables(page)
    boxes = [rect for rect, _rows in tables]
    links = _links(page)
    height = max(page.rect.height, 1.0)
    pending = sorted(tables, key=lambda t: (t[0].y0, t[0].x0))
    out: list[Block] = []
    flags = _FLAGS | (pymupdf.TEXT_PRESERVE_IMAGES if images else 0)
    budget = budget if budget is not None else [0]

    def flush_tables(before: float) -> None:
        while pending and pending[0][0].y0 <= before:
            out.append(Block("table", rows=pending.pop(0)[1]))

    for raw in page.get_text("dict", flags=flags)["blocks"]:
        box = pymupdf.Rect(raw.get("bbox", (0, 0, 0, 0)))
        flush_tables(box.y0)
        if raw.get("type") == 1:
            if images and not _inside(box, boxes):
                block = _image_block(raw, budget, page.rect.width)
                if block is not None:
                    out.append(block)
            continue
        if _inside(box, boxes):
            continue
        # Cada linea: sus tramos, su tamano de letra (el de mas caracteres) y donde empieza.
        lines: list[tuple[list[Span], float, float]] = []
        for line in raw.get("lines", ()):
            spans = [_span_of(s, links) for s in line.get("spans", ())]
            sizes: Counter[float] = Counter()
            for s in line.get("spans", ()):
                if str(s.get("text", "")).strip():
                    sizes[_size_key(float(s.get("size", 0)))] += len(str(s.get("text", "")).strip())
            merged = _merge(spans)
            if merged:
                x0 = pymupdf.Rect(line.get("bbox", box)).x0
                lines.append((merged, sizes.most_common(1)[0][0] if sizes else body, x0))
        if not lines:
            continue
        text = " ".join(_text_of(spans) for spans, _size, _x in lines)
        near_edge = box.y1 < height * 0.1 or box.y0 > height * 0.9
        if near_edge and _PAGE_NUMBER.match(text):
            continue  # el numero de pagina
        heading = levels.get(max(size for _spans, size, _x in lines))
        if heading and all(levels.get(size) for _spans, size, _x in lines) and len(text) <= 300:
            # Un titulo ya se ve en negrita: sin marcarla otra vez (**...** en Markdown).
            spans = [Span(s.text, False, s.italic, s.mono, s.link) for s in _join([spans for spans, _size, _x in lines])]
            out.append(Block("heading", spans=_merge(spans), level=heading))
            continue
        # Lista o parrafo: cada linea con vineta o numero empieza un elemento.
        current: list[list[Span]] = []
        current_kind: tuple[str, bool, int] | None = None
        indent0 = min(x for _spans, _size, x in lines)

        def flush() -> None:
            nonlocal current, current_kind
            if current and current_kind is not None:
                kind, ordered, level = current_kind
                spans = _join(current)
                if kind == "item":
                    spans = _strip_marker(spans, _NUMBERED if ordered else _BULLET)
                if spans:
                    out.append(Block(kind, spans=spans, ordered=ordered, level=level))
            current, current_kind = [], None

        for spans, _size, x0 in lines:
            first = _text_of(spans)
            bullet = _BULLET.match(first)
            numbered = None if bullet else _NUMBERED.match(first)
            if bullet or numbered:
                flush()
                level = min(2, max(0, int((x0 - indent0) / max(body * 1.5, 1.0))))
                current_kind = ("item", bool(numbered), level)
            elif current_kind is None:
                current_kind = ("paragraph", False, 0)
            current.append(spans)
        flush()
    flush_tables(float("inf"))
    return out


# ------------------------------------------------------------------ escritura

_MD_ESCAPE = re.compile(r"([\\`*_\[\]<>|])")
_MD_LINE_START = re.compile(r"^(\s*)([#+\-=>]|\d+[.)])")


def _md_text(text: str) -> str:
    return _MD_ESCAPE.sub(r"\\\1", text)


def _md_uri(uri: str) -> str:
    return uri.replace(" ", "%20").replace("(", "%28").replace(")", "%29").replace("<", "%3C").replace(">", "%3E")


def _md_spans(spans: list[Span], *, line_start: bool = True) -> str:
    """Los tramos en Markdown; ``line_start``: escapa lo que al principio de linea seria otra cosa (#, -, 1.)."""
    parts: list[str] = []
    for span in spans:
        core = span.text.strip()
        if not core:
            parts.append(span.text)
            continue
        lead = span.text[: len(span.text) - len(span.text.lstrip())]
        trail = span.text[len(span.text.rstrip()):]
        if span.mono:
            # Codigo: entre mas comillas invertidas que las que lleve dentro (y con
            # espacios si empieza o acaba por una), para que no se salga.
            ticks = "`" * (max((len(run) for run in re.findall(r"`+", core)), default=0) + 1)
            pad = " " if core.startswith("`") or core.endswith("`") else ""
            body = f"{ticks}{pad}{core}{pad}{ticks}"
        else:
            body = _md_text(core)
            if span.bold and span.italic:
                body = f"***{body}***"
            elif span.bold:
                body = f"**{body}**"
            elif span.italic:
                body = f"*{body}*"
        if span.link:
            body = f"[{body}]({_md_uri(span.link)})"
        parts.append(f"{lead}{body}{trail}")
    text = "".join(parts).replace("\n", " ")
    if not line_start:
        return text
    return _MD_LINE_START.sub(_escape_line_start, text, count=1)


def _escape_line_start(match: re.Match[str]) -> str:
    """``# x`` -> ``\\# x``; ``1. x`` -> ``1\\. x`` (en Markdown, la barra solo escapa signos)."""
    lead, mark = match.group(1), match.group(2)
    if mark[0].isdigit():
        return lead + mark[:-1] + "\\" + mark[-1]
    return lead + "\\" + mark


def _md_cell(text: str) -> str:
    return _md_text(text).replace("\n", " ") or " "


def to_markdown(blocks: Iterable[Block]) -> str:
    out: list[str] = []
    previous = ""
    numbers: dict[int, int] = {}
    for block in blocks:
        if block.kind == "item":
            if previous != "item":
                out.append("")
                numbers = {}
            indent = "   " * block.level
            if block.ordered:
                numbers[block.level] = numbers.get(block.level, 0) + 1
                marker = f"{numbers[block.level]}."
            else:
                marker = "-"
            out.append(f"{indent}{marker} {_md_spans(block.spans, line_start=False)}")
        elif block.kind == "heading":
            out += ["", f"{'#' * block.level} {_md_spans(block.spans, line_start=False)}"]
        elif block.kind == "paragraph":
            out += ["", _md_spans(block.spans)]
        elif block.kind == "table" and block.rows:
            width = max(len(row) for row in block.rows)
            rows = [row + [""] * (width - len(row)) for row in block.rows]
            out += ["", "| " + " | ".join(_md_cell(c) for c in rows[0]) + " |", "|" + "---|" * width]
            out += ["| " + " | ".join(_md_cell(c) for c in row) + " |" for row in rows[1:]]
        previous = block.kind
    return "\n".join(out).strip() + "\n"


_CSS = """
body { font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; line-height: 1.55;
       max-width: 52rem; margin: 2rem auto; padding: 0 1rem; color: #1f2328; background: #fff; }
h1, h2, h3, h4, h5, h6 { line-height: 1.25; margin: 1.6em 0 .5em; }
p, ul, ol, table { margin: 0 0 1em; }
code { font-family: ui-monospace, Consolas, "Courier New", monospace; background: #f3f4f6; padding: .1em .3em; border-radius: 4px; }
table { border-collapse: collapse; }
th, td { border: 1px solid #d0d7de; padding: .35em .6em; text-align: left; vertical-align: top; }
th { background: #f6f8fa; }
img { max-width: 100%; height: auto; }
hr.page { border: 0; border-top: 1px dashed #d0d7de; margin: 2rem 0; }
@media (prefers-color-scheme: dark) {
  body { color: #e6edf3; background: #0d1117; }
  code, th { background: #161b22; }
  th, td, hr.page { border-color: #30363d; }
}
""".strip()


def _html_spans(spans: list[Span]) -> str:
    parts: list[str] = []
    for span in spans:
        body = html.escape(span.text, quote=False)
        if span.mono:
            body = f"<code>{body}</code>"
        if span.italic:
            body = f"<em>{body}</em>"
        if span.bold:
            body = f"<strong>{body}</strong>"
        if span.link:
            body = f'<a href="{html.escape(span.link, quote=True)}" rel="noopener noreferrer">{body}</a>'
        parts.append(body)
    return "".join(parts)


def to_html(pages: Iterable[list[Block]], title: str, lang: str) -> str:
    out = [
        "<!DOCTYPE html>",
        f'<html lang="{html.escape(lang, quote=True)}">',
        "<head>",
        '<meta charset="utf-8">',
        # Refuerzo: aunque algo del PDF se colase sin escapar, la pagina no
        # ejecuta nada ni carga nada de fuera (solo sus imagenes incrustadas).
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; img-src data:; style-src 'unsafe-inline'\">",
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="generator" content="Molino PDF">',
        f"<title>{html.escape(title, quote=False)}</title>",
        f"<style>\n{_CSS}\n</style>",
        "</head>",
        "<body>",
    ]
    first = True
    for blocks in pages:
        if not first:
            out.append('<hr class="page">')
        first = False
        stack: list[tuple[int, str]] = []  # listas abiertas: (nivel, etiqueta)

        def close_to(level: int) -> None:
            while stack and stack[-1][0] >= level:
                out.append(f"</{stack.pop()[1]}>")

        for block in blocks:
            if block.kind != "item":
                close_to(0)
            if block.kind == "item":
                tag = "ol" if block.ordered else "ul"
                close_to(block.level + 1)
                if not stack or stack[-1][0] < block.level or stack[-1][1] != tag:
                    if stack and stack[-1][0] == block.level:
                        out.append(f"</{stack.pop()[1]}>")
                    out.append(f"<{tag}>")
                    stack.append((block.level, tag))
                out.append(f"<li>{_html_spans(block.spans)}</li>")
            elif block.kind == "heading":
                out.append(f"<h{block.level}>{_html_spans(block.spans)}</h{block.level}>")
            elif block.kind == "paragraph":
                out.append(f"<p>{_html_spans(block.spans)}</p>")
            elif block.kind == "table" and block.rows:
                width = max(len(row) for row in block.rows)
                rows = [row + [""] * (width - len(row)) for row in block.rows]
                out.append("<table>")
                out.append("<thead><tr>" + "".join(f"<th>{html.escape(c, quote=False)}</th>" for c in rows[0]) + "</tr></thead>")
                if len(rows) > 1:
                    out.append("<tbody>")
                    out += ["<tr>" + "".join(f"<td>{html.escape(c, quote=False)}</td>" for c in row) + "</tr>" for row in rows[1:]]
                    out.append("</tbody>")
                out.append("</table>")
            elif block.kind == "image" and block.mime in ("image/png", "image/jpeg"):
                data = base64.b64encode(block.image).decode("ascii")
                out.append(f'<p><img src="data:{block.mime};base64,{data}" alt="" style="width:{block.width}%"></p>')
        close_to(0)
    out += ["</body>", "</html>", ""]
    return "\n".join(out)
