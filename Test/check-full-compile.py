#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Full-file -Wall -Wextra -Werror syntax/type compile check of the entire NativeLegacyDisplay.cpp
against macOS Kernel.framework headers (both NATIVE_LEGACY_MACOS=1 and NATIVE_LEGACY_MACOS=0)."""
from pathlib import Path
import os, subprocess, sys, tempfile

repo = Path(__file__).resolve().parents[1]
source = Path(sys.argv[1]) if len(sys.argv) > 1 else repo / 'NativeLegacyDisplay.cpp'

sdk = subprocess.check_output(['xcrun', '--show-sdk-path'], text=True).strip()
k_hdr = Path(sdk) / 'System/Library/Frameworks/Kernel.framework/Headers'
k_priv = Path(sdk) / 'System/Library/Frameworks/Kernel.framework/PrivateHeaders'
if not k_hdr.is_dir():
    raise SystemExit(f'FAIL: Kernel.framework headers not found at {k_hdr}')

ABI_STUB = r"""#pragma once
#include <IOKit/IOService.h>
#include <IOKit/IOUserClient.h>
struct OriginalLegacySwapRequest { alignas(8) unsigned char raw[4096]; };
struct OriginalLegacyStateRequest { uint32_t a, b, c, d, e; uint32_t rest[8]; };
static constexpr unsigned kRequestRect0 = 17, kRequestRect1 = 81, kRequestMasks = 145;
static constexpr unsigned kRequestOptions = 161, kRequestDims = 177, kRequestSurfaces = 3336;
static constexpr unsigned kRequestDropReasons = 1136, kRequestSwapInfoA = 0, kRequestSwapInfoB = 8;
static constexpr unsigned kLegacyCurrentSwap = 0, kLegacySwapInfoTime = 8, kLegacySwapInfoHeld = 16;
static constexpr unsigned kLegacyVsyncClients = 24, kNotifyMask = 0, kNotifyLastTime = 8, kNotifyAsyncReference = 16;
#define NATIVE_LEGACY_LEAVES(X) X(0)
class IOMobileFramebufferLegacy : public IOService {
    OSDeclareAbstractStructors(IOMobileFramebufferLegacy)
public:
    virtual void completeCurrentSwap() {}
    virtual bool validateSwap(const OriginalLegacySwapRequest *) = 0;
    virtual void kickSwapQueue() = 0;
    virtual bool getRefreshAttributes(uint64_t *, bool) = 0;
#if defined(NATIVE_LEGACY_CLEAR_SWAP_QUEUE) && NATIVE_LEGACY_CLEAR_SWAP_QUEUE
    virtual bool are_timings_enabled() const = 0;
    virtual void clear_up_swap_queue_gated() {}
#else
    virtual bool cancelSwapsAfterTimeout() = 0;
#endif
    virtual IOReturn collectCompletionReports(uint32_t, void *, uint32_t *, uint32_t) = 0;
    virtual IOReturn doSwapInfoNotify(void *, const void *) { return kIOReturnUnsupported; }
    virtual IOReturn setNotifyTagMaskGated(uint32_t, void *, uint32_t) { return kIOReturnUnsupported; }
    virtual bool finfoSupportIOSharedQueue() { return false; }
    virtual IOReturn factoryPortal(void *, task_t) { return kIOReturnUnsupported; }
    virtual IOReturn executeFactoryConfigurations() { return kIOReturnUnsupported; }
    virtual IOReturn setFrameInfoNotificationState(void *, bool) { return kIOReturnUnsupported; }
    virtual IOReturn notifyCrcReady(uint32_t) { return kIOReturnUnsupported; }
    virtual IOReturn setDigitalOutMode(uint32_t, uint32_t) { return kIOReturnUnsupported; }
    virtual IOReturn setDisplayDevice(uint32_t) { return kIOReturnUnsupported; }
    virtual IOReturn setGammaTable(void *) { return kIOReturnUnsupported; }
    virtual IOReturn setColorRemapMode(uint32_t) { return kIOReturnUnsupported; }
    virtual IOReturn getColorRemapMode(uint32_t *) { return kIOReturnUnsupported; }
    virtual IOReturn swapSetColorMatrix(void *, uint32_t, uint32_t) { return kIOReturnUnsupported; }
    virtual bool isMainDisplay() = 0;
    virtual IOReturn getDotPitch(uint32_t *) = 0;
    virtual IOReturn supportedFrameInfo(uint32_t, uint32_t *, char *, uint32_t *) = 0;
    virtual bool startHardware() = 0;
    virtual void getDisplayDimensions(uint32_t *, uint32_t *) const {}
    virtual const OriginalLegacySwapRequest *pendingSwapRequest() const { return nullptr; }
    virtual const OriginalLegacySwapRequest *queuedAfter(const OriginalLegacySwapRequest *) const { return nullptr; }
    virtual bool activateOnlyPendingSwap(const OriginalLegacySwapRequest *) { return false; }
    virtual void sendVsyncMessage() {}
    virtual IOReturn applyStateRequest(const OriginalLegacyStateRequest *, bool) { return kIOReturnSuccess; }
    virtual void installBootDimensions(uint32_t, uint32_t) {}
    virtual __attribute__((noreturn)) void opaque0() = 0;
};
"""

with tempfile.TemporaryDirectory(prefix='gop-full-compile-') as td:
    root = Path(td)
    (root / 'OriginalLegacyFramebufferABI.h').write_text(ABI_STUB)
    for macos in (1, 0):
        cmd = [
            'clang++', '-target', 'arm64-apple-macos15', '-std=c++17', '-mkernel',
            '-nostdinc', '-nostdinc++',
            '-DKERNEL', '-DKERNEL_PRIVATE', '-DDRIVER_PRIVATE', '-DAPPLE', '-DNeXT',
            f'-DNATIVE_LEGACY_MACOS={macos}',
            '-DNATIVE_LEGACY_CLEAR_SWAP_QUEUE=1' if macos else '-DNATIVE_LEGACY_CANCEL_SWAPS=1',
            f'-DNATIVE_LEGACY_HAS_PLANAR_IOSURFACE={macos}',
            '-I', str(root), '-I', str(repo),
            '-I', str(k_hdr), '-I', str(k_priv),
            '-Wall', '-Wextra', '-Werror', '-fsyntax-only', str(source),
        ]
        subprocess.run(cmd, check=True)
        print(f'PASS full-file compile NativeLegacyDisplay.cpp (NATIVE_LEGACY_MACOS={macos}, -Wall -Wextra -Werror)')
