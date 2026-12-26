#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Run NativeLegacyDisplay's actual validateSwap, tryStageNext, and scaled blit paths under ASan/UBSan."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile

repo = Path(sys.argv[1]).resolve().parent if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]
source = Path(sys.argv[1]) if len(sys.argv) > 1 else repo / 'NativeLegacyDisplay.cpp'
text = source.read_text()

# Verify required anchors and preserved color/scaling attributes.
for marker in (
    'uint32_t colorRemapMode=0;',
    'RGBLayer_MinScaleFraction',
    'RGBLayer_MaxScale',
    'native_legacy_blit_scaled(',
    'native_legacy_is_full_rect(',
    'extern "C" bool sheng_display_standby_wait_awake(void) __attribute__((weak_import));',
    'if(!waitDisplayAwake()) {',
    'if(!d->panelPowerOff && !d->standbyRequested && d->displayMmioReady())d->directToBoot(nullptr,BootCaller::Teardown);',
):
    if marker not in text:
        raise SystemExit(f'FAIL: NativeLegacyDisplay.cpp missing expected anchor: {marker!r}')

if 'extern "C" void sheng_display_standby_wait_awake' in text:
    raise SystemExit('FAIL: sheng_display_standby_wait_awake must return bool, not void')
if 'if(&sheng_display_standby_wait_awake)sheng_display_standby_wait_awake();' in text:
    raise SystemExit('FAIL: NativeLegacyDisplay.cpp ignores sheng_display_standby_wait_awake return value')
for site in ('    void flipStagedNow() {', '            d->disarmFenceWatch();\n            const uint32_t beforeBoot=d->scanoutSlotMask();\n            d->mlReleaseReservations();\n            if(!d->panelPowerOff && !d->standbyRequested && d->displayMmioReady())d->directToBoot(nullptr,BootCaller::Teardown);',
             '                if(!waitDisplayAwake()) {\n                    stat(8);note(8,-1,request);\n                    failUnshownSwap(request,false);\n                    return;\n                }\n                const BootTransition bt=directToBoot(request,BootCaller::Blank);',
             '                if(!waitDisplayAwake()) {\n                    failUnshownSwap(request,false);\n                    return;\n                }\n                if(backendStartDeferred && displayMmioReady() &&\n                   ensureBackendStarted()==BackendStartStatus::Active) {\n                    if(ml){releaseFenceForRequest(request);kickSwapQueue();return;}',
             '        if(!waitDisplayAwake()) {\n            failUnshownSwap(request,false);\n            return;\n        }\n        if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}',
             '        if(directOn && !bootPreFilledBlack && !bootScanoutCurrent()) {\n            parkPendingKickIfWork();\n            return;\n        }\n        const BootTransition bt=directToBoot(request,BootCaller::Copy);'):
    if site not in text:
        raise SystemExit(f'FAIL: missing guarded DPU MMIO site: {site!r}')

def extract_method(start_marker, end_marker):
    if start_marker not in text:
        raise SystemExit(f'FAIL: missing {start_marker!r}')
    s = text.index(start_marker)
    if end_marker not in text[s:]:
        raise SystemExit(f'FAIL: missing {end_marker!r} after {start_marker!r}')
    e = text.index(end_marker, s)
    return text[s:e].replace(' override', '')

validate_method = extract_method('    bool validateSwap(', '    // The original slot-188 caller')
stage_method = extract_method('    void tryStageNext() {', '    void armLatchTimer(')
refresh_method = extract_method('    void refreshFrameBackend() {', '\n    }\n') + '\n    }'
boot_guard = extract_method('static uint64_t gScanoutSubmission=', 'static uint64_t gPendingSubmitAnchor[')
boot_method = extract_method('    bool beginBootWrite(', '    bool requestIsBlank(')
kick_method = extract_method('    void kickOnce() {', '    // The GPU client reported')
retire_en_method = extract_method('    bool retirementEnabled(', '    bool retireSwap(')
finish_method = extract_method('    void finishTransfer(', '#if defined(NATIVE_LEGACY_CANCEL_SWAPS)')

# Strip arm64-only inline asm (cntpct_el0 / dsb sy) for portable host execution.
kick_host = (
    kick_method
    .replace('__asm__ volatile("isb\\n\\tmrs %0, cntpct_el0":"=r"(copyStart));', 'copyStart = 1;')
    .replace('__asm__ volatile("isb\\n\\tmrs %0, cntpct_el0":"=r"(copyEnd));', 'copyEnd = 2;')
    .replace('__asm__ volatile("dsb sy" ::: "memory");', '')
)

harness = r'''
#include "NativeLegacyRequest.h"
#include "NativeGOPWire.h"
#include "NativeSnapshotPin.h"
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>

#define NATIVE_LEGACY_MACOS 1

using IOReturn = int32_t;
using addr64_t = uint64_t;
using vm_size_t = size_t;
static constexpr IOReturn kIOReturnSuccess = 0;
static constexpr IOReturn kIOReturnBadArgument = -536870206;
static constexpr IOReturn kIOReturnNoMemory = -536870211;
static constexpr IOReturn kIOReturnNotReady = -536870184;
static constexpr uint32_t kIOMapAnywhere = 1;
static constexpr uint32_t kIOMapReadOnly = 2;
static constexpr uint32_t kIOMapCopybackCache = 4;

static constexpr unsigned kRequestRect0 = 17, kRequestRect1 = 81;
static constexpr unsigned kRequestMasks = 1144, kRequestOptions = 1156, kRequestDims = 1168;
static constexpr unsigned kRequestSurfaces = 3336;

struct OriginalLegacySwapRequest {
    unsigned char raw[4096];
};

struct PE_Video {
    uint64_t v_baseAddr;
    uint64_t v_rowBytes;
    uint64_t v_width;
    uint64_t v_height;
    uint64_t v_depth;
    uint64_t v_display;
    uint64_t v_rotate;
};

struct OSObject {
    const char *cls;
    explicit OSObject(const char *c) : cls(c) {}
    bool metaCast(const char *name) const { return cls && std::strcmp(cls, name) == 0; }
};

struct IOMemoryMap {
    void *va;
    uint64_t pa;
    uint64_t len;
    unsigned releases = 0;
    uint64_t getVirtualAddress() const { return reinterpret_cast<uintptr_t>(va); }
    uint64_t getPhysicalAddress() const { return pa; }
    uint64_t getLength() const { return len; }
    void release() { ++releases; }
};
#define OSSafeReleaseNULL(p) do { if (p) { (p)->release(); (p) = nullptr; } } while (0)

struct IOMemoryDescriptor : OSObject {
    void *data;
    uint64_t len;
    IOMemoryMap mapped;
    uint32_t lastMapOptions = 0;
    unsigned mapCalls = 0;
    IOMemoryDescriptor(void *d, uint64_t l) : OSObject("IOMemoryDescriptor"), data(d), len(l), mapped{d, 0, l, 0} {}
    uint64_t getLength() const { return len; }
    IOMemoryMap *map(uint32_t opts) {
        lastMapOptions = opts;
        ++mapCalls;
        mapped = IOMemoryMap{data, 0, len, 0};
        return &mapped;
    }
    uint64_t readBytes(uint64_t off, void *dst, uint64_t n) const {
        if (off > len || n > len - off) return 0;
        std::memcpy(dst, static_cast<const unsigned char *>(data) + off, static_cast<size_t>(n));
        return n;
    }
};
#define OSDynamicCast(Type, expr) (static_cast<Type *>(expr))

struct FakeSurface : OSObject {
    IOMemoryDescriptor *mem;
    uint64_t w, h, stride, alloc, planeStride = 0;
    uint32_t fmt, planes;
    FakeSurface(IOMemoryDescriptor *m, uint64_t ww, uint64_t hh, uint64_t st, uint64_t al, uint32_t f, uint32_t pl)
        : OSObject("IOSurface"), mem(m), w(ww), h(hh), stride(st), alloc(al), fmt(f), planes(pl) {}
};

static IOMemoryDescriptor *native_legacy_surface_descriptor(OSObject *o) { return static_cast<FakeSurface *>(o)->mem; }
static uint64_t native_legacy_surface_width(OSObject *o) { return static_cast<FakeSurface *>(o)->w; }
static uint64_t native_legacy_surface_height(OSObject *o) { return static_cast<FakeSurface *>(o)->h; }
static uint64_t native_legacy_surface_stride(OSObject *o) { return static_cast<FakeSurface *>(o)->stride; }
static uint64_t native_legacy_surface_allocation(OSObject *o) { return static_cast<FakeSurface *>(o)->alloc; }
static uint32_t native_legacy_surface_format(OSObject *o) { return static_cast<FakeSurface *>(o)->fmt; }
static uint32_t native_legacy_surface_planes(OSObject *o) { return static_cast<FakeSurface *>(o)->planes; }

static uint64_t native_legacy_surface_plane_stride(OSObject *o, uint32_t plane) {
    assert(!plane);
    return static_cast<FakeSurface *>(o)->planeStride;
}
''' + extract_method('static inline uint64_t nativeSurfaceStride(', 'static inline uint8_t nativeReadSurfaceTransfer(') + r'''
static inline bool nativeBgra(uint32_t f, uint32_t p) { return (f == 0x42475241U && !p) || (f == 0x26424741U && p <= 1); }
static inline bool nativeHalf(uint32_t f, uint32_t p) { return f == 0x52476841U && !p; }
static inline bool nativeScanoutFormat(uint32_t f, uint32_t p) { return nativeBgra(f, p) || nativeHalf(f, p); }

static uint32_t native_legacy_formats[10];
static uint32_t native_legacy_swapstat[16];
static uint32_t native_legacy_direct[14];
static uint32_t native_legacy_panel_off;
static uint64_t native_legacy_center_half[2];
static uint64_t native_legacy_early_retires;
static bool gPanelBlanked = false;
static void sheng_display_standby_notify(bool) {}
static bool gStandbyAwake = true;
static bool sheng_display_standby_wait_awake(void) { return gStandbyAwake; }
extern "C" volatile uint32_t sheng_system_sleeping __attribute__((weak_import));
extern "C" bool sheng_display_standby_mmio_ready(void) __attribute__((weak_import));
static void countFormat(unsigned idx) { ++native_legacy_formats[idx]; }

static struct Counters {
    unsigned validateCalls = 0, lastReason = 99;
    bool lastAccepted = false;
    unsigned surfRejectedCalls = 0;
    unsigned flushCalls = 0;
    unsigned gpuOfferCalls = 0;
    unsigned directSlotCalls = 0;
    unsigned directToBootCalls = 0;
    unsigned finishCalls = 0;
    unsigned kickCalls = 0;
    bool retireOk = true;
    unsigned cpuPresentArg = 1;
    unsigned transferCalls = 0;
    IOReturn lastTransferStatus = -1;
    uint64_t lastTransferBytes = 0;
    unsigned gpuWroteCalls = 0;
    bool gpuReady = true;
} gC;

static PE_Video gVideo = {};
static int PE_current_console(PE_Video *v) { *v = gVideo; return 0; }
static bool PE_parse_boot_argn(const char *arg, void *out, int len) {
    assert(len == 4);
    unsigned v = 0;
    if (std::strcmp(arg, "offline-legacy-validate") == 0 ||
        std::strcmp(arg, "offline-legacy-transfer") == 0 ||
        std::strcmp(arg, "early-retire") == 0) v = 1;
    else if (std::strcmp(arg, "offline-legacy-cpu-present") == 0) v = gC.cpuPresentArg;
    else if (std::strcmp(arg, "fb-diff") == 0) v = 0;
    std::memcpy(out, &v, 4);
    return true;
}
static constexpr uint64_t kBackendFlipRetryNs = 50000000ull;
static inline void absolutetime_to_nanoseconds(uint64_t t, uint64_t *ns) { *ns = t; }
static uint64_t mach_absolute_time() { return 123456; }
static void flush_dcache64(addr64_t, unsigned, int phys) { assert(phys == 0); ++gC.flushCalls; }
static bool native_legacy_prepare_scanout() { return true; }
static void native_legacy_swap_stage(unsigned) {}
static void native_legacy_frame_observed(unsigned, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t) {}
static void native_legacy_frame_colors_observed(const uint32_t *, const uint64_t *, uint64_t) {}
static void native_legacy_copy_timing_observed(uint64_t, uint64_t) {}
static void native_legacy_swap_validation_observed(bool ok, unsigned reason, const void *, const void *) {
    ++gC.validateCalls; gC.lastAccepted = ok; gC.lastReason = reason;
}
static void native_legacy_surface_rejected(uint64_t, uint64_t, uint32_t, uint32_t, uint64_t, uint64_t, uint64_t) {
    ++gC.surfRejectedCalls;
}
static void native_legacy_transfer_observed(IOReturn st, const void *, uint64_t bytes) {
    ++gC.transferCalls; gC.lastTransferStatus = st; gC.lastTransferBytes = bytes;
}
static bool native_legacy_gpu_offer(void *, IOMemoryDescriptor *, uint64_t, uint32_t, uint32_t, uint32_t) {
    ++gC.gpuOfferCalls; return false;
}
static void noteSurface(OSObject *, IOMemoryDescriptor *) {}
static uint8_t gHalfLut[32768];
static uint8_t *halfTable() { return gHalfLut; }
static void *IOMallocAligned(size_t, size_t) { return nullptr; }
static bool convertHalfRows(volatile void *, uint64_t, uint64_t, const void *, uint64_t, uint64_t, uint32_t, uint32_t) { return true; }
static void sampleSurfaceDigest(IOMemoryDescriptor *, uint64_t, uint32_t, uint32_t, uint64_t *, uint32_t *, bool *, bool *) {}
struct Phase1Write { Phase1Write() {} ~Phase1Write() {} };
static uint64_t obsGet(unsigned) { return 0; }
static void obsInc(unsigned, uint64_t = 1) {}
static void obsSet(unsigned, uint64_t) {}

''' + boot_guard + r'''
struct Display {
    uint64_t displayId = 1;
    void clearStaged() { stagedSlot = -1; stagedRequest = nullptr; }
    uint32_t dispW = 3048, dispH = 2032;
    IOMemoryMap *bootMapping = nullptr;
    void *shadow = nullptr; uint64_t shadowBytes = 0; bool shadowValid = false;
    bool primary = true, logicalPM = true, transferred = false, gpuRetired = false;
    const OriginalLegacySwapRequest *gpuBypassRequest = nullptr;
    void releaseFenceForRequest(const OriginalLegacySwapRequest *) {}
    uint64_t reslotSince(const OriginalLegacySwapRequest *r) const {
        for (unsigned i = 0; i < 8; ++i) if (r && validated[i] == r) return validatedRetrySince[i];
        return 0;
    }
''' + extract_method('    bool reslotBudgetExpired(', '    const NativeDpuBackendOps *backendStartedOps') + r'''
    bool gpuBypassNext = false;
    uint64_t validatedRetrySince[8] = {};
    bool timedKickDeferred = false;
    bool directOn = true, directBoot = false, gopDirectPipeline = true, phase1 = false;
    int shownSlot = 0, pendingSlot = -1, stagedSlot = -1;
    uint32_t stagedStride = 0;
    const OriginalLegacySwapRequest *validated[8] = {};
    uint64_t validatedAt[8] = {};
    const OriginalLegacySwapRequest *pendingReq = nullptr;
    const OriginalLegacySwapRequest *nextUntaken = nullptr;
    const OriginalLegacySwapRequest *latchRequest = nullptr;
    const OriginalLegacySwapRequest *fenceFor = nullptr;
    const OriginalLegacySwapRequest *stagedRequest = nullptr;
    const OriginalLegacySwapRequest *gpuRequest = nullptr;
    uint64_t gpuTraceRequest = 0, gpuLength = 0, latchStart = 0, obsValidatedUs = 0;
    uint64_t pendingContentHash = 0, pendingFlipSubmitUs = 0;
    uint32_t pendingObs5FrameId = 0, pendingFenceWaitUs = 0, lastFenceWaitUs = 0;
    uint8_t pendingDigestFlags = 0;
    bool stagedReady = false;
    int fakeFenceTimer = 1;
    int *fenceTimer = &fakeFenceTimer;
    struct UbwcInfo { bool active = false; };
    struct DirectSlot { OSObject *surface = nullptr; IOMemoryDescriptor *memory = nullptr; uint32_t iova = 0; uint64_t physical = 0; UbwcInfo ubwc = {}; IOMemoryDescriptor *compMemory = nullptr; uint32_t pages = 0; uint64_t mapGen = 0; uint64_t mappedBackendGen = 0, mappedActivationSeq = 0; };
    DirectSlot directSlots[4] = {};
    void *ml = nullptr;
    struct E1Snapshot {} pendingE1, stagedE1;
    native_display::SnapshotPin snapshotPin;
    static inline const char scanBlank = 0;
    unsigned handoffCalls = 0, flipCalls = 0, retireCalls = 0;

    void getDisplayDimensions(uint32_t *w, uint32_t *h) const { *w = dispW; *h = dispH; }
    void handOffConsole() { ++handoffCalls; }
    bool isValidated(const OriginalLegacySwapRequest *r) const {
        for (auto *e : validated) if (e && e == r) return true;
        return false;
    }
    bool mlAdoptUnvalidatedSwap(const OriginalLegacySwapRequest *) { return false; }
    bool mlIsQueuedSwap(const OriginalLegacySwapRequest *) const { return false; }
    bool validateSwapMultiLayer(const OriginalLegacySwapRequest *) { return false; }
    bool kickOnceMultiLayer(const OriginalLegacySwapRequest *) { return false; }
    void addValidated(const OriginalLegacySwapRequest *r) { validated[0] = r; }
    void removeValidated(const OriginalLegacySwapRequest *r) { if (validated[0] == r) validated[0] = nullptr; }
    unsigned validatedCount() const { return validated[0] ? 1u : 0u; }
    void stat(unsigned i) { ++native_legacy_swapstat[i]; }
    void note(unsigned, int, const OriginalLegacySwapRequest *) {}
    void noteFlipDelay(const OriginalLegacySwapRequest *) {}
    void obsPath(unsigned) {}
    uint64_t nowUs() const { return 1; }
    uint64_t traceId(const OriginalLegacySwapRequest *) const { return 1; }
    static uint32_t halfOfferFormat() { return NGP_RGBA16F_LINEAR; }
    const OriginalLegacySwapRequest *pendingSwapRequest() const { return pendingReq; }
    const OriginalLegacySwapRequest *firstUntaken() const { return nextUntaken; }
    bool presentNotDue(const OriginalLegacySwapRequest *) const { return false; }
    void noteScanTaken(const OriginalLegacySwapRequest *, const void *) {}
    int directSlot(OSObject *s, IOMemoryDescriptor *m) {
        ++gC.directSlotCalls;
        directSlots[1] = {s, m, 0x10000000U, 0x10000000ULL, {}};
        return 1;
    }
    bool gpuWrote(const OriginalLegacySwapRequest *, const DirectSlot *, E1Snapshot *, IOMemoryDescriptor * = nullptr) {
        ++gC.gpuWroteCalls;
        return gC.gpuReady;
    }
    bool backendFlipDeferred = false, backendFlipBoot = false, backendBootConfirmPending = false, bootPreFilledBlack = false;
    bool pendingQueueKick = false, backendStartDeferred = false;
    bool backendActive = false;
    uint64_t backendStartedGen = 0, gDpuBackendGen = 0, fenceBackendGen = 0;
    const void *gDpuBackendOps = nullptr;
    struct ActiveDpuBackend { uint64_t gen; bool contended; void release() {} };
    ActiveDpuBackend loadActiveDpuBackend() const { return {gDpuBackendGen, false}; }
    bool canTimerKickNow() { return !panelPowerOff && !standbyRequested; }
    bool bootScanoutCurrent() { return directBoot; }
    void ensurePendingConfirmArmed() {}
    void parkPendingKickIfWork() { pendingQueueKick = (stagedRequest || pendingSwapRequest()); }
    enum class FlipOutcome : uint8_t { Submitted, Busy, Unsubmitted, NeedsReslot };
    enum class BackendStartStatus : uint8_t { Active, Contended, Absent, NotReady, Failed };
    enum class BootCaller : uint8_t { None, Blank, Copy };
    enum class BootTransition : uint8_t { Confirmed, Deferred, Failed };
    BackendStartStatus ensureBackendStarted() { backendStartDeferred = false; return BackendStartStatus::Active; }
    unsigned resumeCalls = 0;
    void resumeSuspendedConfirmation(bool = false, bool = true) { ++resumeCalls; }
    bool panelPowerOff = false, standbyRequested = false, displayAwakeConfirmed = true, bootCallerResuming = false;
    bool publishProtectedScanoutState(bool = false) const { return true; }
    bool prepareHeadForResume(bool *fastBlank = nullptr, bool = true) { if (fastBlank) *fastBlank = false; return !panelPowerOff; }
    void reconcileBlankStandbyAfter(const OriginalLegacySwapRequest *) { if (gPanelBlanked) { standbyRequested = true; displayAwakeConfirmed = false; } }
    FlipOutcome flip(uint32_t, uint32_t, const DirectSlot * = nullptr, const OriginalLegacySwapRequest * = nullptr) { ++flipCalls; return FlipOutcome::Submitted; }
    void noteSlotFlipSubmitted(const OriginalLegacySwapRequest *request, int slot, uint32_t) { directBoot = false; native_noop(request, slot); pendingSlot = slot; latchRequest = request; transferred = true; armLatchTimer(true); }
    void failUnshownSwap(const OriginalLegacySwapRequest *request, bool = true) { untake(request); finishTransfer(request, true, 0); }
    static void native_noop(const OriginalLegacySwapRequest *, int) {}
    void untake(const OriginalLegacySwapRequest *) {}
    void deferBackendFlip(const OriginalLegacySwapRequest *, int, uint32_t) { backendFlipDeferred = true; transferred = true; }
    void armLatchTimer(bool) {}
    void advanceStagedFence() {}
    BootTransition directToBoot(const OriginalLegacySwapRequest * = nullptr, BootCaller = BootCaller::None) { ++gC.directToBootCalls; directBoot = true; shownSlot = -1; return BootTransition::Confirmed; }
    bool retireSwap(const OriginalLegacySwapRequest *r, bool force, uint64_t, bool = false) {
        ++retireCalls;
        if (!retirementEnabled(force) || !gC.retireOk) return false;
        ++gC.finishCalls;
        removeValidated(r);
        return true;
    }
    void kickSwapQueue() { ++gC.kickCalls; }
#include "methods.inc"
};

static OriginalLegacySwapRequest makeReq(OSObject *s0, uint32_t sw, uint32_t sh,
    const uint32_t src[4], const uint32_t dst[4],
    uint32_t upd = 0x80000001U, uint32_t dis = 0x80000000U, uint32_t bg = 0xff000000U,
    uint32_t opt0 = 0, uint32_t opt1 = 0, uint32_t opt2 = 0,
    OSObject *s1 = nullptr) {
    OriginalLegacySwapRequest r = {};
    OSObject *surfaces[4] = {s0, s1, nullptr, nullptr};
    std::memcpy(r.raw + kRequestSurfaces, surfaces, sizeof(surfaces));
    std::memcpy(r.raw + kRequestRect0, src, 16);
    std::memcpy(r.raw + kRequestRect1, dst, 16);
    uint32_t masks[3] = {upd, dis, bg};
    std::memcpy(r.raw + kRequestMasks, masks, 12);
    uint32_t opts[3] = {opt0, opt1, opt2};
    std::memcpy(r.raw + kRequestOptions, opts, 12);
    uint32_t dims[2] = {sw, sh};
    std::memcpy(r.raw + kRequestDims, dims, 8);
    return r;
}

int main() {
    /* Initialize half LUT for RGhA test. */
    std::memset(gHalfLut, 0, sizeof(gHalfLut));
    gHalfLut[0x3c00] = 255; /* 1.0 */
    gHalfLut[0x3800] = 128; /* 0.5 */
    gHalfLut[0x3400] = 64;  /* 0.25 */

    const uint32_t dispW = 3048, dispH = 2032;
    const uint64_t dstStride = uint64_t(dispW) * 4 + 64; /* padded device rowBytes */
    std::vector<unsigned char> bootFb(size_t(dstStride * dispH), 0xcc);
    IOMemoryMap bootMap{bootFb.data(), 0xb8000000ULL, bootFb.size(), 0};
    gVideo = PE_Video{0xb8000000ULL, dstStride, dispW, dispH, 32, 1, 0};

    Display d;
    d.bootMapping = &bootMap;

    /* === 1. Native 1:1 full-frame Mode 18 (3048x2032 BGRA) fast path === */
    {
        const uint64_t st = uint64_t(dispW) * 4 + 128;
        std::vector<unsigned char> buf(size_t(st * dispH), 0x11);
        IOMemoryDescriptor mem(buf.data(), buf.size());
        FakeSurface surf(&mem, dispW, dispH, st, buf.size(), 0x42475241U, 0);
        const uint32_t full[4] = {0, 0, dispW, dispH};
        auto req = makeReq(&surf, dispW, dispH, full, full, 1, 0, 0);
        gC = {};
        assert(d.validateSwap(&req) && gC.lastAccepted && gC.lastReason == 0);
        d.pendingReq = &req;
        d.kickOnce();
        assert(gC.directSlotCalls == 1 && d.flipCalls == 1 && !d.directBoot && d.latchRequest == &req);
        assert(gC.directToBootCalls == 0 && gC.gpuOfferCalls == 0 && gC.flushCalls == 0);
        /* &BGA may carry only a plane-zero stride. The staged flip must use it too. */
        FakeSurface planar(&mem, dispW, dispH, 0, buf.size(), 0x26424741U, 1);
        planar.planeStride = st;
        auto next = makeReq(&planar, dispW, dispH, full, full, 1, 0, 0);
        assert(d.validateSwap(&next));
        d.pendingSlot = 2; d.nextUntaken = &next;
        d.tryStageNext();
        assert(d.stagedRequest == &next && d.stagedStride == st);
        d.clearStaged(); d.nextUntaken = nullptr; d.pendingSlot = -1; d.removeValidated(&next);
        /* Clean latch state for next test. */
        d.latchRequest = nullptr; d.transferred = false; d.removeValidated(&req);
    }

    /* === 2. Exact AirPlay Mode 37 letterbox: 1920x1080 -> (0, 159, 3048, 1714) on 3048x2032 === */
    {
        const uint32_t sw = 1920, sh = 1080;
        const uint64_t st = uint64_t(sw) * 4 + 128;
        std::vector<unsigned char> srcBuf(size_t(st * sh), 0);
        for (uint32_t y = 0; y < sh; ++y) {
            for (uint32_t x = 0; x < sw; ++x) {
                uint32_t px = 0xff000000U | ((y & 0xffU) << 16) | ((x & 0xffU) << 8) | (((x >> 8) ^ (y >> 8)) & 0xffU);
                std::memcpy(srcBuf.data() + uint64_t(y) * st + uint64_t(x) * 4, &px, 4);
            }
        }
        IOMemoryDescriptor mem(srcBuf.data(), srcBuf.size());
        FakeSurface surf(&mem, sw, sh, 0, srcBuf.size(), 0x26424741U, 1);
        surf.planeStride = st; /* '&BGA' 1-plane */
        const uint32_t srcR[4] = {0, 0, sw, sh};
        const uint32_t dstR[4] = {0, 159, 3048, 1714};
        auto req = makeReq(&surf, dispW, dispH, srcR, dstR);
        gC = {};
        assert(d.validateSwap(&req) && gC.lastAccepted && gC.lastReason == 0);

        /* tryStageNext MUST NOT stage scaled swaps into DPU direct pipeline! */
        d.latchRequest = &req; d.nextUntaken = &req;
        d.tryStageNext();
        assert(d.stagedRequest == nullptr && gC.directSlotCalls == 0);
        d.latchRequest = nullptr; d.nextUntaken = nullptr;

        /* First kick while GPU is busy: must defer via gpuWrote without flipping to boot or mapping. */
        gC.gpuReady = false;
        d.pendingReq = &req;
        d.kickOnce();
        assert(d.transferred && gC.gpuWroteCalls == 1 && gC.directToBootCalls == 0 && gC.flushCalls == 0 && gC.finishCalls == 0);

        /* Second kick once GPU fence completes: must bypass directSlot & gpuOffer, flush cache, blit & retire! */
        gC.gpuReady = true;
        d.transferred = false;
        std::fill(bootFb.begin(), bootFb.end(), 0xcc);
        d.kickOnce();
        assert(gC.directSlotCalls == 0 && gC.gpuOfferCalls == 0);
        assert(gC.directToBootCalls == 1 && d.directBoot && d.shownSlot == -1);
        assert(mem.mapCalls == 1 && mem.lastMapOptions == (kIOMapAnywhere | kIOMapReadOnly | kIOMapCopybackCache));
        assert(gC.flushCalls == 1 && gC.finishCalls == 1 && gC.lastTransferStatus == kIOReturnSuccess);
        assert(!d.transferred);

        /* Verify EVERY pixel in the 3048x2032 framebuffer and untouched row padding! */
        const uint64_t stepX = (uint64_t(sw) << 32) / 3048;
        const uint64_t stepY = (uint64_t(sh) << 32) / 1714;
        for (uint32_t y = 0; y < dispH; ++y) {
            if (y < 159 || y >= 159 + 1714) {
                for (uint32_t x = 0; x < dispW; ++x) {
                    uint32_t got = 0;
                    std::memcpy(&got, bootFb.data() + uint64_t(y) * dstStride + uint64_t(x) * 4, 4);
                    assert(got == 0xff000000U);
                }
            } else {
                const uint32_t dy = y - 159;
                const uint32_t sy = uint32_t(((uint64_t(dy) * stepY) + (stepY >> 1)) >> 32);
                assert(sy < sh);
                /* Check edges + stride sample across the row */
                for (uint32_t x = 0; x < dispW; x += (x < 8 || x > dispW - 9 ? 1 : 37)) {
                    const uint32_t sx = uint32_t(((uint64_t(x) * stepX) + (stepX >> 1)) >> 32);
                    assert(sx < sw);
                    uint32_t got = 0, want = 0;
                    std::memcpy(&got, bootFb.data() + uint64_t(y) * dstStride + uint64_t(x) * 4, 4);
                    std::memcpy(&want, srcBuf.data() + uint64_t(sy) * st + uint64_t(sx) * 4, 4);
                    assert(got == want);
                }
            }
            for (uint64_t b = uint64_t(dispW) * 4; b < dstStride; ++b)
                assert(bootFb[size_t(uint64_t(y) * dstStride + b)] == 0xcc);
        }
    }

    /* === 3. RGhA scaled letterbox + truncated RGhA rejection === */
    {
        const uint32_t sw = 160, sh = 90;
        const uint64_t st8 = uint64_t(sw) * 8 + 64;
        std::vector<unsigned char> hBuf(size_t(st8 * sh), 0);
        uint16_t px[4] = {0x3c00, 0x3800, 0x3400, 0x3c00}; /* R=255, G=128, B=64 */
        for (uint32_t y = 0; y < sh; ++y)
            for (uint32_t x = 0; x < sw; ++x)
                std::memcpy(hBuf.data() + uint64_t(y) * st8 + uint64_t(x) * 8, px, 8);
        IOMemoryDescriptor mem8(hBuf.data(), hBuf.size());
        FakeSurface surf8(&mem8, sw, sh, st8, hBuf.size(), 0x52476841U, 0);
        const uint32_t srcR[4] = {0, 0, sw, sh}, dstR[4] = {100, 200, 2848, 1632};
        auto req = makeReq(&surf8, dispW, dispH, srcR, dstR);
        gC = {};
        assert(d.validateSwap(&req) && gC.lastAccepted && gC.lastReason == 0);
        d.pendingReq = &req;
        d.kickOnce();
        assert(gC.finishCalls == 1 && gC.lastTransferStatus == kIOReturnSuccess);
        uint32_t marginPx = 0, activePx = 0;
        std::memcpy(&marginPx, bootFb.data() + uint64_t(200) * dstStride + uint64_t(99) * 4, 4);
        std::memcpy(&activePx, bootFb.data() + uint64_t(200) * dstStride + uint64_t(100) * 4, 4);
        assert(marginPx == 0xff000000U && activePx == 0xffff8040U);

        /* Truncated RGhA (4 bytes/pixel stride instead of 8): MUST reject! */
        const uint64_t st4 = uint64_t(sw) * 4;
        std::vector<unsigned char> shortBuf(size_t(st4 * sh), 0);
        IOMemoryDescriptor memShort(shortBuf.data(), shortBuf.size());
        FakeSurface surfBad(&memShort, sw, sh, st4, shortBuf.size(), 0x52476841U, 0);
        auto badReq = makeReq(&surfBad, dispW, dispH, srcR, dstR);
        gC = {};
        assert(!d.validateSwap(&badReq) && !gC.lastAccepted && gC.lastReason == 4 && gC.surfRejectedCalls == 1);
    }

    /* === 4. Validation rejections: OOB/overflow/zero/options/dims/multi-layer/non-black/format === */
    {
        const uint32_t sw = 1920, sh = 1080;
        const uint64_t st = uint64_t(sw) * 4 + 128; /* padded stride proves srcRect is bounded by surfW, not stride */
        std::vector<unsigned char> buf(size_t(st * sh), 0);
        IOMemoryDescriptor mem(buf.data(), buf.size());
        FakeSurface surf(&mem, sw, sh, st, buf.size(), 0x42475241U, 0);
        const uint32_t okS[4] = {0, 0, sw, sh}, okD[4] = {0, 159, 3048, 1714};

        auto checkRej = [&](const OriginalLegacySwapRequest &r, unsigned expectReason) {
            gC = {};
            assert(!d.validateSwap(&r) && !gC.lastAccepted && gC.lastReason == expectReason);
        };
        /* OOB dstRect */
        const uint32_t dOobY[4] = {0, 159, 3048, 1874};
        checkRej(makeReq(&surf, dispW, dispH, okS, dOobY), 3);
        const uint32_t dWrap[4] = {UINT32_MAX, 0, 2, 10};
        checkRej(makeReq(&surf, dispW, dispH, okS, dWrap), 3);
        const uint32_t dZero[4] = {0, 0, 0, 100};
        checkRej(makeReq(&surf, dispW, dispH, okS, dZero), 3);
        /* OOB / zero / overflow srcRect */
        const uint32_t sZero[4] = {0, 0, 100, 0};
        checkRej(makeReq(&surf, dispW, dispH, sZero, okD), 3);
        const uint32_t sWrap[4] = {0, UINT32_MAX, 10, 2};
        checkRej(makeReq(&surf, dispW, dispH, sWrap, okD), 3);
        const uint32_t sOob[4] = {10, 0, 1911, 1080};
        checkRej(makeReq(&surf, dispW, dispH, sOob, okD), 4);
        /* Non-zero options[0..2] */
        checkRej(makeReq(&surf, dispW, dispH, okS, okD, 0x80000001U, 0x80000000U, 0xff000000U, 1, 0, 0), 3);
        checkRej(makeReq(&surf, dispW, dispH, okS, okD, 0x80000001U, 0x80000000U, 0xff000000U, 0, 1, 0), 3);
        checkRej(makeReq(&surf, dispW, dispH, okS, okD, 0x80000001U, 0x80000000U, 0xff000000U, 0, 0, 1), 3);
        /* Mismatched dims */
        checkRej(makeReq(&surf, 1920, 1080, okS, okD), 3);
        /* Two layers / non-black bg */
        checkRej(makeReq(&surf, dispW, dispH, okS, okD, 3, 0, 0, 0, 0, 0, &surf), 2);
        checkRej(makeReq(&surf, dispW, dispH, okS, okD, 0x80000001U, 0x80000000U, 0xffff0000U), 2);
        /* Truncated descriptor */
        IOMemoryDescriptor memSmall(buf.data(), buf.size() - 1);
        FakeSurface surfSmall(&memSmall, sw, sh, st, buf.size(), 0x42475241U, 0);
        checkRej(makeReq(&surfSmall, dispW, dispH, okS, okD), 4);
        /* Unsupported pixel format */
        FakeSurface surfYuv(&mem, sw, sh, st, buf.size(), 0x34323076U, 2);
        checkRej(makeReq(&surfYuv, dispW, dispH, okS, okD), 4);
        assert(native_legacy_formats[4] == 0x34323076U);
        /* Blank swap still accepted with reason=5 */
        const uint32_t z[4] = {0, 0, 0, 0};
        auto blankReq = makeReq(nullptr, dispW, dispH, z, z, 0x8000000fU, 0x8000000fU, 0xff000000U);
        gC = {};
        assert(d.validateSwap(&blankReq) && gC.lastAccepted && gC.lastReason == 5);
    }

    /* === 5. finishTransfer never wedges transferred=true when retirement is enabled and retireSwap fails === */
    {
        const uint32_t z[4] = {0, 0, 0, 0};
        auto r1 = makeReq(nullptr, dispW, dispH, z, z, 0x8000000fU, 0x8000000fU, 0xff000000U);
        auto r2 = makeReq(nullptr, dispW, dispH, z, z, 0x8000000fU, 0x8000000fU, 0xff000000U);

        /* Retirement enabled, queue head already moved to r2 -> clears transferred and kicks r2. */
        gC = {};
        gC.cpuPresentArg = 1;
        gC.retireOk = false;
        d.addValidated(&r1);
        d.transferred = true;
        d.timedKickDeferred = true;
        d.pendingReq = &r2;
        d.finishTransfer(&r1, false, 100);
        assert(!d.transferred && !d.timedKickDeferred && !d.isValidated(&r1) && gC.kickCalls == 1);

        /* Retirement enabled, queue head still r1 -> clears transferred without self-recursing kickSwapQueue. */
        gC = {};
        gC.cpuPresentArg = 1;
        gC.retireOk = false;
        d.addValidated(&r1);
        d.transferred = true;
        d.pendingReq = &r1;
        d.finishTransfer(&r1, false, 100);
        assert(!d.transferred && !d.isValidated(&r1) && gC.kickCalls == 0);

        /* Retirement explicitly disabled by boot-args (cpuPresentArg=0, force=false) -> preserves bring-up latch. */
        gC = {};
        gC.cpuPresentArg = 0;
        gC.retireOk = false;
        d.addValidated(&r1);
        d.transferred = true;
        d.pendingReq = &r2;
        d.finishTransfer(&r1, false, 100);
        assert(d.transferred && gC.kickCalls == 0);
        d.transferred = false;
        d.removeValidated(&r1);
        d.pendingReq = nullptr;
    }

    {
        /* waitDisplayAwake() must gate DPU MMIO when system sleep holds the display down. */
        gStandbyAwake = true;
        assert(d.waitDisplayAwake());
        gStandbyAwake = false;
        assert(!d.waitDisplayAwake());

        /* Direct-slot kickOnce() must retire cleanly without touching flip()/directToBoot(). */
        const uint64_t st = uint64_t(dispW) * 4 + 128;
        std::vector<unsigned char> pixels(size_t(st * dispH), 0x22);
        IOMemoryDescriptor mem(pixels.data(), pixels.size());
        FakeSurface surf(&mem, dispW, dispH, st, pixels.size(), 0x42475241U, 0);
        const uint32_t full[4] = {0, 0, dispW, dispH};
        auto req = makeReq(&surf, dispW, dispH, full, full, 1, 0, 0);
        gC = {};
        gC.cpuPresentArg = 1;
        gC.retireOk = true;
        d.directOn = true;
        d.directBoot = false;
        d.shownSlot = 0;
        d.pendingSlot = -1;
        d.latchRequest = nullptr;
        d.flipCalls = 0;
        assert(d.validateSwap(&req));
        d.pendingReq = &req;
        d.kickOnce();
        assert(d.flipCalls == 0 && gC.directToBootCalls == 0 && gC.finishCalls == 1 && !d.transferred);

        /* Blank-frame kickOnce() must also skip directToBoot() and retire cleanly during sleep. */
        auto blankReq = makeReq(nullptr, dispW, dispH, full, full, 0, 0, 0);
        gC = {};
        gC.cpuPresentArg = 1;
        gC.retireOk = true;
        d.flipCalls = 0;
        d.addValidated(&blankReq);
        d.pendingReq = &blankReq;
        d.kickOnce();
        assert(d.flipCalls == 0 && gC.directToBootCalls == 0 && gC.finishCalls == 1 && !d.transferred);
        gStandbyAwake = true;
        d.pendingReq = nullptr;
    }

    /* === I3: Non-blank validateSwap() during panelPowerOff==true must NOT clear standbyRequested or call resume === */
    {
        const uint64_t st = uint64_t(dispW) * 4 + 128;
        std::vector<unsigned char> buf(size_t(st * dispH), 0x22);
        IOMemoryDescriptor mem(buf.data(), buf.size());
        FakeSurface surf(&mem, dispW, dispH, st, buf.size(), 0x42475241U, 0);
        const uint32_t full[4] = {0, 0, dispW, dispH};
        auto req = makeReq(&surf, dispW, dispH, full, full, 1, 0, 0);
        gPanelBlanked = true;
        d.panelPowerOff = true;
        d.standbyRequested = true;
        native_legacy_panel_off = 1;
        const unsigned resBefore = d.resumeCalls;
        assert(d.validateSwap(&req));
        assert(!gPanelBlanked);
        assert(d.standbyRequested);
        assert(native_legacy_panel_off == 1);
        assert(d.resumeCalls == resBefore);
        d.panelPowerOff = false;
        d.standbyRequested = false;
        native_legacy_panel_off = 0;
        d.removeValidated(&req);
    }

    /* === 6. Multi-layer single-layer fallback (ml != nullptr, kickOnceMultiLayer returns false):
              MUST skip 1-layer directSlot/directSlots[0..3] path and still wait on gpuWrote! === */
    {
        const uint64_t st = uint64_t(dispW) * 4 + 128;
        std::vector<unsigned char> buf(size_t(st * dispH), 0x22);
        IOMemoryDescriptor mem(buf.data(), buf.size());
        FakeSurface surf(&mem, dispW, dispH, st, buf.size(), 0x42475241U, 0);
        const uint32_t full[4] = {0, 0, dispW, dispH};
        auto req = makeReq(&surf, dispW, dispH, full, full, 1, 0, 0);
        int fakeMl = 1;
        d.ml = &fakeMl;
        d.directBoot = false;
        d.addValidated(&req);
        d.pendingReq = &req;
        gC = {};
        gC.gpuReady = false;
        d.kickOnce();
        assert(gC.directSlotCalls == 0 && gC.gpuWroteCalls == 1 && d.transferred && gC.directToBootCalls == 0);
        gC.gpuReady = true;
        d.transferred = false;
        d.kickOnce();
        assert(gC.directSlotCalls == 0 && gC.gpuWroteCalls == 2 && gC.directToBootCalls == 1 && gC.finishCalls == 1);
        d.ml = nullptr;
        d.pendingReq = nullptr;
    }

    /* === 7. Single-layer validateSwap() rejects rotation (+0x268), uiEdgeMode > 1 (+0x214),
              non-zero uiSoftEdgeCoverage (+0x258), and EDRCompensation.enable (+0x22d+8) while
              accepting normal kern_SwapSetLayer defaults (uiEdgeMode=1, flagBit9=1, -0.0f). === */
    {
        const uint64_t st = uint64_t(dispW) * 4 + 128;
        std::vector<unsigned char> buf(size_t(st * dispH), 0x33);
        IOMemoryDescriptor mem(buf.data(), buf.size());
        FakeSurface surf(&mem, dispW, dispH, st, buf.size(), 0x42475241U, 0);
        const uint32_t full[4] = {0, 0, dispW, dispH};
        auto reqOk = makeReq(&surf, dispW, dispH, full, full, 1, 0, 0);
        const uint32_t edge1 = 1u, negZero = 0x80000000u;
        std::memcpy(reqOk.raw + 0x214u, &edge1, 4);
        std::memcpy(reqOk.raw + 0x258u, &negZero, 4);
        reqOk.raw[0x229u] = 1u;
        assert(d.validateSwap(&reqOk));
        d.removeValidated(&reqOk);

        auto reqRot = reqOk;
        const uint32_t rot1 = 1u;
        std::memcpy(reqRot.raw + 0x268u, &rot1, 4);
        assert(!d.validateSwap(&reqRot) && gC.lastReason == 3);

        auto reqEdge2 = reqOk;
        const uint32_t edge2 = 2u;
        std::memcpy(reqEdge2.raw + 0x214u, &edge2, 4);
        assert(!d.validateSwap(&reqEdge2) && gC.lastReason == 3);

        auto reqSoft = reqOk;
        const uint32_t soft = 0xbf800000u; // -1.0f
        std::memcpy(reqSoft.raw + 0x258u, &soft, 4);
        assert(!d.validateSwap(&reqSoft) && gC.lastReason == 3);

        auto reqEdr = reqOk;
        reqEdr.raw[0x22du + 8u] = 1u;
        assert(!d.validateSwap(&reqEdr) && gC.lastReason == 3);
    }

    std::puts("PASS: NativeLegacyDisplay validateSwap/tryStageNext/kickOnce/finishTransfer verification");
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix='gop-scaled-swap-') as directory:
    root = Path(directory)
    retire_en_method = extract_method('    bool retirementEnabled(', '    bool retireSwap(').replace(
        'const OriginalLegacySwapRequest *familyCurrentSwap() const {',
        'static constexpr unsigned kLegacyCurrentSwap = 0;\n    const OriginalLegacySwapRequest *familyCurrentSwap() const {'
    )
    wait_awake_method = extract_method('    bool displayMmioReady() {', '    void flipStagedNow() {')
    (root / 'methods.inc').write_text('\n'.join([refresh_method, stage_method, boot_method, kick_host, retire_en_method, finish_method, validate_method, wait_awake_method]))
    (root / 'test.cpp').write_text(harness)
    (root / 'weak_syms.cpp').write_text('#include <cstdint>\nextern "C" volatile uint32_t sheng_system_sleeping = 0;\nextern "C" bool sheng_display_standby_mmio_ready(void) { return true; }\n')
    subprocess.run([os.environ.get('CXX', 'c++'), '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                    '-I', str(repo),
                    str(root / 'test.cpp'), str(root / 'weak_syms.cpp'), '-o', str(root / 'test')], check=True)
    subprocess.run([str(root / 'test')], check=True)
