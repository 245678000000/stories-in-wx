// Stories in WX — Windows 原生 WebView2 桌面壳（纯 Win32 C++17，零第三方运行时依赖）
// 对标 macos-app/main.swift：单实例互斥、PerMonitorV2 高 DPI 居中与窗口记忆、
// Win32 Job Object 后端强绑定、原生 Splash 与崩溃一键恢复、DWM 深浅色标题栏同步、
// 外链默认浏览器打开、受限平滑缩放及无 WebView2 自动平滑降级。

#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif

// 严格顺序：winsock2.h 必须在 windows.h 之前引入，避免 winsock.h 宏重定义冲突
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <windowsx.h>
#include <dwmapi.h>
#include <objbase.h>
#include <shellapi.h>
#include <shlobj.h>
#include <shlwapi.h>
#include <shobjidl.h>
#include <winhttp.h>

#include <WebView2.h>

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cwchar>
#include <cwctype>
#include <filesystem>
#include <fstream>
#include <functional>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

#include "resource.h"
#include "version_config.h"

namespace fs = std::filesystem;

namespace {

// ── 常量定义 ─────────────────────────────────────────────────────────────

constexpr wchar_t kMutexName[] = L"Local\\StoriesInWX_NativeShell_Mutex";
constexpr wchar_t kWindowClassName[] = L"StoriesInWXNativeShellWindow";
constexpr wchar_t kWindowTitle[] = L"微信记忆 · Stories in WX";
constexpr wchar_t kAppUserModelId[] = L"com.storiesinwx.app";

constexpr uint16_t kPreferredPort = 18799;
constexpr uint16_t kPortScanLimit = 30;

constexpr int kDefaultWidthDip = 1260;
constexpr int kDefaultHeightDip = 820;
constexpr int kMinWidthDip = 920;
constexpr int kMinHeightDip = 620;
constexpr double kWorkAreaClampRatio = 0.92;

constexpr double kMinZoomFactor = 0.8;
constexpr double kMaxZoomFactor = 1.5;
constexpr double kZoomStep = 0.1;

constexpr UINT_PTR kTimerIdHealthPoll = 1001;
constexpr UINT_PTR kTimerIdBackendWatch = 1002;
constexpr UINT kHealthPollIntervalMs = 150;
constexpr UINT kBackendWatchIntervalMs = 1500;
constexpr ULONGLONG kBackendStartTimeoutMs = 25000;

constexpr UINT kMsgBackendReady = WM_APP + 101;
constexpr UINT kMsgBackendProbeDone = WM_APP + 102;

// 兼容不同版本 Windows SDK 的 DWM 属性常量
constexpr DWORD kDwmwaUseImmersiveDarkMode = 20;
constexpr DWORD kDwmwaUseImmersiveDarkModeLegacy = 19;
constexpr DWORD kDwmwaCaptionColor = 35;
constexpr DWORD kDwmwaTextColor = 36;

// 默认主题色（与前端 app.css / macos-app 严格一致）
constexpr COLORREF kLightBgColor = RGB(0xF6, 0xF6, 0xF4);  // #f6f6f4
constexpr COLORREF kDarkBgColor = RGB(0x13, 0x14, 0x12);   // #131412
constexpr COLORREF kLightTextColor = RGB(0x1B, 0x1D, 0x1B);
constexpr COLORREF kDarkTextColor = RGB(0xEC, 0xEE, 0xEC);

// ── 轻量 COM 智能指针与通用双参回调模板（无 WRL / WIL 依赖）─────────────

template <typename T>
class ComPtr {
public:
    ComPtr() noexcept = default;
    ~ComPtr() { Reset(); }

    ComPtr(const ComPtr& other) noexcept : ptr_(other.ptr_) {
        if (ptr_) ptr_->AddRef();
    }

    ComPtr(ComPtr&& other) noexcept : ptr_(other.ptr_) {
        other.ptr_ = nullptr;
    }

    ComPtr& operator=(const ComPtr& other) noexcept {
        if (this != &other) {
            Reset();
            ptr_ = other.ptr_;
            if (ptr_) ptr_->AddRef();
        }
        return *this;
    }

    ComPtr& operator=(ComPtr&& other) noexcept {
        if (this != &other) {
            Reset();
            ptr_ = other.ptr_;
            other.ptr_ = nullptr;
        }
        return *this;
    }

    T* Get() const noexcept { return ptr_; }
    T* operator->() const noexcept { return ptr_; }
    explicit operator bool() const noexcept { return ptr_ != nullptr; }

    void Reset() noexcept {
        if (ptr_) {
            ptr_->Release();
            ptr_ = nullptr;
        }
    }

    void Attach(T* raw) noexcept {
        Reset();
        ptr_ = raw;
    }

    T** ReleaseAndGetAddressOf() noexcept {
        Reset();
        return &ptr_;
    }

    template <typename U>
    ComPtr<U> As() const noexcept {
        ComPtr<U> out;
        if (ptr_) {
            ptr_->QueryInterface(__uuidof(U), reinterpret_cast<void**>(out.ReleaseAndGetAddressOf()));
        }
        return out;
    }

private:
    T* ptr_ = nullptr;
};

template <typename TInterface, typename TArg1, typename TArg2>
class WebView2Callback final : public TInterface {
public:
    using Func = std::function<HRESULT(TArg1, TArg2)>;

    explicit WebView2Callback(Func fn) : fn_(std::move(fn)) {}

    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void** ppvObject) override {
        if (!ppvObject) return E_POINTER;
        if (riid == IID_IUnknown || riid == __uuidof(TInterface)) {
            *ppvObject = static_cast<TInterface*>(this);
            AddRef();
            return S_OK;
        }
        *ppvObject = nullptr;
        return E_NOINTERFACE;
    }

    ULONG STDMETHODCALLTYPE AddRef() override {
        return static_cast<ULONG>(++refCount_);
    }

    ULONG STDMETHODCALLTYPE Release() override {
        const long remaining = --refCount_;
        if (remaining == 0) {
            delete this;
            return 0;
        }
        return static_cast<ULONG>(remaining);
    }

    HRESULT STDMETHODCALLTYPE Invoke(TArg1 arg1, TArg2 arg2) override {
        return fn_ ? fn_(arg1, arg2) : S_OK;
    }

private:
    std::atomic<long> refCount_{1};
    Func fn_;
};

template <typename TInterface, typename TArg1, typename TArg2, typename TCallable>
ComPtr<TInterface> MakeCallback(TCallable&& callable) {
    ComPtr<TInterface> ptr;
    ptr.Attach(new WebView2Callback<TInterface, TArg1, TArg2>(std::forward<TCallable>(callable)));
    return ptr;
}

// ── 字符串与编码工具 ─────────────────────────────────────────────────────

std::string WideToUtf8(const std::wstring& wide) {
    if (wide.empty()) return {};
    const int needed = WideCharToMultiByte(
        CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()), nullptr, 0, nullptr, nullptr);
    if (needed <= 0) return {};
    std::string out(static_cast<size_t>(needed), '\0');
    WideCharToMultiByte(
        CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()), out.data(), needed, nullptr, nullptr);
    return out;
}

std::wstring Utf8ToWide(const std::string& utf8) {
    if (utf8.empty()) return {};
    const int needed = MultiByteToWideChar(
        CP_UTF8, 0, utf8.data(), static_cast<int>(utf8.size()), nullptr, 0);
    if (needed <= 0) return {};
    std::wstring out(static_cast<size_t>(needed), L'\0');
    MultiByteToWideChar(
        CP_UTF8, 0, utf8.data(), static_cast<int>(utf8.size()), out.data(), needed);
    return out;
}

std::wstring ToLowerW(std::wstring s) {
    std::transform(s.begin(), s.end(), s.begin(), [](wchar_t ch) {
        return static_cast<wchar_t>(std::towlower(ch));
    });
    return s;
}

std::wstring HtmlEscape(const std::wstring& text) {
    std::wstring out;
    out.reserve(text.size() + 16);
    for (wchar_t ch : text) {
        switch (ch) {
            case L'&': out += L"&amp;"; break;
            case L'<': out += L"&lt;"; break;
            case L'>': out += L"&gt;"; break;
            case L'"': out += L"&quot;"; break;
            case L'\'': out += L"&#39;"; break;
            default: out.push_back(ch); break;
        }
    }
    return out;
}

std::wstring QuoteArg(const std::wstring& arg) {
    if (!arg.empty() && arg.find_first_of(L" \t\n\v\"") == std::wstring::npos) {
        return arg;
    }
    std::wstring out = L"\"";
    size_t backslashes = 0;
    for (wchar_t ch : arg) {
        if (ch == L'\\') {
            ++backslashes;
        } else if (ch == L'"') {
            out.append(backslashes * 2 + 1, L'\\');
            out.push_back(L'"');
            backslashes = 0;
        } else {
            out.append(backslashes, L'\\');
            out.push_back(ch);
            backslashes = 0;
        }
    }
    out.append(backslashes * 2, L'\\');
    out.push_back(L'"');
    return out;
}

// ── 路径与系统环境工具 ───────────────────────────────────────────────────

std::wstring GetEnvVarW(const wchar_t* name) {
    const DWORD len = GetEnvironmentVariableW(name, nullptr, 0);
    if (len == 0) return {};
    std::wstring val(len, L'\0');
    const DWORD written = GetEnvironmentVariableW(name, val.data(), len);
    val.resize(written);
    return val;
}

fs::path GetExeDir() {
    std::vector<wchar_t> buf(MAX_PATH, L'\0');
    for (;;) {
        const DWORD len = GetModuleFileNameW(nullptr, buf.data(), static_cast<DWORD>(buf.size()));
        if (len == 0) return fs::current_path();
        if (len < buf.size() - 1) {
            return fs::path(std::wstring(buf.data(), len)).parent_path();
        }
        buf.resize(buf.size() * 2, L'\0');
    }
}

fs::path GetLocalDataRoot() {
    const std::wstring custom = GetEnvVarW(L"SIWX_DATA_DIR");
    if (!custom.empty()) {
        return fs::path(custom);
    }
    PWSTR known = nullptr;
    fs::path base;
    if (SUCCEEDED(SHGetKnownFolderPath(FOLDERID_LocalAppData, 0, nullptr, &known)) && known) {
        base = fs::path(known);
        CoTaskMemFree(known);
    } else {
        const std::wstring envLocal = GetEnvVarW(L"LOCALAPPDATA");
        if (!envLocal.empty()) {
            base = fs::path(envLocal);
        } else {
            const std::wstring envProfile = GetEnvVarW(L"USERPROFILE");
            base = envProfile.empty() ? GetExeDir() : fs::path(envProfile);
        }
    }
    return base / L"stories-in-wx";
}

bool IsSystemDarkTheme() {
    DWORD value = 1;
    DWORD size = sizeof(value);
    const LSTATUS st = RegGetValueW(
        HKEY_CURRENT_USER,
        L"Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize",
        L"AppsUseLightTheme",
        RRF_RT_REG_DWORD,
        nullptr,
        &value,
        &size);
    if (st == ERROR_SUCCESS) {
        return value == 0;
    }
    return false;
}

// ── 高 DPI 感知动态绑定（兼容 Win10 早期版本与 Win11）────────────────────

void EnablePerMonitorV2Dpi() {
    HMODULE user32 = GetModuleHandleW(L"user32.dll");
    if (user32) {
        using SetCtxFn = BOOL(WINAPI*)(DPI_AWARENESS_CONTEXT);
        auto fn = reinterpret_cast<SetCtxFn>(GetProcAddress(user32, "SetProcessDpiAwarenessContext"));
        if (fn && fn(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)) {
            return;
        }
    }
    SetProcessDPIAware();
}

UINT GetMonitorDpi(HMONITOR monitor) {
    if (monitor) {
        HMODULE shcore = LoadLibraryW(L"shcore.dll");
        if (shcore) {
            using GetDpiForMonitorFn = HRESULT(WINAPI*)(HMONITOR, int, UINT*, UINT*);
            auto fn = reinterpret_cast<GetDpiForMonitorFn>(GetProcAddress(shcore, "GetDpiForMonitor"));
            UINT dpiX = 96;
            UINT dpiY = 96;
            // MDT_EFFECTIVE_DPI = 0
            const HRESULT hr = fn ? fn(monitor, 0, &dpiX, &dpiY) : E_FAIL;
            FreeLibrary(shcore);
            if (SUCCEEDED(hr) && dpiX >= 72) {
                return dpiX;
            }
        }
    }
    HMODULE user32 = GetModuleHandleW(L"user32.dll");
    if (user32) {
        using GetDpiForSystemFn = UINT(WINAPI*)();
        auto fn = reinterpret_cast<GetDpiForSystemFn>(GetProcAddress(user32, "GetDpiForSystem"));
        if (fn) {
            const UINT sysDpi = fn();
            if (sysDpi >= 72) return sysDpi;
        }
    }
    HDC hdc = GetDC(nullptr);
    UINT dpi = 96;
    if (hdc) {
        dpi = static_cast<UINT>(GetDeviceCaps(hdc, LOGPIXELSX));
        ReleaseDC(nullptr, hdc);
    }
    return dpi >= 72 ? dpi : 96;
}

UINT GetWindowDpiSafe(HWND hwnd) {
    if (hwnd) {
        HMODULE user32 = GetModuleHandleW(L"user32.dll");
        if (user32) {
            using GetDpiForWindowFn = UINT(WINAPI*)(HWND);
            auto fn = reinterpret_cast<GetDpiForWindowFn>(GetProcAddress(user32, "GetDpiForWindow"));
            if (fn) {
                const UINT dpi = fn(hwnd);
                if (dpi >= 72) return dpi;
            }
        }
        return GetMonitorDpi(MonitorFromWindow(hwnd, MONITOR_DEFAULTTOPRIMARY));
    }
    return GetMonitorDpi(nullptr);
}

int DipToPx(int dip, UINT dpi) {
    return MulDiv(dip, static_cast<int>(dpi), 96);
}

int PxToDip(int px, UINT dpi) {
    return MulDiv(px, 96, static_cast<int>(dpi > 0 ? dpi : 96));
}

// ── 轻量扁平 JSON 解析与序列化（用于 window_state.json 与 WebMessage）───

std::string UnescapeJsonString(const std::string& input) {
    std::string out;
    out.reserve(input.size());
    for (size_t i = 0; i < input.size(); ++i) {
        if (input[i] == '\\' && i + 1 < input.size()) {
            const char next = input[++i];
            switch (next) {
                case '"': out.push_back('"'); break;
                case '\\': out.push_back('\\'); break;
                case '/': out.push_back('/'); break;
                case 'b': out.push_back('\b'); break;
                case 'f': out.push_back('\f'); break;
                case 'n': out.push_back('\n'); break;
                case 'r': out.push_back('\r'); break;
                case 't': out.push_back('\t'); break;
                default: out.push_back(next); break;
            }
        } else {
            out.push_back(input[i]);
        }
    }
    return out;
}

std::string UnwrapIfQuotedJson(const std::string& raw) {
    size_t start = 0;
    while (start < raw.size() && (raw[start] == ' ' || raw[start] == '\t' || raw[start] == '\r' || raw[start] == '\n')) {
        ++start;
    }
    size_t end = raw.size();
    while (end > start && (raw[end - 1] == ' ' || raw[end - 1] == '\t' || raw[end - 1] == '\r' || raw[end - 1] == '\n')) {
        --end;
    }
    if (end - start >= 2 && raw[start] == '"' && raw[end - 1] == '"') {
        return UnescapeJsonString(raw.substr(start + 1, end - start - 2));
    }
    return raw.substr(start, end - start);
}

bool ExtractJsonStringField(const std::string& json, const std::string& key, std::string& value) {
    const std::string needle = "\"" + key + "\"";
    size_t pos = json.find(needle);
    if (pos == std::string::npos) return false;
    pos = json.find(':', pos + needle.size());
    if (pos == std::string::npos) return false;
    ++pos;
    while (pos < json.size() && (json[pos] == ' ' || json[pos] == '\t' || json[pos] == '\r' || json[pos] == '\n')) {
        ++pos;
    }
    if (pos >= json.size() || json[pos] != '"') return false;
    ++pos;
    std::string raw;
    while (pos < json.size()) {
        if (json[pos] == '\\' && pos + 1 < json.size()) {
            raw.push_back(json[pos]);
            raw.push_back(json[pos + 1]);
            pos += 2;
            continue;
        }
        if (json[pos] == '"') {
            value = UnescapeJsonString(raw);
            return true;
        }
        raw.push_back(json[pos++]);
    }
    return false;
}

bool ExtractJsonNumberField(const std::string& json, const std::string& key, double& value) {
    const std::string needle = "\"" + key + "\"";
    size_t pos = json.find(needle);
    if (pos == std::string::npos) return false;
    pos = json.find(':', pos + needle.size());
    if (pos == std::string::npos) return false;
    ++pos;
    while (pos < json.size() && (json[pos] == ' ' || json[pos] == '\t' || json[pos] == '\r' || json[pos] == '\n')) {
        ++pos;
    }
    if (pos >= json.size()) return false;
    char* endPtr = nullptr;
    const double parsed = std::strtod(json.c_str() + pos, &endPtr);
    if (endPtr == json.c_str() + pos) return false;
    value = parsed;
    return true;
}

bool ExtractJsonBoolField(const std::string& json, const std::string& key, bool& value) {
    const std::string needle = "\"" + key + "\"";
    size_t pos = json.find(needle);
    if (pos == std::string::npos) return false;
    pos = json.find(':', pos + needle.size());
    if (pos == std::string::npos) return false;
    ++pos;
    while (pos < json.size() && (json[pos] == ' ' || json[pos] == '\t' || json[pos] == '\r' || json[pos] == '\n')) {
        ++pos;
    }
    if (json.compare(pos, 4, "true") == 0) {
        value = true;
        return true;
    }
    if (json.compare(pos, 5, "false") == 0) {
        value = false;
        return true;
    }
    return false;
}

bool ParseHexColor(const std::string& hex, COLORREF& outColor) {
    std::string s = hex;
    if (!s.empty() && s[0] == '#') s.erase(0, 1);
    if (s.size() == 3) {
        s = {s[0], s[0], s[1], s[1], s[2], s[2]};
    }
    if (s.size() != 6) return false;
    char* endPtr = nullptr;
    const unsigned long val = std::strtoul(s.c_str(), &endPtr, 16);
    if (!endPtr || *endPtr != '\0') return false;
    const BYTE r = static_cast<BYTE>((val >> 16) & 0xFF);
    const BYTE g = static_cast<BYTE>((val >> 8) & 0xFF);
    const BYTE b = static_cast<BYTE>(val & 0xFF);
    outColor = RGB(r, g, b);
    return true;
}

// ── 窗口状态持久化与多屏防越界保护 ──────────────────────────────────────

struct WindowState {
    int x = 0;
    int y = 0;
    int width = 0;
    int height = 0;
    bool maximized = false;
    double zoom = 1.0;
    bool valid = false;
};

struct MonitorWorkRect {
    RECT workArea{0, 0, 1920, 1040};
    UINT dpi = 96;
};

MonitorWorkRect GetPrimaryOrCursorWorkArea() {
    MonitorWorkRect res;
    POINT pt{};
    if (!GetCursorPos(&pt)) {
        pt.x = 0;
        pt.y = 0;
    }
    HMONITOR mon = MonitorFromPoint(pt, MONITOR_DEFAULTTOPRIMARY);
    MONITORINFO mi{};
    mi.cbSize = sizeof(mi);
    if (mon && GetMonitorInfoW(mon, &mi)) {
        res.workArea = mi.rcWork;
        res.dpi = GetMonitorDpi(mon);
        return res;
    }
    RECT wa{};
    if (SystemParametersInfoW(SPI_GETWORKAREA, 0, &wa, 0)) {
        res.workArea = wa;
    }
    res.dpi = GetMonitorDpi(nullptr);
    return res;
}

RECT ComputeDefaultWindowRect() {
    const MonitorWorkRect info = GetPrimaryOrCursorWorkArea();
    const int waW = std::max(640L, info.workArea.right - info.workArea.left);
    const int waH = std::max(480L, info.workArea.bottom - info.workArea.top);

    const int waDipW = PxToDip(waW, info.dpi);
    const int waDipH = PxToDip(waH, info.dpi);

    const int maxDipW = std::max(640, static_cast<int>(std::floor(waDipW * kWorkAreaClampRatio)));
    const int maxDipH = std::max(480, static_cast<int>(std::floor(waDipH * kWorkAreaClampRatio)));

    const int targetDipW = std::min(kDefaultWidthDip, maxDipW);
    const int targetDipH = std::min(kDefaultHeightDip, maxDipH);

    const int winW = std::min(waW, DipToPx(targetDipW, info.dpi));
    const int winH = std::min(waH, DipToPx(targetDipH, info.dpi));

    const int x = info.workArea.left + (waW - winW) / 2;
    const int y = info.workArea.top + (waH - winH) / 2;
    return RECT{x, y, x + winW, y + winH};
}

bool IsRectVisibleOnAnyMonitor(const RECT& rc) {
    const int w = rc.right - rc.left;
    const int h = rc.bottom - rc.top;
    if (w < 320 || h < 240) return false;

    HMONITOR mon = MonitorFromRect(&rc, MONITOR_DEFAULTTONULL);
    if (!mon) return false;

    MONITORINFO mi{};
    mi.cbSize = sizeof(mi);
    if (!GetMonitorInfoW(mon, &mi)) return false;

    // 校验窗口标题栏及核心内容区在目标工作区内具备足够可见交集，防止拔出外接屏后窗口丢失在屏外
    RECT inter{};
    if (!IntersectRect(&inter, &rc, &mi.rcWork)) return false;
    const int visibleW = inter.right - inter.left;
    const int visibleH = inter.bottom - inter.top;
    if (visibleW < 240 || visibleH < 120) return false;
    if (rc.top < mi.rcWork.top - 8 || rc.top > mi.rcWork.bottom - 64) return false;
    return true;
}

RECT ClampRectToMonitor(const RECT& rc) {
    HMONITOR mon = MonitorFromRect(&rc, MONITOR_DEFAULTTOPRIMARY);
    MONITORINFO mi{};
    mi.cbSize = sizeof(mi);
    RECT wa{0, 0, 1920, 1040};
    if (mon && GetMonitorInfoW(mon, &mi)) {
        wa = mi.rcWork;
    } else {
        SystemParametersInfoW(SPI_GETWORKAREA, 0, &wa, 0);
    }

    const int waW = std::max(1L, wa.right - wa.left);
    const int waH = std::max(1L, wa.bottom - wa.top);
    const int w = std::min(static_cast<int>(rc.right - rc.left), waW);
    const int h = std::min(static_cast<int>(rc.bottom - rc.top), waH);
    const int maxX = std::max(static_cast<int>(wa.left), static_cast<int>(wa.right - w));
    const int maxY = std::max(static_cast<int>(wa.top), static_cast<int>(wa.bottom - h));
    const int x = std::clamp(static_cast<int>(rc.left), static_cast<int>(wa.left), maxX);
    const int y = std::clamp(static_cast<int>(rc.top), static_cast<int>(wa.top), maxY);
    return RECT{x, y, x + w, y + h};
}

WindowState LoadWindowState(const fs::path& statePath) {
    WindowState st;
    std::ifstream ifs(statePath, std::ios::in | std::ios::binary);
    if (!ifs.is_open()) return st;
    std::ostringstream ss;
    ss << ifs.rdbuf();
    const std::string content = ss.str();

    double x = 0, y = 0, w = 0, h = 0, zoom = 1.0;
    bool maximized = false;
    const bool okX = ExtractJsonNumberField(content, "x", x);
    const bool okY = ExtractJsonNumberField(content, "y", y);
    const bool okW = ExtractJsonNumberField(content, "width", w);
    const bool okH = ExtractJsonNumberField(content, "height", h);
    ExtractJsonBoolField(content, "maximized", maximized);
    if (ExtractJsonNumberField(content, "zoom", zoom)) {
        st.zoom = std::clamp(zoom, kMinZoomFactor, kMaxZoomFactor);
    }
    if (okX && okY && okW && okH && w >= 400 && h >= 300) {
        st.x = static_cast<int>(std::llround(x));
        st.y = static_cast<int>(std::llround(y));
        st.width = static_cast<int>(std::llround(w));
        st.height = static_cast<int>(std::llround(h));
        st.maximized = maximized;
        st.valid = true;
    }
    return st;
}

void SaveWindowState(const fs::path& statePath, const RECT& normalRect, bool maximized, UINT dpi, double zoom) {
    std::error_code ec;
    fs::create_directories(statePath.parent_path(), ec);
    std::ofstream ofs(statePath, std::ios::out | std::ios::trunc | std::ios::binary);
    if (!ofs.is_open()) return;
    const int w = std::max(400L, normalRect.right - normalRect.left);
    const int h = std::max(300L, normalRect.bottom - normalRect.top);
    const double clampedZoom = std::clamp(zoom, kMinZoomFactor, kMaxZoomFactor);

    char buf[512];
    std::snprintf(
        buf,
        sizeof(buf),
        "{\n"
        "  \"x\": %d,\n"
        "  \"y\": %d,\n"
        "  \"width\": %d,\n"
        "  \"height\": %d,\n"
        "  \"maximized\": %s,\n"
        "  \"dpi\": %u,\n"
        "  \"zoom\": %.2f\n"
        "}\n",
        static_cast<int>(normalRect.left),
        static_cast<int>(normalRect.top),
        w,
        h,
        maximized ? "true" : "false",
        dpi,
        clampedZoom);
    ofs << buf;
}

// ── 端口探测（使用 SO_EXCLUSIVEADDRUSE 防止 Windows 假空闲）──────────────

bool IsLoopbackPortFree(uint16_t port) {
    SOCKET sock = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (sock == INVALID_SOCKET) return false;

    const BOOL exclusive = TRUE;
    setsockopt(sock, SOL_SOCKET, SO_EXCLUSIVEADDRUSE, reinterpret_cast<const char*>(&exclusive), sizeof(exclusive));

    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(port);
    inet_pton(AF_INET, "127.0.0.1", &addr.sin_addr);

    const int res = bind(sock, reinterpret_cast<const sockaddr*>(&addr), sizeof(addr));
    closesocket(sock);
    return res == 0;
}

uint16_t FindFreeLoopbackPort() {
    for (uint16_t offset = 0; offset < kPortScanLimit; ++offset) {
        const uint16_t cand = static_cast<uint16_t>(kPreferredPort + offset);
        if (IsLoopbackPortFree(cand)) return cand;
    }
    SOCKET sock = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (sock == INVALID_SOCKET) return kPreferredPort;
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_port = 0;
    inet_pton(AF_INET, "127.0.0.1", &addr.sin_addr);
    uint16_t port = kPreferredPort;
    if (bind(sock, reinterpret_cast<const sockaddr*>(&addr), sizeof(addr)) == 0) {
        sockaddr_in bound{};
        int len = sizeof(bound);
        if (getsockname(sock, reinterpret_cast<sockaddr*>(&bound), &len) == 0) {
            port = ntohs(bound.sin_port);
        }
    }
    closesocket(sock);
    return port;
}

// ── WinHTTP 轻量探活（强制 WINHTTP_ACCESS_TYPE_NO_PROXY 免疫代理干扰）───

bool ProbeBackendHealth(uint16_t port) {
    HINTERNET hSession = WinHttpOpen(
        L"StoriesInWX-NativeShell/1.0",
        WINHTTP_ACCESS_TYPE_NO_PROXY,
        WINHTTP_NO_PROXY_NAME,
        WINHTTP_NO_PROXY_BYPASS,
        0);
    if (!hSession) return false;

    WinHttpSetTimeouts(hSession, 400, 400, 600, 800);
    HINTERNET hConnect = WinHttpConnect(hSession, L"127.0.0.1", port, 0);
    bool healthy = false;

    if (hConnect) {
        HINTERNET hRequest = WinHttpOpenRequest(
            hConnect,
            L"GET",
            L"/api/health",
            nullptr,
            WINHTTP_NO_REFERER,
            WINHTTP_DEFAULT_ACCEPT_TYPES,
            0);
        if (hRequest) {
            if (WinHttpSendRequest(hRequest, WINHTTP_NO_ADDITIONAL_HEADERS, 0, WINHTTP_NO_REQUEST_DATA, 0, 0, 0) &&
                WinHttpReceiveResponse(hRequest, nullptr)) {
                DWORD statusCode = 0;
                DWORD size = sizeof(statusCode);
                if (WinHttpQueryHeaders(
                        hRequest,
                        WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER,
                        WINHTTP_HEADER_NAME_BY_INDEX,
                        &statusCode,
                        &size,
                        WINHTTP_NO_HEADER_INDEX) &&
                    statusCode == 200) {
                    healthy = true;
                }
            }
            WinHttpCloseHandle(hRequest);
        }
        WinHttpCloseHandle(hConnect);
    }
    WinHttpCloseHandle(hSession);
    return healthy;
}

// ── 后端可执行文件定位（支持发行目录与源码开发模式）─────────────────────

struct BackendLaunchSpec {
    fs::path executable;
    std::vector<std::wstring> baseArgs;
    fs::path workingDir;
    bool found = false;
};

BackendLaunchSpec ResolveBackendSpec() {
    BackendLaunchSpec spec;
    const fs::path exeDir = GetExeDir();

    // 1. 显式环境变量覆盖
    const std::wstring envExe = GetEnvVarW(L"SIWX_BACKEND_EXE");
    if (!envExe.empty()) {
        fs::path p(envExe);
        if (fs::is_regular_file(p)) {
            spec.executable = p;
            spec.workingDir = p.parent_path();
            spec.found = true;
            return spec;
        }
    }

    // 2. 标准 onedir 发行形态：<exeDir>\siwx-backend\siwx-backend.exe
    const fs::path bundled = exeDir / L"siwx-backend" / L"siwx-backend.exe";
    if (fs::is_regular_file(bundled)) {
        spec.executable = bundled;
        spec.workingDir = bundled.parent_path();
        spec.found = true;
        return spec;
    }

    // 3. 扁平同目录兼容
    const fs::path sibling = exeDir / L"siwx-backend.exe";
    if (fs::is_regular_file(sibling)) {
        spec.executable = sibling;
        spec.workingDir = exeDir;
        spec.found = true;
        return spec;
    }

    // 4. 开发模式：向上探测仓库根的 run.py 与 .venv\Scripts\python.exe
    std::vector<fs::path> searchRoots;
    const std::wstring envProj = GetEnvVarW(L"SIWX_PROJECT_DIR");
    if (!envProj.empty()) {
        searchRoots.emplace_back(envProj);
    }
    fs::path cursor = exeDir;
    for (int depth = 0; depth < 5; ++depth) {
        searchRoots.push_back(cursor);
        if (!cursor.has_parent_path() || cursor.parent_path() == cursor) break;
        cursor = cursor.parent_path();
    }

    for (const auto& root : searchRoots) {
        const fs::path runPy = root / L"run.py";
        if (!fs::is_regular_file(runPy)) continue;

        const fs::path venvPy = root / L".venv" / L"Scripts" / L"python.exe";
        if (fs::is_regular_file(venvPy)) {
            spec.executable = venvPy;
            spec.baseArgs = {runPy.wstring()};
            spec.workingDir = root;
            spec.found = true;
            return spec;
        }

        const fs::path venvPyW = root / L".venv" / L"Scripts" / L"pythonw.exe";
        if (fs::is_regular_file(venvPyW)) {
            spec.executable = venvPyW;
            spec.baseArgs = {runPy.wstring()};
            spec.workingDir = root;
            spec.found = true;
            return spec;
        }

        // 回退系统 PATH 中的 python.exe
        wchar_t foundPy[MAX_PATH]{};
        if (SearchPathW(nullptr, L"python.exe", nullptr, MAX_PATH, foundPy, nullptr) > 0) {
            spec.executable = fs::path(foundPy);
            spec.baseArgs = {runPy.wstring()};
            spec.workingDir = root;
            spec.found = true;
            return spec;
        }
    }

    return spec;
}

std::wstring BuildCommandLine(const fs::path& exe, const std::vector<std::wstring>& args) {
    std::wstring cmd = QuoteArg(exe.wstring());
    for (const auto& a : args) {
        cmd.push_back(L' ');
        cmd += QuoteArg(a);
    }
    return cmd;
}

// ── 原生 Splash 与恢复页面 HTML 模板 ─────────────────────────────────────

std::wstring BuildSplashHtml(bool darkTheme, const std::wstring& statusText) {
    const wchar_t* bg = darkTheme ? L"#131412" : L"#f6f6f4";
    const wchar_t* fg = darkTheme ? L"#eceeec" : L"#1b1d1b";
    const wchar_t* sub = darkTheme ? L"#9aa29b" : L"#667067";
    const wchar_t* track = darkTheme ? L"rgba(255,255,255,0.09)" : L"rgba(16,32,20,0.08)";

    std::wstringstream ss;
    ss << L"<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
       << L"<style>"
       << L":root{color-scheme:" << (darkTheme ? L"dark" : L"light") << L";}"
       << L"*{box-sizing:border-box;user-select:none;-webkit-user-select:none;}"
       << L"html,body{margin:0;width:100%;height:100%;background:" << bg << L";color:" << fg
       << L";font-family:'Segoe UI Variable Text','Segoe UI','Microsoft YaHei UI',sans-serif;"
       << L"display:flex;align-items:center;justify-content:center;overflow:hidden;}"
       << L".wrap{display:flex;flex-direction:column;align-items:center;gap:14px;transform:translateY(-14px);}"
       << L".logo{width:78px;height:78px;border-radius:22px;display:flex;align-items:center;justify-content:center;"
       << L"background:linear-gradient(135deg,#07c160 0%,#059e4e 100%);"
       << L"box-shadow:0 14px 34px rgba(7,193,96,0.28);animation:pulse 2.2s ease-in-out infinite;}"
       << L"@keyframes pulse{0%,100%{transform:scale(1);box-shadow:0 14px 34px rgba(7,193,96,0.26);}"
       << L"50%{transform:scale(1.035);box-shadow:0 18px 42px rgba(7,193,96,0.38);}}"
       << L"h1{margin:4px 0 0;font-size:20px;font-weight:700;letter-spacing:0.2px;}"
       << L".sub{margin:0;font-size:13px;color:" << sub << L";}"
       << L".bar{margin-top:8px;width:196px;height:4px;border-radius:99px;background:" << track << L";overflow:hidden;}"
       << L".bar::after{content:'';display:block;width:44%;height:100%;border-radius:99px;"
       << L"background:linear-gradient(90deg,#07c160,#38d984);animation:slide 1.25s ease-in-out infinite;}"
       << L"@keyframes slide{0%{transform:translateX(-110%);}100%{transform:translateX(260%);}}"
       << L"</style></head><body><div class=\"wrap\">"
       << L"<div class=\"logo\"><svg width=\"42\" height=\"42\" viewBox=\"0 0 48 48\" fill=\"none\">"
       << L"<path d=\"M24 7C14.1 7 6 13.7 6 22c0 4.6 2.5 8.8 6.4 11.5L10.8 40l7.3-3.1c1.9.5 3.9.8 5.9.8 9.9 0 18-6.7 18-15S33.9 7 24 7Z\" fill=\"#fff\" fill-opacity=\"0.96\"/>"
       << L"<path d=\"M24 14.5l2.1 5.3 5.4 2.1-5.4 2.1-2.1 5.3-2.1-5.3-5.4-2.1 5.4-2.1 2.1-5.3Z\" fill=\"#07c160\"/>"
       << L"</svg></div>"
       << L"<h1>微信记忆 · Stories in WX</h1>"
       << L"<p class=\"sub\">" << HtmlEscape(statusText) << L"</p>"
       << L"<div class=\"bar\"></div>"
       << L"</div></body></html>";
    return ss.str();
}

std::wstring BuildRecoveryHtml(bool darkTheme, const std::wstring& title, const std::wstring& detail, const std::wstring& logPath) {
    const wchar_t* bg = darkTheme ? L"#131412" : L"#f6f6f4";
    const wchar_t* card = darkTheme ? L"#1c1f1c" : L"#ffffff";
    const wchar_t* border = darkTheme ? L"rgba(255,255,255,0.09)" : L"rgba(16,32,20,0.09)";
    const wchar_t* fg = darkTheme ? L"#eceeec" : L"#1b1d1b";
    const wchar_t* sub = darkTheme ? L"#9aa29b" : L"#5d675e";
    const wchar_t* secBtn = darkTheme ? L"#262a26" : L"#eff2ef";

    std::wstringstream ss;
    ss << L"<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
       << L"<style>"
       << L":root{color-scheme:" << (darkTheme ? L"dark" : L"light") << L";}"
       << L"*{box-sizing:border-box;}"
       << L"html,body{margin:0;width:100%;height:100%;background:" << bg << L";color:" << fg
       << L";font-family:'Segoe UI Variable Text','Segoe UI','Microsoft YaHei UI',sans-serif;"
       << L"display:flex;align-items:center;justify-content:center;padding:24px;}"
       << L".card{width:min(480px,100%);background:" << card << L";border:1px solid " << border
       << L";border-radius:18px;padding:30px 28px;box-shadow:0 18px 48px rgba(0,0,0,0.12);text-align:center;}"
       << L".badge{width:56px;height:56px;margin:0 auto 14px;border-radius:16px;"
       << L"background:rgba(239,68,68,0.12);color:#ef4444;display:flex;align-items:center;justify-content:center;font-size:26px;font-weight:700;}"
       << L"h2{margin:0 0 8px;font-size:19px;font-weight:700;}"
       << L".desc{margin:0 0 14px;font-size:13.5px;line-height:1.6;color:" << sub << L";}"
       << L".log{margin:0 0 22px;padding:10px 12px;border-radius:10px;background:" << secBtn
       << L";font-family:'Cascadia Mono','Consolas',monospace;font-size:11.5px;color:" << sub
       << L";word-break:break-all;text-align:left;}"
       << L".actions{display:flex;gap:10px;justify-content:center;flex-wrap:wrap;}"
       << L"button{border:none;border-radius:10px;padding:10px 18px;font-size:13.5px;font-weight:600;cursor:pointer;font-family:inherit;}"
       << L".primary{background:#07c160;color:#fff;} .primary:hover{background:#06ad56;}"
       << L".secondary{background:" << secBtn << L";color:" << fg << L";} .secondary:hover{opacity:0.86;}"
       << L"</style></head><body><div class=\"card\">"
       << L"<div class=\"badge\">!</div>"
       << L"<h2>" << HtmlEscape(title) << L"</h2>"
       << L"<p class=\"desc\">" << HtmlEscape(detail) << L"</p>"
       << L"<div class=\"log\">日志位置：" << HtmlEscape(logPath) << L"</div>"
       << L"<div class=\"actions\">"
       << L"<button class=\"primary\" onclick=\"window.chrome.webview.postMessage({type:'restart_backend'})\">一键重启服务</button>"
       << L"<button class=\"secondary\" onclick=\"window.chrome.webview.postMessage({type:'open_logs'})\">打开日志目录</button>"
       << L"</div></div></body></html>";
    return ss.str();
}

// ── 主应用控制器 ─────────────────────────────────────────────────────────

class NativeShellApp {
public:
    NativeShellApp(HINSTANCE instance, DWORD waitPid)
        : instance_(instance), waitPid_(waitPid) {
        dataRoot_ = GetLocalDataRoot();
        logDir_ = dataRoot_ / L"logs";
        logFile_ = logDir_ / L"win_app_backend.log";
        windowStateFile_ = dataRoot_ / L"window_state.json";
        webviewProfileDir_ = dataRoot_ / L"webview2_profile";
        darkTheme_ = IsSystemDarkTheme();
        bgColor_ = darkTheme_ ? kDarkBgColor : kLightBgColor;
    }

    ~NativeShellApp() {
        shuttingDown_ = true;
        JoinProbeThread();
        StopBackend();
        if (bgBrush_) {
            DeleteObject(bgBrush_);
            bgBrush_ = nullptr;
        }
        if (jobHandle_) {
            CloseHandle(jobHandle_);
            jobHandle_ = nullptr;
        }
        if (singleInstanceMutex_) {
            CloseHandle(singleInstanceMutex_);
            singleInstanceMutex_ = nullptr;
        }
    }

    int Run(int showCmd) {
        // 支持热更新重启时等待旧进程完全退出，再争夺单实例互斥锁
        if (waitPid_ != 0) {
            HANDLE oldProc = OpenProcess(SYNCHRONIZE, FALSE, waitPid_);
            if (oldProc) {
                WaitForSingleObject(oldProc, 12000);
                CloseHandle(oldProc);
            }
        }

        // 单实例互斥：若已有窗口运行则立即还原并置顶，绝不重复起进程
        singleInstanceMutex_ = CreateMutexW(nullptr, FALSE, kMutexName);
        if (singleInstanceMutex_ && GetLastError() == ERROR_ALREADY_EXISTS) {
            ActivateExistingWindow();
            return 0;
        }

        // 配置环境变量供子后端继承
        SetEnvironmentVariableW(L"PYTHONUNBUFFERED", L"1");
        SetEnvironmentVariableW(L"PYTHONUTF8", L"1");
        SetEnvironmentVariableW(L"SIWX_NATIVE_SHELL", L"1");

        // 创建 Win32 Job Object（壳关闭即彻底终止后端进程树，零僵尸）
        CreateBackendJobObject();

        // 注册并创建原生高 DPI 窗口
        if (!CreateMainWindow(showCmd)) {
            return 1;
        }

        // 启动本地后端并拉起 WebView2 宿主
        StartBackend();
        InitializeWebView2();

        // 标准 Win32 消息循环
        MSG msg{};
        while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
        return static_cast<int>(msg.wParam);
    }

private:
    static void ActivateExistingWindow() {
        HWND existing = nullptr;
        for (int i = 0; i < 15; ++i) {
            existing = FindWindowW(kWindowClassName, nullptr);
            if (existing) break;
            Sleep(80);
        }
        if (!existing) return;
        if (IsIconic(existing)) {
            ShowWindow(existing, SW_RESTORE);
        } else {
            ShowWindow(existing, SW_SHOW);
        }
        BringWindowToTop(existing);
        SetForegroundWindow(existing);
    }

    void CreateBackendJobObject() {
        jobHandle_ = CreateJobObjectW(nullptr, nullptr);
        if (!jobHandle_) return;
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION info{};
        // 允许自动更新安装器通过 CREATE_BREAKAWAY_FROM_JOB 脱离当前 Job，避免升级关闭壳进程时连坐强杀 setup.exe
        info.BasicLimitInformation.LimitFlags =
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK;
        SetInformationJobObject(jobHandle_, JobObjectExtendedLimitInformation, &info, sizeof(info));
    }

    bool CreateMainWindow(int showCmd) {
        WNDCLASSEXW wc{};
        wc.cbSize = sizeof(wc);
        wc.style = CS_HREDRAW | CS_VREDRAW;
        wc.lpfnWndProc = StaticWndProc;
        wc.hInstance = instance_;
        wc.hIcon = LoadIconW(instance_, MAKEINTRESOURCEW(IDI_APP_ICON));
        wc.hIconSm = static_cast<HICON>(LoadImageW(
            instance_, MAKEINTRESOURCEW(IDI_APP_ICON), IMAGE_ICON,
            GetSystemMetrics(SM_CXSMICON), GetSystemMetrics(SM_CYSMICON), LR_DEFAULTCOLOR));
        wc.hCursor = LoadCursorW(nullptr, IDC_ARROW);
        bgBrush_ = CreateSolidBrush(bgColor_);
        // WM_ERASEBKGND 已接管背景填充，此处不绑定类画刷，防止主题切换 DeleteObject(bgBrush_) 后残留悬空句柄
        wc.hbrBackground = nullptr;
        wc.lpszClassName = kWindowClassName;

        if (!RegisterClassExW(&wc)) {
            return false;
        }

        // 恢复上次窗口状态（带多屏拔出防越界保护）或按 DIP 逻辑坐标精准居中
        const WindowState saved = LoadWindowState(windowStateFile_);
        RECT rect = ComputeDefaultWindowRect();
        bool startMaximized = false;
        if (saved.valid) {
            RECT candidate{saved.x, saved.y, saved.x + saved.width, saved.y + saved.height};
            if (IsRectVisibleOnAnyMonitor(candidate)) {
                rect = ClampRectToMonitor(candidate);
                startMaximized = saved.maximized;
            }
            zoomFactor_ = saved.zoom;
        }
        lastNormalRect_ = rect;

        hwnd_ = CreateWindowExW(
            0,
            kWindowClassName,
            kWindowTitle,
            WS_OVERLAPPEDWINDOW,
            rect.left,
            rect.top,
            rect.right - rect.left,
            rect.bottom - rect.top,
            nullptr,
            nullptr,
            instance_,
            this);
        if (!hwnd_) {
            return false;
        }

        ApplyDwmTitlebarTheme(darkTheme_, bgColor_);

        const int finalShow = startMaximized ? SW_SHOWMAXIMIZED : (showCmd == SW_HIDE ? SW_SHOWNORMAL : showCmd);
        ShowWindow(hwnd_, finalShow);
        UpdateWindow(hwnd_);
        return true;
    }

    void ApplyDwmTitlebarTheme(bool dark, COLORREF bgColor) {
        darkTheme_ = dark;
        bgColor_ = bgColor;

        if (bgBrush_) {
            DeleteObject(bgBrush_);
        }
        bgBrush_ = CreateSolidBrush(bgColor_);

        if (hwnd_) {
            const BOOL useDark = dark ? TRUE : FALSE;
            if (FAILED(DwmSetWindowAttribute(hwnd_, kDwmwaUseImmersiveDarkMode, &useDark, sizeof(useDark)))) {
                DwmSetWindowAttribute(hwnd_, kDwmwaUseImmersiveDarkModeLegacy, &useDark, sizeof(useDark));
            }
            // Win11 沉浸式标题栏色与文字色同步（Win10 静默忽略不支持的属性）
            DwmSetWindowAttribute(hwnd_, kDwmwaCaptionColor, &bgColor_, sizeof(bgColor_));
            const COLORREF textColor = dark ? kDarkTextColor : kLightTextColor;
            DwmSetWindowAttribute(hwnd_, kDwmwaTextColor, &textColor, sizeof(textColor));
            InvalidateRect(hwnd_, nullptr, FALSE);
        }

        if (controller_) {
            if (auto ctrl2 = controller_.As<ICoreWebView2Controller2>()) {
                COREWEBVIEW2_COLOR wvBg{};
                wvBg.A = 255;
                wvBg.R = GetRValue(bgColor_);
                wvBg.G = GetGValue(bgColor_);
                wvBg.B = GetBValue(bgColor_);
                ctrl2->put_DefaultBackgroundColor(wvBg);
            }
        }
    }

    // ── 后端生命周期管理 ────────────────────────────────────────────────

    HANDLE OpenBackendLogHandle() {
        std::error_code ec;
        fs::create_directories(logDir_, ec);

        // 单日志超过 5 MB 时轮转为 .old，避免长期运行无限膨胀（显式检查 ec 防止 file_size 返回 uintmax_t(-1) 误判）
        if (fs::exists(logFile_, ec) && !ec) {
            const auto sz = fs::file_size(logFile_, ec);
            if (!ec && sz > 5 * 1024 * 1024) {
                fs::path rotated = logDir_ / L"win_app_backend.log.old";
                fs::remove(rotated, ec);
                fs::rename(logFile_, rotated, ec);
            }
        }

        SECURITY_ATTRIBUTES sa{};
        sa.nLength = sizeof(sa);
        sa.bInheritHandle = TRUE;

        HANDLE hLog = CreateFileW(
            logFile_.c_str(),
            FILE_APPEND_DATA | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            &sa,
            OPEN_ALWAYS,
            FILE_ATTRIBUTE_NORMAL,
            nullptr);
        if (hLog != INVALID_HANDLE_VALUE) {
            LARGE_INTEGER zero{};
            SetFilePointerEx(hLog, zero, nullptr, FILE_END);
        }
        return hLog;
    }

    void StartBackend() {
        ++backendGeneration_;
        StopBackend();
        backendReady_ = false;
        backendMissing_ = false;
        backendCrashShown_ = false;
        backendSpec_ = ResolveBackendSpec();

        if (!backendSpec_.found) {
            backendMissing_ = true;
            ShowRecoveryPage(
                L"未找到本地后端程序",
                L"未在安装目录中找到 siwx-backend\\siwx-backend.exe（或源码运行环境 run.py），请重新安装客户端。",
                logFile_.wstring());
            return;
        }

        serverPort_ = FindFreeLoopbackPort();
        std::vector<std::wstring> args = backendSpec_.baseArgs;
        args.push_back(L"serve");
        args.push_back(L"--no-open");
        args.push_back(L"--host");
        args.push_back(L"127.0.0.1");
        args.push_back(L"--port");
        args.push_back(std::to_wstring(serverPort_));

        std::wstring cmdLineStr = BuildCommandLine(backendSpec_.executable, args);
        std::vector<wchar_t> cmdBuf(cmdLineStr.begin(), cmdLineStr.end());
        cmdBuf.push_back(L'\0');

        HANDLE hLog = OpenBackendLogHandle();
        SECURITY_ATTRIBUTES nulSa{};
        nulSa.nLength = sizeof(nulSa);
        nulSa.bInheritHandle = TRUE;
        HANDLE hNul = CreateFileW(
            L"NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, &nulSa, OPEN_EXISTING, 0, nullptr);

        STARTUPINFOW si{};
        si.cb = sizeof(si);
        si.dwFlags = STARTF_USESHOWWINDOW;
        si.wShowWindow = SW_HIDE;
        if (hLog != INVALID_HANDLE_VALUE) {
            si.dwFlags |= STARTF_USESTDHANDLES;
            si.hStdOutput = hLog;
            si.hStdError = hLog;
            si.hStdInput = (hNul != INVALID_HANDLE_VALUE) ? hNul : GetStdHandle(STD_INPUT_HANDLE);
        }

        PROCESS_INFORMATION pi{};
        const BOOL ok = CreateProcessW(
            backendSpec_.executable.c_str(),
            cmdBuf.data(),
            nullptr,
            nullptr,
            (hLog != INVALID_HANDLE_VALUE) ? TRUE : FALSE,
            CREATE_NO_WINDOW | CREATE_SUSPENDED,
            nullptr,
            backendSpec_.workingDir.c_str(),
            &si,
            &pi);

        if (hLog != INVALID_HANDLE_VALUE) CloseHandle(hLog);
        if (hNul != INVALID_HANDLE_VALUE) CloseHandle(hNul);

        if (!ok) {
            const DWORD err = GetLastError();
            ShowRecoveryPage(
                L"本地后端启动失败",
                L"系统未能启动后端服务（Win32 错误码 " + std::to_wstring(err) + L"），请查看日志或点击下方按钮重试。",
                logFile_.wstring());
            return;
        }

        if (jobHandle_) {
            AssignProcessToJobObject(jobHandle_, pi.hProcess);
        }
        ResumeThread(pi.hThread);
        CloseHandle(pi.hThread);

        backendProcess_ = pi.hProcess;
        backendStartTick_ = GetTickCount64();

        if (webView_) {
            ShowSplashPage(L"正在唤醒本地微信记忆库…");
        }
        if (hwnd_) {
            KillTimer(hwnd_, kTimerIdBackendWatch);
            SetTimer(hwnd_, kTimerIdHealthPoll, kHealthPollIntervalMs, nullptr);
        }
    }

    void StopBackend() {
        if (hwnd_) {
            KillTimer(hwnd_, kTimerIdHealthPoll);
            KillTimer(hwnd_, kTimerIdBackendWatch);
        }
        if (backendProcess_) {
            if (WaitForSingleObject(backendProcess_, 0) == WAIT_TIMEOUT) {
                TerminateProcess(backendProcess_, 0);
                WaitForSingleObject(backendProcess_, 2000);
            }
            CloseHandle(backendProcess_);
            backendProcess_ = nullptr;
        }
    }

    void JoinProbeThread() {
        if (probeThread_.joinable()) {
            probeThread_.join();
        }
    }

    void OnHealthPollTimer() {
        if (shuttingDown_ || backendReady_ || !backendProcess_) return;

        // 进程已提前退出 → 立刻展示恢复页面
        if (WaitForSingleObject(backendProcess_, 0) == WAIT_OBJECT_0) {
            DWORD exitCode = 0;
            GetExitCodeProcess(backendProcess_, &exitCode);
            KillTimer(hwnd_, kTimerIdHealthPoll);
            ShowRecoveryPage(
                L"后端服务意外退出",
                L"本地服务在启动阶段异常终止（退出码 " + std::to_wstring(exitCode) + L"），请点击「打开日志目录」排查或一键重启。",
                logFile_.wstring());
            return;
        }

        if (GetTickCount64() - backendStartTick_ > kBackendStartTimeoutMs) {
            KillTimer(hwnd_, kTimerIdHealthPoll);
            ShowRecoveryPage(
                L"本地服务启动超时",
                L"等待本地服务响应已超过 25 秒，可能被安全软件拦截或端口异常。请查看日志后重试。",
                logFile_.wstring());
            return;
        }

        // 异步线程发起 /api/health 探测，绝不卡死 UI 消息循环
        bool expected = false;
        if (!probeInFlight_.compare_exchange_strong(expected, true)) {
            return;
        }
        JoinProbeThread();
        const uint16_t port = serverPort_;
        const uint64_t gen = backendGeneration_.load();
        HWND targetHwnd = hwnd_;
        probeThread_ = std::thread([this, port, gen, targetHwnd]() {
            const bool ok = ProbeBackendHealth(port);
            if (!shuttingDown_ && targetHwnd) {
                PostMessageW(
                    targetHwnd,
                    ok ? kMsgBackendReady : kMsgBackendProbeDone,
                    static_cast<WPARAM>(gen),
                    0);
            }
            probeInFlight_ = false;
        });
    }

    void OnBackendReady(uint64_t gen) {
        if (shuttingDown_ || backendReady_ || gen != backendGeneration_.load()) return;
        backendReady_ = true;
        KillTimer(hwnd_, kTimerIdHealthPoll);
        SetTimer(hwnd_, kTimerIdBackendWatch, kBackendWatchIntervalMs, nullptr);
        if (webView_) {
            const std::wstring url = L"http://127.0.0.1:" + std::to_wstring(serverPort_) + L"/";
            webView_->Navigate(url.c_str());
        }
    }

    void OnBackendWatchTimer() {
        if (shuttingDown_ || !backendReady_ || !backendProcess_ || backendCrashShown_) return;
        if (WaitForSingleObject(backendProcess_, 0) == WAIT_OBJECT_0) {
            DWORD exitCode = 0;
            GetExitCodeProcess(backendProcess_, &exitCode);
            backendCrashShown_ = true;
            backendReady_ = false;
            KillTimer(hwnd_, kTimerIdBackendWatch);
            ShowRecoveryPage(
                L"后端服务意外停止",
                L"本地服务在运行期间意外退出（退出码 " + std::to_wstring(exitCode) + L"）。点击下方「一键重启服务」即可立即恢复使用。",
                logFile_.wstring());
        }
    }

    // ── 无 WebView2 Runtime 平滑降级通道 ────────────────────────────────

    void FallbackToDesktopWinMode(HRESULT hr) {
        if (fallbackTriggered_) return;
        fallbackTriggered_ = true;
        shuttingDown_ = true;
        JoinProbeThread();

        // 先停止当前受 Job 管控的 --no-open 后端，并销毁 Job，防止退出壳时误杀降级进程
        StopBackend();
        if (jobHandle_) {
            CloseHandle(jobHandle_);
            jobHandle_ = nullptr;
        }
        if (singleInstanceMutex_) {
            CloseHandle(singleInstanceMutex_);
            singleInstanceMutex_ = nullptr;
        }

        if (hwnd_) {
            ShowWindow(hwnd_, SW_HIDE);
        }

        const bool missingRuntime = (hr == HRESULT_FROM_WIN32(ERROR_FILE_NOT_FOUND));
        const std::wstring tip = missingRuntime
            ? L"检测到本机尚未安装 Microsoft Edge WebView2 运行时，将自动切换为浏览器独立窗口模式为您打开「微信记忆」。\n\n"
              L"提示：安装系统组件 WebView2 Runtime 后，下次打开即可获得更轻快的原生桌面窗口体验。"
            : L"原生 WebView2 窗口初始化未就绪，已自动切换为浏览器独立窗口模式打开「微信记忆」。";

        MessageBoxW(nullptr, tip.c_str(), kWindowTitle, MB_OK | MB_ICONINFORMATION | MB_SETFOREGROUND);

        // 独立拉起 siwx-backend.exe（走 desktop_win.py 的 Edge/Chrome --app 兜底通道）
        BackendLaunchSpec spec = ResolveBackendSpec();
        if (spec.found) {
            std::vector<std::wstring> args = spec.baseArgs;
            args.push_back(L"serve");
            args.push_back(L"--desktop");
            std::wstring cmdLineStr = BuildCommandLine(spec.executable, args);
            std::vector<wchar_t> cmdBuf(cmdLineStr.begin(), cmdLineStr.end());
            cmdBuf.push_back(L'\0');

            STARTUPINFOW si{};
            si.cb = sizeof(si);
            si.dwFlags = STARTF_USESHOWWINDOW;
            si.wShowWindow = SW_HIDE;
            PROCESS_INFORMATION pi{};
            if (CreateProcessW(
                    spec.executable.c_str(),
                    cmdBuf.data(),
                    nullptr,
                    nullptr,
                    FALSE,
                    CREATE_NO_WINDOW | DETACHED_PROCESS,
                    nullptr,
                    spec.workingDir.c_str(),
                    &si,
                    &pi)) {
                CloseHandle(pi.hThread);
                CloseHandle(pi.hProcess);
            }
        }
        PostQuitMessage(0);
    }

    // ── WebView2 初始化与前端桥接 ───────────────────────────────────────

    void InitializeWebView2() {
        std::error_code ec;
        fs::create_directories(webviewProfileDir_, ec);

        auto envHandler = MakeCallback<
            ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler,
            HRESULT,
            ICoreWebView2Environment*>(
            [this](HRESULT result, ICoreWebView2Environment* env) -> HRESULT {
                if (shuttingDown_) return S_OK;
                if (FAILED(result) || !env) {
                    FallbackToDesktopWinMode(result);
                    return S_OK;
                }
                webviewEnv_.Attach(env);
                env->AddRef();

                auto ctrlHandler = MakeCallback<
                    ICoreWebView2CreateCoreWebView2ControllerCompletedHandler,
                    HRESULT,
                    ICoreWebView2Controller*>(
                    [this](HRESULT ctrlHr, ICoreWebView2Controller* controller) -> HRESULT {
                        if (shuttingDown_) return S_OK;
                        if (FAILED(ctrlHr) || !controller) {
                            FallbackToDesktopWinMode(ctrlHr);
                            return S_OK;
                        }
                        OnWebViewControllerCreated(controller);
                        return S_OK;
                    });

                const HRESULT hrCreate = env->CreateCoreWebView2Controller(hwnd_, ctrlHandler.Get());
                if (FAILED(hrCreate)) {
                    FallbackToDesktopWinMode(hrCreate);
                }
                return S_OK;
            });

        const HRESULT hr = CreateCoreWebView2EnvironmentWithOptions(
            nullptr,
            webviewProfileDir_.c_str(),
            nullptr,
            envHandler.Get());
        if (FAILED(hr)) {
            FallbackToDesktopWinMode(hr);
        }
    }

    void OnWebViewControllerCreated(ICoreWebView2Controller* controller) {
        controller_.Attach(controller);
        controller->AddRef();

        ComPtr<ICoreWebView2> wv;
        if (FAILED(controller_->get_CoreWebView2(wv.ReleaseAndGetAddressOf())) || !wv) {
            FallbackToDesktopWinMode(E_FAIL);
            return;
        }
        webView_ = std::move(wv);

        // 同步背景色避免缩放露白边，并铺满客户区
        ApplyDwmTitlebarTheme(darkTheme_, bgColor_);
        ResizeWebView();
        controller_->put_IsVisible(TRUE);
        controller_->put_ZoomFactor(zoomFactor_);

        // 精简 WebView2 原生交互配置
        ComPtr<ICoreWebView2Settings> settings;
        if (SUCCEEDED(webView_->get_Settings(settings.ReleaseAndGetAddressOf())) && settings) {
            settings->put_IsScriptEnabled(TRUE);
            settings->put_IsWebMessageEnabled(TRUE);
            settings->put_AreDefaultScriptDialogsEnabled(TRUE);
            settings->put_IsStatusBarEnabled(FALSE);
            settings->put_AreDefaultContextMenusEnabled(TRUE);
            settings->put_IsZoomControlEnabled(TRUE);
        }

        // 文档创建前注入桌面端标识 + 主题变更自动同步兜底
        const wchar_t* initScript =
            L"(function(){"
            L"try{"
            L"document.documentElement.classList.add('desktop-app','win-app');"
            L"window.SIWX_DESKTOP={platform:'win32',nativeShell:true};"
            L"function _syncTheme(){"
            L"try{"
            L"var t=document.documentElement.getAttribute('data-theme')||'light';"
            L"var bg=(t==='dark')?'#131412':'#f6f6f4';"
            L"if(window.chrome&&window.chrome.webview){"
            L"window.chrome.webview.postMessage({type:'theme',theme:t,bg:bg});"
            L"}"
            L"}catch(e){}"
            L"}"
            L"var obs=new MutationObserver(_syncTheme);"
            L"obs.observe(document.documentElement,{attributes:true,attributeFilter:['data-theme']});"
            L"document.addEventListener('DOMContentLoaded',_syncTheme);"
            L"}catch(e){}"
            L"})();";
        webView_->AddScriptToExecuteOnDocumentCreated(initScript, nullptr);

        // 1. 监听前端 WebMessage（主题同步 + 恢复页原生操作）
        EventRegistrationToken msgToken{};
        auto msgHandler = MakeCallback<
            ICoreWebView2WebMessageReceivedEventHandler,
            ICoreWebView2*,
            ICoreWebView2WebMessageReceivedEventArgs*>(
            [this](ICoreWebView2* sender, ICoreWebView2WebMessageReceivedEventArgs* args) -> HRESULT {
                (void)sender;
                if (!args) return S_OK;
                LPWSTR sourceW = nullptr;
                if (SUCCEEDED(args->get_Source(&sourceW)) && sourceW) {
                    const std::wstring source(sourceW);
                    CoTaskMemFree(sourceW);
                    if (!IsAllowedInAppUri(source)) {
                        return S_OK;
                    }
                }
                LPWSTR rawJsonW = nullptr;
                if (FAILED(args->get_WebMessageAsJson(&rawJsonW)) || !rawJsonW) {
                    return S_OK;
                }
                const std::string json = UnwrapIfQuotedJson(WideToUtf8(rawJsonW));
                CoTaskMemFree(rawJsonW);
                HandleWebMessage(json);
                return S_OK;
            });
        webView_->add_WebMessageReceived(msgHandler.Get(), &msgToken);

        // 2. 拦截顶层外部导航，交给系统默认浏览器打开
        EventRegistrationToken navToken{};
        auto navHandler = MakeCallback<
            ICoreWebView2NavigationStartingEventHandler,
            ICoreWebView2*,
            ICoreWebView2NavigationStartingEventArgs*>(
            [this](ICoreWebView2* sender, ICoreWebView2NavigationStartingEventArgs* args) -> HRESULT {
                (void)sender;
                if (!args) return S_OK;
                LPWSTR uriW = nullptr;
                if (SUCCEEDED(args->get_Uri(&uriW)) && uriW) {
                    const std::wstring uri(uriW);
                    CoTaskMemFree(uriW);
                    if (!IsAllowedInAppUri(uri)) {
                        args->put_Cancel(TRUE);
                        OpenExternalUrl(uri);
                    }
                }
                return S_OK;
            });
        webView_->add_NavigationStarting(navHandler.Get(), &navToken);

        // 3. 拦截新窗口请求（target="_blank" / window.open）
        EventRegistrationToken newWinToken{};
        auto newWinHandler = MakeCallback<
            ICoreWebView2NewWindowRequestedEventHandler,
            ICoreWebView2*,
            ICoreWebView2NewWindowRequestedEventArgs*>(
            [this](ICoreWebView2* sender, ICoreWebView2NewWindowRequestedEventArgs* args) -> HRESULT {
                (void)sender;
                if (!args) return S_OK;
                LPWSTR uriW = nullptr;
                if (SUCCEEDED(args->get_Uri(&uriW)) && uriW) {
                    const std::wstring uri(uriW);
                    CoTaskMemFree(uriW);
                    args->put_Handled(TRUE);
                    if (IsAllowedInAppUri(uri)) {
                        if (webView_) webView_->Navigate(uri.c_str());
                    } else {
                        OpenExternalUrl(uri);
                    }
                }
                return S_OK;
            });
        webView_->add_NewWindowRequested(newWinHandler.Get(), &newWinToken);

        // 4. 拦截快捷键：Ctrl+ / Ctrl- / Ctrl+0 受限平滑缩放 + F5/Ctrl+R 刷新
        EventRegistrationToken accelToken{};
        auto accelHandler = MakeCallback<
            ICoreWebView2AcceleratorKeyPressedEventHandler,
            ICoreWebView2Controller*,
            ICoreWebView2AcceleratorKeyPressedEventArgs*>(
            [this](ICoreWebView2Controller* sender, ICoreWebView2AcceleratorKeyPressedEventArgs* args) -> HRESULT {
                (void)sender;
                if (!args) return S_OK;
                COREWEBVIEW2_KEY_EVENT_KIND kind{};
                if (FAILED(args->get_KeyEventKind(&kind))) return S_OK;
                if (kind != COREWEBVIEW2_KEY_EVENT_KIND_KEY_DOWN &&
                    kind != COREWEBVIEW2_KEY_EVENT_KIND_SYSTEM_KEY_DOWN) {
                    return S_OK;
                }
                UINT vk = 0;
                if (FAILED(args->get_VirtualKey(&vk))) return S_OK;

                const bool ctrl = (GetKeyState(VK_CONTROL) & 0x8000) != 0;
                const bool alt = (GetKeyState(VK_MENU) & 0x8000) != 0;
                if (ctrl && !alt) {
                    if (vk == VK_OEM_PLUS || vk == VK_ADD) {
                        SetZoomClamped(zoomFactor_ + kZoomStep);
                        args->put_Handled(TRUE);
                    } else if (vk == VK_OEM_MINUS || vk == VK_SUBTRACT) {
                        SetZoomClamped(zoomFactor_ - kZoomStep);
                        args->put_Handled(TRUE);
                    } else if (vk == '0' || vk == VK_NUMPAD0) {
                        SetZoomClamped(1.0);
                        args->put_Handled(TRUE);
                    } else if (vk == 'R') {
                        if (webView_) webView_->Reload();
                        args->put_Handled(TRUE);
                    }
                } else if (!ctrl && !alt && vk == VK_F5) {
                    if (webView_) webView_->Reload();
                    args->put_Handled(TRUE);
                }
                return S_OK;
            });
        controller_->add_AcceleratorKeyPressed(accelHandler.Get(), &accelToken);

        // 5. 监听缩放事件，确保 Ctrl+滚轮 也严格限制在 [0.8, 1.5]
        EventRegistrationToken zoomToken{};
        auto zoomHandler = MakeCallback<
            ICoreWebView2ZoomFactorChangedEventHandler,
            ICoreWebView2Controller*,
            IUnknown*>(
            [this](ICoreWebView2Controller* sender, IUnknown* args) -> HRESULT {
                (void)args;
                if (!sender || adjustingZoom_) return S_OK;
                double z = 1.0;
                if (SUCCEEDED(sender->get_ZoomFactor(&z))) {
                    const double clamped = std::clamp(z, kMinZoomFactor, kMaxZoomFactor);
                    zoomFactor_ = clamped;
                    if (std::fabs(clamped - z) > 0.001) {
                        adjustingZoom_ = true;
                        sender->put_ZoomFactor(clamped);
                        adjustingZoom_ = false;
                    }
                }
                return S_OK;
            });
        controller_->add_ZoomFactorChanged(zoomHandler.Get(), &zoomToken);

        // 6. 渲染进程意外崩溃时自动重载主界面
        EventRegistrationToken crashToken{};
        auto crashHandler = MakeCallback<
            ICoreWebView2ProcessFailedEventHandler,
            ICoreWebView2*,
            ICoreWebView2ProcessFailedEventArgs*>(
            [this](ICoreWebView2* sender, ICoreWebView2ProcessFailedEventArgs* args) -> HRESULT {
                (void)sender;
                if (!args) return S_OK;
                COREWEBVIEW2_PROCESS_FAILED_KIND kind{};
                if (SUCCEEDED(args->get_ProcessFailedKind(&kind)) &&
                    kind == COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED) {
                    if (webView_ && backendReady_) {
                        webView_->Reload();
                    }
                }
                return S_OK;
            });
        webView_->add_ProcessFailed(crashHandler.Get(), &crashToken);

        // 根据当前后端状态显示初始页面（已就绪则直达主界面，否则渲染原生 Splash）
        if (backendReady_) {
            const std::wstring url = L"http://127.0.0.1:" + std::to_wstring(serverPort_) + L"/";
            webView_->Navigate(url.c_str());
        } else if (backendMissing_) {
            ShowRecoveryPage(
                L"未找到本地后端程序",
                L"未在安装目录中找到 siwx-backend\\siwx-backend.exe（或源码运行环境 run.py），请重新安装客户端。",
                logFile_.wstring());
        } else if (backendCrashShown_) {
            ShowRecoveryPage(
                L"后端服务意外停止",
                L"本地服务未能正常保持运行，请查看日志或点击下方按钮重试。",
                logFile_.wstring());
        } else {
            ShowSplashPage(L"正在唤醒本地微信记忆库…");
        }
    }

    void SetZoomClamped(double target) {
        const double clamped = std::clamp(target, kMinZoomFactor, kMaxZoomFactor);
        zoomFactor_ = std::round(clamped * 100.0) / 100.0;
        if (controller_) {
            adjustingZoom_ = true;
            controller_->put_ZoomFactor(zoomFactor_);
            adjustingZoom_ = false;
        }
    }

    void ShowSplashPage(const std::wstring& statusText) {
        if (!webView_) return;
        const std::wstring html = BuildSplashHtml(darkTheme_, statusText);
        webView_->NavigateToString(html.c_str());
    }

    void ShowRecoveryPage(const std::wstring& title, const std::wstring& detail, const std::wstring& logPath) {
        if (!webView_) return;
        const std::wstring html = BuildRecoveryHtml(darkTheme_, title, detail, logPath);
        webView_->NavigateToString(html.c_str());
    }

    void HandleWebMessage(const std::string& json) {
        std::string type;
        if (!ExtractJsonStringField(json, "type", type)) return;

        if (type == "theme") {
            std::string theme;
            ExtractJsonStringField(json, "theme", theme);
            const bool isDark = (theme == "dark");
            COLORREF bg = isDark ? kDarkBgColor : kLightBgColor;
            std::string bgHex;
            if (ExtractJsonStringField(json, "bg", bgHex)) {
                ParseHexColor(bgHex, bg);
            }
            if (isDark != darkTheme_ || bg != bgColor_) {
                ApplyDwmTitlebarTheme(isDark, bg);
            }
            return;
        }

        if (type == "restart_backend") {
            StartBackend();
            return;
        }

        if (type == "open_logs") {
            std::error_code ec;
            fs::create_directories(logDir_, ec);
            ShellExecuteW(hwnd_, L"open", logDir_.c_str(), nullptr, nullptr, SW_SHOWNORMAL);
            return;
        }

        if (type == "open_external") {
            std::string url;
            if (ExtractJsonStringField(json, "url", url) && !url.empty()) {
                OpenExternalUrl(Utf8ToWide(url));
            }
        }
    }

    bool IsAllowedInAppUri(const std::wstring& uri) const {
        const std::wstring lower = ToLowerW(uri);
        if (lower.rfind(L"about:", 0) == 0 ||
            lower.rfind(L"data:", 0) == 0 ||
            lower.rfind(L"blob:", 0) == 0) {
            return true;
        }
        const std::wstring prefix1 = L"http://127.0.0.1:" + std::to_wstring(serverPort_);
        const std::wstring prefix2 = L"http://localhost:" + std::to_wstring(serverPort_);
        auto matchesOrigin = [&](const std::wstring& prefix) {
            if (lower.rfind(prefix, 0) != 0) return false;
            if (lower.size() == prefix.size()) return true;
            const wchar_t ch = lower[prefix.size()];
            return ch == L'/' || ch == L'?' || ch == L'#';
        };
        return matchesOrigin(prefix1) || matchesOrigin(prefix2);
    }

    void OpenExternalUrl(const std::wstring& uri) const {
        const std::wstring lower = ToLowerW(uri);
        if (lower.rfind(L"http://", 0) == 0 ||
            lower.rfind(L"https://", 0) == 0 ||
            lower.rfind(L"mailto:", 0) == 0) {
            ShellExecuteW(hwnd_, L"open", uri.c_str(), nullptr, nullptr, SW_SHOWNORMAL);
        }
    }

    void ResizeWebView() {
        if (!controller_ || !hwnd_) return;
        RECT bounds{};
        GetClientRect(hwnd_, &bounds);
        controller_->put_Bounds(bounds);
    }

    void UpdateNormalRectCache() {
        if (!hwnd_ || IsIconic(hwnd_) || IsZoomed(hwnd_)) return;
        RECT rc{};
        if (GetWindowRect(hwnd_, &rc)) {
            if (rc.right - rc.left >= 400 && rc.bottom - rc.top >= 300) {
                lastNormalRect_ = rc;
            }
        }
    }

    // ── Win32 窗口过程 ──────────────────────────────────────────────────

    static LRESULT CALLBACK StaticWndProc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
        NativeShellApp* app = nullptr;
        if (msg == WM_NCCREATE) {
            auto* cs = reinterpret_cast<CREATESTRUCTW*>(lParam);
            app = reinterpret_cast<NativeShellApp*>(cs->lpCreateParams);
            SetWindowLongPtrW(hwnd, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(app));
            if (app) app->hwnd_ = hwnd;
        } else {
            app = reinterpret_cast<NativeShellApp*>(GetWindowLongPtrW(hwnd, GWLP_USERDATA));
        }
        if (app) {
            return app->WndProc(hwnd, msg, wParam, lParam);
        }
        return DefWindowProcW(hwnd, msg, wParam, lParam);
    }

    LRESULT WndProc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
        switch (msg) {
            case WM_SIZE:
                ResizeWebView();
                if (wParam == SIZE_RESTORED) {
                    UpdateNormalRectCache();
                }
                return 0;

            case WM_MOVE:
                UpdateNormalRectCache();
                return 0;

            case WM_GETMINMAXINFO: {
                auto* mmi = reinterpret_cast<MINMAXINFO*>(lParam);
                const UINT dpi = GetWindowDpiSafe(hwnd);
                int minW = DipToPx(kMinWidthDip, dpi);
                int minH = DipToPx(kMinHeightDip, dpi);
                // 防止超小屏幕上最小尺寸反超工作区
                HMONITOR mon = MonitorFromWindow(hwnd, MONITOR_DEFAULTTOPRIMARY);
                MONITORINFO mi{};
                mi.cbSize = sizeof(mi);
                if (mon && GetMonitorInfoW(mon, &mi)) {
                    const int waW = static_cast<int>(mi.rcWork.right - mi.rcWork.left);
                    const int waH = static_cast<int>(mi.rcWork.bottom - mi.rcWork.top);
                    minW = std::min(minW, static_cast<int>(waW * kWorkAreaClampRatio));
                    minH = std::min(minH, static_cast<int>(waH * kWorkAreaClampRatio));
                }
                mmi->ptMinTrackSize.x = minW;
                mmi->ptMinTrackSize.y = minH;
                return 0;
            }

            case WM_DPICHANGED: {
                const auto* suggested = reinterpret_cast<const RECT*>(lParam);
                if (suggested) {
                    SetWindowPos(
                        hwnd,
                        nullptr,
                        suggested->left,
                        suggested->top,
                        suggested->right - suggested->left,
                        suggested->bottom - suggested->top,
                        SWP_NOZORDER | SWP_NOACTIVATE);
                    ResizeWebView();
                }
                return 0;
            }

            case WM_ERASEBKGND: {
                HDC hdc = reinterpret_cast<HDC>(wParam);
                RECT rc{};
                GetClientRect(hwnd, &rc);
                FillRect(hdc, &rc, bgBrush_);
                return 1;
            }

            case WM_TIMER:
                if (wParam == kTimerIdHealthPoll) {
                    OnHealthPollTimer();
                    return 0;
                }
                if (wParam == kTimerIdBackendWatch) {
                    OnBackendWatchTimer();
                    return 0;
                }
                break;

            case kMsgBackendReady:
                OnBackendReady(static_cast<uint64_t>(wParam));
                return 0;

            case kMsgBackendProbeDone:
                return 0;

            case WM_CLOSE: {
                UpdateNormalRectCache();
                const bool isMax = (IsZoomed(hwnd) != FALSE);
                SaveWindowState(windowStateFile_, lastNormalRect_, isMax, GetWindowDpiSafe(hwnd), zoomFactor_);
                shuttingDown_ = true;
                JoinProbeThread();
                StopBackend();
                DestroyWindow(hwnd);
                return 0;
            }

            case WM_DESTROY:
                shuttingDown_ = true;
                JoinProbeThread();
                StopBackend();
                if (controller_) {
                    controller_->Close();
                    controller_.Reset();
                }
                webView_.Reset();
                webviewEnv_.Reset();
                PostQuitMessage(0);
                return 0;

            default:
                break;
        }
        return DefWindowProcW(hwnd, msg, wParam, lParam);
    }

    HINSTANCE instance_ = nullptr;
    DWORD waitPid_ = 0;
    HWND hwnd_ = nullptr;
    HBRUSH bgBrush_ = nullptr;

    HANDLE singleInstanceMutex_ = nullptr;
    HANDLE jobHandle_ = nullptr;
    HANDLE backendProcess_ = nullptr;

    fs::path dataRoot_;
    fs::path logDir_;
    fs::path logFile_;
    fs::path windowStateFile_;
    fs::path webviewProfileDir_;
    BackendLaunchSpec backendSpec_;

    uint16_t serverPort_ = kPreferredPort;
    ULONGLONG backendStartTick_ = 0;
    bool backendReady_ = false;
    bool backendMissing_ = false;
    bool backendCrashShown_ = false;
    bool fallbackTriggered_ = false;
    bool darkTheme_ = false;
    bool adjustingZoom_ = false;
    COLORREF bgColor_ = kLightBgColor;
    double zoomFactor_ = 1.0;
    RECT lastNormalRect_{0, 0, kDefaultWidthDip, kDefaultHeightDip};

    std::atomic<bool> shuttingDown_{false};
    std::atomic<bool> probeInFlight_{false};
    std::atomic<uint64_t> backendGeneration_{0};
    std::thread probeThread_;

    ComPtr<ICoreWebView2Environment> webviewEnv_;
    ComPtr<ICoreWebView2Controller> controller_;
    ComPtr<ICoreWebView2> webView_;
};

DWORD ParseWaitPidFromCmdLine() {
    int argc = 0;
    LPWSTR* argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    if (!argv) return 0;
    DWORD waitPid = 0;
    for (int i = 1; i < argc; ++i) {
        if (wcscmp(argv[i], L"--wait-pid") == 0 && i + 1 < argc) {
            waitPid = static_cast<DWORD>(wcstoul(argv[i + 1], nullptr, 10));
            break;
        }
        if (wcsncmp(argv[i], L"--wait-pid=", 11) == 0) {
            waitPid = static_cast<DWORD>(wcstoul(argv[i] + 11, nullptr, 10));
            break;
        }
    }
    LocalFree(argv);
    return waitPid;
}

}  // namespace

int WINAPI wWinMain(HINSTANCE hInstance, HINSTANCE hPrevInstance, PWSTR lpCmdLine, int nCmdShow) {
    (void)hPrevInstance;
    (void)lpCmdLine;

    EnablePerMonitorV2Dpi();
    SetCurrentProcessExplicitAppUserModelID(kAppUserModelId);

    const HRESULT comHr = CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
    WSADATA wsaData{};
    const bool wsaOk = (WSAStartup(MAKEWORD(2, 2), &wsaData) == 0);

    const DWORD waitPid = ParseWaitPidFromCmdLine();
    int exitCode = 0;
    {
        NativeShellApp app(hInstance, waitPid);
        exitCode = app.Run(nCmdShow);
    }

    if (wsaOk) {
        WSACleanup();
    }
    if (SUCCEEDED(comHr)) {
        CoUninitialize();
    }
    return exitCode;
}
