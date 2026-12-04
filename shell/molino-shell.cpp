// El menú del botón derecho del Explorador de Windows: «Molino PDF ▸ Convertir a
// PDF, Combinar en un PDF, Comprimir, Proteger con contraseña, Convertir a Word,
// Firmar». Es una extensión IExplorerCommand (la única que admite el menú de
// Windows 11) que registra el manifiesto del paquete (com:ExeServer y
// desktop4:FileExplorerContextMenus): Windows abre este programa cuando el
// Explorador pide el menú, y se cierra solo cuando ya no lo usa.
//
// Es un programa y no una DLL en el proceso de Windows para estos casos
// (dllhost): en Windows ARM, el Explorador es ARM64 y ese proceso no arranca
// dentro de un paquete x64, ni con una DLL x64 ni con una ARM64 (comprobado
// con scripts/app-check.ps1 en GitHub). Este programa x64 sí, como Molino.exe.
//
// Solo decide qué órdenes enseñar según los archivos elegidos y abre Molino con
// «--molino-accion=<acción>» y sus rutas; todo lo demás lo hace Molino
// (src/main/explorer.ts). No lee los archivos: solo mira sus extensiones.
//
// Se compila con scripts/build-shell.mjs (MSVC, x64).

#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <appmodel.h>
#include <shlwapi.h>
#include <shobjidl_core.h>
#include <wrl/client.h>
#include <wrl/implements.h>
#include <wrl/module.h>

#include <algorithm>
#include <string>
#include <vector>

#pragma comment(lib, "shlwapi.lib")
#pragma comment(lib, "uuid.lib")
#pragma comment(lib, "runtimeobject.lib")

using Microsoft::WRL::ClassicCom;
using Microsoft::WRL::ComPtr;
using Microsoft::WRL::Make;
using Microsoft::WRL::Module;
using Microsoft::WRL::OutOfProc;
using Microsoft::WRL::RuntimeClass;
using Microsoft::WRL::RuntimeClassFlags;

namespace {

HMODULE g_module = nullptr;
// Se avisa cuando ya no queda nada en uso (ni menús ni Molino por abrir): el programa termina.
HANDLE g_done = nullptr;

// Como mucho, cuántos archivos mira el menú: con más, no sale (es una orden para unos pocos).
constexpr DWORD kMaxItems = 100;
// Lo que cabe en una línea de órdenes de Windows, con margen.
constexpr size_t kMaxCommandLine = 30000;

enum class Kind { Other, Pdf, Image, Office };

// Las mismas listas que src/main/formats.ts y officeapps.ts (OPENS), sin lo que no sale en el menú
// (NOT_IN_MENUS: texto, Markdown, páginas web y .key, que también usan las claves de cifrado).
const wchar_t* const kImages[] = {L".png", L".jpg", L".jpeg", L".tif", L".tiff", L".bmp", L".gif", L".webp", L".avif", L".jp2"};
// Lo que el motor de los PDF convierte por sí mismo: XPS, libros electrónicos, cómics y dibujos SVG.
const wchar_t* const kDocuments[] = {L".xps", L".oxps", L".epub", L".fb2", L".mobi", L".cbz", L".svg"};
// Lo que convierte Documentos, Hojas o Presentaciones (y el DjVu, con su conversor): solo con Molino Suite.
const wchar_t* const kOffice[] = {L".docx", L".doc",  L".odt",  L".rtf",  L".docm", L".dotx",    L".dotm", L".ott",  L".fodt",
                                  L".pages", L".xlsx", L".xls",  L".ods",  L".csv",  L".xlsm",    L".xltx", L".xltm", L".xlsb",
                                  L".ots",  L".fods", L".tsv",  L".numbers", L".pptx", L".ppt",  L".odp",  L".pptm", L".ppsx",
                                  L".ppsm", L".potx", L".potm", L".otp",  L".fodp", L".djvu",    L".djv"};

std::wstring ModuleDir() {
  wchar_t path[MAX_PATH * 4] = {};
  const DWORD n = GetModuleFileNameW(g_module, path, ARRAYSIZE(path));
  if (n == 0 || n >= ARRAYSIZE(path)) return L"";
  PathRemoveFileSpecW(path);
  return path;
}

// Molino Suite trae Documentos, Hojas y Presentaciones (y sabe convertirlos); Molino PDF suelto, no.
bool OfficeAvailable() {
  static const bool available = [] {
    const std::wstring dir = ModuleDir();
    return !dir.empty() && GetFileAttributesW((dir + L"\\resources\\office\\manifest.json").c_str()) != INVALID_FILE_ATTRIBUTES;
  }();
  return available;
}

bool Spanish() { return PRIMARYLANGID(GetUserDefaultUILanguage()) == LANG_SPANISH; }

Kind KindOf(const std::wstring& path) {
  const wchar_t* ext = PathFindExtensionW(path.c_str());
  if (ext == nullptr || *ext == L'\0') return Kind::Other;
  if (_wcsicmp(ext, L".pdf") == 0) return Kind::Pdf;
  for (const wchar_t* image : kImages)
    if (_wcsicmp(ext, image) == 0) return Kind::Image;
  for (const wchar_t* document : kDocuments)
    if (_wcsicmp(ext, document) == 0) return Kind::Image;  // como una imagen: lo convierte Molino PDF solo
  if (OfficeAvailable())
    for (const wchar_t* office : kOffice)
      if (_wcsicmp(ext, office) == 0) return Kind::Office;
  return Kind::Other;
}

struct Selection {
  std::vector<std::wstring> paths;
  int pdf = 0;
  int image = 0;
  int office = 0;
  int other = 0;
};

Selection Read(IShellItemArray* items) {
  Selection s;
  DWORD count = 0;
  if (items == nullptr || FAILED(items->GetCount(&count)) || count == 0 || count > kMaxItems) {
    s.other = 1;
    return s;
  }
  for (DWORD i = 0; i < count; ++i) {
    ComPtr<IShellItem> item;
    PWSTR path = nullptr;
    if (FAILED(items->GetItemAt(i, &item)) || FAILED(item->GetDisplayName(SIGDN_FILESYSPATH, &path))) {
      ++s.other;  // lo que no es un archivo del disco (dentro de un .zip, en el móvil…)
      continue;
    }
    std::wstring file(path);
    CoTaskMemFree(path);
    SFGAOF attributes = 0;
    if (FAILED(item->GetAttributes(SFGAO_FOLDER, &attributes)) || (attributes & SFGAO_FOLDER) != 0) {
      ++s.other;
      continue;
    }
    switch (KindOf(file)) {
      case Kind::Pdf: ++s.pdf; break;
      case Kind::Image: ++s.image; break;
      case Kind::Office: ++s.office; break;
      default: ++s.other; break;
    }
    s.paths.push_back(std::move(file));
  }
  return s;
}

enum class Action { Pdf, Combine, Compress, Protect, Word, Sign };

struct Spec {
  Action action;
  const wchar_t* arg;  // src/main/explorer.ts
  const wchar_t* es;
  const wchar_t* en;
};

const Spec kSpecs[] = {
    {Action::Pdf, L"pdf", L"Convertir a PDF", L"Convert to PDF"},
    {Action::Combine, L"combinar", L"Combinar en un PDF", L"Combine into one PDF"},
    {Action::Compress, L"comprimir", L"Comprimir PDF", L"Compress PDF"},
    {Action::Protect, L"proteger", L"Proteger con contraseña", L"Protect with a password"},
    {Action::Word, L"word", L"Convertir a Word", L"Convert to Word"},
    {Action::Sign, L"firmar", L"Firmar", L"Sign"},
};

bool Visible(Action action, const Selection& s) {
  const size_t n = s.paths.size();
  if (n == 0 || s.other > 0) return false;
  switch (action) {
    case Action::Pdf: return s.pdf == 0;  // imágenes y documentos (de oficina, libros, XPS…)
    case Action::Combine: return n >= 2;
    default: return n == 1 && s.pdf == 1;  // las herramientas, con un PDF
  }
}

void LaunchNow(const std::wstring& args) {
  // Con la identidad del paquete (Windows abre este programa dentro de él): como si se abriera Molino PDF
  // desde el menú Inicio, con su carpeta de datos. Si ya está abierto, le llega a esa ventana.
  wchar_t family[PACKAGE_FAMILY_NAME_MAX_LENGTH + 1] = {};
  UINT32 length = ARRAYSIZE(family);
  if (GetCurrentPackageFamilyName(&length, family) == ERROR_SUCCESS) {
    ComPtr<IApplicationActivationManager> manager;
    if (SUCCEEDED(CoCreateInstance(CLSID_ApplicationActivationManager, nullptr, CLSCTX_LOCAL_SERVER, IID_PPV_ARGS(&manager)))) {
      const std::wstring app = std::wstring(family) + L"!MolinoPDF";
      DWORD pid = 0;
      if (SUCCEEDED(manager->ActivateApplication(app.c_str(), args.c_str(), AO_NONE, &pid))) return;
    }
  }
  // Sin paquete (pruebas): Molino.exe, junto a este programa.
  const std::wstring exe = ModuleDir() + L"\\Molino.exe";
  std::wstring command = L"\"" + exe + L"\" " + args;
  STARTUPINFOW startup = {sizeof(startup)};
  PROCESS_INFORMATION process = {};
  if (CreateProcessW(exe.c_str(), command.data(), nullptr, nullptr, FALSE, 0, nullptr, nullptr, &startup, &process)) {
    CloseHandle(process.hThread);
    CloseHandle(process.hProcess);
  }
}

struct LaunchJob {
  std::wstring args;
};

DWORD WINAPI LaunchThread(LPVOID parameter) {
  LaunchJob* job = static_cast<LaunchJob*>(parameter);
  const HRESULT init = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
  LaunchNow(job->args);
  if (SUCCEEDED(init)) CoUninitialize();
  delete job;
  // Ya se ha abierto Molino: el programa puede terminar si el Explorador ya soltó el menú.
  Module<OutOfProc>::GetModule().DecrementObjectCount();
  return 0;
}

// Sin hacer esperar al Explorador: Molino se abre en otro hilo.
void Launch(const Spec& spec, const Selection& s) {
  auto* job = new LaunchJob();
  job->args = L"--molino-accion=";
  job->args += spec.arg;
  for (const std::wstring& path : s.paths) {
    if (job->args.size() + path.size() + 3 > kMaxCommandLine) break;
    job->args += L" \"";
    job->args += path;
    job->args += L"\"";
  }
  // Mientras dura el hilo, el programa no termina aunque el Explorador suelte el menú.
  Module<OutOfProc>::GetModule().IncrementObjectCount();
  HANDLE thread = CreateThread(nullptr, 0, LaunchThread, job, 0, nullptr);
  if (thread != nullptr) {
    CloseHandle(thread);
  } else {
    LaunchNow(job->args);
    delete job;
    Module<OutOfProc>::GetModule().DecrementObjectCount();
  }
}

class SubCommand : public RuntimeClass<RuntimeClassFlags<ClassicCom>, IExplorerCommand> {
 public:
  explicit SubCommand(const Spec& spec) : spec_(spec) {}

  IFACEMETHODIMP GetTitle(IShellItemArray*, PWSTR* name) override { return SHStrDupW(Spanish() ? spec_.es : spec_.en, name); }
  IFACEMETHODIMP GetIcon(IShellItemArray*, PWSTR* icon) override {
    *icon = nullptr;
    return E_NOTIMPL;
  }
  IFACEMETHODIMP GetToolTip(IShellItemArray*, PWSTR* tip) override {
    *tip = nullptr;
    return E_NOTIMPL;
  }
  IFACEMETHODIMP GetCanonicalName(GUID* guid) override {
    *guid = GUID_NULL;
    return S_OK;
  }
  IFACEMETHODIMP GetState(IShellItemArray* items, BOOL, EXPCMDSTATE* state) override {
    *state = Visible(spec_.action, Read(items)) ? ECS_ENABLED : ECS_HIDDEN;
    return S_OK;
  }
  IFACEMETHODIMP Invoke(IShellItemArray* items, IBindCtx*) override {
    const Selection s = Read(items);
    if (Visible(spec_.action, s)) Launch(spec_, s);
    return S_OK;
  }
  IFACEMETHODIMP GetFlags(EXPCMDFLAGS* flags) override {
    *flags = ECF_DEFAULT;
    return S_OK;
  }
  IFACEMETHODIMP EnumSubCommands(IEnumExplorerCommand** commands) override {
    *commands = nullptr;
    return E_NOTIMPL;
  }

 private:
  const Spec& spec_;
};

class CommandList : public RuntimeClass<RuntimeClassFlags<ClassicCom>, IEnumExplorerCommand> {
 public:
  CommandList() {
    for (const Spec& spec : kSpecs) commands_.push_back(Make<SubCommand>(spec));
  }

  IFACEMETHODIMP Next(ULONG wanted, IExplorerCommand** out, ULONG* fetched) override {
    ULONG given = 0;
    while (given < wanted && next_ < commands_.size()) {
      commands_[next_++].CopyTo(&out[given++]);
    }
    if (fetched != nullptr) *fetched = given;
    return given == wanted ? S_OK : S_FALSE;
  }
  IFACEMETHODIMP Skip(ULONG count) override {
    next_ = std::min(next_ + count, commands_.size());
    return next_ < commands_.size() ? S_OK : S_FALSE;
  }
  IFACEMETHODIMP Reset() override {
    next_ = 0;
    return S_OK;
  }
  IFACEMETHODIMP Clone(IEnumExplorerCommand** copy) override {
    *copy = nullptr;
    return E_NOTIMPL;
  }

 private:
  std::vector<ComPtr<IExplorerCommand>> commands_;
  size_t next_ = 0;
};

}  // namespace

// El mismo identificador que el manifiesto del paquete (build/appx-manifest y build/suite).
class __declspec(uuid("AE2BC17D-18BC-4CA3-B994-9575116881B2")) MolinoCommand
    : public RuntimeClass<RuntimeClassFlags<ClassicCom>, IExplorerCommand> {
 public:
  IFACEMETHODIMP GetTitle(IShellItemArray*, PWSTR* name) override { return SHStrDupW(L"Molino PDF", name); }
  IFACEMETHODIMP GetIcon(IShellItemArray*, PWSTR* icon) override {
    const std::wstring dir = ModuleDir();
    if (dir.empty()) {
      *icon = nullptr;
      return E_FAIL;
    }
    return SHStrDupW((dir + L"\\molino-pdf.ico").c_str(), icon);
  }
  IFACEMETHODIMP GetToolTip(IShellItemArray*, PWSTR* tip) override {
    *tip = nullptr;
    return E_NOTIMPL;
  }
  IFACEMETHODIMP GetCanonicalName(GUID* guid) override {
    *guid = __uuidof(MolinoCommand);
    return S_OK;
  }
  IFACEMETHODIMP GetState(IShellItemArray* items, BOOL, EXPCMDSTATE* state) override {
    const Selection s = Read(items);
    bool any = false;
    for (const Spec& spec : kSpecs) any = any || Visible(spec.action, s);
    *state = any ? ECS_ENABLED : ECS_HIDDEN;
    return S_OK;
  }
  IFACEMETHODIMP Invoke(IShellItemArray*, IBindCtx*) override { return S_OK; }
  IFACEMETHODIMP GetFlags(EXPCMDFLAGS* flags) override {
    *flags = ECF_HASSUBCOMMANDS;
    return S_OK;
  }
  IFACEMETHODIMP EnumSubCommands(IEnumExplorerCommand** commands) override {
    *commands = nullptr;
    auto list = Make<CommandList>();
    return list ? list.CopyTo(commands) : E_OUTOFMEMORY;
  }
};

CoCreatableClass(MolinoCommand)

// Windows abre el programa (con -Embedding) cuando el Explorador pide el menú.
int WINAPI wWinMain(HINSTANCE instance, HINSTANCE, PWSTR, int) {
  HeapSetInformation(nullptr, HeapEnableTerminationOnCorruption, nullptr, 0);
  SetDllDirectoryW(L"");  // las DLL, solo del sistema
  g_module = instance;
  if (FAILED(CoInitializeEx(nullptr, COINIT_MULTITHREADED))) return 1;
  int code = 1;
  g_done = CreateEventW(nullptr, TRUE, FALSE, nullptr);
  if (g_done != nullptr) {
    auto& module = Module<OutOfProc>::Create([] { SetEvent(g_done); });
    if (SUCCEEDED(module.RegisterObjects())) {
      // Termina cuando se suelta lo último; y si nadie llega a pedir nada, al minuto
      // (subir y bajar la cuenta dice cuántos quedan; si es 0, también avisa).
      while (WaitForSingleObject(g_done, 60 * 1000) == WAIT_TIMEOUT) {
        module.IncrementObjectCount();
        if (module.DecrementObjectCount() == 0) break;
      }
      module.UnregisterObjects();
      code = 0;
    }
    CloseHandle(g_done);
  }
  CoUninitialize();
  return code;
}
