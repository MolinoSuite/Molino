/**
 * El menú del botón derecho del Explorador de Windows (shell/, una DLL con
 * IExplorerCommand que registra el manifiesto del paquete) y de los gestores de
 * archivos de Linux (build/linux/filemanagers): «Molino PDF ▸ Convertir a PDF,
 * Combinar en un PDF…». Todos abren Molino con ``--molino-accion=<acción>`` y los
 * archivos elegidos; la ventana ya abierta lo recibe como un archivo más
 * (index.ts, route) y lo hace Bridge.explorerAction (ipc.ts).
 */
import { extname } from 'node:path'
import type { ExplorerTool } from '@shared/api'

export type ExplorerAction = 'pdf' | 'combinar' | 'firmar' | ExplorerTool

const ACTIONS: Record<string, ExplorerAction> = {
  pdf: 'pdf',
  combinar: 'combinar',
  comprimir: 'optimize',
  proteger: 'protect',
  word: 'word',
  firmar: 'firmar'
}

/** La acción pedida (``--molino-accion=comprimir``), o null. Una desconocida no hace nada distinto de abrir. */
export function requestedAction(argv: string[]): ExplorerAction | null {
  for (const arg of argv) {
    const match = /^--molino-accion=([a-z]+)$/.exec(arg)
    if (match) return ACTIONS[match[1]] ?? null
  }
  return null
}

/** Orden de los archivos al combinar: el del nombre, con los números como números (como el Explorador). */
export function byName(paths: string[]): string[] {
  const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' })
  const name = (path: string): string => path.split(/[\\/]/).pop() ?? path
  return [...paths].sort((a, b) => collator.compare(name(a), name(b)) || collator.compare(a, b))
}

/** «carta.docx» → «carta», para el PDF que se crea al lado. */
export function stem(name: string): string {
  const ext = extname(name)
  return ext ? name.slice(0, -ext.length) : name
}
