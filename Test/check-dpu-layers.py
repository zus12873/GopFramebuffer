#!/usr/bin/env python3
"""Host tests of the two-layer DPU plan (NativeDpuLayers.h, Test/test_dpu_layers.cpp) under ASan and UBSan, then the wiring in
NativeLegacyDisplay.cpp."""
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as tmp:
    exe = Path(tmp) / 'dpu-layers'
    subprocess.run(['c++', '-std=c++17', '-Wall', '-Wextra', '-Werror', '-O1', '-g', '-fsanitize=address,undefined',
                    str(ROOT / 'Test/test_dpu_layers.cpp'), '-o', str(exe)], check=True)
    result = subprocess.run([str(exe)], capture_output=True, text=True)
    sys.stderr.write(result.stderr)
    if result.returncode != 0:
        raise SystemExit('FAIL: dpu layers host tests')
    print(result.stdout.strip())


def fail(message):
    raise SystemExit(f'FAIL: {message}')


src = (ROOT / 'NativeLegacyDisplay.cpp').read_text()
for marker in ('#include "NativeDpuLayers.h"', 'extern "C" int native_legacy_layers_control', 'extern "C" int native_legacy_layers_stats',
               'native_legacy_two_layer_state', 'native_legacy_layer1_only_state', 'native_legacy_layer1_disable_only_state',
               'native_legacy_background_only_state',
               'native_dpu_discover', 'native_dpu_top_writes', 'native_dpu_top_clear_writes',
               'publishLayers(1)', 'native_dpu_layers_published', 'flipTopOnly', 'pendingFlushMask',
               'native_display::ScanReturn::kUnchanged',
               'if(__atomic_load_n(&gPanelBlanked,__ATOMIC_ACQUIRE) && !pendingSwapRequest() && &sheng_display_standby_notify)sheng_display_standby_notify(true);'):
    if marker not in src:
        fail(f'NativeLegacyDisplay.cpp missing {marker!r}')
# The default stays one layer and nothing on the DMA pipes.
if 'uint32_t layersMode=1' not in src:
    fail('the second layer must default off (layersMode=1)')
# Every flip that can follow a two-layer one programs or clears the top layer first, in the same CTL flush.
for call in ('programTop(request,slot);\n                flip(directSlots[slot].iova,uint32_t(sourceStride),topFlush);',
             'programTop(nullptr,slot);\n        flip(directSlots[slot].iova,stride,topOff);',
             'programTop(nullptr,-1);\n        flip(kBootIova,kBootStride,topOff);'):
    if call not in src:
        fail(f'a flip without its top-layer step: {call.splitlines()[0]!r}')
if 'mdp[kCtlFlush/4]=0x3|extraFlush;' not in src:
    fail('the top layer must latch with the base layer (one CTL flush)')
# The top layer's slots are never reused while shown or pending, nor the base slot it is mapped next to.
if 'int(k)==topShownSlot || int(k)==topPendingSlot || int(k)==reservedSlot' not in src:
    fail('directSlot must keep the top layer slots')
stage = src[src.index('    void tryStageNext() {'):]
if stage.index('if(layersMode>=3)return;') > stage.index('if(!gopDirectPipeline'):
    fail('mode 3 must not stage (no slot left for the top layer)')
# Single-layer non-fullscreen swaps (e.g. detached 128x128 cursor) must be rejected in layersMode >= 2.
val = src[src.index('    bool validateSwap('):src.index('    // The original slot-188 caller')]
if 'layersMode<2 || (native_legacy_is_full_rect(srcRect,width,height) && native_legacy_is_full_rect(dstRect,width,height))' not in val:
    fail('validateSwap must require full-frame Layer 0 when layersMode >= 2')
# kickOnce runs after IOMobileFramebufferLegacy::swap_apply_fences_gated mutates masks[1] (completed_mask):
# it must dispatch layer1Only on surfaces[1] + masks[0] and guard blank with native_legacy_blank_state.
kick = src[src.index('    void kickOnce() {'):src.index('    // The GPU client reported')]
if 'native_legacy_layer1_only_state(' in kick:
    fail('kickOnce must not depend on masks[1] via native_legacy_layer1_only_state after swap_apply_fences_gated')
if 'if(surfaces[1] && !(masks[0]&1U) && (masks[0]&2U))' not in kick:
    fail('kickOnce must dispatch layer1Only on surfaces[1] and masks[0]')
if 'if(surfaces[1] || !native_legacy_blank_state(masks[0],masks[1],masks[2]))' not in kick:
    fail('kickOnce must explicitly guard the blank fallback with native_legacy_blank_state')
# latchTick must not leave transferred=true if retireSwap returns false.
latch = src[src.index('    void latchTick() {'):src.index('    // Back to the boot loader')]
if 'if(!retireSwap(request,true,confirmedTime))return;' in latch:
    fail('latchTick must clear transferred if retireSwap returns false')
# publishLayers must advertise CursorPlane=1 when n>=2 (and remove it for n<2) so QuartzCore's IsVirtualDevice
# path places hardware cursors on layer 1 instead of defaulting cursor_layer to 0.
pub = src[src.index('    void publishLayers('):src.index('    int layersControl(')]
for marker in ('if(n>=2)setProperty("CursorPlane",1ULL,32);', 'else removeProperty("CursorPlane");'):
    if marker not in pub:
        fail(f'publishLayers missing {marker!r}')
# CPU-drawn top layers (cursors) must be explicitly cleaned to PoC before DMA0/DMA1 scanout, and topMap released on eviction.
if 'cleanTopCache(directSlots[slot],memory->getLength());' not in src:
    fail('programTop must clean CPU cache lines before DMA0/DMA1 scanout')
if 'dc cvac, %0' not in src or 'OSSafeReleaseNULL(slot.topMap);' not in src:
    fail('cleanTopCache must issue dc cvac and release topMap on slot eviction')
# validated[] must hold >=64 slots, claim entries with lock-free CAS (validateSwap runs outside IOCommandGate),
# and refuse new swaps when full rather than silently overwriting validated[0] into a permanent no_head deadlock.
for marker in ('static constexpr unsigned kValidatedCap=64;',
               '__atomic_compare_exchange_n(&validated[i],&expected,busy',
               'if(accepted && !addValidated(request)){accepted=false;reason=6;}'):
    if marker not in src:
        fail(f'NativeLegacyDisplay.cpp missing validated-table guard {marker!r}')
if 'validated[0]=request;' in src:
    fail('addValidated must never silently overwrite validated[0]')
# startDirect() must run before default dpu-layers/layersControl publishes 2-layer capability, and mode 3 must
# fall back to 1-layer whenever directOn or dpuSetupLoad() fails.
start_fn = src[src.index('        publishLayers(1);'):src.index('    void publishLayers(')]
if not (start_fn.index('startDirect();') < start_fn.index('layersControl(1,int(initLayers))')):
    fail('startDirect() must run before layersControl() publishes 2-layer capability')
ctrl_fn = src[src.index('    int layersControl('):src.index('    bool waitDisplayAwake(')]
if 'if(value>=3 && (!directOn || !dpuSetupLoad()))' not in ctrl_fn or 'publishLayers(1u);' not in ctrl_fn:
    fail('layersControl(1, 3) must fall back to 1-layer when directOn or dpuSetupLoad() fails')
# DPU flip paths must respect waitDisplayAwake() returning false during system sleep (no gated MMIO).
if 'bool waitDisplayAwake() const' not in src or 'if(!waitDisplayAwake())' not in kick:
    fail('kickOnce must skip DPU MMIO when waitDisplayAwake() returns false')
print('dpu layers wiring: PASS')
