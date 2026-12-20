#ifndef SL_COMPLETION_POLICY_H
#define SL_COMPLETION_POLICY_H
#include <stdbool.h>
static inline bool SLWorkerCompleted(int exitCode, bool done, bool cancelled) {
    return exitCode == 0 && done && !cancelled;
}
static inline bool SLWorkerSucceeded(int exitCode, bool done, bool ok, bool cancelled) {
    return SLWorkerCompleted(exitCode,done,cancelled) && ok;
}
#endif
