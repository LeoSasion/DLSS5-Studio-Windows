#pragma once
#include "gpu.h"
#include "nr_post.h"

class NvofFlow;

// FP32 correction/history/anchor; only the NR input/output uses model FP16.
// Caches retain raw model output, so post settings can still change without NR.
class NrGpuPost {
public:
    // Intermediate passes write directly to the next pass and own no packed frame.
    NrGpuPost(GpuContext& gpu,int w,int h,int nw,int nh,const NrPostSettings& settings,
              bool intermediate=false,bool packedSource=false);
    void Prepare(const std::vector<float>& anchor,GpuTexture* modelInput);
    void PreparePacked(ID3D12Resource* input,GpuTexture* modelInput,NvofFlow* flow=nullptr);
    std::vector<float> SceneGray() const;
    GpuTexture& Proxy() {return aliasProxy_?anchor_:proxy_;}
    double LastGpuMs() const {return lastGpuMs_;}
    std::vector<uint8_t> Process(const std::vector<float>& anchor,
        GpuTexture& neural,GpuTexture& motion,bool reset,float detail,float colour,bool batchNr,
        std::vector<uint8_t> reuse={},ID3D12Resource* direct=nullptr);
    void ProcessTo(NrGpuPost& next,GpuTexture& nextColor,NvofFlow* nextFlow,
                   GpuTexture& neural,GpuTexture& motion,bool reset,float detail,float colour);
private:
    void PrepareInput(GpuTexture* modelInput,bool sampleScene,ID3D12Resource* packedInput=nullptr,NvofFlow* flow=nullptr);
    std::vector<uint8_t> Compose(NrGpuPost* next,GpuTexture& neural,GpuTexture& motion,
                                 bool reset,float detail,float colour,bool batchNr,std::vector<uint8_t> result,
                                 GpuTexture* nextColor=nullptr,NvofFlow* nextFlow=nullptr,ID3D12Resource* direct=nullptr);
    struct Constants;
    void Dispatch(ID3D12PipelineState* pso,const std::vector<GpuTexture*>& inputs,GpuTexture& output,
                  const Constants& constants,ID3D12Resource* packedInput=nullptr);
    GpuContext& gpu_;
    NrPostSettings settings_;
    GpuTexture anchor_,proxy_,previousProxy_,delta_,history_[2],packed_,decodeLut_;
    GpuTexture sceneGrid_;
    std::vector<float> sceneRgb_;
    ComPtr<ID3D12RootSignature> signature_;
    ComPtr<ID3D12DescriptorHeap> heap_;
    ComPtr<ID3D12PipelineState> prepare_,correction_,stabilize_,compose_;
    UINT stride_=0;
    int descriptorNext_=0;
    int current_=0;
    bool hasHistory_=false,aliasProxy_=false;
    double lastGpuMs_=0;
};
