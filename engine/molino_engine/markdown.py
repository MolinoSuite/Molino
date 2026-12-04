"""Markdown en Documentos: abrir un .md con formato y guardarlo otra vez en Markdown.

x2t abre Markdown, pero en la 10.0 pierde el texto del codigo y del tachado y no
pone estilos de titulo; asi que lo hace Molino:

* **al abrir**, de Markdown (CommonMark con tablas y tachado, con markdown-it-py)
  a un .docx con python-docx y los estilos de Word: Titulo 1 a 6, listas, citas,
  bloques de codigo, tablas, vinculos y lineas; x2t lo abre despues como
  cualquier .docx. Con la letra de Molino (Inter) y Courier New para el codigo
  (en Linux sale con Liberation Mono, de las mismas medidas);
* **al guardar**, del .docx que escribe x2t a Markdown, mirando esos estilos, la
  letra monoespaciada, la negrita, la cursiva y el tachado.

El Markdown viene de fuera: el HTML que lleve no se interpreta (solo su texto y
unas pocas etiquetas de formato), las imagenes no se cargan (van como un vinculo
con su texto alternativo, para volver a escribirlas igual al guardar) y los
vinculos solo conservan direcciones web, de correo o relativas.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO, Any

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor
from docx.oxml.table import CT_Tbl
from docx.table import Table, _Cell
from docx.text.hyperlink import Hyperlink
from docx.text.paragraph import Paragraph
from docx.text.run import Run
from lxml.etree import SubElement
from markdown_it import MarkdownIt
from markdown_it.token import Token

from .i18n import _

FONT = "Inter"
MONO = "Courier New"
CODE_BLOCK = "Code Block"
INLINE_CODE = "Inline Code"
IMAGE = "Markdown Image"
HYPERLINK = "Hyperlink"
MAX_CELLS = 100_000
MAX_COLUMNS = 63  # lo que admite Word
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")
_BULLETS = ("•", "◦", "▪")
_HEADING_STYLE = re.compile(r"^(?:heading|t[ií]tulo|encabezado)\s*([1-9])$", re.IGNORECASE)
_QUOTE_STYLES = {"quote", "intense quote", "cita", "cita destacada", "block text"}
_MONO_HINTS = ("mono", "courier", "consol", "code", "menlo", "monaco", "cascadia", "fira code", "source code")


class MarkdownError(ValueError):
    """El Markdown no se puede convertir (demasiado grande o con demasiadas celdas)."""


# ===================================================================== utilidades


def _clean(text: str) -> str:
    """Sin caracteres que no caben en un XML."""
    return _CONTROL.sub("", text)


_BREAKS = re.compile(r"(\t|\n)")


def _add_text(r: Any, text: str) -> None:
    """El texto en una ejecucion (``w:r``), con sus tabuladores y saltos de linea."""
    for part in _BREAKS.split(_clean(text)):
        if part == "\t":
            SubElement(r, qn("w:tab"))
        elif part == "\n":
            SubElement(r, qn("w:br"))
        elif part:
            t = SubElement(r, qn("w:t"))
            t.text = part
            t.set(qn("xml:space"), "preserve")


def _new_run(parent: Any, text: str = "", props: list[tuple[str, str | None]] | None = None) -> Any:
    """Una ejecucion al final de ``parent`` (un parrafo o un vinculo).

    Directamente en el XML y dentro de su padre: lo de python-docx (``add_run``,
    ``run.bold``...) recorre lo que ya hay en el parrafo cada vez, y cada elemento
    suelto (``OxmlElement``) trae sus espacios de nombres, que lxml concilia con
    los de los demas al meterlo. Con decenas de miles de tramos o de lineas,
    minutos (cuadratico); asi, lineal.
    """
    r = SubElement(parent, qn("w:r"))
    if props:
        rpr = SubElement(r, qn("w:rPr"))
        for tag, value in props:  # en el orden del esquema: rStyle, b, i, strike, u, vertAlign
            element = SubElement(rpr, qn(tag))
            if value is not None:
                element.set(qn("w:val"), value)
    _add_text(r, text)
    return r


def safe_url(url: str) -> str | None:
    """La direccion de un vinculo o una imagen, si es web, de correo o relativa (si no, None).

    Relativa de verdad: otro archivo junto al .md o un ancla. Nada que empiece
    por «/» (``//servidor/carpeta`` es una ruta de la red en Windows, y ``/C:/``
    una del equipo) ni que suba de carpeta (``..``).
    """
    url = _clean(url).strip()
    if not url or len(url) > 2000 or "\\" in url or any(c.isspace() for c in url):
        return None
    scheme = _SCHEME.match(url)
    if scheme is None:
        path = url.split("#", 1)[0]
        # «%2e%2e/» es «../» para un navegador.
        if url.startswith("/") or ".." in path or "%2e" in path.lower():
            return None
        return url
    return url if scheme.group(1).lower() in ("http", "https", "mailto") else None


def _set_font(element: Any, name: str) -> None:
    """La letra de un estilo o una ejecucion, para todos los alfabetos."""
    rpr = element.get_or_add_rPr()
    fonts = rpr.find(qn("w:rFonts"))
    if fonts is None:
        fonts = OxmlElement("w:rFonts")
        rpr.insert(0, fonts)
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        fonts.set(qn(attr), name)
    for attr in ("w:asciiTheme", "w:hAnsiTheme", "w:cstheme", "w:eastAsiaTheme"):
        fonts.attrib.pop(qn(attr), None)


def _shade(rpr_or_ppr: Any, fill: str) -> None:
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    rpr_or_ppr.append(shd)


def _border(ppr: Any, side: str, size: int, color: str, space: int) -> None:
    borders = ppr.find(qn("w:pBdr"))
    if borders is None:
        borders = OxmlElement("w:pBdr")
        ppr.append(borders)
    line = OxmlElement(f"w:{side}")
    line.set(qn("w:val"), "single")
    line.set(qn("w:sz"), str(size))
    line.set(qn("w:space"), str(space))
    line.set(qn("w:color"), color)
    borders.append(line)


# ============================================================ de Markdown a .docx


def _styles(doc: Any) -> None:
    """La letra de Molino y los estilos que usa un Markdown (titulos, codigo, citas, vinculos)."""
    styles = doc.styles
    normal = styles["Normal"]
    _set_font(normal.element, FONT)
    normal.font.size = Pt(11)
    normal.paragraph_format.space_after = Pt(8)
    normal.paragraph_format.line_spacing = 1.15
    sizes = (20, 16, 14, 12, 11, 11)
    for level, size in enumerate(sizes, start=1):
        style = styles[f"Heading {level}"]
        _set_font(style.element, FONT)
        style.font.size = Pt(size)
        style.font.bold = True
        style.font.italic = level == 6
        style.font.color.rgb = RGBColor(0x1F, 0x23, 0x28)
        style.paragraph_format.space_before = Pt(18 if level == 1 else 12)
        style.paragraph_format.space_after = Pt(6)
    # El borde y el fondo, antes que la sangria y el espaciado: van antes en el XML.
    quote = styles["Quote"]
    _border(quote.element.get_or_add_pPr(), "left", 18, "D0D7DE", 8)
    quote.font.italic = False
    quote.font.color.rgb = RGBColor(0x57, 0x60, 0x6A)
    quote.paragraph_format.left_indent = Pt(14)
    quote.paragraph_format.right_indent = Pt(0)
    code = styles.add_style(CODE_BLOCK, WD_STYLE_TYPE.PARAGRAPH)
    code.base_style = normal
    _shade(code.element.get_or_add_pPr(), "F6F8FA")
    _set_font(code.element, MONO)
    code.font.size = Pt(10)
    code.paragraph_format.line_spacing = 1.0
    code.paragraph_format.space_after = Pt(8)
    code.paragraph_format.left_indent = Pt(6)
    code.paragraph_format.right_indent = Pt(6)
    inline = styles.add_style(INLINE_CODE, WD_STYLE_TYPE.CHARACTER)
    _set_font(inline.element, MONO)
    inline.font.size = Pt(10)
    _shade(inline.element.get_or_add_rPr(), "EFF1F3")
    link = styles.add_style(HYPERLINK, WD_STYLE_TYPE.CHARACTER) if HYPERLINK not in [s.name for s in styles] else styles[HYPERLINK]
    link.font.color.rgb = RGBColor(0x09, 0x69, 0xDA)
    link.font.underline = True
    image = styles.add_style(IMAGE, WD_STYLE_TYPE.CHARACTER)
    image.font.italic = True
    image.font.color.rgb = RGBColor(0x09, 0x69, 0xDA)


class _Numbering:
    """Las listas: una definicion con viñetas, otra numerada, y una instancia por lista (cada una empieza en su numero)."""

    def __init__(self, doc: Any) -> None:
        self.root = doc.part.numbering_part.element
        used = [int(a.get(qn("w:abstractNumId"))) for a in self.root.findall(qn("w:abstractNum"))]
        base = max(used, default=-1) + 1
        self.abstract = {False: base, True: base + 1}
        for ordered in (False, True):
            self._define(self.abstract[ordered], ordered)
        # El numero de la siguiente lista (python-docx lo busca entre todas cada vez) y donde va.
        nums = [int(n.get(qn("w:numId")) or 0) for n in self.root.findall(qn("w:num"))]
        self.next_id = max(nums, default=0) + 1
        self.before = self.root.find(qn("w:numIdMacAtCleanup"))

    def _define(self, ident: int, ordered: bool) -> None:
        abstract = OxmlElement("w:abstractNum")
        abstract.set(qn("w:abstractNumId"), str(ident))
        kind = OxmlElement("w:multiLevelType")
        kind.set(qn("w:val"), "hybridMultilevel")
        abstract.append(kind)
        for level in range(9):
            lvl = OxmlElement("w:lvl")
            lvl.set(qn("w:ilvl"), str(level))
            for tag, value in (
                ("w:start", "1"),
                ("w:numFmt", "decimal" if ordered else "bullet"),
                ("w:lvlText", f"%{level + 1}." if ordered else _BULLETS[level % 3]),
                ("w:lvlJc", "left"),
            ):
                child = OxmlElement(tag)
                child.set(qn("w:val"), value)
                lvl.append(child)
            ppr = OxmlElement("w:pPr")
            ind = OxmlElement("w:ind")
            ind.set(qn("w:left"), str(360 * (level + 1) + 360))
            ind.set(qn("w:hanging"), "360")
            ppr.append(ind)
            lvl.append(ppr)
            abstract.append(lvl)
        first_num = self.root.find(qn("w:num"))
        if first_num is not None:
            first_num.addprevious(abstract)
        else:
            self.root.append(abstract)

    def new_list(self, ordered: bool, level: int, start: int) -> int:
        num_id = self.next_id
        self.next_id += 1
        num = OxmlElement("w:num")
        num.set(qn("w:numId"), str(num_id))
        ref = OxmlElement("w:abstractNumId")
        ref.set(qn("w:val"), str(self.abstract[ordered]))
        num.append(ref)
        if self.before is not None:
            self.before.addprevious(num)
        else:
            self.root.append(num)
        override = OxmlElement("w:lvlOverride")
        override.set(qn("w:ilvl"), str(level))
        start_at = OxmlElement("w:startOverride")
        start_at.set(qn("w:val"), str(max(0, min(start, 999_999))))
        override.append(start_at)
        num.append(override)
        return num_id


class _HtmlText(HTMLParser):
    """El texto de un trozo de HTML (sin scripts ni estilos); <br> y los bloques, saltos de linea."""

    BREAKS = frozenset({"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in ("script", "style", "template"):
            self.skip += 1
        elif tag in self.BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "template"):
            self.skip = max(0, self.skip - 1)
        elif tag in self.BREAKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.parts.append(data)


def html_text(fragment: str) -> str:
    parser = _HtmlText()
    parser.feed(fragment)
    parser.close()
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in "".join(parser.parts).split("\n")]
    return "\n".join(line for line in lines if line)


# Etiquetas de HTML dentro del texto que se entienden como formato.
_INLINE_TAGS = {
    "b": "bold", "strong": "bold", "i": "italic", "em": "italic", "s": "strike", "del": "strike", "strike": "strike",
    "u": "underline", "ins": "underline", "code": "code", "kbd": "code", "tt": "code", "sub": "sub", "sup": "sup",
}
# Una etiqueta sencilla. En tiempo lineal: ``[^>]*`` no puede solaparse con lo que
# sigue (con un ``\s*`` detras, una etiqueta con miles de espacios tardaba horas).
_TAG = re.compile(r"^<\s*(/)?\s*([A-Za-z][A-Za-z0-9]*)(?:\s[^>]*)?>$", re.DOTALL)
# Lo que en el destino de un vinculo de Markdown lo cerraria o cambiaria.
# Tambien «&»: un lector de Markdown descodifica las entidades del destino
# (``jav&#97;script:`` seria ``javascript:``).
_DEST_CHARS = re.compile(r"[()<>\[\]\"\\ &]")


class _Inline:
    """Escribe el contenido de una linea de Markdown (sus tokens) en un parrafo."""

    def __init__(
        self, paragraph: Paragraph, ids: dict[str, str], links: dict[str, str], check_cancel: Callable[[], None] | None = None
    ) -> None:
        self.p = paragraph
        self.ids = ids
        self.links = links  # direccion -> rId, de todo el documento
        self.target = paragraph._p
        self.fmt: dict[str, int] = {}
        self.check_cancel = check_cancel

    def _on(self, key: str) -> bool:
        return self.fmt.get(key, 0) > 0

    def _toggle(self, key: str, on: bool) -> None:
        self.fmt[key] = max(0, self.fmt.get(key, 0) + (1 if on else -1))

    def _run(self, text: str = "", *, style: str | None = None) -> Run:
        if style is None:
            style = INLINE_CODE if self._on("code") else HYPERLINK if self._on("link") else None
        props: list[tuple[str, str | None]] = [("w:rStyle", self.ids[style])] if style is not None else []
        for key, tag in (("bold", "w:b"), ("italic", "w:i"), ("strike", "w:strike")):
            if self._on(key):
                props.append((tag, None))
        if self._on("underline"):
            props.append(("w:u", "single"))
        if self._on("sub") or self._on("sup"):
            props.append(("w:vertAlign", "superscript" if self._on("sup") else "subscript"))
        return Run(_new_run(self.target, text, props), self.p)

    def _link_open(self, url: str | None) -> None:
        if url is not None and self.target is self.p._p:
            # Cada direccion, una relacion: buscada aqui (``relate_to`` las recorre
            # todas cada vez y miles de vinculos tardaban minutos).
            rid = self.links.get(url)
            if rid is None:
                rid = f"rIdLink{len(self.links) + 1}"
                self.p.part.rels.add_relationship(RT.HYPERLINK, url, rid, is_external=True)
                self.links[url] = rid
            link = OxmlElement("w:hyperlink")
            link.set(qn("r:id"), rid)
            self.p._p.append(link)
            self.target = link
            self._toggle("link", True)

    def _link_close(self) -> None:
        if self.target is not self.p._p:
            self.target = self.p._p
            self._toggle("link", False)

    def write(self, tokens: list[Token]) -> None:
        for n, token in enumerate(tokens):
            # Un parrafo enorme tambien se puede cancelar.
            if self.check_cancel is not None and n % 2000 == 1999:
                self.check_cancel()
            kind = token.type
            if self._on("hidden") and kind != "html_inline":
                continue  # el texto de un <script> o <style> suelto
            if kind == "text":
                self._run(token.content)
            elif kind == "softbreak":
                self._run(" ")
            elif kind == "hardbreak":
                self._run().add_break()
            elif kind == "code_inline":
                self._toggle("code", True)
                self._run(token.content)
                self._toggle("code", False)
            elif kind in ("strong_open", "strong_close"):
                self._toggle("bold", kind.endswith("open"))
            elif kind in ("em_open", "em_close"):
                self._toggle("italic", kind.endswith("open"))
            elif kind in ("s_open", "s_close"):
                self._toggle("strike", kind.endswith("open"))
            elif kind == "link_open":
                self._link_open(safe_url(str(token.attrGet("href") or "")))
            elif kind == "link_close":
                self._link_close()
            elif kind == "image":
                self._image(token)
            elif kind == "html_inline":
                self._html(token.content)

    def _image(self, token: Token) -> None:
        """Una imagen: no se carga; su texto alternativo, como vinculo a su direccion (vuelve a ser imagen al guardar)."""
        alt = "".join(child.content for child in (token.children or []) if child.type in ("text", "code_inline")).strip()
        url = safe_url(str(token.attrGet("src") or ""))
        label = alt or (Path(url).name if url else "") or _("imagen")
        if url is not None and self.target is self.p._p:
            self._link_open(url)
            self._run(label, style=IMAGE)
            self._link_close()
        else:
            self._run(f"[{label}]", style=IMAGE)

    def _html(self, content: str) -> None:
        tag = content.strip()
        match = _TAG.match(tag)
        if match is None:
            return  # comentarios y lo que no es una etiqueta sencilla: fuera
        closing, name = bool(match.group(1)), match.group(2).lower()
        selfclosing = tag.endswith("/>")
        if name in ("script", "style", "template") and not selfclosing:
            self._toggle("hidden", not closing)
        elif self._on("hidden"):
            return
        elif name == "br":
            self._run().add_break()
        elif name in _INLINE_TAGS and not selfclosing:
            self._toggle(_INLINE_TAGS[name], not closing)


def _task(children: list[Token]) -> None:
    """Una lista de tareas (``- [ ] algo``, ``- [x] hecho``): la casilla, como ☐ o ☑ (vuelve a ser casilla al guardar)."""
    if children and children[0].type == "text":
        match = re.match(r"^\[([ xX])\]\s", children[0].content)
        if match:
            box = "☐" if match.group(1) == " " else "☑"
            children[0].content = f"{box} {children[0].content[match.end():]}"


class _Builder:
    def __init__(self, doc: Any, width: int, check_cancel: Callable[[], None] | None = None) -> None:
        self.doc = doc
        self.body = doc.element.body
        self.width = width
        self.check_cancel = check_cancel
        # Los estilos por su identificador: lo de python-docx (por nombre) los busca todos cada vez.
        self.ids = {style.name: style.style_id for style in doc.styles}
        self.links: dict[str, str] = {}
        self.numbering = _Numbering(doc)
        self.lists: list[dict[str, Any]] = []  # las listas abiertas, de fuera hacia dentro
        self.quote = 0
        self.cells = 0

    def _new(self, style: str | None = None) -> Paragraph:
        """Un parrafo al final (el cuerpo va sin su seccion mientras se escribe: markdown_to_docx)."""
        p = OxmlElement("w:p")
        self.body.append(p)
        if style is not None:
            p.get_or_add_pPr().style = self.ids[style]
        return Paragraph(p, self.doc._body)

    def _inline(self, paragraph: Paragraph, children: list[Token]) -> None:
        _Inline(paragraph, self.ids, self.links, self.check_cancel).write(children)

    def _paragraph(self, style: str | None = None) -> Paragraph:
        paragraph = self._new(style)
        if self.lists:
            item = self.lists[-1]
            level = min(len(self.lists) - 1, 8)
            if item["first"] and style in (None, "List Paragraph"):
                ppr = paragraph._p.get_or_add_pPr()
                ppr.style = self.ids["List Paragraph"]
                numpr = ppr.get_or_add_numPr()
                numpr.get_or_add_ilvl().val = level
                numpr.get_or_add_numId().val = item["num"]
                item["first"] = False
            else:
                paragraph.paragraph_format.left_indent = Pt(18 * (level + 1) + 18)
        elif self.quote and style is None:
            paragraph._p.get_or_add_pPr().style = self.ids["Quote"]
        return paragraph

    def build(self, tokens: list[Token]) -> None:
        i = 0
        while i < len(tokens):
            # Un Markdown grande tarda: entre bloque y bloque se puede cancelar.
            if self.check_cancel is not None and i % 500 == 0:
                self.check_cancel()
            token = tokens[i]
            kind = token.type
            if kind == "heading_open":
                level = int(token.tag[1])
                self._inline(self._new(f"Heading {level}"), tokens[i + 1].children or [])
                i += 3
                continue
            if kind == "paragraph_open":
                children = tokens[i + 1].children or []
                if self.lists and self.lists[-1]["first"]:
                    _task(children)
                self._inline(self._paragraph(), children)
                i += 3
                continue
            if kind in ("bullet_list_open", "ordered_list_open"):
                ordered = kind == "ordered_list_open"
                start = int(token.attrGet("start") or 1) if ordered else 1
                level = min(len(self.lists), 8)
                self.lists.append({"num": self.numbering.new_list(ordered, level, start), "first": False})
            elif kind in ("bullet_list_close", "ordered_list_close"):
                self.lists.pop()
            elif kind == "list_item_open":
                if self.lists:
                    self.lists[-1]["first"] = True
            elif kind == "blockquote_open":
                self.quote += 1
            elif kind == "blockquote_close":
                self.quote = max(0, self.quote - 1)
            elif kind in ("fence", "code_block"):
                self._code(token.content)
            elif kind == "hr":
                ppr = self._paragraph()._p.get_or_add_pPr()
                ppr.style = None
                _border(ppr, "bottom", 6, "D0D7DE", 1)
            elif kind == "html_block":
                text = html_text(token.content)
                if text:
                    _new_run(self._paragraph()._p, text)  # los saltos de linea, como saltos
            elif kind == "table_open":
                end = next(j for j in range(i, len(tokens)) if tokens[j].type == "table_close")
                self._table(tokens[i:end])
                i = end
            i += 1

    def _code(self, content: str) -> None:
        paragraph = self._paragraph(CODE_BLOCK)
        if self.lists:
            # Dentro de una lista: con la sangria de su elemento, sin viñeta.
            paragraph.paragraph_format.left_indent = Pt(18 * min(len(self.lists), 9) + 18)
        # Una sola ejecucion, con un salto en cada linea (y los tabuladores, como tabuladores).
        _new_run(paragraph._p, content[:-1] if content.endswith("\n") else content)

    def _table(self, tokens: list[Token]) -> None:
        rows: list[list[tuple[list[Token], str | None]]] = []
        for n, token in enumerate(tokens):
            if token.type == "tr_open":
                rows.append([])
            elif token.type in ("th_open", "td_open") and rows:
                style = str(token.attrGet("style") or "")
                align = re.search(r"text-align:\s*(left|center|right)", style)
                inline = tokens[n + 1] if n + 1 < len(tokens) and tokens[n + 1].type == "inline" else None
                rows[-1].append((inline.children or [] if inline else [], align.group(1) if align else None))
        if not rows:
            return
        columns = min(max(len(r) for r in rows), MAX_COLUMNS)
        self.cells += len(rows) * columns
        if self.cells > MAX_CELLS:
            raise MarkdownError(_("El documento tiene demasiadas tablas."))
        tbl = CT_Tbl.new_tbl(len(rows), columns, self.width)
        self.body.append(tbl)
        tbl.tblPr.style = self.ids["Table Grid"]
        table = Table(tbl, self.doc._body)
        # Celda a celda por el XML: table.cell() vuelve a recorrer la tabla entera cada vez.
        for r, (row, tr) in enumerate(zip(rows, tbl.tr_lst)):
            for c, tc in enumerate(tr.tc_lst):
                cell = _Cell(tc, table)
                paragraph = cell.paragraphs[0]
                paragraph.paragraph_format.space_after = Pt(0)
                if c < len(row):
                    children, align = row[c]
                    self._inline(paragraph, children)
                    if align is not None:
                        paragraph.alignment = {"left": WD_ALIGN_PARAGRAPH.LEFT, "center": WD_ALIGN_PARAGRAPH.CENTER, "right": WD_ALIGN_PARAGRAPH.RIGHT}[align]
                if r == 0:
                    for run in paragraph.runs:
                        run.bold = True
                    _shade(tc.get_or_add_tcPr(), "F6F8FA")
        # Un parrafo vacio despues: dos tablas seguidas no se juntan en una.
        self._new()


def _front_matter(text: str) -> str:
    """Los metadatos del principio (``---`` ... ``---``), como un bloque de codigo: si no, saldrian como una linea y un titulo."""
    if not text.startswith("---\n"):
        return text
    end = text.find("\n---\n", 4)
    if end < 0 or text.count("\n", 0, end) > 200:
        return text
    body = text[4:end]
    fence = "~~~~" if "~~~" in body else "~~~"
    return f"{fence}yaml\n{body}\n{fence}\n{text[end + 5:]}"


def markdown_to_docx(text: str, dest: Path | IO[bytes], check_cancel: Callable[[], None] | None = None) -> None:
    """Escribe en ``dest`` (un archivo o en memoria) el .docx de un Markdown (ver el principio del modulo)."""
    text = _front_matter(text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff"))
    parser = MarkdownIt("commonmark", {"html": True, "maxNesting": 20}).enable(["table", "strikethrough"])
    doc = Document()
    body = doc.element.body
    width = doc._block_width
    # El cuerpo, vacio y sin su seccion mientras se escribe (cada parrafo va al final); la seccion, despues.
    section = body.find(qn("w:sectPr"))
    for child in list(body):
        body.remove(child)
    _styles(doc)
    builder = _Builder(doc, width, check_cancel)
    builder.build(parser.parse(text))
    if len(body) == 0:
        builder._new()
    if section is not None:
        body.append(section)
    doc.core_properties.title = ""
    doc.save(str(dest) if isinstance(dest, Path) else dest)


# ============================================================ de .docx a Markdown


def _escape(text: str) -> str:
    text = re.sub(r"([\\`*\[\]<>])", r"\\\1", text)
    text = re.sub(r"(?<![A-Za-z0-9])_|_(?![A-Za-z0-9])", r"\\_", text)
    text = text.replace("~~", r"\~\~")
    return re.sub(r"&(?=#?[A-Za-z0-9]+;)", r"\\&", text)


def _escape_start(line: str) -> str:
    """Que el principio de una linea no se lea como titulo, cita, lista o tabla."""
    if re.match(r"^(#{1,6}(\s|$)|>|[-+=|]|\s*(```|~~~))", line):
        return "\\" + line
    return re.sub(r"^(\d{1,9})([.)])(\s|$)", r"\1\\\2\3", line)


def _is_mono(name: str | None) -> bool:
    return bool(name) and any(hint in name.lower() for hint in _MONO_HINTS)


# python-docx saca el texto de un tramo, los tramos y vinculos de un parrafo y los
# parrafos y tablas del cuerpo con uniones XPath («w:br | w:t | ...»), y libxml2
# tarda el cuadrado en juntarlas: un parrafo con decenas de miles de saltos de
# linea eran minutos. Aqui se recorren los hijos, con el mismo resultado.
_W_P, _W_TBL, _W_R, _W_HYPERLINK = qn("w:p"), qn("w:tbl"), qn("w:r"), qn("w:hyperlink")
_W_T, _W_BR, _W_TYPE = qn("w:t"), qn("w:br"), qn("w:type")
_RUN_CHARS = {qn("w:tab"): "\t", qn("w:ptab"): "\t", qn("w:cr"): "\n", qn("w:noBreakHyphen"): "-"}


def _run_text(r: Any) -> str:
    """El texto de un ``w:r``, como ``Run.text`` (un salto de pagina o de columna no cuenta)."""
    parts: list[str] = []
    for child in r.iterchildren():
        tag = child.tag
        if tag == _W_T:
            parts.append(child.text or "")
        elif tag == _W_BR:
            if child.get(_W_TYPE, "textWrapping") == "textWrapping":
                parts.append("\n")
        else:
            parts.append(_RUN_CHARS.get(tag, ""))
    return "".join(parts)


def _paragraph_text(p: Any) -> str:
    """El texto de un ``w:p``, como ``Paragraph.text`` (sus tramos y los de sus vinculos)."""
    parts: list[str] = []
    for child in p.iterchildren():
        if child.tag == _W_R:
            parts.append(_run_text(child))
        elif child.tag == _W_HYPERLINK:
            parts.extend(_run_text(r) for r in child.iterchildren(_W_R))
    return "".join(parts)


def _paragraph_items(paragraph: Paragraph) -> Iterator[Run | Hyperlink]:
    """Los tramos y vinculos de un parrafo, en orden, como ``Paragraph.iter_inner_content``."""
    for child in paragraph._p.iterchildren():
        if child.tag == _W_R:
            yield Run(child, paragraph)
        elif child.tag == _W_HYPERLINK:
            yield Hyperlink(child, paragraph)


def _body_blocks(doc: Any) -> Iterator[Paragraph | Table]:
    """Los parrafos y tablas del cuerpo, en orden, como ``Document.iter_inner_content``."""
    body = doc._body
    for child in body._element.iterchildren():
        if child.tag == _W_P:
            yield Paragraph(child, body)
        elif child.tag == _W_TBL:
            yield Table(child, body)


class _Docx:
    """Lo que hace falta del .docx para pasarlo a Markdown: las listas y los estilos, resueltos una vez.

    python-docx busca cada estilo (y su base, y el de por defecto) entre todos cada
    vez que se le pregunta; con un documento largo, eso es lo que mas tarda.
    """

    def __init__(self, doc: Any) -> None:
        self.doc = doc
        self.by_id: dict[str, Any] = {}
        for style in doc.styles:
            if style.style_id:
                self.by_id.setdefault(style.style_id, style)
        self.default = {kind: doc.styles.default(kind) for kind in (WD_STYLE_TYPE.PARAGRAPH, WD_STYLE_TYPE.CHARACTER)}
        self.chains: dict[tuple[str | None, Any], list[Any]] = {}
        self.run_styles: dict[str | None, dict[str, Any]] = {}
        self.formats: dict[tuple[int, int], tuple[str, int]] = {}
        try:
            root = doc.part.numbering_part.element
        except (KeyError, NotImplementedError):
            root = None
        if root is not None:
            abstracts: dict[str, dict[int, tuple[str, int]]] = {}
            for abstract in root.findall(qn("w:abstractNum")):
                levels: dict[int, tuple[str, int]] = {}
                for lvl in abstract.findall(qn("w:lvl")):
                    fmt = lvl.find(qn("w:numFmt"))
                    start = lvl.find(qn("w:start"))
                    try:
                        levels[int(lvl.get(qn("w:ilvl")) or 0)] = (
                            fmt.get(qn("w:val")) if fmt is not None else "decimal",
                            int(start.get(qn("w:val"))) if start is not None else 1,
                        )
                    except (TypeError, ValueError):
                        continue
                abstracts[abstract.get(qn("w:abstractNumId")) or ""] = levels
            for num in root.findall(qn("w:num")):
                ref = num.find(qn("w:abstractNumId"))
                if ref is None:
                    continue
                try:
                    num_id = int(num.get(qn("w:numId")) or -1)
                except ValueError:
                    continue
                levels = dict(abstracts.get(ref.get(qn("w:val")) or "", {}))
                for override in num.findall(qn("w:lvlOverride")):
                    start = override.find(qn("w:startOverride"))
                    try:
                        level = int(override.get(qn("w:ilvl")) or 0)
                        if start is not None and level in levels:
                            levels[level] = (levels[level][0], int(start.get(qn("w:val"))))
                    except (TypeError, ValueError):
                        continue
                for level, value in levels.items():
                    self.formats[(num_id, level)] = value

    def chain(self, style_id: str | None, kind: Any) -> list[Any]:
        """El estilo (o el de por defecto) y los suyos de base, de dentro hacia fuera."""
        key = (style_id, kind)
        found = self.chains.get(key)
        if found is None:
            style = self.by_id.get(style_id) if style_id else None
            if style is None or style.type != kind:
                style = self.default[kind]
            found = []
            seen: set[str] = set()
            while style is not None and len(found) < 20 and style.style_id not in seen:
                seen.add(style.style_id)
                found.append(style)
                based = style.element.basedOn_val
                style = self.by_id.get(based) if based else None
            self.chains[key] = found
        return found

    def paragraph_styles(self, paragraph: Paragraph) -> list[Any]:
        ppr = paragraph._p.pPr
        return self.chain(ppr.style if ppr is not None else None, WD_STYLE_TYPE.PARAGRAPH)

    def names(self, paragraph: Paragraph) -> list[str]:
        return [s.name or "" for s in self.paragraph_styles(paragraph)]

    def numbering(self, paragraph: Paragraph) -> tuple[int, int] | None:
        """(lista, nivel) de un parrafo numerado o con viñeta, propio o de su estilo."""
        candidates = [paragraph._p.pPr] + [s.element.pPr for s in self.paragraph_styles(paragraph)]
        for ppr in candidates:
            numpr = ppr.numPr if ppr is not None else None
            if numpr is None:
                continue
            num_id = numpr.numId.val if numpr.numId is not None else None
            level = numpr.ilvl.val if numpr.ilvl is not None else 0
            if num_id is None or num_id == 0:
                return None
            return int(num_id), min(int(level or 0), 8)
        return None

    def _run_style(self, style_id: str | None) -> dict[str, Any]:
        info = self.run_styles.get(style_id)
        if info is None:
            chain = self.chain(style_id, WD_STYLE_TYPE.CHARACTER)
            info = {"names": {s.name or "" for s in chain}, "mono": any(_is_mono(s.font.name) for s in chain)}
            for attr in ("bold", "italic", "strike", "double_strike"):
                info[attr] = next((bool(v) for v in (getattr(s.font, attr) for s in chain) if v is not None), False)
            self.run_styles[style_id] = info
        return info

    def run_flags(self, run: Run) -> dict[str, bool]:
        rpr = run._r.rPr
        info = self._run_style(rpr.style if rpr is not None else None)
        font = run.font

        def value(attr: str) -> bool:
            own = getattr(font, attr)
            return bool(info[attr]) if own is None else bool(own)

        names = info["names"]
        code = INLINE_CODE in names or "HTML Code" in names or info["mono"] or _is_mono(font.name)
        return {
            "code": code,
            "bold": value("bold") and not code,
            "italic": value("italic") and IMAGE not in names,
            "strike": value("strike") or value("double_strike"),
            "image": IMAGE in names,
            "inline": INLINE_CODE in names,
        }


def _wrap(text: str, flags: dict[str, bool]) -> str:
    if not text:
        return ""
    if flags["code"]:
        ticks = "`" * (max((len(m) for m in re.findall(r"`+", text)), default=0) + 1)
        pad = " " if text.startswith("`") or text.endswith("`") else ""
        return f"{ticks}{pad}{text}{pad}{ticks}"
    lead = text[: len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()):]
    core = _escape(text.strip())
    if not core:
        return text
    if flags["strike"]:
        core = f"~~{core}~~"
    if flags["italic"]:
        core = f"*{core}*"
    if flags["bold"]:
        core = f"**{core}**"
    return f"{lead}{core}{trail}"


def _segments(runs: list[Run], info: _Docx) -> str:
    """Las ejecuciones con el mismo formato, juntas (x2t las parte mucho), y con sus marcas."""
    out: list[str] = []
    current: dict[str, bool] | None = None
    buffer = ""
    for run in runs:
        flags = info.run_flags(run)
        text = _run_text(run._r)
        for n, piece in enumerate(text.split("\n")):
            if n:
                out.append(_wrap(buffer, current or flags))
                out.append("  \n")
                buffer = ""
            if current is not None and flags != current:
                out.append(_wrap(buffer, current))
                buffer = ""
            current = flags
            buffer += piece.replace("\t", "    ")
    if current is not None:
        out.append(_wrap(buffer, current))
    return "".join(out)


def _inline(paragraph: Paragraph, info: _Docx) -> str:
    parts: list[str] = []
    runs: list[Run] = []
    for item in _paragraph_items(paragraph):
        if isinstance(item, Run):
            runs.append(item)
            continue
        if runs:
            parts.append(_segments(runs, info))
            runs = []
        if isinstance(item, Hyperlink):
            url = safe_url(item.address) if item.address else None
            if item.fragment and not item.address:
                url = safe_url(f"#{item.fragment}")
            inner_runs = list(item.runs)
            if url is None:
                parts.append(_segments(inner_runs, info))
                continue
            # Lo que cerraria o cambiaria el destino, codificado: una direccion con
            # «)» o «>» no puede colar otro vinculo (javascript:...) detras.
            target = _DEST_CHARS.sub(lambda m: f"%{ord(m.group()):02X}", url)
            texts = [_run_text(r._r) for r in inner_runs]
            if inner_runs and all(info.run_flags(r)["image"] for r, t in zip(inner_runs, texts) if t.strip()):
                alt = "".join(texts).strip()
                parts.append(f"![{_escape(alt)}]({target})")
            else:
                label = _segments(inner_runs, info) or _escape(url)
                parts.append(f"[{label}]({target})")
    if runs:
        parts.append(_segments(runs, info))
    return "".join(parts).strip(" ")


def _heading_level(paragraph: Paragraph, info: _Docx) -> int | None:
    for name in info.names(paragraph):
        if name.lower() == "title":
            return 1
        if name.lower() == "subtitle":
            return 2
        match = _HEADING_STYLE.match(name)
        if match:
            return min(int(match.group(1)), 6)
    ppr = paragraph._p.pPr
    outline = ppr.find(qn("w:outlineLvl")) if ppr is not None else None
    if outline is not None:
        try:
            level = int(outline.get(qn("w:val")))
        except (TypeError, ValueError):
            return None
        return level + 1 if 0 <= level < 6 else None
    return None


def _is_code(paragraph: Paragraph, info: _Docx) -> bool:
    names = info.names(paragraph)
    if CODE_BLOCK in names or "HTML Preformatted" in names:
        return True
    # Todo en letra monoespaciada puesta a mano (no con el estilo del codigo dentro del texto, que es `asi`).
    flags = [info.run_flags(r) for r in paragraph.runs if _run_text(r._r).strip()]
    return bool(flags) and all(f["code"] and not f["inline"] for f in flags)


def _is_quote(paragraph: Paragraph, info: _Docx) -> bool:
    return any(name.lower() in _QUOTE_STYLES for name in info.names(paragraph))


def _is_rule(paragraph: Paragraph) -> bool:
    if _paragraph_text(paragraph._p).strip():
        return False
    ppr = paragraph._p.pPr
    borders = ppr.find(qn("w:pBdr")) if ppr is not None else None
    return borders is not None and borders.find(qn("w:bottom")) is not None


def _table(table: Table, info: _Docx) -> str:
    rows: list[list[str]] = []
    aligns: list[str] = []
    trs = table._tbl.tr_lst
    # Celda a celda por el XML: table.rows y row.cells vuelven a recorrer la tabla entera cada vez.
    for r, tr in enumerate(trs):
        cells: list[str] = []
        for tc in tr.tc_lst:
            cell = _Cell(tc, table)
            paragraphs = cell.paragraphs
            texts = [_inline(p, info) for p in paragraphs]
            text = "<br>".join(t for t in texts if t).replace("|", r"\|").replace("\n", " ")
            if r == 0 and text.startswith("**") and text.endswith("**") and text.count("**") == 2:
                text = text[2:-2]  # la cabecera ya se ve en negrita
            cells.append(text)
            if r == 1 or (r == 0 and len(trs) == 1):
                alignment = paragraphs[0].alignment if paragraphs else None
                aligns.append({WD_ALIGN_PARAGRAPH.RIGHT: "---:", WD_ALIGN_PARAGRAPH.CENTER: ":---:"}.get(alignment, "---"))
        rows.append(cells)
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    aligns = (aligns + ["---"] * width)[:width]
    lines = []
    for n, row in enumerate(rows):
        row = row + [""] * (width - len(row))
        lines.append("| " + " | ".join(row) + " |")
        if n == 0:
            lines.append("| " + " | ".join(aligns) + " |")
    return "\n".join(lines)


def _fence(lines: list[str]) -> str:
    body = "\n".join(lines)
    longest = max((len(m) for m in re.findall(r"`{3,}", body)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}\n{body}\n{ticks}"


def docx_to_markdown(path: Path) -> str:
    """El Markdown de un .docx (el que escribe x2t al guardar)."""
    doc = Document(str(path))
    info = _Docx(doc)
    blocks: list[tuple[str, str, int]] = []  # (tipo, texto, lista) de cada bloque
    code: list[str] = []
    counters: dict[int, dict[int, int]] = {}  # de cada lista, el numero de cada nivel
    widths: dict[int, int] = {}

    def flush_code() -> None:
        if code:
            blocks.append(("code", _fence(code), 0))
            code.clear()

    for block in _body_blocks(doc):
        if isinstance(block, Table):
            flush_code()
            text = _table(block, info)
            if text:
                blocks.append(("table", text, 0))
            continue
        paragraph = block
        if _is_code(paragraph, info):
            code.append(_paragraph_text(paragraph._p).replace("\t", "    "))
            continue
        flush_code()
        level = _heading_level(paragraph, info)
        if level is not None:
            text = _inline(paragraph, info).replace("  \n", " ")
            if text:
                blocks.append(("heading", "#" * level + " " + text, 0))
            continue
        if _is_rule(paragraph):
            blocks.append(("rule", "---", 0))
            continue
        numbering = info.numbering(paragraph)
        text = _inline(paragraph, info)
        if numbering is not None:
            num_id, ilvl = numbering
            fmt, start = info.formats.get((num_id, ilvl), ("bullet", 1))
            if fmt != "none":
                levels = counters.setdefault(num_id, {})
                for deeper in [n for n in levels if n > ilvl]:  # nueve niveles como mucho
                    del levels[deeper]
                if fmt == "bullet":
                    marker = "-"
                else:
                    levels[ilvl] = levels.get(ilvl, start - 1) + 1
                    marker = f"{levels[ilvl]}."
                widths[ilvl] = len(marker) + 1
                indent = " " * sum(widths.get(n, 2) for n in range(ilvl))
                body = text.replace("\n", "\n" + indent + " " * (len(marker) + 1))
                if body.startswith(("☐ ", "☑ ")):
                    body = ("[ ] " if body[0] == "☐" else "[x] ") + body[2:]
                blocks.append(("item", f"{indent}{marker} {body}" if body else f"{indent}{marker}", num_id))
                continue
        if not text:
            blocks.append(("blank", "", 0))
            continue
        lines = [_escape_start(line) if n == 0 or not line.startswith(" ") else line for n, line in enumerate(text.split("\n"))]
        text = "\n".join(lines)
        if _is_quote(paragraph, info):
            blocks.append(("quote", "\n".join("> " + line if line else ">" for line in text.split("\n")), 0))
        else:
            blocks.append(("text", text, 0))
    flush_code()

    out: list[str] = []
    previous, previous_list = "", 0
    for kind, text, list_id in blocks:
        if kind == "blank":
            previous = "blank"
            continue
        if out:
            # Los elementos de una misma lista, juntos (los de dentro, con su sangria); otra lista, aparte.
            if kind == "item" and previous == "item" and (list_id == previous_list or text.startswith(" ")):
                out.append("\n")
            elif kind == "quote" and previous == "quote":
                out.append("\n>\n")
            else:
                out.append("\n\n")
        out.append(text)
        previous = kind
        if kind == "item" and not text.startswith(" "):
            previous_list = list_id
    return ("".join(out).rstrip() + "\n") if out else ""
