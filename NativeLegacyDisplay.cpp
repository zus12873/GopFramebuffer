#define NATIVE_GPU_TRACE_OPTIONAL
#include "NativeGpuTrace.h"
#include "NativeLegacyRequest.h"
// SPDX-License-Identifier: BSD-2-Clause-Patent
// Reuse the unchanged original generic framebuffer implementation. Unknown
// backend leaves stop; this class is not yet a published system display.
#include "OriginalLegacyFramebufferABI.h"
#include "NativeGOPWire.h"
#include "NativeHalfCodes.h"
#include "NativeLatchSchedule.h"
#include "NativeScanReturn.h"
#include "NativeSnapshotPin.h"
#include "NativeTimedPresent.h"
#include "NativeDpuBackend.h"
#include <IOKit/IOLib.h>
#include <IOKit/IOLocks.h>
#include <IOKit/IOMemoryDescriptor.h>
#include <IOKit/IOWorkLoop.h>
#include <IOKit/IOUserClient.h>
#include <IOKit/IOTimerEventSource.h>
#include <IOKit/IOInterruptEventSource.h>
#include <IOKit/IODeviceMemory.h>
#include <kern/clock.h>
#include <kern/thread.h>
#include <kern/thread_call.h>
#include <IOKit/pwr_mgt/IOPM.h>
#include <IOKit/pwr_mgt/IOPMpowerState.h>
#include <libkern/c++/OSData.h>
#include <libkern/c++/OSDictionary.h>
#include <libkern/c++/OSNumber.h>
#include <libkern/c++/OSString.h>
#include <pexpert/pexpert.h>
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
#include <IOKit/IODeviceTreeSupport.h>
#include <libkern/OSKextLib.h>
#endif
extern "C" __attribute__((noreturn)) void native_legacy_backend_guard(unsigned,void *,void *);
extern "C" IOService *native_legacy_display_allocate(void);
extern "C" bool native_legacy_gop_mapping_observed(IOService *,IOMemoryMap *,uint32_t,uint32_t);
extern "C" void native_legacy_registration_observed(IOService *);
extern "C" void native_legacy_swap_stage(unsigned);
extern "C" void native_legacy_client_enter(task_t,uint32_t);
extern "C" void native_legacy_client_observed(IOReturn,IOUserClient *);
extern "C" void native_legacy_pm_observed(unsigned,IOReturn,unsigned long);
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
extern "C" void vc_progress_set(boolean_t enable,uint32_t vc_delay);   // osfmk/console/video_console.h
#endif
extern "C" IOMemoryDescriptor *native_legacy_surface_descriptor(OSObject *);
extern "C" uint64_t native_legacy_surface_width(OSObject *),native_legacy_surface_height(OSObject *);
extern "C" uint64_t native_legacy_surface_stride(OSObject *),native_legacy_surface_allocation(OSObject *);
extern "C" uint32_t native_legacy_surface_format(OSObject *),native_legacy_surface_planes(OSObject *);
extern "C" void native_legacy_frame_observed(unsigned kind,uint64_t count,uint64_t minx,uint64_t miny,uint64_t maxx,uint64_t maxy);
extern "C" void native_legacy_frame_colors_observed(const uint32_t *colors,const uint64_t *counts,uint64_t other);
extern "C" void native_legacy_swap_validation_observed(bool,unsigned,const void *,const void *);
// The surface of a rejected swap, as the validator read it: width, height, format, planes, stride, allocation, descriptor length.
extern "C" void native_legacy_surface_rejected(uint64_t,uint64_t,uint32_t,uint32_t,uint64_t,uint64_t,uint64_t);
extern "C" bool native_legacy_prepare_scanout(void);
extern "C" void native_legacy_transfer_observed(IOReturn,const void *,uint64_t);
extern "C" void native_legacy_copy_timing_observed(uint64_t ticks,uint64_t bytes);
extern "C" void native_legacy_retirement_observed(IOService *);
// GPU hand-off (boot-arg fb-gpu=1): the frame is offered to the privileged GPU client instead of being copied; the swap retires when the
// client reports the GPU copy done (native_legacy_gpu_complete). A refused offer or a failed copy uses the CPU copy below and is counted.
// format: NGP_BGRX8888, or for a half-float surface NGP_RGBA16F_LINEAR / NGP_RGBA16F_ENCODED (the client converts it on the GPU).
extern "C" bool native_legacy_gpu_offer(void *display,IOMemoryDescriptor *,uint64_t stride,uint32_t width,uint32_t height,uint32_t format);
extern "C" bool native_gop_gpu_withdraw(IOService *presenter,void *display);
// Optional board GPU DCVS demand hint when a direct-scanout swap enters a producer fence wait.
extern "C" void sheng_gpu_note_display_wait(void) __attribute__((weak_import));
// Optional board hardware DPU VBlank IRQ hooks.
extern "C" int sheng_dpu_vblank_register(void (*cb)(void *), void *ctx) __attribute__((weak_import));
extern "C" void sheng_dpu_vblank_arm(bool enable) __attribute__((weak_import));
extern "C" uint64_t sheng_dpu_vblank_last_abs(void) __attribute__((weak_import));
// The compositor's swapped surfaces, for a display that fetches them itself: [0] distinct surfaces seen, [1] swaps checked; for the first four, at
// [2 + 3 * k]: allocation bytes, physical segments, largest segment (KiB). The pages are wired for the count and released.
extern "C" {volatile uint32_t native_legacy_surfaces[14];}
// Direct scanout (dpu-scanout=2): the display's two pipes fetch the compositor's surface through the display bank's window
// (NativeUfs native_ufs_dpu_map). [0] flips, [1] surfaces mapped, [2] map failures, [3] latches that took over 50 ms, [4] longest latch (us),
// [5] latch total (us, for the mean), [6] surfaces let go, [7] swaps that fell back to the copy, [8] flips back to the boot memory,
// [9] swaps held back until the GPU had written the frame (the compositor submits the swap when the command buffer is scheduled), [10] total
// and [11] longest wait (us), [12] waits that reached 250 ms, [13] waits of 8 ms or more (longer than a refresh at 120 Hz: the frame missed a flip).
extern "C" {volatile uint32_t native_legacy_direct[14]; volatile uint64_t native_legacy_last_display_wait;}
// Direct scanout v3 (40 u64, backward-compatible prefix [0..34] with v2):
// [0]=3; [19..25] active confirmed intervals in units of period; [26..30] 5 paths;
// [31] first confirmations; [32] rate changes; [33] invalid clock intervals;
// [34] unavailable validation times; [35] distinct_content_latches; [36] content_gen;
// [37] last_confirmed_latch_us; [38] duplicate_content_latches; [39] latch_ring_dropped.
static uint64_t native_legacy_phase1_obs[40];
static uint64_t phase1Sequence;
struct Phase1Write {
    Phase1Write(){__atomic_fetch_add(&phase1Sequence,1,__ATOMIC_ACQ_REL);}
    ~Phase1Write(){__atomic_fetch_add(&phase1Sequence,1,__ATOMIC_RELEASE);}
};
static void obsInc(unsigned slot,uint64_t n=1) {
    __atomic_fetch_add(&native_legacy_phase1_obs[slot],n,__ATOMIC_RELAXED);
}
static void obsSet(unsigned slot,uint64_t value) {
    __atomic_store_n(&native_legacy_phase1_obs[slot],value,__ATOMIC_RELAXED);
}
static uint64_t obsGet(unsigned slot) {
    return __atomic_load_n(&native_legacy_phase1_obs[slot],__ATOMIC_RELAXED);
}
extern "C" bool native_legacy_phase1_snapshot(uint64_t *out,unsigned count) {
    if(!out || (count!=36 && count!=40) || obsGet(0)!=3)return false;
    for(unsigned attempt=0;attempt<3;++attempt) {
        const auto seq=__atomic_load_n(&phase1Sequence,__ATOMIC_ACQUIRE);
        if(seq&1)continue;
        for(unsigned i=0;i<count;++i)out[i]=obsGet(i);
        __atomic_thread_fence(__ATOMIC_ACQUIRE);
        if(seq==__atomic_load_n(&phase1Sequence,__ATOMIC_RELAXED))return true;
    }
    return false;
}

struct Phase1DisplayHeader {
    char     magic[8];
    uint32_t version;
    uint32_t record_size;
    uint64_t total_written;
    uint32_t record_count;
    uint32_t dropped;
};
static_assert(sizeof(Phase1DisplayHeader) == 32, "P1DISP01 header must be 32B");

struct Phase1DisplayLatchRecord {
    uint64_t latch_confirm_us;
    uint64_t flip_submit_us;
    uint64_t validated_us;
    uint64_t content_hash64;
    uint32_t content_gen;
    uint32_t obs5_frame_id;
    uint32_t fence_wait_us;
    uint16_t vsync_hz;
    uint8_t  slot;
    uint8_t  flags;
};
static_assert(sizeof(Phase1DisplayLatchRecord) == 48, "P1DISP01 record must be 48B");

static constexpr uint32_t kPhase1LatchRingCap = 32768;
static IOLock *gPhase1LatchLock = nullptr;
static Phase1DisplayLatchRecord *gPhase1LatchRing = nullptr;
static uint64_t gPhase1LatchWritten = 0;

/* OPT-E1: per-swap shadow fence telemetry (P1E10001, 48 B/record, 8192 cap = 384 KiB). */
struct Phase1E1Record {
    uint64_t flip_submit_us;
    uint64_t flush_cleared_us;
    uint32_t validated_delta_us;   /* flip_submit_us - validated_us */
    uint32_t fence_start_delta_us; /* flip_submit_us - fence_start_us */
    uint32_t surf_wait_us;         /* surf_ready_us - fence_start_us */
    uint32_t global_wait_us;       /* global_ready_us - fence_start_us (UINT32_MAX if still pending at flip) */
    uint32_t global_target;
    uint32_t surf_target0;
    uint32_t surf_target1;
    uint16_t flags;                /* bit0 fallback, bit1 r0, bit2 r1, bit3 preempt, bit4 epoch_fb, bit5 global_pending_at_flip, bit6 mode_on, bit7 pending_latch_timeout */
    uint16_t slot;
};
static_assert(sizeof(Phase1E1Record) == 48, "P1E10001 record must be 48B");
static constexpr uint32_t kPhase1E1RingCap = 8192;
static Phase1E1Record *gPhase1E1Ring = nullptr;
static uint64_t gPhase1E1Written = 0;
/* [0] mode, [1] total queried, [2] matched_r0, [3] matched_r1, [4] zero_writer, [5] fallback,
 * [6] contended_swaps (global>surf), [7] contended_total_us, [8] contended_max_us,
 * [9] flipped_before_global (mode=1), [10] surf_wait_total_us, [11] global_wait_total_us,
 * [12] irq_wakes, [13] timer_fallback_wakes, [14..15] reserved. */
extern "C" { volatile uint64_t native_legacy_e1_stats[16]; }
/* M4.8 Component B (NativeScanReturn.h): [0] checks, [1] pages handed back to Core Animation, [2] overlaps (hard gate: 0). */
extern "C" { volatile uint32_t native_legacy_scan_return[3]; }
/* M4.8 Component D: 7-bin Requested_presentation lag histogram in rounded refresh periods
 * ([0..6] = {-2, -1, 0, +1, +2, +3, 4+}, [7] = unknown). */
extern "C" { volatile uint32_t native_legacy_frame_lag[8]; }
/* Wave 3 R3-1 (2-stage PLL-aware latchTimer): [0] coarse_sleeps, [1] fine_polls, [2] coarse_overshoots. */
extern "C" { volatile uint64_t native_legacy_latch_stats[3]; }

static inline uint16_t obs5Crc12(uint64_t top36) {
    uint16_t crc = 0;
    for (int bit = 35; bit >= 0; --bit) {
        const uint16_t msb = ((crc >> 11) ^ (uint16_t)((top36 >> bit) & 1u)) & 1u;
        crc = (uint16_t)(((unsigned)crc << 1) & 0xFFFu);
        if (msb) crc ^= 0x80Fu;
    }
    return crc;
}

// Decode 4-pixel BGRA8 high-nibble OBS5 stamp (16 bytes at x=0..3, y=128).
// Per pixel p=0..3: nibbles (3p+0, 3p+1, 3p+2) = (R>>4, G>>4, B>>4) = (b[4p+2]>>4, b[4p+1]>>4, b[4p+0]>>4).
static bool decodeObs5Stamp(const uint8_t px[16], uint32_t *outFrameId) {
    uint64_t val = 0;
    for (unsigned p = 0; p < 4; ++p) {
        const uint64_t r = (uint64_t)(px[4 * p + 2] >> 4);
        const uint64_t g = (uint64_t)(px[4 * p + 1] >> 4);
        const uint64_t b = (uint64_t)(px[4 * p + 0] >> 4);
        val = (val << 12) | (r << 8) | (g << 4) | b;
    }
    const uint64_t top36 = val >> 12;
    const uint16_t magic = (uint16_t)(top36 >> 24);
    const uint16_t crc = (uint16_t)(val & 0xFFFu);
    if (magic != 0xA5Cu || crc != obs5Crc12(top36)) return false;
    if (outFrameId) *outFrameId = (uint32_t)(top36 & 0xFFFFFFu);
    return true;
}

// Stratified 208 B pixel digest (4x4 grid + midline 8 pts + stamp 16 B) + optional OBS5 stamp decode.
static void sampleSurfaceDigest(IOMemoryDescriptor *memory, uint64_t stride, uint32_t width, uint32_t height,
                                uint64_t *outHash, uint32_t *outObs5FrameId, bool *outObs5Valid, bool *outReadErr) {
    *outHash = 0; *outObs5FrameId = 0; *outObs5Valid = false; *outReadErr = false;
    if (!memory || width < 4 || height < 4 || stride < (uint64_t)width * 4) { *outReadErr = true; return; }
    uint64_t hash = 14695981039346656037ULL;
    auto feed = [&](const uint8_t *buf, size_t n) {
        for (size_t i = 0; i < n; ++i) hash = (hash ^ buf[i]) * 1099511628211ULL;
    };
    uint8_t chunk[16] = {};
    const uint32_t maxX2 = width - 2;
    // 1. 4x4 grid (16 x 8 B = 128 B)
    for (uint32_t r = 0; r < 4; ++r) {
        const uint32_t y = ((2 * r + 1) * height) / 8;
        for (uint32_t c = 0; c < 4; ++c) {
            uint32_t x = ((2 * c + 1) * width) / 8;
            if (x > maxX2) x = maxX2;
            const uint64_t off = (uint64_t)y * stride + (uint64_t)x * 4;
            if (memory->readBytes(off, chunk, 8) != 8) { *outReadErr = true; return; }
            feed(chunk, 8);
        }
    }
    // 2. Midline y = h/2, 8 points (8 x 8 B = 64 B)
    const uint32_t midY = height / 2;
    for (uint32_t k = 0; k < 8; ++k) {
        uint32_t x = ((2 * k + 1) * width) / 16;
        if (x > maxX2) x = maxX2;
        const uint64_t off = (uint64_t)midY * stride + (uint64_t)x * 4;
        if (memory->readBytes(off, chunk, 8) != 8) { *outReadErr = true; return; }
        feed(chunk, 8);
    }
    // 3. Top-left stamp pixels (x = 0..3, y = 128) (16 B)
    const uint32_t stampY = height > 128 ? 128 : (height - 1);
    const uint64_t stampOff = (uint64_t)stampY * stride;
    if (memory->readBytes(stampOff, chunk, 16) != 16) { *outReadErr = true; return; }
    feed(chunk, 16);
    uint32_t fid = 0;
    bool valid = decodeObs5Stamp(chunk, &fid);
    // 4. Client-center 4-cell stamp pixels (y = height/2, x = cx + {-129, -40, +40, +129}) (16 B)
    // Eliminates spatial aliasing on bordered windows (3k_bordered) where (0..3, 128) lies on wallpaper.
    if (width >= 512) {
        const uint32_t cx = width / 2;
        const uint32_t xs[4] = { cx - 129, cx - 40, cx + 40, cx + 129 };
        uint8_t centerChunk[16] = {};
        for (unsigned k = 0; k < 4; ++k) {
            const uint64_t off = (uint64_t)midY * stride + (uint64_t)xs[k] * 4;
            if (memory->readBytes(off, centerChunk + 4 * k, 4) != 4) { *outReadErr = true; return; }
        }
        feed(centerChunk, 16);
        if (!valid && decodeObs5Stamp(centerChunk, &fid)) {
            valid = true;
        }
    }
    *outHash = hash;
    if (valid) {
        *outObs5FrameId = fid;
        *outObs5Valid = true;
    }
}

extern "C" uint32_t native_legacy_phase1_latch_snapshot(void *out, uint32_t max_bytes) {
    if (!out || max_bytes < sizeof(Phase1DisplayHeader) || !gPhase1LatchLock || !gPhase1LatchRing) return 0;
    const uint32_t maxRecs = (max_bytes - (uint32_t)sizeof(Phase1DisplayHeader)) / (uint32_t)sizeof(Phase1DisplayLatchRecord);
    Phase1DisplayLatchRecord *dst = reinterpret_cast<Phase1DisplayLatchRecord *>(static_cast<uint8_t *>(out) + sizeof(Phase1DisplayHeader));
    IOLockLock(gPhase1LatchLock);
    const uint64_t written = gPhase1LatchWritten;
    const uint32_t avail = written < kPhase1LatchRingCap ? (uint32_t)written : kPhase1LatchRingCap;
    const uint32_t count = avail < maxRecs ? avail : maxRecs;
    const uint64_t dropped = written > kPhase1LatchRingCap ? written - kPhase1LatchRingCap : 0;
    const uint64_t startIdx = written - count;
    for (uint32_t i = 0; i < count; ++i) {
        dst[i] = gPhase1LatchRing[(startIdx + i) % kPhase1LatchRingCap];
    }
    IOLockUnlock(gPhase1LatchLock);
    Phase1DisplayHeader hdr = {};
    memcpy(hdr.magic, "P1DISP01", 8);
    hdr.version = 1;
    hdr.record_size = sizeof(Phase1DisplayLatchRecord);
    hdr.total_written = written;
    hdr.record_count = count;
    hdr.dropped = dropped > 0xffffffffull ? 0xffffffffu : (uint32_t)dropped;
    memcpy(out, &hdr, sizeof(hdr));
    return (uint32_t)(sizeof(hdr) + (size_t)count * sizeof(Phase1DisplayLatchRecord));
}
extern "C" uint32_t native_legacy_phase1_e1_snapshot(void *out, uint32_t max_bytes) {
    if (!out || max_bytes < sizeof(Phase1DisplayHeader) || !gPhase1LatchLock || !gPhase1E1Ring) return 0;
    const uint32_t maxRecs = (max_bytes - (uint32_t)sizeof(Phase1DisplayHeader)) / (uint32_t)sizeof(Phase1E1Record);
    Phase1E1Record *dst = reinterpret_cast<Phase1E1Record *>(static_cast<uint8_t *>(out) + sizeof(Phase1DisplayHeader));
    IOLockLock(gPhase1LatchLock);
    const uint64_t written = gPhase1E1Written;
    const uint32_t avail = written < kPhase1E1RingCap ? (uint32_t)written : kPhase1E1RingCap;
    const uint32_t count = avail < maxRecs ? avail : maxRecs;
    const uint64_t dropped = written > kPhase1E1RingCap ? written - kPhase1E1RingCap : 0;
    const uint64_t startIdx = written - count;
    for (uint32_t i = 0; i < count; ++i) {
        dst[i] = gPhase1E1Ring[(startIdx + i) % kPhase1E1RingCap];
    }
    IOLockUnlock(gPhase1LatchLock);
    Phase1DisplayHeader hdr = {};
    memcpy(hdr.magic, "P1E10001", 8);
    hdr.version = 1;
    hdr.record_size = sizeof(Phase1E1Record);
    hdr.total_written = written;
    hdr.record_count = count;
    hdr.dropped = dropped > 0xffffffffull ? 0xffffffffu : (uint32_t)dropped;
    memcpy(out, &hdr, sizeof(hdr));
    return (uint32_t)(sizeof(hdr) + (size_t)count * sizeof(Phase1E1Record));
}
struct NativeAdrenoSurfaceFenceInfo {
    uint32_t global_submitted;
    uint32_t global_retired;
    uint32_t ring_done[2];
    uint32_t surf_target[2];
    uint32_t recovery_epoch;
    uint32_t detail_state;
    uint32_t flags;
};
extern "C" bool native_adreno_both_rings_fences(uint32_t *r0_sub,uint32_t *r0_hw,uint32_t *r1_sub,uint32_t *r1_hw) __attribute__((weak_import));
extern "C" bool native_adreno_fences(uint32_t *submitted,uint32_t *retired) __attribute__((weak_import));
extern "C" bool native_adreno_fences_detail(uint32_t *,uint32_t *,uint32_t *) __attribute__((weak_import));
extern "C" bool native_adreno_surface_fence(uint64_t first_pa,uint64_t mid_pa,uint64_t last_pa,NativeAdrenoSurfaceFenceInfo *info) __attribute__((weak_import));
extern "C" void native_adreno_register_display_wake(void (*cb)(void *ctx),void *ctx) __attribute__((weak_import));
extern "C" void native_adreno_arm_display_watch(uint32_t r0Target,uint32_t r1Target,uint32_t globalTarget,bool useSurface) __attribute__((weak_import));
extern "C" void native_adreno_disarm_display_watch(void) __attribute__((weak_import));
extern "C" bool native_adreno_ring_done_lockfree(uint32_t ring_done[2],uint32_t *recovery_epoch) __attribute__((weak_import));
extern "C" bool native_dpu_ubwc_ready(void) __attribute__((weak_import));
extern "C" void native_dpu_set_scanout_slot(unsigned slot,uint64_t physical) __attribute__((weak_import));
extern "C" void native_dpu_clear_scanout_slot_if_matches(unsigned slot,uint64_t physical) __attribute__((weak_import));
extern "C" bool native_dpu_retain_ubwc_companion(uint64_t anchor_pa,IOMemoryDescriptor **out_comp,
    uint32_t *out_total_bytes,uint32_t *out_pixel_offset,uint32_t *out_pixel_pitch,uint32_t *out_flag_pitch) __attribute__((weak_import));
extern "C" bool native_dpu_query_ubwc_surface(uint64_t anchor_pa,uint32_t *out_total_bytes,
    uint32_t *out_pixel_offset,uint32_t *out_pixel_pitch,uint32_t *out_flag_pitch) __attribute__((weak_import));
extern "C" bool native_dpu_ubwc_companion_matches(uint64_t anchor_pa,const IOMemoryDescriptor *comp_desc,bool cur_active) __attribute__((weak_import));
// Optional weak IOSurface planar & attribute bindings for YUV NV12/P010 direct scanout.
extern "C" uint64_t native_legacy_surface_plane_offset(OSObject *,uint32_t) __attribute__((weak_import));
extern "C" uint64_t native_legacy_surface_plane_stride(OSObject *,uint32_t) __attribute__((weak_import));
extern "C" uint64_t native_legacy_surface_plane_width(OSObject *,uint32_t) __attribute__((weak_import));
extern "C" uint64_t native_legacy_surface_plane_height(OSObject *,uint32_t) __attribute__((weak_import));
extern "C" uint64_t native_legacy_surface_plane_element(OSObject *,uint32_t) __attribute__((weak_import));
extern "C" uint64_t native_legacy_surface_plane_size(OSObject *,uint32_t) __attribute__((weak_import));
extern "C" OSObject *native_legacy_surface_copy_value(OSObject *,const char *,uint32_t *) __attribute__((weak_import));
// Optional weak backlight hooks for IOMFBBrightnessLevel setProperties() forwarding.
// Static arm64e.kernel linking cannot leave undefined weak_import symbols, so provide weak
// defaults returning kIOReturnUnsupported and chain fallback hooks on that result.
extern "C" __attribute__((weak)) IOReturn qcom_dsi_backlight_set_level(int32_t) { return kIOReturnUnsupported; }
extern "C" __attribute__((weak)) IOReturn sheng_backlight_set_level(int32_t) { return kIOReturnUnsupported; }
extern "C" __attribute__((weak)) IOReturn qcom_dsi_backlight_set_nits(int32_t) { return kIOReturnUnsupported; }
// Panel power/blank state exported for TouchProbe: 0 = panel on, 1 = panel off or blanked.
extern "C" {volatile uint32_t native_legacy_panel_off=0;}
static bool gPanelBlanked=false;
extern "C" void sheng_display_standby_notify(bool off) __attribute__((weak_import));
// Non-blocking platform sleep flag (ShengSleep.cpp): set while system sleep holds the display down.
extern "C" volatile uint32_t sheng_system_sleeping __attribute__((weak_import));
// Optional non-blocking standby MMIO readiness query (true only when DPU clocks are un-gated and not asleep or
// transitioning, without blocking the work loop or clearing wantOff).
extern "C" bool sheng_display_standby_mmio_ready(void) __attribute__((weak_import));
extern "C" bool sheng_display_standby_wait_awake(void) __attribute__((weak_import));
extern "C" bool sheng_display_standby_clocks_gated(void) __attribute__((weak_import));
extern "C" bool sheng_display_standby_mmio_enter(void) __attribute__((weak_import));
extern "C" void sheng_display_standby_mmio_exit(void) __attribute__((weak_import));
extern "C" uint32_t sheng_display_standby_sleep_replace_gen(void) __attribute__((weak_import));
// Sleep/wake serialized replacement telemetry (separate from native_legacy_swapstat[16] ABI):
// [0] pre-sleep replace attempts, [1] confirmed, [2] failed/refused,
// [3] post-wake replace attempts, [4] confirmed, [5] failed,
// [6] sleep-aborted blank swaps (not counted in swapstat[8]), [7] sleep-cancelled unshown swaps.
extern "C" { volatile uint64_t native_legacy_sleep_stats[8] = {}; }
// Lock-free wake-frame confirmation state (M15/M16):
// gWakeCycleState packs (wake_gen << 32) | (display_cycle << 1) with non-zero 31-bit display_cycle
// initialized independently of wake_gen so ordinary pre-first-wake blank/unblank cycles are scoped.
// gConfirmedWakeState packs (wake_gen << 32) | (display_cycle << 1) | (is_real_desktop ? 1 : 0).
static uint64_t gWakeCycleState=(1ull<<1);
static uint64_t gConfirmedWakeState=0;
static uint64_t gBlankIntentOwner=0;
static uint64_t gPrimaryStartupOwner=0;
static uint64_t gBlankIntentEpoch=0;
static bool gBlankIntentStandbyOff=false;
static bool gPhysicalStandbyOff=false;
static bool gStandbyEntryPending=false;
static uint64_t gAwakeStandbyEpoch=0;
static uint32_t gStandbyMmioOpRefs=0;
static uint32_t gPhysicalWakeInFlight=0;
static inline bool standbyHardwareBarriersActive() {
    return __atomic_load_n(&gStandbyMmioOpRefs,__ATOMIC_SEQ_CST)!=0u ||
           __atomic_load_n(&gPhysicalWakeInFlight,__ATOMIC_SEQ_CST)!=0u;
}
static uint64_t captureWakeDisplayCycle() {
    return __atomic_load_n(&gWakeCycleState,__ATOMIC_ACQUIRE);
}
static void advanceWakeDisplayCycle(bool setWakeGen,uint32_t newWakeGen) {
    uint64_t oldState=__atomic_load_n(&gWakeCycleState,__ATOMIC_ACQUIRE);
    for(;;) {
        const uint32_t curGen=uint32_t(oldState>>32);
        const uint32_t curCycle=uint32_t((oldState>>1)&0x7fffffffull);
        const uint32_t nextCycle=(curCycle>=0x7fffffffull || curCycle==0u)?1u:(curCycle+1u);
        const uint32_t nextGen=setWakeGen?newWakeGen:curGen;
        const uint64_t nextState=(uint64_t(nextGen)<<32)|(uint64_t(nextCycle)<<1);
        if(__atomic_compare_exchange_n(&gWakeCycleState,&oldState,nextState,false,__ATOMIC_ACQ_REL,__ATOMIC_ACQUIRE)) {
            return;
        }
    }
}
static void recordConfirmedWakeStateForCycle(uint64_t capturedCycle,bool isRealDesktop) {
    if(((capturedCycle>>1)&0x7fffffffull)==0ull)return;
    const uint64_t want=capturedCycle|(isRealDesktop?1ull:0ull);
    uint64_t oldConf=__atomic_load_n(&gConfirmedWakeState,__ATOMIC_ACQUIRE);
    for(;;) {
        if(__atomic_load_n(&gWakeCycleState,__ATOMIC_ACQUIRE)!=capturedCycle)return;
        if(oldConf==(capturedCycle|1ull))return;
        if(oldConf==want)return;
        if(__atomic_compare_exchange_n(&gConfirmedWakeState,&oldConf,want,false,__ATOMIC_ACQ_REL,__ATOMIC_ACQUIRE))
            return;
    }
}
static bool queryConfirmedWakeState(uint32_t wakeGen,bool requireReal=false,bool allowPrewake=false) {
    if(!wakeGen && !allowPrewake)return false;
    const uint64_t cur=__atomic_load_n(&gWakeCycleState,__ATOMIC_ACQUIRE);
    const uint64_t conf=__atomic_load_n(&gConfirmedWakeState,__ATOMIC_ACQUIRE);
    if(uint32_t(cur>>32)!=wakeGen)return false;
    if(((cur>>1)&0x7fffffffull)==0ull)return false;
    if((conf&~1ull)!=cur)return false;
    const bool needReal=requireReal || (allowPrewake && wakeGen==0u);
    return !needReal || (conf&1ull)!=0ull;
}
// The swap lifecycle: native_legacy_ring holds the newest native_legacy_ring_cap events (allocated at start: a static array of this size no longer fits the kernel's data segment), {[0] microseconds since boot (64 bit), [1] event << 56 | slot + 1 << 48 |
// swaps validated and not retired << 40 | GPU fences outstanding << 24 | the request's tag (24 bits)}. Events: 1 swap validated, 2 fence wait
// begun, 3 fence passed, 4 flipped to a slot, 5 latched, 6 retired, 7 offered to the GPU copy, 8 blank frame. native_legacy_snap is the 64
// events before the first swap whose validation to flip took over 100 ms (native_legacy_snap_count 1 once taken). native_legacy_swapstat:
// [0] swaps validated, [1] kicks, [2] kicks refused for a swap in flight (transferred), [3] refused while the display is not ready, [4] with no
// validated head, [5] direct flips refused for a latch in flight, [6] fence waits begun, [7] swaps that took the copy path, [8] blank frames,
// [9] flips, [10] latches, [11] retires, [12] validation to flip over 100 ms, [13] the longest (us), [14] their total (us), [15] most swaps
// validated and not yet retired.
extern "C" {volatile uint64_t native_legacy_center_half[2];}
// C2 type-3 telemetry: [0] supportedFrameInfo calls, [1] setNotifyTagMaskGated calls, [2] (type<<32)|mask,
// [3] collectCompletionReports accepted, [4] collect with words[0]!=0, [5] doSwapInfoNotify calls,
// [6] last non-zero doSwapInfoNotify IOReturn, [7] doSwapInfoNotify with words[0]!=0.
extern "C" {volatile uint64_t native_legacy_c2_stats[8];}
extern "C" {volatile uint64_t (*native_legacy_ring)[2]=nullptr;volatile uint32_t native_legacy_ring_cap=0;volatile uint32_t native_legacy_ring_count;volatile uint64_t native_legacy_snap[64][2];volatile uint32_t native_legacy_snap_count;volatile uint32_t native_legacy_swapstat[16];}
static volatile uint32_t *gDiagRingPub=nullptr;
// What the compositor presents and where each frame goes: swaps accepted with [0] plain 'BGRA', [1] one-plane compressed '&BGA', [2] half-float
// 'RGhA'; [3] swaps refused for the surface's format and [4] that format (the last one); frames [5] the display pipes fetch themselves (8-bit
// only), handed to the GPU client as [6] 8-bit and [7] half float, converted by the CPU as [8] 8-bit and [9] half float. A render server
// that takes the device for a virtual machine draws half float (QuartzCore's IOMFBDisplay::framebuffer_pixel_format), which the display pipes
// cannot fetch: every such frame costs one more full-screen pass.
extern "C" {volatile uint32_t native_legacy_formats[10];}
static inline void countFormat(unsigned index) {__atomic_fetch_add(&native_legacy_formats[index],1u,__ATOMIC_RELAXED);}
static inline void atomicMaxU32(volatile uint32_t *slot,uint32_t value) {
    uint32_t cur=__atomic_load_n(slot,__ATOMIC_RELAXED);
    while(value>cur && !__atomic_compare_exchange_n(slot,&cur,value,true,__ATOMIC_RELAXED,__ATOMIC_RELAXED)){}
}
extern "C" uint32_t native_ufs_dpu_map(unsigned slot,const uint64_t *pages,unsigned count) __attribute__((weak_import));
extern "C" volatile uint32_t native_ufs_dpu_state __attribute__((weak_import));
static void noteSurface(OSObject *surface,IOMemoryDescriptor *memory)
{
    static OSObject *seen[4];
    native_legacy_surfaces[1]=native_legacy_surfaces[1]+1;
    for(OSObject *known:seen)if(known==surface)return;
    const unsigned k=native_legacy_surfaces[0];
    native_legacy_surfaces[0]=k+1;
    if(k>=4)return;
    seen[k]=surface;
    if(memory->prepare()!=kIOReturnSuccess)return;
    uint32_t segments=0;uint64_t largest=0;
    for(IOByteCount offset=0,length=0;offset<memory->getLength() && segments<100000;offset+=length,++segments) {
        if(!memory->getPhysicalSegment(offset,&length,kIOMemoryMapperNone) || !length)break;
        if(length>largest)largest=length;
    }
    memory->complete();
    native_legacy_surfaces[2+3*k]=uint32_t(memory->getLength());native_legacy_surfaces[3+3*k]=segments;native_legacy_surfaces[4+3*k]=uint32_t(largest>>10);
}
extern "C" void native_legacy_gpu_fallback_observed(int status);
// Swaps retired when the GPU client took the frame (before its copy finished), and copies that then failed after such a retirement.
extern "C" {volatile uint64_t native_legacy_early_retires,native_legacy_early_failures;}
// Swaps the family gave up on after waiting 5 s for them (cancelSwapsAfterTimeout).
extern "C" {volatile uint64_t native_legacy_swap_timeouts;}
// Display refresh tick (boot-arg vsync=<Hz>, 0 or absent: off). The original family sends the compositor's vsync message (type 5)
// through native_legacy_vsync_notify, the unchanged original sender, but only a platform subclass calls it from the panel's vblank and
// that subclass is not part of this port: without it the render server never saw a vsync. The GOP scanout has no vblank interrupt, so a
// work-loop timer stands in for it while at least one client has vsync notifications enabled. Events: 0 armed, 1 sent, 2 idle (no client),
// 3 late (deadline passed, cadence restarted), 4 started, 5 refresh properties reported at that rate.
extern "C" void native_legacy_vsync_notify(void *display,uint64_t timestamp,uint64_t continuousTime,uint64_t interval);
// The panel's refresh rate in Hz for the tick and the refresh properties below (0: none, the render server's own 1/60 s). By default
// boot-arg vsync; a platform may answer otherwise (its display device's mode).
extern "C" __attribute__((weak)) unsigned native_legacy_refresh_hz(void) {
    unsigned hz=0;PE_parse_boot_argn("vsync",&hz,sizeof(hz));return hz;
}
// The unchanged original setDisplayRefreshProperties: publishes IOMFBDisplayRefresh from slot 301 (getRefreshAttributes below).
extern "C" bool native_legacy_set_refresh_properties(void *display);
extern "C" void native_legacy_vsync_observed(unsigned event,unsigned hz);
extern "C" uint64_t mach_continuous_time(void);
extern "C" void flush_dcache64(addr64_t addr,unsigned count,int phys);
// 32-bit BGRA, plain ('BGRA') or in Apple's lossless-compressed spelling ('&BGA', one plane): the GPU that renders the surface here writes plain rows
// either way (no compression is implemented), so the bytes are the same.
static inline bool nativeBgra(uint32_t format,uint32_t planes) {
    return (format==0x42475241 && !planes) || (format==0x26424741 && planes<=1);
}
// 64-bit RGBA half float ('RGhA', one plane): iPadOS 27's render server picks it for this panel's framebuffer once a Metal device renders
// (every Metal frame was refused while only BGRA was taken). The copy converts it to the scanout's BGRA (convertHalfRows below).
static inline bool nativeHalf(uint32_t format,uint32_t planes) {return format==0x52476841 && !planes;}
static inline bool nativeScanoutFormat(uint32_t format,uint32_t planes) {return nativeBgra(format,planes) || nativeHalf(format,planes);}
static inline bool nativeYuvPlaneBindingsPresent() {
#if defined(NATIVE_LEGACY_HAS_PLANAR_IOSURFACE) && NATIVE_LEGACY_HAS_PLANAR_IOSURFACE
    return &native_legacy_surface_plane_offset && &native_legacy_surface_plane_stride &&
           &native_legacy_surface_plane_width && &native_legacy_surface_plane_height &&
           &native_legacy_surface_plane_element && &native_legacy_surface_plane_size &&
           &native_legacy_surface_copy_value;
#else
    // Some ABI fixtures link strong zero-return stubs for these symbols.
    return false;
#endif
}
static inline bool nativeDirectRgbFormat(uint32_t format,uint32_t planes,bool allow10Bit,bool allowFp16) {
    return nativeBgra(format,planes) ||
           (allow10Bit && format==native_dpu::kFmtL10r && !planes) ||
           (allowFp16 && nativeHalf(format,planes));
}
// Matches caihong padSurfaceStride: single-plane '&BGA' may carry its true row stride on plane 0.
static inline uint64_t nativeSurfaceStride(OSObject *surface) {
    if(!surface)return 0u;
    if(&native_legacy_surface_plane_stride &&
       native_legacy_surface_format(surface)==0x26424741u &&
       native_legacy_surface_planes(surface)==1u) {
        const uint64_t pb=native_legacy_surface_plane_stride(surface,0u);
        if(pb)return pb;
    }
    return native_legacy_surface_stride(surface);
}
static inline uint8_t nativeReadSurfaceTransfer(OSObject *surface,uint32_t format,uint32_t halfMode) {
    if(!surface || format==native_dpu::kFmtBgra8 || format==0x26424741u)return 0u;
    uint8_t tr=(format==native_dpu::kFmtRgba16f && halfMode!=NGP_RGBA16F_ENCODED)?1u:0u;
    if(&native_legacy_surface_copy_value) {
        uint32_t seed=0u;
        if(OSObject *attr=native_legacy_surface_copy_value(surface,"TransferFunction",&seed)) {
            if(auto *s=OSDynamicCast(OSString,attr)) {
                if(s->isEqualTo("Linear"))tr=1u;
                else if(s->isEqualTo("SMPTE_ST_2084_PQ"))tr=2u;
                else if(s->isEqualTo("ITU_R_2100_HLG"))tr=3u;
                else if(s->isEqualTo("sRGB") || s->isEqualTo("ITU_R_709_2") || s->isEqualTo("ITU_R_2020"))tr=0u;
            }
            attr->release();
        }
    }
    return tr;
}
static bool nativeReadSurfaceVideo(OSObject *surface,uint32_t format,const native_dpu::Geometry &geom,native_dpu::VideoInfo &video) {
    if(!nativeYuvPlaneBindingsPresent() || !surface || native_legacy_surface_planes(surface)!=2u)return false;
    IOMemoryDescriptor *mem=native_legacy_surface_descriptor(surface);
    if(!mem || !mem->metaCast("IOMemoryDescriptor"))return false;
    const uint64_t bytes=native_legacy_surface_allocation(surface);
    if(bytes>mem->getLength() || mem->getLength()>(64ull<<20))return false;
    native_dpu::VideoPlane planes[2]={};
    for(unsigned i=0;i<2u;++i) {
        planes[i]={
            native_legacy_surface_plane_offset(surface,i),
            native_legacy_surface_plane_stride(surface,i),
            native_legacy_surface_plane_width(surface,i),
            native_legacy_surface_plane_height(surface,i),
            native_legacy_surface_plane_element(surface,i),
            native_legacy_surface_plane_size(surface,i)
        };
    }
    unsigned matrix=planes[0].height<=576u?601u:709u;
    uint32_t matrixSeed=0u,transferSeed=0u;
    if(OSObject *attr=native_legacy_surface_copy_value(surface,"YCbCrMatrix",&matrixSeed)) {
        auto *s=OSDynamicCast(OSString,attr);
        if(s && s->isEqualTo("ITU_R_601_4"))matrix=601u;
        else if(s && s->isEqualTo("ITU_R_709_2"))matrix=709u;
        else if(s && s->isEqualTo("ITU_R_2020"))matrix=2020u;
        else matrix=0u;
        attr->release();
    }
    uint8_t transfer=0u;
    if(OSObject *attr=native_legacy_surface_copy_value(surface,"TransferFunction",&transferSeed)) {
        auto *s=OSDynamicCast(OSString,attr);
        bool known=false;
        if(s) {
            if(s->isEqualTo("ITU_R_709_2") || s->isEqualTo("sRGB") || s->isEqualTo("ITU_R_2020") || s->isEqualTo("SMPTE_240M_1995")) {
                transfer=0u;known=true;
            } else if(s->isEqualTo("Linear")) {
                transfer=1u;known=true;
            } else if(s->isEqualTo("SMPTE_ST_2084_PQ")) {
                transfer=2u;known=true;
            } else if(s->isEqualTo("ITU_R_2100_HLG")) {
                transfer=3u;known=true;
            }
        }
        attr->release();
        if(!known)return false;
    }
    if(matrixSeed!=transferSeed)return false;
    if(!native_dpu::validateVideo(format,geom,planes,bytes,matrix,video))return false;
    video.transfer=transfer;
    return true;
}
// One byte per positive half bit pattern (32768); negative values and NaNs give 0, values of 1.0 and above 255.
static uint8_t *halfTable() {
    static uint8_t *table;
    if(table)return table;
    uint8_t *made=static_cast<uint8_t *>(IOMalloc(32768));
    if(!made)return nullptr;
    unsigned mode=1;PE_parse_boot_argn("fb-half",&mode,sizeof(mode));
    const uint16_t *thresholds=mode==2?native_half::kEncoded:native_half::kLinear;
    unsigned code=0;
    for(unsigned bits=0;bits<32768;++bits) {
        while(code<255 && bits>=thresholds[code])++code;
        made[bits]=(bits>=0x7c00)?(bits==0x7c00?255:0):uint8_t(code);
    }
    if(!__sync_bool_compare_and_swap(&table,(uint8_t *)nullptr,made))IOFree(made,32768);
    return table;
}
// Rows of RGBA half floats to the scanout's BGRA rows (alpha opaque). Returns false when the table cannot be made or a row runs past either end.
static bool convertHalfRows(volatile void *dst,uint64_t dstLength,uint64_t dstStride,const void *src,uint64_t srcLength,uint64_t srcStride,
                            uint32_t width,uint32_t height) {
    const uint8_t *table=halfTable();
    if(!table || dstStride<uint64_t(width)*4 || srcStride<uint64_t(width)*8 || !height ||
       dstStride*(height-1)+uint64_t(width)*4>dstLength || srcStride*(height-1)+uint64_t(width)*8>srcLength)return false;
    for(uint32_t y=0;y<height;++y) {
        const uint64_t *in=reinterpret_cast<const uint64_t *>(static_cast<const uint8_t *>(src)+srcStride*y);
        volatile uint32_t *out=reinterpret_cast<volatile uint32_t *>(static_cast<volatile uint8_t *>(dst)+dstStride*y);
        for(uint32_t x=0;x<width;++x) {
            const uint64_t p=in[x];
            const uint32_t r=uint32_t(p)&0xffff,g=uint32_t(p>>16)&0xffff,b=uint32_t(p>>32)&0xffff;
            const uint32_t rv=(r&0x8000)?0:table[r],gv=(g&0x8000)?0:table[g],bv=(b&0x8000)?0:table[b];
            out[x]=0xff000000u|(rv<<16)|(gv<<8)|bv;
        }
    }
    return true;
}
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
// macOS: the family's swap-info sender (swap_info_notify_dispatch_gated, bound by the build) and this kernel's own async result
// sender (protected in IOUserClient.h).
extern "C" void native_legacy_swap_info_dispatch(void *display,void *blob);
extern "C" IOReturn native_legacy_relbufinfo_notify_dispatch(void *display,uint32_t swapID,uint64_t time1,uint64_t time2);
IOReturn nativeSendAsyncResult(io_user_reference_t *reference,IOReturn result,io_user_reference_t *args,UInt32 count,IOOptionBits options)
    __asm("__ZN12IOUserClient28sendAsyncResult64WithOptionsEPyiS0_jj");
// macOS reads the display's modes from its timing and color elements (CoreDisplay, WindowServer): IOAVFamily's constructors, bound
// by the build (IOAVVideoTimingElement::withData, ::setColorElements, IOAVVideoColorElement::withCapabilities). The enumerations
// are passed as their integer values.
extern "C" OSObject *native_legacy_ioav_timing(const void *data,uint32_t standardType,uint32_t timingStandard);
extern "C" void native_legacy_ioav_timing_colors(OSObject *timing,OSArray *colors);
// IOMobileFramebufferLegacy::hotPlug_notify(unsigned long long) (macOS): the digital out state IOMobileFramebufferGetDigitalOutState answers.
extern "C" void native_legacy_hotplug_notify(void *display,uint64_t state);
// The request fields validateSwap reads (rectangles, layer masks, options, dimensions, surfaces), for the rejection report of the board probe.
extern "C" const unsigned native_legacy_request_layout[6]={kRequestRect0,kRequestRect1,kRequestMasks,kRequestOptions,kRequestDims,kRequestSurfaces};
extern "C" OSObject *native_legacy_ioav_color(uint32_t standardType,uint32_t depth,uint32_t encoding,uint32_t range,uint32_t eotf,
    uint32_t colorimetry,bool,const OSDictionary *,const OSDictionary *,const OSDictionary *,const OSSet *);
// IOAVElement: its ID (u64) and score (u32); the byte after the score marks an invalid score (IOAVElement::init clears the ID,
// copyProperties reads all three, hasValidScore tests the byte, 26C5035r).
static constexpr unsigned kIOAVElementID=16,kIOAVElementScore=24;
static constexpr uint64_t kDisplayColorID=100,kDisplayTimingID=1000;
#endif
static const NativeDpuBackendOps *gDpuBackendOps=nullptr;
static volatile uint64_t gDpuBackendGen=0;
static volatile uint64_t gDpuBackendSeq=0;
static constexpr unsigned kProtectedScanoutSlots=native_dpu::kMaxDirectSlots;
static constexpr unsigned kRetiringScanoutKeys=24;
static volatile uint64_t gProtectedSlotAnchor[kProtectedScanoutSlots]={};
static volatile uint64_t gProtectedSlotPhysical[kProtectedScanoutSlots]={};
static volatile uint32_t gProtectedSlotMask=0;
static volatile uint32_t gProtectedSlotLiveMask=0;
static volatile uint64_t gProtectedOwnerDisplayId=0;
static volatile uint64_t gNextDisplayId=0;
// All displays program one set of pipes. CTL has no per-commit identity,
// so only the latest accepted submission may retire the shared protection.
static uint64_t gScanoutSubmission=0;
// The boot framebuffer is shared across work loops. Never wait for a
// snapshot under a loop gate: the snapshot must reenter that gate to unpin.
static uint64_t gBootWriter=0,gBootContentOwner=0,gLastBootWriteSubmission=0;
struct BootWrite {
    uint64_t owner=0;
    BootWrite()=default;
    BootWrite(const BootWrite &)=delete;
    BootWrite &operator=(const BootWrite &)=delete;
    bool claim(uint64_t displayId) {
        uint64_t free=0;
        if(!__atomic_compare_exchange_n(&gBootWriter,&free,displayId,false,__ATOMIC_ACQUIRE,__ATOMIC_RELAXED))
            return false;
        owner=displayId;
        return true;
    }
    static void finish(uint64_t displayId) {
        __atomic_compare_exchange_n(&gBootWriter,&displayId,0ull,false,__ATOMIC_RELEASE,__ATOMIC_RELAXED);
    }
    void release() {
        if(owner)finish(owner);
        owner=0;
    }
    void handOffToGpu(){owner=0;}
    ~BootWrite(){release();}
};
static uint64_t gPendingSubmitAnchor[kProtectedScanoutSlots]={};
static uint64_t gPendingSubmitPhysical[kProtectedScanoutSlots]={};
static uint64_t gPendingSubmitDisplayId=0;
static uint32_t gPendingSubmitSlotMask=0;
// Mapping lifetime and GPU write exclusion are independent. Only the
// generation that submitted a slot may authorize in-place writes.
static uint64_t gProtectedSlotBackendGen[kProtectedScanoutSlots]={};
// At most one prepared backing can be retiring per shared mapping slot.
// The slot stays excluded from mapping until a newer hardware latch.
struct RetiringBacking {
    OSObject *surface;
    IOMemoryDescriptor *memory,*compMemory;
    bool anchorCompleted;
    uint64_t owner=0;
    uint64_t anchorPhysical=0;
    void release() {
        if(compMemory){compMemory->complete();OSSafeReleaseNULL(compMemory);}
        if(memory) {
            if(!anchorCompleted)memory->complete();
            OSSafeReleaseNULL(memory);
        }
        OSSafeReleaseNULL(surface);
    }
};
static RetiringBacking gRetiringBacking[kProtectedScanoutSlots]={};
// The SMMU window is shared by all displays. These fields are protected by
// lockRetiringKeys(), independently of the bounded physical-key table.
static uint32_t gRetiringSlotMask=0,gMappingSlotMask=0;
static uint64_t gMappedSlotOwner[kProtectedScanoutSlots]={};
// A queued request pins its mapping until that display submits or drops it.
// Hardware confirmation, even by another display, only retires live slots.
static uint64_t gQueuedSlotOwner[kProtectedScanoutSlots]={};
static uint64_t gConfirmedSubmission=0;
static bool gRetiringOverflow=false;
static uint64_t gPinnedOwner=0,gPinnedAnchor=0,gPinnedPhysical=0;
struct RetiringKeyEntry {
    uint64_t key;
    uint64_t ownerDisplayId;
    uint64_t backendGen;
    uint8_t unconfirmed;
};
static RetiringKeyEntry gRetiringKeys[kRetiringScanoutKeys]={};
static volatile uint32_t gRetiringKeyCount=0;
static volatile uint32_t gRetiringReaderContended=0;
extern "C" void native_adreno_scanout_released(void) __attribute__((weak_import));
// R11-B1 / R11-I1 / R11-I6 / R12-I4: Independent retiring-key seqlock with participating readers.
// Any reader that hits contention sets gRetiringReaderContended so unlockRetiringKeys() notifies Adreno.
static volatile uint64_t gRetiringSeq=0;
static inline uint64_t lockRetiringKeys() {
    for(unsigned tries=0;;++tries) {
        uint64_t seq=__atomic_load_n(&gRetiringSeq,__ATOMIC_ACQUIRE);
        if(!(seq&1ull) &&
           __atomic_compare_exchange_n(&gRetiringSeq,&seq,seq+1ull,true,__ATOMIC_ACQ_REL,__ATOMIC_RELAXED))
            return seq+1ull;
#ifdef KERNEL
        if(tries>=1024u)IOSleep(1);
        else if((tries&31u)==31u)IODelay(1);
#else
        if((tries&31u)==31u)std::this_thread::yield();
#endif
    }
}
static inline void unlockRetiringKeys(uint64_t oddSeq) {
    __atomic_store_n(&gRetiringSeq,oddSeq+1ull,__ATOMIC_SEQ_CST);
    if(__atomic_exchange_n(&gRetiringReaderContended,0u,__ATOMIC_SEQ_CST)!=0u && &native_adreno_scanout_released) {
        native_adreno_scanout_released();
    }
}
// All fields participate in the same sequence as the published slot masks.
// Even a reader that must retry may overlap a compaction store.
static RetiringKeyEntry retiringEntry(unsigned i) {
    auto &e=gRetiringKeys[i];
    return {__atomic_load_n(&e.key,__ATOMIC_ACQUIRE),__atomic_load_n(&e.ownerDisplayId,__ATOMIC_ACQUIRE),
            __atomic_load_n(&e.backendGen,__ATOMIC_ACQUIRE),__atomic_load_n(&e.unconfirmed,__ATOMIC_ACQUIRE)};
}
static void storeRetiringEntry(unsigned i,RetiringKeyEntry value) {
    auto &e=gRetiringKeys[i];
    __atomic_store_n(&e.key,value.key,__ATOMIC_RELEASE);
    __atomic_store_n(&e.ownerDisplayId,value.ownerDisplayId,__ATOMIC_RELEASE);
    __atomic_store_n(&e.backendGen,value.backendGen,__ATOMIC_RELEASE);
    __atomic_store_n(&e.unconfirmed,value.unconfirmed,__ATOMIC_RELEASE);
}
static void captureProtectedSlots(uint64_t oldGen) {
    uint32_t count=__atomic_load_n(&gRetiringKeyCount,__ATOMIC_RELAXED);
    const uint64_t owner=__atomic_load_n(&gProtectedOwnerDisplayId,__ATOMIC_RELAXED);
    auto add=[&](uint64_t key,uint8_t live) {
        if(!key)return;
        for(unsigned i=0;i<count;++i) {
            auto e=retiringEntry(i);
            if(e.key!=key || e.ownerDisplayId!=owner)continue;
            e.unconfirmed|=live;
            if(!e.backendGen)e.backendGen=oldGen;
            storeRetiringEntry(i,e);
            return;
        }
        if(count==kRetiringScanoutKeys) {
            __atomic_store_n(&gRetiringOverflow,true,__ATOMIC_RELEASE);
            return;
        }
        storeRetiringEntry(count++,{key,owner,oldGen,live});
    };
    const uint32_t live=__atomic_load_n(&gProtectedSlotLiveMask,__ATOMIC_RELAXED);
    gRetiringSlotMask|=live;
    for(unsigned k=0;k<kProtectedScanoutSlots;++k) {
        if(!(live&(1u<<k)))continue;
        add(__atomic_load_n(&gProtectedSlotAnchor[k],__ATOMIC_RELAXED),1u);
        add(__atomic_load_n(&gProtectedSlotPhysical[k],__ATOMIC_RELAXED),1u);
    }
    __atomic_store_n(&gRetiringKeyCount,count,__ATOMIC_RELEASE);
}
static inline void captureRetiringScanoutKeysLocked(uint64_t oldGen=0) {
    const uint64_t seq=lockRetiringKeys();
    captureProtectedSlots(oldGen);
    unlockRetiringKeys(seq);
}
static uint32_t reservedMappingSlotsLocked(uint64_t owner) {
    uint32_t mask=gRetiringSlotMask|gMappingSlotMask|__atomic_load_n(&gPendingSubmitSlotMask,__ATOMIC_RELAXED);
    for(unsigned k=0;k<kProtectedScanoutSlots;++k)
        if(gQueuedSlotOwner[k] && gQueuedSlotOwner[k]!=owner)mask|=1u<<k;
    // A successor may map before the old display has promoted its live keys.
    if(__atomic_load_n(&gProtectedOwnerDisplayId,__ATOMIC_RELAXED)!=owner)
        mask|=__atomic_load_n(&gProtectedSlotLiveMask,__ATOMIC_RELAXED);
    return mask;
}
static void publishSlotAnchor(uint64_t owner,unsigned slot,uint64_t anchor) {
    if(!anchor || !&native_dpu_set_scanout_slot)return;
    const uint64_t seq=lockRetiringKeys();
    if(!(gMappingSlotMask&(1u<<slot)) && (!gMappedSlotOwner[slot] || gMappedSlotOwner[slot]==owner))
        native_dpu_set_scanout_slot(slot,anchor);
    unlockRetiringKeys(seq);
}
// External scanout can replace an anchor independently of the internal PTE owner.
static void withdrawSlotAnchorLocked(uint64_t owner,unsigned slot,uint64_t anchor) {
    if(!anchor || gMappedSlotOwner[slot]!=owner || (gMappingSlotMask&(1u<<slot)))return;
    if(&native_dpu_clear_scanout_slot_if_matches)native_dpu_clear_scanout_slot_if_matches(slot,anchor);
    else if(&native_dpu_set_scanout_slot)native_dpu_set_scanout_slot(slot,0);
}
static void withdrawSlotAnchor(uint64_t owner,unsigned slot,uint64_t anchor) {
    const uint64_t seq=lockRetiringKeys();
    withdrawSlotAnchorLocked(owner,slot,anchor);
    unlockRetiringKeys(seq);
}
static uint32_t mapScanoutSlot(uint64_t owner,unsigned slot,const uint64_t *pages,unsigned count) {
    // Descriptor preparation can sleep. Recheck before replacing PTEs and
    // exclude submissions until the mapper finishes, without locking over I/O.
    const uint32_t bit=1u<<slot;
    const uint64_t claim=lockRetiringKeys();
    const bool available=!(reservedMappingSlotsLocked(owner)&bit);
    if(available)gMappingSlotMask|=bit;
    unlockRetiringKeys(claim);
    if(!available)return 0;

    const uint32_t iova=native_ufs_dpu_map(slot,pages,count);
    const uint64_t done=lockRetiringKeys();
    // Even a failed TLB sync can have changed the previous owner's PTEs.
    gMappedSlotOwner[slot]=owner;
    gMappingSlotMask&=~bit;
    unlockRetiringKeys(done);
    return iova;
}
// Validate all PTE owners before publishing any key. A retry may replace
// its own reservation atomically, but cannot claim another display's PTEs.
static bool reserveScanoutMask(uint64_t owner,uint32_t mask,const uint64_t *anchors,const uint64_t *physicals) {
    const uint64_t seq=lockRetiringKeys();
    const uint32_t pending=__atomic_load_n(&gPendingSubmitSlotMask,__ATOMIC_RELAXED);
    const uint32_t foreignLive=__atomic_load_n(&gProtectedOwnerDisplayId,__ATOMIC_RELAXED)==owner?0:
        __atomic_load_n(&gProtectedSlotLiveMask,__ATOMIC_RELAXED);
    bool available=mask && !(mask&~native_dpu::kMaxAllowedSlotMask) &&
        (!pending || gPendingSubmitDisplayId==owner) && !(mask&(gMappingSlotMask|gRetiringSlotMask|foreignLive));
    for(unsigned k=0;k<kProtectedScanoutSlots && available;++k) {
        if(!(mask&(1u<<k)))continue;
        if((gMappedSlotOwner[k] && gMappedSlotOwner[k]!=owner) ||
           (gQueuedSlotOwner[k] && gQueuedSlotOwner[k]!=owner))available=false;
    }
    if(available) {
        for(unsigned k=0;k<kProtectedScanoutSlots;++k) {
            if(!(mask&(1u<<k)))continue;
            __atomic_store_n(&gPendingSubmitAnchor[k],anchors[k],__ATOMIC_RELEASE);
            __atomic_store_n(&gPendingSubmitPhysical[k],physicals[k],__ATOMIC_RELEASE);
        }
        gPendingSubmitDisplayId=owner;
        __atomic_store_n(&gPendingSubmitSlotMask,mask,__ATOMIC_RELEASE);
    }
    unlockRetiringKeys(seq);
    return available;
}
static bool reserveScanout(uint64_t owner,unsigned slot,uint64_t anchor,uint64_t physical) {
    if(slot>=kProtectedScanoutSlots)return false;
    uint64_t anchors[kProtectedScanoutSlots]={},physicals[kProtectedScanoutSlots]={};
    anchors[slot]=anchor;physicals[slot]=physical;
    return reserveScanoutMask(owner,1u<<slot,anchors,physicals);
}
static bool clearScanoutReservation(uint64_t owner) {
    if(gPendingSubmitDisplayId!=owner)return false;
    gPendingSubmitDisplayId=0;
    return __atomic_exchange_n(&gPendingSubmitSlotMask,0u,__ATOMIC_RELEASE)!=0;
}
// Registry mutations serialize through retirement. Only publication makes the
// sequence odd. Readers can pin the replacement while its predecessor drains.
// Alternating slots have permanent storage, including for late readers that
// lose sequence validation. Never reset their reference counts on reuse.
struct BackendGeneration {
    uint32_t refs;
    bool closing; // protected by gLifecycleLock
};
static BackendGeneration gBackendGenerations[2]={};
static uint32_t gRegistryGate=0,gLifecycleLock=0;
static uint64_t gBackendActivationSeq=0;
static bool gBackendFenceRequired=false;
static void backendWait() {
#ifdef KERNEL
    IOSleep(1);
#else
    std::this_thread::yield();
#endif
}
struct BackendGuard {
    uint32_t &lock;
    explicit BackendGuard(uint32_t &word):lock(word) {
        while(__atomic_exchange_n(&lock,1u,__ATOMIC_ACQUIRE))backendWait();
    }
    ~BackendGuard(){__atomic_store_n(&lock,0u,__ATOMIC_RELEASE);}
    BackendGuard(const BackendGuard &)=delete;
    BackendGuard &operator=(const BackendGuard &)=delete;
};
// The provider can retain callback arguments before we see IRQ entry. Pass a
// never-reused integer as the opaque cookie, never a pointer into a display.
static uint32_t gVblankLock=0,gVblankInFlight=0;
static uint32_t gBlankIntentLock=0;
static IOLock *gStandbyNotifyLock=nullptr;
static IOLock *standbyNotifyLock() {
    IOLock *lock=__atomic_load_n(&gStandbyNotifyLock,__ATOMIC_ACQUIRE);
    if(lock)return lock;
    IOLock *fresh=IOLockAlloc();
    if(!fresh)return nullptr;
    IOLock *expected=nullptr;
    if(__atomic_compare_exchange_n(&gStandbyNotifyLock,&expected,fresh,false,__ATOMIC_ACQ_REL,__ATOMIC_ACQUIRE))
        return fresh;
    IOLockFree(fresh);
    return expected;
}
static uint64_t gNextVblankOwnerId=0,gVblankOwner=0;
static IOInterruptEventSource *gVblankSource=nullptr;
static void hwVblankCallback(void *cookie) {
    const uint64_t id=reinterpret_cast<uintptr_t>(cookie);
    if(!id)return;
    __atomic_add_fetch(&gVblankInFlight,1u,__ATOMIC_SEQ_CST);
    if(__atomic_load_n(&gVblankOwner,__ATOMIC_SEQ_CST)==id) {
        if(auto *src=__atomic_load_n(&gVblankSource,__ATOMIC_ACQUIRE))
            src->interruptOccurred(nullptr,nullptr,0);
    }
    __atomic_sub_fetch(&gVblankInFlight,1u,__ATOMIC_SEQ_CST);
}
static void revokeVblankLocked() {
    __atomic_store_n(&gVblankOwner,0ull,__ATOMIC_SEQ_CST);
    if(&sheng_dpu_vblank_arm)sheng_dpu_vblank_arm(false);
    if(&sheng_dpu_vblank_register)sheng_dpu_vblank_register(nullptr,nullptr);
    while(__atomic_load_n(&gVblankInFlight,__ATOMIC_SEQ_CST))backendWait();
    __atomic_store_n(&gVblankSource,nullptr,__ATOMIC_RELEASE);
}
static uint64_t installVblank(IOInterruptEventSource *source) {
    BackendGuard guard(gVblankLock);
    if(!&sheng_dpu_vblank_register || gNextVblankOwnerId==UINTPTR_MAX)return 0;
    if(__atomic_load_n(&gVblankOwner,__ATOMIC_ACQUIRE))revokeVblankLocked();
    const uint64_t id=++gNextVblankOwnerId;
    __atomic_store_n(&gVblankSource,source,__ATOMIC_RELEASE);
    __atomic_store_n(&gVblankOwner,id,__ATOMIC_SEQ_CST);
    if(sheng_dpu_vblank_register(hwVblankCallback,reinterpret_cast<void *>(uintptr_t(id)))==0)return id;
    revokeVblankLocked();
    return 0;
}
static void removeVblank(uint64_t id) {
    BackendGuard guard(gVblankLock);
    if(id && __atomic_load_n(&gVblankOwner,__ATOMIC_ACQUIRE)==id)revokeVblankLocked();
}
static bool armVblankFor(uint64_t id,bool enable) {
    if(!id || !&sheng_dpu_vblank_arm)return false;
    BackendGuard guard(gVblankLock);
    if(__atomic_load_n(&gVblankOwner,__ATOMIC_ACQUIRE)!=id)return false;
    sheng_dpu_vblank_arm(enable);
    return true;
}
// B-new: Generation-cookie + in-flight drain protocol for external Adreno fence wake callbacks,
// matching vblank so stop() revokes admission and drains all active callbacks BEFORE detaching
// or releasing fenceWakeSource (and never reads a mutable member twice off-gate).
static uint32_t gFenceWakeLock=0,gFenceWakeInFlight=0;
static uint64_t gNextFenceWakeOwnerId=0,gFenceWakeOwner=0;
static IOInterruptEventSource *gFenceWakeSource=nullptr;
static void hwFenceWakeCallback(void *cookie) {
    const uint64_t id=reinterpret_cast<uintptr_t>(cookie);
    if(!id)return;
    __atomic_add_fetch(&gFenceWakeInFlight,1u,__ATOMIC_SEQ_CST);
    if(__atomic_load_n(&gFenceWakeOwner,__ATOMIC_SEQ_CST)==id) {
        if(auto *src=__atomic_load_n(&gFenceWakeSource,__ATOMIC_ACQUIRE))
            src->interruptOccurred(nullptr,nullptr,0);
    }
    __atomic_sub_fetch(&gFenceWakeInFlight,1u,__ATOMIC_SEQ_CST);
}
static void revokeFenceWakeLocked() {
    __atomic_store_n(&gFenceWakeOwner,0ull,__ATOMIC_SEQ_CST);
    if(&native_adreno_register_display_wake)native_adreno_register_display_wake(nullptr,nullptr);
    while(__atomic_load_n(&gFenceWakeInFlight,__ATOMIC_SEQ_CST))backendWait();
    __atomic_store_n(&gFenceWakeSource,nullptr,__ATOMIC_RELEASE);
}
static uint64_t installFenceWake(IOInterruptEventSource *source) {
    BackendGuard guard(gFenceWakeLock);
    if(!&native_adreno_register_display_wake || !source || gNextFenceWakeOwnerId==UINTPTR_MAX)return 0;
    if(__atomic_load_n(&gFenceWakeOwner,__ATOMIC_ACQUIRE))revokeFenceWakeLocked();
    const uint64_t id=++gNextFenceWakeOwnerId;
    __atomic_store_n(&gFenceWakeSource,source,__ATOMIC_RELEASE);
    __atomic_store_n(&gFenceWakeOwner,id,__ATOMIC_SEQ_CST);
    native_adreno_register_display_wake(hwFenceWakeCallback,reinterpret_cast<void *>(uintptr_t(id)));
    return id;
}
static void removeFenceWake(uint64_t id) {
    BackendGuard guard(gFenceWakeLock);
    if(id && __atomic_load_n(&gFenceWakeOwner,__ATOMIC_ACQUIRE)==id)revokeFenceWakeLocked();
}
struct ActiveDpuBackend {
    const NativeDpuBackendOps *ops;
    uint64_t gen;
    bool contended;
    ActiveDpuBackend(const NativeDpuBackendOps *table,uint64_t generation,bool busy)
        :ops(table),gen(generation),contended(busy) {}
    ActiveDpuBackend(const ActiveDpuBackend &)=delete;
    ActiveDpuBackend &operator=(const ActiveDpuBackend &)=delete;
    void release() {
        if(!ops)return;
        ops=nullptr;
        __atomic_sub_fetch(&gBackendGenerations[gen&1].refs,1u,__ATOMIC_SEQ_CST);
    }
    ~ActiveDpuBackend() {release();}
};
static inline ActiveDpuBackend loadActiveDpuBackend() {
    for(unsigned tries=0;tries<64;++tries) {
        const uint64_t seq=__atomic_load_n(&gDpuBackendSeq,__ATOMIC_SEQ_CST);
        if(seq&1ull)continue;
        const uint64_t gen=__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE);
        auto &record=gBackendGenerations[gen&1];
        __atomic_add_fetch(&record.refs,1u,__ATOMIC_SEQ_CST);
        const auto *ops=__atomic_load_n(&gDpuBackendOps,__ATOMIC_ACQUIRE);
        if(seq==__atomic_load_n(&gDpuBackendSeq,__ATOMIC_SEQ_CST)) {
            if(!ops)__atomic_sub_fetch(&record.refs,1u,__ATOMIC_SEQ_CST);
            return {ops,gen,false};
        }
        __atomic_sub_fetch(&record.refs,1u,__ATOMIC_SEQ_CST);
    }
    return {nullptr,0,true};
}

// Reserve the one hardware activation (including its future stop) before
// entering start. No allocation, queue capacity or display lifetime is needed
// to turn Active into Pending. Only Draining owns the stop callback.
enum class ActivationState : uint8_t { Empty, Starting, Active, Pending, Draining };
struct BackendActivation {
    const NativeDpuBackendOps *ops; // identity only until pinned
    uint64_t gen,activationSeq,displayId;
    ActivationState state;
    bool needsStop;
};
static BackendActivation gActivation={};
// Raw VIG writes change addresses, but cannot reattach a stopped mixer.
static bool gRoutingDetached=false;
static uint64_t gAbortedBackendStops=0;
static uint64_t reserveBackendStart(const ActiveDpuBackend &b,uint64_t displayId) {
    BackendGuard guard(gLifecycleLock);
    if(gActivation.state!=ActivationState::Empty || gBackendGenerations[b.gen&1].closing ||
       __atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE)!=b.gen ||
       __atomic_load_n(&gBlankIntentOwner,__ATOMIC_ACQUIRE)!=displayId)return 0;
    gActivation={b.ops,b.gen,++gBackendActivationSeq,displayId,ActivationState::Starting,b.ops->stop!=nullptr};
    return gActivation.activationSeq;
}
static void finishBackendStart(bool started) {
    BackendGuard guard(gLifecycleLock);
    if(started)gActivation.state=ActivationState::Active;
    else gActivation={};
}
static bool hasPendingBackendStopFor(const NativeDpuBackendOps *ops=nullptr) {
    BackendGuard guard(gLifecycleLock);
    return (!ops || gActivation.ops==ops) &&
        (gActivation.state==ActivationState::Pending || gActivation.state==ActivationState::Draining);
}
// Lock-free, non-sleeping RAII guard for raw MDP MMIO register accesses.
// Pins the board display clock-gating drain counter when sheng_display_standby_mmio_enter/exit are linked;
// otherwise falls back to sheng_display_standby_clocks_gated (pass-through when neither is linked).
struct DisplayMmioGuard {
    bool active=false;
    bool pairedExit=false;
    DisplayMmioGuard() {
        if(&sheng_display_standby_mmio_enter && &sheng_display_standby_mmio_exit) {
            if(sheng_display_standby_mmio_enter()) {
                if(&sheng_display_standby_clocks_gated && sheng_display_standby_clocks_gated()) {
                    sheng_display_standby_mmio_exit();
                } else {
                    active=true;
                    pairedExit=true;
                }
            }
        } else if(!(&sheng_display_standby_clocks_gated && sheng_display_standby_clocks_gated())) {
            active=true;
        }
    }
    DisplayMmioGuard(const DisplayMmioGuard &)=delete;
    DisplayMmioGuard &operator=(const DisplayMmioGuard &)=delete;
    bool entered() const { return active; }
    void release() {
        if(pairedExit && &sheng_display_standby_mmio_exit)sheng_display_standby_mmio_exit();
        active=false;
        pairedExit=false;
    }
    ~DisplayMmioGuard() { release(); }
};
static bool displayMmioReadyGlobal() {
    if(&sheng_system_sleeping && __atomic_load_n(&sheng_system_sleeping,__ATOMIC_ACQUIRE)!=0u)return false;
    if(&sheng_display_standby_clocks_gated && sheng_display_standby_clocks_gated())return false;
    if(&sheng_display_standby_mmio_ready)return sheng_display_standby_mmio_ready();
    return !&sheng_display_standby_wait_awake && !&sheng_display_standby_notify;
}
static void *currentThreadToken() {
#ifdef KERNEL
    return reinterpret_cast<void *>(current_thread());
#else
    static thread_local char token;
    return &token;
#endif
}
struct ActiveThreadSet {
    static constexpr unsigned kMax=16u;
    void *slots[kMax];
    uint32_t overflow;
    void enter(void *tok,int &outSlot) {
        outSlot=-1;
        for(unsigned i=0;i<kMax;++i) {
            void *expected=nullptr;
            if(__atomic_compare_exchange_n(&slots[i],&expected,tok,false,__ATOMIC_ACQ_REL,__ATOMIC_RELAXED)) {
                outSlot=int(i);
                return;
            }
        }
        __atomic_add_fetch(&overflow,1u,__ATOMIC_ACQ_REL);
    }
    void leave(int slot) {
        if(slot>=0)__atomic_store_n(&slots[slot],nullptr,__ATOMIC_RELEASE);
        else __atomic_sub_fetch(&overflow,1u,__ATOMIC_ACQ_REL);
    }
    bool contains(void *tok) const {
        if(__atomic_load_n(&overflow,__ATOMIC_ACQUIRE)!=0u)return true;
        for(unsigned i=0;i<kMax;++i) {
            if(__atomic_load_n(&slots[i],__ATOMIC_ACQUIRE)==tok)return true;
        }
        return false;
    }
};
static ActiveThreadSet gStandbyMmioOpThreads={};
enum class DrainStopStatus { Ok, NotReady, Contended };
static DrainStopStatus drainPendingBackendStops(bool mmioKnownReady=false,uint64_t retiringGen=0,
                                                uint64_t ownerDisplayId=0,
                                                bool checkAwakeEpoch=false,uint64_t expectedAwakeEpoch=0,
                                                uint64_t expectedOwnerId=0) {
    BackendActivation claimed;
    {
        BackendGuard guard(gLifecycleLock);
        auto &a=gActivation;
        if(retiringGen && a.gen!=retiringGen)return DrainStopStatus::Ok;
        if(ownerDisplayId && a.displayId!=ownerDisplayId)return DrainStopStatus::Ok;
        if(a.state==ActivationState::Empty)return DrainStopStatus::Ok;
        if(a.state==ActivationState::Draining || a.state==ActivationState::Starting)return DrainStopStatus::Contended;
        if(!retiringGen && a.state!=ActivationState::Pending)return DrainStopStatus::Ok;
        auto &record=gBackendGenerations[a.gen&1];
        if(!retiringGen && record.closing)return DrainStopStatus::Contended;
        // The retiring writer holds the generation open until this claim
        // completes. An ordinary claim pins it before publication can close.
        __atomic_add_fetch(&record.refs,1u,__ATOMIC_SEQ_CST);
        claimed=a;
        a.state=ActivationState::Draining;
        // A gated retirement may hand cleanup back to the provider. In
        // either case we can no longer rely on its previous routing.
        if(a.needsStop) {
            __atomic_store_n(&gRoutingDetached,true,__ATOMIC_RELEASE);
            advanceWakeDisplayCycle(false,0u);
        }
    }
    const ActiveDpuBackend ref(claimed.ops,claimed.gen,false);
    bool retry=false;
    if(ref.ops->stop) {
        // Common power reservation at the provider-stop boundary for all drainers
        // (display worker, global retry, teardown, registry retirement, and exported drain).
        bool reservedMmio=false;
        {
            BackendGuard guard(gBlankIntentLock);
            const bool sleeping=&sheng_system_sleeping &&
                __atomic_load_n(&sheng_system_sleeping,__ATOMIC_ACQUIRE)!=0u;
            const bool standbyClosed=gStandbyEntryPending || gBlankIntentStandbyOff ||
                gPhysicalStandbyOff;
            const bool epochOk=!checkAwakeEpoch ||
                __atomic_load_n(&gAwakeStandbyEpoch,__ATOMIC_ACQUIRE)==expectedAwakeEpoch;
            const bool ownerOk=!expectedOwnerId ||
                __atomic_load_n(&gBlankIntentOwner,__ATOMIC_ACQUIRE)==expectedOwnerId;
            if(!sleeping && !standbyClosed && epochOk && ownerOk) {
                __atomic_add_fetch(&gStandbyMmioOpRefs,1u,__ATOMIC_SEQ_CST);
                reservedMmio=true;
            }
        }
        bool ranStop=false;
        if(reservedMmio) {
            int mmioThreadSlot=-1;
            gStandbyMmioOpThreads.enter(currentThreadToken(),mmioThreadSlot);
            // Recheck after claiming. A display can supply a wait-awake proof
            // only on platforms without the nonblocking readiness hook.
            const bool ready=displayMmioReadyGlobal() ||
                (mmioKnownReady && !&sheng_display_standby_mmio_ready &&
                 (!&sheng_display_standby_clocks_gated || !sheng_display_standby_clocks_gated()) &&
                 (!&sheng_system_sleeping || !__atomic_load_n(&sheng_system_sleeping,__ATOMIC_ACQUIRE)));
            if(ready) {
                ref.ops->stop(ref.ops->context);
                ranStop=true;
            }
            gStandbyMmioOpThreads.leave(mmioThreadSlot);
            __atomic_sub_fetch(&gStandbyMmioOpRefs,1u,__ATOMIC_SEQ_CST);
        }
        if(!ranStop) {
            if(!retiringGen)retry=true;
            else {
                // Unpublishing while gated explicitly returns the obligation to
                // the provider. It is not evidence of hardware quiescence.
                __atomic_add_fetch(&gAbortedBackendStops,1ull,__ATOMIC_RELAXED);
                IOLog("NativeLegacyDisplay: gated stop returned to retiring backend generation %llu\n",
                      (unsigned long long)claimed.gen);
            }
        }
    }
    BackendGuard guard(gLifecycleLock);
    if(gActivation.state!=ActivationState::Draining || gActivation.gen!=claimed.gen ||
       gActivation.activationSeq!=claimed.activationSeq || gActivation.displayId!=claimed.displayId)
        return DrainStopStatus::Contended;
    if(retry) {
        gActivation.state=ActivationState::Pending;
        return DrainStopStatus::NotReady;
    }
    gActivation={};
    return DrainStopStatus::Ok;
}
// The driver is linked into the kernel. This single callout owns no display
// pointer and survives removal of the last display's timers and PM service.
static thread_call_t gStopRetry=nullptr;
static void scheduleStopRetry() {
    uint64_t delay=0;
    nanoseconds_to_absolutetime(50000000ull,&delay);
    thread_call_enter_delayed(gStopRetry,mach_absolute_time()+delay);
}
static void retryBackendStop(thread_call_param_t,thread_call_param_t) {
    // Another drainer can still return its claim to Pending if MMIO gates.
    // Keep the retry alive until an owner has actually completed the stop.
    if(hasPendingBackendStopFor() && drainPendingBackendStops()!=DrainStopStatus::Ok)
        scheduleStopRetry();
}
static bool prepareStopRetry() {
    // Only the owner of Starting allocates the callout.
    if(!gStopRetry)gStopRetry=thread_call_allocate(retryBackendStop,nullptr);
    return gStopRetry!=nullptr;
}
enum class EnqueueStopStatus : uint8_t { Enqueued, AlreadyRetired, Contended };
static EnqueueStopStatus enqueuePendingBackendStop(const NativeDpuBackendOps *ops,uint64_t gen,uint64_t activationSeq,
                                                   uint64_t owner=0) {
    BackendGuard guard(gLifecycleLock);
    auto &a=gActivation;
    if(a.state==ActivationState::Empty || a.gen!=gen || a.activationSeq!=activationSeq ||
       (owner ? a.displayId!=owner : a.ops!=ops))
        return EnqueueStopStatus::AlreadyRetired;
    // A retiring drainer owns the record even when there is no stop callback.
    if(a.state==ActivationState::Active) {
        if(!a.needsStop){a={};return EnqueueStopStatus::AlreadyRetired;}
        a.state=ActivationState::Pending;
        advanceWakeDisplayCycle(false,0u);
        // Without a readiness probe only a display wake can grant the
        // fallback proof. Do not wake the panel from the retry callout.
        if(&sheng_display_standby_mmio_ready)scheduleStopRetry();
        return EnqueueStopStatus::Enqueued;
    }
    return a.state==ActivationState::Pending ? EnqueueStopStatus::Enqueued : EnqueueStopStatus::Contended;
}
extern "C" volatile uint64_t native_legacy_relbuf_notified=0;
extern "C" volatile uint64_t native_legacy_latchup_broken=0;
extern "C" IOReturn native_legacy_relbuf_notify(void *display,uint32_t swapID,uint64_t time1,uint64_t time2);
class NativeLegacyDisplay;
static NativeLegacyDisplay *gDirectDisplay=nullptr;
static uint64_t gDirectDisplayGen=0;
static uint32_t gDirectDisplayOps=0;
static ActiveThreadSet gDirectDisplayOpThreads={};
static bool gDirectDisplayClosing=false;
static IOLock *gSnapshotLock=nullptr;
static IOLock *ensureSnapshotLock() {
    IOLock *lock=__atomic_load_n(&gSnapshotLock,__ATOMIC_ACQUIRE);
    if(lock)return lock;
    IOLock *fresh=IOLockAlloc();
    if(!fresh)return nullptr;
    IOLock *expected=nullptr;
    if(__atomic_compare_exchange_n(&gSnapshotLock,&expected,fresh,false,__ATOMIC_ACQ_REL,__ATOMIC_ACQUIRE))
        return fresh;
    IOLockFree(fresh);
    return expected;
}
extern "C" void native_legacy_direct_snapshot(void);
extern "C" bool native_legacy_display_prepare_sleep_replace(uint32_t sleep_gen);
extern "C" void native_legacy_display_note_system_wake_recovery(uint32_t wake_gen,bool pre_sleep_replaced);
extern "C" bool native_legacy_display_has_confirmed_wake_frame(uint32_t wake_gen);
extern "C" bool native_legacy_display_has_confirmed_cycle_frame(uint32_t wake_gen,bool allow_prewake);
class NativeLegacyDisplay : public IOMobileFramebufferLegacy {
    OSDeclareDefaultStructors(NativeLegacyDisplay)
    const uint64_t displayId=__atomic_add_fetch(&gNextDisplayId,1ull,__ATOMIC_RELAXED);
    uint64_t vblankOwnerId=0;
    IOMemoryMap *bootMapping=nullptr;
    void *shadow=nullptr;uint64_t shadowBytes=0;bool shadowValid=false;
    bool primary=false;
    bool logicalPM=false;
    bool logicalPmReady() const { return __atomic_load_n(&logicalPM,__ATOMIC_ACQUIRE); }
    bool transferred=false;
    // Every request the validator accepted and the family has not retired yet. A client may submit swap N+1 while swap N is still on the GPU
    // (int-131: swap 3 was validated during swap 2's GPU copy and one remembered pointer lost swap 2, which then never retired and left
    // every wait on it busy), so more than one can be pending.
    uint32_t legacyValLock; // no initializer: zero-allocated by IOKit, strict leaf spinlock for validated[0..7]
    uint64_t validatedGen[8];
    uint64_t validatedConfirmedTime[8];
    uint64_t nextValidatedGen;
    uint64_t legacyMetaEpoch;
    uint64_t fenceForGen;
    const OriginalLegacySwapRequest *failedRetireRequest;
    uint8_t failedRetireRetries;
    const OriginalLegacySwapRequest *validated[8]={};
    bool isLegacyValidated(const OriginalLegacySwapRequest *request) const {
        if(!request)return false;
        BackendGuard guard(const_cast<uint32_t &>(legacyValLock));
        for(auto entry: validated)if(entry==request)return true;
        return false;
    }
    bool isValidated(const OriginalLegacySwapRequest *request) const {
        if(!request)return false;
        if(__atomic_load_n(&ml,__ATOMIC_ACQUIRE) && mlIsValidated(request))return true;
        return isLegacyValidated(request);
    }
    uint64_t validatedGenOf(const OriginalLegacySwapRequest *request) const {
        if(!request)return 0ull;
        if(__atomic_load_n(&ml,__ATOMIC_ACQUIRE)) {
            const uint64_t id=mlPlanIdOf(request);
            if(id)return id;
        }
        BackendGuard guard(const_cast<uint32_t &>(legacyValLock));
        for(unsigned i=0;i<8;++i)if(validated[i]==request)return validatedGen[i];
        return 0ull;
    }
    void markLegacyObservedQueued(const OriginalLegacySwapRequest *request) {
        if(!request)return;
        BackendGuard guard(legacyValLock);
        for(unsigned i=0;i<8;++i)if(validated[i]==request){validatedFlags[i]|=kValFlagObservedQueued;break;}
    }
    // Work-loop-only full removal of a validated request (including gated fence/bypass cleanup).
    void removeValidated(const OriginalLegacySwapRequest *request) {
        if(gpuBypassRequest==request)gpuBypassRequest=nullptr;
        releaseFenceForRequest(request);
        if(__atomic_load_n(&ml,__ATOMIC_ACQUIRE))mlRemoveValidated(request);
        BackendGuard guard(legacyValLock);
        bool removed=false;
        for(unsigned i=0;i<8;++i)if(validated[i]==request) {
            validated[i]=nullptr;validatedRetrySince[i]=0;validatedFlags[i]=0;validatedAt[i]=0;validatedAtMach[i]=0;traceRequestIds[i]=0;validatedGen[i]=0;validatedConfirmedTime[i]=0;
            removed=true;
        }
        if(removed)__atomic_add_fetch(&legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
    }
    // M-new-2 + M4: Off-loop validation rejection never touches work-loop-owned gpuBypassRequest,
    // fenceTimer/releaseFenceForRequest(), or unowned newer ML plans; sticky/observed entries
    // dispatch a generation-checked cleanup action to the work loop.
    void rejectLegacyValidatedOffLoop(const OriginalLegacySwapRequest *request,uint64_t expectedGen,bool onlyIfGen,uint64_t expectedMlPlanId=0ull,uint64_t expectedObservedGen=0ull) {
        if(!request)return;
        constexpr uint8_t kNonSpecFlags=kValFlagGpuBypass|kValFlagCopyStat|kValFlagTerminalFailure|kValFlagConfirmedPendingRetire|kValFlagObservedQueued;
        bool needGatedCleanup=false;
        uint64_t gatedGen=0;
        {
            BackendGuard guard(legacyValLock);
            for(unsigned i=0;i<8;++i) {
                if(validated[i]!=request)continue;
                const bool isSpec=!validatedRetrySince[i] && (validatedFlags[i]&kNonSpecFlags)==0u;
                if(onlyIfGen) {
                    if(expectedGen && isSpec && validatedGen[i]==expectedGen) {
                        validated[i]=nullptr;validatedRetrySince[i]=0;validatedFlags[i]=0;
                        validatedAt[i]=0;validatedAtMach[i]=0;traceRequestIds[i]=0;
                        validatedGen[i]=0;validatedConfirmedTime[i]=0;
                        __atomic_add_fetch(&legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
                    } else if(expectedObservedGen && !isSpec && validatedGen[i]==expectedObservedGen) {
                        needGatedCleanup=true;
                        gatedGen=validatedGen[i];
                    }
                } else if(isSpec) {
                    validated[i]=nullptr;validatedRetrySince[i]=0;validatedFlags[i]=0;
                    validatedAt[i]=0;validatedAtMach[i]=0;traceRequestIds[i]=0;
                    validatedGen[i]=0;validatedConfirmedTime[i]=0;
                    __atomic_add_fetch(&legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
                } else {
                    needGatedCleanup=true;
                    gatedGen=validatedGen[i];
                }
                break;
            }
        }
        if(needGatedCleanup) {
            if(IOWorkLoop *loop=getWorkLoop()) {
                struct RejectArgs { const OriginalLegacySwapRequest *req; uint64_t gen; uint64_t mlPlanId; } rargs={request,gatedGen,expectedMlPlanId};
                auto rejectAct=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
                    auto *d=static_cast<NativeLegacyDisplay *>(owner);
                    auto *a=static_cast<RejectArgs *>(a0);
                    if(d->isFamilyOwnedLegacyLocked(a->req))return kIOReturnSuccess;
                    bool matched=false;
                    {
                        BackendGuard guard(d->legacyValLock);
                        for(unsigned i=0;i<8;++i) {
                            if(d->validated[i]==a->req && d->validatedGen[i]==a->gen) {
                                d->validated[i]=nullptr;d->validatedRetrySince[i]=0;d->validatedFlags[i]=0;
                                d->validatedAt[i]=0;d->validatedAtMach[i]=0;d->traceRequestIds[i]=0;
                                d->validatedGen[i]=0;d->validatedConfirmedTime[i]=0;
                                __atomic_add_fetch(&d->legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
                                matched=true;
                                break;
                            }
                        }
                    }
                    if(matched) {
                        if(d->gpuBypassRequest==a->req)d->gpuBypassRequest=nullptr;
                        d->releaseAbandonedFenceLocked(a->req);
                        if(a->mlPlanId && __atomic_load_n(&d->ml,__ATOMIC_ACQUIRE))
                            d->mlRemoveValidatedIfId(a->req,a->mlPlanId,true);
                    }
                    return kIOReturnSuccess;
                };
                (void)loop->runAction(rejectAct,this,&rargs);
            }
        }
    }
    uint64_t traceRequestIds[8];
    uint64_t traceNextRequest=0;
    uint64_t traceId(const OriginalLegacySwapRequest *r) {
        if(__atomic_load_n(&ml,__ATOMIC_ACQUIRE))return mlTraceId(r);
        BackendGuard guard(legacyValLock);
        for(unsigned i=0;i<8;++i)if(validated[i]==r){if(!traceRequestIds[i])traceRequestIds[i]=__atomic_add_fetch(&traceNextRequest,1ull,__ATOMIC_RELAXED);return traceRequestIds[i];}
        return 0;
    }
    uint64_t validatedAt[8];   // no initializer: IOKit objects are allocated zeroed, and a member memset would push the constructor's call to the original C2 out of the binding check's window
    uint64_t validatedAtMach[8];   // no initializer: mach_absolute_time() when request was validated
    uint64_t validatedMachAt(const OriginalLegacySwapRequest *request) const {
        if(__atomic_load_n(&ml,__ATOMIC_ACQUIRE))return mlValidatedMachAt(request);
        BackendGuard guard(const_cast<uint32_t &>(legacyValLock));
        for(unsigned i=0;i<8;++i)if(validated[i]==request)return validatedAtMach[i];
        return 0;
    }
    static uint64_t nowUs() {uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time(),&ns);return ns/1000;}
    unsigned validatedCount() const {
        if(__atomic_load_n(&ml,__ATOMIC_ACQUIRE))return mlValidatedCount();
        BackendGuard guard(const_cast<uint32_t &>(legacyValLock));
        unsigned n=0;for(auto entry: validated)if(entry)++n;return n;
    }
    void stat(unsigned index) {__atomic_fetch_add(&native_legacy_swapstat[index],1u,__ATOMIC_RELAXED);}
    void note(unsigned event,int slot,const OriginalLegacySwapRequest *request,bool onWorkLoop=true) {
        if(&native_gpu_trace_enabled && native_gpu_trace_enabled()) {
            OSObject *surface=nullptr;
            if(request)memcpy(&surface,reinterpret_cast<const unsigned char *>(request)+kRequestSurfaces,sizeof(surface));
            IOMemoryDescriptor *memory=surface?native_legacy_surface_descriptor(surface):nullptr;
            uint64_t physical=0;
            int sSlot=-1,pSlot=-1;
            // Validation precedes prepare() and runs off the work loop; only inspect
            // direct/multilayer slot pools and live shown/pending slots on the work loop.
            if(onWorkLoop) {
                sSlot=shownSlot;
                pSlot=pendingSlot;
                const MultiLayerState *m=__atomic_load_n(&ml,__ATOMIC_ACQUIRE);
                const DirectSlot *pool=m?m->slots:directSlots;
                const unsigned poolCount=m?MultiLayerState::kMaxSlots:kDirectSlots;
                for(unsigned k=0;k<poolCount;++k)if(pool[k].surface==surface && pool[k].memory==memory){physical=pool[k].physical;break;}
            }
            gpuTraceEvent(GpuTraceDisplay,0,traceId(request),event,uint64_t(uintptr_t(request)),uint64_t(uintptr_t(surface)),physical,
                          slot,sSlot,pSlot,validatedCount());
            if(surface && (event==1 || event==4))gpuTraceEvent(GpuTraceDisplaySurface,0,traceId(request),physical,native_legacy_surface_width(surface),
                native_legacy_surface_height(surface),nativeSurfaceStride(surface),native_legacy_surface_format(surface),
                native_legacy_surface_allocation(surface),memory?memory->getLength():0);
        }
        uint32_t submitted=0,retired=0;uint32_t outstanding=0;
        if(&native_adreno_fences && native_adreno_fences(&submitted,&retired)){const int32_t d=int32_t(submitted-retired);outstanding=d>0?(d>255?255:uint32_t(d)):0;}
        static constexpr uint32_t kDiagBusyBit=0x80000000u;
        const uint32_t cap=__atomic_load_n(&native_legacy_ring_cap,__ATOMIC_ACQUIRE);
        volatile uint64_t (*ring)[2]=__atomic_load_n(&native_legacy_ring,__ATOMIC_ACQUIRE);
        volatile uint32_t *pub=__atomic_load_n(&gDiagRingPub,__ATOMIC_ACQUIRE);
        if(!cap || !ring || !pub)return;
        const uint32_t n=__atomic_fetch_add(&native_legacy_ring_count,1u,__ATOMIC_ACQ_REL);
        const uint32_t idx=n&(cap-1);
        const uint32_t stamp=((n+1u)&~kDiagBusyBit)?((n+1u)&~kDiagBusyBit):1u;
        uint32_t prev=__atomic_load_n(&pub[idx],__ATOMIC_ACQUIRE);
        // Exclusive per-slot writer admission: drop overlapping or stale reservations so
        // concurrent writers never interleave words or overwrite a newer published stamp.
        if((prev & kDiagBusyBit)!=0u)return;
        if(prev && int32_t((stamp-prev)<<1)<=0)return;
        if(!__atomic_compare_exchange_n(&pub[idx],&prev,prev|kDiagBusyBit,false,__ATOMIC_ACQ_REL,__ATOMIC_RELAXED))
            return;
        __atomic_thread_fence(__ATOMIC_RELEASE);
        volatile uint64_t *at=ring[idx];
        __atomic_store_n(&at[0],nowUs(),__ATOMIC_RELAXED);
        __atomic_store_n(&at[1],uint64_t(event)<<56|uint64_t(slot+1)<<48|uint64_t(validatedCount()&255)<<40|uint64_t(outstanding)<<24|((uintptr_t(request)>>4)&0xffffff),__ATOMIC_RELAXED);
        __atomic_store_n(&pub[idx],stamp,__ATOMIC_RELEASE);
    }
    // Microseconds since this request was validated, 0 when it is not tracked.
    uint64_t sinceValidated(const OriginalLegacySwapRequest *request) const {
        if(__atomic_load_n(&ml,__ATOMIC_ACQUIRE))return mlSinceValidated(request);
        BackendGuard guard(const_cast<uint32_t &>(legacyValLock));
        for(unsigned i=0;i<8;++i)if(validated[i]==request && validatedAt[i])return nowUs()-validatedAt[i];
        return 0;
    }
    void noteFlipDelay(const OriginalLegacySwapRequest *request) {
        const uint64_t us=sinceValidated(request);
        if(!us)return;
        __atomic_fetch_add(&native_legacy_swapstat[14],uint32_t(us),__ATOMIC_RELAXED);
        atomicMaxU32(&native_legacy_swapstat[13],uint32_t(us>0xffffffffull?0xffffffffull:us));
        if(us>100000) {
            stat(12);
            const uint32_t cap=__atomic_load_n(&native_legacy_ring_cap,__ATOMIC_ACQUIRE);
            volatile uint64_t (*ring)[2]=__atomic_load_n(&native_legacy_ring,__ATOMIC_ACQUIRE);
            volatile uint32_t *pub=__atomic_load_n(&gDiagRingPub,__ATOMIC_ACQUIRE);
            if(!native_legacy_snap_count && cap && ring && pub) {
                static constexpr uint32_t kDiagBusyBit=0x80000000u;
                const uint32_t n=__atomic_load_n(&native_legacy_ring_count,__ATOMIC_ACQUIRE);
                const uint32_t mask=cap-1;
                for(unsigned i=0;i<64;++i) {
                    const uint32_t from=n>=64?n-64+i:i;
                    const uint32_t idx=from&mask;
                    const uint32_t exp=((from+1u)&~kDiagBusyBit)?((from+1u)&~kDiagBusyBit):1u;
                    uint64_t w0=0,w1=0;
                    if(from<n && __atomic_load_n(&pub[idx],__ATOMIC_ACQUIRE)==exp) {
                        const uint64_t r0=__atomic_load_n(&ring[idx][0],__ATOMIC_RELAXED);
                        const uint64_t r1=__atomic_load_n(&ring[idx][1],__ATOMIC_RELAXED);
                        __atomic_thread_fence(__ATOMIC_ACQUIRE);
                        if(__atomic_load_n(&pub[idx],__ATOMIC_RELAXED)==exp){w0=r0;w1=r1;}
                    }
                    native_legacy_snap[i][0]=w0;
                    native_legacy_snap[i][1]=w1;
                }
                native_legacy_snap_count=1;
            }
        }
    }
    bool isFamilyOwnedLegacyLocked(const OriginalLegacySwapRequest *e) const {
        return e && (e==pendingSwapRequest() || e==stagedRequest || e==latchRequest || e==gpuRequest ||
                     e==backendFlipRequest || e==backendBootConfirmRequest || isQueuedRequest(e));
    }
    bool isLiveOrQueuedLegacyLocked(const OriginalLegacySwapRequest *e) const {
        return isFamilyOwnedLegacyLocked(e) || (e && e==fenceFor);
    }
    void pruneLegacyValidatedLockedOnLoop() {
        const OriginalLegacySwapRequest *snap[8]={};
        uint64_t snapGen[8]={};
        uint64_t snapRetry[8]={};
        uint8_t snapFlags[8]={};
        {
            BackendGuard guard(legacyValLock);
            for(unsigned i=0;i<8;++i) {
                snap[i]=validated[i];
                snapGen[i]=validatedGen[i];
                snapRetry[i]=validatedRetrySince[i];
                snapFlags[i]=validatedFlags[i];
            }
        }
        constexpr uint8_t kOwnedFlags=kValFlagObservedQueued|kValFlagGpuBypass|kValFlagCopyStat|kValFlagTerminalFailure|kValFlagConfirmedPendingRetire;
        uint8_t deadMask=0u,seenMask=0u;
        for(unsigned i=0;i<8;++i) {
            const OriginalLegacySwapRequest *e=snap[i];
            if(!e)continue;
            if(isFamilyOwnedLegacyLocked(e)) {
                seenMask|=(1u<<i);
            } else {
                // M-new-3: Never reclaim a never-observed-queued validation solely on elapsed time.
                // Only prune slots previously observed owned by the work loop / family queue that
                // have since disappeared from live and queued state.
                const bool observedOrRetry=((snapFlags[i]&kOwnedFlags)!=0u) || (snapRetry[i]!=0ull);
                if(observedOrRetry)deadMask|=(1u<<i);
            }
        }
        if(!deadMask && !seenMask)return;
        {
            BackendGuard guard(legacyValLock);
            bool mutated=false;
            for(unsigned i=0;i<8;++i) {
                if(validated[i]!=snap[i] || validatedGen[i]!=snapGen[i])continue;
                if(seenMask&(1u<<i)) {
                    validatedFlags[i]|=kValFlagObservedQueued;
                } else if(deadMask&(1u<<i)) {
                    validated[i]=nullptr;validatedRetrySince[i]=0;validatedFlags[i]=0;
                    validatedAt[i]=0;validatedAtMach[i]=0;traceRequestIds[i]=0;
                    validatedGen[i]=0;validatedConfirmedTime[i]=0;
                    mutated=true;
                }
            }
            if(mutated)__atomic_add_fetch(&legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
        }
        for(unsigned i=0;i<8;++i) {
            if(deadMask&(1u<<i)) {
                if(gpuBypassRequest==snap[i])gpuBypassRequest=nullptr;
                releaseAbandonedFenceLocked(snap[i]);
            }
        }
    }
    bool addValidated(const OriginalLegacySwapRequest *request,uint64_t expectedLifeGen=0ull) {
        if(!request || !isValidationCurrent(expectedLifeGen))return false;
        const uint64_t us=nowUs(),mt=mach_absolute_time();
        constexpr uint8_t kGatedFlags=kValFlagGpuBypass|kValFlagCopyStat|kValFlagTerminalFailure|kValFlagConfirmedPendingRetire|kValFlagObservedQueued;
        auto tryInsert=[&]() -> int {
            BackendGuard guard(legacyValLock);
            if(!isValidationCurrent(expectedLifeGen))return -2;
            for(unsigned i=0;i<8;++i)if(validated[i]==request) {
                if(validatedRetrySince[i] || (validatedFlags[i]&kGatedFlags)!=0u)return -1;
                validatedAt[i]=us;validatedAtMach[i]=mt;
                traceRequestIds[i]=0;validatedConfirmedTime[i]=0;
                validatedGen[i]=++nextValidatedGen;
                __atomic_add_fetch(&legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
                return 1;
            }
            for(unsigned i=0;i<8;++i)if(!validated[i]) {
                validated[i]=request;validatedRetrySince[i]=0;validatedFlags[i]=0;
                validatedAt[i]=us;validatedAtMach[i]=mt;traceRequestIds[i]=0;
                validatedGen[i]=++nextValidatedGen;validatedConfirmedTime[i]=0;
                __atomic_add_fetch(&legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
                return 1;
            }
            return 0;
        };
        const int r=tryInsert();
        if(r==1)return true;
        if(r==-2)return false;
        IOWorkLoop *loop=getWorkLoop();
        if(!loop)return false;
        if(r==-1) {
            // Matching address has observed-queued or sticky/retry metadata: resolve on work loop whether
            // the family still owns it (preserve) or it is a recycled address (clear stale state + bypass/fence/trace).
            struct ReuseArgs { const OriginalLegacySwapRequest *req; uint64_t us; uint64_t mt; uint64_t lifeGen; bool ok; } args={request,us,mt,expectedLifeGen,false};
            auto reuseAct=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
                auto *d=static_cast<NativeLegacyDisplay *>(owner);
                auto *a=static_cast<ReuseArgs *>(a0);
                if(!d->isValidationCurrent(a->lifeGen))return kIOReturnAborted;
                const bool live=d->isFamilyOwnedLegacyLocked(a->req);
                if(!live) {
                    if(d->gpuBypassRequest==a->req)d->gpuBypassRequest=nullptr;
                    d->releaseAbandonedFenceLocked(a->req);
                }
                BackendGuard guard(d->legacyValLock);
                if(!d->isValidationCurrent(a->lifeGen))return kIOReturnAborted;
                for(unsigned i=0;i<8;++i)if(d->validated[i]==a->req) {
                    if(live) {
                        d->validatedFlags[i]|=kValFlagObservedQueued;
                        a->ok=true;
                        return kIOReturnSuccess;
                    }
                    d->validatedRetrySince[i]=0;d->validatedFlags[i]=0;
                    d->validatedAt[i]=a->us;d->validatedAtMach[i]=a->mt;
                    d->traceRequestIds[i]=0;d->validatedGen[i]=++d->nextValidatedGen;
                    d->validatedConfirmedTime[i]=0;
                    __atomic_add_fetch(&d->legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
                    a->ok=true;
                    return kIOReturnSuccess;
                }
                for(unsigned i=0;i<8;++i)if(!d->validated[i]) {
                    d->validated[i]=a->req;d->validatedRetrySince[i]=0;d->validatedFlags[i]=0;
                    d->validatedAt[i]=a->us;d->validatedAtMach[i]=a->mt;d->traceRequestIds[i]=0;
                    d->validatedGen[i]=++d->nextValidatedGen;d->validatedConfirmedTime[i]=0;
                    __atomic_add_fetch(&d->legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
                    a->ok=true;
                    return kIOReturnSuccess;
                }
                return kIOReturnSuccess;
            };
            loop->runAction(reuseAct,this,&args);
            return args.ok;
        }
        // Full cache: prune only provably dropped/retired requests strictly on the work loop;
        // conservatively reject when all slots are live or never-observed-queued.
        auto pruneAct=[](OSObject *owner,void *,void *,void *,void *) -> IOReturn {
            static_cast<NativeLegacyDisplay *>(owner)->pruneLegacyValidatedLockedOnLoop();
            return kIOReturnSuccess;
        };
        loop->runAction(pruneAct,this);
        return tryInsert()==1;
    }
    const OriginalLegacySwapRequest *gpuRequest=nullptr;
    IOService *gpuPresenter=nullptr;
    bool gpuDelivered=false;
    bool gpuPreviousDesktop=false;
    uint64_t gpuWriterGen=0;
    uint64_t gpuTraceRequest=0;
    uint64_t gpuLength=0;
    const OriginalLegacySwapRequest *gpuBypassRequest=nullptr;
    bool gpuBypassNext=false;
    bool gpuOfferCheckGen=false;
    uint64_t gpuOfferExpectedGen=0;
    bool gpuOfferRejectedByGen=false;
    uint64_t gpuOfferDeadlineAbs=0;
    bool gpuOfferRejectedByDeadline=false;
    // The swap of the frame the GPU client is copying already retired (boot-arg early-retire, default 1). Retiring the offered
    // swap releases the frame shown before it, whose copy has finished (transferred held this one back); the offered frame itself stays
    // in use until the next swap retires, so the compositor never writes a frame the GPU is still reading.
    bool gpuRetired=false;
    // How a half-float surface is encoded (boot-arg fb-half=2: values already sRGB-encoded), as the GPU client converts it.
    static uint32_t halfOfferFormat() {
        unsigned mode=1;PE_parse_boot_argn("fb-half",&mode,sizeof(mode));
        return mode==2?NGP_RGBA16F_ENCODED:NGP_RGBA16F_LINEAR;
    }
    // The refresh tick runs on the family's work loop, the loop of the command gate that registers and removes the vsync clients, so the
    // client queue (kLegacyVsyncClients) never changes while the sender walks it.
    IOTimerEventSource *vsyncTimer=nullptr;
    uint64_t vsyncInterval=0,vsyncNext=0,vsyncPllAnchor=0,vsyncPllMaxSlew=0;
    uint64_t measuredPeriod=0,lastConfirmedLatchAbs=0;
    native_timed_present::PeriodEstimator periodEst={};
    uint64_t latchLeadAbs=0,latchPollAbs=0;
    uint64_t latchCoarseSleeps=0,latchFinePolls=0,latchCoarseOvershoots=0;
    unsigned vsyncHz=0;
    bool vsyncArmed=false,gopVsyncPll=false,gopLatch2Stage=false,latchCoarseWake=false;
    // Direct scanout state, used on the work loop only. DPU 9.2 inside the MDP block (0xae01000): VIG 0 and 1 at 0x4000 and 0x6000 (source
    // address 0 at +0x14, stride 0 at +0x24; VIG 1 takes the right half through its own source x), CTL 0 at 0x15000 (flush at +0x18, VIG 0
    // and 1 are bits 0 and 1). i562: a flush of the two pipes latched within 5.4 ms with no start (the panel refreshes by itself).
    struct DirectSlot {
        OSObject *surface;
        IOMemoryDescriptor *memory;
        IOMemoryDescriptor *compMemory;
        uint32_t iova;
        uint32_t pages;
        uint64_t used,physical,midPhysical,lastPhysical,anchorPhysical,mapGen;
        uint64_t mappedBackendGen;
        uint64_t mappedActivationSeq;
        native_dpu::UbwcInfo ubwc;
        // The wire belongs to the mapping, even if activation changes pools.
        bool anchorCompleted=false;
        RetiringBacking backing(uint64_t owner=0) const {
            return {surface,memory,compMemory,anchorCompleted,owner,anchorPhysical};
        }
    };
    uint64_t directMapGen=0;
    static constexpr unsigned kDirectSlots=4;
    DirectSlot directSlots[kDirectSlots]={};
    // Heap-allocated multi-layer state (allocated only when dpu-layers > 1 and backend has kCapMultiLayer).
    // Keeping single pointers with no inline initializers preserves NativeLegacyDisplay's compact constructor window.
    struct MultiLayerLayerPlan {
        bool active;
        bool updated;
        bool scaled;
        OSObject *surface;
        uint32_t format;
        uint32_t planes;
        uint8_t transfer;
        uint32_t stride;
        native_dpu::Geometry geom;
        native_dpu::VideoInfo video;
        native_dpu::UbwcInfo ubwc;
    };
    struct ValidatedPlan {
        const OriginalLegacySwapRequest *request;
        uint64_t validatedAtUs;
        uint64_t validatedAtMach;
        uint64_t traceReqId;
        uint64_t seq;
        uint64_t planId;
        uint64_t retrySince;
        uint64_t confirmedTime;
        MultiLayerLayerPlan layers[native_dpu::kMaxLayers];
        uint32_t activeMask;
        uint32_t background;
        bool bgUpdated;
        bool blank;
        bool incompatible;
        bool terminalFailure;
        bool confirmedPendingRetire;
        bool gpuBypass;
        bool copyStatRecorded;
        bool valid;
        bool hasRetryState() const {return retrySince || terminalFailure || confirmedPendingRetire || gpuBypass || copyStatRecorded;}
    };
    struct LayerCurState {
        bool active;
        uint32_t format;
        uint8_t transfer;
        uint32_t stride;
        native_dpu::Geometry geom;
        native_dpu::VideoInfo video;
        native_dpu::UbwcInfo ubwc;
    };
    struct LayerMapping {
        const IOMemoryDescriptor *memory,*compMemory;
        uint64_t physical,mapGen,mappedBackendGen,mappedActivationSeq;
        bool matches(const DirectSlot &s) const {
            return memory==s.memory && compMemory==s.compMemory && physical==s.physical &&
                   mapGen==s.mapGen && mappedBackendGen==s.mappedBackendGen &&
                   mappedActivationSeq==s.mappedActivationSeq;
        }
    };
    struct MultiLayerState {
        static constexpr unsigned kPlanSlots=32;
        static constexpr unsigned kMaxSlots=native_dpu::kMaxDirectSlots;
        unsigned maxLayers;
        uint32_t slotMask;
        bool active;
        bool yuvEnabled;
        bool ubwcEnabled;
        uint64_t ubwcCaps;
        bool fp16Enabled;
        bool tenBitEnabled;
        bool backendActiveSnap;
        uint64_t backendStartedGenSnap;
        uint32_t directPagesCapSnap;
        struct SlotAnchor {
            const OSObject *surface;
            const IOMemoryDescriptor *memory;
            uint64_t anchorPhysical;
        };
        DirectSlot slots[kMaxSlots];
        SlotAnchor slotAnchors[kMaxSlots];
        int shownSlots[native_dpu::kMaxLayers];
        int pendingSlots[native_dpu::kMaxLayers];
        int stagedSlots[native_dpu::kMaxLayers];
        uint32_t allocatingSlotMask;
        uint32_t reservedSlotMask;
        uint64_t reservedBackendGen;
        LayerMapping fenceMappings[native_dpu::kMaxLayers];
        LayerCurState curLayerState[native_dpu::kMaxLayers];
        LayerCurState nextLayerState[native_dpu::kMaxLayers];
        LayerCurState valLayerState[native_dpu::kMaxLayers];
        uint32_t curBackground;
        uint32_t nextBackground;
        uint32_t valBackground;
        uint32_t lastFrameCounter;
        bool haveFrameCounter;
        bool pendingHasCounter;
        uint32_t pendingStartCounter;
        uint32_t pendingActiveCount;
        bool pendingFullReplacement;
        bool recoveryNeedsFullFrame;
        bool gopHasCopiedDesktop;
        // Request-mask bits that cannot be inherited. Validation also reads
        // this snapshot off the work loop before publishing blank intent.
        uint32_t requiredUpdates;
        const OriginalLegacySwapRequest *activeRequest;
        bool latchCanceled;          // work loop only
        bool inheritPendingLayers;   // planLock protects the validation baseline
        ValidatedPlan plans[kPlanSlots];
        uint64_t nextPlanSeq;
        uint64_t nextPlanId;
        uint64_t valEpoch;
        IOSimpleLock *planLock;
    };
    MultiLayerState *ml;       // no initializer: zero-allocated by IOKit
    uint32_t directPagesCap;   // no initializer: zero-allocated by IOKit
    uint32_t hwVblankWatchdogMisses; // no initializer: zero-allocated by IOKit
    DirectSlot *mlSlotPool() {return ml?ml->slots:directSlots;}
    const DirectSlot *mlSlotPoolConst() const {return ml?ml->slots:directSlots;}
    unsigned mlSlotCount() const {return ml?MultiLayerState::kMaxSlots:kDirectSlots;}
    IOInterruptState mlLock() const {
        return (ml && ml->planLock)?IOSimpleLockLockDisableInterrupt(ml->planLock):0;
    }
    void mlUnlock(IOInterruptState st) const {
        if(ml && ml->planLock)IOSimpleLockUnlockEnableInterrupt(ml->planLock,st);
    }
    void mlSetSlotAnchor(unsigned slot,const OSObject *surface,const IOMemoryDescriptor *memory,uint64_t anchorPa) {
        if(!ml || slot>=MultiLayerState::kMaxSlots)return;
        const IOInterruptState st=mlLock();
        ml->slotAnchors[slot]={surface,memory,anchorPa};
        for(unsigned k=0;k<MultiLayerState::kMaxSlots;++k) {
            if(k!=slot && ml->slotAnchors[k].surface==surface && ml->slotAnchors[k].memory==memory) {
                ml->slotAnchors[k].anchorPhysical=anchorPa;
            }
        }
        mlUnlock(st);
    }
    void mlClearSlotAnchor(unsigned slot) {
        if(!ml || slot>=MultiLayerState::kMaxSlots)return;
        const IOInterruptState st=mlLock();
        ml->slotAnchors[slot]={};
        mlUnlock(st);
    }
    void mlClearAllSlotAnchors() {
        if(!ml)return;
        const IOInterruptState st=mlLock();
        for(unsigned k=0;k<MultiLayerState::kMaxSlots;++k)ml->slotAnchors[k]={};
        mlUnlock(st);
    }
    uint64_t mlLookupSlotAnchor(const OSObject *surface,const IOMemoryDescriptor *memory) const {
        if(!ml || !surface || !memory)return 0u;
        const IOInterruptState st=mlLock();
        uint64_t anchor=0u;
        for(unsigned k=0;k<MultiLayerState::kMaxSlots;++k) {
            if(ml->slotAnchors[k].surface==surface && ml->slotAnchors[k].memory==memory) {
                anchor=ml->slotAnchors[k].anchorPhysical;
                break;
            }
        }
        mlUnlock(st);
        return anchor;
    }
    bool mlIsLiveRequest(const OriginalLegacySwapRequest *r) const {
        return r && (r==latchRequest || r==gpuRequest || r==stagedRequest ||
                     (ml && r==ml->activeRequest) || r==pendingSwapRequest());
    }
    void mlSyncCapabilitySnapshotLocked() {
        if(!ml)return;
        ml->backendActiveSnap=backendActive;
        ml->backendStartedGenSnap=backendStartedGen;
        ml->directPagesCapSnap=directPagesCap;
    }
    void mlSyncCapabilitySnapshot() {
        if(!ml)return;
        const IOInterruptState st=mlLock();
        mlSyncCapabilitySnapshotLocked();
        mlUnlock(st);
    }
    uint64_t mlPlanIdOf(const OriginalLegacySwapRequest *request) const {
        if(!ml || !request)return 0ull;
        const IOInterruptState st=mlLock();
        uint64_t id=0ull;
        for(const auto &plan:ml->plans) {
            if(plan.valid && plan.request==request){id=plan.planId;break;}
        }
        mlUnlock(st);
        return id;
    }
    bool mlSuppliesRequiredUpdates(const ValidatedPlan &plan) const {
        const uint32_t required=__atomic_load_n(&ml->requiredUpdates,__ATOMIC_ACQUIRE);
        if((required & 0x80000000u) && !plan.bgUpdated)return false;
        for(unsigned l=0;l<native_dpu::kMaxLayers;++l)
            if((required & (1u<<l)) && !plan.layers[l].updated)return false;
        return true;
    }
    bool mlIsValidated(const OriginalLegacySwapRequest *request) const {
        if(!ml || !request)return false;
        const IOInterruptState st=mlLock();
        bool found=false;
        for(unsigned i=0;i<MultiLayerState::kPlanSlots;++i) {
            if(ml->plans[i].valid && ml->plans[i].request==request){found=true;break;}
        }
        mlUnlock(st);
        return found;
    }
    void mlRemoveValidated(const OriginalLegacySwapRequest *request,bool speculativeOnly=false) {
        if(!ml || !request)return;
        const IOInterruptState st=mlLock();
        bool removed=false;
        for(auto &plan:ml->plans) {
            if(plan.valid && plan.request==request && !(speculativeOnly && plan.hasRetryState())){plan={};removed=true;}
        }
        if(removed)mlSyncValidatedStateLocked();
        mlUnlock(st);
    }
    unsigned mlValidatedCount() const {
        if(!ml)return 0;
        const IOInterruptState st=mlLock();
        unsigned n=0;
        for(unsigned i=0;i<MultiLayerState::kPlanSlots;++i)if(ml->plans[i].valid)++n;
        mlUnlock(st);
        return n;
    }
    uint64_t mlValidatedMachAt(const OriginalLegacySwapRequest *request) const {
        if(!ml || !request)return 0;
        const IOInterruptState st=mlLock();
        uint64_t mt=0;
        for(unsigned i=0;i<MultiLayerState::kPlanSlots;++i) {
            if(ml->plans[i].valid && ml->plans[i].request==request){mt=ml->plans[i].validatedAtMach;break;}
        }
        mlUnlock(st);
        return mt;
    }
    uint64_t mlSinceValidated(const OriginalLegacySwapRequest *request) const {
        if(!ml || !request)return 0;
        const IOInterruptState st=mlLock();
        uint64_t at=0;
        for(unsigned i=0;i<MultiLayerState::kPlanSlots;++i) {
            if(ml->plans[i].valid && ml->plans[i].request==request){at=ml->plans[i].validatedAtUs;break;}
        }
        mlUnlock(st);
        return at?(nowUs()-at):0;
    }
    uint64_t mlTraceId(const OriginalLegacySwapRequest *request) {
        if(!ml || !request)return 0;
        const IOInterruptState st=mlLock();
        uint64_t id=0;
        for(unsigned i=0;i<MultiLayerState::kPlanSlots;++i) {
            if(ml->plans[i].valid && ml->plans[i].request==request) {
                if(!ml->plans[i].traceReqId)ml->plans[i].traceReqId=__atomic_add_fetch(&traceNextRequest,1ull,__ATOMIC_RELAXED);
                id=ml->plans[i].traceReqId;
                break;
            }
        }
        mlUnlock(st);
        return id;
    }
    void mlApplyPlanToValStateLocked(const ValidatedPlan &plan,bool updatedOnly) {
        if(!updatedOnly || plan.bgUpdated)ml->valBackground=plan.background;
        for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
            const MultiLayerLayerPlan &lp=plan.layers[l];
            if(updatedOnly && !lp.updated)continue;
            if(lp.active) {
                ml->valLayerState[l]={true,lp.format,lp.transfer,
                    lp.ubwc.active?lp.ubwc.pixelPitch:lp.stride,lp.geom,lp.video,lp.ubwc};
            } else {
                ml->valLayerState[l]={};
            }
        }
    }
    void mlRemoveValidatedIfId(const OriginalLegacySwapRequest *request,uint64_t expectedId,bool speculativeOnly=true) {
        if(!ml || !request || !expectedId)return;
        const IOInterruptState st=mlLock();
        bool removed=false;
        for(auto &plan:ml->plans) {
            if(plan.valid && plan.request==request && plan.planId==expectedId &&
               !(speculativeOnly && plan.hasRetryState())){plan={};removed=true;}
        }
        if(removed)mlSyncValidatedStateLocked();
        mlUnlock(st);
    }
    uint64_t mlSpeculativeId(const OriginalLegacySwapRequest *request) const {
        if(!ml || !request)return 0u;
        const IOInterruptState st=mlLock();
        uint64_t id=0u;
        for(const auto &plan:ml->plans) {
            if(plan.valid && plan.request==request && !plan.hasRetryState()){id=plan.planId;break;}
        }
        mlUnlock(st);
        return id;
    }
    int mlFindTargetSlotLocked(const OriginalLegacySwapRequest *request,bool onWorkLoop) const {
        int slot=-1;
        for(unsigned i=0;i<MultiLayerState::kPlanSlots;++i) {
            if(ml->plans[i].valid && ml->plans[i].request==request){slot=int(i);break;}
        }
        if(slot<0) {
            for(unsigned i=0;i<MultiLayerState::kPlanSlots;++i) {
                if(!ml->plans[i].valid){slot=int(i);break;}
            }
        }
        if(slot<0) {
            // A full cache cannot verify family queue membership off the work loop;
            // defer eviction victim selection to the work loop so queued fenced plans survive.
            if(!onWorkLoop)return -1;
            uint64_t bestAt=UINT64_MAX;
            for(unsigned i=0;i<MultiLayerState::kPlanSlots;++i) {
                const auto &candidate=ml->plans[i];
                if(candidate.hasRetryState() || mlIsLiveRequest(candidate.request) ||
                   mlIsQueuedSwap(candidate.request))continue;
                if(candidate.validatedAtUs<bestAt){bestAt=candidate.validatedAtUs;slot=int(i);}
            }
        }
        return slot;
    }
    void mlComputeValStateLocked(LayerCurState outLayers[native_dpu::kMaxLayers],uint32_t *outBg,int excludeSlot) const {
        const bool useNext=ml->inheritPendingLayers;
        for(unsigned l=0;l<native_dpu::kMaxLayers;++l)outLayers[l]=useNext?ml->nextLayerState[l]:ml->curLayerState[l];
        *outBg=useNext?ml->nextBackground:ml->curBackground;
        uint64_t lastSeq=0u;
        for(unsigned step=0;step<MultiLayerState::kPlanSlots;++step) {
            int best=-1;
            uint64_t bestSeq=UINT64_MAX;
            for(unsigned i=0;i<MultiLayerState::kPlanSlots;++i) {
                if(int(i)==excludeSlot)continue;
                if(ml->plans[i].valid && !ml->plans[i].terminalFailure &&
                   ml->plans[i].seq>lastSeq && ml->plans[i].seq<bestSeq) {
                    bestSeq=ml->plans[i].seq;
                    best=int(i);
                }
            }
            if(best<0)break;
            const ValidatedPlan &plan=ml->plans[best];
            if(plan.bgUpdated)*outBg=plan.background;
            for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
                const MultiLayerLayerPlan &lp=plan.layers[l];
                if(!lp.updated)continue;
                if(lp.active) {
                    outLayers[l]={true,lp.format,lp.transfer,
                        lp.ubwc.active?lp.ubwc.pixelPitch:lp.stride,lp.geom,lp.video,lp.ubwc};
                } else {
                    outLayers[l]={};
                }
            }
            lastSeq=bestSeq;
        }
    }
    bool mlStoreValidatedPlan(const OriginalLegacySwapRequest *request,const ValidatedPlan &plan,
                              bool onWorkLoop=false,bool insertAtHead=false,
                              uint64_t expectedValEpoch=0u,bool checkValEpoch=false,
                              bool checkVictim=false,int expectedExcludeSlot=-1,uint64_t expectedExcludeId=0u,
                              bool *outEpochStale=nullptr,uint64_t expectedLifeGen=0ull) {
        if(outEpochStale)*outEpochStale=false;
        if(!ml || !request)return false;
        if(expectedLifeGen && !isValidationCurrent(expectedLifeGen))return false;
        if(onWorkLoop)mlPruneStaleValidated();
        const uint64_t us=nowUs(),mt=mach_absolute_time();
        // B2: Snapshot legacy metadata strictly BEFORE acquiring interrupt-disabling mlLock()
        // so BackendGuard/backendWait() (IOSleep(1)) can NEVER execute while holding mlLock().
        struct LegacyValSnapshot {
            bool found;
            uint64_t atUs,atMach,traceReqId,retrySince,confirmedTime;
            uint8_t flags;
        } legacySnap={};
        uint64_t snapMetaEpoch=0ull;
        {
            BackendGuard guard(legacyValLock);
            snapMetaEpoch=__atomic_load_n(&legacyMetaEpoch,__ATOMIC_ACQUIRE);
            for(unsigned i=0;i<8;++i)if(validated[i]==request) {
                legacySnap.found=true;
                legacySnap.atUs=validatedAt[i];
                legacySnap.atMach=validatedAtMach[i];
                legacySnap.traceReqId=traceRequestIds[i];
                legacySnap.retrySince=validatedRetrySince[i];
                legacySnap.confirmedTime=validatedConfirmedTime[i];
                legacySnap.flags=validatedFlags[i];
                break;
            }
        }
        // M6: Serialize adoption/revalidation of a request with surviving legacy metadata
        // onto the work loop so concurrent work-loop retirement outcomes can never be concealed.
        if(!onWorkLoop && legacySnap.found)return false;
        const IOInterruptState st=mlLock();
        if(expectedLifeGen && !isValidationCurrent(expectedLifeGen)) {
            mlUnlock(st);
            return false;
        }
        if(!onWorkLoop && __atomic_load_n(&legacyMetaEpoch,__ATOMIC_ACQUIRE)!=snapMetaEpoch) {
            if(outEpochStale)*outEpochStale=true;
            mlUnlock(st);
            return false;
        }
        if(checkValEpoch && expectedValEpoch!=ml->valEpoch) {
            if(outEpochStale)*outEpochStale=true;
            mlUnlock(st);
            return false;
        }
        const int slot=mlFindTargetSlotLocked(request,onWorkLoop);
        if(slot<0){mlUnlock(st);return false;}
        const bool replacedOrEvicted=ml->plans[slot].valid;
        if(checkVictim) {
            const bool victimMatch=replacedOrEvicted
                ? (slot==expectedExcludeSlot && ml->plans[slot].planId==expectedExcludeId)
                : (expectedExcludeSlot<0);
            if(!victimMatch) {
                if(outEpochStale)*outEpochStale=true;
                mlUnlock(st);
                return false;
            }
        }
        ValidatedPlan stored=plan;
        stored.request=request;
        stored.validatedAtUs=us;
        stored.validatedAtMach=mt;
        stored.traceReqId=0;
        stored.planId=++ml->nextPlanId;
        // A matching address can be a revalidation or a recycled request.
        // Only the gated path can establish that the family still owns it.
        stored.retrySince=ml->plans[slot].request==request?ml->plans[slot].retrySince:0;
        stored.confirmedTime=ml->plans[slot].request==request?ml->plans[slot].confirmedTime:0;
        stored.terminalFailure=ml->plans[slot].request==request && ml->plans[slot].terminalFailure;
        stored.confirmedPendingRetire=ml->plans[slot].request==request && ml->plans[slot].confirmedPendingRetire;
        stored.gpuBypass=ml->plans[slot].request==request && ml->plans[slot].gpuBypass;
        stored.copyStatRecorded=ml->plans[slot].request==request && ml->plans[slot].copyStatRecorded;
        if(legacySnap.found) {
            if(onWorkLoop) {
                if(legacySnap.atUs)stored.validatedAtUs=legacySnap.atUs;
                if(legacySnap.atMach)stored.validatedAtMach=legacySnap.atMach;
                if(legacySnap.traceReqId)stored.traceReqId=legacySnap.traceReqId;
            }
            if(!stored.retrySince)stored.retrySince=legacySnap.retrySince;
            if(!stored.confirmedTime)stored.confirmedTime=legacySnap.confirmedTime;
            if(legacySnap.flags&kValFlagGpuBypass)stored.gpuBypass=true;
            if(legacySnap.flags&kValFlagCopyStat)stored.copyStatRecorded=true;
            if(legacySnap.flags&kValFlagConfirmedPendingRetire) {
                stored.confirmedPendingRetire=true;
                stored.terminalFailure=false;
                stored.retrySince=0;
            } else if((legacySnap.flags&kValFlagTerminalFailure) && !stored.confirmedPendingRetire) {
                stored.terminalFailure=true;
            }
        }
        if(stored.confirmedPendingRetire){stored.terminalFailure=false;stored.retrySince=0;}
        if(!onWorkLoop && stored.hasRetryState()){mlUnlock(st);return false;}
        if(insertAtHead) {
            uint64_t minSeq=UINT64_MAX;
            uint64_t maxSeq=0u;
            for(unsigned i=0;i<MultiLayerState::kPlanSlots;++i) {
                if(int(i)==slot || !ml->plans[i].valid)continue;
                if(ml->plans[i].seq<minSeq)minSeq=ml->plans[i].seq;
                if(ml->plans[i].seq>maxSeq)maxSeq=ml->plans[i].seq;
            }
            if(minSeq==UINT64_MAX) {
                stored.seq=++ml->nextPlanSeq;
            } else if(minSeq>1u) {
                stored.seq=minSeq-1u;
            } else {
                for(unsigned i=0;i<MultiLayerState::kPlanSlots;++i) {
                    if(int(i)!=slot && ml->plans[i].valid)++ml->plans[i].seq;
                }
                if(maxSeq+1u>ml->nextPlanSeq)ml->nextPlanSeq=maxSeq+1u;
                stored.seq=1u;
            }
        } else {
            stored.seq=++ml->nextPlanSeq;
        }
        stored.valid=true;
        ml->plans[slot]=stored;
        if(insertAtHead || replacedOrEvicted)mlSyncValidatedStateLocked();
        else {
            mlApplyPlanToValStateLocked(stored,true);
            ++ml->valEpoch;
        }
        mlUnlock(st);
        return true;
    }
    bool mlCacheValidation(const OriginalLegacySwapRequest *request,ValidatedPlan &plan,
                           uint64_t expectedValEpoch,bool checkVictim,int expectedExcludeSlot,
                           uint64_t expectedExcludeId,bool *outEpochStale=nullptr,uint64_t expectedLifeGen=0ull) {
        bool stale=false;
        if(mlStoreValidatedPlan(request,plan,false,false,expectedValEpoch,true,
                                checkVictim,expectedExcludeSlot,expectedExcludeId,&stale,expectedLifeGen))return true;
        if(stale){if(outEpochStale)*outEpochStale=true;return false;}
        if(expectedLifeGen && !isValidationCurrent(expectedLifeGen))return false;
        // A protected match or a full cache needs a family queue walk. Drop
        // the plan lock before taking the work-loop gate, then retry once.
        IOWorkLoop *loop=getWorkLoop();
        if(!loop)return false;
        struct CacheArgs {
            const ValidatedPlan *plan;
            uint64_t expectedValEpoch;
            bool checkVictim;
            int expectedExcludeSlot;
            uint64_t expectedExcludeId;
            uint64_t expectedLifeGen;
            bool stale;
        } args{&plan,expectedValEpoch,checkVictim,expectedExcludeSlot,expectedExcludeId,expectedLifeGen,false};
        plan.request=request;
        const IOReturn ret=loop->runAction([](OSObject *owner,void *arg,void *,void *,void *)->IOReturn {
            auto *d=static_cast<NativeLegacyDisplay *>(owner);
            auto *a=static_cast<CacheArgs *>(arg);
            return d->mlStoreValidatedPlan(a->plan->request,*a->plan,true,false,
                                           a->expectedValEpoch,true,
                                           a->checkVictim,a->expectedExcludeSlot,a->expectedExcludeId,
                                           &a->stale,a->expectedLifeGen)
                ?kIOReturnSuccess:kIOReturnNotReady;
        },this,&args);
        if(outEpochStale)*outEpochStale=args.stale;
        return ret==kIOReturnSuccess;
    }
    bool mlPickEvictionVictimOnLoop(const OriginalLegacySwapRequest *request,int *outSlot,uint64_t *outPlanId,
                                    uint64_t expectedLifeGen=0ull) {
        if(outSlot)*outSlot=-1;
        if(outPlanId)*outPlanId=0u;
        if(!ml || !request || (expectedLifeGen && !isValidationCurrent(expectedLifeGen)))return false;
        IOWorkLoop *loop=getWorkLoop();
        if(!loop)return false;
        struct VictimArgs {
            const OriginalLegacySwapRequest *req;
            uint64_t lifeGen;
            int slot;
            uint64_t planId;
            bool ok;
        } args={request,expectedLifeGen,-1,0u,false};
        auto pickAct=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
            auto *d=static_cast<NativeLegacyDisplay *>(owner);
            auto *a=static_cast<VictimArgs *>(a0);
            if(!d->ml || (a->lifeGen && !d->isValidationCurrent(a->lifeGen)))return kIOReturnAborted;
            d->mlPruneStaleValidated();
            const IOInterruptState st=d->mlLock();
            const int slot=d->mlFindTargetSlotLocked(a->req,true);
            if(slot>=0) {
                if(d->ml->plans[slot].valid && d->ml->plans[slot].request!=a->req) {
                    a->slot=slot;
                    a->planId=d->ml->plans[slot].planId;
                }
                a->ok=true;
            }
            d->mlUnlock(st);
            return a->ok?kIOReturnSuccess:kIOReturnNotReady;
        };
        (void)loop->runAction(pickAct,this,&args);
        if(args.ok) {
            if(outSlot)*outSlot=args.slot;
            if(outPlanId)*outPlanId=args.planId;
        }
        return args.ok;
    }
    bool mlCopyValidatedPlan(const OriginalLegacySwapRequest *request,ValidatedPlan *out) const {
        if(!ml || !request || !out)return false;
        const IOInterruptState st=mlLock();
        bool found=false;
        for(unsigned i=0;i<MultiLayerState::kPlanSlots;++i) {
            if(ml->plans[i].valid && ml->plans[i].request==request) {
                *out=ml->plans[i];
                found=true;
                break;
            }
        }
        mlUnlock(st);
        return found;
    }
    void mlSyncValidatedStateLocked() {
        mlComputeValStateLocked(ml->valLayerState,&ml->valBackground,-1);
        ++ml->valEpoch;
    }
    void mlSyncValidatedState() {
        if(!ml)return;
        const IOInterruptState st=mlLock();
        mlSyncValidatedStateLocked();
        mlUnlock(st);
    }
    bool mlIsQueuedSwap(const OriginalLegacySwapRequest *r) const {
        if(!r)return false;
        const OriginalLegacySwapRequest *node=pendingSwapRequest();
        for(unsigned hops=0;node && hops<64u;++hops) {
            if(node==r)return true;
            node=queuedAfter(node);
        }
        return false;
    }
    // On macOS activation removes the request from the queue. A saved pointer
    // never substitutes for the family's reference across a work-loop wait.
    bool familyOwnsDeferredSwap(const OriginalLegacySwapRequest *request) const {
        if(!ml)return true;
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
        if(ml->activeRequest==request)return familyCurrentSwap()==request;
#endif
        return mlIsQueuedSwap(request);
    }
    void discardLostSwap(const OriginalLegacySwapRequest *request) {
        if(ml->activeRequest==request)ml->activeRequest=nullptr;
        if(sleepParkKey.request==request)clearSleepParkDeadline();
        untake(request);
        removeValidated(request);
        mlSyncValidatedState();
    }
    void rememberFailedRetirement(const OriginalLegacySwapRequest *request) {
        if(!request)return;
        const bool owned=ml?(mlIsQueuedSwap(request) || familyOwnsDeferredSwap(request)):isQueuedRequest(request);
        if(!owned){removeValidated(request);return;}
        bool recordedInMl=false;
        if(ml) {
            // A priority head can prevent activation. Keep the original deadline
            // and fail this request as soon as the family lets us activate it,
            // without ever overwriting an already-confirmed presentation (M-new-7).
            const IOInterruptState st=mlLock();
            for(auto &plan:ml->plans) {
                if(plan.valid && plan.request==request) {
                    if(!plan.confirmedPendingRetire) {
                        plan.terminalFailure=true;
                        mlSyncValidatedStateLocked();
                    }
                    recordedInMl=true;
                    break;
                }
            }
            mlUnlock(st);
        }
        if(!recordedInMl) {
            // M-new-4 + M6: Covers both !ml and a promoted display where a pre-promotion legacy
            // request has no ValidatedPlan yet; record into its surviving legacy slot, advance
            // legacyMetaEpoch, then separately (never nested under legacyValLock, preserving B2)
            // reconcile with any concurrently published ML plan and bump ml->valEpoch.
            bool wroteLegacy=false;
            {
                BackendGuard guard(legacyValLock);
                for(unsigned i=0;i<8;++i) {
                    if(validated[i]==request) {
                        if((validatedFlags[i]&kValFlagConfirmedPendingRetire)==0u) {
                            validatedFlags[i]|=(kValFlagTerminalFailure|kValFlagObservedQueued);
                            __atomic_add_fetch(&legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
                            wroteLegacy=true;
                        }
                        break;
                    }
                }
            }
            if(wroteLegacy && ml) {
                const IOInterruptState st=mlLock();
                bool patched=false;
                for(auto &plan:ml->plans) {
                    if(plan.valid && plan.request==request) {
                        if(!plan.confirmedPendingRetire) {
                            plan.terminalFailure=true;
                            mlSyncValidatedStateLocked();
                        }
                        patched=true;
                        break;
                    }
                }
                if(!patched)++ml->valEpoch;
                mlUnlock(st);
            }
        }
    }
    void rememberConfirmedRetirement(const OriginalLegacySwapRequest *request,uint64_t confirmedTime) {
        if(!request)return;
        const bool owned=ml?(mlIsQueuedSwap(request) || familyOwnsDeferredSwap(request)):isQueuedRequest(request);
        if(!owned){removeValidated(request);return;}
        // M-new-7: Confirmed presentation supersedes any submission or sleep-park deadline.
        if(sleepParkKey.request==request)clearSleepParkDeadline();
        bool recordedInMl=false;
        if(ml) {
            const IOInterruptState st=mlLock();
            for(auto &plan:ml->plans) {
                if(plan.valid && plan.request==request) {
                    plan.confirmedPendingRetire=true;
                    plan.confirmedTime=confirmedTime;
                    plan.terminalFailure=false;
                    plan.retrySince=0;
                    mlSyncValidatedStateLocked();
                    recordedInMl=true;
                    break;
                }
            }
            mlUnlock(st);
        }
        if(!recordedInMl) {
            // M-new-4 + M6: Covers both !ml and a promoted display where a pre-promotion legacy
            // request has no ValidatedPlan yet; record into its surviving legacy slot, advance
            // legacyMetaEpoch, then separately (never nested under legacyValLock, preserving B2)
            // reconcile with any concurrently published ML plan and bump ml->valEpoch.
            bool wroteLegacy=false;
            {
                BackendGuard guard(legacyValLock);
                for(unsigned i=0;i<8;++i) {
                    if(validated[i]==request) {
                        validatedFlags[i]=(validatedFlags[i]&~kValFlagTerminalFailure)|kValFlagConfirmedPendingRetire|kValFlagObservedQueued;
                        validatedConfirmedTime[i]=confirmedTime;
                        validatedRetrySince[i]=0;
                        __atomic_add_fetch(&legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
                        wroteLegacy=true;
                        break;
                    }
                }
            }
            if(wroteLegacy && ml) {
                const IOInterruptState st=mlLock();
                bool patched=false;
                for(auto &plan:ml->plans) {
                    if(plan.valid && plan.request==request) {
                        plan.confirmedPendingRetire=true;
                        plan.confirmedTime=confirmedTime;
                        plan.terminalFailure=false;
                        plan.retrySince=0;
                        mlSyncValidatedStateLocked();
                        patched=true;
                        break;
                    }
                }
                if(!patched)++ml->valEpoch;
                mlUnlock(st);
            }
        }
    }
    void mlPruneStaleValidated() {
        if(!ml)return;
        const uint64_t now=nowUs();
        const IOInterruptState st=mlLock();
        bool pruned=false;
        const OriginalLegacySwapRequest *prunedFenceReq=nullptr;
        // Retry state belongs only to a queued or activated swap. A saved
        // address is a comparison key, never a node to follow after a drop.
        for(auto &plan:ml->plans) {
            if(!plan.valid)continue;
            if(plan.hasRetryState()) {
                if(!familyOwnsDeferredSwap(plan.request)){
                    if(plan.request==fenceFor)prunedFenceReq=plan.request;
                    plan={};pruned=true;
                }
                continue;
            }
            if(!plan.validatedAtUs || now<=plan.validatedAtUs+20000ull)continue;
            if(!mlIsLiveRequest(plan.request) && !mlIsQueuedSwap(plan.request)){
                if(plan.request==fenceFor)prunedFenceReq=plan.request;
                plan={};pruned=true;
            }
        }
        if(pruned)mlSyncValidatedStateLocked();
        mlUnlock(st);
        if(prunedFenceReq) {
            mlReleaseReservations();
            releaseAbandonedFenceLocked(prunedFenceReq);
        }
        // M-new-3: A promoted display can still have pre-promotion legacy validations to import;
        // never prune never-observed-queued legacy entries solely because they are not queued yet.
        const OriginalLegacySwapRequest *snap[8]={};
        uint64_t snapGen[8]={};
        uint64_t snapRetry[8]={};
        uint8_t snapFlags[8]={};
        {
            BackendGuard guard(legacyValLock);
            for(unsigned i=0;i<8;++i) {
                snap[i]=validated[i];
                snapGen[i]=validatedGen[i];
                snapRetry[i]=validatedRetrySince[i];
                snapFlags[i]=validatedFlags[i];
            }
        }
        constexpr uint8_t kOwnedFlags=kValFlagObservedQueued|kValFlagGpuBypass|kValFlagCopyStat|kValFlagTerminalFailure|kValFlagConfirmedPendingRetire;
        uint8_t deadMask=0u,seenMask=0u;
        for(unsigned i=0;i<8;++i) {
            if(!snap[i])continue;
            if(familyOwnsDeferredSwap(snap[i]) || isFamilyOwnedLegacyLocked(snap[i])) {
                seenMask|=(1u<<i);
            } else if(((snapFlags[i]&kOwnedFlags)!=0u) || (snapRetry[i]!=0ull)) {
                deadMask|=(1u<<i);
            }
        }
        if(deadMask || seenMask) {
            BackendGuard guard(legacyValLock);
            bool mutated=false;
            for(unsigned i=0;i<8;++i) {
                if(validated[i]!=snap[i] || validatedGen[i]!=snapGen[i])continue;
                if(seenMask&(1u<<i)) {
                    validatedFlags[i]|=kValFlagObservedQueued;
                } else if(deadMask&(1u<<i)) {
                    validated[i]=nullptr;
                    validatedRetrySince[i]=0;
                    validatedFlags[i]=0;
                    validatedAt[i]=0;
                    validatedAtMach[i]=0;
                    traceRequestIds[i]=0;
                    validatedGen[i]=0;
                    validatedConfirmedTime[i]=0;
                    mutated=true;
                }
            }
            if(mutated)__atomic_add_fetch(&legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
        }
        for(unsigned i=0;i<8;++i) {
            if(deadMask&(1u<<i)) {
                if(gpuBypassRequest==snap[i])gpuBypassRequest=nullptr;
                releaseAbandonedFenceLocked(snap[i]);
            }
        }
        if(gpuBypassRequest && !familyOwnsDeferredSwap(gpuBypassRequest) && !isFamilyOwnedLegacyLocked(gpuBypassRequest))
            gpuBypassRequest=nullptr;
    }
    void mlReleaseReservations(bool notifyBackend=true) {
        if(!ml)return;
        const bool had=(ml->reservedSlotMask!=0u);
        const uint64_t resGen=ml->reservedBackendGen;
        ml->reservedSlotMask=0u;
        if(had) {
            // Atomically replace pending keys with live protection on success,
            // or drop them when a wait is preempted or canceled.
            publishProtectedScanoutState();
        }
        if(!notifyBackend) {
            ml->reservedBackendGen=0ull;
            return;
        }
        if(!had && !resGen)return;
        const ActiveDpuBackend b=loadActiveDpuBackend();
        if(b.contended)return;
        ml->reservedBackendGen=0ull;
        if(backendActive && b.gen==backendStartedGen && (!resGen || b.gen==resGen) &&
           nativeDpuBackendHasV2(b.ops) && b.ops->reserveScanout) {
            b.ops->reserveScanout(b.ops->context,nullptr,0u);
        }
    }
    void resetMultiLayerStateFields() {
        if(!ml)return;
        const IOInterruptState st=mlLock();
        for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
            ml->shownSlots[l]=-1;
            ml->pendingSlots[l]=-1;
            ml->stagedSlots[l]=-1;
            ml->curLayerState[l]={};
            ml->nextLayerState[l]={};
        }
        ml->curBackground=0u;
        ml->nextBackground=0u;
        ml->inheritPendingLayers=false;
        gopHasCopiedDesktop=false;
        ml->gopHasCopiedDesktop=false;
        ++ml->valEpoch;
        mlUnlock(st);
        ml->reservedSlotMask=0u;
        ml->allocatingSlotMask=0u;
        ml->pendingHasCounter=false;
        ml->pendingActiveCount=0u;
        ml->pendingFullReplacement=false;
        ml->activeRequest=nullptr;
        ml->latchCanceled=false;
    }
    void resetMultiLayerOnCancel() {
        if(!ml)return;
        mlReleaseReservations();
        const IOInterruptState st=mlLock();
        for(unsigned i=0;i<MultiLayerState::kPlanSlots;++i)ml->plans[i]={};
        for(unsigned l=0;l<native_dpu::kMaxLayers;++l)ml->valLayerState[l]=ml->curLayerState[l];
        ml->valBackground=ml->curBackground;
        ml->inheritPendingLayers=false;
        ++ml->valEpoch;
        mlUnlock(st);
        for(unsigned l=0;l<native_dpu::kMaxLayers;++l){ml->pendingSlots[l]=-1;ml->stagedSlots[l]=-1;}
        ml->allocatingSlotMask=0u;
        ml->pendingHasCounter=false;
        ml->pendingActiveCount=0u;
        ml->pendingFullReplacement=false;
        ml->activeRequest=nullptr;
        ml->latchCanceled=false;
    }
    bool isSlotPinned(int k) const {
        if(k==shownSlot || k==pendingSlot || k==stagedSlot || snapshotPin.isPinnedSlot(k) ||
           (k>=0 && k<int(kProtectedScanoutSlots) && (unconfirmedSlotMask&(1u<<unsigned(k)))))return true;
        if(!ml)return false;
        for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
            if(k==ml->shownSlots[l] || k==ml->pendingSlots[l] || k==ml->stagedSlots[l])return true;
        }
        if(k>=0 && k<int(MultiLayerState::kMaxSlots) && ((ml->allocatingSlotMask | ml->reservedSlotMask) & (1u<<unsigned(k))))return true;
        return false;
    }
    IOMemoryMap *mdpMap=nullptr;
    volatile uint32_t *mdp=nullptr;
    uint64_t *directPages=nullptr;
    IOTimerEventSource *latchTimer=nullptr;
    IOTimerEventSource *wakeTimer=nullptr;
    const OriginalLegacySwapRequest *latchRequest=nullptr;
    uint64_t latchStart=0,directClock=0,lastConfirmedLatchUs=0,obsValidatedUs=0;
    uint64_t pendingFlipSubmitUs=0,pendingContentHash=0,prevConfirmedHash=0;
    uint32_t pendingObs5FrameId=0,pendingFenceWaitUs=0,lastFenceWaitUs=0,obsContentGen=0;
    uint8_t pendingDigestFlags=0;
    bool hasPrevConfirmedHash=false;
    unsigned lastConfirmedHz=0;
    bool phase1=false;
    void obsPath(unsigned path) {
        if(phase1){Phase1Write update;obsSet(8,path);obsInc(25+path);}
    }
    void confirmObservedLatch(uint64_t now) {
        const unsigned rate=vsyncHz?vsyncHz:native_legacy_refresh_hz();
        const unsigned hz=rate<=240?rate:0;
        obsSet(15,hz);
        if(!lastConfirmedLatchUs)obsInc(31);
        else if(!hz || !lastConfirmedHz)obsInc(18);
        else if(hz!=lastConfirmedHz)obsInc(32);
        else if(now<=lastConfirmedLatchUs)obsInc(33);
        else if(!obsValidatedUs)obsInc(34);
        else if(obsValidatedUs>lastConfirmedLatchUs && obsValidatedUs-lastConfirmedLatchUs>=50000)
            obsInc(17); // No validated request for at least 50 ms between these confirmations.
        else {
            const uint64_t dt=now-lastConfirmedLatchUs, scaled=dt*hz;
            const unsigned bin=scaled<=1000000?0:scaled<=1500000?1:scaled<=2000000?2:
                scaled<=2500000?3:scaled<=3000000?4:scaled<=4000000?5:6;
            obsInc(19+bin);obsInc(10);obsInc(11,dt);
            if(dt>obsGet(12))obsSet(12,dt);
            if(bin>=2)obsInc(13);
            if(bin>=4)obsInc(14);
        }
        lastConfirmedLatchUs=now;lastConfirmedHz=hz;
    }
    int shownSlot=-1,pendingSlot=-1,stagedSlot=-1;
    uint32_t shownStride=0,stagedStride=0;
    // M4.8 Component A: 3-stage direct-scanout pipeline (Stage 1 shownSlot, Stage 2 pendingSlot/latchRequest,
    // Stage 3 stagedSlot/stagedRequest pre-mapped, pre-fenced, and pre-digested in parallel with Stage 2 latch wait).
    struct Taken { const OriginalLegacySwapRequest *request; uint64_t seq; };
    Taken takenSwaps[8];   // no initializer: zero-allocated by IOKit, cleared in startDirect/cancelSwapsAfterTimeout/stop
    uint64_t takeSeq=0;
    uint64_t take(const OriginalLegacySwapRequest *request) {
        for(const Taken &t:takenSwaps)if(t.request==request)return t.seq;
        auto nextSeq=[&]() -> uint64_t {
            uint64_t s=++takeSeq;
            if(!s)s=++takeSeq;
            return s;
        };
        for(Taken &t:takenSwaps)if(!t.request){t={request,nextSeq()};return t.seq;}
        takenSwaps[0]={request,nextSeq()};return takenSwaps[0].seq;
    }
    void untake(const OriginalLegacySwapRequest *request) {
        for(Taken &t:takenSwaps)if(t.request==request)t={};
    }
    uint64_t seqOf(const OriginalLegacySwapRequest *request) const {
        for(const Taken &t:takenSwaps)if(request && t.request==request)return t.seq;
        return 0;
    }
    const OriginalLegacySwapRequest *firstUntaken() const {
        for(const OriginalLegacySwapRequest *r=pendingSwapRequest();r;r=queuedAfter(r)) {
            if(!seqOf(r))return r;
        }
        return nullptr;
    }
    // A new display must not reset another display's outstanding snapshot or swap history.
    native_display::ScanReturn scanReturn;
    native_display::SnapshotPin snapshotPin;
    static inline const char scanBlank=0;
    void noteScanTaken(const OriginalLegacySwapRequest *request,const void *page) {
        if(!request || seqOf(request))return;
        const uint64_t seq=take(request);
        scanReturn.taken(seq,page);
    }
    int scanSlotOf(const void *page) const {
        if(!page || page==&scanBlank)return -1;
        const DirectSlot *pool=mlSlotPoolConst();
        const unsigned count=mlSlotCount();
        for(unsigned k=0;k<count;++k)if(pool[k].memory==page)return int(k);
        return -1;
    }
    const char *scanReach(int entry) {
        const unsigned count=mlSlotCount();
        if(entry<0 || entry>=int(count))return nullptr;
        const DirectSlot *pool=mlSlotPoolConst();
        if(!ml && !directBoot && mdp && pool[entry].iova && displayMmioReady()) {
            const DisplayMmioGuard mmioGuard;
            if(mmioGuard.entered() && mdp[(kVig[0]+0x14)/4]==pool[entry].iova)
                return "VIG0 active IOVA scans the page";
        }
        if(entry==shownSlot)return "shownSlot scans the page";
        if(entry==pendingSlot)return "pendingSlot armed for latch";
        if(entry==stagedSlot)return "stagedSlot pre-staged for flip";
        if(ml) {
            for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
                if(entry==ml->shownSlots[l])return "shownSlots scans the page";
                if(entry==ml->pendingSlots[l])return "pendingSlots armed for latch";
                if(entry==ml->stagedSlots[l])return "stagedSlots pre-staged for flip";
            }
        }
        return nullptr;
    }
    void scanOverlap(const char *why,int entry,uint64_t seq) {
        const uint32_t ovl=__atomic_fetch_add(&native_legacy_scan_return[2],1u,__ATOMIC_RELAXED);
        if(ovl<16u) {
            IOLog("NativeLegacyDisplay: scan return overlap #%u: %s (slot=%d seq=%llu shown=%d pending=%d staged=%d boot=%d)\n",
                  ovl+1,why,entry,(unsigned long long)seq,shownSlot,pendingSlot,stagedSlot,directBoot?1:0);
        }
    }
    void scanReturnRetired(const OriginalLegacySwapRequest *request) {
        const uint64_t seq=seqOf(request);
        if(!seq)return;
        const void *back=scanReturn.retired(seq);
        untake(request);
        if(!back || back==&scanBlank)return;
        __atomic_fetch_add(&native_legacy_scan_return[1],1u,__ATOMIC_RELAXED);
        __atomic_fetch_add(&native_legacy_scan_return[0],1u,__ATOMIC_RELAXED);
        const int entry=scanSlotOf(back);
        if(const char *why=scanReach(entry))scanOverlap(why,entry,seq);
    }
    // Keep the first successful fence snapshot for this request across pending and busy polls.
    struct E1Snapshot {
        bool valid;
        uint32_t globalTarget,surfTarget[2];
        uint64_t startUs,surfReadyUs,globalReadyUs;
        uint16_t flags;
        uint32_t fenceWaitUs;
    };
    const OriginalLegacySwapRequest *fenceFor=nullptr;
    uint32_t fenceTarget=0,fenceTarget1=0;
    uint64_t fenceSince=0;
    bool fenceCaptured=false,fenceSlow=false;
    native_dpu::FetchLayout lastBackendLayout={};
    bool hasBackendLayout=false;
    bool backendActive=false;
    bool gopSurfaceFence=false,gopDirectPipeline=false,gopFenceIrq=false,gopTimedPresent=false,timedKickDeferred=false;
    bool e1HaveSurf=false,fenceWatchArmed=false;
    uint32_t e1SurfTarget[2]={0,0},e1SurfEpoch=0;
    uint64_t e1StartUs=0,e1SurfReadyUs=0,e1GlobalReadyUs=0;
    uint16_t e1Flags=0;
    E1Snapshot pendingE1,stagedE1;   // no initializers: zero-allocated by IOKit, explicitly assigned/cleared
    const OriginalLegacySwapRequest *stagedRequest=nullptr;
    bool stagedReady=false;
    uint64_t stagedContentHash=0;
    uint32_t stagedObs5FrameId=0,stagedFenceWaitUs=0;
    uint8_t stagedDigestFlags=0;
    void clearStaged() {
        const bool hadStaged=(stagedSlot>=0);
        stagedRequest=nullptr;stagedSlot=-1;stagedStride=0;stagedReady=false;stagedE1={};
        if(ml)ml->stagedSlots[0]=-1;
        stagedSubmission=stagedGeneration=0;
        stagedContentHash=0;stagedObs5FrameId=0;stagedFenceWaitUs=0;stagedDigestFlags=0;
        if(hadStaged)publishProtectedScanoutState();
    }
    void disarmFenceWatch() {
        if(fenceWatchArmed) {
            fenceWatchArmed=false;
            if(&native_adreno_disarm_display_watch)native_adreno_disarm_display_watch();
        }
    }
    IOTimerEventSource *fenceTimer=nullptr;
    IOInterruptEventSource *fenceWakeSource=nullptr;
    uint64_t fenceWakeOwnerId; // no initializer: zero-allocated by IOKit
    bool directOn=false,directBoot=true;
    IOInterruptEventSource *vblankWakeSource; // no initializer: zero-allocated by IOKit
    uint64_t vblankRegistration() const {return __atomic_load_n(&vblankOwnerId,__ATOMIC_ACQUIRE);}
    static void hwVblankFired(OSObject *owner,IOInterruptEventSource *,int) {
        static_cast<NativeLegacyDisplay *>(owner)->hwVblankTick();
    }
    void hwVblankTick() {
        const uint64_t id=vblankRegistration();
        if(!id || id!=__atomic_load_n(&gVblankOwner,__ATOMIC_ACQUIRE))return;
        hwVblankWatchdogMisses=0;
        const uint64_t hwTs=(&sheng_dpu_vblank_last_abs)?sheng_dpu_vblank_last_abs():0;
        const uint64_t now=hwTs?hwTs:mach_absolute_time();
        if(gopVsyncPll)vsyncPllAnchor=now;
        if(latchRequest || backendBootConfirmPending || backendFlipDeferred){if(latchTimer)latchTimer->cancelTimeout();suspendedPollArmed=false;latchTimerDeadlineAbs=0;latchCoarseWake=false;latchTick();}
        if(vsyncArmed && vsyncWanted() && vsyncTimer) {
            native_legacy_vsync_notify(this,now,mach_continuous_time(),vsyncInterval);
            native_legacy_vsync_observed(1,vsyncHz);
            vsyncNext=now+vsyncInterval;
            // Keep software timer strictly as a 25 ms watchdog fallback while HW VBlank drives vsync.
            uint64_t wd=0;nanoseconds_to_absolutetime(25000000ull,&wd);
            vsyncTimer->wakeAtTime(now+wd);
            if(timedKickDeferred){timedKickDeferred=false;kickSwapQueue();}
        } else if(vsyncArmed && !vsyncWanted()) {
            vsyncArmed=false;
            if(vsyncTimer)vsyncTimer->cancelTimeout();
            native_legacy_vsync_observed(2,vsyncHz);
            if(timedKickDeferred && !latchRequest){timedKickDeferred=false;kickSwapQueue();}
        } else if(timedKickDeferred && !latchRequest) {
            timedKickDeferred=false;
            kickSwapQueue();
        }
        if(!vsyncWanted() && !latchRequest && !timedKickDeferred)armVblankFor(id,false);
    }
    static constexpr uint32_t kVig[2]={0x4000,0x6000},kCtlFlush=0x15018,kBootIova=0xb8000000U,kBootStride=0x2fa0;
    static void fenceWakeFired(OSObject *owner,IOInterruptEventSource *,int) {
        auto *d=static_cast<NativeLegacyDisplay *>(owner);
        const uint64_t id=__atomic_load_n(&d->fenceWakeOwnerId,__ATOMIC_ACQUIRE);
        if(!id || id!=__atomic_load_n(&gFenceWakeOwner,__ATOMIC_ACQUIRE))return;
        d->fenceTick(true);
    }
    bool presentNotDue(const OriginalLegacySwapRequest *request) {
        if(!gopTimedPresent || !request || !vsyncInterval || (!vsyncArmed && !latchRequest))return false;
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
        uint64_t requested=0;
        memcpy(&requested,reinterpret_cast<const unsigned char *>(request)+kRequestSwapInfoA,sizeof(requested));
        if(!requested)return false;
        uint64_t horizon=0;nanoseconds_to_absolutetime(1000000000ull,&horizon);
        const uint64_t nowCont=mach_continuous_time();
        const uint64_t nowAbs=mach_absolute_time();
        const uint64_t effPeriod=measuredPeriod?measuredPeriod:vsyncInterval;
        const native_timed_present::Clock clock={nowAbs,nowCont,vsyncPllAnchor,effPeriod,horizon,validatedMachAt(request),false,measuredPeriod!=0};
        const auto d=native_timed_present::decide(requested,clock);
        if(d==native_timed_present::Decision::LatchupBroken) {
            __atomic_fetch_add(&native_legacy_latchup_broken,1ull,__ATOMIC_RELAXED);
        }
        if(native_timed_present::due(d))return false;
        timedKickDeferred=true;
        (void)armVblankFor(vblankRegistration(),true);
        return true;
#else
        (void)request;
        return false;
#endif
    }
    bool startProducerSync(uint64_t expectedGen=0) {
        const uint64_t wantGen=expectedGen?expectedGen:__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE);
        IOWorkLoop *loop=getWorkLoop();
        IOTimerEventSource *cand=loop?IOTimerEventSource::timerEventSource(this,&NativeLegacyDisplay::fenceFired):nullptr;
        if(!cand || loop->addEventSource(cand)!=kIOReturnSuccess){OSSafeReleaseNULL(cand);return false;}
        unsigned sfMode=1;PE_parse_boot_argn("gop-surface-fence",&sfMode,sizeof(sfMode));
        struct SyncInstallArgs { IOTimerEventSource *timer; uint64_t expectedGen; bool sf; bool ok; } args={cand,wantGen,sfMode!=0,false};
        auto installAct=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
            auto *d=static_cast<NativeLegacyDisplay *>(owner);
            auto *a=static_cast<SyncInstallArgs *>(a0);
            const uint32_t life=__atomic_load_n(&d->lifecycleState,__ATOMIC_ACQUIRE);
            if((life!=kLifeStarting && life!=kLifeActive) ||
               (a->expectedGen && __atomic_load_n(&d->startupGen,__ATOMIC_ACQUIRE)!=a->expectedGen) ||
               (d->primary && !d->isBlankIntentAuthorized()) || d->fenceTimer)
                return kIOReturnAborted;
            d->fenceTimer=a->timer;
            d->gopSurfaceFence=a->sf;
            d->producerReady=true;
            if(d->pendingSwapRequest()){d->pendingQueueKick=true;d->ensurePendingConfirmArmed();}
            a->ok=true;
            return kIOReturnSuccess;
        };
        (void)loop->runAction(installAct,this,&args);
        if(!args.ok) {
            loop->removeEventSource(cand);
            OSSafeReleaseNULL(cand);
            return false;
        }
        return true;
    }
    uint32_t desiredDirectLayers() const {
        unsigned mode=0;PE_parse_boot_argn("dpu-scanout",&mode,sizeof(mode));
        if(mode<2 || !&native_ufs_dpu_map || !&native_ufs_dpu_state || !(native_ufs_dpu_state>>31) || !primary)return 1u;
        const ActiveDpuBackend backend=loadActiveDpuBackend();
        return backendLayerCount(backend.ops);
    }
    static unsigned backendLayerCount(const NativeDpuBackendOps *ops) {
        if(!ops || !(ops->capabilities & native_dpu::kCapMultiLayer))return 1u;
        unsigned dpuLayers=0;
        const bool hasDpuLayersArg=PE_parse_boot_argn("dpu-layers",&dpuLayers,sizeof(dpuLayers));
        if(!hasDpuLayersArg)dpuLayers=nativeDpuBackendDefaultLayers(ops);
        if(dpuLayers>native_dpu::kMaxLayers)dpuLayers=native_dpu::kMaxLayers;
        if(nativeDpuBackendHasV2(ops) && ops->defaultMaxLayers && dpuLayers>ops->defaultMaxLayers)
            dpuLayers=ops->defaultMaxLayers;
        if(dpuLayers<1u)dpuLayers=1u;
        return dpuLayers;
    }
    void publishInitialLayerProperties() {
        const uint32_t layers=desiredDirectLayers();
        if(layers>1u) {
            OSDictionary *dict=OSDictionary::withCapacity(1);
            OSNumber *count=OSNumber::withNumber(uint64_t(layers),32);
            if(dict && count && dict->setObject("MaxNumLayers",count))setProperty("IOMFBNumLayers",dict);
            OSSafeReleaseNULL(count);OSSafeReleaseNULL(dict);
            setProperty("IOMFBDisableFlip",kOSBooleanTrue);
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
            setProperty("CursorPlane",1ULL,32);
#endif
            if(&native_dpu_ubwc_ready && native_dpu_ubwc_ready()) {
                constexpr uint64_t kMaxComp=64ULL<<20;
                setProperty("IOMFBMaxCompressedSizeInBytes",kMaxComp,64);
                setProperty("IOMFBCompressionSupport",1ULL,32);
                setProperty("IOMFBAsyncRGBCompressionSupport",0ULL,32);
            }
        } else {
            publishOneLayer();
        }
    }
    bool mlSupportsPlan(const ValidatedPlan &plan) const {
        for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
            const auto &layer=plan.layers[l];
            if(!layer.active)continue;
            if(l>=ml->maxLayers || (layer.video.enabled() && !ml->yuvEnabled) ||
               (layer.format==native_dpu::kFmtRgba16f && !ml->fp16Enabled) ||
               (layer.format==native_dpu::kFmtL10r && !ml->tenBitEnabled))return false;
        }
        return true;
    }
    void mlSetGopHasCopiedDesktop(bool copied) {
        gopHasCopiedDesktop=copied;
        if(!ml)return;
        const IOInterruptState st=mlLock();
        if(ml->gopHasCopiedDesktop!=copied) {
            ml->gopHasCopiedDesktop=copied;
            ++ml->valEpoch;
        }
        mlUnlock(st);
    }
    static inline uint8_t configuredHalfCopyTransfer(uint32_t halfMode) {
        return halfMode==NGP_RGBA16F_ENCODED ? 0u : 1u;
    }
    static bool mlPlanCopyRepresentable(const ValidatedPlan &plan,bool requireSurface=true,
                                        uint8_t halfCopyTransfer=1u,bool gopCopiedDesktop=false) {
        if((plan.background & 0x00ffffffu)!=0u)return false;
        if(plan.blank)return !gopCopiedDesktop || plan.layers[0].updated;
        if(plan.activeMask!=1u)return false;
        const auto &l0=plan.layers[0];
        if(!l0.active || !l0.updated)return false;
        if(requireSurface && !l0.surface)return false;
        if(l0.video.enabled() || l0.ubwc.active)return false;
        if(!nativeScanoutFormat(l0.format,l0.planes))return false;
        if(nativeHalf(l0.format,l0.planes))return l0.transfer==halfCopyTransfer;
        return l0.transfer==0u;
    }
    LayerCurState legacyLayerState(int slot,uint32_t stride) {
        // Only full-screen 1:1 BGRA reaches the legacy direct path. Verify
        // the retained surface still describes the fetch we actually armed.
        if(slot<0 || unsigned(slot)>=kDirectSlots || !stride)return {};
        const auto &s=directSlots[slot];
        OSObject *surface=s.surface;
        if(!surface || !surface->metaCast("IOSurface") || !s.memory ||
           native_legacy_surface_descriptor(surface)!=s.memory)return {};
        uint32_t w=0,h=0;getDisplayDimensions(&w,&h);
        const uint32_t format=native_legacy_surface_format(surface);
        const uint64_t pitch=nativeSurfaceStride(surface);
        if(!nativeBgra(format,native_legacy_surface_planes(surface)) ||
           native_legacy_surface_width(surface)<w || native_legacy_surface_height(surface)<h ||
           !native_legacy_surface_bounds(w,h,pitch,native_legacy_surface_allocation(surface),s.memory->getLength()) ||
           (s.compMemory?pitch>stride:pitch!=stride) || (s.ubwc.active && stride!=s.ubwc.pixelPitch))return {};
        native_dpu::LayerDesc layer={};
        layer.format=format;
        layer.stride=stride;
        layer.geom={0,0,w,h,0,0,w,h};
        layer.ubwc=s.ubwc;
        if(!layerExtentValid(s,layer))return {};
        return {true,format,0,stride,layer.geom,{},s.ubwc};
    }
    void maybeInitMultiLayer(const NativeDpuBackendOps *ops,RetiringBacking *outEvicted=nullptr,unsigned *outEvictedCount=nullptr) {
        if(outEvictedCount)*outEvictedCount=0u;
        if(!backendActive || !ops)return;
        const unsigned layers=directPagesCap>=native_dpu::kMaxSlotPages?backendLayerCount(ops):1u;
        if(!ml && layers==1u){publishSingleLayerFallback();return;}
        const uint64_t caps=ops->capabilities;
        const uint64_t ubwc=caps&(native_dpu::kCapUbwcDirect|native_dpu::kCapUbwcCompanion);
        const bool compression=ubwc && &native_dpu_ubwc_ready && native_dpu_ubwc_ready();
        const uint32_t slotMask=nativeDpuBackendSlotMask(ops,layers>1u);
        const bool yuvEn=(caps & native_dpu::kCapYuvNv12P010) && nativeYuvPlaneBindingsPresent();
        const bool fp16En=(caps & native_dpu::kCapFp16Rgha)!=0;
        const bool tenBitEn=(caps & native_dpu::kCap10BitL10r)!=0;
        if(!ml) {
            auto *state=static_cast<MultiLayerState *>(IOMallocZero(sizeof(MultiLayerState)));
            if(!state || !(state->planLock=IOSimpleLockAlloc())) {
                if(state)IOFree(state,sizeof(MultiLayerState));
                publishSingleLayerFallback();return;
            }
            // Deferred startup can promote a display with a live legacy frame.
            // Initialize all capability fields before release-publishing ml.
            state->maxLayers=layers;
            state->slotMask=slotMask;
            state->active=(layers>1u);
            state->ubwcEnabled=compression;
            state->ubwcCaps=ubwc;
            state->yuvEnabled=yuvEn;
            state->fp16Enabled=fp16En;
            state->tenBitEnabled=tenBitEn;
            state->backendActiveSnap=backendActive;
            state->backendStartedGenSnap=backendStartedGen;
            state->directPagesCapSnap=directPagesCap;
            state->gopHasCopiedDesktop=gopHasCopiedDesktop;
            state->valEpoch=1u;
            state->curLayerState[0]=legacyLayerState(shownSlot,shownStride);
            state->nextLayerState[0]=pendingSlot>=0?legacyLayerState(pendingSlot,pendingStride):state->curLayerState[0];
            state->valLayerState[0]=state->nextLayerState[0];
            if((shownSlot>=0 && !state->curLayerState[0].active) ||
               (pendingSlot>=0 && !state->nextLayerState[0].active))state->requiredUpdates=1u;
            for(unsigned k=0;k<kDirectSlots;++k) {
                state->slots[k]=directSlots[k];
                directSlots[k]={};
            }
            for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
                state->shownSlots[l]=l?-1:shownSlot;
                state->pendingSlots[l]=l?-1:pendingSlot;
                state->stagedSlots[l]=l?-1:stagedSlot;
            }
            __atomic_store_n(&ml,state,__ATOMIC_RELEASE);
        } else {
            mlReleaseReservations(false);
            const IOInterruptState st=mlLock();
            ml->maxLayers=layers;
            ml->slotMask=slotMask;
            __atomic_store_n(&ml->active,layers>1u,__ATOMIC_RELEASE);
            ml->ubwcEnabled=compression;
            ml->ubwcCaps=ubwc;
            ml->yuvEnabled=yuvEn;
            ml->fp16Enabled=fp16En;
            ml->tenBitEnabled=tenBitEn;
            mlSyncCapabilitySnapshotLocked();
            for(auto &plan:ml->plans)if(plan.valid)plan.incompatible=!mlSupportsPlan(plan);
            ++ml->valEpoch;
            mlUnlock(st);
        }
        ml->haveFrameCounter=false;
        for(auto &mapping:ml->fenceMappings)mapping={};
        // Keep hardware and snapshot pins even outside the new slot mask.
        // Never carry an unpinned translation over to a new activation.
        unsigned evictedCount=0u;
        for(unsigned k=0;k<mlSlotCount();++k) {
            auto &slot=ml->slots[k];
            if(!slot.surface || isSlotPinned(int(k)))continue;
            withdrawSlotAnchor(displayId,k,slot.anchorPhysical);
            mlClearSlotAnchor(k);
            RetiringBacking bk=slot.backing();
            slot={};
            if(outEvicted && outEvictedCount && evictedCount<kProtectedScanoutSlots) {
                outEvicted[evictedCount++]=bk;
            } else {
                bk.release();
            }
        }
        if(outEvictedCount)*outEvictedCount=evictedCount;
        publishMultiLayerProperties();
    }
    void releaseDirectResources() {
        mdp=nullptr;
        OSSafeReleaseNULL(mdpMap);
        if(directPages)IOFreeData(directPages,size_t(directPagesCap)*sizeof(uint64_t));
        directPages=nullptr;
        directPagesCap=0;
        mlSyncCapabilitySnapshot();
    }
    void startDirectInitLocked(bool preCheckedAwake=false,bool preCheckedAwakeVal=false,uint64_t preCheckedEpoch=0ull) {
        if(!unconfirmedSlotMask){backendOwned=false;backendStartedGen=0;}
        lastFlipUsedBackend=false;lastFlipBackendGen=0;
        latchUsedBackend=false;latchBackendGen=0;backendConfirmSuspended=false;
        pendingQueueKick=(pendingSwapRequest()!=nullptr);bootPreFilledBlack=false;
        confirmedBootWakeCycle=0ull;latchTimerDeadlineAbs=0;
        backendStartDeferred=false;bootCallerResuming=false;
        for(unsigned k=0;k<kDirectSlots;++k) {
            if(directSlots[k].surface && directSlots[k].anchorPhysical)
                publishSlotAnchor(displayId,k,directSlots[k].anchorPhysical);
        }
        clearBackendFlip();clearBootConfirm();
        // Establish actual hardware readiness on the work loop without fabricating
        // displayAwakeConfirmed=true while asleep or calling backend->start() while gated.
        if(&sheng_system_sleeping && __atomic_load_n(&sheng_system_sleeping,__ATOMIC_ACQUIRE)!=0u) {
            displayAwakeConfirmed=false;
        } else if(&sheng_display_standby_mmio_ready) {
            displayAwakeConfirmed=displayMmioReady();
        } else if(!panelPowerOff && !standbyRequested && isBlankIntentAuthorized()) {
            bool physOff=false;
            bool wakeRetry=false;
            uint64_t curEpoch=0ull;
            {
                BackendGuard guard(gBlankIntentLock);
                physOff=gPhysicalStandbyOff || gStandbyEntryPending;
                wakeRetry=__atomic_load_n(&notifyOnlyWakePending,__ATOMIC_ACQUIRE) &&
                    !gStandbyEntryPending && !gBlankIntentStandbyOff;
                curEpoch=__atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE);
            }
            if(!&sheng_display_standby_wait_awake && &sheng_display_standby_notify && physOff) {
                displayAwakeConfirmed=false;
                if(!wakeRetry)standbyRequested=true;
            } else if(preCheckedAwake && curEpoch==preCheckedEpoch && !systemSleepingNow()) {
                displayAwakeConfirmed=preCheckedAwakeVal;
                if(preCheckedAwakeVal) {
                    BackendGuard guard(gBlankIntentLock);
                    if(ownsBlankIntentLocked() && !gStandbyEntryPending && !gBlankIntentStandbyOff) {
                        gPhysicalStandbyOff=false;
                        __atomic_store_n(&notifyOnlyWakePending,false,__ATOMIC_RELEASE);
                    }
                }
            } else {
                displayAwakeConfirmed=(waitDisplayAwake()==WakeStatus::Ready);
            }
        } else {
            displayAwakeConfirmed=false;
        }
        bool needBackendStart=false;
        {
            const ActiveDpuBackend b=loadActiveDpuBackend();
            if(b.contended) {
                backendStartDeferred=true;
            } else if(b.ops && b.ops->start) {
                if(!panelPowerOff && !standbyRequested && displayMmioReady() && isBlankIntentAuthorized()) {
                    needBackendStart=true;
                } else {
                    backendStartDeferred=true;
                }
            }
        }
        if(needBackendStart)(void)ensureBackendStarted();
        if(!backendActive && !backendStartDeferred)reconcileUnavailableBackendLocked();
    }
    void startDirect(uint64_t expectedGen=0) {
        if(mdpMap || directPages || latchTimer)return;
        const uint64_t wantGen=expectedGen?expectedGen:__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE);
        auto fallbackOnFailure=[&]() {
            if(__atomic_load_n(&ml,__ATOMIC_ACQUIRE) || backendActive) {
                if(IOWorkLoop *loop=getWorkLoop()) {
                    loop->runAction([](OSObject *owner,void *,void *,void *,void *) -> IOReturn {
                        static_cast<NativeLegacyDisplay *>(owner)->reconcileUnavailableBackendLocked();
                        return kIOReturnSuccess;
                    },this);
                    return;
                }
                reconcileUnavailableBackendLocked();
                return;
            }
            publishSingleLayerFallback();
        };
        unsigned mode=0;PE_parse_boot_argn("dpu-scanout",&mode,sizeof(mode));
        if(mode<2 || !&native_ufs_dpu_map || !&native_ufs_dpu_state || !(native_ufs_dpu_state>>31) || !primary) {
            fallbackOnFailure();return;
        }
        IODeviceMemory *memory=IODeviceMemory::withRange(0xae01000,0x8f000);
        IOMemoryMap *candMap=memory?memory->map(kIOMapAnywhere|kIOMapInhibitCache):nullptr;
        if(memory)memory->release();
        // Registration can follow startup. Size the scratch array for any future activation.
        const uint32_t wantPages=native_dpu::kMaxSlotPages;
        uint64_t *candPages=static_cast<uint64_t *>(IOMallocData(size_t(wantPages)*sizeof(uint64_t)));
        IOWorkLoop *loop=getWorkLoop();
        IOTimerEventSource *candLatch=loop?IOTimerEventSource::timerEventSource(this,&NativeLegacyDisplay::latchFired):nullptr;
        IOLock *slock=ensureSnapshotLock();
        if(!candMap || !candPages || !candLatch || !slock) {
            OSSafeReleaseNULL(candLatch);
            OSSafeReleaseNULL(candMap);
            if(candPages)IOFreeData(candPages,size_t(wantPages)*sizeof(uint64_t));
            fallbackOnFailure();return;
        }
        unsigned pipeMode=1;PE_parse_boot_argn("gop-direct-pipeline",&pipeMode,sizeof(pipeMode));
        unsigned irqMode=1;PE_parse_boot_argn("gop-fence-irq",&irqMode,sizeof(irqMode));
        IOInterruptEventSource *candFenceWake=(irqMode && &native_adreno_register_display_wake)
            ? IOInterruptEventSource::interruptEventSource(this,&NativeLegacyDisplay::fenceWakeFired)
            : nullptr;
        bool addedFenceWake=false;
        if(candFenceWake) {
            if(loop->addEventSource(candFenceWake)==kIOReturnSuccess)addedFenceWake=true;
            else OSSafeReleaseNULL(candFenceWake);
        }
        // B6/B7: When running off-gate on wait_awake-only builds, invoke runPhysicalWakeOffGate()
        // BEFORE acquiring workLoop gate so wake-time registry replacement cannot deadlock with ops->stop()
        // and any concurrent PM-off serializes on gPhysicalWakeInFlight.
        bool preCheckedAwake=false,preCheckedAwakeVal=false;
        uint64_t preCheckedEpoch=0ull;
        if(!&sheng_display_standby_mmio_ready && &sheng_display_standby_wait_awake &&
           canDispatchPmCallbacks() &&
           !systemSleepingNow() && isBlankIntentAuthorized()) {
            bool canPreCheck=false;
            {
                BackendGuard guard(gBlankIntentLock);
                if(ownsBlankIntentLocked() && !gStandbyEntryPending && !gBlankIntentStandbyOff) {
                    preCheckedEpoch=__atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE);
                    canPreCheck=true;
                }
            }
            if(canPreCheck) {
                preCheckedAwake=runPhysicalWakeOffGate(wantGen,preCheckedEpoch,&preCheckedAwakeVal);
            }
        }
        struct DirectInstallArgs {
            IOMemoryMap *map;
            uint64_t *pages;
            uint32_t pagesCap;
            IOTimerEventSource *latch;
            IOInterruptEventSource *fenceWake;
            uint64_t expectedGen;
            bool pipeOn;
            bool irqOn;
            bool preCheckedAwake;
            bool preCheckedAwakeVal;
            uint64_t preCheckedEpoch;
            bool ok;
            bool tookFenceWake;
        } args={candMap,candPages,wantPages,candLatch,candFenceWake,wantGen,pipeMode!=0,irqMode!=0,preCheckedAwake,preCheckedAwakeVal,preCheckedEpoch,false,false};
        // M6: Run direct installation and b.ops->start() strictly OUTSIDE gSnapshotLock
        // so provider callbacks cannot deadlock re-entering native_legacy_direct_snapshot().
        if(loop->addEventSource(candLatch)==kIOReturnSuccess) {
            auto initAct=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
                auto *d=static_cast<NativeLegacyDisplay *>(owner);
                auto *a=static_cast<DirectInstallArgs *>(a0);
                const uint32_t life=__atomic_load_n(&d->lifecycleState,__ATOMIC_ACQUIRE);
                if((life!=kLifeStarting && life!=kLifeActive) ||
                   (a->expectedGen && __atomic_load_n(&d->startupGen,__ATOMIC_ACQUIRE)!=a->expectedGen) ||
                   !d->isBlankIntentAuthorized() ||
                   d->mdpMap || d->directPages || d->latchTimer)
                    return kIOReturnAborted;
                d->mdpMap=a->map;
                d->mdp=reinterpret_cast<volatile uint32_t *>(a->map->getVirtualAddress());
                d->directPages=a->pages;
                d->directPagesCap=a->pagesCap;
                d->mlSyncCapabilitySnapshot();
                d->latchTimer=a->latch;
                d->startDirectInitLocked(a->preCheckedAwake,a->preCheckedAwakeVal,a->preCheckedEpoch);
                d->gopDirectPipeline=a->pipeOn;
                d->gopFenceIrq=a->irqOn;
                d->scanReturn.reset();
                d->snapshotPin={};
                for(auto &t:d->takenSwaps)t={};
                d->takeSeq=0;
                d->clearStaged();
                d->pendingE1={};
                d->latchCoarseWake=false;
                native_legacy_e1_stats[0]=d->gopSurfaceFence?1ull:0ull;
                if(a->fenceWake && !d->fenceWakeSource) {
                    a->fenceWake->enable();
                    const uint64_t fwId=installFenceWake(a->fenceWake);
                    if(fwId) {
                        d->fenceWakeSource=a->fenceWake;
                        __atomic_store_n(&d->fenceWakeOwnerId,fwId,__ATOMIC_RELEASE);
                        a->tookFenceWake=true;
                    } else {
                        a->fenceWake->disable();
                    }
                }
                d->directOn=true;
                if(d->pendingQueueKick || d->backendStartDeferred ||
                   __atomic_load_n(&d->notifyOnlyWakePending,__ATOMIC_ACQUIRE))
                    d->ensurePendingConfirmArmed();
                a->ok=true;
                return kIOReturnSuccess;
            };
            (void)loop->runAction(initAct,this,&args);
            if(!args.ok) {
                loop->removeEventSource(candLatch);
            } else {
                // Brief gSnapshotLock acquisition ONLY for gDirectDisplay pointer publication.
                IOLockLock(slock);
                const uint32_t life=__atomic_load_n(&lifecycleState,__ATOMIC_ACQUIRE);
                if((life==kLifeStarting || life==kLifeActive) &&
                   (!wantGen || __atomic_load_n(&startupGen,__ATOMIC_ACQUIRE)==wantGen) &&
                   isBlankIntentAuthorized()) {
                    gDirectDisplayClosing=false;
                    __atomic_add_fetch(&gDirectDisplayGen,1ull,__ATOMIC_ACQ_REL);
                    __atomic_store_n(&gDirectDisplay,this,__ATOMIC_RELEASE);
                }
                IOLockUnlock(slock);
            }
        }
        if(addedFenceWake && !args.tookFenceWake) {
            loop->removeEventSource(candFenceWake);
            OSSafeReleaseNULL(candFenceWake);
        }
        if(!args.ok) {
            OSSafeReleaseNULL(candLatch);
            OSSafeReleaseNULL(candMap);
            IOFreeData(candPages,size_t(wantPages)*sizeof(uint64_t));
            fallbackOnFailure();
        }
    }
    static constexpr uint64_t kSleepReplaceTimeoutNs=100000000ull;
    static constexpr uint64_t kPostWakeRetryNs=10000000ull;
    bool sleepReplaceAuthorized(uint32_t gen=0) const {
        if(!sleepReplaceActive || !activeSleepReplaceGen)return false;
        if(gen && gen!=activeSleepReplaceGen)return false;
        if(&sheng_display_standby_clocks_gated && sheng_display_standby_clocks_gated())return false;
        return &sheng_display_standby_sleep_replace_gen &&
               sheng_display_standby_sleep_replace_gen()==activeSleepReplaceGen;
    }
    bool displayMmioReadyForActiveOp() {
        if(&sheng_display_standby_clocks_gated && sheng_display_standby_clocks_gated())return false;
        if(sleepReplaceActive && activeSleepReplaceGen!=0u)
            return sleepReplaceAuthorized(activeSleepReplaceGen);
        return displayMmioReady();
    }
    bool linearCtlFlushPending() const {
        if(!mdp)return false;
        const DisplayMmioGuard mmioGuard;
        if(!mmioGuard.entered())return true;
        return (mdp[kCtlFlush/4]&0x3)!=0;
    }
    void tryRefreshWakeFrameConfirmed(bool fromBootReplace,uint64_t capturedCycle) {
        if(fromBootReplace && sleepReplaceActive)return;
        if(!fromBootReplace && (panelPowerOff || __atomic_load_n(&gPanelBlanked,__ATOMIC_ACQUIRE)))return;
        if(!capturedCycle)return;
        recordConfirmedWakeStateForCycle(capturedCycle,!fromBootReplace);
    }
    static bool hasConfirmedWakeFrameForGen(const NativeLegacyDisplay *d,uint32_t wakeGen,bool requireReal=false) {
        if(!d || !wakeGen)return false;
        return queryConfirmedWakeState(wakeGen,requireReal);
    }
    // Reconcile the swap queue and fence watch after an internal pre-sleep/post-wake replacement
    // or already-black shortcut completes (M2/B2). Caller must have cleared sleepReplaceActive.
    void reconcileQueueAfterReplaceLocked(bool allowKick,bool kickNow) {
        if(sleepReplaceActive)return;
        if(latchRequest || backendFlipDeferred || backendBootConfirmPending ||
           gpuRequest || snapshotPin.hasDeferredRetire()) {
            ensurePendingConfirmArmed();
            return;
        }
        transferred=false;
        timedKickDeferred=false;
        const OriginalLegacySwapRequest *head=pendingSwapRequest();
        if(fenceFor && (!directOn || !head || fenceFor!=head)) {
            releaseFenceForRequest(fenceFor);
        }
        if(!head) {
            pendingQueueKick=false;
            clearSleepParkDeadline();
            return;
        }
        if(!allowKick || !canTimerKickNow()) {
            pendingQueueKick=true;
            if(systemSleepingNow())stampSleepParkDeadline(head);
            ensurePendingConfirmArmed();
            return;
        }
        clearSleepParkDeadline();
        if(fenceFor==head) {
            pendingQueueKick=true;
            if(fenceTimer)fenceTimer->setTimeoutUS(200);
            else ensurePendingConfirmArmed();
            return;
        }
        if(kickNow) {
            pendingQueueKick=false;
            kickSwapQueue();
        } else {
            pendingQueueKick=true;
            ensurePendingConfirmArmed();
        }
    }
    void ensureRecoveryTimerArmedLocked() {
        if(sleepReplaceActive || !postWakeReplaceRequired || panelPowerOff)return;
        if(backendBootConfirmPending || latchRequest) {
            ensurePendingConfirmArmed();
            return;
        }
        if(backendFlipDeferred && backendFlipBoot) {
            if(displayMmioReady())armBackendFlipRetryPreserving();
            else {backendConfirmSuspended=true;armSuspendedConfirmPoll();}
            return;
        }
        armSuspendedConfirmPoll();
    }
    void rearmDeferredOrRecoveryLocked(bool allowFlipRetry) {
        if(sleepReplaceActive)return;
        if(backendFlipDeferred) {
            if(backendFlipRequest && backendFlipRequest!=pendingSwapRequest()) {
                const OriginalLegacySwapRequest *req=backendFlipRequest;
                const uint64_t since=backendFlipSince;
                if(mlIsQueuedSwap(req) || isQueuedRequest(req))reslotSince(req,since);
                clearBackendFlip();
                untake(req);
                if(!mlIsQueuedSwap(req) && !isQueuedRequest(req))removeValidated(req);
                if(!latchRequest && !backendBootConfirmPending && !gpuRequest && !snapshotPin.hasDeferredRetire())
                    transferred=false;
                if(postWakeReplaceRequired && !panelPowerOff)ensureRecoveryTimerArmedLocked();
                else parkPendingKickIfWork();
                return;
            }
            if(backendFlipExpired(mach_absolute_time())) {
                const OriginalLegacySwapRequest *req=backendFlipRequest;
                const bool wasBoot=backendFlipBoot;
                const BootCaller caller=backendFlipBootCaller;
                const uint64_t cycle=backendFlipWakeCycle;
                clearBackendFlip();
                if(req) {
                    failUnshownSwap(req,false,false);
                    if(postWakeReplaceRequired && !panelPowerOff)ensureRecoveryTimerArmedLocked();
                } else if(wasBoot && caller!=BootCaller::None && caller!=BootCaller::Teardown) {
                    finishInternalPostWakeReplace(false,false,cycle);
                } else if(!latchRequest && !backendBootConfirmPending && !gpuRequest && !snapshotPin.hasDeferredRetire()) {
                    transferred=false;
                }
                return;
            }
            if(!backendFlipBoot && postWakeReplaceRequired) {
                ensureRecoveryTimerArmedLocked();
                return;
            }
            if(allowFlipRetry && !panelPowerOff && displayMmioReady())armBackendFlipRetryPreserving();
            else {backendConfirmSuspended=true;armSuspendedConfirmPoll();}
            return;
        }
        if(latchRequest && !backendFlipDeferred) {
            if(allowFlipRetry && !panelPowerOff && displayMmioReady())armLatchTimer(false);
            else {backendConfirmSuspended=true;armSuspendedConfirmPoll();}
            return;
        }
        if(postWakeReplaceRequired && !panelPowerOff) {
            ensureRecoveryTimerArmedLocked();
            return;
        }
        ensurePendingConfirmArmed();
    }
    void settleSupersededPostWakeAttemptLocked() {
        if(!postWakeAttemptInFlight)return;
        postWakeAttemptInFlight=false;
        postWakeAttemptWakeCycle=0ull;
        __atomic_fetch_add(&native_legacy_sleep_stats[5],1ull,__ATOMIC_RELAXED);
    }
    void finishInternalPostWakeReplace(bool confirmed,bool kickNow,uint64_t confirmedCycle,bool reuseExisting=false) {
        if(sleepReplaceActive)return;
        const bool hadAttempt=postWakeAttemptInFlight;
        postWakeAttemptInFlight=false;
        postWakeAttemptWakeCycle=0ull;
        const uint64_t curCycle=captureWakeDisplayCycle();
        const bool cycleCurrent=reuseExisting || (confirmedCycle!=0ull && confirmedCycle==curCycle);
        if(confirmed && cycleCurrent) {
            hasBackendLayout=false;
            sleepRecoveryNeeded=false;
            postWakeReplaceRequired=false;
            postWakeReplaceRetryAfter=0;
            tryRefreshWakeFrameConfirmed(true,confirmedCycle);
            if(hadAttempt)__atomic_fetch_add(&native_legacy_sleep_stats[4],1ull,__ATOMIC_RELAXED);
            reconcileQueueAfterReplaceLocked(true,kickNow);
            return;
        }
        if(confirmed && !cycleCurrent) {
            // Hardware latch settled for an older wake cycle; keep the newer cycle's
            // postWakeReplaceRequired active with immediate retry and rearm recovery.
            hasBackendLayout=false;
            postWakeReplaceRetryAfter=0;
            if(hadAttempt)__atomic_fetch_add(&native_legacy_sleep_stats[5],1ull,__ATOMIC_RELAXED);
            if(!latchRequest && !backendFlipDeferred && !backendBootConfirmPending &&
               !gpuRequest && !snapshotPin.hasDeferredRetire()) {
                transferred=false;
            }
            rearmDeferredOrRecoveryLocked(true);
            return;
        }
        if(hadAttempt) {
            uint64_t delta=0;nanoseconds_to_absolutetime(kPostWakeRetryNs,&delta);
            postWakeReplaceRetryAfter=mach_absolute_time()+delta;
            __atomic_fetch_add(&native_legacy_sleep_stats[5],1ull,__ATOMIC_RELAXED);
        }
        if(!latchRequest && !backendFlipDeferred && !backendBootConfirmPending &&
           !gpuRequest && !snapshotPin.hasDeferredRetire()) {
            transferred=false;
        }
        rearmDeferredOrRecoveryLocked(true);
    }
    bool bootBlackAlreadyConfirmedLocked() {
        return bootScanoutCurrent() && !bootScanoutUncertain && bootPreFilledBlack &&
               __atomic_load_n(&gBootContentOwner,__ATOMIC_ACQUIRE)==displayId &&
               !backendBootConfirmPending && !latchRequest && !backendFlipDeferred && !unconfirmedSlotMask;
    }
    bool fillBootBlackLocked() {
        PE_Video video={};
        uint32_t w=0,h=0;getDisplayDimensions(&w,&h);
        if(PE_current_console(&video) || video.v_baseAddr!=bootMapping->getPhysicalAddress() ||
           video.v_width!=w || video.v_height!=h || video.v_depth!=32 || video.v_rotate ||
           !native_legacy_surface_bounds(w,h,video.v_rowBytes,bootMapping->getLength(),bootMapping->getLength()))
            return false;
        if(!native_legacy_fill_pixels(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),
            bootMapping->getLength(),video.v_rowBytes,w,h,0xff000000U))
            return false;
        __asm__ volatile("dsb sy" ::: "memory");
        recordBootWrite();
        mlSetGopHasCopiedDesktop(false);
        confirmedBootWakeCycle=0ull;
        bootPreFilledBlack=true;
        shadowValid=false;
        return true;
    }
    // Single work-loop step for async post-wake replacement when note_system_wake_recovery ran
    // before DISP_CC clocks became ready. Leaves postWakeReplaceRequired set until latch confirms.
    bool stepPostWakeReplaceLocked() {
        if(!postWakeReplaceRequired || sleepReplaceActive || panelPowerOff)return false;
        if(!directOn || !primary || !bootMapping || !logicalPmReady())return false;
        if(!isBlankIntentAuthorized()) {
            postWakeReplaceRequired=false;
            postWakeReplaceRetryAfter=0;
            settleSupersededPostWakeAttemptLocked();
            return false;
        }
        if(!displayMmioReady() || snapshotPin.active()) {
            ensureRecoveryTimerArmedLocked();
            return true;
        }
        if(backendBootConfirmPending || latchRequest) {
            ensureRecoveryTimerArmedLocked();
            return true;
        }
        if(backendFlipDeferred && backendFlipBoot) {
            ensureRecoveryTimerArmedLocked();
            return true;
        }
        const uint64_t now=mach_absolute_time();
        if(postWakeReplaceRetryAfter && now<postWakeReplaceRetryAfter) {
            ensureRecoveryTimerArmedLocked();
            return true;
        }
        BootWrite write;
        if(!write.claim(displayId)){ensureRecoveryTimerArmedLocked();return true;}
        if(!isBlankIntentAuthorized()) {
            write.release();
            postWakeReplaceRequired=false;
            postWakeReplaceRetryAfter=0;
            settleSupersededPostWakeAttemptLocked();
            return false;
        }
        const uint64_t attemptCycle=captureWakeDisplayCycle();
        if(bootBlackAlreadyConfirmedLocked()) {
            settleSupersededPostWakeAttemptLocked();
            __atomic_fetch_add(&native_legacy_sleep_stats[3],1ull,__ATOMIC_RELAXED);
            hasBackendLayout=false;
            sleepRecoveryNeeded=false;
            postWakeReplaceRequired=false;
            postWakeReplaceRetryAfter=0;
            tryRefreshWakeFrameConfirmed(true,confirmedBootWakeCycle);
            __atomic_fetch_add(&native_legacy_sleep_stats[4],1ull,__ATOMIC_RELAXED);
            write.release();
            reconcileQueueAfterReplaceLocked(true,false);
            return false;
        }
        if(bootPreFilledBlack && __atomic_load_n(&gBootContentOwner,__ATOMIC_ACQUIRE)!=displayId) {
            bootPreFilledBlack=false;
            shadowValid=false;
        }
        if(!bootPreFilledBlack && !fillBootBlackLocked()) {
            uint64_t delta=0;nanoseconds_to_absolutetime(kPostWakeRetryNs,&delta);
            postWakeReplaceRetryAfter=now+delta;
            __atomic_fetch_add(&native_legacy_sleep_stats[3],1ull,__ATOMIC_RELAXED);
            __atomic_fetch_add(&native_legacy_sleep_stats[5],1ull,__ATOMIC_RELAXED);
            ensureRecoveryTimerArmedLocked();
            return true;
        }
        if(backendFlipDeferred && !backendFlipBoot) {
            if(backendFlipRequest){reslotSince(backendFlipRequest,backendFlipSince);untake(backendFlipRequest);}
            clearBackendFlip(true);
        }
        if(stagedRequest) {
            const OriginalLegacySwapRequest *sr=stagedRequest;
            releaseFenceForRequest(sr);
            untake(sr);
            clearStaged();
        }
        const BootCaller caller=ml?BootCaller::Recovery:BootCaller::Blank;
        settleSupersededPostWakeAttemptLocked();
        bool reusedExisting=false;
        const BootTransition bt=directToBoot(nullptr,caller,attemptCycle,&reusedExisting);
        __atomic_fetch_add(&native_legacy_sleep_stats[3],1ull,__ATOMIC_RELAXED);
        if(bt==BootTransition::Confirmed) {
            const bool cycleCurrent=reusedExisting || (attemptCycle!=0ull && attemptCycle==captureWakeDisplayCycle());
            hasBackendLayout=false;
            postWakeAttemptInFlight=false;
            postWakeAttemptWakeCycle=0ull;
            if(cycleCurrent) {
                sleepRecoveryNeeded=false;
                postWakeReplaceRequired=false;
                postWakeReplaceRetryAfter=0;
                tryRefreshWakeFrameConfirmed(true,reusedExisting?confirmedBootWakeCycle:attemptCycle);
                __atomic_fetch_add(&native_legacy_sleep_stats[4],1ull,__ATOMIC_RELAXED);
                write.release();
                reconcileQueueAfterReplaceLocked(true,false);
                return false;
            }
            postWakeReplaceRetryAfter=0;
            __atomic_fetch_add(&native_legacy_sleep_stats[5],1ull,__ATOMIC_RELAXED);
            write.release();
            rearmDeferredOrRecoveryLocked(true);
            return true;
        }
        if(bt==BootTransition::Deferred) {
            postWakeAttemptInFlight=true;
            postWakeAttemptWakeCycle=attemptCycle;
            transferred=true;
            postWakeReplaceRetryAfter=0;
            return true;
        }
        uint64_t delta=0;nanoseconds_to_absolutetime(kPostWakeRetryNs,&delta);
        postWakeReplaceRetryAfter=now+delta;
        __atomic_fetch_add(&native_legacy_sleep_stats[5],1ull,__ATOMIC_RELAXED);
        ensureRecoveryTimerArmedLocked();
        return true;
    }
    bool runBootBlackReplace(uint32_t gen,bool isPreSleep,bool requirePostWake=false,uint64_t expectedWakeCycle=0ull,uint64_t expectedDisplayGen=0ull) {
        auto checkPreSleepAuth=[&]() -> bool {
            if(&sheng_display_standby_clocks_gated && sheng_display_standby_clocks_gated())return false;
            return gen!=0 && &sheng_display_standby_sleep_replace_gen &&
                   sheng_display_standby_sleep_replace_gen()==gen;
        };
        if(isPreSleep && !checkPreSleepAuth())return false;
        IOWorkLoop *loop=getWorkLoop();
        auto runOnLoop=[&](IOWorkLoop::Action action,void *ctx) -> IOReturn {
            if(loop)return loop->runAction(action,this,ctx);
            return action(this,ctx,nullptr,nullptr,nullptr);
        };
        BootWrite write;
        struct State {
            uint32_t gen=0;
            bool isPreSleep=false;
            bool requirePostWake=false;
            uint64_t expectedWakeCycle=0;
            uint64_t expectedDisplayGen=0;
            bool begun=false;
            bool alreadyDone=false;
            bool staleCycle=false;
            bool superseded=false;
            bool submitted=false;
            bool confirmed=false;
            bool failed=false;
            bool inheritedConfirm=false;
            BootWrite *write=nullptr;
            uint64_t deadline=0;
            uint64_t wakeCycle=0;
            uint64_t inheritedCycle=0;
            uint64_t submittedBootSeq=0;
        } st={gen,isPreSleep,requirePostWake,expectedWakeCycle,expectedDisplayGen,false,false,false,false,false,false,false,false,&write,0,0,0,0};
        uint64_t budgetAbs=0;
        nanoseconds_to_absolutetime(kSleepReplaceTimeoutNs,&budgetAbs);
        st.deadline=mach_absolute_time()+budgetAbs;

        auto beginAct=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
            auto *d=static_cast<NativeLegacyDisplay *>(owner);
            auto *s=static_cast<State *>(a0);
            if(s->expectedDisplayGen && __atomic_load_n(&gDirectDisplayGen,__ATOMIC_ACQUIRE)!=s->expectedDisplayGen) {
                s->failed=true;
                return kIOReturnSuccess;
            }
            if(!s->isPreSleep) {
                if(s->expectedWakeCycle && captureWakeDisplayCycle()!=s->expectedWakeCycle) {
                    s->staleCycle=true;
                    if(d->postWakeReplaceRequired && !d->panelPowerOff && !d->sleepReplaceActive)
                        d->ensureRecoveryTimerArmedLocked();
                    return kIOReturnSuccess;
                }
                if(s->requirePostWake && !d->postWakeReplaceRequired) {
                    s->alreadyDone=true;
                    return kIOReturnSuccess;
                }
            }
            auto checkBeginAuth=[&]() -> bool {
                if(d->isStoppingOrStopped() || !d->isBlankIntentAuthorized())return false;
                if(s->expectedDisplayGen && __atomic_load_n(&gDirectDisplayGen,__ATOMIC_ACQUIRE)!=s->expectedDisplayGen)return false;
                return s->isPreSleep
                    ? (s->gen!=0 &&
                       (!&sheng_display_standby_clocks_gated || !sheng_display_standby_clocks_gated()) &&
                       &sheng_display_standby_sleep_replace_gen &&
                       sheng_display_standby_sleep_replace_gen()==s->gen)
                    : (!d->panelPowerOff && d->displayMmioReady());
            };
            if(!d->isBlankIntentAuthorized()) {
                d->postWakeReplaceRequired=false;
                d->postWakeReplaceRetryAfter=0;
                d->settleSupersededPostWakeAttemptLocked();
                s->failed=true;
                return kIOReturnSuccess;
            }
            if(!checkBeginAuth() || mach_absolute_time()>=s->deadline || !d->directOn || !d->primary || !d->bootMapping || !d->logicalPmReady() ||
               d->sleepReplaceActive || d->snapshotPin.active()) {
                if(s->isPreSleep)d->sleepRecoveryNeeded=true;
                __atomic_fetch_add(&native_legacy_sleep_stats[s->isPreSleep?0:3],1ull,__ATOMIC_RELAXED);
                __atomic_fetch_add(&native_legacy_sleep_stats[s->isPreSleep?2:5],1ull,__ATOMIC_RELAXED);
                if(!s->isPreSleep && d->postWakeReplaceRequired && !d->panelPowerOff && !d->sleepReplaceActive)
                    d->rearmDeferredOrRecoveryLocked(true);
                s->failed=true;
                return kIOReturnSuccess;
            }
            if(s->isPreSleep && d->backendStartDeferred && !d->backendActive && d->backendOwned) {
                d->sleepRecoveryNeeded=true;
                __atomic_fetch_add(&native_legacy_sleep_stats[0],1ull,__ATOMIC_RELAXED);
                __atomic_fetch_add(&native_legacy_sleep_stats[2],1ull,__ATOMIC_RELAXED);
                s->failed=true;
                return kIOReturnSuccess;
            }
            __atomic_fetch_add(&native_legacy_sleep_stats[s->isPreSleep?0:3],1ull,__ATOMIC_RELAXED);
            d->sleepReplaceActive=true;
            d->activeSleepReplaceGen=s->isPreSleep?s->gen:0u;
            if(s->isPreSleep)advanceWakeDisplayCycle(false,0u);
            s->wakeCycle=captureWakeDisplayCycle();
            if(!s->write->claim(d->displayId)) {
                if(s->isPreSleep)d->sleepRecoveryNeeded=true;
                d->sleepReplaceActive=false;
                d->activeSleepReplaceGen=0u;
                if(!s->isPreSleep && d->postWakeReplaceRequired && !d->panelPowerOff)
                    d->rearmDeferredOrRecoveryLocked(true);
                __atomic_fetch_add(&native_legacy_sleep_stats[s->isPreSleep?2:5],1ull,__ATOMIC_RELAXED);
                s->failed=true;
                return kIOReturnSuccess;
            }
            if(!d->isBlankIntentAuthorized()) {
                s->write->release();
                d->sleepReplaceActive=false;
                d->activeSleepReplaceGen=0u;
                d->postWakeReplaceRequired=false;
                d->postWakeReplaceRetryAfter=0;
                d->settleSupersededPostWakeAttemptLocked();
                __atomic_fetch_add(&native_legacy_sleep_stats[s->isPreSleep?2:5],1ull,__ATOMIC_RELAXED);
                s->failed=true;
                return kIOReturnSuccess;
            }
            if(d->bootBlackAlreadyConfirmedLocked()) {
                s->write->release();
                if(!checkBeginAuth() || mach_absolute_time()>=s->deadline) {
                    d->sleepReplaceActive=false;
                    d->activeSleepReplaceGen=0u;
                    if(s->isPreSleep)d->sleepRecoveryNeeded=true;
                    else if(d->postWakeReplaceRequired && !d->panelPowerOff)d->rearmDeferredOrRecoveryLocked(true);
                    __atomic_fetch_add(&native_legacy_sleep_stats[s->isPreSleep?2:5],1ull,__ATOMIC_RELAXED);
                    s->failed=true;
                    return kIOReturnSuccess;
                }
                if(d->stagedRequest) {
                    const OriginalLegacySwapRequest *sr=d->stagedRequest;
                    d->releaseFenceForRequest(sr);
                    d->untake(sr);
                    d->clearStaged();
                }
                d->hasBackendLayout=false;
                d->sleepRecoveryNeeded=false;
                d->postWakeReplaceRequired=false;
                d->postWakeReplaceRetryAfter=0;
                d->settleSupersededPostWakeAttemptLocked();
                d->sleepReplaceActive=false;
                d->activeSleepReplaceGen=0u;
                if(!s->isPreSleep)d->tryRefreshWakeFrameConfirmed(true,d->confirmedBootWakeCycle);
                else d->needsFullRedrawAfterWake=true;
                d->reconcileQueueAfterReplaceLocked(!s->isPreSleep,false);
                __atomic_fetch_add(&native_legacy_sleep_stats[s->isPreSleep?1:4],1ull,__ATOMIC_RELAXED);
                s->alreadyDone=true;
                return kIOReturnSuccess;
            }
            if(!d->fillBootBlackLocked()) {
                s->write->release();
                if(s->isPreSleep)d->sleepRecoveryNeeded=true;
                d->sleepReplaceActive=false;
                d->activeSleepReplaceGen=0u;
                if(!s->isPreSleep && d->postWakeReplaceRequired && !d->panelPowerOff)
                    d->rearmDeferredOrRecoveryLocked(true);
                __atomic_fetch_add(&native_legacy_sleep_stats[s->isPreSleep?2:5],1ull,__ATOMIC_RELAXED);
                s->failed=true;
                return kIOReturnSuccess;
            }
            // Synchronous transaction now owns any in-flight async replacement attempt (N-m1).
            d->settleSupersededPostWakeAttemptLocked();
            if(d->latchTimer)d->latchTimer->cancelTimeout();
            if(d->fenceTimer)d->fenceTimer->cancelTimeout();
            d->suspendedPollArmed=false;
            d->latchTimerDeadlineAbs=0;
            d->deferContinuationKick=false;
            s->begun=true;
            return kIOReturnSuccess;
        };
        runOnLoop(beginAct,&st);
        if(st.alreadyDone || st.staleCycle)return true;
        if(st.failed || !st.begun)return false;

        auto stepAct=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
            auto *d=static_cast<NativeLegacyDisplay *>(owner);
            auto *s=static_cast<State *>(a0);
            auto checkStepAuth=[&]() -> bool {
                if(d->isStoppingOrStopped() || !d->isBlankIntentAuthorized())return false;
                if(s->expectedDisplayGen && __atomic_load_n(&gDirectDisplayGen,__ATOMIC_ACQUIRE)!=s->expectedDisplayGen)return false;
                return s->isPreSleep ? d->sleepReplaceAuthorized(s->gen) : (!d->panelPowerOff && d->displayMmioReady());
            };
            if(!s->isPreSleep && s->wakeCycle && captureWakeDisplayCycle()!=s->wakeCycle) {
                s->superseded=true;
                s->failed=true;
                return kIOReturnSuccess;
            }
            auto bootSubmissionConfirmed=[&](uint64_t expectedSub) -> bool {
                if(!expectedSub || d->bootScanoutUncertain)return false;
                const uint64_t seq=lockRetiringKeys();
                const bool ok=!__atomic_load_n(&gRoutingDetached,__ATOMIC_ACQUIRE) &&
                    d->directBoot && d->bootSubmission==expectedSub &&
                    expectedSub==__atomic_load_n(&gScanoutSubmission,__ATOMIC_ACQUIRE) &&
                    gConfirmedSubmission==expectedSub &&
                    !gRetiringSlotMask && !__atomic_load_n(&gPendingSubmitSlotMask,__ATOMIC_RELAXED) &&
                    !__atomic_load_n(&gProtectedSlotLiveMask,__ATOMIC_RELAXED);
                unlockRetiringKeys(seq);
                return ok;
            };
            if(!checkStepAuth() || mach_absolute_time()>=s->deadline) { s->failed=true; return kIOReturnSuccess; }
            if(d->backendBootConfirmPending) {
                if(s->submitted && d->bootSubmission!=s->submittedBootSeq) {
                    s->failed=true;
                    return kIOReturnSuccess;
                }
                const bool wasInherited=!s->submitted;
                const uint64_t expectedSub=s->submitted?s->submittedBootSeq:d->bootSubmission;
                const uint64_t origCycle=d->bootConfirmWakeCycle;
                bool term=false;
                const bool confirmed=d->pollBootConfirmOnce(term);
                if(!checkStepAuth() || mach_absolute_time()>=s->deadline) { s->failed=true; return kIOReturnSuccess; }
                if(confirmed && bootSubmissionConfirmed(expectedSub)) {
                    if(wasInherited) {
                        s->inheritedConfirm=true;
                        s->inheritedCycle=origCycle;
                    }
                    s->confirmed=true;
                    return kIOReturnSuccess;
                }
                if(s->submitted && (term || !d->backendBootConfirmPending)) {
                    s->failed=true;
                    return kIOReturnSuccess;
                }
                return kIOReturnSuccess;
            }
            if(d->latchRequest) {
                d->latchTickCore(true);
                return kIOReturnSuccess;
            }
            if(s->submitted) {
                if(bootSubmissionConfirmed(s->submittedBootSeq)) {
                    if(!checkStepAuth() || mach_absolute_time()>=s->deadline) { s->failed=true; return kIOReturnSuccess; }
                    s->confirmed=true;
                    return kIOReturnSuccess;
                }
                s->failed=true;
                return kIOReturnSuccess;
            }
            if(!checkStepAuth() || mach_absolute_time()>=s->deadline) { s->failed=true; return kIOReturnSuccess; }
            if(d->backendFlipDeferred) {
                if(d->backendFlipRequest) {
                    d->reslotSince(d->backendFlipRequest,d->backendFlipSince);
                    d->untake(d->backendFlipRequest);
                }
                d->clearBackendFlip(true);
            }
            if(d->stagedRequest) {
                const OriginalLegacySwapRequest *sr=d->stagedRequest;
                d->releaseFenceForRequest(sr);
                d->untake(sr);
                d->clearStaged();
            }
            if(!checkStepAuth() || mach_absolute_time()>=s->deadline) { s->failed=true; return kIOReturnSuccess; }
            const BootCaller caller=d->ml?BootCaller::Recovery:BootCaller::Blank;
            const FlipOutcome o=d->submitBootFlip(nullptr,caller,s->wakeCycle,s->deadline);
            if(o==FlipOutcome::Busy)return kIOReturnSuccess;
            if(o==FlipOutcome::Unsubmitted || o==FlipOutcome::NeedsReslot) {
                s->failed=true;
                return kIOReturnSuccess;
            }
            d->clearBackendFlip(true);
            s->submitted=true;
            s->submittedBootSeq=d->bootSubmission;
            const bool needsConfirm=d->lastFlipUsedBackend || d->linearCtlFlushPending();
            if(!needsConfirm) {
                if(!checkStepAuth() || mach_absolute_time()>=s->deadline) { d->bootScanoutUncertain=true; s->failed=true; return kIOReturnSuccess; }
                if(d->completeBootLatchConfirmed(caller,nullptr,s->wakeCycle)) {
                    if(!checkStepAuth() || mach_absolute_time()>=s->deadline || !bootSubmissionConfirmed(s->submittedBootSeq)) {
                        s->failed=true; return kIOReturnSuccess;
                    }
                    s->confirmed=true;
                } else { d->bootScanoutUncertain=true; s->failed=true; }
            } else if(!d->lastFlipUsedBackend) {
                d->beginBootConfirmation(nullptr,caller,s->wakeCycle);
            }
            return kIOReturnSuccess;
        };

        for(;;) {
            runOnLoop(stepAct,&st);
            if(st.confirmed || st.failed)break;
            if(isStoppingOrStopped() || mach_absolute_time()>=st.deadline || (isPreSleep && !checkPreSleepAuth())){st.failed=true;break;}
#ifdef KERNEL
            IOSleep(1);
#else
            IODelay(1000);
#endif
        }

        auto finishAct=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
            auto *d=static_cast<NativeLegacyDisplay *>(owner);
            auto *s=static_cast<State *>(a0);
            d->sleepReplaceActive=false;
            d->activeSleepReplaceGen=0u;
            const bool genMismatch=(s->expectedDisplayGen && __atomic_load_n(&gDirectDisplayGen,__ATOMIC_ACQUIRE)!=s->expectedDisplayGen);
            const bool superseded=s->superseded || genMismatch ||
                (!s->isPreSleep && s->wakeCycle && captureWakeDisplayCycle()!=s->wakeCycle);
            if(s->confirmed && !superseded) {
                if(d->latchTimer)d->latchTimer->cancelTimeout();
                d->suspendedPollArmed=false;
                d->latchTimerDeadlineAbs=0;
                d->deferContinuationKick=false;
                d->hasBackendLayout=false;
                if(d->stagedRequest) {
                    const OriginalLegacySwapRequest *sr=d->stagedRequest;
                    d->releaseFenceForRequest(sr);
                    d->untake(sr);
                    d->clearStaged();
                }
                if(d->backendFlipDeferred) {
                    if(d->backendFlipRequest) {
                        d->reslotSince(d->backendFlipRequest,d->backendFlipSince);
                        d->untake(d->backendFlipRequest);
                    }
                    d->clearBackendFlip(true);
                }
                d->sleepRecoveryNeeded=false;
                d->settleSupersededPostWakeAttemptLocked();
                if(!s->isPreSleep) {
                    d->postWakeReplaceRequired=false;
                    d->postWakeReplaceRetryAfter=0;
                    d->tryRefreshWakeFrameConfirmed(true,s->inheritedConfirm?s->inheritedCycle:s->wakeCycle);
                } else {
                    d->needsFullRedrawAfterWake=true;
                }
                d->reconcileQueueAfterReplaceLocked(!s->isPreSleep,false);
                __atomic_fetch_add(&native_legacy_sleep_stats[s->isPreSleep?1:4],1ull,__ATOMIC_RELAXED);
            } else {
                const bool confirmedButSuperseded=(s->confirmed && superseded);
                s->confirmed=false;
                if(confirmedButSuperseded) {
                    // M11: A newer wake generation arrived after this replacement confirmed.
                    // Preserve the newer cycle's postWakeReplaceRequired and arrange immediate continuation.
                    if(d->latchTimer)d->latchTimer->cancelTimeout();
                    d->suspendedPollArmed=false;
                    d->latchTimerDeadlineAbs=0;
                    d->deferContinuationKick=false;
                    d->hasBackendLayout=false;
                    if(d->stagedRequest) {
                        const OriginalLegacySwapRequest *sr=d->stagedRequest;
                        d->releaseFenceForRequest(sr);
                        d->untake(sr);
                        d->clearStaged();
                    }
                    if(d->backendFlipDeferred) {
                        if(d->backendFlipRequest) {
                            d->reslotSince(d->backendFlipRequest,d->backendFlipSince);
                            d->untake(d->backendFlipRequest);
                        }
                        d->clearBackendFlip(true);
                    }
                    d->settleSupersededPostWakeAttemptLocked();
                    d->postWakeReplaceRetryAfter=0;
                } else if(d->backendBootConfirmPending || d->latchRequest) {
                    // Keep ALL existing scanout/busy/retiring protection intact on failure or timeout.
                    const uint32_t before=d->scanoutSlotMask();
                    d->unconfirmedSlotMask|=before;
                    if(d->backendBootConfirmPending)d->bootScanoutUncertain=true;
                    d->publishProtectedScanoutState();
                }
                if(s->isPreSleep)d->sleepRecoveryNeeded=true;
                else if(!d->isBlankIntentAuthorized()) {
                    d->postWakeReplaceRequired=false;
                    d->postWakeReplaceRetryAfter=0;
                } else if(superseded) {
                    d->postWakeReplaceRetryAfter=0;
                } else if(!d->postWakeReplaceRetryAfter) {
                    uint64_t delta=0;nanoseconds_to_absolutetime(kPostWakeRetryNs,&delta);
                    d->postWakeReplaceRetryAfter=mach_absolute_time()+delta;
                }
                if(!d->latchRequest && !d->backendFlipDeferred && !d->backendBootConfirmPending &&
                   !d->gpuRequest && !d->snapshotPin.hasDeferredRetire()) {
                    d->transferred=false;
                    d->timedKickDeferred=false;
                    if(d->isBlankIntentAuthorized()) {
                        if(const OriginalLegacySwapRequest *head=d->pendingSwapRequest()) {
                            d->pendingQueueKick=true;
                            if(d->systemSleepingNow())d->stampSleepParkDeadline(head);
                        }
                    }
                }
                if(d->isBlankIntentAuthorized())d->rearmDeferredOrRecoveryLocked(!s->isPreSleep);
                __atomic_fetch_add(&native_legacy_sleep_stats[s->isPreSleep?2:5],1ull,__ATOMIC_RELAXED);
            }
            return kIOReturnSuccess;
        };
        runOnLoop(finishAct,&st);
        return st.confirmed;
    }
    bool prepareSleepReplace(uint32_t sleepGen,uint64_t expectedDisplayGen=0ull) {
        return runBootBlackReplace(sleepGen,true,false,0ull,expectedDisplayGen);
    }
    void noteSystemWakeRecovery(uint32_t wakeGen,bool preSleepReplaced,uint64_t expectedDisplayGen=0ull) {
        struct WakeArgs { uint32_t wakeGen; bool preSleepReplaced; uint64_t expectedDisplayGen; bool tryNow; uint64_t expectedCycle; } args={wakeGen,preSleepReplaced,expectedDisplayGen,false,0ull};
        auto apply=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
            auto *d=static_cast<NativeLegacyDisplay *>(owner);
            auto *a=static_cast<WakeArgs *>(a0);
            advanceWakeDisplayCycle(true,a->wakeGen);
            a->expectedCycle=captureWakeDisplayCycle();
            if(a->expectedDisplayGen && __atomic_load_n(&gDirectDisplayGen,__ATOMIC_ACQUIRE)!=a->expectedDisplayGen)
                return kIOReturnSuccess;
            d->hasBackendLayout=false;
            d->needsFullRedrawAfterWake=true;
            d->displayAwakeConfirmed=false;
            d->postWakeReplaceRetryAfter=0;
            d->settleSupersededPostWakeAttemptLocked();
            if(!a->preSleepReplaced || d->sleepRecoveryNeeded) {
                d->postWakeReplaceRequired=true;
            }
            if(d->postWakeReplaceRequired && !d->panelPowerOff && !d->sleepReplaceActive &&
               !d->snapshotPin.active() && d->displayMmioReady()) {
                a->tryNow=true;
            } else {
                d->rearmDeferredOrRecoveryLocked(!d->panelPowerOff);
            }
            return kIOReturnSuccess;
        };
        if(IOWorkLoop *loop=getWorkLoop())loop->runAction(apply,this,&args);
        else apply(this,&args,nullptr,nullptr,nullptr);
        if(args.tryNow) (void)runBootBlackReplace(0u,false,true,args.expectedCycle,expectedDisplayGen);
    }
    // The diagnostic screenshot reads the boot memory, which the display no longer scans: draw the surface on screen into it (rows of the
    // visible width) so the picture shows what the panel shows.
    friend void native_legacy_direct_snapshot(void);
    friend bool native_legacy_display_prepare_sleep_replace(uint32_t sleep_gen);
    friend void native_legacy_display_note_system_wake_recovery(uint32_t wake_gen,bool pre_sleep_replaced);
    friend bool native_legacy_display_has_confirmed_wake_frame(uint32_t wake_gen);
    void snapshotLocked(uint64_t expectedDisplayGen=0ull) {
        IOWorkLoop *loop=getWorkLoop();
        BootWrite write;
        if(!loop || !write.claim(displayId))return;
        struct BeginArgs {
            NativeLegacyDisplay *display;
            IOMemoryDescriptor *source;
            IOMemoryMap *bootMap;
            uint64_t expectedDisplayGen;
            uint32_t width,height,srcStride,dstRowBytes;
            bool ok;
        } args={this,nullptr,nullptr,expectedDisplayGen,0,0,0,0,false};
        auto beginAction=[](OSObject *,void *a0,void *,void *,void *)->IOReturn {
            auto *a=static_cast<BeginArgs *>(a0);
            NativeLegacyDisplay *d=a->display;
            if(a->expectedDisplayGen && __atomic_load_n(&gDirectDisplayGen,__ATOMIC_ACQUIRE)!=a->expectedDisplayGen)return kIOReturnSuccess;
            if(d->isStoppingOrStopped() || !d->directOn || d->directBoot || d->sleepReplaceActive || d->postWakeReplaceRequired || d->backendBootConfirmPending || d->bootScanoutUncertain || (d->backendFlipDeferred && d->backendFlipBoot) || d->shownSlot<0 || !d->bootMapping || !d->shownStride)return kIOReturnSuccess;
            // A new display may already have taken the pipes or prefilled
            // boot memory for a flip that is still waiting for the backend.
            if(!d->ownsDirectSubmission() || gLastBootWriteSubmission==d->slotSubmission)return kIOReturnSuccess;
            PE_Video video={};uint32_t width=0,height=0;d->getDisplayDimensions(&width,&height);
            IOMemoryDescriptor *source=nullptr;
            if(d->ml) {
                if(!d->ml->curLayerState[0].active)return kIOReturnSuccess;
                for(unsigned l=1;l<native_dpu::kMaxLayers;++l)if(d->ml->curLayerState[l].active)return kIOReturnSuccess;
                const auto &s0=d->ml->curLayerState[0];
                if(s0.ubwc.active || s0.video.enabled() || !nativeBgra(s0.format,0) ||
                   s0.geom.sx || s0.geom.sy || s0.geom.dx || s0.geom.dy ||
                   s0.geom.sw!=width || s0.geom.sh!=height || s0.geom.dw!=width || s0.geom.dh!=height)
                    return kIOReturnSuccess;
                if(d->shownSlot<0 || d->shownSlot>=int(MultiLayerState::kMaxSlots) || d->ml->slots[d->shownSlot].ubwc.active)return kIOReturnSuccess;
                source=d->ml->slots[d->shownSlot].memory;
            } else {
                if(d->shownSlot<0 || d->shownSlot>=int(kDirectSlots) || d->directSlots[d->shownSlot].ubwc.active)return kIOReturnSuccess;
                source=d->directSlots[d->shownSlot].memory;
            }
            if(!source || PE_current_console(&video) || video.v_baseAddr!=d->bootMapping->getPhysicalAddress() ||
               video.v_width!=width || video.v_height!=height || video.v_rowBytes<uint64_t(width)*4)return kIOReturnSuccess;
            if(!d->snapshotPin.begin(d->shownSlot,source))return kIOReturnSuccess;
            d->publishProtectedScanoutState();
            // A direct latch on another loop can supersede the source
            // between selection and publication of the physical pin.
            if(!d->ownsDirectSubmission()) {
                d->snapshotPin.end();
                d->publishProtectedScanoutState();
                return kIOReturnSuccess;
            }
            source->retain();
            d->bootMapping->retain();
            a->source=source;
            a->bootMap=d->bootMapping;
            a->width=width;
            a->height=height;
            a->srcStride=d->shownStride;
            a->dstRowBytes=uint32_t(video.v_rowBytes);
            d->bootPreFilledBlack=false;
            d->shadowValid=false;
            __atomic_store_n(&gBootContentOwner,0ull,__ATOMIC_RELEASE);
            a->ok=true;
            return kIOReturnSuccess;
        };
        loop->runAction(beginAction,this,&args);
        if(!args.ok)return;
        uint8_t *out=reinterpret_cast<uint8_t *>(args.bootMap->getVirtualAddress());
        const uint64_t outLen=args.bootMap->getLength();
        const uint64_t rowBytes=uint64_t(args.width)*4;
        for(uint32_t y=0;y<args.height && uint64_t(y+1)*args.dstRowBytes<=outLen;++y)
            if(args.source->readBytes(uint64_t(y)*args.srcStride,out+uint64_t(y)*args.dstRowBytes,rowBytes)!=rowBytes)break;
        __asm__ volatile("dsb sy" ::: "memory");
        write.release();
        auto endAction=[](OSObject *owner,void *,void *,void *,void *)->IOReturn {
            auto *d=static_cast<NativeLegacyDisplay *>(owner);
            const auto rel=d->snapshotPin.end();
            d->publishProtectedScanoutState();
            if(rel.retireRequest) {
                const auto *req=static_cast<const OriginalLegacySwapRequest *>(rel.retireRequest);
                bool retired=false;
                if(d->familyOwnsDeferredSwap(req)) {
                    const bool wasBlank=d->requestIsBlank(req);
                    retired=d->retireSwap(req,true,rel.retireTime,rel.retireFailed);
                    if(!retired) {
                        if(rel.retireFailed)d->rememberFailedRetirement(req);
                        else d->rememberConfirmedRetirement(req,rel.retireTime);
                    }
                    if(wasBlank)d->reconcileBlankStandbyAfter(req);
                } else {
                    d->discardLostSwap(req);
                    req=nullptr; // a new head may already reuse the old address
                }
                d->advanceQueueAfterCompletion(req,retired,rel.retireAllowKick);
            } else if(rel.rekick && !d->transferred) {
                if(d->canTimerKickNow())d->kickSwapQueue();
                else d->parkPendingKickIfWork();
            }
            return kIOReturnSuccess;
        };
        loop->runAction(endAction,this);
        args.source->release();
        args.bootMap->release();
    }
    // Outcome of one flip() attempt.
    enum class FlipOutcome : uint8_t {
        Submitted,    // programmed by the backend or by the linear path
        Busy,         // defer for backend refusal, activation contention or a lost mapping reservation
        Unsubmitted,  // nothing was programmed and retrying cannot help (UBWC frame the backend does not scan out)
        NeedsReslot,  // deferred backend startup just completed on a linear slot: re-resolve UBWC + fences first
    };
    enum class BackendStartStatus : uint8_t { Active, Contended, Absent, NotReady, Failed };
    // Backend ownership: once a backend has submitted a flip it keeps programming the display pipes until stop()
    // quiesces the display. From then on the linear VIG0/VIG1 + CTL_FLUSH=0x3 path is never used again, even if the
    // backend is stopped, unregistered, replaced or reports a layout as unsupported: a refusal is then Busy (retry),
    // or Unsubmitted for a UBWC frame. Each submission records whether the backend or the linear path programmed it
    // (lastFlipUsedBackend / lastFlipBackendGen) so latch polling queries only the path and backend generation that
    // actually submitted the commit.
    bool backendOwned=false;
    uint64_t backendStartedGen=0;
    bool lastFlipUsedBackend=false;
    bool lastFlipContended=false;
    uint64_t lastFlipBackendGen=0;
    uint64_t slotSubmission=0,bootSubmission=0;
    uint64_t submittedAt[kProtectedScanoutSlots]={};
    uint64_t stagedSubmission=0,stagedGeneration=0;
    bool latchUsedBackend=false;
    uint64_t latchBackendGen=0;
    uint32_t pendingStride=0;                  // stride of in-flight unlatched commit; shownStride updates only on latch
    uint32_t unconfirmedSlotMask=0;            // slots whose commit was cancelled or timed out without latch
    bool backendConfirmSuspended=false;        // confirmation polling suspended while clocks/MMIO are unavailable
    bool pendingQueueKick=false;               // successor frame parked while gated; consumed on wake/readiness
    bool bootScanoutUncertain=false;           // boot flip timed out or cancelled; reject snapshot boot-DRAM writes until confirmed
    bool bootPreFilledBlack=false;             // boot DRAM already filled black for current blank/copy transition
    bool backendStartDeferred=false;           // startup blocked by sleep or another activation
    bool backendFlipNeedsReslot=false;         // activation changed or another display displaced the mapping
    bool sleepReplaceActive=false;             // exclusive pre-gate or post-wake boot replacement transaction
    uint32_t activeSleepReplaceGen=0;          // ShengDisplayStandby sleep_gen token while pre-sleep replace runs
    bool sleepRecoveryNeeded=false;            // pre-sleep replacement failed or was skipped
    bool postWakeReplaceRequired=false;        // independent post-wake replacement owed before trusting WS redraws
    bool postWakeAttemptInFlight=false;        // deferred/unconfirmed async post-wake boot flip owned by stepPostWakeReplaceLocked
    uint64_t postWakeAttemptWakeCycle=0;       // wake cycle captured when async post-wake attempt was submitted
    uint64_t latchSubmitWakeCycle=0;           // wake cycle captured when latchRequest was submitted
    uint64_t bootConfirmWakeCycle=0;           // wake cycle captured when boot confirm flip was submitted
    uint64_t confirmedBootWakeCycle=0;         // wake cycle of the actual latch that made current boot scanout valid
    uint64_t backendFlipWakeCycle=0;           // wake cycle captured when deferred boot flip was armed
    uint64_t gpuSubmitWakeCycle=0;             // wake cycle captured when GPU copy offer was submitted
    bool needsFullRedrawAfterWake=false;       // force full hardware program on first post-wake non-boot frame
    uint64_t postWakeReplaceRetryAfter=0;      // monotonic backoff for retrying async post-wake replacement
    // A higher-priority head may temporarily displace a rejected request.
    // Keep its first rejection time in the same slot as its validation.
    uint64_t validatedRetrySince[8];
    uint8_t validatedFlags[8];
    static constexpr uint8_t kValFlagGpuBypass=1u<<0;
    static constexpr uint8_t kValFlagCopyStat=1u<<1;
    static constexpr uint8_t kValFlagTerminalFailure=1u<<2;
    static constexpr uint8_t kValFlagConfirmedPendingRetire=1u<<3;
    static constexpr uint8_t kValFlagObservedQueued=1u<<4;
    static constexpr uint8_t kMaxFailedRetireRetries=50u;
    bool requestHasTerminalFailure(const OriginalLegacySwapRequest *request) const {
        if(!request)return false;
        if(const MultiLayerState *m=__atomic_load_n(&ml,__ATOMIC_ACQUIRE)) {
            const IOInterruptState st=mlLock();
            bool found=false,hit=false;
            for(const auto &plan:m->plans) {
                if(plan.valid && plan.request==request){found=true;hit=plan.terminalFailure && !plan.confirmedPendingRetire;break;}
            }
            mlUnlock(st);
            if(found)return hit;
        }
        BackendGuard guard(const_cast<uint32_t &>(legacyValLock));
        for(unsigned i=0;i<8;++i) {
            if(validated[i]==request)
                return (validatedFlags[i]&kValFlagTerminalFailure)!=0u &&
                       (validatedFlags[i]&kValFlagConfirmedPendingRetire)==0u;
        }
        return false;
    }
    bool requestHasConfirmedPendingRetire(const OriginalLegacySwapRequest *request,uint64_t *outTime=nullptr) const {
        if(outTime)*outTime=0;
        if(!request)return false;
        if(const MultiLayerState *m=__atomic_load_n(&ml,__ATOMIC_ACQUIRE)) {
            const IOInterruptState st=mlLock();
            bool found=false,hit=false;
            uint64_t ts=0;
            for(const auto &plan:m->plans) {
                if(plan.valid && plan.request==request){found=true;hit=plan.confirmedPendingRetire;ts=plan.confirmedTime;break;}
            }
            mlUnlock(st);
            if(found){if(outTime)*outTime=ts;return hit;}
        }
        BackendGuard guard(const_cast<uint32_t &>(legacyValLock));
        for(unsigned i=0;i<8;++i) {
            if(validated[i]==request) {
                if((validatedFlags[i]&kValFlagConfirmedPendingRetire)!=0u) {
                    if(outTime)*outTime=validatedConfirmedTime[i];
                    return true;
                }
                return false;
            }
        }
        return false;
    }
    bool requestHasGpuBypass(const OriginalLegacySwapRequest *request) const {
        if(!request)return false;
        if(gpuBypassRequest==request)return true;
        if(ml) {
            const IOInterruptState st=mlLock();
            bool hit=false;
            for(const auto &plan:ml->plans) {
                if(plan.valid && plan.request==request){hit=plan.gpuBypass;break;}
            }
            mlUnlock(st);
            if(hit)return true;
        }
        BackendGuard guard(const_cast<uint32_t &>(legacyValLock));
        for(unsigned i=0;i<8;++i) {
            if(validated[i]==request)return (validatedFlags[i]&kValFlagGpuBypass)!=0u;
        }
        return false;
    }
    void setRequestGpuBypass(const OriginalLegacySwapRequest *request,bool on) {
        if(!request)return;
        if(ml) {
            const IOInterruptState st=mlLock();
            for(auto &plan:ml->plans) {
                if(plan.valid && plan.request==request){plan.gpuBypass=on;break;}
            }
            mlUnlock(st);
        }
        {
            BackendGuard guard(legacyValLock);
            for(unsigned i=0;i<8;++i) {
                if(validated[i]==request) {
                    if(on)validatedFlags[i]|=kValFlagGpuBypass;
                    else validatedFlags[i]&=~kValFlagGpuBypass;
                    __atomic_add_fetch(&legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
                    break;
                }
            }
        }
        if(on)gpuBypassRequest=request;
        else if(gpuBypassRequest==request)gpuBypassRequest=nullptr;
    }
    void noteCopyPathOnce(const OriginalLegacySwapRequest *request) {
        if(!request)return;
        bool already=false;
        if(ml) {
            const IOInterruptState st=mlLock();
            for(auto &plan:ml->plans) {
                if(plan.valid && plan.request==request) {
                    already=plan.copyStatRecorded;
                    plan.copyStatRecorded=true;
                    break;
                }
            }
            mlUnlock(st);
        }
        {
            BackendGuard guard(legacyValLock);
            for(unsigned i=0;i<8;++i) {
                if(validated[i]==request) {
                    if((validatedFlags[i]&kValFlagCopyStat)!=0u)already=true;
                    validatedFlags[i]|=kValFlagCopyStat;
                    __atomic_add_fetch(&legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
                    break;
                }
            }
        }
        if(!already){stat(7);note(7,-1,request);}
    }
    struct SleepParkKey {
        const OriginalLegacySwapRequest *request;
        uint64_t infoA;
        uint32_t infoB;
        uint32_t updatedMask;
        uint32_t background;
        uint32_t rect0[16];
        uint32_t rect1[16];
        OSObject *surfaces[4];
    };
    SleepParkKey sleepParkKey={};
    uint64_t sleepParkSince=0;
    // The family can park a head before validation or after cache eviction.
    // Keep its awake deadline on the work loop without granting validation.
    SleepParkKey uncachedParkKey={};
    uint64_t uncachedParkSince=0;
    bool suspendedPollArmed=false;
    uint64_t latchTimerDeadlineAbs=0;
    bool deferContinuationKick=false;
    uint64_t blankIntentSeq=0;
    bool blankIntentRevoked=false;
    bool primarySingletonClaimed=false;
    enum LifecycleState : uint32_t {
        kLifeIdle=0u,
        kLifeStarting=1u,
        kLifeActive=2u,
        kLifeStopping=3u,
        kLifeStopped=4u,
    };
    uint32_t lifecycleLock;    // no initializer: zero-allocated by IOKit, strict leaf spinlock for lifecycle/startup/validation admission
    uint32_t lifecycleState;   // no initializer: zero-allocated (kLifeIdle) by IOKit
    uint64_t startupGen;       // no initializer: monotonic per-start() generation token (M-new-1)
    uint64_t activeStartupGen; // no initializer: non-zero while start() is actively executing
    void *activeStartupThread; // no initializer: thread token owning activeStartupGen (M3)
    uint32_t validationInFlight; // no initializer: active off-loop/on-loop validators drained before teardown (M5)
    ActiveThreadSet validationThreads; // no initializer: POD thread set for reentrant stop() detection (M3/M5)
    bool producerReady;        // no initializer: zero-allocated (false) until startProducerSync() publishes fenceTimer on-gate
    bool startedAsPrimary;     // no initializer: latched from startHardware(), never cleared by concurrent stop()
    bool primaryStartupClaimed;// no initializer: provisional startup exclusion before startHardware() confirms primary
    bool baseStarted;          // no initializer: true only after IOMobileFramebufferLegacy::start(provider) succeeds
    bool isStoppingOrStopped() const {
        const uint32_t life=__atomic_load_n(&lifecycleState,__ATOMIC_ACQUIRE);
        return life==kLifeStopping || life==kLifeStopped;
    }
    bool isStartupCurrent(uint64_t expectedGen) const {
        return __atomic_load_n(&lifecycleState,__ATOMIC_ACQUIRE)==kLifeStarting &&
               (!expectedGen || __atomic_load_n(&startupGen,__ATOMIC_ACQUIRE)==expectedGen);
    }
    bool isValidationCurrent(uint64_t expectedLifeGen=0ull) const {
        const uint32_t life=__atomic_load_n(&lifecycleState,__ATOMIC_ACQUIRE);
        if(life!=kLifeStarting && life!=kLifeActive)return false;
        return !expectedLifeGen || __atomic_load_n(&startupGen,__ATOMIC_ACQUIRE)==expectedLifeGen;
    }
    bool claimStoppingForGen(uint64_t expectedGen,bool clearActiveStartup) {
        BackendGuard guard(lifecycleLock);
        const uint32_t life=__atomic_load_n(&lifecycleState,__ATOMIC_ACQUIRE);
        const uint64_t curGen=__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE);
        bool won=false;
        if((life==kLifeStarting || life==kLifeActive) && (!expectedGen || curGen==expectedGen)) {
            __atomic_store_n(&lifecycleState,kLifeStopping,__ATOMIC_RELEASE);
            won=true;
        }
        if(clearActiveStartup && (!expectedGen || __atomic_load_n(&activeStartupGen,__ATOMIC_ACQUIRE)==expectedGen)) {
            __atomic_store_n(&activeStartupThread,nullptr,__ATOMIC_RELEASE);
            __atomic_store_n(&activeStartupGen,0ull,__ATOMIC_RELEASE);
        }
        return won;
    }
    bool finishStartupActivation(uint64_t myGen,bool isPrimary) {
        if(isPrimary && !isBlankIntentAuthorized())return false;
        BackendGuard guard(lifecycleLock);
        const uint32_t life=__atomic_load_n(&lifecycleState,__ATOMIC_ACQUIRE);
        const uint64_t curGen=__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE);
        if(life!=kLifeStarting || curGen!=myGen)return false;
        __atomic_store_n(&lifecycleState,kLifeActive,__ATOMIC_RELEASE);
        if(__atomic_load_n(&activeStartupGen,__ATOMIC_ACQUIRE)==myGen) {
            __atomic_store_n(&activeStartupThread,nullptr,__ATOMIC_RELEASE);
            __atomic_store_n(&activeStartupGen,0ull,__ATOMIC_RELEASE);
        }
        return true;
    }
    struct ValidationAdmissionGuard {
        NativeLegacyDisplay *display=nullptr;
        uint64_t admitGen=0;
        int threadSlot=-1;
        bool admitted=false;
        explicit ValidationAdmissionGuard(NativeLegacyDisplay *d) {
            if(!d)return;
            {
                BackendGuard guard(d->lifecycleLock);
                const uint32_t life=__atomic_load_n(&d->lifecycleState,__ATOMIC_ACQUIRE);
                if(life==kLifeStarting || life==kLifeActive) {
                    admitGen=__atomic_load_n(&d->startupGen,__ATOMIC_ACQUIRE);
                    __atomic_add_fetch(&d->validationInFlight,1u,__ATOMIC_SEQ_CST);
                    admitted=true;
                }
            }
            if(admitted) {
                display=d;
                d->validationThreads.enter(currentThreadToken(),threadSlot);
            }
        }
        ~ValidationAdmissionGuard() {
            if(!admitted || !display)return;
            display->validationThreads.leave(threadSlot);
            __atomic_sub_fetch(&display->validationInFlight,1u,__ATOMIC_SEQ_CST);
        }
        ValidationAdmissionGuard(const ValidationAdmissionGuard &)=delete;
        ValidationAdmissionGuard &operator=(const ValidationAdmissionGuard &)=delete;
    };
    bool ownsBlankIntentLocked() const {
        return primarySingletonClaimed && primary && !blankIntentRevoked &&
               __atomic_load_n(&gBlankIntentOwner,__ATOMIC_ACQUIRE)==displayId;
    }
    bool isBlankIntentAuthorized() const {
        BackendGuard guard(gBlankIntentLock);
        return ownsBlankIntentLocked();
    }
    bool systemSleepingNow() const {
        return &sheng_system_sleeping && __atomic_load_n(&sheng_system_sleeping,__ATOMIC_ACQUIRE)!=0u;
    }
    bool isQueuedRequest(const OriginalLegacySwapRequest *r) const {
        if(!r)return false;
        const OriginalLegacySwapRequest *node=pendingSwapRequest();
        for(unsigned hops=0;node && hops<64u;++hops) {
            if(node==r)return true;
            node=queuedAfter(node);
        }
        return false;
    }
    SleepParkKey makeSleepParkKey(const OriginalLegacySwapRequest *request) const {
        SleepParkKey key={};
        if(!request)return key;
        const auto *bytes=reinterpret_cast<const unsigned char *>(request);
        key.request=request;
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
        memcpy(&key.infoA,bytes+kRequestSwapInfoA,sizeof(key.infoA));
        memcpy(&key.infoB,bytes+kRequestSwapInfoB,sizeof(key.infoB));
#endif
        // Exclude masks+4 (mutable GPU render-completion bits) while capturing all 4 layer rects.
        memcpy(&key.updatedMask,bytes+kRequestMasks,sizeof(key.updatedMask));
        memcpy(&key.background,bytes+kRequestMasks+8u,sizeof(key.background));
        memcpy(key.rect0,bytes+kRequestRect0,sizeof(key.rect0));
        memcpy(key.rect1,bytes+kRequestRect1,sizeof(key.rect1));
        memcpy(key.surfaces,bytes+kRequestSurfaces,sizeof(key.surfaces));
        return key;
    }
    static bool sameSleepParkKey(const SleepParkKey &a,const SleepParkKey &b) {
        if(a.request!=b.request || a.infoA!=b.infoA || a.infoB!=b.infoB ||
           a.updatedMask!=b.updatedMask || a.background!=b.background)return false;
        for(unsigned i=0;i<16;++i)if(a.rect0[i]!=b.rect0[i] || a.rect1[i]!=b.rect1[i])return false;
        for(unsigned i=0;i<4;++i)if(a.surfaces[i]!=b.surfaces[i])return false;
        return true;
    }
    void clearSleepParkDeadline() {
        sleepParkKey={};
        sleepParkSince=0;
        if(!pendingQueueKick)uncachedParkKey.request=nullptr;
    }
    void stampSleepParkDeadline(const OriginalLegacySwapRequest *request) {
        if(!request || !systemSleepingNow() || requestHasConfirmedPendingRetire(request)){clearSleepParkDeadline();return;}
        const SleepParkKey key=makeSleepParkKey(request);
        if(!sleepParkSince || !sameSleepParkKey(sleepParkKey,key)) {
            sleepParkKey=key;
            sleepParkSince=mach_absolute_time();
        }
    }
    bool sleepParkExpired(const OriginalLegacySwapRequest *request) {
        if(!systemSleepingNow() || requestHasConfirmedPendingRetire(request)){clearSleepParkDeadline();return false;}
        if(!request || !sleepParkSince || !sameSleepParkKey(sleepParkKey,makeSleepParkKey(request)))return false;
        uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time()-sleepParkSince,&ns);
        return ns>=kBackendFlipRetryNs;
    }
    uint64_t reslotSince(const OriginalLegacySwapRequest *request,uint64_t start=0,bool parkedHead=false) {
        if(!request)return start;
        if(requestHasConfirmedPendingRetire(request))return 0;
        // Carry the original deadline into a validation entry installed mid-park.
        if(pendingQueueKick && uncachedParkKey.request==request)start=uncachedParkSince;
        if(ml) {
            const IOInterruptState st=mlLock();
            for(auto &plan:ml->plans) {
                if(!plan.valid || plan.request!=request)continue;
                if(plan.confirmedPendingRetire){mlUnlock(st);return 0;}
                if(start && !plan.retrySince)plan.retrySince=start;
                const uint64_t since=plan.retrySince;
                mlUnlock(st);
                return since;
            }
            mlUnlock(st);
        }
        {
            BackendGuard guard(legacyValLock);
            for(unsigned i=0;i<8;++i)if(validated[i]==request) {
                if((validatedFlags[i]&kValFlagConfirmedPendingRetire)!=0u)return 0;
                if(start && !validatedRetrySince[i]) {
                    validatedRetrySince[i]=start;
                    __atomic_add_fetch(&legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
                }
                return validatedRetrySince[i];
            }
        }
        if(parkedHead && !uncachedParkKey.request) {
            uncachedParkKey=makeSleepParkKey(request);
            uncachedParkSince=start;
        }
        return start;
    }
    void stampPendingKickDeadline(const OriginalLegacySwapRequest *head) {
        stampSleepParkDeadline(head);
        if(uncachedParkKey.request && (!head || !sameSleepParkKey(uncachedParkKey,makeSleepParkKey(head))))
            uncachedParkKey.request=nullptr;
        // An unsubmitted successor can lose MMIO before its first wake attempt,
        // or outlive a sleep park. Keep any earlier submission deadline.
        if(!head || sleepParkKey.request || panelPowerOff || standbyRequested ||
           __atomic_load_n(&gPanelBlanked,__ATOMIC_ACQUIRE) || sleepReplaceActive ||
           postWakeReplaceRequired || latchRequest || backendBootConfirmPending ||
           backendFlipDeferred || gpuRequest || snapshotPin.hasDeferredRetire())return;
        if(!displayMmioReady() && !systemSleepingNow())reslotSince(head,mach_absolute_time(),true);
    }
    void parkForDeferredWake(const OriginalLegacySwapRequest *request) {
        pendingQueueKick=true;
        // Use the validation entry's original submission budget. A timer can
        // expire this frame even if a waiter fails or never restores MMIO.
        if(!systemSleepingNow())reslotSince(request,mach_absolute_time());
        stampSleepParkDeadline(request);
        armSuspendedConfirmPoll();
    }
    bool reslotBudgetExpired(const OriginalLegacySwapRequest *request) {
        const uint64_t since=reslotSince(request);
        if(!since)return false;
        uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time()-since,&ns);
        return ns>=kBackendFlipRetryNs;
    }
    const NativeDpuBackendOps *backendStartedOps=nullptr;
    uint64_t backendActivationSeq=0;
    thread_call_t asyncStopCall;     // no initializer: zero-allocated by IOKit (M3)
    IOService *deferredStopProvider; // no initializer: zero-allocated by IOKit (M3)
    bool asyncStopPending;           // no initializer: zero-allocated by IOKit (M3)
    thread_call_t stopDrainCall;     // no initializer: zero-allocated by IOKit (M10)
    uint32_t stopDrainInFlight;      // no initializer: zero-allocated by IOKit (M10)
    uint64_t stopDrainGen;           // no initializer: zero-allocated by IOKit (M10)
    uint64_t stopDrainAwakeEpoch;    // no initializer: zero-allocated by IOKit (F1)
    void *stopDrainThread;           // no initializer: zero-allocated by IOKit (M3/M10)
    bool stopDrainMmioKnownReady;    // no initializer: zero-allocated by IOKit (M10)
    thread_call_t standbyEntryCall;  // no initializer: zero-allocated by IOKit (B1)
    uint32_t standbyEntryInFlight;   // no initializer: zero-allocated by IOKit (B1)
    uint64_t standbyEntryGen;        // no initializer: zero-allocated by IOKit (B1)
    uint64_t standbyEntryEpoch;      // no initializer: zero-allocated by IOKit (B1)
    void *standbyEntryThread;        // no initializer: zero-allocated by IOKit (B1)
    uint32_t pmOffWaiters;           // no initializer: zero-allocated by IOKit (B2)
    ActiveThreadSet pmOffThreads;    // no initializer: zero-allocated by IOKit (B3)
    uint32_t pmOffPendingAcks;       // no initializer: zero-allocated by IOKit (B1/B2)
    uint64_t pmOffAckEpoch;          // no initializer: zero-allocated by IOKit (B1/B2)
    thread_call_t pmWakeCall;        // no initializer: zero-allocated by IOKit (B4)
    uint32_t pmWakeInFlight;         // no initializer: zero-allocated by IOKit (B4)
    uint32_t pmWakeWaiters;          // no initializer: zero-allocated by IOKit (B4)
    uint64_t pmWakeGen;              // no initializer: zero-allocated by IOKit (B4)
    uint64_t pmWakeEpoch;            // no initializer: zero-allocated by IOKit (B4)
    uint32_t pmWakePendingAcks;      // no initializer: zero-allocated by IOKit (B4)
    uint64_t pmWakeAckEpoch;         // no initializer: zero-allocated by IOKit (B4)
    ActiveThreadSet pmWakeThreads;   // no initializer: zero-allocated by IOKit (B4)
    uint32_t pmActiveCalls;          // no initializer: zero-allocated by IOKit (PM admission before PMstop)
    ActiveThreadSet pmActiveThreads; // no initializer: zero-allocated by IOKit (reentrant stop deferral)
    bool pmOffFromRegistry=false,pmWakeFromRegistry=false,pmReadyFromRegistry=false;
    uint32_t pmReadyToAck;           // no initializer: zero-allocated by IOKit (lifecycleLock-owned ready acks)
    bool pmTransitionClosing;        // no initializer: zero-allocated by IOKit (stop closes new PM workers/sync waits)
    bool pmStopping;                 // no initializer: zero-allocated by IOKit (stop closes new setPowerState calls)
    bool notifyOnlyWakePending;      // wake notification still needs a waiter or a retry outside sleep
    bool gopHasCopiedDesktop;        // no initializer: zero-allocated by IOKit (copied GOP desktop survives ML promotion)
    static constexpr IOReturn kPmAsyncAckUs=3000000;
    bool panelPowerOff=false;                  // setPowerState(0): physical panel power off (distinct from logical blank)
    bool standbyRequested=false;               // sheng_display_standby_notify(true) issued; clocks may gate
    bool displayAwakeConfirmed=false;          // last waitDisplayAwake() or startDirect() confirmed clocks awake
    bool bootCallerResuming=false;             // resumeBootCaller() re-entering kickOnce() with boot already latched
    bool hasPendingStop() const { return hasPendingBackendStopFor(nullptr); }
    struct PmCallGuard {
        NativeLegacyDisplay *display=nullptr;
        int threadSlot=-1;
        bool admitted=false;
        bool canUseLogicalPm=false;
        explicit PmCallGuard(NativeLegacyDisplay *d) {
            if(!d)return;
            {
                BackendGuard lguard(d->lifecycleLock);
                if(d->logicalPmReady() && !d->pmStopping) {
                    __atomic_add_fetch(&d->pmActiveCalls,1u,__ATOMIC_SEQ_CST);
                    admitted=true;
                    canUseLogicalPm=true;
                }
            }
            if(admitted) {
                display=d;
                d->pmActiveThreads.enter(currentThreadToken(),threadSlot);
            }
        }
        ~PmCallGuard() {
            if(!admitted || !display)return;
            display->pmActiveThreads.leave(threadSlot);
            __atomic_sub_fetch(&display->pmActiveCalls,1u,__ATOMIC_SEQ_CST);
        }
        PmCallGuard(const PmCallGuard &)=delete;
        PmCallGuard &operator=(const PmCallGuard &)=delete;
    };
    // Canonical lock hierarchy: workLoopGate -> gStandbyNotifyLock -> gBlankIntentLock -> lifecycleLock.
    // Callout allocation runs strictly outside gStandbyNotifyLock/gBlankIntentLock (no-op after start()).
    void ensurePmCalloutsAllocated() {
        if(!__atomic_load_n(&standbyEntryCall,__ATOMIC_ACQUIRE)) {
            if(thread_call_t cand=thread_call_allocate(&NativeLegacyDisplay::standbyEntryEntry,this)) {
                bool installed=false;
                {
                    BackendGuard lguard(lifecycleLock);
                    if(!standbyEntryCall){__atomic_store_n(&standbyEntryCall,cand,__ATOMIC_RELEASE);installed=true;}
                }
                if(!installed)thread_call_free(cand);
            }
        }
        if(!__atomic_load_n(&pmWakeCall,__ATOMIC_ACQUIRE)) {
            if(thread_call_t cand=thread_call_allocate(&NativeLegacyDisplay::pmWakeEntry,this)) {
                bool installed=false;
                {
                    BackendGuard lguard(lifecycleLock);
                    if(!pmWakeCall){__atomic_store_n(&pmWakeCall,cand,__ATOMIC_RELEASE);installed=true;}
                }
                if(!installed)thread_call_free(cand);
            }
        }
    }
    // Caller holds lifecycleLock; never acquires gBlankIntentLock or gStandbyNotifyLock.
    bool admitStandbyWorkerLifeLocked(uint64_t myGen,uint64_t myEpoch,thread_call_t *outEnterCall) {
        if(outEnterCall)*outEnterCall=nullptr;
        if(pmTransitionClosing || !standbyEntryCall)return false;
        __atomic_store_n(&standbyEntryEpoch,myEpoch,__ATOMIC_RELEASE);
        if(__atomic_load_n(&standbyEntryInFlight,__ATOMIC_ACQUIRE)==0u) {
            __atomic_store_n(&standbyEntryGen,myGen?myGen:__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE),__ATOMIC_RELEASE);
            __atomic_store_n(&standbyEntryInFlight,1u,__ATOMIC_RELEASE);
            if(outEnterCall)*outEnterCall=standbyEntryCall;
        }
        return true;
    }
    bool admitPmWakeWorkerLifeLocked(uint64_t myGen,uint64_t myBlankEpoch,thread_call_t *outEnterCall) {
        if(outEnterCall)*outEnterCall=nullptr;
        if(pmTransitionClosing || !pmWakeCall)return false;
        __atomic_store_n(&pmWakeEpoch,myBlankEpoch,__ATOMIC_RELEASE);
        if(__atomic_load_n(&pmWakeInFlight,__ATOMIC_ACQUIRE)==0u) {
            __atomic_store_n(&pmWakeGen,myGen?myGen:__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE),__ATOMIC_RELEASE);
            __atomic_store_n(&pmWakeInFlight,1u,__ATOMIC_RELEASE);
            if(outEnterCall)*outEnterCall=pmWakeCall;
        }
        return true;
    }
    void enterAdmittedWorker(thread_call_t call) {
        if(!call)return;
        retain();
        if(thread_call_enter(call))release();
    }
    bool canDispatchPmCallbacks() {
        IOWorkLoop *loop=getWorkLoop();
        void *token=currentThreadToken();
        return !(loop && loop->inGate()) && !gStandbyMmioOpThreads.contains(token) &&
               !pmWakeThreads.contains(token) && !pmOffThreads.contains(token);
    }
    // lifecycleLock protects the provenance of each batch. A different
    // thread can cancel or harvest it before the registry writer returns.
    bool inRegistryStop() const {
        return gStandbyMmioOpThreads.contains(currentThreadToken()) &&
               __atomic_load_n(&gRegistryGate,__ATOMIC_ACQUIRE);
    }
    void promotePmAcksLocked(uint32_t &pending,bool &fromRegistry) {
        if(!pending)return;
        pmReadyFromRegistry|=fromRegistry || inRegistryStop();
        pmReadyToAck+=pending;
        pending=0u;
        fromRegistry=false;
    }
    // Only called off-gate while holding PmCallGuard, standbyEntryInFlight, pmWakeInFlight,
    // or inside finalizeStopOffGate()/free() strictly BEFORE PMstop().
    void flushReadyPmAcksOffGate() {
        for(;;) {
            uint32_t toAck=0;
            bool waitRegistry=false;
            {
                BackendGuard lguard(lifecycleLock);
                if(logicalPmReady() && pmReadyToAck) {
                    waitRegistry=pmReadyFromRegistry && __atomic_load_n(&gRegistryGate,__ATOMIC_ACQUIRE);
                    if(!waitRegistry) {
                        pmReadyFromRegistry=false;
                        toAck=pmReadyToAck;
                        pmReadyToAck=0u;
                    }
                } else if(!logicalPmReady()) {
                    pmReadyToAck=0u;
                    pmOffFromRegistry=pmWakeFromRegistry=pmReadyFromRegistry=false;
                }
            }
            if(waitRegistry){backendWait();continue;}
            if(!toAck)return;
            for(uint32_t i=0;i<toAck;++i)acknowledgeSetPowerState();
        }
    }
    void scheduleOrFlushReadyPmAcks(bool callerFlushesOffGate) {
        if(callerFlushesOffGate)return;
        if(canDispatchPmCallbacks()) {
            flushReadyPmAcksOffGate();
            return;
        }
        thread_call_t enterCall=nullptr;
        {
            BackendGuard guard(gBlankIntentLock);
            const uint64_t curEpoch=__atomic_load_n(&gAwakeStandbyEpoch,__ATOMIC_ACQUIRE);
            BackendGuard lguard(lifecycleLock);
            if(pmReadyToAck && !pmTransitionClosing) {
                (void)admitStandbyWorkerLifeLocked(__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE),curEpoch,&enterCall);
            }
        }
        enterAdmittedWorker(enterCall);
    }
    // All blocking physical wake attempts enter here off-gate.
    // Revalidates generation, epoch, ownership, and standby/sleep state before incrementing gPhysicalWakeInFlight,
    // so stale wake workers never fire after a newer PM-off and concurrent PM-off waits for wait_awake() to finish.
    bool runPhysicalWakeOffGate(uint64_t expectedGen,uint64_t expectedBlankEpoch,bool *outAwake) {
        if(outAwake)*outAwake=false;
        if(!&sheng_display_standby_wait_awake)return false;
        bool admitted=false;
        {
            BackendGuard guard(gBlankIntentLock);
            const bool genOk=!expectedGen || __atomic_load_n(&startupGen,__ATOMIC_ACQUIRE)==expectedGen;
            const bool epOk=!expectedBlankEpoch || __atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE)==expectedBlankEpoch;
            if(genOk && epOk && ownsBlankIntentLocked() &&
               !gStandbyEntryPending && !gBlankIntentStandbyOff && !systemSleepingNow()) {
                __atomic_add_fetch(&gPhysicalWakeInFlight,1u,__ATOMIC_SEQ_CST);
                admitted=true;
            }
        }
        if(!admitted)return false;
        int wakeSlot=-1;
        pmWakeThreads.enter(currentThreadToken(),wakeSlot);
        const bool awake=sheng_display_standby_wait_awake();
        const bool awakeReady=awake && (!&sheng_display_standby_clocks_gated || !sheng_display_standby_clocks_gated());
        pmWakeThreads.leave(wakeSlot);
        {
            BackendGuard guard(gBlankIntentLock);
            __atomic_sub_fetch(&gPhysicalWakeInFlight,1u,__ATOMIC_SEQ_CST);
        }
        if(outAwake)*outAwake=awakeReady;
        return true;
    }
    void completeStandbyOffOffGate(uint64_t expectedGen,uint64_t myEpoch) {
        // Wait for standbyHardwareBarriersActive() == false strictly OFF work-loop gate and OFF
        // gStandbyNotifyLock, then reacquire canonical workLoopGate -> gStandbyNotifyLock ->
        // gBlankIntentLock to commit physical standby notification. Keep pmOffThreads entered
        // across flushReadyPmAcksOffGate() so reentrant stop() inside acknowledgeSetPowerState() defers cleanly.
        int offSlot=-1;
        pmOffThreads.enter(currentThreadToken(),offSlot);
        for(;;) {
            while(standbyHardwareBarriersActive()) {
                flushReadyPmAcksOffGate();
                if((expectedGen && __atomic_load_n(&startupGen,__ATOMIC_ACQUIRE)!=expectedGen) ||
                   __atomic_load_n(&gAwakeStandbyEpoch,__ATOMIC_ACQUIRE)!=myEpoch) {
                    goto finish_standby_off;
                }
                backendWait();
            }
            if((expectedGen && __atomic_load_n(&startupGen,__ATOMIC_ACQUIRE)!=expectedGen) ||
               __atomic_load_n(&gAwakeStandbyEpoch,__ATOMIC_ACQUIRE)!=myEpoch)
                break;
            struct CommitArgs {
                uint64_t expectedGen;
                uint64_t myEpoch;
                bool retry;
                bool waitTeardownCommit;
            } cargs={expectedGen,myEpoch,false,false};
            auto commitAct=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
                auto *d=static_cast<NativeLegacyDisplay *>(owner);
                auto *a=static_cast<CommitArgs *>(a0);
                IOLock *lock=standbyNotifyLock();
                if(!lock)return kIOReturnSuccess;
                IOLockLock(lock);
                bool notifyNow=false;
                {
                    BackendGuard guard(gBlankIntentLock);
                    const bool genOk=!a->expectedGen || __atomic_load_n(&d->startupGen,__ATOMIC_ACQUIRE)==a->expectedGen;
                    const bool epOk=__atomic_load_n(&gAwakeStandbyEpoch,__ATOMIC_ACQUIRE)==a->myEpoch;
                    if(genOk && epOk && gStandbyEntryPending) {
                        if(!d->ownsBlankIntentLocked()) {
                            // Revoke took ownership of the pending standby commit in finalizeStopOffGate().
                            if(d->primarySingletonClaimed &&
                               __atomic_load_n(&gBlankIntentOwner,__ATOMIC_ACQUIRE)==d->displayId)
                                a->waitTeardownCommit=true;
                        } else if(standbyHardwareBarriersActive()) {
                            a->retry=true;
                        } else {
                            gStandbyEntryPending=false;
                            __atomic_store_n(&d->notifyOnlyWakePending,false,__ATOMIC_RELEASE);
                            if(&sheng_display_standby_notify)gPhysicalStandbyOff=true;
                            notifyNow=true;
                        }
                    }
                }
                if(notifyNow && &sheng_display_standby_notify)sheng_display_standby_notify(true);
                IOLockUnlock(lock);
                return kIOReturnSuccess;
            };
            if(IOWorkLoop *loop=getWorkLoop())(void)loop->runAction(commitAct,this,&cargs);
            else commitAct(this,&cargs,nullptr,nullptr,nullptr);
            if(cargs.retry)continue;
            if(cargs.waitTeardownCommit) {
                backendWait();
                continue;
            }
            break;
        }
    finish_standby_off:
        {
            BackendGuard guard(gBlankIntentLock);
            const uint64_t curEpoch=__atomic_load_n(&gAwakeStandbyEpoch,__ATOMIC_ACQUIRE);
            const bool pendingNow=gStandbyEntryPending;
            BackendGuard lguard(lifecycleLock);
            if(pmOffPendingAcks &&
               (!pendingNow || curEpoch!=myEpoch || pmOffAckEpoch!=curEpoch)) {
                if(pmOffAckEpoch==myEpoch || pmOffAckEpoch!=curEpoch) {
                    promotePmAcksLocked(pmOffPendingAcks,pmOffFromRegistry);
                }
            }
        }
        flushReadyPmAcksOffGate();
        pmOffThreads.leave(offSlot);
    }
    static void standbyEntryEntry(thread_call_param_t p0,thread_call_param_t) {
        auto *d=static_cast<NativeLegacyDisplay *>(p0);
        const uint64_t expectedGen=__atomic_load_n(&d->standbyEntryGen,__ATOMIC_ACQUIRE);
        __atomic_store_n(&d->standbyEntryThread,currentThreadToken(),__ATOMIC_RELEASE);
        for(;;) {
            const uint64_t myEpoch=__atomic_load_n(&d->standbyEntryEpoch,__ATOMIC_ACQUIRE);
            d->flushReadyPmAcksOffGate();
            bool pending=false;
            {
                BackendGuard guard(gBlankIntentLock);
                pending=gStandbyEntryPending && d->ownsBlankIntentLocked() &&
                    myEpoch==__atomic_load_n(&gAwakeStandbyEpoch,__ATOMIC_ACQUIRE);
            }
            if(pending)d->completeStandbyOffOffGate(expectedGen,myEpoch);
            BackendGuard guard(d->lifecycleLock);
            const bool genChanged=(expectedGen && __atomic_load_n(&d->startupGen,__ATOMIC_ACQUIRE)!=expectedGen);
            const bool moreEpoch=(!genChanged && __atomic_load_n(&d->standbyEntryEpoch,__ATOMIC_ACQUIRE)!=myEpoch);
            const bool moreAcks=(!genChanged && d->pmReadyToAck!=0u);
            if(!moreEpoch && !moreAcks) {
                __atomic_store_n(&d->standbyEntryThread,nullptr,__ATOMIC_RELEASE);
                __atomic_store_n(&d->standbyEntryInFlight,0u,__ATOMIC_RELEASE);
                break;
            }
        }
        d->release();
    }
    void completePmWakeOffGate(uint64_t expectedGen,uint64_t expectedBlankEpoch) {
        int wakeSlot=-1;
        pmWakeThreads.enter(currentThreadToken(),wakeSlot);
        bool awake=false;
        if(runPhysicalWakeOffGate(expectedGen,expectedBlankEpoch,&awake)) {
            struct WakeCommitArgs {
                uint64_t expectedGen;
                uint64_t expectedBlankEpoch;
                bool awake;
            } wargs={expectedGen,expectedBlankEpoch,awake};
            auto commitWakeAct=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
                auto *d=static_cast<NativeLegacyDisplay *>(owner);
                auto *a=static_cast<WakeCommitArgs *>(a0);
                bool stillCurrent=false;
                {
                    BackendGuard guard(gBlankIntentLock);
                    const bool genOk=!a->expectedGen || __atomic_load_n(&d->startupGen,__ATOMIC_ACQUIRE)==a->expectedGen;
                    const bool epOk=!a->expectedBlankEpoch || __atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE)==a->expectedBlankEpoch;
                    if(genOk && epOk && d->ownsBlankIntentLocked() && !d->panelPowerOff &&
                       !d->standbyRequested && !gStandbyEntryPending && !gBlankIntentStandbyOff) {
                        stillCurrent=true;
                        if(a->awake && !d->systemSleepingNow()) {
                            gPhysicalStandbyOff=false;
                            __atomic_store_n(&d->notifyOnlyWakePending,false,__ATOMIC_RELEASE);
                        }
                    }
                }
                if(!stillCurrent || d->isStoppingOrStopped())return kIOReturnSuccess;
                d->displayAwakeConfirmed=(a->awake && !d->systemSleepingNow());
                if(!d->sleepReplaceActive) {
                    // A failed attempt must not submit another wake from its
                    // own completion. The timer checks the frame budget first.
                    if(d->displayAwakeConfirmed)d->resumeSuspendedConfirmation();
                    else d->armSuspendedConfirmPoll();
                }
                return kIOReturnSuccess;
            };
            if(IOWorkLoop *loop=getWorkLoop())(void)loop->runAction(commitWakeAct,this,&wargs);
            else commitWakeAct(this,&wargs,nullptr,nullptr,nullptr);
        }
        {
            BackendGuard guard(gBlankIntentLock);
            const uint64_t curEpoch=__atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE);
            BackendGuard lguard(lifecycleLock);
            if(pmWakePendingAcks &&
               (pmWakeAckEpoch==expectedBlankEpoch || pmWakeAckEpoch!=curEpoch)) {
                promotePmAcksLocked(pmWakePendingAcks,pmWakeFromRegistry);
            }
        }
        flushReadyPmAcksOffGate();
        pmWakeThreads.leave(wakeSlot);
    }
    static void pmWakeEntry(thread_call_param_t p0,thread_call_param_t) {
        auto *d=static_cast<NativeLegacyDisplay *>(p0);
        const uint64_t expectedGen=__atomic_load_n(&d->pmWakeGen,__ATOMIC_ACQUIRE);
        for(;;) {
            const uint64_t myEpoch=__atomic_load_n(&d->pmWakeEpoch,__ATOMIC_ACQUIRE);
            d->completePmWakeOffGate(expectedGen,myEpoch);
            BackendGuard guard(d->lifecycleLock);
            const bool genChanged=(expectedGen && __atomic_load_n(&d->startupGen,__ATOMIC_ACQUIRE)!=expectedGen);
            const bool closing=d->pmTransitionClosing;
            const bool moreEpoch=(!genChanged && !closing && __atomic_load_n(&d->pmWakeEpoch,__ATOMIC_ACQUIRE)!=myEpoch);
            if(!moreEpoch) {
                __atomic_store_n(&d->pmWakeInFlight,0u,__ATOMIC_RELEASE);
                break;
            }
        }
        d->release();
    }
    static void offGateStopDrainEntry(thread_call_param_t p0,thread_call_param_t) {
        auto *d=static_cast<NativeLegacyDisplay *>(p0);
        const uint64_t expectedGen=d->stopDrainGen;
        const uint64_t expectedAwakeEpoch=d->stopDrainAwakeEpoch;
        const bool mmioKnownReady=d->stopDrainMmioKnownReady;
        __atomic_store_n(&d->stopDrainThread,currentThreadToken(),__ATOMIC_RELEASE);
        DrainStopStatus st=DrainStopStatus::NotReady;
        if(!d->isStoppingOrStopped() &&
           (!expectedGen || __atomic_load_n(&d->startupGen,__ATOMIC_ACQUIRE)==expectedGen) &&
           d->isBlankIntentAuthorized()) {
            // Common gStandbyMmioOpRefs power reservation and epoch/standby checks live
            // inside drainPendingBackendStops(), strictly off-gate and outside locks.
            st=drainPendingBackendStops(mmioKnownReady,0,0,true,expectedAwakeEpoch,d->displayId);
        }
        if(st==DrainStopStatus::Ok && !d->isStoppingOrStopped() &&
           (!expectedGen || __atomic_load_n(&d->startupGen,__ATOMIC_ACQUIRE)==expectedGen)) {
            struct ContArgs { uint64_t expectedGen; } cargs={expectedGen};
            auto contAct=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
                auto *disp=static_cast<NativeLegacyDisplay *>(owner);
                auto *a=static_cast<ContArgs *>(a0);
                if(disp->isStoppingOrStopped() ||
                   (a->expectedGen && __atomic_load_n(&disp->startupGen,__ATOMIC_ACQUIRE)!=a->expectedGen) ||
                   !disp->isBlankIntentAuthorized())
                    return kIOReturnSuccess;
                if(!disp->panelPowerOff && !disp->standbyRequested && disp->displayMmioReady()) {
                    if(disp->backendStartDeferred)(void)disp->ensureBackendStarted();
                    if(!disp->isBlankIntentAuthorized())return kIOReturnSuccess;
                    if(disp->postWakeReplaceRequired && disp->stepPostWakeReplaceLocked())return kIOReturnSuccess;
                    disp->resumeSuspendedConfirmation();
                }
                return kIOReturnSuccess;
            };
            if(IOWorkLoop *loop=d->getWorkLoop())(void)loop->runAction(contAct,d,&cargs);
            else contAct(d,&cargs,nullptr,nullptr,nullptr);
        } else if(st!=DrainStopStatus::Ok && hasPendingBackendStopFor()) {
            if(&sheng_display_standby_mmio_ready && prepareStopRetry()) {
                scheduleStopRetry();
            }
            if(st==DrainStopStatus::Contended && !d->isStoppingOrStopped() &&
               (!expectedGen || __atomic_load_n(&d->startupGen,__ATOMIC_ACQUIRE)==expectedGen)) {
                struct RearmArgs { uint64_t expectedGen; } rargs={expectedGen};
                auto rearmAct=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
                    auto *disp=static_cast<NativeLegacyDisplay *>(owner);
                    auto *a=static_cast<RearmArgs *>(a0);
                    if(disp->isStoppingOrStopped() ||
                       (a->expectedGen && __atomic_load_n(&disp->startupGen,__ATOMIC_ACQUIRE)!=a->expectedGen) ||
                       !disp->isBlankIntentAuthorized())
                        return kIOReturnSuccess;
                    if((disp->backendStartDeferred || disp->hasPendingStop()) &&
                       !disp->panelPowerOff && !disp->standbyRequested)
                        disp->ensurePendingConfirmArmed();
                    return kIOReturnSuccess;
                };
                if(IOWorkLoop *loop=d->getWorkLoop())(void)loop->runAction(rearmAct,d,&rargs);
                else rearmAct(d,&rargs,nullptr,nullptr,nullptr);
            }
        }
        __atomic_store_n(&d->stopDrainThread,nullptr,__ATOMIC_RELEASE);
        __atomic_store_n(&d->stopDrainInFlight,0u,__ATOMIC_RELEASE);
        d->release();
    }
    bool scheduleOffGatePendingStopDrainLocked(bool mmioKnownReady) {
        uint64_t awakeEpoch=0ull;
        {
            BackendGuard guard(gBlankIntentLock);
            if(!ownsBlankIntentLocked() || gBlankIntentStandbyOff || gStandbyEntryPending ||
               gPhysicalStandbyOff ||
               (&sheng_system_sleeping && __atomic_load_n(&sheng_system_sleeping,__ATOMIC_ACQUIRE)!=0u))
                return false;
            awakeEpoch=__atomic_load_n(&gAwakeStandbyEpoch,__ATOMIC_ACQUIRE);
        }
        thread_call_t call=__atomic_load_n(&stopDrainCall,__ATOMIC_ACQUIRE);
        if(!call) {
            thread_call_t cand=thread_call_allocate(&NativeLegacyDisplay::offGateStopDrainEntry,this);
            if(!cand) {
                if(&sheng_display_standby_mmio_ready && prepareStopRetry())scheduleStopRetry();
                return false;
            }
            bool installed=false;
            {
                BackendGuard guard(lifecycleLock);
                const uint32_t life=__atomic_load_n(&lifecycleState,__ATOMIC_ACQUIRE);
                if(life==kLifeStarting || life==kLifeActive) {
                    if(!stopDrainCall){stopDrainCall=cand;installed=true;}
                    call=stopDrainCall;
                }
            }
            if(!installed)thread_call_free(cand);
            if(!call)return false;
        }
        {
            BackendGuard guard(lifecycleLock);
            const uint32_t life=__atomic_load_n(&lifecycleState,__ATOMIC_ACQUIRE);
            if(life!=kLifeStarting && life!=kLifeActive)return false;
            if(__atomic_load_n(&stopDrainInFlight,__ATOMIC_ACQUIRE)!=0u)return true;
            stopDrainGen=__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE);
            stopDrainAwakeEpoch=awakeEpoch;
            stopDrainMmioKnownReady=mmioKnownReady;
            __atomic_store_n(&stopDrainInFlight,1u,__ATOMIC_RELEASE);
        }
        retain();
        if(thread_call_enter(call))release();
        return true;
    }
    DrainStopStatus drainPendingBackendStop() {
        // M10: Never invoke external provider ops->stop() while holding the work-loop gate.
        // Transfer pending activation drainage to an independent off-gate worker and return
        // Contended so gated startup/wake paths arm a generation-checked continuation.
        if(!displayMmioReady())return DrainStopStatus::NotReady;
        if(!hasPendingStop())return DrainStopStatus::Ok;
        return scheduleOffGatePendingStopDrainLocked(true) ? DrainStopStatus::Contended : DrainStopStatus::NotReady;
    }
    void reconcileUnavailableBackendLocked() {
        if(backendActive) {
            backendActive=false;
            hasBackendLayout=false;
            backendStartedGen=0;
            backendStartedOps=nullptr;
        }
        if(ml) {
            // Read configured fb-half mode strictly outside interrupt-disabling mlLock().
            const uint8_t halfTr=configuredHalfCopyTransfer(halfOfferFormat());
            const IOInterruptState st=mlLock();
            ml->maxLayers=1u;
            __atomic_store_n(&ml->active,false,__ATOMIC_RELEASE);
            ml->ubwcEnabled=false;
            ml->ubwcCaps=0;
            ml->yuvEnabled=false;
            ml->fp16Enabled=false;
            ml->tenBitEnabled=false;
            mlSyncCapabilitySnapshotLocked();
            const bool gopCopied=ml->gopHasCopiedDesktop;
            for(auto &plan:ml->plans)if(plan.valid)plan.incompatible=!mlPlanCopyRepresentable(plan,true,halfTr,gopCopied);
            ++ml->valEpoch;
            mlUnlock(st);
        }
        publishSingleLayerFallback();
    }
    BackendStartStatus ensureBackendStarted() {
        if(!isBlankIntentAuthorized()) {
            backendStartDeferred=false;
            return BackendStartStatus::Contended;
        }
        const bool wasDeferred=backendStartDeferred;
        RetiringBacking evicted[kProtectedScanoutSlots]={};
        unsigned evictedCount=0u;
        BackendStartStatus status=BackendStartStatus::Failed;
        {
            const ActiveDpuBackend b=loadActiveDpuBackend();
            if(b.contended){backendStartDeferred=true;return BackendStartStatus::Contended;}
            if(!b.ops || !b.ops->start) {
                backendStartDeferred=false;
                if(wasDeferred || ml || backendActive)reconcileUnavailableBackendLocked();
                return BackendStartStatus::Absent;
            }
            if(backendActive && b.gen==backendStartedGen && b.ops==backendStartedOps){backendStartDeferred=false;return BackendStartStatus::Active;}
            backendStartDeferred=true;
            const auto drain=drainPendingBackendStop();
            if(drain==DrainStopStatus::Contended)return BackendStartStatus::Contended;
            if(drain==DrainStopStatus::NotReady)return BackendStartStatus::NotReady;
            const uint64_t activation=reserveBackendStart(b,displayId);
            if(!activation)return BackendStartStatus::Contended;
            uint32_t w=0,h=0;getDisplayDimensions(&w,&h);
            if((b.ops->stop && &sheng_display_standby_mmio_ready && !prepareStopRetry()) || !displayMmioReady()) {
                finishBackendStart(false);
                return BackendStartStatus::NotReady;
            }
            const bool started=b.ops->start(b.ops->context,w,h,vsyncHz?vsyncHz:native_legacy_refresh_hz());
            finishBackendStart(started);
            if(started) {
                backendActive=true;
                backendStartedGen=b.gen;
                backendStartedOps=b.ops; // identity only, never dereferenced by the display
                backendActivationSeq=activation;
                hasBackendLayout=false;
                backendStartDeferred=false;
                if(backendFlipDeferred && !backendFlipBoot && backendFlipSlot>=0 &&
                   backendFlipSlot<int(kDirectSlots) && !directSlots[backendFlipSlot].ubwc.active) {
                    backendFlipNeedsReslot=true;
                }
                maybeInitMultiLayer(b.ops,evicted,&evictedCount);
                status=BackendStartStatus::Active;
            } else {
                backendStartDeferred=false;
                reconcileUnavailableBackendLocked();
                status=BackendStartStatus::Failed;
            }
        }
        // Destroy evicted cached slot backings strictly after all startup backend pins release (R8-M1).
        for(unsigned i=0;i<evictedCount;++i)evicted[i].release();
        return status;
    }
    // Registration can follow an empty registry at startup or replace an
    // active generation. Neither updates this work loop's deferred flag.
    void refreshFrameBackend() {
        if(!directOn)return;
        const bool current=backendActive && backendStartedGen==__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE);
        const bool haveOps=__atomic_load_n(&gDpuBackendOps,__ATOMIC_ACQUIRE)!=nullptr;
        // Reconcile if deferred, if an active backend was replaced/unregistered, or if a new backend registered.
        if(!backendStartDeferred && current)return;
        if(!backendStartDeferred && !backendActive && !ml && !haveOps)return;
        if(canTimerKickNow())(void)ensureBackendStarted();
    }
    // Distinguishing refusals: for the Sheng DPU9 backend canScanout() only reports layout support (it is also false
    // when the backend is stopped), while present() is also false while an earlier commit is unlatched. ABI v1 gives no
    // refusal reason, so "canScanout() && !present()" is a conservative Busy classification, and any other refusal while
    // a backend owns scanout is treated the same conservative way. A backend without canScanout() cannot be classified
    // and keeps the legacy fallback only while no backend has ever owned scanout.
    bool submitDeadlineExpired(const OriginalLegacySwapRequest *request,uint64_t absDeadline=0ull) {
        if(absDeadline && mach_absolute_time()>=absDeadline)return true;
        if(request && backendFlipDeferred && backendFlipRequest==request && backendFlipExpired(mach_absolute_time()))return true;
        if(request && reslotBudgetExpired(request))return true;
        return false;
    }
    enum class BootCaller : uint8_t { None, Blank, Copy, Recovery, Teardown };
    bool ownsDirectSubmission() const {
        return slotSubmission && slotSubmission==__atomic_load_n(&gScanoutSubmission,__ATOMIC_ACQUIRE);
    }
    static bool linearEligible(uint64_t anchor) {
        if(&native_dpu_ubwc_companion_matches)return native_dpu_ubwc_companion_matches(anchor,nullptr,false);
        return !&native_dpu_retain_ubwc_companion;
    }
    bool programLinear(const ActiveDpuBackend &b,uint32_t iova,uint32_t stride,uint64_t &submission,
                       const OriginalLegacySwapRequest *deadlineReq,BootCaller caller,uint64_t stagedAfter,
                       uint64_t absDeadline=0ull,bool *outMmioBlocked=nullptr) {
        if(outMmioBlocked)*outMmioBlocked=false;
        // Serialize writes with start, unpublication and stop. A pinned idle
        // backend may decline a frame and let its own display program it.
        BackendGuard guard(gLifecycleLock);
        const auto &a=gActivation;
        const bool ownIdle=backendActive && !backendOwned && a.state==ActivationState::Active &&
            a.displayId==displayId && a.activationSeq==backendActivationSeq && a.gen==b.gen && a.ops==b.ops;
        if(a.state!=ActivationState::Empty && !ownIdle)return false;
        if(__atomic_load_n(&gRoutingDetached,__ATOMIC_ACQUIRE) ||
           (caller==BootCaller::Teardown && !ownsDirectSubmission()) ||
           (stagedAfter && stagedAfter!=__atomic_load_n(&gScanoutSubmission,__ATOMIC_ACQUIRE)))return false;
        if(__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE)!=b.gen)return false;
        if(!mdp || !displayMmioReadyForActiveOp()) {
            if(outMmioBlocked)*outMmioBlocked=true;
            return false;
        }
        const bool checkFlipSince=deadlineReq && backendFlipDeferred && backendFlipRequest==deadlineReq;
        const uint64_t flipSince=checkFlipSince?backendFlipSince:0ull;
        const uint64_t reslotStart=deadlineReq?reslotSince(deadlineReq):0ull;
        auto expiredNow=[&]() -> bool {
            const uint64_t now=mach_absolute_time();
            if(absDeadline && now>=absDeadline)return true;
            if(checkFlipSince && now>=flipSince) {
                uint64_t ns=0;absolutetime_to_nanoseconds(now-flipSince,&ns);
                if(ns>=kBackendFlipRetryNs)return true;
            }
            if(reslotStart && now>=reslotStart) {
                uint64_t ns=0;absolutetime_to_nanoseconds(now-reslotStart,&ns);
                if(ns>=kBackendFlipRetryNs)return true;
            }
            return false;
        };
        if(expiredNow())return false;
        const DisplayMmioGuard mmioGuard;
        if(!mmioGuard.entered()) {
            if(outMmioBlocked)*outMmioBlocked=true;
            return false;
        }
        if(expiredNow())return false;
        // Invalidate older polls before the first write, in hardware order.
        submission=__atomic_add_fetch(&gScanoutSubmission,1ull,__ATOMIC_ACQ_REL);
        for(uint32_t vig:kVig){mdp[(vig+0x14)/4]=iova;mdp[(vig+0x24)/4]=stride&0xffff;}
        __asm__ volatile("dsb sy" ::: "memory");
        mdp[kCtlFlush/4]=0x3;
        __asm__ volatile("dsb sy" ::: "memory");
        return true;
    }
    FlipOutcome flip(uint32_t iova,uint32_t stride,const DirectSlot *slot,
                     const OriginalLegacySwapRequest *deadlineReq,BootCaller caller,
                     uint64_t stagedAfter,uint64_t submitWakeCycle,uint64_t absDeadline=0ull) {
        lastFlipContended=false;
        const native_dpu::UbwcInfo ubwc=(slot && slot->ubwc.active)?slot->ubwc:native_dpu::UbwcInfo{};
        const uint32_t effStride=ubwc.active?ubwc.pixelPitch:stride;
        if(backendStartDeferred) {
            const BackendStartStatus st=ensureBackendStarted();
            if(st==BackendStartStatus::Active) {
                if(slot && (ml || !ubwc.active)) {
                    // Deferred startup just completed on a pre-startup linear slot: restart mapping & fencing
                    // so any registered UBWC companion is resolved and fenced before submission.
                    hasBackendLayout=false;
                    return FlipOutcome::NeedsReslot;
                }
            } else if(st==BackendStartStatus::Contended || st==BackendStartStatus::NotReady) {
                lastFlipContended=true;
                hasBackendLayout=false;
                return ubwc.active ? FlipOutcome::Unsubmitted : FlipOutcome::Busy;
            }
            // Absent or Failed: backendStartDeferred is now cleared; fall through to backendOwned / linear fallback.
        }
        const ActiveDpuBackend b=loadActiveDpuBackend();
        if(b.contended){lastFlipContended=true;return FlipOutcome::Busy;}
        if((slot && deadlineReq && fenceBackendGen!=b.gen) ||
           (stagedAfter && (stagedGeneration!=b.gen ||
            stagedAfter!=__atomic_load_n(&gScanoutSubmission,__ATOMIC_ACQUIRE)))) {
            lastFlipContended=true;
            return FlipOutcome::Busy;
        }
        uint64_t &submission=slot?slotSubmission:bootSubmission;
        bool reservationActive=false;
        auto reserveSlot=[&]() {
            if(!slot || reservationActive)return true;
            reservationActive=reserveScanout(displayId,unsigned(slot-directSlots),slot->anchorPhysical,slot->physical);
            if(!reservationActive) {
                // Another display may have replaced the PTEs since directSlot().
                // Re-map and re-fence on retry, without claiming the pipes.
                lastFlipContended=true;
                backendFlipNeedsReslot=true;
            }
            return reservationActive;
        };
        auto removeSpeculativeRetiringKeyLocked=[&](uint64_t key) {
            if(!key)return;
            const uint32_t pmask=__atomic_load_n(&gProtectedSlotMask,__ATOMIC_ACQUIRE);
            if(__atomic_load_n(&gProtectedOwnerDisplayId,__ATOMIC_ACQUIRE)==displayId) {
                for(unsigned k=0;k<kProtectedScanoutSlots;++k) {
                    if(!(pmask&(1u<<k)))continue;
                    if(__atomic_load_n(&gProtectedSlotAnchor[k],__ATOMIC_ACQUIRE)==key ||
                       __atomic_load_n(&gProtectedSlotPhysical[k],__ATOMIC_ACQUIRE)==key)return;
                }
            }
            uint32_t cnt=__atomic_load_n(&gRetiringKeyCount,__ATOMIC_RELAXED);
            if(cnt>kRetiringScanoutKeys)cnt=kRetiringScanoutKeys;
            uint32_t out=0;
            for(uint32_t i=0;i<cnt;++i) {
                const RetiringKeyEntry e=retiringEntry(i);
                // R12-B6: Only remove speculative entries owned by THIS display instance.
                if(e.key==key && e.ownerDisplayId==displayId && e.unconfirmed==0u)continue;
                storeRetiringEntry(out++,e);
            }
            if(out!=cnt)__atomic_store_n(&gRetiringKeyCount,out,__ATOMIC_RELEASE);
        };
        auto rollbackPendingSubmit=[&]() {
            if(!reservationActive)return;
            const uint64_t seq=lockRetiringKeys();
            clearScanoutReservation(displayId);
            removeSpeculativeRetiringKeyLocked(slot->anchorPhysical);
            removeSpeculativeRetiringKeyLocked(slot->physical);
            unlockRetiringKeys(seq);
            if(&native_adreno_scanout_released)native_adreno_scanout_released();
        };
        auto mappingValid=[&]() {
            if(!slot)return true;
            if(slot->mappedBackendGen!=b.gen || slot->mappedActivationSeq!=backendActivationSeq)return false;
            if(!ubwc.active)return linearEligible(slot->anchorPhysical);
            return &native_dpu_ubwc_ready && native_dpu_ubwc_ready() &&
                &native_dpu_ubwc_companion_matches &&
                native_dpu_ubwc_companion_matches(slot->anchorPhysical,slot->compMemory,true);
        };
        if(backendActive && b.gen==backendStartedGen && b.ops &&
           (b.ops->present || (nativeDpuBackendHasV2(b.ops) && b.ops->presentWithBackground))) {
            if(!mappingValid()) {
                hasBackendLayout=false;
                return FlipOutcome::NeedsReslot;
            }
            if(!displayMmioReadyForActiveOp()){lastFlipContended=true;hasBackendLayout=false;return ubwc.active ? FlipOutcome::Unsubmitted : FlipOutcome::Busy;}
            if(submitDeadlineExpired(deadlineReq,absDeadline) || (caller==BootCaller::Teardown && !ownsDirectSubmission())) {
                lastFlipContended=true;
                return FlipOutcome::Busy;
            }
            uint32_t w=0,h=0;getDisplayDimensions(&w,&h);
            native_dpu::LayerDesc layer={};
            layer.active=true;
            layer.mrEligible=!ubwc.active;
            layer.format=native_dpu::kFmtBgra8;
            layer.stride=effStride;
            layer.iova=iova;
            layer.geom={0,0,w,h,0,0,w,h};
            layer.ubwc=ubwc;
            if(slot)layer.surface={slot->physical,slot->midPhysical,slot->lastPhysical,slot->iova,slot->pages,slot->used,slot->anchorPhysical};
            const auto fl=native_dpu::FetchLayout::fromLayers(&layer,1u,0u);
            const bool fastFlip=hasBackendLayout && !needsFullRedrawAfterWake && fl.matches(lastBackendLayout);
            if(!reserveSlot())return FlipOutcome::Busy;
            const bool layoutKnown=b.ops->canScanout!=nullptr;
            const bool layoutSupported=!layoutKnown || b.ops->canScanout(b.ops->context,&layer,1u);
            if(layoutSupported) {
                if(!mappingValid()) {
                    rollbackPendingSubmit();
                    hasBackendLayout=false;
                    return FlipOutcome::NeedsReslot;
                }
                if(!displayMmioReadyForActiveOp() || submitDeadlineExpired(deadlineReq,absDeadline) ||
                   __atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE)!=b.gen) {
                    lastFlipContended=true;
                    rollbackPendingSubmit();
                    hasBackendLayout=false;
                    return FlipOutcome::Busy;
                }
                const bool presented=(nativeDpuBackendHasV2(b.ops) && b.ops->presentWithBackground)
                    ? b.ops->presentWithBackground(b.ops->context,&layer,1u,0u,fastFlip,nullptr)
                    : b.ops->present(b.ops->context,&layer,1u,fastFlip,nullptr);
                if(presented) {
                    // The exclusive activation and generation pin exclude
                    // other submissions until this acceptance is published.
                    submission=__atomic_add_fetch(&gScanoutSubmission,1ull,__ATOMIC_ACQ_REL);
                    {
                        BackendGuard guard(gLifecycleLock);
                        __atomic_store_n(&gRoutingDetached,false,__ATOMIC_RELEASE);
                    }
                    lastBackendLayout=fl;
                    hasBackendLayout=true;
                    if(slot)needsFullRedrawAfterWake=false;
                    backendOwned=true;
                    pendingStride=effStride;
                    lastFlipUsedBackend=true;
                    lastFlipBackendGen=b.gen;
                    // Publish accepted commit ownership while b still pins both table and context.
                    if(slot && deadlineReq)beginSlotConfirmation(deadlineReq,int(slot-directSlots),submitWakeCycle);
                    else if(!slot)beginBootConfirmation(deadlineReq,caller,submitWakeCycle);
                    armVblankFor(vblankRegistration(),true);
                    return FlipOutcome::Submitted;
                }
            }
            hasBackendLayout=false;
            if(__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE)!=b.gen) {
                lastFlipContended=true;
                rollbackPendingSubmit();
                return FlipOutcome::Busy;
            }
            if(backendOwned || (layoutKnown && layoutSupported)) {
                // Only a live provider's refusal of a supported presentation
                // can imply an earlier commit still owns the pipes.
                backendOwned=true;
                rollbackPendingSubmit();
                return ubwc.active && layoutKnown && !layoutSupported ? FlipOutcome::Unsubmitted : FlipOutcome::Busy;
            }
            // Retain the same reservation through a permitted linear fallback.
        } else if(backendOwned) {
            // Backend stopped, unregistered, or replaced without startDirect(): do not take the pipes back linearly.
            hasBackendLayout=false;
            return ubwc.active ? FlipOutcome::Unsubmitted : FlipOutcome::Busy;
        }
        if(ubwc.active || !displayMmioReadyForActiveOp()) {
            // Never scan out compressed UBWC pixels or touch raw VIG/CTL MMIO when clocks may be gated.
            rollbackPendingSubmit();
            return FlipOutcome::Unsubmitted;
        }
        // R12-I7: Verify linear eligibility before any raw VIG/CTL programming (even if backend changed pre-ownership).
        if(slot && !linearEligible(slot->anchorPhysical)) {
            rollbackPendingSubmit();
            hasBackendLayout=false;
            return FlipOutcome::NeedsReslot;
        }
        if(!reserveSlot())return FlipOutcome::Busy;
        bool mmioBlocked=false;
        if(!programLinear(b,iova,effStride,submission,deadlineReq,caller,stagedAfter,absDeadline,&mmioBlocked)) {
            rollbackPendingSubmit();
            hasBackendLayout=false;
            if(mmioBlocked)return FlipOutcome::Unsubmitted;
            lastFlipContended=true;
            return FlipOutcome::Busy;
        }
        pendingStride=effStride;
        lastFlipUsedBackend=false;
        lastFlipBackendGen=0;
        if(slot && deadlineReq)beginSlotConfirmation(deadlineReq,int(slot-directSlots),submitWakeCycle);
        armVblankFor(vblankRegistration(),true);
        return FlipOutcome::Submitted;
    }
    // Bounded deferral of a frame the backend refused while busy: retried from a dedicated 500 us latch-timer cadence
    // for at most kBackendFlipRetryNs (50 ms), then dropped as a safe failure (the previous frame stays on screen).
    // Boot latch confirmation polls at 500 us for the first 50 ms, then backs off to 2000 us up to a hard
    // kBackendConfirmTimeoutNs (500 ms in mach_absolute_time() running time) deadline checked before polling.
    // Slot latch confirmation uses armLatchTimer() (PLL / 150 us fine schedule) for the first 50 ms, then backs
    // off to 2000 us up to the same hard 500 ms deadline. When MMIO is gated, confirmation suspends on a
    // non-MMIO 10 ms readiness check until wake or the 500 ms deadline.
    static constexpr uint64_t kBackendFlipRetryNs=50000000ull;
    static constexpr uint64_t kBackendConfirmTimeoutNs=500000000ull;
    bool backendFlipDeferred=false,backendFlipBoot=false;
    bool backendBootConfirmPending=false;      // boot flip submitted (backend or linear), latch not yet confirmed
    bool bootConfirmUsedBackend=false;
    uint64_t backendBootConfirmSince=0;
    uint64_t backendBootConfirmGen=0;
    const OriginalLegacySwapRequest *backendBootConfirmRequest=nullptr;
    BootCaller backendBootConfirmCaller=BootCaller::None;
    BootCaller backendFlipBootCaller=BootCaller::None;
    const OriginalLegacySwapRequest *backendFlipRequest=nullptr;
    int backendFlipSlot=-1;
    uint32_t backendFlipStride=0;
    uint64_t backendFlipSince=0;
    void clearFenceIdentity() {
        disarmFenceWatch();
        if(fenceTimer)fenceTimer->cancelTimeout();
        fenceFor=nullptr;fenceForGen=0;fenceMemory=nullptr;
        fencePhysical=0;fenceMidPhysical=0;fenceLastPhysical=0;fenceMapGen=0;fenceBackendGen=0;
        fenceUbwcActive=false;fenceUsedBackend=false;fenceCapturedBothRings=false;
        fenceTarget=0;fenceTarget1=0;fenceSince=0;fenceCaptured=false;fenceSlow=false;
        e1HaveSurf=false;e1SurfTarget[0]=e1SurfTarget[1]=0;e1SurfEpoch=0;
        e1StartUs=e1SurfReadyUs=e1GlobalReadyUs=0;e1Flags=0;
    }
    void releaseFenceForRequest(const OriginalLegacySwapRequest *request) {
        if(request && fenceFor==request)clearFenceIdentity();
    }
    void releaseAbandonedFenceLocked(const OriginalLegacySwapRequest *request) {
        if(!request || fenceFor!=request)return;
        clearFenceIdentity();
        if(transferred && !latchRequest && !gpuRequest && !stagedRequest &&
           !backendFlipDeferred && !backendBootConfirmPending && !snapshotPin.hasDeferredRetire()) {
            transferred=false;
            timedKickDeferred=false;
            if(pendingSwapRequest()) {
                pendingQueueKick=true;
                ensurePendingConfirmArmed();
            }
        }
    }
    void clearBackendFlip(bool republish=true) {
        const bool hadDeferredSlot=(backendFlipDeferred && !backendFlipBoot && backendFlipSlot>=0);
        const OriginalLegacySwapRequest *prevReq=backendFlipRequest;
        backendFlipDeferred=false;backendFlipBoot=false;backendFlipBootCaller=BootCaller::None;
        backendFlipRequest=nullptr;backendFlipSlot=-1;backendFlipStride=0;backendFlipSince=0;
        backendFlipWakeCycle=0ull;
        backendFlipNeedsReslot=false;
        // R11-B3 / R12-B3: Release fence ownership by logical request on deferred exit.
        if(hadDeferredSlot && prevReq)releaseFenceForRequest(prevReq);
        if(republish && hadDeferredSlot)publishProtectedScanoutState();
    }
    void clearBootConfirm() {
        backendBootConfirmPending=false;bootConfirmUsedBackend=false;backendBootConfirmSince=0;backendBootConfirmGen=0;
        backendBootConfirmRequest=nullptr;backendBootConfirmCaller=BootCaller::None;
        bootConfirmWakeCycle=0ull;
    }
    uint32_t scanoutSlotMask() const {
        uint32_t mask=0;
        auto include=[&](int slot) {
            if(slot>=0 && unsigned(slot)<mlSlotCount())mask|=1u<<unsigned(slot);
        };
        include(shownSlot);include(pendingSlot);
        if(ml) {
            for(auto slot:ml->shownSlots)include(slot);
            for(auto slot:ml->pendingSlots)include(slot);
        }
        return mask;
    }
    void cancelBackendCommit() {
        clearBackendFlip();
        if(latchRequest) {
            if(ml) {
                for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
                    const int ps=ml->pendingSlots[l];
                    if(ps>=0 && ps<int(MultiLayerState::kMaxSlots))unconfirmedSlotMask|=(1u<<unsigned(ps));
                }
            } else if(pendingSlot>=0 && pendingSlot<int(kDirectSlots)) {
                unconfirmedSlotMask|=(1u<<unsigned(pendingSlot));
            }
        }
        if(backendBootConfirmPending) {
            if(ml) {
                for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
                    const int ss=ml->shownSlots[l];
                    if(ss>=0 && ss<int(MultiLayerState::kMaxSlots))unconfirmedSlotMask|=(1u<<unsigned(ss));
                }
            } else if(shownSlot>=0 && shownSlot<int(kDirectSlots)) {
                unconfirmedSlotMask|=(1u<<unsigned(shownSlot));
            }
            bootScanoutUncertain=true;
        }
        clearBootConfirm();
        settleSupersededPostWakeAttemptLocked();
        latchSubmitWakeCycle=0ull;
        latchUsedBackend=false;latchBackendGen=0;
        backendConfirmSuspended=false;
        pendingQueueKick=false;
    }
    void armTimerWithUsLocked(IOTimerEventSource *timer,uint32_t us,bool markSuspendedPoll,bool preserveEarlier) {
        if(!timer)return;
        uint64_t delta=0;nanoseconds_to_absolutetime(uint64_t(us)*1000ull,&delta);
        const uint64_t want=mach_absolute_time()+delta;
        if(preserveEarlier && latchTimerDeadlineAbs && latchTimerDeadlineAbs<=want) {
            if(markSuspendedPoll)suspendedPollArmed=true;
            return;
        }
        suspendedPollArmed=markSuspendedPoll;
        latchTimerDeadlineAbs=want;
        timer->setTimeoutUS(us);
    }
    void armTimerWakeAtLocked(IOTimerEventSource *timer,uint64_t deadline) {
        if(!timer)return;
        suspendedPollArmed=false;
        latchTimerDeadlineAbs=deadline;
        timer->wakeAtTime(deadline);
    }
    void armBackendFlipRetry() {
        latchCoarseWake=false;
        armTimerWithUsLocked(latchTimer?latchTimer:wakeTimer,500u,false,false);
    }
    void armBackendFlipRetryPreserving() {
        latchCoarseWake=false;
        armTimerWithUsLocked(latchTimer?latchTimer:wakeTimer,500u,false,true);
    }
    void armBackendRecoveryTimer() {
        latchCoarseWake=false;
        armTimerWithUsLocked(latchTimer?latchTimer:wakeTimer,2000u,false,false);
    }
    void armBackendRecoveryTimerPreserving() {
        latchCoarseWake=false;
        armTimerWithUsLocked(latchTimer?latchTimer:wakeTimer,2000u,false,true);
    }
    enum class ConfirmedScanout { None, Slot, Boot, Recovery };
    // A delayed failure or teardown cannot revive hardware keys already
    // released by a newer latch. Pending requests still need their own poll.
    void discardReplacedSlotsLocked() {
        const unsigned count=mlSlotCount();
        for(unsigned k=0;k<count;++k) {
            if(submittedAt[k]>=gConfirmedSubmission)continue;
            unconfirmedSlotMask&=~(1u<<k);
            if(shownSlot==int(k))shownSlot=-1;
            if(ml) {
                for(unsigned l=0;l<native_dpu::kMaxLayers;++l)
                    if(ml->shownSlots[l]==int(k))ml->shownSlots[l]=-1;
            }
        }
    }
    bool publishProtectedScanoutState(ConfirmedScanout confirmed=ConfirmedScanout::None,bool retiring=false,RetiringBacking *outReplaced=nullptr) {
        RetiringBacking replaced[kProtectedScanoutSlots]={};
        const bool confirmedReplacement=confirmed!=ConfirmedScanout::None;
        uint64_t releaseProviderResGen=0ull;
        const uint64_t seq=lockRetiringKeys();
        if(confirmedReplacement) {
            // Recheck under the publication lock. A later submission can
            // finish and retire even between the CTL read and this point.
            // Keep the entire table (including overflow) on a stale poll.
            const bool boot=confirmed==ConfirmedScanout::Boot || confirmed==ConfirmedScanout::Recovery;
            const uint64_t submission=boot?bootSubmission:slotSubmission;
            if(!submission || submission!=__atomic_load_n(&gScanoutSubmission,__ATOMIC_ACQUIRE)) {
                unlockRetiringKeys(seq);
                return false;
            }
            gConfirmedSubmission=submission;
            // A canceled GPU offer can still own the writer. Its completion
            // must not change the desktop state of this replacement.
            gpuWriterGen=0;
            unconfirmedSlotMask=0;
            bootScanoutUncertain=false;
            backendConfirmSuspended=false;
            if(boot) {
                directBoot=true;shownSlot=-1;shownStride=kBootStride;
                gopHasCopiedDesktop=false;
                if(ml) {
                    // Recovery releases the old slots before the interrupted
                    // request can run again. Remember what it must replace.
                    if(confirmed==ConfirmedScanout::Recovery) {
                        ml->recoveryNeedsFullFrame=true;
                        uint32_t required=0x80000001u | __atomic_load_n(&ml->requiredUpdates,__ATOMIC_RELAXED);
                        for(unsigned l=0;l<native_dpu::kMaxLayers;++l)
                            if(ml->curLayerState[l].active || ml->shownSlots[l]>=0)required|=1u<<l;
                        __atomic_store_n(&ml->requiredUpdates,required,__ATOMIC_RELEASE);
                    } else if(!ml->recoveryNeedsFullFrame)__atomic_store_n(&ml->requiredUpdates,0u,__ATOMIC_RELEASE);
                    releaseProviderResGen=ml->reservedBackendGen;
                    resetMultiLayerStateFields();
                    mlSyncValidatedState();
                }
            } else if(ml) {
                gopHasCopiedDesktop=false;
                const IOInterruptState mlSt=mlLock();
                for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
                    const int ps=ml->pendingSlots[l];
                    ml->shownSlots[l]=ps;
                    ml->pendingSlots[l]=-1;
                    ml->curLayerState[l]=ml->nextLayerState[l];
                    if(ps>=0 && ps<int(MultiLayerState::kMaxSlots))submittedAt[ps]=submission;
                }
                ml->curBackground=ml->nextBackground;
                ml->inheritPendingLayers=false;
                ml->gopHasCopiedDesktop=false;
                ++ml->valEpoch;
                mlUnlock(mlSt);
                if(ml->pendingFullReplacement)ml->recoveryNeedsFullFrame=false;
                if(!ml->recoveryNeedsFullFrame) {
                    const bool unknown=ml->shownSlots[0]>=0 && !ml->curLayerState[0].active;
                    __atomic_store_n(&ml->requiredUpdates,unknown?1u:0u,__ATOMIC_RELEASE);
                }
                ml->pendingFullReplacement=false;
                ml->reservedSlotMask=0u;
                ml->reservedBackendGen=0ull;
                ml->pendingHasCounter=false;
                ml->pendingActiveCount=0u;
                shownSlot=ml->shownSlots[0];pendingSlot=-1;
                if(pendingStride)shownStride=pendingStride;
            } else {
                gopHasCopiedDesktop=false;
                shownSlot=pendingSlot;pendingSlot=-1;
                if(shownSlot>=0)submittedAt[shownSlot]=submission;
                if(pendingStride)shownStride=pendingStride;
            }
        }
        discardReplacedSlotsLocked();
        DirectSlot *pool=mlSlotPool();
        const unsigned slotCount=mlSlotCount();
        uint32_t liveMask=unconfirmedSlotMask,armedMask=0;
        if(ml) {
            for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
                const int ss=ml->shownSlots[l];
                if(ss>=0 && ss<int(MultiLayerState::kMaxSlots))liveMask|=(1u<<unsigned(ss));
                const int ps=ml->pendingSlots[l];
                if(ps>=0 && ps<int(MultiLayerState::kMaxSlots) && slotSubmission>=gConfirmedSubmission)
                    armedMask|=(1u<<unsigned(ps));
            }
        } else {
            if(shownSlot>=0 && shownSlot<int(kDirectSlots))liveMask|=(1u<<unsigned(shownSlot));
            if(pendingSlot>=0 && pendingSlot<int(kDirectSlots) && slotSubmission>=gConfirmedSubmission)
                armedMask|=(1u<<unsigned(pendingSlot));
        }
        liveMask|=armedMask;
        uint32_t queued=0;
        if(ml) {
            for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
                const int ts=ml->stagedSlots[l];
                if(ts>=0 && ts<int(MultiLayerState::kMaxSlots))queued|=(1u<<unsigned(ts));
            }
        } else {
            if(stagedSlot>=0 && stagedSlot<int(kDirectSlots))queued|=(1u<<unsigned(stagedSlot));
            if(backendFlipDeferred && !backendFlipBoot && backendFlipSlot!=pendingSlot &&
               backendFlipSlot>=0 && backendFlipSlot<int(kDirectSlots))queued|=(1u<<unsigned(backendFlipSlot));
        }

        const uint32_t prevMask=__atomic_load_n(&gProtectedSlotMask,__ATOMIC_RELAXED);
        const uint64_t prevOwner=__atomic_load_n(&gProtectedOwnerDisplayId,__ATOMIC_RELAXED);
        const bool keepLive=prevOwner!=displayId && !confirmedReplacement && !liveMask;
        if(!keepLive && prevOwner!=displayId && !confirmedReplacement)captureProtectedSlots(0);
        // gSnapshotLock permits one diagnostic copy. Keep its protection
        // independent of hardware replacement, even across display handoff.
        bool released=false;
        if(snapshotPin.active() && snapshotPin.slot>=0 && snapshotPin.slot<int(slotCount)) {
            const auto &p=pool[snapshotPin.slot];
            __atomic_store_n(&gPinnedOwner,displayId,__ATOMIC_RELEASE);
            __atomic_store_n(&gPinnedAnchor,p.anchorPhysical,__ATOMIC_RELEASE);
            __atomic_store_n(&gPinnedPhysical,p.physical,__ATOMIC_RELEASE);
        } else if(__atomic_load_n(&gPinnedOwner,__ATOMIC_RELAXED)==displayId) {
            __atomic_store_n(&gPinnedOwner,0ull,__ATOMIC_RELEASE);
            __atomic_store_n(&gPinnedAnchor,0ull,__ATOMIC_RELEASE);
            __atomic_store_n(&gPinnedPhysical,0ull,__ATOMIC_RELEASE);
            released=true;
        }
        uint32_t mask=keepLive?__atomic_load_n(&gProtectedSlotLiveMask,__ATOMIC_RELAXED):liveMask;
        bool queuedValid=true;
        for(unsigned k=0;k<kProtectedScanoutSlots;++k) {
            const uint32_t bit=1u<<k;
            if(gQueuedSlotOwner[k]==displayId)gQueuedSlotOwner[k]=0;
            if(queued&bit) {
                // The mapping can change between directSlot and staging.
                if((gMappingSlotMask&bit) || (gMappedSlotOwner[k] && gMappedSlotOwner[k]!=displayId) ||
                   (gQueuedSlotOwner[k] && gQueuedSlotOwner[k]!=displayId))
                    queuedValid=false;
                else gQueuedSlotOwner[k]=displayId;
            }
            if(gQueuedSlotOwner[k])mask|=bit;
            if(!(mask&bit) || (queued&bit))
                __atomic_store_n(&gProtectedSlotBackendGen[k],0ull,__ATOMIC_RELEASE);
            else if(armedMask&bit)
                __atomic_store_n(&gProtectedSlotBackendGen[k],latchUsedBackend?latchBackendGen:0ull,__ATOMIC_RELEASE);
            if(k>=slotCount || (!(liveMask&bit) && gQueuedSlotOwner[k]!=displayId))continue;
            __atomic_store_n(&gProtectedSlotAnchor[k],pool[k].anchorPhysical,__ATOMIC_RELEASE);
            __atomic_store_n(&gProtectedSlotPhysical[k],pool[k].physical,__ATOMIC_RELEASE);
        }
        if(!keepLive) {
            __atomic_store_n(&gProtectedOwnerDisplayId,displayId,__ATOMIC_RELEASE);
            __atomic_store_n(&gProtectedSlotLiveMask,liveMask,__ATOMIC_RELEASE);
        }
        __atomic_store_n(&gProtectedSlotMask,mask,__ATOMIC_RELEASE);
        if((!ml || !ml->reservedSlotMask) && clearScanoutReservation(displayId))released=true;
        const uint32_t count=__atomic_load_n(&gRetiringKeyCount,__ATOMIC_RELAXED);
        unsigned out=0;
        if(confirmedReplacement) {
            gRetiringSlotMask=0;
            for(unsigned k=0;k<kProtectedScanoutSlots;++k) {
                // The retiring slot is still excluded from mapping. Withdraw
                // only its owner's anchor before dropping the last wire.
                const auto &old=gRetiringBacking[k];
                if(old.surface && gMappedSlotOwner[k]==old.owner && !(mask&(1u<<k)) &&
                   !(gMappingSlotMask&(1u<<k))) {
                    withdrawSlotAnchorLocked(old.owner,k,old.anchorPhysical);
                    gMappedSlotOwner[k]=0;
                    __atomic_store_n(&gProtectedSlotAnchor[k],0ull,__ATOMIC_RELEASE);
                    __atomic_store_n(&gProtectedSlotPhysical[k],0ull,__ATOMIC_RELEASE);
                }
                replaced[k]=old;
                gRetiringBacking[k]={};
            }
            if(__atomic_exchange_n(&gRetiringOverflow,false,__ATOMIC_ACQ_REL))released=true;
        } else {
            for(unsigned i=0;i<count;++i) {
                const auto e=retiringEntry(i);
                // This owner's speculative keys are now covered by mask.
                // Unconfirmed hardware keys need a real replacement latch.
                if(e.ownerDisplayId==displayId && !e.unconfirmed)continue;
                if(out!=i)storeRetiringEntry(out,e);
                ++out;
            }
        }
        __atomic_store_n(&gRetiringKeyCount,out,__ATOMIC_RELEASE);
        // Promote the retiring display's hardware keys before another
        // publication can change the owner or confirm a newer submission.
        if(retiring && liveMask) {
            captureProtectedSlots(0);
            for(unsigned k=0;k<slotCount;++k) {
                auto &s=pool[k];
                if(!(liveMask&(1u<<k)) || !s.surface)continue;
                gRetiringBacking[k]=s.backing(displayId);
                // Keep only key metadata for a possible restart of this display.
                s.surface=nullptr;s.memory=nullptr;s.compMemory=nullptr;
            }
        }
        unlockRetiringKeys(seq);
        if(releaseProviderResGen && ml) {
            const ActiveDpuBackend b=loadActiveDpuBackend();
            if(!b.contended) {
                ml->reservedBackendGen=0ull;
                if(backendActive && b.gen==backendStartedGen && b.gen==releaseProviderResGen &&
                   nativeDpuBackendHasV2(b.ops) && b.ops->reserveScanout) {
                    b.ops->reserveScanout(b.ops->context,nullptr,0u);
                }
            }
        }
        // Descriptor completion can sleep or reenter a provider.
        if(confirmedReplacement) {
            if(outReplaced) {
                for(unsigned k=0;k<kProtectedScanoutSlots;++k)outReplaced[k]=replaced[k];
            } else {
                for(auto &backing:replaced)backing.release();
            }
        }
        if((released || out<count || (prevMask & ~mask)) && &native_adreno_scanout_released)
            native_adreno_scanout_released();
        return confirmedReplacement || queuedValid;
    }
    bool bootScanoutCurrent() {
        if(!directBoot || bootScanoutUncertain)return false;
        // Copy-only displays have no local submission. They can use the
        // firmware route or a confirmed boot latch from a direct display.
        const uint64_t seq=lockRetiringKeys();
        const uint64_t latest=__atomic_load_n(&gScanoutSubmission,__ATOMIC_ACQUIRE);
        const uint64_t confirmed=directOn?bootSubmission:gConfirmedSubmission;
        const bool current=!__atomic_load_n(&gRoutingDetached,__ATOMIC_ACQUIRE) &&
            confirmed==latest &&
            (!directOn || !bootSubmission || gConfirmedSubmission==bootSubmission) &&
            !gRetiringSlotMask && !__atomic_load_n(&gPendingSubmitSlotMask,__ATOMIC_RELAXED) && !__atomic_load_n(&gProtectedSlotLiveMask,__ATOMIC_RELAXED);
        unlockRetiringKeys(seq);
        if(directOn && !current)directBoot=false;
        return current;
    }
    bool beginBootWrite(BootWrite &write) {
        if(!isBlankIntentAuthorized())return false;
        if(snapshotPin.deferFallbackKickIfActive())return false;
        if(!write.claim(displayId)) {
            parkPendingKickIfWork();
            return false;
        }
        if(!isBlankIntentAuthorized()) {
            write.release();
            return false;
        }
        if(__atomic_load_n(&gBootContentOwner,__ATOMIC_ACQUIRE)!=displayId) {
            bootPreFilledBlack=false;
            shadowValid=false;
        }
        return true;
    }
    // A reservation can fail or park without changing anyone's pixels.
    void recordBootWrite() {
        __atomic_store_n(&gBootContentOwner,displayId,__ATOMIC_RELEASE);
        gLastBootWriteSubmission=__atomic_load_n(&gScanoutSubmission,__ATOMIC_ACQUIRE);
    }
    bool bootWriteCurrent() {
        return isBlankIntentAuthorized() &&
               __atomic_load_n(&gBootWriter,__ATOMIC_ACQUIRE)==displayId && bootScanoutCurrent();
    }
    bool requestIsBlank(const OriginalLegacySwapRequest *r) const {
        if(!r)return false;
        OSObject *surf=nullptr;
        memcpy(&surf,reinterpret_cast<const unsigned char *>(r)+kRequestSurfaces,sizeof(surf));
        return surf==nullptr;
    }
    bool queueHasNonBlankAfter(const OriginalLegacySwapRequest *completed) const {
        const OriginalLegacySwapRequest *it=pendingSwapRequest();
        if(it && it==completed)it=queuedAfter(it);
        for(unsigned steps=0;it && steps<16;++steps,it=queuedAfter(it)) {
            if(isValidated(it) && !requestHasConfirmedPendingRetire(it) &&
               !requestHasTerminalFailure(it) && !isPureBlackBlankRequest(it))return true;
        }
        return false;
    }
    void reconcileBlankStandbyAfter(const OriginalLegacySwapRequest *completedBlank) {
        if(panelPowerOff || (__atomic_load_n(&gPanelBlanked,__ATOMIC_ACQUIRE) && !queueHasNonBlankAfter(completedBlank))) {
            standbyRequested=true;displayAwakeConfirmed=false;
            notifyStandbyLocked(true);
        }
    }
    // Caller holds the notification lock. A platform with a waiter must
    // confirm wake off-gate even if the debounce window still permits MMIO.
    void notifyWakeLocked() {
        if(!&sheng_display_standby_notify)return;
        const bool slept=systemSleepingNow();
        sheng_display_standby_notify(false);
        const bool notifiedReady=!slept && !&sheng_display_standby_wait_awake &&
            (!&sheng_display_standby_clocks_gated || !sheng_display_standby_clocks_gated()) &&
            (!&sheng_display_standby_mmio_ready || sheng_display_standby_mmio_ready());
        BackendGuard guard(gBlankIntentLock);
        if(!ownsBlankIntentLocked() || gStandbyEntryPending || gBlankIntentStandbyOff)return;
        if(notifiedReady && !systemSleepingNow())gPhysicalStandbyOff=false;
        __atomic_store_n(&notifyOnlyWakePending,gPhysicalStandbyOff ||
            (!&sheng_display_standby_wait_awake && (!notifiedReady || systemSleepingNow())),__ATOMIC_RELEASE);
    }
    // Centralized standby/head-resumption decision (used on PM-on, queue advancement, timer consumption, and kickOnce).
    // Returns true when the current validated head may proceed (either fast-completing an already-black blank without
    // waking, or initiating wake by clearing standbyRequested and Sheng wantOff so MMIO becomes ready).
    bool prepareHeadForResume(bool *fastBlankOut=nullptr,bool restoreFallbackAwake=true) {
        if(fastBlankOut)*fastBlankOut=false;
        if(panelPowerOff || !__atomic_load_n(&gPanelBlanked,__ATOMIC_ACQUIRE))return false;
        const OriginalLegacySwapRequest *head=stagedRequest?stagedRequest:pendingSwapRequest();
        if(!head || !isValidated(head))return false;
        // Confirmed or terminally failed heads only need retirement, never panel wake.
        if(requestHasConfirmedPendingRetire(head) || requestHasTerminalFailure(head))return false;
        bool isBlank=isPureBlackBlankRequest(head);
        if(isBlank && ml && ml->recoveryNeedsFullFrame) {
            ValidatedPlan plan={};
            if(!mlCopyValidatedPlan(head,&plan) || !plan.bgUpdated || !plan.layers[0].updated ||
               !mlSuppliesRequiredUpdates(plan))
                isBlank=false;
        }
        if(isBlank && !stagedRequest && bootPreFilledBlack &&
           __atomic_load_n(&gBootContentOwner,__ATOMIC_ACQUIRE)==displayId && bootScanoutCurrent()) {
            if(fastBlankOut)*fastBlankOut=true;
            return true;
        }
        if(standbyRequested) {
            ensurePmCalloutsAllocated();
            IOLock *lock=standbyNotifyLock();
            if(!lock)return false;
            IOLockLock(lock);
            bool authorized=false;
            bool deferWakeOffGate=false;
            bool runOffGateWake=false;
            uint64_t wakeGen=0ull,wakeBlankEpoch=0ull;
            thread_call_t enterWakeCall=nullptr;
            {
                BackendGuard guard(gBlankIntentLock);
                if(ownsBlankIntentLocked()) {
                    authorized=true;
                    gBlankIntentStandbyOff=false;
                    gStandbyEntryPending=false;
                    __atomic_add_fetch(&gAwakeStandbyEpoch,1ull,__ATOMIC_ACQ_REL);
                    wakeBlankEpoch=__atomic_add_fetch(&gBlankIntentEpoch,1ull,__ATOMIC_ACQ_REL);
                    wakeGen=__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE);
                    BackendGuard lguard(lifecycleLock);
                    if(pmOffPendingAcks) {
                        promotePmAcksLocked(pmOffPendingAcks,pmOffFromRegistry);
                    }
                }
            }
            if(authorized) {
                standbyRequested=false;
                notifyWakeLocked();
                if(restoreFallbackAwake && !systemSleepingNow() &&
                   (!&sheng_display_standby_mmio_ready || __atomic_load_n(&notifyOnlyWakePending,__ATOMIC_ACQUIRE))) {
                    if(&sheng_display_standby_wait_awake) {
                        if(!canDispatchPmCallbacks()) {
                            displayAwakeConfirmed=false;
                            deferWakeOffGate=true;
                            BackendGuard lguard(lifecycleLock);
                            (void)admitPmWakeWorkerLifeLocked(wakeGen,wakeBlankEpoch,&enterWakeCall);
                        } else {
                            runOffGateWake=true;
                        }
                    } else {
                        bool physClosed=false;
                        {
                            BackendGuard guard(gBlankIntentLock);
                            physClosed=gPhysicalStandbyOff || gStandbyEntryPending || gBlankIntentStandbyOff;
                        }
                        displayAwakeConfirmed=!(&sheng_display_standby_notify && physClosed) && !systemSleepingNow() &&
                            (!&sheng_display_standby_clocks_gated || !sheng_display_standby_clocks_gated());
                    }
                }
            }
            IOLockUnlock(lock);
            enterAdmittedWorker(enterWakeCall);
            scheduleOrFlushReadyPmAcks(false);
            if(deferWakeOffGate) {
                armSuspendedConfirmPoll();
            } else if(runOffGateWake) {
                bool awake=false;
                if(runPhysicalWakeOffGate(wakeGen,wakeBlankEpoch,&awake)) {
                    BackendGuard guard(gBlankIntentLock);
                    const bool genOk=!wakeGen || __atomic_load_n(&startupGen,__ATOMIC_ACQUIRE)==wakeGen;
                    const bool epOk=!wakeBlankEpoch || __atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE)==wakeBlankEpoch;
                    if(genOk && epOk && ownsBlankIntentLocked() && !panelPowerOff &&
                       !standbyRequested && !gStandbyEntryPending && !gBlankIntentStandbyOff) {
                        displayAwakeConfirmed=awake && !systemSleepingNow();
                        if(displayAwakeConfirmed) {
                            gPhysicalStandbyOff=false;
                            __atomic_store_n(&notifyOnlyWakePending,false,__ATOMIC_RELEASE);
                        }
                    }
                }
            }
            if(!authorized)return false;
        } else if(!isBlankIntentAuthorized()) {
            return false;
        }
        return true;
    }
    // Serialize externally visible standby notifications against activation owner/epoch using a
    // sleepable lock, never holding the gBlankIntentLock spinlock across sheng_display_standby_notify()
    // and never waiting on standbyHardwareBarriersActive() while holding the work-loop gate or gStandbyNotifyLock.
    bool notifyStandbyLocked(bool off,uint64_t expectedEpoch=0ull) {
        ensurePmCalloutsAllocated();
        if(!expectedEpoch) {
            BackendGuard guard(gBlankIntentLock);
            if(!ownsBlankIntentLocked())return false;
            if(off && gStandbyEntryPending)return true;
            gBlankIntentStandbyOff=off;
            __atomic_add_fetch(&gAwakeStandbyEpoch,1ull,__ATOMIC_ACQ_REL);
            if(!off) {
                gStandbyEntryPending=false;
                BackendGuard lguard(lifecycleLock);
                if(pmOffPendingAcks) {
                    promotePmAcksLocked(pmOffPendingAcks,pmOffFromRegistry);
                }
            }
            expectedEpoch=__atomic_add_fetch(&gBlankIntentEpoch,1ull,__ATOMIC_ACQ_REL);
        }
        IOLock *lock=standbyNotifyLock();
        if(!lock)return false;
        IOLockLock(lock);
        bool allowed=false;
        bool needOffGateWait=false;
        thread_call_t enterStandbyCall=nullptr;
        {
            BackendGuard guard(gBlankIntentLock);
            const uint64_t curEpoch=__atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE);
            if(ownsBlankIntentLocked() && curEpoch==expectedEpoch) {
                if(off) {
                    if(!gBlankIntentStandbyOff) {
                        gBlankIntentStandbyOff=true;
                        __atomic_add_fetch(&gAwakeStandbyEpoch,1ull,__ATOMIC_ACQ_REL);
                    }
                    const uint64_t standbyEpoch=__atomic_load_n(&gAwakeStandbyEpoch,__ATOMIC_ACQUIRE);
                    const uint64_t standbyGen=__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE);
                    if(!standbyHardwareBarriersActive()) {
                        gStandbyEntryPending=false;
                        if(&sheng_display_standby_notify)gPhysicalStandbyOff=true;
                        allowed=true;
                    } else {
                        gStandbyEntryPending=true;
                        needOffGateWait=true;
                        BackendGuard lguard(lifecycleLock);
                        (void)admitStandbyWorkerLifeLocked(standbyGen,standbyEpoch,&enterStandbyCall);
                    }
                } else {
                    gStandbyEntryPending=false;
                    allowed=true;
                    BackendGuard lguard(lifecycleLock);
                    if(pmOffPendingAcks) {
                        promotePmAcksLocked(pmOffPendingAcks,pmOffFromRegistry);
                    }
                }
            }
        }
        if(allowed && &sheng_display_standby_notify) {
            if(off)sheng_display_standby_notify(true);
            else notifyWakeLocked();
        }
        IOLockUnlock(lock);
        enterAdmittedWorker(enterStandbyCall);
        scheduleOrFlushReadyPmAcks(false);
        return allowed || needOffGateWait;
    }
    // Strict singleton primary exclusion: at most one primary NativeLegacyDisplay may exist at a time.
    // Provisional mode (used by start()) reserves startup exclusion WITHOUT mutating global blank/panel/wake
    // state until startHardware() confirms primary == true and calls promotePrimarySingleton().
    bool tryClaimPrimarySingleton(bool provisional=false,uint64_t *outGen=nullptr,
                                  thread_call_t *candAsyncStop=nullptr,
                                  thread_call_t *candStopDrain=nullptr,
                                  thread_call_t *candStandbyEntry=nullptr,
                                  thread_call_t *candPmWake=nullptr) {
        if(outGen)*outGen=0;
        if(!standbyNotifyLock() || !ensureSnapshotLock())return false;
        IOLock *nlock=standbyNotifyLock();
        IOLockLock(nlock);
        bool claimed=false;
        {
            BackendGuard guard(gBlankIntentLock);
            BackendGuard lifeGuard(lifecycleLock);
            const uint32_t life=__atomic_load_n(&lifecycleState,__ATOMIC_ACQUIRE);
            const uint64_t curOwner=__atomic_load_n(&gBlankIntentOwner,__ATOMIC_ACQUIRE);
            const uint64_t curStart=__atomic_load_n(&gPrimaryStartupOwner,__ATOMIC_ACQUIRE);
            const uint64_t actGen=__atomic_load_n(&activeStartupGen,__ATOMIC_ACQUIRE);
            const bool haveCallouts=!provisional ||
                ((asyncStopCall || (candAsyncStop && *candAsyncStop)) &&
                 (stopDrainCall || (candStopDrain && *candStopDrain)) &&
                 (standbyEntryCall || (candStandbyEntry && *candStandbyEntry)) &&
                 (pmWakeCall || (candPmWake && *candPmWake)));
            if(haveCallouts && curOwner==0ull && curStart==0ull && !primarySingletonClaimed && !primaryStartupClaimed &&
               actGen==0ull && !__atomic_load_n(&asyncStopPending,__ATOMIC_ACQUIRE) &&
               (life==kLifeIdle || life==kLifeStopped)) {
                claimed=true;
                if(!asyncStopCall && candAsyncStop && *candAsyncStop){__atomic_store_n(&asyncStopCall,*candAsyncStop,__ATOMIC_RELEASE);*candAsyncStop=nullptr;}
                if(!stopDrainCall && candStopDrain && *candStopDrain){__atomic_store_n(&stopDrainCall,*candStopDrain,__ATOMIC_RELEASE);*candStopDrain=nullptr;}
                if(!standbyEntryCall && candStandbyEntry && *candStandbyEntry){__atomic_store_n(&standbyEntryCall,*candStandbyEntry,__ATOMIC_RELEASE);*candStandbyEntry=nullptr;}
                if(!pmWakeCall && candPmWake && *candPmWake){__atomic_store_n(&pmWakeCall,*candPmWake,__ATOMIC_RELEASE);*candPmWake=nullptr;}
                __atomic_store_n(&pmTransitionClosing,false,__ATOMIC_RELEASE);
                __atomic_store_n(&pmStopping,false,__ATOMIC_RELEASE);
                pmReadyToAck=0;
                pmOffFromRegistry=pmWakeFromRegistry=pmReadyFromRegistry=false;
                __atomic_store_n(&notifyOnlyWakePending,false,__ATOMIC_RELEASE);
                gopHasCopiedDesktop=false;
                pmOffPendingAcks=0;pmOffAckEpoch=0;
                pmWakePendingAcks=0;pmWakeAckEpoch=0;
                const uint64_t gen=__atomic_add_fetch(&startupGen,1ull,__ATOMIC_ACQ_REL);
                if(outGen)*outGen=gen;
                // M1: Complete all claim/reservation fields BEFORE release-publishing kLifeStarting.
                if(provisional) {
                    primaryStartupClaimed=true;
                    __atomic_store_n(&gPrimaryStartupOwner,displayId,__ATOMIC_RELEASE);
                    __atomic_store_n(&activeStartupThread,currentThreadToken(),__ATOMIC_RELEASE);
                    __atomic_store_n(&activeStartupGen,gen,__ATOMIC_RELEASE);
                } else {
                    primarySingletonClaimed=true;
                    blankIntentRevoked=false;
                    __atomic_store_n(&gBlankIntentOwner,displayId,__ATOMIC_RELEASE);
                    __atomic_add_fetch(&gBlankIntentEpoch,1ull,__ATOMIC_ACQ_REL);
                    __atomic_add_fetch(&gAwakeStandbyEpoch,1ull,__ATOMIC_ACQ_REL);
                    __atomic_add_fetch(&blankIntentSeq,1ull,__ATOMIC_ACQ_REL);
                    __atomic_store_n(&gPanelBlanked,false,__ATOMIC_RELEASE);
                    __atomic_store_n(&native_legacy_panel_off,0u,__ATOMIC_RELEASE);
                    gBlankIntentStandbyOff=false;
                    gStandbyEntryPending=false;
                    advanceWakeDisplayCycle(false,0u);
                }
                __atomic_store_n(&lifecycleState,kLifeStarting,__ATOMIC_RELEASE);
            }
        }
        IOLockUnlock(nlock);
        return claimed;
    }
    bool promotePrimarySingleton(uint64_t expectedGen) {
        IOLock *nlock=standbyNotifyLock();
        if(!nlock)return false;
        IOLockLock(nlock);
        bool promoted=false;
        {
            BackendGuard guard(gBlankIntentLock);
            const uint32_t life=__atomic_load_n(&lifecycleState,__ATOMIC_ACQUIRE);
            const uint64_t curGen=__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE);
            if(life==kLifeStarting && (!expectedGen || curGen==expectedGen) &&
               primaryStartupClaimed && !primarySingletonClaimed &&
               __atomic_load_n(&gPrimaryStartupOwner,__ATOMIC_ACQUIRE)==displayId &&
               __atomic_load_n(&gBlankIntentOwner,__ATOMIC_ACQUIRE)==0ull) {
                primaryStartupClaimed=false;
                __atomic_store_n(&gPrimaryStartupOwner,0ull,__ATOMIC_RELEASE);
                primarySingletonClaimed=true;
                blankIntentRevoked=false;
                __atomic_store_n(&gBlankIntentOwner,displayId,__ATOMIC_RELEASE);
                __atomic_add_fetch(&gBlankIntentEpoch,1ull,__ATOMIC_ACQ_REL);
                __atomic_add_fetch(&gAwakeStandbyEpoch,1ull,__ATOMIC_ACQ_REL);
                __atomic_add_fetch(&blankIntentSeq,1ull,__ATOMIC_ACQ_REL);
                __atomic_store_n(&gPanelBlanked,false,__ATOMIC_RELEASE);
                __atomic_store_n(&native_legacy_panel_off,0u,__ATOMIC_RELEASE);
                gBlankIntentStandbyOff=false;
                gStandbyEntryPending=false;
                advanceWakeDisplayCycle(false,0u);
                promoted=true;
            } else if(primarySingletonClaimed && life==kLifeStarting && (!expectedGen || curGen==expectedGen) &&
                      __atomic_load_n(&gBlankIntentOwner,__ATOMIC_ACQUIRE)==displayId) {
                promoted=true;
            }
        }
        IOLockUnlock(nlock);
        return promoted;
    }
    bool releasePrimaryStartupIfStarting(uint64_t expectedGen) {
        IOLock *nlock=standbyNotifyLock();
        if(nlock)IOLockLock(nlock);
        bool stillStarting=false;
        {
            BackendGuard guard(gBlankIntentLock);
            const uint32_t life=__atomic_load_n(&lifecycleState,__ATOMIC_ACQUIRE);
            const uint64_t curGen=__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE);
            if(life==kLifeStarting && (!expectedGen || curGen==expectedGen)) {
                stillStarting=true;
                if(primaryStartupClaimed && __atomic_load_n(&gPrimaryStartupOwner,__ATOMIC_ACQUIRE)==displayId) {
                    __atomic_store_n(&gPrimaryStartupOwner,0ull,__ATOMIC_RELEASE);
                }
                primaryStartupClaimed=false;
            }
        }
        if(nlock)IOLockUnlock(nlock);
        return stillStarting;
    }
    void releasePrimaryStartup() {
        IOLock *nlock=standbyNotifyLock();
        if(nlock)IOLockLock(nlock);
        {
            BackendGuard guard(gBlankIntentLock);
            if(primaryStartupClaimed && __atomic_load_n(&gPrimaryStartupOwner,__ATOMIC_ACQUIRE)==displayId) {
                __atomic_store_n(&gPrimaryStartupOwner,0ull,__ATOMIC_RELEASE);
            }
            primaryStartupClaimed=false;
        }
        if(nlock)IOLockUnlock(nlock);
    }
    void releasePrimarySingleton() {
        IOLock *nlock=standbyNotifyLock();
        if(nlock)IOLockLock(nlock);
        {
            BackendGuard guard(gBlankIntentLock);
            if(primaryStartupClaimed && __atomic_load_n(&gPrimaryStartupOwner,__ATOMIC_ACQUIRE)==displayId) {
                __atomic_store_n(&gPrimaryStartupOwner,0ull,__ATOMIC_RELEASE);
            }
            primaryStartupClaimed=false;
            blankIntentRevoked=true;
            gopHasCopiedDesktop=false;
            __atomic_add_fetch(&blankIntentSeq,1ull,__ATOMIC_ACQ_REL);
            if(primarySingletonClaimed && __atomic_load_n(&gBlankIntentOwner,__ATOMIC_ACQUIRE)==displayId) {
                primarySingletonClaimed=false;
                __atomic_store_n(&gBlankIntentOwner,0ull,__ATOMIC_RELEASE);
                __atomic_add_fetch(&gBlankIntentEpoch,1ull,__ATOMIC_ACQ_REL);
                __atomic_add_fetch(&gAwakeStandbyEpoch,1ull,__ATOMIC_ACQ_REL);
                __atomic_store_n(&gPanelBlanked,false,__ATOMIC_RELEASE);
                __atomic_store_n(&native_legacy_panel_off,0u,__ATOMIC_RELEASE);
                gBlankIntentStandbyOff=false;
                gStandbyEntryPending=false;
                advanceWakeDisplayCycle(false,0u);
            } else {
                primarySingletonClaimed=false;
            }
        }
        if(nlock)IOLockUnlock(nlock);
    }
    void armSuspendedConfirmPoll() {
        latchCoarseWake=false;
        IOTimerEventSource *timer=latchTimer?latchTimer:wakeTimer;
        if(!timer)return;
        armTimerWithUsLocked(timer,10000u,true,true);
    }
    bool canTimerKickNow() {
        return !panelPowerOff && !standbyRequested && displayMmioReady();
    }
    void parkPendingKickIfWork() {
        const OriginalLegacySwapRequest *head=pendingSwapRequest();
        if(stagedRequest || head) {
            pendingQueueKick=true;
            stampPendingKickDeadline(head);
            ensurePendingConfirmArmed();
        } else {
            pendingQueueKick=false;
            clearSleepParkDeadline();
        }
    }
    bool isPureBlackBlankRequest(const OriginalLegacySwapRequest *request) const {
        if(!request)return false;
        if(!ml)return requestIsBlank(request);
        ValidatedPlan plan={};
        if(!mlCopyValidatedPlan(request,&plan)) {
            // M7: Recognize surviving pre-promotion legacy blank requests; never treat a
            // terminal or confirmed request as a standby-parkable blank.
            if(isLegacyValidated(request) && !requestHasTerminalFailure(request) &&
               !requestHasConfirmedPendingRetire(request))
                return requestIsBlank(request);
            return false;
        }
        const uint32_t effBg=plan.bgUpdated?plan.background:ml->curBackground;
        if((effBg&0x00ffffffu)!=0u)return false;
        for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
            const bool active=plan.layers[l].updated?plan.layers[l].active:ml->curLayerState[l].active;
            if(active)return false;
            if(!plan.layers[l].updated && !ml->curLayerState[l].active && ml->shownSlots[l]>=0)return false;
        }
        return true;
    }
    bool canRetireSettledHeadNowLocked() const {
        return !sleepReplaceActive && !stagedRequest && !latchRequest &&
               !backendFlipDeferred && !backendBootConfirmPending &&
               !gpuRequest && !snapshotPin.hasDeferredRetire();
    }
    bool tryRetireSettledHeadLocked(bool allowKick) {
        if(!canRetireSettledHeadNowLocked())return false;
        const OriginalLegacySwapRequest *head=pendingSwapRequest();
        if(!head)return false;
        if(requestHasConfirmedPendingRetire(head)) {
            pendingQueueKick=false;
            if(sleepParkKey.request==head)clearSleepParkDeadline();
            retryConfirmedRetirement(head,allowKick);
            return true;
        }
        if(requestHasTerminalFailure(head)) {
            pendingQueueKick=false;
            if(sleepParkKey.request==head)clearSleepParkDeadline();
            failUnshownSwap(head,allowKick,false);
            return true;
        }
        return false;
    }
    bool expireParkedReslot() {
        const auto *request=pendingSwapRequest();
        if(!request || sleepReplaceActive || backendBootConfirmPending || latchRequest ||
           backendFlipDeferred || gpuRequest || snapshotPin.hasDeferredRetire())return false;
        // M-new-7: Confirmed retirement strictly supersedes submission and sleep-park expiry.
        if(requestHasConfirmedPendingRetire(request)) {
            pendingQueueKick=false;
            if(sleepParkKey.request==request)clearSleepParkDeadline();
            if(stagedRequest && stagedRequest==request)clearStaged();
            retryConfirmedRetirement(request,canTimerKickNow());
            return true;
        }
        // M7: A terminally failed request (including a promoted pre-ML legacy request parked in
        // standby) can retire as unshown immediately without waking the panel or needing an ML plan.
        if(requestHasTerminalFailure(request)) {
            pendingQueueKick=false;
            if(sleepParkKey.request==request)clearSleepParkDeadline();
            if(stagedRequest && stagedRequest==request)clearStaged();
            failUnshownSwap(request,canTimerKickNow(),false);
            return true;
        }
        const bool reslotExpired=reslotBudgetExpired(request);
        const bool sleepExpired=sleepParkExpired(request);
        if(!reslotExpired && !sleepExpired)return false;
        const bool sleepCancel=sleepExpired;
        pendingQueueKick=false;
        if(sleepParkKey.request==request)clearSleepParkDeadline();
        if(stagedRequest && stagedRequest==request)clearStaged();
        if(sleepCancel && isPureBlackBlankRequest(request)) {
            __atomic_fetch_add(&native_legacy_sleep_stats[6],1ull,__ATOMIC_RELAXED);
            failUnshownSwap(request,canTimerKickNow(),false);
        } else {
            failUnshownSwap(request,canTimerKickNow(),sleepCancel);
        }
        return true;
    }
    void consumePendingQueueKick() {
        if(!pendingQueueKick || expireParkedReslot())return;
        if(!stagedRequest && !pendingSwapRequest()){pendingQueueKick=false;clearSleepParkDeadline();return;}
        if(latchRequest || backendFlipDeferred || backendBootConfirmPending ||
           gpuRequest || snapshotPin.hasDeferredRetire())return;
        bool fastBlank=false;
        if(!panelPowerOff && __atomic_load_n(&gPanelBlanked,__ATOMIC_ACQUIRE))(void)prepareHeadForResume(&fastBlank);
        if(!fastBlank && !canTimerKickNow()) {
            stampPendingKickDeadline(pendingSwapRequest());
            ensurePendingConfirmArmed();
            return;
        }
        clearSleepParkDeadline();
        if(stagedRequest) {
            if(postWakeReplaceRequired || sleepReplaceActive) {
                ensureRecoveryTimerArmedLocked();
                return;
            }
            if(!stagedReady){advanceStagedFence();return;}
            pendingQueueKick=false;
            flipStagedNow();
            return;
        }
        if(transferred)return;
        pendingQueueKick=false;
        kickSwapQueue();
    }
    bool tryRefreshFallbackAwake() {
        if(&sheng_display_standby_mmio_ready && !__atomic_load_n(&notifyOnlyWakePending,__ATOMIC_ACQUIRE)) {
            if(displayMmioReady())return true;
            // A failed waiter may need another audit even on a probe build.
            // Polls for unsubmitted frames share the original reslot budget.
            if(!&sheng_display_standby_wait_awake || !pendingQueueKick ||
               !reslotSince(pendingSwapRequest()))return false;
        }
        if(panelPowerOff || standbyRequested)return false;
        if(systemSleepingNow()) {
            displayAwakeConfirmed=false;
            return false;
        }
        if(!displayAwakeConfirmed || __atomic_load_n(&notifyOnlyWakePending,__ATOMIC_ACQUIRE)) {
            ensurePmCalloutsAllocated();
            IOLock *lock=standbyNotifyLock();
            if(!lock)return false;
            IOLockLock(lock);
            bool authorized=false;
            bool physClosed=false;
            bool needNotifyRetry=false;
            bool deferWakeOffGate=false;
            bool runOffGateWake=false;
            uint64_t wakeGen=0ull,wakeBlankEpoch=0ull;
            thread_call_t enterWakeCall=nullptr;
            {
                BackendGuard guard(gBlankIntentLock);
                authorized=ownsBlankIntentLocked() && !systemSleepingNow();
                physClosed=gPhysicalStandbyOff || gStandbyEntryPending || gBlankIntentStandbyOff;
                wakeGen=__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE);
                wakeBlankEpoch=__atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE);
                needNotifyRetry=authorized && !&sheng_display_standby_wait_awake &&
                    &sheng_display_standby_notify &&
                    __atomic_load_n(&notifyOnlyWakePending,__ATOMIC_ACQUIRE) &&
                    !gStandbyEntryPending && !gBlankIntentStandbyOff;
            }
            if(needNotifyRetry) {
                notifyWakeLocked();
                physClosed=__atomic_load_n(&notifyOnlyWakePending,__ATOMIC_ACQUIRE);
            }
            if(authorized) {
                if(&sheng_display_standby_wait_awake) {
                    if(!canDispatchPmCallbacks()) {
                        deferWakeOffGate=true;
                        displayAwakeConfirmed=false;
                        BackendGuard lguard(lifecycleLock);
                        (void)admitPmWakeWorkerLifeLocked(wakeGen,wakeBlankEpoch,&enterWakeCall);
                    } else {
                        runOffGateWake=true;
                    }
                } else {
                    displayAwakeConfirmed=!(&sheng_display_standby_notify && physClosed) &&
                        (!&sheng_display_standby_clocks_gated || !sheng_display_standby_clocks_gated());
                }
            }
            IOLockUnlock(lock);
            enterAdmittedWorker(enterWakeCall);
            if(deferWakeOffGate) {
                // B5: Arm suspended timer directly; NEVER re-enter ensurePendingConfirmArmed().
                armSuspendedConfirmPoll();
                return false;
            }
            if(runOffGateWake) {
                bool awake=false;
                if(runPhysicalWakeOffGate(wakeGen,wakeBlankEpoch,&awake)) {
                    BackendGuard guard(gBlankIntentLock);
                    const bool genOk=!wakeGen || __atomic_load_n(&startupGen,__ATOMIC_ACQUIRE)==wakeGen;
                    const bool epOk=!wakeBlankEpoch || __atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE)==wakeBlankEpoch;
                    if(genOk && epOk && ownsBlankIntentLocked() && !panelPowerOff &&
                       !standbyRequested && !gStandbyEntryPending && !gBlankIntentStandbyOff) {
                        displayAwakeConfirmed=awake && !systemSleepingNow();
                        if(displayAwakeConfirmed) {
                            gPhysicalStandbyOff=false;
                            __atomic_store_n(&notifyOnlyWakePending,false,__ATOMIC_RELEASE);
                        }
                    }
                }
            }
            if(!authorized)return false;
        }
        if(&sheng_display_standby_clocks_gated && sheng_display_standby_clocks_gated()) {
            displayAwakeConfirmed=false;
            return false;
        }
        return displayAwakeConfirmed;
    }
    void resumeSuspendedConfirmation(bool fromWakePoll=false,bool allowExpire=true) {
        if(fromWakePoll){suspendedPollArmed=false;latchTimerDeadlineAbs=0;}
        if(sleepReplaceActive || !isBlankIntentAuthorized())return;
        if(pendingQueueKick && !latchRequest && !backendBootConfirmPending &&
           !backendFlipDeferred && !gpuRequest && !snapshotPin.hasDeferredRetire()) {
            stampPendingKickDeadline(pendingSwapRequest());
        }
        if(allowExpire && expireParkedReslot()) {
            if(postWakeReplaceRequired && !panelPowerOff && isBlankIntentAuthorized())ensureRecoveryTimerArmedLocked();
            return;
        }
        if(!allowExpire && !systemSleepingNow() && sleepParkKey.request)clearSleepParkDeadline();
        const bool hasNotifyWake=__atomic_load_n(&notifyOnlyWakePending,__ATOMIC_ACQUIRE);
        if(fromWakePoll || backendConfirmSuspended || backendBootConfirmPending || latchRequest ||
           (allowExpire && (backendStartDeferred || hasPendingStop() || hasNotifyWake)))
            (void)tryRefreshFallbackAwake();
        if(!isBlankIntentAuthorized())return;
        if(allowExpire && !panelPowerOff && !standbyRequested && displayMmioReady()) {
            const DrainStopStatus dst=drainPendingBackendStop();
            if(!isBlankIntentAuthorized())return;
            if(dst==DrainStopStatus::Contended || dst==DrainStopStatus::NotReady) {
                armSuspendedConfirmPoll();
            } else {
                if(backendStartDeferred)(void)ensureBackendStarted();
                if(!isBlankIntentAuthorized())return;
                if(postWakeReplaceRequired && stepPostWakeReplaceLocked())return;
            }
        }
        if(!isBlankIntentAuthorized())return;
        if(backendConfirmSuspended) {
            if(!backendBootConfirmPending && !latchRequest && !backendFlipDeferred) {
                backendConfirmSuspended=false;
            } else if(displayMmioReady()) {
                backendConfirmSuspended=false;
                if(postWakeReplaceRequired && backendFlipDeferred && !backendFlipBoot)
                    ensureRecoveryTimerArmedLocked();
                else
                    armBackendFlipRetryPreserving();
            } else {
                armSuspendedConfirmPoll(); // R11-I3: keep polling until readiness refreshes
            }
        }
        if(postWakeReplaceRequired && !panelPowerOff && isBlankIntentAuthorized()) {
            ensureRecoveryTimerArmedLocked();
        }
        if(pendingQueueKick || (!allowExpire && sleepParkKey.request)) {
            if(!isBlankIntentAuthorized())return;
            if(allowExpire)consumePendingQueueKick();
            else ensurePendingConfirmArmed();
        }
        // Keep deferred backend startup, pending-stop drainage, and notify-only wake retries
        // armed whenever logically powered on and authorized, even when MMIO readiness is false.
        if((backendStartDeferred || hasPendingStop() || __atomic_load_n(&notifyOnlyWakePending,__ATOMIC_ACQUIRE)) &&
           !panelPowerOff && !standbyRequested && isBlankIntentAuthorized()) {
            ensurePendingConfirmArmed();
        }
    }
    void publishValidationBlankIntent(bool blank,uint64_t seq,uint64_t expectedLifeGen=0ull) {
        struct IntentArgs { bool blank; uint64_t seq; uint64_t lifeGen; } args={blank,seq,expectedLifeGen};
        auto act=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
            auto *d=static_cast<NativeLegacyDisplay *>(owner);
            auto *a=static_cast<IntentArgs *>(a0);
            d->ensurePmCalloutsAllocated();
            IOLock *lock=standbyNotifyLock();
            if(lock)IOLockLock(lock);
            bool wasBlanked=false;
            bool applied=false;
            uint64_t appliedEpoch=0ull;
            {
                BackendGuard guard(gBlankIntentLock);
                if(d->ownsBlankIntentLocked() && d->isValidationCurrent(a->lifeGen) &&
                   __atomic_load_n(&d->blankIntentSeq,__ATOMIC_ACQUIRE)==a->seq) {
                    applied=true;
                    if(a->blank) {
                        __atomic_store_n(&gPanelBlanked,true,__ATOMIC_RELEASE);
                        __atomic_store_n(&native_legacy_panel_off,1u,__ATOMIC_RELEASE);
                        advanceWakeDisplayCycle(false,0u);
                        appliedEpoch=__atomic_add_fetch(&gBlankIntentEpoch,1ull,__ATOMIC_ACQ_REL);
                    } else {
                        wasBlanked=__atomic_load_n(&gPanelBlanked,__ATOMIC_ACQUIRE);
                        __atomic_store_n(&gPanelBlanked,false,__ATOMIC_RELEASE);
                        if(wasBlanked)advanceWakeDisplayCycle(false,0u);
                        if(!d->panelPowerOff)__atomic_store_n(&native_legacy_panel_off,0u,__ATOMIC_RELEASE);
                        if(wasBlanked && !d->panelPowerOff) {
                            gBlankIntentStandbyOff=false;
                            gStandbyEntryPending=false;
                            __atomic_add_fetch(&gAwakeStandbyEpoch,1ull,__ATOMIC_ACQ_REL);
                            appliedEpoch=__atomic_add_fetch(&gBlankIntentEpoch,1ull,__ATOMIC_ACQ_REL);
                            BackendGuard lguard(d->lifecycleLock);
                            if(d->pmOffPendingAcks) {
                                d->promotePmAcksLocked(d->pmOffPendingAcks,d->pmOffFromRegistry);
                            }
                        } else {
                            appliedEpoch=__atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE);
                        }
                    }
                }
            }
            if(applied && !a->blank && !d->panelPowerOff && wasBlanked) {
                d->standbyRequested=false;
                if(lock)d->notifyWakeLocked();
            }
            if(lock)IOLockUnlock(lock);
            d->scheduleOrFlushReadyPmAcks(false);
            if(!applied || a->blank || d->panelPowerOff)return kIOReturnSuccess;
            {
                BackendGuard guard(gBlankIntentLock);
                if(!d->ownsBlankIntentLocked() || __atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE)!=appliedEpoch)
                    return kIOReturnSuccess;
            }
            d->resumeSuspendedConfirmation(false,false);
            return kIOReturnSuccess;
        };
        if(IOWorkLoop *loop=getWorkLoop())loop->runAction(act,this,&args);
        else act(this,&args,nullptr,nullptr,nullptr);
    }
    void ensurePendingConfirmArmed() {
        if(sleepReplaceActive)return;
        if(backendBootConfirmPending && !backendFlipDeferred && !latchRequest) {
            // R11-I3: Refresh readiness before deciding to suspend a boot confirmation.
            (void)tryRefreshFallbackAwake();
            if(!displayMmioReady()) {backendConfirmSuspended=true;armSuspendedConfirmPoll();return;}
            backendConfirmSuspended=false;
            uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time()-backendBootConfirmSince,&ns);
            if(ns>=kBackendFlipRetryNs)armBackendRecoveryTimerPreserving();
            else armBackendFlipRetryPreserving();
            return;
        }
        if(latchRequest && !backendFlipDeferred) {
            (void)tryRefreshFallbackAwake();
            if(!displayMmioReady()){backendConfirmSuspended=true;armSuspendedConfirmPoll();return;}
        }
        if((pendingQueueKick || sleepParkKey.request ||
            ((backendStartDeferred || hasPendingStop() || __atomic_load_n(&notifyOnlyWakePending,__ATOMIC_ACQUIRE)) &&
             !panelPowerOff && !standbyRequested) ||
            (postWakeReplaceRequired && !panelPowerOff && (!standbyRequested || displayMmioReady())) ||
            (fenceFor && !stagedRequest)) &&
           !backendFlipDeferred && !latchRequest && !backendBootConfirmPending)
            armSuspendedConfirmPoll();
    }
    void deferBackendFlip(const OriginalLegacySwapRequest *request,int slot,uint32_t stride,uint64_t submitWakeCycle) {
        backendFlipDeferred=true;backendFlipBoot=false;backendFlipBootCaller=BootCaller::None;backendFlipRequest=request;
        backendFlipSlot=slot;backendFlipStride=stride;
        backendFlipSince=reslotSince(request,mach_absolute_time());
        backendFlipWakeCycle=submitWakeCycle;
        transferred=true;
        publishProtectedScanoutState();
        armBackendFlipRetry();
    }
    bool backendFlipExpired(uint64_t now) const {
        uint64_t ns=0;absolutetime_to_nanoseconds(now-backendFlipSince,&ns);
        return ns>=kBackendFlipRetryNs;
    }
    // Shared queue-advancement after a swap finishes retiring (either normal latch or failed/unshown).
    // Keeps stagedRequest coherent and enforces the no-wake standby constraint: when allowKick is false
    // or !canTimerKickNow(), work is parked in pendingQueueKick and resumed on wake/readiness instead of
    // stranding queued/staged successors or entering blocking waitDisplayAwake().
    void advanceQueueAfterCompletion(const OriginalLegacySwapRequest *completedRequest,bool retired,bool allowKick) {
        if(sleepReplaceActive || deferContinuationKick)allowKick=false;
        if(stagedRequest && stagedRequest==completedRequest)clearStaged();
        if(stagedRequest) {
            if(stagedReady) {
                if(allowKick && !postWakeReplaceRequired && canTimerKickNow()) {
                    pendingQueueKick=false;
                    flipStagedNow();
                    return;
                }
                // Preserve stagedReady successor and park until wake/readiness returns.
                transferred=true;
                parkPendingKickIfWork();
                return;
            }
            // stagedRequest is actively fencing: preserve fence state and transferred=true; advanceStagedFence() checks canTimerKickNow().
            if(fenceFor && fenceTimer)fenceTimer->setTimeoutUS(200);
            if(systemSleepingNow())stampSleepParkDeadline(pendingSwapRequest());
            ensurePendingConfirmArmed();
            return;
        }
        transferred=false;
        timedKickDeferred=false;
        const OriginalLegacySwapRequest *head=pendingSwapRequest();
        const bool retryPendingRetire=(!retired && head!=nullptr && head==completedRequest &&
                                       (requestHasTerminalFailure(head) || requestHasConfirmedPendingRetire(head)));
        const bool hasWork=(head!=nullptr && (retired || head!=completedRequest));
        if(hasWork) {
            failedRetireRetries=0u;
            failedRetireRequest=nullptr;
            if(!deferContinuationKick && tryRetireSettledHeadLocked(allowKick && canTimerKickNow()))return;
            bool fastBlank=false;
            if(!panelPowerOff)prepareHeadForResume(&fastBlank);
            if(allowKick && (fastBlank || canTimerKickNow())) {
                pendingQueueKick=false;
                ensurePendingConfirmArmed();
                kickSwapQueue();
                return;
            }
            pendingQueueKick=true;
            stampPendingKickDeadline(head);
        } else if(retryPendingRetire) {
            if(failedRetireRequest!=head) {
                failedRetireRequest=head;
                failedRetireRetries=0u;
            }
            if(failedRetireRetries<kMaxFailedRetireRetries) {
                ++failedRetireRetries;
                pendingQueueKick=true;
                stampSleepParkDeadline(head);
            } else {
                failedRetireRetries=0u;
                failedRetireRequest=nullptr;
                clearSleepParkDeadline();
            }
        } else {
            failedRetireRetries=0u;
            failedRetireRequest=nullptr;
            clearSleepParkDeadline();
        }
        ensurePendingConfirmArmed();
    }
    void retryConfirmedRetirement(const OriginalLegacySwapRequest *request,bool allowKick=true) {
        if(!request){advanceQueueAfterCompletion(nullptr,false,allowKick);return;}
        uint64_t confirmedTime=0;
        (void)requestHasConfirmedPendingRetire(request,&confirmedTime);
        const bool retired=retireSwap(request,true,confirmedTime,false);
        if(!retired)rememberConfirmedRetirement(request,confirmedTime);
        advanceQueueAfterCompletion(request,retired,allowKick);
    }
    // Completes a swap whose frame was never submitted, without presenting it as shown: the swap is untracked first so
    // retirement cannot read scanout registers (scanReach) or hand a page back through ScanReturn, the presentation
    // timestamp is 0, collectCompletionReports() suppresses release-buffer and SwapInfo notifications, snapshot
    // retirement protection is honoured (including allowKick), and the queue is released even when retirement is disabled.
    void failUnshownSwap(const OriginalLegacySwapRequest *request,bool allowKick=true,bool sleepCancelled=false) {
        if(!request){advanceQueueAfterCompletion(nullptr,false,allowKick);return;}
        if(ml)mlReleaseReservations();
        if(!familyOwnsDeferredSwap(request)) {
            discardLostSwap(request);
            advanceQueueAfterCompletion(nullptr,false,allowKick);
            return;
        }
        if(sleepCancelled && (ml || isQueuedRequest(request)))
            __atomic_fetch_add(&native_legacy_sleep_stats[7],1ull,__ATOMIC_RELAXED);
        const bool wasBlank=requestIsBlank(request);
        if(gpuBypassRequest==request)gpuBypassRequest=nullptr;
        releaseFenceForRequest(request);
        untake(request);
        if(snapshotPin.active() && snapshotPin.deferRetireIfNeeded(request,0,shownSlot,shownSlot,nullptr,true,allowKick)) {
            transferred=true;
            ensurePendingConfirmArmed();
            return;
        }
        const bool retired=retireSwap(request,true,0,true);
        if(!retired)rememberFailedRetirement(request);
        if(wasBlank)reconcileBlankStandbyAfter(request);
        advanceQueueAfterCompletion(request,retired,allowKick);
    }
    void beginSlotConfirmation(const OriginalLegacySwapRequest *request,int slot,uint64_t submitWakeCycle) {
        directBoot=false;
        bootPreFilledBlack=false;
        confirmedBootWakeCycle=0ull;
        if(backendFlipBoot) {
            if(!backendFlipRequest && !sleepReplaceActive)settleSupersededPostWakeAttemptLocked();
            clearBackendFlip();   // a newer slot frame supersedes a deferred boot flip
        }
        clearBootConfirm();
        latchSubmitWakeCycle=submitWakeCycle;
        latchUsedBackend=lastFlipUsedBackend;
        latchBackendGen=lastFlipBackendGen;
        backendConfirmSuspended=false;
        shadowValid=false;
        pendingSlot=slot;
        submittedAt[slot]=slotSubmission;
        latchRequest=request;
        transferred=true;
        latchStart=mach_absolute_time();
        publishProtectedScanoutState();
    }
    // Run diagnostics and staging only after the caller has cleared any retry.
    void noteSlotFlipSubmitted(const OriginalLegacySwapRequest *request,int slot,uint32_t stride) {
        native_legacy_direct[0]=native_legacy_direct[0]+1;countFormat(5);
        if(phase1) {
            pendingFlipSubmitUs=nowUs();
            Phase1Write update;
            if(obsGet(5)!=stride) {
                if(obsGet(5))obsInc(9);
                obsSet(5,stride);
            }
            obsInc(1);obsSet(8,1);obsInc(26);obsValidatedUs=0;
            {
                BackendGuard guard(legacyValLock);
                for(unsigned i=0;i<8;++i)
                    if(validated[i]==request){obsValidatedUs=validatedAt[i];break;}
            }
        }
        stat(9);note(4,slot,request);noteFlipDelay(request);
        armLatchTimer(true);
        if(gopDirectPipeline)tryStageNext();
    }
    void beginBootConfirmation(const OriginalLegacySwapRequest *request,BootCaller caller,uint64_t submitWakeCycle) {
        backendBootConfirmPending=true;
        bootConfirmUsedBackend=lastFlipUsedBackend;
        backendBootConfirmSince=mach_absolute_time();
        backendBootConfirmGen=lastFlipBackendGen;
        backendBootConfirmRequest=request;
        backendBootConfirmCaller=caller;
        bootConfirmWakeCycle=submitWakeCycle;
        backendConfirmSuspended=false;
    }
    bool completeBootLatchConfirmed(BootCaller caller,const OriginalLegacySwapRequest *request,uint64_t submitWakeCycle,bool reuseExisting=false,RetiringBacking *outReplaced=nullptr) {
        // Copy has only prefilled black at this point. Even after the copy
        // finishes, GOP pixels cannot be inherited as a mapped DPU layer.
        const bool needsDesktop=caller==BootCaller::Recovery || caller==BootCaller::Copy;
        const auto confirmed=needsDesktop?ConfirmedScanout::Recovery:ConfirmedScanout::Boot;
        if(!publishProtectedScanoutState(confirmed,false,outReplaced))return false;
        if(ml && confirmed==ConfirmedScanout::Recovery && request) {
            // The GOP submission met its retry deadline. Its hardware wait
            // must not consume the budget for submitting the replacement.
            const uint64_t now=mach_absolute_time();
            const IOInterruptState st=mlLock();
            for(auto &plan:ml->plans)
                if(plan.valid && plan.request==request && plan.retrySince)plan.retrySince=now;
            mlUnlock(st);
        }
        const uint64_t confirmCycle=reuseExisting?confirmedBootWakeCycle:(submitWakeCycle?submitWakeCycle:bootConfirmWakeCycle);
        if(!reuseExisting)confirmedBootWakeCycle=confirmCycle;
        clearBootConfirm();
        if(caller!=BootCaller::Teardown) {
            const uint64_t curCycle=captureWakeDisplayCycle();
            const bool cycleCurrent=reuseExisting || (confirmCycle!=0ull && confirmCycle==curCycle);
            const bool satisfiedPostWake=(!sleepReplaceActive && postWakeReplaceRequired && cycleCurrent);
            if(satisfiedPostWake) {
                hasBackendLayout=false;
                sleepRecoveryNeeded=false;
                postWakeReplaceRequired=false;
                postWakeReplaceRetryAfter=0;
            } else if(!sleepReplaceActive && postWakeReplaceRequired && !cycleCurrent) {
                hasBackendLayout=false;
                postWakeReplaceRetryAfter=0;
            }
            if(satisfiedPostWake || (!sleepReplaceActive && !request && cycleCurrent))
                tryRefreshWakeFrameConfirmed(true,confirmCycle);
        }
        native_legacy_direct[8]=native_legacy_direct[8]+1;
        return true;
    }
    // Resume the blank/copy request without a second blocking wake.
    void resumeBootCaller(const OriginalLegacySwapRequest *request,BootCaller caller) {
        if(caller==BootCaller::None || !request)return;
        if(request!=pendingSwapRequest()) {
            untake(request);if(!mlIsQueuedSwap(request))removeValidated(request);
            transferred=false;
            if(canTimerKickNow())kickSwapQueue();
            else parkPendingKickIfWork();
            return;
        }
        transferred=false;
        bootCallerResuming=true;
        kickSwapQueue();
        bootCallerResuming=false;
    }
    // Complete an already-latched pure-black blank swap directly after releasing the backend
    // polling pin, without re-entering bootScanoutCurrent() where a concurrent backend retirement
    // could spuriously detach routing and re-submit a second boot flip (R5-M7).
    bool finishConfirmedBlankSwap(const OriginalLegacySwapRequest *request) {
        unsigned enabled=0;PE_parse_boot_argn("offline-legacy-transfer",&enabled,sizeof(enabled));
        if(enabled!=1 || sleepReplaceActive || !logicalPmReady() || !bootMapping || !primary ||
           !request || request!=pendingSwapRequest() || !isValidated(request) || !isPureBlackBlankRequest(request))
            return false;
        if(ml && ml->recoveryNeedsFullFrame) {
            ValidatedPlan plan={};
            if(!mlCopyValidatedPlan(request,&plan) || !plan.bgUpdated || !plan.layers[0].updated ||
               !mlSuppliesRequiredUpdates(plan))
                return false;
        }
        PE_Video blank={};
        uint32_t bw=0,bh=0;getDisplayDimensions(&bw,&bh);
        if(PE_current_console(&blank) || blank.v_baseAddr!=bootMapping->getPhysicalAddress() ||
           blank.v_width!=bw || blank.v_height!=bh || blank.v_depth!=32 || blank.v_rotate ||
           !native_legacy_surface_bounds(bw,bh,blank.v_rowBytes,bootMapping->getLength(),bootMapping->getLength()))
            return false;
        BootWrite write;
        if(!write.claim(displayId))return false;
        if(!bootPreFilledBlack || __atomic_load_n(&gBootContentOwner,__ATOMIC_ACQUIRE)!=displayId)return false;
        const uint64_t blankLength=uint64_t(bw)*bh*4;
        hasBackendLayout=false;
        if(ml) {
            ml->recoveryNeedsFullFrame=false;
            __atomic_store_n(&ml->requiredUpdates,0u,__ATOMIC_RELEASE);
            mlSetGopHasCopiedDesktop(false);
        }
        noteScanTaken(request,&scanBlank);
        shadowValid=false;
        transferred=true;
        write.release();
        native_legacy_frame_observed(1,0,0,0,0,0);
        stat(8);note(8,-1,request);
        if(!ml) {
            const uint32_t colors[4]={0xff000000U,0,0,0};
            const uint64_t counts[4]={(uint64_t)bw*bh,0,0,0};
            native_legacy_frame_colors_observed(colors,counts,0);
        }
        native_legacy_transfer_observed(kIOReturnSuccess,request,blankLength);
        finishTransfer(request,false,mach_absolute_time());
        if(ml)mlSyncValidatedState();
        reconcileBlankStandbyAfter(request);
        return true;
    }
    // Polls an unconfirmed boot flip (backend or linear). Returns true if the boot flip is now confirmed latched.
    bool pollBootConfirmOnce(bool &terminalHandled) {
        terminalHandled=false;
        if(!backendBootConfirmPending)return true;
        if(!directOn) {
            const OriginalLegacySwapRequest *req=backendBootConfirmRequest;
            const BootCaller caller=backendBootConfirmCaller;
            const uint64_t confirmCycle=bootConfirmWakeCycle;
            clearBootConfirm();
            backendConfirmSuspended=false;
            if(req){untake(req);removeValidated(req);transferred=false;}
            else if(caller!=BootCaller::None && caller!=BootCaller::Teardown && !sleepReplaceActive) {
                finishInternalPostWakeReplace(false,false,confirmCycle);
            } else {transferred=false;}
            terminalHandled=true;
            return false;
        }
        uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time()-backendBootConfirmSince,&ns);
        auto failConfirmation=[&]() {
            if(ml) {
                for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
                    const int ss=ml->shownSlots[l];
                    if(ss>=0 && ss<int(MultiLayerState::kMaxSlots))unconfirmedSlotMask|=(1u<<unsigned(ss));
                }
            } else if(shownSlot>=0 && shownSlot<int(kDirectSlots)) {
                unconfirmedSlotMask|=(1u<<unsigned(shownSlot));
            }
            bootScanoutUncertain=true;
            const auto *req=backendBootConfirmRequest;
            const BootCaller caller=backendBootConfirmCaller;
            const uint64_t confirmCycle=bootConfirmWakeCycle;
            clearBootConfirm();
            backendConfirmSuspended=false;
            if(req)failUnshownSwap(req,canTimerKickNow(),false);
            else if(caller!=BootCaller::None && caller!=BootCaller::Teardown && !sleepReplaceActive) {
                finishInternalPostWakeReplace(false,false,confirmCycle);
            } else {transferred=false;ensurePendingConfirmArmed();}
            terminalHandled=true;
            return false;
        };
        if(ns>=kBackendConfirmTimeoutNs)return failConfirmation();
        if(!isBlankIntentAuthorized())return failConfirmation();
        if(!displayMmioReadyForActiveOp())(void)tryRefreshFallbackAwake();
        const bool ready=displayMmioReadyForActiveOp();
        absolutetime_to_nanoseconds(mach_absolute_time()-backendBootConfirmSince,&ns);
        if(ns>=kBackendConfirmTimeoutNs)return failConfirmation();
        if(!ready) {
            backendConfirmSuspended=true;
            armSuspendedConfirmPoll();
            terminalHandled=true;
            return false;
        }
        backendConfirmSuspended=false;
        bool latchedNow=false;
        // Pin a backend through publication. A raw poll has no equivalent
        // barrier and must still own the latest submission at publication.
        auto b=bootConfirmUsedBackend?loadActiveDpuBackend():ActiveDpuBackend(nullptr,0,false);
        if(bootConfirmUsedBackend) {
            if(b.contended)return false;
            if(!backendActive || b.gen!=backendBootConfirmGen || !b.ops || !b.ops->pollLatched) {
                b.release();
                // Backend stopped, unregistered or replaced: never query a different backend or fall back to raw 0x3.
                return failConfirmation();
            }
            uint64_t confirm=0;
            latchedNow=b.ops->pollLatched(b.ops->context,&confirm);
        } else if(mdp) {
            const DisplayMmioGuard mmioGuard;
            if(!mmioGuard.entered()) {
                backendConfirmSuspended=true;
                if(!sleepReplaceActive)armSuspendedConfirmPoll();
                terminalHandled=true;
                return false;
            }
            latchedNow=(mdp[kCtlFlush/4]&0x3)==0;
        } else {
            latchedNow=true;
        }
        absolutetime_to_nanoseconds(mach_absolute_time()-backendBootConfirmSince,&ns);
        if(ns>=kBackendConfirmTimeoutNs){b.release();return failConfirmation();}
        if(latchedNow) {
            const OriginalLegacySwapRequest *req=backendBootConfirmRequest;
            const BootCaller caller=backendBootConfirmCaller;
            const uint64_t confirmCycle=bootConfirmWakeCycle;
            RetiringBacking replaced[kProtectedScanoutSlots]={};
            if(!completeBootLatchConfirmed(caller,req,confirmCycle,false,replaced)){b.release();return failConfirmation();}
            // Release the backend generation pin strictly after protected-state publication and
            // BEFORE retiring-backing descriptor destruction or any queue continuation (R5-M7).
            b.release();
            for(auto &backing:replaced)backing.release();
            if(!backendFlipDeferred && !latchRequest && caller!=BootCaller::None) {
                if(req) {
                    if(caller!=BootCaller::Blank || !finishConfirmedBlankSwap(req))
                        resumeBootCaller(req,caller);
                } else if(caller!=BootCaller::Teardown && !sleepReplaceActive) {
                    finishInternalPostWakeReplace(true,true,confirmCycle);
                }
                terminalHandled=true;
            }
            return true;
        }
        return false;
    }
    // latchTick(): retry a deferred frame or poll boot confirmation. Returns true when latchTick() must not continue.
    bool retryDeferredBackendFlip() {
        if(backendBootConfirmPending) {
            bool terminalHandled=false;
            const bool confirmed=pollBootConfirmOnce(terminalHandled);
            if(terminalHandled)return true;
            if(!confirmed && !backendFlipDeferred) {
                uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time()-backendBootConfirmSince,&ns);
                if(ns>=kBackendFlipRetryNs)armBackendRecoveryTimer();
                else armBackendFlipRetry();
                return true;
            }
            if(confirmed && !backendFlipDeferred && !latchRequest)return true;
        }
        if(!backendFlipDeferred)return false;
        if(!directOn) {
            const OriginalLegacySwapRequest *request=backendFlipRequest;
            const bool wasBoot=backendFlipBoot;
            const BootCaller caller=backendFlipBootCaller;
            const uint64_t cycle=backendFlipWakeCycle;
            clearBackendFlip();
            if(request){untake(request);removeValidated(request);transferred=false;}
            else if(wasBoot && caller!=BootCaller::None && caller!=BootCaller::Teardown && !sleepReplaceActive)
                finishInternalPostWakeReplace(false,false,cycle);
            else transferred=false;
            return true;
        }
        if(backendFlipBoot) {
            const OriginalLegacySwapRequest *request=backendFlipRequest;
            const BootCaller caller=backendFlipBootCaller;
            const uint64_t attemptCycle=backendFlipWakeCycle?backendFlipWakeCycle:postWakeAttemptWakeCycle;
            // Verify the originating swap is still the queue head BEFORE submitting any boot flip.
            if(request && request!=pendingSwapRequest()) {
                if(mlIsQueuedSwap(request) || isQueuedRequest(request))reslotSince(request,backendFlipSince);
                clearBackendFlip();
                untake(request);if(!mlIsQueuedSwap(request) && !isQueuedRequest(request))removeValidated(request);
                transferred=false;
                if(canTimerKickNow()){ensurePendingConfirmArmed();kickSwapQueue();}
                else parkPendingKickIfWork();
                return true;
            }
            if(!displayMmioReady()) {
                const bool sleepCancel=systemSleepingNow();
                clearBackendFlip();
                if(request) {
                    if(caller==BootCaller::Blank && sleepCancel) {
                        __atomic_fetch_add(&native_legacy_sleep_stats[6],1ull,__ATOMIC_RELAXED);
                        failUnshownSwap(request,false,false);
                    } else {
                        failUnshownSwap(request,false,sleepCancel);
                    }
                } else if(caller!=BootCaller::None && caller!=BootCaller::Teardown && !sleepReplaceActive)
                    finishInternalPostWakeReplace(false,false,attemptCycle);
                else transferred=false;
                return true;
            }
            if(bootScanoutCurrent()) {
                clearBackendFlip();
                if(request)resumeBootCaller(request,caller);
                else if(caller!=BootCaller::None && caller!=BootCaller::Teardown && !sleepReplaceActive) {
                    const uint64_t reuseCycle=confirmedBootWakeCycle;
                    if(completeBootLatchConfirmed(caller,nullptr,reuseCycle,true))finishInternalPostWakeReplace(true,true,reuseCycle,true);
                    else finishInternalPostWakeReplace(false,false,attemptCycle);
                } else transferred=false;
                return true;
            }
            if(backendFlipExpired(mach_absolute_time())) {
                // Budget exhausted: never submit late, never write boot memory behind a busy backend.
                clearBackendFlip();
                if(request)failUnshownSwap(request,true,false);
                else if(caller!=BootCaller::None && caller!=BootCaller::Teardown && !sleepReplaceActive)
                    finishInternalPostWakeReplace(false,false,attemptCycle);
                else transferred=false;
                return true;
            }
            BootWrite write;
            if(!write.claim(displayId)){armBackendFlipRetry();return true;}
            if(!isBlankIntentAuthorized()) {
                write.release();
                clearBackendFlip();
                if(request)failUnshownSwap(request,false,false);
                else if(caller!=BootCaller::None && caller!=BootCaller::Teardown && !sleepReplaceActive) {
                    postWakeReplaceRequired=false;
                    postWakeReplaceRetryAfter=0;
                    settleSupersededPostWakeAttemptLocked();
                    transferred=false;
                } else transferred=false;
                return true;
            }
            if(bootPreFilledBlack && __atomic_load_n(&gBootContentOwner,__ATOMIC_ACQUIRE)!=displayId) {
                // Another writer displaced this request's prefill.
                write.release();
                clearBackendFlip();
                if(request)failUnshownSwap(request,true,false);
                else if(caller!=BootCaller::None && caller!=BootCaller::Teardown && !sleepReplaceActive)
                    finishInternalPostWakeReplace(false,false,attemptCycle);
                else transferred=false;
                return true;
            }
            refreshFrameBackend();
            uint64_t retryBudgetAbs=0;
            nanoseconds_to_absolutetime(kBackendFlipRetryNs,&retryBudgetAbs);
            const uint64_t retryDeadline=backendFlipSince?(backendFlipSince+retryBudgetAbs):0ull;
            const FlipOutcome o=submitBootFlip(request,caller,attemptCycle,retryDeadline);
            write.release();
            if(o==FlipOutcome::Busy && !backendFlipExpired(mach_absolute_time())) {armBackendFlipRetry();return true;}
            if(o==FlipOutcome::Submitted) {
                clearBackendFlip();
                const bool needsConfirm=lastFlipUsedBackend || linearCtlFlushPending();
                if(needsConfirm) {
                    // Wait for hardware latch confirmation before setting directBoot=true / shownSlot=-1 or
                    // resuming the blank/copy caller so the previous direct slot cannot be evicted mid-scanout.
                    if(!lastFlipUsedBackend)beginBootConfirmation(request,caller,attemptCycle);
                    armBackendFlipRetry();
                    return true;
                }
                if(!completeBootLatchConfirmed(caller,request,attemptCycle)) {
                    bootScanoutUncertain=true;
                    if(request)failUnshownSwap(request,true,false);
                    else if(caller!=BootCaller::None && caller!=BootCaller::Teardown && !sleepReplaceActive)
                        finishInternalPostWakeReplace(false,false,attemptCycle);
                    else transferred=false;
                    return true;
                }
                if(request)resumeBootCaller(request,caller);
                else if(caller!=BootCaller::None && caller!=BootCaller::Teardown && !sleepReplaceActive)
                    finishInternalPostWakeReplace(true,true,attemptCycle);
                else transferred=false;
                return true;
            }
            // Unsubmitted boot flip: the caller cannot safely draw boot memory.
            clearBackendFlip();
            if(request)failUnshownSwap(request,true,false);
            else if(caller!=BootCaller::None && caller!=BootCaller::Teardown && !sleepReplaceActive)
                finishInternalPostWakeReplace(false,false,attemptCycle);
            else transferred=false;
            return true;
        }
        const OriginalLegacySwapRequest *request=backendFlipRequest;
        const int slot=backendFlipSlot;
        const uint32_t stride=backendFlipStride;
        if(!request || slot<0 || request!=pendingSwapRequest()) {
            // Superseded / preempted: preserve original retry timestamp and validation if still queued (R5-M4).
            if(request && (mlIsQueuedSwap(request) || isQueuedRequest(request)))
                reslotSince(request,backendFlipSince);
            clearBackendFlip();
            if(request){untake(request);if(!mlIsQueuedSwap(request) && !isQueuedRequest(request))removeValidated(request);}
            transferred=false;
            if(postWakeReplaceRequired && !sleepReplaceActive) {
                if(!panelPowerOff && !standbyRequested && displayMmioReady()) {
                    (void)stepPostWakeReplaceLocked();
                    if(postWakeReplaceRequired)ensureRecoveryTimerArmedLocked();
                    return true;
                }
                ensureRecoveryTimerArmedLocked();
                parkPendingKickIfWork();
                return true;
            }
            if(canTimerKickNow()){ensurePendingConfirmArmed();kickSwapQueue();}
            else parkPendingKickIfWork();
            return true;
        }
        if(postWakeReplaceRequired && !sleepReplaceActive) {
            if(backendFlipExpired(mach_absolute_time())) {
                clearBackendFlip();
                failUnshownSwap(request,false,false);
                ensureRecoveryTimerArmedLocked();
                return true;
            }
            if(!panelPowerOff && !standbyRequested && displayMmioReady()) {
                (void)stepPostWakeReplaceLocked();
                if(postWakeReplaceRequired)ensureRecoveryTimerArmedLocked();
                return true;
            }
            ensureRecoveryTimerArmedLocked();
            return true;
        }
        if(!isBlankIntentAuthorized()) {
            clearBackendFlip();
            failUnshownSwap(request,false,false);
            return true;
        }
        if(!displayMmioReady()) {
            const bool sleepCancel=systemSleepingNow();
            clearBackendFlip();
            failUnshownSwap(request,false,sleepCancel);
            return true;
        }
        // Deadline checked before any submission, so a backend that becomes ready after the budget never gets the frame.
        if(backendFlipExpired(mach_absolute_time())) {
            clearBackendFlip();
            failUnshownSwap(request,true);
            return true;
        }
        refreshFrameBackend();
        if(ml)backendFlipNeedsReslot=true;
        if(!backendFlipNeedsReslot && !backendStartDeferred && !gpuWrote(request,&directSlots[slot],&pendingE1)){armBackendFlipRetry();return true;}
        // R11-I5: Re-check absolute deadline immediately before hardware submission.
        if(backendFlipExpired(mach_absolute_time())) {
            clearBackendFlip();
            failUnshownSwap(request,true);
            return true;
        }
        const uint64_t attemptCycle=backendFlipWakeCycle;
        const FlipOutcome o=backendFlipNeedsReslot?FlipOutcome::NeedsReslot:flip(directSlots[slot].iova,stride,&directSlots[slot],request,BootCaller::None,0ull,attemptCycle);
        if(o==FlipOutcome::NeedsReslot) {
            // Revalidate mapping and fences within the original submission deadline.
            reslotSince(request,backendFlipSince);
            clearBackendFlip();
            untake(request);
            transferred=false;
            if(canTimerKickNow()){ensurePendingConfirmArmed();kickSwapQueue();}
            else parkPendingKickIfWork();
            return true;
        }
        if(o==FlipOutcome::Submitted) {
            clearBackendFlip(false);
            noteSlotFlipSubmitted(request,slot,stride);
            return true;
        }
        if(o==FlipOutcome::Busy && !backendFlipExpired(mach_absolute_time())) {armBackendFlipRetry();return true;}
        // Still busy after the retry budget, or impossible to submit: safe failure, keep the backend's protection intact.
        clearBackendFlip();
        failUnshownSwap(request,true);
        return true;
    }
    static bool validUbwcCoverage(const native_dpu::UbwcInfo &u,uint32_t w,uint32_t h) {
        return u.active && u.totalBytes<=(64u<<20) && u.pixelOffset>=4096u && u.pixelOffset<u.totalBytes &&
               !(u.pixelOffset&4095u) && u.pixelPitch && u.pixelPitch<=0xffffu && !(u.pixelPitch&255u) &&
               u.flagPitch && u.flagPitch<=0xffffu && !(u.flagPitch&63u) && w && h &&
               w<=u.pixelPitch/4u && h<=(u.totalBytes-u.pixelOffset)/u.pixelPitch &&
               (w+15u)/16u<=u.flagPitch && (h+3u)/4u<=u.pixelOffset/u.flagPitch;
    }
    bool backingCurrent(const DirectSlot &s,bool video) const {
        if(video)return !s.ubwc.active;
        if(!s.ubwc.active)return linearEligible(s.anchorPhysical);
        if(!backendActive || s.mappedBackendGen!=backendStartedGen ||
           s.mappedActivationSeq!=backendActivationSeq || !&native_dpu_ubwc_ready ||
           !native_dpu_ubwc_ready() || !&native_dpu_ubwc_companion_matches ||
           !native_dpu_ubwc_companion_matches(s.anchorPhysical,s.compMemory,true))return false;
        if(!&native_dpu_query_ubwc_surface)return true;
        uint32_t total=0,off=0,pitch=0,flag=0;
        if(!native_dpu_query_ubwc_surface(s.anchorPhysical,&total,&off,&pitch,&flag))return false;
        return !(total || off || pitch || flag) || (total==s.ubwc.totalBytes && off==s.ubwc.pixelOffset &&
            pitch==s.ubwc.pixelPitch && flag==s.ubwc.flagPitch);
    }
    // Bind the cached layout to the descriptor actually wired into this slot.
    // VideoInfo::bytes includes both plane sizes, validated by validateVideo().
    static bool linearExtentValid(OSObject *surface,uint64_t bytes,const native_dpu::LayerDesc &layer) {
        const auto &g=layer.geom;
        const uint64_t w=uint64_t(g.sx)+g.sw,h=uint64_t(g.sy)+g.sh;
        if(!g.sw || !g.sh || w>16384 || h>16384)return false;
        const auto allocation=native_legacy_surface_allocation(surface);
        const auto &v=layer.video;
        if(v.enabled()) {
            const uint64_t row=w*(v.tenBit?2u:1u);
            return !(h&1u) && v.yPitch>=row && v.uvPitch>=row &&
                v.yBase+h*v.yPitch<=v.uvBase &&
                v.uvBase+(h/2)*v.uvPitch<=v.bytes &&
                v.bytes<=allocation && allocation<=bytes;
        }
        const unsigned bpp=layer.format==native_dpu::kFmtRgba16f?8u:4u;
        return layer.stride<=0xffffu && !(layer.stride&3u) && layer.stride*h<=UINT32_MAX &&
            native_legacy_surface_bounds_bpp(uint32_t(w),uint32_t(h),bpp,layer.stride,allocation,bytes);
    }
    static bool layerExtentValid(const DirectSlot &s,const native_dpu::LayerDesc &layer) {
        if(!s.memory || !s.pages)return false;
        const auto bytes=(s.compMemory?s.compMemory:s.memory)->getLength();
        if(!bytes || bytes>uint64_t(s.pages)*4096ull)return false;
        const auto &g=layer.geom;
        if(s.ubwc.active)return layer.ubwc.active && !layer.video.enabled() &&
            layer.format!=native_dpu::kFmtRgba16f && bytes>=s.ubwc.totalBytes &&
            validUbwcCoverage(s.ubwc,g.sx+g.sw,g.sy+g.sh);
        return !s.compMemory && !layer.ubwc.active && linearExtentValid(s.surface,bytes,layer);
    }
    // Recheck the IOSurface descriptor and companion after sleeping and
    // again after canScanout(), immediately before handing off to hardware.
    bool layerMappingsCurrent(const int *slots,const native_dpu::LayerDesc *layers) const {
        for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
            if(slots[l]<0)continue;
            const auto &s=ml->slots[slots[l]];
            if(!ml->fenceMappings[l].matches(s) || s.mappedBackendGen!=backendStartedGen ||
               s.mappedActivationSeq!=backendActivationSeq || native_legacy_surface_descriptor(s.surface)!=s.memory)
                return false;
            if(!layerExtentValid(s,layers[l]) || !backingCurrent(s,layers[l].video.enabled()))return false;
        }
        return true;
    }
    // Multi-layer DPU backend flip: never falls back to linear 2-pipe kVig[2] when count > 1 or non-linear/scaled/sub-rect.
    bool flipLayers(const ActiveDpuBackend &b,const native_dpu::LayerDesc *layers,uint32_t count,uint32_t background,
                    const OriginalLegacySwapRequest *request=nullptr,const int *slots=nullptr) {
        if(!backendActive || !layers || count>native_dpu::kMaxLayers)return false;
        if(b.gen!=backendStartedGen || !b.ops ||
           (!b.ops->present && !(nativeDpuBackendHasV2(b.ops) && b.ops->presentWithBackground)))return false;
        if(!displayMmioReady())return false;
        bool anyActive=false;
        for(uint32_t i=0;i<count;++i)if(layers[i].active){anyActive=true;break;}
        const auto fl=native_dpu::FetchLayout::fromLayers(layers,count,background);
        const bool fastFlip=anyActive && hasBackendLayout && !needsFullRedrawAfterWake && fl.matches(lastBackendLayout);
        if(!fastFlip && b.ops->canScanout && anyActive && !b.ops->canScanout(b.ops->context,layers,count)) {
            hasBackendLayout=false;
            return false;
        }
        if((slots && !layerMappingsCurrent(slots,layers)) || reslotBudgetExpired(request) ||
           !displayMmioReady() || __atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE)!=b.gen) {
            hasBackendLayout=false;
            return false;
        }
        const bool ok=(nativeDpuBackendHasV2(b.ops) && b.ops->presentWithBackground)
            ? b.ops->presentWithBackground(b.ops->context,layers,count,background,fastFlip,nullptr)
            : (b.ops->present && b.ops->present(b.ops->context,layers,count,fastFlip,nullptr));
        if(!ok) {
            hasBackendLayout=false;
            return false;
        }
        slotSubmission=__atomic_add_fetch(&gScanoutSubmission,1ull,__ATOMIC_ACQ_REL);
        {
            BackendGuard guard(gLifecycleLock);
            __atomic_store_n(&gRoutingDetached,false,__ATOMIC_RELEASE);
        }
        backendOwned=true;
        lastFlipUsedBackend=true;
        lastFlipBackendGen=b.gen;
        pendingStride=(count>0 && layers[0].active)?layers[0].stride:0u;
        lastBackendLayout=fl;
        hasBackendLayout=anyActive;
        if(anyActive)needsFullRedrawAfterWake=false;
        (void)armVblankFor(vblankRegistration(),true);
        return true;
    }
    // The slot that holds this surface, mapping it into a free allowed slot (never one shown/pending/staged/pinned) the first time.
    // A transient miss (-1), an invalid layout and a pool blocked by retirement need different recovery paths.
    static constexpr int kInvalidLayerLayout=-2,kRetiringSlotsFull=-3;
    int directSlot(OSObject *surface,IOMemoryDescriptor *memory,uint32_t reqW=0,uint32_t reqH=0,bool isVideo=false,
                   const native_dpu::LayerDesc *layout=nullptr) {
        ++directClock;
        DirectSlot *pool=mlSlotPool();
        const unsigned maxSlots=mlSlotCount();
        const uint32_t allowedMask=ml?(ml->slotMask & native_dpu::kMaxAllowedSlotMask):native_dpu::kDefaultSlotMask1Layer;
        const uint32_t maxPages=directPagesCap?directPagesCap:8192u;
        uint32_t covW=reqW,covH=reqH;
        if(!covW || !covH)getDisplayDimensions(&covW,&covH);
        const uint64_t seq=lockRetiringKeys();
        discardReplacedSlotsLocked();
        const uint32_t reserved=reservedMappingSlotsLocked(displayId);
        const bool retiringBlocks=ml && (allowedMask & (gRetiringSlotMask|unconfirmedSlotMask));
        // A waiting frame may reuse its own exact mappings, never remap them.
        const uint32_t reusable=(ml && gPendingSubmitDisplayId==displayId)?
            ml->reservedSlotMask & ~gRetiringSlotMask & __atomic_load_n(&gPendingSubmitSlotMask,__ATOMIC_RELAXED):0;
        uint32_t owned=0;
        for(unsigned k=0;k<maxSlots;++k)
            if(gMappedSlotOwner[k]==displayId)owned|=1u<<k;
        unlockRetiringKeys(seq);
        int pick=-1;
        for(unsigned k=0;k<maxSlots;++k) {
            if(!(allowedMask & (1u<<k)))continue;
            if(((reserved&~reusable)&(1u<<k)) || !(owned&(1u<<k)))continue;
            if(pool[k].surface==surface && pool[k].memory==memory) {
                const auto &cached=pool[k];
                const bool stale=!backingCurrent(cached,isVideo) ||
                    (cached.ubwc.active && !validUbwcCoverage(cached.ubwc,covW,covH));
                if(!stale) {
                    pool[k].used=directClock;
                    if(backendActive && !pool[k].ubwc.active &&
                       (pool[k].mappedBackendGen!=backendStartedGen ||
                        pool[k].mappedActivationSeq!=backendActivationSeq)) {
                        pool[k].mappedBackendGen=backendStartedGen;
                        pool[k].mappedActivationSeq=backendActivationSeq;
                        pool[k].mapGen=++directMapGen;
                    }
                    if(pool[k].anchorPhysical)publishSlotAnchor(displayId,k,pool[k].anchorPhysical);
                    return int(k);
                }
                hasBackendLayout=false;
                if(!ml) {
                    if(isSlotPinned(int(k)))return -1;
                    pick=int(k);
                    break;
                }
                pool[k].used=0;
                if(pick<0 && !isSlotPinned(int(k)))pick=int(k);
            }
        }
        if(pick<0) {
            for(unsigned k=0;k<maxSlots;++k) {
                if(!(allowedMask & (1u<<k)))continue;
                if(reserved&(1u<<k))continue;
                if(isSlotPinned(int(k)))continue;
                if(pick<0 || (!pool[k].surface && (!ml || pool[pick].surface)) ||
                   (pool[k].surface && pool[pick].surface && pool[k].used<pool[pick].used))pick=int(k);
            }
        }
        if(pick<0)return retiringBlocks?kRetiringSlotsFull:-1;
        DirectSlot &slot=pool[pick];
        const bool hadUbwc=slot.ubwc.active;
        if(slot.surface) {
            if(ml)mlClearSlotAnchor(unsigned(pick));
            withdrawSlotAnchor(displayId,unsigned(pick),slot.anchorPhysical);
            slot.backing().release();
            slot={};
            native_legacy_direct[6]=native_legacy_direct[6]+1;
        }
        if(ml && (!memory->getLength() || memory->getLength()>uint64_t(maxPages)*4096ull))return kInvalidLayerLayout;
        if(memory->getLength()>uint64_t(maxPages)*4096ull || memory->prepare()!=kIOReturnSuccess){native_legacy_direct[2]=native_legacy_direct[2]+1;return -1;}
        IOByteCount seg0Len=0;
        const addr64_t anchorPa=memory->getPhysicalSegment(0,&seg0Len,kIOMemoryMapperNone);
        IOMemoryDescriptor *compMem=nullptr;
        native_dpu::UbwcInfo ubwc={};
        bool companionFailed=false;
        bool companionAbsentVerified=false;
        if(!isVideo && anchorPa && !(anchorPa&0xfff) && backendActive &&
           &native_dpu_ubwc_ready && native_dpu_ubwc_ready() && &native_dpu_retain_ubwc_companion) {
            uint32_t uTotal=0,uOff=0,uPitch=0,uFlag=0;
            if(native_dpu_retain_ubwc_companion(anchorPa,&compMem,&uTotal,&uOff,&uPitch,&uFlag)) {
                const native_dpu::UbwcInfo cand={true,uOff,uPitch,uFlag,uTotal};
                IOMemoryDescriptor *checkMem=compMem?compMem:memory;
                const auto cap=compMem?native_dpu::kCapUbwcCompanion:native_dpu::kCapUbwcDirect;
                if((!ml || (ml->ubwcEnabled && (ml->ubwcCaps&cap))) &&
                   validUbwcCoverage(cand,covW,covH) && checkMem->getLength()>=uTotal && checkMem->getLength()<=uint64_t(maxPages)*4096ull) {
                    ubwc=cand;
                } else {
                    companionFailed=true;
                    if(compMem){compMem->complete();compMem->release();compMem=nullptr;}
                    hasBackendLayout=false;
                    memory->complete();
                    return kInvalidLayerLayout;
                }
            } else if(&native_dpu_query_ubwc_surface &&
                      native_dpu_query_ubwc_surface(anchorPa,nullptr,nullptr,nullptr,nullptr)) {
                memory->complete();
                hasBackendLayout=false;
                return kInvalidLayerLayout;
            } else if(&native_dpu_ubwc_companion_matches &&
                      native_dpu_ubwc_companion_matches(anchorPa,nullptr,false)) {
                companionAbsentVerified=true;
            }
        } else if(!isVideo && anchorPa && !(anchorPa&0xfff) &&
                  ((&native_dpu_query_ubwc_surface && native_dpu_query_ubwc_surface(anchorPa,nullptr,nullptr,nullptr,nullptr)) ||
                   (&native_dpu_ubwc_companion_matches && !native_dpu_ubwc_companion_matches(anchorPa,nullptr,false)))) {
            memory->complete();
            hasBackendLayout=false;
            return kInvalidLayerLayout;
        } else if(backendActive && !(&native_dpu_retain_ubwc_companion)) {
            companionAbsentVerified=true;
        }
        if(layout && !ubwc.active && !linearExtentValid(surface,memory->getLength(),*layout)) {
            memory->complete();
            return kInvalidLayerLayout;
        }
        IOMemoryDescriptor *mapMem=compMem?compMem:memory;
        if(ml && compMem)memory->complete();
        unsigned count=0;bool ok=true;
        for(IOByteCount offset=0;offset<mapMem->getLength() && ok;) {
            IOByteCount length=0;
            const addr64_t pa=mapMem->getPhysicalSegment(offset,&length,kIOMemoryMapperNone);
            if(!pa || (pa&0xfff) || !length || (ml && length<mapMem->getLength()-offset && (length&0xfff))){ok=false;break;}
            for(IOByteCount at=0;at<length && offset+at<mapMem->getLength();at+=4096) {
                if(count>=maxPages){ok=false;break;}
                directPages[count++]=pa+at;
            }
            offset+=length;
        }
        const uint32_t iova=ok?mapScanoutSlot(displayId,unsigned(pick),directPages,count):0;
        if(!iova) {
            if(compMem){compMem->complete();compMem->release();}
            if(!ml || !compMem)memory->complete();
            native_legacy_direct[2]=native_legacy_direct[2]+1;
            // Compressed memory cannot fall through to the linear copy path.
            return ubwc.active?kInvalidLayerLayout:-1;
        }
        surface->retain();memory->retain();
        const uint64_t firstPa=count?directPages[0]:0;
        const uint64_t midPa=count?directPages[count/2]:0;
        const uint64_t lastPa=count?directPages[count-1]:0;
        const bool verifiedMapping=backendActive && !companionFailed && (isVideo || ubwc.active || companionAbsentVerified);
        slot={surface,memory,compMem,iova,count,directClock,firstPa,midPa,lastPa,anchorPa,++directMapGen,verifiedMapping?backendStartedGen:0ull,verifiedMapping?backendActivationSeq:0ull,ubwc,ml && compMem};
        if(hadUbwc!=ubwc.active)hasBackendLayout=false;
        if(ml && anchorPa && !(anchorPa&0xfff))mlSetSlotAnchor(unsigned(pick),surface,memory,anchorPa);
        publishSlotAnchor(displayId,unsigned(pick),anchorPa);
        native_legacy_direct[1]=native_legacy_direct[1]+1;
        return pick;
    }
    // Multi-layer GPU fence wait uses the same active layer set on every retry.
    bool gpuWroteLayers(const OriginalLegacySwapRequest *request,const int *slots,unsigned count,E1Snapshot *outE1=nullptr) {
        traceGpuComplete=false;
        if(!outE1)outE1=&pendingE1;
        if(count==0u) {
            if(fenceFor) {
                disarmFenceWatch();
                if(fenceTimer)fenceTimer->cancelTimeout();
                fenceFor=nullptr;fenceForGen=0;fenceSince=0;fenceCaptured=false;fenceSlow=false;
            }
            *outE1={};
            return true;
        }
        const ActiveDpuBackend b=loadActiveDpuBackend();
        const bool backendFenceContended=b.contended && backendActive;
        const bool providerEligible=(b.ops && !b.ops->start) || (backendActive && b.gen==backendStartedGen);
        const NativeDpuBackendOps *dpuOps=providerEligible?b.ops:nullptr;
        const bool useBackendFence=dpuOps && dpuOps->querySurfaceFences;
        const uint64_t curReqGen=validatedGenOf(request);
        if(fenceFor!=request || fenceForGen!=curReqGen || (!backendFenceContended && ((fenceUsedBackend!=useBackendFence) || (fenceBackendGen!=b.gen)))) {
            disarmFenceWatch();
            fenceFor=request;fenceForGen=curReqGen;fenceTarget=0;fenceTarget1=0;fenceSince=0;fenceCaptured=false;fenceCapturedBothRings=false;fenceSlow=false;
            if(!backendFenceContended){fenceUsedBackend=useBackendFence;fenceBackendGen=b.gen;}
            e1HaveSurf=false;e1SurfTarget[0]=e1SurfTarget[1]=0;e1SurfEpoch=0;
            e1StartUs=e1SurfReadyUs=e1GlobalReadyUs=0;e1Flags=0;
        }
        if(backendFenceContended) {
            if(!fenceSince)fenceSince=mach_absolute_time();
            reslotSince(request,fenceSince);
            if(fenceTimer)fenceTimer->setTimeoutUS(500);
            return false;
        }
        auto finishReady=[&]() -> bool {
            fenceFor=nullptr;
            fenceForGen=0;
            return true;
        };
        const DirectSlot *pool=mlSlotPoolConst();
        const unsigned maxSlots=mlSlotCount();
        uint32_t submitted=0,retired=0,detail[3]={0,0,4};
        if(!useBackendFence && !&native_adreno_surface_fence && !&native_adreno_both_rings_fences &&
           !&native_adreno_fences_detail && !&native_adreno_fences) {
            if(__atomic_load_n(&gBackendFenceRequired,__ATOMIC_ACQUIRE)) {
                if(!fenceSince)fenceSince=mach_absolute_time();
                reslotSince(request,fenceSince);
                if(fenceTimer)fenceTimer->setTimeoutUS(500);
                return false;
            }
            *outE1={};
            gpuTraceEvent(GpuTraceDisplayFence,0,traceId(request),0,0,0,0,0,0,0,4);
            return finishReady();
        }
        NativeAdrenoSurfaceFenceInfo combinedSfi={};
        bool known=false;
        bool lockFreeOnly=false;
        bool bothRings=false;
        uint32_t r0Sub=0,r0Hw=0,r1Sub=0,r1Hw=0;
        const bool useE1Query=!useBackendFence && (&native_adreno_surface_fence!=nullptr);
        if(useBackendFence) {
            native_dpu::SurfaceKey keys[native_dpu::kMaxLayers]={};
            unsigned keyCount=0;
            for(unsigned i=0;i<count && keyCount<native_dpu::kMaxLayers;++i) {
                const int s=slots[i];
                if(s<0 || unsigned(s)>=maxSlots)continue;
                const DirectSlot &ds=pool[s];
                keys[keyCount++]={ds.physical,ds.midPhysical,ds.lastPhysical,ds.iova,
                    ds.pages?ds.pages:(ds.memory?uint32_t((ds.memory->getLength()+4095)/4096):0u),
                    ds.mapGen?ds.mapGen:ds.used,ds.anchorPhysical};
            }
            if(keyCount==0u){*outE1={};return finishReady();}
            uint32_t bStatus=0;
            known=dpuOps->querySurfaceFences(dpuOps->context,keys,keyCount,&submitted,&retired,&bStatus);
            if(b.gen!=__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE)) {
                reslotSince(request,mach_absolute_time());
                if(fenceTimer)fenceTimer->setTimeoutUS(500);
                return false;
            }
            detail[0]=retired;detail[1]=submitted;detail[2]=bStatus;
            if(!known && bStatus==native_dpu::kFenceLockContended) {
                detail[2]=1;
            } else if(!known && (bStatus==native_dpu::kFenceUnavailable ||
                                 bStatus==native_dpu::kFenceInvalidKey ||
                                 bStatus==native_dpu::kFenceNoProof)) {
                reslotSince(request,fenceSince?fenceSince:mach_absolute_time());
            }
        } else if(useE1Query) {
            bool allKnown=true;
            bool haveEpoch=false;
            uint32_t firstEpoch=0;
            bool epochMismatch=false;
            uint32_t maxGlobalSub=0,minGlobalRet=0;
            bool haveGlobal=false;
            for(unsigned i=0;i<count;++i) {
                const int s=slots[i];
                if(s<0 || unsigned(s)>=maxSlots)continue;
                const DirectSlot &ds=pool[s];
                NativeAdrenoSurfaceFenceInfo sfi={};
                if(!native_adreno_surface_fence(ds.physical,ds.midPhysical,ds.lastPhysical,&sfi)) {
                    combinedSfi.detail_state=sfi.detail_state;
                    allKnown=false;
                    break;
                }
                if(!haveGlobal) {
                    maxGlobalSub=sfi.global_submitted;
                    minGlobalRet=sfi.global_retired;
                    combinedSfi.ring_done[0]=sfi.ring_done[0];
                    combinedSfi.ring_done[1]=sfi.ring_done[1];
                    combinedSfi.detail_state=sfi.detail_state;
                    haveGlobal=true;
                } else {
                    if(int32_t(sfi.global_submitted-maxGlobalSub)>0)maxGlobalSub=sfi.global_submitted;
                    if(int32_t(sfi.global_retired-minGlobalRet)<0)minGlobalRet=sfi.global_retired;
                    if(int32_t(sfi.ring_done[0]-combinedSfi.ring_done[0])<0)combinedSfi.ring_done[0]=sfi.ring_done[0];
                    if(int32_t(sfi.ring_done[1]-combinedSfi.ring_done[1])<0)combinedSfi.ring_done[1]=sfi.ring_done[1];
                }
                if(!haveEpoch){firstEpoch=sfi.recovery_epoch;haveEpoch=true;}
                else if(sfi.recovery_epoch!=firstEpoch)epochMismatch=true;
                for(unsigned r=0;r<2;++r) {
                    if(sfi.surf_target[r] && (!combinedSfi.surf_target[r] || int32_t(sfi.surf_target[r]-combinedSfi.surf_target[r])>0))
                        combinedSfi.surf_target[r]=sfi.surf_target[r];
                }
                combinedSfi.flags|=sfi.flags;
            }
            if(allKnown && haveGlobal) {
                known=true;
                combinedSfi.global_submitted=maxGlobalSub;
                combinedSfi.global_retired=minGlobalRet;
                combinedSfi.recovery_epoch=firstEpoch;
                if(epochMismatch)combinedSfi.flags|=1u;
                submitted=combinedSfi.global_submitted;retired=combinedSfi.global_retired;
                detail[0]=combinedSfi.ring_done[0];detail[1]=combinedSfi.ring_done[1];detail[2]=combinedSfi.detail_state;
            } else if(!allKnown && combinedSfi.detail_state==1 && fenceCaptured && gopSurfaceFence && e1HaveSurf &&
                      !(e1Flags&((1u<<0)|(1u<<4))) && &native_adreno_ring_done_lockfree!=nullptr) {
                uint32_t lfDone[2]={0,0},lfEpoch=0;
                if(native_adreno_ring_done_lockfree(lfDone,&lfEpoch) && lfEpoch==e1SurfEpoch) {
                    combinedSfi.ring_done[0]=lfDone[0];combinedSfi.ring_done[1]=lfDone[1];
                    combinedSfi.recovery_epoch=lfEpoch;
                    detail[0]=lfDone[0];detail[1]=lfDone[1];detail[2]=2;
                    known=true;
                    lockFreeOnly=true;
                }
            }
        } else if(&native_adreno_both_rings_fences && native_adreno_both_rings_fences(&r0Sub,&r0Hw,&r1Sub,&r1Hw)) {
            known=true;bothRings=true;submitted=r0Sub;
            if(r1Sub && (!submitted || int32_t(r1Sub-submitted)>0))submitted=r1Sub;
            detail[0]=r0Hw;detail[1]=r1Hw;detail[2]=2;
        } else {
            known=&native_adreno_fences_detail?native_adreno_fences_detail(&submitted,&retired,detail):
                (&native_adreno_fences && native_adreno_fences(&submitted,&retired));
        }
        if(known && fenceCaptured && fenceCapturedBothRings!=bothRings) {
            fenceCaptured=false;fenceTarget=0;fenceTarget1=0;
        }
        if(known && !fenceCaptured) {
            fenceCapturedBothRings=bothRings;
            if(bothRings){fenceTarget=r0Sub;fenceTarget1=r1Sub;fenceCaptured=true;}
            else {fenceTarget=submitted;fenceTarget1=0;fenceCaptured=true;}
            if(useE1Query) {
                e1StartUs=nowUs();
                e1SurfTarget[0]=combinedSfi.surf_target[0];e1SurfTarget[1]=combinedSfi.surf_target[1];
                e1SurfEpoch=combinedSfi.recovery_epoch;
                e1Flags=(uint16_t)(combinedSfi.flags&0xFu);
                e1HaveSurf=true;
                native_legacy_e1_stats[1]=native_legacy_e1_stats[1]+1;
                if(combinedSfi.flags&1u)native_legacy_e1_stats[5]=native_legacy_e1_stats[5]+1;
                else {
                    if(combinedSfi.flags&2u)native_legacy_e1_stats[2]=native_legacy_e1_stats[2]+1;
                    if(combinedSfi.flags&4u)native_legacy_e1_stats[3]=native_legacy_e1_stats[3]+1;
                    if(!(combinedSfi.flags&6u))native_legacy_e1_stats[4]=native_legacy_e1_stats[4]+1;
                }
            }
        }
        bool globalDone=false;
        if(bothRings) {
            const bool r0Done=!fenceTarget || int32_t(r0Hw-fenceTarget)>=0;
            const bool r1Done=!fenceTarget1 || int32_t(r1Hw-fenceTarget1)>=0;
            globalDone=known && fenceCaptured && r0Done && r1Done;
            retired=globalDone?submitted:(r0Done?r1Hw:r0Hw);
        } else {
            globalDone=!lockFreeOnly && known && fenceCaptured && int32_t(retired-fenceTarget)>=0;
        }
        bool surfDone=globalDone;
        if(useE1Query && known && e1HaveSurf) {
            if(combinedSfi.recovery_epoch!=e1SurfEpoch) {
                e1Flags|=(1u<<4);
                surfDone=globalDone;
            } else if(e1Flags&1u) {
                surfDone=globalDone;
            } else {
                const bool r0=(e1SurfTarget[0]==0) || (int32_t(combinedSfi.ring_done[0]-e1SurfTarget[0])>=0);
                const bool r1=(e1SurfTarget[1]==0) || (int32_t(combinedSfi.ring_done[1]-e1SurfTarget[1])>=0);
                surfDone=r0 && r1;
            }
            const uint64_t now=nowUs();
            if(surfDone && !e1SurfReadyUs)e1SurfReadyUs=now;
            if(globalDone && !e1GlobalReadyUs)e1GlobalReadyUs=now;
        }
        const bool ready=(gopSurfaceFence && e1HaveSurf)?surfDone:globalDone;
        if(ready) {
            disarmFenceWatch();
            if(fenceTimer)fenceTimer->cancelTimeout();
            traceGpuComplete=true;
            gpuTraceEvent(GpuTraceDisplayFence,0,traceId(request),1,fenceTarget,submitted,retired,0,detail[0],detail[1],detail[2]);
            if(fenceSince)note(3,-1,request);
            lastFenceWaitUs=0;
            if(fenceSince) {
                uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time()-fenceSince,&ns);
                const uint32_t us=uint32_t(ns/1000);
                lastFenceWaitUs=us;
                native_legacy_direct[10]=native_legacy_direct[10]+us;
                if(us>native_legacy_direct[11])native_legacy_direct[11]=us;
                if(us>=8000)native_legacy_direct[13]=native_legacy_direct[13]+1;
            }
            if(e1HaveSurf) {
                uint16_t f=e1Flags;
                if(gopSurfaceFence)f|=(1u<<6);
                if(gopSurfaceFence && !globalDone){f|=(1u<<5);native_legacy_e1_stats[9]=native_legacy_e1_stats[9]+1;}
                outE1->valid=true;outE1->globalTarget=fenceTarget;
                outE1->surfTarget[0]=e1SurfTarget[0];outE1->surfTarget[1]=e1SurfTarget[1];
                outE1->startUs=e1StartUs;outE1->surfReadyUs=e1SurfReadyUs;outE1->globalReadyUs=e1GlobalReadyUs;
                outE1->flags=f;outE1->fenceWaitUs=lastFenceWaitUs;
            } else {
                *outE1={};outE1->fenceWaitUs=lastFenceWaitUs;
            }
            return finishReady();
        }
        if(!fenceSince){fenceSince=mach_absolute_time();__atomic_store_n(&native_legacy_last_display_wait,fenceSince,__ATOMIC_RELAXED);native_legacy_direct[9]=native_legacy_direct[9]+1;stat(6);note(2,-1,request);if(&sheng_gpu_note_display_wait)sheng_gpu_note_display_wait();}
        uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time()-fenceSince,&ns);
        if(ns>=250000000ull && !fenceSlow) {
            gpuTraceEvent(GpuTraceDisplayFence,0,traceId(request),2,fenceTarget,submitted,retired,ns,detail[0],detail[1],detail[2]);
            native_legacy_direct[12]=native_legacy_direct[12]+1;
            fenceSlow=true;
        }
        gpuTraceEvent(GpuTraceDisplayFence,0,traceId(request),known?3:4,fenceTarget,submitted,retired,ns,detail[0],detail[1],detail[2]);
        const bool useIrq=gopFenceIrq && known && fenceCaptured && fenceWakeSource && fenceTimer && &native_adreno_arm_display_watch;
        if(useIrq) {
            const bool useSurf=gopSurfaceFence && e1HaveSurf && !(e1Flags&((1u<<0)|(1u<<4)));
            fenceWatchArmed=true;
            native_adreno_arm_display_watch(e1SurfTarget[0],e1SurfTarget[1],fenceTarget,useSurf);
            fenceTimer->setTimeoutUS(12000);
        } else if(fenceTimer) {
            fenceTimer->setTimeoutUS(200);
        }
        return false;
    }
    // A provider's failed query is not completion. Poll without blocking the display work loop;
    // a slow GPU leaves the previous frame on screen until completion or family cancellation.
    const IOMemoryDescriptor *fenceMemory=nullptr;
    uint64_t fencePhysical=0,fenceMidPhysical=0,fenceLastPhysical=0,fenceMapGen=0,fenceBackendGen=0;
    bool fenceUbwcActive=false,fenceUsedBackend=false,fenceCapturedBothRings=false;
    bool traceGpuComplete=false;
    // R12-B4: Prepare cpuSource and derive page-aligned first, page[count/2], and page[count-1]
    // physical addresses using the exact same convention as directSlot().
    static bool resolveCpuSourceSignature(IOMemoryDescriptor *mem,uint64_t *firstOut,uint64_t *midOut,
                                          uint64_t *lastOut,uint32_t *pagesOut) {
        if(!mem)return false;
        const IOByteCount bytes=mem->getLength();
        if(!bytes || (bytes-1)/4096>=UINT32_MAX || mem->prepare()!=kIOReturnSuccess)return false;
        // This signature needs no direct-mapping scratch space. Walk segments
        // once and sample the same three 4 KiB leaves as directSlot().
        const uint32_t pages=uint32_t((bytes-1)/4096)+1u;
        const uint64_t offsets[]={0,uint64_t(pages/2)*4096,uint64_t(pages-1)*4096};
        uint64_t samples[3]={};
        unsigned sample=0;
        bool ok=true;
        for(IOByteCount offset=0;offset<bytes;) {
            IOByteCount length=0;
            const uint64_t pa=mem->getPhysicalSegment(offset,&length,kIOMemoryMapperNone);
            if(length>bytes-offset)length=bytes-offset;
            if(!pa || (pa&4095) || !length || pa>UINT64_MAX-(length-1) ||
               (length<bytes-offset && (length&4095))) {ok=false;break;}
            while(sample<3 && offsets[sample]<offset+length) {
                samples[sample]=pa+(offsets[sample]-offset);
                ++sample;
            }
            offset+=length;
        }
        mem->complete();
        if(!ok || sample!=3)return false;
        *firstOut=samples[0];*midOut=samples[1];*lastOut=samples[2];*pagesOut=pages;
        return true;
    }
    bool gpuWrote(const OriginalLegacySwapRequest *request,const DirectSlot *slot=nullptr,E1Snapshot *outE1=nullptr,
                  IOMemoryDescriptor *cpuSource=nullptr) {
        traceGpuComplete=false;
        if(!outE1)outE1=&pendingE1;
        uint32_t submitted=0,retired=0,detail[3]={0,0,4};
        uint64_t srcPhys=0,srcMid=0,srcLast=0;
        uint32_t srcPages=0;
        const bool fencingCpuSource=(cpuSource!=nullptr);
        // Resolve descriptor physical signature strictly outside any backend generation pin (R5-M7).
        const bool cpuSigValid=fencingCpuSource && resolveCpuSourceSignature(cpuSource,&srcPhys,&srcMid,&srcLast,&srcPages);
        const ActiveDpuBackend b=loadActiveDpuBackend();
        const bool slotMatchesCpu=fencingCpuSource && cpuSigValid && slot!=nullptr &&
                                  slot->compMemory==nullptr && slot->memory==cpuSource && slot->physical==srcPhys;
        const bool backendFenceContended=b.contended && (backendActive || fencingCpuSource);
        // A producer-only table has no hardware activation. Copy-mode queries
        // (including failed-start copy fallback with !backendActive && !backendStartDeferred)
        // also query without DPU activation per NativeDpuBackend.h.
        const bool effectiveCopyFallback=fencingCpuSource && !backendActive && !backendStartDeferred &&
                                         (!directOn || !ml || !__atomic_load_n(&ml->active,__ATOMIC_ACQUIRE));
        const bool providerEligible=(b.ops && !b.ops->start) || (backendActive && b.gen==backendStartedGen) ||
                                    effectiveCopyFallback;
        const NativeDpuBackendOps *dpuOps=providerEligible?b.ops:nullptr;
        const bool hasBackendProvider=(dpuOps && dpuOps->querySurfaceFences);
        const bool useBackendFence=hasBackendProvider && (fencingCpuSource ? cpuSigValid : (slot!=nullptr));
        const IOMemoryDescriptor *curMem=fencingCpuSource?cpuSource:
            (slot?(slot->compMemory?slot->compMemory:slot->memory):nullptr);
        const uint64_t curPhys=fencingCpuSource?srcPhys:(slot?slot->physical:0);
        const uint64_t curMid=fencingCpuSource?srcMid:(slot?slot->midPhysical:0);
        const uint64_t curLast=fencingCpuSource?srcLast:(slot?slot->lastPhysical:0);
        const uint64_t curMapGen=fencingCpuSource?(slotMatchesCpu?slot->mapGen:0):(slot?slot->mapGen:0);
        const bool curUbwc=fencingCpuSource?false:(slot?slot->ubwc.active:false);
        // Even the decision that no producer exists belongs to this generation.
        const uint64_t curGen=b.gen;
        const uint64_t curReqGen=validatedGenOf(request);
        const bool backingChanged=(fenceFor!=request) || (fenceForGen!=curReqGen) || (fenceMemory!=curMem) ||
                                  (fencePhysical!=curPhys) || (fenceMidPhysical!=curMid) ||
                                  (fenceLastPhysical!=curLast) || (fenceMapGen!=curMapGen) ||
                                  (fenceUbwcActive!=curUbwc) ||
                                  (!backendFenceContended && ((fenceUsedBackend!=useBackendFence) || (fenceBackendGen!=curGen)));
        if(backingChanged) {
            disarmFenceWatch();
            fenceFor=request;fenceForGen=curReqGen;
            fenceMemory=curMem;fencePhysical=curPhys;fenceMidPhysical=curMid;fenceLastPhysical=curLast;
            fenceMapGen=curMapGen;fenceUbwcActive=curUbwc;
            if(!backendFenceContended){fenceUsedBackend=useBackendFence;fenceBackendGen=curGen;}
            fenceTarget=0;fenceTarget1=0;fenceSince=0;fenceCaptured=false;fenceCapturedBothRings=false;fenceSlow=false;
            e1HaveSurf=false;e1SurfTarget[0]=e1SurfTarget[1]=0;e1SurfEpoch=0;
            e1StartUs=e1SurfReadyUs=e1GlobalReadyUs=0;e1Flags=0;
        }
        if(backendFenceContended) {
            if(!fenceSince)fenceSince=mach_absolute_time();
            reslotSince(request,fenceSince);
            if(fenceTimer)fenceTimer->setTimeoutUS(500);
            return false;
        }
        // A previously registered provider can be temporarily unavailable.
        // Only a system with no producer interface may skip synchronization.
        const bool useE1Query=!useBackendFence && &native_adreno_surface_fence &&
                              (fencingCpuSource ? cpuSigValid : (slot!=nullptr));
        const bool hasGlobal=&native_adreno_both_rings_fences || &native_adreno_fences_detail || &native_adreno_fences;
        const bool needsFence=__atomic_load_n(&gBackendFenceRequired,__ATOMIC_ACQUIRE) ||
                              hasBackendProvider || &native_adreno_surface_fence;
        if(!useBackendFence && !useE1Query && !hasGlobal && needsFence && (fencingCpuSource || slot)) {
            if(!fenceSince)fenceSince=mach_absolute_time();
            reslotSince(request,fenceSince);
            if(fenceTimer)fenceTimer->setTimeoutUS(500);
            return false;
        }
        // Preserve the CPU-only backend when no GPU fence interface is linked.
        if(!useBackendFence && !needsFence && !hasGlobal) {
            fenceFor=nullptr;fenceForGen=0;
            *outE1={};
            gpuTraceEvent(GpuTraceDisplayFence,0,traceId(request),0,0,0,0,0,0,0,4);return true;
        }
        NativeAdrenoSurfaceFenceInfo sfi={};
        bool known=false;
        bool lockFreeOnly=false;
        bool bothRings=false;
        uint32_t r0Sub=0,r0Hw=0,r1Sub=0,r1Hw=0;
        if(useBackendFence) {
            native_dpu::SurfaceKey key;
            if(fencingCpuSource) {
                key={curPhys,curMid,curLast,slotMatchesCpu?slot->iova:0u,srcPages,slotMatchesCpu?slot->mapGen:0ull};
            } else {
                const uint32_t keyPages=slot->pages?slot->pages:(curMem?uint32_t((curMem->getLength()+4095)/4096):0u);
                key={slot->physical,slot->midPhysical,slot->lastPhysical,slot->iova,
                     keyPages,slot->mapGen?slot->mapGen:slot->used,slot->anchorPhysical};
            }
            uint32_t bStatus=0;
            known=dpuOps->querySurfaceFences(dpuOps->context,&key,1u,&submitted,&retired,&bStatus);
            if(b.gen!=__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE)) {
                reslotSince(request,mach_absolute_time());
                if(fenceTimer)fenceTimer->setTimeoutUS(500);
                return false;
            }
            detail[0]=retired;detail[1]=submitted;detail[2]=bStatus;
            if(!known && bStatus==native_dpu::kFenceLockContended) {
                detail[2]=1;
            } else if(!known && (bStatus==native_dpu::kFenceUnavailable || bStatus==native_dpu::kFenceInvalidKey || bStatus==native_dpu::kFenceNoProof)) {
                reslotSince(request,fenceSince?fenceSince:mach_absolute_time());
            }
        } else if(useE1Query) {
            known=native_adreno_surface_fence(curPhys,curMid,curLast,&sfi);
            submitted=sfi.global_submitted;retired=sfi.global_retired;
            detail[0]=sfi.ring_done[0];detail[1]=sfi.ring_done[1];detail[2]=sfi.detail_state;
            if(!known && sfi.detail_state==1 && fenceCaptured && gopSurfaceFence && e1HaveSurf &&
               !(e1Flags&((1u<<0)|(1u<<4))) && &native_adreno_ring_done_lockfree!=nullptr) {
                uint32_t lfDone[2]={0,0},lfEpoch=0;
                if(native_adreno_ring_done_lockfree(lfDone,&lfEpoch) && lfEpoch==e1SurfEpoch) {
                    sfi.ring_done[0]=lfDone[0];sfi.ring_done[1]=lfDone[1];
                    sfi.recovery_epoch=lfEpoch;
                    detail[0]=lfDone[0];detail[1]=lfDone[1];detail[2]=2;
                    known=true;
                    lockFreeOnly=true;
                }
            }
        } else if(&native_adreno_both_rings_fences && native_adreno_both_rings_fences(&r0Sub,&r0Hw,&r1Sub,&r1Hw)) {
            known=true;
            bothRings=true;
            submitted=r0Sub;
            if(r1Sub && (!submitted || int32_t(r1Sub-submitted)>0))submitted=r1Sub;
            detail[0]=r0Hw;detail[1]=r1Hw;detail[2]=2;
        } else {
            known=&native_adreno_fences_detail?native_adreno_fences_detail(&submitted,&retired,detail):
                (&native_adreno_fences && native_adreno_fences(&submitted,&retired));
        }
        if(known && fenceCaptured && fenceCapturedBothRings!=bothRings) {
            fenceCaptured=false;fenceTarget=0;fenceTarget1=0;
        }
        if(known && !fenceCaptured) {
            fenceCapturedBothRings=bothRings;
            if(bothRings) {
                fenceTarget=r0Sub;fenceTarget1=r1Sub;fenceCaptured=true;
            } else {
                fenceTarget=submitted;fenceTarget1=0;fenceCaptured=true;
            }
            if(useE1Query) {
                e1StartUs=nowUs();
                e1SurfTarget[0]=sfi.surf_target[0];e1SurfTarget[1]=sfi.surf_target[1];
                e1SurfEpoch=sfi.recovery_epoch;
                e1Flags=(uint16_t)(sfi.flags&0xFu);
                e1HaveSurf=true;
                native_legacy_e1_stats[1]=native_legacy_e1_stats[1]+1;
                if(sfi.flags&1u)native_legacy_e1_stats[5]=native_legacy_e1_stats[5]+1;
                else {
                    if(sfi.flags&2u)native_legacy_e1_stats[2]=native_legacy_e1_stats[2]+1;
                    if(sfi.flags&4u)native_legacy_e1_stats[3]=native_legacy_e1_stats[3]+1;
                    if(!(sfi.flags&6u))native_legacy_e1_stats[4]=native_legacy_e1_stats[4]+1;
                }
            }
        }
        bool globalDone=false;
        if(bothRings) {
            const bool r0Done=!fenceTarget || int32_t(r0Hw-fenceTarget)>=0;
            const bool r1Done=!fenceTarget1 || int32_t(r1Hw-fenceTarget1)>=0;
            globalDone=known && fenceCaptured && r0Done && r1Done;
            retired=globalDone?submitted:(r0Done?r1Hw:r0Hw);
        } else {
            globalDone=!lockFreeOnly && known && fenceCaptured && int32_t(retired-fenceTarget)>=0;
        }
        bool surfDone=globalDone;
        if(useE1Query && known && e1HaveSurf) {
            if(sfi.recovery_epoch!=e1SurfEpoch) {
                e1Flags|=(1u<<4); /* recovery epoch changed -> conservative global fallback */
                surfDone=globalDone;
            } else if(e1Flags&1u) {
                surfDone=globalDone;
            } else {
                const bool r0=(e1SurfTarget[0]==0) || (int32_t(sfi.ring_done[0]-e1SurfTarget[0])>=0);
                const bool r1=(e1SurfTarget[1]==0) || (int32_t(sfi.ring_done[1]-e1SurfTarget[1])>=0);
                surfDone=r0 && r1;
            }
            const uint64_t now=nowUs();
            if(surfDone && !e1SurfReadyUs)e1SurfReadyUs=now;
            if(globalDone && !e1GlobalReadyUs)e1GlobalReadyUs=now;
        }
        const bool ready=(gopSurfaceFence && e1HaveSurf)?surfDone:globalDone;
        if(ready) {
            disarmFenceWatch();
            if(fenceTimer)fenceTimer->cancelTimeout();
            traceGpuComplete=true;
            gpuTraceEvent(GpuTraceDisplayFence,0,traceId(request),1,fenceTarget,submitted,retired,0,detail[0],detail[1],detail[2]);
            if(fenceSince)note(3,-1,request);
            lastFenceWaitUs=0;
            if(fenceSince) {
                uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time()-fenceSince,&ns);
                const uint32_t us=uint32_t(ns/1000);
                lastFenceWaitUs=us;
                native_legacy_direct[10]=native_legacy_direct[10]+us;
                if(us>native_legacy_direct[11])native_legacy_direct[11]=us;
                if(us>=8000)native_legacy_direct[13]=native_legacy_direct[13]+1;
            }
            if(e1HaveSurf) {
                uint16_t f=e1Flags;
                if(gopSurfaceFence)f|=(1u<<6);
                if(gopSurfaceFence && !globalDone) {
                    f|=(1u<<5);
                    native_legacy_e1_stats[9]=native_legacy_e1_stats[9]+1;
                }
                const uint64_t surfWait=(e1SurfReadyUs>=e1StartUs)?(e1SurfReadyUs-e1StartUs):0;
                native_legacy_e1_stats[10]=native_legacy_e1_stats[10]+surfWait;
                if(e1GlobalReadyUs) {
                    const uint64_t globWait=(e1GlobalReadyUs>=e1StartUs)?(e1GlobalReadyUs-e1StartUs):0;
                    native_legacy_e1_stats[11]=native_legacy_e1_stats[11]+globWait;
                    if(globWait>surfWait) {
                        const uint64_t diff=globWait-surfWait;
                        native_legacy_e1_stats[6]=native_legacy_e1_stats[6]+1;
                        native_legacy_e1_stats[7]=native_legacy_e1_stats[7]+diff;
                        if(diff>native_legacy_e1_stats[8])native_legacy_e1_stats[8]=diff;
                    }
                }
                outE1->valid=true;
                outE1->globalTarget=fenceTarget;
                outE1->surfTarget[0]=e1SurfTarget[0];
                outE1->surfTarget[1]=e1SurfTarget[1];
                outE1->startUs=e1StartUs;
                outE1->surfReadyUs=e1SurfReadyUs;
                outE1->globalReadyUs=e1GlobalReadyUs;
                outE1->flags=f;
                outE1->fenceWaitUs=lastFenceWaitUs;
            } else {
                *outE1={};
                outE1->fenceWaitUs=lastFenceWaitUs;
            }
            fenceFor=nullptr;fenceForGen=0;return true;
        }
        if(!fenceSince) {fenceSince=mach_absolute_time();__atomic_store_n(&native_legacy_last_display_wait,fenceSince,__ATOMIC_RELAXED);native_legacy_direct[9]=native_legacy_direct[9]+1;stat(6);note(2,-1,request);if(&sheng_gpu_note_display_wait)sheng_gpu_note_display_wait();}
        uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time()-fenceSince,&ns);
        if(ns>=250000000ull && !fenceSlow) {
            gpuTraceEvent(GpuTraceDisplayFence,0,traceId(request),2,fenceTarget,submitted,retired,ns,detail[0],detail[1],detail[2]);
            native_legacy_direct[12]=native_legacy_direct[12]+1;
            fenceSlow=true;
        }
        gpuTraceEvent(GpuTraceDisplayFence,0,traceId(request),known?3:4,fenceTarget,submitted,retired,ns,detail[0],detail[1],detail[2]);
        const bool useIrq=gopFenceIrq && known && fenceCaptured && fenceWakeSource && fenceTimer && &native_adreno_arm_display_watch;
        if(useIrq) {
            const bool useSurf=gopSurfaceFence && e1HaveSurf && !(e1Flags&((1u<<0)|(1u<<4)));
            fenceWatchArmed=true;
            native_adreno_arm_display_watch(e1SurfTarget[0],e1SurfTarget[1],fenceTarget,useSurf);
            fenceTimer->setTimeoutUS(12000);
        } else if(fenceTimer) {
            fenceTimer->setTimeoutUS(200);
        }
        return false;
    }
    static void fenceFired(OSObject *owner,IOTimerEventSource *) {static_cast<NativeLegacyDisplay *>(owner)->fenceTick(false);}
    void fenceTick(bool fromIrq=false) {
        if(sleepReplaceActive)return;
        // Require an active fence wait (fenceFor) or a staged-fence request; a stale wake after a GPU copy offer or
        // deferred backend flip must never release queue ownership.
        if(!fenceFor && !(stagedRequest && !stagedReady))return;
        if(expireParkedReslot())return;
        if(fromIrq) {
            if(fenceTimer)fenceTimer->cancelTimeout();
            fenceWatchArmed=false;
            if(fenceFor)native_legacy_e1_stats[12]=native_legacy_e1_stats[12]+1;
        } else if(fenceWatchArmed) {
            fenceWatchArmed=false;
            if(&native_adreno_disarm_display_watch)native_adreno_disarm_display_watch();
            if(fenceFor)native_legacy_e1_stats[13]=native_legacy_e1_stats[13]+1;
        }
        if(stagedRequest && !stagedReady) {
            advanceStagedFence();
            return;
        }
        if(backendFlipDeferred && !backendFlipBoot && backendFlipRequest && backendFlipSlot>=0) {
            retryDeferredBackendFlip();
            return;
        }
        if(!latchRequest && !stagedRequest && !backendFlipDeferred && !backendBootConfirmPending &&
           !gpuRequest && !snapshotPin.hasDeferredRetire()) {
            // Preemption drops the producer snapshot. A still-queued request
            // keeps its original rejection time when it returns to the head.
            const OriginalLegacySwapRequest *head=pendingSwapRequest();
            if(fenceFor && fenceFor!=head) {
                if(ml)mlReleaseReservations();
                const OriginalLegacySwapRequest *oldReq=fenceFor;
                releaseFenceForRequest(oldReq);
                if(!mlIsQueuedSwap(oldReq))removeValidated(oldReq);
            }
            transferred=false;
            if(canTimerKickNow())kickSwapQueue();
            else parkPendingKickIfWork();
        }
    }
    // Non-blocking MMIO readiness check for timer-driven retries and latch confirmation polling. Never blocks the work
    // loop and never clears standby wantOff. Separate from logical blank intent (gPanelBlanked / native_legacy_panel_off)
    // so a normally validated blank swap can complete its deferred boot retry before standby is requested.
    bool displayMmioReady() {
        if(!isBlankIntentAuthorized())return false;
        if(&sheng_system_sleeping && __atomic_load_n(&sheng_system_sleeping,__ATOMIC_ACQUIRE)!=0u) {
            displayAwakeConfirmed=false;
            return false;
        }
        if(&sheng_display_standby_clocks_gated && sheng_display_standby_clocks_gated()) {
            displayAwakeConfirmed=false;
            return false;
        }
        {
            BackendGuard guard(gBlankIntentLock);
            // During standby debounce Sheng can still report accessible MMIO.
            // Only an authorized wake may reopen the physical exclusion.
            if(gPhysicalStandbyOff || gStandbyEntryPending || gBlankIntentStandbyOff) {
                displayAwakeConfirmed=false;
                return false;
            }
        }
        if(&sheng_display_standby_mmio_ready) {
            displayAwakeConfirmed=sheng_display_standby_mmio_ready();
            return displayAwakeConfirmed;
        }
        return !panelPowerOff && !standbyRequested && displayAwakeConfirmed;
    }
    enum class WakeStatus : uint8_t { Ready, Deferred, Failed };
    WakeStatus waitDisplayAwake() {
        if(bootCallerResuming) {
            bootCallerResuming=false;
            return displayMmioReady()?WakeStatus::Ready:WakeStatus::Failed;
        }
        if(!&sheng_display_standby_wait_awake) {
            if(panelPowerOff)return WakeStatus::Failed;
            if(systemSleepingNow())return WakeStatus::Failed;
            if(&sheng_display_standby_mmio_ready && !&sheng_display_standby_notify) {
                const bool ready=displayMmioReady();
                if(ready)standbyRequested=false;
                return ready?WakeStatus::Ready:WakeStatus::Failed;
            }
            if(&sheng_display_standby_notify) {
                ensurePmCalloutsAllocated();
                IOLock *lock=standbyNotifyLock();
                if(!lock)return WakeStatus::Failed;
                IOLockLock(lock);
                bool authorized=false,needWake=false,stillSleeping=false;
                {
                    BackendGuard guard(gBlankIntentLock);
                    if(ownsBlankIntentLocked()) {
                        authorized=true;
                        stillSleeping=systemSleepingNow();
                        if(!stillSleeping) {
                            needWake=gPhysicalStandbyOff || gStandbyEntryPending || gBlankIntentStandbyOff ||
                                __atomic_load_n(&notifyOnlyWakePending,__ATOMIC_ACQUIRE);
                            if(needWake) {
                                gStandbyEntryPending=false;
                                gBlankIntentStandbyOff=false;
                                __atomic_add_fetch(&gAwakeStandbyEpoch,1ull,__ATOMIC_ACQ_REL);
                                __atomic_add_fetch(&gBlankIntentEpoch,1ull,__ATOMIC_ACQ_REL);
                                BackendGuard lguard(lifecycleLock);
                                if(pmOffPendingAcks) {
                                    promotePmAcksLocked(pmOffPendingAcks,pmOffFromRegistry);
                                }
                            }
                        }
                    }
                }
                bool wokeOk=false;
                if(authorized && !stillSleeping) {
                    if(needWake)notifyWakeLocked();
                    wokeOk=displayMmioReady() || (!&sheng_display_standby_mmio_ready &&
                        (!&sheng_display_standby_clocks_gated || !sheng_display_standby_clocks_gated()) &&
                        isBlankIntentAuthorized() && !systemSleepingNow() &&
                        !__atomic_load_n(&notifyOnlyWakePending,__ATOMIC_ACQUIRE));
                }
                IOLockUnlock(lock);
                scheduleOrFlushReadyPmAcks(false);
                if(!wokeOk){displayAwakeConfirmed=false;return WakeStatus::Failed;}
                displayAwakeConfirmed=true;
                standbyRequested=false;
                return WakeStatus::Ready;
            }
            if(!isBlankIntentAuthorized())return WakeStatus::Failed;
            if(&sheng_display_standby_clocks_gated && sheng_display_standby_clocks_gated()) {
                displayAwakeConfirmed=false;
                return WakeStatus::Failed;
            }
            displayAwakeConfirmed=true;
            standbyRequested=false;
            return WakeStatus::Ready;
        }
        // Fast path: already confirmed awake, authorized, not sleeping, no standby flags,
        // and non-blocking MMIO readiness (when linked) confirms clocks are ready.
        if(!panelPowerOff && !standbyRequested && displayAwakeConfirmed && !systemSleepingNow() &&
           (!&sheng_display_standby_clocks_gated || !sheng_display_standby_clocks_gated()) &&
           (!&sheng_display_standby_mmio_ready || sheng_display_standby_mmio_ready())) {
            bool readyNow=false;
            {
                BackendGuard guard(gBlankIntentLock);
                readyNow=ownsBlankIntentLocked() && !gStandbyEntryPending && !gBlankIntentStandbyOff && !gPhysicalStandbyOff;
            }
            if(readyNow)return WakeStatus::Ready;
        }
        if(panelPowerOff || systemSleepingNow()) {
            displayAwakeConfirmed=false;
            return WakeStatus::Failed;
        }
        ensurePmCalloutsAllocated();
        uint64_t wakeGen=0ull,wakeBlankEpoch=0ull;
        bool authorized=false;
        {
            BackendGuard guard(gBlankIntentLock);
            if(ownsBlankIntentLocked() && !gStandbyEntryPending && !gBlankIntentStandbyOff && !systemSleepingNow()) {
                authorized=true;
                wakeGen=__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE);
                wakeBlankEpoch=__atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE);
            }
        }
        if(!authorized) {
            displayAwakeConfirmed=false;
            return WakeStatus::Failed;
        }
        if(!canDispatchPmCallbacks()) {
            // B6 + M1: Never invoke the blocking waiter on-gate or while holding
            // a standby barrier; offload off-gate and defer cleanly without failing valid frames.
            displayAwakeConfirmed=false;
            thread_call_t enterWakeCall=nullptr;
            bool admitted=false;
            {
                BackendGuard lguard(lifecycleLock);
                admitted=admitPmWakeWorkerLifeLocked(wakeGen,wakeBlankEpoch,&enterWakeCall);
            }
            enterAdmittedWorker(enterWakeCall);
            if(admitted) {
                armSuspendedConfirmPoll();
                return WakeStatus::Deferred;
            }
            return WakeStatus::Failed;
        }
        bool awake=false;
        if(!runPhysicalWakeOffGate(wakeGen,wakeBlankEpoch,&awake)) {
            displayAwakeConfirmed=false;
            return WakeStatus::Failed;
        }
        bool committed=false;
        {
            BackendGuard guard(gBlankIntentLock);
            const bool genOk=!wakeGen || __atomic_load_n(&startupGen,__ATOMIC_ACQUIRE)==wakeGen;
            const bool epOk=!wakeBlankEpoch || __atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE)==wakeBlankEpoch;
            if(genOk && epOk && ownsBlankIntentLocked() && !panelPowerOff &&
               !gStandbyEntryPending && !gBlankIntentStandbyOff && !systemSleepingNow()) {
                if(awake) {
                    gPhysicalStandbyOff=false;
                    __atomic_store_n(&notifyOnlyWakePending,false,__ATOMIC_RELEASE);
                    committed=true;
                }
            }
        }
        displayAwakeConfirmed=committed;
        if(displayAwakeConfirmed)standbyRequested=false;
        return displayAwakeConfirmed?WakeStatus::Ready:WakeStatus::Failed;
    }
    void flipStagedNow() {
        if(!stagedRequest || stagedSlot<0)return;
        if(stagedRequest!=pendingSwapRequest()) {
            untake(stagedRequest);
            clearStaged();
            transferred=false;
            kickSwapQueue();
            return;
        }
        if(requestHasConfirmedPendingRetire(stagedRequest)) {
            const OriginalLegacySwapRequest *req=stagedRequest;
            releaseFenceForRequest(req);
            clearStaged();
            retryConfirmedRetirement(req);
            return;
        }
        if(requestHasTerminalFailure(stagedRequest)) {
            const OriginalLegacySwapRequest *req=stagedRequest;
            releaseFenceForRequest(req);
            clearStaged();
            failUnshownSwap(req,canTimerKickNow());
            return;
        }
        if(sleepReplaceActive || postWakeReplaceRequired) {
            transferred=true;
            pendingQueueKick=true;
            ensureRecoveryTimerArmedLocked();
            return;
        }
        const uint64_t stagedSubmitWakeCycle=(!panelPowerOff && !__atomic_load_n(&gPanelBlanked,__ATOMIC_ACQUIRE))?captureWakeDisplayCycle():0ull;
        const OriginalLegacySwapRequest *request=stagedRequest;
        const int slot=stagedSlot;
        const uint32_t stride=stagedStride;
        const bool wasSleeping=systemSleepingNow();
        const WakeStatus ws=waitDisplayAwake();
        if(ws==WakeStatus::Deferred) {
            transferred=true;
            parkForDeferredWake(request);
            return;
        }
        if(ws!=WakeStatus::Ready) {
            const bool sleepCancel=wasSleeping || systemSleepingNow();
            clearStaged();
            failUnshownSwap(request,false,sleepCancel);
            return;
        }
        // A staged target belongs to the hardware and provider generations
        // in which it was sampled. Keep the mapping pinned during a new wait.
        if((stagedSubmission && stagedSubmission!=__atomic_load_n(&gScanoutSubmission,__ATOMIC_ACQUIRE)) ||
           stagedGeneration!=__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE)) {
            stagedReady=false;
            if(!fenceStaged())return;
        }
        if(ml || (backendStartDeferred && displayMmioReady() &&
           ensureBackendStarted()==BackendStartStatus::Active && (ml || !directSlots[slot].ubwc.active))) {
            // Restart staging against the new pool or companion.
            releaseFenceForRequest(request);
            untake(request);
            clearStaged();
            transferred=false;
            kickSwapQueue();
            return;
        }
        if(phase1) {
            pendingContentHash=stagedContentHash;
            pendingObs5FrameId=stagedObs5FrameId;
            pendingDigestFlags=stagedDigestFlags;
            pendingFlipSubmitUs=nowUs();
            pendingFenceWaitUs=stagedFenceWaitUs;
        }
        pendingE1=stagedE1;
        // Clear staged fields without dropping protection before flip() reserves & submits pendingSlot.
        stagedRequest=nullptr;stagedSlot=-1;stagedStride=0;stagedReady=false;stagedE1={};
        stagedContentHash=0;stagedObs5FrameId=0;stagedFenceWaitUs=0;stagedDigestFlags=0;
        native_legacy_swap_stage(1);
        const FlipOutcome outcome=flip(directSlots[slot].iova,stride,&directSlots[slot],request,BootCaller::None,stagedSubmission,stagedSubmitWakeCycle);
        if(outcome==FlipOutcome::Busy) {
            // Backend busy (earlier commit unlatched): hold this frame and retry from latchTick(); no linear fallback.
            deferBackendFlip(request,slot,stride,stagedSubmitWakeCycle);
            return;
        }
        if(outcome==FlipOutcome::NeedsReslot) {
            publishProtectedScanoutState();
            untake(request);
            transferred=false;
            kickSwapQueue();
            return;
        }
        if(outcome==FlipOutcome::Unsubmitted) {
            // Nothing was programmed (UBWC frame the backend does not scan out): complete it as not shown.
            publishProtectedScanoutState();
            failUnshownSwap(request);
            return;
        }
        noteSlotFlipSubmitted(request,slot,stride);
    }
    bool fenceStaged() {
        refreshFrameBackend();
        if(ml) {
            releaseFenceForRequest(stagedRequest);
            untake(stagedRequest);
            clearStaged();
            if(!latchRequest){transferred=false;kickSwapQueue();}
            return false;
        }
        const uint64_t submission=__atomic_load_n(&gScanoutSubmission,__ATOMIC_ACQUIRE);
        const uint64_t generation=__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE);
        if(stagedSubmission!=submission || stagedGeneration!=generation)releaseFenceForRequest(stagedRequest);
        stagedSubmission=submission;
        stagedGeneration=generation;
        if(!gpuWrote(stagedRequest,&directSlots[stagedSlot],&stagedE1))return false;
        stagedFenceWaitUs=lastFenceWaitUs;
        if(phase1) {
            uint32_t width=0,height=0;getDisplayDimensions(&width,&height);
            bool obs5Valid=false,readErr=false;
            if(!directSlots[stagedSlot].ubwc.active && fenceBackendGen==__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE)) {
                sampleSurfaceDigest(directSlots[stagedSlot].memory,stagedStride,width,height,
                                    &stagedContentHash,&stagedObs5FrameId,&obs5Valid,&readErr);
            }
            stagedDigestFlags=(uint8_t)((readErr?(1u<<4):0u)|(obs5Valid?(1u<<5):0u));
        }
        stagedReady=true;
        return true;
    }
    void advanceStagedFence() {
        if(!stagedRequest || stagedSlot<0 || stagedReady)return;
        if(!pendingSwapRequest() || !isQueuedRequest(stagedRequest)) {
            const OriginalLegacySwapRequest *orphan=stagedRequest;
            clearStaged();
            releaseFenceForRequest(orphan);
            untake(orphan);
            removeValidated(orphan);
            if(sleepParkKey.request==orphan)clearSleepParkDeadline();
            if(!latchRequest && !backendFlipDeferred && !backendBootConfirmPending && !gpuRequest && !snapshotPin.hasDeferredRetire()) {
                transferred=false;
                if(pendingSwapRequest()) {
                    if(canTimerKickNow())kickSwapQueue();
                    else parkPendingKickIfWork();
                } else {
                    clearSleepParkDeadline();
                }
            }
            return;
        }
        if(requestHasTerminalFailure(stagedRequest) || requestHasConfirmedPendingRetire(stagedRequest)) {
            const OriginalLegacySwapRequest *req=stagedRequest;
            releaseFenceForRequest(req);
            untake(req);
            clearStaged();
            if(!latchRequest && !backendFlipDeferred && !backendBootConfirmPending && !gpuRequest && !snapshotPin.hasDeferredRetire()) {
                transferred=false;
                if(canTimerKickNow())kickSwapQueue();
                else parkPendingKickIfWork();
            }
            return;
        }
        if(!fenceStaged()) {
            if(systemSleepingNow()){stampSleepParkDeadline(pendingSwapRequest());ensurePendingConfirmArmed();}
            return;
        }
        if(!latchRequest && !backendFlipDeferred && !backendBootConfirmPending && !snapshotPin.hasDeferredRetire()) {
            if(!postWakeReplaceRequired && !sleepReplaceActive && canTimerKickNow())flipStagedNow();
            else parkPendingKickIfWork();
        }
    }
    void tryStageNext() {
        if(ml || sleepReplaceActive || postWakeReplaceRequired)return;
        if(!gopDirectPipeline || !directOn || !latchRequest || stagedRequest)return;
        if(!logicalPmReady() || !bootMapping || !primary)return;
        const OriginalLegacySwapRequest *next=firstUntaken();
        if(!next || !isValidated(next))return;
        markLegacyObservedQueued(next);
        if(requestHasGpuBypass(next) ||
           requestHasTerminalFailure(next) || requestHasConfirmedPendingRetire(next))return;
        if(presentNotDue(next))return;
        OSObject *surface=nullptr;
        memcpy(&surface,reinterpret_cast<const unsigned char *>(next)+kRequestSurfaces,sizeof(surface));
        if(!surface || !surface->metaCast("IOSurface"))return;
        IOMemoryDescriptor *memory=native_legacy_surface_descriptor(surface);
        uint32_t width=0,height=0;getDisplayDimensions(&width,&height);
        uint32_t srcRect[4]={},dstRect[4]={};
        memcpy(srcRect,reinterpret_cast<const unsigned char *>(next)+kRequestRect0,sizeof(srcRect));
        memcpy(dstRect,reinterpret_cast<const unsigned char *>(next)+kRequestRect1,sizeof(dstRect));
        if(!native_legacy_is_full_rect(srcRect,width,height) ||
           !native_legacy_is_full_rect(dstRect,width,height))return;
        const uint64_t sourceStride=nativeSurfaceStride(surface);
        const uint64_t allocation=native_legacy_surface_allocation(surface);
        const uint32_t format=native_legacy_surface_format(surface),planes=native_legacy_surface_planes(surface);
        if(!memory || !memory->metaCast("IOMemoryDescriptor") ||
           !native_legacy_surface_bounds(width,height,sourceStride,allocation,memory->getLength()) ||
           native_legacy_surface_width(surface)<width || native_legacy_surface_height(surface)<height ||
           !nativeBgra(format,planes))return;
        refreshFrameBackend();
        if(ml)return;
        const int slot=directSlot(surface,memory);
        if(slot<0 || slot==shownSlot || slot==pendingSlot)return;
        noteSurface(surface,memory);
        stagedRequest=next;
        stagedSlot=slot;
        stagedStride=uint32_t(sourceStride);
        stagedReady=false;
        stagedE1={};
        if(!publishProtectedScanoutState()){clearStaged();return;}
        noteScanTaken(next,directSlots[slot].memory);
        advanceStagedFence();
    }
    void armLatchTimer(bool initial) {
        if(!latchTimer)return;
        if(!gopVsyncPll) {
            latchCoarseWake=false;
            armTimerWithUsLocked(latchTimer,500u,false,false);
            return;
        }
        const uint64_t now=mach_absolute_time();
        const native_latch::Config cfg={gopVsyncPll,gopLatch2Stage,vsyncInterval,latchLeadAbs,latchPollAbs};
        const native_latch::Plan plan=native_latch::planArm(cfg,vsyncPllAnchor,now,initial);
        latchCoarseWake=plan.coarseWake;
        switch(plan.mode) {
        case native_latch::Mode::LegacyTimeout500US:
            armTimerWithUsLocked(latchTimer,500u,false,false);
            break;
        case native_latch::Mode::CoarseWakeAt:
            ++latchCoarseSleeps;
            __atomic_store_n(&native_legacy_latch_stats[0],latchCoarseSleeps,__ATOMIC_RELAXED);
            armTimerWakeAtLocked(latchTimer,plan.deadline);
            break;
        case native_latch::Mode::FineWakeAt:
            ++latchFinePolls;
            __atomic_store_n(&native_legacy_latch_stats[1],latchFinePolls,__ATOMIC_RELAXED);
            armTimerWakeAtLocked(latchTimer,plan.deadline);
            break;
        case native_latch::Mode::FineTimeout150US:
            ++latchFinePolls;
            __atomic_store_n(&native_legacy_latch_stats[1],latchFinePolls,__ATOMIC_RELAXED);
            armTimerWithUsLocked(latchTimer,150u,false,false);
            break;
        }
    }
    static void latchFired(OSObject *owner,IOTimerEventSource *) {static_cast<NativeLegacyDisplay *>(owner)->latchTick();}
    static void wakeFired(OSObject *owner,IOTimerEventSource *) {static_cast<NativeLegacyDisplay *>(owner)->resumeSuspendedConfirmation(true);}
    void recordSlotTimeoutDiagnostics() {
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
        periodEst.spanCount=0;
        lastConfirmedLatchAbs=0;
#endif
        if(!phase1)return;
        const uint64_t confirmNow=nowUs();
        const unsigned rate=vsyncHz?vsyncHz:native_legacy_refresh_hz();
        const uint16_t hz16=rate<=240?(uint16_t)rate:0;
        const uint8_t recFlags=(uint8_t)(pendingDigestFlags|(1u<<2)|(1u<<1));
        {
            Phase1Write update;
            obsInc(3);
            lastConfirmedLatchUs=0;
        }
        if(gPhase1LatchLock && gPhase1LatchRing) {
            Phase1DisplayLatchRecord rec={};
            rec.latch_confirm_us=confirmNow;
            rec.flip_submit_us=pendingFlipSubmitUs;
            rec.validated_us=obsValidatedUs;
            rec.content_hash64=pendingContentHash;
            rec.content_gen=obsContentGen;
            rec.obs5_frame_id=pendingObs5FrameId;
            rec.fence_wait_us=pendingFenceWaitUs;
            rec.vsync_hz=hz16;
            rec.slot=(pendingSlot>=0 && pendingSlot<255)?(uint8_t)pendingSlot:0xFFu;
            rec.flags=recFlags;
            IOLockLock(gPhase1LatchLock);
            gPhase1LatchRing[gPhase1LatchWritten%kPhase1LatchRingCap]=rec;
            ++gPhase1LatchWritten;
            const uint64_t dropped=gPhase1LatchWritten>kPhase1LatchRingCap?gPhase1LatchWritten-kPhase1LatchRingCap:0;
            if(gPhase1E1Ring && pendingE1.valid) {
                Phase1E1Record e1={};
                e1.flip_submit_us=pendingFlipSubmitUs;
                e1.flush_cleared_us=confirmNow;
                e1.validated_delta_us=(obsValidatedUs && pendingFlipSubmitUs>=obsValidatedUs)
                    ?(uint32_t)((pendingFlipSubmitUs-obsValidatedUs)>0xffffffffull?0xffffffffu:(pendingFlipSubmitUs-obsValidatedUs)):0;
                e1.fence_start_delta_us=(pendingE1.startUs && pendingFlipSubmitUs>=pendingE1.startUs)
                    ?(uint32_t)((pendingFlipSubmitUs-pendingE1.startUs)>0xffffffffull?0xffffffffu:(pendingFlipSubmitUs-pendingE1.startUs)):0;
                e1.surf_wait_us=(pendingE1.surfReadyUs>=pendingE1.startUs)
                    ?(uint32_t)((pendingE1.surfReadyUs-pendingE1.startUs)>0xffffffffull?0xffffffffu:(pendingE1.surfReadyUs-pendingE1.startUs)):0;
                e1.global_wait_us=pendingE1.globalReadyUs
                    ?(uint32_t)((pendingE1.globalReadyUs>=pendingE1.startUs)
                        ?((pendingE1.globalReadyUs-pendingE1.startUs)>0xffffffffull?0xffffffffu:(pendingE1.globalReadyUs-pendingE1.startUs)):0)
                    :0xffffffffu;
                e1.global_target=pendingE1.globalTarget;
                e1.surf_target0=pendingE1.surfTarget[0];
                e1.surf_target1=pendingE1.surfTarget[1];
                e1.flags=(uint16_t)(pendingE1.flags|(1u<<7));
                e1.slot=(pendingSlot>=0 && pendingSlot<255)?(uint16_t)pendingSlot:0xFFFFu;
                gPhase1E1Ring[gPhase1E1Written%kPhase1E1RingCap]=e1;
                ++gPhase1E1Written;
            }
            IOLockUnlock(gPhase1LatchLock);
            obsSet(39,dropped);
        }
        pendingE1={};
    }
    void latchTick() {
        suspendedPollArmed=false;
        latchTimerDeadlineAbs=0;
        if(sleepReplaceActive)return;
        latchTickCore(false);
    }
    void latchTickCore(bool forSleepReplace) {
        if(!forSleepReplace) {
            suspendedPollArmed=false;
            latchTimerDeadlineAbs=0;
        }
        if(!forSleepReplace && retryDeferredBackendFlip())return;
        if(!latchRequest){
            if(forSleepReplace)return;
            // Process eligible parked-swap expiry BEFORE recovery-only early returns (N-M3),
            // initializing/reconciling the parked head's sleep timestamp while preserving
            // submitted-work exclusions, and rearming recovery afterward.
            if(ml && (pendingQueueKick || sleepParkKey.request))mlPruneStaleValidated();
            if(pendingQueueKick && !sleepReplaceActive && !backendBootConfirmPending &&
               !backendFlipDeferred && !gpuRequest && !snapshotPin.hasDeferredRetire()) {
                stampPendingKickDeadline(pendingSwapRequest());
            }
            if((pendingQueueKick || sleepParkKey.request) && expireParkedReslot()) {
                if(postWakeReplaceRequired && !panelPowerOff)ensureRecoveryTimerArmedLocked();
                return;
            }
            if(postWakeReplaceRequired && !panelPowerOff && !standbyRequested) {
                (void)tryRefreshFallbackAwake();
                if(displayMmioReady()) {
                    if(stepPostWakeReplaceLocked() || postWakeReplaceRequired){ensureRecoveryTimerArmedLocked();return;}
                } else {
                    ensureRecoveryTimerArmedLocked();
                    return;
                }
            }
            if((backendStartDeferred || hasPendingStop() || __atomic_load_n(&notifyOnlyWakePending,__ATOMIC_ACQUIRE)) &&
               !panelPowerOff && !standbyRequested && isBlankIntentAuthorized()) {
                (void)tryRefreshFallbackAwake();
                if(displayMmioReady()) {
                    const DrainStopStatus dst=drainPendingBackendStop();
                    if(dst==DrainStopStatus::Ok && backendStartDeferred)(void)ensureBackendStarted();
                }
                if((backendStartDeferred || hasPendingStop() || __atomic_load_n(&notifyOnlyWakePending,__ATOMIC_ACQUIRE)) &&
                   isBlankIntentAuthorized())ensurePendingConfirmArmed();
            }
            if(!pendingQueueKick && !sleepParkKey.request)return;
            if(pendingQueueKick){(void)tryRefreshFallbackAwake();consumePendingQueueKick();}
            else if(sleepParkKey.request){
                if(!systemSleepingNow())clearSleepParkDeadline();
                else ensurePendingConfirmArmed();
            }
            return;
        }
        uint64_t latchNow=mach_absolute_time();
        uint64_t ns=0;absolutetime_to_nanoseconds(latchNow-latchStart,&ns);
        // Polling, publishing and release callbacks can outlive family ownership.
        // Once lost, only the hardware side of this latch may still complete.
        auto latchCanceled=[&]() {
            if(!ml)return false;
            if(!ml->latchCanceled && !familyOwnsDeferredSwap(latchRequest)) {
                ml->latchCanceled=true;
                {
                    const IOInterruptState st=mlLock();
                    ml->inheritPendingLayers=true;
                    mlSyncValidatedStateLocked();
                    mlUnlock(st);
                }
                discardLostSwap(latchRequest);
            }
            return ml->latchCanceled;
        };
        auto finishCanceled=[&]() {
            latchRequest=nullptr;
            ml->latchCanceled=false;
            transferred=false;
            timedKickDeferred=false;
            {
                const IOInterruptState st=mlLock();
                ml->inheritPendingLayers=false;
                mlSyncValidatedStateLocked();
                mlUnlock(st);
            }
            kickSwapQueue();
        };
        auto failConfirmation=[&]() {
            if(ml) {
                for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
                    const int ps=ml->pendingSlots[l];
                    if(ps>=0 && ps<int(MultiLayerState::kMaxSlots))unconfirmedSlotMask|=(1u<<unsigned(ps));
                }
                for(auto &slot:ml->pendingSlots)slot=-1;
                ml->pendingHasCounter=false;
                ml->pendingActiveCount=0;
                ml->pendingFullReplacement=false;
            } else if(pendingSlot>=0 && pendingSlot<int(kDirectSlots)) {
                unconfirmedSlotMask|=(1u<<unsigned(pendingSlot));
            }
            pendingSlot=-1;latchUsedBackend=false;latchBackendGen=0;
            backendConfirmSuspended=false;
            publishProtectedScanoutState();
            if(latchCanceled()){finishCanceled();return;}
            const auto *req=latchRequest;
            latchRequest=nullptr;
            failUnshownSwap(req,canTimerKickNow());
        };
        auto timeout=[&]() {
            if(!latchCanceled())recordSlotTimeoutDiagnostics();
            failConfirmation();
        };
        if(ns>=kBackendConfirmTimeoutNs){timeout();return;}
        if(!isBlankIntentAuthorized()){failConfirmation();return;}
        if(!displayMmioReadyForActiveOp())(void)tryRefreshFallbackAwake();
        const bool ready=displayMmioReadyForActiveOp();
        latchNow=mach_absolute_time();
        absolutetime_to_nanoseconds(latchNow-latchStart,&ns);
        if(ns>=kBackendConfirmTimeoutNs){timeout();return;}
        if(!ready) {
            backendConfirmSuspended=true;
            if(!forSleepReplace)armSuspendedConfirmPoll();
            return;
        }
        backendConfirmSuspended=false;
        uint32_t flush=0;
        bool pending=false;
        auto confirmation=latchUsedBackend?loadActiveDpuBackend():ActiveDpuBackend(nullptr,0,false);
        if(latchUsedBackend) {
            const auto &b=confirmation;
            if(b.contended) {
                if(!forSleepReplace) {
                    if(ns>=50000000ull)armBackendRecoveryTimer();
                    else armLatchTimer(false);
                }
                return;
            }
            if(!backendActive || b.gen!=latchBackendGen || !b.ops || !b.ops->pollLatched) {
                confirmation.release();
                // Backend stopped, unregistered or replaced: never query a different backend or fall back to raw 0x3.
                failConfirmation();
                return;
            }
            const bool lateBeforePoll=ns>=50000000ull;
            bool counterPending=false;
            if(ml && ml->pendingHasCounter && nativeDpuBackendHasV2(b.ops) && b.ops->frameCounter) {
                const uint32_t fcNow=b.ops->frameCounter(b.ops->context);
                if(fcNow && fcNow==ml->pendingStartCounter) {
                    counterPending=true;
                } else if(fcNow) {
                    ml->lastFrameCounter=fcNow;
                    ml->haveFrameCounter=true;
                }
            }
            // Check frameCounter BEFORE calling ops->pollLatched() so pollLatched() never runs a
            // second time after returning true.
            if(!counterPending || lateBeforePoll) {
                uint64_t backendConfirm=0;
                pending=!b.ops->pollLatched(b.ops->context,&backendConfirm);
            } else {
                pending=true;
            }
            flush=pending?0x3u:0u;
        } else {
            if(!mdp) {
                failConfirmation();
                return;
            }
            const DisplayMmioGuard mmioGuard;
            if(!mmioGuard.entered()) {
                backendConfirmSuspended=true;
                if(!forSleepReplace)armSuspendedConfirmPoll();
                return;
            }
            flush=mdp[kCtlFlush/4];
            pending=(flush&0x3)!=0;
        }
        latchNow=mach_absolute_time();
        absolutetime_to_nanoseconds(latchNow-latchStart,&ns);
        if(ns>=kBackendConfirmTimeoutNs){confirmation.release();timeout();return;}
        if(!latchCanceled())gpuTraceEvent(GpuTraceDisplayLatch,0,traceId(latchRequest),flush,ns,shownSlot,pendingSlot);
        const bool late=ns>=50000000ull;
        if(pending && !late){if(!forSleepReplace)armLatchTimer(false);return;}
        if(pending) {
            if(!forSleepReplace)armBackendRecoveryTimer();
            return;
        }
        const int prevShown=shownSlot;
        RetiringBacking replaced[kProtectedScanoutSlots]={};
        if(!publishProtectedScanoutState(ConfirmedScanout::Slot,false,replaced)) {
            confirmation.release();
            failConfirmation();
            return;
        }
        // Confirmed latch (pending == false).
        if(native_latch::finishLatch(gopVsyncPll,false,late,latchNow,vsyncPllAnchor,latchCoarseWake)==native_latch::LatchOutcome::CoarseOvershoot) {
            ++latchCoarseOvershoots;
            __atomic_store_n(&native_legacy_latch_stats[2],latchCoarseOvershoots,__ATOMIC_RELAXED);
        }
        if(late)native_legacy_direct[3]=native_legacy_direct[3]+1;
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
        if(!latchCanceled()) {
            if(!late && vsyncInterval) {
                if(periodEst.observe(latchNow,lastConfirmedLatchAbs,vsyncInterval)) {
                    measuredPeriod=periodEst.measured;
                }
                lastConfirmedLatchAbs=latchNow;
            } else {
                periodEst.spanCount=0;
                lastConfirmedLatchAbs=0;
            }
            uint64_t requested=0;
            memcpy(&requested,reinterpret_cast<const unsigned char *>(latchRequest)+kRequestSwapInfoA,sizeof(requested));
            const uint64_t nowCont=mach_continuous_time();
            const uint64_t nowAbs=mach_absolute_time();
            const uint64_t shownCont=native_timed_present::continuousTime(latchNow,nowAbs,nowCont);
            const unsigned bin=native_timed_present::lagBin(requested,shownCont,vsyncInterval);
            __atomic_fetch_add(&native_legacy_frame_lag[bin],1u,__ATOMIC_RELAXED);
        }
#endif
        if(phase1) {
            const uint64_t confirmNow = nowUs();
            const unsigned rate = vsyncHz ? vsyncHz : native_legacy_refresh_hz();
            const uint16_t hz16 = rate <= 240 ? (uint16_t)rate : 0;
            uint8_t recFlags = pendingDigestFlags;
            bool distinct = false;
            {
                Phase1Write update;
                obsInc(late?16:2);
                {
                    if(late) recFlags |= (1u << 1);
                    const bool firstConfirm = !hasPrevConfirmedHash;
                    if(firstConfirm) recFlags |= (1u << 3);
                    const bool readErr = (pendingDigestFlags & (1u << 4)) != 0;
                    distinct = !readErr && (firstConfirm || (pendingContentHash != prevConfirmedHash));
                    if(distinct) {
                        recFlags |= (1u << 0); // distinct_content
                        ++obsContentGen;
                        obsInc(35);
                        obsSet(36, obsContentGen);
                        prevConfirmedHash = pendingContentHash;
                        hasPrevConfirmedHash = true;
                    } else if(!readErr) {
                        obsInc(38);
                    }
                    obsSet(37, confirmNow);
                    confirmObservedLatch(confirmNow);
                }
            }
            if(gPhase1LatchLock && gPhase1LatchRing) {
                Phase1DisplayLatchRecord rec = {};
                rec.latch_confirm_us = confirmNow;
                rec.flip_submit_us = pendingFlipSubmitUs;
                rec.validated_us = obsValidatedUs;
                rec.content_hash64 = pendingContentHash;
                rec.content_gen = obsContentGen;
                rec.obs5_frame_id = pendingObs5FrameId;
                rec.fence_wait_us = pendingFenceWaitUs;
                rec.vsync_hz = hz16;
                rec.slot = (shownSlot >= 0 && shownSlot < 255) ? (uint8_t)shownSlot : 0xFFu;
                rec.flags = recFlags;
                IOLockLock(gPhase1LatchLock);
                gPhase1LatchRing[gPhase1LatchWritten % kPhase1LatchRingCap] = rec;
                ++gPhase1LatchWritten;
                const uint64_t dropped = gPhase1LatchWritten > kPhase1LatchRingCap ? gPhase1LatchWritten - kPhase1LatchRingCap : 0;
                if(gPhase1E1Ring && pendingE1.valid) {
                    Phase1E1Record e1 = {};
                    e1.flip_submit_us = pendingFlipSubmitUs;
                    e1.flush_cleared_us = confirmNow;
                    e1.validated_delta_us = (obsValidatedUs && pendingFlipSubmitUs >= obsValidatedUs)
                        ? (uint32_t)((pendingFlipSubmitUs - obsValidatedUs) > 0xffffffffull ? 0xffffffffu : (pendingFlipSubmitUs - obsValidatedUs)) : 0;
                    e1.fence_start_delta_us = (pendingE1.startUs && pendingFlipSubmitUs >= pendingE1.startUs)
                        ? (uint32_t)((pendingFlipSubmitUs - pendingE1.startUs) > 0xffffffffull ? 0xffffffffu : (pendingFlipSubmitUs - pendingE1.startUs)) : 0;
                    e1.surf_wait_us = (pendingE1.surfReadyUs >= pendingE1.startUs)
                        ? (uint32_t)((pendingE1.surfReadyUs - pendingE1.startUs) > 0xffffffffull ? 0xffffffffu : (pendingE1.surfReadyUs - pendingE1.startUs)) : 0;
                    e1.global_wait_us = pendingE1.globalReadyUs
                        ? (uint32_t)((pendingE1.globalReadyUs >= pendingE1.startUs)
                            ? ((pendingE1.globalReadyUs - pendingE1.startUs) > 0xffffffffull ? 0xffffffffu : (pendingE1.globalReadyUs - pendingE1.startUs)) : 0)
                        : 0xffffffffu;
                    e1.global_target = pendingE1.globalTarget;
                    e1.surf_target0 = pendingE1.surfTarget[0];
                    e1.surf_target1 = pendingE1.surfTarget[1];
                    e1.flags = pendingE1.flags;
                    e1.slot = (shownSlot >= 0 && shownSlot < 255) ? (uint16_t)shownSlot : 0xFFFFu;
                    gPhase1E1Ring[gPhase1E1Written % kPhase1E1RingCap] = e1;
                    ++gPhase1E1Written;
                }
                IOLockUnlock(gPhase1LatchLock);
                obsSet(39, dropped);
            }
            pendingE1 = {};
        }
        const uint32_t us=uint32_t(ns/1000);
        if(us>native_legacy_direct[4])native_legacy_direct[4]=us;
        native_legacy_direct[5]=native_legacy_direct[5]+us;
        const bool wasBackendCommit=latchUsedBackend;
        const uint64_t commitGen=latchBackendGen;
        latchUsedBackend=false;latchBackendGen=0;
        confirmation.release();
        for(auto &backing:replaced)backing.release();
        {
            const ActiveDpuBackend b=loadActiveDpuBackend();
            if(backendActive && b.gen==backendStartedGen && (!wasBackendCommit || b.gen==commitGen) &&
               b.ops && b.ops->scanoutReleased)
                b.ops->scanoutReleased(b.ops->context);
        }
        if(latchCanceled()){finishCanceled();return;}
        const uint64_t doneWakeCycle=latchSubmitWakeCycle;latchSubmitWakeCycle=0ull;
        if(!forSleepReplace)tryRefreshWakeFrameConfirmed(false,doneWakeCycle);
        stat(10);note(5,shownSlot,latchRequest);
        const OriginalLegacySwapRequest *request=latchRequest;latchRequest=nullptr;
        const uint64_t confirmedTime=latchNow;
        if(snapshotPin.active()) {
            const uint64_t seq=seqOf(request);
            const void *wouldReturn=seq?scanReturn.peekRetired(seq):nullptr;
            if(snapshotPin.deferRetireIfNeeded(request,confirmedTime,prevShown,shownSlot,wouldReturn))return;
        }
        const bool retired=retireSwap(request,true,confirmedTime);
        if(!retired)rememberConfirmedRetirement(request,confirmedTime);
        advanceQueueAfterCompletion(request,retired,true);
    }
    // Back to the boot loader's memory (the blank frame and the copy are drawn there).
    // Returns BootTransition::Confirmed when boot memory is (or already was) the confirmed scanned buffer.
    // Returns BootTransition::Deferred when the boot flip is deferred or awaiting latch confirmation: latchTimer is
    //   armed and bound to request/caller, and the caller must leave transferred=true and return.
    // Returns BootTransition::Failed when the boot flip could not be submitted (Unsubmitted or superseded head):
    //   no timer is armed, and the caller must fail-retire the swap via failUnshownSwap().
    enum class BootTransition : uint8_t { Confirmed, Deferred, Failed };
    FlipOutcome submitBootFlip(const OriginalLegacySwapRequest *request,BootCaller caller,uint64_t submitWakeCycle,uint64_t absDeadline=0ull) {
        uint32_t bootIova=kBootIova,bootStride=kBootStride;
        if(bootMapping) {
            const uint64_t pa=bootMapping->getPhysicalAddress();
            PE_Video video={};
            const bool haveStride=!PE_current_console(&video) && video.v_rowBytes && video.v_rowBytes<=0xffffull;
            const bool haveAddress=pa && pa<=0xffffffffull;
            if(ml && (caller==BootCaller::Blank || caller==BootCaller::Recovery) && (!haveAddress || !haveStride || video.v_baseAddr!=pa))
                return FlipOutcome::Unsubmitted;
            if(haveAddress)bootIova=uint32_t(pa);
            if(haveStride)bootStride=uint32_t(video.v_rowBytes);
        }
        return flip(bootIova,bootStride,nullptr,request,caller,0ull,submitWakeCycle,absDeadline);
    }
    BootTransition directToBoot(const OriginalLegacySwapRequest *request,BootCaller caller,uint64_t submitWakeCycle,bool *outReusedExisting=nullptr) {
        if(outReusedExisting)*outReusedExisting=false;
        latchCoarseWake=false;
        if(caller!=BootCaller::Teardown && !isBlankIntentAuthorized())return BootTransition::Failed;
        if(!directOn) {
            if(bootScanoutCurrent()){if(outReusedExisting)*outReusedExisting=true;return BootTransition::Confirmed;}
            return BootTransition::Failed;
        }
        if(caller==BootCaller::Teardown && !ownsDirectSubmission())return BootTransition::Failed;
        if(backendFlipDeferred || backendBootConfirmPending) {
            if(backendFlipDeferred && backendFlipBoot && request && !backendFlipRequest) {
                backendFlipRequest=request;backendFlipBootCaller=caller;
            } else if(backendBootConfirmPending && request && !backendBootConfirmRequest) {
                backendBootConfirmRequest=request;backendBootConfirmCaller=caller;
            }
            return BootTransition::Deferred;
        }
        if(bootScanoutCurrent()){if(outReusedExisting)*outReusedExisting=true;return BootTransition::Confirmed;}
        if(request && request!=pendingSwapRequest())return BootTransition::Failed;
        if(caller==BootCaller::Blank || caller==BootCaller::Recovery)refreshFrameBackend();
        if(latchTimer)latchTimer->cancelTimeout();
        suspendedPollArmed=false;
        latchTimerDeadlineAbs=0;
        vsyncPllAnchor=0;
        if(phase1)lastConfirmedLatchUs=0;
        const uint64_t cycle=submitWakeCycle?submitWakeCycle:captureWakeDisplayCycle();
        const FlipOutcome outcome=submitBootFlip(request,caller,cycle);
        if(outcome==FlipOutcome::Busy) {
            if(reslotBudgetExpired(request))return BootTransition::Failed;
            // Backend busy or contended: keep scanning the current surface and retry from latchTick(); no linear fallback.
            backendFlipDeferred=true;backendFlipBoot=true;backendFlipRequest=request;backendFlipBootCaller=caller;
            backendFlipSlot=-1;backendFlipStride=0;
            backendFlipSince=reslotSince(request,mach_absolute_time());
            backendFlipWakeCycle=cycle;
            armBackendFlipRetry();
            return BootTransition::Deferred;
        }
        if(outcome==FlipOutcome::Unsubmitted)return BootTransition::Failed;
        clearBackendFlip();
        const bool needsConfirm=lastFlipUsedBackend || linearCtlFlushPending();
        if(needsConfirm) {
            // Do not set directBoot=true or shownSlot=-1 until hardware confirms the boot latch, so the previous
            // direct slot stays pinned against eviction and blank/copy callers do not retire prematurely.
            if(!lastFlipUsedBackend)beginBootConfirmation(request,caller,cycle);
            armBackendFlipRetry();
            return BootTransition::Deferred;
        }
        if(!completeBootLatchConfirmed(caller,request,cycle)) {
            bootScanoutUncertain=true;
            return BootTransition::Failed;
        }
        return BootTransition::Confirmed;
    }
    bool vsyncWanted() const {
        const void *head=nullptr;memcpy(&head,reinterpret_cast<const unsigned char *>(this)+kLegacyVsyncClients,sizeof(head));return head;
    }
    // Selector 72's registration of a vsync client ends in kickSwapQueue (slot 290), which arms the tick; the tick stops by itself once
    // the last client is removed.
    void armVsync() {
        const uint32_t life=__atomic_load_n(&lifecycleState,__ATOMIC_ACQUIRE);
        if((life!=kLifeStarting && life!=kLifeActive) || !isBlankIntentAuthorized())return;
        if(!vsyncTimer || vsyncArmed || !vsyncWanted())return;
        vsyncArmed=true;hwVblankWatchdogMisses=0;vsyncNext=mach_absolute_time()+vsyncInterval;
        if(armVblankFor(vblankRegistration(),true)) {
            uint64_t wd=0;nanoseconds_to_absolutetime(25000000ull,&wd);
            vsyncTimer->wakeAtTime(mach_absolute_time()+wd);
        } else {
            vsyncTimer->wakeAtTime(vsyncNext);
        }
        native_legacy_vsync_observed(0,vsyncHz);
    }
    static void vsyncFired(OSObject *owner,IOTimerEventSource *) {static_cast<NativeLegacyDisplay *>(owner)->vsyncTick();}
    void vsyncTick() {
        vsyncArmed=false;
        if(!vsyncTimer)return;
        if(!vsyncWanted()) {
            native_legacy_vsync_observed(2,vsyncHz);
            if(timedKickDeferred && !latchRequest){timedKickDeferred=false;kickSwapQueue();}
            return;
        }
        const uint64_t now=mach_absolute_time();
        native_legacy_vsync_notify(this,now,mach_continuous_time(),vsyncInterval);
        native_legacy_vsync_observed(1,vsyncHz);
        vsyncNext+=vsyncInterval;
        if(vsyncNext<=now){vsyncNext=now+vsyncInterval;native_legacy_vsync_observed(3,vsyncHz);}
        if(gopVsyncPll && vsyncInterval && vsyncPllMaxSlew && vsyncPllAnchor &&
           now>=vsyncPllAnchor && (now-vsyncPllAnchor)<=vsyncInterval*16ull && vsyncNext>vsyncPllAnchor) {
            const uint64_t rem=(vsyncNext-vsyncPllAnchor)%vsyncInterval;
            if(rem<=vsyncInterval/2) {
                uint64_t step=rem/2;
                if(step>vsyncPllMaxSlew)step=vsyncPllMaxSlew;
                const uint64_t minNext=now+vsyncInterval/2;
                if(vsyncNext>minNext) {
                    const uint64_t avail=vsyncNext-minNext;
                    if(step>avail)step=avail;
                    vsyncNext-=step;
                }
            } else {
                uint64_t step=(vsyncInterval-rem)/2;
                if(step>vsyncPllMaxSlew)step=vsyncPllMaxSlew;
                vsyncNext+=step;
            }
        }
        vsyncArmed=true;
        if(armVblankFor(vblankRegistration(),true)) {
            ++hwVblankWatchdogMisses;
            if(hwVblankWatchdogMisses>=2u) {
                vsyncTimer->wakeAtTime(vsyncNext);
            } else {
                uint64_t wd=0;nanoseconds_to_absolutetime(25000000ull,&wd);
                vsyncTimer->wakeAtTime(now+wd);
            }
        } else {
            vsyncTimer->wakeAtTime(vsyncNext);
        }
        if(timedKickDeferred){timedKickDeferred=false;kickSwapQueue();}
    }
    void startVsync(uint64_t expectedGen=0) {
        const uint64_t wantGen=expectedGen?expectedGen:__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE);
        unsigned hz=native_legacy_refresh_hz();
        if(!hz || hz>240 || !primary || !bootMapping || vsyncTimer)return;
        IOWorkLoop *loop=getWorkLoop();
        if(!loop)return;
        IOTimerEventSource *timer=IOTimerEventSource::timerEventSource(this,&NativeLegacyDisplay::vsyncFired);
        if(!timer)return;
        if(loop->addEventSource(timer)!=kIOReturnSuccess){timer->release();return;}
        unsigned hwVb=1;PE_parse_boot_argn("gop-hw-vblank",&hwVb,sizeof(hwVb));
        IOInterruptEventSource *vbSrc=(hwVb && &sheng_dpu_vblank_register)
            ? IOInterruptEventSource::interruptEventSource(this,&NativeLegacyDisplay::hwVblankFired)
            : nullptr;
        bool addedVb=false;
        if(vbSrc) {
            if(loop->addEventSource(vbSrc)==kIOReturnSuccess)addedVb=true;
            else OSSafeReleaseNULL(vbSrc);
        }
        struct VsyncInstallArgs {
            unsigned hz;
            IOTimerEventSource *timer;
            IOInterruptEventSource *vbSrc;
            uint64_t expectedGen;
            bool ok;
            bool tookVb;
        } args={hz,timer,vbSrc,wantGen,false,false};
        auto installAct=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
            auto *d=static_cast<NativeLegacyDisplay *>(owner);
            auto *a=static_cast<VsyncInstallArgs *>(a0);
            const uint32_t life=__atomic_load_n(&d->lifecycleState,__ATOMIC_ACQUIRE);
            if((life!=kLifeStarting && life!=kLifeActive) ||
               (a->expectedGen && __atomic_load_n(&d->startupGen,__ATOMIC_ACQUIRE)!=a->expectedGen) ||
               !d->isBlankIntentAuthorized() || d->vsyncTimer)
                return kIOReturnAborted;
            nanoseconds_to_absolutetime(1000000000ull/a->hz,&d->vsyncInterval);
            nanoseconds_to_absolutetime(500000ull,&d->vsyncPllMaxSlew);
            nanoseconds_to_absolutetime(300000ull,&d->latchLeadAbs);
            nanoseconds_to_absolutetime(150000ull,&d->latchPollAbs);
            if(d->vsyncInterval && d->vsyncPllMaxSlew>d->vsyncInterval/4)d->vsyncPllMaxSlew=d->vsyncInterval/4;
            d->vsyncHz=a->hz;
            d->vsyncTimer=a->timer;
            native_legacy_vsync_observed(4,a->hz);
            a->ok=true;
            if(a->vbSrc && !d->vblankWakeSource) {
                a->vbSrc->enable();
                const uint64_t id=installVblank(a->vbSrc);
                if(id) {
                    d->vblankWakeSource=a->vbSrc;
                    __atomic_store_n(&d->vblankOwnerId,id,__ATOMIC_RELEASE);
                    a->tookVb=true;
                } else {
                    a->vbSrc->disable();
                }
            }
            d->armVsync();
            return kIOReturnSuccess;
        };
        (void)loop->runAction(installAct,this,&args);
        if(!args.ok) {
            loop->removeEventSource(timer);
            timer->release();
        }
        if(addedVb && !args.tookVb) {
            loop->removeEventSource(vbSrc);
            OSSafeReleaseNULL(vbSrc);
        }
    }
    void stopVsync() {
        removeVblank(__atomic_exchange_n(&vblankOwnerId,0ull,__ATOMIC_ACQ_REL));
        IOInterruptEventSource *vb=vblankWakeSource;
        vblankWakeSource=nullptr;
        if(vb) {
            vb->disable();
            if(IOWorkLoop *loop=getWorkLoop())loop->removeEventSource(vb);
            vb->release();
        }
        if(latchTimer)latchTimer->cancelTimeout();
        suspendedPollArmed=false;
        latchTimerDeadlineAbs=0;
        vsyncPllAnchor=0;latchCoarseWake=false;periodEst.reset();measuredPeriod=0;lastConfirmedLatchAbs=0;
        IOTimerEventSource *vt=vsyncTimer;
        vsyncTimer=nullptr;vsyncArmed=false;
        if(!vt)return;
        vt->cancelTimeout();
        if(IOWorkLoop *loop=getWorkLoop())loop->removeEventSource(vt);
        vt->release();
    }
public:
    // Called synchronously from offer on this work loop. Keep both ends
    // alive until withdrawal or the one completion, even through stop().
    bool admitGpuOffer() {
        if(!isBlankIntentAuthorized())return false;
        if(gpuOfferDeadlineAbs && mach_absolute_time()>=gpuOfferDeadlineAbs) {
            gpuOfferRejectedByDeadline=true;
            return false;
        }
        if(!gpuOfferCheckGen)return true;
        BackendGuard guard(gLifecycleLock);
        if(gpuOfferDeadlineAbs && mach_absolute_time()>=gpuOfferDeadlineAbs) {
            gpuOfferRejectedByDeadline=true;
            return false;
        }
        const bool ok=__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE)==gpuOfferExpectedGen &&
            !gBackendGenerations[gpuOfferExpectedGen&1].closing;
        if(!ok)gpuOfferRejectedByGen=true;
        return ok;
    }
    void bindGpuPresenter(IOService *presenter) {
        __atomic_store_n(&gpuDelivered,false,__ATOMIC_RELEASE);
        retain();
        presenter->retain();
        gpuPresenter=presenter;
    }
    // Called with the presenter gate held immediately before exposing the
    // mapping. Only publish a bit here, without entering the display gate.
    void markGpuDelivered() { __atomic_store_n(&gpuDelivered,true,__ATOMIC_RELEASE); }
    void settleGpuDesktop(bool success) {
        if(gpuWriterGen && gpuWriterGen==__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE) && isBlankIntentAuthorized()) {
            // Even a failed client can have written pixels once it received the mapping.
            const bool wrote=(success || __atomic_load_n(&gpuDelivered,__ATOMIC_ACQUIRE)) && bootWriteCurrent();
            mlSetGopHasCopiedDesktop(wrote || gpuPreviousDesktop);
        }
        gpuWriterGen=0;
        __atomic_store_n(&gpuDelivered,false,__ATOMIC_RELEASE);
    }
    void cancelGpuSwap() {
        if(!gpuRequest)return;
        gpuRequest=nullptr;
        gpuRetired=false;
        if(gpuPresenter && !native_gop_gpu_withdraw(gpuPresenter,this))return;
        settleGpuDesktop(false);
        BootWrite::finish(displayId);
        if(gpuPresenter) {
            OSSafeReleaseNULL(gpuPresenter);
            release();
        }
    }
    // Called by the GPU client's completion (any thread): the swap is finished on the framebuffer's work loop.
    void gpuComplete(int status) {
        struct Args {NativeLegacyDisplay *display;int status;} args={this,status};
        IOWorkLoop *loop=getWorkLoop();
        auto action=[](OSObject *,void *a0,void *,void *,void *)->IOReturn {
            Args *a=static_cast<Args *>(a0);a->display->finishGpuSwap(a->status);return kIOReturnSuccess;
        };
        if(loop)loop->runAction(action,this,&args);else finishGpuSwap(status);
        release();
    }
    void free() override {
        stopVsync();
        removeFenceWake(__atomic_exchange_n(&fenceWakeOwnerId,0ull,__ATOMIC_ACQ_REL));
        IOInterruptEventSource *fw=fenceWakeSource;
        fenceWakeSource=nullptr;
        if(fw) {
            fw->disable();
            if(IOWorkLoop *loop=getWorkLoop())loop->removeEventSource(fw);
            fw->release();
        }
        // The single-layer cache survives stop/start. Live backings were
        // moved to the global retirement table by stop().
        for(auto &s:directSlots) {
            if(s.surface)s.backing().release();
        }
        releaseDirectResources();
        if(shadow){IOFreeAligned(shadow,(vm_size_t)shadowBytes);shadow=nullptr;shadowBytes=0;shadowValid=false;}
        if(ml) {
            if(ml->planLock){IOSimpleLockFree(ml->planLock);ml->planLock=nullptr;}
            IOFree(ml,sizeof(MultiLayerState));
            ml=nullptr;
        }
        gopHasCopiedDesktop=false;
        {
            BackendGuard lguard(lifecycleLock);
            __atomic_store_n(&pmTransitionClosing,true,__ATOMIC_RELEASE);
            __atomic_store_n(&pmStopping,true,__ATOMIC_RELEASE);
            promotePmAcksLocked(pmOffPendingAcks,pmOffFromRegistry);
            promotePmAcksLocked(pmWakePendingAcks,pmWakeFromRegistry);
        }
        flushReadyPmAcksOffGate();
        bool needPmStop=false;
        {
            BackendGuard lguard(lifecycleLock);
            needPmStop=logicalPmReady();
        }
        if(needPmStop){PMstop();{BackendGuard lguard(lifecycleLock);__atomic_store_n(&logicalPM,false,__ATOMIC_RELEASE);}}
        primary=false;OSSafeReleaseNULL(bootMapping);
        if(asyncStopCall){thread_call_free(asyncStopCall);asyncStopCall=nullptr;}
        if(stopDrainCall){thread_call_free(stopDrainCall);stopDrainCall=nullptr;}
        if(standbyEntryCall){thread_call_free(standbyEntryCall);standbyEntryCall=nullptr;}
        if(pmWakeCall){thread_call_free(pmWakeCall);pmWakeCall=nullptr;}
        if(primarySingletonClaimed)releasePrimarySingleton();
        else if(primaryStartupClaimed)releasePrimaryStartup();
        {
            BackendGuard guard(lifecycleLock);
            __atomic_store_n(&lifecycleState,kLifeStopped,__ATOMIC_RELEASE);
        }
        IOMobileFramebufferLegacy::free();
    }
    void stop(IOService *provider) override {
        if(!claimStoppingForGen(0ull,false))return;
        runStopFromCaller(provider);
    }
    static void asyncStopFinalizeEntry(thread_call_param_t p0,thread_call_param_t) {
        auto *d=static_cast<NativeLegacyDisplay *>(p0);
        IOService *prov=d->deferredStopProvider;
        d->deferredStopProvider=nullptr;
        d->finalizeStopOffGate(prov,true);
        if(prov)prov->release();
        d->release();
    }
    void runStopFromCaller(IOService *provider) {
        IOWorkLoop *loop=getWorkLoop();
        void *selfTok=currentThreadToken();
        const bool deferFinalize=(loop && loop->inGate()) ||
            __atomic_load_n(&activeStartupThread,__ATOMIC_ACQUIRE)==selfTok ||
            __atomic_load_n(&stopDrainThread,__ATOMIC_ACQUIRE)==selfTok ||
            __atomic_load_n(&standbyEntryThread,__ATOMIC_ACQUIRE)==selfTok ||
            gStandbyMmioOpThreads.contains(selfTok) ||
            pmActiveThreads.contains(selfTok) ||
            pmOffThreads.contains(selfTok) ||
            pmWakeThreads.contains(selfTok) ||
            gDirectDisplayOpThreads.contains(selfTok) ||
            validationThreads.contains(selfTok);
        if(deferFinalize) {
            thread_call_t call=__atomic_load_n(&asyncStopCall,__ATOMIC_ACQUIRE);
            if(!call) {
                thread_call_t cand=thread_call_allocate(&NativeLegacyDisplay::asyncStopFinalizeEntry,this);
                if(cand) {
                    bool installed=false;
                    {
                        BackendGuard guard(lifecycleLock);
                        if(!asyncStopCall){asyncStopCall=cand;installed=true;}
                        call=asyncStopCall;
                    }
                    if(!installed)thread_call_free(cand);
                }
            }
            if(!call) {
                // Never synchronously drain a reservation owned by the caller thread.
                IOLog("NativeLegacyDisplay: deferred stop finalizer unavailable; aborting synchronous self-drain\n");
                return;
            }
            retain();
            if(provider)provider->retain();
            deferredStopProvider=provider;
            __atomic_store_n(&asyncStopPending,true,__ATOMIC_RELEASE);
            if(thread_call_enter(call)) {
                if(provider)provider->release();
                release();
            }
            return;
        }
        finalizeStopOffGate(provider,false);
    }
    void finalizeStopOffGate(IOService *provider,bool fromAsync) {
        // M-new-1 + M3 + M5 + M10: Wait for any in-flight start(), direct-display op,
        // off-loop validator, or off-gate backend stop drain to finish BEFORE revoking
        // state, strictly OFF-GATE and holding ZERO locks.
        while(__atomic_load_n(&activeStartupGen,__ATOMIC_ACQUIRE)!=0ull)backendWait();
        // M-new-6: Briefly acquire gSnapshotLock ONLY to unpublish gDirectDisplay and mark closing,
        // then drain active external callers strictly OUTSIDE gSnapshotLock and OUTSIDE the work-loop gate.
        {
            IOLock *slock=__atomic_load_n(&gSnapshotLock,__ATOMIC_ACQUIRE);
            if(slock) {
                bool unpublished=false;
                IOLockLock(slock);
                if(__atomic_load_n(&gDirectDisplay,__ATOMIC_ACQUIRE)==this) {
                    gDirectDisplayClosing=true;
                    __atomic_store_n(&gDirectDisplay,nullptr,__ATOMIC_RELEASE);
                    unpublished=true;
                }
                IOLockUnlock(slock);
                if(unpublished) {
                    while(__atomic_load_n(&gDirectDisplayOps,__ATOMIC_SEQ_CST)!=0u)backendWait();
                    IOLockLock(slock);
                    if(__atomic_load_n(&gDirectDisplay,__ATOMIC_ACQUIRE)==nullptr)gDirectDisplayClosing=false;
                    IOLockUnlock(slock);
                }
            }
        }
        while(__atomic_load_n(&validationInFlight,__ATOMIC_SEQ_CST)!=0u)backendWait();
        while(__atomic_load_n(&stopDrainInFlight,__ATOMIC_SEQ_CST)!=0u)backendWait();
        {
            BackendGuard guard(lifecycleLock);
            __atomic_store_n(&pmTransitionClosing,true,__ATOMIC_RELEASE);
        }
        while(__atomic_load_n(&pmOffWaiters,__ATOMIC_SEQ_CST)!=0u ||
              __atomic_load_n(&standbyEntryInFlight,__ATOMIC_SEQ_CST)!=0u ||
              __atomic_load_n(&pmWakeWaiters,__ATOMIC_SEQ_CST)!=0u ||
              __atomic_load_n(&pmWakeInFlight,__ATOMIC_SEQ_CST)!=0u)backendWait();
        struct DetachedSources {
            IOTimerEventSource *fence;
            IOTimerEventSource *vsync;
            IOTimerEventSource *wake;
            IOTimerEventSource *latch;
            IOInterruptEventSource *vblank;
            IOInterruptEventSource *fenceWake;
            IOMemoryMap *mdpMap;
            uint64_t *directPages;
            uint32_t directPagesCap;
            uint64_t vblankId;
            uint64_t fenceWakeId;
            bool needBackendStopDrain;
            bool mmioReadyForStop;
            bool bootConfirmed;
        } detached={};
        // The timer and cancellation must take ownership of a request on the same work loop.
        auto revoke=[](OSObject *owner,void *a0,void *,void *,void *)->IOReturn {
            auto *d=static_cast<NativeLegacyDisplay *>(owner);
            auto *det=static_cast<DetachedSources *>(a0);
            d->producerReady=false;
            d->failedRetireRetries=0u;
            d->failedRetireRequest=nullptr;
            if(det) {
                det->vblankId=__atomic_exchange_n(&d->vblankOwnerId,0ull,__ATOMIC_ACQ_REL);
                det->vblank=d->vblankWakeSource;d->vblankWakeSource=nullptr;
                det->fenceWakeId=__atomic_exchange_n(&d->fenceWakeOwnerId,0ull,__ATOMIC_ACQ_REL);
                det->fenceWake=d->fenceWakeSource;d->fenceWakeSource=nullptr;
                det->fence=d->fenceTimer;d->fenceTimer=nullptr;
                det->vsync=d->vsyncTimer;d->vsyncTimer=nullptr;d->vsyncArmed=false;
                det->wake=d->wakeTimer;d->wakeTimer=nullptr;
                det->latch=d->latchTimer;d->latchTimer=nullptr;
                if(det->fence)det->fence->cancelTimeout();
                if(det->vsync)det->vsync->cancelTimeout();
                if(det->wake)det->wake->cancelTimeout();
                if(det->latch)det->latch->cancelTimeout();
            }
            if(!d->primarySingletonClaimed) {
                d->disarmFenceWatch();
                d->cancelGpuSwap();
                d->transferred=false;
                {
                    BackendGuard guard(d->legacyValLock);
                    for(unsigned i=0;i<8;++i){d->validated[i]=nullptr;d->validatedRetrySince[i]=0;d->validatedFlags[i]=0;d->validatedAt[i]=0;d->validatedAtMach[i]=0;d->traceRequestIds[i]=0;d->validatedGen[i]=0;d->validatedConfirmedTime[i]=0;}
                    __atomic_add_fetch(&d->legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
                }
                d->pendingQueueKick=false;d->clearSleepParkDeadline();
                d->gpuBypassRequest=nullptr;d->gpuBypassNext=false;
                d->suspendedPollArmed=false;d->latchTimerDeadlineAbs=0;
                d->vsyncPllAnchor=0;d->latchCoarseWake=false;d->periodEst.reset();d->measuredPeriod=0;d->lastConfirmedLatchAbs=0;
                d->directOn=false;
                d->gopHasCopiedDesktop=false;
                if(det) {
                    d->mdp=nullptr;det->mdpMap=d->mdpMap;d->mdpMap=nullptr;
                    det->directPages=d->directPages;det->directPagesCap=d->directPagesCap;
                    d->directPages=nullptr;d->directPagesCap=0;
                }
                d->fenceFor=nullptr;d->fenceForGen=0;d->fenceTarget=0;d->fenceTarget1=0;d->fenceSince=0;d->fenceCaptured=false;d->fenceCapturedBothRings=false;d->fenceSlow=false;d->traceGpuComplete=false;
                d->timedKickDeferred=false;
                return kIOReturnSuccess;
            }
            d->disarmFenceWatch();
            const uint32_t beforeBoot=d->scanoutSlotMask();
            const bool mmioReadyForStop=d->isBlankIntentAuthorized() && !d->panelPowerOff && !d->standbyRequested && d->displayMmioReady();
            d->mlReleaseReservations();
            if(mmioReadyForStop)d->directToBoot(nullptr,BootCaller::Teardown,0ull);
            d->cancelGpuSwap();
            d->transferred=false;
            {
                BackendGuard guard(d->legacyValLock);
                for(unsigned i=0;i<8;++i){d->validated[i]=nullptr;d->validatedRetrySince[i]=0;d->validatedFlags[i]=0;d->validatedAt[i]=0;d->validatedAtMach[i]=0;d->traceRequestIds[i]=0;d->validatedGen[i]=0;d->validatedConfirmedTime[i]=0;}
                __atomic_add_fetch(&d->legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
            }
            const uint32_t afterBoot=d->scanoutSlotMask();
            const bool bootConfirmed=d->directBoot && !d->backendBootConfirmPending &&
                                     !afterBoot && !d->unconfirmedSlotMask;
            // Snapshot every pipe before clearing the queue or republishing staged state.
            if(!bootConfirmed)d->unconfirmedSlotMask|=beforeBoot|afterBoot;
            if(d->latchRequest && d->phase1){Phase1Write update;obsInc(4);}
            d->latchRequest=nullptr;d->pendingSlot=-1;d->pendingE1={};
            d->clearBackendFlip(false);
            d->clearBootConfirm();
            d->settleSupersededPostWakeAttemptLocked();
            d->postWakeReplaceRequired=false;
            d->postWakeReplaceRetryAfter=0;
            d->sleepRecoveryNeeded=false;
            d->needsFullRedrawAfterWake=false;
            d->sleepReplaceActive=false;
            d->activeSleepReplaceGen=0u;
            d->confirmedBootWakeCycle=0ull;
            d->latchSubmitWakeCycle=0ull;
            d->gpuSubmitWakeCycle=0ull;
            d->latchTimerDeadlineAbs=0;
            d->deferContinuationKick=false;
            {
                IOLock *nlock=standbyNotifyLock();
                if(nlock)IOLockLock(nlock);
                {
                    BackendGuard guard(gBlankIntentLock);
                    d->blankIntentRevoked=true;
                    __atomic_add_fetch(&d->blankIntentSeq,1ull,__ATOMIC_ACQ_REL);
                    if(d->primarySingletonClaimed && __atomic_load_n(&gBlankIntentOwner,__ATOMIC_ACQUIRE)==d->displayId) {
                        __atomic_add_fetch(&gBlankIntentEpoch,1ull,__ATOMIC_ACQ_REL);
                        __atomic_store_n(&gPanelBlanked,false,__ATOMIC_RELEASE);
                        __atomic_store_n(&d->notifyOnlyWakePending,false,__ATOMIC_RELEASE);
                        d->gopHasCopiedDesktop=false;
                        // Retain the singleton and its PM intent through provider teardown.
                        // An admitted call can still reach the gate after this revoke.
                        if(!gStandbyEntryPending) {
                            __atomic_add_fetch(&gAwakeStandbyEpoch,1ull,__ATOMIC_ACQ_REL);
                            gBlankIntentStandbyOff=false;
                        }
                        advanceWakeDisplayCycle(false,0u);
                    }
                }
                if(nlock)IOLockUnlock(nlock);
            }
            d->latchUsedBackend=false;d->latchBackendGen=0;
            d->backendConfirmSuspended=false;
            d->pendingQueueKick=false;
            d->clearSleepParkDeadline();
            d->backendStartDeferred=false;
            d->bootPreFilledBlack=false;
            d->vsyncPllAnchor=0;d->latchCoarseWake=false;
            d->clearStaged();
            for(auto &tk:d->takenSwaps)tk={};
            d->scanReturn.reset();
            d->snapshotPin.cancelPendingWork();
            d->directOn=false;
            const bool hadBackend=d->backendActive || d->backendOwned;
            bool backendStoppedCleanly=true;
            bool needDrainOffGate=false;
            if(d->backendActive) {
                // M-new-6: Transfer stop ownership ON-GATE (leaf spinlock only); invoke the
                // external provider stop() callback strictly OFF-GATE after revoke returns.
                const EnqueueStopStatus enq=enqueuePendingBackendStop(nullptr,d->backendStartedGen,d->backendActivationSeq,d->displayId);
                d->backendActive=false;
                d->hasBackendLayout=false;
                d->backendStartedGen=0;
                d->backendStartedOps=nullptr;
                if(enq==EnqueueStopStatus::AlreadyRetired) {
                    backendStoppedCleanly=true;
                } else if(enq==EnqueueStopStatus::Enqueued) {
                    needDrainOffGate=true;
                    backendStoppedCleanly=false;
                } else {
                    backendStoppedCleanly=false;
                }
            } else if(d->hasPendingStop()) {
                needDrainOffGate=true;
                backendStoppedCleanly=false;
            }
            if(det) {
                det->needBackendStopDrain=needDrainOffGate;
                det->mmioReadyForStop=mmioReadyForStop;
                det->bootConfirmed=bootConfirmed;
            }
            if(hadBackend) {
                // Backend stop detaches mixers and clears fetch routing; require a fresh boot flip after restart.
                d->directBoot=false;
            }
            if(bootConfirmed && backendStoppedCleanly) {
                d->unconfirmedSlotMask=0;
                d->bootScanoutUncertain=false;
                d->backendOwned=false;
            } else {
                // Conservative until off-gate stop callback finishes and confirms quiescence.
                d->bootScanoutUncertain=true;
            }
            d->shownSlot=-1;
            if(d->ml) {
                {
                    const IOInterruptState st=d->mlLock();
                    d->ml->maxLayers=1u;
                    __atomic_store_n(&d->ml->active,false,__ATOMIC_RELEASE);
                    d->ml->ubwcEnabled=false;
                    d->ml->ubwcCaps=0;
                    d->ml->yuvEnabled=false;
                    d->ml->fp16Enabled=false;
                    d->ml->tenBitEnabled=false;
                    d->mlSyncCapabilitySnapshotLocked();
                    d->mlUnlock(st);
                }
                d->resetMultiLayerOnCancel();
                d->resetMultiLayerStateFields();
                d->mlClearAllSlotAnchors();
                d->mlSyncValidatedState();
            }
            d->publishProtectedScanoutState(ConfirmedScanout::None,true);
            for(unsigned k=0;k<d->mlSlotCount();++k) {
                if(d->unconfirmedSlotMask&(1u<<k))continue;
                auto &s=d->mlSlotPool()[k];
                if(!s.surface)continue;
                withdrawSlotAnchor(d->displayId,k,s.anchorPhysical);
                if(d->ml) {
                    d->mlClearSlotAnchor(k);
                    s.backing().release();
                    s={};
                }
            }
            d->gpuBypassRequest=nullptr;d->gpuBypassNext=false;
            d->suspendedPollArmed=false;d->latchTimerDeadlineAbs=0;
            d->periodEst.reset();d->measuredPeriod=0;d->lastConfirmedLatchAbs=0;
            if(det) {
                d->mdp=nullptr;det->mdpMap=d->mdpMap;d->mdpMap=nullptr;
                det->directPages=d->directPages;det->directPagesCap=d->directPagesCap;
                d->directPages=nullptr;d->directPagesCap=0;
                d->mlSyncCapabilitySnapshot();
            }
            d->fenceFor=nullptr;d->fenceForGen=0;d->fenceTarget=0;d->fenceTarget1=0;d->fenceSince=0;d->fenceCaptured=false;d->fenceCapturedBothRings=false;d->fenceSlow=false;d->traceGpuComplete=false;
            d->timedKickDeferred=false;
            return kIOReturnSuccess;
        };
        IOWorkLoop *loop=getWorkLoop();
        if(loop)loop->runAction(revoke,this,&detached);
        else revoke(this,&detached,nullptr,nullptr,nullptr);
        // M-new-6: Execute provider stop() callback strictly OFF-GATE and OFF gSnapshotLock.
        if(detached.needBackendStopDrain && detached.mmioReadyForStop) {
            const bool drained=(drainPendingBackendStops(detached.mmioReadyForStop,0,displayId)==DrainStopStatus::Ok);
            if(drained && detached.bootConfirmed) {
                auto finalizeStop=[](OSObject *owner,void *,void *,void *,void *) -> IOReturn {
                    auto *d=static_cast<NativeLegacyDisplay *>(owner);
                    d->unconfirmedSlotMask=0;
                    d->bootScanoutUncertain=false;
                    d->backendOwned=false;
                    return kIOReturnSuccess;
                };
                if(loop)loop->runAction(finalizeStop,this);
                else finalizeStop(this,nullptr,nullptr,nullptr,nullptr);
            }
        }
        // The provider may reenter PM synchronously. Close admission only after
        // it returns, then join every admitted action before releasing its sources.
        {
            BackendGuard lguard(lifecycleLock);
            __atomic_store_n(&pmStopping,true,__ATOMIC_RELEASE);
        }
        while(__atomic_load_n(&pmActiveCalls,__ATOMIC_SEQ_CST)!=0u)backendWait();
        // B-new + M2 + M6: Revoke and drain interrupt callbacks BEFORE disabling/removing/releasing
        // sources, strictly off-gate and off gSnapshotLock.
        removeVblank(detached.vblankId);
        if(detached.vblank){detached.vblank->disable();if(loop)loop->removeEventSource(detached.vblank);detached.vblank->release();}
        removeFenceWake(detached.fenceWakeId);
        if(detached.fenceWake){detached.fenceWake->disable();if(loop)loop->removeEventSource(detached.fenceWake);detached.fenceWake->release();}
        IOTimerEventSource *timers[4]={detached.fence,detached.vsync,detached.wake,detached.latch};
        for(auto *t:timers)if(t){t->cancelTimeout();if(loop)loop->removeEventSource(t);t->release();}
        OSSafeReleaseNULL(detached.mdpMap);
        if(detached.directPages)IOFreeData(detached.directPages,size_t(detached.directPagesCap)*sizeof(uint64_t));
        // The last admitted action determines the final intent. Pending standby
        // excludes new provider and wake reservations until notification commits.
        bool commitOff=false;
        {
            BackendGuard guard(gBlankIntentLock);
            commitOff=primarySingletonClaimed && gStandbyEntryPending &&
                __atomic_load_n(&gBlankIntentOwner,__ATOMIC_ACQUIRE)==displayId;
        }
        if(commitOff) {
            while(standbyHardwareBarriersActive())backendWait();
            auto commitTeardownStandby=[](OSObject *owner,void *,void *,void *,void *) -> IOReturn {
                auto *d=static_cast<NativeLegacyDisplay *>(owner);
                IOLock *nlock=standbyNotifyLock();
                if(nlock)IOLockLock(nlock);
                bool doNotify=false;
                {
                    BackendGuard guard(gBlankIntentLock);
                    if(d->primarySingletonClaimed &&
                       __atomic_load_n(&gBlankIntentOwner,__ATOMIC_ACQUIRE)==d->displayId &&
                       gStandbyEntryPending &&
                       !standbyHardwareBarriersActive()) {
                        gStandbyEntryPending=false;
                        gBlankIntentStandbyOff=false;
                        __atomic_add_fetch(&gAwakeStandbyEpoch,1ull,__ATOMIC_ACQ_REL);
                        if(&sheng_display_standby_notify)gPhysicalStandbyOff=true;
                        doNotify=true;
                    }
                }
                if(doNotify && &sheng_display_standby_notify)sheng_display_standby_notify(true);
                if(nlock)IOLockUnlock(nlock);
                return kIOReturnSuccess;
            };
            if(loop)loop->runAction(commitTeardownStandby,this);
            else commitTeardownStandby(this,nullptr,nullptr,nullptr,nullptr);
        }
        {
            BackendGuard lguard(lifecycleLock);
            promotePmAcksLocked(pmOffPendingAcks,pmOffFromRegistry);
            promotePmAcksLocked(pmWakePendingAcks,pmWakeFromRegistry);
        }
        flushReadyPmAcksOffGate();
        bool needPmStop=false;
        {
            BackendGuard lguard(lifecycleLock);
            needPmStop=logicalPmReady();
        }
        if(needPmStop){PMstop();{BackendGuard lguard(lifecycleLock);__atomic_store_n(&logicalPM,false,__ATOMIC_RELEASE);}}
        { BackendGuard guard(gBlankIntentLock); primary=false; }
        if(baseStarted){baseStarted=false;IOMobileFramebufferLegacy::stop(provider);}
        OSSafeReleaseNULL(bootMapping);
        if(primarySingletonClaimed)releasePrimarySingleton();
        else if(primaryStartupClaimed)releasePrimaryStartup();
        {
            BackendGuard guard(lifecycleLock);
            if(fromAsync)__atomic_store_n(&asyncStopPending,false,__ATOMIC_RELEASE);
            __atomic_store_n(&lifecycleState,kLifeStopped,__ATOMIC_RELEASE);
        }
    }
    // The panel is already lit by the firmware's GOP framebuffer, which is the one thing the original code's power-state word (the "powered" word
    // of the state pair) is meant to say; the platform subclass that normally writes it is not part of this
    // port, so without it the user client's wait (selector 6) answers kIOReturnBusy forever and the compositor never presents. This is the
    // original state setter (the virtual the original code calls with this same request shape) with only the powered word named.
    void announcePoweredByFirmware() {
        OriginalLegacyStateRequest request={1,0,0,1,1,{}};
        applyStateRequest(&request,false);
    }
    bool runStartupBody(IOService *provider,uint64_t myGen) {
        if(!startDisplay(provider,myGen))return false;
        if(!isStartupCurrent(myGen))return false;
        const bool isPrimary=startedAsPrimary;
        if(isPrimary && phase1) {
            if(!gPhase1LatchLock) gPhase1LatchLock = IOLockAlloc();
            if(!gPhase1LatchRing) gPhase1LatchRing = static_cast<Phase1DisplayLatchRecord *>(IOMallocData(kPhase1LatchRingCap * sizeof(Phase1DisplayLatchRecord)));
            if(gPhase1LatchRing) memset(gPhase1LatchRing, 0, kPhase1LatchRingCap * sizeof(Phase1DisplayLatchRecord));
            gPhase1LatchWritten = 0;
            if(!gPhase1E1Ring) gPhase1E1Ring = static_cast<Phase1E1Record *>(IOMallocData(kPhase1E1RingCap * sizeof(Phase1E1Record)));
            if(gPhase1E1Ring) memset(gPhase1E1Ring, 0, kPhase1E1RingCap * sizeof(Phase1E1Record));
            gPhase1E1Written = 0;
            obsSet(0,3);
        }
        unsigned pllMode=1;PE_parse_boot_argn("gop-vsync-pll",&pllMode,sizeof(pllMode));
        gopVsyncPll=(pllMode!=0);
        unsigned latch2Stage=1;PE_parse_boot_argn("gop-latch-2stage",&latch2Stage,sizeof(latch2Stage));
        gopLatch2Stage=(gopVsyncPll && latch2Stage!=0);
        unsigned tpMode=0;PE_parse_boot_argn("gop-timed-present",&tpMode,sizeof(tpMode));
        gopTimedPresent=(tpMode!=0);
        if(!isStartupCurrent(myGen) || !startProducerSync(myGen))return false;
        if(!isStartupCurrent(myGen))return false;
        startVsync(myGen);
        if(!isStartupCurrent(myGen))return false;
        startDirect(myGen);
        if(!isStartupCurrent(myGen))return false;
        if(!latchTimer && !wakeTimer) {
            IOWorkLoop *loop=getWorkLoop();
            IOTimerEventSource *wt=loop?IOTimerEventSource::timerEventSource(this,&NativeLegacyDisplay::wakeFired):nullptr;
            bool addedWt=false;
            if(wt && loop->addEventSource(wt)==kIOReturnSuccess) {
                struct WakeInstallArgs { IOTimerEventSource *wt; uint64_t expectedGen; bool isPrimary; bool ok; bool haveLatch; } wargs={wt,myGen,isPrimary,false,false};
                auto wakeInstallAct=[](OSObject *owner,void *a0,void *,void *,void *) -> IOReturn {
                    auto *d=static_cast<NativeLegacyDisplay *>(owner);
                    auto *a=static_cast<WakeInstallArgs *>(a0);
                    a->haveLatch=(d->latchTimer!=nullptr);
                    if(a->haveLatch || d->wakeTimer)return kIOReturnAborted;
                    if(!d->isStartupCurrent(a->expectedGen) || (a->isPrimary && !d->isBlankIntentAuthorized()))return kIOReturnAborted;
                    d->wakeTimer=a->wt;
                    a->ok=true;
                    if(d->pendingSwapRequest())d->pendingQueueKick=true;
                    d->ensurePendingConfirmArmed();
                    return kIOReturnSuccess;
                };
                (void)loop->runAction(wakeInstallAct,this,&wargs);
                if(wargs.ok) {
                    wt=nullptr;
                    addedWt=true;
                } else {
                    loop->removeEventSource(wt);
                    OSSafeReleaseNULL(wt);
                    if(wargs.haveLatch)addedWt=true;
                }
            }
            OSSafeReleaseNULL(wt);
            if(!addedWt)return false;
        }
        if(!isStartupCurrent(myGen))return false;
        return finishStartupActivation(myGen,isPrimary);
    }
    bool start(IOService *provider) override {
        thread_call_t candAsyncStop=thread_call_allocate(&NativeLegacyDisplay::asyncStopFinalizeEntry,this);
        thread_call_t candStopDrain=thread_call_allocate(&NativeLegacyDisplay::offGateStopDrainEntry,this);
        thread_call_t candStandbyEntry=thread_call_allocate(&NativeLegacyDisplay::standbyEntryEntry,this);
        thread_call_t candPmWake=thread_call_allocate(&NativeLegacyDisplay::pmWakeEntry,this);
        if(!candAsyncStop || !candStopDrain || !candStandbyEntry || !candPmWake) {
            if(candAsyncStop)thread_call_free(candAsyncStop);
            if(candStopDrain)thread_call_free(candStopDrain);
            if(candStandbyEntry)thread_call_free(candStandbyEntry);
            if(candPmWake)thread_call_free(candPmWake);
            return false;
        }
        uint64_t myGen=0;
        const bool claimed=tryClaimPrimarySingleton(true,&myGen,&candAsyncStop,&candStopDrain,&candStandbyEntry,&candPmWake);
        if(candAsyncStop)thread_call_free(candAsyncStop);
        if(candStopDrain)thread_call_free(candStopDrain);
        if(candStandbyEntry)thread_call_free(candStandbyEntry);
        if(candPmWake)thread_call_free(candPmWake);
        if(!claimed)return false;
        unsigned observe=0;
        phase1=PE_parse_boot_argn("phase1-obs",&observe,sizeof observe) && observe==1;
        const bool ok=runStartupBody(provider,myGen);
        if(ok)return true;
        // M2: Claim stopping strictly for myGen BEFORE clearing activeStartupGen so
        // an external stop() + gen-2 start() can never be stopped by stale gen-1 failure.
        const bool wonStop=claimStoppingForGen(myGen,true);
        if(wonStop)runStopFromCaller(provider);
        return false;
    }
    // CoreAnimation reads how many layers the display scans out from IOMFBNumLayers (MaxNumLayers). Without the property it may hand a
    // full-screen layer (an app's Metal layer) to the display as a detached layer of its own, copied through the IOSurfaceAccelerator
    // scaler, which does not exist here (backboardd aborts: "Failed to create IOSurfaceAccelerator"). This display scans out one layer.
    void publishOneLayer() {
        OSDictionary *layers=OSDictionary::withCapacity(1);
        OSNumber *count=OSNumber::withNumber(1ULL,32);
        if(layers && count && layers->setObject("MaxNumLayers",count))setProperty("IOMFBNumLayers",layers);
        OSSafeReleaseNULL(count);OSSafeReleaseNULL(layers);
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
        removeProperty("CursorPlane");
#endif
    }
    void publishSingleLayerFallback() {
        publishOneLayer();
        removeProperty("IOMFBDisableFlip");
        removeProperty("IOMFBMaxCompressedSizeInBytes");
        removeProperty("IOMFBCompressionSupport");
        removeProperty("IOMFBAsyncRGBCompressionSupport");
        removeProperty("IOMFBYUVSupportKey");
        setProperty("IOMFBYUV420UnSupported",kOSBooleanTrue);
        if(auto *orig=OSDynamicCast(OSDictionary,getProperty("IOMFBMaxSrcPixels"))) {
            if(auto *copy=OSDictionary::withDictionary(orig)) {
                copy->removeObject("IOMFBMaxCompressedSizeInBytes");
                copy->removeObject("IOMFBCompressionSupport");
                copy->removeObject("IOMFBAsyncRGBCompressionSupport");
                setProperty("IOMFBMaxSrcPixels",copy);
                copy->release();
            }
        }
    }
    void publishMultiLayerProperties() {
        if(!ml)return;
        if(!__atomic_load_n(&ml->active,__ATOMIC_ACQUIRE) || ml->maxLayers==1u){publishSingleLayerFallback();return;}
        if(!ml->ubwcEnabled) {
            removeProperty("IOMFBMaxCompressedSizeInBytes");
            removeProperty("IOMFBCompressionSupport");
            removeProperty("IOMFBAsyncRGBCompressionSupport");
            if(auto *orig=OSDynamicCast(OSDictionary,getProperty("IOMFBMaxSrcPixels"))) {
                if(auto *copy=OSDictionary::withDictionary(orig)) {
                    copy->removeObject("IOMFBMaxCompressedSizeInBytes");
                    copy->removeObject("IOMFBCompressionSupport");
                    copy->removeObject("IOMFBAsyncRGBCompressionSupport");
                    setProperty("IOMFBMaxSrcPixels",copy);
                    copy->release();
                }
            }
        }
        if(!ml->yuvEnabled) {
            removeProperty("IOMFBYUVSupportKey");
            setProperty("IOMFBYUV420UnSupported",kOSBooleanTrue);
        }
        OSDictionary *layers=OSDictionary::withCapacity(1);
        OSNumber *count=OSNumber::withNumber(uint64_t(ml->maxLayers),32);
        if(layers && count && layers->setObject("MaxNumLayers",count))setProperty("IOMFBNumLayers",layers);
        OSSafeReleaseNULL(count);OSSafeReleaseNULL(layers);
        setProperty("IOMFBDisableFlip",kOSBooleanTrue);
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
        setProperty("CursorPlane",1ULL,32);
#endif
        if(ml->ubwcEnabled) {
            constexpr uint64_t kMaxComp=64ULL<<20;
            setProperty("IOMFBMaxCompressedSizeInBytes",kMaxComp,64);
            setProperty("IOMFBCompressionSupport",1ULL,32);
            setProperty("IOMFBAsyncRGBCompressionSupport",0ULL,32);
            if(OSDictionary *srcOrig=OSDynamicCast(OSDictionary,getProperty("IOMFBMaxSrcPixels"))) {
                if(OSDictionary *srcCopy=OSDictionary::withDictionary(srcOrig)) {
                    OSNumber *nBytes=OSNumber::withNumber(kMaxComp,64);
                    OSNumber *nComp=OSNumber::withNumber(1ULL,32);
                    OSNumber *nAsync=OSNumber::withNumber(0ULL,32);
                    if(nBytes && nComp && nAsync &&
                       srcCopy->setObject("IOMFBMaxCompressedSizeInBytes",nBytes) &&
                       srcCopy->setObject("IOMFBCompressionSupport",nComp) &&
                       srcCopy->setObject("IOMFBAsyncRGBCompressionSupport",nAsync)) {
                        setProperty("IOMFBMaxSrcPixels",srcCopy);
                    }
                    OSSafeReleaseNULL(nBytes);OSSafeReleaseNULL(nComp);OSSafeReleaseNULL(nAsync);
                    srcCopy->release();
                }
            }
        }
        if(ml->yuvEnabled) {
            setProperty("IOMFBYUVSupportKey",kOSBooleanTrue);
            setProperty("IOMFBYUV420UnSupported",kOSBooleanFalse);
            setProperty("IOMFBYUVPackedUnSupported",kOSBooleanTrue);
            if(OSDictionary *limOrig=OSDynamicCast(OSDictionary,getProperty("IOMFBScalingLimits"))) {
                if(OSDictionary *limCopy=OSDictionary::withDictionary(limOrig)) {
                    OSNumber *nMin=OSNumber::withNumber(4ULL,32);
                    OSNumber *nMax=OSNumber::withNumber(4ULL,32);
                    if(nMin && nMax &&
                       limCopy->setObject("YUVLayer_MinScaleFraction",nMin) &&
                       limCopy->setObject("YUVLayer_MaxScale",nMax)) {
                        setProperty("IOMFBScalingLimits",limCopy);
                    }
                    OSSafeReleaseNULL(nMin);OSSafeReleaseNULL(nMax);
                    limCopy->release();
                }
            }
        }
    }
    IOReturn setProperties(OSObject *properties) override {
        if(OSDictionary *dict=OSDynamicCast(OSDictionary,properties)) {
            if(OSNumber *lvl=OSDynamicCast(OSNumber,dict->getObject("IOMFBBrightnessLevel"))) {
                const int32_t raw=static_cast<int32_t>(lvl->unsigned32BitValue());
                setProperty("IOMFBBrightnessLevel",lvl);
                if(isBlankIntentAuthorized()) {
                    if(qcom_dsi_backlight_set_level(raw)==kIOReturnUnsupported &&
                       sheng_backlight_set_level(raw)==kIOReturnUnsupported)
                        (void)qcom_dsi_backlight_set_nits(raw);
                }
                if(dict->getCount()==1)return kIOReturnSuccess;
            }
        }
        return IOMobileFramebufferLegacy::setProperties(properties);
    }
    bool startDisplay(IOService *provider,uint64_t expectedGen=0) {
        startedAsPrimary=false;
        baseStarted=false;
        if(!isStartupCurrent(expectedGen))return false;
        if(!IOMobileFramebufferLegacy::start(provider))return false;
        baseStarted=true;
        if(!startedAsPrimary) {
            if(!releasePrimaryStartupIfStarting(expectedGen))return false;
        }
        if(!isStartupCurrent(expectedGen))return false;
        if(startedAsPrimary && !__atomic_load_n(&native_legacy_ring,__ATOMIC_ACQUIRE)) {
            const uint32_t cap=65536;
            volatile uint64_t (*memory)[2]=(volatile uint64_t (*)[2])IOMallocZero(sizeof(uint64_t)*2*cap);
            volatile uint32_t *pub=(volatile uint32_t *)IOMallocZero(sizeof(uint32_t)*cap);
            if(memory && pub) {
                __atomic_store_n(&gDiagRingPub,pub,__ATOMIC_RELEASE);
                __atomic_store_n(&native_legacy_ring,memory,__ATOMIC_RELEASE);
                __atomic_store_n(&native_legacy_ring_cap,cap,__ATOMIC_RELEASE);
            } else {
                if(memory)IOFree(const_cast<uint64_t (*)[2]>(memory),sizeof(uint64_t)*2*cap);
                if(pub)IOFree(const_cast<uint32_t *>(pub),sizeof(uint32_t)*cap);
            }
        }
        if(startedAsPrimary && bootMapping)announcePoweredByFirmware();
        unsigned enabled=0;PE_parse_boot_argn("offline-legacy-pm",&enabled,sizeof(enabled));
        if(!enabled)return isStartupCurrent(expectedGen);
        unsigned phase=0;PE_parse_boot_argn("offline-legacy-phase",&phase,sizeof(phase));
        if(enabled!=1 || phase!=4 || !provider || !bootMapping || !startedAsPrimary) {
            native_legacy_pm_observed(1,kIOReturnNotReady,0);
            return false;
        }
        if(!isStartupCurrent(expectedGen))return false;
        // Actual IOKit PM lifecycle for logical scanout scheduling only. GOP
        // provides no panel power switch: neither state advertises physical
        // power output, power control or a hardware power transition.
        static IOPMPowerState states[2]={};
        states[0].version=states[1].version=1;
        states[1].capabilityFlags=kIOPMDeviceUsable;
        PMinit();
        // Publish primary, bootMapping and PMinit state to off-loop validators.
        __atomic_store_n(&logicalPM,initialized,__ATOMIC_RELEASE);
        if(!logicalPmReady()){
            native_legacy_pm_observed(1,kIOReturnNotReady,0);
            return false;
        }
        if(!isStartupCurrent(expectedGen))return false;
        provider->joinPMtree(this);
        IOReturn status=registerPowerDriver(this,states,2);native_legacy_pm_observed(1,status,0);
        if(status!=kIOReturnSuccess)return false;
        if(!isStartupCurrent(expectedGen))return false;
        status=changePowerStateToPriv(1);native_legacy_pm_observed(2,status,1);
        if(status!=kIOReturnSuccess)return false;
        return isStartupCurrent(expectedGen);
    }
    void applyPowerStateLocked(unsigned long ordinal,bool allowSyncOffGate=false,
                               bool *outDeferStandbyOff=nullptr,bool *outAsyncPmAck=nullptr,
                               bool *outCountedWaiter=nullptr,bool *outDeferSyncWake=nullptr,
                               uint64_t *outOpGen=nullptr,uint64_t *outOpEpoch=nullptr,
                               bool callerFlushesReadyAcks=false) {
        if(outDeferStandbyOff)*outDeferStandbyOff=false;
        if(outAsyncPmAck)*outAsyncPmAck=false;
        if(outCountedWaiter)*outCountedWaiter=false;
        if(outDeferSyncWake)*outDeferSyncWake=false;
        if(outOpGen)*outOpGen=0ull;
        if(outOpEpoch)*outOpEpoch=0ull;
        // PmCallGuard pins this startup generation until the finalizer joins
        // pmActiveCalls. Once revoked, only the finalizer can commit standby.
        // A later on cancels an uncommitted off without restarting the display.
        if(outAsyncPmAck) {
            BackendGuard guard(gBlankIntentLock);
            if(blankIntentRevoked && primarySingletonClaimed &&
               __atomic_load_n(&gBlankIntentOwner,__ATOMIC_ACQUIRE)==displayId) {
                const bool off=ordinal==0;
                if(off!=gStandbyEntryPending) {
                    __atomic_add_fetch(&gAwakeStandbyEpoch,1ull,__ATOMIC_ACQ_REL);
                    __atomic_add_fetch(&gBlankIntentEpoch,1ull,__ATOMIC_ACQ_REL);
                }
                gStandbyEntryPending=gBlankIntentStandbyOff=off;
                __atomic_store_n(&native_legacy_panel_off,off?1u:0u,__ATOMIC_RELEASE);
                if(off) {
                    BackendGuard life(lifecycleLock);
                    pmOffAckEpoch=__atomic_load_n(&gAwakeStandbyEpoch,__ATOMIC_ACQUIRE);
                    pmOffFromRegistry|=inRegistryStop();
                    ++pmOffPendingAcks;
                    *outAsyncPmAck=true;
                }
                // All debt, including canceled requests, is flushed after the cutoff.
                return;
            }
        }
        ensurePmCalloutsAllocated();
        if(ordinal==0) {
            panelPowerOff=true;standbyRequested=true;displayAwakeConfirmed=false;
            IOLock *lock=standbyNotifyLock();
            if(lock)IOLockLock(lock);
            bool notifyNow=false;
            bool deferSyncOff=false;
            bool countedWaiter=false;
            bool asyncAck=false;
            uint64_t standbyGen=0ull,standbyEpoch=0ull;
            thread_call_t enterStandbyCall=nullptr;
            {
                BackendGuard guard(gBlankIntentLock);
                if(ownsBlankIntentLocked()) {
                    __atomic_store_n(&native_legacy_panel_off,1u,__ATOMIC_RELEASE);
                    __atomic_store_n(&notifyOnlyWakePending,false,__ATOMIC_RELEASE);
                    const bool alreadyPending=gStandbyEntryPending;
                    gBlankIntentStandbyOff=true;
                    uint64_t curBlankEpoch=__atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE);
                    // Coalesce repeated PM-off requests onto the active pending epoch
                    // instead of bumping gAwakeStandbyEpoch and releasing the first waiter early.
                    if(!alreadyPending) {
                        standbyEpoch=__atomic_add_fetch(&gAwakeStandbyEpoch,1ull,__ATOMIC_ACQ_REL);
                        advanceWakeDisplayCycle(false,0u);
                        curBlankEpoch=__atomic_add_fetch(&gBlankIntentEpoch,1ull,__ATOMIC_ACQ_REL);
                    } else {
                        standbyEpoch=__atomic_load_n(&gAwakeStandbyEpoch,__ATOMIC_ACQUIRE);
                    }
                    standbyGen=__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE);
                    if(!standbyHardwareBarriersActive()) {
                        gStandbyEntryPending=false;
                        if(&sheng_display_standby_notify)gPhysicalStandbyOff=true;
                        notifyNow=true;
                        BackendGuard lguard(lifecycleLock);
                        if(pmWakePendingAcks && pmWakeAckEpoch!=curBlankEpoch) {
                            promotePmAcksLocked(pmWakePendingAcks,pmWakeFromRegistry);
                        }
                    } else {
                        gStandbyEntryPending=true;
                        BackendGuard lguard(lifecycleLock);
                        if(pmWakePendingAcks && pmWakeAckEpoch!=curBlankEpoch) {
                            promotePmAcksLocked(pmWakePendingAcks,pmWakeFromRegistry);
                        }
                        if(allowSyncOffGate && outDeferStandbyOff && !pmTransitionClosing) {
                            __atomic_add_fetch(&pmOffWaiters,1u,__ATOMIC_SEQ_CST);
                            countedWaiter=true;
                            deferSyncOff=true;
                        } else if(outAsyncPmAck) {
                            // B1/B2: Admit standby worker whenever !pmTransitionClosing (even during
                            // kLifeStopping), or hand off to finalizeStopOffGate() once pmTransitionClosing.
                            if(pmOffPendingAcks && pmOffAckEpoch!=standbyEpoch) {
                                promotePmAcksLocked(pmOffPendingAcks,pmOffFromRegistry);
                            }
                            const bool workerAdmitted=admitStandbyWorkerLifeLocked(standbyGen,standbyEpoch,&enterStandbyCall);
                            if(workerAdmitted || pmTransitionClosing) {
                                pmOffAckEpoch=standbyEpoch;
                                pmOffFromRegistry|=inRegistryStop();
                                ++pmOffPendingAcks;
                                asyncAck=true;
                            }
                        } else {
                            (void)admitStandbyWorkerLifeLocked(standbyGen,standbyEpoch,&enterStandbyCall);
                        }
                    }
                }
            }
            if(lock) {
                if(notifyNow && &sheng_display_standby_notify)
                    sheng_display_standby_notify(true);
                IOLockUnlock(lock);
            }
            if(notifyNow) {
                BackendGuard guard(gBlankIntentLock);
                const uint64_t curAwakeEpoch=__atomic_load_n(&gAwakeStandbyEpoch,__ATOMIC_ACQUIRE);
                const bool pendingNow=gStandbyEntryPending;
                BackendGuard lguard(lifecycleLock);
                if(pmOffPendingAcks && (!pendingNow || pmOffAckEpoch!=curAwakeEpoch)) {
                    promotePmAcksLocked(pmOffPendingAcks,pmOffFromRegistry);
                }
            }
            enterAdmittedWorker(enterStandbyCall);
            scheduleOrFlushReadyPmAcks(callerFlushesReadyAcks);
            if(deferSyncOff && outDeferStandbyOff) {
                *outDeferStandbyOff=true;
                if(outCountedWaiter)*outCountedWaiter=countedWaiter;
                if(outOpGen)*outOpGen=standbyGen;
                if(outOpEpoch)*outOpEpoch=standbyEpoch;
            } else if(asyncAck && outAsyncPmAck) {
                *outAsyncPmAck=true;
            }
        } else if(ordinal==1) {
            panelPowerOff=false;
            IOLock *lock=standbyNotifyLock();
            if(!lock)return;
            IOLockLock(lock);
            bool isOwner=false;
            bool blanked=false;
            bool needOffGateWake=false;
            bool runDirectOffGateWake=false;
            bool asyncWakeAck=false;
            bool countedWakeWaiter=false;
            uint64_t notifyEpoch=0ull,wakeGen=0ull;
            thread_call_t enterWakeCall=nullptr;
            {
                BackendGuard guard(gBlankIntentLock);
                if(ownsBlankIntentLocked()) {
                    isOwner=true;
                    blanked=__atomic_load_n(&gPanelBlanked,__ATOMIC_ACQUIRE);
                    if(!blanked) {
                        __atomic_store_n(&native_legacy_panel_off,0u,__ATOMIC_RELEASE);
                        gBlankIntentStandbyOff=false;
                        gStandbyEntryPending=false;
                        __atomic_add_fetch(&gAwakeStandbyEpoch,1ull,__ATOMIC_ACQ_REL);
                        notifyEpoch=__atomic_add_fetch(&gBlankIntentEpoch,1ull,__ATOMIC_ACQ_REL);
                        wakeGen=__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE);
                        BackendGuard lguard(lifecycleLock);
                        if(pmOffPendingAcks) {
                            promotePmAcksLocked(pmOffPendingAcks,pmOffFromRegistry);
                        }
                        if(pmWakePendingAcks && pmWakeAckEpoch!=notifyEpoch) {
                            promotePmAcksLocked(pmWakePendingAcks,pmWakeFromRegistry);
                        }
                    } else {
                        notifyEpoch=__atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE);
                    }
                }
            }
            if(isOwner && !blanked) {
                standbyRequested=false;
                notifyWakeLocked();
                if(&sheng_display_standby_mmio_ready &&
                   (!&sheng_display_standby_wait_awake || !__atomic_load_n(&notifyOnlyWakePending,__ATOMIC_ACQUIRE))) {
                    (void)displayMmioReady();
                } else if(!systemSleepingNow()) {
                    if(&sheng_display_standby_wait_awake) {
                        if(allowSyncOffGate && outDeferSyncWake) {
                            BackendGuard lguard(lifecycleLock);
                            if(!pmTransitionClosing) {
                                __atomic_add_fetch(&pmWakeWaiters,1u,__ATOMIC_SEQ_CST);
                                countedWakeWaiter=true;
                                needOffGateWake=true;
                            } else {
                                displayAwakeConfirmed=false;
                            }
                        } else if(!outAsyncPmAck && canDispatchPmCallbacks()) {
                            // Direct off-gate call (e.g. host test): execute physical wake off-gate
                            // strictly AFTER releasing gStandbyNotifyLock.
                            runDirectOffGateWake=true;
                        } else {
                            // B6: Gated or reentrant PM-on ALWAYS offloads wait_awake() off-gate.
                            needOffGateWake=true;
                            displayAwakeConfirmed=false;
                            BackendGuard lguard(lifecycleLock);
                            const bool admitted=admitPmWakeWorkerLifeLocked(wakeGen,notifyEpoch,&enterWakeCall);
                            if(admitted && outAsyncPmAck) {
                                if(pmWakePendingAcks && pmWakeAckEpoch!=notifyEpoch) {
                                    promotePmAcksLocked(pmWakePendingAcks,pmWakeFromRegistry);
                                }
                                pmWakeAckEpoch=notifyEpoch;
                                pmWakeFromRegistry|=inRegistryStop();
                                ++pmWakePendingAcks;
                                asyncWakeAck=true;
                            }
                        }
                    } else {
                        bool physClosed=false;
                        {
                            BackendGuard guard(gBlankIntentLock);
                            physClosed=gPhysicalStandbyOff || gStandbyEntryPending || gBlankIntentStandbyOff;
                        }
                        displayAwakeConfirmed=!(&sheng_display_standby_notify && physClosed) && !systemSleepingNow() &&
                            (!&sheng_display_standby_clocks_gated || !sheng_display_standby_clocks_gated());
                    }
                } else {
                    displayAwakeConfirmed=false;
                }
            }
            IOLockUnlock(lock);
            enterAdmittedWorker(enterWakeCall);
            scheduleOrFlushReadyPmAcks(callerFlushesReadyAcks);
            if(!isOwner)return;
            if(runDirectOffGateWake) {
                completePmWakeOffGate(wakeGen,notifyEpoch);
                return;
            }
            if(needOffGateWake) {
                if(countedWakeWaiter && outDeferSyncWake) {
                    *outDeferSyncWake=true;
                    if(outCountedWaiter)*outCountedWaiter=true;
                    if(outOpGen)*outOpGen=wakeGen;
                    if(outOpEpoch)*outOpEpoch=notifyEpoch;
                    return;
                }
                if(asyncWakeAck && outAsyncPmAck) {
                    *outAsyncPmAck=true;
                    return;
                }
                // B5: Arm timer directly without re-entering ensurePendingConfirmArmed().
                armSuspendedConfirmPoll();
                return;
            }
            // Revalidate ownership and epoch after releasing gStandbyNotifyLock before continuation.
            {
                BackendGuard guard(gBlankIntentLock);
                if(!ownsBlankIntentLocked() || __atomic_load_n(&gBlankIntentEpoch,__ATOMIC_ACQUIRE)!=notifyEpoch)
                    return;
            }
            if(blanked) {
                if(!sleepReplaceActive && tryRetireSettledHeadLocked(false)) {
                    if(!isBlankIntentAuthorized())return;
                } else {
                    (void)prepareHeadForResume();
                    if(!isBlankIntentAuthorized())return;
                }
            }
            if(!sleepReplaceActive)resumeSuspendedConfirmation();
        }
    }
    IOReturn setPowerState(unsigned long ordinal,IOService *device) override {
        PmCallGuard pmGuard(this);
        if(!pmGuard.canUseLogicalPm)return IOMobileFramebufferLegacy::setPowerState(ordinal,device);
        if(ordinal>1 || !bootMapping){native_legacy_pm_observed(3,kIOReturnUnsupported,ordinal);return kIOReturnUnsupported;}
        native_legacy_pm_observed(3,kIOReturnSuccess,ordinal);
        ensurePmCalloutsAllocated();
        IOReturn status=IOMobileFramebufferLegacy::setPowerState(ordinal,device);
        if(status==kIOReturnSuccess) {
            IOWorkLoop *loop=getWorkLoop();
            const bool canSyncWaitOffGate=canDispatchPmCallbacks();
            struct Args {
                NativeLegacyDisplay *display;
                unsigned long ordinal;
                bool canSyncWaitOffGate;
                bool deferStandbyOff;
                bool asyncPmAck;
                bool countedWaiter;
                bool deferSyncWake;
                uint64_t opGen;
                uint64_t opEpoch;
            } args={this,ordinal,canSyncWaitOffGate,false,false,false,false,0ull,0ull};
            auto apply=[](OSObject *,void *a0,void *,void *,void *)->IOReturn {
                auto *a=static_cast<Args *>(a0);
                a->display->applyPowerStateLocked(a->ordinal,a->canSyncWaitOffGate,
                    &a->deferStandbyOff,&a->asyncPmAck,&a->countedWaiter,&a->deferSyncWake,
                    &a->opGen,&a->opEpoch,a->canSyncWaitOffGate);
                return kIOReturnSuccess;
            };
            if(loop)loop->runAction(apply,this,&args);
            else apply(this,&args,nullptr,nullptr,nullptr);
            if(canSyncWaitOffGate)flushReadyPmAcksOffGate();
            if(args.deferStandbyOff) {
                completeStandbyOffOffGate(args.opGen,args.opEpoch);
                if(args.countedWaiter)__atomic_sub_fetch(&pmOffWaiters,1u,__ATOMIC_SEQ_CST);
            } else if(args.deferSyncWake) {
                completePmWakeOffGate(args.opGen,args.opEpoch);
                if(args.countedWaiter)__atomic_sub_fetch(&pmWakeWaiters,1u,__ATOMIC_SEQ_CST);
            } else if(args.asyncPmAck) {
                status=kPmAsyncAckUs;
            }
        }
        native_legacy_pm_observed(4,status,ordinal);return status;
    }
    // The explicit offline system-client experiment publishes only the real
    // GOP mode. Unknown backend calls retain their stop-with-caller guards.
    void registerService(IOOptionBits options=0) override {
        unsigned enabled=0;PE_parse_boot_argn("offline-legacy-register",&enabled,sizeof(enabled));
        if(enabled!=1)native_legacy_backend_guard(84,this,__builtin_return_address(0));
        // Nothing in the family publishes IOMFBDisplayRefresh (its platform subclass does), and without it the render server keeps its own
        // 1/60 s heartbeat (int-210: refresh=0). Publish it before any client can find the display, only when vsync asks for more.
        unsigned hz=native_legacy_refresh_hz();
        if(primary && hz>60 && hz<=240)native_legacy_set_refresh_properties(this);
        {
            unsigned blCtrl=1;PE_parse_boot_argn("backlight-control",&blCtrl,sizeof(blCtrl));
            if(blCtrl!=0)setProperty("NativeSandboxGrantProcess","backboardd,WindowServer,corebrightnessd");
        }
        publishInitialLayerProperties();
        IOService::registerService(options);native_legacy_registration_observed(this);
    }
    bool isMainDisplay() override {return primary;}
#if defined(NATIVE_LEGACY_PROTECTION_BITS) && NATIVE_LEGACY_PROTECTION_BITS
    // IOMobileFramebuffer::protection_bits() defaults to 0x7, causing QuartzCore/WindowServer to allocate
    // CPU-unmappable protected IOSurfaces (base == NULL) during DolbyVision/protected playback and abort in
    // WSCompositeDestinationCreateWithMetalTexture. Advertise 0 (no Apple DCP hardware content protection).
    uint64_t protectionBits() override {return 0;}
#endif
    // The render server paces its display timer by the minimum refresh interval in IOMFBDisplayRefresh (int-209: no vsync client ever
    // registered, frames came every 16.7 ms), and the generic slot 301 fixes it at 1/60 s. With vsync=<Hz> it reports the panel's
    // own rate instead; the maximum interval and the step keep the original values. Words in 32.32 seconds, then their mach times.
    // The original maximum interval is 1/24 s (int-240), which offers the render server a 24 to vsync Hz range. The panel has no
    // variable refresh, so vsync-fixed=1 reports the maximum interval equal to the minimum: one fixed rate.
    bool getRefreshAttributes(uint64_t *words,bool fixed) override {
        if(!IOMobileFramebufferLegacy::getRefreshAttributes(words,fixed) || !words)return false;
        unsigned hz=native_legacy_refresh_hz();
        if(hz<=60 || hz>240)return true;
        unsigned locked=0;PE_parse_boot_argn("vsync-fixed",&locked,sizeof(locked));
        const uint64_t interval=(1ull<<32)/hz;
        uint64_t machTime=0;nanoseconds_to_absolutetime(interval*1000000000ull>>32,&machTime);
        words[0]=interval;words[1]=machTime;
        if(fixed || locked==1){words[2]=interval;words[3]=machTime;}
        native_legacy_vsync_observed(5,hz);
        return true;
    }
    // A swap the client submitted while the previous one was still on its way (transferred) is not kicked by the family again: without the
    // re-kick after each retirement it waited for the next submission (int-143: every offer came one frame late, a still screen showed the
    // previous frame until the user touched it again). A retirement inside a kick only asks the running kick to loop.
    bool kicking=false,rekick=false;
    void kickSwapQueue() override {
        armVsync();
        if(kicking){
            if(deferContinuationKick)parkPendingKickIfWork();
            else rekick=true;
            return;
        }
        kicking=true;
        do {
            rekick=false;
            kickOnce();
        } while(rekick && !transferred && !deferContinuationKick);
        kicking=false;
    }
    bool wakeForLayerSubmission(const OriginalLegacySwapRequest *request) {
        const bool wasSleeping=systemSleepingNow();
        const WakeStatus ws=waitDisplayAwake();
        if(ws==WakeStatus::Ready)return true;
        mlReleaseReservations();
        if(ws==WakeStatus::Deferred) {
            transferred=false;
            parkForDeferredWake(request);
        } else {
            failUnshownSwap(request,false,wasSleeping || systemSleepingNow());
        }
        return false;
    }
    // Multi-layer direct scanout execution path. Returns true when handled (flipped, blanked, deferred on fence,
    // or retired); returns false ONLY when a single BGRA/RGhA layer failed direct mapping and may safely use CPU/GPU fallback.
    bool kickOnceMultiLayer(const OriginalLegacySwapRequest *request,bool allowFastBlank=false) {
        if(!ml || !request)return false;
        if(sleepReplaceActive || (postWakeReplaceRequired && !allowFastBlank))return true;
        if(latchRequest){stat(5);return true;}
        const bool gpuBypass=gpuBypassNext || requestHasGpuBypass(request);
        auto retry=[&]() {
            mlReleaseReservations();
            releaseFenceForRequest(request);
            reslotSince(request,mach_absolute_time());
            if(reslotBudgetExpired(request)) {
                native_legacy_transfer_observed(kIOReturnNotReady,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return true;
            }
            transferred=false;
            pendingQueueKick=true;
            armBackendFlipRetry();
            return true;
        };
        // M-new-4 + M-new-7: Confirmed retirement supersedes adoption, expiry, and terminal failure,
        // including pre-promotion legacy requests that have no ValidatedPlan yet.
        if(requestHasConfirmedPendingRetire(request)) {
            retryConfirmedRetirement(request);
            return true;
        }
        if(requestHasTerminalFailure(request)) {
            failUnshownSwap(request,canTimerKickNow());
            return true;
        }
        ValidatedPlan plan={};
        if(!mlCopyValidatedPlan(request,&plan)) {
            if(!mlAdoptUnvalidatedSwap(request) || !mlCopyValidatedPlan(request,&plan)) {
                native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return true;
            }
        }
        if(plan.confirmedPendingRetire) {
            retryConfirmedRetirement(request);
            return true;
        }
        if(plan.terminalFailure) {
            failUnshownSwap(request,canTimerKickNow());
            return true;
        }
        if(reslotBudgetExpired(request))return retry();
        const uint8_t halfCopyTr=configuredHalfCopyTransfer(halfOfferFormat());
        // When downgraded to single-layer copy fallback (no active backend or ML composition),
        // reject incompatible, transfer-mismatched, or inherited-layer plans BEFORE hardware-state
        // reconstruction could collapse an inherited active layer against empty ml->curLayerState
        // (or discard a copied GOP desktop via a background-only update) into a blank.
        const bool downgradedCopy=!backendStartDeferred && !backendActive && !__atomic_load_n(&ml->active,__ATOMIC_ACQUIRE);
        if(downgradedCopy && (plan.incompatible || !mlPlanCopyRepresentable(plan,true,halfCopyTr,ml->gopHasCopiedDesktop))) {
            native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
            failUnshownSwap(request,canTimerKickNow());
            return true;
        }
        // A cursor plus a background cannot replace a desktop even when a
        // successor display has no local record of the previous owner's slots.
        bool fullReplacement=plan.bgUpdated && plan.layers[0].updated;
        if(!plan.bgUpdated)plan.background=ml->curBackground;
        plan.activeMask=0u;
        for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
            if(!plan.layers[l].updated) {
                const LayerCurState &cur=ml->curLayerState[l];
                if(!cur.active && ml->shownSlots[l]>=0) {
                    // The inherited slot is live but its layout was unverifiable.
                    failUnshownSwap(request,canTimerKickNow());
                    return true;
                }
                if(cur.active)fullReplacement=false;
                plan.layers[l].active=cur.active;
                plan.layers[l].format=cur.format;
                plan.layers[l].transfer=cur.transfer;
                plan.layers[l].stride=cur.stride;
                plan.layers[l].geom=cur.geom;
                plan.layers[l].video=cur.video;
                plan.layers[l].ubwc=cur.ubwc;
                plan.layers[l].scaled=cur.active && cur.geom.scaled();
                plan.layers[l].surface=nullptr;
            }
            if(plan.layers[l].active) {
                plan.activeMask|=(1u<<l);
                if(!plan.layers[l].surface)fullReplacement=false;
            }
        }
        // Before GOP, the loop above excludes any inherited live layer.
        // After GOP there are no such layers. A new desktop can use fewer
        // planes, but it must supply the entire base and its own background.
        // A blank has no base to prove coverage, so require explicit disables.
        if(fullReplacement && plan.activeMask) {
            uint32_t w=0,h=0;getDisplayDimensions(&w,&h);
            const auto &base=plan.layers[0];
            const auto &g=base.geom;
            fullReplacement=base.active && !g.dx && !g.dy && g.dw==w && g.dh==h;
        }
        if(ml->recoveryNeedsFullFrame && (!fullReplacement || (!plan.activeMask && !mlSuppliesRequiredUpdates(plan)))) {
            failUnshownSwap(request,canTimerKickNow());
            return true;
        }
        if(presentNotDue(request))return true;
        plan.blank=(plan.activeMask==0u);
        // M3: Protect a copied GOP desktop from BOTH background-only blanks AND cursor-only/non-layer-0
        // compositions regardless of backend activation or deferral state; explicit layer-0 disable still blanks.
        if(ml->gopHasCopiedDesktop && !plan.layers[0].updated && !plan.layers[0].active) {
            native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
            failUnshownSwap(request,canTimerKickNow());
            return true;
        }
        auto blackBoot=[&](bool recovery) {
            PE_Video blank={};
            uint32_t bw=0,bh=0;getDisplayDimensions(&bw,&bh);
            const uint64_t blankLength=uint64_t(bw)*bh*4;
            if(PE_current_console(&blank) || blank.v_baseAddr!=bootMapping->getPhysicalAddress() ||
               blank.v_width!=bw || blank.v_height!=bh || blank.v_depth!=32 || blank.v_rotate ||
               !native_legacy_surface_bounds(bw,bh,blank.v_rowBytes,bootMapping->getLength(),bootMapping->getLength())) {
                native_legacy_transfer_observed(kIOReturnNotReady,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return true;
            }
            BootWrite write;
            if(!beginBootWrite(write))return true;
            const bool alreadyBlankInStandby=standbyRequested && bootPreFilledBlack && bootScanoutCurrent();
            if(!alreadyBlankInStandby && postWakeReplaceRequired) {
                write.release();
                if(!panelPowerOff && standbyRequested) {
                    standbyRequested=false;
                    notifyStandbyLocked(false);
                }
                parkPendingKickIfWork();
                ensureRecoveryTimerArmedLocked();
                return true;
            }
            if(!alreadyBlankInStandby && !native_legacy_prepare_scanout()) {
                native_legacy_transfer_observed(kIOReturnNotReady,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return true;
            }
            if(!bootPreFilledBlack) {
                if(!isBlankIntentAuthorized()){write.release();failUnshownSwap(request,false);return true;}
                if(!native_legacy_fill_pixels(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),
                    bootMapping->getLength(),blank.v_rowBytes,bw,bh,0xff000000U)) {
                    native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
                    failUnshownSwap(request,canTimerKickNow());
                    return true;
                }
                __asm__ volatile("dsb sy" ::: "memory");
                recordBootWrite();
                bootPreFilledBlack=true;
                shadowValid=false;
            }
            if(!alreadyBlankInStandby) {
                if(!bootCallerResuming) {
                    const bool wasSleeping=systemSleepingNow();
                    const WakeStatus ws=waitDisplayAwake();
                    if(ws==WakeStatus::Deferred) {
                        write.release();
                        transferred=false;
                        parkForDeferredWake(request);
                        return true;
                    }
                    if(ws!=WakeStatus::Ready) {
                        const bool sleepCancel=wasSleeping || systemSleepingNow();
                        if(!recovery && sleepCancel)
                            __atomic_fetch_add(&native_legacy_sleep_stats[6],1ull,__ATOMIC_RELAXED);
                        failUnshownSwap(request,false,recovery && sleepCancel);
                        return true;
                    }
                }
                // blank(true) detaches fetches. A later copy requires the actual GOP route.
                const BootTransition bt=directToBoot(request,recovery?BootCaller::Recovery:BootCaller::Blank,captureWakeDisplayCycle());
                if(bt==BootTransition::Deferred){transferred=true;return true;}
                if(bt==BootTransition::Failed){failUnshownSwap(request,canTimerKickNow());return true;}
            }
            if(!bootWriteCurrent()){failUnshownSwap(request,canTimerKickNow());return true;}
            hasBackendLayout=false;
            if(recovery) {
                write.release();
                return retry();
            }
            // An explicit full blank can reuse the already confirmed GOP.
            ml->recoveryNeedsFullFrame=false;
            __atomic_store_n(&ml->requiredUpdates,0u,__ATOMIC_RELEASE);
            mlSetGopHasCopiedDesktop(false);
            noteScanTaken(request,&scanBlank);
            shadowValid=false;
            transferred=true;
            native_legacy_frame_observed(1,0,0,0,0,0);
            stat(8);note(8,-1,request);
            native_legacy_transfer_observed(kIOReturnSuccess,request,blankLength);
            finishTransfer(request,false,mach_absolute_time());
            mlSyncValidatedState();
            reconcileBlankStandbyAfter(request);
            return true;
        };
        if(postWakeReplaceRequired && allowFastBlank) {
            if(!(plan.blank && (plan.background & 0x00ffffffu)==0u &&
                 standbyRequested && bootPreFilledBlack && bootScanoutCurrent())) {
                if(!panelPowerOff && standbyRequested) {
                    standbyRequested=false;
                    notifyStandbyLocked(false);
                }
                parkPendingKickIfWork();
                ensureRecoveryTimerArmedLocked();
                return true;
            }
            return blackBoot(false);
        }
        if(plan.blank && (plan.background & 0x00ffffffu)==0u)return blackBoot(false);
        if(!gpuBypass && !native_legacy_prepare_scanout())return retry();
        // Resolve activation before selecting mappings or taking any producer targets.
        refreshFrameBackend();
        if(backendStartDeferred && !displayMmioReady()) {
            const bool wasSleeping=systemSleepingNow();
            const WakeStatus ws=waitDisplayAwake();
            if(ws==WakeStatus::Deferred) {
                transferred=false;
                parkForDeferredWake(request);
                return true;
            }
            if(ws!=WakeStatus::Ready) {
                const bool sleepCancel=wasSleeping || systemSleepingNow();
                failUnshownSwap(request,false,sleepCancel);
                return true;
            }
            refreshFrameBackend();
        }
        if(backendStartDeferred || !backendActive ||
           backendStartedGen!=__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE)) {
            // M-new-5 + M9: When no usable backend exists and ML execution has been downgraded to
            // single-layer fallback (ml->active == false), route ONLY plans representable by the
            // black-background single-layer copy path to kickOnce(), and fail unrepresentable plans
            // (such as non-black backgrounds or multi-layer compositions) cleanly as unshown.
            if(!backendStartDeferred && !backendActive && !__atomic_load_n(&ml->active,__ATOMIC_ACQUIRE)) {
                if(!plan.incompatible && !plan.blank && mlPlanCopyRepresentable(plan,true,halfCopyTr,ml->gopHasCopiedDesktop))return false;
                native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return true;
            }
            return retry();
        }
        if(plan.incompatible || !mlSupportsPlan(plan)) {
            native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
            failUnshownSwap(request,canTimerKickNow());
            return true;
        }
        int slots[native_dpu::kMaxLayers]={-1,-1,-1,-1};
        unsigned activeCount=0u;
        native_dpu::LayerDesc descs[native_dpu::kMaxLayers]={};
        bool ok=true;
        bool invalidLayout=false,retiringBlocked=false;
        ml->allocatingSlotMask=0u;
        for(unsigned l=0;l<native_dpu::kMaxLayers && ok;++l) {
            if(!plan.layers[l].active)continue;
            if(!plan.layers[l].updated) {
                const int prev=ml->shownSlots[l];
                if(prev<0 || unsigned(prev)>=MultiLayerState::kMaxSlots || !ml->slots[prev].surface) {
                    ok=false;break;
                }
                // Reuse the shown IOSurface, but resolve its backing again after a
                // provider change. The old mapping remains pinned until latch.
                plan.layers[l].surface=ml->slots[prev].surface;
                if(!plan.layers[l].video.enabled())
                    plan.layers[l].stride=uint32_t(nativeSurfaceStride(plan.layers[l].surface));
            }
            OSObject *surf=plan.layers[l].surface;
            IOMemoryDescriptor *mem=surf?native_legacy_surface_descriptor(surf):nullptr;
            if(!surf || !mem || !mem->metaCast("IOMemoryDescriptor")){invalidLayout=true;ok=false;break;}
            const auto &g=plan.layers[l].geom;
            const bool isVid=plan.layers[l].video.enabled();
            noteSurface(surf,mem);
            native_dpu::LayerDesc &ld=descs[l];
            ld.active=true;
            ld.format=plan.layers[l].format;
            ld.transfer=plan.layers[l].transfer;
            ld.geom=g;
            ld.video=plan.layers[l].video;
            ld.stride=plan.layers[l].stride;
            const int s=directSlot(surf,mem,g.sx+g.sw,g.sy+g.sh,isVid,&ld);
            if(s<0) {
                retiringBlocked=s==kRetiringSlotsFull;
                invalidLayout=s==kInvalidLayerLayout || (!retiringBlocked && !linearExtentValid(surf,mem->getLength(),ld));
                ok=false;break;
            }
            slots[l]=s;
            ml->allocatingSlotMask|=(1u<<unsigned(s));
            const DirectSlot &ds=ml->slots[s];
            ld.iova=ds.iova;
            const bool pitchOk=ds.compMemory?(plan.layers[l].stride<=ds.ubwc.pixelPitch):(plan.layers[l].stride==ds.ubwc.pixelPitch);
            const bool useUbwc=!isVid && ds.ubwc.active && pitchOk &&
                               validUbwcCoverage(ds.ubwc,g.sx+g.sw,g.sy+g.sh);
            if(ds.ubwc.active && !useUbwc){invalidLayout=true;ok=false;break;}
            ld.ubwc=useUbwc?ds.ubwc:native_dpu::UbwcInfo{};
            if(useUbwc)ld.stride=ds.ubwc.pixelPitch;
            if(!layerExtentValid(ds,ld)){invalidLayout=true;ok=false;break;}
            ld.mrEligible=!isVid && !ld.ubwc.active && !g.scaled() &&
                          ld.format!=native_dpu::kFmtRgba16f && ld.transfer==0u;
            ld.surface={ds.physical,ds.midPhysical,ds.lastPhysical,ds.iova,ds.pages,ds.mapGen,ds.anchorPhysical};
            ++activeCount;
        }
        ml->allocatingSlotMask=0u;
        if(!ok) {
            mlReleaseReservations();
            releaseFenceForRequest(request);
            native_legacy_direct[7]=native_legacy_direct[7]+1;
            if(invalidLayout) {
                native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return true;
            }
            if(retiringBlocked) {
                // A GOP latch releases every shown layer and its background.
                // Only a self-contained request can be replayed afterwards.
                if(!fullReplacement) {
                    failUnshownSwap(request,canTimerKickNow());
                    return true;
                }
                reslotSince(request,mach_absolute_time());
                if(reslotBudgetExpired(request))return retry();
                return blackBoot(true);
            }
            if(!plan.blank && mlPlanCopyRepresentable(plan,true,halfCopyTr,ml->gopHasCopiedDesktop))return false;
            return retry();
        }
        if(activeCount) {
            uint32_t resMask=0u;
            uint64_t anchors[kProtectedScanoutSlots]={},physicals[kProtectedScanoutSlots]={};
            native_dpu::SurfaceKey prepKeys[native_dpu::kMaxLayers]={};
            unsigned prepCount=0u;
            for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
                auto &mapping=ml->fenceMappings[l];
                if(slots[l]<0) {
                    if(mapping.memory)releaseFenceForRequest(request);
                    mapping={};
                    continue;
                }
                const unsigned k=unsigned(slots[l]);
                const auto &ds=ml->slots[k];
                if(!mapping.matches(ds))releaseFenceForRequest(request);
                mapping={ds.memory,ds.compMemory,ds.physical,ds.mapGen,ds.mappedBackendGen,ds.mappedActivationSeq};
                resMask|=1u<<k;
                anchors[k]=ds.anchorPhysical;
                physicals[k]=ds.physical;
                if(plan.layers[l].updated && !descs[l].video.enabled() &&
                   (descs[l].geom.scaled() || ds.compMemory))prepKeys[prepCount++]=descs[l].surface;
            }
            if(!reserveScanoutMask(displayId,resMask,anchors,physicals))return retry();
            ml->reservedSlotMask=resMask;
            {
                const ActiveDpuBackend b=loadActiveDpuBackend();
                if(!b.ops || b.gen!=backendStartedGen)return retry();
                if(nativeDpuBackendHasV2(b.ops) && b.ops->reserveScanout) {
                    b.ops->reserveScanout(b.ops->context,prepCount?prepKeys:nullptr,prepCount);
                    ml->reservedBackendGen=prepCount?b.gen:0ull;
                }
            }
            if(!gpuWroteLayers(request,slots,native_dpu::kMaxLayers,&pendingE1)) {
                transferred=true;
                return true;
            }
        }
        if(!wakeForLayerSubmission(request))return true;
        const ActiveDpuBackend b=loadActiveDpuBackend();
        if(!b.ops || b.gen!=backendStartedGen)return retry();
        const uint64_t mlSubmitWakeCycle=(!panelPowerOff && !__atomic_load_n(&gPanelBlanked,__ATOMIC_ACQUIRE))?captureWakeDisplayCycle():0ull;
        if(directBoot && b.ops->blank) {
            hasBackendLayout=false;
            (void)b.ops->blank(b.ops->context,false);
        }
        ml->pendingHasCounter=false;
        ml->pendingStartCounter=0u;
        bool armedVblankForCounter=false;
        if(nativeDpuBackendHasV2(b.ops) && b.ops->frameCounter) {
            if(backendActive)armedVblankForCounter=armVblankFor(vblankRegistration(),true);
            const uint32_t fc=b.ops->frameCounter(b.ops->context);
            if(fc){ml->pendingStartCounter=fc;ml->pendingHasCounter=true;}
        }
        if((activeCount && !layerMappingsCurrent(slots,descs)) ||
           !flipLayers(b,descs,activeCount?ml->maxLayers:0u,plan.background,request,slots)) {
            ml->pendingHasCounter=false;
            ml->pendingStartCounter=0u;
            if(armedVblankForCounter && !vsyncWanted() && !latchRequest && !timedKickDeferred &&
               !backendBootConfirmPending && !backendFlipDeferred) {
                (void)armVblankFor(vblankRegistration(),false);
            }
            return retry();
        }

        directBoot=false;
        bootPreFilledBlack=false;
        confirmedBootWakeCycle=0ull;
        const IOInterruptState layerStateLock=mlLock();
        for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
            ml->pendingSlots[l]=slots[l];
            if(slots[l]>=0)submittedAt[slots[l]]=slotSubmission;
            if(descs[l].active) {
                ml->nextLayerState[l]={true,descs[l].format,descs[l].transfer,descs[l].stride,
                                       descs[l].geom,descs[l].video,descs[l].ubwc};
            } else ml->nextLayerState[l]={};
        }
        ml->nextBackground=plan.background;
        mlUnlock(layerStateLock);
        ml->pendingActiveCount=activeCount;
        ml->pendingFullReplacement=fullReplacement;
        pendingSlot=slots[0];
        latchSubmitWakeCycle=mlSubmitWakeCycle;
        latchUsedBackend=lastFlipUsedBackend;
        latchBackendGen=lastFlipBackendGen;
        latchRequest=request;transferred=true;
        latchStart=mach_absolute_time();
        if(activeCount)mlReleaseReservations();
        else publishProtectedScanoutState();
        const void *scanPage=slots[0]>=0?static_cast<const void *>(ml->slots[slots[0]].memory):&scanBlank;
        noteScanTaken(request,scanPage);
        native_legacy_swap_stage(1);
        native_legacy_direct[0]=native_legacy_direct[0]+1;
        if(activeCount)countFormat(5);
        stat(9);note(4,slots[0],request);noteFlipDelay(request);
        shadowValid=false;
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
        if(activateOnlyPendingSwap(request))ml->activeRequest=request;
#endif
        armLatchTimer(true);
        return true;
    }
    void kickOnce() {
        unsigned enabled=0;PE_parse_boot_argn("offline-legacy-transfer",&enabled,sizeof(enabled));
        stat(1);
        if(enabled!=1 || !logicalPmReady() || !bootMapping || !primary){stat(3);return;}
        if(!isBlankIntentAuthorized()){stat(3);return;}
        if(!producerReady || !fenceTimer){parkPendingKickIfWork();stat(2);return;}
        if(sleepReplaceActive){stat(2);return;}
        // Retire an already-confirmed or terminally-failed head ahead of standby wake and
        // post-wake replacement whenever no active hardware operation blocks retirement.
        if(!bootCallerResuming && !transferred && tryRetireSettledHeadLocked(canTimerKickNow()))return;
        if(postWakeReplaceRequired) {
            bool fastBlank=false;
            if(!panelPowerOff && !stagedRequest && __atomic_load_n(&gPanelBlanked,__ATOMIC_ACQUIRE) && standbyRequested &&
               !displayMmioReady() && !transferred && prepareHeadForResume(&fastBlank,false) && fastBlank) {
                const OriginalLegacySwapRequest *req=pendingSwapRequest();
                if(ml) {
                    if(req && kickOnceMultiLayer(req,true))return;
                }
                // !ml fast-blank proceeds below through alreadyBlankInStandby without waking.
            } else if(!panelPowerOff && displayMmioReady()) {
                if(stepPostWakeReplaceLocked() || postWakeReplaceRequired){ensureRecoveryTimerArmedLocked();stat(2);return;}
            } else {
                ensureRecoveryTimerArmedLocked();
                parkPendingKickIfWork();
                stat(2);return;
            }
        }
        if(ml && transferred && !latchRequest && !gpuRequest && !fenceFor && !stagedRequest &&
           !backendFlipDeferred && !backendBootConfirmPending && !snapshotPin.hasDeferredRetire()) {
            transferred=false;
        }
        if(transferred) {
            if(!ml && gopDirectPipeline && directOn && latchRequest && !stagedRequest) {
                tryStageNext();
                return;
            }
            stat(2);return;
        }
        if(!bootCallerResuming && (panelPowerOff || standbyRequested || (pendingQueueKick && !canTimerKickNow()))) {
            if(tryRetireSettledHeadLocked(canTimerKickNow()))return;
            bool fastBlank=false;
            const bool canProceed=!panelPowerOff && prepareHeadForResume(&fastBlank,false) &&
                                  (fastBlank || !pendingQueueKick || canTimerKickNow());
            if(!canProceed) {
                parkPendingKickIfWork();
                stat(2);return;
            }
        }
        if(pendingQueueKick && canTimerKickNow())pendingQueueKick=false;
        const OriginalLegacySwapRequest *request=pendingSwapRequest();
        if(!request){stat(4);return;}
        if(!isValidated(request)) {
            if(!ml){
                stat(4);
                if(reslotBudgetExpired(request) || sleepParkExpired(request)) {
                    native_legacy_transfer_observed(kIOReturnNotReady,request,0);
                    failUnshownSwap(request,canTimerKickNow());
                }
                return;
            }
            if(requestHasConfirmedPendingRetire(request)) {
                retryConfirmedRetirement(request);
                return;
            }
            if(requestHasTerminalFailure(request)) {
                failUnshownSwap(request,canTimerKickNow());
                return;
            }
            if(!mlAdoptUnvalidatedSwap(request)) {
                stat(4);
                native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return;
            }
        } else if(!ml) {
            markLegacyObservedQueued(request);
        }
        if(!ml && requestHasConfirmedPendingRetire(request)) {
            retryConfirmedRetirement(request);
            return;
        }
        if(!ml && requestHasTerminalFailure(request)) {
            failUnshownSwap(request,canTimerKickNow());
            return;
        }
        if(!ml && presentNotDue(request))return;
        if(ml && kickOnceMultiLayer(request))return;
        const uint64_t copySubmitWakeCycle=(!panelPowerOff && !__atomic_load_n(&gPanelBlanked,__ATOMIC_ACQUIRE))?captureWakeDisplayCycle():0ull;
        // This bounded first-frame transfer preserves the original queue's
        // resource ownership. Separately gated retirement follows the copy;
        // neither path signals a hardware fence, announces a vblank or
        // claims general producer synchronization.
        // The owned GPU instrument completes its work before submission.
        // The separate original software-renderer experiment uses completed
        // synchronous CPU surfaces, with no GPU or display fence fabricated.
        OSObject *surface=nullptr;
        memcpy(&surface,reinterpret_cast<const unsigned char *>(request)+kRequestSurfaces,sizeof(surface));
        if(!surface) {
            // Validated blank swap (all layers disabled over black): solid-fill the actual GOP.
            PE_Video blank={};
            uint32_t bw=0,bh=0;getDisplayDimensions(&bw,&bh);
            uint64_t blankLength=(uint64_t)bw*bh*4;
            if(PE_current_console(&blank) || blank.v_baseAddr!=bootMapping->getPhysicalAddress() ||
               blank.v_width!=bw || blank.v_height!=bh || blank.v_depth!=32 || blank.v_rotate ||
               !native_legacy_surface_bounds(bw,bh,blank.v_rowBytes,bootMapping->getLength(),bootMapping->getLength())) {
                native_legacy_transfer_observed(kIOReturnNotReady,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return;
            }
            BootWrite write;
            if(!beginBootWrite(write))return;
            const bool alreadyBlankInStandby=standbyRequested && bootScanoutCurrent() && bootPreFilledBlack;
            if(!alreadyBlankInStandby && postWakeReplaceRequired) {
                write.release();
                if(!panelPowerOff && standbyRequested) {
                    standbyRequested=false;
                    notifyStandbyLocked(false);
                }
                parkPendingKickIfWork();
                ensureRecoveryTimerArmedLocked();
                return;
            }
            if(!alreadyBlankInStandby && !native_legacy_prepare_scanout()) {
                native_legacy_transfer_observed(kIOReturnNotReady,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return;
            }
            if(!alreadyBlankInStandby) {
                if(directOn && !bootScanoutCurrent() && !backendBootConfirmPending && !backendFlipDeferred && !bootPreFilledBlack) {
                    if(!isBlankIntentAuthorized()){write.release();failUnshownSwap(request,false);return;}
                    // Pre-fill boot DRAM with black before submitting the boot flip so stale boot pixels are never scanned.
                    if(!native_legacy_fill_pixels(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),
                        bootMapping->getLength(),blank.v_rowBytes,bw,bh,0xff000000U)) {
                        native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
                        failUnshownSwap(request,canTimerKickNow());
                        return;
                    }
                    __asm__ volatile("dsb sy" ::: "memory");
                    recordBootWrite();
                    bootPreFilledBlack=true;
                    shadowValid=false;
                }
                const bool wasSleeping=systemSleepingNow();
                const WakeStatus ws=waitDisplayAwake();
                if(ws==WakeStatus::Deferred) {
                    write.release();
                    transferred=false;
                    parkForDeferredWake(request);
                    return;
                }
                if(ws!=WakeStatus::Ready) {
                    const bool sleepCancel=wasSleeping || systemSleepingNow();
                    if(sleepCancel)
                        __atomic_fetch_add(&native_legacy_sleep_stats[6],1ull,__ATOMIC_RELAXED);
                    failUnshownSwap(request,false,false);
                    return;
                }
                const BootTransition bt=directToBoot(request,BootCaller::Blank,captureWakeDisplayCycle());
                if(bt==BootTransition::Deferred) {
                    // Backend busy or awaiting boot latch: blank swap waits, unretired, on latchTimer.
                    transferred=true;
                    return;
                }
                if(bt==BootTransition::Failed) {
                    failUnshownSwap(request,canTimerKickNow());
                    return;
                }
            }
            if(!bootWriteCurrent()){failUnshownSwap(request,canTimerKickNow());return;}
            noteScanTaken(request,&scanBlank);
            if(!bootPreFilledBlack) {
                if(!isBlankIntentAuthorized()){write.release();failUnshownSwap(request,false);return;}
                if(!native_legacy_fill_pixels(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),
                    bootMapping->getLength(),blank.v_rowBytes,bw,bh,0xff000000U)) {
                    native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
                    failUnshownSwap(request,canTimerKickNow());
                    return;
                }
                __asm__ volatile("dsb sy" ::: "memory");
                recordBootWrite();
                bootPreFilledBlack=true;
                shadowValid=false;
                if(!bootWriteCurrent()){failUnshownSwap(request,canTimerKickNow());return;}
            }
            mlSetGopHasCopiedDesktop(false);
            transferred=true;
            native_legacy_frame_observed(1,0,0,0,0,0);
            stat(8);note(8,-1,request);
            {const uint32_t colors[4]={0xff000000U,0,0,0};const uint64_t counts[4]={(uint64_t)bw*bh,0,0,0};native_legacy_frame_colors_observed(colors,counts,0);}
            native_legacy_transfer_observed(kIOReturnSuccess,request,blankLength);
            finishTransfer(request,false,mach_absolute_time());
            reconcileBlankStandbyAfter(request);
            return;
        }
        if(!surface->metaCast("IOSurface")) {
            native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
            failUnshownSwap(request,canTimerKickNow());
            return;
        }
        IOMemoryDescriptor *memory=native_legacy_surface_descriptor(surface);
        PE_Video video={};
        uint32_t width=0,height=0;getDisplayDimensions(&width,&height);
        uint32_t srcRect[4]={},dstRect[4]={};
        memcpy(srcRect,reinterpret_cast<const unsigned char *>(request)+kRequestRect0,sizeof(srcRect));
        memcpy(dstRect,reinterpret_cast<const unsigned char *>(request)+kRequestRect1,sizeof(dstRect));
        const uint64_t surfW=native_legacy_surface_width(surface),surfH=native_legacy_surface_height(surface);
        const uint32_t format=native_legacy_surface_format(surface),planes=native_legacy_surface_planes(surface);
        const bool half=nativeHalf(format,planes);
        const uint32_t bpp=half?8u:4u;
        uint64_t length=(uint64_t)width*height*4;
        uint64_t sourceStride=nativeSurfaceStride(surface);
        uint64_t allocation=native_legacy_surface_allocation(surface);
        if(gpuBypassNext){gpuBypassNext=false;setRequestGpuBypass(request,true);}
        const bool gpuBypass=requestHasGpuBypass(request);
        auto handleCpuPrepFailure=[&](IOReturn status,bool transient) {
            native_legacy_transfer_observed(status,request,0);
            if(transient) {
                reslotSince(request,mach_absolute_time());
                if(!reslotBudgetExpired(request)) {
                    untake(request);
                    if(gpuBypass)setRequestGpuBypass(request,true);
                    parkPendingKickIfWork();
                    armBackendFlipRetry();
                    return;
                }
            }
            failUnshownSwap(request,canTimerKickNow());
        };
        if(!memory || !memory->metaCast("IOMemoryDescriptor") ||
           !nativeScanoutFormat(format,planes) ||
           !native_legacy_rect_in_bounds(srcRect,surfW,surfH) ||
           !native_legacy_rect_in_bounds(dstRect,width,height) ||
           !native_legacy_surface_bounds_bpp(srcRect[0]+srcRect[2],srcRect[1]+srcRect[3],bpp,sourceStride,allocation,memory->getLength()) ||
           PE_current_console(&video) || video.v_baseAddr!=bootMapping->getPhysicalAddress() ||
           video.v_width!=width || video.v_height!=height || video.v_depth!=32 || video.v_rotate ||
           !native_legacy_surface_bounds(width,height,video.v_rowBytes,bootMapping->getLength(),bootMapping->getLength())) {
            handleCpuPrepFailure(kIOReturnNotReady,false);return;
        }
        const bool nativeFull=native_legacy_is_full_rect(srcRect,width,height) &&
            native_legacy_is_full_rect(dstRect,width,height) && surfW>=width && surfH>=height;
        // The diagnostic renderer repaints the page over the scanout until it is told the system owns the display; the GPU path needs that as much
        // as the CPU copy (int-093: accepted swaps were GPU-copied under a page that kept drawing).
        if(!gpuBypass) {
            if(!native_legacy_prepare_scanout()) {handleCpuPrepFailure(kIOReturnNotReady,true);return;}
        }
        noteSurface(surface,memory);
        bool cpuSourceFenced=false;
        if(nativeFull && directOn && !half && !gpuBypass && latchRequest)stat(5);
        if(phase1) {
            Phase1Write update;
            if(obsGet(5)!=sourceStride) {
                if(obsGet(5))obsInc(9);
                obsSet(5,sourceStride);
            }
            obsSet(6,format);obsSet(7,planes);
        }
        if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
        const bool legacyDispatch=!ml;
        const bool mlActiveBeforeRefresh=ml && __atomic_load_n(&ml->active,__ATOMIC_ACQUIRE);
        refreshFrameBackend();
        if((legacyDispatch && ml) || (!mlActiveBeforeRefresh && ml && __atomic_load_n(&ml->active,__ATOMIC_ACQUIRE))){untake(request);releaseFenceForRequest(request);kickSwapQueue();return;}
        if(!ml && nativeFull && directOn && !half && !gpuBypass && !latchRequest && !backendFlipDeferred && !backendBootConfirmPending) {
            // A boot latch can free every slot. Finish the copy that requested
            // it against the original descriptor before mapping the next frame.
            int slot=bootCallerResuming?-1:directSlot(surface,memory);
            if(slot==kInvalidLayerLayout) {
                native_legacy_direct[7]=native_legacy_direct[7]+1;
                native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return;
            }
            // R12-B5: When directSlot() fails (-1), fence cpuSource=memory so backend-only fence
            // configs cannot take the CPU-only shortcut before falling through to CPU copy.
            if(!gpuWrote(request,slot>=0?&directSlots[slot]:nullptr,&pendingE1,slot>=0?nullptr:memory)) {transferred=true;return;}
            if(slot<0)cpuSourceFenced=true;
            if(slot>=0) {
                const bool wasSleeping=systemSleepingNow();
                const WakeStatus ws=waitDisplayAwake();
                if(ws==WakeStatus::Deferred) {
                    transferred=false;
                    parkForDeferredWake(request);
                    return;
                }
                if(ws!=WakeStatus::Ready) {
                    const bool sleepCancel=wasSleeping || systemSleepingNow();
                    failUnshownSwap(request,false,sleepCancel);
                    return;
                }
                if(backendStartDeferred && displayMmioReady() &&
                   ensureBackendStarted()==BackendStartStatus::Active) {
                    if(ml){releaseFenceForRequest(request);kickSwapQueue();return;}
                    const IOMemoryDescriptor *prevMem=directSlots[slot].compMemory?directSlots[slot].compMemory:directSlots[slot].memory;
                    const uint64_t prevPhys=directSlots[slot].physical;
                    const uint64_t prevMapGen=directSlots[slot].mapGen;
                    const int reslot=directSlot(surface,memory);
                    if(reslot<0) {
                        // Remapping failed (and may have cleared the previous slot): never submit a cleared slot.
                        failUnshownSwap(request,canTimerKickNow());
                        return;
                    }
                    slot=reslot;
                    const IOMemoryDescriptor *newMem=directSlots[slot].compMemory?directSlots[slot].compMemory:directSlots[slot].memory;
                    if(newMem!=prevMem || directSlots[slot].physical!=prevPhys || directSlots[slot].mapGen!=prevMapGen || directSlots[slot].ubwc.active) {
                        if(!gpuWrote(request,&directSlots[slot],&pendingE1)){transferred=true;return;}
                    }
                }
                if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
                auto captureDirectDiag=[&](int sIdx) {
                    if(!phase1)return;
                    bool obs5Valid=false, readErr=false;
                    pendingContentHash=0;pendingObs5FrameId=0;
                    if(!directSlots[sIdx].ubwc.active && fenceBackendGen==__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE)) {
                        sampleSurfaceDigest(directSlots[sIdx].memory, sourceStride, width, height,
                                            &pendingContentHash, &pendingObs5FrameId, &obs5Valid, &readErr);
                    }
                    pendingDigestFlags = (uint8_t)((readErr ? (1u << 4) : 0u) | (obs5Valid ? (1u << 5) : 0u));
                    pendingFlipSubmitUs = nowUs();
                    pendingFenceWaitUs = lastFenceWaitUs;
                };
                captureDirectDiag(slot);
                noteScanTaken(request,directSlots[slot].memory);
                native_legacy_swap_stage(1);
                // R11-I5: Enforce submission deadline after digest/fence work, immediately before flip.
                if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
                const FlipOutcome outcome=flip(directSlots[slot].iova,uint32_t(sourceStride),&directSlots[slot],request,BootCaller::None,0ull,copySubmitWakeCycle);
                if(outcome==FlipOutcome::NeedsReslot) {
                    untake(request);
                    if(ml){releaseFenceForRequest(request);kickSwapQueue();return;}
                    const int reslot=directSlot(surface,memory);
                    if(reslot<0){failUnshownSwap(request,canTimerKickNow());return;}
                    slot=reslot;
                    if(!gpuWrote(request,&directSlots[slot],&pendingE1)){transferred=true;return;}
                    if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
                    captureDirectDiag(slot);
                    noteScanTaken(request,directSlots[slot].memory);
                    if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
                    const FlipOutcome o2=flip(directSlots[slot].iova,uint32_t(sourceStride),&directSlots[slot],request,BootCaller::None,0ull,copySubmitWakeCycle);
                    if(o2==FlipOutcome::Busy){deferBackendFlip(request,slot,uint32_t(sourceStride),copySubmitWakeCycle);return;}
                    if(o2!=FlipOutcome::Submitted){failUnshownSwap(request,canTimerKickNow());return;}
                    noteSlotFlipSubmitted(request,slot,uint32_t(sourceStride));
                    return;
                }
                if(outcome==FlipOutcome::Busy) {
                    deferBackendFlip(request,slot,uint32_t(sourceStride),copySubmitWakeCycle);
                    return;
                }
                if(outcome==FlipOutcome::Unsubmitted) {
                    // Nothing was programmed (UBWC frame the backend does not scan out): complete it as not shown.
                    failUnshownSwap(request);
                    return;
                }
                noteSlotFlipSubmitted(request,slot,uint32_t(sourceStride));
                return;
            }
            if(!bootCallerResuming)native_legacy_direct[7]=native_legacy_direct[7]+1;
        }
        if((ml || !nativeFull || gpuBypass) && directOn && !latchRequest) {
            // R9-B3 / R10-I7 / R11-B5 / R12-B4: Fence the descriptor the CPU will map/read (original memory).
            int fSlot=(!ml && gpuBypass && nativeFull && !half)?directSlot(surface,memory):-1;
            if(fSlot==kInvalidLayerLayout) {
                native_legacy_direct[7]=native_legacy_direct[7]+1;
                native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return;
            }
            if(!gpuWrote(request,fSlot>=0?&directSlots[fSlot]:nullptr,&pendingE1,memory)) {transferred=true;return;}
            cpuSourceFenced=true;
        }
        if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
        auto resolveLinearAnchorPa=[&](addr64_t *outPa) -> bool {
            *outPa=0;
            if(memory->prepare()!=kIOReturnSuccess)return false;
            IOByteCount seg0Len=0;
            const addr64_t anchorPa=memory->getPhysicalSegment(0,&seg0Len,kIOMemoryMapperNone);
            memory->complete();
            if(!anchorPa || (anchorPa&0xfff))return false;
            *outPa=anchorPa;
            return true;
        };
        auto classifyLinearSource=[&](const ActiveDpuBackend *pinned,bool havePa,addr64_t anchorPa) -> int {
            if((ml && __atomic_load_n(&ml->active,__ATOMIC_ACQUIRE)) || half)return 0;
            const bool haveQuery=(&native_dpu_query_ubwc_surface!=nullptr);
            const bool haveMatch=(&native_dpu_ubwc_companion_matches!=nullptr);
            bool needUbwcCheck=haveQuery || haveMatch || (&native_dpu_retain_ubwc_companion!=nullptr);
            if(!pinned) {
                ActiveDpuBackend probe=loadActiveDpuBackend();
                const bool ubwcCap=(probe.ops && (probe.ops->capabilities & (native_dpu::kCapUbwcDirect|native_dpu::kCapUbwcCompanion))!=0ull);
                if(probe.contended || ubwcCap)needUbwcCheck=true;
                probe.release();
                // Resolve descriptor physical anchor strictly outside any backend generation pin (R5-M7).
                if(needUbwcCheck && !havePa) {
                    havePa=resolveLinearAnchorPa(&anchorPa);
                    if(!havePa)return -1;
                }
            }
            ActiveDpuBackend owned=pinned?ActiveDpuBackend(nullptr,0,false):loadActiveDpuBackend();
            const ActiveDpuBackend &snap=pinned?*pinned:owned;
            const bool ubwcCap=(snap.ops && (snap.ops->capabilities & (native_dpu::kCapUbwcDirect|native_dpu::kCapUbwcCompanion))!=0ull);
            const bool checkNeeded=haveQuery || haveMatch || ubwcCap || (&native_dpu_retain_ubwc_companion!=nullptr);
            int res=0;
            if(checkNeeded) {
                if(snap.contended || (!haveQuery && !haveMatch && ubwcCap) || !havePa)res=-1;
                else if(haveQuery && native_dpu_query_ubwc_surface(anchorPa,nullptr,nullptr,nullptr,nullptr))res=-2;
                else if(haveMatch && !native_dpu_ubwc_companion_matches(anchorPa,nullptr,false))res=-2;
            }
            if(!pinned)owned.release();
            return res;
        };
        auto handleClassifyFailure=[&](int cls) {
            if(cls==-1) {
                reslotSince(request,mach_absolute_time());
                if(!reslotBudgetExpired(request)) {
                    untake(request);
                    pendingQueueKick=true;
                    stampSleepParkDeadline(request);
                    armBackendFlipRetry();
                    return;
                }
            }
            native_legacy_direct[7]=native_legacy_direct[7]+1;
            native_legacy_transfer_observed(cls==-2?kIOReturnBadArgument:kIOReturnNotReady,request,0);
            failUnshownSwap(request,canTimerKickNow());
        };
        BootWrite write;
        if(!beginBootWrite(write))return;
        if(const int cls=classifyLinearSource(nullptr,false,0);cls!=0) {
            handleClassifyFailure(cls);
            return;
        }
        if(directOn && !bootScanoutCurrent() && !backendBootConfirmPending && !backendFlipDeferred && !bootPreFilledBlack) {
            if(!isBlankIntentAuthorized()){write.release();failUnshownSwap(request,false);return;}
            // Pre-fill boot DRAM with black before submitting the boot flip so stale boot/snapshot pixels are never shown.
            if(!native_legacy_fill_pixels(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),
                bootMapping->getLength(),video.v_rowBytes,width,height,0xff000000U)) {
                native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return;
            }
            __asm__ volatile("dsb sy" ::: "memory");
            recordBootWrite();
            bootPreFilledBlack=true;
            shadowValid=false;
        }
        {
            const bool wasSleeping=systemSleepingNow();
            const WakeStatus ws=waitDisplayAwake();
            if(ws==WakeStatus::Deferred) {
                write.release();
                transferred=false;
                parkForDeferredWake(request);
                return;
            }
            if(ws!=WakeStatus::Ready) {
                const bool sleepCancel=wasSleeping || systemSleepingNow();
                failUnshownSwap(request,false,sleepCancel);
                return;
            }
        }
        if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
        // A replacement during wake may have detached the firmware route
        // after the prefill decision. Restart before offering any GOP pixels.
        if(directOn && !bootPreFilledBlack && !bootScanoutCurrent()) {
            parkPendingKickIfWork();
            return;
        }
        const BootTransition bt=directToBoot(request,BootCaller::Copy,copySubmitWakeCycle);
        if(bt==BootTransition::Deferred) {
            // Backend busy or awaiting boot latch: copy swap waits, unretired, on latchTimer.
            transferred=true;
            return;
        }
        if(bt==BootTransition::Failed) {
            failUnshownSwap(request,canTimerKickNow());
            return;
        }
        bootPreFilledBlack=false;
        noteScanTaken(request,&scanBlank);
        if(!bootWriteCurrent()){failUnshownSwap(request,canTimerKickNow());return;}
        if(const int cls=classifyLinearSource(nullptr,false,0);cls!=0) {
            handleClassifyFailure(cls);
            return;
        }
        if(!bootWriteCurrent() || reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
        if(nativeFull && !gpuBypass) {
            // R7-M3 / R9-m1: Keep approving producer generation pinned through GPU offer handoff and validate
            // both retry deadline and expected generation under gLifecycleLock at presenter acceptance, releasing before retireSwap.
            auto tryOfferGpu=[&](ActiveDpuBackend &pin) -> int {
                uint64_t deadlineAbs=0ull;
                if(const uint64_t since=reslotSince(request)) {
                    uint64_t budgetAbs=0ull;
                    nanoseconds_to_absolutetime(kBackendFlipRetryNs,&budgetAbs);
                    deadlineAbs=since+budgetAbs;
                }
                gpuOfferDeadlineAbs=deadlineAbs;
                gpuOfferRejectedByDeadline=false;
                gpuOfferCheckGen=cpuSourceFenced;
                gpuOfferExpectedGen=cpuSourceFenced?pin.gen:0ull;
                gpuOfferRejectedByGen=false;
                const bool offered=native_legacy_gpu_offer(this,memory,sourceStride,width,height,half?halfOfferFormat():NGP_BGRX8888);
                gpuOfferDeadlineAbs=0ull;
                gpuOfferCheckGen=false;
                gpuOfferExpectedGen=0ull;
                const bool rejectedByDeadline=gpuOfferRejectedByDeadline;
                const bool rejectedByGen=gpuOfferRejectedByGen;
                gpuOfferRejectedByDeadline=false;
                gpuOfferRejectedByGen=false;
                pin.release();
                if(rejectedByDeadline)return -2;
                if(rejectedByGen)return -1;
                return offered?1:0;
            };
            int offerRes=0;
            if(cpuSourceFenced) {
                ActiveDpuBackend gpuProducer=loadActiveDpuBackend();
                if(gpuProducer.contended || gpuProducer.gen!=fenceBackendGen) {
                    gpuProducer.release();
                    refreshFrameBackend();
                    if((legacyDispatch && ml) || (!mlActiveBeforeRefresh && ml && __atomic_load_n(&ml->active,__ATOMIC_ACQUIRE))){untake(request);write.release();releaseFenceForRequest(request);kickSwapQueue();return;}
                    if(!gpuWrote(request,nullptr,&pendingE1,memory)) {
                        untake(request);
                        transferred=true;
                        return;
                    }
                    if(!bootWriteCurrent() || reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
                    if(const int cls=classifyLinearSource(nullptr,false,0);cls!=0) {
                        handleClassifyFailure(cls);
                        return;
                    }
                    if(!bootWriteCurrent() || reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
                    ActiveDpuBackend refreshed=loadActiveDpuBackend();
                    if(refreshed.contended || refreshed.gen!=fenceBackendGen) {
                        refreshed.release();
                        reslotSince(request,mach_absolute_time());
                        if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
                        untake(request);
                        parkPendingKickIfWork();
                        armBackendFlipRetry();
                        return;
                    }
                    offerRes=tryOfferGpu(refreshed);
                } else {
                    offerRes=tryOfferGpu(gpuProducer);
                }
            } else {
                ActiveDpuBackend none(nullptr,0,false);
                offerRes=tryOfferGpu(none);
            }
            if(offerRes==-2) {
                failUnshownSwap(request,canTimerKickNow());
                return;
            }
            if(offerRes<0) {
                reslotSince(request,mach_absolute_time());
                if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
                untake(request);
                parkPendingKickIfWork();
                armBackendFlipRetry();
                return;
            }
            if(offerRes>0) {
                noteCopyPathOnce(request);
                recordBootWrite();
                // Protect the writer until withdrawal or completion establishes
                // whether the client could actually modify the framebuffer.
                gpuPreviousDesktop=gopHasCopiedDesktop;
                gpuWriterGen=__atomic_load_n(&startupGen,__ATOMIC_ACQUIRE);
                mlSetGopHasCopiedDesktop(true);
                write.handOffToGpu();
                // The GPU writes the scanout memory behind the CPU's back: the differential copy's picture of it is stale from now on.
                native_legacy_swap_stage(1);countFormat(half?7:6);
                obsPath(half?3:2);
                shadowValid=false;gpuRequest=request;gpuSubmitWakeCycle=copySubmitWakeCycle;gpuTraceRequest=traceId(request);gpuLength=length;transferred=true;
                // The compositor renders the next frame only after this swap retires, so retiring at the end of the copy serialized render and
                // copy (int-243: about 4.4 ms render then about 3 ms copy per frame). Retire now: the presenter holds its own reference to this
                // frame's memory, the previous frame's copy has finished (transferred held this one back), and the next swap still waits for
                // the copy because transferred stays set until finishGpuSwap.
                unsigned early=1;PE_parse_boot_argn("early-retire",&early,sizeof(early));
                if(early==1 && retireSwap(request,true,0)) {
                    gpuRetired=true;native_legacy_early_retires=native_legacy_early_retires+1;
                }
                return;
            }
        }
        if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
        // R12-B5: Common producer-synchronization prerequisite for EVERY CPU read path (including
        // rejected GPU offers for ordinary full-screen BGRA and half-float swaps).
        // Both waking and mapping can replace the producer. Reuse an approval
        // only while the registry generation that issued it is still current.
        enum class CpuSourceState : uint8_t { Ready, Waiting, Promoted };
        auto cpuSourceReady=[&]() -> CpuSourceState {
            if((legacyDispatch && ml) || (!mlActiveBeforeRefresh && ml && __atomic_load_n(&ml->active,__ATOMIC_ACQUIRE)))return CpuSourceState::Promoted;
            if(cpuSourceFenced && fenceBackendGen==__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE))return CpuSourceState::Ready;
            if(cpuSourceFenced) {
                refreshFrameBackend();
                if((legacyDispatch && ml) || (!mlActiveBeforeRefresh && ml && __atomic_load_n(&ml->active,__ATOMIC_ACQUIRE)))return CpuSourceState::Promoted;
            }
            if(!gpuWrote(request,nullptr,&pendingE1,memory)) {
                untake(request);
                setRequestGpuBypass(request,true);
                transferred=true;
                return CpuSourceState::Waiting;
            }
            cpuSourceFenced=true;
            return CpuSourceState::Ready;
        };
        {
            const CpuSourceState cs=cpuSourceReady();
            if(cs==CpuSourceState::Promoted){untake(request);write.release();releaseFenceForRequest(request);kickSwapQueue();return;}
            if(cs!=CpuSourceState::Ready)return;
        }
        if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
        // Read write-combined surfaces through a cacheable mapping. Neither
        // mapping nor scanout preparation is part of the producer query.
        IOMemoryMap *source=memory->map(kIOMapAnywhere|kIOMapReadOnly|kIOMapCopybackCache);
        if(!source || !source->getVirtualAddress() || source->getLength()<allocation) {
            OSSafeReleaseNULL(source);handleCpuPrepFailure(kIOReturnNoMemory,true);return;
        }
        if(nativeFull && !half && !native_legacy_copy_layout(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),
            bootMapping->getLength(),video.v_rowBytes,reinterpret_cast<const void *>(source->getVirtualAddress()),
            source->getLength(),sourceStride,width,height)) {
            OSSafeReleaseNULL(source);handleCpuPrepFailure(kIOReturnBadArgument,false);return;
        }
        if(!native_legacy_prepare_scanout()) {
            OSSafeReleaseNULL(source);handleCpuPrepFailure(kIOReturnNotReady,true);return;
        }
        if(!bootWriteCurrent() || reslotBudgetExpired(request)) {
            OSSafeReleaseNULL(source);failUnshownSwap(request,canTimerKickNow());return;
        }
        {
            const CpuSourceState cs=cpuSourceReady();
            if(cs==CpuSourceState::Promoted){OSSafeReleaseNULL(source);untake(request);write.release();releaseFenceForRequest(request);kickSwapQueue();return;}
            if(cs!=CpuSourceState::Ready){OSSafeReleaseNULL(source);return;}
        }
        flush_dcache64((addr64_t)source->getVirtualAddress(),(unsigned)source->getLength(),false);
        if(!bootWriteCurrent() || reslotBudgetExpired(request)) {
            OSSafeReleaseNULL(source);failUnshownSwap(request,canTimerKickNow());return;
        }
        addr64_t cpuAnchorPa=0;
        bool haveCpuAnchorPa=false;
        if(!(ml && __atomic_load_n(&ml->active,__ATOMIC_ACQUIRE)) && !half) {
            const bool haveQuery=(&native_dpu_query_ubwc_surface!=nullptr);
            const bool haveMatch=(&native_dpu_ubwc_companion_matches!=nullptr);
            bool needCheck=haveQuery || haveMatch || (&native_dpu_retain_ubwc_companion!=nullptr);
            if(!needCheck) {
                ActiveDpuBackend probe=loadActiveDpuBackend();
                if(probe.contended || (probe.ops && (probe.ops->capabilities & (native_dpu::kCapUbwcDirect|native_dpu::kCapUbwcCompanion))!=0ull))
                    needCheck=true;
                probe.release();
            }
            if(needCheck)haveCpuAnchorPa=resolveLinearAnchorPa(&cpuAnchorPa);
        }
        // Pin the approving provider through the reads, never across map() or prepare().
        // A change during cache maintenance or prepare requires a fresh pass.
        auto producer=loadActiveDpuBackend();
        if(producer.contended || producer.gen!=fenceBackendGen) {
            producer.release();
            OSSafeReleaseNULL(source);
            reslotSince(request,mach_absolute_time());
            if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
            untake(request);
            setRequestGpuBypass(request,true);
            parkPendingKickIfWork();
            armBackendFlipRetry();
            return;
        }
        if(const int cls=classifyLinearSource(&producer,haveCpuAnchorPa,cpuAnchorPa);cls!=0) {
            producer.release();
            OSSafeReleaseNULL(source);
            handleClassifyFailure(cls);
            return;
        }
        if(!bootWriteCurrent() || reslotBudgetExpired(request)) {
            producer.release();
            OSSafeReleaseNULL(source);
            failUnshownSwap(request,canTimerKickNow());
            return;
        }
        if(half) {
            // Every 32nd half-float frame: sample centre pixel AFTER producer synchronization.
            static uint32_t tick;
            if((tick++&31)==0) {
                uint16_t pixel[4]={};
                IOMemoryDescriptor *descriptor=OSDynamicCast(IOMemoryDescriptor,memory);
                const uint64_t offset=(uint64_t)(srcRect[1]+srcRect[3]/2)*sourceStride+(uint64_t)(srcRect[0]+srcRect[2]/2)*8;
                if(descriptor && offset+8<=descriptor->getLength() && descriptor->readBytes(offset,pixel,8)==8) {
                    native_legacy_center_half[0]=(uint64_t)pixel[0]|(uint64_t)pixel[1]<<16|(uint64_t)pixel[2]<<32|(uint64_t)pixel[3]<<48;
                    native_legacy_center_half[1]=native_legacy_center_half[1]+1;
                }
            }
        }
        if(!isBlankIntentAuthorized()) {
            producer.release();
            OSSafeReleaseNULL(source);
            write.release();
            failUnshownSwap(request,false);
            return;
        }
        auto handleCopyFailure=[&](bool transient) {
            producer.release();
            OSSafeReleaseNULL(source);
            native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
            if(transient) {
                reslotSince(request,mach_absolute_time());
                if(!reslotBudgetExpired(request)) {
                    untake(request);
                    if(gpuBypass)setRequestGpuBypass(request,true);
                    parkPendingKickIfWork();
                    armBackendFlipRetry();
                    return;
                }
            }
            failUnshownSwap(request,canTimerKickNow());
        };
        auto finishCopy=[&](unsigned format,unsigned path) {
            producer.release();
            OSSafeReleaseNULL(source);
            recordBootWrite();
            // Stop can detach the mixers even while we own boot DRAM.
            if(!bootWriteCurrent()){failUnshownSwap(request,canTimerKickNow());return;}
            mlSetGopHasCopiedDesktop(true);
            if(gpuBypass){gpuBypassNext=false;setRequestGpuBypass(request,false);}
            noteCopyPathOnce(request);
            tryRefreshWakeFrameConfirmed(false,copySubmitWakeCycle);
            transferred=true;countFormat(format);obsPath(path);
            native_legacy_transfer_observed(kIOReturnSuccess,request,length);
            finishTransfer(request,false,mach_absolute_time());
        };
        if(!nativeFull) {
            const uint8_t *lut=half?halfTable():nullptr;
            if(half && !lut) {
                handleCopyFailure(true);
                return;
            }
            uint64_t copyStart;__asm__ volatile("isb\n\tmrs %0, cntpct_el0":"=r"(copyStart));
            const int blitted=native_legacy_blit_scaled(
                reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),
                bootMapping->getLength(),video.v_rowBytes,width,height,
                reinterpret_cast<const void *>(source->getVirtualAddress()),source->getLength(),sourceStride,
                srcRect,dstRect,half?1:0,lut,0xff000000U);
            if(!blitted) {
                handleCopyFailure(false);
                return;
            }
            __asm__ volatile("dsb sy" ::: "memory");
            {uint64_t copyEnd;__asm__ volatile("isb\n\tmrs %0, cntpct_el0":"=r"(copyEnd));native_legacy_copy_timing_observed(copyEnd-copyStart,length);}
            shadowValid=false;finishCopy(half?9:8,half?5:4);
            return;
        }
        if(half) {
            uint64_t copyStart;__asm__ volatile("isb\n\tmrs %0, cntpct_el0":"=r"(copyStart));
            if(!convertHalfRows(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),bootMapping->getLength(),video.v_rowBytes,
                reinterpret_cast<const void *>(source->getVirtualAddress()),source->getLength(),sourceStride,width,height)) {
                handleCopyFailure(true);
                return;
            }
            __asm__ volatile("dsb sy" ::: "memory");
            {uint64_t copyEnd;__asm__ volatile("isb\n\tmrs %0, cntpct_el0":"=r"(copyEnd));native_legacy_copy_timing_observed(copyEnd-copyStart,length);}
            shadowValid=false;finishCopy(9,5);
            return;
        }
        uint64_t copyStart;__asm__ volatile("isb\n\tmrs %0, cntpct_el0":"=r"(copyStart));
        uint64_t stored=UINT64_MAX;
        {
            // Store only what changed since the previous frame (the scanout memory is slow device memory).
            uint64_t need=(uint64_t)width*height*4;
            // Differential copy is opt-in (fb-diff=1): on hardware it reads the whole source every frame and was not faster
            // than the plain copy (143-285 ms per swap either way), and the first boots with it were followed by an unresponsive
            // lock screen that disappeared with the plain copy (int-005).
            static int diffOff=-1;
            if(diffOff<0){unsigned v=0;PE_parse_boot_argn("fb-diff",&v,sizeof v);diffOff=(v!=1);}
            if(!diffOff && !shadow && need<=(64ull<<20)){shadow=IOMallocAligned((vm_size_t)need,16384);if(shadow){shadowBytes=need;shadowValid=false;}}
            if(!diffOff && shadow && shadowBytes>=need)
                stored=native_legacy_copy_diff(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),
                    bootMapping->getLength(),video.v_rowBytes,reinterpret_cast<const void *>(source->getVirtualAddress()),
                    source->getLength(),sourceStride,width,height,shadow,shadowValid);
            if(stored!=UINT64_MAX)shadowValid=true;
        }
        if(stored==UINT64_MAX) {
            shadowValid=false;
            if(!native_legacy_copy_pixels(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),
                bootMapping->getLength(),video.v_rowBytes,reinterpret_cast<const void *>(source->getVirtualAddress()),
                source->getLength(),sourceStride,width,height)) {
                handleCopyFailure(false);
                return;
            }
            stored=length;
        }
        __asm__ volatile("dsb sy" ::: "memory");
        {uint64_t copyEnd;__asm__ volatile("isb\n\tmrs %0, cntpct_el0":"=r"(copyEnd));native_legacy_copy_timing_observed(copyEnd-copyStart,stored);}
        finishCopy(8,4);
    }
    // The GPU client reported its copy (status 0) or lost it. Success retires the swap like a finished copy; anything else uses the CPU copy.
    void finishGpuSwap(int status) {
        const OriginalLegacySwapRequest *request=gpuRequest;
        // A delivered or completing offer keeps the writer after family
        // cancellation. Its callback releases it without retiring a new head.
        if(!request && !gpuPresenter)return;
        if(request && !status && !bootWriteCurrent())status=kIOReturnNotReady;
        settleGpuDesktop(status==0);
        OSSafeReleaseNULL(gpuPresenter);
        BootWrite::finish(displayId);
        if(!request)return;
        const uint64_t submitWakeCycle=gpuSubmitWakeCycle;
        gpuSubmitWakeCycle=0ull;
        gpuRequest=nullptr;
        if(gpuRetired) {
            // The swap retired when the client took it; its copy ending only releases the next frame. A failed copy loses this frame
            // (the next one takes the CPU copy).
            gpuRetired=false;
            if(status==0) {
                tryRefreshWakeFrameConfirmed(false,submitWakeCycle);
                native_legacy_transfer_observed(kIOReturnSuccess,request,gpuLength);
            } else {native_legacy_early_failures=native_legacy_early_failures+1;native_legacy_gpu_fallback_observed(status);gpuBypassNext=true;}
            transferred=false;kickSwapQueue();return;
        }
        if(status==0) {
            tryRefreshWakeFrameConfirmed(false,submitWakeCycle);
            native_legacy_transfer_observed(kIOReturnSuccess,request,gpuLength);
            finishTransfer(request,true,mach_absolute_time());return;
        }
        native_legacy_gpu_fallback_observed(status);
        untake(request);
        transferred=false;setRequestGpuBypass(request,true);kickSwapQueue();
    }
    // Hands the pending head to the unchanged family's completion. Leaves transferred alone: the callers decide when the next frame may go.
    uint64_t pendingSwapTime;    // no initializer: IOKit objects are zero-allocated
    uint64_t pendingSwapAbsTime; // mach_absolute_time for relbufinfo_notify_dispatch
    bool pendingSwapFailed;      // true while completing an unshown/dropped swap: suppresses relbuf & SwapInfo
    bool retirementEnabled(bool force) const {
        if(force)return true;
        unsigned retire=0,cpuPresent=0;
        PE_parse_boot_argn("offline-legacy-retire",&retire,sizeof(retire));
        PE_parse_boot_argn("offline-legacy-cpu-present",&cpuPresent,sizeof(cpuPresent));
        return retire==1 || cpuPresent==1;
    }
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
    const OriginalLegacySwapRequest *familyCurrentSwap() const {
        const OriginalLegacySwapRequest *cur=nullptr;
        memcpy(&cur,reinterpret_cast<const unsigned char *>(this)+kLegacyCurrentSwap,sizeof(cur));
        return cur;
    }
#endif
    bool retireSwap(const OriginalLegacySwapRequest *request,bool force,uint64_t confirmedTime=0,bool failed=false) {
        if(!retirementEnabled(force))return false;
        if(ml && ml->activeRequest==request) {
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
            if(familyCurrentSwap()!=request){ml->activeRequest=nullptr;return false;}
#endif
        } else if(!activateOnlyPendingSwap(request)) {
            return false;
        }
        if(gpuBypassRequest==request)gpuBypassRequest=nullptr;
        if(sleepParkKey.request==request)clearSleepParkDeadline();
        if(uncachedParkKey.request==request)uncachedParkKey.request=nullptr;
        scanReturnRetired(request);
        stat(11);note(6,-1,request);
        removeValidated(request);
        if(ml && failed)mlSyncValidatedState();
        pendingSwapFailed=failed;
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
        // Verified against macOS 26C5035r IOMobileFramebuffer.framework: _iomfb_SwapSetTimestamps converts
        // Requested_presentation abs->cont via _kern_ingest_timestamp (0x1b5edca10), and _FrameInfoNotifyFunc
        // (0x1b5ee0b28) -> _adjust_ni_timestamp (0x1b5edfedc) -> _kern_egest_timestamp (0x1b5edca54) converts
        // Presentation_time & Requested_presentation cont->abs (matching SwitchFrameInfo.h:10-13).
        if(failed) {
            pendingSwapAbsTime=0;
            pendingSwapTime=0;
        } else {
            const uint64_t nowAbs=mach_absolute_time();
            pendingSwapAbsTime=confirmedTime?confirmedTime:nowAbs;
            if(confirmedTime) {
                const uint64_t nowCont=mach_continuous_time();
                pendingSwapTime=native_timed_present::continuousTime(confirmedTime,nowAbs,nowCont);
            } else {
                pendingSwapTime=0;
            }
        }
#else
        pendingSwapTime=failed?0:confirmedTime;
#endif
        IOMobileFramebufferLegacy::completeCurrentSwap();
        if(ml && ml->activeRequest==request)ml->activeRequest=nullptr;
        if(failedRetireRequest==request){failedRetireRetries=0u;failedRetireRequest=nullptr;}
        pendingSwapTime=0;
        pendingSwapAbsTime=0;
        pendingSwapFailed=false;
        if(ml && validatedCount()>8u)mlPruneStaleValidated();
        if(ml && !failed && mlValidatedCount()==0u)mlSyncValidatedState();
        native_legacy_retirement_observed(this);
        return true;
    }
    // Separately gated retirement after a real scanout store, shared by copied and blank frames.
    void finishTransfer(const OriginalLegacySwapRequest *request,bool force=false,uint64_t confirmedTime=0) {
        // Only after the real copy and store barrier: select the actual pending head and let the unchanged family release it and wake
        // waiters. This reports memory scanout completion, not a panel vblank or hardware fence.
        if(!retireSwap(request,force,confirmedTime)) {
            if(!retirementEnabled(force))return;
            rememberConfirmedRetirement(request,confirmedTime);
            advanceQueueAfterCompletion(request,false,!deferContinuationKick);
            return;
        }
        // The unchanged family has retired this generation and released its current reference. Permit the next independently validated
        // single pending frame. Keep the latch set while completion can reenter this method, and whenever retirement remains disabled.
        transferred=false;
        if(deferContinuationKick)parkPendingKickIfWork();
        else kickSwapQueue();
    }
#if defined(NATIVE_LEGACY_CANCEL_SWAPS) && NATIVE_LEGACY_CANCEL_SWAPS
    // swap_wait_gated gives up on a swap that has not completed in 5 s ("CommandWake didn't happen even after 5 seconds ... cancelling
    // swaps") and calls this first, then cancels its own queue. Forget the swaps this class tracks: a GPU copy that ends later finds no
    // request (finishGpuSwap), a request the family cancelled is no longer its queue's head, so nothing completes twice and the next
    // frame is not held behind the cancelled one. The family only logs the result; the slot used to be a guard that panicked.
    bool cancelSwapsAfterTimeout() override {
        native_legacy_swap_timeouts=native_legacy_swap_timeouts+1;
        disarmFenceWatch();
        if(fenceTimer)fenceTimer->cancelTimeout();
        if(latchTimer)latchTimer->cancelTimeout();
        suspendedPollArmed=false;
        latchTimerDeadlineAbs=0;
        if(latchRequest && phase1){Phase1Write update;obsInc(4);}
        cancelBackendCommit();
        resetMultiLayerOnCancel();
        latchRequest=nullptr;pendingSlot=-1;pendingE1={};
        vsyncPllAnchor=0;latchCoarseWake=false;periodEst.reset();measuredPeriod=0;lastConfirmedLatchAbs=0;
        clearStaged();
        clearSleepParkDeadline();
        for(auto &tk:takenSwaps)tk={};
        scanReturn.reset();
        snapshotPin.cancelPendingWork();
        fenceFor=nullptr;fenceForGen=0;fenceMemory=nullptr;fencePhysical=0;fenceMidPhysical=0;fenceLastPhysical=0;fenceMapGen=0;fenceBackendGen=0;
        fenceUbwcActive=false;fenceUsedBackend=false;
        fenceTarget=0;fenceTarget1=0;fenceSince=0;fenceCaptured=false;fenceCapturedBothRings=false;fenceSlow=false;traceGpuComplete=false;
        hasBackendLayout=false;
        {
            BackendGuard guard(legacyValLock);
            for(unsigned i=0;i<8;++i){validated[i]=nullptr;validatedRetrySince[i]=0;validatedFlags[i]=0;validatedAt[i]=0;validatedAtMach[i]=0;traceRequestIds[i]=0;validatedGen[i]=0;validatedConfirmedTime[i]=0;}
            __atomic_add_fetch(&legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
        }
        failedRetireRetries=0u;
        failedRetireRequest=nullptr;
        cancelGpuSwap();
        gpuSubmitWakeCycle=0ull;
        gpuBypassRequest=nullptr;gpuBypassNext=false;
        transferred=false;pendingSwapTime=0;timedKickDeferred=false;bootPreFilledBlack=false;
        if(primarySingletonClaimed)publishProtectedScanoutState();
        if(isBlankIntentAuthorized() && (panelPowerOff || __atomic_load_n(&gPanelBlanked,__ATOMIC_ACQUIRE))) {
            standbyRequested=true;displayAwakeConfirmed=false;
            notifyStandbyLocked(true);
        }
        if(isBlankIntentAuthorized() && postWakeReplaceRequired && !panelPowerOff)rearmDeferredOrRecoveryLocked(false);
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
        // macOS names this slot are_timings_enabled: disp_has_no_clients_gated reprograms the display with a dummy swap when it is
        // true. The virtual-machine display answers false, as a display with no timing generator does.
        return false;
#else
        return true;
#endif
    }
#endif
#if defined(NATIVE_LEGACY_CLEAR_SWAP_QUEUE) && NATIVE_LEGACY_CLEAR_SWAP_QUEUE
    // macOS 27.3+: slot 470 is are_timings_enabled() (const predicate called even while the swap queue is active,
    // e.g. from disp_has_no_clients_gated) and slot 471 is clear_up_swap_queue_gated() (called on timeout/cancel).
    bool are_timings_enabled() const override {
        return false;
    }
    void clear_up_swap_queue_gated() override {
        native_legacy_swap_timeouts=native_legacy_swap_timeouts+1;
        disarmFenceWatch();
        if(fenceTimer)fenceTimer->cancelTimeout();
        const bool keepHardwareLatch=(ml && latchRequest!=nullptr);
        if(!keepHardwareLatch) {
            if(latchTimer)latchTimer->cancelTimeout();
            suspendedPollArmed=false;
            latchTimerDeadlineAbs=0;
            if(latchRequest && phase1){Phase1Write update;obsInc(4);}
            cancelBackendCommit();
            latchRequest=nullptr;pendingSlot=-1;pendingE1={};
            vsyncPllAnchor=0;latchCoarseWake=false;periodEst.reset();measuredPeriod=0;lastConfirmedLatchAbs=0;
        } else {
            // Keep pendingSlots pinned until hardware finishes latching the armed commit (<= 1 frame)
            // so directSlot() can never evict/unmap a buffer the DPU is about to scan out.
            ml->latchCanceled=true;
            ml->activeRequest=nullptr;
            mlReleaseReservations();
            const IOInterruptState st=mlLock();
            for(unsigned i=0;i<MultiLayerState::kPlanSlots;++i)ml->plans[i]={};
            for(unsigned l=0;l<native_dpu::kMaxLayers;++l)ml->valLayerState[l]=ml->nextLayerState[l];
            ml->valBackground=ml->nextBackground;
            ml->inheritPendingLayers=true;
            ++ml->valEpoch;
            mlUnlock(st);
            for(unsigned l=0;l<native_dpu::kMaxLayers;++l)ml->stagedSlots[l]=-1;
            ml->allocatingSlotMask=0u;
        }
        clearStaged();
        clearSleepParkDeadline();
        for(auto &tk:takenSwaps)tk={};
        scanReturn.reset();
        snapshotPin.cancelPendingWork();
        fenceFor=nullptr;fenceForGen=0;fenceMemory=nullptr;fencePhysical=0;fenceMidPhysical=0;fenceLastPhysical=0;fenceMapGen=0;fenceBackendGen=0;
        fenceUbwcActive=false;fenceUsedBackend=false;
        fenceTarget=0;fenceTarget1=0;fenceSince=0;fenceCaptured=false;fenceCapturedBothRings=false;fenceSlow=false;traceGpuComplete=false;
        hasBackendLayout=false;
        if(!keepHardwareLatch)resetMultiLayerOnCancel();
        {
            BackendGuard guard(legacyValLock);
            for(unsigned i=0;i<8;++i){validated[i]=nullptr;validatedRetrySince[i]=0;validatedFlags[i]=0;validatedAt[i]=0;validatedAtMach[i]=0;traceRequestIds[i]=0;validatedGen[i]=0;validatedConfirmedTime[i]=0;}
            __atomic_add_fetch(&legacyMetaEpoch,1ull,__ATOMIC_RELEASE);
        }
        failedRetireRetries=0u;
        failedRetireRequest=nullptr;
        cancelGpuSwap();
        gpuSubmitWakeCycle=0ull;
        gpuBypassRequest=nullptr;gpuBypassNext=false;
        if(!keepHardwareLatch)transferred=false;
        pendingSwapTime=0;timedKickDeferred=false;bootPreFilledBlack=false;
        if(primarySingletonClaimed)publishProtectedScanoutState();
        if(isBlankIntentAuthorized() && (panelPowerOff || __atomic_load_n(&gPanelBlanked,__ATOMIC_ACQUIRE))) {
            standbyRequested=true;displayAwakeConfirmed=false;
            notifyStandbyLocked(true);
        }
        if(isBlankIntentAuthorized() && !keepHardwareLatch && postWakeReplaceRequired && !panelPowerOff)rearmDeferredOrRecoveryLocked(false);
        IOMobileFramebufferLegacy::clear_up_swap_queue_gated();
    }
#endif
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
    // macOS: the family calls this slot (notify_swap_done_gated) as the current swap completes. Its swap info goes to the clients
    // that asked for it (swap_info_notify_dispatch_gated, which calls doSwapInfoNotify per request) unless notifications are held,
    // then the held ones go first. Layout and words as the virtual-machine display fills them: swap ID, then the family's swap time,
    // 0, and the swap's two completion words.
    struct SwapInfo {uint32_t swapID,pad;uint64_t words[5];};
    static_assert(sizeof(SwapInfo)==48,"IOMobileFramebufferLegacy::SwapInfoBlob");
    static constexpr unsigned kSwapInfoRing=6;
    SwapInfo swapInfo[kSwapInfoRing];   // no initializers: IOKit objects are allocated zeroed (see validatedAt)
    unsigned swapInfoRead,swapInfoWrite;
    static bool legacySwapTimeEnabled() {
        static int cached=-1;
        if(cached<0) {
            static const char kArg[] __attribute__((section("__DATA_CONST,__const")))="legacy-swap-time";
            unsigned v=1;PE_parse_boot_argn(kArg,&v,sizeof v);
            cached=(v!=0)?1:0;
        }
        return cached!=0;
    }
    static bool legacyRelbufInfoEnabled() {
        static int cached=-1;
        if(cached<0) {
            static const char kArg[] __attribute__((section("__DATA_CONST,__const")))="legacy-relbuf-info";
            unsigned v=1;PE_parse_boot_argn(kArg,&v,sizeof v);
            cached=(v!=0)?1:0;
        }
        return cached!=0;
    }
    IOReturn collectCompletionReports(uint32_t swapID,void *,uint32_t *,uint32_t) override {
        auto self=reinterpret_cast<unsigned char *>(this);
        const unsigned char *swap=nullptr;memcpy(&swap,self+kLegacyCurrentSwap,sizeof(swap));
        uint32_t dropped=0;
        if(swap)memcpy(&dropped,swap+kRequestDropReasons,4);
        if(!swap || dropped || pendingSwapFailed)return kIOReturnUnsupported;
        if(swapID && legacyRelbufInfoEnabled()) {
            const uint64_t absTs=pendingSwapAbsTime?pendingSwapAbsTime:mach_absolute_time();
            (void)native_legacy_relbuf_notify(this,swapID,absTs,absTs);
        }
        SwapInfo &info=swapInfo[swapInfoWrite];
        info={};info.swapID=swapID;
        if(legacySwapTimeEnabled()) info.words[0]=pendingSwapTime;
        else memcpy(&info.words[0],self+kLegacySwapInfoTime,8);
        native_legacy_c2_stats[3]=native_legacy_c2_stats[3]+1;
        if(info.words[0])native_legacy_c2_stats[4]=native_legacy_c2_stats[4]+1;
        memcpy(&info.words[2],swap+kRequestSwapInfoA,8);
        uint32_t second=0;memcpy(&second,swap+kRequestSwapInfoB,4);info.words[3]=second;
        uint16_t held=0;memcpy(&held,self+kLegacySwapInfoHeld,2);
        if(held){
            const unsigned next=(swapInfoWrite+1)%kSwapInfoRing;
            if(next==swapInfoRead)swapInfoRead=(swapInfoRead+1)%kSwapInfoRing;
            swapInfoWrite=next;
            return kIOReturnSuccess;
        }
        for(;swapInfoRead!=swapInfoWrite;swapInfoRead=(swapInfoRead+1)%kSwapInfoRing)native_legacy_swap_info_dispatch(this,&swapInfo[swapInfoRead]);
        native_legacy_swap_info_dispatch(this,&info);
        return kIOReturnSuccess;
    }
    // The client's async result: the mask, the swap ID and each word the mask asks for (word 1 is the time since its previous
    // notification), as 64-bit values or, with mask bit 31, 32-bit halves; at most 12 values.
    IOReturn doSwapInfoNotify(void *request,const void *blob) override {
        auto r=static_cast<unsigned char *>(request);
        auto info=static_cast<const SwapInfo *>(blob);
        uint32_t mask=0;memcpy(&mask,r+kNotifyMask,4);
        uint64_t last=0;memcpy(&last,r+kNotifyLastTime,8);
        io_user_reference_t args[12]={mask,info->swapID};
        unsigned count=2;
        for(unsigned word=0;word<5;++word) {
            if(!(mask>>word&1))continue;
            const uint64_t value=word==1?((last && info->words[0]>=last)?(info->words[0]-last):0):info->words[word];
            const unsigned need=mask>>31?2:1;
            if(count+need>12){IOLog("IOMFB Packer put: ran out of space\n");continue;}
            if(need==2){args[count++]=uint32_t(value);args[count++]=value>>32;}
            else args[count++]=value;
        }
        native_legacy_c2_stats[5]=native_legacy_c2_stats[5]+1;
        if(info->words[0]){native_legacy_c2_stats[7]=native_legacy_c2_stats[7]+1;memcpy(r+kNotifyLastTime,&info->words[0],8);}
        const IOReturn sendErr=nativeSendAsyncResult(reinterpret_cast<io_user_reference_t *>(r+kNotifyAsyncReference),kIOReturnSuccess,args,count,
                                                     kIOUserNotifyOptionCanDrop);
        if(sendErr)native_legacy_c2_stats[6]=(uint32_t)sendErr;
        return sendErr;
    }
    // Swap info notifications (type 3) keep their word mask in the request; the display has no other notification type.
    IOReturn setNotifyTagMaskGated(uint32_t type,void *request,uint32_t mask) override {
        native_legacy_c2_stats[1]=native_legacy_c2_stats[1]+1;
        native_legacy_c2_stats[2]=((uint64_t)type<<32)|mask;
        if(type!=3)return kIOReturnBadArgument;
        memcpy(static_cast<unsigned char *>(request)+kNotifyMask,&mask,4);return kIOReturnSuccess;
    }
    // Classic OSAsyncReference64 is the only type-3 transport NativeLegacyDisplay implements;
    // base IOMobileFramebufferLegacy::finfo_support_io_shared_queue (slot 461) returns true and
    // skips setAsyncReference64(), which leaves kNotifyAsyncReference zeroed.
    bool finfoSupportIOSharedQueue() override {return false;}
    static bool legacyFrameInfoEnabled() {
        static int cached=-1;
        if(cached<0) {
            static const char kArg[] __attribute__((section("__DATA_CONST,__const")))="legacy-frame-info";
            unsigned v=1;PE_parse_boot_argn(kArg,&v,sizeof v);
            cached=(v!=0)?1:0;
        }
        return cached!=0;
    }
    // No factory calibration or CRC on a GOP scanout; reset type-3 notify mask & last_time on unsubscribe
    // so re-subscription starts with delta == 0 and no stale mask persists.
    IOReturn factoryPortal(void *,task_t) override {return kIOReturnUnsupported;}
    IOReturn executeFactoryConfigurations() override {return kIOReturnUnsupported;}
    IOReturn setFrameInfoNotificationState(void *request,bool enable) override {
        if(!enable && request) {
            auto r=static_cast<unsigned char *>(request);
            uint32_t zeroMask=0;uint64_t zeroTime=0;
            memcpy(r+kNotifyMask,&zeroMask,4);
            memcpy(r+kNotifyLastTime,&zeroTime,8);
        }
        return kIOReturnSuccess;
    }
    IOReturn notifyCrcReady(uint32_t) override {return kIOReturnSuccess;}
#else
    IOReturn collectCompletionReports(uint32_t,void *,uint32_t *count,uint32_t) override {
        // The original completion helper passes null optional outputs and
        // ignores this IOReturn. GOP exposes no hardware completion telemetry.
        if(count)*count=0;
        return kIOReturnUnsupported;
    }
#endif
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
    bool consoleReleased=false;
    // The OS's compositor now owns the panel: the kernel console stops drawing into the framebuffer and stays on the serial
    // console, as IOFramebuffer does when the window server takes a Mac's display over. With vc-text=1 (text console on the
    // boot framebuffer), console lines kept landing over the compositor's frames (macOS run35).
    // The kernel's progress meter goes first. macOS starts it when the kernel takes the screen at boot, and its timer draws the
    // next piece of the bar (low on the screen, up to the middle) into the boot framebuffer every 125 ms for about 24 minutes;
    // pausing the console stops neither (vc_progressmeter_task looks at the meter only). A display that went to sleep in that
    // time, which blanks the boot framebuffer and shows it, got a white mark that grew at the bottom centre (kern.progressmeterenable
    // still read 3 an hour and a half after boot). Stopped before the pause, the kernel also cancels the timer.
    void handOffConsole() {
        if(consoleReleased)return;
        consoleReleased=true;
        vc_progress_set(FALSE,0);
        PE_initialize_console(nullptr,kPEDisableScreen);
    }
#endif
    bool mlBuildSwapPlan(const OriginalLegacySwapRequest *request,bool useCurrentState,
                         ValidatedPlan &plan,unsigned &reason,OSObject *&firstSurface,bool recordRejects,
                         uint64_t *outValEpoch=nullptr,bool *outCheckVictim=nullptr,
                         int *outExcludeSlot=nullptr,uint64_t *outExcludeId=nullptr,
                         int hintVictimSlot=-1,uint64_t hintVictimId=0u,bool *outCacheFull=nullptr) {
        if(outCacheFull)*outCacheFull=false;
        auto bytes=reinterpret_cast<const unsigned char *>(request);
        auto word=[&](unsigned offset){uint32_t value=0;memcpy(&value,bytes+offset,4);return value;};
        firstSurface=nullptr;reason=1;bool accepted=false;
        plan={};
        unsigned enabled=1;PE_parse_boot_argn("offline-legacy-validate",&enabled,sizeof(enabled));
        if(enabled==1 && logicalPmReady() && primary && bootMapping && request && ml) {
            reason=2;
            OSObject *surfaces[4]={};memcpy(surfaces,bytes+kRequestSurfaces,sizeof(surfaces));
            firstSurface=surfaces[0];
            uint32_t width=0,height=0;getDisplayDimensions(&width,&height);
            const uint32_t updated=word(kRequestMasks);
            const uint32_t completed=word(kRequestMasks+4);
            const uint32_t background=word(kRequestMasks+8);
            if(native_legacy_multi_layer_state(updated,completed,background)) {
                reason=3;
                bool options=true;for(unsigned offset=kRequestOptions;offset<=kRequestOptions+8;offset+=4)options=options && word(offset)==0;
                if(width && height && options && word(kRequestDims)==width && word(kRequestDims+4)==height) {
                    LayerCurState prevState[native_dpu::kMaxLayers]={};
                    uint32_t prevBg=0u;
                    const uint8_t halfCopyTr=configuredHalfCopyTransfer(halfOfferFormat());
                    const IOInterruptState st=mlLock();
                    const unsigned maxLayers=ml->maxLayers;
                    const bool tenBitEnabled=ml->tenBitEnabled,fp16Enabled=ml->fp16Enabled,yuvEnabled=ml->yuvEnabled;
                    const bool mlActive=__atomic_load_n(&ml->active,__ATOMIC_ACQUIRE);
                    const bool snapBackendActive=ml->backendActiveSnap;
                    const uint64_t snapBackendStartedGen=ml->backendStartedGenSnap;
                    const uint32_t snapDirectPagesCap=ml->directPagesCapSnap;
                    const bool gopCopiedDesktop=ml->gopHasCopiedDesktop;
                    if(outValEpoch)*outValEpoch=ml->valEpoch;
                    if(outCheckVictim)*outCheckVictim=!useCurrentState;
                    if(outExcludeSlot)*outExcludeSlot=-1;
                    if(outExcludeId)*outExcludeId=0u;
                    if(useCurrentState) {
                        for(unsigned l=0;l<native_dpu::kMaxLayers;++l)prevState[l]=ml->curLayerState[l];
                        prevBg=ml->curBackground;
                    } else {
                        int targetSlot=mlFindTargetSlotLocked(request,false);
                        if(targetSlot<0) {
                            if(hintVictimSlot>=0 && unsigned(hintVictimSlot)<MultiLayerState::kPlanSlots &&
                               ml->plans[hintVictimSlot].valid && ml->plans[hintVictimSlot].planId==hintVictimId) {
                                targetSlot=hintVictimSlot;
                            } else {
                                if(outCacheFull)*outCacheFull=true;
                                mlUnlock(st);
                                return false;
                            }
                        }
                        if(ml->plans[targetSlot].valid) {
                            if(outExcludeSlot)*outExcludeSlot=targetSlot;
                            if(outExcludeId)*outExcludeId=ml->plans[targetSlot].planId;
                            mlComputeValStateLocked(prevState,&prevBg,targetSlot);
                        } else {
                            for(unsigned l=0;l<native_dpu::kMaxLayers;++l)prevState[l]=ml->valLayerState[l];
                            prevBg=ml->valBackground;
                        }
                    }
                    mlUnlock(st);
                    plan.bgUpdated=(updated & 0x80000000u)!=0u;
                    plan.background=plan.bgUpdated?background:prevBg;
                    bool layersOk=true;
                    for(unsigned l=0;l<native_dpu::kMaxLayers && layersOk;++l) {
                        const bool upd=((updated>>l)&1u)!=0u;
                        if(l>=maxLayers) {
                            if(upd && surfaces[l]){reason=2;layersOk=false;break;}
                            // A narrower provider must still honor explicit
                            // disables for layers shown by its predecessor.
                            plan.layers[l].updated=upd;
                            plan.layers[l].active=false;
                            continue;
                        }
                        if(!upd) {
                            plan.layers[l].active=prevState[l].active;
                            plan.layers[l].updated=false;
                            plan.layers[l].format=prevState[l].format;
                            plan.layers[l].transfer=prevState[l].transfer;
                            plan.layers[l].stride=prevState[l].stride;
                            plan.layers[l].geom=prevState[l].geom;
                            plan.layers[l].video=prevState[l].video;
                            plan.layers[l].ubwc=prevState[l].ubwc;
                            plan.layers[l].scaled=prevState[l].active && prevState[l].geom.scaled();
                            if(plan.layers[l].active)plan.activeMask|=(1u<<l);
                            continue;
                        }
                        plan.layers[l].updated=true;
                        OSObject *surf=surfaces[l];
                        if(!surf) {
                            plan.layers[l].active=false;
                            continue;
                        }
                        if(!firstSurface)firstSurface=surf;
                        if(!surf->metaCast("IOSurface")){reason=2;layersOk=false;break;}
                        // Disassembly-proven IOMFBSwapIORequest per-layer fields (identical offsets on iOS 27 & macOS 26):
                        // +0x268+l*4: rotation[l] (0=normal, 1..7=rot/flip); DPU9 has no rotator and advertises IOMFBDisableFlip.
                        // +0x214+l*4: uiEdgeMode[l] (0=unset, 1=kern_SwapSetLayer default, >1=non-default UI edge blend mode).
                        // +0x258+l*4: uiSoftEdgeCoverage[l] (float; 0.0f/-0.0f default, non-zero=soft-edge blend unsupported by DPU9).
                        // +0x22d+l*9+8: EDRCompensation[l].enable (bit 0=per-layer EDR gamma compensation unsupported on SDR DPU9).
                        // Note: +0x229+l is SwapSetLayer flags&0x200, unconditionally set by QuartzCore on layers 0 & 2 (do NOT reject).
                        if(word(0x268u+l*4u)!=0u || word(0x214u+l*4u)>1u ||
                           (word(0x258u+l*4u)&0x7fffffffu)!=0u || (bytes[0x22du+l*9u+8u]&1u)!=0u) {
                            reason=3;layersOk=false;break;
                        }
                        uint32_t srect[4]={},drect[4]={};
                        memcpy(srect,bytes+kRequestRect0+l*16u,sizeof(srect));
                        memcpy(drect,bytes+kRequestRect1+l*16u,sizeof(drect));
                        if(!native_legacy_rect_in_bounds(srect,16384,16384) ||
                           !native_legacy_rect_in_bounds(drect,width,height) ||
                           drect[2]>srect[2]*4u || srect[2]>drect[2]*4u ||
                           drect[3]>srect[3]*4u || srect[3]>drect[3]*4u) {
                            reason=3;layersOk=false;break;
                        }
                        const native_dpu::Geometry geom={srect[0],srect[1],srect[2],srect[3],drect[0],drect[1],drect[2],drect[3]};
                        IOMemoryDescriptor *memory=native_legacy_surface_descriptor(surf);
                        const uint64_t surfW=native_legacy_surface_width(surf),surfH=native_legacy_surface_height(surf);
                        const uint32_t format=native_legacy_surface_format(surf),planes=native_legacy_surface_planes(surf);
                        const uint64_t stride=nativeSurfaceStride(surf),alloc=native_legacy_surface_allocation(surf);
                        if(!native_legacy_rect_in_bounds(srect,surfW,surfH) || !memory || !memory->metaCast("IOMemoryDescriptor")) {
                            reason=4;layersOk=false;
                            if(recordRejects)native_legacy_surface_rejected(surfW,surfH,format,planes,stride,alloc,memory?memory->getLength():0);
                            break;
                        }
                        if(native_dpu::isVideoFormat(format)) {
                            native_dpu::VideoInfo vid={};
                            if(!yuvEnabled || !nativeReadSurfaceVideo(surf,format,geom,vid)) {
                                reason=4;layersOk=false;
                                if(recordRejects) {
                                    countFormat(3);__atomic_store_n(&native_legacy_formats[4],format,__ATOMIC_RELAXED);
                                    native_legacy_surface_rejected(surfW,surfH,format,planes,stride,alloc,memory->getLength());
                                }
                                break;
                            }
                            plan.layers[l].active=true;
                            plan.layers[l].surface=surf;
                            plan.layers[l].format=format;
                            plan.layers[l].planes=planes;
                            plan.layers[l].transfer=vid.transfer;
                            plan.layers[l].stride=vid.yPitch;
                            plan.layers[l].geom=geom;
                            plan.layers[l].video=vid;
                            plan.layers[l].ubwc={};
                            plan.layers[l].scaled=geom.scaled();
                            plan.activeMask|=(1u<<l);
                        } else {
                            const bool downgradedCopy=(!mlActive && !snapBackendActive);
                            const bool fmtOk=downgradedCopy
                                ? nativeScanoutFormat(format,planes)
                                : nativeDirectRgbFormat(format,planes,tenBitEnabled,fp16Enabled);
                            const uint32_t bpp=nativeHalf(format,planes)?8u:4u;
                            if(!fmtOk || stride>0xffffu || (stride&3u) ||
                               stride*(uint64_t(srect[1])+srect[3])>UINT32_MAX ||
                               memory->getLength()>uint64_t(native_dpu::kMaxSlotPages)*4096ull ||
                               !native_legacy_surface_bounds_bpp(srect[0]+srect[2],srect[1]+srect[3],bpp,stride,alloc,memory->getLength())) {
                                reason=4;layersOk=false;
                                if(recordRejects) {
                                    if(!fmtOk){countFormat(3);__atomic_store_n(&native_legacy_formats[4],format,__ATOMIC_RELAXED);}
                                    native_legacy_surface_rejected(surfW,surfH,format,planes,stride,alloc,memory->getLength());
                                }
                                break;
                            }
                            // Match directSlot()/kickOnceMultiLayer() UBWC resolution without allocating slots or touching HW:
                            // query registered UBWC metadata so dry[l].ubwc/stride/mrEligible and hard-reject checks match 1:1.
                            // Reuse ml->slotAnchors[] (1:1 lifetime with retained ml->slots[]) so steady-state 120 Hz swaps on
                            // companion-UBWC surfaces avoid 0->1->0 VM UPL prepare()/complete() churn while still observing live UBWC changes.
                            native_dpu::UbwcInfo ubwc={};
                            if(snapBackendActive && &native_dpu_ubwc_ready && native_dpu_ubwc_ready() &&
                               &native_dpu_retain_ubwc_companion && &native_dpu_query_ubwc_surface) {
                                addr64_t anchorPa=mlLookupSlotAnchor(surf,memory);
                                if(!anchorPa) {
                                    if(memory->prepare()!=kIOReturnSuccess) {
                                        reason=4;layersOk=false;
                                        if(recordRejects)native_legacy_surface_rejected(surfW,surfH,format,planes,stride,alloc,memory->getLength());
                                        break;
                                    }
                                    IOByteCount seg0Len=0;
                                    anchorPa=memory->getPhysicalSegment(0,&seg0Len,kIOMemoryMapperNone);
                                    memory->complete();
                                }
                                if(anchorPa && !(anchorPa&0xfff)) {
                                    uint32_t uTotal=0,uOff=0,uPitch=0,uFlag=0;
                                    if(native_dpu_query_ubwc_surface(anchorPa,&uTotal,&uOff,&uPitch,&uFlag)) {
                                        const native_dpu::UbwcInfo cand={true,uOff,uPitch,uFlag,uTotal};
                                        const uint32_t maxPages=snapDirectPagesCap?snapDirectPagesCap:native_dpu::kMaxSlotPages;
                                        const ActiveDpuBackend ub=loadActiveDpuBackend();
                                        const bool isCompanion=(&native_dpu_ubwc_companion_matches)
                                            ? !native_dpu_ubwc_companion_matches(anchorPa,nullptr,true)
                                            : (!ub.contended && ub.gen==snapBackendStartedGen && ub.ops &&
                                               ((ub.ops->capabilities & native_dpu::kCapUbwcCompanion)!=0u));
                                        const bool pitchOk=isCompanion?(stride<=cand.pixelPitch):(stride==cand.pixelPitch);
                                        const bool lenOk=isCompanion || memory->getLength()>=cand.totalBytes;
                                        if(!validUbwcCoverage(cand,geom.sx+geom.sw,geom.sy+geom.sh) ||
                                           cand.totalBytes>uint64_t(maxPages)*4096ull ||
                                           !pitchOk || !lenOk) {
                                            reason=4;layersOk=false;
                                            if(recordRejects)native_legacy_surface_rejected(surfW,surfH,format,planes,stride,alloc,memory->getLength());
                                            break;
                                        }
                                        ubwc=cand;
                                    }
                                }
                            }
                            plan.layers[l].active=true;
                            plan.layers[l].surface=surf;
                            plan.layers[l].format=format;
                            plan.layers[l].planes=planes;
                            plan.layers[l].transfer=nativeReadSurfaceTransfer(surf,format,halfOfferFormat());
                            plan.layers[l].stride=uint32_t(stride);
                            plan.layers[l].geom=geom;
                            plan.layers[l].video={};
                            plan.layers[l].ubwc=ubwc;
                            plan.layers[l].scaled=geom.scaled();
                            plan.activeMask|=(1u<<l);
                            if(recordRejects && l==0)countFormat(nativeHalf(format,planes)?2:format==0x26424741?1:0);
                        }
                    }
                    if(layersOk) {
                        plan.blank=(plan.activeMask==0u);
                        if(gopCopiedDesktop && !plan.layers[0].updated && !plan.layers[0].active) {
                            // M3: Protect a copied GOP desktop from both background-only blanks and
                            // cursor-only/non-layer-0 compositions that omit layer 0.
                            reason=2;
                        } else if(plan.blank) {
                            if(updated & 0x8000000fu) {
                                if(!mlActive && !snapBackendActive && (plan.background & 0x00ffffffu)!=0u) {
                                    reason=2;
                                } else {
                                    reason=((plan.background & 0x00ffffffu)==0u)?5u:0u;
                                    accepted=true;
                                }
                            } else {
                                reason=2;
                            }
                        } else if(!mlActive && !snapBackendActive) {
                            // Downgraded single-layer copy fallback only represents 1 explicitly updated
                            // BGRA/'&BGA'/'RGhA' layer matching configured transfer over an effective black background.
                            if(mlPlanCopyRepresentable(plan,true,halfCopyTr,gopCopiedDesktop)){reason=0;accepted=true;}
                            else reason=2;
                        } else {
                            bool routeOk=true;
                            const ActiveDpuBackend b=loadActiveDpuBackend();
                            if(b.contended)routeOk=false;
                            else if(snapBackendActive && b.gen==snapBackendStartedGen && b.ops && b.ops->canScanout) {
                                native_dpu::LayerDesc dry[native_dpu::kMaxLayers]={};
                                for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
                                    if(!plan.layers[l].active)continue;
                                    dry[l].active=true;
                                    dry[l].format=plan.layers[l].format;
                                    dry[l].transfer=plan.layers[l].transfer;
                                    dry[l].ubwc=plan.layers[l].ubwc;
                                    dry[l].stride=dry[l].ubwc.active?dry[l].ubwc.pixelPitch:plan.layers[l].stride;
                                    dry[l].iova=0x10000000u+l*0x01000000u;
                                    dry[l].geom=plan.layers[l].geom;
                                    dry[l].video=plan.layers[l].video;
                                    dry[l].mrEligible=!plan.layers[l].video.enabled() && !dry[l].ubwc.active &&
                                                      !plan.layers[l].geom.scaled() &&
                                                      plan.layers[l].format!=native_dpu::kFmtRgba16f &&
                                                      plan.layers[l].transfer==0u;
                                }
                                routeOk=b.ops->canScanout(b.ops->context,dry,maxLayers);
                            }
                            if(routeOk){reason=0;accepted=true;}
                            else reason=3;
                        }
                    }
                }
            }
        }
        return accepted;
    }
    bool mlAdoptUnvalidatedSwap(const OriginalLegacySwapRequest *request) {
        if(!ml || !request)return false;
        ValidatedPlan plan={};
        unsigned reason=0;
        OSObject *firstSurface=nullptr;
        if(!mlBuildSwapPlan(request,true,plan,reason,firstSurface,false)) {
            auto bytes=reinterpret_cast<const unsigned char *>(request);
            OSObject *surfaces[4]={};memcpy(surfaces,bytes+kRequestSurfaces,sizeof(surfaces));
            if(surfaces[0] || surfaces[1] || surfaces[2] || surfaces[3])return false;
            uint32_t updated=0,background=0;
            memcpy(&updated,bytes+kRequestMasks,4);
            memcpy(&background,bytes+kRequestMasks+8,4);
            plan={};
            plan.bgUpdated=(updated & 0x80000000u)!=0u;
            plan.background=plan.bgUpdated?background:ml->curBackground;
            for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
                const bool disableLayer=(((updated>>l)&1u)!=0u);
                const LayerCurState &cur=ml->curLayerState[l];
                plan.layers[l].updated=disableLayer;
                plan.layers[l].active=disableLayer?false:cur.active;
                if(plan.layers[l].active) {
                    plan.layers[l].format=cur.format;
                    plan.layers[l].transfer=cur.transfer;
                    plan.layers[l].stride=cur.stride;
                    plan.layers[l].geom=cur.geom;
                    plan.layers[l].video=cur.video;
                    plan.layers[l].ubwc=cur.ubwc;
                    plan.layers[l].scaled=cur.geom.scaled();
                    plan.activeMask|=(1u<<l);
                }
            }
            plan.blank=(plan.activeMask==0u);
            if(ml->gopHasCopiedDesktop && !plan.layers[0].updated && !plan.layers[0].active)return false;
            if(!plan.blank) {
                const ActiveDpuBackend b=loadActiveDpuBackend();
                if(b.contended)return false;
                if(backendActive && b.gen==backendStartedGen && b.ops && b.ops->canScanout) {
                    native_dpu::LayerDesc dry[native_dpu::kMaxLayers]={};
                    for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
                        if(!plan.layers[l].active)continue;
                        dry[l].active=true;
                        dry[l].format=plan.layers[l].format;
                        dry[l].transfer=plan.layers[l].transfer;
                        dry[l].ubwc=plan.layers[l].ubwc;
                        dry[l].stride=dry[l].ubwc.active?dry[l].ubwc.pixelPitch:plan.layers[l].stride;
                        dry[l].iova=0x10000000u+l*0x01000000u;
                        dry[l].geom=plan.layers[l].geom;
                        dry[l].video=plan.layers[l].video;
                        dry[l].mrEligible=!plan.layers[l].video.enabled() && !dry[l].ubwc.active &&
                                          !plan.layers[l].geom.scaled() &&
                                          plan.layers[l].format!=native_dpu::kFmtRgba16f &&
                                          plan.layers[l].transfer==0u;
                    }
                    if(!b.ops->canScanout(b.ops->context,dry,ml->maxLayers))return false;
                }
            }
        }
        bool hadLegacyValidation=false;
        {
            BackendGuard guard(legacyValLock);
            for(unsigned i=0;i<8;++i)if(validated[i]==request){hadLegacyValidation=true;break;}
        }
        if(!mlStoreValidatedPlan(request,plan,true,true))return false;
        if(!hadLegacyValidation){stat(0);note(1,-1,request);}
        return true;
    }
    bool validateSwapMultiLayer(const OriginalLegacySwapRequest *request) {
        ValidationAdmissionGuard valGuard(this);
        if(!valGuard.admitted) {
            native_legacy_swap_validation_observed(false,1,request,nullptr);
            return false;
        }
        OSObject *firstSurface=nullptr;unsigned reason=1;
        ValidatedPlan plan={};
        const uint64_t initialSpecId=mlSpeculativeId(request);
        bool valid=false,accepted=false,recordedReject=false;
        int hintVictimSlot=-1;
        uint64_t hintVictimId=0u;
        for(unsigned attempt=0;attempt<4u;++attempt) {
            if(!isValidationCurrent(valGuard.admitGen))break;
            firstSurface=nullptr;reason=1;plan={};
            uint64_t snapEpoch=0u,excludeId=0u;
            bool checkVictim=false,cacheFull=false;
            int excludeSlot=-1;
            valid=mlBuildSwapPlan(request,false,plan,reason,firstSurface,!recordedReject,
                                  &snapEpoch,&checkVictim,&excludeSlot,&excludeId,
                                  hintVictimSlot,hintVictimId,&cacheFull);
            if(cacheFull) {
                hintVictimSlot=-1;hintVictimId=0u;
                if(!mlPickEvictionVictimOnLoop(request,&hintVictimSlot,&hintVictimId,valGuard.admitGen)) {
                    reason=2;
                    break;
                }
                continue;
            }
            recordedReject=true;
            if(!valid)break;
            bool epochStale=false;
            accepted=mlCacheValidation(request,plan,snapEpoch,checkVictim,excludeSlot,excludeId,&epochStale,valGuard.admitGen);
            if(accepted || !epochStale)break;
            hintVictimSlot=-1;hintVictimId=0u;
        }
        if(accepted) {
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
            handOffConsole();
#endif
            if(reason==5 && mlSuppliesRequiredUpdates(plan))publishValidationBlankIntent(true,__atomic_add_fetch(&blankIntentSeq,1ull,__ATOMIC_ACQ_REL),valGuard.admitGen);
            else if(reason==0)publishValidationBlankIntent(false,__atomic_add_fetch(&blankIntentSeq,1ull,__ATOMIC_ACQ_REL),valGuard.admitGen);
            stat(0);note(1,-1,request,false);
            atomicMaxU32(&native_legacy_swapstat[15],validatedCount());
        } else if(valid) {
            reason=2;
            if(isValidationCurrent(valGuard.admitGen))mlRemoveValidatedIfId(request,initialSpecId,true);
        } else if(isValidationCurrent(valGuard.admitGen)) {
            mlRemoveValidatedIfId(request,initialSpecId,true);
        }
        native_legacy_swap_validation_observed(accepted,reason,request,firstSurface);
        return accepted;
    }
    bool validateSwap(const OriginalLegacySwapRequest *request) override {
        ValidationAdmissionGuard valGuard(this);
        if(!valGuard.admitted) {
            native_legacy_swap_validation_observed(false,1,request,nullptr);
            return false;
        }
        if(__atomic_load_n(&ml,__ATOMIC_ACQUIRE))return validateSwapMultiLayer(request);
        uint64_t initialSpecGen=0,initialObservedGen=0;
        if(request) {
            constexpr uint8_t kNonSpecFlags=kValFlagGpuBypass|kValFlagCopyStat|kValFlagTerminalFailure|kValFlagConfirmedPendingRetire|kValFlagObservedQueued;
            BackendGuard guard(legacyValLock);
            for(unsigned i=0;i<8;++i) {
                if(validated[i]!=request)continue;
                if(!validatedRetrySince[i] && (validatedFlags[i]&kNonSpecFlags)==0u)
                    initialSpecGen=validatedGen[i];
                else
                    initialObservedGen=validatedGen[i];
                break;
            }
        }
        // Qualified original request fields are packed; use memcpy for each
        // access. Accept one untransformed, nonplanar BGRA/'&BGA'/'RGhA' surface
        // with real original backing memory covering srcRect and dstRect inside
        // the display dimensions. Native 1:1 full-frame swaps take DPU direct
        // scanout; scaled/letterboxed swaps (e.g., AirPlay mirror Mode 37) use
        // the CPU scaled blit onto bootMapping.
        auto bytes=reinterpret_cast<const unsigned char *>(request);
        auto word=[&](unsigned offset){uint32_t value=0;memcpy(&value,bytes+offset,4);return value;};
        OSObject *surface=nullptr;unsigned reason=1;bool accepted=false;
        unsigned enabled=0;PE_parse_boot_argn("offline-legacy-validate",&enabled,sizeof(enabled));
        if(enabled==1 && logicalPmReady() && primary && bootMapping && request) {
            reason=2;OSObject *surfaces[4]={};memcpy(surfaces,bytes+kRequestSurfaces,sizeof(surfaces));surface=surfaces[0];
            uint32_t width=0,height=0;getDisplayDimensions(&width,&height);
            if(surface && surface->metaCast("IOSurface") && !surfaces[1] && !surfaces[2] && !surfaces[3] &&
               native_legacy_single_layer_state(word(kRequestMasks),word(kRequestMasks+4),word(kRequestMasks+8))) {
                reason=3;
                uint32_t srcRect[4]={},dstRect[4]={};
                memcpy(srcRect,bytes+kRequestRect0,sizeof(srcRect));
                memcpy(dstRect,bytes+kRequestRect1,sizeof(dstRect));
                bool options=true;for(unsigned offset=kRequestOptions;offset<=kRequestOptions+8;offset+=4)options=options && word(offset)==0;
                const bool layer0Ok=word(0x268u)==0u && word(0x214u)<=1u &&
                                    (word(0x258u)&0x7fffffffu)==0u && (bytes[0x22du+8u]&1u)==0u;
                if(width && height &&
                   native_legacy_rect_in_bounds(srcRect,16384,16384) &&
                   native_legacy_rect_in_bounds(dstRect,width,height) &&
                   options && layer0Ok && word(kRequestDims)==width && word(kRequestDims+4)==height) {
                    reason=4;
                    IOMemoryDescriptor *memory=native_legacy_surface_descriptor(surface);
                    const uint64_t surfW=native_legacy_surface_width(surface),surfH=native_legacy_surface_height(surface);
                    const uint32_t format=native_legacy_surface_format(surface),planes=native_legacy_surface_planes(surface);
                    const uint32_t bpp=nativeHalf(format,planes)?8u:4u;
                    if(native_legacy_rect_in_bounds(srcRect,surfW,surfH) &&
                       nativeScanoutFormat(format,planes) &&
                       memory && memory->metaCast("IOMemoryDescriptor") &&
                       native_legacy_surface_bounds_bpp(srcRect[0]+srcRect[2],srcRect[1]+srcRect[3],bpp,
                           nativeSurfaceStride(surface),
                           native_legacy_surface_allocation(surface),memory->getLength())) {
                        reason=0;accepted=true;
                        countFormat(nativeHalf(format,planes)?2:format==0x26424741?1:0);
                    } else {
                        if(!nativeScanoutFormat(format,planes)) {countFormat(3);__atomic_store_n(&native_legacy_formats[4],format,__ATOMIC_RELAXED);}
                        native_legacy_surface_rejected(surfW,surfH,format,planes,nativeSurfaceStride(surface),
                            native_legacy_surface_allocation(surface),memory?memory->getLength():0);
                    }
                }
            }
        }
        if(!accepted && reason==2 && !surface && enabled==1) {
            // No surface in any slot and every updated layer disabled over black: present a blank screen.
            OSObject *none[4]={};memcpy(none,bytes+kRequestSurfaces,sizeof(none));
            uint32_t width=0,height=0;getDisplayDimensions(&width,&height);
            bool options=true;for(unsigned offset=kRequestOptions;offset<=kRequestOptions+8;offset+=4)options=options && word(offset)==0;
            if(!none[0] && !none[1] && !none[2] && !none[3] && width && height && options &&
               word(kRequestDims)==width && word(kRequestDims+4)==height && native_legacy_blank_state(word(kRequestMasks),word(kRequestMasks+4),word(kRequestMasks+8))) {
                reason=5;accepted=true;
            }
        }
        if(accepted) {
            if(!addValidated(request,valGuard.admitGen)) {
                accepted=false;
                reason=2;
            }
        }
        if(accepted){
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
            handOffConsole();
#endif
            if(reason==5)publishValidationBlankIntent(true,__atomic_add_fetch(&blankIntentSeq,1ull,__ATOMIC_ACQ_REL),valGuard.admitGen);
            else if(reason==0)publishValidationBlankIntent(false,__atomic_add_fetch(&blankIntentSeq,1ull,__ATOMIC_ACQ_REL),valGuard.admitGen);
            stat(0);note(1,-1,request,false);atomicMaxU32(&native_legacy_swapstat[15],validatedCount());}
        else if(isValidationCurrent(valGuard.admitGen) && (initialSpecGen || initialObservedGen))
            rejectLegacyValidatedOffLoop(request,initialSpecGen,true,0ull,initialObservedGen);
        native_legacy_swap_validation_observed(accepted,reason,request,surface);return accepted;
    }
    // The original slot-188 caller passes a uint32_t output and consumes an
    // IOReturn. Its implementation assumes an AppleARMIODevice provider.
    // Query our actual generic provider instead; GOP supplies no dot pitch.
    IOReturn getDotPitch(uint32_t *pitch) override {
        if(!pitch)return kIOReturnBadArgument;
        *pitch=0;IOService *provider=getProvider();if(!provider)return kIOReturnNotReady;
        OSObject *property=provider->getProperty("dot-pitch");
        if(!property)return kIOReturnNotFound;
        OSData *data=OSDynamicCast(OSData,property);
        if(!data || data->getLength()!=sizeof(*pitch))return kIOReturnBadArgument;
        memcpy(pitch,data->getBytesNoCopy(),sizeof(*pitch));return kIOReturnSuccess;
    }
    // Selector 74: advertise the 3 FrameInfo keys that map 1:1 to SwapInfo & doSwapInfoNotify
    // with *mask=0 (*flags=0 -> classic OSAsyncReference64 transport). Gate with legacy-frame-info=0/1.
    IOReturn supportedFrameInfo(uint32_t index,uint32_t *count,char *key,uint32_t *mask) override {
        native_legacy_c2_stats[0]=native_legacy_c2_stats[0]+1;
        if(!count || !key || !mask)return kIOReturnBadArgument;
        *count=0;*mask=0;bzero(key,64);
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
        if(!legacyFrameInfoEnabled())return kIOReturnUnsupported;
        static const char kKeys[3][24] __attribute__((section("__DATA_CONST,__const")))={
            "Presentation_time",
            "Presentation_delta",
            "Requested_presentation",
        };
        *count=3;
        if(index>=3)return kIOReturnBadArgument;
        memcpy(key,kKeys[index],sizeof(kKeys[index]));
        return kIOReturnSuccess;
#else
        (void)index;
        return kIOReturnUnsupported;
#endif
    }
    IOReturn newUserClient(task_t task,void *security,UInt32 type,IOUserClient **client) override {
        native_legacy_client_enter(task,type);
        IOReturn status=IOMobileFramebufferLegacy::newUserClient(task,security,type,client);
        native_legacy_client_observed(status,status==kIOReturnSuccess && client?*client:nullptr);return status;
    }
    bool startHardware() override {
        unsigned enabled=0;
        PE_parse_boot_argn("offline-legacy-gop",&enabled,sizeof(enabled));
        if(enabled!=1)return false;
        PE_Video video={};IOService *provider=getProvider();
        if(!provider || PE_current_console(&video) || !video.v_baseAddr ||
           !video.v_width || !video.v_height || video.v_depth!=32 || video.v_rotate ||
           video.v_width>16384 || video.v_height>16384 || video.v_rowBytes<video.v_width*4 ||
           video.v_rowBytes>UINT64_MAX/video.v_height)return false;
        IOMemoryMap *mapping=provider->mapDeviceMemoryWithIndex(0,kIOMapInhibitCache);
        if(!mapping)return false;
        bool valid=mapping->getVirtualAddress() && mapping->getPhysicalAddress()==video.v_baseAddr &&
                   mapping->getLength()==video.v_rowBytes*video.v_height;
        if(valid) {
            installBootDimensions((uint32_t)video.v_width,(uint32_t)video.v_height);
            uint32_t width=0,height=0;getDisplayDimensions(&width,&height);
            valid=width==video.v_width && height==video.v_height;
            if(valid) {
                const bool isPrim=(video.v_display==1);
                if(isPrim && !promotePrimarySingleton(__atomic_load_n(&activeStartupGen,__ATOMIC_ACQUIRE))) {
                    valid=false;
                }
            }
            if(valid) {
                OSSafeReleaseNULL(bootMapping);bootMapping=mapping;mapping=nullptr;
                { BackendGuard guard(gBlankIntentLock); primary=video.v_display==1; }
                startedAsPrimary=primary;
                valid=native_legacy_gop_mapping_observed(this,bootMapping,width,height);
#if defined(NATIVE_LEGACY_DEFAULT_SURFACE) && NATIVE_LEGACY_DEFAULT_SURFACE
                // The family calls its void slot 316 after startHardware. Our backend supplies the client's default surface.
                if(valid)valid=installDefaultSurface(width,height);
#endif
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
                if(valid && !publishDisplayAttributes(width,height))IOLog("NativeLegacyDisplay: display attributes not published\n");
                if(valid)publishDisplayContainer(width,height);
                // The panel is always connected: reported plugged in, as Apple's virtual-machine display does in start_hardware. While the
                // state stays unplugged, WindowServer keeps this display disabled and composites a virtual main display (macOS-DroidVM).
                if(valid && legacyRelbufInfoEnabled())setProperty("SupportRelbufInfoCb",1ULL,32);
                if(valid)native_legacy_hotplug_notify(this,1);
#endif
            }
        }
        OSSafeReleaseNULL(mapping);return valid;
    }
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
    static bool putNumber(OSDictionary *d,const char *key,uint64_t value,unsigned bits=32) {
        OSNumber *n=OSNumber::withNumber(value,bits);bool ok=n && d->setObject(key,n);OSSafeReleaseNULL(n);return ok;
    }
    static bool putString(OSDictionary *d,const char *key,const char *value) {
        OSString *v=OSString::withCString(value);bool ok=v && d->setObject(key,v);OSSafeReleaseNULL(v);return ok;
    }
    static OSDictionary *point(uint32_t x,uint32_t y) {
        OSDictionary *d=OSDictionary::withCapacity(3);
        if(d && (!putNumber(d,"X",x) || !putNumber(d,"Y",y)))OSSafeReleaseNULL(d);
        return d;
    }
    static bool putPoint(OSDictionary *d,const char *key,uint32_t x,uint32_t y) {
        OSDictionary *v=point(x,y);bool ok=v && d->setObject(key,v);OSSafeReleaseNULL(v);return ok;
    }
    // The display as macOS reads it: one timing element and one color element, the display attributes, the transport and the
    // source and scaling limits, as the virtual-machine display (AppleParavirtDisplay) publishes them for its single mode.
    // What is measured: the active size is the GOP mode this backend scans out, the refresh rate is the rate of its own refresh
    // tick (vsync=, 60 by default). What is derived: the blanking, from the CVT reduced-blanking rule for that size (a GOP display
    // has no timing generator), and the pixel clock from it. The color element is 8-bit RGB SDR with sRGB chromaticities. The
    // physical size comes only from the provider's dot pitch; without one it is left out, as no panel size is known here.
    bool publishDisplayAttributes(uint32_t width,uint32_t height) {
        unsigned hz=60;PE_parse_boot_argn("vsync",&hz,sizeof(hz));if(!hz || hz>240)hz=60;
        uint8_t timingData[80]={};
        uint32_t hTotal=width+160,vTotal=height+23;
        auto word=[&](unsigned offset,uint32_t value){memcpy(timingData+offset,&value,4);};
        word(4,hTotal);word(8,width);word(12,32);word(16,80);word(20,48);word(28,1);
        word(36,vTotal);word(40,height);word(44,6);word(48,14);word(52,3);word(56,hz<<16);
        word(68,(uint32_t)((uint64_t)hTotal*vTotal*hz));
        OSObject *timing=native_legacy_ioav_timing(timingData,2,4);
        OSObject *color=native_legacy_ioav_color(2,8,0,0,0,16,false,nullptr,nullptr,nullptr,nullptr);
        OSDictionary *attributes=OSDictionary::withCapacity(16),*product=OSDictionary::withCapacity(8),*chromaticity=OSDictionary::withCapacity(3);
        OSDictionary *white=point(20493,21561),*transport=OSDictionary::withCapacity(2),*source=OSDictionary::withCapacity(5),*scaling=OSDictionary::withCapacity(2);
        OSArray *colors=OSArray::withCapacity(1),*timings=OSArray::withCapacity(1),*timingColors=OSArray::withCapacity(1);
        bool done=false;
        do {
            if(!timing || !color || !attributes || !product || !chromaticity || !white || !transport || !source || !scaling ||
               !colors || !timings || !timingColors)break;
            auto ident=[](OSObject *element,uint64_t id){
                auto base=reinterpret_cast<uint8_t *>(element);uint32_t score=(uint32_t)id;
                memcpy(base+kIOAVElementID,&id,8);memcpy(base+kIOAVElementScore,&score,4);
            };
            ident(color,kDisplayColorID);ident(timing,kDisplayTimingID);
            if(!colors->setObject(color) || !timingColors->setObject(color) || !timings->setObject(timing))break;
            native_legacy_ioav_timing_colors(timing,timingColors);
            if(!putString(product,"ManufacturerID","UNX") || !putNumber(product,"ProductID",0) || !putNumber(product,"SerialNumber",0) ||
               !putString(product,"ProductName","UniXNU Display"))break;
            if(!putPoint(chromaticity,"Red",41943,21627) || !putPoint(chromaticity,"Green",19661,39322) ||
               !putPoint(chromaticity,"Blue",9830,3932) || !putNumber(white,"Gamma",144179))break;
            if(!attributes->setObject("SupportsPQEOTF",kOSBooleanFalse) || !attributes->setObject("ProductAttributes",product) ||
               !attributes->setObject("Chromaticity",chromaticity) || !attributes->setObject("DefaultColorSpaceIsSRGB",kOSBooleanFalse) ||
               !attributes->setObject("DefaultWhitePoint",white) || !attributes->setObject("SupportsStandby",kOSBooleanTrue) ||
               !putNumber(attributes,"ContinuousFrequencySupport",3) ||
               !putNumber(attributes,"NativeFormatHorizontalPixels",width) || !putNumber(attributes,"NativeFormatVerticalPixels",height) ||
               !putNumber(attributes,"PreciseAspectRatio",((uint64_t)width<<16)/height))break;
            uint32_t pitch=0;
            if(getDotPitch(&pitch)==kIOReturnSuccess && pitch) {
                // Dot pitch in dots per inch; image size in centimetres.
                if(!putNumber(attributes,"MaxHorizontalImageSize",(width*254ULL/pitch+50)/100) ||
                   !putNumber(attributes,"MaxVerticalImageSize",(height*254ULL/pitch+50)/100))break;
            }
            if(!putString(transport,"Upstream","Other") || !putString(transport,"Downstream","Other"))break;
            if(!putNumber(source,"MaxSrcBufferWidth",16384) || !putNumber(source,"MaxSrcBufferHeight",16384) ||
               !putNumber(source,"MaxSrcRectWidth",8192) || !putNumber(source,"MaxSrcRectTotal",0) ||
               !putNumber(source,"IOMFBMaxCompressedSizeInBytes",0))break;
            if(!putNumber(scaling,"RGBLayer_MinScaleFraction",4) || !putNumber(scaling,"RGBLayer_MaxScale",4))break;
            done=setProperty("DisplayAttributes",attributes) && setProperty("Transport",transport) && setProperty("ColorElements",colors) &&
                 setProperty("TimingElements",timings) && setProperty("PreferredTimingElements",timings) &&
                 setDigitalOutMode(kDisplayColorID,kDisplayTimingID)==kIOReturnSuccess &&
                 setProperty("IOMFBMaxSrcPixels",source) && setProperty("IOMFBScalingLimits",scaling);
        } while(false);
        OSSafeReleaseNULL(attributes);OSSafeReleaseNULL(product);OSSafeReleaseNULL(chromaticity);OSSafeReleaseNULL(white);
        OSSafeReleaseNULL(transport);OSSafeReleaseNULL(source);OSSafeReleaseNULL(scaling);OSSafeReleaseNULL(colors);
        OSSafeReleaseNULL(timings);OSSafeReleaseNULL(timingColors);OSSafeReleaseNULL(color);OSSafeReleaseNULL(timing);
        return done;
    }
    // The display's container identifier, as macOS ties a touch screen to its display: WindowServer (WSHIDDisplayEventListener) takes
    // a digitizer's kUSBContainerID string as a UUID and finds the display whose CoreDisplay container ID equals it
    // (CGXDisplayDeviceWithContainerID). CoreDisplay reads that ID (IODisplayCreateInfoDictionary, "ContainerID") from the IODisplayEDID of
    // the first IODisplay at or below the display's service: the Container ID data block (tag 0x29, revision 0, 16 bytes) of a
    // DisplayID extension (tag 0x70). So a display object of the original IOGraphicsFamily class, never started or registered (no
    // IOGraphics display behavior), sits below this framebuffer with a 256-byte EDID: a base block describing the scanned-out mode
    // (the same derived timing as the timing element) and that extension. The touch screen (ShengHidInput) publishes the same UUID.
    static void containerID(uint8_t uuid[16]) {
        // FNV-1a of /chosen/unique-chip-id, then of the label; name-based (version 5 bits), RFC 4122 variant. The touch device makes it the
        // same way (NativeHidInput.cpp); without a chip id both use the label alone.
        uint64_t seed=0;
        if(IORegistryEntry *chosen=IORegistryEntry::fromPath("/chosen",gIODTPlane)) {
            OSData *id=OSDynamicCast(OSData,chosen->getProperty("unique-chip-id"));
            if(id && id->getLength()>=sizeof(seed))memcpy(&seed,id->getBytesNoCopy(),sizeof(seed));
            chosen->release();
        }
        static const char label[]="builtin-display-container";
        uint64_t h=0xcbf29ce484222325ull;
        for(unsigned i=0;i<8;++i)h=(h^((seed>>(8*i))&0xff))*0x100000001b3ull;
        for(unsigned half=0;half<2;++half) {
            for(const char *c=label;*c;++c)h=(h^(uint8_t)*c)*0x100000001b3ull;
            h=(h^half)*0x100000001b3ull;
            for(unsigned i=0;i<8;++i)uuid[half*8+i]=(uint8_t)(h>>(8*i));
        }
        uuid[6]=(uint8_t)((uuid[6]&0x0f)|0x50);uuid[8]=(uint8_t)((uuid[8]&0x3f)|0x80);
    }
    void publishDisplayContainer(uint32_t width,uint32_t height) {
        uint8_t edid[256]={};
        static const uint8_t header[8]={0x00,0xff,0xff,0xff,0xff,0xff,0xff,0x00};
        memcpy(edid,header,8);
        edid[8]=0x55;edid[9]=0xd8;            // manufacturer "UNX", as the display attributes' ManufacturerID
        edid[10]=0x01;                         // product 1
        edid[17]=2026-1990;edid[18]=1;edid[19]=4;   // EDID 1.4
        edid[20]=0xa0;                         // digital, 8 bits per color
        uint32_t pitch=0;
        uint32_t widthMm=0,heightMm=0;
        if(getDotPitch(&pitch)==kIOReturnSuccess && pitch){widthMm=(uint32_t)(width*254ULL/pitch/10);heightMm=(uint32_t)(height*254ULL/pitch/10);}
        edid[21]=(uint8_t)((widthMm+5)/10>255?255:(widthMm+5)/10);edid[22]=(uint8_t)((heightMm+5)/10>255?255:(heightMm+5)/10);
        edid[23]=120;                          // gamma 2.2
        edid[24]=0x02;                         // RGB 4:4:4; the preferred timing is the native mode
        static const uint8_t srgb[10]={0xee,0x91,0xa3,0x54,0x4c,0x99,0x26,0x0f,0x50,0x54};
        memcpy(edid+25,srgb,10);
        for(unsigned i=38;i<54;++i)edid[i]=0x01;   // no standard timings
        // Detailed timing: the derived reduced-blanking timing of publishDisplayAttributes (blanking 160 x 23, sync 32 x 6, front 48 x 3).
        unsigned hz=60;PE_parse_boot_argn("vsync",&hz,sizeof(hz));if(!hz || hz>240)hz=60;
        const uint32_t hBlank=160,vBlank=23,hFront=48,hSync=32,vFront=3,vSync=6;
        uint64_t clock=(uint64_t)(width+hBlank)*(height+vBlank)*hz/10000;if(clock>0xffff)clock=0xffff;
        uint8_t *d=edid+54;
        d[0]=(uint8_t)clock;d[1]=(uint8_t)(clock>>8);
        d[2]=(uint8_t)width;d[3]=(uint8_t)hBlank;d[4]=(uint8_t)(((width>>8)&0xf)<<4|((hBlank>>8)&0xf));
        d[5]=(uint8_t)height;d[6]=(uint8_t)vBlank;d[7]=(uint8_t)(((height>>8)&0xf)<<4|((vBlank>>8)&0xf));
        d[8]=(uint8_t)hFront;d[9]=(uint8_t)hSync;d[10]=(uint8_t)((vFront&0xf)<<4|(vSync&0xf));d[11]=0;
        d[12]=(uint8_t)widthMm;d[13]=(uint8_t)heightMm;d[14]=(uint8_t)(((widthMm>>8)&0xf)<<4|((heightMm>>8)&0xf));
        d[17]=0x1a;                            // digital separate sync, h- v+ (CVT reduced blanking)
        static const uint8_t name[18]={0,0,0,0xfc,0,'U','n','i','X','N','U','\n',' ',' ',' ',' ',' ',' '};
        memcpy(edid+72,name,18);
        for(unsigned at=90;at<126;at+=18)edid[at+3]=0x10;   // dummy descriptors
        edid[126]=1;
        uint8_t *x=edid+128;
        x[0]=0x70;x[1]=0x20;x[2]=19;x[3]=0;x[4]=0;   // DisplayID 2.0 section: 19 bytes of data blocks
        x[5]=0x29;x[6]=0;x[7]=16;containerID(x+8);
        unsigned sum=0;for(unsigned i=1;i<24;++i)sum+=x[i];x[24]=(uint8_t)(0x100-(sum&0xff));
        for(unsigned block=0;block<2;++block) {
            unsigned total=0;for(unsigned i=0;i<127;++i)total+=edid[block*128+i];edid[block*128+127]=(uint8_t)(0x100-(total&0xff));
        }
        // The display's UUID, read by QuartzCore's IOMFB display (IOMobileFramebufferCopyProperty "IOMFBUUID", a string) before it makes
        // one up. WindowServer ties a touch screen to the display whose UUID is the digitizer's "displayUUID" property
        // (WSHIDDisplayEventListener::handle_digitizer_added; macOS run41: "no usable displayUUID property; treating as no digitizer
        // added"), so the framebuffer gives the one the touch device publishes: the container UUID.
        {
            uint8_t u[16];containerID(u);char text[37];
            snprintf(text,sizeof(text),"%02X%02X%02X%02X-%02X%02X-%02X%02X-%02X%02X-%02X%02X%02X%02X%02X%02X",u[0],u[1],u[2],u[3],u[4],u[5],u[6],u[7],
                     u[8],u[9],u[10],u[11],u[12],u[13],u[14],u[15]);
            setProperty("IOMFBUUID",text);
        }
        OSData *data=OSData::withBytes(edid,sizeof(edid));
        if(!data)return;
        setProperty("NativeDisplayEDID",data);   // kept for the worker below, which attaches the display object
        data->release();
        retain();
        thread_t thread=nullptr;
        if(kernel_thread_start(attachDisplayObject,this,&thread)==KERN_SUCCESS)thread_deallocate(thread);
        else release();
    }
    // The IODisplay class is IOGraphicsFamily's, loaded here if nothing has loaded it yet (outside the framebuffer's start).
    static void attachDisplayObject(void *context,wait_result_t) {
        NativeLegacyDisplay *self=static_cast<NativeLegacyDisplay *>(context);
        const OSReturn loaded=OSKextLoadKextWithIdentifier("com.apple.iokit.IOGraphicsFamily");
        OSObject *object=(loaded==kOSReturnSuccess || loaded==kOSKextReturnStartStopError)?OSMetaClass::allocClassWithName("IODisplay"):nullptr;
        IOService *display=OSDynamicCast(IOService,object);
        OSData *edid=OSDynamicCast(OSData,self->getProperty("NativeDisplayEDID"));
        bool attached=false;
        if(display && edid && display->init()) {
            const uint8_t *bytes=static_cast<const uint8_t *>(edid->getBytesNoCopy());
            display->setProperty("IODisplayEDID",edid);
            display->setProperty("DisplayVendorID",(unsigned long long)(bytes[8]<<8|bytes[9]),32);
            display->setProperty("DisplayProductID",(unsigned long long)(bytes[10]|bytes[11]<<8),32);
            display->setName("NativeDisplay");
            attached=display->attach(self);
        }
        IOLog("NativeLegacyDisplay: display object %s (kext %d)\n",attached?"attached":"not attached",(int)loaded);
        OSSafeReleaseNULL(object);
        self->release();
        thread_terminate(current_thread());
    }
    // Family slots whose IOMobileFramebufferLegacy code answers kIOReturnUnsupported and that macOS's display clients call to bring
    // the display up, implemented as the virtual-machine display does. The mode is the one color and timing element published
    // above; the active size stays the GOP mode the backend scans out.
    // Real Apple Silicon Macs report 0 (no color remap); a non-zero value makes QuartzCore's IOMFBDisplay::copy_surface()
    // disable Metal GPU cloning and require an AppleM2Scaler device, freezing the built-in screen when mirroring.
    uint32_t colorRemapMode=0;
    IOReturn setDigitalOutMode(uint32_t colorID,uint32_t timingID) override {
        if(colorID!=kDisplayColorID || timingID!=kDisplayTimingID)return kIOReturnBadArgument;
        uint32_t width=0,height=0;getDisplayDimensions(&width,&height);
        setProperty("DisplayWidth",width,32);setProperty("DisplayHeight",height,32);setProperty("DPTimingModeId",timingID,32);
        return kIOReturnSuccess;
    }
#if defined(NATIVE_LEGACY_DIGITAL_MODE_BLOCK) && NATIVE_LEGACY_DIGITAL_MODE_BLOCK
    IOReturn getDigitalModeBlock(task_t,uint32_t block,uint32_t offset,const uint64_t *,uint32_t parameterCount,uint8_t *output,size_t length) const override {
        // macOS IOMobileFramebufferGetDigitalOutMode queries the fixed 44-byte block 65.
        if(block!=65)return kIOReturnUnsupported;
        const uint32_t mode[11]={0,uint32_t(kDisplayColorID),uint32_t(kDisplayTimingID)};
        if(offset!=0 || parameterCount!=0 || !output || length!=sizeof(mode))return kIOReturnBadArgument;
        if(!primary || !bootMapping)return kIOReturnNotReady;
        memcpy(output,mode,sizeof(mode));
        return kIOReturnSuccess;
    }
#endif
    IOReturn setDisplayDevice(uint32_t) override {return kIOReturnSuccess;}
    // No gamma or color-matrix hardware: the scanout is the surface as given. By default (legacy-hw-color=1),
    // accept gamma and color-matrix calls with kIOReturnSuccess (as Apple's virtual-machine display does):
    // returning kIOReturnUnsupported causes macOS WindowServer to log "IOMFB was not able to set accessibility
    // matrix." every ~18 ms and spin continuously. Pass legacy-hw-color=0 to answer kIOReturnUnsupported for
    // color-pipeline experiments.
    int8_t hwColorCached=-1;
    bool legacyHwColorEnabled() {
        int8_t cached=__atomic_load_n(&hwColorCached,__ATOMIC_ACQUIRE);
        if(cached<0) {
            static const char kArg[] __attribute__((section("__DATA_CONST,__const")))="legacy-hw-color";
            unsigned v=1;PE_parse_boot_argn(kArg,&v,sizeof v);
            cached=(v!=0)?1:0;
            __atomic_store_n(&hwColorCached,cached,__ATOMIC_RELEASE);
        }
        return cached!=0;
    }
    IOReturn setGammaTable(void *) override {return legacyHwColorEnabled()?kIOReturnSuccess:kIOReturnUnsupported;}
    IOReturn setColorRemapMode(uint32_t mode) override {colorRemapMode=mode;return kIOReturnSuccess;}
    IOReturn getColorRemapMode(uint32_t *mode) override {if(!mode)return kIOReturnBadArgument;*mode=colorRemapMode;return kIOReturnSuccess;}
    IOReturn swapSetColorMatrix(void *,uint32_t,uint32_t) override {return legacyHwColorEnabled()?kIOReturnSuccess:kIOReturnUnsupported;}
#endif
#define LEAF(n) __attribute__((noreturn,noinline)) void opaque##n() override { native_legacy_backend_guard(n,this,__builtin_return_address(0)); }
    NATIVE_LEGACY_LEAVES(LEAF)
#undef LEAF
};
OSDefineMetaClassAndStructors(NativeLegacyDisplay,IOMobileFramebufferLegacy)
extern "C" IOReturn native_legacy_relbuf_notify(void *display,uint32_t swapID,uint64_t time1,uint64_t time2) {
    if(!display || !swapID)return kIOReturnBadArgument;
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
    const IOReturn rc=native_legacy_relbufinfo_notify_dispatch(display,swapID,time1,time2);
    if(rc==kIOReturnSuccess)__atomic_fetch_add(&native_legacy_relbuf_notified,1ull,__ATOMIC_RELAXED);
    return rc;
#else
    (void)time1;(void)time2;
    return kIOReturnUnsupported;
#endif
}
extern "C" bool native_dpu_drain_pending_stops(void) {
    return drainPendingBackendStops()==DrainStopStatus::Ok;
}
// gRegistryGate is held through the final callback, including stop. A second
// unregister of A arriving after A -> B publication joins that same barrier
// before testing the current pointer. Callbacks must not mutate the registry.
static void publishDpuBackend(const NativeDpuBackendOps *next) {
    const auto *old=__atomic_load_n(&gDpuBackendOps,__ATOMIC_ACQUIRE);
    if(old==next)return;
    const uint64_t gen=__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE);
    auto &retiring=gBackendGenerations[gen&1];
    {
        BackendGuard guard(gLifecycleLock);
        __atomic_add_fetch(&gDpuBackendSeq,1ull,__ATOMIC_SEQ_CST);
        retiring.closing=true;
        gBackendGenerations[(gen+1)&1].closing=false;
        if(next && next->querySurfaceFences)__atomic_store_n(&gBackendFenceRequired,true,__ATOMIC_RELEASE);
        __atomic_store_n(&gDpuBackendOps,next,__ATOMIC_RELEASE);
        __atomic_store_n(&gDpuBackendGen,gen+1,__ATOMIC_RELEASE);
        __atomic_add_fetch(&gDpuBackendSeq,1ull,__ATOMIC_SEQ_CST);
    }
    if(!old)return;
    while(__atomic_load_n(&retiring.refs,__ATOMIC_SEQ_CST))backendWait();
    captureRetiringScanoutKeysLocked(gen);
    // Closing excludes new ordinary claims. All starting/draining owners
    // held a reference, so only an active or pending obligation can remain.
    (void)drainPendingBackendStops(false,gen);
}
extern "C" int native_dpu_register_backend(const NativeDpuBackendOps *ops) {
    if(!nativeDpuBackendOpsValid(ops))return -1;
    {
        BackendGuard guard(gRegistryGate);
        publishDpuBackend(ops);
    }
    (void)drainPendingBackendStops();
    if(&native_adreno_scanout_released)native_adreno_scanout_released();
    return 0;
}
extern "C" void native_dpu_unregister_backend(const NativeDpuBackendOps *ops) {
    {
        BackendGuard guard(gRegistryGate);
        if(__atomic_load_n(&gDpuBackendOps,__ATOMIC_ACQUIRE)==ops)publishDpuBackend(nullptr);
    }
    if(&native_adreno_scanout_released)native_adreno_scanout_released();
}
extern "C" const NativeDpuBackendOps *native_dpu_active_backend(void) {
    // ABI identity token only. Capability reads and dispatch require a generation pin.
    const ActiveDpuBackend backend=loadActiveDpuBackend();
    return backend.ops;
}
// Global backend query shims for external callers (valid independently of display startup).
extern "C" bool native_dpu_scanout_busy(uint64_t surfaceKey) {
    const ActiveDpuBackend b=loadActiveDpuBackend();
    if(b.contended)return true;
    for(unsigned tries=0;;++tries) {
        const uint64_t seq=__atomic_load_n(&gRetiringSeq,__ATOMIC_SEQ_CST);
        if(!(seq&1ull)) {
            // Retry a negative backend result if publication changed underneath it.
            if(b.ops && b.ops->scanoutBusy && b.ops->scanoutBusy(b.ops->context,surfaceKey))return true;
            if(!surfaceKey)return false;
            bool hit=__atomic_load_n(&gRetiringOverflow,__ATOMIC_ACQUIRE) ||
                __atomic_load_n(&gPinnedAnchor,__ATOMIC_ACQUIRE)==surfaceKey ||
                __atomic_load_n(&gPinnedPhysical,__ATOMIC_ACQUIRE)==surfaceKey;
            const uint32_t pending=__atomic_load_n(&gPendingSubmitSlotMask,__ATOMIC_ACQUIRE);
            const uint32_t mask=__atomic_load_n(&gProtectedSlotMask,__ATOMIC_ACQUIRE);
            for(unsigned k=0;k<kProtectedScanoutSlots && !hit;++k) {
                const uint32_t bit=1u<<k;
                if(pending&bit) {
                    hit=__atomic_load_n(&gPendingSubmitAnchor[k],__ATOMIC_ACQUIRE)==surfaceKey ||
                        __atomic_load_n(&gPendingSubmitPhysical[k],__ATOMIC_ACQUIRE)==surfaceKey;
                }
                if(hit || !(mask&bit))continue;
                if(b.ops && b.ops->scanoutBusy && b.gen &&
                   __atomic_load_n(&gProtectedSlotBackendGen[k],__ATOMIC_ACQUIRE)==b.gen)continue;
                hit=__atomic_load_n(&gProtectedSlotAnchor[k],__ATOMIC_ACQUIRE)==surfaceKey ||
                    __atomic_load_n(&gProtectedSlotPhysical[k],__ATOMIC_ACQUIRE)==surfaceKey;
            }
            const unsigned count=__atomic_load_n(&gRetiringKeyCount,__ATOMIC_ACQUIRE);
            for(unsigned i=0;i<count && !hit;++i)
                hit=__atomic_load_n(&gRetiringKeys[i].key,__ATOMIC_ACQUIRE)==surfaceKey;
            if(seq==__atomic_load_n(&gRetiringSeq,__ATOMIC_SEQ_CST))return hit;
        }
        if(tries>=15) {
            // Publish before rechecking. Either the writer sees our request
            // or its even sequence is visible and we read the finished state.
            __atomic_store_n(&gRetiringReaderContended,1u,__ATOMIC_SEQ_CST);
            if(__atomic_load_n(&gRetiringSeq,__ATOMIC_SEQ_CST)&1ull)return true;
        }
    }
}
extern "C" bool native_adreno_scanout_busy(uint64_t surfaceKey) {
    return native_dpu_scanout_busy(surfaceKey);
}
extern "C" void native_dpu_scanout_released(void) {
    const ActiveDpuBackend b=loadActiveDpuBackend();
    if(b.ops && b.ops->scanoutReleased)b.ops->scanoutReleased(b.ops->context);
    if(&native_adreno_scanout_released)native_adreno_scanout_released();
}
// M-new-6: Acquire a retained, generation-checked operation reference under brief gSnapshotLock
// and ALWAYS drop gSnapshotLock BEFORE dispatching to the work loop or external backend callbacks.
struct DirectDisplayOpRef {
    NativeLegacyDisplay *display=nullptr;
    uint64_t gen=0;
    int threadSlot=-1;
    bool active=false;
    DirectDisplayOpRef()=default;
    DirectDisplayOpRef(const DirectDisplayOpRef &)=delete;
    DirectDisplayOpRef &operator=(const DirectDisplayOpRef &)=delete;
    bool acquire() {
        IOLock *lock=__atomic_load_n(&gSnapshotLock,__ATOMIC_ACQUIRE);
        if(!lock)return false;
        IOLockLock(lock);
        NativeLegacyDisplay *d=__atomic_load_n(&gDirectDisplay,__ATOMIC_ACQUIRE);
        if(d && !gDirectDisplayClosing) {
            d->retain();
            display=d;
            gen=__atomic_load_n(&gDirectDisplayGen,__ATOMIC_ACQUIRE);
            __atomic_add_fetch(&gDirectDisplayOps,1u,__ATOMIC_SEQ_CST);
            active=true;
        }
        IOLockUnlock(lock);
        if(active)gDirectDisplayOpThreads.enter(currentThreadToken(),threadSlot);
        return active;
    }
    void release() {
        if(!active)return;
        active=false;
        gDirectDisplayOpThreads.leave(threadSlot);
        threadSlot=-1;
        NativeLegacyDisplay *d=display;
        display=nullptr;
        gen=0;
        if(d)d->release();
        __atomic_sub_fetch(&gDirectDisplayOps,1u,__ATOMIC_SEQ_CST);
    }
    ~DirectDisplayOpRef() {release();}
};
extern "C" void native_legacy_direct_snapshot(void) {
    DirectDisplayOpRef ref;
    if(!ref.acquire())return;
    ref.display->snapshotLocked(ref.gen);
}
extern "C" bool native_legacy_display_prepare_sleep_replace(uint32_t sleep_gen) {
    if(!sleep_gen || !&sheng_display_standby_sleep_replace_gen ||
       sheng_display_standby_sleep_replace_gen()!=sleep_gen)
        return false;
    DirectDisplayOpRef ref;
    if(!ref.acquire())return false;
    return ref.display->prepareSleepReplace(sleep_gen,ref.gen);
}
extern "C" void native_legacy_display_note_system_wake_recovery(uint32_t wake_gen,bool pre_sleep_replaced) {
    DirectDisplayOpRef ref;
    if(ref.acquire())ref.display->noteSystemWakeRecovery(wake_gen,pre_sleep_replaced,ref.gen);
    else advanceWakeDisplayCycle(true,wake_gen);
}
extern "C" bool native_legacy_display_has_confirmed_wake_frame(uint32_t wake_gen) {
    return queryConfirmedWakeState(wake_gen,false,false);
}
extern "C" bool native_legacy_display_has_confirmed_cycle_frame(uint32_t wake_gen,bool allow_prewake) {
    return queryConfirmedWakeState(wake_gen,false,allow_prewake);
}
IOService *native_legacy_display_allocate(void) {return new NativeLegacyDisplay;}
extern "C" bool native_legacy_gpu_offer_admit(void *display) {return display && static_cast<NativeLegacyDisplay *>(display)->admitGpuOffer();}
extern "C" void native_legacy_gpu_bind(void *display,IOService *presenter) {static_cast<NativeLegacyDisplay *>(display)->bindGpuPresenter(presenter);}
extern "C" __attribute__((visibility("hidden"))) void native_legacy_gpu_delivered(void *display) {
    static_cast<NativeLegacyDisplay *>(display)->markGpuDelivered();
}
extern "C" void native_legacy_gpu_complete(void *display,int status) {if(display)static_cast<NativeLegacyDisplay *>(display)->gpuComplete(status);}
