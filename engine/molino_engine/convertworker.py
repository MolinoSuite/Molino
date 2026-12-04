"""Conversion a PDF de XPS, libros electronicos, comics, SVG y texto, en un proceso aparte.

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
EXIT_FOR_REASON = {"pages": 5, "password": 6, "empty": 7, "big": 8}
EXIT_TIMEOUT = 9  # lo devuelve quien lo lanza, al matarlo por tardar demasiado

KINDS = ("xps", "epub", "fb2", "mobi", "cbz", "svg", "txt")
MAX_PDF_BYTES = 1024**3


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        return EXIT_USAGE
    source, dest = argv
    # Las rutas las fija el motor (su carpeta privada de trabajo); aun asi se
    # comprueba lo minimo antes de pasarselas a MuPDF.
    if not (os.path.isabs(source) and os.path.isabs(dest)):
        return EXIT_USAGE
    kind = Path(source).suffix.lower().lstrip(".")
    if kind not in KINDS or not dest.lower().endswith(".pdf") or not os.path.isfile(source) or os.path.exists(dest):
        return EXIT_USAGE

    # Nada de lo que escriban las bibliotecas debe salir de aqui: sus mensajes
    # pueden citar contenido del documento (A09:2025).
    from .discard import text_sink

    sys.stdout = sys.stderr = text_sink()
    logging.disable(logging.CRITICAL)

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
    try:
        # Modo exclusivo: nunca se escribe sobre algo que ya estuviera ahi.
        with open(dest, "xb") as fh:
            fh.write(data)
    except OSError:
        return EXIT_FAILED
    return EXIT_OK
