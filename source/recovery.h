#ifndef SL_RECOVERY_H
#define SL_RECOVERY_H
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
/* Exact identity: PID alone can be reused. No signal or process mutation. */
static inline bool SLRecoveryMatches(int savedPid, int livePid, uint64_t savedSec, uint64_t liveSec, uint64_t savedUsec, uint64_t liveUsec, const char *savedPath, const char *livePath) {
    return savedPid>0 && savedPid==livePid && savedSec>0 && savedSec==liveSec && savedUsec<1000000 && savedUsec==liveUsec && savedPath && livePath && savedPath[0]=='/' && strcmp(savedPath,livePath)==0;
}
#endif
