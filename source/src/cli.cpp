#include "cli.h"

#include "dlss.h"  // ParsePreset for --nr-sr-preset

#include <algorithm>
#include <cmath>

void PrintUsage() {
    printf(
        "video2dlssnr - DLSS Super Resolution for still images\n"
        "\n"
        "Usage: video2dlssnr --in <image> [options]\n"
        "\n"
        "  --in <file>          Source image (PNG/JPG/BMP/TGA). Treated as ground truth.\n"
        "  --out <dir>          Output directory (default: out)\n"
        "  --quality <list>     Comma list of quality modes (default: quality)\n"
        "                       dlaa, ultraquality, quality, balanced, performance,\n"
        "                       ultraperformance, or 'all'\n"
        "  --preset <list>      Comma list of presets A..O or 'default' (default: default,J,K)\n"
        "                       'all' expands to default,E,F,J,K,L,M\n"
        "  --frames <n>         Accumulation passes per run (default: 32)\n"
        "  --phases <n>         Jitter sequence length (default: 8 * upscale^2)\n"
        "  --filter <mode>      Downsample filter: point, bilinear, tent, lanczos\n"
        "                       (default: point). Point is the faithful emulation of\n"
        "                       1-sample-per-pixel rasterisation and reconstructs far\n"
        "                       better; the wider kernels pre-filter away the subpixel\n"
        "                       detail DLSS needs, and exist for comparison.\n"
        "  --jitter-sign <s>    auto, ++, +-, -+, -- (default: auto, probes for the best)\n"
        "  --hdr                Feed linear colour and set the DLSS IsHDR flag\n"
        "  --filter-space <s>   linear (default) or display. Linear is what a real\n"
        "                       renderer does; on high-contrast detail it correctly\n"
        "                       reads brighter than the source. Use display to keep\n"
        "                       the source's own sRGB levels.\n"
        "  --no-auto-exposure   Supply a constant exposure texture instead. Only has\n"
        "                       an effect together with --hdr.\n"
        "  --alpha              Enable DLSS alpha upscaling\n"
        "  --depth <v>          Constant depth written to the depth input (default: 0.5)\n"
        "  --png16              Write 16-bit PNGs instead of 8-bit\n"
        "  --save-lr            Also write the final low-res input frame per run\n"
        "  --no-diff            Skip the <name>_diff.png error map (written by default)\n"
        "  --diff-gain <f>      Error-map amplification (default: 8)\n"
        "  --metrics-only       Measure but write no images. For batch sweeps, where\n"
        "                       4K PNGs would cost gigabytes.\n"
        "  --dll-dir <dir>      Directory to load nvngx_dlss.dll from\n"
        "  --adapter <i>        DXGI adapter index (default: highest performance)\n"
        "  --debug-layer        Enable the D3D12 debug layer\n"
        "  --json <file>        Write results as JSON (default: <out>/results.json)\n"
        "\n"
        " DLSS Neural Rendering (NGX feature 18, undocumented):\n"
        "  --probe-nr           Try to create the NR feature and exit. Needs no image.\n"
        "  --nr-in <WxH>        Probe input size (default: 1920x1080)\n"
        "  --nr-out <WxH>       Probe output size (default: 3840x2160)\n"
        "  --nr-preset <n>      DLSSNR render preset hint (default: 0)\n"
        "  --nr-image-layer <csv>  --nr-run only, repeat 1..5 times in processing order\n"
        "                       preset,style,intensity,local_structure,local_tone,global_tone,\n"
        "                       skin,detail,color,render_scale,protect_skin,protect_highlights,edge_aware\n"
        "                       SDR stills may append ,light_guard,denoise,edge_restore (all 0..1)\n"
        "  --nr-layer-previews  write PNGs before each image layer if different from source\n"
        "  --nr-video-layer <csv>  --nr-video only, repeat 2..5 times. As above plus stability\n"
        "  --nr-pixel-format <s> rgba (default) or rgba64le; same raw video input/output\n"
        "  --nr-transfer <s>    sdr (default), pq, hlg; HDR uses a fixed SDR NR proxy\n"
        "  --nr-primaries <s>   auto (HDR BT.2020), bt709, bt2020 or smpte432 (P3-D65)\n"
        "  --nr-stability <f>   Temporal signed-correction stability, 0..1 (default 0)\n"
        "  --nr-protect <rect>  Preserve original in normalized x,y,width,height region\n"
        "  --nr-protect-skin <f> Color-based skin protection, 0..1 (default 0)\n"
        "  --nr-protect-highlights <f> Highlight protection, 0..1 (default 0)\n"
        "  --nr-protect-subtitles <0|1> Protect light burned-in subtitles in lower video (default 0)\n"
        "  --nr-edge-aware <0|1> Guided log-gain reconstruction for reduced SDR inference (default 0)\n"
        "  --nr-render-scale <f> NR working scale, .5..1; output geometry is unchanged\n"
        "  --nr-fps <f>         Media rate for stability response (default 30)\n"
        "  --nr-cache-dir <dir> Save bounded image NR stages for later recomposition\n"
        "  --nr-recompose <file> Compose a cached stage without initializing a GPU\n"
        "  --nr-capabilities    Print this renderer's protocol/capabilities as JSON\n"
        "\n"
        "  -v, --verbose        Verbose logging, including NGX messages\n"
        "  -h, --help           This message\n");
}

static void ParseSize(const std::string& v, unsigned* w, unsigned* h) {
    const size_t x = v.find_first_of("xX*");
    if (x == std::string::npos) throw ToolError("expected WxH, got '" + v + "'");
    try {
        *w = static_cast<unsigned>(std::stoul(v.substr(0, x)));
        *h = static_cast<unsigned>(std::stoul(v.substr(x + 1)));
    } catch (const std::exception&) {
        throw ToolError("expected WxH, got '" + v + "'");
    }
    if (*w == 0 || *h == 0) throw ToolError("size must be non-zero: '" + v + "'");
}

std::vector<std::string> SplitList(const std::string& s) {
    std::vector<std::string> out;
    std::string cur;
    for (char c : s) {
        if (c == ',' || c == ';') {
            if (!cur.empty()) out.push_back(cur);
            cur.clear();
        } else {
            cur += c;
        }
    }
    if (!cur.empty()) out.push_back(cur);
    return out;
}

Options ParseArgs(int argc, char** argv, bool* wantHelp) {
    Options o;
    *wantHelp = false;

    auto need = [&](int& i, const char* flag) -> std::string {
        if (i + 1 >= argc) throw ToolError(std::string("missing value after ") + flag);
        return argv[++i];
    };
    auto toInt = [](const std::string& v, const char* flag) {
        try {
            size_t used = 0;
            const int n = std::stoi(v, &used);
            if (used != v.size()) throw std::invalid_argument("trailing");
            return n;
        } catch (const std::exception&) {
            throw ToolError(std::string(flag) + " expects an integer, got '" + v + "'");
        }
    };
    auto toFloat = [](const std::string& v, const char* flag) {
        try {
            size_t used = 0;
            const float f = std::stof(v, &used);
            if (used != v.size() || !std::isfinite(f)) throw std::invalid_argument("not finite or trailing");
            return f;
        } catch (const std::exception&) {
            throw ToolError(std::string(flag) + " expects a number, got '" + v + "'");
        }
    };

    for (int i = 1; i < argc; ++i) {
        const std::string a = argv[i];
        if (a == "-h" || a == "--help") {
            *wantHelp = true;
            return o;
        } else if (a == "--in") {
            o.input = need(i, "--in");
        } else if (a == "--out") {
            o.outDir = need(i, "--out");
        } else if (a == "--quality") {
            o.qualities = SplitList(need(i, "--quality"));
        } else if (a == "--preset") {
            o.presets = SplitList(need(i, "--preset"));
        } else if (a == "--frames") {
            o.frames = toInt(need(i, "--frames"), "--frames");
        } else if (a == "--phases") {
            o.phases = toInt(need(i, "--phases"), "--phases");
        } else if (a == "--filter") {
            const std::string v = need(i, "--filter");
            if (!ParseDownFilter(v, &o.filter)) throw ToolError("unknown filter '" + v + "'");
        } else if (a == "--jitter-sign") {
            o.jitterSign = need(i, "--jitter-sign");
        } else if (a == "--hdr") {
            o.hdr = true;
        } else if (a == "--filter-space") {
            const std::string v = need(i, "--filter-space");
            if (v == "display") {
                o.displaySpace = true;
            } else if (v == "linear") {
                o.displaySpace = false;
            } else {
                throw ToolError("--filter-space must be linear or display");
            }
        } else if (a == "--no-auto-exposure") {
            o.autoExposure = false;
        } else if (a == "--alpha") {
            o.alphaUpscaling = true;
        } else if (a == "--depth") {
            o.depthValue = toFloat(need(i, "--depth"), "--depth");
        } else if (a == "--png16") {
            o.png16 = true;
        } else if (a == "--save-lr") {
            o.saveLowRes = true;
        } else if (a == "--no-diff") {
            o.saveDiff = false;
        } else if (a == "--metrics-only") {
            o.metricsOnly = true;
            o.saveDiff = false;
        } else if (a == "--diff-gain") {
            o.diffGain = toFloat(need(i, "--diff-gain"), "--diff-gain");
        } else if (a == "--dll-dir") {
            o.dllDir = need(i, "--dll-dir");
        } else if (a == "--adapter") {
            o.adapter = toInt(need(i, "--adapter"), "--adapter");
        } else if (a == "--debug-layer") {
            o.debugLayer = true;
        } else if (a == "--json") {
            o.jsonPath = need(i, "--json");
        } else if (a == "--probe-nr") {
            o.probeNr = true;
        } else if (a == "--probe-sl") {
            o.probeSl = true;
        } else if (a == "--nr-run") {
            o.nrRun = true;
        } else if (a == "--nr-layer-previews") {
            o.nrLayerPreviews = true;
        } else if (a == "--nr-image-layer" || a == "--nr-video-layer") {
            const bool video = a == "--nr-video-layer";
            const auto flag = video ? "--nr-video-layer" : "--nr-image-layer";
            auto& target = video ? o.nrVideoLayers : o.nrImageLayers;
            if (target.size() >= 5) throw ToolError("at most five NR layers");
            const auto csv = need(i, flag);
            const auto fields = SplitList(csv);
            const bool stillFilters = !video && fields.size() == 16;
            const int count = video ? 14 : (stillFilters ? 16 : 13);
            if (fields.size() != count || std::count(csv.begin(), csv.end(), ',') != count - 1 ||
                csv.find(';') != std::string::npos)
                throw ToolError(a + " requires " + (video ? "14" : "13 or 16") + " comma-separated values");
            auto integer = [&](int k, int minValue, int maxValue) {
                const int v = toInt(fields[k], flag);
                if (v < minValue || v > maxValue) throw ToolError("invalid NR preset, style or edge flag");
                return static_cast<unsigned>(v);
            };
            auto number = [&](int k, float low, float high) {
                const float v = toFloat(fields[k], flag);
                if (v < low || v > high) throw ToolError(a + " field " +
                                                        std::to_string(k + 1) + " out of range");
                return v;
            };
            NrImageLayer layer;
            layer.model.preset = integer(0, 1, 3);
            layer.model.style = integer(1, 0, 2);
            layer.model.intensity = number(2, 0, 2);
            layer.model.localStructure = number(3, 0, 2);
            layer.model.localTone = number(4, 0, 2);
            layer.model.globalTone = number(5, 0, 2);
            layer.model.skinStructure = number(6, 0, 2);
            layer.detail = number(7, 0, 2);
            layer.colour = number(8, 0, 1);
            layer.post.renderScale = number(9, .5f, 1);
            layer.post.protectSkin = number(10, 0, 1);
            layer.post.protectHighlights = number(11, 0, 1);
            layer.post.edgeAware = integer(12, 0, 1) != 0;
            if (video) layer.post.stability = number(13, 0, 1);
            if (stillFilters) {
                layer.lightGuard = number(13, 0, 1);
                layer.denoise = number(14, 0, 1);
                layer.edgeRestore = number(15, 0, 1);
            }
            target.push_back(layer);
        } else if (a == "--nr-video") {
            o.nrVideo = true;
        } else if (a == "--nr-capabilities") {
            o.nrCapabilities = true;
        } else if (a == "--nr-intensity") {
            o.nrIntensity = toFloat(need(i, "--nr-intensity"), "--nr-intensity");
        } else if (a == "--nr-style") {
            o.nrStyle = static_cast<unsigned>(toInt(need(i, "--nr-style"), "--nr-style"));
        } else if (a == "--nr-local-structure") {
            o.nrLocalStructure = toFloat(need(i, "--nr-local-structure"), "--nr-local-structure");
        } else if (a == "--nr-local-tone") {
            o.nrLocalTone = toFloat(need(i, "--nr-local-tone"), "--nr-local-tone");
        } else if (a == "--nr-skin") {
            o.nrSkin = toFloat(need(i, "--nr-skin"), "--nr-skin");
        } else if (a == "--nr-global-tone") {
            o.nrGlobalTone = toFloat(need(i, "--nr-global-tone"), "--nr-global-tone");
        } else if (a == "--nr-auto-mask") {
            o.nrAutoMask = true;
        } else if (a == "--nr-ui-correction") {
            o.nrUiCorrection = toInt(need(i, "--nr-ui-correction"), "--nr-ui-correction") != 0;
        } else if (a == "--nr-detail") {
            o.nrDetail = toFloat(need(i, "--nr-detail"), "--nr-detail");
        } else if (a == "--nr-color" || a == "--nr-colour") {
            o.nrColour = toFloat(need(i, "--nr-color"), "--nr-color");
        } else if (a == "--nr-hdr") {
            o.nrHdr = true;
        } else if (a == "--nr-pixel-format") {
            o.nrPost.pixelFormat = need(i,"--nr-pixel-format");
        } else if (a == "--nr-transfer") {
            o.nrPost.transfer = need(i,"--nr-transfer");
        } else if (a == "--nr-primaries") {
            o.nrPost.primaries = need(i,"--nr-primaries");
        } else if (a == "--nr-stability") {
            o.nrPost.stability = toFloat(need(i,"--nr-stability"),"--nr-stability");
        } else if (a == "--nr-protect" || a == "--nr-protect-region") {
            const auto rect = SplitList(need(i,"--nr-protect"));
            if(rect.size()!=4)throw ToolError("--nr-protect expects x,y,width,height");
            for(int c=0;c<4;++c)o.nrPost.protect[c]=toFloat(rect[c],"--nr-protect");
        } else if (a == "--nr-protect-skin") {
            o.nrPost.protectSkin=toFloat(need(i,"--nr-protect-skin"),"--nr-protect-skin");
        } else if (a == "--nr-protect-highlights") {
            o.nrPost.protectHighlights=toFloat(need(i,"--nr-protect-highlights"),"--nr-protect-highlights");
        } else if (a == "--nr-edge-aware" || a == "--nr-protect-subtitles") {
            const auto flag=need(i,a.c_str());
            if(flag!="0" && flag!="1")throw ToolError(a+" must be 0 or 1");
            if(a=="--nr-edge-aware")o.nrPost.edgeAware=flag=="1";
            else o.nrPost.protectSubtitles=flag=="1";
        } else if (a == "--nr-render-scale") {
            o.nrPost.renderScale=toFloat(need(i,"--nr-render-scale"),"--nr-render-scale");
        } else if (a == "--nr-fps") {
            o.nrPost.fps=toFloat(need(i,"--nr-fps"),"--nr-fps");
        } else if (a == "--nr-cache-dir") {
            o.nrCacheDir=need(i,"--nr-cache-dir");
            o.nrPost.cacheDir=o.nrCacheDir;
        } else if (a == "--nr-cache-key") {
            o.nrPost.cacheKey=need(i,"--nr-cache-key");
        } else if (a == "--nr-cache-frames") {
            const int count=toInt(need(i,"--nr-cache-frames"),"--nr-cache-frames");
            if(count<1)throw ToolError("--nr-cache-frames must be positive");
            o.nrPost.cacheFrames=static_cast<uint32_t>(count);
        } else if (a == "--nr-recompose") {
            o.nrRecompose=need(i,"--nr-recompose");
        } else if (a == "--nr-diff") {
            o.nrDiff = true;
        } else if (a == "--nr-orig") {
            o.nrOrig = true;
        } else if (a == "--nr-motion") {
            o.nrMotion = toInt(need(i, "--nr-motion"), "--nr-motion") != 0;
        } else if (a == "--nr-sr-preset") {
            if (!ParsePreset(need(i, "--nr-sr-preset"), &o.nrSrPreset))
                throw ToolError("--nr-sr-preset must be default or a letter A..O");
        } else if (a == "--nr-motion-vis") {
            o.nrMotionVis = true;
        } else if (a == "--nr-motion-engine") {
            const std::string e = need(i, "--nr-motion-engine");
            if (e == "auto") o.nrMotionEngine = 0;
            else if (e == "nvof") o.nrMotionEngine = 1;
            else if (e == "lk") o.nrMotionEngine = 2;
            else if (e == "nvof-fast") o.nrMotionEngine = 3;
            else throw ToolError("--nr-motion-engine must be auto, nvof, nvof-fast or lk");
        } else if (a == "--nr-scale") {
            o.nrScale = toFloat(need(i, "--nr-scale"), "--nr-scale");
        } else if (a == "--nr-width") {
            o.nrTargetW = static_cast<unsigned>(toInt(need(i, "--nr-width"), "--nr-width"));
        } else if (a == "--nr-height") {
            o.nrTargetH = static_cast<unsigned>(toInt(need(i, "--nr-height"), "--nr-height"));
        } else if (a == "--sl-feature") {
            o.slFeature = static_cast<unsigned>(toInt(need(i, "--sl-feature"), "--sl-feature"));
        } else if (a == "--nr-in") {
            ParseSize(need(i, "--nr-in"), &o.nrInW, &o.nrInH);
        } else if (a == "--nr-out") {
            ParseSize(need(i, "--nr-out"), &o.nrOutW, &o.nrOutH);
        } else if (a == "--nr-preset") {
            o.nrPreset = static_cast<unsigned>(toInt(need(i, "--nr-preset"), "--nr-preset"));
        } else if (a == "-v" || a == "--verbose") {
            o.verbose = true;
        } else {
            throw ToolError("unknown argument '" + a + "' (try --help)");
        }
    }

    if(o.nrPost.pixelFormat!="rgba" && o.nrPost.pixelFormat!="rgba64le")throw ToolError("--nr-pixel-format must be rgba or rgba64le");
    if(o.nrPost.transfer!="sdr" && o.nrPost.transfer!="pq" && o.nrPost.transfer!="hlg")throw ToolError("--nr-transfer must be sdr, pq or hlg");
    if(o.nrPost.primaries!="auto" && o.nrPost.primaries!="bt709" && o.nrPost.primaries!="bt2020" && o.nrPost.primaries!="smpte432")throw ToolError("--nr-primaries must be auto, bt709, bt2020 or smpte432");
    auto unit=[](float v){return v>=0 && v<=1;};
    if(!unit(o.nrPost.stability)||!unit(o.nrPost.protectSkin)||!unit(o.nrPost.protectHighlights))
        throw ToolError("stability and protection strengths must be in 0..1");
    for(float v:o.nrPost.protect)if(!unit(v))throw ToolError("protection rectangle must be normalized");
    if(o.nrPost.protect[0]+o.nrPost.protect[2]>1.000001f || o.nrPost.protect[1]+o.nrPost.protect[3]>1.000001f)
        throw ToolError("protection rectangle is outside the image");
    if(o.nrPost.renderScale<.5f || o.nrPost.renderScale>1)throw ToolError("--nr-render-scale must be .5..1");
    if(o.nrPost.fps<=0 || o.nrPost.fps>1000)throw ToolError("--nr-fps must be positive and <=1000");
    if(o.nrPost.cacheKey.size()>256)throw ToolError("--nr-cache-key is too long");
    if(o.nrHdr)o.nrPost.edgeAware=false;
    if (!o.nrImageLayers.empty() && (!o.nrRun || o.probeNr || o.probeSl || o.nrVideo ||
                                      o.nrCapabilities || !o.nrRecompose.empty()))
        throw ToolError("--nr-image-layer requires --nr-run");
    if (o.nrLayerPreviews && o.nrImageLayers.size() < 2)
        throw ToolError("--nr-layer-previews requires 2-5 image layers");
    if (!o.nrVideoLayers.empty() && (o.nrVideoLayers.size() < 2 || !o.nrVideo || o.nrRun ||
        o.nrMotionVis || o.nrPost.protectSubtitles || !o.nrPost.cacheDir.empty() ||
        o.nrPost.pixelFormat != "rgba64le" || !o.nrRecompose.empty() || o.probeNr || o.probeSl))
        throw ToolError("resident NR needs 2-5 raw rgba64le video layers without cache, subtitles or visualization");
    for (auto& layer : o.nrVideoLayers.empty() ? o.nrImageLayers : o.nrVideoLayers) {
        if ((o.nrHdr || o.nrPost.transfer != "sdr") && (layer.lightGuard || layer.denoise || layer.edgeRestore))
            throw ToolError("image filters require an SDR still");
        if (!o.nrVideoLayers.empty() && layer.detail == 0)
            throw ToolError("zero blend requires serial processing");
        layer.post.pixelFormat = o.nrPost.pixelFormat;
        layer.post.fps = o.nrPost.fps;
        layer.model.autoMask = o.nrAutoMask;
        layer.model.uiCorrection = o.nrUiCorrection;
        layer.post.protect = o.nrPost.protect;
        layer.post.primaries = o.nrPost.primaries;
        layer.post.transfer = o.nrPost.transfer;
        if (o.nrHdr) layer.post.edgeAware = false;
    }
    if(o.nrPost.protectSubtitles&&!o.nrVideo)throw ToolError("--nr-protect-subtitles requires --nr-video");
    if(o.nrVideo&&!o.nrPost.cacheDir.empty()&&(!o.nrPost.cacheFrames||o.nrPost.cacheKey.empty()))
        throw ToolError("video NR cache requires --nr-cache-frames and --nr-cache-key");
    if(o.nrPost.transfer!="sdr" && o.nrPost.pixelFormat!="rgba64le")throw ToolError("HDR requires --nr-pixel-format rgba64le");
    if(o.nrInW>16384 || o.nrInH>16384 || static_cast<uint64_t>(o.nrInW)*o.nrInH>100000000)
        throw ToolError("video input geometry exceeds the supported resource budget");
    if (o.probeNr || o.probeSl || o.nrVideo || o.nrCapabilities || !o.nrRecompose.empty()) return o;  // these need no --in image
    if (o.input.empty()) throw ToolError("--in is required (try --help)");
    if (o.frames < 1) throw ToolError("--frames must be at least 1");
    if (o.phases < 0) throw ToolError("--phases must not be negative");
    if (o.diffGain <= 0.0f) throw ToolError("--diff-gain must be positive");
    if (o.qualities.empty()) throw ToolError("--quality needs at least one mode");
    if (o.presets.empty()) throw ToolError("--preset needs at least one preset");
    if (o.hdr && o.displaySpace) {
        throw ToolError("--hdr and --filter-space display are mutually exclusive: HDR mode "
                        "requires linear colour");
    }
    if (o.jitterSign != "auto") {
        JitterSign probe;
        if (!ParseJitterSign(o.jitterSign, &probe)) {
            throw ToolError("--jitter-sign must be auto, ++, +-, -+ or --");
        }
    }
    return o;
}

double Halton(int index, int base) {
    double f = 1.0, r = 0.0;
    while (index > 0) {
        f /= base;
        r += f * (index % base);
        index /= base;
    }
    return r;
}

bool ParseJitterSign(const std::string& s, JitterSign* out) {
    if (s.size() != 2) return false;
    if ((s[0] != '+' && s[0] != '-') || (s[1] != '+' && s[1] != '-')) return false;
    out->x = (s[0] == '+') ? 1.0f : -1.0f;
    out->y = (s[1] == '+') ? 1.0f : -1.0f;
    out->name = s;
    return true;
}

int JitterPhaseCount(int sourceWidth, unsigned renderWidth, int overrideValue) {
    if (overrideValue > 0) return overrideValue;
    if (renderWidth == 0) return 8;
    const double scale = static_cast<double>(sourceWidth) / static_cast<double>(renderWidth);
    return std::max(8, static_cast<int>(std::lround(8.0 * scale * scale)));
}
