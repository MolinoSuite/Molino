"""Exportaciones: copia optimizada, imagenes (PNG, JPEG, SVG y TIFF), texto plano,
Word, OpenDocument, Excel, PowerPoint, pagina web y Markdown.

Ninguna modifica el documento abierto: trabajan sobre una copia en memoria del
estado actual o solo leen. El resultado se prepara en la carpeta de trabajo y
se entrega con ``host`` (host.py) a la ruta que eligio el usuario, que se valida
alli; aparece completo o no aparece, porque se instala de una sola vez.
"""

from __future__ import annotations

import importlib.util
import io
import logging
import math
import re
import secrets
import shutil
from pathlib import Path
from typing import Annotated, Any, Literal

import pymupdf
from pydantic import Field, StringConstraints
from pymupdf import mupdf

from .. import wordworker
from ..errors import EngineError, invalid, io_error, unsupported
from ..i18n import _, language
from ..models import DocParams, PageId, PathStr
from ..paths import safe_filename
from ..server import Ctx, method
from ..session import DocSession
from .render import MAX_PIXELS, render_pixmap

log = logging.getLogger("molino.engine.export")

PageList = Annotated[list[PageId], Field(min_length=1, max_length=100_000)]

# Mismas opciones de extraccion que ``doc.plainText`` (ops/text.py).
_TEXT_FLAGS = pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_MEDIABOX_CLIP
# Caracteres de control que no pintan nada en un archivo de texto (se dejan el
# tabulador y el salto de linea): un NUL haria que algunos editores lo tomasen
# por binario.
_CONTROL = {code: None for code in (*range(0, 9), 11, 12, *range(14, 32), 127)}


# ------------------------------------------------------------------ utilidades

def _local(session: DocSession, suffix: str) -> Path:
    # En la carpeta privada del documento y con nombre aleatorio (CSPRNG).
    return session.work_dir / f"export-{secrets.token_hex(6)}{suffix}"


def _destination(session: DocSession, raw: str, suffix: str) -> str:
    """Ruta de salida validada (extension en lista blanca, A01:2025/A05:2025)."""
    dest = session.host.check_output(raw, (suffix,))
    # Una exportacion es una copia: no puede sustituir al archivo del documento
    # abierto, que la sesion seguiria creyendo intacto.
    if session.source is not None and session.host.same_file(dest, session.source):
        raise invalid(_("Elige otro nombre: la copia no puede sustituir al documento que tienes abierto."))
    return dest


def _write_new(session: DocSession, folder: str, stem: str, suffix: str, data: bytes) -> str:
    """Escribe un archivo nuevo sin sobrescribir nunca uno existente (anade " (2)", " (3)"...)."""
    local = _local(session, suffix)
    try:
        local.write_bytes(data)
        return session.host.create_new(folder, stem, suffix, local)
    except OSError as exc:
        raise io_error(_("No se pudo preparar el archivo.")) from exc
    finally:
        local.unlink(missing_ok=True)


def _selection(session: DocSession, pages: list[str] | None) -> list[str]:
    ids = list(dict.fromkeys(pages)) if pages is not None else list(session.page_ids)
    for pid in ids:
        session.page_index(pid)  # falla ya si alguna pagina no existe
    return ids


def _open_copy(session: DocSession) -> pymupdf.Document:
    """Documento independiente con el estado actual, ya autenticado."""
    doc = pymupdf.open(stream=session.current_bytes(), filetype="pdf")
    try:
        # needs_pass se lee UNA vez y antes de autenticar (ver session.py).
        locked = bool(doc.needs_pass)
        if locked or session.password is not None:
            if not doc.authenticate(session.password or "") and locked:
                raise EngineError("internal", _("No se pudo abrir la copia del documento."))
        try:  # nunca se ejecuta JavaScript incrustado (contenido no fiable)
            mupdf.pdf_disable_js(pymupdf._as_pdf_document(doc))
        except Exception:  # noqa: BLE001 - PyMuPDF no lo activa por si mismo; esto es un refuerzo
            pass
    except BaseException:
        doc.close()
        raise
    return doc


# ============================================================ copia optimizada

# Resolucion a partir de la cual se remuestrea una imagen, resolucion a la que
# se deja y calidad JPEG. "lossless": si las imagenes sin perdida (capturas,
# graficos) tambien pasan a JPEG; en el ajuste suave se dejan como estan.
_PRESETS: dict[str, dict[str, Any]] = {
    "light": {"dpi_threshold": 220, "dpi_target": 200, "quality": 85, "lossless": False},
    "balanced": {"dpi_threshold": 160, "dpi_target": 150, "quality": 75, "lossless": True},
    "strong": {"dpi_threshold": 110, "dpi_target": 96, "quality": 60, "lossless": True},
}


class OptimizeParams(DocParams):
    path: PathStr
    preset: Literal["light", "balanced", "strong"]
    grayscale: bool = False


@method("tools.optimize", OptimizeParams)
def tools_optimize(ctx: Ctx, p: OptimizeParams) -> dict[str, Any]:
    """Guarda una copia mas pequena del documento. El documento abierto no cambia."""
    session = ctx.engine.session(p.doc)
    # La copia lleva las imagenes recomprimidas: es un documento modificado, y
    # eso solo puede hacerlo quien tiene permiso para modificar (A01:2025).
    session.require("modify")
    dest = _destination(session, p.path, ".pdf")
    options: dict[str, Any] = {
        "garbage": 4, "deflate": True, "deflate_images": True, "deflate_fonts": True, "use_objstms": 1,
    }
    # Misma proteccion que tendria el documento si se guardase ahora: una
    # copia nunca sale menos protegida que el original (A04:2025).
    if session.remove_protection:
        options["encryption"] = pymupdf.PDF_ENCRYPT_NONE
    elif session.protection is not None:
        options.update(
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            user_pw=session.protection.user_password,
            owner_pw=session.protection.owner_password,
            permissions=session.protection.permissions,
        )
    else:
        options["encryption"] = pymupdf.PDF_ENCRYPT_KEEP

    # Referencia: el documento compactado con las imagenes intactas, en la
    # carpeta privada de trabajo. Sirve para decir con verdad cuanto se gana y
    # para no entregar nunca una "copia comprimida" mayor que un guardado normal
    # (pasa con escaneados en blanco y negro o imagenes ya muy comprimidas).
    plain = session.work_dir / f"copia-{secrets.token_hex(6)}.pdf"
    tmp = _local(session, ".pdf")
    reduced = True
    try:
        ctx.progress(0, 5, _("Preparando la copia…"))
        doc = _open_copy(session)
        try:
            doc.save(str(plain), **options)
        except Exception as exc:  # noqa: BLE001 - MuPDF lanza tipos propios
            log.warning("no se pudo preparar la copia de referencia: %s", type(exc).__name__)
            raise EngineError("internal", _("No se pudo preparar la copia del documento.")) from None
        finally:
            doc.close()
        before = plain.stat().st_size
        ctx.check_cancel()

        doc = _open_copy(session)
        try:
            ctx.progress(1, 5, _("Reduciendo las imágenes…"))
            try:
                # bitonal=False: las imagenes de 1 bit (texto escaneado en blanco
                # y negro) ya ocupan poco y remuestrearlas las deja ilegibles.
                doc.rewrite_images(bitonal=False, set_to_gray=p.grayscale, **_PRESETS[p.preset])
            except Exception as exc:  # noqa: BLE001 - imagen que MuPDF no sabe reescribir
                log.warning("no se pudieron reducir las imagenes: %s", type(exc).__name__)
                doc.close()
                doc = _open_copy(session)  # copia intacta: se guarda al menos compactada
                reduced = False
            ctx.check_cancel()
            ctx.progress(2, 5, _("Compactando las fuentes…"))
            if not doc.is_form_pdf:
                # En un formulario no: quien lo rellene despues necesita las
                # letras que todavia no se han usado.
                try:
                    doc.subset_fonts()
                except Exception as exc:  # noqa: BLE001 - sin subconjunto el PDF es valido, solo algo mayor
                    log.debug("no se pudieron compactar las fuentes: %s", type(exc).__name__)
            ctx.progress(3, 5, _("Guardando…"))
            try:
                doc.save(str(tmp), **options)
            except Exception as exc:  # noqa: BLE001 - MuPDF lanza tipos propios
                log.warning("no se pudo guardar la copia optimizada: %s", type(exc).__name__)
                raise io_error(_("No se pudo guardar la copia. Comprueba que la carpeta admite escritura.")) from None
        finally:
            doc.close()
        after = tmp.stat().st_size
        if after >= before:
            # Recomprimir no ha servido: se entrega la copia compactada.
            try:
                shutil.copyfile(plain, tmp)
            except OSError as exc:
                raise io_error(_("No se pudo guardar la copia. Comprueba que la carpeta admite escritura.")) from exc
            after = before
            reduced = False
        ctx.progress(4, 5, _("Guardando…"))
        session.host.install(tmp, dest)
    finally:
        for leftover in (tmp, plain):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                log.warning("no se pudo borrar un temporal de la copia comprimida")
    # ``before`` es lo que ocuparia un guardado normal; ``after``, lo que ocupa la copia.
    return {"path": dest, "before": before, "after": after, "signaturesLost": session.signed, "imagesReduced": reduced}

# ====================================================================== imagenes

class ExportImagesParams(DocParams):
    dir: PathStr
    pages: PageList | None = None
    # SVG: un dibujo vectorial por pagina (sin resolucion; el texto, como trazos).
    format: Literal["png", "jpeg", "svg"]
    dpi: Annotated[int, Field(ge=36, le=600)] = 150
    quality: Annotated[int, Field(ge=30, le=100)] = 90
    prefix: Annotated[str, StringConstraints(max_length=80)] | None = None


@method("tools.exportImages", ExportImagesParams)
def tools_export_images(ctx: Ctx, p: ExportImagesParams) -> dict[str, Any]:
    """Guarda cada pagina como imagen: ``<prefijo>-<n>.<ext>``."""
    session = ctx.engine.session(p.doc)
    # Sacar las paginas como imagen es extraer su contenido: si el autor lo
    # prohibio, se respeta (A01:2025).
    session.require("copy")
    folder = session.host.check_output_dir(p.dir)
    ids = _selection(session, p.pages)
    # El prefijo pasa por safe_filename: sin separadores ni "..", no puede
    # sacar los archivos de la carpeta elegida (A01:2025, manipulacion de rutas).
    stem = safe_filename(p.prefix if p.prefix else Path(session.name).stem, _("pagina"))[:80].rstrip(" .") or _("pagina")
    digits = len(str(len(session.page_ids)))
    suffix = {"png": ".png", "jpeg": ".jpg", "svg": ".svg"}[p.format]
    files: list[str] = []
    reduced: list[dict[str, Any]] = []
    try:
        for n, pid in enumerate(ids):
            ctx.progress(n, len(ids), _("Exportando la página {page} de {total}", page=n + 1, total=len(ids)))
            index = session.page_index(pid)
            if p.format == "svg":
                files.append(_write_new(session, folder, f"{stem}-{index + 1:0{digits}d}", suffix, _page_svg(session, pid)))
                continue
            rect = session.page(pid).rect
            scale = p.dpi / 72
            # Tope de pixeles por imagen (el mismo del dibujo en pantalla):
            # acota la memoria que puede pedir una pagina enorme (A05:2025).
            limit = math.sqrt(MAX_PIXELS / max(rect.width * rect.height, 1.0)) * 0.995
            if scale > limit:
                scale = limit
                reduced.append({"page": pid, "dpi": int(scale * 72)})
            pix = render_pixmap(session, pid, scale, alpha_channel=False)
            try:
                pix.set_dpi(round(scale * 72), round(scale * 72))
                data = pix.tobytes("png") if p.format == "png" else pix.tobytes("jpg", jpg_quality=p.quality)
            finally:
                del pix
            files.append(_write_new(session, folder, f"{stem}-{index + 1:0{digits}d}", suffix, data))
    except BaseException:
        # Cancelada o fallida a medias: no se deja una exportacion incompleta
        # que parezca terminada. Solo se borra lo creado en esta llamada.
        for path in files:
            session.host.discard(path)
        raise
    return {"files": files, "reduced": reduced}


# Lo mas que puede ocupar el SVG de una pagina (una de millones de trazos).
MAX_SVG_BYTES = 200 * 1024**2


def _page_svg(session: DocSession, pid: str) -> bytes:
    """Una pagina como SVG: lo que se ve, con el texto como trazos (asi se ve igual sin sus fuentes)."""
    page = session.page(pid)
    try:
        # Sin scripts ni enlaces: el dispositivo SVG de MuPDF solo escribe trazos,
        # imagenes (incrustadas) y recortes.
        svg = page.get_svg_image(matrix=pymupdf.Identity, text_as_path=True)
    except Exception as exc:  # noqa: BLE001 - MuPDF lanza tipos propios
        log.warning("no se pudo pasar una pagina a SVG: %s", type(exc).__name__)
        raise EngineError("internal", _("No se pudo exportar la página {page}.", page=session.page_index(pid) + 1)) from None
    data = svg.encode("utf-8")
    if len(data) > MAX_SVG_BYTES:
        raise EngineError("conversion_failed", _("La página {page} es demasiado compleja para exportarla como SVG.", page=session.page_index(pid) + 1))
    return data


# ==================================================================== TIFF

class ExportTiffParams(DocParams):
    path: PathStr
    pages: PageList | None = None
    dpi: Annotated[int, Field(ge=36, le=600)] = 200
    # Color, escala de grises o blanco y negro (1 bit, CCITT G4: lo que piden
    # muchos registros y archivos para documentos escaneados).
    color: Literal["color", "gray", "bw"] = "color"


@method("tools.exportTiff", ExportTiffParams)
def tools_export_tiff(ctx: Ctx, p: ExportTiffParams) -> dict[str, Any]:
    """Guarda las paginas en un solo TIFF de varias paginas."""
    from PIL import Image, TiffImagePlugin

    session = ctx.engine.session(p.doc)
    session.require("copy")
    dest = session.host.check_output(p.path, (".tif", ".tiff"))
    if session.source is not None and session.host.same_file(dest, session.source):
        raise invalid(_("Elige otro nombre: la copia no puede sustituir al documento que tienes abierto."))
    ids = _selection(session, p.pages)
    tmp = _local(session, ".tif")
    reduced: list[dict[str, Any]] = []
    try:
        try:
            # Pagina a pagina (no todas en memoria): AppendingTiffWriter va
            # anadiendo cada una al mismo archivo. "x": el temporal se crea nuevo.
            with open(tmp, "x+b") as fh:
                tiff = TiffImagePlugin.AppendingTiffWriter(fh)
                try:
                    for n, pid in enumerate(ids):
                        ctx.progress(n, len(ids), _("Exportando la página {page} de {total}", page=n + 1, total=len(ids)))
                        rect = session.page(pid).rect
                        scale = p.dpi / 72
                        limit = math.sqrt(MAX_PIXELS / max(rect.width * rect.height, 1.0)) * 0.995
                        if scale > limit:
                            scale = limit
                            reduced.append({"page": pid, "dpi": int(scale * 72)})
                        pix = render_pixmap(session, pid, scale, alpha_channel=False)
                        try:
                            image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                        finally:
                            del pix
                        dpi = round(scale * 72)
                        if p.color == "gray":
                            image, compression = image.convert("L"), "tiff_lzw"
                        elif p.color == "bw":
                            image, compression = image.convert("L").point(lambda v: 255 if v >= 160 else 0).convert("1"), "group4"
                        else:
                            compression = "tiff_lzw"
                        image.save(tiff, format="TIFF", compression=compression, dpi=(dpi, dpi))
                        tiff.newFrame()  # cierra la pagina (corrige sus posiciones) y prepara la siguiente
                        del image
                finally:
                    # Se marca cerrado sin tocar ``fh``: si no, al destruirse
                    # intentaria terminar el archivo otra vez, ya cerrado.
                    io.BytesIO.close(tiff)
        except OSError as exc:
            raise io_error(_("No se pudo preparar el archivo.")) from exc
        size, _mtime = session.host.install(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return {"path": dest, "size": size, "pageCount": len(ids), "reduced": reduced}


# ========================================================================= texto

class ExportTextParams(DocParams):
    path: PathStr
    pages: PageList | None = None


@method("tools.exportText", ExportTextParams)
def tools_export_text(ctx: Ctx, p: ExportTextParams) -> dict[str, Any]:
    """Guarda el texto de las paginas en un archivo de texto plano (UTF-8)."""
    session = ctx.engine.session(p.doc)
    session.require("copy")
    dest = _destination(session, p.path, ".txt")
    ids = _selection(session, p.pages)
    chars = 0
    tmp = _local(session, ".txt")
    try:
        try:
            # "x": el temporal se crea nuevo; no se escribe sobre nada que
            # alguien haya dejado con ese nombre.
            with open(tmp, "x", encoding="utf-8", newline="") as out:
                for n, pid in enumerate(ids):
                    message = _("Extrayendo el texto de la página {page} de {total}", page=n + 1, total=len(ids))
                    ctx.progress(n, len(ids), message)
                    text = session.page(pid).get_text("text", flags=_TEXT_FLAGS)
                    text = text.replace("\r\n", "\n").replace("\r", "\n").translate(_CONTROL).rstrip()
                    chars += len(text)
                    heading = _("===== Página {page} =====", page=session.page_index(pid) + 1)
                    block = f"{heading}\n{text}\n\n"
                    out.write(block.replace("\n", "\r\n"))
        except OSError as exc:
            raise io_error(_("No se pudo escribir el archivo de texto.")) from exc
        session.host.install(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return {"path": dest, "pageCount": len(ids), "chars": chars}


# ========================================================================== Word

class ExportWordParams(DocParams):
    path: PathStr


def _word_available() -> bool:
    # Solo se mira si la biblioteca esta instalada; cargarla es cosa del proceso
    # auxiliar (dentro del motor se quedaria bloqueada, ver wordworker.py).
    try:
        return importlib.util.find_spec("pdf2docx") is not None
    except (ImportError, ValueError):
        return False


def _convert_to_word(ctx: Ctx, session: DocSession, work_docx: Path) -> None:
    """El estado actual del documento como Word en ``work_docx`` (carpeta de trabajo de la sesion)."""
    if not _word_available():
        raise unsupported(_("La conversión a Word no está disponible en esta instalación."))
    work_pdf = work_docx.with_suffix(".pdf")
    try:
        ctx.progress(0, 0, _("Convirtiendo el documento…"))
        # Copia exacta del estado actual en la carpeta privada de trabajo: si
        # el PDF esta cifrado, la copia tambien, y se borra al terminar.
        work_pdf.write_bytes(session.current_bytes())
        # En un proceso aparte (ver wordworker.py). Con el motor aislado lo
        # lanza el intermediario, porque este no puede crear procesos.
        code = session.host.convert_to_word(ctx.engine.work_root, work_pdf, work_docx, session.password, ctx.check_cancel)
        if code == wordworker.EXIT_UNAVAILABLE:
            raise unsupported(_("La conversión a Word no está disponible en esta instalación."))
        if code != wordworker.EXIT_OK or not work_docx.is_file():
            # Solo el codigo de salida: el detalle podria citar contenido (A09:2025).
            log.warning("fallo al convertir a Word (codigo %s)", code)
            raise EngineError("conversion_failed", _("No se pudo convertir este documento a Word."))
    finally:
        try:
            work_pdf.unlink(missing_ok=True)
        except OSError:
            log.warning("no se pudo borrar un temporal de la conversion a Word")


def _word_path(session: DocSession) -> Path:
    # El nombre que el intermediario deja usar al proceso de Word: word-<12 hex>.docx.
    return session.work_dir / f"word-{secrets.token_hex(6)}.docx"


@method("tools.exportWord", ExportWordParams)
def tools_export_word(ctx: Ctx, p: ExportWordParams) -> dict[str, Any]:
    """Convierte el documento a Word (.docx) con la biblioteca pdf2docx, en un proceso aparte."""
    session = ctx.engine.session(p.doc)
    session.require("copy")
    dest = _destination(session, p.path, ".docx")
    work_docx = _word_path(session)
    try:
        _convert_to_word(ctx, session, work_docx)
        size, _mtime = session.host.install(work_docx, dest)
    finally:
        try:
            work_docx.unlink(missing_ok=True)
        except OSError:
            log.warning("no se pudo borrar un temporal de la conversion a Word")
    return {"path": dest, "size": size}


# ========================================================================= Excel

class ExportExcelParams(DocParams):
    path: PathStr
    pages: PageList | None = None


MAX_SHEETS = 500  # tablas (hojas) como mucho; las demas no caben
MAX_CELL_CHARS = 32_767  # lo mas que admite una celda de Excel
MAX_ROWS = 1_048_576
# Numeros escritos como en cada idioma: 1.234,56 (es) o 1,234.56 (en). Sin
# ceros a la izquierda (codigos postales, referencias...) ni mas de 15 cifras
# (Excel las redondearia: IBAN, tarjetas...), que se quedan como texto.
_NUMBER = {
    "es": re.compile(r"^[-+]?(?:0|[1-9]\d{0,2}(?:\.\d{3})+|[1-9]\d*)(?:,\d+)?$"),
    "en": re.compile(r"^[-+]?(?:0|[1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)(?:\.\d+)?$"),
}
_SHEET_NAME_BAD = re.compile(r"[\[\]:*?/\\']")


def _number(text: str, lang: str) -> float | int | None:
    """``text`` como numero si no hay duda (en el formato del idioma); si no, None."""
    value = text.strip().replace("\u00a0", "").replace("\u202f", "")
    if not value or len(value) > 40 or not _NUMBER[lang].match(value):
        return None
    thousands, decimal = (".", ",") if lang == "es" else (",", ".")
    plain = value.replace(thousands, "").replace(decimal, ".")
    if sum(c.isdigit() for c in plain) > 15:
        return None
    try:
        return int(plain) if "." not in plain else float(plain)
    except ValueError:
        return None


def _sheet_name(base: str, used: set[str]) -> str:
    name = _SHEET_NAME_BAD.sub(" ", base).strip()[:31] or "Hoja"
    candidate, n = name, 2
    while candidate.lower() in used:
        suffix = f" ({n})"
        candidate = name[: 31 - len(suffix)] + suffix
        n += 1
    used.add(candidate.lower())
    return candidate


def _cell_text(value: str) -> str:
    return value.translate(_CONTROL)[:MAX_CELL_CHARS]


@method("tools.exportExcel", ExportExcelParams)
def tools_export_excel(ctx: Ctx, p: ExportExcelParams) -> dict[str, Any]:
    """Guarda las tablas de las paginas en un libro de Excel, una hoja por tabla.

    Si no encuentra ninguna, una hoja con el texto, una linea por fila.
    """
    import xlsxwriter

    from .. import structure

    session = ctx.engine.session(p.doc)
    session.require("copy")
    dest = _destination(session, p.path, ".xlsx")
    ids = _selection(session, p.pages)
    lang = language() if language() in _NUMBER else "en"
    found: list[tuple[int, list[list[str]]]] = []
    truncated = False
    for n, pid in enumerate(ids):
        ctx.progress(n, len(ids), _("Buscando tablas en la página {page} de {total}", page=n + 1, total=len(ids)))
        for rows in structure.page_tables(session.page(pid)):
            if len(found) >= MAX_SHEETS:
                truncated = True
                break
            found.append((session.page_index(pid) + 1, rows))
    tmp = _local(session, ".xlsx")
    try:
        try:
            # Las cadenas se escriben siempre como texto: nada de formulas ni
            # enlaces por lo que diga el PDF (inyeccion de formulas, A05:2025).
            book = xlsxwriter.Workbook(
                str(tmp), {"strings_to_formulas": False, "strings_to_urls": False, "strings_to_numbers": False}
            )
            try:
                bold = book.add_format({"bold": True})
                used: set[str] = set()
                if found:
                    for t, (page, rows) in enumerate(found, start=1):
                        sheet = book.add_worksheet(_sheet_name(_("Tabla {n} (pág. {page})", n=t, page=page), used))
                        widths: dict[int, int] = {}
                        for r, row in enumerate(rows[:MAX_ROWS]):
                            for c, raw in enumerate(row[:16_384]):
                                text = _cell_text(raw)
                                number = _number(text, lang) if r > 0 else None
                                if number is not None:
                                    sheet.write_number(r, c, number)
                                elif text:
                                    sheet.write_string(r, c, text, bold if r == 0 else None)
                                widths[c] = max(widths.get(c, 0), min(len(text), 60))
                        for c, width in widths.items():
                            sheet.set_column(c, c, max(8, width + 2))
                else:
                    sheet = book.add_worksheet(_sheet_name(_("Texto"), used))
                    sheet.write_string(0, 0, _("Página"), bold)
                    sheet.write_string(0, 1, _("Texto"), bold)
                    sheet.set_column(0, 0, 8)
                    sheet.set_column(1, 1, 100)
                    r = 1
                    for n, pid in enumerate(ids):
                        ctx.progress(n, len(ids), _("Extrayendo el texto de la página {page} de {total}", page=n + 1, total=len(ids)))
                        text = session.page(pid).get_text("text", flags=_TEXT_FLAGS)
                        for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                            line = _cell_text(line).rstrip()
                            if not line.strip():
                                continue
                            if r >= MAX_ROWS:
                                truncated = True
                                break
                            sheet.write_number(r, 0, session.page_index(pid) + 1)
                            sheet.write_string(r, 1, line)
                            r += 1
                        if truncated:
                            break
            finally:
                book.close()
        except (OSError, xlsxwriter.exceptions.XlsxWriterException) as exc:
            log.warning("no se pudo escribir el libro de Excel: %s", type(exc).__name__)
            raise io_error(_("No se pudo preparar el archivo.")) from None
        size, _mtime = session.host.install(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return {"path": dest, "size": size, "tables": len(found), "truncated": truncated}


# ==================================================================== PowerPoint

class ExportPowerPointParams(DocParams):
    path: PathStr
    pages: PageList | None = None
    dpi: Annotated[int, Field(ge=72, le=300)] = 200


MAX_SLIDE_BYTES = 1024**3  # todas las imagenes juntas (python-pptx las tiene en memoria)
MAX_NOTES_CHARS = 100_000
_EMU_PER_POINT = 12_700
_SLIDE_MIN, _SLIDE_MAX = 914_400, 51_206_400  # lo que admite PowerPoint: de 1 a 56 pulgadas


@method("tools.exportPowerPoint", ExportPowerPointParams)
def tools_export_powerpoint(ctx: Ctx, p: ExportPowerPointParams) -> dict[str, Any]:
    """Una presentacion con una diapositiva por pagina (su imagen) y el texto de la pagina en las notas."""
    from datetime import datetime, timezone

    from pptx import Presentation

    session = ctx.engine.session(p.doc)
    session.require("copy")
    dest = _destination(session, p.path, ".pptx")
    ids = _selection(session, p.pages)
    first = session.page(ids[0]).rect
    # Diapositivas del tamano de la primera pagina (dentro de lo que admite PowerPoint).
    fit = min(1.0, _SLIDE_MAX / (max(first.width, first.height) * _EMU_PER_POINT))
    fit = max(fit, _SLIDE_MIN / (min(first.width, first.height) * _EMU_PER_POINT))
    slide_w = int(min(_SLIDE_MAX, max(_SLIDE_MIN, first.width * _EMU_PER_POINT * fit)))
    slide_h = int(min(_SLIDE_MAX, max(_SLIDE_MIN, first.height * _EMU_PER_POINT * fit)))
    deck = Presentation()
    deck.slide_width, deck.slide_height = slide_w, slide_h
    # Sin los datos de la plantilla de python-pptx (autor, fechas de 2013...).
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    props = deck.core_properties
    props.author, props.last_modified_by, props.comments = "", "", ""
    props.title = Path(session.name).stem[:200] if session.name else ""
    props.created = props.modified = now
    props.revision = 1
    blank = deck.slide_layouts[6]
    total = 0
    reduced: list[dict[str, Any]] = []
    for n, pid in enumerate(ids):
        ctx.progress(n, len(ids), _("Exportando la página {page} de {total}", page=n + 1, total=len(ids)))
        page = session.page(pid)
        rect = page.rect
        scale = p.dpi / 72
        limit = math.sqrt(MAX_PIXELS / max(rect.width * rect.height, 1.0)) * 0.995
        if scale > limit:
            scale = limit
            reduced.append({"page": pid, "dpi": int(scale * 72)})
        pix = render_pixmap(session, pid, scale, alpha_channel=False)
        try:
            data = pix.tobytes("jpeg", jpg_quality=88)
        finally:
            del pix
        total += len(data)
        if total > MAX_SLIDE_BYTES:
            raise EngineError("conversion_failed", _("El documento es demasiado grande para exportarlo a PowerPoint. Prueba con menos páginas o menos resolución."))
        slide = deck.slides.add_slide(blank)
        # La imagen, lo mas grande posible dentro de la diapositiva y centrada.
        ratio = min(slide_w / max(rect.width, 1.0), slide_h / max(rect.height, 1.0))
        width, height = int(rect.width * ratio), int(rect.height * ratio)
        slide.shapes.add_picture(io.BytesIO(data), (slide_w - width) // 2, (slide_h - height) // 2, width, height)
        text = page.get_text("text", flags=_TEXT_FLAGS)
        text = text.replace("\r\n", "\n").replace("\r", "\n").translate(_CONTROL).strip()[:MAX_NOTES_CHARS]
        if text:
            slide.notes_slide.notes_text_frame.text = text
    tmp = _local(session, ".pptx")
    try:
        try:
            deck.save(str(tmp))
        except (OSError, ValueError) as exc:
            log.warning("no se pudo escribir la presentacion: %s", type(exc).__name__)
            raise io_error(_("No se pudo preparar el archivo.")) from None
        size, _mtime = session.host.install(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return {"path": dest, "size": size, "pageCount": len(ids), "reduced": reduced}


# ============================================================ pagina web y Markdown

class ExportStructuredParams(DocParams):
    path: PathStr
    pages: PageList | None = None


def _structured(ctx: Ctx, session: DocSession, ids: list[str], *, images: bool) -> list[list[Any]]:
    """Los bloques (titulos, parrafos, listas, tablas...) de cada pagina (structure.py)."""
    from .. import structure

    total = len(ids) * 2
    done = [0]

    def tick() -> None:
        ctx.progress(done[0], total, _("Analizando el documento…"))
        done[0] += 1

    body, levels = structure.font_levels((session.page(pid) for pid in ids), tick)
    budget = [0]
    pages: list[list[Any]] = []
    for pid in ids:
        tick()
        pages.append(structure.page_blocks(session.page(pid), body, levels, images=images, budget=budget))
    return pages


def _write_text_file(session: DocSession, dest: str, suffix: str, text: str) -> int:
    tmp = _local(session, suffix)
    try:
        try:
            with open(tmp, "x", encoding="utf-8", newline="\n") as out:
                out.write(text)
        except OSError as exc:
            raise io_error(_("No se pudo preparar el archivo.")) from exc
        size, _mtime = session.host.install(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return size


@method("tools.exportHtml", ExportStructuredParams)
def tools_export_html(ctx: Ctx, p: ExportStructuredParams) -> dict[str, Any]:
    """Una pagina web con el texto, los titulos, las listas, las tablas y las imagenes (incrustadas)."""
    from .. import structure

    session = ctx.engine.session(p.doc)
    session.require("copy")
    dest = _destination(session, p.path, ".html")
    ids = _selection(session, p.pages)
    pages = _structured(ctx, session, ids, images=True)
    title = Path(session.name).stem if session.name else _("Documento")
    size = _write_text_file(session, dest, ".html", structure.to_html(pages, structure.clean(title)[:300], language()))
    return {"path": dest, "size": size, "pageCount": len(ids)}


@method("tools.exportMarkdown", ExportStructuredParams)
def tools_export_markdown(ctx: Ctx, p: ExportStructuredParams) -> dict[str, Any]:
    """Un archivo Markdown con el texto, los titulos, las listas, las tablas y los enlaces (sin imagenes)."""
    from .. import structure

    session = ctx.engine.session(p.doc)
    session.require("copy")
    dest = _destination(session, p.path, ".md")
    ids = _selection(session, p.pages)
    pages = _structured(ctx, session, ids, images=False)
    size = _write_text_file(session, dest, ".md", structure.to_markdown(block for blocks in pages for block in blocks))
    return {"path": dest, "size": size, "pageCount": len(ids)}


# ============================================================================ ODT

class ExportOdtParams(DocParams):
    path: PathStr


MAX_ODT_BYTES = 1024**3


@method("tools.exportOdt", ExportOdtParams)
def tools_export_odt(ctx: Ctx, p: ExportOdtParams) -> dict[str, Any]:
    """Convierte el documento a OpenDocument (.odt): primero a Word, como «Exportar a Word», y
    despues x2t (el conversor de Documentos) de Word a ODT. Solo con Molino Suite."""
    from .. import office
    from . import office as office_ops

    session = ctx.engine.session(p.doc)
    session.require("copy")
    dest = _destination(session, p.path, ".odt")
    try:
        piece = office_ops._piece(ctx)
    except EngineError as exc:
        if exc.code == "unsupported":
            raise unsupported(_("Para exportar a OpenDocument hace falta Molino Suite.")) from None
        raise
    work_docx = _word_path(session)
    _doc_id, folder = office_ops._new_folder(ctx)
    try:
        _convert_to_word(ctx, session, work_docx)
        source = folder / "source.docx"
        shutil.copyfile(work_docx, source)
        work_docx.unlink(missing_ok=True)
        out = folder / "salida.odt"
        ctx.progress(0, 0, _("Convirtiendo el documento…"))
        office_ops._convert(ctx, piece, folder, {"m_sFileFrom": source, "m_sFileTo": out, "m_nFormatTo": office.SAVE_FORMATS["word"][".odt"]})
        if not out.is_file() or not 0 < out.stat().st_size <= MAX_ODT_BYTES:
            raise EngineError("conversion_failed", _("No se pudo convertir el documento."))
        size, _mtime = session.host.install(out, dest)
    finally:
        try:
            work_docx.unlink(missing_ok=True)
        except OSError:
            log.warning("no se pudo borrar un temporal de la conversion a Word")
        shutil.rmtree(folder, ignore_errors=True)
    return {"path": dest, "size": size}
