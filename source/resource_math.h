#ifndef SL_RESOURCE_MATH_H
#define SL_RESOURCE_MATH_H
#include <stdint.h>
#include <string.h>
#include <ctype.h>
#include <stddef.h>
/* Same executable-name and path rules as the validated Resource Probe 0.2. */
static inline int SLResourceKind(const char *path) {
    char lower[4096]; size_t n=strlen(path);
    if(n>=sizeof lower) return 0;
    for(size_t i=0;i<=n;i++) lower[i]=(char)tolower((unsigned char)path[i]);
    if(!strstr(lower,"/steam.app/") && !strstr(lower,"/steam.appbundle/") && !strstr(lower,"/library/application support/steam/")) return 0;
    const char *name=strrchr(lower,'/'); if(!name)return 0; name++;
    if(!strcmp(name,"steam")||!strcmp(name,"steam_osx"))return 1;
    if(!strcmp(name,"steamwebhelper")||!strcmp(name,"steam helper")||!strncmp(name,"steam helper (",14))return 2;
    return 0;
}
static inline double SLResourceCPU(uint64_t oldStart,uint64_t newStart,uint64_t oldCPU,uint64_t newCPU,double seconds) {
    if(oldStart!=newStart || !oldStart || newCPU<oldCPU || !(seconds>0))return -1;
    return (double)(newCPU-oldCPU)/1e9/seconds*100.0;
}
#endif
