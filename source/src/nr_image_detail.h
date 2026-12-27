#pragma once
#include "nr_post.h"

// SDR stills only. Perceptual distances guide the filters, but the stack keeps
// full-resolution float data. Nothing here runs on ordinary or video jobs.
namespace NrImageDetail {
using NrPost::Rgb;
enum class Pass { Denoise, LightGuard, Edges };

struct Sample {
    Rgb value;
    float guide;
};

inline Rgb Perceptual(const float* rgb) {
    // A small toe keeps black pixels well conditioned.
    return {std::sqrt(std::max(0.f, rgb[0]) + .001f),
            std::sqrt(std::max(0.f, rgb[1]) + .001f),
            std::sqrt(std::max(0.f, rgb[2]) + .001f)};
}

// Median absolute diagonal Haar response, in perceptual luma. Flat ramps
// cancel, and isolated outlines have little influence on the median. Sample
// at odd strides so we don't always hit the same position in a JPEG block.
inline float NoiseLevel(const std::vector<float>& pixels, int w, int h) {
    std::array<unsigned, 33> hist{};
    unsigned count = 0;
    const int stepX = (w / 256) | 1, stepY = (h / 256) | 1;
    const auto yAt = [&](size_t i) { return NrPost::Luma(Perceptual(&pixels[i])); };
    const size_t row = size_t(w) * 4;
    for (int y = 0; y + 1 < h; y += stepY) for (int x = 0; x + 1 < w; x += stepX) {
        const size_t i = size_t(y)*row + 4*x;
        if (pixels[i+3] <= 0 || pixels[i+7] <= 0 ||
            pixels[i+row+3] <= 0 || pixels[i+row+7] <= 0) continue;
        const float d = yAt(i) - yAt(i+4) - yAt(i+row) + yAt(i+row+4);
        // Divide by two for the four samples, then MAD to sigma (1.4826).
        ++hist[static_cast<unsigned>(std::min(32.f, .5f + std::abs(d)*.7413f*1020))];
        ++count;
    }
    unsigned seen = 0;
    for (unsigned i = 0; i < hist.size(); ++i) {
        seen += hist[i];
        if (seen > count/2) return i/1020.f;
    }
    return 0;
}

// Keep only the rows touched by the next 5x5 neighborhood. Read each source
// pixel once before its row can be modified, including at clamped borders.
template<Pass Mode>
inline void Filter(const std::vector<float>& input, std::vector<float>& output,
                   int w, int h, float amount, const NrPostSettings& post) {
    if (amount <= 0 || w <= 0 || h <= 0) return;
    constexpr bool clean = Mode == Pass::Denoise;
    constexpr int radius = Mode == Pass::LightGuard ? 3 : 2;
    constexpr int rows = 2 * radius + 1;
    constexpr int offset[] = {-radius, -1, 0, 1, radius};
    constexpr float kernel[] = {1, 2, 3, 2, 1};
    std::vector<Sample> ring(static_cast<size_t>(w) * rows);
    const float noise = clean ? std::max(0.f, NoiseLevel(input, w, h) - .006f) : 0;
    const float range = clean ? .018f + (.055f + 2.6f * noise) * amount : .12f;
    const float noiseFloor = 3 * noise * noise * amount;
    const float invRange2 = 1 / (range * range);
    int next = 0;
    for (int y = 0; y < h; ++y) {
        for (; next <= std::min(h - 1, y + radius); ++next) {
            Sample* row = ring.data() + (next % rows) * w;
            for (int x = 0; x < w; ++x) {
                const size_t i = (static_cast<size_t>(next) * w + x) * 4;
                if constexpr (Mode == Pass::Edges) {
                    const Rgb rgb{output[i], output[i+1], output[i+2]};
                    row[x].guide = std::sqrt(std::max(0.f, NrPost::Luma(rgb)) + .001f);
                } else {
                    const auto src = Perceptual(&input[i]);
                    row[x] = {src, NrPost::Luma(src)};
                    if constexpr (Mode == Pass::LightGuard) {
                        const auto enhanced = Perceptual(&output[i]);
                        for (int c = 0; c < 3; ++c) row[x].value[c] = enhanced[c] - src[c];
                    }
                }
            }
        }
        const Sample* lines[5];
        const float* alpha[5];
        for (int j = 0; j < 5; ++j) {
            const int row = std::clamp(y + offset[j], 0, h - 1);
            lines[j] = ring.data() + (row % rows) * w;
            alpha[j] = input.data() + static_cast<size_t>(row) * w * 4 + 3;
        }
        for (int x = 0; x < w; ++x) {
            const size_t i = (static_cast<size_t>(y) * w + x) * 4;
            if (input[i + 3] <= 0) continue;
            const auto& center = lines[2][x];
            Rgb sum{};
            float weight = 0, lo = center.guide, hi = center.guide;
            for (int j = 0; j < 5; ++j) for (int k = 0; k < 5; ++k) {
                const int col = std::clamp(x + offset[k], 0, w - 1);
                const auto& p = lines[j][col];
                const float a = kernel[j] * kernel[k] * alpha[j][4 * col];
                if constexpr (Mode == Pass::Edges) {
                    if (a <= 0) continue;
                    lo = std::min(lo, p.guide);
                    hi = std::max(hi, p.guide);
                    sum[0] += a * p.guide;
                    weight += a;
                    continue;
                }
                const float dy = p.guide - center.guide;
                float dist = dy * dy;
                if constexpr (clean) {
                    // Also separate edges with similar brightness but different color.
                    for (int c = 0; c < 3; ++c) {
                        const float d = p.value[c] - center.value[c];
                        dist += .12f * d * d;
                    }
                    dist = std::max(0.f, dist - noiseFloor);
                }
                const float q = 1 + dist * invRange2;
                const float v = a / (q * q);
                for (int c = 0; c < 3; ++c) sum[c] += v * p.value[c];
                weight += v;
            }
            if (weight <= 0) continue;
            if constexpr (Mode == Pass::Edges) {
                // Increase contrast on existing shoulders of an edge. Never
                // cross local extrema, boost flat grain, or recolor the edge.
                const float g = center.guide, d = g - sum[0] / weight;
                const float room = d > 0 ? hi - g : g - lo;
                const float limit = std::min(.045f, .6f * room);
                const float y0 = g * g - .001f;
                if (limit <= 0 || y0 <= .001f || std::abs(d) <= .002f) continue;
                const Rgb src{input[i], input[i+1], input[i+2]};
                const float strength = amount * NrPost::Smooth(.03f, .12f, hi-lo)
                    * (1 - NrPost::ProtectWeight(src, x, y, w, h, post));
                const float diff = strength * std::min(limit, 1.6f*(std::abs(d) - .002f));
                const float target = g + std::copysign(diff, d);
                const float gain = (target * target - .001f) / y0;
                for (int c = 0; c < 3; ++c) output[i+c] *= gain;
            } else if constexpr (clean) {
                const Rgb src{input[i], input[i+1], input[i+2]};
                const float blend = amount * (1 - NrPost::ProtectWeight(src, x, y, w, h, post));
                if (blend <= 0) continue;
                for (int c = 0; c < 3; ++c) {
                    const float avg = sum[c] / weight;
                    output[i+c] += blend * (std::max(0.f, avg * avg - .001f) - src[c]);
                }
            } else {
                // Project the local color shift onto this pixel's *actual*
                // correction. One bounded coefficient for all channels can only
                // reduce it, never invert it, overshoot or unprotect a pixel.
                float dot = 0, magnitude = 0;
                for (int c = 0; c < 3; ++c) {
                    dot += center.value[c] * sum[c];
                    magnitude += center.value[c] * center.value[c];
                }
                if (dot <= 0 || magnitude <= 0) continue;
                const float restore = amount * NrPost::Clamp01(dot / (weight * magnitude));
                for (int c = 0; c < 3; ++c)
                    output[i+c] += restore * (input[i+c] - output[i+c]);
            }
        }
    }
}
} // namespace NrImageDetail
