// Compila la extensión del menú del botón derecho del Explorador (shell/molino-shell.cpp)
// con el compilador de Visual Studio: node scripts/build-shell.mjs [x64] [arm64].
// Deja dist-shell/x64/molino-shell.dll y dist-shell/arm64/molino-shell-arm64.dll, que van
// las dos en el paquete (x64): electron-builder.yml (Molino PDF) y scripts/make-suite-msix.mjs
// (Molino Suite). El Explorador de un Windows ARM es ARM64 y solo carga la ARM64.
import { execFileSync } from 'node:child_process'
import { copyFileSync, existsSync, mkdirSync, readFileSync, rmSync } from 'node:fs'
import { arch as hostArch } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')
const archs = process.argv.length > 2 ? process.argv.slice(2) : [hostArch() === 'arm64' ? 'arm64' : 'x64']
for (const arch of archs) if (!['x64', 'arm64'].includes(arch)) throw new Error(`arquitectura desconocida: ${arch}`)
if (process.platform !== 'win32') throw new Error('la extensión del Explorador solo se compila en Windows')

const vswhere = join(process.env['ProgramFiles(x86)'] ?? 'C:\\Program Files (x86)', 'Microsoft Visual Studio', 'Installer', 'vswhere.exe')
const vs = execFileSync(vswhere, ['-latest', '-products', '*', '-requires', 'Microsoft.VisualStudio.Component.VC.Tools.x86.x64', '-property', 'installationPath'], { encoding: 'utf8' }).trim()
if (!vs) throw new Error('falta Visual Studio con las herramientas de C++')
const vcvars = join(vs, 'VC', 'Auxiliary', 'Build', 'vcvarsall.bat')
// El equipo que compila puede ser x64 o ARM64; el destino, cualquiera de los dos.
const host = hostArch() === 'arm64' ? 'arm64' : 'x64'
const source = join(root, 'shell', 'molino-shell.cpp')
const def = join(root, 'shell', 'molino-shell.def')

for (const arch of archs) {
const target = host === arch ? arch : `${host}_${arch}`
const name = arch === 'x64' ? 'molino-shell.dll' : `molino-shell-${arch}.dll`
const out = join(root, 'dist-shell', arch)
const work = join(root, 'build-shell', arch)
rmSync(work, { recursive: true, force: true })
mkdirSync(work, { recursive: true })
mkdirSync(out, { recursive: true })

const dll = join(work, name)
// /guard:cf y /Qspectre como el resto de binarios de Windows; enlazado estático (sin el
// paquete de Visual C++); /DEPENDENTLOADFLAG: solo DLL del sistema.
const cl = [
  'cl', '/nologo', '/std:c++17', '/utf-8', '/O2', '/MT', '/EHsc', '/W4', '/WX', '/wd4324', '/permissive-', '/guard:cf', '/Qspectre', '/sdl',
  '/DUNICODE', '/D_UNICODE', '/LD', `"${source}"`, `/Fo"${work}\\\\"`, `/Fe"${dll}"`,
  '/link', '/guard:cf', '/DYNAMICBASE', '/NXCOMPAT', '/CETCOMPAT', `/DEF:"${def}"`, '/DEPENDENTLOADFLAG:0x800'
].filter((flag) => !(arch === 'arm64' && flag === '/CETCOMPAT')).join(' ')
execFileSync('cmd.exe', ['/d', '/s', '/c', `"call "${vcvars}" ${target} >nul && ${cl}"`], { stdio: 'inherit', cwd: work, windowsVerbatimArguments: true })
if (!existsSync(dll)) throw new Error(`no se generó ${name}`)
// Sin las herramientas de C++ para ARM64, vcvarsall deja el compilador x64 sin avisar.
const pe = readFileSync(dll)
const machine = pe.readUInt16LE(pe.readUInt32LE(0x3c) + 4)
if (machine !== { x64: 0x8664, arm64: 0xaa64 }[arch]) {
  throw new Error(`${name} no es ${arch} (máquina 0x${machine.toString(16)}): faltan en Visual Studio las herramientas de C++ para ${arch}`)
}
copyFileSync(dll, join(out, name))
// El icono del menú: el de Molino PDF.
copyFileSync(join(root, 'build', 'icon.ico'), join(out, 'molino-pdf.ico'))
console.log(`dist-shell/${arch}/${name}`)
}
