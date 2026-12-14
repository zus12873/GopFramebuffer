// SPDX-License-Identifier: BSD-2-Clause-Patent
// A second scanout layer on SM8550's DPU 9 (UniXNU-sheng HANDOFF, Wave C plan 5.4). The firmware scans out with VIG0 into one mixer
// (the left half of the panel) and VIG1 into another (the right half), both from CTL0. An unscaled top layer goes on DMA0 (left) and
// DMA1 (right), staged one level above the base pipes and blended over them premultiplied; both halves share one CTL flush with the
// base layer. The DMA pipes take VIG0's fetch, QoS, CDP and clock control (the firmware never set them up). This file only plans:
// NativeLegacyDisplay.cpp reads the registers it needs and applies the writes.
// Register facts (ianchb/sm8550-mainline @ 42f3b40c): catalog/dpu_9_0_sm8550.h (SSPP, LM and CTL bases), dpu_hw_ctl.c (CTL_LAYER*,
// ctl_blend_config, flush bits, fetch_tbl), dpu_hw_lm.c (blend registers per stage), dpu_hw_sspp.c (SSPP registers, PE_OVERRIDE),
// dpu_crtc.c (premultiplied blend); the approach follows caihong's PadDpuScanout.inc (breezeczz/UniXNU-caihong, BSD-2-Clause-Patent).
// Host-tested by Test/test_dpu_layers.cpp.
#pragma once
#include <stdint.h>

// kern.unixnu_dpu_layers (UniXNU-sheng BootDiagExport.c, default 1): 1 one layer as before; 2 MaxNumLayers=2 published and second
// layers only counted (such swaps are refused, so WindowServer composes them as before); 3 also composed in hardware when they fit.
static inline int native_dpu_layers_valid(int v) {return v >= 1 && v <= 3;}
static inline int native_dpu_layers_published(int v) {return v >= 2 ? 2 : 1;}

enum {
    NATIVE_DPU_OK = 0, NATIVE_DPU_NO_BASE = -1, NATIVE_DPU_NO_SPLIT = -2, NATIVE_DPU_DMA_BUSY = -3, NATIVE_DPU_SCALED = -4,
    NATIVE_DPU_OUTSIDE = -5, NATIVE_DPU_EMPTY = -6
};

struct NativeDpuRect {uint32_t x, y, w, h;};
struct NativeDpuWrite {uint32_t offset, value;};   // offsets in the MDP block (0xae01000)

#define NATIVE_DPU_CTL0 0x15000u
#define NATIVE_DPU_CTL_FLUSH 0x18u
#define NATIVE_DPU_CTL_FETCH_PIPE_ACTIVE 0xfcu
#define NATIVE_DPU_LM0 0x44000u          // LM_n at 0x44000 + 0x1000 * n
#define NATIVE_DPU_DMA0 0x24000u         // DMA0, DMA1 at +0x2000
#define NATIVE_DPU_VIG0 0x4000u
#define NATIVE_DPU_VIG1 0x6000u

// CTL_LAYER(lm): LM_0..LM_4 every 4 bytes, LM_5 at 0x24.
static inline uint32_t native_dpu_ctl_layer_offset(unsigned lm) {return lm == 5 ? 0x24u : 4u * lm;}
static inline uint32_t native_dpu_lm_flush_bit(unsigned lm) {return lm == 5 ? 1u << 20 : 1u << (6 + lm);}

// What the firmware left: the mixers of the two halves and the stage field of their pipes, the CTL layer words of those mixers, the
// active fetch pipes, VIG0's format, unpack pattern and op mode, the panel's size, and whether the mixer pair uses source split
// (both mixers stage VIG0 and VIG1 together) and shared pair X coordinates (VIG1 OUT_XY.x == width / 2).
struct NativeDpuSetup {
    unsigned lm[2];
    uint32_t stage[2];         // CTL_LAYER field value (DPU_STAGE_n + 1)
    uint32_t ctlLayer[2];      // CTL_LAYER of each half's mixer as the firmware set it
    uint32_t fetchActive;
    uint32_t width, height, half;
    uint32_t format, unpack, opmode;
    uint8_t sourceSplit;       // 1 when both mixers stage VIG0+VIG1 together (DPU_MIXER_SOURCESPLIT)
    uint8_t pairCoords;        // 1 when right half's pipe OUT_XY.x is in [half, width) rather than [0, half)
};

// ctl_layer[6], ctl_ext[6]: CTL0's CTL_LAYER and CTL_LAYER_EXT of LM_0..LM_5. VIG0 is bits 2:0 of CTL_LAYER, VIG1 bits 5:3, DMA0 20:18,
// DMA1 23:21 (ctl_blend_config); in fetch_active DMA0 and DMA1 are bits 0 and 1. vig1_out_x is VIG1's OUT_XY.x (0x6010 & 0xffff):
// 0 for per-mixer coordinates, width / 2 for shared source-split pair coordinates.
static inline int native_dpu_discover(const uint32_t ctl_layer[6], const uint32_t ctl_ext[6], uint32_t fetch_active,
                                      uint32_t vig1_out_x, uint32_t width, uint32_t height, NativeDpuSetup *s)
{
    int left = -1, right = -1;
    unsigned both_count = 0, both[2] = {0, 0};
    for (unsigned lm = 0; lm < 6; ++lm) {
        const uint32_t l = ctl_layer[lm] & (7u << 0);
        const uint32_t r = ctl_layer[lm] & (7u << 3);
        if (ctl_layer[lm] & ((7u << 18) | (7u << 21))) return NATIVE_DPU_DMA_BUSY;
        if (ctl_ext[lm] & ((1u << 16) | (1u << 18))) return NATIVE_DPU_DMA_BUSY;   // DMA0/DMA1 stage overflow bits
        if (l && r) {
            if (both_count < 2) both[both_count] = lm;
            ++both_count;
        } else {
            if (l) left = (int)lm;
            if (r) right = (int)lm;
        }
    }
    if (!width || !height || (width & 1u)) return NATIVE_DPU_NO_BASE;
    if (fetch_active & 3u) return NATIVE_DPU_DMA_BUSY;
    const uint32_t half = width / 2;
    uint8_t sourceSplit = 0, pairCoords = 0;
    if (both_count == 2 && left < 0 && right < 0) {
        // DPU_MIXER_SOURCESPLIT pair (SM8550 UEFI / Linux dpu_crtc): both mixers carry VIG0 and VIG1 together.
        left = (int)both[0];
        right = (int)both[1];
        sourceSplit = 1;
    } else if (both_count != 0) {
        return NATIVE_DPU_NO_SPLIT;
    } else {
        if (left < 0 || right < 0) return NATIVE_DPU_NO_BASE;
        if (left == right) return NATIVE_DPU_NO_SPLIT;
    }
    if (vig1_out_x == half) pairCoords = 1;
    else if (vig1_out_x != 0) return NATIVE_DPU_NO_SPLIT;
    s->lm[0] = (unsigned)left;
    s->lm[1] = (unsigned)right;
    s->stage[0] = ctl_layer[left] & 7u;
    s->stage[1] = (ctl_layer[right] >> 3) & 7u;
    if (sourceSplit) {
        const uint32_t r0 = (ctl_layer[left] >> 3) & 7u;
        const uint32_t l1 = ctl_layer[right] & 7u;
        if (s->stage[0] != r0 || s->stage[1] != l1 || s->stage[0] != s->stage[1]) return NATIVE_DPU_NO_SPLIT;
    }
    if (s->stage[0] < 1 || s->stage[0] >= 7 || s->stage[1] < 1 || s->stage[1] >= 7) return NATIVE_DPU_NO_BASE;
    s->ctlLayer[0] = ctl_layer[left];
    s->ctlLayer[1] = ctl_layer[right];
    s->fetchActive = fetch_active;
    s->width = width;
    s->height = height;
    s->half = half;
    s->sourceSplit = sourceSplit;
    s->pairCoords = pairCoords;
    return NATIVE_DPU_OK;
}

// The part of an unscaled top layer each half shows: source and output rectangles (outputs relative to the mixer pair when
// pairCoords is set, else relative to that half's mixer).
struct NativeDpuTopPlan {
    bool on[2];
    NativeDpuRect src[2], out[2];
};

static inline int native_dpu_top_plan(const NativeDpuSetup *s, const NativeDpuRect *src, const NativeDpuRect *dst, NativeDpuTopPlan *p)
{
    if (!src->w || !src->h || !dst->w || !dst->h) return NATIVE_DPU_EMPTY;
    if (src->w != dst->w || src->h != dst->h) return NATIVE_DPU_SCALED;
    if (dst->x > s->width || dst->y > s->height || dst->w > s->width - dst->x || dst->h > s->height - dst->y) return NATIVE_DPU_OUTSIDE;
    for (unsigned h = 0; h < 2; ++h) {
        const uint32_t x0 = h ? s->half : 0, x1 = h ? s->width : s->half;
        const uint32_t a = dst->x > x0 ? dst->x : x0, b = dst->x + dst->w < x1 ? dst->x + dst->w : x1;
        p->on[h] = a < b;
        if (!p->on[h]) {p->src[h] = NativeDpuRect{0, 0, 0, 0}; p->out[h] = p->src[h]; continue;}
        p->src[h] = NativeDpuRect{src->x + (a - dst->x), src->y, b - a, src->h};
        p->out[h] = NativeDpuRect{s->pairCoords ? a : (a - x0), dst->y, b - a, dst->h};
    }
    return NATIVE_DPU_OK;
}

// Blend registers of a stage field value (DPU_STAGE_n + 1): blendstage_base[n - 1] = 0x20 + 0x18 * (n - 1) (_stage_offset).
static inline uint32_t native_dpu_blend_offset(uint32_t stage_field) {return 0x20u + 0x18u * (stage_field - 2u);}
// dpu_crtc premultiplied over: FG_ALPHA_FG_CONST, BG_ALPHA_FG_PIXEL (2 << 8), BG_INV_ALPHA (1 << 10); fg constant 0xff.
#define NATIVE_DPU_BLEND_PREMULTIPLIED 0x600u
#define NATIVE_DPU_BLEND_CONST_FG_OPAQUE 0x00ff0000u

// Per half 9 pipe registers, 6 pixel extensions and 3 requested-pixel counts; 2 blend registers per mixer; 2 CTL layers and the fetch mask.
#define NATIVE_DPU_TOP_WRITES_MAX (2u * 18u + 2u * 2u + 3u)

static inline uint32_t native_dpu_flush_mask(const NativeDpuSetup *s)
{
    return (1u << 17) | native_dpu_lm_flush_bit(s->lm[0]) | native_dpu_lm_flush_bit(s->lm[1]) | (1u << 11) | (1u << 12);
}

// The top layer at iova with stride bytes per row, 8-bit BGRA with alpha: the DMA pipes' geometry, address and format, then the mixers'
// blend and CTL0's stages and active fetches (after every pipe write). *flush: what the caller ORs into CTL_FLUSH. Returns the write
// count, 0 when capacity is short.
static inline unsigned native_dpu_top_writes(const NativeDpuSetup *s, const NativeDpuTopPlan *p, uint32_t iova, uint32_t stride,
                                             NativeDpuWrite *w, unsigned capacity, uint32_t *flush)
{
    if (capacity < NATIVE_DPU_TOP_WRITES_MAX) return 0;
    unsigned n = 0;
    for (unsigned h = 0; h < 2; ++h) {
        if (!p->on[h]) continue;
        const uint32_t d = NATIVE_DPU_DMA0 + 0x2000u * h;
        const uint32_t size = p->src[h].h << 16 | p->src[h].w;
        w[n++] = NativeDpuWrite{d + 0x00, size};
        w[n++] = NativeDpuWrite{d + 0x08, p->src[h].y << 16 | p->src[h].x};
        w[n++] = NativeDpuWrite{d + 0x0c, p->out[h].h << 16 | p->out[h].w};
        w[n++] = NativeDpuWrite{d + 0x10, p->out[h].y << 16 | p->out[h].x};
        w[n++] = NativeDpuWrite{d + 0x14, iova};
        w[n++] = NativeDpuWrite{d + 0x24, stride};
        w[n++] = NativeDpuWrite{d + 0x30, s->format | 1u << 8 | 3u << 6};       // SRCC3_EN, 8-bit alpha
        w[n++] = NativeDpuWrite{d + 0x34, 3u << 24 | (s->unpack & 0xffffffu)};   // C3 (alpha) unpacked as element 3
        w[n++] = NativeDpuWrite{d + 0x38, (s->opmode & ~((1u << 13) | (1u << 14) | 1u)) | 1u << 31};   // PE_OVERRIDE, no flip, no BWC
        for (uint32_t c = 0; c < 3; ++c) {                                       // SW_PIX_EXT C0, C1C2, C3: no extension
            w[n++] = NativeDpuWrite{d + 0x100 + 0x10 * c, 0};
            w[n++] = NativeDpuWrite{d + 0x104 + 0x10 * c, 0};
        }
    }
    // the requested pixels of each component after the extensions above (written after them, as dpu_hw_sspp_setup_pe_config)
    for (unsigned h = 0; h < 2; ++h) {
        if (!p->on[h]) continue;
        const uint32_t d = NATIVE_DPU_DMA0 + 0x2000u * h, size = p->src[h].h << 16 | p->src[h].w;
        for (uint32_t c = 0; c < 3; ++c) w[n++] = NativeDpuWrite{d + 0x108 + 0x10 * c, size};
    }
    for (unsigned h = 0; h < 2; ++h) {
        const uint32_t lm = NATIVE_DPU_LM0 + 0x1000u * s->lm[h], stage = s->stage[h] + 1;
        w[n++] = NativeDpuWrite{lm + native_dpu_blend_offset(stage), NATIVE_DPU_BLEND_PREMULTIPLIED};
        w[n++] = NativeDpuWrite{lm + native_dpu_blend_offset(stage) + 4, NATIVE_DPU_BLEND_CONST_FG_OPAQUE};
    }
    uint32_t fetch = s->fetchActive;
    for (unsigned h = 0; h < 2; ++h) {
        uint32_t layer;
        if (s->sourceSplit) {
            layer = s->ctlLayer[h] & ~((7u << 18) | (7u << 21));
            if (p->on[0]) layer |= (s->stage[0] + 1u) << 18;
            if (p->on[1]) layer |= (s->stage[1] + 1u) << 21;
        } else {
            layer = s->ctlLayer[h] & ~(7u << (h ? 21 : 18));
            if (p->on[h]) layer |= (s->stage[h] + 1u) << (h ? 21 : 18);
        }
        if (p->on[h]) fetch |= 1u << h;
        w[n++] = NativeDpuWrite{NATIVE_DPU_CTL0 + native_dpu_ctl_layer_offset(s->lm[h]), layer};
    }
    w[n++] = NativeDpuWrite{NATIVE_DPU_CTL0 + NATIVE_DPU_CTL_FETCH_PIPE_ACTIVE, fetch};
    *flush = native_dpu_flush_mask(s);
    return n;
}

// Back to the firmware's single layer: the DMA pipes out of both mixers and the fetch mask as it was.
static inline unsigned native_dpu_top_clear_writes(const NativeDpuSetup *s, NativeDpuWrite *w, unsigned capacity, uint32_t *flush)
{
    if (capacity < 3) return 0;
    w[0] = NativeDpuWrite{NATIVE_DPU_CTL0 + native_dpu_ctl_layer_offset(s->lm[0]), s->ctlLayer[0]};
    w[1] = NativeDpuWrite{NATIVE_DPU_CTL0 + native_dpu_ctl_layer_offset(s->lm[1]), s->ctlLayer[1]};
    w[2] = NativeDpuWrite{NATIVE_DPU_CTL0 + NATIVE_DPU_CTL_FETCH_PIPE_ACTIVE, s->fetchActive};
    *flush = native_dpu_flush_mask(s);
    return 3;
}

// The DMA pipes' one-time setup: these registers copied from VIG0 (fetch config, danger/safe LUTs, QoS, CREQ LUTs, CDP, clock control),
// those zeroed (second plane address, constant color, multirect).
#define NATIVE_DPU_CLONE_COUNT 8u
#define NATIVE_DPU_ZERO_COUNT 6u
static const uint32_t native_dpu_dma_clone_offsets[NATIVE_DPU_CLONE_COUNT] = {0x48, 0x60, 0x64, 0x6c, 0x74, 0x78, 0x134, 0x330};
static const uint32_t native_dpu_dma_zero_offsets[NATIVE_DPU_ZERO_COUNT] = {0x28, 0x3c, 0x40, 0x44, 0xb4, 0x170};
