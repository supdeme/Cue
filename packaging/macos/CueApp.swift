import AppKit
import CryptoKit
import Darwin
import Foundation

final class CueAppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let defaultPort: Int = 8766
    private let launchAgentLabel = "com.mukicheung.cue.menubar"

    private var statusItem: NSStatusItem!
    private let menu = NSMenu()
    private var statusMenuItem: NSMenuItem!
    private var openUIMenuItem: NSMenuItem!
    private var launchAtLoginMenuItem: NSMenuItem!
    private var openDataDirMenuItem: NSMenuItem!
    private var quitMenuItem: NSMenuItem!

    private var activePort: Int = 8766
    private var portExplicitlyForced: Bool = false
    private var isSilentLaunch: Bool = false
    private var shouldOpenBrowserWhenReady: Bool = true
    private var isBackendReady: Bool = false
    private var isShuttingDown: Bool = false
    private var reusingExternalBackend: Bool = false

    private var backendProcess: Process?
    private var parentAlivePipeWriter: FileHandle?
    private var logFileHandle: FileHandle?
    private var sigtermSource: DispatchSourceSignal?
    private var sigintSource: DispatchSourceSignal?

    private lazy var localSession: URLSession = {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.connectionProxyDictionary = [:]
        cfg.timeoutIntervalForRequest = 1.5
        cfg.timeoutIntervalForResource = 2.0
        return URLSession(configuration: cfg)
    }()

    func applicationDidFinishLaunching(_ notification: Notification) {
        parseLaunchConfiguration()

        if handleAlreadyRunningMenuBarInstance() {
            NSApp.terminate(nil)
            return
        }

        installSignalHandlers()
        setupStatusBar()
        startOrAttachBackend()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if isBackendReady {
            openWebUI()
        } else {
            shouldOpenBrowserWhenReady = true
            if backendProcess == nil && !reusingExternalBackend {
                startOrAttachBackend()
            }
        }
        return false
    }

    func applicationWillTerminate(_ notification: Notification) {
        isShuttingDown = true
        stopBackendProcess()
    }

    // MARK: - Configuration & Single Instance

    private func parseLaunchConfiguration() {
        let args = CommandLine.arguments
        let env = ProcessInfo.processInfo.environment

        if args.contains("--silent") || args.contains("--autostart") || env["CUE_SILENT"] == "1" {
            isSilentLaunch = true
            shouldOpenBrowserWhenReady = false
        } else {
            isSilentLaunch = false
            shouldOpenBrowserWhenReady = true
        }

        if let idx = args.firstIndex(of: "--port"), idx + 1 < args.count,
           let p = Int(args[idx + 1]), (1...65535).contains(p) {
            activePort = p
            portExplicitlyForced = true
            return
        }

        if let raw = env["CUE_PORT"] ?? env["CINEBRIDGE_PORT"],
           let p = Int(raw.trimmingCharacters(in: .whitespacesAndNewlines)),
           (1...65535).contains(p) {
            activePort = p
            portExplicitlyForced = true
        } else {
            activePort = defaultPort
            portExplicitlyForced = false
        }
    }

    private func handleAlreadyRunningMenuBarInstance() -> Bool {
        guard !portExplicitlyForced else { return false }
        guard let bundleID = Bundle.main.bundleIdentifier else { return false }
        let myPID = ProcessInfo.processInfo.processIdentifier
        let others = NSRunningApplication.runningApplications(withBundleIdentifier: bundleID)
            .filter { $0.processIdentifier != myPID && !$0.isTerminated }
        guard !others.isEmpty else { return false }

        if !isSilentLaunch {
            openWebUI()
        }
        return true
    }

    private func resolveDataDirectory() -> String {
        let env = ProcessInfo.processInfo.environment
        if let custom = env["CINEBRIDGE_DATA"], !custom.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return (custom as NSString).expandingTildeInPath
        }
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let legacyOrDefault = (home as NSString).appendingPathComponent(".local/share/cinebridge")
        let legacyDB = (legacyOrDefault as NSString).appendingPathComponent("cinebridge.db")
        if FileManager.default.fileExists(atPath: legacyDB) {
            return legacyOrDefault
        }
        // Default to ~/.local/share/cinebridge so CLI and Cue.app share 100% of configuration & database
        return legacyOrDefault
    }

    private func ensureDataAndLogsDirectory() -> (dataDir: String, logPath: String) {
        let dataDir = resolveDataDirectory()
        let logsDir = (dataDir as NSString).appendingPathComponent("logs")
        try? FileManager.default.createDirectory(atPath: logsDir, withIntermediateDirectories: true)
        let logPath = (logsDir as NSString).appendingPathComponent("cue.log")
        if !FileManager.default.fileExists(atPath: logPath) {
            FileManager.default.createFile(atPath: logPath, contents: nil)
        }
        return (dataDir, logPath)
    }

    // MARK: - Menu Bar UI

    private func setupStatusBar() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        if let btn = statusItem.button {
            btn.image = makeMenuBarTemplateIcon()
            btn.toolTip = "Cue"
        }

        menu.autoenablesItems = false
        menu.delegate = self

        statusMenuItem = NSMenuItem(title: "Cue · 正在启动…", action: nil, keyEquivalent: "")
        statusMenuItem.isEnabled = false
        menu.addItem(statusMenuItem)

        menu.addItem(NSMenuItem.separator())

        openUIMenuItem = NSMenuItem(title: "打开 Cue 主界面", action: #selector(openMainUIAction), keyEquivalent: "o")
        openUIMenuItem.keyEquivalentModifierMask = [.command]
        openUIMenuItem.target = self
        menu.addItem(openUIMenuItem)

        launchAtLoginMenuItem = NSMenuItem(title: "开机自动启动", action: #selector(toggleLaunchAtLoginAction), keyEquivalent: "")
        launchAtLoginMenuItem.target = self
        launchAtLoginMenuItem.state = isLaunchAtLoginEnabled() ? .on : .off
        menu.addItem(launchAtLoginMenuItem)

        openDataDirMenuItem = NSMenuItem(title: "打开数据与日志目录", action: #selector(openDataDirectoryAction), keyEquivalent: "")
        openDataDirMenuItem.target = self
        menu.addItem(openDataDirMenuItem)

        menu.addItem(NSMenuItem.separator())

        quitMenuItem = NSMenuItem(title: "退出 Cue", action: #selector(quitAction), keyEquivalent: "q")
        quitMenuItem.keyEquivalentModifierMask = [.command]
        quitMenuItem.target = self
        menu.addItem(quitMenuItem)

        statusItem.menu = menu
    }

    func menuNeedsUpdate(_ menu: NSMenu) {
        launchAtLoginMenuItem.state = isLaunchAtLoginEnabled() ? .on : .off
    }

    private func makeMenuBarTemplateIcon() -> NSImage {
        let size = NSSize(width: 18, height: 18)
        let image = NSImage(size: size, flipped: false) { _ in
            NSColor.black.setStroke()
            NSColor.black.setFill()

            let leftBar = NSBezierPath()
            leftBar.lineWidth = 1.7
            leftBar.lineCapStyle = .round
            leftBar.move(to: NSPoint(x: 3.8, y: 3.6))
            leftBar.line(to: NSPoint(x: 3.8, y: 14.4))
            leftBar.stroke()

            let rightBar = NSBezierPath()
            rightBar.lineWidth = 1.7
            rightBar.lineCapStyle = .round
            rightBar.move(to: NSPoint(x: 14.2, y: 3.6))
            rightBar.line(to: NSPoint(x: 14.2, y: 14.4))
            rightBar.stroke()

            let play = NSBezierPath()
            play.lineJoinStyle = .round
            play.move(to: NSPoint(x: 7.0, y: 5.0))
            play.line(to: NSPoint(x: 11.7, y: 9.0))
            play.line(to: NSPoint(x: 7.0, y: 13.0))
            play.close()
            play.fill()
            play.lineWidth = 0.7
            play.stroke()
            return true
        }
        image.isTemplate = true
        return image
    }

    private func updateStatusTitle(_ text: String) {
        DispatchQueue.main.async {
            self.statusMenuItem?.title = text
        }
    }

    // MARK: - Actions

    @objc private func openMainUIAction() {
        if isBackendReady {
            openWebUI()
        } else {
            shouldOpenBrowserWhenReady = true
            if backendProcess == nil && !reusingExternalBackend {
                startOrAttachBackend()
            }
        }
    }

    private func openWebUI() {
        guard let url = URL(string: "http://127.0.0.1:\(activePort)") else { return }
        DispatchQueue.main.async {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func openDataDirectoryAction() {
        let paths = ensureDataAndLogsDirectory()
        NSWorkspace.shared.open(URL(fileURLWithPath: paths.dataDir, isDirectory: true))
    }

    @objc private func toggleLaunchAtLoginAction() {
        let currentlyEnabled = isLaunchAtLoginEnabled()
        setLaunchAtLogin(enabled: !currentlyEnabled)
        launchAtLoginMenuItem.state = isLaunchAtLoginEnabled() ? .on : .off
    }

    @objc private func quitAction() {
        isShuttingDown = true
        stopBackendProcess()
        NSApp.terminate(nil)
    }

    // MARK: - Launch at Login (LaunchAgent)

    private var launchAgentPlistURL: URL {
        let home = FileManager.default.homeDirectoryForCurrentUser
        return home.appendingPathComponent("Library/LaunchAgents/\(launchAgentLabel).plist")
    }

    private func isLaunchAtLoginEnabled() -> Bool {
        let url = launchAgentPlistURL
        guard FileManager.default.fileExists(atPath: url.path),
              let dict = NSDictionary(contentsOf: url),
              let args = dict["ProgramArguments"] as? [String],
              let first = args.first else {
            return false
        }
        return !first.isEmpty
    }

    private func setLaunchAtLogin(enabled: Bool) {
        let url = launchAgentPlistURL
        if enabled {
            guard let execPath = Bundle.main.executablePath else { return }
            let dir = url.deletingLastPathComponent()
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            let plist: [String: Any] = [
                "Label": launchAgentLabel,
                "ProgramArguments": [execPath, "--silent"],
                "RunAtLoad": true,
                "KeepAlive": false,
                "ProcessType": "Interactive",
            ]
            let data = try? PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
            try? data?.write(to: url, options: .atomic)
        } else {
            try? FileManager.default.removeItem(at: url)
        }
    }

    // MARK: - Backend Discovery, Spawn & Shutdown

    private func checkCueHealthSync(port: Int) -> Bool {
        guard let url = URL(string: "http://127.0.0.1:\(port)/healthz") else { return false }
        let sem = DispatchSemaphore(value: 0)
        var healthy = false
        let task = localSession.dataTask(with: url) { data, resp, _ in
            defer { sem.signal() }
            guard let http = resp as? HTTPURLResponse, http.statusCode == 200,
                  let data = data,
                  let text = String(data: data, encoding: .utf8) else {
                return
            }
            if text.contains("\"Cue\"") && text.contains("\"app\"") {
                healthy = true
            }
        }
        task.resume()
        _ = sem.wait(timeout: .now() + 1.8)
        return healthy
    }

    private func isTCPPortAvailable(_ port: Int) -> Bool {
        // 1. Check if anything responds to TCP connect on 127.0.0.1:port
        let probeSock = socket(AF_INET, SOCK_STREAM, 0)
        if probeSock >= 0 {
            defer { close(probeSock) }
            var flags = fcntl(probeSock, F_GETFL, 0)
            _ = fcntl(probeSock, F_SETFL, flags | O_NONBLOCK)

            var addr = sockaddr_in()
            addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
            addr.sin_family = sa_family_t(AF_INET)
            addr.sin_port = in_port_t(UInt16(port).bigEndian)
            addr.sin_addr.s_addr = inet_addr("127.0.0.1")

            let rc = withUnsafePointer(to: &addr) {
                $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    connect(probeSock, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
                }
            }
            if rc == 0 {
                return false
            }
            if errno == EINPROGRESS {
                var pfd = pollfd(fd: probeSock, events: Int16(POLLOUT), revents: 0)
                if poll(&pfd, 1, 120) > 0 {
                    var soErr: Int32 = 0
                    var len = socklen_t(MemoryLayout<Int32>.size)
                    if getsockopt(probeSock, SOL_SOCKET, SO_ERROR, &soErr, &len) == 0 && soErr == 0 {
                        return false
                    }
                }
            }
            flags = fcntl(probeSock, F_GETFL, 0)
            _ = fcntl(probeSock, F_SETFL, flags & ~O_NONBLOCK)
        }

        // 2. Verify we can bind 0.0.0.0:port
        let bindSock = socket(AF_INET, SOCK_STREAM, 0)
        guard bindSock >= 0 else { return false }
        defer { close(bindSock) }

        var yes: Int32 = 1
        _ = setsockopt(bindSock, SOL_SOCKET, SO_REUSEADDR, &yes, socklen_t(MemoryLayout<Int32>.size))

        var baddr = sockaddr_in()
        baddr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        baddr.sin_family = sa_family_t(AF_INET)
        baddr.sin_port = in_port_t(UInt16(port).bigEndian)
        baddr.sin_addr.s_addr = INADDR_ANY.bigEndian

        let bindRC = withUnsafePointer(to: &baddr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(bindSock, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        return bindRC == 0
    }

    private func ensureIntelPythonRuntime(resURL: URL, logPath: String) -> String? {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let cueShare = (home as NSString).appendingPathComponent(".local/share/cue")
        let intelVenv = (cueShare as NSString).appendingPathComponent("intel-runtime")
        let intelPy = (intelVenv as NSString).appendingPathComponent("bin/python3")
        let legacyFlag = (intelVenv as NSString).appendingPathComponent(".deps-v211-ok")
        let readyFlag = (intelVenv as NSString).appendingPathComponent(".deps-v212-ok")
        let reqLock = resURL.appendingPathComponent("requirements.lock").path
        guard let lockData = FileManager.default.contents(atPath: reqLock) else { return nil }
        let lockHash = SHA256.hash(data: lockData).map { String(format: "%02x", $0) }.joined()

        if !FileManager.default.fileExists(atPath: legacyFlag),
           FileManager.default.isExecutableFile(atPath: intelPy),
           FileManager.default.fileExists(atPath: (intelVenv as NSString).appendingPathComponent("pyvenv.cfg")),
           let savedHash = try? String(contentsOfFile: readyFlag, encoding: .utf8)
               .trimmingCharacters(in: .whitespacesAndNewlines),
           savedHash == lockHash {
            return intelPy
        }
        updateStatusTitle("Cue · 首次初始化 Intel 运行环境（约 20 秒）…")
        let script = """
        set -euo pipefail
        export PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin:$HOME/.local/bin:$HOME/.local/share/cue/bin"
        UV_DIR="$HOME/.local/share/cue/bin"
        mkdir -p "$UV_DIR"
        UV_BIN="$(command -v uv || true)"
        if [ -z "$UV_BIN" ] && [ -x "$UV_DIR/uv" ]; then UV_BIN="$UV_DIR/uv"; fi
        if [ -z "$UV_BIN" ]; then
          curl -LsSf --connect-timeout 8 --max-time 45 https://cue.mukicheung.com/uv-install.sh | env UV_UNMANAGED_INSTALL="$UV_DIR" sh || \
          curl -LsSf --connect-timeout 10 --max-time 60 https://astral.sh/uv/install.sh | env UV_UNMANAGED_INSTALL="$UV_DIR" sh
          UV_BIN="$UV_DIR/uv"
        fi
        rm -f "\(legacyFlag)" "\(readyFlag)"
        if [ -e "\(intelVenv)" ]; then
          if [ ! -x "\(intelPy)" ] || [ ! -f "\(intelVenv)/pyvenv.cfg" ] || ! "\(intelPy)" -c "import sys" >/dev/null 2>&1; then
            rm -rf "\(intelVenv)"
          fi
        fi
        if [ ! -x "\(intelPy)" ]; then
          rm -rf "\(intelVenv)"
          if ! env UV_PYTHON_INSTALL_MIRROR="https://mirror.nju.edu.cn/github-release/indygreg/python-build-standalone" "$UV_BIN" venv --clear --python 3.12 "\(intelVenv)"; then
            rm -rf "\(intelVenv)"
            "$UV_BIN" venv --clear --python 3.12 "\(intelVenv)"
          fi
        fi
        for M in "https://pypi.tuna.tsinghua.edu.cn/simple" "https://mirrors.aliyun.com/pypi/simple/" "https://pypi.org/simple"; do
          if "$UV_BIN" pip install --python "\(intelPy)" --only-binary=:all: --index-url "$M" -r "\(reqLock)"; then
            printf '%s\n' "\(lockHash)" > "\(readyFlag)"
            exit 0
          fi
        done
        exit 1
        """
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/bash")
        p.arguments = ["-c", script]
        if let fh = FileHandle(forWritingAtPath: logPath) {
            fh.seekToEndOfFile()
            p.standardOutput = fh
            p.standardError = fh
        }
        do {
            try p.run()
            p.waitUntilExit()
            if p.terminationStatus == 0 && FileManager.default.isExecutableFile(atPath: intelPy) {
                return intelPy
            }
        } catch {}
        return nil
    }

    private func locateBundledPython(logPath: String) -> (pythonPath: String, bootstrapPath: String, extraPythonPath: String?)? {
        guard let resURL = Bundle.main.resourceURL else { return nil }
        let bootstrap = resURL.appendingPathComponent("bootstrap_serve.py").path
        guard FileManager.default.fileExists(atPath: bootstrap) else { return nil }

        let bundledAppDir = resURL.appendingPathComponent("app").path
        var isAppDir: ObjCBool = false
        let resolvedAppDir: String? = (FileManager.default.fileExists(atPath: bundledAppDir, isDirectory: &isAppDir) && isAppDir.boolValue)
            ? bundledAppDir
            : nil

        #if arch(x86_64)
        guard let appDir = resolvedAppDir else { return nil }
        if let intelPy = ensureIntelPythonRuntime(resURL: resURL, logPath: logPath) {
            return (intelPy, bootstrap, appDir)
        }
        return nil
        #else
        let candidates = [
            resURL.appendingPathComponent("runtime/bin/python3").path,
            resURL.appendingPathComponent("runtime/bin/python3.12").path,
            resURL.appendingPathComponent("runtime/bin/python3.11").path,
        ]
        for c in candidates where FileManager.default.isExecutableFile(atPath: c) {
            return (c, bootstrap, resolvedAppDir)
        }
        return nil
        #endif
    }

    private func startOrAttachBackend() {
        updateStatusTitle("Cue · 正在启动…")
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self = self, !self.isShuttingDown else { return }

            // 1. Reuse existing Cue instance if already running on activePort
            if self.checkCueHealthSync(port: self.activePort) {
                self.reusingExternalBackend = true
                self.isBackendReady = true
                self.updateStatusTitle("Cue · 运行中 (127.0.0.1:\(self.activePort))")
                if self.shouldOpenBrowserWhenReady {
                    self.shouldOpenBrowserWhenReady = false
                    self.openWebUI()
                }
                return
            }

            // 2. Check port availability or auto-advance if occupied by non-Cue service
            if !self.isTCPPortAvailable(self.activePort) {
                if self.portExplicitlyForced {
                    self.updateStatusTitle("Cue · 端口 \(self.activePort) 已被占用")
                    self.presentPortConflictAlert(port: self.activePort)
                    return
                }
                var selectedPort: Int? = nil
                for candidate in (self.activePort + 1)...(self.activePort + 20) {
                    if self.checkCueHealthSync(port: candidate) {
                        self.activePort = candidate
                        self.reusingExternalBackend = true
                        self.isBackendReady = true
                        self.updateStatusTitle("Cue · 运行中 (127.0.0.1:\(candidate))")
                        if self.shouldOpenBrowserWhenReady {
                            self.shouldOpenBrowserWhenReady = false
                            self.openWebUI()
                        }
                        return
                    }
                    if self.isTCPPortAvailable(candidate) {
                        selectedPort = candidate
                        break
                    }
                }
                guard let freePort = selectedPort else {
                    self.updateStatusTitle("Cue · 端口 \(self.activePort) 已被占用")
                    self.presentPortConflictAlert(port: self.activePort)
                    return
                }
                self.activePort = freePort
            }

            let paths = self.ensureDataAndLogsDirectory()

            // 3. Locate bundled self-contained runtime (or Intel Mac auto-bootstrapped runtime)
            guard let runtime = self.locateBundledPython(logPath: paths.logPath) else {
                self.updateStatusTitle("Cue · 运行组件准备失败")
                self.presentRuntimeErrorAlert(message: "无法准备 Cue 运行时环境，请检查网络连接或打开完整安装包拖入“应用程序”文件夹后重试。")
                return
            }

            let logFH = FileHandle(forWritingAtPath: paths.logPath)
            logFH?.seekToEndOfFile()
            self.logFileHandle = logFH

            let alivePipe = Pipe()
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: runtime.pythonPath)
            proc.arguments = [
                "-s", "-B",
                runtime.bootstrapPath,
                "--watch-stdin",
                "--data", paths.dataDir,
                "serve",
                "--host", "0.0.0.0",
                "--port", "\(self.activePort)",
            ]
            proc.currentDirectoryURL = URL(fileURLWithPath: paths.dataDir, isDirectory: true)
            proc.standardInput = alivePipe.fileHandleForReading

            if let logFH = logFH {
                proc.standardOutput = logFH
                proc.standardError = logFH
            }

            var env = ProcessInfo.processInfo.environment
            env["PYTHONNOUSERSITE"] = "1"
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["CINEBRIDGE_DATA"] = paths.dataDir
            if let extraSite = runtime.extraPythonPath {
                env["CUE_BUNDLED_SITE"] = extraSite
                env["PYTHONPATH"] = extraSite
            } else {
                env.removeValue(forKey: "PYTHONPATH")
            }
            env.removeValue(forKey: "PYTHONHOME")
            proc.environment = env

            proc.terminationHandler = { [weak self] finishedProc in
                guard let self = self, !self.isShuttingDown else { return }
                self.isBackendReady = false
                self.backendProcess = nil
                self.updateStatusTitle("Cue · 服务已停止 (退出码 \(finishedProc.terminationStatus))")
            }

            do {
                try proc.run()
            } catch {
                self.updateStatusTitle("Cue · 启动失败")
                self.presentRuntimeErrorAlert(message: "无法启动 Cue 后台服务：\(error.localizedDescription)")
                return
            }

            // Close child read-end in parent; keep write-end open for parent-death watchdog
            try? alivePipe.fileHandleForReading.close()
            self.parentAlivePipeWriter = alivePipe.fileHandleForWriting
            self.backendProcess = proc

            // 4. Poll /healthz until ready (up to 15 seconds)
            for _ in 0..<75 {
                if self.isShuttingDown || !proc.isRunning {
                    break
                }
                if self.checkCueHealthSync(port: self.activePort) {
                    self.isBackendReady = true
                    self.updateStatusTitle("Cue · 运行中 (127.0.0.1:\(self.activePort))")
                    if self.shouldOpenBrowserWhenReady {
                        self.shouldOpenBrowserWhenReady = false
                        self.openWebUI()
                    }
                    return
                }
                Thread.sleep(forTimeInterval: 0.2)
            }

            if !self.isShuttingDown && !self.isBackendReady {
                self.updateStatusTitle("Cue · 启动超时 (请查看日志)")
            }
        }
    }

    private func stopBackendProcess() {
        if let pipeWriter = parentAlivePipeWriter {
            try? pipeWriter.close()
            parentAlivePipeWriter = nil
        }

        if let proc = backendProcess {
            let pid = proc.processIdentifier
            if proc.isRunning && pid > 1 {
                kill(pid, SIGTERM)
                let deadline = Date().addingTimeInterval(1.8)
                while proc.isRunning && Date() < deadline {
                    usleep(40_000)
                }
                if proc.isRunning {
                    kill(pid, SIGKILL)
                    usleep(80_000)
                }
            }
            backendProcess = nil
        }

        if let logFH = logFileHandle {
            try? logFH.close()
            logFileHandle = nil
        }
    }

    private func installSignalHandlers() {
        signal(SIGTERM, SIG_IGN)
        signal(SIGINT, SIG_IGN)

        let termSrc = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        termSrc.setEventHandler { [weak self] in
            self?.isShuttingDown = true
            self?.stopBackendProcess()
            NSApp.terminate(nil)
        }
        termSrc.resume()
        sigtermSource = termSrc

        let intSrc = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
        intSrc.setEventHandler { [weak self] in
            self?.isShuttingDown = true
            self?.stopBackendProcess()
            NSApp.terminate(nil)
        }
        intSrc.resume()
        sigintSource = intSrc
    }

    private func presentPortConflictAlert(port: Int) {
        guard !isSilentLaunch else { return }
        DispatchQueue.main.async {
            NSApp.activate(ignoringOtherApps: true)
            let alert = NSAlert()
            alert.alertStyle = .warning
            alert.messageText = "端口 \(port) 已被其他程序占用"
            alert.informativeText = "请先关闭占用端口 \(port) 的程序后重新打开 Cue。"
            alert.addButton(withTitle: "好")
            alert.runModal()
        }
    }

    private func presentRuntimeErrorAlert(message: String) {
        guard !isSilentLaunch else { return }
        DispatchQueue.main.async {
            NSApp.activate(ignoringOtherApps: true)
            let alert = NSAlert()
            alert.alertStyle = .critical
            alert.messageText = "Cue 启动遇到问题"
            alert.informativeText = message
            alert.addButton(withTitle: "打开日志目录")
            alert.addButton(withTitle: "关闭")
            if alert.runModal() == .alertFirstButtonReturn {
                self.openDataDirectoryAction()
            }
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = CueAppDelegate()
app.delegate = delegate
app.run()
