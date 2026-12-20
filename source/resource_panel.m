#import "resource_panel.h"
#import "resource_math.h"
#import "cef_args.h"
#import <libproc.h>
#import <sys/proc_info.h>
#import <sys/resource.h>
#import <sys/sysctl.h>
#import <unistd.h>
#import <stdlib.h>
#import <mach/mach_time.h>
#import <dispatch/dispatch.h>

/* No process modification, subprocesses, or background timer. */
static NSString *SLFlagLabel(int result){return result<0?@"н/д":result?@"есть":@"нет";}
static NSString *SLCoreFlags(pid_t pid){
    int max=0;size_t len=sizeof(max);
    if(sysctlbyname("kern.argmax",&max,&len,NULL,0)!=0||max<16||max>4*1024*1024)return @"аргументы недоступны";
    char *buf=calloc(1,(size_t)max);if(!buf)return @"аргументы недоступны";
    int mib[]={CTL_KERN,KERN_PROCARGS2,pid};len=(size_t)max;
    NSString *result=@"аргументы недоступны";
    if(sysctl(mib,3,buf,&len,NULL,0)==0&&len<=(size_t)max){
        int small=SLArgHasFlag(buf,len,"steam://open/minigameslist"),open=SLArgHasFlag(buf,len,"+open"),gpu=SLArgHasFlag(buf,len,"-cef-disable-gpu");
        result=[NSString stringWithFormat:@"Small Mode URI: %@; +open: %@; disable-gpu: %@",SLFlagLabel(small),SLFlagLabel(open),SLFlagLabel(gpu)];
    }
    free(buf);return result;
}

static NSString *SLHelperFlags(pid_t pid) {
    int max=0;size_t len=sizeof(max);
    if(sysctlbyname("kern.argmax",&max,&len,NULL,0)!=0||max<16||max>4*1024*1024)return @"тип/флаги н/д";
    char *buf=calloc(1,(size_t)max);if(!buf)return @"тип/флаги н/д";
    int mib[]={CTL_KERN,KERN_PROCARGS2,pid};len=(size_t)max;
    NSString *result=@"тип/флаги н/д";
    if(sysctl(mib,3,buf,&len,NULL,0)==0&&len<=(size_t)max){
        int role=SLHelperRole(buf,len);
        NSArray *names=@[@"тип не указан/неизвестен",@"Renderer",@"GPU",@"Utility",@"Crashpad"];
        if(role>=0&&role<(int)names.count)result=[NSString stringWithFormat:@"%@; disable-gpu: %@; disable-gpu-compositing: %@",names[role],SLFlagLabel(SLArgHasFlag(buf,len,"--disable-gpu")),SLFlagLabel(SLArgHasFlag(buf,len,"--disable-gpu-compositing"))];
    }
    free(buf);return result;
}
static NSDictionary *SLSample(void) {
    int bytes=proc_listpids(PROC_UID_ONLY,(uint32_t)getuid(),NULL,0);
    if(bytes<=0)return nil;
    NSMutableDictionary *rows=[NSMutableDictionary dictionary];
    int capacity=bytes+256*(int)sizeof(pid_t); int actual=0;
    pid_t *pids=NULL;
    for(int attempt=0;attempt<3;attempt++) {
        pids=calloc(1,(size_t)capacity); if(!pids)return nil;
        actual=proc_listpids(PROC_UID_ONLY,(uint32_t)getuid(),pids,capacity);
        if(actual>0 && actual<capacity)break;
        free(pids);pids=NULL;if(actual<=0)return nil;capacity*=2;
    }
    if(!pids)return nil;
    mach_timebase_info_data_t tb; if(mach_timebase_info(&tb)!=KERN_SUCCESS){free(pids);return nil;}
    for(int i=0;i<actual/(int)sizeof(pid_t);i++) {
        pid_t pid=pids[i];if(pid<=0)continue;
        char path[PROC_PIDPATHINFO_MAXSIZE]={0};
        if(proc_pidpath(pid,path,(uint32_t)sizeof(path))<=0)continue;
        int kind=SLResourceKind(path);if(!kind)continue;
        struct rusage_info_v2 ru={0};
        BOOL ok=proc_pid_rusage(pid,RUSAGE_INFO_V2,(rusage_info_t *)&ru)==0;
        double t=(double)mach_absolute_time()*(double)tb.numer/(double)tb.denom/1e9;
        NSMutableDictionary *row=[@{@"kind":@(kind),@"ok":@(ok),@"time":@(t)} mutableCopy];
        if(ok){row[@"start"]=@(ru.ri_proc_start_abstime);row[@"cpu"]=@(ru.ri_user_time+ru.ri_system_time);row[@"rss"]=@(ru.ri_resident_size);row[@"foot"]=@(ru.ri_phys_footprint);}
        rows[@(pid)]=row;
    }
    free(pids);return rows;
}
static NSString *SLMiB(uint64_t n){return [NSString stringWithFormat:@"%.1f МиБ",(double)n/1048576.0];}
static NSString *SLReport(NSDictionary *first, NSDictionary *last) {
    if(!first||!last)return @"Не удалось получить список процессов. Повтори измерение.";
    if(!last.count)return @"Процессы Steam не обнаружены. Запусти игру или оригинальный Steam и обнови показатели.";
    unsigned cores=0,helpers=0,memCount=0,cpuCount=0;uint64_t rss=0,foot=0;double cpu=0,coreCPU=0,helperCPU=0;
    for(NSNumber *pid in last){NSDictionary *r=last[pid],*prev=first[pid];int kind=[r[@"kind"] intValue];if(kind==1)cores++;else helpers++;
        if(![r[@"ok"] boolValue])continue;
        rss+=[r[@"rss"] unsignedLongLongValue];foot+=[r[@"foot"] unsignedLongLongValue];memCount++;
        if(![prev[@"ok"] boolValue] || [prev[@"kind"] intValue]!=kind)continue;
        double v=SLResourceCPU([prev[@"start"] unsignedLongLongValue],[r[@"start"] unsignedLongLongValue],[prev[@"cpu"] unsignedLongLongValue],[r[@"cpu"] unsignedLongLongValue],[r[@"time"] doubleValue]-[prev[@"time"] doubleValue]);
        if(v<0)continue;cpuCount++;cpu+=v;if(kind==1)coreCPU+=v;else helperCPU+=v;
    }
    BOOL sameSet=first.count==last.count;for(NSNumber *pid in first)if(!last[pid])sameSet=NO;
    BOOL completeCPU=cpuCount==last.count&&sameSet;
    NSString *cpuText=cpuCount?[NSString stringWithFormat:@"%.2f%% (ядро %.2f%% / helper %.2f%%)%@",cpu,coreCPU,helperCPU,completeCPU?@"":@" — неполный замер"]:@"Недоступно";
    NSString *footText=memCount?SLMiB(foot):@"Недоступно";
    NSString *rssText=memCount?SLMiB(rss):@"Недоступно";
    struct xsw_usage sw={0};size_t len=sizeof(sw);
    NSString *swap=sysctlbyname("vm.swapusage",&sw,&len,NULL,0)==0&&len==sizeof(sw)?SLMiB(sw.xsu_used):@"Недоступно";
    struct rusage_info_v2 selfRU={0};NSString *own=proc_pid_rusage(getpid(),RUSAGE_INFO_V2,(rusage_info_t *)&selfRU)==0?SLMiB(selfRU.ri_phys_footprint):@"Недоступно";
    NSMutableString *s=[NSMutableString stringWithFormat:@"CPU Steam: %@\nFootprint (сумма): %@\nRSS (сумма): %@\nПроцессы: %u ядро / %u WebHelper\nДоступность: RAM %u/%lu, CPU %u/%lu\nSwap системы: %@\nFootprint SteamLegacy: %@\n",cpuText,footText,rssText,cores,helpers,memCount,(unsigned long)last.count,cpuCount,(unsigned long)last.count,swap,own];
    if(!completeCPU||memCount!=last.count)[s appendString:@"Внимание: часть данных недоступна или процессы изменились.\n"];
    if(!cores)[s appendString:@"Основной процесс Steam не обнаружен; результат неполный.\n"];
    [s appendString:@"\nSmall Mode: сохранённый режим Steam; автоматический запрос выключен.\n"];
    for(NSNumber *pid in last)if([last[pid][@"kind"] intValue]==1)[s appendFormat:@"Аргументы ядра PID %@: %@\n",pid,SLCoreFlags([pid intValue])];
    [s appendString:@"Аргументы не доказывают, что Small Mode активен или GPU ускорение работает.\n\nFootprint по процессам (МиБ):\n"];
    NSArray *sorted=[[last allKeys] sortedArrayUsingComparator:^NSComparisonResult(NSNumber *a,NSNumber *b){return [(last[b][@"foot"]?:@0) compare:(last[a][@"foot"]?:@0)];}];
    for(NSNumber *pid in sorted){NSDictionary *r=last[pid];BOOL core=[r[@"kind"] intValue]==1;
        [s appendFormat:@"PID %@ %@: %@\n",pid,core?@"ядро":@"helper",[r[@"ok"] boolValue]?SLMiB([r[@"foot"] unsignedLongLongValue]):@"н/д"];
        if(!core)[s appendFormat:@"  %@\n",SLHelperFlags([pid intValue])];
    }
    [s appendString:@"\nТипы и GPU-флаги helper — по argv; не подтверждают фактическое использование GPU.\n"];
    [s appendString:@"\nCPU: % одного логического ядра, интервал ~1 с.\nFootprint: сумма отдельных процессов, не групповой footprint.\nRSS может повторно учитывать общие страницы."];
    return s;
}
@interface SLResourcePanel ()
@property(nonatomic,strong) NSPanel *panel;
@property(nonatomic,strong) NSTextView *output;
@property(nonatomic,strong) NSButton *refreshButton;
@property(nonatomic) BOOL busy;
- (void)refresh:(id)sender;
@end
@implementation SLResourcePanel
- (void)show {
    if(!self.panel){
        self.panel=[[NSPanel alloc] initWithContentRect:NSMakeRect(0,0,650,510) styleMask:NSWindowStyleMaskTitled|NSWindowStyleMaskClosable backing:NSBackingStoreBuffered defer:NO];
        self.panel.releasedWhenClosed=NO;self.panel.title=@"SteamLegacy — Ресурсы";self.panel.hidesOnDeactivate=NO;
        NSTextField *hint=[NSTextField labelWithString:@"Разовый замер по запросу. Фоновый мониторинг выключен."];
        hint.frame=NSMakeRect(18,477,614,22);[self.panel.contentView addSubview:hint];
        NSScrollView *scroll=[[NSScrollView alloc] initWithFrame:NSMakeRect(18,54,614,416)];scroll.hasVerticalScroller=YES;scroll.borderType=NSBezelBorder;
        self.output=[[NSTextView alloc] initWithFrame:scroll.contentView.bounds];self.output.editable=NO;self.output.selectable=YES;self.output.richText=NO;self.output.font=[NSFont userFixedPitchFontOfSize:12];self.output.verticallyResizable=YES;self.output.autoresizingMask=NSViewWidthSizable;self.output.textContainer.widthTracksTextView=YES;scroll.documentView=self.output;[self.panel.contentView addSubview:scroll];
        self.refreshButton=[[NSButton alloc] initWithFrame:NSMakeRect(18,12,152,34)];self.refreshButton.title=@"Обновить";self.refreshButton.bezelStyle=NSBezelStyleRounded;self.refreshButton.target=self;self.refreshButton.action=@selector(refresh:);[self.panel.contentView addSubview:self.refreshButton];
        [self.panel center];
    }
    [self.panel makeKeyAndOrderFront:nil];[self refresh:nil];
}
- (void)refresh:(id)sender {
    (void)sender;if(self.busy||!self.panel.isVisible)return;self.busy=YES;self.refreshButton.enabled=NO;self.output.string=@"Измерение…";
    dispatch_queue_t q=dispatch_get_global_queue(QOS_CLASS_UTILITY,0);
    dispatch_async(q,^{ @autoreleasepool {
        NSDictionary *first=SLSample();
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW,(int64_t)NSEC_PER_SEC),dispatch_get_main_queue(),^{
            if(!self.panel.isVisible){self.busy=NO;self.refreshButton.enabled=YES;return;}
            dispatch_async(q,^{ @autoreleasepool {
                NSString *result=SLReport(first,SLSample());
                dispatch_async(dispatch_get_main_queue(),^{self.busy=NO;self.refreshButton.enabled=YES;self.output.string=[result stringByAppendingFormat:@"\n\nРабочий таймер SteamLegacy: %@",self.workPollInterval>0?[NSString stringWithFormat:@"%.1f с",self.workPollInterval]:@"выключен"];});
            }});
        });
    }});
}
@end
