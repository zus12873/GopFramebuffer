#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host regression suite for busy-backend flip deferral, sleep/MMIO readiness (linked and
unlinked fallback), suspended-confirmation recovery, persistent deferred queue kicks, no-wake
standby enforcement across snapshot/fence continuations, concurrent seqlock backend publication,
stop/startDirect slot protection and asleep-start gating, boot-latch ownership, pre-fill,
linear timeout protection, failed-swap report suppression, cancellation, and stale fence wakes."""
from pathlib import Path
import os, re, subprocess, sys, tempfile

repo = Path(__file__).resolve().parents[1]
source = Path(sys.argv[1]) if len(sys.argv) > 1 else repo / 'NativeLegacyDisplay.cpp'
text = source.read_text()

def extract(start_marker, end_marker, keep_end=''):
    s = text.index(start_marker)
    e = text.index(end_marker, s)
    return text[s:e] + keep_end

def hostify(body):
    body = body.replace('__asm__ volatile("dsb sy" ::: "memory");', '')
    body = body.replace('__asm__ volatile("isb\\n\\tmrs %0, cntpct_el0":"=r"(copyStart));', 'copyStart = 1;')
    body = body.replace('__asm__ volatile("isb\\n\\tmrs %0, cntpct_el0":"=r"(copyEnd));', 'copyEnd = 2;')
    body = body.replace(' override', '')
    body = body.replace('uint32_t lifecycleLock;', 'uint32_t lifecycleLock = 0;')
    body = body.replace('uint32_t lifecycleState;', 'uint32_t lifecycleState = 0;')
    body = body.replace('uint64_t startupGen;', 'uint64_t startupGen = 0;')
    body = body.replace('uint64_t activeStartupGen;', 'uint64_t activeStartupGen = 0;')
    body = body.replace('void *activeStartupThread;', 'void *activeStartupThread = nullptr;')
    body = body.replace('uint32_t validationInFlight;', 'uint32_t validationInFlight = 0;')
    body = body.replace('ActiveThreadSet validationThreads;', 'ActiveThreadSet validationThreads = {};')
    body = body.replace('thread_call_t asyncStopCall;', 'thread_call_t asyncStopCall = nullptr;')
    body = body.replace('IOService *deferredStopProvider;', 'IOService *deferredStopProvider = nullptr;')
    body = body.replace('bool asyncStopPending;', 'bool asyncStopPending = false;')
    body = body.replace('thread_call_t stopDrainCall;', 'thread_call_t stopDrainCall = nullptr;')
    body = body.replace('uint32_t stopDrainInFlight;', 'uint32_t stopDrainInFlight = 0;')
    body = body.replace('uint64_t stopDrainGen;', 'uint64_t stopDrainGen = 0;')
    body = body.replace('uint64_t stopDrainAwakeEpoch;', 'uint64_t stopDrainAwakeEpoch = 0;')
    body = body.replace('void *stopDrainThread;', 'void *stopDrainThread = nullptr;')
    body = body.replace('bool stopDrainMmioKnownReady;', 'bool stopDrainMmioKnownReady = false;')
    body = body.replace('thread_call_t standbyEntryCall;', 'thread_call_t standbyEntryCall = nullptr;')
    body = body.replace('uint32_t standbyEntryInFlight;', 'uint32_t standbyEntryInFlight = 0;')
    body = body.replace('uint64_t standbyEntryGen;', 'uint64_t standbyEntryGen = 0;')
    body = body.replace('uint64_t standbyEntryEpoch;', 'uint64_t standbyEntryEpoch = 0;')
    body = body.replace('void *standbyEntryThread;', 'void *standbyEntryThread = nullptr;')
    body = body.replace('uint32_t pmOffWaiters;', 'uint32_t pmOffWaiters = 0;')
    body = body.replace('ActiveThreadSet pmOffThreads;', 'ActiveThreadSet pmOffThreads = {};')
    body = body.replace('uint32_t pmOffPendingAcks;', 'uint32_t pmOffPendingAcks = 0;')
    body = body.replace('uint64_t pmOffAckEpoch;', 'uint64_t pmOffAckEpoch = 0;')
    body = body.replace('thread_call_t pmWakeCall;', 'thread_call_t pmWakeCall = nullptr;')
    body = body.replace('uint32_t pmWakeInFlight;', 'uint32_t pmWakeInFlight = 0;')
    body = body.replace('uint32_t pmWakeWaiters;', 'uint32_t pmWakeWaiters = 0;')
    body = body.replace('uint64_t pmWakeGen;', 'uint64_t pmWakeGen = 0;')
    body = body.replace('uint64_t pmWakeEpoch;', 'uint64_t pmWakeEpoch = 0;')
    body = body.replace('uint32_t pmWakePendingAcks;', 'uint32_t pmWakePendingAcks = 0;')
    body = body.replace('uint64_t pmWakeAckEpoch;', 'uint64_t pmWakeAckEpoch = 0;')
    body = body.replace('ActiveThreadSet pmWakeThreads;', 'ActiveThreadSet pmWakeThreads = {};')
    body = body.replace('uint32_t pmActiveCalls;', 'uint32_t pmActiveCalls = 0;')
    body = body.replace('ActiveThreadSet pmActiveThreads;', 'ActiveThreadSet pmActiveThreads = {};')
    body = body.replace('uint32_t pmReadyToAck;', 'uint32_t pmReadyToAck = 0;')
    body = body.replace('bool pmTransitionClosing;', 'bool pmTransitionClosing = false;')
    body = body.replace('bool pmStopping;', 'bool pmStopping = false;')
    body = body.replace('bool notifyOnlyWakePending;', 'bool notifyOnlyWakePending = false;')
    body = body.replace('bool gopHasCopiedDesktop;', 'bool gopHasCopiedDesktop = false;')
    body = body.replace('uint64_t fenceWakeOwnerId;', 'uint64_t fenceWakeOwnerId = 0;')
    body = body.replace('bool producerReady;', 'bool producerReady = false;')
    body = body.replace('bool startedAsPrimary;', 'bool startedAsPrimary = false;')
    body = body.replace('bool primaryStartupClaimed;', 'bool primaryStartupClaimed = false;')
    body = body.replace('bool baseStarted;', 'bool baseStarted = false;')
    body = body.replace('const OriginalLegacySwapRequest *failedRetireRequest;', 'const OriginalLegacySwapRequest *failedRetireRequest = nullptr;')
    return body

seqlock_code = extract(
    'static const NativeDpuBackendOps *gDpuBackendOps=nullptr;',
    'extern "C" volatile uint64_t native_legacy_relbuf_notified')

reg_code = extract(
    'extern "C" bool native_dpu_drain_pending_stops(void) {',
    '// M-new-6: Acquire a retained, generation-checked')

# Host-only scheduling points. Keep the sequence operations and callback
# bodies intact, controlling which thread runs immediately before them.
def before_once(body, marker, probe):
    assert body.count(marker) == 1
    return body.replace(marker, probe + marker)

seqlock_code = before_once(seqlock_code, 'static void backendWait() {',
    'static thread_local bool observeJoin = false; static std::atomic<bool> joinBlocked{false};\n')
seqlock_code = before_once(seqlock_code, '    std::this_thread::yield();',
    '    if (observeJoin) joinBlocked.store(true, std::memory_order_release);\n')
seqlock_code = before_once(seqlock_code, '    if(ref.ops->stop) {',
    '    if (afterStopClaim) afterStopClaim();\n')
reg_code = before_once(reg_code, '__atomic_store_n(&gRetiringReaderContended,1u,',
    'if (beforeReaderAnnouncement) beforeReaderAnnouncement();\n            ')
reg_code = before_once(reg_code, '}\nextern "C" int native_dpu_register_backend(',
    '    if (afterRegistryDrain) afterRegistryDrain();\n')

parts = [
    extract('    bool logicalPmReady()', '\n    '),
    extract('    bool validateSwap(', '    // The original slot-188 caller'),
    extract('    void mlSetGopHasCopiedDesktop(', '    static inline uint8_t configuredHalfCopyTransfer('),
    extract('    static void wakeFired(', '    void recordSlotTimeoutDiagnostics()').replace('NativeLegacyDisplay', 'Display').replace('OSObject *owner', 'void *owner'),
    extract('    uint64_t vblankRegistration() const', '    static void hwVblankFired('),
    extract('    uint32_t desiredDirectLayers(', '    void publishInitialLayerProperties('),
    extract('    bool isLegacyValidated(', '    uint64_t traceRequestIds').replace('NativeLegacyDisplay', 'Display').replace('OSObject *owner', 'void *owner'),
    extract('    bool isFamilyOwnedLegacyLocked(', '    const OriginalLegacySwapRequest *gpuRequest=').replace('NativeLegacyDisplay', 'Display').replace('OSObject *owner', 'void *owner'),
    extract('    bool startProducerSync(uint64_t expectedGen=0) {', '    uint32_t desiredDirectLayers(').replace('NativeLegacyDisplay::', 'Display::').replace('NativeLegacyDisplay', 'Display').replace('OSObject *owner', 'void *owner'),
    extract('    static bool validUbwcCoverage(', '    const IOMemoryDescriptor *fenceMemory=').replace('int directSlot(', 'int mapDirectSlot('),
    extract('    static bool resolveCpuSourceSignature(', '    static void fenceFired(').replace('bool gpuWrote(', 'bool queryProducer('),

    extract('    struct Taken {', '    // A new display must not reset'),
    extract('    native_display::ScanReturn scanReturn;', '    // Keep the first successful fence snapshot'),
    extract('    void clearStaged() {', '    void disarmFenceWatch()'),
    extract('    void snapshotLocked(uint64_t expectedDisplayGen=0ull) {', '    // Outcome of one flip() attempt.')
        .replace('NativeLegacyDisplay', 'Display').replace('OSObject *', 'void *'),
    extract('    // Outcome of one flip() attempt.', '    static bool validUbwcCoverage(').replace('NativeLegacyDisplay::', 'Display::').replace('NativeLegacyDisplay', 'Display').replace('OSObject *owner', 'void *owner').replace('OSObject *', 'void *'),
    extract('    static constexpr uint64_t kSleepReplaceTimeoutNs=', '    // The diagnostic screenshot reads the boot memory').replace('NativeLegacyDisplay', 'Display').replace('OSObject *owner', 'void *owner').replace('OSObject *', 'void *'),
    extract('    void fenceTick(bool fromIrq=false) {', '    void armLatchTimer('),
    extract('    void recordSlotTimeoutDiagnostics() {', "    // Back to the boot loader's memory"),
    extract("    // Back to the boot loader's memory", '    bool vsyncWanted() const {'),
    extract('    void startVsync(uint64_t expectedGen=0) {', '    void stopVsync() {').replace('NativeLegacyDisplay::', 'Display::').replace('NativeLegacyDisplay', 'Display').replace('OSObject *owner', 'void *owner'),
    extract('    bool admitGpuOffer() {', '    void free() override')
        .replace('NativeLegacyDisplay', 'Display').replace('OSObject *', 'void *'),
    extract('    void stop(IOService *provider) override {', '    // The panel is already lit')
        .replace('NativeLegacyDisplay::', 'Display::').replace('NativeLegacyDisplay', 'Display').replace('OSObject *owner', 'void *owner').replace('IOMobileFramebufferLegacy::stop(', 'baseStop('),
    extract('    bool runStartupBody(IOService *provider,uint64_t myGen) {', '    // CoreAnimation reads how many layers')
        .replace('NativeLegacyDisplay::', 'Display::').replace('NativeLegacyDisplay', 'Display').replace('OSObject *owner', 'void *owner'),
    extract('    bool startDisplay(IOService *provider,uint64_t expectedGen=0) {', '    void applyPowerStateLocked(')
        .replace('IOMobileFramebufferLegacy::start(', 'baseStart('),
    extract('    void applyPowerStateLocked(', '    // The explicit offline system-client')
        .replace('IOMobileFramebufferLegacy::setPowerState(', 'baseSetPowerState(')
        .replace('NativeLegacyDisplay', 'Display').replace('OSObject *', 'void *'),
    extract('    bool kicking=false,rekick=false;', '    // Multi-layer direct scanout execution path.'),
    extract('    void kickOnce() {', '    // The GPU client reported'),
    extract('    uint64_t pendingSwapTime;', '#if defined(NATIVE_LEGACY_CANCEL_SWAPS)'),
    extract('    bool cancelSwapsAfterTimeout()', '\n    }\n#endif', '\n    }\n'),
    extract('    IOReturn collectCompletionReports(uint32_t swapID,', "    // The client's async result:"),
    extract('    void finishGpuSwap(', '    // Hands the pending head'),
]

# Also extract the production stop() revoke body and startDirect() readiness/backend-start body
stop_revoke_body = hostify(extract(
    '            const uint32_t beforeBoot=d->scanoutSlotMask();',
    '            d->gpuBypassRequest=nullptr;')) + '\n            d->fenceFor=nullptr;d->fenceTarget=0;d->fenceTarget1=0;d->fenceSince=0;d->fenceCaptured=false;d->fenceCapturedBothRings=false;d->fenceSlow=false;d->traceGpuComplete=false;\n            d->timedKickDeferred=false;\n'

ml_evict_body = hostify(extract(
    '        // Keep hardware and snapshot pins even outside the new slot mask.',
    '        publishMultiLayerProperties();'))

methods = '\n'.join(hostify(p) for p in parts).replace('IOMobileFramebufferLegacy::completeCurrentSwap()', 'completeCurrentSwap()')
methods = before_once(methods, '                    armVblankFor(vblankRegistration(),true);',
    '                    if (afterAcceptance) afterAcceptance();\n')
methods = before_once(methods, '        const uint64_t seq=lockRetiringKeys();\n        if(confirmedReplacement)',
    '        if (confirmedReplacement && beforeLatchPublication) beforeLatchPublication();\n')
methods = before_once(methods, '        DrainStopStatus st=DrainStopStatus::NotReady;',
    '        if (gBeforeOffGateStopDrain) gBeforeOffGateStopDrain();\n')
methods = before_once(methods, '        // M2: Claim stopping strictly for myGen BEFORE clearing activeStartupGen',
    '        if (gBeforeGenFailClaimStop) gBeforeGenFailClaimStop();\n')
methods = before_once(methods, '        if(wonStop)runStopFromCaller(provider);',
    '        if (gAfterGenFailClaimStop) gAfterGenFailClaimStop();\n')
methods = before_once(methods, '        __atomic_store_n(&d->standbyEntryThread,currentThreadToken(),__ATOMIC_RELEASE);',
    '        if (beforeStandbyWorker) beforeStandbyWorker();\n')
methods = before_once(methods, '            if(waitRegistry){backendWait();continue;}',
    '            if (waitRegistry && onRegistryWait) onRegistryWait();\n')
methods = before_once(methods, '        // The provider may reenter PM synchronously.',
    '        if (beforePmCutoff) beforePmCutoff();\n')
methods = before_once(methods, '        if(!standbyNotifyLock() || !ensureSnapshotLock())return false;',
    '        if (provisional && beforeClaimLock) beforeClaimLock();\n')
methods = before_once(methods, '            panelPowerOff=false;\n            IOLock *lock=standbyNotifyLock();',
    '            if (beforeOnLock) beforeOnLock();\n')
methods = before_once(methods, '        if(enabled==1 && logicalPmReady() && primary && bootMapping && request) {',
    '        if (beforeValidationRead) beforeValidationRead();\n')
assert 'dsb sy' not in methods
assert 'dsb sy' not in stop_revoke_body

snapshot_end = extract('            const auto rel=d->snapshotPin.end();', '            return kIOReturnSuccess;')
slot_fields = extract('    struct DirectSlot {', '    uint64_t directMapGen=')
fence_info = extract('struct NativeAdrenoSurfaceFenceInfo {', 'extern "C" bool native_adreno_both_rings_fences')
digest_code = extract('static inline uint16_t obs5Crc12(', 'extern "C" uint32_t native_legacy_phase1_latch_snapshot')
presenter = (source.parent / 'NativeGOPPresenter.cpp').read_text()
request_header = (source.parent / 'NativeLegacyRequest.h').read_text()
request_masks = (request_header[request_header.index('static inline int native_legacy_single_layer_state'):request_header.index('// Multi-layer swap')] +
                 request_header[request_header.index('static inline int native_legacy_blank_state'):request_header.index('// IOSurface rows')])

def presenter_part(start, end):
    offset = presenter.index(start)
    return presenter[offset:presenter.index(end, offset)]

presenter_fields = (presenter_part('    bool gpuMode=', 'public:\n    void setMemorySource(') +
                    presenter_part('    bool offer(', 'private:\n    IOReturn transfer('))
presenter_methods = presenter_part('bool NativeGOPPresenter::offer(', 'extern "C" void native_gop_presenter_set_source(')
client_methods = (presenter_part('void NativeGOPClient::stop(', 'void NativeGOPClient::free(') +
                  presenter_part('IOReturn NativeGOPClient::waitAction(', 'IOReturn NativeGOPClient::completeAction('))
WEAK_SYMS_COMMON = r'''
#include <cstdint>
extern "C" unsigned native_ufs_dpu_state = 0x80000000u;
extern "C" volatile uint32_t sheng_system_sleeping = 0;
extern "C" volatile uint32_t gTestMmioReady = 1;
extern "C" uint32_t gSleepReplaceGen = 0;
extern "C" volatile uint32_t gStandbyWantOff = 0;
extern "C" volatile uint32_t gStandbyGatesMmio = 0;
extern "C" volatile uint32_t gTestClocksGated = 0;
extern "C" volatile uint32_t gTestMmioEnterAllow = 1;
extern "C" volatile uint32_t gTestMmioAllowCountdown = 0;
extern "C" volatile uint32_t gTestMmioRaceGateOnEnter = 0;
extern "C" volatile uint64_t gTestClocksGatedAdvanceNs = 0;
extern "C" volatile uint64_t gTestMmioEnterAdvanceNs = 0;
extern "C" volatile uint32_t gMmioEnterCalls = 0;
extern "C" volatile uint32_t gMmioEnterSucceeded = 0;
extern "C" volatile uint32_t gMmioExitCalls = 0;
extern "C" volatile int32_t gMmioActiveUsers = 0;
extern "C" volatile uint32_t gMmioUnderflow = 0;
extern "C" bool gWakeResult = true, gWakeSetsMmioReady = false;
extern "C" unsigned gWakeCalls = 0, gStandbyOnCalls = 0, gStandbyOffCalls = 0, gScanoutReleasedCalls = 0;
extern "C" uint64_t gScanoutSlots[4] = {};
extern "C" uint64_t gNow, gWaitDuration;
extern void (*duringWake)();
extern void (*onStandbyNotify)(bool);
extern void (*onMmioExit)();
extern "C" bool sheng_display_standby_wait_awake(void) {
    __atomic_fetch_add(&gWakeCalls, 1u, __ATOMIC_RELAXED);
    __atomic_fetch_add(&gNow, gWaitDuration, __ATOMIC_RELAXED);
    if (auto run = duringWake) { duringWake = nullptr; run(); }
    if (gWakeResult) __atomic_store_n(&gStandbyWantOff, 0u, __ATOMIC_RELEASE);
    if (gWakeResult && gWakeSetsMmioReady) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    return gWakeResult;
}
extern "C" void sheng_display_standby_notify(bool wantOff) {
    __atomic_store_n(&gStandbyWantOff, wantOff ? 1u : 0u, __ATOMIC_RELEASE);
    if (wantOff) __atomic_fetch_add(&gStandbyOnCalls, 1u, __ATOMIC_RELAXED);
    else __atomic_fetch_add(&gStandbyOffCalls, 1u, __ATOMIC_RELAXED);
    if (auto run = onStandbyNotify) { onStandbyNotify = nullptr; run(wantOff); }
}
extern "C" bool gVblankArmed = false;
extern "C" void sheng_dpu_vblank_arm(bool enable) { gVblankArmed = enable; }
extern "C" void native_dpu_set_scanout_slot(unsigned slot, uint64_t val) { if (slot < 4) gScanoutSlots[slot] = val; }
extern "C" void native_adreno_disarm_display_watch(void) {}
extern "C" void native_adreno_scanout_released(void) { __atomic_fetch_add(&gScanoutReleasedCalls, 1u, __ATOMIC_RELAXED); }
'''

WEAK_SYMS_PRESENT_CPP = WEAK_SYMS_COMMON + r'''
extern "C" void native_dpu_clear_scanout_slot_if_matches(unsigned slot, uint64_t anchor) {
    if (slot < 4 && gScanoutSlots[slot] == anchor) gScanoutSlots[slot] = 0;
}
extern "C" bool sheng_display_standby_mmio_ready(void) {
    if (__atomic_load_n(&gTestMmioReady, __ATOMIC_ACQUIRE) == 0u) return false;
    if (__atomic_load_n(&gStandbyGatesMmio, __ATOMIC_ACQUIRE) != 0u &&
        __atomic_load_n(&gStandbyWantOff, __ATOMIC_ACQUIRE) != 0u) return false;
    return true;
}
extern "C" uint32_t sheng_display_standby_sleep_replace_gen(void) {
    return __atomic_load_n(&gSleepReplaceGen, __ATOMIC_ACQUIRE);
}
extern "C" bool sheng_display_standby_clocks_gated(void) {
    if (const uint64_t adv = __atomic_exchange_n(&gTestClocksGatedAdvanceNs, 0ull, __ATOMIC_ACQ_REL))
        __atomic_fetch_add(&gNow, adv, __ATOMIC_ACQ_REL);
    return __atomic_load_n(&gTestClocksGated, __ATOMIC_SEQ_CST) != 0u;
}
extern "C" bool sheng_display_standby_mmio_enter(void) {
    __atomic_fetch_add(&gMmioEnterCalls, 1u, __ATOMIC_RELAXED);
    if (__atomic_load_n(&gTestClocksGated, __ATOMIC_SEQ_CST) != 0u ||
        __atomic_load_n(&gTestMmioEnterAllow, __ATOMIC_ACQUIRE) == 0u) return false;
    __atomic_fetch_add(&gMmioActiveUsers, 1, __ATOMIC_SEQ_CST);
    if (__atomic_load_n(&gTestClocksGated, __ATOMIC_SEQ_CST) != 0u) {
        __atomic_fetch_sub(&gMmioActiveUsers, 1, __ATOMIC_SEQ_CST);
        return false;
    }
    uint32_t cd = __atomic_load_n(&gTestMmioAllowCountdown, __ATOMIC_ACQUIRE);
    while (cd > 0u) {
        if (__atomic_compare_exchange_n(&gTestMmioAllowCountdown, &cd, cd - 1u, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
            if (cd == 1u) __atomic_store_n(&gTestMmioEnterAllow, 0u, __ATOMIC_RELEASE);
            break;
        }
    }
    if (const uint64_t adv = __atomic_exchange_n(&gTestMmioEnterAdvanceNs, 0ull, __ATOMIC_ACQ_REL))
        __atomic_fetch_add(&gNow, adv, __ATOMIC_ACQ_REL);
    if (__atomic_exchange_n(&gTestMmioRaceGateOnEnter, 0u, __ATOMIC_ACQ_REL) != 0u)
        __atomic_store_n(&gTestClocksGated, 1u, __ATOMIC_SEQ_CST);
    __atomic_fetch_add(&gMmioEnterSucceeded, 1u, __ATOMIC_RELAXED);
    return true;
}
extern "C" void sheng_display_standby_mmio_exit(void) {
    __atomic_fetch_add(&gMmioExitCalls, 1u, __ATOMIC_RELAXED);
    const int32_t prev = __atomic_fetch_sub(&gMmioActiveUsers, 1, __ATOMIC_SEQ_CST);
    if (prev <= 0) __atomic_fetch_add(&gMmioUnderflow, 1u, __ATOMIC_RELAXED);
    if (auto run = __atomic_exchange_n(&onMmioExit, static_cast<void (*)()>(nullptr), __ATOMIC_ACQ_REL)) run();
}
'''

WEAK_SYMS_ABSENT_CPP = WEAK_SYMS_COMMON

WEAK_SYMS_CLOCKS_GATED_ONLY_CPP = WEAK_SYMS_COMMON + r'''
extern "C" bool sheng_display_standby_clocks_gated(void) {
    if (const uint64_t adv = __atomic_exchange_n(&gTestClocksGatedAdvanceNs, 0ull, __ATOMIC_ACQ_REL))
        __atomic_fetch_add(&gNow, adv, __ATOMIC_ACQ_REL);
    return __atomic_load_n(&gTestClocksGated, __ATOMIC_SEQ_CST) != 0u;
}
'''

WEAK_SYMS_NOTIFY_ONLY_CPP = r'''
#include <cstdint>
extern "C" unsigned native_ufs_dpu_state = 0x80000000u;
extern "C" volatile uint32_t sheng_system_sleeping = 0;
extern "C" volatile uint32_t gTestMmioReady = 1;
extern "C" uint32_t gSleepReplaceGen = 0;
extern "C" volatile uint32_t gStandbyWantOff = 0;
extern "C" volatile uint32_t gStandbyGatesMmio = 0;
extern "C" volatile uint32_t gTestClocksGated = 0;
extern "C" volatile uint32_t gTestMmioEnterAllow = 1;
extern "C" volatile uint32_t gTestMmioAllowCountdown = 0;
extern "C" volatile uint32_t gTestMmioRaceGateOnEnter = 0;
extern "C" volatile uint64_t gTestClocksGatedAdvanceNs = 0;
extern "C" volatile uint64_t gTestMmioEnterAdvanceNs = 0;
extern "C" volatile uint32_t gMmioEnterCalls = 0;
extern "C" volatile uint32_t gMmioEnterSucceeded = 0;
extern "C" volatile uint32_t gMmioExitCalls = 0;
extern "C" volatile int32_t gMmioActiveUsers = 0;
extern "C" volatile uint32_t gMmioUnderflow = 0;
extern "C" bool gWakeResult = true, gWakeSetsMmioReady = false;
extern "C" unsigned gWakeCalls = 0, gStandbyOnCalls = 0, gStandbyOffCalls = 0, gScanoutReleasedCalls = 0;
extern "C" uint64_t gScanoutSlots[4] = {};
extern "C" uint64_t gNow, gWaitDuration;
extern void (*duringWake)();
extern void (*onStandbyNotify)(bool);
extern void (*onMmioExit)();
extern "C" void sheng_display_standby_notify(bool wantOff) {
    __atomic_store_n(&gStandbyWantOff, wantOff ? 1u : 0u, __ATOMIC_RELEASE);
    if (wantOff) __atomic_fetch_add(&gStandbyOnCalls, 1u, __ATOMIC_RELAXED);
    else __atomic_fetch_add(&gStandbyOffCalls, 1u, __ATOMIC_RELAXED);
    if (auto run = onStandbyNotify) { onStandbyNotify = nullptr; run(wantOff); }
}
extern "C" bool gVblankArmed = false;
extern "C" void sheng_dpu_vblank_arm(bool enable) { gVblankArmed = enable; }
extern "C" void native_dpu_set_scanout_slot(unsigned slot, uint64_t val) { if (slot < 4) gScanoutSlots[slot] = val; }
extern "C" void native_adreno_disarm_display_watch(void) {}
extern "C" void native_adreno_scanout_released(void) { __atomic_fetch_add(&gScanoutReleasedCalls, 1u, __ATOMIC_RELAXED); }
'''

PREFIX = r'''#include "NativeDpuBackend.h"
#include "NativeScanReturn.h"
#include "NativeSnapshotPin.h"
#include "NativeLatchSchedule.h"
#include "NativeTimedPresent.h"
#include <algorithm>
#include <atomic>
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <sys/mman.h>
#include <thread>
#include <functional>
#include <unordered_map>
#include <vector>
#define NATIVE_LEGACY_MACOS 1
#define NATIVE_LEGACY_CANCEL_SWAPS 1
using IOReturn = int32_t;
using addr64_t = uint64_t;
using vm_size_t = size_t;
static constexpr IOReturn kIOReturnSuccess = 0;
static constexpr IOReturn kIOReturnBadArgument = -536870206;
static constexpr IOReturn kIOReturnNoMemory = -536870211;
static constexpr IOReturn kIOReturnNotReady = -536870184;
static constexpr IOReturn kIOReturnUnsupported = -536870201;
static constexpr uint32_t kIOMapInhibitCache = 8, kIOMapAnywhere = 1, kIOMapReadOnly = 2, kIOMapCopybackCache = 4;
static constexpr unsigned kRequestRect0 = 17, kRequestRect1 = 81, kRequestMasks = 1144;
static constexpr unsigned kRequestDropReasons = 1136, kRequestOptions = 1156, kRequestDims = 1168;
static constexpr unsigned kRequestSurfaces = 3336;
static uint32_t native_legacy_formats[12] = {};
''' + request_masks + r'''
static constexpr unsigned kRequestSwapInfoA = 0, kRequestSwapInfoB = 8;
#include "NativeGOPWire.h"

struct OSObject {
    const char *cls = "IOSurface";
    std::atomic<int> refs{1};
    OSObject() = default;
    OSObject(const OSObject &o) : cls(o.cls), refs(o.refs.load()) {}
    OSObject &operator=(const OSObject &o) { cls = o.cls; refs.store(o.refs.load()); return *this; }
    bool metaCast(const char *name) const { return cls && std::strcmp(cls, name) == 0; }
    void retain() { refs.fetch_add(1, std::memory_order_relaxed); }
    void release() { refs.fetch_sub(1, std::memory_order_acq_rel); }
    std::function<void()> onJoinPM;
    unsigned joinPMCalls = 0;
    void joinPMtree(void *) { if (onJoinPM) onJoinPM(); ++joinPMCalls; }
};
struct IOMemoryMap : OSObject {
    uint8_t *va = nullptr;
    uint64_t pa = 0, len = 0;
    uint64_t getVirtualAddress() const { return reinterpret_cast<uint64_t>(va); }
    uint64_t getPhysicalAddress() const { return pa; }
    uint64_t getLength() const { return len; }
};
struct IOMemoryDescriptor : OSObject {
    uint64_t physical = 0x51000000ull;
    unsigned wires = 0, reads = 0;
    bool failClientMap = false;
    bool failMap = false;
    std::function<void()> onPrepare, onMap, onClientMap, afterFirstRow, onComplete;
    int prepareRet = 0;
    int prepare() { if (onPrepare) onPrepare(); if (prepareRet == 0) ++wires; return prepareRet; }
    void complete() { assert(wires); if (onComplete) onComplete(); --wires; }
    uint64_t getPhysicalSegment(uint64_t off, uint64_t *length, unsigned) {
        assert(wires && off < len); *length = len - off; return physical + off;
    }
    IOMemoryMap mapObj;
    uint64_t len = 100 * 50 * 4;
    IOMemoryDescriptor() { cls = "IOMemoryDescriptor"; }
    uint64_t getLength() const { return len; }
    IOMemoryMap *createMappingInTask(void *, uint64_t, uint32_t) {
        if (onClientMap) onClientMap();
        if (failClientMap) return nullptr;
        mapObj.retain(); return &mapObj;
    }
    IOMemoryMap *map(uint32_t) { if (onMap) onMap(); if (failMap) return nullptr; mapObj.retain(); return &mapObj; }
    uint64_t readBytes(uint64_t, void *dst, uint64_t n) {
        std::memset(dst, 0, n);
        if (++reads == 1 && afterFirstRow) afterFirstRow();
        return n;
    }
};
#define OSDynamicCast(type, expr) static_cast<type *>(expr)
struct OriginalLegacySwapRequest {
    alignas(8) unsigned char raw[4096] = {};
    const OriginalLegacySwapRequest *next = nullptr;
    uint32_t id = 0;
};
struct PE_Video { uint64_t v_baseAddr = 0, v_rowBytes = 400, v_width = 100, v_height = 50, v_depth = 32, v_rotate = 0; };
#define OSSafeReleaseNULL(x) do { if (x) { (x)->release(); (x) = nullptr; } } while (0)
static bool gPanelBlanked = false;
static volatile uint32_t native_legacy_panel_off = 0;
extern "C" volatile uint32_t sheng_system_sleeping __attribute__((weak_import));
extern "C" volatile uint32_t gTestMmioReady;
extern "C" volatile uint32_t gStandbyWantOff;
extern "C" volatile uint32_t gStandbyGatesMmio;
extern "C" volatile uint32_t gTestClocksGated;
extern "C" volatile uint32_t gTestMmioEnterAllow;
extern "C" volatile uint32_t gTestMmioAllowCountdown;
extern "C" volatile uint32_t gTestMmioRaceGateOnEnter;
extern "C" volatile uint64_t gTestClocksGatedAdvanceNs;
extern "C" volatile uint64_t gTestMmioEnterAdvanceNs;
extern "C" volatile uint32_t gMmioEnterCalls;
extern "C" volatile uint32_t gMmioEnterSucceeded;
extern "C" volatile uint32_t gMmioExitCalls;
extern "C" volatile int32_t gMmioActiveUsers;
extern "C" volatile uint32_t gMmioUnderflow;
extern "C" bool gWakeResult, gWakeSetsMmioReady;
extern "C" unsigned gWakeCalls, gStandbyOnCalls, gStandbyOffCalls, gScanoutReleasedCalls;
extern "C" uint64_t gScanoutSlots[4];
extern "C" bool sheng_display_standby_mmio_ready(void) __attribute__((weak_import));
extern "C" bool sheng_display_standby_wait_awake(void) __attribute__((weak_import));
extern "C" bool sheng_display_standby_clocks_gated(void) __attribute__((weak_import));
extern "C" bool sheng_display_standby_mmio_enter(void) __attribute__((weak_import));
extern "C" void sheng_display_standby_mmio_exit(void) __attribute__((weak_import));
extern "C" uint32_t sheng_display_standby_sleep_replace_gen(void) __attribute__((weak_import));
extern "C" uint32_t gSleepReplaceGen;
extern "C" void sheng_display_standby_notify(bool wantOff) __attribute__((weak_import));
extern "C" void sheng_dpu_vblank_arm(bool) __attribute__((weak_import));
extern "C" bool gVblankArmed;
extern "C" void native_dpu_set_scanout_slot(unsigned slot, uint64_t val) __attribute__((weak_import));
extern "C" void native_dpu_clear_scanout_slot_if_matches(unsigned slot, uint64_t anchor) __attribute__((weak_import));
extern "C" void native_adreno_disarm_display_watch(void) __attribute__((weak_import));
extern "C" void native_adreno_scanout_released(void) __attribute__((weak_import));
extern "C" uint64_t gNow = 1000000000ull, gWaitDuration = 0;
static uint64_t mach_absolute_time() { return __atomic_load_n(&gNow, __ATOMIC_ACQUIRE); }
static uint64_t mach_continuous_time() { return __atomic_load_n(&gNow, __ATOMIC_ACQUIRE); }
static void absolutetime_to_nanoseconds(uint64_t t, uint64_t *ns) { *ns = t; }
static unsigned gBootTransfer = 1, gBootRetire = 1, gBootSwapInfo = 1, gBootRelbuf = 1;
static unsigned gBootDpuScanout = 2, gBootOfflinePm = 0, gBootOfflinePhase = 4;
static unsigned gEarlyRetire = 1;
extern "C" unsigned native_ufs_dpu_state __attribute__((weak_import));
static void (*duringLayerRead)() = nullptr;
static bool PE_parse_boot_argn(const char *name, void *out, size_t) {
    if (!std::strcmp(name, "offline-legacy-validate")) { *static_cast<unsigned *>(out) = 1; return true; }
    if (!std::strcmp(name, "dpu-scanout")) { *static_cast<unsigned *>(out) = gBootDpuScanout; return true; }
    if (!std::strcmp(name, "dpu-layers") && duringLayerRead) duringLayerRead();
    if (!std::strcmp(name, "early-retire")) { *static_cast<unsigned *>(out) = gEarlyRetire; return true; }
    if (!std::strcmp(name, "offline-legacy-transfer")) { *static_cast<unsigned *>(out) = gBootTransfer; return true; }
    if (!std::strcmp(name, "offline-legacy-retire")) { *static_cast<unsigned *>(out) = gBootRetire; return true; }
    if (!std::strcmp(name, "legacy-swap-info")) { *static_cast<unsigned *>(out) = gBootSwapInfo; return true; }
    if (!std::strcmp(name, "legacy-relbuf-info")) { *static_cast<unsigned *>(out) = gBootRelbuf; return true; }
    if (!std::strcmp(name, "offline-legacy-pm")) { *static_cast<unsigned *>(out) = gBootOfflinePm; return true; }
    if (!std::strcmp(name, "offline-legacy-phase")) { *static_cast<unsigned *>(out) = gBootOfflinePhase; return true; }
    return false;
}
struct IOPMPowerState { uint32_t version = 0, capabilityFlags = 0; };
static constexpr uint32_t kIOPMDeviceUsable = 1;
static void native_legacy_pm_observed(unsigned, IOReturn, unsigned) {}
static void native_legacy_vsync_observed(unsigned, unsigned) {}
static uint64_t gDummyRingBuf[1][2] = {};
static volatile uint64_t (*native_legacy_ring)[2] = gDummyRingBuf;
static volatile uint32_t *gDiagRingPub = nullptr;
static volatile uint32_t native_legacy_ring_cap = 0;
static void *IOMallocZero(size_t n) { return std::calloc(1, n); }
static void IOFree(void *p, size_t) { std::free(p); }
static PE_Video gConsoleVideo = {};
static bool gConsoleFail = false;
static std::function<void()> gOnConsoleQuery;
static int PE_current_console(PE_Video *v) { if (gOnConsoleQuery) gOnConsoleQuery(); if (gConsoleFail) return -1; *v = gConsoleVideo; return 0; }
static uint64_t native_legacy_direct[16] = {}, native_legacy_frame_lag[8] = {}, native_legacy_latch_stats[8] = {}, native_legacy_e1_stats[16] = {}, native_legacy_c2_stats[8] = {};
static uint64_t native_legacy_sleep_stats[8] = {};
static uint32_t native_legacy_swapstat[16] = {};
static std::function<void(uint64_t)> gAfterCycleCas;
''' + extract('static uint64_t gWakeCycleState=(1ull<<1);', '// The swap lifecycle:').replace(
    'if(__atomic_compare_exchange_n(&gWakeCycleState,&oldState,nextState,false,__ATOMIC_ACQ_REL,__ATOMIC_ACQUIRE)) {\n',
    'if(__atomic_compare_exchange_n(&gWakeCycleState,&oldState,nextState,false,__ATOMIC_ACQ_REL,__ATOMIC_ACQUIRE)) {\n            if(gAfterCycleCas)gAfterCycleCas(nextState);\n',
) + r'''
static void IODelay(unsigned us) { gNow += uint64_t(us) * 1000ull; }
static uint64_t native_legacy_swap_timeouts = 0;
static unsigned gRelbufNotifyCalls = 0, gSwapInfoDispatchCalls = 0;
static uint64_t gLastSwapInfoTime = 0;
static uint32_t gLastRelbufSwapId = 0;
static uint64_t gLastRelbufTime1 = 0, gLastRelbufTime2 = 0;
static IOReturn native_legacy_relbuf_notify(void *, uint32_t swapID, uint64_t t1, uint64_t t2) {
    ++gRelbufNotifyCalls; gLastRelbufSwapId = swapID; gLastRelbufTime1 = t1; gLastRelbufTime2 = t2; return kIOReturnSuccess;
}
static void native_legacy_swap_info_dispatch(void *, void *blob) {
    ++gSwapInfoDispatchCalls;
    struct SwapInfoCopy { uint32_t swapID, pad; uint64_t words[5]; } copy = {};
    std::memcpy(&copy, blob, sizeof(copy));
    gLastSwapInfoTime = copy.words[0];
}
static volatile uint32_t native_legacy_scan_return[4] = {};
static void IOLog(const char *, ...) {}
enum { GpuTraceDisplayLatch = 1, GpuTraceDisplayFence = 2 };
template <typename... Args> static void gpuTraceEvent(Args...) {}
void (*duringWake)() = nullptr;
void (*onStandbyNotify)(bool) = nullptr;
void (*onMmioExit)() = nullptr;
static std::function<void()> beforeFlip;
static void native_legacy_swap_stage(unsigned stage) {
    if (stage == 1 && beforeFlip) beforeFlip();
}
static void native_legacy_transfer_observed(IOReturn, const void *, uint64_t) {}
static void native_legacy_frame_observed(unsigned, unsigned, unsigned, unsigned, unsigned, unsigned) {}
static void native_legacy_frame_colors_observed(const uint32_t *, const uint64_t *, unsigned) {}
static void native_legacy_copy_timing_observed(uint64_t, uint64_t) {}
static void native_legacy_retirement_observed(void *) {}
static unsigned gFillCalls = 0, gCopyCalls = 0, gGpuOfferCalls = 0;
static bool gGpuOfferAccept = false, gFillFail = false, gPrepareScanoutFail = false;
static std::function<void()> gAfterFill;
static bool native_legacy_prepare_scanout() { return !gPrepareScanoutFail; }
static bool native_legacy_fill_pixels(volatile void *dst, uint64_t, uint64_t, uint32_t w, uint32_t h, uint32_t c) {
    ++gFillCalls;
    if (gFillFail) return false;
    if (dst) {
        auto *p = reinterpret_cast<uint32_t *>(const_cast<void *>(dst));
        for (uint32_t i = 0; i < w * h; ++i) p[i] = c;
    }
    if (gAfterFill) gAfterFill();
    return true;
}
static bool native_legacy_copy_layout(volatile void *, uint64_t, uint64_t, const void *, uint64_t, uint64_t, uint32_t, uint32_t) { return true; }
static uint64_t native_legacy_copy_pixels(volatile void *, uint64_t, uint64_t, const void *, uint64_t, uint64_t, uint32_t w, uint32_t h) { ++gCopyCalls; return uint64_t(w) * h * 4; }
static bool native_legacy_gpu_offer(void *, IOMemoryDescriptor *, uint64_t, uint32_t, uint32_t, uint32_t);
static bool native_legacy_is_full_rect(const uint32_t r[4], uint32_t w, uint32_t h) { return r[0] == 0 && r[1] == 0 && r[2] == w && r[3] == h; }
static bool native_legacy_surface_bounds(uint32_t, uint32_t, uint64_t, uint64_t, uint64_t) { return true; }
static bool native_legacy_rect_in_bounds(const uint32_t *, uint32_t, uint32_t) { return true; }
static bool native_legacy_surface_bounds_bpp(uint32_t, uint32_t, uint32_t, uint64_t, uint64_t, uint64_t) { return true; }
static uint64_t native_legacy_center_half[2] = {};
static uint64_t native_legacy_early_retires = 0, native_legacy_early_failures = 0;
static void native_legacy_gpu_fallback_observed(int) {}
static unsigned gFlushCalls = 0;
static std::function<void()> onFlush;
static void flush_dcache64(addr64_t, unsigned, bool) { ++gFlushCalls; if (onFlush) onFlush(); }
static bool gHalfTableNull = false;
static const uint8_t gDummyHalfLut[1] = {};
static const uint8_t *halfTable() { return gHalfTableNull ? nullptr : gDummyHalfLut; }
static void *IOMallocAligned(vm_size_t, size_t) { return nullptr; }
template <typename... Args> static uint64_t native_legacy_copy_diff(Args...) { ++gCopyCalls; return 100 * 50 * 4; }
static IOMemoryDescriptor *gSurfaceDesc = nullptr;
static std::unordered_map<const OSObject *, IOMemoryDescriptor *> gSurfDescMap;
static uint32_t gSurfaceFormat = 0x42475241u, gSurfaceStride = 400;
static IOMemoryDescriptor *native_legacy_surface_descriptor(OSObject *s) {
    auto it = gSurfDescMap.find(s);
    return it != gSurfDescMap.end() ? it->second : gSurfaceDesc;
}
static uint64_t nativeSurfaceStride(OSObject *) { return gSurfaceStride; }
static uint64_t native_legacy_surface_allocation(OSObject *) { return 100 * 50 * (gSurfaceFormat == 0x52476841u ? 8u : 4u); }
static uint32_t native_legacy_surface_format(OSObject *) { return gSurfaceFormat; }
static uint32_t native_legacy_surface_planes(OSObject *) { return 1; }
static uint32_t native_legacy_surface_width(OSObject *) { return 100; }
static uint32_t native_legacy_surface_height(OSObject *) { return 50; }
static bool nativeBgra(uint32_t f, uint32_t p) { return f == 0x42475241u && p == 1; }
static bool nativeHalf(uint32_t f, uint32_t p) { return f == 0x52476841u && p <= 1; }
static bool nativeScanoutFormat(uint32_t f, uint32_t p) { return nativeBgra(f, p) || nativeHalf(f, p); }
static bool gConvertHalfFail = false;
static bool convertHalfRows(volatile void *, uint64_t, uint64_t, const void *, uint64_t, uint64_t, uint32_t, uint32_t) {
    if (gConvertHalfFail) return false;
    ++gCopyCalls;
    return true;
}
static void countFormat(unsigned) {}
static uint32_t native_legacy_refresh_hz() { return 120; }
static bool gBlitFail = false;
template <typename... Args> static int native_legacy_blit_scaled(Args...) { if (gBlitFail) return 0; ++gCopyCalls; return 1; }
struct Phase1Write { Phase1Write() {} };
static void obsInc(unsigned) {}
static void obsSet(unsigned, uint64_t) {}
static uint64_t obsGet(unsigned) { return 0; }
static void confirmObservedLatch(uint64_t) {}
''' + digest_code + r'''
struct IOLock { std::mutex m; };
static bool gFailLockAlloc = false;
static IOLock *IOLockAlloc() { return gFailLockAlloc ? nullptr : new IOLock; }
static void IOLockFree(IOLock *l) { delete l; }
static void IOLockLock(IOLock *l) { if (l) l->m.lock(); }
static void IOLockUnlock(IOLock *l) { if (l) l->m.unlock(); }
// Exercise the production swap slot, including its unlocked mapping window.
using task_t = void *;
using wait_result_t = int;
using IOService = OSObject;
enum { THREAD_ABORTSAFE, THREAD_AWAKENED, THREAD_TIMED_OUT, THREAD_INTERRUPTED,
       kMillisecondScale = 1000000, kIOReturnTimeout = -55, kIOReturnAborted = -56, kIOReturnNotOpen = -57 };
static void IOLockWakeup(IOLock *, void *, bool) {}
static int IOLockSleepDeadline(IOLock *, void *, uint64_t, int) { return THREAD_TIMED_OUT; }
static void clock_interval_to_deadline(uint32_t, int, uint64_t *d) { *d = gNow; }
static int proc_selfpid() { return 1; }
static task_t exitedTask = nullptr;
static std::unordered_map<task_t, unsigned> taskRefs;
static void task_reference(task_t task) { assert(task); ++taskRefs[task]; }
static void task_deallocate(task_t task) {
    assert(taskRefs[task]);
    if (!--taskRefs[task]) taskRefs.erase(task);
}
static bool task_is_active(task_t task) { assert(taskRefs.count(task)); return task != exitedTask; }
static void native_legacy_gpu_bind(void *, IOService *);
static void native_legacy_gpu_delivered(void *);
static void native_legacy_gpu_complete(void *, int);
static bool native_legacy_gpu_offer_admit(void *);
''' + presenter_part('volatile uint64_t native_gop_gpu_offers', 'int proc_selfpid(') + r'''
struct NativeGOPClient;
struct NativeGOPPresenter : OSObject {
    IOLock *gate = nullptr;
    bool online = true;
    void close(NativeGOPClient *) {}
''' + presenter_fields + r'''
};
''' + presenter_methods + r'''
struct IOUserClient : OSObject { void stop(IOService *) {} };
struct IOExternalMethodArguments {
    void *structureInput, *structureOutput;
    void *structureInputDescriptor = nullptr, *structureOutputDescriptor = nullptr;
};
struct NativeGOPClient : IOUserClient {
    NativeGOPPresenter *controller;
    task_t task;
    bool opened = true;
    static IOReturn waitAction(OSObject *, void *, IOExternalMethodArguments *);
    void stop(IOService *);
};
''' + client_methods + r'''
static NativeGOPPresenter *testPresenter = nullptr;
static std::function<void()> gBeforeGpuOffer;
static bool native_legacy_gpu_offer(void *d, IOMemoryDescriptor *m, uint64_t s, uint32_t w, uint32_t h, uint32_t f) {
    ++gGpuOfferCalls;
    if (gBeforeGpuOffer) gBeforeGpuOffer();
    return testPresenter ? testPresenter->offer(d, m, s, w, h, f) : (gGpuOfferAccept && native_legacy_gpu_offer_admit(d));
}
static IOLock *gPhase1LatchLock = nullptr;
struct Phase1DisplayLatchRecord { uint64_t latch_confirm_us, flip_submit_us, validated_us, content_hash64, content_gen, obs5_frame_id, fence_wait_us; uint16_t vsync_hz; uint8_t slot, flags; };
struct Phase1E1Record { uint64_t flip_submit_us, flush_cleared_us; uint32_t validated_delta_us, fence_start_delta_us, surf_wait_us, global_wait_us, global_target, surf_target0, surf_target1; uint16_t flags, slot; };
static constexpr unsigned kPhase1LatchRingCap = 8, kPhase1E1RingCap = 8;
static Phase1DisplayLatchRecord *gPhase1LatchRing = nullptr;
static Phase1E1Record *gPhase1E1Ring = nullptr;
static uint64_t gPhase1LatchWritten = 0, gPhase1E1Written = 0;

struct Backend {
    bool started = true;
    bool routed = false;
    bool supported = true;
    bool unlatched = false;
    bool hasPending = false;
    bool latched = false;
    bool mmioTrap = false;
    bool busyResult = false;
    bool startFail = false;
    unsigned startCalls = 0, canCalls = 0, presentCalls = 0, refusedBusy = 0, pollCalls = 0, released = 0, stopCalls = 0, fenceQueryCalls = 0, busyCalls = 0;
    unsigned autoLatchAfter = 0;
    std::function<void()> onCanScanout, onStart, onStop;
};
static Backend gB, gB2;
static constexpr uint32_t kVigFetchMask = 0x30000;
static uint32_t ctlFetchPipeActive;
static bool bkStart(void *ctx, uint32_t, uint32_t, uint32_t) {
    auto *b = static_cast<Backend *>(ctx);
    assert(!b->mmioTrap);
    ++b->startCalls;
    if (b->onStart) b->onStart();
    if (b->startFail) return false; b->started = true; return true;
}
static bool bkCan(void *ctx, const native_dpu::LayerDesc *, uint32_t) {
    auto *b = static_cast<Backend *>(ctx);
    assert(!b->mmioTrap);
    ++b->canCalls;
    if (b->onCanScanout) b->onCanScanout();
    return b->started && b->supported;
}
static bool bkPresent(void *ctx, const native_dpu::LayerDesc *, uint32_t, bool, uint64_t *) {
    auto *b = static_cast<Backend *>(ctx);
    assert(!b->mmioTrap);
    ++b->presentCalls;
    if (!b->started) return false;
    if (b->unlatched) { ++b->refusedBusy; return false; }
    if (!b->supported) return false;
    b->routed = true;
    ctlFetchPipeActive = kVigFetchMask;
    b->hasPending = true; b->unlatched = true; b->latched = false;
    return true;
}
static bool bkPoll(void *ctx, uint64_t *) {
    auto *b = static_cast<Backend *>(ctx);
    assert(!b->mmioTrap);
    ++b->pollCalls;
    if (!b->started) return false;
    if (!b->hasPending) return false;
    if (b->autoLatchAfter && b->pollCalls >= b->autoLatchAfter) b->latched = true;
    if (!b->latched) return false;
    b->hasPending = false; b->unlatched = false;
    return true;
}
static void bkReleased(void *ctx) { ++static_cast<Backend *>(ctx)->released; }
static void bkStop(void *ctx) {
    auto *b = static_cast<Backend *>(ctx);
    assert(!b->mmioTrap);
    ++b->stopCalls;
    if (b->onStop) b->onStop();
    // A stop detaches firmware routing even before the first presentation.
    ctlFetchPipeActive = 0;
    b->routed = b->started = b->unlatched = b->hasPending = b->latched = false;
}
static bool bkScanoutBusy(void *ctx, uint64_t) {
    auto *b = static_cast<Backend *>(ctx);
    ++b->busyCalls;
    return b->busyResult;
}
static uint32_t gIssued = 1, gRetired = 1;
static bool gKnown = true, gGpuReady = true;
static native_dpu::SurfaceKey gLastFence = {};
static std::function<void()> gOnFenceQuery;
static bool bkQueryFences(void *ctx, const native_dpu::SurfaceKey *keys, uint32_t, uint32_t *sub, uint32_t *ret, uint32_t *st) {
    auto *b = static_cast<Backend *>(ctx);
    ++b->fenceQueryCalls;
    gLastFence = *keys;
    if (gOnFenceQuery) gOnFenceQuery();
    *sub = gIssued; *ret = gGpuReady ? gRetired : 0; *st = 0;
    return gKnown;
}
static NativeDpuBackendOps gOps = {}, gOps2 = {};

static std::unordered_map<uint64_t, const void *> gUbwcCompanions;
static bool companionMatches(uint64_t anchor, const void *comp, bool cur_active) {
    auto it = gUbwcCompanions.find(anchor);
    if (it == gUbwcCompanions.end()) {
        // No registered companion: absence verified for inactive queries; active UBWC without a
        // modeled registry entry remains compatible for host tests that omit companion setup.
        return cur_active ? true : (comp == nullptr);
    }
    if (!cur_active) return false; // companion exists but caller claims inactive/absent
    return comp == it->second;
}
using IOByteCount = uint64_t;
static constexpr unsigned kIOMemoryMapperNone = 0;
static bool gDecoderReady = true;
static bool decoderReady() { return gDecoderReady; }
static auto matchHook = companionMatches;
static auto readyHook = decoderReady;
static IOMemoryDescriptor *gCompanion = nullptr;
static bool acquireCompanion(uint64_t, IOMemoryDescriptor **mem, uint32_t *total, uint32_t *offset, uint32_t *pitch, uint32_t *flags) {
    if (!gCompanion) return false;
    *mem = gCompanion; (*mem)->retain(); (*mem)->prepare();
    *total = 4096 + 512 * 50; *offset = 4096; *pitch = 512; *flags = 64;
    return true;
}
static auto acquireHook = acquireCompanion;
#define native_dpu_ubwc_companion_matches (*matchHook)
#define native_dpu_ubwc_ready (*readyHook)
#define native_dpu_retain_ubwc_companion (*acquireHook)
static std::vector<unsigned> mappedSlots;
static bool (*queryUbwcHook)(uint64_t, uint32_t *, uint32_t *, uint32_t *, uint32_t *) = nullptr;
#define native_dpu_query_ubwc_surface (*queryUbwcHook)
static uint32_t native_ufs_dpu_map(unsigned k, const uint64_t *, unsigned count) {
    mappedSlots.push_back(k);
    return count ? (k + 1) * 0x10000000u : 0;
}
struct IOInterruptEventSource {
    std::atomic<unsigned> interrupts{0};
    std::atomic<bool> enabled{false};
    std::atomic<bool> released{false};
    std::function<void()> onInterrupt;
    static IOInterruptEventSource *nextSource;
    template<class... Args> static IOInterruptEventSource *interruptEventSource(Args...) {
        IOInterruptEventSource *s = nextSource;
        nextSource = nullptr;
        return s;
    }
    void enable() { enabled.store(true, std::memory_order_release); }
    void disable() { enabled.store(false, std::memory_order_release); }
    void release() { released.store(true, std::memory_order_release); }
    void interruptOccurred(void *, void *, int) {
        assert(!released.load(std::memory_order_acquire));
        if (onInterrupt) onInterrupt();
        interrupts.fetch_add(1u, std::memory_order_acq_rel);
    }
};
IOInterruptEventSource *IOInterruptEventSource::nextSource = nullptr;
static void (*gFenceWakeCb)(void *) = nullptr;
static void *gFenceWakeCookie = nullptr;
static std::atomic<unsigned> gFenceWakeRegCalls{0}, gFenceWakeUnregCalls{0};
static void registerAdrenoWake(void (*cb)(void *), void *ctx) {
    gFenceWakeCb = cb;
    gFenceWakeCookie = ctx;
    if (cb) gFenceWakeRegCalls.fetch_add(1u, std::memory_order_relaxed);
    else gFenceWakeUnregCalls.fetch_add(1u, std::memory_order_relaxed);
}
static void (*adrenoWakeRegHook)(void (*)(void *), void *) = nullptr;
#define native_adreno_register_display_wake (*adrenoWakeRegHook)
static void (*gIrq)(void *) = nullptr;
static void *gCookie = nullptr;
static int gRegisterResult = 0;
static int registerVblank(void (*cb)(void *), void *ctx) {
    gIrq = cb; gCookie = ctx; return gRegisterResult;
}
static auto registerHook = registerVblank;
#define sheng_dpu_vblank_register (*registerHook)
''' + fence_info + r'''
static bool legacyQuery(uint32_t *issued, uint32_t *retired) {
    *issued = gIssued; *retired = gGpuReady ? gRetired : 0; return gKnown;
}
static auto legacyHook = legacyQuery;
static bool (*surfHook)(uint64_t, uint64_t, uint64_t, NativeAdrenoSurfaceFenceInfo *) = nullptr;
static bool (*bothHook)(uint32_t *, uint32_t *, uint32_t *, uint32_t *) = nullptr;
static bool (*detailHook)(uint32_t *, uint32_t *, uint32_t *) = nullptr;
static bool (*ringHook)(uint32_t *, uint32_t *) = nullptr;
static void (*watchHook)(uint32_t, uint32_t, uint32_t, bool) = nullptr;
static void (*waitHook)() = nullptr;
#define native_adreno_surface_fence (*surfHook)
#define native_adreno_both_rings_fences (*bothHook)
#define native_adreno_fences_detail (*detailHook)
#define native_adreno_fences (*legacyHook)
#define native_adreno_ring_done_lockfree (*ringHook)
#define native_adreno_arm_display_watch (*watchHook)
#define sheng_gpu_note_display_wait (*waitHook)
using thread_call_param_t = void *;
using thread_call_func_t = void (*)(thread_call_param_t, thread_call_param_t);
using boolean_t = bool;
struct HostThreadCall {
    thread_call_func_t fn = nullptr;
    thread_call_param_t p0 = nullptr;
};
using thread_call_t = HostThreadCall *;
static thread_call_func_t scheduledStop;
static unsigned stopRetryArms;
static std::mutex gHostThreadCallsMu;
static std::vector<std::thread> gHostThreadCalls;
static std::vector<HostThreadCall *> gHostAllocatedCalls;
static void drainHostThreadCalls() {
    for (;;) {
        std::vector<std::thread> batch;
        {
            std::lock_guard<std::mutex> lk(gHostThreadCallsMu);
            if (gHostThreadCalls.empty()) break;
            batch.swap(gHostThreadCalls);
        }
        for (auto &t : batch) if (t.joinable()) t.join();
    }
}
static boolean_t thread_call_free(thread_call_t c) {
    if (!c) return false;
    std::lock_guard<std::mutex> lk(gHostThreadCallsMu);
    auto it = std::find(gHostAllocatedCalls.begin(), gHostAllocatedCalls.end(), c);
    if (it != gHostAllocatedCalls.end()) gHostAllocatedCalls.erase(it);
    delete c;
    return true;
}
static void cleanupHostThreadCalls() {
    drainHostThreadCalls();
    std::vector<HostThreadCall *> copy;
    {
        std::lock_guard<std::mutex> lk(gHostThreadCallsMu);
        copy = gHostAllocatedCalls;
    }
    for (HostThreadCall *c : copy) (void)thread_call_free(c);
}
static std::atomic<int> gFailThreadCallAlloc{0};
static thread_call_t thread_call_allocate(thread_call_func_t fn, thread_call_param_t p0) {
    if (gFailThreadCallAlloc.load(std::memory_order_acquire) != 0) return nullptr;
    auto *c = new HostThreadCall{fn, p0};
    std::lock_guard<std::mutex> lk(gHostThreadCallsMu);
    gHostAllocatedCalls.push_back(c);
    return c;
}
static boolean_t thread_call_enter(thread_call_t c) {
    assert(c && c->fn);
    auto fn = c->fn;
    auto p0 = c->p0;
    std::lock_guard<std::mutex> lk(gHostThreadCallsMu);
    gHostThreadCalls.emplace_back([fn, p0] { fn(p0, nullptr); });
    return false;
}
static void nanoseconds_to_absolutetime(uint64_t ns, uint64_t *abs) { *abs = ns; }
static void thread_call_enter_delayed(thread_call_t c, uint64_t when) {
    assert(c && c->fn && when > gNow); scheduledStop = c->fn; ++stopRetryArms;
}
static uint64_t native_legacy_last_display_wait = 0;
static std::function<void()> beforeReaderAnnouncement, afterAcceptance, afterStopClaim, beforeLatchPublication;
static std::function<void()> beforePmCutoff, afterRegistryDrain;
static std::function<void()> gBeforeOffGateStopDrain, gBeforeGenFailClaimStop, gAfterGenFailClaimStop;
''' + seqlock_code + '\n' + reg_code + r'''
struct Display;
static Display *gDirectDisplay = nullptr;
static uint64_t gDirectDisplayGen = 0;
static uint32_t gDirectDisplayOps = 0;
static ActiveThreadSet gDirectDisplayOpThreads = {};
static bool gDirectDisplayClosing = false;
static IOLock *gSnapshotLock = nullptr;
static IOLock *ensureSnapshotLock() {
    IOLock *lock = __atomic_load_n(&gSnapshotLock, __ATOMIC_ACQUIRE);
    if (lock) return lock;
    IOLock *fresh = IOLockAlloc();
    if (!fresh) return nullptr;
    IOLock *expected = nullptr;
    if (__atomic_compare_exchange_n(&gSnapshotLock, &expected, fresh, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
        return fresh;
    IOLockFree(fresh);
    return expected;
}
struct Timer : OSObject {
    static Timer *next;
    static std::vector<Timer *> nextQueue;
    template<class... Args> static Timer *timerEventSource(Args...) {
        if (!nextQueue.empty()) { Timer *t = nextQueue.front(); nextQueue.erase(nextQueue.begin()); return t; }
        return next;
    }
    unsigned arms = 0, lastUs = 0, cancels = 0; uint64_t due = 0;
    void cancelTimeout() { ++cancels; due = 0; }
    void setTimeoutUS(unsigned us) { ++arms; lastUs = us; due = gNow + uint64_t(us) * 1000ull; }
    void wakeAtTime(uint64_t when) { ++arms; due = when; } };
Timer *Timer::next = nullptr;
std::vector<Timer *> Timer::nextQueue;
using IOTimerEventSource = Timer;
static std::atomic<unsigned> gInRunAction{0}, gRunActionCalls{0};
static std::function<void()> gBeforeRunAction, beforeStandbyWorker, beforeClaimLock, beforeOnLock, beforeValidationRead, onRegistryWait;
struct Rendezvous {
    std::atomic<unsigned> arrived{0};
    void meet() {
        arrived.fetch_add(1, std::memory_order_acq_rel);
        while (arrived.load(std::memory_order_acquire) != 2u) std::this_thread::yield();
    }
};
struct IOWorkLoop {
    using Action = IOReturn (*)(void *, void *, void *, void *, void *);
    mutable std::recursive_mutex gateMutex;
    std::vector<void *> sources;
    static inline thread_local std::vector<const IOWorkLoop *> tHeldGates;
    IOWorkLoop() = default;
    IOWorkLoop(const IOWorkLoop &o) { std::lock_guard<std::recursive_mutex> lk(o.gateMutex); sources = o.sources; }
    IOWorkLoop &operator=(const IOWorkLoop &o) {
        if (this != &o) {
            std::scoped_lock lk(gateMutex, o.gateMutex);
            sources = o.sources;
        }
        return *this;
    }
    bool inGate() const {
        return std::find(tHeldGates.begin(), tHeldGates.end(), this) != tHeldGates.end();
    }
    void removeEventSource(void *src) {
        std::lock_guard<std::recursive_mutex> lk(gateMutex);
        auto it = std::find(sources.begin(), sources.end(), src);
        if (it != sources.end()) sources.erase(it);
    }
    IOReturn addEventSource(void *src) {
        std::lock_guard<std::recursive_mutex> lk(gateMutex);
        sources.push_back(src);
        return kIOReturnSuccess;
    }
    unsigned addedCount() const {
        std::lock_guard<std::recursive_mutex> lk(gateMutex);
        return static_cast<unsigned>(sources.size());
    }
    bool hasSource(void *src) const {
        std::lock_guard<std::recursive_mutex> lk(gateMutex);
        return std::find(sources.begin(), sources.end(), src) != sources.end();
    }
    template<class ActionFn> IOReturn runAction(ActionFn action, void *owner, void *arg = nullptr) {
        if (gBeforeRunAction) gBeforeRunAction();
        std::lock_guard<std::recursive_mutex> lk(gateMutex);
        tHeldGates.push_back(this);
        gRunActionCalls.fetch_add(1u, std::memory_order_relaxed);
        gInRunAction.fetch_add(1u, std::memory_order_acq_rel);
        const IOReturn r = action(owner, arg, nullptr, nullptr, nullptr);
        gInRunAction.fetch_sub(1u, std::memory_order_acq_rel);
        tHeldGates.pop_back();
        return r;
    }
};
static std::vector<const OriginalLegacySwapRequest *> gCompleted;
static std::vector<uint64_t> gCompletedTimes;
static std::vector<IOReturn> gCollectRcs;
static bool gActivateOk = true;
static IOMemoryMap regsMap;
struct IODeviceMemory : OSObject {
    static IODeviceMemory *withRange(unsigned, unsigned) {
        static IODeviceMemory device;
        device.retain();
        return &device;
    }
    IOMemoryMap *map(unsigned) { regsMap.retain(); return &regsMap; }
};
static size_t allocatedBytes;
static void *IOMallocData(size_t bytes) {
    assert(!allocatedBytes);
    allocatedBytes = bytes;
    return std::malloc(bytes);
}
static void IOFreeData(void *p, size_t bytes) {
    assert(p && bytes && bytes == allocatedBytes);
    std::free(p);
    allocatedBytes = 0;
}
struct Display {
    Display() = default;
    Display(const Display &) = default;
    Display &operator=(const Display &) = default;
    ~Display() {
        if (asyncStopCall || stopDrainCall || standbyEntryCall || pmWakeCall) drainHostThreadCalls();
    }
    static constexpr size_t kLegacyCurrentSwap = 0;
    static constexpr size_t kLegacySwapInfoTime = 8;
    static constexpr size_t kLegacySwapInfoHeld = 16;
    const OriginalLegacySwapRequest *currentSwapField = nullptr;
    uint64_t legacySwapInfoTimeField = 0;
    uint16_t legacySwapInfoHeldField = 0;
    uint64_t displayId = __atomic_add_fetch(&gNextDisplayId, 1ull, __ATOMIC_RELAXED);
    IOService *gpuPresenter = nullptr;
    bool gpuDelivered = false, gpuPreviousDesktop = false;
    uint64_t gpuWriterGen = 0;
    unsigned refs = 1;
    void retain() { __atomic_fetch_add(&refs, 1u, __ATOMIC_RELAXED); }
    void release() { assert(__atomic_fetch_sub(&refs, 1u, __ATOMIC_ACQ_REL) > 1u); }
    struct SwapInfo { uint32_t swapID, pad; uint64_t words[5]; };
    static constexpr unsigned kSwapInfoRing = 6;
    SwapInfo swapInfo[kSwapInfoRing] = {};
    unsigned swapInfoRead = 0, swapInfoWrite = 0;
    static bool legacySwapTimeEnabled() { return true; }
    static bool legacyRelbufInfoEnabled() { return true; }
    std::vector<const OriginalLegacySwapRequest *> queue;
    uint32_t nextSwapId = 1;
    void completeCurrentSwap() {
        const OriginalLegacySwapRequest *req = queue.empty() ? nullptr : queue.front();
        currentSwapField = req;
        gCompleted.push_back(req);
        gCompletedTimes.push_back(pendingSwapTime);
        gCollectRcs.push_back(collectCompletionReports(nextSwapId++, nullptr, nullptr, 0));
        currentSwapField = nullptr;
        if (!queue.empty()) queue.erase(queue.begin());
    }
''' + slot_fields + r'''
    IOWorkLoop loop;
    IOWorkLoop *getWorkLoop() { return &loop; }
    static void fenceFired() {}
    static void vsyncFired() {}
    bool validateSwapMultiLayer(const OriginalLegacySwapRequest *) { return false; }
    void handOffConsole() {}
    void native_legacy_swap_validation_observed(bool, unsigned, const OriginalLegacySwapRequest *, OSObject *) {}
    void native_legacy_surface_rejected(uint64_t, uint64_t, uint32_t, uint32_t, uint64_t, uint64_t, uint64_t) {}
    void atomicMaxU32(volatile uint32_t *p, uint32_t v) { if (*p < v) *p = v; }
    static void hwVblankFired() {}
    static void fenceWakeFired() {}
    bool gopSurfaceFence = false, gopFenceIrq = false, gopTimedPresent = false;
    IOInterruptEventSource *fenceWakeSource = nullptr;
    uint64_t fenceWakeOwnerId = 0;
    uint64_t directClock = 0;
    uint64_t *directPages = nullptr;
    static constexpr uint32_t kVig[2] = {0x4000, 0x6000}, kCtlFlush = 0x15018, kBootIova = 0xb8000000U, kBootStride = 0x2fa0;
    static constexpr unsigned kDirectSlots = 4;
    uint32_t regs[0x20000 / 4] = {};
    volatile uint32_t *mdp = regs;
    DirectSlot directSlots[kDirectSlots] = {};
''' + extract('    struct LayerMapping {', '    struct MultiLayerState {') + r'''
    using IOInterruptState = unsigned;
    static inline thread_local unsigned gMlLockDepth = 0;
    IOInterruptState mlLock() const { ++gMlLockDepth; return 0; }
    void mlUnlock(IOInterruptState) const { assert(gMlLockDepth > 0u); --gMlLockDepth; }
    struct MultiLayerState {
        struct Plan { bool valid; const OriginalLegacySwapRequest *request; uint64_t planId; uint64_t retrySince; uint64_t confirmedTime; bool incompatible; bool terminalFailure; bool confirmedPendingRetire; bool gpuBypass; bool copyStatRecorded; uint32_t background; struct { bool active; } layers[native_dpu::kMaxLayers]; } plans[32] = {};
        unsigned maxLayers = 4;
        bool active = true;
        bool yuvEnabled = true, fp16Enabled = true, tenBitEnabled = true;
        bool ubwcEnabled = true;
        uint64_t ubwcCaps = native_dpu::kCapUbwcCompanion | native_dpu::kCapUbwcDirect;
        bool backendActiveSnap = false;
        uint64_t backendStartedGenSnap = 0;
        uint32_t directPagesCapSnap = 0;
        LayerMapping fenceMappings[native_dpu::kMaxLayers] = {};
        static constexpr unsigned kMaxSlots = native_dpu::kMaxDirectSlots;
        uint32_t slotMask = native_dpu::kDefaultSlotMask1Layer;
        uint64_t valEpoch = 0;
        uint32_t allocatingSlotMask = 0, reservedSlotMask = 0;
        uint64_t reservedBackendGen = 0;
        int shownSlots[native_dpu::kMaxLayers] = {-1, -1, -1, -1};
        int pendingSlots[native_dpu::kMaxLayers] = {-1, -1, -1, -1};
        int stagedSlots[native_dpu::kMaxLayers] = {-1, -1, -1, -1};
        struct LayerCurState { bool active = false; uint32_t format = 0; decltype(native_dpu::LayerDesc::geom) geom = {}; decltype(native_dpu::LayerDesc::video) video = {}; native_dpu::UbwcInfo ubwc = {}; } curLayerState[native_dpu::kMaxLayers] = {}, nextLayerState[native_dpu::kMaxLayers] = {}, valLayerState[native_dpu::kMaxLayers] = {};
        uint32_t curBackground = 0, nextBackground = 0, valBackground = 0;
        bool pendingHasCounter = false, haveFrameCounter = false, latchCanceled = false, inheritPendingLayers = false;
        uint32_t pendingStartCounter = 0, lastFrameCounter = 0, pendingActiveCount = 0;
        bool pendingFullReplacement = false, recoveryNeedsFullFrame = false;
        bool gopHasCopiedDesktop = false;
        uint32_t requiredUpdates = 0;
        const OriginalLegacySwapRequest *activeRequest = nullptr;
        DirectSlot slots[kMaxSlots] = {};
    };
    MultiLayerState *ml = nullptr;
    uint32_t directPagesCap = 0;
    void mlSyncCapabilitySnapshotLocked() {
        if (!ml) return;
        ml->backendActiveSnap = backendActive;
        ml->backendStartedGenSnap = backendStartedGen;
        ml->directPagesCapSnap = directPagesCap;
    }
    void mlSyncCapabilitySnapshot() {
        if (!ml) return;
        const IOInterruptState st = mlLock();
        mlSyncCapabilitySnapshotLocked();
        mlUnlock(st);
    }
    uint64_t mlPlanIdOf(const OriginalLegacySwapRequest *r) const {
        if (!ml || !r) return 0ull;
        const IOInterruptState st = mlLock();
        uint64_t id = 0ull;
        for (const auto &p : ml->plans) if (p.valid && p.request == r) { id = p.planId; break; }
        mlUnlock(st);
        return id;
    }
    bool mlIsValidated(const OriginalLegacySwapRequest *r) const {
        if (!ml || !r) return false;
        const IOInterruptState st = mlLock();
        bool found = false;
        for (const auto &p : ml->plans) if (p.valid && p.request == r) { found = true; break; }
        mlUnlock(st);
        return found;
    }
    bool mlSupportsPlan(const MultiLayerState::Plan &p) const {
        if (!ml) return false;
        for (unsigned l = 0; l < native_dpu::kMaxLayers; ++l)
            if (p.layers[l].active && l >= ml->maxLayers) return false;
        return true;
    }
    static inline uint8_t configuredHalfCopyTransfer(uint32_t halfMode) {
        return halfMode == NGP_RGBA16F_ENCODED ? 0u : 1u;
    }
    bool mlPlanCopyRepresentable(const MultiLayerState::Plan &p, bool = true, uint8_t = 1u, bool = false) const {
        if ((p.background & 0x00ffffffu) != 0u) return false;
        for (unsigned l = 1; l < native_dpu::kMaxLayers; ++l)
            if (p.layers[l].active) return false;
        return true;
    }
    DirectSlot *mlSlotPool() { return ml ? ml->slots : directSlots; }
    const DirectSlot *mlSlotPoolConst() const { return ml ? ml->slots : directSlots; }
    unsigned mlSlotCount() const { return ml ? MultiLayerState::kMaxSlots : kDirectSlots; }
    unsigned mlValidatedCount() const { return 0; }
    unsigned validatedCount() const { unsigned c = 0; for (auto *e : validated) if (e) ++c; return c; }
    void mlPruneStaleValidated() {}
    void mlSyncValidatedStateLocked() {}
    void mlSyncValidatedState() {}
    void mlSetSlotAnchor(unsigned, const OSObject *, const IOMemoryDescriptor *, uint64_t) {}
    void mlClearSlotAnchor(unsigned) {}
    void mlClearAllSlotAnchors() {}
    bool isSlotPinned(int k) const {
        if (k < 0) return false;
        if (snapshotPin.isPinnedSlot(k) || (unconfirmedSlotMask & (1u << unsigned(k)))) return true;
        if (ml) {
            for (unsigned l = 0; l < native_dpu::kMaxLayers; ++l)
                if (ml->shownSlots[l] == k || ml->pendingSlots[l] == k || ml->stagedSlots[l] == k) return true;
            return (ml->reservedSlotMask & (1u << unsigned(k))) != 0;
        }
        return k == shownSlot || k == pendingSlot || k == stagedSlot ||
               (backendFlipDeferred && !backendFlipBoot && k == backendFlipSlot);
    }
    struct ValidatedPlan {
        const OriginalLegacySwapRequest *request = nullptr;
        uint64_t retrySince = 0;
        bool gpuBypass = false;
        bool copyStatRecorded = false;
        bool valid = false;
        bool blank = false;
        bool bgUpdated = false;
        uint32_t background = 0;
        struct { bool active = false; bool updated = false; } layers[native_dpu::kMaxLayers] = {};
    };
    bool mlCopyValidatedPlan(const OriginalLegacySwapRequest *, ValidatedPlan *) const { return false; }
    bool mlSuppliesRequiredUpdates(const ValidatedPlan &) const { return true; }
    void mlRemoveValidated(const OriginalLegacySwapRequest *r, bool speculativeOnly = false) {
        if (!ml || !r) return;
        const IOInterruptState st = mlLock();
        for (auto &p : ml->plans) {
            if (p.valid && p.request == r && !(speculativeOnly && (p.retrySince || p.terminalFailure || p.confirmedPendingRetire)))
                p = {};
        }
        mlUnlock(st);
    }
    void mlRemoveValidatedIfId(const OriginalLegacySwapRequest *r, uint64_t expectedId, bool speculativeOnly = true) {
        if (!ml || !r || !expectedId) return;
        const IOInterruptState st = mlLock();
        for (auto &p : ml->plans) {
            if (p.valid && p.request == r && p.planId == expectedId &&
                !(speculativeOnly && (p.retrySince || p.terminalFailure || p.confirmedPendingRetire)))
                p = {};
        }
        mlUnlock(st);
    }
''' + extract('    bool mlIsQueuedSwap(', '    void mlPruneStaleValidated(') + r'''
    bool mlAdoptUnvalidatedSwap(const OriginalLegacySwapRequest *) { return false; }
    MultiLayerState *promoteOnStart = nullptr;
    unsigned promotedKicks = 0;
    bool kickOnceMultiLayer(const OriginalLegacySwapRequest *r, bool = false) {
        if (ml && !__atomic_load_n(&ml->active, __ATOMIC_ACQUIRE) && !backendActive && !backendStartDeferred)
            return false; // M-new-5: single-layer copy fallback when no usable backend exists!
        if (!promoteOnStart) return false;
        assert(ml == promoteOnStart && pendingSwapRequest() == r && !fenceFor);
        ++promotedKicks;
        return true;
    }
    void mlReleaseReservations() { if (ml) { ml->reservedSlotMask = 0; ml->reservedBackendGen = 0; } }
    void resetMultiLayerStateFields() { if (ml) ml->reservedSlotMask = 0; }
    void resetMultiLayerOnCancel() {}
    void maybeInitMultiLayer(const NativeDpuBackendOps *, RetiringBacking *outEvicted = nullptr, unsigned *outEvictedCount = nullptr) {
        if (outEvictedCount) *outEvictedCount = 0u;
        if (!promoteOnStart) return;
        if (!ml) {
            for (unsigned k = 0; k < kDirectSlots; ++k) {
                promoteOnStart->slots[k] = directSlots[k];
                directSlots[k] = {};
            }
            for (unsigned l = 0; l < native_dpu::kMaxLayers; ++l) {
                promoteOnStart->shownSlots[l] = l ? -1 : shownSlot;
                promoteOnStart->pendingSlots[l] = l ? -1 : pendingSlot;
                promoteOnStart->stagedSlots[l] = l ? -1 : stagedSlot;
            }
            ml = promoteOnStart;
        }
''' + ml_evict_body + r'''
    }
    unsigned singleLayerFallbacks = 0;
    void publishOneLayer() {}
    void publishSingleLayerFallback() { ++singleLayerFallbacks; publishOneLayer(); removeProperty("IOMFBDisableFlip"); }
    void removeProperty(const char *) {}
    Timer timer, fenceTimerObj, copyWakeTimer;
    Timer *latchTimer = &timer, *fenceTimer = &fenceTimerObj, *wakeTimer = nullptr;
    IOMemoryMap *bootMapping = nullptr;
    void *shadow = nullptr; uint64_t shadowBytes = 0; bool shadowValid = false;
    bool primary = true, logicalPM = true, transferred = false, gpuRetired = false;
    const OriginalLegacySwapRequest *gpuBypassRequest = nullptr;
    bool gpuBypassNext = false;
    bool gpuOfferCheckGen = false;
    uint64_t gpuOfferExpectedGen = 0;
    bool gpuOfferRejectedByGen = false;
    uint64_t gpuOfferDeadlineAbs = 0;
    bool gpuOfferRejectedByDeadline = false;
    uint64_t fenceMapGen = 0, directMapGen = 0;
    uint32_t gpuDone = 0, gpuFallbacks = 0, gpuFailedStatus = 0;
    const IOMemoryDescriptor *fenceMemory = nullptr;
    uint64_t fencePhysical = 0, fenceMidPhysical = 0, fenceLastPhysical = 0, fenceBackendGen = 0;
    bool fenceUbwcActive = false, fenceUsedBackend = false, fenceCapturedBothRings = false;
    bool timedKickDeferred = false;
    bool directOn = true, directBoot = false, latchCoarseWake = false, phase1 = false;
    IOInterruptEventSource *vblankWakeSource = nullptr;
    uint64_t vblankOwnerId = 0;
    uint32_t legacyValLock = 0;
    uint64_t validatedGen[8] = {};
    uint64_t validatedConfirmedTime[8] = {};
    uint64_t nextValidatedGen = 0;
    uint64_t legacyMetaEpoch = 0;
    uint64_t fenceForGen = 0;
    const OriginalLegacySwapRequest *failedRetireRequest = nullptr;
    uint8_t failedRetireRetries = 0;
    bool initialized = true, pmActive = false;
    bool mockBaseStartResult = true, mockBaseStartPrimary = true;
    IOReturn mockRegPmRet = kIOReturnSuccess, mockChgPmRet = kIOReturnSuccess;
    IOMemoryMap *mockBootMap = nullptr;
    unsigned pmInitCalls = 0, pmStopCalls = 0, baseStartCalls = 0, baseStopCalls = 0, regPmCalls = 0, chgPmCalls = 0;
    std::function<void()> onBaseStart, onPMInit, onPMStop, onBaseStop;
    void PMinit() { if (onPMInit) onPMInit(); ++pmInitCalls; pmActive = initialized; }
    void PMstop() { if (onPMStop) onPMStop(); ++pmStopCalls; pmActive = false; }
    std::function<void()> afterPmPublication;
    IOReturn registerPowerDriver(void *, IOPMPowerState *, unsigned) {
        if (afterPmPublication) afterPmPublication();
        ++regPmCalls;
        return mockRegPmRet;
    }
    IOReturn changePowerStateToPriv(unsigned long) { ++chgPmCalls; return mockChgPmRet; }
    void announcePoweredByFirmware() {}
    bool baseStart(IOService *) {
        ++baseStartCalls;
        if (onBaseStart) onBaseStart();
        if (!mockBaseStartResult) return false;
        if (mockBaseStartPrimary) {
            if (!promotePrimarySingleton(__atomic_load_n(&activeStartupGen, __ATOMIC_ACQUIRE))) return false;
        }
        primary = mockBaseStartPrimary;
        startedAsPrimary = mockBaseStartPrimary;
        if (mockBootMap) { mockBootMap->retain(); bootMapping = mockBootMap; }
        return true;
    }
    void baseStop(IOService *) {
        ++baseStopCalls;
        if (onBaseStop) onBaseStop();
    }
    IOReturn baseSetPowerState(unsigned long, IOService *) { return kIOReturnSuccess; }
    uint32_t pmAckCalls = 0;
    std::function<void()> onPmAck;
    IOReturn acknowledgeSetPowerState() {
        __atomic_fetch_add(&pmAckCalls, 1u, __ATOMIC_ACQ_REL);
        if (onPmAck) onPmAck();
        return kIOReturnSuccess;
    }
    Timer *vsyncTimer = nullptr;
    bool vsyncArmed = false;
    uint64_t vsyncNext = 0;
    uint32_t hwVblankWatchdogMisses = 0;
    bool mockVsyncWanted = false;
    bool vsyncWanted() const { return mockVsyncWanted; }
    bool gopDirectPipeline = false, gopVsyncPll = false, gopLatch2Stage = false, fenceWatchArmed = false;
    bool backendActive = false;
    native_dpu::FetchLayout lastBackendLayout = {};
    bool hasBackendLayout = false;
    uint64_t lastConfirmedLatchUs = 0, vsyncPllAnchor = 0, stagedContentHash = 0;
    uint64_t vsyncInterval = 0, vsyncPllMaxSlew = 0, latchLeadAbs = 0, latchPollAbs = 0, latchStart = 0, obsValidatedUs = 0;
    uint64_t latchCoarseSleeps = 0, latchFinePolls = 0, latchCoarseOvershoots = 0, lastConfirmedLatchAbs = 0;
    uint64_t pendingContentHash = 0, pendingFlipSubmitUs = 0, pendingFenceWaitUs = 0, prevConfirmedHash = 0;
    uint32_t stagedFenceWaitUs = 0, obsContentGen = 0, stagedObs5FrameId = 0, pendingObs5FrameId = 0, lastFenceWaitUs = 0;
    uint32_t vsyncHz = 120;
    uint8_t stagedDigestFlags = 0, pendingDigestFlags = 0;
    bool hasPrevConfirmedHash = false;
    int shownSlot = 0, pendingSlot = -1, stagedSlot = -1;
    uint32_t shownStride = 0, stagedStride = 0;
    const OriginalLegacySwapRequest *validated[8] = {};
    uint64_t validatedAt[8] = {}, validatedAtMach[8] = {}, traceRequestIds[8] = {}, traceNextRequest = 0;
    const OriginalLegacySwapRequest *latchRequest = nullptr, *stagedRequest = nullptr, *gpuRequest = nullptr, *fenceFor = nullptr;
    uint32_t fenceTarget = 0, fenceTarget1 = 0;
    uint64_t fenceSince = 0;
    bool fenceCaptured = false, fenceSlow = false, traceGpuComplete = false;
    bool e1HaveSurf = false;
    uint32_t e1SurfTarget[2] = {};
    uint32_t e1SurfEpoch = 0;
    uint64_t e1StartUs = 0, e1SurfReadyUs = 0, e1GlobalReadyUs = 0;
    uint16_t e1Flags = 0;
    uint64_t gpuTraceRequest = 0, gpuLength = 0;
    bool stagedReady = false;
    struct E1Snapshot { bool valid; uint32_t globalTarget,surfTarget[2]; uint64_t startUs,surfReadyUs,globalReadyUs; uint16_t flags; uint32_t fenceWaitUs; } pendingE1 = {}, stagedE1 = {};
    native_timed_present::PeriodEstimator periodEst = {};
    uint64_t measuredPeriod = 0;
    void getDisplayDimensions(uint32_t *w, uint32_t *h) const { *w = 100; *h = 50; }
    const OriginalLegacySwapRequest *pendingSwapRequest() const { return queue.empty() ? nullptr : queue.front(); }
    const OriginalLegacySwapRequest *queuedAfter(const OriginalLegacySwapRequest *r) const {
        for (size_t i = 0; i + 1 < queue.size(); ++i) if (queue[i] == r) return queue[i + 1];
        return r ? r->next : nullptr;
    }
    bool validate(const OriginalLegacySwapRequest *r, bool isBlank = false) {
        ValidationAdmissionGuard valGuard(this);
        if (!valGuard.admitted) return false;
        if (!addValidated(r, valGuard.admitGen)) return false;
        publishValidationBlankIntent(isBlank, __atomic_add_fetch(&blankIntentSeq, 1ull, __ATOMIC_ACQ_REL), valGuard.admitGen);
        return true;
    }
    uint64_t traceId(const OriginalLegacySwapRequest *) { return 1; }
    uint64_t validatedMachAt(const OriginalLegacySwapRequest *) const { return 0; }
    static uint64_t nowUs() { return gNow / 1000; }
    void stat(unsigned i) { if (i < 16) ++native_legacy_swapstat[i]; }
    void note(unsigned, int, const OriginalLegacySwapRequest *, bool = true) {}
    void noteFlipDelay(const OriginalLegacySwapRequest *) {}
    void noteSurface(OSObject *, IOMemoryDescriptor *) {}
    void obsPath(unsigned) {}
    static uint32_t halfOfferFormat() { return 0; }
    bool presentNotDue(const OriginalLegacySwapRequest *) const { return false; }
    int slotForSurface = 1;
    bool slotEvictable(unsigned k) const {
        return !(int(k) == shownSlot || int(k) == pendingSlot || int(k) == stagedSlot ||
                 snapshotPin.isPinnedSlot(int(k)) || (unconfirmedSlotMask & (1u << k)));
    }
    unsigned directSlotCalls = 0;
    bool failSecondDirectSlot = false;
    bool changeBackingOnSecondDirectSlot = false;
    unsigned gpuWroteCalls = 0;
    int directSlot(OSObject *s, IOMemoryDescriptor *m) {
        ++directSlotCalls;
        if (directPages) return mapDirectSlot(s, m);
        if (slotForSurface < 0) return -1;
        if (failSecondDirectSlot && directSlotCalls >= 2) {
            directSlots[slotForSurface].surface = nullptr;
            directSlots[slotForSurface].memory = nullptr;
            directSlots[slotForSurface].iova = 0;
            directSlots[slotForSurface].physical = 0;
            return -1;
        }
        const bool cacheHit = (directSlots[slotForSurface].surface == s && directSlots[slotForSurface].memory == m);
        directSlots[slotForSurface].surface = s;
        directSlots[slotForSurface].memory = m;
        if (!cacheHit) {
            directSlots[slotForSurface].mappedBackendGen = backendActive ? backendStartedGen : 0ull;
            directSlots[slotForSurface].mappedActivationSeq = backendActive ? backendActivationSeq : 0ull;
            directSlots[slotForSurface].mapGen = ++directMapGen;
        } else if (backendActive && !directSlots[slotForSurface].ubwc.active &&
                   (directSlots[slotForSurface].mappedBackendGen != backendStartedGen ||
                    directSlots[slotForSurface].mappedActivationSeq != backendActivationSeq)) {
            directSlots[slotForSurface].mappedBackendGen = backendStartedGen;
            directSlots[slotForSurface].mappedActivationSeq = backendActivationSeq;
            directSlots[slotForSurface].mapGen = ++directMapGen;
        }
        if (changeBackingOnSecondDirectSlot && directSlotCalls >= 2) {
            directSlots[slotForSurface].physical = 0x180002000ull;
            directSlots[slotForSurface].ubwc.active = true;
            directSlots[slotForSurface].ubwc.pixelPitch = 400;
        }
        return slotForSurface;
    }
    // Preserve descriptor identity instrumentation separately from the
    // physical SurfaceKey captured by bkQueryFences.
    bool gpuReady = true;
    uint64_t lastFencePhys = 0;
    bool gpuWrote(const OriginalLegacySwapRequest *req, const DirectSlot *slot, E1Snapshot *out,
                  IOMemoryDescriptor *cpuSource = nullptr) {
        ++gpuWroteCalls;
        gGpuReady = gpuReady;
        lastFencePhys = reinterpret_cast<uint64_t>(cpuSource);
        return queryProducer(req, slot, out, cpuSource);
    }
    void armLatchTimer(bool) { suspendedPollArmed = false; latchTimerDeadlineAbs = gNow + 150000ull; ++timer.arms; timer.lastUs = 150; timer.due = latchTimerDeadlineAbs; }
    void disarmFenceWatch() { fenceWatchArmed = false; }
    bool activateOnlyPendingSwap(const OriginalLegacySwapRequest *r) { return gActivateOk && !queue.empty() && queue.front() == r; }
    unsigned kickCalls = 0;
    void armVsync() {
        ++kickCalls;
        const uint32_t life = __atomic_load_n(&lifecycleState, __ATOMIC_ACQUIRE);
        if ((life != kLifeStarting && life != kLifeActive) || !isBlankIntentAuthorized()) return;
        if (!vsyncTimer || vsyncArmed || !vsyncWanted()) return;
        vsyncArmed = true;
        vsyncTimer->wakeAtTime(gNow + vsyncInterval);
    }
    // Production snapshot begin/end guard mirror
    bool snapshotBeginAllowed() const {
        return directOn && !directBoot && !backendBootConfirmPending && !bootScanoutUncertain &&
               !(backendFlipDeferred && backendFlipBoot) && shownSlot >= 0 && bootMapping && shownStride;
    }
    void finishSnapshotEnd() {
        auto *d = this;
''' + snapshot_end + r'''
    }
    void runProductionStopRevokeOnly() {
        while (__atomic_load_n(&stopDrainInFlight, __ATOMIC_SEQ_CST) != 0u) backendWait();
        {
            BackendGuard guard(lifecycleLock);
            pmTransitionClosing = true;
        }
        while (__atomic_load_n(&pmOffWaiters, __ATOMIC_SEQ_CST) != 0u ||
               __atomic_load_n(&standbyEntryInFlight, __ATOMIC_SEQ_CST) != 0u ||
               __atomic_load_n(&pmWakeWaiters, __ATOMIC_SEQ_CST) != 0u ||
               __atomic_load_n(&pmWakeInFlight, __ATOMIC_SEQ_CST) != 0u) backendWait();
        Display *d = this;
        struct Det {
            bool needBackendStopDrain, mmioReadyForStop, bootConfirmed;
            IOMemoryMap *mdpMap; uint64_t *directPages; uint32_t directPagesCap;
        } detBuf = {}, *det = &detBuf;
        {
            std::lock_guard<std::recursive_mutex> lk(loop.gateMutex);
            d->producerReady = false;
            d->failedRetireRetries = 0u;
            d->failedRetireRequest = nullptr;
            removeVblank(__atomic_exchange_n(&d->vblankOwnerId, 0ull, __ATOMIC_ACQ_REL));
            removeFenceWake(__atomic_exchange_n(&d->fenceWakeOwnerId, 0ull, __ATOMIC_ACQ_REL));
''' + stop_revoke_body + r'''
        }
        if (det->needBackendStopDrain && det->mmioReadyForStop) {
            const bool drained = (drainPendingBackendStops(det->mmioReadyForStop, 0, displayId) == DrainStopStatus::Ok);
            if (drained && det->bootConfirmed) {
                d->unconfirmedSlotMask = 0;
                d->bootScanoutUncertain = false;
                d->backendOwned = false;
            }
        }
    }
    void runProductionStopRevoke() {
        runProductionStopRevokeOnly();
        releasePrimarySingleton();
        __atomic_store_n(&lifecycleState, kLifeStopped, __ATOMIC_RELEASE);
    }
    // m-new-2: Directly invoke the REAL extracted production stop(IOService *provider) — zero approximation!
    void runProductionFullStop(IOService *provider = nullptr) {
        stop(provider);
    }
    IOMemoryMap *mdpMap = nullptr;
    static void latchFired() {}
''' + hostify(extract('    void releaseDirectResources()', '    static constexpr uint64_t kSleepReplaceTimeoutNs=')).replace('NativeLegacyDisplay::', 'Display::').replace('NativeLegacyDisplay', 'Display').replace('OSObject *owner', 'void *owner') + r'''
    void shutdownDirect() {
        if (latchTimer) { latchTimer->cancelTimeout(); loop.removeEventSource(latchTimer); OSSafeReleaseNULL(latchTimer); }
        suspendedPollArmed = false;
        latchTimerDeadlineAbs = 0;
        releaseDirectResources();
        directOn = false;
    }
    void runProductionStartDirectInit() {
        startDirectInitLocked();
    }
#include "methods.inc"
};
''' + extract('// M-new-6: Acquire a retained, generation-checked', 'IOService *native_legacy_display_allocate(').replace('NativeLegacyDisplay', 'Display') + r'''
static bool native_legacy_gpu_offer_admit(void *d) {
    return d && static_cast<Display *>(d)->admitGpuOffer();
}
static void native_legacy_gpu_delivered(void *d) {
    static_cast<Display *>(d)->markGpuDelivered();
}
static void native_legacy_gpu_bind(void *d, IOService *p) {
    static_cast<Display *>(d)->bindGpuPresenter(p);
}
static std::function<void()> beforeGpuCompletion;
static int lastGpuStatus;
static void native_legacy_gpu_complete(void *d, int status) {
    lastGpuStatus = status;
    if (beforeGpuCompletion) beforeGpuCompletion();
    static_cast<Display *>(d)->gpuComplete(status);
}

static OSObject gSurf;
static IOMemoryDescriptor gMem, gBootMem;
static uint8_t gBootBuf[100 * 50 * 4];
static uint8_t gSrcBuf[100 * 50 * 8];

static void setupSwap(OriginalLegacySwapRequest &r, OSObject *surf, uint32_t id = 1, bool fullRect = true) {
    std::memset(&r, 0, sizeof(r));
    r.id = id;
    uint32_t rect[4] = {0, 0, fullRect ? 100u : 50u, fullRect ? 50u : 25u};
    std::memcpy(r.raw + kRequestRect0, rect, sizeof(rect));
    std::memcpy(r.raw + kRequestRect1, rect, sizeof(rect));
    std::memcpy(r.raw + kRequestSurfaces, &surf, sizeof(surf));
}

static void resetEnv(Display &d, bool withBackend = true, bool start = true) {
    drainHostThreadCalls();
    mappedSlots.clear();
    ctlFetchPipeActive = kVigFetchMask;
    gRoutingDetached = false;
    gScanoutSubmission = gConfirmedSubmission = 0;
    gBootWriter = gBootContentOwner = gLastBootWriteSubmission = 0;
    for (auto &owner : gQueuedSlotOwner) owner = 0;
    gRetiringSlotMask = gPendingSubmitSlotMask = gMappingSlotMask = 0;
    for (auto &owner : gMappedSlotOwner) owner = 0;
    gWaitDuration = 0; gGpuReady = gKnown = gDecoderReady = true;
    gIssued = gRetired = 1; gCompanion = nullptr; gLastFence = {};
    matchHook = companionMatches; acquireHook = acquireCompanion; legacyHook = legacyQuery;
    gActivation = {}; gBackendFenceRequired = false;
    gRetiringOverflow = false; gPinnedOwner = gPinnedAnchor = gPinnedPhysical = 0;
    gDpuBackendOps = nullptr;
    gNow = 1000000000ull; gWakeResult = true; gWakeSetsMmioReady = false; gWakeCalls = 0; gStandbyOnCalls = 0; gStandbyOffCalls = 0; __atomic_store_n(&gScanoutReleasedCalls, 0u, __ATOMIC_RELAXED);
    __atomic_store_n(&gStandbyWantOff, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gStandbyGatesMmio, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gBlankIntentOwner, 0ull, __ATOMIC_RELEASE);
    __atomic_store_n(&gBlankIntentEpoch, 0ull, __ATOMIC_RELEASE);
    __atomic_store_n(&gDirectDisplay, nullptr, __ATOMIC_RELEASE);
    {
        BackendGuard guard(gBlankIntentLock);
        gBlankIntentStandbyOff = false;
        gPhysicalStandbyOff = false;
        gStandbyEntryPending = false;
        __atomic_store_n(&gPhysicalWakeInFlight, 0u, __ATOMIC_SEQ_CST);
    }
    __atomic_store_n(&gPanelBlanked, false, __ATOMIC_RELEASE);
    gOnConsoleQuery = nullptr;
    gConsoleFail = false;
    gPrepareScanoutFail = false;
    onStandbyNotify = nullptr;
    gBeforeGpuOffer = nullptr;
    gOnFenceQuery = nullptr;
    gConvertHalfFail = false;
    gHalfTableNull = false;
    gBlitFail = false;
    gFailLockAlloc = false;
    __atomic_store_n(&native_legacy_panel_off, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestClocksGated, 0u, __ATOMIC_SEQ_CST);
    __atomic_store_n(&gTestMmioEnterAllow, 1u, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestMmioAllowCountdown, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestMmioRaceGateOnEnter, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestClocksGatedAdvanceNs, 0ull, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestMmioEnterAdvanceNs, 0ull, __ATOMIC_RELEASE);
    __atomic_store_n(&gMmioEnterCalls, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gMmioEnterSucceeded, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gMmioExitCalls, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gMmioActiveUsers, 0, __ATOMIC_SEQ_CST);
    __atomic_store_n(&gMmioUnderflow, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&onMmioExit, static_cast<void (*)()>(nullptr), __ATOMIC_RELEASE);
    gBootTransfer = 1; gBootRetire = 1; gBootSwapInfo = 1; gBootRelbuf = 1; gActivateOk = true;
    gEarlyRetire = 1; gFlushCalls = 0;
    gFillCalls = 0; gCopyCalls = 0; gGpuOfferCalls = 0; gGpuOfferAccept = false; gFillFail = false;
    gRelbufNotifyCalls = 0; gSwapInfoDispatchCalls = 0; gLastSwapInfoTime = 0;
    gLastRelbufSwapId = 0; gLastRelbufTime1 = 0; gLastRelbufTime2 = 0;
    gCompleted.clear(); gCompletedTimes.clear(); gCollectRcs.clear();
    std::memset(gScanoutSlots, 0, sizeof(gScanoutSlots));
    for (unsigned i = 0; i < kProtectedScanoutSlots; ++i) {
        __atomic_store_n(&gProtectedSlotAnchor[i], 0ull, __ATOMIC_RELEASE);
        __atomic_store_n(&gProtectedSlotPhysical[i], 0ull, __ATOMIC_RELEASE);
    }
    __atomic_store_n(&gProtectedSlotMask, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gProtectedSlotLiveMask, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gProtectedOwnerDisplayId, 0ull, __ATOMIC_RELEASE);
    gPendingSubmitDisplayId = 0;
    for (auto &gen : gProtectedSlotBackendGen) gen = 0;
    for (auto &backing : gRetiringBacking) backing = {};
    __atomic_store_n(&gRetiringKeyCount, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gRetiringReaderContended, 0u, __ATOMIC_RELEASE);
    for (unsigned i = 0; i < kRetiringScanoutKeys; ++i) gRetiringKeys[i] = {0, 0, 0, 0};
    gUbwcCompanions.clear();
    std::memset(native_legacy_direct, 0, sizeof(native_legacy_direct));
    for (auto &v : native_legacy_scan_return) v = 0;
    gSurfaceFormat = 0x42475241u; gSurfaceStride = 400;
    gMem = {}; gMem.cls = "IOMemoryDescriptor"; gMem.len = sizeof(gSrcBuf);
    gMem.mapObj.va = gSrcBuf; gMem.mapObj.len = sizeof(gSrcBuf); gSurfaceDesc = &gMem;
    gBootMem = {}; gBootMem.cls = "IOMemoryDescriptor"; gBootMem.len = sizeof(gBootBuf);
    gBootMem.mapObj.va = gBootBuf; gBootMem.mapObj.pa = 0xb8000000ull; gBootMem.mapObj.len = sizeof(gBootBuf);
    gConsoleVideo = {0xb8000000ull, 400, 100, 50, 32, 0};
    d.clearSleepParkDeadline(); d.suspendedPollArmed = false; d.latchTimerDeadlineAbs = 0;
    d.timer.due = 0; d.fenceTimerObj.due = 0; d.copyWakeTimer.due = 0;
    gB = {}; gB2 = {};
    gOps = {}; gOps.abiVersion = native_dpu::kBackendAbiVersion; gOps.structSize = sizeof(NativeDpuBackendOps); gOps.context = &gB; gOps.start = bkStart; gOps.canScanout = bkCan; gOps.present = bkPresent; gOps.pollLatched = bkPoll; gOps.scanoutReleased = bkReleased; gOps.stop = bkStop; gOps.querySurfaceFences = bkQueryFences; gOps.scanoutBusy = bkScanoutBusy;
    gOps2 = {}; gOps2.abiVersion = native_dpu::kBackendAbiVersion; gOps2.structSize = sizeof(NativeDpuBackendOps); gOps2.context = &gB2; gOps2.start = bkStart; gOps2.canScanout = bkCan; gOps2.present = bkPresent; gOps2.pollLatched = bkPoll; gOps2.scanoutReleased = bkReleased; gOps2.stop = bkStop; gOps2.querySurfaceFences = bkQueryFences; gOps2.scanoutBusy = bkScanoutBusy;
    if (withBackend) { native_dpu_register_backend(&gOps); }
    else { native_dpu_unregister_backend(&gOps); native_dpu_unregister_backend(&gOps2); }
    d = Display{}; d.mdp = d.regs; d.latchTimer = &d.timer; d.fenceTimer = &d.fenceTimerObj;
    d.producerReady = true; d.lifecycleState = Display::kLifeIdle; d.startedAsPrimary = true;
    d.bootMapping = &gBootMem.mapObj;
    d.directSlots[0].memory = &gBootMem; d.directSlots[0].iova = 0x10000000u;
    d.directSlots[1].memory = &gMem;     d.directSlots[1].iova = 0x20000000u;
    d.directSlots[2].memory = &gMem;     d.directSlots[2].iova = 0x30000000u;
    d.directSlots[3].memory = &gMem;     d.directSlots[3].iova = 0x40000000u;
    d.shownSlot = 0; d.shownStride = 400;
    d.displayAwakeConfirmed = true;
    assert(d.tryClaimPrimarySingleton());
    d.lifecycleState = Display::kLifeActive;
    if (withBackend && start) {
        assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
        gB.startCalls = 0;
    }
    for (unsigned i = 0; i < Display::kDirectSlots; ++i) {
        d.directSlots[i].mappedBackendGen = d.backendStartedGen;
        d.directSlots[i].mappedActivationSeq = d.backendActivationSeq;
        d.directSlots[i].mapGen = i + 1;
    }
}

static void testFlipOutcomesAndPendingStride() {
    Display d; resetEnv(d, true);
    d.shownStride = 400;
    assert(d.flip(0x20000000u, 800, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Submitted);
    assert(d.pendingStride == 800 && d.shownStride == 400);
    assert(d.flip(0x30000000u, 1200, &d.directSlots[2], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Busy);
    assert(d.pendingStride == 800 && d.shownStride == 400);
    assert(d.regs[Display::kCtlFlush / 4] == 0);
    // R5-I6 Case 1 + M2: After ownership: unsupported linear -> Busy, stopped backend (d.backendActive=false) -> Busy,
    // unsupported UBWC -> Unsubmitted, and ZERO linear MMIO touches (kCtlFlush == 0 AND VIG0/VIG1 == 0) on every refusal
    gB.unlatched = false; gB.supported = false;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Busy);
    assert(d.regs[Display::kCtlFlush / 4] == 0 && d.regs[(Display::kVig[0] + 0x14) / 4] == 0 && d.regs[(Display::kVig[1] + 0x14) / 4] == 0);
    gB.started = false; d.backendActive = false;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Busy);
    assert(d.regs[Display::kCtlFlush / 4] == 0 && d.regs[(Display::kVig[0] + 0x14) / 4] == 0 && d.regs[(Display::kVig[1] + 0x14) / 4] == 0);
    d.directSlots[1].ubwc.active = true; d.directSlots[1].ubwc.pixelPitch = 512;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Unsubmitted);
    assert(d.regs[Display::kCtlFlush / 4] == 0 && d.regs[(Display::kVig[0] + 0x14) / 4] == 0 && d.regs[(Display::kVig[1] + 0x14) / 4] == 0);
    // R5-I6 Case 2: Pre-ownership active-but-idle backend (backendActive=true, started=true, supported=false, !backendOwned)
    // refuses UBWC (Unsubmitted), falls back to linear for non-UBWC, AND retires via latchTick() with pollCalls==0!
    resetEnv(d, true);
    gB.supported = false;
    d.directSlots[1].ubwc.active = true; d.directSlots[1].ubwc.pixelPitch = 512;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Unsubmitted);
    d.directSlots[1].ubwc.active = false;
    OriginalLegacySwapRequest rLin; setupSwap(rLin, &gSurf, 99);
    d.queue = {&rLin}; d.validate(&rLin);
    d.kickSwapQueue();
    assert(d.latchRequest == &rLin && !d.latchUsedBackend && !d.backendOwned && d.regs[Display::kCtlFlush / 4] == 0x3u &&
           d.regs[(Display::kVig[0] + 0x14) / 4] == 0x20000000u && d.regs[(Display::kVig[1] + 0x14) / 4] == 0x20000000u);
    d.regs[Display::kCtlFlush / 4] = 0; gNow += 1000000ull; d.latchTick();
    assert(!d.latchRequest && d.shownSlot == 1 && gCompleted.size() == 1 && gCompleted[0] == &rLin && gB.pollCalls == 0);
    // B5: backendStartDeferred with !displayMmioReady() must NEVER fall through to raw VIG/CTL MMIO
    resetEnv(d, true, false);
    d.backendActive = false; d.backendOwned = false; d.backendStartDeferred = true;
    d.regs[Display::kCtlFlush / 4] = 0; d.regs[(Display::kVig[0] + 0x14) / 4] = 0;
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE); d.displayAwakeConfirmed = false;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Busy);
    assert(d.regs[Display::kCtlFlush / 4] == 0 && d.regs[(Display::kVig[0] + 0x14) / 4] == 0);
    // Linear path with !displayMmioReady() must also never touch raw MMIO
    d.backendStartDeferred = false;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Unsubmitted);
    assert(d.regs[Display::kCtlFlush / 4] == 0 && d.regs[(Display::kVig[0] + 0x14) / 4] == 0);
    std::puts("PASS flip outcomes, active-idle linear fallback, B5 no-raw-MMIO, and pendingStride separation");
}

static void testLinearFallbackTimeoutAndBootConfirm() {
    Display d; resetEnv(d, true, false);
    d.backendActive = false; d.backendStartedGen = 0; gB.started = false;
    gB.startFail = true; // Keep the fallback linear when the frame attempts startup.
    d.unconfirmedSlotMask = (1u << 2);
    OriginalLegacySwapRequest r1; setupSwap(r1, &gSurf, 1);
    d.queue = {&r1}; d.validate(&r1);
    d.regs[Display::kCtlFlush / 4] = 0x3u;
    d.kickSwapQueue();
    assert(gB.startCalls == 1 && !gB.presentCalls);
    assert(d.latchRequest == &r1 && !d.latchUsedBackend && d.pendingSlot == 1);
    gNow += 51000000ull; d.latchTick();
    assert(d.latchRequest == &r1 && d.shownSlot == 0 && d.timer.lastUs == 2000);
    gNow += 500000000ull; d.latchTick();
    assert(!d.latchRequest && d.shownSlot == 0 && (d.unconfirmedSlotMask & (1u << 1)) != 0);
    assert(gCompleted.size() == 1 && gCompletedTimes[0] == 0);

    // Centralized boot-latch confirmation clears unconfirmedSlotMask and bootScanoutUncertain (I3)
    d.directBoot = false; d.shownSlot = 0; d.bootScanoutUncertain = true;
    d.bootSubmission = ++gScanoutSubmission;
    assert(d.completeBootLatchConfirmed(Display::BootCaller::None, nullptr, 0ull));
    assert(d.directBoot && d.shownSlot == -1 && d.unconfirmedSlotMask == 0 && !d.bootScanoutUncertain);

    // Linear boot flip with flush!=0 waits for flush clear before releasing shownSlot
    d.directBoot = false; d.shownSlot = 0; d.regs[Display::kCtlFlush / 4] = 0x3u;
    OriginalLegacySwapRequest blank; setupSwap(blank, nullptr, 2);
    d.queue = {&blank}; d.validate(&blank, true);
    d.kickSwapQueue();
    assert(d.backendBootConfirmPending && !d.bootConfirmUsedBackend && !d.directBoot && d.shownSlot == 0);
    d.regs[Display::kCtlFlush / 4] = 0;
    gNow += 1000000ull; d.latchTick();
    assert(d.directBoot && d.shownSlot == -1 && d.unconfirmedSlotMask == 0 && gCompleted.size() == 2);
    std::puts("PASS linear fallback, linear timeout protection, and linear boot confirmation");
}

static void testKickOnceBusyRetryAndCompletionReports() {
    Display d; resetEnv(d, true);
    gB.unlatched = true;
    OriginalLegacySwapRequest r1; setupSwap(r1, &gSurf, 1);
    d.queue = {&r1}; d.validate(&r1);
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && d.transferred && d.backendOwned && d.timer.lastUs == 500);
    d.fenceTick(true);
    assert(d.transferred && d.backendFlipDeferred);
    gB.unlatched = false; gNow += 2000000ull;
    d.latchTick();
    assert(!d.backendFlipDeferred && d.latchRequest == &r1 && d.latchUsedBackend && d.pendingStride == 400);
    gB.latched = true; gNow += 2000000ull;
    d.latchTick();
    assert(d.shownSlot == 1 && d.shownStride == 400 && gCompleted.size() == 1 && gCompletedTimes[0] == gNow);
    assert(gRelbufNotifyCalls == 1 && gSwapInfoDispatchCalls == 1 && gLastSwapInfoTime == gNow);
    std::puts("PASS kickOnce busy, stale fence wake, retry success, normal completion reports");
}

static void testDeadlineBeforeSubmitAndFailedReportSuppression() {
    Display d; resetEnv(d, true);
    gB.unlatched = true;
    OriginalLegacySwapRequest r1; setupSwap(r1, &gSurf, 1);
    d.queue = {&r1}; d.validate(&r1);
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && gB.presentCalls == 1);
    // Backend becomes ready AFTER the 50 ms retry deadline: deadline checked before submit
    gB.unlatched = false; gNow += 50000000ull;
    d.latchTick();
    assert(!d.backendFlipDeferred && gB.presentCalls == 1); // never submitted late
    assert(d.shownSlot == 0 && !d.transferred);
    assert(gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    assert(gRelbufNotifyCalls == 0 && gSwapInfoDispatchCalls == 0);
    std::puts("PASS deadline before submit, failed completion reports suppressed, shownSlot protected");
}

static void testTimeoutRetirementDisabled() {
    // 613996ad case: gBootRetire=0 with gActivateOk=true -> failUnshownSwap forces retirement as failed
    Display d; resetEnv(d, true);
    gBootRetire = 0; gActivateOk = true; gB.unlatched = true;
    OriginalLegacySwapRequest r1; setupSwap(r1, &gSurf, 1);
    d.queue = {&r1}; d.validate(&r1);
    d.kickSwapQueue();
    gNow += 50000000ull; d.latchTick();
    assert(!d.backendFlipDeferred && !d.transferred && gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    assert(gRelbufNotifyCalls == 0 && gSwapInfoDispatchCalls == 0);
    // Also verify when activateOnlyPendingSwap fails (retireSwap returns false):
    // M9: preserves terminal-failure state, schedules continuation, and completes EXACTLY ONCE on activation recovery!
    resetEnv(d, true);
    gBootRetire = 0; gActivateOk = false; gB.unlatched = true;
    OriginalLegacySwapRequest r2; setupSwap(r2, &gSurf, 2);
    d.queue = {&r2}; assert(d.validate(&r2));
    d.kickSwapQueue();
    gNow += 50000000ull; d.latchTick();
    assert(!d.backendFlipDeferred && !d.transferred && gCompleted.empty());
    assert(d.isValidated(&r2) && d.requestHasTerminalFailure(&r2) && d.pendingQueueKick && d.timer.arms > 0u);
    // Restore activation -> next timer tick completes r2 as exactly one failed retirement!
    gActivateOk = true;
    gNow += 10000000ull; d.latchTick();
    assert(gCompleted.size() == 1 && gCompleted[0] == &r2 && gCompletedTimes[0] == 0);
    assert(!d.isValidated(&r2) && !d.pendingQueueKick && !d.transferred);
    assert(gRelbufNotifyCalls == 0 && gSwapInfoDispatchCalls == 0);
    std::puts("PASS timeout with retirement disabled (forced retire and M9 failed-activation recovery) does not wedge queue");
}

static void testSuspendedConfirmResumeAndTimeout() {
    Display d; resetEnv(d, true);
    OriginalLegacySwapRequest r1; setupSwap(r1, &gSurf, 1);
    d.queue = {&r1}; d.validate(&r1);
    d.kickSwapQueue();
    assert(d.latchRequest == &r1 && d.transferred);

    // Physical PM-off via production applyPowerStateLocked(0) + gated MMIO trap
    d.applyPowerStateLocked(0);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gB.mmioTrap = true;
    gNow += 10000000ull; d.latchTick();
    assert(d.backendConfirmSuspended && d.timer.lastUs == 10000 && gB.pollCalls == 0);

    // Resume via production applyPowerStateLocked(1) — works in BOTH symbol-present AND symbol-absent builds!
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    gB.mmioTrap = false; gB.latched = true;
    d.applyPowerStateLocked(1);
    assert(!d.backendConfirmSuspended && d.timer.lastUs == 500);
    gNow += 1000000ull; d.latchTick();
    assert(d.shownSlot == 1 && !d.transferred && gCompleted.size() == 1 && gCompletedTimes[0] == gNow);

    // Second frame: MMIO stays unavailable past 500 ms -> fails out cleanly without wedging
    OriginalLegacySwapRequest r2; setupSwap(r2, &gSurf, 2);
    d.slotForSurface = 2; d.queue = {&r2}; d.validate(&r2);
    d.kickSwapQueue();
    assert(d.latchRequest == &r2 && d.pendingSlot == 2);
    d.applyPowerStateLocked(0);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gB.mmioTrap = true;
    gNow += 500000000ull; d.latchTick();
    assert(!d.latchRequest && !d.backendConfirmSuspended && !d.transferred);
    assert((d.unconfirmedSlotMask & (1u << 2)) != 0 && !d.slotEvictable(2));
    assert(gCompleted.size() == 2 && gCompletedTimes[1] == 0);
    std::puts("PASS suspended confirmation resumes via PM-on (linked & fallback) and bounds at 500ms");
}

static void testPmOffParksQueuedAndReadyStagedUntilWake() {
    // Case A: Queued successor B after A fails during PM-off -> B is parked (no wake) and completes on wake without 3rd swap
    Display d; resetEnv(d, true);
    gB.unlatched = true;
    OriginalLegacySwapRequest rA, rB; setupSwap(rA, &gSurf, 1); setupSwap(rB, &gSurf, 2);
    d.queue = {&rA, &rB}; d.validate(&rA); d.validate(&rB);
    d.displayAwakeConfirmed = false;
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gWakeSetsMmioReady = true;
    d.kickSwapQueue();
    gWakeSetsMmioReady = false;
    assert(d.backendFlipDeferred && gWakeCalls == 1);

    d.applyPowerStateLocked(0);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gB.mmioTrap = true;
    const unsigned wakesBefore = gWakeCalls;
    gNow += 1000000ull; d.latchTick();
    assert(gWakeCalls == wakesBefore);          // did NOT cancel standby
    assert(gCompleted.size() == 1 && gCompleted[0] == &rA && gCompletedTimes[0] == 0);
    assert(d.queue.size() == 1 && d.queue[0] == &rB);
    assert(d.pendingQueueKick && d.timer.lastUs == 10000);

    // Wake arrives: B automatically submits and latches WITHOUT any 3rd submission!
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    gB.mmioTrap = false; gB.unlatched = false;
    d.applyPowerStateLocked(1);
    assert(!d.pendingQueueKick && d.latchRequest == &rB);
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(gCompleted.size() == 2 && gCompleted[1] == &rB && gCompletedTimes[1] == gNow && !d.transferred);

    // Case B: Ready-staged successor B2 when A2 fails during PM-off -> B2 is preserved (NOT dropped) and completes on wake!
    resetEnv(d, true);
    d.gopDirectPipeline = true;
    OriginalLegacySwapRequest rA2, rB2; setupSwap(rA2, &gSurf, 3); setupSwap(rB2, &gSurf, 4);
    d.queue = {&rA2, &rB2}; d.validate(&rA2); d.validate(&rB2);
    d.slotForSurface = 1; d.kickSwapQueue();
    assert(d.latchRequest == &rA2);
    // Stage rB2 using real production tryStageNext()!
    d.slotForSurface = 2; d.gpuReady = true;
    d.tryStageNext();
    assert(d.stagedRequest == &rB2 && d.stagedReady);

    // PM-off and rA2 hits 500 ms confirmation timeout
    d.applyPowerStateLocked(0);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gB.mmioTrap = true;
    const unsigned wakesBefore2 = gWakeCalls;
    gNow += 500000000ull; d.latchTick();
    assert(gWakeCalls == wakesBefore2);
    assert(d.stagedRequest == &rB2 && d.stagedReady && d.pendingQueueKick);
    assert(gCompleted.size() == 1 && gCompleted[0] == &rA2 && gCompletedTimes[0] == 0);

    // Wake arrives: parked ready-staged rB2 flips and latches cleanly!
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    gB.mmioTrap = false; gB.unlatched = false;
    d.applyPowerStateLocked(1);
    assert(!d.stagedRequest && !d.pendingQueueKick && d.latchRequest == &rB2);
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(gCompleted.size() == 2 && gCompleted[1] == &rB2 && gCompletedTimes[1] == gNow && !d.transferred);
    std::puts("PASS PM-off parks queued and ready-staged successors without waking standby, then completes on wake");
}

static void testRealStagingAndNoWakeOnFenceAndSnapshotEnd() {
    // Part 1: Real tryStageNext() + advanceStagedFence() during standby must NOT call waitDisplayAwake()
    Display d; resetEnv(d, true);
    d.gopDirectPipeline = true;
    OriginalLegacySwapRequest rA, rB; setupSwap(rA, &gSurf, 1); setupSwap(rB, &gSurf, 2);
    d.queue = {&rA, &rB}; d.validate(&rA); d.validate(&rB);
    d.slotForSurface = 1; d.kickSwapQueue();
    assert(d.latchRequest == &rA);
    d.slotForSurface = 2; d.gpuReady = false;
    d.tryStageNext();
    assert(d.stagedRequest == &rB && !d.stagedReady);

    // Standby requested and rA times out while gated: rB stays fencing
    d.applyPowerStateLocked(0);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gB.mmioTrap = true;
    const unsigned wakesBefore = gWakeCalls;
    gNow += 500000000ull; d.latchTick();
    assert(d.stagedRequest == &rB && !d.stagedReady && d.transferred);

    // rB's GPU fence completes WHILE still in standby: advanceStagedFence() must NOT call waitDisplayAwake()!
    d.gpuReady = true;
    d.fenceTick(false);
    assert(gWakeCalls == wakesBefore);
    assert(d.stagedRequest == &rB && d.stagedReady && d.pendingQueueKick);

    // Wake arrives: rB flips and latches!
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    gB.mmioTrap = false; gB.unlatched = false;
    d.applyPowerStateLocked(1);
    assert(d.latchRequest == &rB);
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(gCompleted.size() == 2 && gCompleted[1] == &rB && !d.transferred);

    // Part 2: Snapshot-deferred failed request with allowKick=false must NOT call waitDisplayAwake() on snapshot end!
    resetEnv(d, true);
    gB.unlatched = true;
    OriginalLegacySwapRequest r1, r2; setupSwap(r1, &gSurf, 10); setupSwap(r2, &gSurf, 11);
    d.queue = {&r1, &r2}; d.validate(&r1); d.validate(&r2);
    d.kickSwapQueue();
    assert(d.backendFlipDeferred);
    assert(d.snapshotBeginAllowed());
    assert(d.snapshotPin.begin(d.shownSlot, d.directSlots[d.shownSlot].memory));
    d.applyPowerStateLocked(0);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gB.mmioTrap = true;
    const unsigned wakesSnap = gWakeCalls;
    gNow += 1000000ull; d.latchTick();
    assert(d.snapshotPin.hasDeferredRetire() && d.snapshotPin.deferredFailed && !d.snapshotPin.deferredAllowKick);
    assert(gCompleted.empty());

    // Snapshot ends while still in standby: retires r1 as failed (no reports), parks r2 without waking standby!
    d.finishSnapshotEnd();
    assert(gWakeCalls == wakesSnap);
    assert(gCompleted.size() == 1 && gCompleted[0] == &r1 && gCompletedTimes[0] == 0);
    assert(gRelbufNotifyCalls == 0 && gSwapInfoDispatchCalls == 0);
    assert(d.pendingQueueKick);

    // Wake arrives: r2 submits and completes!
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    gB.mmioTrap = false; gB.unlatched = false;
    d.applyPowerStateLocked(1);
    assert(d.latchRequest == &r2);
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(gCompleted.size() == 2 && gCompleted[1] == &r2 && !d.transferred);
    std::puts("PASS real staging + snapshot-deferred no-wake enforcement and recovery on wake");
}

static void testConcurrentSeqlockWritersAndReplacement() {
    Display d; resetEnv(d, true);
    // Multi-threaded concurrent writers + readers under ASan/UBSan and -O2 TSan (B3)
    // R5-M3: Synchronized barrier startup, keep writers active until reader observes >=100 consistent reads,
    // and verify exact (gen, ops) publication identity via single-writer tagged parity!
    std::atomic<unsigned> ready{0};
    std::atomic<bool> go{false};
    std::atomic<bool> stop{false};
    std::atomic<uint64_t> reads{0};
    auto writer = [&](const NativeDpuBackendOps *ops) {
        ready.fetch_add(1, std::memory_order_release);
        while (!go.load(std::memory_order_acquire)) {}
        for (int i = 0; i < 4000 || reads.load(std::memory_order_relaxed) < 100; ++i) {
            native_dpu_register_backend(ops);
            if ((i & 7) == 0) native_dpu_unregister_backend(ops);
        }
    };
    std::thread w1(writer, &gOps);
    std::thread w2(writer, &gOps2);
    std::thread reader([&]() {
        ready.fetch_add(1, std::memory_order_release);
        while (!go.load(std::memory_order_acquire)) {}
        uint64_t lastGen = 0;
        while (!stop.load(std::memory_order_relaxed)) {
            const ActiveDpuBackend b = loadActiveDpuBackend();
            if (b.contended) continue;
            assert(b.gen >= lastGen);
            lastGen = b.gen;
            assert(b.ops == nullptr || b.ops == &gOps || b.ops == &gOps2);
            if (b.ops) assert(b.gen > 0);
            reads.fetch_add(1, std::memory_order_relaxed);
        }
    });
    while (ready.load(std::memory_order_acquire) < 3u) {}
    go.store(true, std::memory_order_release);
    w1.join(); w2.join();
    stop.store(true, std::memory_order_relaxed);
    reader.join();
    assert(reads.load() >= 100);
    {
        native_dpu_unregister_backend(&gOps); native_dpu_unregister_backend(&gOps2);
        const uint64_t baseGen = loadActiveDpuBackend().gen;
        std::atomic<bool> pairDone{false};
        std::atomic<uint64_t> pairReads{0};
        std::thread pw([&]() {
            for (int i = 0; i < 2000 || pairReads.load(std::memory_order_relaxed) < 100; ++i) {
                native_dpu_register_backend((i & 1) == 0 ? &gOps : &gOps2);
            }
            pairDone.store(true, std::memory_order_release);
        });
        while (!pairDone.load(std::memory_order_acquire)) {
            const ActiveDpuBackend b = loadActiveDpuBackend();
            if (b.contended || b.gen <= baseGen) continue;
            const uint64_t delta = b.gen - baseGen;
            assert(b.ops == ((delta & 1ull) ? &gOps : &gOps2));
            pairReads.fetch_add(1, std::memory_order_relaxed);
        }
        pw.join();
        assert(pairReads.load() >= 100);
    }

    // Unstarted replacement backend rejected by flip(), gpuWrote(), and scanoutReleased() (B4 + I5)
    resetEnv(d, true);
    OriginalLegacySwapRequest r1; setupSwap(r1, &gSurf, 1);
    d.queue = {&r1}; d.validate(&r1);
    d.kickSwapQueue();
    assert(d.latchRequest == &r1 && d.latchUsedBackend);
    // Dynamically register replacement gOps2 without startDirect()
    native_dpu_register_backend(&gOps2);
    gNow += 1000000ull; d.latchTick();
    assert(!d.latchRequest && gB2.pollCalls == 0 && gB2.released == 0);
    // flip() must refuse unstarted replacement
    assert(d.flip(0x20000000u, 400, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Busy);
    assert(gB2.presentCalls == 0);
    // gpuWrote() must not query unstarted replacement's querySurfaceFences
    Display::E1Snapshot e1 = {};
    d.gpuWrote(&r1, &d.directSlots[1], &e1);
    assert(gB2.fenceQueryCalls == 0);
    // Linear latch completion must not invoke unstarted replacement's scanoutReleased
    d.backendOwned = false; d.latchUsedBackend = false; d.pendingSlot = 2; d.latchRequest = &r1;
    d.regs[Display::kCtlFlush / 4] = 0; d.queue = {&r1}; d.validate(&r1);
    d.latchStart = gNow; gNow += 1000000ull; d.latchTick();
    assert(gB2.released == 0);
    std::puts("PASS concurrent seqlock writers/readers and unstarted replacement rejection across all callbacks");
}

static void testStopAndStartDirectProtectionAndAsleepStart() {
    // B4: stop() captures prevPendingSlot BEFORE clearing pendingSlot, and protects slots even when ops->stop() ran
    Display d; resetEnv(d, true);
    d.shownSlot = 1; d.pendingSlot = 2; d.backendOwned = true;
    gScanoutSlots[0] = 10; gScanoutSlots[1] = 11; gScanoutSlots[2] = 12; gScanoutSlots[3] = 13;
    for (unsigned k : {0u, 3u}) {
        d.directSlots[k].surface = &gSurf;
        d.directSlots[k].anchorPhysical = gScanoutSlots[k];
        gMappedSlotOwner[k] = d.displayId;
    }
    gB.unlatched = true; // directToBoot() cannot confirm immediate boot
    d.runProductionStopRevoke();
    assert(gB.stopCalls == 1);
    assert((d.unconfirmedSlotMask & (1u << 1)) != 0);
    assert((d.unconfirmedSlotMask & (1u << 2)) != 0);
    assert(d.backendOwned);
    assert(d.bootScanoutUncertain);
    assert(gScanoutSlots[1] == 11 && gScanoutSlots[2] == 12); // protected scanout slots kept coherent
    assert(gScanoutSlots[0] == 0 && gScanoutSlots[3] == 0);   // unprotected slots cleared

    // B5: startDirect() while asleep must NOT fabricate displayAwakeConfirmed=true or call b.ops->start()
    // Mirror production restart: claim singleton + producer sync after stop() before PM wake.
    assert(d.tryClaimPrimarySingleton());
    d.producerReady = true;
    d.applyPowerStateLocked(0);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gB.mmioTrap = true;
    d.runProductionStartDirectInit();
    assert(!d.displayAwakeConfirmed && !d.backendActive && d.backendStartDeferred && gB.startCalls == 0);
    assert((d.unconfirmedSlotMask & ((1u << 1) | (1u << 2))) == ((1u << 1) | (1u << 2)));
    assert(d.backendOwned);

    // R6-M1: Restore directOn=true with valid shownSlot, shownStride, bootMapping so !snapshotBeginAllowed()
    // is proven specifically by bootScanoutUncertain, then verify acceptance after a confirmed latch!
    d.directOn = true; d.shownSlot = 0; d.shownStride = 400; d.bootMapping = &gBootMem.mapObj;
    assert(d.bootScanoutUncertain && !d.snapshotBeginAllowed());

    // Once display wakes, resumeSuspendedConfirmation() starts the deferred backend cleanly!
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    gB.mmioTrap = false;
    d.applyPowerStateLocked(1);
    assert(d.backendActive && !d.backendStartDeferred && gB.startCalls == 1 && d.backendStartedGen == loadActiveDpuBackend().gen);
    gB.unlatched = false;
    OriginalLegacySwapRequest rConf; setupSwap(rConf, &gSurf, 44);
    d.slotForSurface = 3; d.queue = {&rConf}; d.validate(&rConf);
    d.kickSwapQueue();
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(!d.bootScanoutUncertain && d.snapshotBeginAllowed());

    // B4 + I2 + R6-M2: stop() when directBoot==true and backendActive==true invalidates directBoot=false (mixer detached),
    // and startDirect() republishes cached >4GiB 64-bit scanout slot anchors without truncation!
    resetEnv(d, true);
    d.directBoot = true; d.shownSlot = -1; d.pendingSlot = -1;
    d.directSlots[1].surface = &gSurf; d.directSlots[1].anchorPhysical = 0x180001000ull;
    gMappedSlotOwner[1] = d.displayId;
    gScanoutSlots[1] = d.directSlots[1].anchorPhysical;
    gScanoutSlots[0] = 0x181001000ull; // no local surface
    d.directSlots[2].surface = &gSurf; d.directSlots[2].anchorPhysical = gScanoutSlots[2] = 0x182001000ull;
    gMappedSlotOwner[2] = d.displayId + 1;
    d.runProductionStopRevoke();
    assert(gB.stopCalls == 1 && !d.directBoot && gScanoutSlots[1] == 0);
    assert(gScanoutSlots[0] == 0x181001000ull && gScanoutSlots[2] == 0x182001000ull);
    d.runProductionStartDirectInit();
    assert(gScanoutSlots[1] == 0x180001000ull); // I2 + R6-M2 64-bit republished!
    assert(!d.directBoot);                       // B4 forces fresh boot flip on restart!
    std::puts("PASS production stop()/startDirect() slot protection, B3 uncertainty, B4 directBoot invalidation, B5 asleep start, I2 republish");
}

static void testBlankSinglePreFillCopyPreFillAndSupersededBoot() {
    // M1: Blank does ONE black pre-fill (no duplicate fill after boot latch)
    Display d; resetEnv(d, true);
    gB.unlatched = true;
    OriginalLegacySwapRequest blank; setupSwap(blank, nullptr, 1);
    d.queue = {&blank}; d.validate(&blank, true);
    d.kickSwapQueue();
    assert(gFillCalls == 1 && d.bootPreFilledBlack && d.backendFlipDeferred && d.backendFlipBoot);
    gB.unlatched = false; gNow += 1000000ull; d.latchTick();
    assert(d.backendBootConfirmPending && gFillCalls == 1);
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(d.directBoot && gCompleted.size() == 1 && gFillCalls == 1); // exactly 1 fill, not 2!
    assert(gWakeCalls == 0 && gStandbyOnCalls == 1);

    // I1: Copy transition pre-fills boot DRAM before submitting boot flip
    resetEnv(d, true);
    gB.unlatched = true;
    OriginalLegacySwapRequest copyReq; setupSwap(copyReq, &gSurf, 2, false); // scaled -> copy path
    d.queue = {&copyReq}; d.validate(&copyReq);
    d.kickSwapQueue();
    assert(gFillCalls == 1 && d.bootPreFilledBlack && d.backendFlipDeferred && d.backendFlipBoot && gCopyCalls == 0);
    gB.unlatched = false; gNow += 1000000ull; d.latchTick();
    assert(d.backendBootConfirmPending && gCopyCalls == 0);
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(d.directBoot && !d.bootPreFilledBlack && gCompleted.size() == 1);

    // Restored: Superseded deferred boot flip is abandoned before submitting boot flip
    resetEnv(d, true);
    gB.unlatched = true;
    OriginalLegacySwapRequest bOld, rNew; setupSwap(bOld, nullptr, 3); setupSwap(rNew, &gSurf, 4);
    d.queue = {&bOld}; d.validate(&bOld, true);
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && d.backendFlipBoot && gB.presentCalls == 1);
    d.queue = {&rNew}; d.validate(&rNew, false);
    gB.unlatched = false; gNow += 1000000ull; d.latchTick();
    assert(!d.backendFlipBoot && d.latchRequest == &rNew);
    std::puts("PASS blank single black pre-fill, copy pre-fill, and superseded boot abandonment");
}

static void testCopyBootTimeoutCancelAndBootScanoutUncertain() {
    // I2 + Restored: Copy boot confirm backs off to 2000us, bounds at 500ms, protects shownSlot, sets bootScanoutUncertain
    Display d; resetEnv(d, true);
    OriginalLegacySwapRequest copyReq; setupSwap(copyReq, &gSurf, 1, false);
    d.queue = {&copyReq}; d.validate(&copyReq);
    d.kickSwapQueue();
    assert(d.backendBootConfirmPending && !d.directBoot && d.shownSlot == 0);
    assert(!d.snapshotBeginAllowed()); // blocked during boot confirm
    gNow += 51000000ull; d.latchTick();
    assert(d.backendBootConfirmPending && d.timer.lastUs == 2000);
    gNow += 500000000ull; d.latchTick();
    assert(!d.backendBootConfirmPending && !d.directBoot && d.shownSlot == 0);
    assert((d.unconfirmedSlotMask & (1u << 0)) != 0 && d.bootScanoutUncertain);
    assert(!d.snapshotBeginAllowed()); // STILL blocked by bootScanoutUncertain (I2)!
    assert(gCompleted.size() == 1 && gCompletedTimes[0] == 0);

    // Subsequent confirmed slot latch clears bootScanoutUncertain and unconfirmedSlotMask
    gB.unlatched = false;
    OriginalLegacySwapRequest r2; setupSwap(r2, &gSurf, 2);
    d.slotForSurface = 1; d.queue = {&r2}; d.validate(&r2);
    d.kickSwapQueue();
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(!d.bootScanoutUncertain && d.unconfirmedSlotMask == 0 && d.snapshotBeginAllowed());

    // Restored: cancelSwapsAfterTimeout() protects pendingSlot/shownSlot and sets bootScanoutUncertain
    OriginalLegacySwapRequest blank2; setupSwap(blank2, nullptr, 3);
    d.queue = {&blank2}; d.validate(&blank2, true);
    d.kickSwapQueue();
    assert(d.backendBootConfirmPending);
    d.cancelSwapsAfterTimeout();
    assert((d.unconfirmedSlotMask & (1u << 1)) != 0 && d.bootScanoutUncertain && !d.snapshotBeginAllowed());
    std::puts("PASS copy boot timeout, cancel protection, and bootScanoutUncertain snapshot exclusion");
}

static void testStaleFenceWakeAndBootConfirmSurvivesAndSnapshotCancel() {
    // Stale fence wake after GPU copy offer
    Display d; resetEnv(d, true);
    d.directBoot = true; gGpuOfferAccept = true;
    OriginalLegacySwapRequest r1; setupSwap(r1, &gSurf, 1);
    d.directOn = false; d.queue = {&r1}; d.validate(&r1);
    d.kickSwapQueue();
    assert(d.gpuRequest == &r1 && d.transferred);
    d.fenceTick(true);
    assert(d.transferred && d.gpuRequest == &r1);

    // Pending boot confirmation timer survives deferred slot timeout (check arms increase + subsequent confirm)
    resetEnv(d, true);
    OriginalLegacySwapRequest b1, s1; setupSwap(b1, nullptr, 2); setupSwap(s1, &gSurf, 3);
    d.queue = {&b1}; d.validate(&b1, true);
    d.kickSwapQueue();
    assert(d.backendBootConfirmPending);
    d.queue = {&s1}; d.validate(&s1, false);
    d.deferBackendFlip(&s1, 1, 400, 0ull);
    const unsigned armsBefore = d.timer.arms;
    gNow += 50000000ull; d.latchTick();
    assert(!d.backendFlipDeferred && d.backendBootConfirmPending && d.timer.arms > armsBefore);
    gB.latched = true; gNow += 2000000ull; d.latchTick();
    assert(!d.backendBootConfirmPending && d.directBoot && d.shownSlot == -1);

    // SnapshotPin cancel clears deferredFailed and deferredAllowKick
    resetEnv(d, true);
    OriginalLegacySwapRequest f1, f2; setupSwap(f1, &gSurf, 4); setupSwap(f2, &gSurf, 5);
    assert(d.snapshotPin.begin(0, d.directSlots[0].memory));
    assert(d.snapshotPin.deferRetireIfNeeded(&f1, 0, 0, 0, nullptr, true, false));
    assert(d.snapshotPin.deferredFailed && !d.snapshotPin.deferredAllowKick);
    d.snapshotPin.cancelPendingWork();
    assert(!d.snapshotPin.deferredFailed && d.snapshotPin.deferredAllowKick);
    assert(d.snapshotPin.deferRetireIfNeeded(&f2, 12345, 0, 1, nullptr));
    const auto rel = d.snapshotPin.end();
    assert(rel.retireRequest == &f2 && !rel.retireFailed && rel.retireAllowKick);
    std::puts("PASS stale fence wake, boot confirm survival, and snapshot cancel state reset");
}

static void testRound5OrderingParkingEmptyQueueCopyPrefillAndRestoredRegressions() {
    // B1a: Stale blank completion after newer non-blank unblank must NOT set standbyRequested or strand non-blank frame!
    Display d; resetEnv(d, true);
    OriginalLegacySwapRequest b1, n1; setupSwap(b1, nullptr, 1); setupSwap(n1, &gSurf, 2);
    d.queue = {&b1}; d.validate(&b1, true);
    d.kickSwapQueue();
    assert(d.backendBootConfirmPending && gPanelBlanked);
    // Non-blank n1 validated while b1 is still awaiting boot confirm
    d.queue.push_back(&n1); d.validate(&n1, false);
    assert(!gPanelBlanked && !d.standbyRequested);
    // b1 latches and completes; n1 enters GPU fence wait (gpuReady=false)
    d.gpuReady = false; gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(!d.standbyRequested && gStandbyOnCalls == 0); // stale blank did NOT re-request standby!
    assert(d.transferred && gCompleted.size() == 1 && gCompleted[0] == &b1);
    // n1's GPU fence completes -> flips cleanly without being parked!
    d.gpuReady = true; d.fenceTick(false);
    assert(d.latchRequest == &n1);
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(gCompleted.size() == 2 && gCompleted[1] == &n1 && !d.transferred);

    // B1b: PM-on encountering a parked blank allows the blank to finish and re-request standby
    resetEnv(d, true);
    OriginalLegacySwapRequest b2; setupSwap(b2, nullptr, 3);
    d.queue = {&b2}; d.validate(&b2, true);
    d.applyPowerStateLocked(0);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    d.kickSwapQueue(); // B2: parked during PM-off without calling waitDisplayAwake()!
    assert(d.pendingQueueKick && gWakeCalls == 0);
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    d.applyPowerStateLocked(1); // PM-on unparks the blank!
    assert(d.backendBootConfirmPending && !d.pendingQueueKick);
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(d.directBoot && gCompleted.size() == 1 && d.standbyRequested && gStandbyOnCalls == 2);

    // B2: Ordinary kickSwapQueue() while parked/standby must NOT bypass parking or call waitDisplayAwake()
    resetEnv(d, true);
    OriginalLegacySwapRequest rP; setupSwap(rP, &gSurf, 4);
    d.queue = {&rP}; d.validate(&rP);
    d.standbyRequested = true; d.pendingQueueKick = true;
    const unsigned wakesB2 = gWakeCalls;
    d.kickSwapQueue();
    assert(gWakeCalls == wakesB2 && !d.transferred && d.pendingQueueKick && !d.latchRequest);

    // I4: Gated terminal failure of the LAST queued frame (empty queue) must NOT set pendingQueueKick or spin 10ms timer
    resetEnv(d, true);
    gB.unlatched = true;
    OriginalLegacySwapRequest rLast; setupSwap(rLast, &gSurf, 5);
    d.queue = {&rLast}; d.validate(&rLast);
    d.kickSwapQueue();
    d.applyPowerStateLocked(0);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    const unsigned armsBeforeLast = d.timer.arms;
    gNow += 1000000ull; d.latchTick();
    assert(gCompleted.size() == 1 && d.queue.empty() && !d.pendingQueueKick && d.timer.arms == armsBeforeLast);

    // I5: Copy pre-fill failure fails cleanly as unshown without submitting boot flip
    resetEnv(d, true);
    gFillFail = true;
    OriginalLegacySwapRequest cFail; setupSwap(cFail, &gSurf, 6, false);
    d.queue = {&cFail}; d.validate(&cFail);
    d.kickSwapQueue();
    assert(gFillCalls == 1 && gB.presentCalls == 0 && !d.backendBootConfirmPending && gCompleted.size() == 1 && gCompletedTimes[0] == 0);

    // Restored 613996ad: Async wake with sleeping==0 && panelPowerOff==false && mmio_ready()==false (only in symbol-present build)
    if (&sheng_display_standby_mmio_ready) {
        resetEnv(d, true);
        OriginalLegacySwapRequest rAsync; setupSwap(rAsync, &gSurf, 7);
        d.queue = {&rAsync}; d.validate(&rAsync);
        d.kickSwapQueue();
        __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        gB.mmioTrap = true;
        assert(!d.panelPowerOff && sheng_system_sleeping == 0);
        gNow += 5000000ull; d.latchTick();
        assert(d.backendConfirmSuspended && gB.pollCalls == 0);
        __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        gB.mmioTrap = false; gB.latched = true;
        gNow += 10000000ull; d.latchTick();
        assert(d.shownSlot == 1 && gCompleted.size() == 1);
    }

    // Restored 613996ad + M2: Awake backend slot-confirmation timeout -> 2000us backoff -> hard 500ms cap protecting pendingSlot
    resetEnv(d, true);
    OriginalLegacySwapRequest rSlotTo; setupSwap(rSlotTo, &gSurf, 8);
    d.queue = {&rSlotTo}; d.validate(&rSlotTo);
    d.kickSwapQueue();
    assert(d.latchRequest == &rSlotTo && d.pendingSlot == 1);
    gNow += 51000000ull; d.latchTick();
    assert(d.latchRequest == &rSlotTo && d.timer.lastUs == 2000);
    // M2 hard cap: even if latched becomes true at >= 500ms, hard cap fires before polling
    gB.latched = true;
    const unsigned pollsBeforeCap = gB.pollCalls;
    gNow += 500000000ull; d.latchTick();
    assert(gB.pollCalls == pollsBeforeCap && !d.latchRequest && (d.unconfirmedSlotMask & (1u << 1)) != 0);

    // Restored 613996ad: cancelSwapsAfterTimeout() with actual pending direct slot protects pendingSlot
    resetEnv(d, true);
    OriginalLegacySwapRequest rCan; setupSwap(rCan, &gSurf, 9);
    d.slotForSurface = 2; d.queue = {&rCan}; d.validate(&rCan);
    d.kickSwapQueue();
    assert(d.latchRequest == &rCan && d.pendingSlot == 2);
    d.cancelSwapsAfterTimeout();
    assert(!d.latchRequest && d.pendingSlot == -1 && (d.unconfirmedSlotMask & (1u << 2)) != 0 && !d.slotEvictable(2));

    // Restored 613996ad: Deferred direct-head replacement, staged sleep drop, unsupported UBWC via kickOnce()
    resetEnv(d, true);
    gB.unlatched = true;
    OriginalLegacySwapRequest rOld, rHead; setupSwap(rOld, &gSurf, 10); setupSwap(rHead, &gSurf, 11);
    d.queue = {&rOld}; d.validate(&rOld);
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && d.backendFlipRequest == &rOld);
    d.queue = {&rHead}; d.validate(&rHead);
    gB.unlatched = false; gNow += 1000000ull; d.latchTick();
    assert(!d.backendFlipDeferred && d.latchRequest == &rHead && gCompleted.empty());
    // Staged sleep drop via flipStagedNow() when waitDisplayAwake() returns false
    resetEnv(d, true);
    OriginalLegacySwapRequest rSt; setupSwap(rSt, &gSurf, 12);
    d.queue = {&rSt}; d.validate(&rSt);
    d.stagedRequest = &rSt; d.stagedSlot = 1; d.stagedStride = 400; d.stagedReady = true;
    d.displayAwakeConfirmed = false;
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gWakeResult = false;
    d.flipStagedNow();
    assert(!d.stagedRequest && gCompleted.size() == 1 && gCompleted[0] == &rSt);
    // Unsupported UBWC through kickOnce() -> Unsubmitted -> fails cleanly as unshown
    resetEnv(d, true);
    gB.supported = false;
    d.directSlots[1].ubwc.active = true; d.directSlots[1].ubwc.pixelPitch = 512;
    OriginalLegacySwapRequest rUbwc; setupSwap(rUbwc, &gSurf, 13);
    d.queue = {&rUbwc}; d.validate(&rUbwc);
    d.kickSwapQueue();
    assert(!d.backendFlipDeferred && !d.latchRequest && gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    std::puts("PASS Round 5 B1/B2/I4/I5/M2 and all restored 613996ad regressions");
}

static void testRound6AllBlockingImportantAndRestoredGaps() {
    Display d;

    // R6-B1a: Stateful Sheng standby mock (wantOff gates mmio_ready): PM-on encountering parked blank
    // must call sheng_display_standby_notify(false) to clear wantOff so consumePendingQueueKick() does not spin!
    if (&sheng_display_standby_mmio_ready) {
        resetEnv(d, true);
        __atomic_store_n(&gStandbyGatesMmio, 1u, __ATOMIC_RELEASE);
        OriginalLegacySwapRequest b1; setupSwap(b1, nullptr, 101);
        d.queue = {&b1}; d.validate(&b1, true);
        d.applyPowerStateLocked(0);
        assert(__atomic_load_n(&gStandbyWantOff, __ATOMIC_ACQUIRE) == 1u);
        assert(!sheng_display_standby_mmio_ready());
        d.kickSwapQueue();
        assert(d.pendingQueueKick && gWakeCalls == 0);
        const unsigned offBefore = gStandbyOffCalls;
        d.applyPowerStateLocked(1);
        assert(gStandbyOffCalls == offBefore + 1);
        assert(__atomic_load_n(&gStandbyWantOff, __ATOMIC_ACQUIRE) == 0u);
        assert(d.backendBootConfirmPending && !d.pendingQueueKick);
        gB.latched = true; gNow += 1000000ull; d.latchTick();
        assert(d.directBoot && gCompleted.size() == 1 && d.standbyRequested &&
               __atomic_load_n(&gStandbyWantOff, __ATOMIC_ACQUIRE) == 1u);
    }

    // R6-B1b: Consecutive blanks: blank #1 sets standbyRequested=true; blank #2 fast-completes without waking
    // when directBoot && bootPreFilledBlack, or wakes & completes cleanly if bootPreFilledBlack==false!
    resetEnv(d, true);
    OriginalLegacySwapRequest blk1, blk2, blk3;
    setupSwap(blk1, nullptr, 102); setupSwap(blk2, nullptr, 103); setupSwap(blk3, nullptr, 104);
    d.queue = {&blk1}; d.validate(&blk1, true);
    d.kickSwapQueue();
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(d.directBoot && d.bootPreFilledBlack && d.standbyRequested && gCompleted.size() == 1);
    const unsigned wakesAfterBlk1 = gWakeCalls;
    d.queue = {&blk2}; d.validate(&blk2, true);
    d.kickSwapQueue();
    assert(gWakeCalls == wakesAfterBlk1);
    assert(gCompleted.size() == 2 && gCompleted[1] == &blk2 && d.standbyRequested && !d.pendingQueueKick);
    d.bootPreFilledBlack = false;
    d.queue = {&blk3}; d.validate(&blk3, true);
    d.kickSwapQueue();
    assert(gWakeCalls == wakesAfterBlk1 + 1);
    assert(gCompleted.size() == 3 && gCompleted[2] == &blk3 && d.bootPreFilledBlack && d.standbyRequested);

    // R6-B2: directToBoot() returning BootTransition::Failed on linear Unsubmitted fails swap cleanly
    if (&sheng_display_standby_mmio_ready) {
        resetEnv(d, false);
        __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        OriginalLegacySwapRequest blkFail, copyFail;
        setupSwap(blkFail, nullptr, 105); setupSwap(copyFail, &gSurf, 106, false);
        d.queue = {&blkFail}; d.validate(&blkFail, true);
        d.kickSwapQueue();
        assert(!d.transferred && !d.backendFlipDeferred && !d.backendBootConfirmPending);
        assert(gCompleted.size() == 1 && gCompleted[0] == &blkFail && gCompletedTimes[0] == 0);
        d.queue = {&copyFail}; d.validate(&copyFail, false);
        d.kickSwapQueue();
        assert(!d.transferred && !d.backendFlipDeferred && !d.backendBootConfirmPending);
        assert(gCompleted.size() == 2 && gCompleted[1] == &copyFail && gCompletedTimes[0] == 0);
    }

    // R6-B3a: Post-wake UBWC remapping failure (reslot < 0) fails cleanly without submitting cleared slot
    resetEnv(d, true, false);
    d.backendActive = false; d.backendStartedGen = 0; d.backendStartDeferred = true;
    d.displayAwakeConfirmed = false;
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gWakeSetsMmioReady = true;
    d.failSecondDirectSlot = true;
    OriginalLegacySwapRequest rReslotFail; setupSwap(rReslotFail, &gSurf, 107);
    d.queue = {&rReslotFail}; d.validate(&rReslotFail);
    d.kickSwapQueue();
    assert(d.directSlotCalls == 2 && gB.presentCalls == 0 && !d.latchRequest && !d.transferred);
    assert(gCompleted.size() == 1 && gCompleted[0] == &rReslotFail && gCompletedTimes[0] == 0);

    // R6-B3b: Post-wake UBWC remapping that changes backing re-runs gpuWrote() before flip
    resetEnv(d, true, false);
    d.backendActive = false; d.backendStartedGen = 0; d.backendStartDeferred = true;
    d.displayAwakeConfirmed = false;
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gWakeSetsMmioReady = true;
    d.changeBackingOnSecondDirectSlot = true;
    OriginalLegacySwapRequest rReslotOk; setupSwap(rReslotOk, &gSurf, 108);
    d.queue = {&rReslotOk}; d.validate(&rReslotOk);
    d.kickSwapQueue();
    assert(d.directSlotCalls == 2 && d.gpuWroteCalls == 2 && d.latchRequest == &rReslotOk);

    // R6-B4: native_dpu_scanout_busy() conservatively returns true on contention (odd gDpuBackendSeq)
    // and native_dpu_unregister_backend() notifies native_adreno_scanout_released()
    resetEnv(d, true);
    gB.busyResult = false;
    assert(!native_dpu_scanout_busy(0x1000ull));
    assert(gB.busyCalls == 1);
    __atomic_store_n(&gDpuBackendSeq, 1ull, __ATOMIC_RELEASE);
    assert(native_dpu_scanout_busy(0x1000ull) == true);
    assert(gB.busyCalls == 1);
    __atomic_store_n(&gDpuBackendSeq, 2ull, __ATOMIC_RELEASE);
    const unsigned relBefore = __atomic_load_n(&gScanoutReleasedCalls, __ATOMIC_RELAXED);
    native_dpu_unregister_backend(&gOps);
    assert(__atomic_load_n(&gScanoutReleasedCalls, __ATOMIC_RELAXED) == relBefore + 1);

    // R6-I1: Contended startDirect() sets backendStartDeferred=true; contended flip() returns Busy WITHOUT setting backendOwned=true
    resetEnv(d, true, false);
    d.backendActive = false; d.backendOwned = false; d.backendStartDeferred = false;
    __atomic_store_n(&gDpuBackendSeq, 3ull, __ATOMIC_RELEASE);
    d.runProductionStartDirectInit();
    assert(d.backendStartDeferred && !d.backendActive);
    d.backendStartDeferred = false; d.backendOwned = false;
    OriginalLegacySwapRequest rCont; setupSwap(rCont, &gSurf, 109);
    d.queue = {&rCont}; d.validate(&rCont);
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && d.lastFlipContended && !d.backendOwned);
    __atomic_store_n(&gDpuBackendSeq, 4ull, __ATOMIC_RELEASE);

    // R6-I2: Copy-only display (directOn == false) parked during PM-off recovers on PM-on
    resetEnv(d, false);
    d.directOn = false; d.directBoot = true;
    OriginalLegacySwapRequest rCopyOnly; setupSwap(rCopyOnly, &gSurf, 110, false);
    d.queue = {&rCopyOnly}; d.validate(&rCopyOnly);
    d.applyPowerStateLocked(0);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    d.kickSwapQueue();
    assert(d.pendingQueueKick && gCompleted.empty());
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    d.applyPowerStateLocked(1);
    assert(!d.pendingQueueKick && gCompleted.size() == 1 && gCompleted[0] == &rCopyOnly);

    // R6-I4: Superseded deferred flip when queue becomes empty must NOT set pendingQueueKick or spin 10ms timer
    resetEnv(d, true);
    gB.unlatched = true;
    OriginalLegacySwapRequest rSup; setupSwap(rSup, &gSurf, 111);
    d.queue = {&rSup}; d.validate(&rSup);
    d.kickSwapQueue();
    assert(d.backendFlipDeferred);
    d.queue.clear();
    d.applyPowerStateLocked(0);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    const unsigned armsSup = d.timer.arms;
    gNow += 1000000ull; d.latchTick();
    assert(!d.backendFlipDeferred && !d.pendingQueueKick && d.timer.arms == armsSup);

    // R6-I5: Blank pre-fill failure goes through failUnshownSwap() terminal completion
    resetEnv(d, true);
    gFillFail = true;
    OriginalLegacySwapRequest rBlkFillFail; setupSwap(rBlkFillFail, nullptr, 112);
    d.queue = {&rBlkFillFail}; d.validate(&rBlkFillFail, true);
    d.kickSwapQueue();
    assert(gFillCalls == 1 && gB.presentCalls == 0 && gCompleted.size() == 1 && gCompleted[0] == &rBlkFillFail && gCompletedTimes[0] == 0);

    // R5-I6 Case 4 + M2: Deferred busy-retry with sleeping==0 && !panelPowerOff && !mmio_ready() fails cleanly with MMIO trap armed
    if (&sheng_display_standby_mmio_ready) {
        resetEnv(d, true);
        gB.unlatched = true;
        OriginalLegacySwapRequest rDef; setupSwap(rDef, &gSurf, 113);
        d.queue = {&rDef}; d.validate(&rDef);
        d.kickSwapQueue();
        assert(d.backendFlipDeferred && d.seqOf(&rDef) != 0);
        __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        gB.mmioTrap = true;
        assert(sheng_system_sleeping == 0 && !d.panelPowerOff);
        const unsigned wakesC4 = gWakeCalls;
        gNow += 1000000ull; d.latchTick();
        assert(gWakeCalls == wakesC4 && !d.backendFlipDeferred && !d.transferred && !d.seqOf(&rDef) &&
               d.regs[Display::kCtlFlush / 4] == 0 && d.regs[(Display::kVig[0] + 0x14) / 4] == 0 &&
               d.regs[(Display::kVig[1] + 0x14) / 4] == 0 &&
               gCompleted.size() == 1 && gCompleted[0] == &rDef && gCompletedTimes[0] == 0 &&
               gRelbufNotifyCalls == 0 && gSwapInfoDispatchCalls == 0);
    }

    // R5-I6 Case 7 + M2: Staged busy with scan-taken ownership -> platform sleep -> latchTick() untakes & fails cleanly
    resetEnv(d, true);
    gB.unlatched = true;
    OriginalLegacySwapRequest rStBusy; setupSwap(rStBusy, &gSurf, 114);
    d.queue = {&rStBusy}; d.validate(&rStBusy);
    d.stagedRequest = &rStBusy; d.stagedSlot = 1; d.stagedStride = 400; d.stagedReady = true;
    d.noteScanTaken(&rStBusy, d.directSlots[1].memory);
    d.flipStagedNow();
    assert(!d.stagedRequest && d.transferred && d.backendFlipDeferred &&
           d.backendFlipRequest == &rStBusy && d.seqOf(&rStBusy) != 0 &&
           d.regs[Display::kCtlFlush / 4] == 0 && d.regs[(Display::kVig[0] + 0x14) / 4] == 0 &&
           d.regs[(Display::kVig[1] + 0x14) / 4] == 0);
    sheng_system_sleeping = 1;
    gB.mmioTrap = true;
    const unsigned wakesC7 = gWakeCalls;
    gNow += 1000000ull; d.latchTick();
    assert(gWakeCalls == wakesC7 && !d.backendFlipDeferred && !d.transferred && !d.seqOf(&rStBusy) &&
           d.regs[Display::kCtlFlush / 4] == 0 && d.regs[(Display::kVig[0] + 0x14) / 4] == 0 &&
           d.regs[(Display::kVig[1] + 0x14) / 4] == 0 &&
           gCompleted.size() == 1 && gCompleted[0] == &rStBusy && gCompletedTimes[0] == 0 &&
           gRelbufNotifyCalls == 0 && gSwapInfoDispatchCalls == 0);

    std::puts("PASS Round 6 B1/B2/B3/B4, I1/I2/I4/I5, and R5-I6 Cases 4 & 7");
}

static void testRound7UnifiedStateMachinesAndInvariants() {
    Display d;

    // R7-B1a: Blank exposed AFTER PM-on (direct frame awaiting latch, blank queued behind, PM-off -> PM-on -> frame1 confirms)
    if (&sheng_display_standby_mmio_ready) {
        resetEnv(d, true);
        __atomic_store_n(&gStandbyGatesMmio, 1u, __ATOMIC_RELEASE);
        OriginalLegacySwapRequest r1, blk; setupSwap(r1, &gSurf, 201); setupSwap(blk, nullptr, 202);
        d.queue = {&r1}; d.validate(&r1);
        d.kickSwapQueue();
        assert(d.latchRequest == &r1);
        d.queue.push_back(&blk); d.validate(&blk, true);
        d.applyPowerStateLocked(0);
        assert(__atomic_load_n(&gStandbyWantOff, __ATOMIC_ACQUIRE) == 1u);
        d.applyPowerStateLocked(1); // PM-on while r1 still owns queue!
        // r1 confirms latch -> advanceQueueAfterCompletion exposes blk -> prepareHeadForResume wakes & submits blk!
        gB.latched = true; gNow += 1000000ull; d.latchTick();
        assert(gCompleted.size() == 1 && gCompleted[0] == &r1);
        assert(!d.standbyRequested && __atomic_load_n(&gStandbyWantOff, __ATOMIC_ACQUIRE) == 0u);
        assert(d.backendBootConfirmPending);
        gB.latched = true; gNow += 1000000ull; d.latchTick();
        assert(gCompleted.size() == 2 && gCompleted[1] == &blk && d.directBoot && d.standbyRequested &&
               __atomic_load_n(&gStandbyWantOff, __ATOMIC_ACQUIRE) == 1u);
    }

    // R7-B1b: blank1 -> nonblank -> blank2 all validated before blank1 completes must NOT strand middle nonblank!
    resetEnv(d, true);
    OriginalLegacySwapRequest blk1, mid, blk2;
    setupSwap(blk1, nullptr, 203); setupSwap(mid, &gSurf, 204); setupSwap(blk2, nullptr, 205);
    d.queue = {&blk1}; d.validate(&blk1, true);
    d.kickSwapQueue();
    assert(d.backendBootConfirmPending);
    d.queue.push_back(&mid); d.validate(&mid, false);
    d.queue.push_back(&blk2); d.validate(&blk2, true); // gPanelBlanked is true again!
    assert(gPanelBlanked);
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    // blk1 completed, saw mid (non-blank) still queued -> did NOT enter standby; mid is now latching!
    assert(!d.standbyRequested && gCompleted.size() == 1 && gCompleted[0] == &blk1 && d.latchRequest == &mid);
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    // mid completed -> blk2 is now awaiting boot confirm!
    assert(gCompleted.size() == 2 && gCompleted[1] == &mid && d.backendBootConfirmPending);
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    // blk2 completed -> no non-blank left -> enters standby!
    assert(gCompleted.size() == 3 && gCompleted[2] == &blk2 && d.directBoot && d.standbyRequested);

    // R7-B3: Deferred startup completing inside flip() / retryDeferredBackendFlip() returns NeedsReslot and resolves UBWC!
    resetEnv(d, true, false);
    d.backendActive = false; d.backendStartedGen = 0; d.backendStartDeferred = true;
    d.changeBackingOnSecondDirectSlot = true;
    // Simulate contention during initial directSlot(), then uncontended during retryDeferredBackendFlip():
    __atomic_store_n(&gDpuBackendSeq, 5ull, __ATOMIC_RELEASE); // contended
    OriginalLegacySwapRequest rDefUbwc; setupSwap(rDefUbwc, &gSurf, 206);
    d.queue = {&rDefUbwc}; d.validate(&rDefUbwc);
    d.kickSwapQueue();
    // R7-I1: contended deferred start must NOT fabricate backendOwned=true!
    assert(d.backendFlipDeferred && d.lastFlipContended && !d.backendOwned);
    __atomic_store_n(&gDpuBackendSeq, 6ull, __ATOMIC_RELEASE); // contention ends
    gNow += 1000000ull; d.latchTick();
    // retryDeferredBackendFlip() got NeedsReslot -> restarted kickOnce() -> directSlot() resolved UBWC + gpuWrote() ran again -> submitted!
    assert(!d.backendFlipDeferred && d.directSlotCalls == 2 && d.gpuWroteCalls == 2 &&
           d.directSlots[1].ubwc.active && d.latchRequest == &rDefUbwc && d.latchUsedBackend);

    // R7-I1b: Confirmed-absent backend and persistent start() failure clear backendStartDeferred and allow pre-ownership linear fallback!
    resetEnv(d, false);
    d.backendActive = false; d.backendOwned = false; d.backendStartDeferred = true;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Submitted);
    assert(!d.backendStartDeferred && !d.lastFlipUsedBackend && d.regs[Display::kCtlFlush / 4] == 0x3u);
    resetEnv(d, true, false);
    d.backendActive = false; d.backendOwned = false; d.backendStartDeferred = true; gB.startFail = true;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Submitted);
    assert(!d.backendStartDeferred && !d.lastFlipUsedBackend && d.regs[Display::kCtlFlush / 4] == 0x3u);

    // R7-B4 + R7-I5: Live unregister/replace preserves scanout_busy() protection and suppresses premature wake;
    // quiescent register/unregister DOES wake waiting producers!
    resetEnv(d, true);
    // Quiescent register wakes producers (I5)
    const unsigned relReg0 = __atomic_load_n(&gScanoutReleasedCalls, __ATOMIC_RELAXED);
    assert(native_dpu_register_backend(&gOps) == 0);
    assert(__atomic_load_n(&gScanoutReleasedCalls, __ATOMIC_RELAXED) == relReg0 + 1);
    // Submit live frame with 64-bit anchor & companion physicals
    d.directSlots[1].anchorPhysical = 0x180005000ull;
    d.directSlots[1].physical = 0x180006000ull;
    OriginalLegacySwapRequest rLive; setupSwap(rLive, &gSurf, 207);
    d.queue = {&rLive}; d.validate(&rLive);
    d.kickSwapQueue();
    assert(d.pendingSlot == 1 && (__atomic_load_n(&gProtectedSlotMask, __ATOMIC_ACQUIRE) & (1u << 1)) != 0);
    // R9-I3: Unregister while live wakes unrelated waiters (so none strand on odd-seq contention)
    // while keeping the live surface keys protected in gProtectedSlot* / gRetiringKeys[].
    const unsigned relLive0 = __atomic_load_n(&gScanoutReleasedCalls, __ATOMIC_RELAXED);
    native_dpu_unregister_backend(&gOps);
    assert(__atomic_load_n(&gScanoutReleasedCalls, __ATOMIC_RELAXED) == relLive0 + 1);
    assert(native_dpu_scanout_busy(0x180005000ull) == true);
    assert(native_dpu_scanout_busy(0x180006000ull) == true);
    assert(native_dpu_scanout_busy(0xdeadbeefull) == false); // R8-B4: unrelated surfaces are NOT wedged
    // Once quiescence is confirmed (completeBootLatchConfirmed clears mask to 0), protection clears & wakes producers!
    d.pendingSlot = -1; d.stagedSlot = -1; d.latchRequest = nullptr;
    d.bootSubmission = ++gScanoutSubmission;
    assert(d.completeBootLatchConfirmed(Display::BootCaller::None, nullptr, 0ull));
    assert(__atomic_load_n(&gScanoutReleasedCalls, __ATOMIC_RELAXED) == relLive0 + 2);
    assert(native_dpu_scanout_busy(0x180005000ull) == false);

    // R7-I2: Copy-only display (directOn=false, latchTimer=nullptr, wakeTimer!=nullptr) with async readiness after PM-on!
    resetEnv(d, false);
    d.directOn = false; d.directBoot = true; d.latchTimer = nullptr; d.wakeTimer = &d.copyWakeTimer;
    OriginalLegacySwapRequest rCopyAsync; setupSwap(rCopyAsync, &gSurf, 208, false);
    d.queue = {&rCopyAsync}; d.validate(&rCopyAsync);
    d.applyPowerStateLocked(0);
    if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    else gWakeResult = false;
    d.kickSwapQueue();
    assert(d.pendingQueueKick && gCompleted.empty());
    // PM-on returns while MMIO readiness is STILL false -> wakeTimer armed!
    const unsigned wtBefore = d.copyWakeTimer.arms;
    d.applyPowerStateLocked(1);
    assert(d.pendingQueueKick && wtBefore > 0 && d.copyWakeTimer.due == gNow + 10000000ull && d.copyWakeTimer.lastUs == 10000 && gCompleted.empty());
    // R9-I8: Readiness later becomes true and wakeTimer fires resumeSuspendedConfirmation()
    // WITHOUT any manual displayAwakeConfirmed assignment -> swap completes!
    if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    else gWakeResult = true;
    d.resumeSuspendedConfirmation(true);
    assert(!d.pendingQueueKick && gCompleted.size() == 1 && gCompleted[0] == &rCopyAsync);

    // R7-I3: Failed parked blank restores standbyRequested and Sheng wantOff!
    if (&sheng_display_standby_mmio_ready) {
        resetEnv(d, true);
        __atomic_store_n(&gStandbyGatesMmio, 1u, __ATOMIC_RELEASE);
        OriginalLegacySwapRequest blkFail; setupSwap(blkFail, nullptr, 209);
        d.queue = {&blkFail}; d.validate(&blkFail, true);
        d.applyPowerStateLocked(0);
        d.kickSwapQueue();
        assert(d.pendingQueueKick);
        gFillFail = true;
        d.applyPowerStateLocked(1); // unparks blank, pre-fill fails -> failUnshownSwap restores standby!
        assert(gCompleted.size() == 1 && gCompleted[0] == &blkFail && gCompletedTimes[0] == 0);
        assert(d.standbyRequested && __atomic_load_n(&gStandbyWantOff, __ATOMIC_ACQUIRE) == 1u);
    }

    // R7-I4: Async wake restores displayAwakeConfirmed so stop() calls ops->stop()
    if (&sheng_display_standby_mmio_ready) {
        resetEnv(d, true);
        d.applyPowerStateLocked(0);
        assert(!d.displayAwakeConfirmed);
        __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        d.applyPowerStateLocked(1);
        assert(d.displayAwakeConfirmed); // restored by displayMmioReady()!
        d.runProductionStopRevoke();
        assert(gB.stopCalls == 1);
    }

    // R7-I6: Failed waitDisplayAwake() routes through failUnshownSwap() (ts==0, no notifications, !transferred even with retire=0)
    resetEnv(d, true);
    d.displayAwakeConfirmed = false;
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gBootRetire = 0; gWakeResult = false;
    OriginalLegacySwapRequest rWakeFail; setupSwap(rWakeFail, &gSurf, 210);
    d.queue = {&rWakeFail}; d.validate(&rWakeFail);
    d.kickSwapQueue();
    assert(!d.transferred && gCompleted.size() == 1 && gCompleted[0] == &rWakeFail &&
           gCompletedTimes[0] == 0 && gRelbufNotifyCalls == 0 && gSwapInfoDispatchCalls == 0);

    // R7-I7 + R8-m1: GPU copy failure sets per-request bypass, PM-off parks kick, PM-on takes CPU fallback
    // (no second GPU offer!), and swapstat[7] copy-path accounting increments exactly once overall!
    resetEnv(d, false);
    d.directOn = false; d.directBoot = true; gGpuOfferAccept = true;
    OriginalLegacySwapRequest rGpuFb; setupSwap(rGpuFb, &gSurf, 211);
    d.queue = {&rGpuFb}; d.validate(&rGpuFb);
    const uint32_t stat7GpuFb0 = native_legacy_swapstat[7];
    gActivateOk = false; // prevent early-retire so rGpuFb stays at queue head for GPU failure fallback
    d.kickSwapQueue();
    gActivateOk = true;
    assert(gGpuOfferCalls == 1 && d.gpuRequest == &rGpuFb && d.transferred && !d.gpuRetired);
    assert(native_legacy_swapstat[7] == stat7GpuFb0 + 1u);
    // Simulate GPU failure right as PM-off arrives:
    d.applyPowerStateLocked(0);
    d.finishGpuSwap(-1);
    assert(!gBootWriter && !d.gpuRequest);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    d.kickSwapQueue(); // parked by PM-off: must NOT clear gpuBypassRequest!
    assert(d.pendingQueueKick && d.gpuBypassRequest == &rGpuFb && gGpuOfferCalls == 1);
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    d.applyPowerStateLocked(1);
    assert(gGpuOfferCalls == 1); // NOT offered to GPU a second time!
    assert(gCopyCalls >= 1 && !d.gpuBypassRequest && gCompleted.size() == 1 && gCompleted[0] == &rGpuFb);
    assert(native_legacy_swapstat[7] == stat7GpuFb0 + 1u); // R8-m1: overall delta of 1, not 2!

    std::puts("PASS Round 7 unified state machines (B1/B3/B4, I1-I7, M2)");
}


static void testRound8Regressions() {
    Display d;

    // R8-B1: Real production finishGpuSwap() compiles cleanly and handles early-retired
    // GPU failure via gpuBypassNext without re-offering to GPU.
    resetEnv(d, false);
    d.directOn = false; d.directBoot = true; gGpuOfferAccept = true;
    OriginalLegacySwapRequest rB1a, rB1b;
    setupSwap(rB1a, &gSurf, 801);
    setupSwap(rB1b, &gSurf, 802);
    d.queue = {&rB1a, &rB1b}; d.validate(&rB1a); d.validate(&rB1b);
    gActivateOk = true; // early-retired!
    d.kickSwapQueue();
    assert(gGpuOfferCalls == 1 && d.gpuRequest == &rB1a && d.gpuRetired);
    d.finishGpuSwap(-1);
    // finishGpuSwap(-1) sets gpuBypassNext=true and immediately calls kickSwapQueue(), which
    // runs CPU fallback for rB1b without calling GPU offer a second time and clears gpuBypassNext.
    assert(!d.gpuBypassNext && !d.gpuRequest && gGpuOfferCalls == 1 && gCopyCalls >= 1);

    // R8-B2: Cross-entry backend startup while a pre-startup linear slot is pending triggers NeedsReslot
    resetEnv(d, true);
    d.backendActive = true; d.backendStartedGen = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
    d.directOn = true; d.directSlots[0].memory = &gMem; d.directSlots[0].physical = 0x51000000ull;
    d.directSlots[0].ubwc.active = false; d.directSlots[0].mappedBackendGen = 0; d.directSlots[0].mapGen = 1;
    assert(d.flip(0x1000u, 1024u, &d.directSlots[0], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::NeedsReslot);

    // R8-B3: Pre-submit reservation protects first direct frame *during* b.ops->present() and rolls back on refusal
    resetEnv(d, false);
    static bool sawPendingDuringPresent = false;
    static bool presentOk = false;
    NativeDpuBackendOps probeOps = gOps;
    probeOps.present = [](void *, const native_dpu::LayerDesc *, uint32_t, bool, uint64_t *) -> bool {
        sawPendingDuringPresent = (__atomic_load_n(&gPendingSubmitSlotMask, __ATOMIC_ACQUIRE) != 0) &&
            (__atomic_load_n(&gPendingSubmitAnchor[0], __ATOMIC_ACQUIRE) == 0x52000000ull) &&
            (__atomic_load_n(&gPendingSubmitPhysical[0], __ATOMIC_ACQUIRE) == 0x52000000ull);
        return presentOk;
    };
    assert(native_dpu_register_backend(&probeOps) == 0);
    d.backendActive = true; d.backendStartedGen = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
    d.directSlots[0].memory = &gMem; d.directSlots[0].physical = 0x52000000ull;
    d.directSlots[0].anchorPhysical = 0x52000000ull;
    d.directSlots[0].mappedBackendGen = d.backendStartedGen; d.directSlots[0].mapGen = 1;
    sawPendingDuringPresent = false; presentOk = false;
    assert(d.flip(0x1000u, 1024u, &d.directSlots[0], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Busy);
    assert(sawPendingDuringPresent);
    assert(__atomic_load_n(&gPendingSubmitSlotMask, __ATOMIC_ACQUIRE) == 0);

    // R8-B4: Live backend removal protects live keys WITHOUT blocking unrelated keys, and confirmed latch clears retiring keys
    resetEnv(d, true);
    d.backendActive = true; d.backendOwned = true; d.backendStartedGen = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
    d.directSlots[0].memory = &gMem; d.directSlots[0].physical = 0x53000000ull; d.directSlots[0].anchorPhysical = 0x53000000ull; d.directSlots[0].mappedBackendGen = d.backendStartedGen;
    d.shownSlot = 0; d.pendingSlot = -1;
    d.publishProtectedScanoutState();
    native_dpu_unregister_backend(&gOps);
    assert(__atomic_load_n(&gRetiringKeyCount, __ATOMIC_ACQUIRE) > 0);
    assert(native_dpu_scanout_busy(0x53000000ull));
    assert(!native_dpu_scanout_busy(0x99990000ull));
    d.shownSlot = -1; d.pendingSlot = -1;
    d.bootSubmission = ++gScanoutSubmission;
    assert(d.completeBootLatchConfirmed(Display::BootCaller::None, nullptr, 0ull));
    assert(__atomic_load_n(&gRetiringKeyCount, __ATOMIC_ACQUIRE) == 0);
    assert(!native_dpu_scanout_busy(0x53000000ull));

    // R8-I2: clearStaged() refreshes gProtectedSlotMask
    resetEnv(d, true);
    d.directSlots[2].memory = &gMem; d.directSlots[2].physical = 0x56000000ull; d.directSlots[2].anchorPhysical = 0x56000000ull;
    d.stagedSlot = 2;
    d.publishProtectedScanoutState();
    assert((__atomic_load_n(&gProtectedSlotMask, __ATOMIC_ACQUIRE) & (1u << 2)) != 0);
    d.clearStaged();
    assert((__atomic_load_n(&gProtectedSlotMask, __ATOMIC_ACQUIRE) & (1u << 2)) == 0);

    // R8-I3: Idempotent re-registration of the same backend ops does NOT increment gDpuBackendGen
    resetEnv(d, true);
    uint64_t genBefore = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
    assert(native_dpu_register_backend(&gOps) == 0);
    assert(__atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE) == genBefore);

    // R8-I5: MMIO not-ready refusal in flip() sets lastFlipContended = true and does NOT set backendOwned = true
    resetEnv(d, true);
    d.backendActive = true; d.backendOwned = false; d.backendStartedGen = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
    d.directSlots[0].memory = &gMem; d.directSlots[0].physical = 0x57000000ull; d.directSlots[0].mappedBackendGen = d.backendStartedGen;
    if (&sheng_display_standby_mmio_ready != nullptr) {
        __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        assert(d.flip(0x1000u, 1024u, &d.directSlots[0], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Busy);
        assert(d.lastFlipContended && !d.backendOwned);
        __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    }
    else {
        d.displayAwakeConfirmed = false;
        assert(d.flip(0x1000u, 1024u, &d.directSlots[0], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Busy);
        assert(d.lastFlipContended && !d.backendOwned);
    }

    // R8-I6: NeedsReslot preserves 50 ms deadline across retries
    resetEnv(d, true);
    OriginalLegacySwapRequest rI6; setupSwap(rI6, &gSurf, 806);
    d.validate(&rI6);
    d.reslotSince(&rI6, 1000ull);
    gNow = 1000ull + 20000000ull;
    d.deferBackendFlip(&rI6, 0, true, 0ull);
    assert(d.backendFlipSince == 1000ull);

    // R8-I7: cancelSwapsAfterTimeout() while panelPowerOff || gPanelBlanked restores standby
    resetEnv(d, false);
    d.panelPowerOff = true; d.standbyRequested = false; d.displayAwakeConfirmed = true;
    uint32_t standbyBefore = gStandbyOnCalls;
    d.cancelSwapsAfterTimeout();
    assert(d.standbyRequested && !d.displayAwakeConfirmed && gStandbyOnCalls > standbyBefore);

    std::puts("PASS Round 8 regressions (B1-B4, I2-I3, I5-I7)");
}


static void testRound9Regressions() {
    Display d;

    // R9-B1: Cached pre-startup linear slot (mappedBackendGen==0) -> backend starts ->
    // flip() returns NeedsReslot -> directSlot() cache hit verifies no companion & updates mappedBackendGen ->
    // second flip() returns Submitted without looping!
    resetEnv(d, true);
    d.backendActive = true; d.backendStartedGen = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
    d.directSlots[1].surface = &gSurf; d.directSlots[1].memory = &gMem;
    d.directSlots[1].physical = 0x61000000ull; d.directSlots[1].anchorPhysical = 0x61000000ull;
    d.directSlots[1].ubwc.active = false; d.directSlots[1].mappedBackendGen = 0; d.directSlots[1].mapGen = 1; d.directMapGen = 1;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::NeedsReslot);
    const int reslot = d.directSlot(&gSurf, &gMem);
    assert(reslot == 1 && d.directSlots[1].mappedBackendGen == d.backendStartedGen && d.directSlots[1].mapGen > 1);
    assert(d.flip(0x20000000u, 400, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Submitted);

    // R9-B2: Production stop() with pendingSlot=1, stagedSlot=2, !displayMmioReady() folds pendingSlot
    // into unconfirmedSlotMask BEFORE clearStaged() republishes gProtectedSlotMask (no protection gap!).
    resetEnv(d, true);
    d.directSlots[1].anchorPhysical = 0x62000000ull; d.directSlots[1].physical = 0x62000000ull;
    d.directSlots[2].anchorPhysical = 0x63000000ull; d.directSlots[2].physical = 0x63000000ull;
    d.pendingSlot = 1; d.stagedSlot = 2; d.shownSlot = -1;
    d.publishProtectedScanoutState();
    assert((__atomic_load_n(&gProtectedSlotMask, __ATOMIC_ACQUIRE) & (1u << 1)) != 0);
    d.panelPowerOff = true; d.standbyRequested = true; d.displayAwakeConfirmed = false;
    d.runProductionStopRevoke();
    assert((d.unconfirmedSlotMask & (1u << 1)) != 0);
    assert((__atomic_load_n(&gProtectedSlotMask, __ATOMIC_ACQUIRE) & (1u << 1)) != 0);
    assert((__atomic_load_n(&gProtectedSlotMask, __ATOMIC_ACQUIRE) & (1u << 2)) == 0);

    // R9-B3: Full-screen BGRA CPU copy after early-retired GPU failure (gpuBypassNext=true)
    // MUST still wait on gpuWrote() when directOn && fenceTimer!
    resetEnv(d, false);
    d.directOn = true; d.directBoot = true; gGpuOfferAccept = true;
    d.gpuBypassNext = true;
    d.gpuReady = false;
    OriginalLegacySwapRequest rB3; setupSwap(rB3, &gSurf, 903);
    d.queue = {&rB3}; d.validate(&rB3);
    d.kickSwapQueue();
    assert(d.transferred && gCopyCalls == 0 && d.gpuWroteCalls >= 1 && gCompleted.empty());
    // Once GPU fence retires, CPU copy completes without re-offering to GPU!
    d.gpuReady = true; d.transferred = false;
    d.kickSwapQueue();
    assert(gCopyCalls >= 1 && gGpuOfferCalls == 0 && !d.gpuBypassNext && gCompleted.size() == 1 && gCompleted[0] == &rB3);

    // R9-I1: Staged-to-deferred failure clears deferred slot from gProtectedSlotMask on timeout
    resetEnv(d, true);
    gB.unlatched = true;
    d.directSlots[2].anchorPhysical = 0x64000000ull; d.directSlots[2].physical = 0x64000000ull;
    d.shownSlot = -1; d.pendingSlot = -1;
    OriginalLegacySwapRequest rI1; setupSwap(rI1, &gSurf, 904);
    d.queue = {&rI1}; d.validate(&rI1);
    d.stagedRequest = &rI1; d.stagedSlot = 2; d.stagedStride = 400; d.stagedReady = true;
    d.publishProtectedScanoutState();
    assert((__atomic_load_n(&gProtectedSlotMask, __ATOMIC_ACQUIRE) & (1u << 2)) != 0);
    d.flipStagedNow();
    assert(d.backendFlipDeferred && d.backendFlipSlot == 2);
    assert((__atomic_load_n(&gProtectedSlotMask, __ATOMIC_ACQUIRE) & (1u << 2)) != 0);
    gNow += 60000000ull; // exceed 50 ms deadline
    d.latchTick();
    assert(!d.backendFlipDeferred && (__atomic_load_n(&gProtectedSlotMask, __ATOMIC_ACQUIRE) & (1u << 2)) == 0);
    assert(!native_dpu_scanout_busy(0x64000000ull));

    // R9-I2 + R9-I4 + R11-B1/M1: Concurrent unregister during present() refusal — wait until
    // the production unregister path holds the writer (odd seq) before refusing.
    resetEnv(d, false);
    static NativeDpuBackendOps unregOps = {};
    static std::thread *unregThread = nullptr;
    unregOps = gOps;
    unregOps.present = [](void *, const native_dpu::LayerDesc *, uint32_t, bool, uint64_t *) -> bool {
        const uint64_t genBefore = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
        unregThread = new std::thread([]() { native_dpu_unregister_backend(&unregOps); });
        while (__atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE) == genBefore)
            std::this_thread::yield(); // unregister unpublished oldGen and entered the generation barrier
        return false;
    };
    assert(native_dpu_register_backend(&unregOps) == 0);
    d.backendActive = true; d.backendStartedGen = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
    d.shownSlot = -1; d.pendingSlot = -1; d.stagedSlot = -1; d.publishProtectedScanoutState();
    d.directSlots[0].memory = &gMem; d.directSlots[0].physical = 0x65000000ull; d.directSlots[0].anchorPhysical = 0x65000000ull;
    d.directSlots[0].mappedBackendGen = d.backendStartedGen;
    assert(d.flip(0x1000u, 400, &d.directSlots[0], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Busy);
    unregThread->join(); delete unregThread; unregThread = nullptr;
    assert(__atomic_load_n(&gPendingSubmitSlotMask, __ATOMIC_ACQUIRE) == 0);
    assert(__atomic_load_n(&gRetiringKeyCount, __ATOMIC_ACQUIRE) == 0);
    assert(!native_dpu_scanout_busy(0x65000000ull));

    // R9-I5: Copy-fallback enforces request deadline and retirement clears it
    resetEnv(d, false);
    d.directOn = false; d.directBoot = true;
    OriginalLegacySwapRequest rI5; setupSwap(rI5, &gSurf, 905);
    d.queue = {&rI5}; d.validate(&rI5);
    d.reslotSince(&rI5, gNow);
    gNow += 60000000ull; // expired before copy fallback!
    d.kickSwapQueue();
    assert(gCopyCalls == 0 && !d.reslotSince(&rI5) && gCompleted.size() == 1 && gCompleted[0] == &rI5 && gCompletedTimes[0] == 0);

    std::puts("PASS Round 9 regressions (B1-B3, I1-I6, I8, M1-M2)");
}


static void testRound10Regressions() {
    Display d;

    // R10-B1: Pending gpuWrote() during deferred retry re-arms latchTimer AND fenceTick() resumes retry!
    resetEnv(d, true);
    gB.unlatched = true;
    OriginalLegacySwapRequest rB1; setupSwap(rB1, &gSurf, 1001);
    d.queue = {&rB1}; d.validate(&rB1);
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && d.backendFlipRequest == &rB1);
    // On retry, producer fence is pending -> latchTimer MUST be re-armed (deadline stays alive)!
    d.gpuReady = false;
    const unsigned latchArmsBefore = d.timer.arms;
    gNow += 1000000ull; d.latchTick();
    assert(d.backendFlipDeferred && d.timer.arms > latchArmsBefore && d.latchRequest == nullptr);
    // Producer fence retires and backend becomes idle -> fenceTick() resumes retryDeferredBackendFlip()!
    d.gpuReady = true; gB.unlatched = false;
    d.fenceTick();
    assert(!d.backendFlipDeferred && d.latchRequest == &rB1 && d.latchUsedBackend);

    // R10-B2 + R10-I5: stop() while asleep transfers stop to the lifecycle record;
    // drainPendingBackendStop() MUST NOT call ops->stop() while !displayMmioReady(), then calls it on wake!
    resetEnv(d, true, false);
    d.backendActive = false; d.backendStartedGen = 0;
    d.ensureBackendStarted();
    assert(d.backendActive && d.backendStartedOps == &gOps);
    d.applyPowerStateLocked(0);
    if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gB.mmioTrap = true; // ANY MMIO call while asleep would abort!
    const unsigned stopsBefore = gB.stopCalls;
    d.runProductionStopRevoke();
    assert(d.hasPendingStop() && hasPendingBackendStopFor(&gOps));
    assert(d.drainPendingBackendStop() == DrainStopStatus::NotReady); // must be a no-op while !displayMmioReady()!
    assert(gB.stopCalls == stopsBefore);
    // Wake display (re-acquired primary ownership after stop/restart) -> gated applyPowerStateLocked(1)
    // schedules off-gate pending-stop drain so ops->stop() runs strictly OFF-GATE (!d.loop.inGate())!
    gB.mmioTrap = false;
    bool wakeStopOffGate = false;
    gB.onStop = [&] {
        wakeStopOffGate = !d.loop.inGate();
    };
    if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    assert(d.tryClaimPrimarySingleton());
    d.loop.runAction([](void *owner, void *, void *, void *, void *) -> IOReturn {
        static_cast<Display *>(owner)->applyPowerStateLocked(1);
        return kIOReturnSuccess;
    }, &d);
    drainHostThreadCalls();
    gB.onStop = nullptr;
    assert(wakeStopOffGate && gB.stopCalls == stopsBefore + 1 && !d.hasPendingStop());
    assert(!hasPendingBackendStopFor(&gOps));

    // R10-B5: Active-idle backend rejects linear layout -> reservation stays continuously active into linear fallback!
    resetEnv(d, false);
    static bool sawReservationInCanScanout = false;
    static NativeDpuBackendOps rejectLinOps = gOps;
    rejectLinOps.canScanout = [](void *, const native_dpu::LayerDesc *, uint32_t) -> bool {
        sawReservationInCanScanout = (__atomic_load_n(&gPendingSubmitSlotMask, __ATOMIC_ACQUIRE) != 0u);
        return false; // reject linear layout while !backendOwned
    };
    assert(native_dpu_register_backend(&rejectLinOps) == 0);
    d.backendActive = true; d.backendOwned = false;
    d.backendStartedGen = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
    d.backendActivationSeq = 1;
    d.directSlots[1].anchorPhysical = 0x71000000ull; d.directSlots[1].physical = 0x71000000ull;
    d.directSlots[1].mappedBackendGen = d.backendStartedGen; d.directSlots[1].mappedActivationSeq = 1;
    sawReservationInCanScanout = false;
    const unsigned relBeforeB5 = __atomic_load_n(&gScanoutReleasedCalls, __ATOMIC_RELAXED);
    assert(d.flip(0x20000000u, 400, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Submitted);
    assert(sawReservationInCanScanout && !d.lastFlipUsedBackend);
    assert(__atomic_load_n(&gPendingSubmitSlotMask, __ATOMIC_ACQUIRE) != 0u); // continuously held!
    assert(__atomic_load_n(&gScanoutReleasedCalls, __ATOMIC_RELAXED) == relBeforeB5); // zero premature wake!

    // R10-I2 + R11-B1/M1: Non-empty retiring set + concurrent unregister writer drain + refuse.
    // Pre-seed retiring keys under the retiring seqlock (production capture path), then refuse
    // only after unregister holds the backend writer — must not deadlock; B cleaned, A protected.
    resetEnv(d, true);
    d.directSlots[0].anchorPhysical = 0x72000000ull; d.directSlots[0].physical = 0x72000000ull;
    d.directSlots[1].anchorPhysical = 0x73000000ull; d.directSlots[1].physical = 0x73000000ull;
    d.shownSlot = 0; d.pendingSlot = -1; d.stagedSlot = -1;
    d.publishProtectedScanoutState();
    {
        const uint64_t rseq = lockRetiringKeys();
        gRetiringKeys[0] = {0x72000000ull, d.displayId, 0, 1u};
        gRetiringKeys[1] = {0x73000000ull, d.displayId, 0, 0u};
        __atomic_store_n(&gRetiringKeyCount, 2u, __ATOMIC_RELEASE);
        unlockRetiringKeys(rseq);
    }
    static NativeDpuBackendOps refuseOps = {};
    static std::thread *refuseUnregThread = nullptr;
    refuseOps = gOps;
    refuseOps.present = [](void *, const native_dpu::LayerDesc *, uint32_t, bool, uint64_t *) -> bool {
        const uint64_t genBefore = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
        refuseUnregThread = new std::thread([]() { native_dpu_unregister_backend(&refuseOps); });
        while (__atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE) == genBefore)
            std::this_thread::yield(); // unregister unpublished oldGen and is draining generation references
        return false;
    };
    assert(native_dpu_register_backend(&refuseOps) == 0);
    assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
    d.directSlots[1].mappedBackendGen = d.backendStartedGen;
    d.directSlots[1].mappedActivationSeq = d.backendActivationSeq;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Busy);
    refuseUnregThread->join(); delete refuseUnregThread; refuseUnregThread = nullptr;
    assert(native_dpu_scanout_busy(0x72000000ull));  // A still protected!
    assert(!native_dpu_scanout_busy(0x73000000ull)); // B's speculative key cleaned up!

    // R10-I3: Expired request deadline is enforced BEFORE gpuWrote() (zero gpuWroteCalls)
    resetEnv(d, true);
    OriginalLegacySwapRequest rI3; setupSwap(rI3, &gSurf, 1003);
    d.queue = {&rI3}; d.validate(&rI3);
    d.reslotSince(&rI3, gNow);
    gNow += 60000000ull;
    d.kickSwapQueue();
    assert(d.gpuWroteCalls == 0 && !d.reslotSince(&rI3) && gCompleted.size() == 1 && gCompletedTimes[0] == 0);

    // R9-B3 + R10-I7: Full-screen BGRA CPU copy with gpuBypassNext=true resolves DirectSlot and consults backend fence
    resetEnv(d, true);
    d.ensureBackendStarted();
    d.directOn = true; d.directBoot = true;
    d.gpuBypassNext = true;
    d.gpuReady = false;
    OriginalLegacySwapRequest rI7; setupSwap(rI7, &gSurf, 1007);
    d.queue = {&rI7}; d.validate(&rI7);
    d.kickSwapQueue();
    assert(d.transferred && d.directSlotCalls == 1 && gB.fenceQueryCalls >= 1 && gCopyCalls == 0);

    // R11-B3: Deferred fence timeout clears fence identity so request-address reuse cannot inherit targets.
    resetEnv(d, true);
    OriginalLegacySwapRequest rB3; setupSwap(rB3, &gSurf, 1103);
    d.queue = {&rB3}; d.validate(&rB3);
    d.backendFlipDeferred = true; d.backendFlipBoot = false; d.backendFlipRequest = &rB3;
    d.backendFlipSlot = 1; d.backendFlipStride = 400; d.backendFlipSince = gNow;
    d.fenceFor = &rB3; d.fenceTarget = 10; d.fenceCaptured = true; d.fenceMemory = &gMem;
    gNow += 60000000ull;
    d.latchTick();
    assert(d.fenceFor == nullptr && d.fenceTarget == 0 && !d.fenceCaptured && d.fenceMemory == nullptr);

    // R11-B5: CPU fallback with companion slot fences the original memory, not the companion.
    resetEnv(d, true);
    d.ensureBackendStarted();
    d.directOn = true; d.directBoot = true; d.gpuBypassNext = true; d.gpuReady = true;
    d.slotForSurface = 1;
    static IOMemoryDescriptor companionSentinel;
    d.directSlots[1].compMemory = &companionSentinel;
    d.directSlots[1].physical = 0xC0A00000ull;
    d.directSlots[1].memory = &gMem;
    d.directSlots[1].surface = &gSurf;
    OriginalLegacySwapRequest rB5; setupSwap(rB5, &gSurf, 1105);
    d.queue = {&rB5}; d.validate(&rB5);
    const unsigned fqBefore = gB.fenceQueryCalls;
    d.kickSwapQueue();
    assert(d.gpuWroteCalls >= 1 && gB.fenceQueryCalls > fqBefore);
    assert(d.lastFencePhys == reinterpret_cast<uint64_t>(&gMem)); // fenced CPU source, not companion

    // R11-B5: directSlot()==-1 still queries backend fences via cpuSource.
    resetEnv(d, true);
    d.ensureBackendStarted();
    d.directOn = true; d.directBoot = true; d.gpuBypassNext = true; d.gpuReady = false;
    d.failSecondDirectSlot = true; d.directSlotCalls = 1; // next directSlot returns -1
    OriginalLegacySwapRequest rB5b; setupSwap(rB5b, &gSurf, 1106);
    d.queue = {&rB5b}; d.validate(&rB5b);
    const unsigned fq0 = gB.fenceQueryCalls;
    d.kickSwapQueue();
    assert(d.gpuWroteCalls >= 1 && gB.fenceQueryCalls > fq0);
    assert(d.transferred && gCopyCalls == 0);

    std::puts("PASS Round 10+11 regressions (B1-B5, I1-I6, M1)");
}

static std::atomic<bool> entered{false}, resumeCallback{false};
static void blockCallback() {
    entered.store(true, std::memory_order_release);
    while (!resumeCallback.load(std::memory_order_acquire)) std::this_thread::yield();
}
static void waitUntil(const std::atomic<bool> &condition) {
    while (!condition.load(std::memory_order_acquire)) std::this_thread::yield();
}
__attribute__((noinline)) static void testLayerCapabilityPin() {
    Display d;
    resetEnv(d, false);
    auto *ops = new NativeDpuBackendOps(gOps);
    ops->abiVersion = native_dpu::kBackendAbiVersionV2;
    ops->capabilities = native_dpu::kCapMultiLayer | native_dpu::kCapDefaultMultiLayer;
    ops->defaultMaxLayers = 3;
    assert(native_dpu_register_backend(ops) == 0);
    entered = false; resumeCallback = false;
    duringLayerRead = blockCallback;
    std::thread reader([&] { assert(d.desiredDirectLayers() == 3); });
    waitUntil(entered);
    std::atomic<bool> retired{false};
    std::thread closer([&] {
        native_dpu_unregister_backend(ops);
        delete ops;
        retired = true;
    });
    while (native_dpu_active_backend()) std::this_thread::yield();
    assert(!retired);
    resumeCallback = true;
    reader.join(); closer.join();
    duringLayerRead = nullptr;
    assert(retired && d.desiredDirectLayers() == 1);
    std::puts("PASS capability reads pin the backend until default layer count is copied");
}

__attribute__((noinline)) static void testMappingAndWriterExclusion() {
    Display d;
    resetEnv(d);
    constexpr uint32_t mask = (1u << 1) | (1u << 8) | (1u << 11);
    uint64_t anchors[kProtectedScanoutSlots] = {}, physicals[kProtectedScanoutSlots] = {};
    for (unsigned k : {1u, 8u, 11u}) {
        gMappedSlotOwner[k] = d.displayId;
        anchors[k] = 0x100000 + k * 4096;
        physicals[k] = 0x200000 + k * 4096;
    }
    gMappedSlotOwner[11] = d.displayId + 1;
    assert(!reserveScanoutMask(d.displayId, mask, anchors, physicals));
    assert(!gPendingSubmitSlotMask);
    gMappedSlotOwner[11] = d.displayId;
    assert(reserveScanoutMask(d.displayId, mask, anchors, physicals));
    std::thread mapper([&] {
        for (unsigned k : {1u, 8u, 11u}) {
            assert(!mapScanoutSlot(d.displayId + 1, k, anchors, 1));
            assert(!reserveScanout(d.displayId + 1, k, 1, 2));
            assert(native_dpu_scanout_busy(anchors[k]) && native_dpu_scanout_busy(physicals[k]));
        }
    });
    mapper.join();
    assert(mappedSlots.empty());
    d.publishProtectedScanoutState();
    assert(!gPendingSubmitSlotMask);
    OriginalLegacySwapRequest r;
    setupSwap(r, &gSurf);
    d.directSlots[1].anchorPhysical = anchors[1];
    d.directSlots[1].physical = physicals[1];
    d.queue = {&r}; d.validate(&r); d.kickSwapQueue();
    assert(d.latchRequest == &r && (gProtectedSlotMask & 2u));
    assert(!native_dpu_scanout_busy(anchors[1]) && !native_dpu_scanout_busy(physicals[1]));
    gB.latched = true; d.latchTick();
    assert(!mapScanoutSlot(d.displayId + 1, 1, anchors, 1));
    assert(!native_dpu_scanout_busy(anchors[1]));
    gB.busyResult = true;
    assert(native_dpu_scanout_busy(anchors[1]));
    gB.busyResult = false;
    assert(d.snapshotPin.begin(1, &gMem)); d.publishProtectedScanoutState();
    assert(native_dpu_scanout_busy(anchors[1]) && native_dpu_scanout_busy(physicals[1]));
    d.finishSnapshotEnd();
    assert(!native_dpu_scanout_busy(anchors[1]));
    native_dpu_unregister_backend(&gOps);
    assert(native_dpu_scanout_busy(anchors[1]));
    std::puts("PASS atomic multi-slot ownership, backend writer policy, snapshot and retiring guards");
}

static void testGenerationRetirement() {
    for (bool boot : {false, true}) {
        Display d;
        resetEnv(d, false);
        auto *ops = new NativeDpuBackendOps(gOps);
        auto *context = new Backend;
        ops->context = context;
        ops->present = [](void *ctx, const native_dpu::LayerDesc *, uint32_t, bool, uint64_t *) {
            blockCallback();
            ++static_cast<Backend *>(ctx)->presentCalls;
            return true;
        };
        assert(native_dpu_register_backend(ops) == 0);
        assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
        d.directSlots[1].physical = d.directSlots[1].anchorPhysical = 0x41000000;
        OriginalLegacySwapRequest r;
        setupSwap(r, boot ? nullptr : &gSurf);
        d.queue = {&r}; d.validate(&r, boot);
        entered = false; resumeCallback = false; joinBlocked = false;
        std::atomic<bool> replaced{false}, removed{false};
        const auto generation = d.backendStartedGen;
        bool publicationObserved = false;
        afterAcceptance = [&] {
            assert(__atomic_load_n(&gBackendGenerations[generation & 1].refs, __ATOMIC_ACQUIRE));
            assert(!removed && !replaced);
            if (boot) {
                assert(d.backendBootConfirmPending && d.backendBootConfirmRequest == &r);
                assert(d.backendBootConfirmGen == generation);
            } else {
                assert(d.pendingSlot == 1 && d.latchRequest == &r && d.latchBackendGen == generation);
                assert((__atomic_load_n(&gProtectedSlotMask, __ATOMIC_ACQUIRE) & 2u) != 0);
            }
            publicationObserved = true;
        };
        std::thread submit([&] { d.kickSwapQueue(); });
        waitUntil(entered);
        std::thread replace([&] {
            assert(native_dpu_register_backend(&gOps2) == 0);
            replaced = true;
        });
        while (native_dpu_active_backend() != &gOps2) std::this_thread::yield();
        std::thread unregister([&] {
            observeJoin = true;
            native_dpu_unregister_backend(ops);
            removed = true;
        });
        waitUntil(joinBlocked);
        assert(!removed && !replaced);
        assert(__atomic_load_n(&gBackendGenerations[generation & 1].refs, __ATOMIC_ACQUIRE) > 0);
        // The new generation can serve independent queries without releasing the old barrier.
        assert(!native_dpu_scanout_busy(0x99000000));
        assert(gB2.busyCalls == 1);
        if (!boot) assert(native_dpu_scanout_busy(0x41000000));
        auto next = loadActiveDpuBackend();
        assert(next.ops == &gOps2 && next.gen != generation);
        resumeCallback = true;
        replace.join(); unregister.join(); submit.join();
        assert(publicationObserved);
        afterAcceptance = nullptr;
        assert(replaced && removed && context->presentCalls == 1);
        if (&sheng_display_standby_mmio_ready) assert(context->stopCalls == 1);
        if (boot) {
            assert(d.backendBootConfirmPending && d.backendBootConfirmRequest == &r);
            assert(d.backendBootConfirmGen == generation && d.bootConfirmUsedBackend);
        } else {
            assert(d.pendingSlot == 1 && d.latchRequest == &r && d.latchBackendGen == generation);
            assert(native_dpu_scanout_busy(0x41000000));
            assert(__atomic_load_n(&gRetiringKeyCount, __ATOMIC_ACQUIRE) != 0);
        }
        delete context;
        delete ops;
        d.latchTick();
        assert(gB2.pollCalls == 0 && gCompleted.size() == 1 && !gCompletedTimes[0]);
        d.runProductionStopRevoke();
        assert(gB2.stopCalls == 0);
    }
    std::puts("PASS replacement and unregister join a blocked present, slot and boot publication, freed ops teardown");
}

static void testCallbackPins() {
    for (unsigned path = 0; path < 5; ++path) {
        Display d; resetEnv(d, false);
        auto *ops = new NativeDpuBackendOps(gOps);
        if (path == 0) ops->start = [](void *, uint32_t, uint32_t, uint32_t) { blockCallback(); return true; };
        if (path == 1) ops->scanoutBusy = [](void *, uint64_t) { blockCallback(); return false; };
        if (path == 2) ops->scanoutReleased = [](void *) { blockCallback(); };
        if (path == 3) ops->querySurfaceFences = [](void *, const native_dpu::SurfaceKey *, uint32_t,
                                                  uint32_t *, uint32_t *, uint32_t *) { blockCallback(); return false; };
        if (path == 4) ops->pollLatched = [](void *, uint64_t *) { blockCallback(); return false; };
        assert(native_dpu_register_backend(ops) == 0);
        const auto gen = loadActiveDpuBackend().gen;
        if (path >= 3) assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
        OriginalLegacySwapRequest r;
        setupSwap(r, &gSurf);
        if (path == 4) {
            d.queue = {&r}; d.validate(&r); d.kickSwapQueue();
            assert(d.latchRequest == &r);
        }
        entered = false; resumeCallback = false;
        std::atomic<bool> returned{false};
        std::thread caller([&] {
            switch (path) {
            case 0: (void)d.ensureBackendStarted(); break;
            case 1: (void)native_dpu_scanout_busy(55); break;
            case 2: native_dpu_scanout_released(); break;
            case 3: assert(!d.gpuWrote(&r, nullptr, nullptr, &gMem)); break;
            case 4: d.latchTick(); break;
            }
        });
        waitUntil(entered);
        std::thread close([&] { native_dpu_unregister_backend(ops); returned = true; });
        while (__atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE) == gen) std::this_thread::yield();
        assert(__atomic_load_n(&gBackendGenerations[gen & 1].refs, __ATOMIC_ACQUIRE) && !returned);
        resumeCallback = true;
        caller.join(); close.join();
        assert(returned);
        delete ops;
        d.runProductionStopRevoke();
    }
    std::puts("PASS start, public queries, fence and confirmation callback lifetime");
}

static void testLatchPublicationBarrier() {
    for (bool boot : {false, true}) {
        Display d, successor;
        resetEnv(d);
        successor.displayAwakeConfirmed = true;
        const auto gen = d.backendStartedGen;
        OriginalLegacySwapRequest r;
        setupSwap(r, boot ? nullptr : &gSurf);
        d.queue = {&r}; d.validate(&r, boot); d.kickSwapQueue();
        assert(boot ? d.backendBootConfirmPending : d.latchRequest == &r);
        gB.latched = true;
        entered = false; resumeCallback = false;
        beforeLatchPublication = blockCallback;
        std::thread latch([&] { d.latchTick(); });
        waitUntil(entered);
        std::thread replace([] { assert(native_dpu_register_backend(&gOps2) == 0); });
        while (native_dpu_active_backend() != &gOps2) std::this_thread::yield();
        assert(__atomic_load_n(&gBackendGenerations[gen & 1].refs, __ATOMIC_ACQUIRE));
        // m3: Verify lifecycle reservation itself refuses while retiring generation is closing/pinned.
        {
            const ActiveDpuBackend bNew = loadActiveDpuBackend();
            assert(bNew.ops == &gOps2 && !bNew.contended);
            assert(reserveBackendStart(bNew, d.displayId) == 0);
        }
        assert(d.ensureBackendStarted() == Display::BackendStartStatus::Contended);
        resumeCallback = true;
        latch.join(); replace.join();
        beforeLatchPublication = nullptr;
        assert(!d.latchRequest && !d.backendBootConfirmPending);
        assert(boot ? d.directBoot : d.shownSlot == 1);
        d.releasePrimarySingleton(); d.lifecycleState = Display::kLifeStopped;
        assert(successor.tryClaimPrimarySingleton());
        if (boot) {
            // B3: d's blank swap entered physical standby (gPhysicalStandbyOff=true);
            // successor must confirm physical wake before starting MMIO!
            if (!&sheng_display_standby_mmio_ready) {
                assert(successor.ensureBackendStarted() == Display::BackendStartStatus::NotReady);
            }
            assert(successor.waitDisplayAwake() == Display::WakeStatus::Ready);
        }
        assert(successor.ensureBackendStarted() == Display::BackendStartStatus::Active);
        native_dpu_unregister_backend(&gOps2);
        successor.runProductionFullStop();
    }
    std::puts("PASS retiring generation owns successful slot and boot latch publication");
}

static void testExclusiveActivationAndStop() {
    Display a, b;
    resetEnv(a, false);
    b.displayAwakeConfirmed = true;
    auto ops = gOps;
    ops.start = [](void *, uint32_t, uint32_t, uint32_t) { blockCallback(); return true; };
    ops.stop = [](void *ctx) { blockCallback(); ++static_cast<Backend *>(ctx)->stopCalls; };
    assert(native_dpu_register_backend(&ops) == 0);
    entered = false; resumeCallback = false;
    std::thread starter([&] { assert(a.ensureBackendStarted() == Display::BackendStartStatus::Active); });
    waitUntil(entered);
    // m3: Verify lifecycle state is Starting and authorized reservation rejects contention!
    {
        BackendGuard guard(gLifecycleLock);
        assert(gActivation.state == ActivationState::Starting);
    }
    assert(a.ensureBackendStarted() == Display::BackendStartStatus::Contended);
    resumeCallback = true;
    starter.join();
    {
        BackendGuard guard(gLifecycleLock);
        assert(gActivation.state == ActivationState::Active);
    }
    {
        const ActiveDpuBackend bCur = loadActiveDpuBackend();
        assert(reserveBackendStart(bCur, a.displayId) == 0);
    }
    const auto activation = a.backendActivationSeq;
    a.directBoot = true; a.shownSlot = -1;
    entered = false; resumeCallback = false;
    std::thread stopper([&] { a.runProductionStopRevoke(); });
    waitUntil(entered);
    {
        BackendGuard guard(gLifecycleLock);
        assert(gActivation.state == ActivationState::Draining);
    }
    assert(!native_dpu_drain_pending_stops());
    resumeCallback = true;
    stopper.join();
    assert(gB.stopCalls == 1);
    assert(b.tryClaimPrimarySingleton());
    assert(b.ensureBackendStarted() == Display::BackendStartStatus::Active);
    assert(b.backendActivationSeq > activation);
    assert(enqueuePendingBackendStop(&ops, b.backendStartedGen, activation) == EnqueueStopStatus::AlreadyRetired);
    assert(!b.hasPendingStop());
    native_dpu_unregister_backend(&ops);
    if (!&sheng_display_standby_mmio_ready) return;

    // No live display or display timer is needed to service a deferred stop.
    resetEnv(a, false);
    a.releasePrimarySingleton();
    {
        Display last;
        last.displayAwakeConfirmed = true;
        assert(last.tryClaimPrimarySingleton());
        assert(native_dpu_register_backend(&gOps) == 0);
        assert(last.ensureBackendStarted() == Display::BackendStartStatus::Active);
        __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        scheduledStop = nullptr;
        stopRetryArms = 0;
        last.runProductionStopRevoke();
        assert(scheduledStop && stopRetryArms == 1);
        assert(!native_dpu_drain_pending_stops() && gB.stopCalls == 0);
    }
    scheduledStop(nullptr, nullptr);
    assert(stopRetryArms == 2 && !gB.stopCalls);
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    scheduledStop(nullptr, nullptr);
    assert(gB.stopCalls == 1 && stopRetryArms == 2);
    assert(native_dpu_drain_pending_stops() && gB.stopCalls == 1);

    // The timer fires after another drainer claims the stop, just before
    // that drainer discovers that the hardware is still asleep.
    resetEnv(a, true);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    a.runProductionStopRevoke();
    const unsigned priorArms = stopRetryArms;
    afterStopClaim = [] { scheduledStop(nullptr, nullptr); };
    assert(!native_dpu_drain_pending_stops());
    afterStopClaim = nullptr;
    assert(a.hasPendingStop() && stopRetryArms == priorArms + 1 && !gB.stopCalls);
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    scheduledStop(nullptr, nullptr);
    assert(!a.hasPendingStop() && gB.stopCalls == 1);

    // Keep an ordinary reference pinned as unregister closes admission.
    resetEnv(a, true);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    a.runProductionStopRevoke();
    assert(a.hasPendingStop());
    std::thread close;
    {
        auto pin = loadActiveDpuBackend();
        __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        close = std::thread([] { native_dpu_unregister_backend(&gOps); });
        while (__atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE) == pin.gen) std::this_thread::yield();
        assert(!native_dpu_drain_pending_stops() && hasPendingBackendStopFor(&gOps));
        assert(gB.stopCalls == 0);
    }
    close.join();
    assert(gB.stopCalls == 1 && !hasPendingBackendStopFor(&gOps));
    std::puts("PASS exclusive activation, post-destruction wake, unpublished stop retained through retirement");
}

static void testNullStopRetirement() {
    Display a, b, other;
    resetEnv(a, false);
    gOps.stop = nullptr;
    assert(native_dpu_register_backend(&gOps) == 0);
    assert(a.ensureBackendStarted() == Display::BackendStartStatus::Active);
    a.directBoot = true; a.shownSlot = -1;
    b.displayAwakeConfirmed = other.displayAwakeConfirmed = true;
    entered = false; resumeCallback = false;
    afterStopClaim = blockCallback;
    std::thread replace([] { assert(native_dpu_register_backend(&gOps2) == 0); });
    waitUntil(entered);
    assert(native_dpu_active_backend() == &gOps2 && hasPendingBackendStopFor(&gOps));
    a.runProductionStopRevoke();
    // m3: Authorize b explicitly so ensureBackendStarted() exercises Draining lifecycle contention (not auth).
    assert(b.tryClaimPrimarySingleton());
    {
        BackendGuard guard(gLifecycleLock);
        assert(gActivation.state == ActivationState::Draining);
    }
    assert(b.ensureBackendStarted() == Display::BackendStartStatus::Contended);
    assert(hasPendingBackendStopFor(&gOps) && !gB2.startCalls);
    resumeCallback = true;
    replace.join();
    afterStopClaim = nullptr;
    drainHostThreadCalls();
    assert(b.ensureBackendStarted() == Display::BackendStartStatus::Active);
    {
        const ActiveDpuBackend bCur = loadActiveDpuBackend();
        assert(reserveBackendStart(bCur, b.displayId) == 0);
    }
    assert(other.ensureBackendStarted() == Display::BackendStartStatus::Contended);
    assert(gB2.startCalls == 1 && !gB2.stopCalls);
    b.directBoot = true; b.shownSlot = -1;
    b.runProductionStopRevoke();
    assert(gB2.stopCalls == 1 && !b.hasPendingStop());
    std::puts("PASS null-stop retirement owns its claim through teardown and replacement");
}

static void testRawFlipDuringRetirement() {
    Display a, b;
    resetEnv(a, false);
    gOps.stop = [](void *ctx) { blockCallback(); bkStop(ctx); };
    assert(native_dpu_register_backend(&gOps) == 0);
    assert(a.ensureBackendStarted() == Display::BackendStartStatus::Active);
    a.releasePrimarySingleton();
    assert(b.tryClaimPrimarySingleton());
    b.displayAwakeConfirmed = true;
    assert(b.flip(Display::kBootIova, Display::kBootStride, nullptr, nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Busy);
    assert(enqueuePendingBackendStop(&gOps, a.backendStartedGen, a.backendActivationSeq) == EnqueueStopStatus::Enqueued);
    assert(b.flip(Display::kBootIova, Display::kBootStride, nullptr, nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Busy);
    entered = false; resumeCallback = false;
    // Without a readiness probe, unregister returns cleanup to the provider.
    // Pause that build at the same Draining claim, before the readiness test.
    if (!&sheng_display_standby_mmio_ready) afterStopClaim = blockCallback;
    std::thread retire([] { native_dpu_unregister_backend(&gOps); });
    waitUntil(entered);
    assert(!native_dpu_active_backend() && hasPendingBackendStopFor(&gOps));
    b.runProductionStartDirectInit();
    assert(!b.backendActive && !b.backendStartDeferred);
    b.shownSlot = -1;
    b.directSlots[1].iova = 0x20000000;
    b.directSlots[1].physical = b.directSlots[1].anchorPhysical = 0x56000000;
    assert(b.flip(Display::kBootIova, Display::kBootStride, nullptr, nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Busy);
    assert(b.flip(0x20000000, 400, &b.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Busy);
    assert(b.lastFlipContended && !gPendingSubmitSlotMask && !native_dpu_scanout_busy(0x56000000));
    for (auto vig : Display::kVig)
        assert(!b.regs[(vig + 0x14) / 4] && !b.regs[(vig + 0x24) / 4]);
    assert(!b.regs[Display::kCtlFlush / 4]);
    resumeCallback = true;
    retire.join();
    afterStopClaim = nullptr;
    if (&sheng_display_standby_mmio_ready) assert(gB.stopCalls == 1);
    OriginalLegacySwapRequest r; setupSwap(r, &gSurf);
    b.queue = {&r}; b.validate(&r);
    assert(b.gpuWrote(&r, &b.directSlots[1], nullptr));
    assert(gRoutingDetached && !gB.presentCalls);
    b.directBoot = true;
    assert(!b.bootScanoutCurrent());
    assert(b.flip(0x20000000, 400, &b.directSlots[1], &r, Display::BootCaller::None, 0ull, 0ull) != Display::FlipOutcome::Submitted);
    assert(!b.regs[Display::kCtlFlush / 4] && !b.latchUsedBackend);
    for (auto vig : Display::kVig)
        assert(!b.regs[(vig + 0x14) / 4] && !b.regs[(vig + 0x24) / 4]);
    std::puts("PASS R2-M3 idle backend retirement detaches firmware routing and blocks raw slots and GOP");
}

static void testDirectProducerReplacement() {
    for (bool copy : {false, true}) {
        Display d;
        resetEnv(d);
        uint64_t pages[8192] = {};
        d.directPages = pages;
        legacyHook = nullptr;
        assert(!surfHook && !bothHook && !detailHook && !legacyHook);
        assert(d.directOn && d.backendActive && !d.backendStartDeferred);
        d.directBoot = true; d.shownSlot = -1;
        OriginalLegacySwapRequest r; setupSwap(r, &gSurf, 601, !copy);
        d.queue = {&r}; d.validate(&r);
        gIssued = 12; gRetired = 11;
        d.kickSwapQueue();
        assert(gB.fenceQueryCalls == 1 && d.fenceCaptured && d.fenceTarget == 12);
        assert(gLastFence.first == gMem.physical);
        const auto oldMap = gLastFence.mappingSerial;
        const auto oldGen = d.backendStartedGen;
        gB2.started = false;
        if (copy) {
            // Leave A draining through one retry with B already visible.
            entered = false; resumeCallback = false;
            afterStopClaim = blockCallback;
            std::thread replace([] { assert(native_dpu_register_backend(&gOps2) == 0); });
            waitUntil(entered);
            assert(!d.backendStartDeferred && native_dpu_active_backend() == &gOps2);
            d.fenceTick();
            assert(!gB2.startCalls && !gB2.fenceQueryCalls && !gCopyCalls);
            assert(d.fenceFor == &r && d.fenceTimer->lastUs == 500);
            resumeCallback = true;
            replace.join();
            afterStopClaim = nullptr;
            drainHostThreadCalls();
        } else {
            assert(native_dpu_register_backend(&gOps2) == 0);
            assert(!d.backendStartDeferred);
        }
        assert(oldGen != loadActiveDpuBackend().gen);
        gIssued = 22; gRetired = 12;
        d.fenceTick();
        assert(gB2.startCalls == 1 && gB2.started && d.backendStartedGen != oldGen);
        assert(d.fenceUsedBackend && d.fenceBackendGen == d.backendStartedGen);
        assert(gB2.fenceQueryCalls == 1 && d.fenceCaptured && d.fenceTarget == 22);
        assert(gLastFence.first == gMem.physical);
        if (!copy) assert(oldMap && gLastFence.mappingSerial > oldMap && mappedSlots.size() == 1);
        assert(!gB2.presentCalls && !gCopyCalls && gCompleted.empty());
        gRetired = 22;
        d.fenceTick();
        if (copy) {
            assert(gB2.presentCalls == 1 && d.backendBootConfirmPending && !gCopyCalls);
            gB2.latched = true;
            d.latchTick();
            assert(gCopyCalls == 1 && d.bootScanoutCurrent());
        } else {
            assert(d.latchRequest == &r && d.latchUsedBackend && gB2.presentCalls == 1);
            gB2.latched = true;
            d.latchTick();
            gMem.complete(); gMem.release(); gSurf.release();
        }
        assert(gB2.startCalls == 1 && gB.fenceQueryCalls == 1 && !d.fenceFor);
        assert(gCompleted.size() == 1 && gCompleted.front() == &r);
    }
    std::puts("PASS direct mode starts the replacement fence provider and waits for its own target");
}

// Model startDirect's initial boot state. All instances share the same VIG,
// CTL and SMMU window, but have separate work loops and descriptor caches.
static void startDisplay(Display &d, uint64_t *pages, volatile uint32_t *mdp) {
    d.shownSlot = -1; d.directBoot = true; d.producerReady = true;
    d.primarySingletonClaimed = false; d.lifecycleState = Display::kLifeIdle;
    d.directPages = pages; d.mdp = mdp; d.bootMapping = &gBootMem.mapObj;
    // Sequential handoff in legacy single-process multi-instance unit tests:
    __atomic_store_n(&gBlankIntentOwner, 0ull, __ATOMIC_RELEASE);
    assert(d.tryClaimPrimarySingleton());
    d.lifecycleState = Display::kLifeActive;
    d.runProductionStartDirectInit();
}

static void testFenceOnlyProvider(bool scaled) {
    Display d;
    resetEnv(d, false);
    legacyHook = nullptr;
    uint64_t pages[8192] = {};
    startDisplay(d, pages, d.regs);
    NativeDpuBackendOps producer = {};
    producer.abiVersion = native_dpu::kBackendAbiVersion;
    producer.structSize = sizeof(producer);
    producer.context = &gB;
    producer.querySurfaceFences = bkQueryFences;
    assert(native_dpu_register_backend(&producer) == 0);
    OriginalLegacySwapRequest r; setupSwap(r, &gSurf, 801, !scaled);
    d.queue = {&r}; d.validate(&r);
    gIssued = 10; gRetired = 9;
    d.kickSwapQueue();
    assert(gB.fenceQueryCalls == 1 && d.fenceCaptured && d.fenceTarget == 10);
    assert(!d.backendActive && gActivation.state == ActivationState::Empty);
    assert(gLastFence.first == gMem.physical && bool(gLastFence.iova) == !scaled);
    const auto firstGen = d.fenceBackendGen;
    native_dpu_unregister_backend(&producer);
    gRetired = 10; d.fenceTick();
    assert(d.fenceFor == &r && !d.latchRequest && !gCopyCalls && gCompleted.empty());
    producer.context = &gB2;
    assert(native_dpu_register_backend(&producer) == 0);
    gIssued = 20; d.fenceTick();
    assert(gB2.fenceQueryCalls == 1 && d.fenceTarget == 20 && d.fenceBackendGen != firstGen);
    assert(!d.latchRequest && !gCopyCalls && gCompleted.empty());
    gRetired = 20; d.fenceTick();
    assert(!d.backendActive && !d.backendOwned && gActivation.state == ActivationState::Empty);
    if (scaled) {
        assert(gCopyCalls == 1);
    } else {
        assert(d.latchRequest == &r && !d.latchUsedBackend && d.regs[Display::kCtlFlush / 4] == 3);
        d.regs[Display::kCtlFlush / 4] = 0; d.latchTick();
        gMem.complete(); gMem.release(); gSurf.release();
    }
    assert(gCompleted.size() == 1 && gCompletedTimes[0]);
    native_dpu_unregister_backend(&producer);
    std::puts(scaled ? "PASS scaled copy with query-only generations" : "PASS raw scanout with query-only generations");
}

static void testProducerRetirement(bool inQuery) {
    Display d;
    resetEnv(d, false);
    legacyHook = nullptr;
    uint64_t pages[8192] = {};
    startDisplay(d, pages, d.regs);
    NativeDpuBackendOps producer = {};
    producer.abiVersion = native_dpu::kBackendAbiVersion;
    producer.structSize = sizeof(producer);
    producer.context = &gB;
    producer.querySurfaceFences = bkQueryFences;
    auto replacement = producer;
    replacement.context = &gB2;
    if (inQuery) {
        producer.querySurfaceFences = [](void *ctx, const native_dpu::SurfaceKey *keys, uint32_t count,
                                         uint32_t *issued, uint32_t *retired, uint32_t *status) {
            const bool result = bkQueryFences(ctx, keys, count, issued, retired, status);
            blockCallback();
            return result;
        };
    } else {
        beforeFlip = blockCallback;
    }
    assert(native_dpu_register_backend(&producer) == 0);
    OriginalLegacySwapRequest r; setupSwap(r, &gSurf, 813);
    d.queue = {&r}; d.validate(&r);
    entered = false; resumeCallback = false;
    std::thread submit([&] { d.kickSwapQueue(); });
    waitUntil(entered);
    std::thread replace([&] { assert(native_dpu_register_backend(&replacement) == 0); });
    while (native_dpu_active_backend() != &replacement) std::this_thread::yield();
    resumeCallback = true;
    submit.join(); replace.join();
    beforeFlip = nullptr;
    assert(gB.fenceQueryCalls == 1 && !d.latchRequest && !d.regs[Display::kCtlFlush / 4]);
    assert(inQuery ? d.fenceFor == &r : d.backendFlipDeferred);
    gIssued = 42;
    if (inQuery) d.fenceTick(); else d.latchTick();
    assert(d.fenceFor == &r && d.fenceTarget == 42 && gB2.fenceQueryCalls == 1 && !d.latchRequest);
    gRetired = 42; d.fenceTick();
    assert(d.latchRequest == &r && !d.backendOwned && d.regs[Display::kCtlFlush / 4] == 3);
    d.regs[Display::kCtlFlush / 4] = 0; d.latchTick();
    assert(gCompleted.size() == 1 && gCompletedTimes[0]);
    native_dpu_unregister_backend(&replacement);
    gMem.complete(); gMem.release(); gSurf.release();
    std::puts(inQuery ? "PASS producer retirement inside query" : "PASS producer retirement before raw MMIO");
}

static void testRetirementDuringValidation(bool detaches) {
    Display d;
    resetEnv(d, false);
    if (!detaches) gOps.stop = nullptr;
    gOps.canScanout = [](void *, const native_dpu::LayerDesc *, uint32_t) {
        blockCallback(); return true;
    };
    assert(native_dpu_register_backend(&gOps) == 0);
    uint64_t pages[8192] = {};
    startDisplay(d, pages, d.regs);
    OriginalLegacySwapRequest r; setupSwap(r, &gSurf, 802);
    d.queue = {&r}; d.validate(&r);
    entered = false; resumeCallback = false;
    std::thread submit([&] { d.kickSwapQueue(); });
    waitUntil(entered);
    std::thread remove([] { native_dpu_unregister_backend(&gOps); });
    while (native_dpu_active_backend()) std::this_thread::yield();
    resumeCallback = true;
    submit.join(); remove.join();
    assert(d.backendFlipDeferred && d.lastFlipContended && !d.backendOwned && !gB.presentCalls);
    assert(!gPendingSubmitSlotMask && gActivation.state == ActivationState::Empty);
    gNow += 500000; d.latchTick();
    assert(gRoutingDetached == detaches);
    if (detaches) {
        assert(!d.latchRequest && !d.regs[Display::kCtlFlush / 4]);
        gNow += 50000000; d.latchTick();
        assert(gCompleted.size() == 1 && !gCompletedTimes[0]);
    } else {
        assert(d.latchRequest == &r && !d.latchUsedBackend && d.regs[Display::kCtlFlush / 4] == 3);
        d.regs[Display::kCtlFlush / 4] = 0; d.latchTick();
        assert(gCompleted.size() == 1 && gCompletedTimes[0] && !d.backendOwned);
    }
    gMem.complete(); gMem.release(); gSurf.release();
    std::puts(detaches ? "PASS R2-M3 stop during canScanout blocks detached routing" :
                         "PASS retirement without stop during canScanout leaves raw submission available");
}

static void testRoutingAfterStop(bool blank) {
    Display d;
    resetEnv(d, true, false);
    uint64_t pages[8192] = {};
    startDisplay(d, pages, d.regs);
    OriginalLegacySwapRequest first, copy, next;
    setupSwap(first, &gSurf, 803);
    d.queue = {&first}; d.validate(&first); d.kickSwapQueue();
    gB.latched = true; d.latchTick();
    assert(d.shownSlot >= 0 && gB.presentCalls == 1);
    setupSwap(copy, &gSurf, 804, false);
    d.queue = {&copy}; d.validate(&copy); d.kickSwapQueue();
    gB.latched = true; d.latchTick();
    assert(d.directBoot && gB.presentCalls == 2 && gCopyCalls == 1 && ctlFetchPipeActive == kVigFetchMask);
    native_dpu_unregister_backend(&gOps);
    // Without the readiness hook the retiring provider owns the cleanup.
    if (!&sheng_display_standby_mmio_ready) bkStop(&gB);
    assert(gB.stopCalls == 1 && !ctlFetchPipeActive);
    auto *replacement = blank ? &gOps2 : &gOps;
    auto &backend = blank ? gB2 : gB;
    const unsigned starts = backend.startCalls, presents = backend.presentCalls;
    assert(native_dpu_register_backend(replacement) == 0);
    setupSwap(next, blank ? nullptr : &gSurf, 805, false);
    d.queue = {&next}; d.validate(&next, blank); d.kickSwapQueue();
    assert(backend.startCalls == starts + 1 && backend.presentCalls == presents + 1);
    assert(ctlFetchPipeActive == kVigFetchMask && d.backendBootConfirmPending);
    assert(gCompleted.size() == 2 && gCopyCalls == 1);
    backend.latched = true; d.latchTick();
    assert(gCompleted.size() == 3 && gCompletedTimes.back() && d.bootScanoutCurrent());
    assert(blank ? d.bootPreFilledBlack : gCopyCalls == 2);
    gMem.complete(); gMem.release(); gSurf.release();
    std::puts(blank ? "PASS blank restores routing with replacement provider" : "PASS scaled copy restores routing after restart");
}

static void testCopyOnlyAfterProgrammedStop() {
    Display direct, copy{};
    resetEnv(direct);
    assert(direct.directToBoot(nullptr, Display::BootCaller::None, 0ull) == Display::BootTransition::Deferred);
    gB.latched = true; direct.latchTick();
    assert(direct.bootScanoutCurrent() && gB.routed && ctlFetchPipeActive == kVigFetchMask);
    native_dpu_unregister_backend(&gOps);
    if (!&sheng_display_standby_mmio_ready) bkStop(&gB);
    assert(gB.stopCalls == 1 && gRoutingDetached && !ctlFetchPipeActive);

    copy.directOn = false; copy.directBoot = true; copy.shownSlot = -1;
    copy.mdp = nullptr; copy.latchTimer = nullptr; copy.bootMapping = direct.bootMapping;
    copy.producerReady = true;
    direct.releasePrimarySingleton(); direct.lifecycleState = Display::kLifeStopped;
    assert(copy.tryClaimPrimarySingleton()); copy.lifecycleState = Display::kLifeActive;
    const bool current = copy.bootScanoutCurrent();
    OriginalLegacySwapRequest r, next;
    setupSwap(r, &gSurf, 816);
    copy.queue = {&r}; copy.validate(&r); copy.kickSwapQueue();
    assert(!current && !gFillCalls && !gCopyCalls && !gGpuOfferCalls && !ctlFetchPipeActive);
    assert(gCompleted.size() == 1 && gCompleted[0] == &r && !gCompletedTimes[0]);
    assert(!gRelbufNotifyCalls && !gSwapInfoDispatchCalls && !copy.transferred && !gBootWriter);

    // Copy-only displays cannot program the pipes. Wait for a real boot latch.
    assert(native_dpu_register_backend(&gOps2) == 0);
    copy.releasePrimarySingleton(); copy.lifecycleState = Display::kLifeStopped;
    assert(direct.tryClaimPrimarySingleton()); direct.lifecycleState = Display::kLifeActive;
    direct.refreshFrameBackend();
    assert(direct.directToBoot(nullptr, Display::BootCaller::None, 0ull) == Display::BootTransition::Deferred);
    assert(ctlFetchPipeActive == kVigFetchMask && !copy.bootScanoutCurrent());
    gB2.latched = true; direct.latchTick();
    assert(copy.bootScanoutCurrent());
    direct.releasePrimarySingleton(); direct.lifecycleState = Display::kLifeStopped;
    assert(copy.tryClaimPrimarySingleton()); copy.lifecycleState = Display::kLifeActive;
    setupSwap(next, &gSurf, 817);
    copy.queue = {&next}; copy.validate(&next); copy.kickSwapQueue();
    assert(gCopyCalls == 1 && gCompleted.size() == 2 && gCompletedTimes.back());
    assert(!copy.backendActive && gB2.startCalls == 1 && gB2.presentCalls == 1);
    native_dpu_unregister_backend(&gOps2);
    std::puts("PASS copy-only rejects detached routing until a confirmed boot presentation");
}

static void handoffSingleton(Display &from, Display &to) {
    if (to.isBlankIntentAuthorized()) return;
    from.releasePrimarySingleton();
    from.lifecycleState = Display::kLifeStopped;
    to.primarySingletonClaimed = false;
    if (to.lifecycleState != Display::kLifeIdle && to.lifecycleState != Display::kLifeStopped)
        to.lifecycleState = Display::kLifeStopped;
    assert(to.tryClaimPrimarySingleton());
    to.lifecycleState = Display::kLifeActive;
}

static void initCopyOnly(Display &d) {
    d.directOn = false; d.directBoot = true; d.shownSlot = -1;
    d.displayAwakeConfirmed = true; d.bootMapping = &gBootMem.mapObj;
    d.mdp = nullptr; d.producerReady = true;
}

static void testRejectedCopyPreservesBootState(bool prefill) {
    Display a, b{};
    resetEnv(a, prefill, false);
    uint64_t pages[8192] = {};
    startDisplay(a, pages, a.regs);
    OriginalLegacySwapRequest first, next, rejected;
    setupSwap(first, &gSurf, 824);
    a.queue = {&first}; a.validate(&first); a.kickSwapQueue();
    if (prefill) {
        // Time out the pending slot so the backend still refuses the boot flip.
        assert(gB.unlatched);
        gNow += 500000001ull; a.latchTick();
        assert(gCompleted.size() == 1 && !gCompletedTimes[0] && !a.latchRequest);
        setupSwap(next, &gSurf, 825, false);
        a.queue = {&next}; a.validate(&next); a.kickSwapQueue();
        assert(a.backendFlipDeferred && a.backendFlipBoot && a.bootPreFilledBlack && gFillCalls == 1);
    } else {
        a.regs[Display::kCtlFlush / 4] = 0; a.latchTick();
        assert(a.shownSlot >= 0 && a.ownsDirectSubmission());
        a.snapshotLocked();
        assert(gMem.reads == 50);
    }
    initCopyOnly(b);
    handoffSingleton(a, b);
    setupSwap(rejected, &gSurf, 826, false);
    b.queue = {&rejected}; b.validate(&rejected); b.kickSwapQueue();
    assert(gCompleted.size() == 2 && gCompleted.back() == &rejected && !gCompletedTimes.back());
    assert(!gBootWriter && !gCopyCalls && gFillCalls == unsigned(prefill));
    if (prefill) {
        assert(gBootContentOwner == a.displayId);
        handoffSingleton(b, a);
        gB.unlatched = false; gNow += 500000; a.latchTick();
        gB.latched = true; gNow += 500000; a.latchTick();
        assert(gCompleted.back() == &next && gCompletedTimes.back() && gCopyCalls == 1 && gFillCalls == 1);
        native_dpu_unregister_backend(&gOps);
    } else {
        handoffSingleton(b, a);
        a.snapshotLocked();
        assert(gMem.reads == 100 && gLastBootWriteSubmission != a.slotSubmission);
    }
    gMem.complete(); gMem.release(); gSurf.release();
    std::puts(prefill ? "PASS rejected copy preserves deferred prefill" : "PASS rejected copy preserves snapshot eligibility");
}

static void testDetachDuringCopy(bool direct) {
    Display owner, other{};
    resetEnv(owner);
    assert(owner.directToBoot(nullptr, Display::BootCaller::None, 0ull) == Display::BootTransition::Deferred);
    gB.latched = true; owner.latchTick();
    assert(owner.bootScanoutCurrent() && gB.routed && ctlFetchPipeActive == kVigFetchMask);
    initCopyOnly(other); other.latchTimer = nullptr;
    if (!direct) handoffSingleton(owner, other);
    Display &writer = direct ? owner : other;
    OriginalLegacySwapRequest r; setupSwap(r, &gSurf, 820, false);
    writer.queue = {&r}; writer.validate(&r);
    (direct ? gMem.onMap : gMem.onPrepare) = [&] {
        assert(gBootWriter == writer.displayId && writer.bootScanoutCurrent());
        if (direct) assert(gB.fenceQueryCalls == 1);
        native_dpu_unregister_backend(&gOps);
        if (!&sheng_display_standby_mmio_ready) bkStop(&gB);
    };
    writer.kickSwapQueue();
    gMem.onPrepare = gMem.onMap = {};
    assert(gB.stopCalls == 1 && gRoutingDetached && !ctlFetchPipeActive);
    assert(!gCopyCalls && !gMem.reads && !gMem.wires && gMem.mapObj.refs == 1);
    assert(gCompleted.size() == 1 && gCompleted[0] == &r && !gCompletedTimes[0]);
    assert(!gRelbufNotifyCalls && !gSwapInfoDispatchCalls && !writer.transferred && !gBootWriter);
    native_dpu_unregister_backend(&gOps);
    std::puts(direct ? "PASS direct unregister during mapping rejects detached copy" :
                       "PASS copy-only teardown during preparation rejects detached copy");
}

static void testScaledProviderDuringMap(bool duringFlush) {
    Display d;
    resetEnv(d, false);
    legacyHook = nullptr; gOps.start = gOps2.start = nullptr;
    assert(native_dpu_register_backend(&gOps) == 0);
    uint64_t pages[8192] = {};
    startDisplay(d, pages, d.regs);
    OriginalLegacySwapRequest r; setupSwap(r, &gSurf, 821, false);
    d.queue = {&r}; d.validate(&r);
    (duringFlush ? onFlush : gMem.onMap) = [&] {
        assert(gB.fenceQueryCalls == 1 && gIssued == gRetired && !gCopyCalls);
        assert(gBootWriter == d.displayId && d.fenceBackendGen == gDpuBackendGen);
        gIssued = 12; gRetired = 11;
        assert(native_dpu_register_backend(&gOps2) == 0);
    };
    d.kickSwapQueue();
    onFlush = gMem.onMap = {};
    if (duringFlush) {
        assert(d.pendingQueueKick && !gCopyCalls && !gMem.reads && !gBootWriter && gCompleted.empty());
        assert(gMem.mapObj.refs == 1);
        d.latchTick();
    }
    assert(gB2.fenceQueryCalls == 1 && d.fenceFor == &r && d.fenceTarget == 12);
    assert(d.fenceUsedBackend && d.fenceBackendGen == gDpuBackendGen && gLastFence.first == gMem.physical);
    assert(gFlushCalls == unsigned(duringFlush) && !gCopyCalls && !gMem.reads && gCompleted.empty() && !gBootWriter);
    assert(!gMem.wires && gMem.mapObj.refs == 1 && d.transferred && d.fenceTimer->lastUs == 200);
    gRetired = 12; d.fenceTick();
    assert(gFlushCalls == 1 + unsigned(duringFlush) && gCopyCalls == 1 && gCompleted.size() == 1 && gCompletedTimes[0]);
    assert(!d.fenceFor && !gBootWriter && !gMem.wires && gMem.mapObj.refs == 1);
    native_dpu_unregister_backend(&gOps2);
    std::puts(duringFlush ? "PASS scaled copy retries producer change during cache flush" :
                            "PASS scaled mapping rechecks replacement producer before CPU access");
}

static void testRawFirstProviderAtWake() {
    Display d;
    resetEnv(d, false);
    legacyHook = nullptr;
    uint64_t pages[8192] = {};
    startDisplay(d, pages, d.regs);
    assert(!gBackendFenceRequired && !surfHook && !bothHook && !detailHook && !legacyHook);
    d.phase1 = true;
    d.displayAwakeConfirmed = false;
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gWakeSetsMmioReady = true;
    gOps.start = nullptr;
    duringWake = [] {
        assert(!native_dpu_active_backend() && !gB.fenceQueryCalls);
        gIssued = 8; gRetired = 7;
        assert(native_dpu_register_backend(&gOps) == 0);
    };
    OriginalLegacySwapRequest r; setupSwap(r, &gSurf, 818);
    d.queue = {&r}; d.validate(&r); d.kickSwapQueue();
    auto &flush = d.regs[Display::kCtlFlush / 4];
    assert(!duringWake && gBackendFenceRequired && !flush && !d.latchRequest && !gScanoutSubmission);
    assert(d.backendFlipDeferred && d.lastFlipContended && !d.backendOwned && gCompleted.empty());
    assert(!gMem.reads);
    for (auto vig : Display::kVig)
        assert(!d.regs[(vig + 0x14) / 4] && !d.regs[(vig + 0x24) / 4]);
    d.latchTick();
    assert(gB.fenceQueryCalls == 1 && d.fenceFor == &r && d.fenceTarget == 8);
    assert(gLastFence.first == gMem.physical && gLastFence.iova && !flush && !d.latchRequest);
    gRetired = 8; d.fenceTick();
    assert(flush == 3 && d.latchRequest == &r && !d.latchUsedBackend && gCompleted.empty());
    flush = 0; d.latchTick();
    assert(gCompleted.size() == 1 && gCompletedTimes[0] && !gB.startCalls);
    native_dpu_unregister_backend(&gOps);
    gMem.complete(); gMem.release(); gSurf.release();
    std::puts("PASS first producer at wake blocks raw MMIO until fence 8 retires");
}

static void testScaledProviderAtWake(bool queryOnly) {
    Display d;
    resetEnv(d, false);
    legacyHook = nullptr;
    if (queryOnly) gOps.start = gOps2.start = nullptr;
    assert(native_dpu_register_backend(&gOps) == 0);
    uint64_t pages[8192] = {};
    startDisplay(d, pages, d.regs);
    d.displayAwakeConfirmed = false;
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gWakeSetsMmioReady = true;
    duringWake = [] {
        assert(gB.fenceQueryCalls == 1 && gIssued == gRetired && !gCopyCalls);
        gIssued = 12; gRetired = 11;
        assert(native_dpu_register_backend(&gOps2) == 0);
    };
    OriginalLegacySwapRequest r; setupSwap(r, &gSurf, 819, false);
    d.queue = {&r}; d.validate(&r); d.kickSwapQueue();
    if (!queryOnly) {
        assert(gRoutingDetached && d.pendingQueueKick && !gB2.presentCalls && !gCopyCalls);
        d.latchTick();
    }
    assert(!duringWake && gB.fenceQueryCalls == 1 && gB2.fenceQueryCalls == 1);
    assert(d.fenceFor == &r && d.fenceTarget == 12 && gLastFence.first == gMem.physical && !gLastFence.iova);
    assert(d.fenceUsedBackend && d.fenceBackendGen == gDpuBackendGen);
    assert(!gCopyCalls && !gMem.reads && gCompleted.empty() && !gBootWriter);
    assert(!gRelbufNotifyCalls && !gSwapInfoDispatchCalls);
    gRetired = 12; d.fenceTick();
    if (!queryOnly) {
        assert(d.backendBootConfirmPending && d.bootPreFilledBlack && !gCopyCalls);
        gB2.latched = true; d.latchTick();
    }
    assert(gCopyCalls == 1 && gCompleted.size() == 1 && gCompletedTimes[0]);
    assert(!d.fenceFor && gB2.presentCalls == unsigned(!queryOnly) && gB2.startCalls == unsigned(!queryOnly));
    native_dpu_unregister_backend(&gOps2);
    std::puts(queryOnly ? "PASS scaled wake rechecks query-only replacement" : "PASS scaled wake rechecks started replacement");
}

static void testNonOwnerTeardown(bool previouslyShown, bool delayed = false) {
    Display a, b;
    resetEnv(a, false);
    uint64_t pages[8192] = {};
    startDisplay(a, pages, a.regs);
    OriginalLegacySwapRequest first, next;
    auto &flush = a.regs[Display::kCtlFlush / 4];
    if (previouslyShown) {
        setupSwap(first, &gSurf, 806);
        a.queue = {&first}; a.validate(&first); a.kickSwapQueue();
        if (!delayed) {
            flush = 0; a.latchTick();
            assert(a.shownSlot == 3);
        }
    }
    OSObject surface; IOMemoryDescriptor memory;
    memory.physical = 0x68000000;
    gSurfaceDesc = &memory;
    startDisplay(b, pages, a.regs);
    setupSwap(next, &surface, 807);
    b.queue = {&next}; b.validate(&next); b.kickSwapQueue();
    flush = 0; b.latchTick();
    assert(b.shownSlot >= 0 && native_dpu_scanout_busy(memory.physical));
    const auto current = b.slotSubmission;
    if (delayed) {
        a.latchTick();
        assert(!a.latchRequest && gCompleted.back() == &first && !gCompletedTimes.back());
        a.panelPowerOff = true;
    }
    a.runProductionStopRevoke();
    assert(!flush && gScanoutSubmission == current);
    assert(!gRetiringSlotMask);
    for (auto vig : Display::kVig) assert(a.regs[(vig + 0x14) / 4] == b.directSlots[b.shownSlot].iova);
    assert(native_dpu_scanout_busy(memory.physical) && !native_dpu_scanout_busy(gMem.physical));
    assert(gScanoutSlots[b.shownSlot] == memory.physical);
    memory.complete(); memory.release(); surface.release();
    if (previouslyShown) { gMem.complete(); gMem.release(); gSurf.release(); }
    std::puts(previouslyShown ? "PASS superseded display teardown preserves scanout" : "PASS idle teardown preserves scanout");
}

static void testStagedHandoff(bool cancel) {
    Display a, b;
    resetEnv(a, false);
    uint64_t pages[8192] = {};
    startDisplay(a, pages, a.regs);
    a.gopDirectPipeline = true;
    OriginalLegacySwapRequest first, staged, blank;
    setupSwap(first, &gSurf, 808);
    a.queue = {&first}; a.validate(&first); a.kickSwapQueue();
    OSObject surface; IOMemoryDescriptor memory;
    memory.physical = 0x6a000000;
    gSurfaceDesc = &memory;
    setupSwap(staged, &surface, 809);
    a.queue.push_back(&staged); a.validate(&staged); a.kickSwapQueue();
    assert(a.latchRequest == &first && a.stagedReady && a.stagedSlot == 2);
    assert(native_dpu_scanout_busy(memory.physical));
    startDisplay(b, pages, a.regs);
    setupSwap(blank, nullptr, 810);
    b.queue = {&blank}; b.validate(&blank, true); b.kickSwapQueue();
    assert(b.backendBootConfirmPending);
    auto &flush = a.regs[Display::kCtlFlush / 4];
    flush = 0; b.latchTick();
    assert(b.directBoot && gCompleted.size() == 1 && gCompleted[0] == &blank);
    assert(native_dpu_scanout_busy(memory.physical) && !native_dpu_scanout_busy(gMem.physical));
    assert(!mapScanoutSlot(b.displayId, 2, pages, 1));
    handoffSingleton(b, a);
    assert(!a.displayMmioReady());
    assert(a.waitDisplayAwake() == Display::WakeStatus::Ready);
    const auto queries = a.gpuWroteCalls;
    gIssued = 35; gRetired = 34;
    a.latchTick();
    assert(gCompleted.size() == 2 && gCompleted[1] == &first && !gCompletedTimes[1]);
    assert(a.gpuWroteCalls > queries && a.fenceFor == &staged && a.fenceTarget == 35 && !flush);
    assert(native_dpu_scanout_busy(memory.physical) && !native_dpu_scanout_busy(gMem.physical));
    if (cancel) {
        a.cancelSwapsAfterTimeout();
        a.panelPowerOff = true; a.runProductionStopRevoke();
        assert(!gRetiringSlotMask && !native_dpu_scanout_busy(memory.physical) && !native_dpu_scanout_busy(gMem.physical));
    } else {
        gRetired = 35; a.fenceTick();
        assert(flush == 3 && a.latchRequest == &staged && native_dpu_scanout_busy(memory.physical));
        flush = 0; a.latchTick();
        assert(gCompleted.size() == 3 && gCompletedTimes.back() && a.shownSlot == 2);
    }
    memory.complete(); memory.release(); surface.release();
    gMem.complete(); gMem.release(); gSurf.release();
    std::puts(cancel ? "PASS staged handoff cancellation releases only obsolete keys" : "PASS staged handoff preserves mapping and refreshes producer target");
}

static void testSnapshotHandoff(bool blank) {
    Display a, b;
    resetEnv(a, false);
    uint64_t pages[8192] = {};
    startDisplay(a, pages, a.regs);
    OriginalLegacySwapRequest first, next;
    setupSwap(first, &gSurf, 811);
    a.queue = {&first}; a.validate(&first); a.kickSwapQueue();
    auto &flush = a.regs[Display::kCtlFlush / 4];
    flush = 0; a.latchTick();
    assert(a.shownSlot == 3);
    gMem.afterFirstRow = [&] {
        assert(a.snapshotPin.active() && native_dpu_scanout_busy(gMem.physical));
        startDisplay(b, pages, a.regs);
        setupSwap(next, blank ? nullptr : &gSurf, 812, false);
        b.queue = {&next}; b.validate(&next, blank); b.kickSwapQueue();
        assert(!gFillCalls && !gCopyCalls && !flush && b.pendingQueueKick);
        assert(gCompleted.size() == 1 && b.timer.lastUs && !b.backendBootConfirmPending);
    };
    a.snapshotLocked();
    assert(gMem.reads == 50 && !a.snapshotPin.active());
    b.latchTick();
    assert(b.backendBootConfirmPending && flush == 3 && gFillCalls == 1);
    flush = 0; b.latchTick();
    assert(gCompleted.size() == 2 && gCompleted.back() == &next && gCompletedTimes.back());
    assert(blank ? b.bootPreFilledBlack : gCopyCalls == 1);
    a.snapshotLocked();
    assert(gMem.reads == 50);
    if (blank) {
        for (size_t i = 0; i < sizeof(gBootBuf); i += 4) {
            uint32_t pixel; std::memcpy(&pixel, gBootBuf + i, sizeof(pixel));
            assert(pixel == 0xff000000u);
        }
    }
    gMem.complete(); gMem.release(); gSurf.release();
    std::puts(blank ? "PASS snapshot handoff defers blank until the final row" : "PASS snapshot handoff defers scaled copy");
}

enum class CancelPoint { Offered, Mapping, Delivered, Completing };
static void testGpuOfferCancellation(CancelPoint point, bool stop) {
    Display a, b{};
    resetEnv(a, false);
    initCopyOnly(a); initCopyOnly(b);
    NativeGOPPresenter p;
    IOLock gate;
    p.gate = &gate; p.gpuMode = true; testPresenter = &p;
    gEarlyRetire = 0;
    NGPSwap swap = {};
    assert(p.waitSwap(&a, 1, &swap) == kIOReturnTimeout);
    OriginalLegacySwapRequest copy, blank;
    setupSwap(copy, &gSurf, 822);
    a.queue = {&copy}; a.validate(&copy); a.kickSwapQueue();
    assert(p.swap.offered && !p.swap.delivered && a.gpuRequest == &copy && !a.gpuRetired);
    assert(a.refs == 2 && p.refs == 2 && a.gpuPresenter == &p);
    const uint64_t sequence = p.swap.sequence;
    auto cancel = [&] {
        assert(gBootWriter == a.displayId);
        gNow += 5000000001ull;
        if (stop) a.runProductionStopRevoke(); else a.cancelSwapsAfterTimeout();
        a.queue.clear();
        assert(!a.gpuRequest && gCompleted.empty());
        handoffSingleton(a, b);
        setupSwap(blank, nullptr, 823);
        b.queue = {&blank}; b.validate(&blank, true); b.kickSwapQueue();
    };
    if (point == CancelPoint::Offered) {
        cancel();
    } else if (point == CancelPoint::Mapping) {
        gMem.onClientMap = cancel;
        assert(p.waitSwap(&a, 1, &swap) == kIOReturnTimeout && !swap.sequence);
        gMem.onClientMap = {};
    } else {
        assert(p.waitSwap(&a, 1, &swap) == kIOReturnSuccess && swap.sequence == sequence);
        assert(swap.address == reinterpret_cast<uint64_t>(gSrcBuf));
        auto cancelDelivered = [&] {
            cancel();
            assert(gBootWriter == a.displayId && !gFillCalls && b.pendingQueueKick);
            assert(p.completeSwap(sequence + 1, 0) == kIOReturnBadArgument && gBootWriter == a.displayId);
        };
        if (point == CancelPoint::Completing) beforeGpuCompletion = cancelDelivered;
        else cancelDelivered();
        if (stop) p.abandonSwap(); else assert(p.completeSwap(sequence, 0) == kIOReturnSuccess);
        beforeGpuCompletion = {};
        assert(!gBootWriter && gCompleted.empty());
        b.latchTick();
    }
    assert(!gBootWriter && gFillCalls == 1 && gCompleted.size() == 1);
    assert(gCompleted[0] == &blank && gCompletedTimes[0] && b.bootPreFilledBlack);
    assert(p.waitSwap(&a, 1, &swap) == kIOReturnTimeout);
    assert(!p.swap.offered && p.completeSwap(sequence, 0) == kIOReturnBadArgument);
    assert(a.refs == 1 && p.refs == 1 && !a.gpuPresenter);
    if (!stop) {
        // Reusing the same display and request address must not let the old
        // sequence acknowledge a new writer.
        handoffSingleton(b, a);
        a.queue = {&copy}; a.validate(&copy); a.kickSwapQueue();
        assert(p.waitSwap(&a, 1, &swap) == kIOReturnSuccess && swap.sequence != sequence);
        assert(p.completeSwap(sequence, 0) == kIOReturnBadArgument && gBootWriter == a.displayId);
        assert(p.completeSwap(swap.sequence, 0) == kIOReturnSuccess && !gBootWriter);
        assert(gCompleted.size() == 2 && gCompleted.back() == &copy && gCompletedTimes.back());
        assert(a.refs == 1 && p.refs == 1);
    }
    p.abandonSwap();
    assert(gMem.refs == 1 && gMem.mapObj.refs == 1);
    testPresenter = nullptr;
    std::printf("PASS GPU %s protects blank at handoff stage %u\n", stop ? "stop" : "cancel", unsigned(point));
}

// The Adreno entry point calls waitSwap directly. Only kIOReturnTimeout
// keeps that client polling. Use a second display to observe writer release.
struct GpuHandoff {
    Display a, b{};
    NativeGOPPresenter p;
    IOLock gate;
    OriginalLegacySwapRequest copy, blank;
    NGPSwap frame = {};
    GpuHandoff() {
        resetEnv(a, false);
        initCopyOnly(a); initCopyOnly(b);
        p.gate = &gate; p.gpuMode = true; testPresenter = &p;
        lastGpuStatus = kIOReturnSuccess;
        setupSwap(copy, &gSurf, 826);
        setupSwap(blank, nullptr, 827);
    }
    void offer() {
        handoffSingleton(b, a);
        a.queue = {&copy}; a.validate(&copy); a.kickSwapQueue();
        assert(a.gpuRetired && a.gpuRequest == &copy && p.swap.offered && !p.swap.delivered);
        assert(gBootWriter == a.displayId && a.refs == 2 && p.refs == 2);
    }
    void blockBlank() {
        handoffSingleton(a, b);
        b.queue = {&blank}; b.validate(&blank, true); b.kickSwapQueue();
        assert(!gFillCalls && b.pendingQueueKick && gBootWriter == a.displayId);
    }
    void checkReleased() {
        assert(!gBootWriter && !p.swap.offered && !a.gpuRequest && !a.gpuPresenter);
        assert(a.refs == 1 && p.refs == 1);
        const auto retired = gCompleted.size();
        b.latchTick();
        assert(gFillCalls == 1 && !b.pendingQueueKick && gCompleted.size() == retired + 1);
        assert(gCompleted.back() == &blank && gCompletedTimes.back());
    }
    ~GpuHandoff() {
        p.abandonSwap();
        assert(gMem.refs == 1 && gMem.mapObj.refs == 1 && taskRefs.empty());
        testPresenter = nullptr;
    }
};

static void testGpuDesktopCommit() {
    // A reserved slot is not delivery. Verify the display and the ML
    // validation snapshot, including the early-retired mapping-failure path.
    for (bool early : {false, true}) {
        GpuHandoff h;
        auto &d = h.a;
        assert(h.p.waitSwap(&d, 1, &h.frame) == kIOReturnTimeout);
        gEarlyRetire = early;
        d.queue = {&h.copy};
        assert(d.validate(&h.copy));
        d.kickSwapQueue();
        assert(d.gpuRetired == early && d.gopHasCopiedDesktop && !d.gpuDelivered);
        Display::MultiLayerState layers{};
        layers.gopHasCopiedDesktop = d.gopHasCopiedDesktop;
        d.ml = &layers;
        d.cancelSwapsAfterTimeout();
        assert(!d.gopHasCopiedDesktop && !layers.gopHasCopiedDesktop && !gBootWriter);
        assert(gCompleted.size() == unsigned(early));
        d.ml = nullptr;
    }
    for (bool delivered : {false, true}) {
        GpuHandoff h;
        auto &d = h.a;
        assert(h.p.waitSwap(&d, 1, &h.frame) == kIOReturnTimeout);
        h.offer();
        gMem.failClientMap = !delivered;
        const auto result = h.p.waitSwap(&d, 1, &h.frame);
        gMem.failClientMap = false;
        if (delivered) {
            assert(result == kIOReturnSuccess && d.gpuDelivered);
            // A client may return the same error as a failed initial map.
            assert(h.p.completeSwap(h.frame.sequence, kIOReturnNoMemory) == kIOReturnSuccess);
        } else assert(result == kIOReturnNoMemory);
        assert(!d.gpuRequest && !gBootWriter && !d.transferred && gCompleted.size() == 1u);
        assert(d.gopHasCopiedDesktop == delivered && d.gpuBypassNext);
    }
    // R22-M3. A newer latch invalidates both a delivered write and the
    // previous desktop saved for withdrawal of an undelivered offer.
    for (bool delivered : {false, true}) {
        GpuHandoff h;
        auto &d = h.a;
        assert(h.p.waitSwap(&d, 1, &h.frame) == kIOReturnTimeout);
        d.mlSetGopHasCopiedDesktop(!delivered);
        h.offer();
        assert(d.gpuPreviousDesktop == !delivered && d.gpuWriterGen);
        if (delivered) {
            assert(h.p.waitSwap(&d, 1, &h.frame) == kIOReturnSuccess && d.gpuDelivered);
            d.cancelSwapsAfterTimeout();
            assert(!d.gpuRequest && d.gpuPresenter && d.gpuWriterGen);
        }
        Display::MultiLayerState layers{};
        d.ml = &layers;
        layers.gopHasCopiedDesktop = d.gopHasCopiedDesktop;
        layers.pendingSlots[1] = 2;
        layers.nextLayerState[1].active = true;
        d.directOn = true;
        d.directBoot = false;
        d.slotSubmission = ++gScanoutSubmission;
        assert(d.publishProtectedScanoutState(Display::ConfirmedScanout::Slot));
        assert(!d.gpuWriterGen && !d.gopHasCopiedDesktop && !layers.gopHasCopiedDesktop);
        if (delivered) assert(h.p.completeSwap(h.frame.sequence, 0) == kIOReturnSuccess);
        else d.cancelSwapsAfterTimeout();
        assert(!gBootWriter && !d.gpuPresenter && !d.gopHasCopiedDesktop && !layers.gopHasCopiedDesktop);
        assert(layers.shownSlots[1] == 2 && gCompleted.size() == 1u);
        d.ml = nullptr;
    }
    {
        GpuHandoff h;
        assert(h.p.waitSwap(&h.a, 1, &h.frame) == kIOReturnTimeout);
        h.offer();
        assert(h.p.waitSwap(&h.a, 1, &h.frame) == kIOReturnSuccess);
        gRoutingDetached = true;
        assert(h.p.completeSwap(h.frame.sequence, 0) == kIOReturnSuccess);
        assert(!h.a.gopHasCopiedDesktop && h.a.gpuBypassNext && !gBootWriter);
    }
    GpuHandoff h;
    assert(h.p.waitSwap(&h.a, 1, &h.frame) == kIOReturnTimeout);
    h.offer();
    assert(h.p.waitSwap(&h.a, 1, &h.frame) == kIOReturnSuccess);
    assert(h.p.completeSwap(h.frame.sequence, 0) == kIOReturnSuccess);
    assert(h.a.gopHasCopiedDesktop);
    h.offer();
    assert(!h.a.gpuDelivered);
    h.a.cancelSwapsAfterTimeout();
    assert(h.a.gopHasCopiedDesktop && !h.a.gpuPresenter && !gBootWriter);
}

static void testGpuMappingWithdrawal(bool failMap) {
    GpuHandoff h;
    auto &p = h.p;
    assert(p.waitSwap(&h.a, 1, &h.frame) == kIOReturnTimeout);
    h.offer();
    const auto sequence = p.swap.sequence;
    gMem.failClientMap = failMap;
    gMem.onClientMap = [&] {
        h.a.cancelSwapsAfterTimeout();
        assert(!gBootWriter && !p.swap.offered && h.a.refs == 1 && p.refs == 1);
        h.offer();
        assert(p.swap.sequence != sequence);
    };
    const auto result = p.waitSwap(&h.a, 1, &h.frame);
    gMem.onClientMap = {}; gMem.failClientMap = false;
    assert(!h.frame.sequence && p.swap.offered && !p.swap.delivered && p.gpuClient);
    assert(gMem.mapObj.refs == 1 && gMem.refs == 2 && taskRefs.empty());
    h.blockBlank();
    assert(result == kIOReturnTimeout);
    assert(p.waitSwap(&h.a, 1, &h.frame) == kIOReturnSuccess && h.frame.sequence != sequence);
    assert(p.completeSwap(sequence, 0) == kIOReturnBadArgument && gBootWriter == h.a.displayId);
    assert(p.completeSwap(h.frame.sequence, 0) == kIOReturnSuccess);
    h.checkReleased();
    std::puts("PASS B-15b withdrawal during mapping keeps the waiter serving the next offer");
}

static void testGpuMappingFailure(bool nullMap) {
    GpuHandoff h;
    auto &p = h.p;
    assert(p.waitSwap(&h.a, 1, &h.frame) == kIOReturnTimeout);
    h.offer(); h.blockBlank();
    const auto sequence = p.swap.sequence;
    gMem.failClientMap = nullMap;
    if (!nullMap) gMem.mapObj.va = nullptr;
    assert(p.waitSwap(&h.a, 1, &h.frame) == kIOReturnNoMemory && !h.frame.sequence);
    assert(!p.swap.offered && !p.swap.delivered && !p.gpuClient);
    assert(lastGpuStatus == kIOReturnNoMemory && h.a.gpuBypassNext && gCompleted.size() == 1);
    assert(p.completeSwap(sequence, 0) == kIOReturnBadArgument);
    assert(gMem.refs == 1 && gMem.mapObj.refs == 1 && taskRefs.empty());
    h.checkReleased();
    std::puts("PASS B-15a mapping failure completes the failed offer and releases both bindings");
}

static void testGpuOwnerExit(bool withdraw) {
    GpuHandoff h;
    auto &p = h.p;
    assert(p.waitSwap(&h.a, 1, &h.frame) == kIOReturnTimeout);
    h.offer(); h.blockBlank();
    assert(p.waitSwap(&h.a, 1, &h.frame) == kIOReturnSuccess);
    NGPSwap next = {};
    gNow += 5000000001ull;
    assert(p.waitSwap(&h.b, 1, &next) == kIOReturnTimeout);
    assert(p.swap.map && taskRefs.count(&h.a) && gBootWriter == h.a.displayId && !gFillCalls);
    exitedTask = &h.a; // No NativeGOPClient::stop or completion on the Adreno path.
    assert(!task_is_active(&h.a));
    if (withdraw) h.a.cancelSwapsAfterTimeout();
    else assert(p.waitSwap(&h.b, 1, &next) == kIOReturnTimeout);
    exitedTask = nullptr;
    assert(!p.swap.offered && !taskRefs.count(&h.a) && gMem.mapObj.refs == 1 && gMem.refs == 1);
    assert(p.completeSwap(h.frame.sequence, 0) == kIOReturnBadArgument);
    if (!withdraw) assert(lastGpuStatus == kIOReturnAborted && h.a.gpuBypassNext);
    h.checkReleased();
    // The replacement can take a fresh offer and a late reply cannot finish it.
    if (withdraw) assert(p.waitSwap(&h.b, 1, &next) == kIOReturnTimeout);
    else { // The first frame after a failed early retirement uses the CPU.
        handoffSingleton(h.b, h.a);
        h.a.queue = {&h.copy}; h.a.validate(&h.copy); h.a.kickSwapQueue();
        assert(gCopyCalls == 1 && !p.swap.offered);
    }
    h.offer();
    assert(p.waitSwap(&h.b, 1, &next) == kIOReturnSuccess && next.sequence != h.frame.sequence);
    assert(p.completeSwap(h.frame.sequence, 0) == kIOReturnBadArgument && gBootWriter == h.a.displayId);
    assert(p.completeSwap(next.sequence, 0) == kIOReturnSuccess && !gBootWriter);
    std::puts(withdraw ? "PASS B-14 withdrawal reclaims a dead owner" : "PASS B-14 replacement reclaims a dead owner");
}

static void testGpuClientClose(bool own) {
    GpuHandoff h;
    auto &p = h.p;
    NativeGOPClient client;
    client.controller = &p; client.task = &h.a;
    NGPWait wait = {1};
    IOExternalMethodArguments args{&wait, &h.frame};
    auto receive = [&] {
        return own ? NativeGOPClient::waitAction(&client, nullptr, &args) : p.waitSwap(client.task, 1, &h.frame);
    };
    assert(receive() == kIOReturnTimeout);
    h.offer(); h.blockBlank();
    assert(receive() == kIOReturnSuccess);
    if (!own) assert(NativeGOPClient::waitAction(&client, nullptr, &args) == kIOReturnTimeout);
    client.stop(&p); // Even in the same task a second connection does not own the handoff.
    assert(!client.opened && !client.controller);
    if (own) {
        assert(!p.gpuClient && lastGpuStatus == kIOReturnAborted && taskRefs.empty());
        assert(p.completeSwap(h.frame.sequence, 0) == kIOReturnBadArgument);
    } else {
        h.b.latchTick();
        assert(gBootWriter == h.a.displayId && !gFillCalls && h.b.pendingQueueKick);
        assert(p.gpuClient && p.swap.map && taskRefs.count(client.task));
        assert(p.completeSwap(h.frame.sequence, 0) == kIOReturnSuccess);
    }
    h.checkReleased();
    std::puts(own ? "PASS B-13 closing owner abandons its frame" : "PASS B-13 unrelated close preserves Adreno delivery");
}

static void testGpuBootWriter() {
    for (unsigned exit = 0; exit < 3; ++exit) {
        Display a, b;
        resetEnv(a, false);
        a.directOn = b.directOn = false;
        a.directBoot = b.directBoot = true;
        a.shownSlot = b.shownSlot = -1;
        b.displayAwakeConfirmed = true; b.bootMapping = a.bootMapping;
        a.producerReady = b.producerReady = true;
        gGpuOfferAccept = true;
        OriginalLegacySwapRequest copy, blank;
        setupSwap(copy, &gSurf, 814);
        a.queue = {&copy}; a.validate(&copy); a.kickSwapQueue();
        assert(a.gpuRequest == &copy && gBootWriter == a.displayId);
        handoffSingleton(a, b);
        setupSwap(blank, nullptr, 815);
        b.queue = {&blank}; b.validate(&blank, true); b.kickSwapQueue();
        assert(b.pendingQueueKick && !gFillCalls);
        if (exit == 0) a.finishGpuSwap(0);
        if (exit == 1) a.cancelSwapsAfterTimeout();
        if (exit == 2) a.runProductionStopRevoke();
        assert(!gBootWriter && !a.gpuRequest);
        b.latchTick();
        assert(gFillCalls == 1 && gCompleted.back() == &blank && gCompletedTimes.back());
        assert(b.bootPreFilledBlack && !gBootWriter);
    }
    std::puts("PASS shared boot writer released on GPU completion, cancellation and stop");
}

static void testProviderStartupGap(bool scaled) {
    Display d;
    resetEnv(d, true, false);
    native_dpu_unregister_backend(&gOps);
    legacyHook = nullptr;
    uint64_t pages[8192] = {};
    startDisplay(d, pages, d.regs);
    assert(!d.backendActive && !d.backendStartDeferred && !native_dpu_active_backend());
    OriginalLegacySwapRequest r; setupSwap(r, &gSurf, 701, !scaled);
    d.queue = {&r}; d.validate(&r); d.kickSwapQueue();
    assert(d.fenceFor == &r && !d.fenceCaptured && d.fenceTimer->lastUs == 500);
    assert(!gCopyCalls && gCompleted.empty());
    gB2.started = false;
    assert(native_dpu_register_backend(&gOps2) == 0);
    d.panelPowerOff = true;
    d.refreshFrameBackend();
    assert(!gB2.startCalls);
    d.panelPowerOff = false;
    gIssued = 33; gRetired = 32;
    d.fenceTick();
    assert(gB2.startCalls == 1 && gB2.fenceQueryCalls == 1 && d.backendActive);
    assert(d.fenceUsedBackend && d.fenceBackendGen == d.backendStartedGen && d.fenceTarget == 33);
    assert(gLastFence.first == gMem.physical && !gB2.presentCalls && !gCopyCalls && gCompleted.empty());
    gRetired = 33; d.fenceTick();
    if (scaled) {
        assert(gCopyCalls == 1 && !gB2.presentCalls);
    } else {
        assert(d.latchRequest == &r && d.latchUsedBackend && gB2.presentCalls == 1);
        gB2.latched = true; d.latchTick();
        gMem.complete(); gMem.release(); gSurf.release();
    }
    assert(gB2.startCalls == 1 && !d.fenceFor && gCompleted.size() == 1 && gCompleted[0] == &r);
    std::puts(scaled ? "PASS scaled fence after provider startup gap" : "PASS direct fence after provider startup gap");
}

static void testDelayedRawConfirmation(bool boot, bool afterPoll) {
    Display a, b;
    resetEnv(a, false);
    uint64_t pages[8192] = {};
    startDisplay(a, pages, a.regs);
    OriginalLegacySwapRequest first, copy, second;
    setupSwap(first, &gSurf, 702);
    a.queue = {&first}; a.validate(&first); a.kickSwapQueue();
    assert(a.latchRequest == &first && !a.latchUsedBackend && a.pendingSlot == 3);
    auto &flush = a.regs[Display::kCtlFlush / 4];
    if (boot) {
        flush = 0; a.latchTick();
        assert(a.shownSlot == 3);
        setupSwap(copy, &gSurf, 705, false);
        a.queue = {&copy}; a.validate(&copy); a.kickSwapQueue();
        assert(a.backendBootConfirmPending && !a.bootConfirmUsedBackend);
    }
    assert(flush == 3);
    OSObject surface;
    IOMemoryDescriptor memory;
    memory.physical = 0x68000000;
    auto replace = [&] {
        startDisplay(b, pages, a.regs);
        setupSwap(second, &surface, 703); gSurfaceDesc = &memory;
        b.queue = {&second}; b.validate(&second); b.kickSwapQueue();
        assert(b.latchRequest == &second && b.pendingSlot == 2 && flush == 3);
        b.panelPowerOff = true;
        b.runProductionStopRevoke();
        assert(gRetiringSlotMask == 0xc && native_dpu_scanout_busy(memory.physical));
        flush = 0;
    };
    if (afterPoll) {
        flush = 0;
        beforeLatchPublication = replace;
    } else {
        replace();
    }
    a.latchTick();
    beforeLatchPublication = nullptr;
    assert(gRetiringSlotMask & (1u << 2));
    assert(native_dpu_scanout_busy(memory.physical));
    assert(!gCopyCalls && gCompleted.size() == (boot ? 2u : 1u));
    assert(gCompleted.back() == (boot ? &copy : &first) && gCompletedTimes.back() == 0);
    for (auto vig : Display::kVig) assert(a.regs[(vig + 0x14) / 4] == b.directSlots[2].iova);
    assert(!mapScanoutSlot(a.displayId, 2, pages, 1) && mappedSlots.size() == 2);
    assert(!a.directBoot && !a.backendBootConfirmPending && !a.latchRequest);
    // A subsequent, genuinely newer boot flush can release both reservations.
    handoffSingleton(b, a);
    assert(a.directToBoot(nullptr, Display::BootCaller::None, 0ull) == Display::BootTransition::Deferred && flush == 3);
    assert(native_dpu_scanout_busy(memory.physical));
    flush = 0; a.latchTick();
    assert(a.directBoot && !gRetiringSlotMask && !native_dpu_scanout_busy(memory.physical));
    assert(mapScanoutSlot(a.displayId, 2, pages, 1) && mappedSlots.size() == 3);
    assert(!memory.wires);
    gMem.complete(); gMem.release(); gSurf.release();
    std::printf("PASS raw %s confirmation rejected after newer submission %s\n",
                boot ? "boot" : "slot", afterPoll ? "during publication" : "before polling");
}

static void testDisplacedMapping(bool backend) {
    Display a, b;
    resetEnv(a, backend);
    uint64_t pages[8192] = {};
    a.shownSlot = b.shownSlot = -1;
    a.directPages = b.directPages = pages;
    OSObject surface;
    IOMemoryDescriptor memory;
    memory.physical = 0x69000000;
    OriginalLegacySwapRequest r; setupSwap(r, &gSurf, 704);
    beforeFlip = [&] {
        assert(mappedSlots.size() == 1 && mappedSlots[0] == 3);
        assert(b.directSlot(&surface, &memory) == 3);
    };
    a.queue = {&r}; a.validate(&r); a.kickSwapQueue();
    beforeFlip = nullptr;
    assert(mappedSlots.size() == 2 && gMappedSlotOwner[3] == b.displayId);
    assert(a.backendFlipDeferred && a.lastFlipContended && !a.backendOwned);
    assert(!gPendingSubmitSlotMask && !gB.presentCalls && !a.regs[Display::kCtlFlush / 4]);
    gNow += 500000; a.latchTick();
    assert(!a.backendFlipDeferred && a.latchRequest == &r && a.latchUsedBackend == backend);
    assert(mappedSlots.size() == 3 && gMappedSlotOwner[a.pendingSlot] == a.displayId);
    assert(a.gpuWroteCalls == 2 && (!backend || gB.fenceQueryCalls == 2));
    assert(a.backendOwned == backend && a.regs[Display::kCtlFlush / 4] == (backend ? 0u : 3u));
    gB.latched = true; a.regs[Display::kCtlFlush / 4] = 0; a.latchTick();
    assert(gCompleted.size() == 1 && gCompletedTimes.front() != 0);
    memory.complete(); memory.release(); surface.release();
    for (const auto &slot : a.directSlots) {
        if (!slot.surface) continue;
        slot.memory->complete(); slot.memory->release(); slot.surface->release();
    }
    std::printf("PASS displaced %s mapping retries without acquiring backend ownership\n", backend ? "backend" : "raw");
}

static void testExhaustedRetiringSlots(bool backend, bool v2Only = false) {
    Display previous[4], fresh;
    resetEnv(previous[0], false);
    uint64_t pages[8192] = {};
    OSObject surfaces[4];
    IOMemoryDescriptor memories[4];
    OriginalLegacySwapRequest requests[4];
    for (unsigned i = 0; i < 4; ++i) {
        auto &d = previous[i];
        startDisplay(d, pages, fresh.regs);
        memories[i].physical = 0x70000000 + i * 0x100000;
        gSurfaceDesc = &memories[i];
        setupSwap(requests[i], &surfaces[i], 710 + i);
        d.queue = {&requests[i]}; d.validate(&requests[i]); d.kickSwapQueue();
        assert(d.pendingSlot == int(3 - i) && d.latchRequest == &requests[i]);
        d.panelPowerOff = true;
        d.runProductionStopRevoke();
    }
    auto &flush = fresh.regs[Display::kCtlFlush / 4];
    flush = 0;
    assert(gRetiringSlotMask == 0xf && mappedSlots.size() == 4);
    if (backend) {
        gOps.present = [](void *ctx, const native_dpu::LayerDesc *layers, uint32_t count,
                          bool fast, uint64_t *hint) {
            assert(count == 1 && (layers[0].iova == Display::kBootIova) == (gB.presentCalls == 0));
            return bkPresent(ctx, layers, count, fast, hint);
        };
        if (v2Only) {
            gOps.abiVersion = native_dpu::kBackendAbiVersionV2;
            gOps.present = nullptr;
            gOps.presentWithBackground = [](void *ctx, const native_dpu::LayerDesc *layers, uint32_t count,
                                           uint32_t, bool fast, uint64_t *hint) {
                assert(count == 1 && (layers[0].iova == Display::kBootIova) == (gB.presentCalls == 0));
                return bkPresent(ctx, layers, count, fast, hint);
            };
        }
        assert(native_dpu_register_backend(&gOps) == 0);
    }
    startDisplay(fresh, pages, fresh.regs);
    gSurfaceDesc = &gMem;
    OriginalLegacySwapRequest r; setupSwap(r, &gSurf, 714);
    fresh.queue = {&r}; fresh.validate(&r); fresh.kickSwapQueue();
    assert(fresh.backendBootConfirmPending && !fresh.directBoot && fresh.bootConfirmUsedBackend == backend);
    assert(backend ? (gB.presentCalls == 1 && !flush) : flush == 3);
    if (!backend) {
        for (auto vig : Display::kVig) assert(fresh.regs[(vig + 0x14) / 4] == Display::kBootIova);
    }
    fresh.latchTick();
    assert(gRetiringSlotMask == 0xf && mappedSlots.size() == 4 && !gCopyCalls && gCompleted.empty());
    for (const auto &memory : memories) assert(native_dpu_scanout_busy(memory.physical));
    gB.latched = true; flush = 0; fresh.latchTick();
    assert(!gRetiringSlotMask && !fresh.backendBootConfirmPending);
    for (const auto &memory : memories) assert(!native_dpu_scanout_busy(memory.physical));
    assert(gCopyCalls == 1 && fresh.directBoot && gCompleted.size() == 1 && gCompleted[0] == &r);
    OriginalLegacySwapRequest next; setupSwap(next, &gSurf, 715);
    fresh.queue = {&next}; fresh.validate(&next); fresh.kickSwapQueue();
    assert(fresh.latchRequest == &next && mappedSlots.size() == 5 && fresh.latchUsedBackend == backend);
    assert(backend ? (gB.presentCalls == 2 && !flush) : flush == 3);
    gB.latched = true; flush = 0; fresh.latchTick();
    assert(gCompleted.size() == 2 && gCompleted[1] == &next && gCopyCalls == 1);
    gMem.complete(); gMem.release(); gSurf.release();
    for (unsigned i = 0; i < 4; ++i) {
        assert(!memories[i].wires);
    }
    std::printf("PASS four retiring slots force a confirmed %s boot flip before CPU fallback\n", backend ? "backend" : "raw");
}

static void testRetiringSlotMapping() {
    Display a, b;
    resetEnv(a, false);
    uint64_t pages[8192] = {};
    OSObject oldSurface, nextSurface;
    IOMemoryDescriptor oldMem, nextMem;
    oldMem.physical = 0x63000000; nextMem.physical = 0x65000000;
    a.shownSlot = -1; a.directPages = pages;
    const int live = a.directSlot(&oldSurface, &oldMem);
    assert(live >= 0 && mappedSlots.size() == 1 && mappedSlots.front() == unsigned(live));
    a.shownSlot = live; a.publishProtectedScanoutState();
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    a.runProductionStopRevoke();
    Display idle; idle.shownSlot = -1; idle.directBoot = true;
    idle.runProductionStopRevoke();
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
    assert(native_dpu_scanout_busy(oldMem.physical));
    b.shownSlot = -1; b.directPages = pages; b.displayAwakeConfirmed = true;
    b.bootMapping = &gBootMem.mapObj; b.producerReady = true;
    assert(b.tryClaimPrimarySingleton());
    OriginalLegacySwapRequest r; setupSwap(r, &gSurf);
    b.queue = {&r}; b.validate(&r); b.kickSwapQueue();
    assert(mappedSlots.size() == 2 && mappedSlots.back() != unsigned(live));
    assert(b.latchRequest == &r && b.pendingSlot == int(mappedSlots.back()));
    assert(native_dpu_scanout_busy(oldMem.physical));
    assert(gScanoutSlots[live] == oldMem.physical);
    // Completion runs outside the ownership lock. A simultaneous map must
    // see no retired anchor and keep its own anchor across old completion.
    Display c;
    c.shownSlot = -1; c.directPages = pages;
    oldMem.onComplete = [&] {
        assert(!gScanoutSlots[live] && !gMappedSlotOwner[live] && !gProtectedSlotAnchor[live]);
        std::thread map([&] { assert(c.directSlot(&nextSurface, &nextMem) == live); });
        map.join();
    };
    b.regs[Display::kCtlFlush / 4] = 0;
    b.latchTick();
    assert(!b.latchRequest && !native_dpu_scanout_busy(oldMem.physical));
    assert(gScanoutSlots[live] == nextMem.physical && gMappedSlotOwner[live] == c.displayId);
    assert(mappedSlots.size() == 3 && mappedSlots.back() == unsigned(live));
    assert(!oldMem.wires);
    gMem.complete(); gMem.release(); gSurf.release();
    nextMem.complete(); nextMem.release(); nextSurface.release();
    std::puts("PASS R2-m2 retired anchor cleared before completion, concurrent successor anchor preserved");
}

static void testSlotClaimDuringPrepare() {
    Display a, b;
    resetEnv(a, false);
    uint64_t pages[8192] = {};
    OSObject oldSurface;
    IOMemoryDescriptor oldMem;
    oldMem.physical = 0x67000000;
    a.shownSlot = b.shownSlot = -1;
    a.directPages = b.directPages = pages;
    const int slot = a.directSlot(&oldSurface, &oldMem);
    assert(slot >= 0);
    // Both displays select the same free index. A submits after B picked
    // it but before B finished wiring the descriptor.
    gMem.onPrepare = [&] {
        const auto &mapped = a.directSlots[slot];
        assert(a.flip(mapped.iova, 400, &mapped, nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::Submitted);
    };
    assert(b.directSlot(&gSurf, &gMem) < 0);
    gMem.onPrepare = nullptr;
    assert(!gMem.wires && mappedSlots.size() == 1 && native_dpu_scanout_busy(oldMem.physical));
    oldMem.complete(); oldMem.release(); oldSurface.release();
    std::puts("PASS mapping rechecks pending slot ownership after descriptor preparation");
}

static void testProtectionHandoffs() {
    Display a; resetEnv(a, false);
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    for (unsigned n = 0; n <= kRetiringScanoutKeys; ++n) {
        Display previous;
        previous.directSlots[0].physical = 0x60000000ull + n * 4096;
        previous.runProductionStopRevoke();
        Display idle; idle.shownSlot = -1; idle.directBoot = true;
        idle.runProductionStopRevoke();
        assert(native_dpu_scanout_busy(0x60000000ull));
        assert(native_dpu_scanout_busy(previous.directSlots[0].physical));
        assert(native_dpu_scanout_busy(0x8888) == (n >= kRetiringScanoutKeys));
    }
    assert(gRetiringOverflow);
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
    a.shownSlot = -1; a.directBoot = true;
    OriginalLegacySwapRequest r; setupSwap(r, &gSurf);
    a.queue = {&r}; a.validate(&r); a.kickSwapQueue();
    assert(a.latchRequest == &r && native_dpu_scanout_busy(0x8888));
    a.regs[Display::kCtlFlush / 4] = 0;
    a.latchTick();
    assert(!gRetiringOverflow && !native_dpu_scanout_busy(0x8888) && !native_dpu_scanout_busy(0x60000000));

    resetEnv(a, true);
    a.directSlots[0].physical = 0x81000000;
    a.directSlots[1].physical = 0x82000000;
    a.publishProtectedScanoutState();
    assert(a.snapshotPin.begin(0, a.directSlots[0].memory));
    a.queue = {&r}; a.validate(&r); a.kickSwapQueue();
    gB.latched = true;
    a.latchTick();
    assert(a.shownSlot == 1 && a.snapshotPin.hasDeferredRetire());
    native_dpu_unregister_backend(&gOps);
    assert(native_dpu_scanout_busy(0x81000000) && native_dpu_scanout_busy(0x82000000));
    a.finishSnapshotEnd();
    assert(!native_dpu_scanout_busy(0x81000000) && native_dpu_scanout_busy(0x82000000));

    resetEnv(a, false);
    const uint64_t odd = lockRetiringKeys();
    beforeReaderAnnouncement = [odd] { unlockRetiringKeys(odd); };
    assert(!native_dpu_scanout_busy(0x8833));
    beforeReaderAnnouncement = nullptr;
    assert(!(gRetiringSeq & 1u));
    a.directSlots[0].physical = 0x85000000;
    a.publishProtectedScanoutState();
    assert(native_dpu_scanout_busy(0x85000000));
    std::atomic<bool> done{false};
    std::thread reader([&] {
        while (!done.load(std::memory_order_acquire)) assert(native_dpu_scanout_busy(0x85000000));
    });
    for (unsigned i = 0; i < 2000; ++i) {
        a.stagedSlot = 1;
        a.directSlots[1].physical = 0x86000000ull + i * 4096;
        a.publishProtectedScanoutState();
        captureRetiringScanoutKeysLocked();
        a.clearStaged();
    }
    done = true; reader.join();
    std::puts("PASS idle handoff, overflow, snapshot release, contention revalidation and concurrent compaction");
}

static void testCopyOnlyProducerSync() {
    Display d;
    for (unsigned mode = 0; mode < 3; ++mode) {
        resetEnv(d, true, false);
        legacyHook = nullptr;
        d.directOn = false; d.directBoot = true; d.shownSlot = -1;
        d.fenceTimer = nullptr; d.latchTimer = nullptr; d.wakeTimer = &d.copyWakeTimer;
        Timer::next = nullptr;
        assert(!d.startProducerSync() && !d.fenceTimer);
        Timer::next = &d.fenceTimerObj;
        assert(d.startProducerSync() && d.fenceTimer == Timer::next && d.loop.addedCount() == 1);
        if (mode == 1) {
            gSurfaceFormat = native_dpu::kFmtRgba16f;
            gSurfaceStride = 800;
            gMem.len = 3048ull * 2032 * 8;
        }
        OriginalLegacySwapRequest r; setupSwap(r, &gSurf, 501, mode != 2);
        d.queue = {&r}; d.validate(&r);
        gKnown = false; gIssued = 12; gRetired = 12;
        d.kickSwapQueue();
        assert(d.transferred && d.fenceFor == &r && !d.fenceCaptured && d.fenceTimer->lastUs == 200);
        assert(!gCopyCalls && !gMem.reads && gLastFence.first == gMem.physical && !gB.startCalls);
        if (mode == 1) assert(gLastFence.pages > 8192);
        const unsigned offers = mode == 2 ? 0 : 1;
        assert(gGpuOfferCalls == offers);
        gKnown = true; gRetired = 11;
        d.fenceTick();
        assert(d.fenceCaptured && d.fenceTarget == 12 && gGpuOfferCalls == offers && !gCopyCalls);
        native_dpu_unregister_backend(&gOps);
        d.fenceTick();
        assert(d.fenceFor == &r && d.fenceTimer->lastUs == 500 && !gCopyCalls && !gMem.reads);
        assert(native_dpu_register_backend(&gOps2) == 0);
        gIssued = 22; gRetired = 12;
        d.fenceTick();
        assert(gB2.fenceQueryCalls == 1 && d.fenceTarget == 22 && !gCopyCalls && !gMem.reads);
        gRetired = 22; d.fenceTick();
        assert(gCopyCalls == 1 && gGpuOfferCalls == offers && gCompleted.size() == 1);
        assert(!d.gpuBypassRequest && !d.fenceFor && !gMem.wires);
        assert(!gB.startCalls && !gB2.startCalls && !d.backendActive);
    }
    Timer::next = nullptr;
    std::puts("PASS copy-only timer, BGRA, native-size half-float fence, scaled blit and provider loss");
}

static void testAbsoluteDeadlines() {
    Display d;
    OriginalLegacySwapRequest r;
    if (!&sheng_display_standby_mmio_ready) {
        for (bool boot : {false, true}) {
            resetEnv(d);
            setupSwap(r, boot ? nullptr : &gSurf);
            d.queue = {&r}; d.validate(&r, boot); d.kickSwapQueue();
            assert(boot ? d.backendBootConfirmPending : d.latchRequest == &r);
            d.displayAwakeConfirmed = false;
            gNow += 499000000;
            gWaitDuration = 2000000;
            gB.latched = true;
            const auto waits = gWakeCalls;
            d.latchTick();
            assert(gWakeCalls == waits + 1 && !gB.pollCalls);
            assert(gCompleted.size() == 1 && gCompletedTimes[0] == 0);
            assert(!d.latchRequest && !d.backendBootConfirmPending);
        }
    }
    for (bool boot : {false, true}) {
        resetEnv(d, false);
        auto ops = gOps;
        ops.pollLatched = [](void *, uint64_t *) { gNow += 2000000; return true; };
        assert(native_dpu_register_backend(&ops) == 0);
        assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
        setupSwap(r, boot ? nullptr : &gSurf);
        d.queue = {&r}; d.validate(&r, boot); d.kickSwapQueue();
        gNow += 499000000; d.latchTick();
        assert(gCompleted.size() == 1 && gCompletedTimes[0] == 0);
        assert(!d.latchRequest && !d.backendBootConfirmPending);
        native_dpu_unregister_backend(&ops);
    }
    resetEnv(d, false);
    auto ops = gOps;
    ops.canScanout = [](void *, const native_dpu::LayerDesc *l, uint32_t) {
        assert(l->iova == Display::kBootIova);
        ++gB.canCalls; gNow += 2000000; return true;
    };
    assert(native_dpu_register_backend(&ops) == 0);
    assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
    setupSwap(r, &gSurf);
    d.failSecondDirectSlot = true; d.directSlotCalls = 1;
    d.queue = {&r}; d.validate(&r);
    d.reslotSince(&r, gNow);
    gNow += 49000000; d.kickSwapQueue();
    assert(gB.canCalls == 1 && !gB.presentCalls && !gCopyCalls && !d.backendFlipDeferred);
    assert(gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    native_dpu_unregister_backend(&ops);

    // Expire a real producer wait during MMIO parking, then recycle the same address.
    resetEnv(d);
    setupSwap(r, &gSurf);
    d.queue = {&r}; d.validate(&r);
    d.reslotSince(&r, gNow);
    gIssued = 35; gRetired = 30;
    d.kickSwapQueue();
    assert(d.fenceCaptured && d.fenceTarget == 35);
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    d.fenceTick();
    assert(d.pendingQueueKick && !d.transferred && d.timer.lastUs == 10000);
    gNow += 50000000; d.latchTick();
    assert(!d.pendingQueueKick && !d.fenceCaptured && !d.reslotSince(&r) && !d.fenceFor);
    assert(gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
    setupSwap(r, &gSurf, 502);
    gIssued = 76; gRetired = 35;
    d.queue = {&r}; d.validate(&r); d.kickSwapQueue();
    assert(d.fenceCaptured && d.fenceTarget == 76 && !gB.presentCalls);
    gRetired = 76; d.fenceTick();
    if (!&sheng_display_standby_mmio_ready) {
        assert(d.pendingQueueKick && !gB.presentCalls);
        d.latchTick();  // wake poll restores the fallback readiness proof
    }
    assert(d.latchRequest == &r && gB.presentCalls == 1);
    std::puts("PASS confirmation and boot submission deadlines, parked request expiry and address reuse");

    // Dedicated sleep-park deadline: validated head expires at 50 ms with explicit 10 ms poll rearming.
    resetEnv(d);
    OriginalLegacySwapRequest rSleep, rSleep2;
    setupSwap(rSleep, &gSurf, 503);
    setupSwap(rSleep2, &gSurf, 504);
    d.queue = {&rSleep, &rSleep2};
    d.validate(&rSleep);
    d.validate(&rSleep2);
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    gWakeResult = false; // match real ShengDisplayStandby SHENG_DISP_WAIT_SKIP_FLIP during platform sleep
    const unsigned armsSleep0 = d.timer.arms;
    d.kickSwapQueue(); // rSleep fails immediately via waitDisplayAwake()==false; rSleep2 parks with dedicated sleepParkSince.
    assert(gCompleted.size() == 1 && gCompleted[0] == &rSleep && gCompletedTimes[0] == 0);
    assert(d.pendingQueueKick && d.sleepParkKey.request == &rSleep2 && d.sleepParkSince != 0 && d.reslotSince(&rSleep2) == 0);
    assert(d.timer.arms > armsSleep0 && d.timer.lastUs == 10000 && d.timer.due == gNow + 10000000ull);
    const unsigned armsSleep1 = d.timer.arms;
    gNow += 49000000ull; d.latchTick();
    assert(d.pendingQueueKick && gCompleted.size() == 1 && d.timer.arms > armsSleep1 && d.timer.lastUs == 10000 && d.timer.due == gNow + 10000000ull);
    gNow += 1000000ull; d.latchTick();
    assert(!d.pendingQueueKick && !d.sleepParkKey.request && !d.sleepParkSince);
    assert(gCompleted.size() == 2 && gCompleted[1] == &rSleep2 && gCompletedTimes[1] == 0);
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);

    // Unvalidated / evicted queue head still expires at 50 ms during platform sleep;
    // repeated validations (including when poll is overdue!) must NOT replace or starve the armed poll timer.
    resetEnv(d);
    setupSwap(rSleep, &gSurf, 505);
    d.queue = {&rSleep};
    assert(!d.isValidated(&rSleep));
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    gWakeResult = false;
    const unsigned armsEvict0 = d.timer.arms;
    d.parkPendingKickIfWork();
    const uint64_t initialDue = d.timer.due;
    assert(d.pendingQueueKick && d.sleepParkKey.request == &rSleep && d.sleepParkSince != 0);
    assert(d.timer.arms > armsEvict0 && d.timer.lastUs == 10000 && initialDue == gNow + 10000000ull);
    gNow += 8000000ull;
    d.resumeSuspendedConfirmation(false, false); // validation before due must NOT push timer.due forward!
    assert(d.timer.due == initialDue && gCompleted.empty());
    gNow += 47000000ull; // past 50 ms AND overdue past initialDue (10 ms) before callback delivery
    d.resumeSuspendedConfirmation(false, false); // allowExpire=false defers retirement AND keeps overdue poll armed!
    assert(gCompleted.empty() && d.pendingQueueKick && d.sleepParkKey.request == &rSleep && d.timer.due == initialDue && d.suspendedPollArmed);
    d.latchTick(); // On-gate timer tick delivers overdue poll and retires cleanly.
    assert(!d.pendingQueueKick && !d.sleepParkKey.request && !d.sleepParkSince && !d.suspendedPollArmed);
    assert(gCompleted.size() == 1 && gCompleted[0] == &rSleep && gCompletedTimes[0] == 0);
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);

    // Forced directToBoot() failure cancels latchTimer and MUST clear suspendedPollArmed so later parking rearms cleanly.
    resetEnv(d, true);
    setupSwap(rSleep, nullptr, 513);
    d.queue = {&rSleep};
    d.validate(&rSleep, true);
    d.directOn = true; d.directBoot = false;
    d.reslotSince(&rSleep, gNow);
    gNow += 50000000ull;
    d.armSuspendedConfirmPoll();
    const unsigned cancelsBoot = d.timer.cancels;
    assert(d.directToBoot(&rSleep, Display::BootCaller::Blank, 0ull) == Display::BootTransition::Failed);
    assert(d.timer.cancels == cancelsBoot + 1 && !d.suspendedPollArmed && !d.timer.due);
    d.pendingQueueKick = true;
    d.ensurePendingConfirmArmed();
    assert(d.suspendedPollArmed && d.timer.due == gNow + 10000000ull);

    // Mutable GPU completion mask (kRequestMasks+4) must NOT reset sleepParkSince,
    // while address reuse with a changed layer-1 rect MUST get a fresh 50 ms deadline.
    resetEnv(d);
    setupSwap(rSleep, &gSurf, 509);
    { uint32_t updated = 3u, done = 0u, bg = 0u;
      std::memcpy(rSleep.raw + kRequestMasks, &updated, 4);
      std::memcpy(rSleep.raw + kRequestMasks + 4, &done, 4);
      std::memcpy(rSleep.raw + kRequestMasks + 8, &bg, 4); }
    d.queue = {&rSleep};
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    gWakeResult = false;
    d.parkPendingKickIfWork();
    const uint64_t origSince = d.sleepParkSince;
    for (int i = 0; i < 4; ++i) { gNow = d.timer.due; d.latchTick(); } // t = 40 ms
    assert(gCompleted.empty() && d.sleepParkSince == origSince);
    { uint32_t done = 1u; std::memcpy(rSleep.raw + kRequestMasks + 4, &done, 4); }
    gNow = d.timer.due; d.latchTick(); // t = 50 ms: completion bit mutation must NOT extend deadline!
    assert(gCompleted.size() == 1 && gCompleted[0] == &rSleep && gCompletedTimes[0] == 0);
    // Layer-1 rect change on reused address resets countdown cleanly.
    resetEnv(d);
    setupSwap(rSleep, &gSurf, 515);
    d.queue = {&rSleep};
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    gWakeResult = false;
    d.parkPendingKickIfWork();
    for (int i = 0; i < 4; ++i) { gNow = d.timer.due; d.latchTick(); } // t = 40 ms
    assert(gCompleted.empty() && d.sleepParkSince != 0);
    d.queue.clear();
    { uint32_t l1Rect[4] = {10, 20, 30, 40}; std::memcpy(rSleep.raw + kRequestRect0 + 16, l1Rect, 16); }
    d.queue = {&rSleep};
    d.parkPendingKickIfWork();
    gNow = d.timer.due; d.latchTick(); // 50 ms since old request, only 10 ms since reused layer-1 request
    assert(gCompleted.empty() && d.sleepParkSince != 0);
    for (int i = 0; i < 4; ++i) { gNow = d.timer.due; d.latchTick(); }
    assert(gCompleted.size() == 1 && gCompleted[0] == &rSleep && gCompletedTimes[0] == 0);
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);

    // WillNotSleep cancellation: sleepParkSince clears without polluting reslotSince(), so a GOP blank submitted at 40 ms
    // and confirmed at 52 ms succeeds with a non-zero presentation timestamp.
    resetEnv(d, true);
    OriginalLegacySwapRequest rBlank;
    setupSwap(rBlank, nullptr, 506);
    d.queue = {&rBlank};
    d.validate(&rBlank, true);
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    gWakeResult = false;
    d.parkPendingKickIfWork();
    assert(d.pendingQueueKick && d.sleepParkKey.request == &rBlank && d.sleepParkSince != 0 && d.reslotSince(&rBlank) == 0);
    gNow += 35000000ull;
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE); // WillNotSleep
    gWakeResult = true;
    d.resumeSuspendedConfirmation(false, false);
    assert(!d.sleepParkKey.request && !d.sleepParkSince && d.reslotSince(&rBlank) == 0);
    gNow += 5000000ull; // t = 40 ms
    d.pendingQueueKick = false;
    d.kickSwapQueue();
    assert(d.backendBootConfirmPending && d.reslotSince(&rBlank) == 0);
    gNow += 12000000ull; // t = 52 ms (> 50 ms after original sleep park)
    gB.latched = true;
    d.latchTick();
    assert(!d.backendBootConfirmPending && gCompleted.size() == 1 && gCompleted[0] == &rBlank && gCompletedTimes[0] != 0);

    // Unready staged fence whose producer never retires expires cleanly at 50 ms during platform sleep;
    // 200 us fence retries do NOT starve the 10 ms poll timer (including with an active latchRequest).
    resetEnv(d, true);
    OriginalLegacySwapRequest rStaged, rLatched;
    setupSwap(rStaged, &gSurf, 507);
    setupSwap(rLatched, &gSurf, 511);
    d.queue = {&rLatched, &rStaged};
    d.validate(&rLatched);
    d.validate(&rStaged);
    d.latchRequest = &rLatched;
    d.latchStart = gNow;
    d.stagedRequest = &rStaged;
    d.stagedSlot = 1;
    d.stagedReady = false;
    d.transferred = true;
    d.fenceFor = &rStaged;
    d.fenceCaptured = true;
    d.fenceTarget = 99;
    gIssued = 99; gRetired = 10; // producer never finishes
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    gWakeResult = false;
    d.ensurePendingConfirmArmed();
    const uint64_t latchPollDue = d.timer.due;
    assert(latchPollDue == gNow + 10000000ull);
    for (int i = 0; i < 5; ++i) { gNow += 200000ull; d.fenceTick(); }
    assert(d.timer.due == latchPollDue); // 200 us fence retries must NOT push poll deadline forward!
    // Preemption case: expire rLatched at 50 ms while rStaged stays fenced; fenceTimer must be freshly rearmed (gNow + 200 us).
    d.latchRequest = nullptr;
    d.sleepParkKey = {}; d.sleepParkSince = 0;
    d.suspendedPollArmed = false; d.latchTimerDeadlineAbs = 0;
    d.advanceStagedFence();
    assert(d.sleepParkKey.request == &rLatched && d.sleepParkSince != 0);
    gNow += 50000000ull;
    const uint64_t staleFenceDue = d.fenceTimerObj.due;
    d.fenceTick();
    assert(gCompleted.size() == 1 && gCompleted[0] == &rLatched && gCompletedTimes[0] == 0);
    assert(d.stagedRequest == &rStaged && d.fenceFor == &rStaged && d.fenceTimerObj.due == gNow + 200000ull && d.fenceTimerObj.due != staleFenceDue);
    // Now rStaged is head and expires after another 50 ms if still sleeping (drain the already-overdue poll first).
    if (d.timer.due <= gNow) d.latchTick();
    for (int i = 0; i < 4; ++i) { gNow = d.timer.due; d.latchTick(); }
    assert(d.stagedRequest == &rStaged && d.fenceFor == &rStaged && gCompleted.size() == 1);
    gNow = d.timer.due; d.latchTick();
    assert(!d.stagedRequest && !d.fenceFor && !d.sleepParkKey.request && !d.sleepParkSince && !d.transferred);
    assert(gCompleted.size() == 2 && gCompleted[1] == &rStaged && gCompletedTimes[1] == 0);
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);

    // Orphaned unready stagedRequest cleans up and advances surviving head (both awake and asleep) or clears empty queue.
    resetEnv(d, true);
    setupSwap(rStaged, &gSurf, 512);
    setupSwap(rLatched, &gSurf, 514);
    d.queue = {&rLatched};
    d.validate(&rLatched);
    d.validate(&rStaged);
    d.stagedRequest = &rStaged;
    d.stagedSlot = 1;
    d.stagedReady = false;
    d.transferred = true;
    d.fenceFor = &rStaged;
    d.advanceStagedFence(); // awake: orphan cleaned, surviving rLatched kicked and submitted!
    assert(!d.stagedRequest && !d.isValidated(&rStaged) && !d.fenceFor && d.latchRequest == &rLatched);
    resetEnv(d, true);
    setupSwap(rStaged, &gSurf, 512);
    setupSwap(rLatched, &gSurf, 514);
    d.queue = {&rLatched};
    d.validate(&rLatched);
    d.stagedRequest = &rStaged;
    d.stagedSlot = 1;
    d.stagedReady = false;
    d.transferred = true;
    d.fenceFor = &rStaged;
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    gWakeResult = false;
    d.stampSleepParkDeadline(&rStaged);
    d.advanceStagedFence(); // asleep: stale orphan key replaced by surviving rLatched and poll armed!
    assert(!d.stagedRequest && !d.fenceFor && !d.transferred && d.pendingQueueKick && d.sleepParkKey.request == &rLatched && d.suspendedPollArmed);
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
    d.queue.clear();
    d.stagedRequest = &rStaged;
    d.stagedSlot = 1;
    d.stagedReady = false;
    d.transferred = true;
    d.fenceFor = &rStaged;
    d.advanceStagedFence();
    assert(!d.stagedRequest && !d.fenceFor && !d.transferred && !d.sleepParkKey.request && !d.sleepParkSince);

    // Non-sleep standby parking (sheng_system_sleeping==0) must NOT stamp a sleep-park expiry deadline;
    // entering platform sleep later starts the 50 ms countdown on the next poll.
    resetEnv(d);
    setupSwap(rSleep, &gSurf, 508);
    d.queue = {&rSleep};
    d.validate(&rSleep);
    d.standbyRequested = true;
    d.parkPendingKickIfWork();
    assert(d.pendingQueueKick && !d.sleepParkKey.request && !d.sleepParkSince && d.reslotSince(&rSleep) == 0);
    gNow += 60000000ull; d.latchTick();
    assert(d.pendingQueueKick && gCompleted.empty());
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    const unsigned armsLate0 = d.timer.arms;
    d.latchTick();
    assert(d.pendingQueueKick && d.sleepParkKey.request == &rSleep && d.sleepParkSince != 0 && d.reslotSince(&rSleep) == 0);
    assert(gCompleted.empty() && d.timer.arms > armsLate0 && d.timer.lastUs == 10000);
    gNow += 50000000ull; d.latchTick();
    assert(!d.pendingQueueKick && !d.sleepParkKey.request && !d.sleepParkSince);
    assert(gCompleted.size() == 1 && gCompleted[0] == &rSleep && gCompletedTimes[0] == 0);
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
    std::puts("PASS dedicated sleep-park expiry (validated, evicted, reuse, WillNotSleep blank, preemption, orphan, no-starvation, non-sleep)");
}

static void testMappedUbwcSubmission() {
    Display d;
    resetEnv(d, false);
    auto ops = gOps;
    ops.canScanout = [](void *, const native_dpu::LayerDesc *l, uint32_t) {
        assert(l->ubwc.active); gDecoderReady = false; return true;
    };
    assert(native_dpu_register_backend(&ops) == 0);
    assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
    uint64_t pages[8192] = {};
    d.directPages = pages;
    IOMemoryDescriptor companion;
    companion.len = 4096 + 512 * 50;
    companion.physical = 0x64000000;
    gCompanion = &companion;
    gUbwcCompanions[gMem.physical] = &companion;
    const int k = d.directSlot(&gSurf, &gMem);
    assert(k >= 0);
    auto &slot = d.directSlots[k];
    assert(slot.ubwc.active && slot.compMemory == &companion && slot.physical == companion.physical);
    assert(slot.mappedBackendGen == d.backendStartedGen && slot.mappedActivationSeq == d.backendActivationSeq);
    OriginalLegacySwapRequest req;
    setupSwap(req, &gSurf);
    assert(d.gpuWrote(&req, &slot, nullptr) && gLastFence.first == companion.physical);
    assert(d.flip(slot.iova, 400, &slot, &req, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::NeedsReslot);
    assert(!gDecoderReady && !gB.presentCalls && !gPendingSubmitSlotMask);
    gDecoderReady = true;
    ++slot.mappedActivationSeq;
    assert(d.flip(slot.iova, 400, &slot, &req, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::NeedsReslot);
    assert(gDecoderReady && !gB.presentCalls);
    --slot.mappedActivationSeq; ++slot.mappedBackendGen;
    assert(d.flip(slot.iova, 400, &slot, &req, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::NeedsReslot);
    assert(gDecoderReady && !gB.presentCalls);
    native_dpu_unregister_backend(&ops);
    d.backendActive = false; d.backendOwned = false;
    matchHook = nullptr;
    assert(acquireHook);
    assert(d.flip(0x20000000, 400, &d.directSlots[0], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::NeedsReslot);
    assert(!d.regs[Display::kCtlFlush / 4] && !d.regs[(Display::kVig[0] + 0x14) / 4]);
    companion.complete(); companion.release(); gMem.complete(); gMem.release(); gSurf.release();
    std::puts("PASS mapped UBWC identity, decoder loss after layout validation, missing companion matcher");
}

static void testDirectRestart() {
    Display d;
    resetEnv(d, false);
    d.latchTimer = nullptr;
    d.mdp = nullptr;
    regsMap.va = reinterpret_cast<uint8_t *>(d.regs);
    Timer timers[2];
    for (auto &timer : timers) {
        Timer::next = &timer;
        d.startDirect();
        auto *pages = d.directPages;
        assert(pages && d.directPagesCap == native_dpu::kMaxSlotPages && d.mdp == d.regs);
        assert(regsMap.refs == 2 && d.loop.addedCount() == 1);
        d.startDirect();
        assert(d.directPages == pages && d.loop.addedCount() == 1 && regsMap.refs == 2);
        d.shutdownDirect();
        assert(!d.mdpMap && !d.mdp && !d.directPages && !d.directPagesCap && !d.latchTimer);
        assert(!allocatedBytes && !d.loop.addedCount() && regsMap.refs == 1 && !timer.refs);
    }
    Timer::next = nullptr;
    d.startDirect(); // timer allocation failed
    assert(!d.mdpMap && !d.directPages && !allocatedBytes && regsMap.refs == 1);
    d.releaseDirectResources();
    std::puts("PASS R2-m1 direct map and page buffer release, restart and allocation rollback");
}

static void testDeferredPoolPromotion() {
    for (unsigned point = 0; point < 3; ++point) {
        const bool atWake = point != 0;
        Display d;
        resetEnv(d, true, false);
        Display::MultiLayerState layers;
        layers.slotMask = 1u << 8;
        d.promoteOnStart = &layers;
        d.backendStartDeferred = true;
        d.directPagesCap = native_dpu::kMaxSlotPages;
        std::vector<uint64_t> pages(d.directPagesCap);
        d.directPages = pages.data();
        if (atWake) {
            d.displayAwakeConfirmed = false;
            __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
            gWakeSetsMmioReady = true;
        }
        if (point == 2) {
            // Wake with no provider. A deferred activation becomes eligible
            // in flip() after the legacy frame has already been taken.
            duringWake = [] { native_dpu_unregister_backend(&gOps); };
            beforeFlip = [&] {
                assert(native_dpu_register_backend(&gOps2) == 0);
                d.backendStartDeferred = true;
            };
        }
        OriginalLegacySwapRequest r; setupSwap(r, &gSurf);
        d.queue = {&r}; d.validate(&r); d.kickSwapQueue();
        beforeFlip = nullptr;
        assert(d.ml == &layers && d.promotedKicks == 1 && d.directSlotCalls == unsigned(atWake));
        assert(!gB.presentCalls && !d.latchRequest && !gCopyCalls && gCompleted.empty());
        assert(d.mapDirectSlot(&gSurf, &gMem) == 8 && layers.slots[8].memory == &gMem);
        for (auto &slot : d.directSlots) if (slot.surface)
            slot.backing().release();
        layers.slots[8].backing().release();
        assert(!gMem.wires);
        native_dpu_unregister_backend(point == 2 ? &gOps2 : &gOps);
    }
    std::puts("PASS R2-M1 deferred startup redispatches through the high-slot pool before any legacy reslot");
}

static void testLegacyPreemptionBudget() {
    Display d;
    resetEnv(d);
    OriginalLegacySwapRequest desktop, cursor;
    setupSwap(desktop, &gSurf, 901); setupSwap(cursor, &gSurf, 902);
    d.queue = {&desktop}; d.validate(&desktop);
    gB.unlatched = true;
    d.kickSwapQueue();
    const auto start = d.reslotSince(&desktop);
    assert(d.backendFlipDeferred && start == gNow);
    gNow += 49000000;
    d.queue.insert(d.queue.begin(), &cursor);
    d.validate(&cursor);
    d.latchTick();
    assert(d.backendFlipRequest == &cursor && d.reslotSince(&cursor) == gNow);
    assert(d.isValidated(&desktop) && d.reslotSince(&desktop) == start);
    gB.unlatched = false;
    d.latchTick();
    assert(d.latchRequest == &cursor);
    gNow += 1000000;
    gB.latched = true;
    d.latchTick();
    assert(gCompleted.size() == 2 && gCompleted[0] == &cursor && gCompletedTimes[0]);
    assert(gCompleted[1] == &desktop && !gCompletedTimes[1] && !d.reslotSince(&desktop));
    std::puts("PASS R2-M7 deferred legacy preemption preserves the first deadline");
}

static void testStickyLayerFences() {
    Display d;
    resetEnv(d, false);
    Display::MultiLayerState layers;
    d.ml = &layers;
    legacyHook = nullptr;
    assert(!surfHook && !bothHook && !detailHook && !legacyHook);
    OriginalLegacySwapRequest r; setupSwap(r, &gSurf);
    int slots[2] = {0, 1};
    for (int k : slots) {
        layers.slots[k].physical = gMem.physical + k * 4096u;
        layers.slots[k].pages = 1;
    }
    assert(d.gpuWroteLayers(&r, slots, 2));
    assert(native_dpu_register_backend(&gOps) == 0);
    d.refreshFrameBackend();
    gIssued = 15; gRetired = 14;
    assert(!d.gpuWroteLayers(&r, slots, 2) && d.fenceCaptured && d.fenceTarget == 15);
    gOps2.querySurfaceFences = nullptr;
    assert(native_dpu_register_backend(&gOps2) == 0);
    d.refreshFrameBackend();
    assert(gBackendFenceRequired && !d.gpuWroteLayers(&r, slots, 2));
    assert(!d.fenceCaptured && d.fenceFor == &r && d.fenceTimer->lastUs == 500 && !gB2.presentCalls);
    assert(native_dpu_register_backend(&gOps) == 0);
    d.refreshFrameBackend();
    gIssued = 24; gRetired = 15;
    assert(!d.gpuWroteLayers(&r, slots, 2) && d.fenceTarget == 24);
    gRetired = 24;
    assert(d.gpuWroteLayers(&r, slots, 2));
    native_dpu_unregister_backend(&gOps);
    std::puts("PASS R2-M9 sticky fence requirement survives unfenced replacement and recaptures on return");
}

static void testDelayedVblank() {
    IOInterruptEventSource first, replacement;
    const uint64_t a = installVblank(&first);
    assert(a && gIrq && gCookie);
    const auto delayed = gIrq;
    void *const saved = gCookie;
    delayed(saved);
    assert(first.interrupts == 1);
    const uint64_t b = installVblank(&replacement);
    assert(b && a != b && gCookie != saved);
    assert(armVblankFor(b, true) && gVblankArmed);
    assert(!armVblankFor(a, false) && gVblankArmed);
    removeVblank(a);
    assert(gVblankArmed);
    delayed(saved);
    assert(first.interrupts == 1 && replacement.interrupts == 0);
    gIrq(gCookie);
    assert(replacement.interrupts == 1);
    removeVblank(b);
    assert(!gIrq && !gCookie);
    assert(!gVblankArmed && !armVblankFor(b, true));
    gRegisterResult = -1;
    assert(!installVblank(&first) && !gVblankOwner && !gVblankSource);
    gRegisterResult = 0;
    delayed(saved);
    assert(first.interrupts == 1 && replacement.interrupts == 1);
}
// Keep large simulated register files out of main's sanitizer stack frame.
__attribute__((noinline)) static void testDisplayHandoffs() {
    testCopyOnlyAfterProgrammedStop();
    testRawFirstProviderAtWake();
    testGpuBootWriter();
    testGpuDesktopCommit();
    testRetirementDuringValidation(false);
    testRetirementDuringValidation(true);
    testNonOwnerTeardown(true, true);
    for (bool mode : {false, true}) {
        testGpuMappingWithdrawal(mode);
        testGpuMappingFailure(mode);
        testGpuOwnerExit(mode);
        testGpuClientClose(mode);
        testDetachDuringCopy(mode);
        testScaledProviderDuringMap(mode);
        testRejectedCopyPreservesBootState(mode);
        for (auto point : {CancelPoint::Offered, CancelPoint::Mapping, CancelPoint::Delivered, CancelPoint::Completing})
            testGpuOfferCancellation(point, mode);
        testScaledProviderAtWake(mode);
        testFenceOnlyProvider(mode);
        testProducerRetirement(mode);
        testRoutingAfterStop(mode);
        testNonOwnerTeardown(mode);
        testStagedHandoff(mode);
        testSnapshotHandoff(mode);
    }
}
__attribute__((noinline)) static void testBackendLifecycle() {
    for (bool mode : {false, true}) {
        testProviderStartupGap(mode);
        testDelayedRawConfirmation(mode, false);
        testDelayedRawConfirmation(mode, true);
        testDisplacedMapping(mode);
        testExhaustedRetiringSlots(mode);
    }
    testNullStopRetirement();
    testRawFlipDuringRetirement();
    testDirectProducerReplacement();
    testRetiringSlotMapping();
    testSlotClaimDuringPrepare();
    testDelayedVblank();
    testCopyOnlyProducerSync();
    testAbsoluteDeadlines();
    testMappedUbwcSubmission();
    testGenerationRetirement();
    testCallbackPins();
    testLatchPublicationBarrier();
    testExclusiveActivationAndStop();
    testProtectionHandoffs();
}
// Keep large synthetic MMIO register files in separate ASan stack frames.
__attribute__((noinline)) static void testFlipRegressions() {
    testFlipOutcomesAndPendingStride();
    testLinearFallbackTimeoutAndBootConfirm();
    testKickOnceBusyRetryAndCompletionReports();
    testDeadlineBeforeSubmitAndFailedReportSuppression();
    testTimeoutRetirementDisabled();
    testSuspendedConfirmResumeAndTimeout();
    testPmOffParksQueuedAndReadyStagedUntilWake();
    testRealStagingAndNoWakeOnFenceAndSnapshotEnd();
    testConcurrentSeqlockWritersAndReplacement();
    testStopAndStartDirectProtectionAndAsleepStart();
    testBlankSinglePreFillCopyPreFillAndSupersededBoot();
    testCopyBootTimeoutCancelAndBootScanoutUncertain();
    testStaleFenceWakeAndBootConfirmSurvivesAndSnapshotCancel();
    testRound5OrderingParkingEmptyQueueCopyPrefillAndRestoredRegressions();
    testRound6AllBlockingImportantAndRestoredGaps();
    testRound7UnifiedStateMachinesAndInvariants();
    testRound8Regressions();
    testRound9Regressions();
    testRound10Regressions();
    // Round 12 regressions: authoritative pending-stop ownership, cross-display retiring keys,
    // coherent retiring reader, reslot fence cleanup, ordinary full-screen CPU fallback fencing,
    // and UBWC companion mismatch rejection on raw linear fallback.
    {
        Display d;

        // R12-B1: Concurrent pending-stop consumers execute stop() EXACTLY ONCE, and ensureBackendStarted()
        // never starts while a concurrent stop is in Draining state!
        resetEnv(d, false);
        static std::atomic<bool> inStop{false};
        static std::atomic<bool> releaseStop{false};
        static std::atomic<unsigned> concurrentStopCount{0};
        static NativeDpuBackendOps slowStopOps = {};
        slowStopOps = gOps;
        inStop.store(false, std::memory_order_release);
        releaseStop.store(false, std::memory_order_release);
        concurrentStopCount.store(0, std::memory_order_release);
        slowStopOps.stop = [](void *) {
            concurrentStopCount.fetch_add(1u, std::memory_order_acq_rel);
            inStop.store(true, std::memory_order_release);
            while (!releaseStop.load(std::memory_order_acquire)) std::this_thread::yield();
        };
        assert(native_dpu_register_backend(&slowStopOps) == 0);
        gBackendActivationSeq = 0;
        assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
        assert(d.backendActivationSeq == 1);
        const uint64_t g12 = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
        assert(enqueuePendingBackendStop(&slowStopOps, g12, 1) == EnqueueStopStatus::Enqueued);
        std::thread drainer1([]() { (void)drainPendingBackendStops(true); });
        while (!inStop.load(std::memory_order_acquire)) std::this_thread::yield();
        // While drainer1 holds Draining, drainer2 sees Contended and ensureBackendStarted() refuses to start!
        assert(drainPendingBackendStops(true) == DrainStopStatus::Contended);
        d.backendActive = false; d.backendStartedGen = 0;
        assert(d.ensureBackendStarted() == Display::BackendStartStatus::Contended);
        assert(!d.backendActive);
        releaseStop.store(true, std::memory_order_release);
        drainer1.join();
        drainHostThreadCalls();
        assert(concurrentStopCount.load(std::memory_order_acquire) == 1u);
        assert(!hasPendingBackendStopFor(&slowStopOps));
        assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);

        // R12-B2: Unregistering while asleep clears pending stop so subsequent register/wake NEVER touches freed ops!
        resetEnv(d, false);
        static std::atomic<unsigned> freedStopCalls{0};
        freedStopCalls.store(0, std::memory_order_release);
        static NativeDpuBackendOps shortLivedOps = {};
        shortLivedOps = gOps;
        shortLivedOps.stop = [](void *) { freedStopCalls.fetch_add(1u, std::memory_order_acq_rel); };
        assert(native_dpu_register_backend(&shortLivedOps) == 0);
        gBackendActivationSeq = 0;
        assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
        assert(d.backendActivationSeq == 1);
        const uint64_t gShort = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
        assert(enqueuePendingBackendStop(&shortLivedOps, gShort, 1) == EnqueueStopStatus::Enqueued);
        __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        const auto aborts = gAbortedBackendStops;
        native_dpu_unregister_backend(&shortLivedOps);
        assert(gAbortedBackendStops == aborts + 1);
        assert(!hasPendingBackendStopFor(&shortLivedOps));
        assert(freedStopCalls.load(std::memory_order_acquire) == 0u);
        // Wake + register new backend -> freed ops is never called!
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        assert(native_dpu_register_backend(&gOps) == 0);
        assert(drainPendingBackendStops(true) == DrainStopStatus::Ok);
        assert(freedStopCalls.load(std::memory_order_acquire) == 0u);

        // R12-B3: Reslot timeout clears fence identity even after backendFlipDeferred is false;
        // reusing the same request address starts with a clean fence state.
        resetEnv(d, true);
        OriginalLegacySwapRequest rReslot; setupSwap(rReslot, &gSurf, 1203);
        d.queue = {&rReslot}; d.validate(&rReslot);
        d.reslotSince(&rReslot, gNow);
        d.fenceFor = &rReslot; d.fenceTarget = 42; d.fenceCaptured = true; d.fenceMemory = &gMem;
        gNow += 60000000ull; // cross 50 ms deadline while fencing after reslot!
        d.kickSwapQueue();
        assert(d.fenceFor == nullptr && d.fenceTarget == 0 && !d.fenceCaptured && d.fenceMemory == nullptr);
        assert(!d.reslotSince(&rReslot) && gCompleted.size() == 1 && gCompletedTimes[0] == 0);

        // R12-B5: Ordinary full-screen BGRA with directSlot()==-1 AND ordinary full-screen half-float
        // both fence cpuSource=memory before CPU copy!
        resetEnv(d, true);
        d.ensureBackendStarted();
        d.directOn = true; d.directBoot = true; d.gpuReady = false;
        d.failSecondDirectSlot = true; d.directSlotCalls = 1; // force directSlot()==-1 on ordinary BGRA
        OriginalLegacySwapRequest rB5bgra; setupSwap(rB5bgra, &gSurf, 1205);
        d.queue = {&rB5bgra}; d.validate(&rB5bgra);
        const unsigned fqBgra = gB.fenceQueryCalls;
        d.kickSwapQueue();
        assert(d.gpuWroteCalls >= 1 && gB.fenceQueryCalls > fqBgra && d.transferred && gCopyCalls == 0);
        assert(d.lastFencePhys == reinterpret_cast<uint64_t>(&gMem));

        resetEnv(d, true);
        d.ensureBackendStarted();
        d.directOn = true; d.directBoot = true; d.gpuReady = false;
        gSurfaceFormat = 0x52476841u; gSurfaceStride = 800; // RGhA half-float (8 bpp)
        OriginalLegacySwapRequest rB5half; setupSwap(rB5half, &gSurf, 1206);
        d.queue = {&rB5half}; d.validate(&rB5half);
        const unsigned fqHalf = gB.fenceQueryCalls;
        d.kickSwapQueue();
        assert(d.gpuWroteCalls >= 1 && gB.fenceQueryCalls > fqHalf && d.transferred && gCopyCalls == 0);
        assert(d.lastFencePhys == reinterpret_cast<uint64_t>(&gMem));

        // R12-B6: Cross-display retiring-key ownership: Display A stops unconfirmed, Display B
        // publishes its first pending slot -> A's retiring keys STAY busy; B confirms latch -> A's keys released!
        resetEnv(d, true);
        Display dA; dA = d; dA.displayId = __atomic_add_fetch(&gNextDisplayId, 1ull, __ATOMIC_RELAXED);
        dA.directSlots[1].anchorPhysical = 0x88000000ull; dA.directSlots[1].physical = 0x88000000ull;
        dA.shownSlot = 1; dA.directBoot = false;
        dA.publishProtectedScanoutState();
        // Display A stops while asleep -> unconfirmed scanout promoted to gRetiringKeys with ownerDisplayId=dA.displayId
        dA.applyPowerStateLocked(0);
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        dA.runProductionStopRevoke();
        assert(native_dpu_scanout_busy(0x88000000ull));
        // New Display B starts and publishes its first unconfirmed pending slot (different displayId!)
        Display dB; dB = d; dB.displayId = __atomic_add_fetch(&gNextDisplayId, 1ull, __ATOMIC_RELAXED);
        dB.directSlots[2].anchorPhysical = 0x89000000ull; dB.directSlots[2].physical = 0x89000000ull;
        dB.shownSlot = -1; dB.pendingSlot = 2; dB.unconfirmedSlotMask = 0;
        dB.slotSubmission = ++gScanoutSubmission;
        dB.publishProtectedScanoutState();
        assert(native_dpu_scanout_busy(0x88000000ull)); // Display A's unconfirmed scanout STILL protected!
        assert(native_dpu_scanout_busy(0x89000000ull)); // Display B's pending slot protected!
        // Display B confirms replacement frame -> now A's old retiring key is released!
        assert(dB.publishProtectedScanoutState(Display::ConfirmedScanout::Slot));
        assert(dB.shownSlot == 2 && dB.pendingSlot == -1);
        assert(!native_dpu_scanout_busy(0x88000000ull));
        assert(native_dpu_scanout_busy(0x89000000ull));

        // R12-I4: Coherent retiring-key seqlock reader under writer contention returns busy + unlock notifies!
        resetEnv(d, false);
        const uint64_t rseq = lockRetiringKeys();
        const unsigned relBefore = __atomic_load_n(&gScanoutReleasedCalls, __ATOMIC_RELAXED);
        assert(native_dpu_scanout_busy(0x91000000ull)); // contended -> conservative busy
        assert(__atomic_load_n(&gRetiringReaderContended, __ATOMIC_ACQUIRE) != 0u);
        unlockRetiringKeys(rseq);
        assert(__atomic_load_n(&gScanoutReleasedCalls, __ATOMIC_RELAXED) == relBefore + 1u);
        assert(!native_dpu_scanout_busy(0x91000000ull));

        // R12-I7 + R12-M1: Populated gUbwcCompanions rejects raw linear fallback with NeedsReslot!
        resetEnv(d, false);
        d.backendActive = false; d.backendOwned = false;
        d.directSlots[1].anchorPhysical = 0x92000000ull; d.directSlots[1].physical = 0x92000000ull;
        d.directSlots[1].ubwc.active = false;
        static IOMemoryDescriptor compDesc;
        gUbwcCompanions[0x92000000ull] = &compDesc;
        assert(d.flip(0x20000000u, 400, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) == Display::FlipOutcome::NeedsReslot);
        assert(d.regs[Display::kCtlFlush / 4] == 0);
        gUbwcCompanions.clear();

        std::puts("PASS stop claims, reslot cleanup, CPU fence routing, handoff, contention and companion refusal");
    }
}
static void testSleepReplaceAndWakeRecovery() {
    Display d;
    resetEnv(d, true, true);
    std::memset(native_legacy_sleep_stats, 0, sizeof(native_legacy_sleep_stats));
    std::memset(native_legacy_swapstat, 0, sizeof(native_legacy_swapstat));
    gB.latched = true;
    gB.busyResult = false;
    gWakeResult = true;
    gWakeSetsMmioReady = true;
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);

    // Put a UBWC companion desktop surface on screen (layer 0, !ml dpu-layers=1).
    static IOMemoryDescriptor compDesc;
    compDesc.physical = 0xa503b0000ull;
    compDesc.len = 256u * 1024u;
    gMem.physical = 0x90000000ull;
    gUbwcCompanions[gMem.physical] = &compDesc;
    gCompanion = &compDesc;
    gB.busyResult = true;
    OriginalLegacySwapRequest desk;
    setupSwap(desk, &gSurf, 901, true);
    d.queue = {&desk}; d.validate(&desk, false);
    d.kickSwapQueue();
    assert(d.latchRequest == &desk && d.hasBackendLayout);
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(d.shownSlot >= 0 && native_dpu_scanout_busy(compDesc.physical));

    // 1. Unauthorized pre-sleep replace fails closed (missing weak import in absent build, or mismatched gen).
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    const unsigned pres0 = gB.presentCalls;
    if (!&sheng_display_standby_sleep_replace_gen) {
        assert(!d.prepareSleepReplace(3u));
        assert(gB.presentCalls == pres0 && native_dpu_scanout_busy(compDesc.physical));
        gUbwcCompanions.clear();
        std::puts("PASS P1 weak-import-absent prepareSleepReplace fails closed without MMIO");
        return;
    }
    __atomic_store_n(&gSleepReplaceGen, 0u, __ATOMIC_RELEASE);
    assert(!d.prepareSleepReplace(3u));
    __atomic_store_n(&gSleepReplaceGen, 4u, __ATOMIC_RELEASE);
    assert(!d.prepareSleepReplace(3u));
    assert(gB.presentCalls == pres0 && native_dpu_scanout_busy(compDesc.physical));

    // 2. expireParkedReslot must NOT race when sleepReplaceActive is set; pendingSwapFailed stays honest.
    OriginalLegacySwapRequest parked;
    setupSwap(parked, &gSurf, 902, true);
    d.queue = {&parked}; d.validate(&parked, false);
    d.parkPendingKickIfWork();
    gNow += 60000000ull;
    d.sleepReplaceActive = true;
    assert(!d.expireParkedReslot());
    d.sleepReplaceActive = false;
    assert(d.expireParkedReslot());
    assert(gCompleted.size() == 2 && gCompletedTimes.back() == 0 && gCollectRcs.back() == kIOReturnUnsupported);
    assert(native_legacy_sleep_stats[7] >= 1u);

    // 3. Sleep-aborted blank swap does NOT increment swapstat[8] (blank), only sleep_stats[6].
    OriginalLegacySwapRequest blankReq;
    setupSwap(blankReq, nullptr, 903, true);
    d.queue = {&blankReq}; d.validate(&blankReq, true);
    const uint32_t blankBefore = native_legacy_swapstat[8];
    const uint64_t abortBlankBefore = native_legacy_sleep_stats[6];
    gWakeResult = false;
    d.kickSwapQueue();
    assert(native_legacy_swapstat[8] == blankBefore);
    assert(native_legacy_sleep_stats[6] == abortBlankBefore + 1u);
    gWakeResult = true;

    // 4. Snapshot pin blocks pre-sleep replace safely, keeping protection intact.
    d.bootScanoutUncertain = false;
    assert(d.snapshotPin.begin(d.shownSlot, &gMem));
    __atomic_store_n(&gSleepReplaceGen, 5u, __ATOMIC_RELEASE);
    assert(!d.prepareSleepReplace(5u));
    assert(d.sleepRecoveryNeeded && !d.sleepReplaceActive && native_dpu_scanout_busy(compDesc.physical));
    d.snapshotPin.end();
    __atomic_store_n(&gSleepReplaceGen, 0u, __ATOMIC_RELEASE);

    // 5. Authorized pre-sleep replace with missing powerstate 0 succeeds once latched, frees writer,
    //    and does NOT mark wake frame confirmed.
    advanceWakeDisplayCycle(true, 21u);
    gB.pollCalls = 0; gB.autoLatchAfter = 2; gB.latched = false;
    __atomic_store_n(&gSleepReplaceGen, 6u, __ATOMIC_RELEASE);
    assert(d.prepareSleepReplace(6u));
    gB.autoLatchAfter = 0;
    __atomic_store_n(&gSleepReplaceGen, 0u, __ATOMIC_RELEASE);
    assert(d.directBoot && !d.sleepRecoveryNeeded && !d.sleepReplaceActive && !d.hasBackendLayout);
    assert(d.needsFullRedrawAfterWake);
    gB.busyResult = false;
    assert(!native_dpu_scanout_busy(compDesc.physical));
    assert(!Display::hasConfirmedWakeFrameForGen(&d, 21u));

    // 6. Failed/timed-out pre-sleep replace retains protection; wake recovery replaces & confirms wake gen.
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    OriginalLegacySwapRequest desk2;
    setupSwap(desk2, &gSurf, 904, true);
    d.queue = {&desk2}; d.validate(&desk2, false);
    gB.busyResult = true; gB.latched = true; gB.autoLatchAfter = 0;
    d.kickSwapQueue();
    assert(d.latchRequest == &desk2);
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(!d.directBoot && d.shownSlot >= 0 && native_dpu_scanout_busy(compDesc.physical));
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    gB.latched = false; gB.autoLatchAfter = 0;
    __atomic_store_n(&gSleepReplaceGen, 7u, __ATOMIC_RELEASE);
    assert(!d.prepareSleepReplace(7u));
    __atomic_store_n(&gSleepReplaceGen, 0u, __ATOMIC_RELEASE);
    assert(d.sleepRecoveryNeeded && d.unconfirmedSlotMask != 0u && native_dpu_scanout_busy(compDesc.physical));
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    gB.pollCalls = 0; gB.autoLatchAfter = 1; gB.latched = true;
    d.noteSystemWakeRecovery(22u, false);
    gB.autoLatchAfter = 0;
    assert(!d.postWakeReplaceRequired && !d.sleepRecoveryNeeded && d.directBoot);
    // R3/R4 M16: the inherited pre-sleep boot flip (wakeGen=21u) must NOT confirm wakeGen=22u,
    // and the already-black shortcut preserves original provenance instead of crediting 22u.
    assert(!Display::hasConfirmedWakeFrameForGen(&d, 22u, false));
    assert(!Display::hasConfirmedWakeFrameForGen(&d, 21u));
    gB.busyResult = false;
    assert(!native_dpu_scanout_busy(compDesc.physical));
    d.postWakeReplaceRequired = true; d.unconfirmedSlotMask = 0u;
    assert(d.runBootBlackReplace(0u, false));
    assert(!Display::hasConfirmedWakeFrameForGen(&d, 22u, false));
    assert(!Display::hasConfirmedWakeFrameForGen(&d, 22u, true));

    // 7. Order B: powerstate 0 before WillSleep + companion-absent !ml returns kInvalidLayerLayout (never -1).
    d.applyPowerStateLocked(0);
    assert(!Display::hasConfirmedWakeFrameForGen(&d, 22u, false));
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gSleepReplaceGen, 8u, __ATOMIC_RELEASE);
    assert(d.prepareSleepReplace(8u));
    __atomic_store_n(&gSleepReplaceGen, 0u, __ATOMIC_RELEASE);
    d.applyPowerStateLocked(1);
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    uint64_t pages[256] = {};
    d.directPages = pages; d.directPagesCap = 256;
    d.hasBackendLayout = true;
    acquireHook = [](uint64_t, IOMemoryDescriptor **, uint32_t *, uint32_t *, uint32_t *, uint32_t *) { return false; };
    queryUbwcHook = [](uint64_t, uint32_t *, uint32_t *, uint32_t *, uint32_t *) { return true; };
    assert(d.mapDirectSlot(&gSurf, &gMem) == Display::kInvalidLayerLayout && !d.hasBackendLayout);

    // 8. R1 M9 end-to-end !ml companion refusal: normal direct, gpuBypass, and bootCallerResuming/!nativeFull
    //    never fall through to copying the anchor as linear.
    gCopyCalls = 0; gGpuOfferCalls = 0; gGpuOfferAccept = false;
    d.directSlots[0] = {}; d.directSlots[1] = {}; d.shownSlot = -1; d.pendingSlot = -1; d.directBoot = true;
    d.bootScanoutUncertain = false; d.unconfirmedSlotMask = 0; d.transferred = false; d.hasBackendLayout = true;
    d.queue.clear();
    OriginalLegacySwapRequest refusedDirect, refusedBypass, refusedPartial;
    setupSwap(refusedDirect, &gSurf, 910, true);
    d.queue = {&refusedDirect}; d.validate(&refusedDirect, false);
    const size_t compBeforeM9 = gCompleted.size();
    d.kickSwapQueue();
    assert(gCopyCalls == 0 && gGpuOfferCalls == 0 && !d.transferred);
    assert(gCompleted.size() == compBeforeM9 + 1 && gCompleted.back() == &refusedDirect && gCompletedTimes.back() == 0);

    setupSwap(refusedBypass, &gSurf, 911, true);
    d.queue = {&refusedBypass}; d.validate(&refusedBypass, false);
    d.gpuBypassRequest = &refusedBypass;
    d.kickSwapQueue();
    assert(gCopyCalls == 0 && gGpuOfferCalls == 0 && !d.transferred);
    assert(gCompleted.size() == compBeforeM9 + 2 && gCompleted.back() == &refusedBypass && gCompletedTimes.back() == 0);
    d.gpuBypassRequest = nullptr;

    setupSwap(refusedPartial, &gSurf, 912, false);
    d.queue = {&refusedPartial}; d.validate(&refusedPartial, false);
    d.kickSwapQueue();
    assert(gCopyCalls == 0 && gGpuOfferCalls == 0 && !d.transferred);
    assert(gCompleted.size() == compBeforeM9 + 3 && gCompleted.back() == &refusedPartial && gCompletedTimes.back() == 0);

    queryUbwcHook = nullptr;
    acquireHook = acquireCompanion;
    d.directPages = nullptr;
    gUbwcCompanions.clear();

    // 9. R1 B2: real timer-driven async null-request post-wake confirmation with ml == nullptr clears
    //    transferred and advances the queued desktop frame; busy-expiration also clears transferred.
    d.ml = nullptr;
    d.directOn = true; d.directBoot = false; d.shownSlot = 0; d.pendingSlot = -1;
    d.bootPreFilledBlack = false; d.bootScanoutUncertain = false; d.unconfirmedSlotMask = 0;
    d.panelPowerOff = false; d.standbyRequested = false; d.transferred = false;
    d.backendBootConfirmPending = false; d.backendFlipDeferred = false; d.latchRequest = nullptr;
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    d.noteSystemWakeRecovery(23u, false);
    assert(d.postWakeReplaceRequired && !d.transferred);
    OriginalLegacySwapRequest afterWake;
    setupSwap(afterWake, &gSurf, 920, true);
    d.queue = {&afterWake}; d.validate(&afterWake, false);
    // R1 M3: 5 consecutive 10 ms suspended polls while MMIO is unavailable keep rearming latchTimer.
    const bool restoreWakeReady = gWakeSetsMmioReady;
    gWakeSetsMmioReady = false;
    const unsigned m3Arms0 = d.latchTimer->arms;
    for (int i = 0; i < 5; ++i) {
        gNow += 10000000ull;
        d.latchTick();
        assert(d.suspendedPollArmed && d.latchTimer->arms == m3Arms0 + unsigned(i + 1));
    }
    gWakeSetsMmioReady = restoreWakeReady;
    // MMIO becomes ready, backend accepts boot flip unlatched -> Deferred (transferred = true, postWakeAttemptInFlight = true).
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    gB.unlatched = false; gB.latched = false; gB.autoLatchAfter = 0; gB.busyResult = true;
    d.latchTick();
    assert(d.postWakeReplaceRequired && d.backendBootConfirmPending && d.transferred && d.postWakeAttemptInFlight);
    gNow += 1000000ull; d.latchTick();
    assert(d.postWakeReplaceRequired && d.transferred);
    // Async latch completes -> clears transferred, clears postWakeReplaceRequired, confirms wake gen 23u (recovery), kicks afterWake!
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(!d.postWakeReplaceRequired && !d.postWakeAttemptInFlight);
    assert(Display::hasConfirmedWakeFrameForGen(&d, 23u, false));
    assert(!Display::hasConfirmedWakeFrameForGen(&d, 23u, true));
    assert(d.latchRequest == &afterWake && d.transferred);
    // Complete afterWake -> confirms real desktop bit!
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(d.shownSlot >= 0 && !d.transferred);
    assert(Display::hasConfirmedWakeFrameForGen(&d, 23u, true));

    // Null-request busy-expiration clears transferred and retains postWakeReplaceRequired for retry.
    d.directBoot = false; d.bootPreFilledBlack = false; d.shownSlot = 0; d.pendingSlot = -1;
    d.postWakeReplaceRequired = true; d.postWakeReplaceRetryAfter = 0; d.postWakeAttemptInFlight = false;
    gB.unlatched = true; gB.latched = false;
    d.queue.clear();
    assert(d.stepPostWakeReplaceLocked());
    assert(d.backendFlipDeferred && d.backendFlipBoot && !d.backendFlipRequest && d.transferred && d.postWakeAttemptInFlight);
    const uint64_t s5BeforeB2 = native_legacy_sleep_stats[5];
    gNow += 60000000ull;
    d.latchTick();
    assert(!d.backendFlipDeferred && !d.transferred && !d.postWakeAttemptInFlight && d.postWakeReplaceRequired);
    assert(native_legacy_sleep_stats[5] == s5BeforeB2 + 1u && d.suspendedPollArmed);
    gB.unlatched = false; gB.latched = true;

    // 10. R1 M1: reentrant prepareSleepReplace leaves outer ownership intact, and revoked sleep_replace_gen fails closed.
    d.sleepReplaceActive = true; d.activeSleepReplaceGen = 19u;
    __atomic_store_n(&gSleepReplaceGen, 19u, __ATOMIC_RELEASE);
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    assert(!d.prepareSleepReplace(19u));
    assert(d.sleepReplaceActive && d.activeSleepReplaceGen == 19u);
    d.sleepReplaceActive = false; d.activeSleepReplaceGen = 0u;
    __atomic_store_n(&gSleepReplaceGen, 0u, __ATOMIC_RELEASE);

    // 11. R1 M2: validated head waiting on fenceFor alone survives pre-sleep replace (pendingQueueKick + sleepPark)
    //     and post-wake replace (rearms fenceTimer at 200 us).
    OriginalLegacySwapRequest fHead;
    setupSwap(fHead, &gSurf, 930, true);
    d.queue = {&fHead}; d.validate(&fHead, false);
    d.directBoot = false; d.bootPreFilledBlack = false; d.shownSlot = 0;
    d.fenceFor = &fHead; d.transferred = true; d.pendingQueueKick = false;
    d.fenceTimer->setTimeoutUS(200);
    gB.latched = false; gB.autoLatchAfter = 2; gB.pollCalls = 0;
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gSleepReplaceGen, 11u, __ATOMIC_RELEASE);
    const unsigned tArmsM2 = d.latchTimer->arms;
    assert(d.prepareSleepReplace(11u));
    gB.autoLatchAfter = 0;
    __atomic_store_n(&gSleepReplaceGen, 0u, __ATOMIC_RELEASE);
    assert(!d.transferred && d.pendingQueueKick && d.fenceFor == &fHead && d.sleepParkKey.request == &fHead);
    assert(d.latchTimer->arms > tArmsM2);
    // Post-wake replace (canTimerKickNow() == true) rearms fenceTimer at 200 us for the waiting head.
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    d.panelPowerOff = false; d.standbyRequested = false; d.directBoot = false; d.bootPreFilledBlack = false;
    d.transferred = true; d.pendingQueueKick = false; d.postWakeReplaceRequired = true; d.postWakeReplaceRetryAfter = 0;
    const unsigned fArmsM2 = d.fenceTimer->arms;
    gB.latched = true; gB.autoLatchAfter = 1; gB.pollCalls = 0;
    d.noteSystemWakeRecovery(24u, false);
    gB.autoLatchAfter = 0;
    assert(!d.transferred && d.pendingQueueKick && d.fenceFor == &fHead);
    assert(d.fenceTimer->arms > fArmsM2 && d.fenceTimer->lastUs == 200u);
    d.fenceFor = nullptr; d.pendingQueueKick = false; d.clearSleepParkDeadline();

    // 12. R1 M16: blank (reason==5) and unblank (reason==0) invalidate confirmation immediately;
    //     R2 M16: an old in-flight frame captured in cycle N completing after blank+unblank (cycle N+1)
    //     does NOT confirm cycle N+1.
    advanceWakeDisplayCycle(true, 25u);
    d.tryRefreshWakeFrameConfirmed(false, captureWakeDisplayCycle());
    assert(Display::hasConfirmedWakeFrameForGen(&d, 25u, true));
    OriginalLegacySwapRequest m16Blank, m16Desk, m16Old;
    setupSwap(m16Blank, nullptr, 940, true);
    setupSwap(m16Desk, &gSurf, 941, true);
    setupSwap(m16Old, &gSurf, 942, true);
    d.validate(&m16Blank, true);
    assert(!Display::hasConfirmedWakeFrameForGen(&d, 25u, false));
    d.tryRefreshWakeFrameConfirmed(true, captureWakeDisplayCycle());
    assert(Display::hasConfirmedWakeFrameForGen(&d, 25u, false));
    d.validate(&m16Desk, false);
    assert(!Display::hasConfirmedWakeFrameForGen(&d, 25u, false));
    // Submit m16Old in cycle N, then blank+unblank to cycle N+1 before m16Old latches.
    d.queue = {&m16Old}; d.validate(&m16Old, false);
    d.directBoot = false; d.shownSlot = 0; d.pendingSlot = -1; d.transferred = false;
    gB.busyResult = true; gB.latched = false; gB.autoLatchAfter = 0;
    d.kickSwapQueue();
    assert(d.latchRequest == &m16Old && d.latchSubmitWakeCycle != 0ull);
    d.validate(&m16Blank, true);
    d.validate(&m16Desk, false);
    gB.latched = true; gNow += 1000000ull; d.latchTick();
    assert(!Display::hasConfirmedWakeFrameForGen(&d, 25u, false));
    assert(!Display::hasConfirmedWakeFrameForGen(&d, 25u, true));

    // 13. R1 M15: lock-free concurrent reader/writer test under TSan/ASan (zero locks).
    {
        std::atomic<bool> stop{false};
        std::thread reader([&] {
            while (!stop.load(std::memory_order_acquire)) {
                (void)queryConfirmedWakeState(26u, false);
                (void)queryConfirmedWakeState(26u, true);
            }
        });
        for (uint32_t i = 0; i < 200; ++i) {
            advanceWakeDisplayCycle(true, 26u);
            recordConfirmedWakeStateForCycle(captureWakeDisplayCycle(), (i & 1u) != 0u);
            advanceWakeDisplayCycle(false, 0u);
        }
        stop.store(true, std::memory_order_release);
        reader.join();
    }

    // 14. R1+R2 m1: sleep_stats[6] excludes non-sleep standby timeout; sleep_stats[7] excludes
    //     post-wake non-sleep failures and unowned/unrelated failures; async recovery increments
    //     sleep_stats[3] once per [4]/[5].
    {
        OriginalLegacySwapRequest nonSleepBlank, unrelatedReq;
        setupSwap(nonSleepBlank, nullptr, 950, true);
        setupSwap(unrelatedReq, &gSurf, 951, true);
        d.queue = {&nonSleepBlank}; d.validate(&nonSleepBlank, true);
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        d.directBoot = false; d.bootPreFilledBlack = false; d.transferred = false;
        const uint64_t s6Before = native_legacy_sleep_stats[6];
        d.displayAwakeConfirmed = false;
        __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        gWakeResult = false;
        d.kickSwapQueue();
        assert(native_legacy_sleep_stats[6] == s6Before);
        __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        gWakeResult = true;

        const uint64_t s7Before = native_legacy_sleep_stats[7];
        d.sleepReplaceActive = true; d.activeSleepReplaceGen = 0u;
        d.failUnshownSwap(&nonSleepBlank, false, false);
        assert(native_legacy_sleep_stats[7] == s7Before);
        d.activeSleepReplaceGen = 9u;
        d.failUnshownSwap(&nonSleepBlank, false, false);
        assert(native_legacy_sleep_stats[7] == s7Before);
        // Unowned request (not in family queue) during sleep must NOT bump [7].
        d.queue.clear();
        __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
        d.failUnshownSwap(&unrelatedReq, false, true);
        assert(native_legacy_sleep_stats[7] == s7Before);
        d.queue = {&nonSleepBlank};
        d.failUnshownSwap(&nonSleepBlank, false, true);
        assert(native_legacy_sleep_stats[7] == s7Before + 1u);
        d.sleepReplaceActive = false; d.activeSleepReplaceGen = 0u;

        // Async post-wake attempts == confirmed + failed.
        std::memset(native_legacy_sleep_stats, 0, sizeof(native_legacy_sleep_stats));
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        d.directBoot = false; d.bootPreFilledBlack = false; d.shownSlot = 0; d.pendingSlot = -1;
        d.postWakeReplaceRequired = true; d.postWakeReplaceRetryAfter = 0;
        d.postWakeAttemptInFlight = false; d.transferred = false;
        d.panelPowerOff = false; d.standbyRequested = false;
        d.backendFlipDeferred = false; d.backendBootConfirmPending = false; d.latchRequest = nullptr;
        gB.unlatched = false; gB.latched = true; gB.autoLatchAfter = 1; gB.pollCalls = 0;
        d.queue.clear();
        assert(d.notifyStandbyLocked(false));
        assert(d.waitDisplayAwake() == Display::WakeStatus::Ready);
        assert(d.stepPostWakeReplaceLocked());
        assert(native_legacy_sleep_stats[3] == 1u && native_legacy_sleep_stats[4] == 0u && native_legacy_sleep_stats[5] == 0u);
        gNow += 1000000ull; d.latchTick();
        gB.autoLatchAfter = 0;
        assert(native_legacy_sleep_stats[3] == 1u && native_legacy_sleep_stats[4] == 1u && native_legacy_sleep_stats[5] == 0u);
    }

    // 15. R2 M1: pre-sleep op with nonzero activeSleepReplaceGen fails closed when cookie disappears
    //     even if displayMmioReady() flips true.
    {
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        d.sleepReplaceActive = true; d.activeSleepReplaceGen = 31u;
        __atomic_store_n(&gSleepReplaceGen, 0u, __ATOMIC_RELEASE);
        assert(!d.displayMmioReadyForActiveOp());
        __atomic_store_n(&gSleepReplaceGen, 31u, __ATOMIC_RELEASE);
        assert(d.displayMmioReadyForActiveOp());
        d.sleepReplaceActive = false; d.activeSleepReplaceGen = 0u;
        __atomic_store_n(&gSleepReplaceGen, 0u, __ATOMIC_RELEASE);
    }

    // 16. R2 NM2: (a) pre-existing backendFlipDeferred && backendFlipBoot exiting failed replacement rearms timer;
    //     (b) noteSystemWakeRecovery() with empty queue and failed sync attempt arms independent retry timer;
    //     (c) cancelBackendCommit() clears postWakeAttemptInFlight and increments sleep_stats[5].
    {
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        d.panelPowerOff = false; d.standbyRequested = false; d.directBoot = false; d.bootPreFilledBlack = false;
        d.shownSlot = 0; d.pendingSlot = -1; d.postWakeReplaceRequired = true; d.postWakeReplaceRetryAfter = 0;
        d.backendFlipDeferred = true; d.backendFlipBoot = true; d.backendFlipBootCaller = Display::BootCaller::Blank;
        d.backendFlipRequest = nullptr; d.backendFlipSince = gNow; d.backendFlipWakeCycle = captureWakeDisplayCycle();
        d.latchRequest = nullptr; d.backendBootConfirmPending = false; d.queue.clear();
        d.snapshotPin.end();
        assert(d.snapshotPin.begin(0, &gMem));
        d.latchTimer->due = 0; d.suspendedPollArmed = false; d.latchTimerDeadlineAbs = 0;
        const unsigned armsBeforeNm2 = d.latchTimer->arms;
        const uint64_t dueBeforeNm2 = d.latchTimer->due;
        (void)dueBeforeNm2;
        assert(!d.runBootBlackReplace(0u, false));
        assert(d.backendFlipDeferred && d.backendFlipBoot);
        assert(d.latchTimer->arms > armsBeforeNm2 && d.latchTimer->due > 0);
        d.clearBackendFlip();

        // (b) Empty queue + failed sync attempt inside noteSystemWakeRecovery() arms independent retry timer.
        const unsigned armsEmpty = d.latchTimer->arms;
        d.latchTimer->due = 0; d.suspendedPollArmed = false; d.latchTimerDeadlineAbs = 0; d.postWakeReplaceRetryAfter = 0;
        d.noteSystemWakeRecovery(27u, false);
        assert(d.postWakeReplaceRequired && d.latchTimer->arms > armsEmpty && d.latchTimer->due > 0);
        d.snapshotPin.end();

        // (c) cancelBackendCommit() clears postWakeAttemptInFlight and bumps sleep_stats[5].
        d.postWakeAttemptInFlight = true; d.postWakeAttemptWakeCycle = captureWakeDisplayCycle();
        const uint64_t s5BeforeCancel = native_legacy_sleep_stats[5];
        d.cancelBackendCommit();
        assert(!d.postWakeAttemptInFlight && d.postWakeAttemptWakeCycle == 0ull);
        assert(native_legacy_sleep_stats[5] == s5BeforeCancel + 1u);
    }

    // 17. R2 M9: scaled single-layer copy with native_dpu_ubwc_ready()==false OR prepare() failure
    //     refuses linear CPU blit; revalidation after producer fence wait catches late UBWC registration.
    {
        uint64_t pages[256] = {};
        d.directPages = pages; d.directPagesCap = 256;
        d.directSlots[0] = {}; d.directSlots[1] = {}; d.shownSlot = -1; d.pendingSlot = -1; d.directBoot = true;
        d.bootScanoutUncertain = false; d.unconfirmedSlotMask = 0; d.transferred = false; d.gpuBypassRequest = nullptr;
        d.panelPowerOff = false; d.standbyRequested = false; d.postWakeReplaceRequired = false;
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        gMem.physical = 0x91000000ull;
        gCopyCalls = 0; gGpuOfferCalls = 0; gGpuOfferAccept = false;
        gDecoderReady = false;
        queryUbwcHook = [](uint64_t, uint32_t *, uint32_t *, uint32_t *, uint32_t *) { return true; };
        OriginalLegacySwapRequest scaledUbwc, scaledPrepFail, scaledLateUbwc;
        setupSwap(scaledUbwc, &gSurf, 960, false);
        d.queue = {&scaledUbwc}; d.validate(&scaledUbwc, false);
        const size_t c0 = gCompleted.size();
        d.kickSwapQueue();
        assert(gCopyCalls == 0 && gGpuOfferCalls == 0 && gCompleted.size() == c0 + 1 && gCompletedTimes.back() == 0);

        // R5-m4: transient prepare() failure retries within the 50 ms budget instead of dropping immediately.
        queryUbwcHook = [](uint64_t, uint32_t *, uint32_t *, uint32_t *, uint32_t *) { return false; };
        gMem.prepareRet = -1;
        setupSwap(scaledPrepFail, &gSurf, 961, false);
        d.queue = {&scaledPrepFail}; d.validate(&scaledPrepFail, false);
        d.kickSwapQueue();
        assert(gCopyCalls == 0 && gGpuOfferCalls == 0 && gCompleted.size() == c0 + 1 && d.pendingQueueKick);
        gNow += 50000000ull;
        d.pendingQueueKick = false;
        d.kickSwapQueue();
        assert(gCopyCalls == 0 && gGpuOfferCalls == 0 && gCompleted.size() == c0 + 2 && gCompletedTimes.back() == 0);
        assert(gMem.wires == 0);
        gMem.prepareRet = 0;

        // Revalidation after producer fence wait catches late UBWC transition before CPU read.
        static bool lateUbwc = false;
        lateUbwc = false;
        queryUbwcHook = [](uint64_t, uint32_t *, uint32_t *, uint32_t *, uint32_t *) { return lateUbwc; };
        gMem.onMap = [&] { lateUbwc = true; };
        setupSwap(scaledLateUbwc, &gSurf, 962, false);
        d.queue = {&scaledLateUbwc}; d.validate(&scaledLateUbwc, false);
        d.kickSwapQueue();
        gMem.onMap = nullptr;
        assert(gCopyCalls == 0 && gGpuOfferCalls == 0 && gCompleted.size() == c0 + 3 && gCompletedTimes.back() == 0);

        queryUbwcHook = nullptr;
        gDecoderReady = true;
        d.directPages = nullptr;
    }

    // 18. R3 M16: staged direct, non-boot deferred direct, early-retired GPU copy, and inherited
    //     boot confirmation all honor their own submission-captured wake cycle.
    {
        // (a) Non-boot deferred direct preserves captured cycle across blank+unblank.
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        d.panelPowerOff = false; d.standbyRequested = false; d.postWakeReplaceRequired = false;
        d.directBoot = false; d.shownSlot = 0; d.pendingSlot = -1; d.transferred = false;
        d.backendBootConfirmPending = false; d.backendFlipDeferred = false; d.latchRequest = nullptr;
        d.directSlots[1] = {&gSurf, &gMem, nullptr, 0x20000000u, 1, 1, gMem.physical, gMem.physical, gMem.physical, gMem.physical, 1, gDpuBackendGen, 1, {}, false};
        d.directSlots[1].mappedBackendGen = d.backendStartedGen;
        d.directSlots[1].mappedActivationSeq = d.backendActivationSeq;
        advanceWakeDisplayCycle(true, 31u);
        const uint64_t defCycleOld = captureWakeDisplayCycle();
        OriginalLegacySwapRequest defReq, defBlank, defDesk;
        setupSwap(defReq, &gSurf, 970, true);
        setupSwap(defBlank, nullptr, 971, true);
        setupSwap(defDesk, &gSurf, 972, true);
        d.queue = {&defReq}; d.validate(&defReq, false);
        d.deferBackendFlip(&defReq, 1, 400, defCycleOld);
        gB.unlatched = false; gB.latched = false; gB.busyResult = true;
        gNow += 1000000ull; d.latchTick();
        assert(d.latchRequest == &defReq && d.latchSubmitWakeCycle == defCycleOld);
        d.validate(&defBlank, true); d.validate(&defDesk, false);
        gB.latched = true; gNow += 1000000ull; d.latchTick();
        assert(!Display::hasConfirmedWakeFrameForGen(&d, 31u, false));
        // Current-cycle deferred direct confirms real desktop.
        const uint64_t defCycleCur = captureWakeDisplayCycle();
        d.queue = {&defReq}; d.validate(&defReq, false);
        d.directBoot = false; d.shownSlot = 0; d.pendingSlot = -1; d.transferred = false;
        d.deferBackendFlip(&defReq, 1, 400, defCycleCur);
        gB.latched = false; gNow += 1000000ull; d.latchTick();
        assert(d.latchRequest == &defReq && d.latchSubmitWakeCycle == defCycleCur);
        gB.latched = true; gNow += 1000000ull; d.latchTick();
        assert(Display::hasConfirmedWakeFrameForGen(&d, 31u, true));

        // (b) Staged direct captures cycle at submit and rejects stale cycle after blank+unblank.
        advanceWakeDisplayCycle(true, 32u);
        OriginalLegacySwapRequest stgReq;
        setupSwap(stgReq, &gSurf, 973, true);
        d.queue = {&stgReq}; d.validate(&stgReq, false);
        d.directBoot = false; d.shownSlot = 0; d.pendingSlot = -1; d.transferred = false;
        d.stagedRequest = &stgReq; d.stagedSlot = 1; d.stagedStride = 400; d.stagedReady = true;
        d.stagedSubmission = 0; d.stagedGeneration = gDpuBackendGen;
        gB.latched = false; gWakeResult = true;
        d.flipStagedNow();
        assert(d.latchRequest == &stgReq && d.latchSubmitWakeCycle != 0ull);
        d.validate(&defBlank, true); d.validate(&defDesk, false);
        gB.latched = true; gNow += 1000000ull; d.latchTick();
        assert(!Display::hasConfirmedWakeFrameForGen(&d, 32u, false));
        // Current-cycle staged direct confirms real desktop.
        d.queue = {&stgReq}; d.validate(&stgReq, false);
        d.directBoot = false; d.shownSlot = 0; d.pendingSlot = -1; d.transferred = false;
        d.stagedRequest = &stgReq; d.stagedSlot = 1; d.stagedStride = 400; d.stagedReady = true;
        d.stagedSubmission = 0; d.stagedGeneration = gDpuBackendGen;
        gB.latched = false;
        d.flipStagedNow();
        gB.latched = true; gNow += 1000000ull; d.latchTick();
        assert(Display::hasConfirmedWakeFrameForGen(&d, 32u, true));

        // (c) Early-retired GPU copy confirms its captured cycle on success.
        gB.latched = true; gB.autoLatchAfter = 1; gB.pollCalls = 0; gB.unlatched = false;
        d.backendBootConfirmPending = false; d.backendFlipDeferred = false; d.latchRequest = nullptr;
        d.bootScanoutUncertain = false; d.unconfirmedSlotMask = 0;
        const auto btGpu = d.directToBoot(nullptr, Display::BootCaller::Copy, 0ull);
        if (btGpu == Display::BootTransition::Deferred) { gNow += 1000000ull; gB.latched = true; d.latchTick(); }
        gB.autoLatchAfter = 0;
        assert(d.bootScanoutCurrent());
        advanceWakeDisplayCycle(true, 33u);
        OriginalLegacySwapRequest gpuReq;
        setupSwap(gpuReq, &gSurf, 974, true);
        d.queue.clear();
        d.gpuRequest = &gpuReq; d.gpuRetired = true; d.gpuSubmitWakeCycle = captureWakeDisplayCycle();
        gBootWriter = d.displayId;
        d.finishGpuSwap(0);
        assert(Display::hasConfirmedWakeFrameForGen(&d, 33u, true));
        // Stale early-retired GPU copy from prior cycle must NOT confirm new cycle.
        const uint64_t staleGpuCycle = captureWakeDisplayCycle();
        advanceWakeDisplayCycle(false, 0u);
        d.gpuRequest = &gpuReq; d.gpuRetired = true; d.gpuSubmitWakeCycle = staleGpuCycle;
        gBootWriter = d.displayId;
        d.finishGpuSwap(0);
        assert(!Display::hasConfirmedWakeFrameForGen(&d, 33u, false));

        // (d) Inherited in-flight boot confirmation inside runBootBlackReplace(0u, false) credits
        //     only its own original captured cycle, not the replacement's newer cycle.
        advanceWakeDisplayCycle(true, 34u);
        const uint64_t oldBootCycle = captureWakeDisplayCycle();
        advanceWakeDisplayCycle(false, 0u);
        d.directBoot = false; d.bootPreFilledBlack = false; d.shownSlot = 0; d.pendingSlot = -1;
        d.postWakeReplaceRequired = true; d.postWakeReplaceRetryAfter = 0;
        d.backendBootConfirmPending = true; d.bootConfirmUsedBackend = true;
        d.backendBootConfirmSince = gNow; d.backendBootConfirmGen = gDpuBackendGen;
        d.backendBootConfirmRequest = nullptr; d.backendBootConfirmCaller = Display::BootCaller::Blank;
        d.bootConfirmWakeCycle = oldBootCycle;
        d.latchRequest = nullptr; d.backendFlipDeferred = false;
        gB.hasPending = true; gB.latched = true; gB.autoLatchAfter = 0;
        assert(d.runBootBlackReplace(0u, false));
        assert(!d.postWakeReplaceRequired && d.directBoot);
        assert(!Display::hasConfirmedWakeFrameForGen(&d, 34u, false));
    }

    // 19. R3 NM2: empty-queue post-wake recovery survives cancelSwapsAfterTimeout() and completes.
    {
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        d.panelPowerOff = false; d.standbyRequested = false; d.directBoot = false; d.bootPreFilledBlack = false;
        d.shownSlot = 0; d.pendingSlot = -1; d.postWakeReplaceRequired = true; d.postWakeReplaceRetryAfter = 0;
        d.queue.clear(); d.suspendedPollArmed = false; d.latchTimer->due = 0; d.latchTimerDeadlineAbs = 0;
        const unsigned armsBeforeCancel = d.latchTimer->arms;
        (void)d.cancelSwapsAfterTimeout();
        assert(d.postWakeReplaceRequired && d.suspendedPollArmed && d.latchTimer->arms > armsBeforeCancel && d.latchTimer->due > 0);
        __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        gB.latched = true; gB.autoLatchAfter = 1; gB.pollCalls = 0; gB.unlatched = false;
        d.latchTick();
        if (d.backendBootConfirmPending) { gNow += 1000000ull; gB.latched = true; d.latchTick(); }
        gB.autoLatchAfter = 0;
        assert(!d.postWakeReplaceRequired && d.directBoot);
    }

    // 20. R3 m1: deferred non-boot, staged awake wait, direct awake wait, and copy awake wait
    //     charge sleep_stats[7] only when systemSleepingNow(); superseded async attempt keeps [3]==[4]+[5].
    {
        std::memset(native_legacy_sleep_stats, 0, sizeof(native_legacy_sleep_stats));
        d.panelPowerOff = false; d.standbyRequested = false; d.postWakeReplaceRequired = false;
        d.directBoot = false; d.shownSlot = 0; d.pendingSlot = -1; d.transferred = false;
        d.backendBootConfirmPending = false; d.backendFlipDeferred = false; d.latchRequest = nullptr;
        OriginalLegacySwapRequest m1Req;
        setupSwap(m1Req, &gSurf, 980, true);
        uint64_t pages[256] = {};
        d.directPages = pages; d.directPagesCap = 256;

        // (a) Deferred non-boot losing MMIO during non-sleep vs sleep.
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        d.queue = {&m1Req}; d.validate(&m1Req, false);
        d.deferBackendFlip(&m1Req, 1, 400, 0ull);
        d.latchTick();
        assert(native_legacy_sleep_stats[7] == 0u);
        __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
        d.queue = {&m1Req}; d.validate(&m1Req, false);
        d.deferBackendFlip(&m1Req, 1, 400, 0ull);
        d.latchTick();
        assert(native_legacy_sleep_stats[7] == 1u);

        // (b) Staged awake wait during sleep vs non-sleep.
        d.displayAwakeConfirmed = false;
        __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        gWakeResult = false;
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        d.queue = {&m1Req}; d.validate(&m1Req, false);
        d.stagedRequest = &m1Req; d.stagedSlot = 1; d.stagedStride = 400; d.stagedReady = true;
        d.flipStagedNow();
        assert(native_legacy_sleep_stats[7] == 1u);
        __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
        d.queue = {&m1Req}; d.validate(&m1Req, false);
        d.stagedRequest = &m1Req; d.stagedSlot = 1; d.stagedStride = 400; d.stagedReady = true;
        d.flipStagedNow();
        assert(native_legacy_sleep_stats[7] == 2u);

        // (c) Direct awake wait during sleep vs non-sleep.
        d.directSlots[1] = {&gSurf, &gMem, nullptr, 0x20000000u, 1, 1, gMem.physical, gMem.physical, gMem.physical, gMem.physical, 1, gDpuBackendGen, 1, {}, false};
        d.transferred = false; d.directBoot = false;
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        d.queue = {&m1Req}; d.validate(&m1Req, false);
        d.kickSwapQueue();
        assert(native_legacy_sleep_stats[7] == 2u);
        __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
        d.transferred = false; d.directBoot = false; d.pendingQueueKick = false;
        d.queue = {&m1Req}; d.validate(&m1Req, false);
        d.kickSwapQueue();
        assert(native_legacy_sleep_stats[7] == 3u);

        // (d) Copy awake wait during sleep vs non-sleep.
        OriginalLegacySwapRequest m1Scaled;
        setupSwap(m1Scaled, &gSurf, 981, false);
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        d.transferred = false; d.directBoot = true; d.bootPreFilledBlack = true; d.pendingQueueKick = false;
        d.queue = {&m1Scaled}; d.validate(&m1Scaled, false);
        d.kickSwapQueue();
        assert(native_legacy_sleep_stats[7] == 3u);
        __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
        d.transferred = false; d.directBoot = true; d.bootPreFilledBlack = true; d.pendingQueueKick = false;
        d.queue = {&m1Scaled}; d.validate(&m1Scaled, false);
        d.kickSwapQueue();
        assert(native_legacy_sleep_stats[7] == 4u);
        gWakeResult = true;
        d.directPages = nullptr;

        // (e) Superseded async post-wake attempt settled on noteSystemWakeRecovery keeps [3] == [4] + [5].
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        native_legacy_sleep_stats[3] = 1u; native_legacy_sleep_stats[4] = 0u; native_legacy_sleep_stats[5] = 0u;
        d.postWakeAttemptInFlight = true; d.postWakeAttemptWakeCycle = 1ull;
        d.noteSystemWakeRecovery(35u, false);
        assert(!d.postWakeAttemptInFlight && native_legacy_sleep_stats[3] == 1u && native_legacy_sleep_stats[5] == 1u);
    }

    // 21. R4 M16: pre-first-wake (wakeGen == 0u) display-cycle confirmation & strict API compatibility.
    {
        advanceWakeDisplayCycle(true, 0u);
        const uint64_t preCycle1 = captureWakeDisplayCycle();
        assert(preCycle1 != 0ull && uint32_t(preCycle1 >> 32) == 0u);
        // Strict legacy API stays false for wakeGen == 0u.
        recordConfirmedWakeStateForCycle(preCycle1, true);
        assert(!queryConfirmedWakeState(0u, false, false));
        assert(queryConfirmedWakeState(0u, false, true));
        // Blank + unblank advances displayCycle while wakeGen remains 0u; stale preCycle1 is rejected.
        advanceWakeDisplayCycle(false, 0u);
        assert(!queryConfirmedWakeState(0u, false, true));
        recordConfirmedWakeStateForCycle(preCycle1, true);
        assert(!queryConfirmedWakeState(0u, false, true));
        // Recovery-black (isRealDesktop == false) does NOT satisfy pre-first-wake allow_prewake check.
        const uint64_t preCycle2 = captureWakeDisplayCycle();
        recordConfirmedWakeStateForCycle(preCycle2, false);
        assert(!queryConfirmedWakeState(0u, false, true));
        // Fresh real desktop copy in preCycle2 confirms cleanly (works even without gDirectDisplay!).
        recordConfirmedWakeStateForCycle(preCycle2, true);
        assert(queryConfirmedWakeState(0u, false, true));
        assert(!queryConfirmedWakeState(0u, false, false));
    }

    // 22. R5a + R6a regressions: M16 (copy-only real export + zero-provenance reuse + adopt),
    //     R5-M1 (N-m3 CAS hook), R5-M2 (superseded blank intent), R5-M3, R5-M4 (preempted desktop),
    //     R5-M5 (sync timeout single arm, async no-reset, PM-on lost arm), R5-M6, R5-M7 (pollBootConfirmOnce),
    //     N-M2 (stop reset + copy-only restart), N-M3 (sleep expiry before recovery return),
    //     m1, R5-m1, R5-m2, R5-m3 (shortcut & canScanout deadline), R5-m4 (copy-only wakeTimer), R5-m5, N-m1.
    {
        // M16 + N-m2 + m6: real extracted native_legacy_display_note_system_wake_recovery() with !gSnapshotLock
        // and with gSnapshotLock != nullptr && !gDirectDisplay, saving & restoring the heap-allocated lock!
        {
            IOLock *savedSnapLock = __atomic_exchange_n(&gSnapshotLock, nullptr, __ATOMIC_ACQ_REL);
            gDirectDisplay = nullptr;
            advanceWakeDisplayCycle(true, 0u);
            native_legacy_display_note_system_wake_recovery(77u, false);
            assert(uint32_t(captureWakeDisplayCycle() >> 32) == 77u);
            assert(!native_legacy_display_has_confirmed_wake_frame(77u));
            assert(!native_legacy_display_has_confirmed_cycle_frame(77u, true));
            // Real copy-only completion confirms gen 77u.
            Display copyDisp;
            __atomic_store_n(&gSnapshotLock, savedSnapLock, __ATOMIC_RELEASE);
            resetEnv(copyDisp, false, false);
            copyDisp.directOn = false; copyDisp.directBoot = true; copyDisp.latchTimer = nullptr;
            copyDisp.wakeTimer = &copyDisp.copyWakeTimer;
            gScanoutSubmission = 1u; gConfirmedSubmission = 1u;
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            gWakeResult = true; gGpuOfferAccept = false;
            OriginalLegacySwapRequest copyReq;
            setupSwap(copyReq, &gSurf, 1199, true);
            copyDisp.queue = {&copyReq}; copyDisp.validate(&copyReq, false);
            copyDisp.kickSwapQueue();
            assert(native_legacy_display_has_confirmed_wake_frame(77u));
            assert(native_legacy_display_has_confirmed_cycle_frame(77u, false));

            savedSnapLock = __atomic_exchange_n(&gSnapshotLock, nullptr, __ATOMIC_ACQ_REL);
            IOLock dummyLock;
            __atomic_store_n(&gSnapshotLock, &dummyLock, __ATOMIC_RELEASE);
            gDirectDisplay = nullptr;
            native_legacy_display_note_system_wake_recovery(78u, false);
            assert(uint32_t(captureWakeDisplayCycle() >> 32) == 78u);
            assert(!native_legacy_display_has_confirmed_wake_frame(78u));
            __atomic_store_n(&gSnapshotLock, savedSnapLock, __ATOMIC_RELEASE);
            resetEnv(d, true, true);
        }

        // M16: directToBoot adoption preserves original pending wake cycle.
        {
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            advanceWakeDisplayCycle(true, 41u);
            const uint64_t origC = captureWakeDisplayCycle();
            advanceWakeDisplayCycle(false, 0u);
            const uint64_t newC = captureWakeDisplayCycle();
            assert(origC != newC);
            OriginalLegacySwapRequest adoptReq;
            setupSwap(adoptReq, nullptr, 1200, true);
            d.directOn = true; d.directBoot = false;
            d.backendFlipDeferred = true; d.backendFlipBoot = true;
            d.backendFlipRequest = nullptr; d.backendFlipWakeCycle = origC;
            d.backendBootConfirmPending = false;
            assert(d.directToBoot(&adoptReq, Display::BootCaller::Blank, newC) == Display::BootTransition::Deferred);
            assert(d.backendFlipWakeCycle == origC);
            d.clearBackendFlip();
            d.backendBootConfirmPending = true; d.backendBootConfirmRequest = nullptr; d.bootConfirmWakeCycle = origC;
            assert(d.directToBoot(&adoptReq, Display::BootCaller::Blank, newC) == Display::BootTransition::Deferred);
            assert(d.bootConfirmWakeCycle == origC);
            d.clearBootConfirm();
        }

        // M16: boot-route reuse in stepPostWakeReplaceLocked() and retryDeferredBackendFlip() keeps confirmedBootWakeCycle,
        // including zero (unknown provenance) without falling back to postWakeAttemptWakeCycle!
        {
            advanceWakeDisplayCycle(true, 42u);
            const uint64_t oldBootC = captureWakeDisplayCycle();
            advanceWakeDisplayCycle(true, 43u);
            d.confirmedBootWakeCycle = oldBootC;
            d.directOn = true; d.directBoot = true; d.bootPreFilledBlack = true;
            gScanoutSubmission = 200u; d.bootSubmission = 200u; gConfirmedSubmission = 200u;
            gBootContentOwner = d.displayId;
            gRetiringSlotMask = 0u; gPendingSubmitSlotMask = 0u; gProtectedSlotLiveMask = 0u;
            d.unconfirmedSlotMask = 0u; d.latchRequest = nullptr; d.backendBootConfirmPending = false;
            d.backendFlipDeferred = true; d.backendFlipBoot = false; d.backendFlipRequest = nullptr;
            d.panelPowerOff = false; d.standbyRequested = false; d.postWakeReplaceRequired = true; d.postWakeReplaceRetryAfter = 0;
            d.queue.clear();
            assert(!d.stepPostWakeReplaceLocked());
            assert(!d.postWakeReplaceRequired && !Display::hasConfirmedWakeFrameForGen(&d, 43u, false));

            advanceWakeDisplayCycle(true, 44u);
            const uint64_t cur44 = captureWakeDisplayCycle();
            d.confirmedBootWakeCycle = 0ull; // unknown provenance!
            d.directBoot = true; d.bootPreFilledBlack = true;
            d.backendFlipDeferred = true; d.backendFlipBoot = true; d.backendFlipBootCaller = Display::BootCaller::Blank;
            d.backendFlipRequest = nullptr; d.backendFlipWakeCycle = cur44;
            d.postWakeReplaceRequired = true; d.postWakeAttemptInFlight = true; d.postWakeAttemptWakeCycle = cur44;
            assert(d.retryDeferredBackendFlip());
            assert(!d.postWakeReplaceRequired && !Display::hasConfirmedWakeFrameForGen(&d, 44u, false));
            assert(d.confirmedBootWakeCycle == 0ull);
        }

        // R5-M1 + N-m3: confirmation recorded INSIDE advanceWakeDisplayCycle() immediately after the
        // gWakeCycleState CAS must survive advanceWakeDisplayCycle() returning (no post-CAS clear).
        {
            advanceWakeDisplayCycle(true, 45u);
            recordConfirmedWakeStateForCycle(captureWakeDisplayCycle(), true);
            bool hookRan = false;
            gAfterCycleCas = [&](uint64_t nextState) {
                hookRan = true;
                recordConfirmedWakeStateForCycle(nextState, true);
            };
            advanceWakeDisplayCycle(true, 46u);
            gAfterCycleCas = nullptr;
            assert(hookRan);
            assert(queryConfirmedWakeState(46u, false, false) && !queryConfirmedWakeState(45u, false, false));
        }

        // R5-M2: validation schedules blank/unblank strictly on work loop without calling stepPostWakeReplaceLocked,
        // superseded off-loop unblank intent is dropped cleanly, and retiring display A cannot revoke display B's
        // global blank intent ownership or gPanelBlanked.
        {
            d.postWakeReplaceRequired = true; d.postWakeReplaceRetryAfter = 0;
            d.panelPowerOff = false; d.standbyRequested = false; d.sleepReplaceActive = false;
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            const unsigned raBefore = gRunActionCalls;
            const uint64_t s3Before = native_legacy_sleep_stats[3];
            OriginalLegacySwapRequest valReq;
            setupSwap(valReq, &gSurf, 1205, true);
            d.validate(&valReq, false);
            assert(gRunActionCalls > raBefore);
            assert(d.postWakeReplaceRequired && native_legacy_sleep_stats[3] == s3Before);
            assert(gInRunAction == 0);

            // Superseded unblank (stale seq) racing behind a newer blank must NOT flip gPanelBlanked/standby.
            const uint64_t staleUnblankSeq = __atomic_add_fetch(&d.blankIntentSeq, 1ull, __ATOMIC_ACQ_REL);
            const uint64_t newerBlankSeq = __atomic_add_fetch(&d.blankIntentSeq, 1ull, __ATOMIC_ACQ_REL);
            d.publishValidationBlankIntent(true, newerBlankSeq);
            d.standbyRequested = true;
            const unsigned offCalls0 = gStandbyOffCalls;
            assert(__atomic_load_n(&gPanelBlanked, __ATOMIC_ACQUIRE) && __atomic_load_n(&native_legacy_panel_off, __ATOMIC_ACQUIRE) == 1u);
            d.publishValidationBlankIntent(false, staleUnblankSeq);
            assert(__atomic_load_n(&gPanelBlanked, __ATOMIC_ACQUIRE) && __atomic_load_n(&native_legacy_panel_off, __ATOMIC_ACQUIRE) == 1u);
            assert(d.standbyRequested && gStandbyOffCalls == offCalls0);
            d.publishValidationBlankIntent(false, __atomic_add_fetch(&d.blankIntentSeq, 1ull, __ATOMIC_ACQ_REL));
            assert(!__atomic_load_n(&gPanelBlanked, __ATOMIC_ACQUIRE) && !d.standbyRequested);

            // Cross-activation R5-M2: strict singleton exclusion + sequential stop->start handoff:
            // While Display A holds the singleton, Display B is rejected cleanly; once A stops and releases,
            // Display B claims ownership, and revoked A's stale intents & epoch notifications cannot disturb B!
            d.releasePrimarySingleton(); d.lifecycleState = Display::kLifeStopped;
            Display dispA, dispB;
            dispA.directOn = false; dispB.directOn = false;
            dispA.shownSlot = -1; dispB.shownSlot = -1;
            dispA.panelPowerOff = false; dispB.panelPowerOff = false;
            assert(dispA.tryClaimPrimarySingleton());
            const uint64_t staleSeqA = __atomic_add_fetch(&dispA.blankIntentSeq, 1ull, __ATOMIC_ACQ_REL);
            const uint64_t staleEpochA = __atomic_load_n(&gBlankIntentEpoch, __ATOMIC_ACQUIRE);
            assert(!dispB.tryClaimPrimarySingleton());
            dispA.runProductionStopRevoke();
            assert(dispA.blankIntentRevoked);
            // B now claims singleton after A stopped.
            assert(dispB.tryClaimPrimarySingleton());
            dispB.publishValidationBlankIntent(true, __atomic_add_fetch(&dispB.blankIntentSeq, 1ull, __ATOMIC_ACQ_REL));
            dispB.standbyRequested = true;
            assert(dispB.notifyStandbyLocked(true));
            assert(__atomic_load_n(&gBlankIntentOwner, __ATOMIC_ACQUIRE) == dispB.displayId);
            assert(__atomic_load_n(&gPanelBlanked, __ATOMIC_ACQUIRE) && __atomic_load_n(&gStandbyWantOff, __ATOMIC_ACQUIRE) == 1u);
            // A's stale intent & stale-epoch notify cannot disturb B!
            const unsigned offBeforeStale = gStandbyOffCalls;
            dispA.publishValidationBlankIntent(false, staleSeqA);
            assert(!dispA.notifyStandbyLocked(false, staleEpochA));
            assert(gStandbyOffCalls == offBeforeStale && __atomic_load_n(&gStandbyWantOff, __ATOMIC_ACQUIRE) == 1u);
            assert(__atomic_load_n(&gPanelBlanked, __ATOMIC_ACQUIRE));
            // B's unblank exits standby cleanly!
            dispB.publishValidationBlankIntent(false, __atomic_add_fetch(&dispB.blankIntentSeq, 1ull, __ATOMIC_ACQ_REL));
            assert(!__atomic_load_n(&gPanelBlanked, __ATOMIC_ACQUIRE) && !dispB.standbyRequested);
            assert(gStandbyOffCalls == offBeforeStale + 1u);
            // Revoked A cannot publish even after B stops (owner == 0).
            dispB.runProductionStopRevoke();
            assert(__atomic_load_n(&gBlankIntentOwner, __ATOMIC_ACQUIRE) == 0ull);
            dispA.publishValidationBlankIntent(true, __atomic_add_fetch(&dispA.blankIntentSeq, 1ull, __ATOMIC_ACQ_REL));
            assert(!__atomic_load_n(&gPanelBlanked, __ATOMIC_ACQUIRE));
            assert(d.tryClaimPrimarySingleton()); d.lifecycleState = Display::kLifeActive;
            __atomic_store_n(&gStandbyWantOff, 0u, __ATOMIC_RELEASE);
        }

        // R5-M3: runBootBlackReplace rechecks postWakeReplaceRequired and expectedWakeCycle in beginAct.
        {
            advanceWakeDisplayCycle(true, 47u);
            const uint64_t expC = captureWakeDisplayCycle();
            d.postWakeReplaceRequired = false; d.directBoot = false; d.bootPreFilledBlack = false;
            const unsigned fillsBefore = gFillCalls;
            const uint64_t s3 = native_legacy_sleep_stats[3], s4 = native_legacy_sleep_stats[4], s5 = native_legacy_sleep_stats[5];
            assert(d.runBootBlackReplace(0u, false, true, expC));
            assert(gFillCalls == fillsBefore && native_legacy_sleep_stats[3] == s3 &&
                   native_legacy_sleep_stats[4] == s4 && native_legacy_sleep_stats[5] == s5);

            d.postWakeReplaceRequired = true; d.postWakeReplaceRetryAfter = 0;
            advanceWakeDisplayCycle(true, 48u);
            assert(d.runBootBlackReplace(0u, false, true, expC));
            assert(gFillCalls == fillsBefore && native_legacy_sleep_stats[3] == s3 &&
                   native_legacy_sleep_stats[5] == s5 && d.postWakeReplaceRetryAfter == 0);
            d.postWakeReplaceRequired = false;
        }

        // R5-M4: deferred non-boot desktop flip and staged successor wait behind postWakeReplaceRequired,
        // and preempted deferred desktop A behind priority head B keeps its validation & retry timestamp!
        {
            OriginalLegacySwapRequest m4Desk, m4Head, m4Staged;
            setupSwap(m4Desk, &gSurf, 1206, true);
            setupSwap(m4Head, &gSurf, 12070, true);
            setupSwap(m4Staged, &gSurf, 1207, true);
            d.postWakeReplaceRequired = true; d.panelPowerOff = false; d.standbyRequested = false;
            __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
            d.backendFlipDeferred = true; d.backendFlipBoot = false; d.backendFlipSlot = 1;
            d.backendFlipRequest = &m4Desk; d.backendFlipSince = gNow;
            d.queue = {&m4Desk};
            gB.presentCalls = 0;
            assert(d.retryDeferredBackendFlip());
            assert(d.backendFlipDeferred && d.backendFlipRequest == &m4Desk && gB.presentCalls == 0);

            // Preempt m4Desk with priority head m4Head and advance past m4Desk's 50 ms budget!
            for (auto &v : d.validated) v = nullptr;
            d.validate(&m4Desk, false);
            d.validate(&m4Head, false);
            d.queue = {&m4Head, &m4Desk};
            const uint64_t origSince = gNow;
            d.backendFlipSince = origSince;
            gNow += 60000000ull;
            assert(d.retryDeferredBackendFlip());
            assert(!d.backendFlipDeferred && d.isValidated(&m4Desk) && d.reslotSince(&m4Desk) == origSince);

            // Same preemption check inside rearmDeferredOrRecoveryLocked().
            d.backendFlipDeferred = true; d.backendFlipBoot = false; d.backendFlipSlot = 1;
            d.backendFlipRequest = &m4Desk; d.backendFlipSince = origSince;
            d.rearmDeferredOrRecoveryLocked(false);
            assert(!d.backendFlipDeferred && d.isValidated(&m4Desk) && d.reslotSince(&m4Desk) == origSince);

            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            d.stagedRequest = &m4Staged; d.stagedSlot = 1; d.stagedStride = 400; d.stagedReady = true;
            d.queue = {&m4Staged};
            d.flipStagedNow();
            assert(d.stagedRequest == &m4Staged && d.pendingQueueKick && gB.presentCalls == 0);
            d.clearStaged(); d.pendingQueueKick = false; d.postWakeReplaceRequired = false;
        }

        // R5-M5: (a) genuine sync timeout in noteSystemWakeRecovery() (NO snapshotPin!) arms once in finishAct;
        //        (b) async submission + repeated ensureRecoveryTimerArmedLocked() does NOT reset 500 us deadline;
        //        (c) PM-off while deferred non-boot flip waits behind recovery -> PM-on (!mmio) rearms poll!
        {
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            d.panelPowerOff = false; d.standbyRequested = false; d.directBoot = false; d.bootPreFilledBlack = false;
            d.shownSlot = 0; d.pendingSlot = -1; d.latchRequest = nullptr;
            d.backendBootConfirmPending = false; d.backendFlipDeferred = false;
            d.queue.clear(); d.suspendedPollArmed = false; d.latchTimer->due = 0; d.latchTimerDeadlineAbs = 0;
            d.snapshotPin.end();
            gB.unlatched = true; gB.latched = false; gB.autoLatchAfter = 0; gB.presentCalls = 0;
            const uint64_t t0 = gNow;
            assert(d.notifyStandbyLocked(false));
            assert(d.waitDisplayAwake() == Display::WakeStatus::Ready);
            const uint64_t s3BeforeM5 = native_legacy_sleep_stats[3];
            const uint64_t s5BeforeM5 = native_legacy_sleep_stats[5];
            const unsigned arms0 = d.latchTimer->arms;
            d.noteSystemWakeRecovery(49u, false); // enters real runBootBlackReplace -> times out at 100 ms -> finishAct arms once!
            assert(d.postWakeReplaceRequired && gB.presentCalls >= 1u);
            assert(gNow - t0 >= 100000000ull);
            assert(native_legacy_sleep_stats[3] == s3BeforeM5 + 1u && native_legacy_sleep_stats[5] == s5BeforeM5 + 1u);
            assert(d.latchTimer->arms == arms0 + 1u && d.latchTimer->due > 0);
            d.clearBootConfirm(); d.clearBackendFlip();

            // (b) Async submission via stepPostWakeReplaceLocked() followed by outer ensureRecoveryTimerArmedLocked()
            // preserves the earlier 500 us deadline with ZERO duplicate arm!
            gB.unlatched = false; gB.latched = false;
            d.postWakeReplaceRequired = true; d.postWakeReplaceRetryAfter = 0;
            d.latchTimer->due = 0; d.latchTimerDeadlineAbs = 0; d.suspendedPollArmed = false;
            assert(d.stepPostWakeReplaceLocked());
            assert(d.backendBootConfirmPending);
            const unsigned armsAfterAsync = d.latchTimer->arms;
            const uint64_t dueAfterAsync = d.latchTimer->due;
            d.ensureRecoveryTimerArmedLocked();
            d.ensurePendingConfirmArmed();
            assert(d.latchTimer->arms == armsAfterAsync && d.latchTimer->due == dueAfterAsync);
            d.clearBootConfirm(); d.clearBackendFlip();

            // (c) Lost-arm fix: deferred non-boot flip behind recovery loses timer during PM-off -> PM-on (!mmio) rearms!
            OriginalLegacySwapRequest m5Desk;
            setupSwap(m5Desk, &gSurf, 12075, true);
            d.queue = {&m5Desk}; d.validate(&m5Desk, false);
            d.postWakeReplaceRequired = true; d.postWakeReplaceRetryAfter = 0;
            d.backendFlipDeferred = true; d.backendFlipBoot = false; d.backendFlipSlot = 1;
            d.backendFlipRequest = &m5Desk; d.backendFlipSince = gNow;
            d.applyPowerStateLocked(0); // panelPowerOff = true
            __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
            d.latchTick(); // clears latchTimerDeadlineAbs, sees panelPowerOff -> no timer armed
            assert(d.latchTimerDeadlineAbs == 0 && d.backendFlipDeferred);
            const unsigned armsBeforePmOn = d.latchTimer->arms;
            d.applyPowerStateLocked(1); // PM-on while MMIO still unavailable -> MUST rearm recovery poll!
            assert(d.latchTimer->arms == armsBeforePmOn + 1u && d.latchTimer->due > 0);
            d.clearBackendFlip();

            // (d) R5-M5 lost-arm #1: latchTick() and wakeFired firing during sleepReplaceActive clear stale
            // latchTimerDeadlineAbs so subsequent rearm on timeout actually programs a timer!
            d.sleepReplaceActive = true; d.postWakeReplaceRequired = true;
            d.latchTimerDeadlineAbs = gNow + 150000ull; d.suspendedPollArmed = true;
            d.latchTick();
            assert(d.latchTimerDeadlineAbs == 0 && !d.suspendedPollArmed);
            d.latchTimerDeadlineAbs = gNow + 150000ull; d.suspendedPollArmed = true;
            d.resumeSuspendedConfirmation(true);
            assert(d.latchTimerDeadlineAbs == 0 && !d.suspendedPollArmed);
            d.sleepReplaceActive = false;
            const unsigned armsBeforeStaleRearm = d.latchTimer->arms;
            d.ensureRecoveryTimerArmedLocked();
            assert(d.latchTimer->arms == armsBeforeStaleRearm + 1u && d.latchTimerDeadlineAbs > 0);

            // (e) R5-M5 lost-arm #2: obsolete backendConfirmSuspended==true with empty queue on PM-on (!mmio)
            // clears suspension AND independently arms recovery timer!
            d.applyPowerStateLocked(0);
            d.postWakeReplaceRequired = true; d.backendConfirmSuspended = true;
            d.backendBootConfirmPending = false; d.latchRequest = nullptr; d.backendFlipDeferred = false;
            d.queue.clear(); d.pendingQueueKick = false; d.latchTimerDeadlineAbs = 0; d.suspendedPollArmed = false;
            __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
            const unsigned armsBeforeObs = d.latchTimer->arms;
            d.applyPowerStateLocked(1);
            assert(!d.backendConfirmSuspended && d.latchTimer->arms == armsBeforeObs + 1u && d.latchTimer->due > 0);

            d.postWakeReplaceRequired = false;
            gB.unlatched = false; gB.latched = true;
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        }

        // R5-M6 (!ml): standby fast-blank completes without waking while keeping postWakeReplaceRequired=true.
        {
            OriginalLegacySwapRequest m6Blank;
            setupSwap(m6Blank, nullptr, 1208, true);
            d.queue = {&m6Blank}; d.validate(&m6Blank, true);
            d.panelPowerOff = false; gPanelBlanked = true; d.standbyRequested = true;
            __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            d.postWakeReplaceRequired = true; d.bootPreFilledBlack = true; d.directBoot = true;
            gScanoutSubmission = 300u; d.bootSubmission = 300u; gConfirmedSubmission = 300u;
            gBootContentOwner = d.displayId;
            gRetiringSlotMask = 0u; gPendingSubmitSlotMask = 0u; gProtectedSlotLiveMask = 0u;
            d.unconfirmedSlotMask = 0u; d.transferred = false; d.latchRequest = nullptr;
            d.stagedRequest = nullptr; d.backendFlipDeferred = false; d.backendBootConfirmPending = false;
            const unsigned wakes0 = gWakeCalls;
            const uint32_t blanks0 = native_legacy_swapstat[8];
            d.kickSwapQueue();
            assert(gWakeCalls == wakes0 && native_legacy_swapstat[8] == blanks0 + 1u && d.postWakeReplaceRequired);
            d.postWakeReplaceRequired = false; gPanelBlanked = false; d.standbyRequested = false;
            d.notifyStandbyLocked(false);
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        }

        // R5-M7: (a) classifyLinearSource() + gpuWrote() run prepare() with zero backend pin held;
        //        (b) pollBootConfirmOnce() releases polling backend pin BEFORE resumeBootCaller() runs scaled copy!
        {
            uint64_t pages[256] = {};
            d.directPages = pages; d.directPagesCap = 256;
            d.directSlots[0] = {}; d.directSlots[1] = {}; d.shownSlot = -1; d.pendingSlot = -1; d.directBoot = true;
            d.bootScanoutUncertain = false; d.unconfirmedSlotMask = 0; d.transferred = false; d.gpuBypassRequest = nullptr;
            d.panelPowerOff = false; d.standbyRequested = false; d.postWakeReplaceRequired = false;
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            gMem.physical = 0x92000000ull;
            unsigned prepSawCalls = 0;
            gMem.onPrepare = [&] {
                ++prepSawCalls;
                const uint64_t curGen = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
                assert(__atomic_load_n(&gBackendGenerations[curGen & 1].refs, __ATOMIC_SEQ_CST) == 0u);
            };
            queryUbwcHook = [](uint64_t, uint32_t *, uint32_t *, uint32_t *, uint32_t *) { return false; };
            gGpuOfferAccept = false;
            OriginalLegacySwapRequest m7Req, m7Resume;
            setupSwap(m7Req, &gSurf, 1209, false);
            d.queue = {&m7Req}; d.validate(&m7Req, false);
            d.kickSwapQueue();
            assert(prepSawCalls >= 1u);

            // (b) pollBootConfirmOnce() backend-pinned confirmation resuming a scaled copy drops pin first (R5-M7 + R7-m3)!
            d.directBoot = false; d.bootPreFilledBlack = true; d.shownSlot = 0; d.pendingSlot = -1;
            d.transferred = false; d.latchRequest = nullptr; d.backendFlipDeferred = false;
            d.backendBootConfirmPending = false; d.backendActive = true;
            gB.started = true; gB.supported = true; gB.unlatched = false; gB.latched = false; gB.hasPending = false;
            setupSwap(m7Resume, &gSurf, 12091, false);
            d.queue = {&m7Resume}; d.validate(&m7Resume, false);
            d.kickSwapQueue(); // submits boot flip -> defers in backendBootConfirmPending
            assert(d.backendBootConfirmPending && d.bootConfirmUsedBackend);
            prepSawCalls = 0; gCopyCalls = 0;
            gB.latched = true;
            bool termM7 = false;
            assert(d.pollBootConfirmOnce(termM7) && termM7);
            assert(prepSawCalls >= 1u && gCopyCalls == 1u);

            // (c) Blank confirming under backend pin with a queued scaled copy behind it releases pin BEFORE kicking copy!
            OriginalLegacySwapRequest m7Blank, m7AfterBlank;
            setupSwap(m7Blank, nullptr, 12092, true);
            setupSwap(m7AfterBlank, &gSurf, 12093, false);
            d.directBoot = false; d.bootPreFilledBlack = true; d.shownSlot = 0; d.pendingSlot = -1;
            d.transferred = false; d.latchRequest = nullptr; d.backendFlipDeferred = false;
            d.backendBootConfirmPending = false; d.backendActive = true;
            gB.started = true; gB.supported = true; gB.unlatched = false; gB.latched = false; gB.hasPending = false;
            d.queue = {&m7Blank, &m7AfterBlank}; d.validate(&m7Blank, true); d.validate(&m7AfterBlank, false);
            d.kickSwapQueue(); // submits boot flip for blank
            assert(d.backendBootConfirmPending && d.bootConfirmUsedBackend);
            prepSawCalls = 0; gCopyCalls = 0;
            gB.latched = true;
            termM7 = false;
            assert(d.pollBootConfirmOnce(termM7) && termM7);
            assert(prepSawCalls >= 1u && gCopyCalls == 1u && !d.deferContinuationKick);

            // (d) R5-M7 retiring-backing complete() callbacks run strictly AFTER polling backend pin release
            //     in BOTH pollBootConfirmOnce() and latchTickCore()!
            OSObject retSurf;
            IOMemoryDescriptor retMem;
            retMem.physical = 0x93000000ull;
            unsigned retCompleteCalls = 0;
            retMem.onComplete = [&] {
                ++retCompleteCalls;
                const uint64_t curGen = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
                assert(__atomic_load_n(&gBackendGenerations[curGen & 1].refs, __ATOMIC_SEQ_CST) == 0u);
            };
            // d1: pollBootConfirmOnce() boot confirmation releases retiring backing outside pin.
            retSurf.retain(); retMem.retain(); retMem.wires = 1;
            gRetiringBacking[0] = {&retSurf, &retMem, nullptr, false, d.displayId + 77ull, retMem.physical};
            gRetiringSlotMask = 1u;
            d.directBoot = false; d.bootPreFilledBlack = true; d.shownSlot = 0; d.pendingSlot = -1;
            d.transferred = false; d.latchRequest = nullptr; d.backendFlipDeferred = false;
            d.backendBootConfirmPending = false; d.backendActive = true;
            gB.started = true; gB.supported = true; gB.unlatched = false; gB.latched = false; gB.hasPending = false;
            d.queue = {&m7Blank}; d.validate(&m7Blank, true);
            d.kickSwapQueue();
            assert(d.backendBootConfirmPending && d.bootConfirmUsedBackend);
            gB.latched = true; termM7 = false;
            assert(d.pollBootConfirmOnce(termM7) && termM7);
            assert(retCompleteCalls == 1u && retMem.wires == 0u);
            // d2: latchTickCore() slot confirmation releases retiring backing outside confirmation pin.
            retSurf.retain(); retMem.retain(); retMem.wires = 1;
            gRetiringBacking[0] = {&retSurf, &retMem, nullptr, false, d.displayId + 77ull, retMem.physical};
            gRetiringSlotMask = 1u;
            OriginalLegacySwapRequest m7SlotReq;
            setupSwap(m7SlotReq, &gSurf, 12094, true);
            d.queue = {&m7SlotReq}; d.validate(&m7SlotReq, false);
            d.directBoot = true; d.shownSlot = -1; d.pendingSlot = -1; d.transferred = false;
            gB.latched = false; gB.unlatched = false;
            d.kickSwapQueue();
            assert(d.latchRequest == &m7SlotReq && d.latchUsedBackend);
            gB.latched = true;
            d.latchTick();
            assert(!d.latchRequest && retCompleteCalls == 2u && retMem.wires == 0u);
            retMem.onComplete = nullptr;

            // (e) R5-M7 rekick guard: nested kickSwapQueue() while deferContinuationKick==true parks instead of rekicking!
            OriginalLegacySwapRequest m7GuardReq;
            setupSwap(m7GuardReq, &gSurf, 120945, false);
            d.queue = {&m7GuardReq};
            d.kicking = true; d.rekick = false; d.deferContinuationKick = true; d.pendingQueueKick = false;
            d.kickSwapQueue();
            assert(!d.rekick && d.pendingQueueKick);
            d.kicking = false; d.deferContinuationKick = false; d.pendingQueueKick = false; d.queue.clear();

            gMem.onPrepare = nullptr;
            queryUbwcHook = nullptr;
            d.directPages = nullptr;
        }

        // N-M3: parked swap past 50 ms sleep deadline expires BEFORE recovery-only early return in latchTickCore(),
        // and recovery timer is rearmed afterward.
        {
            std::memset(native_legacy_sleep_stats, 0, sizeof(native_legacy_sleep_stats));
            OriginalLegacySwapRequest n3Req;
            setupSwap(n3Req, &gSurf, 12095, true);
            d.queue = {&n3Req}; d.validate(&n3Req, false);
            d.postWakeReplaceRequired = true; d.panelPowerOff = false; d.standbyRequested = false;
            d.latchRequest = nullptr; d.backendFlipDeferred = false; d.backendBootConfirmPending = false;
            d.gpuRequest = nullptr; d.stagedRequest = nullptr;
            __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
            d.pendingQueueKick = true;
            d.stampSleepParkDeadline(&n3Req);
            gNow += 60000000ull;
            const size_t compBefore = gCompleted.size();
            const unsigned armsBeforeN3 = d.latchTimer->arms;
            d.latchTick();
            assert(gCompleted.size() == compBefore + 1u && gCompleted.back() == &n3Req && gCompletedTimes.back() == 0);
            assert(native_legacy_sleep_stats[7] == 1u && d.postWakeReplaceRequired);
            assert(d.latchTimer->arms > armsBeforeN3 && d.latchTimer->due > 0);

            // N-M3 awake-parked head: parked while awake (sleepParkSince == 0), then sleep starts while
            // recovery is required -> first latchTick() stamps sleepParkSince, 50 ms later it expires!
            OriginalLegacySwapRequest n3AwakeReq;
            setupSwap(n3AwakeReq, &gSurf, 12096, true);
            d.queue = {&n3AwakeReq}; d.validate(&n3AwakeReq, false);
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
            d.postWakeReplaceRequired = true; d.panelPowerOff = false; d.standbyRequested = false;
            d.pendingQueueKick = true;
            d.stampSleepParkDeadline(&n3AwakeReq);
            assert(d.sleepParkSince == 0);
            __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
            const size_t compAw0 = gCompleted.size();
            d.latchTick();
            assert(d.sleepParkSince != 0 && gCompleted.size() == compAw0 && d.latchTimer->due > 0);
            gNow += 60000000ull;
            const unsigned armsBeforeAwExp = d.latchTimer->arms;
            d.latchTick();
            assert(gCompleted.size() == compAw0 + 1u && gCompleted.back() == &n3AwakeReq && gCompletedTimes.back() == 0);
            assert(native_legacy_sleep_stats[7] == 2u && d.postWakeReplaceRequired);
            assert(d.latchTimer->arms > armsBeforeAwExp && d.latchTimer->due > 0);

            d.postWakeReplaceRequired = false;
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        }

        // m1 + R5-m1: flipStagedNow, blank, deferred BootCaller::Blank, and expireParkedReslot.
        {
            std::memset(native_legacy_sleep_stats, 0, sizeof(native_legacy_sleep_stats));
            // flipStagedNow clearing sleep inside duringWake still charges [7].
            OriginalLegacySwapRequest m1Stg;
            setupSwap(m1Stg, &gSurf, 1210, true);
            d.stagedRequest = &m1Stg; d.stagedSlot = 1; d.stagedStride = 400; d.stagedReady = true;
            d.queue = {&m1Stg}; d.directSlots[1] = {&gSurf, &gMem, nullptr, 0x20000000u, 1, 1, gMem.physical, gMem.physical, gMem.physical, gMem.physical, 1, 1, 1, {}, false};
            __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE); gWakeResult = false;
            duringWake = [] { __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE); };
            d.flipStagedNow();
            duringWake = nullptr;
            assert(native_legacy_sleep_stats[7] == 1u && native_legacy_sleep_stats[6] == 0u);

            // Deferred BootCaller::Blank losing MMIO during sleep charges [6], not [7].
            OriginalLegacySwapRequest m1DefBlank;
            setupSwap(m1DefBlank, nullptr, 1211, true);
            d.queue = {&m1DefBlank};
            d.backendFlipDeferred = true; d.backendFlipBoot = true; d.backendFlipBootCaller = Display::BootCaller::Blank;
            d.backendFlipRequest = &m1DefBlank; d.backendFlipSince = gNow;
            __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
            assert(d.retryDeferredBackendFlip());
            assert(native_legacy_sleep_stats[6] == 1u && native_legacy_sleep_stats[7] == 1u);

            // expireParkedReslot on blank charges [6], not [7].
            d.queue = {&m1DefBlank};
            d.stampSleepParkDeadline(&m1DefBlank);
            gNow += 60000000ull;
            assert(d.expireParkedReslot());
            assert(native_legacy_sleep_stats[6] == 2u && native_legacy_sleep_stats[7] == 1u);
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            gWakeResult = true;
        }

        // R5-m2 + N-M2: runProductionStopRevoke settles postWakeAttemptInFlight AND clears per-activation
        // recovery state so restarting in copy-only mode does not block copies.
        {
            std::memset(native_legacy_sleep_stats, 0, sizeof(native_legacy_sleep_stats));
            native_legacy_sleep_stats[3] = 1u;
            d.postWakeAttemptInFlight = true; d.postWakeAttemptWakeCycle = 123ull;
            d.postWakeReplaceRequired = true; d.sleepRecoveryNeeded = true;
            d.needsFullRedrawAfterWake = true; d.confirmedBootWakeCycle = 456ull;
            d.runProductionStopRevoke();
            assert(!d.postWakeAttemptInFlight && native_legacy_sleep_stats[5] == 1u);
            assert(!d.postWakeReplaceRequired && !d.sleepRecoveryNeeded &&
                   !d.needsFullRedrawAfterWake && d.confirmedBootWakeCycle == 0ull);
            // Restart same instance in copy-only mode (directOn == false) and verify copy completes!
            d.directOn = false; d.directBoot = true; d.bootScanoutUncertain = false; d.unconfirmedSlotMask = 0u;
            d.transferred = false; d.panelPowerOff = false; d.standbyRequested = false;
            assert(d.tryClaimPrimarySingleton());
            d.producerReady = true; d.lifecycleState = Display::kLifeActive;
            gScanoutSubmission = 400u; gConfirmedSubmission = 400u;
            gRoutingDetached = false; gRetiringSlotMask = 0u; gPendingSubmitSlotMask = 0u; gProtectedSlotLiveMask = 0u;
            OriginalLegacySwapRequest restartCopy;
            setupSwap(restartCopy, &gSurf, 1212, true);
            d.queue = {&restartCopy}; d.validate(&restartCopy, false);
            gCopyCalls = 0; gGpuOfferAccept = false;
            d.kickSwapQueue();
            assert(gCopyCalls == 1u);
            d.directOn = true;
            assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
        }

        // R5-m3: (a) already-black shortcut rejected past 100 ms in beginAct;
        //        (b) canScanout() pushing gNow past 100 ms prevents bkPresent inside submitBootFlip()!
        {
            d.postWakeReplaceRequired = true; d.panelPowerOff = false; d.standbyRequested = false;
            d.directBoot = false; d.bootPreFilledBlack = false; d.shownSlot = 0; d.pendingSlot = -1;
            d.latchRequest = nullptr; d.backendBootConfirmPending = false; d.backendFlipDeferred = false;
            gB.presentCalls = 0; gB.unlatched = false; gB.latched = true;
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            gFillFail = false;
            d.queue.clear();
            const uint64_t oldNow = gNow;
            gAfterFill = [&] { gNow += 200000000ull; };
            assert(!d.runBootBlackReplace(0u, false));
            gAfterFill = nullptr;
            assert(gB.presentCalls == 0);
            gNow = oldNow;

            // (a2) Delayed gate acquisition past 100 ms rejects bootBlackAlreadyConfirmedLocked() shortcut!
            d.directBoot = true; d.bootPreFilledBlack = true;
            gScanoutSubmission = 450u; d.bootSubmission = 450u; gConfirmedSubmission = 450u;
            gBootContentOwner = d.displayId;
            gRetiringSlotMask = 0u; gPendingSubmitSlotMask = 0u; gProtectedSlotLiveMask = 0u;
            d.unconfirmedSlotMask = 0u; d.postWakeReplaceRequired = true;
            gBeforeRunAction = [&] { gNow += 200000000ull; };
            assert(!d.runBootBlackReplace(0u, false));
            gBeforeRunAction = nullptr;
            assert(d.postWakeReplaceRequired);
            gNow = oldNow;

            // (b) canScanout() overruns 100 ms budget -> flip() refuses hardware present!
            d.bootPreFilledBlack = false; d.directBoot = false;
            gB.presentCalls = 0; gB.canCalls = 0;
            gB.onCanScanout = [&] { gNow += 200000000ull; };
            assert(!d.runBootBlackReplace(0u, false));
            gB.onCanScanout = nullptr;
            assert(gB.canCalls >= 1u && gB.presentCalls == 0);
            gNow = oldNow;
            d.clearBootConfirm(); d.clearBackendFlip(); d.postWakeReplaceRequired = false;
        }

        // R5-m4: copy-only display (!latchTimer, wakeTimer != nullptr) retries transient -1 classification
        // via wakeTimer and expires after 50 ms budget while preserving original retry timestamp.
        {
            Display copyRetry;
            resetEnv(copyRetry, false, false);
            copyRetry.directOn = false; copyRetry.directBoot = true;
            copyRetry.latchTimer = nullptr; copyRetry.wakeTimer = &copyRetry.copyWakeTimer;
            gScanoutSubmission = 500u; gConfirmedSubmission = 500u;
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            gWakeResult = true; gMem.prepareRet = -1;
            queryUbwcHook = [](uint64_t, uint32_t *, uint32_t *, uint32_t *, uint32_t *) { return false; };
            OriginalLegacySwapRequest crReq;
            setupSwap(crReq, &gSurf, 1213, true);
            copyRetry.queue = {&crReq}; copyRetry.validate(&crReq, false);
            const size_t cBefore = gCompleted.size();
            const uint64_t tStart = gNow;
            copyRetry.kickSwapQueue();
            assert(gCompleted.size() == cBefore && copyRetry.pendingQueueKick);
            assert(copyRetry.copyWakeTimer.arms == 1u && copyRetry.reslotSince(&crReq) == tStart);
            // Retry via wakeFired (resumeSuspendedConfirmation(true)) before 50 ms preserves original timestamp.
            gNow += 10000000ull;
            copyRetry.resumeSuspendedConfirmation(true);
            assert(gCompleted.size() == cBefore && copyRetry.reslotSince(&crReq) == tStart);
            // Expire past 50 ms via wakeTimer cleanly.
            gNow += 45000000ull;
            copyRetry.resumeSuspendedConfirmation(true);
            assert(gCompleted.size() == cBefore + 1u && gCompleted.back() == &crReq && gCompletedTimes.back() == 0);
            assert(gMem.wires == 0);
            gMem.prepareRet = 0; queryUbwcHook = nullptr;
            resetEnv(d, true, true);
        }

        // N-m1: sync takeover of an in-flight async post-wake attempt settles async ownership on failure
        // so sleep_stats[3] == sleep_stats[4] + sleep_stats[5].
        {
            std::memset(native_legacy_sleep_stats, 0, sizeof(native_legacy_sleep_stats));
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            d.panelPowerOff = false; d.standbyRequested = false; d.directBoot = false; d.bootPreFilledBlack = false;
            d.shownSlot = 0; d.pendingSlot = -1; d.postWakeReplaceRequired = true; d.postWakeReplaceRetryAfter = 0;
            d.latchRequest = nullptr; d.backendFlipDeferred = false; d.backendBootConfirmPending = false;
            d.queue.clear();
            gB.unlatched = false; gB.latched = false; gB.autoLatchAfter = 0;
            assert(d.stepPostWakeReplaceLocked());
            assert(d.postWakeAttemptInFlight && d.backendBootConfirmPending && native_legacy_sleep_stats[3] == 1u);
            // Sync takeover runs and fails (inherited confirmation never latches -> 100 ms timeout).
            assert(!d.runBootBlackReplace(0u, false));
            assert(!d.postWakeAttemptInFlight);
            assert(native_legacy_sleep_stats[3] == 2u && native_legacy_sleep_stats[4] == 0u && native_legacy_sleep_stats[5] == 2u);
            d.clearBootConfirm(); d.clearBackendFlip(); d.postWakeReplaceRequired = false;
            gB.latched = true; gB.unlatched = false;
        }

        // R5-m5: mapDirectSlot evicting a UBWC slot and mapping linear invalidates hasBackendLayout.
        {
            uint64_t pages[256] = {};
            d.directPages = pages; d.directPagesCap = 256;
            d.directOn = true; d.backendActive = true; d.hasBackendLayout = true;
            d.shownSlot = -1; d.pendingSlot = -1; d.stagedSlot = -1; d.unconfirmedSlotMask = 0u;
            d.directClock = 10;
            for (unsigned k = 0; k < 4; ++k) gMappedSlotOwner[k] = d.displayId;
            OSObject m5Old, m5New;
            d.directSlots[0] = {&m5Old, &gMem, &gMem, 0x10000000u, 1, 1, gMem.physical, gMem.physical, gMem.physical, gMem.physical, 1, d.backendStartedGen, d.backendActivationSeq, {true, 4096, 512, 64, 4096 + 512 * 50}, false};
            gMem.wires += 2;
            for (unsigned k = 1; k < 4; ++k)
                d.directSlots[k] = {&m5Old, &gMem, nullptr, 0x10000000u + k * 0x1000000u, 1, 100 + k, gMem.physical, gMem.physical, gMem.physical, gMem.physical, 1, d.backendStartedGen, d.backendActivationSeq, {}, false};
            gCompanion = nullptr;
            const int mapped = d.mapDirectSlot(&m5New, &gMem);
            assert(mapped == 0 && !d.directSlots[0].ubwc.active && !d.hasBackendLayout);
            d.directPages = nullptr;
            for (unsigned k = 0; k < 4; ++k) d.directSlots[k] = {};
        }

        // 23. R7a + R8a regressions: R7-M1, R7-M2, R7-M3, R7-M4, R7-M5, R7-m1, R8-M1, R8-m2, and !ml N-M1 (R8-m3).
        {
            // R7-M1: cancelBackendCommit() between gated steps of runBootBlackReplace() while directBoot==true
            // must cause failure, AND the subsequent async recovery tick must NOT reuse unconfirmed submission 601!
            resetEnv(d, true, true);
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            advanceWakeDisplayCycle(true, 60u);
            d.directBoot = true; d.bootPreFilledBlack = false; d.shownSlot = -1; d.pendingSlot = -1;
            gScanoutSubmission = 600u; d.bootSubmission = 600u; gConfirmedSubmission = 600u;
            d.bootScanoutUncertain = false; d.postWakeReplaceRequired = true;
            gB.unlatched = false; gB.latched = false; gB.autoLatchAfter = 0;
            unsigned stepActs = 0;
            gBeforeRunAction = [&] {
                ++stepActs;
                // Call 1: beginAct; Call 2: stepAct (submits boot 601 -> backendBootConfirmPending=true);
                // Call 3: BEFORE next stepAct, simulate queue cancellation clearing backendBootConfirmPending!
                if (stepActs == 3u) {
                    assert(d.backendBootConfirmPending && d.bootSubmission == 601u);
                    d.cancelBackendCommit();
                    assert(!d.backendBootConfirmPending && d.bootScanoutUncertain && d.directBoot);
                }
            };
            assert(!d.runBootBlackReplace(0u, false));
            gBeforeRunAction = nullptr;
            assert(d.postWakeReplaceRequired && d.bootScanoutUncertain && !queryConfirmedWakeState(60u, false, false));
            // Keep bootScanoutUncertain intact and run the next async recovery tick: MUST submit fresh boot 602,
            // MUST NOT accept unconfirmed 601 via directToBoot() reuse!
            d.postWakeReplaceRetryAfter = 0;
            gB.unlatched = false; gB.latched = false;
            const uint64_t s4BeforeAsync = native_legacy_sleep_stats[4];
            assert(d.stepPostWakeReplaceLocked()); // returns true (deferred awaiting latch for fresh 602!)
            assert(d.postWakeReplaceRequired && d.backendBootConfirmPending && d.bootSubmission == 602u);
            assert(native_legacy_sleep_stats[4] == s4BeforeAsync);
            gB.latched = true;
            d.latchTick();
            assert(!d.postWakeReplaceRequired && !d.bootScanoutUncertain && d.directBoot && gConfirmedSubmission == 602u);
            assert(native_legacy_sleep_stats[4] == s4BeforeAsync + 1u);

            // R7-M2: abandoning a deferred non-boot slot during async GOP-reuse recovery OR failed sync
            // replacement immediately clears gQueuedSlotOwner and gProtectedSlotMask!
            resetEnv(d, true, true);
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            OriginalLegacySwapRequest rM2a, rM2b;
            setupSwap(rM2a, &gSurf, 1301, true);
            setupSwap(rM2b, &gSurf, 1302, true);
            // (a) Async recovery reuses already-current GOP route (bootPreFilledBlack==false so it passes
            //     bootBlackAlreadyConfirmedLocked, fills black, discards deferred slot 1, then directToBoot reuses GOP!).
            d.directBoot = true; d.bootPreFilledBlack = false; d.shownSlot = -1; d.pendingSlot = -1;
            gScanoutSubmission = 610u; d.bootSubmission = 610u; gConfirmedSubmission = 610u;
            d.queue = {&rM2a}; d.validate(&rM2a, false);
            d.deferBackendFlip(&rM2a, 1, 400, 0ull);
            assert(gQueuedSlotOwner[1] == d.displayId && (__atomic_load_n(&gProtectedSlotMask, __ATOMIC_ACQUIRE) & (1u << 1)) != 0u);
            d.postWakeReplaceRequired = true; d.postWakeReplaceRetryAfter = 0;
            assert(!d.stepPostWakeReplaceLocked()); // confirmed via GOP reuse
            assert(!d.backendFlipDeferred && gQueuedSlotOwner[1] == 0u &&
                   (__atomic_load_n(&gProtectedSlotMask, __ATOMIC_ACQUIRE) & (1u << 1)) == 0u);
            // (b) Sync replacement submission failure also clears abandoned deferred non-boot slot 1!
            d.directBoot = false; d.bootPreFilledBlack = false; d.shownSlot = 0; d.pendingSlot = -1;
            d.queue = {&rM2b}; d.validate(&rM2b, false);
            d.deferBackendFlip(&rM2b, 1, 400, 0ull);
            assert(gQueuedSlotOwner[1] == d.displayId && (__atomic_load_n(&gProtectedSlotMask, __ATOMIC_ACQUIRE) & (1u << 1)) != 0u);
            gB.unlatched = true; gB.latched = false;
            d.postWakeReplaceRequired = true;
            assert(!d.runBootBlackReplace(0u, false));
            assert(!d.backendFlipDeferred && gQueuedSlotOwner[1] == 0u &&
                   (__atomic_load_n(&gProtectedSlotMask, __ATOMIC_ACQUIRE) & (1u << 1)) == 0u);
            d.postWakeReplaceRequired = false; gB.unlatched = false; gB.latched = true;

            // R7-M3: producer backend generation change during classifyLinearSource() prepare() (while boot route
            // remains valid) blocks stale GPU offer until the new producer's fence completes!
            resetEnv(d, false, false);
            NativeDpuBackendOps opsM3A = gOps, opsM3B = gOps2;
            opsM3A.stop = nullptr; opsM3B.stop = nullptr; // replacement preserves boot routing (gRoutingDetached==false)
            assert(native_dpu_register_backend(&opsM3A) == 0);
            assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            d.directOn = true; d.directBoot = true; d.bootPreFilledBlack = false; d.shownSlot = -1; d.pendingSlot = -1;
            d.slotForSurface = -1; // force full-screen direct fallback to copy/GPU offer
            d.gpuReady = true; gGpuOfferAccept = true; gGpuOfferCalls = 0;
            gMem.physical = 0x94000000ull;
            queryUbwcHook = [](uint64_t, uint32_t *, uint32_t *, uint32_t *, uint32_t *) { return false; };
            bool switchedGen = false;
            unsigned postFencePreps = 0;
            gMem.onPrepare = [&] {
                if (!switchedGen && d.fenceBackendGen == __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE) &&
                    ++postFencePreps == 2u) { // post-directToBoot classifyLinearSource right before GPU offer!
                    switchedGen = true;
                    assert(native_dpu_register_backend(&opsM3B) == 0);
                    d.gpuReady = false; // new producer B still has pending fence!
                }
            };
            OriginalLegacySwapRequest rM3;
            setupSwap(rM3, &gSurf, 1303, true);
            d.queue = {&rM3}; d.validate(&rM3, false);
            d.kickSwapQueue();
            assert(switchedGen && gGpuOfferCalls == 0 && d.transferred && d.fenceFor == &rM3 && !d.gpuBypassRequest);
            // Once new producer B's fence finishes, fresh approval allows GPU offer!
            gMem.onPrepare = nullptr;
            d.gpuReady = true;
            d.fenceTick();
            assert(gGpuOfferCalls == 1 && d.gpuRequest == &rM3);
            d.finishGpuSwap(0);
            queryUbwcHook = nullptr;
            native_dpu_unregister_backend(&opsM3B);

            // R7-M3 (b) + R9-m3: Concurrent replacement between final generation check and NativeGOPPresenter::offer()
            // gate acquisition is caught by native_legacy_gpu_offer_admit() under gLifecycleLock while pin holds
            // retiring generation safely (proving refs > 0 and blocked retirement BEFORE opening presGate, zero deadlock)!
            resetEnv(d, false, false);
            opsM3A = gOps; opsM3B = gOps2;
            opsM3A.stop = nullptr; opsM3B.stop = nullptr;
            assert(native_dpu_register_backend(&opsM3A) == 0);
            assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
            d.directOn = true; d.directBoot = true; d.bootPreFilledBlack = false; d.shownSlot = -1; d.pendingSlot = -1;
            d.slotForSurface = -1; d.gpuReady = true; gGpuOfferAccept = true; gGpuOfferCalls = 0;
            gMem.physical = 0x94001000ull;
            queryUbwcHook = [](uint64_t, uint32_t *, uint32_t *, uint32_t *, uint32_t *) { return false; };
            NativeGOPPresenter presM3;
            IOLock presGate;
            presM3.gate = &presGate;
            presM3.gpuMode = true; presM3.online = true; presM3.gpuClient = true;
            testPresenter = &presM3;
            const uint64_t offersBeforeM3 = native_gop_gpu_offers;
            std::atomic<bool> offerEntered{false};
            IOLockLock(&presGate); // hold presenter gate so kick thread waits inside presM3.offer()!
            gBeforeGpuOffer = [&] { offerEntered.store(true, std::memory_order_release); };
            OriginalLegacySwapRequest rM3Race;
            setupSwap(rM3Race, &gSurf, 13031, true);
            d.queue = {&rM3Race}; d.validate(&rM3Race, false);
            std::thread kickThread([&] { d.kickSwapQueue(); });
            while (!offerEntered.load(std::memory_order_acquire)) std::this_thread::yield();
            // Spawn concurrent backend replacement while kickThread holds genA pin & waits on presGate!
            const uint64_t genA = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
            std::atomic<bool> replaceDone{false};
            joinBlocked.store(false, std::memory_order_release);
            std::thread replaceThread([&] {
                observeJoin = true;
                assert(native_dpu_register_backend(&opsM3B) == 0);
                observeJoin = false;
                replaceDone.store(true, std::memory_order_release);
            });
            while (!joinBlocked.load(std::memory_order_acquire) &&
                   !replaceDone.load(std::memory_order_acquire))
                std::this_thread::yield();
            // R9-m3: prove genA is STILL referenced and retirement is blocked BEFORE opening presGate!
            assert(__atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE) != genA);
            assert(joinBlocked.load(std::memory_order_acquire));
            assert(!replaceDone.load(std::memory_order_acquire));
            assert(__atomic_load_n(&gBackendGenerations[genA & 1].refs, __ATOMIC_ACQUIRE) > 0u);
            // Release presenter gate: presM3.offer() calls native_legacy_gpu_offer_admit() -> FALSE!
            // kickThread releases genA pin -> replaceThread finishes with zero deadlock!
            IOLockUnlock(&presGate);
            kickThread.join();
            replaceThread.join();
            assert(replaceDone.load(std::memory_order_acquire));
            gBeforeGpuOffer = nullptr; testPresenter = nullptr; queryUbwcHook = nullptr;
            assert(native_gop_gpu_offers == offersBeforeM3 && !d.gpuRequest && d.pendingQueueKick);
            assert(d.reslotSince(&rM3Race) != 0ull); // R9-m1: first gen rejection starts retry budget!
            native_dpu_unregister_backend(&opsM3B);

            // R7-M4: (a) transient -1 classification (first, post-directToBoot, and post-flush_dcache64) preserves
            // per-request bypass and binds gpuBypassNext BEFORE the first fallible classification, counting stat(7) once!
            resetEnv(d, false, false);
            d.directOn = false; d.directBoot = true; gGpuOfferAccept = true;
            gScanoutSubmission = 620u; gConfirmedSubmission = 620u;
            queryUbwcHook = [](uint64_t, uint32_t *, uint32_t *, uint32_t *, uint32_t *) { return false; };
            for (bool useNext : {false, true}) {
                for (unsigned failStage : {1u, 2u, 3u}) {
                    OriginalLegacySwapRequest rM4;
                    setupSwap(rM4, &gSurf, 13040u + (useNext ? 10u : 0u) + failStage, true);
                    d.queue = {&rM4}; d.validate(&rM4, false);
                    if (useNext) { d.gpuBypassRequest = nullptr; d.gpuBypassNext = true; }
                    else { d.setRequestGpuBypass(&rM4, true); d.gpuBypassNext = false; }
                    gGpuOfferCalls = 0; gCopyCalls = 0;
                    const uint32_t stat7Before = native_legacy_swapstat[7];
                    unsigned prepsSeen = 0;
                    bool mapped = false, injectedFail = false;
                    gMem.prepareRet = 0;
                    gMem.onMap = [&] { mapped = true; };
                    gMem.onPrepare = [&] {
                        ++prepsSeen;
                        if ((failStage == 1u && prepsSeen == 1u) ||
                            (failStage == 2u && prepsSeen == 2u) ||
                            (failStage == 3u && mapped)) {
                            injectedFail = true;
                            gMem.prepareRet = -1;
                        }
                    };
                    d.kickSwapQueue();
                    gMem.onPrepare = nullptr; gMem.onMap = nullptr;
                    gMem.prepareRet = 0;
                    assert(injectedFail);
                    assert(d.pendingQueueKick && gGpuOfferCalls == 0 && gCopyCalls == 0);
                    assert(native_legacy_swapstat[7] == stat7Before);
                    assert(d.requestHasGpuBypass(&rM4) && !d.gpuBypassNext);
                    d.consumePendingQueueKick();
                    assert(gGpuOfferCalls == 0 && gCopyCalls == 1 && !d.requestHasGpuBypass(&rM4) && !d.gpuBypassNext);
                    assert(native_legacy_swapstat[7] == stat7Before + 1u);
                    assert(gMem.wires == 0);
                }
            }
            // R7-M4 (b): priority request B preempting parked bypassing request A must NOT erase A's bypass!
            {
                OriginalLegacySwapRequest rA, rB;
                setupSwap(rA, &gSurf, 13091u, true);
                setupSwap(rB, &gSurf, 13092u, true);
                d.queue = {&rA}; d.validate(&rA, false); d.validate(&rB, false);
                d.setRequestGpuBypass(&rA, true);
                gGpuOfferAccept = true; gGpuOfferCalls = 0; gCopyCalls = 0;
                gMem.prepareRet = -1;
                d.kickSwapQueue(); // A parks on transient -1 with per-request bypass preserved
                gMem.prepareRet = 0;
                assert(d.pendingQueueKick && d.requestHasGpuBypass(&rA));
                // Priority request B preempts queue head, gets refused GPU offer + pending CPU fence -> sets bypass on B!
                d.queue = {&rB, &rA};
                gGpuOfferAccept = false; d.gpuReady = false;
                d.pendingQueueKick = false;
                d.kickSwapQueue(); // B sets its own per-request bypass via cpuSourceReady()
                assert(d.requestHasGpuBypass(&rB) && d.requestHasGpuBypass(&rA));
                // B completes CPU copy and clears ONLY B's bypass; A resumes with GPU offer enabled -> MUST skip GPU!
                gGpuOfferAccept = true; d.gpuReady = true; gGpuOfferCalls = 0; gCopyCalls = 0;
                d.fenceTick(); // finishes B and kicks A!
                assert(gGpuOfferCalls == 0 && gCopyCalls == 2 && !d.requestHasGpuBypass(&rA) && !d.requestHasGpuBypass(&rB));
            }
            queryUbwcHook = nullptr;

            // R8-M1: late multilayer promotion inside ensureBackendStarted() evicts unpinned cached slots strictly
            // AFTER releasing its ActiveDpuBackend generation pin so descriptor complete() can synchronously unregister!
            {
                resetEnv(d, false, false);
                NativeDpuBackendOps opsPromo = gOps;
                opsPromo.stop = nullptr;
                assert(native_dpu_register_backend(&opsPromo) == 0);
                OSObject evictSurf;
                IOMemoryDescriptor evictMem;
                evictMem.physical = 0x95000000ull;
                evictSurf.retain(); evictMem.retain(); evictMem.wires = 1;
                d.shownSlot = -1; d.pendingSlot = -1; d.stagedSlot = -1; d.unconfirmedSlotMask = 0u;
                d.directSlots[2] = {&evictSurf, &evictMem, nullptr, 0x30000000u, 1, 1, evictMem.physical, evictMem.physical, evictMem.physical, evictMem.physical, 1, 0, 0, {}, false};
                Display::MultiLayerState promoMl = {};
                d.promoteOnStart = &promoMl;
                unsigned evictCompleteCalls = 0;
                evictMem.onComplete = [&] {
                    ++evictCompleteCalls;
                    const uint64_t curGen = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
                    assert(__atomic_load_n(&gBackendGenerations[curGen & 1].refs, __ATOMIC_SEQ_CST) == 0u);
                    // Synchronous unregister inside complete() MUST NOT deadlock on ensureBackendStarted()'s pin!
                    native_dpu_unregister_backend(&opsPromo);
                };
                assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
                assert(evictCompleteCalls == 1u && evictMem.wires == 0u && native_dpu_active_backend() == nullptr);
                evictMem.onComplete = nullptr;
                d.ml = nullptr; d.promoteOnStart = nullptr;
            }

            // R8-m2: async internal (nullptr request) deferred boot retry passes explicit 50 ms absolute deadline
            // into submitBootFlip() so crossing 50 ms inside canScanout() refuses late presentation!
            {
                resetEnv(d, true, true);
                __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
                __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
                d.directBoot = false; d.bootPreFilledBlack = true; gBootContentOwner = d.displayId;
                d.shownSlot = 0; d.pendingSlot = -1; d.postWakeReplaceRequired = true;
                d.backendFlipDeferred = true; d.backendFlipBoot = true;
                d.backendFlipBootCaller = Display::BootCaller::Recovery;
                d.backendFlipRequest = nullptr;
                d.backendFlipSince = gNow - 49000000ull; // 49 ms elapsed
                gB.presentCalls = 0; gB.canCalls = 0; gB.unlatched = false; gB.latched = true;
                gB.onCanScanout = [&] { gNow += 5000000ull; }; // crosses 50 ms inside canScanout()!
                assert(d.retryDeferredBackendFlip());
                gB.onCanScanout = nullptr;
                assert(gB.canCalls >= 1u && gB.presentCalls == 0 && !d.backendFlipDeferred);
                d.postWakeReplaceRequired = false;
            }

            // R7-M5: an expired inherited deferred boot request (50 ms old) must NOT block internal 100 ms
            // synchronous replacement once the backend clears!
            resetEnv(d, true, true);
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            OriginalLegacySwapRequest rM5Old;
            setupSwap(rM5Old, nullptr, 1306, true);
            d.queue = {&rM5Old}; d.validate(&rM5Old, true);
            const uint64_t oldSince = gNow - 60000000ull; // already past 50 ms request budget!
            d.backendFlipDeferred = true; d.backendFlipBoot = true; d.backendFlipBootCaller = Display::BootCaller::Blank;
            d.backendFlipRequest = &rM5Old; d.backendFlipSince = oldSince;
            d.directBoot = false; d.bootPreFilledBlack = false; d.shownSlot = 0; d.pendingSlot = -1;
            d.postWakeReplaceRequired = true;
            gB.unlatched = true; gB.latched = false; gB.autoLatchAfter = 1; gB.presentCalls = 0; gB.pollCalls = 0;
            unsigned canSeen = 0;
            gB.onCanScanout = [&] {
                if (++canSeen >= 2u) gB.unlatched = false; // becomes ready on 2nd attempt (2 ms << 100 ms)!
            };
            assert(d.runBootBlackReplace(0u, false));
            gB.onCanScanout = nullptr;
            assert(!d.postWakeReplaceRequired && d.directBoot && gB.presentCalls >= 1u);

            // R7-m1: descriptor prepare() pushing gNow past the 50 ms retry deadline prevents BOTH
            // GPU handoff and CPU copy from starting!
            resetEnv(d, false, false);
            d.directOn = false; d.directBoot = true;
            gScanoutSubmission = 630u; gConfirmedSubmission = 630u;
            queryUbwcHook = [](uint64_t, uint32_t *, uint32_t *, uint32_t *, uint32_t *) { return false; };
            for (bool testGpuPath : {true, false}) {
                OriginalLegacySwapRequest rM1;
                setupSwap(rM1, &gSurf, testGpuPath ? 1307u : 1308u, testGpuPath);
                d.queue = {&rM1}; d.validate(&rM1, false);
                d.reslotSince(&rM1, gNow - 49000000ull);
                gGpuOfferAccept = testGpuPath; gGpuOfferCalls = 0; gCopyCalls = 0;
                unsigned preps = 0;
                bool mapped = false, expiredHere = false;
                gMem.onMap = [&] { mapped = true; };
                gMem.onPrepare = [&] {
                    ++preps;
                    // For GPU path: expire on the post-directToBoot classifyLinearSource (2nd prepare);
                    // for CPU path: expire on the post-map/flush_dcache64 resolveLinearAnchorPa!
                    if ((testGpuPath && preps == 2u) || (!testGpuPath && mapped)) {
                        expiredHere = true;
                        gNow += 5000000ull;
                    }
                };
                const size_t cBeforeM1 = gCompleted.size();
                d.kickSwapQueue();
                gMem.onPrepare = nullptr; gMem.onMap = nullptr;
                assert(expiredHere && gGpuOfferCalls == 0 && gCopyCalls == 0);
                assert(gCompleted.size() == cBeforeM1 + 1u && gCompleted.back() == &rM1 && gCompletedTimes.back() == 0);
                assert(gMem.wires == 0);
            }
            queryUbwcHook = nullptr;

            // !ml N-M1 inner rejection (R8-m3): keep gBootContentOwner valid through outer check so kickOnce()
            // enters the blank path, then inject ownership loss inside PE_current_console() right before
            // beginBootWrite() -> hits inner !alreadyBlankInStandby && postWakeReplaceRequired rejection!
            resetEnv(d, true, true);
            OriginalLegacySwapRequest rNm1Blank;
            setupSwap(rNm1Blank, nullptr, 1309, true);
            d.queue = {&rNm1Blank}; d.validate(&rNm1Blank, true);
            d.panelPowerOff = false; __atomic_store_n(&gPanelBlanked, true, __ATOMIC_RELEASE);
            d.standbyRequested = true; __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            d.postWakeReplaceRequired = true; d.bootPreFilledBlack = true; d.directBoot = true;
            gScanoutSubmission = 640u; d.bootSubmission = 640u; gConfirmedSubmission = 640u;
            gBootContentOwner = d.displayId;
            gRetiringSlotMask = 0u; gPendingSubmitSlotMask = 0u; gProtectedSlotLiveMask = 0u;
            d.pendingQueueKick = false;
            bool consoleHookRan = false;
            gOnConsoleQuery = [&] {
                consoleHookRan = true;
                gBootContentOwner = d.displayId + 88ull; // another writer displaced prefill AFTER outer check!
            };
            const unsigned offBeforeNm1 = gStandbyOffCalls;
            const unsigned armsBeforeNm1 = d.latchTimer->arms;
            d.kickSwapQueue();
            gOnConsoleQuery = nullptr;
            assert(consoleHookRan && !d.bootPreFilledBlack && !d.standbyRequested && d.pendingQueueKick && gBootWriter == 0ull);
            assert(gStandbyOffCalls == offBeforeNm1 + 1u && d.latchTimer->arms > armsBeforeNm1);
            d.postWakeReplaceRequired = false;
            resetEnv(d, true, true);
        }
    }

    std::puts("PASS P1/P4 !ml sleepReplace, wake recovery, sleep stats, expireParkedReslot guard, and companion refusal");
}

// Runs in BOTH symbol-present AND symbol-absent builds (ASan/UBSan + TSan), exercising strict
// singleton primary exclusion, 2-thread concurrent start race, mid-start failure & sequential stop->start,
// single-instance start/stop serialization (M5), M4 contended teardown & R10-M3 already-retired stop,
// M10 deferred-startup 1-layer capability fallback, M8/m4 gated 8-slot legacy validation cache,
// M9 failed-activation terminal retry, R10-m2/m5 abandoned copy untake + lastShown(&gMem), and bounded copy retries.
static void testPrimaryOwnershipAndCopyRegressions() {
    Display d;

    // 1. Strict singleton primary exclusion:
    //    (a) While Display A holds the singleton, Display B tryClaimPrimarySingleton() immediately fails with
    //        ZERO global mutations (blank, standby, vblank, gDirectDisplay, wait_awake, backend->start);
    //    (b) Two-thread concurrent tryClaimPrimarySingleton() race -> EXACTLY ONE succeeds every round;
    //    (c) Mid-start failure releases singleton -> B succeeds;
    //    (d) During A's stop() revoke (before releasePrimarySingleton()), B is STILL excluded while A is revoked,
    //        then after releasePrimarySingleton() B starts cleanly;
    //    (e) Single-instance lifecycle Stopping cancels in-flight startProducerSync() & armVsync() (M1/M2);
    //    (f) Independent missing standbyNotifyLock & gSnapshotLock fail closed (m2/m6).
    {
        resetEnv(d, false, false);
        d.releasePrimarySingleton();

        // (a) Live Display A blocks Display B with zero global side effects (and rejected B's stop() is a full no-op, m1):
        Display dispA, dispB;
        IOInterruptEventSource vbA;
        dispA.directOn = false; dispA.directBoot = true; dispA.shownSlot = -1; dispA.bootMapping = &gBootMem.mapObj; dispA.producerReady = true;
        dispB.directOn = false; dispB.directBoot = true; dispB.shownSlot = -1; dispB.bootMapping = &gBootMem.mapObj; dispB.producerReady = true;
        assert(dispA.tryClaimPrimarySingleton() && dispA.isBlankIntentAuthorized());
        assert(dispA.lifecycleState == Display::kLifeStarting);
        // M1: Same-ID reclaim MUST be rejected while Starting, Active, or Stopping!
        assert(!dispA.tryClaimPrimarySingleton());
        dispA.lifecycleState = Display::kLifeActive;
        assert(!dispA.tryClaimPrimarySingleton());
        dispA.vblankOwnerId = installVblank(&vbA);
        const uint64_t vbOwnerA = dispA.vblankOwnerId;
        __atomic_store_n(&gDirectDisplay, &dispA, __ATOMIC_RELEASE);
        dispA.publishValidationBlankIntent(true, __atomic_add_fetch(&dispA.blankIntentSeq, 1ull, __ATOMIC_ACQ_REL));
        dispA.standbyRequested = true;
        assert(dispA.notifyStandbyLocked(true));
        const unsigned on0 = gStandbyOnCalls, off0 = gStandbyOffCalls, wake0 = gWakeCalls;
        const uint64_t retSeq0 = __atomic_load_n(&gRetiringSeq, __ATOMIC_ACQUIRE);
        const unsigned rel0 = __atomic_load_n(&gScanoutReleasedCalls, __ATOMIC_ACQUIRE);

        assert(!dispB.tryClaimPrimarySingleton());
        assert(!dispB.isBlankIntentAuthorized());
        assert(dispB.lifecycleState == Display::kLifeIdle);
        // m1: Rejected B calling full production stop() touches ZERO shared state!
        dispB.runProductionFullStop();
        assert(__atomic_load_n(&gRetiringSeq, __ATOMIC_ACQUIRE) == retSeq0);
        assert(__atomic_load_n(&gScanoutReleasedCalls, __ATOMIC_ACQUIRE) == rel0);
        dispB.applyPowerStateLocked(0); dispB.applyPowerStateLocked(1);
        assert(__atomic_load_n(&gBlankIntentOwner, __ATOMIC_ACQUIRE) == dispA.displayId);
        assert(__atomic_load_n(&gPanelBlanked, __ATOMIC_ACQUIRE) && __atomic_load_n(&gStandbyWantOff, __ATOMIC_ACQUIRE) == 1u);
        assert(__atomic_load_n(&gVblankOwner, __ATOMIC_ACQUIRE) == vbOwnerA);
        assert(__atomic_load_n(&gDirectDisplay, __ATOMIC_ACQUIRE) == &dispA);
        assert(gStandbyOnCalls == on0 && gStandbyOffCalls == off0 && gWakeCalls == wake0);
        // Non-primary instance never gains blank-intent authority even if it checks ownsBlankIntentLocked():
        dispB.primary = false;
        assert(!dispB.isBlankIntentAuthorized());
        dispB.primary = true;

        // (d) During A's stop() revoke (before releasePrimarySingleton), A is Stopping/revoked AND B is STILL blocked;
        //     same-ID reclaim on A while Stopping is ALSO rejected (M1)!
        dispA.lifecycleState = Display::kLifeStopping;
        assert(!dispA.tryClaimPrimarySingleton());
        dispA.runProductionStopRevokeOnly();
        assert(dispA.blankIntentRevoked && !dispA.isBlankIntentAuthorized());
        assert(__atomic_load_n(&gBlankIntentOwner, __ATOMIC_ACQUIRE) == dispA.displayId);
        assert(!dispB.tryClaimPrimarySingleton());
        // Once stop() finishes releasePrimarySingleton() + kLifeStopped, B starts cleanly!
        dispA.releasePrimarySingleton();
        __atomic_store_n(&dispA.lifecycleState, Display::kLifeStopped, __ATOMIC_RELEASE);
        __atomic_store_n(&gDirectDisplay, nullptr, __ATOMIC_RELEASE);
        assert(__atomic_load_n(&gBlankIntentOwner, __ATOMIC_ACQUIRE) == 0ull);
        assert(dispB.tryClaimPrimarySingleton() && dispB.isBlankIntentAuthorized());
        // (c) Full production stop on B releases singleton cleanly -> fresh C succeeds (m2)!
        dispB.runProductionFullStop();
        assert(dispB.lifecycleState == Display::kLifeStopped && __atomic_load_n(&gBlankIntentOwner, __ATOMIC_ACQUIRE) == 0ull);
        Display dispC;
        dispC.directOn = false; dispC.directBoot = true; dispC.shownSlot = -1; dispC.bootMapping = &gBootMem.mapObj; dispC.producerReady = true;
        assert(dispC.tryClaimPrimarySingleton() && dispC.isBlankIntentAuthorized());
        dispC.runProductionFullStop();

        // (b) 2-thread concurrent tryClaimPrimarySingleton() race across 32 rounds: EXACTLY 1 winner per round!
        for (int round = 0; round < 32; ++round) {
            Display t1, t2;
            t1.directOn = t2.directOn = false; t1.shownSlot = t2.shownSlot = -1;
            std::atomic<unsigned> ready{0};
            std::atomic<bool> go{false};
            bool w1 = false, w2 = false;
            std::thread th1([&] {
                ready.fetch_add(1u, std::memory_order_release);
                while (!go.load(std::memory_order_acquire)) std::this_thread::yield();
                w1 = t1.tryClaimPrimarySingleton();
            });
            std::thread th2([&] {
                ready.fetch_add(1u, std::memory_order_release);
                while (!go.load(std::memory_order_acquire)) std::this_thread::yield();
                w2 = t2.tryClaimPrimarySingleton();
            });
            while (ready.load(std::memory_order_acquire) < 2u) std::this_thread::yield();
            go.store(true, std::memory_order_release);
            th1.join(); th2.join();
            assert(w1 != w2);
            if (w1) t1.runProductionFullStop();
            else t2.runProductionFullStop();
            assert(__atomic_load_n(&gBlankIntentOwner, __ATOMIC_ACQUIRE) == 0ull);
        }

        // (e) M1/M2/m2: Concurrent startProducerSync() vs runProductionFullStop() under real thread barrier:
        //     zero leaked timers, armVsync() rejects stopping display, and single-owner stop completes cleanly!
        {
            Display dispCancel;
            dispCancel.directOn = false; dispCancel.shownSlot = -1; dispCancel.bootMapping = &gBootMem.mapObj;
            dispCancel.latchTimer = nullptr; dispCancel.wakeTimer = nullptr;
            assert(dispCancel.tryClaimPrimarySingleton());
            Timer vsyncT;
            assert(dispCancel.loop.addEventSource(&vsyncT) == kIOReturnSuccess);
            dispCancel.vsyncTimer = &vsyncT; dispCancel.mockVsyncWanted = true; dispCancel.vsyncInterval = 16666667ull;
            dispCancel.fenceTimer = nullptr; dispCancel.producerReady = false;
            Timer::next = &dispCancel.fenceTimerObj;
            std::atomic<bool> inSyncRunAction{false}, allowSyncProceed{false};
            gBeforeRunAction = [&] {
                if (!inSyncRunAction.exchange(true, std::memory_order_acq_rel)) {
                    while (!allowSyncProceed.load(std::memory_order_acquire)) std::this_thread::yield();
                }
            };
            bool syncOk = false;
            std::thread tStart([&] { syncOk = dispCancel.startProducerSync(); });
            while (!inSyncRunAction.load(std::memory_order_acquire)) std::this_thread::yield();
            std::thread tStop([&] { dispCancel.runProductionFullStop(); });
            while (__atomic_load_n(&dispCancel.lifecycleState, __ATOMIC_ACQUIRE) != Display::kLifeStopping &&
                   __atomic_load_n(&dispCancel.lifecycleState, __ATOMIC_ACQUIRE) != Display::kLifeStopped)
                std::this_thread::yield();
            allowSyncProceed.store(true, std::memory_order_release);
            tStart.join(); tStop.join();
            gBeforeRunAction = nullptr;
            Timer::next = nullptr;
            assert(!syncOk && dispCancel.fenceTimer == nullptr && !dispCancel.producerReady);
            assert(dispCancel.vsyncTimer == nullptr && !dispCancel.vsyncArmed && dispCancel.loop.addedCount() == 0u);
            assert(dispCancel.lifecycleState == Display::kLifeStopped);
            dispCancel.vsyncTimer = &vsyncT; vsyncT.arms = 0;
            dispCancel.armVsync();
            assert(vsyncT.arms == 0 && !dispCancel.vsyncArmed);
            dispCancel.vsyncTimer = nullptr;
        }

        // (e2) M-new-1 + m-new-2 + m-new-3: REAL extracted production start(provider) vs REAL extracted
        //      production stop(provider) under real thread barriers at BOTH baseStart AND PMinit, PLUS
        //      same-object ABA check (stale startProducerSync(gen1) paused across stop() + gen2 restart)!
        {
            const unsigned savedPm = gBootOfflinePm, savedPhase = gBootOfflinePhase, savedScanout = gBootDpuScanout;
            gBootOfflinePm = 1; gBootOfflinePhase = 4; gBootDpuScanout = 0;
            for (int barrierPoint = 0; barrierPoint < 2; ++barrierPoint) {
                Display dispRace;
                dispRace.primary = false; dispRace.logicalPM = false; dispRace.directOn = false;
                dispRace.bootMapping = nullptr; dispRace.mockBootMap = &gBootMem.mapObj;
                dispRace.fenceTimer = nullptr; dispRace.vsyncTimer = nullptr; dispRace.latchTimer = nullptr; dispRace.wakeTimer = nullptr;
                dispRace.producerReady = false;
                Timer tFence, tVsync, tWake;
                Timer::nextQueue = {&tFence, &tVsync, &tWake};
                IOService provider;
                std::atomic<bool> reached{false}, proceed{false};
                auto barrier = [&] {
                    reached.store(true, std::memory_order_release);
                    while (!proceed.load(std::memory_order_acquire)) std::this_thread::yield();
                };
                if (barrierPoint == 0) dispRace.onBaseStart = barrier;
                else dispRace.onPMInit = barrier;
                bool startOk = false;
                std::thread tStart([&] { startOk = dispRace.start(&provider); });
                while (!reached.load(std::memory_order_acquire)) std::this_thread::yield();
                std::thread tStop([&] { dispRace.runProductionFullStop(&provider); });
                while (__atomic_load_n(&dispRace.lifecycleState, __ATOMIC_ACQUIRE) != Display::kLifeStopping)
                    std::this_thread::yield();
                // stop() MUST wait for activeStartupGen == 0 before tearing down PM / base / bootMapping!
                assert(dispRace.baseStopCalls == 0u && dispRace.pmStopCalls == 0u);
                proceed.store(true, std::memory_order_release);
                tStart.join(); tStop.join();
                Timer::nextQueue.clear();
                assert(!startOk);
                assert(dispRace.lifecycleState == Display::kLifeStopped);
                assert(__atomic_load_n(&dispRace.activeStartupGen, __ATOMIC_ACQUIRE) == 0ull);
                assert(!dispRace.logicalPM && !dispRace.pmActive && dispRace.bootMapping == nullptr);
                assert(dispRace.baseStopCalls == (dispRace.baseStartCalls > 0 && barrierPoint == 1 ? 1u : 0u));
                if (barrierPoint == 1) assert(dispRace.pmInitCalls == 1u && dispRace.pmStopCalls == 1u);
                assert(dispRace.loop.addedCount() == 0u);
                assert(__atomic_load_n(&gBlankIntentOwner, __ATOMIC_ACQUIRE) == 0ull);
                assert(__atomic_load_n(&gPrimaryStartupOwner, __ATOMIC_ACQUIRE) == 0ull);
            }
            // Same-object ABA: old startProducerSync(gen1) paused before runAction, stop completes,
            // fresh gen2 claims the same object -> stale gen1 install MUST abort without touching gen2!
            {
                Display dispAba;
                dispAba.directOn = false; dispAba.shownSlot = -1; dispAba.bootMapping = &gBootMem.mapObj;
                dispAba.latchTimer = nullptr; dispAba.wakeTimer = nullptr;
                dispAba.fenceTimer = nullptr; dispAba.producerReady = false;
                uint64_t gen1 = 0, gen2 = 0;
                assert(dispAba.tryClaimPrimarySingleton(false, &gen1) && gen1 == 1u);
                Timer tOld;
                Timer::next = &tOld;
                std::atomic<bool> oldPaused{false}, releaseOld{false};
                gBeforeRunAction = [&] {
                    if (!oldPaused.exchange(true, std::memory_order_acq_rel)) {
                        while (!releaseOld.load(std::memory_order_acquire)) std::this_thread::yield();
                    }
                };
                bool oldOk = false;
                std::thread tOldSync([&] { oldOk = dispAba.startProducerSync(gen1); });
                while (!oldPaused.load(std::memory_order_acquire)) std::this_thread::yield();
                // m2: Keep gBeforeRunAction callable alive until AFTER tOldSync.join()!
                dispAba.runProductionFullStop();
                assert(dispAba.lifecycleState == Display::kLifeStopped);
                assert(dispAba.tryClaimPrimarySingleton(false, &gen2) && gen2 == 2u);
                assert(dispAba.lifecycleState == Display::kLifeStarting);
                releaseOld.store(true, std::memory_order_release);
                tOldSync.join();
                gBeforeRunAction = nullptr;
                Timer::next = nullptr;
                assert(!oldOk && dispAba.fenceTimer == nullptr && !dispAba.producerReady && dispAba.loop.addedCount() == 0u);
                dispAba.runProductionFullStop();
            }
            // m-new-1: Non-primary candidate running full start() -> cancelSwapsAfterTimeout() -> stop()
            // MUST NOT mutate global blank/panel/wake/protected-owner state!
            {
                __atomic_store_n(&gPanelBlanked, true, __ATOMIC_RELEASE);
                __atomic_store_n(&native_legacy_panel_off, 1u, __ATOMIC_RELEASE);
                gBlankIntentStandbyOff = true;
                __atomic_store_n(&gProtectedOwnerDisplayId, 99999ull, __ATOMIC_RELEASE);
                const uint64_t savedCycle = captureWakeDisplayCycle();
                gBootOfflinePm = 0; gBootDpuScanout = 0;
                Display dispNonPrim;
                dispNonPrim.primary = false; dispNonPrim.logicalPM = false; dispNonPrim.directOn = false;
                dispNonPrim.bootMapping = nullptr; dispNonPrim.mockBootMap = &gBootMem.mapObj;
                dispNonPrim.mockBaseStartPrimary = false;
                dispNonPrim.fenceTimer = nullptr; dispNonPrim.vsyncTimer = nullptr; dispNonPrim.latchTimer = nullptr; dispNonPrim.wakeTimer = nullptr;
                dispNonPrim.producerReady = false;
                Timer tNpFence, tNpWake;
                Timer::nextQueue = {&tNpFence, &tNpWake};
                IOService npProv;
                assert(dispNonPrim.start(&npProv));
                Timer::nextQueue.clear();
                assert(!dispNonPrim.primary && !dispNonPrim.primarySingletonClaimed && !dispNonPrim.primaryStartupClaimed);
                dispNonPrim.cancelSwapsAfterTimeout();
                dispNonPrim.runProductionFullStop(&npProv);
                assert(__atomic_load_n(&gPanelBlanked, __ATOMIC_ACQUIRE) == true);
                assert(__atomic_load_n(&native_legacy_panel_off, __ATOMIC_ACQUIRE) == 1u);
                assert(gBlankIntentStandbyOff == true);
                assert(captureWakeDisplayCycle() == savedCycle);
                assert(__atomic_load_n(&gProtectedOwnerDisplayId, __ATOMIC_ACQUIRE) == 99999ull);
                assert(__atomic_load_n(&gBlankIntentOwner, __ATOMIC_ACQUIRE) == 0ull);
                assert(__atomic_load_n(&gPrimaryStartupOwner, __ATOMIC_ACQUIRE) == 0ull);
                __atomic_store_n(&gPanelBlanked, false, __ATOMIC_RELEASE);
                __atomic_store_n(&native_legacy_panel_off, 0u, __ATOMIC_RELEASE);
                gBlankIntentStandbyOff = false;
                __atomic_store_n(&gProtectedOwnerDisplayId, 0ull, __ATOMIC_RELEASE);
            }
            gBootOfflinePm = savedPm; gBootOfflinePhase = savedPhase; gBootDpuScanout = savedScanout;
        }

        // (e3) B-new (R15a): Concurrent Adreno hwFenceWakeCallback() vs production stop() teardown:
        //      in-flight callback held at barrier inside IOInterruptEventSource::interruptOccurred()
        //      MUST drain BEFORE stop() releases fenceWakeSource, and stale-cookie callback after
        //      release MUST NOT dereference the released source (TSan + ASan clean)!
        {
            Display dispFw;
            resetEnv(dispFw, false, false);
            assert(dispFw.loop.addEventSource(dispFw.fenceTimer) == kIOReturnSuccess);
            dispFw.directOn = false; dispFw.mdp = nullptr; dispFw.mdpMap = nullptr;
            dispFw.directPages = nullptr; dispFw.directPagesCap = 0; dispFw.latchTimer = nullptr;
            regsMap.va = reinterpret_cast<uint8_t *>(dispFw.regs);
            Timer::next = &dispFw.timer;
            IOInterruptEventSource fwSrc;
            IOInterruptEventSource::nextSource = &fwSrc;
            adrenoWakeRegHook = registerAdrenoWake;
            gFenceWakeCb = nullptr; gFenceWakeCookie = nullptr;
            dispFw.startDirect();
            Timer::next = nullptr;
            assert(dispFw.directOn && dispFw.fenceWakeSource == &fwSrc && gFenceWakeCb != nullptr && gFenceWakeCookie != nullptr);
            void (*capturedCb)(void *) = gFenceWakeCb;
            void *capturedCookie = gFenceWakeCookie;
            std::atomic<bool> inCallback{false}, releaseCallback{false};
            fwSrc.onInterrupt = [&] {
                inCallback.store(true, std::memory_order_release);
                while (!releaseCallback.load(std::memory_order_acquire)) std::this_thread::yield();
            };
            std::thread tCb([&] { capturedCb(capturedCookie); });
            while (!inCallback.load(std::memory_order_acquire)) std::this_thread::yield();
            std::thread tStop([&] { dispFw.runProductionFullStop(); });
            while (__atomic_load_n(&gFenceWakeOwner, __ATOMIC_ACQUIRE) != 0ull) std::this_thread::yield();
            // stop() has revoked gFenceWakeOwner and unregistered, and MUST still be waiting for tCb before releasing fwSrc!
            assert(!fwSrc.released.load(std::memory_order_acquire));
            releaseCallback.store(true, std::memory_order_release);
            tCb.join(); tStop.join();
            assert(fwSrc.released.load(std::memory_order_acquire));
            assert(fwSrc.interrupts.load(std::memory_order_acquire) == 1u);
            assert(dispFw.fenceWakeSource == nullptr && dispFw.loop.addedCount() == 0u);
            // Late stale-cookie callback after source release MUST be a no-op (never hits !released assert)!
            fwSrc.onInterrupt = nullptr;
            capturedCb(capturedCookie);
            assert(fwSrc.interrupts.load(std::memory_order_acquire) == 1u);
            adrenoWakeRegHook = nullptr;
            dispFw.mdp = dispFw.regs; dispFw.latchTimer = &dispFw.timer;
        }

        // (f) m2/m6: Independent standbyNotifyLock alloc failure AND independent gSnapshotLock alloc failure
        //     both fail closed cleanly; save & restore heap locks (zero leak)!
        {
            IOLock *savedNotify = __atomic_exchange_n(&gStandbyNotifyLock, nullptr, __ATOMIC_ACQ_REL);
            IOLock *savedSnap = __atomic_exchange_n(&gSnapshotLock, nullptr, __ATOMIC_ACQ_REL);
            gFailLockAlloc = true;
            const unsigned onNoLock = gStandbyOnCalls, offNoLock = gStandbyOffCalls;
            Display dispNoLock;
            assert(!dispNoLock.tryClaimPrimarySingleton());
            assert(!dispNoLock.notifyStandbyLocked(true));
            assert(!dispNoLock.notifyStandbyLocked(false));
            assert(gStandbyOnCalls == onNoLock && gStandbyOffCalls == offNoLock);
            __atomic_store_n(&gStandbyNotifyLock, savedNotify, __ATOMIC_RELEASE);
            assert(!dispNoLock.tryClaimPrimarySingleton());
            assert(__atomic_load_n(&gBlankIntentOwner, __ATOMIC_ACQUIRE) == 0ull);
            assert(dispNoLock.lifecycleState == Display::kLifeIdle);
            gFailLockAlloc = false;
            __atomic_store_n(&gSnapshotLock, savedSnap, __ATOMIC_RELEASE);
        }

        // (g) B1 + M6: Early scaled swap arriving with producerReady==false && fenceTimer==nullptr (BEFORE
        //     startProducerSync()) MUST park cleanly with ZERO null deref, then startProducerSync() publishes
        //     fenceTimer + producerReady=true ON-GATE and drains the parked swap; AND early parked swap before
        //     startDirect() survives PM-off -> PM-on and drains immediately on PM-on!
        {
            Display dispB1;
            resetEnv(dispB1, false, false);
            dispB1.directOn = false; dispB1.directBoot = true; dispB1.shownSlot = -1;
            dispB1.mdp = nullptr; dispB1.mdpMap = nullptr; dispB1.latchTimer = nullptr;
            dispB1.fenceTimer = nullptr; dispB1.producerReady = false;
            dispB1.lifecycleState = Display::kLifeStarting;
            dispB1.gpuReady = false; gIssued = 10; gRetired = 9;
            OriginalLegacySwapRequest rEarlyScaled; setupSwap(rEarlyScaled, &gSurf, 1305, false);
            dispB1.queue = {&rEarlyScaled}; assert(dispB1.validate(&rEarlyScaled));
            dispB1.kickSwapQueue();
            assert(dispB1.pendingQueueKick && !dispB1.transferred && gCompleted.empty() && dispB1.gpuWroteCalls == 0u);
            Timer::next = &dispB1.fenceTimerObj;
            assert(dispB1.startProducerSync());
            Timer::next = nullptr;
            assert(dispB1.producerReady && dispB1.fenceTimer == &dispB1.fenceTimerObj && dispB1.pendingQueueKick);
            dispB1.gpuReady = true; gRetired = 10;
            dispB1.resumeSuspendedConfirmation(true);
            assert(gCompleted.size() == 1 && gCompleted[0] == &rEarlyScaled && gCompletedTimes[0] != 0 && gCopyCalls == 1u);
            dispB1.runProductionFullStop();
        }
        {
            Display dispM6;
            resetEnv(dispM6, false, false);
            assert(dispM6.loop.addEventSource(dispM6.fenceTimer) == kIOReturnSuccess);
            dispM6.directOn = false; dispM6.mdp = nullptr; dispM6.mdpMap = nullptr;
            dispM6.directPages = nullptr; dispM6.directPagesCap = 0; dispM6.latchTimer = nullptr;
            regsMap.va = reinterpret_cast<uint8_t *>(dispM6.regs);
            Timer::next = &dispM6.timer;
            OriginalLegacySwapRequest rEarly; setupSwap(rEarly, &gSurf, 1306);
            dispM6.queue = {&rEarly}; dispM6.validate(&rEarly);
            dispM6.applyPowerStateLocked(0);
            if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
            dispM6.kickSwapQueue();
            assert(dispM6.pendingQueueKick && !dispM6.directOn && !dispM6.latchTimer);
            dispM6.startDirect();
            Timer::next = nullptr;
            assert(dispM6.directOn && dispM6.latchTimer && dispM6.pendingQueueKick);
            if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            dispM6.applyPowerStateLocked(1);
            assert(dispM6.latchRequest == &rEarly && !dispM6.pendingQueueKick);
            dispM6.regs[Display::kCtlFlush / 4] = 0;
            dispM6.latchTick();
            assert(gCompleted.size() == 1 && gCompleted[0] == &rEarly && gCompletedTimes[0] != 0);
            dispM6.runProductionFullStop();
            dispM6.mdp = dispM6.regs; dispM6.latchTimer = &dispM6.timer;
        }
        {
            Display dispM6On;
            resetEnv(dispM6On, false, false);
            assert(dispM6On.loop.addEventSource(dispM6On.fenceTimer) == kIOReturnSuccess);
            dispM6On.directOn = false; dispM6On.mdp = nullptr; dispM6On.mdpMap = nullptr;
            dispM6On.directPages = nullptr; dispM6On.directPagesCap = 0; dispM6On.latchTimer = nullptr;
            regsMap.va = reinterpret_cast<uint8_t *>(dispM6On.regs);
            Timer::next = &dispM6On.timer;
            OriginalLegacySwapRequest rEarlyOn; setupSwap(rEarlyOn, &gSurf, 1307);
            dispM6On.queue = {&rEarlyOn}; dispM6On.validate(&rEarlyOn);
            const unsigned armsBefore = dispM6On.timer.arms;
            dispM6On.startDirect();
            Timer::next = nullptr;
            assert(dispM6On.directOn && dispM6On.latchTimer && dispM6On.pendingQueueKick && dispM6On.timer.arms > armsBefore);
            dispM6On.latchTick();
            assert(dispM6On.latchRequest == &rEarlyOn);
            dispM6On.regs[Display::kCtlFlush / 4] = 0;
            dispM6On.latchTick();
            assert(gCompleted.size() == 1 && gCompleted[0] == &rEarlyOn && gCompletedTimes[0] != 0);
            dispM6On.runProductionFullStop();
            dispM6On.mdp = dispM6On.regs; dispM6On.latchTimer = &dispM6On.timer;
        }

        // (h) M-new-6 (R15a):
        //     (1) External backend start()/present()/poll()/stop() during startDirect(), prepare_sleep_replace(),
        //         note_system_wake_recovery(), and production stop() synchronously re-entering
        //         native_legacy_direct_snapshot() MUST NOT deadlock;
        //     (2) Provider stop() callback during production stop() MUST run strictly OFF-GATE (gInRunAction == 0);
        //     (3) Concurrent native_legacy_direct_snapshot() paused mid-copy vs production stop() drains
        //         gDirectDisplayOps == 0 cleanly before revoke!
        {
            Display dispReent;
            resetEnv(dispReent, true, false);
            assert(dispReent.loop.addEventSource(dispReent.fenceTimer) == kIOReturnSuccess);
            dispReent.directOn = false; dispReent.mdp = nullptr; dispReent.mdpMap = nullptr;
            dispReent.directPages = nullptr; dispReent.directPagesCap = 0; dispReent.latchTimer = nullptr;
            regsMap.va = reinterpret_cast<uint8_t *>(dispReent.regs);
            Timer::next = &dispReent.timer;
            unsigned startReentries = 0, stopReentries = 0, sleepReentries = 0;
            bool stopSawOffGate = false;
            gB.onStart = [&] { ++startReentries; native_legacy_direct_snapshot(); };
            gB.onStop = [&] {
                ++stopReentries;
                stopSawOffGate = (gInRunAction.load(std::memory_order_acquire) == 0u);
                native_legacy_direct_snapshot();
            };
            dispReent.startDirect();
            Timer::next = nullptr;
            assert(dispReent.directOn && dispReent.backendActive && startReentries == 1u);
            assert(__atomic_load_n(&gDirectDisplay, __ATOMIC_ACQUIRE) == &dispReent);
            // Prepare sleep replace & wake recovery re-entering native_legacy_direct_snapshot() from backend callback!
            gB.onCanScanout = [&] { ++sleepReentries; native_legacy_direct_snapshot(); };
            gB.unlatched = false; gB.latched = false; gB.pollCalls = 0; gB.autoLatchAfter = 1;
            gSleepReplaceGen = 55u;
            dispReent.directBoot = false; dispReent.shownSlot = 1; dispReent.shownStride = 400;
            dispReent.directSlots[1] = {&gSurf, &gMem, nullptr, 0x20000000u, 1, 1, gMem.physical, gMem.physical, gMem.physical, gMem.physical, 1, gDpuBackendGen, dispReent.backendActivationSeq, {}, false};
            if (&sheng_display_standby_sleep_replace_gen) {
                assert(native_legacy_display_prepare_sleep_replace(55u));
                assert(sleepReentries >= 1u);
            } else {
                assert(!native_legacy_display_prepare_sleep_replace(55u));
            }
            gSleepReplaceGen = 0u;
            dispReent.directBoot = false; dispReent.shownSlot = 1;
            native_legacy_display_note_system_wake_recovery(56u, false);
            if (!&sheng_display_standby_mmio_ready) {
                dispReent.displayAwakeConfirmed = true;
                assert(dispReent.runBootBlackReplace(0u, false, true));
            }
            assert(sleepReentries >= 1u);
            gB.autoLatchAfter = 0; gB.onCanScanout = nullptr;
            // Concurrent snapshot paused mid-copy vs production stop() -> drains gDirectDisplayOps cleanly!
            dispReent.directBoot = false; dispReent.shownSlot = 1; dispReent.shownStride = 400;
            dispReent.postWakeReplaceRequired = false; dispReent.bootScanoutUncertain = false;
            gScanoutSubmission = 910u; dispReent.slotSubmission = 910u; gConfirmedSubmission = 910u;
            gLastBootWriteSubmission = 0u;
            std::atomic<bool> snapMidCopy{false}, allowSnapEnd{false};
            gMem.reads = 0;
            gMem.afterFirstRow = [&] {
                snapMidCopy.store(true, std::memory_order_release);
                while (!allowSnapEnd.load(std::memory_order_acquire)) std::this_thread::yield();
            };
            std::thread tSnap([&] { native_legacy_direct_snapshot(); });
            while (!snapMidCopy.load(std::memory_order_acquire)) std::this_thread::yield();
            std::thread tStop([&] { dispReent.runProductionFullStop(); });
            while (__atomic_load_n(&gDirectDisplay, __ATOMIC_ACQUIRE) != nullptr) std::this_thread::yield();
            assert(__atomic_load_n(&gDirectDisplayOps, __ATOMIC_ACQUIRE) >= 1u && stopReentries == 0u);
            allowSnapEnd.store(true, std::memory_order_release);
            tSnap.join(); tStop.join();
            gMem.afterFirstRow = nullptr;
            assert(__atomic_load_n(&gDirectDisplayOps, __ATOMIC_ACQUIRE) == 0u);
            assert(stopReentries == 1u && stopSawOffGate && __atomic_load_n(&gDirectDisplay, __ATOMIC_ACQUIRE) == nullptr);
            gB.onStart = nullptr; gB.onStop = nullptr;
            dispReent.mdp = dispReent.regs; dispReent.latchTimer = &dispReent.timer;
        }
    }

    // 2. R10-M2: Already-black shortcuts in stepPostWakeReplaceLocked() and runBootBlackReplace() MUST acquire
    //    BootWrite BEFORE evaluating bootBlackAlreadyConfirmedLocked()!
    {
        resetEnv(d, true, true);
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        d.directBoot = true; d.bootPreFilledBlack = true; d.shownSlot = -1; d.pendingSlot = -1;
        gScanoutSubmission = 720u; d.bootSubmission = 720u; gConfirmedSubmission = 720u;
        gBootContentOwner = d.displayId;
        gRetiringSlotMask = 0u; gPendingSubmitSlotMask = 0u; gProtectedSlotLiveMask = 0u;
        d.unconfirmedSlotMask = 0u; d.postWakeReplaceRequired = true; d.postWakeReplaceRetryAfter = 0;
        const uint64_t s4BeforeM2 = native_legacy_sleep_stats[4];
        gBootWriter = d.displayId + 55ull;
        assert(d.stepPostWakeReplaceLocked());
        assert(d.postWakeReplaceRequired && native_legacy_sleep_stats[4] == s4BeforeM2);
        assert(!d.runBootBlackReplace(0u, false));
        assert(d.postWakeReplaceRequired && native_legacy_sleep_stats[4] == s4BeforeM2);
        gBootContentOwner = d.displayId + 55ull;
        gBootWriter = 0ull;
        gFillCalls = 0; gB.unlatched = false; gB.latched = true;
        assert(!d.stepPostWakeReplaceLocked());
        assert(!d.postWakeReplaceRequired && gFillCalls == 1u && native_legacy_sleep_stats[4] == s4BeforeM2 + 1u);
    }

    // 3. M4 + R10-M3 + R11-M3:
    //    (a) Backend G1 already retired by registry replacement G2 -> A stops -> EnqueueStopStatus::AlreadyRetired
    //        preserves wake cycle & confirmation;
    //    (b) Contended teardown (M4): A's stop enqueues (bumping cycle atomically under gLifecycleLock), registry
    //        drains it as Draining, G2 confirms fresh wake_gen=80 -> A's contended drain path does NOT issue a
    //        delayed unconditional cycle bump that would invalidate wake_gen=80;
    //    (c) Genuine active-backend stop detaches routing and invalidates stale confirmation while preserving wake_gen!
    {
        // (a) R10-M3 already-retired backend in stop():
        Display dispRetA;
        resetEnv(dispRetA, true, true);
        dispRetA.directOn = true; dispRetA.directBoot = false; dispRetA.backendOwned = true;
        assert(native_dpu_register_backend(&gOps2) == 0); // retires G1 (gOps) and drains A's activation!
        advanceWakeDisplayCycle(true, 79u);
        recordConfirmedWakeStateForCycle(captureWakeDisplayCycle(), true);
        assert(queryConfirmedWakeState(79u, true, false));
        dispRetA.runProductionStopRevokeOnly();
        // Revoke itself bumped once for primary singleton revoke; test specifically that enqueuePendingBackendStop
        // returns AlreadyRetired and does not touch gOps2:
        dispRetA.releasePrimarySingleton();
        assert(gB2.stopCalls == 0);
        native_dpu_unregister_backend(&gOps2);

        // (b) M4 + m3: Enqueue transitions Active->Pending and bumps cycle atomically; competing drainer held at
        //     afterStopClaim produces REAL DrainStopStatus::Contended + mismatched-owner no-op, and fresh
        //     wake_gen=80 confirmation survives!
        Display dispM4;
        resetEnv(dispM4, true, true);
        advanceWakeDisplayCycle(true, 80u);
        recordConfirmedWakeStateForCycle(captureWakeDisplayCycle(), true);
        assert(queryConfirmedWakeState(80u, true, false));
        assert(enqueuePendingBackendStop(nullptr, dispM4.backendStartedGen, dispM4.backendActivationSeq, dispM4.displayId) == EnqueueStopStatus::Enqueued);
        // Atomic invalidation happened AT enqueue while preserving wake_gen=80!
        assert(!queryConfirmedWakeState(80u, false, false) && (captureWakeDisplayCycle() >> 32) == 80u);
        // Mismatched owner leaves Pending untouched!
        assert(drainPendingBackendStops(true, 0, dispM4.displayId + 99ull) == DrainStopStatus::Ok);
        assert(hasPendingBackendStopFor(&gOps));
        // Hold competing drainer in Draining via afterStopClaim -> matching owner sees REAL Contended!
        entered = false; resumeCallback = false;
        afterStopClaim = blockCallback;
        std::thread drainer([&] {
            assert(drainPendingBackendStops(true, 0, dispM4.displayId) == DrainStopStatus::Ok);
        });
        waitUntil(entered);
        {
            BackendGuard guard(gLifecycleLock);
            assert(gActivation.state == ActivationState::Draining);
        }
        assert(drainPendingBackendStops(true, 0, dispM4.displayId) == DrainStopStatus::Contended);
        assert(drainPendingBackendStops(true, 0, dispM4.displayId + 99ull) == DrainStopStatus::Ok);
        recordConfirmedWakeStateForCycle(captureWakeDisplayCycle(), true);
        assert(queryConfirmedWakeState(80u, true, false));
        resumeCallback = true;
        drainer.join();
        afterStopClaim = nullptr;
        assert(queryConfirmedWakeState(80u, true, false));
        assert(enqueuePendingBackendStop(nullptr, dispM4.backendStartedGen, dispM4.backendActivationSeq, dispM4.displayId) == EnqueueStopStatus::AlreadyRetired);
        assert(queryConfirmedWakeState(80u, true, false));

        // (c) R11-M3: Active backend stop detaches routing and invalidates stale confirmation while preserving wake_gen=78!
        Display dispBackendA;
        resetEnv(dispBackendA, true, true);
        dispBackendA.directOn = true; dispBackendA.directBoot = true; dispBackendA.backendOwned = true;
        advanceWakeDisplayCycle(true, 78u);
        recordConfirmedWakeStateForCycle(captureWakeDisplayCycle(), true);
        assert(queryConfirmedWakeState(78u, true, false));
        dispBackendA.runProductionStopRevoke();
        assert(__atomic_load_n(&gRoutingDetached, __ATOMIC_ACQUIRE));
        assert(!queryConfirmedWakeState(78u, false, false));
        assert((captureWakeDisplayCycle() >> 32) == 78u);
    }

    // 4. M10 (deferred backend startup failure/absence reconciles 1-layer fallback),
    //    M8 + m4 (gated 8-slot legacy validation protects live/retry slots & rejected 9th blank leaves global state unchanged),
    //    and R10-m2 + m5 (abandoned transient copy retry untakes & subsequent direct latch records real page lastShown==&gMem)!
    {
        // (a) M-new-5 / M10: Deferred startup failure & absence reconcile 1-layer capability fallback EVEN when stale
        //     ml (maxLayers=4, active=true, ubwcEnabled=true) and backendActive remain from a prior activation:
        //     - When routing is intact (!gRoutingDetached, Failed start): single-layer BGRA frame EXECUTES through
        //       copy fallback and completes cleanly (gCopyCalls + 1, non-zero timestamp)!
        //     - When routing is detached (gRoutingDetached after unregister): respects routing uncertainty (0 copies)!
        resetEnv(d, true, false);
        Display::MultiLayerState staleMl{};
        staleMl.maxLayers = 4; staleMl.active = true; staleMl.ubwcEnabled = true; staleMl.yuvEnabled = true;
        staleMl.plans[0].valid = true; staleMl.plans[0].layers[1].active = true;
        d.ml = &staleMl;
        d.backendActive = true; d.backendStartedGen = 999; d.backendStartDeferred = true;
        d.singleLayerFallbacks = 0;
        gB.startFail = true;
        assert(d.ensureBackendStarted() == Display::BackendStartStatus::Failed);
        assert(!d.backendStartDeferred && !d.backendActive && d.singleLayerFallbacks == 1u);
        assert(staleMl.maxLayers == 1u && !staleMl.active && !staleMl.ubwcEnabled && !staleMl.yuvEnabled && staleMl.plans[0].incompatible);
        // Subcase 1 (M8: Failed start, firmware GOP route intact, directOn REMAINS TRUE,
        // gBackendFenceRequired == true, NO legacy Adreno fallback):
        // effective copy fallback MUST query b.ops->querySurfaceFences and complete cleanly!
        d.directOn = true; d.directBoot = true; d.shownSlot = -1;
        __atomic_store_n(&gRoutingDetached, false, __ATOMIC_RELEASE);
        __atomic_store_n(&gBackendFenceRequired, true, __ATOMIC_RELEASE);
        gScanoutSubmission = 760u; d.bootSubmission = 760u; gConfirmedSubmission = 760u;
        auto savedLegacyHook = legacyHook;
        legacyHook = nullptr; // NO alternative Adreno fence provider!
        OriginalLegacySwapRequest rFallbackBgra;
        setupSwap(rFallbackBgra, &gSurf, 14999, true);
        d.queue = {&rFallbackBgra};
        assert(d.addValidated(&rFallbackBgra));
        const size_t compBeforeFb = gCompleted.size();
        const unsigned copyBeforeFb = gCopyCalls;
        const unsigned fqBeforeFb = gB.fenceQueryCalls;
        gIssued = 20; gRetired = 19; d.gpuReady = false;
        d.kickSwapQueue();
        assert(d.fenceFor == &rFallbackBgra && gB.fenceQueryCalls == fqBeforeFb + 1u && gCopyCalls == copyBeforeFb);
        gRetired = 20; d.gpuReady = true;
        d.fenceTick();
        assert(gCompleted.size() == compBeforeFb + 1u && gCompleted.back() == &rFallbackBgra && gCompletedTimes.back() != 0);
        assert(gCopyCalls == copyBeforeFb + 1u && gB.fenceQueryCalls >= fqBeforeFb + 2u);
        // Subcase 1b (M8: Unavailable producer with gBackendFenceRequired == true and NO querySurfaceFences):
        // MUST establish a bounded 50 ms retry deadline via reslotSince and fail unshown instead of polling forever!
        auto savedQueryFences = gOps.querySurfaceFences;
        gOps.querySurfaceFences = nullptr;
        OriginalLegacySwapRequest rNoFenceProv;
        setupSwap(rNoFenceProv, &gSurf, 14997, true);
        d.queue = {&rNoFenceProv};
        assert(d.addValidated(&rNoFenceProv));
        const size_t compBeforeNf = gCompleted.size();
        d.kickSwapQueue();
        assert(d.fenceFor == &rNoFenceProv && d.reslotSince(&rNoFenceProv) != 0ull && d.fenceTimerObj.arms > 0u);
        gNow += 60000000ull; // past 50 ms budget
        d.fenceTick();
        assert(gCompleted.size() == compBeforeNf + 1u && gCompleted.back() == &rNoFenceProv && gCompletedTimes.back() == 0);
        gOps.querySurfaceFences = savedQueryFences;
        legacyHook = savedLegacyHook;
        // Subcase 2 (Absent after unregister detaches routing): reconciles stale ml AND respects routing uncertainty!
        gB.startFail = false;
        d.directOn = true;
        staleMl.maxLayers = 4; staleMl.active = true; staleMl.ubwcEnabled = true; d.backendActive = true; d.backendStartedGen = 999;
        native_dpu_unregister_backend(&gOps);
        __atomic_store_n(&gRoutingDetached, true, __ATOMIC_RELEASE);
        d.backendStartDeferred = true;
        const unsigned fbBeforeAbs = d.singleLayerFallbacks;
        assert(d.ensureBackendStarted() == Display::BackendStartStatus::Absent);
        assert(!d.backendStartDeferred && !d.backendActive && d.singleLayerFallbacks == fbBeforeAbs + 1u);
        assert(staleMl.maxLayers == 1u && !staleMl.active && !staleMl.ubwcEnabled);
        d.directOn = false;
        OriginalLegacySwapRequest rDetachedBgra;
        setupSwap(rDetachedBgra, &gSurf, 14998, true);
        d.queue = {&rDetachedBgra};
        assert(d.addValidated(&rDetachedBgra));
        const unsigned copyBeforeDet = gCopyCalls;
        d.kickSwapQueue();
        assert(gCompleted.back() == &rDetachedBgra && gCompletedTimes.back() == 0 && gCopyCalls == copyBeforeDet);
        d.ml = nullptr;

        // (b) M-new-2 + M-new-3 + m-new-4:
        //     - 7 queued + 8th accepted-but-not-yet-queued validation (A) MUST NOT be pruned even after >100 ms
        //       elapsed with NO in-flight guard (20 ms agedOut heuristic deleted!);
        //     - Rejected 9th BLANK swap leaves gPanelBlanked/epoch/standby unchanged;
        //     - Previously observed queued slot removed from queue IS pruned immediately;
        //     - Recycled request address clears stale terminal/retry/gpuBypassRequest/traceRequestIds on gated reuse;
        //     - Off-loop rejectLegacyValidatedOffLoop() NEVER cancels fenceTimer or clears gpuBypassRequest off-gate!
        resetEnv(d, false, false);
        d.directOn = false; d.directBoot = true; d.shownSlot = -1;
        OriginalLegacySwapRequest rSlots[9];
        d.queue.clear();
        for (unsigned i = 0; i < 7; ++i) {
            setupSwap(rSlots[i], &gSurf, 15000 + i, true);
            d.queue.push_back(&rSlots[i]);
            assert(d.validate(&rSlots[i], false));
        }
        setupSwap(rSlots[7], &gSurf, 15007, true);
        assert(d.addValidated(&rSlots[7]));
        // Advance 100 ms with ZERO in-flight guard: rSlots[7] was never observed queued -> MUST survive!
        gNow += 100000000ull;
        setupSwap(rSlots[8], nullptr, 15008, true);
        d.reslotSince(&rSlots[0], gNow);
        const unsigned raBeforeFull = gRunActionCalls.load(std::memory_order_relaxed);
        const uint64_t epBeforeFull = __atomic_load_n(&gBlankIntentEpoch, __ATOMIC_ACQUIRE);
        const unsigned onBeforeFull = gStandbyOnCalls;
        assert(!d.validate(&rSlots[8], true)); // rejected!
        assert(gRunActionCalls.load(std::memory_order_relaxed) > raBeforeFull);
        assert(d.isValidated(&rSlots[7]) && d.isValidated(&rSlots[0]) && d.reslotSince(&rSlots[0]) == gNow && !d.isValidated(&rSlots[8]));
        assert(!__atomic_load_n(&gPanelBlanked, __ATOMIC_ACQUIRE) &&
               __atomic_load_n(&gBlankIntentEpoch, __ATOMIC_ACQUIRE) == epBeforeFull &&
               gStandbyOnCalls == onBeforeFull); // m4: rejected 9th blank left global state untouched!
        // Once rSlots[7] is observed queued and then removed from queue, 9th blank succeeds!
        d.queue.push_back(&rSlots[7]);
        assert(!d.validate(&rSlots[8], true));
        d.queue.pop_back();
        assert(d.validate(&rSlots[8], true));
        assert(d.isValidated(&rSlots[8]) && !d.isValidated(&rSlots[7]) && __atomic_load_n(&gPanelBlanked, __ATOMIC_ACQUIRE));
        __atomic_store_n(&gPanelBlanked, false, __ATOMIC_RELEASE);
        // m-new-4 + M-new-2 + M12: recycled address with stale gpuBypassRequest, fenceFor, fenceTarget, and traceRequestIds
        d.rememberFailedRetirement(&rSlots[0]);
        d.gpuBypassRequest = &rSlots[0];
        d.fenceFor = &rSlots[0];
        d.fenceForGen = d.validatedGenOf(&rSlots[0]);
        d.fenceCaptured = true;
        d.fenceTarget = 10u;
        d.fenceTimerObj.cancels = 0;
        for (unsigned i = 0; i < 8; ++i) if (d.validated[i] == &rSlots[0]) d.traceRequestIds[i] = 4242ull;
        assert(d.requestHasTerminalFailure(&rSlots[0]) && d.reslotSince(&rSlots[0]) == gNow);
        // While still queued, off-loop reject MUST NOT touch fenceFor, fenceTimer, or gpuBypassRequest!
        d.rejectLegacyValidatedOffLoop(&rSlots[0], 0ull, false);
        assert(d.isValidated(&rSlots[0]) && d.gpuBypassRequest == &rSlots[0] && d.fenceFor == &rSlots[0] && d.fenceTimerObj.cancels == 0u);
        assert(d.addValidated(&rSlots[0]));
        assert(d.requestHasTerminalFailure(&rSlots[0]) && d.reslotSince(&rSlots[0]) == gNow);
        // M12: Drop from family queue WHILE stale d.fenceFor == &rSlots[0] STILL MATCHES!
        // DO NOT manually clear d.fenceFor -> addValidated(&rSlots[0]) MUST detect !isFamilyOwnedLegacyLocked,
        // automatically release stale fenceFor + cancel fenceTimerObj + clear gpuBypassRequest/traceRequestIds/terminalFailure!
        d.queue.erase(d.queue.begin());
        assert(d.fenceFor == &rSlots[0]);
        assert(d.addValidated(&rSlots[0]));
        assert(!d.requestHasTerminalFailure(&rSlots[0]) && d.reslotSince(&rSlots[0]) == 0ull);
        assert(d.gpuBypassRequest == nullptr && d.fenceFor == nullptr && d.fenceForGen == 0ull && !d.fenceCaptured);
        assert(d.fenceTimerObj.cancels >= 1u);
        for (unsigned i = 0; i < 8; ++i) if (d.validated[i] == &rSlots[0]) assert(d.traceRequestIds[i] == 0ull);
        // Even if a stale fenceFor/fenceForGen survived somehow on an older gen, gpuWrote() recaptures a fresh target!
        d.fenceFor = &rSlots[0];
        d.fenceForGen = d.validatedGenOf(&rSlots[0]) - 1ull; // stale gen!
        d.fenceCaptured = true; d.fenceTarget = 10u;
        gIssued = 55u; gRetired = 50u; d.gpuReady = false;
        assert(!d.gpuWrote(&rSlots[0], nullptr, &d.pendingE1));
        assert(d.fenceFor == &rSlots[0] && d.fenceForGen == d.validatedGenOf(&rSlots[0]) && d.fenceTarget == 55u);
        d.clearFenceIdentity();
        // Non-sticky unobserved duplicate also clears traceRequestIds[i]!
        for (unsigned i = 0; i < 8; ++i) if (d.validated[i] == &rSlots[0]) d.traceRequestIds[i] = 7777ull;
        assert(d.addValidated(&rSlots[0]));
        for (unsigned i = 0; i < 8; ++i) if (d.validated[i] == &rSlots[0]) assert(d.traceRequestIds[i] == 0ull);
        // Off-loop rejection on unqueued sticky entry dispatches gated cleanup (clears gpuBypassRequest ON-GATE, never off-gate)!
        d.gpuBypassRequest = &rSlots[0];
        d.markLegacyObservedQueued(&rSlots[0]);
        const unsigned raBeforeRej = gRunActionCalls.load(std::memory_order_relaxed);
        d.rejectLegacyValidatedOffLoop(&rSlots[0], 0ull, false);
        assert(gRunActionCalls.load(std::memory_order_relaxed) > raBeforeRej);
        assert(!d.isValidated(&rSlots[0]) && d.gpuBypassRequest == nullptr);

        // (d) M4 (R14a): Pipelined legacy request A with ZERO retry timestamp preempted by priority head B
        //     times out -> activateOnlyPendingSwap(A) fails -> marked terminal -> tryStageNext() skips A while
        //     B latches -> B retires -> A retires as FAILED (ts==0) without EVER being resubmitted!
        {
            Display dispM4Pipe;
            resetEnv(dispM4Pipe, true, true);
            dispM4Pipe.gopDirectPipeline = true;
            dispM4Pipe.directBoot = false; dispM4Pipe.shownSlot = 0;
            OriginalLegacySwapRequest rA, rB;
            setupSwap(rA, &gSurf, 15100, true);
            setupSwap(rB, &gSurf, 15101, true);
            dispM4Pipe.queue = {&rA};
            assert(dispM4Pipe.validate(&rA));
            assert(dispM4Pipe.reslotSince(&rA) == 0ull);
            dispM4Pipe.kickSwapQueue();
            assert(dispM4Pipe.latchRequest == &rA && dispM4Pipe.reslotSince(&rA) == 0ull);
            dispM4Pipe.queue.insert(dispM4Pipe.queue.begin(), &rB);
            assert(dispM4Pipe.validate(&rB));
            gB.unlatched = true; gB.latched = false;
            gNow += 500000001ull;
            dispM4Pipe.latchTick();
            assert(dispM4Pipe.requestHasTerminalFailure(&rA) && gCompleted.empty());
            // B was deferred while backend was unlatched -> clear unlatched, latchTick() submits B!
            gB.unlatched = false; dispM4Pipe.slotForSurface = 2;
            if (dispM4Pipe.backendFlipDeferred) { gNow += 500000ull; dispM4Pipe.latchTick(); }
            else dispM4Pipe.kickSwapQueue();
            assert(dispM4Pipe.latchRequest == &rB && dispM4Pipe.stagedRequest == nullptr);
            dispM4Pipe.tryStageNext(); // M4: explicitly verify tryStageNext() excludes terminal rA!
            assert(dispM4Pipe.stagedRequest == nullptr);
            const unsigned presBeforeB = gB.presentCalls;
            gB.latched = true; gNow += 1000000ull;
            dispM4Pipe.latchTick();
            assert(gCompleted.size() == 2 && gCompleted[0] == &rB && gCompletedTimes[0] != 0);
            assert(gCompleted[1] == &rA && gCompletedTimes[1] == 0);
            assert(gB.presentCalls == presBeforeB && !dispM4Pipe.isValidated(&rA));
        }

        // (e) M-new-7 + M-new-8 (R15a): Two DISTINCT descriptors (gSurfA/gMemA vs gSurfB/gMemB):
        //     - Frame A gets a 50 ms refusal deadline, submits & confirms at +49 ms, fails activation behind B;
        //     - rememberConfirmedRetirement(A) clears retrySince, blocks rememberFailedRetirement(A) overwrite;
        //     - Priority B displays gMemB and retires -> scanReturn.lastShown() == &gMemB;
        //     - Clock advances past A's original 50 ms deadline -> expireParkedReslot() retires A as CONFIRMED
        //       (NOT failed!) with original confirmedTime, keeps scanReturn.lastShown() == &gMemB, hands back
        //       &gMemA (NOT live &gMemB!), and reports 0 scan-return overlaps!
        {
            Display dispM7;
            resetEnv(dispM7, true, true);
            dispM7.gopDirectPipeline = true;
            dispM7.directBoot = false; dispM7.shownSlot = 0;
            OSObject surfA, surfB;
            IOMemoryDescriptor memA, memB;
            memA.physical = 0x52000000ull; memB.physical = 0x53000000ull;
            gSurfDescMap[&surfA] = &memA;
            gSurfDescMap[&surfB] = &memB;
            __atomic_store_n(&native_legacy_scan_return[2], 0u, __ATOMIC_RELEASE);
            OriginalLegacySwapRequest rConfA, rPrioB;
            setupSwap(rConfA, &surfA, 15200, true);
            setupSwap(rPrioB, &surfB, 15201, true);
            dispM7.queue = {&rConfA};
            assert(dispM7.validate(&rConfA));
            // Start A's 50 ms refusal budget BEFORE submitting A!
            const uint64_t tStartBudget = gNow;
            dispM7.reslotSince(&rConfA, tStartBudget);
            gNow += 49000000ull; // +49 ms (just inside 50 ms budget)
            dispM7.slotForSurface = 1;
            dispM7.kickSwapQueue();
            assert(dispM7.latchRequest == &rConfA);
            dispM7.queue.insert(dispM7.queue.begin(), &rPrioB);
            assert(dispM7.validate(&rPrioB));
            gB.latched = true; gNow += 1000000ull; // +50 ms: A confirms!
            const uint64_t expectedConfTime = gNow;
            dispM7.slotForSurface = 2;
            dispM7.latchTick();
            assert(dispM7.requestHasConfirmedPendingRetire(&rConfA));
            assert(dispM7.reslotSince(&rConfA) == 0ull); // M-new-7: submission budget cleared on confirmation!
            dispM7.rememberFailedRetirement(&rConfA);    // M-new-7: mutual exclusion — cannot overwrite confirmed!
            assert(!dispM7.requestHasTerminalFailure(&rConfA) && dispM7.requestHasConfirmedPendingRetire(&rConfA));
            assert(dispM7.latchRequest == &rPrioB && dispM7.stagedRequest == nullptr);
            dispM7.tryStageNext();
            assert(dispM7.stagedRequest == nullptr);
            // B confirms and retires FIRST; verify lastShown() == &memB, then advance past 50 ms and run expireParkedReslot()!
            const unsigned presAfterB = gB.presentCalls;
            gB.latched = true; gNow += 2000000ull; // +52 ms
            dispM7.deferContinuationKick = true;
            dispM7.latchTick();
            dispM7.deferContinuationKick = false;
            assert(gCompleted.size() == 1 && gCompleted[0] == &rPrioB && gCompletedTimes[0] != 0);
            assert(dispM7.shownSlot == 2 && dispM7.scanReturn.lastShown() == &memB);
            // Now A is head at +60 ms (well past original 50 ms budget!) and even during system sleep:
            gNow = tStartBudget + 60000000ull;
            __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
            assert(dispM7.expireParkedReslot()); // M-new-7: retires CONFIRMED (not failed!)
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            assert(gCompleted.size() == 2 && gCompleted[1] == &rConfA && gCompletedTimes[1] == expectedConfTime);
            assert(gCollectRcs[1] == kIOReturnSuccess); // NOT suppressed as unshown!
            assert(gB.presentCalls == presAfterB && !dispM7.isValidated(&rConfA));
            // M-new-8: Live displayed page memB MUST remain lastShown() and NOT be returned; 0 overlaps!
            assert(dispM7.scanReturn.lastShown() == &memB);
            assert(dispM7.scanReturn.back(&memA) && !dispM7.scanReturn.back(&memB));
            assert(__atomic_load_n(&native_legacy_scan_return[2], __ATOMIC_ACQUIRE) == 0u);
            gSurfDescMap.clear();
            dispM7.runProductionFullStop();
        }

        // (f) m-new-6: failedRetireRetries is bound to request identity AND cleared in stop() revoke!
        {
            Display dispRetry;
            resetEnv(dispRetry, false, false);
            dispRetry.directOn = false; dispRetry.directBoot = true; dispRetry.shownSlot = -1;
            OriginalLegacySwapRequest rRet1, rRet2;
            setupSwap(rRet1, &gSurf, 15300, true);
            setupSwap(rRet2, &gSurf, 15301, true);
            dispRetry.queue = {&rRet1, &rRet2};
            assert(dispRetry.validate(&rRet1) && dispRetry.validate(&rRet2));
            dispRetry.rememberFailedRetirement(&rRet1);
            dispRetry.rememberFailedRetirement(&rRet2);
            dispRetry.failedRetireRetries = Display::kMaxFailedRetireRetries;
            dispRetry.failedRetireRequest = &rRet1;
            // Switching head to rRet2 resets budget for rRet2!
            dispRetry.queue.erase(dispRetry.queue.begin());
            dispRetry.advanceQueueAfterCompletion(&rRet2, false, false);
            assert(dispRetry.failedRetireRequest == &rRet2 && dispRetry.failedRetireRetries == 1u);
            // Exhaust budget on rRet2 then stop() -> revoke MUST clear both counter and request pointer!
            dispRetry.failedRetireRetries = Display::kMaxFailedRetireRetries;
            dispRetry.runProductionFullStop();
            assert(dispRetry.failedRetireRetries == 0u && dispRetry.failedRetireRequest == nullptr);
        }

        // Non-IOSurface swap retires unshown cleanly instead of stranding!
        resetEnv(d, false, false);
        d.directOn = false; d.directBoot = true; d.shownSlot = -1;
        OSObject badSurf; badSurf.cls = "NotIOSurface";
        OriginalLegacySwapRequest rBadSurf;
        setupSwap(rBadSurf, &badSurf, 15009, true);
        d.queue = {&rBadSurf};
        { BackendGuard guard(d.legacyValLock); for (auto &v : d.validated) v = nullptr; }
        assert(d.addValidated(&rBadSurf));
        const size_t cBad0 = gCompleted.size();
        d.kickSwapQueue();
        assert(gCompleted.size() == cBad0 + 1u && gCompleted.back() == &rBadSurf && gCompletedTimes.back() == 0);

        // (c) R10-m2 + m5: Abandoned transient copy retry calls untake(request) so subsequent direct mapping
        //     latches, retires, and records the REAL page in scanReturn.lastShown() == &gMem!
        resetEnv(d, true, true);
        d.directBoot = true; d.shownSlot = -1;
        gScanoutSubmission = 750u; d.bootSubmission = 750u; gConfirmedSubmission = 750u;
        OriginalLegacySwapRequest rCopyRetry;
        setupSwap(rCopyRetry, &gSurf, 15010, true);
        d.queue = {&rCopyRetry}; assert(d.validate(&rCopyRetry, false));
        d.slotForSurface = -1; // force copy fallback first
        gMem.failMap = true;   // trigger transient handleCpuPrepFailure after noteScanTaken(&rCopyRetry, &scanBlank)!
        d.kickSwapQueue();
        gMem.failMap = false;
        assert(d.pendingQueueKick && d.seqOf(&rCopyRetry) == 0ull); // untaken!
        // Next retry succeeds via direct slot -> latch & retire -> assert lastShown() == &gMem (m5)!
        d.slotForSurface = 1;
        gB.unlatched = false;
        d.resumeSuspendedConfirmation(true);
        assert(d.latchRequest == &rCopyRetry && d.seqOf(&rCopyRetry) != 0ull);
        gB.latched = true; gNow += 1000000ull; d.latchTick();
        assert(!d.latchRequest && d.shownSlot == 1 && d.scanReturn.lastShown() == &gMem);
    }

    // 5. R7-M4 + R11-m2: copy-only display (latchTimer=nullptr, wakeTimer=&copyWakeTimer) exercising REAL
    //    timer callback resumeSuspendedConfirmation(true) across conversion OOM -> map OOM -> early
    //    native_legacy_prepare_scanout() OOM -> 50 ms expiry, plus scaled half-float OOM vs bad-layout and
    //    deterministic console-mismatch retirement!
    {
        Display copyDisp;
        resetEnv(copyDisp, false, false);
        copyDisp.directOn = false; copyDisp.directBoot = true; gEarlyRetire = 0;
        copyDisp.latchTimer = nullptr; copyDisp.wakeTimer = &copyDisp.copyWakeTimer;
        gScanoutSubmission = 700u; gConfirmedSubmission = 700u;
        gSurfaceFormat = 0x52476841u; gSurfaceStride = 800;
        NativeGOPPresenter presHalf;
        IOLock halfGate;
        presHalf.gate = &halfGate;
        presHalf.gpuMode = true; presHalf.online = true; presHalf.gpuClient = true;
        testPresenter = &presHalf;
        // (a) Non-early half-float GPU failure -> convertHalfRows OOM -> real wakeFired retry succeeds with 0 second GPU offer!
        OriginalLegacySwapRequest rHalf;
        setupSwap(rHalf, &gSurf, 1401, true);
        copyDisp.queue = {&rHalf}; copyDisp.validate(&rHalf, false);
        gGpuOfferCalls = 0; gCopyCalls = 0;
        const uint32_t stat7Half0 = native_legacy_swapstat[7];
        copyDisp.kickSwapQueue();
        assert(gGpuOfferCalls == 1u && copyDisp.gpuRequest == &rHalf && !copyDisp.gpuRetired);
        assert(native_legacy_swapstat[7] == stat7Half0 + 1u);
        gConvertHalfFail = true;
        copyDisp.finishGpuSwap(-1);
        assert(gGpuOfferCalls == 1u && gCopyCalls == 0u);
        assert(copyDisp.requestHasGpuBypass(&rHalf) && copyDisp.pendingQueueKick && copyDisp.reslotSince(&rHalf) != 0ull);
        assert(copyDisp.copyWakeTimer.arms > 0u);
        gConvertHalfFail = false;
        copyDisp.resumeSuspendedConfirmation(true); // real wakeTimer callback!
        assert(gGpuOfferCalls == 1u && gCopyCalls == 1u && !copyDisp.requestHasGpuBypass(&rHalf));
        assert(native_legacy_swapstat[7] == stat7Half0 + 1u);
        // (b) Conversion OOM -> map OOM -> real wakeTimer callback past 50 ms expires cleanly!
        OriginalLegacySwapRequest rHalfMapOom;
        setupSwap(rHalfMapOom, &gSurf, 1402, true);
        copyDisp.queue = {&rHalfMapOom}; copyDisp.validate(&rHalfMapOom, false);
        copyDisp.setRequestGpuBypass(&rHalfMapOom, true);
        gConvertHalfFail = true; gGpuOfferCalls = 0; gCopyCalls = 0;
        const size_t compBeforeMapOom = gCompleted.size();
        copyDisp.kickSwapQueue();
        assert(gGpuOfferCalls == 0u && copyDisp.requestHasGpuBypass(&rHalfMapOom) && copyDisp.pendingQueueKick);
        const uint64_t mapOomSince = copyDisp.reslotSince(&rHalfMapOom);
        gConvertHalfFail = false; gMem.failMap = true;
        const unsigned wakeArmsBeforeMap = copyDisp.copyWakeTimer.arms;
        __atomic_add_fetch(&gNow, 10000000ull, __ATOMIC_RELEASE);
        copyDisp.resumeSuspendedConfirmation(true); // real wakeTimer callback!
        assert(copyDisp.pendingQueueKick && copyDisp.requestHasGpuBypass(&rHalfMapOom) && copyDisp.reslotSince(&rHalfMapOom) == mapOomSince);
        assert(copyDisp.copyWakeTimer.arms > wakeArmsBeforeMap && gCompleted.size() == compBeforeMapOom);
        __atomic_add_fetch(&gNow, 50000000ull, __ATOMIC_RELEASE);
        copyDisp.resumeSuspendedConfirmation(true); // real wakeTimer callback expires at >50 ms!
        assert(gGpuOfferCalls == 0u && gCopyCalls == 0u && !copyDisp.requestHasGpuBypass(&rHalfMapOom));
        assert(gCompleted.size() == compBeforeMapOom + 1u && gCompleted.back() == &rHalfMapOom && gCompletedTimes.back() == 0);
        gMem.failMap = false;
        // (c) Scaled half-float: missing LUT -> early native_legacy_prepare_scanout() failure -> re-arms timer -> retires at 50 ms!
        OriginalLegacySwapRequest rEarlyPrep;
        setupSwap(rEarlyPrep, &gSurf, 14020, false);
        copyDisp.queue = {&rEarlyPrep}; copyDisp.validate(&rEarlyPrep, false);
        gHalfTableNull = true; gCopyCalls = 0;
        const size_t compBeforeEarlyPrep = gCompleted.size();
        copyDisp.kickSwapQueue();
        assert(copyDisp.pendingQueueKick && copyDisp.reslotSince(&rEarlyPrep) != 0ull);
        gHalfTableNull = false; gPrepareScanoutFail = true;
        const unsigned wakeArmsBeforePrep = copyDisp.copyWakeTimer.arms;
        __atomic_add_fetch(&gNow, 10000000ull, __ATOMIC_RELEASE);
        copyDisp.resumeSuspendedConfirmation(true); // hits early :7541 prepare_scanout failure -> MUST re-arm!
        assert(copyDisp.pendingQueueKick && copyDisp.copyWakeTimer.arms > wakeArmsBeforePrep && gCompleted.size() == compBeforeEarlyPrep);
        __atomic_add_fetch(&gNow, 50000000ull, __ATOMIC_RELEASE);
        copyDisp.resumeSuspendedConfirmation(true); // retires cleanly past 50 ms!
        gPrepareScanoutFail = false;
        assert(gCompleted.size() == compBeforeEarlyPrep + 1u && gCompleted.back() == &rEarlyPrep && gCompletedTimes.back() == 0);
        // (d) Deterministic layout failure (!blitted with valid LUT) and console mismatch retire immediately!
        OriginalLegacySwapRequest rScaledBad, rConsoleBad;
        setupSwap(rScaledBad, &gSurf, 14022, false);
        setupSwap(rConsoleBad, &gSurf, 14023, true);
        copyDisp.queue = {&rScaledBad}; copyDisp.validate(&rScaledBad, false);
        gBlitFail = true; gCopyCalls = 0;
        const size_t compBeforeBad = gCompleted.size();
        copyDisp.kickSwapQueue();
        gBlitFail = false;
        assert(!copyDisp.pendingQueueKick && gCompleted.size() == compBeforeBad + 1u && gCompleted.back() == &rScaledBad && gCompletedTimes.back() == 0);
        copyDisp.queue = {&rConsoleBad}; copyDisp.validate(&rConsoleBad, false);
        gConsoleFail = true;
        copyDisp.kickSwapQueue();
        gConsoleFail = false;
        assert(!copyDisp.pendingQueueKick && gCompleted.size() == compBeforeBad + 2u && gCompleted.back() == &rConsoleBad && gCompletedTimes.back() == 0);
        gConvertHalfFail = false; testPresenter = nullptr;
    }

    // 6. R8-m1 + R10-m2: (a) late ml promotion during map() + cpuSourceReady() calls untake(request);
    //    (b) failed non-early GPU offer calls untake(request) before next kick promotes at :7557!
    {
        resetEnv(d, false, false);
        NativeDpuBackendOps opsR8A = gOps, opsR8B = gOps2;
        opsR8A.stop = nullptr; opsR8B.stop = nullptr;
        assert(native_dpu_register_backend(&opsR8A) == 0);
        assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
        d.directOn = true; d.directBoot = true; d.bootPreFilledBlack = false; d.shownSlot = -1; d.pendingSlot = -1;
        d.slotForSurface = -1; d.gpuReady = true; gEarlyRetire = 0;
        NativeGOPPresenter presR8;
        IOLock r8Gate;
        presR8.gate = &r8Gate;
        presR8.gpuMode = true; presR8.online = true; presR8.gpuClient = true;
        testPresenter = &presR8;
        OriginalLegacySwapRequest rM1Promo;
        setupSwap(rM1Promo, &gSurf, 1403, true);
        d.queue = {&rM1Promo}; d.validate(&rM1Promo, false);
        const uint32_t stat7R8 = native_legacy_swapstat[7];
        gGpuOfferCalls = 0; gCopyCalls = 0;
        d.kickSwapQueue();
        assert(gGpuOfferCalls == 1u && d.gpuRequest == &rM1Promo && native_legacy_swapstat[7] == stat7R8 + 1u);
        Display::MultiLayerState r8Ml = {};
        bool promotedInMap = false;
        gMem.onMap = [&] {
            if (!promotedInMap) {
                promotedInMap = true;
                d.promoteOnStart = &r8Ml;
                assert(native_dpu_register_backend(&opsR8B) == 0);
            }
        };
        d.promotedKicks = 0;
        d.finishGpuSwap(-1);
        gMem.onMap = nullptr;
        assert(promotedInMap && d.ml == &r8Ml && d.promotedKicks == 1u);
        assert(gCopyCalls == 0u && gBootWriter == 0ull && gMem.wires == 0u && d.seqOf(&rM1Promo) == 0ull);
        static const char realDirectPage = 1;
        d.noteScanTaken(&rM1Promo, &realDirectPage);
        assert(d.seqOf(&rM1Promo) != 0ull);
        d.noteCopyPathOnce(&rM1Promo);
        assert(native_legacy_swapstat[7] == stat7R8 + 1u);
        d.ml = nullptr; d.promoteOnStart = nullptr;
        // (b) R10-m2: non-early GPU offer fails AFTER backend already changed -> next kick promotes at :7557 with seqOf==0!
        presR8.swap = {};
        OriginalLegacySwapRequest rNextKickPromo;
        setupSwap(rNextKickPromo, &gSurf, 14031, true);
        d.queue = {&rNextKickPromo}; d.validate(&rNextKickPromo, false);
        gGpuOfferCalls = 0; gCopyCalls = 0;
        d.kickSwapQueue();
        assert(gGpuOfferCalls == 1u && d.gpuRequest == &rNextKickPromo && d.seqOf(&rNextKickPromo) != 0ull);
        Display::MultiLayerState r8Ml2 = {};
        d.promoteOnStart = &r8Ml2;
        assert(native_dpu_register_backend(&opsR8A) == 0);
        d.promotedKicks = 0;
        d.finishGpuSwap(-1);
        assert(d.ml == &r8Ml2 && d.promotedKicks == 1u && d.seqOf(&rNextKickPromo) == 0ull);
        d.ml = nullptr; d.promoteOnStart = nullptr; testPresenter = nullptr;
        native_dpu_unregister_backend(&opsR8A);
    }

    // 7. R9-m1: presenter-gate deadline, gLifecycleLock-contention inner deadline, producer-query gen rejection,
    //    and presenter-admission gen rejection budget!
    {
        resetEnv(d, false, false);
        NativeDpuBackendOps opsR9 = gOps;
        opsR9.stop = nullptr;
        assert(native_dpu_register_backend(&opsR9) == 0);
        assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
        d.directOn = true; d.directBoot = true; d.bootPreFilledBlack = false; d.shownSlot = -1; d.pendingSlot = -1;
        d.slotForSurface = -1; d.gpuReady = true; gGpuOfferCalls = 0; gCopyCalls = 0;
        NativeGOPPresenter presR9;
        IOLock r9Gate;
        presR9.gate = &r9Gate;
        presR9.gpuMode = true; presR9.online = true; presR9.gpuClient = true;
        testPresenter = &presR9;
        const uint64_t offersBeforeR9 = native_gop_gpu_offers;
        const size_t compBeforeR9 = gCompleted.size();
        OriginalLegacySwapRequest rDeadline;
        setupSwap(rDeadline, &gSurf, 1404, true);
        d.queue = {&rDeadline}; d.validate(&rDeadline, false);
        d.reslotSince(&rDeadline, __atomic_load_n(&gNow, __ATOMIC_ACQUIRE) - 49000000ull);
        gBeforeGpuOffer = [&] { __atomic_add_fetch(&gNow, 5000000ull, __ATOMIC_RELEASE); };
        d.kickSwapQueue();
        gBeforeGpuOffer = nullptr;
        assert(native_gop_gpu_offers == offersBeforeR9 && !d.gpuRequest && gCopyCalls == 0u);
        assert(gCompleted.size() == compBeforeR9 + 1u && gCompleted.back() == &rDeadline && gCompletedTimes.back() == 0);
        // gLifecycleLock contention pushes clock past 50 ms AFTER outer check -> inner check rejects!
        OriginalLegacySwapRequest rLifecycleDeadline;
        setupSwap(rLifecycleDeadline, &gSurf, 14041, true);
        d.queue = {&rLifecycleDeadline}; d.validate(&rLifecycleDeadline, false);
        d.reslotSince(&rLifecycleDeadline, __atomic_load_n(&gNow, __ATOMIC_ACQUIRE) - 49000000ull);
        const size_t compBeforeLc = gCompleted.size();
        joinBlocked.store(false, std::memory_order_release);
        while (__atomic_exchange_n(&gLifecycleLock, 1u, __ATOMIC_ACQUIRE)) std::this_thread::yield();
        std::thread kickLc([&] {
            observeJoin = true;
            d.kickSwapQueue();
            observeJoin = false;
        });
        while (!joinBlocked.load(std::memory_order_acquire)) std::this_thread::yield();
        __atomic_add_fetch(&gNow, 5000000ull, __ATOMIC_RELEASE);
        __atomic_store_n(&gLifecycleLock, 0u, __ATOMIC_RELEASE);
        kickLc.join();
        assert(native_gop_gpu_offers == offersBeforeR9 && !d.gpuRequest && gCopyCalls == 0u);
        assert(gCompleted.size() == compBeforeLc + 1u && gCompleted.back() == &rLifecycleDeadline && gCompletedTimes.back() == 0);
        // Concurrent gen replacement inside producer query establishes reslotSince immediately!
        OriginalLegacySwapRequest rQueryGen;
        setupSwap(rQueryGen, &gSurf, 14051, true);
        d.queue = {&rQueryGen}; d.validate(&rQueryGen, false);
        assert(d.reslotSince(&rQueryGen) == 0ull);
        NativeDpuBackendOps opsR9Q = gOps2; opsR9Q.stop = nullptr;
        bool bumpedGenInQuery = false;
        std::thread repQueryThread;
        gOnFenceQuery = [&] {
            if (!bumpedGenInQuery) {
                bumpedGenInQuery = true;
                const uint64_t genQ = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
                repQueryThread = std::thread([&] { assert(native_dpu_register_backend(&opsR9Q) == 0); });
                while (__atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE) == genQ) std::this_thread::yield();
            }
        };
        d.kickSwapQueue();
        if (repQueryThread.joinable()) repQueryThread.join();
        gOnFenceQuery = nullptr;
        assert(bumpedGenInQuery && d.reslotSince(&rQueryGen) != 0ull && !d.gpuRequest);
        d.removeValidated(&rQueryGen); d.queue.clear(); d.transferred = false; d.fenceFor = nullptr;
        assert(d.ensureBackendStarted() == Display::BackendStartStatus::Active);
        // Presenter admission gen rejection starts reslotSince on 1st rejection, then expires via timer callback!
        OriginalLegacySwapRequest rUntimed;
        setupSwap(rUntimed, &gSurf, 1405, true);
        d.queue = {&rUntimed}; d.validate(&rUntimed, false);
        assert(d.reslotSince(&rUntimed) == 0ull);
        NativeDpuBackendOps opsR9B = gOps; opsR9B.stop = nullptr;
        std::atomic<bool> offerEnteredR9{false};
        IOLockLock(&r9Gate);
        gBeforeGpuOffer = [&] { offerEnteredR9.store(true, std::memory_order_release); };
        std::thread kickR9([&] { d.kickSwapQueue(); });
        while (!offerEnteredR9.load(std::memory_order_acquire)) std::this_thread::yield();
        const uint64_t genR9 = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
        std::thread repR9([&] { assert(native_dpu_register_backend(&opsR9B) == 0); });
        while (__atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE) == genR9) std::this_thread::yield();
        IOLockUnlock(&r9Gate);
        kickR9.join();
        repR9.join();
        gBeforeGpuOffer = nullptr;
        assert(d.reslotSince(&rUntimed) != 0ull && d.pendingQueueKick && !d.gpuRequest && d.latchTimer->arms > 0u);
        __atomic_add_fetch(&gNow, 60000000ull, __ATOMIC_RELEASE);
        const size_t compBeforeUntimedExp = gCompleted.size();
        d.resumeSuspendedConfirmation(true);
        assert(gCompleted.size() == compBeforeUntimedExp + 1u && gCompleted.back() == &rUntimed && gCompletedTimes.back() == 0);
        testPresenter = nullptr;
        native_dpu_unregister_backend(&opsR9B);
        resetEnv(d, true, true);
        d.runProductionFullStop();
        drainHostThreadCalls();
    }

    std::puts("PASS commit-only primary ownership, concurrent PM serialization, R11-M2/M3, R7-M4, R10-m2, and R9-m1");
}

static void testR16aRegressions() {
    drainHostThreadCalls();
    assert(__atomic_load_n(&gBlankIntentOwner, __ATOMIC_ACQUIRE) == 0ull);
    assert(__atomic_load_n(&gPrimaryStartupOwner, __ATOMIC_ACQUIRE) == 0ull);

    // 1. M1 + M2:
    //    (a) M1: Provisional startup claim publishes kLifeStarting ONLY AFTER startupGen,
    //        activeStartupGen, activeStartupThread, primaryStartupClaimed, and gPrimaryStartupOwner
    //        are initialized under lifecycleLock; concurrent stop() never leaks provisional singleton!
    //    (b) M2: Generation 1 fails startup while external stop owns kLifeStopping; external stop
    //        finishes and generation 2 enters kLifeStarting -> generation 1 MUST NOT stop generation 2!
    {
        const unsigned savedPm = gBootOfflinePm, savedPhase = gBootOfflinePhase, savedScanout = gBootDpuScanout;
        gBootOfflinePm = 1; gBootOfflinePhase = 4; gBootDpuScanout = 0;

        // M1 concurrency stress: rapid start() vs concurrent stop() over 16 rounds -> zero leaked provisional claims!
        for (unsigned round = 0; round < 16; ++round) {
            Display dispM1;
            dispM1.primary = false; dispM1.logicalPM = false; dispM1.directOn = false;
            dispM1.bootMapping = nullptr; dispM1.mockBootMap = &gBootMem.mapObj;
            dispM1.fenceTimer = nullptr; dispM1.vsyncTimer = nullptr; dispM1.latchTimer = nullptr; dispM1.wakeTimer = nullptr;
            dispM1.producerReady = false;
            Timer tF, tV, tW;
            Timer::nextQueue = {&tF, &tV, &tW};
            IOService prov;
            std::thread tStart([&] { (void)dispM1.start(&prov); });
            std::thread tStop([&] {
                while (__atomic_load_n(&dispM1.lifecycleState, __ATOMIC_ACQUIRE) == Display::kLifeIdle)
                    std::this_thread::yield();
                dispM1.runProductionFullStop(&prov);
            });
            tStart.join();
            tStop.join();
            drainHostThreadCalls();
            Timer::nextQueue.clear();
            if (__atomic_load_n(&dispM1.lifecycleState, __ATOMIC_ACQUIRE) == Display::kLifeActive)
                dispM1.runProductionFullStop(&prov);
            drainHostThreadCalls();
            assert(dispM1.lifecycleState == Display::kLifeStopped);
            assert(__atomic_load_n(&gPrimaryStartupOwner, __ATOMIC_ACQUIRE) == 0ull);
            assert(__atomic_load_n(&gBlankIntentOwner, __ATOMIC_ACQUIRE) == 0ull);
            assert(!dispM1.primaryStartupClaimed && !dispM1.primarySingletonClaimed);
        }

        // M2 (live overlap): Gen-1 fails runStartupBody() and pauses BEFORE claimStoppingForGen(gen1, true)
        // while external stop completes AND Gen-2 enters kLifeStarting on the SAME object ->
        // when Gen-1 resumes, claimStoppingForGen(gen1, true) MUST NOT stop Gen-2!
        {
            Display dispM2;
            dispM2.primary = false; dispM2.logicalPM = false; dispM2.directOn = false;
            dispM2.bootMapping = nullptr; dispM2.mockBootMap = &gBootMem.mapObj;
            dispM2.fenceTimer = nullptr; dispM2.vsyncTimer = nullptr; dispM2.latchTimer = nullptr; dispM2.wakeTimer = nullptr;
            dispM2.producerReady = false;
            dispM2.mockBaseStartResult = false; // gen-1 will fail baseStart()!
            IOService prov;
            std::atomic<bool> inGen1Base{false}, releaseGen1{false};
            std::atomic<bool> atGen1Fail{false}, releaseGen1Fail{false};
            dispM2.onBaseStart = [&] {
                inGen1Base.store(true, std::memory_order_release);
                while (!releaseGen1.load(std::memory_order_acquire)) std::this_thread::yield();
            };
            gBeforeGenFailClaimStop = [&] {
                atGen1Fail.store(true, std::memory_order_release);
                while (!releaseGen1Fail.load(std::memory_order_acquire)) std::this_thread::yield();
            };
            bool gen1Ok = true;
            std::thread tGen1([&] { gen1Ok = dispM2.start(&prov); });
            while (!inGen1Base.load(std::memory_order_acquire)) std::this_thread::yield();
            // External stop claims kLifeStopping and blocks on activeStartupGen == 0
            std::thread tExtStop([&] { dispM2.runProductionFullStop(&prov); });
            while (__atomic_load_n(&dispM2.lifecycleState, __ATOMIC_ACQUIRE) != Display::kLifeStopping)
                std::this_thread::yield();
            // Let gen-1 fail runStartupBody and pause right AFTER claimStoppingForGen(gen1, true)
            // clears activeStartupGen (R18a m4: TRUE live generation overlap where Gen-2 claims & starts
            // on the SAME object while tGen1 is STILL ALIVE before returning!).
            std::atomic<bool> atAfterClaim{false}, releaseAfterClaim{false};
            gAfterGenFailClaimStop = [&] {
                atAfterClaim.store(true, std::memory_order_release);
                while (!releaseAfterClaim.load(std::memory_order_acquire)) std::this_thread::yield();
            };
            releaseGen1.store(true, std::memory_order_release);
            while (!atGen1Fail.load(std::memory_order_acquire)) std::this_thread::yield();
            releaseGen1Fail.store(true, std::memory_order_release);
            while (!atAfterClaim.load(std::memory_order_acquire)) std::this_thread::yield();
            // tExtStop now finishes while tGen1 is STILL ALIVE paused right after claimStoppingForGen!
            tExtStop.join();
            assert(dispM2.lifecycleState == Display::kLifeStopped);
            // Launch Gen-2 while tGen1 is STILL ALIVE!
            dispM2.onBaseStart = nullptr;
            dispM2.mockBaseStartResult = true;
            uint64_t gen2 = 0;
            assert(dispM2.tryClaimPrimarySingleton(true, &gen2) && gen2 >= 2u);
            assert(dispM2.lifecycleState == Display::kLifeStarting);
            // Now let stale tGen1 resume & return -> MUST NOT touch live Gen-2!
            releaseAfterClaim.store(true, std::memory_order_release);
            tGen1.join();
            gBeforeGenFailClaimStop = nullptr;
            gAfterGenFailClaimStop = nullptr;
            assert(!gen1Ok && dispM2.lifecycleState == Display::kLifeStarting &&
                   __atomic_load_n(&dispM2.activeStartupGen, __ATOMIC_ACQUIRE) == gen2);
            // Also verify direct gen-scoped claimStoppingForGen(gen1) against live active gen-2 is a strict no-op!
            assert(!dispM2.claimStoppingForGen(gen2 - 1u, true)); // stale gen-1 MUST fail to stop gen-2!
            assert(dispM2.lifecycleState == Display::kLifeStarting && __atomic_load_n(&dispM2.activeStartupGen, __ATOMIC_ACQUIRE) == gen2);
            // Clean up gen-2
            assert(dispM2.claimStoppingForGen(gen2, true));
            dispM2.runStopFromCaller(&prov);
            drainHostThreadCalls();
            assert(dispM2.lifecycleState == Display::kLifeStopped);
            assert(__atomic_load_n(&gPrimaryStartupOwner, __ATOMIC_ACQUIRE) == 0ull);
        }
        gBootOfflinePm = savedPm; gBootOfflinePhase = savedPhase; gBootDpuScanout = savedScanout;
    }

    // 2. M3: Deadlock-free stop() under:
    //    (a) Caller already holding display work-loop gate (`loop.inGate() == true`) while another
    //        thread is inside start() waiting to acquire the work-loop gate;
    //    (b) Caller holding work-loop gate while native_legacy_direct_snapshot() is mid-copy waiting for endAction;
    //    (c) Synchronous reentrant stop() from inside startup callback (`onBaseStart`, startup thread);
    //    (d) Synchronous reentrant stop() from inside snapshot copy (`afterFirstRow`, direct-op thread)!
    {
        const unsigned savedPm = gBootOfflinePm, savedPhase = gBootOfflinePhase, savedScanout = gBootDpuScanout;
        gBootOfflinePm = 1; gBootOfflinePhase = 4; gBootDpuScanout = 0;

        // (a) Gated stop() vs concurrent start() waiting for loop->runAction()
        {
            Display dispGatedStart;
            dispGatedStart.primary = false; dispGatedStart.logicalPM = false; dispGatedStart.directOn = false;
            dispGatedStart.bootMapping = nullptr; dispGatedStart.mockBootMap = &gBootMem.mapObj;
            dispGatedStart.fenceTimer = nullptr; dispGatedStart.vsyncTimer = nullptr;
            dispGatedStart.latchTimer = nullptr; dispGatedStart.wakeTimer = nullptr;
            dispGatedStart.producerReady = false;
            Timer tF, tV, tW;
            Timer::nextQueue = {&tF, &tV, &tW};
            IOService prov;
            std::atomic<bool> atGate{false}, stopReturned{false};
            gBeforeRunAction = [&] {
                if (!atGate.exchange(true, std::memory_order_acq_rel)) {
                    while (!stopReturned.load(std::memory_order_acquire)) std::this_thread::yield();
                }
            };
            bool startOk = true;
            std::thread tStart([&] { startOk = dispGatedStart.start(&prov); });
            while (!atGate.load(std::memory_order_acquire)) std::this_thread::yield();
            // Now invoke stop() WHILE holding dispGatedStart.loop's gate!
            dispGatedStart.loop.runAction([](void *owner, void *p, void *, void *, void *) -> IOReturn {
                auto *d = static_cast<Display *>(owner);
                assert(d->loop.inGate());
                d->runProductionFullStop(static_cast<IOService *>(p));
                return kIOReturnSuccess;
            }, &dispGatedStart, &prov);
            // stop() MUST have returned immediately (offloaded finalization) without deadlocking!
            assert(__atomic_load_n(&dispGatedStart.lifecycleState, __ATOMIC_ACQUIRE) == Display::kLifeStopping ||
                   __atomic_load_n(&dispGatedStart.lifecycleState, __ATOMIC_ACQUIRE) == Display::kLifeStopped);
            stopReturned.store(true, std::memory_order_release);
            tStart.join();
            drainHostThreadCalls();
            gBeforeRunAction = nullptr;
            Timer::nextQueue.clear();
            assert(!startOk && dispGatedStart.lifecycleState == Display::kLifeStopped);
            assert(__atomic_load_n(&dispGatedStart.activeStartupGen, __ATOMIC_ACQUIRE) == 0ull);
            assert(__atomic_load_n(&gBlankIntentOwner, __ATOMIC_ACQUIRE) == 0ull);
        }

        // (b) Gated stop() vs concurrent native_legacy_direct_snapshot() mid-copy waiting for endAction
        {
            Display dispGatedSnap;
            resetEnv(dispGatedSnap, true, false);
            assert(dispGatedSnap.loop.addEventSource(dispGatedSnap.fenceTimer) == kIOReturnSuccess);
            dispGatedSnap.directOn = false; dispGatedSnap.mdp = nullptr; dispGatedSnap.mdpMap = nullptr;
            dispGatedSnap.directPages = nullptr; dispGatedSnap.directPagesCap = 0; dispGatedSnap.latchTimer = nullptr;
            regsMap.va = reinterpret_cast<uint8_t *>(dispGatedSnap.regs);
            Timer::next = &dispGatedSnap.timer;
            gBootDpuScanout = 2;
            dispGatedSnap.startDirect();
            Timer::next = nullptr;
            assert(dispGatedSnap.directOn && __atomic_load_n(&gDirectDisplay, __ATOMIC_ACQUIRE) == &dispGatedSnap);
            dispGatedSnap.directBoot = false; dispGatedSnap.shownSlot = 1; dispGatedSnap.shownStride = 400;
            dispGatedSnap.directSlots[1] = {&gSurf, &gMem, nullptr, 0x20000000u, 1, 1, gMem.physical, gMem.physical, gMem.physical, gMem.physical, 1, gDpuBackendGen, dispGatedSnap.backendActivationSeq, {}, false};
            gScanoutSubmission = 920u; dispGatedSnap.slotSubmission = 920u; gConfirmedSubmission = 920u;
            gLastBootWriteSubmission = 0u;
            std::atomic<bool> inSnapCopy{false}, releaseSnapCopy{false};
            gMem.reads = 0;
            gMem.afterFirstRow = [&] {
                inSnapCopy.store(true, std::memory_order_release);
                while (!releaseSnapCopy.load(std::memory_order_acquire)) std::this_thread::yield();
            };
            std::thread tSnap([&] { native_legacy_direct_snapshot(); });
            while (!inSnapCopy.load(std::memory_order_acquire)) std::this_thread::yield();
            dispGatedSnap.loop.runAction([](void *owner, void *, void *, void *, void *) -> IOReturn {
                auto *d = static_cast<Display *>(owner);
                assert(d->loop.inGate());
                d->runProductionFullStop();
                return kIOReturnSuccess;
            }, &dispGatedSnap);
            releaseSnapCopy.store(true, std::memory_order_release);
            tSnap.join();
            gMem.afterFirstRow = nullptr;
            drainHostThreadCalls();
            assert(dispGatedSnap.lifecycleState == Display::kLifeStopped);
            assert(__atomic_load_n(&gDirectDisplayOps, __ATOMIC_ACQUIRE) == 0u);
            assert(__atomic_load_n(&gDirectDisplay, __ATOMIC_ACQUIRE) == nullptr);
            dispGatedSnap.mdp = dispGatedSnap.regs; dispGatedSnap.latchTimer = &dispGatedSnap.timer;
        }

        // (c) Synchronous reentrant stop() from inside startup callback (`onBaseStart`) -> zero deadlock!
        {
            gBootDpuScanout = 0;
            Display dispReentStart;
            dispReentStart.primary = false; dispReentStart.logicalPM = false; dispReentStart.directOn = false;
            dispReentStart.bootMapping = nullptr; dispReentStart.mockBootMap = &gBootMem.mapObj;
            dispReentStart.fenceTimer = nullptr; dispReentStart.vsyncTimer = nullptr;
            dispReentStart.latchTimer = nullptr; dispReentStart.wakeTimer = nullptr;
            dispReentStart.producerReady = false;
            IOService prov;
            dispReentStart.onBaseStart = [&] { dispReentStart.runProductionFullStop(&prov); };
            assert(!dispReentStart.start(&prov));
            drainHostThreadCalls();
            assert(dispReentStart.lifecycleState == Display::kLifeStopped);
            assert(__atomic_load_n(&dispReentStart.activeStartupGen, __ATOMIC_ACQUIRE) == 0ull);
            assert(__atomic_load_n(&gBlankIntentOwner, __ATOMIC_ACQUIRE) == 0ull);
            assert(__atomic_load_n(&gPrimaryStartupOwner, __ATOMIC_ACQUIRE) == 0ull);
        }

        // (d) Synchronous reentrant stop() from inside snapshot copy (`afterFirstRow`) -> zero deadlock!
        {
            gBootDpuScanout = 2;
            Display dispReentSnap;
            resetEnv(dispReentSnap, true, false);
            assert(dispReentSnap.loop.addEventSource(dispReentSnap.fenceTimer) == kIOReturnSuccess);
            dispReentSnap.directOn = false; dispReentSnap.mdp = nullptr; dispReentSnap.mdpMap = nullptr;
            dispReentSnap.directPages = nullptr; dispReentSnap.directPagesCap = 0; dispReentSnap.latchTimer = nullptr;
            regsMap.va = reinterpret_cast<uint8_t *>(dispReentSnap.regs);
            Timer::next = &dispReentSnap.timer;
            dispReentSnap.startDirect();
            Timer::next = nullptr;
            dispReentSnap.directBoot = false; dispReentSnap.shownSlot = 1; dispReentSnap.shownStride = 400;
            dispReentSnap.directSlots[1] = {&gSurf, &gMem, nullptr, 0x20000000u, 1, 1, gMem.physical, gMem.physical, gMem.physical, gMem.physical, 1, gDpuBackendGen, dispReentSnap.backendActivationSeq, {}, false};
            gScanoutSubmission = 921u; dispReentSnap.slotSubmission = 921u; gConfirmedSubmission = 921u;
            gLastBootWriteSubmission = 0u;
            gMem.reads = 0;
            gMem.afterFirstRow = [&] { dispReentSnap.runProductionFullStop(); };
            native_legacy_direct_snapshot();
            gMem.afterFirstRow = nullptr;
            drainHostThreadCalls();
            assert(dispReentSnap.lifecycleState == Display::kLifeStopped);
            assert(__atomic_load_n(&gDirectDisplayOps, __ATOMIC_ACQUIRE) == 0u);
            dispReentSnap.mdp = dispReentSnap.regs; dispReentSnap.latchTimer = &dispReentSnap.timer;
        }
        gBootOfflinePm = savedPm; gBootOfflinePhase = savedPhase; gBootDpuScanout = savedScanout;
    }

    // 3. M4: Off-loop legacy rejection (`rejectLegacyValidatedOffLoop`) after promotion MUST NOT delete
    //    a newer ML plan at the same address (regardless of whether the request is queued or unqueued)!
    {
        Display dispM4;
        resetEnv(dispM4, false, false);
        OriginalLegacySwapRequest rNewerMl;
        setupSwap(rNewerMl, &gSurf, 16001, true);
        assert(dispM4.addValidated(&rNewerMl));
        dispM4.markLegacyObservedQueued(&rNewerMl);
        Display::MultiLayerState mlM4{};
        mlM4.plans[0].valid = true;
        mlM4.plans[0].request = &rNewerMl;
        mlM4.plans[0].planId = 999ull;
        dispM4.ml = &mlM4;
        // Stale legacy rejection with onlyIfGen == false and expectedMlPlanId == 0:
        // even when rNewerMl is NOT in queue (so legacy slot IS removed), newer ML planId 999 MUST survive!
        dispM4.queue.clear();
        dispM4.rejectLegacyValidatedOffLoop(&rNewerMl, 0ull, false);
        assert(!dispM4.isLegacyValidated(&rNewerMl));
        assert(mlM4.plans[0].valid && mlM4.plans[0].request == &rNewerMl && mlM4.plans[0].planId == 999ull);
        // Same check when rNewerMl IS queued (legacy slot survives AND newer ML planId 999 survives):
        assert(dispM4.addValidated(&rNewerMl));
        dispM4.markLegacyObservedQueued(&rNewerMl);
        dispM4.queue = {&rNewerMl};
        dispM4.rejectLegacyValidatedOffLoop(&rNewerMl, 0ull, false);
        assert(dispM4.isLegacyValidated(&rNewerMl) && mlM4.plans[0].valid && mlM4.plans[0].planId == 999ull);
        dispM4.ml = nullptr;
        dispM4.runProductionFullStop();
    }

    // 4. M5: Lifecycle-bound validation admission drains in-flight validators BEFORE revoke clears
    //    validated[], rejects insertion once kLifeStopping is published, and prevents repopulation!
    {
        Display dispM5;
        resetEnv(dispM5, false, false);
        dispM5.lifecycleState = Display::kLifeActive;
        OriginalLegacySwapRequest rLateVal;
        setupSwap(rLateVal, &gSurf, 16002, true);
        std::atomic<bool> valEntered{false}, allowValInsert{false};
        bool valOk = true;
        std::thread tVal([&] {
            Display::ValidationAdmissionGuard guard(&dispM5);
            assert(guard.admitted);
            valEntered.store(true, std::memory_order_release);
            while (!allowValInsert.load(std::memory_order_acquire)) std::this_thread::yield();
            valOk = dispM5.addValidated(&rLateVal, guard.admitGen);
            if (valOk) dispM5.publishValidationBlankIntent(true, __atomic_add_fetch(&dispM5.blankIntentSeq, 1ull, __ATOMIC_ACQ_REL), guard.admitGen);
        });
        while (!valEntered.load(std::memory_order_acquire)) std::this_thread::yield();
        std::thread tStop([&] { dispM5.runProductionFullStop(); });
        while (__atomic_load_n(&dispM5.lifecycleState, __ATOMIC_ACQUIRE) != Display::kLifeStopping)
            std::this_thread::yield();
        // stop() MUST wait for validationInFlight == 0 BEFORE finishing teardown!
        assert(__atomic_load_n(&dispM5.validationInFlight, __ATOMIC_ACQUIRE) == 1u);
        assert(dispM5.lifecycleState == Display::kLifeStopping);
        allowValInsert.store(true, std::memory_order_release);
        tVal.join();
        tStop.join();
        drainHostThreadCalls();
        assert(!valOk && dispM5.lifecycleState == Display::kLifeStopped);
        assert(!dispM5.isLegacyValidated(&rLateVal));
        assert(!__atomic_load_n(&gPanelBlanked, __ATOMIC_ACQUIRE));
        // Same-object restart sees empty validated[]!
        assert(dispM5.tryClaimPrimarySingleton());
        assert(dispM5.validatedCount() == 0u);
        dispM5.runProductionFullStop();
    }

    // 5. M10: Pending backend stop drained via gated startDirect() (`initAct` -> `startDirectInitLocked`
    //    -> `ensureBackendStarted`) runs ops->stop() strictly OFF-GATE (`gInRunAction == 0 && !inGate()`),
    //    then off-gate continuation runs generation-checked `ensureBackendStarted()` to activate backend!
    {
        Display dispM10A, dispM10B;
        resetEnv(dispM10A, true, true);
        // Stop dispM10A while MMIO is unavailable -> leaves Pending backend activation!
        dispM10A.applyPowerStateLocked(0);
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        gB.mmioTrap = true;
        dispM10A.runProductionFullStop();
        assert(hasPendingBackendStopFor(&gOps));
        gB.mmioTrap = false;
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        // Start dispM10B through production startDirect() (gated initAct):
        dispM10B.directOn = false; dispM10B.mdp = nullptr; dispM10B.mdpMap = nullptr;
        dispM10B.directPages = nullptr; dispM10B.directPagesCap = 0; dispM10B.latchTimer = nullptr;
        dispM10B.bootMapping = &gBootMem.mapObj; dispM10B.displayAwakeConfirmed = true;
        dispM10B.producerReady = true;
        assert(dispM10B.tryClaimPrimarySingleton());
        assert(dispM10B.loop.addEventSource(dispM10B.fenceTimer) == kIOReturnSuccess);
        regsMap.va = reinterpret_cast<uint8_t *>(dispM10B.regs);
        Timer::next = &dispM10B.timer;
        const unsigned stopsBeforeM10 = gB.stopCalls, startsBeforeM10 = gB.startCalls;
        bool sawStopOffGate = false;
        gB.onStop = [&] {
            sawStopOffGate = !dispM10B.loop.inGate();
        };
        gBootDpuScanout = 2;
        dispM10B.startDirect();
        Timer::next = nullptr;
        drainHostThreadCalls();
        if (&sheng_display_standby_mmio_ready || !&sheng_display_standby_wait_awake) {
            assert(!sawStopOffGate && gB.stopCalls == stopsBeforeM10 && dispM10B.backendStartDeferred);
            assert(dispM10B.setPowerState(1, nullptr) == kIOReturnSuccess);
            drainHostThreadCalls();
        }
        gB.onStop = nullptr;
        assert(sawStopOffGate && gB.stopCalls == stopsBeforeM10 + 1u);
        assert(!hasPendingBackendStopFor(&gOps));
        assert(dispM10B.backendActive && !dispM10B.backendStartDeferred && gB.startCalls == startsBeforeM10 + 1u);
        dispM10B.runProductionFullStop();
        drainHostThreadCalls();
        dispM10B.mdp = dispM10B.regs; dispM10B.latchTimer = &dispM10B.timer;
    }

    // 6. M11: Overlapping wake A + wake B: wake A confirms boot flip in stepAct and pauses BEFORE finishAct;
    //    wake B calls noteSystemWakeRecovery(wakeGenB, false) advancing global cycle and setting
    //    postWakeReplaceRequired -> wake A's finishAct MUST NOT clear postWakeReplaceRequired, MUST clear
    //    backoff (postWakeReplaceRetryAfter == 0), and MUST rearm recovery so wake B completes cleanly!
    //    Also verify DirectDisplayOpRef::gen mismatch rejects stale operations!
    {
        Display dispM11;
        resetEnv(dispM11, true, false);
        assert(dispM11.loop.addEventSource(dispM11.fenceTimer) == kIOReturnSuccess);
        dispM11.directOn = false; dispM11.mdp = nullptr; dispM11.mdpMap = nullptr;
        dispM11.directPages = nullptr; dispM11.directPagesCap = 0; dispM11.latchTimer = nullptr;
        regsMap.va = reinterpret_cast<uint8_t *>(dispM11.regs);
        Timer::next = &dispM11.timer;
        gBootDpuScanout = 2;
        dispM11.startDirect();
        Timer::next = nullptr;
        assert(dispM11.directOn && __atomic_load_n(&gDirectDisplay, __ATOMIC_ACQUIRE) == &dispM11);
        dispM11.directBoot = false; dispM11.shownSlot = 1; dispM11.shownStride = 400;
        dispM11.directSlots[1] = {&gSurf, &gMem, nullptr, 0x20000000u, 1, 1, gMem.physical, gMem.physical, gMem.physical, gMem.physical, 1, gDpuBackendGen, dispM11.backendActivationSeq, {}, false};
        dispM11.displayAwakeConfirmed = true;
        dispM11.postWakeReplaceRequired = true;
        gB.unlatched = false; gB.latched = true; gB.pollCalls = 0; gB.autoLatchAfter = 1;
        advanceWakeDisplayCycle(true, 101u);
        const uint64_t cycleA = captureWakeDisplayCycle();
        // Intercept runAction #4 (finishAct after beginAct #1, submit stepAct #2, confirm stepAct #3)
        // and inject overlapping Wake B (wakeGen=102) right BEFORE finishAct executes!
        std::atomic<unsigned> raCount{0};
        std::atomic<bool> wakeBInjected{false};
        std::thread tWakeB;
        gBeforeRunAction = [&] {
            if (raCount.fetch_add(1u, std::memory_order_acq_rel) == 3u) {
                wakeBInjected.store(true, std::memory_order_release);
                tWakeB = std::thread([&] {
                    native_legacy_display_note_system_wake_recovery(102u, false);
                });
                while ((captureWakeDisplayCycle() >> 32) != 102u) std::this_thread::yield();
            }
        };
        const bool wakeAOk = dispM11.runBootBlackReplace(0u, false, true, cycleA, __atomic_load_n(&gDirectDisplayGen, __ATOMIC_ACQUIRE));
        if (tWakeB.joinable()) tWakeB.join();
        gBeforeRunAction = nullptr;
        assert(wakeBInjected.load(std::memory_order_acquire));
        // Wake A was superseded by Wake B -> wakeAOk == false, Wake B's postWakeReplaceRequired SURVIVES,
        // backoff is 0, and recovery timer is armed!
        assert(!wakeAOk && dispM11.postWakeReplaceRequired && dispM11.postWakeReplaceRetryAfter == 0u);
        assert(!queryConfirmedWakeState(102u, false, false));
        // Now Wake B's recovery executes a fresh boot flip for cycle 102 and confirms wake_gen 102 cleanly!
        dispM11.directBoot = false; dispM11.shownSlot = 1; dispM11.bootPreFilledBlack = false;
        gB.unlatched = false; gB.latched = true; gB.pollCalls = 0; gB.autoLatchAfter = 1;
        if (!&sheng_display_standby_mmio_ready) dispM11.displayAwakeConfirmed = true;
        assert(dispM11.stepPostWakeReplaceLocked()); // submits deferred boot flip for cycle 102
        dispM11.latchTick(); // confirms cycle 102 boot latch!
        assert(!dispM11.postWakeReplaceRequired && queryConfirmedWakeState(102u, false, false));
        // Verify stale expectedDisplayGen is rejected by runBootBlackReplace & snapshotLocked!
        const uint64_t staleGen = __atomic_load_n(&gDirectDisplayGen, __ATOMIC_ACQUIRE) + 99ull;
        assert(!dispM11.runBootBlackReplace(0u, false, false, 0ull, staleGen));
        gB.autoLatchAfter = 0;
        dispM11.runProductionFullStop();
        drainHostThreadCalls();
        dispM11.mdp = dispM11.regs; dispM11.latchTimer = &dispM11.timer;
    }

    // 7. m3 + F13: Exclusive per-slot diagnostic ring publication (kDiagBusyBit CAS + 31-bit monotonic stamp):
    //    (a) Deterministic overlapping writer collision & stale-wrap rejection;
    //    (b) Concurrent writers + reader under TSan/ASan never observe mixed {w0, w1} pairs!
    {
        static constexpr uint32_t kBusyBit = 0x80000000u;
        constexpr uint32_t kCap = 64u;
        volatile uint64_t ringBuf[kCap][2] = {};
        volatile uint32_t pubBuf[kCap] = {};
        volatile uint32_t ringCount = 0;
        volatile uint32_t maxSlot = 0;
        volatile uint32_t fmtSlot = 0;
        auto tryPublish = [&](uint32_t n, uint64_t w0, uint64_t w1) -> bool {
            const uint32_t idx = n & (kCap - 1u);
            const uint32_t stamp = ((n + 1u) & ~kBusyBit) ? ((n + 1u) & ~kBusyBit) : 1u;
            uint32_t prev = __atomic_load_n(&pubBuf[idx], __ATOMIC_ACQUIRE);
            if ((prev & kBusyBit) != 0u) return false;
            if (prev && int32_t((stamp - prev) << 1) <= 0) return false;
            if (!__atomic_compare_exchange_n(&pubBuf[idx], &prev, prev | kBusyBit, false, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED))
                return false;
            __atomic_thread_fence(__ATOMIC_RELEASE);
            __atomic_store_n(&ringBuf[idx][0], w0, __ATOMIC_RELAXED);
            __atomic_store_n(&ringBuf[idx][1], w1, __ATOMIC_RELAXED);
            __atomic_store_n(&pubBuf[idx], stamp, __ATOMIC_RELEASE);
            return true;
        };
        // Deterministic F13:
        // (i) Busy slot drops overlapping writer B while A holds kBusyBit:
        __atomic_store_n(&pubBuf[0], kBusyBit, __ATOMIC_RELEASE);
        __atomic_store_n(&ringBuf[0][0], 0x1111ull, __ATOMIC_RELAXED);
        __atomic_store_n(&ringBuf[0][1], ~0x1111ull, __ATOMIC_RELAXED);
        assert(!tryPublish(kCap, 0x2222ull, ~0x2222ull));
        assert(__atomic_load_n(&ringBuf[0][0], __ATOMIC_RELAXED) == 0x1111ull);
        __atomic_store_n(&pubBuf[0], 1u, __ATOMIC_RELEASE);
        // (ii) Newer writer B publishes stamp=kCap+1, then delayed older writer A (n=0) MUST drop!
        assert(tryPublish(kCap, 0x3333ull, ~0x3333ull));
        assert(__atomic_load_n(&pubBuf[0], __ATOMIC_ACQUIRE) == kCap + 1u);
        assert(!tryPublish(0u, 0x4444ull, ~0x4444ull));
        assert(__atomic_load_n(&pubBuf[0], __ATOMIC_ACQUIRE) == kCap + 1u);
        assert(__atomic_load_n(&ringBuf[0][0], __ATOMIC_RELAXED) == 0x3333ull &&
               __atomic_load_n(&ringBuf[0][1], __ATOMIC_RELAXED) == ~0x3333ull);
        std::memset(const_cast<uint64_t (*)[2]>(ringBuf), 0, sizeof(ringBuf));
        std::memset(const_cast<uint32_t *>(pubBuf), 0, sizeof(pubBuf));

        std::atomic<bool> done{false};
        auto writer = [&](uint32_t tag) {
            for (uint32_t i = 0; i < 2000; ++i) {
                const uint32_t n = __atomic_fetch_add(&ringCount, 1u, __ATOMIC_ACQ_REL);
                const uint64_t val = (uint64_t(tag) << 32) | uint64_t(i + 1u);
                (void)tryPublish(n, val, ~val);
                __atomic_fetch_add(&fmtSlot, 1u, __ATOMIC_RELAXED);
                uint32_t cur = __atomic_load_n(&maxSlot, __ATOMIC_RELAXED);
                while ((i + 1u) > cur && !__atomic_compare_exchange_n(&maxSlot, &cur, i + 1u, true, __ATOMIC_RELAXED, __ATOMIC_RELAXED)) {}
            }
        };
        std::thread w1(writer, 1u), w2(writer, 2u);
        std::thread reader([&] {
            while (!done.load(std::memory_order_acquire)) {
                const uint32_t n = __atomic_load_n(&ringCount, __ATOMIC_ACQUIRE);
                for (unsigned i = 0; i < kCap; ++i) {
                    const uint32_t from = n >= kCap ? n - kCap + i : i;
                    const uint32_t idx = from & (kCap - 1u);
                    const uint32_t exp = ((from + 1u) & ~kBusyBit) ? ((from + 1u) & ~kBusyBit) : 1u;
                    if (from < n && __atomic_load_n(&pubBuf[idx], __ATOMIC_ACQUIRE) == exp) {
                        const uint64_t r0 = __atomic_load_n(&ringBuf[idx][0], __ATOMIC_RELAXED);
                        const uint64_t r1 = __atomic_load_n(&ringBuf[idx][1], __ATOMIC_RELAXED);
                        __atomic_thread_fence(__ATOMIC_ACQUIRE);
                        if (__atomic_load_n(&pubBuf[idx], __ATOMIC_RELAXED) == exp) {
                            assert(r0 != 0ull && r1 == ~r0);
                        }
                    }
                }
            }
        });
        w1.join(); w2.join();
        done.store(true, std::memory_order_release);
        reader.join();
        assert(__atomic_load_n(&fmtSlot, __ATOMIC_ACQUIRE) == 4000u);
        assert(__atomic_load_n(&maxSlot, __ATOMIC_ACQUIRE) == 2000u);
    }

    // 8. F1 (Blocker):
    //    (a) Stale mmioKnownReady across PM-off in BOTH present & absent builds:
    //        wake schedules off-gate stop worker -> worker pauses before acquiring gStandbyMmioOpRefs ->
    //        PM-off runs + sets gB.mmioTrap = true -> worker resumes -> MUST NOT call ops->stop()!
    //    (b) In-flight ops->stop() serialized against concurrent PM-off:
    //        sheng_display_standby_notify(true) MUST NOT fire until ops->stop() completes!
    {
        // (a) Stale mmioKnownReady invalidated by PM-off before worker acquires gStandbyMmioOpRefs
        Display dispF1A, dispF1B;
        resetEnv(dispF1A, true, true);
        dispF1A.applyPowerStateLocked(0);
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        gB.mmioTrap = true;
        dispF1A.runProductionFullStop();
        assert(hasPendingBackendStopFor(&gOps));
        gB.mmioTrap = false;
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);

        dispF1B.primary = true; dispF1B.logicalPM = true; dispF1B.directOn = true;
        dispF1B.bootMapping = &gBootMem.mapObj; dispF1B.producerReady = true;
        dispF1B.displayAwakeConfirmed = true; dispF1B.panelPowerOff = false; dispF1B.standbyRequested = false;
        assert(dispF1B.tryClaimPrimarySingleton());
        dispF1B.lifecycleState = Display::kLifeActive;
        assert(dispF1B.waitDisplayAwake() == Display::WakeStatus::Ready);
        assert(hasPendingBackendStopFor(&gOps));
        std::atomic<bool> workerPaused{false}, releaseWorker{false};
        gBeforeOffGateStopDrain = [&] {
            workerPaused.store(true, std::memory_order_release);
            while (!releaseWorker.load(std::memory_order_acquire)) std::this_thread::yield();
        };
        const unsigned stopsBeforeF1a = gB.stopCalls;
        assert(dispF1B.drainPendingBackendStop() == DrainStopStatus::Contended);
        while (!workerPaused.load(std::memory_order_acquire)) std::this_thread::yield();
        // PM-off happens BEFORE worker acquires gStandbyMmioOpRefs!
        dispF1B.applyPowerStateLocked(0);
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        gB.mmioTrap = true; // ANY MMIO/ops->stop() call here would ABORT!
        releaseWorker.store(true, std::memory_order_release);
        drainHostThreadCalls();
        gBeforeOffGateStopDrain = nullptr;
        assert(gB.stopCalls == stopsBeforeF1a && hasPendingBackendStopFor(&gOps));
        assert(__atomic_load_n(&gStandbyMmioOpRefs, __ATOMIC_ACQUIRE) == 0u);
        gB.mmioTrap = false;

        // (b) Active ops->stop() holds gStandbyMmioOpRefs so concurrent PM-off waits before notifying standby-off!
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        dispF1B.panelPowerOff = false; dispF1B.standbyRequested = false; dispF1B.displayAwakeConfirmed = true;
        {
            BackendGuard guard(gBlankIntentLock);
            gBlankIntentStandbyOff = false;
            gPhysicalStandbyOff = false;
            gStandbyEntryPending = false;
        }
        std::atomic<bool> inStopCb{false}, releaseStopCb{false}, stopCbFinished{false}, notifySawFinished{false};
        gB.onStop = [&] {
            inStopCb.store(true, std::memory_order_release);
            while (!releaseStopCb.load(std::memory_order_acquire)) std::this_thread::yield();
            stopCbFinished.store(true, std::memory_order_release);
        };
        static std::atomic<bool> *sStopFinishedPtr = nullptr;
        static std::atomic<bool> *sNotifySawFinishedPtr = nullptr;
        sStopFinishedPtr = &stopCbFinished;
        sNotifySawFinishedPtr = &notifySawFinished;
        onStandbyNotify = [](bool wantOff) {
            if (wantOff && sStopFinishedPtr && sNotifySawFinishedPtr) {
                sNotifySawFinishedPtr->store(sStopFinishedPtr->load(std::memory_order_acquire), std::memory_order_release);
            }
        };
        assert(dispF1B.drainPendingBackendStop() == DrainStopStatus::Contended);
        while (!inStopCb.load(std::memory_order_acquire)) std::this_thread::yield();
        assert(__atomic_load_n(&gStandbyMmioOpRefs, __ATOMIC_ACQUIRE) == 1u);
        const uint64_t epBeforePmOff = __atomic_load_n(&gAwakeStandbyEpoch, __ATOMIC_ACQUIRE);
        std::thread tPmOff([&] { assert(dispF1B.setPowerState(0, nullptr) == kIOReturnSuccess); });
        // Wait until PM-off has bumped gAwakeStandbyEpoch and is waiting OFF-GATE on gStandbyMmioOpRefs == 0!
        while (__atomic_load_n(&gAwakeStandbyEpoch, __ATOMIC_ACQUIRE) == epBeforePmOff) std::this_thread::yield();
        assert(!notifySawFinished.load(std::memory_order_acquire));
        releaseStopCb.store(true, std::memory_order_release);
        tPmOff.join();
        drainHostThreadCalls();
        gB.onStop = nullptr;
        onStandbyNotify = nullptr;
        assert(notifySawFinished.load(std::memory_order_acquire));
        assert(gB.stopCalls == stopsBeforeF1a + 1u && !hasPendingBackendStopFor(&gOps));
        assert(__atomic_load_n(&gStandbyMmioOpRefs, __ATOMIC_ACQUIRE) == 0u);
        dispF1B.runProductionFullStop();
        drainHostThreadCalls();
    }

    // 9. F2 (Major): Concurrent start() on same idle object never leaks/overwrites callouts;
    //    thread_call_allocate failure fails start() cleanly without mutating phase1 or claiming kLifeStarting;
    //    reentrant runStopFromCaller() with unavailable callout does NOT self-deadlock!
    {
        const unsigned savedPm = gBootOfflinePm, savedPhase = gBootOfflinePhase, savedScanout = gBootDpuScanout;
        gBootOfflinePm = 1; gBootOfflinePhase = 4; gBootDpuScanout = 0;
        {
            Display dispF2Fail;
            dispF2Fail.primary = false; dispF2Fail.logicalPM = false; dispF2Fail.directOn = false;
            dispF2Fail.bootMapping = nullptr; dispF2Fail.mockBootMap = &gBootMem.mapObj;
            dispF2Fail.phase1 = false;
            IOService prov;
            gFailThreadCallAlloc.store(1, std::memory_order_release);
            assert(!dispF2Fail.start(&prov));
            gFailThreadCallAlloc.store(0, std::memory_order_release);
            assert(dispF2Fail.lifecycleState == Display::kLifeIdle && !dispF2Fail.asyncStopCall && !dispF2Fail.stopDrainCall && !dispF2Fail.standbyEntryCall && !dispF2Fail.pmWakeCall);
            assert(__atomic_load_n(&gPrimaryStartupOwner, __ATOMIC_ACQUIRE) == 0ull);
        }
        // Concurrent start() race on the SAME idle display: exactly one wins, zero leaked callouts!
        {
            Display dispF2Race;
            dispF2Race.primary = false; dispF2Race.logicalPM = false; dispF2Race.directOn = false;
            dispF2Race.bootMapping = nullptr; dispF2Race.mockBootMap = &gBootMem.mapObj;
            dispF2Race.fenceTimer = nullptr; dispF2Race.vsyncTimer = nullptr; dispF2Race.latchTimer = nullptr; dispF2Race.wakeTimer = nullptr;
            dispF2Race.producerReady = false;
            Timer tF, tV, tW;
            Timer::nextQueue = {&tF, &tV, &tW};
            IOService prov;
            size_t allocBefore = 0;
            { std::lock_guard<std::mutex> lk(gHostThreadCallsMu); allocBefore = gHostAllocatedCalls.size(); }
            bool ok1 = false, ok2 = false;
            std::thread s1([&] { ok1 = dispF2Race.start(&prov); });
            std::thread s2([&] { ok2 = dispF2Race.start(&prov); });
            s1.join(); s2.join();
            assert(ok1 != ok2); // strictly one winner!
            assert(dispF2Race.asyncStopCall != nullptr && dispF2Race.stopDrainCall != nullptr && dispF2Race.standbyEntryCall != nullptr && dispF2Race.pmWakeCall != nullptr);
            size_t allocAfter = 0;
            { std::lock_guard<std::mutex> lk(gHostThreadCallsMu); allocAfter = gHostAllocatedCalls.size(); }
            assert(allocAfter == allocBefore + 4u); // strictly 4 callouts retained, losing candidates freed!
            dispF2Race.runProductionFullStop(&prov);
            drainHostThreadCalls();
            Timer::nextQueue.clear();
        }
        // Reentrant stop when asyncStopCall is null and allocation fails must NOT self-deadlock on own gate/reservation!
        {
            Display dispF2NoDeadlock;
            dispF2NoDeadlock.asyncStopCall = nullptr;
            dispF2NoDeadlock.lifecycleState = Display::kLifeStopping;
            dispF2NoDeadlock.activeStartupGen = 77u;
            dispF2NoDeadlock.activeStartupThread = currentThreadToken();
            gFailThreadCallAlloc.store(1, std::memory_order_release);
            dispF2NoDeadlock.runStopFromCaller(nullptr); // MUST return immediately without self-waiting!
            gFailThreadCallAlloc.store(0, std::memory_order_release);
            dispF2NoDeadlock.activeStartupGen = 0u;
            dispF2NoDeadlock.activeStartupThread = nullptr;
            dispF2NoDeadlock.lifecycleState = Display::kLifeStopped;
        }
        gBootOfflinePm = savedPm; gBootOfflinePhase = savedPhase; gBootDpuScanout = savedScanout;
    }

    // 10. F3 (Major): Stop-drain admission serialized with claimStoppingForGen() under lifecycleLock:
    //     after stop() completes (kLifeStopped), stopDrainInFlight is ALWAYS 0 across 32 TSan race rounds!
    {
        for (unsigned r = 0; r < 32u; ++r) {
            Display dispF3;
            resetEnv(dispF3, false, false);
            dispF3.lifecycleState = Display::kLifeActive;
            dispF3.displayAwakeConfirmed = true;
            std::atomic<bool> go{false};
            std::thread tSched([&] {
                while (!go.load(std::memory_order_acquire)) std::this_thread::yield();
                (void)dispF3.scheduleOffGatePendingStopDrainLocked(true);
            });
            std::thread tStop([&] {
                while (!go.load(std::memory_order_acquire)) std::this_thread::yield();
                dispF3.runProductionFullStop();
            });
            go.store(true, std::memory_order_release);
            tSched.join();
            tStop.join();
            assert(dispF3.lifecycleState == Display::kLifeStopped);
            assert(__atomic_load_n(&dispF3.stopDrainInFlight, __ATOMIC_ACQUIRE) == 0u);
            drainHostThreadCalls();
        }
    }

    // 11. F4 (Major): Empty-queue deferred backend startup recovers even when a competing drainer
    //     (e.g. gStopRetry) holds ActivationState::Draining during offGateStopDrainEntry()!
    {
        Display dispF4A, dispF4B;
        resetEnv(dispF4A, true, true);
        dispF4A.applyPowerStateLocked(0);
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        gB.mmioTrap = true;
        dispF4A.runProductionFullStop();
        assert(hasPendingBackendStopFor(&gOps));
        gB.mmioTrap = false;
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);

        dispF4B.primary = true; dispF4B.logicalPM = true; dispF4B.directOn = true;
        dispF4B.bootMapping = &gBootMem.mapObj; dispF4B.producerReady = true;
        assert(dispF4B.tryClaimPrimarySingleton());
        dispF4B.lifecycleState = Display::kLifeActive;
        assert(dispF4B.waitDisplayAwake() == Display::WakeStatus::Ready);
        dispF4B.backendActive = false; dispF4B.backendStartDeferred = true;
        dispF4B.pendingQueueKick = false; dispF4B.sleepParkKey = {}; dispF4B.queue.clear();
        dispF4B.displayAwakeConfirmed = true; dispF4B.panelPowerOff = false; dispF4B.standbyRequested = false;
        assert(hasPendingBackendStopFor(&gOps));

        // Competing drainer holds ActivationState::Draining while dispF4B's offGateStopDrainEntry runs!
        std::atomic<bool> inCompetingStop{false}, releaseCompetingStop{false};
        gB.onStop = [&] {
            inCompetingStop.store(true, std::memory_order_release);
            while (!releaseCompetingStop.load(std::memory_order_acquire)) std::this_thread::yield();
        };
        std::thread tCompeting([&] { assert(drainPendingBackendStops(true) == DrainStopStatus::Ok); });
        while (!inCompetingStop.load(std::memory_order_acquire)) std::this_thread::yield();

        // Now dispF4B attempts ensureBackendStarted() -> schedules off-gate worker -> sees Contended -> rearms latchTimer!
        dispF4B.timer.arms = 0;
        assert(dispF4B.ensureBackendStarted() == Display::BackendStartStatus::Contended);
        drainHostThreadCalls();
        assert(dispF4B.backendStartDeferred && !dispF4B.backendActive && dispF4B.timer.arms >= 1u);

        // Competing drainer finishes!
        releaseCompetingStop.store(true, std::memory_order_release);
        tCompeting.join();
        gB.onStop = nullptr;
        assert(!hasPendingBackendStopFor(&gOps));

        // Empty-queue latchTick() retries backendStartDeferred and activates backend!
        assert(!dispF4B.pendingQueueKick && !dispF4B.sleepParkKey.request && dispF4B.queue.empty());
        dispF4B.latchTick();
        assert(dispF4B.backendActive && !dispF4B.backendStartDeferred);
        dispF4B.runProductionFullStop();
        drainHostThreadCalls();
    }

    // 12. F9 (Major): Superseded pending boot confirmation (Wake A submits boot flip -> Wake B arrives
    //     BEFORE A confirms -> A's latchTick confirms later) MUST settle hardware protection WITHOUT
    //     consuming Wake B's postWakeReplaceRequired, clearing backoff and rearming recovery for Wake B!
    {
        Display dispF9;
        resetEnv(dispF9, true, false);
        dispF9.directBoot = false; dispF9.shownSlot = 1; dispF9.shownStride = 400;
        dispF9.directSlots[1] = {&gSurf, &gMem, nullptr, 0x20000000u, 1, 1, gMem.physical, gMem.physical, gMem.physical, gMem.physical, 1, gDpuBackendGen, dispF9.backendActivationSeq, {}, false};
        dispF9.displayAwakeConfirmed = true;
        gB.unlatched = false; gB.latched = false; gB.autoLatchAfter = 0;
        advanceWakeDisplayCycle(true, 103u);
        const uint64_t cycleA = captureWakeDisplayCycle();
        dispF9.postWakeReplaceRequired = true;
        // Wake A submits boot flip -> backendBootConfirmPending = true for cycleA!
        assert(dispF9.stepPostWakeReplaceLocked());
        assert(dispF9.backendBootConfirmPending && dispF9.bootConfirmWakeCycle == cycleA && dispF9.postWakeAttemptInFlight);
        // Wake B (104) arrives BEFORE Wake A's hardware boot flip latches!
        advanceWakeDisplayCycle(true, 104u);
        dispF9.postWakeReplaceRequired = true;
        dispF9.postWakeReplaceRetryAfter = gNow + 999999999ull;
        // Now Wake A's older boot flip latches on latchTick()!
        gB.latched = true;
        dispF9.timer.arms = 0;
        dispF9.latchTick();
        // Hardware boot settled, AND Wake B's postWakeReplaceRequired SURVIVES with zero backoff + armed recovery!
        assert(dispF9.directBoot && !dispF9.backendBootConfirmPending);
        assert(dispF9.postWakeReplaceRequired && dispF9.postWakeReplaceRetryAfter == 0ull);
        assert(!queryConfirmedWakeState(104u, false, false));
        assert(!dispF9.transferred && dispF9.timer.arms >= 1u);
        // Next step for Wake B checks independently verified black route (preserving prior provenance):
        assert(!dispF9.stepPostWakeReplaceLocked());
        assert(!dispF9.postWakeReplaceRequired && !queryConfirmedWakeState(104u, false, false));
        dispF9.runProductionFullStop();
        drainHostThreadCalls();
    }

    // 13. F10 (Major): Real legacy kickSwapQueue() enters producer fence wait (transferred = true,
    //     fenceFor == &r1) -> family drops &r1 and recycles its address -> addValidated(&r1) MUST clear
    //     fenceFor AND release transferred = false so subsequent kickSwapQueue() presents instead of wedging!
    {
        Display dispF10;
        resetEnv(dispF10, true, false);
        OriginalLegacySwapRequest rF10, rNext;
        setupSwap(rF10, &gSurf, 16100, true);
        setupSwap(rNext, &gSurf, 16101, true);
        assert(dispF10.validate(&rF10));
        dispF10.queue = {&rF10};
        dispF10.gpuReady = false; gGpuReady = false; gIssued = 88u; gRetired = 80u;
        dispF10.kickSwapQueue();
        assert(dispF10.transferred && dispF10.fenceFor == &rF10 && !dispF10.latchRequest);
        // Family drops rF10 and recycles &rF10 while rNext is queued!
        dispF10.queue = {&rNext};
        assert(dispF10.validate(&rNext));
        assert(dispF10.addValidated(&rF10)); // recycled address &rF10!
        assert(dispF10.fenceFor == nullptr && !dispF10.transferred && dispF10.pendingQueueKick);
        // Kicking the queue now presents rNext cleanly (NOT wedged at stat(2))!
        dispF10.gpuReady = true; gGpuReady = true; gRetired = 88u;
        const unsigned stat2Before = native_legacy_swapstat[2];
        dispF10.kickSwapQueue();
        assert(dispF10.latchRequest == &rNext && native_legacy_swapstat[2] == stat2Before);
        dispF10.runProductionFullStop();
        drainHostThreadCalls();
    }

    // 14. F12 (Minor): Legacy kickOnce() / advanceQueueAfterCompletion() with blanked+standby panel
    //     retires confirmed or terminal head immediately (even when postWakeReplaceRequired == true)
    //     WITHOUT calling sheng_display_standby_notify(false)!
    {
        Display dispF12;
        resetEnv(dispF12, false, false);
        OriginalLegacySwapRequest rTerm, rConf;
        setupSwap(rTerm, &gSurf, 16200, true);
        setupSwap(rConf, &gSurf, 16201, true);
        assert(dispF12.addValidated(&rTerm));
        dispF12.queue = {&rTerm};
        dispF12.rememberFailedRetirement(&rTerm);
        __atomic_store_n(&gPanelBlanked, true, __ATOMIC_RELEASE);
        dispF12.standbyRequested = true; dispF12.panelPowerOff = false;
        dispF12.postWakeReplaceRequired = true; dispF12.transferred = false;
        const unsigned wakeOffBefore = gStandbyOffCalls;
        const size_t compBefore = gCompleted.size();
        dispF12.kickSwapQueue();
        assert(gCompleted.size() == compBefore + 1u && gCompleted.back() == &rTerm);
        assert(dispF12.standbyRequested && gStandbyOffCalls == wakeOffBefore);
        // Same via advanceQueueAfterCompletion() with confirmed head next in queue:
        assert(dispF12.addValidated(&rConf));
        dispF12.queue = {&rConf};
        dispF12.rememberConfirmedRetirement(&rConf, 98765ull);
        dispF12.postWakeReplaceRequired = false;
        dispF12.advanceQueueAfterCompletion(&rTerm, true, true);
        assert(gCompleted.size() == compBefore + 2u && gCompleted.back() == &rConf);
        assert(dispF12.standbyRequested && gStandbyOffCalls == wakeOffBefore);
        __atomic_store_n(&gPanelBlanked, false, __ATOMIC_RELEASE);
        dispF12.runProductionFullStop();
        drainHostThreadCalls();
    }

    // 15. R18a B1 (Blocker): Gated setPowerState(0) NEVER waits for gStandbyMmioOpRefs while holding
    //     workLoop gate or gStandbyNotifyLock! While ops->stop() holds gStandbyMmioOpRefs AND
    //     synchronously re-enters native_legacy_direct_snapshot() (which takes workLoop gate!),
    //     setPowerState(0) completes cleanly with ZERO AB-BA deadlock, standby_notify(true) fires
    //     ONLY AFTER ops->stop() finishes, AND setPowerState(0) returns ONLY AFTER standby_notify(true)!
    //     Also verify intervening PM-on during off-gate standby wait aborts stale standby-off!
    {
        Display dispB1A, dispB1B;
        resetEnv(dispB1A, true, true);
        dispB1A.applyPowerStateLocked(0);
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        gB.mmioTrap = true;
        dispB1A.runProductionFullStop();
        assert(hasPendingBackendStopFor(&gOps));
        gB.mmioTrap = false;
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);

        dispB1B.primary = true; dispB1B.logicalPM = true; dispB1B.directOn = false;
        dispB1B.bootMapping = &gBootMem.mapObj; dispB1B.producerReady = true;
        dispB1B.mdp = nullptr; dispB1B.mdpMap = nullptr; dispB1B.directPages = nullptr; dispB1B.directPagesCap = 0;
        dispB1B.latchTimer = nullptr;
        assert(dispB1B.tryClaimPrimarySingleton());
        dispB1B.lifecycleState = Display::kLifeActive;
        {
            BackendGuard guard(gBlankIntentLock);
            gPhysicalStandbyOff = false; gStandbyEntryPending = false; gBlankIntentStandbyOff = false;
        }
        dispB1B.displayAwakeConfirmed = true; dispB1B.panelPowerOff = false; dispB1B.standbyRequested = false;
        assert(dispB1B.loop.addEventSource(&dispB1B.fenceTimerObj) == kIOReturnSuccess);
        regsMap.va = reinterpret_cast<uint8_t *>(dispB1B.regs);
        Timer::next = &dispB1B.timer;
        const unsigned savedScan = gBootDpuScanout;
        gBootDpuScanout = 2;
        dispB1B.startDirect();
        Timer::next = nullptr;
        gBootDpuScanout = savedScan;
        // Publish direct display and ensure pending stop is still present (startDirect scheduled off-gate drain? Wait:
        // drain it cleanly or create a fresh pending stop while gDirectDisplay == &dispB1B!).
        drainHostThreadCalls();
        // Create a fresh pending stop on dispB1B while dispB1B is live & published as gDirectDisplay!
        assert(__atomic_load_n(&gDirectDisplay, __ATOMIC_ACQUIRE) == &dispB1B);
        if (!dispB1B.backendActive) assert(dispB1B.ensureBackendStarted() == Display::BackendStartStatus::Active);
        assert(enqueuePendingBackendStop(&gOps, dispB1B.backendStartedGen, dispB1B.backendActivationSeq, dispB1B.displayId) == EnqueueStopStatus::Enqueued);
        dispB1B.backendActive = false;

        std::atomic<bool> inStopB1{false}, pmEnteredGate{false}, stopDidSnapshot{false}, stopDone{false};
        std::atomic<bool> notifyAfterStop{false}, pmReturnedAfterNotify{false};
        std::atomic<unsigned> notifyCountB1{0};
        gB.onStop = [&] {
            inStopB1.store(true, std::memory_order_release);
            // Wait until setPowerState(0) has run applyPowerStateLocked(0) and released workLoop gate!
            while (!pmEnteredGate.load(std::memory_order_acquire)) std::this_thread::yield();
            // Re-enter workLoop gate via native_legacy_direct_snapshot()! Would AB-BA DEADLOCK if PM-off held gate!
            native_legacy_direct_snapshot();
            stopDidSnapshot.store(true, std::memory_order_release);
            stopDone.store(true, std::memory_order_release);
        };
        static std::atomic<bool> *sB1StopDone = nullptr, *sB1NotifyAfter = nullptr;
        static std::atomic<unsigned> *sB1NotifyCnt = nullptr;
        sB1StopDone = &stopDone; sB1NotifyAfter = &notifyAfterStop; sB1NotifyCnt = &notifyCountB1;
        onStandbyNotify = [](bool wantOff) {
            if (wantOff && sB1StopDone && sB1NotifyAfter && sB1NotifyCnt) {
                sB1NotifyAfter->store(sB1StopDone->load(std::memory_order_acquire), std::memory_order_release);
                sB1NotifyCnt->fetch_add(1u, std::memory_order_acq_rel);
            }
        };
        assert(dispB1B.drainPendingBackendStop() == DrainStopStatus::Contended);
        while (!inStopB1.load(std::memory_order_acquire)) std::this_thread::yield();
        const uint64_t epB1 = __atomic_load_n(&gAwakeStandbyEpoch, __ATOMIC_ACQUIRE);
        std::thread tSetPm0([&] {
            assert(dispB1B.setPowerState(0, nullptr) == kIOReturnSuccess);
            pmReturnedAfterNotify.store(notifyCountB1.load(std::memory_order_acquire) >= 1u, std::memory_order_release);
        });
        while (__atomic_load_n(&gAwakeStandbyEpoch, __ATOMIC_ACQUIRE) == epB1) std::this_thread::yield();
        assert(notifyCountB1.load(std::memory_order_acquire) == 0u);
        pmEnteredGate.store(true, std::memory_order_release);
        tSetPm0.join();
        drainHostThreadCalls();
        gB.onStop = nullptr; onStandbyNotify = nullptr;
        assert(stopDidSnapshot.load(std::memory_order_acquire) && notifyAfterStop.load(std::memory_order_acquire));
        assert(pmReturnedAfterNotify.load(std::memory_order_acquire));
        assert(__atomic_load_n(&gStandbyMmioOpRefs, __ATOMIC_ACQUIRE) == 0u);

        // Intervening PM-on during off-gate standby-off wait aborts stale standby-off!
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        assert(dispB1B.setPowerState(1, nullptr) == kIOReturnSuccess);
        if (!dispB1B.backendActive) assert(dispB1B.ensureBackendStarted() == Display::BackendStartStatus::Active);
        assert(enqueuePendingBackendStop(&gOps, dispB1B.backendStartedGen, dispB1B.backendActivationSeq, dispB1B.displayId) == EnqueueStopStatus::Enqueued);
        dispB1B.backendActive = false;
        std::atomic<bool> inStopAbort{false}, releaseAbort{false};
        gB.onStop = [&] {
            inStopAbort.store(true, std::memory_order_release);
            while (!releaseAbort.load(std::memory_order_acquire)) std::this_thread::yield();
        };
        assert(dispB1B.drainPendingBackendStop() == DrainStopStatus::Contended);
        while (!inStopAbort.load(std::memory_order_acquire)) std::this_thread::yield();
        const unsigned onBeforeAbort = __atomic_load_n(&gStandbyOnCalls, __ATOMIC_ACQUIRE);
        const uint64_t epAbort = __atomic_load_n(&gAwakeStandbyEpoch, __ATOMIC_ACQUIRE);
        std::thread tPm0Abort([&] { assert(dispB1B.setPowerState(0, nullptr) == kIOReturnSuccess); });
        while (__atomic_load_n(&gAwakeStandbyEpoch, __ATOMIC_ACQUIRE) == epAbort) std::this_thread::yield();
        // PM-on arrives BEFORE ops->stop() finishes -> must abort stale PM-off!
        assert(dispB1B.setPowerState(1, nullptr) == kIOReturnSuccess);
        releaseAbort.store(true, std::memory_order_release);
        tPm0Abort.join();
        drainHostThreadCalls();
        gB.onStop = nullptr;
        assert(__atomic_load_n(&gStandbyOnCalls, __ATOMIC_ACQUIRE) == onBeforeAbort);
        assert(!dispB1B.panelPowerOff && !dispB1B.standbyRequested);
        dispB1B.runProductionFullStop();
        drainHostThreadCalls();
        dispB1B.mdp = dispB1B.regs; dispB1B.latchTimer = &dispB1B.timer;
    }

    // 16. R18a B2 (Blocker): Global drainers (retryBackendStop / native_dpu_drain_pending_stops /
    //     publishDpuBackend) acquire gStandbyMmioOpRefs inside drainPendingBackendStops(), serializing
    //     against concurrent PM-off AND refusing ops->stop() once standby-off is pending or active!
    {
        Display dispB2;
        resetEnv(dispB2, true, true);
        assert(enqueuePendingBackendStop(&gOps, dispB2.backendStartedGen, dispB2.backendActivationSeq, dispB2.displayId) == EnqueueStopStatus::Enqueued);
        dispB2.backendActive = false;
        std::atomic<bool> inGlobalStop{false}, releaseGlobalStop{false}, globalDone{false}, notifyAfterGlobal{false};
        gB.onStop = [&] {
            inGlobalStop.store(true, std::memory_order_release);
            while (!releaseGlobalStop.load(std::memory_order_acquire)) std::this_thread::yield();
            globalDone.store(true, std::memory_order_release);
        };
        static std::atomic<bool> *sB2Done = nullptr, *sB2After = nullptr;
        sB2Done = &globalDone; sB2After = &notifyAfterGlobal;
        onStandbyNotify = [](bool wantOff) {
            if (wantOff && sB2Done && sB2After)
                sB2After->store(sB2Done->load(std::memory_order_acquire), std::memory_order_release);
        };
        // Drive global drainer directly (mmioKnownReady == true on absent/notify-only or global probe on present):
        std::thread tGlobal([&] {
            if (&sheng_display_standby_mmio_ready) retryBackendStop(nullptr, nullptr);
            else assert(drainPendingBackendStops(true) == DrainStopStatus::Ok);
        });
        while (!inGlobalStop.load(std::memory_order_acquire)) std::this_thread::yield();
        assert(__atomic_load_n(&gStandbyMmioOpRefs, __ATOMIC_ACQUIRE) == 1u);
        const uint64_t epB2 = __atomic_load_n(&gAwakeStandbyEpoch, __ATOMIC_ACQUIRE);
        std::thread tPmB2([&] { assert(dispB2.setPowerState(0, nullptr) == kIOReturnSuccess); });
        while (__atomic_load_n(&gAwakeStandbyEpoch, __ATOMIC_ACQUIRE) == epB2) std::this_thread::yield();
        assert(!notifyAfterGlobal.load(std::memory_order_acquire));
        releaseGlobalStop.store(true, std::memory_order_release);
        tGlobal.join();
        tPmB2.join();
        drainHostThreadCalls();
        gB.onStop = nullptr; onStandbyNotify = nullptr;
        assert(notifyAfterGlobal.load(std::memory_order_acquire) && !hasPendingBackendStopFor(&gOps));
        assert(__atomic_load_n(&gStandbyMmioOpRefs, __ATOMIC_ACQUIRE) == 0u);

        // Once standby-off is active, global drainers MUST NOT touch ops->stop()!
        assert(dispB2.setPowerState(1, nullptr) == kIOReturnSuccess);
        assert(dispB2.ensureBackendStarted() == Display::BackendStartStatus::Active);
        assert(enqueuePendingBackendStop(&gOps, dispB2.backendStartedGen, dispB2.backendActivationSeq, dispB2.displayId) == EnqueueStopStatus::Enqueued);
        dispB2.backendActive = false;
        assert(dispB2.setPowerState(0, nullptr) == kIOReturnSuccess);
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        gB.mmioTrap = true;
        const unsigned stopsBeforeB2 = gB.stopCalls;
        assert(!native_dpu_drain_pending_stops());
        assert(drainPendingBackendStops(true) == DrainStopStatus::NotReady);
        assert(gB.stopCalls == stopsBeforeB2 && hasPendingBackendStopFor(&gOps));
        gB.mmioTrap = false;
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        assert(dispB2.setPowerState(1, nullptr) == kIOReturnSuccess);
        drainHostThreadCalls();
        assert(!hasPendingBackendStopFor(&gOps));
        dispB2.runProductionFullStop();
        drainHostThreadCalls();
    }

    // 17. R18a B3 (Blocker): Physical standby state (gPhysicalStandbyOff) survives Display A stop/revoke
    //     and Display B promotion on standby_notify-only builds (AND absent builds when wait_awake==false):
    //     Display B startDirect() BEFORE PM-on MUST NOT fabricate displayAwakeConfirmed or touch MMIO;
    //     PM-on then wakes physical standby, clears gPhysicalStandbyOff, drains pending stop, and starts backend!
    {
        Display dispB3A, dispB3B;
        resetEnv(dispB3A, true, true);
        assert(dispB3A.setPowerState(0, nullptr) == kIOReturnSuccess);
        {
            BackendGuard guard(gBlankIntentLock);
            assert(gPhysicalStandbyOff);
        }
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        gWakeResult = false;
        gB.mmioTrap = true;
        dispB3A.runProductionFullStop();
        drainHostThreadCalls();
        assert(hasPendingBackendStopFor(&gOps));
        {
            BackendGuard guard(gBlankIntentLock);
            assert(gPhysicalStandbyOff); // Physical standby SURVIVED Display A stop/revoke!
        }

        // Display B claims primary and runs startDirectInitLocked() BEFORE PM-on -> ZERO MMIO trap!
        dispB3B.primary = true; dispB3B.logicalPM = true; dispB3B.directOn = true;
        dispB3B.bootMapping = &gBootMem.mapObj; dispB3B.producerReady = true;
        assert(dispB3B.tryClaimPrimarySingleton());
        dispB3B.lifecycleState = Display::kLifeActive;
        {
            BackendGuard guard(gBlankIntentLock);
            assert(gPhysicalStandbyOff); // Physical standby SURVIVED Display B singleton claim!
        }
        const unsigned startsBeforeB3 = gB.startCalls, stopsBeforeB3 = gB.stopCalls;
        dispB3B.runProductionStartDirectInit();
        drainHostThreadCalls();
        assert(gB.startCalls == startsBeforeB3 && gB.stopCalls == stopsBeforeB3);
        assert(dispB3B.backendStartDeferred && !dispB3B.backendActive && !dispB3B.displayAwakeConfirmed);
        if (!&sheng_display_standby_mmio_ready && !&sheng_display_standby_wait_awake) {
            assert(dispB3B.standbyRequested);
            assert(!dispB3B.tryRefreshFallbackAwake());
        }
        assert(!dispB3B.displayMmioReady());

        // Now PM-on runs -> notifies standby(false), clears gPhysicalStandbyOff, drains pending stop, activates backend!
        gB.mmioTrap = false;
        gWakeResult = true;
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        assert(dispB3B.setPowerState(1, nullptr) == kIOReturnSuccess);
        drainHostThreadCalls();
        {
            BackendGuard guard(gBlankIntentLock);
            assert(!gPhysicalStandbyOff);
        }
        assert(!hasPendingBackendStopFor(&gOps));
        if (dispB3B.backendStartDeferred) dispB3B.latchTick();
        assert(dispB3B.backendActive && !dispB3B.backendStartDeferred);
        dispB3B.runProductionFullStop();
        drainHostThreadCalls();
    }

    // 17b. Debounce leaves MMIO accessible for 500 ms after wantOff.
    // Both retry and retirement must refuse a stop, even across ownership.
    if (&sheng_display_standby_mmio_ready) for (bool retire : {false, true}) {
        Display first, next;
        resetEnv(first);
        assert(first.setPowerState(0, nullptr) == kIOReturnSuccess);
        assert(gStandbyWantOff && sheng_display_standby_mmio_ready());
        gB.mmioTrap = true;
        first.runProductionFullStop();
        drainHostThreadCalls();
        assert(gPhysicalStandbyOff && hasPendingBackendStopFor(&gOps));
        const auto stops = gB.stopCalls, starts = gB.startCalls;
        retryBackendStop(nullptr, nullptr);
        assert(!native_dpu_drain_pending_stops() && hasPendingBackendStopFor(&gOps));
        assert(next.tryClaimPrimarySingleton());
        next.bootMapping = &gBootMem.mapObj;
        next.lifecycleState = Display::kLifeActive;
        next.runProductionStartDirectInit();
        assert(next.backendStartDeferred && !next.displayMmioReady());
        assert(!next.scheduleOffGatePendingStopDrainLocked(true));
        next.latchTick();
        drainHostThreadCalls();
        assert(!next.backendActive && !gWakeCalls && gStandbyWantOff && gPhysicalStandbyOff);
        if (retire) {
            const auto aborted = gAbortedBackendStops;
            native_dpu_unregister_backend(&gOps);
            assert(gAbortedBackendStops == aborted + 1 && !hasPendingBackendStopFor(&gOps));
        }
        gNow += 500000000ull;
        __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        assert(!next.displayMmioReady() && gB.stopCalls == stops && gB.startCalls == starts);
        if (!retire) {
            // Reopening the probe alone cannot satisfy the awake fast path.
            __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            next.displayAwakeConfirmed = true;
            gWakeResult = false;
            assert(next.waitDisplayAwake() == Display::WakeStatus::Failed);
            assert(gWakeCalls == 1u && gPhysicalStandbyOff && gStandbyWantOff);
            assert(!native_dpu_drain_pending_stops() && gB.stopCalls == stops);
            gWakeResult = true;
            assert(next.waitDisplayAwake() == Display::WakeStatus::Ready);
            assert(gWakeCalls == 2u && !gPhysicalStandbyOff && !gStandbyWantOff);
            gB.mmioTrap = false;
            assert(native_dpu_drain_pending_stops() && gB.stopCalls == stops + 1);
            assert(next.ensureBackendStarted() == Display::BackendStartStatus::Active);
        }
        gB.mmioTrap = false;
        next.runProductionFullStop();
        drainHostThreadCalls();
    }

    // 18. R18a M1 (F4 PM-off + delayed PM-on readiness):
    //     Empty-queue backendStartDeferred -> PM-off -> latchTick while panelPowerOff (no rearm) ->
    //     PM-on while displayMmioReady() is STILL false -> resumeSuspendedConfirmation() STILL arms
    //     latchTimer -> readiness flips true -> latchTick() activates backend!
    if (&sheng_display_standby_mmio_ready) {
        Display dispM1Pm;
        resetEnv(dispM1Pm, true, false);
        dispM1Pm.backendActive = false; dispM1Pm.backendStartDeferred = true;
        dispM1Pm.pendingQueueKick = false; dispM1Pm.sleepParkKey = {}; dispM1Pm.queue.clear();
        assert(dispM1Pm.setPowerState(0, nullptr) == kIOReturnSuccess);
        __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        dispM1Pm.timer.arms = 0;
        dispM1Pm.latchTick(); // while panelPowerOff == true -> must NOT activate or arm!
        assert(!dispM1Pm.backendActive && dispM1Pm.backendStartDeferred);
        // PM-on while gTestMmioReady is STILL 0 -> resumeSuspendedConfirmation() MUST arm latchTimer!
        dispM1Pm.timer.arms = 0;
        assert(dispM1Pm.setPowerState(1, nullptr) == kIOReturnSuccess);
        assert(!dispM1Pm.panelPowerOff && !dispM1Pm.standbyRequested && dispM1Pm.backendStartDeferred);
        assert(dispM1Pm.timer.arms >= 1u);
        // Readiness later becomes true -> latchTick() activates backend cleanly on empty queue!
        __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        dispM1Pm.latchTick();
        assert(dispM1Pm.backendActive && !dispM1Pm.backendStartDeferred);
        dispM1Pm.runProductionFullStop();
        drainHostThreadCalls();
    }

    // 19. R18a m1 (F10 observed/sticky legacy rejection):
    //     Legacy observed fenced request dropped by family -> rejectLegacyValidatedOffLoop(..., obsGen)
    //     runs gated rejectAct -> clears slot, clears fenceFor == nullptr, releases transferred = false!
    //     While still family-owned OR on a newer generation (gen != obsGen), slot & fence stay intact!
    {
        Display dispM1Obs;
        resetEnv(dispM1Obs, true, false);
        OriginalLegacySwapRequest rObs;
        setupSwap(rObs, &gSurf, 18100, true);
        assert(dispM1Obs.validate(&rObs));
        dispM1Obs.queue = {&rObs};
        dispM1Obs.gpuReady = false; gGpuReady = false; gIssued = 120u; gRetired = 110u;
        dispM1Obs.kickSwapQueue();
        assert(dispM1Obs.transferred && dispM1Obs.fenceFor == &rObs);
        const uint64_t obsGen = dispM1Obs.validatedGenOf(&rObs);
        assert(obsGen != 0ull);
        // While STILL family-owned (in queue), rejection MUST preserve slot & fence!
        dispM1Obs.rejectLegacyValidatedOffLoop(&rObs, 0ull, true, 0ull, obsGen);
        assert(dispM1Obs.isLegacyValidated(&rObs) && dispM1Obs.fenceFor == &rObs && dispM1Obs.transferred);
        // Wrong generation (obsGen - 1) MUST preserve slot & fence even after family drop!
        dispM1Obs.queue.clear();
        dispM1Obs.rejectLegacyValidatedOffLoop(&rObs, 0ull, true, 0ull, obsGen - 1ull);
        assert(dispM1Obs.isLegacyValidated(&rObs) && dispM1Obs.fenceFor == &rObs && dispM1Obs.transferred);
        // Matching obsGen after family drop MUST clear slot, clear fenceFor, and release transferred!
        dispM1Obs.rejectLegacyValidatedOffLoop(&rObs, 0ull, true, 0ull, obsGen);
        assert(!dispM1Obs.isLegacyValidated(&rObs) && dispM1Obs.fenceFor == nullptr && !dispM1Obs.transferred);
        dispM1Obs.runProductionFullStop();
        drainHostThreadCalls();
    }

    // 20. R19a B1 (Blocker): Provider ops->stop() synchronously calls setPowerState(0) on the SAME
    //     thread holding gStandbyMmioOpRefs -> MUST NOT self-deadlock, MUST return async IOKit PM
    //     microsecond timeout (kPmAsyncAckUs > 0, NOT 0), and standbyEntryEntry() MUST commit
    //     notify(true) + call acknowledgeSetPowerState() ONLY AFTER ops->stop() returns!
    {
        Display dispR19B1;
        resetEnv(dispR19B1, true, true);
        assert(enqueuePendingBackendStop(&gOps, dispR19B1.backendStartedGen, dispR19B1.backendActivationSeq, dispR19B1.displayId) == EnqueueStopStatus::Enqueued);
        dispR19B1.backendActive = false;
        std::atomic<bool> stopFinished{false}, notifyAfterStop{false};
        std::atomic<IOReturn> reentRet{-1};
        static std::atomic<bool> *sR19B1StopDone = nullptr, *sR19B1NotifyAfter = nullptr;
        sR19B1StopDone = &stopFinished; sR19B1NotifyAfter = &notifyAfterStop;
        onStandbyNotify = [](bool wantOff) {
            if (wantOff && sR19B1StopDone && sR19B1NotifyAfter)
                sR19B1NotifyAfter->store(sR19B1StopDone->load(std::memory_order_acquire), std::memory_order_release);
        };
        gB.onStop = [&] {
            // Re-enter setPowerState(0) synchronously from the thread holding gStandbyMmioOpRefs!
            const IOReturn rc = dispR19B1.setPowerState(0, nullptr);
            reentRet.store(rc, std::memory_order_release);
            // Must NOT have acked yet and must NOT have notified standby(true) yet!
            assert(rc == Display::kPmAsyncAckUs);
            assert(__atomic_load_n(&dispR19B1.pmAckCalls, __ATOMIC_ACQUIRE) == 0u);
            assert(!notifyAfterStop.load(std::memory_order_acquire));
            stopFinished.store(true, std::memory_order_release);
        };
        assert(dispR19B1.drainPendingBackendStop() == DrainStopStatus::Contended);
        drainHostThreadCalls();
        gB.onStop = nullptr; onStandbyNotify = nullptr;
        assert(reentRet.load(std::memory_order_acquire) == Display::kPmAsyncAckUs);
        assert(notifyAfterStop.load(std::memory_order_acquire));
        assert(__atomic_load_n(&dispR19B1.pmAckCalls, __ATOMIC_ACQUIRE) == 1u);
        assert(__atomic_load_n(&gStandbyMmioOpRefs, __ATOMIC_ACQUIRE) == 0u);
        dispR19B1.runProductionFullStop();
        drainHostThreadCalls();
    }

    // 21. R19a B2 (Blocker): ALL THREE PM-off premature-ack executions:
    //     (a) Already-gated setPowerState(0) with active reservation returns kPmAsyncAckUs (NOT 0)
    //         and commits notify(true) + acknowledgeSetPowerState() after gate & ops->stop() finish;
    //     (b) Concurrent stop() while setPowerState(0) waits off-gate MUST NOT release setPowerState(0)
    //         early or drop physical standby notification;
    //     (c) Repeated setPowerState(0) coalesces without bumping gAwakeStandbyEpoch, runs notify(true)
    //         EXACTLY ONCE after ops->stop(), and neither caller returns before notify(true) finishes!
    {
        // (a) Already-gated setPowerState(0)
        Display dispB2a;
        resetEnv(dispB2a, true, true);
        assert(enqueuePendingBackendStop(&gOps, dispB2a.backendStartedGen, dispB2a.backendActivationSeq, dispB2a.displayId) == EnqueueStopStatus::Enqueued);
        dispB2a.backendActive = false;
        std::atomic<bool> inStop{false}, releaseStop{false}, stopDone{false}, notifyAfter{false};
        gB.onStop = [&] {
            inStop.store(true, std::memory_order_release);
            while (!releaseStop.load(std::memory_order_acquire)) std::this_thread::yield();
            stopDone.store(true, std::memory_order_release);
        };
        static std::atomic<bool> *sB2aDone = nullptr, *sB2aAfter = nullptr;
        sB2aDone = &stopDone; sB2aAfter = &notifyAfter;
        onStandbyNotify = [](bool wantOff) {
            if (wantOff && sB2aDone && sB2aAfter)
                sB2aAfter->store(sB2aDone->load(std::memory_order_acquire), std::memory_order_release);
        };
        assert(dispB2a.drainPendingBackendStop() == DrainStopStatus::Contended);
        while (!inStop.load(std::memory_order_acquire)) std::this_thread::yield();
        IOReturn gatedRet = -1;
        dispB2a.loop.runAction([](void *owner, void *outPtr, void *, void *, void *) -> IOReturn {
            auto *d = static_cast<Display *>(owner);
            assert(d->loop.inGate());
            *static_cast<IOReturn *>(outPtr) = d->setPowerState(0, nullptr);
            return kIOReturnSuccess;
        }, &dispB2a, &gatedRet);
        assert(gatedRet == Display::kPmAsyncAckUs);
        assert(__atomic_load_n(&dispB2a.pmAckCalls, __ATOMIC_ACQUIRE) == 0u);
        assert(!notifyAfter.load(std::memory_order_acquire));
        releaseStop.store(true, std::memory_order_release);
        drainHostThreadCalls();
        gB.onStop = nullptr; onStandbyNotify = nullptr;
        assert(notifyAfter.load(std::memory_order_acquire));
        assert(__atomic_load_n(&dispB2a.pmAckCalls, __ATOMIC_ACQUIRE) == 1u);
        dispB2a.runProductionFullStop();
        drainHostThreadCalls();

        // (b) Concurrent stop() while synchronous setPowerState(0) waits off-gate
        Display dispB2b;
        resetEnv(dispB2b, true, true);
        assert(enqueuePendingBackendStop(&gOps, dispB2b.backendStartedGen, dispB2b.backendActivationSeq, dispB2b.displayId) == EnqueueStopStatus::Enqueued);
        dispB2b.backendActive = false;
        std::atomic<bool> inStopB{false}, releaseStopB{false}, stopDoneB{false}, notifyDoneB{false}, pm0Returned{false};
        gB.onStop = [&] {
            inStopB.store(true, std::memory_order_release);
            while (!releaseStopB.load(std::memory_order_acquire)) std::this_thread::yield();
            stopDoneB.store(true, std::memory_order_release);
        };
        static std::atomic<bool> *sB2bStopDone = nullptr, *sB2bNotifyDone = nullptr;
        sB2bStopDone = &stopDoneB; sB2bNotifyDone = &notifyDoneB;
        onStandbyNotify = [](bool wantOff) {
            if (wantOff && sB2bStopDone && sB2bNotifyDone) {
                assert(sB2bStopDone->load(std::memory_order_acquire));
                sB2bNotifyDone->store(true, std::memory_order_release);
            }
        };
        assert(dispB2b.drainPendingBackendStop() == DrainStopStatus::Contended);
        while (!inStopB.load(std::memory_order_acquire)) std::this_thread::yield();
        std::thread tPm0B([&] {
            assert(dispB2b.setPowerState(0, nullptr) == kIOReturnSuccess);
            assert(notifyDoneB.load(std::memory_order_acquire));
            pm0Returned.store(true, std::memory_order_release);
        });
        while (__atomic_load_n(&dispB2b.pmOffWaiters, __ATOMIC_ACQUIRE) == 0u) std::this_thread::yield();
        std::thread tStopB([&] { dispB2b.runProductionFullStop(); });
        while (__atomic_load_n(&dispB2b.lifecycleState, __ATOMIC_ACQUIRE) != Display::kLifeStopping) std::this_thread::yield();
        // Even after stop() claimed kLifeStopping, PM-off MUST NOT bail out before ops->stop() & notify(true)!
        for (unsigned spin = 0; spin < 64u; ++spin) std::this_thread::yield();
        assert(!pm0Returned.load(std::memory_order_acquire) && !notifyDoneB.load(std::memory_order_acquire));
        releaseStopB.store(true, std::memory_order_release);
        tPm0B.join();
        tStopB.join();
        drainHostThreadCalls();
        gB.onStop = nullptr; onStandbyNotify = nullptr;
        assert(notifyDoneB.load(std::memory_order_acquire) && dispB2b.lifecycleState == Display::kLifeStopped);
        { BackendGuard guard(gBlankIntentLock); assert(gPhysicalStandbyOff); }

        // (c) Repeated setPowerState(0) coalescing (m2): epoch stays stable, gStandbyOnCalls delta == 1,
        //     and NEITHER sync PM-off caller returns while onStandbyNotify is blocked mid-notify(true)!
        Display dispB2c;
        resetEnv(dispB2c, true, true);
        assert(enqueuePendingBackendStop(&gOps, dispB2c.backendStartedGen, dispB2c.backendActivationSeq, dispB2c.displayId) == EnqueueStopStatus::Enqueued);
        dispB2c.backendActive = false;
        std::atomic<bool> inStopC{false}, releaseStopC{false}, stopDoneC{false};
        std::atomic<bool> inNotifyC{false}, releaseNotifyC{false};
        std::atomic<unsigned> notifyCntC{0}, returnedCntC{0};
        gB.onStop = [&] {
            inStopC.store(true, std::memory_order_release);
            while (!releaseStopC.load(std::memory_order_acquire)) std::this_thread::yield();
            stopDoneC.store(true, std::memory_order_release);
        };
        static std::atomic<bool> *sB2cStopDone = nullptr, *sB2cInNotify = nullptr, *sB2cReleaseNotify = nullptr;
        static std::atomic<unsigned> *sB2cNotifyCnt = nullptr;
        sB2cStopDone = &stopDoneC; sB2cInNotify = &inNotifyC; sB2cReleaseNotify = &releaseNotifyC; sB2cNotifyCnt = &notifyCntC;
        onStandbyNotify = [](bool wantOff) {
            if (wantOff && sB2cStopDone && sB2cNotifyCnt && sB2cInNotify && sB2cReleaseNotify) {
                assert(sB2cStopDone->load(std::memory_order_acquire));
                sB2cNotifyCnt->fetch_add(1u, std::memory_order_acq_rel);
                sB2cInNotify->store(true, std::memory_order_release);
                while (!sB2cReleaseNotify->load(std::memory_order_acquire)) std::this_thread::yield();
            }
        };
        assert(dispB2c.drainPendingBackendStop() == DrainStopStatus::Contended);
        while (!inStopC.load(std::memory_order_acquire)) std::this_thread::yield();
        const unsigned standbyOnBeforeC = __atomic_load_n(&gStandbyOnCalls, __ATOMIC_ACQUIRE);
        const uint64_t epBeforeC = __atomic_load_n(&gAwakeStandbyEpoch, __ATOMIC_ACQUIRE);
        std::thread tPmC1([&] {
            assert(dispB2c.setPowerState(0, nullptr) == kIOReturnSuccess);
            assert(notifyCntC.load(std::memory_order_acquire) == 1u);
            returnedCntC.fetch_add(1u, std::memory_order_acq_rel);
        });
        while (__atomic_load_n(&dispB2c.pmOffWaiters, __ATOMIC_ACQUIRE) < 1u) std::this_thread::yield();
        const uint64_t epAfterFirstC = __atomic_load_n(&gAwakeStandbyEpoch, __ATOMIC_ACQUIRE);
        assert(epAfterFirstC == epBeforeC + 1u);
        std::thread tPmC2([&] {
            assert(dispB2c.setPowerState(0, nullptr) == kIOReturnSuccess);
            assert(notifyCntC.load(std::memory_order_acquire) == 1u);
            returnedCntC.fetch_add(1u, std::memory_order_acq_rel);
        });
        while (__atomic_load_n(&dispB2c.pmOffWaiters, __ATOMIC_ACQUIRE) < 2u) std::this_thread::yield();
        // Second PM-off MUST coalesce onto epAfterFirstC without bumping epoch or releasing first waiter!
        assert(__atomic_load_n(&gAwakeStandbyEpoch, __ATOMIC_ACQUIRE) == epAfterFirstC);
        assert(returnedCntC.load(std::memory_order_acquire) == 0u && notifyCntC.load(std::memory_order_acquire) == 0u);
        releaseStopC.store(true, std::memory_order_release);
        // Wait until commitAct enters notify(true), then verify NEITHER PM caller has returned yet!
        while (!inNotifyC.load(std::memory_order_acquire)) std::this_thread::yield();
        for (unsigned spin = 0; spin < 64u; ++spin) std::this_thread::yield();
        assert(returnedCntC.load(std::memory_order_acquire) == 0u);
        releaseNotifyC.store(true, std::memory_order_release);
        tPmC1.join();
        tPmC2.join();
        drainHostThreadCalls();
        gB.onStop = nullptr; onStandbyNotify = nullptr;
        assert(__atomic_load_n(&gStandbyOnCalls, __ATOMIC_ACQUIRE) == standbyOnBeforeC + 1u);
        assert(notifyCntC.load(std::memory_order_acquire) == 1u && returnedCntC.load(std::memory_order_acquire) == 2u);
        dispB2c.runProductionFullStop();
        drainHostThreadCalls();
    }

    // 22. R19a B3 (Blocker):
    //     (a) While gStandbyEntryPending == true (before notify(true) commits), displayMmioReady()
    //         returns FALSE even if gTestMmioReady == 1, AND deferred notify(true) executes ON
    //         workLoop gate (loop.inGate() == true), preventing any race with raw MMIO polls!
    //     (b) Reentrant stop() called synchronously inside deferred notify(true) defers cleanly
    //         onto asyncStopCall with ZERO deadlock on gStandbyNotifyLock!
    {
        Display dispR19B3;
        resetEnv(dispR19B3, true, true);
        assert(enqueuePendingBackendStop(&gOps, dispR19B3.backendStartedGen, dispR19B3.backendActivationSeq, dispR19B3.displayId) == EnqueueStopStatus::Enqueued);
        dispR19B3.backendActive = false;
        std::atomic<bool> inStop3{false}, releaseStop3{false}, sawNotifyInGate{false};
        gB.onStop = [&] {
            inStop3.store(true, std::memory_order_release);
            while (!releaseStop3.load(std::memory_order_acquire)) std::this_thread::yield();
        };
        static Display *sB3Disp = nullptr;
        static std::atomic<bool> *sB3InGate = nullptr;
        sB3Disp = &dispR19B3; sB3InGate = &sawNotifyInGate;
        onStandbyNotify = [](bool wantOff) {
            if (wantOff && sB3Disp && sB3InGate) {
                sB3InGate->store(sB3Disp->loop.inGate(), std::memory_order_release);
                // Re-enter stop() synchronously from inside notify(true)! Must defer without deadlocking!
                sB3Disp->runProductionFullStop();
            }
        };
        assert(dispR19B3.drainPendingBackendStop() == DrainStopStatus::Contended);
        while (!inStop3.load(std::memory_order_acquire)) std::this_thread::yield();
        std::thread tPm3([&] { assert(dispR19B3.setPowerState(0, nullptr) == kIOReturnSuccess); });
        while (__atomic_load_n(&dispR19B3.pmOffWaiters, __ATOMIC_ACQUIRE) == 0u) std::this_thread::yield();
        // Hardware probe is still 1, yet gStandbyEntryPending == true MUST reject displayMmioReady()!
        __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
        assert(!dispR19B3.displayMmioReady());
        releaseStop3.store(true, std::memory_order_release);
        tPm3.join();
        drainHostThreadCalls();
        gB.onStop = nullptr; onStandbyNotify = nullptr; sB3Disp = nullptr;
        assert(sawNotifyInGate.load(std::memory_order_acquire));
        assert(dispR19B3.lifecycleState == Display::kLifeStopped);
    }

    // 23. R19a B4 (Blocker): On wait_awake-linked / mmio_ready-absent builds, wake-time
    //     native_dpu_register_backend() inside sheng_display_standby_wait_awake() during setPowerState(1)
    //     while ops->stop() concurrently calls native_legacy_direct_snapshot() MUST NOT AB-BA deadlock!
    if (!&sheng_display_standby_mmio_ready && &sheng_display_standby_wait_awake) {
        Display dispB4;
        resetEnv(dispB4, true, false);
        assert(dispB4.loop.addEventSource(&dispB4.fenceTimerObj) == kIOReturnSuccess);
        dispB4.directOn = false; dispB4.mdp = nullptr; dispB4.mdpMap = nullptr;
        dispB4.directPages = nullptr; dispB4.directPagesCap = 0; dispB4.latchTimer = nullptr;
        regsMap.va = reinterpret_cast<uint8_t *>(dispB4.regs);
        Timer::next = &dispB4.timer;
        const unsigned savedScan4 = gBootDpuScanout;
        gBootDpuScanout = 2;
        dispB4.startDirect();
        Timer::next = nullptr;
        gBootDpuScanout = savedScan4;
        drainHostThreadCalls();
        assert(__atomic_load_n(&gDirectDisplay, __ATOMIC_ACQUIRE) == &dispB4);
        if (!dispB4.backendActive) assert(dispB4.ensureBackendStarted() == Display::BackendStartStatus::Active);
        assert(enqueuePendingBackendStop(&gOps, dispB4.backendStartedGen, dispB4.backendActivationSeq, dispB4.displayId) == EnqueueStopStatus::Enqueued);
        dispB4.backendActive = false;

        std::atomic<bool> inStop4{false}, wakeEntered{false}, snapOk{false}, regOk{false};
        static std::atomic<bool> *sB4WakeEntered = nullptr, *sB4RegOk = nullptr;
        static Display *sB4Disp = nullptr;
        sB4WakeEntered = &wakeEntered; sB4RegOk = &regOk; sB4Disp = &dispB4;
        gB.onStop = [&] {
            inStop4.store(true, std::memory_order_release);
            // Wait until setPowerState(1) is inside sheng_display_standby_wait_awake() calling register_backend!
            while (!wakeEntered.load(std::memory_order_acquire)) std::this_thread::yield();
            for (unsigned i = 0; i < 32u; ++i) std::this_thread::yield();
            // Re-enter workLoop gate via native_legacy_direct_snapshot()! Would deadlock if PM-on held gate!
            native_legacy_direct_snapshot();
            snapOk.store(true, std::memory_order_release);
        };
        duringWake = [] {
            assert(!sB4Disp->loop.inGate());
            sB4WakeEntered->store(true, std::memory_order_release);
            // Synchronously replace backend (blocks in publishDpuBackend waiting on old gen ref held by ops->stop)!
            assert(native_dpu_register_backend(&gOps2) == 0);
            sB4RegOk->store(true, std::memory_order_release);
        };
        assert(dispB4.drainPendingBackendStop() == DrainStopStatus::Contended);
        while (!inStop4.load(std::memory_order_acquire)) std::this_thread::yield();
        assert(dispB4.setPowerState(1, nullptr) == kIOReturnSuccess);
        drainHostThreadCalls();
        gB.onStop = nullptr; duringWake = nullptr; sB4Disp = nullptr;
        assert(snapOk.load(std::memory_order_acquire) && regOk.load(std::memory_order_acquire));
        assert(dispB4.displayAwakeConfirmed && native_dpu_active_backend() == &gOps2);
        native_dpu_unregister_backend(&gOps2);
        dispB4.runProductionFullStop();
        drainHostThreadCalls();
        dispB4.mdp = dispB4.regs; dispB4.latchTimer = &dispB4.timer;
    }

    // 24. R19a M1 (Major): On notify-only builds, PM-on arriving during sheng_system_sleeping != 0
    //     records notifyOnlyWakePending (keeping gPhysicalStandbyOff == true) and arms the timer;
    //     once sleep clears, latchTick() -> tryRefreshFallbackAwake() re-issues notify(false), clears
    //     gPhysicalStandbyOff, and activates the deferred backend! Also verify explicit waitDisplayAwake()
    //     rechecks sheng_system_sleeping AFTER notify(false)!
    if (!&sheng_display_standby_mmio_ready && !&sheng_display_standby_wait_awake) {
        Display dispM1No;
        resetEnv(dispM1No, true, false);
        dispM1No.backendActive = false; dispM1No.backendStartDeferred = true;
        dispM1No.pendingQueueKick = false; dispM1No.sleepParkKey = {}; dispM1No.queue.clear();
        assert(dispM1No.setPowerState(0, nullptr) == kIOReturnSuccess);
        { BackendGuard guard(gBlankIntentLock); assert(gPhysicalStandbyOff); }
        // PM-on arrives while system sleep is active!
        __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
        dispM1No.timer.arms = 0;
        const unsigned offCallsBefore = __atomic_load_n(&gStandbyOffCalls, __ATOMIC_ACQUIRE);
        assert(dispM1No.setPowerState(1, nullptr) == kIOReturnSuccess);
        {
            BackendGuard guard(gBlankIntentLock);
            assert(gPhysicalStandbyOff && dispM1No.notifyOnlyWakePending);
        }
        assert(!dispM1No.displayAwakeConfirmed && dispM1No.backendStartDeferred && dispM1No.timer.arms >= 1u);
        assert(__atomic_load_n(&gStandbyOffCalls, __ATOMIC_ACQUIRE) == offCallsBefore + 1u);
        // Sleep clears -> timer retry re-issues notify(false), clears physical standby, and starts backend!
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        dispM1No.latchTick();
        drainHostThreadCalls();
        {
            BackendGuard guard(gBlankIntentLock);
            assert(!gPhysicalStandbyOff && !dispM1No.notifyOnlyWakePending);
        }
        assert(__atomic_load_n(&gStandbyOffCalls, __ATOMIC_ACQUIRE) == offCallsBefore + 2u);
        assert(dispM1No.displayAwakeConfirmed && dispM1No.backendActive && !dispM1No.backendStartDeferred);

        // Explicit waitDisplayAwake() post-notify sleep recheck: sleep flips 0 -> 1 inside notify(false)!
        assert(dispM1No.setPowerState(0, nullptr) == kIOReturnSuccess);
        dispM1No.panelPowerOff = false;
        onStandbyNotify = [](bool wantOff) {
            if (!wantOff) __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
        };
        assert(dispM1No.waitDisplayAwake() == Display::WakeStatus::Failed);
        onStandbyNotify = nullptr;
        {
            BackendGuard guard(gBlankIntentLock);
            assert(gPhysicalStandbyOff && dispM1No.notifyOnlyWakePending);
        }
        assert(!dispM1No.displayAwakeConfirmed);
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        dispM1No.runProductionFullStop();
        drainHostThreadCalls();
    }

}

// Separate stack frames for the simulated MMIO register files under ASan.
__attribute__((noinline)) static void testPmTeardownAndDispatch() {
    // 25. R20a B1 (Blocker): Stopping-phase admission gap — stop() claims kLifeStopping and blocks
    //     waiting for stopDrainInFlight (ops->stop()); ops->stop() synchronously calls setPowerState(0).
    //     MUST admit standbyEntryCall (gated on !pmTransitionClosing, NOT kLifeActive), return kPmAsyncAckUs
    //     (3000000, NOT 0), commit notify(true) AFTER ops->stop(), and deliver ack strictly BEFORE PMstop()!
    {
        Display disp25;
        resetEnv(disp25, true, true);
        assert(enqueuePendingBackendStop(&gOps, disp25.backendStartedGen, disp25.backendActivationSeq, disp25.displayId) == EnqueueStopStatus::Enqueued);
        disp25.backendActive = false;
        std::atomic<bool> inStop25{false}, waitStopping25{false}, stopDone25{false}, notifyOk25{false}, ackBeforePmStop25{false};
        std::atomic<IOReturn> pmRet25{-1};
        gB.onStop = [&] {
            inStop25.store(true, std::memory_order_release);
            while (!waitStopping25.load(std::memory_order_acquire)) std::this_thread::yield();
            const IOReturn rc = disp25.setPowerState(0, nullptr);
            pmRet25.store(rc, std::memory_order_release);
            stopDone25.store(true, std::memory_order_release);
        };
        static std::atomic<bool> *s25StopDone = nullptr, *s25NotifyOk = nullptr;
        s25StopDone = &stopDone25; s25NotifyOk = &notifyOk25;
        onStandbyNotify = [](bool wantOff) {
            if (wantOff && s25StopDone && s25NotifyOk) {
                assert(s25StopDone->load(std::memory_order_acquire));
                s25NotifyOk->store(true, std::memory_order_release);
            }
        };
        disp25.onPMStop = [&] {
            if (__atomic_load_n(&disp25.pmAckCalls, __ATOMIC_ACQUIRE) == 1u)
                ackBeforePmStop25.store(true, std::memory_order_release);
        };
        assert(disp25.drainPendingBackendStop() == DrainStopStatus::Contended);
        while (!inStop25.load(std::memory_order_acquire)) std::this_thread::yield();
        std::thread tStop25([&] { disp25.runProductionFullStop(); });
        while (__atomic_load_n(&disp25.lifecycleState, __ATOMIC_ACQUIRE) != Display::kLifeStopping) std::this_thread::yield();
        waitStopping25.store(true, std::memory_order_release);
        tStop25.join();
        drainHostThreadCalls();
        gB.onStop = nullptr; onStandbyNotify = nullptr;
        assert(pmRet25.load(std::memory_order_acquire) == Display::kPmAsyncAckUs);
        assert(Display::kPmAsyncAckUs == 3000000);
        assert(notifyOk25.load(std::memory_order_acquire));
        assert(ackBeforePmStop25.load(std::memory_order_acquire));
        assert(__atomic_load_n(&disp25.pmAckCalls, __ATOMIC_ACQUIRE) == 1u && disp25.lifecycleState == Display::kLifeStopped);
    }

    // 26. R20a B2 (Blocker): Late off-gate setPowerState(0) arriving AFTER pmTransitionClosing == true
    //     while a global drainer holds gStandbyMmioOpRefs == 1 MUST NOT start an uncounted sync wait;
    //     it returns kPmAsyncAckUs immediately, and finalizeStopOffGate() commits notify(true) and flushes
    //     the async ack strictly BEFORE PMstop()!
    {
        Display disp26;
        resetEnv(disp26, true, true);
        assert(enqueuePendingBackendStop(&gOps, disp26.backendStartedGen, disp26.backendActivationSeq, disp26.displayId) == EnqueueStopStatus::Enqueued);
        disp26.backendActive = false;
        std::atomic<bool> inGlobalStop26{false}, releaseGlobalStop26{false}, globalStopDone26{false};
        std::atomic<bool> notifyAfterGlobal26{false}, ackBeforePmStop26{false};
        gB.onStop = [&] {
            inGlobalStop26.store(true, std::memory_order_release);
            while (!releaseGlobalStop26.load(std::memory_order_acquire)) std::this_thread::yield();
            globalStopDone26.store(true, std::memory_order_release);
        };
        static std::atomic<bool> *s26StopDone = nullptr, *s26NotifyAfter = nullptr;
        s26StopDone = &globalStopDone26; s26NotifyAfter = &notifyAfterGlobal26;
        onStandbyNotify = [](bool wantOff) {
            if (wantOff && s26StopDone && s26NotifyAfter) {
                assert(s26StopDone->load(std::memory_order_acquire));
                s26NotifyAfter->store(true, std::memory_order_release);
            }
        };
        disp26.onPMStop = [&] {
            if (__atomic_load_n(&disp26.pmAckCalls, __ATOMIC_ACQUIRE) == 1u)
                ackBeforePmStop26.store(true, std::memory_order_release);
        };
        // Global drainer holds gStandbyMmioOpRefs == 1 independently of disp26.stopDrainInFlight!
        std::thread tGlobal26([&] { (void)drainPendingBackendStops(true); });
        while (!inGlobalStop26.load(std::memory_order_acquire)) std::this_thread::yield();
        assert(__atomic_load_n(&gStandbyMmioOpRefs, __ATOMIC_SEQ_CST) == 1u);
        // Pause finalizeStopOffGate() right after setting pmTransitionClosing = true (before revoke)!
        __atomic_store_n(&disp26.pmWakeWaiters, 1u, __ATOMIC_SEQ_CST);
        std::thread tStop26([&] { disp26.runProductionFullStop(); });
        while (!__atomic_load_n(&disp26.pmTransitionClosing, __ATOMIC_ACQUIRE)) std::this_thread::yield();
        // Late OFF-GATE setPowerState(0) MUST return kPmAsyncAckUs immediately (NO uncounted sync wait)!
        const IOReturn lateRc = disp26.setPowerState(0, nullptr);
        assert(lateRc == Display::kPmAsyncAckUs);
        assert(__atomic_load_n(&disp26.pmOffWaiters, __ATOMIC_SEQ_CST) == 0u);
        { BackendGuard g(gBlankIntentLock); assert(gStandbyEntryPending); }
        // Unblock finalizeStopOffGate() -> revoke sees gStandbyEntryPending, waits on gStandbyMmioOpRefs!
        __atomic_store_n(&disp26.pmWakeWaiters, 0u, __ATOMIC_SEQ_CST);
        for (unsigned spin = 0; spin < 64u; ++spin) std::this_thread::yield();
        assert(!notifyAfterGlobal26.load(std::memory_order_acquire));
        releaseGlobalStop26.store(true, std::memory_order_release);
        tGlobal26.join();
        tStop26.join();
        drainHostThreadCalls();
        gB.onStop = nullptr; onStandbyNotify = nullptr;
        assert(notifyAfterGlobal26.load(std::memory_order_acquire));
        assert(ackBeforePmStop26.load(std::memory_order_acquire));
        assert(__atomic_load_n(&disp26.pmAckCalls, __ATOMIC_ACQUIRE) == 1u && disp26.lifecycleState == Display::kLifeStopped);
    }

    // 26b. Join a PM caller paused before its action, even after revoke
    // and the final provider callback. Its off must precede the only ack.
    {
        Display d;
        resetEnv(d);
        std::atomic<bool> paused{false};
        std::thread::id caller;
        gBeforeRunAction = [&] {
            if (std::this_thread::get_id() != caller) return;
            paused.store(true, std::memory_order_release);
            while (!__atomic_load_n(&d.pmStopping, __ATOMIC_ACQUIRE)) std::this_thread::yield();
            assert(d.blankIntentRevoked && !d.latchTimer && !d.fenceTimer && !d.pmStopCalls);
        };
        d.onPmAck = [&] {
            assert(!d.loop.inGate() && !d.pmStopCalls && !standbyHardwareBarriersActive());
            assert(gStandbyOnCalls == 1u && !__atomic_load_n(&d.pmActiveCalls, __ATOMIC_SEQ_CST));
        };
        d.onPMStop = [&] { assert(d.pmAckCalls == 1u && gStandbyWantOff); };
        std::thread off([&] {
            caller = std::this_thread::get_id();
            assert(d.setPowerState(0, nullptr) == Display::kPmAsyncAckUs);
        });
        while (!paused.load(std::memory_order_acquire)) std::this_thread::yield();
        assert(__atomic_load_n(&d.pmActiveCalls, __ATOMIC_SEQ_CST) == 1u);
        d.runProductionFullStop();
        off.join();
        gBeforeRunAction = nullptr;
        drainHostThreadCalls();
        assert(d.pmStopCalls == 1u && d.pmAckCalls == 1u && !d.pmOffPendingAcks && !d.pmReadyToAck);
        assert(d.setPowerState(0, nullptr) == kIOReturnSuccess && d.pmAckCalls == 1u);
    }

    // 26c. Teardown's own provider cannot wait for its MMIO reservation.
    // Exercise coalescing, cancellation and a newer off in the same drain.
    for (unsigned sequence = 0; sequence < 3; ++sequence) {
        Display d;
        resetEnv(d);
        const unsigned debt = sequence == 2 ? 3u : 2u;
        const bool finalOff = sequence != 1;
        const auto stopper = std::this_thread::get_id();
        bool returned = false;
        gB.onStop = [&] {
            assert(std::this_thread::get_id() == stopper && d.blankIntentRevoked);
            assert(gStandbyMmioOpThreads.contains(currentThreadToken()) && !d.pmStopping);
            assert(d.setPowerState(0, nullptr) == Display::kPmAsyncAckUs);
            assert(d.setPowerState(0, nullptr) == Display::kPmAsyncAckUs);
            if (sequence) assert(d.setPowerState(1, nullptr) == kIOReturnSuccess);
            if (sequence == 2) assert(d.setPowerState(0, nullptr) == Display::kPmAsyncAckUs);
            assert(!gStandbyOnCalls && !d.pmAckCalls && !d.pmOffWaiters && !d.standbyEntryInFlight);
            returned = true;
        };
        d.onPmAck = [&] {
            assert(returned && d.pmStopping && !d.pmStopCalls && !d.loop.inGate());
            assert(!standbyHardwareBarriersActive() && gStandbyOnCalls == unsigned(finalOff));
        };
        d.onPMStop = [&] { assert(d.pmAckCalls == debt && !d.pmReadyToAck && !d.pmOffPendingAcks); };
        d.runProductionFullStop();
        drainHostThreadCalls();
        gB.onStop = nullptr;
        assert(returned && d.pmStopCalls == 1u && d.pmAckCalls == debt);
        assert(gPhysicalStandbyOff == finalOff && gStandbyWantOff == unsigned(finalOff));
    }

    // 27. R20a B3 + Caution #2: Harvested/promoted acks MUST be delivered strictly BEFORE PMstop(),
    //     and reentrant stop() called synchronously inside onPmAck MUST defer cleanly without deadlocking!
    {
        Display disp27;
        resetEnv(disp27, true, true);
        assert(enqueuePendingBackendStop(&gOps, disp27.backendStartedGen, disp27.backendActivationSeq, disp27.displayId) == EnqueueStopStatus::Enqueued);
        disp27.backendActive = false;
        std::atomic<bool> inStop27{false}, releaseStop27{false}, ackBeforePmStop27{false}, reentStopCalled27{false};
        gB.onStop = [&] {
            inStop27.store(true, std::memory_order_release);
            while (!releaseStop27.load(std::memory_order_acquire)) std::this_thread::yield();
        };
        const auto caller = std::this_thread::get_id();
        std::atomic<bool> workerHeld{false}, releaseWorker{false};
        beforeStandbyWorker = [&] {
            workerHeld.store(true, std::memory_order_release);
            while (!releaseWorker.load(std::memory_order_acquire)) std::this_thread::yield();
        };
        disp27.onPmAck = [&] {
            assert(std::this_thread::get_id() == caller && !disp27.loop.inGate());
            assert(__atomic_load_n(&disp27.pmActiveCalls, __ATOMIC_SEQ_CST) == 1u);
            assert(disp27.pmActiveThreads.contains(currentThreadToken()));
            assert(disp27.pmStopCalls == 0u);
            reentStopCalled27.store(true, std::memory_order_release);
            // Re-enter stop() synchronously from inside acknowledgeSetPowerState()! Must defer cleanly!
            disp27.runProductionFullStop();
        };
        disp27.onPMStop = [&] {
            if (__atomic_load_n(&disp27.pmAckCalls, __ATOMIC_ACQUIRE) >= 1u)
                ackBeforePmStop27.store(true, std::memory_order_release);
        };
        assert(disp27.drainPendingBackendStop() == DrainStopStatus::Contended);
        while (!inStop27.load(std::memory_order_acquire)) std::this_thread::yield();
        // Gated PM-off returns kPmAsyncAckUs (records 1 pending ack).
        IOReturn gatedOffRc = 0;
        disp27.loop.runAction([](void *owner, void *outPtr, void *, void *, void *) -> IOReturn {
            *static_cast<IOReturn *>(outPtr) = static_cast<Display *>(owner)->setPowerState(0, nullptr);
            return kIOReturnSuccess;
        }, &disp27, &gatedOffRc);
        assert(gatedOffRc == Display::kPmAsyncAckUs);
        // Off-gate PM-on cancels pending PM-off -> promotes ack to pmReadyToAck and flushes under PmCallGuard ->
        // onPmAck reentrantly invokes stop() (deferred via pmActiveThreads!) -> no deadlock!
        while (!workerHeld.load(std::memory_order_acquire)) std::this_thread::yield();
        releaseStop27.store(true, std::memory_order_release);
        assert(disp27.setPowerState(1, nullptr) == kIOReturnSuccess);
        assert(reentStopCalled27.load(std::memory_order_acquire));
        releaseWorker.store(true, std::memory_order_release);
        drainHostThreadCalls();
        beforeStandbyWorker = nullptr;
        gB.onStop = nullptr;
        assert(reentStopCalled27.load(std::memory_order_acquire));
        assert(ackBeforePmStop27.load(std::memory_order_acquire));
        assert(__atomic_load_n(&disp27.pmAckCalls, __ATOMIC_ACQUIRE) == 1u && disp27.pmStopCalls == 1u);
        assert(disp27.lifecycleState == Display::kLifeStopped);
    }

    // 27b. The standby worker owns dispatch and can reenter stop.
    {
        Display d;
        resetEnv(d);
        const auto caller = std::this_thread::get_id();
        std::atomic<bool> release{false};
        beforeStandbyWorker = [&] { while (!release.load(std::memory_order_acquire)) std::this_thread::yield(); };
        d.onPmAck = [&] {
            assert(std::this_thread::get_id() != caller && !d.loop.inGate());
            assert(!__atomic_load_n(&d.pmActiveCalls, __ATOMIC_SEQ_CST));
            assert(__atomic_load_n(&d.standbyEntryThread, __ATOMIC_ACQUIRE) == currentThreadToken());
            assert(!d.pmStopCalls && gStandbyOnCalls == 1u);
            d.runProductionFullStop();
        };
        __atomic_add_fetch(&gPhysicalWakeInFlight, 1u, __ATOMIC_SEQ_CST);
        assert(d.loop.runAction([](void *owner, void *, void *, void *, void *) -> IOReturn {
            return static_cast<Display *>(owner)->setPowerState(0, nullptr);
        }, &d) == Display::kPmAsyncAckUs);
        __atomic_sub_fetch(&gPhysicalWakeInFlight, 1u, __ATOMIC_SEQ_CST);
        release.store(true, std::memory_order_release);
        drainHostThreadCalls();
        beforeStandbyWorker = nullptr;
        assert(d.pmAckCalls == 1u && d.pmStopCalls == 1u && d.lifecycleState == Display::kLifeStopped);
    }

    // 27c. Cancellation inside registry retirement is ready immediately.
    // The unrelated wake reservation stays held until the ack has run.
    if (&sheng_display_standby_mmio_ready) {
        Display d;
        resetEnv(d);
        const auto provider = std::this_thread::get_id();
        std::atomic<bool> workerReady{false}, release{false}, waiting{false};
        onRegistryWait = [&] { waiting.store(true, std::memory_order_release); };
        beforeStandbyWorker = [&] {
            workerReady.store(true, std::memory_order_release);
            while (!release.load(std::memory_order_acquire)) std::this_thread::yield();
        };
        d.onPmAck = [&] {
            assert(std::this_thread::get_id() != provider && !d.loop.inGate());
            assert(!__atomic_load_n(&gRegistryGate, __ATOMIC_ACQUIRE));
            assert(!gStandbyMmioOpThreads.contains(currentThreadToken()) && !d.pmStopCalls);
            assert(__atomic_load_n(&gPhysicalWakeInFlight, __ATOMIC_SEQ_CST) == 1u);
        };
        gB.onStop = [&] {
            assert(__atomic_load_n(&gRegistryGate, __ATOMIC_ACQUIRE));
            assert(gStandbyMmioOpThreads.contains(currentThreadToken()));
            assert(d.setPowerState(0, nullptr) == Display::kPmAsyncAckUs);
            while (!workerReady.load(std::memory_order_acquire)) std::this_thread::yield();
            assert(d.setPowerState(1, nullptr) == kIOReturnSuccess);
            assert(!__atomic_load_n(&d.pmAckCalls, __ATOMIC_ACQUIRE));
            release.store(true, std::memory_order_release);
            while (!waiting.load(std::memory_order_acquire)) std::this_thread::yield();
            assert(!__atomic_load_n(&d.pmAckCalls, __ATOMIC_ACQUIRE));
        };
        __atomic_add_fetch(&gPhysicalWakeInFlight, 1u, __ATOMIC_SEQ_CST);
        native_dpu_unregister_backend(&gOps);
        drainHostThreadCalls();
        onRegistryWait = nullptr;
        __atomic_sub_fetch(&gPhysicalWakeInFlight, 1u, __ATOMIC_SEQ_CST);
        beforeStandbyWorker = nullptr;
        gB.onStop = nullptr;
        assert(d.pmAckCalls == 1u && !gStandbyOnCalls && !d.pmReadyToAck);
        d.runProductionFullStop();
    }

    // 28. R20a B4 (Blocker): Lock-order concurrency stress — concurrent gated PM-on wake scheduling
    //     vs concurrent PM-off / start() / stop() under TSan (zero AB-BA deadlock).
    if (&sheng_display_standby_wait_awake) {
        for (unsigned round = 0; round < 8u; ++round) {
            Display disp28;
            resetEnv(disp28, true, false);
            disp28.ensurePmCalloutsAllocated();
            const auto installedOff = disp28.standbyEntryCall, installedOn = disp28.pmWakeCall;
            const size_t allocated = gHostAllocatedCalls.size();
            Rendezvous competing;
            beforeOnLock = beforeClaimLock = [&] { competing.meet(); };
            std::atomic<bool> go28{false}, duplicateDone{false};
            std::thread duplicate([&] {
                IOService provider;
                assert(!disp28.start(&provider));
                duplicateDone.store(true, std::memory_order_release);
            });
            std::thread t1([&] {
                while (!go28.load(std::memory_order_acquire)) std::this_thread::yield();
                disp28.loop.runAction([](void *owner, void *, void *, void *, void *) -> IOReturn {
                    auto *d = static_cast<Display *>(owner);
                    (void)d->setPowerState(1, nullptr);
                    (void)d->tryRefreshFallbackAwake();
                    return kIOReturnSuccess;
                }, &disp28, nullptr);
            });
            std::thread t2([&] {
                while (!go28.load(std::memory_order_acquire)) std::this_thread::yield();
                (void)disp28.setPowerState(0, nullptr);
                while (!duplicateDone.load(std::memory_order_acquire)) std::this_thread::yield();
                disp28.runProductionFullStop();
            });
            go28.store(true, std::memory_order_release);
            t1.join();
            t2.join();
            drainHostThreadCalls();
            duplicate.join();
            beforeOnLock = beforeClaimLock = nullptr;
            assert(competing.arrived == 2u && gHostAllocatedCalls.size() == allocated);
            assert(disp28.standbyEntryCall == installedOff && disp28.pmWakeCall == installedOn);
            assert(disp28.lifecycleState == Display::kLifeStopped && !disp28.baseStartCalls);
        }
    }

    // 29. R20a B5 (Blocker): Gated ensurePendingConfirmArmed() -> tryRefreshFallbackAwake() on
    //     wait_awake-linked / mmio_ready-absent builds MUST NOT recursively re-enter ensurePendingConfirmArmed()!
    if (!&sheng_display_standby_mmio_ready && &sheng_display_standby_wait_awake) {
        Display disp29;
        resetEnv(disp29, true, true);
        disp29.backendBootConfirmPending = true;
        disp29.backendBootConfirmSince = gNow;
        disp29.displayAwakeConfirmed = false;
        disp29.timer.arms = 0;
        const unsigned wakesBefore29 = __atomic_load_n(&gWakeCalls, __ATOMIC_ACQUIRE);
        std::atomic<bool> wakeOffGate29{false};
        static Display *s29Disp = nullptr;
        static std::atomic<bool> *s29OffGate = nullptr;
        s29Disp = &disp29; s29OffGate = &wakeOffGate29;
        duringWake = [] { s29OffGate->store(!s29Disp->loop.inGate(), std::memory_order_release); };
        disp29.loop.runAction([](void *owner, void *, void *, void *, void *) -> IOReturn {
            auto *d = static_cast<Display *>(owner);
            d->ensurePendingConfirmArmed();
            assert(d->backendConfirmSuspended && d->timer.arms >= 1u && d->timer.lastUs == 10000u);
            return kIOReturnSuccess;
        }, &disp29, nullptr);
        drainHostThreadCalls();
        duringWake = nullptr; s29Disp = nullptr;
        assert(wakeOffGate29.load(std::memory_order_acquire));
        assert(__atomic_load_n(&gWakeCalls, __ATOMIC_ACQUIRE) == wakesBefore29 + 1u && disp29.displayAwakeConfirmed);
        disp29.runProductionFullStop();
        drainHostThreadCalls();
    }

    // 30. R20a B6 (Blocker): Zero on-gate wait_awake() even with ZERO active provider barrier!
    //     Gated setPowerState(1) on absent build returns kPmAsyncAckUs and executes wait_awake()
    //     strictly off-gate so wake-time native_dpu_register_backend() never deadlocks!
    if (!&sheng_display_standby_mmio_ready && &sheng_display_standby_wait_awake) {
        Display disp30;
        resetEnv(disp30, true, false);
        assert(disp30.setPowerState(0, nullptr) == kIOReturnSuccess);
        std::atomic<bool> wakeWasOffGate30{false}, regOk30{false};
        static Display *s30Disp = nullptr;
        static std::atomic<bool> *s30OffGate = nullptr, *s30RegOk = nullptr;
        s30Disp = &disp30; s30OffGate = &wakeWasOffGate30; s30RegOk = &regOk30;
        duringWake = [] {
            s30OffGate->store(!s30Disp->loop.inGate(), std::memory_order_release);
            assert(native_dpu_register_backend(&gOps2) == 0);
            s30RegOk->store(true, std::memory_order_release);
        };
        const unsigned wakesBefore30 = __atomic_load_n(&gWakeCalls, __ATOMIC_ACQUIRE);
        IOReturn gatedWakeRc = 0;
        disp30.loop.runAction([](void *owner, void *outPtr, void *, void *, void *) -> IOReturn {
            *static_cast<IOReturn *>(outPtr) = static_cast<Display *>(owner)->setPowerState(1, nullptr);
            return kIOReturnSuccess;
        }, &disp30, &gatedWakeRc);
        assert(gatedWakeRc == Display::kPmAsyncAckUs);
        drainHostThreadCalls();
        duringWake = nullptr; s30Disp = nullptr;
        assert(__atomic_load_n(&gWakeCalls, __ATOMIC_ACQUIRE) == wakesBefore30 + 1u);
        assert(wakeWasOffGate30.load(std::memory_order_acquire) && regOk30.load(std::memory_order_acquire));
        assert(__atomic_load_n(&disp30.pmAckCalls, __ATOMIC_ACQUIRE) == 1u && disp30.displayAwakeConfirmed);
        native_dpu_unregister_backend(&gOps2);
        disp30.runProductionFullStop();
        drainHostThreadCalls();
    }

    // 31. R20a B7 (Blocker):
    //     (a) Stale off-gate wake worker MUST skip sheng_display_standby_wait_awake() after newer PM-off;
    //     (b) Concurrent PM-off waits for gPhysicalWakeInFlight == 0 before issuing notify(true);
    //     (c) Reentrant PM-off called inside sheng_display_standby_wait_awake() returns kPmAsyncAckUs
    //         without self-deadlocking and commits notify(true) + ack after wait_awake() returns!
    if (!&sheng_display_standby_mmio_ready && &sheng_display_standby_wait_awake) {
        // (a) Stale wake skipped after newer completed PM-off
        Display disp31a;
        resetEnv(disp31a, true, false);
        uint64_t oldBlankEp = 0;
        { BackendGuard g(gBlankIntentLock); oldBlankEp = __atomic_load_n(&gBlankIntentEpoch, __ATOMIC_ACQUIRE); }
        assert(disp31a.setPowerState(0, nullptr) == kIOReturnSuccess);
        const unsigned wakesBefore31a = __atomic_load_n(&gWakeCalls, __ATOMIC_ACQUIRE);
        disp31a.completePmWakeOffGate(disp31a.startupGen, oldBlankEp);
        assert(__atomic_load_n(&gWakeCalls, __ATOMIC_ACQUIRE) == wakesBefore31a);
        disp31a.runProductionFullStop();
        drainHostThreadCalls();

        // (b) Concurrent PM-off waits for gPhysicalWakeInFlight == 0 before notify(true)
        Display disp31b;
        resetEnv(disp31b, true, false);
        assert(disp31b.setPowerState(0, nullptr) == kIOReturnSuccess);
        std::atomic<bool> inWake31b{false}, releaseWake31b{false}, wakeExited31b{false}, notifyAfterWake31b{false};
        static std::atomic<bool> *s31bIn = nullptr, *s31bRel = nullptr, *s31bExited = nullptr, *s31bNotifyAfter = nullptr;
        s31bIn = &inWake31b; s31bRel = &releaseWake31b; s31bExited = &wakeExited31b; s31bNotifyAfter = &notifyAfterWake31b;
        duringWake = [] {
            assert(__atomic_load_n(&gPhysicalWakeInFlight, __ATOMIC_SEQ_CST) == 1u);
            s31bIn->store(true, std::memory_order_release);
            while (!s31bRel->load(std::memory_order_acquire)) std::this_thread::yield();
            s31bExited->store(true, std::memory_order_release);
        };
        std::thread tWake31b([&] { assert(disp31b.setPowerState(1, nullptr) == kIOReturnSuccess); });
        while (!inWake31b.load(std::memory_order_acquire)) std::this_thread::yield();
        // Install one-shot onStandbyNotify AFTER tWake31b's notify(false) has already fired!
        onStandbyNotify = [](bool wantOff) {
            if (wantOff && s31bExited && s31bNotifyAfter) {
                assert(s31bExited->load(std::memory_order_acquire));
                assert(__atomic_load_n(&gPhysicalWakeInFlight, __ATOMIC_SEQ_CST) == 0u);
                s31bNotifyAfter->store(true, std::memory_order_release);
            }
        };
        std::thread tOff31b([&] { assert(disp31b.setPowerState(0, nullptr) == kIOReturnSuccess); });
        while (__atomic_load_n(&disp31b.pmOffWaiters, __ATOMIC_ACQUIRE) == 0u) std::this_thread::yield();
        assert(!notifyAfterWake31b.load(std::memory_order_acquire));
        releaseWake31b.store(true, std::memory_order_release);
        tWake31b.join();
        tOff31b.join();
        drainHostThreadCalls();
        duringWake = nullptr; onStandbyNotify = nullptr;
        assert(notifyAfterWake31b.load(std::memory_order_acquire));
        disp31b.runProductionFullStop();
        drainHostThreadCalls();

        // (c) Reentrant PM-off inside sheng_display_standby_wait_awake() returns kPmAsyncAckUs
        Display disp31c;
        resetEnv(disp31c, true, false);
        assert(disp31c.setPowerState(0, nullptr) == kIOReturnSuccess);
        std::atomic<bool> wakeDone31c{false}, notifyAfter31c{false};
        std::atomic<IOReturn> reentOffRc31c{-1};
        static Display *s31cDisp = nullptr;
        static std::atomic<bool> *s31cDone = nullptr, *s31cNotify = nullptr;
        static std::atomic<IOReturn> *s31cRc = nullptr;
        s31cDisp = &disp31c; s31cDone = &wakeDone31c; s31cNotify = &notifyAfter31c; s31cRc = &reentOffRc31c;
        duringWake = [] {
            // Install one-shot onStandbyNotify AFTER setPowerState(1)'s notify(false) has already fired!
            onStandbyNotify = [](bool wantOff) {
                if (wantOff && s31cDone && s31cNotify) {
                    assert(s31cDone->load(std::memory_order_acquire));
                    s31cNotify->store(true, std::memory_order_release);
                }
            };
            const IOReturn rc = s31cDisp->setPowerState(0, nullptr);
            s31cRc->store(rc, std::memory_order_release);
            s31cDone->store(true, std::memory_order_release);
        };
        assert(disp31c.setPowerState(1, nullptr) == kIOReturnSuccess);
        drainHostThreadCalls();
        duringWake = nullptr; onStandbyNotify = nullptr; s31cDisp = nullptr;
        assert(reentOffRc31c.load(std::memory_order_acquire) == Display::kPmAsyncAckUs);
        assert(notifyAfter31c.load(std::memory_order_acquire));
        assert(__atomic_load_n(&disp31c.pmAckCalls, __ATOMIC_ACQUIRE) == 1u);
        disp31c.runProductionFullStop();
        drainHostThreadCalls();
    }

}

static void testRegistryPmDebt() {
    if (!&sheng_display_standby_mmio_ready) return;
    enum class Harvest { Finalizer, OtherCaller, StandbyWorker };
    for (Harvest path : {Harvest::Finalizer, Harvest::OtherCaller, Harvest::StandbyWorker}) {
        Display d;
        resetEnv(d);
        std::thread peer;
        Rendezvous revoked, reentered;
        std::atomic<bool> waiting{false}, releaseWorker{false};
        const auto registry = std::this_thread::get_id();
        auto checkCallback = [&] {
            assert(!d.loop.inGate() && !__atomic_load_n(&gRegistryGate, __ATOMIC_ACQUIRE));
            assert(!__atomic_load_n(&gStandbyMmioOpRefs, __ATOMIC_SEQ_CST));
            assert(d.pmAckCalls == 1u && !d.pmStopCalls);
        };
        d.onPmAck = [&] {
            checkCallback();
            assert(std::this_thread::get_id() != registry);
            if (path == Harvest::OtherCaller) assert(d.pmActiveThreads.contains(currentThreadToken()));
            if (path == Harvest::StandbyWorker)
                assert(__atomic_load_n(&d.standbyEntryThread, __ATOMIC_ACQUIRE) == currentThreadToken());
        };
        d.onPMStop = checkCallback;
        onRegistryWait = [&] {
            assert(!d.loop.inGate());
            waiting.store(true, std::memory_order_release);
        };
        beforeStandbyWorker = [&] { waitUntil(releaseWorker); };
        if (path == Harvest::Finalizer) {
            beforePmCutoff = [&] {
                assert(d.blankIntentRevoked && !d.pmStopping && !d.loop.inGate());
                revoked.meet();
                reentered.meet();
            };
        }
        auto checkWaiting = [&] {
            waitUntil(waiting);
            assert(__atomic_load_n(&gRegistryGate, __ATOMIC_ACQUIRE));
            BackendGuard guard(d.lifecycleLock);
            assert(!d.pmAckCalls && !d.pmStopCalls && d.pmReadyToAck == 1u && d.pmReadyFromRegistry);
            assert(!d.pmOffPendingAcks && !d.pmOffFromRegistry);
        };
        gB.onStop = [&] {
            assert(d.inRegistryStop() && gActivation.state == ActivationState::Draining);
            if (path == Harvest::Finalizer) {
                peer = std::thread([&] { d.runProductionFullStop(); });
                revoked.meet();
            }
            assert(d.setPowerState(0, nullptr) == Display::kPmAsyncAckUs);
            { BackendGuard guard(d.lifecycleLock); assert(d.pmOffPendingAcks == 1u && d.pmOffFromRegistry); }
            if (path == Harvest::StandbyWorker) return;
            if (path == Harvest::Finalizer) {
                assert(d.setPowerState(1, nullptr) == kIOReturnSuccess);
                assert(!gStandbyEntryPending && !d.pmActiveCalls);
                reentered.meet();
            } else {
                peer = std::thread([&] { assert(d.setPowerState(1, nullptr) == kIOReturnSuccess); });
            }
            checkWaiting();
            assert(__atomic_load_n(&gStandbyMmioOpRefs, __ATOMIC_SEQ_CST) == 1u);
        };
        if (path == Harvest::StandbyWorker) {
            // Release the standby worker after the MMIO reservation drops but
            // before unregister releases the registry gate.
            afterRegistryDrain = [&] {
                assert(!standbyHardwareBarriersActive());
                releaseWorker.store(true, std::memory_order_release);
                checkWaiting();
            };
        }
        native_dpu_unregister_backend(&gOps);
        if (peer.joinable()) peer.join();
        releaseWorker.store(true, std::memory_order_release);
        drainHostThreadCalls();
        gB.onStop = beforePmCutoff = beforeStandbyWorker = onRegistryWait = afterRegistryDrain = nullptr;
        assert(waiting && d.pmAckCalls == 1u && !d.pmReadyToAck && !d.pmReadyFromRegistry);
        assert(gStandbyOnCalls == unsigned(path == Harvest::StandbyWorker));
        if (path != Harvest::Finalizer) d.runProductionFullStop();
        assert(d.pmStopCalls == 1u && d.lifecycleState == Display::kLifeStopped);
    }
    std::puts("PASS R22-M2 registry PM debt survives revoke, cross-thread cancellation and worker promotion");
}

static void testParkedSuccessorBudget() {
    if (!&sheng_display_standby_wait_awake) return;
    enum class Park { Awake, Sleep, Recover, Uncached, LateValidation };
    for (bool staged : {false, true}) for (Park path : {Park::Awake, Park::Sleep, Park::Recover,
                                                       Park::Uncached, Park::LateValidation}) {
        const bool uncached = path == Park::Uncached || path == Park::LateValidation;
        const bool asleep = path == Park::Sleep || uncached;
        if (staged && uncached) continue; // Staging requires a validated successor.
        Display d;
        resetEnv(d);
        OriginalLegacySwapRequest first, next;
        setupSwap(first, &gSurf, 324);
        setupSwap(next, &gSurf, 325);
        d.gopDirectPipeline = staged;
        d.queue = {&first, &next};
        assert(d.validate(&first));
        if (!uncached) assert(d.validate(&next));
        d.kickSwapQueue();
        assert(d.latchRequest == &first && d.pendingSlot == 1);
        d.slotForSurface = 2;
        if (staged) {
            d.tryStageNext();
            assert(d.stagedReady && d.stagedRequest == &next && d.stagedSlot == 2);
        }
        const unsigned wakes = gWakeCalls;
        // Lose readiness between the successful hardware poll and queue advancement.
        beforeLatchPublication = [&] {
            __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
            if (!&sheng_display_standby_mmio_ready) d.displayAwakeConfirmed = false;
            if (asleep) __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
        };
        auto poll = [&](bool resume = false) {
            d.loop.runAction([&](void *, void *, void *, void *, void *) -> IOReturn {
                if (resume) d.resumeSuspendedConfirmation(true);
                else d.latchTick();
                return kIOReturnSuccess;
            }, &d);
            drainHostThreadCalls();
        };
        gWakeResult = false;
        gB.latched = true;
        gNow += 1000000ull;
        poll();
        beforeLatchPublication = nullptr;
        assert(gCompleted.size() == 1 && gCompleted[0] == &first && gCompletedTimes[0] == gNow);
        assert(d.pendingQueueKick && d.transferred == staged && d.stagedReady == staged);
        assert(d.isSlotPinned(2) == staged && (gQueuedSlotOwner[2] == d.displayId) == staged);
        assert(gWakeCalls == wakes && d.timer.due == gNow + 10000000ull);
        if (asleep) {
            assert(d.sleepParkKey.request == &next && !d.reslotSince(&next));
            gNow = d.timer.due;
            poll();
            assert(!d.reslotSince(&next) && gWakeCalls == wakes);
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            gNow = d.timer.due;
            poll(staged); // Exercise both resume and latch polling at the sleep boundary.
            assert(!d.sleepParkKey.request && !d.sleepParkSince && gWakeCalls == wakes + 1);
        }
        const uint64_t start = gNow;
        assert(d.reslotSince(&next) == start);
        assert(d.isValidated(&next) == !uncached);
        for (unsigned tick = 1; tick <= 5; ++tick) {
            assert(d.timer.due == start + tick * 10000000ull);
            gNow = d.timer.due;
            if (path == Park::Recover && tick == 2) gWakeResult = gWakeSetsMmioReady = true;
            poll();
            if (path == Park::Recover && tick == 2) {
                assert(d.latchRequest == &next && !d.pendingQueueKick && gB.presentCalls == 2);
                gB.latched = true;
                gNow += 1000000ull;
                poll();
                break;
            }
            if (tick < 5) {
                if (path == Park::LateValidation && tick == 2) assert(d.validate(&next));
                d.kickSwapQueue();
                assert(d.pendingQueueKick && gCompleted.size() == 1 && d.reslotSince(&next) == start);
                assert(d.isSlotPinned(2) == staged && gB.presentCalls == 1);
            }
        }
        assert(gCompleted.size() == 2 && gCompleted[1] == &next && d.queue.empty());
        if (path == Park::Recover) {
            assert(gCompletedTimes[1] == gNow && d.shownSlot == 2);
        } else {
            assert(gNow == start + Display::kBackendFlipRetryNs && !gCompletedTimes[1]);
            assert(gWakeCalls == wakes + (asleep ? 5u : 4u));
            assert(!d.isSlotPinned(2) && !(gProtectedSlotMask & (1u << 2)));
        }
        assert(!d.pendingQueueKick && !d.transferred && !d.stagedRequest && d.stagedSlot < 0);
        assert(!gQueuedSlotOwner[2] && !d.isValidated(&next) && !d.pmWakeInFlight);
        assert(!d.uncachedParkKey.request && !d.reslotSince(&next));
        d.runProductionFullStop();
        drainHostThreadCalls();
    }
    std::puts("PASS R22-M1 queued and staged successor wake recovery, sleep exit and 50 ms expiry");
}

__attribute__((noinline)) static void testFrameWakeAndStartup() {
    // 32. R20a M1 (Major): Deferred wake on gated kickSwapQueue() / flipStagedNow() MUST preserve
    //     valid frames (NO failUnshownSwap()), then present and latch cleanly once off-gate wake completes!
    if (&sheng_display_standby_wait_awake) {
        // (a) Direct-slot kickSwapQueue()
        Display disp32a;
        resetEnv(disp32a, true, true);
        OriginalLegacySwapRequest r32a; setupSwap(r32a, &gSurf, 321);
        disp32a.queue = {&r32a}; disp32a.validate(&r32a);
        disp32a.displayAwakeConfirmed = false;
        __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        duringWake = [] { __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE); };
        disp32a.loop.runAction([](void *owner, void *rPtr, void *, void *, void *) -> IOReturn {
            auto *d = static_cast<Display *>(owner);
            auto *r = static_cast<OriginalLegacySwapRequest *>(rPtr);
            d->kickSwapQueue();
            // Check deferred state strictly while still holding workLoop gate (before off-gate pmWakeCall commits)!
            assert(gCompleted.empty() && d->pendingQueueKick && d->isValidated(r) && !d->latchRequest);
            return kIOReturnSuccess;
        }, &disp32a, &r32a);
        drainHostThreadCalls();
        duringWake = nullptr;
        // Off-gate pmWakeCall woke hardware and resumed pendingQueueKick -> r32a is now armed for latch!
        assert(disp32a.displayAwakeConfirmed && disp32a.latchRequest == &r32a && !disp32a.pendingQueueKick);
        gB.latched = true; gNow += 1000000ull; disp32a.latchTick();
        assert(gCompleted.size() == 1u && gCompleted[0] == &r32a && gCompletedTimes[0] == gNow);
        disp32a.runProductionFullStop();
        drainHostThreadCalls();

        // (b) Staged ready swap in flipStagedNow()
        Display disp32b;
        resetEnv(disp32b, true, true);
        disp32b.gopDirectPipeline = true;
        OriginalLegacySwapRequest r32b; setupSwap(r32b, &gSurf, 322);
        disp32b.queue = {&r32b}; disp32b.validate(&r32b);
        disp32b.stagedRequest = &r32b; disp32b.stagedSlot = 1; disp32b.stagedStride = 400;
        disp32b.stagedReady = true; disp32b.stagedSubmission = __atomic_load_n(&gScanoutSubmission, __ATOMIC_ACQUIRE);
        disp32b.stagedGeneration = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
        disp32b.fenceBackendGen = disp32b.backendStartedGen;
        disp32b.displayAwakeConfirmed = false;
        __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        duringWake = [] { __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE); };
        disp32b.loop.runAction([](void *owner, void *rPtr, void *, void *, void *) -> IOReturn {
            auto *d = static_cast<Display *>(owner);
            auto *r = static_cast<OriginalLegacySwapRequest *>(rPtr);
            d->flipStagedNow();
            // Check deferred state strictly while still holding workLoop gate (before off-gate pmWakeCall commits)!
            assert(gCompleted.empty() && d->stagedRequest == r && d->pendingQueueKick && !d->latchRequest);
            return kIOReturnSuccess;
        }, &disp32b, &r32b);
        drainHostThreadCalls();
        duringWake = nullptr;
        assert(disp32b.displayAwakeConfirmed && disp32b.latchRequest == &r32b && disp32b.stagedRequest == nullptr);
        gB.latched = true; gNow += 1000000ull; disp32b.latchTick();
        assert(gCompleted.size() == 1u && gCompleted[0] == &r32b && gCompletedTimes[0] == gNow);
        disp32b.runProductionFullStop();
        drainHostThreadCalls();
    }

    // 32c. A permanently failing waiter must release each unsubmitted
    // frame, including an earlier reslot and staged or layer reservations.
    if (&sheng_display_standby_wait_awake) {
        enum class Path { Direct, Staged, Layers, Copy, CopyRetry };
        for (Path path : {Path::Direct, Path::Staged, Path::Layers, Path::Copy, Path::CopyRetry}) {
            Display d;
            Display::MultiLayerState layers{};
            const bool copy = path == Path::Copy || path == Path::CopyRetry;
            resetEnv(d, !copy);
            if (copy) {
                initCopyOnly(d);
                d.latchTimer = nullptr;
                d.wakeTimer = &d.copyWakeTimer;
            }
            OriginalLegacySwapRequest r;
            setupSwap(r, &gSurf, 323);
            d.queue = {&r};
            if (path == Path::Layers) {
                d.ml = &layers;
                layers.plans[0].valid = true;
                layers.plans[0].request = &r;
                layers.plans[0].planId = 1;
                layers.reservedSlotMask = 3;
                layers.reservedBackendGen = d.backendStartedGen;
            } else {
                assert(d.validate(&r));
            }
            if (path == Path::Staged) {
                d.gopDirectPipeline = d.stagedReady = d.transferred = true;
                d.stagedRequest = &r;
                d.stagedSlot = 1;
                d.stagedStride = 400;
                d.stagedGeneration = d.backendStartedGen;
                d.publishProtectedScanoutState();
                assert(d.isSlotPinned(1));
            }
            const auto original = gNow - (path == Path::CopyRetry ? 20000000ull : 0ull);
            if (path == Path::CopyRetry) d.reslotSince(&r, original);
            d.displayAwakeConfirmed = false;
            __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
            gWakeResult = false;
            d.loop.runAction([&](void *, void *, void *, void *, void *) -> IOReturn {
                if (path == Path::Staged) d.flipStagedNow();
                else if (path == Path::Layers) assert(!d.wakeForLayerSubmission(&r));
                else d.kickSwapQueue();
                assert(d.pendingQueueKick && d.reslotSince(&r) == original);
                assert(!layers.reservedSlotMask && !layers.reservedBackendGen && !gBootWriter);
                return kIOReturnSuccess;
            }, &d);
            drainHostThreadCalls();
            assert(gWakeCalls == 1u && gCompleted.empty());
            for (unsigned tick = 0; tick < 6 && gCompleted.empty(); ++tick) {
                Timer *timer = d.latchTimer ? d.latchTimer : d.wakeTimer;
                assert(timer->due > gNow && timer->due <= original + Display::kBackendFlipRetryNs);
                gNow = timer->due;
                d.loop.runAction([&](void *, void *, void *, void *, void *) -> IOReturn {
                    if (d.latchTimer) d.latchTick();
                    else Display::wakeFired(&d, timer);
                    return kIOReturnSuccess;
                }, &d);
                drainHostThreadCalls();
            }
            assert(gWakeCalls >= 2u && gWakeCalls <= 5u && !d.pmWakeInFlight);
            assert(gCompleted.size() == 1u && gCompleted[0] == &r && !gCompletedTimes[0]);
            assert(!d.pendingQueueKick && !d.transferred && !d.stagedRequest && d.stagedSlot < 0);
            assert(!d.isSlotPinned(1) && !d.isValidated(&r) && !d.latchRequest && !gCopyCalls);
            d.runProductionFullStop();
            drainHostThreadCalls();
        }
    }

    // 33. R20a M2 (Major): On notify-only builds, PM-off -> PM-on during sleep -> startDirect()
    //     MUST preserve notifyOnlyWakePending (NOT set standbyRequested = true!), arm recovery timer,
    //     and re-issue notify(false) + clear gPhysicalStandbyOff + activate backend when sleep clears!
    if (!&sheng_display_standby_mmio_ready && !&sheng_display_standby_wait_awake) {
        Display disp33;
        resetEnv(disp33, true, false);
        assert(disp33.setPowerState(0, nullptr) == kIOReturnSuccess);
        __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
        assert(disp33.setPowerState(1, nullptr) == kIOReturnSuccess);
        { BackendGuard g(gBlankIntentLock); assert(gPhysicalStandbyOff && disp33.notifyOnlyWakePending); }
        // Run real startDirect() while still asleep (and also verify startDirectInitLocked after sleep clears):
        disp33.directOn = false; disp33.mdp = nullptr; disp33.mdpMap = nullptr;
        disp33.directPages = nullptr; disp33.directPagesCap = 0; disp33.latchTimer = nullptr;
        disp33.timer.arms = 0;
        regsMap.va = reinterpret_cast<uint8_t *>(disp33.regs);
        Timer::next = &disp33.timer;
        const unsigned savedScan33 = gBootDpuScanout;
        gBootDpuScanout = 2;
        disp33.startDirect();
        Timer::next = nullptr;
        gBootDpuScanout = savedScan33;
        assert(!disp33.standbyRequested && disp33.notifyOnlyWakePending && disp33.backendStartDeferred && disp33.timer.arms >= 1u);
        // Now clear sleep and also test startDirectInitLocked() directly with physOff && wakeRetry:
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        disp33.runProductionStartDirectInit();
        assert(!disp33.standbyRequested && disp33.notifyOnlyWakePending && disp33.backendStartDeferred);
        const unsigned offBefore33 = __atomic_load_n(&gStandbyOffCalls, __ATOMIC_ACQUIRE);
        disp33.latchTick();
        drainHostThreadCalls();
        { BackendGuard g(gBlankIntentLock); assert(!gPhysicalStandbyOff && !disp33.notifyOnlyWakePending); }
        assert(__atomic_load_n(&gStandbyOffCalls, __ATOMIC_ACQUIRE) == offBefore33 + 1u);
        assert(disp33.displayAwakeConfirmed && disp33.backendActive && !disp33.backendStartDeferred);
        disp33.runProductionFullStop();
        drainHostThreadCalls();
        disp33.mdp = disp33.regs; disp33.latchTimer = &disp33.timer;
    }

    // 33b. Copy-only startup must arm its newly installed timer without
    // a queue head. PM-on arrives before either timer exists.
    if (!&sheng_display_standby_mmio_ready && !&sheng_display_standby_wait_awake) {
        const auto oldScan = gBootDpuScanout, oldPm = gBootOfflinePm;
        gBootDpuScanout = 0;
        gBootOfflinePm = 1;
        Display d;
        IOService provider;
        Timer fence, vsync, wake;
        Timer::nextQueue = {&fence, &vsync, &wake};
        d.primary = d.logicalPM = d.directOn = d.producerReady = false;
        d.fenceTimer = d.latchTimer = d.wakeTimer = nullptr;
        d.mockBootMap = &gBootMem.mapObj;
        d.afterPmPublication = [&] {
            assert(!d.latchTimer && !d.wakeTimer && !d.pendingSwapRequest());
            assert(d.setPowerState(0, nullptr) == kIOReturnSuccess);
            __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
            assert(d.setPowerState(1, nullptr) == kIOReturnSuccess && d.notifyOnlyWakePending);
        };
        assert(d.start(&provider));
        assert(d.wakeTimer == &wake && !d.latchTimer && !d.directOn && !d.pendingQueueKick);
        assert(wake.arms == 1 && wake.due > gNow && d.loop.hasSource(&wake));
        const auto before = gStandbyOffCalls;
        gNow = wake.due;
        __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
        d.loop.runAction([&](void *, void *, void *, void *, void *) -> IOReturn {
            Display::wakeFired(&d, &wake);
            return kIOReturnSuccess;
        }, &d);
        assert(!d.notifyOnlyWakePending && !gPhysicalStandbyOff && d.displayAwakeConfirmed);
        assert(gStandbyOffCalls == before + 1 && !d.pendingSwapRequest());
        d.runProductionFullStop(&provider);
        assert(Timer::nextQueue.empty());
        gBootDpuScanout = oldScan;
        gBootOfflinePm = oldPm;
    }

    // 34. Race actual legacy validation against publication after PMinit.
    // Stop startup at registerPowerDriver so later stages cannot mask a race.
    {
        const auto oldScan = gBootDpuScanout, oldPm = gBootOfflinePm;
        gBootDpuScanout = 0;
        gBootOfflinePm = 1;
        Display d;
        IOService provider;
        Timer fence, vsync, wake;
        Timer::nextQueue = {&fence, &vsync, &wake};
        d.primary = d.logicalPM = d.directOn = d.producerReady = false;
        d.fenceTimer = d.latchTimer = d.wakeTimer = nullptr;
        d.mockBootMap = &gBootMem.mapObj;
        OriginalLegacySwapRequest r;
        setupSwap(r, &gSurf);
        const uint32_t dims[] = {100, 50}, updated = 1;
        memcpy(r.raw + kRequestDims, dims, sizeof(dims));
        memcpy(r.raw + kRequestMasks, &updated, sizeof(updated));
        Rendezvous publication;
        std::atomic<bool> inInit{false}, validated{false};
        d.onPMInit = [&] {
            inInit.store(true, std::memory_order_release);
            publication.meet();
        };
        beforeValidationRead = [&] { publication.meet(); };
        d.afterPmPublication = [&] {
            while (!validated.load(std::memory_order_acquire)) std::this_thread::yield();
        };
        std::thread starting([&] { assert(d.start(&provider)); });
        while (!inInit.load(std::memory_order_acquire)) std::this_thread::yield();
        assert(!d.logicalPmReady() && d.lifecycleState == Display::kLifeStarting);
        const bool won = d.validateSwap(&r);
        assert(!won || (d.logicalPmReady() && d.primary && d.bootMapping && d.isValidated(&r)));
        validated.store(true, std::memory_order_release);
        starting.join();
        beforeValidationRead = nullptr;
        assert(d.logicalPmReady() && d.pmInitCalls == 1 && !d.validationInFlight);
        assert(d.validateSwap(&r) && d.isValidated(&r));
        d.runProductionFullStop(&provider);
        assert(!d.logicalPmReady() && Timer::nextQueue.empty());
        gBootDpuScanout = oldScan;
        gBootOfflinePm = oldPm;
    }

    drainHostThreadCalls();
    std::puts("PASS R16a through R21a regressions (PM, wake, frame deadlines and lock order)");
}

static void testDisplayMmioGuard() {
    constexpr size_t kTrapBytes = 0x20000u;
    void *trapRaw = mmap(nullptr, kTrapBytes, PROT_NONE, MAP_PRIVATE | MAP_ANON, -1, 0);
    assert(trapRaw != MAP_FAILED);
    auto *trapMdp = reinterpret_cast<volatile uint32_t *>(trapRaw);

    auto assertBalancedMmio = []() {
        assert(__atomic_load_n(&gMmioActiveUsers, __ATOMIC_SEQ_CST) == 0);
        assert(__atomic_load_n(&gMmioUnderflow, __ATOMIC_ACQUIRE) == 0u);
        assert(__atomic_load_n(&gMmioEnterSucceeded, __ATOMIC_ACQUIRE) ==
               __atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE));
    };

    // 1. DisplayMmioGuard RAII semantics across all 3 linkage modes:
    //    (a) mmio_enter/mmio_exit + clocks_gated linked,
    //    (b) clocks_gated-only fallback (mmio_enter unlinked),
    //    (c) fully absent (all 3 unlinked -> unconditional pass-through).
    {
        Display d;
        resetEnv(d, false, false);
        if (&sheng_display_standby_mmio_enter && &sheng_display_standby_mmio_exit) {
            {
                DisplayMmioGuard g;
                assert(g.entered());
                assert(__atomic_load_n(&gMmioActiveUsers, __ATOMIC_SEQ_CST) == 1);
                g.release();
                assert(!g.entered() && __atomic_load_n(&gMmioActiveUsers, __ATOMIC_SEQ_CST) == 0);
                // Second release + destructor must be idempotent (zero double-exit).
                g.release();
            }
            assertBalancedMmio();
            assert(__atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE) == 1u);
            assert(__atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE) == 1u);

            // Denied by mmio_enter returning false: zero exit calls!
            __atomic_store_n(&gTestMmioEnterAllow, 0u, __ATOMIC_RELEASE);
            {
                DisplayMmioGuard g;
                assert(!g.entered());
                assert(__atomic_load_n(&gMmioActiveUsers, __ATOMIC_SEQ_CST) == 0);
            }
            assertBalancedMmio();
            assert(__atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE) == 2u);
            assert(__atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE) == 1u);
            __atomic_store_n(&gTestMmioEnterAllow, 1u, __ATOMIC_RELEASE);

            // Denied by clocks_gated == true: zero exit calls!
            __atomic_store_n(&gTestClocksGated, 1u, __ATOMIC_SEQ_CST);
            {
                DisplayMmioGuard g;
                assert(!g.entered());
                assert(__atomic_load_n(&gMmioActiveUsers, __ATOMIC_SEQ_CST) == 0);
            }
            assertBalancedMmio();
            assert(__atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE) == 1u);
            __atomic_store_n(&gTestClocksGated, 0u, __ATOMIC_SEQ_CST);

            // m3: Deterministic immediate post-entry release when clocks_gated flips true right after
            // mmio_enter() succeeds -> entered() == false, 1 enter, 1 ok, 1 exit, 0 active users,
            // and destructor does NOT double-exit!
            {
                const uint32_t e0 = __atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE);
                const uint32_t ok0 = __atomic_load_n(&gMmioEnterSucceeded, __ATOMIC_ACQUIRE);
                const uint32_t ex0 = __atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE);
                __atomic_store_n(&gTestMmioRaceGateOnEnter, 1u, __ATOMIC_RELEASE);
                {
                    DisplayMmioGuard g;
                    assert(!g.entered());
                    assert(__atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE) == e0 + 1u);
                    assert(__atomic_load_n(&gMmioEnterSucceeded, __ATOMIC_ACQUIRE) == ok0 + 1u);
                    assert(__atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE) == ex0 + 1u);
                    assert(__atomic_load_n(&gMmioActiveUsers, __ATOMIC_SEQ_CST) == 0);
                }
                assert(__atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE) == ex0 + 1u);
                assertBalancedMmio();
                __atomic_store_n(&gTestClocksGated, 0u, __ATOMIC_SEQ_CST);
            }
        } else if (&sheng_display_standby_clocks_gated) {
            // clocks_gated-only fallback when mmio_enter is unlinked.
            __atomic_store_n(&gTestClocksGated, 0u, __ATOMIC_SEQ_CST);
            {
                DisplayMmioGuard g;
                assert(g.entered());
            }
            __atomic_store_n(&gTestClocksGated, 1u, __ATOMIC_SEQ_CST);
            {
                DisplayMmioGuard g;
                assert(!g.entered());
            }
            // Prove PROT_NONE mdp is never touched in clocks_gated-only fallback!
            d.mdp = trapMdp;
            assert(d.linearCtlFlushPending());
            d.mdp = d.regs;
            __atomic_store_n(&gTestClocksGated, 0u, __ATOMIC_SEQ_CST);
        } else {
            // Fully absent fallback: unconditional pass-through.
            DisplayMmioGuard g;
            assert(g.entered());
        }
    }

    // 2. clocks_gated() == true rejects displayMmioReady(), displayMmioReadyGlobal(),
    //    displayMmioReadyForActiveOp(), waitDisplayAwake() fast path, and drainPendingBackendStops().
    if (&sheng_display_standby_clocks_gated) {
        Display d;
        resetEnv(d, true, true);
        d.displayAwakeConfirmed = true;
        assert(d.displayMmioReady());
        assert(d.displayMmioReadyForActiveOp());
        if (&sheng_display_standby_mmio_ready) assert(displayMmioReadyGlobal());

        __atomic_store_n(&gTestClocksGated, 1u, __ATOMIC_SEQ_CST);
        assert(!d.displayMmioReady() && !d.displayAwakeConfirmed);
        assert(!d.displayMmioReadyForActiveOp());
        assert(!displayMmioReadyGlobal());
        // Even during sleepReplaceActive, clocks_gated() == true blocks displayMmioReadyForActiveOp().
        if (&sheng_display_standby_sleep_replace_gen) {
            __atomic_store_n(&gSleepReplaceGen, 77u, __ATOMIC_RELEASE);
            d.sleepReplaceActive = true;
            d.activeSleepReplaceGen = 77u;
            assert(!d.sleepReplaceAuthorized(77u));
            assert(!d.displayMmioReadyForActiveOp());
            __atomic_store_n(&gTestClocksGated, 0u, __ATOMIC_SEQ_CST);
            assert(d.sleepReplaceAuthorized(77u));
            assert(d.displayMmioReadyForActiveOp());
            d.sleepReplaceActive = false;
            d.activeSleepReplaceGen = 0u;
            __atomic_store_n(&gSleepReplaceGen, 0u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestClocksGated, 1u, __ATOMIC_SEQ_CST);
        }
        // m1: Gated-wake regression (no circular dependency: wake runs while clocks_gated == true!).
        //     (a) Direct waitDisplayAwake() with stale displayAwakeConfirmed=true and clocks_gated=1:
        //         - If waiter does NOT ungate clocks, waitDisplayAwake() runs waiter once and returns Failed.
        //         - When waiter ungates clocks (duringWake clears gTestClocksGated & restores readiness),
        //           waiter runs exactly once off-gate and returns WakeStatus::Ready!
        static Display *gWakeDisp = nullptr;
        static unsigned gWakeOffGateSeen = 0u;
        gWakeDisp = &d;
        gWakeOffGateSeen = 0u;
        if (&sheng_display_standby_wait_awake) {
            d.displayAwakeConfirmed = true;
            gWakeResult = true;
            const unsigned w0 = gWakeCalls;
            assert(d.waitDisplayAwake() == Display::WakeStatus::Failed && !d.displayAwakeConfirmed);
            assert(gWakeCalls == w0 + 1u);

            d.displayAwakeConfirmed = true;
            if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
            duringWake = []() {
                assert(!gWakeDisp->loop.inGate());
                ++gWakeOffGateSeen;
                __atomic_store_n(&gTestClocksGated, 0u, __ATOMIC_SEQ_CST);
                __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            };
            assert(d.waitDisplayAwake() == Display::WakeStatus::Ready && d.displayAwakeConfirmed && d.displayMmioReady());
            assert(gWakeCalls == w0 + 2u && gWakeOffGateSeen == 1u);

            // (b) PM-off -> clocks gated -> PM-on recovery (with off-gate assertion).
            assert(d.setPowerState(0, nullptr) == kIOReturnSuccess);
            drainHostThreadCalls();
            __atomic_store_n(&gTestClocksGated, 1u, __ATOMIC_SEQ_CST);
            if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
            assert(!d.displayMmioReady());
            const unsigned wPm = gWakeCalls;
            const unsigned offGatePm0 = gWakeOffGateSeen;
            static unsigned gPmNotifyFalseSeen = 0u;
            gPmNotifyFalseSeen = 0u;
            onStandbyNotify = [](bool wantOff) {
                if (!wantOff) {
                    ++gPmNotifyFalseSeen;
                    // On probe builds, notify(false) precedes readiness check even while clocks are still gated.
                    if (&sheng_display_standby_mmio_ready) {
                        __atomic_store_n(&gTestClocksGated, 0u, __ATOMIC_SEQ_CST);
                        __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
                    }
                }
            };
            if (!&sheng_display_standby_mmio_ready) {
                duringWake = []() {
                    assert(!gWakeDisp->loop.inGate());
                    ++gWakeOffGateSeen;
                    __atomic_store_n(&gTestClocksGated, 0u, __ATOMIC_SEQ_CST);
                    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
                };
            }
            assert(d.setPowerState(1, nullptr) == kIOReturnSuccess);
            drainHostThreadCalls();
            assert(gPmNotifyFalseSeen == 1u);
            if (!&sheng_display_standby_mmio_ready) {
                assert(gWakeCalls == wPm + 1u && gWakeOffGateSeen == offGatePm0 + 1u);
            }
            assert(d.displayAwakeConfirmed && d.displayMmioReady());

            // (c) System-sleep + clocks gated -> 0 wake calls while sleeping -> wake exit runs waiter once off-gate!
            __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
            __atomic_store_n(&gTestClocksGated, 1u, __ATOMIC_SEQ_CST);
            if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
            const unsigned wSlp = gWakeCalls;
            assert(!d.displayMmioReady() && d.waitDisplayAwake() == Display::WakeStatus::Failed);
            assert(gWakeCalls == wSlp);
            __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
            const unsigned offGateSlp0 = gWakeOffGateSeen;
            duringWake = []() {
                assert(!gWakeDisp->loop.inGate());
                ++gWakeOffGateSeen;
                __atomic_store_n(&gTestClocksGated, 0u, __ATOMIC_SEQ_CST);
                __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
            };
            assert(d.waitDisplayAwake() == Display::WakeStatus::Ready && d.displayAwakeConfirmed && d.displayMmioReady());
            assert(gWakeCalls == wSlp + 1u && gWakeOffGateSeen == offGateSlp0 + 1u);
            __atomic_store_n(&gTestClocksGated, 1u, __ATOMIC_SEQ_CST);
        }
        gWakeDisp = nullptr;

        // drainPendingBackendStops() must NOT call ops->stop() while clocks_gated() == true.
        const unsigned stopsBefore = gB.stopCalls;
        assert(enqueuePendingBackendStop(&gOps, d.backendStartedGen, d.backendActivationSeq, d.displayId) ==
               EnqueueStopStatus::Enqueued);
        assert(drainPendingBackendStops(true) == DrainStopStatus::NotReady);
        assert(gB.stopCalls == stopsBefore);
        __atomic_store_n(&gTestClocksGated, 0u, __ATOMIC_SEQ_CST);
        assert(drainPendingBackendStops(true) == DrainStopStatus::Ok);
        assert(gB.stopCalls == stopsBefore + 1u);
    }

    // 3. Exhaustive site-by-site verification of ALL 7 raw mdp[] sites using PROT_NONE trap
    //    when mmio_enter() returns false (and balanced enter/exit when allowed).
    if (&sheng_display_standby_mmio_enter && &sheng_display_standby_mmio_exit) {
        // Site 1: scanReach()
        {
            Display d;
            resetEnv(d, false, false);
            d.directBoot = false;
            d.shownSlot = 0;
            d.directSlots[0].iova = 0x10000000u;
            d.directSlots[1].iova = 0x20000000u;
            d.regs[(Display::kVig[0] + 0x14) / 4] = 0x20000000u;
            const uint32_t e0 = __atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE);
            assert(d.scanReach(1) != nullptr); // VIG0 active IOVA matches slot 1
            assert(__atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE) == e0 + 1u);
            assertBalancedMmio();

            // Denied -> ZERO mdp[] read (PROT_NONE!), slot 1 skipped, slot 0 software protection preserved!
            d.mdp = trapMdp;
            __atomic_store_n(&gTestMmioEnterAllow, 0u, __ATOMIC_RELEASE);
            assert(d.scanReach(1) == nullptr);
            assert(d.scanReach(0) != nullptr); // shownSlot protection still holds!
            assertBalancedMmio();
            __atomic_store_n(&gTestMmioEnterAllow, 1u, __ATOMIC_RELEASE);
            d.mdp = d.regs;
        }

        // Site 2: linearCtlFlushPending direct + runBootBlackReplace pre-sleep & post-submit race
        {
            Display d;
            resetEnv(d, false, false);
            d.regs[Display::kCtlFlush / 4] = 0u;
            assert(!d.linearCtlFlushPending());
            assertBalancedMmio();
            d.regs[Display::kCtlFlush / 4] = 0x3u;
            assert(d.linearCtlFlushPending());
            assertBalancedMmio();
            // Denied on PROT_NONE mdp -> conservatively returns true (needsConfirm = true), zero touch!
            d.mdp = trapMdp;
            __atomic_store_n(&gTestMmioEnterAllow, 0u, __ATOMIC_RELEASE);
            assert(d.linearCtlFlushPending());
            assertBalancedMmio();
            __atomic_store_n(&gTestMmioEnterAllow, 1u, __ATOMIC_RELEASE);
            d.mdp = d.regs;

            // runBootBlackReplace() pre-sleep rejected immediately on clocks_gated == 1 without touching trapMdp!
            if (&sheng_display_standby_sleep_replace_gen) {
                d.directOn = true;
                d.directBoot = false;
                d.shownSlot = 0;
                d.directSlots[0].memory = &gMem;
                d.directSlots[0].physical = d.directSlots[0].anchorPhysical = 0x51000000ull;
                d.directSlots[0].iova = 0x10000000u;
                d.mdp = trapMdp;
                __atomic_store_n(&gSleepReplaceGen, 88u, __ATOMIC_RELEASE);
                __atomic_store_n(&gTestClocksGated, 1u, __ATOMIC_SEQ_CST);
                assert(!d.prepareSleepReplace(88u));
                assertBalancedMmio();
                __atomic_store_n(&gTestClocksGated, 0u, __ATOMIC_SEQ_CST);

                // m2: runBootBlackReplace() post-submit race: hook first successful MMIO exit to clear
                // CTL_FLUSH=0 AND point mdp=trapMdp (PROT_NONE) AND deny second entry -> linearCtlFlushPending()
                // must NOT touch trapMdp and must return true (needsConfirm=true) instead of mistaking 0 for latch!
                static Display *gRaceDisp = nullptr;
                static volatile uint32_t *gRaceTrapMdp = nullptr;
                gRaceDisp = &d;
                gRaceTrapMdp = trapMdp;
                d.mdp = d.regs;
                d.regs[Display::kCtlFlush / 4] = 0u;
                d.publishProtectedScanoutState();
                assert(native_dpu_scanout_busy(d.directSlots[0].physical));
                const uint32_t repE0 = __atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE);
                const uint32_t repOk0 = __atomic_load_n(&gMmioEnterSucceeded, __ATOMIC_ACQUIRE);
                const uint32_t repEx0 = __atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE);
                __atomic_store_n(&gTestMmioEnterAllow, 1u, __ATOMIC_RELEASE);
                __atomic_store_n(&onMmioExit, +[]() {
                    gRaceDisp->regs[Display::kCtlFlush / 4] = 0u;
                    gRaceDisp->mdp = gRaceTrapMdp;
                    __atomic_store_n(&gTestMmioEnterAllow, 0u, __ATOMIC_RELEASE);
                }, __ATOMIC_RELEASE);
                assert(!d.prepareSleepReplace(88u));
                // Enter #1 (programLinear ok+exit), Enter #2 (linearCtlFlushPending denied),
                // Enter #3 (pollBootConfirmOnce denied -> term=true).
                assert(__atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE) == repE0 + 3u);
                assert(__atomic_load_n(&gMmioEnterSucceeded, __ATOMIC_ACQUIRE) == repOk0 + 1u);
                assert(__atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE) == repEx0 + 1u);
                assert(!d.directBoot && d.backendBootConfirmPending && d.shownSlot == 0);
                assert(native_dpu_scanout_busy(d.directSlots[0].physical));
                assertBalancedMmio();
                // Restore MMIO -> eventual confirmation completes and releases slot 0!
                __atomic_store_n(&gTestMmioEnterAllow, 1u, __ATOMIC_RELEASE);
                d.mdp = d.regs;
                bool repTerm = false;
                assert(d.pollBootConfirmOnce(repTerm));
                assert(d.directBoot && !d.backendBootConfirmPending && !native_dpu_scanout_busy(d.directSlots[0].physical));
                assertBalancedMmio();
                gRaceDisp = nullptr;
                gRaceTrapMdp = nullptr;
                __atomic_store_n(&gSleepReplaceGen, 0u, __ATOMIC_RELEASE);
            }
        }

        // Site 3: programLinear() + flip(), PLUS M1 submission deadline enforcement!
        {
            Display d;
            resetEnv(d, false, false);
            d.directSlots[1].memory = &gMem;
            d.directSlots[1].physical = d.directSlots[1].anchorPhysical = 0x52000000ull;
            d.directSlots[1].iova = 0x20000000u;
            const uint64_t sub0 = __atomic_load_n(&gScanoutSubmission, __ATOMIC_ACQUIRE);

            // Denied on PROT_NONE mdp -> FlipOutcome::Unsubmitted, ZERO mdp[] write, gScanoutSubmission unchanged!
            d.mdp = trapMdp;
            __atomic_store_n(&gTestMmioEnterAllow, 0u, __ATOMIC_RELEASE);
            assert(d.flip(0x20000000u, 400u, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) ==
                   Display::FlipOutcome::Unsubmitted);
            assert(__atomic_load_n(&gScanoutSubmission, __ATOMIC_ACQUIRE) == sub0);
            assert(!__atomic_load_n(&gPendingSubmitSlotMask, __ATOMIC_ACQUIRE));
            assertBalancedMmio();

            // M1-a: Time advances across the 50 ms deadline DURING displayMmioReadyForActiveOp() ->
            //       0 mmio_enter calls, 0 mdp[] writes (PROT_NONE!), unchanged gScanoutSubmission,
            //       cleared scanout reservation, FlipOutcome::Busy!
            __atomic_store_n(&gTestMmioEnterAllow, 1u, __ATOMIC_RELEASE);
            OriginalLegacySwapRequest rDead;
            setupSwap(rDead, &gSurf, 992);
            d.fenceBackendGen = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
            d.backendFlipDeferred = true;
            d.backendFlipRequest = &rDead;
            d.backendFlipSince = gNow;
            gNow += 49500000ull; // 49.5 ms elapsed (0.5 ms left)
            const uint32_t m1aE0 = __atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE);
            // Direct programLinear() check: advance happens inside programLinear()'s own displayMmioReadyForActiveOp().
            {
                const ActiveDpuBackend b = loadActiveDpuBackend();
                uint64_t subOut = 0;
                bool mmioBlocked = true;
                __atomic_store_n(&gTestClocksGatedAdvanceNs, 1000000ull, __ATOMIC_RELEASE); // +1 ms during readiness check
                assert(!d.programLinear(b, 0x20000000u, 400u, subOut, &rDead, Display::BootCaller::None, 0ull, 0ull, &mmioBlocked));
                assert(!mmioBlocked);
                assert(__atomic_load_n(&gTestClocksGatedAdvanceNs, __ATOMIC_ACQUIRE) == 0ull);
                assert(__atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE) == m1aE0);
                assert(__atomic_load_n(&gScanoutSubmission, __ATOMIC_ACQUIRE) == sub0);
            }
            // End-to-end flip() check: reservation rolled back, FlipOutcome::Busy, 0 mmio_enter calls, 0 writes!
            d.backendFlipSince = gNow;
            gNow += 49500000ull; // 49.5 ms elapsed (0.5 ms left)
            __atomic_store_n(&gTestClocksGatedAdvanceNs, 1000000ull, __ATOMIC_RELEASE);
            assert(d.flip(0x20000000u, 400u, &d.directSlots[1], &rDead, Display::BootCaller::None, 0ull, 0ull) ==
                   Display::FlipOutcome::Busy);
            assert(__atomic_load_n(&gTestClocksGatedAdvanceNs, __ATOMIC_ACQUIRE) == 0ull);
            assert(__atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE) == m1aE0);
            assert(__atomic_load_n(&gScanoutSubmission, __ATOMIC_ACQUIRE) == sub0);
            assert(!__atomic_load_n(&gPendingSubmitSlotMask, __ATOMIC_ACQUIRE));
            assert(d.regs[Display::kCtlFlush / 4] == 0u && d.regs[(Display::kVig[0] + 0x14) / 4] == 0u);
            assertBalancedMmio();
            d.backendFlipDeferred = false;
            d.backendFlipRequest = nullptr;

            // M1-b: Time advances across absDeadline DURING DisplayMmioGuard admission ->
            //       lock-free post-admission deadline check aborts BEFORE gScanoutSubmission increment
            //       or PROT_NONE mdp[] write, releasing mmio_exit cleanly!
            const uint64_t absLim = gNow + 500000ull; // 0.5 ms left
            const uint32_t m1bE0 = __atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE);
            const uint32_t m1bEx0 = __atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE);
            __atomic_store_n(&gTestMmioEnterAdvanceNs, 1000000ull, __ATOMIC_RELEASE); // +1 ms during mmio_enter
            assert(d.flip(0x20000000u, 400u, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull, absLim) ==
                   Display::FlipOutcome::Busy);
            assert(__atomic_load_n(&gTestMmioEnterAdvanceNs, __ATOMIC_ACQUIRE) == 0ull);
            assert(__atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE) == m1bE0 + 1u);
            assert(__atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE) == m1bEx0 + 1u);
            assert(__atomic_load_n(&gScanoutSubmission, __ATOMIC_ACQUIRE) == sub0);
            assert(!__atomic_load_n(&gPendingSubmitSlotMask, __ATOMIC_ACQUIRE));
            assertBalancedMmio();

            // Allowed on valid regs -> FlipOutcome::Submitted, writes VIG+CTL, increments gScanoutSubmission, balanced!
            d.mdp = d.regs;
            assert(d.flip(0x20000000u, 400u, &d.directSlots[1], nullptr, Display::BootCaller::None, 0ull, 0ull) ==
                   Display::FlipOutcome::Submitted);
            assert(__atomic_load_n(&gScanoutSubmission, __ATOMIC_ACQUIRE) == sub0 + 1u);
            assert(d.regs[Display::kCtlFlush / 4] == 0x3u);
            assert(d.regs[(Display::kVig[0] + 0x14) / 4] == 0x20000000u);
            assertBalancedMmio();
        }

        // Site 4: pollBootConfirmOnce() (linear boot confirmation)
        {
            Display d;
            resetEnv(d, false, false);
            d.directBoot = false;
            d.shownSlot = 0;
            d.directSlots[0].memory = &gMem;
            d.directSlots[0].physical = d.directSlots[0].anchorPhysical = 0x53000000ull;
            assert(d.directToBoot(nullptr, Display::BootCaller::Blank, 0ull) == Display::BootTransition::Deferred);
            assert(d.backendBootConfirmPending && !d.bootConfirmUsedBackend && !d.directBoot);
            assertBalancedMmio();

            // Denied on PROT_NONE mdp -> suspends cleanly, zero touch, does NOT confirm boot!
            d.mdp = trapMdp;
            __atomic_store_n(&gTestMmioEnterAllow, 0u, __ATOMIC_RELEASE);
            bool term = false;
            assert(!d.pollBootConfirmOnce(term));
            assert(term && d.backendConfirmSuspended && d.backendBootConfirmPending && !d.directBoot);
            assertBalancedMmio();

            // Allowed on valid regs with CTL_FLUSH == 0 -> confirms boot cleanly!
            __atomic_store_n(&gTestMmioEnterAllow, 1u, __ATOMIC_RELEASE);
            d.mdp = d.regs;
            d.regs[Display::kCtlFlush / 4] = 0u;
            term = false;
            assert(d.pollBootConfirmOnce(term));
            assert(d.directBoot && !d.backendBootConfirmPending && !d.backendConfirmSuspended);
            assertBalancedMmio();
        }

        // Site 5 & Site 7 (m2): directToBoot() and retryDeferredBackendFlip() post-submit denial races!
        // Hook first successful MMIO exit (end of programLinear) to clear CTL_FLUSH=0 AND point mdp=trapMdp
        // AND deny second entry -> proves linearCtlFlushPending() neither reads trapMdp nor mistakes 0 for latch!
        {
            static Display *gPostDisp = nullptr;
            static volatile uint32_t *gPostTrap = nullptr;
            gPostTrap = trapMdp;

            // Site 7: directToBoot() -> Deferred with slot 0 still pinned, then eventual confirmation!
            Display d;
            resetEnv(d, false, false);
            d.directBoot = false;
            d.shownSlot = 0;
            d.directSlots[0].memory = &gMem;
            d.directSlots[0].physical = d.directSlots[0].anchorPhysical = 0x54000000ull;
            d.publishProtectedScanoutState();
            assert(native_dpu_scanout_busy(d.directSlots[0].physical));
            gPostDisp = &d;
            const uint32_t e0 = __atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE);
            const uint32_t ok0 = __atomic_load_n(&gMmioEnterSucceeded, __ATOMIC_ACQUIRE);
            const uint32_t ex0 = __atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE);
            __atomic_store_n(&gTestMmioEnterAllow, 1u, __ATOMIC_RELEASE);
            __atomic_store_n(&onMmioExit, +[]() {
                gPostDisp->regs[Display::kCtlFlush / 4] = 0u;
                gPostDisp->mdp = gPostTrap;
                __atomic_store_n(&gTestMmioEnterAllow, 0u, __ATOMIC_RELEASE);
            }, __ATOMIC_RELEASE);
            const auto bt = d.directToBoot(nullptr, Display::BootCaller::Blank, 0ull);
            assert(bt == Display::BootTransition::Deferred);
            assert(__atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE) == e0 + 2u);
            assert(__atomic_load_n(&gMmioEnterSucceeded, __ATOMIC_ACQUIRE) == ok0 + 1u);
            assert(__atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE) == ex0 + 1u);
            assert(d.backendBootConfirmPending && !d.directBoot && d.shownSlot == 0);
            assert(native_dpu_scanout_busy(d.directSlots[0].physical));
            assertBalancedMmio();
            // Eventual confirmation succeeds once MMIO reopens (CTL_FLUSH already 0):
            __atomic_store_n(&gTestMmioEnterAllow, 1u, __ATOMIC_RELEASE);
            d.mdp = d.regs;
            bool term7 = false;
            assert(d.pollBootConfirmOnce(term7));
            assert(d.directBoot && !d.backendBootConfirmPending && !native_dpu_scanout_busy(d.directSlots[0].physical));
            assert(__atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE) == e0 + 3u);
            assert(__atomic_load_n(&gMmioEnterSucceeded, __ATOMIC_ACQUIRE) == ok0 + 2u);
            assert(__atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE) == ex0 + 2u);
            assertBalancedMmio();

            // Site 5: retryDeferredBackendFlip() -> enters confirmation, then 500 ms timeout keeps slot 0 protected!
            resetEnv(d, false, false);
            d.directBoot = false;
            d.shownSlot = 0;
            d.directSlots[0].memory = &gMem;
            d.directSlots[0].physical = d.directSlots[0].anchorPhysical = 0x55000000ull;
            d.publishProtectedScanoutState();
            assert(native_dpu_scanout_busy(d.directSlots[0].physical));
            d.backendFlipDeferred = true;
            d.backendFlipBoot = true;
            d.backendFlipBootCaller = Display::BootCaller::Blank;
            d.backendFlipSince = gNow;
            gPostDisp = &d;
            const uint32_t e5 = __atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE);
            const uint32_t ok5 = __atomic_load_n(&gMmioEnterSucceeded, __ATOMIC_ACQUIRE);
            const uint32_t ex5 = __atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE);
            __atomic_store_n(&gTestMmioEnterAllow, 1u, __ATOMIC_RELEASE);
            __atomic_store_n(&onMmioExit, +[]() {
                gPostDisp->regs[Display::kCtlFlush / 4] = 0u;
                gPostDisp->mdp = gPostTrap;
                __atomic_store_n(&gTestMmioEnterAllow, 0u, __ATOMIC_RELEASE);
            }, __ATOMIC_RELEASE);
            assert(d.retryDeferredBackendFlip());
            assert(__atomic_load_n(&gMmioEnterCalls, __ATOMIC_ACQUIRE) == e5 + 2u);
            assert(__atomic_load_n(&gMmioEnterSucceeded, __ATOMIC_ACQUIRE) == ok5 + 1u);
            assert(__atomic_load_n(&gMmioExitCalls, __ATOMIC_ACQUIRE) == ex5 + 1u);
            assert(!d.backendFlipDeferred && d.backendBootConfirmPending && !d.directBoot && d.shownSlot == 0);
            assert(native_dpu_scanout_busy(d.directSlots[0].physical));
            assertBalancedMmio();
            // Advance past 500 ms confirmation timeout while still denied -> fails cleanly, slot 0 stays protected!
            gNow += Display::kBackendConfirmTimeoutNs + 1000ull;
            bool term5 = false;
            assert(!d.pollBootConfirmOnce(term5));
            assert(term5 && !d.backendBootConfirmPending && !d.directBoot && d.bootScanoutUncertain);
            assert((d.unconfirmedSlotMask & 1u) != 0u && native_dpu_scanout_busy(d.directSlots[0].physical));
            assertBalancedMmio();
            __atomic_store_n(&gTestMmioEnterAllow, 1u, __ATOMIC_RELEASE);
            d.mdp = d.regs;
            gPostDisp = nullptr;
            gPostTrap = nullptr;
        }

        // Site 6: latchTickCore() (linear slot latch confirmation)
        {
            Display d;
            resetEnv(d, false, false);
            OriginalLegacySwapRequest rLin;
            setupSwap(rLin, &gSurf, 991);
            d.queue = {&rLin};
            d.validate(&rLin);
            d.kickSwapQueue();
            assert(d.latchRequest == &rLin && !d.latchUsedBackend && d.regs[Display::kCtlFlush / 4] == 0x3u);
            assertBalancedMmio();

            // Denied on PROT_NONE mdp -> suspends cleanly, zero touch, keeps latchRequest active!
            d.mdp = trapMdp;
            __atomic_store_n(&gTestMmioEnterAllow, 0u, __ATOMIC_RELEASE);
            gNow += 1000000ull;
            d.latchTick();
            assert(d.latchRequest == &rLin && d.backendConfirmSuspended && gCompleted.empty());
            assertBalancedMmio();

            // Allowed on valid regs with CTL_FLUSH == 0 -> completes latch & retires cleanly!
            __atomic_store_n(&gTestMmioEnterAllow, 1u, __ATOMIC_RELEASE);
            d.mdp = d.regs;
            d.regs[Display::kCtlFlush / 4] = 0u;
            gNow += 1000000ull;
            d.latchTick();
            assert(!d.latchRequest && !d.backendConfirmSuspended && gCompleted.size() == 1 && gCompleted[0] == &rLin);
            assertBalancedMmio();
        }

        // 4. Concurrent TSan drain stress: clocks-gating thread vs DisplayMmioGuard + linearCtlFlushPending reader.
        //    Verifies the hardware AXI mutual-exclusion invariant: once clocksGated == 1 and mmioActiveUsers
        //    drains to 0, NO DisplayMmioGuard can report entered() == true while clocksPhysicallyOff == true!
        {
            Display d;
            resetEnv(d, false, false);
            d.regs[Display::kCtlFlush / 4] = 0u;
            std::atomic<bool> stop{false};
            std::atomic<bool> clocksPhysicallyOff{false};
            std::atomic<uint64_t> enteredCount{0};
            std::thread reader([&] {
                while (!stop.load(std::memory_order_acquire)) {
                    (void)d.linearCtlFlushPending();
                    DisplayMmioGuard g;
                    if (g.entered()) {
                        assert(!clocksPhysicallyOff.load(std::memory_order_acquire));
                        enteredCount.fetch_add(1, std::memory_order_relaxed);
                        (void)d.regs[Display::kCtlFlush / 4];
                    }
                }
            });
            for (unsigned iter = 0; iter < 500; ++iter) {
                __atomic_store_n(&gTestClocksGated, 1u, __ATOMIC_SEQ_CST);
                while (__atomic_load_n(&gMmioActiveUsers, __ATOMIC_SEQ_CST) != 0)
                    std::this_thread::yield();
                clocksPhysicallyOff.store(true, std::memory_order_release);
                for (unsigned hold = 0; hold < 8; ++hold) std::this_thread::yield();
                clocksPhysicallyOff.store(false, std::memory_order_release);
                __atomic_store_n(&gTestClocksGated, 0u, __ATOMIC_SEQ_CST);
                std::this_thread::yield();
            }
            stop.store(true, std::memory_order_release);
            reader.join();
            assert(enteredCount.load(std::memory_order_acquire) > 0u);
            assertBalancedMmio();
        }
    }

    assert(munmap(trapRaw, kTrapBytes) == 0);
    std::puts("PASS DisplayMmioGuard + clocks_gated regression suite (all 7 mdp[] sites, PROT_NONE zero-touch, TSan drain)");
}

int main() {
    if (&sheng_display_standby_wait_awake) {
        testExhaustedRetiringSlots(true, true);
        testDirectRestart();
        testDeferredPoolPromotion();
        testLegacyPreemptionBudget();
        testStickyLayerFences();
        testLayerCapabilityPin();
        testMappingAndWriterExclusion();
        testDisplayHandoffs();
        testBackendLifecycle();
        testFlipRegressions();
        testSleepReplaceAndWakeRecovery();
        testPrimaryOwnershipAndCopyRegressions();
    }
    testR16aRegressions();
    testPmTeardownAndDispatch();
    testRegistryPmDebt();
    testParkedSuccessorBudget();
    testFrameWakeAndStartup();
    testDisplayMmioGuard();
    cleanupHostThreadCalls();
    return 0;
}
'''

cxx = os.environ.get('CXX', 'c++')
with tempfile.TemporaryDirectory(prefix='gop-flip-busy-') as td:
    root = Path(td)
    (root / 'methods.inc').write_text(methods)
    (root / 'test.cpp').write_text(PREFIX)
    (root / 'weak_present.cpp').write_text(WEAK_SYMS_PRESENT_CPP)
    (root / 'weak_absent.cpp').write_text(WEAK_SYMS_ABSENT_CPP)
    (root / 'weak_clocks_gated_only.cpp').write_text(WEAK_SYMS_CLOCKS_GATED_ONLY_CPP)
    (root / 'weak_notify_only.cpp').write_text(WEAK_SYMS_NOTIFY_ONLY_CPP)

    # 1. Symbol-present build: ASan/UBSan -Werror
    subprocess.run([cxx, '-std=c++17', '-O1', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer', '-pthread',
                    '-I', str(source.parent), str(root / 'test.cpp'), str(root / 'weak_present.cpp'),
                    '-o', str(root / 'test_asan')], check=True)
    subprocess.run([str(root / 'test_asan')], check=True)

    # 2. Symbol-present build: -O2 TSan -Werror
    subprocess.run([cxx, '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=thread', '-fno-omit-frame-pointer', '-pthread',
                    '-I', str(source.parent), str(root / 'test.cpp'), str(root / 'weak_present.cpp'),
                    '-o', str(root / 'test_tsan')], check=True)
    subprocess.run([str(root / 'test_tsan')], check=True)

    # 3. Symbol-absent fallback build: ASan/UBSan -Werror (sheng_display_standby_mmio_ready unlinked)
    absent_link = ['-Wl,-undefined,dynamic_lookup'] if sys.platform == 'darwin' else []
    subprocess.run([cxx, '-std=c++17', '-O1', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer', '-pthread',
                    '-I', str(source.parent), str(root / 'test.cpp'), str(root / 'weak_absent.cpp'),
                    *absent_link, '-o', str(root / 'test_absent')], check=True)
    subprocess.run([str(root / 'test_absent')], check=True)

    # 4. Symbol-absent fallback under the same concurrent handoffs.
    subprocess.run([cxx, '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=thread', '-fno-omit-frame-pointer', '-pthread',
                    '-I', str(source.parent), str(root / 'test.cpp'), str(root / 'weak_absent.cpp'),
                    *absent_link, '-o', str(root / 'test_absent_tsan')], check=True)
    subprocess.run([str(root / 'test_absent_tsan')], check=True)

    # 4b. R18a B3: standby_notify-only build (BOTH mmio_ready AND wait_awake unlinked) under ASan/UBSan + TSan!
    subprocess.run([cxx, '-std=c++17', '-O1', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer', '-pthread',
                    '-I', str(source.parent), str(root / 'test.cpp'), str(root / 'weak_notify_only.cpp'),
                    *absent_link, '-o', str(root / 'test_notify_only_asan')], check=True)
    subprocess.run([str(root / 'test_notify_only_asan')], check=True)
    subprocess.run([cxx, '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=thread', '-fno-omit-frame-pointer', '-pthread',
                    '-I', str(source.parent), str(root / 'test.cpp'), str(root / 'weak_notify_only.cpp'),
                    *absent_link, '-o', str(root / 'test_notify_only_tsan')], check=True)
    subprocess.run([str(root / 'test_notify_only_tsan')], check=True)

    # 4c. clocks_gated-only fallback build (mmio_enter/mmio_exit unlinked, clocks_gated linked) under ASan/UBSan + TSan!
    subprocess.run([cxx, '-std=c++17', '-O1', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer', '-pthread',
                    '-I', str(source.parent), str(root / 'test.cpp'), str(root / 'weak_clocks_gated_only.cpp'),
                    *absent_link, '-o', str(root / 'test_clocks_gated_only_asan')], check=True)
    subprocess.run([str(root / 'test_clocks_gated_only_asan')], check=True)
    subprocess.run([cxx, '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=thread', '-fno-omit-frame-pointer', '-pthread',
                    '-I', str(source.parent), str(root / 'test.cpp'), str(root / 'weak_clocks_gated_only.cpp'),
                    *absent_link, '-o', str(root / 'test_clocks_gated_only_tsan')], check=True)
    subprocess.run([str(root / 'test_clocks_gated_only_tsan')], check=True)

    # 5. Link the actual weak/strong admission hooks and hidden delivery hook across translation units.
    weak_admit_line = [ln for ln in presenter.splitlines() if '__attribute__((weak)) bool native_legacy_gpu_offer_admit' in ln]
    strong_admit_line = [ln for ln in text.splitlines() if 'extern "C" bool native_legacy_gpu_offer_admit(' in ln]
    assert len(weak_admit_line) == 1 and len(strong_admit_line) == 1, 'FAIL: missing weak/strong native_legacy_gpu_offer_admit definitions'
    delivery = '__attribute__((visibility("hidden"))) void native_legacy_gpu_delivered(void *display)'
    delivery_decl = presenter_part(delivery, '\n')
    delivery_def = extract('extern "C" ' + delivery, '\n}', '\n}')
    mark_delivered = extract('    void markGpuDelivered()', '\n')

    # Also verify strict singleton primary exclusion, single-owner lifecycle, and B1/B2/B-new/M-new-1..8 structural invariants.
    start_body = extract('    bool start(IOService *provider) override {', '    // CoreAnimation reads how many layers')
    start_disp_body = extract('    bool startDisplay(IOService *provider,uint64_t expectedGen=0) {', '    void applyPowerStateLocked(')
    stop_body = extract('    void stop(IOService *provider) override {', '    // The panel is already lit')
    revoke_start = stop_body.index('auto revoke=')
    revoke_end = stop_body.index('IOWorkLoop *loop=getWorkLoop();', revoke_start)
    revoke_only = stop_body[revoke_start:revoke_end]
    ml_store_body = extract('    bool mlStoreValidatedPlan(', '    bool mlCacheValidation(')
    ext_entries = extract('extern "C" void native_legacy_direct_snapshot(void) {', 'IOService *native_legacy_display_allocate(')
    free_body = extract('    void free() override {', '    void stop(IOService *provider) override {')
    assert len(revoke_only) > 200 and 'd->producerReady=false;' in revoke_only, 'FAIL: empty revoke slice (F15)'
    assert 'tryClaimPrimarySingleton(true,&myGen,&candAsyncStop,&candStopDrain,&candStandbyEntry,&candPmWake)' in start_body, 'FAIL: start() must reserve provisional startup singleton with 4 preallocated callouts (F2/B1/B4)'
    assert 'gPhysicalStandbyOff' in text and 'gStandbyEntryPending' in text and 'completeStandbyOffOffGate(' in text, 'FAIL: B1/B3 physical standby and off-gate standby-off completion must be present'
    assert 'gStandbyMmioOpThreads' in text and 'acknowledgeSetPowerState()' in text and 'completePmWakeOffGate(' in text, 'FAIL: R19a/R20a reservation thread tracking, async PM ack, and off-gate wake must be present'
    assert 'hasActive' + 'ProviderBarrier' not in text, 'FAIL: obsolete provider barrier helper reintroduced'
    assert 'gPhysicalWakeInFlight' in text and 'standbyHardwareBarriersActive()' in text, 'FAIL: R20a B7 gPhysicalWakeInFlight barrier tracking must be present'
    assert 'kPmAsyncAckUs=3000000' in text, 'FAIL: R20a kPmAsyncAckUs must be 3000000 (3s)'
    assert 'struct PmCallGuard' in text and 'pmActiveCalls' in text and 'pmReadyToAck' in text and 'pmStopping' in text, 'FAIL: R20a B3 PmCallGuard/pmReadyToAck/pmStopping must be present'
    assert 'enum class WakeStatus' in text, 'FAIL: R20a M1 WakeStatus must be present'
    wait_awake_calls = [ln.strip() for ln in text.splitlines()
                        if 'sheng_display_standby_wait_awake(' in ln
                        and not ln.strip().startswith('//')
                        and not ln.strip().startswith('extern "C"')]
    assert len(wait_awake_calls) == 1 and 'const bool awake=sheng_display_standby_wait_awake();' in wait_awake_calls[0], f'FAIL: R20a B6 expected exactly 1 sheng_display_standby_wait_awake() call site, got {wait_awake_calls}'
    # m4: Scope-aware structural audit verifying EVERY individual raw mdp[] expression executes
    # within an active, unreleased DisplayMmioGuard lifetime after successful admission!
    for decl in (
        'extern "C" bool sheng_display_standby_clocks_gated(void) __attribute__((weak_import));',
        'extern "C" bool sheng_display_standby_mmio_enter(void) __attribute__((weak_import));',
        'extern "C" void sheng_display_standby_mmio_exit(void) __attribute__((weak_import));',
    ):
        assert decl in text, f'FAIL: missing locked cross-repo weak import {decl}'

    def audit_mdp_guard_scopes(cpp_src):
        # Strip comments and string literals while keeping exact newline line counts.
        cleaned = re.sub(
            r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'',
            lambda m: re.sub(r'[^\n]', ' ', m.group(0)),
            cpp_src,
            flags=re.DOTALL,
        )
        scopes = [{'guard': None, 'released': False, 'admitted': False}]
        pending_reject_if = False
        reject_if_depth = None
        reject_if_has_return = False
        pending_admit_if = False
        admit_if_depth = None
        exprs = []
        for lineno, raw_ln in enumerate(cleaned.splitlines(), 1):
            ln = raw_ln.strip()
            # Track guard declaration in the current brace scope.
            m_decl = re.search(r'\bDisplayMmioGuard\s+([A-Za-z_]\w*)\s*;', ln)
            if m_decl:
                scopes[-1]['guard'] = m_decl.group(1)
                scopes[-1]['released'] = False
                scopes[-1]['admitted'] = False
            # Track explicit release() on any active guard in enclosing scopes.
            for sc in scopes:
                if sc['guard'] and re.search(rf'\b{sc["guard"]}\.release\s*\(', ln):
                    sc['released'] = True
            # Check inline `if (<guard>.entered() && ...)` on this line or opening a guarded if-block.
            active_guard_scope = None
            for sc in reversed(scopes):
                if sc['guard']:
                    active_guard_scope = sc
                    break
            inline_admitted = False
            if active_guard_scope and not active_guard_scope['released']:
                g = active_guard_scope['guard']
                if re.search(rf'\bif\s*\([^)]*!\s*{g}\.entered\s*\(\s*\)', ln):
                    if '{' in ln:
                        pending_reject_if = True
                        reject_if_depth = len(scopes)  # depth inside the `if` body after `{`
                        reject_if_has_return = ('return' in ln[ln.index('{'):])
                    elif re.search(r'\breturn\b', ln):
                        active_guard_scope['admitted'] = True
                elif re.search(rf'\bif\s*\([^)]*\b{g}\.entered\s*\(\s*\)\s*&&', ln):
                    inline_admitted = True
                    if '{' in ln:
                        pending_admit_if = True
                        admit_if_depth = len(scopes)
            if pending_reject_if and len(scopes) - 1 == reject_if_depth and re.search(r'\breturn\b', ln):
                reject_if_has_return = True
            # Enumerate EVERY individual `mdp[` expression on this line (including both on line 5150!).
            for m_mdp in re.finditer(r'\bmdp\[', raw_ln):
                expr_col = m_mdp.start() + 1
                if not active_guard_scope or active_guard_scope['released']:
                    return (False, f'unguarded/post-release mdp[] at line {lineno}:{expr_col}: {ln}')
                admitted_here = (
                    active_guard_scope['admitted']
                    or (inline_admitted and m_mdp.start() > raw_ln.find('.entered()'))
                    or (pending_admit_if and admit_if_depth is not None and len(scopes) - 1 >= admit_if_depth)
                )
                if not admitted_here:
                    return (False, f'mdp[] without verified entered() admission at line {lineno}:{expr_col}: {ln}')
                exprs.append((lineno, expr_col, active_guard_scope['guard']))
            # Update brace stack character by character on the stripped line.
            for ch in raw_ln:
                if ch == '{':
                    scopes.append({'guard': None, 'released': False, 'admitted': False})
                elif ch == '}':
                    if pending_reject_if and len(scopes) - 1 == reject_if_depth:
                        pending_reject_if = False
                        reject_if_depth = None
                        if reject_if_has_return and len(scopes) >= 2 and scopes[-2]['guard']:
                            scopes[-2]['admitted'] = True
                        reject_if_has_return = False
                    if pending_admit_if and len(scopes) - 1 == admit_if_depth:
                        pending_admit_if = False
                        admit_if_depth = None
                    if len(scopes) > 1:
                        scopes.pop()
        return (True, exprs)

    # Self-test the scope-aware auditor on negative cases (post-brace, post-release, unguarded).
    assert not audit_mdp_guard_scopes('void f() { { const DisplayMmioGuard g; if (!g.entered()) return; } (void)mdp[0]; }')[0]
    assert not audit_mdp_guard_scopes('void f() { DisplayMmioGuard g; if (!g.entered()) return; g.release(); (void)mdp[0]; }')[0]
    assert not audit_mdp_guard_scopes('void f() { const DisplayMmioGuard g; (void)mdp[0]; }')[0]
    mdp_ok, mdp_res = audit_mdp_guard_scopes(text)
    assert mdp_ok, f'FAIL: scope-aware mdp[] guard audit: {mdp_res}'
    assert len(mdp_res) == 7, f'FAIL: expected exactly 7 raw mdp[] expressions in NativeLegacyDisplay.cpp, found {len(mdp_res)}: {mdp_res}'
    print(f'PASS structural scope-aware mdp[] guard audit ({len(mdp_res)} expressions, all within active DisplayMmioGuard lifetime)')
    lines_src = text.splitlines()
    # Structural lock-DAG audit (B4): lifecycleLock is strictly leaf relative to gBlankIntentLock/gStandbyNotifyLock.
    for idx, ln in enumerate(lines_src):
        if 'BackendGuard' in ln and 'lifecycleLock' in ln:
            tail = ln[ln.index('lifecycleLock'):]
            depth = tail.count('{') - tail.count('}')
            if depth < 0:
                continue  # guard scope closed on the same line
            for j in range(idx + 1, min(idx + 30, len(lines_src))):
                depth += lines_src[j].count('{') - lines_src[j].count('}')
                if depth < 0:
                    break
                assert 'gBlankIntentLock' not in lines_src[j] and 'standbyNotifyLock()' not in lines_src[j], f'FAIL: R20a B4 lock inversion near line {j + 1}: {lines_src[j]}'
    assert 'notifyOnlyWakePending' in text, 'FAIL: R19a M1 notifyOnlyWakePending retry tracking must be present'
    assert 'gopHasCopiedDesktop' in text and 'configuredHalfCopyTransfer(' in text, 'FAIL: M2/M3 copied-GOP blank guard and RGhA transfer check must be present'
    assert '__atomic_thread_fence(__ATOMIC_RELEASE);' in text, 'FAIL: m3 release fence after kDiagBusyBit CAS must be present'
    assert start_body.index('phase1=') > start_body.index('if(!claimed)return false;'), 'FAIL: start() must write phase1 only after winning claim (F2)'
    assert 'claimStoppingForGen(myGen,true)' in start_body, 'FAIL: failed start() must claim stopping strictly for myGen before clearing activeStartupGen (M2)'
    assert 'IOMobileFramebufferLegacy::start(provider)' in start_disp_body, 'FAIL: startDisplay() must start base class'
    assert 'while(__atomic_load_n(&activeStartupGen,__ATOMIC_ACQUIRE)!=0ull)backendWait();' in stop_body, 'FAIL: stop() must wait for activeStartupGen drain (M-new-1)'
    assert 'while(__atomic_load_n(&validationInFlight,__ATOMIC_SEQ_CST)!=0u)backendWait();' in stop_body, 'FAIL: stop() must drain validationInFlight before revoke (M5)'
    assert 'while(__atomic_load_n(&stopDrainInFlight,__ATOMIC_SEQ_CST)!=0u)backendWait();' in stop_body, 'FAIL: stop() must drain stopDrainInFlight before revoke (M10)'
    assert 'loop->inGate()' in stop_body and 'asyncStopCall' in stop_body, 'FAIL: stop() must offload gated/reentrant finalization off-gate (M3)'
    assert 'releasePrimarySingleton();' in stop_body[stop_body.index('IOMobileFramebufferLegacy::stop(provider);'):], 'FAIL: stop() must release primary singleton strictly after IOMobileFramebufferLegacy::stop()'
    assert 'claimStoppingForGen(0ull,false)' in stop_body and 'kLifeStopped' in stop_body, 'FAIL: stop() must enforce single-owner lifecycle state machine'
    assert stop_body.index('IOLockUnlock(slock);') < stop_body.index('loop->runAction(revoke'), 'FAIL: stop() must release gSnapshotLock before revoke/backend stop (M-new-6)'
    assert 'drainPendingBackendStops(' not in revoke_only, 'FAIL: stop() must NOT execute drainPendingBackendStops() inside gated revoke (M-new-6/F15)'
    assert 'drainPendingBackendStops(' in stop_body[revoke_end:], 'FAIL: stop() must execute drainPendingBackendStops() off-gate (M-new-6/F15)'
    drain_method_body = extract('    DrainStopStatus drainPendingBackendStop() {', '    void reconcileUnavailableBackendLocked()')
    assert 'drainPendingBackendStops(' not in drain_method_body and 'scheduleOffGatePendingStopDrainLocked(' in drain_method_body, 'FAIL: gated drainPendingBackendStop() must offload to off-gate worker (M10)'
    assert 'gStandbyMmioOpRefs' in text and 'gAwakeStandbyEpoch' in text, 'FAIL: off-gate stop worker must synchronize MMIO readiness with standby-off (F1)'
    assert 'kDiagBusyBit' in text, 'FAIL: diagnostic ring must enforce exclusive per-slot writer admission (F13)'
    assert 'IOLockLock(' not in ext_entries, 'FAIL: external entrypoints must use DirectDisplayOpRef instead of holding gSnapshotLock (M-new-6)'
    assert stop_body.index('removeFenceWake(detached.fenceWakeId);') < stop_body.index('detached.fenceWake->release();'), 'FAIL: stop() must revoke/drain fence wake before releasing source (B-new)'
    assert ml_store_body.index('BackendGuard guard(legacyValLock);') < ml_store_body.index('const IOInterruptState st=mlLock();'), 'FAIL: mlStoreValidatedPlan() must snapshot legacyValLock before mlLock() (B2)'
    assert 'gDiagRingPub' in text and 'atomicMaxU32(' in text, 'FAIL: diagnostic ring publication stamp and atomic max must be present (m3)'
    assert 'kLegacyPruneGraceUs' not in text and 'agedOut' not in text, 'FAIL: 20 ms agedOut heuristic must remain deleted (M-new-3)'
    assert 'IOFreeAligned(shadow' in free_body, 'FAIL: free() must release differential-copy shadow'
    assert 'BlankIntentRollback' not in text, 'FAIL: provisional BlankIntentRollback must remain deleted'
    assert 'commitPrimaryBlankOwnership' not in text, 'FAIL: multi-instance commitPrimaryBlankOwnership must remain deleted'
    assert 'OwnerMutationGuard' not in text and 'gOwnerWriteRefs' not in text, 'FAIL: multi-instance OwnerMutationGuard/gOwnerWriteRefs must remain deleted'
    assert 'primaryBlankPending' not in text, 'FAIL: primaryBlankPending must remain deleted'

    (root / 'tu_display.h').write_text(
        'struct NativeLegacyDisplay {\n'
        '    bool allow = false;\n'
        '    unsigned calls = 0;\n'
        '    bool admitGpuOffer();\n'
        '    bool gpuDelivered = false;\n' + mark_delivered + '\n'
        '};\n'
    )
    (root / 'tu_presenter.cpp').write_text(
        'extern "C" {\n' + weak_admit_line[0] + '\n}\n'
        'extern "C" bool presenter_call_admit(void *d) { return native_legacy_gpu_offer_admit(d); }\n'
        '#ifndef TEST_WEAK_ONLY\n'
        'extern "C" ' + delivery_decl + '\n'
        'extern "C" void presenter_deliver(void *d) { native_legacy_gpu_delivered(d); }\n'
        '#endif\n'
    )
    (root / 'tu_display.cpp').write_text(
        '#include "tu_display.h"\n'
        'bool NativeLegacyDisplay::admitGpuOffer() { ++calls; return allow; }\n' +
        strong_admit_line[0] + '\n' + delivery_def + '\n'
    )
    (root / 'tu_main_weak.cpp').write_text(
        '#include <cassert>\n#include <cstdio>\n'
        'extern "C" bool presenter_call_admit(void *);\n'
        'int main() { assert(presenter_call_admit(nullptr) == true); std::puts("PASS weak-only linkage"); return 0; }\n'
    )
    (root / 'tu_main_strong.cpp').write_text(
        '#include "tu_display.h"\n'
        '#include <cassert>\n#include <cstdio>\n'
        'extern "C" bool presenter_call_admit(void *);\n'
        'extern "C" void presenter_deliver(void *);\n'
        'int main() {\n'
        '    NativeLegacyDisplay d{false, 0};\n'
        '    assert(presenter_call_admit(&d) == false && d.calls == 1u);\n'
        '    d.allow = true;\n'
        '    assert(presenter_call_admit(&d) == true && d.calls == 2u);\n'
        '    assert(presenter_call_admit(nullptr) == false && d.calls == 2u);\n'
        '    assert(!__atomic_load_n(&d.gpuDelivered, __ATOMIC_ACQUIRE));\n'
        '    presenter_deliver(&d);\n'
        '    assert(__atomic_load_n(&d.gpuDelivered, __ATOMIC_ACQUIRE));\n'
        '    std::puts("PASS two-TU strong override linkage and hidden GPU delivery");\n'
        '    return 0;\n'
        '}\n'
    )
    subprocess.run([cxx, '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-DTEST_WEAK_ONLY', str(root / 'tu_presenter.cpp'), str(root / 'tu_main_weak.cpp'),
                    '-o', str(root / 'test_weak_only')], check=True)
    subprocess.run([str(root / 'test_weak_only')], check=True)
    subprocess.run([cxx, '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-I', str(root),
                    str(root / 'tu_presenter.cpp'), str(root / 'tu_display.cpp'), str(root / 'tu_main_strong.cpp'),
                    '-o', str(root / 'test_strong_override')], check=True)
    subprocess.run([str(root / 'test_strong_override')], check=True)

    # 6. m3: Asymmetric weak-import linkage tests on the real production DisplayMmioGuard:
    #    (a) enter-only + clocks_gated (exit unlinked -> orphan enter NEVER invoked, falls back to clocks_gated)
    #    (b) exit-only + clocks_gated (enter unlinked -> orphan exit NEVER invoked, falls back to clocks_gated)
    #    (c) paired enter + exit WITHOUT clocks_gated (paired enter/exit balanced, zero probe dependency)
    guard_def = extract('struct DisplayMmioGuard {', 'static bool displayMmioReadyGlobal()')
    guard_common = (
        '#include <cassert>\n#include <cstdint>\n#include <cstdio>\n'
        'extern "C" bool sheng_display_standby_clocks_gated(void) __attribute__((weak_import));\n'
        'extern "C" bool sheng_display_standby_mmio_enter(void) __attribute__((weak_import));\n'
        'extern "C" void sheng_display_standby_mmio_exit(void) __attribute__((weak_import));\n'
        + guard_def
    )
    # (a) enter-only + clocks_gated
    (root / 'mmio_enter_only_syms.cpp').write_text(
        'extern "C" bool gAsymGated = false;\n'
        'extern "C" unsigned gAsymEnterCalls = 0;\n'
        'extern "C" bool sheng_display_standby_clocks_gated(void) { return gAsymGated; }\n'
        'extern "C" bool sheng_display_standby_mmio_enter(void) { ++gAsymEnterCalls; return true; }\n'
    )
    (root / 'mmio_enter_only_main.cpp').write_text(
        guard_common +
        'extern "C" bool gAsymGated;\nextern "C" unsigned gAsymEnterCalls;\n'
        'int main() {\n'
        '    assert(&sheng_display_standby_mmio_enter && !&sheng_display_standby_mmio_exit && &sheng_display_standby_clocks_gated);\n'
        '    gAsymGated = false;\n'
        '    { DisplayMmioGuard g; assert(g.entered()); }\n'
        '    gAsymGated = true;\n'
        '    { DisplayMmioGuard g; assert(!g.entered()); }\n'
        '    assert(gAsymEnterCalls == 0u);\n'
        '    std::puts("PASS DisplayMmioGuard asymmetric linkage: enter-only (orphan enter unused)");\n'
        '    return 0;\n'
        '}\n'
    )
    subprocess.run([cxx, '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                    str(root / 'mmio_enter_only_main.cpp'), str(root / 'mmio_enter_only_syms.cpp'),
                    *absent_link, '-o', str(root / 'test_mmio_enter_only')], check=True)
    subprocess.run([str(root / 'test_mmio_enter_only')], check=True)

    # (b) exit-only + clocks_gated
    (root / 'mmio_exit_only_syms.cpp').write_text(
        'extern "C" bool gAsymGated = false;\n'
        'extern "C" unsigned gAsymExitCalls = 0;\n'
        'extern "C" bool sheng_display_standby_clocks_gated(void) { return gAsymGated; }\n'
        'extern "C" void sheng_display_standby_mmio_exit(void) { ++gAsymExitCalls; }\n'
    )
    (root / 'mmio_exit_only_main.cpp').write_text(
        guard_common +
        'extern "C" bool gAsymGated;\nextern "C" unsigned gAsymExitCalls;\n'
        'int main() {\n'
        '    assert(!&sheng_display_standby_mmio_enter && &sheng_display_standby_mmio_exit && &sheng_display_standby_clocks_gated);\n'
        '    gAsymGated = false;\n'
        '    { DisplayMmioGuard g; assert(g.entered()); g.release(); }\n'
        '    gAsymGated = true;\n'
        '    { DisplayMmioGuard g; assert(!g.entered()); }\n'
        '    assert(gAsymExitCalls == 0u);\n'
        '    std::puts("PASS DisplayMmioGuard asymmetric linkage: exit-only (orphan exit unused)");\n'
        '    return 0;\n'
        '}\n'
    )
    subprocess.run([cxx, '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                    str(root / 'mmio_exit_only_main.cpp'), str(root / 'mmio_exit_only_syms.cpp'),
                    *absent_link, '-o', str(root / 'test_mmio_exit_only')], check=True)
    subprocess.run([str(root / 'test_mmio_exit_only')], check=True)

    # (c) paired enter + exit WITHOUT clocks_gated
    (root / 'mmio_paired_no_probe_syms.cpp').write_text(
        'extern "C" bool gAsymAllow = true;\n'
        'extern "C" unsigned gAsymEnterCalls = 0, gAsymExitCalls = 0;\n'
        'extern "C" int gAsymActive = 0;\n'
        'extern "C" bool sheng_display_standby_mmio_enter(void) {\n'
        '    ++gAsymEnterCalls;\n'
        '    if (!gAsymAllow) return false;\n'
        '    ++gAsymActive;\n'
        '    return true;\n'
        '}\n'
        'extern "C" void sheng_display_standby_mmio_exit(void) {\n'
        '    ++gAsymExitCalls;\n'
        '    --gAsymActive;\n'
        '}\n'
    )
    (root / 'mmio_paired_no_probe_main.cpp').write_text(
        guard_common +
        'extern "C" bool gAsymAllow;\nextern "C" unsigned gAsymEnterCalls, gAsymExitCalls;\nextern "C" int gAsymActive;\n'
        'int main() {\n'
        '    assert(&sheng_display_standby_mmio_enter && &sheng_display_standby_mmio_exit && !&sheng_display_standby_clocks_gated);\n'
        '    gAsymAllow = true;\n'
        '    { DisplayMmioGuard g; assert(g.entered() && gAsymActive == 1); }\n'
        '    assert(gAsymEnterCalls == 1u && gAsymExitCalls == 1u && gAsymActive == 0);\n'
        '    gAsymAllow = false;\n'
        '    { DisplayMmioGuard g; assert(!g.entered() && gAsymActive == 0); }\n'
        '    assert(gAsymEnterCalls == 2u && gAsymExitCalls == 1u && gAsymActive == 0);\n'
        '    std::puts("PASS DisplayMmioGuard asymmetric linkage: paired enter/exit without clocks_gated");\n'
        '    return 0;\n'
        '}\n'
    )
    subprocess.run([cxx, '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                    str(root / 'mmio_paired_no_probe_main.cpp'), str(root / 'mmio_paired_no_probe_syms.cpp'),
                    *absent_link, '-o', str(root / 'test_mmio_paired_no_probe')], check=True)
    subprocess.run([str(root / 'test_mmio_paired_no_probe')], check=True)
