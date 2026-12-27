// SPDX-License-Identifier: BSD-2-Clause-Patent
// ASan+UBSan host unit tests for M4.8 Component B (NativeScanReturn.h + VIG0 active-IOVA hardware check).
#include "../NativeScanReturn.h"
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>

namespace {

struct FakeSlot {
    const void *memory = nullptr;
    uint32_t iova = 0;
};

struct FakeScanChecker {
    static constexpr unsigned kDirectSlots = 4;
    FakeSlot directSlots[kDirectSlots] = {};
    int shownSlot = -1, pendingSlot = -1, stagedSlot = -1;
    bool directBoot = true;
    uint32_t vig0ActiveIova = 0;
    uint32_t scanTotals[3] = {};  // [0]=checks, [1]=handed, [2]=overlaps
    native_display::ScanReturn scanReturn;
    static inline const char scanBlank = 0;

    int scanSlotOf(const void *page) const
    {
        if (!page || page == &scanBlank)
            return -1;
        for (unsigned k = 0; k < kDirectSlots; ++k)
            if (directSlots[k].memory == page)
                return static_cast<int>(k);
        return -1;
    }

    const char *scanReach(int entry) const
    {
        if (entry < 0 || entry >= static_cast<int>(kDirectSlots))
            return nullptr;
        if (!directBoot && directSlots[entry].iova && vig0ActiveIova == directSlots[entry].iova)
            return "VIG0 active IOVA scans the page";
        if (entry == shownSlot)
            return "shownSlot scans the page";
        if (entry == pendingSlot)
            return "pendingSlot armed for latch";
        if (entry == stagedSlot)
            return "stagedSlot pre-staged for flip";
        return nullptr;
    }

    const char *retireAndCheck(uint64_t seq)
    {
        const void *back = scanReturn.retired(seq);
        if (!back || back == &scanBlank)
            return nullptr;
        ++scanTotals[1];
        ++scanTotals[0];
        const int entry = scanSlotOf(back);
        if (const char *why = scanReach(entry)) {
            ++scanTotals[2];
            return why;
        }
        return nullptr;
    }
};

void testCoreSemantics()
{
    native_display::ScanReturn sr;
    int pageA = 1, pageB = 2, pageC = 3;

    // First swap showing A gives nothing back.
    sr.taken(1, &pageA);
    assert(sr.retired(1) == nullptr);
    assert(sr.lastShown() == &pageA);
    assert(!sr.back(&pageA));

    // Same-page re-present A -> A gives nothing back.
    sr.taken(2, &pageA);
    assert(sr.retired(2) == nullptr);
    assert(sr.lastShown() == &pageA);
    assert(!sr.back(&pageA));

    // kUnchanged leaves lastShown intact and gives nothing back.
    sr.taken(3, native_display::ScanReturn::kUnchanged);
    assert(sr.retired(3) == nullptr);
    assert(sr.lastShown() == &pageA);

    // Swap showing B gives A back; A is now marked back() until taken again.
    sr.taken(4, &pageB);
    assert(sr.retired(4) == &pageA);
    assert(sr.lastShown() == &pageB);
    assert(sr.back(&pageA));
    assert(!sr.back(&pageB));

    // Re-taking A forgets it from backPages.
    sr.taken(5, &pageA);
    assert(!sr.back(&pageA));
    assert(sr.retired(5) == &pageB);
    assert(sr.back(&pageB));

    // kUnknown forgets lastShown without inventing a hand-back.
    sr.taken(6, native_display::ScanReturn::kUnknown);
    assert(sr.retired(6) == nullptr);
    assert(sr.lastShown() == nullptr);
    sr.taken(7, &pageC);
    assert(sr.retired(7) == nullptr);
    assert(sr.lastShown() == &pageC);

    // reset() clears all tracking state cleanly.
    sr.reset();
    assert(sr.lastShown() == nullptr);
    assert(!sr.back(&pageA) && !sr.back(&pageB) && !sr.back(&pageC));
}

void testThreePageRotationZeroOverlaps()
{
    FakeScanChecker ck;
    int pages[3] = {10, 20, 30};
    for (unsigned i = 0; i < 3; ++i)
        ck.directSlots[i] = {&pages[i], 0x10000000u + i * 0x02000000u};

    // Simulate 200 pipelined 3-page CA rotations A -> B -> C -> A:
    // At swap k retirement: shownSlot = k%3, pendingSlot = -1, stagedSlot = (k+1)%3, vig0ActiveIova = slot(k%3).
    ck.directBoot = false;
    for (uint64_t seq = 1; seq <= 200; ++seq) {
        const int cur = static_cast<int>((seq - 1) % 3);
        const int nxt = static_cast<int>(seq % 3);
        ck.scanReturn.taken(seq, ck.directSlots[cur].memory);
        ck.shownSlot = cur;
        ck.pendingSlot = -1;
        ck.stagedSlot = nxt;
        ck.vig0ActiveIova = ck.directSlots[cur].iova;
        assert(ck.retireAndCheck(seq) == nullptr);
    }
    assert(ck.scanTotals[0] == 199);
    assert(ck.scanTotals[1] == 199);
    assert(ck.scanTotals[2] == 0);
}

void testPrematureRetireFaultInjection()
{
    int pages[3] = {1, 2, 3};
    const auto initChecker = [&](FakeScanChecker &ck) {
        for (unsigned i = 0; i < 3; ++i)
            ck.directSlots[i] = {&pages[i], 0x20000000u + i * 0x01000000u};
        ck.directBoot = false;
        ck.scanReturn.taken(1, &pages[0]);
        ck.shownSlot = 0;
        ck.vig0ActiveIova = ck.directSlots[0].iova;
        assert(ck.retireAndCheck(1) == nullptr);
    };

    // Fault 1: premature retire while VIG0 hardware register still scans page A.
    {
        FakeScanChecker ck;
        initChecker(ck);
        ck.scanReturn.taken(2, &pages[1]);
        ck.shownSlot = 1;
        ck.pendingSlot = -1;
        ck.stagedSlot = 2;
        // Hardware VIG0 still points to page A!
        ck.vig0ActiveIova = ck.directSlots[0].iova;
        const char *why = ck.retireAndCheck(2);
        assert(why != nullptr && std::strstr(why, "VIG0") != nullptr);
        assert(ck.scanTotals[2] == 1);
    }

    // Fault 2: premature retire while shownSlot still equals A (even if VIG0 moved).
    {
        FakeScanChecker ck;
        initChecker(ck);
        ck.scanReturn.taken(2, &pages[1]);
        ck.shownSlot = 0;
        ck.vig0ActiveIova = ck.directSlots[1].iova;
        const char *why = ck.retireAndCheck(2);
        assert(why != nullptr && std::strstr(why, "shownSlot") != nullptr);
        assert(ck.scanTotals[2] == 1);
    }

    // Fault 3: premature retire while pendingSlot still holds A.
    {
        FakeScanChecker ck;
        initChecker(ck);
        ck.scanReturn.taken(2, &pages[1]);
        ck.shownSlot = 1;
        ck.pendingSlot = 0;
        ck.vig0ActiveIova = ck.directSlots[1].iova;
        const char *why = ck.retireAndCheck(2);
        assert(why != nullptr && std::strstr(why, "pendingSlot") != nullptr);
        assert(ck.scanTotals[2] == 1);
    }

    // Fault 4: premature retire while stagedSlot holds A.
    {
        FakeScanChecker ck;
        initChecker(ck);
        ck.scanReturn.taken(2, &pages[1]);
        ck.shownSlot = 1;
        ck.pendingSlot = -1;
        ck.stagedSlot = 0;
        ck.vig0ActiveIova = ck.directSlots[1].iova;
        const char *why = ck.retireAndCheck(2);
        assert(why != nullptr && std::strstr(why, "stagedSlot") != nullptr);
        assert(ck.scanTotals[2] == 1);
    }

    // Direct-to-boot blank swap hands page A back cleanly when directBoot == true and shownSlot == -1.
    {
        FakeScanChecker ck;
        initChecker(ck);
        ck.scanReturn.taken(2, &FakeScanChecker::scanBlank);
        ck.directBoot = true;
        ck.shownSlot = -1;
        ck.pendingSlot = -1;
        ck.stagedSlot = -1;
        assert(ck.retireAndCheck(2) == nullptr);
        assert(ck.scanTotals[0] == 1 && ck.scanTotals[1] == 1 && ck.scanTotals[2] == 0);
        // Subsequent direct swap after blank does not count &scanBlank as a surface hand-back.
        ck.scanReturn.taken(3, &pages[1]);
        ck.directBoot = false;
        ck.shownSlot = 1;
        ck.vig0ActiveIova = ck.directSlots[1].iova;
        assert(ck.retireAndCheck(3) == nullptr);
        assert(ck.scanTotals[0] == 1 && ck.scanTotals[1] == 1 && ck.scanTotals[2] == 0);
    }

    // M-new-8: Out-of-order delayed confirmed retirement (seq A < seq B after B retired)
    // must keep lastShown() == page B, never return live page B, and report 0 overlaps.
    {
        FakeScanChecker ck;
        for (unsigned i = 0; i < 3; ++i)
            ck.directSlots[i] = {&pages[i], 0x30000000u + i * 0x01000000u};
        ck.directBoot = false;
        // Frame A displays page 0, confirms, fails activation (not yet retired).
        ck.scanReturn.taken(1, &pages[0]);
        ck.shownSlot = 0;
        ck.vig0ActiveIova = ck.directSlots[0].iova;
        // Priority frame B displays page 1, confirms, and retires first.
        ck.scanReturn.taken(2, &pages[1]);
        ck.shownSlot = 1;
        ck.vig0ActiveIova = ck.directSlots[1].iova;
        assert(ck.retireAndCheck(2) == nullptr);
        assert(ck.scanReturn.lastShown() == &pages[1]);
        // Delayed confirmed frame A (seq 1 < lastSeq 2) now retires:
        // peekRetired and retired return superseded page 0 (NOT live page 1), lastShown stays page 1, 0 overlaps.
        assert(ck.scanReturn.peekRetired(1) == &pages[0]);
        assert(ck.retireAndCheck(1) == nullptr);
        assert(ck.scanReturn.lastShown() == &pages[1]);
        assert(ck.scanReturn.back(&pages[0]) && !ck.scanReturn.back(&pages[1]));
        assert(ck.scanTotals[2] == 0);
        // Frame C displays page 2 and retires: hands back page 1 cleanly!
        ck.scanReturn.taken(3, &pages[2]);
        ck.shownSlot = 2;
        ck.vig0ActiveIova = ck.directSlots[2].iova;
        assert(ck.scanReturn.peekRetired(3) == &pages[1]);
        assert(ck.retireAndCheck(3) == nullptr);
        assert(ck.scanReturn.lastShown() == &pages[2]);
        assert(ck.scanReturn.back(&pages[1]) && ck.scanTotals[2] == 0);

        // Same-page out-of-order retirement (A and B both displayed page 0) returns nullptr, keeps lastShown == page 0.
        native_display::ScanReturn sr;
        sr.taken(1, &pages[0]);
        sr.taken(2, &pages[0]);
        assert(sr.retired(2) == nullptr && sr.lastShown() == &pages[0]);
        assert(sr.peekRetired(1) == nullptr);
        assert(sr.retired(1) == nullptr && sr.lastShown() == &pages[0] && !sr.back(&pages[0]));

        // Re-taken superseded page (A=page0, B=page1 retires, C=page0 in flight) returns nullptr on A's delayed retire.
        sr.reset();
        sr.taken(1, &pages[0]);
        sr.taken(2, &pages[1]);
        assert(sr.retired(2) == nullptr && sr.lastShown() == &pages[1]);
        sr.taken(3, &pages[0]);
        assert(sr.peekRetired(1) == nullptr);
        assert(sr.retired(1) == nullptr && sr.lastShown() == &pages[1] && !sr.back(&pages[0]));

        // m1: Repeated-page delayed retirement MUST NOT double-return P even after P is
        // forgotten/re-taken and retired across intervening rotations while A's slot stays live:
        sr.reset();
        int extra[10] = {10, 11, 12, 13, 14, 15, 16, 17, 18, 19};
        sr.taken(1, &pages[0]); // A takes P (slot 0, delayed)
        sr.taken(2, &pages[0]); // B takes P (slot 1, marks slot 0 superseded)
        assert(sr.retired(2) == nullptr && sr.lastShown() == &pages[0]);
        sr.taken(3, &pages[1]); // C takes Q (slot 2)
        assert(sr.retired(3) == &pages[0] && sr.lastShown() == &pages[1] && sr.back(&pages[0]));
        // Re-taking P forgets P from backPages (`!sr.back(&pages[0])`), then Q/extra rotations advance;
        // slot 0 remains superseded across all 5 remaining takenPages slots -> A MUST return nullptr!
        sr.taken(4, &pages[0]);
        assert(!sr.back(&pages[0]));
        assert(sr.retired(4) == &pages[1] && sr.lastShown() == &pages[0]);
        for (unsigned k = 0; k < 4; ++k) {
            sr.taken(5 + k, &extra[k]);
            (void)sr.retired(5 + k);
        }
        assert(sr.peekRetired(1) == nullptr);
        assert(sr.retired(1) == nullptr && sr.lastShown() == &extra[3]);

        // m1: Wrap-safe sequence ordering across UINT64_MAX -> 1 (skipping reserved 0):
        sr.reset();
        const uint64_t sMax = UINT64_MAX;
        sr.taken(sMax, &pages[0]); // delayed A at UINT64_MAX
        sr.taken(1u, &pages[1]);   // newer B at 1 (wrapped past 0)
        assert(sr.retired(1u) == nullptr && sr.lastShown() == &pages[1]);
        // Delayed retirement of sMax after lastSeq == 1 MUST enter delayed branch, keep lastShown == &pages[1],
        // and hand back &pages[0] (NOT &pages[1])!
        assert(sr.peekRetired(sMax) == &pages[0]);
        assert(sr.retired(sMax) == &pages[0] && sr.lastShown() == &pages[1]);
        assert(sr.back(&pages[0]) && !sr.back(&pages[1]));
        // Subsequent newer swap seq=2 hands back &pages[1] cleanly!
        sr.taken(2u, &pages[2]);
        assert(sr.retired(2u) == &pages[1] && sr.lastShown() == &pages[2]);
    }
}

}  // namespace

int main()
{
    testCoreSemantics();
    testThreePageRotationZeroOverlaps();
    testPrematureRetireFaultInjection();
    std::puts("PASS test_scan_return: ScanReturn semantics, 200-frame 3-page rotation (ovl=0), 4 fault injections (VIG0/shown/pending/staged), blank hand-back");
    return 0;
}
