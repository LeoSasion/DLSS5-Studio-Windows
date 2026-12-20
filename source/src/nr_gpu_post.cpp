#include "nr_gpu_post.h"
#include "optflow_nvof.h"
#include "nr_gpu_post_shader.h"
#include <cstring>
#ifdef STUDIO_PRECOMPILED_SHADERS
#include "studio_shader_bytecode.h"
#endif

namespace {
constexpr int kSrvCount = 6; // t0..t4 textures and t5 packed input buffer
constexpr int kDescriptorsPerPass = kSrvCount + 3; // u0..u2
constexpr int kDescriptorCount = 4 * kDescriptorsPerPass;
}
struct NrGpuPost::Constants {
    uint32_t size[2],model[2];float detail,colour,stability,weight;
    uint32_t reset,transfer,gamut,sixteen;float protect[4],skin,highlights;uint32_t guided,resident;
};
NrGpuPost::NrGpuPost(GpuContext& gpu,int w,int h,int nw,int nh,const NrPostSettings& settings,
                     bool intermediate,bool packedSource)
    :gpu_(gpu),settings_(settings) {
    static_assert(sizeof(Constants)==80,"HLSL settings layout");
    const auto fp=DXGI_FORMAT_R32G32B32A32_FLOAT;
    // Both surfaces can become the next writable anchor after a history swap.
    anchor_=gpu.CreateTexture(w,h,fp,true,L"postAnchor");
    aliasProxy_=w==nw&&h==nh&&settings.transfer=="sdr";
    if(!aliasProxy_)proxy_=gpu.CreateTexture(nw,nh,fp,true,L"postSource");
    if(settings.stability<=0)delta_=gpu.CreateTexture(nw,nh,fp,true,L"postDelta");
    if(settings.stability>0) {
        previousProxy_=gpu.CreateTexture(nw,nh,fp,true,L"postPreviousSource");
        for(auto& t:history_)t=gpu.CreateTexture(nw,nh,fp,true,L"postHistory");
    }
    if (intermediate || packedSource) {
        // Use the same signal division and transfer as the CPU reader. The
        // second component stores alpha without applying the transfer curve.
        const int levels = settings.pixelFormat=="rgba64le" ? 65536 : 256;
        std::vector<float> lut(levels * 4);
        for (int i = 0; i < levels; ++i) {
            const float signal = static_cast<float>(i) / (levels-1);
            lut[4*i] = NrPost::Decode(signal, settings.transfer);
            lut[4*i+1] = signal;
        }
        decodeLut_=gpu.CreateTexture(256,levels/256,fp,false,L"postDecode");
        gpu.UploadRgbaFloat(decodeLut_,lut);
    }
    if (!intermediate) {
        const auto format = settings.pixelFormat=="rgba64le" ? DXGI_FORMAT_R16G16B16A16_UINT
                                                             : DXGI_FORMAT_R8G8B8A8_UINT;
        packed_=gpu.CreateTexture(w,h,format,true,L"postPacked");
    }
    D3D12_DESCRIPTOR_RANGE ranges[2]{};
    ranges[0]={D3D12_DESCRIPTOR_RANGE_TYPE_SRV,kSrvCount,0,0,0};
    ranges[1]={D3D12_DESCRIPTOR_RANGE_TYPE_UAV,3,0,0,kSrvCount};
    D3D12_ROOT_PARAMETER params[2]{};
    params[0].ParameterType=D3D12_ROOT_PARAMETER_TYPE_32BIT_CONSTANTS;
    params[0].Constants={0,0,sizeof(Constants)/4};
    params[1].ParameterType=D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
    params[1].DescriptorTable={2,ranges};
    D3D12_ROOT_SIGNATURE_DESC rs{};rs.NumParameters=2;rs.pParameters=params;
    ComPtr<ID3DBlob> blob,error;
    CHECK_HR(D3D12SerializeRootSignature(&rs,D3D_ROOT_SIGNATURE_VERSION_1,&blob,&error));
    CHECK_HR(gpu.Device()->CreateRootSignature(0,blob->GetBufferPointer(),blob->GetBufferSize(),IID_PPV_ARGS(&signature_)));
    auto compile=[&](const char* entry,ComPtr<ID3D12PipelineState>& pso) {
        D3D12_SHADER_BYTECODE bytecode{};
#ifdef STUDIO_PRECOMPILED_SHADERS
        if(!strcmp(entry,"Prepare"))bytecode={StudioShader::prepare,sizeof(StudioShader::prepare)};
        else if(!strcmp(entry,"Correction"))bytecode={StudioShader::correction,sizeof(StudioShader::correction)};
        else if(!strcmp(entry,"Stabilize"))bytecode={StudioShader::stabilize,sizeof(StudioShader::stabilize)};
        else if(!strcmp(entry,"Compose"))bytecode={StudioShader::compose,sizeof(StudioShader::compose)};
        else throw ToolError("unknown embedded post shader");
#else
        ComPtr<ID3DBlob> shader,errors;
        const auto hr=D3DCompile(kNrGpuPostShader,strlen(kNrGpuPostShader),"nr_gpu_post",nullptr,nullptr,entry,"cs_5_0",D3DCOMPILE_OPTIMIZATION_LEVEL3,0,&shader,&errors);
        if(FAILED(hr))throw ToolError(errors?static_cast<const char*>(errors->GetBufferPointer()):"post shader compilation failed");
        bytecode={shader->GetBufferPointer(),shader->GetBufferSize()};
#endif
        D3D12_COMPUTE_PIPELINE_STATE_DESC desc{};desc.pRootSignature=signature_.Get();desc.CS=bytecode;
        CHECK_HR(gpu.Device()->CreateComputePipelineState(&desc,IID_PPV_ARGS(&pso)));
    };
    compile("Prepare",prepare_);compile("Correction",correction_);compile("Stabilize",stabilize_);compile("Compose",compose_);
    D3D12_DESCRIPTOR_HEAP_DESC hd{};hd.Type=D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV;hd.NumDescriptors=kDescriptorCount;hd.Flags=D3D12_DESCRIPTOR_HEAP_FLAG_SHADER_VISIBLE;
    CHECK_HR(gpu.Device()->CreateDescriptorHeap(&hd,IID_PPV_ARGS(&heap_)));
    stride_=gpu.Device()->GetDescriptorHandleIncrementSize(hd.Type);
}
void NrGpuPost::Dispatch(ID3D12PipelineState* pso,const std::vector<GpuTexture*>& inputs,
                         GpuTexture& output,const Constants& constants,ID3D12Resource* packedInput) {
    CHECK(!inputs.empty()&&inputs.size()<=5);
    CHECK(descriptorNext_+kDescriptorsPerPass<=kDescriptorCount);
    const int base=descriptorNext_;descriptorNext_+=kDescriptorsPerPass;
    // Each pass keeps its own descriptors until the one final fence completes.
    auto cpu=[&](int i){auto h=heap_->GetCPUDescriptorHandleForHeapStart();h.ptr+=static_cast<SIZE_T>(base+i)*stride_;return h;};
    for(int i=0;i<5;++i) {
        GpuTexture* t=i<static_cast<int>(inputs.size())?inputs[i]:nullptr;
        if(t)gpu_.Transition(*t,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        D3D12_SHADER_RESOURCE_VIEW_DESC d{};d.Format=t?t->fmt:(i==4?DXGI_FORMAT_R16G16_FLOAT:DXGI_FORMAT_R32G32B32A32_FLOAT);d.ViewDimension=D3D12_SRV_DIMENSION_TEXTURE2D;d.Shader4ComponentMapping=D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;d.Texture2D.MipLevels=1;
        gpu_.Device()->CreateShaderResourceView(t?t->res.Get():nullptr,&d,cpu(i));
    }
    D3D12_SHADER_RESOURCE_VIEW_DESC raw{};
    raw.Format=settings_.pixelFormat=="rgba64le"?DXGI_FORMAT_R16G16B16A16_UINT:DXGI_FORMAT_R8G8B8A8_UINT;
    raw.ViewDimension=D3D12_SRV_DIMENSION_BUFFER;
    raw.Shader4ComponentMapping=D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
    raw.Buffer.NumElements=packedInput?static_cast<UINT>(anchor_.w)*anchor_.h:1;
    gpu_.Device()->CreateShaderResourceView(packedInput,&raw,cpu(5));
    gpu_.Transition(output,D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
    // Unused UAVs are explicitly null. Never alias one texture as both SRV/UAV.
    constexpr DXGI_FORMAT nullFormats[]{DXGI_FORMAT_R32G32B32A32_FLOAT,DXGI_FORMAT_R8G8B8A8_UINT,DXGI_FORMAT_R32_FLOAT};
    const int slot=output.fmt==DXGI_FORMAT_R32G32B32A32_FLOAT?0:output.fmt==DXGI_FORMAT_R32_FLOAT?2:1;
    for(int i=0;i<3;++i) {
        const bool used=i==slot;
        D3D12_UNORDERED_ACCESS_VIEW_DESC d{};d.Format=used?output.fmt:nullFormats[i];d.ViewDimension=D3D12_UAV_DIMENSION_TEXTURE2D;
        gpu_.Device()->CreateUnorderedAccessView(used?output.res.Get():nullptr,nullptr,&d,cpu(kSrvCount+i));
    }
    ID3D12DescriptorHeap* heaps[]={heap_.Get()};
    // Begin/End belong to the caller; this pass only records commands.
    auto* cmd=gpu_.CommandList();cmd->SetDescriptorHeaps(1,heaps);
    cmd->SetComputeRootSignature(signature_.Get());cmd->SetPipelineState(pso);
    cmd->SetComputeRoot32BitConstants(0,sizeof(Constants)/4,&constants,0);
    auto table=heap_->GetGPUDescriptorHandleForHeapStart();table.ptr+=static_cast<UINT64>(base)*stride_;
    cmd->SetComputeRootDescriptorTable(1,table);
    cmd->Dispatch((output.w+7)/8,(output.h+7)/8,1);
    gpu_.UavBarrier(output);
}
void NrGpuPost::Prepare(const std::vector<float>& anchor,GpuTexture* modelInput) {
    gpu_.UploadRgbaFloat(anchor_,anchor);
    PrepareInput(modelInput,false);
}
void NrGpuPost::PreparePacked(ID3D12Resource* input,GpuTexture* modelInput,NvofFlow* flow) {
    CHECK(decodeLut_.res && input && input->GetDesc().Width>=static_cast<size_t>(anchor_.w)*anchor_.h*(settings_.pixelFormat=="rgba64le"?8:4));
    PrepareInput(modelInput,true,input,flow);
}
void NrGpuPost::PrepareInput(GpuTexture* modelInput,bool sampleScene,ID3D12Resource* packedInput,NvofFlow* flow) {
    if(aliasProxy_&&!modelInput&&!sampleScene)return;
    if(sampleScene && !sceneGrid_.res) {
        const int longest=std::max(anchor_.w,anchor_.h);
        const int gw=std::max(1,64*anchor_.w/longest),gh=std::max(1,64*anchor_.h/longest);
        sceneGrid_=gpu_.CreateTexture(3*gw,gh,DXGI_FORMAT_R32_FLOAT,true,L"postSceneRgb");
    }
    Constants c{};c.size[0]=anchor_.w;c.size[1]=anchor_.h;c.model[0]=Proxy().w;c.model[1]=Proxy().h;
    c.transfer=settings_.transfer=="pq"?1:settings_.transfer=="hlg"?2:0;
    c.gamut=c.transfer?(settings_.primaries=="smpte432"?2:settings_.primaries=="bt709"?0:1):0;
    descriptorNext_=0;
    // A resident handoff continues the preceding layer's open command list.
    if(!sampleScene||packedInput)gpu_.Begin();
    if(packedInput) {
        // Decode the full canvas before proxy reduction and sparse sampling.
        Constants unpack=c;
        unpack.sixteen=1;
        Dispatch(prepare_.Get(),{nullptr,nullptr,&decodeLut_},anchor_,unpack,packedInput);
    }
    if(!aliasProxy_)Dispatch(prepare_.Get(),{&anchor_},proxy_,c);
    if(modelInput) {
        gpu_.Transition(Proxy(),D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        gpu_.Transition(*modelInput,D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        gpu_.RecordEncodeSrgb(Proxy(),*modelInput);gpu_.UavBarrier(*modelInput);
    }
    if(sampleScene) {
        // Capture the exact full-size source samples used by the standalone
        // reader. Append the small copy to the existing preparation submission.
        c.resident=1;
        c.model[0]=sceneGrid_.w/3;c.model[1]=sceneGrid_.h;
        Dispatch(prepare_.Get(),{&anchor_},sceneGrid_,c);
        // Pack OFA input before the scene readback fence. Only submission
        // depends on the CPU scene decision.
        if(flow)flow->RecordInput(gpu_,Proxy());
        sceneRgb_=gpu_.ReadbackR32Float(sceneGrid_);
    } else gpu_.EndAndWait();
}
std::vector<float> NrGpuPost::SceneGray() const {
    CHECK(!sceneRgb_.empty());
    const bool hdr=settings_.transfer!="sdr";
    const bool wide=hdr&&settings_.primaries!="bt709";
    const bool p3=hdr&&settings_.primaries=="smpte432";
    std::vector<float> gray(sceneRgb_.size()/3);
    for(size_t i=0;i<gray.size();++i) {
        const auto p=3*i;
        const auto rgb=NrPost::Proxy({{sceneRgb_[p],sceneRgb_[p+1],sceneRgb_[p+2]}},hdr,wide,p3);
        gray[i]=NrPost::SrgbEncode(std::max(0.0f,NrPost::Luma(rgb)));
    }
    return gray;
}
std::vector<uint8_t> NrGpuPost::Process(const std::vector<float>& anchor,
    GpuTexture& neural,GpuTexture& motion,bool reset,float detail,float colour,bool batchNr,
    std::vector<uint8_t> reuse,ID3D12Resource* direct) {
    lastGpuMs_=0;
    if(detail==0)return NrPost::Pack(anchor,settings_); // retain exact host round trip
    CHECK(packed_.res);
    return Compose(nullptr,neural,motion,reset,detail,colour,batchNr,std::move(reuse),nullptr,nullptr,direct);
}
void NrGpuPost::ProcessTo(NrGpuPost& next,GpuTexture& nextColor,NvofFlow* nextFlow,
                          GpuTexture& neural,GpuTexture& motion,bool reset,float detail,float colour) {
    CHECK(this!=&next && &gpu_==&next.gpu_ && decodeLut_.res);
    CHECK(anchor_.w==next.anchor_.w && anchor_.h==next.anchor_.h);
    CHECK(settings_.transfer==next.settings_.transfer && settings_.primaries==next.settings_.primaries);
    Compose(&next,neural,motion,reset,detail,colour,true,{},&nextColor,nextFlow);
}
std::vector<uint8_t> NrGpuPost::Compose(NrGpuPost* next,GpuTexture& neural,GpuTexture& motion,
                                        bool reset,float detail,float colour,bool batchNr,std::vector<uint8_t> result,
                                        GpuTexture* nextColor,NvofFlow* nextFlow,ID3D12Resource* direct) {
    Constants c{};c.size[0]=anchor_.w;c.size[1]=anchor_.h;c.model[0]=Proxy().w;c.model[1]=Proxy().h;
    c.detail=detail;c.colour=colour;c.stability=settings_.stability;
    c.weight=std::min(.90f,std::exp(-1.0f/(std::max(1.0f,settings_.fps)*.08f))*settings_.stability);
    c.reset=reset||!hasHistory_;c.transfer=settings_.transfer=="pq"?1:settings_.transfer=="hlg"?2:0;
    c.gamut=c.transfer?(settings_.primaries=="smpte432"?2:settings_.primaries=="bt709"?0:1):0;
    c.resident=next!=nullptr;
    c.sixteen=c.resident||settings_.pixelFormat=="rgba64le";
    c.guided=settings_.Guided(anchor_.w,anchor_.h,Proxy().w,Proxy().h);
    std::copy(settings_.protect.begin(),settings_.protect.end(),c.protect);c.skin=settings_.protectSkin;c.highlights=settings_.protectHighlights;
    descriptorNext_=0;
    if(!batchNr)gpu_.Begin();
    const unsigned timestampSlot=gpu_.NextTimestampSlot();
    gpu_.RecordTimestampBegin(timestampSlot);
    GpuTexture* correction=&delta_;
    if(settings_.stability>0) {
        Dispatch(stabilize_.Get(),{&neural,&Proxy(),&previousProxy_,&history_[current_^1],&motion},history_[current_],c);
        correction=&history_[current_];
        if(c.guided) {
            // Previous proxy has just had its last read. Reuse it for packed
            // gains before the normal proxy swap, keeping history linear.
            Dispatch(correction_.Get(),{correction,&Proxy()},previousProxy_,c);
            correction=&previousProxy_;
        }
    } else Dispatch(correction_.Get(),{&neural,&Proxy()},delta_,c);
    if(next)Dispatch(compose_.Get(),{&anchor_,correction,&decodeLut_},next->anchor_,c);
    else Dispatch(compose_.Get(),{&anchor_,correction},packed_,c);
    gpu_.RecordTimestampEnd(timestampSlot);
    // The next layer has independent descriptors. Its scene readback closes
    // this batch, after both the composite and the next proxy are complete.
    if(next)next->PrepareInput(nextColor,true,nullptr,nextFlow);
    else result=gpu_.ReadbackPackedRgba(packed_,std::move(result),direct);
    lastGpuMs_=gpu_.LastGpuMs(timestampSlot);
    if(settings_.stability>0) {
        if(aliasProxy_)std::swap(anchor_,previousProxy_);
        else std::swap(proxy_,previousProxy_);
        hasHistory_=true;current_^=1;
    }
    return result;
}
