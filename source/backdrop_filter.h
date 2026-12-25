#ifndef SL_BACKDROP_FILTER_H
#define SL_BACKDROP_FILTER_H
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <math.h>
/* Small float working image, then smooth native-window-size cached raster. */
#define SL_BLUR_WIDTH 352
#define SL_BLUR_HEIGHT 208
#define SL_BACKDROP_WIDTH 1100
#define SL_BACKDROP_HEIGHT 650
static inline size_t SLBackdropClamp(int v,size_t n){return v<0?0:((size_t)v>=n?n-1:(size_t)v);}
static inline void SLBackdropPass(const float *src,float *dst,size_t w,size_t h,int radius,int vertical){
    size_t lines=vertical?w:h,len=vertical?h:w,stride=vertical?w:1;
    float inv=1.0f/(2*radius+1);
    for(size_t line=0;line<lines;line++){
        size_t base=vertical?line:line*w;
        for(unsigned c=0;c<3;c++){
            float sum=0;
            for(int j=-radius;j<=radius;j++)sum+=src[3*(base+SLBackdropClamp(j,len)*stride)+c];
            for(size_t i=0;i<len;i++){
                dst[3*(base+i*stride)+c]=sum*inv;
                sum-=src[3*(base+SLBackdropClamp((int)i-radius,len)*stride)+c];
                sum+=src[3*(base+SLBackdropClamp((int)i+radius+1,len)*stride)+c];
            }
        }
    }
}
static inline uint8_t SLBackdropByte(float value,float dither){
    float x=value+dither;return x<=0?0:x>=255?255:(uint8_t)(x+0.5f);
}
static inline int SLBackdropRender(const uint8_t *input,size_t w,size_t h,uint8_t *output,size_t ow,size_t oh){
    if(!input||!output||w<1||h<1||w>SL_BLUR_WIDTH||h>SL_BLUR_HEIGHT||ow<1||oh<1||
       ow>SL_BACKDROP_WIDTH||oh>SL_BACKDROP_HEIGHT)return 0;
    float *a=(float *)malloc(w*h*3*sizeof(float)),*b=(float *)malloc(w*h*3*sizeof(float));
    if(!a||!b){free(a);free(b);return 0;}
    for(size_t i=0;i<w*h;i++)for(unsigned c=0;c<3;c++)a[3*i+c]=input[4*i+c];
    /* Six float passes keep low-gradient detail instead of repeated 8-bit truncation.
       Radius 11 at the working size is ~34px at 1100px output; three passes
       approximate a Gaussian while staying O(width*height). */
    for(int pass=0;pass<3;pass++){SLBackdropPass(a,b,w,h,11,0);SLBackdropPass(b,a,w,h,11,1);}
    free(b);
    static const unsigned dither4[4][4]={{0,8,2,10},{12,4,14,6},{3,11,1,9},{15,7,13,5}};
    for(size_t y=0;y<oh;y++){
        float sy=((float)y+.5f)*h/oh-.5f;int iy=(int)floorf(sy);float fy=sy-iy;
        size_t y0=SLBackdropClamp(iy,h),y1=SLBackdropClamp(iy+1,h);
        float yn=((float)y+.5f)/oh;
        for(size_t x=0;x<ow;x++){
            float sx=((float)x+.5f)*w/ow-.5f;int ix=(int)floorf(sx);float fx=sx-ix;
            size_t x0=SLBackdropClamp(ix,w),x1=SLBackdropClamp(ix+1,w);
            float xn=((float)x+.5f)/ow;
            float vig=2.0f*fabsf(xn-.5f);
            /* Smooth continuous gradient (no stepped integer tint), preserve
               saturated cover colors while controlling overly bright patches. */
            float scale=.56f-.13f*yn-.045f*vig*vig;
            float v[3];
            for(unsigned c=0;c<3;c++){
                float top=a[3*(y0*w+x0)+c]*(1-fx)+a[3*(y0*w+x1)+c]*fx;
                float bottom=a[3*(y1*w+x0)+c]*(1-fx)+a[3*(y1*w+x1)+c]*fx;
                v[c]=(top*(1-fy)+bottom*fy)*scale+(7.0f+1.25f*c);
            }
            float neutral=.2126f*v[0]+.7152f*v[1]+.0722f*v[2];
            for(unsigned c=0;c<3;c++)v[c]=fmaxf(0,neutral+1.12f*(v[c]-neutral));
            float l2=.2126f*v[0]*v[0]+.7152f*v[1]*v[1]+.0722f*v[2]*v[2];
            float limit=.125f*255.0f*255.0f;
            float gain=l2>limit?sqrtf(limit/l2):1;
            float d=((float)dither4[y&3][x&3]+.5f)/16.0f-.5f;
            size_t i=4*(y*ow+x);
            for(unsigned c=0;c<3;c++)output[i+c]=SLBackdropByte(v[c]*gain,d);
            output[i+3]=255;
        }
    }
    free(a);return 1;
}
#endif
