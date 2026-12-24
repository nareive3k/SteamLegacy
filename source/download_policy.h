#ifndef SL_DOWNLOAD_POLICY_H
#define SL_DOWNLOAD_POLICY_H
#include <stdbool.h>
typedef enum { SLDownloadPause, SLDownloadLimited, SLDownloadContinue } SLGameDownloadMode;
static inline long SLGameDownloadLimit(long limit, bool playing, SLGameDownloadMode mode) {
    (void)limit; (void)playing; (void)mode; return 0;
}
static inline bool SLMayResumeDownload(bool worker, bool locked, bool pending, bool cloud, bool playing, SLGameDownloadMode mode) {
    (void)playing; (void)mode; return !worker && !locked && !pending && !cloud;
}
#endif
