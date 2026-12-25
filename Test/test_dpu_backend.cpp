// SPDX-License-Identifier: BSD-2-Clause-Patent
// Host unit tests for NativeDpuBackend.h: FetchLayout fast-flip matching, YUV NV12/P010
// plane validation, RecoveryDrain, ProofCache, PageIndex overlap, per-page SMMU leaf audit,
// and NativeDpuBackendOps ABI validation.
#include "../NativeDpuBackend.h"
#include <cassert>
#include <cstdio>
#include <vector>

namespace {

using namespace native_dpu;

void testFetchLayout()
{
    LayerDesc a[2]{};
    a[0].active = true;
    a[0].format = kFmtBgra8;
    a[0].stride = 12000;
    a[0].iova = 0x10000000U;
    a[0].geom = {0, 0, 3000, 2120, 0, 0, 3000, 2120};
    a[1].active = true;
    a[1].format = kFmtL10r;
    a[1].stride = 4096;
    a[1].iova = 0x14000000U;
    a[1].geom = {0, 0, 64, 64, 100, 200, 64, 64};

    LayerDesc b[2] = {a[0], a[1]};
    b[0].iova = 0x18000000U; // address change alone still matches same-layout fast flip!
    b[1].iova = 0x1c000000U;
    const auto fla = FetchLayout::fromLayers(a, 2);
    const auto flb = FetchLayout::fromLayers(b, 2);
    assert(fla.matches(flb));

    // Geometry, format, UBWC pitch, background, or video matrix change breaks fast-flip match.
    b[1].geom.dx = 104;
    assert(!fla.matches(FetchLayout::fromLayers(b, 2)));
    b[1].geom.dx = 100;
    b[1].format = kFmtRgba16f;
    assert(!fla.matches(FetchLayout::fromLayers(b, 2)));
    b[1].format = kFmtL10r;
    b[0].ubwc = {true, 0x1000, 12288, 256, 0x2000000};
    assert(!fla.matches(FetchLayout::fromLayers(b, 2)));
    // UBWC same-layout fast-flip match vs pixelOffset / totalBytes / pitch mismatch (rotation/resize re-layout).
    LayerDesc u0[2] = {b[0], b[1]};
    LayerDesc u1[2] = {b[0], b[1]};
    u1[0].iova = 0x20000000U; // address ping-pong alone matches
    assert(FetchLayout::fromLayers(u0, 2).matches(FetchLayout::fromLayers(u1, 2)));
    u1[0].ubwc.pixelOffset = 0x2000; // different metadata plane offset MUST break fast-flip match!
    assert(!FetchLayout::fromLayers(u0, 2).matches(FetchLayout::fromLayers(u1, 2)));
    u1[0].ubwc.pixelOffset = 0x1000;
    u1[0].ubwc.totalBytes = 0x2100000; // different total UBWC allocation size MUST break fast-flip match!
    assert(!FetchLayout::fromLayers(u0, 2).matches(FetchLayout::fromLayers(u1, 2)));
    u1[0].ubwc.totalBytes = 0x2000000;
    u1[0].ubwc.flagPitch = 320;
    assert(!FetchLayout::fromLayers(u0, 2).matches(FetchLayout::fromLayers(u1, 2)));
    b[0].ubwc = {};
    assert(!fla.matches(FetchLayout::fromLayers(b, 2, 0xff112233U)));
    assert(FetchLayout::fromLayers(a, 2, 0xff112233U).matches(FetchLayout::fromLayers(b, 2, 0xff112233U)));

    // YUV plane offsets (yBase / uvBase) must also match for fast-flip reuse.
    LayerDesc v0[1]{};
    v0[0].active = true;
    v0[0].format = kFmtNv12Video;
    v0[0].stride = 1920;
    v0[0].iova = 0x10000000U;
    v0[0].geom = {0, 0, 1920, 1080, 0, 0, 1920, 1080};
    v0[0].video = {0, 2073600, 1920, 1920, 3110400, 709, false, false, 0};
    LayerDesc v1[1] = {v0[0]};
    v1[0].iova = 0x14000000U;
    assert(FetchLayout::fromLayers(v0, 1).matches(FetchLayout::fromLayers(v1, 1)));
    v1[0].video.bytes += 64;
    assert(!FetchLayout::fromLayers(v0, 1).matches(FetchLayout::fromLayers(v1, 1)));
    v1[0].video.bytes = v0[0].video.bytes;
    v1[0].video.uvBase = 2077696;
    assert(!FetchLayout::fromLayers(v0, 1).matches(FetchLayout::fromLayers(v1, 1)));
    v1[0].video.uvBase = 2073600;
    v1[0].video.yBase = 4096;
    assert(!FetchLayout::fromLayers(v0, 1).matches(FetchLayout::fromLayers(v1, 1)));

    // Layer-count transitions (3 -> 2 -> 3 layers during rotation keyboard hide/show) MUST break fast-flip match.
    LayerDesc rot3[3] = {a[0], a[1], a[1]};
    rot3[2].geom = {0, 0, 1206, 120, 0, 0, 1206, 120};
    LayerDesc rot2[3] = {rot3[0], {}, rot3[2]};
    assert(!FetchLayout::fromLayers(rot3, 3).matches(FetchLayout::fromLayers(rot2, 3)));
    assert(!FetchLayout::fromLayers(rot2, 3).matches(FetchLayout::fromLayers(rot3, 3)));
}

void testVideoValidation()
{
    assert(isVideoFormat(kFmtNv12Video));
    assert(isVideoFormat(kFmtNv12Full));
    assert(isVideoFormat(kFmtP010Video));
    assert(isVideoFormat(kFmtP010Full));
    assert(!isVideoFormat(kFmtBgra8));

    Geometry g{0, 0, 1920, 1080, 0, 0, 1920, 1080};
    VideoPlane nv12[2] = {
        {0, 1920, 1920, 1080, 1, 1920ULL * 1080ULL},
        {2073600ULL, 1920, 960, 540, 2, 1920ULL * 540ULL},
    };
    // 2073600 % 64 == 0; total = 3110400 bytes.
    VideoInfo info{};
    assert(validateVideo(kFmtNv12Video, g, nv12, 4000000ULL, 709U, info));
    assert(info.enabled() && !info.tenBit && !info.fullRange && info.matrix == 709U);

    // P010 10-bit full range (BT.2020)
    VideoPlane p010[2] = {
        {0, 3840, 1920, 1080, 2, 3840ULL * 1080ULL},
        {4147200ULL, 3840, 960, 540, 4, 3840ULL * 540ULL},
    };
    assert(validateVideo(kFmtP010Full, g, p010, 8000000ULL, 2020U, info));
    assert(info.enabled() && info.tenBit && info.fullRange && info.matrix == 2020U);

    // A complete final pitch is required even when its visible samples fit.
    const Geometry padded{0, 0, 64, 4, 0, 0, 64, 4};
    for (uint64_t bpp : {1ULL, 2ULL}) {
        const auto format = bpp == 1 ? kFmtNv12Video : kFmtP010Video;
        VideoPlane planes[2] = {
            {0, 128 * bpp, 64, 4, bpp, 512 * bpp},
            {512 * bpp, 128 * bpp, 32, 2, 2 * bpp, 192 * bpp},
        };
        assert(!validateVideo(format, padded, planes, 704 * bpp, 709, info));
        assert(!validateVideo(format, padded, planes, 768 * bpp, 709, info));
        planes[1].size = 256 * bpp;
        assert(!validateVideo(format, padded, planes, 704 * bpp, 709, info));
        assert(validateVideo(format, padded, planes, 768 * bpp, 709, info));
        assert(info.bytes == 768 * bpp);
        planes[0].size = 448 * bpp;
        assert(!validateVideo(format, padded, planes, 768 * bpp, 709, info));
    }

    // Odd coordinates or bad matrix refused.
    Geometry odd = g; odd.sx = 1;
    assert(!validateVideo(kFmtNv12Video, odd, nv12, 4000000ULL, 709U, info));
    assert(!validateVideo(kFmtNv12Video, g, nv12, 4000000ULL, 123U, info));
}

void testRecoveryDrainAndProofCache()
{
    RecoveryDrain drain{};
    assert(drain.ready(0, 10, 5)); // initial epoch 0, no recovery pending
    assert(!drain.ready(1, 20, 15)); // epoch changed -> must drain through 20
    assert(!drain.ready(1, 25, 19)); // still below 20
    assert(drain.ready(1, 25, 20));  // drained!
    assert(drain.ready(1, 30, 21));  // stays ready in same epoch

    ProofCache cache{};
    assert(!cache.contains(0));
    cache.remember(0);
    assert(!cache.contains(0));
    cache.remember(42);
    assert(cache.contains(42));
    cache.invalidate();
    assert(!cache.contains(42));
}

void testSmmuLeafAuditAndPageIndex()
{
    constexpr unsigned kPages = 16;
    std::vector<uint64_t> ptes(kPages + 1, 0);
    for (unsigned i = 0; i < kPages; ++i) {
        ptes[i] = (0x880000000ULL + uint64_t(i) * 4096ULL) | 3ULL;
    }
    SurfaceKey key{};
    key.first = 0x880000000ULL;
    key.middle = 0x880000000ULL + uint64_t(kPages / 2) * 4096ULL;
    key.last = 0x880000000ULL + uint64_t(kPages - 1) * 4096ULL;
    key.iova = 0x10000000U;
    key.pages = kPages;
    key.mappingSerial = 7;

    assert(checkSurfacePages(key, ptes.data(), [](uint64_t) { return PageProof::Disjoint; }) == PageProof::Disjoint);
    // Mixed interior page is detected even when first/middle/last are clean.
    const uint64_t badPfn = (0x880000000ULL + 3ULL * 4096ULL) >> 12;
    assert(checkSurfacePages(key, ptes.data(), [&](uint64_t pfn) {
        return pfn == badPfn ? PageProof::Mixed : PageProof::Disjoint;
    }) == PageProof::Mixed);
    // Trailing valid PTE past s.pages -> NoProof.
    ptes[kPages] = 0x890000000ULL | 3ULL;
    assert(checkSurfacePages(key, ptes.data(), [](uint64_t) { return PageProof::Disjoint; }) == PageProof::NoProof);
    ptes[kPages] = 0;

    // PageIndex overlap checks.
    static PageIndex index{};
    assert(index.build(key, ptes.data()));
    struct Span { uint64_t offset, physical, bytes; };
    const Span disjointSpan = {0, 0x900000000ULL, 16384};
    const Span overlappingSpan = {0, 0x880000000ULL + 5ULL * 4096ULL, 4096};
    assert(!index.overlaps(&disjointSpan, 1, 0, 16384));
    assert(index.overlaps(&overlappingSpan, 1, 0, 4096));
}

void testBackendOpsValidation()
{
    NativeDpuBackendOps ops{};
    assert(!nativeDpuBackendOpsValid(nullptr));
    assert(!nativeDpuBackendOpsValid(&ops));

    // ABI v1 backward compatibility (e.g. UniXNU-sheng ShengDpu9Backend.cpp):
    // both v1 prefix size and full sizeof(NativeDpuBackendOps) are accepted;
    // without kCapDefaultMultiLayer, default layers MUST stay 1 and 1-layer slot mask is 0x000fU.
    const size_t v1Size = offsetof(NativeDpuBackendOps, presentWithBackground);
    NativeDpuBackendOps v1Positional = {
        kBackendAbiVersion,
        static_cast<uint32_t>(v1Size),
        kCapMultiLayer | kCapSmartDma | kCapQseed4 | kCapYuvNv12P010 |
            kCap10BitL10r | kCapFp16Rgha | kCapUbwcDirect | kCapFastFlip |
            kCapSmmuLeafAudit | kCapDynamicRefresh | kCapVfpDcs,
        "sheng-dpu9-v1",
        nullptr,
        nullptr, nullptr, nullptr, nullptr, nullptr, nullptr,
        nullptr, nullptr, nullptr, nullptr, nullptr, nullptr, nullptr,
    };
    assert(nativeDpuBackendOpsValid(&v1Positional));
    assert(!nativeDpuBackendHasV2(&v1Positional));
    assert(v1Positional.presentWithBackground == nullptr);
    assert(v1Positional.frameCounter == nullptr);
    assert(v1Positional.reserveScanout == nullptr);
    assert(v1Positional.internalSlotMask == 0U);
    assert(v1Positional.defaultMaxLayers == 0U);
    assert(nativeDpuBackendDefaultLayers(&v1Positional) == 1U);
    assert(nativeDpuBackendSlotMask(&v1Positional, false) == kDefaultSlotMask1Layer);
    assert(nativeDpuBackendSlotMask(&v1Positional, true) == kDefaultSlotMaskMultiDpSafe);
    assert((nativeDpuBackendSlotMask(&v1Positional, true) & 0x10f0U) == 0U); // DP 4..7 & WB 12 never touched!

    v1Positional.structSize = sizeof(NativeDpuBackendOps);
    assert(nativeDpuBackendOpsValid(&v1Positional));
    assert(!nativeDpuBackendHasV2(&v1Positional));
    assert(nativeDpuBackendDefaultLayers(&v1Positional) == 1U);

    // ABI v2 backend with kCapDefaultMultiLayer (e.g. QcomDsiDcsDisplay fuxi):
    // defaults to 4 layers without boot-args, advertises 0x0fffU (slots 0..11), masks out slot 12+ WB!
    NativeDpuBackendOps v2{};
    v2.abiVersion = kBackendAbiVersionV2;
    v2.structSize = sizeof(NativeDpuBackendOps);
    v2.capabilities = kCapMultiLayer | kCapDefaultMultiLayer | kCapUbwcCompanion | kCapFastFlip;
    v2.name = "fuxi-dpu9-v2";
    v2.internalSlotMask = 0xffffU; // intentionally includes bit 12+ to verify WB slot masking!
    v2.defaultMaxLayers = 4U;
    assert(nativeDpuBackendOpsValid(&v2));
    assert(nativeDpuBackendHasV2(&v2));
    assert(nativeDpuBackendDefaultLayers(&v2) == 4U);
    assert(nativeDpuBackendSlotMask(&v2, false) == 0x000fU);
    assert(nativeDpuBackendSlotMask(&v2, true) == 0x0fffU); // bit 12+ stripped!

    // Custom defaultMaxLayers cap respected (e.g. 2 layers).
    v2.defaultMaxLayers = 2U;
    assert(nativeDpuBackendDefaultLayers(&v2) == 2U);
    v2.defaultMaxLayers = 0U;
    assert(nativeDpuBackendDefaultLayers(&v2) == kMaxLayers);

    // v2 with v1Size rejected (must match full v2 structSize).
    v2.structSize = static_cast<uint32_t>(v1Size);
    assert(!nativeDpuBackendOpsValid(&v2));

    // SurfaceKey carries anchorPa for UBWC companion tracking.
    SurfaceKey sk{};
    sk.first = 0x880000000ULL;
    sk.anchorPa = 0x890000000ULL;
    assert(sk.anchorPa == 0x890000000ULL);

    ops.abiVersion = 99;
    ops.structSize = sizeof(NativeDpuBackendOps);
    assert(!nativeDpuBackendOpsValid(&ops));
}

} // namespace

int main()
{
    testFetchLayout();
    testVideoValidation();
    testRecoveryDrainAndProofCache();
    testSmmuLeafAuditAndPageIndex();
    testBackendOpsValidation();
    std::puts("PASS test_dpu_backend: FetchLayout, NV12/P010 validateVideo, RecoveryDrain, ProofCache, SMMU leaf audit, PageIndex, NativeDpuBackendOps");
    return 0;
}
