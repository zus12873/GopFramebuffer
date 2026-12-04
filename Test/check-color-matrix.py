#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Run NativeLegacyDisplay's actual gamma/color-matrix boot-arg gating under ASan/UBSan."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile

source = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / 'NativeLegacyDisplay.cpp'
text = source.read_text()

# Verify the gamma/color-matrix overrides live inside the macOS conditional block and use __DATA_CONST,__const.
macos_guard = '#if defined(NATIVE_LEGACY_MACOS) && NATIVE_LEGACY_MACOS'
if macos_guard not in text:
    raise SystemExit('FAIL: NativeLegacyDisplay.cpp missing NATIVE_LEGACY_MACOS guard')

remap_anchor = '    uint32_t colorRemapMode=0;'
hwcolor_anchor = '    int8_t hwColorCached=-1;'
end_anchor = '\n#endif\n#define LEAF('
for marker in (remap_anchor, hwcolor_anchor, end_anchor):
    if marker not in text:
        raise SystemExit(f'FAIL: NativeLegacyDisplay.cpp missing expected anchor: {marker!r}')

remap_at = text.index(remap_anchor)
hwcolor_at = text.index(hwcolor_anchor, remap_at)
end_at = text.index(end_anchor, hwcolor_at)
block = text[hwcolor_at:end_at]

if 'section("__DATA_CONST,__const")' not in block:
    raise SystemExit('FAIL: legacy-hw-color boot-arg key must reside in __DATA_CONST,__const')

# Also verify publishDisplayAttributes does not falsely claim hardware WPA/ICC support.
attrs_start = text.index('    bool publishDisplayAttributes(')
attrs_end = text.index('\n    }\n', attrs_start)
attrs_body = text[attrs_start:attrs_end]
for forbidden in ('IOMFBWPASupported', 'IOMFBSupportsICC'):
    if forbidden in attrs_body:
        raise SystemExit(f'FAIL: publishDisplayAttributes unexpectedly advertises {forbidden}')

methods = (
    '    uint32_t colorRemapMode=0;\n'
    + block.replace(' override', '')
)

harness = r'''
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>

using IOReturn = int32_t;
static constexpr IOReturn kIOReturnSuccess = 0;
static constexpr IOReturn kIOReturnBadArgument = -536870206;
static constexpr IOReturn kIOReturnUnsupported = -536870201;

struct BootArgMock {
    bool present = false;
    unsigned value = 0;
    unsigned calls = 0;
};
static BootArgMock gBootArg;

static bool PE_parse_boot_argn(const char *arg, void *out, int len) {
    assert(arg != nullptr);
    assert(std::strcmp(arg, "legacy-hw-color") == 0);
    assert(out != nullptr && len == static_cast<int>(sizeof(unsigned)));
    ++gBootArg.calls;
    if (!gBootArg.present) return false;
    std::memcpy(out, &gBootArg.value, sizeof(unsigned));
    return true;
}

struct Display {
#include "methods.inc"
};

int main() {
    // 1. Default (legacy-hw-color absent): both gamma and color matrix answer kIOReturnSuccess
    //    so macOS WindowServer does not spin-loop retrying swapSetColorMatrix every ~18 ms.
    gBootArg = BootArgMock{false, 0, 0};
    {
        Display d;
        assert(d.setGammaTable(nullptr) == kIOReturnSuccess);
        assert(d.swapSetColorMatrix(nullptr, 0, 0) == kIOReturnSuccess);
        assert(d.setGammaTable(reinterpret_cast<void *>(0x1000)) == kIOReturnSuccess);
        assert(d.swapSetColorMatrix(reinterpret_cast<void *>(0x2000), 1, 2) == kIOReturnSuccess);
        // Boot-arg lookup is cached on first call.
        assert(gBootArg.calls == 1);

        // colorRemapMode still defaults to 0 (no remap, preserves Metal GPU cloning for mirroring).
        uint32_t mode = 99;
        assert(d.getColorRemapMode(&mode) == kIOReturnSuccess && mode == 0);
        assert(d.getColorRemapMode(nullptr) == kIOReturnBadArgument);
        assert(d.setColorRemapMode(3) == kIOReturnSuccess);
        assert(d.getColorRemapMode(&mode) == kIOReturnSuccess && mode == 3);
    }

    // 2. Explicit legacy-hw-color=1: both answer kIOReturnSuccess.
    gBootArg = BootArgMock{true, 1, 0};
    {
        Display d;
        assert(d.setGammaTable(nullptr) == kIOReturnSuccess);
        assert(d.swapSetColorMatrix(nullptr, 0, 0) == kIOReturnSuccess);
        assert(d.setGammaTable(reinterpret_cast<void *>(0x1000)) == kIOReturnSuccess);
        assert(d.swapSetColorMatrix(reinterpret_cast<void *>(0x2000), 1, 0) == kIOReturnSuccess);
        assert(gBootArg.calls == 1);
    }

    // 3. Any non-zero value keeps kIOReturnSuccess.
    gBootArg = BootArgMock{true, 2, 0};
    {
        Display d;
        assert(d.setGammaTable(nullptr) == kIOReturnSuccess);
        assert(d.swapSetColorMatrix(nullptr, 0, 0) == kIOReturnSuccess);
        assert(gBootArg.calls == 1);
    }

    // 4. Opt-in legacy-hw-color=0: both answer kIOReturnUnsupported for color-pipeline experiments.
    gBootArg = BootArgMock{true, 0, 0};
    {
        Display d;
        assert(d.swapSetColorMatrix(nullptr, 0, 0) == kIOReturnUnsupported);
        assert(d.setGammaTable(nullptr) == kIOReturnUnsupported);
        assert(d.swapSetColorMatrix(reinterpret_cast<void *>(0x2000), 1, 2) == kIOReturnUnsupported);
        assert(d.setGammaTable(reinterpret_cast<void *>(0x1000)) == kIOReturnUnsupported);
        assert(gBootArg.calls == 1);
    }

    std::puts("PASS: NativeLegacyDisplay setGammaTable/swapSetColorMatrix honor legacy-hw-color default=1 and =0 opt-in");
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix='gop-color-matrix-') as directory:
    root = Path(directory)
    (root / 'methods.inc').write_text(methods)
    (root / 'test.cpp').write_text(harness)
    subprocess.run([os.environ.get('CXX', 'c++'), '-std=c++17', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                    str(root / 'test.cpp'), '-o', str(root / 'test')], check=True)
    subprocess.run([str(root / 'test')], check=True)
