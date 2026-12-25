// SPDX-License-Identifier: BSD-2-Clause-Patent
// Board-agnostic DPU Scanout Backend Interface for NativeLegacyDisplay.
// Allows SoC/board DPU drivers (e.g. SM8550 DPU 9.0, SM8650 DPU 10.0) to register
// enhanced multi-layer, SmartDMA, QSEED4, YUV/10-bit/FP16/UBWC, fast-flip,
// per-page SMMU leaf audit, producer live-scanout write-wait, and dynamic
// refresh-rate / VFP DCS hooks while keeping the built-in 2-pipe VIG0+VIG1
// linear BGRA direct scanout and GOP copy fallback intact when unregistered.
#pragma once
#include <stdint.h>
#include <stddef.h>

namespace native_dpu {

static constexpr uint32_t kBackendAbiVersion = 1U;
static constexpr uint32_t kBackendAbiVersionV2 = 2U;
static constexpr uint32_t kMaxLayers = 4U;
static constexpr uint32_t kMaxDirectSlots = 12U;
static constexpr uint32_t kDefaultSlotMask1Layer = 0x000fU;      // slots 0..3 only (1-layer default)
static constexpr uint32_t kDefaultSlotMaskMultiDpSafe = 0x0f0fU; // slots 0..3, 8..11 (preserves DP 4..7, WB 12)
static constexpr uint32_t kMaxAllowedSlotMask = 0x0fffU;         // slots 0..11 max; never touches WB slot 12
static constexpr uint32_t kMaxSlotPages = 16384U; // 64 MiB at 4 KiB SMMU leaves

// Pixel format FourCCs handled by enhanced DPU backends.
static constexpr uint32_t kFmtBgra8 = 0x42475241U;   // 'BGRA'
static constexpr uint32_t kFmtL10r  = 0x6c313072U;   // 'l10r' 10-bit RGB
static constexpr uint32_t kFmtRgba16f = 0x52476841U; // 'RGhA' FP16 RGBA
static constexpr uint32_t kFmtNv12Video = 0x34323076U; // '420v' 8-bit NV12 video range
static constexpr uint32_t kFmtNv12Full  = 0x34323066U; // '420f' 8-bit NV12 full range
static constexpr uint32_t kFmtP010Video = 0x78343230U; // 'x420' 10-bit P010 video range
static constexpr uint32_t kFmtP010Full  = 0x78663230U; // 'xf20' 10-bit P010 full range

// Capability bits advertised by a registered DPU backend.
enum CapBits : uint64_t {
    kCapMultiLayer     = 1ULL << 0,
    kCapSmartDma       = 1ULL << 1,
    kCapQseed4         = 1ULL << 2,
    kCapYuvNv12P010    = 1ULL << 3,
    kCap10BitL10r      = 1ULL << 4,
    kCapFp16Rgha       = 1ULL << 5,
    kCapUbwcDirect     = 1ULL << 6,
    kCapUbwcCompanion  = 1ULL << 7,
    kCapFastFlip       = 1ULL << 8,
    kCapSmmuLeafAudit  = 1ULL << 9,
    kCapDynamicRefresh    = 1ULL << 10,
    kCapVfpDcs            = 1ULL << 11,
    kCapDefaultMultiLayer = 1ULL << 12, // verified multi-layer backend: default dpu-layers to 4 (dpu-layers=1 opts out)
};

// Fence query status codes returned by querySurfaceFences.
enum FenceStatus : uint32_t {
    kFenceReadyGlobal   = 1U,
    kFenceReadySurface  = 2U,
    kFenceLockContended = 3U, // deferred lock-contention re-query on next poll/wake
    kFenceMixedAlias    = 4U,
    kFenceUnavailable   = 5U,
    kFenceInvalidKey    = 6U,
    kFenceSurfaceFlag   = 7U,
    kFenceRecoveryDrain = 8U,
    kFenceDiffExtent    = 9U,
    kFenceNoProof       = 10U,
};

struct Geometry {
    uint32_t sx, sy, sw, sh;
    uint32_t dx, dy, dw, dh;
    constexpr bool operator==(const Geometry &o) const
    {
        return sx == o.sx && sy == o.sy && sw == o.sw && sh == o.sh &&
               dx == o.dx && dy == o.dy && dw == o.dw && dh == o.dh;
    }
    constexpr bool scaled() const { return sw != dw || sh != dh; }
};

struct UbwcInfo {
    bool active;
    uint32_t pixelOffset;
    uint32_t pixelPitch;
    uint32_t flagPitch;
    uint32_t totalBytes;
};

struct VideoPlane {
    uint64_t offset;
    uint64_t row;
    uint64_t width;
    uint64_t height;
    uint64_t element;
    uint64_t size;
};

struct VideoInfo {
    uint32_t yBase;
    uint32_t uvBase;
    uint32_t yPitch;
    uint32_t uvPitch;
    uint32_t bytes;
    uint16_t matrix;     // 601, 709, or 2020
    bool tenBit;         // P010 vs NV12
    bool fullRange;      // full vs video range
    uint8_t transfer;    // color transfer function ID
    constexpr bool enabled() const { return uvPitch != 0U; }
};

inline bool isVideoFormat(uint32_t f)
{
    return f == kFmtNv12Video || f == kFmtNv12Full || f == kFmtP010Video || f == kFmtP010Full;
}

inline bool validateVideo(uint32_t format, const Geometry &g, const VideoPlane (&plane)[2],
                          uint64_t bytes, unsigned matrix, VideoInfo &out)
{
    if (!isVideoFormat(format) || !bytes || bytes > (64ULL << 20) || !g.sw || !g.sh ||
        ((g.sx | g.sy | g.sw | g.sh) & 1U) ||
        (matrix != 601U && matrix != 709U && matrix != 2020U))
        return false;
    const bool ten = (format == kFmtP010Video || format == kFmtP010Full);
    uint64_t end = 0;
    for (unsigned i = 0; i < 2; ++i) {
        const auto &p = plane[i];
        const uint64_t sample = (ten ? 2ULL : 1ULL) << i;
        const uint64_t w = (uint64_t(g.sx) + g.sw) >> i;
        const uint64_t h = (uint64_t(g.sy) + g.sh) >> i;
        if (p.element != sample || p.width < w || p.height < h || (p.row & 15ULL) ||
            (p.offset & 63ULL) || p.row > 65535ULL || w * sample > p.row ||
            p.offset < end || p.offset >= bytes || !p.size || p.size > bytes - p.offset ||
            (h - 1ULL) * p.row + w * sample > p.size)
            return false;
        end = p.offset + p.size;
    }
    out = {
        uint32_t(plane[0].offset), uint32_t(plane[1].offset),
        uint32_t(plane[0].row), uint32_t(plane[1].row),
        uint32_t(end), uint16_t(matrix), ten,
        (format == kFmtNv12Full || format == kFmtP010Full), 0U
    };
    return true;
}

// Physical 3-point surface signature + SMMU slot identity for per-page leaf audit and producer write-wait.
struct SurfaceKey {
    uint64_t first = 0;
    uint64_t middle = 0;
    uint64_t last = 0;
    uint32_t iova = 0;
    uint32_t pages = 0;
    uint64_t mappingSerial = 0;
    uint64_t anchorPa = 0; // v2: original IOSurface physical anchor when UBWC companion is active
};

struct LayerDesc {
    bool active = false;
    bool mrEligible = false;   // SmartDMA multi-rect eligible (linear, unscaled, RGB)
    uint32_t format = 0;
    uint8_t transfer = 0;
    uint32_t stride = 0;
    uint32_t iova = 0;
    Geometry geom = {};
    UbwcInfo ubwc = {};
    VideoInfo video = {};
    SurfaceKey surface = {};
};

// Same-layout fast-flip signature: when matches() returns true, pipe routing, QSEED4 scaler,
// CSC, and blend stages can be reused and only source addresses / CTL flush updated.
struct FetchLayout {
    bool active[kMaxLayers] = {};
    uint32_t stride[kMaxLayers] = {};
    uint32_t format[kMaxLayers] = {};
    uint8_t transfer[kMaxLayers] = {};
    Geometry geom[kMaxLayers] = {};
    UbwcInfo ubwc[kMaxLayers] = {};
    VideoInfo video[kMaxLayers] = {};
    uint32_t background = 0;

    static FetchLayout fromLayers(const LayerDesc *layers, uint32_t count, uint32_t backgroundArgb = 0U)
    {
        FetchLayout fl{};
        fl.background = backgroundArgb;
        const uint32_t n = count < kMaxLayers ? count : kMaxLayers;
        for (uint32_t i = 0; i < n; ++i) {
            fl.active[i] = layers[i].active;
            if (!layers[i].active) continue;
            fl.stride[i] = layers[i].stride;
            fl.format[i] = layers[i].format;
            fl.transfer[i] = layers[i].transfer;
            fl.geom[i] = layers[i].geom;
            fl.ubwc[i] = layers[i].ubwc;
            fl.video[i] = layers[i].video;
        }
        return fl;
    }

    bool matches(const FetchLayout &o) const
    {
        if (background != o.background) return false;
        for (unsigned i = 0; i < kMaxLayers; ++i) {
            if (active[i] != o.active[i]) return false;
            if (!active[i]) continue;
            if (stride[i] != o.stride[i] || !(geom[i] == o.geom[i]) ||
                format[i] != o.format[i] || transfer[i] != o.transfer[i])
                return false;
            const auto &u = ubwc[i], &v = o.ubwc[i];
            if (u.active != v.active ||
                (u.active && (u.pixelOffset != v.pixelOffset || u.pixelPitch != v.pixelPitch ||
                              u.flagPitch != v.flagPitch || u.totalBytes != v.totalBytes)))
                return false;
            const auto &a = video[i], &b = o.video[i];
            if (a.enabled() != b.enabled() ||
                (a.enabled() && (a.yBase != b.yBase || a.uvBase != b.uvBase ||
                                 a.yPitch != b.yPitch || a.uvPitch != b.uvPitch ||
                                 a.matrix != b.matrix || a.tenBit != b.tenBit ||
                                 a.fullRange != b.fullRange || a.transfer != b.transfer)))
                return false;
        }
        return true;
    }
};

// GPU recovery-epoch drain guard: waits for the completed prefix across all rings through
// the first post-recovery snapshot before resuming per-surface fast-path fence checks.
struct RecoveryDrain {
    uint32_t epoch = 0;
    uint32_t through = 0;
    bool pending = false;

    bool ready(uint32_t currentEpoch, uint32_t issued, uint32_t retired)
    {
        if (currentEpoch != epoch) {
            epoch = currentEpoch;
            through = issued;
            pending = true;
        }
        if (pending && int32_t(retired - through) >= 0) pending = false;
        return !pending;
    }
};

// 8-entry serial cache for verified SMMU PTE audit proofs (invalidated on any new GPU import).
struct ProofCache {
    uint64_t serials[8] = {};
    unsigned next = 0;

    void invalidate() { for (auto &s : serials) s = 0; }
    bool contains(uint64_t id) const
    {
        if (!id) return false;
        for (auto s : serials) if (s == id) return true;
        return false;
    }
    void remember(uint64_t id)
    {
        if (id) serials[next++ % 8] = id;
    }
};

enum class PageProof : uint32_t {
    Disjoint = 0,
    Mixed = 1,
    DifferentExtent = 2,
    NoProof = 3,
    Cached = 4,
};

// Audit every 4 KiB ARM SMMUv2 L3 leaf PTE for a scanout surface, including interior pages.
template <class Lookup>
inline PageProof checkSurfacePages(const SurfaceKey &s, const uint64_t *ptes, Lookup lookup)
{
    if (!ptes || !s.pages || s.pages > kMaxSlotPages || !s.first || !s.middle || !s.last)
        return PageProof::NoProof;
    constexpr uint64_t kAddrMask = (1ULL << 36) - 4096ULL;
    auto read = [&] (unsigned i) { return __atomic_load_n(ptes + i, __ATOMIC_ACQUIRE); };
    if ((read(0) & kAddrMask) != s.first ||
        (read(s.pages / 2) & kAddrMask) != s.middle ||
        (read(s.pages - 1) & kAddrMask) != s.last ||
        (s.pages < kMaxSlotPages && (read(s.pages) & 1ULL)))
        return PageProof::NoProof;
    bool different = false;
    for (unsigned i = 0; i < s.pages; ++i) {
        const uint64_t leaf = read(i), pa = leaf & kAddrMask;
        if (!pa || (leaf & 3ULL) != 3ULL) return PageProof::NoProof;
        const auto proof = lookup(pa >> 12);
        if (proof == PageProof::Mixed || proof == PageProof::NoProof) return proof;
        different |= (proof == PageProof::DifferentExtent);
    }
    return different ? PageProof::DifferentExtent : PageProof::Disjoint;
}

// Open-addressed PFN hash table (load <= 0.5 at 16384 4 KiB pages = 64 MiB) for partial-import overlap checks.
struct PageIndex {
    static constexpr unsigned kMask = 32768U - 1U;
    uint32_t page[kMask + 1U] = {};
    uint64_t serial = 0;

    static unsigned bucket(uint32_t pfn) { return (pfn * 2654435761U) >> 17; }

    bool build(const SurfaceKey &s, const uint64_t *leaves)
    {
        if (!s.mappingSerial || !leaves || !s.pages || s.pages > kMaxSlotPages) return false;
        if (serial == s.mappingSerial) return true;
        serial = 0;
        for (auto &p : page) p = 0;
        for (unsigned i = 0; i < s.pages; ++i) {
            const uint64_t leaf = __atomic_load_n(leaves + i, __ATOMIC_ACQUIRE);
            const uint32_t pfn = uint32_t(leaf >> 12) & 0xffffffU;
            if (!pfn || (leaf & 3ULL) != 3ULL) return false;
            unsigned at = bucket(pfn);
            while (page[at] && page[at] != pfn) at = (at + 1U) & kMask;
            page[at] = pfn;
        }
        serial = s.mappingSerial;
        return true;
    }

    template <class Span>
    bool overlaps(const Span *spans, unsigned count, uint64_t offset, uint64_t bytes) const
    {
        if (!spans || !count || !bytes || offset > UINT64_MAX - bytes) return true;
        const uint64_t end = offset + bytes;
        for (unsigned i = 0; i < count && offset < end; ++i) {
            const auto &sp = spans[i];
            if (sp.offset > offset || !sp.physical || sp.physical >= (1ULL << 36) ||
                sp.bytes > (1ULL << 36) - sp.physical)
                return true;
            const uint64_t skip = offset - sp.offset;
            if (skip >= sp.bytes) continue;
            const uint64_t left = sp.bytes - skip;
            const uint64_t n = left < end - offset ? left : end - offset;
            const uint64_t first = sp.physical + skip;
            const uint32_t last = uint32_t((first + n - 1ULL) >> 12);
            for (uint32_t pfn = uint32_t(first >> 12); pfn <= last; ++pfn) {
                for (unsigned at = bucket(pfn); page[at]; at = (at + 1U) & kMask)
                    if (page[at] == pfn) return true;
            }
            offset += n;
        }
        return offset != end;
    }
};

} // namespace native_dpu

struct NativeDpuBackendOps {
    uint32_t abiVersion;
    uint32_t structSize;
    uint64_t capabilities; // bitmask of native_dpu::CapBits
    const char *name;
    void *context;

    // A successful start reserves the hardware until stop or retirement.
    // A null stop means the provider needs no teardown callback.
    bool (*start)(void *ctx, uint32_t width, uint32_t height, uint32_t hz);
    void (*stop)(void *ctx);

    // Multi-layer composition, SmartDMA / QSEED4 / YUV / 10-bit / FP16 / UBWC, and same-layout fast flip
    bool (*canScanout)(void *ctx, const native_dpu::LayerDesc *layers, uint32_t layerCount);
    bool (*present)(void *ctx, const native_dpu::LayerDesc *layers, uint32_t layerCount,
                    bool fastFlip, uint64_t *outLatchHint);
    bool (*blank)(void *ctx, bool blankOn);
    bool (*pollLatched)(void *ctx, uint64_t *outConfirmAbs);

    // Copy-only displays query without starting the DPU. A provider with
    // no start callback can supply producer fences in either display mode.
    // A CPU source may have no IOVA and may exceed the direct slot size.
    bool (*querySurfaceFences)(void *ctx, const native_dpu::SurfaceKey *keys, uint32_t count,
                               uint32_t *issued, uint32_t *retired, uint32_t *status);
    bool (*scanoutBusy)(void *ctx, uint64_t surfaceKey);
    void (*scanoutReleased)(void *ctx);
    uint32_t (*activeScanoutKeys)(void *ctx, native_dpu::SurfaceKey *outKeys, uint32_t maxKeys);

    // Dynamic refresh-rate and VFP-scheduled DCS hooks
    bool (*setRefreshRate)(void *ctx, uint32_t hz);
    uint32_t (*getRefreshRate)(void *ctx);
    bool (*scheduleVfpDcs)(void *ctx, const uint8_t *packet, uint32_t length, uint32_t flags);

    // ABI v2 optional tail fields (zero-initialized by v1 positional aggregate initializers).
    // Preserves exact v1 offsets for all fields above so v1 backends (e.g. ShengDpu9Backend)
    // remain 100% source- and ABI-compatible.
    bool (*presentWithBackground)(void *ctx, const native_dpu::LayerDesc *layers, uint32_t layerCount,
                                  uint32_t backgroundArgb, bool fastFlip, uint64_t *outLatchHint) = nullptr;
    uint32_t (*frameCounter)(void *ctx) = nullptr;
    void (*reserveScanout)(void *ctx, const native_dpu::SurfaceKey *keys, uint32_t count) = nullptr;
    uint32_t internalSlotMask = 0U; // 0 -> default (0x000fU 1-layer; 0x0f0fU multi-layer DP-safe; masked to 0x0fffU)
    uint32_t defaultMaxLayers = 0U; // optional cap when kCapDefaultMultiLayer is set (0 -> kMaxLayers)
};

inline bool nativeDpuBackendOpsValid(const NativeDpuBackendOps *ops)
{
    if (ops == nullptr) return false;
    const size_t v1Size = offsetof(NativeDpuBackendOps, presentWithBackground);
    if (ops->abiVersion == native_dpu::kBackendAbiVersion) {
        return ops->structSize == v1Size || ops->structSize == sizeof(NativeDpuBackendOps);
    }
    if (ops->abiVersion == native_dpu::kBackendAbiVersionV2) {
        return ops->structSize == sizeof(NativeDpuBackendOps);
    }
    return false;
}

inline bool nativeDpuBackendHasV2(const NativeDpuBackendOps *ops)
{
    return ops != nullptr &&
           ops->abiVersion >= native_dpu::kBackendAbiVersionV2 &&
           ops->structSize >= sizeof(NativeDpuBackendOps);
}

inline uint32_t nativeDpuBackendDefaultLayers(const NativeDpuBackendOps *ops)
{
    if (!ops || !(ops->capabilities & native_dpu::kCapMultiLayer) ||
        !(ops->capabilities & native_dpu::kCapDefaultMultiLayer)) {
        return 1U;
    }
    if (nativeDpuBackendHasV2(ops) && ops->defaultMaxLayers >= 2U &&
        ops->defaultMaxLayers <= native_dpu::kMaxLayers) {
        return ops->defaultMaxLayers;
    }
    return native_dpu::kMaxLayers;
}

inline uint32_t nativeDpuBackendSlotMask(const NativeDpuBackendOps *ops, bool multiLayer)
{
    if (!multiLayer) return native_dpu::kDefaultSlotMask1Layer;
    if (nativeDpuBackendHasV2(ops) && ops->internalSlotMask != 0U) {
        const uint32_t masked = ops->internalSlotMask & native_dpu::kMaxAllowedSlotMask;
        return masked ? masked : native_dpu::kDefaultSlotMask1Layer;
    }
    return native_dpu::kDefaultSlotMaskMultiDpSafe;
}

extern "C" {
// Registry mutations run in sleepable context, never inside a backend callback.
// Keep the table and context alive and immutable in identity until unregister
// or replacement returns. Both operations drain the displaced generation.
// Retiring while MMIO is gated acknowledges that the provider takes over any
// outstanding hardware cleanup. No callback will be made after retirement.
int native_dpu_register_backend(const NativeDpuBackendOps *ops) __attribute__((weak_import));
void native_dpu_unregister_backend(const NativeDpuBackendOps *ops) __attribute__((weak_import));
// Non-owning identity for comparison only. Use the guarded shims for dispatch.
const NativeDpuBackendOps *native_dpu_active_backend(void) __attribute__((weak_import));
// Safe to call from a sleepable wake path after the last display is gone.
// Returns false while a stop is gated, claimed, or still being retired.
bool native_dpu_drain_pending_stops(void) __attribute__((weak_import));
bool native_dpu_scanout_busy(uint64_t surfaceKey) __attribute__((weak_import));
void native_dpu_scanout_released(void) __attribute__((weak_import));
}
