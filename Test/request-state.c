// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "../NativeLegacyRequest.h"
#include <assert.h>
#include <string.h>
int main(void) {
    assert(native_legacy_single_layer_state(1,0,0));
    assert(native_legacy_single_layer_state(0x80000007U,0x80000006U,0xff000000U));
    // Exhaust the four-layer masks: exactly layer zero may remain active.
    for(uint32_t updated=0;updated<16;updated++)
        for(uint32_t disabled=0;disabled<16;disabled++) {
            int expected=!(disabled & ~updated) && (updated & ~disabled)==1;
            assert(native_legacy_single_layer_state(updated,disabled,0)==expected);
            assert(native_legacy_single_layer_state(updated|0x80000000U,
                disabled|0x80000000U,0xff000000U)==expected);
        }
    assert(!native_legacy_single_layer_state(0x80000001U,0,0xff000000U));
    assert(!native_legacy_single_layer_state(0x80000001U,0x80000000U,0xffff0000U));
    assert(!native_legacy_single_layer_state(1,0,0xff000000U));
    assert(!native_legacy_single_layer_state(0x101,0x100,0));
    assert(!native_legacy_single_layer_state(0x80000001U,0x80000000U,0));
    // Blank swaps: every updated layer disabled over black, nothing enabled.
    assert(native_legacy_blank_state(0x80000007U,0x80000007U,0xff000000U));
    assert(native_legacy_blank_state(0x80000000U,0x80000000U,0xff000000U));
    assert(native_legacy_blank_state(3,3,0));
    assert(!native_legacy_blank_state(0,0,0));
    assert(!native_legacy_blank_state(0x80000007U,0x80000006U,0xff000000U));
    assert(!native_legacy_blank_state(0x80000007U,0x80000007U,0));
    assert(!native_legacy_blank_state(3,3,0xff000000U));
    assert(!native_legacy_blank_state(0x80000007U,0x80000007U,0xffff0000U));
    assert(!native_legacy_blank_state(0x100,0x100,0));
    for(uint32_t updated=0;updated<16;updated++)
        for(uint32_t disabled=0;disabled<16;disabled++)
            assert(!native_legacy_blank_state(updated,disabled,0) || (updated && updated==disabled));
    // Multi-layer swap state validation (up to 4 layers + bit 31 background, arbitrary ARGB).
    for(uint32_t updated=0;updated<16;updated++)
        for(uint32_t completed=0;completed<16;completed++) {
            int expected=!(completed & ~updated);
            assert(native_legacy_multi_layer_state(updated,completed,0)==expected);
            assert(native_legacy_multi_layer_state(updated,completed,0xff112233U)==expected);
            assert(native_legacy_multi_layer_state(updated|0x80000000U,completed,0xff112233U)==expected);
            assert(native_legacy_multi_layer_state(updated|0x80000000U,completed|0x80000000U,0x80abcdefU)==expected);
            assert(!native_legacy_multi_layer_state(updated,completed|0x80000000U,0xff000000U));
        }
    assert(native_legacy_multi_layer_state(0x8000000fU,0x80000001U,0xff334455U));
    assert(native_legacy_multi_layer_state(0x0000000fU,0x0000000fU,0x00000000U));
    assert(!native_legacy_multi_layer_state(0x00000010U,0x00000000U,0xff000000U));
    assert(!native_legacy_multi_layer_state(0x00000001U,0x00000010U,0xff000000U));
    assert(!native_legacy_multi_layer_state(0x40000001U,0x00000000U,0xff000000U));
    {
        uint32_t frame[24];memset(frame,0xcc,sizeof(frame));
        assert(native_legacy_fill_pixels(frame,64,16,3,4,0xff000000U));
        for(unsigned row=0;row<4;++row) {
            for(unsigned column=0;column<3;++column)assert(frame[row*4+column]==0xff000000U);
            assert(frame[row*4+3]==0xcccccccc);
        }
        for(unsigned i=16;i<24;++i)assert(frame[i]==0xcccccccc);
        uint32_t before[24];memcpy(before,frame,sizeof(frame));
        assert(!native_legacy_fill_pixels((unsigned char *)frame+1,64,16,3,4,0));
        assert(!native_legacy_fill_pixels(frame,63,16,3,4,0));
        assert(!native_legacy_fill_pixels(frame,64,14,3,4,0));
        assert(!native_legacy_fill_pixels(frame,64,16,0,4,0));
        assert(!memcmp(before,frame,sizeof(frame)));
    }
    {
        unsigned char image[4*4*4];memset(image,0,sizeof(image));uint64_t scan[5];
        assert(native_legacy_frame_scan(image,sizeof(image),16,4,4,scan)&&!scan[0]&&scan[1]==UINT64_MAX&&scan[2]==UINT64_MAX&&!scan[3]&&!scan[4]);
        image[3]=0xff;image[3*16+2*4+3]=0xff; /* alpha alone is black */
        assert(native_legacy_frame_scan(image,sizeof(image),16,4,4,scan)&&!scan[0]);
        image[1*16+2*4+1]=1;image[3*16+0*4]=7;image[2*16+3*4+2]=9;
        assert(native_legacy_frame_scan(image,sizeof(image),16,4,4,scan)&&scan[0]==3&&scan[1]==0&&scan[2]==1&&scan[3]==3&&scan[4]==3);
        assert(!native_legacy_frame_scan(image,sizeof(image)-1,16,4,4,scan)&&!scan[0]);
        assert(!native_legacy_frame_scan(NULL,sizeof(image),16,4,4,scan));
    }
    {
        unsigned char image[4*4*4];uint32_t colors[4];uint64_t counts[4],other=99;
        for(unsigned i=0;i<4*4;++i){image[i*4]=1;image[i*4+1]=2;image[i*4+2]=3;image[i*4+3]=0xff;}
        assert(native_legacy_frame_colors(image,sizeof(image),16,4,4,colors,counts,&other)&&colors[0]==0xff030201U&&counts[0]==16&&!counts[1]&&!other);
        for(unsigned i=0;i<6;++i)image[i*4]=(unsigned char)(10+i); /* 6 distinct values + 10 original */
        assert(native_legacy_frame_colors(image,sizeof(image),16,4,4,colors,counts,&other));
        assert(counts[0]+counts[1]+counts[2]+counts[3]+other==16&&counts[0]==1&&counts[3]==1&&other==2+10);
        assert(!native_legacy_frame_colors(image,sizeof(image)-1,16,4,4,colors,counts,&other)&&!counts[0]&&!other);
    }
    assert(native_legacy_surface_bounds(800,600,3328,1998848,1998848));
    assert(native_legacy_surface_bounds(800,600,3200,1920000,1920000));
    assert(!native_legacy_surface_bounds(800,600,3199,1920000,1920000));
    assert(!native_legacy_surface_bounds(800,600,3328,1996799,1998848));
    assert(!native_legacy_surface_bounds(800,600,3328,1998848,1998847));
    assert(!native_legacy_surface_bounds(800,600,UINT64_MAX,UINT64_MAX,UINT64_MAX));
    assert(!native_legacy_surface_bounds(0,600,3328,1998848,1998848));
    for(unsigned offset=0;offset<8;++offset) {
        unsigned char storage[80]; uint32_t target[20];
        for(unsigned i=0;i<sizeof(storage);++i)storage[i]=(unsigned char)(i+1);
        memset(target,0xcc,sizeof(target));
        assert(native_legacy_copy_pixels(target,60,20,storage+offset,51,17,3,3));
        const unsigned char *result=(const unsigned char *)target;
        for(unsigned row=0;row<3;++row) {
            assert(!memcmp(result+row*20,storage+offset+row*17,12));
            for(unsigned i=12;i<20;++i)assert(result[row*20+i]==0xcc);
        }
        for(unsigned i=60;i<sizeof(target);++i)assert(result[i]==0xcc);
        uint32_t before[20];memcpy(before,target,sizeof(target));
        assert(!native_legacy_copy_pixels((unsigned char *)target+1,60,20,storage,51,17,3,3));
        assert(!native_legacy_copy_pixels(target,63,21,storage,51,17,3,3));
        assert(!native_legacy_copy_pixels(target,60,20,storage,50,17,3,3));
        assert(!native_legacy_copy_pixels(target,59,20,storage,51,17,3,3));
        assert(!native_legacy_copy_pixels(target,60,20,(const void *)(UINTPTR_MAX-16),51,17,3,3));
        assert(!memcmp(before,target,sizeof(target)));
    }
    /* Scaled/letterboxed bounds, rect helpers, and BGRA/RGhA scaled blits. */
    {
        /* 8-byte-per-pixel RGhA surface bounds vs 4-byte BGRA bounds. */
        assert(native_legacy_surface_bounds_bpp(1920,1080,4,1920*4,1920ULL*1080*4,1920ULL*1080*4));
        assert(native_legacy_surface_bounds_bpp(1920,1080,8,1920*8,1920ULL*1080*8,1920ULL*1080*8));
        assert(!native_legacy_surface_bounds_bpp(1920,1080,8,1920*4,1920ULL*1080*8,1920ULL*1080*8));
        assert(!native_legacy_surface_bounds_bpp(1920,1080,8,1920*8,1920ULL*1080*8-1,1920ULL*1080*8));
        assert(!native_legacy_surface_bounds_bpp(1920,1080,2,1920*4,1920ULL*1080*4,1920ULL*1080*4));
        assert(!native_legacy_surface_bounds_bpp(16385,1,4,16385*4,16385*4,16385*4));

        /* Rect bounds and overflow rejection. */
        const uint32_t rFull[4]={0,0,3048,2032};
        const uint32_t rLetter[4]={0,159,3048,1714};
        const uint32_t rPillar[4]={169,0,2709,2032};
        const uint32_t rSrc1080[4]={0,0,1920,1080};
        const uint32_t rZeroW[4]={0,0,0,1080};
        const uint32_t rZeroH[4]={0,0,1920,0};
        const uint32_t rOobY[4]={0,159,3048,1874};
        const uint32_t rOobX[4]={1,0,3048,2032};
        const uint32_t rWrapX[4]={UINT32_MAX,0,2,10};
        const uint32_t rWrapY[4]={0,UINT32_MAX,10,2};
        assert(native_legacy_is_full_rect(rFull,3048,2032));
        assert(!native_legacy_is_full_rect(rLetter,3048,2032));
        assert(!native_legacy_is_full_rect(rSrc1080,3048,2032));
        assert(!native_legacy_is_full_rect(NULL,3048,2032));
        assert(native_legacy_rect_in_bounds(rFull,3048,2032));
        assert(native_legacy_rect_in_bounds(rLetter,3048,2032));
        assert(native_legacy_rect_in_bounds(rPillar,3048,2032));
        assert(native_legacy_rect_in_bounds(rSrc1080,1920,1080));
        assert(!native_legacy_rect_in_bounds(rZeroW,1920,1080));
        assert(!native_legacy_rect_in_bounds(rZeroH,1920,1080));
        assert(!native_legacy_rect_in_bounds(rOobY,3048,2032));
        assert(!native_legacy_rect_in_bounds(rOobX,3048,2032));
        assert(!native_legacy_rect_in_bounds(rWrapX,3048,2032));
        assert(!native_legacy_rect_in_bounds(rWrapY,3048,2032));
        assert(!native_legacy_rect_in_bounds(rFull,16385,2032));
        assert(!native_legacy_rect_in_bounds(NULL,3048,2032));
    }
    /* Scaled BGRA letterbox, pillarbox, cropped srcRect, downscale, and negative checks. */
    {
        /* 1. Letterbox: 6x4 source -> (0, 2, 12, 8) on 12x12 display with padded strides. */
        const uint32_t srcW=6, srcH=4, srcStride=6*4+12;
        const uint32_t dispW=12, dispH=12, dstStride=12*4+8;
        unsigned char srcBuf[4*(6*4+12)];
        unsigned char dstBuf[12*(12*4+8)];
        memset(srcBuf,0xaa,sizeof(srcBuf));
        memset(dstBuf,0xcc,sizeof(dstBuf));
        for(uint32_t y=0;y<srcH;++y)
            for(uint32_t x=0;x<srcW;++x) {
                uint32_t px=0xff000000U|(y<<16)|(x<<8)|0x5aU;
                memcpy(srcBuf+(uint64_t)y*srcStride+(uint64_t)x*4,&px,4);
            }
        const uint32_t sRect[4]={0,0,6,4}, dRect[4]={0,2,12,8};
        assert(native_legacy_blit_scaled_bgra(dstBuf,sizeof(dstBuf),dstStride,dispW,dispH,
            srcBuf,sizeof(srcBuf),srcStride,sRect,dRect,0xff000000U));
        for(uint32_t y=0;y<dispH;++y) {
            for(uint32_t x=0;x<dispW;++x) {
                uint32_t got=0;
                memcpy(&got,dstBuf+(uint64_t)y*dstStride+(uint64_t)x*4,4);
                if(y<2 || y>=10) {
                    assert(got==0xff000000U);
                } else {
                    uint32_t sx=x/2, sy=(y-2)/2;
                    uint32_t want=0xff000000U|(sy<<16)|(sx<<8)|0x5aU;
                    assert(got==want);
                }
            }
            for(uint32_t b=dispW*4;b<dstStride;++b)
                assert(dstBuf[(uint64_t)y*dstStride+b]==0xcc);
        }

        /* 2. Pillarbox: 4x6 source -> (3, 0, 6, 12) on 12x12 display. */
        const uint32_t pSrcStride=4*4+4;
        unsigned char pSrc[6*(4*4+4)];
        memset(pSrc,0,sizeof(pSrc));
        for(uint32_t y=0;y<6;++y)
            for(uint32_t x=0;x<4;++x) {
                uint32_t px=0xff100000U|(y<<8)|x;
                memcpy(pSrc+(uint64_t)y*pSrcStride+(uint64_t)x*4,&px,4);
            }
        memset(dstBuf,0xcc,sizeof(dstBuf));
        const uint32_t psRect[4]={0,0,4,6}, pdRect[4]={3,0,6,12};
        assert(native_legacy_blit_scaled_bgra(dstBuf,sizeof(dstBuf),dstStride,dispW,dispH,
            pSrc,sizeof(pSrc),pSrcStride,psRect,pdRect,0xff000000U));
        for(uint32_t y=0;y<dispH;++y) {
            for(uint32_t x=0;x<dispW;++x) {
                uint32_t got=0;
                memcpy(&got,dstBuf+(uint64_t)y*dstStride+(uint64_t)x*4,4);
                if(x<3 || x>=9) {
                    assert(got==0xff000000U);
                } else {
                    uint32_t sx=(uint32_t)((((uint64_t)(x-3)*(((uint64_t)4<<32)/6))+((((uint64_t)4<<32)/6)>>1))>>32);
                    uint32_t sy=y/2;
                    assert(got==(0xff100000U|(sy<<8)|sx));
                }
            }
            for(uint32_t b=dispW*4;b<dstStride;++b)
                assert(dstBuf[(uint64_t)y*dstStride+b]==0xcc);
        }

        /* 3. Cropped srcRect + all-4-margin dstRect + downscale. */
        memset(dstBuf,0xcc,sizeof(dstBuf));
        const uint32_t cropSrc[4]={2,1,4,2}, insetDst[4]={2,3,2,4};
        assert(native_legacy_blit_scaled_bgra(dstBuf,sizeof(dstBuf),dstStride,dispW,dispH,
            srcBuf,sizeof(srcBuf),srcStride,cropSrc,insetDst,0xff000000U));
        for(uint32_t y=0;y<dispH;++y) {
            for(uint32_t x=0;x<dispW;++x) {
                uint32_t got=0;
                memcpy(&got,dstBuf+(uint64_t)y*dstStride+(uint64_t)x*4,4);
                if(x<2 || x>=4 || y<3 || y>=7) {
                    assert(got==0xff000000U);
                } else {
                    /* cropSrc=(2,1,4,2) -> insetDst=(2,3,2,4): stepX=2.0 -> sx in {3,5}; stepY=0.5 -> sy in {1,1,2,2} */
                    uint32_t sx=(x==2)?3:5;
                    uint32_t sy=(y<5)?1:2;
                    assert(got==(0xff000000U|(sy<<16)|(sx<<8)|0x5aU));
                }
            }
        }

        /* 4. Rejections leave destination untouched. */
        unsigned char saved[sizeof(dstBuf)];
        memcpy(saved,dstBuf,sizeof(dstBuf));
        const uint32_t badSrcOobX[4]={6,0,4,4}; /* 10*4=40 > srcStride(36) */
        const uint32_t badSrcOobY[4]={0,2,6,3}; /* 5*36 > sizeof(srcBuf) */
        const uint32_t badDstOob[4]={0,5,12,8};
        const uint32_t badZero[4]={0,0,0,4};
        const uint32_t badWrap[4]={UINT32_MAX,0,2,2};
        assert(!native_legacy_blit_scaled_bgra(dstBuf+1,sizeof(dstBuf)-1,dstStride,dispW,dispH,srcBuf,sizeof(srcBuf),srcStride,sRect,dRect,0xff000000U));
        assert(!native_legacy_blit_scaled_bgra(dstBuf,sizeof(dstBuf),dstStride+1,dispW,dispH,srcBuf,sizeof(srcBuf),srcStride,sRect,dRect,0xff000000U));
        assert(!native_legacy_blit_scaled_bgra(dstBuf,sizeof(dstBuf)-1,dstStride,dispW,dispH,srcBuf,sizeof(srcBuf),srcStride,sRect,dRect,0xff000000U));
        assert(!native_legacy_blit_scaled_bgra(dstBuf,sizeof(dstBuf),dstStride,dispW,dispH,srcBuf,sizeof(srcBuf)-1,srcStride,sRect,dRect,0xff000000U));
        assert(!native_legacy_blit_scaled_bgra(dstBuf,sizeof(dstBuf),dstStride,dispW,dispH,srcBuf,sizeof(srcBuf),srcStride,badSrcOobX,dRect,0xff000000U));
        assert(!native_legacy_blit_scaled_bgra(dstBuf,sizeof(dstBuf),dstStride,dispW,dispH,srcBuf,sizeof(srcBuf),srcStride,badSrcOobY,dRect,0xff000000U));
        assert(!native_legacy_blit_scaled_bgra(dstBuf,sizeof(dstBuf),dstStride,dispW,dispH,srcBuf,sizeof(srcBuf),srcStride,sRect,badDstOob,0xff000000U));
        assert(!native_legacy_blit_scaled_bgra(dstBuf,sizeof(dstBuf),dstStride,dispW,dispH,srcBuf,sizeof(srcBuf),srcStride,badZero,dRect,0xff000000U));
        assert(!native_legacy_blit_scaled_bgra(dstBuf,sizeof(dstBuf),dstStride,dispW,dispH,srcBuf,sizeof(srcBuf),srcStride,sRect,badWrap,0xff000000U));
        assert(!memcmp(saved,dstBuf,sizeof(dstBuf)));
    }
    /* Scaled RGhA half-float blit + truncated 4bpp-sized source rejection + unaligned source offsets. */
    {
        uint8_t lut[32768];
        memset(lut,0,sizeof(lut));
        lut[0x3c00]=255; /* 1.0 */
        lut[0x3800]=128; /* 0.5 */
        lut[0x3400]=64;  /* 0.25 */
        lut[0x7c00]=255; /* +inf */
        const uint32_t hSrcW=4, hSrcH=2, hSrcStride=4*8+8;
        const uint32_t hDispW=8, hDispH=6, hDstStride=8*4+4;
        unsigned char hSrcStorage[8+2*(4*8+8)];
        unsigned char hDst[6*(8*4+4)];
        const uint32_t hsRect[4]={0,0,hSrcW,hSrcH}, hdRect[4]={0,1,8,4};
        for(unsigned off=0;off<8;++off) {
            unsigned char *hSrc=hSrcStorage+off;
            memset(hSrc,0,(size_t)hSrcH*hSrcStride);
            memset(hDst,0xdd,sizeof(hDst));
            /* Row 0: (1.0, 0.5, 0.25) and negative (-1.0 = 0xbc00 -> clamped to 0) */
            uint16_t p0[4]={0x3c00,0x3800,0x3400,0x3c00};
            uint16_t p1[4]={0xbc00,0x3c00,0xbc00,0x3c00};
            for(uint32_t x=0;x<hSrcW;++x) {
                memcpy(hSrc+(uint64_t)x*8, (x&1)?p1:p0, 8);
                memcpy(hSrc+hSrcStride+(uint64_t)x*8, (x&1)?p0:p1, 8);
            }
            assert(native_legacy_blit_scaled_half(hDst,sizeof(hDst),hDstStride,hDispW,hDispH,
                hSrc,(uint64_t)hSrcH*hSrcStride,hSrcStride,hsRect,hdRect,lut,0xff000000U));
            for(uint32_t y=0;y<hDispH;++y) {
                for(uint32_t x=0;x<hDispW;++x) {
                    uint32_t got=0;
                    memcpy(&got,hDst+(uint64_t)y*hDstStride+(uint64_t)x*4,4);
                    if(y<1 || y>=5) {
                        assert(got==0xff000000U);
                    } else {
                        uint32_t sx=x/2, sy=(y-1)/2;
                        uint32_t want=((sx^sy)&1) ? 0xff00ff00U : 0xffff8040U;
                        assert(got==want);
                    }
                }
                for(uint32_t b=hDispW*4;b<hDstStride;++b)
                    assert(hDst[(uint64_t)y*hDstStride+b]==0xdd);
            }
            /* Reject NULL LUT and truncated 4-bpp-only stride/buffer for RGhA. */
            assert(!native_legacy_blit_scaled_half(hDst,sizeof(hDst),hDstStride,hDispW,hDispH,
                hSrc,(uint64_t)hSrcH*hSrcStride,hSrcStride,hsRect,hdRect,NULL,0xff000000U));
            assert(!native_legacy_blit_scaled_half(hDst,sizeof(hDst),hDstStride,hDispW,hDispH,
                hSrc,(uint64_t)hSrcH*hSrcW*4,hSrcW*4,hsRect,hdRect,lut,0xff000000U));
        }
    }
    return 0;
}
