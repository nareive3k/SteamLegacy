#ifndef SL_DOWNLOAD_POLICY_H
#define SL_DOWNLOAD_POLICY_H
#include <stdbool.h>
typedef enum { SLDownloadPause, SLDownloadLimited, SLDownloadContinue } SLGameDownloadMode;
static inline long SLGameDownloadLimit(long limit, bool playing, SLGameDownloadMode mode) {
    if (playing && mode==SLDownloadLimited && (limit<=0 || limit>1024)) return 1024;
    return limit;
}
static inline bool SLMayResumeDownload(bool worker, bool locked, bool pending, bool cloud, bool playing, SLGameDownloadMode mode) {
    return !worker && !locked && !pending && !cloud && (!playing || mode!=SLDownloadPause);
}
#endif
