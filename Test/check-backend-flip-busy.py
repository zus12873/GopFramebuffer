#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host regression suite for busy-backend flip deferral, sleep/MMIO readiness, boot-latch
ownership, backend-vs-linear latch confirmation, failed-swap report suppression, cancellation,
backend generation lifecycle, and stale fence wakes."""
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
    extract('    IOReturn collectCompletionReports(uint32_t swapID,', '    // The client\'s async result:'),
]

methods = '\n'.join(hostify(p) for p in parts).replace('IOMobileFramebufferLegacy::completeCurrentSwap()', 'completeCurrentSwap()')
assert 'dsb sy' not in methods

WEAK_SYMS_CPP = r'''
#include <cstdint>
extern "C" volatile uint32_t sheng_system_sleeping = 0;
extern "C" volatile uint32_t gTestMmioReady = 1;
extern "C" bool sheng_display_standby_mmio_ready(void) {
    return __atomic_load_n(&gTestMmioReady, __ATOMIC_ACQUIRE) != 0u;
}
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
static void native_legacy_swap_info_dispatch(void *, const void *blob) {
    ++gSwapInfoDispatches;
    struct Blob { uint32_t id, pad; uint64_t words[5]; };
    gLastSwapInfoTime = static_cast<const Blob *>(blob)->words[0];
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
        else { const bool wb = gPanelBlanked; gPanelBlanked = false; __atomic_store_n(&native_legacy_panel_off, 0u, __ATOMIC_RELEASE); if (wb) sheng_display_standby_notify(false); }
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
    d = Display{};
    d.mdp = d.regs;
    d.latchTimer = d.fenceTimer = &d.timer;
    d.bootMapping = &gBootMap;
    d.backendActive = true;
    d.backendGen = __atomic_load_n(&gDpuBackendGen, __ATOMIC_ACQUIRE);
    d.displayAwakeConfirmed = true;
    d.directOn = true; d.directBoot = false;
    d.shownSlot = 0;
    d.directSlots[0].iova = 0x13000000;
    d.directSlots[1].iova = 0x14000000;
    d.directSlots[1].memory = &gMem;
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
    gDpuBackendOps = &gOps;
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

static void testFlipOutcomes() {
    Display d; setup(d);
    d.shownStride = 400;
    assert(d.flip(0x14000000, 400, &d.directSlots[1]) == Display::FlipOutcome::Submitted);
    assert(d.backendOwned && d.lastFlipUsedBackend && !linearWrites(d));
    // busy refusal: Busy, stride restored, no linear write
    gB.unlatched = true; d.shownStride = 400;
    assert(d.flip(0x14000000, 512, &d.directSlots[1]) == Display::FlipOutcome::Busy);
    assert(d.shownStride == 400 && !linearWrites(d));
    // unsupported UBWC after ownership: Unsubmitted, stride restored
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
    // never owned, unsupported UBWC: Unsubmitted, stride restored
    setup(d); gB.supported = false; d.shownStride = 400;
    d.directSlots[1].ubwc.active = true; d.directSlots[1].ubwc.pixelPitch = 512;
    assert(d.flip(0x14000000, 512, &d.directSlots[1]) == Display::FlipOutcome::Unsubmitted);
    assert(d.shownStride == 400 && !linearWrites(d));
    std::puts("PASS flip outcomes");
}

// Blocking 4: Pre-backend linear fallback must NOT query idle bkPoll() or wedge the queue.
static void testLinearFallbackDoesNotWedgeWithIdleBackend() {
    Display d; setup(d);
    gB.supported = false;   // backend active, never owned, refuses unsupported layout -> linear fallback
    queueOne(d, gReqA, &gSurf);
    d.kickSwapQueue();
    assert(linearWrites(d) && !d.latchUsedBackend && d.latchRequest == &gReqA && d.transferred);
    // Hardware clears CTL_FLUSH; bkPoll() would return false because backend has no pending commit!
    d.regs[Display::kCtlFlush / 4] = 0;
    gNow += 2000000;
    d.latchTick();
    assert(gB.pollCalls == 0);
    assert(gCompleted.size() == 1 && gCompleted[0] == &gReqA && d.shownSlot == 1 && !d.transferred);
    assert(gRelbufNotifyCalls == 1 && gSwapInfoDispatches == 1);
    std::puts("PASS pre-backend linear fallback does not query idle backend or wedge");
}

static void testKickOnceBusyAndRetry() {
    Display d; setup(d);
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && d.backendFlipRequest == &gReqA && d.transferred);
    assert(!linearWrites(d) && d.latchRequest == nullptr && gCompleted.empty());
    assert(d.timer.lastUs == 500 && taken(d, &gReqA));
    // stale fence wake while deferred: must not release transferred or re-kick
    unsigned kicks = d.kickCalls;
    d.fenceTick(true);
    d.fenceTick(false);
    assert(d.transferred && d.backendFlipDeferred && d.kickCalls == kicks && !linearWrites(d));
    // still busy: retry re-arms
    d.latchTick();
    assert(d.backendFlipDeferred && d.transferred && !linearWrites(d));
    // backend recovers within budget: submitted, latch polling begins
    gB.unlatched = false; gNow += 5000000;
    unsigned presents = gB.presentCalls;
    d.latchTick();
    assert(gB.presentCalls == presents + 1);
    assert(!d.backendFlipDeferred && d.latchRequest == &gReqA && d.latchUsedBackend && d.pendingSlot == 1 && d.transferred);
    assert(!linearWrites(d) && gCompleted.empty());
    // latch confirmed: retired as shown, normal completion reports sent
    gB.latched = true; gNow += 1000000;
    d.latchTick();
    assert(gCompleted.size() == 1 && gCompleted[0] == &gReqA && d.shownSlot == 1 && !d.transferred);
    assert(gCollectRcs[0] == kIOReturnSuccess && gRelbufNotifyCalls == 1 && gSwapInfoDispatches == 1);
    assert(gLastRelbufTs == gNow && gLastSwapInfoTime == gNow);
    std::puts("PASS kickOnce busy, stale fence wake, retry success, normal completion reports");
}

// Blocking 5: Failed swap suppresses relbuf & SwapInfo notifications and keeps shownSlot intact.
static void testDeadlineBeforeSubmitAndFailedReportSuppression() {
    Display d; setup(d);
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred);
    gB.unlatched = false; gNow += 50000000;   // backend ready only after the 50 ms budget
    unsigned presents = gB.presentCalls;
    d.latchTick();
    assert(gB.presentCalls == presents && !linearWrites(d));
    assert(!d.backendFlipDeferred && gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    assert(gCollectRcs[0] == kIOReturnUnsupported);
    assert(gRelbufNotifyCalls == 0 && gSwapInfoDispatches == 0);
    assert(!d.transferred && !taken(d, &gReqA) && d.latchRequest == nullptr && d.shownSlot == 0);
    assert(!d.slotEvictable(0));
    std::puts("PASS deadline before submit, failed completion reports suppressed, shownSlot protected");
}

static void testTimeoutRetirementDisabled() {
    Display d; setup(d);
    gRetireEnabled = 0;
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred);
    gNow += 60000000;
    d.latchTick();
    assert(!d.backendFlipDeferred && !d.transferred && gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    assert(gRelbufNotifyCalls == 0 && gSwapInfoDispatches == 0);
    std::puts("PASS timeout with retirement disabled does not wedge the queue");
}

// Blocking 1: Non-blocking MMIO readiness gate prevents gated MMIO even when sleeping/panel_off are both 0 (async wake).
static void testGatedMmioTrapAndAsyncWake() {
    Display d; setup(d);
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && taken(d, &gReqA));
    // Simulate async wake window: sheng_system_sleeping==0 and native_legacy_panel_off==0,
    // but standby clocks are STILL gated (gTestMmioReady==0)! Arm MMIO trap on backend.
    sheng_system_sleeping = 0; native_legacy_panel_off = 0;
    gTestMmioReady = 0; gB.mmioTrap = true;
    unsigned waits = gWaitAwakeCalls;
    d.latchTick();   // must NOT call bkCan/bkPresent/bkPoll or waitDisplayAwake()!
    assert(gWaitAwakeCalls == waits && !linearWrites(d));
    assert(!taken(d, &gReqA) && gCompleted.size() == 1 && gCompletedTimes[0] == 0 && !d.transferred);
    // Also test slot latch polling suspended cleanly when clocks gate mid-latch (no MMIO read, no spin!)
    setup(d);
    queueOne(d, gReqA, &gSurf);
    d.kickSwapQueue();
    assert(d.latchRequest == &gReqA && d.latchUsedBackend);
    gTestMmioReady = 0; gB.mmioTrap = true;
    unsigned armsBefore = d.timer.arms;
    d.latchTick();
    assert(d.backendConfirmSuspended && d.timer.arms == armsBefore);
    std::puts("PASS gated-MMIO trap respected during async wake and mid-latch without spinning");
}

// Blocking 2 + Blocking 3 + Important 1: Real blank validation sets native_legacy_panel_off=1;
// deferred blank retry succeeds, waits for hardware latch before setting directBoot/shownSlot=-1,
// resumes WITHOUT extra waitDisplayAwake(), notifies standby, and stops polling during blanking.
static void testBlankValidatedSetsPanelOffAndRetriesCleanly() {
    Display d; setup(d);
    d.backendOwned = true;
    queueOne(d, gBlankReq, nullptr);   // calls d.validate(&gBlankReq, true) -> sets native_legacy_panel_off = 1!
    assert(native_legacy_panel_off == 1 && gPanelBlanked);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && d.backendFlipBoot && d.backendFlipRequest == &gBlankReq);
    assert(d.backendFlipBootCaller == Display::BootCaller::Blank);
    assert(d.transferred && gCompleted.empty() && !d.directBoot && d.shownSlot == 0);
    assert(!d.slotEvictable(0) && gBlankFillCalls == 0 && gStandbyNotifyOff == 0);
    uint64_t since = d.backendFlipSince;
    gNow += 10000000;
    assert(!d.directToBoot(&gBlankReq, Display::BootCaller::Blank));   // preserves 50 ms budget
    assert(d.backendFlipSince == since);
    // Backend becomes ready; retry runs with native_legacy_panel_off == 1 and submits boot flip
    gB.unlatched = false; gNow += 1000000;
    unsigned waitsBeforeRetry = gWaitAwakeCalls;
    d.latchTick();
    // Blocking 3: boot submitted, NOT yet latched -> directBoot STILL false, shownSlot STILL 0 (not evictable!)
    assert(!d.backendFlipDeferred && d.backendBootConfirmPending && !d.directBoot && d.shownSlot == 0);
    assert(!d.slotEvictable(0) && gCompleted.empty() && gBlankFillCalls == 0 && gStandbyNotifyOff == 0);
    // Hardware confirms boot latch -> directBoot=true, shownSlot=-1, blank resumes with ZERO extra waitDisplayAwake()!
    gB.latched = true; gNow += 1000000;
    d.latchTick();
    assert(d.directBoot && d.shownSlot == -1 && !d.backendBootConfirmPending);
    assert(gCompleted.size() == 1 && gCompleted[0] == &gBlankReq && gBlankFillCalls == 1);
    assert(gStandbyNotifyOff == 1 && d.standbyRequested && !d.displayAwakeConfirmed);
    assert(gWaitAwakeCalls == waitsBeforeRetry);   // strict equality: no extra blocking wake call!
    // Important 1: no further polling during blanking
    unsigned armsAfter = d.timer.arms;
    d.latchTick();
    assert(d.timer.arms == armsAfter && gB.pollCalls == 1);
    std::puts("PASS validated blank retries with panel_off=1, waits for boot latch, no extra wake, no blank-loop");
}

// Blocking 3: Superseded deferred boot flip checks queue head BEFORE submitting any boot flip.
static void testBootDeferralSupersededBeforeSubmit() {
    Display d; setup(d);
    d.backendOwned = true;
    queueOne(d, gBlankReq, nullptr);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && d.backendFlipBoot);
    // Replace queue head with a full-screen swap BEFORE boot retry runs
    gReqB = makeReq(&gSurf);
    d.queue.clear(); d.queue.push_back(&gReqB); d.validate(&gReqB, false);
    gB.unlatched = false; gNow += 1000000;
    unsigned presentsBefore = gB.presentCalls;
    d.latchTick();
    // Must NOT have submitted boot flip (only 1 present: the full-screen gReqB!)
    assert(gB.presentCalls == presentsBefore + 1);
    assert(!d.directBoot && !d.backendBootConfirmPending && d.latchRequest == &gReqB && d.pendingSlot == 1);
    assert(std::find(gCompleted.begin(), gCompleted.end(), &gBlankReq) == gCompleted.end());
    std::puts("PASS superseded deferred boot flip abandoned before submitting boot flip");
}

// Blocking 3 + Important 1: Copy boot confirm backs off to 2000 us after 50 ms and bounds at 500 ms,
// preserving shownSlot protection without setting directBoot=true.
static void testCopyBootDeferralAndConfirmTimeout() {
    Display d; setup(d);
    d.backendOwned = true;
    d.slotForSurface = -1;
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && d.backendFlipBoot && d.backendFlipBootCaller == Display::BootCaller::Copy);
    // Backend accepts boot flip, but hardware never latches it
    gB.unlatched = false; gNow += 1000000;
    d.latchTick();
    assert(d.backendBootConfirmPending && !d.directBoot && d.shownSlot == 0 && d.timer.lastUs == 500);
    // Past 50 ms: backs off to 2000 us
    gNow += 60000000;
    d.latchTick();
    assert(d.backendBootConfirmPending && d.timer.lastUs == 2000 && !d.directBoot && d.shownSlot == 0);
    // Past 500 ms: stops polling, keeps shownSlot protected in unconfirmedSlotMask, fails swap as unshown
    gNow += 500000000;
    unsigned armsBefore = d.timer.arms;
    d.latchTick();
    assert(!d.backendBootConfirmPending && d.backendConfirmSuspended && !d.directBoot && d.shownSlot == 0);
    assert(!d.slotEvictable(0) && (d.unconfirmedSlotMask & 1u) != 0);
    assert(d.timer.arms == armsBefore && gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    assert(gRelbufNotifyCalls == 0 && gSwapInfoDispatches == 0);
    std::puts("PASS copy boot confirm backs off to 2000us, bounds at 500ms, preserves shownSlot");
}

// Important 1: Slot latch timeout backs off to 2000 us (not 150 us) and bounds at 500 ms with slot protection.
static void testSlotLatchTimeoutBackoffAndBoundedRecovery() {
    Display d; setup(d);
    queueOne(d, gReqA, &gSurf);
    d.kickSwapQueue();
    assert(d.latchRequest == &gReqA && d.latchUsedBackend && d.pendingSlot == 1);
    gNow += 60000000;   // > 50 ms, < 500 ms
    d.latchTick();
    assert(d.latchRequest == &gReqA && d.shownSlot == 0 && gCompleted.empty() && d.timer.lastUs == 2000);
    gNow += 500000000;  // > 500 ms recovery deadline
    d.latchTick();
    assert(d.latchRequest == nullptr && d.shownSlot == 0 && !d.slotEvictable(1) && (d.unconfirmedSlotMask & (1u << 1)) != 0);
    assert(gCompleted.size() == 1 && gCompletedTimes[0] == 0 && gRelbufNotifyCalls == 0);
    std::puts("PASS slot latch timeout backs off to 2000us and bounds at 500ms protecting pendingSlot");
}

// Important 2: Cancellation preserves unconfirmed slot protection; backend replacement never polls new backend.
static void testCancelAndBackendReplacementLifecycle() {
    Display d; setup(d);
    queueOne(d, gReqA, &gSurf);
    d.kickSwapQueue();
    assert(d.latchRequest == &gReqA && d.pendingSlot == 1 && d.latchUsedBackend);
    // Cancel while backend commit is unconfirmed -> slot 1 stays protected in unconfirmedSlotMask
    d.cancelSwapsAfterTimeout();
    assert(d.latchRequest == nullptr && d.pendingSlot == -1 && !d.slotEvictable(1));
    assert((d.unconfirmedSlotMask & (1u << 1)) != 0);
    // Backend replacement while a commit is pending: new backend's pollLatched must NEVER be called!
    setup(d);
    queueOne(d, gReqA, &gSurf);
    d.kickSwapQueue();
    assert(d.latchRequest == &gReqA && d.latchUsedBackend);
    __atomic_add_fetch(&gDpuBackendGen, 1ull, __ATOMIC_ACQ_REL);
    gDpuBackendOps = &gOps2;
    gB2.mmioTrap = true;   // would abort if queried!
    d.latchTick();
    assert(gB2.pollCalls == 0 && d.latchRequest == nullptr && !d.slotEvictable(1));
    assert(gCompleted.size() == 1 && gCompletedTimes[0] == 0 && gRelbufNotifyCalls == 0);
    std::puts("PASS cancel preserves unconfirmed slot; backend replacement never polls new backend");
}

// Important 3: Stale fence wake after GPU copy offer must NOT clear transferred or kick queue.
static void testStaleFenceWakeAfterGpuCopyOffer() {
    Display d; setup(d);
    d.directBoot = true;
    d.slotForSurface = -1;
    gGpuOfferAccept = true;
    queueOne(d, gReqA, &gSurf);
    d.kickSwapQueue();
    assert(d.gpuRequest == &gReqA && d.transferred && d.fenceFor == nullptr);
    unsigned kicks = d.kickCalls;
    d.fenceTick(true);
    d.fenceTick(false);
    assert(d.transferred && d.gpuRequest == &gReqA && d.kickCalls == kicks);
    std::puts("PASS stale fence wake after GPU copy offer does not release transferred");
}

// Important 1: Pending boot confirm timer is re-armed when a deferred slot behind it expires.
static void testBootConfirmSurvivesDeferredSlotTimeout() {
    Display d; setup(d);
    d.backendOwned = true;
    // Put an unconfirmed boot commit in flight (e.g. from stop/blank without request)
    assert(!d.directToBoot());
    assert(d.backendBootConfirmPending && !d.directBoot);
    // Queue a slot frame that is deferred behind the unconfirmed boot commit
    queueOne(d, gReqA, &gSurf);
    d.deferBackendFlip(&gReqA, 1, 400);
    // Expire the deferred slot while boot commit is still unlatched
    gNow += 60000000;
    unsigned armsBefore = d.timer.arms;
    d.latchTick();
    assert(!d.backendFlipDeferred && d.backendBootConfirmPending);
    assert(d.timer.arms > armsBefore);   // boot confirm timer was re-armed!
    // Boot commit now latches -> clears backendBootConfirmPending and sets directBoot=true
    gB.latched = true;
    d.latchTick();
    assert(!d.backendBootConfirmPending && d.directBoot && d.shownSlot == -1);
    std::puts("PASS pending boot confirmation timer survives deferred slot timeout");
}

// Blocking 5: Snapshot pin defers failUnshownSwap() and suppresses relbuf/SwapInfo when snapshot ends.
static void testSnapshotDefersFailedRetire() {
    Display d; setup(d);
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred);
    d.shownSlot = 0;
    assert(Display::snapshotPin.begin(0, &gMem));
    gNow += 60000000;
    d.latchTick();
    assert(!d.backendFlipDeferred && gCompleted.empty() && Display::snapshotPin.hasDeferredRetire());
    assert(d.snapshotDeferredFailed && !taken(d, &gReqA));
    const auto rel = Display::snapshotPin.end();
    const bool failed = d.snapshotDeferredFailed; d.snapshotDeferredFailed = false;
    assert(rel.retireRequest == &gReqA && rel.retireTime == 0 && failed);
    assert(d.retireSwap(&gReqA, true, rel.retireTime, failed));
    assert(gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    assert(gCollectRcs[0] == kIOReturnUnsupported && gRelbufNotifyCalls == 0 && gSwapInfoDispatches == 0);
    std::puts("PASS snapshot pin defers failed swap retirement and suppresses completion reports");
}

static void testQueueHeadChangeAndStagedUbwc() {
    Display d; setup(d);
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && taken(d, &gReqA));
    gReqB = makeReq(&gSurf);
    d.queue.clear(); d.queue.push_back(&gReqB); d.validate(&gReqB, false);
    gB.unlatched = false;
    d.latchTick();
    assert(!taken(d, &gReqA) && !d.backendFlipDeferred);
    assert(std::find(gCompleted.begin(), gCompleted.end(), &gReqA) == gCompleted.end());
    assert(d.latchRequest == &gReqB);
    // Staged busy + platform sleep drop
    setup(d);
    queueOne(d, gReqA, &gSurf);
    d.stagedRequest = &gReqA; d.stagedSlot = 1; d.stagedStride = 400; d.stagedReady = true; d.transferred = true;
    d.noteScanTaken(&gReqA, d.directSlots[1].memory);
    gB.unlatched = true;
    d.flipStagedNow();
    assert(d.backendFlipDeferred && d.stagedRequest == nullptr && d.transferred && !linearWrites(d));
    sheng_system_sleeping = 1; unsigned waits = gWaitAwakeCalls;
    d.latchTick();
    assert(!d.backendFlipDeferred && !taken(d, &gReqA) && gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    assert(gWaitAwakeCalls == waits && !linearWrites(d) && gRelbufNotifyCalls == 0);
    // Unsupported UBWC through kickOnce
    setup(d);
    queueOne(d, gReqB, &gSurf);
    d.directSlots[1].ubwc.active = true; d.directSlots[1].ubwc.pixelPitch = 512;
    gB.supported = false; d.shownStride = 400;
    d.kickSwapQueue();
    assert(!linearWrites(d) && d.latchRequest == nullptr && d.shownStride == 400);
    assert(gCompleted.size() == 1 && gCompletedTimes[0] == 0 && !d.transferred && gRelbufNotifyCalls == 0);
    std::puts("PASS queue head change, staged sleep drop, unsupported UBWC unsubmitted");
}

int main() {
    gOps.abiVersion = native_dpu::kBackendAbiVersion;
    gOps.structSize = sizeof(NativeDpuBackendOps);
    gOps.context = &gB;
    gOps.canScanout = bkCan; gOps.present = bkPresent; gOps.pollLatched = bkPoll; gOps.scanoutReleased = bkReleased; gOps.stop = bkStop;
    gOps2 = gOps; gOps2.context = &gB2;
    gDpuBackendOps = &gOps;
    testFlipOutcomes();
    testLinearFallbackDoesNotWedgeWithIdleBackend();
    testKickOnceBusyAndRetry();
    testDeadlineBeforeSubmitAndFailedReportSuppression();
    testTimeoutRetirementDisabled();
    testGatedMmioTrapAndAsyncWake();
    testBlankValidatedSetsPanelOffAndRetriesCleanly();
    testBootDeferralSupersededBeforeSubmit();
    testCopyBootDeferralAndConfirmTimeout();
    testSlotLatchTimeoutBackoffAndBoundedRecovery();
    testCancelAndBackendReplacementLifecycle();
    testStaleFenceWakeAfterGpuCopyOffer();
    testBootConfirmSurvivesDeferredSlotTimeout();
    testSnapshotDefersFailedRetire();
    testQueueHeadChangeAndStagedUbwc();
    return 0;
}
'''

harness = PREFIX + methods + '\n};\n' + SUFFIX
with tempfile.TemporaryDirectory(prefix='gop-backend-flip-busy-') as directory:
    root = Path(directory)
    (root / 'test.cpp').write_text(harness)
    (root / 'weak_syms.cpp').write_text(WEAK_SYMS_CPP)
    cxx = os.environ.get('CXX', 'c++')
    subprocess.run([cxx, '-std=c++17', '-O1', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                    '-I', str(repo), str(root / 'test.cpp'), str(root / 'weak_syms.cpp'),
                    '-o', str(root / 'test')], check=True)
    subprocess.run([str(root / 'test')], check=True)
    subprocess.run([cxx, '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=thread',
                    '-I', str(repo), str(root / 'test.cpp'), str(root / 'weak_syms.cpp'),
                    '-o', str(root / 'test_tsan')], check=True)
    subprocess.run([str(root / 'test_tsan')], check=True)
