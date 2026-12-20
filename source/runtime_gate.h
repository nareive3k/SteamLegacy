#ifndef SL_RUNTIME_GATE_H
#define SL_RUNTIME_GATE_H
#include <stdbool.h>
// A cold launch is not a login or Steamworks readiness check. The grace period
// merely avoids immediately starting a game while the client is initializing.
typedef struct { bool active; double started; int pid; double finishedAt; bool finishedSeen; } SLRuntimeGate;
static inline SLRuntimeGate SLRuntimeBegin(double now) {
    return (SLRuntimeGate){true, now, 0, 0, false};
}
static inline bool SLRuntimeExpired(SLRuntimeGate g, double now) {return g.active && now-g.started>=90.0;}
static inline bool SLRuntimeInFlight(SLRuntimeGate g, double now) {return g.active && !SLRuntimeExpired(g,now);}
static inline bool SLRuntimeObserve(SLRuntimeGate *g, int pid, bool finished, double now) {
    if(!g->active)return pid>0 && finished;
    if(SLRuntimeExpired(*g,now))return false;
    if(pid<=0 || !finished){g->pid=0;g->finishedSeen=false;return false;}
    if(!g->finishedSeen || g->pid!=pid){g->pid=pid;g->finishedAt=now;g->finishedSeen=true;return false;}
    if(now-g->finishedAt<20.0)return false;
    *g=(SLRuntimeGate){0};return true;
}
#endif
