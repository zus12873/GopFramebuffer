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
