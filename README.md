# GopFramebuffer

UEFI GOP framebuffer and MobileFramebuffer integration.

CPU and GPU scanout are supported. With `vsync=<Hz>`, a work-loop timer sends the MobileFramebuffer vsync message to the compositor.

Single-layer swaps carry one full-screen surface in either 8-bit BGRA (plain or one-plane compressed spelling) or half-float RGBA. The driver uses the plane-zero row stride for one-plane `&BGA` when available. With `dpu-scanout=2` the display pipes fetch an 8-bit surface themselves. A half-float surface cannot be fetched: the GPU client converts it into the scanout memory (`fb-gpu=1`), or the CPU does when no client takes it. `fb-half=2` reads half-float values as already encoded. A render server that takes the device for a virtual machine presents half float. `native_legacy_formats` counts the swaps of each format, the swaps refused for their format and the frames on each path.

With a multi-layer backend, `dpu-layers` selects up to four layers. Direct startup allocates a 16,384-entry page array so a backend registering later can enable all its layers. Each activation refreshes the layer limit, supported formats and allowed SMMU slots. If startup switches slot pools during a legacy swap, the driver restarts that request through the multi-layer path.

Late activation reconstructs layer zero from the shown and pending full-screen BGRA slots. A cursor update keeps the desktop visible. If the surface, descriptor or pitch cannot be verified, updates that depend on that layer retire unshown and the slot stays pinned.

The driver checks RGB row bounds, video plane extents and UBWC coverage against the descriptor used for scanout, reserves the full set of slots before fencing and rechecks every active mapping after wake. A changed descriptor, UBWC companion or mapping generation requires fresh fence targets. Planar YUV requires both backend support and a build with `NATIVE_LEGACY_HAS_PLANAR_IOSURFACE=1`. NV12 and P010 require complete pitched rows in both planes, including final-row padding. Changing the video extent forces a new layout check. Black blanks flip to the prefilled GOP framebuffer and complete after latch. Repeating a confirmed black blank in standby leaves the panel asleep.

Direct scanout and CPU copies wait for producer fences. Copy-only displays have their own retry timer and query providers without starting the DPU. A provider with `querySurfaceFences` and no `start` callback can synchronize either mode. CPU reads use the original descriptor's physical signature, including for scaled and half-float frames. Once a fence provider registers, losing all producer interfaces defers both single-layer and multi-layer reads until synchronization returns. Direct mode starts a replacement scanout backend when MMIO is ready and captures a fresh fence target. A rejected GPU offer stays on the CPU path across fence retries.

Each fence snapshot belongs to one request, descriptor, physical signature, mapping generation, UBWC state, provider and query mode. Changes invalidate the target. If a provider appears or changes during wake, raw scanout and CPU copies recheck the fence even when the first check found no producer. CPU copies check again after mapping and pin the approving provider while reading pixels. Busy queries retry after 200 microseconds, with a 500 microsecond retry for backend contention and a watchdog for IRQ waits. At 250 milliseconds the driver records a slow wait. Cancellation clears the timer and target.

Run the fence-wait regression check with `python3 Test/check-fence-wait.py`. It compiles the display's fence-wait and cancellation methods against a simulated GPU with AddressSanitizer and UndefinedBehaviorSanitizer.

## Backend lifetime and handoff

Registration and removal run in sleepable context outside backend callbacks. Unregister and replacement wait for callbacks using the retiring table and context, including publication of accepted slot and boot submissions. Losing a generation cancels outstanding confirmation without reporting a successful presentation.

Multi-layer latch and snapshot callbacks check that the family still owns the request. If ownership ends, the driver finishes tracking the hardware latch and protects the mappings without completing the canceled swap. Anchor withdrawal skips empty and foreign slots. When available, `native_dpu_clear_scanout_slot_if_matches` also checks the expected physical address before clearing an anchor.

A display that stops with an unconfirmed frame transfers its prepared descriptors to shared retirement storage. Only a confirmed latch of the latest submission can release retiring physical keys, descriptors and shared SMMU slots. The driver clears the retiring owner’s slot anchors before unwiring its descriptors. Shutdown releases the MMIO map and page array after removing the work-loop event sources. The backend controls in-place GPU writes to its own live layers independently of mapping protection. Pending submissions, snapshots, raw linear frames and retiring keys retain separate writer guards. A delayed CTL poll for a superseded slot or boot flip fails the swap. If the retiring table fills, all surface keys remain busy until the replacement latches. Staged and deferred requests retain their own mappings and keys across display handoffs. A staged frame checks the producer again if the scanout submission or provider generation changed.

Only the display that submitted the current direct frame can restore boot scanout during teardown. A backend stop callback can detach firmware routing even before the first presentation. A direct display restores boot scanout by submitting a fresh backend presentation and waiting for it to latch. Until then, copy-only displays retire blank and copy requests as unshown. Both modes verify routing and writer ownership before copying and before reporting success.

Diagnostic snapshots, blank fills and copies share one boot framebuffer. A rejected copy leaves an existing black prefill and snapshot eligibility intact. Cancellation or teardown withdraws an undelivered GPU offer, including one still being mapped. Withdrawal before delivery or a failed mapping restores the previous desktop state. After delivery, even a failed copy may have changed pixels. Competing writers retry until the client completes the frame or the presenter abandons it. A late completion releases the writer without retiring a canceled swap.

Each request has a 50 ms retry budget from its first refusal. Outside system sleep, a deferred wake uses the same budget and preserves any earlier deadline. Priority cursor updates preserve the interrupted request’s deadline. If recovery fails during preemption, the driver retires the interrupted request as unshown when it returns to the queue head. The 32-entry validation cache protects deadlines and terminal failures while the family owns the request. On address reuse or cache exhaustion, the driver checks the family queue and active request under the work-loop gate. Dropped requests release their entries. If all entries remain protected, new validation fails. Reservation contention grants no backend ownership.

When four shown and four unconfirmed layers occupy all eight DP-safe slots, a replacement can reclaim them through a black GOP latch. The request must supply the background and replace or disable every live layer. Refused GOP submissions retry within the original budget and keep the old mappings pinned on failure. An accepted GOP submission has a separate 500 ms hardware deadline. Confirmation gives the interrupted request a fresh 50 ms to submit the replacement.

After recovery or a copy fallback switches to GOP, cursor and partial updates retire unshown until a complete frame latches. A desktop that supplies its own background and covers the display with layer zero can use fewer layers than the old composition. An explicit blank must still disable all previously active layers. Copying pixels into GOP memory provides no mapped desktop layer for a cursor to inherit.

Only one display can own a backend activation. Retirement excludes replacement startup and raw VIG/CTL writes until the activation is released, even without a stop callback. A stop deferred during sleep survives display teardown. On Sheng a kernel callout retries deferred stops. MMIO can remain accessible during the 500 ms standby debounce. Backend startup and stop stay blocked across display handoff until an authorized wake confirms readiness. A wake path can also call `native_dpu_drain_pending_stops()`. Retiring the backend while MMIO is gated transfers hardware cleanup to the provider. This does not release scanout protection.

Teardown keeps PM admission open through the final provider stop callback. After admission closes, the driver joins the admitted calls, commits any remaining standby request after hardware access ends, and delivers outstanding acknowledgements before `PMstop()`. Copy-only displays retry a wake interrupted by system sleep even when the queue is empty.

Run `python3 Test/check-multilayer.py` for both family profiles under ASan/UBSan and the macOS profile under TSan. The tests cover descriptor replacement, family cancellation, recoverable retirement failure, capability changes, cursor preemption and automatic eight-slot recovery.

Run `python3 Test/check-backend-flip-busy.py` under ASan/UBSan and TSan to exercise concurrent retirement, stop ownership, scanout handoff, copy-only fencing, delayed VBlank delivery and deadlines with and without the Sheng readiness hook.

On macOS the first accepted swap hands the panel over: the kernel's progress meter is stopped, then its console is paused. The meter is the bar the kernel draws low on the screen from the moment it takes the display; left running, its timer keeps drawing into the boot framebuffer for about 24 minutes, and a blank frame in that time (the display asleep) shows the pieces drawn after it. `sysctl kern.progressmeterenable` reads 0 once the compositor has the panel. Run the check with `python3 Test/check-console-handoff.py`.

Build and interface details: [documentation](https://unixnu.com/drivers/gop-framebuffer). Component sources and dependencies: [catalog](https://unixnu.com/reference/components).

## Frame diagnostics

`gpu-trace=1` records display arrival, fence and latch in the kernel GPU ring. Repeated pending display queries are coalesced. See [GPU frame diagnostics](https://unixnu.com/porting/gpu-diagnostics) for fields and decoding.

Display traces obtain physical addresses from prepared direct-display slots. Validation records use address zero until a slot is mapped; the flip record supplies the mapped address. Observers do not prepare memory or query unwired descriptors.

The macOS display attributes, the timing and color elements and the hot plug state follow the display driver of [macOS-DroidVM](https://github.com/Droid-VM/macOS-DroidVM), the DroidVM port booted with UniXNU.
