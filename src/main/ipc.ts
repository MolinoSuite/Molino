import { randomBytes } from 'node:crypto'
import { existsSync, mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { readFile, stat, writeFile } from 'node:fs/promises'
import { basename, dirname, extname, join } from 'node:path'
import { app, BrowserWindow, clipboard, dialog, ipcMain, shell, type IpcMainEvent, type IpcMainInvokeEvent, type WebContents } from 'electron'
import { z } from 'zod'
import type { EngineStatus, ExportOutcome, InsertOutcome, OpenOutcome, PfxHandle, PickedFile, SaveOutcome } from '@shared/api'
import type { DocDescriptor, EngineErrorInfo, Envelope, MutationResult } from '@shared/types'
import type { AiDownloadProgress, AiKind, AiStatus } from '@shared/ai'
import type { OfficeApp } from '@shared/office'
import { AiError, type AiModels } from './aimodels'
import { storeReviewUrl } from './appx'
import { EngineClient, EngineError } from './engine'
import { fmt, L, lang, locale } from './i18n'
import { log } from './log'
import { openOfficeLegal, type OfficePiece } from './office'
import { officeKindOf, openDefaultApps } from './officeapps'
import { DJVU_EXTENSIONS, IMAGE_EXTENSIONS, PDF_DOCUMENT_EXTENSIONS } from './formats'
import { byName, type ExplorerAction, stem } from './explorer'
import type { PrintService } from './print'
import { CallId, DocId, PageId, PrintStartSchema } from './printschema'
import { isTrustedSender } from './security'
import type { Store } from './store'
import type { WhatsNew } from './whatsnew'
import { openDefaultAppSettings, pdfDefaultStatus } from './defaultApp'
import { feedbackAvailable, sendFeedback } from './feedback'
import { listScanners, scanPages } from './scanner'

/** Código fuente de Molino PDF: con la licencia AGPL, quien recibe la aplicación tiene derecho a él. */
export const SOURCE_URL = 'https://github.com/MolinoSuite/Molino'

/** Donativos voluntarios: dirección fija aquí, nunca recibida de la interfaz. */
const SPONSORS_URL = 'https://github.com/sponsors/CuevasTech'

/** Licencia y avisos de terceros: junto a Molino.exe una vez instalado; en desarrollo, en el proyecto. */
function legalFile(what: 'license' | 'notices'): string | null {
  const base = app.isPackaged ? dirname(process.execPath) : app.getAppPath()
  const name =
    what === 'license'
      ? app.isPackaged
        ? 'LICENSE.txt'
        : 'LICENSE'
      : app.isPackaged
        ? 'THIRD-PARTY-NOTICES.txt'
        : join('build', 'THIRD-PARTY-NOTICES.txt')
  const file = join(base, name)
  return existsSync(file) ? file : null
}

/**
 * Manejadores de los mensajes que envía la interfaz.
 *
 * Reglas (OWASP A01:2025 / A05:2025):
 * 1. Todo mensaje se valida con un esquema antes de usarse.
 * 2. La interfaz nunca aporta rutas de archivo. Las rutas salen de diálogos
 *    nativos, de archivos soltados en la ventana o de la lista de recientes, y
 *    se quedan en este proceso; la interfaz solo maneja identificadores.
 * 3. Solo puede invocar directamente las operaciones del motor de la lista
 *    PASSTHROUGH, que son las que no reciben rutas.
 */

const PASSTHROUGH = new Set<string>([
  'doc.describe', 'doc.unlock', 'doc.undo', 'doc.redo', 'doc.setMetadata', 'doc.outline', 'doc.search',
  'doc.plainText',
  'page.render', 'page.text', 'page.links', 'page.objects', 'page.annots', 'page.widgets', 'page.editables',
  'fonts.list',
  'obj.addText', 'obj.setText', 'obj.setShape', 'obj.addImage', 'obj.addShape', 'obj.transform', 'obj.delete',
  'obj.order',
  'annot.add', 'annot.addMarkup', 'annot.update', 'annot.delete', 'annot.flatten',
  'form.fields', 'form.setValue', 'form.reset', 'form.flatten', 'form.addFields', 'form.updateField',
  'form.deleteFields', 'form.duplicate', 'form.autoDetect', 'form.exportData',
  'edit.replaceText', 'edit.replaceParagraph', 'edit.deleteText', 'edit.deleteImage', 'edit.replaceImage', 'edit.detachImage',
  'pages.rotate', 'pages.delete', 'pages.move', 'pages.duplicate', 'pages.insertBlank', 'pages.crop',
  'tools.protect', 'tools.unprotect', 'tools.sanitize', 'tools.watermark', 'tools.headerFooter',
  'tools.pageNumbers', 'tools.listAdded', 'tools.removeAdded', 'tools.ocr', 'tools.ocrStatus',
  'redact.mark', 'redact.list', 'redact.unmark', 'redact.find', 'redact.apply',
  'sign.certificates', 'sign.fields', 'sign.addField', 'sign.validate',
  // «Comprobar para un trámite» (ops/tramite.py): solo lee el documento abierto.
  'tramite.check',
  'recovery.list', 'recovery.discard',
  'scan.preview', 'scan.update', 'scan.discard',
  // Detección de datos personales (reglas y, con la IA activada, el modelo de entidades)
  'redact.candidates',
  // IA local. «ai.configure» NO está aquí: solo lo envía el proceso principal.
  'ai.search', 'ai.summarize', 'ai.ask', 'ai.transform', 'ai.addNote'
])

const Token = z.string().regex(/^[0-9a-f]{32}$/)
const Binary = z.instanceof(Uint8Array)
/** Una digitalización en curso y sus páginas (engine/molino_engine/ops/scan.py). */
const ScanJob = z.string().regex(/^j[0-9a-f]{16}$/)
const ScanPage = z.string().regex(/^s[0-9]{1,4}$/)

/**
 * Lo que comparten todas las apps de Molino (Ajustes, IA, comentarios, avisos
 * legales): además de la ventana de Molino PDF, se atiende desde la página de
 * la interfaz de Documentos, Hojas y Presentaciones (nunca desde los editores
 * que llevan dentro; officewin.ts, uiSender).
 */
const SHARED_CHANNELS = new Set([
  'settings:get',
  'settings:set',
  'shell:openExternal',
  'about:open',
  'about:office',
  'ai:status',
  'ai:install',
  'ai:cancel',
  'ai:remove',
  'office:status',
  'office:launch',
  'office:defaultApps',
  'office:userWordsList',
  'office:removeUserWords',
  'feedback:available',
  'feedback:send',
  'defaultApp:status',
  'defaultApp:open'
])
/** Y sus avisos, que llegan a todas esas ventanas. */
const SHARED_EVENTS = new Set(['settings:changed', 'ai:progress', 'ai:changed', 'ai:error'])

/**
 * Filtros del diálogo de abrir (es una función: el idioma se fija después de
 * cargar este módulo). DjVu solo con Molino Suite: lo convierte Documentos.
 */
const openFilters = (suite: boolean): Electron.FileFilter[] => {
  const documents = [...PDF_DOCUMENT_EXTENSIONS, ...(suite ? DJVU_EXTENSIONS : [])]
  return [
    { name: L.main.filters.supported, extensions: ['pdf', ...IMAGE_EXTENSIONS, ...documents] },
    { name: 'PDF', extensions: ['pdf'] },
    { name: L.main.filters.images, extensions: IMAGE_EXTENSIONS },
    { name: L.main.filters.documents, extensions: documents }
  ]
}
/** Lo que abre Molino PDF: PDF, imágenes y documentos que el motor convierte a PDF (engine/molino_engine/documents.py). */
const OPENABLE = new Set(['pdf', ...IMAGE_EXTENSIONS, ...PDF_DOCUMENT_EXTENSIONS, ...DJVU_EXTENSIONS].map((e) => `.${e}`))
const PDF_DOCUMENTS = new Set(PDF_DOCUMENT_EXTENSIONS.map((e) => `.${e}`))
const DJVU = new Set(DJVU_EXTENSIONS.map((e) => `.${e}`))
/** Imágenes que se eligen para ponerlas en el documento: la interfaz también las dibuja (Chromium no lee JPEG 2000). */
const PICKABLE_IMAGES = IMAGE_EXTENSIONS.filter((e) => e !== 'jp2')
const MAX_PICKED_IMAGE = 60 * 1024 * 1024

function token(): string {
  return randomBytes(16).toString('hex')
}

function toInfo(error: unknown): EngineErrorInfo {
  if (error instanceof EngineError) return error.toInfo()
  // A la interfaz solo le llega un mensaje genérico, sin rutas ni trazas
  // (A10:2025). Al registro van el tipo y el código del error, no el mensaje: el
  // de un fallo de archivo lleva la ruta, con los nombres del usuario y del
  // documento (A09:2025).
  const code = error instanceof Error ? (error as NodeJS.ErrnoException).code : undefined
  log.error(`error interno: ${error instanceof Error ? error.name : 'desconocido'}${typeof code === 'string' ? ` (${code})` : ''}`)
  return { code: 'internal', message: L.main.errors.unexpected }
}

/** Dónde dejar el PDF de ``path``: a su lado, con su nombre, y «(2)», «(3)»… si ya hay uno: nunca se pisa nada. */
function freeTarget(path: string): string {
  const base = join(dirname(path), stem(basename(path)))
  for (let n = 1; n < 1000; n++) {
    const candidate = n === 1 ? `${base}.pdf` : `${base} (${n}).pdf`
    if (!existsSync(candidate)) return candidate
  }
  throw new EngineError({ code: 'io_error', message: L.main.errors.unexpected })
}

export function isOpenable(path: string): boolean {
  return OPENABLE.has(extname(path).toLowerCase())
}

/** Un documento que el motor de PDF convierte (XPS, libros, cómics, SVG, texto), aunque Documentos también abra alguno. */
function isPdfDocument(path: string): boolean {
  return PDF_DOCUMENTS.has(extname(path).toLowerCase())
}

/** Un DjVu: lo pasa a PDF x2t, el conversor de Documentos (solo con Molino Suite). */
function isDjvu(path: string): boolean {
  return DJVU.has(extname(path).toLowerCase())
}

/**
 * El archivo de origen (al insertar o combinar) pide una contraseña: la de
 * apertura, o la de propietario si su autor no deja reutilizar sus páginas.
 */
function sourceLocked(info: EngineErrorInfo): boolean {
  return (
    info.code === 'needs_password' ||
    info.code === 'wrong_password' ||
    (info.code === 'permission_denied' && info.detail?.action === 'extract')
  )
}

/** Un número entero de 0 a ``below`` - 1 que llega en el detalle de un error del motor (detail.index, detail.pages). */
function intBelow(value: unknown, below: number): number | null {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 && value < below ? value : null
}

/**
 * Datos de un formulario como CSV de dos filas (nombres y valores), para una
 * hoja de cálculo. Separado por punto y coma si en esta región la coma es la
 * de los decimales (como hace Excel), y con BOM para que se lea como UTF-8.
 */
function formCsv(data: Record<string, unknown>): string {
  const decimal = new Intl.NumberFormat(locale).formatToParts(1.5).find((part) => part.type === 'decimal')?.value
  const separator = decimal === ',' ? ';' : ','
  const cell = (value: unknown): string => {
    let text =
      typeof value === 'boolean' ? (value ? L.common.yes : L.common.no) : Array.isArray(value) ? value.map(String).join('; ') : String(value ?? '')
    // Un valor que empieza por = + - @ (o un tabulador) se ejecutaría como
    // fórmula al abrir el CSV en una hoja de cálculo: se neutraliza (inyección CSV, A05:2025).
    if (/^[=+\-@\t\r]/.test(text)) text = `'${text}`
    return /["\r\n]/.test(text) || text.includes(separator) ? `"${text.replace(/"/g, '""')}"` : text
  }
  const names = Object.keys(data)
  return `\uFEFF${names.map(cell).join(separator)}\r\n${names.map((name) => cell(data[name])).join(separator)}\r\n`
}

export class Bridge {
  private window: BrowserWindow | null = null
  /** Ruta en disco de cada documento abierto (null si aún no se ha guardado). */
  private readonly docs = new Map<string, { path: string | null }>()
  /** Archivos que esperan contraseña para abrirse. */
  private readonly pendingOpens = new Map<string, string>()
  /** Archivos .pfx elegidos por el usuario para firmar. */
  private readonly pfxFiles = new Map<string, string>()
  /** Archivo elegido para insertar sus páginas que espera contraseña o una lista de páginas válida. */
  private pendingInsert: { token: string; path: string } | null = null
  /** Archivos que se combinan y esperan la contraseña de uno de ellos (``asking``). */
  private pendingMerge: { token: string; paths: string[]; passwords: Map<string, string>; asking: string } | null = null
  /** Identificador de llamada de la interfaz → identificador interno del motor. */
  private readonly calls = new Map<number, number>()
  /** Impresiones en preparación que la interfaz puede cancelar, por identificador de llamada. */
  private readonly printCancels = new Map<number, () => void>()
  /** Escaneos en curso que la interfaz puede cancelar, igual. */
  private readonly scanCancels = new Map<number, () => void>()
  private allowClose = false
  private rendererReady = false
  private waitingFiles: string[] = []
  /** PDF de Documentos, Hojas o Presentaciones que esperan a la interfaz para imprimirse. */
  private waitingPrints: string[] = []
  /** Y los que esperan para firmarse. */
  private waitingSigns: string[] = []
  /** Y lo pedido desde el menú del Explorador. */
  private waitingActions: { action: ExplorerAction; paths: string[] }[] = []
  /** Si ya se ha dibujado alguna página (se anota una vez en el registro, para las comprobaciones). */
  private firstRender = false

  constructor(
    private readonly engine: EngineClient,
    private readonly store: Store,
    private readonly printer: PrintService,
    private readonly ai: AiModels,
    private readonly office: OfficePiece,
    private readonly whatsNew: WhatsNew
  ) {
    this.register()
    engine.on('down', () => {
      this.docs.clear()
      this.send('engine:down')
    })
    engine.on('ready', () => this.send('engine:status', this.engineStatus()))
  }

  private engineStatus(): EngineStatus {
    return { ready: this.engine.isReady, isolated: this.engine.isolated, windows: !(process.platform === 'linux' && app.commandLine.hasSwitch('no-sandbox')) }
  }

  attach(window: BrowserWindow): void {
    this.window = window
    this.allowClose = false
    this.rendererReady = false
    window.on('close', (event) => {
      if (this.allowClose) return
      // La interfaz decide si hay cambios sin guardar antes de cerrar.
      event.preventDefault()
      this.send('window:close-request')
    })
    window.on('closed', () => {
      this.window = null
    })
  }

  /** El motor tiene fuentes nuevas (Aptos): la interfaz vuelve a pedir la lista. */
  sendFontsChanged(): void {
    this.send('fonts:changed')
  }

  /** Avance de la descarga de los modelos de IA (lo emite aimodels.ts). */
  sendAiProgress(progress: AiDownloadProgress | null): void {
    this.send('ai:progress', progress)
  }

  /** ¿Hay documentos de oficina abiertos? Lo da officewin.ts (index.ts lo conecta). */
  officeBusy: () => boolean = () => false
  /** Abre la ventana de una app de oficina (index.ts lo conecta con officewin.ts). */
  officeLaunch: (app: OfficeApp | 'home' | 'pdf') => void = () => undefined
  /** ¿Lo pide la interfaz de Documentos, Hojas o Presentaciones? (index.ts lo conecta con officewin.ts). */
  sharedSender: (event: IpcMainEvent | IpcMainInvokeEvent) => BrowserWindow | null = () => null
  /** Las ventanas de esas apps, para los avisos compartidos. */
  sharedWindows: () => WebContents[] = () => []

  /** La ventana de Molino PDF o, para lo compartido (SHARED_CHANNELS), la interfaz de las otras apps. */
  private trusted(event: IpcMainEvent | IpcMainInvokeEvent, channel: string): boolean {
    if (isTrustedSender(event, this.window?.webContents ?? null)) return true
    return SHARED_CHANNELS.has(channel) && this.sharedSender(event) !== null
  }

  /** La ventana desde la que se pide algo (para colgar de ella sus cuadros). */
  private senderWindow(event: IpcMainEvent | IpcMainInvokeEvent): BrowserWindow {
    return this.sharedSender(event) ?? this.requireWindow()
  }
  /** Ha cambiado el tema en Ajustes de Molino PDF (index.ts lo lleva a las demás ventanas). */
  onTheme: () => void = () => undefined


  /** Lo que el motor dice de la IA al configurarla: gráfica en uso y si el procesador sirve. */
  private aiEngine: { gpu: string | null; cpuOk: boolean } | null = null

  /**
   * Dice al intermediario qué modelos están listos y si puede usar la gráfica.
   * Las rutas van relativas a la carpeta de modelos y el intermediario vuelve
   * a comprobar que estén dentro; el motor aislado nunca elige qué archivo carga.
   */
  async configureAi(): Promise<void> {
    const tier = this.store.settings.aiTier
    const models: Record<string, { files: Record<string, string>; size: number; ctx?: number }> = {}
    for (const kind of ['llm', 'embed', 'ner', 'unwarp'] as AiKind[]) {
      const ready = await this.ai.ready(tier, kind)
      if (!ready) continue
      const c = ready.component
      models[kind] = {
        files: Object.fromEntries(c.files.map((f) => [f.name.replace(/.[a-z]+$/, ''), `${c.id}/${c.version}/${f.name}`])),
        size: c.files.reduce((sum, f) => sum + f.size, 0),
        ...(c.ctx ? { ctx: c.ctx } : {})
      }
    }
    try {
      const { result } = await this.engine.request<{ gpu?: string | null; cpuOk?: boolean }>(
        'ai.configure',
        { gpu: this.store.settings.aiGpu, models },
        { priority: 9 }
      )
      this.aiEngine = { gpu: result.gpu ?? null, cpuOk: result.cpuOk !== false }
    } catch {
      log.warn('ia: el motor no ha aceptado la configuración')
    }
    this.send('ai:changed')
  }

  /**
   * Una vez por sesión, al poco de abrir: vuelve a comprobar la huella de los
   * modelos instalados (AiModels.recheck). Si alguno está dañado, el motor deja
   * de usarlo (cierra la IA), se borra y la interfaz vuelve a ofrecer la descarga.
   */
  async recheckAi(): Promise<void> {
    try {
      const removed = await this.ai.recheck(this.store.settings.aiTier)
      if (!removed) return
      log.warn(`ia: ${removed} componente(s) no coinciden con su huella; hay que volver a descargarlos`)
      await this.configureAi()
      await this.ai.tidy()
    } catch {
      log.warn('ia: no se pudieron volver a comprobar los modelos')
    }
  }

  /**
   * Quien tenía la IA en Folio la sigue teniendo en Molino PDF: si la carpeta
   * de Folio tiene todos los modelos que faltan, se copian de ahí (comprobados
   * como una descarga). Sin red: si falta alguno, no se hace nada y la descarga
   * la decide el usuario, como siempre. El avance se ve como el de una descarga.
   */
  async adoptLegacyAi(): Promise<void> {
    const tier = this.store.settings.aiTier
    if (tier === 'off' || !(await this.ai.legacyCovers(tier))) return
    try {
      await this.ai.install(tier, { onlyLocal: true })
      log.info('ia: modelos traídos de la instalación anterior')
    } catch (error) {
      log.warn(`ia: no se pudieron traer los modelos de la instalación anterior (${error instanceof AiError ? error.reason : '?'})`)
    }
    await this.configureAi()
  }

  private async aiStatus(): Promise<AiStatus> {
    return { ...(await this.ai.status(this.store.settings.aiTier)), gpu: this.aiEngine?.gpu ?? null, cpuOk: this.aiEngine?.cpuOk ?? true }
  }

  /**
   * La IA para Documentos, Hojas y Presentaciones: si está activada en Ajustes
   * y si ya puede escribir (el modelo de lenguaje está descargado).
   */
  async officeAi(): Promise<{ on: boolean; ready: boolean }> {
    const status = await this.aiStatus()
    const on = status.tier !== 'off'
    return { on, ready: on && status.cpuOk !== false && status.components.some((c) => c.kind === 'llm' && c.installed) }
  }

  /** Cierra en el motor los documentos que queden: sus copias de trabajo se borran y no quedan como «recuperables». */
  private closeEngineDocs(): Promise<unknown> {
    const docs = [...this.docs.keys()]
    this.docs.clear()
    return Promise.allSettled(docs.map((doc) => this.engine.request('doc.close', { doc }, { priority: 10 })))
  }

  private send(channel: string, payload?: unknown): void {
    const contents = this.window?.webContents
    if (contents && !contents.isDestroyed()) contents.send(channel, payload)
    if (SHARED_EVENTS.has(channel)) {
      for (const other of this.sharedWindows()) if (!other.isDestroyed()) other.send(channel, payload)
    }
  }

  /** Registra un manejador que valida el origen y los parámetros, y nunca lanza. */
  private handle<S extends z.ZodTypeAny, R>(
    channel: string,
    schema: S,
    fn: (args: z.infer<S>, event: IpcMainInvokeEvent) => Promise<R> | R
  ): void {
    ipcMain.handle(channel, async (event, raw): Promise<Envelope<R>> => {
      if (!this.trusted(event, channel)) {
        return { ok: false, error: { code: 'forbidden', message: L.main.errors.forbiddenOrigin } }
      }
      const parsed = schema.safeParse(raw)
      if (!parsed.success) {
        return { ok: false, error: { code: 'invalid_params', message: L.main.errors.invalidParams } }
      }
      try {
        return { ok: true, value: await fn(parsed.data, event) }
      } catch (error) {
        return { ok: false, error: toInfo(error) }
      }
    })
  }

  // ---------------------------------------------------------------- abrir

  /**
   * Abre archivos cuyas rutas ha aportado el usuario (diálogo, arrastre, sistema).
   * Uno que ya está abierto se trae delante; con ``fresh`` se vuelve a abrir
   * (acaba de escribirse: lo abierto puede ser una versión anterior).
   */
  async openPaths(paths: string[], password?: string, fresh = false): Promise<OpenOutcome[]> {
    const outcomes: OpenOutcome[] = []
    for (const path of paths.slice(0, 30)) {
      const name = basename(path)
      const already = fresh ? undefined : [...this.docs.entries()].find(([, entry]) => entry.path?.toLowerCase() === path.toLowerCase())
      try {
        if (already) {
          const { result } = await this.engine.request<DocDescriptor>('doc.describe', { doc: already[0] }, { priority: 9 })
          outcomes.push({ ok: true, doc: result })
          continue
        }
        const params: Record<string, unknown> = { path }
        if (password !== undefined && !isDjvu(path)) params.password = password
        // Un DjVu, con su propia operación: es la única de abrir que puede lanzar x2t (engine/molino_engine/broker.py).
        const { result } = await this.engine.request<DocDescriptor>(isDjvu(path) ? 'doc.openDjvu' : 'doc.open', params, { priority: 9 })
        // La ruta es la que eligió el usuario, no la que diga el motor: el motor
        // lee PDF ajenos y no se le deja decidir dónde se guardará después
        // (A01:2025). Del motor solo se toma si el documento tiene archivo
        // propio (una imagen abierta se convierte en un PDF nuevo, sin archivo).
        const own = result.state.path ? path : null
        this.docs.set(result.doc, { path: own })
        if (own) this.store.addRecent(own)
        // Solo el número de páginas: ni el nombre ni la ruta van al registro.
        log.info(`documento abierto (${result.pages.length} páginas)`)
        outcomes.push({ ok: true, doc: result })
      } catch (error) {
        const info = toInfo(error)
        if (info.code === 'needs_password' || info.code === 'wrong_password') {
          const id = token()
          this.pendingOpens.set(id, path)
          outcomes.push({ ok: false, name, error: info, token: id })
        } else {
          if (info.code === 'io_error') this.store.removeRecent(path)
          outcomes.push({ ok: false, name, error: info })
        }
      }
    }
    return outcomes
  }

  /**
   * Imprimir un documento de Documentos, Hojas o Presentaciones: su PDF
   * (temporal, officewin.ts) se abre aquí sin ruta propia ni reciente, y la
   * interfaz saca el cuadro de imprimir de Molino PDF.
   */
  async printFile(path: string): Promise<void> {
    if (!this.rendererReady) {
      this.waitingPrints.push(path)
      return
    }
    try {
      const { result } = await this.engine.request<DocDescriptor>('doc.open', { path }, { priority: 9 })
      this.docs.set(result.doc, { path: null })
      this.send('files:opened', [{ ok: true, doc: result, print: true }])
    } catch (error) {
      this.send('files:opened', [{ ok: false, name: basename(path), error: toInfo(error) }])
    }
  }

  /**
   * Firmar un documento de Documentos, Hojas o Presentaciones: su PDF (o PDF/A,
   * ya guardado donde dijo el usuario, officewin.ts) se abre aquí como
   * cualquier PDF suyo, y la interfaz lo pone en el modo Firmar, lista para
   * elegir el certificado. La firma es la de siempre de Molino PDF.
   */
  async signFile(path: string): Promise<void> {
    if (!isOpenable(path) || extname(path).toLowerCase() !== '.pdf') return
    if (!this.rendererReady) {
      this.waitingSigns.push(path)
      return
    }
    // Recién escrito por el motor de oficina: si ya estaba abierto (se firmó antes), se abre otra vez.
    const outcomes = await this.openPaths([path], undefined, true)
    this.send('files:opened', outcomes.map((outcome) => (outcome.ok ? { ...outcome, sign: true } : outcome)))
  }

  /** Archivos abiertos desde fuera de la interfaz (doble clic, «Abrir con», segunda instancia). */
  async openFromSystem(paths: string[]): Promise<void> {
    const valid = paths.filter(isOpenable)
    if (valid.length === 0) return
    if (!this.rendererReady) {
      // La interfaz aún no escucha: se abrirán en cuanto avise de que está lista.
      this.waitingFiles.push(...valid)
      return
    }
    this.send('files:opened', await this.openPaths(valid))
  }

  /**
   * Lo pedido desde el menú del botón derecho del Explorador o del gestor de
   * archivos (explorer.ts). «Convertir a PDF» deja cada PDF junto a su archivo,
   * sin pisar ninguno, y lo abre; «Combinar» abre un PDF nuevo, sin guardar, con
   * todos en orden de nombre; las demás abren el PDF con su herramienta.
   */
  async explorerAction(action: ExplorerAction, paths: string[]): Promise<void> {
    if (!this.rendererReady) {
      this.waitingActions.push({ action, paths })
      return
    }
    const outcomes: OpenOutcome[] = []
    const fail = (path: string, error: unknown): void => {
      outcomes.push({ ok: false, name: basename(path), error: toInfo(error) })
    }
    // Lo que convierte el motor de PDF va primero: un .txt, un .epub o un .fb2
    // también los abre Documentos, pero «Convertir a PDF» los pasa directamente.
    const byPdfEngine = (path: string): boolean => isOpenable(path) && extname(path).toLowerCase() !== '.pdf'
    const byOffice = (path: string): boolean => !byPdfEngine(path) && officeKindOf(path) !== null
    // Molino PDF suelto no trae Documentos, Hojas y Presentaciones (ni su conversor de DjVu): lo dice por cada uno.
    const needsSuite = (path: string): boolean => {
      if (this.office.available || !(byOffice(path) || isDjvu(path))) return false
      const message = isDjvu(path) ? L.main.explorer.djvuNeeded : L.main.explorer.officeNeeded
      fail(path, new EngineError({ code: 'unsupported', message: fmt(message, { name: basename(path) }) }))
      return true
    }
    try {
      if (action === 'pdf') {
        const list = paths.filter((path) => byPdfEngine(path) || byOffice(path)).slice(0, 50)
        if (list.length === 0) throw new EngineError({ code: 'invalid_params', message: L.main.explorer.nothing })
        for (const [n, path] of list.entries()) {
          if (needsSuite(path)) continue
          this.send('files:busy', { title: L.main.explorer.converting, message: fmt(L.main.explorer.file, { name: basename(path), done: n + 1, total: list.length }) })
          try {
            const target = freeTarget(path)
            if (byOffice(path)) {
              await this.officeToPdf(path, target)
              outcomes.push(...(await this.openPaths([target], undefined, true)))
            } else {
              // Imágenes, con «Crear PDF desde imágenes»; los documentos, como al abrirlos (los convierte el motor).
              const { result } = isDjvu(path)
                ? await this.engine.request<DocDescriptor>('doc.openDjvu', { path }, { priority: 9 })
                : isPdfDocument(path)
                  ? await this.engine.request<DocDescriptor>('doc.open', { path }, { priority: 9 })
                  : await this.engine.request<DocDescriptor>('doc.fromImages', { paths: [path] }, { priority: 9 })
              try {
                const saved = await this.saveTo(result.doc, target, false)
                outcomes.push({ ok: true, doc: { ...result, state: saved.state ?? result.state } })
              } catch (error) {
                await this.engine.request('doc.close', { doc: result.doc }, { priority: 9 }).catch(() => undefined)
                this.docs.delete(result.doc)
                throw error
              }
            }
          } catch (error) {
            fail(path, error)
          }
        }
      } else if (action === 'combinar') {
        const list = byName(paths.filter((path) => isOpenable(path) || byOffice(path))).slice(0, 100)
        if (list.length < 2) throw new EngineError({ code: 'invalid_params', message: L.main.explorer.mergeTwo })
        // Los de oficina y los DjVu se pasan antes a PDF, en una carpeta temporal que se borra al acabar.
        const temp = list.some((path) => byOffice(path) || isDjvu(path)) ? mkdtempSync(join(tmpdir(), 'molino-combinar-')) : null
        try {
          const inputs: string[] = []
          for (const [n, path] of list.entries()) {
            // PDF, imágenes y documentos: los convierte el propio «combinar» del motor.
            if (!byOffice(path) && !isDjvu(path)) {
              inputs.push(path)
              continue
            }
            if (needsSuite(path) || !temp) continue
            this.send('files:busy', { title: L.main.explorer.merging, message: fmt(L.main.explorer.file, { name: basename(path), done: n + 1, total: list.length }) })
            const pdf = join(temp, `${n + 1}.pdf`)
            try {
              if (isDjvu(path)) await this.djvuToPdf(path, pdf)
              else await this.officeToPdf(path, pdf)
              inputs.push(pdf)
            } catch (error) {
              fail(path, error)
            }
          }
          if (inputs.length >= 2) {
            this.send('files:busy', { title: L.main.explorer.merging, message: '' })
            const { result } = await this.engine.request<DocDescriptor>('doc.merge', { paths: inputs }, { priority: 9 })
            this.docs.set(result.doc, { path: null })
            outcomes.push({ ok: true, doc: result })
          }
        } finally {
          if (temp) rmSync(temp, { recursive: true, force: true })
        }
      } else {
        // Una herramienta sobre un PDF: el primero (el menú solo la ofrece con uno).
        const path = paths.find((p) => extname(p).toLowerCase() === '.pdf')
        if (!path) throw new EngineError({ code: 'invalid_params', message: L.main.explorer.nothing })
        const opened = await this.openPaths([path])
        outcomes.push(...opened.map((outcome): OpenOutcome => (outcome.ok ? (action === 'firmar' ? { ...outcome, sign: true } : { ...outcome, tool: action }) : outcome)))
      }
    } catch (error) {
      outcomes.push({ ok: false, name: '', error: toInfo(error) })
    } finally {
      this.send('files:busy', null)
    }
    if (outcomes.length > 0) this.send('files:opened', outcomes)
  }

  /** Un DjVu a PDF (lo convierte x2t al abrirlo, engine/molino_engine/ops/document.py), guardado en ``target``. */
  private async djvuToPdf(path: string, target: string): Promise<void> {
    const { result } = await this.engine.request<DocDescriptor>('doc.openDjvu', { path }, { priority: 9 })
    try {
      await this.engine.request('doc.save', { doc: result.doc, path: target, force: true }, { priority: 9 })
    } finally {
      await this.engine.request('doc.close', { doc: result.doc }, { priority: 9 }).catch(() => undefined)
    }
  }

  /** Un documento de oficina a PDF, con el motor de Documentos, Hojas y Presentaciones (como «molino convertir»). */
  private async officeToPdf(path: string, target: string): Promise<void> {
    const open = async (): Promise<string> => (await this.engine.request<{ doc: string }>('office.open', { path }, { priority: 9 })).result.doc
    let doc: string
    try {
      doc = await open()
    } catch (error) {
      // Recién abierto Molino, las fuentes del equipo aún se están preparando: se espera un poco y se reintenta.
      if (!(error instanceof EngineError) || error.toInfo().code !== 'office_fonts') throw error
      await new Promise((resolve) => setTimeout(resolve, 5000))
      doc = await open()
    }
    try {
      await this.engine.request('office.exportPdf', { doc, path: target }, { priority: 9 })
    } finally {
      await this.engine.request('office.close', { doc }, { priority: 9 }).catch(() => undefined)
    }
  }

  private requireWindow(): BrowserWindow {
    if (!this.window) throw new EngineError({ code: 'internal', message: L.main.errors.noWindow })
    return this.window
  }

  private docPath(doc: string): string | null {
    const entry = this.docs.get(doc)
    if (!entry) throw new EngineError({ code: 'not_found', message: L.main.errors.docClosed })
    return entry.path
  }

  private async docName(doc: string): Promise<string> {
    const { result } = await this.engine.request<DocDescriptor>('doc.describe', { doc }, { priority: 9 })
    return result.state.name
  }

  private async saveTo(doc: string, path: string, force: boolean): Promise<SaveOutcome> {
    const { result } = await this.engine.request<{ state: DocDescriptor['state']; signaturesPreserved: boolean; historyKept?: boolean }>(
      'doc.save',
      { doc, path, force },
      { priority: 9 }
    )
    this.docs.set(doc, { path })
    this.store.addRecent(path)
    return { saved: true, state: result.state, signaturesPreserved: result.signaturesPreserved, historyKept: result.historyKept === true }
  }

  private async saveAs(doc: string, suggestedName?: string): Promise<SaveOutcome> {
    const current = this.docPath(doc)
    const fallbackName = suggestedName ?? (current ? basename(current) : await this.docName(doc))
    const folder = current ? dirname(current) : app.getPath('documents')
    const chosen = await dialog.showSaveDialog(this.requireWindow(), {
      title: L.main.dialogs.savePdf,
      defaultPath: join(folder, fallbackName.toLowerCase().endsWith('.pdf') ? fallbackName : `${fallbackName}.pdf`),
      filters: [{ name: 'PDF', extensions: ['pdf'] }]
    })
    if (chosen.canceled || !chosen.filePath) return { saved: false }
    const path = chosen.filePath.toLowerCase().endsWith('.pdf') ? chosen.filePath : `${chosen.filePath}.pdf`
    // El diálogo del sistema ya ha pedido confirmación si el archivo existía.
    return this.saveTo(doc, path, true)
  }

  private async pickFolder(title: string): Promise<string | null> {
    const chosen = await dialog.showOpenDialog(this.requireWindow(), {
      title,
      properties: ['openDirectory', 'createDirectory']
    })
    return chosen.canceled || chosen.filePaths.length === 0 ? null : chosen.filePaths[0]
  }

  private progressFor(callId: number | undefined) {
    if (callId === undefined) return {}
    return {
      onProgress: (data: { done: number; total: number; message: string; text?: string }) =>
        this.send('engine:progress', { callId, ...data }),
      onId: (id: number) => this.calls.set(callId, id)
    }
  }

  // ------------------------------------------------------------- registro

  private register(): void {
    // ---- motor: operaciones sin rutas
    this.handle(
      'engine:call',
      z.object({
        method: z.string().max(60),
        params: z.record(z.string(), z.unknown()),
        binary: Binary.optional(),
        callId: z.number().int().positive().max(2_000_000_000).optional(),
        priority: z.number().min(0).max(10).optional()
      }),
      async ({ method, params, binary, callId, priority }) => {
        if (!PASSTHROUGH.has(method)) {
          throw new EngineError({ code: 'forbidden', message: L.main.errors.forbiddenOperation })
        }
        try {
          const reply = await this.engine.request(method, params, {
            binary,
            priority: priority ?? 5,
            ...this.progressFor(callId)
          })
          if (method === 'page.render' && !this.firstRender) {
            // Prueba de que la ventana, el proceso principal y el motor funcionan
            // juntos (lo mira scripts/app-check.ps1). Sin datos del documento.
            this.firstRender = true
            log.info('primera página dibujada')
          }
          return { result: reply.result, binary: reply.binary }
        } finally {
          if (callId !== undefined) this.calls.delete(callId)
        }
      }
    )

    ipcMain.handle('engine:status', (event) =>
      isTrustedSender(event, this.window?.webContents ?? null) ? this.engineStatus() : { ready: false, isolated: null, windows: true }
    )

    ipcMain.on('engine:cancel', (event, raw) => {
      if (!isTrustedSender(event, this.window?.webContents ?? null)) return
      const callId = z.number().int().positive().safeParse(raw)
      if (!callId.success) return
      const id = this.calls.get(callId.data)
      if (id !== undefined) this.engine.cancel(id)
      this.printCancels.get(callId.data)?.()
      this.scanCancels.get(callId.data)?.()
    })

    // ---- abrir
    this.handle('files:openDialog', z.undefined(), async () => {
      const chosen = await dialog.showOpenDialog(this.requireWindow(), {
        title: L.common.open,
        properties: ['openFile', 'multiSelections'],
        filters: openFilters(this.office.available)
      })
      return chosen.canceled ? [] : this.openPaths(chosen.filePaths)
    })

    // Las rutas de los archivos soltados las resuelve el preload a partir de los
    // objetos File reales del sistema; la interfaz no puede fabricarlas.
    this.handle('files:openDropped', z.array(z.string().max(32000)).max(30), (paths) =>
      this.openPaths(paths.filter(isOpenable))
    )

    this.handle('files:openRecent', z.string().regex(/^[0-9a-f]{16}$/), async (id) => {
      const path = this.store.recentPath(id)
      if (!path) throw new EngineError({ code: 'not_found', message: L.main.errors.recentGone })
      return this.openPaths([path])
    })

    this.handle('files:retryOpen', z.object({ token: Token, password: z.string().max(1024) }), async ({ token: id, password }) => {
      const path = this.pendingOpens.get(id)
      if (!path) throw new EngineError({ code: 'not_found', message: L.main.errors.openExpired })
      const [outcome] = await this.openPaths([path], password)
      this.pendingOpens.delete(id)
      return outcome
    })

    // ---- guardar y cerrar
    this.handle('files:save', z.object({ doc: DocId, force: z.boolean().optional() }), async ({ doc, force }) => {
      const path = this.docPath(doc)
      return path ? this.saveTo(doc, path, force ?? false) : this.saveAs(doc)
    })

    this.handle('files:saveAs', z.object({ doc: DocId, suggestedName: z.string().max(200).optional() }), ({ doc, suggestedName }) =>
      this.saveAs(doc, suggestedName ? basename(suggestedName) : undefined)
    )

    this.handle('files:close', DocId, async (doc) => {
      this.docs.delete(doc)
      await this.engine.request('doc.close', { doc }, { priority: 9 })
      return null
    })

    this.handle('files:showInFolder', DocId, (doc) => {
      const path = this.docPath(doc)
      if (path) shell.showItemInFolder(path)
      return null
    })

    this.handle('files:pickImage', z.undefined(), async (): Promise<PickedFile | null> => {
      const chosen = await dialog.showOpenDialog(this.requireWindow(), {
        title: L.main.dialogs.pickImage,
        properties: ['openFile'],
        filters: [{ name: L.main.filters.images, extensions: PICKABLE_IMAGES }]
      })
      if (chosen.canceled || chosen.filePaths.length === 0) return null
      const path = chosen.filePaths[0]
      const info = await stat(path)
      if (!info.isFile() || info.size > MAX_PICKED_IMAGE) {
        throw new EngineError({ code: 'invalid_file', message: L.main.errors.imageTooLarge })
      }
      return { name: basename(path), data: new Uint8Array(await readFile(path)) }
    })

    // ---- documentos nuevos (aún sin archivo: se guardarán con «Guardar como»)
    const adopt = (doc: DocDescriptor): OpenOutcome => {
      this.docs.set(doc.doc, { path: null })
      return { ok: true, doc }
    }

    // Documento recuperado tras un cierre inesperado: no tiene archivo propio
    // (se guarda con «Guardar como»), igual que uno nuevo.
    this.handle('files:recover', z.object({ id: DocId, password: z.string().max(1024).optional() }), async ({ id, password }) => {
      try {
        const params: Record<string, unknown> = { id }
        if (password !== undefined) params.password = password
        const { result } = await this.engine.request<DocDescriptor>('recovery.open', params, { priority: 9 })
        return adopt(result)
      } catch (error) {
        return { ok: false, name: '', error: toInfo(error) } satisfies OpenOutcome
      }
    })

    // Tamaño de página en puntos y número de páginas, con los límites del motor
    // (engine/molino_engine/ops/pages.py: MIN_SIDE, MAX_SIDE, MAX_NEW_PAGES).
    const Side = z.number().min(3).max(14_400)
    this.handle(
      'files:newBlank',
      z.object({ width: Side, height: Side, count: z.number().int().min(1).max(500) }).strict().optional(),
      async (options) => {
        const { result } = await this.engine.request<DocDescriptor>('doc.create', options ?? {}, { priority: 9 })
        return adopt(result)
      }
    )

    // Sin opciones se eligen los archivos; con ellas se reintenta la combinación
    // elegida antes, con la contraseña del archivo que la pedía.
    this.handle(
      'files:merge',
      z.object({ token: Token, password: z.string().max(1024) }).strict().optional(),
      async (retry): Promise<OpenOutcome | null> => {
        let paths: string[]
        let passwords: Map<string, string>
        if (retry) {
          const pending = this.pendingMerge
          if (!pending || pending.token !== retry.token) {
            throw new EngineError({ code: 'not_found', message: L.main.errors.pickFileAgain })
          }
          pending.passwords.set(pending.asking, retry.password)
          ;({ paths, passwords } = pending)
        } else {
          const chosen = await dialog.showOpenDialog(this.requireWindow(), {
            title: L.main.dialogs.pickMerge,
            properties: ['openFile', 'multiSelections'],
            filters: openFilters(false) // combinar e insertar no admiten DjVu: se abre antes
          })
          if (chosen.canceled || chosen.filePaths.length === 0) return null
          if (chosen.filePaths.length < 2) {
            throw new EngineError({ code: 'invalid_params', message: L.main.errors.mergeTwo })
          }
          paths = chosen.filePaths
          passwords = new Map()
        }
        this.pendingMerge = null
        try {
          const params = passwords.size > 0 ? { paths, passwords: Object.fromEntries(passwords) } : { paths }
          const { result } = await this.engine.request<DocDescriptor>('doc.merge', params, { priority: 9 })
          return adopt(result)
        } catch (error) {
          if (!(error instanceof EngineError)) throw error
          const info = error.toInfo()
          const index = intBelow(info.detail?.index, paths.length)
          if (!sourceLocked(info) || index === null) throw error
          // La interfaz pide la contraseña de ese archivo; solo recibe su nombre,
          // no la ruta (el detalle del error del motor la lleva).
          const id = token()
          this.pendingMerge = { token: id, paths, passwords, asking: paths[index] }
          return { ok: false, name: basename(paths[index]), error: { code: info.code, message: info.message }, token: id }
        }
      }
    )

    this.handle(
      'files:fromImages',
      z.object({ mode: z.enum(['auto', 'a4', 'letter', 'image']), margin: z.number().min(0).max(200) }).strict().optional(),
      async (options) => {
        const chosen = await dialog.showOpenDialog(this.requireWindow(), {
          title: L.main.dialogs.pickImages,
          properties: ['openFile', 'multiSelections'],
          filters: [{ name: L.main.filters.images, extensions: IMAGE_EXTENSIONS }]
        })
        if (chosen.canceled || chosen.filePaths.length === 0) return null
        const { result } = await this.engine.request<DocDescriptor>('doc.fromImages', { ...options, paths: chosen.filePaths }, { priority: 9 })
        return adopt(result)
      }
    )

    // ---- digitalizar: fotos o escáner → PDF (engine/molino_engine/ops/scan.py)
    this.handle('scan:devices', z.undefined(), () => listScanners())

    this.handle('scan:fromImages', z.object({ job: ScanJob.nullable(), callId: CallId.optional() }), async ({ job, callId }) => {
      const chosen = await dialog.showOpenDialog(this.requireWindow(), {
        title: L.main.dialogs.pickPhotos,
        properties: ['openFile', 'multiSelections'],
        filters: [{ name: L.main.filters.photos, extensions: IMAGE_EXTENSIONS }]
      })
      if (chosen.canceled || chosen.filePaths.length === 0) return null
      // El motor admite 100 por tanda (A06:2025): mejor decirlo que dejar fuera fotos sin avisar.
      if (chosen.filePaths.length > 100) {
        throw new EngineError({ code: 'invalid_params', message: L.main.errors.tooManyPhotos })
      }
      try {
        const params = { ...(job ? { job } : {}), paths: chosen.filePaths, detect: true }
        return (await this.engine.request('scan.add', params, { priority: 9, ...this.progressFor(callId) })).result
      } finally {
        if (callId !== undefined) this.calls.delete(callId)
      }
    })

    this.handle(
      'scan:fromScanner',
      z.object({
        job: ScanJob.nullable(),
        device: z.string().min(1).max(300),
        source: z.enum(['flatbed', 'feeder', 'duplex']),
        color: z.enum(['color', 'gray', 'bw']),
        dpi: z.union([z.literal(150), z.literal(200), z.literal(300)]),
        callId: CallId.optional()
      }),
      async ({ job, callId, ...request }) => {
        const controller = new AbortController()
        if (callId !== undefined) this.scanCancels.set(callId, () => controller.abort())
        // Carpeta propia y vacía para lo que escanee: se borra al terminar, pase lo que pase.
        const folder = mkdtempSync(join(app.getPath('temp'), 'molino-escaneo-'))
        try {
          const pages = await scanPages(request, folder, controller.signal)
          const params = { ...(job ? { job } : {}), paths: pages, detect: false, dpi: request.dpi }
          return (await this.engine.request('scan.add', params, { priority: 9, ...this.progressFor(callId) })).result
        } finally {
          if (callId !== undefined) {
            this.scanCancels.delete(callId)
            this.calls.delete(callId)
          }
          rmSync(folder, { recursive: true, force: true })
        }
      }
    )

    this.handle(
      'scan:build',
      z.object({
        job: ScanJob,
        pages: z.array(ScanPage).min(1).max(300),
        style: z.enum(['auto', 'color', 'gray', 'bw', 'original']),
        ocr: z.boolean(),
        unwarp: z.boolean().default(false),
        callId: CallId.optional()
      }),
      async ({ callId, ...params }) => {
        try {
          const { result } = await this.engine.request<DocDescriptor>('scan.build', params, { priority: 9, ...this.progressFor(callId) })
          return adopt(result)
        } finally {
          if (callId !== undefined) this.calls.delete(callId)
        }
      }
    )

    // ---- páginas con archivos
    // Páginas de otro archivo: todas o las de ``pick`` (posiciones desde 0, en
    // ese orden). Si el archivo pide contraseña o no tiene esas páginas, se
    // devuelve un identificador para reintentar sin volver a elegirlo.
    this.handle(
      'files:insertPages',
      z
        .object({
          doc: DocId,
          before: PageId.nullable(),
          pick: z.array(z.number().int().min(0).max(99_999)).min(1).max(100_000).optional(),
          token: Token.optional(),
          password: z.string().max(1024).optional()
        })
        .strict(),
      async ({ doc, before, pick, token: retry, password }): Promise<InsertOutcome | null> => {
        this.docPath(doc)
        let path: string
        if (retry) {
          if (this.pendingInsert?.token !== retry) throw new EngineError({ code: 'not_found', message: L.main.errors.pickFileAgain })
          path = this.pendingInsert.path
        } else {
          const chosen = await dialog.showOpenDialog(this.requireWindow(), {
            title: L.main.dialogs.insertPages,
            properties: ['openFile'],
            filters: openFilters(false)
          })
          if (chosen.canceled || chosen.filePaths.length === 0) return null
          path = chosen.filePaths[0]
        }
        this.pendingInsert = null
        const name = basename(path)
        const params: Record<string, unknown> = { doc, path, before }
        if (pick) params.pick = pick
        if (password !== undefined) params.password = password
        try {
          const { result } = await this.engine.request<MutationResult>('pages.insertFile', params, { priority: 9 })
          return { ok: true, name, result }
        } catch (error) {
          if (!(error instanceof EngineError)) throw error
          const info = error.toInfo()
          // «El archivo no tiene alguna de las páginas indicadas»: se dice cuántas tiene.
          const pages = info.code === 'invalid_params' && pick ? intBelow(info.detail?.pages, 100_001) : null
          if (!sourceLocked(info) && pages === null) throw error
          const id = token()
          this.pendingInsert = { token: id, path }
          return { ok: false, name, token: id, error: { code: info.code, message: info.message, ...(pages !== null ? { detail: { pages } } : {}) } }
        }
      }
    )

    // ---- datos de un formulario a JSON (los lee «molino rellenar») o a CSV (hoja de cálculo)
    this.handle('files:exportFormData', z.object({ doc: DocId, format: z.enum(['json', 'csv']) }).strict(), async ({ doc, format }) => {
      const current = this.docPath(doc)
      const { result } = await this.engine.request<{ data: Record<string, unknown> }>('form.exportData', { doc }, { priority: 9 })
      if (Object.keys(result.data).length === 0) {
        throw new EngineError({ code: 'invalid_params', message: L.main.errors.noFormData })
      }
      const name = (current ? basename(current) : await this.docName(doc)).replace(/\.pdf$/i, '')
      const chosen = await dialog.showSaveDialog(this.requireWindow(), {
        title: L.main.dialogs.exportFormData,
        defaultPath: join(current ? dirname(current) : app.getPath('documents'), `${fmt(L.main.fileNames.formData, { name })}.${format}`),
        filters: [{ name: format === 'json' ? 'JSON' : 'CSV', extensions: [format] }]
      })
      if (chosen.canceled || !chosen.filePath) return { done: false } satisfies ExportOutcome
      const path = chosen.filePath.toLowerCase().endsWith(`.${format}`) ? chosen.filePath : `${chosen.filePath}.${format}`
      // El diálogo del sistema ya ha preguntado si se reemplaza un archivo existente.
      try {
        await writeFile(path, format === 'json' ? `${JSON.stringify(result.data, null, 2)}\n` : formCsv(result.data), 'utf8')
      } catch {
        throw new EngineError({ code: 'io_error', message: L.main.errors.writeFailed })
      }
      return { done: true, files: [path], detail: { fields: Object.keys(result.data).length } } satisfies ExportOutcome
    })

    this.handle('files:extractPages', z.object({ doc: DocId, pages: z.array(PageId).min(1).max(100000) }), async ({ doc, pages }) => {
      const current = this.docPath(doc)
      const name = (current ? basename(current) : await this.docName(doc)).replace(/\.pdf$/i, '')
      const chosen = await dialog.showSaveDialog(this.requireWindow(), {
        title: L.main.dialogs.extractPages,
        defaultPath: join(current ? dirname(current) : app.getPath('documents'), fmt(L.main.fileNames.extract, { name })),
        filters: [{ name: 'PDF', extensions: ['pdf'] }]
      })
      if (chosen.canceled || !chosen.filePath) return { done: false } satisfies ExportOutcome
      const path = chosen.filePath.toLowerCase().endsWith('.pdf') ? chosen.filePath : `${chosen.filePath}.pdf`
      const { result } = await this.engine.request<Record<string, unknown>>('pages.extract', { doc, pages, path }, { priority: 9 })
      return { done: true, files: [path], detail: result } satisfies ExportOutcome
    })

    this.handle(
      'files:splitPages',
      z.object({ doc: DocId, options: z.record(z.string(), z.unknown()), callId: z.number().int().positive().optional() }),
      async ({ doc, options, callId }) => {
        this.docPath(doc)
        const dir = await this.pickFolder(L.main.dialogs.filesFolder)
        if (!dir) return { done: false } satisfies ExportOutcome
        const { result } = await this.engine.request<{ files: string[] } & Record<string, unknown>>(
          'pages.split',
          { ...options, doc, dir },
          { priority: 9, ...this.progressFor(callId) }
        )
        return { done: true, files: result.files, detail: result } satisfies ExportOutcome
      }
    )

    // ---- exportar
    this.handle(
      'files:exportAs',
      z.object({
        doc: DocId,
        kind: z.enum(['optimize', 'images', 'text', 'word', 'odt', 'excel', 'powerpoint', 'html', 'markdown', 'tiff']),
        options: z.record(z.string(), z.unknown()),
        callId: z.number().int().positive().optional()
      }),
      async ({ doc, kind, options, callId }) => {
        const current = this.docPath(doc)
        const stem = (current ? basename(current) : await this.docName(doc)).replace(/\.pdf$/i, '')
        const folder = current ? dirname(current) : app.getPath('documents')
        const extra = { priority: 9, ...this.progressFor(callId) }
        try {
          if (kind === 'images') {
            const dir = await this.pickFolder(L.main.dialogs.imagesFolder)
            if (!dir) return { done: false } satisfies ExportOutcome
            const { result } = await this.engine.request<{ files: string[] }>(
              'tools.exportImages',
              { ...options, doc, dir, prefix: stem },
              extra
            )
            return { done: true, files: result.files, detail: result } satisfies ExportOutcome
          }
          const spec = {
            optimize: {
              method: 'tools.optimize',
              ext: 'pdf',
              label: 'PDF',
              suffix: L.main.fileNames.compressedSuffix,
              title: L.main.dialogs.saveCompressed
            },
            text: { method: 'tools.exportText', ext: 'txt', label: L.main.filters.text, suffix: '', title: L.main.dialogs.exportText },
            word: { method: 'tools.exportWord', ext: 'docx', label: L.main.office.formats['.docx'], suffix: '', title: L.main.dialogs.exportWord },
            // A ODT: primero a Word y después con el conversor de Documentos (solo con Molino Suite).
            odt: { method: 'tools.exportOdt', ext: 'odt', label: L.main.office.formats['.odt'], suffix: '', title: L.main.dialogs.exportOdt },
            excel: { method: 'tools.exportExcel', ext: 'xlsx', label: L.main.office.formats['.xlsx'], suffix: '', title: L.main.dialogs.exportExcel },
            powerpoint: {
              method: 'tools.exportPowerPoint',
              ext: 'pptx',
              label: L.main.office.formats['.pptx'],
              suffix: '',
              title: L.main.dialogs.exportPowerPoint
            },
            html: { method: 'tools.exportHtml', ext: 'html', label: L.main.office.formats['.html'], suffix: '', title: L.main.dialogs.exportHtml },
            markdown: { method: 'tools.exportMarkdown', ext: 'md', label: L.main.filters.markdown, suffix: '', title: L.main.dialogs.exportMarkdown },
            tiff: { method: 'tools.exportTiff', ext: 'tif', label: L.main.filters.tiff, suffix: '', title: L.main.dialogs.exportTiff }
          }[kind]
          const chosen = await dialog.showSaveDialog(this.requireWindow(), {
            title: spec.title,
            defaultPath: join(folder, `${stem}${spec.suffix}.${spec.ext}`),
            filters: [{ name: spec.label, extensions: [spec.ext] }]
          })
          if (chosen.canceled || !chosen.filePath) return { done: false } satisfies ExportOutcome
          const path = chosen.filePath.toLowerCase().endsWith(`.${spec.ext}`) ? chosen.filePath : `${chosen.filePath}.${spec.ext}`
          if (kind === 'optimize' && current && path.toLowerCase() === current.toLowerCase()) {
            throw new EngineError({
              code: 'invalid_params',
              message: L.main.errors.compressedSameName
            })
          }
          const { result } = await this.engine.request<Record<string, unknown>>(spec.method, { ...options, doc, path }, extra)
          return { done: true, files: [path], detail: result } satisfies ExportOutcome
        } finally {
          if (callId !== undefined) this.calls.delete(callId)
        }
      }
    )

    // ---- firma con certificado
    this.handle('sign:pickPfx', z.undefined(), async (): Promise<PfxHandle | null> => {
      const chosen = await dialog.showOpenDialog(this.requireWindow(), {
        title: L.main.dialogs.pickPfx,
        properties: ['openFile'],
        filters: [{ name: L.main.filters.certificate, extensions: ['pfx', 'p12'] }]
      })
      if (chosen.canceled || chosen.filePaths.length === 0) return null
      const id = token()
      this.pfxFiles.set(id, chosen.filePaths[0])
      return { token: id, name: basename(chosen.filePaths[0]) }
    })

    this.handle('sign:pfxInfo', z.object({ token: Token, password: z.string().max(1024) }), async ({ token: id, password }) => {
      const path = this.pfxFiles.get(id)
      if (!path) throw new EngineError({ code: 'not_found', message: L.main.errors.pickPfxAgain })
      const { result } = await this.engine.request('sign.pfxInfo', { path, password }, { priority: 9 })
      return result
    })

    this.handle(
      'sign:sign',
      z.object({ doc: DocId, request: z.record(z.string(), z.unknown()), image: Binary.optional() }),
      async ({ doc, request, image }) => {
        this.docPath(doc)
        const source = z
          .discriminatedUnion('type', [
            // pin: en Linux, el de la tarjeta o la contraseña principal de Firefox
            // (en Windows lo pide el propio Windows). Solo para esta firma.
            z.object({ type: z.literal('store'), thumbprint: z.string().regex(/^[0-9A-Fa-f]{40}$/), pin: z.string().max(64).optional() }),
            z.object({ type: z.literal('pfx'), token: Token, password: z.string().max(1024) })
          ])
          .parse(request.source)
        let engineSource: Record<string, unknown>
        if (source.type === 'store') {
          engineSource = { type: 'store', thumbprint: source.thumbprint.toUpperCase() }
          if (process.platform === 'win32') {
            // Se pasa el identificador de la ventana para que el aviso de Windows
            // sobre el uso de la clave privada aparezca asociado a la aplicación.
            const handle = this.requireWindow().getNativeWindowHandle()
            const hwnd = handle.length >= 8 ? Number(handle.readBigUInt64LE(0)) : handle.readUInt32LE(0)
            // El motor solo admite identificadores de 32 bits (los de Windows lo
            // son). Si alguna vez no lo fuese, se firma igual sin asociar el aviso.
            if (Number.isSafeInteger(hwnd) && hwnd >= 1 && hwnd <= 0xffffffff) engineSource.hwnd = hwnd
          } else if (source.pin) {
            engineSource.pin = source.pin
          }
        } else {
          const path = this.pfxFiles.get(source.token)
          if (!path) throw new EngineError({ code: 'not_found', message: L.main.errors.pickPfxAgain })
          engineSource = { type: 'pfx', path, password: source.password }
        }
        const { result } = await this.engine.request<MutationResult>(
          'sign.sign',
          { ...request, doc, source: engineSource },
          { priority: 9, binary: image }
        )
        return result
      }
    )

    // ---- imprimir
    this.handle('print:printers', z.undefined(), () => this.printer.printers(this.requireWindow()))

    this.handle(
      'print:start',
      PrintStartSchema,
      async ({ doc, pages, request, callId }) => {
        this.docPath(doc)
        // La cancelación se registra antes de esperar nada: si llega enseguida, no se pierde.
        const controller = new AbortController()
        if (callId !== undefined) this.printCancels.set(callId, () => controller.abort())
        try {
          const { result } = await this.engine.request<DocDescriptor>('doc.describe', { doc }, { priority: 9 })
          // Se respeta la restricción de impresión que haya puesto el autor del PDF.
          if (!result.info.permissions.print) {
            throw new EngineError({ code: 'permission_denied', message: L.main.errors.printNotAllowed })
          }
          await this.printer.print(this.requireWindow(), doc, pages, request, {
            signal: controller.signal,
            onProgress:
              callId === undefined ? undefined : (done, total) => this.send('engine:progress', { callId, done, total, message: '' })
          })
        } finally {
          if (callId !== undefined) this.printCancels.delete(callId)
        }
        return null
      }
    )

    // ---- biblioteca de firmas manuscritas
    ipcMain.handle('signatures:list', (event) =>
      isTrustedSender(event, this.window?.webContents ?? null) ? this.store.signatureList() : []
    )
    ipcMain.handle('signatures:add', (event, raw) => {
      if (!isTrustedSender(event, this.window?.webContents ?? null)) return []
      const parsed = z
        .object({
          kind: z.enum(['signature', 'initials']),
          png: Binary,
          width: z.number().positive().max(10000),
          height: z.number().positive().max(10000)
        })
        .safeParse(raw)
      return parsed.success ? this.store.addSignature(parsed.data) : this.store.signatureList()
    })
    ipcMain.handle('signatures:remove', (event, raw) => {
      if (!isTrustedSender(event, this.window?.webContents ?? null)) return []
      const id = z.string().regex(/^[0-9a-f]{16}$/).safeParse(raw)
      return id.success ? this.store.removeSignature(id.data) : this.store.signatureList()
    })

    // ---- ajustes y recientes
    ipcMain.handle('settings:get', (event) =>
      this.trusted(event, 'settings:get') ? this.store.settings : null
    )
    ipcMain.handle('settings:set', (event, raw) => {
      if (!this.trusted(event, 'settings:set')) return null
      const before = this.store.settings
      const after = this.store.updateSettings(raw)
      // Cambiar el nivel de IA o la gráfica cambia lo que el motor puede cargar.
      if (after.aiTier !== before.aiTier || after.aiGpu !== before.aiGpu) void this.configureAi()
      if (after.theme !== before.theme || JSON.stringify(after.appearance) !== JSON.stringify(before.appearance)) this.onTheme()
      this.send('settings:changed', after)
      return after
    })

    // ---- IA local: modelos (descarga, cancelación, borrado) y estado
    this.handle('ai:status', z.undefined(), () => this.aiStatus())
    this.handle('ai:install', z.undefined(), () => {
      const tier = this.store.settings.aiTier
      if (tier === 'off') return false
      // Sigue en segundo plano; el avance llega por «ai:progress» y el final por «ai:changed» o «ai:error».
      void this.ai
        .install(tier)
        .then(() => this.configureAi())
        .catch((error: unknown) => {
          const reason = error instanceof AiError ? error.reason : 'network'
          if (!(error instanceof AiError)) log.warn(`ia: descarga fallida (${error instanceof Error ? `${error.name}: ${error.message.slice(0, 200)}` : '?'})`)
          this.send('ai:error', reason)
          this.send('ai:changed')
        })
      return true
    })
    this.handle('ai:cancel', z.undefined(), () => {
      this.ai.cancel()
      return true
    })
    this.handle('ai:remove', z.undefined(), async () => {
      // La interfaz pone después el nivel en «Desactivada» (y eso vuelve a configurar el motor).
      await this.ai.removeAll()
      await this.configureAi()
      return true
    })
    // ---- Documentos, Hojas y Presentaciones (si este Molino las trae: Molino Suite)
    this.handle('office:status', z.undefined(), () => this.office.status())
    this.handle('office:launch', z.enum(['word', 'cell', 'slide', 'home', 'pdf']), async (app) => {
      if ((await this.office.ready()) === null) return false
      this.officeLaunch(app)
      return true
    })
    this.handle('office:defaultApps', z.enum(['word', 'cell', 'slide', 'pdf']), (app) => openDefaultApps(app))
    this.handle('office:userWordsList', z.undefined(), () => this.store.userWords())
    this.handle('office:removeUserWords', z.array(z.string().max(64)).max(5000), (words) => {
      this.store.removeUserWords(words)
      return this.store.userWords()
    })
    ipcMain.handle('recent:list', (event) =>
      isTrustedSender(event, this.window?.webContents ?? null) ? this.store.recentList() : []
    )
    ipcMain.handle('recent:remove', (event, raw) => {
      if (!isTrustedSender(event, this.window?.webContents ?? null)) return []
      const id = z.string().regex(/^[0-9a-f]{16}$/).safeParse(raw)
      return id.success ? this.store.forgetRecent(id.data) : this.store.recentList()
    })

    // ---- enlaces externos
    // ---- portapapeles: la interfaz no tiene permiso para escribir en él (security.ts
    // niega todos); el texto que el usuario copia pasa por aquí, solo como texto.
    ipcMain.handle('clipboard:writeText', (event, raw): boolean => {
      if (!isTrustedSender(event, this.window?.webContents ?? null)) return false
      const parsed = z.string().max(5_000_000).safeParse(raw)
      if (!parsed.success) return false
      clipboard.writeText(parsed.data)
      return true
    })

    ipcMain.handle('shell:openExternal', async (event, raw): Promise<boolean> => {
      if (!this.trusted(event, 'shell:openExternal')) return false
      const parsed = z.string().max(2000).safeParse(raw)
      if (!parsed.success) return false
      let url: URL
      try {
        url = new URL(parsed.data)
      } catch {
        return false
      }
      // Los enlaces vienen del PDF, que no es de fiar: solo se admiten web y
      // correo, y siempre se pregunta mostrando el destino real (A01:2025).
      if (!['http:', 'https:', 'mailto:'].includes(url.protocol)) return false
      const answer = await dialog.showMessageBox(this.senderWindow(event), {
        type: 'question',
        buttons: [L.common.open, L.common.cancel],
        defaultId: 1,
        cancelId: 1,
        title: L.main.link.title,
        message: url.protocol === 'mailto:' ? L.main.link.mail : fmt(L.main.link.web, { host: url.host }),
        detail: url.href.slice(0, 400)
      })
      if (answer.response !== 0) return false
      await shell.openExternal(url.href)
      return true
    })

    // ---- ventana
    ipcMain.on('app:ready', (event) => {
      if (!isTrustedSender(event, this.window?.webContents ?? null)) return
      this.rendererReady = true
      log.info('interfaz lista')
      const files = this.waitingFiles.splice(0)
      if (files.length > 0) void this.openFromSystem(files)
      for (const path of this.waitingPrints.splice(0)) void this.printFile(path)
      for (const path of this.waitingSigns.splice(0)) void this.signFile(path)
      for (const { action, paths } of this.waitingActions.splice(0)) void this.explorerAction(action, paths)
    })

    ipcMain.on('window:closeNow', (event) => {
      if (!isTrustedSender(event, this.window?.webContents ?? null)) return
      this.allowClose = true
      // Salida normal: el usuario ya ha decidido qué guardar; lo demás no debe
      // ofrecerse después como «recuperable» (eso es solo para cierres de golpe).
      void this.closeEngineDocs().finally(() => this.window?.close())
    })

    // ---- el aviso de novedades de la ventana de Molino PDF al abrir (whatsnew.ts): solo desde
    // ella, y en una sola ventana (si ya lo enseña el inicio de la suite, aquí no)
    ipcMain.handle('notices:whatsNew', (event) => (this.trusted(event, 'notices:whatsNew') ? this.whatsNew.claim('pdf') : null))
    ipcMain.on('notices:dismissWhatsNew', (event) => {
      if (this.trusted(event, 'notices:dismissWhatsNew')) this.whatsNew.dismiss()
    })

    // ---- comentarios: el texto va al servicio de comentarios (feedback.ts), acotado aquí
    ipcMain.handle('feedback:available', (event) => this.trusted(event, 'feedback:available') && feedbackAvailable())
    this.handle(
      'feedback:send',
      z.object({ kind: z.enum(['Fallo', 'Mejora', 'Otra cosa']), message: z.string().trim().min(3).max(4000) }),
      async ({ kind, message }) => {
        await sendFeedback(kind, message)
        return null
      }
    )

    // ---- programa predeterminado para PDF (solo consultar y abrir Configuración de Windows)
    ipcMain.handle('defaultApp:status', (event) =>
      this.trusted(event, 'defaultApp:status') ? pdfDefaultStatus() : 'unknown'
    )
    ipcMain.handle('defaultApp:open', (event) =>
      this.trusted(event, 'defaultApp:open') ? openDefaultAppSettings() : false
    )

    // ---- acerca de: licencia, componentes de terceros, código fuente y novedades
    // (rutas y direcciones fijas, nunca recibidas de la interfaz)
    this.handle('about:open', z.enum(['license', 'notices', 'source', 'issues', 'sponsors', 'whatsNew', 'rate']), async (what) => {
      // La página de novedades de esta versión (whatsnew.ts arma la dirección); con eso, su aviso ya está visto.
      if (what === 'whatsNew') return this.whatsNew.open()
      // Valorar en la Store: la página del paquete en el que corre (solo en la versión de la Store).
      if (what === 'rate') {
        const review = storeReviewUrl()
        if (!review) return false
        await shell.openExternal(review)
        return true
      }
      if (what === 'source' || what === 'issues' || what === 'sponsors') {
        await shell.openExternal(what === 'issues' ? `${SOURCE_URL}/issues` : what === 'sponsors' ? SPONSORS_URL : SOURCE_URL)
        return true
      }
      const file = legalFile(what)
      if (!file) return false
      return (await shell.openPath(file)) === ''
    })
    // Los del motor de oficina, si está añadido (sus archivos, dentro de la pieza instalada).
    this.handle('about:office', z.enum(['notice', 'license', 'thirdParty', 'source', 'original']), async (what) => {
      const dir = await this.office.ready()
      return dir ? openOfficeLegal(dir, what, lang) : false
    })
  }
}
