#ifndef SL_CEF_ARGS_H
#define SL_CEF_ARGS_H
#include <stddef.h>
#include <string.h>
/* Darwin KERN_PROCARGS2: argc, executable path, padding, argv, then env.
 * Return -1 if unavailable/malformed, 0 absent, 1 exact argv match.
 * Never inspect environment strings or emit raw arguments. */
static inline int SLArgHasFlag(const void *buf, size_t len, const char *flag) {
    if (!buf || !flag || len < sizeof(int)) return -1;
    int argc; memcpy(&argc,buf,sizeof(argc));
    if(argc<=0 || (size_t)argc>len) return -1;
    const char *p=(const char *)buf+sizeof(argc), *end=(const char *)buf+len;
    const char *z=memchr(p,0,(size_t)(end-p)); if(!z || z==p)return -1;
    p=z+1; while(p<end && *p==0)++p;
    int found=0;
    for(int i=0;i<argc;i++){
        if(p>=end)return -1;
        z=memchr(p,0,(size_t)(end-p)); if(!z)return -1;
        if(i>0 && (size_t)(z-p)==strlen(flag) && !memcmp(p,flag,(size_t)(z-p)))found=1;
        p=z+1;
    }
    return found;
}
/* Known Chromium process types only. Do not expose arbitrary argv. */
static inline int SLHelperRole(const void *buf, size_t len) {
    const char *roles[]={"--type=renderer","--type=gpu-process","--type=utility","--type=crashpad-handler"};
    int role=0;
    for(int i=0;i<4;i++) {
        int found=SLArgHasFlag(buf,len,roles[i]);
        if(found<0)return -1;
        if(found){if(role)return -1;role=i+1;}
    }
    return role; /* no recognized type, not proof of browser role */
}
#endif
