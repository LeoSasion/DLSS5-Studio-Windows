#pragma once
#include "nr_post.h"

namespace NrPost {
// Work from the current full-size, pre-NR anchor, never from generated pixels
// or a tracked box. A disappearing caption or a cut invalidates every stroke.
// Only the lower band needs a mask. Empty means no qualifying line.
inline std::vector<uint8_t> SubtitleMask(const std::vector<float>& anchor,int w,int h) {
    if(w<48||h<48)return {};
    const int top=h*3/5,rows=h-top;
    const int cell=std::max(16,h/14),cols=(w+cell-1)/cell;
    const int strokeLimit=std::max(4,h/50),radius=std::clamp((h+210)/420,1,5);
    const int reach=std::max(2,h/80);
    const auto* source=anchor.data()+static_cast<size_t>(top)*w*4;
    std::vector<uint8_t> bright(static_cast<size_t>(rows)*w);
    std::vector<int> lines(static_cast<size_t>(rows+1)*cols);
    std::vector<int> strokes(cols);
    bool detected=false;
    for(int y=0;y<rows;++y) {
        const auto* row=source+static_cast<size_t>(y)*w*4;
        auto* bits=bright.data()+static_cast<size_t>(y)*w;
        for(int x=0;x<w;++x) {
            const float* p=row+4*x;
            if(p[1]<.42f)continue;
            const float low=std::min(p[0],std::min(p[1],p[2]));
            const float high=std::max(p[0],std::max(p[1],p[2]));
            bits[x]=low>=.42f&&low>=.68f*high;
        }
        // Repeated narrow near-white strokes bounded by dark pixels. Exclude
        // smooth ramps, extended bright scenery and isolated highlights.
        std::fill(strokes.begin(),strokes.end(),0);
        for(int x=0;x<w;) {
            if(!bits[x]){++x;continue;}
            const int start=x;
            while(x<w&&bits[x])++x;
            if(x-start>strokeLimit) {
                // Allow horizontal crossbars next to text, never wide lights.
                if(x-start>3*strokeLimit)std::fill(bits+start,bits+x,uint8_t{0});
                continue;
            }
            bool left=false,right=false;
            for(int d=0;d<=radius;++d) {
                if(start>d&&row[4*(start-1-d)+1]<.13f)left=true;
                if(x+d<w&&row[4*(x+d)+1]<.13f)right=true;
            }
            if(left&&right)++strokes[start/cell];
        }
        for(int k=0;k<cols;++k) {
            const int count=strokes[k]+(k?strokes[k-1]:0)+(k+1<cols?strokes[k+1]:0);
            const int i=y*cols+k;
            lines[i+cols]=lines[i]+(count>=5);
            if(count>=5)detected=true;
        }
    }
    if(!detected)return {};
    std::vector<uint8_t> mask(bright.size(),0);
    for(int y=0;y<rows;++y)for(int k=0;k<cols;++k) {
        const int first=std::max(0,y-reach),end=std::min(rows,y+reach+1);
        if(lines[end*cols+k]-lines[first*cols+k]<std::max(3,reach/2))continue;
        const auto* bits=bright.data()+static_cast<size_t>(y)*w;
        // Persistent vertical stripes are poor caption candidates.
        const int above=std::max(0,y-2*cell),below=std::min(rows,y+2*cell+1);
        if(lines[below*cols+k]-lines[above*cols+k]>2*cell)continue;
        const int limit=std::min(w,(k+1)*cell);
        for(int x=k*cell;x<limit;) {
            if(!bits[x]){++x;continue;}
            const int start=x;
            while(x<limit&&bits[x])++x;
            // Include antialiased contours but never blanket the line's box.
            for(int j=std::max(0,y-radius);j<=std::min(rows-1,y+radius);++j) {
                auto* row=mask.data()+static_cast<size_t>(j)*w;
                std::fill(row+std::max(0,start-radius),row+std::min(w,x+radius),uint8_t{1});
            }
        }
    }
    return mask;
}

inline void RestoreSubtitles(const std::vector<float>& anchor,int w,int h,const NrPostSettings& s,
                             std::vector<uint8_t>& packed) {
    const auto mask=SubtitleMask(anchor,w,h);
    const size_t first=static_cast<size_t>(w)*h-mask.size();
    const bool sixteen=s.pixelFormat=="rgba64le";
    for(size_t i=0;i<mask.size();++i)if(mask[i]) {
        for(int c=0;c<3;++c) {
            const size_t pos=4*(first+i)+c;
            const float signal=Encode(anchor[pos],s.transfer);
            if(sixteen) {
                const unsigned value=static_cast<unsigned>(std::lround(signal*65535));
                packed[2*pos]=static_cast<uint8_t>(value);
                packed[2*pos+1]=static_cast<uint8_t>(value>>8);
            } else packed[pos]=static_cast<uint8_t>(std::lround(signal*255));
        }
    }
}
} // namespace NrPost
