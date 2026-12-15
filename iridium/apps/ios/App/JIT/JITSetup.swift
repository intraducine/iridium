// SPDX-License-Identifier: GPL-3.0-or-later
// Madeira Converter Exception: see LICENSE-EXCEPTION.md

import Foundation
import Security
import SwiftUI
import UniformTypeIdentifiers

enum JITMethod: String, CaseIterable, Identifiable {
    case automatic
    case stikDebug
    case builtIn

    var id: String { rawValue }
    var title: String {
        switch self {
        case .automatic: return "Automatic"
        case .stikDebug: return "StikDebug"
        case .builtIn: return "Built-in StikJIT"
        }
    }

    func selectable(builtInAvailable: Bool) -> Self {
        self == .builtIn && !builtInAvailable ? .stikDebug : self
    }

    func resolved(builtInAvailable: Bool) -> Self {
        if self == .automatic { return builtInAvailable ? .builtIn : .stikDebug }
        return selectable(builtInAvailable: builtInAvailable)
    }
}

/// Where Built-in StikJIT's pairing file came from.
enum JITPairingSource: String {
    /// Made by Madeira on this device (iOS 27, OnDevicePairing).
    case onDevice
    /// Imported from a file made on a computer.
    case imported
}

/// This iPhone's remote pairing file for Built-in StikJIT. It is a credential
/// for the device itself, so it lives in the Keychain (this device only, while
/// unlocked), as the Steam sign-in token does, and never in Documents, where
/// the Files app and every Windows program in Madeira could read it. Its bytes
/// go only to the bundled helper, over XPC, for one request. A copy an earlier
/// build left at Documents/StikJIT/pairingFile.plist moves into the Keychain
/// and is deleted.
enum JITPairingFileStore {
    private static let service = "MadeiraJITPairing"
    private static let account = "rppairing"
    private static let sourceKey = "madeiraJITPairingSource"

    static var isImported: Bool { (try? data()) != nil }

    /// Files stored before on-device pairing existed were all imported.
    static var source: JITPairingSource? {
        guard isImported else { return nil }
        return UserDefaults.standard.string(forKey: sourceKey).flatMap(JITPairingSource.init(rawValue:)) ?? .imported
    }

    static func data() throws -> Data {
        moveLegacyFile()
        return try readStored()
    }

    private static func readStored() throws -> Data {
        var result: AnyObject?
        let status = SecItemCopyMatching([
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne
        ] as CFDictionary, &result)
        guard status == errSecSuccess, let data = result as? Data, !data.isEmpty else {
            throw NSError(domain: "MadeiraJIT", code: 11,
                          userInfo: [NSLocalizedDescriptionKey: "No pairing file is stored for this device."])
        }
        return data
    }

    static func importFile(from source: URL) throws {
        let scoped = source.startAccessingSecurityScopedResource()
        defer { if scoped { source.stopAccessingSecurityScopedResource() } }
        let input = try FileHandle(forReadingFrom: source)
        defer { try? input.close() }
        let bytes = try input.read(upToCount: 1024 * 1024 + 1) ?? Data()
        try store(bytes, source: .imported)
    }

    /// Validates an RPPairing plist and makes it the pairing file.
    static func store(_ data: Data, source: JITPairingSource) throws {
        guard !data.isEmpty, data.count <= 1024 * 1024,
              let plist = try? PropertyListSerialization.propertyList(from: data, options: [], format: nil),
              let dictionary = plist as? [String: Any],
              let publicKey = dictionary["public_key"] as? Data, publicKey.count == 32,
              let privateKey = dictionary["private_key"] as? Data, privateKey.count == 32,
              let identifier = dictionary["identifier"] as? String, !identifier.isEmpty else {
            throw NSError(domain: "MadeiraJIT", code: 10,
                          userInfo: [NSLocalizedDescriptionKey:
                            "That is not a StikDebug remote pairing file. Create one with iloader and try again."])
        }
        let item: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account
        ]
        let attributes: [String: Any] = [kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly]
        var status = SecItemUpdate(item as CFDictionary, attributes as CFDictionary)
        if status == errSecItemNotFound {
            let add = item.merging(attributes) { _, new in new }
            status = SecItemAdd(add as CFDictionary, nil)
        }
        guard status == errSecSuccess else {
            throw NSError(domain: "MadeiraJIT", code: 12,
                          userInfo: [NSLocalizedDescriptionKey:
                            "The pairing file could not be saved in the Keychain (\(status)). Unlock this device and try again."])
        }
        guard try readStored() == data else {
            throw NSError(domain: "MadeiraJIT", code: 12,
                userInfo: [NSLocalizedDescriptionKey: "The stored pairing file could not be verified. The original file was kept."])
        }
        UserDefaults.standard.set(source.rawValue, forKey: sourceKey)
    }

    /// Documents/StikJIT/pairingFile.plist, where builds before the Keychain kept it.
    private static var legacyFolder: URL {
        FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("StikJIT", isDirectory: true)
    }

    private static func moveLegacyFile() {
        let manager = FileManager.default
        let file = legacyFolder.appendingPathComponent("pairingFile.plist")
        guard (try? readStored()) == nil, manager.fileExists(atPath: file.path),
              let size = try? file.resourceValues(forKeys: [.fileSizeKey]).fileSize, size <= 1024 * 1024,
              let data = try? Data(contentsOf: file) else { return }
        let kept = UserDefaults.standard.string(forKey: sourceKey).flatMap(JITPairingSource.init(rawValue:)) ?? .imported
        // Deleted only once the Keychain holds it (a locked device keeps it for later).
        if (try? store(data, source: kept)) != nil {
            try? manager.removeItem(at: file)
            if (try? manager.contentsOfDirectory(atPath: legacyFolder.path))?.isEmpty == true {
                try? manager.removeItem(at: legacyFolder)
            }
            LogStore.shared.log("[jit] pairing file moved from Documents into the Keychain")
        }
    }
}

@MainActor
final class JITCoordinator: ObservableObject {
    static let shared = JITCoordinator()

    enum CoordinatorError: LocalizedError {
        case setupRequired(String)
        case pairingMissing
        case scriptMissing

        var errorDescription: String? {
            switch self {
            case .setupRequired(let message): return message
            case .pairingMissing: return "Pair this device or import its pairing file first."
            case .scriptMissing: return "Madeira's JIT script is missing from this installation. Reinstall Madeira."
            }
        }
    }

    /// Why the built-in helper could not reach this device, read from its error.
    enum ConnectionProblem: Equatable {
        /// Nothing answered at LocalDevVPN's address: the VPN is off or not routing.
        case vpn
        /// The device closed the connection, usually because it no longer accepts this
        /// pairing (every new pairing replaces the last).
        case pairing

        init?(helperMessage: String) {
            let text = helperMessage.lowercased()
            let has = { (needles: [String]) in needles.contains(where: text.contains) }
            if has(["connectionreset", "connection reset", "device refused connection"]) {
                self = .pairing
            } else if has(["connectionrefused", "connection refused", "timedout", "timed out",
                           "networkunreachable", "network unreachable", "hostunreachable", "host unreachable", "no route"]) {
                self = .vpn
            } else {
                return nil
            }
        }

        var message: String {
            switch self {
            case .vpn:
                return "Madeira couldn't reach this device. Connect LocalDevVPN, then try again."
            case .pairing:
                return "This device closed the connection, which usually means it no longer accepts Madeira's pairing. Pair again, and check that LocalDevVPN is connected."
            }
        }
    }

    @Published var method: JITMethod {
        didSet { UserDefaults.standard.set(method.rawValue, forKey: "madeiraJITMethod") }
    }
    @Published private(set) var connectionProblem: ConnectionProblem?
    /// What the last loopback check found (nil: none ran). A JIT failure after it found no
    /// lockdownd is a LocalDevVPN problem whatever the helper's message says: a network
    /// that accepts any connection makes the helper's read end early ("early eof").
    private var enableRequest: UUID?
    private var builtInHelper: UUID?
    private var builtInHelperReleased: Bool?
    private var builtInHelperReturned: (() -> Void)?
    private var loopbackAnswered: Bool?
    @Published var showSetup = false
    @Published private(set) var busy = false
    @Published private(set) var status: String?
    @Published private(set) var error: String?
    @Published private(set) var txmPresent: Bool?
    @Published private(set) var pairingImported = JITPairingFileStore.isImported
    @Published private(set) var pairingSource = JITPairingFileStore.source

    private init() {
        method = UserDefaults.standard.string(forKey: "madeiraJITMethod")
            .flatMap(JITMethod.init(rawValue:)) ?? .automatic
    }

    var selectableMethod: JITMethod {
        get { method.selectable(builtInAvailable: MadeiraBuiltInJIT.isAvailable) }
        set { method = newValue.selectable(builtInAvailable: MadeiraBuiltInJIT.isAvailable) }
    }

    var availableMethods: [JITMethod] {
        MadeiraBuiltInJIT.isAvailable ? JITMethod.allCases : [.automatic, .stikDebug]
    }

    var resolvedMethod: JITMethod {
        method.resolved(builtInAvailable: MadeiraBuiltInJIT.isAvailable)
    }

    var automaticDescription: String {
        if resolvedMethod == .builtIn { return "Automatic uses Built-in StikJIT." }
        return StikJITHelper.isAvailable ? "Automatic uses StikDebug." : "Install StikDebug to enable JIT."
    }

    func refreshPairingStatus() {
        pairingImported = JITPairingFileStore.isImported
        pairingSource = JITPairingFileStore.source
    }

    private enum MemoryTarget {
        case offline
        case windows
        case console(minimumBytes: Int)

        var minimumBytes: Int {
            switch self {
            case .offline: return 0
            case .windows: return 16 * 1024 // Madeira's registered regions set the actual minimum.
            case .console(let minimumBytes): return minimumBytes
            }
        }

        var name: String {
            switch self {
            case .offline: return "offline"
            case .windows: return "windows"
            case .console: return "console"
            }
        }
    }

    private var memoryCleanupFailed = false
    private var memoryPreparationInProgress = false
    @Published private(set) var consoleMemoryVerified = false
    var consoleMemoryRequiresRestart: Bool { memoryCleanupFailed }
    var offlineMemoryReady: Bool {
        !memoryCleanupFailed && IridiumMadeiraRuntime.jitMemoryReady &&
            consoleMemoryVerified && ir_jit_memory_has_capacity(0)
    }

    func prepareOfflineMemory(completion: @escaping (Result<Void, Error>) -> Void) {
        if !offlineMemoryReady, IridiumConsoleSession.shared.isActive || IridiumMadeiraRuntime.shared.isBusy {
            let failure = CoordinatorError.setupRequired("Close the current game before preparing JIT for offline play.")
            error = failure.localizedDescription
            completion(.failure(failure))
            return
        }
        prepareMemory(for: .offline, completion: completion)
    }

    func prepareConsoleMemory(minimumBytes: Int = 0, completion: @escaping (Result<Void, Error>) -> Void) {
        prepareMemory(for: .console(minimumBytes: minimumBytes), completion: completion)
    }

    func prepareWindowsMemory(completion: @escaping (Result<Void, Error>) -> Void) {
        prepareMemory(for: .windows, completion: completion)
    }

    private func prepareMemory(for target: MemoryTarget, allowRepair: Bool = true, completion: @escaping (Result<Void, Error>) -> Void) {
        let fail: (String) -> Void = { message in
            self.status = nil; self.error = message
            completion(.failure(CoordinatorError.setupRequired(message)))
        }
        guard !memoryCleanupFailed else {
            fail("JIT cleanup did not finish. Close and reopen Iridium, then enable JIT before going offline.")
            return
        }
        guard !memoryPreparationInProgress, enableRequest == nil, !busy else {
            completion(.failure(CoordinatorError.setupRequired("Wait for the current JIT request to finish."))); return
        }

        let repairing = ir_jit_memory_needs_repair()
        if repairing && (IridiumConsoleSession.shared.isActive || IridiumMadeiraRuntime.shared.isBusy) {
            fail("Close the current game before repairing JIT.")
            return
        }
        let needWindows = !IridiumMadeiraRuntime.jitMemoryReady
        let consoleBytes = target.minimumBytes
        let consolePrepared = ir_jit_memory_has_capacity(consoleBytes)
        let needConsole = !consoleMemoryVerified || !consolePrepared
        let readyMessage: String
        switch target {
        case .offline: readyMessage = "Windows and console JIT are ready for this app session."
        case .windows, .console: readyMessage = "JIT is ready."
        }
        guard needWindows || needConsole else {
            if case .offline = target { status = readyMessage; error = nil; connectionProblem = nil }
            completion(.success(())); return
        }

        let hostJIT = JITInstallation.usesHostJIT
        if hostJIT {
            guard SigningStatus.current.debugged else {
                fail("Turn on Launch with JIT in LiveContainer. Connect LocalDevVPN and reopen Iridium.")
                return
            }
            guard !isDebuggerAttached() else {
                fail("Wait for StikDebug to disconnect, then try Enable JIT again.")
                return
            }
        } else if !MadeiraBuiltInJIT.isAvailable {
            fail(MadeiraBuiltInJIT.unavailableReason ?? "Built-in JIT is unavailable.")
            return
        }

        let prepareWindows = needWindows && (!IridiumMadeiraRuntime.jitMemoryPrepared || !consolePrepared)
        let prepareConsole = needConsole && !consolePrepared
        let verify: (Bool, Bool) -> Void = { windowsAllocated, consoleAllocated in
            self.busy = true
            self.status = "Checking JIT memory…"
            DispatchQueue.global(qos: .userInitiated).async {
                let canVerify = windowsAllocated && consoleAllocated
                let windowsVerified = canVerify && (!needWindows || IridiumMadeiraRuntime.verifyJITMemory())
                let windowsStage = windowsVerified ? "ok" : String(cString: ir_jit_verification_stage())
                let consoleVerified = windowsVerified && (!needConsole || ir_jit_verify_console_memory())
                let consoleStage = consoleVerified ? "ok" : String(cString: ir_jit_verification_stage())
                let repairNeeded = ir_jit_memory_needs_repair()
                DispatchQueue.main.async {
                    if needConsole { self.consoleMemoryVerified = consoleVerified }
                    self.memoryPreparationInProgress = false; self.busy = false
                    let passed = windowsVerified && consoleVerified
                    let canRetry = allowRepair && !repairing && repairNeeded && canVerify &&
                        !IridiumConsoleSession.shared.isActive && !IridiumMadeiraRuntime.shared.isBusy
                    let phase = passed ? "ready" : (canRetry ? "repair" : "failed")
                    RuntimePerformanceDiagnostics.shared.record("jit-\(target.name)-\(phase)")
                    let windowsResult = canVerify ? windowsStage : "skipped"
                    let consoleResult = windowsVerified ? consoleStage : "skipped"
                    LogStore.shared.log("[jit-verify] target=\(target.name) windows=\(windowsResult) console=\(consoleResult) repair=\(repairNeeded)")
                    guard passed else {
                        if windowsResult == "restore-handlers" || consoleResult == "restore-handlers" {
                            self.memoryCleanupFailed = true
                            fail("JIT cleanup failed. Reopen Iridium before starting a game.")
                            return
                        }
                        if canRetry {
                            self.prepareMemory(for: target, allowRepair: false, completion: completion)
                            return
                        }
                        if !canVerify {
                            let region = windowsAllocated ? "shared" : "Windows"
                            fail("Could not prepare \(region) JIT memory. Close other games and try Enable JIT again while connected.")
                        } else if windowsResult == "signal-handler" || consoleResult == "signal-handler" {
                            fail("Another runtime blocked the JIT check. Reopen Iridium and enable JIT before starting a game.")
                        } else {
                            let region = windowsVerified ? "console" : "Windows"
                            fail("Could not verify \(region) JIT. Try Enable JIT again while connected.")
                        }
                        return
                    }
                    self.status = readyMessage; self.error = nil
                    completion(.success(()))
                }
            }
        }

        // A transient failure can reuse intact views. Rebuild only rejected regions.
        if !prepareWindows && !prepareConsole {
            guard !isDebuggerAttached() else {
                fail("Disconnect the debugger, then try Enable JIT again."); return
            }
            memoryPreparationInProgress = true; error = nil; connectionProblem = nil
            verify(true, true)
            return
        }

        let allocate = {
            self.memoryPreparationInProgress = true; self.busy = true
            if prepareConsole { self.consoleMemoryVerified = false }
            self.status = repairing ? "Repairing shared JIT memory…" : "Preparing shared JIT memory…"
            RuntimePerformanceDiagnostics.shared.record("jit-\(target.name)-prepare")
            let started = ProcessInfo.processInfo.systemUptime
            DispatchQueue.global(qos: .userInitiated).async {
                let authorized = {
                    hostJIT ? SigningStatus.current.debugged && !isDebuggerAttached() : isDebuggerAttached()
                }
                let windowsAllocated = !prepareWindows || (authorized() && IridiumMadeiraRuntime.prepareJITMemory())
                let consoleAllocated = !prepareConsole || (windowsAllocated && authorized() &&
                    (hostJIT ? ir_jit_memory_prepare_sized(ir_jit_prepare_host_region, consoleBytes)
                             : ir_jit_memory_prepare_sized(ir_jit_prepare_region, consoleBytes)))
                DispatchQueue.main.async {
                    let elapsed = Int((ProcessInfo.processInfo.systemUptime - started) * 1000)
                    LogStore.shared.log("[jit-memory] target=\(target.name) ms=\(elapsed) windows=\(windowsAllocated) console=\(consoleAllocated)")
                    if hostJIT {
                        guard !isDebuggerAttached() && SigningStatus.current.debugged else {
                            self.memoryPreparationInProgress = false; self.busy = false
                            fail("Reopen Iridium with Launch with JIT in LiveContainer.")
                            return
                        }
                        verify(windowsAllocated, consoleAllocated)
                        return
                    }
                    self.busy = false
                    self.releaseAttachedDebugger { clean in
                        guard clean else {
                            RuntimePerformanceDiagnostics.shared.record("jit-\(target.name)-failed")
                            self.memoryPreparationInProgress = false; self.memoryCleanupFailed = true
                            fail("The JIT helper did not close. Close and reopen Iridium, then enable JIT before going offline.")
                            return
                        }
                        verify(windowsAllocated, consoleAllocated)
                    }
                }
            }
        }

        if hostJIT {
            allocate()
            return
        }
        RuntimePerformanceDiagnostics.shared.record("jit-\(target.name)-attach")
        enable(requiresAttachedDebugger: true, builtInOnly: true) { result in
            guard case .success = result else {
                if case .failure(let failure) = result { self.status = nil; self.error = failure.localizedDescription }
                completion(result); return
            }
            guard self.builtInHelper != nil, self.builtInHelperReleased == nil, isDebuggerAttached() else {
                self.memoryCleanupFailed = self.builtInHelperReleased == false
                fail(self.memoryCleanupFailed ? "The JIT helper did not close. Close and reopen Iridium."
                    : self.builtInHelper != nil ? "The JIT helper stopped. Reconnect LocalDevVPN and try Enable JIT again."
                    : "Disconnect the external debugger, then use Enable JIT with the built-in helper.")
                return
            }
            allocate()
        }
    }

    func enable(requiresAttachedDebugger: Bool = false, builtInOnly: Bool = false, completion: @escaping (Result<Void, Error>) -> Void) {
        if !requiresAttachedDebugger { prepareOfflineMemory(completion: completion); return }
        guard enableRequest == nil, !busy, !memoryPreparationInProgress,
              !requiresAttachedDebugger || builtInHelper == nil || builtInHelperReleased == true || isDebuggerAttached() else {
            LogStore.shared.log("[jit-request] ignored overlapping enable request")
            completion(.failure(NSError(domain: "MadeiraJIT", code: 15,
                userInfo: [NSLocalizedDescriptionKey: "A JIT request is already running."])))
            return
        }
        let token = UUID()
        enableRequest = token
        busy = true
        let finish: (Result<Void, Error>) -> Void = { [weak self] result in
            guard let self, enableRequest == token else { return }
            enableRequest = nil
            busy = false
            completion(result)
        }
        guard SigningStatus.current.debuggable else {
            finish(.failure(NSError(
                domain: "MadeiraJIT", code: 11,
                userInfo: [NSLocalizedDescriptionKey: SigningStatus.notDebuggableMessage])))
            return
        }
        if StikJITHelper.ready && (!requiresAttachedDebugger || isDebuggerAttached()) {
            finish(.success(()))
            return
        }
        error = nil
        status = nil
        connectionProblem = nil
        var resultReceived = false
        ensureLoopback(builtInOnly: builtInOnly, then: { [weak self] restoreOnFailure in
            self?.enableResolved(builtInOnly: builtInOnly) { result in
                guard !resultReceived else { return }
                resultReceived = true
                // Nothing will hold the network open now: put back what the shortcut changed.
                if restoreOnFailure, case .failure = result {
                    JITNetworkShortcut.shared.restoreIfNeeded { finish(result) }
                } else { finish(result) }
            }
        }, stopped: { [weak self] message in
            guard !resultReceived else { return }
            resultReceived = true
            // The shortcut itself failed: say so (no connect action, which would only run
            // it again), skip a JIT attempt that cannot reach the device, and put back
            // whatever it changed before it stopped.
            self?.status = nil
            self?.error = message
            JITNetworkShortcut.shared.restoreIfNeeded {
                finish(.failure(NSError(domain: "MadeiraJIT", code: 14,
                    userInfo: [NSLocalizedDescriptionKey: message])))
            }
        })
    }

    /// PSP holds admission through validation and network restoration. A stale
    /// subscriber can release only the activation it actually acquired.
    func enableForPSP(completion: @escaping (Result<Void, Error>, @escaping IridiumJITCleanup) -> Void) {
        prepareConsoleMemory { [weak self] result in
            guard let self, case .success = result else { completion(result, { $0() }); return }
            let owner = UUID()
            enableRequest = owner; busy = true
            var releasing = false
            var waiters: [() -> Void] = []
            completion(result, { [weak self] done in
                guard let self, self.enableRequest == owner else { done(); return }
                waiters.append(done)
                guard !releasing else { return }
                releasing = true
                // Admission owns network restoration, not the debugger. Even
                // a successful activation is not permission to send a private
                // detach RPC or replace SIGTRAP. Leave helper/debugger lifecycle
                // to its existing owner, including the already-ready path.
                JITNetworkShortcut.shared.restoreIfNeeded {
                    guard self.enableRequest == owner else { return }
                    self.enableRequest = nil; self.busy = false
                    let callbacks = waiters; waiters = []
                    callbacks.forEach { $0() }
                }
            })
        }
    }

    /// PSP owns a distinct script and the original helper completion. Existing
    /// foreign readiness is never permission to issue our BRK protocol.
    var pspRecoveryPending: Bool { JITNetworkShortcut.shared.pspRecoveryPending }

    func beginPSP(attempt: String, hash: String, script: Data,
                  shouldProceed: @escaping () -> Bool,
                  started: @escaping () -> Void,
                  final: @escaping (Bool, Result<MadeiraJITRequest.Response, Error>) -> Void) -> UUID? {
        guard enableRequest == nil, !busy, !pspRecoveryPending, resolvedMethod == .builtIn,
              SigningStatus.current.debuggable, ir_psp_self_trace_clear(),
              IridiumJITHelperSnapshot.validAttemptID(attempt),
              let pairing = try? JITPairingFileStore.data() else { return nil }
        let owner = UUID(); enableRequest = owner; busy = true
        ensureLoopback(then: { [weak self] _ in
            guard self?.enableRequest == owner, shouldProceed() else {
                final(false, .failure(CancellationError())); return
            }
            var request = MadeiraJITRequest.enable(targetPID: getpid(), pairingData: pairing,
                                                   scriptBase64: script.base64EncodedString())
            request.diagnosticAttemptID = attempt
            request.pspProtocolVersion = 2; request.pspAttemptID = attempt; request.pspScriptSHA256 = hash
            guard ir_psp_self_trace_clear() else { final(false, .failure(CancellationError())); return }
            MadeiraBuiltInJIT.send(request, started: started, completion: { final(true, $0) })
        }, stopped: { message in
            final(false, .failure(NSError(domain: "IridiumPSPJIT", code: 1,
                                  userInfo: [NSLocalizedDescriptionKey: message])))
        })
        return owner
    }

    func restorePSP(owner: UUID, completion: @escaping (Bool) -> Void) {
        guard enableRequest == owner else { completion(false); return }
        JITNetworkShortcut.shared.restorePSP { [weak self] result in
            guard let self, enableRequest == owner else { completion(false); return }
            if case .done = result { completion(true) } else { completion(false) }
        }
    }

    func releasePSP(owner: UUID) {
        guard enableRequest == owner else { return }
        enableRequest = nil; busy = false
    }

    /// LocalDevVPN's loopback first (milliseconds when it already works). When it does
    /// not answer and the Madeira JIT shortcut is on, the shortcut turns Cellular Data
    /// off without Wi-Fi and connects LocalDevVPN, and the loopback is checked again
    /// while the VPN settles. Either way JIT is then attempted, so a failure still gets
    /// the usual explanation. `proceed`'s argument: the shortcut ran.
    private func ensureLoopback(builtInOnly: Bool = true, then proceed: @escaping (Bool) -> Void,
                                stopped: @escaping (String) -> Void) {
        let vpnWasUp = LoopbackProbe.vpnInterfaceUp
        LoopbackProbe.check { [weak self] probe in
            LogStore.shared.log(String(format: "[jit-loopback] %@ in %.0f ms (vpn-interface=%d, %@)",
                                       probe.reachable ? "reachable" : "unreachable", probe.milliseconds,
                                       vpnWasUp ? 1 : 0, probe.detail))
            self?.loopbackAnswered = probe.reachable
            guard let self, !probe.reachable, builtInOnly || resolvedMethod == .builtIn,
                  JITNetworkShortcut.shared.canStart else { proceed(false); return }
            status = "Running the \(JITNetworkShortcut.name) shortcut…"
            JITNetworkShortcut.shared.start { [weak self] outcome in
                if case .failed(let why) = outcome {
                    stopped("Your \(JITNetworkShortcut.name) shortcut stopped: \(why) Check its steps in Shortcuts, then try again.")
                    return
                }
                // LocalDevVPN's Connect returns before its tunnel routes (about 5 s
                // on the 18 Pro): go on the moment lockdownd answers.
                self?.status = "Waiting for LocalDevVPN…"
                let waitStart = CFAbsoluteTimeGetCurrent()
                LoopbackProbe.waitUntilReachable(within: 15) { [weak self] probe in
                    LogStore.shared.log(String(format: "[jit-loopback] after the shortcut: %@ after %.1f s (vpn-interface=%d, %@)",
                                               probe.reachable ? "reachable" : "unreachable",
                                               CFAbsoluteTimeGetCurrent() - waitStart,
                                               LoopbackProbe.vpnInterfaceUp ? 1 : 0, probe.detail))
                    self?.loopbackAnswered = probe.reachable
                    proceed(true)
                }
            }
        }
    }

    /// JIT setup's connect action with the Madeira JIT shortcut on: the shortcut connects
    /// LocalDevVPN (turning Cellular Data off without Wi-Fi); then the loopback is checked.
    func connectWithShortcut() {
        guard enableRequest == nil, !busy else { return }
        busy = true
        error = nil
        status = "Running the \(JITNetworkShortcut.name) shortcut…"
        JITNetworkShortcut.shared.start { [weak self] outcome in
            if case .failed(let why) = outcome {
                self?.busy = false
                self?.status = nil
                self?.error = "The \(JITNetworkShortcut.name) shortcut did not run: \(why)."
                return
            }
            LoopbackProbe.waitUntilReachable(within: 15) { [weak self] probe in
                self?.busy = false
                if probe.reachable {
                    self?.connectionProblem = nil
                    self?.status = "LocalDevVPN reaches this device."
                } else {
                    self?.status = nil
                    self?.error = ConnectionProblem.vpn.message
                }
            }
        }
    }

    private func enableResolved(builtInOnly: Bool, _ completion: @escaping (Result<Void, Error>) -> Void) {
        switch builtInOnly ? JITMethod.builtIn : resolvedMethod {
        case .automatic:
            assertionFailure("Automatic must resolve to a concrete JIT method")
        case .stikDebug:
            guard StikJITHelper.isAvailable else {
                let message = IridiumStikDebugRoute.current.unavailableMessage
                error = message
                showSetup = true
                completion(.failure(CoordinatorError.setupRequired(message)))
                return
            }
            busy = true
            status = "Waiting for StikDebug…"
            StikJITHelper.enableJIT { [weak self] result in
                Task { @MainActor in
                    self?.busy = false
                    self?.status = (try? result.get()).map { _ in "StikDebug is attached." }
                    if case .failure(let failure) = result { self?.error = failure.localizedDescription }
                    completion(result)
                }
            }
        case .builtIn:
            guard JITPairingFileStore.isImported else {
                let message = "Pair this device or import its pairing file to finish Built-in StikJIT setup."
                error = message
                showSetup = true
                completion(.failure(CoordinatorError.setupRequired(message)))
                return
            }
            enableBuiltIn(completion: completion)
        }
    }

    func importPairingFile(_ source: URL) {
        do {
            try JITPairingFileStore.importFile(from: source)
            OnDevicePairing.shared.cancel()
            refreshPairingStatus()
            status = "Pairing file imported."
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
    }

    /// OnDevicePairing finished: its file becomes the pairing file and Built-in StikJIT the method.
    func storeOnDevicePairing(_ data: Data) throws {
        try JITPairingFileStore.store(data, source: .onDevice)
        refreshPairingStatus()
        method = .builtIn
        status = "Paired in Madeira."
        error = nil
    }

    func prepareBuiltIn() {
        guard enableRequest == nil, !busy else { return }
        guard SigningStatus.current.debuggable else {
            error = SigningStatus.notDebuggableMessage
            return
        }
        guard MadeiraBuiltInJIT.isAvailable else {
            error = MadeiraBuiltInJIT.unavailableReason
            return
        }
        guard let pairing = try? JITPairingFileStore.data() else {
            error = CoordinatorError.pairingMissing.localizedDescription
            return
        }
        busy = true
        error = nil
        connectionProblem = nil
        status = "Checking LocalDevVPN and the Developer Disk Image…"
        MadeiraBuiltInJIT.send(.prepare(pairingData: pairing)) { [weak self] result in
            guard let self else { return }
            busy = false
            switch result {
            case .success(let response):
                txmPresent = response.txmPresent
                status = response.success ? response.message : nil
                error = response.success ? nil : helperFailure(response.message)
            case .failure(let failure):
                error = failure.localizedDescription
            }
        }
    }

    func enableBuiltIn(completion: @escaping (Result<Void, Error>) -> Void = { _ in }) {
        guard MadeiraBuiltInJIT.isAvailable else {
            let failure = NSError(
                domain: "MadeiraJIT", code: 12,
                userInfo: [NSLocalizedDescriptionKey:
                    MadeiraBuiltInJIT.unavailableReason ?? "Built-in JIT is unavailable."])
            error = failure.localizedDescription
            completion(.failure(failure))
            return
        }
        guard let pairing = try? JITPairingFileStore.data() else {
            error = CoordinatorError.pairingMissing.localizedDescription
            completion(.failure(CoordinatorError.pairingMissing))
            return
        }
        guard let script = StikJITHelper.scriptData else {
            error = CoordinatorError.scriptMissing.localizedDescription
            completion(.failure(CoordinatorError.scriptMissing))
            return
        }

        busy = true
        error = nil
        status = "Starting Madeira's JIT helper…"
        var readinessTimer: Timer?
        var readinessFinished = false
        let helper = UUID()
        builtInHelper = helper; builtInHelperReleased = nil
        MadeiraBuiltInJIT.send(
            .enable(targetPID: getpid(), pairingData: pairing,
                    scriptBase64: script.base64EncodedString()),
            started: { [weak self] in
                self?.status = "Waiting for Madeira's JIT helper to attach…"
                readinessTimer = StikJITHelper.waitForDebugger { [weak self] result in
                    guard !readinessFinished else { return }
                    readinessFinished = true
                    self?.busy = false
                    switch result {
                    case .success:
                        self?.status = "Built-in JIT is attached."
                        self?.error = nil
                    case .failure(let failure):
                        self?.error = failure.localizedDescription
                    }
                    completion(result)
                }
            },
            completion: { [weak self] result in
                if let self, self.builtInHelper == helper {
                    if case .success(let response) = result { self.builtInHelperReleased = response.debuggerReleased == true }
                    else { self.builtInHelperReleased = false }
                    self.builtInHelperReturned?()
                }
                switch result {
                case .success(let response):
                    self?.txmPresent = response.txmPresent
                    LogStore.shared.log("[jit-built-in] \(response.message)",
                                        level: response.success ? .success : .error)
                    if !response.success && !readinessFinished, let self {
                        readinessFinished = true
                        readinessTimer?.invalidate()
                        busy = false
                        let message = helperFailure(response.message)
                        error = message
                        completion(.failure(NSError(
                            domain: "MadeiraJIT", code: 13,
                            userInfo: [NSLocalizedDescriptionKey: message])))
                    }
                case .failure(let failure):
                    if !readinessFinished {
                        readinessFinished = true
                        readinessTimer?.invalidate()
                        self?.busy = false
                        self?.error = failure.localizedDescription
                        completion(.failure(failure))
                    }
                }
            })
    }

    /// A stopped engine releases only this coordinator's original helper request.
    func releaseAttachedDebugger(completion: @escaping (Bool) -> Void) {
        guard enableRequest == nil, !busy else { completion(false); return }
        guard let helper = builtInHelper else { completion(!isDebuggerAttached()); return }
        let owner = UUID(); enableRequest = owner; busy = true
        let attached = isDebuggerAttached()
        var detachReturned = builtInHelperReleased != nil, finished = false
        RuntimeDiagnosticLogFiles.writeConsoleLine("[JIT] Closing owned helper; attached=\(attached ? 1 : 0) returned=\(detachReturned ? 1 : 0).")
        let finish: (Bool) -> Void = { [weak self] clean in
            guard let self, !finished, self.enableRequest == owner else { return }
            finished = true; self.builtInHelperReturned = nil
            guard clean else { completion(false); return } // Keep admission until process restart.
            self.builtInHelper = nil; self.builtInHelperReleased = nil
            JITNetworkShortcut.shared.restorePSP { result in
                guard self.enableRequest == owner else { return }
                guard case .done = result, !JITNetworkShortcut.shared.pspRecoveryPending else {
                    completion(false); return
                }
                self.enableRequest = nil; self.busy = false
                RuntimeDiagnosticLogFiles.writeConsoleLine("[JIT] Owned helper closed.")
                completion(true)
            }
        }
        let check: () -> Void = { [weak self] in
            guard let self, self.builtInHelper == helper, detachReturned,
                  let clean = self.builtInHelperReleased else { return }
            finish(clean && !isDebuggerAttached())
        }
        builtInHelperReturned = check
        if !detachReturned {
            guard builtInHelperReleased == nil else { finish(false); return }
            DispatchQueue.global(qos: .userInitiated).async {
                // The owned Mach debugger request can outlive P_TRACED after backgrounding.
                if !attached { jit_arm_trap_fallback() }
                StikJITHelper.detachDebugger()
                DispatchQueue.main.async { detachReturned = true; check() }
            }
        } else { check() }
        DispatchQueue.main.asyncAfter(deadline: .now() + 10) {
            if !finished {
                RuntimeDiagnosticLogFiles.writeConsoleLine("[JIT] Owned helper cleanup timed out; detach_returned=\(detachReturned ? 1 : 0) helper_returned=\(self.builtInHelperReleased == nil ? 0 : 1).")
                finish(false)
            }
        }
    }

    /// The helper's failure as shown: a connection problem gets its plain explanation
    /// (the helper's own message is already in the log).
    private func helperFailure(_ message: String) -> String {
        connectionProblem = ConnectionProblem(helperMessage: message) ?? (loopbackAnswered == false ? .vpn : nil)
        return connectionProblem?.message ?? message
    }

    func resetDDI() {
        busy = true
        error = nil
        status = "Resetting the Developer Disk Image cache…"
        MadeiraBuiltInJIT.send(.resetDDI) { [weak self] result in
            self?.busy = false
            switch result {
            case .success(let response):
                self?.status = response.success ? response.message : nil
                self?.error = response.success ? nil : response.message
            case .failure(let failure):
                self?.error = failure.localizedDescription
            }
        }
    }
}

/// LocalDevVPN, which built-in JIT and StikDebug reach the device through: open it to
/// connect when it is installed, otherwise its App Store page.
enum LocalDevVPN {
    static let appStore = URL(string: "https://apps.apple.com/us/app/localdevvpn/id6755608044")!
    /// `enable` connects the VPN; `scheme` has LocalDevVPN return to Madeira a second later.
    static let connect = URL(string: "localdevvpn://enable?scheme=madeira")!

    static var isInstalled: Bool { UIApplication.shared.canOpenURL(URL(string: "localdevvpn://")!) }
    static var actionTitle: String { isInstalled ? "Connect LocalDevVPN" : "Get LocalDevVPN" }

    static func open() {
        let installed = isInstalled
        LogStore.shared.log("[jit] LocalDevVPN \(installed ? "connect" : "app-store")")
        UIApplication.shared.open(installed ? connect : appStore)
    }
}

/// The fix a JIT connection problem offers: pair again (rejected pairing) and LocalDevVPN.
/// With the Madeira JIT shortcut on, LocalDevVPN is connected by the shortcut, never by
/// its link: `retry` enables JIT again (which runs the shortcut when the loopback does not
/// answer); without it the shortcut runs on its own.
@MainActor func jitConnectionActions(_ problem: JITCoordinator.ConnectionProblem,
                                     retry: (() -> Void)? = nil,
                                     openSetup: (() -> Void)? = nil,
                                     then dismiss: @escaping () -> Void = {}) -> some View {
    Group {
        if problem == .pairing {
            Button(OnDevicePairing.isSupported ? "Pair Again" : "Open JIT Setup") {
                dismiss()
                if OnDevicePairing.isSupported {
                    JITCoordinator.shared.method = .builtIn
                    OnDevicePairing.shared.start()
                }
                if let openSetup { openSetup() }
                else { JITCoordinator.shared.showSetup = true }
            }
        }
        if JITNetworkShortcut.shared.enabled {
            Button("Connect with \(JITNetworkShortcut.name)") {
                dismiss()
                if let retry { retry() } else { JITCoordinator.shared.connectWithShortcut() }
            }
        } else {
            Button(LocalDevVPN.actionTitle) { dismiss(); LocalDevVPN.open() }
        }
    }
}

struct JITSettingsSection: View {
    @ObservedObject private var coordinator = JITCoordinator.shared
    @ObservedObject private var pairing = OnDevicePairing.shared

    var body: some View {
        Section {
            Picker("Connection method", selection: $coordinator.method) {
                ForEach(JITMethod.allCases) { method in
                    Text(method.title).tag(method)
                }
            }.disabled(coordinator.busy || pairing.active)
            Button {
                coordinator.showSetup = true
            } label: {
                Label("JIT Settings", systemImage: "bolt.badge.clock")
            }
            if coordinator.method == .automatic {
                Text(coordinator.automaticDescription)
                    .font(.caption).foregroundStyle(.secondary)
            }
        } header: {
            Text("JIT · Faster Execution")
        }
        JITShortcutSetupContent(inline: false)
    }
}

/// Presentation-only hosting detection; this does not select StikDebug's route.
enum JITInstallation: String {
    case standalone, liveContainer

    func usesHostJIT(on majorVersion: Int) -> Bool {
        self == .liveContainer && majorVersion == 18
    }

    // UI hints can be overridden. Only the actual host can grant JIT.
    static var usesHostJIT: Bool {
        detected().usesHostJIT(on: ProcessInfo.processInfo.operatingSystemVersion.majorVersion)
    }

    var title: String { self == .liveContainer ? "LiveContainer" : "Standalone" }

    static func detected(
        liveContainerHomePath: String? = ProcessInfo.processInfo.environment["LC_HOME_PATH"],
        bundleURL: URL = Bundle.main.bundleURL,
        documentDirectoryURL: URL? = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask).first
    ) -> Self {
        if liveContainerHomePath?.isEmpty == false { return .liveContainer }
        if bundleURL.standardizedFileURL.path.contains("/Documents/Applications/") { return .liveContainer }
        if documentDirectoryURL?.standardizedFileURL.path.contains("/LiveContainer/Data/Application/") == true {
            return .liveContainer
        }
        return .standalone
    }

    static func overrideSelection(_ saved: String, host: String, detected: Self) -> String {
        guard host == detected.rawValue, Self(rawValue: saved) != nil else { return "automatic" }
        return saved
    }

    static func resolved(_ saved: String, host: String, detected: Self) -> Self {
        Self(rawValue: overrideSelection(saved, host: host, detected: detected)) ?? detected
    }
}

/// Shared setup controls. Inline content owns no navigation or scrolling container;
/// Settings supplies a Form instead. Both presentations use the same coordinator.
struct JITSetupContent: View {
    @ObservedObject private var coordinator = JITCoordinator.shared
    @ObservedObject private var pairing = OnDevicePairing.shared
    @State private var importing = false
    @State private var importError: String?
    @State private var alternateContainerExpanded = false
    @AppStorage(IridiumStikDebugRoute.settingsKey) private var iridiumStikRoute = IridiumStikDebugRoute.standalone.rawValue
    // Only an explicit correction is saved. Never reuse the legacy persisted default.
    @AppStorage("iridium.setup.installationOverride") private var installationOverride = "automatic"
    @AppStorage("iridium.setup.installationOverrideHost") private var installationOverrideHost = ""
    @Binding private var modalPresented: Bool
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.dynamicTypeSize) private var typeSize
    private let inline: Bool
    private let includeShortcut: Bool

    init(inline: Bool = true, modalPresented: Binding<Bool> = .constant(false), includeShortcut: Bool = false) {
        self.inline = inline
        _modalPresented = modalPresented
        self.includeShortcut = includeShortcut
    }

    private var detectedInstallation: JITInstallation { .detected() }
    private var installationLayout: AnyLayout {
        typeSize.isAccessibilitySize
            ? AnyLayout(VStackLayout(alignment: .leading, spacing: 12))
            : AnyLayout(HStackLayout(alignment: .firstTextBaseline, spacing: 16))
    }
    private var installation: JITInstallation {
        .resolved(installationOverride, host: installationOverrideHost, detected: detectedInstallation)
    }
    private var installationSelection: Binding<String> {
        Binding(get: {
            JITInstallation.overrideSelection(self.installationOverride, host: self.installationOverrideHost, detected: self.detectedInstallation)
        }, set: { value in
            self.installationOverrideHost = self.detectedInstallation.rawValue
            self.installationOverride = value
        })
    }
    private func refreshInstallationOverride() {
        installationOverride = installationSelection.wrappedValue
        installationOverrideHost = detectedInstallation.rawValue
    }

    private var pairingLabel: String {
        switch coordinator.pairingSource {
        case .onDevice: return "Paired in Iridium"
        case .imported: return "File imported"
        case nil: return "Not set up"
        }
    }

    var body: some View {
        Group {
            if inline {
                VStack(alignment: .leading, spacing: 24) { sections }
                    .buttonStyle(.bordered)
            } else {
                sections.iridiumRowSurface()
            }
        }
        .fileImporter(isPresented: Binding(get: { importing }, set: {
            importing = $0
            modalPresented = $0
        }), allowedContentTypes: [.propertyList, .data], onCompletion: completeImport)
        .onAppear { refreshInstallationOverride(); coordinator.refreshPairingStatus() }
        .onChange(of: scenePhase) { _, phase in
            if phase == .active { refreshInstallationOverride(); coordinator.refreshPairingStatus() }
        }
        .onDisappear { modalPresented = false }
    }

    @ViewBuilder private var sections: some View {
        JITSetupGroup(inline: inline) {
            installationLayout {
                Text("Installation: \(installation.title)")
                    .font(.subheadline).fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("jitInstallationStatus")
                if !typeSize.isAccessibilitySize { Spacer(minLength: 0) }
                Menu {
                    Picker("Installation", selection: installationSelection) {
                        Text("Automatic").tag("automatic")
                        Text("LiveContainer").tag("liveContainer")
                        Text("Standalone").tag("standalone")
                    }
                } label: { Text("Change").fixedSize(horizontal: true, vertical: false) }
                    .modifier(IridiumFloatingActionStyle(enabled: inline))
                    .accessibilityLabel("Change installation")
                    .accessibilityIdentifier("jitInstallationMenu")
                    .accessibilityValue(installationSelection.wrappedValue == "automatic" ? "Automatic, \(installation.title)" : installation.title)
                    .setupControllerValue("jit.installation", order: 10, selection: installationSelection, values: ["automatic", "liveContainer", "standalone"])
                    .disabled(coordinator.busy || pairing.active)
            }
        }
        if installation == .liveContainer {
            liveContainerSetup
        } else {
            standaloneSetup
            if includeShortcut { JITShortcutSetupContent(inline: inline) }
        }
    }

    @ViewBuilder private var liveContainerSetup: some View {
        JITSetupGroup("Set up LiveContainer", inline: inline) {
            Text("1. In LiveContainer Settings → JIT, choose StikDebug. Import this device’s pairing file in StikDebug.")
                .font(.subheadline)
            if installation.usesHostJIT(on: ProcessInfo.processInfo.operatingSystemVersion.majorVersion) {
                Text("2. In LiveContainer, hold Iridium, open Settings and turn on Launch with JIT. iOS 18 needs no script.")
                    .font(.subheadline)
            } else if let script = Bundle.main.url(forResource: "madeira-jit", withExtension: "js") {
                SetupControllerShare(title: "Save JIT Script", url: script, id: "jit.script", order: 30)
                    .modifier(IridiumFloatingActionStyle(enabled: inline))
                    .disabled(coordinator.busy || pairing.active)
                Text("2. In LiveContainer, hold Iridium and open Settings. Turn on Launch with JIT and Use LiveContainer’s Bundle ID, then set JIT Launch Script to the saved file.")
                    .font(.subheadline)
            } else {
                Label("The JIT script is missing. Reinstall Iridium before setting up LiveContainer.",
                      systemImage: "exclamationmark.triangle").font(.subheadline).foregroundStyle(.red)
            }
            Text("3. Connect LocalDevVPN, then fully close Iridium and reopen it from LiveContainer.")
                .font(.subheadline)
            Button(LocalDevVPN.actionTitle) { LocalDevVPN.open() }
                .modifier(IridiumFloatingActionStyle(enabled: inline))
                .setupControllerTarget("jit.container.vpn", order: 40, action: LocalDevVPN.open)
                .disabled(coordinator.busy || pairing.active)
            DisclosureGroup(isExpanded: $alternateContainerExpanded) {
                Text("In LiveContainer, hold StikDebug and choose Settings → Convert to Shared App. Leave a different container free. In the container that runs Iridium, open Settings → JIT and choose StikDebug (Another LiveContainer).")
                    .font(.subheadline).foregroundStyle(.secondary)
            } label: {
                Text("StikDebug in another container")
                    .setupControllerToggle("jit.container.alternate", order: 50, value: $alternateContainerExpanded, hidesFocusOnTouch: false)
            }
            SetupControllerLink("Get StikDebug", destination: URL(string: "https://github.com/StikDebug/StikDebug/releases/latest")!, id: "jit.container.stik", order: 60)
                .modifier(IridiumFloatingActionStyle(enabled: inline))
            SetupControllerLink("Create a Pairing File", destination: URL(string: "https://github.com/StikDebug/StikDebug-Guide/blob/main/pairing_file.md")!, id: "jit.container.pairingGuide", order: 70)
                .modifier(IridiumFloatingActionStyle(enabled: inline))
            SetupControllerLink("LiveContainer JIT Guide", destination: URL(string: "https://livecontainer.github.io/docs/guides/jit-support")!, id: "jit.container.guide", order: 80)
                .modifier(IridiumFloatingActionStyle(enabled: inline))
        }
    }

    @ViewBuilder private var standaloneSetup: some View {
        connectionMethod
        if coordinator.method != .builtIn {
            JITSetupGroup("StikDebug Location", footer: IridiumStikDebugRoute.current == .standalone
                          ? nil : "Install StikDebug inside the selected container.", inline: inline) {
                Picker("Open StikDebug In", selection: $iridiumStikRoute) {
                    ForEach(IridiumStikDebugRoute.allCases) { route in Text(route.title).tag(route.rawValue) }
                }.setupControllerValue("jit.stik.location", order: 30, selection: $iridiumStikRoute, values: IridiumStikDebugRoute.allCases.map(\.rawValue))
                    .disabled(coordinator.busy || pairing.active)
            }
        }
        if coordinator.resolvedMethod == .builtIn {
            builtInPairing
            JITSetupGroup("Check and enable", inline: inline) {
                Button("Check setup") { coordinator.prepareBuiltIn() }
                    .modifier(IridiumFloatingActionStyle(enabled: inline))
                    .setupControllerTarget("jit.check", order: 80, action: { coordinator.prepareBuiltIn() })
                    .disabled(coordinator.busy || pairing.active || !coordinator.pairingImported)
                Button("Enable JIT") { coordinator.enable { _ in } }
                    .modifier(IridiumFloatingActionStyle(enabled: inline))
                    .setupControllerTarget("jit.enable", order: 90, action: { coordinator.enable { _ in } })
                    .disabled(coordinator.busy || pairing.active || !coordinator.pairingImported)
                Button("Reset Developer Disk Image", role: .destructive) {
                    coordinator.resetDDI()
                }.modifier(IridiumFloatingActionStyle(enabled: inline)).setupControllerTarget("jit.resetDDI", order: 100, action: { coordinator.resetDDI() })
                    .disabled(coordinator.busy || pairing.active)
            }
        } else {
            stikDebugSetup
        }
        statusContent
    }

    private var connectionMethod: some View {
        JITSetupGroup("Connection method", inline: inline) {
            Picker("Method", selection: $coordinator.selectableMethod) {
                ForEach(coordinator.availableMethods) { method in Text(method.title).tag(method) }
            }.setupControllerValue("jit.method", order: 20, selection: $coordinator.selectableMethod, values: coordinator.availableMethods)
                .disabled(coordinator.busy || pairing.active)
            if coordinator.selectableMethod == .automatic {
                Text(coordinator.automaticDescription)
                    .font(.caption).foregroundStyle(.secondary)
            }
            if let reason = MadeiraBuiltInJIT.unavailableReason {
                Text(reason).font(.subheadline).foregroundStyle(.secondary)
            }
            if !inline {
                LabeledContent(IridiumStikDebugRoute.current == .standalone ? "StikDebug" : "Container",
                               value: StikJITHelper.isAvailable ? "Detected" : "Not detected")
            }
        }
    }

    private var builtInPairing: some View {
        JITSetupGroup("Built-in StikJIT", footer: OnDevicePairing.isSupported
                      ? (inline ? "Pairing files stay on this device." : "The pairing file stays in this device’s Keychain.")
                      : (inline ? "Pairing files stay on this device. Pairing here requires iOS 27."
                         : "The pairing file stays in this device’s Keychain. Pairing in Iridium needs iOS 27 or later."), inline: inline) {
            Text(OnDevicePairing.isSupported
                 ? (inline ? "Pair here or import this device’s pairing file."
                    : "1. Pair in Iridium or import this device’s pairing file from a computer.")
                 : (inline ? "Import a pairing file for this device."
                    : "1. Create this device’s pairing file on a computer, then import it."))
                .font(.subheadline)
            LabeledContent("Pairing", value: pairingLabel)
            if OnDevicePairing.isSupported {
                Button(coordinator.pairingSource == .onDevice ? "Pair in Iridium again" : "Pair in Iridium", action: pair)
                    .modifier(IridiumFloatingActionStyle(enabled: inline))
                    .setupControllerTarget("jit.pair", order: 40, action: pair)
                    .disabled(coordinator.busy || pairing.active)
                OnDevicePairingPanel().modifier(IridiumFloatingActionStyle(enabled: inline))
            }
            Button("Import pairing file", action: beginImport)
                .modifier(IridiumFloatingActionStyle(enabled: inline))
                .setupControllerTarget("jit.import", order: 50, action: beginImport)
                .disabled(coordinator.busy || pairing.active)
            SetupControllerLink("How to create a pairing file", destination: URL(string: "https://github.com/StikDebug/StikDebug-Guide/blob/main/pairing_file.md")!, id: "jit.builtIn.guide", order: 60)
                .modifier(IridiumFloatingActionStyle(enabled: inline))
            Text(inline ? "Then connect LocalDevVPN and enable JIT."
                 : "2. Connect LocalDevVPN, then check setup and enable JIT.").font(.subheadline)
            Button(LocalDevVPN.actionTitle) { LocalDevVPN.open() }
                .modifier(IridiumFloatingActionStyle(enabled: inline))
                .setupControllerTarget("jit.builtIn.vpn", order: 70, action: LocalDevVPN.open)
        }
    }

    private var stikDebugSetup: some View {
        JITSetupGroup("StikDebug", footer: inline ? nil : "Iridium sends its own JIT script automatically.", inline: inline) {
            Text(inline ? "Import this device’s pairing file into StikDebug, then connect LocalDevVPN."
                 : "Set up this device’s pairing file in StikDebug, connect LocalDevVPN, then enable JIT.")
                .font(.subheadline)
            if StikJITHelper.isAvailable {
                Button("Use Built-in StikJIT") { coordinator.method = .builtIn }
                    .modifier(IridiumFloatingActionStyle(enabled: inline))
                    .setupControllerTarget("jit.stik.enable", order: 90, action: { coordinator.method = .builtIn })
                    .disabled(coordinator.busy || pairing.active)
            } else if IridiumStikDebugRoute.current == .standalone {
                SetupControllerLink("Install StikDebug", destination: URL(string: "https://github.com/StikDebug/StikDebug/releases/latest")!, id: "jit.stik.install", order: 40)
                    .modifier(IridiumFloatingActionStyle(enabled: inline))
            } else {
                Text(IridiumStikDebugRoute.current.unavailableMessage).foregroundStyle(.secondary)
                SetupControllerLink("Get LiveContainer", destination: URL(string: "https://github.com/LiveContainer/LiveContainer/releases/latest")!, id: "jit.stik.container", order: 40)
                    .modifier(IridiumFloatingActionStyle(enabled: inline))
            }
            SetupControllerLink("How to create a pairing file", destination: URL(string: "https://github.com/StikDebug/StikDebug-Guide/blob/main/pairing_file.md")!, id: "jit.stik.guide", order: 60)
                .modifier(IridiumFloatingActionStyle(enabled: inline))
            Button(LocalDevVPN.actionTitle) { LocalDevVPN.open() }
                .modifier(IridiumFloatingActionStyle(enabled: inline))
                .setupControllerTarget("jit.stik.vpn", order: 70, action: LocalDevVPN.open)
        }
    }

    @ViewBuilder private var statusContent: some View {
        if let importError, coordinator.resolvedMethod == .builtIn {
            JITSetupGroup("Pairing file import", inline: inline) {
                Label(importError, systemImage: "exclamationmark.triangle.fill").foregroundStyle(.red)
                Button("Import another pairing file", action: beginImport)
                    .modifier(IridiumFloatingActionStyle(enabled: inline))
                    .setupControllerTarget("jit.import.retry", order: 110, action: beginImport)
                    .disabled(coordinator.busy || pairing.active)
            }
        }
        if coordinator.busy && coordinator.error == nil {
            JITSetupGroup(inline: inline) { IridiumJITProgress(status: coordinator.status) }
        } else if let error = coordinator.error {
            JITSetupGroup(inline: inline) {
                Label(error, systemImage: "exclamationmark.triangle.fill").foregroundStyle(.red)
                if let problem = coordinator.connectionProblem {
                    if problem == .pairing, coordinator.resolvedMethod == .builtIn {
                        if OnDevicePairing.isSupported {
                            Button("Pair again", action: pairAgain)
                                .modifier(IridiumFloatingActionStyle(enabled: inline))
                                .setupControllerTarget("jit.pair.retry", order: 110, action: pairAgain)
                                .disabled(pairing.active)
                        } else {
                            Button("Import pairing file", action: beginImport)
                                .modifier(IridiumFloatingActionStyle(enabled: inline))
                                .setupControllerTarget("jit.import.recovery", order: 110, action: beginImport)
                                .disabled(coordinator.busy || pairing.active)
                        }
                    }
                    // Already in setup: recover here instead of opening another setup sheet.
                    if JITNetworkShortcut.shared.enabled {
                        Button("Connect with \(JITNetworkShortcut.name)") { coordinator.connectWithShortcut() }
                            .modifier(IridiumFloatingActionStyle(enabled: inline))
                            .setupControllerTarget("jit.connection.retry", order: 120, action: { coordinator.connectWithShortcut() })
                    } else {
                        Button(LocalDevVPN.actionTitle) { LocalDevVPN.open() }
                            .modifier(IridiumFloatingActionStyle(enabled: inline))
                            .setupControllerTarget("jit.connection.vpn", order: 120, action: LocalDevVPN.open)
                    }
                }
            }
        } else if let status = coordinator.status {
            JITSetupGroup(inline: inline) {
                Label(status, systemImage: "checkmark.circle.fill").foregroundStyle(.green)
            }
        }
        if !inline, let txm = coordinator.txmPresent {
            JITSetupGroup(inline: inline) { LabeledContent("TXM/SPTM", value: txm ? "Present" : "Not present") }
        }
    }

    private func pair() { importError = nil; pairing.start() }
    private func pairAgain() { coordinator.method = .builtIn; pair() }

    private func beginImport() {
        guard allowPairingImport() else { return }
        importError = nil
        importing = true
        modalPresented = true
    }

    private func completeImport(_ result: Result<URL, Error>) {
        importing = false
        modalPresented = false
        switch result {
        case .success(let url):
            guard allowPairingImport() else { return }
            importError = nil
            coordinator.importPairingFile(url)
        case .failure(let failure):
            if (failure as NSError).code != NSUserCancelledError {
                importError = failure.localizedDescription
                LogStore.shared.log("[jit-built-in] pairing import failed: \(failure.localizedDescription)",
                                    level: .error)
            }
        }
    }

    private func allowPairingImport() -> Bool {
        guard !coordinator.busy && !pairing.active else {
            importError = pairing.active
                ? "Finish or cancel pairing, then import again."
                : "Wait for JIT setup to finish, then import again."
            return false
        }
        return true
    }
}

/// Installation and opt-in share the runtime's persisted shortcut preference.
/// Adding the shortcut does not claim it is installed or enable it automatically.
struct JITShortcutSetupContent: View {
    @ObservedObject private var shortcut = JITNetworkShortcut.shared
    var inline = true
    private func addShortcut() {
        LogStore.shared.log("[jit-shortcut] add: iCloud link")
        UIApplication.shared.open(JITShortcutFile.iCloudLink)
    }

    var body: some View {
        JITSetupGroup("\(JITNetworkShortcut.name) shortcut", footer:
                        inline ? "Connects LocalDevVPN through Shortcuts. Without Wi-Fi, it temporarily turns off cellular data, then restores cellular data and your previous VPN after launch."
                        : "The shortcut briefly opens Shortcuts to connect LocalDevVPN. On cellular without Wi-Fi, it temporarily turns off cellular data. After launch it restores cellular data and the previous VPN connection.",
                      inline: inline) {
            if JITShortcutFile.supported {
                if !inline { Text("Add the shortcut in Shortcuts, then turn it on here.").font(.subheadline) }
                Button(action: addShortcut) {
                    Label("Add the \(JITNetworkShortcut.name) shortcut", systemImage: "plus.square.on.square")
                }.modifier(IridiumFloatingActionStyle(enabled: inline)).setupControllerTarget("jit.shortcut.online", order: 130, action: addShortcut)
                if let url = JITShortcutFile.url {
                    SetupControllerShare(title: inline ? "Add local copy (offline)" : "No internet connection? Add local copy",
                                         url: url, id: "jit.shortcut.offline", order: 140)
                        .modifier(IridiumFloatingActionStyle(enabled: inline))
                }
            } else {
                Text(inline ? "Requires iOS 27. Connect LocalDevVPN manually."
                     : "This shortcut needs iOS 27 or later. Connect LocalDevVPN manually on this version.")
                    .font(.subheadline).foregroundStyle(.secondary)
            }
            Toggle("Use \(JITNetworkShortcut.name) shortcut", isOn: $shortcut.enabled)
                .setupControllerToggle("jit.shortcut.use", order: 150, value: $shortcut.enabled)
                .disabled(!JITShortcutFile.supported && !shortcut.enabled)
        }
    }
}

/// The same control group can be a native Form section or an inline onboarding group.
private struct JITSetupGroup<Content: View>: View {
    private let title: String?
    private let footer: String?
    private let inline: Bool
    private let content: Content

    init(_ title: String? = nil, footer: String? = nil, inline: Bool,
         @ViewBuilder content: () -> Content) {
        self.title = title
        self.footer = footer
        self.inline = inline
        self.content = content()
    }

    var body: some View {
        if inline {
            VStack(alignment: .leading) {
                if let title { Text(title).font(.headline).accessibilityAddTraits(.isHeader) }
                content
                if let footer { Text(footer).font(.footnote).foregroundStyle(.secondary) }
            }.frame(maxWidth: .infinity, alignment: .leading)
        } else {
            Section {
                content
            } header: {
                if let title { Text(title) }
            } footer: {
                if let footer { Text(footer) }
            }
        }
    }
}

struct JITSetupView: View {
    @ObservedObject private var coordinator = JITCoordinator.shared
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            Form {
                JITSetupContent(inline: false)
                JITShortcutSetupContent(inline: false).iridiumRowSurface()
            }
            .iridiumPageSurface().navigationTitle("JIT Setup")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { coordinator.showSetup = false; dismiss() }
                }
            }
        }
    }
}

struct IridiumJITProgress: View {
    let status: String?
    @State private var started = Date()
    var body: some View {
        TimelineView(.periodic(from: .now, by: 1)) { context in
            HStack(spacing: 12) {
                ProgressView()
                VStack(alignment: .leading, spacing: 4) {
                    Text(status ?? "Preparing JIT…")
                    Text("\(max(0, Int(context.date.timeIntervalSince(started)))) seconds")
                        .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                }
            }.accessibilityElement(children: .combine).accessibilityIdentifier("jitProgress")
        }
    }
}
