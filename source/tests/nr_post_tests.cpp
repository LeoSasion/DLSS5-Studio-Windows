#include "nr_post.h"
#include "nr_image_detail.h"
#include "nr_subtitles.h"
#include <cstdio>
#include <stdexcept>

static int checks=0;
static void Require(bool value,const char* message){++checks;if(!value)throw std::runtime_error(message);}
static void Near(float a,float b,float tolerance,const char* message){Require(std::fabs(a-b)<=tolerance,message);}

static void TestTransferReference(){
    for(const NrPost::Rgb rgb: {NrPost::Rgb{{1,1,1}},NrPost::Rgb{{.8f,.2f,.03f}},NrPost::Rgb{{.1f,.6f,.9f}}}){
        const auto back=NrPost::ToP3(NrPost::P3To709(rgb));
        for(int c=0;c<3;++c)Near(back[c],rgb[c],.000001f,"P3 D65 matrix roundtrip");
    }
    Near(NrPost::SourceLuma({{0,1,0}},true,"smpte432"),.691738522f,1e-7f,"P3 D65 luminance weight");
    // Published ST 2084 code values at absolute luminance reference points.
    Near(NrPost::Encode(100.0f/203,"pq"),.5080784f,.000002f,"PQ 100 nit code");
    Near(NrPost::Encode(1000.0f/203,"pq"),.7518271f,.000002f,"PQ 1000 nit code");
    Near(NrPost::Decode(1,"pq"),10000.0f/203,.0001f,"PQ 10000 nit peak");
    Near(NrPost::Decode(0,"pq"),0,1e-9f,"PQ black");
    Near(NrPost::Encode(1,"hlg"),.75f,.000002f,"HLG diffuse white");
    for(const std::string tr:{"sdr","pq","hlg"}){
        float prior=-1;
        for(int i=0;i<=4096;++i){
            const float v=i/4096.0f,linear=NrPost::Decode(v,tr);
            Require(linear>=prior,"transfer monotonic");prior=linear;
            Near(NrPost::Encode(linear,tr),v,.000002f,"transfer roundtrip");
        }
    }
}
static void TestPrecisionAndIdentity(){
    NrPostSettings s;s.pixelFormat="rgba64le";s.transfer="pq";
    std::vector<float> anchor(1024*4);
    for(int i=0;i<1024;++i){for(int c=0;c<3;++c)anchor[4*i+c]=NrPost::Decode((10000+i*7)/65535.0f,"pq");anchor[4*i+3]=.25f;}
    std::vector<float> delta(16*4,0);
    auto result=NrPost::Compose(anchor,1024,1,delta,16,1,1,1,s);
    auto packed=NrPost::Pack(result,s);
    int unique=0,previous=-1;
    for(int i=0;i<1024;++i){
        const int actual=packed[8*i]|(packed[8*i+1]<<8);
        Require(std::abs(actual-(10000+i*7))<=1,"16-bit identity precision");
        if(actual!=previous)++unique;previous=actual;
        Near(result[4*i+3],.25f,0,"source alpha");
    }
    Require(unique==1024,"16-bit chain must retain more than 256 levels");
    s.primaries="smpte432";
    const auto p3packed=NrPost::Pack(NrPost::Compose(anchor,1024,1,delta,16,1,0,1,s),s);
    Require(p3packed==packed,"P3 HDR original is not passed through a lossy gamut conversion");
    // Low-resolution inference must never resize the native anchor geometry or texture.
    std::vector<float> chart(64*4),zero(4*4,0);
    for(int i=0;i<64;++i){chart[4*i]=(i%2)?1.0f:0.0f;chart[4*i+1]=.2f;chart[4*i+2]=.3f;chart[4*i+3]=1;}
    NrPostSettings sdr;
    const auto stable=NrPost::Compose(chart,64,1,zero,4,1,1,1,sdr);
    Require(chart==stable,"matched residual preserves full-resolution anchor");
}
static void TestProtection(){
    std::vector<float> anchor(8*8*4,.2f),delta(8*8*4,.15f);
    for(size_t i=3;i<anchor.size();i+=4)anchor[i]=.6f;
    NrPostSettings s;s.protect={{.25f,.25f,.5f,.5f}};
    const auto p=NrPost::Compose(anchor,8,8,delta,8,8,1,1,s);
    const size_t center=(4*8+4)*4;
    Near(p[center],anchor[center],0,"protected original exactly");
    Require(p[0]>.3f,"outside protection still enhanced");
    Near(p[center+3],.6f,0,"protection preserves alpha");
    Require(NrPost::SkinWeight({{.5f,.25f,.16f}})>NrPost::SkinWeight({{.05f,.15f,.8f}}),"skin-color protection distinguishes blue");
    s.protect={{0,0,0,0}};s.protectHighlights=1;
    Near(NrPost::ProtectWeight({{1,1,1}},0,0,1,1,s),1,0,"highlight white protection");
}
static void TestGuidedReconstruction(){
    std::vector<float> anchor(8*4,.25f),delta(4*4,.20f);
    NrPostSettings s;
    for(int x=0;x<8;++x) {
        for(int c=0;c<3;++c)anchor[4*x+c]=x<4?.02f:.7f;
        anchor[4*x+3]=.5f;
    }
    for(int i=8;i<16;++i)delta[i]=-.2f;
    const auto baseline=NrPost::Compose(anchor,8,1,delta,4,1,1,1,s);
    s.edgeAware=true;
    const auto guided=NrPost::Compose(anchor,8,1,delta,4,1,1,1,s);
    Require(guided[12]>baseline[12]&&guided[16]<baseline[16],"no opposite-side gain bleed");
    Near(guided[16],.5f,1e-5f,"bright edge correction");
    Near(guided[19],.5f,0,"guided alpha");
    Require(NrPost::Compose(anchor,8,1,std::vector<float>(16),4,1,1,1,s)==anchor,"zero gain identity");
    Require(NrPost::Compose(anchor,8,1,delta,4,1,0,1,s)==anchor,"zero detail identity");
    s.protect={{.25f,0,.5f,1}};
    const auto region=NrPost::Compose(anchor,8,1,delta,4,1,1,1,s);
    Near(region[12],anchor[12],0,"manual protection after guided reconstruction");
    Near(region[16],anchor[16],0,"manual protection covers both edge sides");
    Require(!s.Guided(8,1,8,1),"native size bypasses gain");
    for(const std::string tr:{"pq","hlg"}) {
        s.transfer=tr;
        Require(!s.Guided(8,1,4,1),"HDR uses linear residuals");
    }
}
static void TestCaptionMask(){
    constexpr int w=160,h=120;
    std::vector<float> anchor(w*h*4,.01f);
    auto stroke=[&](int x,int y,int width,int height){
        for(int j=y;j<y+height;++j)for(int i=x;i<x+width;++i)
            for(int c=0;c<3;++c)anchor[4*(w*j+i)+c]=.85f;
    };
    stroke(9,88,3,7);
    stroke(45,102,75,8);
    Require(NrPost::SubtitleMask(anchor,w,h).empty(),"lamp and isolated highlight unprotected");
    for(int x=50;x<90;x+=5)stroke(x,84,2,10);
    const size_t core=4*(w*86+56),empty=4*(w*86+100);
    NrPostSettings s;
    for(const std::string tr:{"sdr","hlg","pq"}) {
        s.transfer=tr;s.pixelFormat=tr=="sdr"?"rgba":"rgba64le";
        const auto source=NrPost::Pack(anchor,s);
        std::vector<uint8_t> bytes(source.size(),0);
        NrPost::RestoreSubtitles(anchor,w,h,s,bytes);
        const int step=tr=="sdr"?1:2;
        for(int i=0;i<3*step;++i) {
            Require(bytes[core*step+i]==source[core*step+i],"source glyph retained");
            Require(bytes[empty*step+i]==0,"unchanged background");
        }
        Require(bytes[step*(core+3)]==0,"subtitle mask does not touch alpha");
    }
    std::fill(anchor.begin(),anchor.end(),0.0f);
    Require(NrPost::SubtitleMask(anchor,w,h).empty(),"caption disappearance clears mask");
}
static void TestTemporalMotionAndRejection(){
    constexpr int w=8,h=2;
    std::vector<float> guide(w*h*4,.2f),delta(w*h*4,.1f),flow(w*h*2,0);
    for(size_t i=3;i<guide.size();i+=4)guide[i]=1;
    NrPost::TemporalCorrection temporal;
    temporal.Stabilize(delta,guide,flow,w,h,true,1,30);
    std::fill(delta.begin(),delta.end(),-.1f);
    temporal.Stabilize(delta,guide,flow,w,h,false,1,30);
    Require(std::fabs(delta[4*3])<.06f,"stationary correction flicker reduced");
    // A disoccluded/new source is never blended with stale correction history.
    auto changed=guide;for(size_t i=0;i<changed.size();i+=4)for(int c=0;c<3;++c)changed[i+c]=.8f;
    std::fill(delta.begin(),delta.end(),.3f);
    temporal.Stabilize(delta,changed,flow,w,h,false,1,30);
    Near(delta[4*3],.3f,1e-7f,"disocclusion rejects history");
    std::fill(delta.begin(),delta.end(),-.4f);
    temporal.Stabilize(delta,changed,flow,w,h,true,1,30);
    Near(delta[4*3],-.4f,0,"scene cut clears history");
    // Current->previous motion transports a correction with the moving image.
    temporal.Clear();
    std::fill(guide.begin(),guide.end(),.2f);std::fill(delta.begin(),delta.end(),0.0f);
    guide[4*2]=.6f;delta[4*2]=.2f;
    temporal.Stabilize(delta,guide,flow,w,h,true,1,30);
    auto moved=guide;moved[4*2]=.2f;moved[4*3]=.6f;
    std::fill(delta.begin(),delta.end(),0.0f);
    for(size_t i=0;i<flow.size();i+=2)flow[i]=-1;
    temporal.Stabilize(delta,moved,flow,w,h,false,1,30);
    Require(delta[4*3]>.1f,"motion compensation follows source feature");
    Near(delta[4*2],0,1e-6f,"motion compensation does not leave source ghost");
}
static void TestImageDetail() {
    using NrImageDetail::Pass;
    NrPostSettings s;
    for (int size : {1, 2, 7, 17}) {
        std::vector<float> input(size*size*4, .25f), flat = input;
        for (size_t i=0; i<input.size(); i+=4) {
            flat[i] += .05f;
            flat[i+2] -= .1f;
        }
        auto output = flat;
        NrImageDetail::Filter<Pass::LightGuard>(input, output, size, size, 0, s);
        Require(output == flat, "disabled light guard is exact");
        NrImageDetail::Filter<Pass::LightGuard>(input, output, size, size, 1, s);
        for (size_t i=0; i<input.size(); ++i)
            Near(output[i], input[i], 1e-6f, "constant lighting shift removed");
        const int center = size*size/2*4;
        output = input;
        output[center] += .02f;
        NrImageDetail::Filter<Pass::LightGuard>(input, output, size, size, 1, s);
        if (size>=7) Require(output[center] > .265f, "isolated texture retained");
        for (size_t i=0; i<input.size(); ++i)
            if (i!=center) Near(output[i], input[i], 0, "no spill onto unchanged data");
    }
    constexpr int w=18, h=19;
    std::vector<float> noisy(w*h*4, .5f);
    for (int y=0; y<h; ++y) for (int x=0; x<w; ++x) {
        const int i=(y*w+x)*4;
        for (int c=0;c<3;++c) noisy[i+c] = (x<w/2?.2f:.8f) + ((x+y)%2?.01f:-.01f);
    }
    auto a=noisy, b=noisy;
    Require(NrImageDetail::NoiseLevel(a, w, h) > .012f, "detect grain");
    for (int i=0; i<w*h; ++i)
        for (int c=0; c<3; ++c) b[i*4+c] = i%w<w/2 ? .2f : .8f;
    Near(NrImageDetail::NoiseLevel(b, w, h), 0, 0, "do not classify a straight edge as grain");
    b=noisy;
    NrImageDetail::Filter<Pass::Denoise>(a, a, w, h, 0, s);
    Require(a==noisy, "disabled denoise is exact");
    NrImageDetail::Filter<Pass::Denoise>(a, a, w, h, 1, s);
    NrImageDetail::Filter<Pass::Denoise>(noisy, b, w, h, 1, s);
    Require(a==b, "in-place filtering does not feed back across rows");
    for (int i=0; i<w*h; ++i) {
        Near(a[4*i+3], noisy[4*i+3], 0, "filter alpha passthrough");
        Near(a[4*i], i%w<w/2?.2f:.8f, .008f, "reduce noise up to the edge");
    }
    s.protect={0,0,1,1};
    a=noisy;
    NrImageDetail::Filter<Pass::Denoise>(a, a, w, h, 1, s);
    Require(a==noisy, "protect region takes precedence over denoising");
    s.protect={};
    std::fill(a.begin(),a.end(),0.f);
    a[0]=a[1]=a[2]=a[3]=1;
    Near(NrImageDetail::NoiseLevel(a, w, h), 0, 0, "ignore transparent blocks");
    b=a;
    NrImageDetail::Filter<Pass::Denoise>(a, a, w, h, 1, s);
    Require(std::fabs(a[0]-1)<1e-6f && a[4]==0, "ignore transparent neighbors");
    NrImageDetail::Filter<Pass::Edges>(b, b, w, h, 1, s);
    Require(b[0]==1 && b[4]==0, "no outlines from transparent pixels");
    const float ramp[] = {.1f,.1f,.1f,.17f,.35f,.6f,.8f,.8f,.8f};
    constexpr int width = 9;
    for (int i=0;i<w*h;++i) {
        a[4*i]=a[4*i+1]=ramp[i%width];
        a[4*i+2]=ramp[i%width]/2;
        a[4*i+3]=.5f;
    }
    b=a;
    NrImageDetail::Filter<Pass::Edges>(a,b,width,h*2,1,s);
    Require(b[3*4]<a[3*4] && b[5*4]>a[5*4], "increase contrast on a soft transition");
    for (int i=0;i<w*h;++i) {
        Require(b[4*i]>=.1f && b[4*i]<=.8f, "do not overshoot");
        Near(b[4*i+2]*2,b[4*i],1e-6f,"preserve chromaticity");
        Near(b[4*i+3],.5f,0,"edge alpha passthrough");
    }
    s.protect={0,0,1,1};
    b=a;
    NrImageDetail::Filter<Pass::Edges>(a,b,width,h*2,1,s);
    Require(b==a,"edges respect the protection rectangle");
}
int main(){
    try{TestTransferReference();TestPrecisionAndIdentity();TestProtection();TestTemporalMotionAndRejection();
        TestGuidedReconstruction();TestCaptionMask();TestImageDetail();}
    catch(const std::exception& e){std::fprintf(stderr,"FAIL: %s\n",e.what());return 1;}
    std::printf("PASS: %d numerical checks (HDR reference, precision, texture, alpha, protection, temporal motion)\n",checks);
    return 0;
}
