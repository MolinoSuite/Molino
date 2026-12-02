// Compila el menú del botón derecho del Explorador (shell/molino-shell.cpp) con el
// compilador de Visual Studio: node scripts/build-shell.mjs [x64].
// Deja dist-shell/x64/molino-shell.exe (y el icono del menú), que meten en el paquete
// electron-builder.yml (Molino PDF) y scripts/make-suite-msix.mjs (Molino Suite).
// Es x64 como el resto del paquete, también para Windows ARM (ver shell/molino-shell.cpp).
import { execFileSync } from 'node:child_process'
import { copyFileSync, existsSync, mkdirSync, readFileSync, rmSync } from 'node:fs'
import { arch as hostArch } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')
const arch = process.argv[2] ?? 'x64'
if (!['x64', 'arm64'].includes(arch)) throw new Error(`arquitectura desconocida: ${arch}`)
if (process.platform !== 'win32') throw new Error('el menú del Explorador solo se compila en Windows')

const vswhere = join(process.env['ProgramFiles(x86)'] ?? 'C:\Program Files (x86)', 'Microsoft Visual Studio', 'Installer', 'vswhere.exe')
const vs = execFileSync(vswhere, ['-latest', '-products', '*', '-requires', 'Microsoft.VisualStudio.Component.VC.Tools.x86.x64', '-property', 'installationPath'], { encoding: 'utf8' }).trim()
if (!vs) throw new Error('falta Visual Studio con las herramientas de C++')
const vcvars = join(vs, 'VC', 'Auxiliary', 'Build', 'vcvarsall.bat')
// El equipo que compila puede ser x64 o ARM64; el destino, cualquiera de los dos.
const host = hostArch() === 'arm64' ? 'arm64' : 'x64'
const target = host === arch ? arch : `${host}_${arch}`

const out = join(root, 'dist-shell', arch)
const work = join(root, 'build-shell', arch)
rmSync(work, { recursive: true, force: true })
mkdirSync(work, { recursive: true })
mkdirSync(out, { recursive: true })

const source = join(root, 'shell', 'molino-shell.cpp')
const exe = join(work, 'molino-shell.exe')
// /guard:cf y /Qspectre como el resto de binarios de Windows; enlazado estático (sin el
// paquete de Visual C++); /DEPENDENTLOADFLAG: solo DLL del sistema.
const cl = [
  'cl', '/nologo', '/std:c++17', '/utf-8', '/O2', '/MT', '/EHsc', '/W4', '/WX', '/wd4324', '/permissive-', '/guard:cf', '/Qspectre', '/sdl',
  '/DUNICODE', '/D_UNICODE', `"${source}"`, `/Fo"${work}\\\\"`, `/Fe"${exe}"`,
  '/link', '/SUBSYSTEM:WINDOWS', '/guard:cf', '/DYNAMICBASE', '/NXCOMPAT', '/CETCOMPAT', '/DEPENDENTLOADFLAG:0x800',
  'ole32.lib', 'shell32.lib', 'user32.lib'
].filter((flag) => !(arch === 'arm64' && flag === '/CETCOMPAT')).join(' ')
execFileSync('cmd.exe', ['/d', '/s', '/c', `"call "${vcvars}" ${target} >nul && ${cl}"`], { stdio: 'inherit', cwd: work, windowsVerbatimArguments: true })
if (!existsSync(exe)) throw new Error('no se generó molino-shell.exe')
// Sin las herramientas de C++ de esa arquitectura, vcvarsall deja el compilador x64 sin avisar.
const pe = readFileSync(exe)
const machine = pe.readUInt16LE(pe.readUInt32LE(0x3c) + 4)
if (machine !== { x64: 0x8664, arm64: 0xaa64 }[arch]) {
  throw new Error(`molino-shell.exe no es ${arch} (máquina 0x${machine.toString(16)}): faltan en Visual Studio las herramientas de C++ para ${arch}`)
}
copyFileSync(exe, join(out, 'molino-shell.exe'))
// El icono del menú: el de Molino PDF.
copyFileSync(join(root, 'build', 'icon.ico'), join(out, 'molino-pdf.ico'))
console.log(`dist-shell/${arch}/molino-shell.exe`)
