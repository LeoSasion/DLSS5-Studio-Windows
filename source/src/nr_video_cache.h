// Complete, bounded half-precision NR output cache. Model stages never alias postprocessing.
#pragma once
#include <DirectXPackedVector.h>
#include <bcrypt.h>
#include <array>
#include <filesystem>
#include <fstream>
#pragma comment(lib, "bcrypt.lib")

namespace NrVideoCache {
constexpr uint64_t Budget=1024ull*1024*1024;
inline uint64_t Hash(const void* memory,size_t size,uint64_t h=1469598103934665603ull){
    const auto* p=static_cast<const uint8_t*>(memory);
    for(size_t i=0;i<size;++i){h^=p[i];h*=1099511628211ull;}
    return h;
}
using Digest = std::array<UCHAR,32>;
struct FrameDigests { Digest source, payload; };
static_assert(sizeof(FrameDigests)==64);

inline bool Sha256(const void* data,size_t size,Digest& result){
    // Eligible frames, including their float source, fit in BCrypt's ULONG length.
    return BCryptHash(BCRYPT_SHA256_ALG_HANDLE,nullptr,0,
                      static_cast<PUCHAR>(const_cast<void*>(data)),static_cast<ULONG>(size),
                      result.data(),static_cast<ULONG>(result.size()))>=0;
}
inline bool Eligible(unsigned w,unsigned h,uint32_t frames){
    if(!w||!h||!frames)return false;
    return static_cast<uint64_t>(w)*h*8+sizeof(FrameDigests) <= (Budget-64)/frames;
}
class Store {
    std::filesystem::path path_,temp_;
    std::fstream stream_;
    uint64_t header_[8]{};
    size_t values_=0;
    uint32_t count_=0;
    bool replay_=false,enabled_=false;
public:
    Store(const std::wstring& directory,unsigned w,unsigned h,uint32_t frames,uint64_t signature){
        if(directory.empty()||!Eligible(w,h,frames))return;
        std::filesystem::create_directories(directory);
        path_=std::filesystem::path(directory)/L"model.nrvc";
        temp_=std::filesystem::path(directory)/L"model.nrvc.tmp";
        values_=static_cast<size_t>(w)*h*4;
        header_[0]=0x324356524e535344ull; // DSSNRVC2
        header_[1]=3;header_[2]=w;header_[3]=h;header_[4]=frames;header_[5]=signature;
        header_[6]=values_*2;header_[7]=Budget;
        if(std::filesystem::is_regular_file(path_)){
            stream_.open(path_,std::ios::in|std::ios::binary|std::ios::ate);
            const auto bytes=stream_.tellg();
            uint64_t saved[8]{};
            stream_.seekg(0);stream_.read(reinterpret_cast<char*>(saved),64);
            const auto storedFrames=saved[4];
            saved[4]=frames; // A shorter request may consume the same temporal prefix.
            const auto stride=values_*2+sizeof(FrameDigests);
            if(stream_ && storedFrames>=frames && storedFrames<=(Budget-64)/stride &&
               static_cast<uint64_t>(bytes)==64+storedFrames*stride &&
               std::equal(std::begin(header_),std::end(header_),std::begin(saved))){replay_=enabled_=true;return;}
            stream_.close();stream_.clear();
        }
        stream_.open(temp_,std::ios::out|std::ios::binary|std::ios::trunc);
        if(!stream_)return;
        stream_.write(reinterpret_cast<const char*>(header_),64);enabled_=true;
    }
    ~Store(){
        stream_.close();
        if(!temp_.empty()){std::error_code ec;std::filesystem::remove(temp_,ec);}
    }
    bool Replay()const{return replay_&&enabled_;}
    bool Enabled()const{return enabled_;}
    std::vector<uint16_t> ReadHalf(const std::vector<float>& source){
        if(!Replay()||count_>=header_[4])throw ToolError("NR cache identity mismatch: frame count");
        FrameDigests saved{},actual{};
        stream_.read(reinterpret_cast<char*>(&saved),sizeof(saved));
        std::vector<uint16_t> half(values_);stream_.read(reinterpret_cast<char*>(half.data()),half.size()*2);
        if(!stream_||!Sha256(source.data(),source.size()*sizeof(float),actual.source)||saved.source!=actual.source||
           !Sha256(half.data(),half.size()*2,actual.payload)||saved.payload!=actual.payload){
            stream_.close();std::error_code ec;std::filesystem::remove(path_,ec);
            throw ToolError("NR cache identity mismatch: source or payload");
        }
        ++count_;return half;
    }
    void WriteHalf(const std::vector<float>& source,const std::vector<uint16_t>& half){
        if(!enabled_||replay_)return;
        if(count_>=header_[4]||half.size()!=values_){enabled_=false;return;}
        FrameDigests marker{};
        if(!Sha256(source.data(),source.size()*sizeof(float),marker.source)||
           !Sha256(half.data(),half.size()*2,marker.payload)){enabled_=false;return;}
        stream_.write(reinterpret_cast<const char*>(&marker),sizeof(marker));
        stream_.write(reinterpret_cast<const char*>(half.data()),half.size()*2);
        if(!stream_){enabled_=false;return;}
        ++count_;
    }
    // Preserve the host interface for callers that actually need float pixels.
    std::vector<float> Read(const std::vector<float>& source){
        const auto half=ReadHalf(source);std::vector<float> output(half.size());
        for(size_t i=0;i<half.size();++i)output[i]=DirectX::PackedVector::XMConvertHalfToFloat(half[i]);
        return output;
    }
    void Write(const std::vector<float>& source,const std::vector<float>& output){
        if(!enabled_||replay_)return;
        if(output.size()!=values_){enabled_=false;return;}
        std::vector<uint16_t> half(output.size());
        for(size_t i=0;i<output.size();++i)half[i]=DirectX::PackedVector::XMConvertFloatToHalf(output[i]);
        WriteHalf(source,half);
    }
    void Finish(bool success){
        if(!enabled_||replay_)return;
        stream_.flush();const bool valid=static_cast<bool>(stream_);stream_.close();
        if(success&&valid&&count_==header_[4]){
            std::error_code ec;std::filesystem::remove(path_,ec);
            std::filesystem::rename(temp_,path_);
        }
    }
};
}
