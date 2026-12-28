import AppKit

let item = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: false)
NSWorkspace.shared.activateFileViewerSelecting([item])
RunLoop.main.run(until: Date().addingTimeInterval(0.75))
