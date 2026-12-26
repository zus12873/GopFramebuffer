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
#include <kern/thread.h>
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
// What the compositor presents and where each frame goes: swaps accepted with [0] plain 'BGRA', [1] one-plane compressed '&BGA', [2] half-float
// 'RGhA'; [3] swaps refused for the surface's format and [4] that format (the last one); frames [5] the display pipes fetch themselves (8-bit
// only), handed to the GPU client as [6] 8-bit and [7] half float, converted by the CPU as [8] 8-bit and [9] half float. A render server
// that takes the device for a virtual machine draws half float (QuartzCore's IOMFBDisplay::framebuffer_pixel_format), which the display pipes
// cannot fetch: every such frame costs one more full-screen pass.
extern "C" {volatile uint32_t native_legacy_formats[10];}
static inline void countFormat(unsigned index) {native_legacy_formats[index]=native_legacy_formats[index]+1;}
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
       __atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE)!=b.gen)return 0;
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
static bool displayMmioReadyGlobal() {
    if(&sheng_system_sleeping && __atomic_load_n(&sheng_system_sleeping,__ATOMIC_ACQUIRE)!=0u)return false;
    if(&sheng_display_standby_mmio_ready)return sheng_display_standby_mmio_ready();
    return !&sheng_display_standby_wait_awake && !&sheng_display_standby_notify;
}
enum class DrainStopStatus { Ok, NotReady, Contended };
static DrainStopStatus drainPendingBackendStops(bool mmioKnownReady=false,uint64_t retiringGen=0) {
    BackendActivation claimed;
    {
        BackendGuard guard(gLifecycleLock);
        auto &a=gActivation;
        if(retiringGen && a.gen!=retiringGen)return DrainStopStatus::Ok;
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
        if(a.needsStop)__atomic_store_n(&gRoutingDetached,true,__ATOMIC_RELEASE);
    }
    const ActiveDpuBackend ref(claimed.ops,claimed.gen,false);
    bool retry=false;
    if(ref.ops->stop) {
        // Recheck after claiming. A display can supply a wait-awake proof
        // only on platforms without the nonblocking readiness hook.
        const bool ready=displayMmioReadyGlobal() ||
            (mmioKnownReady && !&sheng_display_standby_mmio_ready &&
             (!&sheng_system_sleeping || !__atomic_load_n(&sheng_system_sleeping,__ATOMIC_ACQUIRE)));
        if(ready)ref.ops->stop(ref.ops->context);
        else if(!retiringGen)retry=true;
        else {
            // Unpublishing while gated explicitly returns the obligation to
            // the provider. It is not evidence of hardware quiescence.
            __atomic_add_fetch(&gAbortedBackendStops,1ull,__ATOMIC_RELAXED);
            IOLog("NativeLegacyDisplay: gated stop returned to retiring backend generation %llu\n",
                  (unsigned long long)claimed.gen);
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
static bool enqueuePendingBackendStop(const NativeDpuBackendOps *ops,uint64_t gen,uint64_t activationSeq,
                                      uint64_t owner=0) {
    BackendGuard guard(gLifecycleLock);
    auto &a=gActivation;
    if(a.gen!=gen || a.activationSeq!=activationSeq || (owner ? a.displayId!=owner : a.ops!=ops))return false;
    // A retiring drainer owns the record even when there is no stop callback.
    if(a.state==ActivationState::Active) {
        if(!a.needsStop){a={};return true;}
        a.state=ActivationState::Pending;
        // Without a readiness probe only a display wake can grant the
        // fallback proof. Do not wake the panel from the retry callout.
        if(&sheng_display_standby_mmio_ready)scheduleStopRetry();
    }
    return a.state==ActivationState::Pending;
}
extern "C" volatile uint64_t native_legacy_relbuf_notified=0;
extern "C" volatile uint64_t native_legacy_latchup_broken=0;
extern "C" IOReturn native_legacy_relbuf_notify(void *display,uint32_t swapID,uint64_t time1,uint64_t time2);
class NativeLegacyDisplay;
static NativeLegacyDisplay *gDirectDisplay=nullptr;
static IOLock *gSnapshotLock=nullptr;
extern "C" void native_legacy_direct_snapshot(void);
class NativeLegacyDisplay : public IOMobileFramebufferLegacy {
    OSDeclareDefaultStructors(NativeLegacyDisplay)
    const uint64_t displayId=__atomic_add_fetch(&gNextDisplayId,1ull,__ATOMIC_RELAXED);
    uint64_t vblankOwnerId=0;
    IOMemoryMap *bootMapping=nullptr;
    void *shadow=nullptr;uint64_t shadowBytes=0;bool shadowValid=false;
    bool primary=false;
    bool logicalPM=false;
    bool transferred=false;
    // Every request the validator accepted and the family has not retired yet. A client may submit swap N+1 while swap N is still on the GPU
    // (int-131: swap 3 was validated during swap 2's GPU copy and one remembered pointer lost swap 2, which then never retired and left
    // every wait on it busy), so more than one can be pending.
    const OriginalLegacySwapRequest *validated[8]={};
    bool isValidated(const OriginalLegacySwapRequest *request) const {
        if(!request)return false;
        if(ml)return mlIsValidated(request);
        for(auto entry: validated)if(entry==request)return true;
        return false;
    }
    void removeValidated(const OriginalLegacySwapRequest *request) {
        if(gpuBypassRequest==request)gpuBypassRequest=nullptr;
        releaseFenceForRequest(request);
        if(ml)mlRemoveValidated(request);
        for(unsigned i=0;i<8;++i)if(validated[i]==request) {
            validated[i]=nullptr;validatedRetrySince[i]=0;validatedAt[i]=0;validatedAtMach[i]=0;traceRequestIds[i]=0;
        }
    }
    uint64_t traceRequestIds[8];
    uint64_t traceNextRequest=0;
    uint64_t traceId(const OriginalLegacySwapRequest *r) {
        if(ml)return mlTraceId(r);
        for(unsigned i=0;i<8;++i)if(validated[i]==r){if(!traceRequestIds[i])traceRequestIds[i]=++traceNextRequest;return traceRequestIds[i];}
        return 0;
    }
    uint64_t validatedAt[8];   // no initializer: IOKit objects are allocated zeroed, and a member memset would push the constructor's call to the original C2 out of the binding check's window
    uint64_t validatedAtMach[8];   // no initializer: mach_absolute_time() when request was validated
    uint64_t validatedMachAt(const OriginalLegacySwapRequest *request) const {
        if(ml)return mlValidatedMachAt(request);
        for(unsigned i=0;i<8;++i)if(validated[i]==request)return validatedAtMach[i];
        return 0;
    }
    static uint64_t nowUs() {uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time(),&ns);return ns/1000;}
    unsigned validatedCount() const {
        if(ml)return mlValidatedCount();
        unsigned n=0;for(auto entry: validated)if(entry)++n;return n;
    }
    void stat(unsigned index) {native_legacy_swapstat[index]=native_legacy_swapstat[index]+1;}
    void note(unsigned event,int slot,const OriginalLegacySwapRequest *request) {
        if(&native_gpu_trace_enabled && native_gpu_trace_enabled()) {
            OSObject *surface=nullptr;
            if(request)memcpy(&surface,reinterpret_cast<const unsigned char *>(request)+kRequestSurfaces,sizeof(surface));
            IOMemoryDescriptor *memory=surface?native_legacy_surface_descriptor(surface):nullptr;
            uint64_t physical=0;
            // Validation precedes prepare(). Only a retained direct slot owns wired pages.
            const auto *pool=mlSlotPoolConst();
            const unsigned poolCount=mlSlotCount();
            for(unsigned k=0;k<poolCount;++k)if(pool[k].surface==surface && pool[k].memory==memory){physical=pool[k].physical;break;}
            gpuTraceEvent(GpuTraceDisplay,0,traceId(request),event,uint64_t(uintptr_t(request)),uint64_t(uintptr_t(surface)),physical,
                          slot,shownSlot,pendingSlot,validatedCount());
            if(surface && (event==1 || event==4))gpuTraceEvent(GpuTraceDisplaySurface,0,traceId(request),physical,native_legacy_surface_width(surface),
                native_legacy_surface_height(surface),nativeSurfaceStride(surface),native_legacy_surface_format(surface),
                native_legacy_surface_allocation(surface),memory?memory->getLength():0);
        }
        uint32_t submitted=0,retired=0;uint32_t outstanding=0;
        if(&native_adreno_fences && native_adreno_fences(&submitted,&retired)){const int32_t d=int32_t(submitted-retired);outstanding=d>0?(d>255?255:uint32_t(d)):0;}
        if(!native_legacy_ring_cap)return;
        const uint32_t n=native_legacy_ring_count;volatile uint64_t *at=native_legacy_ring[n&(native_legacy_ring_cap-1)];
        at[0]=nowUs();
        at[1]=uint64_t(event)<<56|uint64_t(slot+1)<<48|uint64_t(validatedCount()&255)<<40|uint64_t(outstanding)<<24|((uintptr_t(request)>>4)&0xffffff);
        native_legacy_ring_count=n+1;
    }
    // Microseconds since this request was validated, 0 when it is not tracked.
    uint64_t sinceValidated(const OriginalLegacySwapRequest *request) const {
        if(ml)return mlSinceValidated(request);
        for(unsigned i=0;i<8;++i)if(validated[i]==request && validatedAt[i])return nowUs()-validatedAt[i];
        return 0;
    }
    void noteFlipDelay(const OriginalLegacySwapRequest *request) {
        const uint64_t us=sinceValidated(request);
        if(!us)return;
        native_legacy_swapstat[14]=native_legacy_swapstat[14]+uint32_t(us);
        if(us>native_legacy_swapstat[13])native_legacy_swapstat[13]=uint32_t(us>0xffffffffull?0xffffffffull:us);
        if(us>100000) {
            stat(12);
            if(!native_legacy_snap_count && native_legacy_ring_cap) {
                const uint32_t n=native_legacy_ring_count;
                for(unsigned i=0;i<64;++i) {
                    const uint32_t from=n>=64?n-64+i:i;
                    const uint32_t mask=native_legacy_ring_cap-1;native_legacy_snap[i][0]=from<n?native_legacy_ring[from&mask][0]:0;native_legacy_snap[i][1]=from<n?native_legacy_ring[from&mask][1]:0;
                }
                native_legacy_snap_count=1;
            }
        }
    }
    void addValidated(const OriginalLegacySwapRequest *request) {
        if(isValidated(request))return;
        const uint64_t us=nowUs(),mt=mach_absolute_time();
        for(unsigned i=0;i<8;++i)if(!validated[i]){validated[i]=request;validatedRetrySince[i]=0;validatedAt[i]=us;validatedAtMach[i]=mt;return;}
        validated[0]=request;validatedRetrySince[0]=0;validatedAt[0]=us;validatedAtMach[0]=mt;
    }
    const OriginalLegacySwapRequest *gpuRequest=nullptr;
    IOService *gpuPresenter=nullptr;
    uint64_t gpuTraceRequest=0;
    uint64_t gpuLength=0;
    const OriginalLegacySwapRequest *gpuBypassRequest=nullptr;
    bool gpuBypassNext=false;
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
        MultiLayerLayerPlan layers[native_dpu::kMaxLayers];
        uint32_t activeMask;
        uint32_t background;
        bool bgUpdated;
        bool blank;
        bool incompatible;
        bool terminalFailure;
        bool valid;
        bool hasRetryState() const {return retrySince || terminalFailure;}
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
        bool yuvEnabled;
        bool ubwcEnabled;
        uint64_t ubwcCaps;
        bool fp16Enabled;
        bool tenBitEnabled;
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
        // Request-mask bits that cannot be inherited. Validation also reads
        // this snapshot off the work loop before publishing blank intent.
        uint32_t requiredUpdates;
        const OriginalLegacySwapRequest *activeRequest;
        bool latchCanceled;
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
        return r && (r==latchRequest || r==fenceFor || r==gpuRequest || r==stagedRequest ||
                     (ml && r==ml->activeRequest) || r==pendingSwapRequest());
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
                if(!ml->plans[i].traceReqId)ml->plans[i].traceReqId=++traceNextRequest;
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
            uint64_t bestAt=UINT64_MAX;
            for(unsigned i=0;i<MultiLayerState::kPlanSlots;++i) {
                const auto &candidate=ml->plans[i];
                // A priority head can hide a queued failure or deadline from
                // validation, which cannot walk the family queue off-loop.
                if(candidate.hasRetryState() || mlIsLiveRequest(candidate.request) ||
                   (onWorkLoop && mlIsQueuedSwap(candidate.request)))continue;
                if(candidate.validatedAtUs<bestAt){bestAt=candidate.validatedAtUs;slot=int(i);}
            }
        }
        return slot;
    }
    void mlComputeValStateLocked(LayerCurState outLayers[native_dpu::kMaxLayers],uint32_t *outBg,int excludeSlot) const {
        const bool useNext=(ml->latchCanceled && latchRequest!=nullptr);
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
                              bool *outEpochStale=nullptr) {
        if(outEpochStale)*outEpochStale=false;
        if(!ml || !request)return false;
        if(onWorkLoop)mlPruneStaleValidated();
        const uint64_t us=nowUs(),mt=mach_absolute_time();
        const IOInterruptState st=mlLock();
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
        stored.terminalFailure=ml->plans[slot].request==request && ml->plans[slot].terminalFailure;
        for(unsigned i=0;i<8;++i)if(validated[i]==request && !stored.retrySince)
            stored.retrySince=validatedRetrySince[i];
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
                           uint64_t expectedExcludeId,bool *outEpochStale=nullptr) {
        bool stale=false;
        if(mlStoreValidatedPlan(request,plan,false,false,expectedValEpoch,true,
                                checkVictim,expectedExcludeSlot,expectedExcludeId,&stale))return true;
        if(stale){if(outEpochStale)*outEpochStale=true;return false;}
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
            bool stale;
        } args{&plan,expectedValEpoch,checkVictim,expectedExcludeSlot,expectedExcludeId,false};
        plan.request=request;
        const IOReturn ret=loop->runAction([](OSObject *owner,void *arg,void *,void *,void *)->IOReturn {
            auto *d=static_cast<NativeLegacyDisplay *>(owner);
            auto *a=static_cast<CacheArgs *>(arg);
            return d->mlStoreValidatedPlan(a->plan->request,*a->plan,true,false,
                                           a->expectedValEpoch,true,
                                           a->checkVictim,a->expectedExcludeSlot,a->expectedExcludeId,
                                           &a->stale)
                ?kIOReturnSuccess:kIOReturnNotReady;
        },this,&args);
        if(outEpochStale)*outEpochStale=args.stale;
        return ret==kIOReturnSuccess;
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
        if(!ml || !mlIsQueuedSwap(request)){removeValidated(request);return;}
        // A priority head can prevent activation. Keep the original deadline
        // and fail this request as soon as the family lets us activate it.
        const IOInterruptState st=mlLock();
        for(auto &plan:ml->plans) {
            if(plan.valid && plan.request==request){plan.terminalFailure=true;mlSyncValidatedStateLocked();break;}
        }
        mlUnlock(st);
    }
    void mlPruneStaleValidated() {
        if(!ml)return;
        const uint64_t now=nowUs();
        const IOInterruptState st=mlLock();
        bool pruned=false;
        // Retry state belongs only to a queued or activated swap. A saved
        // address is a comparison key, never a node to follow after a drop.
        for(auto &plan:ml->plans) {
            if(!plan.valid)continue;
            if(plan.hasRetryState()) {
                if(!familyOwnsDeferredSwap(plan.request)){plan={};pruned=true;}
                continue;
            }
            if(!plan.validatedAtUs || now<=plan.validatedAtUs+20000ull)continue;
            if(!mlIsLiveRequest(plan.request) && !mlIsQueuedSwap(plan.request)){plan={};pruned=true;}
        }
        // A promoted display can still have a legacy deadline to import.
        for(unsigned i=0;i<8;++i)
            if(validatedRetrySince[i] && !familyOwnsDeferredSwap(validated[i]))validatedRetrySince[i]=0;
        if(pruned)mlSyncValidatedStateLocked();
        mlUnlock(st);
    }
    void mlReleaseReservations(bool notifyBackend=true) {
        if(!ml)return;
        const bool had=(ml->reservedSlotMask!=0u);
        ml->reservedSlotMask=0u;
        if(had) {
            // Atomically replace pending keys with live protection on success,
            // or drop them when a wait is preempted or canceled.
            publishProtectedScanoutState();
            if(!notifyBackend)return;
            const ActiveDpuBackend b=loadActiveDpuBackend();
            if(backendActive && b.gen==backendStartedGen && nativeDpuBackendHasV2(b.ops) && b.ops->reserveScanout) {
                b.ops->reserveScanout(b.ops->context,nullptr,0u);
            }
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
        for(Taken &t:takenSwaps)if(!t.request){t={request,++takeSeq};return t.seq;}
        takenSwaps[0]={request,++takeSeq};return takenSwaps[0].seq;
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
        if(!ml && !directBoot && mdp && pool[entry].iova && displayMmioReady() && mdp[(kVig[0]+0x14)/4]==pool[entry].iova)
            return "VIG0 active IOVA scans the page";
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
        if(latchRequest || backendBootConfirmPending || backendFlipDeferred){if(latchTimer)latchTimer->cancelTimeout();suspendedPollArmed=false;latchCoarseWake=false;latchTick();}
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
    static void fenceWakeCallback(void *ctx) {
        auto *d=static_cast<NativeLegacyDisplay *>(ctx);
        if(d && d->fenceWakeSource)d->fenceWakeSource->interruptOccurred(nullptr,nullptr,0);
    }
    static void fenceWakeFired(OSObject *owner,IOInterruptEventSource *,int) {
        static_cast<NativeLegacyDisplay *>(owner)->fenceTick(true);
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
    bool startProducerSync() {
        IOWorkLoop *loop=getWorkLoop();
        fenceTimer=loop?IOTimerEventSource::timerEventSource(this,&NativeLegacyDisplay::fenceFired):nullptr;
        if(!fenceTimer || loop->addEventSource(fenceTimer)!=kIOReturnSuccess) {
            OSSafeReleaseNULL(fenceTimer);
            return false;
        }
        unsigned sfMode=1;PE_parse_boot_argn("gop-surface-fence",&sfMode,sizeof(sfMode));
        gopSurfaceFence=(sfMode!=0);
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
    void maybeInitMultiLayer(const NativeDpuBackendOps *ops) {
        if(!backendActive || !ops)return;
        const unsigned layers=directPagesCap>=native_dpu::kMaxSlotPages?backendLayerCount(ops):1u;
        if(!ml && layers==1u){publishOneLayer();removeProperty("IOMFBDisableFlip");return;}
        if(!ml) {
            auto *state=static_cast<MultiLayerState *>(IOMallocZero(sizeof(MultiLayerState)));
            if(!state || !(state->planLock=IOSimpleLockAlloc())) {
                if(state)IOFree(state,sizeof(MultiLayerState));
                publishOneLayer();removeProperty("IOMFBDisableFlip");return;
            }
            // Deferred startup can promote a display with a live legacy frame.
            // Move ownership, including pins, before switching slot pools.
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
            ml=state;
        } else {
            mlReleaseReservations(false);
        }
        const uint64_t caps=ops->capabilities;
        const uint64_t ubwc=caps&(native_dpu::kCapUbwcDirect|native_dpu::kCapUbwcCompanion);
        const bool compression=ubwc && &native_dpu_ubwc_ready && native_dpu_ubwc_ready();
        const IOInterruptState st=mlLock();
        ml->maxLayers=layers;
        ml->slotMask=nativeDpuBackendSlotMask(ops,layers>1u);
        ml->ubwcEnabled=compression;
        ml->ubwcCaps=ubwc;
        ml->yuvEnabled=(caps & native_dpu::kCapYuvNv12P010) && nativeYuvPlaneBindingsPresent();
        ml->fp16Enabled=(caps & native_dpu::kCapFp16Rgha)!=0;
        ml->tenBitEnabled=(caps & native_dpu::kCap10BitL10r)!=0;
        for(auto &plan:ml->plans)if(plan.valid)plan.incompatible=!mlSupportsPlan(plan);
        ++ml->valEpoch;
        mlUnlock(st);
        ml->haveFrameCounter=false;
        for(auto &mapping:ml->fenceMappings)mapping={};
        // Keep hardware and snapshot pins even outside the new slot mask.
        // Never carry an unpinned translation over to a new activation.
        for(unsigned k=0;k<mlSlotCount();++k) {
            auto &slot=ml->slots[k];
            if(!slot.surface || isSlotPinned(int(k)))continue;
            withdrawSlotAnchor(displayId,k,slot.anchorPhysical);
            mlClearSlotAnchor(k);
            slot.backing().release();
            slot={};
        }
        publishMultiLayerProperties();
    }
    void releaseDirectResources() {
        mdp=nullptr;
        OSSafeReleaseNULL(mdpMap);
        if(directPages)IOFreeData(directPages,size_t(directPagesCap)*sizeof(uint64_t));
        directPages=nullptr;
        directPagesCap=0;
    }
    void startDirect() {
        if(mdpMap || directPages || latchTimer)return;
        unsigned mode=0;PE_parse_boot_argn("dpu-scanout",&mode,sizeof(mode));
        if(mode<2 || !&native_ufs_dpu_map || !&native_ufs_dpu_state || !(native_ufs_dpu_state>>31) || !primary) {
            publishOneLayer();removeProperty("IOMFBDisableFlip");return;
        }
        IODeviceMemory *memory=IODeviceMemory::withRange(0xae01000,0x8f000);
        mdpMap=memory?memory->map(kIOMapAnywhere|kIOMapInhibitCache):nullptr;
        if(memory)memory->release();
        // Registration can follow startup. Size the scratch array for any future activation.
        const uint32_t wantPages=native_dpu::kMaxSlotPages;
        directPagesCap=wantPages;
        directPages=static_cast<uint64_t *>(IOMallocData(size_t(wantPages)*sizeof(uint64_t)));
        IOWorkLoop *loop=getWorkLoop();
        latchTimer=loop?IOTimerEventSource::timerEventSource(this,&NativeLegacyDisplay::latchFired):nullptr;
        const bool addedLatch=latchTimer && loop->addEventSource(latchTimer)==kIOReturnSuccess;
        if(!mdpMap || !directPages || !addedLatch) {
            if(addedLatch)loop->removeEventSource(latchTimer);
            OSSafeReleaseNULL(latchTimer);
            releaseDirectResources();
            publishOneLayer();removeProperty("IOMFBDisableFlip");return;
        }
        mdp=reinterpret_cast<volatile uint32_t *>(mdpMap->getVirtualAddress());
        if(!unconfirmedSlotMask){backendOwned=false;backendStartedGen=0;}
        lastFlipUsedBackend=false;lastFlipBackendGen=0;
        latchUsedBackend=false;latchBackendGen=0;backendConfirmSuspended=false;
        pendingQueueKick=false;bootPreFilledBlack=false;
        backendStartDeferred=false;bootCallerResuming=false;
        for(unsigned k=0;k<kDirectSlots;++k) {
            if(directSlots[k].surface && directSlots[k].anchorPhysical)
                publishSlotAnchor(displayId,k,directSlots[k].anchorPhysical);
        }
        clearBackendFlip();clearBootConfirm();
        // Establish actual hardware readiness without fabricating displayAwakeConfirmed=true while asleep
        // or calling backend->start() (which reads DPU registers) while clocks may be gated.
        if(&sheng_system_sleeping && __atomic_load_n(&sheng_system_sleeping,__ATOMIC_ACQUIRE)!=0u) {
            displayAwakeConfirmed=false;
        } else if(&sheng_display_standby_mmio_ready) {
            displayAwakeConfirmed=sheng_display_standby_mmio_ready();
        } else if(!panelPowerOff && !standbyRequested) {
            displayAwakeConfirmed=(!&sheng_display_standby_wait_awake) || sheng_display_standby_wait_awake();
        } else {
            displayAwakeConfirmed=false;
        }
        {
            const ActiveDpuBackend b=loadActiveDpuBackend();
            if(b.contended) {
                backendStartDeferred=true;
            } else if(b.ops && b.ops->start) {
                if(!panelPowerOff && !standbyRequested && displayMmioReady()) {
                    (void)ensureBackendStarted();
                } else {
                    backendStartDeferred=true;
                }
            }
        }
        if(!ml && !backendActive && !backendStartDeferred){publishOneLayer();removeProperty("IOMFBDisableFlip");}
        unsigned pipeMode=1;PE_parse_boot_argn("gop-direct-pipeline",&pipeMode,sizeof(pipeMode));
        gopDirectPipeline=(pipeMode!=0);
        unsigned irqMode=1;PE_parse_boot_argn("gop-fence-irq",&irqMode,sizeof(irqMode));
        gopFenceIrq=(irqMode!=0);
        if(gopFenceIrq && &native_adreno_register_display_wake) {
            fenceWakeSource=IOInterruptEventSource::interruptEventSource(this,&NativeLegacyDisplay::fenceWakeFired);
            if(fenceWakeSource) {
                if(loop->addEventSource(fenceWakeSource)==kIOReturnSuccess) {
                    fenceWakeSource->enable();
                    native_adreno_register_display_wake(&NativeLegacyDisplay::fenceWakeCallback,this);
                } else {
                    OSSafeReleaseNULL(fenceWakeSource);
                }
            }
        }
        scanReturn.reset();
        snapshotPin={};
        if(!__atomic_load_n(&gSnapshotLock,__ATOMIC_ACQUIRE)) {
            IOLock *fresh=IOLockAlloc();
            IOLock *expected=nullptr;
            if(!__atomic_compare_exchange_n(&gSnapshotLock,&expected,fresh,false,__ATOMIC_RELEASE,__ATOMIC_ACQUIRE) && fresh)
                IOLockFree(fresh);
        }
        for(auto &t:takenSwaps)t={};
        takeSeq=0;
        clearStaged();
        pendingE1={};
        latchCoarseWake=false;
        native_legacy_e1_stats[0]=gopSurfaceFence?1ull:0ull;
        directOn=true;
        __atomic_store_n(&gDirectDisplay,this,__ATOMIC_RELEASE);
    }
    // The diagnostic screenshot reads the boot memory, which the display no longer scans: draw the surface on screen into it (rows of the
    // visible width) so the picture shows what the panel shows.
    friend void native_legacy_direct_snapshot(void);
    void snapshotLocked() {
        IOWorkLoop *loop=getWorkLoop();
        BootWrite write;
        if(!loop || !write.claim(displayId))return;
        struct BeginArgs {
            NativeLegacyDisplay *display;
            IOMemoryDescriptor *source;
            IOMemoryMap *bootMap;
            uint32_t width,height,srcStride,dstRowBytes;
            bool ok;
        } args={this,nullptr,nullptr,0,0,0,0,false};
        auto beginAction=[](OSObject *,void *a0,void *,void *,void *)->IOReturn {
            auto *a=static_cast<BeginArgs *>(a0);
            NativeLegacyDisplay *d=a->display;
            if(!d->directOn || d->directBoot || d->backendBootConfirmPending || d->bootScanoutUncertain || (d->backendFlipDeferred && d->backendFlipBoot) || d->shownSlot<0 || !d->bootMapping || !d->shownStride)return kIOReturnSuccess;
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
                    if(!retired && rel.retireFailed)d->rememberFailedRetirement(req);
                    else if(!retired && (!d->ml || !d->mlIsQueuedSwap(req)))d->removeValidated(req);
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
    // A higher-priority head may temporarily displace a rejected request.
    // Keep its first rejection time in the same slot as its validation.
    uint64_t validatedRetrySince[8];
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
    bool suspendedPollArmed=false;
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
    }
    void stampSleepParkDeadline(const OriginalLegacySwapRequest *request) {
        if(!request || !systemSleepingNow()){clearSleepParkDeadline();return;}
        const SleepParkKey key=makeSleepParkKey(request);
        if(!sleepParkSince || !sameSleepParkKey(sleepParkKey,key)) {
            sleepParkKey=key;
            sleepParkSince=mach_absolute_time();
        }
    }
    bool sleepParkExpired(const OriginalLegacySwapRequest *request) {
        if(!systemSleepingNow()){clearSleepParkDeadline();return false;}
        if(!request || !sleepParkSince || !sameSleepParkKey(sleepParkKey,makeSleepParkKey(request)))return false;
        uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time()-sleepParkSince,&ns);
        return ns>=kBackendFlipRetryNs;
    }
    uint64_t reslotSince(const OriginalLegacySwapRequest *request,uint64_t start=0) {
        if(!request)return start;
        if(ml) {
            const IOInterruptState st=mlLock();
            for(auto &plan:ml->plans) {
                if(!plan.valid || plan.request!=request)continue;
                if(start && !plan.retrySince)plan.retrySince=start;
                const uint64_t since=plan.retrySince;
                mlUnlock(st);
                return since;
            }
            mlUnlock(st);
        }
        for(unsigned i=0;i<8;++i)if(validated[i]==request) {
            if(start && !validatedRetrySince[i])validatedRetrySince[i]=start;
            return validatedRetrySince[i];
        }
        return start;
    }
    bool reslotBudgetExpired(const OriginalLegacySwapRequest *request) {
        const uint64_t since=reslotSince(request);
        if(!since)return false;
        uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time()-since,&ns);
        return ns>=kBackendFlipRetryNs;
    }
    const NativeDpuBackendOps *backendStartedOps=nullptr;
    uint64_t backendActivationSeq=0;
    bool panelPowerOff=false;                  // setPowerState(0): physical panel power off (distinct from logical blank)
    bool standbyRequested=false;               // sheng_display_standby_notify(true) issued; clocks may gate
    bool displayAwakeConfirmed=false;          // last waitDisplayAwake() or startDirect() confirmed clocks awake
    bool bootCallerResuming=false;             // resumeBootCaller() re-entering kickOnce() with boot already latched
    bool hasPendingStop() const { return hasPendingBackendStopFor(nullptr); }
    DrainStopStatus drainPendingBackendStop() {
        // R12-B1 / R12-B2: Single authoritative atomic-claim drain; never touch MMIO unless ready.
        if(!displayMmioReady())return DrainStopStatus::NotReady;
        return drainPendingBackendStops(true);
    }
    BackendStartStatus ensureBackendStarted() {
        const ActiveDpuBackend b=loadActiveDpuBackend();
        if(b.contended){backendStartDeferred=true;return BackendStartStatus::Contended;}
        if(!b.ops || !b.ops->start){backendStartDeferred=false;return BackendStartStatus::Absent;}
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
            maybeInitMultiLayer(b.ops);
            return BackendStartStatus::Active;
        }
        backendStartDeferred=false;
        return BackendStartStatus::Failed;
    }
    // Registration can follow an empty registry at startup or replace an
    // active generation. Neither updates this work loop's deferred flag.
    void refreshFrameBackend() {
        if(!directOn)return;
        const bool current=backendActive && backendStartedGen==__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE);
        // Only inspect the start callback after ensureBackendStarted pins the table.
        if(!backendStartDeferred && (current || !__atomic_load_n(&gDpuBackendOps,__ATOMIC_ACQUIRE)))return;
        if(canTimerKickNow())(void)ensureBackendStarted();
    }
    // Distinguishing refusals: for the Sheng DPU9 backend canScanout() only reports layout support (it is also false
    // when the backend is stopped), while present() is also false while an earlier commit is unlatched. ABI v1 gives no
    // refusal reason, so "canScanout() && !present()" is a conservative Busy classification, and any other refusal while
    // a backend owns scanout is treated the same conservative way. A backend without canScanout() cannot be classified
    // and keeps the legacy fallback only while no backend has ever owned scanout.
    bool submitDeadlineExpired(const OriginalLegacySwapRequest *request) {
        if(backendFlipDeferred && backendFlipRequest && backendFlipExpired(mach_absolute_time()))return true;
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
                       const OriginalLegacySwapRequest *deadlineReq,BootCaller caller,uint64_t stagedAfter) {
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
        if(__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE)!=b.gen ||
           !displayMmioReady() || submitDeadlineExpired(deadlineReq))return false;
        // Invalidate older polls before the first write, in hardware order.
        submission=__atomic_add_fetch(&gScanoutSubmission,1ull,__ATOMIC_ACQ_REL);
        for(uint32_t vig:kVig){mdp[(vig+0x14)/4]=iova;mdp[(vig+0x24)/4]=stride&0xffff;}
        __asm__ volatile("dsb sy" ::: "memory");
        mdp[kCtlFlush/4]=0x3;
        __asm__ volatile("dsb sy" ::: "memory");
        return true;
    }
    FlipOutcome flip(uint32_t iova,uint32_t stride,const DirectSlot *slot=nullptr,
                     const OriginalLegacySwapRequest *deadlineReq=nullptr,BootCaller caller=BootCaller::None,
                     uint64_t stagedAfter=0) {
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
            if(!displayMmioReady()){lastFlipContended=true;hasBackendLayout=false;return ubwc.active ? FlipOutcome::Unsubmitted : FlipOutcome::Busy;}
            if(submitDeadlineExpired(deadlineReq) || (caller==BootCaller::Teardown && !ownsDirectSubmission())) {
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
            const bool fastFlip=hasBackendLayout && fl.matches(lastBackendLayout);
            if(!reserveSlot())return FlipOutcome::Busy;
            const bool layoutKnown=b.ops->canScanout!=nullptr;
            const bool layoutSupported=!layoutKnown || b.ops->canScanout(b.ops->context,&layer,1u);
            if(layoutSupported) {
                if(!mappingValid()) {
                    rollbackPendingSubmit();
                    hasBackendLayout=false;
                    return FlipOutcome::NeedsReslot;
                }
                if(!displayMmioReady() || submitDeadlineExpired(deadlineReq) ||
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
                    backendOwned=true;
                    pendingStride=effStride;
                    lastFlipUsedBackend=true;
                    lastFlipBackendGen=b.gen;
                    // Publish accepted commit ownership while b still pins both table and context.
                    if(slot && deadlineReq)beginSlotConfirmation(deadlineReq,int(slot-directSlots));
                    else if(!slot)beginBootConfirmation(deadlineReq,caller);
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
        if(ubwc.active || !displayMmioReady()) {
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
        if(!programLinear(b,iova,effStride,submission,deadlineReq,caller,stagedAfter)) {
            rollbackPendingSubmit();
            lastFlipContended=true;
            hasBackendLayout=false;
            return FlipOutcome::Busy;
        }
        pendingStride=effStride;
        lastFlipUsedBackend=false;
        lastFlipBackendGen=0;
        if(slot && deadlineReq)beginSlotConfirmation(deadlineReq,int(slot-directSlots));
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
        fenceFor=nullptr;fenceMemory=nullptr;
        fencePhysical=0;fenceMidPhysical=0;fenceLastPhysical=0;fenceMapGen=0;fenceBackendGen=0;
        fenceUbwcActive=false;fenceUsedBackend=false;fenceCapturedBothRings=false;
        fenceTarget=0;fenceTarget1=0;fenceSince=0;fenceCaptured=false;fenceSlow=false;
        e1HaveSurf=false;e1SurfTarget[0]=e1SurfTarget[1]=0;e1SurfEpoch=0;
        e1StartUs=e1SurfReadyUs=e1GlobalReadyUs=0;e1Flags=0;
    }
    void releaseFenceForRequest(const OriginalLegacySwapRequest *request) {
        if(request && fenceFor==request)clearFenceIdentity();
    }
    void clearBackendFlip(bool republish=true) {
        const bool hadDeferredSlot=(backendFlipDeferred && !backendFlipBoot && backendFlipSlot>=0);
        const OriginalLegacySwapRequest *prevReq=backendFlipRequest;
        backendFlipDeferred=false;backendFlipBoot=false;backendFlipBootCaller=BootCaller::None;
        backendFlipRequest=nullptr;backendFlipSlot=-1;backendFlipStride=0;backendFlipSince=0;
        backendFlipNeedsReslot=false;
        // R11-B3 / R12-B3: Release fence ownership by logical request on deferred exit.
        if(hadDeferredSlot && prevReq)releaseFenceForRequest(prevReq);
        if(republish && hadDeferredSlot)publishProtectedScanoutState();
    }
    void clearBootConfirm() {
        backendBootConfirmPending=false;bootConfirmUsedBackend=false;backendBootConfirmSince=0;backendBootConfirmGen=0;
        backendBootConfirmRequest=nullptr;backendBootConfirmCaller=BootCaller::None;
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
        latchUsedBackend=false;latchBackendGen=0;
        backendConfirmSuspended=false;
        pendingQueueKick=false;
    }
    void armBackendFlipRetry() {
        latchCoarseWake=false;
        suspendedPollArmed=false;
        if(latchTimer)latchTimer->setTimeoutUS(500);
    }
    void armBackendRecoveryTimer() {
        latchCoarseWake=false;
        suspendedPollArmed=false;
        if(latchTimer)latchTimer->setTimeoutUS(2000);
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
    bool publishProtectedScanoutState(ConfirmedScanout confirmed=ConfirmedScanout::None,bool retiring=false) {
        RetiringBacking replaced[kProtectedScanoutSlots];
        const bool confirmedReplacement=confirmed!=ConfirmedScanout::None;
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
            unconfirmedSlotMask=0;
            bootScanoutUncertain=false;
            backendConfirmSuspended=false;
            if(boot) {
                directBoot=true;shownSlot=-1;shownStride=kBootStride;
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
                    resetMultiLayerStateFields();
                    mlSyncValidatedState();
                }
            } else if(ml) {
                const IOInterruptState mlSt=mlLock();
                for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
                    const int ps=ml->pendingSlots[l];
                    ml->shownSlots[l]=ps;
                    ml->pendingSlots[l]=-1;
                    ml->curLayerState[l]=ml->nextLayerState[l];
                    if(ps>=0 && ps<int(MultiLayerState::kMaxSlots))submittedAt[ps]=submission;
                }
                ml->curBackground=ml->nextBackground;
                ++ml->valEpoch;
                mlUnlock(mlSt);
                if(ml->pendingFullReplacement)ml->recoveryNeedsFullFrame=false;
                if(!ml->recoveryNeedsFullFrame) {
                    const bool unknown=ml->shownSlots[0]>=0 && !ml->curLayerState[0].active;
                    __atomic_store_n(&ml->requiredUpdates,unknown?1u:0u,__ATOMIC_RELEASE);
                }
                ml->pendingFullReplacement=false;
                ml->reservedSlotMask=0u;
                ml->pendingHasCounter=false;
                ml->pendingActiveCount=0u;
                shownSlot=ml->shownSlots[0];pendingSlot=-1;
                if(pendingStride)shownStride=pendingStride;
            } else {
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
        // Descriptor completion can sleep or reenter a provider.
        if(confirmedReplacement)for(auto &backing:replaced)backing.release();
        if((released || out<count || (prevMask & ~mask)) && &native_adreno_scanout_released)
            native_adreno_scanout_released();
        return confirmedReplacement || queuedValid;
    }
    bool bootScanoutCurrent() {
        if(!directBoot)return false;
        // Copy-only displays have no local submission. They can use the
        // firmware route or a confirmed boot latch from a direct display.
        const uint64_t seq=lockRetiringKeys();
        const uint64_t confirmed=directOn?bootSubmission:gConfirmedSubmission;
        const bool current=!__atomic_load_n(&gRoutingDetached,__ATOMIC_ACQUIRE) &&
            confirmed==__atomic_load_n(&gScanoutSubmission,__ATOMIC_ACQUIRE) &&
            !gRetiringSlotMask && !__atomic_load_n(&gPendingSubmitSlotMask,__ATOMIC_RELAXED) && !__atomic_load_n(&gProtectedSlotLiveMask,__ATOMIC_RELAXED);
        unlockRetiringKeys(seq);
        if(directOn && !current)directBoot=false;
        return current;
    }
    bool beginBootWrite(BootWrite &write) {
        if(snapshotPin.deferFallbackKickIfActive())return false;
        if(!write.claim(displayId)) {
            parkPendingKickIfWork();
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
        return __atomic_load_n(&gBootWriter,__ATOMIC_ACQUIRE)==displayId && bootScanoutCurrent();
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
            if(isValidated(it) && !requestIsBlank(it))return true;
        }
        return false;
    }
    void reconcileBlankStandbyAfter(const OriginalLegacySwapRequest *completedBlank) {
        if(panelPowerOff || (gPanelBlanked && !queueHasNonBlankAfter(completedBlank))) {
            standbyRequested=true;displayAwakeConfirmed=false;
            if(&sheng_display_standby_notify)sheng_display_standby_notify(true);
        }
    }
    // Centralized standby/head-resumption decision (used on PM-on, queue advancement, timer consumption, and kickOnce).
    // Returns true when the current validated head may proceed (either fast-completing an already-black blank without
    // waking, or initiating wake by clearing standbyRequested and Sheng wantOff so MMIO becomes ready).
    bool prepareHeadForResume(bool *fastBlankOut=nullptr,bool restoreFallbackAwake=true) {
        if(fastBlankOut)*fastBlankOut=false;
        if(panelPowerOff || !gPanelBlanked)return false;
        const OriginalLegacySwapRequest *head=stagedRequest?stagedRequest:pendingSwapRequest();
        if(!head || !isValidated(head))return false;
        const bool isBlank=requestIsBlank(head);
        if(isBlank && !stagedRequest && bootPreFilledBlack &&
           __atomic_load_n(&gBootContentOwner,__ATOMIC_ACQUIRE)==displayId && bootScanoutCurrent()) {
            if(fastBlankOut)*fastBlankOut=true;
            return true;
        }
        if(standbyRequested) {
            standbyRequested=false;
            if(&sheng_display_standby_notify)sheng_display_standby_notify(false);
            if(restoreFallbackAwake && !&sheng_display_standby_mmio_ready &&
               (!&sheng_system_sleeping || __atomic_load_n(&sheng_system_sleeping,__ATOMIC_ACQUIRE)==0u)) {
                displayAwakeConfirmed=(!&sheng_display_standby_wait_awake) || sheng_display_standby_wait_awake();
            }
        }
        return true;
    }
    void armSuspendedConfirmPoll() {
        latchCoarseWake=false;
        IOTimerEventSource *timer=latchTimer?latchTimer:wakeTimer;
        if(!timer || suspendedPollArmed)return;
        suspendedPollArmed=true;
        timer->setTimeoutUS(10000);
    }
    bool canTimerKickNow() {
        return !panelPowerOff && !standbyRequested && displayMmioReady();
    }
    void parkPendingKickIfWork() {
        const OriginalLegacySwapRequest *head=pendingSwapRequest();
        if(stagedRequest || head) {
            pendingQueueKick=true;
            stampSleepParkDeadline(head);
            ensurePendingConfirmArmed();
        } else {
            pendingQueueKick=false;
            clearSleepParkDeadline();
        }
    }
    bool expireParkedReslot() {
        const auto *request=pendingSwapRequest();
        const bool reslotExpired=request && reslotBudgetExpired(request);
        const bool sleepExpired=sleepParkExpired(request);
        if(!request || (!reslotExpired && !sleepExpired) || backendBootConfirmPending || latchRequest ||
           backendFlipDeferred || gpuRequest || snapshotPin.hasDeferredRetire())return false;
        pendingQueueKick=false;
        if(sleepParkKey.request==request)clearSleepParkDeadline();
        if(stagedRequest && stagedRequest==request)clearStaged();
        failUnshownSwap(request,canTimerKickNow());
        return true;
    }
    void consumePendingQueueKick() {
        if(!pendingQueueKick || expireParkedReslot())return;
        if(!stagedRequest && !pendingSwapRequest()){pendingQueueKick=false;clearSleepParkDeadline();return;}
        if(latchRequest || backendFlipDeferred || backendBootConfirmPending ||
           gpuRequest || snapshotPin.hasDeferredRetire())return;
        bool fastBlank=false;
        if(!panelPowerOff && gPanelBlanked)(void)prepareHeadForResume(&fastBlank);
        if(!fastBlank && !canTimerKickNow()) {
            stampSleepParkDeadline(pendingSwapRequest());
            ensurePendingConfirmArmed();
            return;
        }
        clearSleepParkDeadline();
        if(stagedRequest) {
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
        if(&sheng_display_standby_mmio_ready)return displayMmioReady();
        if(panelPowerOff || standbyRequested)return false;
        if(&sheng_system_sleeping && __atomic_load_n(&sheng_system_sleeping,__ATOMIC_ACQUIRE)!=0u) {
            displayAwakeConfirmed=false;
            return false;
        }
        if(!displayAwakeConfirmed) {
            displayAwakeConfirmed=(!&sheng_display_standby_wait_awake) || sheng_display_standby_wait_awake();
        }
        return displayAwakeConfirmed;
    }
    void resumeSuspendedConfirmation(bool fromWakePoll=false,bool allowExpire=true) {
        if(fromWakePoll)suspendedPollArmed=false;
        if(allowExpire && expireParkedReslot())return;
        if(!allowExpire && !systemSleepingNow() && sleepParkKey.request)clearSleepParkDeadline();
        if(fromWakePoll || backendConfirmSuspended || backendBootConfirmPending || latchRequest)
            (void)tryRefreshFallbackAwake();
        if(!panelPowerOff && !standbyRequested && displayMmioReady()) {
            drainPendingBackendStop();
            if(backendStartDeferred)(void)ensureBackendStarted();
        }
        if(backendConfirmSuspended) {
            if(!backendBootConfirmPending && !latchRequest) {
                backendConfirmSuspended=false;
            } else if(displayMmioReady()) {
                backendConfirmSuspended=false;
                armBackendFlipRetry();
            } else {
                armSuspendedConfirmPoll(); // R11-I3: keep polling until readiness refreshes
            }
        }
        if(pendingQueueKick || (!allowExpire && sleepParkKey.request)) {
            if(allowExpire)consumePendingQueueKick();
            else ensurePendingConfirmArmed();
        }
    }
    void ensurePendingConfirmArmed() {
        if(backendBootConfirmPending && !backendFlipDeferred && !latchRequest) {
            // R11-I3: Refresh readiness before deciding to suspend a boot confirmation.
            if(!&sheng_display_standby_mmio_ready)(void)tryRefreshFallbackAwake();
            if(!displayMmioReady()) {backendConfirmSuspended=true;armSuspendedConfirmPoll();return;}
            backendConfirmSuspended=false;
            uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time()-backendBootConfirmSince,&ns);
            if(ns>=kBackendFlipRetryNs)armBackendRecoveryTimer();
            else armBackendFlipRetry();
            return;
        }
        if(latchRequest && !backendFlipDeferred) {
            if(!&sheng_display_standby_mmio_ready)(void)tryRefreshFallbackAwake();
            if(!displayMmioReady()){backendConfirmSuspended=true;armSuspendedConfirmPoll();return;}
        }
        if((pendingQueueKick || sleepParkKey.request) && !backendFlipDeferred && !latchRequest && !backendBootConfirmPending)
            armSuspendedConfirmPoll();
    }
    void deferBackendFlip(const OriginalLegacySwapRequest *request,int slot,uint32_t stride) {
        backendFlipDeferred=true;backendFlipBoot=false;backendFlipBootCaller=BootCaller::None;backendFlipRequest=request;
        backendFlipSlot=slot;backendFlipStride=stride;
        backendFlipSince=reslotSince(request,mach_absolute_time());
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
        if(stagedRequest && stagedRequest==completedRequest)clearStaged();
        if(stagedRequest) {
            if(stagedReady) {
                if(allowKick && canTimerKickNow()) {
                    pendingQueueKick=false;
                    flipStagedNow();
                    return;
                }
                // Preserve stagedReady successor and park until wake/readiness returns.
                transferred=true;
                pendingQueueKick=true;
                stampSleepParkDeadline(pendingSwapRequest());
                ensurePendingConfirmArmed();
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
        const bool hasWork=(head!=nullptr && (retired || head!=completedRequest));
        if(hasWork) {
            bool fastBlank=false;
            if(!panelPowerOff)prepareHeadForResume(&fastBlank);
            if(allowKick && (fastBlank || canTimerKickNow())) {
                pendingQueueKick=false;
                ensurePendingConfirmArmed();
                kickSwapQueue();
                return;
            }
            pendingQueueKick=true;
            stampSleepParkDeadline(head);
        } else {
            clearSleepParkDeadline();
        }
        ensurePendingConfirmArmed();
    }
    // Completes a swap whose frame was never submitted, without presenting it as shown: the swap is untracked first so
    // retirement cannot read scanout registers (scanReach) or hand a page back through ScanReturn, the presentation
    // timestamp is 0, collectCompletionReports() suppresses release-buffer and SwapInfo notifications, snapshot
    // retirement protection is honoured (including allowKick), and the queue is released even when retirement is disabled.
    void failUnshownSwap(const OriginalLegacySwapRequest *request,bool allowKick=true) {
        if(!request){advanceQueueAfterCompletion(nullptr,false,allowKick);return;}
        if(ml)mlReleaseReservations();
        if(!familyOwnsDeferredSwap(request)) {
            discardLostSwap(request);
            advanceQueueAfterCompletion(nullptr,false,allowKick);
            return;
        }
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
    void beginSlotConfirmation(const OriginalLegacySwapRequest *request,int slot) {
        directBoot=false;
        bootPreFilledBlack=false;
        if(backendFlipBoot)clearBackendFlip();   // a newer slot frame supersedes a deferred boot flip
        clearBootConfirm();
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
            for(unsigned i=0;i<8;++i)
                if(validated[i]==request){obsValidatedUs=validatedAt[i];break;}
        }
        stat(9);note(4,slot,request);noteFlipDelay(request);
        armLatchTimer(true);
        if(gopDirectPipeline)tryStageNext();
    }
    void beginBootConfirmation(const OriginalLegacySwapRequest *request,BootCaller caller) {
        backendBootConfirmPending=true;
        bootConfirmUsedBackend=lastFlipUsedBackend;
        backendBootConfirmSince=mach_absolute_time();
        backendBootConfirmGen=lastFlipBackendGen;
        backendBootConfirmRequest=request;
        backendBootConfirmCaller=caller;
        backendConfirmSuspended=false;
    }
    bool completeBootLatchConfirmed(BootCaller caller=BootCaller::None,const OriginalLegacySwapRequest *request=nullptr) {
        // Copy has only prefilled black at this point. Even after the copy
        // finishes, GOP pixels cannot be inherited as a mapped DPU layer.
        const bool needsDesktop=caller==BootCaller::Recovery || caller==BootCaller::Copy;
        const auto confirmed=needsDesktop?ConfirmedScanout::Recovery:ConfirmedScanout::Boot;
        if(!publishProtectedScanoutState(confirmed))return false;
        if(ml && confirmed==ConfirmedScanout::Recovery && request) {
            // The GOP submission met its retry deadline. Its hardware wait
            // must not consume the budget for submitting the replacement.
            const uint64_t now=mach_absolute_time();
            const IOInterruptState st=mlLock();
            for(auto &plan:ml->plans)
                if(plan.valid && plan.request==request && plan.retrySince)plan.retrySince=now;
            mlUnlock(st);
        }
        clearBootConfirm();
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
    // Polls an unconfirmed boot flip (backend or linear). Returns true if the boot flip is now confirmed latched.
    bool pollBootConfirmOnce(bool &terminalHandled) {
        terminalHandled=false;
        if(!backendBootConfirmPending)return true;
        if(!directOn) {
            const OriginalLegacySwapRequest *req=backendBootConfirmRequest;
            clearBootConfirm();
            backendConfirmSuspended=false;
            if(req){untake(req);removeValidated(req);}
            transferred=false;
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
            clearBootConfirm();
            backendConfirmSuspended=false;
            if(req)failUnshownSwap(req,canTimerKickNow());
            else {transferred=false;ensurePendingConfirmArmed();}
            terminalHandled=true;
            return false;
        };
        if(ns>=kBackendConfirmTimeoutNs)return failConfirmation();
        if(!&sheng_display_standby_mmio_ready && !displayMmioReady())(void)tryRefreshFallbackAwake();
        const bool ready=displayMmioReady();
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
        } else {
            latchedNow=!mdp || (mdp[kCtlFlush/4]&0x3)==0;
        }
        absolutetime_to_nanoseconds(mach_absolute_time()-backendBootConfirmSince,&ns);
        if(ns>=kBackendConfirmTimeoutNs){b.release();return failConfirmation();}
        if(latchedNow) {
            const OriginalLegacySwapRequest *req=backendBootConfirmRequest;
            const BootCaller caller=backendBootConfirmCaller;
            if(!completeBootLatchConfirmed(caller,req)){b.release();return failConfirmation();}
            // Keep the route pinned while the caller consumes this latch.
            if(!backendFlipDeferred && !latchRequest && caller!=BootCaller::None) {
                resumeBootCaller(req,caller);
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
            clearBackendFlip();
            if(request){untake(request);removeValidated(request);}
            transferred=false;
            return true;
        }
        if(backendFlipBoot) {
            const OriginalLegacySwapRequest *request=backendFlipRequest;
            const BootCaller caller=backendFlipBootCaller;
            // Verify the originating swap is still the queue head BEFORE submitting any boot flip.
            if(request && request!=pendingSwapRequest()) {
                clearBackendFlip();
                untake(request);if(!mlIsQueuedSwap(request))removeValidated(request);
                transferred=false;
                if(canTimerKickNow()){ensurePendingConfirmArmed();kickSwapQueue();}
                else parkPendingKickIfWork();
                return true;
            }
            if(!displayMmioReady()) {
                clearBackendFlip();
                if(request)failUnshownSwap(request,false);
                return true;
            }
            if(bootScanoutCurrent()) {clearBackendFlip();resumeBootCaller(request,caller);return true;}
            if(backendFlipExpired(mach_absolute_time())) {
                // Budget exhausted: never submit late, never write boot memory behind a busy backend.
                clearBackendFlip();
                if(request)failUnshownSwap(request,true);
                return true;
            }
            BootWrite write;
            if(!write.claim(displayId)){armBackendFlipRetry();return true;}
            if(bootPreFilledBlack && __atomic_load_n(&gBootContentOwner,__ATOMIC_ACQUIRE)!=displayId) {
                // Another writer displaced this request's prefill.
                write.release();
                clearBackendFlip();
                if(request)failUnshownSwap(request,true);
                return true;
            }
            refreshFrameBackend();
            const FlipOutcome o=submitBootFlip(request,caller);
            write.release();
            if(o==FlipOutcome::Busy && !backendFlipExpired(mach_absolute_time())) {armBackendFlipRetry();return true;}
            if(o==FlipOutcome::Submitted) {
                clearBackendFlip();
                const bool needsConfirm=lastFlipUsedBackend || (mdp && (mdp[kCtlFlush/4]&0x3)!=0);
                if(needsConfirm) {
                    // Wait for hardware latch confirmation before setting directBoot=true / shownSlot=-1 or
                    // resuming the blank/copy caller so the previous direct slot cannot be evicted mid-scanout.
                    if(!lastFlipUsedBackend)beginBootConfirmation(request,caller);
                    armBackendFlipRetry();
                    return true;
                }
                if(!completeBootLatchConfirmed(caller,request)) {
                    bootScanoutUncertain=true;
                    if(request)failUnshownSwap(request,true);
                    return true;
                }
                resumeBootCaller(request,caller);
                return true;
            }
            // Unsubmitted boot flip: the caller cannot safely draw boot memory.
            clearBackendFlip();
            if(request)failUnshownSwap(request,true);
            return true;
        }
        const OriginalLegacySwapRequest *request=backendFlipRequest;
        const int slot=backendFlipSlot;
        const uint32_t stride=backendFlipStride;
        if(!request || slot<0 || request!=pendingSwapRequest()) {
            // Superseded: abandon it without completing it as shown, and kick the new head exactly once.
            clearBackendFlip();
            if(request){untake(request);if(!mlIsQueuedSwap(request))removeValidated(request);}
            transferred=false;
            if(canTimerKickNow()){ensurePendingConfirmArmed();kickSwapQueue();}
            else parkPendingKickIfWork();
            return true;
        }
        if(!displayMmioReady()) {
            clearBackendFlip();
            failUnshownSwap(request,false);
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
        const FlipOutcome o=backendFlipNeedsReslot?FlipOutcome::NeedsReslot:flip(directSlots[slot].iova,stride,&directSlots[slot],request);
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
        const bool fastFlip=anyActive && hasBackendLayout && fl.matches(lastBackendLayout);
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
                    if(ml){memory->complete();return kInvalidLayerLayout;}
                }
            } else if(ml && &native_dpu_query_ubwc_surface &&
                      native_dpu_query_ubwc_surface(anchorPa,nullptr,nullptr,nullptr,nullptr)) {
                memory->complete();
                return kInvalidLayerLayout;
            } else if(&native_dpu_ubwc_companion_matches &&
                      native_dpu_ubwc_companion_matches(anchorPa,nullptr,false)) {
                companionAbsentVerified=true;
            }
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
            return (ml && ubwc.active)?kInvalidLayerLayout:-1;
        }
        surface->retain();memory->retain();
        const uint64_t firstPa=count?directPages[0]:0;
        const uint64_t midPa=count?directPages[count/2]:0;
        const uint64_t lastPa=count?directPages[count-1]:0;
        const bool verifiedMapping=backendActive && !companionFailed && (isVideo || ubwc.active || companionAbsentVerified);
        slot={surface,memory,compMem,iova,count,directClock,firstPa,midPa,lastPa,anchorPa,++directMapGen,verifiedMapping?backendStartedGen:0ull,verifiedMapping?backendActivationSeq:0ull,ubwc,ml && compMem};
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
                fenceFor=nullptr;fenceSince=0;fenceCaptured=false;fenceSlow=false;
            }
            *outE1={};
            return true;
        }
        const ActiveDpuBackend b=loadActiveDpuBackend();
        const bool backendFenceContended=b.contended && backendActive;
        const bool providerEligible=(b.ops && !b.ops->start) || (backendActive && b.gen==backendStartedGen);
        const NativeDpuBackendOps *dpuOps=providerEligible?b.ops:nullptr;
        const bool useBackendFence=dpuOps && dpuOps->querySurfaceFences;
        if(fenceFor!=request || (!backendFenceContended && ((fenceUsedBackend!=useBackendFence) || (fenceBackendGen!=b.gen)))) {
            disarmFenceWatch();
            fenceFor=request;fenceTarget=0;fenceTarget1=0;fenceSince=0;fenceCaptured=false;fenceCapturedBothRings=false;fenceSlow=false;
            if(!backendFenceContended){fenceUsedBackend=useBackendFence;fenceBackendGen=b.gen;}
            e1HaveSurf=false;e1SurfTarget[0]=e1SurfTarget[1]=0;e1SurfEpoch=0;
            e1StartUs=e1SurfReadyUs=e1GlobalReadyUs=0;e1Flags=0;
        }
        if(backendFenceContended) {
            if(!fenceSince)fenceSince=mach_absolute_time();
            if(fenceTimer)fenceTimer->setTimeoutUS(500);
            return false;
        }
        const DirectSlot *pool=mlSlotPoolConst();
        const unsigned maxSlots=mlSlotCount();
        uint32_t submitted=0,retired=0,detail[3]={0,0,4};
        if(!useBackendFence && !&native_adreno_surface_fence && !&native_adreno_both_rings_fences &&
           !&native_adreno_fences_detail && !&native_adreno_fences) {
            if(__atomic_load_n(&gBackendFenceRequired,__ATOMIC_ACQUIRE)) {
                if(!fenceSince)fenceSince=mach_absolute_time();
                if(fenceTimer)fenceTimer->setTimeoutUS(500);
                return false;
            }
            *outE1={};
            gpuTraceEvent(GpuTraceDisplayFence,0,traceId(request),0,0,0,0,0,0,0,4);
            return true;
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
            if(keyCount==0u){*outE1={};fenceFor=nullptr;return true;}
            uint32_t bStatus=0;
            known=dpuOps->querySurfaceFences(dpuOps->context,keys,keyCount,&submitted,&retired,&bStatus);
            if(b.gen!=__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE)) {
                if(fenceTimer)fenceTimer->setTimeoutUS(500);
                return false;
            }
            detail[0]=retired;detail[1]=submitted;detail[2]=bStatus;
            if(!known && bStatus==native_dpu::kFenceLockContended)detail[2]=1;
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
            fenceFor=nullptr;return true;
        }
        if(!fenceSince){fenceSince=mach_absolute_time();__atomic_store_n(&native_legacy_last_display_wait,fenceSince,__ATOMIC_RELAXED);native_legacy_direct[9]=native_legacy_direct[9]+1;stat(6);note(2,-1,request);if(&sheng_gpu_note_display_wait)sheng_gpu_note_display_wait();}
        uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time()-fenceSince,&ns);
        if(ns>=250000000ull && !fenceSlow) {
            gpuTraceEvent(GpuTraceDisplayFence,0,traceId(request),2,fenceTarget,submitted,retired,ns,detail[0],detail[1],detail[2]);
            native_legacy_direct[12]=native_legacy_direct[12]+1;
            fenceSlow=true;
        }
        gpuTraceEvent(GpuTraceDisplayFence,0,traceId(request),known?3:4,fenceTarget,submitted,retired,ns,detail[0],detail[1],detail[2]);
        const bool useIrq=gopFenceIrq && known && fenceCaptured && fenceWakeSource && &native_adreno_arm_display_watch;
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
        const ActiveDpuBackend b=loadActiveDpuBackend();
        uint64_t srcPhys=0,srcMid=0,srcLast=0;
        uint32_t srcPages=0;
        const bool fencingCpuSource=(cpuSource!=nullptr);
        const bool cpuSigValid=fencingCpuSource && resolveCpuSourceSignature(cpuSource,&srcPhys,&srcMid,&srcLast,&srcPages);
        const bool slotMatchesCpu=fencingCpuSource && cpuSigValid && slot!=nullptr &&
                                  slot->compMemory==nullptr && slot->memory==cpuSource && slot->physical==srcPhys;
        const bool backendFenceContended=b.contended && (backendActive || fencingCpuSource);
        // A producer-only table has no hardware activation. The registry
        // reference and generation still bound every query and its target.
        const bool providerEligible=(b.ops && !b.ops->start) || (backendActive && b.gen==backendStartedGen) ||
                                    (!directOn && fencingCpuSource);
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
        const bool backingChanged=(fenceFor!=request) || (fenceMemory!=curMem) ||
                                  (fencePhysical!=curPhys) || (fenceMidPhysical!=curMid) ||
                                  (fenceLastPhysical!=curLast) || (fenceMapGen!=curMapGen) ||
                                  (fenceUbwcActive!=curUbwc) ||
                                  (!backendFenceContended && ((fenceUsedBackend!=useBackendFence) || (fenceBackendGen!=curGen)));
        if(backingChanged) {
            disarmFenceWatch();
            fenceFor=request;
            fenceMemory=curMem;fencePhysical=curPhys;fenceMidPhysical=curMid;fenceLastPhysical=curLast;
            fenceMapGen=curMapGen;fenceUbwcActive=curUbwc;
            if(!backendFenceContended){fenceUsedBackend=useBackendFence;fenceBackendGen=curGen;}
            fenceTarget=0;fenceTarget1=0;fenceSince=0;fenceCaptured=false;fenceCapturedBothRings=false;fenceSlow=false;
            e1HaveSurf=false;e1SurfTarget[0]=e1SurfTarget[1]=0;e1SurfEpoch=0;
            e1StartUs=e1SurfReadyUs=e1GlobalReadyUs=0;e1Flags=0;
        }
        if(backendFenceContended) {
            if(!fenceSince)fenceSince=mach_absolute_time();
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
            if(fenceTimer)fenceTimer->setTimeoutUS(500);
            return false;
        }
        // Preserve the CPU-only backend when no GPU fence interface is linked.
        if(!useBackendFence && !needsFence && !hasGlobal) {
            fenceFor=nullptr;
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
                if(fenceTimer)fenceTimer->setTimeoutUS(500);
                return false;
            }
            detail[0]=retired;detail[1]=submitted;detail[2]=bStatus;
            if(!known && bStatus==native_dpu::kFenceLockContended) {
                detail[2]=1;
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
            fenceFor=nullptr;return true;
        }
        if(!fenceSince) {fenceSince=mach_absolute_time();__atomic_store_n(&native_legacy_last_display_wait,fenceSince,__ATOMIC_RELAXED);native_legacy_direct[9]=native_legacy_direct[9]+1;stat(6);note(2,-1,request);if(&sheng_gpu_note_display_wait)sheng_gpu_note_display_wait();}
        uint64_t ns=0;absolutetime_to_nanoseconds(mach_absolute_time()-fenceSince,&ns);
        if(ns>=250000000ull && !fenceSlow) {
            gpuTraceEvent(GpuTraceDisplayFence,0,traceId(request),2,fenceTarget,submitted,retired,ns,detail[0],detail[1],detail[2]);
            native_legacy_direct[12]=native_legacy_direct[12]+1;
            fenceSlow=true;
        }
        gpuTraceEvent(GpuTraceDisplayFence,0,traceId(request),known?3:4,fenceTarget,submitted,retired,ns,detail[0],detail[1],detail[2]);
        const bool useIrq=gopFenceIrq && known && fenceCaptured && fenceWakeSource && &native_adreno_arm_display_watch;
        if(useIrq) {
            const bool useSurf=gopSurfaceFence && e1HaveSurf && !(e1Flags&((1u<<0)|(1u<<4)));
            fenceWatchArmed=true;
            native_adreno_arm_display_watch(e1SurfTarget[0],e1SurfTarget[1],fenceTarget,useSurf);
            fenceTimer->setTimeoutUS(12000);
        } else {
            fenceTimer->setTimeoutUS(200);
        }
        return false;
    }
    static void fenceFired(OSObject *owner,IOTimerEventSource *) {static_cast<NativeLegacyDisplay *>(owner)->fenceTick(false);}
    void fenceTick(bool fromIrq=false) {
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
        if(&sheng_system_sleeping && __atomic_load_n(&sheng_system_sleeping,__ATOMIC_ACQUIRE)!=0u) {
            displayAwakeConfirmed=false;
            return false;
        }
        if(&sheng_display_standby_mmio_ready) {
            const bool ready=sheng_display_standby_mmio_ready();
            displayAwakeConfirmed=ready;
            return ready;
        }
        return !panelPowerOff && !standbyRequested && displayAwakeConfirmed;
    }
    bool waitDisplayAwake() {
        if(bootCallerResuming) {
            bootCallerResuming=false;
            return displayMmioReady();
        }
        if(!&sheng_display_standby_wait_awake) {
            displayAwakeConfirmed=true;
            standbyRequested=false;
            return true;
        }
        const bool awake=sheng_display_standby_wait_awake();
        displayAwakeConfirmed=awake;
        if(awake)standbyRequested=false;
        return awake;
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
        const OriginalLegacySwapRequest *request=stagedRequest;
        const int slot=stagedSlot;
        const uint32_t stride=stagedStride;
        if(!waitDisplayAwake()) {
            clearStaged();
            failUnshownSwap(request,false);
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
        const FlipOutcome outcome=flip(directSlots[slot].iova,stride,&directSlots[slot],request,BootCaller::None,stagedSubmission);
        if(outcome==FlipOutcome::Busy) {
            // Backend busy (earlier commit unlatched): hold this frame and retry from latchTick(); no linear fallback.
            deferBackendFlip(request,slot,stride);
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
        if(!fenceStaged()) {
            if(systemSleepingNow()){stampSleepParkDeadline(pendingSwapRequest());ensurePendingConfirmArmed();}
            return;
        }
        if(!latchRequest && !backendFlipDeferred && !backendBootConfirmPending && !snapshotPin.hasDeferredRetire()) {
            if(canTimerKickNow())flipStagedNow();
            else parkPendingKickIfWork();
        }
    }
    void tryStageNext() {
        if(ml)return;
        if(!gopDirectPipeline || !directOn || !latchRequest || stagedRequest)return;
        if(!logicalPM || !bootMapping || !primary)return;
        const OriginalLegacySwapRequest *next=firstUntaken();
        if(!next || !isValidated(next) || gpuBypassRequest==next)return;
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
        suspendedPollArmed=false;
        if(!gopVsyncPll) {
            latchCoarseWake=false;
            latchTimer->setTimeoutUS(500);
            return;
        }
        const uint64_t now=mach_absolute_time();
        const native_latch::Config cfg={gopVsyncPll,gopLatch2Stage,vsyncInterval,latchLeadAbs,latchPollAbs};
        const native_latch::Plan plan=native_latch::planArm(cfg,vsyncPllAnchor,now,initial);
        latchCoarseWake=plan.coarseWake;
        switch(plan.mode) {
        case native_latch::Mode::LegacyTimeout500US:
            latchTimer->setTimeoutUS(500);
            break;
        case native_latch::Mode::CoarseWakeAt:
            ++latchCoarseSleeps;
            __atomic_store_n(&native_legacy_latch_stats[0],latchCoarseSleeps,__ATOMIC_RELAXED);
            latchTimer->wakeAtTime(plan.deadline);
            break;
        case native_latch::Mode::FineWakeAt:
            ++latchFinePolls;
            __atomic_store_n(&native_legacy_latch_stats[1],latchFinePolls,__ATOMIC_RELAXED);
            latchTimer->wakeAtTime(plan.deadline);
            break;
        case native_latch::Mode::FineTimeout150US:
            ++latchFinePolls;
            __atomic_store_n(&native_legacy_latch_stats[1],latchFinePolls,__ATOMIC_RELAXED);
            latchTimer->setTimeoutUS(150);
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
        if(retryDeferredBackendFlip())return;
        if(!latchRequest){
            if(!pendingQueueKick && !sleepParkKey.request)return;
            // The family can drop a parked head without calling a cancel hook.
            if(ml)mlPruneStaleValidated();
            if(!expireParkedReslot()){
                if(pendingQueueKick){(void)tryRefreshFallbackAwake();consumePendingQueueKick();}
                else if(sleepParkKey.request){
                    if(!systemSleepingNow())clearSleepParkDeadline();
                    else ensurePendingConfirmArmed();
                }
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
                discardLostSwap(latchRequest);
            }
            return ml->latchCanceled;
        };
        auto finishCanceled=[&]() {
            latchRequest=nullptr;
            ml->latchCanceled=false;
            transferred=false;
            timedKickDeferred=false;
            mlSyncValidatedState();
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
        if(!&sheng_display_standby_mmio_ready && !displayMmioReady())(void)tryRefreshFallbackAwake();
        const bool ready=displayMmioReady();
        latchNow=mach_absolute_time();
        absolutetime_to_nanoseconds(latchNow-latchStart,&ns);
        if(ns>=kBackendConfirmTimeoutNs){timeout();return;}
        if(!ready) {
            backendConfirmSuspended=true;
            armSuspendedConfirmPoll();
            return;
        }
        backendConfirmSuspended=false;
        uint32_t flush=0;
        bool pending=false;
        auto confirmation=latchUsedBackend?loadActiveDpuBackend():ActiveDpuBackend(nullptr,0,false);
        if(latchUsedBackend) {
            const auto &b=confirmation;
            if(b.contended) {
                if(ns>=50000000ull)armBackendRecoveryTimer();
                else armLatchTimer(false);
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
            flush=mdp[kCtlFlush/4];
            pending=(flush&0x3)!=0;
        }
        latchNow=mach_absolute_time();
        absolutetime_to_nanoseconds(latchNow-latchStart,&ns);
        if(ns>=kBackendConfirmTimeoutNs){confirmation.release();timeout();return;}
        if(!latchCanceled())gpuTraceEvent(GpuTraceDisplayLatch,0,traceId(latchRequest),flush,ns,shownSlot,pendingSlot);
        const bool late=ns>=50000000ull;
        if(pending && !late){armLatchTimer(false);return;}
        if(pending) {
            armBackendRecoveryTimer();
            return;
        }
        const int prevShown=shownSlot;
        if(!publishProtectedScanoutState(ConfirmedScanout::Slot)) {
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
        {
            const ActiveDpuBackend b=loadActiveDpuBackend();
            if(backendActive && b.gen==backendStartedGen && (!wasBackendCommit || b.gen==commitGen) &&
               b.ops && b.ops->scanoutReleased)
                b.ops->scanoutReleased(b.ops->context);
        }
        if(latchCanceled()){finishCanceled();return;}
        stat(10);note(5,shownSlot,latchRequest);
        const OriginalLegacySwapRequest *request=latchRequest;latchRequest=nullptr;
        const uint64_t confirmedTime=latchNow;
        if(snapshotPin.active()) {
            const uint64_t seq=seqOf(request);
            const void *wouldReturn=seq?scanReturn.peekRetired(seq):nullptr;
            if(snapshotPin.deferRetireIfNeeded(request,confirmedTime,prevShown,shownSlot,wouldReturn))return;
        }
        const bool retired=retireSwap(request,true,confirmedTime);
        if(!retired && (!ml || !mlIsQueuedSwap(request)))removeValidated(request);
        advanceQueueAfterCompletion(request,retired,true);
    }
    // Back to the boot loader's memory (the blank frame and the copy are drawn there).
    // Returns BootTransition::Confirmed when boot memory is (or already was) the confirmed scanned buffer.
    // Returns BootTransition::Deferred when the boot flip is deferred or awaiting latch confirmation: latchTimer is
    //   armed and bound to request/caller, and the caller must leave transferred=true and return.
    // Returns BootTransition::Failed when the boot flip could not be submitted (Unsubmitted or superseded head):
    //   no timer is armed, and the caller must fail-retire the swap via failUnshownSwap().
    enum class BootTransition : uint8_t { Confirmed, Deferred, Failed };
    FlipOutcome submitBootFlip(const OriginalLegacySwapRequest *request,BootCaller caller) {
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
        return flip(bootIova,bootStride,nullptr,request,caller);
    }
    BootTransition directToBoot(const OriginalLegacySwapRequest *request=nullptr,BootCaller caller=BootCaller::None) {
        latchCoarseWake=false;
        if(!directOn)return bootScanoutCurrent()?BootTransition::Confirmed:BootTransition::Failed;
        if(caller==BootCaller::Teardown && !ownsDirectSubmission())return BootTransition::Failed;
        if(backendFlipDeferred || backendBootConfirmPending) {
            if(backendFlipDeferred && backendFlipBoot && request && !backendFlipRequest) {
                backendFlipRequest=request;backendFlipBootCaller=caller;
            } else if(backendBootConfirmPending && request && !backendBootConfirmRequest) {
                backendBootConfirmRequest=request;backendBootConfirmCaller=caller;
            }
            return BootTransition::Deferred;
        }
        if(bootScanoutCurrent())return BootTransition::Confirmed;
        if(request && request!=pendingSwapRequest())return BootTransition::Failed;
        if(caller==BootCaller::Blank || caller==BootCaller::Recovery)refreshFrameBackend();
        if(latchTimer)latchTimer->cancelTimeout();
        suspendedPollArmed=false;
        vsyncPllAnchor=0;
        if(phase1)lastConfirmedLatchUs=0;
        const FlipOutcome outcome=submitBootFlip(request,caller);
        if(outcome==FlipOutcome::Busy) {
            if(reslotBudgetExpired(request))return BootTransition::Failed;
            // Backend busy or contended: keep scanning the current surface and retry from latchTick(); no linear fallback.
            backendFlipDeferred=true;backendFlipBoot=true;backendFlipRequest=request;backendFlipBootCaller=caller;
            backendFlipSlot=-1;backendFlipStride=0;
            backendFlipSince=reslotSince(request,mach_absolute_time());
            armBackendFlipRetry();
            return BootTransition::Deferred;
        }
        if(outcome==FlipOutcome::Unsubmitted)return BootTransition::Failed;
        clearBackendFlip();
        const bool needsConfirm=lastFlipUsedBackend || (mdp && (mdp[kCtlFlush/4]&0x3)!=0);
        if(needsConfirm) {
            // Do not set directBoot=true or shownSlot=-1 until hardware confirms the boot latch, so the previous
            // direct slot stays pinned against eviction and blank/copy callers do not retire prematurely.
            if(!lastFlipUsedBackend)beginBootConfirmation(request,caller);
            armBackendFlipRetry();
            return BootTransition::Deferred;
        }
        if(!completeBootLatchConfirmed(caller,request)) {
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
    void startVsync() {
        unsigned hz=native_legacy_refresh_hz();
        if(!hz || hz>240 || !primary || !bootMapping || vsyncTimer)return;
        IOWorkLoop *loop=getWorkLoop();
        if(!loop)return;
        IOTimerEventSource *timer=IOTimerEventSource::timerEventSource(this,&NativeLegacyDisplay::vsyncFired);
        if(!timer)return;
        if(loop->addEventSource(timer)!=kIOReturnSuccess){timer->release();return;}
        nanoseconds_to_absolutetime(1000000000ull/hz,&vsyncInterval);
        nanoseconds_to_absolutetime(500000ull,&vsyncPllMaxSlew);
        nanoseconds_to_absolutetime(300000ull,&latchLeadAbs);
        nanoseconds_to_absolutetime(150000ull,&latchPollAbs);
        if(vsyncInterval && vsyncPllMaxSlew>vsyncInterval/4)vsyncPllMaxSlew=vsyncInterval/4;
        vsyncHz=hz;vsyncTimer=timer;native_legacy_vsync_observed(4,hz);
        unsigned hwVb=1;PE_parse_boot_argn("gop-hw-vblank",&hwVb,sizeof(hwVb));
        if(hwVb && &sheng_dpu_vblank_register) {
            vblankWakeSource=IOInterruptEventSource::interruptEventSource(this,&NativeLegacyDisplay::hwVblankFired);
            if(vblankWakeSource && loop->addEventSource(vblankWakeSource)==kIOReturnSuccess) {
                vblankWakeSource->enable();
                const uint64_t id=installVblank(vblankWakeSource);
                __atomic_store_n(&vblankOwnerId,id,__ATOMIC_RELEASE);
                if(!id) {
                    vblankWakeSource->disable();
                    loop->removeEventSource(vblankWakeSource);
                    OSSafeReleaseNULL(vblankWakeSource);
                }
            } else {
                OSSafeReleaseNULL(vblankWakeSource);
            }
        }
        // A client may already have registered: arm under the gate, like the registration does.
        loop->runAction([](OSObject *owner,void *,void *,void *,void *)->IOReturn {
            static_cast<NativeLegacyDisplay *>(owner)->armVsync();return kIOReturnSuccess;
        },this);
    }
    void stopVsync() {
        removeVblank(__atomic_exchange_n(&vblankOwnerId,0ull,__ATOMIC_ACQ_REL));
        if(vblankWakeSource) {
            IOInterruptEventSource *src=vblankWakeSource;
            vblankWakeSource=nullptr;
            src->disable();
            if(IOWorkLoop *loop=getWorkLoop())loop->removeEventSource(src);
            src->release();
        }
        if(latchTimer)latchTimer->cancelTimeout();
        suspendedPollArmed=false;
        vsyncPllAnchor=0;latchCoarseWake=false;periodEst.reset();measuredPeriod=0;lastConfirmedLatchAbs=0;
        if(!vsyncTimer)return;
        vsyncTimer->cancelTimeout();
        if(IOWorkLoop *loop=getWorkLoop())loop->removeEventSource(vsyncTimer);
        OSSafeReleaseNULL(vsyncTimer);vsyncArmed=false;
    }
public:
    // Called synchronously from offer on this work loop. Keep both ends
    // alive until withdrawal or the one completion, even through stop().
    void bindGpuPresenter(IOService *presenter) {
        retain();
        presenter->retain();
        gpuPresenter=presenter;
    }
    void cancelGpuSwap() {
        if(!gpuRequest)return;
        gpuRequest=nullptr;
        gpuRetired=false;
        if(gpuPresenter && !native_gop_gpu_withdraw(gpuPresenter,this))return;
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
        // The single-layer cache survives stop/start. Live backings were
        // moved to the global retirement table by stop().
        for(auto &s:directSlots) {
            if(s.surface)s.backing().release();
        }
        releaseDirectResources();
        if(ml) {
            if(ml->planLock){IOSimpleLockFree(ml->planLock);ml->planLock=nullptr;}
            IOFree(ml,sizeof(MultiLayerState));
            ml=nullptr;
        }
        if(logicalPM){PMstop();logicalPM=false;}
        primary=false;OSSafeReleaseNULL(bootMapping);IOMobileFramebufferLegacy::free();
    }
    void stop(IOService *provider) override {
        stopVsync();
        transferred=false;for(unsigned i=0;i<8;++i){validated[i]=nullptr;validatedRetrySince[i]=0;validatedAt[i]=0;validatedAtMach[i]=0;traceRequestIds[i]=0;}
        // The timer and cancellation must take ownership of a request on the same work loop.
        auto revoke=[](OSObject *owner,void *,void *,void *,void *)->IOReturn {
            auto *d=static_cast<NativeLegacyDisplay *>(owner);
            d->disarmFenceWatch();
            const uint32_t beforeBoot=d->scanoutSlotMask();
            d->mlReleaseReservations();
            if(!d->panelPowerOff && !d->standbyRequested && d->displayMmioReady())d->directToBoot(nullptr,BootCaller::Teardown);
            d->cancelGpuSwap();
            const uint32_t afterBoot=d->scanoutSlotMask();
            const bool bootConfirmed=d->directBoot && !d->backendBootConfirmPending &&
                                     !afterBoot && !d->unconfirmedSlotMask;
            // Snapshot every pipe before clearing the queue or republishing staged state.
            if(!bootConfirmed)d->unconfirmedSlotMask|=beforeBoot|afterBoot;
            if(d->latchRequest && d->phase1){Phase1Write update;obsInc(4);}
            d->latchRequest=nullptr;d->pendingSlot=-1;d->pendingE1={};
            d->clearBackendFlip(false);
            d->clearBootConfirm();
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
            if(d->backendActive) {
                // A missing activation has already been taken by retirement.
                // The display transfers ownership by generation and activation alone.
                const bool pending=enqueuePendingBackendStop(nullptr,d->backendStartedGen,d->backendActivationSeq,d->displayId);
                d->backendActive=false;
                d->hasBackendLayout=false;
                d->backendStartedGen=0;
                d->backendStartedOps=nullptr;
                backendStoppedCleanly=pending && d->displayMmioReady() &&
                    drainPendingBackendStops(true)==DrainStopStatus::Ok;
            } else if(d->hasPendingStop()) {
                backendStoppedCleanly=(d->displayMmioReady() &&
                                       drainPendingBackendStops(true)==DrainStopStatus::Ok);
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
                // A void stop callback alone cannot establish hardware quiescence.
                d->bootScanoutUncertain=true;
            }
            d->shownSlot=-1;
            if(d->ml) {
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
            d->fenceFor=nullptr;d->fenceTarget=0;d->fenceTarget1=0;d->fenceSince=0;d->fenceCaptured=false;d->fenceCapturedBothRings=false;d->fenceSlow=false;d->traceGpuComplete=false;
            d->timedKickDeferred=false;
            return kIOReturnSuccess;
        };
        if(IOLock *lock=__atomic_load_n(&gSnapshotLock,__ATOMIC_ACQUIRE)) {
            IOLockLock(lock);
            auto *expected=this;
            __atomic_compare_exchange_n(&gDirectDisplay,&expected,nullptr,false,__ATOMIC_ACQ_REL,__ATOMIC_ACQUIRE);
            IOLockUnlock(lock);
        }
        if(auto *loop=getWorkLoop())loop->runAction(revoke,this);
        else revoke(this,nullptr,nullptr,nullptr,nullptr);
        if(fenceWakeSource && &native_adreno_register_display_wake)native_adreno_register_display_wake(nullptr,nullptr);
        if(fenceWakeSource){fenceWakeSource->disable();if(IOWorkLoop *loop=getWorkLoop())loop->removeEventSource(fenceWakeSource);OSSafeReleaseNULL(fenceWakeSource);}
        if(fenceTimer){fenceTimer->cancelTimeout();if(IOWorkLoop *loop=getWorkLoop())loop->removeEventSource(fenceTimer);OSSafeReleaseNULL(fenceTimer);}
        if(wakeTimer){wakeTimer->cancelTimeout();if(IOWorkLoop *loop=getWorkLoop())loop->removeEventSource(wakeTimer);OSSafeReleaseNULL(wakeTimer);}
        gpuBypassRequest=nullptr;gpuBypassNext=false;
        if(latchTimer){latchTimer->cancelTimeout();if(IOWorkLoop *loop=getWorkLoop())loop->removeEventSource(latchTimer);OSSafeReleaseNULL(latchTimer);}
        suspendedPollArmed=false;
        releaseDirectResources();
        vsyncPllAnchor=0;latchCoarseWake=false;periodEst.reset();measuredPeriod=0;lastConfirmedLatchAbs=0;
        directOn=false;gPanelBlanked=false;
        if(logicalPM){PMstop();logicalPM=false;}
        primary=false;IOMobileFramebufferLegacy::stop(provider);OSSafeReleaseNULL(bootMapping);
    }
    // The panel is already lit by the firmware's GOP framebuffer, which is the one thing the original code's power-state word (the "powered" word
    // of the state pair) is meant to say; the platform subclass that normally writes it is not part of this
    // port, so without it the user client's wait (selector 6) answers kIOReturnBusy forever and the compositor never presents. This is the
    // original state setter (the virtual the original code calls with this same request shape) with only the powered word named.
    void announcePoweredByFirmware() {
        OriginalLegacyStateRequest request={1,0,0,1,1,{}};
        applyStateRequest(&request,false);
    }
    bool start(IOService *provider) override {
        unsigned observe=0;
        phase1=PE_parse_boot_argn("phase1-obs",&observe,sizeof observe) && observe==1;
        if(!startDisplay(provider))return false;
        if(phase1) {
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
        if(!startProducerSync()){stop(provider);return false;}
        startVsync();startDirect();
        if(!latchTimer && !wakeTimer) {
            IOWorkLoop *loop=getWorkLoop();
            IOTimerEventSource *wt=loop?IOTimerEventSource::timerEventSource(this,&NativeLegacyDisplay::wakeFired):nullptr;
            if(!wt || loop->addEventSource(wt)!=kIOReturnSuccess) {
                OSSafeReleaseNULL(wt);
                stop(provider);
                return false;
            }
            wakeTimer=wt;
        }
        return true;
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
    void publishMultiLayerProperties() {
        if(!ml)return;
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
        if(ml->maxLayers==1u){publishOneLayer();removeProperty("IOMFBDisableFlip");return;}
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
                if(qcom_dsi_backlight_set_level(raw)==kIOReturnUnsupported &&
                   sheng_backlight_set_level(raw)==kIOReturnUnsupported)
                    (void)qcom_dsi_backlight_set_nits(raw);
                if(dict->getCount()==1)return kIOReturnSuccess;
            }
        }
        return IOMobileFramebufferLegacy::setProperties(properties);
    }
    bool startDisplay(IOService *provider) {
        if(!IOMobileFramebufferLegacy::start(provider))return false;
        if(!native_legacy_ring) {
            const uint32_t cap=65536;
            volatile uint64_t (*memory)[2]=(volatile uint64_t (*)[2])IOMallocZero(sizeof(uint64_t)*2*cap);
            if(memory) {native_legacy_ring=memory;native_legacy_ring_cap=cap;}
        }
        if(primary && bootMapping)announcePoweredByFirmware();
        gPanelBlanked=false;__atomic_store_n(&native_legacy_panel_off,0u,__ATOMIC_RELEASE);
        unsigned enabled=0;PE_parse_boot_argn("offline-legacy-pm",&enabled,sizeof(enabled));
        if(!enabled)return true;
        unsigned phase=0;PE_parse_boot_argn("offline-legacy-phase",&phase,sizeof(phase));
        if(enabled!=1 || phase!=4 || !provider || !bootMapping || !primary) {
            native_legacy_pm_observed(1,kIOReturnNotReady,0);IOMobileFramebufferLegacy::stop(provider);return false;
        }
        // Actual IOKit PM lifecycle for logical scanout scheduling only. GOP
        // provides no panel power switch: neither state advertises physical
        // power output, power control or a hardware power transition.
        static IOPMPowerState states[2]={};
        states[0].version=states[1].version=1;
        states[1].capabilityFlags=kIOPMDeviceUsable;
        PMinit();logicalPM=initialized;
        if(!logicalPM){native_legacy_pm_observed(1,kIOReturnNotReady,0);IOMobileFramebufferLegacy::stop(provider);return false;}
        provider->joinPMtree(this);
        IOReturn status=registerPowerDriver(this,states,2);native_legacy_pm_observed(1,status,0);
        if(status==kIOReturnSuccess){status=changePowerStateToPriv(1);native_legacy_pm_observed(2,status,1);}
        if(status!=kIOReturnSuccess){PMstop();logicalPM=false;IOMobileFramebufferLegacy::stop(provider);return false;}
        return true;
    }
    void applyPowerStateLocked(unsigned long ordinal) {
        if(ordinal==0) {
            panelPowerOff=true;standbyRequested=true;displayAwakeConfirmed=false;
            __atomic_store_n(&native_legacy_panel_off,1u,__ATOMIC_RELEASE);
            if(&sheng_display_standby_notify)sheng_display_standby_notify(true);
        } else if(ordinal==1) {
            panelPowerOff=false;
            if(!gPanelBlanked) {
                standbyRequested=false;
                __atomic_store_n(&native_legacy_panel_off,0u,__ATOMIC_RELEASE);
                if(&sheng_display_standby_notify)sheng_display_standby_notify(false);
                // When the non-blocking readiness symbol is absent, restore displayAwakeConfirmed on authorized
                // PM-on resume so suspended confirmations and parked queue kicks do not spuriously time out.
                if(&sheng_display_standby_mmio_ready) {
                    (void)displayMmioReady();
                } else if(!&sheng_system_sleeping || __atomic_load_n(&sheng_system_sleeping,__ATOMIC_ACQUIRE)==0u) {
                    displayAwakeConfirmed=(!&sheng_display_standby_wait_awake) || sheng_display_standby_wait_awake();
                }
            } else {
                // Even if gPanelBlanked is true (parked blank, or blank/non-blank queued behind an active latch),
                // reconcile standby state through the unified head-resumption policy.
                (void)prepareHeadForResume();
            }
            resumeSuspendedConfirmation();
        }
    }
    IOReturn setPowerState(unsigned long ordinal,IOService *device) override {
        if(!logicalPM)return IOMobileFramebufferLegacy::setPowerState(ordinal,device);
        if(ordinal>1 || !bootMapping){native_legacy_pm_observed(3,kIOReturnUnsupported,ordinal);return kIOReturnUnsupported;}
        native_legacy_pm_observed(3,kIOReturnSuccess,ordinal);
        IOReturn status=IOMobileFramebufferLegacy::setPowerState(ordinal,device);
        if(status==kIOReturnSuccess) {
            struct Args { NativeLegacyDisplay *display; unsigned long ordinal; } args={this,ordinal};
            auto apply=[](OSObject *,void *a0,void *,void *,void *)->IOReturn {
                auto *a=static_cast<Args *>(a0);
                a->display->applyPowerStateLocked(a->ordinal);
                return kIOReturnSuccess;
            };
            IOWorkLoop *loop=getWorkLoop();
            if(loop)loop->runAction(apply,this,&args);
            else applyPowerStateLocked(ordinal);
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
        if(kicking){rekick=true;return;}
        kicking=true;
        do {
            rekick=false;
            kickOnce();
        } while(rekick && !transferred);
        kicking=false;
    }
    // Multi-layer direct scanout execution path. Returns true when handled (flipped, blanked, deferred on fence,
    // or retired); returns false ONLY when a single BGRA/RGhA layer failed direct mapping and may safely use CPU/GPU fallback.
    bool kickOnceMultiLayer(const OriginalLegacySwapRequest *request) {
        if(!ml || !request)return false;
        if(latchRequest){stat(5);return true;}
        const bool gpuBypass=gpuBypassNext || (gpuBypassRequest==request);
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
        ValidatedPlan plan={};
        if(!mlCopyValidatedPlan(request,&plan)) {
            if(!mlAdoptUnvalidatedSwap(request) || !mlCopyValidatedPlan(request,&plan)) {
                native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return true;
            }
        }
        if(plan.terminalFailure) {
            failUnshownSwap(request,canTimerKickNow());
            return true;
        }
        if(reslotBudgetExpired(request))return retry();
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
            if(!alreadyBlankInStandby && !native_legacy_prepare_scanout()) {
                native_legacy_transfer_observed(kIOReturnNotReady,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return true;
            }
            if(!bootPreFilledBlack) {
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
                if(!bootCallerResuming && !waitDisplayAwake()) {
                    stat(8);note(8,-1,request);
                    failUnshownSwap(request,false);
                    return true;
                }
                // blank(true) detaches fetches. A later copy requires the actual GOP route.
                const BootTransition bt=directToBoot(request,recovery?BootCaller::Recovery:BootCaller::Blank);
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
        if(plan.blank && (plan.background & 0x00ffffffu)==0u)return blackBoot(false);
        if(!gpuBypass && !native_legacy_prepare_scanout())return retry();
        // Resolve activation before selecting mappings or taking any producer targets.
        refreshFrameBackend();
        if(backendStartDeferred && !displayMmioReady()) {
            if(!waitDisplayAwake()) {failUnshownSwap(request,false);return true;}
            refreshFrameBackend();
        }
        if(backendStartDeferred || !backendActive ||
           backendStartedGen!=__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE))return retry();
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
            if(plan.activeMask==1u && plan.layers[0].updated && plan.layers[0].surface && !plan.layers[0].video.enabled() &&
               nativeScanoutFormat(plan.layers[0].format,plan.layers[0].planes))return false;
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
                if(nativeDpuBackendHasV2(b.ops) && b.ops->reserveScanout)
                    b.ops->reserveScanout(b.ops->context,prepCount?prepKeys:nullptr,prepCount);
            }
            if(!gpuWroteLayers(request,slots,native_dpu::kMaxLayers,&pendingE1)) {
                transferred=true;
                return true;
            }
        }
        if(!waitDisplayAwake()) {
            mlReleaseReservations();
            failUnshownSwap(request,false);
            return true;
        }
        const ActiveDpuBackend b=loadActiveDpuBackend();
        if(!b.ops || b.gen!=backendStartedGen)return retry();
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
        for(unsigned l=0;l<native_dpu::kMaxLayers;++l) {
            ml->pendingSlots[l]=slots[l];
            if(slots[l]>=0)submittedAt[slots[l]]=slotSubmission;
            if(descs[l].active) {
                ml->nextLayerState[l]={true,descs[l].format,descs[l].transfer,descs[l].stride,
                                       descs[l].geom,descs[l].video,descs[l].ubwc};
            } else ml->nextLayerState[l]={};
        }
        ml->nextBackground=plan.background;
        ml->pendingActiveCount=activeCount;
        ml->pendingFullReplacement=fullReplacement;
        pendingSlot=slots[0];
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
        if(enabled!=1 || !logicalPM || !bootMapping || !primary){stat(3);return;}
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
            if(!ml){stat(4);return;}
            if(!mlAdoptUnvalidatedSwap(request)) {
                stat(4);
                native_legacy_transfer_observed(kIOReturnBadArgument,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return;
            }
        }
        if(!ml && presentNotDue(request))return;
        if(ml && kickOnceMultiLayer(request))return;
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
            if(!native_legacy_prepare_scanout()) {
                native_legacy_transfer_observed(kIOReturnNotReady,request,0);
                failUnshownSwap(request,canTimerKickNow());
                return;
            }
            const bool alreadyBlankInStandby=standbyRequested && bootScanoutCurrent() && bootPreFilledBlack;
            if(!alreadyBlankInStandby) {
                if(directOn && !bootScanoutCurrent() && !backendBootConfirmPending && !backendFlipDeferred && !bootPreFilledBlack) {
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
                if(!waitDisplayAwake()) {
                    stat(8);note(8,-1,request);
                    failUnshownSwap(request,false);
                    return;
                }
                const BootTransition bt=directToBoot(request,BootCaller::Blank);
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
            transferred=true;
            native_legacy_frame_observed(1,0,0,0,0,0);
            stat(8);note(8,-1,request);
            {const uint32_t colors[4]={0xff000000U,0,0,0};const uint64_t counts[4]={(uint64_t)bw*bh,0,0,0};native_legacy_frame_colors_observed(colors,counts,0);}
            native_legacy_transfer_observed(kIOReturnSuccess,request,blankLength);
            finishTransfer(request,false,mach_absolute_time());
            reconcileBlankStandbyAfter(request);
            return;
        }
        if(!surface->metaCast("IOSurface"))return;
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
        if(!memory || !memory->metaCast("IOMemoryDescriptor") ||
           !nativeScanoutFormat(format,planes) ||
           !native_legacy_rect_in_bounds(srcRect,surfW,surfH) ||
           !native_legacy_rect_in_bounds(dstRect,width,height) ||
           !native_legacy_surface_bounds_bpp(srcRect[0]+srcRect[2],srcRect[1]+srcRect[3],bpp,sourceStride,allocation,memory->getLength()) ||
           PE_current_console(&video) || video.v_baseAddr!=bootMapping->getPhysicalAddress() ||
           video.v_width!=width || video.v_height!=height || video.v_depth!=32 || video.v_rotate ||
           !native_legacy_surface_bounds(width,height,video.v_rowBytes,bootMapping->getLength(),bootMapping->getLength())) {
            native_legacy_transfer_observed(kIOReturnNotReady,request,0);return;
        }
        const bool nativeFull=native_legacy_is_full_rect(srcRect,width,height) &&
            native_legacy_is_full_rect(dstRect,width,height) && surfW>=width && surfH>=height;
        // The diagnostic renderer repaints the page over the scanout until it is told the system owns the display; the GPU path needs that as much
        // as the CPU copy (int-093: accepted swaps were GPU-copied under a page that kept drawing).
        const bool gpuBypass=gpuBypassNext || (gpuBypassRequest==request);
        if(!gpuBypass) {
            if(!native_legacy_prepare_scanout()) {native_legacy_transfer_observed(kIOReturnNotReady,request,0);return;}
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
        refreshFrameBackend();
        if(legacyDispatch && ml){releaseFenceForRequest(request);kickSwapQueue();return;}
        if(!ml && nativeFull && directOn && !half && !gpuBypass && !latchRequest && !backendFlipDeferred && !backendBootConfirmPending) {
            // A boot latch can free every slot. Finish the copy that requested
            // it against the original descriptor before mapping the next frame.
            int slot=bootCallerResuming?-1:directSlot(surface,memory);
            // R12-B5: When directSlot() fails (-1), fence cpuSource=memory so backend-only fence
            // configs cannot take the CPU-only shortcut before falling through to CPU copy.
            if(!gpuWrote(request,slot>=0?&directSlots[slot]:nullptr,&pendingE1,slot>=0?nullptr:memory)) {transferred=true;return;}
            if(slot<0)cpuSourceFenced=true;
            if(slot>=0) {
                if(!waitDisplayAwake()) {
                    failUnshownSwap(request,false);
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
                const FlipOutcome outcome=flip(directSlots[slot].iova,uint32_t(sourceStride),&directSlots[slot],request);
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
                    const FlipOutcome o2=flip(directSlots[slot].iova,uint32_t(sourceStride),&directSlots[slot],request);
                    if(o2==FlipOutcome::Busy){deferBackendFlip(request,slot,uint32_t(sourceStride));return;}
                    if(o2!=FlipOutcome::Submitted){failUnshownSwap(request,canTimerKickNow());return;}
                    noteSlotFlipSubmitted(request,slot,uint32_t(sourceStride));
                    return;
                }
                if(outcome==FlipOutcome::Busy) {
                    deferBackendFlip(request,slot,uint32_t(sourceStride));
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
            if(!gpuWrote(request,fSlot>=0?&directSlots[fSlot]:nullptr,&pendingE1,memory)) {transferred=true;return;}
            cpuSourceFenced=true;
        }
        if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
        BootWrite write;
        if(!beginBootWrite(write))return;
        if(directOn && !bootScanoutCurrent() && !backendBootConfirmPending && !backendFlipDeferred && !bootPreFilledBlack) {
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
        if(!waitDisplayAwake()) {
            failUnshownSwap(request,false);
            return;
        }
        if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
        // A replacement during wake may have detached the firmware route
        // after the prefill decision. Restart before offering any GOP pixels.
        if(directOn && !bootPreFilledBlack && !bootScanoutCurrent()) {
            parkPendingKickIfWork();
            return;
        }
        const BootTransition bt=directToBoot(request,BootCaller::Copy);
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
        stat(7);note(7,-1,request);
        if(gpuBypass){gpuBypassNext=false;if(gpuBypassRequest==request)gpuBypassRequest=nullptr;}
        if(!bootWriteCurrent()){failUnshownSwap(request,canTimerKickNow());return;}
        if(nativeFull && !gpuBypass && native_legacy_gpu_offer(this,memory,sourceStride,width,height,half?halfOfferFormat():NGP_BGRX8888)) {
            recordBootWrite();
            write.handOffToGpu();
            // The GPU writes the scanout memory behind the CPU's back: the differential copy's picture of it is stale from now on.
            native_legacy_swap_stage(1);countFormat(half?7:6);
            obsPath(half?3:2);
            shadowValid=false;gpuRequest=request;gpuTraceRequest=traceId(request);gpuLength=length;transferred=true;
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
        // R12-B5: Common producer-synchronization prerequisite for EVERY CPU read path (including
        // rejected GPU offers for ordinary full-screen BGRA and half-float swaps).
        // Both waking and mapping can replace the producer. Reuse an approval
        // only while the registry generation that issued it is still current.
        auto cpuSourceReady=[&]() {
            if(cpuSourceFenced && fenceBackendGen==__atomic_load_n(&gDpuBackendGen,__ATOMIC_ACQUIRE))return true;
            if(cpuSourceFenced)refreshFrameBackend();
            if(!gpuWrote(request,nullptr,&pendingE1,memory)) {
                gpuBypassRequest=request;
                transferred=true;
                return false;
            }
            cpuSourceFenced=true;
            return true;
        };
        if(!cpuSourceReady())return;
        if(reslotBudgetExpired(request)){failUnshownSwap(request,canTimerKickNow());return;}
        // Read write-combined surfaces through a cacheable mapping. Neither
        // mapping nor scanout preparation is part of the producer query.
        IOMemoryMap *source=memory->map(kIOMapAnywhere|kIOMapReadOnly|kIOMapCopybackCache);
        if(!source || !source->getVirtualAddress() || source->getLength()<allocation) {
            OSSafeReleaseNULL(source);native_legacy_transfer_observed(kIOReturnNoMemory,request,0);return;
        }
        if(nativeFull && !half && !native_legacy_copy_layout(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),
            bootMapping->getLength(),video.v_rowBytes,reinterpret_cast<const void *>(source->getVirtualAddress()),
            source->getLength(),sourceStride,width,height)) {
            OSSafeReleaseNULL(source);native_legacy_transfer_observed(kIOReturnBadArgument,request,0);return;
        }
        if(!native_legacy_prepare_scanout()) {
            OSSafeReleaseNULL(source);native_legacy_transfer_observed(kIOReturnNotReady,request,0);return;
        }
        if(!bootWriteCurrent() || reslotBudgetExpired(request)) {
            OSSafeReleaseNULL(source);failUnshownSwap(request,canTimerKickNow());return;
        }
        if(!cpuSourceReady()){OSSafeReleaseNULL(source);return;}
        flush_dcache64((addr64_t)source->getVirtualAddress(),(unsigned)source->getLength(),false);
        if(!bootWriteCurrent() || reslotBudgetExpired(request)) {
            OSSafeReleaseNULL(source);failUnshownSwap(request,canTimerKickNow());return;
        }
        // Pin the approving provider through the reads, never across map().
        // A change during cache maintenance requires a fresh pass.
        auto producer=loadActiveDpuBackend();
        if(producer.contended || producer.gen!=fenceBackendGen) {
            producer.release();
            OSSafeReleaseNULL(source);
            gpuBypassRequest=request;
            parkPendingKickIfWork();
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
        recordBootWrite();
        auto finishCopy=[&](unsigned format,unsigned path) {
            producer.release();
            OSSafeReleaseNULL(source);
            // Stop can detach the mixers even while we own boot DRAM.
            if(!bootWriteCurrent()){failUnshownSwap(request,canTimerKickNow());return;}
            transferred=true;countFormat(format);obsPath(path);
            native_legacy_transfer_observed(kIOReturnSuccess,request,length);
            finishTransfer(request,false,mach_absolute_time());
        };
        if(!nativeFull) {
            uint64_t copyStart;__asm__ volatile("isb\n\tmrs %0, cntpct_el0":"=r"(copyStart));
            const int blitted=native_legacy_blit_scaled(
                reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),
                bootMapping->getLength(),video.v_rowBytes,width,height,
                reinterpret_cast<const void *>(source->getVirtualAddress()),source->getLength(),sourceStride,
                srcRect,dstRect,half?1:0,half?halfTable():nullptr,0xff000000U);
            if(!blitted) {
                OSSafeReleaseNULL(source);native_legacy_transfer_observed(kIOReturnBadArgument,request,0);return;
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
                OSSafeReleaseNULL(source);native_legacy_transfer_observed(kIOReturnBadArgument,request,0);return;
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
                OSSafeReleaseNULL(source);native_legacy_transfer_observed(kIOReturnBadArgument,request,0);return;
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
        OSSafeReleaseNULL(gpuPresenter);
        BootWrite::finish(displayId);
        if(!request)return;
        gpuRequest=nullptr;
        if(gpuRetired) {
            // The swap retired when the client took it; its copy ending only releases the next frame. A failed copy loses this frame
            // (the next one takes the CPU copy).
            gpuRetired=false;
            if(status==0)native_legacy_transfer_observed(kIOReturnSuccess,request,gpuLength);
            else {native_legacy_early_failures=native_legacy_early_failures+1;native_legacy_gpu_fallback_observed(status);gpuBypassNext=true;}
            transferred=false;kickSwapQueue();return;
        }
        if(status==0) {
            native_legacy_transfer_observed(kIOReturnSuccess,request,gpuLength);
            finishTransfer(request,true,mach_absolute_time());return;
        }
        native_legacy_gpu_fallback_observed(status);
        transferred=false;gpuBypassRequest=request;kickSwapQueue();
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
            if(!ml || !mlIsQueuedSwap(request))removeValidated(request);
            transferred=false;
            timedKickDeferred=false;
            const OriginalLegacySwapRequest *head=pendingSwapRequest();
            if(head && head!=request)kickSwapQueue();
            return;
        }
        // The unchanged family has retired this generation and released its current reference. Permit the next independently validated
        // single pending frame. Keep the latch set while completion can reenter this method, and whenever retirement remains disabled.
        transferred=false;
        kickSwapQueue();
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
        fenceFor=nullptr;fenceMemory=nullptr;fencePhysical=0;fenceMidPhysical=0;fenceLastPhysical=0;fenceMapGen=0;fenceBackendGen=0;
        fenceUbwcActive=false;fenceUsedBackend=false;
        fenceTarget=0;fenceTarget1=0;fenceSince=0;fenceCaptured=false;fenceCapturedBothRings=false;fenceSlow=false;traceGpuComplete=false;
        hasBackendLayout=false;
        for(unsigned i=0;i<8;++i){validated[i]=nullptr;validatedRetrySince[i]=0;validatedAt[i]=0;validatedAtMach[i]=0;traceRequestIds[i]=0;}
        cancelGpuSwap();
        gpuBypassRequest=nullptr;gpuBypassNext=false;
        transferred=false;pendingSwapTime=0;timedKickDeferred=false;bootPreFilledBlack=false;
        publishProtectedScanoutState();
        if(panelPowerOff || gPanelBlanked) {
            standbyRequested=true;displayAwakeConfirmed=false;
            if(&sheng_display_standby_notify)sheng_display_standby_notify(true);
        }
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
        fenceFor=nullptr;fenceMemory=nullptr;fencePhysical=0;fenceMidPhysical=0;fenceLastPhysical=0;fenceMapGen=0;fenceBackendGen=0;
        fenceUbwcActive=false;fenceUsedBackend=false;
        fenceTarget=0;fenceTarget1=0;fenceSince=0;fenceCaptured=false;fenceCapturedBothRings=false;fenceSlow=false;traceGpuComplete=false;
        hasBackendLayout=false;
        if(!keepHardwareLatch)resetMultiLayerOnCancel();
        for(unsigned i=0;i<8;++i){validated[i]=nullptr;validatedRetrySince[i]=0;validatedAt[i]=0;validatedAtMach[i]=0;traceRequestIds[i]=0;}
        cancelGpuSwap();
        gpuBypassRequest=nullptr;gpuBypassNext=false;
        if(!keepHardwareLatch)transferred=false;
        pendingSwapTime=0;timedKickDeferred=false;bootPreFilledBlack=false;
        publishProtectedScanoutState();
        if(panelPowerOff || gPanelBlanked) {
            standbyRequested=true;displayAwakeConfirmed=false;
            if(&sheng_display_standby_notify)sheng_display_standby_notify(true);
        }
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
                         int *outExcludeSlot=nullptr,uint64_t *outExcludeId=nullptr) {
        auto bytes=reinterpret_cast<const unsigned char *>(request);
        auto word=[&](unsigned offset){uint32_t value=0;memcpy(&value,bytes+offset,4);return value;};
        firstSurface=nullptr;reason=1;bool accepted=false;
        plan={};
        unsigned enabled=1;PE_parse_boot_argn("offline-legacy-validate",&enabled,sizeof(enabled));
        if(enabled==1 && logicalPM && primary && bootMapping && request && ml) {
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
                    const IOInterruptState st=mlLock();
                    const unsigned maxLayers=ml->maxLayers;
                    const bool tenBitEnabled=ml->tenBitEnabled,fp16Enabled=ml->fp16Enabled,yuvEnabled=ml->yuvEnabled;
                    if(outValEpoch)*outValEpoch=ml->valEpoch;
                    if(outCheckVictim)*outCheckVictim=!useCurrentState;
                    if(outExcludeSlot)*outExcludeSlot=-1;
                    if(outExcludeId)*outExcludeId=0u;
                    if(useCurrentState) {
                        for(unsigned l=0;l<native_dpu::kMaxLayers;++l)prevState[l]=ml->curLayerState[l];
                        prevBg=ml->curBackground;
                    } else {
                        const int targetSlot=mlFindTargetSlotLocked(request,false);
                        if(targetSlot>=0 && ml->plans[targetSlot].valid) {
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
                                    countFormat(3);native_legacy_formats[4]=format;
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
                            const bool fmtOk=nativeDirectRgbFormat(format,planes,tenBitEnabled,fp16Enabled);
                            const uint32_t bpp=nativeHalf(format,planes)?8u:4u;
                            if(!fmtOk || stride>0xffffu || (stride&3u) ||
                               stride*(uint64_t(srect[1])+srect[3])>UINT32_MAX ||
                               memory->getLength()>uint64_t(native_dpu::kMaxSlotPages)*4096ull ||
                               !native_legacy_surface_bounds_bpp(srect[0]+srect[2],srect[1]+srect[3],bpp,stride,alloc,memory->getLength())) {
                                reason=4;layersOk=false;
                                if(recordRejects) {
                                    if(!fmtOk){countFormat(3);native_legacy_formats[4]=format;}
                                    native_legacy_surface_rejected(surfW,surfH,format,planes,stride,alloc,memory->getLength());
                                }
                                break;
                            }
                            // Match directSlot()/kickOnceMultiLayer() UBWC resolution without allocating slots or touching HW:
                            // query registered UBWC metadata so dry[l].ubwc/stride/mrEligible and hard-reject checks match 1:1.
                            // Reuse ml->slotAnchors[] (1:1 lifetime with retained ml->slots[]) so steady-state 120 Hz swaps on
                            // companion-UBWC surfaces avoid 0->1->0 VM UPL prepare()/complete() churn while still observing live UBWC changes.
                            native_dpu::UbwcInfo ubwc={};
                            if(backendActive && &native_dpu_ubwc_ready && native_dpu_ubwc_ready() &&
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
                                        const uint32_t maxPages=directPagesCap?directPagesCap:native_dpu::kMaxSlotPages;
                                        const ActiveDpuBackend ub=loadActiveDpuBackend();
                                        const bool isCompanion=(&native_dpu_ubwc_companion_matches)
                                            ? !native_dpu_ubwc_companion_matches(anchorPa,nullptr,true)
                                            : (!ub.contended && ub.gen==backendStartedGen && ub.ops &&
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
                        if(plan.blank) {
                            if(updated & 0x8000000fu) {
                                reason=((plan.background & 0x00ffffffu)==0u)?5u:0u;
                                accepted=true;
                            } else {
                                reason=2;
                            }
                        } else {
                            bool routeOk=true;
                            const ActiveDpuBackend b=loadActiveDpuBackend();
                            if(b.contended)routeOk=false;
                            else if(backendActive && b.gen==backendStartedGen && b.ops && b.ops->canScanout) {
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
        if(!mlStoreValidatedPlan(request,plan,true,true))return false;
        stat(0);note(1,-1,request);
        return true;
    }
    bool validateSwapMultiLayer(const OriginalLegacySwapRequest *request) {
        OSObject *firstSurface=nullptr;unsigned reason=1;
        ValidatedPlan plan={};
        const uint64_t initialSpecId=mlSpeculativeId(request);
        bool valid=false,accepted=false;
        for(unsigned attempt=0;attempt<3u;++attempt) {
            firstSurface=nullptr;reason=1;plan={};
            uint64_t snapEpoch=0u,excludeId=0u;
            bool checkVictim=false;
            int excludeSlot=-1;
            valid=mlBuildSwapPlan(request,false,plan,reason,firstSurface,attempt==0u,
                                  &snapEpoch,&checkVictim,&excludeSlot,&excludeId);
            if(!valid)break;
            bool epochStale=false;
            accepted=mlCacheValidation(request,plan,snapEpoch,checkVictim,excludeSlot,excludeId,&epochStale);
            if(accepted || !epochStale)break;
        }
        if(accepted) {
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
            handOffConsole();
#endif
            if(reason==5 && mlSuppliesRequiredUpdates(plan)){gPanelBlanked=true;__atomic_store_n(&native_legacy_panel_off,1u,__ATOMIC_RELEASE);}
            else if(reason==0){const bool wasBlanked=gPanelBlanked;gPanelBlanked=false;if(!panelPowerOff){if(wasBlanked)standbyRequested=false;__atomic_store_n(&native_legacy_panel_off,0u,__ATOMIC_RELEASE);if(wasBlanked && &sheng_display_standby_notify)sheng_display_standby_notify(false);resumeSuspendedConfirmation(false,false);}}
            stat(0);note(1,-1,request);
            const unsigned depth=validatedCount();if(depth>native_legacy_swapstat[15])native_legacy_swapstat[15]=depth;
        } else if(valid) {
            reason=2;
            mlRemoveValidatedIfId(request,initialSpecId,true);
        } else mlRemoveValidated(request,true);
        native_legacy_swap_validation_observed(accepted,reason,request,firstSurface);
        return accepted;
    }
    bool validateSwap(const OriginalLegacySwapRequest *request) override {
        if(ml)return validateSwapMultiLayer(request);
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
        if(enabled==1 && logicalPM && primary && bootMapping && request) {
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
                        if(!nativeScanoutFormat(format,planes)) {countFormat(3);native_legacy_formats[4]=format;}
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
        if(accepted){
#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS
            handOffConsole();
#endif
            if(reason==5){gPanelBlanked=true;__atomic_store_n(&native_legacy_panel_off,1u,__ATOMIC_RELEASE);}
            else if(reason==0){const bool wasBlanked=gPanelBlanked;gPanelBlanked=false;if(!panelPowerOff){if(wasBlanked)standbyRequested=false;__atomic_store_n(&native_legacy_panel_off,0u,__ATOMIC_RELEASE);if(wasBlanked && &sheng_display_standby_notify)sheng_display_standby_notify(false);resumeSuspendedConfirmation(false,false);}}
            addValidated(request);stat(0);note(1,-1,request);const unsigned depth=validatedCount();if(depth>native_legacy_swapstat[15])native_legacy_swapstat[15]=depth;}
        else removeValidated(request);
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
                OSSafeReleaseNULL(bootMapping);bootMapping=mapping;mapping=nullptr;primary=video.v_display==1;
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
extern "C" void native_legacy_direct_snapshot(void) {
    IOLock *lock=__atomic_load_n(&gSnapshotLock,__ATOMIC_ACQUIRE);
    if(!lock)return;
    IOLockLock(lock);
    if(NativeLegacyDisplay *d=__atomic_load_n(&gDirectDisplay,__ATOMIC_ACQUIRE))d->snapshotLocked();
    IOLockUnlock(lock);
}
IOService *native_legacy_display_allocate(void) {return new NativeLegacyDisplay;}
extern "C" void native_legacy_gpu_bind(void *display,IOService *presenter) {static_cast<NativeLegacyDisplay *>(display)->bindGpuPresenter(presenter);}
extern "C" void native_legacy_gpu_complete(void *display,int status) {if(display)static_cast<NativeLegacyDisplay *>(display)->gpuComplete(status);}
