#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Run NativeLegacyDisplay's actual multi-layer methods (directSlot, directToBoot,
validateSwapMultiLayer, kickOnceMultiLayer, latchTick, slot pinning, and SMMU slot mask
isolation) under ASan/UBSan against the hardened ActiveDpuBackend/MMIO-guard tree."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile

repo = Path(sys.argv[1]).resolve().parent if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]
source = Path(sys.argv[1]) if len(sys.argv) > 1 else repo / 'NativeLegacyDisplay.cpp'
text = source.read_text()

def extract(start_marker, end_marker):
    if start_marker not in text:
        raise SystemExit(f'FAIL: missing {start_marker!r}')
    s = text.index(start_marker)
    if end_marker not in text[s:]:
        raise SystemExit(f'FAIL: missing {end_marker!r} after {start_marker!r}')
    e = text.index(end_marker, s)
    return text[s:e].replace(' override', '')

ml_types_and_helpers = extract('    struct MultiLayerLayerPlan {', '    IOMemoryMap *mdpMap=nullptr;')
hw_vblank_method = extract('    void hwVblankTick() {', '    static constexpr uint32_t kVig[2]=')
flip_layers_method = extract('    // Multi-layer DPU backend flip:', '    // The slot that holds this surface')
direct_slot_method = extract('    static bool validUbwcCoverage(', '    // Multi-layer GPU fence wait')
# Strip flipLayers from direct_slot_method since flip_layers_method already extracts it.
direct_slot_method = direct_slot_method[:direct_slot_method.index('    // Multi-layer DPU backend flip:')] + direct_slot_method[direct_slot_method.index('    // The slot that holds this surface'):]
fence_tick_method = extract('    void fenceTick(bool fromIrq=false) {', '    // Non-blocking MMIO readiness check')
latch_tick_method = extract('    void latchTick() {', '    // Back to the boot loader')
direct_to_boot_method = extract('    enum class BootTransition : uint8_t {', '    bool vsyncWanted() const {')
vsync_tick_method = extract('    void vsyncTick() {', '    void startVsync() {')
kick_ml_method = extract('    // Multi-layer direct scanout execution path.', '    void kickOnce() {')
validate_ml_method = extract('    bool mlBuildSwapPlan(', '    bool validateSwap(')

methods_code = '\n'.join([
    ml_types_and_helpers,
    '    void allocateStartPages() {\n' +
        extract('        const uint32_t wantPages=', '        IOWorkLoop *loop=getWorkLoop();') + '    }',
    '    void finishSnapshot() { auto *d=this;\n' +
        extract('            const auto rel=d->snapshotPin.end();', '            return kIOReturnSuccess;') + '    }',
    extract('    bool mlSupportsPlan(', '    void releaseDirectResources()'),
    extract('    bool expireParkedReslot()', '    void consumePendingQueueKick()'),
    extract('    uint64_t validatedRetrySince[8];', '    const NativeDpuBackendOps *backendStartedOps'),
    extract('    uint32_t scanoutSlotMask()', '    void armBackendFlipRetry()'),
    extract('    bool cancelSwapsAfterTimeout()', '\n#endif\n#if defined(NATIVE_LEGACY_CLEAR_SWAP_QUEUE)'),
    extract('    uint32_t desiredDirectLayers()', '    void publishInitialLayerProperties()'),
    extract('    enum class ConfirmedScanout', '    bool queueHasNonBlankAfter('),
    extract('    void failUnshownSwap(', '    // Run diagnostics and staging'),
    extract('    bool gpuWroteLayers(', "    // A provider's failed query"),
    extract('    bool retireSwap(', '    // Separately gated retirement'),
    extract('    void beginBootConfirmation(', '    // Polls an unconfirmed boot flip'),
    extract('    bool pollBootConfirmOnce(', '        const int slot=backendFlipSlot;').rsplit(
        '        const OriginalLegacySwapRequest *request=backendFlipRequest;', 1)[0] + '        return false;\n    }',
    extract('    void refreshFrameBackend()', '    // Distinguishing refusals:'),
    extract('    bool submitDeadlineExpired(', '    enum class BootCaller'),
    extract('    FlipOutcome flip(', '    // Bounded deferral of a frame'),
    extract('    void clear_up_swap_queue_gated()', '\n#endif\n#if defined(NATIVE_LEGACY_MACOS)'),
    '    void stopRevoke() { auto *d=this;\n' +
        extract('            const uint32_t beforeBoot=', '            d->fenceFor=nullptr;') + '    }',

    hw_vblank_method,
    flip_layers_method,
    direct_slot_method,
    fence_tick_method,
    latch_tick_method,
    direct_to_boot_method,
    vsync_tick_method,
    kick_ml_method,
    '    void beginCopyFallback(const OriginalLegacySwapRequest *request) {\n'
    '        PE_Video video=gVideo; const auto width=dispW,height=dispH;\n' +
        extract('        BootWrite write;\n        if(!beginBootWrite(write))return;\n        if(directOn',
                '        bootPreFilledBlack=false;\n        noteScanTaken(request,&scanBlank);') +
    '        assert(false && "expected deferred copy");\n    }',
    validate_ml_method,
]).replace('IOMobileFramebufferLegacy::', '').replace('clear_up_swap_queue_gated();', 'familyClear();').replace('__asm__ volatile("dsb sy" ::: "memory");', '')

harness = r'''
#include "NativeLegacyRequest.h"
#include "NativeDpuBackend.h"
#include "NativeGOPWire.h"
#include "NativeLatchSchedule.h"
#include "NativeScanReturn.h"
#include "NativeSnapshotPin.h"
#include "NativeTimedPresent.h"
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>
#include <thread>
#include <functional>

using IOReturn = int32_t;
using IOByteCount = uint64_t;
using IOInterruptState = int;
using addr64_t = uint64_t;
struct IOSimpleLock { int dummy; };

static constexpr IOReturn kIOReturnSuccess = 0;
static constexpr IOReturn kIOReturnBadArgument = -536870206;
static constexpr IOReturn kIOReturnNotReady = -536870184;
static constexpr IOReturn kIOReturnUnsupported = -536870201;
static constexpr uint32_t kIOMemoryMapperNone = 0;

static constexpr unsigned kRequestRect0 = 17, kRequestRect1 = 81;
static constexpr unsigned kRequestMasks = 1144, kRequestOptions = 1156, kRequestDims = 1168;
static constexpr unsigned kRequestSurfaces = 3336;
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
static constexpr unsigned kRequestSwapInfoA = 1200, kRequestSwapInfoB = 1208;
static uint32_t native_legacy_frame_lag[8];
static uint64_t mach_continuous_time() { return 0; }
#endif

struct IOLock { int dummy; };
static void IOLockLock(IOLock *) {}
static void IOLockUnlock(IOLock *) {}
static IOLock *gPhase1LatchLock = nullptr;
struct Phase1DisplayLatchRecord {
    uint64_t latch_confirm_us, flip_submit_us, validated_us, content_hash64;
    uint32_t content_gen, obs5_frame_id, fence_wait_us;
    uint16_t vsync_hz;
    uint8_t slot, flags;
};
struct Phase1E1Record {
    uint64_t flip_submit_us, flush_cleared_us;
    uint32_t validated_delta_us, fence_start_delta_us, surf_wait_us, global_wait_us;
    uint32_t global_target, surf_target0, surf_target1;
    uint16_t flags, slot;
};
static constexpr uint32_t kPhase1LatchRingCap = 16;
static constexpr uint32_t kPhase1E1RingCap = 16;
static Phase1DisplayLatchRecord *gPhase1LatchRing = nullptr;
static Phase1E1Record *gPhase1E1Ring = nullptr;
static uint64_t gPhase1LatchWritten = 0, gPhase1E1Written = 0;
struct Phase1Write { Phase1Write() {} ~Phase1Write() {} };
static void obsInc(unsigned, uint64_t = 1) {}
static void obsSet(unsigned, uint64_t) {}
static uint64_t native_legacy_latch_stats[3];
enum { GpuTraceDisplayLatch = 21, GpuTraceDisplayFence = 22 };
static uint64_t native_legacy_last_display_wait = 0;
static unsigned native_legacy_swap_timeouts = 0;
static void sheng_gpu_note_display_wait() {}
static void native_legacy_retirement_observed(void *) {}

template <class... Args> static void gpuTraceEvent(unsigned, unsigned, Args...) {}
static unsigned native_legacy_refresh_hz() { return 120u; }

static IOSimpleLock *IOSimpleLockAlloc() { return new IOSimpleLock{}; }
static void *IOMallocZero(size_t n) { return std::calloc(1, n); }
static void *IOMallocData(size_t n) { return std::malloc(n); }
static void IOFree(void *p, size_t) { std::free(p); }
static IOInterruptState IOSimpleLockLockDisableInterrupt(IOSimpleLock *) { return 0; }
static void IOSimpleLockUnlockEnableInterrupt(IOSimpleLock *, IOInterruptState) {}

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
    unsigned retains = 1;
    OSObject() : cls("OSObject") {}
    explicit OSObject(const char *c) : cls(c) {}
    bool metaCast(const char *name) const { return cls && std::strcmp(cls, name) == 0; }
    void retain() { ++retains; }
    void release() { assert(retains > 0); --retains; }
};
#define OSSafeReleaseNULL(p) do { if (p) { (p)->release(); (p) = nullptr; } } while (0)

struct IOMemoryMap {
    void *va;
    uint64_t pa;
    uint64_t len;
    uint64_t getVirtualAddress() const { return reinterpret_cast<uintptr_t>(va); }
    uint64_t getPhysicalAddress() const { return pa; }
    uint64_t getLength() const { return len; }
};

struct IOMemoryDescriptor : OSObject {
    uint64_t basePa;
    uint64_t len;
    int prepared = 0;
    unsigned prepareCount = 0;
    unsigned completeCount = 0;
    IOMemoryDescriptor(uint64_t pa, uint64_t l) : OSObject("IOMemoryDescriptor"), basePa(pa), len(l) {}
    uint64_t getLength() const { return len; }
    IOReturn prepare() { ++prepared; ++prepareCount; return kIOReturnSuccess; }
    IOReturn complete() { assert(prepared > 0); --prepared; ++completeCount; return kIOReturnSuccess; }
    addr64_t getPhysicalSegment(IOByteCount off, IOByteCount *outLen, uint32_t) const {
        if (off >= len) { *outLen = 0; return 0; }
        *outLen = len - off;
        return basePa + off;
    }
};

struct FakeSurface : OSObject {
    IOMemoryDescriptor *mem;
    uint64_t w, h, stride, alloc;
    uint32_t fmt, planes;
    native_dpu::VideoPlane plane[2] = {};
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
// The ABI can supply strong stubs even when planar support is absent.
uint64_t native_legacy_surface_plane_stride(OSObject *s,uint32_t i) { return static_cast<FakeSurface *>(s)->plane[i].row; }
uint64_t native_legacy_surface_plane_offset(OSObject *s,uint32_t i) { return static_cast<FakeSurface *>(s)->plane[i].offset; }
uint64_t native_legacy_surface_plane_width(OSObject *s,uint32_t i) { return static_cast<FakeSurface *>(s)->plane[i].width; }
uint64_t native_legacy_surface_plane_height(OSObject *s,uint32_t i) { return static_cast<FakeSurface *>(s)->plane[i].height; }
uint64_t native_legacy_surface_plane_element(OSObject *s,uint32_t i) { return static_cast<FakeSurface *>(s)->plane[i].element; }
uint64_t native_legacy_surface_plane_size(OSObject *s,uint32_t i) { return static_cast<FakeSurface *>(s)->plane[i].size; }
OSObject *native_legacy_surface_copy_value(OSObject *,const char *,uint32_t *) { return nullptr; }
''' + extract('static inline bool nativeYuvPlaneBindingsPresent()', 'static inline bool nativeDirectRgbFormat(') + r'''
''' + extract('static inline uint64_t nativeSurfaceStride(', 'static inline uint8_t nativeReadSurfaceTransfer(') + r'''
static bool nativeBgra(uint32_t f, uint32_t p) { return (f == 0x42475241U && !p) || (f == 0x26424741U && p <= 1); }
static bool nativeHalf(uint32_t f, uint32_t p) { return f == 0x52476841U && !p; }
static bool nativeScanoutFormat(uint32_t f, uint32_t p) { return nativeBgra(f, p) || nativeHalf(f, p); }
static bool nativeDirectRgbFormat(uint32_t f, uint32_t p, bool a10, bool a16) {
    return nativeBgra(f, p) || (a10 && f == native_dpu::kFmtL10r && !p) || (a16 && nativeHalf(f, p));
}
static uint8_t nativeReadSurfaceTransfer(OSObject *, uint32_t, uint32_t) { return 0; }


static uint32_t native_legacy_formats[10];
static uint32_t native_legacy_swapstat[16];
static uint32_t native_legacy_direct[14];
static uint64_t native_legacy_e1_stats[16];
static uint32_t native_legacy_panel_off;
extern "C" volatile uint32_t sheng_system_sleeping __attribute__((weak)) = 0;
static bool gPanelBlanked = false;
static const NativeDpuBackendOps *gDpuBackendOps = nullptr;
static uint64_t gDpuBackendGen = 1;
static bool gWriterBusy = false;
static uint64_t gVblankOwner = 1;

static bool gRoutingDetached = false;

static uint64_t gLifecycleLock = 0;
static bool gBackendFenceRequired = false;
struct BackendGuard { explicit BackendGuard(uint64_t &) {} };
static bool gBackendContended = false;
struct ActiveDpuBackend {
    const NativeDpuBackendOps *ops = nullptr;
    uint64_t gen = 0;
    bool contended = false;
    ActiveDpuBackend() = default;
    ActiveDpuBackend(const NativeDpuBackendOps *o, uint64_t g, bool c) : ops(o), gen(g), contended(c) {}
    void release() {}
};
static ActiveDpuBackend loadActiveDpuBackend() {
    if (gBackendContended) return {nullptr, 0, true};
    return {gDpuBackendOps, gDpuBackendGen, false};
}
static bool linearEligible(uint64_t) { return true; }
static PE_Video gVideo = {};
static uint32_t gMappedSlotMask = 0;
static uint32_t gLastBootFlipIova = 0, gLastBootFlipStride = 0;
static unsigned gBootFlipCalls = 0, gBootLayoutChecks = 0, gLinearCalls = 0;
static bool shengBootOnly = false;
static unsigned gLastValReason = 99;
static bool gLastValAccepted = false;
static unsigned gStandbyNotifyOff = 0, gStandbyNotifyOn = 0;
static unsigned gStandbyWaitAwakeCalls = 0;
static unsigned gStandbyOrderSeq = 0, gWaitAwakeSeq = 0, gBlankFalseSeq = 0, gFrameCounterSeq = 0;
static unsigned gVblankArmTrue = 0, gVblankArmFalse = 0;
static bool gVblankHwArmed = false;
static uint64_t gHwVblankLastAbs = 0;
static unsigned gVsyncNotifyCalls = 0, gVsyncObservedLast = 99;
static bool gMmioReady = true;
static bool gStandbyAwake = true;
static constexpr uint64_t kBackendConfirmTimeoutNs = 500000000ull;

static struct BackendMock {
    unsigned presentCalls = 0;
    unsigned canScanoutCalls = 0;
    unsigned lastLayerCount = 0;
    uint32_t lastBg = 0;
    uint32_t lastActiveMask = 0;
    bool lastFastFlip = false;
    unsigned reserveCalls = 0;
    uint32_t lastReserveCount = 0;
    unsigned blankCalls = 0;
    bool lastBlank = false;
    uint32_t fc = 100;
    uint32_t ctlFlushReg = 0;
    uint32_t pendingFlushMask = 0;
    unsigned pollLatchedCalls = 0;
    unsigned pollLatchedTrueCalls = 0;
    unsigned scanoutReleasedCalls = 0;
    uint64_t armedKeys[native_dpu::kMaxLayers] = {};
    uint64_t shownKeys[native_dpu::kMaxLayers] = {};
    bool refusePresent = false, deferBoot = false;
    uint32_t submitted = 1, retired = 1;
    uint64_t pollDelayUs = 0;
    bool ubwcReady = true;
    uint64_t ubwcAnchor = 0;
    IOMemoryDescriptor *ubwcComp = nullptr;
    uint32_t ubwcTotal = 0, ubwcOff = 0, ubwcPitch = 0, ubwcFlag = 0;
    bool ubwcForceRetainFail = false;
    bool ubwcForceMatch = false;
    bool ubwcMatchOverride = false;
    bool canScanoutEnforceSmartDma = false;
    bool presentForceFail = false;
    native_dpu::LayerDesc lastDryLayers[native_dpu::kMaxLayers] = {};
} gB;

static bool native_dpu_ubwc_ready(void) { return gB.ubwcReady; }
static bool native_dpu_retain_ubwc_companion(uint64_t anchor_pa, IOMemoryDescriptor **out_comp,
    uint32_t *out_total, uint32_t *out_off, uint32_t *out_pitch, uint32_t *out_flag) {
    if (out_comp) *out_comp = nullptr;
    if (!gB.ubwcAnchor || anchor_pa != gB.ubwcAnchor || gB.ubwcForceRetainFail) return false;
    if (gB.ubwcComp) { gB.ubwcComp->retain(); gB.ubwcComp->prepare(); }
    if (out_comp) *out_comp = gB.ubwcComp;
    if (out_total) *out_total = gB.ubwcTotal;
    if (out_off) *out_off = gB.ubwcOff;
    if (out_pitch) *out_pitch = gB.ubwcPitch;
    if (out_flag) *out_flag = gB.ubwcFlag;
    return true;
}
static bool native_dpu_query_ubwc_surface(uint64_t anchor_pa, uint32_t *out_total,
    uint32_t *out_off, uint32_t *out_pitch, uint32_t *out_flag) {
    if (!gB.ubwcAnchor || anchor_pa != gB.ubwcAnchor) return false;
    if (out_total) *out_total = gB.ubwcTotal;
    if (out_off) *out_off = gB.ubwcOff;
    if (out_pitch) *out_pitch = gB.ubwcPitch;
    if (out_flag) *out_flag = gB.ubwcFlag;
    return true;
}
static bool native_dpu_ubwc_companion_matches(uint64_t anchor_pa, const IOMemoryDescriptor *comp_desc, bool cur_active) {
    if (gB.ubwcForceMatch) return true;
    if (gB.ubwcMatchOverride) {
        return cur_active ? (anchor_pa == gB.ubwcAnchor && comp_desc == gB.ubwcComp) : (anchor_pa != gB.ubwcAnchor);
    }
    const bool found = (gB.ubwcAnchor != 0u && anchor_pa == gB.ubwcAnchor);
    return (found == cur_active) && (!found || gB.ubwcComp == comp_desc);
}
static std::function<void()> beforeSlotMap;
static bool refuseMapping = false;
static uint32_t native_ufs_dpu_map(unsigned slot, const uint64_t *, unsigned count) {
    if (beforeSlotMap) beforeSlotMap();
    assert(slot < 12u);
    assert(count > 0u);
    if (refuseMapping) return 0;
    gMappedSlotMask |= (1u << slot);
    return 0x10000000U + slot * 0x04000000U;
}
static uint64_t scanoutAnchors[12] = {};
static unsigned anchorClears[12] = {};
static void native_dpu_set_scanout_slot(unsigned k, uint64_t anchor) {
    assert(k < 12);
    assert(anchor); // compare-and-clear is available
    scanoutAnchors[k] = anchor;
}
static void native_dpu_clear_scanout_slot_if_matches(unsigned k, uint64_t anchor) {
    assert(k < 12 && anchor);
    ++anchorClears[k];
    if (scanoutAnchors[k] == anchor) scanoutAnchors[k] = 0;
}
''' + extract('static constexpr unsigned kProtectedScanoutSlots=', '// Registry mutations serialize') + r'''
''' + extract('extern "C" bool native_dpu_scanout_busy(uint64_t surfaceKey) {', 'extern "C" bool native_adreno_scanout_busy') + r'''
''' + extract('struct NativeAdrenoSurfaceFenceInfo {', 'extern "C" bool native_adreno_both_rings_fences') + r'''
extern "C" void native_adreno_scanout_released(void) {}
static bool native_adreno_both_rings_fences(uint32_t *,uint32_t *,uint32_t *,uint32_t *) { return false; }
static bool native_adreno_surface_fence(uint64_t,uint64_t,uint64_t,NativeAdrenoSurfaceFenceInfo *) { return false; }
static bool native_adreno_fences_detail(uint32_t *,uint32_t *,uint32_t *) { return false; }
static bool native_adreno_fences(uint32_t *,uint32_t *) { return false; }
static void native_adreno_arm_display_watch(uint32_t,uint32_t,uint32_t,bool) {}
static bool native_adreno_ring_done_lockfree(uint32_t *,uint32_t *) { return false; }
static std::function<void()> duringWake, duringCan, duringQuery, duringPoll;
static void sheng_dpu_vblank_arm(bool on) {
    gVblankHwArmed = on;
    if (on) ++gVblankArmTrue; else ++gVblankArmFalse;
}
static uint64_t sheng_dpu_vblank_last_abs(void) { return gHwVblankLastAbs; }
static void sheng_display_standby_notify(bool off) {
    if (off) ++gStandbyNotifyOff; else ++gStandbyNotifyOn;
}
static bool sheng_display_standby_mmio_ready(void) { return gMmioReady; }
static bool sheng_display_standby_wait_awake(void) {
    ++gStandbyWaitAwakeCalls;
    if (duringWake) duringWake();
    gWaitAwakeSeq = ++gStandbyOrderSeq;
    return gStandbyAwake;
}
static void native_adreno_disarm_display_watch(void) {}
static void native_legacy_vsync_notify(void *, uint64_t, uint64_t, uint64_t) { ++gVsyncNotifyCalls; }
static void native_legacy_vsync_observed(unsigned ev, unsigned) { gVsyncObservedLast = ev; }
static int PE_current_console(PE_Video *v) { *v = gVideo; return 0; }
static unsigned mmuState = 0x80000000U;
static unsigned *mmuStatePtr = &mmuState;
#define native_ufs_dpu_state (*mmuStatePtr)
static unsigned explicitLayers = 0;
static bool PE_parse_boot_argn(const char *name, void *out, int len) {
    if (!std::strcmp(name, "dpu-layers")) {
        if (!explicitLayers) return false;
        std::memcpy(out, &explicitLayers, sizeof(explicitLayers));
        return true;
    }
    assert(len == 4);
    unsigned v = !std::strcmp(name, "dpu-scanout") ? 2 : 1;
    std::memcpy(out, &v, 4);
    return true;
}
static uint64_t gNowUs = 1000;
static uint64_t mach_absolute_time() { return gNowUs * 24ULL; }
#if !defined(NATIVE_LEGACY_MACOS) || !NATIVE_LEGACY_MACOS
static uint64_t mach_continuous_time() { return gNowUs * 24ULL; }
#endif
static void absolutetime_to_nanoseconds(uint64_t abs, uint64_t *outNs) { *outNs = (abs * 1000ULL) / 24ULL; }
static void nanoseconds_to_absolutetime(uint64_t ns, uint64_t *outAbs) { *outAbs = (ns * 24ULL) / 1000ULL; }
static bool native_legacy_prepare_scanout() { return true; }
static void native_legacy_swap_stage(unsigned) {}
static void native_legacy_frame_observed(unsigned, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t) {}
static void native_legacy_swap_validation_observed(bool accepted, unsigned reason, const void *, const void *) {
    gLastValAccepted = accepted;
    gLastValReason = reason;
}
static void native_legacy_surface_rejected(uint64_t, uint64_t, uint32_t, uint32_t, uint64_t, uint64_t, uint64_t) {}
static void native_legacy_transfer_observed(IOReturn, const void *, uint64_t) {}
static void noteSurface(OSObject *, IOMemoryDescriptor *) {}
static void countFormat(unsigned i) { ++native_legacy_formats[i]; }

static bool isBootLayout(const native_dpu::LayerDesc *layers, uint32_t count) {
    return count == 1 && !layers[0].surface.first && layers[0].iova == gVideo.v_baseAddr;
}
static bool mockCanScanout(void *, const native_dpu::LayerDesc *layers, uint32_t count) {
    if (isBootLayout(layers, count)) ++gBootLayoutChecks;
    ++gB.canScanoutCalls;
    for (unsigned i = 0; i < native_dpu::kMaxLayers; ++i) {
        gB.lastDryLayers[i] = (layers && i < count) ? layers[i] : native_dpu::LayerDesc{};
    }
    if (gB.canScanoutEnforceSmartDma && layers) {
        unsigned activeCount = 0, mrCount = 0;
        for (uint32_t i = 0; i < count && i < native_dpu::kMaxLayers; ++i) {
            if (!layers[i].active) continue;
            ++activeCount;
            if (layers[i].ubwc.active) assert(!layers[i].mrEligible);
            if (layers[i].mrEligible && !layers[i].ubwc.active && !layers[i].geom.scaled()) ++mrCount;
        }
        // Mimics 3-pipe RM needing at least one SmartDMA pair (>=2 mrEligible layers) to pack 4 layers.
        if (activeCount >= 4u && mrCount < 2u) return false;
    }
    if (duringCan) duringCan();
    return true;
}
static bool mockPresentBg(void *, const native_dpu::LayerDesc *layers, uint32_t count,
                          uint32_t bg, bool fastFlip, uint64_t *) {
    if (isBootLayout(layers, count)) {
        ++gBootFlipCalls;
        gLastBootFlipIova = layers[0].iova;
        gLastBootFlipStride = layers[0].stride;
        if (gB.deferBoot || (shengBootOnly && gLastBootFlipIova != 0xb8000000U)) return false;
    } else ++gB.presentCalls;
    if (gB.refusePresent || gB.presentForceFail) return false;
    gB.lastLayerCount = count;
    gB.lastBg = bg;
    gB.lastFastFlip = fastFlip;
    gB.lastActiveMask = 0;
    for (unsigned i = 0; i < native_dpu::kMaxLayers; ++i) gB.armedKeys[i] = 0;
    unsigned armed = 0;
    for (uint32_t i = 0; i < count && i < native_dpu::kMaxLayers; ++i) {
        if (layers[i].active) {
            gB.lastActiveMask |= (1u << i);
            gB.armedKeys[armed++] = layers[i].surface.first ? layers[i].surface.first : uint64_t(layers[i].iova);
        }
    }
    const uint32_t flushMask = fastFlip ? (gB.lastActiveMask ? gB.lastActiveMask : 1u)
                                        : ((1u << 17) | (1u << 6) | gB.lastActiveMask);
    gB.pendingFlushMask = flushMask;
    gB.ctlFlushReg = flushMask;
    return true;
}
static bool mockPollLatched(void *, uint64_t *outConfirmAbs) {
    ++gB.pollLatchedCalls;
    if (duringPoll) duringPoll();
    gNowUs += gB.pollDelayUs;
    if ((gB.ctlFlushReg & gB.pendingFlushMask) != 0u) return false;
    ++gB.pollLatchedTrueCalls;
    gB.pendingFlushMask = 0u;
    for (unsigned i = 0; i < native_dpu::kMaxLayers; ++i) {
        gB.shownKeys[i] = gB.armedKeys[i];
        gB.armedKeys[i] = 0u;
    }
    if (outConfirmAbs) *outConfirmAbs = mach_absolute_time();
    return true;
}
static void mockScanoutReleased(void *) { ++gB.scanoutReleasedCalls; }
static uint32_t mockFrameCounter(void *) {
    gFrameCounterSeq = ++gStandbyOrderSeq;
    return gB.fc;
}
static void mockReserveScanout(void *, const native_dpu::SurfaceKey *, uint32_t count) {
    ++gB.reserveCalls;
    gB.lastReserveCount = count;
}
static bool mockBlank(void *, bool on) {
    ++gB.blankCalls;
    gB.lastBlank = on;
    if (!on) gBlankFalseSeq = ++gStandbyOrderSeq;
    if (on) {
        gB.pendingFlushMask = (1u << 17) | (1u << 6);
        gB.ctlFlushReg = gB.pendingFlushMask;
        for (unsigned i = 0; i < native_dpu::kMaxLayers; ++i) {
            gB.armedKeys[i] = 0;
            gB.shownKeys[i] = 0;
        }
    }
    return true;
}

struct OSNumber : OSObject {
    uint32_t unsigned32BitValue() const { return 100; }
};
struct OSDictionary : OSObject {
    OSObject *getObject(const char *) { return nullptr; }
    unsigned getCount() const { return 0; }
};
#define OSDynamicCast(T, obj) ((obj) && (obj)->metaCast(#T) ? static_cast<T *>(obj) : nullptr)
static int qcom_dsi_backlight_set_level(int) { return 0; }
static int sheng_backlight_set_level(int) { return 0; }
static int qcom_dsi_backlight_set_nits(int) { return 0; }
struct IOMobileFramebufferLegacy {
    OSObject *forwarded = nullptr;
    IOReturn setProperties(OSObject *p) { forwarded = p; return kIOReturnBadArgument; }
};
struct OSString : OSObject { bool isEqualTo(const char *) { return false; } };
''' + extract('static bool nativeReadSurfaceVideo(', '// One byte per positive half') + r'''
struct PropertyDisplay : IOMobileFramebufferLegacy {
    void setProperty(const char *, OSObject *) {}
''' + extract('    IOReturn setProperties(OSObject *properties)', '    bool startDisplay(') + r'''
};

struct Timer {
    unsigned cancels = 0;
    uint64_t lastWake = 0;
    void setTimeoutUS(unsigned us) { lastWake = gNowUs + us; }
    void cancelTimeout() { ++cancels; }
    void wakeAtTime(uint64_t t) { lastWake = t; }
};

struct IOWorkLoop {
    bool gated = false;
    template<class Action> IOReturn runAction(Action action, OSObject *owner, void *arg) {
        assert(!gated);
        gated = true;
        const auto result = action(owner, arg, nullptr, nullptr, nullptr);
        gated = false;
        return result;
    }
};

struct Display : OSObject {
    using NativeLegacyDisplay = Display;
    IOWorkLoop loop;
    IOWorkLoop *getWorkLoop() { return &loop; }
    uint64_t displayId = ++gNextDisplayId;
    static constexpr uint32_t kBootIova = 0xb8000000U, kBootStride = 0x2fa0U, kCtlFlush = 0x15018U;
    uint32_t dispW = 1206, dispH = 2622;
    IOMemoryMap *bootMapping = nullptr;
    volatile uint32_t *mdp = nullptr;
    bool primary = true, logicalPM = true, transferred = false, gpuBypassNext = false, shadowValid = false;
    bool directOn = true, directBoot = false, backendActive = true, hasBackendLayout = false, gopHwVblank = false, phase1 = false, latchCoarseWake = false;
    bool gopVsyncPll = false, timedKickDeferred = false, stagedReady = false, hasPrevConfirmedHash = false;
    bool vsyncArmed = false, mockVsyncWanted = false, fenceWatchArmed = false, fenceCaptured = false, fenceSlow = false;
    bool backendOwned = false, backendFlipDeferred = false, backendFlipBoot = false, backendBootConfirmPending = false;
    bool bootConfirmUsedBackend = false, backendConfirmSuspended = false, pendingQueueKick = false;
    bool panelPowerOff = false, standbyRequested = false, displayAwakeConfirmed = true, bootPreFilledBlack = false;
    bool bootScanoutUncertain = false, lastFlipUsedBackend = false, latchUsedBackend = false;
    uint64_t backendStartedGen = 1, backendActivationSeq = 1, lastFlipBackendGen = 0, latchBackendGen = 0;
    uint64_t slotSubmission = 0, bootSubmission = 0, backendBootConfirmSince = 0, backendBootConfirmGen = 0;
    uint64_t backendFlipSince = 0;
    uint32_t backendFlipStride = 0, unconfirmedSlotMask = 0;
    int backendFlipSlot = -1;
    int shownSlot = -1, pendingSlot = -1, stagedSlot = -1;
    uint32_t shownStride = 0, pendingStride = 0, pendingObs5FrameId = 0, pendingFenceWaitUs = 0, obsContentGen = 0;
    uint32_t fenceTarget = 0, fenceTarget1 = 0;
    uint8_t pendingDigestFlags = 0;
    unsigned vsyncHz = 120u;
    uint64_t directClock = 0, traceNextRequest = 0, latchStart = 0, vsyncPllAnchor = 0, lastConfirmedLatchUs = 0;
    uint64_t vsyncInterval = 200000ULL, vsyncNext = 0, vsyncPllMaxSlew = 12000ULL, measuredPeriod = 0, lastConfirmedLatchAbs = 0;
    uint64_t latchCoarseOvershoots = 0, obsValidatedUs = 0, pendingFlipSubmitUs = 0, pendingContentHash = 0, prevConfirmedHash = 0, fenceSince = 0;
    native_timed_present::PeriodEstimator periodEst = {};
    std::vector<const OriginalLegacySwapRequest *> mockQueue;
    const OriginalLegacySwapRequest *mockCurrent = nullptr;
    const OriginalLegacySwapRequest *pendingReq = nullptr;
    const OriginalLegacySwapRequest *latchRequest = nullptr;
    const OriginalLegacySwapRequest *fenceFor = nullptr;
    const OriginalLegacySwapRequest *gpuRequest = nullptr;
    const OriginalLegacySwapRequest *gpuBypassRequest = nullptr;
    const OriginalLegacySwapRequest *stagedRequest = nullptr;
    const OriginalLegacySwapRequest *backendFlipRequest = nullptr;
    const OriginalLegacySwapRequest *backendBootConfirmRequest = nullptr;
''' + extract('    enum class BootCaller', '    bool ownsDirectSubmission()') + r'''
''' + extract('    enum class FlipOutcome', '    // Backend ownership:') + r'''
    bool lastFlipContended = false, backendFlipNeedsReslot = false;
    uint64_t stagedGeneration = 0;
    static constexpr uint64_t kBackendFlipRetryNs = 50000000ull;
    uint64_t submittedAt[kProtectedScanoutSlots] = {};
    uint64_t fencePhysical = 0, fenceMidPhysical = 0, fenceLastPhysical = 0, fenceMapGen = 0, fenceBackendGen = 0;
    uint64_t pendingSwapTime = 0, pendingSwapAbsTime = 0, e1StartUs = 0, e1SurfReadyUs = 0, e1GlobalReadyUs = 0;
    uint32_t lastFenceWaitUs = 0, e1SurfTarget[2] = {}, e1SurfEpoch = 0;
    uint16_t e1Flags = 0;
    bool e1HaveSurf = false, gopFenceIrq = false, gopSurfaceFence = false, fenceCapturedBothRings = false;
    bool fenceUsedBackend = false, fenceUbwcActive = false, traceGpuComplete = false, bootCallerResuming = false;
    bool backendStartDeferred = false, pendingSwapFailed = false;
    const NativeDpuBackendOps *backendStartedOps = nullptr;
    const IOMemoryDescriptor *fenceMemory = nullptr;
    const OriginalLegacySwapRequest *validated[8] = {};
    uint64_t validatedAt[8] = {}, validatedAtMach[8] = {}, traceRequestIds[8] = {};
    int takenSwaps[2] = {};
    void *fenceWakeSource = nullptr;
    unsigned starts = 0, failed = 0, activations = 0;
''' + extract('    bool retirementEnabled(', '#if defined(NATIVE_LEGACY_MACOS)') + r'''
    void scanReturnRetired(const OriginalLegacySwapRequest *) {}
    const OriginalLegacySwapRequest *familyCurrentSwap() const { return mockCurrent; }
    void completeCurrentSwap() {
        if (pendingSwapFailed) {
            assert(!pendingSwapTime && !pendingSwapAbsTime);
            ++failed;
        }
        ++retireCalls;
        mockCurrent = nullptr;
    }
    void familyClear() { mockQueue.clear(); pendingReq = mockCurrent = nullptr; }
    void cancelGpuSwap() {}
    void clearStaged() {}
    bool hasPendingStop() { return false; }
    bool enqueuePendingBackendStop(void *, uint64_t, uint64_t, uint64_t) { return true; }
    enum class DrainStopStatus { Ok };
    DrainStopStatus drainPendingBackendStops(bool) { return DrainStopStatus::Ok; }
    void ensurePendingConfirmArmed() {}
    void publishOneLayer() {}
    void removeProperty(const char *) {}
    void publishMultiLayerProperties() {}
    BackendStartStatus ensureBackendStarted() {
        ++starts;
        backendStartedGen = gDpuBackendGen;
        ++backendActivationSeq;
        backendActive = true;
        backendStartDeferred = false;
        hasBackendLayout = false;
        maybeInitMultiLayer(gDpuBackendOps);
        return BackendStartStatus::Active;
    }

    BootCaller backendBootConfirmCaller = BootCaller::None;
    BootCaller backendFlipBootCaller = BootCaller::None;
    Timer latchTimerObj, vsyncTimerObj, fenceTimerObj;
    Timer *latchTimer = &latchTimerObj;
    Timer *vsyncTimer = &vsyncTimerObj;
    Timer *fenceTimer = &fenceTimerObj;
    native_dpu::FetchLayout lastBackendLayout = {};
    native_display::ScanReturn scanReturn;
    native_display::SnapshotPin snapshotPin;
    static inline const char scanBlank = 0;
    struct E1Snapshot {
        bool valid = false;
        uint32_t globalTarget = 0, surfTarget[2] = {};
        uint64_t startUs = 0, surfReadyUs = 0, globalReadyUs = 0;
        uint16_t flags = 0;
        uint32_t fenceWaitUs = 0;
    } pendingE1;
''' + extract('    struct DirectSlot {', '    uint64_t directMapGen=') + r'''
    static constexpr unsigned kDirectSlots = 4;
    DirectSlot directSlots[kDirectSlots] = {};
    uint64_t directMapGen = 0;
    std::vector<uint64_t> directPagesBuf = std::vector<uint64_t>(16384, 0);
    uint64_t *directPages = directPagesBuf.data();
    void handOffConsole() {}
    unsigned finishCalls = 0, armLatchCalls = 0, retireCalls = 0, kickCalls = 0;


    void getDisplayDimensions(uint32_t *w, uint32_t *h) const { *w = dispW; *h = dispH; }
    static uint32_t halfOfferFormat() { return NGP_RGBA16F_LINEAR; }
    uint64_t nowUs() const { return gNowUs; }
    const OriginalLegacySwapRequest *pendingSwapRequest() const {
        return !mockQueue.empty() ? mockQueue.front() : pendingReq;
    }
    mutable unsigned queuedAfterCalls = 0, gatedWalks = 0;
    const OriginalLegacySwapRequest *queuedAfter(const OriginalLegacySwapRequest *r) const {
        ++queuedAfterCalls;
        if (loop.gated) ++gatedWalks;
        assert(r);
        if (mockQueue.empty()) { assert(r == pendingReq); return nullptr; }
        for (size_t i = 0; i < mockQueue.size(); ++i) {
            if (mockQueue[i] == r) return i + 1 < mockQueue.size() ? mockQueue[i + 1] : nullptr;
        }
        assert(false && "only a live family queue node may be followed");
        return nullptr;
    }
    bool activateOnlyPendingSwap(const OriginalLegacySwapRequest *r) {
        ++activations;
        if (!r || mockCurrent) return false;
        if (!mockQueue.empty()) {
            if (mockQueue.front() != r) return false;
            mockQueue.erase(mockQueue.begin());
            mockCurrent = r;
            return true;
        }
        if (pendingReq == r) {
            pendingReq = nullptr;
            mockCurrent = r;
            return true;
        }
        return false;
    }
    bool displayMmioReady() {
        displayAwakeConfirmed = gMmioReady && !sheng_system_sleeping;
        return displayAwakeConfirmed;
    }
    bool waitDisplayAwake() {
        if (!sheng_display_standby_wait_awake()) { displayAwakeConfirmed = false; return false; }
        displayAwakeConfirmed = true;
        standbyRequested = false;
        return true;
    }
    bool ownsDirectSubmission() const { return true; }
    bool canTimerKickNow() const { return !panelPowerOff && !standbyRequested && gMmioReady; }
    bool backendFlipExpired(uint64_t now) const { return now - backendFlipSince >= 50000u * 24u; }
    void clearBackendFlip(bool = true) {
        backendFlipDeferred = false; backendFlipBoot = false; backendFlipRequest = nullptr;
        backendFlipBootCaller = BootCaller::None; backendFlipSlot = -1; backendFlipStride = 0; backendFlipSince = 0;
    }
    void clearBootConfirm() {
        backendBootConfirmPending = false; bootConfirmUsedBackend = false; backendBootConfirmSince = 0;
        backendBootConfirmGen = 0; backendBootConfirmRequest = nullptr; backendBootConfirmCaller = BootCaller::None;
    }
    void armBackendFlipRetry() { ++armLatchCalls; }
    void armBackendRecoveryTimer() { ++armLatchCalls; }
    void armSuspendedConfirmPoll() { ++armLatchCalls; }
    bool tryRefreshFallbackAwake() { return gMmioReady; }
    void recordSlotTimeoutDiagnostics() {}
    bool presentNotDue(const OriginalLegacySwapRequest *) const { return false; }
    unsigned blankReconciliations = 0;
    void reconcileBlankStandbyAfter(const OriginalLegacySwapRequest *) { ++blankReconciliations; }
    void resumeSuspendedConfirmation(bool = false, bool = true) {}
    void consumePendingQueueKick() { pendingQueueKick = false; kickSwapQueue(); }
    void parkPendingKickIfWork() { pendingQueueKick = true; }
    void untake(const OriginalLegacySwapRequest *) {}
    void advanceQueueAfterCompletion(const OriginalLegacySwapRequest *, bool, bool) { transferred = false; }
    uint64_t vblankRegistration() const { return 1; }
    bool armVblankFor(uint64_t, bool on) { sheng_dpu_vblank_arm(on); return true; }
    bool vsyncWanted() const { return mockVsyncWanted; }
    void disarmFenceWatch() { fenceWatchArmed = false; }
    void advanceStagedFence() {}
    unsigned traces = 0, latchNotes = 0;
    uint64_t traceId(const OriginalLegacySwapRequest *) { return ++traces; }
    uint64_t seqOf(const OriginalLegacySwapRequest *) const { return 0; }
    void confirmObservedLatch(uint64_t) {}
    void flipStagedNow() {}
    void kickSwapQueue() {
        ++kickCalls;
        if (bootCallerResuming) assert(kickOnceMultiLayer(pendingSwapRequest()));
    }
    void stat(unsigned i) { ++native_legacy_swapstat[i]; }
    void note(unsigned event, int, const OriginalLegacySwapRequest *r) {
        if (event == 5) ++latchNotes;
        if (r) {
            OSObject *s = nullptr;
            std::memcpy(&s, r->raw + kRequestSurfaces, sizeof(s));
            (void)s;
        }
    }
    void noteFlipDelay(const OriginalLegacySwapRequest *) {}
    void noteScanTaken(const OriginalLegacySwapRequest *, const void *) {}
    void removeValidated(const OriginalLegacySwapRequest *r) { if (ml) mlRemoveValidated(r); }
    unsigned validatedCount() const { return ml ? mlValidatedCount() : 0; }
    void armLatchTimer(bool) { ++armLatchCalls; }
    void finishTransfer(const OriginalLegacySwapRequest *r, bool, uint64_t) {
        ++finishCalls;
        if (pendingReq == r) pendingReq = nullptr;
        removeValidated(r);
        transferred = false;
    }
    bool programLinear(const ActiveDpuBackend &, uint32_t, uint32_t, uint64_t &,
                       const OriginalLegacySwapRequest *, BootCaller, uint64_t) {
        ++gLinearCalls;
        return false;
    }
    void releaseFenceForRequest(const OriginalLegacySwapRequest *r) {
        if (fenceFor == r) fenceFor = nullptr;
    }
    uint64_t vblankOwnerId = 1;
#include "methods.inc"
};

static OriginalLegacySwapRequest makeMlReq(OSObject *s[4], const uint32_t srect[4][4],
    const uint32_t drect[4][4], uint32_t upd, uint32_t comp, uint32_t bg,
    uint32_t dw = 1206, uint32_t dh = 2622) {
    OriginalLegacySwapRequest r = {};
    std::memcpy(r.raw + kRequestSurfaces, s, sizeof(OSObject *) * 4);
    for (unsigned l = 0; l < 4; ++l) {
        std::memcpy(r.raw + kRequestRect0 + l * 16, srect[l], 16);
        std::memcpy(r.raw + kRequestRect1 + l * 16, drect[l], 16);
    }
    uint32_t masks[3] = {upd, comp, bg};
    std::memcpy(r.raw + kRequestMasks, masks, 12);
    uint32_t dims[2] = {dw, dh};
    std::memcpy(r.raw + kRequestDims, dims, 8);
    return r;
}

int main() {
    PropertyDisplay props;
    OSObject generic("OSObject");
    assert(props.setProperties(&generic) == kIOReturnBadArgument && props.forwarded == &generic);
#if defined(NATIVE_LEGACY_HAS_PLANAR_IOSURFACE) && NATIVE_LEGACY_HAS_PLANAR_IOSURFACE
    assert(nativeYuvPlaneBindingsPresent());
#else
    assert(!nativeYuvPlaneBindingsPresent());
#endif
    captureRetiringScanoutKeysLocked();
    assert(!reserveScanout(1, kProtectedScanoutSlots, 0, 0));
    static NativeDpuBackendOps v2Ops{};
    v2Ops.abiVersion = native_dpu::kBackendAbiVersionV2;
    v2Ops.structSize = sizeof(NativeDpuBackendOps);
    v2Ops.capabilities = native_dpu::kCapMultiLayer | native_dpu::kCapDefaultMultiLayer |
                         native_dpu::kCapUbwcCompanion | native_dpu::kCapFastFlip;
    v2Ops.name = "mock-fuxi-v2";
    v2Ops.canScanout = mockCanScanout;
    v2Ops.presentWithBackground = mockPresentBg;
    v2Ops.pollLatched = mockPollLatched;
    v2Ops.scanoutReleased = mockScanoutReleased;
    v2Ops.frameCounter = mockFrameCounter;
    v2Ops.reserveScanout = mockReserveScanout;
    v2Ops.blank = mockBlank;
    v2Ops.scanoutBusy = [](void *, uint64_t) { return gWriterBusy; };
    v2Ops.querySurfaceFences = [](void *, const native_dpu::SurfaceKey *, uint32_t count,
                                 uint32_t *submitted, uint32_t *retired, uint32_t *status) {
        assert(count);
        if (duringQuery) duringQuery();
        *submitted = gB.submitted; *retired = gB.retired; *status = 0;
        return true;
    };
    v2Ops.internalSlotMask = 0x0fffU;
    v2Ops.defaultMaxLayers = 4U;
    gDpuBackendOps = &v2Ops;

    std::vector<unsigned char> bootFb((1206 * 4 + 64) * 2622, 0);
    IOMemoryMap bootMap{bootFb.data(), 0xd4000000ULL, bootFb.size()};
    gVideo = PE_Video{0xd4000000ULL, 1206 * 4 + 64, 1206, 2622, 32, 1, 0};

    {
        Display late{};
        late.backendActive = false;
        gDpuBackendOps = nullptr;
        explicitLayers = 4;
        assert(late.desiredDirectLayers() == 1 && !late.ml);
        late.allocateStartPages();
        assert(late.directPages && late.directPagesCap == native_dpu::kMaxSlotPages);
        auto dpSafe = v2Ops;
        dpSafe.capabilities = native_dpu::kCapMultiLayer;
        dpSafe.internalSlotMask = 0x0f0fU;
        gDpuBackendOps = &dpSafe;
        late.refreshFrameBackend();
        assert(late.starts == 1 && late.ml && late.ml->maxLayers == 4 && late.ml->slotMask == 0x0f0fU);
        explicitLayers = 0;
        std::puts("PASS R3-M4 late backend activation honors dpu-layers=4 after single-layer startup");

        IOMemoryDescriptor first(0x180001000ULL, 40ULL << 20), second(0x180002000ULL, 262144), third(0x180003000ULL, 262144);
        FakeSurface a(&first, 256, 256, 1024, 262144, native_dpu::kFmtBgra8, 0);
        FakeSurface b(&second, 256, 256, 1024, 262144, native_dpu::kFmtBgra8, 0);
        FakeSurface c(&third, 256, 256, 1024, 262144, native_dpu::kFmtBgra8, 0);
        assert(late.directSlot(&a, &first, 256, 256) == 0);
        assert(late.directSlot(&b, &second, 256, 256) == 1);
        assert(late.directSlot(&c, &third, 256, 256) == 2);
        assert(scanoutAnchors[0] == first.basePa && late.ml->slots[0].pages > 8192);
        scanoutAnchors[1] = 0x1ba000000ULL; // independently replaced anchor
        gMappedSlotOwner[2] = late.displayId + 1; // successor owns the PTE
        for (unsigned k = 3; k < 12; ++k) scanoutAnchors[k] = 0x1dc000000ULL + k;
        late.panelPowerOff = true;
        late.stopRevoke();
        assert(!scanoutAnchors[0] && anchorClears[0] == 1);
        assert(scanoutAnchors[1] == 0x1ba000000ULL && anchorClears[1] == 1);
        assert(scanoutAnchors[2] == third.basePa && !anchorClears[2]);
        for (unsigned k = 3; k < 12; ++k) assert(scanoutAnchors[k] == 0x1dc000000ULL + k && !anchorClears[k]);
        assert(!first.prepared && !second.prepared && !third.prepared);
        delete late.ml->planLock;
        IOFree(late.ml, sizeof(Display::MultiLayerState));
        std::free(late.directPages);
        gDpuBackendOps = &v2Ops;
        std::puts("PASS R3-M5 shutdown clears only owned matching anchors and leaves external DP slots untouched");
    }

    Display d{};
    assert(d.desiredDirectLayers() == 4);
    gBackendContended = true;
    assert(d.desiredDirectLayers() == 1);
    gBackendContended = false;
    d.ml = nullptr;
    d.bootMapping = &bootMap;
    d.directPagesCap = 16384u;

    /* 1. directToBoot uses actual bootMapping PA and video.v_rowBytes (NOT hardcoded sheng 0xb8000000/0x2fa0)! */
    auto confirmBoot = [](Display &display) {
        assert(display.directToBoot() == Display::BootTransition::Deferred && display.backendBootConfirmPending);
        gB.ctlFlushReg = 0;
        display.latchTick();
        assert(display.bootScanoutCurrent() && !display.backendBootConfirmPending);
    };
    confirmBoot(d);
    assert(gLastBootFlipIova == 0xd4000000U);
    assert(gLastBootFlipStride == 1206U * 4U + 64U);

    IOSimpleLock lock{};
    Display::MultiLayerState state{};
    state.maxLayers = 4;
    state.slotMask = native_dpu::kDefaultSlotMaskMultiDpSafe;
    state.ubwcEnabled = true;
    state.ubwcCaps = native_dpu::kCapUbwcCompanion;
    state.planLock = &lock;
    for (unsigned l = 0; l < 4; ++l) {
        state.shownSlots[l] = state.pendingSlots[l] = state.stagedSlots[l] = -1;
    }
    d.ml = &state;

    /* 2. Allocate 8 surfaces -> MUST only use {0..3, 8..11}, NEVER {4..7} or 12! */
    std::vector<IOMemoryDescriptor *> mems;
    std::vector<FakeSurface *> surfs;
    gMappedSlotMask = 0;
    for (unsigned i = 0; i < 8; ++i) {
        auto *m = new IOMemoryDescriptor(0x90000000ULL + i * 0x100000ULL, 64 * 4096);
        auto *s = new FakeSurface(m, 256, 256, 1024, 256 * 1024, 0x42475241U, 0);
        mems.push_back(m);
        surfs.push_back(s);
        int sl = d.directSlot(s, m, 256, 256, false);
        assert(sl >= 0 && sl < 12);
        assert(sl < 4 || sl >= 8);
        d.submittedAt[sl] = gConfirmedSubmission;
        if (i < 4) state.shownSlots[i] = sl;
        else state.pendingSlots[i - 4] = sl;
    }
    assert((gMappedSlotMask & 0x10f0U) == 0U);
    assert(gMappedSlotMask == 0x0f0fU);

    /* 3. Pinning test: evicting with 4 shownSlots + 4 pendingSlots pinned MUST fail (-1)! */
    IOMemoryDescriptor extraMem(0xa0000000ULL, 64 * 4096);
    FakeSurface extraSurf(&extraMem, 256, 256, 1024, 256 * 1024, 0x42475241U, 0);
    assert(d.directSlot(&extraSurf, &extraMem, 256, 256, false) == -1);
    for (unsigned l = 0; l < 4; ++l) state.pendingSlots[l] = -1;

    /* 4. Non-DP mask 0x0fffU allows slots 0..11, still NEVER slot 12! */
    state.slotMask = 0x0fffU;
    int slExtra = d.directSlot(&extraSurf, &extraMem, 256, 256, false);
    assert(slExtra >= 4 && slExtra <= 7);

    /* 5. 4-layer validate + kick + scaled reserveScanout + frameCounter-gated latchTick */
    const uint32_t fullS[4] = {0, 0, 1206, 2622};
    const uint32_t subS[4]  = {0, 0, 256, 256};
    const uint32_t d0[4] = {0, 0, 1206, 2622};
    const uint32_t d1[4] = {10, 20, 256, 256};
    const uint32_t d2[4] = {300, 400, 512, 512};
    const uint32_t d3[4] = {800, 100, 256, 256};
    IOMemoryDescriptor mFull(0xb0000000ULL, 1206ULL * 4 * 2622 + 4096);
    FakeSurface sFull(&mFull, 1206, 2622, 1206 * 4, 1206ULL * 4 * 2622, 0x42475241U, 0);
    OSObject *lSurfs[4] = {&sFull, surfs[1], surfs[2], surfs[3]};
    uint32_t sRects[4][4], dRects[4][4];
    std::memcpy(sRects[0], fullS, 16); std::memcpy(dRects[0], d0, 16);
    std::memcpy(sRects[1], subS, 16);  std::memcpy(dRects[1], d1, 16);
    std::memcpy(sRects[2], subS, 16);  std::memcpy(dRects[2], d2, 16);
    std::memcpy(sRects[3], subS, 16);  std::memcpy(dRects[3], d3, 16);

    auto req4 = makeMlReq(lSurfs, sRects, dRects, 0x8000000fU, 0x80000001U, 0xff112233U);
    assert(d.validateSwapMultiLayer(&req4));
    gB.presentCalls = 0; gB.reserveCalls = 0; d.armLatchCalls = 0;
    unsigned checks = 0;
    duringQuery = duringWake = [&] {
        assert(gPendingSubmitSlotMask == state.reservedSlotMask && __builtin_popcount(gPendingSubmitSlotMask) == 4);
        for (unsigned k = 0; k < 12; ++k) {
            if (!(gPendingSubmitSlotMask & (1u << k))) continue;
            assert(!mapScanoutSlot(2, k, d.directPages, 1));
            assert(native_dpu_scanout_busy(state.slots[k].physical));
        }
        ++checks;
    };
    auto kickSingle = [&](const OriginalLegacySwapRequest *r) {
        assert(!d.pendingSwapRequest() && !d.mockCurrent);
        d.pendingReq = r;
        assert(d.kickOnceMultiLayer(r));
    };
    kickSingle(&req4);
    duringQuery = duringWake = nullptr;
    assert(checks == 2 && !gPendingSubmitSlotMask && !state.reservedSlotMask);
    for (int slot : state.pendingSlots) {
        assert(slot >= 0 && d.submittedAt[slot] == d.slotSubmission);
        assert(gProtectedSlotMask & (1u << slot));
        assert(!native_dpu_scanout_busy(state.slots[slot].physical));
    }
    assert(gB.presentCalls == 1 && gB.lastActiveMask == 0x0fU && gB.lastBg == 0xff112233U);
    assert(gB.reserveCalls == 2 && d.latchRequest == &req4 && d.armLatchCalls == 1);
    assert(state.pendingHasCounter && state.pendingStartCounter == 100);

    const unsigned pollBefore = gB.pollLatchedCalls, latchedBefore = gB.pollLatchedTrueCalls;
    gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(gB.pollLatchedCalls == pollBefore && d.latchRequest == &req4 && gB.armedKeys[0] != 0u);
    gB.fc = 101; gB.ctlFlushReg = gB.pendingFlushMask; gNowUs += 1000;
    d.latchTick();
    assert(gB.pollLatchedCalls == pollBefore + 1 && gB.pollLatchedTrueCalls == latchedBefore && d.latchRequest == &req4);
    gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(gB.pollLatchedTrueCalls == latchedBefore + 1 && gB.shownKeys[0] == 0xb0000000ULL);
    assert(d.latchRequest == nullptr && !d.transferred && d.shownSlot == state.shownSlots[0]);

    /* 6. Disable layers 2..3 + cursor move + hold off next swap + rotation 2->3->bg-only->ping-pong */
    OSObject *only01[4] = {nullptr, surfs[1], nullptr, nullptr};
    auto reqDrop23 = makeMlReq(only01, sRects, dRects, 0x0000000cU, 0x0000000cU, 0);
    assert(d.validateSwapMultiLayer(&reqDrop23));
    kickSingle(&reqDrop23);
    assert(!gB.lastFastFlip && gB.lastActiveMask == 0x03U && d.latchRequest == &reqDrop23);
    gB.fc = 102; gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(d.latchRequest == nullptr && !d.transferred);

    dRects[1][0] = 50; dRects[1][1] = 60;
    auto reqCursor = makeMlReq(only01, sRects, dRects, 0x00000002U, 0x00000000U, 0);
    assert(d.validateSwapMultiLayer(&reqCursor));
    const unsigned finBefore = d.finishCalls, armBefore = d.armLatchCalls, presBefore = gB.presentCalls;
    kickSingle(&reqCursor);
    assert(d.latchRequest == &reqCursor && d.transferred && d.finishCalls == finBefore);
    assert(d.armLatchCalls == armBefore + 1 && gB.presentCalls == presBefore + 1 && !gB.lastFastFlip);

    const uint32_t heldBefore = native_legacy_swapstat[5];
    auto reqRotDuringCursor = makeMlReq(lSurfs, sRects, dRects, 0x00000004U, 0x00000000U, 0);
    assert(d.validateSwapMultiLayer(&reqRotDuringCursor));
    assert(d.kickOnceMultiLayer(&reqRotDuringCursor));
    assert(native_legacy_swapstat[5] == heldBefore + 1 && gB.presentCalls == presBefore + 1 && d.latchRequest == &reqCursor);

    gB.fc = 103; gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(d.latchRequest == nullptr && state.curLayerState[1].geom.dx == 50 && state.curLayerState[1].geom.dy == 60);

    kickSingle(&reqRotDuringCursor);
    assert(!gB.lastFastFlip && gB.lastActiveMask == 0x07U);
    gB.fc = 104; gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();

    OSObject *noSurfs[4] = {nullptr, nullptr, nullptr, nullptr};
    auto reqBgOnly = makeMlReq(noSurfs, sRects, dRects, 0x80000000U, 0x80000000U, 0xff445566U);
    assert(d.validateSwapMultiLayer(&reqBgOnly));
    kickSingle(&reqBgOnly);
    assert(d.latchRequest == &reqBgOnly && !gB.lastFastFlip && gB.lastBg == 0xff445566U);
    gB.fc = 105; gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(d.latchRequest == nullptr && state.curBackground == 0xff445566U);

    auto reqSpecBg = makeMlReq(noSurfs, sRects, dRects, 0x80000000U, 0x80000000U, 0xffffffffU);
    assert(d.validateSwapMultiLayer(&reqSpecBg));
    dRects[1][0] = 64;
    auto reqPartialAfterSpec = makeMlReq(only01, sRects, dRects, 0x00000002U, 0x00000000U, 0);
    assert(d.validateSwapMultiLayer(&reqPartialAfterSpec));
    kickSingle(&reqPartialAfterSpec);
    assert(gB.lastBg == 0xff445566U);
    gB.fc = 106; gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    d.removeValidated(&reqSpecBg);

    IOMemoryDescriptor mFullB(0xb4000000ULL, 1206ULL * 4 * 2622 + 4096);
    FakeSurface sFullB(&mFullB, 1206, 2622, 1206 * 4, 1206ULL * 4 * 2622, 0x42475241U, 0);
    OSObject *swap0Only[4] = {&sFullB, nullptr, nullptr, nullptr};
    auto reqPingPong = makeMlReq(swap0Only, sRects, dRects, 0x00000001U, 0x00000000U, 0);
    assert(d.validateSwapMultiLayer(&reqPingPong));
    kickSingle(&reqPingPong);
    assert(gB.lastFastFlip && gB.lastActiveMask == 0x07U);
    gB.fc = 107; gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(gB.shownKeys[0] == 0xb4000000ULL);

    /* 6c. A black blank must latch the prefilled GOP buffer. */
    std::memset(bootFb.data(), 0xaa, bootFb.size());
    const unsigned bootFlipsBeforeBlank = gBootFlipCalls;
    const unsigned blankBefore = gB.blankCalls;
    auto reqBlackBlank = makeMlReq(noSurfs, sRects, dRects, 0x8000000fU, 0x8000000fU, 0xff000000U);
    assert(d.validateSwapMultiLayer(&reqBlackBlank));
    assert(gLastValAccepted && gLastValReason == 5u && gPanelBlanked && native_legacy_panel_off == 1u);
    d.pendingReq = &reqBlackBlank;
    assert(d.kickOnceMultiLayer(&reqBlackBlank));
    assert(gBootFlipCalls == bootFlipsBeforeBlank + 1);
    assert(gLastBootFlipIova == bootMap.pa && gLastBootFlipStride == gVideo.v_rowBytes);
    assert(gB.blankCalls == blankBefore);
    assert(d.backendBootConfirmPending && !d.directBoot && d.hasBackendLayout);
    uint32_t blankPx = 0;
    std::memcpy(&blankPx, bootFb.data(), 4);
    assert(blankPx == 0xff000000U);
    /* Confirm boot blank latch -> promotes directBoot=true and completes reqBlackBlank! */
    gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(!d.backendBootConfirmPending && d.directBoot && !d.hasBackendLayout);

    d.standbyRequested = true;
    gStandbyAwake = gMmioReady = false;
    const auto wakes = gStandbyWaitAwakeCalls, finished = d.finishCalls;
    assert(d.validateSwapMultiLayer(&reqBlackBlank) && d.kickOnceMultiLayer(&reqBlackBlank));
    assert(d.standbyRequested && d.finishCalls == finished + 1 && gStandbyWaitAwakeCalls == wakes);
    assert(gBootFlipCalls == bootFlipsBeforeBlank + 1);
    gStandbyAwake = gMmioReady = true;

    /* Non-black validateSwapMultiLayer during panelPowerOff MUST NOT clear native_legacy_panel_off or notify standby! */
    d.panelPowerOff = true;
    d.standbyRequested = true;
    gPanelBlanked = true;
    native_legacy_panel_off = 1u;
    const unsigned standbyNotifyBeforePowOff = gStandbyNotifyOn;
    auto reqSolidPowOff = makeMlReq(noSurfs, sRects, dRects, 0x80000000U, 0x80000000U, 0xff223344U);
    assert(d.validateSwapMultiLayer(&reqSolidPowOff));
    assert(!gPanelBlanked && native_legacy_panel_off == 1u && d.standbyRequested && gStandbyNotifyOn == standbyNotifyBeforePowOff);
    d.removeValidated(&reqSolidPowOff);
    d.panelPowerOff = false;
    d.standbyRequested = false;
    gPanelBlanked = true;
    native_legacy_panel_off = 1u;

    /* Wake from blank into a 0-layer non-black solid-color backdrop */
    const unsigned standbyWakeBefore = gStandbyNotifyOn;
    gStandbyOrderSeq = gWaitAwakeSeq = gBlankFalseSeq = gFrameCounterSeq = 0;
    auto reqSolidWake = makeMlReq(noSurfs, sRects, dRects, 0x80000000U, 0x80000000U, 0xff223344U);
    assert(d.validateSwapMultiLayer(&reqSolidWake));
    assert(gLastValAccepted && gLastValReason == 0u && !gPanelBlanked && native_legacy_panel_off == 0u);
    assert(gStandbyNotifyOn == standbyWakeBefore + 1);
    kickSingle(&reqSolidWake);
    assert(gWaitAwakeSeq > 0 && gWaitAwakeSeq < gBlankFalseSeq && gBlankFalseSeq < gFrameCounterSeq);
    assert(gB.blankCalls == blankBefore + 1 && !gB.lastBlank);
    assert(!gB.lastFastFlip && gB.lastBg == 0xff223344U && !d.hasBackendLayout);
    assert(d.latchRequest == &reqSolidWake && state.pendingHasCounter && state.pendingStartCounter == 107);
    gB.fc = 108; gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(d.latchRequest == nullptr && state.curBackground == 0xff223344U);

    /* 7b. Disassembly-proven per-layer field checks on BOTH iOS 27 and macOS 26:
           - Normal kern_SwapSetLayer defaults (rotation=0, uiEdgeMode=1, uiSoftEdgeCoverage=0.0f/-0.0f,
             flagBit9=1 on layers 0 & 2, EDRCompensation.enable=0) MUST be ACCEPTED.
           - Non-zero rotation[l] (1..7 at +0x268+l*4), uiEdgeMode[l] > 1 (+0x214+l*4),
             non-zero uiSoftEdgeCoverage[l] (+0x258+l*4), or EDRCompensation[l].enable=1 (+0x22d+l*9+8)
             MUST be REJECTED on BOTH iOS 27 and macOS 26. */
    {
        auto reqNormalIos = req4;
        for (unsigned l = 0; l < 4u; ++l) {
            const uint32_t edgeDefault = 1u;
            const uint32_t negZero = (l & 1u) ? 0x80000000u : 0x00000000u;
            std::memcpy(reqNormalIos.raw + 0x214u + l * 4u, &edgeDefault, 4);
            std::memcpy(reqNormalIos.raw + 0x258u + l * 4u, &negZero, 4);
        }
        reqNormalIos.raw[0x229u + 0u] = 1u; // QuartzCore unconditionally sets flags&0x200 on layers 0 & 2!
        reqNormalIos.raw[0x229u + 2u] = 1u;
        assert(d.validateSwapMultiLayer(&reqNormalIos));
        d.removeValidated(&reqNormalIos);

        for (uint32_t rot = 1u; rot <= 7u; ++rot) {
            auto reqRot = reqNormalIos;
            std::memcpy(reqRot.raw + 0x268u + 1u * 4u, &rot, 4);
            assert(!d.validateSwapMultiLayer(&reqRot));
        }

        auto reqBadEdge = reqNormalIos;
        const uint32_t badEdge = 2u;
        std::memcpy(reqBadEdge.raw + 0x214u + 2u * 4u, &badEdge, 4);
        assert(!d.validateSwapMultiLayer(&reqBadEdge));

        auto reqSoftEdge = reqNormalIos;
        const uint32_t negHalf = 0xbf000000u; // -0.5f
        std::memcpy(reqSoftEdge.raw + 0x258u + 0u * 4u, &negHalf, 4);
        assert(!d.validateSwapMultiLayer(&reqSoftEdge));

        auto reqEdrComp = reqNormalIos;
        reqEdrComp.raw[0x22du + 3u * 9u + 8u] = 1u; // EDRCompensation[3].enable = 1
        assert(!d.validateSwapMultiLayer(&reqEdrComp));

        // Non-updated or disabled layer carrying non-zero bytes in +0x268/+0x214/+0x258/+0x22d MUST NOT reject!
        OSObject *onlyLayer0[4] = {&sFull, nullptr, nullptr, nullptr};
        auto reqDisabledDirty = makeMlReq(onlyLayer0, sRects, dRects, 0x00000003U, 0x00000002U, 0);
        const uint32_t rot3 = 3u;
        std::memcpy(reqDisabledDirty.raw + 0x268u + 1u * 4u, &rot3, 4); // layer 1 disabled (surf==nullptr)
        std::memcpy(reqDisabledDirty.raw + 0x268u + 2u * 4u, &rot3, 4); // layer 2 not updated (!upd)
        assert(d.validateSwapMultiLayer(&reqDisabledDirty));
        d.removeValidated(&reqDisabledDirty);
        d.mlSyncValidatedState();
    }

    /* 7. UBWC coverage + staleness + hard reject (-2) */
    IOMemoryDescriptor ubwcSrc(0xc0000000ULL, 256 * 256 * 4);
    IOMemoryDescriptor ubwcComp(0xc1000000ULL, 4096 + 256 * 1024);
    FakeSurface ubwcSurf(&ubwcSrc, 256, 256, 1024, 256 * 1024, 0x42475241U, 0);
    gB.ubwcAnchor = 0xc0000000ULL;
    gB.ubwcComp = &ubwcComp;
    gB.ubwcTotal = 4096 + 256 * 1024;
    gB.ubwcOff = 4096;
    gB.ubwcPitch = 1024;
    gB.ubwcFlag = 64;
    int slUbwc = d.directSlot(&ubwcSurf, &ubwcSrc, 256, 256, false);
    assert(slUbwc >= 0 && state.slots[slUbwc].ubwc.active);
    assert(state.slots[slUbwc].anchorPhysical == 0xc0000000ULL && state.slots[slUbwc].physical == 0xc1000000ULL);
    assert(ubwcSrc.prepared == 0 && ubwcComp.prepared == 1);

    native_dpu::LayerDesc ubwcL[native_dpu::kMaxLayers] = {};
    ubwcL[0].active = true;
    ubwcL[0].format = native_dpu::kFmtBgra8;
    ubwcL[0].stride = gB.ubwcPitch;
    ubwcL[0].iova = state.slots[slUbwc].iova;
    ubwcL[0].geom = {0, 0, 256, 256, 0, 0, 256, 256};
    ubwcL[0].ubwc = state.slots[slUbwc].ubwc;
    auto bAct = loadActiveDpuBackend();
    assert(d.flipLayers(bAct, ubwcL, 1, 0xff000000U) && !gB.lastFastFlip);
    ubwcL[0].iova += 0x04000000U;
    assert(d.flipLayers(bAct, ubwcL, 1, 0xff000000U) && gB.lastFastFlip);

    IOMemoryDescriptor ubwcComp2(0xc1800000ULL, 8192 + 256 * 1024);
    gB.ubwcComp = &ubwcComp2;
    gB.ubwcTotal = 8192 + 256 * 1024;
    gB.ubwcOff = 8192;
    /* directSlot() MUST detect pixelOffset change via native_dpu_query_ubwc_surface even if forceMatch=true! */
    gB.ubwcForceMatch = true;
    gB.ubwcMatchOverride = true;
    int slUbwc2 = d.directSlot(&ubwcSurf, &ubwcSrc, 256, 256, false);
    gB.ubwcForceMatch = false;
    assert(slUbwc2 >= 0 && state.slots[slUbwc2].ubwc.pixelOffset == 8192);
    ubwcL[0].iova = state.slots[slUbwc2].iova;
    ubwcL[0].ubwc = state.slots[slUbwc2].ubwc;
    assert(d.flipLayers(bAct, ubwcL, 1, 0xff000000U) && !gB.lastFastFlip);

    IOMemoryDescriptor ubwcBad(0xc2000000ULL, 256 * 256 * 4);
    FakeSurface ubwcBadSurf(&ubwcBad, 256, 256, 1024, 256 * 1024, 0x42475241U, 0);
    gB.ubwcAnchor = 0xc2000000ULL;
    gB.ubwcForceRetainFail = true;
    assert(d.directSlot(&ubwcBadSurf, &ubwcBad, 256, 256, false) == -2);
    gB.ubwcForceRetainFail = false;

    /* 7d. validateSwapMultiLayer() UBWC dry-run parity:
           - Populates dry[l].ubwc, dry[l].stride=ubwc.pixelPitch, dry[l].mrEligible=false with zero prepare() leak.
           - Propagates ubwc through valLayerState across partial updates.
           - Rejects SmartDMA-incompatible UBWC multi-layer combos at validateSwap (no silent kick drop!).
           - Rejects invalid UBWC coverage / in-place pitch mismatch at validateSwap (matching directSlot hard-reject). */
    {
        IOMemoryDescriptor ubwcValSrc(0xc4000000ULL, 256 * 256 * 4);
        IOMemoryDescriptor ubwcValComp(0xc5000000ULL, 4096 + 256 * 1280);
        FakeSurface ubwcValSurf(&ubwcValSrc, 256, 256, 1024, 256 * 1024, 0x42475241U, 0);
        gB.ubwcAnchor = 0xc4000000ULL;
        gB.ubwcComp = &ubwcValComp;
        gB.ubwcTotal = 4096 + 256 * 1280;
        gB.ubwcOff = 4096;
        gB.ubwcPitch = 1280; // wider than linear stride 1024 (valid for companion UBWC!)
        gB.ubwcFlag = 64;

        uint32_t uSRects[4][4], uDRects[4][4];
        std::memcpy(uSRects, sRects, sizeof(sRects));
        std::memcpy(uDRects, dRects, sizeof(dRects));
        uDRects[1][0] = 10; uDRects[1][1] = 20; uDRects[1][2] = 256; uDRects[1][3] = 256; // unscaled UBWC on layer 1
        uDRects[2][0] = 300; uDRects[2][1] = 400; uDRects[2][2] = 512; uDRects[2][3] = 512; // scaled 2x on layer 2
        uDRects[3][0] = 650; uDRects[3][1] = 100; uDRects[3][2] = 512; uDRects[3][3] = 512; // scaled 2x on layer 3 (650+512=1162 <= 1206)

        // 4 layers: layer 0 (unscaled linear -> mrEligible=true), layer 1 (unscaled UBWC -> mrEligible=false!),
        // layers 2 & 3 (scaled -> mrEligible=false). Only 1 mrEligible layer -> SmartDMA 4-layer pack MUST REJECT!
        OSObject *uSurfs4[4] = {&sFull, &ubwcValSurf, surfs[2], surfs[3]};
        auto reqUbwcSmartDmaFail = makeMlReq(uSurfs4, uSRects, uDRects, 0x0000000fU, 0x00000000U, 0);
        gB.canScanoutEnforceSmartDma = true;
        const unsigned scanBefore = gB.canScanoutCalls;
        assert(!d.validateSwapMultiLayer(&reqUbwcSmartDmaFail));
        assert(gB.canScanoutCalls == scanBefore + 1);
        assert(ubwcValSrc.prepared == 0);
        assert(gB.lastDryLayers[1].ubwc.active);
        assert(gB.lastDryLayers[1].ubwc.pixelOffset == 4096u);
        assert(gB.lastDryLayers[1].ubwc.pixelPitch == 1280u);
        assert(gB.lastDryLayers[1].stride == 1280u);
        assert(!gB.lastDryLayers[1].mrEligible);
        assert(gB.lastDryLayers[0].mrEligible);

        // Same 4 layers with layer 1 NON-UBWC (linear) -> 2 mrEligible layers (0 & 1) -> SmartDMA pack ACCEPTS!
        OSObject *linSurfs4[4] = {&sFull, surfs[1], surfs[2], surfs[3]};
        auto reqLinSmartDmaOk = makeMlReq(linSurfs4, uSRects, uDRects, 0x0000000fU, 0x00000000U, 0);
        assert(d.validateSwapMultiLayer(&reqLinSmartDmaOk));
        assert(!gB.lastDryLayers[1].ubwc.active && gB.lastDryLayers[1].mrEligible);
        d.removeValidated(&reqLinSmartDmaOk);
        d.mlSyncValidatedState();

        // 2 layers (layer 0 linear + layer 1 UBWC) -> ACCEPTED, populates valLayerState[1].ubwc,
        // and propagates ubwc + mrEligible=false into a subsequent partial swap updating only layer 0!
        OSObject *uSurfs2[4] = {&sFull, &ubwcValSurf, nullptr, nullptr};
        auto reqUbwc2 = makeMlReq(uSurfs2, uSRects, uDRects, 0x0000000fU, 0x0000000cU, 0);
        assert(d.validateSwapMultiLayer(&reqUbwc2));
        assert(ubwcValSrc.prepared == 0);
        assert(state.valLayerState[1].ubwc.active && state.valLayerState[1].stride == 1280u);

        OSObject *uSwap0Only[4] = {&sFullB, nullptr, nullptr, nullptr};
        auto reqUbwcPartial0 = makeMlReq(uSwap0Only, uSRects, uDRects, 0x00000001U, 0x00000000U, 0);
        assert(d.validateSwapMultiLayer(&reqUbwcPartial0));
        assert(gB.lastDryLayers[1].ubwc.active);
        assert(gB.lastDryLayers[1].stride == 1280u);
        assert(!gB.lastDryLayers[1].mrEligible);

        // Partial swap adding scaled layers 2 & 3 on top of inherited UBWC layer 1 -> STILL REJECTED!
        OSObject *addScaled23[4] = {nullptr, nullptr, surfs[2], surfs[3]};
        auto reqAddScaled23 = makeMlReq(addScaled23, uSRects, uDRects, 0x0000000cU, 0x00000000U, 0);
        assert(!d.validateSwapMultiLayer(&reqAddScaled23));
        assert(gB.lastDryLayers[1].ubwc.active && !gB.lastDryLayers[1].mrEligible);

        d.removeValidated(&reqUbwcPartial0);
        d.removeValidated(&reqUbwc2);
        d.mlSyncValidatedState();
        gB.canScanoutEnforceSmartDma = false;

        // Invalid UBWC coverage (ubwcPitch=512 < 256*4=1024) -> hard rejected at validateSwapMultiLayer()!
        gB.ubwcPitch = 512;
        assert(!d.validateSwapMultiLayer(&reqUbwc2));
        assert(ubwcValSrc.prepared == 0);

        // In-place UBWC (ubwcComp == nullptr) with stride (1024) != ubwcPitch (1280) -> rejected at validateSwap!
        gB.ubwcComp = nullptr;
        gB.ubwcPitch = 1280;
        assert(!d.validateSwapMultiLayer(&reqUbwc2));
        assert(ubwcValSrc.prepared == 0);

        // In-place UBWC with matching pitch & sufficient buffer length -> ACCEPTED!
        IOMemoryDescriptor ubwcInPlace(0xc6000000ULL, 4096 + 256 * 1024);
        FakeSurface ubwcInPlaceSurf(&ubwcInPlace, 256, 256, 1024, 256 * 1024, 0x42475241U, 0);
        gB.ubwcAnchor = 0xc6000000ULL;
        gB.ubwcComp = nullptr;
        gB.ubwcTotal = 4096 + 256 * 1024;
        gB.ubwcOff = 4096;
        gB.ubwcPitch = 1024;
        gB.ubwcFlag = 64;
        OSObject *uInPlace2[4] = {&sFull, &ubwcInPlaceSurf, nullptr, nullptr};
        auto reqInPlace = makeMlReq(uInPlace2, uSRects, uDRects, 0x0000000fU, 0x0000000cU, 0);
        assert(d.validateSwapMultiLayer(&reqInPlace));
        assert(ubwcInPlace.prepared == 0);
        assert(gB.lastDryLayers[1].ubwc.active && !gB.lastDryLayers[1].mrEligible);
        d.removeValidated(&reqInPlace);
        d.mlSyncValidatedState();
        gB.ubwcAnchor = 0;
        gB.ubwcComp = nullptr;
    }

    /* 7e. kickOnceMultiLayer() failure while another swap is STILL queued MUST resync valLayerState
           (purging the failed swap's unlatched layer edits while preserving the queued swap's updated layers). */
    {
        // Latch a known 2-layer baseline: layer 0 = sFull (1206x2622), layer 1 = surfs[1] at dx=10.
        uint32_t bSRects[4][4], bDRects[4][4];
        std::memcpy(bSRects, sRects, sizeof(sRects));
        std::memcpy(bDRects, dRects, sizeof(dRects));
        bDRects[1][0] = 10; bDRects[1][1] = 20; bDRects[1][2] = 256; bDRects[1][3] = 256;
        OSObject *baseSurfs[4] = {&sFull, surfs[1], nullptr, nullptr};
        auto reqBase = makeMlReq(baseSurfs, bSRects, bDRects, 0x8000000fU, 0x8000000cU, 0xff010203U);
        assert(d.validateSwapMultiLayer(&reqBase));
        assert(d.kickOnceMultiLayer(&reqBase));
        gB.fc = 109; gB.ctlFlushReg = 0u; gNowUs += 1000;
        d.latchTick();
        assert(state.curLayerState[0].active && state.curLayerState[1].active && !state.curLayerState[2].active);
        assert(state.curLayerState[1].geom.dx == 10u);

        // Queue swap A (enables layer 2) followed by swap B (updates only layer 1 to dx=123, inherits layer 2 from A).
        OSObject *surfsA[4] = {nullptr, nullptr, surfs[2], nullptr};
        auto reqFailA = makeMlReq(surfsA, bSRects, bDRects, 0x00000004U, 0x00000000U, 0);
        assert(d.validateSwapMultiLayer(&reqFailA));
        assert(state.valLayerState[2].active);

        bDRects[1][0] = 123;
        OSObject *surfsB[4] = {nullptr, surfs[1], nullptr, nullptr};
        auto reqQueuedB = makeMlReq(surfsB, bSRects, bDRects, 0x00000002U, 0x00000000U, 0);
        assert(d.validateSwapMultiLayer(&reqQueuedB));
        assert(state.valLayerState[2].active && state.valLayerState[1].geom.dx == 123u);
        assert(d.mlValidatedCount() == 2u);

        // Force swap A to fail via retry-exhausted retirement while swap B is still queued!
        d.mockQueue.clear();
        d.mockQueue.push_back(&reqFailA);
        d.mockQueue.push_back(&reqQueuedB);
        gB.presentForceFail = true;
        assert(d.kickOnceMultiLayer(&reqFailA));
        assert(d.mlValidatedCount() == 2u); // retry() preserves reqFailA before budget expires
        gB.presentForceFail = false;
        d.retireSwap(&reqFailA, true, 0, true);
        d.mockQueue.clear();
        assert(d.mlValidatedCount() == 1u); // reqQueuedB still queued!
        // valLayerState[2] MUST be purged back to curLayerState[2] (inactive), while reqQueuedB's dx=123 is preserved!
        assert(!state.valLayerState[2].active);
        assert(state.valLayerState[1].active && state.valLayerState[1].geom.dx == 123u);

        d.removeValidated(&reqQueuedB);
        d.mlSyncValidatedState();
    }

    /* 7f. P1 #1 regression: steady-state 120 Hz swaps on cached companion-UBWC (and linear) surfaces
           MUST perform 0 prepare()/complete() calls in validateSwapMultiLayer(), while still observing
           live native_dpu_query_ubwc_surface() metadata updates and falling back cleanly on cache miss
           or after slot eviction / stop(). */
    {
        IOMemoryDescriptor ubwcHotSrc(0xc8000000ULL, 256 * 256 * 4);
        IOMemoryDescriptor ubwcHotComp(0xc9000000ULL, 4096 + 256 * 1280);
        FakeSurface ubwcHotSurf(&ubwcHotSrc, 256, 256, 1024, 256 * 1024, 0x42475241U, 0);
        gB.ubwcAnchor = 0xc8000000ULL;
        gB.ubwcComp = &ubwcHotComp;
        gB.ubwcTotal = 4096 + 256 * 1280;
        gB.ubwcOff = 4096;
        gB.ubwcPitch = 1280;
        gB.ubwcFlag = 64;

        uint32_t hSRects[4][4], hDRects[4][4];
        std::memcpy(hSRects, sRects, sizeof(sRects));
        std::memcpy(hDRects, dRects, sizeof(dRects));
        hDRects[1][0] = 10; hDRects[1][1] = 20; hDRects[1][2] = 256; hDRects[1][3] = 256;

        OSObject *hotSurfs[4] = {&sFull, &ubwcHotSurf, nullptr, nullptr};
        auto reqHotFirst = makeMlReq(hotSurfs, hSRects, hDRects, 0x8000000fU, 0x8000000cU, 0xff000000U);

        // First swap (cache miss before directSlot): exactly 1 prepare/complete on ubwcHotSrc, 0 leaked.
        assert(ubwcHotSrc.prepareCount == 0u && ubwcHotSrc.completeCount == 0u);
        assert(d.validateSwapMultiLayer(&reqHotFirst));
        assert(ubwcHotSrc.prepareCount == 1u && ubwcHotSrc.completeCount == 1u && ubwcHotSrc.prepared == 0);
        assert(gB.lastDryLayers[1].ubwc.active && gB.lastDryLayers[1].ubwc.pixelOffset == 4096u);
        assert(gB.lastDryLayers[1].ubwc.pixelPitch == 1280u && gB.lastDryLayers[1].stride == 1280u);
        assert(!gB.lastDryLayers[1].mrEligible);

        // Kick + latch installs ubwcHotSurf into ml->slots[] + ml->slotAnchors[] (companion keeps ubwcHotSrc.prepared == 0!).
        assert(d.kickOnceMultiLayer(&reqHotFirst));
        gB.fc = 110; gB.ctlFlushReg = 0u; gNowUs += 1000;
        d.latchTick();
        assert(ubwcHotSrc.prepared == 0); // companion-UBWC unwired linear descriptor (wireCount == 0)!
        assert(d.mlLookupSlotAnchor(&ubwcHotSurf, &ubwcHotSrc) == 0xc8000000ULL);
        assert(d.mlLookupSlotAnchor(&sFull, &mFull) == 0xb0000000ULL);

        // 10 steady-state repeated swaps on cached companion-UBWC + cached linear: ZERO prepare()/complete() churn!
        const unsigned hotPrepSteady = ubwcHotSrc.prepareCount;
        const unsigned hotCompSteady = ubwcHotSrc.completeCount;
        const unsigned fullPrepSteady = mFull.prepareCount;
        const unsigned fullCompSteady = mFull.completeCount;
        for (unsigned frame = 0; frame < 10u; ++frame) {
            auto reqSteady = makeMlReq(hotSurfs, hSRects, hDRects, 0x00000003U, 0x00000000U, 0);
            assert(d.validateSwapMultiLayer(&reqSteady));
            assert(gB.lastDryLayers[1].ubwc.active && gB.lastDryLayers[1].ubwc.pixelOffset == 4096u);
            assert(gB.lastDryLayers[1].stride == 1280u && !gB.lastDryLayers[1].mrEligible);
            assert(d.kickOnceMultiLayer(&reqSteady));
            gB.fc = 111u + frame; gB.ctlFlushReg = 0u; gNowUs += 1000;
            d.latchTick();
        }
        assert(ubwcHotSrc.prepareCount == hotPrepSteady && ubwcHotSrc.completeCount == hotCompSteady);
        assert(mFull.prepareCount == fullPrepSteady && mFull.completeCount == fullCompSteady);
        assert(ubwcHotSrc.prepared == 0);

        // Live UBWC metadata update on cached surface: still 0 prepare()/complete(), immediately reflected in dry-run!
        gB.ubwcOff = 8192;
        gB.ubwcPitch = 1536;
        gB.ubwcTotal = 8192 + 256 * 1536;
        auto reqLiveMeta = makeMlReq(hotSurfs, hSRects, hDRects, 0x00000003U, 0x00000000U, 0);
        assert(d.validateSwapMultiLayer(&reqLiveMeta));
        assert(ubwcHotSrc.prepareCount == hotPrepSteady && ubwcHotSrc.completeCount == hotCompSteady);
        assert(gB.lastDryLayers[1].ubwc.active && gB.lastDryLayers[1].ubwc.pixelOffset == 8192u);
        assert(gB.lastDryLayers[1].ubwc.pixelPitch == 1536u && gB.lastDryLayers[1].stride == 1536u);
        d.removeValidated(&reqLiveMeta);
        d.mlSyncValidatedState();

        // Live UBWC metadata regression (invalid pitch 512 < 1024): rejected immediately with 0 prepare()/complete()!
        gB.ubwcPitch = 512;
        assert(!d.validateSwapMultiLayer(&reqLiveMeta));
        assert(ubwcHotSrc.prepareCount == hotPrepSteady && ubwcHotSrc.completeCount == hotCompSteady);

        // Live UBWC unregister on cached surface: immediately seen as linear (mrEligible=true) with 0 prepare()/complete()!
        gB.ubwcAnchor = 0;
        assert(d.validateSwapMultiLayer(&reqLiveMeta));
        assert(ubwcHotSrc.prepareCount == hotPrepSteady && ubwcHotSrc.completeCount == hotCompSteady);
        assert(!gB.lastDryLayers[1].ubwc.active && gB.lastDryLayers[1].mrEligible);
        assert(gB.lastDryLayers[1].stride == 1024u);
        d.removeValidated(&reqLiveMeta);
        d.mlSyncValidatedState();

        // Slot eviction clears ml->slotAnchors[]: unpin ubwcHotSurf, evict all 12 slots, migrate basePa -> clean miss!
        OSObject *unpinSurfs[4] = {&sFull, nullptr, nullptr, nullptr};
        auto reqUnpin = makeMlReq(unpinSurfs, hSRects, hDRects, 0x00000003U, 0x00000002U, 0);
        assert(d.validateSwapMultiLayer(&reqUnpin));
        assert(d.kickOnceMultiLayer(&reqUnpin));
        gB.fc = 130; gB.ctlFlushReg = 0u; gNowUs += 1000;
        d.latchTick();
        // Also clear shownSlots[0] via directToBoot so all 12 slots can be evicted cleanly.
        d.directToBoot();
        gB.ctlFlushReg = 0u; gNowUs += 1000;
        if (d.backendBootConfirmPending) d.latchTick();
        std::vector<IOMemoryDescriptor *> evictMems;
        std::vector<FakeSurface *> evictSurfs;
        for (unsigned i = 0; i < 12u; ++i) {
            auto *em = new IOMemoryDescriptor(0xd0000000ULL + i * 0x100000ULL, 64 * 4096);
            auto *es = new FakeSurface(em, 256, 256, 1024, 256 * 1024, 0x42475241U, 0);
            evictMems.push_back(em);
            evictSurfs.push_back(es);
            assert(d.directSlot(es, em, 256, 256, false) >= 0);
        }
        assert(d.mlLookupSlotAnchor(&ubwcHotSurf, &ubwcHotSrc) == 0u);
        // Simulate page-0 migration after eviction: fallback prepare() MUST observe the new anchor PA!
        ubwcHotSrc.basePa = 0xca000000ULL;
        gB.ubwcAnchor = 0xca000000ULL;
        gB.ubwcOff = 4096;
        gB.ubwcPitch = 1280;
        gB.ubwcTotal = 4096 + 256 * 1280;
        const unsigned prepBeforeMiss = ubwcHotSrc.prepareCount;
        const unsigned compBeforeMiss = ubwcHotSrc.completeCount;
        auto reqAfterEvict = makeMlReq(hotSurfs, hSRects, hDRects, 0x8000000fU, 0x8000000cU, 0xff000000U);
        assert(d.validateSwapMultiLayer(&reqAfterEvict));
        assert(ubwcHotSrc.prepareCount == prepBeforeMiss + 1u);
        assert(ubwcHotSrc.completeCount == compBeforeMiss + 1u);
        assert(ubwcHotSrc.prepared == 0);
        assert(gB.lastDryLayers[1].ubwc.active && gB.lastDryLayers[1].ubwc.pixelPitch == 1280u);
        d.removeValidated(&reqAfterEvict);
        d.mlSyncValidatedState();
        // Verify mlClearAllSlotAnchors() (invoked in stop()) clears every anchor cleanly.
        d.mlClearAllSlotAnchors();
        assert(d.mlLookupSlotAnchor(evictSurfs[0], evictMems[0]) == 0u);
        gB.ubwcAnchor = 0;
        gB.ubwcComp = nullptr;
        // Release eviction slots cleanly before freeing eviction descriptors/surfaces.
        for (unsigned k = 0; k < 12u; ++k) {
            if (state.slots[k].surface) {
                d.mlClearSlotAnchor(k);
                withdrawSlotAnchor(d.displayId, k, state.slots[k].anchorPhysical);
                if (state.slots[k].compMemory) { state.slots[k].compMemory->complete(); OSSafeReleaseNULL(state.slots[k].compMemory); }
                else if (state.slots[k].memory) { state.slots[k].memory->complete(); }
                OSSafeReleaseNULL(state.slots[k].memory);
                OSSafeReleaseNULL(state.slots[k].surface);
                state.slots[k] = {};
            }
        }
        for (unsigned l = 0; l < 4u; ++l) { state.shownSlots[l] = -1; state.curLayerState[l] = {}; }
        d.shownSlot = -1;
        d.publishProtectedScanoutState(Display::ConfirmedScanout::None, true);
        d.mlSyncValidatedState();
        for (auto *es : evictSurfs) delete es;
        for (auto *em : evictMems) delete em;
    }

    /* 7g. P1 #2 regression: mlPruneStaleValidated() and directToBoot() / single-layer GPU/CPU fallback
           MUST resync valLayerState and valBackground cleanly across subsequent partial swaps. */
    {
        // Re-establish a clean 1-layer DPU baseline (layer 0 = sFull, bg = 0xff0a0b0c, directBoot = false).
        uint32_t pSRects[4][4], pDRects[4][4];
        std::memcpy(pSRects, sRects, sizeof(sRects));
        std::memcpy(pDRects, dRects, sizeof(dRects));
        pDRects[1][0] = 10; pDRects[1][1] = 20; pDRects[1][2] = 256; pDRects[1][3] = 256;
        pDRects[2][0] = 333; pDRects[2][1] = 400; pDRects[2][2] = 256; pDRects[2][3] = 256;
        OSObject *base1[4] = {&sFull, nullptr, nullptr, nullptr};
        auto reqPBase = makeMlReq(base1, pSRects, pDRects, 0x8000000fU, 0x8000000eU, 0xff0a0b0cU);
        assert(d.validateSwapMultiLayer(&reqPBase));
        assert(d.kickOnceMultiLayer(&reqPBase));
        gB.fc = 140; gB.ctlFlushReg = 0u; gNowUs += 1000;
        d.latchTick();
        assert(!d.directBoot);
        assert(state.curLayerState[0].active && !state.curLayerState[1].active && !state.curLayerState[2].active);
        assert(state.curBackground == 0xff0a0b0cU);

        // Part A: mlPruneStaleValidated() drops abandoned UBWC layer-1 + background swap >20 ms old
        //         while preserving a newer live queued swap on layer 2!
        IOMemoryDescriptor pUbwcSrc(0xcc000000ULL, 256 * 256 * 4);
        IOMemoryDescriptor pUbwcComp(0xcd000000ULL, 4096 + 256 * 1280);
        FakeSurface pUbwcSurf(&pUbwcSrc, 256, 256, 1024, 256 * 1024, 0x42475241U, 0);
        gB.ubwcAnchor = 0xcc000000ULL;
        gB.ubwcComp = &pUbwcComp;
        gB.ubwcTotal = 4096 + 256 * 1280;
        gB.ubwcOff = 4096;
        gB.ubwcPitch = 1280;
        gB.ubwcFlag = 64;
        OSObject *abandonedSurfs[4] = {nullptr, &pUbwcSurf, nullptr, nullptr};
        auto reqAbandoned = makeMlReq(abandonedSurfs, pSRects, pDRects, 0x80000002U, 0x00000000U, 0xffdeadbeU);
        assert(d.validateSwapMultiLayer(&reqAbandoned));
        assert(state.valLayerState[1].active && state.valLayerState[1].ubwc.active);
        assert(state.valBackground == 0xffdeadbeU);

        // Queue a live swap updating ONLY layer 2 (inherits layer 1 from abandoned plan until pruned).
        OSObject *queuedSurfs[4] = {nullptr, nullptr, surfs[2], nullptr};
        auto reqQueued = makeMlReq(queuedSurfs, pSRects, pDRects, 0x00000004U, 0x00000000U, 0);
        assert(d.validateSwapMultiLayer(&reqQueued));
        d.pendingReq = &reqQueued; // marks reqQueued as live/queued; reqAbandoned is neither live nor queued!
        assert(d.mlValidatedCount() == 2u);
        assert(state.valLayerState[1].active && state.valLayerState[2].active);

        // Advance >20 ms and prune -> reqAbandoned deleted AND valLayerState resynced atomically!
        gNowUs += 25000;
        d.mlPruneStaleValidated();
        assert(d.mlValidatedCount() == 1u && d.mlIsValidated(&reqQueued) && !d.mlIsValidated(&reqAbandoned));
        assert(state.valLayerState[0].active);
        assert(!state.valLayerState[1].active && !state.valLayerState[1].ubwc.active); // purged!
        assert(state.valLayerState[2].active && state.valLayerState[2].geom.dx == 333u); // preserved!
        assert(state.valBackground == 0xff0a0b0cU); // restored to curBackground!

        // Subsequent partial swap updating ONLY layer 0 sees clean post-prune state (no phantom UBWC layer 1)!
        OSObject *partial0[4] = {&sFullB, nullptr, nullptr, nullptr};
        auto reqPartialPostPrune = makeMlReq(partial0, pSRects, pDRects, 0x00000001U, 0x00000000U, 0);
        assert(d.validateSwapMultiLayer(&reqPartialPostPrune));
        assert(gB.lastDryLayers[0].active && !gB.lastDryLayers[1].active && gB.lastDryLayers[2].active);
        d.pendingReq = nullptr;
        d.removeValidated(&reqPartialPostPrune);
        d.removeValidated(&reqQueued);
        d.mlSyncValidatedState();
        gB.ubwcAnchor = 0;
        gB.ubwcComp = nullptr;

        // Part B: directToBoot() alone zeroes both curLayerState and valLayerState / valBackground!
        d.directToBoot();
        gB.ctlFlushReg = 0u; gNowUs += 1000;
        if (d.backendBootConfirmPending) d.latchTick();
        assert(d.directBoot);
        for (unsigned l = 0; l < 4u; ++l) {
            assert(!state.curLayerState[l].active);
            assert(!state.valLayerState[l].active);
        }
        assert(state.curBackground == 0u && state.valBackground == 0u);

        // Part C: kickOnceMultiLayer() returning false (single-layer GPU/CPU fallback -> directToBoot() -> finishTransfer())
        //         MUST leave valLayerState[0] inactive after retiring the fallback swap!
        assert(d.validateSwapMultiLayer(&reqPBase));
        assert(d.kickOnceMultiLayer(&reqPBase));
        gB.fc = 141; gB.ctlFlushReg = 0u; gNowUs += 1000;
        d.latchTick();
        assert(!d.directBoot && state.curLayerState[0].active && state.valLayerState[0].active);

        auto reqSingleFb = makeMlReq(base1, pSRects, pDRects, 0x8000000fU, 0x8000000eU, 0xff111111U);
        assert(d.validateSwapMultiLayer(&reqSingleFb));
        assert(state.valLayerState[0].active && state.valBackground == 0xff111111U);
        gB.presentForceFail = true;
        assert(d.kickOnceMultiLayer(&reqSingleFb)); // retry() preserves swap under hardened contract
        gB.presentForceFail = false;
        d.directToBoot();
        gB.ctlFlushReg = 0u; gNowUs += 1000;
        if (d.backendBootConfirmPending) d.latchTick();
        d.finishTransfer(&reqSingleFb, false, mach_absolute_time());
        assert(d.directBoot && d.mlValidatedCount() == 0u);
        assert(!state.curLayerState[0].active && !state.valLayerState[0].active);
        assert(state.curBackground == 0u && state.valBackground == 0u);

        // Subsequent partial swap updating ONLY layer 1 MUST NOT see phantom layer 0 from reqSingleFb!
        OSObject *partial1Only[4] = {nullptr, surfs[1], nullptr, nullptr};
        auto reqPartialAfterFb = makeMlReq(partial1Only, pSRects, pDRects, 0x00000002U, 0x00000000U, 0);
        assert(d.validateSwapMultiLayer(&reqPartialAfterFb));
        assert(!gB.lastDryLayers[0].active && gB.lastDryLayers[1].active);
        d.removeValidated(&reqPartialAfterFb);

        // Part D: Second consecutive single-layer fallback while directBoot is ALREADY true, with a queued
        //         swap reqQueued2 behind it: retireSwap() (GPU early-retire path) purges reqFb2 from valLayerState[0]
        //         while preserving reqQueued2's layer-1 update!
        assert(d.directBoot);
        auto reqFb2 = makeMlReq(base1, pSRects, pDRects, 0x00000001U, 0x00000000U, 0);
        assert(d.validateSwapMultiLayer(&reqFb2));
        pDRects[1][0] = 77;
        auto reqQueued2 = makeMlReq(partial1Only, pSRects, pDRects, 0x00000002U, 0x00000000U, 0);
        assert(d.validateSwapMultiLayer(&reqQueued2));
        assert(state.valLayerState[0].active && state.valLayerState[1].active && state.valLayerState[1].geom.dx == 77u);
        gB.presentForceFail = true;
        assert(d.kickOnceMultiLayer(&reqFb2));
        gB.presentForceFail = false;
        d.directToBoot(); // already directBoot == true
        gB.ctlFlushReg = 0u; gNowUs += 1000;
        if (d.backendBootConfirmPending) d.latchTick();
        d.mockQueue = {&reqFb2, &reqQueued2};
        assert(d.retireSwap(&reqFb2, true, 0, true)); // GPU early-retire path
        d.mockQueue.clear();
        assert(d.mlValidatedCount() == 1u);
        assert(!state.valLayerState[0].active); // reqFb2 purged!
        assert(state.valLayerState[1].active && state.valLayerState[1].geom.dx == 77u); // reqQueued2 preserved!
        d.removeValidated(&reqQueued2);
        assert(!state.valLayerState[1].active);
        d.failed = 0; // reset after intentional 7e/7g failed-retire assertions
    }

    /* 8. macOS TAILQ_INSERT_HEAD priority cursor preemption */
    auto reqDeskA = makeMlReq(lSurfs, sRects, dRects, 0x80000003U, 0x80000000U, 0xff000000U);
    auto reqCurB = makeMlReq(only01, sRects, dRects, 0x00000002U, 0x00000000U, 0);
    d.mockQueue.clear(); d.mockCurrent = nullptr;
    assert(d.validateSwapMultiLayer(&reqDeskA));
    d.mockQueue.push_back(&reqDeskA);
    assert(d.kickOnceMultiLayer(&reqDeskA) && d.latchRequest == &reqDeskA);
    assert(d.validateSwapMultiLayer(&reqCurB));
    d.mockQueue.insert(d.mockQueue.begin(), &reqCurB);
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
    assert(state.activeRequest == &reqDeskA && d.mockCurrent == &reqDeskA);
    const unsigned retBeforePreempt = d.retireCalls;
    gB.fc = 109; gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(d.retireCalls == retBeforePreempt + 1 && d.mockCurrent == nullptr && state.activeRequest == nullptr);
    assert(d.kickOnceMultiLayer(&reqCurB) && state.activeRequest == &reqCurB && d.mockCurrent == &reqCurB);
    gB.fc = 110; gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(d.retireCalls == retBeforePreempt + 2 && d.mockQueue.empty() && d.mockCurrent == nullptr);
#else
    const unsigned retBeforePreempt = d.retireCalls;
    gB.fc = 109; gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(d.retireCalls == retBeforePreempt && d.mlIsValidated(&reqDeskA));
    assert(d.kickOnceMultiLayer(&reqCurB));
    gB.fc = 110; gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(d.mockQueue.size() == 1 && d.mockQueue.front() == &reqDeskA && d.mlIsValidated(&reqDeskA));
    assert(d.kickOnceMultiLayer(&reqDeskA));
    gB.fc = 111; gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(d.mockQueue.empty());
#endif

    /* 9. Priority cursor preemption during GPU fence wait (fenceTick) */
    ++gB.submitted;
    auto reqFenceDesk = makeMlReq(lSurfs, sRects, dRects, 0x00000004U, 0x00000000U, 0);
    assert(d.validateSwapMultiLayer(&reqFenceDesk));
    d.mockQueue.push_back(&reqFenceDesk);
    assert(d.kickOnceMultiLayer(&reqFenceDesk) && d.transferred && state.reservedSlotMask != 0u);
    assert(d.fenceFor == &reqFenceDesk && gPendingSubmitSlotMask == state.reservedSlotMask);
    assert(!mapScanoutSlot(2, __builtin_ctz(gPendingSubmitSlotMask), d.directPages, 1));
    d.mockQueue.insert(d.mockQueue.begin(), &reqCurB);
    const unsigned kicksBeforeFence = d.kickCalls;
    d.fenceTick(true);
    assert(d.fenceFor == nullptr && state.reservedSlotMask == 0u && !d.transferred && d.kickCalls == kicksBeforeFence + 1);
    assert(!gPendingSubmitSlotMask && !gB.lastReserveCount);
    gB.retired = gB.submitted; d.mockQueue.clear(); d.removeValidated(&reqFenceDesk);

    /* 10. mlAdoptUnvalidatedSwap */
    auto reqUnvalDisableL1 = makeMlReq(noSurfs, sRects, dRects, 0x00000002U, 0x00000000U, 0);
    assert(!d.mlIsValidated(&reqUnvalDisableL1) && d.mlAdoptUnvalidatedSwap(&reqUnvalDisableL1));
    assert(d.mlIsValidated(&reqUnvalDisableL1));
    d.mockQueue.push_back(&reqUnvalDisableL1);
    assert(d.kickOnceMultiLayer(&reqUnvalDisableL1) && gB.lastActiveMask == 0x01U);
    gB.fc = 112; gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(d.mockQueue.empty());

    /* 11. latchCanceled UAF & pinning safety */
    auto *reqCancelLatch = new OriginalLegacySwapRequest(makeMlReq(lSurfs, sRects, dRects, 0x00000003U, 0x00000000U, 0));
    assert(d.validateSwapMultiLayer(reqCancelLatch));
    d.mockQueue.push_back(reqCancelLatch);
    assert(d.kickOnceMultiLayer(reqCancelLatch) && d.latchRequest == reqCancelLatch);
    d.clear_up_swap_queue_gated();
    d.mockQueue.clear(); d.mockCurrent = nullptr;
    delete reqCancelLatch;
    const unsigned retBeforeCancel = d.retireCalls, kickBeforeCancel = d.kickCalls;
    gB.fc = 113; gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(!state.latchCanceled && d.latchRequest == nullptr && !d.transferred);
    assert(d.retireCalls == retBeforeCancel && d.kickCalls == kickBeforeCancel + 1);

    /* 12. timedKickDeferred vblank flush + watchdog fallback */
    d.gopHwVblank = true; d.vsyncArmed = true; d.mockVsyncWanted = false;
    d.timedKickDeferred = true; d.latchRequest = nullptr; gVblankHwArmed = true;
    const unsigned kicksBeforeVb = d.kickCalls;
    d.hwVblankTick();
    assert(!d.timedKickDeferred && !d.vsyncArmed && d.kickCalls == kicksBeforeVb + 1 && !gVblankHwArmed);

    d.vsyncArmed = true; d.mockVsyncWanted = false; d.timedKickDeferred = true;
    const unsigned kicksBeforeVs = d.kickCalls;
    d.vsyncTick();
    assert(!d.timedKickDeferred && d.kickCalls == kicksBeforeVs + 1);

    d.vsyncArmed = true; d.mockVsyncWanted = true; d.hwVblankWatchdogMisses = 0; gVblankHwArmed = false;
    const unsigned armTrueBefore = gVblankArmTrue;
    d.vsyncTick();
    assert(gVblankHwArmed && gVblankArmTrue == armTrueBefore + 1 && d.hwVblankWatchdogMisses == 1u);
    d.vsyncTick();
    assert(d.hwVblankWatchdogMisses == 2u && d.vsyncTimerObj.lastWake == d.vsyncNext);
    d.hwVblankTick();
    assert(d.hwVblankWatchdogMisses == 0u);

    /* 13. off-workloop eviction never calls queuedAfter() */
    std::vector<OriginalLegacySwapRequest> floodReqs(Display::MultiLayerState::kPlanSlots + 2);
    d.mockQueue.clear(); d.mockQueue.push_back(&reqDeskA); d.mockQueue.push_back(&reqCurB);
    d.queuedAfterCalls = 0;
    for (auto &fr : floodReqs) {
        fr = makeMlReq(lSurfs, sRects, dRects, 0x00000001U, 0x00000000U, 0);
        assert(d.validateSwapMultiLayer(&fr));
    }
    assert(d.queuedAfterCalls == 0u);
    for (auto &fr : floodReqs) d.removeValidated(&fr);
    d.mockQueue.clear();

    /* 14. directToBoot() and black blank preserve valLayerState when a newer swap is validated */
    auto reqBlackA = makeMlReq(noSurfs, sRects, dRects, 0x8000000fU, 0x8000000fU, 0xff000000U);
    auto reqNextActive = makeMlReq(lSurfs, sRects, dRects, 0x80000003U, 0x80000000U, 0xff000000U);
    assert(d.validateSwapMultiLayer(&reqBlackA));
    assert(d.validateSwapMultiLayer(&reqNextActive));
    assert(state.valLayerState[0].active && state.valLayerState[1].active);
    d.pendingReq = &reqBlackA;
    gB.deferBoot = true;
    assert(d.kickOnceMultiLayer(&reqBlackA));
    assert(d.backendFlipDeferred && !d.backendBootConfirmPending && !d.directBoot);
    gB.deferBoot = false;
    d.latchTick();
    assert(!d.backendFlipDeferred && d.backendBootConfirmPending && !d.directBoot);
    assert(gLastBootFlipIova == bootMap.pa && gLastBootFlipStride == gVideo.v_rowBytes);
    gB.ctlFlushReg = 0u; gNowUs += 1000;
    d.latchTick();
    assert(state.valLayerState[0].active && state.valLayerState[1].active);
    d.directBoot = false;
    confirmBoot(d);
    assert(state.valLayerState[0].active && state.valLayerState[1].active);
    d.removeValidated(&reqNextActive);

    /* 15. b.contended in kickOnceMultiLayer does NOT wedge transferred=true */
    auto reqContend = makeMlReq(lSurfs, sRects, dRects, 0x80000003U, 0x80000000U, 0xff000000U);
    assert(d.validateSwapMultiLayer(&reqContend));
    gB.ubwcAnchor = 0;
    gBackendContended = true;
    d.pendingQueueKick = false;
    d.transferred = false;
    assert(d.kickOnceMultiLayer(&reqContend));
    assert(!d.transferred && d.pendingQueueKick && state.reservedSlotMask == 0u);
    gBackendContended = false;
    d.removeValidated(&reqContend);

    assert(!d.reslotSince(&reqContend));
    d.pendingQueueKick = false;
    auto confirm = [&] {
        ++gB.fc; gNowUs += 1000; gB.ctlFlushReg = 0;
        d.latchTick();
        assert(!d.latchRequest && !d.transferred);
    };
    auto submit = [&](OriginalLegacySwapRequest *r) {
        assert(d.validateSwapMultiLayer(r));
        d.mockQueue.push_back(r);
        assert(d.kickOnceMultiLayer(r));
    };

    // A late, positive acknowledgement is consumed even if the counter stalled.
    const unsigned failedBeforeLate = d.failed;
    submit(&req4);
    unsigned polls = gB.pollLatchedCalls;
    gB.ctlFlushReg = 0;
    gNowUs += 51000;
    d.latchTick(); d.latchTick();
    assert(!d.latchRequest && gB.pollLatchedCalls == polls + 1 && d.failed == failedBeforeLate);

    // The family has freed the request before each terminal confirmation path.
    for (unsigned path = 0; path < 5; ++path) {
        auto *r = new OriginalLegacySwapRequest(req4);
        submit(r);
        assert(d.latchRequest == r);
        uint32_t pending = 0;
        for (int slot : state.pendingSlots) {
            assert(slot >= 0 && d.submittedAt[slot] > gConfirmedSubmission);
            pending |= 1u << slot;
        }
        const auto retired = d.retireCalls, kicked = d.kickCalls;
        d.clear_up_swap_queue_gated();
        delete r;
        d.timedKickDeferred = true;
        assert(state.latchCanceled && !state.activeRequest);
        ++gB.fc; gB.ctlFlushReg = 0;
        if (path == 0) gNowUs += 500000;
        if (path == 1) gDpuBackendOps = nullptr;
        if (path == 2) ++gDpuBackendGen;
        if (path == 3) ++gScanoutSubmission;
        if (path == 4) { gNowUs += 499000; gB.pollDelayUs = 2000; }
        d.latchTick();
        assert(!state.latchCanceled && !d.latchRequest && !d.transferred && !d.timedKickDeferred);
        assert(d.retireCalls == retired && d.kickCalls == kicked + 1);
        assert((d.unconfirmedSlotMask & pending) == pending && (gProtectedSlotMask & pending) == pending);
        gB.pollDelayUs = 0;
        gDpuBackendOps = &v2Ops;
        const unsigned starts = d.starts;
        submit(&req4);
        if (path == 2) assert(d.starts == starts + 1 && d.backendStartedGen == gDpuBackendGen);
        confirm();
        assert(!d.unconfirmedSlotMask && !gPendingSubmitSlotMask);
    }
    // The legacy timeout hook drops the latch immediately, but all newer
    // unconfirmed slots must outlive the previously confirmed submission.
    submit(&req4);
    const auto armed = d.scanoutSlotMask();
    d.cancelSwapsAfterTimeout();
    d.familyClear();
    assert((d.unconfirmedSlotMask & armed) == armed && (gProtectedSlotMask & armed) == armed);
    assert(!d.latchRequest && !state.activeRequest);
    // R2-m3: forced retirement is always enabled. The family can cancel
    // its active reference independently, or temporarily block activation.
    d.backendStartDeferred = true;
    const auto starts = d.starts;
    submit(&req4);
    assert(d.starts == starts + 1 && d.retirementEnabled(true));
    const auto activations = d.activations, retires = d.retireCalls;
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
    assert(state.activeRequest == &req4 && d.familyCurrentSwap() == &req4);
    d.mockCurrent = nullptr; // the family canceled the active swap
    gNowUs += 500000;
    d.latchTick();
    assert(!state.activeRequest && !d.mlIsValidated(&req4) && d.mockQueue.empty());
    assert(d.retireCalls == retires && d.activations == activations && !d.failed);
    submit(&req4);
    confirm();
#else
    d.mockCurrent = &reqCurB; // activation unavailable, original still queued
    confirm();
    assert(d.retireCalls == retires && d.activations == activations + 1);
    assert(d.mlIsValidated(&req4) && d.pendingSwapRequest() == &req4);
    d.mockCurrent = nullptr;
    assert(d.retireSwap(&req4, true, mach_absolute_time()) && d.activations == activations + 2);
#endif
    assert(d.retireCalls == retires + 1 && !state.activeRequest && !d.mockCurrent && !d.failed);
    std::puts("PASS R2-m3 family cancellation and recoverable retirement failure, one-shot latch");

    // Lose the family reference without running either frontend cancel hook.
    // Cover timeout, a positive latch, cancellation inside pollLatched, and
    // both successful and failed retirements deferred by a diagnostic reader.
    for (unsigned path = 0; path < 5; ++path) {
        auto *lost = new OriginalLegacySwapRequest(req4);
        const auto retired = d.retireCalls, activated = d.activations, valid = d.mlValidatedCount();
        const bool snapshot = path >= 3, timeout = path == 0 || path == 4;
        if (snapshot) assert(d.snapshotPin.begin(d.shownSlot, state.slots[d.shownSlot].memory));
        submit(lost);
        assert(d.latchRequest == lost && !state.latchCanceled);
        const auto armed = d.scanoutSlotMask();
        const auto traces = d.traces, notes = d.latchNotes, afterSubmit = d.activations, blanks = d.blankReconciliations;
        auto releaseFamily = [&] {
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
            assert(state.activeRequest == lost && d.mockCurrent == lost && afterSubmit == activated + 1);
            d.mockCurrent = path == 2 ? &reqCurB : nullptr;
#else
            assert(d.pendingSwapRequest() == lost && afterSubmit == activated);
            d.mockQueue.clear();
#endif
            delete lost;
            lost = nullptr;
        };
        if (path == 2) duringPoll = releaseFamily;
        else if (!snapshot) releaseFamily();
        ++gB.fc; gB.ctlFlushReg = 0; gNowUs += timeout ? 500000 : 1000;
        d.latchTick();
        duringPoll = nullptr;
        if (snapshot) {
            assert(d.snapshotPin.hasDeferredRetire() && d.transferred && !d.latchRequest);
            releaseFamily();
            d.finishSnapshot();
            assert(!d.snapshotPin.active() && !d.snapshotPin.hasDeferredRetire());
        } else assert(d.traces == traces && d.latchNotes == notes);
        assert(!lost && !state.latchCanceled && !state.activeRequest && !d.latchRequest && !d.transferred);
        assert(d.blankReconciliations == blanks);
        assert(d.retireCalls == retired && d.activations == afterSubmit && d.mlValidatedCount() == valid);
        assert((gProtectedSlotMask & armed) == armed);
        if (timeout) assert((d.unconfirmedSlotMask & armed) == armed);
        else assert(!d.unconfirmedSlotMask && d.scanoutSlotMask() == armed);
        d.mockCurrent = nullptr;
    }
    submit(&req4);
    confirm();
    std::puts("PASS R3-B2 freed family requests on timeout, latch, poll callback and snapshot release");

    // Both background-only and active frames use the same refusal deadline.
    for (auto *r : {&req4, &reqSolidWake}) {
        auto refused = *r;
        if (r == &reqSolidWake)
            refused = makeMlReq(noSurfs, sRects, dRects, 0x8000000fU, 0, 0xffabcdefU);
        const unsigned before = d.failed;
        gB.refusePresent = true;
        submit(&refused);
        assert(!d.transferred && d.pendingQueueKick && d.reslotSince(&refused) && !gPendingSubmitSlotMask);
        assert(!gB.lastReserveCount && d.failed == before);
        gNowUs += 49999;
        d.pendingQueueKick = false;
        assert(d.kickOnceMultiLayer(&refused) && d.pendingQueueKick);
        const auto attempts = gB.presentCalls;
        ++gNowUs; gB.refusePresent = false; d.pendingQueueKick = false;
        assert(d.kickOnceMultiLayer(&refused));
        assert(gB.presentCalls == attempts && d.failed == before + 1 && !d.reslotSince(&refused));
        assert(!d.transferred && !d.latchRequest && !gPendingSubmitSlotMask);
    }
    gB.refusePresent = true;
    submit(&req4);
    gB.refusePresent = false; gNowUs += 500;
    d.pendingQueueKick = false;
    assert(d.kickOnceMultiLayer(&req4) && d.latchRequest && d.reslotSince(&req4));
    // An activated macOS request is now absent from the family queue.
    const auto activeSince = d.reslotSince(&req4);
    d.mlPruneStaleValidated();
    assert(d.reslotSince(&req4) == activeSince);
    confirm();
    auto invalid = req4;
    std::memset(invalid.raw + kRequestDims, 0, 8);
    d.mockQueue.push_back(&invalid);
    const auto failed = d.failed;
    assert(d.kickOnceMultiLayer(&invalid) && d.failed == failed + 1);
    OSObject *oneOverlay[4] = {nullptr, &ubwcBadSurf, nullptr, nullptr};
    auto bad = makeMlReq(oneOverlay, sRects, dRects, 0x8000000fU, 0, 0xffabcdefU);
    gB.ubwcAnchor = ubwcBad.basePa;
    assert(!d.validateSwapMultiLayer(&bad)); // #28 rejects invalid UBWC upfront at validate time
    gB.ubwcAnchor = 0;
    assert(d.validateSwapMultiLayer(&bad));
    gB.ubwcAnchor = ubwcBad.basePa;
    d.mockQueue.push_back(&bad);
    assert(d.kickOnceMultiLayer(&bad));
    assert(d.failed == failed + 2 && !d.transferred && d.mockQueue.empty() && !gPendingSubmitSlotMask);
    std::puts("PASS transient retry, absolute refusal deadline, hard UBWC and failed adoption retire unshown");

    // Preempt a rejected desktop in the middle of a second producer wait.
    gB.ubwcAnchor = 0;
    gB.refusePresent = true;
    submit(&req4);
    const auto desktopSince = d.reslotSince(&req4);
    assert(desktopSince && d.pendingQueueKick);
    gNowUs += 48000;
    d.pendingQueueKick = false;
    ++gB.submitted;
    assert(d.kickOnceMultiLayer(&req4) && d.fenceFor == &req4 && d.transferred);
    assert(d.validateSwapMultiLayer(&reqCurB));
    d.mockQueue.insert(d.mockQueue.begin(), &reqCurB);
    d.fenceTick();
    assert(!d.fenceFor && !gPendingSubmitSlotMask && d.reslotSince(&req4) == desktopSince);
    gB.retired = gB.submitted;
    assert(d.kickOnceMultiLayer(&reqCurB) && d.pendingQueueKick);
    assert(d.reslotSince(&reqCurB) > desktopSince && d.reslotSince(&req4) == desktopSince);
    gB.refusePresent = false;
    gNowUs += 1000;
    d.pendingQueueKick = false;
    assert(d.kickOnceMultiLayer(&reqCurB) && d.latchRequest == &reqCurB);
    confirm();
    assert(!d.reslotSince(&reqCurB) && d.reslotSince(&req4) == desktopSince);
    const auto callsBeforeExpiry = gB.presentCalls, failedBeforeExpiry = d.failed;
    assert(d.pendingSwapRequest() == &req4 && d.expireParkedReslot());
    assert(gB.presentCalls == callsBeforeExpiry && d.failed == failedBeforeExpiry + 1);
    assert(d.mockQueue.empty() && !d.reslotSince(&req4));
    submit(&req4);
    confirm();
    assert(!d.reslotSince(&req4));
    std::puts("PASS R2-M7 independent first-rejection deadlines across cursor and fence preemption");

    // Drop a refused head without either cancellation hook. Reuse its exact
    // address before the next timer tick, or let the parked retry see the loss.
    for (bool timerFirst : {false, true}) {
        auto reused = req4;
        const auto failures = d.failed;
        gB.refusePresent = true;
        submit(&reused);
        gB.refusePresent = false;
        assert(d.pendingQueueKick && d.reslotSince(&reused));
        d.rememberFailedRetirement(&reused);
        Display::ValidatedPlan cached{};
        assert(d.mlCopyValidatedPlan(&reused, &cached) && cached.terminalFailure);
        d.mockQueue.clear();
        if (timerFirst) {
            gNowUs += 500; d.latchTick();
            assert(!d.mlIsValidated(&reused) && !d.reslotSince(&reused));
        }
        reused = req4;
        assert(d.validateSwapMultiLayer(&reused));
        assert(d.mlCopyValidatedPlan(&reused, &cached) && !cached.hasRetryState());
        d.mockQueue.push_back(&reused);
        d.pendingQueueKick = false;
        assert(d.kickOnceMultiLayer(&reused) && d.latchRequest == &reused);
        confirm();
        assert(d.failed == failures && !d.mlValidatedCount());
    }
    // Fill every slot with a family-owned retry or terminal failure. Drop
    // and free the entire queue without giving the frontend a cancellation.
    for (bool adopt : {false, true}) {
        std::vector<OriginalLegacySwapRequest> requests(Display::MultiLayerState::kPlanSlots, req4);
        const auto since = mach_absolute_time();
        for (unsigned i = 0; i < requests.size(); ++i) {
            auto *r = &requests[i];
            assert(d.validateSwapMultiLayer(r));
            d.mockQueue.push_back(r);
            if (i & 1) d.rememberFailedRetirement(r);
            else assert(d.reslotSince(r, since) == since);
        }
        gNowUs += 50001;
        const auto walks = d.queuedAfterCalls, gated = d.gatedWalks;
        assert(!d.validateSwapMultiLayer(&req4));
        assert(d.queuedAfterCalls - walks == d.gatedWalks - gated);
        assert(!d.mlAdoptUnvalidatedSwap(&req4) && !d.mlIsValidated(&req4));
        assert(d.mlValidatedCount() == requests.size());
        for (unsigned i = 0; i < requests.size(); ++i) {
            Display::ValidatedPlan cached{};
            assert(d.mlCopyValidatedPlan(&requests[i], &cached));
            assert(cached.terminalFailure == bool(i & 1) && cached.retrySince == ((i & 1) ? 0 : since));
        }
        d.mockQueue.clear();
        std::vector<OriginalLegacySwapRequest>().swap(requests);
        if (!adopt) assert(d.validateSwapMultiLayer(&req4));
        d.mockQueue.push_back(&req4);
        assert(d.kickOnceMultiLayer(&req4) && d.latchRequest == &req4);
        assert(d.mlValidatedCount() == 1 && !d.reslotSince(&req4));
        confirm();
        assert(!d.mlValidatedCount());
    }
    std::puts("PASS R5-M8 fresh pointer reuse and validation/adoption after 32 freed orphans, all live deadlines protected");

    // R2-B4: never let a cached plan authorize a smaller replacement.
    IOMemoryDescriptor shortRgb(0xe1000000ULL, sFull.alloc - 1);
    for (unsigned point = 0; point < 3; ++point) {
        const unsigned before = d.failed, sent = gB.presentCalls;
        auto rgb = makeMlReq(swap0Only, sRects, dRects, 0x8000000fU, 0, 0xff000000U);
        assert(d.validateSwapMultiLayer(&rgb));
        d.mockQueue.push_back(&rgb);
        auto change = [&] { sFullB.mem = &shortRgb; };
        if (!point) change();
        if (point == 1) duringWake = change;
        if (point == 2) { d.hasBackendLayout = false; duringCan = change; }
        assert(d.kickOnceMultiLayer(&rgb));
        duringCan = duringWake = nullptr;
        if (point) {
            assert(d.pendingQueueKick && !d.latchRequest && gB.presentCalls == sent);
            d.pendingQueueKick = false;
            assert(d.kickOnceMultiLayer(&rgb));
        }
        assert(d.failed == before + 1 && d.mockQueue.empty() && !d.latchRequest);
        assert(!gPendingSubmitSlotMask && gB.presentCalls == sent);
        sFullB.mem = &mFullB;
    }
    IOMemoryDescriptor shortComp(0xe2000000ULL, 4096 + 256 * 1024 - 1);
    gB.ubwcAnchor = ubwcSrc.basePa;
    gB.ubwcTotal = 4096 + 256 * 1024; gB.ubwcOff = 4096; gB.ubwcPitch = 1024;
    gB.ubwcForceRetainFail = false;
    gB.ubwcComp = &ubwcComp;
    oneOverlay[1] = &ubwcSurf;
    auto compressed = makeMlReq(oneOverlay, sRects, dRects, 0x8000000fU, 0, 0xffabcdefU);
    assert(d.validateSwapMultiLayer(&compressed));
    d.mockQueue.push_back(&compressed);
    const unsigned failedComp = d.failed, sentComp = gB.presentCalls;
    gB.ubwcComp = &shortComp;
    assert(d.kickOnceMultiLayer(&compressed) && d.failed == failedComp + 1);
    assert(gB.presentCalls == sentComp && !shortComp.prepared && shortComp.retains == 1);
    gB.ubwcAnchor = 0;
#if defined(NATIVE_LEGACY_HAS_PLANAR_IOSURFACE) && NATIVE_LEGACY_HAS_PLANAR_IOSURFACE
    state.yuvEnabled = true;
    for (unsigned bpp : {1u, 2u}) {
        const unsigned row = 256 * bpp, bytes = row * 384;
        IOMemoryDescriptor videoMem(0xe3000000ULL, bytes), shortVideo(0xe4000000ULL, bytes - 1);
        FakeSurface film(&videoMem, 256, 256, row, bytes,
                         bpp == 1 ? native_dpu::kFmtNv12Video : native_dpu::kFmtP010Video, 2);
        film.plane[0] = {0, row, 256, 256, bpp, row * 256};
        film.plane[1] = {row * 256, row, 128, 128, bpp * 2, row * 128};
        OSObject *movie[4] = {nullptr, &film, nullptr, nullptr};
        auto video = makeMlReq(movie, sRects, dRects, 0x8000000fU, 0, 0xffabcdefU);
        assert(d.validateSwapMultiLayer(&video));
        d.mockQueue.push_back(&video);
        const auto before = d.failed;
        film.mem = &shortVideo;
        film.alloc = bytes - 1; // even a new allocation cannot shrink the cached UV plane
        assert(d.kickOnceMultiLayer(&video) && d.failed == before + 1);
        assert(gB.presentCalls == sentComp && !d.latchRequest && !gPendingSubmitSlotMask);
        d.maybeInitMultiLayer(&v2Ops); // discard unpinned test descriptor before scope exit
        assert(!shortVideo.prepared && film.retains == 1);
        state.yuvEnabled = true;
    }
#endif
    assert(!shortRgb.prepared && shortRgb.retains == 1);
    std::puts("PASS R2-B4 RGB, UBWC and available planar descriptor bounds, unshown timestamps");

    for (unsigned bpp : {1u, 2u}) {
        const unsigned pitch = 128 * bpp, bytes = 768 * bpp;
        IOMemoryDescriptor mem(0xe5000000ULL, bytes);
        const auto format = bpp == 1 ? native_dpu::kFmtNv12Video : native_dpu::kFmtP010Video;
        FakeSurface film(&mem, 64, 4, pitch, bytes, format, 2);
        native_dpu::LayerDesc layer{};
        layer.active = true;
        layer.format = format;
        layer.geom = {0, 0, 64, 4, 0, 0, 64, 4};
        layer.video = {0, 512 * bpp, pitch, pitch, bytes, 709, bpp == 2, false, 0};
        assert(Display::linearExtentValid(&film, bytes, layer));
        assert(!Display::linearExtentValid(&film, bytes - 1, layer));
        film.alloc = bytes - 1;
        assert(!Display::linearExtentValid(&film, bytes, layer));
        film.alloc = bytes;
        layer.video.uvBase = 448 * bpp;
        assert(!Display::linearExtentValid(&film, bytes, layer));
        layer.video.uvBase = 512 * bpp;
        layer.video.bytes = 704 * bpp;
        assert(!Display::linearExtentValid(&film, bytes, layer));
        layer.video.bytes = bytes;
        d.lastBackendLayout = native_dpu::FetchLayout::fromLayers(&layer, 1);
        d.hasBackendLayout = true;
        layer.video.bytes += 64;
        const auto checksBefore = gB.canScanoutCalls;
        gB.refusePresent = true;
        assert(!d.flipLayers(loadActiveDpuBackend(), &layer, 1, 0));
        gB.refusePresent = false;
        assert(gB.canScanoutCalls == checksBefore + 1);
    }
    std::puts("PASS R3-M6 NV12 and P010 require complete Y and UV pitches within allocation and descriptor");

    // A different companion with identical layout cannot inherit an earlier target.
    oneOverlay[1] = &ubwcSurf;
    auto updated = makeMlReq(oneOverlay, sRects, dRects, 0x8000000fU, 0, 0xffabcdefU);
    gB.ubwcForceRetainFail = false;
    gB.ubwcAnchor = ubwcSrc.basePa;
    gB.ubwcTotal = 4096 + 256 * 1024; gB.ubwcOff = 4096;
    gB.ubwcComp = &ubwcComp;
    gB.submitted = 12; gB.retired = 11;
    submit(&updated);
    assert(d.fenceFor == &updated && d.fenceTarget == 12 && gPendingSubmitSlotMask);
    gB.ubwcComp = &ubwcComp2; gB.submitted = 24; gB.retired = 12;
    const auto presents = gB.presentCalls;
    assert(d.kickOnceMultiLayer(&updated) && d.fenceTarget == 24 && d.fenceFor == &updated);
    assert(gB.presentCalls == presents && state.fenceMappings[1].compMemory == &ubwcComp2);
    gB.retired = 24;
    duringWake = [&] { gB.ubwcComp = &ubwcComp; };
    assert(d.kickOnceMultiLayer(&updated));
    duringWake = nullptr;
    assert(!gPendingSubmitSlotMask && !gB.lastReserveCount && d.pendingQueueKick && gB.presentCalls == presents);
    d.pendingQueueKick = false;
    duringCan = [&] { gB.ubwcComp = &ubwcComp2; };
    assert(d.kickOnceMultiLayer(&updated));
    duringCan = nullptr;
    assert(!gPendingSubmitSlotMask && d.pendingQueueKick && gB.presentCalls == presents);
    d.pendingQueueKick = false;
    assert(d.kickOnceMultiLayer(&updated) && d.latchRequest == &updated);
    confirm();
    assert(gB.presentCalls == presents + 1);
    // An unchanged overlay also needs revalidation during another layer's update.
    auto partial = makeMlReq(swap0Only, sRects, dRects, 1, 0, 0);
    duringWake = [&] { gB.ubwcComp = &ubwcComp; };
    submit(&partial);
    duringWake = nullptr;
    assert(d.pendingQueueKick && !gPendingSubmitSlotMask && gB.presentCalls == presents + 1);
    d.clear_up_swap_queue_gated();
    d.pendingQueueKick = false;
    gB.submitted = 32;
    submit(&updated);
    assert(gPendingSubmitSlotMask && d.fenceFor == &updated);
    d.clear_up_swap_queue_gated();
    assert(!gPendingSubmitSlotMask && !gB.lastReserveCount && !d.fenceFor);
    gB.retired = 32;
    std::puts("PASS multi-layer fence recapture, active mapping validation and cancellation rollback");

    // R2-M2: replacing the backend changes the internal mask and format
    // policy, while the old live and unconfirmed mappings must stay wired.
    auto broad = v2Ops;
    broad.capabilities |= native_dpu::kCapYuvNv12P010 | native_dpu::kCapFp16Rgha | native_dpu::kCap10BitL10r;
    broad.internalSlotMask = 0xfff;
    gDpuBackendOps = &broad; ++gDpuBackendGen;
    d.refreshFrameBackend();
    assert(state.ubwcEnabled && state.yuvEnabled == nativeYuvPlaneBindingsPresent());
    assert(state.tenBitEnabled && state.fp16Enabled && state.maxLayers == 4 && state.slotMask == 0xfff);
    // Put the next four shown layers in DP slots under the wide provider.
    state.slotMask = 0xf00;
    submit(&req4);
    confirm();
    state.slotMask = 0x0f0;
    submit(&req4);
    confirm();
    assert(d.scanoutSlotMask() == 0x0f0);
    state.slotMask = 0xf00;
    OSObject *withComp[4] = {&sFullB, &ubwcSurf, surfs[6], surfs[7]};
    auto high = makeMlReq(withComp, sRects, dRects, 0x8000000fU, 1, 0xff112233U);
    submit(&high);
    gNowUs += 500000;
    d.latchTick();
    assert(d.unconfirmedSlotMask == 0xf00 && (gProtectedSlotMask & 0xff0) == 0xff0);
    state.slotMask = 0x0fff;
    assert(d.directSlot(&extraSurf, &extraMem, 256, 256) < 4 && extraMem.prepared);
    auto narrow = v2Ops;
    narrow.capabilities = native_dpu::kCapMultiLayer | native_dpu::kCapDefaultMultiLayer;
    narrow.internalSlotMask = 0x0f0f;
    narrow.defaultMaxLayers = 2;
    assert(d.validateSwapMultiLayer(&req4));
    d.mockQueue.push_back(&req4);
    const auto narrowFailures = d.failed;
    gDpuBackendOps = &narrow; ++gDpuBackendGen;
    gMappedSlotMask = 0;
    d.refreshFrameBackend();
    assert(state.maxLayers == 2 && state.slotMask == 0x0f0f);
    assert(!state.ubwcEnabled && !state.yuvEnabled && !state.fp16Enabled && !state.tenBitEnabled);
    assert(!extraMem.prepared && !shortRgb.prepared);
    Display::ValidatedPlan stale{};
    assert(d.mlCopyValidatedPlan(&req4, &stale) && stale.incompatible);
    assert(d.kickOnceMultiLayer(&req4) && d.failed == narrowFailures + 1 && !gMappedSlotMask);
    for (unsigned k = 4; k < 12; ++k) {
        auto &slot = state.slots[k];
        assert(d.isSlotPinned(k) && slot.surface && (slot.compMemory ? slot.compMemory : slot.memory)->prepared);
    }
    const auto compWires = ubwcComp.prepared;
    submit(&compressed);
    assert(d.failed == narrowFailures + 2 && ubwcComp.prepared == compWires && !gMappedSlotMask);
    OSObject *pair[4] = {&sFull, surfs[1], nullptr, nullptr};
    auto two = makeMlReq(pair, sRects, dRects, 0x8000000fU, 0, 0xff112233U);
    submit(&two);
    assert(gB.lastLayerCount == 2 && (gMappedSlotMask & ~0xfu) == 0 && d.unconfirmedSlotMask == 0xf00);
    confirm();
    assert(!d.unconfirmedSlotMask);
    // Downgrade to a single-layer provider and then grow the same pool again.
    auto single = narrow;
    single.capabilities = 0;
    gDpuBackendOps = &single; ++gDpuBackendGen; d.refreshFrameBackend();
    assert(state.maxLayers == 1 && state.slotMask == 0xf && !d.validateSwapMultiLayer(&two));
    gDpuBackendOps = &broad; ++gDpuBackendGen; d.refreshFrameBackend();
    assert(state.maxLayers == 4 && state.fp16Enabled && state.tenBitEnabled && !ubwcComp.prepared);
    std::puts("PASS R2-M2 activation refresh, narrower layer and slot caps, live and unconfirmed pinning");

    // R2-M4 / R2-m2: all eight DP-safe mappings are occupied at shutdown.
    // The successor must recover using only its queued frame and timer events.
    state.slotMask = 0x00f;
    submit(&req4);
    confirm();
    assert(d.scanoutSlotMask() == 0x00f);
    state.slotMask = 0xf00;
    submit(&high);
    assert(d.latchRequest == &high && d.scanoutSlotMask() == 0xf0f);
    gNowUs += 500000;
    d.latchTick();
    state.slotMask = 0xf0f;
    assert(d.unconfirmedSlotMask == 0xf00 && d.scanoutSlotMask() == 0xf && gProtectedSlotMask == 0xf0f);
    const auto beforePartial = gBootFlipCalls, beforePresent = gB.presentCalls;
    const auto shownBg = state.curBackground;
    assert(shownBg == 0xff112233U);
    int shown[4];
    std::memcpy(shown, state.shownSlots, sizeof(shown));
    OSObject *partialLayers[4] = {&sFull, &extraSurf, surfs[2], surfs[3]};
    // Even a full-screen base plus cursor still inherits live layers 2 and 3.
    for (unsigned updates : {2U, 0x80000002U, 0x80000003U, 0xfU}) {
        auto partial = makeMlReq(partialLayers, sRects, dRects, updates, 0, 0);
        const auto failures = d.failed;
        submit(&partial);
        assert(d.failed == failures + 1 && d.mockQueue.empty() && !d.mlIsValidated(&partial));
        assert(!d.transferred && !d.backendBootConfirmPending && !d.latchRequest && !d.backendFlipDeferred);
        assert(gBootFlipCalls == beforePartial && gB.presentCalls == beforePresent && !extraMem.prepared);
        assert(state.curBackground == shownBg && d.unconfirmedSlotMask == 0xf00 && gProtectedSlotMask == 0xf0f);
        for (unsigned l = 0; l < 4; ++l) {
            assert(state.curLayerState[l].active && state.shownSlots[l] == shown[l]);
            assert(state.slots[shown[l]].surface == lSurfs[l] && state.slots[shown[l]].memory->prepared);
        }
    }
    std::puts("PASS R3-M2 partial updates fail unshown without erasing four inherited layers or their background");
    // A priority cursor takes the head while the full replacement is waiting
    // for its black GOP latch. The released slots must not become a blank base
    // for the cursor or for a partial desktop.
    {
        auto replacement = makeMlReq(partialLayers, sRects, dRects, 0x8000000fU, 0, shownBg);
        auto cursor = reqCurB;
        const auto failures = d.failed;
        submit(&replacement);
        assert(d.backendBootConfirmPending && d.backendBootConfirmCaller == Display::BootCaller::Recovery);
        assert(!state.recoveryNeedsFullFrame && d.validateSwapMultiLayer(&cursor));
        d.mockQueue.insert(d.mockQueue.begin(), &cursor);
        gB.ctlFlushReg = 0; gNowUs += 500; d.latchTick();
        assert(d.bootScanoutCurrent() && state.recoveryNeedsFullFrame && state.requiredUpdates == 0x8000000fU);
        assert(!d.transferred && d.pendingSwapRequest() == &cursor && !d.scanoutSlotMask());
        assert(d.kickOnceMultiLayer(&cursor) && d.failed == failures + 1);
        auto omitted = makeMlReq(partialLayers, sRects, dRects, 0x80000003U, 0, shownBg);
        const uint32_t inset[] = {1, 0, d.dispW - 1, d.dispH};
        std::memcpy(omitted.raw + kRequestRect1, inset, sizeof(inset));
        assert(d.validateSwapMultiLayer(&omitted));
        d.mockQueue.insert(d.mockQueue.begin(), &omitted);
        assert(d.kickOnceMultiLayer(&omitted) && d.failed == failures + 2);
        assert(gB.presentCalls == beforePresent && gBootFlipCalls == beforePartial + 1 && !d.latchRequest);
        assert(d.pendingSwapRequest() == &replacement && state.recoveryNeedsFullFrame);
        gB.refusePresent = true;
        assert(d.kickOnceMultiLayer(&replacement) && d.pendingQueueKick && state.recoveryNeedsFullFrame);
        gB.refusePresent = false;
        d.pendingQueueKick = false;
        assert(d.kickOnceMultiLayer(&replacement) && d.latchRequest == &replacement && state.recoveryNeedsFullFrame);
        assert(gB.lastActiveMask == 0xf && gB.lastBg == shownBg);
        confirm();
        assert(!state.recoveryNeedsFullFrame && !state.requiredUpdates && d.mockQueue.empty());
        submit(&cursor);
        assert(d.latchRequest == &cursor && gB.lastActiveMask == 0xf && gB.lastBg == shownBg);
        confirm();
        state.slotMask = 0x00f;
        submit(&req4);
        confirm();
        assert(d.scanoutSlotMask() == 0x00f);
    }
    std::puts("PASS R4-M7 priority cursor before GOP confirmation fails unshown until a full replacement latches");

    // Occupy all eight slots again. A successful GOP poll has its own
    // hardware deadline, independent of the replacement's refusal budget.
    for (uint32_t nextMask : {0U, 0x80000003U, 0x80000001U}) {
        state.slotMask = 0xf00;
        submit(&high);
        gNowUs += 500000; d.latchTick();
        state.slotMask = 0xf0f;
        assert(d.unconfirmedSlotMask == 0xf00 && d.scanoutSlotMask() == 0xf);
        auto replacement = makeMlReq(partialLayers, sRects, dRects, 0x8000000fU, 0, shownBg);
        const auto failures = d.failed;
        submit(&replacement);
        assert(d.backendBootConfirmPending && d.backendBootConfirmCaller == Display::BootCaller::Recovery);
        const auto original = d.reslotSince(&replacement);
        gNowUs += 50000; d.latchTick();
        assert(original && d.backendBootConfirmPending && d.failed == failures);
        gB.refusePresent = true;
        gB.ctlFlushReg = 0; gNowUs += 10000; d.latchTick();
        assert(d.bootScanoutCurrent() && state.recoveryNeedsFullFrame && state.requiredUpdates == 0x8000000fU);
        assert(!d.latchRequest && d.pendingQueueKick && d.failed == failures);
        assert(d.reslotSince(&replacement) == mach_absolute_time() && d.reslotSince(&replacement) > original);
        gB.refusePresent = false;
        if (!nextMask) {
            gNowUs += 49999;
            assert(!d.expireParkedReslot());
            d.pendingQueueKick = false;
            assert(d.kickOnceMultiLayer(&replacement) && d.latchRequest == &replacement);
            assert(gB.lastActiveMask == 0xf && state.recoveryNeedsFullFrame);
            confirm();
            assert(d.failed == failures);
            submit(&reqCurB);
            assert(d.latchRequest == &reqCurB && gB.lastActiveMask == 0xf);
            confirm();
        } else {
            gNowUs += 50000; d.latchTick();
            assert(d.failed == failures + 1 && d.mockQueue.empty() && !d.reslotSince(&replacement));
            if (nextMask == 0x80000001U) d.clear_up_swap_queue_gated();
            const auto sent = gB.presentCalls;
            auto cursorOnly = makeMlReq(oneOverlay, sRects, dRects, 0x8000000fU, 0, shownBg);
            auto cropped = makeMlReq(pair, sRects, dRects, nextMask, 0, shownBg);
            const uint32_t halfHeight = d.dispH / 2;
            std::memcpy(cropped.raw + kRequestRect1 + 12, &halfHeight, 4);
            for (auto *partial : {&reqCurB, &reqPingPong, &cursorOnly, &cropped}) {
                const auto before = d.failed;
                submit(partial);
                assert(d.failed == before + 1 && d.mockQueue.empty() && state.recoveryNeedsFullFrame);
                assert(!d.latchRequest && !d.scanoutSlotMask() && gB.presentCalls == sent);
            }
            auto desktop = makeMlReq(pair, sRects, dRects, nextMask, 0, shownBg);
            submit(&desktop);
            assert(d.latchRequest == &desktop && gB.lastActiveMask == (nextMask & 0xfU));
            assert(state.recoveryNeedsFullFrame && state.requiredUpdates == 0x8000000fU);
            confirm();
            submit(&reqCurB);
            assert(d.latchRequest == &reqCurB && gB.lastActiveMask == 3);
            confirm();
        }
        assert(!state.recoveryNeedsFullFrame && !state.requiredUpdates && d.mockQueue.empty());
        state.slotMask = 0x00f;
        submit(&req4);
        assert(d.latchRequest == &req4);
        confirm();
        assert(d.scanoutSlotMask() == 0x00f);
    }
    std::puts("PASS R5-M6 60 ms GOP latch renews retry, terminal failure permits a smaller full desktop but no partial frame");

    // Fail a valid BGRA mapping, then preempt the real black prefill and
    // Copy submission before any CPU or GPU writer can draw the desktop.
    IOMemoryDescriptor copyMem(0xe9000000ULL, mFull.len);
    FakeSurface copySurface(&copyMem, sFull.w, sFull.h, sFull.stride, sFull.alloc, sFull.fmt, 0);
    {
        state.slotMask = 0xf0f;
        OSObject *copyLayers[4] = {&copySurface, nullptr, nullptr, nullptr};
        auto copy = makeMlReq(copyLayers, sRects, dRects, 0x8000000fU, 0, 0xff000000U);
        const auto sent = gB.presentCalls, failures = d.failed;
        assert(d.validateSwapMultiLayer(&copy));
        d.mockQueue.push_back(&copy);
        refuseMapping = true;
        assert(!d.kickOnceMultiLayer(&copy));
        refuseMapping = false;
        std::memset(bootFb.data(), 0xaa, bootFb.size());
        d.beginCopyFallback(&copy);
        std::memcpy(&blankPx, bootFb.data(), 4);
        assert(blankPx == 0xff000000U && d.bootPreFilledBlack && d.backendBootConfirmPending);
        assert(d.backendBootConfirmCaller == Display::BootCaller::Copy && !state.recoveryNeedsFullFrame);
        assert(d.validateSwapMultiLayer(&reqCurB));
        d.mockQueue.insert(d.mockQueue.begin(), &reqCurB);
        gB.ctlFlushReg = 0; gNowUs += 1000; d.latchTick();
        assert(d.bootScanoutCurrent() && state.recoveryNeedsFullFrame && !d.scanoutSlotMask());
        assert(d.pendingSwapRequest() == &reqCurB && d.kickOnceMultiLayer(&reqCurB));
        assert(d.failed == failures + 1 && !d.latchRequest && gB.presentCalls == sent);
        assert(d.pendingSwapRequest() == &copy && d.kickOnceMultiLayer(&copy));
        assert(d.latchRequest == &copy && gB.lastActiveMask == 1 && state.recoveryNeedsFullFrame);
        confirm();
        assert(!state.recoveryNeedsFullFrame && !state.requiredUpdates);
        submit(&reqCurB);
        assert(gB.lastActiveMask == 3 && gB.armedKeys[0] == copyMem.basePa);
        confirm();
        state.slotMask = 0x00f;
        submit(&req4);
        assert(d.latchRequest == &req4);
        confirm();
    }
    std::puts("PASS R5-M7 priority cursor preempting a Copy latch fails unshown until a desktop latches");
    state.slotMask = 0xf00;
    submit(&high);
    assert(d.latchRequest == &high && d.scanoutSlotMask() == 0xf0f);
    d.panelPowerOff = true;
    d.stopRevoke();
    assert(d.unconfirmedSlotMask == 0xf0f && gRetiringSlotMask == 0xf0f);
    d.ml = nullptr;
    state = {};
    assert(!ubwcSrc.prepared && ubwcComp.prepared == 1 && !ubwcComp2.prepared);
    for (unsigned k = 0; k < 12; ++k) {
        if (!(0xf0f & (1u << k))) continue;
        auto &owner = gRetiringBacking[k];
        assert(scanoutAnchors[k] && owner.surface && owner.memory);
        assert((owner.compMemory ? owner.compMemory : owner.memory)->prepared);
        assert(!mapScanoutSlot(2, k, d.directPages, 1));
    }
    Display successor{};
    successor.bootMapping = &bootMap;
    successor.directPagesCap = native_dpu::kMaxSlotPages;
    gDpuBackendOps = &narrow; ++gDpuBackendGen;
    successor.refreshFrameBackend();
    assert(successor.ml && successor.ml->slotMask == 0xf0f);
    successor.bootSubmission = gScanoutSubmission - 1;
    assert(!successor.completeBootLatchConfirmed() && ubwcComp.prepared == 1);
    // Sheng accepts only its reserved keyless GOP address. A rejected address
    // must leave the predecessor's entire pool wired and the swap unshown.
    shengBootOnly = true;
    auto unknown = two;
    const auto beforeUnknown = gScanoutSubmission;
    const auto attemptsBeforeUnknown = gBootFlipCalls, layoutsBeforeUnknown = gBootLayoutChecks;
    assert(!successor.backendOwned && !gLinearCalls);
    assert(successor.validateSwapMultiLayer(&unknown));
    successor.mockQueue.push_back(&unknown);
    assert(successor.kickOnceMultiLayer(&unknown));
    const auto sinceUnknown = successor.reslotSince(&unknown);
    for (unsigned attempt = 1; attempt <= 3; ++attempt) {
        if (attempt > 1) {
            gNowUs += attempt == 2 ? 500 : 49499;
            successor.latchTick();
        }
        assert(gBootLayoutChecks == layoutsBeforeUnknown + attempt && gBootFlipCalls == attemptsBeforeUnknown + attempt);
        assert(gLastBootFlipIova == 0xd4000000U && gScanoutSubmission == beforeUnknown && !gLinearCalls);
        assert(successor.backendOwned && successor.backendFlipDeferred && successor.backendFlipBoot);
        assert(successor.backendFlipBootCaller == Display::BootCaller::Recovery && !successor.backendBootConfirmPending);
        assert(sinceUnknown && successor.backendFlipSince == sinceUnknown && successor.reslotSince(&unknown) == sinceUnknown);
        assert(successor.transferred && !successor.retireCalls && gRetiringSlotMask == 0xf0f && ubwcComp.prepared);
    }
    ++gNowUs; successor.latchTick();
    assert(!successor.reslotSince(&unknown) && gBootFlipCalls == attemptsBeforeUnknown + 3);
    assert(gScanoutSubmission == beforeUnknown && !gLinearCalls && !successor.ml->recoveryNeedsFullFrame);
    assert(successor.failed == 1 && successor.mockQueue.empty() && !successor.backendBootConfirmPending);
    assert(!successor.backendFlipDeferred && !successor.transferred && gRetiringSlotMask == 0xf0f && ubwcComp.prepared);
    for (unsigned k = 0; k < 12; ++k) if (0xf0f & (1u << k)) {
        const auto &owner = gRetiringBacking[k];
        assert(scanoutAnchors[k] && owner.surface && (owner.compMemory ? owner.compMemory : owner.memory)->prepared);
    }
    std::puts("PASS R4-m1 supported layout, refused 0xd4000000 presentation retries as Busy until 50 ms without linear fallback");
    bootMap.pa = gVideo.v_baseAddr = 0xb8000000ULL;
    successor.bootPreFilledBlack = false;
    std::memset(bootFb.data(), 0xaa, bootFb.size());

    // A cursor moves ahead after GOP submission. Exercise a timeout and a
    // lost generation *before* 50 ms, so the terminal bit is independently tested.
    for (bool timeout : {true, false}) {
        auto desktop = two;
        auto cursor = reqCurB;
        const auto failures = successor.failed, attempts = gBootFlipCalls;
        assert(successor.validateSwapMultiLayer(&desktop));
        successor.mockQueue.push_back(&desktop);
        assert(successor.kickOnceMultiLayer(&desktop) && successor.backendBootConfirmPending);
        assert(successor.backendBootConfirmCaller == Display::BootCaller::Recovery);
        assert(gLastBootFlipIova == 0xb8000000U && gBootFlipCalls == attempts + 1);
        const auto since = successor.reslotSince(&desktop);
        assert(since && successor.validateSwapMultiLayer(&cursor));
        successor.mockQueue.insert(successor.mockQueue.begin(), &cursor);
        // Force eviction with the desktop behind the priority head, first
        // with a retry timestamp alone and then with a terminal failure.
        std::vector<OriginalLegacySwapRequest> pressure(31, two);
        auto flood = [&] {
            const auto walks = successor.queuedAfterCalls;
            for (auto &r : pressure) assert(successor.validateSwapMultiLayer(&r));
            assert(successor.queuedAfterCalls == walks && successor.mlValidatedCount() == 32);
            assert(successor.reslotSince(&desktop) == since && successor.mlIsValidated(&cursor));
        };
        if (timeout) flood();
        if (!timeout) ++gDpuBackendGen;
        gNowUs += timeout ? 500000 : 1000;
        successor.latchTick();
        if (!timeout) flood();
        Display::ValidatedPlan deferred{};
        assert(!successor.backendBootConfirmPending && !successor.transferred && successor.failed == failures);
        assert(successor.mlCopyValidatedPlan(&desktop, &deferred) && deferred.terminalFailure && deferred.retrySince == since);
        assert(successor.reslotBudgetExpired(&desktop) == timeout && successor.pendingSwapRequest() == &cursor);
        // Protect the other 30 entries too. One has a terminal failure
        // without a deadline, the others have only retry timestamps.
        assert(!successor.mlIsValidated(&pressure.front()));
        successor.mockQueue.push_back(&pressure[1]);
        successor.rememberFailedRetirement(&pressure[1]);
        for (unsigned i = 2; i < pressure.size(); ++i) {
            successor.mockQueue.push_back(&pressure[i]);
            assert(successor.reslotSince(&pressure[i], since) == since);
        }
        const auto walks = successor.queuedAfterCalls, gated = successor.gatedWalks;
        const auto background = successor.ml->valBackground;
        assert(!successor.validateSwapMultiLayer(&reqBlackBlank) && !gLastValAccepted && !gPanelBlanked);
        assert(successor.queuedAfterCalls - walks == successor.gatedWalks - gated && successor.ml->valBackground == background);
        assert(!successor.mlAdoptUnvalidatedSwap(&reqBlackBlank) && !successor.mlIsValidated(&reqBlackBlank));
        assert(successor.mlCopyValidatedPlan(&pressure[1], &deferred) && deferred.terminalFailure && !deferred.retrySince);
        gBackendContended = true;
        assert(!successor.validateSwapMultiLayer(&desktop));
        gBackendContended = false;
        successor.mlPruneStaleValidated();
        assert(successor.mlCopyValidatedPlan(&desktop, &deferred) && deferred.terminalFailure && deferred.retrySince == since);
        assert(successor.mlValidatedCount() == 32);
        successor.mockQueue.resize(2);
        successor.mlPruneStaleValidated();
        assert(successor.mlValidatedCount() == 2);
        // The cursor cannot allocate from this pool either.
        assert(successor.kickOnceMultiLayer(&cursor) && successor.failed == failures + 1);
        assert(successor.pendingSwapRequest() == &desktop && successor.reslotSince(&desktop) == since);
        assert(successor.validateSwapMultiLayer(&desktop) && successor.reslotSince(&desktop) == since);
        assert(successor.kickOnceMultiLayer(&desktop) && successor.failed == failures + 2);
        assert(successor.mockQueue.empty() && !successor.mlIsValidated(&desktop) && !successor.reslotSince(&desktop));
        assert(gBootFlipCalls == attempts + 1 && !successor.transferred && !successor.backendBootConfirmPending);
        assert(gRetiringSlotMask == 0xf0f && ubwcComp.prepared);
    }
    std::puts("PASS R3-M3 cursor preemption preserves terminal recovery failure and first retry timestamp");
    std::puts("PASS R4-M8 desktop and priority cursor survive 31 more validations and a fully protected cache rejects new plans");

    // A busy recovery must expire without recycling any of the eight slots.
    auto expired = two;
    const auto beforeExpiry = successor.failed;
    gB.deferBoot = true;
    assert(successor.validateSwapMultiLayer(&expired));
    successor.mockQueue.push_back(&expired);
    assert(successor.kickOnceMultiLayer(&expired) && successor.backendFlipDeferred);
    gNowUs += 50000; successor.latchTick();
    assert(successor.failed == beforeExpiry + 1 && successor.mockQueue.empty() && !successor.reslotSince(&expired));
    assert(gRetiringSlotMask == 0xf0f && ubwcComp.prepared && !successor.backendBootConfirmPending);
    const auto beforeRecovery = successor.retireCalls;
    const auto flips = gBootFlipCalls, sent = gB.presentCalls;
    assert(successor.validateSwapMultiLayer(&two));
    successor.mockQueue.push_back(&two);
    assert(successor.kickOnceMultiLayer(&two));
    assert(successor.backendFlipDeferred && successor.backendFlipBoot && successor.transferred);
    assert(gBootFlipCalls == flips + 1 && gB.presentCalls == sent && gRetiringSlotMask == 0xf0f);
    const auto recoverySince = successor.reslotSince(&two);
    assert(recoverySince && successor.backendFlipSince == recoverySince);
    std::memcpy(&blankPx, bootFb.data(), 4);
    assert(blankPx == 0xff000000U && successor.bootPreFilledBlack);
    gNowUs += 500; gB.deferBoot = false; successor.latchTick();
    assert(successor.backendBootConfirmPending && !successor.latchRequest && successor.retireCalls == beforeRecovery);
    assert(successor.backendBootConfirmCaller == Display::BootCaller::Recovery);
    assert(gLastBootFlipIova == 0xb8000000U && gLastBootFlipStride == gVideo.v_rowBytes);
    gB.ctlFlushReg = gB.pendingFlushMask = 3;
    gNowUs += 500; successor.latchTick();
    assert(gRetiringSlotMask == 0xf0f && ubwcComp.prepared && gB.presentCalls == sent);
    bool unmapped = false;
    beforeSlotMap = [&] {
        if (unmapped) return;
        for (unsigned k = 0; k < 12; ++k) {
            if (!(0xf0f & (1u << k))) continue;
            assert(!scanoutAnchors[k] && !gMappedSlotOwner[k] && !gProtectedSlotAnchor[k]);
        }
        // The successor has just prepared its first descriptor, before retain().
        assert(!gRetiringSlotMask && !ubwcComp.prepared && !mFullB.prepared);
        assert(mFull.prepared == 1 && mFull.retains == 1);
        unmapped = true;
    };
    // The deferred submission can also confirm just inside the 500 ms limit.
    gB.ctlFlushReg = 0; gNowUs += 499499; successor.latchTick();
    beforeSlotMap = nullptr;
    assert(unmapped && !successor.backendBootConfirmPending && successor.latchRequest == &two);
    assert(successor.ml->recoveryNeedsFullFrame);
    assert(successor.reslotSince(&two) == mach_absolute_time() && successor.retireCalls == beforeRecovery);
    assert(gB.presentCalls == sent + 1 && gB.lastActiveMask == 3 && gBootFlipCalls == flips + 2);
    assert(ubwcSrc.retains == 1 && ubwcComp.retains == 1 && ubwcSurf.retains == 1);
    for (const auto &owner : gRetiringBacking) assert(!owner.surface && !owner.memory && !owner.compMemory);
    gB.ctlFlushReg = 0; ++gB.fc; gNowUs += 1000; successor.latchTick();
    assert(!successor.ml->recoveryNeedsFullFrame);
    assert(successor.retireCalls == beforeRecovery + 1 && successor.failed == beforeExpiry + 1 && !successor.reslotSince(&two));
    std::puts("PASS R3-m3 automatic Sheng GOP recovery accepts 0xb8000000 and rejects 0xd4000000");
    confirmBoot(successor);
    successor.stopRevoke();
    delete successor.ml->planLock;
    IOFree(successor.ml, sizeof(Display::MultiLayerState));
    for (auto *memory : mems) assert(!memory->prepared && memory->retains == 1);
    std::puts("PASS R2-M4 automatic eight-slot black GOP recovery and R2-m2 retired anchor withdrawal");

    // Promote after a legacy latch, including a second legacy frame that
    // was already armed with a different pitch when the pool changed.
    enum class Promotion { Shown, Pending, MissingStride, MissingDescriptor };
    for (auto mode : {Promotion::Shown, Promotion::Pending, Promotion::MissingStride, Promotion::MissingDescriptor}) {
        Display late{};
        late.bootMapping = &bootMap;
        late.directPagesCap = native_dpu::kMaxSlotPages;
        gDpuBackendOps = &single;
        late.backendStartedGen = late.fenceBackendGen = ++gDpuBackendGen;
        late.maybeInitMultiLayer(&single);
        assert(!late.ml);
        IOMemoryDescriptor nextMem(0xf1000000ULL, 5120ULL * late.dispH);
        FakeSurface next(&nextMem, late.dispW, late.dispH, 0, nextMem.len, 0x26424741U, 1);
        next.plane[0].row = 5120;
        auto legacy = reqDeskA;
        auto armLegacy = [&](FakeSurface &surface) {
            const int slot = late.directSlot(&surface, surface.mem);
            assert(slot >= 0);
            late.mockQueue.push_back(&legacy);
            auto &s = late.directSlots[slot];
            assert(late.flip(s.iova, nativeSurfaceStride(&surface), &s, &legacy) == Display::FlipOutcome::Submitted);
            assert(late.pendingSlot == slot && late.latchRequest == &legacy);
        };
        auto latch = [&] {
            ++gB.fc; gB.ctlFlushReg = 0; gNowUs += 1000; late.latchTick();
            assert(!late.latchRequest && !late.transferred && late.mockQueue.empty());
        };
        armLegacy(sFull);
        latch();
        const int shown = late.shownSlot;
        assert(shown >= 0 && late.shownStride == sFull.stride && mFull.prepared);
        if (mode == Promotion::Pending) armLegacy(next);
        if (mode == Promotion::MissingStride) late.shownStride = 0;
        if (mode == Promotion::MissingDescriptor) sFull.mem = nullptr;
        gDpuBackendOps = &v2Ops;
        late.backendStartDeferred = true;
        late.refreshFrameBackend();
        sFull.mem = &mFull;
        assert(late.ml && late.ml->shownSlots[0] == shown && !late.directSlots[shown].surface);
        assert(late.ml->slots[shown].surface == &sFull && late.isSlotPinned(shown));
        const auto sent = gB.presentCalls, boots = gBootFlipCalls;
        auto cursor = reqCurB;
        if (mode == Promotion::MissingStride || mode == Promotion::MissingDescriptor) {
            assert(!late.ml->curLayerState[0].active);
            auto disable = makeMlReq(noSurfs, sRects, dRects, 2, 2, 0);
            for (auto *r : {&cursor, &disable}) {
                assert(late.validateSwapMultiLayer(r));
                assert(!gPanelBlanked && !native_legacy_panel_off);
                late.mockQueue.push_back(r);
                assert(late.kickOnceMultiLayer(r) && late.mockQueue.empty() && !late.transferred);
                assert(late.shownSlot == shown && mFull.prepared && late.isSlotPinned(shown));
            }
            assert(late.failed == 2 && gB.presentCalls == sent && gBootFlipCalls == boots);
        } else {
            auto &base = mode == Promotion::Pending ? next : sFull;
            const auto &cur = late.ml->curLayerState[0];
            const auto &armed = late.ml->nextLayerState[0];
            assert(cur.active && cur.format == sFull.fmt && cur.stride == sFull.stride);
            assert(armed.active && armed.format == base.fmt && armed.stride == nativeSurfaceStride(&base));
            assert(!armed.geom.scaled() && armed.geom.sw == late.dispW && armed.geom.sh == late.dispH);
            assert(late.ml->valLayerState[0].active && late.ml->valLayerState[0].stride == armed.stride);
            if (mode == Promotion::Pending) latch();
            assert(late.validateSwapMultiLayer(&cursor));
            late.mockQueue.push_back(&cursor);
            assert(late.kickOnceMultiLayer(&cursor) && late.latchRequest == &cursor);
            assert(gB.presentCalls == sent + 1 && gB.lastActiveMask == 0x3 && gB.armedKeys[0] == base.mem->basePa);
            latch();
            assert(!late.failed && late.ml->slots[late.shownSlot].surface == &base);
        }
        confirmBoot(late);
        late.stopRevoke();
        delete late.ml->planLock;
        IOFree(late.ml, sizeof(Display::MultiLayerState));
        assert(!mFull.prepared && !nextMem.prepared && !mems[1]->prepared);
    }
    std::puts("PASS R4-M6 late promotion preserves legacy layer zero for cursor mask 0x3 and fails unsafe inheritance unshown");
    for (auto *s : surfs) delete s;
    for (auto *m : mems) delete m;
    std::puts("PASS: NativeLegacyDisplay multi-layer frontend (4-layer validate/kick, macOS TAILQ_INSERT_HEAD cursor preemption, fenceTick preemption, unvalidated head adoption, latchCanceled SMMU safety, timedKickDeferred vblank flush, reason=0 non-black wake + panelPowerOff guard, UBWC staleness, directToBoot, contended retry)");
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix='gop-multilayer-') as directory:
    root = Path(directory)
    (root / 'methods.inc').write_text(methods_code)
    (root / 'test.cpp').write_text(harness)
    subprocess.run([os.environ.get('CXX', 'c++'), '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                    '-I', str(repo),
                    str(root / 'test.cpp'), '-o', str(root / 'test')], check=True)
    subprocess.run([str(root / 'test')], check=True)
    assert 'setProperty("CursorPlane",1ULL,32);' in text, 'FAIL: missing CursorPlane=1 property for macOS multi-layer'
    assert 'removeProperty("CursorPlane");' in text, 'FAIL: missing removeProperty("CursorPlane") in publishOneLayer'
    assert 'setProperty("PreferredTimingElements",timings)' in text, 'FAIL: missing PreferredTimingElements'
    assert 'panelPowerOff=true;standbyRequested=true;displayAwakeConfirmed=false;\n            __atomic_store_n(&native_legacy_panel_off,1u,__ATOMIC_RELEASE);' in text, 'FAIL: applyPowerStateLocked(0) must not set gPanelBlanked=true'
    assert 'bool are_timings_enabled() const override' in text, 'FAIL: missing macOS slot 470 are_timings_enabled'
    assert 'return IOMobileFramebufferLegacy::setProperties(properties);' in text
    assert text.count('void clear_up_swap_queue_gated() override') == 1, 'FAIL: missing macOS slot 471 clear_up_swap_queue_gated'
    assert 'IOReturn getDigitalModeBlock(' in text, 'FAIL: missing macOS slot 333 getDigitalModeBlock'
    subprocess.run([os.environ.get('CXX', 'c++'), '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-DNATIVE_LEGACY_MACOS=1', '-DNATIVE_LEGACY_HAS_PLANAR_IOSURFACE=1',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                    '-I', str(repo),
                    str(root / 'test.cpp'), '-o', str(root / 'test-macos')], check=True)
    subprocess.run([str(root / 'test-macos')], check=True)
