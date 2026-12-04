/**
 * Los tipos de archivo que Molino PDF abre además de los PDF: los convierte a
 * PDF al abrirlos (un documento nuevo, sin guardar). Los de Documentos, Hojas y
 * Presentaciones están en officeapps.ts (OPENS).
 *
 * Los usan el diálogo de abrir, la línea de órdenes, «Convertir a PDF» y
 * «Combinar en un PDF» (menú del botón derecho, en Windows: shell/molino-shell.cpp,
 * y en Linux: linuxMenus.ts) y los tipos de archivo de los paquetes
 * (build/appx-manifest/extensions.xml, build/suite/AppxManifest.xml,
 * electron-builder.yml). Si cambia una lista, hay que cambiarlos también.
 */

/** Imágenes: un PDF con una página por imagen (doc.fromImages). */
export const IMAGE_EXTENSIONS = ['png', 'jpg', 'jpeg', 'tif', 'tiff', 'bmp', 'gif', 'webp', 'avif', 'jp2']

/**
 * Documentos que convierte a PDF el motor de los PDF (MuPDF), sin hacer falta
 * Documentos: XPS, libros electrónicos, cómics, dibujos SVG y texto. En Molino
 * PDF se convierten siempre a PDF, aunque Documentos también abra algunos
 * (.epub, .fb2, .txt): quien los abre desde Molino PDF quiere un PDF.
 */
export const PDF_DOCUMENT_EXTENSIONS = ['xps', 'oxps', 'epub', 'fb2', 'mobi', 'cbz', 'svg', 'txt']

/** DjVu (libros escaneados): lo convierte a PDF el conversor de Documentos, así que hace falta Molino Suite. */
export const DJVU_EXTENSIONS = ['djvu', 'djv']

/**
 * Lo que no sale en el menú del botón derecho aunque Molino lo convierta: texto
 * y páginas web (saldría en cada archivo de texto del equipo) y .key (Keynote,
 * pero también las claves de cifrado; además, de Keynote se lee poco). Se
 * abren igual desde Molino y con «Abrir con».
 */
export const NOT_IN_MENUS = ['txt', 'md', 'markdown', 'html', 'htm', 'key']
