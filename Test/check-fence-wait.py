#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Run the display's actual fence-wait (including dual-ring both_rings_fences) and cancellation methods with a fake GPU."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile

source = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / 'NativeLegacyDisplay.cpp'
text = source.read_text()
methods = []
for start, end, keep in [('    static bool resolveCpuSourceSignature(', '    static void fenceFired(', ''),
                         ('    void cancelGpuSwap()', '    // Called by the GPU client', ''),
                         ('    bool cancelSwapsAfterTimeout()', '\n    }\n#endif', '\n    }')]:
    at = text.index(start)
    methods.append(text[at:text.index(end, at)].replace(' override', '') + keep)

harness = r'''
#include <cassert>
#include <cstdint>
#include <cstdio>
#include "NativeDpuBackend.h"
#include "NativeTimedPresent.h"
#include "NativeScanReturn.h"
#include "NativeSnapshotPin.h"

struct OriginalLegacySwapRequest {};
struct OSObject {};
using IOByteCount = uint64_t;
using IOReturn = int32_t;
static constexpr IOReturn kIOReturnSuccess = 0;
static constexpr IOReturn kIOReturnNoMemory = -536870211;
static constexpr unsigned kIOMemoryMapperNone = 0;
struct IOMemoryDescriptor {
    uint64_t len = 4096;
    uint64_t physBase = 0x1000;
    bool failPrepare = false;
    bool prepared = false;
    IOReturn prepare() { if (failPrepare) return kIOReturnNoMemory; prepared = true; return kIOReturnSuccess; }
    void complete() { prepared = false; }
    uint64_t getLength() const { return len; }
    uint64_t getPhysicalSegment(IOByteCount offset, IOByteCount *length, unsigned) const {
        if (!prepared || offset >= len) { if (length) *length = 0; return 0; }
        if (length) *length = len - offset;
        return physBase + offset;
    }
};
static uint64_t clockNow = 1000000;
static uint64_t mach_absolute_time() { return clockNow; }
static void absolutetime_to_nanoseconds(uint64_t time, uint64_t *out) { *out = time; }
static uint64_t nowUs() { return clockNow / 1000; }
static uint32_t native_legacy_direct[14];
static uint64_t native_legacy_e1_stats[16];
static uint64_t native_legacy_last_display_wait;
static uint64_t native_legacy_swap_timeouts;
static const NativeDpuBackendOps *gDpuBackendOps = nullptr;

struct NativeAdrenoSurfaceFenceInfo {
    uint32_t global_submitted, global_retired;
    uint32_t ring_done[2], surf_target[2];
    uint32_t recovery_epoch, detail_state, flags;
};

static bool queryKnown, bothKnown;
static uint32_t querySubmitted, queryRetired, queryReason;
static uint32_t qR0Sub, qR0Hw, qR1Sub, qR1Hw;

static bool detail(uint32_t *submitted, uint32_t *retired, uint32_t *extra) {
    extra[2] = queryReason;
    if (queryKnown) { *submitted = querySubmitted; *retired = queryRetired; }
    return queryKnown;
}
static bool legacy(uint32_t *submitted, uint32_t *retired) {
    uint32_t extra[3] = {};
    return detail(submitted, retired, extra);
}
static bool bothRingsFn(uint32_t *r0s, uint32_t *r0h, uint32_t *r1s, uint32_t *r1h) {
    if (!bothKnown) return false;
    *r0s = qR0Sub; *r0h = qR0Hw; *r1s = qR1Sub; *r1h = qR1Hw;
    return true;
}

static bool (*querySurf)(uint64_t, uint64_t, uint64_t, NativeAdrenoSurfaceFenceInfo *) = nullptr;
static bool (*queryBoth)(uint32_t *, uint32_t *, uint32_t *, uint32_t *) = nullptr;
static bool (*queryDetail)(uint32_t *, uint32_t *, uint32_t *) = detail;
static bool (*queryLegacy)(uint32_t *, uint32_t *) = legacy;
static bool (*queryLockfree)(uint32_t[2], uint32_t *) = nullptr;
static void (*armWatch)(uint32_t, uint32_t, uint32_t, bool) = nullptr;
static void (*noteDisplayWait)(void) = nullptr;

#define native_adreno_surface_fence (*querySurf)
#define native_adreno_both_rings_fences (*queryBoth)
#define native_adreno_fences_detail (*queryDetail)
#define native_adreno_fences (*queryLegacy)
#define native_adreno_ring_done_lockfree (*queryLockfree)
#define native_adreno_arm_display_watch (*armWatch)
#define sheng_gpu_note_display_wait (*noteDisplayWait)

enum { GpuTraceDisplayFence = 22 };
static unsigned lastReason;
template<class... Args> static void gpuTraceEvent(unsigned, unsigned, uint64_t, unsigned reason, Args...) { lastReason = reason; }
struct Phase1Write { Phase1Write() {} ~Phase1Write() {} };
struct BackendGuard {
    uint32_t &lock;
    explicit BackendGuard(uint32_t &l) : lock(l) {
        while (__atomic_exchange_n(&lock, 1u, __ATOMIC_ACQUIRE) != 0u) {}
    }
    ~BackendGuard() { __atomic_store_n(&lock, 0u, __ATOMIC_RELEASE); }
};
static void obsInc(unsigned) {}
struct Timer {
    unsigned delay = 0, polls = 0;
    void setTimeoutUS(unsigned us) { delay = us; ++polls; }
    void cancelTimeout() { delay = 0; }
};

struct ActiveDpuBackend { const NativeDpuBackendOps *ops; uint64_t gen; bool contended; };
static bool gBackendContended = false, gBackendFenceRequired = false;
static bool gPanelBlanked = false;
static void sheng_display_standby_notify(bool) {}
static uint64_t gBackendGen = 1;
static uint64_t &gDpuBackendGen = gBackendGen;
static inline ActiveDpuBackend loadActiveDpuBackend() {
    if (gBackendContended) return {nullptr, 0, true};
    return {__atomic_load_n(&gDpuBackendOps, __ATOMIC_ACQUIRE), gBackendGen, false};
}
struct BootWrite { static void finish(uint64_t) {} };
struct IOService { void release() {} };
#define OSSafeReleaseNULL(x) do { if (x) { (x)->release(); (x) = nullptr; } } while (0)
static bool native_gop_gpu_withdraw(IOService *, void *) { return true; }
struct Display {
    uint64_t displayId = 1;
    IOService *gpuPresenter = nullptr;
    void settleGpuDesktop(bool) {}
    void release() {}
    struct UbwcInfo { bool active = false; };
    struct DirectSlot { OSObject *surface = nullptr; IOMemoryDescriptor *memory = nullptr; uint32_t iova = 0; uint64_t used = 0, physical = 0, midPhysical = 0, lastPhysical = 0, anchorPhysical = 0; UbwcInfo ubwc = {}; IOMemoryDescriptor *compMemory = nullptr; uint32_t pages = 0; uint64_t mapGen = 0; uint64_t mappedBackendGen = 0, mappedActivationSeq = 0; };
    struct E1Snapshot { bool valid; uint32_t globalTarget, surfTarget[2]; uint64_t startUs, surfReadyUs, globalReadyUs; uint16_t flags; uint32_t fenceWaitUs; };
    struct Taken { const OriginalLegacySwapRequest *request; uint64_t seq; };
    struct FakeMl { bool active = false; } *ml = nullptr;
    const OriginalLegacySwapRequest *fenceFor = nullptr, *gpuRequest = nullptr, *gpuBypassRequest = nullptr, *latchRequest = nullptr, *validated[8] = {};
    uint64_t fenceForGen = 0, legacyMetaEpoch = 0;
    bool gpuBypassNext = false, panelPowerOff = false, standbyRequested = false, displayAwakeConfirmed = false;
    bool backendStartDeferred = false;
    uint64_t validatedRetrySince[8] = {};
    uint8_t validatedFlags[8] = {};
    uint32_t legacyValLock = 0;
    uint64_t validatedGen[8] = {};
    uint64_t validatedConfirmedTime[8] = {};
    const OriginalLegacySwapRequest *failedRetireRequest = nullptr;
    uint8_t failedRetireRetries = 0;
    bool primarySingletonClaimed = true;
    uint64_t validatedGenOf(const OriginalLegacySwapRequest *r) const {
        for (unsigned i = 0; i < 8; ++i) if (validated[i] == r) return validatedGen[i];
        return 0ull;
    }
    uint64_t reslotSince(const OriginalLegacySwapRequest *, uint64_t = 0) { return 0; }
    bool isBlankIntentAuthorized() const { return true; }
    bool notifyStandbyLocked(bool off, uint64_t = 0ull) { sheng_display_standby_notify(off); return true; }
    const IOMemoryDescriptor *fenceMemory = nullptr;
    uint64_t fencePhysical = 0, fenceMidPhysical = 0, fenceLastPhysical = 0, fenceMapGen = 0, fenceBackendGen = 0;
    bool fenceUbwcActive = false, fenceUsedBackend = false, fenceCapturedBothRings = false;
    uint64_t validatedAt[8] = {}, validatedAtMach[8] = {}, traceRequestIds[8] = {};
    uint32_t fenceTarget = 0, fenceTarget1 = 0, lastFenceWaitUs = 0;
    uint64_t fenceSince = 0, vsyncPllAnchor = 0, measuredPeriod = 0, lastConfirmedLatchAbs = 0, pendingSwapTime = 0, gpuSubmitWakeCycle = 0;
    int pendingSlot = -1;
    bool fenceCaptured = false, fenceSlow = false, traceGpuComplete = false, gpuRetired = false, transferred = false;
    bool directOn = true, gopSurfaceFence = false, gopFenceIrq = false, e1HaveSurf = false, fenceWatchArmed = false;
    bool phase1 = false, latchCoarseWake = false, timedKickDeferred = false, hasBackendLayout = false, backendActive = false, bootPreFilledBlack = false;
    uint64_t backendStartedGen = 0;
    uint32_t e1SurfTarget[2] = {0, 0}, e1SurfEpoch = 0;
    uint64_t e1StartUs = 0, e1SurfReadyUs = 0, e1GlobalReadyUs = 0;
    uint16_t e1Flags = 0;
    E1Snapshot pendingE1 = {};
    Taken takenSwaps[8] = {};
    native_timed_present::PeriodEstimator periodEst = {};
    native_display::ScanReturn scanReturn;
    native_display::SnapshotPin snapshotPin;
    Timer timer;
    Timer *fenceTimer = &timer, *latchTimer = &timer;
    void *fenceWakeSource = nullptr;
    unsigned waits = 0, passed = 0;
    void disarmFenceWatch() { fenceWatchArmed = false; }
    void clearStaged() {}
    uint64_t suspendedPollArmed = 0;
    uint64_t latchTimerDeadlineAbs = 0;
    void clearSleepParkDeadline() {}
    void resetMultiLayerOnCancel() {}
    bool postWakeReplaceRequired = false;
    void rearmDeferredOrRecoveryLocked(bool) {}
    void cancelBackendCommit() {}
    void publishProtectedScanoutState(bool = false) const {}
    uint64_t traceId(const OriginalLegacySwapRequest *) { return 1; }
    void stat(unsigned) {}
    void note(unsigned event, int, const OriginalLegacySwapRequest *) { if (event == 2) ++waits; if (event == 3) ++passed; }
#include "methods.inc"
};

static void query(bool known, uint32_t submitted = 0, uint32_t retired = 0, uint32_t reason = 2) {
    queryKnown = known; querySubmitted = submitted; queryRetired = retired; queryReason = reason;
}

int main() {
    OriginalLegacySwapRequest a, b;
    Display d;
    // Known pending target, then a busy query.
    query(true, 89, 88);
    assert(!d.gpuWrote(&a) && d.fenceTarget == 89 && d.timer.delay == 200);
    query(false, 0, 0, 1);
    assert(!d.gpuWrote(&a) && !d.traceGpuComplete && lastReason == 4);
    assert(d.fenceFor == &a && d.fenceTarget == 89 && d.waits == 1);
    query(true, 99, 88); assert(!d.gpuWrote(&a) && d.fenceTarget == 89);
    query(true, 99, 89); assert(d.gpuWrote(&a) && d.traceGpuComplete && d.passed == 1);

    // Dual-ring consumer (native_adreno_both_rings_fences): waits until BOTH ring 0 and ring 1 retire.
    queryBoth = bothRingsFn;
    bothKnown = true; qR0Sub = 10; qR0Hw = 9; qR1Sub = 20; qR1Hw = 19;
    assert(!d.gpuWrote(&b) && d.fenceTarget == 10 && d.fenceTarget1 == 20);
    qR0Hw = 10; qR1Hw = 19; // ring 0 done, ring 1 still pending -> not ready!
    assert(!d.gpuWrote(&b));
    qR0Hw = 10; qR1Hw = 20; // both rings done -> ready!
    assert(d.gpuWrote(&b) && d.traceGpuComplete);
    queryBoth = nullptr;

    // Cancellation clears both fence targets and resets pending state.
    query(true, 150, 149); assert(!d.gpuWrote(&b) && d.fenceTarget == 150);
    d.validated[0] = &b; d.gpuRequest = &b; d.transferred = true; d.gpuRetired = true;
    assert(d.cancelSwapsAfterTimeout() && !d.timer.delay && !d.fenceFor && !d.fenceCaptured && !d.fenceTarget1);
    assert(!d.validated[0] && !d.gpuRequest && !d.transferred && !d.gpuRetired && !d.traceGpuComplete);

    // Legacy & CPU-only fallback.
    queryDetail = nullptr;
    query(true, 170, 169); assert(!d.gpuWrote(&a));
    query(true, 171, 170); assert(d.gpuWrote(&a));
    queryLegacy = nullptr; assert(d.gpuWrote(&b) && !d.traceGpuComplete && lastReason == 0);
    // B2 + M3: Backing-keyed producer fence invalidation (pending linear -> UBWC companion switch on same request)
    {
        struct FenceTimeline { uint32_t linSub = 10, linRet = 5, ubwcSub = 20, ubwcRet = 12; } tl;
        auto qf = [](void *ctx, const native_dpu::SurfaceKey *keys, uint32_t count, uint32_t *sub, uint32_t *ret, uint32_t *st) -> bool {
            assert(count == 1 && keys);
            auto *t = static_cast<FenceTimeline *>(ctx);
            if (keys[0].first == 0x2000ull) { *sub = t->ubwcSub; *ret = t->ubwcRet; }
            else { *sub = t->linSub; *ret = t->linRet; }
            *st = 0;
            return true;
        };
        NativeDpuBackendOps ops = {};
        ops.abiVersion = native_dpu::kBackendAbiVersion;
        ops.structSize = sizeof(ops);
        ops.context = &tl;
        ops.querySurfaceFences = qf;
        __atomic_store_n(&gDpuBackendOps, &ops, __ATOMIC_RELEASE);
        d.backendActive = true; d.backendStartedGen = gBackendGen;
        IOMemoryDescriptor mLin, mUbwc;
        Display::DirectSlot sLin = {nullptr, &mLin, 0x1000u, 1, 0x1000ull, 0x1000ull, 0x1000ull, 0x1000ull, {false}};
        Display::DirectSlot sUbwc = {nullptr, &mUbwc, 0x2000u, 2, 0x2000ull, 0x2000ull, 0x2000ull, 0x2000ull, {true}};
        OriginalLegacySwapRequest rUbwc;
        // 1. Linear fence initially pending (target 10, retired 5)
        assert(!d.gpuWrote(&rUbwc, &sLin) && d.fenceCaptured && d.fenceTarget == 10);
        // 2. Linear retires (10 >= 10), but slot remaps to UBWC companion whose fence is still pending (20 vs 12)
        tl.linRet = 10;
        assert(!d.gpuWrote(&rUbwc, &sUbwc));
        assert(d.fenceTarget == 20 && d.fencePhysical == 0x2000ull && d.fenceUbwcActive);
        // 3. Contended backend snapshot must NOT downgrade to absent/ready
        gBackendContended = true;
        assert(!d.gpuWrote(&rUbwc, &sUbwc));
        gBackendContended = false;
        // 4. UBWC companion fence retires -> now ready!
        tl.ubwcRet = 20;
        assert(d.gpuWrote(&rUbwc, &sUbwc) && d.traceGpuComplete);
        __atomic_store_n(&gDpuBackendOps, nullptr, __ATOMIC_RELEASE);
        d.backendActive = false;
    }

    // R8-I4: Companion descriptor replacement with identical primary memory & physicals
    // must invalidate the cached fence wait target.
    {
        Display d;
        IOMemoryDescriptor primary, compA, compB;
        OriginalLegacySwapRequest req = {};
        Display::DirectSlot slot = {nullptr, &primary, 0x3000u, 3, 0x9000ull, 0x9000ull, 0x9000ull, 0x9000ull, {false}, &compA, 9, 1, false};
        querySurf = nullptr; queryBoth = nullptr; queryDetail = detail; queryLegacy = legacy; queryLockfree = nullptr; queryKnown = true; querySubmitted = 10; queryRetired = 9; d.fenceTimer = &d.timer;
        clockNow = 1000;
        assert(!d.gpuWrote(&req, &slot));
        assert(d.fenceMemory == &compA && d.fenceMapGen == 1 && d.fenceSince == 1000);
        clockNow = 1500;
        slot.compMemory = &compB;
        slot.mapGen = 2;
        assert(!d.gpuWrote(&req, &slot));
        assert(d.fenceMemory == &compB && d.fenceMapGen == 2 && d.fenceSince == 1500);
    }


    // R9-M2: Switching from dual-ring query to legacy single-ring query must invalidate and re-capture
    // rather than interpreting dual-ring targets as a single global target.
    {
        Display d;
        IOMemoryDescriptor mMode;
        OriginalLegacySwapRequest req = {};
        Display::DirectSlot slot = {nullptr, &mMode, 0x4000u, 4, 0xA000ull, 0xA000ull, 0xA000ull, 0xA000ull, {false}, nullptr, 4, 1, 0};
        querySurf = nullptr; queryBoth = bothRingsFn; queryDetail = detail; queryLegacy = legacy; queryLockfree = nullptr;
        bothKnown = true; qR0Sub = 100; qR0Hw = 99; qR1Sub = 200; qR1Hw = 199;
        d.fenceTimer = &d.timer;
        clockNow = 2000;
        assert(!d.gpuWrote(&req, &slot));
        assert(d.fenceCaptured && d.fenceCapturedBothRings && d.fenceTarget == 100 && d.fenceTarget1 == 200);
        // Dual-ring temporarily fails; legacy query succeeds with lower global sequence (50/49):
        bothKnown = false;
        queryKnown = true; querySubmitted = 50; queryRetired = 49;
        clockNow = 2200;
        assert(!d.gpuWrote(&req, &slot));
        assert(d.fenceCaptured && !d.fenceCapturedBothRings && d.fenceTarget == 50 && d.fenceTarget1 == 0);
        queryRetired = 50;
        assert(d.gpuWrote(&req, &slot));
    }

    // R12-B4: Production resolveCpuSourceSignature + gpuWrote(cpuSource) tests:
    // 3-page descriptor -> page[0], page[1] (offset 4096, NOT 6144), page[2]; 1-page -> all equal;
    // companion-backed slot does not leak companion IOVA/mapGen; failed prepare() defers on backend-only config.
    {
        static native_dpu::SurfaceKey lastKey = {};
        static unsigned bCalls = 0;
        static uint32_t bSub = 10, bRet = 9;
        NativeDpuBackendOps ops = {};
        ops.abiVersion = native_dpu::kBackendAbiVersion;
        ops.structSize = sizeof(ops);
        ops.querySurfaceFences = [](void *, const native_dpu::SurfaceKey *keys, uint32_t count,
                                    uint32_t *sub, uint32_t *ret, uint32_t *st) -> bool {
            ++bCalls;
            if (count && keys) lastKey = keys[0];
            *sub = bSub; *ret = bRet; *st = 0;
            return true;
        };
        gDpuBackendOps = &ops;
        d.backendActive = true; d.backendStartedGen = gBackendGen;
        querySurf = nullptr; queryBoth = nullptr; queryDetail = nullptr; queryLegacy = nullptr;

        IOMemoryDescriptor threePage; threePage.len = 3 * 4096; threePage.physBase = 0x80000000ull;
        IOMemoryDescriptor compMem; compMem.len = 4 * 4096; compMem.physBase = 0x90000000ull;
        Display::DirectSlot compSlot = {};
        compSlot.memory = &threePage; compSlot.compMemory = &compMem;
        compSlot.physical = 0x90000000ull; compSlot.iova = 0x22000000u; compSlot.mapGen = 77;
        OriginalLegacySwapRequest r3;
        bCalls = 0; lastKey = {}; bSub = 10; bRet = 9;
        assert(!d.gpuWrote(&r3, &compSlot, nullptr, &threePage));
        assert(bCalls == 1);
        assert(lastKey.first == 0x80000000ull);
        assert(lastKey.middle == 0x80001000ull);  // page[3/2] = page[1] (offset 4096, page-aligned!)
        assert(lastKey.last == 0x80002000ull);
        assert(lastKey.pages == 3u);
        assert(lastKey.iova == 0u && lastKey.mappingSerial == 0ull); // companion IOVA/mapGen NOT leaked!
        bRet = 10;
        assert(d.gpuWrote(&r3, &compSlot, nullptr, &threePage));

        // 1-page descriptor: first == mid == last == physBase
        IOMemoryDescriptor onePage; onePage.len = 4096; onePage.physBase = 0x81000000ull;
        OriginalLegacySwapRequest r1p;
        bSub = 20; bRet = 20; lastKey = {};
        assert(d.gpuWrote(&r1p, nullptr, nullptr, &onePage));
        assert(lastKey.first == 0x81000000ull && lastKey.middle == 0x81000000ull &&
               lastKey.last == 0x81000000ull && lastKey.pages == 1u && lastKey.mappingSerial == 0ull);

        // Matching linear slot supplies its own IOVA & mapGen
        Display::DirectSlot linSlot = {};
        linSlot.memory = &threePage; linSlot.compMemory = nullptr;
        linSlot.physical = 0x80000000ull; linSlot.iova = 0x33000000u; linSlot.mapGen = 88;
        OriginalLegacySwapRequest rLin;
        bSub = 30; bRet = 30; lastKey = {};
        assert(d.gpuWrote(&rLin, &linSlot, nullptr, &threePage));
        assert(lastKey.iova == 0x33000000u && lastKey.mappingSerial == 88ull);

        // Native 3048 x 2032 RGhA is larger than the direct-slot page array.
        IOMemoryDescriptor full;
        full.len = 3048ull * 2032 * 8;
        full.physBase = 0x100000000ull;
        const uint32_t pages = uint32_t((full.len + 4095) / 4096);
        assert(pages > 8192);
        bCalls = 0; bSub = 31; bRet = 30;
        assert(!d.gpuWrote(&rLin, nullptr, nullptr, &full));
        assert(bCalls == 1 && lastKey.pages == pages && lastKey.first == full.physBase);
        assert(lastKey.middle == full.physBase + (pages / 2) * 4096ull);
        assert(lastKey.last == full.physBase + (pages - 1) * 4096ull);
        bRet = 31;
        assert(d.gpuWrote(&rLin, nullptr, nullptr, &full) && !full.prepared);

        // Failed prepare() on backend-only config MUST defer (never take CPU-only shortcut!)
        IOMemoryDescriptor badMem; badMem.len = 4096; badMem.failPrepare = true;
        OriginalLegacySwapRequest rBad;
        bCalls = 0;
        assert(!d.gpuWrote(&rBad, nullptr, nullptr, &badMem));
        assert(bCalls == 0);
        gDpuBackendOps = nullptr;
    }
    std::puts("PASS: actual display methods (single-ring, dual-ring both_rings_fences, B2/M3 backing-keyed UBWC fence, R12-B4 CPU-source signature, cancellation, CPU-only fallback)");
}
'''

with tempfile.TemporaryDirectory(prefix='gop-fence-wait-') as directory:
    root = Path(directory)
    (root / 'methods.inc').write_text('\n'.join(methods))
    (root / 'test.cpp').write_text(harness)
    subprocess.run([os.environ.get('CXX', 'c++'), '-std=c++17', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                    '-I', str(source.parent),
                    str(root / 'test.cpp'), '-o', str(root / 'test')], check=True)
    subprocess.run([str(root / 'test')], check=True)
