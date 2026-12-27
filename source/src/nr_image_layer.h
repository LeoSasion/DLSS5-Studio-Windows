#pragma once

#include "nr_params.h"
#include "nr_post.h"

// One complete still-image pass. There is no implicit first pass in an explicit chain.
struct NrImageLayer {
    NrModelParams model{};
    float detail = 1, colour = 1;
    NrPostSettings post;
    float lightGuard = 0, denoise = 0, edgeRestore = 0;  // Optional SDR still filters.
};

// The forwarder latches these values at creation. Post settings are applied on
// the host and can change without rebuilding the network.
inline bool SameNrModel(const NrModelParams& a, const NrModelParams& b) {
    return a.preset == b.preset && a.style == b.style && a.intensity == b.intensity &&
           a.localStructure == b.localStructure && a.localTone == b.localTone &&
           a.globalTone == b.globalTone && a.skinStructure == b.skinStructure &&
           a.autoMask == b.autoMask && a.uiCorrection == b.uiCorrection;
}
