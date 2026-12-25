# GopFramebuffer

UEFI GOP framebuffer and MobileFramebuffer integration.

CPU and GPU scanout are supported. With `vsync=<Hz>`, a work-loop timer sends the MobileFramebuffer vsync message to the compositor.

Single-layer swaps carry one full-screen surface in either 8-bit BGRA (plain or one-plane compressed spelling) or half-float RGBA. The driver uses the plane-zero row stride for one-plane `&BGA` when available. With `dpu-scanout=2` the display pipes fetch an 8-bit surface themselves. A half-float surface cannot be fetched: the GPU client converts it into the scanout memory (`fb-gpu=1`), or the CPU does when no client takes it. `fb-half=2` reads half-float values as already encoded. A render server that takes the device for a virtual machine presents half float. `native_legacy_formats` counts the swaps of each format, the swaps refused for their format and the frames on each path.

With a multi-layer backend, `dpu-layers` selects up to four layers. The driver reserves the full set of shared SMMU slots before fencing and rechecks every active mapping after wake. A changed descriptor, UBWC companion or mapping generation requires fresh fence targets. Planar YUV requires both backend support and a build with `NATIVE_LEGACY_HAS_PLANAR_IOSURFACE=1`. Black blanks flip to the prefilled GOP framebuffer and complete after latch. Repeating a confirmed black blank in standby leaves the panel asleep.

Direct scanout and CPU copies wait for producer fences. Copy-only displays have their own retry timer and query providers without starting the DPU. A provider with `querySurfaceFences` and no `start` callback can synchronize either mode. CPU reads use the original descriptor's physical signature, including for scaled and half-float frames. Losing a producer defers reads until synchronization is available again. Direct mode starts a replacement scanout backend when MMIO is ready and captures a fresh fence target. A rejected GPU offer stays on the CPU path across fence retries.

Each fence snapshot belongs to one request, descriptor, physical signature, mapping generation, UBWC state, provider and query mode. Changes invalidate the target. If a provider appears or changes during wake, raw scanout and CPU copies recheck the fence even when the first check found no producer. CPU copies check again after mapping and pin the approving provider while reading pixels. Busy queries retry after 200 microseconds, with a 500 microsecond retry for backend contention and a watchdog for IRQ waits. At 250 milliseconds the driver records a slow wait. Cancellation clears the timer and target.

Run the fence-wait regression check with `python3 Test/check-fence-wait.py`. It compiles the display's fence-wait and cancellation methods against a simulated GPU with AddressSanitizer and UndefinedBehaviorSanitizer.

## Backend lifetime and handoff

Registration and removal run in sleepable context outside backend callbacks. Unregister and replacement wait for callbacks using the retiring table and context, including publication of accepted slot and boot submissions. Losing a generation cancels outstanding confirmation without reporting a successful presentation.

A display that stops with an unconfirmed frame transfers its prepared descriptors to shared retirement storage. Only a confirmed latch of the latest submission can release retiring physical keys, descriptors and shared SMMU slots. The backend controls in-place GPU writes to its own live layers independently of mapping protection. Pending submissions, snapshots, raw linear frames and retiring keys retain separate writer guards. A delayed CTL poll for a superseded slot or boot flip fails the swap. If the retiring table fills, all surface keys remain busy until the replacement latches. Staged and deferred requests retain their own mappings and keys across display handoffs. A staged frame checks the producer again if the scanout submission or provider generation changed.

Only the display that submitted the current direct frame can restore boot scanout during teardown. Stopping a backend that programmed the mixers invalidates its routing. A direct display restores boot scanout by submitting a fresh backend presentation and waiting for it to latch. Until then, copy-only displays retire blank and copy requests as unshown. Both modes verify routing and writer ownership before copying and before reporting success.

Diagnostic snapshots, blank fills and copies share one boot framebuffer. A rejected copy leaves an existing black prefill and snapshot eligibility intact. Cancellation or teardown withdraws an undelivered GPU offer, including one still being mapped. Once the client receives a frame, competing writers retry until the client completes it or the presenter abandons it. A late completion releases the writer without retiring a canceled swap.

If another display replaces a mapping before submission, the driver retries mapping and fencing within the original deadline. Reservation contention grants no backend ownership. When all four slots are retiring, a fresh direct display submits a boot flip and waits for its latch before copying. The next frame can use the freed slots.

Only one display can own a backend activation. Retirement excludes replacement startup and raw VIG/CTL writes until the activation is released, even without a stop callback. A stop deferred during sleep survives display teardown. On Sheng a kernel callout retries when MMIO becomes ready. A wake path can also call `native_dpu_drain_pending_stops()`. Retiring the backend while MMIO is gated transfers hardware cleanup to the provider. This does not release scanout protection.

Run `python3 Test/check-multilayer.py` for both family profiles under ASan/UBSan. The tests cover cancellation after request release, failed retirement, backend replacement, the 50 ms refusal deadline, and teardown across all 12 slots.

Run `python3 Test/check-backend-flip-busy.py` to exercise concurrent retirement, stop ownership, scanout handoff, copy-only fencing, delayed VBlank delivery and deadlines with and without the Sheng readiness hook.

On macOS the first accepted swap hands the panel over: the kernel's progress meter is stopped, then its console is paused. The meter is the bar the kernel draws low on the screen from the moment it takes the display; left running, its timer keeps drawing into the boot framebuffer for about 24 minutes, and a blank frame in that time (the display asleep) shows the pieces drawn after it. `sysctl kern.progressmeterenable` reads 0 once the compositor has the panel. Run the check with `python3 Test/check-console-handoff.py`.

Build and interface details: [documentation](https://unixnu.com/drivers/gop-framebuffer). Component sources and dependencies: [catalog](https://unixnu.com/reference/components).

## Frame diagnostics

`gpu-trace=1` records display arrival, fence and latch in the kernel GPU ring. Repeated pending display queries are coalesced. See [GPU frame diagnostics](https://unixnu.com/porting/gpu-diagnostics) for fields and decoding.

Display traces obtain physical addresses from prepared direct-display slots. Validation records use address zero until a slot is mapped; the flip record supplies the mapped address. Observers do not prepare memory or query unwired descriptors.

The macOS display attributes, the timing and color elements and the hot plug state follow the display driver of [macOS-DroidVM](https://github.com/Droid-VM/macOS-DroidVM), the DroidVM port booted with UniXNU.
