"""Smoothed progress of the current downloader counter, not a global byte tally."""
from collections import deque

class Meter:
    def __init__(self):
        self.samples=deque();self.last=None
    def update(self,done,total,now):
        done,total=int(done),int(total)
        if total<=0 or done<0 or done>total:
            self.samples.clear();self.last=None;return None
        if self.last and (total!=self.last[1] or done<self.last[0] or now<=self.last[2]):self.samples.clear()
        self.last=(done,total,now)
        self.samples.append((now,done))
        while len(self.samples)>1 and self.samples[1][0]<=now-12:self.samples.popleft()
        elapsed=now-self.samples[0][0];delta=done-self.samples[0][1]
        rate=delta/elapsed if elapsed>=4 and delta>0 else None
        if len(self.samples)>1 and now-self.samples[-2][0]>15:rate=None
        eta=(total-done)/rate if rate and elapsed>=8 and done<total else None
        return done,total,rate,eta

def duration(seconds):
    if seconds is None:return 'уточняется'
    minutes=max(1,round(seconds/60))
    return ('%d ч %02d мин'%divmod(minutes,60)) if minutes>=60 else '~%d мин'%minutes
