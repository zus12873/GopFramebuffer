#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host regression suite for busy-backend flip deferral, sleep/MMIO readiness (both linked and
unlinked fallback), suspended-confirmation recovery, staged-successor coherence, PM-off timer
non-blocking failure, seqlock backend generation publication, boot-latch ownership, linear timeout
protection, failed-swap report suppression, cancellation, and stale fence wakes."""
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

seqlock_code = extract('struct ActiveDpuBackend {', 'extern "C" IOReturn native_legacy_relbuf_notify')

parts = [
    extract('    struct Taken {', '    // M4.8 Component B:'),
    extract('    static inline native_display::ScanReturn scanReturn;', '    // Keep the first successful fence snapshot'),
    extract('    void clearStaged() {', '    void disarmFenceWatch()'),
    extract('    // Outcome of one flip() attempt.', '    static bool validUbwcCoverage('),
    extract('    void fenceTick(bool fromIrq=false) {', '    void advanceStagedFence() {'),
    extract('    void latchTick() {', "    // Back to the boot loader's memory"),
    extract("    // Back to the boot loader's memory", '    bool vsyncWanted() const {'),
    extract('    void kickOnce() {', '    // The GPU client reported'),
    extract('    uint64_t pendingSwapTime;', '#if defined(NATIVE_LEGACY_CANCEL_SWAPS)'),
    extract('    bool cancelSwapsAfterTimeout()', '\n    }\n#endif', '\n    }\n'),
    extract('    IOReturn collectCompletionReports(uint32_t swapID,', "    // The client's async result:"),
]

methods = '\n'.join(hostify(p) for p in parts).replace('IOMobileFramebufferLegacy::completeCurrentSwap()', 'completeCurrentSwap()')
assert 'dsb sy' not in methods

WEAK_SYMS_PRESENT_CPP = r'''
#include <cstdint>
extern "C" volatile uint32_t sheng_system_sleeping = 0;
extern "C" volatile uint32_t gTestMmioReady = 1;
extern "C" bool sheng_display_standby_mmio_ready(void) {
    return __atomic_load_n(&gTestMmioReady, __ATOMIC_ACQUIRE) != 0u;
}
'''

WEAK_SYMS_ABSENT_CPP = r'''
#include <cstdint>
extern "C" volatile uint32_t sheng_system_sleeping = 0;
extern "C" volatile uint32_t gTestMmioReady = 1;
'''

PREFIX = r'''#include "NativeDpuBackend.h"
#include "NativeScanReturn.h"
#include "NativeSnapshotPin.h"
#include "NativeLatchSchedule.h"
#include "NativeTimedPresent.h"
#include <algorithm>
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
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
struct OriginalLegacySwapRequest { unsigned char raw[4096]; const OriginalLegacySwapRequest *next = nullptr; };
struct PE_Video { uint64_t v_baseAddr, v_rowBytes, v_width, v_height, v_depth, v_display, v_rotate; };
struct OSObject {
    const char *cls;
    explicit OSObject(const char *c) : cls(c) {}
    bool metaCast(const char *name) const { return cls && std::strcmp(cls, name) == 0; }
};
struct IOMemoryMap {
    void *va; uint64_t pa; uint64_t len;
    uint64_t getVirtualAddress() const { return reinterpret_cast<uintptr_t>(va); }
    uint64_t getPhysicalAddress() const { return pa; }
    uint64_t getLength() const { return len; }
    void release() {}
};
#define OSSafeReleaseNULL(p) do { if (p) { (p) = nullptr; } } while (0)
struct IOMemoryDescriptor : OSObject {
    void *data; uint64_t len; IOMemoryMap mapped;
    IOMemoryDescriptor(void *d, uint64_t l) : OSObject("IOMemoryDescriptor"), data(d), len(l), mapped{d, 0, l} {}
    uint64_t getLength() const { return len; }
    uint64_t readBytes(uint64_t, void *, uint64_t n) const { return n; }
    IOMemoryMap *map(uint32_t) { mapped = IOMemoryMap{data, 0, len}; return &mapped; }
};
#define OSDynamicCast(Type, expr) (static_cast<Type *>(expr))
struct FakeSurface : OSObject {
    IOMemoryDescriptor *mem; uint64_t w, h, stride, alloc; uint32_t fmt, planes;
    FakeSurface(IOMemoryDescriptor *m, uint64_t ww, uint64_t hh, uint64_t st, uint32_t f)
        : OSObject("IOSurface"), mem(m), w(ww), h(hh), stride(st), alloc(m->len), fmt(f), planes(0) {}
};
static IOMemoryDescriptor *native_legacy_surface_descriptor(OSObject *o) { return static_cast<FakeSurface *>(o)->mem; }
static uint64_t native_legacy_surface_width(OSObject *o) { return static_cast<FakeSurface *>(o)->w; }
static uint64_t native_legacy_surface_height(OSObject *o) { return static_cast<FakeSurface *>(o)->h; }
static uint64_t native_legacy_surface_stride(OSObject *o) { return static_cast<FakeSurface *>(o)->stride; }
static uint64_t native_legacy_surface_allocation(OSObject *o) { return static_cast<FakeSurface *>(o)->alloc; }
static uint32_t native_legacy_surface_format(OSObject *o) { return static_cast<FakeSurface *>(o)->fmt; }
static uint32_t native_legacy_surface_planes(OSObject *o) { return static_cast<FakeSurface *>(o)->planes; }
static inline bool nativeBgra(uint32_t f, uint32_t p) { return (f == 0x42475241U && !p) || (f == 0x26424741U && p <= 1); }
static inline bool nativeHalf(uint32_t f, uint32_t p) { return f == 0x52476841U && !p; }
static inline bool nativeScanoutFormat(uint32_t f, uint32_t p) { return nativeBgra(f, p) || nativeHalf(f, p); }
static inline bool native_legacy_is_full_rect(const uint32_t *r, uint32_t w, uint32_t h) { return r[0] == 0 && r[1] == 0 && r[2] == w && r[3] == h; }
static inline bool native_legacy_rect_in_bounds(const uint32_t *, uint64_t, uint64_t) { return true; }
static inline bool native_legacy_surface_bounds(uint32_t, uint32_t, uint64_t, uint64_t, uint64_t) { return true; }
static inline bool native_legacy_surface_bounds_bpp(uint32_t, uint32_t, uint32_t, uint64_t, uint64_t, uint64_t) { return true; }
static uint64_t gNow = 1000000;
static uint64_t mach_absolute_time() { return gNow; }
static uint64_t mach_continuous_time() { return gNow; }
static void absolutetime_to_nanoseconds(uint64_t t, uint64_t *ns) { *ns = t; }
static uint32_t native_legacy_formats[10];
static uint64_t native_legacy_direct[14];
static uint32_t native_legacy_panel_off;
static uint64_t native_legacy_center_half[2];
static uint64_t native_legacy_early_retires;
static uint64_t native_legacy_scan_return[4];
static uint64_t native_legacy_latch_stats[4];
static uint32_t native_legacy_frame_lag[8];
static uint64_t native_legacy_e1_stats[16];
static uint64_t native_legacy_swap_timeouts;
static uint64_t native_legacy_c2_stats[12];
static bool gPanelBlanked = false;
static unsigned gStandbyNotifyOff = 0, gStandbyNotifyOn = 0, gWaitAwakeCalls = 0;
static void sheng_display_standby_notify(bool off) { if (off) ++gStandbyNotifyOff; else ++gStandbyNotifyOn; }
extern "C" volatile uint32_t sheng_system_sleeping __attribute__((weak_import));
extern "C" volatile uint32_t gTestMmioReady;
extern "C" bool sheng_display_standby_mmio_ready(void) __attribute__((weak_import));
static bool gAwake = true;
static bool sheng_display_standby_wait_awake(void) { ++gWaitAwakeCalls; return gAwake; }
static void sheng_dpu_vblank_arm(bool) {}
static void native_legacy_swap_stage(unsigned) {}
static void native_legacy_frame_observed(unsigned, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t) {}
static void native_legacy_frame_colors_observed(const uint32_t *, const uint64_t *, uint64_t) {}
static void native_legacy_copy_timing_observed(uint64_t, uint64_t) {}
static void native_legacy_transfer_observed(IOReturn, const void *, uint64_t) {}
static bool native_legacy_prepare_scanout() { return true; }
static bool gGpuOfferAccept = false;
static bool native_legacy_gpu_offer(void *, IOMemoryDescriptor *, uint64_t, uint32_t, uint32_t, uint32_t) { return gGpuOfferAccept; }
static void flush_dcache64(addr64_t, unsigned, int) {}
static void *IOMallocAligned(size_t, size_t) { return nullptr; }
static bool convertHalfRows(volatile void *, uint64_t, uint64_t, const void *, uint64_t, uint64_t, uint32_t, uint32_t) { return true; }
static bool native_legacy_copy_layout(volatile void *, uint64_t, uint64_t, const void *, uint64_t, uint64_t, uint32_t, uint32_t) { return true; }
static bool native_legacy_copy_pixels(volatile void *, uint64_t, uint64_t, const void *, uint64_t, uint64_t, uint32_t, uint32_t) { return true; }
static uint64_t native_legacy_copy_diff(volatile void *, uint64_t, uint64_t, const void *, uint64_t, uint64_t, uint32_t, uint32_t, void *, bool) { return UINT64_MAX; }
static int native_legacy_blit_scaled(volatile void *, uint64_t, uint64_t, uint32_t, uint32_t, const void *, uint64_t, uint64_t, const uint32_t *, const uint32_t *, int, void *, uint32_t) { return 1; }
static unsigned gBlankFillCalls = 0;
static bool native_legacy_fill_pixels(volatile void *, uint64_t, uint64_t, uint32_t, uint32_t, uint32_t) { ++gBlankFillCalls; return true; }
static void noteSurface(OSObject *, IOMemoryDescriptor *) {}
static void sampleSurfaceDigest(IOMemoryDescriptor *, uint64_t, uint32_t, uint32_t, uint64_t *, uint32_t *, bool *, bool *) {}
static unsigned native_legacy_refresh_hz() { return 120; }
static uint8_t *halfTable() { return nullptr; }
static unsigned gPhase1Writes = 0;
struct Phase1Write { Phase1Write() { ++gPhase1Writes; } };
static uint64_t obsGet(unsigned) { return 0; }
static void obsInc(unsigned, uint64_t = 1) {}
static void obsSet(unsigned, uint64_t) {}
static void confirmObservedLatch(uint64_t) {}
static void gpuTraceEvent(unsigned, unsigned, uint64_t, uint32_t, uint64_t, int, int) {}
enum { GpuTraceDisplayLatch = 0 };
struct IOLock {};
static void IOLockLock(IOLock *) {}
static void IOLockUnlock(IOLock *) {}
static IOLock *gPhase1LatchLock = nullptr;
struct Phase1DisplayLatchRecord { uint64_t latch_confirm_us, flip_submit_us, validated_us, content_hash64; uint32_t content_gen, obs5_frame_id, fence_wait_us; uint16_t vsync_hz; uint8_t slot, flags; };
struct Phase1E1Record { uint64_t flip_submit_us, flush_cleared_us; uint32_t validated_delta_us, fence_start_delta_us, surf_wait_us, global_wait_us, global_target, surf_target0, surf_target1; uint16_t flags, slot; };
static constexpr uint32_t kPhase1LatchRingCap = 32768, kPhase1E1RingCap = 8192;
static Phase1DisplayLatchRecord *gPhase1LatchRing = nullptr;
static Phase1E1Record *gPhase1E1Ring = nullptr;
static uint64_t gPhase1LatchWritten = 0, gPhase1E1Written = 0;
static void IOLog(const char *, ...) {}
static void native_adreno_disarm_display_watch() {}
static inline void countFormat(unsigned i) { ++native_legacy_formats[i]; }
static void native_legacy_retirement_observed(void *) {}
static unsigned gRelbufNotifyCalls = 0, gSwapInfoDispatches = 0;
static uint64_t gLastRelbufTs = 0, gLastSwapInfoTime = 0;
static IOReturn native_legacy_relbuf_notify(void *, uint32_t, uint64_t t1, uint64_t) {
    ++gRelbufNotifyCalls; gLastRelbufTs = t1; return kIOReturnSuccess;
}
// Minor 2: read SwapInfo words[0] via memcpy (no strict-aliasing cast to an unrelated struct).
static void native_legacy_swap_info_dispatch(void *, const void *blob) {
    ++gSwapInfoDispatches;
    uint64_t word0 = 0;
    std::memcpy(&word0, static_cast<const unsigned char *>(blob) + 8, sizeof(word0));
    gLastSwapInfoTime = word0;
}
static unsigned gRetireEnabled = 1;
static PE_Video gVideo = {};
static int PE_current_console(PE_Video *v) { *v = gVideo; return 0; }
static bool PE_parse_boot_argn(const char *arg, void *out, int) {
    unsigned v = 0;
    if (std::strcmp(arg, "offline-legacy-transfer") == 0 || std::strcmp(arg, "early-retire") == 0) v = 1;
    else if (std::strcmp(arg, "offline-legacy-retire") == 0) v = gRetireEnabled;
    std::memcpy(out, &v, 4);
    return true;
}
struct Backend {
    bool supported = true, unlatched = false, started = true, latched = false, hasPending = false, mmioTrap = false;
    unsigned canCalls = 0, presentCalls = 0, refusedBusy = 0, pollCalls = 0, released = 0, stopCalls = 0;
};
static Backend gB, gB2;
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
// Matches ShengDpu9Backend::dpu9PollLatched(): returns false when idle (!hasPending) or still unlatched!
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
static NativeDpuBackendOps gOps = {}, gOps2 = {};
static const NativeDpuBackendOps *gDpuBackendOps = nullptr;
static volatile uint64_t gDpuBackendGen = 1;
static volatile uint64_t gDpuBackendSeq = 0;
''' + seqlock_code + r'''
static void publishBackend(const NativeDpuBackendOps *ops) {
    __atomic_add_fetch(&gDpuBackendSeq, 1ull, __ATOMIC_ACQ_REL);
    __atomic_store_n(&gDpuBackendOps, ops, __ATOMIC_RELEASE);
    __atomic_add_fetch(&gDpuBackendGen, 1ull, __ATOMIC_RELEASE);
    __atomic_add_fetch(&gDpuBackendSeq, 1ull, __ATOMIC_RELEASE);
}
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
    };
    static constexpr uint32_t kVig[2] = {0x4000, 0x6000}, kCtlFlush = 0x15018, kBootIova = 0xb8000000U, kBootStride = 0x2fa0;
    static constexpr unsigned kDirectSlots = 4;
    uint32_t regs[0x20000 / 4] = {};
    volatile uint32_t *mdp = regs;
    DirectSlot directSlots[kDirectSlots];
    Timer timer;
    Timer *latchTimer = &timer, *fenceTimer = &timer;
    IOMemoryMap *bootMapping = nullptr;
    void *shadow = nullptr; uint64_t shadowBytes = 0; bool shadowValid = false;
    bool primary = true, logicalPM = true, transferred = false, gpuBypass = false, gpuRetired = false;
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
    uint64_t gpuTraceRequest = 0, gpuLength = 0;
    bool stagedReady = false;
    struct E1Snapshot { bool valid; uint32_t globalTarget,surfTarget[2]; uint64_t startUs,surfReadyUs,globalReadyUs; uint16_t flags; } pendingE1 = {}, stagedE1 = {};
    native_timed_present::PeriodEstimator periodEst = {};
    uint64_t measuredPeriod = 0;
    void getDisplayDimensions(uint32_t *w, uint32_t *h) const { *w = 100; *h = 50; }
    const OriginalLegacySwapRequest *pendingSwapRequest() const { return queue.empty() ? nullptr : queue.front(); }
    const OriginalLegacySwapRequest *queuedAfter(const OriginalLegacySwapRequest *r) const { return r ? r->next : nullptr; }
    bool isValidated(const OriginalLegacySwapRequest *r) const { if (!r) return false; for (auto *e : validated) if (e == r) return true; return false; }
    void validate(const OriginalLegacySwapRequest *r, bool isBlank = false) {
        if (isBlank) { gPanelBlanked = true; __atomic_store_n(&native_legacy_panel_off, 1u, __ATOMIC_RELEASE); }
        else { const bool wb = gPanelBlanked; gPanelBlanked = false; if (wb) standbyRequested = false; __atomic_store_n(&native_legacy_panel_off, 0u, __ATOMIC_RELEASE); if (wb) sheng_display_standby_notify(false); resumeSuspendedConfirmation(); }
        for (auto &e : validated) if (!e) { e = r; return; }
    }
    uint64_t traceId(const OriginalLegacySwapRequest *) { return 1; }
    uint64_t validatedMachAt(const OriginalLegacySwapRequest *) const { return 0; }
    static uint64_t nowUs() { return gNow / 1000; }
    void stat(unsigned) {}
    void note(unsigned, int, const OriginalLegacySwapRequest *) {}
    void noteFlipDelay(const OriginalLegacySwapRequest *) {}
    void obsPath(unsigned) {}
    static uint32_t halfOfferFormat() { return 0; }
    bool presentNotDue(const OriginalLegacySwapRequest *) const { return false; }
    int slotForSurface = 1;
    bool slotEvictable(unsigned k) const {
        return !(int(k) == shownSlot || int(k) == pendingSlot || int(k) == stagedSlot ||
                 snapshotPin.isPinnedSlot(int(k)) || (unconfirmedSlotMask & (1u << k)));
    }
    int directSlot(OSObject *, IOMemoryDescriptor *) { return slotForSurface; }
    bool gpuReady = true;
    bool gpuWrote(const OriginalLegacySwapRequest *, const DirectSlot *, E1Snapshot *) { return gpuReady; }
    void armLatchTimer(bool) { ++timer.arms; timer.lastUs = 150; }
    void tryStageNext() {}
    void advanceStagedFence() {}
    void disarmFenceWatch() { fenceWatchArmed = false; }
    bool activateOnlyPendingSwap(const OriginalLegacySwapRequest *r) { return gActivateOk && !queue.empty() && queue.front() == r; }
    unsigned kickCalls = 0;
    void removeValidated(const OriginalLegacySwapRequest *request) {for(unsigned i=0;i<8;++i)if(validated[i]==request){validated[i]=nullptr;validatedAt[i]=0;validatedAtMach[i]=0;traceRequestIds[i]=0;}}
    void kickSwapQueue() {
        ++kickCalls;
        if (kicking) { rekick = true; return; }
        kicking = true;
        do { rekick = false; kickOnce(); } while (rekick && !transferred);
        kicking = false;
    }
'''

SUFFIX = r'''
static std::vector<unsigned char> gBoot(100 * 50 * 4 + 4096, 0);
static IOMemoryMap gBootMap{gBoot.data(), 0xb8000000ULL, gBoot.size()};
static std::vector<unsigned char> gSurfBuf(100 * 50 * 4 + 4096, 0x22);
static IOMemoryDescriptor gMem(gSurfBuf.data(), gSurfBuf.size());
static FakeSurface gSurf(&gMem, 100, 50, 400, 0x42475241U);
static OriginalLegacySwapRequest gReqA, gReqB, gBlankReq;

static OriginalLegacySwapRequest makeReq(OSObject *surface) {
    OriginalLegacySwapRequest r = {};
    OSObject *surfaces[4] = {surface, nullptr, nullptr, nullptr};
    std::memcpy(r.raw + kRequestSurfaces, surfaces, sizeof(surfaces));
    uint32_t rect[4] = {0, 0, 100, 50};
    std::memcpy(r.raw + kRequestRect0, rect, 16);
    std::memcpy(r.raw + kRequestRect1, rect, 16);
    return r;
}

static void setup(Display &d) {
    publishBackend(&gOps);
    d = Display{};
    d.mdp = d.regs;
    d.latchTimer = d.fenceTimer = &d.timer;
    d.bootMapping = &gBootMap;
    d.backendActive = true;
    d.backendStartedGen = loadActiveDpuBackend().gen;
    d.displayAwakeConfirmed = true;
    d.directOn = true; d.directBoot = false;
    d.shownSlot = 0; d.shownStride = 400;
    d.directSlots[0].iova = 0x13000000;
    d.directSlots[1].iova = 0x14000000;
    d.directSlots[1].memory = &gMem;
    d.directSlots[2].iova = 0x15000000;
    d.directSlots[2].memory = &gMem;
    gCompleted.clear(); gCompletedTimes.clear(); gCollectRcs.clear();
    gActivateOk = true; gRetireEnabled = 1; gGpuOfferAccept = false;
    gAwake = true; gPanelBlanked = false; native_legacy_panel_off = 0;
    sheng_system_sleeping = 0; gTestMmioReady = 1;
    gStandbyNotifyOff = 0; gStandbyNotifyOn = 0; gWaitAwakeCalls = 0;
    gBlankFillCalls = 0; gRelbufNotifyCalls = 0; gSwapInfoDispatches = 0;
    gLastRelbufTs = 0; gLastSwapInfoTime = 0;
    gVideo = PE_Video{0xb8000000ULL, 400, 100, 50, 32, 1, 0};
    Display::scanReturn.reset();
    Display::snapshotPin.end();
    gB = {}; gB2 = {};
    gReqA = {}; gReqB = {}; gBlankReq = {};
    gNow = 1000000;
}

static unsigned linearWrites(const Display &d) {
    return d.regs[(Display::kVig[0] + 0x14) / 4] != 0 || d.regs[(Display::kVig[1] + 0x14) / 4] != 0;
}
static void queueOne(Display &d, OriginalLegacySwapRequest &r, OSObject *surface) {
    r = makeReq(surface);
    d.queue.clear(); d.queue.push_back(&r); d.validate(&r, surface == nullptr);
}
static bool taken(Display &d, const OriginalLegacySwapRequest *r) { return d.seqOf(r) != 0; }

static void testFlipOutcomesAndPendingStride() {
    Display d; setup(d);
    d.shownStride = 400;
    // I3: flip() updates pendingStride without prematurely mutating shownStride
    assert(d.flip(0x14000000, 512, &d.directSlots[1]) == Display::FlipOutcome::Submitted);
    assert(d.backendOwned && d.lastFlipUsedBackend && !linearWrites(d));
    assert(d.shownStride == 400 && d.pendingStride == 512);
    // busy refusal: Busy, shownStride untouched, no linear write
    gB.unlatched = true;
    assert(d.flip(0x14000000, 640, &d.directSlots[1]) == Display::FlipOutcome::Busy);
    assert(d.shownStride == 400 && !linearWrites(d));
    // unsupported UBWC after ownership: Unsubmitted, shownStride untouched
    gB.unlatched = false; gB.supported = false;
    d.directSlots[1].ubwc.active = true; d.directSlots[1].ubwc.pixelPitch = 512;
    assert(d.flip(0x14000000, 512, &d.directSlots[1]) == Display::FlipOutcome::Unsubmitted);
    assert(d.shownStride == 400 && !linearWrites(d));
    // unsupported linear layout after ownership: conservative Busy, never linear
    d.directSlots[1].ubwc = {};
    assert(d.flip(0x14000000, 512, &d.directSlots[1]) == Display::FlipOutcome::Busy && !linearWrites(d));
    // backend stopped after ownership: Busy, never linear
    gB.supported = true; d.backendActive = false;
    assert(d.flip(0x14000000, 512, &d.directSlots[1]) == Display::FlipOutcome::Busy && !linearWrites(d));
    // never owned: unsupported layout keeps the legacy linear fallback
    setup(d); gB.supported = false;
    assert(d.flip(0x14000000, 400, &d.directSlots[1]) == Display::FlipOutcome::Submitted);
    assert(linearWrites(d) && !d.lastFlipUsedBackend);
    std::puts("PASS flip outcomes and pendingStride separation");
}

static void testLinearFallbackAndLinearTimeoutProtection() {
    // Blocking 4: Pre-backend linear fallback completes without querying idle backend
    Display d; setup(d);
    gB.supported = false;
    queueOne(d, gReqA, &gSurf);
    d.kickSwapQueue();
    assert(linearWrites(d) && !d.latchUsedBackend && d.latchRequest == &gReqA && d.transferred);
    d.regs[Display::kCtlFlush / 4] = 0;
    gNow += 2000000;
    d.latchTick();
    assert(gB.pollCalls == 0 && gCompleted.size() == 1 && d.shownSlot == 1 && !d.transferred);
    // Important 4: Linear slot with uncleared flush past 50ms must NOT promote unconfirmed slot
    setup(d); gB.supported = false;
    queueOne(d, gReqA, &gSurf);
    d.kickSwapQueue();
    assert(d.regs[Display::kCtlFlush / 4] == 0x3);
    gNow += 60000000;   // > 50 ms, still pending -> 2000 us backoff, NOT promoted!
    d.latchTick();
    assert(d.latchRequest == &gReqA && d.shownSlot == 0 && d.timer.lastUs == 2000 && gCompleted.empty());
    gNow += 500000000;  // > 500 ms -> fails unshown, protects slot 1 in unconfirmedSlotMask!
    d.latchTick();
    assert(d.latchRequest == nullptr && d.shownSlot == 0 && !d.slotEvictable(1) && gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    // Important 4: Linear boot flip with uncleared flush waits for latch before releasing shownSlot
    setup(d); gB.supported = false;
    queueOne(d, gBlankReq, nullptr);
    d.kickSwapQueue();
    assert(d.backendBootConfirmPending && !d.bootConfirmUsedBackend && !d.directBoot && d.shownSlot == 0);
    d.regs[Display::kCtlFlush / 4] = 0;
    d.latchTick();
    assert(!d.backendBootConfirmPending && d.directBoot && d.shownSlot == -1 && gCompleted.size() == 1);
    std::puts("PASS linear fallback, linear timeout protection, and linear boot confirmation");
}

static void testKickOnceBusyAndRetry() {
    Display d; setup(d);
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && d.backendFlipRequest == &gReqA && d.transferred);
    assert(!linearWrites(d) && d.latchRequest == nullptr && gCompleted.empty());
    assert(d.timer.lastUs == 500 && taken(d, &gReqA));
    unsigned kicks = d.kickCalls;
    d.fenceTick(true); d.fenceTick(false);
    assert(d.transferred && d.backendFlipDeferred && d.kickCalls == kicks && !linearWrites(d));
    gB.unlatched = false; gNow += 5000000;
    d.latchTick();
    assert(!d.backendFlipDeferred && d.latchRequest == &gReqA && d.latchUsedBackend && d.pendingSlot == 1);
    gB.latched = true; gNow += 1000000;
    d.latchTick();
    assert(gCompleted.size() == 1 && gCompleted[0] == &gReqA && d.shownSlot == 1 && !d.transferred);
    assert(gCollectRcs[0] == kIOReturnSuccess && gRelbufNotifyCalls == 1 && gSwapInfoDispatches == 1);
    assert(gLastRelbufTs == gNow && gLastSwapInfoTime == gNow);
    std::puts("PASS kickOnce busy, stale fence wake, retry success, normal completion reports");
}

// Blocking 1: Suspended confirmations arm 10 ms non-MMIO poll, resume cleanly on wake, or fail out at 500 ms.
static void testSuspendedConfirmResumesAndNeverWedges() {
    Display d; setup(d);
    queueOne(d, gReqA, &gSurf);
    d.kickSwapQueue();
    assert(d.latchRequest == &gReqA && d.latchUsedBackend);
    // Gate MMIO (both symbol-present and fallback paths)
    if (&sheng_display_standby_mmio_ready) gTestMmioReady = 0;
    else d.panelPowerOff = true;
    gB.mmioTrap = true;
    unsigned armsBefore = d.timer.arms;
    d.latchTick();
    assert(d.backendConfirmSuspended && d.timer.arms == armsBefore + 1 && d.timer.lastUs == 10000);
    // Restore MMIO readiness -> resumeSuspendedConfirmation() + latchTick() completes without wedging!
    gB.mmioTrap = false; gB.latched = true;
    if (&sheng_display_standby_mmio_ready) gTestMmioReady = 1;
    else d.panelPowerOff = false;
    d.resumeSuspendedConfirmation();
    assert(!d.backendConfirmSuspended && d.timer.lastUs == 500);
    d.latchTick();
    assert(gCompleted.size() == 1 && d.shownSlot == 1 && !d.transferred);
    // Also verify suspended confirmation hitting 500 ms deadline while MMIO stays gated fails out cleanly (no wedge, no MMIO)
    setup(d);
    queueOne(d, gReqA, &gSurf);
    d.kickSwapQueue();
    if (&sheng_display_standby_mmio_ready) gTestMmioReady = 0;
    else d.panelPowerOff = true;
    gB.mmioTrap = true;
    gNow += 510000000;
    d.latchTick();
    assert(!d.backendConfirmSuspended && d.latchRequest == nullptr && !d.transferred);
    assert(!d.slotEvictable(1) && gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    std::puts("PASS suspended confirmation resumes on wake and bounds at 500ms without wedging");
}

// Blocking 2: Backend confirmation failure preserves an already-staged fencing successor (no stale stagedReady).
static void testStagedSuccessorCoherentOnConfirmFailure() {
    Display d; setup(d);
    gReqA = makeReq(&gSurf); gReqB = makeReq(&gSurf);
    d.queue.clear(); d.queue.push_back(&gReqA); d.queue.push_back(&gReqB);
    d.validate(&gReqA, false); d.validate(&gReqB, false);
    d.kickSwapQueue();
    assert(d.latchRequest == &gReqA && d.pendingSlot == 1);
    // Stage B as actively fencing (stagedReady == false)
    d.stagedRequest = &gReqB; d.stagedSlot = 2; d.stagedStride = 400; d.stagedReady = false;
    d.noteScanTaken(&gReqB, d.directSlots[2].memory);
    // A hits 500 ms confirmation timeout -> failUnshownSwap(A) must NOT clear transferred or kick B!
    gNow += 510000000;
    unsigned kicksBefore = d.kickCalls;
    d.latchTick();
    assert(gCompleted.size() == 1 && gCompleted[0] == &gReqA && gCompletedTimes[0] == 0);
    assert(d.stagedRequest == &gReqB && !d.stagedReady && d.transferred && d.kickCalls == kicksBefore);
    // B's GPU fence now completes -> flipStagedNow() submits B and clears stagedRequest!
    gB.hasPending = false; gB.unlatched = false;
    d.stagedReady = true;
    d.flipStagedNow();
    assert(d.stagedRequest == nullptr && d.latchRequest == &gReqB && d.pendingSlot == 2);
    gB.latched = true; gNow += 1000000;
    d.latchTick();
    assert(gCompleted.size() == 2 && gCompleted[1] == &gReqB && d.shownSlot == 2 && !d.transferred);
    std::puts("PASS staged successor stays coherent across confirmation failure");
}

// Blocking 3: PM-off timer failure must NOT synchronously kick queued successor into waitDisplayAwake().
static void testPmOffTimerFailureDoesNotCancelStandby() {
    Display d; setup(d);
    gReqA = makeReq(&gSurf); gReqB = makeReq(&gSurf);
    d.queue.clear(); d.queue.push_back(&gReqA); d.queue.push_back(&gReqB);
    d.validate(&gReqA, false); d.validate(&gReqB, false);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && d.backendFlipRequest == &gReqA);
    // PM-off occurs while gReqB is queued behind gReqA
    d.panelPowerOff = true; d.standbyRequested = true; d.displayAwakeConfirmed = false;
    gTestMmioReady = 0; gB.mmioTrap = true;
    unsigned waitsBefore = gWaitAwakeCalls;
    d.latchTick();
    assert(gCompleted.size() == 1 && gCompleted[0] == &gReqA && gCompletedTimes[0] == 0);
    assert(gWaitAwakeCalls == waitsBefore);   // strict: timer failure did NOT call waitDisplayAwake()!
    assert(d.queue.size() == 1 && d.queue.front() == &gReqB && !d.transferred);
    std::puts("PASS PM-off timer failure does not synchronously kick successor or cancel standby");
}

// Blocking 4: Seqlock backend publication and rejection of unstarted replacement backend in flip().
static void testSeqlockBackendReplacementAndUnstartedRejection() {
    Display d; setup(d);
    queueOne(d, gReqA, &gSurf);
    d.kickSwapQueue();
    assert(d.latchRequest == &gReqA && d.latchUsedBackend && d.backendOwned);
    // Seqlock odd-seq guard returns {nullptr, 0}
    __atomic_store_n(&gDpuBackendSeq, 1ull, __ATOMIC_RELEASE);
    const ActiveDpuBackend busyRead = loadActiveDpuBackend();
    assert(busyRead.ops == nullptr && busyRead.gen == 0);
    __atomic_store_n(&gDpuBackendSeq, 2ull, __ATOMIC_RELEASE);
    // Replace backend via seqlock without calling startDirect() on the replacement
    gB2.mmioTrap = true;
    publishBackend(&gOps2);
    // Latch poll must NOT query gB2 (generation mismatch)
    d.latchTick();
    assert(gB2.pollCalls == 0 && d.latchRequest == nullptr && !d.slotEvictable(1));
    // flip() must NOT call present() on unstarted replacement gB2 (gen != backendStartedGen) and must NOT fall back linearly!
    assert(d.flip(0x14000000, 400, &d.directSlots[1]) == Display::FlipOutcome::Busy);
    assert(gB2.presentCalls == 0 && !linearWrites(d));
    std::puts("PASS seqlock backend replacement never polls or presents to unstarted replacement");
}

// Blocking 2 + Blocking 3 + Important 3: Blank pre-fills DRAM, retries with panel_off=1, waits for boot latch, no extra wake.
static void testBlankValidatedRetriesAndPrefills() {
    Display d; setup(d);
    d.backendOwned = true;
    queueOne(d, gBlankReq, nullptr);
    assert(native_legacy_panel_off == 1 && gPanelBlanked);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(gBlankFillCalls == 1);   // I3: pre-filled boot DRAM before boot flip!
    assert(d.backendFlipDeferred && d.backendFlipBoot && !d.directBoot && d.shownSlot == 0);
    gB.unlatched = false; gNow += 1000000;
    unsigned waitsBefore = gWaitAwakeCalls;
    d.latchTick();
    assert(!d.backendFlipDeferred && d.backendBootConfirmPending && !d.directBoot && d.shownSlot == 0);
    gB.latched = true; gNow += 1000000;
    d.latchTick();
    assert(d.directBoot && d.shownSlot == -1 && d.shownStride == Display::kBootStride);
    assert(gCompleted.size() == 1 && gCompleted[0] == &gBlankReq && gStandbyNotifyOff == 1);
    assert(gWaitAwakeCalls == waitsBefore);
    std::puts("PASS validated blank pre-fills DRAM, retries cleanly, waits for latch, no extra wake");
}

// Important 2: SnapshotPin stores deferredFailed and clears it atomically on cancelSwapsAfterTimeout().
static void testSnapshotCancelClearsDeferredFailed() {
    Display d; setup(d);
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    d.shownSlot = 0;
    assert(Display::snapshotPin.begin(0, &gMem));
    gNow += 60000000;
    d.latchTick();
    assert(Display::snapshotPin.hasDeferredRetire() && Display::snapshotPin.deferredFailed);
    // Cancel drops deferredRequest AND deferredFailed together!
    d.cancelSwapsAfterTimeout();
    assert(!Display::snapshotPin.hasDeferredRetire() && !Display::snapshotPin.deferredFailed);
    // Later normal snapshot-deferred retire must NOT inherit failed=true!
    queueOne(d, gReqB, &gSurf);
    assert(Display::snapshotPin.deferRetireIfNeeded(&gReqB, gNow, 0, 1, nullptr, false));
    const auto rel = Display::snapshotPin.end();
    assert(rel.retireRequest == &gReqB && !rel.retireFailed);
    assert(d.retireSwap(&gReqB, true, rel.retireTime, rel.retireFailed));
    assert(gRelbufNotifyCalls == 1 && gSwapInfoDispatches == 1);
    std::puts("PASS snapshot cancellation clears deferredFailed so later normal retires succeed");
}

static void testFallbackReadinessWhenSymbolAbsent() {
    Display d; setup(d);
    if (&sheng_display_standby_mmio_ready) {
        std::puts("PASS readiness symbol present path verified");
        return;
    }
    // Symbol-absent fallback path: sheng_system_sleeping, panelPowerOff, standbyRequested, displayAwakeConfirmed
    assert(d.displayMmioReady());
    sheng_system_sleeping = 1;
    assert(!d.displayMmioReady() && !d.displayAwakeConfirmed);
    sheng_system_sleeping = 0;
    assert(!d.displayMmioReady());   // still false after sleeping clears until waitDisplayAwake() confirms!
    assert(d.waitDisplayAwake() && d.displayMmioReady());
    d.standbyRequested = true;
    assert(!d.displayMmioReady());
    std::puts("PASS readiness symbol-absent fallback path verified");
}

static void testStaleFenceWakeAfterGpuCopyOffer() {
    Display d; setup(d);
    d.directBoot = true; d.slotForSurface = -1; gGpuOfferAccept = true;
    queueOne(d, gReqA, &gSurf);
    d.kickSwapQueue();
    assert(d.gpuRequest == &gReqA && d.transferred && d.fenceFor == nullptr);
    unsigned kicks = d.kickCalls;
    d.fenceTick(true); d.fenceTick(false);
    assert(d.transferred && d.gpuRequest == &gReqA && d.kickCalls == kicks);
    std::puts("PASS stale fence wake after GPU copy offer does not release transferred");
}

static void testBootConfirmSurvivesDeferredSlotTimeout() {
    Display d; setup(d);
    d.backendOwned = true;
    assert(!d.directToBoot());
    assert(d.backendBootConfirmPending && !d.directBoot);
    queueOne(d, gReqA, &gSurf);
    d.deferBackendFlip(&gReqA, 1, 400);
    gNow += 60000000;
    unsigned armsBefore = d.timer.arms;
    d.latchTick();
    assert(!d.backendFlipDeferred && d.backendBootConfirmPending && d.timer.arms > armsBefore);
    gB.latched = true;
    d.latchTick();
    assert(!d.backendBootConfirmPending && d.directBoot && d.shownSlot == -1);
    std::puts("PASS pending boot confirmation timer survives deferred slot timeout");
}

int main() {
    gOps.abiVersion = native_dpu::kBackendAbiVersion;
    gOps.structSize = sizeof(NativeDpuBackendOps);
    gOps.context = &gB;
    gOps.canScanout = bkCan; gOps.present = bkPresent; gOps.pollLatched = bkPoll; gOps.scanoutReleased = bkReleased; gOps.stop = bkStop;
    gOps2 = gOps; gOps2.context = &gB2;
    publishBackend(&gOps);
    testFlipOutcomesAndPendingStride();
    testLinearFallbackAndLinearTimeoutProtection();
    testKickOnceBusyAndRetry();
    testSuspendedConfirmResumesAndNeverWedges();
    testStagedSuccessorCoherentOnConfirmFailure();
    testPmOffTimerFailureDoesNotCancelStandby();
    testSeqlockBackendReplacementAndUnstartedRejection();
    testBlankValidatedRetriesAndPrefills();
    testSnapshotCancelClearsDeferredFailed();
    testFallbackReadinessWhenSymbolAbsent();
    testStaleFenceWakeAfterGpuCopyOffer();
    testBootConfirmSurvivesDeferredSlotTimeout();
    return 0;
}
'''

harness = PREFIX + methods + '\n};\n' + SUFFIX
with tempfile.TemporaryDirectory(prefix='gop-backend-flip-busy-') as directory:
    root = Path(directory)
    (root / 'test.cpp').write_text(harness)
    (root / 'weak_present.cpp').write_text(WEAK_SYMS_PRESENT_CPP)
    (root / 'weak_absent.cpp').write_text(WEAK_SYMS_ABSENT_CPP)
    cxx = os.environ.get('CXX', 'c++')
    # 1. Symbol-present build: ASan/UBSan -Werror
    subprocess.run([cxx, '-std=c++17', '-O1', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                    '-I', str(repo), str(root / 'test.cpp'), str(root / 'weak_present.cpp'),
                    '-o', str(root / 'test_present')], check=True)
    subprocess.run([str(root / 'test_present')], check=True)
    # 2. Symbol-present build: -O2 TSan -Werror
    subprocess.run([cxx, '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=thread',
                    '-I', str(repo), str(root / 'test.cpp'), str(root / 'weak_present.cpp'),
                    '-o', str(root / 'test_tsan')], check=True)
    subprocess.run([str(root / 'test_tsan')], check=True)
    # 3. Symbol-absent fallback build: ASan/UBSan -Werror (sheng_display_standby_mmio_ready unlinked)
    link_flags = ['-Wl,-undefined,dynamic_lookup'] if sys.platform == 'darwin' else []
    subprocess.run([cxx, '-std=c++17', '-O1', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                    '-I', str(repo), str(root / 'test.cpp'), str(root / 'weak_absent.cpp'),
                    *link_flags, '-o', str(root / 'test_absent')], check=True)
    subprocess.run([str(root / 'test_absent')], check=True)
