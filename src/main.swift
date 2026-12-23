import AppKit

final class AppDelegate: NSObject, NSApplicationDelegate {
    private var window: NSWindow!
    private var status: NSTextField!
    private var detail: NSTextField!
    private var spinner: NSProgressIndicator!
    private var revealButton: NSButton!
    private var downloadedURLs: [URL] = []
    private var pending: [URL] = []
    private var busy = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        makeWindow()
    }

    private func makeWindow() {
        guard window == nil else { return }
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 570, height: 240),
                          styleMask: [.titled, .closable, .miniaturizable], backing: .buffered, defer: false)
        window.title = "金蝶文档下载助手"
        window.isReleasedWhenClosed = false
        window.center()
        let content = window.contentView!
        status = NSTextField(labelWithString: "已就绪")
        status.font = .boldSystemFont(ofSize: 22)
        status.frame = NSRect(x: 28, y: 174, width: 510, height: 32)
        detail = NSTextField(wrappingLabelWithString: "在金蝶的 PLM 文档列表中勾选多份 PDF、ZIP 或 XLSX，点击“下载文档”，再点击弹窗中的第二步。下载完成后，文件保存在“下载/K3Cloud”。")
        detail.frame = NSRect(x: 28, y: 76, width: 510, height: 84)
        detail.font = .systemFont(ofSize: 14)
        spinner = NSProgressIndicator(frame: NSRect(x: 28, y: 34, width: 20, height: 20))
        spinner.style = .spinning
        spinner.isDisplayedWhenStopped = false
        revealButton = NSButton(title: "在 Finder 中显示", target: self, action: #selector(reveal))
        revealButton.frame = NSRect(x: 364, y: 22, width: 180, height: 36)
        revealButton.bezelStyle = .rounded
        revealButton.isEnabled = false
        [status!, detail!, spinner!, revealButton!].forEach { content.addSubview($0) }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    @objc private func reveal() {
        if !downloadedURLs.isEmpty {
            NSWorkspace.shared.activateFileViewerSelecting(downloadedURLs)
        }
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        makeWindow()
        window.makeKeyAndOrderFront(nil)
        return true
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        makeWindow()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        // Finder can deliver an empty open event at launch. Only protocol
        // requests are download jobs; the backend validates their destination.
        guard !urls.isEmpty else { return }
        pending.append(contentsOf: urls.filter { $0.scheme?.lowercased() == "k3cloud" })
        guard !busy else { return }
        if pending.isEmpty {
            status.stringValue = "不支持此链接"
            detail.stringValue = "请回到金蝶网页，点击引导窗口第 2 步的文档链接。"
            return
        }
        startNext()
    }

    private func startNext() {
        guard !pending.isEmpty else { return }
        let url = pending.removeFirst()
        busy = true
        downloadedURLs = []
        revealButton.isEnabled = false
        status.stringValue = "正在下载文件…"
        detail.stringValue = "正在读取任务、传输文件并验证完整性。文件将保存在“下载/K3Cloud”。"
        spinner.startAnimation(nil)
        let raw = url.absoluteString
        DispatchQueue.global(qos: .userInitiated).async {
            let result = self.download(raw)
            DispatchQueue.main.async {
                self.busy = false
                self.spinner.stopAnimation(nil)
                let paths = result["paths"] as? [String] ?? []
                self.downloadedURLs = paths.map { URL(fileURLWithPath: $0) }
                self.revealButton.isEnabled = !paths.isEmpty
                let ok = result["ok"] as? Bool == true
                if result["directory"] as? Bool == true {
                    self.status.stringValue = "已确认保存位置"
                } else if ok {
                    self.status.stringValue = "下载完成，校验通过"
                } else {
                    self.status.stringValue = paths.isEmpty ? "下载未完成" : "部分文档下载完成"
                }
                var details = [result["message"] as? String ?? "请在网页重新发起下载。"]
                if let first = self.downloadedURLs.first {
                    details.append(paths.count == 1 ? first.lastPathComponent : "保存位置：下载/K3Cloud")
                }
                if let warning = result["warning"] as? String { details.append(warning) }
                self.detail.stringValue = details.filter { !$0.isEmpty }.joined(separator: "\n")
                self.startNext()
                self.window.makeKeyAndOrderFront(nil)
                NSApp.activate(ignoringOtherApps: true)
            }
        }
    }

    private func download(_ raw: String) -> [String: Any] {
        guard let script = Bundle.main.url(forResource: "bridge", withExtension: "py") else {
            return ["ok": false, "message": "应用文件不完整，请重新构建。"]
        }
        guard let python = Bundle.main.object(forInfoDictionaryKey: "K3CloudPythonExecutable") as? String,
              FileManager.default.isExecutableFile(atPath: python) else {
            return ["ok": false, "message": "未找到构建时使用的 Python 3，请在这台 Mac 上重新运行 build.command。"]
        }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: python)
        process.arguments = ["-I", "-B", script.path]
        let input = Pipe(), output = Pipe()
        process.standardInput = input
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        do {
            try process.run()
            input.fileHandleForWriting.write(Data(raw.utf8))
            try input.fileHandleForWriting.close()
            let data = output.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            return (try JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? ["ok": false]
        } catch {
            return ["ok": false, "message": "无法启动下载程序，请检查应用文件。"]
        }
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
