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
):
    if marker not in text:
        raise SystemExit(f'FAIL: NativeLegacyDisplay.cpp missing expected anchor: {marker!r}')

def extract_method(start_marker, end_marker):
    if start_marker not in text:
        raise SystemExit(f'FAIL: missing {start_marker!r}')
    s = text.index(start_marker)
    if end_marker not in text[s:]:
        raise SystemExit(f'FAIL: missing {end_marker!r} after {start_marker!r}')
    e = text.index(end_marker, s)
    return text[s:e].replace(' override', '')

validated_core = extract_method('    static constexpr unsigned kValidatedCap=64;', '    static uint64_t nowUs()')
validated_count = extract_method('    unsigned validatedCount() const {', '    void stat(')
add_validated_method = extract_method('    bool addValidated(', '    const OriginalLegacySwapRequest *gpuRequest=nullptr;')
validate_method = extract_method('    bool validateSwap(', '    // The original slot-188 caller')
stage_method = extract_method('    void tryStageNext() {', '    void armLatchTimer(')
layers_ctrl_method = extract_method('    int layersControl(', '    void layersCopy(')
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
#include "NativeDpuLayers.h"
#include "NativeGOPWire.h"
#include "NativeSnapshotPin.h"
#include "NativeScanReturn.h"
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <thread>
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
    uint64_t w, h, stride, alloc;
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
    unsigned standbyOnCalls = 0, standbyOffCalls = 0;
    bool retireOk = true;
    unsigned cpuPresentArg = 1;
    unsigned transferCalls = 0;
    IOReturn lastTransferStatus = -1;
    uint64_t lastTransferBytes = 0;
    unsigned gpuWroteCalls = 0;
    bool gpuReady = true;
    bool standbyAwake = true;
    unsigned waitAwakeCalls = 0;
} gC;
static void sheng_display_standby_notify(bool off) { if (off) ++gC.standbyOffCalls; else ++gC.standbyOnCalls; }
static bool sheng_display_standby_wait_awake(void) { ++gC.waitAwakeCalls; return gC.standbyAwake; }
static void countFormat(unsigned idx) { ++native_legacy_formats[idx]; }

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
static uint64_t gFakeClockUs = 1000000;
static uint64_t mach_absolute_time() { return gFakeClockUs * 24; }
static void absolutetime_to_nanoseconds(uint64_t t, uint64_t *ns) { *ns = (t / 24) * 1000; }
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

struct Display {
    uint32_t dispW = 3048, dispH = 2032;
    IOMemoryMap *bootMapping = nullptr;
    void *shadow = nullptr; uint64_t shadowBytes = 0; bool shadowValid = false;
    bool primary = true, logicalPM = true, transferred = false, gpuBypass = false, gpuRetired = false;
    bool timedKickDeferred = false;
    bool directOn = true, directBoot = false, gopDirectPipeline = true, phase1 = false;
    int shownSlot = 0, pendingSlot = -1, stagedSlot = -1;
    // The second-layer state (NativeDpuLayers.h); mode 1 (one layer) as by default, so these paths behave as before.
    uint32_t layersMode = 1, layersStats[8] = {};
    unsigned publishedLayers = 1, publishLayersCalls = 0;
    bool fakeDpuSetupOk = true;
    unsigned dpuSetupLoadCalls = 0;
    bool topActive = false, fakeTopOk = false;
    uint32_t fakeTopFlush = 0;
    uint32_t stagedStride = 0;
    const OriginalLegacySwapRequest *pendingReq = nullptr;
    const OriginalLegacySwapRequest *nextUntaken = nullptr;
    const OriginalLegacySwapRequest *latchRequest = nullptr;
    const OriginalLegacySwapRequest *stagedRequest = nullptr;
    const OriginalLegacySwapRequest *gpuRequest = nullptr;
    uint64_t gpuTraceRequest = 0, gpuLength = 0, latchStart = 0, obsValidatedUs = 0;
    uint64_t pendingContentHash = 0, pendingFlipSubmitUs = 0;
    uint32_t pendingObs5FrameId = 0, pendingFenceWaitUs = 0, lastFenceWaitUs = 0;
    uint8_t pendingDigestFlags = 0;
    bool stagedReady = false;
    int fakeFenceTimer = 1;
    int *fenceTimer = &fakeFenceTimer;
    struct DirectSlot { OSObject *surface; IOMemoryDescriptor *memory; uint32_t iova; };
    DirectSlot directSlots[4] = {};
    struct E1Snapshot {} pendingE1, stagedE1;
    native_display::SnapshotPin snapshotPin;
    static inline const char scanBlank = 0;
    unsigned handoffCalls = 0, flipCalls = 0, flipTopCalls = 0, retireCalls = 0;

    void getDisplayDimensions(uint32_t *w, uint32_t *h) const { *w = dispW; *h = dispH; }
    void handOffConsole() { ++handoffCalls; }
    void stat(unsigned i) { __atomic_fetch_add(&native_legacy_swapstat[i], 1u, __ATOMIC_RELAXED); }
    void note(unsigned, int, const OriginalLegacySwapRequest *) {}
    void noteFlipDelay(const OriginalLegacySwapRequest *) {}
    void obsPath(unsigned) {}
    static uint64_t nowUs() { uint64_t ns = 0; absolutetime_to_nanoseconds(mach_absolute_time(), &ns); return ns / 1000; }
    static uint32_t halfOfferFormat() { return NGP_RGBA16F_LINEAR; }
    const OriginalLegacySwapRequest *pendingSwapRequest() const { return pendingReq; }
    const OriginalLegacySwapRequest *firstUntaken() const { return nextUntaken; }
    bool presentNotDue(const OriginalLegacySwapRequest *) const { return false; }
    void noteScanTaken(const OriginalLegacySwapRequest *, const void *) {}
    int directSlot(OSObject *s, IOMemoryDescriptor *m) {
        ++gC.directSlotCalls;
        directSlots[1] = {s, m, 0x10000000U};
        return 1;
    }
    bool gpuWrote(const OriginalLegacySwapRequest *, const DirectSlot *, E1Snapshot *) {
        ++gC.gpuWroteCalls;
        return gC.gpuReady;
    }
    void flip(uint32_t, uint32_t, uint32_t = 0) { ++flipCalls; }
    void flipTopOnly(uint32_t) { ++flipTopCalls; }
    uint32_t programTop(const OriginalLegacySwapRequest *r, int) {
        if (!r) { if (topActive) { topActive = false; return 0x208c0u; } return 0; }
        if (fakeTopFlush) { topActive = true; return fakeTopFlush; }
        return 0;
    }
    template <class P> bool topFromRequest(const OriginalLegacySwapRequest *, P *, OSObject **, IOMemoryDescriptor **, uint32_t *) { return fakeTopOk; }
    void armLatchTimer(bool) {}
    void advanceStagedFence() {}
    void directToBoot() { ++gC.directToBootCalls; directBoot = true; shownSlot = -1; }
    bool retireSwap(const OriginalLegacySwapRequest *r, bool force, uint64_t) {
        ++retireCalls;
        if (!retirementEnabled(force) || !gC.retireOk) return false;
        ++gC.finishCalls;
        removeValidated(r);
        if (pendingReq == r) { pendingReq = nextUntaken; nextUntaken = nullptr; }
        return true;
    }
    void publishLayers(unsigned n) { publishedLayers = n; ++publishLayersCalls; }
    bool dpuSetupLoad() { ++dpuSetupLoadCalls; return fakeDpuSetupOk; }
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
    std::memset(d.validated, 0, sizeof(d.validated));
    std::memset(d.validatedAt, 0, sizeof(d.validatedAt));
    std::memset(d.validatedAtMach, 0, sizeof(d.validatedAtMach));
    std::memset(d.traceRequestIds, 0, sizeof(d.traceRequestIds));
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
        FakeSurface surf(&mem, sw, sh, st, srcBuf.size(), 0x26424741U, 1); /* '&BGA' 1-plane */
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

    /* === 5. layersMode >= 2 rejects detached partial-screen single-layer swaps (e.g. 128x128 cursor) === */
    {
        const uint32_t cw = 128, ch = 128;
        const uint64_t cst = uint64_t(cw) * 4;
        std::vector<unsigned char> cBuf(size_t(cst * ch), 0x77);
        IOMemoryDescriptor cMem(cBuf.data(), cBuf.size());
        FakeSurface cSurf(&cMem, cw, ch, cst, cBuf.size(), 0x42475241U, 0);
        const uint32_t cSrc[4] = {0, 0, cw, ch}, cDst[4] = {500, 400, cw, ch};
        auto cursorReq = makeReq(&cSurf, dispW, dispH, cSrc, cDst, 1, 0, 0);

        const uint64_t fst = uint64_t(dispW) * 4;
        std::vector<unsigned char> fBuf(size_t(fst * dispH), 0x22);
        IOMemoryDescriptor fMem(fBuf.data(), fBuf.size());
        FakeSurface fSurf(&fMem, dispW, dispH, fst, fBuf.size(), 0x42475241U, 0);
        const uint32_t full[4] = {0, 0, dispW, dispH};
        auto fullReq = makeReq(&fSurf, dispW, dispH, full, full, 1, 0, 0);

        for (uint32_t mode : {2u, 3u}) {
            d.layersMode = mode;
            gC = {};
            assert(!d.validateSwap(&cursorReq) && !gC.lastAccepted && gC.lastReason == 3);
            gC = {};
            assert(d.validateSwap(&fullReq) && gC.lastAccepted && gC.lastReason == 0);
            d.removeValidated(&fullReq);
        }
        d.layersMode = 1;
    }

    /* === 6. finishTransfer never wedges transferred=true when retirement is enabled and retireSwap fails === */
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

    /* === 7. Layer-1-only cursor update & disable never trigger full-screen blank === */
    {
        const uint32_t z[4] = {0, 0, 0, 0};
        const uint32_t cw = 128, ch = 128;
        const uint64_t cst = uint64_t(cw) * 4;
        std::vector<unsigned char> cBuf(size_t(cst * ch), 0x55);
        IOMemoryDescriptor cMem(cBuf.data(), cBuf.size());
        FakeSurface cSurf(&cMem, cw, ch, cst, cBuf.size(), 0x42475241U, 0);

        /* Layer-1-only disable (touch hides cursor: updated=2, disabled=2, surfaces=all NULL). */
        auto l1Off = makeReq(nullptr, dispW, dispH, z, z, 2, 2, 0);
        d.layersMode = 2; d.directOn = true; d.directBoot = false; d.shownSlot = 0; d.topActive = false;
        gPanelBlanked = false;
        gC = {}; gC.cpuPresentArg = 1;
        assert(d.validateSwap(&l1Off) && gC.lastAccepted && gC.lastReason == 0 && !gPanelBlanked);
        d.pendingReq = &l1Off; d.transferred = false; d.flipTopCalls = 0;
        d.kickOnce();
        assert(gC.directToBootCalls == 0 && gC.finishCalls == 1 && !d.transferred && d.flipTopCalls == 0);
        assert(!gPanelBlanked);

        /* Mode 3 with topActive=true: disabling Layer 1 clears DMA via flipTopOnly without blanking. */
        d.layersMode = 3; d.topActive = true; d.flipTopCalls = 0;
        gC = {}; gC.cpuPresentArg = 1;
        assert(d.validateSwap(&l1Off) && gC.lastAccepted && gC.lastReason == 0 && !gPanelBlanked);
        d.pendingReq = &l1Off; d.transferred = false; d.latchRequest = nullptr;
        d.kickOnce();
        assert(gC.directToBootCalls == 0 && d.flipTopCalls == 1 && !d.topActive && d.latchRequest == &l1Off && d.pendingSlot == d.shownSlot);
        d.latchRequest = nullptr; d.transferred = false; d.removeValidated(&l1Off);

        /* Layer-1-only update (cursor move: updated=2, disabled=0, surfaces[0]=NULL, surfaces[1]=128x128). */
        auto l1Move = makeReq(nullptr, dispW, dispH, z, z, 2, 0, 0, 0, 0, 0, &cSurf);
        const uint32_t s1[4] = {0, 0, cw, ch}, d1[4] = {600, 300, cw, ch};
        std::memcpy(l1Move.raw + kRequestRect0 + 16, s1, 16);
        std::memcpy(l1Move.raw + kRequestRect1 + 16, d1, 16);

        /* Mode 2 counts Layer-1-only cursor swaps and rejects them (without blanking). */
        d.layersMode = 2; d.fakeTopOk = true; d.fakeTopFlush = 0x208c0u;
        std::memset(d.layersStats, 0, sizeof(d.layersStats));
        gC = {};
        assert(!d.validateSwap(&l1Move) && d.layersStats[1] == 1 && d.layersStats[6] == 1);
        assert(d.layersStats[2] == (cw | (ch << 16)) && d.layersStats[3] == (600u | (300u << 16)));

        /* Mode 3 accepts Layer-1-only cursor swap and latches via flipTopOnly without touching Layer 0. */
        d.layersMode = 3; d.flipTopCalls = 0; d.topActive = false;
        gC = {}; gC.cpuPresentArg = 1; gC.gpuReady = true;
        assert(d.validateSwap(&l1Move) && gC.lastAccepted && gC.lastReason == 0);
        assert(d.layersStats[1] == 2 && d.layersStats[6] == 1);
        d.pendingReq = &l1Move; d.transferred = false; d.latchRequest = nullptr;
        d.kickOnce();
        assert(gC.directToBootCalls == 0 && d.flipTopCalls == 1 && d.topActive && d.latchRequest == &l1Move && d.pendingSlot == d.shownSlot);
        d.latchRequest = nullptr; d.transferred = false; d.removeValidated(&l1Move);

        /* Regression (cd88cg9-safe): IOMobileFramebufferLegacy::swap_apply_fences_gated sets masks[1] |= 2
         * after validateSwap() when the CPU-drawn cursor surface has no pending fence (2/0/0 -> 2/2/0).
         * kickOnce() MUST still dispatch via flipTopOnly and MUST NOT fall through to directToBoot() / blank. */
        d.layersMode = 3; d.flipTopCalls = 0; d.topActive = false; d.directBoot = false; d.shownSlot = 0;
        gPanelBlanked = false;
        gC = {}; gC.cpuPresentArg = 1; gC.gpuReady = true;
        assert(d.validateSwap(&l1Move) && gC.lastAccepted && gC.lastReason == 0);
        {
            const uint32_t completedMasks[3] = {2, 2, 0};
            std::memcpy(l1Move.raw + kRequestMasks, completedMasks, 12);
        }
        d.pendingReq = &l1Move; d.transferred = false; d.latchRequest = nullptr;
        d.kickOnce();
        assert(gC.directToBootCalls == 0 && !d.directBoot && d.flipTopCalls == 1 && d.topActive &&
               d.latchRequest == &l1Move && d.pendingSlot == d.shownSlot && !gPanelBlanked);
        d.latchRequest = nullptr; d.transferred = false; d.removeValidated(&l1Move);

        /* Same with black background bit set (0x80000002/0x80000000/0xff000000 -> 0x80000002/0x80000002/0xff000000). */
        auto l1MoveBg = makeReq(nullptr, dispW, dispH, z, z, 0x80000002U, 0x80000000U, 0xff000000U, 0, 0, 0, &cSurf);
        std::memcpy(l1MoveBg.raw + kRequestRect0 + 16, s1, 16);
        std::memcpy(l1MoveBg.raw + kRequestRect1 + 16, d1, 16);
        d.flipTopCalls = 0; d.topActive = false;
        gC = {}; gC.cpuPresentArg = 1; gC.gpuReady = true;
        assert(d.validateSwap(&l1MoveBg) && gC.lastAccepted && gC.lastReason == 0);
        {
            const uint32_t completedMasks[3] = {0x80000002U, 0x80000002U, 0xff000000U};
            std::memcpy(l1MoveBg.raw + kRequestMasks, completedMasks, 12);
        }
        d.pendingReq = &l1MoveBg; d.transferred = false; d.latchRequest = nullptr;
        d.kickOnce();
        assert(gC.directToBootCalls == 0 && !d.directBoot && d.flipTopCalls == 1 && d.topActive &&
               d.latchRequest == &l1MoveBg && d.pendingSlot == d.shownSlot);
        d.latchRequest = nullptr; d.transferred = false; d.removeValidated(&l1MoveBg);

        /* Layer 2/3-only disable (updated=4, disabled=4) leaves BOTH Layer 0 and active Layer 1 intact. */
        auto l2Off = makeReq(nullptr, dispW, dispH, z, z, 4, 4, 0);
        d.flipTopCalls = 0; d.topActive = true;
        gC = {}; gC.cpuPresentArg = 1;
        assert(d.validateSwap(&l2Off) && gC.lastAccepted && gC.lastReason == 0 && !gPanelBlanked);
        d.pendingReq = &l2Off; d.transferred = false;
        d.kickOnce();
        assert(gC.directToBootCalls == 0 && d.flipTopCalls == 0 && d.topActive && gC.finishCalls == 1 && !d.transferred);

        d.pendingReq = nullptr; d.layersMode = 1; d.fakeTopOk = false; d.fakeTopFlush = 0; d.topActive = false;
    }

    /* === 8. Background-only black swap never blanks live display or wakes blanked panel; blank->standby race guard === */
    {
        const uint32_t z[4] = {0, 0, 0, 0};
        const uint32_t full[4] = {0, 0, dispW, dispH};
        const uint64_t fst = uint64_t(dispW) * 4;
        std::vector<unsigned char> fBuf(size_t(fst * dispH), 0x33);
        IOMemoryDescriptor fMem(fBuf.data(), fBuf.size());
        FakeSurface fSurf(&fMem, dispW, dispH, fst, fBuf.size(), 0x42475241U, 0);

        /* Background-only (0x80000000/0x80000000/0xff000000) while desktop is live: no directToBoot, no standby, keeps directBoot=false. */
        auto bgOnly = makeReq(nullptr, dispW, dispH, z, z, 0x80000000U, 0x80000000U, 0xff000000U);
        d.layersMode = 3; d.directOn = true; d.directBoot = false; d.shownSlot = 0; d.topActive = true;
        gPanelBlanked = false; native_legacy_panel_off = 0;
        gC = {}; gC.cpuPresentArg = 1;
        assert(d.validateSwap(&bgOnly) && gC.lastAccepted && gC.lastReason == 0 && !gPanelBlanked);
        d.pendingReq = &bgOnly; d.transferred = false;
        d.kickOnce();
        assert(gC.directToBootCalls == 0 && gC.standbyOffCalls == 0 && gC.standbyOnCalls == 0);
        assert(!d.directBoot && d.shownSlot == 0 && d.topActive && !d.transferred && gC.finishCalls == 1);

        /* Background-only while panel is already blanked must NOT accidentally wake standby. */
        gPanelBlanked = true; native_legacy_panel_off = 1;
        gC = {}; gC.cpuPresentArg = 1;
        assert(d.validateSwap(&bgOnly) && gC.lastAccepted && gC.lastReason == 0);
        assert(gPanelBlanked && native_legacy_panel_off == 1 && gC.standbyOnCalls == 0);
        d.removeValidated(&bgOnly);

        /* Real blank followed by a queued Layer-0 frame validated BEFORE the blank runs kickOnce:
         * kickOnce(blank) must NOT fire a stale sheng_display_standby_notify(true)! */
        auto realBlank = makeReq(nullptr, dispW, dispH, z, z, 1, 1, 0);
        auto nextFrame = makeReq(&fSurf, dispW, dispH, full, full, 1, 0, 0);
        d.layersMode = 3; d.directOn = true; d.directBoot = false; d.shownSlot = 0; d.topActive = false;
        gPanelBlanked = false; native_legacy_panel_off = 0;
        gC = {}; gC.cpuPresentArg = 1;
        assert(d.validateSwap(&realBlank) && gC.lastReason == 5 && gPanelBlanked);
        assert(d.validateSwap(&nextFrame) && gC.lastReason == 0 && !gPanelBlanked && gC.standbyOnCalls == 1);
        d.pendingReq = &realBlank; d.transferred = false;
        d.kickOnce();
        assert(gC.directToBootCalls == 1 && gC.standbyOffCalls == 0);
        d.removeValidated(&nextFrame);

        /* Genuine final blank (gPanelBlanked stays true and queue empty after finishTransfer) DOES notify standby(true). */
        d.directBoot = false; d.shownSlot = 0; gPanelBlanked = false; native_legacy_panel_off = 0;
        gC = {}; gC.cpuPresentArg = 1;
        assert(d.validateSwap(&realBlank) && gC.lastReason == 5 && gPanelBlanked);
        d.pendingReq = &realBlank; d.nextUntaken = nullptr; d.transferred = false;
        d.kickOnce();
        assert(gC.directToBootCalls == 1 && gC.standbyOffCalls == 1);
        d.pendingReq = nullptr; d.layersMode = 1; gPanelBlanked = false; native_legacy_panel_off = 0;
    }

    /* === 9. >8-deep urgent-cursor burst, 64-cap non-eviction + >10s zombie reclaim, and multithreaded CAS === */
    {
        d.clearValidated();
        d.layersMode = 3; d.directOn = true; d.directBoot = false; d.shownSlot = 0; d.fakeTopOk = true; d.fakeTopFlush = 0x208c0u;
        const uint32_t cSrc[4] = {0, 0, 128, 128}, cDst[4] = {1426, 722, 128, 128}, z[4] = {0, 0, 0, 0};
        std::vector<unsigned char> cBuf(128 * 128 * 4, 0xaa);
        IOMemoryDescriptor cMem(cBuf.data(), cBuf.size());
        FakeSurface cSurf(&cMem, 128, 128, 512, cBuf.size(), 0x42475241U, 0);

        /* 9a. Live cd88cg12 repro (swapId 11175..11190): 16 concurrent swaps (> old cap 8). */
        auto makeCursorSwap = [&]() {
            auto r = makeReq(nullptr, dispW, dispH, z, z, 2, 0, 0, 0, 0, 0, &cSurf);
            std::memcpy(r.raw + kRequestRect0 + 16, cSrc, 16);
            std::memcpy(r.raw + kRequestRect1 + 16, cDst, 16);
            return r;
        };
        std::vector<OriginalLegacySwapRequest> burst(16);
        gFakeClockUs = 1000000;
        for (unsigned i = 0; i < 16; ++i) {
            burst[i] = makeCursorSwap();
            assert(d.validateSwap(&burst[i]) && gC.lastAccepted && gC.lastReason == 0);
        }
        assert(d.validatedCount() == 16);
        assert(d.isValidated(&burst[0]));
        /* Retire 1..15 first (urgent cursor TAILQ_INSERT_HEAD drain); burst[0] must survive and kick cleanly. */
        for (unsigned i = 1; i < 16; ++i) d.removeValidated(&burst[i]);
        assert(d.validatedCount() == 1 && d.isValidated(&burst[0]));
        const uint32_t noHeadBefore = native_legacy_swapstat[4];
        d.pendingReq = &burst[0]; d.transferred = false; d.latchRequest = nullptr; d.flipTopCalls = 0;
        d.kickOnce();
        assert(native_legacy_swapstat[4] == noHeadBefore && d.flipTopCalls == 1 && d.latchRequest == &burst[0]);
        d.latchRequest = nullptr; d.transferred = false; d.removeValidated(&burst[0]);
        assert(d.validatedCount() == 0);

        /* 9b. Fill all 64 live slots: 65th validateSwap is rejected (reason=6) without evicting live slot 0. */
        std::vector<OriginalLegacySwapRequest> full64(66);
        gFakeClockUs = 2000000;
        for (unsigned i = 0; i < 64; ++i) {
            full64[i] = makeCursorSwap();
            assert(d.validateSwap(&full64[i]) && gC.lastAccepted);
        }
        assert(d.validatedCount() == 64);
        full64[64] = makeCursorSwap();
        gC = {};
        assert(!d.validateSwap(&full64[64]) && !gC.lastAccepted && gC.lastReason == 6);
        assert(d.isValidated(&full64[0]) && !d.isValidated(&full64[64]));

        /* Advance past >10 s zombie threshold: 65th swap reclaims a stale slot and succeeds. */
        gFakeClockUs = 13000000;
        gC = {};
        assert(d.validateSwap(&full64[64]) && gC.lastAccepted && gC.lastReason == 0);
        assert(d.isValidated(&full64[64]) && d.validatedCount() == 64);
        d.clearValidated();
        assert(d.validatedCount() == 0);

        /* 9c. Multithreaded concurrent addValidated/removeValidated (WindowServer render vs cursor threads). */
        std::vector<OriginalLegacySwapRequest> pool(64);
        std::vector<std::thread> workers;
        for (unsigned t = 0; t < 4; ++t) {
            workers.emplace_back([&, t]() {
                for (unsigned round = 0; round < 500; ++round) {
                    for (unsigned j = 0; j < 16; ++j) {
                        const auto *r = &pool[t * 16 + j];
                        assert(d.addValidated(r));
                        assert(d.isValidated(r));
                    }
                    for (unsigned j = 0; j < 16; ++j) {
                        const auto *r = &pool[t * 16 + j];
                        assert(d.isValidated(r));
                        d.removeValidated(r);
                    }
                }
            });
        }
        for (auto &w : workers) w.join();
        assert(d.validatedCount() == 0);
        d.pendingReq = nullptr; d.layersMode = 1; d.fakeTopOk = false; d.fakeTopFlush = 0;
    }

    /* === 10. System-sleep flip skip (no gated DPU MMIO) + layersControl 1-layer fallback when directOn/dpuSetup fails === */
    {
        d.clearValidated();
        const uint32_t full[4] = {0, 0, dispW, dispH}, cSrc[4] = {0, 0, 128, 128}, cDst[4] = {300, 400, 128, 128}, z[4] = {0, 0, 0, 0};
        std::vector<unsigned char> fBuf(dispW * dispH * 4, 0x33), cBuf(128 * 128 * 4, 0xaa);
        IOMemoryDescriptor fMem(fBuf.data(), fBuf.size()), cMem(cBuf.data(), cBuf.size());
        FakeSurface fSurf(&fMem, dispW, dispH, dispW * 4, fBuf.size(), 0x42475241U, 0);
        FakeSurface cSurf(&cMem, 128, 128, 512, cBuf.size(), 0x42475241U, 0);

        /* 10a. Late direct full-screen flip during system sleep (wait_awake returns false): retires cleanly, zero DPU flip. */
        auto lateFull = makeReq(&fSurf, dispW, dispH, full, full, 1, 0, 0);
        d.layersMode = 3; d.directOn = true; d.directBoot = false; d.shownSlot = 0; d.fakeTopOk = true; d.fakeTopFlush = 0x208c0u;
        gC = {}; gC.standbyAwake = false;
        assert(d.validateSwap(&lateFull) && gC.lastAccepted);
        d.pendingReq = &lateFull; d.transferred = false; d.latchRequest = nullptr; d.flipCalls = 0; d.flipTopCalls = 0;
        d.kickOnce();
        assert(gC.waitAwakeCalls == 1 && d.flipCalls == 0 && d.flipTopCalls == 0 && gC.directToBootCalls == 0);
        assert(d.latchRequest == nullptr && !d.transferred && d.validatedCount() == 0 && gC.finishCalls == 1);

        /* 10b. Late layer1-only cursor flip during system sleep: retires cleanly, zero flipTopOnly. */
        auto lateCursor = makeReq(nullptr, dispW, dispH, z, z, 2, 0, 0, 0, 0, 0, &cSurf);
        std::memcpy(lateCursor.raw + kRequestRect0 + 16, cSrc, 16);
        std::memcpy(lateCursor.raw + kRequestRect1 + 16, cDst, 16);
        gC = {}; gC.standbyAwake = false;
        assert(d.validateSwap(&lateCursor) && gC.lastAccepted);
        d.pendingReq = &lateCursor; d.transferred = false; d.flipTopCalls = 0;
        d.kickOnce();
        assert(gC.waitAwakeCalls == 1 && d.flipTopCalls == 0 && d.validatedCount() == 0 && gC.finishCalls == 1);

        /* 10c. Late blank swap during system sleep: retires cleanly, zero directToBoot MMIO. */
        auto lateBlank = makeReq(nullptr, dispW, dispH, z, z, 1, 1, 0);
        gC = {}; gC.standbyAwake = false;
        assert(d.validateSwap(&lateBlank) && gC.lastReason == 5);
        d.pendingReq = &lateBlank; d.transferred = false;
        d.kickOnce();
        assert(gC.waitAwakeCalls == 1 && gC.directToBootCalls == 0 && d.validatedCount() == 0 && gC.finishCalls == 1);

        /* 10d. layersControl(1, 3) falls back cleanly to 1-layer when directOn is false or dpuSetupLoad fails. */
        d.directOn = false; d.fakeDpuSetupOk = true; d.publishedLayers = 2; d.layersMode = 3;
        assert(d.layersControl(1, 3) == -1 && d.layersMode == 1 && d.layersStats[0] == 1 && d.publishedLayers == 1);
        d.directOn = true; d.fakeDpuSetupOk = false; d.publishedLayers = 2; d.layersMode = 3;
        assert(d.layersControl(1, 3) == -1 && d.layersMode == 1 && d.layersStats[0] == 1 && d.publishedLayers == 1);
        d.directOn = true; d.fakeDpuSetupOk = true;
        assert(d.layersControl(1, 3) == 0 && d.layersMode == 3 && d.layersStats[0] == 3 && d.publishedLayers == 2);
        d.pendingReq = nullptr; d.layersMode = 1; d.fakeTopOk = false; d.fakeTopFlush = 0; gC = {};
    }

    std::puts("PASS: NativeLegacyDisplay validateSwap/tryStageNext/kickOnce/finishTransfer verification");
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix='gop-scaled-swap-') as directory:
    root = Path(directory)
    (root / 'methods.inc').write_text('\n'.join([validated_core, validated_count, add_validated_method, stage_method, layers_ctrl_method, kick_host, retire_en_method, finish_method, validate_method]))
    (root / 'test.cpp').write_text(harness)
    subprocess.run([os.environ.get('CXX', 'c++'), '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror', '-pthread',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                    '-I', str(repo),
                    str(root / 'test.cpp'), '-o', str(root / 'test')], check=True)
    subprocess.run([str(root / 'test')], check=True)
