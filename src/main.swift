import AppKit

final class AppDelegate: NSObject, NSApplicationDelegate {
    private var window: NSWindow!
    private var status: NSTextField!
    private var detail: NSTextField!
    private var spinner: NSProgressIndicator!
    private var revealButton: NSButton!
    private var copyDiagnosticsButton: NSButton!
    private var downloadedURLs: [URL] = []
    private var pending: [URL] = []
    private var busy = false
    private var lastRunStartedAt = Date.distantPast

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
        detail = NSTextField(wrappingLabelWithString: "在金蝶网页点击“下载文档”后，按提示点击“请选择文件夹”打开本助手。保存位置确认后，回到金蝶再点一次“请选择文件夹”，助手就会开始下载。")
        detail.frame = NSRect(x: 28, y: 76, width: 510, height: 84)
        detail.font = .systemFont(ofSize: 14)
        spinner = NSProgressIndicator(frame: NSRect(x: 205, y: 30, width: 20, height: 20))
        spinner.style = .spinning
        spinner.isDisplayedWhenStopped = false
        copyDiagnosticsButton = NSButton(title: "复制诊断信息", target: self, action: #selector(copyDiagnostics))
        copyDiagnosticsButton.frame = NSRect(x: 28, y: 22, width: 160, height: 36)
        copyDiagnosticsButton.bezelStyle = .rounded
        copyDiagnosticsButton.isEnabled = false
        revealButton = NSButton(title: "在 Finder 中显示", target: self, action: #selector(reveal))
        revealButton.frame = NSRect(x: 364, y: 22, width: 180, height: 36)
        revealButton.bezelStyle = .rounded
        revealButton.isEnabled = false
        [status!, detail!, spinner!, copyDiagnosticsButton!, revealButton!].forEach { content.addSubview($0) }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    @objc private func reveal() {
        if !downloadedURLs.isEmpty {
            NSWorkspace.shared.activateFileViewerSelecting(downloadedURLs)
        }
    }

    @objc private func copyDiagnostics() {
        var report = [
            "K3Cloud Mac Bridge 诊断信息",
            "版本：\(Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "未知")",
            "系统：\(ProcessInfo.processInfo.operatingSystemVersionString)",
            "时间：\(ISO8601DateFormatter().string(from: Date()))",
            "状态：\(status.stringValue)",
            "提示：\(detail.stringValue)",
        ]
        let logURL = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/K3CloudMacBridge/latest-error.json")
        if let attributes = try? FileManager.default.attributesOfItem(atPath: logURL.path),
           let modified = attributes[.modificationDate] as? Date,
           modified >= lastRunStartedAt,
           let log = try? String(contentsOf: logURL, encoding: .utf8) {
            report.append("本次运行日志：")
            report.append(log)
        }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(report.joined(separator: "\n"), forType: .string)
        copyDiagnosticsButton.title = "诊断信息已复制"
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
            copyDiagnosticsButton.isEnabled = true
            return
        }
        startNext()
    }

    private func startNext() {
        guard !pending.isEmpty else { return }
        let url = pending.removeFirst()
        busy = true
        lastRunStartedAt = Date()
        copyDiagnosticsButton.title = "复制诊断信息"
        copyDiagnosticsButton.isEnabled = false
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
                self.copyDiagnosticsButton.isEnabled = !ok
                if result["directory"] as? Bool == true {
                    self.status.stringValue = "保存位置已确认"
                } else if ok {
                    self.status.stringValue = "下载完成，校验通过"
                } else {
                    self.status.stringValue = paths.isEmpty ? "下载未完成" : "部分文档下载完成"
                }
                var details = [result["message"] as? String ?? "请在网页重新发起下载。"]
                if result["directory"] as? Bool == true {
                    details = ["请回到金蝶网页，再点击“请选择文件夹”继续。助手随后会自动开始下载并保存到“下载/K3Cloud”。"]
                }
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
        guard let bridge = Bundle.main.url(forResource: "K3CloudBridge", withExtension: nil),
              FileManager.default.isExecutableFile(atPath: bridge.path) else {
            return ["ok": false, "message": "应用文件不完整，请重新解压完整的应用包。"]
        }
        let process = Process()
        process.executableURL = bridge
        process.arguments = ["--interactive"]
        let input = Pipe(), output = Pipe()
        process.standardInput = input
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        do {
            try process.run()
        } catch {
            return ["ok": false, "message": "无法启动下载程序（系统错误码 \((error as NSError).code)）。请重新解压完整应用。"]
        }
        let data: Data
        do {
            try input.fileHandleForWriting.write(contentsOf: Data((raw + "\n").utf8))
            var line = Data()
            while true {
                let chunk = output.fileHandleForReading.availableData
                if chunk.isEmpty { break }
                line.append(chunk)
                guard line.last == 10 else { continue }
                guard let prompt = try? JSONSerialization.jsonObject(with: line) as? [String: Any],
                      let name = prompt["confirm"] as? String else { break }
                let approved = DispatchQueue.main.sync {
                    let alert = NSAlert()
                    alert.messageText = "确认下载这份文档？"
                    alert.informativeText = "金蝶只返回了一份文档，但没有明确标记为已选。请核对文件名，确认与网页中勾选的一致。\n\n" + name
                    alert.addButton(withTitle: "取消")
                    alert.addButton(withTitle: "确认下载")
                    NSApp.activate(ignoringOtherApps: true)
                    return alert.runModal() == .alertSecondButtonReturn
                }
                try input.fileHandleForWriting.write(contentsOf: Data((approved ? "yes\n" : "no\n").utf8))
                line.removeAll()
            }
            data = line
            try input.fileHandleForWriting.close()
        } catch {
            try? input.fileHandleForWriting.close()
            return ["ok": false, "message": "未能传递下载任务（错误码 \((error as NSError).code)）。"]
        }
        process.waitUntilExit()
        guard let result = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              result["ok"] is Bool else {
            let reason = process.terminationReason == .uncaughtSignal ? "信号" : "退出码"
            let detail = data.isEmpty ? "下载程序未返回结果" : "无法读取下载程序的返回数据"
            return ["ok": false, "message": "\(detail)（\(reason) \(process.terminationStatus)）。请复制诊断信息。"]
        }
        return result
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
