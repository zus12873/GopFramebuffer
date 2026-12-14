// SPDX-License-Identifier: BSD-2-Clause-Patent
// ASan+UBSan host tests of NativeDpuLayers.h: finding the firmware's two scanout pipes in CTL0, splitting an unscaled top layer across
// the two mixers, and the DMA pipe, mixer, CTL and flush writes that stage it above the base layer.
#include "../NativeDpuLayers.h"
#include "../NativeLegacyRequest.h"
#include <cstdio>
#include <cstdlib>
#include <cstring>

namespace {
unsigned checks;
#define CHECK(x) do {if (!(x)) {std::fprintf(stderr, "FAIL: %s:%d: %s\n", __FILE__, __LINE__, #x); std::exit(1);} ++checks;} while (0)

const NativeDpuWrite *find(const NativeDpuWrite *w, unsigned n, uint32_t offset) {
    const NativeDpuWrite *hit = nullptr;
    for (unsigned i = 0; i < n; ++i) if (w[i].offset == offset) hit = &w[i];
    return hit;
}

// Separate-mixer layout: VIG0 alone in LM0 and VIG1 alone in LM1, both at stage field 2 (DPU_STAGE_0), border out on, vig1_out_x=0.
NativeDpuSetup shengSetup() {
    uint32_t layer[6] = {(1u << 24) | 2u, (1u << 24) | (2u << 3), 0, 0, 0, 0}, ext[6] = {};
    NativeDpuSetup s{};
    CHECK(native_dpu_discover(layer, ext, 0x00030000u, 0u, 3048, 2032, &s) == 0);
    s.format = 0x000236ffu;
    s.unpack = 0x03020001u;
    s.opmode = 0;
    return s;
}

// Source-split mixer pair layout (SM8550 DPU_MIXER_SOURCESPLIT): LM0 and LM1 both stage VIG0 and VIG1 together, vig1_out_x=1524.
NativeDpuSetup shengSourceSplitSetup() {
    const uint32_t l01 = (1u << 24) | 2u | (2u << 3);
    uint32_t layer[6] = {l01, l01, 0, 0, 0, 0}, ext[6] = {};
    NativeDpuSetup s{};
    CHECK(native_dpu_discover(layer, ext, 0x00030000u, 1524u, 3048, 2032, &s) == 0);
    s.format = 0x000236ffu;
    s.unpack = 0x03020001u;
    s.opmode = 0;
    return s;
}

void discover_firmware_pipes() {
    NativeDpuSetup s = shengSetup();
    CHECK(s.lm[0] == 0 && s.lm[1] == 1);
    CHECK(s.stage[0] == 2 && s.stage[1] == 2);
    CHECK(s.half == 1524 && !s.sourceSplit && !s.pairCoords);
    CHECK(s.fetchActive == 0x00030000u);
    // Single mixer holding both VIG0 and VIG1 without a paired mixer is rejected
    uint32_t same[6] = {(1u << 24) | 2u | (2u << 3), 0, 0, 0, 0, 0}, ext[6] = {};
    CHECK(native_dpu_discover(same, ext, 0x00030000u, 1524u, 3048, 2032, &s) == NATIVE_DPU_NO_SPLIT);
    // Source-split mixer pair (LM0 and LM1 both holding VIG0 and VIG1) is accepted with shared pair X coordinates
    NativeDpuSetup sp = shengSourceSplitSetup();
    CHECK(sp.lm[0] == 0 && sp.lm[1] == 1 && sp.sourceSplit == 1 && sp.pairCoords == 1);
    CHECK(sp.stage[0] == 2 && sp.stage[1] == 2);
    // Unexpected vig1_out_x is rejected
    const uint32_t l01 = (1u << 24) | 2u | (2u << 3);
    uint32_t pair[6] = {l01, l01, 0, 0, 0, 0};
    CHECK(native_dpu_discover(pair, ext, 0x00030000u, 999u, 3048, 2032, &s) == NATIVE_DPU_NO_SPLIT);
    // a DMA pipe the firmware already uses is not free
    uint32_t busy[6] = {(1u << 24) | 2u | (3u << 18), (1u << 24) | (2u << 3), 0, 0, 0, 0};
    CHECK(native_dpu_discover(busy, ext, 0x00030000u, 0u, 3048, 2032, &s) == NATIVE_DPU_DMA_BUSY);
    uint32_t fine[6] = {(1u << 24) | 2u, (1u << 24) | (2u << 3), 0, 0, 0, 0};
    CHECK(native_dpu_discover(fine, ext, 0x00030001u, 0u, 3048, 2032, &s) == NATIVE_DPU_DMA_BUSY);   // DMA0 fetching
    uint32_t none[6] = {1u << 24, 1u << 24, 0, 0, 0, 0};
    CHECK(native_dpu_discover(none, ext, 0, 0u, 3048, 2032, &s) == NATIVE_DPU_NO_BASE);
    // the right half's mixer may be LM_5, whose CTL_LAYER is at 0x24
    uint32_t lm5[6] = {(1u << 24) | 2u, 0, 0, 0, 0, (1u << 24) | (2u << 3)};
    CHECK(native_dpu_discover(lm5, ext, 0x00030000u, 0u, 3048, 2032, &s) == 0 && s.lm[1] == 5);
    CHECK(native_dpu_ctl_layer_offset(5) == 0x24u && native_dpu_ctl_layer_offset(2) == 0x08u);
    CHECK(native_dpu_lm_flush_bit(5) == (1u << 20) && native_dpu_lm_flush_bit(1) == (1u << 7));
}

void full_screen_top_rejected_when_scaled() {
    const NativeDpuSetup s = shengSetup();
    NativeDpuTopPlan p{};
    const NativeDpuRect src{0, 0, 100, 100}, dst{10, 10, 200, 200};
    CHECK(native_dpu_top_plan(&s, &src, &dst, &p) == NATIVE_DPU_SCALED);
    const NativeDpuRect big{3000, 2000, 100, 100};
    CHECK(native_dpu_top_plan(&s, &src, &big, &p) == NATIVE_DPU_OUTSIDE);
    const NativeDpuRect empty{0, 0, 0, 10};
    CHECK(native_dpu_top_plan(&s, &empty, &empty, &p) == NATIVE_DPU_EMPTY);
}

// A top layer across x = 1524: the left mixer takes its left part, the right one the rest, source x continuing where the left stopped.
void split_across_mixers() {
    const NativeDpuSetup s = shengSetup();
    NativeDpuTopPlan p{};
    const NativeDpuRect src{5, 7, 400, 300}, dst{1424, 100, 400, 300};
    CHECK(native_dpu_top_plan(&s, &src, &dst, &p) == 0);
    CHECK(p.on[0] && p.on[1]);
    CHECK(p.src[0].x == 5 && p.src[0].w == 100 && p.src[0].y == 7 && p.src[0].h == 300);
    CHECK(p.out[0].x == 1424 && p.out[0].y == 100 && p.out[0].w == 100 && p.out[0].h == 300);
    CHECK(p.src[1].x == 105 && p.src[1].w == 300);
    CHECK(p.out[1].x == 0 && p.out[1].w == 300);   // relative to the right mixer
}

void only_left_mixer() {
    const NativeDpuSetup s = shengSetup();
    NativeDpuTopPlan p{};
    const NativeDpuRect r{0, 0, 64, 64}, d{100, 200, 64, 64};
    CHECK(native_dpu_top_plan(&s, &r, &d, &p) == 0);
    CHECK(p.on[0] && !p.on[1]);
    const NativeDpuRect right{1524, 0, 64, 64};
    CHECK(native_dpu_top_plan(&s, &r, &right, &p) == 0);
    CHECK(!p.on[0] && p.on[1] && p.out[1].x == 0);
}

// DMA0 for the left mixer and DMA1 for the right one, one stage above the base layer, premultiplied over it; the flush names the CTL,
// both mixers and the pipes that changed.
void writes_and_flush_mask_bits() {
    const NativeDpuSetup s = shengSetup();
    NativeDpuTopPlan p{};
    const NativeDpuRect src{0, 0, 400, 300}, dst{1424, 100, 400, 300};
    CHECK(native_dpu_top_plan(&s, &src, &dst, &p) == 0);
    NativeDpuWrite w[96];
    uint32_t flush = 0;
    const unsigned n = native_dpu_top_writes(&s, &p, 0x12340000u, 1600, w, 96, &flush);
    CHECK(n > 0);
    CHECK(find(w, n, 0x24000 + 0x00)->value == ((300u << 16) | 100u));
    CHECK(find(w, n, 0x24000 + 0x08)->value == 0u);
    CHECK(find(w, n, 0x24000 + 0x0c)->value == ((300u << 16) | 100u));
    CHECK(find(w, n, 0x24000 + 0x10)->value == ((100u << 16) | 1424u));
    CHECK(find(w, n, 0x24000 + 0x14)->value == 0x12340000u);
    CHECK(find(w, n, 0x24000 + 0x24)->value == 1600u);
    CHECK(find(w, n, 0x24000 + 0x30)->value == (0x000236ffu | (1u << 8) | (3u << 6)));   // alpha fetched (SRCC3_EN, 8-bit A)
    CHECK(find(w, n, 0x24000 + 0x34)->value == 0x03020001u);
    CHECK(find(w, n, 0x24000 + 0x38)->value == (1u << 31));                           // MDSS_MDP_OP_PE_OVERRIDE
    CHECK(find(w, n, 0x24000 + 0x108)->value == ((300u << 16) | 100u));
    CHECK(find(w, n, 0x26000 + 0x08)->value == 100u);                                  // source x 100 on the right
    CHECK(find(w, n, 0x26000 + 0x10)->value == (100u << 16));
    // CTL0: DMA0 at stage 3 in LM0 (bits 20:18), DMA1 at stage 3 in LM1 (bits 23:21), the VIG fields and border out kept
    CHECK(find(w, n, 0x15000 + 0x00)->value == ((1u << 24) | 2u | (3u << 18)));
    CHECK(find(w, n, 0x15000 + 0x04)->value == ((1u << 24) | (2u << 3) | (3u << 21)));
    CHECK(find(w, n, 0x15000 + 0xfc)->value == (0x00030000u | 3u));
    // LM blend at the stage above the base one: DPU_STAGE_1 is blendstage 1 (0x20 + 0x18)
    CHECK(find(w, n, 0x44000 + 0x38)->value == 0x600u && find(w, n, 0x44000 + 0x3c)->value == 0x00ff0000u);
    CHECK(find(w, n, 0x45000 + 0x38)->value == 0x600u);
    CHECK(flush == ((1u << 17) | (1u << 6) | (1u << 7) | (1u << 11) | (1u << 12)));
    // the CTL writes come after every pipe write: the flush that follows latches a consistent frame
    unsigned lastPipe = 0, firstCtl = n;
    for (unsigned i = 0; i < n; ++i) {
        if (w[i].offset >= 0x24000 && w[i].offset < 0x28000) lastPipe = i;
        if (w[i].offset >= 0x15000 && w[i].offset < 0x16000 && i < firstCtl) firstCtl = i;
    }
    CHECK(lastPipe < firstCtl);
    CHECK(n == NATIVE_DPU_TOP_WRITES_MAX);
    CHECK(native_dpu_top_writes(&s, &p, 0x12340000u, 1600, w, NATIVE_DPU_TOP_WRITES_MAX - 1, &flush) == 0);
}

void clear_restores_base() {
    const NativeDpuSetup s = shengSetup();
    NativeDpuWrite w[16];
    uint32_t flush = 0;
    const unsigned n = native_dpu_top_clear_writes(&s, w, 16, &flush);
    CHECK(find(w, n, 0x15000 + 0x00)->value == ((1u << 24) | 2u));
    CHECK(find(w, n, 0x15000 + 0x04)->value == ((1u << 24) | (2u << 3)));
    CHECK(find(w, n, 0x15000 + 0xfc)->value == 0x00030000u);
    CHECK(flush == ((1u << 17) | (1u << 6) | (1u << 7) | (1u << 11) | (1u << 12)));
}

// Source-split pair (SM8550 DPU_MIXER_SOURCESPLIT): both LM0 and LM1 carry the same CTL_LAYER with active DMA0/DMA1,
// and DMA1's OUT_XY.x uses shared pair coordinates [half, width) rather than [0, half).
void source_split_pair_writes() {
    const NativeDpuSetup s = shengSourceSplitSetup();
    NativeDpuTopPlan p{};
    NativeDpuWrite w[96];
    uint32_t flush = 0;
    // 1. Straddling x = 1524
    const NativeDpuRect src{0, 0, 128, 128}, mid{1480, 180, 128, 128};
    CHECK(native_dpu_top_plan(&s, &src, &mid, &p) == 0);
    CHECK(p.on[0] && p.on[1]);
    CHECK(p.out[0].x == 1480 && p.out[0].w == 44 && p.out[1].x == 1524 && p.out[1].w == 84);
    unsigned n = native_dpu_top_writes(&s, &p, 0x12340000u, 512, w, 96, &flush);
    CHECK(n == NATIVE_DPU_TOP_WRITES_MAX);
    CHECK(find(w, n, 0x24000 + 0x10)->value == ((180u << 16) | 1480u));
    CHECK(find(w, n, 0x26000 + 0x10)->value == ((180u << 16) | 1524u));
    const uint32_t expectBoth = (1u << 24) | 2u | (2u << 3) | (3u << 18) | (3u << 21);
    CHECK(find(w, n, 0x15000 + 0x00)->value == expectBoth);
    CHECK(find(w, n, 0x15000 + 0x04)->value == expectBoth);
    CHECK(find(w, n, 0x15000 + 0xfc)->value == (0x00030000u | 3u));
    // 2. Right half only (DMA1 alone staged identically into LM0 and LM1; DMA0 stays off)
    const NativeDpuRect right{2000, 180, 128, 128};
    CHECK(native_dpu_top_plan(&s, &src, &right, &p) == 0);
    CHECK(!p.on[0] && p.on[1] && p.out[1].x == 2000 && p.out[1].w == 128);
    n = native_dpu_top_writes(&s, &p, 0x12340000u, 512, w, 96, &flush);
    CHECK(n > 0);
    CHECK(find(w, n, 0x26000 + 0x10)->value == ((180u << 16) | 2000u));
    const uint32_t expectRight = (1u << 24) | 2u | (2u << 3) | (3u << 21);
    CHECK(find(w, n, 0x15000 + 0x00)->value == expectRight);
    CHECK(find(w, n, 0x15000 + 0x04)->value == expectRight);
    CHECK(find(w, n, 0x15000 + 0xfc)->value == (0x00030000u | 2u));
    // 3. Clear restores both LMs' original source-split words
    n = native_dpu_top_clear_writes(&s, w, 16, &flush);
    CHECK(n == 3);
    CHECK(find(w, n, 0x15000 + 0x00)->value == ((1u << 24) | 2u | (2u << 3)));
    CHECK(find(w, n, 0x15000 + 0x04)->value == ((1u << 24) | 2u | (2u << 3)));
}

// IOMFB's masks: bit n layer n, bit 31 the background; updated without disabled means a surface was set.
void two_layer_masks() {
    CHECK(native_legacy_two_layer_state(3, 0, 0));
    CHECK(native_legacy_two_layer_state(0x80000003u, 0x80000000u, 0xff000000u));
    CHECK(!native_legacy_two_layer_state(1, 0, 0));              // one layer
    CHECK(!native_legacy_two_layer_state(3, 2, 0));              // layer 1 disabled
    CHECK(!native_legacy_two_layer_state(7, 0, 0));              // three layers
    CHECK(native_legacy_two_layer_state(0xbu, 0x8u, 0));         // layer 3 disabled is fine
    CHECK(!native_legacy_two_layer_state(3, 0, 0x00ff0000u));    // a colored background needs composition
    CHECK(!native_legacy_two_layer_state(0x13u, 0, 0));          // unknown bits
    CHECK(native_legacy_layer1_untouched(1, 0) && !native_legacy_layer1_untouched(3, 0) && !native_legacy_layer1_untouched(3, 2));
    CHECK(native_legacy_single_layer_state(3, 2, 0));            // layer 1 taken off: a single layer again
    // Layer-1-only update (cursor move while layer 0 stays untouched)
    CHECK(native_legacy_layer1_only_state(2, 0, 0));
    CHECK(native_legacy_layer1_only_state(0x80000002u, 0x80000000u, 0xff000000u));
    CHECK(native_legacy_layer1_only_state(0xau, 0x8u, 0));       // layer 3 disabled is fine
    CHECK(!native_legacy_layer1_only_state(3, 0, 0));            // both layers (use two_layer_state)
    CHECK(!native_legacy_layer1_only_state(3, 1, 0));            // layer 0 disabled!
    CHECK(!native_legacy_layer1_only_state(1, 0, 0));            // layer 0 only
    CHECK(!native_legacy_layer1_only_state(2, 2, 0));            // layer 1 disabled
    CHECK(!native_legacy_layer1_only_state(6, 0, 0));            // layer 2 also enabled
    CHECK(!native_legacy_layer1_only_state(2, 0, 0x00ff0000u));  // non-black background
    // Layer-1-only disable and background-only black updates leave layer 0 intact: NEVER a full-screen blank!
    CHECK(!native_legacy_blank_state(2, 2, 0));
    CHECK(!native_legacy_blank_state(6, 6, 0));
    CHECK(!native_legacy_blank_state(0x80000002u, 0x80000002u, 0xff000000u));
    CHECK(!native_legacy_blank_state(0x80000000u, 0x80000000u, 0xff000000u));
    CHECK(native_legacy_background_only_state(0x80000000u, 0x80000000u, 0xff000000u));
    CHECK(!native_legacy_background_only_state(0x80000001u, 0x80000001u, 0xff000000u));
    CHECK(!native_legacy_background_only_state(0x80000000u, 0x80000000u, 0));
    CHECK(native_legacy_blank_state(1, 1, 0));
    CHECK(native_legacy_blank_state(3, 3, 0));
    CHECK(native_legacy_blank_state(0x80000001u, 0x80000001u, 0xff000000u));
    CHECK(native_legacy_layer1_disable_only_state(2, 2, 0));
    CHECK(native_legacy_layer1_disable_only_state(6, 6, 0));
    CHECK(native_legacy_layer1_disable_only_state(0x80000002u, 0x80000002u, 0xff000000u));
    CHECK(!native_legacy_layer1_disable_only_state(1, 1, 0));
    CHECK(!native_legacy_layer1_disable_only_state(3, 3, 0));
    CHECK(!native_legacy_layer1_disable_only_state(0x80000000u, 0x80000000u, 0xff000000u));
    CHECK(!native_legacy_layer1_disable_only_state(2, 0, 0));
}

void dma_init_clones_vig0() {
    CHECK(NATIVE_DPU_CLONE_COUNT == 8 && NATIVE_DPU_ZERO_COUNT == 6);
    bool fetch = false, clk = false;
    for (unsigned i = 0; i < NATIVE_DPU_CLONE_COUNT; ++i) {
        fetch = fetch || native_dpu_dma_clone_offsets[i] == 0x48;
        clk = clk || native_dpu_dma_clone_offsets[i] == 0x330;
    }
    CHECK(fetch && clk);
    CHECK(native_dpu_layers_valid(1) && native_dpu_layers_valid(3) && !native_dpu_layers_valid(0) && !native_dpu_layers_valid(4));
    CHECK(native_dpu_layers_published(1) == 1 && native_dpu_layers_published(2) == 2 && native_dpu_layers_published(3) == 2);
}
}  // namespace

int main() {
    discover_firmware_pipes();
    full_screen_top_rejected_when_scaled();
    split_across_mixers();
    only_left_mixer();
    writes_and_flush_mask_bits();
    clear_restores_base();
    source_split_pair_writes();
    two_layer_masks();
    dma_init_clones_vig0();
    std::printf("dpu layers host: %u checks PASS\n", checks);
    return 0;
}
