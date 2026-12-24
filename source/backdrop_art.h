#ifndef SL_BACKDROP_ART_H
#define SL_BACKDROP_ART_H
#import <Cocoa/Cocoa.h>
#import <ImageIO/ImageIO.h>
#import "backdrop_filter.h"

static void SLBackdropFree(void *info,const void *data,size_t size){(void)info;(void)size;free((void *)data);}
static NSImage *SLBlurredImage(CGImageRef sharp){
    if(!sharp)return nil;
    size_t w=SL_BLUR_WIDTH,h=SL_BLUR_HEIGHT;
    size_t sw=CGImageGetWidth(sharp),sh=CGImageGetHeight(sharp);
    if(!sw||!sh)return nil;
    uint8_t *pixels=calloc(w*h,4);
    if(!pixels)return nil;
    CGColorSpaceRef color=CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    CGContextRef ctx=color?CGBitmapContextCreate(pixels,w,h,8,w*4,color,kCGImageAlphaPremultipliedLast|kCGBitmapByteOrder32Big):NULL;
    if(!ctx){if(color)CGColorSpaceRelease(color);free(pixels);return nil;}
    CGFloat scale=MAX((CGFloat)w/sw,(CGFloat)h/sh),dw=sw*scale,dh=sh*scale;
    CGContextSetRGBFillColor(ctx,0,0,0,1);CGContextFillRect(ctx,CGRectMake(0,0,w,h));
    CGContextSetInterpolationQuality(ctx,kCGInterpolationHigh);
    CGContextDrawImage(ctx,CGRectMake((w-dw)/2,(h-dh)/2,dw,dh),sharp);
    CGContextRelease(ctx);
    size_t ow=SL_BACKDROP_WIDTH,oh=SL_BACKDROP_HEIGHT;
    uint8_t *rendered=malloc(ow*oh*4);
    if(!rendered||!SLBackdropRender(pixels,w,h,rendered,ow,oh)){
        CGColorSpaceRelease(color);free(pixels);free(rendered);return nil;
    }
    free(pixels);
    CGDataProviderRef provider=CGDataProviderCreateWithData(NULL,rendered,ow*oh*4,SLBackdropFree);
    if(!provider){CGColorSpaceRelease(color);free(rendered);return nil;}
    CGImageRef result=CGImageCreate(ow,oh,8,32,ow*4,color,kCGImageAlphaPremultipliedLast|kCGBitmapByteOrder32Big,provider,NULL,true,kCGRenderingIntentDefault);
    CGDataProviderRelease(provider);CGColorSpaceRelease(color);
    NSImage *image=result?[[NSImage alloc] initWithCGImage:result size:NSMakeSize(ow,oh)]:nil;
    if(result)CGImageRelease(result);
    return image;
}
static NSImage *SLSharpHeader(NSData *data){
    if(!data.length||data.length>2*1024*1024)return nil;
    CGImageSourceRef src=CGImageSourceCreateWithData((__bridge CFDataRef)data,NULL);
    if(!src)return nil;
    NSDictionary *options=@{(__bridge NSString *)kCGImageSourceCreateThumbnailFromImageAlways:@YES,
                            (__bridge NSString *)kCGImageSourceCreateThumbnailWithTransform:@YES,
                            (__bridge NSString *)kCGImageSourceThumbnailMaxPixelSize:@640,
                            (__bridge NSString *)kCGImageSourceShouldCacheImmediately:@YES};
    CGImageRef image=CGImageSourceCreateThumbnailAtIndex(src,0,(__bridge CFDictionaryRef)options);
    CFRelease(src);
    if(!image)return nil;
    NSImage *sharp=[[NSImage alloc] initWithCGImage:image size:NSMakeSize(CGImageGetWidth(image),CGImageGetHeight(image))];
    CGImageRelease(image);return sharp;
}
#endif
