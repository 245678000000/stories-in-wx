import AppKit
import Darwin
import Foundation
import WebKit

// ── 顶部透明原生拖拽条（支持拖动窗口与双击最大化）────────────────────────
final class TitlebarDragView: NSView {
    override var mouseDownCanMoveWindow: Bool { true }

    override func mouseDown(with event: NSEvent) {
        if event.clickCount == 2 {
            window?.zoom(nil)
            return
        }
        window?.performDrag(with: event)
    }
}

// ── 原生启动过渡遮罩（避免后端启动的 1 秒内白屏）──────────────────────────
final class SplashView: NSView {
    private let statusLabel = NSTextField(labelWithString: "正在唤醒本地微信记忆库…")
    private let spinner = NSProgressIndicator()
    private let retryButton = NSButton(title: "重试连接", target: nil, action: nil)
    var onRetry: (() -> Void)?

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        wantsLayer = true
        updateAppearanceColors()

        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.spacing = 12
        stack.translatesAutoresizingMaskIntoConstraints = false

        let iconView = NSImageView()
        iconView.image = NSApp.applicationIconImage
        iconView.imageScaling = .scaleProportionallyUpOrDown
        iconView.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            iconView.widthAnchor.constraint(equalToConstant: 86),
            iconView.heightAnchor.constraint(equalToConstant: 86),
        ])

        let titleLabel = NSTextField(labelWithString: "微信记忆 · Stories in WX")
        titleLabel.font = NSFont.systemFont(ofSize: 20, weight: .bold)
        titleLabel.textColor = .labelColor

        statusLabel.font = NSFont.systemFont(ofSize: 13, weight: .regular)
        statusLabel.textColor = .secondaryLabelColor

        spinner.style = .spinning
        spinner.controlSize = .small
        spinner.startAnimation(nil)

        retryButton.bezelStyle = .rounded
        retryButton.target = self
        retryButton.action = #selector(handleRetry)
        retryButton.isHidden = true

        stack.addArrangedSubview(iconView)
        stack.addArrangedSubview(titleLabel)
        stack.addArrangedSubview(statusLabel)
        stack.addArrangedSubview(spinner)
        stack.addArrangedSubview(retryButton)

        addSubview(stack)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: centerYAnchor, constant: -16),
        ])
    }

    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }

    override func viewDidChangeEffectiveAppearance() {
        super.viewDidChangeEffectiveAppearance()
        updateAppearanceColors()
    }

    func updateAppearanceColors() {
        let isDark = effectiveAppearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
        layer?.backgroundColor = (isDark
            ? NSColor(calibratedRed: 0.075, green: 0.078, blue: 0.071, alpha: 1.0)
            : NSColor(calibratedRed: 0.965, green: 0.965, blue: 0.957, alpha: 1.0)).cgColor
    }

    func setStatus(_ text: String, failed: Bool = false) {
        statusLabel.stringValue = text
        spinner.isHidden = failed
        if failed { spinner.stopAnimation(nil) } else { spinner.startAnimation(nil) }
        retryButton.isHidden = !failed
    }

    @objc private func handleRetry() {
        setStatus("正在重新唤醒本地服务…", failed: false)
        onRetry?()
    }
}

// ── 端口探测工具：优先使用固定端口 18799（保持 localStorage 持久化），被占时顺延 ──
func isLoopbackPortFree(_ port: UInt16) -> Bool {
    let sock = socket(AF_INET, SOCK_STREAM, 0)
    guard sock >= 0 else { return false }
    defer { close(sock) }

    var reuse: Int32 = 1
    setsockopt(sock, SOL_SOCKET, SO_REUSEADDR, &reuse, socklen_t(MemoryLayout<Int32>.size))

    var addr = sockaddr_in()
    addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
    addr.sin_family = sa_family_t(AF_INET)
    addr.sin_port = port.bigEndian
    addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))

    return withUnsafePointer(to: &addr) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            bind(sock, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) == 0
        }
    }
}

func findPreferredLoopbackPort() -> UInt16 {
    for p in UInt16(18799)...UInt16(18820) {
        if isLoopbackPortFree(p) {
            return p
        }
    }
    let sock = socket(AF_INET, SOCK_STREAM, 0)
    guard sock >= 0 else { return 18799 }
    defer { close(sock) }
    var addr = sockaddr_in()
    addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
    addr.sin_family = sa_family_t(AF_INET)
    addr.sin_port = 0
    addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))
    let ok = withUnsafePointer(to: &addr) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            bind(sock, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) == 0
        }
    }
    guard ok else { return 18799 }
    var bound = sockaddr_in()
    var len = socklen_t(MemoryLayout<sockaddr_in>.size)
    let nameOk = withUnsafeMutablePointer(to: &bound) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            getsockname(sock, $0, &len) == 0
        }
    }
    return nameOk ? UInt16(bigEndian: bound.sin_port) : 18799
}

// ── 主应用代理：管理原生窗口、Python 后端进程、菜单、主题与下载 ───────────
final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate,
    WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler, WKDownloadDelegate
{
    private var window: NSWindow?
    private var webView: WKWebView?
    private var splashView: SplashView?
    private var backendProcess: Process?
    private var backendLogHandle: FileHandle?
    private var serverPort: UInt16 = 18799
    private var pageZoom: CGFloat = 1.0
    private var hasLoadedMainUI = false
    private var hasInitializedUI = false
    private var pollTimer: Timer?
    private var pollDeadline: Date = Date()

    // 读取打包进 Info.plist 的 SIWX 源码根目录与 Python 路径
    private var siwxProjectDir: String {
        (Bundle.main.object(forInfoDictionaryKey: "SIWXProjectDir") as? String)
            ?? (NSHomeDirectory() as NSString).appendingPathComponent(".gemini/antigravity/scratch/SIWX")
    }

    private var siwxDataRoot: String {
        let appSupport = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
        return appSupport.appendingPathComponent("stories-in-wx").path
    }

    private var baseURL: URL {
        URL(string: "http://127.0.0.1:\(serverPort)")!
    }

    func applicationWillFinishLaunching(_ notification: Notification) {
        ensureWindowReady()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        ensureWindowReady()
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        startBackendAndWait()
    }

    // 防止 macOS 在窗口初始化前就投递 reopen 事件导致空指针闪退
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            ensureWindowReady()
            window?.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
        }
        return true
    }

    private func ensureWindowReady() {
        guard !hasInitializedUI else { return }
        hasInitializedUI = true
        setupMainMenu()
        setupWindow()
    }

    func applicationWillTerminate(_ notification: Notification) {
        stopBackend()
    }

    // 点红叉仅隐藏窗口，保留后端常驻（符合 macOS 原生体验，点 Dock 图标秒开）
    func windowShouldClose(_ sender: NSWindow) -> Bool {
        sender.orderOut(nil)
        return false
    }

    // ── 原生菜单栏与快捷键 ───────────────────────────────────────────────
    private func setupMainMenu() {
        let mainMenu = NSMenu()

        // 1. 应用菜单
        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "关于 微信记忆 (Stories in WX)", action: #selector(showAbout), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "打开本地数据目录", action: #selector(openDataFolder), keyEquivalent: "")
        appMenu.addItem(withTitle: "打开完全磁盘访问权限设置…", action: #selector(openFullDiskAccessSettings), keyEquivalent: "")
        appMenu.addItem(withTitle: "在默认浏览器中打开", action: #selector(openInBrowser), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "隐藏 微信记忆", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        let hideOthers = appMenu.addItem(withTitle: "隐藏其他", action: #selector(NSApplication.hideOtherApplications(_:)), keyEquivalent: "h")
        hideOthers.keyEquivalentModifierMask = [.command, .option]
        appMenu.addItem(withTitle: "全部显示", action: #selector(NSApplication.unhideAllApplications(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "退出 微信记忆", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        mainMenu.addItem(appItem)

        // 2. 编辑菜单（确保 WKWebView 内 Cmd+C/V/X/A/Z 完全生效）
        let editItem = NSMenuItem()
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "复制", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        mainMenu.addItem(editItem)

        // 3. 导航菜单（快捷切页）
        let navItem = NSMenuItem()
        let navMenu = NSMenu(title: "前往")
        let routes: [(String, String, String)] = [
            ("聊天查看", "chat", "1"),
            ("朋友圈", "sns", "2"),
            ("统计与年度报告", "stats", "3"),
            ("数据导出", "export", "4"),
            ("设置", "settings", "5"),
        ]
        for (title, route, key) in routes {
            let item = NSMenuItem(title: title, action: #selector(navigateToMenuRoute(_:)), keyEquivalent: key)
            item.representedObject = route
            navMenu.addItem(item)
        }
        navItem.submenu = navMenu
        mainMenu.addItem(navItem)

        // 4. 视图菜单
        let viewItem = NSMenuItem()
        let viewMenu = NSMenu(title: "视图")
        viewMenu.addItem(withTitle: "刷新页面", action: #selector(reloadPage), keyEquivalent: "r")
        let hardReload = viewMenu.addItem(withTitle: "强制重新加载", action: #selector(hardReloadPage), keyEquivalent: "R")
        hardReload.keyEquivalentModifierMask = [.command, .shift]
        viewMenu.addItem(.separator())
        viewMenu.addItem(withTitle: "放大", action: #selector(zoomIn), keyEquivalent: "+")
        viewMenu.addItem(withTitle: "缩小", action: #selector(zoomOut), keyEquivalent: "-")
        viewMenu.addItem(withTitle: "实际大小", action: #selector(zoomReset), keyEquivalent: "0")
        viewMenu.addItem(.separator())
        let fs = viewMenu.addItem(withTitle: "进入/退出全屏", action: #selector(NSWindow.toggleFullScreen(_:)), keyEquivalent: "f")
        fs.keyEquivalentModifierMask = [.command, .control]
        viewItem.submenu = viewMenu
        mainMenu.addItem(viewItem)

        // 5. 窗口菜单
        let winItem = NSMenuItem()
        let winMenu = NSMenu(title: "窗口")
        winMenu.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        winMenu.addItem(withTitle: "缩放", action: #selector(NSWindow.performZoom(_:)), keyEquivalent: "")
        winMenu.addItem(withTitle: "关闭窗口", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        winItem.submenu = winMenu
        mainMenu.addItem(winItem)
        NSApp.windowsMenu = winMenu

        NSApp.mainMenu = mainMenu
    }

    // ── 原生无边框融合窗口与 WKWebView ───────────────────────────────────
    private func setupWindow() {
        let initialRect = NSRect(x: 0, y: 0, width: 1260, height: 820)
        let win = NSWindow(
            contentRect: initialRect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        win.title = "微信记忆 · Stories in WX"
        win.titlebarAppearsTransparent = true
        win.titleVisibility = .hidden
        win.minSize = NSSize(width: 920, height: 620)
        win.isReleasedWhenClosed = false
        win.delegate = self
        win.center()
        win.setFrameAutosaveName("StoriesInWXMainWindow")
        win.backgroundColor = NSColor(calibratedRed: 0.965, green: 0.965, blue: 0.957, alpha: 1.0)
        window = win

        let container = NSView(frame: win.contentView?.bounds ?? initialRect)
        container.autoresizingMask = [.width, .height]
        win.contentView = container

        // 注入桌面端专属标识、Blob 下载原生桥接、主题同步脚本
        let ucc = WKUserContentController()
        ucc.add(self, name: "siwxDownload")
        ucc.add(self, name: "siwxTheme")
        let bridgeJS = """
        (function() {
          document.documentElement.classList.add('mac-app');
          // 同步当前深浅色主题到原生窗口外壳
          function notifyTheme() {
            try {
              var t = document.documentElement.getAttribute('data-theme') || 'light';
              window.webkit.messageHandlers.siwxTheme.postMessage(t);
            } catch (e) {}
          }
          var obs = new MutationObserver(notifyTheme);
          obs.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
          document.addEventListener('DOMContentLoaded', notifyTheme);
          setTimeout(notifyTheme, 200);

          // 拦截 <a download> 的 blob: 链接，交给 macOS 原生保存对话框
          var origClick = HTMLAnchorElement.prototype.click;
          HTMLAnchorElement.prototype.click = function() {
            if (this.hasAttribute('download') && this.href && this.href.indexOf('blob:') === 0) {
              var fname = this.getAttribute('download') || 'export.html';
              fetch(this.href).then(function(r) { return r.blob(); }).then(function(blob) {
                var reader = new FileReader();
                reader.onloadend = function() {
                  var res = String(reader.result || '');
                  var idx = res.indexOf(',');
                  var b64 = idx >= 0 ? res.slice(idx + 1) : res;
                  window.webkit.messageHandlers.siwxDownload.postMessage({
                    filename: fname,
                    base64: b64
                  });
                };
                reader.readAsDataURL(blob);
              }).catch(function() {});
              return;
            }
            return origClick.apply(this, arguments);
          };
        })();
        """
        ucc.addUserScript(WKUserScript(source: bridgeJS, injectionTime: .atDocumentStart, forMainFrameOnly: true))

        let config = WKWebViewConfiguration()
        config.userContentController = ucc
        config.preferences.setValue(true, forKey: "developerExtrasEnabled")

        let wv = WKWebView(frame: container.bounds, configuration: config)
        wv.autoresizingMask = [.width, .height]
        wv.navigationDelegate = self
        wv.uiDelegate = self
        wv.allowsBackForwardNavigationGestures = false
        wv.setValue(false, forKey: "drawsBackground")
        container.addSubview(wv)
        webView = wv

        // 左侧边栏顶部交通灯旁拖拽区（168px 宽 × 38px 高，收起侧栏时也不遮挡顶部控件）
        let sideDrag = TitlebarDragView(frame: .zero)
        sideDrag.translatesAutoresizingMaskIntoConstraints = false
        container.addSubview(sideDrag)
        NSLayoutConstraint.activate([
            sideDrag.topAnchor.constraint(equalTo: container.topAnchor),
            sideDrag.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            sideDrag.widthAnchor.constraint(equalToConstant: 168),
            sideDrag.heightAnchor.constraint(equalToConstant: 38),
        ])

        // 主内容区顶部 14px 隐形边缘拖拽区（便于宽屏任意位置拖动窗口）
        let topStripDrag = TitlebarDragView(frame: .zero)
        topStripDrag.translatesAutoresizingMaskIntoConstraints = false
        container.addSubview(topStripDrag)
        NSLayoutConstraint.activate([
            topStripDrag.topAnchor.constraint(equalTo: container.topAnchor),
            topStripDrag.leadingAnchor.constraint(equalTo: sideDrag.trailingAnchor),
            topStripDrag.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            topStripDrag.heightAnchor.constraint(equalToConstant: 14),
        ])

        // 启动过渡画面
        let splash = SplashView(frame: container.bounds)
        splash.autoresizingMask = [.width, .height]
        splash.onRetry = { [weak self] in
            self?.stopBackend()
            self?.startBackendAndWait()
        }
        container.addSubview(splash)
        splashView = splash

        win.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    // ── Python 后端生命周期管理 ──────────────────────────────────────────
    private func startBackendAndWait() {
        serverPort = findPreferredLoopbackPort()
        let projectDir = siwxProjectDir
        let pythonPath = (projectDir as NSString).appendingPathComponent(".venv/bin/python")
        let runScript = (projectDir as NSString).appendingPathComponent("run.py")

        guard FileManager.default.isExecutableFile(atPath: pythonPath),
              FileManager.default.fileExists(atPath: runScript)
        else {
            splashView?.setStatus("未找到后端运行环境：\(projectDir)", failed: true)
            return
        }

        // 准备数据目录与后端日志文件（避免管道缓冲区写满导致阻塞）
        let fm = FileManager.default
        let logDir = (siwxDataRoot as NSString).appendingPathComponent("logs")
        try? fm.createDirectory(atPath: logDir, withIntermediateDirectories: true)
        let logFile = (logDir as NSString).appendingPathComponent("mac_app_backend.log")
        if !fm.fileExists(atPath: logFile) {
            fm.createFile(atPath: logFile, contents: nil)
        }
        backendLogHandle = FileHandle(forWritingAtPath: logFile)
        backendLogHandle?.seekToEndOfFile()

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: pythonPath)
        proc.currentDirectoryURL = URL(fileURLWithPath: projectDir)
        proc.arguments = [runScript, "serve", "--host", "127.0.0.1", "--port", "\(serverPort)", "--no-open"]

        var env = ProcessInfo.processInfo.environment
        env["SIWX_ROOT"] = siwxDataRoot
        env["PYTHONUNBUFFERED"] = "1"
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        proc.environment = env

        if let handle = backendLogHandle {
            proc.standardOutput = handle
            proc.standardError = handle
        }

        do {
            try proc.run()
            backendProcess = proc
        } catch {
            splashView?.setStatus("后端启动失败：\(error.localizedDescription)", failed: true)
            return
        }

        pollDeadline = Date().addingTimeInterval(20)
        pollTimer?.invalidate()
        pollTimer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in
            self?.checkBackendReady()
        }
    }

    private func checkBackendReady() {
        if let proc = backendProcess, !proc.isRunning {
            pollTimer?.invalidate()
            splashView?.setStatus("本地服务意外退出（退出码 \(proc.terminationStatus)），请检查日志后重试。", failed: true)
            return
        }
        if Date() > pollDeadline {
            pollTimer?.invalidate()
            splashView?.setStatus("本地服务响应超时，请点击重试。", failed: true)
            return
        }
        let healthURL = baseURL.appendingPathComponent("api/status")
        var req = URLRequest(url: healthURL)
        req.timeoutInterval = 1.5
        URLSession.shared.dataTask(with: req) { [weak self] _, resp, _ in
            guard let self = self,
                  let http = resp as? HTTPURLResponse,
                  http.statusCode == 200
            else { return }
            DispatchQueue.main.async {
                self.pollTimer?.invalidate()
                self.pollTimer = nil
                self.webView?.load(URLRequest(url: self.baseURL))
            }
        }.resume()
    }

    private func stopBackend() {
        pollTimer?.invalidate()
        pollTimer = nil
        if let proc = backendProcess, proc.isRunning {
            proc.terminate()
            let limit = Date().addingTimeInterval(2.0)
            while proc.isRunning && Date() < limit {
                Thread.sleep(forTimeInterval: 0.05)
            }
            if proc.isRunning {
                kill(proc.processIdentifier, SIGKILL)
            }
        }
        backendProcess = nil
        try? backendLogHandle?.close()
        backendLogHandle = nil
    }

    // ── WKNavigationDelegate ─────────────────────────────────────────────
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if !hasLoadedMainUI {
            hasLoadedMainUI = true
            NSAnimationContext.runAnimationGroup({ ctx in
                ctx.duration = 0.26
                splashView?.animator().alphaValue = 0
            }, completionHandler: { [weak self] in
                self?.splashView?.isHidden = true
                self?.checkWeChatDirectoryPermission()
            })
        }
    }

    // 检查是否已获得读取微信沙盒目录的权限；若被 macOS TCC 拒绝则给出友好引导
    private func checkWeChatDirectoryPermission() {
        let wxDir = (NSHomeDirectory() as NSString)
            .appendingPathComponent("Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files")
        let fm = FileManager.default
        guard fm.fileExists(atPath: wxDir) else { return }
        do {
            _ = try fm.contentsOfDirectory(atPath: wxDir)
        } catch let err as NSError where err.code == NSFileReadNoPermissionError || err.code == Int(EPERM) || err.code == Int(EACCES) {
            let alert = NSAlert()
            alert.alertStyle = .informational
            alert.icon = NSApp.applicationIconImage
            alert.messageText = "需要授予「完全磁盘访问权限」"
            alert.informativeText = """
            macOS 隐私保护阻止了本应用直接读取微信沙盒数据目录，因此暂时无法验证密钥或同步最新消息。

            授权只需 10 秒：
            1. 点击下方「前往系统设置」；
            2. 在「完全磁盘访问权限」中点击左下角「＋」，选择「应用程序 → 微信记忆（StoriesInWX）」并开启开关；
            3. 在系统提示框点击「退出并重新打开」即可。
            """
            alert.addButton(withTitle: "前往系统设置")
            alert.addButton(withTitle: "稍后再说")
            if let win = window {
                alert.beginSheetModal(for: win) { [weak self] resp in
                    if resp == .alertFirstButtonReturn {
                        self?.openFullDiskAccessSettings()
                    }
                }
            } else if alert.runModal() == .alertFirstButtonReturn {
                openFullDiskAccessSettings()
            }
        } catch {
            // 其他目录状态不打扰用户
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void)
    {
        if let url = navigationAction.request.url {
            let host = url.host ?? ""
            if (url.scheme == "http" || url.scheme == "https") && host != "127.0.0.1" && host != "localhost" {
                NSWorkspace.shared.open(url)
                decisionHandler(.cancel)
                return
            }
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationResponse: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void)
    {
        if navigationResponse.canShowMIMEType {
            decisionHandler(.allow)
        } else {
            decisionHandler(.download)
        }
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    // ── WKDownloadDelegate（HTTP 文件下载 → 原生保存面板）────────────────
    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                  suggestedFilename: String, completionHandler: @escaping (URL?) -> Void)
    {
        DispatchQueue.main.async {
            let panel = NSSavePanel()
            panel.nameFieldStringValue = suggestedFilename
            panel.directoryURL = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
            if let win = self.window {
                panel.beginSheetModal(for: win) { resp in
                    completionHandler(resp == .OK ? panel.url : nil)
                }
            } else {
                completionHandler(panel.runModal() == .OK ? panel.url : nil)
            }
        }
    }

    // ── WKScriptMessageHandler（Blob 下载 + 深浅色同步）──────────────────
    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        if message.name == "siwxTheme", let theme = message.body as? String {
            let isDark = (theme == "dark")
            window?.appearance = NSAppearance(named: isDark ? .darkAqua : .aqua)
            window?.backgroundColor = isDark
                ? NSColor(calibratedRed: 0.075, green: 0.078, blue: 0.071, alpha: 1.0)
                : NSColor(calibratedRed: 0.965, green: 0.965, blue: 0.957, alpha: 1.0)
            return
        }

        if message.name == "siwxDownload",
           let dict = message.body as? [String: Any],
           let filename = dict["filename"] as? String,
           let base64 = dict["base64"] as? String,
           let data = Data(base64Encoded: base64)
        {
            let panel = NSSavePanel()
            panel.title = "保存导出文件"
            panel.nameFieldStringValue = filename
            panel.directoryURL = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
            let saveBlock: (NSApplication.ModalResponse) -> Void = { resp in
                guard resp == .OK, let targetURL = panel.url else { return }
                do {
                    try data.write(to: targetURL, options: .atomic)
                    NSWorkspace.shared.activateFileViewerSelecting([targetURL])
                } catch {
                    let alert = NSAlert()
                    alert.messageText = "文件保存失败"
                    alert.informativeText = error.localizedDescription
                    alert.runModal()
                }
            }
            if let win = window {
                panel.beginSheetModal(for: win, completionHandler: saveBlock)
            } else {
                saveBlock(panel.runModal())
            }
        }
    }

    // ── WKUIDelegate（原生弹窗 + 新标签外部链接）─────────────────────────
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView?
    {
        if let url = navigationAction.request.url {
            NSWorkspace.shared.open(url)
        }
        return nil
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void)
    {
        let alert = NSAlert()
        alert.messageText = "微信记忆"
        alert.informativeText = message
        alert.addButton(withTitle: "好")
        if let win = window {
            alert.beginSheetModal(for: win) { _ in completionHandler() }
        } else {
            alert.runModal()
            completionHandler()
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void)
    {
        let alert = NSAlert()
        alert.messageText = "确认操作"
        alert.informativeText = message
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        if let win = window {
            alert.beginSheetModal(for: win) { resp in
                completionHandler(resp == .alertFirstButtonReturn)
            }
        } else {
            completionHandler(alert.runModal() == .alertFirstButtonReturn)
        }
    }

    // ── 菜单动作 ─────────────────────────────────────────────────────────
    @objc private func showAbout() {
        let alert = NSAlert()
        alert.icon = NSApp.applicationIconImage
        alert.messageText = "微信记忆 · Stories in WX"
        alert.informativeText = "原生 macOS 本地客户端（v5.4.0 定制版）\n\n• 支持手动导入密钥与 WAL 实时合并同步\n• 完整聊天查看、朋友圈浏览/媒体解密导出\n• 聊天 + 朋友圈双维年度报告与离线导出\n• 内置本地 AI 助手、人物档案与我的总档案\n\n本地服务端口：127.0.0.1:\(serverPort)"
        alert.addButton(withTitle: "好")
        if let win = window {
            alert.beginSheetModal(for: win)
        } else {
            alert.runModal()
        }
    }

    @objc private func openDataFolder() {
        NSWorkspace.shared.open(URL(fileURLWithPath: siwxDataRoot))
    }

    @objc private func openFullDiskAccessSettings() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func openInBrowser() {
        NSWorkspace.shared.open(baseURL)
    }

    @objc private func navigateToMenuRoute(_ sender: NSMenuItem) {
        guard let route = sender.representedObject as? String else { return }
        webView?.evaluateJavaScript("window.location.hash = '#/\(route)';", completionHandler: nil)
    }

    @objc private func reloadPage() {
        webView?.reload()
    }

    @objc private func hardReloadPage() {
        webView?.reloadFromOrigin()
    }

    @objc private func zoomIn() {
        pageZoom = min(1.5, pageZoom + 0.1)
        webView?.pageZoom = pageZoom
    }

    @objc private func zoomOut() {
        pageZoom = max(0.75, pageZoom - 0.1)
        webView?.pageZoom = pageZoom
    }

    @objc private func zoomReset() {
        pageZoom = 1.0
        webView?.pageZoom = 1.0
    }
}

// ── 程序入口 ─────────────────────────────────────────────────────────────
let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
