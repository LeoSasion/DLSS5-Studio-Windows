// One device and one NGX session. Each model has independent temporal state.
// Only the input frame and final packed frame cross the host/device boundary
// at full resolution. Scene cut detection reads a sparse RGB grid per edge.
namespace {
using StackClock = std::chrono::steady_clock;
double StackMs(StackClock::time_point start) {
    return std::chrono::duration<double, std::milli>(StackClock::now() - start).count();
}

void CheckStackBudget(GpuContext& gpu, unsigned w, unsigned h, const std::vector<NrImageLayer>& layers) {
    ComPtr<IDXGIFactory4> factory;
    ComPtr<IDXGIAdapter3> adapter;
    DXGI_QUERY_VIDEO_MEMORY_INFO info{};
    uint64_t freeBytes = static_cast<uint64_t>(gpu.AdapterVramMB()) << 20;
    if (SUCCEEDED(CreateDXGIFactory1(IID_PPV_ARGS(&factory))) &&
        SUCCEEDED(factory->EnumAdapterByLuid(gpu.Device()->GetAdapterLuid(), IID_PPV_ARGS(&adapter))) &&
        SUCCEEDED(adapter->QueryVideoMemoryInfo(0, DXGI_MEMORY_SEGMENT_GROUP_LOCAL, &info)) && info.Budget)
        freeBytes = info.Budget - std::min(info.Budget, info.CurrentUsage);
    // Include driver allocations and room for the input/output staging heaps.
    const double pixels = static_cast<double>(w)*h;
    double required = 512*1048576.0 + 56*pixels;
    for (const auto& layer : layers) {
        const double scale = layer.post.renderScale;
        required += 220*1048576.0 + pixels*(16 + scale*scale*(layer.post.stability > 0 ? 200 : 152));
    }
    LogInfo("NR resident stack: %zu passes, estimated %.0f MiB, local budget available %llu MiB",
            layers.size(), required/1048576, freeBytes>>20);
    if (required > freeBytes*.90) throw ToolError("insufficient local video memory for resident layers");
}

struct ResidentLayer {
    GpuContext& gpu;
    ForwarderApi& api;
    const NrImageLayer& params;
    const unsigned nw, nh;
    const int gw, gh;
    bool flowEnabled, useNvof=false;
    NvofFlow nvof;
    OpticalFlow flow;
    SceneHistory scenes;
    NrGpuPost post;
    GpuTexture color, depth, motion, zeroMotion, prediction;
    void* feature=nullptr;
    NVSDK_NGX_Parameter* paramsBlock=nullptr;
    uint64_t frames=0, resets=0;
    double initMs=0, wallMs=0, prepMs=0, flowMs=0, gpuNr=0, gpuPost=0, gpuMotion=0;

    ResidentLayer(GpuContext& g, ForwarderApi& fwd, const NrImageLayer& p,
                  unsigned w,unsigned h,bool intermediate,bool motionOn) :
        gpu(g), api(fwd), params(p),
        nw(std::max(1L,std::lround(w*p.post.renderScale))),
        nh(std::max(1L,std::lround(h*p.post.renderScale))),
        gw(std::max(1u,64*w/std::max(w,h))), gh(std::max(1u,64*h/std::max(w,h))),
        flowEnabled(motionOn || p.post.stability>0), post(g,w,h,nw,nh,p.post,intermediate) {}

    ~ResidentLayer() {
        if (feature) api.release(feature);
        if (paramsBlock) NVSDK_NGX_D3D12_DestroyParameters(paramsBlock);
        if (useNvof) nvof.Shutdown();
        else if (flowEnabled) flow.Shutdown();
    }
    void Init(const std::wstring& snippet,const std::wstring& dataPath,
              bool motionOn,int engine) {
        if (flowEnabled) {
            useNvof=engine!=2 && nvof.Init(gpu,nw,nh,nw,nh,engine==3);
            if (!useNvof) flow.Init(gpu,nw,nh);
            motion=gpu.CreateTexture(nw,nh,DXGI_FORMAT_R16G16_FLOAT,true,L"stackMotion");
        }
        if (!motionOn) zeroMotion=gpu.CreateTexture(nw,nh,DXGI_FORMAT_R16G16_FLOAT,true,L"stackZero");
        color=gpu.CreateTexture(nw,nh,DXGI_FORMAT_R16G16B16A16_FLOAT,true,L"stackProxy");
        prediction=gpu.CreateTexture(nw,nh,DXGI_FORMAT_R16G16B16A16_FLOAT,true,L"stackPrediction");
        depth=gpu.CreateTexture(nw,nh,DXGI_FORMAT_R32_FLOAT,true,L"stackDepth");
        gpu.Begin();
        gpu.RecordClearUav(depth);
        if (motion.res) gpu.RecordClearUav(motion);
        if (zeroMotion.res) gpu.RecordClearUav(zeroMotion);
        gpu.EndAndWait();
        // Evaluations can consult the feature's own settings after creation.
        // Never let the last preset overwrite an earlier layer's parameter block.
        if (NVSDK_NGX_FAILED(NVSDK_NGX_D3D12_GetCapabilityParameters(&paramsBlock)) || !paramsBlock)
            throw ToolError("unable to allocate per-layer NGX parameters");
        ValidateCapabilityParams(paramsBlock);
        auto* cmd=gpu.Begin();
        feature=api.create(snippet.c_str(),dataPath.c_str(),gpu.Device(),cmd,paramsBlock,
                           nw,nh,nw,nh,&params.model);
        gpu.EndAndWait();
        if (!feature) throw ToolError("resident NR feature creation failed");
    }

    bool reset=false;
    void Prepare(ID3D12Resource* first=nullptr) {
        const auto begin=StackClock::now();
        // Intermediate inputs were prepared as part of the upstream batch.
        if (first) post.PreparePacked(first,&color,useNvof?&nvof:nullptr);
        reset=scenes.Update(post.SceneGray(),gw,gh,params.post.fps);
        const double ms=StackMs(begin);
        prepMs+=ms;
        wallMs+=ms;
    }
    void Submit() {
        if (!useNvof) return;
        const auto flowStart=StackClock::now();
        nvof.SubmitPrepared(gpu,reset);
        const double ms=StackMs(flowStart);
        flowMs+=ms;
        wallMs+=ms;
    }
    void Finish(bool motionOn, ResidentLayer* next, std::vector<uint8_t>& output, ID3D12Resource* direct) {
        const auto begin=StackClock::now();
        auto* cmd=gpu.Begin();
        if (flowEnabled) {
            gpu.RecordTimestampBegin();
            // LK runs on this same queue. Its final UAV barrier orders the
            // NR read without submitting a separate list or waiting on the CPU.
            if (useNvof) nvof.RecordMotion(gpu,motion);
            else flow.Record(cmd,post.Proxy(),motion,reset);
            gpu.RecordTimestampEnd();
            flowMs+=StackMs(begin);
        }
        gpu.Transition(color,D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        gpu.Transition(prediction,D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        const auto nrSlot=gpu.NextTimestampSlot();
        gpu.RecordTimestampBegin(nrSlot);
        const int result=api.evaluate(cmd,feature,paramsBlock,color.res.Get(),depth.res.Get(),
            (motionOn?motion:zeroMotion).res.Get(),prediction.res.Get(),nw,nh,nw,nh,reset?1:0);
        gpu.RecordTimestampEnd(nrSlot);
        if (NVSDK_NGX_FAILED(static_cast<NVSDK_NGX_Result>(result))) {
            gpu.EndAndWait();
            throw ToolError("resident NR evaluation failed, code "+std::to_string(result));
        }
        if (next) post.ProcessTo(next->post,next->color,next->useNvof?&next->nvof:nullptr,
                                 prediction,motion,reset,params.detail,params.colour);
        else output=post.Process({},prediction,motion,reset,params.detail,params.colour,true,std::move(output),direct);
        if (flowEnabled) gpuMotion+=gpu.LastGpuMs();
        gpuNr+=gpu.LastGpuMs(nrSlot);
        gpuPost+=post.LastGpuMs();
        ++frames;
        if (reset) ++resets;
        wallMs+=StackMs(begin);
    }
};

struct ResidentStack {
    std::vector<std::unique_ptr<ResidentLayer>> passes;
    uint64_t initialWaits=0;

    void Init(GpuContext& gpu, NgxSession& ngx, ForwarderApi& api, const std::wstring& snippet,
              const std::wstring& dataPath, const std::vector<NrImageLayer>& layers,
              unsigned w,unsigned h,bool motionOn,int engine) {
        CheckStackBudget(gpu,w,h,layers);
        if (!api.Load() || !api.release) throw ToolError("missing NR forwarder");
        auto* caps=ngx.CapabilityParams();
        if (!caps) throw ToolError("NR capabilities unavailable");
        ValidateCapabilityParams(caps);
        for (const auto& p:layers) {
            auto begin=StackClock::now();
            auto pass=std::make_unique<ResidentLayer>(gpu,api,p,w,h,&p!=&layers.back(),motionOn);
            if (passes.empty()) {
                NrFeatureDesc d;
                d.inputW=d.outputW=pass->nw;
                d.inputH=d.outputH=pass->nh;
                d.preset=p.model.preset;
                NrFeature prime;
                prime.TryCreate(ngx,gpu.Begin(),d);
                gpu.EndAndWait();
                prime.Release();
            }
            pass->Init(snippet,dataPath,motionOn,engine);
            pass->initMs=StackMs(begin);
            passes.push_back(std::move(pass));
        }
        initialWaits=gpu.FenceWaitCount();
    }
    // Each bit represents a prepared layer. Hardware motion is already in
    // flight, while compute motion is recorded alongside its NR evaluation.
    // Walk backwards so each downstream layer finishes reading its previous
    // frame before an upstream layer writes its next one. Only optical flow
    // overlaps other passes. NGX calls and per-layer histories stay ordered.
    unsigned pending=0;
    bool HasOutput() const {return (pending & (1u << (passes.size()-1)))!=0;}
    bool Advance(bool motionOn,ID3D12Resource* input,std::vector<uint8_t>& pixels,ID3D12Resource* direct) {
        const bool output=HasOutput();
        const unsigned active=pending | unsigned(input!=nullptr);
        if (input) {
            passes.front()->Prepare(input);
            passes.front()->Submit();
        }
        for (size_t i=passes.size(); i-- > 0;) {
            if (!(active & (1u<<i))) continue;
            auto* next=i+1<passes.size()?passes[i+1].get():nullptr;
            passes[i]->Finish(motionOn,next,pixels,direct);
            // The next layer has consumed its prior frame. Its new anchor
            // is ready now, so start flow before returning to the input queue.
            if (next) {
                next->Prepare();
                next->Submit();
            }
        }
        pending=(active<<1) & ((1u<<passes.size())-1);
        return output;
    }

    void Metrics(uint64_t frames,double init,double wall,double unpack,double write,bool direct,
                 double inputWait,double outputWait) const {
        double flow=0,prep=0,nr=0,post=0,motion=0;
        uint64_t resets=0;
        std::fprintf(stderr,"NRMETRIC {\"version\":1,\"stack_mode\":\"resident\",\"stack_temp_bytes\":0,"
            "\"frames\":%llu,\"cached_nr_frames\":0,\"nr_evaluated_frames\":%llu,\"nr_layers\":[",frames,frames*passes.size());
        for (size_t i=0;i<passes.size();++i) {
            const auto& p=*passes[i];
            prep+=p.prepMs;flow+=p.flowMs;nr+=p.gpuNr;post+=p.gpuPost;resets+=p.resets;
            motion+=p.gpuMotion;
            std::fprintf(stderr,"%s{\"layer\":%zu,\"preset\":%u,\"nr_width\":%u,\"nr_height\":%u,"
                "\"frames\":%llu,\"nr_evaluated_frames\":%llu,\"cached_nr_frames\":0,\"reset_count\":%llu,"
                "\"motion_backend\":\"%s\",\"initialization_ms\":%.3f,\"wall_ms\":%.3f,"
                "\"gpu_stage_ms\":{\"nr\":%.3f,\"composite\":%.3f,\"motion_compute\":%.3f}}",
                i?",":"",i+1,p.params.model.preset,p.nw,p.nh,p.frames,p.frames,p.resets,
                p.useNvof?"nvof":p.flowEnabled?"lk":"off",p.initMs,p.wallMs,p.gpuNr,p.gpuPost,p.gpuMotion);
        }
        std::fprintf(stderr,"],\"initialization_ms\":%.3f,\"wall_ms\":%.3f,\"reset_count\":%llu,"
            "\"stage_ms\":{\"upload_upscale\":%.3f,\"flow\":%.3f,\"unpack\":%.3f,\"write\":%.3f,"
            "\"input_wait\":%.3f,\"output_wait\":%.3f},"
            "\"gpu_stage_ms\":{\"nr\":%.3f,\"composite\":%.3f,\"motion_compute\":%.3f},"
            "\"direct_readback_frames\":%llu,\"stack_fence_waits\":%llu}\n",
            init,wall,resets,prep,flow,unpack,write,inputWait,outputWait,nr,post,motion,direct?frames:0,
            passes.front()->gpu.FenceWaitCount()-initialWaits);
    }
};
}
