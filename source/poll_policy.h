#ifndef SL_POLL_POLICY_H
#define SL_POLL_POLICY_H
#include <stdbool.h>
/* All callers are on the main run loop. Zero means no repeating work timer. */
static inline double SLPollInterval(bool backend, bool launcher, bool gate, bool pending, bool game, bool stats) {
    if(backend || launcher || gate || pending) return 0.5;
    if(game || stats) return 2.0;
    return 0.0;
}
#endif
