/**
 * Contrato del puente entre la interfaz (proceso aislado, sin acceso a Node) y
 * el proceso principal. La interfaz solo puede hacer lo que aparece aquí.
 *
 * Las rutas de archivo nunca viajan desde la interfaz: las elige el usuario en
 * diálogos nativos que abre el proceso principal, que es quien las conserva.
 */

import type { AiDownloadError, AiDownloadProgress, AiStatus } from './ai'
import type { OfficeApp, OfficeLegal, OfficeStatus } from './office'
import type { Lang, Os } from './i18n'
import type {
  DocDescriptor,
  DocState,
  EngineErrorInfo,
  Envelope,
  MutationResult,
  PrinterEntry,
  PrintRequest,
  ProgressInfo,
  RecentFile,
  DefaultAppStatus,
  Settings,
  WhatsNewNotice
} from './types'

export interface EngineReply<T> {
  result: T
  binary?: Uint8Array
}

export interface CallOptions {
  binary?: Uint8Array
  /** Identificador elegido por la interfaz para poder cancelar y recibir el progreso. */
  callId?: number
  /** 0 (puede esperar) … 10 (lo que el usuario acaba de pedir). */
  priority?: number
}

/** Las herramientas de Molino PDF que se piden desde el menú del Explorador con el PDF ya abierto (src/main/explorer.ts). */
export type ExplorerTool = 'optimize' | 'protect' | 'word'

/** El aviso de «trabajando» que pone el proceso principal (convertir desde el menú del Explorador); null lo quita. */
export interface BusyNotice {
  title: string
  message: string
}

export type OpenOutcome =
  | {
      ok: true
      doc: DocDescriptor
      /** Abierto para imprimir (un documento de Documentos, Hojas o Presentaciones): sale el cuadro de imprimir. */
      print?: boolean
      /** Abierto para firmarlo (el PDF de un documento de Documentos, Hojas o Presentaciones): en el modo Firmar. */
      sign?: boolean
      /** Abierto desde el menú del Explorador (o del gestor de archivos) para usar una herramienta: sale su cuadro. */
      tool?: ExplorerTool
    }
  | {
      ok: false
      name: string
      error: EngineErrorInfo
      /** Presente cuando se puede reintentar aportando una contraseña. */
      token?: string
    }

export interface SaveOutcome {
  /** Falso si el usuario canceló el diálogo. */
  saved: boolean
  state?: DocState
  signaturesPreserved?: boolean
  /** El archivo firmado conserva dentro los cambios intermedios hechos tras la firma. */
  historyKept?: boolean
}

/** Insertar páginas de otro archivo (files.insertPages). */
export type InsertOutcome =
  | { ok: true; name: string; result: MutationResult }
  | {
      ok: false
      name: string
      /** Contraseña que falta o no es la buena, o páginas que el archivo no tiene (``detail.pages``: las que tiene). */
      error: EngineErrorInfo
      /** Para reintentar con el mismo archivo sin volver a elegirlo. */
      token: string
    }

/** Páginas de un documento en blanco nuevo: tamaño en puntos y cuántas. */
export interface BlankOptions {
  width: number
  height: number
  count: number
}

/** Imágenes a PDF: tamaño de página (automático, A4, carta o el de cada imagen) y margen en puntos. */
export interface ImagesOptions {
  mode: 'auto' | 'a4' | 'letter' | 'image'
  margin: number
}

export interface PickedFile {
  name: string
  data: Uint8Array
}

/** Lo que exporta «Exportar…» de Molino PDF (ipc.ts, files:exportAs): copia comprimida, imágenes y cada formato. */
export type ExportKind = 'optimize' | 'images' | 'text' | 'word' | 'odt' | 'excel' | 'powerpoint' | 'html' | 'markdown' | 'tiff'

export interface ExportOutcome {
  /** Falso si el usuario canceló el diálogo. */
  done: boolean
  files?: string[]
  detail?: Record<string, unknown>
}

export interface SavedSignature {
  id: string
  kind: 'signature' | 'initials'
  /** PNG con transparencia. */
  png: Uint8Array
  width: number
  height: number
  createdAt: number
}

export interface PfxHandle {
  token: string
  name: string
}

export interface EngineStatus {
  /** El motor está en marcha y ha saludado. */
  ready: boolean
  /** El proceso que lee los PDF corre aislado (null mientras no se sabe). */
  isolated: boolean | null
  /**
   * Las ventanas tienen el aislamiento de Chromium. En Linux, la AppImage arranca
   * sin él cuando el sistema no lo deja usar (Ubuntu 24.04 y posteriores).
   */
  windows: boolean
}

// ---------------------------------------------------------------- digitalizar

/** Un escáner de Windows (WIA): USB, de red o de una impresora multifunción. */
export interface ScannerInfo {
  id: string
  name: string
}

export interface ScanOptions {
  device: string
  /** Cristal, alimentador, o alimentador a dos caras. */
  source: 'flatbed' | 'feeder' | 'duplex'
  color: 'color' | 'gray' | 'bw'
  dpi: 150 | 200 | 300
}

/** Acabado de las páginas: automático (color solo si lo hay), color, gris, blanco y negro u original. */
export type ScanStyle = 'auto' | 'color' | 'gray' | 'bw' | 'original'

/** Una página de una digitalización en curso. */
export interface ScanPageInfo {
  id: string
  /** Esquinas del papel (relativas a la imagen, de la superior izquierda en el sentido de las agujas del reloj); null: la imagen entera. */
  quad: number[][] | null
  /** Se encontró el papel en la foto. */
  found: boolean
  rotate: 0 | 90 | 180 | 270
  width: number
  height: number
}

export interface ScanAdded {
  job: string
  pages: ScanPageInfo[]
  /** Falso si no se pudo buscar el papel (las fotos quedan enteras). */
  detected: boolean
}

export interface MolinoApi {
  /** ``built``: fecha de compilación (AAAA-MM-DD) o vacía si no se conoce. */
  /** store: la versión de la Microsoft Store (para «Valorar en la Store»); os: el sistema. */
  env: { version: string; built: string; dev: boolean; lang: Lang; locale: string; store: boolean; os: Os }

  /** Llama a una operación del motor que no implica rutas de archivo. */
  engine<T>(method: string, params: Record<string, unknown>, options?: CallOptions): Promise<Envelope<EngineReply<T>>>
  cancel(callId: number): void
  onProgress(listener: (info: ProgressInfo) => void): () => void
  onEngineDown(listener: () => void): () => void
  engineStatus(): Promise<EngineStatus>
  onEngineStatus(listener: (status: EngineStatus) => void): () => void
  /** El motor ha recibido fuentes nuevas (Aptos): hay que volver a pedir la lista. */
  onFontsChanged(listener: () => void): () => void

  files: {
    openDialog(): Promise<Envelope<OpenOutcome[]>>
    openDropped(files: File[]): Promise<Envelope<OpenOutcome[]>>
    openRecent(id: string): Promise<Envelope<OpenOutcome[]>>
    retryOpen(token: string, password: string): Promise<Envelope<OpenOutcome>>
    onOpened(listener: (outcomes: OpenOutcome[]) => void): () => void
    /** El proceso principal trabaja en algo que pidió el Explorador (convertir a PDF, combinar). */
    onBusy(listener: (busy: BusyNotice | null) => void): () => void
    /** Avisa de que la interfaz ya escucha: se entregan los archivos pendientes de abrir. */
    ready(): void
    save(doc: string, force?: boolean): Promise<Envelope<SaveOutcome>>
    saveAs(doc: string, suggestedName?: string): Promise<Envelope<SaveOutcome>>
    close(doc: string): Promise<Envelope<null>>
    showInFolder(doc: string): Promise<Envelope<null>>
    pickImage(): Promise<Envelope<PickedFile | null>>
    /** Abre un documento recuperado tras un cierre inesperado (ver ``recovery.list``). */
    recover(id: string, password?: string): Promise<Envelope<OpenOutcome>>
    newBlank(options?: BlankOptions): Promise<Envelope<OpenOutcome>>
    /** Sin argumentos elige los archivos; con ``retry``, reintenta con la contraseña del archivo que la pedía. */
    merge(retry?: { token: string; password: string }): Promise<Envelope<OpenOutcome | null>>
    fromImages(options?: ImagesOptions): Promise<Envelope<OpenOutcome | null>>
    /** ``pick``: páginas del otro archivo (desde 0), en ese orden. Con ``token`` se reintenta con el archivo ya elegido. */
    insertPages(
      doc: string,
      before: string | null,
      options?: { pick?: number[]; token?: string; password?: string }
    ): Promise<Envelope<InsertOutcome | null>>
    /** Guarda los datos del formulario en un archivo .json o .csv que elige el usuario. */
    exportFormData(doc: string, format: 'json' | 'csv'): Promise<Envelope<ExportOutcome>>
    extractPages(doc: string, pages: string[]): Promise<Envelope<ExportOutcome>>
    splitPages(doc: string, options: Record<string, unknown>, callId?: number): Promise<Envelope<ExportOutcome>>
    exportAs(doc: string, kind: ExportKind, options: Record<string, unknown>, callId?: number): Promise<Envelope<ExportOutcome>>
  }

  sign: {
    pickPfx(): Promise<Envelope<PfxHandle | null>>
    pfxInfo(token: string, password: string): Promise<Envelope<unknown>>
    sign(doc: string, request: Record<string, unknown>, image?: Uint8Array): Promise<Envelope<MutationResult>>
  }

  signatures: {
    list(): Promise<SavedSignature[]>
    add(signature: Omit<SavedSignature, 'id' | 'createdAt'>): Promise<SavedSignature[]>
    remove(id: string): Promise<SavedSignature[]>
  }

  print: {
    /** Impresoras instaladas, con la predeterminada de Windows marcada. */
    printers(): Promise<Envelope<PrinterEntry[]>>
    /** Imprime esas páginas. Con callId llega el progreso y se puede cancelar (cancel). */
    start(doc: string, pages: string[], request: PrintRequest, callId?: number): Promise<Envelope<null>>
  }
  /** Digitalizar: fotos o escáner → PDF. Las vistas previas y ajustes van por engine('scan.*'). */
  scan: {
    devices(): Promise<Envelope<ScannerInfo[]>>
    /** Elige fotos y las añade (a una digitalización nueva si job es null); null si se cancela. */
    fromImages(job: string | null, callId?: number): Promise<Envelope<ScanAdded | null>>
    fromScanner(job: string | null, options: ScanOptions, callId?: number): Promise<Envelope<ScanAdded>>
    /** `unwarp`: aplanar las páginas curvadas con la IA (si está activada). */
    build(job: string, pages: string[], style: ScanStyle, ocr: boolean, callId?: number, unwarp?: boolean): Promise<Envelope<OpenOutcome>>
  }

  settings: {
    get(): Promise<Settings>
    set(patch: Partial<Settings>): Promise<Settings>
    /** Han cambiado en otra ventana de Molino. */
    onChanged(listener: (settings: Settings) => void): () => void
  }
  recent: {
    list(): Promise<RecentFile[]>
    remove(id: string): Promise<RecentFile[]>
  }
  shell: {
    /** Abre un enlace externo tras pedir confirmación al usuario. */
    openExternal(url: string): Promise<boolean>
  }
  /** Copiar texto (la interfaz no tiene permiso para escribir en el portapapeles). */
  clipboard: {
    writeText(text: string): Promise<boolean>
  }
  /**
   * El aviso de esta ventana al abrir (main/whatsnew.ts), en una sola ventana: si
   * ya lo enseña el inicio de la suite, aquí no.
   */
  notices: {
    /** Molino se ha actualizado: a qué versión, o null si no hay que avisar aquí. */
    whatsNew(): Promise<WhatsNewNotice | null>
    /** «Cerrar»: no vuelve a salir hasta la próxima versión («Ver novedades» es about.open('whatsNew')). */
    dismissWhatsNew(): void
  }
  /** Molino PDF como programa predeterminado para PDF: lo elige siempre el usuario en Configuración de Windows. */
  defaultApp: {
    status(): Promise<DefaultAppStatus>
    /** Abre la página de Molino PDF en «Aplicaciones predeterminadas». */
    open(): Promise<boolean>
  }
  /** Información legal y de la aplicación (licencia, código fuente, componentes de terceros). */
  about: {
    /** «whatsNew»: la página de novedades de esta versión, en el idioma de Molino (el proceso principal arma la dirección). */
    open(what: 'license' | 'notices' | 'source' | 'issues' | 'sponsors' | 'whatsNew' | 'rate'): Promise<boolean>
    /** Los avisos legales del motor de oficina (si está añadido). */
    office(what: OfficeLegal): Promise<Envelope<boolean>>
  }
  /** IA local: modelos (descarga y borrado) y su estado. Lo que hace la IA va por `engine` (métodos ai.*). */
  ai: {
    status(): Promise<Envelope<AiStatus>>
    install(): Promise<Envelope<boolean>>
    cancel(): Promise<Envelope<boolean>>
    remove(): Promise<Envelope<boolean>>
    onProgress(listener: (progress: AiDownloadProgress | null) => void): () => void
    onChanged(listener: () => void): () => void
    onError(listener: (reason: AiDownloadError) => void): () => void
  }
  /** Documentos, Hojas y Presentaciones (las trae Molino Suite; Molino PDF no). */
  office: {
    status(): Promise<Envelope<OfficeStatus>>
    /** Abre la ventana de una app (Documentos, Hojas o Presentaciones) o «Molino», el inicio común. */
    launch(app: OfficeApp | 'home' | 'pdf'): Promise<Envelope<boolean>>
    /** Abre su página en «Aplicaciones predeterminadas» de Windows. */
    defaultApps(app: OfficeApp | 'pdf'): Promise<Envelope<boolean>>
    /** El diccionario personal del corrector (las palabras añadidas desde los editores). */
    userWords(): Promise<Envelope<string[]>>
    /** Quita esas palabras del diccionario personal; devuelve las que quedan. */
    removeUserWords(words: string[]): Promise<Envelope<string[]>>
  }
  /** Comentarios al autor (fallos, mejoras…): por correo, a través de su servicio de comentarios. */
  feedback: {
    /** Falso si esta copia no tiene servicio de comentarios: entonces se usa GitHub. */
    available(): Promise<boolean>
    send(kind: 'Fallo' | 'Mejora' | 'Otra cosa', message: string): Promise<Envelope<null>>
  }
  window: {
    setDark(dark: boolean): void
    /** Pantalla completa de verdad (sin bordes ni barra de tareas), para presentar el documento. */
    setFullScreen(on: boolean): void
    /** Avisa cuando la ventana sale de pantalla completa por otro camino. */
    onFullScreen(listener: (on: boolean) => void): () => void
    onCloseRequest(listener: () => void): () => void
    /** Cierra la ventana sin volver a preguntar. */
    closeNow(): void
  }
}

/**
 * Lo que tienen también las ventanas de Documentos, Hojas y Presentaciones
 * (preload/office.ts): ajustes, IA, comentarios y avisos.
 */
export type MolinoShared = Pick<
  MolinoApi,
  'env' | 'settings' | 'shell' | 'about' | 'ai' | 'office' | 'feedback' | 'defaultApp' | 'engine' | 'cancel' | 'onProgress' | 'print'
>
