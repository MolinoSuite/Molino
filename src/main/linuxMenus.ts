/**
 * Linux: el menú del botón derecho de los gestores de archivos, el mismo que el
 * del Explorador de Windows (shell/molino-shell.cpp): «Molino PDF ▸ Convertir a
 * PDF, Combinar en un PDF, Comprimir PDF, Proteger con contraseña, Convertir a
 * Word, Firmar». Cada orden abre Molino con ``--molino-accion=<acción>`` y los
 * archivos (explorer.ts).
 *
 * Para Archivos de GNOME (Nautilus, con nautilus-python), Dolphin de KDE, Nemo
 * de Cinnamon y Caja de MATE (con caja-actions). Los pone el .deb o el .rpm en
 * /usr/share (scripts/make-linux.mjs) y, con la AppImage, la propia app en
 * ~/.local/share (appimage.ts): son las mismas carpetas debajo de las dos.
 *
 * Sin importaciones: también lo usa scripts/make-linux.mjs (Node lee TypeScript).
 */

/**
 * Los tipos de archivo que abre cada app: los de sus .desktop (build/linux/apps y
 * appimage.ts). Son los de src/main/formats.ts y officeapps.ts (OPENS): este
 * archivo no importa nada, así que van repetidos aquí.
 */
export const MIME_TYPES = {
  // PDF y lo que Molino PDF convierte a PDF al abrirlo: XPS, libros electrónicos y cómics.
  pdf: [
    'application/pdf',
    'application/oxps',
    'application/vnd.ms-xpsdocument',
    'application/epub+zip',
    'application/x-fictionbook+xml',
    'application/x-mobipocket-ebook',
    'application/vnd.comicbook+zip',
    'application/x-cbz'
  ],
  word: [
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'application/msword',
    'application/vnd.oasis.opendocument.text',
    'application/rtf',
    'text/rtf',
    'application/vnd.ms-word.document.macroEnabled.12',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.template',
    'application/vnd.ms-word.template.macroEnabled.12',
    'application/vnd.oasis.opendocument.text-template',
    'application/vnd.oasis.opendocument.text-flat-xml',
    'text/plain',
    'text/markdown',
    'text/html',
    'application/epub+zip',
    'application/x-fictionbook+xml',
    'application/vnd.apple.pages',
    'application/x-iwork-pages-sffpages'
  ],
  cell: [
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'application/vnd.ms-excel',
    'application/vnd.oasis.opendocument.spreadsheet',
    'text/csv',
    'application/vnd.ms-excel.sheet.macroEnabled.12',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.template',
    'application/vnd.ms-excel.template.macroEnabled.12',
    'application/vnd.ms-excel.sheet.binary.macroEnabled.12',
    'application/vnd.oasis.opendocument.spreadsheet-template',
    'application/vnd.oasis.opendocument.spreadsheet-flat-xml',
    'text/tab-separated-values',
    'application/vnd.apple.numbers',
    'application/x-iwork-numbers-sffnumbers'
  ],
  slide: [
    'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    'application/vnd.ms-powerpoint',
    'application/vnd.oasis.opendocument.presentation',
    'application/vnd.ms-powerpoint.presentation.macroEnabled.12',
    'application/vnd.openxmlformats-officedocument.presentationml.slideshow',
    'application/vnd.ms-powerpoint.slideshow.macroEnabled.12',
    'application/vnd.openxmlformats-officedocument.presentationml.template',
    'application/vnd.ms-powerpoint.template.macroEnabled.12',
    'application/vnd.oasis.opendocument.presentation-template',
    'application/vnd.oasis.opendocument.presentation-flat-xml',
    'application/vnd.apple.keynote',
    'application/x-iwork-keynote-sffkey'
  ]
}

/** DjVu: lo abre Molino PDF de Molino Suite (lo convierte el conversor de Documentos). */
export const DJVU_MIME = ['image/vnd.djvu', 'image/x-djvu']

/**
 * Lo que no se elige como predeterminado al pulsar «Usar como predeterminada»
 * (linuxDesktop.ts): el texto y las páginas web son de otros programas, y los
 * libros electrónicos los abre también Molino PDF. Siguen en «Abrir con».
 */
const NOT_DEFAULT = new Set(['text/plain', 'text/markdown', 'text/html', 'text/tab-separated-values', 'application/epub+zip', 'application/x-fictionbook+xml'])

/** Los tipos de los que cada app se hace la predeterminada: Molino PDF, solo los PDF. */
export const DEFAULT_MIME_TYPES = {
  pdf: ['application/pdf'],
  word: MIME_TYPES.word.filter((type) => !NOT_DEFAULT.has(type)),
  cell: MIME_TYPES.cell.filter((type) => !NOT_DEFAULT.has(type)),
  slide: MIME_TYPES.slide.filter((type) => !NOT_DEFAULT.has(type))
}

/** El menú del botón derecho, como el de Windows (shell/molino-shell.cpp). */
const IMAGE_MIME = ['image/png', 'image/jpeg', 'image/tiff', 'image/bmp', 'image/gif', 'image/webp', 'image/avif', 'image/jp2']
const IMAGE_EXT = ['png', 'jpg', 'jpeg', 'tif', 'tiff', 'bmp', 'gif', 'webp', 'avif', 'jp2']
/** Lo que el motor de los PDF convierte por sí mismo (como una imagen): XPS, libros, cómics y dibujos SVG. */
const DOCUMENT_MIME = [...MIME_TYPES.pdf.filter((type) => type !== 'application/pdf'), 'image/svg+xml']
const DOCUMENT_EXT = ['xps', 'oxps', 'epub', 'fb2', 'mobi', 'cbz', 'svg']
/**
 * Lo que convierten Documentos, Hojas y Presentaciones (y el DjVu): solo con
 * Molino Suite. Sin el texto, el Markdown, las páginas web ni .key (formats.ts,
 * NOT_IN_MENUS): el menú saldría en cada archivo de texto o de clave del equipo.
 */
const NOT_IN_MENUS_MIME = new Set(['text/plain', 'text/markdown', 'text/html', 'application/vnd.apple.keynote', 'application/x-iwork-keynote-sffkey'])
const OFFICE_MIME = [...MIME_TYPES.word, ...MIME_TYPES.cell, ...MIME_TYPES.slide, ...DJVU_MIME].filter((type) => !NOT_IN_MENUS_MIME.has(type))
const OFFICE_EXT = [
  'docx', 'doc', 'odt', 'rtf', 'docm', 'dotx', 'dotm', 'ott', 'fodt', 'pages',
  'xlsx', 'xls', 'ods', 'csv', 'xlsm', 'xltx', 'xltm', 'xlsb', 'ots', 'fods', 'tsv', 'numbers',
  'pptx', 'ppt', 'odp', 'pptm', 'ppsx', 'ppsm', 'potx', 'potm', 'otp', 'fodp',
  'djvu', 'djv'
]

type Count = 'any' | 'many' | 'one'

interface Command {
  /** Lo que recibe Molino: ``--molino-accion=<arg>``. */
  arg: string
  es: string
  en: string
  /** Para qué archivos: imágenes, documentos y de oficina ('convert'), todos ('all') o PDF ('pdf'). */
  takes: 'convert' | 'all' | 'pdf'
  count: Count
}

const COMMANDS: Command[] = [
  { arg: 'pdf', es: 'Convertir a PDF', en: 'Convert to PDF', takes: 'convert', count: 'any' },
  { arg: 'combinar', es: 'Combinar en un PDF', en: 'Combine into one PDF', takes: 'all', count: 'many' },
  { arg: 'comprimir', es: 'Comprimir PDF', en: 'Compress PDF', takes: 'pdf', count: 'one' },
  { arg: 'proteger', es: 'Proteger con contraseña', en: 'Protect with a password', takes: 'pdf', count: 'one' },
  { arg: 'word', es: 'Convertir a Word', en: 'Convert to Word', takes: 'pdf', count: 'one' },
  { arg: 'firmar', es: 'Firmar', en: 'Sign', takes: 'pdf', count: 'one' }
]

const TITLE = 'Molino PDF'

export interface MenuFile {
  /** Dónde va, debajo de /usr/share o de ~/.local/share. */
  path: string
  text: string
  /** Dolphin solo lee los de ~/.local/share si se pueden ejecutar. */
  mode: number
}

/**
 * La ruta o el nombre del programa como argumento de Exec de un .desktop
 * (especificación de freedesktop): entre comillas con «"», «`», «$» y la barra
 * invertida escapados; después, como todo valor de texto del archivo, cada
 * barra invertida doblada; y «%» como «%%».
 */
export function execQuote(path: string): string {
  const quoted = `"${path.replace(/[\\"`$]/g, (c) => `\\${c}`)}"`
  return quoted.replace(/\\/g, '\\\\').replace(/%/g, '%%')
}

/** Para los que leen Exec como una línea de órdenes (Nemo y Caja): entre comillas simples; «%» como «%%». */
function shellQuote(path: string): string {
  return `'${path.replace(/'/g, `'\\''`)}'`.replace(/%/g, '%%')
}

function mimes(takes: Command['takes'], office: boolean): string[] {
  const all = [...IMAGE_MIME, ...DOCUMENT_MIME, ...(office ? OFFICE_MIME : [])]
  if (takes === 'pdf') return ['application/pdf']
  // Sin repetir (los libros electrónicos están en las dos listas).
  return [...new Set(takes === 'all' ? ['application/pdf', ...all] : all)]
}

/** Dolphin: un archivo por cada grupo de órdenes que comparten tipos y número de archivos; todos en el submenú «Molino PDF». */
function dolphin({ id, icon, command, office }: Options): MenuFile[] {
  const groups: { name: string; takes: Command['takes']; count: Count }[] = [
    { name: 'convert', takes: 'convert', count: 'any' },
    { name: 'combine', takes: 'all', count: 'many' },
    { name: 'pdf', takes: 'pdf', count: 'one' }
  ]
  return groups.map((group) => {
    const chosen = COMMANDS.filter((c) => c.takes === group.takes && c.count === group.count)
    const lines = [
      '[Desktop Entry]',
      'Type=Service',
      'ServiceTypes=KonqPopupMenu/Plugin',
      `MimeType=${mimes(group.takes, office).join(';')};`,
      `Actions=${chosen.map((c) => c.arg).join(';')};`,
      `X-KDE-Submenu=${TITLE}`,
      ...(group.count === 'many' ? ['X-KDE-MinNumberOfUrls=2'] : []),
      ...(group.count === 'one' ? ['X-KDE-MinNumberOfUrls=1', 'X-KDE-MaxNumberOfUrls=1'] : []),
      `Icon=${icon}`,
      ''
    ]
    for (const c of chosen) {
      lines.push(`[Desktop Action ${c.arg}]`, `Name=${c.en}`, `Name[es]=${c.es}`, `Icon=${icon}`, `Exec=${execQuote(command)} --molino-accion=${c.arg} %F`, '')
    }
    return { path: `kio/servicemenus/${id}-${group.name}.desktop`, text: lines.join('\n'), mode: 0o755 }
  })
}

/** Nemo: una acción por orden (no tiene submenús). */
function nemo({ id, icon, command, office }: Options): MenuFile[] {
  const selection: Record<Count, string> = { any: 'notnone', many: 'm', one: 's' }
  return COMMANDS.map((c) => ({
    path: `nemo/actions/${id}-${c.arg}.nemo_action`,
    text: [
      '[Nemo Action]',
      'Active=true',
      `Name=${TITLE}: ${c.en}`,
      `Name[es]=${TITLE}: ${c.es}`,
      `Comment=${c.en}`,
      `Comment[es]=${c.es}`,
      `Exec=${shellQuote(command)} --molino-accion=${c.arg} %F`,
      `Icon-Name=${icon}`,
      `Selection=${selection[c.count]}`,
      `Mimetypes=${mimes(c.takes, office).join(';')};`,
      ''
    ].join('\n'),
    mode: 0o644
  }))
}

/** Caja (con caja-actions): las acciones de la especificación FileManager-Actions, en un menú «Molino PDF». */
function caja({ id, icon, command, office }: Options): MenuFile[] {
  const count: Record<Count, string> = { any: '>0', many: '>1', one: '=1' }
  const files: MenuFile[] = COMMANDS.map((c) => ({
    path: `file-manager/actions/${id}-${c.arg}.desktop`,
    text: [
      '[Desktop Entry]',
      'Type=Action',
      `Name=${c.en}`,
      `Name[es]=${c.es}`,
      `Icon=${icon}`,
      'Profiles=main;',
      '',
      '[X-Action-Profile main]',
      `MimeTypes=${mimes(c.takes, office).join(';')};`,
      `SelectionCount=${count[c.count]}`,
      'Schemes=file;',
      `Exec=${shellQuote(command)} --molino-accion=${c.arg} %F`,
      ''
    ].join('\n'),
    mode: 0o644
  }))
  files.push({
    path: `file-manager/actions/${id}-menu.desktop`,
    text: ['[Desktop Entry]', 'Type=Menu', `Name=${TITLE}`, `Icon=${icon}`, `ItemsList=${COMMANDS.map((c) => `${id}-${c.arg}`).join(';')};`, ''].join('\n'),
    mode: 0o644
  })
  return files
}

/** Archivos de GNOME (Nautilus): una extensión de nautilus-python con el submenú «Molino PDF». */
function nautilus({ id, icon, command, office, nautilusSkipIf: skipIf = null }: Options): MenuFile {
  // Un valor de Python: el texto JSON vale para cadenas y listas; null es None.
  const py = (value: unknown): string => (value === null ? 'None' : JSON.stringify(value))
  const commands = COMMANDS.map((c) => `    (${py(c.arg)}, ${py(c.es)}, ${py(c.en)}, ${py(c.takes)}, ${py(c.count)}),`).join('\n')
  const text = `# Molino PDF: el menú del botón derecho de Archivos (Nautilus), con nautilus-python.
# Lo pone el paquete de Molino o su AppImage (src/main/linuxMenus.ts); no lee los
# archivos, solo mira sus extensiones, y abre Molino con la orden elegida.
import os
import subprocess

import gi

try:
    gi.require_version("Nautilus", "4.0")
except ValueError:
    gi.require_version("Nautilus", "3.0")
from gi.repository import GObject, Nautilus  # noqa: E402

COMMAND = ${py(command)}
IMAGES = ${py([...IMAGE_EXT, ...DOCUMENT_EXT].map((e) => `.${e}`))}
OFFICE = ${py(office ? OFFICE_EXT.map((e) => `.${e}`) : [])}
# Molino PDF suelto no repite el menú si también está el de Molino Suite.
SKIP_IF = ${py(skipIf)}
COMMANDS = [
${commands}
]


def _spanish():
    for name in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(name)
        if value:
            return value.split(":")[0].startswith("es")
    return False


def _kind(path):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        return "pdf"
    if ext in IMAGES or ext in OFFICE:
        return "convert"
    return None


def _shown(kinds):
    n = len(kinds)
    if n == 0 or n > 100 or None in kinds:
        return []
    shown = []
    for arg, es, en, takes, count in COMMANDS:
        if takes == "convert" and "pdf" not in kinds:
            ok = True
        elif takes == "all":
            ok = n >= 2
        elif takes == "pdf":
            ok = n == 1 and kinds[0] == "pdf"
        else:
            ok = False
        if ok and (count != "many" or n >= 2):
            shown.append((arg, es if _spanish() else en))
    return shown


class MolinoMenu(GObject.GObject, Nautilus.MenuProvider):
    def get_file_items(self, *args):
        if SKIP_IF and os.path.exists(SKIP_IF):
            return []
        paths = []
        for item in args[-1]:
            location = item.get_location()
            path = location.get_path() if location is not None else None
            if path is None or item.is_directory():
                return []
            paths.append(path)
        shown = _shown([_kind(p) for p in paths])
        if not shown:
            return []
        top = Nautilus.MenuItem(name="${id}::menu", label=${py(TITLE)}, icon=${py(icon)})
        menu = Nautilus.Menu()
        top.set_submenu(menu)
        for arg, label in shown:
            entry = Nautilus.MenuItem(name="${id}::" + arg, label=label)
            entry.connect("activate", self._run, arg, paths)
            menu.append_item(entry)
        return [top]

    def get_background_items(self, *args):
        return []

    def _run(self, _item, arg, paths):
        subprocess.Popen(
            [COMMAND, "--molino-accion=" + arg, *paths],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
`
  return { path: `nautilus-python/extensions/${id}.py`, text, mode: 0o644 }
}

export interface Options {
  /** «molino-pdf» o «molino-suite»: los nombres de los archivos. */
  id: string
  /** El icono de Molino PDF (en la Suite, «molino-suite-pdf»). */
  icon: string
  /** El programa que se abre: en los paquetes, el de /usr/bin; en la AppImage, su ruta. */
  command: string
  /** Si este Molino convierte documentos de oficina (Molino Suite). */
  office: boolean
  /** La extensión de Nautilus que hace innecesaria esta (la de la Suite, para Molino PDF). */
  nautilusSkipIf?: string | null
}

/** Los archivos del menú para cada gestor de archivos. */
export function fileManagerMenus(options: Options): MenuFile[] {
  return [...dolphin(options), ...nemo(options), ...caja(options), nautilus(options)]
}
