import { randomBytes } from 'node:crypto'
import { existsSync, mkdirSync, rmSync, writeFileSync } from 'node:fs'
import { readFile, stat, writeFile } from 'node:fs/promises'
import { crc32, deflateSync } from 'node:zlib'
import { basename, dirname, extname, join, normalize, parse, resolve, sep } from 'node:path'
import { app, BrowserWindow, clipboard, dialog, ipcMain, nativeImage, session as sessions, shell, type IpcMainEvent, type IpcMainInvokeEvent, type Session, type WebContents } from 'electron'
import { EngineError, type EngineClient } from './engine'
import { fmt, L, lang, locale } from './i18n'
import { setOfficeSession } from './security'
import { log } from './log'
import { type OfficePiece, openOfficeLegal, pieceVersion } from './office'
import { isStoreApp } from './appx'
import type { OfficeAsk, OfficeMergeMode, OfficeOtherDocument, OfficeTabs } from '@shared/officeui'
import type { OfficeTheme } from '@shared/officeThemes'
import { fontAvailable } from '@shared/metricFonts'
import { installFonts, lookupFont } from './fontcatalog'
import { appIcon, officeKindOf, OPENS, TEMPLATE_DOCUMENT, windowDetails } from './officeapps'
import { cleanFontIndex, fontAllowed, fontKey, ownFontsDir } from './officefonts'
import { configureOffice } from './officeconfig'
import { themedTemplate } from './officethemes'
import { OfficePresenter } from './officepresenter'
import { OfficePrint } from './officeprint'
import type { PrintService } from './print'

/**
 * Las ventanas de Documentos, Hojas y Presentaciones: una por app, con una
 * pestaña por documento.
 *
 * Cada ventana es la interfaz de Molino (React, ``office.html``) con una pestaña
 * por documento; cada pestaña es un marco (``frame.html``) que arranca el
 * editor de ONLYOFFICE (la pieza, office.ts) con su interfaz oculta. La
 * interfaz de Molino maneja el editor por su API (renderer/src/office/engine.ts).
 * En Presentaciones, la vista del moderador es otra ventana de Molino, con su
 * propia página (presenter.html; officepresenter.ts).
 *
 * Todo corre aparte de Molino PDF:
 * - **su propia sesión**, en memoria, que solo deja pedir ``molino://office/``
 *   (y ``data:`` o ``blob:``): ni red ni la interfaz de Molino PDF;
 * - **su propio anfitrión**, ``molino://office/``, que solo sirve la interfaz,
 *   la pieza, el índice de fuentes, las fuentes que lista (y que están en una
 *   carpeta de fuentes), el puente y las imágenes de los documentos abiertos.
 *   Un documento con letras incrustadas que no están en el equipo tiene su
 *   propio índice, con ellas (del motor: docfonts.py), solo para su editor;
 * - **sandbox, sin Node, contexto aislado**, sin navegar ni abrir ventanas;
 * - **canales** (preload/office.ts) que solo dan acceso a los documentos de su
 *   ventana: los de la interfaz, solo desde su página; los del puente, solo
 *   desde un editor. Las rutas del usuario se quedan en este proceso.
 *
 * Los editores necesitan scripts en línea, ``eval`` y WebAssembly, así que su
 * política de contenido es más abierta; la de la interfaz de Molino es la
 * estricta de Molino PDF. Los documentos se abren, guardan y exportan en el
 * motor aislado (ops/office.py), con x2t dentro de su AppContainer.
 */

const PARTITION = 'molino-office'
const HOST = 'office'
const ORIGIN = `molino://${HOST}`
const UI_PAGE = `${ORIGIN}/__molino__/ui/office.html`
/** La vista del moderador de Presentaciones (officepresenter.ts): una página de Molino en su propia ventana. */
const PRESENTER_PAGE = `${ORIGIN}/__molino__/ui/presenter.html`
export type Kind = 'word' | 'cell' | 'slide'

export function isOfficeFile(path: string): boolean {
  return officeKindOf(path) !== null
}

/**
 * Códigos de formato de x2t con los que el editor pide guardar y las
 * extensiones de cada uno (ver office.py, SAVE_FORMATS): el CSV también es
 * .tsv (con tabuladores) y el Markdown, .md o .markdown. Lo que se abre pero
 * no se escribe (.doc, .html, .epub, .pages, .fodt…) se guarda como .docx,
 * .xlsx o .pptx («Guardar» pregunta dónde).
 */
const SAVE_FORMATS: Record<Kind, Record<number, string[]>> = {
  word: { 65: ['.docx'], 67: ['.odt'], 68: ['.rtf'], 69: ['.txt'], 75: ['.docm'], 76: ['.dotx'], 77: ['.dotm'], 79: ['.ott'], 92: ['.md', '.markdown'] },
  cell: { 257: ['.xlsx'], 258: ['.xls'], 259: ['.ods'], 260: ['.csv', '.tsv'], 261: ['.xlsm'], 262: ['.xltx'], 263: ['.xltm'], 264: ['.xlsb'], 266: ['.ots'] },
  slide: { 129: ['.pptx'], 131: ['.odp'], 132: ['.ppsx'], 133: ['.pptm'], 134: ['.ppsm'], 135: ['.potx'], 136: ['.potm'], 138: ['.otp'] }
}
/** Los formatos que se guardan con contraseña (los de Office; en el motor, office.ENCRYPTABLE). */
const ENCRYPTABLE = ['.docx', '.docm', '.dotx', '.dotm', '.xlsx', '.xlsm', '.xltx', '.xltm', '.pptx', '.pptm', '.ppsx', '.ppsm', '.potx', '.potm']
/** Las extensiones en las que se puede guardar un documento de una app (las de «Guardar como»). */
function editableSuffixes(kind: Kind): string[] {
  return Object.values(SAVE_FORMATS[kind]).flat()
}
/** La extensión de un código de formato: la del documento si es una de las suyas (.tsv en un CSV), si no, la primera. */
function suffixOf(kind: Kind, format: number, current: string): string | undefined {
  const suffixes = SAVE_FORMATS[kind][format]
  return suffixes ? (suffixes.includes(current) ? current : suffixes[0]) : undefined
}
/**
 * Cómo se pide cada formato al editor para «Guardar como» (asc_DownloadAs,
 * window.Asc.c_oAscFileType). El .tsv es un CSV (el motor pone el tabulador).
 */
const DOWNLOAD_FORMATS: Record<string, string> = {
  docx: 'DOCX', odt: 'ODT', rtf: 'RTF', txt: 'TXT', docm: 'DOCM', dotx: 'DOTX', dotm: 'DOTM', ott: 'OTT', md: 'MD', markdown: 'MD',
  xlsx: 'XLSX', xls: 'XLS', ods: 'ODS', csv: 'CSV', tsv: 'CSV', xlsm: 'XLSM', xltx: 'XLTX', xltm: 'XLTM', xlsb: 'XLSB', ots: 'OTS',
  pptx: 'PPTX', odp: 'ODP', ppsx: 'PPSX', pptm: 'PPTM', ppsm: 'PPSM', potx: 'POTX', potm: 'POTM', otp: 'OTP'
}
const DEFAULT_SUFFIX: Record<Kind, string> = { word: '.docx', cell: '.xlsx', slide: '.pptx' }
/**
 * La portada de un vídeo o un audio insertado (la imagen que se ve en la
 * diapositiva hasta que se reproduce): un PNG sencillo, hecho aquí, con el
 * símbolo de reproducir (vídeo) o de un altavoz (audio).
 */
function mediaPoster(kind: 'video' | 'audio', media: string): Buffer {
  const video = kind === 'video'
  const width = video ? 320 : 96
  const height = video ? 180 : 96
  const back = video ? [31, 36, 48] : [224, 106, 26]
  const raw = Buffer.alloc((width * 3 + 1) * height)
  for (let y = 0; y < height; y++) {
    const row = y * (width * 3 + 1)
    raw[row] = 0
    for (let x = 0; x < width; x++) {
      let white = false
      if (video) {
        // Un triángulo de reproducir en el centro.
        const cx = x - (width / 2 - 14)
        const cy = Math.abs(y - height / 2)
        white = cx >= 0 && cx <= 34 && cy <= 22 - (cx * 22) / 34
      } else {
        // Un altavoz: el cuerpo y la bocina.
        const body = x >= 28 && x <= 40 && y >= 38 && y <= 58
        const horn = x > 40 && x <= 60 && Math.abs(y - 48) <= 10 + ((x - 40) * 14) / 20
        white = body || horn
      }
      const color = white ? [255, 255, 255] : back
      raw.set(color, row + 1 + x * 3)
    }
  }
  const chunk = (type: string, data: Buffer): Buffer => {
    const length = Buffer.alloc(4)
    length.writeUInt32BE(data.length)
    const body = Buffer.concat([Buffer.from(type, 'latin1'), data])
    const crc = Buffer.alloc(4)
    crc.writeUInt32BE(crc32(body) >>> 0)
    return Buffer.concat([length, body, crc])
  }
  const header = Buffer.alloc(13)
  header.writeUInt32BE(width, 0)
  header.writeUInt32BE(height, 4)
  header[8] = 8
  header[9] = 2
  const note = chunk('tEXt', Buffer.from(`molino-media\u0000${media}`, 'latin1'))
  return Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), chunk('IHDR', header), note, chunk('IDAT', deflateSync(raw)), chunk('IEND', Buffer.alloc(0))])
}

/**
 * Combinar correspondencia: como mucho tantas copias en archivos sueltos de una
 * vez, y lo que puede ocupar cada copia que da el editor (texto en base64).
 */
const MERGE_MAX_FILES = 500
const MERGE_MAX_DATA = 256 * 1024 * 1024
/** Así empieza una copia del editor: «DOCY;v5;<bytes>;» (el motor la comprueba entera). */
const EDITOR_COPY = /^DOCY;v\d{1,3};\d{1,10};/
/** Comparar o combinar con un archivo: los documentos de texto que se pueden elegir. */
const COMPARE_SUFFIXES = ['.docx', '.docm', '.dotx', '.dotm', '.doc', '.dot', '.odt', '.ott', '.rtf']
/** Lo que no se abre en Documentos sin el aislamiento del motor (ver ``open``; lo hace cumplir el intermediario, aquí solo se avisa antes). */
const NEEDS_ISOLATION = new Set(['.html', '.htm', '.epub', '.fb2'])

/**
 * El nombre (sin extensión) de una copia: sin lo que Windows no admite en un
 * nombre de archivo ni nombres reservados (CON, PRN…); null si no queda nada.
 * La interfaz los propone; aquí se vuelven a limpiar y el motor, otra vez.
 */
export function cleanStem(raw: string): string | null {
  const text = raw
    .replace(/[<>:"/\\|?*\u0000-\u001f\u007f]/g, '_')
    .replace(/\s+/g, ' ')
    .replace(/^[ .]+/, '')
    .slice(0, 120)
    .replace(/[ .]+$/, '')
  if (!text || /^(con|prn|aux|nul|com[1-9]|lpt[1-9])$/i.test(text.split('.')[0])) return null
  return text
}

/** Combinar correspondencia: lo que se está creando (las rutas se quedan en este proceso). */
interface MergeJob {
  win: AppWindow
  doc: string
  mode: OfficeMergeMode
  suffix: '.docx' | '.pdf'
  /** «single» e «print»: el archivo; «files»: la carpeta. */
  target: string
  /** «files»: el nombre de cada copia y si se reemplazan las que ya estén (lo dijo el usuario). */
  names: string[]
  replace: boolean
  /** Las copias ya pedidas (cada una, una vez) y lo que se ha escrito. */
  done: Set<number>
  written: string[]
  /** La petición al motor en curso, para cancelarla. */
  request: number | null
}

/** Una contraseña de documento: texto de 1 a 255 caracteres, sin caracteres de control. */
function validPassword(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0 && value.length <= 255 && !/[\u0000-\u001f\u007f]/.test(value)
}

/**
 * Las plantillas para empezar de cada app (resources/templates/<idioma>/). Sin
 * archivo en un idioma, no sale en él (el desistimiento es de la ley de consumo
 * europea: solo en español). Los grupos de la pantalla de inicio: OfficeStart.tsx.
 */
const TEMPLATES: Record<Kind, { id: string; file: { es: string; en: string | null } }[]> = {
  word: [
    { id: 'letter', file: { es: 'carta.docx', en: 'letter.docx' } },
    { id: 'resume', file: { es: 'curriculum.docx', en: 'resume.docx' } },
    { id: 'request', file: { es: 'solicitud.docx', en: 'request.docx' } },
    { id: 'authorization', file: { es: 'autorizacion.docx', en: 'authorization.docx' } },
    { id: 'complaint', file: { es: 'reclamacion.docx', en: 'complaint.docx' } },
    { id: 'withdrawal', file: { es: 'desistimiento.docx', en: null } },
    { id: 'cancellation', file: { es: 'baja-servicio.docx', en: 'cancellation.docx' } },
    { id: 'services', file: { es: 'contrato-servicios.docx', en: 'service-agreement.docx' } }
  ],
  cell: [
    { id: 'invoice', file: { es: 'factura.xlsx', en: 'invoice.xlsx' } },
    { id: 'quote', file: { es: 'presupuesto.xlsx', en: 'quote.xlsx' } },
    { id: 'ledger', file: { es: 'libro-ingresos-gastos.xlsx', en: 'income-expenses.xlsx' } },
    { id: 'budget', file: { es: 'presupuesto-domestico.xlsx', en: 'household-budget.xlsx' } }
  ],
  slide: [{ id: 'presentation', file: { es: 'presentacion.pptx', en: 'presentation.pptx' } }]
}

/**
 * «Guardar como PDF» (y PDF/A) y «Archivo → Exportar»: una copia; el documento
 * abierto sigue siendo el de antes (exportDoc). En el motor, office.SAVE_FORMATS.
 */
const EXPORT_SUFFIXES: Record<Kind, Record<string, string>> = {
  word: { pdf: '.pdf', pdfa: '.pdf', txt: '.txt', html: '.html', epub: '.epub' },
  cell: { pdf: '.pdf', pdfa: '.pdf' },
  slide: { pdf: '.pdf', pdfa: '.pdf', ppsx: '.ppsx' }
}
const PDF_FORMAT = 513
const IMAGE_SUFFIXES = ['.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp']
const MAX_IMAGE = 50 * 1024 * 1024
const DOC_ID = /^o[0-9a-f]{16}$/
/** PDF temporales para imprimir (se borran al arrancar). */
const PRINT_DIR = join(app.getPath('temp'), 'Molino-imprimir')
/** Las plantillas vacías con el tema predeterminado, un momento (se borran al abrirlas y al arrancar). */
const NEW_DIR = join(app.getPath('temp'), 'Molino-nuevos')
/** Lo que Molino pide al editor vale este tiempo (si no llega a guardar, no se queda colgado para la próxima vez). */
const INTENT_MS = 60_000
const MEDIA_NAME = /^[A-Za-z0-9_-]{1,64}\.(png|jpe?g|gif|bmp|tiff?|svg|webp|emf|wmf|wdp|mp4|m4v|mov|webm|mp3|wav|m4a|ogg)$/i
/** Vídeo y audio de Presentaciones: los formatos que se pueden insertar y su tamaño máximo. */
const VIDEO_SUFFIXES = ['.mp4', '.m4v', '.mov', '.webm']
const AUDIO_SUFFIXES = ['.mp3', '.wav', '.m4a', '.ogg']
const MAX_AV = 300 * 1024 * 1024
/** Una letra incrustada en el índice propio de un documento: su carpeta del motor, fonts\eNN.ttf. */
const EMBEDDED_FONT = /[\\/](o[0-9a-f]{16})[\\/]fonts[\\/](e[0-9]{2}\.(?:ttf|otf))$/i

/** Los editores de ONLYOFFICE: scripts en línea, eval y WebAssembly. */
const EDITOR_CSP = [
  "default-src 'none'",
  "script-src 'self' 'unsafe-inline' 'unsafe-eval' 'wasm-unsafe-eval'",
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data: blob:",
  "font-src 'self' data: blob:",
  "connect-src 'self' data: blob:",
  "worker-src 'self' blob:",
  "frame-src 'self'",
  "base-uri 'self'",
  "form-action 'none'",
  "object-src 'none'"
].join('; ')
/** La interfaz de Molino: la estricta de Molino PDF, más los marcos de las pestañas. */
const UI_CSP = [
  "default-src 'none'",
  "script-src 'self'",
  "style-src 'self'",
  "style-src-attr 'unsafe-inline'",
  "img-src 'self' data: blob:",
  "font-src 'self'",
  "connect-src 'none'",
  "frame-src 'self'",
  "base-uri 'none'",
  "form-action 'none'",
  "frame-ancestors 'none'",
  "object-src 'none'"
].join('; ')

const MIME: Record<string, string> = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.gif': 'image/gif',
  '.bmp': 'image/bmp',
  '.webp': 'image/webp',
  '.svg': 'image/svg+xml',
  '.ico': 'image/x-icon',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
  '.ttf': 'font/ttf',
  '.otf': 'font/otf',
  '.wasm': 'application/wasm',
  '.mp3': 'audio/mpeg',
  '.txt': 'text/plain; charset=utf-8',
  '.dic': 'text/plain; charset=utf-8',
  '.aff': 'text/plain; charset=utf-8',
  // Plantillas de la interfaz de los editores (las piden como texto).
  '.template': 'text/plain; charset=utf-8',
  '.cur': 'image/x-icon',
  '.bin': 'application/octet-stream'
}
/** Lo demás de la pieza (temas .pptx, licencias…): datos, nunca algo que se ejecute (nosniff). */
const DATA = 'application/octet-stream'
const BRIDGE_TAG = '<script src="/__molino__/bridge.js"></script>'
/** Archivos propios de Molino que se sirven junto a los editores (renderer/public/office). */
const OWN_FILES = new Set(['bridge.js', 'empty.png', 'frame.html', 'frame.js'])
/** Lo que necesita la página de la interfaz: ella misma y sus recursos compilados. */
const UI_ASSET = /^assets\/[\w.-]+\.(js|css|woff2?|svg|png)$/

interface OpenDoc {
  doc: string
  kind: Kind
  name: string
  /** Archivo del usuario (null: documento nuevo aún sin guardar). */
  path: string | null
  /** Editor.bin en base64 hasta que el editor lo pide. */
  canvas: string | null
  canvasLength: number
  modified: boolean
  /** Guardado pedido al cerrar: se resuelve con el código del editor (0 = bien). */
  pendingSave: ((code: number) => void) | null
  /** Lo que Molino pidió al editor que guardara: «Guardar como» o imprimir. */
  intent: { kind: 'saveAs' | 'print'; at: number } | null
  /** Recuperado tras un cierre inesperado: hasta que se guarde, cerrarlo pregunta. */
  recovered: boolean
  /** Las fuentes que nombra (del motor, al abrirlo). */
  fonts: string[]
  /** Su índice de fuentes propio, si trae letras incrustadas que no están en el equipo (lo sirve a su editor). */
  index: { text: string; listed: Set<string>; families: Set<string> } | null
  /** Se dijo «Ahora no» al aviso de fuentes que faltan. */
  fontsDismissed: boolean
  /** Se guarda cifrado (el motor tiene su contraseña). */
  locked: boolean
  /**
   * Vista protegida, como en Office: el archivo viene de internet (la marca que
   * ponen el navegador o el correo; el motor la lee, host.from_internet). Se lee
   * pero no se cambia hasta que el usuario pulsa «Habilitar edición».
   */
  protectedView: boolean
}

interface AppWindow {
  kind: Kind
  window: BrowserWindow
  docs: Map<string, OpenDoc>
  /** Orden de las pestañas. */
  order: string[]
  active: string | null
  closing: boolean
  /** Documentos que se están abriendo (la interfaz muestra «Abriendo…»). */
  opening: number
  /** La interfaz ya muestra avisos (OfficeAsk); hasta entonces esperan aquí. */
  askReady: boolean
  waitingAsks: OfficeAsk[]
}

interface Setup {
  /** Carpeta de la pieza instalada. */
  piece: string
  allFonts: string
  listed: Set<string>
  folders: string[]
  /** Las familias del índice, en minúsculas. */
  families: Set<string>
}

export interface OfficeOptions {
  engine: EngineClient
  piece: OfficePiece
  /** Carpeta de la interfaz compilada (office.html, assets y office/). */
  rendererDir: string
  /** ¿Tema oscuro en esa app? (Ajustes → Apariencia de cada una). */
  dark: (kind: Kind) => boolean
  /** Quien firma los comentarios y los cambios (Ajustes de Molino o el usuario de Windows). */
  author: () => string
  /** Imprimir (el mismo servicio que Molino PDF; officeprint.ts). */
  printer: PrintService
  /** Fuentes de las que no se vuelve a avisar (store.ts). */
  ignoredFonts: { list(): string[]; add(names: string[]): void }
  /** El diccionario personal del corrector (store.ts). */
  userWords: { list(): string[]; add(words: string[]): void }
  /** Mis scripts (store.ts). */
  scripts: {
    list(kind: Kind): { id: string; name: string; code: string }[]
    save(entry: { id?: string; kind: Kind; name: string; code: string }): string | null
    remove(id: string): void
  }
  /** Carpeta donde quedan las licencias de las fuentes instaladas. */
  fontLicenses: string
  /** Los recientes de Documentos, Hojas y Presentaciones (store.ts). */
  recents: {
    list(): { id: string; path: string; openedAt: number }[]
    add(path: string): void
    forget(id: string): void
  }
  /** Carpeta de las plantillas para empezar (resources/templates). */
  templatesDir: string
  /**
   * Diccionarios del corrector que trae Molino además de los de la pieza
   * (resources/dictionaries: las variantes del español; scripts/fetch-dictionaries.py).
   */
  dictionariesDir: string
  /** La IA local de Molino (Ajustes → IA): su estado (index.ts). */
  ai: {
    status(): Promise<{ on: boolean; ready: boolean }>
  }
  /** Abre un PDF recién guardado en Molino PDF, en el modo Firmar (index.ts e ipc.ts). */
  signInPdf(path: string): void
  /** El tema de los documentos nuevos de una app (Ajustes; null: el de siempre). */
  defaultTheme(kind: Kind): OfficeTheme | null
}

/**
 * Las operaciones de IA que puede pedir la interfaz de oficina (ops/officeai.py),
 * siempre sobre un documento de su ventana.
 */
const OFFICE_AI = new Set([
  'ai.officeTransform',
  'ai.officeWrite',
  'ai.officeSummarize',
  'ai.officeAsk',
  'ai.formula',
  'ai.explainFormula',
  'ai.dataSummary',
  'ai.slides',
  'ai.notes'
])

export class OfficeWindows {
  private readonly windows = new Map<Kind, AppWindow>()
  private setup: Setup | null = null
  private configuring: Promise<void> = Promise.resolve()
  /** La primera configuración (al arrancar el motor): abrir espera a que acabe. */
  private readonly firstConfigured: Promise<void>
  private markConfigured: () => void = () => undefined
  private readonly session: Session
  private readonly engine: EngineClient
  private readonly piece: OfficePiece
  /** Avance de la pieza nueva que se está instalando sola (en tanto por ciento), para «Abriendo…». */
  /** Las peticiones de IA en curso: número de la interfaz → número del motor (para cancelarlas). */
  private readonly aiCalls = new Map<number, number>()

  /** Imprimir en cada app, con su propio cuadro. */
  private readonly printing: OfficePrint
  /** Combinar correspondencia: lo que se está creando en cada ventana. */
  private readonly mergeJobs = new Map<number, MergeJob>()
  private nextMerge = 1
  /** Presentaciones: la vista del moderador y la presentación en otra pantalla. */
  private readonly presenter: OfficePresenter

  constructor(private readonly options: OfficeOptions) {
    rmSync(PRINT_DIR, { recursive: true, force: true, maxRetries: 2 })
    rmSync(NEW_DIR, { recursive: true, force: true, maxRetries: 2 })
    this.engine = options.engine
    this.piece = options.piece
    this.firstConfigured = new Promise((done) => {
      this.markConfigured = done
    })
    this.session = sessions.fromPartition(PARTITION)
    hardenOfficeSession(this.session)
    setOfficeSession(this.session)
    this.session.protocol.handle('molino', (request) => this.serve(request))
    this.registerIpc()
    this.printing = new OfficePrint(this.engine, options.printer, (event) => this.uiWindow(event))
    this.presenter = new OfficePresenter({
      session: this.session,
      preload: join(__dirname, '../preload/office.js'),
      page: PRESENTER_PAGE,
      icon: appIcon('slide'),
      appDetails: windowDetails('slide'),
      args: (dark) => this.windowArgs('slide', dark),
      dark: () => this.options.dark('slide'),
      uiWindow: (event) => {
        const win = this.uiSender(event)
        return win && win.kind === 'slide' ? win.window : null
      },
      hasDoc: (window, doc) => [...this.windows.values()].some((w) => w.window === window && w.docs.has(doc)),
      windows: () => [...this.windows.values()].filter((w) => w.kind === 'slide').map((w) => w.window)
    })
  }

  /** El tema ha cambiado: cada ventana (su barra de título y su interfaz, con los editores dentro) sin volver a cargarse. */
  setDark(kind: Kind, dark: boolean): void {
    for (const win of this.windows.values()) {
      if (win.window.isDestroyed() || win.kind !== kind) continue
      win.window.setBackgroundColor(dark ? '#1c1d20' : '#ffffff')
      win.window.setTitleBarOverlay({ color: dark ? '#1c1d20' : '#ffffff', symbolColor: dark ? '#e5e7eb' : '#1f2937', height: 40 })
      win.window.webContents.send('office:theme', dark)
    }
    if (kind === 'slide') this.presenter.setDark(dark)
  }

  /** La ventana de una app si lo pide la página de su interfaz (para lo compartido con Molino PDF; ipc.ts). */
  uiWindow(event: IpcMainEvent | IpcMainInvokeEvent): BrowserWindow | null {
    return this.uiSender(event)?.window ?? null
  }

  /** Las ventanas abiertas, para los avisos compartidos (ajustes, IA). */
  uiContents(): WebContents[] {
    return [...this.windows.values()].filter((w) => !w.window.isDestroyed()).map((w) => w.window.webContents)
  }

  private readonly asks = new Map<number, { win: AppWindow; ask: OfficeAsk; done: (response: number, password?: string) => void }>()
  private nextAsk = 1

  /**
   * Un aviso o una pregunta en la ventana de la app, con su aspecto (no el
   * cuadro de Windows). Devuelve el botón elegido (``cancelId`` si se cierra).
   */
  private ask(win: AppWindow, spec: Omit<OfficeAsk, 'id' | 'defaultId' | 'cancelId'> & { defaultId?: number; cancelId?: number }): Promise<number> {
    const ask: OfficeAsk = { ...spec, id: this.nextAsk++, defaultId: spec.defaultId ?? 0, cancelId: spec.cancelId ?? spec.buttons.length - 1 }
    if (win.window.isDestroyed()) return Promise.resolve(ask.cancelId)
    return new Promise((done) => {
      this.asks.set(ask.id, { win, ask, done })
      if (win.askReady) win.window.webContents.send('office:ask', ask)
      else win.waitingAsks.push(ask)
      if (win.window.isMinimized()) win.window.restore()
      if (win.window.isVisible()) win.window.focus()
    })
  }

  /** Pide la contraseña de un documento cifrado (null si se cancela). */
  private askPassword(win: AppWindow, name: string, wrong: boolean): Promise<string | null> {
    const T = L.main.office.password
    const ask: OfficeAsk = {
      id: this.nextAsk++,
      type: wrong ? 'warning' : 'question',
      title: T.title,
      message: fmt(wrong ? T.wrong : T.message, { name }),
      buttons: [T.open, L.common.cancel],
      defaultId: 0,
      cancelId: 1,
      password: T.label
    }
    if (win.window.isDestroyed()) return Promise.resolve(null)
    return new Promise((done) => {
      this.asks.set(ask.id, { win, ask, done: (response, password) => done(response === 0 && password ? password : null) })
      if (win.askReady) win.window.webContents.send('office:ask', ask)
      else win.waitingAsks.push(ask)
      if (win.window.isMinimized()) win.window.restore()
      if (win.window.isVisible()) win.window.focus()
    })
  }

  /** Un aviso con un solo botón (Aceptar). */
  private notify(win: AppWindow, type: OfficeAsk['type'], message: string, detail?: string, title?: string): void {
    void this.ask(win, { type, title: title ?? L.main.office.apps[win.kind], message, detail, buttons: [L.common.accept] })
  }

  /** ¿Hay algún documento de oficina abierto? */
  get busy(): boolean {
    return [...this.windows.values()].some((w) => w.docs.size > 0)
  }

  private allDocs(): OpenDoc[] {
    return [...this.windows.values()].flatMap((w) => [...w.docs.values()])
  }

  // ======================================================== motor y fuentes

  /**
   * Configura el motor con la pieza instalada y su índice de fuentes (lo crea
   * si hace falta). Al arrancar el motor y al añadir o quitar la pieza.
   */
  configure(): Promise<void> {
    this.configuring = this.configuring.catch(() => undefined).then(() => this.doConfigure())
    return this.configuring
  }

  private async doConfigure(): Promise<void> {
    try {
      this.setup = await configureOffice(this.engine, this.piece)
    } catch (error) {
      this.setup = null
      log.warn(`oficina: no se pudo preparar (${error instanceof Error ? `${error.name}: ${error.message.slice(0, 200)}` : '?'})`)
    } finally {
      this.markConfigured()
    }
  }

  // ================================================================ abrir

  /** Abre un documento del usuario en una pestaña de su app (o la trae delante si ya está abierto). */
  async open(path: string): Promise<boolean> {
    for (const win of this.windows.values()) {
      for (const open of win.docs.values()) {
        if (open.path && resolve(open.path).toLowerCase() === resolve(path).toLowerCase()) {
          this.show(win, open.doc)
          return true
        }
      }
    }
    const kind = officeKindOf(path)
    if (!kind) return false
    // Sin el aislamiento del motor (el sistema no dejó crear el contenedor), el
    // conversor podría pedir a internet o a la red lo que enlace una página web
    // o un libro: esos no se abren aquí (la página se limpia antes, pero un libro no).
    const ask = (password?: string): Promise<{ result: { doc?: unknown; kind?: unknown }; binary?: Buffer }> =>
      this.engine.isolated === false && NEEDS_ISOLATION.has(extname(path).toLowerCase())
        ? Promise.reject(new EngineError({ code: 'unsupported', message: L.main.office.needsIsolation }))
        : this.engine.request<{ doc?: unknown; kind?: unknown }>('office.open', password ? { path, password } : { path }, { priority: 7 })
    // Una plantilla (.dotx, .xltx, .potx, .ott…): un documento nuevo a partir de ella, sin tocar la plantilla.
    const fromTemplate = TEMPLATE_DOCUMENT[extname(path).toLowerCase()]
    if (fromTemplate) return this.load(kind, `${parse(path).name}${fromTemplate}`, null, ask)
    return this.load(kind, basename(path), path, ask)
  }

  /** La ventana de una app, delante (sin documentos, con su pantalla de inicio). */
  showApp(kind: Kind): void {
    const win = this.windowFor(kind)
    this.show(win, null)
  }

  /** Lo que se puede recuperar de una app tras un cierre inesperado (motor: office.recoverable). */
  private async recoverable(kind: Kind): Promise<{ id: string; name: string; time: string }[]> {
    try {
      const { result } = await this.engine.request<{ documents?: unknown }>('office.recoverable', {}, { priority: 8 })
      const list = Array.isArray(result.documents) ? result.documents : []
      return list.flatMap((d: { id?: unknown; name?: unknown; kind?: unknown; time?: unknown }) =>
        typeof d.id === 'string' && DOC_ID.test(d.id) && typeof d.name === 'string' && typeof d.time === 'string' && d.kind === kind
          ? [{ id: d.id, name: d.name.slice(0, 300), time: d.time.slice(0, 40) }]
          : []
      )
    } catch {
      return []
    }
  }

  /** Abre lo recuperado en su app, sin archivo propio («Guardar» pregunta dónde). */
  private async recover(win: AppWindow, id: string): Promise<boolean> {
    const entry = (await this.recoverable(win.kind)).find((d) => d.id === id)
    if (!entry) return false
    const name = fmt(L.main.office.recoveredName, { stem: parse(entry.name).name, suffix: DEFAULT_SUFFIX[win.kind] })
    return this.load(win.kind, name, null, () => this.engine.request<{ doc?: unknown; kind?: unknown }>('office.recover', { id }, { priority: 7 }), true)
  }

  /**
   * Documento nuevo de una app: desde la plantilla vacía de Molino (con Inter,
   * su letra predeterminada) o, si no está, desde la de la pieza. Con un tema
   * predeterminado (Ajustes), desde una copia de la plantilla con el tema puesto
   * (officethemes.ts), que se borra en cuanto el motor la ha leído.
   */
  async create(kind: Kind): Promise<boolean> {
    const name = `${L.main.office.filters[kind]}${DEFAULT_SUFFIX[kind]}`
    const blank = join(this.options.templatesDir, lang === 'en' ? 'en' : 'es', `${lang === 'en' ? 'blank' : 'nuevo'}${DEFAULT_SUFFIX[kind]}`)
    if (!existsSync(blank)) return this.load(kind, name, null, () => this.engine.request<{ doc?: unknown; kind?: unknown }>('office.new', { kind }, { priority: 7 }))
    const themed = await this.themedBlank(kind, blank)
    try {
      return await this.load(kind, name, null, () => this.engine.request<{ doc?: unknown; kind?: unknown }>('office.open', { path: themed ?? blank }, { priority: 7 }))
    } finally {
      if (themed) rmSync(dirname(themed), { recursive: true, force: true, maxRetries: 2 })
    }
  }

  /** Una copia de la plantilla vacía con el tema predeterminado de la app (null: sin tema o no se pudo). */
  private async themedBlank(kind: Kind, blank: string): Promise<string | null> {
    const theme = this.options.defaultTheme(kind)
    if (!theme) return null
    try {
      const data = themedTemplate(await readFile(blank), kind, theme)
      if (!data) {
        log.warn('oficina: la plantilla vacía no tiene la forma esperada; el documento nuevo, sin tema')
        return null
      }
      const folder = join(NEW_DIR, randomBytes(6).toString('hex'))
      mkdirSync(folder, { recursive: true })
      const path = join(folder, basename(blank))
      writeFileSync(path, data, { flag: 'wx' })
      return path
    } catch {
      log.warn('oficina: no se pudo preparar el documento nuevo con su tema')
      return null
    }
  }

  /** Las plantillas para empezar de una app que hay en esta instalación (en el idioma de Molino). */
  templates(kind: Kind): string[] {
    return TEMPLATES[kind].filter((t) => existsSync(this.templatePath(t) ?? '')).map((t) => t.id)
  }

  /** El archivo de una plantilla en el idioma de Molino (null: no la hay en ese idioma). */
  private templatePath(template: (typeof TEMPLATES)[Kind][number]): string | null {
    const file = template.file[lang === 'en' ? 'en' : 'es']
    return file ? join(this.options.templatesDir, lang === 'en' ? 'en' : 'es', file) : null
  }

  /** Un documento nuevo a partir de una plantilla: sin archivo propio (Guardar pregunta dónde). */
  async fromTemplate(kind: Kind, id: string): Promise<boolean> {
    const template = TEMPLATES[kind].find((t) => t.id === id)
    if (!template) return false
    const path = this.templatePath(template)
    if (!path || !existsSync(path)) return false
    const name = `${(L.main.office.templates as Record<string, string>)[id] ?? L.main.office.filters[kind]}${extname(path)}`
    return this.load(kind, name, null, () => this.engine.request<{ doc?: unknown; kind?: unknown }>('office.open', { path }, { priority: 7 }))
  }

  private async load(
    kind: Kind,
    name: string,
    path: string | null,
    ask: (password?: string) => Promise<{ result: { doc?: unknown; kind?: unknown }; binary?: Buffer }>,
    recovered = false
  ): Promise<boolean> {
    // La ventana de la app sale enseguida, con «Abriendo…» mientras el motor
    // (que al abrir desde el Explorador puede estar aún arrancando) prepara el documento.
    const win = this.windowFor(kind)
    win.opening++
    this.show(win, null)
    try {
      await Promise.race([this.firstConfigured, new Promise((done) => setTimeout(done, 90_000))])
      await this.configuring
      if (!this.setup) {
        const message = this.piece.available ? L.main.office.preparing : L.main.office.notInstalled
        this.notify(win, 'info', message)
        return false
      }
      return await this.loadInto(win, name, path, ask, recovered)
    } finally {
      win.opening--
      if (!win.window.isDestroyed()) this.sendTabs(win)
    }
  }

  private async loadInto(
    win: AppWindow,
    name: string,
    path: string | null,
    ask: (password?: string) => Promise<{ result: { doc?: unknown; kind?: unknown }; binary?: Buffer }>,
    recovered = false
  ): Promise<boolean> {
    try {
      // Cifrado: se pide la contraseña (y otra vez si no vale) hasta que se acierta o se cancela.
      let password: string | undefined
      let answer: Awaited<ReturnType<typeof ask>> | null = null
      for (let tries = 0; !answer; tries++) {
        try {
          answer = await ask(password)
        } catch (error) {
          if (!(error instanceof EngineError) || (error.code !== 'protected' && error.code !== 'wrong_password') || tries >= 20) throw error
          const given = await this.askPassword(win, name, error.code === 'wrong_password')
          if (!given) return false
          password = given
        }
      }
      const { result, binary } = answer
      if (typeof result.doc !== 'string' || !DOC_ID.test(result.doc) || result.kind !== win.kind || !binary?.length) {
        throw new Error('respuesta no válida del motor')
      }
      if (win.window.isDestroyed()) {
        // La ventana se cerró mientras se abría: el documento no se queda abierto en el motor.
        this.engine.request('office.close', { doc: result.doc }, { priority: 7 }).catch(() => undefined)
        return false
      }
      // El índice propio (letras incrustadas): del motor aislado, así que se vuelve a leer como datos.
      // Si no vale, el documento se abre igual, con el del equipo.
      const own = (result as { allFonts?: unknown }).allFonts
      let index: ReturnType<typeof cleanFontIndex> | null = null
      try {
        index = typeof own === 'string' ? cleanFontIndex(own) : null
      } catch {
        log.warn('oficina: el índice de fuentes del documento no vale; se usa el del equipo')
      }
      const open: OpenDoc = {
        doc: result.doc,
        kind: win.kind,
        name,
        path,
        canvas: binary.toString('base64'),
        canvasLength: binary.length,
        modified: false,
        pendingSave: null,
        intent: null,
        recovered,
        fonts: Array.isArray((result as { fonts?: unknown }).fonts)
          ? ((result as { fonts: unknown[] }).fonts.filter((f) => typeof f === 'string' && f.length > 0 && f.length <= 64) as string[]).slice(0, 60)
          : [],
        index: index && {
          text: index.text,
          listed: new Set(index.files.map(fontKey)),
          families: new Set(index.families.map((f) => f.toLowerCase()))
        },
        fontsDismissed: false,
        locked: Boolean(password),
        protectedView: path !== null && (result as { fromInternet?: unknown }).fromInternet === true
      }
      if (open.protectedView) log.info('oficina: documento de internet, en vista protegida')
      win.docs.set(open.doc, open)
      win.order.push(open.doc)
      this.show(win, open.doc)
      if (path) this.options.recents.add(path)
      return true
    } catch (error) {
      log.warn(`oficina: no se pudo abrir (${error instanceof EngineError ? error.code : error instanceof Error ? error.name : '?'})`)
      this.notify(win, 'error', fmt(L.main.office.openFailed, { name }), error instanceof EngineError ? error.message : undefined)
      return false
    }
  }

  /** La ventana de una app (la crea si no está). */
  private windowFor(kind: Kind): AppWindow {
    const existing = this.windows.get(kind)
    if (existing && !existing.window.isDestroyed()) return existing
    const dark = this.options.dark(kind)
    const window = new BrowserWindow({
      width: 1360,
      height: 880,
      minWidth: 800,
      minHeight: 560,
      show: false,
      title: L.main.office.apps[kind],
      backgroundColor: dark ? '#1c1d20' : '#ffffff',
      icon: appIcon(kind),
      titleBarStyle: 'hidden',
      titleBarOverlay: { color: dark ? '#1c1d20' : '#ffffff', symbolColor: dark ? '#e5e7eb' : '#1f2937', height: 40 },
      autoHideMenuBar: true,
      webPreferences: {
        session: this.session,
        preload: join(__dirname, '../preload/office.js'),
        sandbox: true,
        contextIsolation: true,
        nodeIntegration: false,
        // El preload también en los marcos de las pestañas y del editor (sin Node en ninguno).
        nodeIntegrationInSubFrames: true,
        webSecurity: true,
        allowRunningInsecureContent: false,
        webviewTag: false,
        spellcheck: false,
        navigateOnDragDrop: false,
        devTools: !app.isPackaged,
        additionalArguments: this.windowArgs(kind, dark)
      }
    })
    window.removeMenu()
    // Cada app es un programa aparte en la barra de tareas: su grupo, su icono y,
    // si se ancla, se vuelve a abrir esa app (officeapps.ts).
    if (process.platform === 'win32') window.setAppDetails(windowDetails(kind))
    const win: AppWindow = { kind, window, docs: new Map(), order: [], active: null, closing: false, opening: 0, askReady: false, waitingAsks: [] }
    this.windows.set(kind, win)
    // El título es el de Molino (documento y app), no el de la página.
    window.on('page-title-updated', (event) => event.preventDefault())
    window.on('close', (event) => {
      if (win.closing) return
      event.preventDefault()
      void this.closeWindow(win)
    })
    window.webContents.on('did-start-navigation', (details) => {
      if (details.isMainFrame && !details.isSameDocument) win.askReady = false
    })
    // El editor tiene su propio aviso de cambios sin guardar (beforeunload): la
    // pregunta ya la ha hecho Molino.
    window.webContents.on('will-prevent-unload', (event) => {
      if (win.closing) event.preventDefault()
    })
    window.on('closed', () => {
      this.printing.closeWindow(window)
      for (const [job, entry] of this.mergeJobs) if (entry.win === win) this.mergeEnd(job, false)
      this.presenter.closeOwner(window)
      for (const [id, entry] of this.asks) {
        if (entry.win !== win) continue
        this.asks.delete(id)
        entry.done(entry.ask.cancelId)
      }
      for (const doc of win.docs.keys()) this.engine.request('office.close', { doc }, { priority: 7 }).catch(() => undefined)
      win.docs.clear()
      if (this.windows.get(kind) === win) this.windows.delete(kind)
    })
    window.once('ready-to-show', () => window.show())
    void window.loadURL(`${UI_PAGE}?kind=${kind}`)
    return win
  }

  /** Lo que la página de una ventana de oficina sabe al abrirse (preload/office.ts): idioma, tema, app… */
  private windowArgs(kind: Kind, dark: boolean): string[] {
    return [
      `--molino-lang=${lang}`,
      `--molino-locale=${locale}`,
      `--molino-theme=${dark ? 'dark' : 'light'}`,
      `--molino-kind=${kind}`,
      `--molino-version=${app.getVersion()}`,
      `--molino-piece=${pieceVersion()}`,
      `--molino-author=${encodeURIComponent(this.options.author().replace(/[\u0000-\u001f\u007f]/g, '').trim().slice(0, 100))}`,
      ...(isStoreApp() ? ['--molino-store'] : [])
    ]
  }

  private show(win: AppWindow, doc: string | null): void {
    if (doc) win.active = doc
    this.sendTabs(win)
    if (win.window.isMinimized()) win.window.restore()
    if (win.window.isVisible()) win.window.focus()
  }

  private tabs(win: AppWindow): OfficeTabs {
    return {
      kind: win.kind,
      active: win.active,
      opening: win.opening > 0,
      tabs: win.order.flatMap((doc) => {
        const open = win.docs.get(doc)
        return open
          ? [
              {
                doc,
                name: open.name,
                // Para el editor, un .markdown es un .md (no conoce la extensión larga).
                ext: (extname(open.name) || DEFAULT_SUFFIX[open.kind]).slice(1).toLowerCase().replace(/^markdown$/, 'md'),
                modified: open.modified,
                hasFile: open.path !== null,
                missingFonts: open.fontsDismissed ? [] : this.missingFonts(open),
                locked: open.locked,
                protectedView: open.protectedView
              }
            ]
          : []
      })
    }
  }

  /**
   * Las fuentes que nombra un documento y no están en el índice (ni se dijo que
   * no se avise de ellas). Una con las mismas medidas que otra que sí está
   * (Arial y Liberation Sans, Calibri y Carlito...) no falta: se ve igual.
   */
  private missingFonts(open: OpenDoc): string[] {
    const families = this.setup?.families
    if (!families) return []
    const ignored = new Set(this.options.ignoredFonts.list())
    const own = open.index?.families
    return open.fonts.filter((f) => !fontAvailable(f, families) && !own?.has(f.toLowerCase()) && !ignored.has(f.toLowerCase()))
  }

  /**
   * Instala fuentes que faltan en un documento (las del catálogo), rehace el
   * índice y vuelve a abrir los documentos sin cambios que las usaban, para
   * que se vean con ellas.
   */
  private async installFonts(open: OpenDoc, names: string[]): Promise<{ installed: string[]; failed: string[] }> {
    const missing = new Set(this.missingFonts(open))
    const wanted = names.filter((n) => missing.has(n)).slice(0, 30)
    const result = await installFonts(wanted, this.options.fontLicenses, ownFontsDir(this.piece.root))
    if (result.installed.length === 0) return result
    log.info(`fuentes: instaladas ${result.installed.length}`)
    await this.configure()
    const installed = new Set(result.installed.map((n) => n.toLowerCase()))
    for (const w of this.windows.values()) {
      for (const doc of [...w.order]) {
        const item = w.docs.get(doc)
        if (item && item.path && !item.modified && item.fonts.some((f) => installed.has(f.toLowerCase()))) {
          const path = item.path
          if (await this.closeTab(w, doc)) await this.open(path)
        }
      }
      this.sendTabs(w)
    }
    return result
  }

  private sendTabs(win: AppWindow): void {
    const active = win.active ? win.docs.get(win.active) : undefined
    const title = active ? `${active.modified ? '• ' : ''}${active.name} — ${L.main.office.apps[win.kind]}` : L.main.office.apps[win.kind]
    if (!win.window.isDestroyed()) {
      win.window.setTitle(title)
      win.window.webContents.send('office:tabs', this.tabs(win))
    }
  }

  // ================================================================ cerrar

  /** Cierra una pestaña, preguntando antes si tiene cambios. Devuelve si se cerró. */
  private async closeTab(win: AppWindow, doc: string): Promise<boolean> {
    const open = win.docs.get(doc)
    if (!open) return true
    if (open.modified || (open.recovered && !open.path)) {
      const T = L.main.office
      if (win.active !== doc) {
        win.active = doc
        this.sendTabs(win)
      }
      const response = await this.ask(win, {
        type: 'question',
        title: T.apps[win.kind],
        message: fmt(T.unsaved, { name: open.name }),
        detail: T.unsavedDetail,
        buttons: [T.save, T.dontSave, T.cancel],
        defaultId: 0,
        cancelId: 2
      })
      if (response === 2) return false
      if (response === 0 && (await this.saveFromEditor(win, open)) !== 0) return false
    }
    win.docs.delete(doc)
    win.order = win.order.filter((d) => d !== doc)
    if (win.active === doc) win.active = win.order.at(-1) ?? null
    // Si se estaba presentando, se termina: fuera la vista del moderador y la ventana, a su sitio.
    this.presenter.closeDoc(win.window, doc)
    this.engine.request('office.close', { doc }, { priority: 7 }).catch(() => undefined)
    this.sendTabs(win)
    return true
  }

  private async closeWindow(win: AppWindow): Promise<void> {
    for (const doc of [...win.order]) {
      if (!(await this.closeTab(win, doc))) return
    }
    win.closing = true
    if (!win.window.isDestroyed()) win.window.close()
  }

  /** El marco del editor de una pestaña: su padre es el frame.html con su documento. */
  private editorFrame(win: AppWindow, open: OpenDoc): Electron.WebFrameMain | undefined {
    return win.window.webContents.mainFrame.framesInSubtree.find(
      (f) => f.url.includes('/main/index.html') && f.parent !== null && f.parent.url.includes(`doc=${open.doc}`)
    )
  }

  /**
   * «Guardar como» e imprimir: Molino pide al editor que se descargue (como
   * en su menú; así manda antes los cambios que le queden) y, cuando llega a
   * guardar (save), sabe para qué era: preguntar dónde o imprimirlo.
   */
  private async requestDownload(win: AppWindow, open: OpenDoc, kind: 'saveAs' | 'print'): Promise<boolean> {
    const frame = this.editorFrame(win, open)
    if (!frame) return false
    open.intent = { kind, at: Date.now() }
    const ext = (extname(open.name).slice(1) || DEFAULT_SUFFIX[open.kind].slice(1)).toLowerCase()
    const fallback = { word: 'DOCX', cell: 'XLSX', slide: 'PPTX' }[open.kind]
    const wanted = Object.hasOwn(DOWNLOAD_FORMATS, ext) ? DOWNLOAD_FORMATS[ext] : fallback
    const format = kind === 'print' ? 'T.PDF' : `T.${wanted} || T.${fallback}`
    try {
      return Boolean(
        await frame.executeJavaScript(
          `(function () { var e = window.molinoEditor && window.molinoEditor(); if (!e) return false; var T = window.Asc.c_oAscFileType; e.asc_DownloadAs(new window.Asc.asc_CDownloadOptions(${format})); return true })()`
        )
      )
    } catch {
      open.intent = null
      return false
    }
  }

  /**
   * Exportar (PDF, texto, página web, EPUB, .ppsx): lo hace el motor con lo que
   * tiene (la interfaz ha hecho antes que el editor le mande lo que le quedara).
   * No pasa por el editor: para él, exportar es «guardar como» y daría el
   * documento por guardado.
   */
  private async exportDoc(win: AppWindow, open: OpenDoc, format: string): Promise<boolean> {
    const suffix = EXPORT_SUFFIXES[open.kind][format]
    if (!suffix) return false
    const T = L.main.office.filters
    const F = L.main.office.formats as Record<string, string>
    const folder = open.path ? dirname(open.path) : app.getPath('documents')
    const pdfa = format === 'pdfa'
    const picked = await dialog.showSaveDialog(win.window, {
      defaultPath: join(folder, `${parse(open.name).name}${suffix}`),
      filters: [{ name: pdfa ? T.pdfa : suffix === '.pdf' ? T.pdf : (F[suffix] ?? T[open.kind]), extensions: [suffix.slice(1)] }]
    })
    if (picked.canceled || !picked.filePath) return false
    const dest = extname(picked.filePath).toLowerCase() === suffix ? picked.filePath : `${picked.filePath}${suffix}`
    try {
      if (suffix === '.pdf') await this.engine.request('office.exportPdf', { doc: open.doc, path: dest, ...(pdfa ? { pdfa: true } : {}) }, { priority: 7 })
      else await this.engine.request('office.save', { doc: open.doc, path: dest, export: true }, { priority: 7 })
      return true
    } catch (error) {
      log.warn(`oficina: no se pudo exportar (${error instanceof EngineError ? error.code : '?'})`)
      this.notify(win, 'error', fmt(L.main.office.saveFailed, { name: basename(dest) }), error instanceof EngineError ? error.message : undefined)
      return false
    }
  }

  /**
   * «Firmar…»: guarda una copia en PDF/A (o PDF) junto al documento (o donde
   * diga el usuario) y la abre en Molino PDF, en el modo Firmar. Aquí no se
   * firma nada: la firma es la de Molino PDF, con su certificado y su
   * comprobación. Junto al documento no se pisa ningún PDF sin preguntar.
   */
  private async signDoc(win: AppWindow, open: OpenDoc, pdfa: boolean, here: boolean): Promise<boolean> {
    const T = L.main.office.filters
    const stem = parse(open.name).name
    let dest: string | null = null
    if (here && open.path) {
      const next = join(dirname(open.path), `${stem}.pdf`)
      if (!existsSync(next)) dest = next
    }
    if (!dest) {
      const folder = open.path ? dirname(open.path) : app.getPath('documents')
      const picked = await dialog.showSaveDialog(win.window, {
        title: L.main.office.signSave,
        defaultPath: join(folder, `${stem}.pdf`),
        filters: [{ name: pdfa ? T.pdfa : T.pdf, extensions: ['pdf'] }]
      })
      if (picked.canceled || !picked.filePath) return false
      dest = extname(picked.filePath).toLowerCase() === '.pdf' ? picked.filePath : `${picked.filePath}.pdf`
    }
    try {
      await this.engine.request('office.exportPdf', { doc: open.doc, path: dest, ...(pdfa ? { pdfa: true } : {}) }, { priority: 7 })
    } catch (error) {
      log.warn(`oficina: no se pudo preparar el PDF para firmar (${error instanceof EngineError ? error.code : '?'})`)
      this.notify(win, 'error', fmt(L.main.office.saveFailed, { name: basename(dest) }), error instanceof EngineError ? error.message : undefined)
      return false
    }
    this.options.signInPdf(dest)
    return true
  }

  /**
   * Combinar correspondencia: pregunta dónde van las copias. «single»: un
   * archivo (el cuadro de Windows pregunta si se reemplaza uno que ya está);
   * «files»: una carpeta y, si ya hay archivos con esos nombres, si se
   * reemplazan o se guardan con otro nombre; «print»: un PDF temporal.
   */
  private async mergeBegin(win: AppWindow, open: OpenDoc, mode: OfficeMergeMode, format: 'docx' | 'pdf', rawNames: unknown[]): Promise<{ job: number; where: string } | null> {
    const T = L.main.office.merge
    const folder = open.path ? dirname(open.path) : app.getPath('documents')
    const stem = parse(open.name).name
    let suffix: '.docx' | '.pdf' = format === 'pdf' ? '.pdf' : '.docx'
    let target: string
    let names: string[] = []
    let replace = false
    if (mode === 'print') {
      const dir = join(PRINT_DIR, randomBytes(6).toString('hex'))
      mkdirSync(dir, { recursive: true })
      target = join(dir, `${cleanStem(stem) ?? 'Molino'}.pdf`)
      suffix = '.pdf'
    } else if (mode === 'single') {
      const F = L.main.office.formats as Record<string, string>
      const filters = [
        { name: F['.docx'], extensions: ['docx'] },
        { name: L.main.office.filters.pdf, extensions: ['pdf'] }
      ]
      const picked = await dialog.showSaveDialog(win.window, {
        title: T.saveAll,
        defaultPath: join(folder, `${fmt(T.combinedName, { stem })}${suffix}`),
        filters: suffix === '.pdf' ? filters.reverse() : filters
      })
      if (picked.canceled || !picked.filePath) return null
      const ext = extname(picked.filePath).toLowerCase()
      target = ext === '.docx' || ext === '.pdf' ? picked.filePath : `${picked.filePath}${suffix}`
      suffix = extname(target).toLowerCase() === '.pdf' ? '.pdf' : '.docx'
    } else {
      if (rawNames.length === 0 || rawNames.length > MERGE_MAX_FILES) return null
      names = rawNames.map((n, i) => (typeof n === 'string' ? cleanStem(n) : null) ?? String(i + 1))
      const picked = await dialog.showOpenDialog(win.window, { title: T.folder, defaultPath: folder, properties: ['openDirectory', 'createDirectory'] })
      const dir = picked.canceled ? undefined : picked.filePaths[0]
      if (!dir) return null
      target = dir
      // Lo que ya está en la carpeta no se pisa sin preguntar.
      const existing = [...new Set(names)].filter((n) => existsSync(join(dir, `${n}${suffix}`)))
      if (existing.length) {
        const answer = await this.ask(win, {
          type: 'question',
          title: L.main.office.apps[win.kind],
          message: existing.length === 1 ? T.existsOne : fmt(T.exists, { n: existing.length }),
          detail: fmt(T.existsDetail, { names: existing.slice(0, 3).map((n) => `${n}${suffix}`).join(', ') }),
          buttons: [T.keep, T.replace, L.common.cancel],
          defaultId: 0,
          cancelId: 2
        })
        if (answer === 2) return null
        replace = answer === 1
      }
    }
    const job = this.nextMerge++
    this.mergeJobs.set(job, { win, doc: open.doc, mode, suffix, target, names, replace, done: new Set(), written: [], request: null })
    return { job, where: mode === 'print' ? '' : basename(target) }
  }

  /** Una copia del editor (``data``) al motor, que la escribe donde dijo el usuario; el documento no cambia. */
  private async mergeWrite(entry: MergeJob, index: number, data: string): Promise<{ ok: boolean; error?: string }> {
    const win = entry.win
    const open = win.docs.get(entry.doc)
    const count = entry.mode === 'files' ? entry.names.length : 1
    if (!open || index < 0 || index >= count || entry.done.has(index) || data.length > MERGE_MAX_DATA || !EDITOR_COPY.test(data.slice(0, 40))) {
      return { ok: false, error: L.main.errors.invalidParams }
    }
    entry.done.add(index)
    let params: Record<string, unknown> = { doc: open.doc, path: entry.target }
    if (entry.mode === 'files') {
      const name = entry.names[index]
      const path = join(entry.target, `${name}${entry.suffix}`)
      // Reemplazar solo si el usuario lo dijo; si no, uno nuevo («Ana (2).docx» si ya hay un «Ana.docx»).
      params = entry.replace && existsSync(path) ? { doc: open.doc, path } : { doc: open.doc, dir: entry.target, stem: name, suffix: entry.suffix }
    }
    try {
      const { result } = await this.engine.request<{ path?: unknown }>('office.saveCopy', params, {
        binary: Buffer.from(data, 'latin1'),
        priority: 7,
        onId: (id) => {
          entry.request = id
        }
      })
      if (typeof result.path === 'string') entry.written.push(result.path)
      if (entry.mode === 'print' && !win.window.isDestroyed()) void this.printing.show(win.window, entry.target, dirname(entry.target))
      return { ok: true }
    } catch (error) {
      log.warn(`oficina: no se pudo guardar una copia (${error instanceof EngineError ? error.code : '?'})`)
      return { ok: false, error: error instanceof EngineError ? error.message : L.main.errors.unexpected }
    } finally {
      entry.request = null
    }
  }

  /** Termina: con ``show``, enseña lo creado (la carpeta o el archivo). Lo de imprimir que no llegó a imprimirse, fuera. */
  private mergeEnd(job: number, show: boolean): boolean {
    const entry = this.mergeJobs.get(job)
    if (!entry) return false
    this.mergeJobs.delete(job)
    if (entry.request !== null) this.engine.cancel(entry.request)
    if (entry.mode === 'print' && entry.written.length === 0) rmSync(dirname(entry.target), { recursive: true, force: true, maxRetries: 2 })
    if (show && entry.written.length) {
      if (entry.mode === 'files') void shell.openPath(entry.target)
      else if (entry.mode === 'single') shell.showItemInFolder(entry.written[0])
    }
    return true
  }

  /**
   * Comparar o combinar con un documento que no está abierto: se elige aquí y
   * el motor lo convierte (sin abrirlo) y pone sus imágenes con las de ``open``.
   * A la interfaz llegan su nombre, su contenido y el mapa de sus imágenes.
   */
  private async compareFile(win: AppWindow, open: OpenDoc): Promise<OfficeOtherDocument | null> {
    const picked = await dialog.showOpenDialog(win.window, {
      title: L.main.office.compare.pick,
      defaultPath: open.path ? dirname(open.path) : undefined,
      properties: ['openFile'],
      filters: [{ name: L.main.office.filters.word, extensions: COMPARE_SUFFIXES.map((s) => s.slice(1)) }]
    })
    const file = picked.canceled ? undefined : picked.filePaths[0]
    if (!file || !COMPARE_SUFFIXES.includes(extname(file).toLowerCase())) return null
    const name = basename(file)
    try {
      let password: string | undefined
      for (let tries = 0; ; tries++) {
        try {
          const { result, binary } = await this.engine.request<{ images?: unknown }>(
            'office.readOther',
            password ? { doc: open.doc, path: file, password } : { doc: open.doc, path: file },
            { priority: 7 }
          )
          if (!binary?.length || binary.subarray(0, 5).toString('latin1') !== 'DOCY;') throw new Error('respuesta no válida del motor')
          // El mapa de imágenes viene del motor aislado: solo «media/<nombre>» → un nombre de los suyos.
          const images: Record<string, string> = {}
          const raw = result.images && typeof result.images === 'object' ? (result.images as Record<string, unknown>) : {}
          for (const [key, value] of Object.entries(raw).slice(0, 1000)) {
            if (/^media\/[^/\\]{1,200}$/.test(key) && typeof value === 'string' && MEDIA_NAME.test(value)) images[key] = value
          }
          return { name, data: new Uint8Array(binary), images }
        } catch (error) {
          if (!(error instanceof EngineError) || (error.code !== 'protected' && error.code !== 'wrong_password') || tries >= 20) throw error
          const given = await this.askPassword(win, name, error.code === 'wrong_password')
          if (!given) return null
          password = given
        }
      }
    } catch (error) {
      log.warn(`oficina: no se pudo leer el documento para comparar (${error instanceof EngineError ? error.code : error instanceof Error ? error.name : '?'})`)
      this.notify(win, 'error', fmt(L.main.office.compare.failed, { name }), error instanceof EngineError ? error.message : undefined)
      return null
    }
  }

  /** Imprimir: un PDF temporal hecho por el motor, en el cuadro de imprimir de esta misma app (officeprint.ts). */
  private async printDoc(win: AppWindow, open: OpenDoc): Promise<boolean> {
    const folder = join(PRINT_DIR, randomBytes(6).toString('hex'))
    mkdirSync(folder, { recursive: true })
    const dest = join(folder, `${parse(open.name).name}.pdf`)
    try {
      await this.engine.request('office.exportPdf', { doc: open.doc, path: dest }, { priority: 7 })
    } catch (error) {
      log.warn(`oficina: no se pudo preparar la impresión (${error instanceof EngineError ? error.code : '?'})`)
      rmSync(folder, { recursive: true, force: true, maxRetries: 2 })
      return false
    }
    return this.printing.show(win.window, dest, folder)
  }

  /** Guarda como si el usuario pulsara Guardar: así el editor manda antes los cambios que le queden. */
  private saveFromEditor(win: AppWindow, open: OpenDoc): Promise<number> {
    return new Promise((done) => {
      const timer = setTimeout(() => finish(2), 120_000)
      const finish = (code: number): void => {
        clearTimeout(timer)
        open.pendingSave = null
        done(code)
      }
      open.pendingSave = finish
      const frame = this.editorFrame(win, open)
      if (!frame) return finish(2)
      frame.executeJavaScript('window.molinoEditor && window.molinoEditor() && window.molinoEditor().asc_Save(false)').catch(() => finish(2))
    })
  }

  // ================================================================ canales

  private recentFor(kind: Kind): { id: string; name: string; folder: string; openedAt: number }[] {
    return this.options.recents
      .list()
      .filter((r) => officeKindOf(r.path) === kind)
      .slice(0, 50)
      .map((r) => ({ id: r.id, name: basename(r.path), folder: basename(dirname(r.path)), openedAt: r.openedAt }))
  }

  /** La ventana cuya interfaz envía el mensaje (solo desde la página de la interfaz). */
  private uiSender(event: IpcMainEvent | IpcMainInvokeEvent): AppWindow | null {
    const win = [...this.windows.values()].find((w) => !w.window.isDestroyed() && w.window.webContents === event.sender)
    const frame = event.senderFrame
    return win && frame && frame === event.sender.mainFrame && frame.url.startsWith(UI_PAGE) ? win : null
  }

  /** El documento de un editor de esa ventana (solo desde los editores) (A01:2025). */
  private editorDoc(event: IpcMainEvent | IpcMainInvokeEvent, raw: unknown): { win: AppWindow; open: OpenDoc } | null {
    if (typeof raw !== 'string' || !DOC_ID.test(raw)) return null
    const win = [...this.windows.values()].find((w) => !w.window.isDestroyed() && w.window.webContents === event.sender)
    const url = event.senderFrame?.url ?? ''
    const open = win?.docs.get(raw)
    return win && open && url.startsWith(`${ORIGIN}/web-apps/`) ? { win, open } : null
  }

  private registerIpc(): void {
    // ---- la interfaz
    ipcMain.on('office:askReady', (event) => {
      const win = this.uiSender(event)
      if (!win) return
      win.askReady = true
      for (const ask of win.waitingAsks.splice(0)) win.window.webContents.send('office:ask', ask)
    })
    ipcMain.on('office:answer', (event, raw: unknown) => {
      const win = this.uiSender(event)
      if (!win || typeof raw !== 'object' || raw === null) return
      const { id, response } = raw as { id?: unknown; response?: unknown }
      const entry = typeof id === 'number' ? this.asks.get(id) : undefined
      if (!entry || entry.win !== win) return
      this.asks.delete(entry.ask.id)
      const valid = typeof response === 'number' && Number.isInteger(response) && response >= 0 && response < entry.ask.buttons.length
      const password = (raw as { password?: unknown }).password
      entry.done(valid ? response : entry.ask.cancelId, entry.ask.password && validPassword(password) ? password : undefined)
    })
    ipcMain.handle('office:tabs', (event) => {
      const win = this.uiSender(event)
      return win ? this.tabs(win) : null
    })
    ipcMain.handle('office:activate', (event, raw: unknown) => {
      const win = this.uiSender(event)
      if (!win || typeof raw !== 'string' || !win.docs.has(raw)) return false
      win.active = raw
      this.sendTabs(win)
      return true
    })
    ipcMain.handle('office:closeTab', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      if (!win || typeof raw !== 'string') return false
      // Sin pestañas, la ventana se queda con la pantalla de inicio de la app (como Molino PDF).
      return this.closeTab(win, raw)
    })
    ipcMain.handle('office:openDialog', async (event) => {
      const win = this.uiSender(event)
      if (!win) return false
      const picked = await dialog.showOpenDialog(win.window, {
        properties: ['openFile', 'multiSelections'],
        filters: [{ name: L.main.office.filters[win.kind], extensions: OPENS[win.kind].map((s) => s.slice(1)) }]
      })
      for (const file of picked.canceled ? [] : picked.filePaths.slice(0, 20)) await this.open(file)
      return true
    })
    ipcMain.handle('office:saveAs', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      const open = win && typeof raw === 'string' ? win.docs.get(raw) : undefined
      return win && open ? this.requestDownload(win, open, 'saveAs') : false
    })
    ipcMain.handle('office:print', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      const open = win && typeof raw === 'string' ? win.docs.get(raw) : undefined
      return win && open ? this.printDoc(win, open) : false
    })
    // Mis scripts de esta app: solo desde la página de su interfaz.
    ipcMain.handle('office:scripts', (event) => {
      const win = this.uiSender(event)
      return win ? this.options.scripts.list(win.kind) : []
    })
    ipcMain.handle('office:scriptSave', (event, raw: unknown) => {
      const win = this.uiSender(event)
      if (!win || typeof raw !== 'object' || raw === null) return null
      const { id, name, code } = raw as { id?: unknown; name?: unknown; code?: unknown }
      if (typeof name !== 'string' || typeof code !== 'string' || (id !== undefined && typeof id !== 'string')) return null
      return this.options.scripts.save({ id: id as string | undefined, kind: win.kind, name, code })
    })
    ipcMain.handle('office:scriptRemove', (event, raw: unknown) => {
      const win = this.uiSender(event)
      if (!win || typeof raw !== 'string') return false
      this.options.scripts.remove(raw)
      return true
    })
    // La contraseña del documento: el motor la guarda en memoria y cifra al guardar; si tiene archivo, se guarda ya.
    ipcMain.handle('office:setPassword', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      const { doc, password } = (typeof raw === 'object' && raw !== null ? raw : {}) as { doc?: unknown; password?: unknown }
      const open = win && typeof doc === 'string' ? win.docs.get(doc) : undefined
      if (!win || !open || (password !== null && !validPassword(password))) return { ok: false, saved: false }
      try {
        await this.engine.request('office.setPassword', password ? { doc: open.doc, password } : { doc: open.doc }, { priority: 7 })
        open.locked = Boolean(password)
        let saved = false
        const ext = open.path ? extname(open.path).toLowerCase() : ''
        if (open.path && ENCRYPTABLE.includes(ext)) {
          await this.engine.request('office.save', { doc: open.doc, path: open.path }, { priority: 7 })
          saved = true
        }
        this.sendTabs(win)
        return { ok: true, saved }
      } catch (error) {
        log.warn(`oficina: no se pudo cambiar la contraseña (${error instanceof EngineError ? error.code : '?'})`)
        return { ok: false, saved: false }
      }
    })
    // «Guardar como imagen…» (menú del botón derecho de una imagen): la imagen tal cual está en el
    // documento, o en PNG o JPEG. Solo se toma el nombre del archivo de la dirección, y tiene que ser
    // uno de los medios de ese documento (A01:2025).
    ipcMain.handle('office:saveImage', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      const { doc, url } = (typeof raw === 'object' && raw !== null ? raw : {}) as { doc?: unknown; url?: unknown }
      const open = win && typeof doc === 'string' ? win.docs.get(doc) : undefined
      if (!win || !open || typeof url !== 'string' || url.length > 4000) return false
      // El nombre suelto («image-….png», lo insertado), «media/…» o la dirección del documento («…/__doc__/<doc>/media/…»).
      const found = /^(?:(?:.*?\/)?(?:__doc__\/(o[0-9a-f]{16})\/)?media\/)?([^/?#]+)(?:[?#].*)?$/.exec(url)
      let name = ''
      try {
        name = found ? decodeURIComponent(found[2]) : ''
      } catch {
        return false
      }
      if (!found || (found[1] && found[1] !== open.doc) || !MEDIA_NAME.test(name)) return false
      const T = L.main.office.saveImage
      try {
        const { binary } = await this.engine.request('office.media', { doc: open.doc, name }, { priority: 8 })
        if (!binary) throw new Error('sin imagen')
        const original = extname(name).toLowerCase().replace('.jpeg', '.jpg')
        const label = (ext: string): string => fmt(T.format, { format: ext.slice(1).toUpperCase() })
        const choices = [...new Set([original, '.png', '.jpg'])]
        const folder = open.path ? dirname(open.path) : app.getPath('pictures')
        const picked = await dialog.showSaveDialog(win.window, {
          title: T.title,
          defaultPath: join(folder, `${fmt(T.name, { name: parse(open.name).name })}${original}`),
          filters: choices.map((ext) => ({ name: label(ext), extensions: ext === '.jpg' ? ['jpg', 'jpeg'] : [ext.slice(1)] }))
        })
        if (picked.canceled || !picked.filePath) return false
        let dest = picked.filePath
        let ext = extname(dest).toLowerCase().replace('.jpeg', '.jpg')
        if (!choices.includes(ext)) {
          dest = `${dest}${original}`
          ext = original
        }
        let data: Buffer = Buffer.from(binary)
        if (ext !== original) {
          // A PNG o JPEG con lo que sabe leer Chromium; un dibujo vectorial (EMF, WMF…) no se puede.
          const image = nativeImage.createFromBuffer(data)
          if (image.isEmpty()) {
            this.notify(win, 'warning', fmt(T.convert, { format: ext.slice(1).toUpperCase(), original: original.slice(1).toUpperCase() }))
            return false
          }
          data = ext === '.png' ? image.toPNG() : image.toJPEG(92)
        }
        await writeFile(dest, data)
        return true
      } catch {
        this.notify(win, 'error', T.failed)
        return false
      }
    })
    ipcMain.handle('office:enableEditing', (event, raw: unknown) => {
      const win = this.uiSender(event)
      const open = win && typeof raw === 'string' ? win.docs.get(raw) : undefined
      if (!win || !open) return false
      open.protectedView = false
      log.info('oficina: edición habilitada')
      this.sendTabs(win)
      return true
    })
    ipcMain.handle('office:showInFolder', (event, raw: unknown) => {
      const win = this.uiSender(event)
      const open = win && typeof raw === 'string' ? win.docs.get(raw) : undefined
      if (!open?.path || !existsSync(open.path)) return false
      shell.showItemInFolder(open.path)
      return true
    })
    // «Firmar…»: el formato (PDF/A o PDF) y si va junto al documento; lo demás lo decide este proceso.
    ipcMain.handle('office:sign', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      const { doc, pdfa, here } = (typeof raw === 'object' && raw !== null ? raw : {}) as { doc?: unknown; pdfa?: unknown; here?: unknown }
      const open = win && typeof doc === 'string' ? win.docs.get(doc) : undefined
      if (!win || !open || typeof pdfa !== 'boolean' || typeof here !== 'boolean') return false
      return this.signDoc(win, open, pdfa, here)
    })
    ipcMain.handle('office:export', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      const { doc, format } = (raw ?? {}) as { doc?: unknown; format?: unknown }
      const open = win && typeof doc === 'string' ? win.docs.get(doc) : undefined
      return win && open && typeof format === 'string' ? this.exportDoc(win, open, format) : false
    })
    // Comparar o combinar con un documento que no está abierto (solo Documentos).
    ipcMain.handle('office:compareFile', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      const open = win && typeof raw === 'string' ? win.docs.get(raw) : undefined
      return win && open && open.kind === 'word' ? this.compareFile(win, open) : null
    })
    // Combinar correspondencia: dónde, cada copia, cancelar y terminar (solo Documentos, desde su interfaz).
    ipcMain.handle('office:mergeBegin', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      const { doc, mode, format, names } = (typeof raw === 'object' && raw !== null ? raw : {}) as { doc?: unknown; mode?: unknown; format?: unknown; names?: unknown }
      const open = win && typeof doc === 'string' ? win.docs.get(doc) : undefined
      if (!win || !open || open.kind !== 'word' || (mode !== 'single' && mode !== 'files' && mode !== 'print') || (format !== 'docx' && format !== 'pdf')) return null
      return this.mergeBegin(win, open, mode, format, Array.isArray(names) ? names : [])
    })
    ipcMain.handle('office:mergeWrite', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      const { job, index, data } = (typeof raw === 'object' && raw !== null ? raw : {}) as { job?: unknown; index?: unknown; data?: unknown }
      const entry = typeof job === 'number' ? this.mergeJobs.get(job) : undefined
      if (!win || !entry || entry.win !== win || !Number.isInteger(index) || typeof data !== 'string') return { ok: false, error: L.main.errors.invalidParams }
      return this.mergeWrite(entry, index as number, data)
    })
    ipcMain.on('office:mergeCancel', (event, raw: unknown) => {
      const win = this.uiSender(event)
      const entry = typeof raw === 'number' ? this.mergeJobs.get(raw) : undefined
      if (win && entry && entry.win === win && entry.request !== null) this.engine.cancel(entry.request)
    })
    ipcMain.handle('office:mergeEnd', (event, raw: unknown) => {
      const win = this.uiSender(event)
      const { job, show } = (typeof raw === 'object' && raw !== null ? raw : {}) as { job?: unknown; show?: unknown }
      const entry = typeof job === 'number' ? this.mergeJobs.get(job) : undefined
      return win && entry && entry.win === win ? this.mergeEnd(job as number, show === true) : false
    })
    ipcMain.handle('office:new', async (event) => {
      const win = this.uiSender(event)
      return win ? this.create(win.kind) : false
    })
    // Los recientes de la app: la interfaz ve el nombre y la carpeta que lo
    // contiene, nunca la ruta (comparte origen con los editores).
    ipcMain.handle('office:recent', (event) => {
      const win = this.uiSender(event)
      return win ? this.recentFor(win.kind) : []
    })
    ipcMain.handle('office:openRecent', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      const entry = win && typeof raw === 'string' ? this.options.recents.list().find((r) => r.id === raw) : undefined
      if (!win || !entry) return false
      if (!existsSync(entry.path)) {
        this.options.recents.forget(entry.id)
        this.notify(win, 'info', fmt(L.main.office.recentMissing, { name: basename(entry.path) }))
        return false
      }
      return this.open(entry.path)
    })
    ipcMain.handle('office:recoverable', async (event) => {
      const win = this.uiSender(event)
      return win ? this.recoverable(win.kind) : []
    })
    ipcMain.handle('office:recover', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      return win && typeof raw === 'string' && DOC_ID.test(raw) ? this.recover(win, raw) : false
    })
    ipcMain.handle('office:discardRecovery', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      if (!win) return []
      if (typeof raw === 'string' && DOC_ID.test(raw) && (await this.recoverable(win.kind)).some((d) => d.id === raw)) {
        await this.engine.request('office.discardRecovery', { id: raw }, { priority: 8 }).catch(() => undefined)
      }
      return this.recoverable(win.kind)
    })
    // Fuentes que faltan: qué se puede hacer, instalarlas y «Ahora no».
    ipcMain.handle('office:fontsInfo', (event, raw: unknown) => {
      const win = this.uiSender(event)
      const open = win && typeof raw === 'string' ? win.docs.get(raw) : undefined
      return { fonts: open ? this.missingFonts(open).map(lookupFont) : [] }
    })
    ipcMain.handle('office:installFonts', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      const { doc, names } = (raw ?? {}) as { doc?: unknown; names?: unknown }
      const open = win && typeof doc === 'string' ? win.docs.get(doc) : undefined
      if (!win || !open || !Array.isArray(names)) return { installed: [], failed: [] }
      return this.installFonts(open, names.filter((n): n is string => typeof n === 'string'))
    })
    ipcMain.handle('office:legal', async (event, raw: unknown) => {
      const legal = ['notice', 'license', 'thirdParty', 'source', 'original'] as const
      const what = legal.find((w) => w === raw)
      if (!this.uiSender(event) || !what || !this.setup) return false
      return openOfficeLegal(this.setup.piece, what, lang)
    })
    ipcMain.handle('office:dismissFonts', (event, raw: unknown) => {
      const win = this.uiSender(event)
      const { doc, forever } = (raw ?? {}) as { doc?: unknown; forever?: unknown }
      const open = win && typeof doc === 'string' ? win.docs.get(doc) : undefined
      if (!win || !open) return false
      if (forever === true) this.options.ignoredFonts.add(this.missingFonts(open))
      open.fontsDismissed = true
      this.sendTabs(win)
      return true
    })
    ipcMain.handle('office:forgetRecent', (event, raw: unknown) => {
      const win = this.uiSender(event)
      if (!win) return []
      if (typeof raw === 'string') this.options.recents.forget(raw)
      return this.recentFor(win.kind)
    })

    // Cortar, copiar y pegar desde el menú de Molino: en el marco que tiene el teclado
    // (el editor), como si se pulsara Ctrl+X, Ctrl+C o Ctrl+V.
    ipcMain.handle('office:clipboard', (event, raw: unknown) => {
      const win = this.uiSender(event)
      if (!win || (raw !== 'cut' && raw !== 'copy' && raw !== 'paste')) return false
      const contents = win.window.webContents
      if (raw === 'cut') contents.cut()
      else if (raw === 'copy') contents.copy()
      else contents.paste()
      return true
    })

    // Copiar un texto de la interfaz (el resultado de la IA): sin permiso de portapapeles en la página.
    ipcMain.handle('office:copyText', (event, raw: unknown) => {
      if (!this.uiSender(event) || typeof raw !== 'string' || raw.length > 5_000_000) return false
      clipboard.writeText(raw)
      return true
    })

    // Abrir un vínculo del documento (menú del botón derecho): solo web y correo, y
    // siempre preguntando con el destino real, como en los PDF (A01:2025).
    ipcMain.handle('office:openLink', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      if (!win || typeof raw !== 'string' || raw.length > 2000) return false
      let url: URL
      try {
        url = new URL(raw)
      } catch {
        return false
      }
      if (!['http:', 'https:', 'mailto:'].includes(url.protocol)) return false
      const answer = await this.ask(win, {
        type: 'question',
        buttons: [L.common.open, L.common.cancel],
        defaultId: 1,
        cancelId: 1,
        title: L.main.link.title,
        message: url.protocol === 'mailto:' ? L.main.link.mail : fmt(L.main.link.web, { host: url.host }),
        detail: url.href.slice(0, 400)
      })
      if (answer !== 0) return false
      await shell.openExternal(url.href)
      return true
    })

    // ---- plantillas para empezar
    ipcMain.handle('office:templates', (event) => {
      const win = this.uiSender(event)
      return win ? this.templates(win.kind) : []
    })
    ipcMain.handle('office:fromTemplate', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      return win && typeof raw === 'string' ? this.fromTemplate(win.kind, raw) : false
    })

    // ---- la IA local (Ajustes → IA de Molino), sobre un documento de la ventana
    ipcMain.handle('office:aiStatus', (event) => (this.uiSender(event) ? this.options.ai.status() : { on: false, ready: false }))
    ipcMain.handle('office:ai', async (event, raw: unknown) => {
      const win = this.uiSender(event)
      const { doc, method, params, call } = (raw ?? {}) as { doc?: unknown; method?: unknown; params?: unknown; call?: unknown }
      const open = win && typeof doc === 'string' ? win.docs.get(doc) : undefined
      const callId = typeof call === 'number' && Number.isInteger(call) && call > 0 && call < 2_000_000_000 ? call : 0
      if (!win || !open || typeof method !== 'string' || !OFFICE_AI.has(method) || !params || typeof params !== 'object' || Array.isArray(params) || !callId) {
        return { error: { code: 'invalid_params', message: L.main.errors.invalidParams } }
      }
      try {
        const { result } = await this.engine.request(
          method,
          { ...(params as Record<string, unknown>), doc: open.doc },
          {
            priority: 6,
            onId: (id) => this.aiCalls.set(callId, id),
            onProgress: (data) => {
              if (!win.window.isDestroyed()) win.window.webContents.send('office:aiProgress', { call: callId, ...data })
            }
          }
        )
        return { result }
      } catch (error) {
        const e = error as { code?: unknown; message?: unknown }
        return { error: { code: typeof e.code === 'string' ? e.code : 'ai_failed', message: typeof e.message === 'string' ? e.message : String(error) } }
      } finally {
        this.aiCalls.delete(callId)
      }
    })
    ipcMain.on('office:aiCancel', (event, raw: unknown) => {
      if (!this.uiSender(event) || typeof raw !== 'number') return
      const id = this.aiCalls.get(raw)
      if (id !== undefined) this.engine.cancel(id)
    })

    // ---- el puente de cada editor
    ipcMain.handle('office:canvas', (event, raw: unknown) => {
      const found = this.editorDoc(event, raw)
      if (!found || found.open.canvas === null) return null
      const canvas = { b64: found.open.canvas, len: found.open.canvasLength }
      found.open.canvas = null
      return canvas
    })
    ipcMain.handle('office:changes', async (event, raw: unknown) => {
      const { doc, list, index } = (raw ?? {}) as { doc?: unknown; list?: unknown; index?: unknown }
      const found = this.editorDoc(event, doc)
      if (!found || !Array.isArray(list) || !list.every((c) => typeof c === 'string') || list.length > 1_000_000) return { ok: false }
      const from = Number.isInteger(index) && (index as number) >= 0 ? (index as number) : null
      // El motor comprueba la forma de cada cambio; aquí solo van en orden y con la misma prioridad que guardar.
      const { result } = await this.engine.request<{ applied?: number }>(
        'office.changes',
        { doc: found.open.doc, index: from, count: list.length },
        { binary: Buffer.from(list.join('\n'), 'latin1'), priority: 7 }
      )
      return { ok: true, applied: result.applied }
    })
    ipcMain.handle('office:save', async (event, raw: unknown) => {
      const { doc, saveAs, format, options } = (raw ?? {}) as { doc?: unknown; saveAs?: unknown; format?: unknown; options?: unknown }
      const found = this.editorDoc(event, doc)
      if (!found) return { error: 2 }
      const code = await this.save(found.win, found.open, saveAs === true, Number.isInteger(format) ? (format as number) : 0, options)
      found.open.pendingSave?.(code)
      return { error: code }
    })
    ipcMain.handle('office:pickImage', async (event, raw: unknown) => {
      const found = this.editorDoc(event, raw)
      if (!found) return { name: '' }
      const picked = await dialog.showOpenDialog(found.win.window, {
        title: L.main.dialogs.pickImage,
        properties: ['openFile'],
        filters: [{ name: L.main.office.filters.images, extensions: IMAGE_SUFFIXES.map((s) => s.slice(1)) }]
      })
      const file = picked.canceled ? undefined : picked.filePaths[0]
      const ext = file ? extname(file).toLowerCase() : ''
      if (!file || !IMAGE_SUFFIXES.includes(ext)) return { name: '' }
      try {
        if ((await stat(file)).size > MAX_IMAGE) return { name: '' }
        const data = await readFile(file)
        const { result } = await this.engine.request<{ name?: unknown }>('office.addMedia', { doc: found.open.doc, ext }, { binary: data, priority: 7 })
        return { name: typeof result.name === 'string' && MEDIA_NAME.test(result.name) ? result.name : '' }
      } catch {
        return { name: '' }
      }
    })
    // Vídeo o audio (Presentaciones): el medio y una portada sencilla, los dos al documento.
    ipcMain.handle('office:pickMedia', async (event, raw: unknown) => {
      const { doc, kind } = (typeof raw === 'object' && raw !== null ? raw : {}) as { doc?: unknown; kind?: unknown }
      const found = this.editorDoc(event, doc)
      if (!found || found.open.kind !== 'slide' || (kind !== 'video' && kind !== 'audio')) return { name: '' }
      const suffixes = kind === 'video' ? VIDEO_SUFFIXES : AUDIO_SUFFIXES
      const picked = await dialog.showOpenDialog(found.win.window, {
        title: kind === 'video' ? L.main.office.media.pickVideo : L.main.office.media.pickAudio,
        properties: ['openFile'],
        filters: [{ name: kind === 'video' ? L.main.office.media.videos : L.main.office.media.audios, extensions: suffixes.map((s) => s.slice(1)) }]
      })
      const file = picked.canceled ? undefined : picked.filePaths[0]
      const ext = file ? extname(file).toLowerCase() : ''
      if (!file || !suffixes.includes(ext)) return { name: '' }
      try {
        if ((await stat(file)).size > MAX_AV) {
          this.notify(found.win, 'warning', L.main.office.media.tooBig)
          return { name: '' }
        }
        const data = await readFile(file)
        const media = await this.engine.request<{ name?: unknown }>('office.addMedia', { doc: found.open.doc, ext }, { binary: data, priority: 7 })
        const name = typeof media.result.name === 'string' && MEDIA_NAME.test(media.result.name) ? media.result.name : ''
        if (!name) return { name: '' }
        // La portada lleva el nombre del medio: así el motor lo mete en el .pptx al guardar (office.embed_media).
        const cover = await this.engine.request<{ name?: unknown }>('office.addMedia', { doc: found.open.doc, ext: '.png' }, { binary: mediaPoster(kind, name), priority: 7 })
        const poster = typeof cover.result.name === 'string' && MEDIA_NAME.test(cover.result.name) ? cover.result.name : ''
        // Su ruta en la carpeta de trabajo del motor (x2t lo copia de ahí al guardar); solo si es la de ese medio.
        const path = (media.result as { path?: unknown }).path
        const where = typeof path === 'string' && path.length < 1000 && basename(path) === name ? path : ''
        return name && poster && where ? { name, poster, path: where } : { name: '' }
      } catch (error) {
        log.warn(`oficina: no se pudo insertar el medio (${error instanceof EngineError ? error.code : '?'})`)
        if (error instanceof EngineError) this.notify(found.win, 'error', error.message)
        return { name: '' }
      }
    })
    ipcMain.on('office:modified', (event, raw: unknown) => {
      const { doc, value } = (raw ?? {}) as { doc?: unknown; value?: unknown }
      const found = this.editorDoc(event, doc)
      if (!found) return
      found.open.modified = value === true
      this.sendTabs(found.win)
    })
    ipcMain.on('office:ready', (event, raw: unknown) => {
      const found = this.editorDoc(event, raw)
      if (found) log.info(`oficina: documento listo (${found.open.kind})`)
    })
    ipcMain.on('office:fullscreen', (event, raw: unknown) => {
      const { doc, value } = (raw ?? {}) as { doc?: unknown; value?: unknown }
      const found = this.editorDoc(event, doc)
      if (!found) return
      // Presentando con la vista del moderador (o en una pantalla simulada, en pruebas): lo suyo primero.
      if (!this.presenter.fullscreen(found.win.window, value === true)) found.win.window.setFullScreen(value === true)
    })
    // El diccionario personal: lo lee cada editor al empezar y le añade lo que el usuario pide.
    ipcMain.handle('office:userWords', (event, raw: unknown) => (this.editorDoc(event, raw) ? this.options.userWords.list() : []))
    ipcMain.handle('office:addWords', (event, raw: unknown) => {
      const { doc, words } = (raw ?? {}) as { doc?: unknown; words?: unknown }
      if (!this.editorDoc(event, doc) || !Array.isArray(words)) return false
      const list = words.filter((w): w is string => typeof w === 'string').slice(0, 50)
      if (list.length) this.options.userWords.add(list)
      return true
    })
    ipcMain.on('office:log', (event, text: unknown) => {
      // Solo sin empaquetar: lo que cuenta el editor no va al registro del usuario.
      const fromOffice = [...this.windows.values()].some((w) => !w.window.isDestroyed() && w.window.webContents === event.sender)
      if (!app.isPackaged && fromOffice) log.info(`editor: ${String(text).slice(0, 300)}`)
    })
  }

  // ================================================================ guardar

  private async save(win: AppWindow, open: OpenDoc, askedSaveAs: boolean, format: number, rawOptions: unknown): Promise<number> {
    const intent = open.intent && Date.now() - open.intent.at < INTENT_MS ? open.intent.kind : null
    open.intent = null
    const pdf = format === PDF_FORMAT
    const exporting = pdf
    const saveAs = askedSaveAs || intent === 'saveAs'
    const printing = intent === 'print' && pdf
    const current = open.path ? extname(open.path).toLowerCase() : ''
    const keeps = editableSuffixes(open.kind).includes(current)
    // Guardar (sin «como») un documento que se puede escribir en su formato: en el mismo
    // archivo, aunque el editor siga con el formato con el que se abrió (tras «Guardar como»).
    const suffix = pdf ? '.pdf' : !saveAs && keeps ? current : (suffixOf(open.kind, format, current) ?? (keeps ? current : DEFAULT_SUFFIX[open.kind]))
    let dest = open.path
    if (printing) {
      // Para imprimir: un PDF temporal, sin preguntar.
      const folder = join(PRINT_DIR, randomBytes(6).toString('hex'))
      mkdirSync(folder, { recursive: true })
      dest = join(folder, `${parse(open.name).name}.pdf`)
    } else if (saveAs || exporting || !dest || suffix !== current) {
      // Guardar como, PDF, un documento nuevo o uno de un formato que no se escribe (.doc): se pregunta dónde.
      const T = L.main.office.filters
      const F = L.main.office.formats as Record<string, string>
      const folder = open.path ? dirname(open.path) : app.getPath('documents')
      // Con «Guardar como», los formatos de la app en los que se sigue trabajando (el del documento, el primero).
      // (.markdown, solo si es la del documento: es el mismo formato que .md).
      const editable = editableSuffixes(open.kind).filter((s) => s !== '.markdown' || s === current)
      const choices = exporting ? [suffix] : saveAs ? [suffix, ...editable.filter((s) => s !== suffix)] : [suffix]
      const picked = await dialog.showSaveDialog(win.window, {
        defaultPath: join(folder, `${parse(open.name).name}${suffix}`),
        filters: choices.map((s) => ({ name: s === '.pdf' ? T.pdf : (F[s] ?? T[open.kind]), extensions: [s.slice(1)] }))
      })
      if (picked.canceled || !picked.filePath) return 1
      dest = picked.filePath
      // Sin una extensión de las que se pueden elegir, la del formato pedido.
      if (!choices.includes(extname(dest).toLowerCase())) dest = `${dest}${suffix}`
    }
    let options: Record<string, unknown> | undefined
    if (typeof rawOptions === 'string' && rawOptions.length > 0 && rawOptions.length < 65_536) {
      try {
        const parsed = JSON.parse(rawOptions) as unknown
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) options = parsed as Record<string, unknown>
      } catch {
        options = undefined
      }
    }
    const write = (force: boolean): Promise<unknown> =>
      this.engine.request(pdf ? 'office.exportPdf' : 'office.save', { doc: open.doc, path: dest, ...(options ? { options } : {}), ...(force ? { force: true } : {}) }, { priority: 7 })
    try {
      try {
        await write(false)
      } catch (error) {
        // Otro programa (o la sincronización de una nube) lo ha cambiado desde que
        // se abrió o se guardó aquí: se pregunta antes de pisarlo, como en los PDF.
        if (!(error instanceof EngineError && error.code === 'changed_on_disk')) throw error
        const C = L.state.actions.changedOnDisk
        const answer = await this.ask(win, {
          type: 'warning',
          title: L.main.office.apps[win.kind],
          message: C.title,
          detail: C.message,
          buttons: [C.overwrite, L.common.saveAs, L.main.office.cancel],
          defaultId: 1,
          cancelId: 2
        })
        if (answer === 2) return 1
        if (answer === 1) return await this.save(win, open, true, format, rawOptions)
        await write(true)
      }
    } catch (error) {
      log.warn(`oficina: no se pudo guardar (${error instanceof EngineError ? error.code : '?'})`)
      this.notify(win, 'error', fmt(L.main.office.saveFailed, { name: basename(dest) }), error instanceof EngineError ? error.message : undefined)
      return 2
    }
    if (printing) {
      void this.printing.show(win.window, dest, dirname(dest))
      return 0
    }
    if (!exporting) {
      if (dest !== open.path) this.options.recents.add(dest)
      open.recovered = false
      open.path = dest
      open.name = basename(dest)
      open.modified = false
      this.sendTabs(win)
    }
    return 0
  }

  // ============================================================ molino://office

  private async serve(request: Request): Promise<Response> {
    try {
      const url = new URL(request.url)
      if (request.method !== 'GET' || url.host !== HOST) return notFound()
      const path = decodeURIComponent(url.pathname)
      // La interfaz de Molino (compilada con la de Molino PDF): política estricta.
      if (path === '/__molino__/ui/office.html') return await this.file(join(this.options.rendererDir, 'office.html'), { csp: UI_CSP })
      if (path === '/__molino__/ui/presenter.html') return await this.file(join(this.options.rendererDir, 'presenter.html'), { csp: UI_CSP })
      if (path.startsWith('/__molino__/ui/')) {
        const rel = path.slice('/__molino__/ui/'.length)
        if (!UI_ASSET.test(rel)) return notFound()
        return await this.file(inside(this.options.rendererDir, rel), { csp: UI_CSP })
      }
      if (path.startsWith('/__molino__/') && OWN_FILES.has(path.slice('/__molino__/'.length))) {
        return await this.file(join(this.options.rendererDir, 'office', path.slice('/__molino__/'.length)), { bridge: true })
      }
      const setup = this.setup
      if (!setup) return notFound()
      const media = /^\/__doc__\/(o[0-9a-f]{16})\/media\/([^/]+)$/.exec(path)
      if (media) return await this.media(media[1], media[2])
      // Cada editor pide su índice y sus fuentes con su documento delante (bridge.js).
      const docFonts = /^\/__doc__\/(o[0-9a-f]{16})\/(AllFonts\.js|fonts\/(.+))$/.exec(path)
      if (docFonts) {
        const open = this.allDocs().find((d) => d.doc === docFonts[1])
        if (!open) return notFound()
        if (!docFonts[3]) return respond(Buffer.from(open.index?.text ?? setup.allFonts, 'utf8'), MIME['.js'], EDITOR_CSP)
        return await this.font(open, docFonts[3], setup)
      }
      if (path === '/sdkjs/common/AllFonts.js') return respond(Buffer.from(setup.allFonts, 'utf8'), MIME['.js'], EDITOR_CSP)
      if (path.startsWith('/dictionaries/')) return await this.dictionary(setup, path.slice('/dictionaries/'.length))
      return await this.file(inside(join(setup.piece, 'editors'), path.slice(1)), { piece: true, bridge: true })
    } catch {
      return notFound()
    }
  }

  /**
   * Un archivo de los diccionarios del corrector (el Worker de hunspell de los
   * editores los pide como /dictionaries/es_MX/es_MX.aff): los de la pieza y, si
   * no está ahí, los que trae Molino (las variantes del español). De Molino, solo
   * un .aff o un .dic con la forma de un diccionario, dentro de su carpeta.
   */
  private async dictionary(setup: Setup, rel: string): Promise<Response> {
    const own = inside(join(setup.piece, 'dictionaries'), rel)
    if (own && existsSync(own)) return this.file(own, { piece: true, bridge: true })
    if (!/^([a-z]{2,3}_[A-Z]{2})\/\1\.(aff|dic)$/.test(rel)) return notFound()
    return this.file(inside(this.options.dictionariesDir, rel), { piece: true })
  }

  /** Una fuente del índice del editor de ``open``: del equipo o de la pieza (del disco), o una letra incrustada suya (del motor). */
  private async font(open: OpenDoc, file: string, setup: Setup): Promise<Response> {
    if (open.index) {
      if (!open.index.listed.has(fontKey(file))) return notFound()
      const embedded = EMBEDDED_FONT.exec(file)
      if (embedded) {
        if (embedded[1] !== open.doc) return notFound()
        const { binary } = await this.engine.request('office.font', { doc: open.doc, name: embedded[2].toLowerCase() }, { priority: 8 })
        return binary ? respond(binary, 'font/ttf', EDITOR_CSP) : notFound()
      }
      return fontAllowed(file, open.index.listed, setup.folders) ? await this.file(file, { type: 'font/ttf' }) : notFound()
    }
    return fontAllowed(file, setup.listed, setup.folders) ? await this.file(file, { type: 'font/ttf' }) : notFound()
  }

  private async media(doc: string, rawName: string): Promise<Response> {
    const name = decodeURIComponent(rawName)
    if (!MEDIA_NAME.test(name) || !this.allDocs().some((d) => d.doc === doc)) return notFound()
    const { binary } = await this.engine.request('office.media', { doc, name }, { priority: 8 })
    return binary ? respond(binary, MIME[extname(name).toLowerCase()] ?? 'application/octet-stream', EDITOR_CSP) : notFound()
  }

  private async file(path: string | null, opts: { type?: string; piece?: boolean; bridge?: boolean; csp?: string } = {}): Promise<Response> {
    if (!path) return notFound()
    const ext = extname(path).toLowerCase()
    const mime = opts.type ?? MIME[ext] ?? (opts.piece ? DATA : undefined)
    if (!mime) return notFound()
    const data = await readFile(path)
    const csp = opts.csp ?? EDITOR_CSP
    if (ext === '.html' && opts.bridge) {
      // El puente, lo primero de cada página de los editores.
      const html = data.toString('utf8').replace(/<head[^>]*>/i, (head) => head + BRIDGE_TAG)
      return respond(Buffer.from(html, 'utf8'), mime, csp)
    }
    return respond(data, mime, csp)
  }
}

/** La ruta resuelta tiene que seguir dentro de ``root``: un "../" no sale de ahí (A01:2025). */
function inside(root: string, relative: string): string | null {
  const base = normalize(root)
  const full = normalize(join(base, relative))
  return full.startsWith(base + sep) ? full : null
}

function respond(data: Buffer, type: string, csp: string): Response {
  return new Response(new Uint8Array(data), {
    status: 200,
    headers: {
      'Content-Type': type,
      'Content-Security-Policy': csp,
      'X-Content-Type-Options': 'nosniff',
      'Referrer-Policy': 'no-referrer',
      'Cache-Control': 'no-cache'
    }
  })
}

function notFound(): Response {
  return new Response(null, { status: 404 })
}

/** Sin permisos del navegador y sin más red que molino://office (los editores no necesitan nada más). */
function hardenOfficeSession(session: Session): void {
  session.setPermissionRequestHandler((_contents, _permission, callback) => callback(false))
  session.setPermissionCheckHandler(() => false)
  session.webRequest.onBeforeRequest((details, callback) => {
    let allowed = false
    try {
      const url = new URL(details.url)
      allowed = (url.protocol === 'molino:' && url.host === HOST) || ['data:', 'blob:', 'devtools:'].includes(url.protocol)
    } catch {
      allowed = false
    }
    callback({ cancel: !allowed })
  })
}
