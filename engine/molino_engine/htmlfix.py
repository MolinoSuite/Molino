"""Una pagina web de fuera, lista para que Documentos la abra con x2t.

La pagina es un dato no fiable: aqui se lee como texto y se vuelve a escribir
con lo justo para verla como documento, con listas blancas.

* **Solo etiquetas y atributos conocidos** (los de un documento: texto, listas,
  tablas, vinculos, imagenes). De las demas se queda el texto; de las que no son
  texto (scripts, marcos, objetos, SVG, formularios de texto...), nada. El texto
  se escribe siempre escapado y las entidades, descodificadas y escapadas otra
  vez: nada de lo que el lector de x2t (gumbo, HTML5) entienda distinto que este.
* **Nada que se pida fuera:** los vinculos solo web, correo o dentro de la
  pagina; las imagenes solo si van dentro (``data:image/...``; las demas, por su
  texto alternativo; ``<image>`` es ``<img>`` en HTML5) y en los estilos, ningun
  ``url(...)``, ``image-set(...)`` ni ``@import``. x2t corre sin red y sin los
  archivos del usuario, pero asi tampoco lo intenta (ni con una ruta del
  equipo, ``file:``, o de la red, ``\\\\servidor``).
* **Lo que x2t pierde:** el texto de ``<code>`` y ``<del>`` (en la 10.0) se
  quedaba fuera del documento; van como un ``<span>`` con letra monoespaciada y
  como ``<s>``.
* **Codificacion:** la de su marca, la de su ``<meta>`` o, si no, UTF-8 o
  Windows-1252; se escribe en UTF-8 con su ``<meta>``.

Todo en tiempo lineal: una pagina hecha para que el analisis tarde horas no
deja al motor parado.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from html.parser import HTMLParser

# Etiquetas que se quedan (con sus atributos de la lista de abajo).
_KEEP = frozenset({
    "html", "head", "body", "style",
    "p", "div", "span", "br", "hr", "wbr", "center", "font", "nobr",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "b", "strong", "i", "em", "u", "s", "strike", "sub", "sup", "small", "big", "mark",
    "pre", "kbd", "samp", "tt", "var", "cite", "q", "blockquote", "abbr", "dfn", "address", "time",
    "ul", "ol", "li", "dl", "dt", "dd",
    "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption", "colgroup", "col",
    "a", "img",
    "section", "article", "header", "footer", "nav", "main", "aside", "figure", "figcaption",
    "details", "summary", "label",
})
# Etiquetas que se quitan con todo su contenido: no es texto del documento, o
# su contenido el lector lo leeria como texto en crudo (RCDATA/RAWTEXT).
_DROP_WITH_CONTENT = frozenset({
    "script", "iframe", "object", "frameset", "template", "svg", "math", "title",
    "textarea", "xmp", "plaintext", "noembed", "noframes", "noscript", "select",
})
# Las que no tienen contenido ni etiqueta de cierre.
_VOID = frozenset({"br", "hr", "wbr", "img", "col"})
# Otros nombres de las mismas (HTML5 lee <image> como <img>).
_ALIASES = {"image": "img"}
# Lo que x2t pierde, por lo que se ve igual.
_RENAME = {"code": "span", "del": "s", "ins": "u"}
# Atributos que se quedan; los de direcciones se comprueban aparte.
_ATTRS = frozenset({
    "id", "class", "title", "lang", "dir", "style", "align", "valign", "width", "height",
    "colspan", "rowspan", "border", "cellpadding", "cellspacing", "bgcolor", "color", "face",
    "size", "start", "reversed", "type", "value", "span", "scope", "nowrap", "alt", "name", "datetime",
    "href", "src",
})
# Courier New: en Linux la sustituye Liberation Mono, de las mismas medidas (src/shared/metricFonts.ts).
_MONO = "font-family:'Courier New',monospace"
# En los estilos: lo que pide algo de fuera se deja sin efecto (none(...) no es nada en CSS).
_CSS_FETCH = re.compile(r"(?:url|image-set|-webkit-image-set|image|cross-fade|element)\s*\(", re.IGNORECASE)
_IMPORT = re.compile(r"@import[^;{}]*;?", re.IGNORECASE)
_META_CHARSET = re.compile(rb"<meta[^>]+charset\s*=\s*['\"]?([A-Za-z0-9_.:-]{1,40})", re.IGNORECASE)
_DATA_IMAGE = re.compile(r"^\s*data:image/(png|jpe?g|gif|bmp|webp);base64,[A-Za-z0-9+/=\s]+$", re.IGNORECASE)
_WEB_LINK = re.compile(r"^\s*(https?:|mailto:|#)", re.IGNORECASE)
# Caracteres de control que no son texto (se quedan el tabulador y los saltos de linea).
_CONTROL = {code: None for code in (*range(0, 9), 11, *range(14, 32), 127)}
MAX_DEPTH_SKIP = 10_000
_FEED = 4 * 1024**2  # caracteres por parte


def decode(data: bytes) -> str:
    """El texto de la pagina: por su marca, por su ``<meta charset>`` o UTF-8 y, si no vale, Windows-1252."""
    for mark, codec in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(mark):
            return data.decode(codec, errors="replace")
    found = _META_CHARSET.search(data[:8192])
    if found:
        name = found.group(1).decode("ascii", "ignore").lower()
        if name in ("utf-8", "utf8"):
            return data.decode("utf-8", errors="replace")
        if name in ("iso-8859-1", "latin1", "latin-1", "windows-1252", "cp1252", "us-ascii", "ascii", "iso-8859-15"):
            return data.decode("cp1252" if name != "iso-8859-15" else "iso-8859-15", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _style(css: str) -> str:
    """Un estilo sin nada que pida fuera. Sin barras invertidas (los escapes de CSS
    permitirian escribir ``url(`` de otra forma) ni ``<`` (nada que parezca una etiqueta)."""
    css = css.replace("\\", "").replace("<", " ")
    # Cada funcion que pide algo fuera, con lo que lleva hasta su «)», queda en
    # «none». Hacia delante, sin volver atras: en tiempo lineal.
    out: list[str] = []
    pos = 0
    while (found := _CSS_FETCH.search(css, pos)) is not None:
        out.append(css[pos:found.start()])
        out.append("none")
        end = css.find(")", found.end())
        pos = len(css) if end < 0 else end + 1
    out.append(css[pos:])
    return _IMPORT.sub("", "".join(out))


def _attr(name: str, value: str | None) -> str:
    return f" {name}" if value is None else f' {name}="{html.escape(value, quote=True)}"'


class _Cleaner(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.out: list[str] = []
        self.skip: list[str] = []  # etiquetas abiertas cuyo contenido no se copia
        self.in_style = False
        self.head = False
        self.doctype = False

    # ---------------------------------------------------------------- etiquetas
    def _start(self, tag: str, attrs: list[tuple[str, str | None]], closed: bool) -> None:
        tag = _ALIASES.get(tag, tag)
        if self.skip:
            if tag == self.skip[-1] and not closed and len(self.skip) < MAX_DEPTH_SKIP:
                self.skip.append(tag)
            return
        if tag in _DROP_WITH_CONTENT:
            if not closed:
                self.skip.append(tag)
            return
        if tag not in _KEEP and tag not in _RENAME:
            return  # la etiqueta no, su texto si
        # Cada atributo una vez: el primero, como hace HTML5.
        seen: set[str] = set()
        unique = []
        for key, value in attrs:
            if key not in seen:
                seen.add(key)
                unique.append((key, value))
        attrs = unique
        if tag == "img":
            src = next((v for k, v in attrs if k == "src"), None) or ""
            if not _DATA_IMAGE.match(src):
                alt = next((v for k, v in attrs if k == "alt"), None)
                if alt:
                    self.out.append(html.escape(f"[{alt.strip()[:200]}]", quote=False))
                return
            attrs = [(k, v) for k, v in attrs if k in ("src", "alt", "width", "height", "title")]
        style_extra = ""
        if tag in _RENAME:
            if tag == "code":
                style_extra = _MONO
            tag = _RENAME[tag]
        text = f"<{tag}"
        for key, value in attrs:
            if key not in _ATTRS:
                continue
            # Direcciones: un vinculo solo web, correo o dentro de la pagina; una
            # direccion de imagen solo en <img> (comprobada arriba).
            if key == "href" and (tag != "a" or value is None or not _WEB_LINK.match(value)):
                continue
            if key == "src" and tag != "img":
                continue
            if key == "style" and value is not None:
                value = _style(value)
                if style_extra:
                    value = f"{style_extra};{value}"
                    style_extra = ""
            if value is not None:
                value = value.translate(_CONTROL)
            text += _attr(key, value)
        if style_extra:
            text += _attr("style", style_extra)
        # «<x/>» solo es una etiqueta vacia en las que lo son: HTML5 lee
        # «<style/>» como «<style>» (y lo que sigue, como CSS). Las demas, abiertas
        # y cerradas: nada que el lector de x2t entienda distinto.
        text += ">" if not closed or tag in _VOID else f"></{tag}>"
        self.out.append(text)
        if tag == "head" and not closed:
            self.head = True
            self.out.append('<meta charset="utf-8">')
        if tag == "style" and not closed:
            self.in_style = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs, False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs, True)

    def handle_endtag(self, tag: str) -> None:
        tag = _ALIASES.get(tag, tag)
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.pop()
            return
        if tag == "img" or (tag not in _KEEP and tag not in _RENAME):
            return
        if tag == "style":
            self.in_style = False
        self.out.append(f"</{_RENAME.get(tag, tag)}>")

    # ------------------------------------------------------------------ texto
    def _text(self, text: str) -> None:
        if self.skip:
            return
        # Dentro de <style>, CSS (sin nada que pida fuera); fuera, texto escapado.
        self.out.append(_style(text) if self.in_style else html.escape(text, quote=False))

    def handle_data(self, data: str) -> None:
        self._text(data)

    def handle_entityref(self, name: str) -> None:
        # Descodificada (la que no exista se queda como texto) y escapada otra vez.
        self._text(html.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        # Con miles de cifras, ``int`` no lo lee (ValueError): ningun caracter tiene mas de 7.
        self._text(html.unescape(f"&#{name};") if len(name) <= 10 else "\ufffd")

    def handle_decl(self, decl: str) -> None:
        # Siempre el mismo, sin subconjunto interno ni entidades propias.
        if not self.skip and not self.doctype and decl.lower().startswith("doctype"):
            self.doctype = True
            self.out.append("<!DOCTYPE html>")

    # Comentarios, instrucciones de proceso y secciones CDATA: fuera.
    def handle_comment(self, data: str) -> None:
        pass

    def handle_pi(self, data: str) -> None:
        pass

    def unknown_decl(self, data: str) -> None:
        pass


def clean(data: bytes, check_cancel: Callable[[], None] | None = None) -> bytes:
    """La pagina limpia, en UTF-8 (ver el principio del modulo). Por partes, que
    entre una y otra se puede cancelar."""
    cleaner = _Cleaner()
    # Sin caracteres de control: ningun lector puede entender una etiqueta distinta por ellos.
    text = decode(data).translate(_CONTROL)
    for start in range(0, len(text), _FEED):
        if check_cancel is not None:
            check_cancel()
        cleaner.feed(text[start:start + _FEED])
    cleaner.close()
    text = "".join(cleaner.out)
    if not cleaner.head:
        text = '<meta charset="utf-8">' + text
    return text.encode("utf-8")
