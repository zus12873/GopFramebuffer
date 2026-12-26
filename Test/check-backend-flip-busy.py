#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host regression suite for busy-backend flip deferral, sleep/MMIO readiness (linked and
unlinked fallback), suspended-confirmation recovery, persistent deferred queue kicks, no-wake
standby enforcement across snapshot/fence continuations, concurrent seqlock backend publication,
stop/startDirect slot protection and asleep-start gating, boot-latch ownership, pre-fill,
linear timeout protection, failed-swap report suppression, cancellation, and stale fence wakes."""
from pathlib import Path
import os, subprocess, sys, tempfile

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
    return body

seqlock_code = extract(
    'static const NativeDpuBackendOps *gDpuBackendOps=nullptr;',
    'extern "C" volatile uint64_t native_legacy_relbuf_notified')

reg_code = extract(
    'extern "C" bool native_dpu_drain_pending_stops(void) {',
    'extern "C" void native_legacy_direct_snapshot(void) {')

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

parts = [
    extract('    uint64_t vblankRegistration() const', '    static void hwVblankFired('),
    extract('    uint32_t desiredDirectLayers(', '    void publishInitialLayerProperties('),
    extract('    void removeValidated(', '    uint64_t traceRequestIds'),
    extract('    bool startProducerSync()', '    uint32_t desiredDirectLayers(').replace('NativeLegacyDisplay::', 'Display::'),
    extract('    static bool validUbwcCoverage(', '    const IOMemoryDescriptor *fenceMemory=').replace('int directSlot(', 'int mapDirectSlot('),
    extract('    static bool resolveCpuSourceSignature(', '    static void fenceFired(').replace('bool gpuWrote(', 'bool queryProducer('),

    extract('    struct Taken {', '    // A new display must not reset'),
    extract('    native_display::ScanReturn scanReturn;', '    // Keep the first successful fence snapshot'),
    extract('    void clearStaged() {', '    void disarmFenceWatch()'),
    extract('    void snapshotLocked() {', '    // Outcome of one flip() attempt.')
        .replace('NativeLegacyDisplay', 'Display').replace('OSObject *', 'void *'),
    extract('    // Outcome of one flip() attempt.', '    static bool validUbwcCoverage('),
    extract('    void fenceTick(bool fromIrq=false) {', '    void armLatchTimer('),
    extract('    void recordSlotTimeoutDiagnostics() {', "    // Back to the boot loader's memory"),
    extract("    // Back to the boot loader's memory", '    bool vsyncWanted() const {'),
    extract('    void bindGpuPresenter(', '    void free() override')
        .replace('NativeLegacyDisplay', 'Display').replace('OSObject *', 'void *'),
    extract('    void applyPowerStateLocked(unsigned long ordinal) {', '    IOReturn setPowerState('),
    extract('    void kickOnce() {', '    // The GPU client reported'),
    extract('    uint64_t pendingSwapTime;', '#if defined(NATIVE_LEGACY_CANCEL_SWAPS)'),
    extract('    bool cancelSwapsAfterTimeout()', '\n    }\n#endif', '\n    }\n'),
    extract('    IOReturn collectCompletionReports(uint32_t swapID,', "    // The client's async result:"),
    extract('    void finishGpuSwap(', '    // Hands the pending head'),
]

# Also extract the production stop() revoke body and startDirect() readiness/backend-start body
stop_revoke_body = hostify(extract(
    '            const uint32_t beforeBoot=d->scanoutSlotMask();',
    '            d->fenceFor=nullptr;'))

start_direct_body = hostify(extract(
    '        if(!unconfirmedSlotMask){backendOwned=false;backendStartedGen=0;}',
    '        unsigned pipeMode=1;'))

methods = '\n'.join(hostify(p) for p in parts).replace('IOMobileFramebufferLegacy::completeCurrentSwap()', 'completeCurrentSwap()')
methods = before_once(methods, '                    armVblankFor(vblankRegistration(),true);',
    '                    if (afterAcceptance) afterAcceptance();\n')
methods = before_once(methods, '        const uint64_t seq=lockRetiringKeys();\n        if(confirmedReplacement)',
    '        if (confirmedReplacement && beforeLatchPublication) beforeLatchPublication();\n')
assert 'dsb sy' not in methods
assert 'dsb sy' not in stop_revoke_body
assert 'dsb sy' not in start_direct_body

snapshot_end = extract('            const auto rel=d->snapshotPin.end();', '            return kIOReturnSuccess;')
slot_fields = extract('    struct DirectSlot {', '    uint64_t directMapGen=')
fence_info = extract('struct NativeAdrenoSurfaceFenceInfo {', 'extern "C" bool native_adreno_both_rings_fences')
digest_code = extract('static inline uint16_t obs5Crc12(', 'extern "C" uint32_t native_legacy_phase1_latch_snapshot')
presenter = (source.parent / 'NativeGOPPresenter.cpp').read_text()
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
extern "C" volatile uint32_t gStandbyWantOff = 0;
extern "C" volatile uint32_t gStandbyGatesMmio = 0;
extern "C" bool gWakeResult = true, gWakeSetsMmioReady = false;
extern "C" unsigned gWakeCalls = 0, gStandbyOnCalls = 0, gStandbyOffCalls = 0, gScanoutReleasedCalls = 0;
extern "C" uint64_t gScanoutSlots[4] = {};
extern "C" uint64_t gNow, gWaitDuration;
extern void (*duringWake)();
extern "C" bool sheng_display_standby_wait_awake(void) {
    ++gWakeCalls; gNow += gWaitDuration;
    if (auto run = duringWake) { duringWake = nullptr; run(); }
    if (gWakeResult && gWakeSetsMmioReady) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    return gWakeResult;
}
extern "C" void sheng_display_standby_notify(bool wantOff) {
    __atomic_store_n(&gStandbyWantOff, wantOff ? 1u : 0u, __ATOMIC_RELEASE);
    if (wantOff) ++gStandbyOnCalls; else ++gStandbyOffCalls;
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
'''

WEAK_SYMS_ABSENT_CPP = WEAK_SYMS_COMMON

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
static constexpr unsigned kRequestDropReasons = 1136;
static constexpr unsigned kRequestSurfaces = 3336;
static constexpr unsigned kRequestSwapInfoA = 0, kRequestSwapInfoB = 8;
#include "NativeGOPWire.h"

struct OSObject {
    const char *cls = "IOSurface";
    int refs = 1;
    bool metaCast(const char *name) const { return cls && std::strcmp(cls, name) == 0; }
    void retain() { ++refs; }
    void release() { --refs; }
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
    std::function<void()> onPrepare, onMap, onClientMap, afterFirstRow, onComplete;
    int prepare() { ++wires; if (onPrepare) onPrepare(); return 0; }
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
    IOMemoryMap *map(uint32_t) { if (onMap) onMap(); mapObj.retain(); return &mapObj; }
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
extern "C" bool gWakeResult, gWakeSetsMmioReady;
extern "C" unsigned gWakeCalls, gStandbyOnCalls, gStandbyOffCalls, gScanoutReleasedCalls;
extern "C" uint64_t gScanoutSlots[4];
extern "C" bool sheng_display_standby_mmio_ready(void) __attribute__((weak_import));
extern "C" bool sheng_display_standby_wait_awake(void) __attribute__((weak_import));
extern "C" void sheng_display_standby_notify(bool wantOff) __attribute__((weak_import));
extern "C" void sheng_dpu_vblank_arm(bool) __attribute__((weak_import));
extern "C" bool gVblankArmed;
extern "C" void native_dpu_set_scanout_slot(unsigned slot, uint64_t val) __attribute__((weak_import));
extern "C" void native_dpu_clear_scanout_slot_if_matches(unsigned slot, uint64_t anchor) __attribute__((weak_import));
extern "C" void native_adreno_disarm_display_watch(void) __attribute__((weak_import));
extern "C" void native_adreno_scanout_released(void) __attribute__((weak_import));
extern "C" uint64_t gNow = 1000000000ull, gWaitDuration = 0;
static uint64_t mach_absolute_time() { return gNow; }
static uint64_t mach_continuous_time() { return gNow; }
static void absolutetime_to_nanoseconds(uint64_t t, uint64_t *ns) { *ns = t; }
static unsigned gBootTransfer = 1, gBootRetire = 1, gBootSwapInfo = 1, gBootRelbuf = 1;
static unsigned gEarlyRetire = 1;
extern "C" unsigned native_ufs_dpu_state __attribute__((weak_import));
static void (*duringLayerRead)() = nullptr;
static bool PE_parse_boot_argn(const char *name, void *out, size_t) {
    if (!std::strcmp(name, "dpu-scanout")) { *static_cast<unsigned *>(out) = 2; return true; }
    if (!std::strcmp(name, "dpu-layers") && duringLayerRead) duringLayerRead();
    if (!std::strcmp(name, "early-retire")) { *static_cast<unsigned *>(out) = gEarlyRetire; return true; }
    if (!std::strcmp(name, "offline-legacy-transfer")) { *static_cast<unsigned *>(out) = gBootTransfer; return true; }
    if (!std::strcmp(name, "offline-legacy-retire")) { *static_cast<unsigned *>(out) = gBootRetire; return true; }
    if (!std::strcmp(name, "legacy-swap-info")) { *static_cast<unsigned *>(out) = gBootSwapInfo; return true; }
    if (!std::strcmp(name, "legacy-relbuf-info")) { *static_cast<unsigned *>(out) = gBootRelbuf; return true; }
    return false;
}
static PE_Video gConsoleVideo = {};
static int PE_current_console(PE_Video *v) { *v = gConsoleVideo; return 0; }
static uint64_t native_legacy_direct[16] = {}, native_legacy_frame_lag[8] = {}, native_legacy_latch_stats[8] = {}, native_legacy_e1_stats[16] = {}, native_legacy_c2_stats[8] = {};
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
static bool gGpuOfferAccept = false, gFillFail = false;
static bool native_legacy_prepare_scanout() { return true; }
static bool native_legacy_fill_pixels(volatile void *dst, uint64_t, uint64_t, uint32_t w, uint32_t h, uint32_t c) {
    ++gFillCalls;
    if (gFillFail) return false;
    if (dst) {
        auto *p = reinterpret_cast<uint32_t *>(const_cast<void *>(dst));
        for (uint32_t i = 0; i < w * h; ++i) p[i] = c;
    }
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
static const uint8_t *halfTable() { return nullptr; }
static void *IOMallocAligned(vm_size_t, size_t) { return nullptr; }
template <typename... Args> static uint64_t native_legacy_copy_diff(Args...) { ++gCopyCalls; return 100 * 50 * 4; }
static IOMemoryDescriptor *gSurfaceDesc = nullptr;
static uint32_t gSurfaceFormat = 0x42475241u, gSurfaceStride = 400;
static IOMemoryDescriptor *native_legacy_surface_descriptor(OSObject *) { return gSurfaceDesc; }
static uint64_t nativeSurfaceStride(OSObject *) { return gSurfaceStride; }
static uint64_t native_legacy_surface_allocation(OSObject *) { return 100 * 50 * (gSurfaceFormat == 0x52476841u ? 8u : 4u); }
static uint32_t native_legacy_surface_format(OSObject *) { return gSurfaceFormat; }
static uint32_t native_legacy_surface_planes(OSObject *) { return 1; }
static uint32_t native_legacy_surface_width(OSObject *) { return 100; }
static uint32_t native_legacy_surface_height(OSObject *) { return 50; }
static bool nativeBgra(uint32_t f, uint32_t p) { return f == 0x42475241u && p == 1; }
static bool nativeHalf(uint32_t f, uint32_t p) { return f == 0x52476841u && p <= 1; }
static bool nativeScanoutFormat(uint32_t f, uint32_t p) { return nativeBgra(f, p) || nativeHalf(f, p); }
static bool convertHalfRows(volatile void *, uint64_t, uint64_t, const void *, uint64_t, uint64_t, uint32_t, uint32_t) { ++gCopyCalls; return true; }
static void countFormat(unsigned) {}
static uint32_t native_legacy_refresh_hz() { return 120; }
template <typename... Args> static int native_legacy_blit_scaled(Args...) { ++gCopyCalls; return 1; }
struct Phase1Write { Phase1Write() {} };
static void obsInc(unsigned) {}
static void obsSet(unsigned, uint64_t) {}
static uint64_t obsGet(unsigned) { return 0; }
static void confirmObservedLatch(uint64_t) {}
''' + digest_code + r'''
struct IOLock {};
static void IOLockLock(IOLock *) {}
static void IOLockUnlock(IOLock *) {}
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
static void native_legacy_gpu_complete(void *, int);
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
static bool native_legacy_gpu_offer(void *d, IOMemoryDescriptor *m, uint64_t s, uint32_t w, uint32_t h, uint32_t f) {
    ++gGpuOfferCalls;
    return testPresenter ? testPresenter->offer(d, m, s, w, h, f) : gGpuOfferAccept;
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
};
static Backend gB, gB2;
static constexpr uint32_t kVigFetchMask = 0x30000;
static uint32_t ctlFetchPipeActive;
static bool bkStart(void *ctx, uint32_t, uint32_t, uint32_t) {
    auto *b = static_cast<Backend *>(ctx);
    assert(!b->mmioTrap);
    ++b->startCalls; if (b->startFail) return false; b->started = true; return true;
}
static bool bkCan(void *ctx, const native_dpu::LayerDesc *, uint32_t) {
    auto *b = static_cast<Backend *>(ctx);
    assert(!b->mmioTrap);
    ++b->canCalls; return b->started && b->supported;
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
    if (!b->latched) return false;
    b->hasPending = false; b->unlatched = false;
    return true;
}
static void bkReleased(void *ctx) { ++static_cast<Backend *>(ctx)->released; }
static void bkStop(void *ctx) {
    auto *b = static_cast<Backend *>(ctx);
    assert(!b->mmioTrap);
    ++b->stopCalls;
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
static bool bkQueryFences(void *ctx, const native_dpu::SurfaceKey *keys, uint32_t, uint32_t *sub, uint32_t *ret, uint32_t *st) {
    auto *b = static_cast<Backend *>(ctx);
    ++b->fenceQueryCalls;
    gLastFence = *keys;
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
    unsigned interrupts = 0;
    void interruptOccurred(void *, void *, int) { ++interrupts; }
};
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
using thread_call_t = void (*)(void *, void *);
static thread_call_t scheduledStop;
static unsigned stopRetryArms;
static thread_call_t thread_call_allocate(thread_call_t fn, void *) { return fn; }
static void nanoseconds_to_absolutetime(uint64_t ns, uint64_t *abs) { *abs = ns; }
static void thread_call_enter_delayed(thread_call_t fn, uint64_t when) {
    assert(fn && when > gNow); scheduledStop = fn; ++stopRetryArms;
}
static uint64_t native_legacy_last_display_wait = 0;
static std::function<void()> beforeReaderAnnouncement, afterAcceptance, afterStopClaim, beforeLatchPublication;
''' + seqlock_code + '\n' + reg_code + r'''
struct Timer : OSObject {
    static Timer *next;
    template<class... Args> static Timer *timerEventSource(Args...) { return next; }
    unsigned arms = 0, lastUs = 0, cancels = 0; uint64_t due = 0;
    void cancelTimeout() { ++cancels; due = 0; }
    void setTimeoutUS(unsigned us) { ++arms; lastUs = us; due = gNow + uint64_t(us) * 1000ull; }
    void wakeAtTime(uint64_t when) { ++arms; due = when; } };
Timer *Timer::next = nullptr;
using IOTimerEventSource = Timer;
struct IOWorkLoop {
    unsigned adds = 0;
    void removeEventSource(Timer *) { assert(adds); --adds; }
    IOReturn addEventSource(Timer *) { ++adds; return kIOReturnSuccess; }
    template<class Action> IOReturn runAction(Action action, void *owner, void *arg = nullptr) {
        return action(owner, arg, nullptr, nullptr, nullptr);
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
    static constexpr size_t kLegacyCurrentSwap = 0;
    static constexpr size_t kLegacySwapInfoTime = 8;
    static constexpr size_t kLegacySwapInfoHeld = 16;
    const OriginalLegacySwapRequest *currentSwapField = nullptr;
    uint64_t legacySwapInfoTimeField = 0;
    uint16_t legacySwapInfoHeldField = 0;
    uint64_t displayId = __atomic_add_fetch(&gNextDisplayId, 1ull, __ATOMIC_RELAXED);
    IOService *gpuPresenter = nullptr;
    unsigned refs = 1;
    void retain() { ++refs; }
    void release() { assert(refs > 1); --refs; }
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
    bool gopSurfaceFence = false, gopFenceIrq = false;
    void *fenceWakeSource = nullptr;
    uint64_t directClock = 0;
    uint64_t *directPages = nullptr;
    static constexpr uint32_t kVig[2] = {0x4000, 0x6000}, kCtlFlush = 0x15018, kBootIova = 0xb8000000U, kBootStride = 0x2fa0;
    static constexpr unsigned kDirectSlots = 4;
    uint32_t regs[0x20000 / 4] = {};
    volatile uint32_t *mdp = regs;
    DirectSlot directSlots[kDirectSlots] = {};
''' + extract('    struct LayerMapping {', '    struct MultiLayerState {') + r'''
    using IOInterruptState = unsigned;
    IOInterruptState mlLock() const { return 0; }
    void mlUnlock(IOInterruptState) const {}
    struct MultiLayerState {
        struct Plan { bool valid; const OriginalLegacySwapRequest *request; uint64_t retrySince; bool terminalFailure; } plans[32] = {};
        bool ubwcEnabled = true;
        uint64_t ubwcCaps = native_dpu::kCapUbwcCompanion | native_dpu::kCapUbwcDirect;
        LayerMapping fenceMappings[native_dpu::kMaxLayers] = {};
        static constexpr unsigned kMaxSlots = native_dpu::kMaxDirectSlots;
        uint32_t slotMask = native_dpu::kDefaultSlotMask1Layer;
        uint64_t valEpoch = 0;
        uint32_t allocatingSlotMask = 0, reservedSlotMask = 0;
        int shownSlots[native_dpu::kMaxLayers] = {-1, -1, -1, -1};
        int pendingSlots[native_dpu::kMaxLayers] = {-1, -1, -1, -1};
        int stagedSlots[native_dpu::kMaxLayers] = {-1, -1, -1, -1};
        struct LayerCurState { bool active = false; uint32_t format = 0; decltype(native_dpu::LayerDesc::geom) geom = {}; decltype(native_dpu::LayerDesc::video) video = {}; native_dpu::UbwcInfo ubwc = {}; } curLayerState[native_dpu::kMaxLayers] = {}, nextLayerState[native_dpu::kMaxLayers] = {}, valLayerState[native_dpu::kMaxLayers] = {};
        uint32_t curBackground = 0, nextBackground = 0, valBackground = 0;
        bool pendingHasCounter = false, haveFrameCounter = false, latchCanceled = false;
        uint32_t pendingStartCounter = 0, lastFrameCounter = 0, pendingActiveCount = 0;
        bool pendingFullReplacement = false, recoveryNeedsFullFrame = false;
        uint32_t requiredUpdates = 0;
        const OriginalLegacySwapRequest *activeRequest = nullptr;
        DirectSlot slots[kMaxSlots] = {};
    };
    MultiLayerState *ml = nullptr;
    uint32_t directPagesCap = 0;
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
    void mlRemoveValidated(const OriginalLegacySwapRequest *) {}
''' + extract('    bool mlIsQueuedSwap(', '    void mlPruneStaleValidated(') + r'''
    bool mlAdoptUnvalidatedSwap(const OriginalLegacySwapRequest *) { return false; }
    MultiLayerState *promoteOnStart = nullptr;
    unsigned promotedKicks = 0;
    bool kickOnceMultiLayer(const OriginalLegacySwapRequest *r) {
        if (!promoteOnStart) return false;
        assert(ml == promoteOnStart && pendingSwapRequest() == r && !fenceFor);
        ++promotedKicks;
        return true;
    }
    void mlReleaseReservations() { if (ml) ml->reservedSlotMask = 0; }
    void resetMultiLayerStateFields() {}
    void resetMultiLayerOnCancel() {}
    void maybeInitMultiLayer(const NativeDpuBackendOps *) {
        if (promoteOnStart) ml = promoteOnStart;
    }
    void publishOneLayer() {}
    void removeProperty(const char *) {}
    Timer timer, fenceTimerObj, copyWakeTimer;
    Timer *latchTimer = &timer, *fenceTimer = &fenceTimerObj, *wakeTimer = nullptr;
    IOMemoryMap *bootMapping = nullptr;
    void *shadow = nullptr; uint64_t shadowBytes = 0; bool shadowValid = false;
    bool primary = true, logicalPM = true, transferred = false, gpuRetired = false;
    const OriginalLegacySwapRequest *gpuBypassRequest = nullptr;
    bool gpuBypassNext = false;
    uint64_t fenceMapGen = 0, directMapGen = 0;
    uint32_t gpuDone = 0, gpuFallbacks = 0, gpuFailedStatus = 0;
    const IOMemoryDescriptor *fenceMemory = nullptr;
    uint64_t fencePhysical = 0, fenceMidPhysical = 0, fenceLastPhysical = 0, fenceBackendGen = 0;
    bool fenceUbwcActive = false, fenceUsedBackend = false, fenceCapturedBothRings = false;
    bool timedKickDeferred = false, kicking = false, rekick = false;
    bool directOn = true, directBoot = false, latchCoarseWake = false, phase1 = false;
    uint64_t vblankOwnerId = 0;
    bool gopDirectPipeline = false, gopVsyncPll = false, gopLatch2Stage = false, fenceWatchArmed = false;
    bool backendActive = false;
    native_dpu::FetchLayout lastBackendLayout = {};
    bool hasBackendLayout = false;
    uint64_t lastConfirmedLatchUs = 0, vsyncPllAnchor = 0, stagedContentHash = 0;
    uint64_t vsyncInterval = 0, latchLeadAbs = 0, latchPollAbs = 0, latchStart = 0, obsValidatedUs = 0;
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
    bool isValidated(const OriginalLegacySwapRequest *r) const { if (!r) return false; for (auto *e : validated) if (e == r) return true; return false; }
    void validate(const OriginalLegacySwapRequest *r, bool isBlank = false) {
        if (isBlank) { gPanelBlanked = true; __atomic_store_n(&native_legacy_panel_off, 1u, __ATOMIC_RELEASE); }
        else { const bool wb = gPanelBlanked; gPanelBlanked = false; if (!panelPowerOff) { if (wb) standbyRequested = false; __atomic_store_n(&native_legacy_panel_off, 0u, __ATOMIC_RELEASE); if (wb) sheng_display_standby_notify(false); resumeSuspendedConfirmation(false, false); } }
        for (unsigned i = 0; i < 8; ++i) if (!validated[i]) { validated[i] = r; validatedRetrySince[i] = 0; return; }
    }
    uint64_t traceId(const OriginalLegacySwapRequest *) { return 1; }
    uint64_t validatedMachAt(const OriginalLegacySwapRequest *) const { return 0; }
    static uint64_t nowUs() { return gNow / 1000; }
    void stat(unsigned) {}
    void note(unsigned, int, const OriginalLegacySwapRequest *) {}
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
    void armLatchTimer(bool) { ++timer.arms; timer.lastUs = 150; }
    void disarmFenceWatch() { fenceWatchArmed = false; }
    bool activateOnlyPendingSwap(const OriginalLegacySwapRequest *r) { return gActivateOk && !queue.empty() && queue.front() == r; }
    unsigned kickCalls = 0;
    void kickSwapQueue() {
        ++kickCalls;
        if (kicking) { rekick = true; return; }
        kicking = true;
        do { rekick = false; kickOnce(); } while (rekick && !transferred);
        kicking = false;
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
    void runProductionStopRevoke() {
        Display *d = this;
''' + stop_revoke_body + r'''
    }
    IOMemoryMap *mdpMap = nullptr;
    static void latchFired() {}
''' + hostify(extract('    void releaseDirectResources()', '        if(!unconfirmedSlotMask){backendOwned=false;backendStartedGen=0;}')).replace('NativeLegacyDisplay::', 'Display::') + r'''
    }
    void shutdownDirect() {
''' + extract('        if(latchTimer){latchTimer->cancelTimeout();if(IOWorkLoop *loop=getWorkLoop())', '        vsyncPllAnchor=0;') + r'''
    }
    void runProductionStartDirectInit() {
''' + start_direct_body + r'''
    }
#include "methods.inc"
};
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
    gPanelBlanked = false;
    __atomic_store_n(&native_legacy_panel_off, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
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
    d.clearSleepParkDeadline(); d.suspendedPollArmed = false;
    d.timer.due = 0; d.fenceTimerObj.due = 0; d.copyWakeTimer.due = 0;
    gB = {}; gB2 = {};
    gOps = {}; gOps.abiVersion = native_dpu::kBackendAbiVersion; gOps.structSize = sizeof(NativeDpuBackendOps); gOps.context = &gB; gOps.start = bkStart; gOps.canScanout = bkCan; gOps.present = bkPresent; gOps.pollLatched = bkPoll; gOps.scanoutReleased = bkReleased; gOps.stop = bkStop; gOps.querySurfaceFences = bkQueryFences; gOps.scanoutBusy = bkScanoutBusy;
    gOps2 = {}; gOps2.abiVersion = native_dpu::kBackendAbiVersion; gOps2.structSize = sizeof(NativeDpuBackendOps); gOps2.context = &gB2; gOps2.start = bkStart; gOps2.canScanout = bkCan; gOps2.present = bkPresent; gOps2.pollLatched = bkPoll; gOps2.scanoutReleased = bkReleased; gOps2.stop = bkStop; gOps2.querySurfaceFences = bkQueryFences; gOps2.scanoutBusy = bkScanoutBusy;
    if (withBackend) { native_dpu_register_backend(&gOps); }
    else { native_dpu_unregister_backend(&gOps); native_dpu_unregister_backend(&gOps2); }
    d = Display{}; d.mdp = d.regs; d.latchTimer = &d.timer; d.fenceTimer = &d.fenceTimerObj;
    d.bootMapping = &gBootMem.mapObj;
    d.directSlots[0].memory = &gBootMem; d.directSlots[0].iova = 0x10000000u;
    d.directSlots[1].memory = &gMem;     d.directSlots[1].iova = 0x20000000u;
    d.directSlots[2].memory = &gMem;     d.directSlots[2].iova = 0x30000000u;
    d.directSlots[3].memory = &gMem;     d.directSlots[3].iova = 0x40000000u;
    d.shownSlot = 0; d.shownStride = 400;
    d.displayAwakeConfirmed = true;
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
    assert(d.flip(0x20000000u, 800, &d.directSlots[1]) == Display::FlipOutcome::Submitted);
    assert(d.pendingStride == 800 && d.shownStride == 400);
    assert(d.flip(0x30000000u, 1200, &d.directSlots[2]) == Display::FlipOutcome::Busy);
    assert(d.pendingStride == 800 && d.shownStride == 400);
    assert(d.regs[Display::kCtlFlush / 4] == 0);
    // R5-I6 Case 1 + M2: After ownership: unsupported linear -> Busy, stopped backend (d.backendActive=false) -> Busy,
    // unsupported UBWC -> Unsubmitted, and ZERO linear MMIO touches (kCtlFlush == 0 AND VIG0/VIG1 == 0) on every refusal
    gB.unlatched = false; gB.supported = false;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1]) == Display::FlipOutcome::Busy);
    assert(d.regs[Display::kCtlFlush / 4] == 0 && d.regs[(Display::kVig[0] + 0x14) / 4] == 0 && d.regs[(Display::kVig[1] + 0x14) / 4] == 0);
    gB.started = false; d.backendActive = false;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1]) == Display::FlipOutcome::Busy);
    assert(d.regs[Display::kCtlFlush / 4] == 0 && d.regs[(Display::kVig[0] + 0x14) / 4] == 0 && d.regs[(Display::kVig[1] + 0x14) / 4] == 0);
    d.directSlots[1].ubwc.active = true; d.directSlots[1].ubwc.pixelPitch = 512;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1]) == Display::FlipOutcome::Unsubmitted);
    assert(d.regs[Display::kCtlFlush / 4] == 0 && d.regs[(Display::kVig[0] + 0x14) / 4] == 0 && d.regs[(Display::kVig[1] + 0x14) / 4] == 0);
    // R5-I6 Case 2: Pre-ownership active-but-idle backend (backendActive=true, started=true, supported=false, !backendOwned)
    // refuses UBWC (Unsubmitted), falls back to linear for non-UBWC, AND retires via latchTick() with pollCalls==0!
    resetEnv(d, true);
    gB.supported = false;
    d.directSlots[1].ubwc.active = true; d.directSlots[1].ubwc.pixelPitch = 512;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1]) == Display::FlipOutcome::Unsubmitted);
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
    assert(d.flip(0x20000000u, 400, &d.directSlots[1]) == Display::FlipOutcome::Busy);
    assert(d.regs[Display::kCtlFlush / 4] == 0 && d.regs[(Display::kVig[0] + 0x14) / 4] == 0);
    // Linear path with !displayMmioReady() must also never touch raw MMIO
    d.backendStartDeferred = false;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1]) == Display::FlipOutcome::Unsubmitted);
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
    assert(d.completeBootLatchConfirmed());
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
    // Also verify when activateOnlyPendingSwap fails (retireSwap returns false): queue still unblocks
    resetEnv(d, true);
    gBootRetire = 0; gActivateOk = false; gB.unlatched = true;
    OriginalLegacySwapRequest r2; setupSwap(r2, &gSurf, 2);
    d.queue = {&r2}; d.validate(&r2);
    d.kickSwapQueue();
    gNow += 50000000ull; d.latchTick();
    assert(!d.backendFlipDeferred && !d.transferred && gCompleted.empty());
    std::puts("PASS timeout with retirement disabled (forced retire and non-retire) does not wedge queue");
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
    d.kickSwapQueue();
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
    assert(d.flip(0x20000000u, 400, &d.directSlots[1]) == Display::FlipOutcome::Busy);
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
    assert(gWakeCalls == 1 && gStandbyOnCalls == 1);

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
    d.deferBackendFlip(&s1, 1, 400);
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
    assert(d.flip(0x20000000u, 400, &d.directSlots[1]) == Display::FlipOutcome::Submitted);
    assert(!d.backendStartDeferred && !d.lastFlipUsedBackend && d.regs[Display::kCtlFlush / 4] == 0x3u);
    resetEnv(d, true, false);
    d.backendActive = false; d.backendOwned = false; d.backendStartDeferred = true; gB.startFail = true;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1]) == Display::FlipOutcome::Submitted);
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
    assert(d.completeBootLatchConfirmed());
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
    gBootRetire = 0; gWakeResult = false;
    OriginalLegacySwapRequest rWakeFail; setupSwap(rWakeFail, &gSurf, 210);
    d.queue = {&rWakeFail}; d.validate(&rWakeFail);
    d.kickSwapQueue();
    assert(!d.transferred && gCompleted.size() == 1 && gCompleted[0] == &rWakeFail &&
           gCompletedTimes[0] == 0 && gRelbufNotifyCalls == 0 && gSwapInfoDispatchCalls == 0);

    // R7-I7: GPU copy failure sets gpuBypassRequest, PM-off parks kick, PM-on takes CPU fallback (no second GPU offer!)
    resetEnv(d, false);
    d.directOn = false; d.directBoot = true; gGpuOfferAccept = true;
    OriginalLegacySwapRequest rGpuFb; setupSwap(rGpuFb, &gSurf, 211);
    d.queue = {&rGpuFb}; d.validate(&rGpuFb);
    gActivateOk = false; // prevent early-retire so rGpuFb stays at queue head for GPU failure fallback
    d.kickSwapQueue();
    gActivateOk = true;
    assert(gGpuOfferCalls == 1 && d.gpuRequest == &rGpuFb && d.transferred && !d.gpuRetired);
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
    assert(d.flip(0x1000u, 1024u, &d.directSlots[0]) == Display::FlipOutcome::NeedsReslot);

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
    assert(d.flip(0x1000u, 1024u, &d.directSlots[0]) == Display::FlipOutcome::Busy);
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
    assert(d.completeBootLatchConfirmed());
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
        assert(d.flip(0x1000u, 1024u, &d.directSlots[0]) == Display::FlipOutcome::Busy);
        assert(d.lastFlipContended && !d.backendOwned);
        __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    }
    else {
        d.displayAwakeConfirmed = false;
        assert(d.flip(0x1000u, 1024u, &d.directSlots[0]) == Display::FlipOutcome::Busy);
        assert(d.lastFlipContended && !d.backendOwned);
    }

    // R8-I6: NeedsReslot preserves 50 ms deadline across retries
    resetEnv(d, true);
    OriginalLegacySwapRequest rI6; setupSwap(rI6, &gSurf, 806);
    d.validate(&rI6);
    d.reslotSince(&rI6, 1000ull);
    gNow = 1000ull + 20000000ull;
    d.deferBackendFlip(&rI6, 0, true);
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
    assert(d.flip(0x20000000u, 400, &d.directSlots[1]) == Display::FlipOutcome::NeedsReslot);
    const int reslot = d.directSlot(&gSurf, &gMem);
    assert(reslot == 1 && d.directSlots[1].mappedBackendGen == d.backendStartedGen && d.directSlots[1].mapGen > 1);
    assert(d.flip(0x20000000u, 400, &d.directSlots[1]) == Display::FlipOutcome::Submitted);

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
    assert(d.flip(0x1000u, 400, &d.directSlots[0]) == Display::FlipOutcome::Busy);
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
    // Wake display -> drainPendingBackendStop() runs ops->stop() safely!
    gB.mmioTrap = false;
    if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    d.applyPowerStateLocked(1);
    assert(gB.stopCalls == stopsBefore + 1 && !d.hasPendingStop());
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
    assert(d.flip(0x20000000u, 400, &d.directSlots[1]) == Display::FlipOutcome::Submitted);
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
    assert(d.flip(0x20000000u, 400, &d.directSlots[1]) == Display::FlipOutcome::Busy);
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
        assert(successor.ensureBackendStarted() == Display::BackendStartStatus::Contended);
        resumeCallback = true;
        latch.join(); replace.join();
        beforeLatchPublication = nullptr;
        assert(!d.latchRequest && !d.backendBootConfirmPending);
        assert(boot ? d.directBoot : d.shownSlot == 1);
        assert(successor.ensureBackendStarted() == Display::BackendStartStatus::Active);
        native_dpu_unregister_backend(&gOps2);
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
    assert(b.ensureBackendStarted() == Display::BackendStartStatus::Contended);
    resumeCallback = true;
    starter.join();
    assert(b.ensureBackendStarted() == Display::BackendStartStatus::Contended);
    const auto activation = a.backendActivationSeq;
    a.directBoot = true; a.shownSlot = -1;
    entered = false; resumeCallback = false;
    std::thread stopper([&] { a.runProductionStopRevoke(); });
    waitUntil(entered);
    assert(b.ensureBackendStarted() == Display::BackendStartStatus::Contended);
    assert(!native_dpu_drain_pending_stops());
    resumeCallback = true;
    stopper.join();
    assert(gB.stopCalls == 1);
    assert(b.ensureBackendStarted() == Display::BackendStartStatus::Active);
    assert(b.backendActivationSeq > activation);
    assert(!enqueuePendingBackendStop(&ops, b.backendStartedGen, activation));
    assert(!b.hasPendingStop());
    native_dpu_unregister_backend(&ops);
    if (!&sheng_display_standby_mmio_ready) return;

    // No live display or display timer is needed to service a deferred stop.
    resetEnv(a, false);
    {
        Display last;
        last.displayAwakeConfirmed = true;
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
    assert(b.ensureBackendStarted() == Display::BackendStartStatus::Contended);
    assert(hasPendingBackendStopFor(&gOps) && !gB2.startCalls);
    resumeCallback = true;
    replace.join();
    afterStopClaim = nullptr;
    assert(b.ensureBackendStarted() == Display::BackendStartStatus::Active);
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
    b.displayAwakeConfirmed = true;
    assert(b.flip(Display::kBootIova, Display::kBootStride) == Display::FlipOutcome::Busy);
    assert(enqueuePendingBackendStop(&gOps, a.backendStartedGen, a.backendActivationSeq));
    assert(b.flip(Display::kBootIova, Display::kBootStride) == Display::FlipOutcome::Busy);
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
    assert(b.flip(Display::kBootIova, Display::kBootStride) == Display::FlipOutcome::Busy);
    assert(b.flip(0x20000000, 400, &b.directSlots[1]) == Display::FlipOutcome::Busy);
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
    assert(b.flip(0x20000000, 400, &b.directSlots[1], &r) != Display::FlipOutcome::Submitted);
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
    d.shownSlot = -1; d.directBoot = true;
    d.directPages = pages; d.mdp = mdp; d.bootMapping = &gBootMem.mapObj;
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
    assert(direct.directToBoot() == Display::BootTransition::Deferred);
    gB.latched = true; direct.latchTick();
    assert(direct.bootScanoutCurrent() && gB.routed && ctlFetchPipeActive == kVigFetchMask);
    native_dpu_unregister_backend(&gOps);
    if (!&sheng_display_standby_mmio_ready) bkStop(&gB);
    assert(gB.stopCalls == 1 && gRoutingDetached && !ctlFetchPipeActive);

    copy.directOn = false; copy.directBoot = true; copy.shownSlot = -1;
    copy.mdp = nullptr; copy.latchTimer = nullptr; copy.bootMapping = direct.bootMapping;
    const bool current = copy.bootScanoutCurrent();
    OriginalLegacySwapRequest r, next;
    setupSwap(r, &gSurf, 816);
    copy.queue = {&r}; copy.validate(&r); copy.kickSwapQueue();
    assert(!current && !gFillCalls && !gCopyCalls && !gGpuOfferCalls && !ctlFetchPipeActive);
    assert(gCompleted.size() == 1 && gCompleted[0] == &r && !gCompletedTimes[0]);
    assert(!gRelbufNotifyCalls && !gSwapInfoDispatchCalls && !copy.transferred && !gBootWriter);

    // Copy-only displays cannot program the pipes. Wait for a real boot latch.
    assert(native_dpu_register_backend(&gOps2) == 0);
    direct.refreshFrameBackend();
    assert(direct.directToBoot() == Display::BootTransition::Deferred);
    assert(ctlFetchPipeActive == kVigFetchMask && !copy.bootScanoutCurrent());
    gB2.latched = true; direct.latchTick();
    assert(copy.bootScanoutCurrent());
    setupSwap(next, &gSurf, 817);
    copy.queue = {&next}; copy.validate(&next); copy.kickSwapQueue();
    assert(gCopyCalls == 1 && gCompleted.size() == 2 && gCompletedTimes.back());
    assert(!copy.backendActive && gB2.startCalls == 1 && gB2.presentCalls == 1);
    native_dpu_unregister_backend(&gOps2);
    std::puts("PASS copy-only rejects detached routing until a confirmed boot presentation");
}

static void initCopyOnly(Display &d) {
    d.directOn = false; d.directBoot = true; d.shownSlot = -1;
    d.displayAwakeConfirmed = true; d.bootMapping = &gBootMem.mapObj;
    d.mdp = nullptr;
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
    setupSwap(rejected, &gSurf, 826, false);
    b.queue = {&rejected}; b.validate(&rejected); b.kickSwapQueue();
    assert(gCompleted.size() == 2 && gCompleted.back() == &rejected && !gCompletedTimes.back());
    assert(!gBootWriter && !gCopyCalls && gFillCalls == unsigned(prefill));
    if (prefill) {
        assert(gBootContentOwner == a.displayId);
        gB.unlatched = false; gNow += 500000; a.latchTick();
        gB.latched = true; gNow += 500000; a.latchTick();
        assert(gCompleted.back() == &next && gCompletedTimes.back() && gCopyCalls == 1 && gFillCalls == 1);
        native_dpu_unregister_backend(&gOps);
    } else {
        a.snapshotLocked();
        assert(gMem.reads == 100 && gLastBootWriteSubmission != a.slotSubmission);
    }
    gMem.complete(); gMem.release(); gSurf.release();
    std::puts(prefill ? "PASS rejected copy preserves deferred prefill" : "PASS rejected copy preserves snapshot eligibility");
}

static void testDetachDuringCopy(bool direct) {
    Display owner, other{};
    resetEnv(owner);
    assert(owner.directToBoot() == Display::BootTransition::Deferred);
    gB.latched = true; owner.latchTick();
    assert(owner.bootScanoutCurrent() && gB.routed && ctlFetchPipeActive == kVigFetchMask);
    initCopyOnly(other); other.latchTimer = nullptr;
    Display &writer = direct ? owner : other;
    OriginalLegacySwapRequest r; setupSwap(r, &gSurf, 820, false);
    writer.queue = {&r}; writer.validate(&r);
    (direct ? gMem.onMap : gMem.onPrepare) = [&] {
        assert(gBootWriter == writer.displayId && writer.bootScanoutCurrent());
        if (direct) {
            assert(gB.fenceQueryCalls == 1);
            native_dpu_unregister_backend(&gOps);
            if (!&sheng_display_standby_mmio_ready) bkStop(&gB);
        } else owner.runProductionStopRevoke();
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
        a.queue = {&copy}; a.validate(&copy); a.kickSwapQueue();
        assert(a.gpuRetired && a.gpuRequest == &copy && p.swap.offered && !p.swap.delivered);
        assert(gBootWriter == a.displayId && a.refs == 2 && p.refs == 2);
    }
    void blockBlank() {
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
        gGpuOfferAccept = true;
        OriginalLegacySwapRequest copy, blank;
        setupSwap(copy, &gSurf, 814);
        a.queue = {&copy}; a.validate(&copy); a.kickSwapQueue();
        assert(a.gpuRequest == &copy && gBootWriter == a.displayId);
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
    assert(a.directToBoot() == Display::BootTransition::Deferred && flush == 3);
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
    b.bootMapping = &gBootMem.mapObj;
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
        assert(a.flip(mapped.iova, 400, &mapped) == Display::FlipOutcome::Submitted);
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
        assert(d.startProducerSync() && d.fenceTimer == Timer::next && d.loop.adds == 1);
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
    assert(d.directToBoot(&rSleep, Display::BootCaller::Blank) == Display::BootTransition::Failed);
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
    d.suspendedPollArmed = false;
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
    assert(d.flip(slot.iova, 400, &slot, &req) == Display::FlipOutcome::NeedsReslot);
    assert(!gDecoderReady && !gB.presentCalls && !gPendingSubmitSlotMask);
    gDecoderReady = true;
    ++slot.mappedActivationSeq;
    assert(d.flip(slot.iova, 400, &slot, &req) == Display::FlipOutcome::NeedsReslot);
    assert(gDecoderReady && !gB.presentCalls);
    --slot.mappedActivationSeq; ++slot.mappedBackendGen;
    assert(d.flip(slot.iova, 400, &slot, &req) == Display::FlipOutcome::NeedsReslot);
    assert(gDecoderReady && !gB.presentCalls);
    native_dpu_unregister_backend(&ops);
    d.backendActive = false; d.backendOwned = false;
    matchHook = nullptr;
    assert(acquireHook);
    assert(d.flip(0x20000000, 400, &d.directSlots[0]) == Display::FlipOutcome::NeedsReslot);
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
        assert(regsMap.refs == 2 && d.loop.adds == 1);
        d.startDirect();
        assert(d.directPages == pages && d.loop.adds == 1 && regsMap.refs == 2);
        d.shutdownDirect();
        assert(!d.mdpMap && !d.mdp && !d.directPages && !d.directPagesCap && !d.latchTimer);
        assert(!allocatedBytes && !d.loop.adds && regsMap.refs == 1 && !timer.refs);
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
        assert(enqueuePendingBackendStop(&slowStopOps, g12, 1));
        std::thread drainer1([]() { (void)drainPendingBackendStops(true); });
        while (!inStop.load(std::memory_order_acquire)) std::this_thread::yield();
        // While drainer1 holds Draining, drainer2 sees Contended and ensureBackendStarted() refuses to start!
        assert(drainPendingBackendStops(true) == DrainStopStatus::Contended);
        d.backendActive = false; d.backendStartedGen = 0;
        assert(d.ensureBackendStarted() == Display::BackendStartStatus::Contended);
        assert(!d.backendActive);
        releaseStop.store(true, std::memory_order_release);
        drainer1.join();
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
        assert(enqueuePendingBackendStop(&shortLivedOps, gShort, 1));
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
        assert(d.flip(0x20000000u, 400, &d.directSlots[1]) == Display::FlipOutcome::NeedsReslot);
        assert(d.regs[Display::kCtlFlush / 4] == 0);
        gUbwcCompanions.clear();

        std::puts("PASS stop claims, reslot cleanup, CPU fence routing, handoff, contention and companion refusal");
    }
}
int main() {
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
