// SPDX-License-Identifier: BSD-2-Clause-Patent
// Ported from ios-on-switch-lmao SwitchScanReturn.h: tracks Core Animation pages as direct scanout gives them back,
// verifying that the display never scans (or holds pending/staged) a page Core Animation has reclaimed.
// IOMFBDisplay::can_update_ gives page A back once the swap after the one that showed A completes, so a retiring swap
// showing page B gives back the page the previous retiring swap showed (A); A belongs to Core Animation until a later
// swap takes it again. A swap that leaves direct scanout alone (kUnchanged) gives nothing back, and one whose page is
// unknown (kUnknown) forgets the last page so the check may miss a hand-back but never invents one.
#pragma once
#include <stdint.h>

namespace native_display {

class ScanReturn {
public:
    static constexpr unsigned kTaken = 8, kBack = 8;
    static inline const char unchanged = 0;
    static constexpr const void *kUnchanged = &unchanged;
    static constexpr const void *kUnknown = nullptr;

    void reset()
    {
        for (TakenPage &slot : takenPages)
            slot = {};
        for (const void *&p : backPages)
            p = nullptr;
        last = nullptr;
        lastSeq = 0;
        nextTaken = 0;
        nextBack = 0;
    }

    // Swap seq was taken showing `page` on direct scanout (kUnchanged: leaves direct scanout alone).
    // Sequence 0 is reserved as an empty-slot sentinel; callers skip 0 on 64-bit wrap.
    void taken(uint64_t seq, const void *page)
    {
        if (seq && page && page != kUnchanged) {
            // A newer presentation taking the same page supersedes any older in-flight
            // hand-back obligation for that page so delayed retirement cannot double-return it.
            for (TakenPage &existing : takenPages) {
                if (existing.seq && existing.page == page && seqLess(existing.seq, seq))
                    existing.superseded = true;
            }
        }
        TakenPage &slot = takenPages[nextTaken++ % kTaken];
        slot = {seq, page, false};
        if (page != kUnchanged)
            forget(page);
    }

    // Swap seq retired: returns the page it hands back to Core Animation, or nullptr.
    // An out-of-order delayed retirement (seqLess(seq, lastSeq)) must never overwrite `last`
    // or hand back the newer page currently displayed on hardware; it only releases its own
    // page if distinct from `last`, not superseded by a newer presentation of the same page,
    // not already handed back, and not re-taken by a newer in-flight swap.
    const void *retired(uint64_t seq)
    {
        const void *page = kUnknown;
        bool superseded = false;
        for (TakenPage &slot : takenPages) {
            if (slot.seq == seq && seq) {
                page = slot.page;
                superseded = slot.superseded;
                slot = {};
            }
        }
        if (page == kUnchanged)
            return nullptr;
        if (seq && last && lastSeq && seqLess(seq, lastSeq)) {
            if (!page || page == last || superseded || back(page))
                return nullptr;
            for (const TakenPage &slot : takenPages)
                if (slot.seq && seqLess(seq, slot.seq) && slot.page == page)
                    return nullptr;
            backPages[nextBack++ % kBack] = page;
            return page;
        }
        const void *back = last && page && last != page ? last : nullptr;
        last = page;
        lastSeq = page ? (!lastSeq || seqLess(lastSeq, seq) ? seq : lastSeq) : 0;
        if (back)
            backPages[nextBack++ % kBack] = back;
        return back;
    }

    // Non-mutating check of which page retiring `seq` would hand back to Core Animation, or nullptr.
    const void *peekRetired(uint64_t seq) const
    {
        const void *page = kUnknown;
        bool superseded = false;
        for (const TakenPage &slot : takenPages) {
            if (slot.seq == seq && seq) {
                page = slot.page;
                superseded = slot.superseded;
            }
        }
        if (page == kUnchanged)
            return nullptr;
        if (seq && last && lastSeq && seqLess(seq, lastSeq)) {
            if (!page || page == last || superseded || back(page))
                return nullptr;
            for (const TakenPage &slot : takenPages)
                if (slot.seq && seqLess(seq, slot.seq) && slot.page == page)
                    return nullptr;
            return page;
        }
        return last && page && last != page ? last : nullptr;
    }

    // The page the last retiring swap showed (kUnknown when not known).
    const void *lastShown() const
    {
        return last;
    }

    bool back(const void *page) const
    {
        if (!page || page == kUnchanged)
            return false;
        for (const void *p : backPages)
            if (p == page)
                return true;
        return false;
    }

private:
    static constexpr bool seqLess(uint64_t a, uint64_t b)
    {
        return a != b && static_cast<int64_t>(a - b) < 0;
    }

    struct TakenPage {
        uint64_t seq = 0;
        const void *page = nullptr;
        bool superseded = false;
    };

    void forget(const void *page)
    {
        for (const void *&p : backPages)
            if (p == page)
                p = nullptr;
    }

    TakenPage takenPages[kTaken] = {};
    const void *backPages[kBack] = {};
    const void *last = nullptr;
    uint64_t lastSeq = 0;
    unsigned nextTaken = 0, nextBack = 0;
};

}  // namespace native_display
