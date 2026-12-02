/**
 * Vista protegida, como en Office: un documento descargado de internet (o
 * adjunto de un correo) se abre para leerlo, sin poder cambiarlo, hasta que se
 * pulsa «Habilitar edición». Lo decide el proceso principal con la marca que
 * pone el sistema al descargar (officewin.ts, protectedView).
 */
import { ShieldAlert } from 'lucide-react'
import type { OfficeTab } from '@shared/officeui'
import { L } from './i18n'

const P = L.office.protectedView

export function ProtectedNotice({ tab }: { tab: OfficeTab }) {
  return (
    <div className="office-protected-notice" role="status">
      <ShieldAlert size={18} />
      <span className="grow">
        <b>{P.title}</b> {P.message}
      </span>
      <button className="btn sm primary" onClick={() => void window.molinoOffice.enableEditing(tab.doc)}>
        {P.enable}
      </button>
    </div>
  )
}
