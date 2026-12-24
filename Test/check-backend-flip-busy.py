#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Run NativeLegacyDisplay's actual flip(), deferred-retry, flipStagedNow(), directToBoot() and latchTick() entry
against a simulated DPU9 backend that refuses present() while an earlier commit is still unlatched."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile

repo = Path(sys.argv[1]).resolve().parent if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]
source = Path(sys.argv[1]) if len(sys.argv) > 1 else repo / 'NativeLegacyDisplay.cpp'
text = source.read_text()

def extract(start_marker, end_marker):
    s = text.index(start_marker)
    e = text.index(end_marker, s)
    return text[s:e]

flip_and_defer = extract('    // Returns false only when an active backend', '    static bool validUbwcCoverage(')
wait_awake = extract('    bool waitDisplayAwake() const {', '    void flipStagedNow() {')
staged = extract('    void flipStagedNow() {', '    void advanceStagedFence() {')
latch_entry = extract('    void latchTick() {', '        const uint64_t latchNow=mach_absolute_time();') + '        ++latchCompletions;' + chr(10) + '    }' + chr(10)
boot = extract('    void directToBoot() {', '    bool vsyncWanted() const {')
for body in (flip_and_defer, staged, boot):
    body = body.replace('__asm__ volatile("dsb sy" ::: "memory");', '')

harness = r'''
#include "NativeDpuBackend.h"
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>

struct OriginalLegacySwapRequest { int id; };
static uint64_t gNow = 1000000;
static uint64_t mach_absolute_time() { return gNow; }
static void absolutetime_to_nanoseconds(uint64_t t, uint64_t *ns) { *ns = t; }   // 1 tick == 1 ns in this harness
static bool gAwake = true;
extern "C" bool sheng_display_standby_wait_awake(void) { return gAwake; }
extern "C" void sheng_dpu_vblank_arm(bool) {}
static void native_legacy_swap_stage(unsigned) {}
static uint64_t native_legacy_direct[16] = {};
static uint64_t nowUs() { return gNow / 1000; }
static unsigned gPhase1Writes = 0;
struct Phase1Write { Phase1Write() { ++gPhase1Writes; } };
static uint64_t obsGet(unsigned) { return 0; }
static void obsInc(unsigned) {}
static void obsSet(unsigned, uint64_t) {}
static const NativeDpuBackendOps *gDpuBackendOps = nullptr;
static inline void countFormat(unsigned) {}

// Simulated DPU9 backend: present() succeeds only when the previous commit has latched and the layout is supported.
struct Backend {
    bool supported = true, unlatched = false, started = true;
    unsigned canCalls = 0, presentCalls = 0, refusedBusy = 0;
};
static Backend gB;
static bool bkCan(void *, const native_dpu::LayerDesc *, uint32_t) { ++gB.canCalls; return gB.started && gB.supported; }
static bool bkPresent(void *, const native_dpu::LayerDesc *, uint32_t, bool, uint64_t *) {
    ++gB.presentCalls;
    if (!gB.started) return false;
    if (gB.unlatched) { ++gB.refusedBusy; return false; }
    if (!gB.supported) return false;
    gB.unlatched = true;   // the new commit is itself unlatched until the next vblank
    return true;
}

struct Timer { unsigned arms = 0; void cancelTimeout() {} void setTimeoutUS(unsigned) { ++arms; } };

struct Display {
    struct DirectSlot {
        uint32_t iova = 0;
        uint32_t pages = 0;
        uint64_t physical = 0, midPhysical = 0, lastPhysical = 0;
        native_dpu::UbwcInfo ubwc = {};
    };
    static constexpr uint32_t kVig[2] = {0x4000, 0x6000}, kCtlFlush = 0x15018, kBootIova = 0xb8000000U, kBootStride = 0x2fa0;
    static constexpr unsigned kDirectSlots = 4;
    uint32_t regs[0x20000 / 4] = {};
    volatile uint32_t *mdp = regs;
    DirectSlot directSlots[kDirectSlots];
    Timer timer;
    Timer *latchTimer = &timer;
    native_dpu::FetchLayout lastBackendLayout = {};
    bool hasBackendLayout = false;
    bool backendActive = false;
    bool directOn = true, directBoot = false, latchCoarseWake = false, phase1 = false, gopHwVblank = false;
    bool gopDirectPipeline = false, transferred = false, shadowValid = true, stagedReady = false;
    uint64_t lastConfirmedLatchUs = 0, vsyncPllAnchor = 0, stagedContentHash = 0, stagedFenceWaitUs = 0;
    uint32_t stagedObs5FrameId = 0, shownStride = 0, stagedStride = 0;
    uint8_t stagedDigestFlags = 0, pendingDigestFlags = 0;
    uint64_t pendingContentHash = 0, pendingFlipSubmitUs = 0, pendingFenceWaitUs = 0, obsValidatedUs = 0;
    uint32_t pendingObs5FrameId = 0;
    const OriginalLegacySwapRequest *validated[8] = {};
    uint64_t validatedAt[8] = {};
    int stagedE1 = 0, pendingE1 = 0;
    int shownSlot = 0, pendingSlot = -1, stagedSlot = -1;
    const OriginalLegacySwapRequest *latchRequest = nullptr, *stagedRequest = nullptr, *head = nullptr;
    uint64_t latchStart = 0;
    unsigned latchCompletions = 0, finishCalls = 0, kickCalls = 0, untakeCalls = 0, stageNextCalls = 0;

    void getDisplayDimensions(uint32_t *w, uint32_t *h) { *w = 100; *h = 50; }
    const OriginalLegacySwapRequest *pendingSwapRequest() { return head; }
    void untake(const OriginalLegacySwapRequest *) { ++untakeCalls; }
    void clearStaged() { stagedRequest = nullptr; stagedSlot = -1; stagedReady = false; }
    void finishTransfer(const OriginalLegacySwapRequest *, bool = false, uint64_t = 0) { ++finishCalls; transferred = false; }
    void kickSwapQueue() { ++kickCalls; }
    void armLatchTimer(bool) { ++timer.arms; }
    void stat(unsigned) {}
    void note(unsigned, int, const OriginalLegacySwapRequest *) {}
    void noteFlipDelay(const OriginalLegacySwapRequest *) {}
    void tryStageNext() { ++stageNextCalls; }

    unsigned linearFlushes() const { return linearWrites; }
    unsigned linearWrites = 0;
    void recordLinear() {}

''' + flip_and_defer.replace('for(uint32_t vig:kVig){mdp[(vig+0x14)/4]=iova;', '++linearWrites;for(uint32_t vig:kVig){mdp[(vig+0x14)/4]=iova;') + wait_awake + staged + latch_entry + boot + r'''
};

static NativeDpuBackendOps gOps = {};

static void resetRegs(Display &d) { std::memset(d.regs, 0, sizeof(d.regs)); d.linearWrites = 0; }
static bool linearTouched(const Display &d) {
    return d.linearWrites != 0 || d.regs[Display::kCtlFlush / 4] == 0x3;
}

int main() {
    gOps.abiVersion = native_dpu::kBackendAbiVersion;
    gOps.structSize = sizeof(NativeDpuBackendOps);
    gOps.canScanout = bkCan;
    gOps.present = bkPresent;
    gDpuBackendOps = &gOps;
    OriginalLegacySwapRequest a{1}, b{2};

    // 1. Backend accepts: no linear write.
    {
        Display d; d.backendActive = true; gB = {};
        d.directSlots[1].iova = 0x14000000;
        assert(d.flip(0x14000000, 400, &d.directSlots[1]));
        assert(gB.presentCalls == 1 && !linearTouched(d) && d.hasBackendLayout);
    }
    // 2. Review scenario: restart with an unlatched stop, linear flip refused by the backend -> deferred, never linear.
    {
        Display d; d.backendActive = true; gB = {}; gB.unlatched = true;
        d.directSlots[1].iova = 0x14000000;
        resetRegs(d);
        assert(!d.flip(0x14000000, 400, &d.directSlots[1]));
        assert(gB.refusedBusy == 1 && !linearTouched(d));
        assert(d.regs[(0x4000 + 0x14) / 4] == 0 && d.regs[Display::kCtlFlush / 4] == 0);
    }
    // 3. kick/staged path: busy backend -> frame held, retried from latchTick, submitted once the backend latches.
    {
        Display d; d.backendActive = true; gB = {}; gB.unlatched = true;
        d.directSlots[1].iova = 0x14000000;
        d.stagedRequest = &a; d.stagedSlot = 1; d.stagedStride = 400; d.stagedReady = true; d.head = &a;
        resetRegs(d);
        d.flipStagedNow();
        assert(d.backendFlipDeferred && d.backendFlipRequest == &a && d.transferred && !d.latchRequest);
        assert(!linearTouched(d));
        for (int i = 0; i < 5; ++i) { gNow += 500000; d.latchTick(); }
        assert(d.backendFlipDeferred && !d.latchRequest && !linearTouched(d) && d.latchCompletions == 0);
        gB.unlatched = false;   // hardware latched the earlier stop/present
        gNow += 500000; d.latchTick();
        assert(!d.backendFlipDeferred && d.latchRequest == &a && d.pendingSlot == 1 && !d.directBoot);
        assert(!linearTouched(d) && native_legacy_direct[0] == 1);
        // Normal latch completion resumes afterwards.
        d.latchTick();
        assert(d.latchCompletions == 1);
    }
    // 4. Busy beyond the 50 ms budget: safe failure, frame finished, still no linear write.
    {
        Display d; d.backendActive = true; gB = {}; gB.unlatched = true;
        d.directSlots[1].iova = 0x14000000;
        d.stagedRequest = &b; d.stagedSlot = 1; d.stagedStride = 400; d.head = &b;
        resetRegs(d);
        d.flipStagedNow();
        assert(d.backendFlipDeferred);
        gNow += 51000000; d.latchTick();
        assert(!d.backendFlipDeferred && d.finishCalls == 1 && !d.latchRequest && !linearTouched(d));
    }
    // 5. Deferred frame while the display goes to sleep: dropped without touching the backend or DPU registers.
    {
        Display d; d.backendActive = true; gB = {}; gB.unlatched = true;
        d.directSlots[1].iova = 0x14000000;
        d.stagedRequest = &a; d.stagedSlot = 1; d.stagedStride = 400; d.head = &a;
        d.flipStagedNow();
        unsigned before = gB.presentCalls;
        gAwake = false; gNow += 500000; d.latchTick(); gAwake = true;
        assert(!d.backendFlipDeferred && d.finishCalls == 1 && gB.presentCalls == before && !linearTouched(d));
    }
    // 6. Deferred frame superseded (queue head changed): dropped, queue kicked again.
    {
        Display d; d.backendActive = true; gB = {}; gB.unlatched = true;
        d.directSlots[1].iova = 0x14000000;
        d.stagedRequest = &a; d.stagedSlot = 1; d.stagedStride = 400; d.head = &a;
        d.flipStagedNow();
        d.head = &b; gNow += 500000; d.latchTick();
        assert(!d.backendFlipDeferred && d.finishCalls == 1 && d.kickCalls == 1 && !linearTouched(d));
    }
    // 7. Unsupported layout: intended legacy behavior preserved (linear VIG writes + CTL_FLUSH=0x3).
    {
        Display d; d.backendActive = true; gB = {}; gB.supported = false;
        d.directSlots[1].iova = 0x14000000;
        resetRegs(d);
        assert(d.flip(0x14000000, 400, &d.directSlots[1]));
        assert(gB.presentCalls == 0 && d.linearWrites == 1 && d.regs[Display::kCtlFlush / 4] == 0x3);
        assert(d.regs[(0x4000 + 0x14) / 4] == 0x14000000 && d.regs[(0x6000 + 0x14) / 4] == 0x14000000);
    }
    // 8. Unsupported layout while the backend is also busy still takes the legacy path (unchanged behavior).
    {
        Display d; d.backendActive = true; gB = {}; gB.supported = false; gB.unlatched = true;
        resetRegs(d);
        assert(d.flip(0x14000000, 400, &d.directSlots[1]));
        assert(d.linearWrites == 1);
    }
    // 9. No backend / backend inactive: linear path as before.
    {
        Display d; d.backendActive = false; gB = {};
        resetRegs(d);
        assert(d.flip(0x14000000, 400, &d.directSlots[1]));
        assert(d.linearWrites == 1 && gB.presentCalls == 0);
        Display e; e.backendActive = true; gDpuBackendOps = nullptr;
        resetRegs(e);
        assert(e.flip(0x14000000, 400, &e.directSlots[1]));
        assert(e.linearWrites == 1);
        gDpuBackendOps = &gOps;
    }
    // 10. directToBoot(): busy backend defers the boot flip; it completes after the backend latches, never linear.
    {
        Display d; d.backendActive = true; gB = {}; gB.unlatched = true;
        d.shownSlot = 1;
        resetRegs(d);
        d.directToBoot();
        assert(!d.directBoot && d.backendFlipDeferred && d.backendFlipBoot && !linearTouched(d) && d.shownSlot == 1);
        gNow += 500000; d.latchTick();
        assert(d.backendFlipDeferred && !d.directBoot && !linearTouched(d));
        gB.unlatched = false; gNow += 500000; d.latchTick();
        assert(!d.backendFlipDeferred && d.directBoot && d.shownSlot == -1 && !linearTouched(d) && native_legacy_direct[8] == 1);
    }
    // 11. directToBoot() with unsupported layout keeps the linear fallback.
    {
        Display d; d.backendActive = true; gB = {}; gB.supported = false;
        resetRegs(d);
        d.directToBoot();
        assert(d.directBoot && d.linearWrites == 1 && !d.backendFlipDeferred);
    }
    // 12. UBWC frame refused as unsupported layout is still never scanned out linearly.
    {
        Display d; d.backendActive = true; gB = {}; gB.supported = false;
        d.directSlots[2].iova = 0x15000000;
        d.directSlots[2].ubwc = {true, 4096, 512, 64, 1u << 20};
        resetRegs(d);
        assert(d.flip(0x15000000, 400, &d.directSlots[2]));
        assert(!linearTouched(d));
    }
    std::puts("PASS check-backend-flip-busy: busy backend refusals are deferred/retried and never fall back to linear VIG/CTL_FLUSH writes");
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix='gop-backend-flip-busy-') as directory:
    root = Path(directory)
    (root / 'test.cpp').write_text(harness)
    subprocess.run([os.environ.get('CXX', 'c++'), '-std=c++17', '-O1', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                    '-I', str(repo), str(root / 'test.cpp'), '-o', str(root / 'test')], check=True)
    subprocess.run([str(root / 'test')], check=True)
    subprocess.run([os.environ.get('CXX', 'c++'), '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=thread', '-I', str(repo), str(root / 'test.cpp'), '-o', str(root / 'test_tsan')], check=True)
    subprocess.run([str(root / 'test_tsan')], check=True)
