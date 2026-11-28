// Shotbox 全局热键助手：读 config.json 的 hotkeys 字典 → 注册多个全局热键 → 每个按下时 POST 各自端点。
// 用法：
//   shotbox-hotkey [configPath]            读 config.json 的 hotkeys（缺省 ~/Library/Application Support/Shotbox/config.json）
//   shotbox-hotkey <keyCode> <mask>        旧用法兼容：注册单个热键 → /api/shutter
// Carbon RegisterEventHotKey：零权限。独立小进程，与 Python 主程序解耦；主程序退出时杀它。
import Cocoa
import Carbon.HIToolbox
import Dispatch

let PORT = "5176"
var idToPath = [UInt32: String]()       // hotKeyID.id -> 要 POST 的 path（C 回调读全局，不能捕获）
var hotKeyRefs = [EventHotKeyRef?]()     // 持有引用防释放

// —— 父进程死亡即自杀：不能靠"主程序退出时杀它"单向兜底（崩溃/kill -9/强杀都不会
// 走那条清理路径）。孤儿助手存活时，会被 LaunchServices 按可执行文件路径（在
// Shotbox.app/Contents/MacOS/ 下）误判为同一 bundleID 的另一个运行实例（lsappinfo
// 可见两条 Bundle ID），导致主程序死后 Dock/open 都认为 App 还在跑、
// 不再启动新实例——表现为「退出后再也打不开」。用 kqueue(DispatchSource.makeProcessSource)
// 监听父 PID 的 .exit 事件，父进程一死立刻退出，不留孤儿。
let parentPID = getppid()
var parentWatch: DispatchSourceProcess?
if parentPID > 1 {
    let src = DispatchSource.makeProcessSource(identifier: parentPID, eventMask: .exit, queue: .main)
    src.setEventHandler {
        FileHandle.standardError.write("shotbox-hotkey: parent \(parentPID) exited, quitting\n".data(using: .utf8)!)
        exit(0)
    }
    src.resume()
    parentWatch = src
}

func fire(_ path: String) {
    guard let url = URL(string: "http://127.0.0.1:\(PORT)\(path)") else { return }
    var req = URLRequest(url: url)
    req.httpMethod = "POST"
    req.timeoutInterval = 3
    URLSession.shared.dataTask(with: req).resume()
}

// —— 单实例自去重：PID 文件杀掉上一个助手（含崩溃残留孤儿），避免双触发 ——
let pidDir = (NSString(string: "~/Library/Application Support/Shotbox").expandingTildeInPath)
try? FileManager.default.createDirectory(atPath: pidDir, withIntermediateDirectories: true)
let pidFile = pidDir + "/hotkey.pid"
if let s = try? String(contentsOfFile: pidFile, encoding: .utf8),
   let old = Int32(s.trimmingCharacters(in: .whitespacesAndNewlines)), old != getpid() {
    kill(old, SIGTERM)
}
try? "\(getpid())".write(toFile: pidFile, atomically: true, encoding: .utf8)

// —— 收集要注册的热键 [(keyCode, mask, path)] ——
var entries: [(UInt32, UInt32, String)] = []
let args = CommandLine.arguments

func loadFromConfig(_ path: String) {
    guard let data = FileManager.default.contents(atPath: path),
          let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return }
    if let hks = json["hotkeys"] as? [String: Any] {
        for (_, v) in hks {
            guard let h = v as? [String: Any],
                  (h["enabled"] as? Bool) ?? false,
                  let kc = (h["keyCode"] as? NSNumber)?.uint32Value,
                  let mk = (h["mask"] as? NSNumber)?.uint32Value,
                  let p = h["path"] as? String else { continue }
            entries.append((kc, mk, p))
        }
    }
    // 兜底：无 hotkeys 但有旧单 hotkey
    if entries.isEmpty, let h = json["hotkey"] as? [String: Any],
       ((h["enabled"] as? Bool) ?? true),
       let kc = (h["keyCode"] as? NSNumber)?.uint32Value,
       let mk = (h["mask"] as? NSNumber)?.uint32Value {
        entries.append((kc, mk, "/api/shutter"))
    }
}

if args.count >= 3, let k = UInt32(args[1]), let m = UInt32(args[2]) {
    entries.append((k, m, "/api/shutter"))   // 旧用法兼容
} else {
    let cfg = args.count >= 2 ? args[1] : (pidDir + "/config.json")
    loadFromConfig(cfg)
}
if entries.isEmpty {  // 终极兜底：默认 ⇧⌘2
    entries.append((UInt32(kVK_ANSI_2), UInt32(cmdKey | shiftKey), "/api/shutter"))
}

let app = NSApplication.shared
app.setActivationPolicy(.prohibited)

let handler: EventHandlerUPP = { (_, event, _) -> OSStatus in
    var hkID = EventHotKeyID()
    if let ev = event {
        GetEventParameter(ev, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID),
                          nil, MemoryLayout<EventHotKeyID>.size, nil, &hkID)
    }
    if let path = idToPath[hkID.id] { fire(path) }
    return noErr
}
var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
InstallEventHandler(GetApplicationEventTarget(), handler, 1, &spec, nil, nil)

var nextId: UInt32 = 1
for (kc, mk, path) in entries {
    var ref: EventHotKeyRef?
    let hkID = EventHotKeyID(signature: OSType(0x53484F54) /* 'SHOT' */, id: nextId)
    let st = RegisterEventHotKey(kc, mk, hkID, GetApplicationEventTarget(), 0, &ref)
    if st == noErr {
        idToPath[nextId] = path
        hotKeyRefs.append(ref)
        nextId += 1
    } else {
        FileHandle.standardError.write("shotbox-hotkey: register failed kc=\(kc) mods=\(mk) st=\(st)\n".data(using: .utf8)!)
    }
}
FileHandle.standardError.write("shotbox-hotkey: registered \(idToPath.count) hotkeys\n".data(using: .utf8)!)
app.run()
