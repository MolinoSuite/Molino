"""Conversion a PDF de XPS, libros electronicos, comics, SVG y texto, en un proceso
aparte; y la de Markdown, en los dos sentidos (ver ``MARKDOWN_JOBS``).

Se lanza como ``python -m molino_engine --convert-worker <origen.tipo> <destino.pdf>``
(o el ejecutable empaquetado con los mismos argumentos). Con el motor aislado lo
lanza el intermediario, aislado igual que el motor (ver ``Broker._convert``).

Va aparte porque quien compone el libro o pinta el SVG es MuPDF, con datos de
fuera, y hay archivos pequenos que bastan para tenerlo horas trabajando (un SVG
con ``<use>`` anidados), agotar su memoria o tumbarlo (un FB2 con miles de
secciones una dentro de otra). Aqui eso solo cuesta este proceso: se mata al
pasar el tiempo maximo o al cancelar, tiene un limite de memoria, y el motor y
los documentos que ya estaban abiertos siguen como estaban (A10:2025).

El motor ya ha comprobado el archivo (``documents.check_document``); aqui solo se
convierte. El tipo lo dice la extension del origen, que pone el motor.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_FAILED = 4  # danado o no se puede leer
# Los demas motivos (documents.REASONS): el motor cuenta cada uno con su mensaje.
EXIT_FOR_REASON = {"pages": 5, "password": 6, "empty": 7, "big": 8, "tables": 10, "signed": 11, "locked": 13}
EXIT_TIMEOUT = 9  # lo devuelve quien lo lanza, al matarlo por tardar demasiado

KINDS = ("xps", "epub", "fb2", "mobi", "cbz", "svg", "txt")
# Y Markdown (markdown.py), en los dos sentidos: un .md (en UTF-8) a .docx al
# abrirlo en Documentos, y el .docx que escribe x2t a .md al guardarlo. Tambien
# aparte: markdown-it no se puede parar a mitad y hay textos que lo tienen
# minutos trabajando.
MARKDOWN_JOBS = {"md": ".docx", "docx": ".md"}
# Y un PDF comprimido con Brotli, reescrito sin Brotli (brotli_pdf.py): el MuPDF de
# Molino PDF no debe descomprimirlo nunca (brotli_guard.py), y aqui ni se carga.
BROTLI_KIND = "brotli"
MAX_PDF_BYTES = 1024**3
MAX_MARKDOWN_BYTES = 256 * 1024**2


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        return EXIT_USAGE
    source, dest = argv
    # Las rutas las fija el motor (su carpeta privada de trabajo); aun asi se
    # comprueba lo minimo antes de pasarselas a MuPDF.
    if not (os.path.isabs(source) and os.path.isabs(dest)):
        return EXIT_USAGE
    kind = Path(source).suffix.lower().lstrip(".")
    wanted = MARKDOWN_JOBS.get(kind, ".pdf" if kind in KINDS or kind == BROTLI_KIND else None)
    if wanted is None or not dest.lower().endswith(wanted) or not os.path.isfile(source) or os.path.exists(dest):
        return EXIT_USAGE

    # Nada de lo que escriban las bibliotecas debe salir de aqui: sus mensajes
    # pueden citar contenido del documento (A09:2025).
    from .discard import text_sink

    sys.stdout = sys.stderr = text_sink()
    logging.disable(logging.CRITICAL)

    if kind in MARKDOWN_JOBS:
        return _markdown(Path(source), Path(dest), kind)
    if kind == BROTLI_KIND:
        return _brotli(Path(source), dest)

    import pymupdf

    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    from . import documents, paint_guard

    paint_guard.install()  # el mismo freno que en el motor al pintar (ver paint_guard.py)
    try:
        out = documents.to_pdf(Path(source), kind)
        try:
            data = out.tobytes(garbage=3, deflate=True)
        finally:
            out.close()
    except documents.ConversionError as exc:
        return EXIT_FOR_REASON.get(exc.reason, EXIT_FAILED)
    except Exception:  # noqa: BLE001 - cualquier otro fallo: danado
        return EXIT_FAILED
    if not data.startswith(b"%PDF-"):
        return EXIT_FAILED
    if len(data) > MAX_PDF_BYTES:
        return EXIT_FOR_REASON["big"]
    return _write(dest, data)


def _markdown(source: Path, dest: Path, kind: str) -> int:
    """Un .md (UTF-8) a .docx, o un .docx a .md (markdown.py)."""
    import io

    from . import markdown

    try:
        if kind == "md":
            out = io.BytesIO()
            markdown.markdown_to_docx(source.read_bytes().decode("utf-8"), out)
            data = out.getvalue()
        else:
            data = markdown.docx_to_markdown(source).encode("utf-8")
    except markdown.MarkdownError:
        return EXIT_FOR_REASON["tables"]
    except Exception:  # noqa: BLE001 - cualquier otro fallo (tambien la falta de memoria o de pila)
        return EXIT_FAILED
    if len(data) > MAX_MARKDOWN_BYTES:
        return EXIT_FOR_REASON["big"]
    return _write(str(dest), data)


def _brotli(source: Path, dest: str) -> int:
    """Un PDF con Brotli, reescrito sin Brotli (brotli_pdf.py). Sin MuPDF: no se importa."""
    from . import brotli_pdf

    try:
        data = brotli_pdf.rewrite(source)
    except brotli_pdf.RewriteError as exc:
        return EXIT_FOR_REASON.get(exc.reason, EXIT_FAILED)
    except Exception:  # noqa: BLE001 - cualquier otro fallo (tambien la falta de memoria)
        return EXIT_FAILED
    if not data.startswith(b"%PDF-"):
        return EXIT_FAILED
    if len(data) > MAX_PDF_BYTES:
        return EXIT_FOR_REASON["big"]
    return _write(dest, data)


def _write(dest: str, data: bytes) -> int:
    try:
        # Modo exclusivo: nunca se escribe sobre algo que ya estuviera ahi.
        with open(dest, "xb") as fh:
            fh.write(data)
    except OSError:
        return EXIT_FAILED
    return EXIT_OK
