"""Documentos que Molino PDF abre convirtiendolos a PDF: XPS, libros electronicos,
comics, dibujos SVG, texto y DjVu.

MuPDF (el motor de los PDF) lee XPS y OpenXPS, EPUB, FB2, MOBI, CBZ, SVG y
texto. Todos vienen de fuera, asi que antes de que lleguen a su analizador:

* el tipo lo dice el nombre (la extension) **y** lo confirma el contenido: un
  zip con la estructura de su formato, un XML que empieza como debe, un texto
  sin bytes nulos... Si no casan, no se abre (A05:2025). Y MuPDF recibe el tipo
  fijo, nunca elige el analizador por su cuenta;
* se abren desde memoria (``stream``), nunca por su ruta: asi MuPDF no tiene
  carpeta de la que leer otros archivos (un SVG o un EPUB que apunten a
  ``../../loquesea.png`` no ven nada);
* tamano maximo, numero y tamano descomprimido de las entradas de un zip
  (bombas de descompresion), pixeles de las imagenes de un comic y numero de
  paginas;
* el motor no tiene red: lo que un libro enlace de internet no se descarga;
* MuPDF los convierte en un proceso aparte (convertworker.py), con tiempo y
  memoria limitados: un archivo hecho para colgarlo o tumbarlo no se lleva por
  delante el motor ni los documentos abiertos.

DjVu no lo lee MuPDF: lo convierte x2t, el conversor de Documentos, Hojas y
Presentaciones (ops/document.py), asi que solo con Molino Suite.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import zipfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

import pymupdf
from PIL import Image, UnidentifiedImageError

from .errors import EngineError
from .i18n import _
from .imaging import _FORMATS, A4

# Extension -> tipo de documento (el de MuPDF, salvo DjVu).
DOCUMENT_SUFFIXES: dict[str, str] = {
    ".xps": "xps",
    ".oxps": "xps",
    ".epub": "epub",
    ".fb2": "fb2",
    ".mobi": "mobi",
    ".cbz": "cbz",
    ".svg": "svg",
    ".txt": "txt",
    ".djvu": "djvu",
    ".djv": "djvu",
}

MAX_DOCUMENT_BYTES = 300 * 1024**2  # XPS, EPUB, MOBI y comics: con sus imagenes
MAX_TEXT_BYTES = 16 * 1024**2  # texto: varios miles de paginas ya
MAX_FB2_BYTES = 64 * 1024**2  # un FB2 lleva sus imagenes dentro (en base64)
MAX_SVG_BYTES = 32 * 1024**2
# Lo que se compone (XHTML, CSS...) de un libro EPUB, descomprimido: lo que
# cuesta componer no depende de sus imagenes, sino de su texto.
MAX_EPUB_MARKUP = 64 * 1024**2
_MARKUP = (".xhtml", ".html", ".htm", ".xml", ".css", ".ncx", ".opf", ".svg")
# Lineas por pagina A4 a 11 puntos, de sobra: un texto con mas lineas que esto
# por el maximo de paginas no cabria, y se rechaza antes de componerlo.
_LINES_PER_PAGE = 64
MAX_ZIP_ENTRIES = 20_000
MAX_ZIP_TOTAL = 1024**3  # lo que ocupa todo descomprimido
MAX_ZIP_ENTRY = 256 * 1024**2  # y cada entrada
MAX_ZIP_RATIO = 200  # descomprimida / comprimida, en las que pasan de 1 MB
MAX_DOCUMENT_PAGES = 5_000
MAX_OUTLINE_ITEMS = 20_000
MAX_COMIC_PIXELS = 120_000_000  # como las imagenes sueltas (imaging.py)
# Paginas que se convierten de una vez (entre tanda y tanda se puede cancelar).
_CHUNK = 20
# Los libros y el texto se componen en A4, con la letra a 11 puntos.
_FONT_SIZE = 11

_COMIC_IMAGES = (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff")
# Lo demas que puede llevar un comic sin ser una pagina (la ficha ComicInfo.xml,
# notas, las miniaturas de Windows...). Lista blanca: un comic con cualquier otra
# cosa no se abre, porque MuPDF podria ponerla como pagina sin pasar por las
# comprobaciones de las imagenes (formato y pixeles).
_COMIC_EXTRAS = (".xml", ".txt", ".nfo", ".sfv", ".md5", ".db", ".ini", ".url", ".ds_store")
# Lo mas que puede ocupar el texto de un MOBI, descomprimido (lo dice su cabecera).
MAX_MOBI_TEXT = 64 * 1024**2
# Lo que puede ir delante de la raiz de un XML: la declaracion, comentarios,
# instrucciones y la declaracion del tipo de documento (la de Illustrator trae
# entidades; MuPDF no las expande, asi que no hay «mil millones de risas»).
_XML_PROLOG = re.compile(
    rb"^(?:\s|<\?[^>]{0,500}\?>|<!--.{0,4000}?-->|<!DOCTYPE[^>\[]{0,500}(?:\[.{0,30000}?\])?\s*>)*", re.DOTALL
)
# Caracteres de control que no se pintan (se quedan el tabulador y el salto de linea).
_CONTROL = {code: None for code in (*range(0, 9), 11, 12, *range(14, 32), 127)}


def _wrong_type() -> EngineError:
    return EngineError("invalid_file", _("El archivo está dañado o no es del tipo que indica su nombre."))


class ConversionError(EngineError):
    """Por que no se ha convertido un documento. El proceso auxiliar (convertworker.py)
    lo dice con su codigo de salida, y el motor lo cuenta con el mismo mensaje."""

    def __init__(self, reason: str) -> None:
        if reason == "pages":
            message = _("El archivo tiene demasiadas páginas para abrirlo (más de {limit}).", limit=MAX_DOCUMENT_PAGES)
        elif reason == "password":
            message = _("El archivo está protegido con contraseña y no se puede abrir.")
        elif reason == "empty":
            message = _("El archivo no tiene ninguna página.")
        elif reason == "big":
            message = _("El archivo es demasiado grande para abrirlo.")
        elif reason == "slow":
            message = _("El archivo tarda demasiado en convertirse a PDF y se ha detenido.")
        elif reason == "tables":
            message = _("El documento tiene demasiadas tablas.")
        # Los de un PDF con Brotli (brotli_pdf.py), que se reescribe antes de abrirlo.
        elif reason == "signed":
            message = _(
                "Este PDF está firmado y comprimido con Brotli: para abrirlo, Molino PDF tendría que "
                "reescribirlo y sus firmas dejarían de valer. Por eso no se abre."
            )
        elif reason == "locked":
            message = _("Este PDF tiene contraseña y está comprimido con Brotli, y Molino PDF todavía no abre esa combinación.")
        else:
            reason, message = "damaged", _("El archivo está dañado o no se puede leer.")
        super().__init__("invalid_file", message)
        self.reason = reason


def document_kind(name: str) -> str | None:
    """El tipo de documento por el nombre del archivo (None si no es uno de estos)."""
    return DOCUMENT_SUFFIXES.get(PurePosixPath(name.replace("\\", "/")).suffix.lower())


def _check_zip(path: Path) -> zipfile.ZipFile:
    """Abre un zip comprobando sus entradas antes de que nadie las descomprima."""
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise _wrong_type() from exc
    try:
        entries = archive.infolist()
        if not entries or len(entries) > MAX_ZIP_ENTRIES:
            raise _wrong_type()
        total = 0
        for entry in entries:
            if entry.flag_bits & 0x1:  # cifrado
                raise EngineError("invalid_file", _("El archivo está protegido con contraseña y no se puede abrir."))
            size, packed = entry.file_size, entry.compress_size
            total += size
            if size > MAX_ZIP_ENTRY or total > MAX_ZIP_TOTAL:
                raise EngineError("invalid_file", _("El archivo es demasiado grande para abrirlo."))
            if size > 1024**2 and size > MAX_ZIP_RATIO * max(packed, 1):
                raise _wrong_type()
    except BaseException:
        archive.close()
        raise
    return archive


def _starts_as_xml(head: bytes, root: bytes) -> bool:
    """Un XML (UTF-8, quiza con marca) cuya raiz empieza por ``root``."""
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
    if b"\x00" in head:
        return False
    rest = head[_XML_PROLOG.match(head).end():]  # type: ignore[union-attr]
    return rest.startswith(root)


def _decode_text(data: bytes) -> str:
    """Un archivo de texto como lo leeria el Bloc de notas: marca, UTF-8 valido o Windows-1252."""
    if data.startswith(b"\xef\xbb\xbf"):
        codec = "utf-8-sig"
    elif data.startswith((b"\xff\xfe", b"\xfe\xff")):
        codec = "utf-16"
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            codec = "cp1252"
        else:
            if "\x00" in text:
                raise _wrong_type()
            return text
    try:
        text = data.decode(codec, errors="replace")
    except UnicodeDecodeError as exc:  # pragma: no cover - con «replace» no deberia
        raise _wrong_type() from exc
    if "\x00" in text:
        raise _wrong_type()
    return text


def check_document(path: Path, kind: str) -> None:
    """Comprueba que el contenido es de verdad del tipo ``kind`` (si no, ``invalid_file``)."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            head = fh.read(64 * 1024)
    except OSError as exc:
        raise EngineError("io_error", _("No se pudo leer el archivo.")) from exc
    limit = {"txt": MAX_TEXT_BYTES, "fb2": MAX_FB2_BYTES, "svg": MAX_SVG_BYTES}.get(kind, MAX_DOCUMENT_BYTES)
    if size > limit:
        raise EngineError("invalid_file", _("El archivo es demasiado grande para abrirlo."))
    if size == 0:
        raise _wrong_type()
    if kind in ("xps", "epub", "cbz"):
        with _check_zip(path) as archive:
            names = [info.filename for info in archive.infolist()]
            lowered = [n.lower() for n in names]
            if kind == "xps":
                if not any(n.endswith(".fdseq") for n in lowered):
                    raise _wrong_type()
            elif kind == "epub":
                try:
                    mimetype = archive.read("mimetype")[:64].strip() if "mimetype" in names else b""
                except (zipfile.BadZipFile, OSError, KeyError, ValueError) as exc:
                    raise _wrong_type() from exc
                if mimetype != b"application/epub+zip" and "meta-inf/container.xml" not in lowered:
                    raise _wrong_type()
                markup = sum(i.file_size for i in archive.infolist() if i.filename.lower().endswith(_MARKUP))
                if markup > MAX_EPUB_MARKUP:
                    raise EngineError("invalid_file", _("El archivo es demasiado grande para abrirlo."))
            else:
                pictures = [info for info in archive.infolist() if info.filename.lower().endswith(_COMIC_IMAGES)]
                if not pictures or not all(n.endswith(("/", *_COMIC_IMAGES, *_COMIC_EXTRAS)) for n in lowered):
                    raise _wrong_type()
                # Cada imagen, por su cabecera (sin descodificarla): ni otro formato
                # disfrazado ni una de millones de pixeles que agote la memoria.
                for info in pictures:
                    try:
                        # Pillow lee solo la cabecera (la entrada del zip se puede recorrer).
                        with archive.open(info) as member, Image.open(member) as probe:
                            width, height = probe.size
                            known = probe.format in _FORMATS
                    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, SyntaxError, zipfile.BadZipFile) as exc:
                        raise _wrong_type() from exc
                    if not known:  # solo los formatos de imagen que Molino admite (imaging.py)
                        raise _wrong_type()
                    if width < 1 or height < 1 or width * height > MAX_COMIC_PIXELS:
                        raise EngineError("invalid_file", _("El archivo es demasiado grande para abrirlo."))
        return
    if kind == "fb2":
        if not _starts_as_xml(head, b"<FictionBook"):
            raise _wrong_type()
        return
    if kind == "svg":
        if not _starts_as_xml(head, b"<svg"):
            raise _wrong_type()
        return
    if kind == "mobi":
        # Cabecera de una base de datos de Palm: tipo y creador en los bytes 60-67.
        if len(head) < 86 or head[60:68] not in (b"BOOKMOBI", b"TEXtREAd"):
            raise _wrong_type()
        # El primer registro empieza con la cabecera de PalmDOC: bytes 4-7, lo
        # que ocupa el texto descomprimido. Un libro que diga mas no se compone.
        first = int.from_bytes(head[78:82], "big")
        try:
            with open(path, "rb") as fh:
                fh.seek(first)
                record = fh.read(8)
        except (OSError, ValueError) as exc:
            raise _wrong_type() from exc
        if len(record) < 8:
            raise _wrong_type()
        if int.from_bytes(record[4:8], "big") > MAX_MOBI_TEXT:
            raise EngineError("invalid_file", _("El archivo es demasiado grande para abrirlo."))
        return
    if kind == "txt":
        _decode_text(head[: max(0, len(head) - 4)] if size > len(head) else head)
        return
    if kind == "djvu":
        if not (head.startswith(b"AT&TFORM") and head[12:16] in (b"DJVU", b"DJVM")):
            raise _wrong_type()
        return
    raise _wrong_type()


def _clean_text(data: bytes) -> bytes:
    """El texto en UTF-8 con saltos de linea normales y sin caracteres de control (asi lo lee MuPDF)."""
    text = _decode_text(data).replace("\r\n", "\n").replace("\r", "\n").translate(_CONTROL)
    return text.encode("utf-8")


def _outline(source: pymupdf.Document, pages: int) -> list[list[Any]]:
    """El indice del libro (dato no fiable): acotado y solo con saltos a sus paginas."""
    try:
        toc = source.get_toc(simple=True)
    except Exception:  # noqa: BLE001 - indice roto: el PDF va sin el
        return []
    rows: list[list[Any]] = []
    previous = 0
    for entry in toc[:MAX_OUTLINE_ITEMS]:
        if not isinstance(entry, (list, tuple)) or len(entry) < 3:
            continue
        level, title, page = entry[0], entry[1], entry[2]
        if isinstance(level, bool) or not isinstance(level, int) or level < 1:
            continue
        if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= pages:
            continue
        level = min(level, previous + 1, 30)  # set_toc no admite saltos de nivel
        previous = level
        title = str(title).translate(_CONTROL).strip()[:500] or _("(sin título)")
        rows.append([level, title, page])
    return rows


def to_pdf(
    path: Path,
    kind: str,
    *,
    check_cancel: Callable[[], None] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> pymupdf.Document:
    """El documento (ya comprobado con ``check_document``) convertido a un PDF nuevo, en memoria.

    Los que se componen al leerlos (libros y texto) van en paginas A4. Quien
    llama cierra el documento que se devuelve.
    """
    if kind == "djvu":
        raise ValueError("DjVu lo convierte x2t")
    data = path.read_bytes()
    if kind == "txt":
        data = _clean_text(data)
        if data.count(b"\n") > MAX_DOCUMENT_PAGES * _LINES_PER_PAGE:
            raise ConversionError("pages")
    try:
        source = pymupdf.open(stream=data, filetype=kind)
    except Exception as exc:  # noqa: BLE001 - MuPDF lanza tipos propios
        raise ConversionError("damaged") from exc
    out = pymupdf.open()
    try:
        if source.needs_pass:
            raise ConversionError("password")
        try:
            # Componer un libro puede fallar en MuPDF (por ejemplo, un XHTML
            # demasiado anidado): es un archivo danado, no un fallo del motor.
            if source.is_reflowable:
                source.layout(width=A4[0], height=A4[1], fontsize=_FONT_SIZE)
            count = source.page_count
        except Exception as exc:  # noqa: BLE001 - MuPDF lanza tipos propios
            raise ConversionError("damaged") from exc
        if count < 1:
            raise ConversionError("empty")
        if count > MAX_DOCUMENT_PAGES:
            raise ConversionError("pages")
        for start in range(0, count, _CHUNK):
            if check_cancel is not None:
                check_cancel()
            if progress is not None:
                progress(start, count)
            end = min(start + _CHUNK, count) - 1
            try:
                part = source.convert_to_pdf(start, end)
            except Exception as exc:  # noqa: BLE001 - pagina que MuPDF no sabe convertir
                raise ConversionError("damaged") from exc
            with pymupdf.open(stream=part, filetype="pdf") as chunk:
                out.insert_pdf(chunk)
        rows = _outline(source, out.page_count)
        if rows:
            try:
                out.set_toc(rows)
            except Exception:  # noqa: BLE001 - sin indice, el PDF sigue valiendo
                pass
        now = pymupdf.get_pdf_now()
        meta = {"producer": "Molino PDF", "creator": "Molino PDF", "creationDate": now, "modDate": now}
        title = source.metadata.get("title") if isinstance(source.metadata, dict) else None
        if isinstance(title, str) and title.strip():
            meta["title"] = title.translate(_CONTROL).strip()[:500]
        out.set_metadata(meta)
    except BaseException:
        out.close()
        raise
    finally:
        source.close()
    return out


# Lo mas que puede tardar la conversion en el proceso auxiliar (host.py, broker.py).
CONVERT_TIMEOUT = 5 * 60


def convert(host: Any, work_root: Path, path: Path, kind: str, check_cancel: Callable[[], None]) -> bytes:
    """El documento (ya comprobado con ``check_document``) como PDF, convertido en
    un proceso aparte (convertworker.py): solo los bytes del PDF que sale."""
    from . import convertworker

    if kind not in convertworker.KINDS:
        raise ValueError(kind)
    data = _run_worker(host, work_root, path, kind, ".pdf", convertworker.MAX_PDF_BYTES, check_cancel)
    # Lo que devuelve el proceso auxiliar es un dato de fuera mas: el motor lo
    # abre luego como cualquier PDF (con sus comprobaciones).
    if not data.startswith(b"%PDF-"):
        raise ConversionError("damaged")
    return data


def without_brotli(ctx: Any, path: Path) -> bytes:
    """El PDF ``path``, que menciona el filtro Brotli (``brotli_guard.needs_rewrite``),
    reescrito sin Brotli en el proceso aparte (convertworker.py y brotli_pdf.py).

    Solo devuelve los bytes del PDF que sale: quien lo pide lo vuelve a revisar
    con brotli_guard antes de que MuPDF lo lea."""
    ctx.progress(0, 0, _("Preparando el PDF para abrirlo…"))
    return convert_brotli(ctx.engine.host, ctx.engine.work_root, path, ctx.check_cancel)


def convert_brotli(host: Any, work_root: Path, path: Path, check_cancel: Callable[[], None]) -> bytes:
    """Un PDF comprimido con Brotli, reescrito sin Brotli (ver ``without_brotli``)."""
    from . import convertworker

    data = _run_worker(host, work_root, path, convertworker.BROTLI_KIND, ".pdf", convertworker.MAX_PDF_BYTES, check_cancel)
    if not data.startswith(b"%PDF-"):
        raise ConversionError("damaged")
    return data


def convert_markdown(host: Any, work_root: Path, path: Path, kind: str, check_cancel: Callable[[], None]) -> bytes:
    """Un .md (``kind`` «md», en UTF-8) como .docx, o un .docx («docx») como .md,
    convertido en el mismo proceso aparte (convertworker.py, ``MARKDOWN_JOBS``)."""
    from . import convertworker

    wanted = convertworker.MARKDOWN_JOBS[kind]
    # Un documento vacio, en Markdown, es un archivo vacio.
    return _run_worker(
        host, work_root, path, kind, wanted, convertworker.MAX_MARKDOWN_BYTES, check_cancel, empty=kind == "docx"
    )


def _run_worker(
    host: Any,
    work_root: Path,
    path: Path,
    kind: str,
    wanted: str,
    limit: int,
    check_cancel: Callable[[], None],
    *,
    empty: bool = False,
) -> bytes:
    """Lanza la conversion de ``path`` y devuelve lo que sale (sin comprobar mas).

    Se trabaja en una carpeta ``c…`` del motor con nombres de forma fija, los
    unicos que el intermediario deja pasar al proceso auxiliar."""
    from . import convertworker

    folder = work_root / f"c{secrets.token_hex(8)}"
    folder.mkdir()
    try:
        token = secrets.token_hex(6)
        source, dest = folder / f"convert-{token}.{kind}", folder / f"convert-{token}{wanted}"
        try:
            os.link(path, source)  # sin copiar, si se puede (la misma carpeta de trabajo)
        except OSError:
            shutil.copyfile(path, source)
        code = host.convert_document(work_root, source, dest, check_cancel)
        if code == convertworker.EXIT_TIMEOUT:
            raise ConversionError("slow")
        reason = next((r for r, c in convertworker.EXIT_FOR_REASON.items() if c == code), None)
        if code != convertworker.EXIT_OK:
            raise ConversionError(reason or "damaged")
        try:
            size = dest.stat().st_size
            if size > limit or (size == 0 and not empty):
                raise ConversionError("damaged" if size == 0 else "big")
            return dest.read_bytes()
        except OSError as exc:
            raise ConversionError("damaged") from exc
    finally:
        shutil.rmtree(folder, ignore_errors=True)
