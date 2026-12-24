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
    '// Writer mutual exclusion for gDpuBackendOps / gDpuBackendGen:',
    'extern "C" volatile uint64_t native_legacy_relbuf_notified')

reg_code = extract(
    'static inline uint32_t captureRetiringScanoutKeysLocked(uint64_t oldGen) {',
    'extern "C" bool native_adreno_scanout_busy(')

parts = [
    extract('    struct Taken {', '    // M4.8 Component B:'),
    extract('    static inline native_display::ScanReturn scanReturn;', '    // Keep the first successful fence snapshot'),
    extract('    void clearStaged() {', '    void disarmFenceWatch()'),
    extract('    // Outcome of one flip() attempt.', '    static bool validUbwcCoverage('),
    extract('    void fenceTick(bool fromIrq=false) {', '    void armLatchTimer('),
    extract('    void recordSlotTimeoutDiagnostics() {', "    // Back to the boot loader's memory"),
    extract("    // Back to the boot loader's memory", '    bool vsyncWanted() const {'),
    extract('    void applyPowerStateLocked(unsigned long ordinal) {', '    IOReturn setPowerState('),
    extract('    void kickOnce() {', '    // The GPU client reported'),
    extract('    uint64_t pendingSwapTime;', '#if defined(NATIVE_LEGACY_CANCEL_SWAPS)'),
    extract('    bool cancelSwapsAfterTimeout()', '\n    }\n#endif', '\n    }\n'),
    extract('    IOReturn collectCompletionReports(uint32_t swapID,', "    // The client's async result:"),
    extract('    void finishGpuSwap(', '    // Hands the pending head'),
]

# Also extract the production stop() revoke body and startDirect() readiness/backend-start body
stop_revoke_body = hostify(extract(
    '            const int prevPendingSlot=d->pendingSlot;',
    '            __atomic_store_n(&gDirectDisplay,nullptr,__ATOMIC_RELEASE);'))

start_direct_body = hostify(extract(
    '        if(!unconfirmedSlotMask){backendOwned=false;backendStartedGen=0;}',
    '        unsigned sfMode=1;'))

methods = '\n'.join(hostify(p) for p in parts).replace('IOMobileFramebufferLegacy::completeCurrentSwap()', 'completeCurrentSwap()')
assert 'dsb sy' not in methods
assert 'dsb sy' not in stop_revoke_body
assert 'dsb sy' not in start_direct_body

WEAK_SYMS_COMMON = r'''
#include <cstdint>
extern "C" volatile uint32_t sheng_system_sleeping = 0;
extern "C" volatile uint32_t gTestMmioReady = 1;
extern "C" volatile uint32_t gStandbyWantOff = 0;
extern "C" volatile uint32_t gStandbyGatesMmio = 0;
extern "C" bool gWakeResult = true, gWakeSetsMmioReady = false;
extern "C" unsigned gWakeCalls = 0, gStandbyOnCalls = 0, gStandbyOffCalls = 0, gScanoutReleasedCalls = 0;
extern "C" uint64_t gScanoutSlots[4] = {};
extern "C" bool sheng_display_standby_wait_awake(void) { ++gWakeCalls; if (gWakeResult && gWakeSetsMmioReady) __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE); return gWakeResult; }
extern "C" void sheng_display_standby_notify(bool wantOff) {
    __atomic_store_n(&gStandbyWantOff, wantOff ? 1u : 0u, __ATOMIC_RELEASE);
    if (wantOff) ++gStandbyOnCalls; else ++gStandbyOffCalls;
}
extern "C" void sheng_dpu_vblank_arm(bool) {}
extern "C" void native_dpu_set_scanout_slot(unsigned slot, uint64_t val) { if (slot < 4) gScanoutSlots[slot] = val; }
extern "C" void native_adreno_disarm_display_watch(void) {}
extern "C" void native_adreno_scanout_released(void) { __atomic_fetch_add(&gScanoutReleasedCalls, 1u, __ATOMIC_RELAXED); }
'''

WEAK_SYMS_PRESENT_CPP = WEAK_SYMS_COMMON + r'''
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
static constexpr uint32_t kIOMapAnywhere = 1, kIOMapReadOnly = 2, kIOMapCopybackCache = 4;
static constexpr unsigned kRequestRect0 = 17, kRequestRect1 = 81;
static constexpr unsigned kRequestDropReasons = 1136;
static constexpr unsigned kRequestSurfaces = 3336;
static constexpr unsigned kRequestSwapInfoA = 0, kRequestSwapInfoB = 8;
static constexpr uint32_t NGP_BGRX8888 = 0;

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
    IOMemoryMap mapObj;
    uint64_t len = 100 * 50 * 4;
    IOMemoryDescriptor() { cls = "IOMemoryDescriptor"; }
    uint64_t getLength() const { return len; }
    IOMemoryMap *createMappingInTask(void *, uint64_t, uint32_t) { mapObj.retain(); return &mapObj; }
    IOMemoryMap *map(uint32_t) { mapObj.retain(); return &mapObj; }
    uint64_t readBytes(uint64_t, void *dst, uint64_t n) { std::memset(dst, 0, n); return n; }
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
extern "C" void native_dpu_set_scanout_slot(unsigned slot, uint64_t val) __attribute__((weak_import));
extern "C" void native_adreno_disarm_display_watch(void) __attribute__((weak_import));
extern "C" void native_adreno_scanout_released(void) __attribute__((weak_import));
static uint64_t gNow = 1000000000ull;
static uint64_t mach_absolute_time() { return gNow; }
static uint64_t mach_continuous_time() { return gNow; }
static void absolutetime_to_nanoseconds(uint64_t t, uint64_t *ns) { *ns = t; }
static unsigned gBootTransfer = 1, gBootRetire = 1, gBootSwapInfo = 1, gBootRelbuf = 1;
static bool PE_parse_boot_argn(const char *name, void *out, size_t) {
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
enum { GpuTraceDisplayLatch = 1 };
template <typename... Args> static void gpuTraceEvent(Args...) {}
static void native_legacy_swap_stage(unsigned) {}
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
static bool native_legacy_gpu_offer(void *, IOMemoryDescriptor *, uint64_t, uint32_t, uint32_t, uint32_t) { ++gGpuOfferCalls; return gGpuOfferAccept; }
static bool native_legacy_is_full_rect(const uint32_t r[4], uint32_t w, uint32_t h) { return r[0] == 0 && r[1] == 0 && r[2] == w && r[3] == h; }
static bool native_legacy_surface_bounds(uint32_t, uint32_t, uint64_t, uint64_t, uint64_t) { return true; }
static bool native_legacy_rect_in_bounds(const uint32_t *, uint32_t, uint32_t) { return true; }
static bool native_legacy_surface_bounds_bpp(uint32_t, uint32_t, uint32_t, uint64_t, uint64_t, uint64_t) { return true; }
static uint64_t native_legacy_center_half[2] = {};
static uint64_t native_legacy_early_retires = 0, native_legacy_early_failures = 0;
static void native_legacy_gpu_fallback_observed(int) {}
static void flush_dcache64(addr64_t, unsigned, bool) {}
static const uint8_t *halfTable() { return nullptr; }
static void *IOMallocAligned(vm_size_t, size_t) { return nullptr; }
template <typename... Args> static uint64_t native_legacy_copy_diff(Args...) { ++gCopyCalls; return 100 * 50 * 4; }
static IOMemoryDescriptor *gSurfaceDesc = nullptr;
static uint32_t gSurfaceFormat = 0x42475241u, gSurfaceStride = 400;
static IOMemoryDescriptor *native_legacy_surface_descriptor(OSObject *) { return gSurfaceDesc; }
static uint64_t native_legacy_surface_stride(OSObject *) { return gSurfaceStride; }
static uint64_t native_legacy_surface_allocation(OSObject *) { return 100 * 50 * (gSurfaceFormat == 0x52476841u ? 8u : 4u); }
static uint32_t native_legacy_surface_format(OSObject *) { return gSurfaceFormat; }
static uint32_t native_legacy_surface_planes(OSObject *) { return 1; }
static uint32_t native_legacy_surface_width(OSObject *) { return 100; }
static uint32_t native_legacy_surface_height(OSObject *) { return 50; }
static bool nativeBgra(uint32_t f, uint32_t p) { return f == 0x42475241u && p == 1; }
static bool nativeHalf(uint32_t f, uint32_t p) { return f == 0x52476841u && p <= 1; }
static bool nativeScanoutFormat(uint32_t f, uint32_t p) { return nativeBgra(f, p) || nativeHalf(f, p); }
static bool convertHalfRows(volatile void *, uint64_t, uint64_t, const void *, uint64_t, uint64_t, uint32_t, uint32_t) { return false; }
static void countFormat(unsigned) {}
static uint32_t native_legacy_refresh_hz() { return 120; }
template <typename... Args> static int native_legacy_blit_scaled(Args...) { ++gCopyCalls; return 1; }
struct Phase1Write { Phase1Write() {} };
static void obsInc(unsigned) {}
static void obsSet(unsigned, uint64_t) {}
static uint64_t obsGet(unsigned) { return 0; }
static void confirmObservedLatch(uint64_t) {}
static void sampleSurfaceDigest(IOMemoryDescriptor *, uint32_t, uint32_t, uint32_t, uint64_t *, uint32_t *, bool *, bool *) {}
struct IOLock {};
static void IOLockLock(IOLock *) {}
static void IOLockUnlock(IOLock *) {}
static IOLock *gPhase1LatchLock = nullptr;
struct Phase1DisplayLatchRecord { uint64_t latch_confirm_us, flip_submit_us, validated_us, content_hash64, content_gen, obs5_frame_id, fence_wait_us; uint16_t vsync_hz; uint8_t slot, flags; };
struct Phase1E1Record { uint64_t flip_submit_us, flush_cleared_us; uint32_t validated_delta_us, fence_start_delta_us, surf_wait_us, global_wait_us, global_target, surf_target0, surf_target1; uint16_t flags, slot; };
static constexpr unsigned kPhase1LatchRingCap = 8, kPhase1E1RingCap = 8;
static Phase1DisplayLatchRecord *gPhase1LatchRing = nullptr;
static Phase1E1Record *gPhase1E1Ring = nullptr;
static uint64_t gPhase1LatchWritten = 0, gPhase1E1Written = 0;

struct Backend {
    bool started = true;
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
static void bkStop(void *ctx) { auto *b = static_cast<Backend *>(ctx); assert(!b->mmioTrap); ++b->stopCalls; b->started = false; }
static bool bkScanoutBusy(void *ctx, uint64_t) {
    auto *b = static_cast<Backend *>(ctx);
    ++b->busyCalls;
    return b->busyResult;
}
static bool bkQueryFences(void *ctx, const native_dpu::SurfaceKey *, uint32_t, uint32_t *sub, uint32_t *ret, uint32_t *st) {
    auto *b = static_cast<Backend *>(ctx);
    ++b->fenceQueryCalls;
    *sub = 1; *ret = 1; *st = 0;
    return true;
}
static NativeDpuBackendOps gOps = {}, gOps2 = {};
static const NativeDpuBackendOps *gDpuBackendOps = nullptr;
static std::unordered_map<uint64_t, const void *> gUbwcCompanions;
static bool native_dpu_ubwc_companion_matches(uint64_t anchor, const void *comp, bool cur_active) {
    auto it = gUbwcCompanions.find(anchor);
    if (it == gUbwcCompanions.end()) {
        // No registered companion: absence verified for inactive queries; active UBWC without a
        // modeled registry entry remains compatible for host tests that omit companion setup.
        return cur_active ? true : (comp == nullptr);
    }
    if (!cur_active) return false; // companion exists but caller claims inactive/absent
    return comp == it->second;
}
static volatile uint64_t gDpuBackendGen = 1;
static volatile uint64_t gDpuBackendSeq = 0;
static constexpr unsigned kProtectedScanoutSlots = 4;
static volatile uint64_t gProtectedSlotAnchor[kProtectedScanoutSlots] = {};
static volatile uint64_t gProtectedSlotPhysical[kProtectedScanoutSlots] = {};
static volatile uint32_t gProtectedSlotMask = 0;
static volatile uint32_t gProtectedSlotLiveMask = 0;
static volatile uint64_t gProtectedOwnerDisplayId = 0;
static volatile uint64_t gNextDisplayId = 0;
static volatile uint64_t gPendingSubmitAnchor = 0;
static volatile uint64_t gPendingSubmitPhysical = 0;
static volatile uint64_t gPendingSubmitGen = 0;
static volatile uint64_t gPendingSubmitDisplayId = 0;
static volatile uint32_t gPendingSubmitActive = 0;
static volatile uint32_t gSubmitInFlight = 0;
static constexpr unsigned kRetiringScanoutKeys = 10;
struct RetiringKeyEntry {
    uint64_t key;
    uint64_t ownerDisplayId;
    uint64_t backendGen;
    uint8_t unconfirmed;
};
static RetiringKeyEntry gRetiringKeys[kRetiringScanoutKeys] = {};
static volatile uint32_t gRetiringKeyCount = 0;
static volatile uint32_t gRetiringReaderContended = 0;
enum class PendingStopState : uint8_t { Empty = 0, Pending = 1, Draining = 2 };
struct PendingStopRecord {
    const NativeDpuBackendOps *ops;
    uint64_t gen;
    uint64_t activationSeq;
    PendingStopState state;
};
static constexpr unsigned kMaxPendingStops = 4;
static PendingStopRecord gPendingStops[kMaxPendingStops] = {};
static volatile uint64_t gPendingStopLock = 0;
''' + seqlock_code + '\n' + reg_code + r'''
struct Timer { unsigned arms = 0, lastUs = 0, cancels = 0; void cancelTimeout() { ++cancels; } void setTimeoutUS(unsigned us) { ++arms; lastUs = us; } void wakeAtTime(uint64_t) { ++arms; } };
static std::vector<const OriginalLegacySwapRequest *> gCompleted;
static std::vector<uint64_t> gCompletedTimes;
static std::vector<IOReturn> gCollectRcs;
static bool gActivateOk = true;
struct Display {
    static constexpr size_t kLegacyCurrentSwap = 0;
    static constexpr size_t kLegacySwapInfoTime = 8;
    static constexpr size_t kLegacySwapInfoHeld = 16;
    const OriginalLegacySwapRequest *currentSwapField = nullptr;
    uint64_t legacySwapInfoTimeField = 0;
    uint16_t legacySwapInfoHeldField = 0;
    uint64_t displayId = __atomic_add_fetch(&gNextDisplayId, 1ull, __ATOMIC_RELAXED);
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
    struct DirectSlot {
        OSObject *surface = nullptr;
        IOMemoryDescriptor *memory = nullptr;
        IOMemoryDescriptor *compMemory = nullptr;
        uint32_t iova = 0;
        uint32_t pages = 0;
        uint64_t used = 0, physical = 0, midPhysical = 0, lastPhysical = 0, anchorPhysical = 0;
        native_dpu::UbwcInfo ubwc = {};
        uint64_t mapGen = 0;
        uint64_t mappedBackendGen = 0;
        uint64_t mappedActivationSeq = 0;
    };
    static constexpr uint32_t kVig[2] = {0x4000, 0x6000}, kCtlFlush = 0x15018, kBootIova = 0xb8000000U, kBootStride = 0x2fa0;
    static constexpr unsigned kDirectSlots = 4;
    uint32_t regs[0x20000 / 4] = {};
    volatile uint32_t *mdp = regs;
    DirectSlot directSlots[kDirectSlots];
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
    bool directOn = true, directBoot = false, latchCoarseWake = false, phase1 = false, gopHwVblank = false;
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
    struct E1Snapshot { bool valid; uint32_t globalTarget,surfTarget[2]; uint64_t startUs,surfReadyUs,globalReadyUs; uint16_t flags; } pendingE1 = {}, stagedE1 = {};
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
        else { const bool wb = gPanelBlanked; gPanelBlanked = false; if (!panelPowerOff) { if (wb) standbyRequested = false; __atomic_store_n(&native_legacy_panel_off, 0u, __ATOMIC_RELEASE); if (wb) sheng_display_standby_notify(false); resumeSuspendedConfirmation(); } }
        for (auto &e : validated) if (!e) { e = r; return; }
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
    bool gpuReady = true;
    uint64_t lastFencePhys = 0;
    bool gpuWrote(const OriginalLegacySwapRequest *req, const DirectSlot *slot, E1Snapshot *,
                  IOMemoryDescriptor *cpuSource = nullptr) {
        ++gpuWroteCalls;
        const ActiveDpuBackend b = loadActiveDpuBackend();
        const NativeDpuBackendOps *dpuOps = (backendActive && !b.contended && b.ops && b.gen == backendStartedGen) ? b.ops : nullptr;
        // R11-B5 / M1: Fence the CPU-readable descriptor when provided; still query backend
        // fences when directSlot() returned -1 but cpuSource is set.
        const uint64_t fencePhys = cpuSource ? reinterpret_cast<uint64_t>(cpuSource)
            : (slot ? (slot->compMemory ? reinterpret_cast<uint64_t>(slot->compMemory)
                                       : slot->physical) : 0ull);
        lastFencePhys = fencePhys;
        if (dpuOps && dpuOps->querySurfaceFences && (slot || cpuSource)) {
            native_dpu::SurfaceKey key = {
                cpuSource ? reinterpret_cast<uint64_t>(cpuSource) : slot->physical,
                slot ? slot->midPhysical : 0ull,
                slot ? slot->lastPhysical : 0ull,
                slot ? slot->iova : 0u,
                slot ? slot->pages : 1u, 0u};
            uint32_t sub = 0, ret = 0, st = 0;
            dpuOps->querySurfaceFences(dpuOps->context, &key, 1u, &sub, &ret, &st);
            // Honor the backend query answer instead of ignoring it (R11-M1).
            if (!gpuReady) { fenceFor = req; return false; }
            if (ret < sub) { fenceFor = req; return false; }
        } else if (!gpuReady) {
            fenceFor = req; return false;
        }
        fenceFor = nullptr;
        return true;
    }
    void armLatchTimer(bool) { ++timer.arms; timer.lastUs = 150; }
    void disarmFenceWatch() { fenceWatchArmed = false; }
    bool activateOnlyPendingSwap(const OriginalLegacySwapRequest *r) { return gActivateOk && !queue.empty() && queue.front() == r; }
    unsigned kickCalls = 0;
    void removeValidated(const OriginalLegacySwapRequest *request) {clearReslotBudget(request);for(unsigned i=0;i<8;++i)if(validated[i]==request){validated[i]=nullptr;validatedAt[i]=0;validatedAtMach[i]=0;traceRequestIds[i]=0;}}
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
        const auto rel = snapshotPin.end();
        if (rel.retireRequest) {
            const auto *req = static_cast<const OriginalLegacySwapRequest *>(rel.retireRequest);
            const bool retired = retireSwap(req, true, rel.retireTime, rel.retireFailed);
            if (!retired) removeValidated(req);
            advanceQueueAfterCompletion(req, retired, rel.retireAllowKick);
        } else if (rel.rekick && !transferred) {
            if (canTimerKickNow()) kickSwapQueue();
            else parkPendingKickIfWork();
        }
    }
    void runProductionStopRevoke() {
        Display *d = this;
        static Display *gDirectDisplay = nullptr; (void)gDirectDisplay;
''' + stop_revoke_body + r'''
    }
    void runProductionStartDirectInit() {
''' + start_direct_body + r'''
    }
#include "methods.inc"
};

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

static void resetEnv(Display &d, bool withBackend = true) {
    gNow = 1000000000ull; gWakeResult = true; gWakeSetsMmioReady = false; gWakeCalls = 0; gStandbyOnCalls = 0; gStandbyOffCalls = 0; __atomic_store_n(&gScanoutReleasedCalls, 0u, __ATOMIC_RELAXED);
    __atomic_store_n(&gStandbyWantOff, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gStandbyGatesMmio, 0u, __ATOMIC_RELEASE);
    gPanelBlanked = false;
    __atomic_store_n(&native_legacy_panel_off, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gTestMmioReady, 1u, __ATOMIC_RELEASE);
    gBootTransfer = 1; gBootRetire = 1; gBootSwapInfo = 1; gBootRelbuf = 1; gActivateOk = true;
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
    __atomic_store_n(&gPendingSubmitActive, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gPendingSubmitDisplayId, 0ull, __ATOMIC_RELEASE);
    __atomic_store_n(&gSubmitInFlight, 0u, __ATOMIC_RELEASE);
    for (unsigned i = 0; i < kMaxPendingStops; ++i) gPendingStops[i] = {nullptr, 0, 0, PendingStopState::Empty};
    __atomic_store_n(&gPendingSubmitAnchor, 0ull, __ATOMIC_RELEASE);
    __atomic_store_n(&gPendingSubmitPhysical, 0ull, __ATOMIC_RELEASE);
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
    const uint64_t initGen = withBackend ? __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE) : 0ull;
    for (unsigned i = 0; i < Display::kDirectSlots; ++i) { d.directSlots[i].mappedBackendGen = initGen; d.directSlots[i].mappedActivationSeq = 0; d.directSlots[i].mapGen = i + 1; }
    d.shownSlot = 0; d.shownStride = 400;
    d.displayAwakeConfirmed = true;
    d.backendActive = withBackend;
    d.backendStartedGen = withBackend ? loadActiveDpuBackend().gen : 0;
    d.backendStartedOps = withBackend ? &gOps : nullptr;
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
    resetEnv(d, true);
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
    Display d; resetEnv(d, true);
    d.backendActive = false; d.backendStartedGen = 0; gB.started = false;
    d.unconfirmedSlotMask = (1u << 2);
    OriginalLegacySwapRequest r1; setupSwap(r1, &gSurf, 1);
    d.queue = {&r1}; d.validate(&r1);
    d.regs[Display::kCtlFlush / 4] = 0x3u;
    d.kickSwapQueue();
    assert(d.latchRequest == &r1 && !d.latchUsedBackend && d.pendingSlot == 1);
    gNow += 51000000ull; d.latchTick();
    assert(d.latchRequest == &r1 && d.shownSlot == 0 && d.timer.lastUs == 2000);
    gNow += 500000000ull; d.latchTick();
    assert(!d.latchRequest && d.shownSlot == 0 && (d.unconfirmedSlotMask & (1u << 1)) != 0);
    assert(gCompleted.size() == 1 && gCompletedTimes[0] == 0);

    // Centralized boot-latch confirmation clears unconfirmedSlotMask and bootScanoutUncertain (I3)
    d.directBoot = false; d.shownSlot = 0; d.bootScanoutUncertain = true;
    d.completeBootLatchConfirmed();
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
    d.runProductionStopRevoke();
    assert(gB.stopCalls == 1 && !d.directBoot && gScanoutSlots[1] == 0);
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
    resetEnv(d, true);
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
    resetEnv(d, true);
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
    resetEnv(d, true);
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
    resetEnv(d, true);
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
    resetEnv(d, true);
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
    d.completeBootLatchConfirmed();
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
    assert(d.pendingQueueKick && d.copyWakeTimer.arms > wtBefore && d.copyWakeTimer.lastUs == 10000 && gCompleted.empty());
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
    d.gpuRequest = nullptr; d.transferred = false; d.gpuBypassRequest = &rGpuFb;
    d.applyPowerStateLocked(0);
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
        sawPendingDuringPresent = (__atomic_load_n(&gPendingSubmitActive, __ATOMIC_ACQUIRE) != 0) &&
            (__atomic_load_n(&gPendingSubmitAnchor, __ATOMIC_ACQUIRE) == 0x52000000ull) &&
            (__atomic_load_n(&gPendingSubmitPhysical, __ATOMIC_ACQUIRE) == 0x52000000ull);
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
    assert(__atomic_load_n(&gPendingSubmitActive, __ATOMIC_ACQUIRE) == 0);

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
    d.publishProtectedScanoutState(true);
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

    // R8-I6: NeedsReslot preserves 50 ms deadline in reslotBudgetSince
    resetEnv(d, true);
    OriginalLegacySwapRequest rI6; setupSwap(rI6, &gSurf, 806);
    d.reslotBudgetRequest = &rI6; d.reslotBudgetSince = 1000ull;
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
            std::this_thread::yield(); // unregister unpublished oldGen and entered drainInFlightSubmitGen
        return false;
    };
    assert(native_dpu_register_backend(&unregOps) == 0);
    d.backendActive = true; d.backendStartedGen = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
    d.shownSlot = -1; d.pendingSlot = -1; d.stagedSlot = -1; d.publishProtectedScanoutState();
    d.directSlots[0].memory = &gMem; d.directSlots[0].physical = 0x65000000ull; d.directSlots[0].anchorPhysical = 0x65000000ull;
    d.directSlots[0].mappedBackendGen = d.backendStartedGen;
    assert(d.flip(0x1000u, 400, &d.directSlots[0]) == Display::FlipOutcome::Busy);
    unregThread->join(); delete unregThread; unregThread = nullptr;
    assert(__atomic_load_n(&gPendingSubmitActive, __ATOMIC_ACQUIRE) == 0);
    assert(__atomic_load_n(&gRetiringKeyCount, __ATOMIC_ACQUIRE) == 0);
    assert(!native_dpu_scanout_busy(0x65000000ull));

    // R9-I5: Copy-fallback enforces expired reslotBudgetSince and retirement clears reslotBudgetRequest
    resetEnv(d, false);
    d.directOn = false; d.directBoot = true;
    OriginalLegacySwapRequest rI5; setupSwap(rI5, &gSurf, 905);
    d.queue = {&rI5}; d.validate(&rI5);
    d.reslotBudgetRequest = &rI5; d.reslotBudgetSince = gNow;
    gNow += 60000000ull; // expired before copy fallback!
    d.kickSwapQueue();
    assert(gCopyCalls == 0 && d.reslotBudgetRequest == nullptr && gCompleted.size() == 1 && gCompleted[0] == &rI5 && gCompletedTimes[0] == 0);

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

    // R10-B2 + R10-I5: stop() while asleep defers stop to backendStopPending & gPendingStopOps;
    // drainPendingBackendStop() MUST NOT call ops->stop() while !displayMmioReady(), then calls it on wake!
    resetEnv(d, true);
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
        sawReservationInCanScanout = (__atomic_load_n(&gPendingSubmitActive, __ATOMIC_ACQUIRE) != 0u);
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
    assert(__atomic_load_n(&gPendingSubmitActive, __ATOMIC_ACQUIRE) != 0u); // continuously held!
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
            std::this_thread::yield(); // unregister unpublished oldGen and is draining gSubmitInFlight
        return false;
    };
    assert(native_dpu_register_backend(&refuseOps) == 0);
    d.backendActive = true; d.backendStartedGen = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
    d.directSlots[1].mappedBackendGen = d.backendStartedGen;
    d.directSlots[1].mappedActivationSeq = d.backendActivationSeq = 1;
    assert(d.flip(0x20000000u, 400, &d.directSlots[1]) == Display::FlipOutcome::Busy);
    refuseUnregThread->join(); delete refuseUnregThread; refuseUnregThread = nullptr;
    assert(native_dpu_scanout_busy(0x72000000ull));  // A still protected!
    assert(!native_dpu_scanout_busy(0x73000000ull)); // B's speculative key cleaned up!

    // R10-I3: Expired reslotBudgetSince is enforced BEFORE gpuWrote() (zero gpuWroteCalls)
    resetEnv(d, true);
    OriginalLegacySwapRequest rI3; setupSwap(rI3, &gSurf, 1003);
    d.queue = {&rI3}; d.validate(&rI3);
    d.reslotBudgetRequest = &rI3; d.reslotBudgetSince = gNow;
    gNow += 60000000ull;
    d.kickSwapQueue();
    assert(d.gpuWroteCalls == 0 && d.reslotBudgetRequest == nullptr && gCompleted.size() == 1 && gCompletedTimes[0] == 0);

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

int main() {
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
        const uint64_t gShort = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
        assert(enqueuePendingBackendStop(&shortLivedOps, gShort, 1));
        __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
        if (&sheng_display_standby_mmio_ready) __atomic_store_n(&gTestMmioReady, 0u, __ATOMIC_RELEASE);
        native_dpu_unregister_backend(&shortLivedOps);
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
        d.reslotBudgetRequest = &rReslot; d.reslotBudgetSince = gNow;
        d.fenceFor = &rReslot; d.fenceTarget = 42; d.fenceCaptured = true; d.fenceMemory = &gMem;
        gNow += 60000000ull; // cross 50 ms deadline while fencing after reslot!
        d.kickSwapQueue();
        assert(d.fenceFor == nullptr && d.fenceTarget == 0 && !d.fenceCaptured && d.fenceMemory == nullptr);
        assert(d.reslotBudgetRequest == nullptr && gCompleted.size() == 1 && gCompletedTimes[0] == 0);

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
        dB.publishProtectedScanoutState(false);
        assert(native_dpu_scanout_busy(0x88000000ull)); // Display A's unconfirmed scanout STILL protected!
        assert(native_dpu_scanout_busy(0x89000000ull)); // Display B's pending slot protected!
        // Display B confirms replacement frame -> now A's old retiring key is released!
        dB.shownSlot = 2; dB.pendingSlot = -1;
        dB.publishProtectedScanoutState(true);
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

        std::puts("PASS Round 12 regressions (B1-B6, I1-I8, M1-M2)");
    }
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
