/** Proceso principal (src/main): diálogos de Windows y mensajes que llegan a la interfaz. */
export const main = {
  /** Cliente del motor de documentos (engine.ts). */
  engine: {
    stopped: 'El motor de documentos se ha detenido.',
    failed: 'Error del motor.',
    tooLarge: 'La petición es demasiado grande.',
    cancelled: 'Operación cancelada.'
  },
  /** Errores de los mensajes de la interfaz (ipc.ts). */
  errors: {
    unexpected: 'Se produjo un error inesperado.',
    forbiddenOrigin: 'Origen no permitido.',
    invalidParams: 'Parámetros no válidos.',
    noWindow: 'La ventana no está disponible.',
    docClosed: 'El documento ya no está abierto.',
    forbiddenOperation: 'Operación no permitida desde la interfaz.',
    recentGone: 'Ese archivo ya no está en la lista de recientes.',
    openExpired: 'La solicitud de apertura ha caducado.',
    imageTooLarge: 'La imagen es demasiado grande.',
    mergeTwo: 'Elige al menos dos archivos para combinar.',
    tooManyPhotos: 'Elige como mucho 100 fotos cada vez; puedes añadir más después.',
    compressedSameName: 'Guarda la copia comprimida con otro nombre para conservar el original.',
    pickPfxAgain: 'Vuelve a elegir el archivo de certificado.',
    printNotAllowed: 'El autor de este PDF no permite imprimirlo.',
    pickFileAgain: 'Vuelve a elegir el archivo.',
    noFormData: 'Este documento no tiene campos de formulario que exportar.',
    writeFailed: 'No se pudo guardar el archivo.'
  },
  /** Títulos de los diálogos de Windows para abrir y guardar (ipc.ts). */
  dialogs: {
    savePdf: 'Guardar PDF',
    pickImage: 'Elegir imagen',
    pickMerge: 'Elegir los archivos que se van a combinar',
    pickImages: 'Elegir imágenes',
    pickPhotos: 'Elegir las fotos del documento',
    insertPages: 'Insertar páginas de otro archivo',
    extractPages: 'Extraer páginas a un PDF nuevo',
    filesFolder: 'Carpeta donde guardar los archivos',
    imagesFolder: 'Carpeta donde guardar las imágenes',
    saveCompressed: 'Guardar copia comprimida',
    exportText: 'Exportar a texto',
    exportWord: 'Exportar a Word',
    exportOdt: 'Exportar a OpenDocument',
    exportExcel: 'Exportar las tablas a Excel',
    exportPowerPoint: 'Exportar a PowerPoint',
    exportHtml: 'Exportar como página web',
    exportMarkdown: 'Exportar a Markdown',
    exportTiff: 'Exportar como imagen TIFF',
    pickPfx: 'Elegir archivo de certificado',
    exportFormData: 'Exportar los datos del formulario'
  },
  /** Nombres de los filtros de archivos de esos diálogos. */
  filters: {
    pdfAndImages: 'PDF e imágenes',
    supported: 'Todos los archivos que abre Molino PDF',
    documents: 'Documentos y libros electrónicos',
    markdown: 'Markdown',
    tiff: 'Imagen TIFF',
    images: 'Imágenes',
    photos: 'Fotos e imágenes',
    text: 'Texto',
    certificate: 'Certificado'
  },
  /** Nombres que se proponen al guardar. */
  fileNames: {
    extract: '{name}-extracto.pdf',
    compressedSuffix: '-comprimido',
    formData: '{name}-datos'
  },
  /** Pregunta antes de abrir un enlace de un PDF. */
  link: {
    title: 'Abrir enlace',
    mail: '¿Escribir un correo a esta dirección?',
    web: '¿Abrir este enlace de {host} en el navegador?'
  },
  /** Envío de comentarios (feedback.ts). */
  feedback: {
    failed: 'No se pudo enviar el comentario. Comprueba la conexión a Internet y vuelve a intentarlo.',
    viaGithub: 'Los comentarios se envían desde GitHub.',
    wait: 'Espera unos segundos antes de enviar otro comentario.'
  },
  /** Impresión (print.ts). */
  print: {
    cancelled: 'Impresión cancelada.',
    printerGone: 'Esa impresora ya no está disponible. Elige otra.',
    noPages: 'No hay páginas que imprimir.',
    tooManySheets: 'Serían más de {max} hojas. Reduce la ampliación o las páginas.',
    failed: 'No se pudo imprimir. Comprueba que la impresora esté encendida y conectada, y vuelve a intentarlo.'
  },
  /** Escáneres (scanner.ts). */
  scanner: {
    testDevice: 'Escáner de prueba',
    unnamed: 'Escáner',
    cancelled: 'Cancelado.',
    failed: 'El escáner no ha podido escanear. Comprueba que está encendido y vuelve a intentarlo.',
    notFound: 'Ese escáner ya no está disponible. Comprueba que está encendido y conectado.',
    paperJam: 'El papel se ha atascado en el escáner.',
    noPaper: 'No hay papel en el alimentador.',
    paperProblem: 'Hay un problema con el papel del escáner.',
    notResponding: 'El escáner no responde. Comprueba que está encendido y conectado.',
    busy: 'El escáner está ocupado. Espera un momento y vuelve a intentarlo.',
    warmingUp: 'El escáner se está preparando. Vuelve a intentarlo en unos segundos.',
    userAction: 'El escáner necesita que hagas algo: mira su pantalla.',
    noConnection: 'No se puede comunicar con el escáner. Comprueba que está encendido y conectado.',
    locked: 'El escáner está bloqueado o lo está usando otro programa.',
    coverOpen: 'La tapa del escáner está abierta.',
    lampOff: 'La lámpara del escáner está apagada.'
  },
  /** Linux: una versión nueva ya descargada, con el .deb o el .rpm (updater.ts). */
  updates: {
    message: 'Hay una versión nueva de {name}: la {version}.',
    detail: 'Se instala ahora y {name} se vuelve a abrir. El sistema te pedirá tu contraseña.',
    install: 'Instalar ahora',
    later: 'Más tarde'
  },
  /** Linux, con la AppImage: añadir Molino al menú de aplicaciones (appimage.ts). */
  appimage: {
    message: '¿Añadir {name} al menú de aplicaciones?',
    detail: 'Así lo encontrarás con tus demás aplicaciones y podrás abrir con él tus archivos. Se añade solo para tu usuario.',
    add: 'Añadir',
    notNow: 'Ahora no'
  },
  /** Documentos, Hojas y Presentaciones: las ventanas de los editores (officewin.ts). */
  office: {
    /** La vista del moderador de Presentaciones (officepresenter.ts). */
    presenter: {
      title: 'Vista del moderador',
      screen: 'Pantalla {n} · {width} × {height}',
      primary: 'Pantalla {n} (principal) · {width} × {height}',
      simulated: 'Pantalla {n} (simulada)'
    },
    media: {
      pickVideo: 'Insertar un vídeo',
      pickAudio: 'Insertar un audio',
      videos: 'Vídeos',
      audios: 'Audios',
      tooBig: 'Ese archivo es demasiado grande (como mucho, 300 MB).'
    },
    password: {
      title: 'Documento con contraseña',
      message: '«{name}» está protegido con contraseña. Escríbela para abrirlo.',
      wrong: 'Esa no es la contraseña de «{name}». Inténtalo de nuevo.',
      label: 'Contraseña',
      open: 'Abrir'
    },
    apps: { word: 'Molino Documentos', cell: 'Molino Hojas', slide: 'Molino Presentaciones' },
    notInstalled: 'Molino PDF solo abre PDF e imágenes. Los documentos de Word, Excel y PowerPoint se abren con Molino Suite, que trae Documentos, Hojas y Presentaciones.',
    seeSuite: 'Ver Molino Suite en la Store',
    preparing: 'Documentos, Hojas y Presentaciones se están preparando. Vuelve a intentarlo en un momento.',
    openFailed: 'No se pudo abrir «{name}».',
    needsIsolation: 'Sin el aislamiento de seguridad de Molino, Documentos no abre páginas web ni libros electrónicos: podrían pedir cosas a internet al abrirlos. Abre los libros con Molino PDF.',
    saveFailed: 'No se pudo guardar «{name}».',
    unsaved: '¿Guardar los cambios de «{name}»?',
    unsavedDetail: 'Si no los guardas, se perderán.',
    save: 'Guardar',
    dontSave: 'No guardar',
    cancel: 'Cancelar',
    /** Nombre de los documentos nuevos hechos con una plantilla. */
    templates: {
      letter: 'Carta',
      resume: 'Currículum',
      request: 'Solicitud',
      authorization: 'Autorización',
      complaint: 'Reclamación',
      withdrawal: 'Desistimiento',
      cancellation: 'Baja de servicio',
      services: 'Contrato de servicios',
      invoice: 'Factura',
      quote: 'Presupuesto',
      ledger: 'Libro de ingresos y gastos',
      budget: 'Presupuesto doméstico',
      presentation: 'Presentación'
    },
    filters: { word: 'Documento', cell: 'Hoja de cálculo', slide: 'Presentación', pdf: 'PDF', pdfa: 'PDF/A', images: 'Imágenes' },
    /** «Firmar…»: dónde se guarda el PDF que se abre en Molino PDF para firmarlo. */
    signSave: 'Guardar el PDF para firmarlo',
    // «Guardar como imagen…» en el menú del botón derecho de una imagen del documento.
    saveImage: {
      title: 'Guardar como imagen',
      name: '{name} - imagen',
      format: 'Imagen {format}',
      failed: 'No se pudo guardar la imagen.',
      convert: 'Esta imagen no se puede guardar como {format}. Guárdala como {original}.'
    },
    /** «Guardar como»: los formatos que se pueden elegir. */
    formats: {
      '.docx': 'Documento de Word',
      '.odt': 'Documento OpenDocument',
      '.rtf': 'Texto enriquecido (RTF)',
      '.txt': 'Texto sin formato',
      '.html': 'Página web',
      '.epub': 'Libro electrónico (EPUB)',
      '.md': 'Markdown',
      '.markdown': 'Markdown',
      '.docm': 'Documento de Word con macros',
      '.dotx': 'Plantilla de Word',
      '.dotm': 'Plantilla de Word con macros',
      '.ott': 'Plantilla de documento OpenDocument',
      '.xlsx': 'Libro de Excel',
      '.ods': 'Hoja de cálculo OpenDocument',
      '.csv': 'CSV (valores separados)',
      '.tsv': 'Texto separado por tabulaciones',
      '.xls': 'Libro de Excel 97-2003',
      '.xlsm': 'Libro de Excel con macros',
      '.xlsb': 'Libro binario de Excel',
      '.xltx': 'Plantilla de Excel',
      '.xltm': 'Plantilla de Excel con macros',
      '.ots': 'Plantilla de hoja de cálculo OpenDocument',
      '.pptx': 'Presentación de PowerPoint',
      '.odp': 'Presentación OpenDocument',
      '.ppsx': 'Presentación que se abre presentando',
      '.pptm': 'Presentación de PowerPoint con macros',
      '.ppsm': 'Presentación con macros que se abre presentando',
      '.potx': 'Plantilla de PowerPoint',
      '.potm': 'Plantilla de PowerPoint con macros',
      '.otp': 'Plantilla de presentación OpenDocument'
    },
    recoveredName: '{stem} (recuperado){suffix}',
    recentMissing: 'No se encuentra «{name}»: puede que se haya movido o borrado. Se quita de los recientes.',
    // Combinar correspondencia: dónde van las copias.
    merge: {
      folder: 'Carpeta para las copias',
      saveAll: 'Guardar todas las copias',
      combinedName: '{stem} (combinado)',
      exists: 'En esa carpeta ya hay {n} archivos con los mismos nombres.',
      existsOne: 'En esa carpeta ya hay un archivo con el mismo nombre.',
      existsDetail: 'Por ejemplo: {names}',
      keep: 'Guardar con otro nombre',
      replace: 'Reemplazar'
    },
    // Comparar o combinar con un documento que no está abierto.
    compare: {
      pick: 'Elegir el otro documento',
      failed: 'No se pudo leer «{name}».'
    },
    // En el menú Inicio y en «Aplicaciones predeterminadas» de Windows.
    descriptions: {
      word: 'Escribe y edita documentos de Word y OpenDocument.',
      cell: 'Haz cuentas y tablas con hojas de Excel y OpenDocument.',
      slide: 'Prepara y presenta diapositivas de PowerPoint y OpenDocument.'
    },
    // Tipo de los archivos que se abren con cada app (columna «Tipo» del Explorador).
    fileTypes: { word: 'Documento', cell: 'Hoja de cálculo', slide: 'Presentación' }
  },
  home: {
    description: 'Todas las apps de Molino, lo nuevo y lo reciente.',
    allFiles: 'Todos los que abre Molino'
  },
  // Lo que se pide desde el menú del botón derecho del Explorador (src/main/explorer.ts).
  explorer: {
    converting: 'Convirtiendo a PDF',
    merging: 'Combinando en un PDF',
    file: '{name} ({done} de {total})',
    officeNeeded: '«{name}» es un documento de oficina: para convertirlo hace falta Molino Suite.',
    djvuNeeded: '«{name}» es un archivo DjVu: para convertirlo hace falta Molino Suite.',
    mergeTwo: 'Para combinar, elige al menos dos archivos.',
    nothing: 'Molino no sabe convertir estos archivos.'
  }
}
