#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
from pathlib import Path
import os, subprocess, sys, tempfile
repo = Path(__file__).resolve().parents[1]
source = Path(sys.argv[1]) if len(sys.argv) > 1 else repo / 'NativeLegacyDisplay.cpp'
text = source.read_text()
def extract(start_marker, end_marker):
    s = text.index(start_marker)
    e = text.index(end_marker, s)
    return text[s:e]
def hostify(body):
    body = body.replace('__asm__ volatile("dsb sy" ::: "memory");', '')
    body = body.replace('__asm__ volatile("isb\\n\\tmrs %0, cntpct_el0":"=r"(copyStart));', 'copyStart = 1;')
    body = body.replace('__asm__ volatile("isb\\n\\tmrs %0, cntpct_el0":"=r"(copyEnd));', 'copyEnd = 2;')
    return body
parts = [
    extract('    struct Taken {', '    // M4.8 Component B:'),
    extract('    static inline native_display::ScanReturn scanReturn;', '    // Keep the first successful fence snapshot'),
    extract('    void clearStaged() {', '    void disarmFenceWatch()'),
    extract('    // Outcome of one flip() attempt.', '    static bool validUbwcCoverage('),
    extract('    void fenceTick(bool fromIrq=false) {', '    bool waitDisplayAwake() const {'),
    extract('    bool waitDisplayAwake() const {', '    void advanceStagedFence() {'),
    extract('    void latchTick() {', "    // Back to the boot loader's memory"),
    extract("    // Back to the boot loader's memory", '    bool vsyncWanted() const {'),
    extract('    void kickOnce() {', '    // The GPU client reported'),
    extract('    bool retirementEnabled(', '    bool retireSwap('),
    extract('    bool retireSwap(', '#if defined(NATIVE_LEGACY_CANCEL_SWAPS)'),
]
methods = '\n'.join(hostify(p) for p in parts).replace('IOMobileFramebufferLegacy::completeCurrentSwap()', 'completeCurrentSwap()')
assert 'dsb sy' not in methods
PREFIX = r'''#include "NativeDpuBackend.h"
#include "NativeScanReturn.h"
#include "NativeSnapshotPin.h"
#include "NativeLatchSchedule.h"
#include "NativeTimedPresent.h"
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <vector>
#include <algorithm>
#define NATIVE_LEGACY_MACOS 1
using IOReturn = int32_t;
using addr64_t = uint64_t;
using vm_size_t = size_t;
static constexpr IOReturn kIOReturnSuccess = 0;
static constexpr IOReturn kIOReturnBadArgument = -536870206;
static constexpr IOReturn kIOReturnNoMemory = -536870211;
static constexpr IOReturn kIOReturnNotReady = -536870184;
static constexpr uint32_t kIOMapAnywhere = 1, kIOMapReadOnly = 2, kIOMapCopybackCache = 4;
static constexpr unsigned kRequestRect0 = 17, kRequestRect1 = 81;
static constexpr unsigned kRequestMasks = 1144, kRequestOptions = 1156, kRequestDims = 1168;
static constexpr unsigned kRequestSurfaces = 3336;
static constexpr unsigned kRequestSwapInfoA = 0;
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
static uint32_t native_legacy_swapstat[16];
static uint64_t native_legacy_direct[14];
static uint32_t native_legacy_panel_off;
static uint64_t native_legacy_center_half[2];
static uint64_t native_legacy_early_retires;
static uint64_t native_legacy_scan_return[4];
static uint64_t native_legacy_latch_stats[4];
static uint32_t native_legacy_frame_lag[8];
static uint64_t native_legacy_e1_stats[16];
static bool gPanelBlanked = false;
static unsigned gStandbyNotifyOff = 0, gWaitAwakeCalls = 0;
static void sheng_display_standby_notify(bool off) { if (off) ++gStandbyNotifyOff; }
extern "C" volatile uint32_t sheng_system_sleeping __attribute__((weak_import));
volatile uint32_t sheng_system_sleeping = 0;
static bool gAwake = true;
static bool sheng_display_standby_wait_awake(void) { ++gWaitAwakeCalls; return gAwake; }
static void sheng_dpu_vblank_arm(bool) {}
static void native_legacy_swap_stage(unsigned) {}
static void native_legacy_frame_observed(unsigned, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t) {}
static void native_legacy_frame_colors_observed(const uint32_t *, const uint64_t *, uint64_t) {}
static void native_legacy_copy_timing_observed(uint64_t, uint64_t) {}
static void native_legacy_transfer_observed(IOReturn, const void *, uint64_t) {}
static bool native_legacy_prepare_scanout() { return true; }
static bool native_legacy_gpu_offer(void *, IOMemoryDescriptor *, uint64_t, uint32_t, uint32_t, uint32_t) { return false; }
static void flush_dcache64(addr64_t, unsigned, int) {}
static void *IOMallocAligned(size_t, size_t) { return nullptr; }
static bool convertHalfRows(volatile void *, uint64_t, uint64_t, const void *, uint64_t, uint64_t, uint32_t, uint32_t) { return true; }
static bool native_legacy_copy_layout(volatile void *, uint64_t, uint64_t, const void *, uint64_t, uint64_t, uint32_t, uint32_t) { return true; }
static bool native_legacy_copy_pixels(volatile void *, uint64_t, uint64_t, const void *, uint64_t, uint64_t, uint32_t, uint32_t) { return true; }
static uint64_t native_legacy_copy_diff(volatile void *, uint64_t, uint64_t, const void *, uint64_t, uint64_t, uint32_t, uint32_t, void *, bool) { return UINT64_MAX; }
static int native_legacy_blit_scaled(volatile void *, uint64_t, uint64_t, uint32_t, uint32_t, const void *, uint64_t, uint64_t, const uint32_t *, const uint32_t *, int, void *, uint32_t) { return 1; }
static bool native_legacy_fill_pixels(volatile void *, uint64_t, uint64_t, uint32_t, uint32_t, uint32_t) { return true; }
static void noteSurface(OSObject *, IOMemoryDescriptor *) {}
static void sampleSurfaceDigest(IOMemoryDescriptor *, uint64_t, uint32_t, uint32_t, uint64_t *, uint32_t *, bool *, bool *) {}
static unsigned native_legacy_refresh_hz() { return 120; }
static uint8_t *halfTable() { return nullptr; }
static unsigned gPhase1Writes = 0;
struct Phase1Write { Phase1Write() { ++gPhase1Writes; } };
static uint64_t obsGet(unsigned) { return 0; }
static void obsInc(unsigned, uint64_t = 1) {}
static void obsSet(unsigned, uint64_t) {}
static void obsPath(unsigned) {}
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
    bool supported = true, unlatched = false, started = true, latched = true;
    unsigned canCalls = 0, presentCalls = 0, refusedBusy = 0, pollCalls = 0, released = 0;
};
static Backend gB;
static bool bkCan(void *, const native_dpu::LayerDesc *, uint32_t) { ++gB.canCalls; return gB.started && gB.supported; }
static bool bkPresent(void *, const native_dpu::LayerDesc *, uint32_t, bool, uint64_t *) {
    ++gB.presentCalls;
    if (!gB.started) return false;
    if (gB.unlatched) { ++gB.refusedBusy; return false; }
    if (!gB.supported) return false;
    gB.unlatched = true; gB.latched = false;
    return true;
}
static bool bkPoll(void *, uint64_t *) { ++gB.pollCalls; if (!gB.latched) return false; gB.unlatched = false; return true; }
static void bkReleased(void *) { ++gB.released; }
static NativeDpuBackendOps gOps = {};
static const NativeDpuBackendOps *gDpuBackendOps = nullptr;
struct Timer { unsigned arms = 0, lastUs = 0; void cancelTimeout() {} void setTimeoutUS(unsigned us) { ++arms; lastUs = us; } void wakeAtTime(uint64_t) { ++arms; } };
static std::vector<const OriginalLegacySwapRequest *> gCompleted;
static std::vector<uint64_t> gCompletedTimes;
static bool gActivateOk = true;
struct Display {
    uint64_t pendingSwapTime = 0, pendingSwapAbsTime = 0;
    std::vector<const OriginalLegacySwapRequest *> queue;
    void completeCurrentSwap() { gCompleted.push_back(queue.empty() ? nullptr : queue.front()); gCompletedTimes.push_back(pendingSwapTime); if (!queue.empty()) queue.erase(queue.begin()); }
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
    uint64_t gpuTraceRequest = 0, gpuLength = 0;
    bool stagedReady = false;
    struct E1Snapshot { bool valid; uint32_t globalTarget,surfTarget[2]; uint64_t startUs,surfReadyUs,globalReadyUs; uint16_t flags; } pendingE1 = {}, stagedE1 = {};
    native_timed_present::PeriodEstimator periodEst = {};
    uint64_t measuredPeriod = 0;
    void getDisplayDimensions(uint32_t *w, uint32_t *h) const { *w = 100; *h = 50; }
    const OriginalLegacySwapRequest *pendingSwapRequest() const { return queue.empty() ? nullptr : queue.front(); }
    const OriginalLegacySwapRequest *queuedAfter(const OriginalLegacySwapRequest *r) const { return r ? r->next : nullptr; }
    bool isValidated(const OriginalLegacySwapRequest *r) const { if (!r) return false; for (auto *e : validated) if (e == r) return true; return false; }
    void validate(const OriginalLegacySwapRequest *r) { for (auto &e : validated) if (!e) { e = r; return; } }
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
    int directSlot(OSObject *, IOMemoryDescriptor *) { return slotForSurface; }
    bool gpuReady = true;
    bool gpuWrote(const OriginalLegacySwapRequest *, const DirectSlot *, E1Snapshot *) { return gpuReady; }
    void armLatchTimer(bool) { ++timer.arms; }
    void tryStageNext() {}
    void advanceStagedFence() {}
    void disarmFenceWatch() {}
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
SUFFIX = r'''static std::vector<unsigned char> gBoot(100 * 50 * 4 + 4096, 0);
static IOMemoryMap gBootMap{gBoot.data(), 0xb8000000ULL, gBoot.size()};
static std::vector<unsigned char> gSurfBuf(100 * 50 * 4 + 4096, 0x22);
static IOMemoryDescriptor gMem(gSurfBuf.data(), gSurfBuf.size());
static FakeSurface gSurf(&gMem, 100, 50, 400, 0x42475241U);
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
    d.directOn = true; d.directBoot = false;
    d.directSlots[1].iova = 0x14000000;
    d.directSlots[1].memory = &gMem;
    gCompleted.clear(); gCompletedTimes.clear(); gActivateOk = true; gRetireEnabled = 1;
    gAwake = true; native_legacy_panel_off = 0; gStandbyNotifyOff = 0;
    gVideo = PE_Video{0xb8000000ULL, 400, 100, 50, 32, 1, 0};
    Display::scanReturn.reset();
    gB = {};
}
static void keepUnused() { (void)kRequestMasks; (void)kRequestOptions; (void)kRequestDims; (void)native_legacy_swapstat; (void)gPanelBlanked; obsPath(0); (void)&makeReq; }
static OriginalLegacySwapRequest gReqA, gReqB, gBlankReq;
static unsigned linearWrites(const Display &d) { return d.regs[(Display::kVig[0] + 0x14) / 4] != 0 || d.regs[(Display::kVig[1] + 0x14) / 4] != 0; }
static void queueOne(Display &d, OriginalLegacySwapRequest &r, OSObject *surface) {
    r = makeReq(surface);
    d.queue.clear(); d.queue.push_back(&r); d.validate(&r);
}
static void resetAll(Display &d) { setup(d); gReqA = {}; gReqB = {}; gBlankReq = {}; gNow = 1000000; }
static bool taken(Display &d, const OriginalLegacySwapRequest *r) { return d.seqOf(r) != 0; }

static void testFlipOutcomes() {
    Display d; resetAll(d);
    d.shownStride = 400;
    assert(d.flip(0x14000000, 400, &d.directSlots[1]) == Display::FlipOutcome::Submitted && d.backendOwned);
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
    resetAll(d); gB.supported = false;
    assert(d.flip(0x14000000, 400, &d.directSlots[1]) == Display::FlipOutcome::Submitted && linearWrites(d));
    // never owned, unsupported UBWC: Unsubmitted, stride restored
    resetAll(d); gB.supported = false; d.shownStride = 400;
    d.directSlots[1].ubwc.active = true; d.directSlots[1].ubwc.pixelPitch = 512;
    assert(d.flip(0x14000000, 512, &d.directSlots[1]) == Display::FlipOutcome::Unsubmitted);
    assert(d.shownStride == 400 && !linearWrites(d));
    std::puts("PASS flip outcomes");
}

static void testKickOnceBusyAndRetry() {
    Display d; resetAll(d);
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && d.backendFlipRequest == &gReqA && d.transferred);
    assert(!linearWrites(d) && d.latchRequest == nullptr && gCompleted.empty());
    assert(d.timer.lastUs == 500);
    assert(taken(d, &gReqA));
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
    assert(!d.backendFlipDeferred && d.latchRequest == &gReqA && d.pendingSlot == 1 && d.transferred);
    assert(!linearWrites(d) && gCompleted.empty());
    // latch confirmed: retired as shown
    gB.latched = true; gNow += 1000000;
    d.latchTick();
    assert(gCompleted.size() == 1 && gCompleted[0] == &gReqA && d.shownSlot == 1);
    assert(!d.transferred);
    std::puts("PASS kickOnce busy, stale fence wake, retry success");
}

static void testDeadlineBeforeSubmit() {
    Display d; resetAll(d);
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred);
    gB.unlatched = false; gNow += 50000000;   // backend ready only after the 50 ms budget
    unsigned presents = gB.presentCalls;
    d.latchTick();
    assert(gB.presentCalls == presents && !linearWrites(d));
    assert(!d.backendFlipDeferred && gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    assert(!d.transferred && !taken(d, &gReqA) && d.latchRequest == nullptr && d.shownSlot == 0);
    std::puts("PASS deadline checked before submission, failed frame not shown");
}

static void testTimeoutRetirementDisabled() {
    Display d; resetAll(d);
    gRetireEnabled = 0;
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred);
    gNow += 60000000;
    d.latchTick();
    assert(!d.backendFlipDeferred && !d.transferred && gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    std::puts("PASS timeout with retirement disabled does not wedge the queue");
}

static void testSleepDuringDeferral() {
    Display d; resetAll(d);
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && taken(d, &gReqA));
    native_legacy_panel_off = 1; gAwake = false;
    unsigned presents = gB.presentCalls, waits = gWaitAwakeCalls;
    d.latchTick();
    assert(gB.presentCalls == presents && !linearWrites(d));
    assert(gWaitAwakeCalls == waits);            // retry never calls the blocking/standby-cancelling wait
    assert(!taken(d, &gReqA) && gCompleted.size() == 1 && gCompletedTimes[0] == 0 && !d.transferred);
    std::puts("PASS sleep during deferral drops without MMIO or scan tracking");
}

static void testQueueHeadChange() {
    Display d; resetAll(d);
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && taken(d, &gReqA));
    gReqB = makeReq(&gSurf);
    d.queue.clear(); d.queue.push_back(&gReqB); d.validate(&gReqB);
    gB.unlatched = false;
    d.latchTick();
    assert(!taken(d, &gReqA) && !d.backendFlipDeferred);
    // the replacement head was kicked exactly once by the retry and went through the real direct path
    assert(std::find(gCompleted.begin(), gCompleted.end(), &gReqA) == gCompleted.end());
    assert(d.latchRequest == &gReqB || d.backendFlipDeferred);
    std::puts("PASS queue head change abandons the stale request");
}

static void testBlankBootDeferral() {
    Display d; resetAll(d);
    d.backendOwned = true;
    queueOne(d, gBlankReq, nullptr);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && d.backendFlipBoot && d.backendFlipRequest == &gBlankReq);
    assert(d.backendFlipBootCaller == Display::BootCaller::Blank);
    assert(d.transferred && gCompleted.empty() && !d.directBoot && gStandbyNotifyOff == 0);
    uint64_t since = d.backendFlipSince;
    gNow += 10000000;
    assert(!d.directToBoot(&gBlankReq, Display::BootCaller::Blank));   // repeated call keeps the budget
    assert(d.backendFlipSince == since);
    // a stale fence wake does not steal the blank swap
    d.fenceTick(true);
    assert(d.transferred && d.backendFlipDeferred && gCompleted.empty());
    // still busy
    d.latchTick();
    assert(d.backendFlipDeferred && gCompleted.empty() && gStandbyNotifyOff == 0);
    // recovers: boot submitted, blank rerun, retired, standby notified afterwards
    gB.unlatched = false; gNow += 1000000;
    unsigned waits = gWaitAwakeCalls;
    d.latchTick();
    assert(d.directBoot && !d.backendFlipDeferred && gCompleted.size() == 1 && gCompleted[0] == &gBlankReq);
    assert(gStandbyNotifyOff == 1 && !linearWrites(d));
    assert(gWaitAwakeCalls >= waits);
    // boot latch confirmation polling is arranged
    assert(d.backendBootConfirmPending || gB.latched);
    std::puts("PASS blank boot deferral bound to its swap");
}

static void testCopyBootDeferralAndLaterFullscreen() {
    Display d; resetAll(d);
    d.backendOwned = true;
    d.slotForSurface = -1;                          // copy path
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && d.backendFlipBoot && d.backendFlipBootCaller == Display::BootCaller::Copy);
    assert(gCompleted.empty() && d.transferred);
    // budget expiry: failed, not shown, queue released
    gNow += 51000000;
    d.latchTick();
    assert(!d.backendFlipDeferred && gCompleted.size() == 1 && gCompletedTimes[0] == 0 && !d.transferred);
    assert(!linearWrites(d));
    std::puts("PASS copy boot deferral timeout");
}

static void testLatchTimeoutKeepsPending() {
    Display d; resetAll(d);
    queueOne(d, gReqA, &gSurf);
    d.kickSwapQueue();
    assert(d.latchRequest == &gReqA && d.pendingSlot == 1);
    gB.latched = false; gB.unlatched = true;
    gNow += 60000000;
    d.latchTick();
    assert(d.latchRequest == &gReqA && d.shownSlot == 0 && gCompleted.empty() && d.transferred);
    gB.latched = true;
    d.latchTick();
    assert(gCompleted.size() == 1 && d.shownSlot == 1);
    std::puts("PASS latch timeout does not promote an unconfirmed backend commit");
}

static void testStagedBusyAndUbwcKick() {
    Display d; resetAll(d);
    queueOne(d, gReqA, &gSurf);
    d.stagedRequest = &gReqA; d.stagedSlot = 1; d.stagedStride = 400; d.stagedReady = true; d.transferred = true;
    d.noteScanTaken(&gReqA, d.directSlots[1].memory);
    gB.unlatched = true;
    d.flipStagedNow();
    assert(d.backendFlipDeferred && d.stagedRequest == nullptr && d.transferred && !linearWrites(d));
    // sleep while staged-deferred: platform sleep flag, read without calling waitDisplayAwake()
    sheng_system_sleeping = 1; unsigned waits2 = gWaitAwakeCalls;
    d.latchTick();
    assert(!d.backendFlipDeferred && !taken(d, &gReqA) && gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    assert(waits2 == gWaitAwakeCalls && !linearWrites(d));
    sheng_system_sleeping = 0;
    assert(gWaitAwakeCalls == waits2 && !linearWrites(d));
    sheng_system_sleeping = 0;
    // UBWC frame the backend does not scan out through kickOnce
    resetAll(d);
    queueOne(d, gReqB, &gSurf);
    d.directSlots[1].ubwc.active = true; d.directSlots[1].ubwc.pixelPitch = 512;
    gB.supported = false; d.shownStride = 400;
    d.kickSwapQueue();
    assert(!linearWrites(d) && d.latchRequest == nullptr && d.shownStride == 400);
    assert(gCompleted.size() == 1 && gCompletedTimes[0] == 0 && !d.transferred);
    std::puts("PASS staged busy deferral, sleep drop, unsupported UBWC unsubmitted");
}

static void testFullscreenSerializedBehindBootDeferral() {
    Display d; resetAll(d);
    d.backendOwned = true;
    queueOne(d, gBlankReq, nullptr);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred && d.backendFlipBoot && d.transferred);
    // blank swap replaced by a full-screen swap while the boot flip is deferred
    gReqB = makeReq(&gSurf);
    d.queue.clear(); d.queue.push_back(&gReqB); d.validate(&gReqB);
    d.kickSwapQueue();
    d.fenceTick(true);
    assert(d.backendFlipDeferred && d.backendFlipBoot && gCompleted.empty() && !linearWrites(d));
    gB.unlatched = false; gNow += 1000000;
    d.latchTick();   // boot flip submitted; the obsolete blank swap is failed, the new head is kicked
    assert(!d.backendFlipBoot && d.directBoot && !linearWrites(d));
    assert(std::find(gCompleted.begin(), gCompleted.end(), &gBlankReq) == gCompleted.end());
    // the boot commit is still unlatched, so the full-screen swap is held by the backend (deferred), never linear
    assert(d.backendFlipDeferred && d.backendFlipRequest == &gReqB && d.transferred);
    gB.latched = true; gNow += 1000000;
    d.latchTick();          // boot latch confirmed
    d.latchTick();          // deferred full-screen swap submitted through the backend
    assert(d.latchRequest == &gReqB && d.pendingSlot == 1 && !d.backendFlipDeferred && !linearWrites(d));
    std::puts("PASS full-screen swap stays serialized behind a deferred boot flip");
}

static void testSnapshotDefersFailedRetire() {
    Display d; resetAll(d);
    queueOne(d, gReqA, &gSurf);
    gB.unlatched = true;
    d.kickSwapQueue();
    assert(d.backendFlipDeferred);
    d.shownSlot = 0;
    assert(Display::snapshotPin.begin(0, &gMem));
    gNow += 60000000;
    d.latchTick();
    assert(!d.backendFlipDeferred && gCompleted.empty() && Display::snapshotPin.hasDeferredRetire());
    assert(!taken(d, &gReqA));
    const auto rel = Display::snapshotPin.end();
    assert(rel.retireRequest == &gReqA && rel.retireTime == 0);
    assert(d.retireSwap(&gReqA, true, rel.retireTime));
    assert(gCompleted.size() == 1 && gCompletedTimes[0] == 0);
    std::puts("PASS snapshot pin defers retirement of a failed unshown swap");
}

static void testBootConfirmPolling() {
    Display d; resetAll(d);
    d.backendOwned = true;
    queueOne(d, gBlankReq, nullptr);
    gB.unlatched = true;
    d.kickSwapQueue();
    gB.unlatched = false; gNow += 1000000;
    d.latchTick();
    assert(d.directBoot && gCompleted.size() == 1);
    assert(d.backendBootConfirmPending && !gB.latched);
    unsigned polls = gB.pollCalls;
    gNow += 60000000;             // beyond 50 ms, still unlatched: polling continues
    d.latchTick();
    assert(gB.pollCalls > polls && d.backendBootConfirmPending);
    gB.latched = true;
    d.latchTick();
    assert(!d.backendBootConfirmPending);
    std::puts("PASS deferred boot flip submission enters backend latch polling");
}

int main() {
    keepUnused();
    gOps.abiVersion = native_dpu::kBackendAbiVersion;
    gOps.structSize = sizeof(NativeDpuBackendOps);
    gOps.canScanout = bkCan; gOps.present = bkPresent; gOps.pollLatched = bkPoll; gOps.scanoutReleased = bkReleased;
    gDpuBackendOps = &gOps;
    testFlipOutcomes();
    testKickOnceBusyAndRetry();
    testDeadlineBeforeSubmit();
    testTimeoutRetirementDisabled();
    testSleepDuringDeferral();
    testQueueHeadChange();
    testBlankBootDeferral();
    testCopyBootDeferralAndLaterFullscreen();
    testLatchTimeoutKeepsPending();
    testStagedBusyAndUbwcKick();
    testFullscreenSerializedBehindBootDeferral();
    testSnapshotDefersFailedRetire();
    testBootConfirmPolling();
    return 0;
}
'''
harness = PREFIX
harness += methods + '\n};\n'
harness += SUFFIX
with tempfile.TemporaryDirectory(prefix='gop-backend-flip-busy-') as directory:
    root = Path(directory)
    (root / 'test.cpp').write_text(harness)
    cxx = os.environ.get('CXX', 'c++')
    subprocess.run([cxx, '-std=c++17', '-O1', '-Wall', '-Wextra', '-Werror', '-Wno-pointer-bool-conversion', '-fsanitize=address,undefined', '-fno-omit-frame-pointer', '-I', str(repo), str(root / 'test.cpp'), '-o', str(root / 'test')], check=True)
    subprocess.run([str(root / 'test')], check=True)
    subprocess.run([cxx, '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror', '-Wno-pointer-bool-conversion', '-fsanitize=thread', '-I', str(repo), str(root / 'test.cpp'), '-o', str(root / 'test_tsan')], check=True)
    subprocess.run([str(root / 'test_tsan')], check=True)
