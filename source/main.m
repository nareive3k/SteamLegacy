#import <Cocoa/Cocoa.h>
#import <CoreImage/CoreImage.h>
#import <QuartzCore/QuartzCore.h>
#import <ImageIO/ImageIO.h>
#import "runtime_gate.h"
#import "poll_policy.h"
#import "download_policy.h"
#import "completion_policy.h"
#import "resource_panel.h"
#import "recovery.h"
#import "backdrop_art.h"
#import <libproc.h>
#import <sys/proc_info.h>
#import <sys/proc.h>
#import <sys/file.h>
#import <fcntl.h>
#import <unistd.h>
#import <errno.h>
#import <limits.h>

// A small native palette: the backend and all operational selectors stay intact.
static NSColor *SLColor(unsigned rgb) {
    return [NSColor colorWithSRGBRed:((rgb>>16)&255)/255.0 green:((rgb>>8)&255)/255.0 blue:(rgb&255)/255.0 alpha:1];
}
static NSColor *SLWindowBackground(void) { return SLColor(0x151b26); }
static NSColor *SLText(void){return SLColor(0xf5f7fb);}
static NSColor *SLSecondaryText(void){return SLColor(0xe4e7ed);}
static NSColor *SLTint(unsigned rgb,CGFloat alpha){
    if([NSWorkspace sharedWorkspace].accessibilityDisplayShouldReduceTransparency)alpha=1;
    return [SLColor(rgb) colorWithAlphaComponent:alpha];
}
static NSColor *SLGlassTint(unsigned rgb,CGFloat alpha,unsigned opaqueFallback){
    if([NSWorkspace sharedWorkspace].accessibilityDisplayShouldReduceTransparency)return SLColor(opaqueFallback);
    return [SLColor(rgb) colorWithAlphaComponent:alpha];
}
@interface SLBackdropView : NSView
@property (nonatomic,strong) NSImage *currentArtwork;
- (void)setArtwork:(NSImage *)image;
@end
@implementation SLBackdropView
- (instancetype)initWithFrame:(NSRect)frame {
    self=[super initWithFrame:frame];
    if(self){
        self.wantsLayer=YES;self.layer.masksToBounds=YES;self.layer.backgroundColor=SLWindowBackground().CGColor;
        self.layer.contentsGravity=kCAGravityResizeAspectFill;self.layer.contentsScale=1;
        self.layer.minificationFilter=kCAFilterLinear;self.layer.magnificationFilter=kCAFilterLinear;
        self.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;[self setAccessibilityHidden:YES];
    }
    return self;
}
- (NSView *)hitTest:(NSPoint)point{(void)point;return nil;}
- (void)setArtwork:(NSImage *)image {
    if(self.currentArtwork==image)return;self.currentArtwork=image;
    CGImageRef cg=image?[image CGImageForProposedRect:NULL context:nil hints:nil]:NULL;
    [CATransaction begin];[CATransaction setDisableActions:YES];self.layer.contents=cg?(__bridge id)cg:nil;[CATransaction commit];
}
@end
static void SLLibraryCorners(NSView *view, CGFloat radius, BOOL clip) {
    view.wantsLayer=YES;
    view.layer.cornerRadius=radius;
    view.layer.masksToBounds=clip;
}
// Four disjoint exterior contour bands. The interior is completely clear;
// no shadowPath blur, rasterization timer or live backdrop sampling.
static NSString *const SLEdgeShadowName=@"SLEdgeShadow6087";
static CALayer *SLEdgeShadowLayer(NSView *view) {
    for(CALayer *layer in view.layer.sublayers)if([layer.name isEqualToString:SLEdgeShadowName])return layer;
    return nil;
}
static void SLRemoveEdgeShadow(NSView *view) {
    [CATransaction begin];[CATransaction setDisableActions:YES];
    [SLEdgeShadowLayer(view) removeFromSuperlayer];[CATransaction commit];
}
static void SLSoftShadow(NSView *view, NSRect outline, CGFloat corner, BOOL panel) {
    if(NSIsEmptyRect(outline))return;
    view.wantsLayer=YES;
    CALayer *layer=view.layer;
    CGFloat step=panel?1.5:0.75,extent=step*4;
    NSRect frame=NSInsetRect(layer.bounds,-extent,-extent);
    NSRect inner=NSOffsetRect(outline,-NSMinX(frame),-NSMinY(frame));
    static const CGFloat opacity[4]={.14,.085,.043,.018};
    [CATransaction begin];[CATransaction setDisableActions:YES];
    [SLEdgeShadowLayer(view) removeFromSuperlayer];
    layer.masksToBounds=NO;
    CALayer *edge=[CALayer layer];edge.name=SLEdgeShadowName;edge.frame=frame;edge.masksToBounds=NO;
    for(NSUInteger i=0;i<4;i++){
        CGFloat inside=step*i,outside=step*(i+1);
        CGMutablePathRef ring=CGPathCreateMutable();if(!ring)continue;
        CGPathAddRoundedRect(ring,NULL,NSInsetRect(inner,-outside,-outside),corner+outside,corner+outside);
        CGPathAddRoundedRect(ring,NULL,NSInsetRect(inner,-inside,-inside),corner+inside,corner+inside);
        CAShapeLayer *band=[CAShapeLayer layer];band.frame=edge.bounds;band.path=ring;band.fillRule=kCAFillRuleEvenOdd;
        band.fillColor=[SLColor(0x171820) colorWithAlphaComponent:opacity[i]].CGColor;
        [edge addSublayer:band];CGPathRelease(ring);
    }
    [layer insertSublayer:edge atIndex:0];
    [CATransaction commit];
}

static NSRect SLLibraryControlRect(NSView *view) { return NSInsetRect(view.bounds,2,3); }
static void SLDrawLibraryControlPlate(NSView *view, BOOL pressed) {
    NSBezierPath *path=[NSBezierPath bezierPathWithRoundedRect:SLLibraryControlRect(view) xRadius:8 yRadius:8];
    [SLGlassTint(pressed?0x868085:0x99939a,pressed?0.14:0.10,pressed?0x5c5758:0x3c393d) setFill];[path fill];
    [SLTint(0xc5c5ca,0.25) setStroke];[path setLineWidth:1];[path stroke];
}

// A plain AppKit text editor inside the shared search/filter shape. Draw a
// single icon ourselves instead of combining a native search bezel and ours.
@interface SLLibrarySearchBox : NSView
@property (nonatomic,strong) NSTextField *field;
@property (nonatomic,strong) NSButton *clearButton;
- (void)layoutSearchContent;
@end
@implementation SLLibrarySearchBox
- (instancetype)initWithFrame:(NSRect)frame {
    self=[super initWithFrame:frame];
    if(self){
        _field=[[NSTextField alloc] initWithFrame:NSZeroRect];
        _field.bezeled=NO;_field.bordered=NO;_field.drawsBackground=NO;
        _field.font=[NSFont systemFontOfSize:13];_field.focusRingType=NSFocusRingTypeNone;
        _field.cell.usesSingleLineMode=YES;
        _field.textColor=SLText();
        _field.placeholderAttributedString=[[NSAttributedString alloc] initWithString:@"Поиск по названию или AppID" attributes:@{NSForegroundColorAttributeName:SLSecondaryText()}];
        _field.accessibilityLabel=@"Поиск игр";
        [self addSubview:_field];
        _clearButton=[[NSButton alloc] initWithFrame:NSZeroRect];
        _clearButton.bordered=NO;_clearButton.title=@"×";_clearButton.font=[NSFont systemFontOfSize:15];
        _clearButton.accessibilityLabel=@"Очистить поиск";_clearButton.hidden=YES;
        [self addSubview:_clearButton];
        [self layoutSearchContent];
    }
    return self;
}
- (void)layoutSearchContent {
    NSRect rect=SLLibraryControlRect(self);
    self.field.frame=NSMakeRect(NSMinX(rect)+25,NSMidY(rect)-9,MAX(1,NSWidth(rect)-50),18);
    self.clearButton.frame=NSMakeRect(NSMaxX(rect)-23,NSMidY(rect)-10,20,20);
}
- (void)setFrameSize:(NSSize)size {
    [super setFrameSize:size];
    [self layoutSearchContent];
    if(SLEdgeShadowLayer(self))SLSoftShadow(self,SLLibraryControlRect(self),8,NO);
}
- (void)mouseDown:(NSEvent *)event { [self.window makeFirstResponder:self.field]; }
- (void)drawRect:(NSRect)dirty {
    SLDrawLibraryControlPlate(self,NO);
    NSRect rect=SLLibraryControlRect(self);
    CGFloat cy=NSMidY(rect),x=NSMinX(rect)+10;
    NSBezierPath *lens=[NSBezierPath bezierPathWithOvalInRect:NSMakeRect(x,cy-3,8,8)];
    [lens moveToPoint:NSMakePoint(x+7,cy-2)];
    [lens lineToPoint:NSMakePoint(x+11,cy-6)];
    [lens setLineWidth:1.2];[lens setLineCapStyle:NSRoundLineCapStyle];
    [SLSecondaryText() setStroke];[lens stroke];
    if(self.field.currentEditor){
        NSBezierPath *focus=[NSBezierPath bezierPathWithRoundedRect:rect xRadius:8 yRadius:8];
        [SLColor(0x9fc8ff) setStroke];[focus setLineWidth:1.5];[focus stroke];
    }
}
@end

@interface SLShadowCover : NSImageView
@end
@implementation SLShadowCover
- (void)setImage:(NSImage *)image {
    [super setImage:image];
    NSSize size=image.size;
    if(!image||size.width<=0||size.height<=0){
        SLRemoveEdgeShadow(self);
        return;
    }
    NSRect b=self.bounds;
    CGFloat scale=MIN(NSWidth(b)/size.width,NSHeight(b)/size.height);
    CGFloat w=size.width*scale,h=size.height*scale;
    // Use the fitted image, not the transparent margins of its image view.
    SLSoftShadow(self,NSMakeRect(NSMidX(b)-w/2,NSMidY(b)-h/2,w,h),10,NO);
}
- (void)drawRect:(NSRect)dirty {
    NSSize size=self.image.size;NSRect b=self.bounds;
    if(self.image&&size.width>0&&size.height>0){
        CGFloat scale=MIN(NSWidth(b)/size.width,NSHeight(b)/size.height),w=size.width*scale,h=size.height*scale;
        [NSGraphicsContext saveGraphicsState];
        [[NSBezierPath bezierPathWithRoundedRect:NSMakeRect(NSMidX(b)-w/2,NSMidY(b)-h/2,w,h) xRadius:10 yRadius:10] addClip];
        [super drawRect:dirty];[NSGraphicsContext restoreGraphicsState];
    }else [super drawRect:dirty];
}
@end

@interface SLLibraryTable : NSTableView
@end
@implementation SLLibraryTable
- (BOOL)isOpaque { return NO; }
- (void)keyDown:(NSEvent *)event {
    // Return and keypad Enter replace the removed Open Card button.
    if((event.keyCode==36||event.keyCode==76)&&
       !(event.modifierFlags&(NSEventModifierFlagCommand|NSEventModifierFlagControl|NSEventModifierFlagOption))&&
       self.selectedRow>=0&&self.action){
        if(!event.isARepeat)[self sendAction:self.action to:self.target];
        return;
    }
    [super keyDown:event];
}
@end

// Clickable text headings live outside the scroll view.
static const CGFloat SLLibraryArtLeading = 13;
@interface SLColumnTitleButton : NSButton
@end
@implementation SLColumnTitleButton
- (void)drawRect:(NSRect)dirty {
    NSDictionary *attrs=@{NSFontAttributeName:[NSFont systemFontOfSize:12 weight:NSFontWeightMedium],
                          NSForegroundColorAttributeName:SLSecondaryText()};
    NSRect rect=self.bounds;
    NSSize size=[self.title sizeWithAttributes:attrs];
    CGFloat x=self.tag==0?NSMinX(rect)+SLLibraryArtLeading:NSMidX(rect)-size.width/2;
    [self.title drawAtPoint:NSMakePoint(x,NSMidY(rect)-size.height/2) withAttributes:attrs];
}
@end

@interface SLLibraryOSLabel : NSTextField
@end
@implementation SLLibraryOSLabel
- (void)drawRect:(NSRect)dirty {
    // When it is present, Mac itself sits on the same axis as the OS header.
    NSString *value=self.stringValue;
    NSRange mac=[value rangeOfString:@"Mac"];
    if(mac.location==NSNotFound){[super drawRect:dirty];return;}
    NSString *before=[value substringToIndex:mac.location];
    NSString *after=[value substringFromIndex:NSMaxRange(mac)];
    NSDictionary *attrs=@{NSFontAttributeName:self.font,NSForegroundColorAttributeName:self.textColor};
    NSSize middle=[@"Mac" sizeWithAttributes:attrs];
    CGFloat left=[before sizeWithAttributes:attrs].width,right=[after sizeWithAttributes:attrs].width;
    if(MAX(left,right)+middle.width/2+1>NSWidth(self.bounds)/2){[super drawRect:dirty];return;}
    CGFloat x=NSMidX(self.bounds)-middle.width/2-left;
    [value drawAtPoint:NSMakePoint(x,NSMidY(self.bounds)-middle.height/2) withAttributes:attrs];
}
@end

@interface SLLibraryRow : NSTableRowView
@end
@implementation SLLibraryRow
- (BOOL)isOpaque { return NO; }
- (NSBackgroundStyle)interiorBackgroundStyle { return NSBackgroundStyleDark; }
- (void)drawTile:(NSColor *)colour {
    NSRect tile=NSInsetRect(self.bounds,4,3);
    NSBezierPath *path=[NSBezierPath bezierPathWithRoundedRect:tile xRadius:8 yRadius:8];
    // Shadows stay within the existing row gaps and never darken the glass.
    const CGFloat opacity[3]={.14,.075,.026};
    for(NSUInteger i=0;i<3;i++){
        CGFloat inside=.8*i,outside=.8*(i+1);
        NSBezierPath *ring=[NSBezierPath bezierPathWithRoundedRect:NSInsetRect(tile,-outside,-outside) xRadius:8+outside yRadius:8+outside];
        [ring appendBezierPath:[NSBezierPath bezierPathWithRoundedRect:NSInsetRect(tile,-inside,-inside) xRadius:8+inside yRadius:8+inside]];
        ring.windingRule=NSEvenOddWindingRule;
        [[SLColor(0x171820) colorWithAlphaComponent:opacity[i]] setFill];[ring fill];
    }
    [colour setFill];[path fill];
    [SLTint(0xc5c5ca,self.isSelected?.22:.13) setStroke];path.lineWidth=.65;[path stroke];
}
- (void)drawBackgroundInRect:(NSRect)dirty {
    if(self.isSelected&&self.selectionHighlightStyle!=NSTableViewSelectionHighlightStyleNone)return;
    [self drawTile:SLGlassTint(0xb2adb3,0.085,0x303036)];
}
- (void)drawSelectionInRect:(NSRect)dirty {
    if(self.selectionHighlightStyle==NSTableViewSelectionHighlightStyleNone)return;
    [self drawTile:SLGlassTint(0x9a613d,0.23,0x82563b)];
}
@end

@interface SLPrimaryButton : NSButton
@end
@implementation SLPrimaryButton
- (void)drawRect:(NSRect)dirty {
    NSRect rect=NSInsetRect(self.bounds,3,3);
    NSBezierPath *path=[NSBezierPath bezierPathWithRoundedRect:rect xRadius:9 yRadius:9];
    [SLColor(!self.enabled?0x454246:self.cell.isHighlighted?0xf88e40:0xffa052) setFill];[path fill];
    NSDictionary *attrs=@{NSFontAttributeName:self.font?:[NSFont boldSystemFontOfSize:15],
                          NSForegroundColorAttributeName:SLColor(self.enabled?0x321907:0xe1e1e4)};
    NSSize size=[self.title sizeWithAttributes:attrs];
    [self.title drawAtPoint:NSMakePoint(NSMidX(rect)-size.width/2,NSMidY(rect)-size.height/2) withAttributes:attrs];
}
- (NSRect)focusRingMaskBounds { return NSInsetRect(self.bounds,3,3); }
- (void)drawFocusRingMask {
    [[NSBezierPath bezierPathWithRoundedRect:self.focusRingMaskBounds xRadius:9 yRadius:9] fill];
}
@end

@interface SLSecondaryButton : NSButton
@end
@implementation SLSecondaryButton
- (void)drawRect:(NSRect)dirty {
    (void)dirty;NSRect rect=SLLibraryControlRect(self);
    SLDrawLibraryControlPlate(self,self.cell.isHighlighted);
    NSDictionary *attrs=@{NSFontAttributeName:self.font?:[NSFont systemFontOfSize:13],
                          NSForegroundColorAttributeName:self.enabled?SLText():SLSecondaryText()};
    NSSize size=[self.title sizeWithAttributes:attrs];
    [self.title drawAtPoint:NSMakePoint(NSMidX(rect)-size.width/2,NSMidY(rect)-size.height/2) withAttributes:attrs];
}
- (NSRect)focusRingMaskBounds{return SLLibraryControlRect(self);}
- (void)drawFocusRingMask {[[NSBezierPath bezierPathWithRoundedRect:self.focusRingMaskBounds xRadius:8 yRadius:8] fill];}
@end

// Keep AppKit's popup and keyboard handling, but center its visible title.
@interface SLCenteredLibraryFilter : NSPopUpButton
@end
@implementation SLCenteredLibraryFilter
- (void)drawRect:(NSRect)dirty {
    NSRect rect=SLLibraryControlRect(self);
    SLDrawLibraryControlPlate(self,self.cell.isHighlighted);
    NSString *title=self.titleOfSelectedItem?:@"";
    NSDictionary *attrs=@{NSFontAttributeName:[NSFont systemFontOfSize:13],
                          NSForegroundColorAttributeName:self.enabled?SLText():SLSecondaryText()};
    NSSize size=[title sizeWithAttributes:attrs];
    [title drawAtPoint:NSMakePoint(NSMidX(rect)-size.width/2,NSMidY(rect)-size.height/2) withAttributes:attrs];
}
- (NSRect)focusRingMaskBounds { return SLLibraryControlRect(self); }
- (void)drawFocusRingMask {
    [[NSBezierPath bezierPathWithRoundedRect:self.focusRingMaskBounds xRadius:8 yRadius:8] fill];
}
@end

// Non-opaque painted glass: it does not sample the backdrop or create a blur.
@interface SLGlassPanel : NSView
@property(nonatomic,strong) NSColor *fillColor;
@property(nonatomic) CGFloat radius;
@end
@implementation SLGlassPanel
- (BOOL)isOpaque{return NO;}
- (instancetype)initWithFrame:(NSRect)frame {
    self=[super initWithFrame:frame];
    if(self){self.wantsLayer=YES;self.layer.opaque=NO;self.layer.backgroundColor=[NSColor clearColor].CGColor;}
    return self;
}
- (NSView *)hitTest:(NSPoint)point{(void)point;return nil;}
- (void)drawRect:(NSRect)dirty {
    (void)dirty;NSRect bounds=self.radius>0?NSInsetRect(self.bounds,.5,.5):self.bounds;
    NSBezierPath *path=[NSBezierPath bezierPathWithRoundedRect:bounds xRadius:self.radius yRadius:self.radius];
    [self.fillColor setFill];[path fill];
    if(self.radius>0){[SLTint(0xc5c5ca,.20) setStroke];path.lineWidth=1;[path stroke];}
}
@end

@interface SLPageView : NSView
@property (nonatomic) BOOL mouseBlocked;
@property (nonatomic) NSPoint openingClick;
@property (nonatomic) NSTimeInterval repeatGuardUntil;
@end
@implementation SLPageView
- (BOOL)isOpaque{return NO;}
- (instancetype)initWithFrame:(NSRect)frame {
    self=[super initWithFrame:frame];
    if(self){self.wantsLayer=YES;self.layer.opaque=NO;self.layer.backgroundColor=[NSColor clearColor].CGColor;}
    return self;
}
- (NSView *)hitTest:(NSPoint)point {
    if(self.mouseBlocked)return nil;
    NSEvent *event=NSApp.currentEvent;
    if(event.window==self.window&&event.type==NSEventTypeLeftMouseDown&&
       event.timestamp<=self.repeatGuardUntil){
        NSPoint p=event.locationInWindow, q=self.openingClick;
        CGFloat dx=p.x-q.x,dy=p.y-q.y;
        if(dx*dx+dy*dy<=36)return self;
    }
    return [super hitTest:point];
}
@end

@interface Controller : NSObject <NSApplicationDelegate, NSTableViewDataSource, NSTableViewDelegate, NSTextFieldDelegate, NSWindowDelegate>
@property (nonatomic, strong) NSWindow *window;
@property (nonatomic,strong) SLPageView *welcomePage, *libraryPage, *gamePage, *activePage;
@property (nonatomic,strong) NSView *uiParent;
@property (nonatomic,copy) NSString *cardApp;
@property (nonatomic,strong) NSTextField *qrPlaceholder;
@property (nonatomic) BOOL inGameCard, loginAttempted;
@property (nonatomic) NSUInteger transitionToken;
- (void)updateNavigation;
- (void)openGameCard:(id)sender;
@property (nonatomic,strong) NSPanel *downloadsPanel;
@property (nonatomic,strong) NSTextView *downloadsText;
- (void)updateDownloadsPanel;
- (NSString *)downloadName:(NSString *)app;
- (void)compatInfo:(id)sender;
- (void)queueDialog:(id)sender;
@property (nonatomic, strong) NSTextField *statusLabel, *accountLabel, *appID, *branch, *depot, *manifest;
@property (nonatomic,strong) NSTextField *libraryTitle, *libraryCount, *libraryEmpty, *coverPlaceholder;
@property (nonatomic,strong) NSView *libraryHeader;
@property (nonatomic,copy) NSArray<SLColumnTitleButton *> *libraryHeadings;
@property (nonatomic, strong) NSTableView *table;
@property (nonatomic,strong) NSScrollView *libraryScroll;
@property (nonatomic) BOOL splitVisible;
@property (nonatomic) NSUInteger splitToken;
@property (nonatomic, strong) NSImageView *qr;
@property (nonatomic, strong) NSProgressIndicator *progress;
@property (nonatomic, strong) NSArray *games;
@property (nonatomic, strong) NSString *root, *python, *lastFolder, *lastQR;
@property (nonatomic, strong) NSTask *task;
@property (nonatomic, strong) NSString *workerStateName;
@property (nonatomic, strong) NSMutableArray *runningGames;
@property (nonatomic, strong) NSMutableDictionary *recoveryRecords, *recoveredGames;
@property (nonatomic) NSUInteger recoverySkipped;
@property (nonatomic, strong) NSTimer *timer;
@property (nonatomic, strong) NSButton *loginButton, *refreshButton, *downloadButton, *logoutButton, *cloudButton;
@property (nonatomic, strong) NSArray *allGames, *installs, *versions;
@property (nonatomic,strong) SLLibrarySearchBox *searchSurface;
@property (nonatomic,strong) NSTextField *search;
@property (nonatomic, strong) NSPopUpButton *installPicker, *versionPicker;
@property (nonatomic, strong) NSImageView *cover;
@property (nonatomic, strong) NSString *operation, *pausedFolder, *manualFolder;
@property (nonatomic,strong) NSCache *covers,*backdrops;
@property (nonatomic,strong) SLBackdropView *backdropView;
@property (nonatomic,strong) NSOperationQueue *artQueue;
@property (nonatomic,strong) NSMutableSet *artFailed;
@property (nonatomic,copy) NSString *artworkApp;
@property (nonatomic) NSUInteger artworkGeneration;
@property (nonatomic) BOOL artworkPending;
@property (nonatomic, strong) NSMutableDictionary *gameLogs;
@property (nonatomic, strong) NSMutableDictionary *gameHandles;
@property (nonatomic, strong) NSMutableDictionary *chosenFiles;
@property (nonatomic, strong) NSURLSessionDataTask *coverTask;
@property (nonatomic) BOOL pausing;
@property (nonatomic,strong) NSArray *deferredPlayArgs;
@property (nonatomic,strong) NSString *autoResumeFolder, *autoResumeAccount;
@property (nonatomic) BOOL resumeQueue;
- (BOOL)pauseForGameOrCloud;
- (void)cloudPrepareLaunch:(NSArray *)args;
- (NSDictionary *)readAbsoluteJob:(NSString *)folder;
- (BOOL)nativeBridgeActive;
- (BOOL)nativeBridgeHasApp:(NSString *)app;
- (void)nativeDispatch:(NSDictionary *)st;
- (void)nativeBridgeStage:(id)sender;
- (void)nativeBridgeLaunch:(id)sender;
- (void)gameDownloadSettings:(id)sender;
- (SLGameDownloadMode)gameDownloadMode;
@property (nonatomic,strong) NSCache *thumbs;
@property (nonatomic,strong) NSMutableSet *thumbPending, *thumbFailed;
@property (nonatomic,strong) NSTextField *compatLabel, *sizeLabel;
@property (nonatomic,strong) NSButton *requirementsButton;
@property (nonatomic,strong) NSWindow *requirementsWindow;
@property (nonatomic,strong) NSTextView *requirementsText;
@property (nonatomic,strong) NSString *requirementsApp;
@property (nonatomic,strong) NSMutableDictionary *requirementsCache;
@property (nonatomic,strong) NSTask *requirementsTask;
@property (nonatomic,strong) NSTask *parallelProbeTask;
@property (nonatomic,strong) NSDictionary *parallelProbeResult;
@property (nonatomic,strong) NSString *parallelProbeKey;
@property (nonatomic,strong) NSDictionary *transferIdentity;
@property (nonatomic,strong) NSPopUpButton *libraryFilter;
@property (nonatomic,strong) NSMutableDictionary *hiddenGames;
@property (nonatomic) BOOL compact;
@property (nonatomic) BOOL reloadingLibrary;
@property (nonatomic,strong) NSMutableDictionary *favorites, *playStats, *sessions, *preferredVersions;
@property (nonatomic,strong) NSMutableArray *downloadQueue;
@property (nonatomic,strong) NSTextField *playLabel;
@property (nonatomic) BOOL queueActive;
@property (nonatomic,strong) NSString *currentAccount;
@property (nonatomic) BOOL automaticVersion, previewPending;
@property (nonatomic,strong) NSTimer *previewTimer;
@property (nonatomic,strong) NSMutableDictionary *previewHistory;
@property (nonatomic,strong) NSString *previewKeyInFlight, *activeApp;
@property (nonatomic) BOOL statsPending;
@property (nonatomic,strong) NSDictionary *steamStats;
@property (nonatomic,strong) NSButton *versionsButton, *advancedButton;
@property (nonatomic,strong) NSTextField *gameTitle;
@property (nonatomic,strong) NSTask *runtimeLauncher;
@property (nonatomic,strong) NSTask *foregroundLauncher;
@property (nonatomic,strong) NSDictionary *pendingPrepared;
@property (nonatomic) SLRuntimeGate runtimeGate;
@property (nonatomic) NSTimeInterval pendingDeadline;
@property (nonatomic) BOOL runtimeFailed;
@property (nonatomic) BOOL officialAccountPrompted;
@property (nonatomic) BOOL startupAccountMatched;
@property (nonatomic) BOOL profilePrompted;
@property (nonatomic) BOOL profileRestartPending;
@property (nonatomic) NSTimeInterval profileDeadline;
@property (nonatomic,strong) NSTimer *profileTimer;
@property (nonatomic,strong) NSMutableSet *registeredApps;
@property (nonatomic,strong) NSTimer *registrationTimer;
@property (nonatomic,strong) NSString *registrationApp;
@property (nonatomic) NSTimeInterval registrationDeadline;
@property (nonatomic,strong) NSTimer *removalTimer;
@property (nonatomic,strong) NSDictionary *removalRequest;
@property (nonatomic) NSTimeInterval removalDeadline;
@property (nonatomic) NSInteger removalReadyCount;
- (void)watchRegistration:(NSString *)app;
- (BOOL)registrationReady:(NSString *)app;
- (void)pollRegistration:(NSTimer *)timer;
- (void)checkFirstProfile:(NSTimer *)timer;
- (void)watchFirstProfile;
- (void)setupProfile:(id)sender;
- (void)nativePreflight:(NSString *)app registrationOnly:(BOOL)only;
@property (nonatomic) NSTimeInterval startupHideDeadline;
@property (nonatomic,strong) SLResourcePanel *resourcePanel;
@property (nonatomic,strong) NSTask *cloudWatchTask;
@property (nonatomic,strong) NSDictionary *cloudWatchContext;
- (BOOL)armCloudWatch:(NSDictionary *)st;
- (void)pollUnifiedSession;
- (void)updateCloudStatus;
- (void)cloudSyncMenu:(id)sender;
- (void)showResources:(id)sender;
- (void)showOnboarding:(id)sender;
- (void)showSetupWizard:(id)sender;
- (NSURL *)officialSteamURL;
- (NSRunningApplication *)runningOfficialSteam;
- (BOOL)referenceLaunchAllowed:(NSURL *)url;
- (BOOL)startSteamIfNeeded;
- (void)pollSteamRuntime;
- (void)updatePollTimer;
- (void)pollWork;
- (void)launchPrepared:(NSDictionary *)st;
- (void)launchGameNow:(NSDictionary *)st;
- (void)runtimeSettings:(id)sender;
- (void)runtimeStatus:(id)sender;
- (BOOL)isGameRunning:(NSString *)appid;
- (BOOL)hasTrackedGames;
- (void)restoreGameRecords;
- (void)saveGameRecords;
- (void)recordGame:(pid_t)pid appid:(NSString *)appid;
- (void)pollRecoveredGames;
- (void)recoveryStatus:(id)sender;
- (BOOL)workerLocked;
- (void)steamDidTerminate:(NSNotification *)note;
- (NSDictionary *)workerState;
- (void)clearWorkerState;
- (void)smallModeSettings:(id)sender;
- (void)showOfficialSteam:(id)sender;
- (void)runtimeLog:(NSString *)message;
- (void)schedulePreview;
- (void)showCompatibility;
- (void)requestRequirements:(NSString *)app;
- (void)startParallelProbe;
- (void)parallelPlay:(NSString *)app;
- (void)renderRequirements;
- (void)checkCompatibilityAgain:(id)sender;
- (void)rememberVersion;
- (void)populateVersions;
- (BOOL)validApp;
- (BOOL)isPreview;
- (void)confirmPlan:(NSDictionary *)plan;
- (BOOL)isTransfer;
- (void)refreshPlaytime:(id)sender;
- (NSDictionary *)cachedPlan;

@end
@implementation Controller
- (NSTextField *)label:(NSString *)s frame:(NSRect)r size:(CGFloat)size bold:(BOOL)b {
    NSTextField *f=[[NSTextField alloc] initWithFrame:r]; f.stringValue=s; f.editable=NO; f.selectable=NO; f.bezeled=NO; f.drawsBackground=NO; f.textColor=SLText(); f.font=b?[NSFont boldSystemFontOfSize:size]:[NSFont systemFontOfSize:size]; [(self.uiParent?:self.window.contentView) addSubview:f]; return f;
}
- (NSTextField *)field:(NSString *)s frame:(NSRect)r {
    NSTextField *f=[[NSTextField alloc] initWithFrame:r]; f.stringValue=s; [(self.uiParent?:self.window.contentView) addSubview:f]; return f;
}
- (NSButton *)button:(NSString *)s frame:(NSRect)r action:(SEL)a {
    NSButton *b=[[SLSecondaryButton alloc] initWithFrame:r]; b.title=s; b.bezelStyle=NSBezelStyleRounded; b.target=self; b.action=a; [(self.uiParent?:self.window.contentView) addSubview:b];
    SLSoftShadow(b,SLLibraryControlRect(b),8,NO);return b;
}
- (NSBox *)whitePanel:(NSRect)rect {
    NSBox *box=[[NSBox alloc] initWithFrame:rect];box.boxType=NSBoxCustom;
    box.borderWidth=1;box.cornerRadius=16;box.borderColor=SLTint(0x778497,0.65);box.fillColor=SLTint(0x252c37,0.88);
    [(self.uiParent?:self.window.contentView) addSubview:box];
    SLSoftShadow(box,box.bounds,16,YES);return box;
}
- (SLPrimaryButton *)primaryButton:(NSString *)title frame:(NSRect)frame action:(SEL)action {
    SLPrimaryButton *b=[[SLPrimaryButton alloc] initWithFrame:frame];
    b.title=title;b.font=[NSFont boldSystemFontOfSize:15];b.target=self;b.action=action;
    b.focusRingType=NSFocusRingTypeExterior;[(self.uiParent?:self.window.contentView) addSubview:b];
    SLSoftShadow(b,NSInsetRect(b.bounds,3,3),9,NO);return b;
}
- (void)surface:(NSRect)rect color:(NSColor *)color radius:(CGFloat)radius {
    SLGlassPanel *panel=[[SLGlassPanel alloc] initWithFrame:rect];panel.radius=radius;panel.fillColor=color;
    [self.uiParent addSubview:panel];
    if(radius>0)SLSoftShadow(panel,NSInsetRect(panel.bounds,.5,.5),radius,YES);
}

- (CAAnimationGroup *)pageMotion:(BOOL)entering offset:(CGFloat)offset duration:(CFTimeInterval)duration {
    CABasicAnimation *fade=[CABasicAnimation animationWithKeyPath:@"opacity"];
    fade.fromValue=entering?@0.12:@1;
    fade.toValue=entering?@1:@0;
    fade.duration=duration;
    CAAnimationGroup *motion=[CAAnimationGroup animation];
    if(offset){
        CABasicAnimation *slide=[CABasicAnimation animationWithKeyPath:@"transform.translation.x"];
        slide.fromValue=entering?@(offset):@0;
        slide.toValue=entering?@0:@(offset);
        slide.duration=duration;
        motion.animations=@[fade,slide];
    }else motion.animations=@[fade];
    motion.duration=duration;
    motion.timingFunction=[CAMediaTimingFunction functionWithName:kCAMediaTimingFunctionEaseInEaseOut];
    motion.removedOnCompletion=entering;
    if(!entering)motion.fillMode=kCAFillModeForwards;
    return motion;
}
- (void)presentPage:(SLPageView *)page {
    SLPageView *previous=self.activePage;
    self.activePage=page;
    NSUInteger token=++self.transitionToken;
    BOOL animate=previous&&self.window.isKeyWindow&&
                 ![NSWorkspace sharedWorkspace].accessibilityDisplayShouldReduceMotion;
    for(SLPageView *p in @[self.welcomePage,self.libraryPage]){
        [p.layer removeAnimationForKey:@"SLPageMotion"];
        p.mouseBlocked=p!=page;
        [p setAccessibilityHidden:p!=page];
        p.hidden=(p!=page && (p!=previous || !animate));
    }
    if(!animate)return;

    page.wantsLayer=YES;previous.wantsLayer=YES;
    if(!page.layer||!previous.layer){previous.hidden=YES;return;}
    CGFloat offset=0;
    CFTimeInterval duration=0.14;
    __weak Controller *weakSelf=self;
    [CATransaction begin];
    [CATransaction setCompletionBlock:^{
        Controller *c=weakSelf;
        if(!c||c.transitionToken!=token||c.activePage==previous)return;
        previous.hidden=YES;
        [previous.layer removeAnimationForKey:@"SLPageMotion"];
    }];
    [previous.layer addAnimation:[self pageMotion:NO offset:-offset duration:duration] forKey:@"SLPageMotion"];
    [page.layer addAnimation:[self pageMotion:YES offset:offset duration:duration] forKey:@"SLPageMotion"];
    [CATransaction commit];
}
- (void)layoutLibraryForSplit:(BOOL)split animated:(BOOL)animated {
    NSArray<NSView *> *controls=@[self.libraryCount,self.accountLabel,self.searchSurface,self.libraryFilter,self.libraryScroll,self.libraryEmpty,self.libraryTitle,self.libraryHeader];
    NSRect wide[]={NSMakeRect(690,558,110,19),NSMakeRect(24,558,630,19),NSMakeRect(704,516,372,31),
                   NSMakeRect(24,516,218,31),NSMakeRect(24,89,1052,388),NSMakeRect(75,274,950,44),
                   NSMakeRect(24,590,1052,42),NSMakeRect(24,481,1052,24)};
    NSRect narrow[]={NSMakeRect(278,558,110,19),NSMakeRect(24,558,218,19),NSMakeRect(254,516,272,31),
                     NSMakeRect(24,516,218,31),NSMakeRect(24,89,502,388),NSMakeRect(44,274,462,44),
                     NSMakeRect(24,590,502,42),NSMakeRect(24,481,502,24)};
    NSRect *target=split?narrow:wide;
    self.table.nextKeyView=split?(NSView *)self.requirementsButton:self.search;
    self.cloudButton.nextKeyView=self.search;
    CGFloat narrowWidths[]={257,103,122}, wideWidths[]={625,190,206};
    for(NSUInteger i=0;i<self.table.tableColumns.count&&i<3;i++)
        self.table.tableColumns[i].width=split?narrowWidths[i]:wideWidths[i];

    NSInteger installed=[self.table columnWithIdentifier:@"installed"];
    if(installed>=0){
        NSRect column=[self.table rectOfColumn:installed];
        target[0].origin.x=NSMinX(target[4])+NSMidX(column)-NSWidth(target[0])/2;
    }

    for(NSUInteger i=0;i<controls.count;i++){
        NSView *view=controls[i];
        if(animated)[(NSView *)view.animator setFrame:target[i]];
        else view.frame=target[i];
    }
    for(NSUInteger i=0;i<self.libraryHeadings.count&&i<self.table.numberOfColumns;i++){
        NSRect column=[self.table rectOfColumn:(NSInteger)i];
        NSRect frame=NSMakeRect(NSMinX(column),0,NSWidth(column),24);
        SLColumnTitleButton *heading=self.libraryHeadings[i];
        if(animated)[(NSView *)heading.animator setFrame:frame];
        else heading.frame=frame;
    }
}
- (void)sortLibraryHeading:(NSButton *)sender {
    NSInteger index=sender.tag;
    if(index<0||index>=self.table.numberOfColumns)return;
    NSString *key=self.table.tableColumns[(NSUInteger)index].identifier;
    NSSortDescriptor *previous=self.table.sortDescriptors.firstObject;
    BOOL ascending=![previous.key isEqualToString:key]||!previous.ascending;
    self.table.sortDescriptors=@[[NSSortDescriptor sortDescriptorWithKey:key ascending:ascending]];
}
- (void)presentSplit:(BOOL)open animated:(BOOL)animate {
    if(self.splitVisible==open)return;
    self.splitVisible=open;
    if(!open)self.cardApp=nil;
    NSUInteger token=++self.splitToken;
    self.gamePage.mouseBlocked=!open;
    [self.gamePage setAccessibilityHidden:!open];
    CALayer *layer=self.gamePage.layer;
    [layer removeAnimationForKey:@"SLSplitCard"];
    if(!animate){
        [self layoutLibraryForSplit:open animated:NO];
        self.gamePage.hidden=!open;
        return;
    }
    const CFTimeInterval duration=0.20;
    [NSAnimationContext runAnimationGroup:^(NSAnimationContext *context){
        context.duration=duration;
        context.timingFunction=[CAMediaTimingFunction functionWithName:kCAMediaTimingFunctionEaseInEaseOut];
        [self layoutLibraryForSplit:open animated:YES];
    } completionHandler:nil];

    self.gamePage.hidden=NO;
    self.gamePage.wantsLayer=YES;
    layer=self.gamePage.layer;
    if(!layer){self.gamePage.hidden=!open;return;}
    __weak Controller *weakSelf=self;
    [CATransaction begin];
    [CATransaction setCompletionBlock:^{
        Controller *c=weakSelf;
        if(!c||c.splitToken!=token||c.splitVisible)return;
        c.gamePage.hidden=YES;
        [c.gamePage.layer removeAnimationForKey:@"SLSplitCard"];
    }];
    [layer addAnimation:[self pageMotion:open offset:240 duration:duration] forKey:@"SLSplitCard"];
    [CATransaction commit];
}
- (void)updateNavigation {
    if(!self.welcomePage)return;
    BOOL showWelcome=[[self accountKey] isEqualToString:@"local"]||!self.qr.hidden||
                     (self.task&&[self.operation isEqualToString:@"login"]);
    BOOL validSelection=self.table.selectedRow>=0&&self.table.selectedRow<self.games.count&&[self validApp];
    if(!validSelection&&!showWelcome)self.inGameCard=NO;
    BOOL showGame=!showWelcome && self.inGameCard;
    SLPageView *page=showWelcome?self.welcomePage:self.libraryPage;
    BOOL changed=page!=self.activePage;
    if(changed)[self presentPage:page];
    [self presentSplit:showGame animated:!changed&&self.window.isKeyWindow&&
         ![NSWorkspace sharedWorkspace].accessibilityDisplayShouldReduceMotion];
    self.qrPlaceholder.hidden=!self.qr.hidden||!self.task;
    self.loginButton.title=self.task?@"Ожидаем вход в Steam…":(self.loginAttempted?@"Получить новый QR-код":@"Войти по QR-коду");
    if(changed&&self.window.isKeyWindow){
        NSView *next=showWelcome?(NSView *)self.loginButton:self.search;
        [self.window makeFirstResponder:next];
    }
}
- (void)openGameCard:(id)sender {
    NSInteger row=self.table.selectedRow;
    if(self.activePage!=self.libraryPage||row<0||row>=self.games.count)return;
    NSEvent *event=NSApp.currentEvent;
    if(sender==self.table&&event.type!=NSEventTypeKeyDown&&self.table.clickedRow!=row)return;
    if(![self tableView:self.table shouldSelectRow:row])return;
    if(![self.games[row][@"appid"] isEqualToString:self.appID.stringValue])return;
    NSString *clickedApp=self.appID.stringValue;
    if(self.splitVisible){
        // Selection changes populate the card before this action. Compare
        // against the old card identity, not against the newly selected row.
        BOOL same=[self.cardApp isEqualToString:clickedApp];
        if(same){self.inGameCard=NO;[self updateNavigation];}
        else self.cardApp=clickedApp;
        return;
    }
    // A repeat mouse-down at the same screen point must not land on Play
    // or Cloud when the pane slides in over the wide list.
    self.cardApp=clickedApp;
    self.gamePage.repeatGuardUntil=0;
    if(event.window==self.window&&(event.type==NSEventTypeLeftMouseDown||event.type==NSEventTypeLeftMouseUp)){
        self.gamePage.openingClick=event.locationInWindow;
        self.gamePage.repeatGuardUntil=event.timestamp+[NSEvent doubleClickInterval];
    }
    self.inGameCard=YES;[self updateNavigation];
}
- (NSString *)path:(NSString *)name { return [self.root stringByAppendingPathComponent:name]; }
- (NSDictionary *)read:(NSString *)name {
    NSData *d=[NSData dataWithContentsOfFile:[self path:name]]; if(!d) return nil;
    id x=[NSJSONSerialization JSONObjectWithData:d options:0 error:nil]; return [x isKindOfClass:[NSDictionary class]]?x:nil;
}
- (NSDictionary *)workerState {return self.workerStateName?[self read:self.workerStateName]:nil;}
- (void)clearWorkerState {
    if(self.workerStateName){NSString *path=[self path:self.workerStateName];[[NSFileManager defaultManager] removeItemAtPath:path error:nil];[[NSFileManager defaultManager] removeItemAtPath:[[path stringByDeletingPathExtension] stringByAppendingPathExtension:@"tmp"] error:nil];}
    self.workerStateName=nil;
}
- (BOOL)isGameRunning:(NSString *)appid {
    if(!appid.length)return NO;
    if(self.cloudWatchTask&&[self.cloudWatchContext[@"app"] isEqualToString:appid])return YES;
    for(NSTask *game in self.runningGames)if(game.isRunning&&[self.sessions[@(game.processIdentifier)][@"appid"] isEqualToString:appid])return YES;
    for(NSDictionary *record in self.recoveredGames.allValues)if([record[@"appid"] isEqualToString:appid])return YES;
    return NO;
}
- (BOOL)hasTrackedGames {return self.runningGames.count>0||self.recoveredGames.count>0||self.cloudWatchTask!=nil;}
// libproc metadata only, same user. A PID, creation time and executable path must all agree.
- (NSDictionary *)processIdentity:(pid_t)pid {
    struct proc_bsdinfo info={0}, confirm={0};char path[PROC_PIDPATHINFO_MAXSIZE]={0};
    if(pid<=0||proc_pidinfo(pid,PROC_PIDTBSDINFO,0,&info,sizeof(info))!=(int)sizeof(info)||info.pbi_uid!=getuid()||info.pbi_status==SZOMB)return nil;
    if(proc_pidpath(pid,path,sizeof(path))<=0)return nil;
    if(proc_pidinfo(pid,PROC_PIDTBSDINFO,0,&confirm,sizeof(confirm))!=(int)sizeof(confirm)||confirm.pbi_status==SZOMB||confirm.pbi_uid!=getuid()||confirm.pbi_start_tvsec!=info.pbi_start_tvsec||confirm.pbi_start_tvusec!=info.pbi_start_tvusec)return nil;
    NSString *executable=[NSString stringWithUTF8String:path];if(!executable.length)return nil;
    return @{@"pid":@(pid),@"sec":@(info.pbi_start_tvsec),@"usec":@(info.pbi_start_tvusec),@"path":executable};
}
- (BOOL)recordIsLive:(NSDictionary *)record {
    if(![record isKindOfClass:[NSDictionary class]])return NO;
    for(NSString *key in @[@"pid",@"sec",@"usec"])if(![record[key] isKindOfClass:[NSNumber class]])return NO;
    if(![record[@"path"] isKindOfClass:[NSString class]]||![record[@"appid"] isKindOfClass:[NSString class]])return NO;
    if([record[@"appid"] rangeOfString:@"^[1-9][0-9]{0,9}$" options:NSRegularExpressionSearch].location==NSNotFound||[record[@"appid"] longLongValue]>4294967295LL)return NO;
    long long value=[record[@"pid"] longLongValue];if(value<=0||value>INT_MAX)return NO;
    NSDictionary *live=[self processIdentity:(pid_t)value];if(!live)return NO;
    return SLRecoveryMatches((int)value,[live[@"pid"] intValue],[record[@"sec"] unsignedLongLongValue],[live[@"sec"] unsignedLongLongValue],[record[@"usec"] unsignedLongLongValue],[live[@"usec"] unsignedLongLongValue],[record[@"path"] UTF8String],[live[@"path"] UTF8String]);
}
- (void)saveGameRecords {
    NSString *path=[self path:@"active-games.json"];NSError *error=nil;
    NSData *data=[NSJSONSerialization dataWithJSONObject:@{@"version":@1,@"records":self.recoveryRecords.allValues} options:0 error:&error];
    if(!data||![data writeToFile:path options:NSDataWritingAtomic error:&error]){[self runtimeLog:@"Recovery journal write failed"];return;}
    [[NSFileManager defaultManager] setAttributes:@{NSFilePosixPermissions:@0600} ofItemAtPath:path error:nil];
}
- (void)recordGame:(pid_t)pid appid:(NSString *)appid {
    NSDictionary *identity=[self processIdentity:pid];if(!identity){[self runtimeLog:@"Game identity unavailable; recovery not recorded"];return;}
    NSMutableDictionary *record=[identity mutableCopy];record[@"appid"]=appid;
    self.recoveryRecords[@(pid)]=record;[self saveGameRecords];
}
- (void)restoreGameRecords {
    NSString *path=[self path:@"active-games.json"];
    NSDictionary *attrs=[[NSFileManager defaultManager] attributesOfItemAtPath:path error:nil];if(!attrs)return;
    NSDictionary *journal=[attrs[NSFileSize] unsignedLongLongValue]<=262144?[self read:@"active-games.json"]:nil;
    NSArray *rows=journal[@"records"];
    if(![journal[@"version"] isEqual:@1]||![rows isKindOfClass:[NSArray class]]||rows.count>256){self.recoverySkipped=1;[self runtimeLog:@"Recovery journal invalid; ignored"];return;}
    for(id row in rows){if([self recordIsLive:row]){NSNumber *pid=row[@"pid"];self.recoveryRecords[pid]=row;self.recoveredGames[pid]=row;}else self.recoverySkipped++;}
    if(self.recoverySkipped)[self saveGameRecords];
    [self runtimeLog:[NSString stringWithFormat:@"Recovery: %lu live game(s), %lu unverified record(s)",(unsigned long)self.recoveredGames.count,(unsigned long)self.recoverySkipped]];
    [self updatePollTimer];
}
- (void)pollRecoveredGames {
    for(NSNumber *pid in [self.recoveredGames.allKeys copy]){
        if([self recordIsLive:self.recoveredGames[pid]])continue;
        [self.recoveredGames removeObjectForKey:pid];[self.recoveryRecords removeObjectForKey:pid];[self saveGameRecords];
        [self runtimeLog:@"Recovered game no longer verified; tracking ended (exit code unknown)"];
        self.statsPending=YES;[self updateAction];
        if(!self.task&&!self.pendingPrepared)self.statusLabel.stringValue=@"Восстановленная игра больше не обнаружена. Код завершения неизвестен.";
    }
}
- (BOOL)workerLocked {
    int fd=open([[self path:@"worker.lock"] fileSystemRepresentation],O_RDONLY|O_NOFOLLOW);
    if(fd<0)return NO;
    int result=flock(fd,LOCK_EX|LOCK_NB);int saved=errno;
    if(result==0)flock(fd,LOCK_UN);close(fd);
    return result!=0&&(saved==EWOULDBLOCK||saved==EAGAIN);
}
- (void)steamDidTerminate:(NSNotification *)note {
    NSRunningApplication *a=note.userInfo[NSWorkspaceApplicationKey];if(![a.bundleIdentifier isEqualToString:@"com.valvesoftware.steam"])return;
    dispatch_async(dispatch_get_main_queue(),^{
        if([self runningOfficialSteam])return;
        [self runtimeLog:@"Steam process ended (normal exit or crash unknown); no automatic restart"];
        if(!self.task&&!self.pendingPrepared)self.statusLabel.stringValue=@"Steam завершился. Следующий запуск игры запустит Steam, либо используй меню состояния.";
    });
}
- (void)recoveryStatus:(id)sender {
    [self pollRecoveredGames];[self updatePollTimer];BOOL locked=[self workerLocked];
    NSAlert *a=[NSAlert new];a.messageText=@"Восстановление состояния";
    a.informativeText=[NSString stringWithFormat:@"Игры текущего сеанса: %lu\nВосстановлено из журнала: %lu\nНеподтверждённых записей при запуске: %lu\nСетевое ядро: %@\n\nСтарые операции автоматически не повторяются. Для незавершённых загрузок используй «Продолжить / восстановить».",(unsigned long)self.runningGames.count,(unsigned long)self.recoveredGames.count,(unsigned long)self.recoverySkipped,locked?@"занято":@"блокировка не обнаружена"];
    [a addButtonWithTitle:@"Закрыть"];[a addButtonWithTitle:@"Обновить локальные копии"];
    if([a runModal]==NSAlertSecondButtonReturn){if([self workerLocked])self.statusLabel.stringValue=@"Сетевое ядро ещё занято. Повтори позже.";else [self start:@[@"scan"]];}
}
- (void)loadLibrary {
    NSDictionary *data=[self read:@"library.json"];
    NSString *nextAccount=data[@"steamid"]?:@"local";
    if(![nextAccount isEqualToString:[self accountKey]])self.inGameCard=NO;
    self.currentAccount=nextAccount;
    self.steamStats=[self read:@"steam-playtime.json"];
    self.allGames=[data[@"games"] isKindOfClass:[NSArray class]]?data[@"games"]:@[];if(!data){self.appID.stringValue=@"";[self cancelPreviewTimer];}
    if(data && ![data[@"filtered"] boolValue]) self.allGames=@[];
    self.installs=[self read:@"inventory.json"][@"games"]?:@[];
    self.accountLabel.stringValue=data?[NSString stringWithFormat:@"SteamID: %@",data[@"steamid"]]:@"Вход не выполнен. Используй «SteamLegacy → Steam → Войти по QR-коду».";
    if(data && ![data[@"filtered"] boolValue])self.accountLabel.stringValue=@"Обнови библиотеку через меню «SteamLegacy».";
    self.accountLabel.toolTip=self.accountLabel.stringValue;
    [self filter:nil]; [self updateInstalls]; [self showCompatibility];if([self selectedInstall]&&self.automaticVersion)if(!self.compatLabel.toolTip&&[self.compatLabel.stringValue isEqualToString:@"Совместимость: не проверена"])self.compatLabel.stringValue=@"Локальная копия. Совместимость не подтверждена.";
}
// macOS support comes first; this is platform availability, not a launch guarantee.
- (NSInteger)platformRank:(NSString *)os {
    NSArray *parts=[[os lowercaseString] componentsSeparatedByString:@","];
    NSMutableSet *platforms=[NSMutableSet set];
    for(NSString *part in parts)[platforms addObject:[part stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]]];
    if([platforms containsObject:@"macos"])return 0;
    if([platforms containsObject:@"windows"])return 1;
    if([platforms containsObject:@"linux"])return 2;
    if(!os.length||[os isEqualToString:@"?"])return 4;
    return 3;
}
- (NSString *)currentSearchText {
    NSText *editor=self.search.currentEditor;
    return (editor?editor.string:self.search.stringValue)?:@"";
}
- (void)controlTextDidBeginEditing:(NSNotification *)note {
    if(note.object==self.search)[self.searchSurface setNeedsDisplay:YES];
}
- (void)controlTextDidChange:(NSNotification *)note {
    if(note.object==self.search)[self filter:self.search];
}
- (void)controlTextDidEndEditing:(NSNotification *)note {
    if(note.object==self.search)[self.searchSurface setNeedsDisplay:YES];
}
- (void)clearLibrarySearch:(id)sender {
    NSText *editor=self.search.currentEditor;
    if(editor)editor.string=@"";
    self.search.stringValue=@"";
    [self.window makeFirstResponder:self.search];
    [self filter:self.search];
}
- (void)filter:(id)sender {
    NSString *raw=[self currentSearchText];self.searchSurface.clearButton.hidden=raw.length==0;
    NSString *q=[raw stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];NSString *app=self.appID.stringValue;
    NSMutableSet *installed=[NSMutableSet set];
    for(NSDictionary *i in self.installs)if(i[@"appid"])[installed addObject:i[@"appid"]];
    NSMutableArray *rows=[NSMutableArray array];
    NSInteger mode=self.libraryFilter.indexOfSelectedItem;
    for(NSDictionary *r in self.allGames){if(mode==4&&![self.favorites[[self gameKey:r[@"appid"]]] boolValue])continue;BOOL hidden=self.hiddenGames[r[@"appid"]]?[self.hiddenGames[r[@"appid"]] boolValue]:(([r[@"kind"] isEqualToString:@"demo"]||[r[@"name"] rangeOfString:@"Test Server" options:NSCaseInsensitiveSearch].location!=NSNotFound)&&![installed containsObject:r[@"appid"]]);
        if((mode==3&&!hidden)||(mode!=3&&mode!=4&&hidden))continue;
        if(mode==1 && ![installed containsObject:r[@"appid"]])continue;
        if(mode==2 && ([self platformRank:r[@"os"]]!=0 || [r[@"os_source"] isEqualToString:@"depot"]))continue;
        if(q.length && [r[@"name"] rangeOfString:q options:NSCaseInsensitiveSearch].location==NSNotFound && [r[@"appid"] rangeOfString:q].location==NSNotFound)continue;
        [rows addObject:r];}
    NSSortDescriptor *descriptor=self.table.sortDescriptors.firstObject;
    NSString *key=descriptor.key?:@"name";
    BOOL ascending=descriptor?descriptor.ascending:YES;
    [rows sortUsingComparator:^NSComparisonResult(NSDictionary *left,NSDictionary *right){
        NSComparisonResult result=NSOrderedSame;
        if([key isEqualToString:@"os"]){
            NSInteger l=[self platformRank:left[@"os"]],r=[self platformRank:right[@"os"]];
            // Unknown platform stays last in either direction.
            if(l!=r&&(l==4||r==4))return l==4?NSOrderedDescending:NSOrderedAscending;
            if(l!=r)result=l<r?NSOrderedAscending:NSOrderedDescending;
        }else if([key isEqualToString:@"installed"]){
            BOOL l=[installed containsObject:left[@"appid"]],r=[installed containsObject:right[@"appid"]];
            if(l!=r)result=l?NSOrderedAscending:NSOrderedDescending;
        }else{
            result=[(left[@"name"]?:@"") localizedStandardCompare:(right[@"name"]?:@"")];
        }
        if(result!=NSOrderedSame)return ascending?result:(NSComparisonResult)(-result);
        result=[(left[@"name"]?:@"") localizedStandardCompare:(right[@"name"]?:@"")];
        if(result!=NSOrderedSame)return result;
        return [(left[@"appid"]?:@"") compare:(right[@"appid"]?:@"") options:NSNumericSearch];
    }];
    NSInteger selected=-1;
    for(NSUInteger j=0;j<rows.count;j++)if([rows[j][@"appid"] isEqualToString:app]){selected=(NSInteger)j;break;}
    self.reloadingLibrary=YES;
    self.games=rows;[self.table reloadData];
    self.libraryCount.stringValue=[NSString stringWithFormat:@"%lu / %lu", (unsigned long)rows.count, (unsigned long)self.allGames.count];
    self.libraryEmpty.hidden=rows.count>0;
    self.libraryEmpty.stringValue=q.length?@"Ничего не найдено. Попробуй другое название.":self.allGames.count?@"В этом списке пока нет игр. Выбери другой фильтр.":@"Библиотека пуста. Войди в Steam или обнови список игр.";
    if(selected>=0)[self.table selectRowIndexes:[NSIndexSet indexSetWithIndex:(NSUInteger)selected] byExtendingSelection:NO];else [self.table deselectAll:nil];
    if(sender&&selected>=0)[self.table scrollRowToVisible:selected];
    self.reloadingLibrary=NO;[self updateAction];[self showCover];
}
- (void)tableView:(NSTableView *)tableView sortDescriptorsDidChange:(NSArray<NSSortDescriptor *> *)oldDescriptors {
    [self filter:nil];
    NSSortDescriptor *d=tableView.sortDescriptors.firstObject;
    if(d){[[NSUserDefaults standardUserDefaults] setObject:d.key forKey:@"LibrarySortKey"];[[NSUserDefaults standardUserDefaults] setBool:d.ascending forKey:@"LibrarySortAscending"];}
}
- (void)updateInstalls {
    NSString *prior=self.installPicker.selectedItem.representedObject[@"folder"];
    if([self nativeBridgeHasApp:self.appID.stringValue]){
        NSDictionary *registry=[self read:@"native-bridge.json"];
        NSDictionary *record=[registry[@"schema"] integerValue]==1?registry:registry[@"games"][self.appID.stringValue];
        if([record[@"folder"] isKindOfClass:[NSString class]])prior=record[@"folder"];
    }
    [self.installPicker removeAllItems];
    for(NSDictionary *r in self.installs){if(![r[@"appid"] isEqualToString:self.appID.stringValue])continue;
        NSString *title=[NSString stringWithFormat:@"%@ — %@",r[@"label"],r[@"state"]];if([r[@"progress"] doubleValue]>0&&![r[@"state"] isEqualToString:@"Проверена"])title=[title stringByAppendingFormat:@" · ранее %.0f%%",[r[@"progress"] doubleValue]];if([r[@"size"] doubleValue]>0)title=[title stringByAppendingFormat:@" · %.1f МиБ",[r[@"size"] doubleValue]/1048576.0];if([self.installPicker itemWithTitle:title])title=[title stringByAppendingFormat:@" (%ld)",(long)self.installPicker.numberOfItems+1];[self.installPicker addItemWithTitle:title];self.installPicker.lastItem.representedObject=r;
        if([r[@"folder"] isEqualToString:prior]||[r[@"folder"] isEqualToString:self.pausedFolder])[self.installPicker selectItem:self.installPicker.lastItem];}
    if(self.installPicker.numberOfItems==0)[self.installPicker addItemWithTitle:@"Нет локальных установок"];
    [self updateAction];[self showPlayStats];
}
- (NSDictionary *)selectedInstall { return self.installPicker.selectedItem.representedObject; }
- (NSString *)visibleArtworkApp {
    NSInteger row=self.table.selectedRow;
    if(row>=0&&row<self.games.count)return self.games[(NSUInteger)row][@"appid"];
    return self.games.firstObject[@"appid"];
}
- (void)prepareArtwork:(NSData *)data cached:(NSImage *)existing app:(NSString *)app generation:(NSUInteger)gen {
    CGImageRef cached=existing?[existing CGImageForProposedRect:NULL context:nil hints:nil]:NULL;
    id retainedCG=cached?(__bridge id)cached:nil; // Retained by the operation, including cancellation.
    NSBlockOperation *op=[NSBlockOperation new];__weak NSBlockOperation *weakOp=op;
    __weak Controller *weakSelf=self;
    [op addExecutionBlock:^{
        @autoreleasepool {
            if(weakOp.cancelled)return;
            NSImage *sharp=existing?:SLSharpHeader(data);
            CGImageRef cg=retainedCG?(__bridge CGImageRef)retainedCG:(sharp?[sharp CGImageForProposedRect:NULL context:nil hints:nil]:NULL);
            NSImage *blur=weakOp.cancelled?nil:SLBlurredImage(cg);
            if(weakOp.cancelled)return;
            dispatch_async(dispatch_get_main_queue(), ^{
                Controller *c=weakSelf;
                if(!c||c.artworkGeneration!=gen||![c.artworkApp isEqual:app])return;
                c.artworkPending=NO;c.coverTask=nil;
                if(sharp)[c.covers setObject:sharp forKey:app cost:(NSUInteger)(sharp.size.width*sharp.size.height*4)];
                if(blur)[c.backdrops setObject:blur forKey:app cost:SL_BACKDROP_WIDTH*SL_BACKDROP_HEIGHT*4];
                if(!sharp||!blur){if(c.artFailed.count>=64)[c.artFailed removeAllObjects];[c.artFailed addObject:app];}
                [c showCover];
            });
        }
    }];
    [self.artQueue addOperation:op];
}
- (void)showCover {
    if(!self.backdropView)return;
    NSString *app=[self visibleArtworkApp];
    if(![app isKindOfClass:[NSString class]]||[app rangeOfString:@"^[1-9][0-9]{0,9}$" options:NSRegularExpressionSearch].location==NSNotFound||app.longLongValue>4294967295LL)app=nil;
    BOOL changed=!(self.artworkApp==app||[self.artworkApp isEqual:app]);
    if(changed){
        self.artworkGeneration++;[self.coverTask cancel];self.coverTask=nil;[self.artQueue cancelAllOperations];
        self.artworkPending=NO;self.artworkApp=app;
        [self.backdropView setArtwork:app?[self.backdrops objectForKey:app]:nil];
    }
    NSImage *sharp=app?[self.covers objectForKey:app]:nil;
    NSImage *blur=app?[self.backdrops objectForKey:app]:nil;
    BOOL selected=self.table.selectedRow>=0&&self.table.selectedRow<self.games.count&&[app isEqual:self.appID.stringValue];
    self.coverPlaceholder.stringValue=selected?@"Обложка Steam":@"Обложка появится после выбора игры";
    NSImage *shown=selected?sharp:nil;
    if(self.cover.image!=shown)self.cover.image=shown;
    self.coverPlaceholder.hidden=shown!=nil;
    if(blur)[self.backdropView setArtwork:blur];
    if(!app||self.artworkPending||[self.artFailed containsObject:app]||(sharp&&blur))return;
    if(!selected&&blur)return; // A cached backdrop needs no second header download.
    self.artworkPending=YES;NSUInteger gen=self.artworkGeneration;
    if(sharp){[self prepareArtwork:nil cached:sharp app:app generation:gen];return;}
    NSURL *url=[NSURL URLWithString:[NSString stringWithFormat:@"https://cdn.cloudflare.steamstatic.com/steam/apps/%@/header.jpg",app]];
    __weak Controller *weakSelf=self;
    self.coverTask=[[NSURLSession sharedSession] dataTaskWithURL:url completionHandler:^(NSData *data,NSURLResponse *response,NSError *error){
        dispatch_async(dispatch_get_main_queue(),^{
            Controller *c=weakSelf;if(!c||c.artworkGeneration!=gen||![c.artworkApp isEqual:app])return;
            if(error||!data.length||data.length>2*1024*1024||![response isKindOfClass:[NSHTTPURLResponse class]]||[(NSHTTPURLResponse *)response statusCode]!=200){
                c.coverTask=nil;c.artworkPending=NO;if(c.artFailed.count>=64)[c.artFailed removeAllObjects];[c.artFailed addObject:app];return;
            }
            [c prepareArtwork:data cached:nil app:app generation:gen];
        });
    }];[self.coverTask resume];
}
- (void)applicationDidFinishLaunching:(NSNotification *)n {
    NSUserDefaults *defaults=[NSUserDefaults standardUserDefaults];
    [defaults registerDefaults:@{@"SL44DisableCEFGPU":@NO}];
    [defaults removeObjectForKey:@"SL47SmallMode"]; // Retire the startup URI preference; Steam retains its own view mode.
    [defaults removeObjectForKey:@"SL42Presence"];
    self.favorites=[[defaults dictionaryForKey:@"SL4Favorites"] mutableCopy]?:[NSMutableDictionary dictionary];
    self.playStats=[[defaults dictionaryForKey:@"SL4PlayStats"] mutableCopy]?:[NSMutableDictionary dictionary];
    self.preferredVersions=[[defaults dictionaryForKey:@"SL4Versions"] mutableCopy]?:[NSMutableDictionary dictionary];
    self.registeredApps=[NSMutableSet set];self.automaticVersion=YES;self.previewHistory=[[defaults dictionaryForKey:@"SL42Previews"] mutableCopy]?:[NSMutableDictionary dictionary];self.sessions=[NSMutableDictionary dictionary];self.downloadQueue=[[defaults arrayForKey:@"SL4Queue"] mutableCopy]?:[NSMutableArray array];
    self.thumbs=[NSCache new];self.thumbs.countLimit=120;self.thumbs.totalCostLimit=8*1024*1024;self.thumbPending=[NSMutableSet set];self.thumbFailed=[NSMutableSet set];self.hiddenGames=[[[NSUserDefaults standardUserDefaults] dictionaryForKey:@"HiddenGames"] mutableCopy]?:[NSMutableDictionary dictionary];
    self.runningGames=[NSMutableArray array];self.recoveryRecords=[NSMutableDictionary dictionary];self.recoveredGames=[NSMutableDictionary dictionary];self.gameLogs=[NSMutableDictionary dictionary];self.gameHandles=[NSMutableDictionary dictionary];self.chosenFiles=[[[NSUserDefaults standardUserDefaults] dictionaryForKey:@"ChosenExecutables"] mutableCopy]?:[NSMutableDictionary dictionary];self.covers=[NSCache new];self.covers.countLimit=12;self.covers.totalCostLimit=6*1024*1024;self.backdrops=[NSCache new];self.backdrops.countLimit=2;self.backdrops.totalCostLimit=6*1024*1024;self.artFailed=[NSMutableSet new];self.artQueue=[NSOperationQueue new];self.artQueue.maxConcurrentOperationCount=1;self.artQueue.qualityOfService=NSQualityOfServiceUtility;
    NSMenu *bar=[NSMenu new]; NSMenuItem *top=[NSMenuItem new]; [bar addItem:top]; NSMenu *menu=[[NSMenu alloc] initWithTitle:@"SteamLegacy"]; [top setSubmenu:menu];
    NSMenuItem *group0=[[NSMenuItem alloc] initWithTitle:@"Игры" action:nil keyEquivalent:@""]; [menu addItem:group0]; NSMenu *sub0=[[NSMenu alloc] initWithTitle:@"Игры"]; [group0 setSubmenu:sub0];
    for(NSArray *pair in @[@[@"Обновить библиотеку",@"refresh:"],@[@"Совместимость и требования…",@"compatInfo:"],@[@"Повторить анализ сборки",@"checkCompatibilityAgain:"],@[@"Выбор версии…",@"chooseVersion:"],@[@"В избранное / убрать",@"favorite:"],@[@"Папка игры",@"openGames:"],@[@"Достижения",@"achievementRead:"],@[@"Синхронизировать сохранения…",@"cloudSyncMenu:"],@[@"Облачное хранилище Valve",@"cloudWeb:"]]){NSMenuItem *item=[[NSMenuItem alloc] initWithTitle:pair[0] action:NSSelectorFromString(pair[1]) keyEquivalent:@""];item.target=self;[sub0 addItem:item];}
    NSMenuItem *group1=[[NSMenuItem alloc] initWithTitle:@"Steam" action:nil keyEquivalent:@""]; [menu addItem:group1]; NSMenu *sub1=[[NSMenu alloc] initWithTitle:@"Steam"]; [group1 setSubmenu:sub1];
    for(NSArray *pair in @[@[@"Открыть Steam",@"showOfficialSteam:"],@[@"Войти по QR-коду",@"login:"],@[@"Выйти из аккаунта SteamLegacy",@"logout:"],@[@"Настроить Steam…",@"setupProfile:"],@[@"Steam: состояние и запуск…",@"runtimeStatus:"],@[@"Steam: ресурсы…",@"showResources:"],@[@"Компактный режим…",@"smallModeSettings:"],@[@"Настройки фонового запуска…",@"runtimeSettings:"]]){NSMenuItem *item=[[NSMenuItem alloc] initWithTitle:pair[0] action:NSSelectorFromString(pair[1]) keyEquivalent:@""];item.target=self;[sub1 addItem:item];}
    NSMenuItem *group2=[[NSMenuItem alloc] initWithTitle:@"Менеджер загрузок" action:nil keyEquivalent:@""]; [menu addItem:group2]; NSMenu *sub2=[[NSMenu alloc] initWithTitle:@"Менеджер загрузок"]; [group2 setSubmenu:sub2];
    for(NSArray *pair in @[@[@"Открыть менеджер загрузок",@"queueDialog:"],@[@"Добавить в очередь",@"enqueue:"],@[@"Пауза текущей загрузки",@"cancel:"]]){NSMenuItem *item=[[NSMenuItem alloc] initWithTitle:pair[0] action:NSSelectorFromString(pair[1]) keyEquivalent:@""];item.target=self;[sub2 addItem:item];}
    NSMenuItem *group3=[[NSMenuItem alloc] initWithTitle:@"Расширенные" action:nil keyEquivalent:@""]; [menu addItem:group3]; NSMenu *sub3=[[NSMenu alloc] initWithTitle:@"Расширенные"]; [group3 setSubmenu:sub3];
    for(NSArray *pair in @[@[@"Обновить локальные установки",@"scan:"],@[@"Журнал игры",@"openLog:"],@[@"Размер списка",@"toggleCompact:"],@[@"Расширенные настройки игры…",@"advanced:"],@[@"Выбрать локальную копию…",@"chooseInstall:"],@[@"Обновить игровое время Steam",@"refreshPlaytime:"],@[@"Steam: совместимость и профиль…",@"showOnboarding:"],@[@"Steam: мастер настройки…",@"showSetupWizard:"],@[@"Восстановление состояния…",@"recoveryStatus:"],@[@"Последняя диагностика скорости",@"showTimings:"],@[@"Достижения в Steam",@"achievementWeb:"],@[@"Защитить сессию в Keychain",@"keychainEnable:"],@[@"Диагностика запуска",@"check:"]]){NSMenuItem *item=[[NSMenuItem alloc] initWithTitle:pair[0] action:NSSelectorFromString(pair[1]) keyEquivalent:@""];item.target=self;[sub3 addItem:item];}
    [menu addItem:[NSMenuItem separatorItem]]; [menu addItemWithTitle:@"Выйти из SteamLegacy" action:@selector(terminate:) keyEquivalent:@"q"]; [NSApp setMainMenu:bar];
    self.root=[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/SteamLegacy"];
    NSString *pythonRecord=[[NSBundle mainBundle] pathForResource:@"runtime-python" ofType:@"txt"];
    self.python=pythonRecord?[[NSString stringWithContentsOfFile:pythonRecord encoding:NSUTF8StringEncoding error:NULL] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]]:nil;
    if(!self.python.length)self.python=[NSHomeDirectory() stringByAppendingPathComponent:@"SteamDownloader311/bin/python"];
    [[NSFileManager defaultManager] createDirectoryAtPath:self.root withIntermediateDirectories:YES attributes:@{NSFilePosixPermissions:@0700} error:nil];
    self.window=[[NSWindow alloc] initWithContentRect:NSMakeRect(0,0,1100,650) styleMask:NSWindowStyleMaskTitled|NSWindowStyleMaskClosable|NSWindowStyleMaskMiniaturizable backing:NSBackingStoreBuffered defer:NO];
    self.window.title=@"SteamLegacy";self.window.delegate=self;[self.window center];
    self.window.appearance=[NSAppearance appearanceNamed:NSAppearanceNameAqua];
    self.window.backgroundColor=SLWindowBackground();
    NSView *content=self.window.contentView;content.appearance=[NSAppearance appearanceNamed:NSAppearanceNameDarkAqua];
    self.backdropView=[[SLBackdropView alloc] initWithFrame:content.bounds];[content addSubview:self.backdropView];
    self.welcomePage=[[SLPageView alloc] initWithFrame:content.bounds];[content addSubview:self.welcomePage];
    self.libraryPage=[[SLPageView alloc] initWithFrame:content.bounds];[content addSubview:self.libraryPage];
    self.gamePage=[[SLPageView alloc] initWithFrame:NSMakeRect(550,0,550,650)];[content addSubview:self.gamePage];
    self.libraryPage.hidden=YES;self.gamePage.hidden=YES;

    self.uiParent=self.welcomePage;
    [self whitePanel:NSMakeRect(273,115,554,482)];
    NSTextField *welcome=[self label:@"Добро пожаловать" frame:NSMakeRect(297,511,506,46) size:30 bold:YES];welcome.alignment=NSTextAlignmentCenter;
    NSTextField *instruction=[self label:@"Подтверди вход в приложении Steam на телефоне" frame:NSMakeRect(297,467,506,29) size:15 bold:NO];
    instruction.alignment=NSTextAlignmentCenter;instruction.textColor=SLSecondaryText();
    self.qr=[[NSImageView alloc] initWithFrame:NSMakeRect(450,242,200,200)];self.qr.accessibilityLabel=@"QR-код для входа в Steam";self.qr.hidden=YES;self.qr.imageScaling=NSImageScaleProportionallyUpOrDown;[self.welcomePage addSubview:self.qr];
    self.qrPlaceholder=[self label:@"Запрашиваем QR-код…" frame:NSMakeRect(380,334,340,26) size:14 bold:NO];
    self.qrPlaceholder.alignment=NSTextAlignmentCenter;
    self.loginButton=[self primaryButton:@"Войти по QR-коду" frame:NSMakeRect(405,153,290,48) action:@selector(login:)];

    self.uiParent=self.libraryPage;
    // One workspace surface behind both panes; the light card stays readable.
    // The single cached backdrop remains visible behind both panes.
    self.libraryTitle=[self label:@"Библиотека" frame:NSMakeRect(24,590,1052,42) size:29 bold:YES];self.libraryTitle.accessibilityLabel=@"Библиотека игр";self.libraryTitle.textColor=SLText();self.libraryTitle.font=[NSFont systemFontOfSize:29 weight:NSFontWeightSemibold];self.libraryTitle.alignment=NSTextAlignmentCenter;
    self.libraryCount=[self label:@"" frame:NSMakeRect(690,558,110,19) size:12 bold:NO];
    self.libraryCount.alignment=NSTextAlignmentCenter;self.libraryCount.textColor=SLSecondaryText();self.libraryCount.toolTip=@"Показано игр / всего в библиотеке";
    self.accountLabel=[self label:@"" frame:NSMakeRect(24,558,630,19) size:12 bold:NO];
    self.accountLabel.textColor=SLSecondaryText();self.accountLabel.lineBreakMode=NSLineBreakByTruncatingTail;
    self.searchSurface=[[SLLibrarySearchBox alloc] initWithFrame:NSMakeRect(704,516,372,31)];
    [self.libraryPage addSubview:self.searchSurface];self.search=self.searchSurface.field;
    self.search.delegate=self;self.search.target=self;self.search.action=@selector(filter:);
    self.searchSurface.clearButton.target=self;self.searchSurface.clearButton.action=@selector(clearLibrarySearch:);
    self.libraryFilter=[[SLCenteredLibraryFilter alloc] initWithFrame:NSMakeRect(24,516,218,31) pullsDown:NO];[self.libraryFilter addItemsWithTitles:@[@"Все мои игры",@"Установленные",@"Есть версия macOS",@"Скрытые",@"Избранное"]];self.libraryFilter.accessibilityLabel=@"Фильтр библиотеки";self.libraryFilter.bezelStyle=NSBezelStyleRounded;[(NSPopUpButtonCell *)self.libraryFilter.cell setArrowPosition:NSPopUpNoArrow];self.libraryFilter.target=self;self.libraryFilter.action=@selector(filter:);[self.libraryPage addSubview:self.libraryFilter];
    SLLibraryCorners(self.searchSurface,10,NO);
    SLLibraryCorners(self.libraryFilter,10,NO);
    SLSoftShadow(self.searchSurface,SLLibraryControlRect(self.searchSurface),8,NO);
    SLSoftShadow(self.libraryFilter,SLLibraryControlRect(self.libraryFilter),8,NO);
    NSScrollView *scroll=[[NSScrollView alloc] initWithFrame:NSMakeRect(24,89,1052,388)];scroll.hasVerticalScroller=YES;scroll.borderType=NSNoBorder;scroll.autohidesScrollers=YES;
    scroll.drawsBackground=NO;scroll.contentView.drawsBackground=NO;SLLibraryCorners(scroll,18,YES);
    self.table=[[SLLibraryTable alloc] initWithFrame:scroll.bounds];self.table.dataSource=self;self.table.delegate=self;self.table.target=self;self.table.action=@selector(openGameCard:);self.table.usesAlternatingRowBackgroundColors=NO;self.table.backgroundColor=[NSColor clearColor];self.table.gridStyleMask=0;self.table.columnAutoresizingStyle=NSTableViewNoColumnAutoresizing;self.table.accessibilityLabel=@"Игры";self.compact=[[NSUserDefaults standardUserDefaults] boolForKey:@"CompactList"];self.table.rowHeight=self.compact?36:62; NSMenu *context=[NSMenu new]; for(NSArray *pair in @[@[@"Играть",@"contextPlay:"],@[@"Скачать другую сборку…",@"contextDownload:"],@[@"Открыть папку",@"contextFolder:"],@[@"Совместимость и требования…",@"contextProbe:"],@[@"Восстановить файлы (SHA-1)",@"contextRepair:"],@[@"Расширенные настройки…",@"contextAdvanced:"],@[@"Скрыть / показать игру",@"contextHide:"],@[@"В избранное / убрать",@"contextFavorite:"],@[@"В очередь загрузок",@"contextEnqueue:"],@[@"Удалить",@"contextDelete:"]]){NSMenuItem *it=[[NSMenuItem alloc] initWithTitle:pair[0] action:NSSelectorFromString(pair[1]) keyEquivalent:@""];it.target=self;[context addItem:it];}self.table.menu=context;
    for(NSArray *c in @[@[@"name",@"Игра",@625],@[@"installed",@"Установка",@190],@[@"os",@"ОС",@206]]){NSTableColumn *col=[[NSTableColumn alloc] initWithIdentifier:c[0]];col.title=c[1];col.width=[c[2] doubleValue];col.sortDescriptorPrototype=[NSSortDescriptor sortDescriptorWithKey:c[0] ascending:YES];[self.table addTableColumn:col];}
    self.table.headerView=nil;
    self.table.allowsColumnReordering=NO;self.table.allowsColumnResizing=NO;
    scroll.documentView=self.table;self.libraryScroll=scroll;[self.libraryPage addSubview:scroll];
    self.libraryHeader=[[NSView alloc] initWithFrame:NSMakeRect(24,481,1052,24)];
    [self.libraryPage addSubview:self.libraryHeader];
    NSMutableArray<SLColumnTitleButton *> *headings=[NSMutableArray array];
    for(NSTableColumn *column in self.table.tableColumns){
        SLColumnTitleButton *heading=[[SLColumnTitleButton alloc] initWithFrame:NSZeroRect];
        heading.title=column.title;heading.bordered=NO;heading.tag=(NSInteger)headings.count;
        heading.target=self;heading.action=@selector(sortLibraryHeading:);
        heading.toolTip=[NSString stringWithFormat:@"Сортировать: %@",column.title];
        [self.libraryHeader addSubview:heading];[headings addObject:heading];
    }
    self.libraryHeadings=headings;
    self.libraryEmpty=[self label:@"" frame:NSMakeRect(75,274,950,44) size:14 bold:NO];
    self.libraryEmpty.alignment=NSTextAlignmentCenter;self.libraryEmpty.maximumNumberOfLines=2;self.libraryEmpty.lineBreakMode=NSLineBreakByWordWrapping;self.libraryEmpty.textColor=SLSecondaryText();

    self.uiParent=self.gamePage;
    [self surface:NSMakeRect(16,89,518,543) color:SLGlassTint(0xb4afb5,0.075,0x484145) radius:16];
    self.coverPlaceholder=[self label:@"Обложка Steam" frame:NSMakeRect(40,477,470,24) size:14 bold:NO];
    self.coverPlaceholder.alignment=NSTextAlignmentCenter;self.coverPlaceholder.textColor=SLSecondaryText();
    self.cover=[[SLShadowCover alloc] initWithFrame:NSMakeRect(40,377,470,220)];self.cover.imageFrameStyle=NSImageFrameNone;
    self.cover.imageAlignment=NSImageAlignCenter;self.cover.imageScaling=NSImageScaleProportionallyUpOrDown;[self.gamePage addSubview:self.cover];

    self.gameTitle=[self label:@"Выбери игру" frame:NSMakeRect(28,342,494,32) size:25 bold:YES];
    self.gameTitle.font=[NSFont systemFontOfSize:25 weight:NSFontWeightSemibold];self.gameTitle.alignment=NSTextAlignmentCenter;self.gameTitle.maximumNumberOfLines=1;self.gameTitle.lineBreakMode=NSLineBreakByTruncatingTail;
    self.playLabel=[self label:@"Игровое время Steam: —" frame:NSMakeRect(28,321,494,19) size:13 bold:NO];
    self.playLabel.alignment=NSTextAlignmentCenter;self.playLabel.textColor=SLSecondaryText();
    self.compatLabel=[self label:@"Совместимость: не проверена" frame:NSMakeRect(28,292,494,26) size:13 bold:NO];
    self.compatLabel.alignment=NSTextAlignmentCenter;self.compatLabel.maximumNumberOfLines=2;self.compatLabel.lineBreakMode=NSLineBreakByWordWrapping;
    self.sizeLabel=[self label:@"Место: уточняется после обновления каталога" frame:NSMakeRect(28,249,494,38) size:12 bold:NO];
    self.sizeLabel.alignment=NSTextAlignmentCenter;self.sizeLabel.maximumNumberOfLines=3;self.sizeLabel.lineBreakMode=NSLineBreakByWordWrapping;
    self.requirementsButton=[self button:@"Системные требования…" frame:NSMakeRect(155,216,240,30) action:@selector(compatInfo:)];
    self.requirementsButton.hidden=YES;self.requirementsButton.toolTip=@"Совместимость и требования к Mac. Доступны во время загрузки.";
    self.downloadButton=[self primaryButton:@"Скачать" frame:NSMakeRect(135,164,280,44) action:@selector(primary:)];
    self.cloudButton=[self button:@"Cloud" frame:NSMakeRect(217,127,116,32) action:@selector(cloudSyncMenu:)];
    self.cloudButton.font=[NSFont systemFontOfSize:14];self.cloudButton.accessibilityLabel=@"Cloud: синхронизация сохранений выбранной игры";self.cloudButton.enabled=NO;

    self.uiParent=nil;
    // Keep existing internal fields for the worker contract; expose only via Advanced.
    self.appID=[self field:@"" frame:NSZeroRect];self.appID.hidden=YES;
    self.branch=[self field:@"public" frame:NSZeroRect];self.branch.hidden=YES;
    self.depot=[self field:@"" frame:NSZeroRect];self.depot.hidden=YES;
    self.manifest=[self field:@"" frame:NSZeroRect];self.manifest.hidden=YES;
    self.versionPicker=[[NSPopUpButton alloc] initWithFrame:NSZeroRect pullsDown:NO];[self versionPickerPlaceholder];self.versionPicker.target=self;self.versionPicker.action=@selector(selectVersion:);[content addSubview:self.versionPicker];self.versionPicker.hidden=YES;
    self.installPicker=[[NSPopUpButton alloc] initWithFrame:NSZeroRect pullsDown:NO];[content addSubview:self.installPicker];self.installPicker.hidden=YES;self.installPicker.target=self;self.installPicker.action=@selector(installChanged:);
    // One footer on the window, outside all page views. Its frame never moves.
    self.uiParent=content;[self surface:NSMakeRect(0,0,1100,55) color:SLTint(0x25252b,0.20) radius:0];self.uiParent=nil;
    NSBox *footerLine=[[NSBox alloc] initWithFrame:NSMakeRect(0,55,1100,1)];footerLine.boxType=NSBoxSeparator;[content addSubview:footerLine];
    NSTextField *activity=[self label:@"Состояние" frame:NSMakeRect(15,35,1070,17) size:12 bold:YES];activity.textColor=SLSecondaryText();
    self.progress=[[NSProgressIndicator alloc] initWithFrame:NSMakeRect(15,65,1070,12)];self.progress.minValue=0;self.progress.maxValue=100;self.progress.indeterminate=YES;self.progress.displayedWhenStopped=YES;self.progress.hidden=YES;[content addSubview:self.progress];
    self.statusLabel=[self label:@"Готово." frame:NSMakeRect(15,4,1070,30) size:13 bold:NO];self.statusLabel.lineBreakMode=NSLineBreakByWordWrapping;self.statusLabel.maximumNumberOfLines=2;
    self.loginButton.nextKeyView=self.loginButton;
    self.search.nextKeyView=self.libraryFilter;self.libraryFilter.nextKeyView=self.table;self.table.nextKeyView=self.search;
    self.requirementsButton.nextKeyView=self.downloadButton;
    self.downloadButton.nextKeyView=self.cloudButton;self.cloudButton.nextKeyView=self.search;
    [self layoutLibraryForSplit:NO animated:NO];
    self.window.initialFirstResponder=self.search;
    NSString *sortKey=[[NSUserDefaults standardUserDefaults] stringForKey:@"LibrarySortKey"];
    BOOL sortAscending=YES;
    if([@[@"name",@"installed",@"os"] containsObject:sortKey?:@""])sortAscending=[[NSUserDefaults standardUserDefaults] boolForKey:@"LibrarySortAscending"];else sortKey=@"name";
    self.table.sortDescriptors=@[[NSSortDescriptor sortDescriptorWithKey:sortKey ascending:sortAscending]];
    [self restoreGameRecords];
    [[[NSWorkspace sharedWorkspace] notificationCenter] addObserver:self selector:@selector(steamDidTerminate:) name:NSWorkspaceDidTerminateApplicationNotification object:nil];
    [self loadLibrary];self.window.initialFirstResponder=self.activePage==self.welcomePage?self.loginButton:self.search;[self.window makeKeyAndOrderFront:nil];[NSApp activateIgnoringOtherApps:YES];
    if(![self officialSteamURL]&&![self runningOfficialSteam]&&![self workerLocked])[self showSetupWizard:nil];
    // The verified Steam client starts silently once per application launch.
    if(![self workerLocked]&&[self officialSteamURL]&&[self read:@"library.json"])[self startSteamIfNeeded];
    if([self workerLocked])self.statusLabel.stringValue=@"Предыдущая операция ещё выполняется. Используй меню «Восстановление состояния…» позже.";
    else if(!self.task&&![self read:@"library.json"]&&[self officialSteamURL]){
        NSFileManager *fm=[NSFileManager defaultManager];
        if([fm fileExistsAtPath:[self path:@"account.config"]]||[fm fileExistsAtPath:[self path:@"keychain.enabled"]])[self refresh:nil];else [self login:nil];
    }else if(!self.task&&[self read:@"library.json"] && ![[self read:@"library.json"][@"filtered"] boolValue])[self refresh:nil];else if(!self.task)[self scan:nil];[self showCover];
    [self runtimeLog:@"SteamLegacy 1.0.6 / 6096 catalog save namespace runtime session started"];
}
- (NSString *)thumbPath:(NSString *)appid {return [[self path:@"Thumbs"] stringByAppendingPathComponent:[appid stringByAppendingString:@".png"]];}
- (NSImage *)thumbnail:(NSString *)appid {
    NSImage *cached=[self.thumbs objectForKey:appid];if(cached)return cached;
    if([appid rangeOfString:@"^[0-9]+$" options:NSRegularExpressionSearch].location==NSNotFound)return nil;
    cached=[[NSImage alloc] initWithContentsOfFile:[self thumbPath:appid]];if(cached){[self.thumbs setObject:cached forKey:appid cost:48*72*4];return cached;}
    if([self.thumbPending containsObject:appid]||[self.thumbFailed containsObject:appid]||self.thumbPending.count>=4)return nil;
    [self.thumbPending addObject:appid];NSURL *url=[NSURL URLWithString:[NSString stringWithFormat:@"https://cdn.cloudflare.steamstatic.com/steam/apps/%@/library_600x900.jpg",appid]];
    __weak Controller *weakSelf=self;
    [[[NSURLSession sharedSession] dataTaskWithURL:url completionHandler:^(NSData *data,NSURLResponse *response,NSError *error){
        NSData *png=nil;if(!error&&data.length>0&&data.length<2*1024*1024){CGImageSourceRef source=CGImageSourceCreateWithData((__bridge CFDataRef)data,NULL);if(source){NSDictionary *options=@{(__bridge NSString *)kCGImageSourceCreateThumbnailFromImageAlways:@YES,(__bridge NSString *)kCGImageSourceThumbnailMaxPixelSize:@96};CGImageRef image=CGImageSourceCreateThumbnailAtIndex(source,0,(__bridge CFDictionaryRef)options);if(image){NSBitmapImageRep *rep=[[NSBitmapImageRep alloc] initWithCGImage:image];png=[rep representationUsingType:NSBitmapImageFileTypePNG properties:@{}];CGImageRelease(image);}CFRelease(source);}}
        dispatch_async(dispatch_get_main_queue(),^{Controller *c=weakSelf;if(!c)return;[c.thumbPending removeObject:appid];NSImage *im=png?[[NSImage alloc] initWithData:png]:nil;if(im){[c.thumbs setObject:im forKey:appid cost:48*72*4];NSString *dir=[c path:@"Thumbs"];NSFileManager *fm=[NSFileManager defaultManager];[fm createDirectoryAtPath:dir withIntermediateDirectories:YES attributes:nil error:nil];NSArray *files=[fm contentsOfDirectoryAtPath:dir error:nil];if(files.count<500&&png.length<40*1024)[png writeToFile:[c thumbPath:appid] atomically:YES];}else [c.thumbFailed addObject:appid];
            NSRange visible=[c.table rowsInRect:c.table.visibleRect];if(visible.location!=NSNotFound&&visible.length)[c.table reloadDataForRowIndexes:[NSIndexSet indexSetWithIndexesInRange:visible] columnIndexes:[NSIndexSet indexSetWithIndex:0]];
        });
    }] resume];return nil;
}
- (NSTableRowView *)tableView:(NSTableView *)v rowViewForRow:(NSInteger)row {
    return [SLLibraryRow new];
}
- (NSView *)tableView:(NSTableView *)v viewForTableColumn:(NSTableColumn *)col row:(NSInteger)row {
    if(row<0||row>=self.games.count)return nil;NSDictionary *g=self.games[row];BOOL name=[col.identifier isEqualToString:@"name"],os=[col.identifier isEqualToString:@"os"];
    NSString *ident=[NSString stringWithFormat:@"%@-%d",name?@"gameCell":os?@"osCell":@"textCell",self.compact];CGFloat h=self.compact?36:62;NSTableCellView *cell=[v makeViewWithIdentifier:ident owner:self];
    if(!cell){cell=[[NSTableCellView alloc] initWithFrame:NSMakeRect(0,0,col.width,h)];cell.identifier=ident;NSRect labelRect=NSMakeRect(name?57:5,(h-22)/2,col.width-(name?66:10),22);NSTextField *label=os?[[SLLibraryOSLabel alloc] initWithFrame:labelRect]:[[NSTextField alloc] initWithFrame:labelRect];label.alignment=name?NSTextAlignmentLeft:NSTextAlignmentCenter;label.autoresizingMask=NSViewWidthSizable;label.bezeled=NO;label.editable=NO;label.selectable=NO;label.drawsBackground=NO;label.font=[NSFont systemFontOfSize:name?14:(os?12:13)];label.textColor=name?SLText():SLSecondaryText();label.lineBreakMode=NSLineBreakByTruncatingTail;label.maximumNumberOfLines=1;cell.textField=label;[cell addSubview:label];if(name){CGFloat iw=MIN(34,(h-10)*2/3);NSImageView *image=[[NSImageView alloc] initWithFrame:NSMakeRect(SLLibraryArtLeading,5,iw,h-10)];image.imageScaling=NSImageScaleProportionallyUpOrDown;SLLibraryCorners(image,6,YES);cell.imageView=image;[cell addSubview:image];}}
    cell.textField.stringValue=[self tableView:v objectValueForTableColumn:col row:row]?:@"";
    cell.toolTip=nil;
    if([col.identifier isEqualToString:@"os"]){NSString *source=g[@"os_source"];NSDictionary *tips=@{@"common":@"ОС из каталога Valve",@"launch":@"ОС из параметров запуска; не гарантия запуска",@"store":@"ОС из магазина Steam; не гарантия запуска",@"depot":@"Только наличие данных для ОС в депоте; запуск не подтверждён",@"unknown":@"Valve не предоставила достаточных данных об ОС"};cell.toolTip=tips[source?:@"unknown"];}
    if(name)cell.imageView.image=[self thumbnail:g[@"appid"]]?:[NSImage imageNamed:NSImageNameApplicationIcon];return cell;
}
- (void)toggleCompact:(id)s {self.compact=!self.compact;[[NSUserDefaults standardUserDefaults] setBool:self.compact forKey:@"CompactList"];self.table.rowHeight=self.compact?36:62;[self.table reloadData];}
- (BOOL)tableView:(NSTableView *)v shouldSelectRow:(NSInteger)r {return !self.task || [self isPreview] || [self isTransfer];}
- (NSInteger)numberOfRowsInTableView:(NSTableView *)v { return self.games.count; }
- (id)tableView:(NSTableView *)v objectValueForTableColumn:(NSTableColumn *)c row:(NSInteger)r {
    NSDictionary *g=self.games[r];if([c.identifier isEqualToString:@"installed"]){for(NSDictionary *i in self.installs)if([i[@"appid"] isEqualToString:g[@"appid"]])return @"Есть";return @"—";}if([c.identifier isEqualToString:@"os"]){NSString *raw=g[@"os"];if(!raw.length||[raw isEqualToString:@"?"])return @"Неизвестно";NSMutableArray *names=[NSMutableArray array];NSDictionary *labels=@{@"windows":@"Win",@"macos":@"Mac",@"linux":@"Linux"};for(NSString *part in [[raw lowercaseString] componentsSeparatedByString:@","]){NSString *key=[part stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];if(labels[key])[names addObject:labels[key]];}if(!names.count)return @"Неизвестно";NSString *label=[names componentsJoinedByString:@", "];return [g[@"os_source"] isEqualToString:@"depot"]?[label stringByAppendingString:@" ~"]:label;}if([c.identifier isEqualToString:@"name"]&&[self.favorites[[self gameKey:g[@"appid"]]] boolValue])return [@"★ " stringByAppendingString:g[@"name"]];return g[c.identifier];}
- (BOOL)isTransfer {return [@[@"download_approved",@"repair",@"resume"] containsObject:self.operation?:@""];}
- (BOOL)isPreview {return [@[@"preview",@"auto_preview"] containsObject:self.operation?:@""];}
- (NSString *)selectionKey {return [NSString stringWithFormat:@"501:%@:%@:%@:%@:%@:%@",[NSProcessInfo processInfo].operatingSystemVersionString,[self accountKey],self.appID.stringValue,self.automaticVersion?@"AUTO":self.branch.stringValue,self.depot.stringValue,self.manifest.stringValue];}
- (NSDictionary *)cachedPlan {
    NSDictionary *old=self.previewHistory[[self selectionKey]];NSString *pid=old[@"id"];
    double age=[[NSDate date] timeIntervalSince1970]-[old[@"time"] doubleValue];
    if(!pid.length||age<0||age>86400||[pid rangeOfString:@"^[a-f0-9]{32}$" options:NSRegularExpressionSearch].location==NSNotFound)return nil;
    NSDictionary *plan=[self read:[NSString stringWithFormat:@"Plans/%@.json",pid]];NSArray *spec=plan[@"spec"];
    if(spec.count!=4||![plan[@"steamid"] isEqualToString:[self accountKey]]||![[spec[0] description] isEqualToString:self.appID.stringValue]||![plan[@"id"] isEqualToString:pid])return nil;
    return plan;
}
- (BOOL)selectedHasMacOrUnknown {
    for(NSDictionary *g in self.allGames)if([g[@"appid"] isEqualToString:self.appID.stringValue]){
        NSString *os=g[@"os"]?:@"";return !os.length||[os isEqualToString:@"?"]||[self platformRank:os]==0;
    }return NO;
}
- (void)cancelPreviewTimer { [self.previewTimer invalidate];self.previewTimer=nil;self.previewPending=NO; }
- (void)schedulePreview {
    [self cancelPreviewTimer];
    if(self.pendingPrepared||self.deferredPlayArgs||self.autoResumeFolder)return;
    if(![self validApp]||[[self accountKey] isEqualToString:@"local"])return;
    if(![self selectedHasMacOrUnknown]){self.compatLabel.stringValue=@"Каталог: версия macOS не указана";return;}
    NSDictionary *old=[self cachedPlan];
    if(old){
        if(self.automaticVersion&&[old[@"branch"] length])self.branch.stringValue=old[@"branch"];
        [self showCompatibility];return;
    }
    self.previewPending=YES;
    self.previewTimer=[NSTimer scheduledTimerWithTimeInterval:1.4 target:self selector:@selector(runPreview:) userInfo:[self selectionKey] repeats:NO];
}
- (void)runPreview:(NSTimer *)timer {
    self.previewTimer=nil;
    if(!self.previewPending||![[self selectionKey] isEqualToString:timer.userInfo])return;
    [self requestRequirements:self.appID.stringValue];
    if(self.task&&[self isTransfer]){self.previewPending=NO;[self startParallelProbe];return;}
    if(self.task||self.deferredPlayArgs||self.autoResumeFolder)return;
    self.previewPending=NO;self.previewKeyInFlight=[self selectionKey];
    [self start:@[self.automaticVersion?@"auto_preview":@"preview",self.appID.stringValue,self.automaticVersion?@"public":self.branch.stringValue,self.depot.stringValue,self.manifest.stringValue]];
    if(self.task)self.compatLabel.stringValue=@"Анализ совместимости…";
}
- (void)tableViewSelectionDidChange:(NSNotification *)n {
    if(self.reloadingLibrary)return;NSInteger r=self.table.selectedRow;if(r<0||r>=self.games.count){[self showCover];[self updateAction];return;}
    NSString *a=self.games[r][@"appid"];
    // Keyboard selection changes the visible game too, without toggling it.
    if(self.splitVisible&&NSApp.currentEvent.type==NSEventTypeKeyDown)self.cardApp=a;
    if(![a isEqualToString:self.appID.stringValue]){
        if(self.task.isRunning&&[self isPreview]){self.pausing=YES;[self.task terminate];}
        self.appID.stringValue=a;NSDictionary *saved=self.preferredVersions[[self gameKey:a]];
        self.automaticVersion=saved[@"automatic"]?[saved[@"automatic"] boolValue]:(!saved||([saved[@"branch"] isEqualToString:@"public"]&&![saved[@"depot"] length]&&![saved[@"manifest"] length]));
        self.branch.stringValue=self.automaticVersion?@"public":(saved[@"branch"]?:@"public");self.depot.stringValue=self.automaticVersion?@"":(saved[@"depot"]?:@"");self.manifest.stringValue=self.automaticVersion?@"":(saved[@"manifest"]?:@"");
        [self populateVersions];
    }
    if((!self.task||([self isTransfer]&&![self.activeApp isEqual:a]))&&[self nativeBridgeHasApp:a]){if([self registrationReady:a])[self.registeredApps addObject:a];else [self.registeredApps removeObject:a];}
    [self updateInstalls];[self showCover];[self showCompatibility];
    if([self selectedInstall]&&self.automaticVersion){[self cancelPreviewTimer];if(!self.compatLabel.toolTip&&[self.compatLabel.stringValue isEqualToString:@"Совместимость: не проверена"])self.compatLabel.stringValue=@"Локальная копия. Совместимость не подтверждена.";}else [self schedulePreview];
}
- (void)setBusy:(BOOL)b { self.loginButton.enabled=!b; self.refreshButton.enabled=!b; self.logoutButton.enabled=!b;self.versionPicker.enabled=!b;self.versionsButton.enabled=!b;self.advancedButton.enabled=!b;[self updateAction]; }
- (void)start:(NSArray *)args {
    if(self.profileRestartPending){self.statusLabel.stringValue=@"Сначала заверши однократную настройку Steam.";return;}
    if(self.pendingPrepared){self.statusLabel.stringValue=@"Ожидаем Steam. Отмена: «Пауза / стоп».";return;}
    if(self.task||self.deferredPlayArgs){self.statusLabel.stringValue=@"Другая операция выполняется. Используй «Пауза / стоп» при необходимости.";return;}
    if([self workerLocked]){self.queueActive=NO;self.statusLabel.stringValue=@"Сетевое ядро занято предыдущей операцией. Повтори позже.";return;}
    NSString *requested=args.firstObject;

    if([requested isEqualToString:@"prepare_launch"]||[requested hasPrefix:@"cloud_"]){self.statusLabel.stringValue=@"Native Bridge: прямой запуск и старая синхронизация отключены.";return;}
    if([self nativeBridgeActive]&&[@[@"logout",@"keychain_enable"] containsObject:requested]){self.statusLabel.stringValue=@"Игры привязаны к текущему аккаунту. Для повторного входа выбери «Войти по QR-коду» и тот же аккаунт.";return;}
    if([@[@"login",@"logout"] containsObject:requested]&&([self hasTrackedGames])){
        self.statusLabel.stringValue=@"Смена аккаунта недоступна во время игры или синхронизации Cloud.";return;
    }
    if([@[@"download_approved",@"repair",@"resume"] containsObject:requested]&&args.count>1){
        if(self.autoResumeFolder){self.statusLabel.stringValue=@"Есть отложенная загрузка. Сначала дождись её возобновления или нажми «Пауза / стоп».";return;}
        NSString *app=nil;
        if([requested isEqualToString:@"download_approved"]){NSDictionary *plan=[self read:[NSString stringWithFormat:@"Plans/%@.json",args[1]]];app=[[plan[@"spec"] firstObject] description];}
        else{NSDictionary *job=[self readAbsoluteJob:args[1]];app=[job[@"app"] description];}
        if([self isGameRunning:app]){self.statusLabel.stringValue=@"Нельзя изменять файлы запущенной игры.";return;}

    }
    self.operation=requested;
    self.transferIdentity=nil;
    if([self isTransfer]&&args.count>1) {
        self.transferIdentity=[requested isEqualToString:@"download_approved"]
            ?[self read:[NSString stringWithFormat:@"Plans/%@.json",args[1]]]:[self readAbsoluteJob:args[1]];
    }
    if([self isTransfer])self.lastFolder=nil;self.activeApp=self.appID.stringValue;if([self.operation isEqualToString:@"download_approved"]){NSDictionary *plan=[self read:[NSString stringWithFormat:@"Plans/%@.json",args[1]]];self.activeApp=[[plan[@"spec"] firstObject] description];}else if([self isTransfer]&&args.count>1){NSDictionary *job=[self readAbsoluteJob:args[1]];self.activeApp=[job[@"app"] description];}self.pausing=NO;if(![self isPreview])[self cancelPreviewTimer];
    if([self isTransfer])[self requestRequirements:self.activeApp];
    if(![[NSFileManager defaultManager] isExecutableFileAtPath:self.python]){ self.statusLabel.stringValue=@"Не найдено окружение Python. Повторно открой установщик SteamLegacy.";return; }
    NSString *operationID=[[[[NSUUID UUID] UUIDString] lowercaseString] stringByReplacingOccurrencesOfString:@"-" withString:@""];
    self.workerStateName=[NSString stringWithFormat:@"state-%@.json",operationID];self.qr.image=nil;self.qr.hidden=YES; self.lastQR=nil;
    NSTask *task=[NSTask new]; task.launchPath=self.python; task.arguments=[@[[[NSBundle mainBundle] pathForResource:@"persistent_worker" ofType:@"pyc"]] arrayByAddingObjectsFromArray:args]; task.currentDirectoryPath=self.root;
    NSMutableDictionary *env=[[[NSProcessInfo processInfo] environment] mutableCopy];env[@"STEAMLEGACY_STATE_ID"]=operationID;env[@"STEAMLEGACY_LIMIT_KIB"]=@"0";task.environment=env;
    task.standardInput=[NSFileHandle fileHandleWithNullDevice]; task.standardOutput=[NSFileHandle fileHandleWithNullDevice]; task.standardError=[NSFileHandle fileHandleWithNullDevice];
    @try { [task launch]; self.task=task; [self updatePollTimer]; [self setBusy:YES]; if([self isTransfer]){[self showCompatibility];if(self.requirementsWindow.isVisible)[self renderRequirements];} self.progress.indeterminate=YES;self.progress.hidden=NO; [self.progress startAnimation:nil]; self.statusLabel.stringValue=[self.operation isEqualToString:@"sync_cloud"]?@"Steam Cloud: проверка сохранений…":([self isPreview]?@"Автоматическая проверка выбранной игры…":@"Запуск сетевого ядра…"); } @catch(NSException *e) {[self clearWorkerState];self.statusLabel.stringValue=@"Не удалось запустить Python.";}
}
- (void)login:(id)s { self.loginAttempted=YES;[self start:@[@"login"]];[self updateNavigation]; }
- (void)refresh:(id)s { [self start:@[@"refresh"]]; }
- (void)check:(id)s { [self start:@[@"check"]]; }
- (void)updateAction {
    NSDictionary *r=[self selectedInstall];BOOL incomplete=[r[@"kind"] isEqualToString:@"managed"]&&![r[@"state"] isEqualToString:@"Проверена"];
    BOOL active=self.task&&[self isTransfer];BOOL same=active&&[self.activeApp isEqualToString:self.appID.stringValue];
    BOOL ready=(r&&!incomplete)||[self nativeBridgeHasApp:self.appID.stringValue];
    BOOL registered=[self.registeredApps containsObject:self.appID.stringValue?:@""];
    self.downloadButton.title=same?@"Пауза":(active?(ready?@"Играть":r?@"Загрузка другой игры":@"В очередь"):([self nativeBridgeHasApp:self.appID.stringValue]?(registered?@"Играть":@"Завершить установку"):!r?@"Скачать":incomplete?@"Продолжить / восстановить":@"Играть"));
    self.downloadButton.enabled=!self.pendingPrepared&&!self.deferredPlayArgs&&[self validApp]&&self.table.selectedRow>=0&&(!self.task||(active&&!self.pausing&&(same||!r||ready)));
    if(self.profileRestartPending){self.downloadButton.enabled=NO;}
    if(active&&!same&&ready){BOOL canPlay=registered&&[self nativeBridgeHasApp:self.appID.stringValue]&&(!r||!incomplete)&&![self hasTrackedGames]&&[self runningOfficialSteam]!=nil;self.downloadButton.title=canPlay?@"Играть":@"Дождись загрузки";self.downloadButton.enabled=canPlay&&!self.pausing&&!self.profileRestartPending;}
    if([self isGameRunning:self.appID.stringValue]){self.downloadButton.title=@"Игра запущена";self.downloadButton.enabled=NO;}
    if([[self accountKey] isEqualToString:@"local"]){self.downloadButton.title=@"Войти";self.downloadButton.enabled=!self.task&&!self.profileRestartPending;}
    self.downloadButton.toolTip=[self.downloadButton.title isEqualToString:@"Играть"]?@"Запустить игру через Steam, не синхронизируя сохранения.":self.downloadButton.title;
    if([self.removalRequest[@"app"] isEqual:self.appID.stringValue]){
        self.downloadButton.title=@"Удаление…";self.downloadButton.enabled=NO;
    }
    self.cloudButton.hidden=!ready;
    [self.downloadButton setNeedsDisplay:YES];
    [self updateCloudStatus];[self updateNavigation];
}
- (void)chooseInstall:(id)sender {
    if(self.task||![self validApp]||self.installPicker.numberOfItems<2)return;
    NSAlert *a=[NSAlert new];a.messageText=@"Локальная копия";
    NSPopUpButton *picker=[[NSPopUpButton alloc] initWithFrame:NSMakeRect(0,0,410,28) pullsDown:NO];
    for(NSMenuItem *item in self.installPicker.itemArray)[picker addItemWithTitle:item.title];
    [picker selectItemAtIndex:self.installPicker.indexOfSelectedItem];a.accessoryView=picker;
    [a addButtonWithTitle:@"Выбрать"];[a addButtonWithTitle:@"Отмена"];
    if([a runModal]==NSAlertFirstButtonReturn&&picker.indexOfSelectedItem>=0){[self.installPicker selectItemAtIndex:picker.indexOfSelectedItem];[self installChanged:nil];}
}
- (void)installChanged:(id)s {[self updateAction];[self showPlayStats];}
- (void)primary:(id)s {
    if(!self.task&&[[self accountKey] isEqualToString:@"local"]){[self login:nil];return;}
    if(self.table.selectedRow<0)return;
    if(self.task){if([self isTransfer]){if([self.activeApp isEqualToString:self.appID.stringValue])[self cancel:nil];else{NSDictionary *r=[self selectedInstall];if([self nativeBridgeHasApp:self.appID.stringValue]&&(!r||![r[@"kind"] isEqualToString:@"managed"]||[r[@"state"] isEqualToString:@"Проверена"]))[self play:nil];else if(!r){[self enqueue:nil];self.queueActive=YES;}}}return;}
    NSDictionary *r=[self selectedInstall];if([self nativeBridgeHasApp:self.appID.stringValue]){[self nativeBridgeLaunch:nil];return;}if(!r)[self download:nil];else if([r[@"kind"] isEqualToString:@"managed"]&&![r[@"state"] isEqualToString:@"Проверена"])[self repair:nil];else [self play:nil];
}
- (void)autoSelect:(id)s{if(![self validApp]){self.statusLabel.stringValue=@"Выбери игру.";return;}[self cancelPreviewTimer];[self start:@[@"auto",self.appID.stringValue,@"public",@"",@""]];}
- (void)probe:(id)s{if(self.task&&[self isTransfer]){[self startParallelProbe];return;}if(self.task){self.statusLabel.stringValue=@"Дождись окончания текущей операции.";return;}if(![self validApp]){self.statusLabel.stringValue=@"Выбери игру.";return;}[self cancelPreviewTimer];self.previewKeyInFlight=[self selectionKey];[self start:@[self.automaticVersion?@"auto_preview":@"preview",self.appID.stringValue,self.automaticVersion?@"public":self.branch.stringValue,self.depot.stringValue,self.manifest.stringValue]];}
- (NSString *)byteLabel:(id)value {
    if(![value isKindOfClass:[NSNumber class]])return @"неизвестно";
    double n=[value doubleValue];return n>=1073741824.0?[NSString stringWithFormat:@"%.2f ГиБ",n/1073741824.0]:[NSString stringWithFormat:@"%.1f МиБ",n/1048576.0];
}
- (void)showSizes {
    NSString *app=self.appID.stringValue, *branch=self.branch.stringValue;
    NSDictionary *estimate=nil,*checked=nil;
    BOOL partial=self.depot.stringValue.length>0 || self.manifest.stringValue.length>0;
    if(!partial){
        for(NSDictionary *g in self.allGames)if([g[@"appid"] isEqualToString:app]){estimate=g[@"sizes"][branch];break;}
        NSDictionary *versions=[self read:@"versions.json"];
        if([versions[@"appid"] isEqualToString:app]&&versions[@"sizes"][branch])estimate=versions[@"sizes"][branch];
    }
    if([self validApp]){
        NSDictionary *data=[self read:[NSString stringWithFormat:@"compatibility-%@.json",app]];
        for(NSDictionary *r in (([data[@"steamid"] isEqualToString:[self accountKey]]||!data[@"steamid"])?data[@"rows"]:@[])){
            if(![r[@"branch"] isEqualToString:branch]||![r[@"size_known"] boolValue])continue;
            NSArray *pairs=r[@"pairs"];
            if(partial){
                if(![r[@"scope"] isEqualToString:@"depot"]||pairs.count!=1)continue;
                NSArray *pair=pairs.firstObject;
                if(![[pair[0] description] isEqualToString:self.depot.stringValue]||(self.manifest.stringValue.length&&![[pair[1] description] isEqualToString:self.manifest.stringValue]))continue;
            }else if(![r[@"scope"] isEqualToString:@"full"])continue;
            checked=r;break;
        }
    }
    NSDictionary *cached=[self cachedPlan];if([cached[@"size_known"] boolValue])checked=cached;
    NSDictionary *values=checked?:estimate;
    id disk=values[@"size"], transfer=values[@"download"];
    NSDictionary *fs=[[NSFileManager defaultManager] attributesOfFileSystemForPath:[self path:@"Games"] error:nil];
    NSNumber *free=fs[NSFileSystemFreeSize];
    NSString *source=checked?@"проверенный манифест":estimate?@"оценка каталога":@"уточняется при анализе";
    NSString *warning=([disk isKindOfClass:[NSNumber class]]&&free&&[disk doubleValue]>free.doubleValue)?@" · места мало":@"";
    self.sizeLabel.stringValue=[NSString stringWithFormat:@"На диске: %@ · Загрузка: %@\nСвободно: %@%@ · %@",[self byteLabel:disk],[self byteLabel:transfer],[self byteLabel:free],warning,source];
    self.sizeLabel.textColor=warning.length?SLColor(0xffd5cd):SLText();
    self.sizeLabel.toolTip=@"Размер полной новой копии выбранной ветки для macOS. Загрузка приблизительная; служебные файлы, повторы и запас места не включены. Данные манифеста относятся к последней проверенной сборке.";
}
- (void)showCompatibilityAction:(id)s{[self rememberVersion];[self showCompatibility];}
- (void)showCompatibility {
    BOOL selected=[self validApp];
    self.compatLabel.hidden=!selected;self.requirementsButton.hidden=!selected;self.sizeLabel.hidden=!selected;self.playLabel.hidden=!selected;
    [self showSizes];self.gameTitle.stringValue=@"Выбери игру";
    for(NSDictionary *g in self.allGames)if([g[@"appid"] isEqualToString:self.appID.stringValue]){self.gameTitle.stringValue=g[@"name"]?:@"Игра";break;}
    self.gameTitle.toolTip=self.gameTitle.stringValue;
    self.compatLabel.stringValue=@"Совместимость: не проверена";self.compatLabel.toolTip=nil;
    if(![self validApp])return;
    NSDictionary *d=[self read:[NSString stringWithFormat:@"compatibility-%@.json",self.appID.stringValue]];
    BOOL reportMatches=[d[@"appid"] isEqualToString:self.appID.stringValue]&&(!d[@"steamid"]||[d[@"steamid"] isEqualToString:[self accountKey]]);
    BOOL active=self.task&&[self isTransfer]&&[self.activeApp isEqualToString:self.appID.stringValue];
    NSDictionary *cached=active?nil:[self cachedPlan];
    NSDictionary *transfer=self.transferIdentity;
    BOOL useApproved=active&&[self.operation isEqualToString:@"download_approved"]&&[transfer[@"steamid"] isEqualToString:[self accountKey]];
    NSArray *report=useApproved?@[transfer]:(cached?@[cached]:(reportMatches?d[@"rows"]:@[]));
    for(NSDictionary *r in report){
        NSArray *pairs=r[@"pairs"];
        if(active){
            if(![transfer[@"branch"] isEqualToString:r[@"branch"]]||![transfer[@"pairs"] count]||![transfer[@"pairs"] isEqual:pairs])continue;
        }else if(![r[@"branch"] isEqualToString:self.branch.stringValue])continue;
        else if(self.depot.stringValue.length||self.manifest.stringValue.length){
            if(![r[@"scope"] isEqualToString:@"depot"]||pairs.count!=1)continue;
            NSArray *pair=pairs.firstObject;if(![[pair[0] description] isEqualToString:self.depot.stringValue]||(self.manifest.stringValue.length&&![[pair[1] description] isEqualToString:self.manifest.stringValue]))continue;
        }else if(![r[@"scope"] isEqualToString:@"full"])continue;
        NSString *state=r[@"state"];
        NSString *runtime=r[@"runtime_state"];
        NSString *label=[state isEqualToString:@"bad"]?@"Несовместима":[runtime isEqualToString:@"abi_failure"]?@"Ошибка ABI":[r[@"abi_warnings"] count]?@"Риск ABI":[runtime isEqualToString:@"session_ok"]?@"Сеанс завершён штатно":[runtime isEqualToString:@"early_exit"]?@"Быстрый нештатный выход":[state isEqualToString:@"pass"]?@"Предварительно совместима":@"Не определена";
        self.compatLabel.stringValue=[NSString stringWithFormat:@"%@ · macOS %@ · %@",r[@"branch"],r[@"minos"],label];
        self.compatLabel.toolTip=r[@"reason"];break;
    }
    if([self.parallelProbeKey isEqual:[self selectionKey]]){
        if(self.parallelProbeTask)self.compatLabel.stringValue=@"Анализ одновременно с загрузкой…";
        else if(self.parallelProbeResult){
            NSDictionary *r=self.parallelProbeResult[@"probe"];
            if([self.parallelProbeResult[@"ok"] boolValue]&&[r isKindOfClass:[NSDictionary class]]){
                NSString *label=[r[@"state"] isEqual:@"pass"]?@"Предварительно совместима":[r[@"state"] isEqual:@"bad"]?@"Несовместима":@"Не определена";
                self.compatLabel.stringValue=[NSString stringWithFormat:@"Анализ %@ · macOS %@ · %@",r[@"branch"]?:@"?",r[@"minos"]?:@"?",label];
                self.compatLabel.toolTip=r[@"reason"];
            }else self.compatLabel.toolTip=self.parallelProbeResult[@"message"];
        }
    }

}
- (void)startParallelProbe {
    if(!self.task.isRunning||![self isTransfer]||![self validApp]||self.parallelProbeTask)return;
    NSString *script=[[NSBundle mainBundle] pathForResource:@"parallel_actions" ofType:@"pyc"];
    if(!script||!self.python.length)return;
    NSString *app=[self.appID.stringValue copy],*key=[self selectionKey],*account=[self accountKey];
    self.parallelProbeResult=nil;self.parallelProbeKey=key;
    NSTask *task=[NSTask new];NSPipe *output=[NSPipe pipe];
    task.launchPath=self.python;task.arguments=@[script,@"probe",self.automaticVersion?@"auto_preview":@"preview",app,self.automaticVersion?@"public":self.branch.stringValue,self.depot.stringValue,self.manifest.stringValue];
    task.standardInput=[NSFileHandle fileHandleWithNullDevice];task.standardOutput=output;task.standardError=[NSFileHandle fileHandleWithNullDevice];
    @try{[task launch];}@catch(NSException *e){return;}
    self.parallelProbeTask=task;
    if([app isEqual:self.appID.stringValue])self.compatLabel.stringValue=@"Анализ одновременно с загрузкой…";
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY,0), ^{
        NSData *bytes=[output.fileHandleForReading readDataToEndOfFile];[task waitUntilExit];
        id decoded=bytes.length<262144?[NSJSONSerialization JSONObjectWithData:bytes options:0 error:nil]:nil;
        dispatch_async(dispatch_get_main_queue(), ^{
            if(self.parallelProbeTask!=task)return;
            self.parallelProbeTask=nil;
            if(![account isEqual:[self accountKey]])return;
            if([decoded isKindOfClass:[NSDictionary class]]&&[decoded[@"ok"] boolValue]&&[decoded[@"app"] isEqual:app]&&[decoded[@"steamid"] isEqual:account]){
                self.parallelProbeResult=decoded;
            }else self.parallelProbeResult=@{@"ok":@NO,@"message":([decoded isKindOfClass:[NSDictionary class]]&&[decoded[@"message"] isKindOfClass:[NSString class]])?decoded[@"message"]:@"Не удалось завершить анализ; повтори проверку."};
            if([key isEqual:[self selectionKey]]){[self showCompatibility];if(self.requirementsWindow.isVisible)[self renderRequirements];}
        });
    });
}
- (void)parallelPlay:(NSString *)app {
    if(!self.task.isRunning||![self isTransfer]||self.pausing||!self.activeApp.length||[app isEqual:self.activeApp]||
       self.pendingPrepared||self.profileRestartPending||[self hasTrackedGames]||![self runningOfficialSteam]){
        self.statusLabel.stringValue=@"Можно запустить только другую полностью установленную игру при работающем Steam.";return;
    }
    NSURL *url=[self officialSteamURL];
    NSString *script=[[NSBundle mainBundle] pathForResource:@"parallel_actions" ofType:@"pyc"];
    if(!url||!script||![self referenceLaunchAllowed:url])return;
    NSTask *task=[NSTask new];NSPipe *out=[NSPipe pipe];task.launchPath=self.python;
    task.arguments=@[script,@"launch",app,self.activeApp,url.path];task.standardInput=[NSFileHandle fileHandleWithNullDevice];
    task.standardOutput=out;task.standardError=[NSFileHandle fileHandleWithNullDevice];
    @try{[task launch];NSData *bytes=[out.fileHandleForReading readDataToEndOfFile];[task waitUntilExit];
        id st=bytes.length<65536?[NSJSONSerialization JSONObjectWithData:bytes options:0 error:nil]:nil;
        if(![st isKindOfClass:[NSDictionary class]]||![st[@"ok"] boolValue]||![st[@"native_app"] isEqual:app]){
            self.statusLabel.stringValue=[st isKindOfClass:[NSDictionary class]]?st[@"message"]?:@"Не удалось проверить запуск.":@"Не удалось проверить запуск.";return;
        }
        if(![self runningOfficialSteam]||[self hasTrackedGames]||[app isEqual:self.activeApp])return;
        [self.registeredApps addObject:app];[self nativeDispatch:st];[self updateAction];
    }@catch(NSException *e){self.statusLabel.stringValue=@"Не удалось проверить установленную игру. Загрузка продолжается.";}
}

- (void)requestRequirements:(NSString *)app {
    if(!app.length||[app rangeOfString:@"^[1-9][0-9]{0,9}$" options:NSRegularExpressionSearch].location==NSNotFound||app.longLongValue>4294967295LL||self.requirementsTask)return;
    if(!self.requirementsCache)self.requirementsCache=[NSMutableDictionary dictionary];
    NSDictionary *old=self.requirementsCache[app];
    if(old&&[[NSDate date] timeIntervalSinceDate:old[@"at"]]<([old[@"state"] isEqual:@"error"]?30:21600))return;
    // Public data has no effect on the active download, session, or selected manifest.
    NSString *script=[[NSBundle mainBundle] pathForResource:@"store_requirements" ofType:@"pyc"];
    if(!script||!self.python.length)return;
    NSTask *worker=[NSTask new];NSPipe *pipe=[NSPipe pipe];
    worker.launchPath=self.python;worker.arguments=@[script,app];
    worker.standardInput=[NSFileHandle fileHandleWithNullDevice];worker.standardOutput=pipe;
    worker.standardError=[NSFileHandle fileHandleWithNullDevice];
    @try{[worker launch];}@catch(NSException *e){self.requirementsCache[app]=@{@"state":@"error",@"at":[NSDate date]};return;}
    self.requirementsTask=worker;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY,0), ^{
        NSData *data=[pipe.fileHandleForReading readDataToEndOfFile];
        [worker waitUntilExit];
        id decoded=data.length&&data.length<262144?[NSJSONSerialization JSONObjectWithData:data options:0 error:nil]:nil;
        dispatch_async(dispatch_get_main_queue(), ^{
            self.requirementsTask=nil;
            if(self.requirementsCache.count>=100)[self.requirementsCache removeObjectForKey:self.requirementsCache.allKeys.firstObject];
            NSMutableDictionary *row=worker.terminationStatus==0&&[decoded isKindOfClass:[NSDictionary class]]&&[decoded[@"app"] isEqualToString:app]?[decoded mutableCopy]:[NSMutableDictionary dictionaryWithObject:@"error" forKey:@"state"];
            row[@"at"]=[NSDate date];self.requirementsCache[app]=row;
            if(self.requirementsWindow.isVisible&&[self.requirementsApp isEqualToString:self.appID.stringValue]){
                if(![self.requirementsApp isEqualToString:app])[self requestRequirements:self.requirementsApp];
                [self renderRequirements];
            }
        });
    });
}
- (void)renderRequirements {
    if(![self.requirementsApp isEqualToString:self.appID.stringValue])return;
    self.requirementsWindow.title=[NSString stringWithFormat:@"%@ · Совместимость",self.gameTitle.stringValue];
    NSMutableString *out=[NSMutableString stringWithFormat:@"%@\n%@\n%@\n",self.compatLabel.stringValue,self.compatLabel.toolTip?:@"Проверка сборки смотрит ОС и исполняемые файлы, но не гарантирует запуск.",self.sizeLabel.stringValue];
    NSDictionary *row=self.requirementsCache[self.requirementsApp];
    NSDictionary *mac=row[@"local"];
    if(mac.count)[out appendFormat:@"\nТвой Mac\nmacOS: %@\nПроцессор: %@\nОЗУ: %@\nГрафика: %@\n",
        [mac[@"os"] length]?mac[@"os"]:@"не определена",[mac[@"cpu"] length]?mac[@"cpu"]:@"не определён",
        [mac[@"ram"] unsignedLongLongValue]?[self byteLabel:mac[@"ram"]]:@"не определено",[mac[@"gpu"] length]?mac[@"gpu"]:@"не определена"];
    [out appendString:@"\nТребования из магазина Steam (могут отличаться для старых сборок)\n"];
    if([row[@"state"] isEqual:@"ok"]){
        NSDictionary *published=row[@"platforms"];
        for(NSArray *platform in @[@[@"mac",@"macOS"],@[@"windows",@"Windows"],@[@"linux",@"SteamOS / Linux"]]){
            NSDictionary *details=published[platform[0]];
            if(!details.count)continue;
            BOOL isMac=[platform[0] isEqual:@"mac"];
            [out appendFormat:@"\n%@\n",platform[1]];
            for(NSArray *level in @[@[@"minimum",@"Минимальные",@"min_ram"],@[@"recommended",@"Рекомендуемые",@"rec_ram"]]){
                NSArray *lines=details[level[0]];
                if(lines.count){
                    [out appendFormat:@"%@:\n%@\n",level[1],[lines componentsJoinedByString:@"\n"]];
                    if(isMac&&[row[level[2]] length])[out appendFormat:@"%@\n",row[level[2]]];
                }
            }
        }
        if(!published[@"mac"])[out appendString:@"\nТребований для macOS нет. Данные для других ОС не означают, что игра запустится на Mac."];
    }else if([row[@"state"] isEqual:@"unpublished"])[out appendString:@"Steam не вернул опубликованные требования для этой игры."];
    else if([row[@"state"] isEqual:@"error"]){
        [out appendString:@"Не удалось получить требования из магазина Steam."];
        if([row[@"detail"] length])[out appendFormat:@" (%@)",row[@"detail"]];
        [out appendString:@"\nМожно открыть страницу игры в браузере или повторить позже."];
    }
    else [out appendString:self.requirementsTask?@"Получаем требования независимо от загрузки игры…":@"Требования пока недоступны."];
    if(![self.requirementsText.string isEqualToString:out])self.requirementsText.string=out;
}
- (void)openRequirementsStore:(id)sender {
    NSString *app=self.requirementsApp;
    if(!app.length||[app rangeOfString:@"^[1-9][0-9]{0,9}$" options:NSRegularExpressionSearch].location==NSNotFound||app.longLongValue>4294967295LL)return;
    NSURL *url=[NSURL URLWithString:[NSString stringWithFormat:@"https://store.steampowered.com/app/%@/#game_area_sys_req",app]];
    if(url)[[NSWorkspace sharedWorkspace] openURL:url];
}
- (void)compatInfo:(id)sender {
    if(![self validApp])return;
    [self showCompatibility];
    self.requirementsApp=self.appID.stringValue;
    if(!self.requirementsWindow){
        NSWindow *window=[[NSWindow alloc] initWithContentRect:NSMakeRect(0,0,600,470)
            styleMask:NSWindowStyleMaskTitled|NSWindowStyleMaskClosable|NSWindowStyleMaskResizable
            backing:NSBackingStoreBuffered defer:NO];
        window.releasedWhenClosed=NO;window.minSize=NSMakeSize(380,240);
        NSButton *store=[[NSButton alloc] initWithFrame:NSMakeRect(12,7,170,28)];
        store.title=@"Страница в Steam";store.bezelStyle=NSBezelStyleRounded;
        store.target=self;store.action=@selector(openRequirementsStore:);[window.contentView addSubview:store];
        NSRect bounds=window.contentView.bounds;bounds.origin.y+=42;bounds.size.height-=42;
        NSScrollView *scroll=[[NSScrollView alloc] initWithFrame:bounds];
        scroll.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;scroll.hasVerticalScroller=YES;
        NSTextView *view=[[NSTextView alloc] initWithFrame:scroll.bounds];view.editable=NO;view.selectable=YES;
        view.font=[NSFont systemFontOfSize:13];view.textContainerInset=NSMakeSize(14,12);
        view.autoresizingMask=NSViewWidthSizable;view.horizontallyResizable=NO;view.verticallyResizable=YES;
        view.textContainer.widthTracksTextView=YES;
        scroll.documentView=view;[window.contentView addSubview:scroll];[window center];
        self.requirementsWindow=window;self.requirementsText=view;
    }
    [self requestRequirements:self.requirementsApp];if(self.task&&[self isTransfer])[self startParallelProbe];[self renderRequirements];
    [self.requirementsWindow makeKeyAndOrderFront:nil];
}
- (void)checkCompatibilityAgain:(id)sender {
    if(![self validApp])return;
    [self compatInfo:nil];
    if(!self.task)[self probe:nil];
}
- (BOOL)contextSelect {NSInteger r=self.table.clickedRow;if(r<0||r>=self.games.count||![self tableView:self.table shouldSelectRow:r])return NO;[self.table selectRowIndexes:[NSIndexSet indexSetWithIndex:r] byExtendingSelection:NO];return [self.appID.stringValue isEqualToString:self.games[r][@"appid"]];}
- (void)contextPlay:(id)s{if(![self contextSelect])return;[self play:nil];}
- (void)contextDownload:(id)s{
    if(![self contextSelect])return;
    if([self nativeBridgeHasApp:self.appID.stringValue]||[self selectedInstall]){
        self.statusLabel.stringValue=@"Сначала удали установленную игру через «Удалить». Затем выбери версию в меню игры.";
        return;
    }
    [self chooseVersion:nil];
}
- (void)contextFolder:(id)s{if(![self contextSelect])return;[self openGames:nil];}
- (void)contextProbe:(id)s{if(![self contextSelect])return;[self compatInfo:nil];}
- (void)contextRepair:(id)s{if(![self contextSelect])return;[self repair:nil];}
- (void)contextAdvanced:(id)s{if(![self contextSelect])return;[self advanced:nil];}
- (void)contextHide:(id)s{if(![self contextSelect])return;NSString *app=self.appID.stringValue;BOOL hidden=self.hiddenGames[app]?[self.hiddenGames[app] boolValue]:(self.libraryFilter.indexOfSelectedItem==3);self.hiddenGames[app]=@(!hidden);[[NSUserDefaults standardUserDefaults] setObject:self.hiddenGames forKey:@"HiddenGames"];[self filter:nil];}
- (void)contextDelete:(id)s{if(![self contextSelect])return;[self deleteGame:nil];}
- (void)stopRemovalWatch {
    [self.removalTimer invalidate];self.removalTimer=nil;self.removalRequest=nil;self.removalReadyCount=0;
}
- (void)deleteGame:(id)s {
    if(self.task||self.pendingPrepared||self.deferredPlayArgs||self.autoResumeFolder||self.profileRestartPending||[self hasTrackedGames]){
        self.statusLabel.stringValue=@"Дождись завершения операций и закрой игры.";return;
    }
    if(![self validApp]||[[self accountKey] isEqualToString:@"local"])return;
    if(self.removalRequest){[self stopRemovalWatch];}
    NSDictionary *r=[self selectedInstall];NSString *app=self.appID.stringValue,*account=[self accountKey];
    NSString *folder=[r[@"folder"] isKindOfClass:[NSString class]]?r[@"folder"]:@"";
    if(!folder.length&&![self nativeBridgeHasApp:app]){
        NSDictionary *registry=[self read:@"native-bridge.json"];
        NSDictionary *old=[registry[@"schema"] integerValue]==1?registry:registry[@"games"][app];
        if([old[@"app"] isEqual:app]&&[old[@"folder"] isKindOfClass:[NSString class]])folder=old[@"folder"];
        else {self.statusLabel.stringValue=@"Игра не установлена.";return;}
    }
    [self cancelPreviewTimer];
    NSAlert *a=[NSAlert new];a.alertStyle=NSAlertStyleWarning;
    a.messageText=@"Удалить игру?";
    a.informativeText=[NSString stringWithFormat:@"%@\nЛицензия и облачные файлы останутся. Steam удалит установленную игру. Сейвы внутри папки игры Steam тоже может удалить; если они важны, сначала сохрани их отдельно. Оставшиеся файлы папки будут перемещены в Корзину.",[self downloadName:app]];
    [a addButtonWithTitle:@"Отмена"];[a addButtonWithTitle:@"Удалить"];
    if([a runModal]!=NSAlertSecondButtonReturn)return;
    if(self.task||[self hasTrackedGames]||![app isEqualToString:self.appID.stringValue]||![account isEqualToString:[self accountKey]])return;
    [self start:@[@"native_delete_prepare",app,folder]];
}
- (void)beginRemoval:(NSDictionary *)st {
    NSDictionary *r=[st[@"removal"] isKindOfClass:[NSDictionary class]]?st[@"removal"]:nil;
    NSString *app=[r[@"app"] isKindOfClass:[NSString class]]?r[@"app"]:nil,*token=[r[@"token"] isKindOfClass:[NSString class]]?r[@"token"]:nil;
    if(!app.length||token.length!=64||![app isEqualToString:self.appID.stringValue]||
       ![r[@"account"] isEqual:[self accountKey]]||self.task||[self hasTrackedGames])return;
    if([r[@"mode"] isEqualToString:@"local"]){
        [self start:@[@"native_delete_finish",app,token]];return;
    }
    if(![r[@"mode"] isEqualToString:@"steam"])return;
    NSURL *steam=[self officialSteamURL],*request=[NSURL URLWithString:[@"steam://uninstall/" stringByAppendingString:app]];
    NSURL *handler=[[NSWorkspace sharedWorkspace] URLForApplicationToOpenURL:request];
    NSString *innerPath=[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/Steam/Steam.AppBundle/Steam"];
    NSString *resolved=handler.URLByResolvingSymlinksInPath.path;
    BOOL trusted=resolved&&([steam.URLByResolvingSymlinksInPath.path isEqualToString:resolved]||
        [[[NSURL fileURLWithPath:innerPath] URLByResolvingSymlinksInPath].path isEqualToString:resolved]);
    if(!steam||!trusted||![self referenceLaunchAllowed:steam]){
        self.statusLabel.stringValue=@"Открой проверенный Steam и удали игру в библиотеке: Управление → Удалить.";return;
    }
    [self.registrationTimer invalidate];self.registrationTimer=nil;self.registrationApp=nil;
    self.startupHideDeadline=0;[self showOfficialSteam:nil];
    if(![[NSWorkspace sharedWorkspace] openURL:request]){
        self.statusLabel.stringValue=@"Не открылось удаление. В Steam: Управление → Удалить.";return;
    }
    self.removalRequest=r;self.removalReadyCount=0;
    self.removalDeadline=[NSProcessInfo processInfo].systemUptime+180;
    self.removalTimer=[NSTimer scheduledTimerWithTimeInterval:5 target:self selector:@selector(pollRemoval:) userInfo:nil repeats:YES];
    self.statusLabel.stringValue=@"Подтверди удаление выбранной игры в Steam. Ожидаю завершения…";[self updateAction];
}
- (void)pollRemoval:(NSTimer *)timer {
    NSDictionary *r=self.removalRequest;
    if(!r||[NSProcessInfo processInfo].systemUptime>=self.removalDeadline||
       ![r[@"account"] isEqual:[self accountKey]]){
        [self stopRemovalWatch];self.statusLabel.stringValue=@"Удаление не подтверждено. Проверь игру в Steam и при необходимости нажми «Удалить» снова.";
        [self updateAction];return;
    }
    if(self.task||[self hasTrackedGames]||self.pendingPrepared||self.profileRestartPending)return;
    NSString *script=[[NSBundle mainBundle] pathForResource:@"game_removal" ofType:@"pyc"];
    if(!script){[self stopRemovalWatch];return;}
    NSTask *task=[NSTask new];task.launchPath=self.python;task.arguments=@[script,@"--ready",r[@"app"],r[@"token"]];
    NSPipe *out=[NSPipe pipe];task.standardOutput=out;task.standardError=[NSFileHandle fileHandleWithNullDevice];task.standardInput=[NSFileHandle fileHandleWithNullDevice];
    BOOL ready=NO;
    @try{[task launch];NSData *d=[[out fileHandleForReading] readDataToEndOfFile];[task waitUntilExit];
        NSString *answer=[[[NSString alloc] initWithData:d encoding:NSUTF8StringEncoding] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        ready=task.terminationStatus==0&&[answer isEqualToString:@"READY"];}@catch(NSException *e){}
    self.removalReadyCount=ready?self.removalReadyCount+1:0;
    if(self.removalReadyCount>=2){
        [self stopRemovalWatch];[self start:@[@"native_delete_finish",r[@"app"],r[@"token"]]];
    }
}
- (void)confirmPlan:(NSDictionary *)plan {
    if([plan[@"state"] isEqualToString:@"bad"]||![plan[@"pairs"] count]){self.queueActive=NO;self.statusLabel.stringValue=plan[@"reason"]?:@"Не найдено проверенного плана загрузки.";return;}
    // The primary Download click already authorizes a verified full build. Keep the dialog for uncertainty.
    if([plan[@"state"] isEqualToString:@"pass"]&&[plan[@"size_known"] boolValue]&&[plan[@"abi_warnings"] count]==0&&[plan[@"id"] isKindOfClass:[NSString class]]&&[plan[@"scope"] isEqualToString:@"full"]){[self start:@[@"download_approved",plan[@"id"]]];return;}
    NSAlert *a=[NSAlert new];a.messageText=[plan[@"state"] isEqualToString:@"pass"]?@"Предварительная проверка пройдена":@"Совместимость не подтверждена";
    a.informativeText=[NSString stringWithFormat:@"Ветка: %@\nНа диске: %@ · Загрузка: %@\n%@\nСкачать именно проверенные манифесты?",plan[@"branch"],[self byteLabel:[plan[@"size_known"] boolValue]?plan[@"size"]:nil],[self byteLabel:plan[@"download"]],plan[@"reason"]?:@""];
    a.informativeText=[a.informativeText stringByAppendingString:@"\nФайлы будут скачаны непосредственно в библиотеку Steam. Steam может работать в фоне. Не запускай установку этой же игры из Steam одновременно."];
    [a addButtonWithTitle:@"Скачать"];[a addButtonWithTitle:@"Отмена"];if([a runModal]==NSAlertFirstButtonReturn)[self start:@[@"download_approved",plan[@"id"]]];else self.queueActive=NO;
}
- (void)download:(id)s {
    if(![self validApp])return;
    if([self.removalRequest[@"app"] isEqual:self.appID.stringValue]){
        self.statusLabel.stringValue=@"Дождись удаления игры.";return;}
    if([self nativeBridgeHasApp:self.appID.stringValue]||[self selectedInstall]){
        self.queueActive=NO;self.statusLabel.stringValue=@"Сначала удали установленную игру, затем скачай другую версию.";return;}
    if(self.task){if([self isTransfer]&&![self.activeApp isEqualToString:self.appID.stringValue]){[self enqueue:nil];self.queueActive=YES;}return;}
    [self cancelPreviewTimer];NSDictionary *plan=[self cachedPlan];
    if(plan){[self confirmPlan:plan];return;}
    [self start:@[self.automaticVersion?@"auto":@"download",self.appID.stringValue,self.automaticVersion?@"public":self.branch.stringValue,self.depot.stringValue,self.manifest.stringValue]];
}
- (void)appChanged:(id)s{[self updateInstalls];[self showCover];[self showCompatibility];[self schedulePreview];}
- (void)scan:(id)s{[self start:@[@"scan"]];}
- (void)fetchVersions:(id)s{if([self validApp])[self start:@[@"versions",self.appID.stringValue]];else self.statusLabel.stringValue=@"Выбери игру.";}
- (void)populateVersions {
    [self.versionPicker removeAllItems];[self versionPickerPlaceholder];NSDictionary *d=[self read:@"versions.json"];NSMutableSet *seen=[NSMutableSet set];
    if([d[@"appid"] isEqualToString:self.appID.stringValue])for(NSDictionary *r in d[@"rows"]){if([seen containsObject:r[@"branch"]])continue;[seen addObject:r[@"branch"]];[self.versionPicker addItemWithTitle:[NSString stringWithFormat:@"%@ · build %@",r[@"branch"],r[@"build"]]];self.versionPicker.lastItem.representedObject=r;if(!self.automaticVersion&&!self.depot.stringValue.length&&[r[@"branch"] isEqualToString:self.branch.stringValue])[self.versionPicker selectItem:self.versionPicker.lastItem];}
    if(!self.automaticVersion&&self.versionPicker.indexOfSelectedItem==0){[self.versionPicker addItemWithTitle:[NSString stringWithFormat:@"%@ (вручную)",self.branch.stringValue]];self.versionPicker.lastItem.representedObject=@{@"branch":self.branch.stringValue,@"manual":@YES};[self.versionPicker selectItem:self.versionPicker.lastItem];}
}
- (void)chooseVersion:(id)sender {
    if(self.task||![self validApp])return;
    NSDictionary *d=[self read:@"versions.json"];
    if(![d[@"appid"] isEqualToString:self.appID.stringValue]){[self fetchVersions:nil];return;}
    [self cancelPreviewTimer];
    NSAlert *a=[NSAlert new];a.messageText=@"Версия игры";a.informativeText=@"По умолчанию SteamLegacy выбирает совместимую версию автоматически.";
    NSPopUpButton *picker=[[NSPopUpButton alloc] initWithFrame:NSMakeRect(0,0,350,28) pullsDown:NO];
    for(NSMenuItem *item in self.versionPicker.itemArray){[picker addItemWithTitle:item.title];picker.lastItem.representedObject=item.representedObject;}
    if(self.versionPicker.indexOfSelectedItem>=0)[picker selectItemAtIndex:self.versionPicker.indexOfSelectedItem];
    a.accessoryView=picker;[a addButtonWithTitle:@"Применить"];[a addButtonWithTitle:@"Отмена"];
    if([a runModal]==NSAlertFirstButtonReturn&&picker.indexOfSelectedItem>=0){[self.versionPicker selectItemAtIndex:picker.indexOfSelectedItem];[self selectVersion:nil];}
}
- (void)selectVersion:(id)s {
    NSDictionary *r=self.versionPicker.selectedItem.representedObject;if([r[@"manual"] boolValue])return;
    self.automaticVersion=!r;self.branch.stringValue=r[@"branch"]?:@"public";self.depot.stringValue=@"";self.manifest.stringValue=@"";[self rememberVersion];[self showCompatibility];[self schedulePreview];
}
- (void)advanced:(id)s {
    if(self.task||![self validApp]){self.statusLabel.stringValue=@"Выбери игру после окончания текущей операции.";return;}
    [self cancelPreviewTimer];NSAlert *a=[NSAlert new];a.messageText=@"Расширенные настройки игры";a.informativeText=[NSString stringWithFormat:@"AppID: %@. Укажи ветку вручную; DepotID и ManifestID необязательны.",self.appID.stringValue];
    NSView *v=[[NSView alloc] initWithFrame:NSMakeRect(0,0,360,98)];NSArray *names=@[@"Ветка",@"DepotID",@"ManifestID"],*values=@[self.branch.stringValue,self.depot.stringValue,self.manifest.stringValue];NSMutableArray *fields=[NSMutableArray array];
    for(NSUInteger i=0;i<3;i++){CGFloat y=70-32*i;NSTextField *l=[NSTextField labelWithString:names[i]];l.frame=NSMakeRect(0,y,90,24);[v addSubview:l];NSTextField *f=[[NSTextField alloc] initWithFrame:NSMakeRect(95,y,260,24)];f.stringValue=values[i];[v addSubview:f];[fields addObject:f];}
    a.accessoryView=v;[a addButtonWithTitle:@"Применить вручную"];[a addButtonWithTitle:@"Автоподбор"];[a addButtonWithTitle:@"Отмена"];NSModalResponse r=[a runModal];
    if(r==NSAlertFirstButtonReturn){NSString *b=[fields[0] stringValue],*d=[fields[1] stringValue],*m=[fields[2] stringValue];if([b rangeOfString:@"^[A-Za-z0-9_.-]{1,80}$" options:NSRegularExpressionSearch].location==NSNotFound||[b isEqualToString:@"."]||[b isEqualToString:@".."]||(d.length&&([d rangeOfString:@"^[1-9][0-9]{0,9}$" options:NSRegularExpressionSearch].location==NSNotFound||d.longLongValue>4294967295LL))||(m.length&&(!d.length||[m rangeOfString:@"^[1-9][0-9]{0,19}$" options:NSRegularExpressionSearch].location==NSNotFound))){self.statusLabel.stringValue=@"Некорректные параметры ветки, DepotID или ManifestID.";return;}self.automaticVersion=NO;self.branch.stringValue=b;self.depot.stringValue=d;self.manifest.stringValue=m;}
    else if(r==NSAlertSecondButtonReturn){self.automaticVersion=YES;self.branch.stringValue=@"public";self.depot.stringValue=@"";self.manifest.stringValue=@"";}else return;
    [self rememberVersion];[self populateVersions];[self showCompatibility];[self schedulePreview];
}
- (void)repair:(id)s{if(self.task.isRunning)return;if([self hasTrackedGames]){self.statusLabel.stringValue=@"Закрой игру перед восстановлением.";return;}NSDictionary *r=[self selectedInstall];NSString *folder=r[@"folder"];if(![r[@"kind"] isEqualToString:@"managed"]){self.statusLabel.stringValue=@"Выбери копию SteamLegacy. Оригинальный Steam не изменяем.";return;}[self start:@[[r[@"state"] isEqualToString:@"Проверена"]?@"repair":@"resume",folder]];}
- (void)cancel:(id)s {[self cancelPreviewTimer];BOOL deferred=self.deferredPlayArgs!=nil||self.autoResumeFolder!=nil;self.deferredPlayArgs=nil;self.autoResumeFolder=nil;self.autoResumeAccount=nil;self.resumeQueue=NO;if(deferred&&!self.task&&!self.pendingPrepared){self.statusLabel.stringValue=@"Автоматическое возобновление отменено; файлы загрузки сохранены.";[self updateAction];[self updatePollTimer];return;}if(self.pendingPrepared){self.pendingPrepared=nil;[self setBusy:NO];self.statusLabel.stringValue=@"Запуск игры отменён; Steam остаётся в фоне.";[self runtimeLog:@"Pending game cancelled"];return;}if(self.task.isRunning){self.pausing=YES;self.queueActive=NO;NSDictionary *st=[self workerState];self.pausedFolder=st[@"folder"]?:self.lastFolder;[self.task terminate];self.qr.image=nil;self.qr.hidden=YES;}}
- (void)importGame:(id)s {if(self.task.isRunning)return;NSOpenPanel *p=[NSOpenPanel openPanel];p.canChooseDirectories=YES;p.canChooseFiles=NO;p.message=@"Выбери папку уже установленной игры. Импортируется ссылка, файлы не копируются.";if([p runModal]!=NSModalResponseOK)return;[self start:@[@"import",self.appID.stringValue,p.URL.path]];}
- (void)openLog:(id)s{[[NSWorkspace sharedWorkspace] openFile:[self path:@"Logs"]];}

- (void)logout:(id)s {if(!self.task.isRunning)[self start:@[@"logout"]];}
- (void)keychainEnable:(id)s {if(self.task.isRunning)return;NSAlert *a=[NSAlert new];a.messageText=@"Перенести сессию в Keychain?";a.informativeText=@"Токен будет храниться в связке ключей macOS. Система может запросить доступ. Старые версии клиента после отката потребуют повторного QR-входа.";[a addButtonWithTitle:@"Перенести"];[a addButtonWithTitle:@"Отмена"];if([a runModal]==NSAlertFirstButtonReturn)[self start:@[@"keychain_enable"]];}
- (void)openGames:(id)s { NSString *p=[self selectedInstall][@"folder"]?:self.lastFolder?:[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/Steam/steamapps/common"]; [[NSFileManager defaultManager] createDirectoryAtPath:p withIntermediateDirectories:YES attributes:nil error:nil]; [[NSWorkspace sharedWorkspace] openFile:p]; }
- (NSDictionary *)readAbsoluteJob:(NSString *)folder {NSData *data=[NSData dataWithContentsOfFile:[folder stringByAppendingPathComponent:@".steamlegacy-job.json"]];id obj=data?[NSJSONSerialization JSONObjectWithData:data options:0 error:nil]:nil;return [obj isKindOfClass:[NSDictionary class]]?obj:nil;}
- (BOOL)nativeBridgeActive {
    NSString *p=[self path:@"native-bridge.json"];
    return [[NSFileManager defaultManager] fileExistsAtPath:p]||[[NSFileManager defaultManager] destinationOfSymbolicLinkAtPath:p error:NULL]!=nil;
}
- (BOOL)nativeBridgeHasApp:(NSString *)app {
    NSDictionary *d=[self read:@"native-bridge.json"];
    if(!app.length)return NO;
    NSDictionary *record=nil;
    if([d[@"schema"] integerValue]==1&&[d[@"app"] isEqual:app])record=d;
    if([d[@"schema"] integerValue]==2&&[d[@"games"] isKindOfClass:[NSDictionary class]])record=d[@"games"][app];
    if([record[@"folder"] isKindOfClass:[NSString class]]&&[[NSFileManager defaultManager] fileExistsAtPath:record[@"folder"]])return YES;
    // The local scan is only a hint. Python checks the ACF and owner anew.
    for(NSDictionary *row in self.installs)
        if([row[@"kind"] isEqual:@"steam"]&&[row[@"appid"] isEqual:app])return YES;
    return NO;
}
- (void)nativeBridgeStage:(id)sender {
    if(self.task||self.pendingPrepared||[self hasTrackedGames]||[self workerLocked]||self.autoResumeFolder||self.deferredPlayArgs||self.queueActive){self.statusLabel.stringValue=@"Native Bridge: дождись завершения текущей операции.";return;}
    [self cancelPreviewTimer];
    if([self nativeBridgeHasApp:self.appID.stringValue]){[self nativePreflight:self.appID.stringValue registrationOnly:YES];return;}
    NSDictionary *r=[self selectedInstall];NSString *folder=r[@"folder"];
    if(![r[@"kind"] isEqualToString:@"managed"]||![r[@"state"] isEqualToString:@"Проверена"]){self.statusLabel.stringValue=@"Native Bridge: выбери проверенную копию SteamLegacy.";return;}
    NSAlert *a=[NSAlert new];a.messageText=@"Подготовить игру для Steam?";
    a.informativeText=@"Для полной версии на доступной официальной ветке. Для старой ветки потребуется выбрать её в свойствах Steam до установки. Проверенная игра будет перенесена в основную библиотеку Steam на том же диске. Вторая копия не создаётся. Steam сам проверит файлы и зарегистрирует игру; может потребоваться подтверждение установки. Синхронизация через SteamLegacy после регистрации.";
    [a addButtonWithTitle:@"Подготовить"];[a addButtonWithTitle:@"Отмена"];
    if([a runModal]==NSAlertFirstButtonReturn)[self start:@[@"native_stage",self.appID.stringValue,folder]];
}
- (void)nativePreflight:(NSString *)app registrationOnly:(BOOL)only {
    if(!only&&self.task&&[self isTransfer]){[self parallelPlay:app];return;}
    if(!app.length||self.task||self.pendingPrepared||([self hasTrackedGames]&&(!only||[self isGameRunning:app]||![self runningOfficialSteam]))||[self workerLocked]||self.profileRestartPending)return;
    [self cancelPreviewTimer];
    NSURL *url=[self officialSteamURL];
    if(!url||![self referenceLaunchAllowed:url]){self.statusLabel.stringValue=@"Не найден проверенный Steam.";return;}
    [self.registeredApps removeObject:app];
    NSString *intent=only?@"register":@"preflight";
    [self start:@[@"native_launch",app,url.path,intent]];
}
- (void)nativeBridgeLaunch:(id)sender {
    if([self.removalRequest[@"app"] isEqual:self.appID.stringValue]){self.statusLabel.stringValue=@"Дождись удаления игры.";return;}
    if([self isGameRunning:self.appID.stringValue]){self.statusLabel.stringValue=@"Игра уже запущена.";return;}
    if([self nativeBridgeHasApp:self.appID.stringValue])[self nativePreflight:self.appID.stringValue registrationOnly:NO];
    else [self nativeBridgeStage:sender];
}
- (BOOL)registrationReady:(NSString *)app {
    NSString *script=[[NSBundle mainBundle] pathForResource:@"native_bridge" ofType:@"pyc"];
    if(!app.length||!script)return NO;
    NSTask *task=[NSTask new];task.launchPath=self.python;task.arguments=@[script,@"--ready",app];
    NSPipe *out=[NSPipe pipe];task.standardOutput=out;task.standardError=[NSFileHandle fileHandleWithNullDevice];task.standardInput=[NSFileHandle fileHandleWithNullDevice];
    @try{[task launch];NSData *d=[[out fileHandleForReading] readDataToEndOfFile];[task waitUntilExit];NSString *result=[[[NSString alloc] initWithData:d encoding:NSUTF8StringEncoding] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];return task.terminationStatus==0&&[result isEqualToString:@"READY"];}@catch(NSException *e){return NO;}
}
- (void)watchRegistration:(NSString *)app {
    if(!app.length)return;
    [self.registrationTimer invalidate];self.registrationApp=app;
    self.registrationDeadline=[NSProcessInfo processInfo].systemUptime+600;
    self.registrationTimer=[NSTimer scheduledTimerWithTimeInterval:5 target:self selector:@selector(pollRegistration:) userInfo:nil repeats:YES];
}
- (void)pollRegistration:(NSTimer *)timer {
    if([NSProcessInfo processInfo].systemUptime>=self.registrationDeadline){
        [self.registrationTimer invalidate];self.registrationTimer=nil;self.registrationApp=nil;self.queueActive=NO;return;
    }
    if(self.task||[self hasTrackedGames]||self.profileRestartPending)return;
    NSString *app=self.registrationApp;
    if(![self registrationReady:app])return;
    [self.registeredApps addObject:app];[self.registrationTimer invalidate];self.registrationTimer=nil;self.registrationApp=nil;[self updateAction];
    if([app isEqualToString:self.appID.stringValue])self.statusLabel.stringValue=@"Игра зарегистрирована. Можно играть.";
    [self runtimeLog:@"Steam registration verified; no game launched"];if(self.queueActive)[self nextQueue];
}
- (void)nativeDispatch:(NSDictionary *)st {
    NSString *app=st[@"native_app"],*uri=st[@"native_uri"],*path=st[@"native_steam"];
    if(![app isKindOfClass:[NSString class]]||![uri isKindOfClass:[NSString class]]||![path isKindOfClass:[NSString class]]||[app rangeOfString:@"^[1-9][0-9]{0,9}$" options:NSRegularExpressionSearch].location==NSNotFound||app.longLongValue>4294967295LL){self.statusLabel.stringValue=@"Native Bridge: неверный результат проверки.";return;}
    BOOL install=[uri isEqualToString:[@"steam://install/" stringByAppendingString:app]];
    if(install)self.startupHideDeadline=0;
    if(!install&&![uri isEqualToString:[@"steam://run/" stringByAppendingString:app]]){self.statusLabel.stringValue=@"Native Bridge: недопустимый URI.";return;}
    NSURL *steam=[self officialSteamURL],*request=[NSURL URLWithString:uri];
    NSURL *handler=[[NSWorkspace sharedWorkspace] URLForApplicationToOpenURL:request];
    NSString *innerPath=[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/Steam/Steam.AppBundle/Steam"];
    NSString *resolvedHandler=handler.URLByResolvingSymlinksInPath.path;
    // The verified outer bootstrapper or its hash-checked inner client may own steam://.
    BOOL trustedHandler=resolvedHandler&&([steam.URLByResolvingSymlinksInPath.path isEqualToString:resolvedHandler]||[[NSURL fileURLWithPath:innerPath].URLByResolvingSymlinksInPath.path isEqualToString:resolvedHandler]);
    if(!steam||!trustedHandler||![steam.path isEqualToString:path]||![self referenceLaunchAllowed:steam]){self.statusLabel.stringValue=@"Native Bridge: обработчик steam:// не совпадает с проверенным Steam. Открой оригинальный клиент и повтори.";[self runtimeLog:@"Native URI handler check refused"];return;}
    if(!install&&(![st[@"native_intent"] isEqualToString:@"preflight"]||![self.appID.stringValue isEqual:app])){
        self.statusLabel.stringValue=@"Выбранная игра изменилась или наблюдение недоступно. Запуск отменён.";return;
    }
    BOOL parallel=self.task&&[self isTransfer];
    if(parallel&&(install||![self runningOfficialSteam]||[app isEqual:self.activeApp])){self.statusLabel.stringValue=@"Параллельный запуск отменён; загрузка продолжается.";return;}
    BOOL watching=!install&&[self armCloudWatch:st];
    if(parallel&&!watching){self.statusLabel.stringValue=@"Не удалось наблюдать игру; загрузка продолжается.";return;}
    BOOL ok=NO;
    if(install)ok=[[NSWorkspace sharedWorkspace] openURL:request];
    else{
        NSRunningApplication *sent=[[NSWorkspace sharedWorkspace] openURLs:@[request] withApplicationAtURL:handler options:NSWorkspaceLaunchWithoutActivation | (self.startupAccountMatched?NSWorkspaceLaunchAndHide:0) configuration:@{} error:nil];
        ok=sent!=nil;
        if(ok){self.startupHideDeadline=0;[self updatePollTimer];}
    }
    if(ok&&install)[self watchRegistration:app];
    if(!ok&&install)self.queueActive=NO;
    if(!ok&&watching){NSTask *task=self.cloudWatchTask;self.cloudWatchTask=nil;self.cloudWatchContext=nil;if(task.isRunning)[task terminate];[self updateAction];[self updatePollTimer];}
    [self runtimeLog:[NSString stringWithFormat:@"Native URI %@ app %@: %@",install?@"install":@"run",app,ok?@"accepted":@"refused"]];
    self.statusLabel.stringValue=ok?(install?@"Steam: подтверди установку. Ожидаем регистрацию игры.":(watching?@"Игра запускается. После выхода можно нажать Cloud.":@"Игра запускается. Наблюдение недоступно; отправка Cloud может быть недоступна.")):@"Steam не принял команду запуска. Проверь клиент.";
}
- (BOOL)armCloudWatch:(NSDictionary *)st {
    NSString *cursor=st[@"cloud_cursor"],*app=st[@"native_app"],*script=[[NSBundle mainBundle] pathForResource:@"cloud_session" ofType:@"pyc"];
    if(self.cloudWatchTask||![cursor isKindOfClass:[NSString class]]||!cursor.length||!script)return NO;
    NSTask *task=[NSTask new];task.launchPath=self.python;task.arguments=@[script,app,cursor,[@(getpid()) stringValue]];
    task.standardInput=[NSFileHandle fileHandleWithNullDevice];task.standardOutput=[NSFileHandle fileHandleWithNullDevice];task.standardError=[NSFileHandle fileHandleWithNullDevice];
    @try{[task launch];} @catch(NSException *e){return NO;}
    self.cloudWatchContext=@{@"app":app};self.cloudWatchTask=task;
    [self updatePollTimer];[self updateAction];return YES;
}
- (void)pollUnifiedSession {
    if(!self.cloudWatchTask||self.cloudWatchTask.isRunning)return;
    NSTask *task=self.cloudWatchTask;self.cloudWatchTask=nil;self.cloudWatchContext=nil;
    BOOL ended=task.terminationReason==NSTaskTerminationReasonExit&&(task.terminationStatus==0||task.terminationStatus==3);
    self.statusLabel.stringValue=ended?@"Игра завершилась. Нажми Cloud для синхронизации.":@"Состояние игры не подтверждено. Перед Cloud убедись, что игра закрыта.";
    [self runtimeLog:ended?@"Manual Play: game processes ended; no automatic sync":@"Manual Play: process observation inconclusive; no automatic sync"];
    [self updateAction];[self updatePollTimer];
}
- (void)cloudPrepareLaunch:(NSArray *)args {
    if(args.count>1&&[args[1] isEqualToString:self.appID.stringValue])[self nativeBridgeLaunch:nil];
    else self.statusLabel.stringValue=@"Выбери игру и повтори запуск через Steam.";
}
- (BOOL)pauseForGameOrCloud {
    if(!self.task.isRunning||![self isTransfer]||self.pausing||self.autoResumeFolder)return NO;
    NSDictionary *st=[self workerState];NSString *folder=st[@"folder"]?:self.lastFolder;
    if(!folder.length||![[folder stringByDeletingLastPathComponent] isEqualToString:[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/Steam/steamapps/common"]])return NO;
    NSString *jobPath=[folder stringByAppendingPathComponent:@".steamlegacy-job.json"];
    NSData *data=[NSData dataWithContentsOfFile:jobPath];NSDictionary *job=data?[NSJSONSerialization JSONObjectWithData:data options:0 error:nil]:nil;
    if(![job isKindOfClass:[NSDictionary class]]||![job[@"pairs"] isKindOfClass:[NSArray class]]||![job[@"pairs"] count]||![[job[@"app"] description] isEqualToString:self.activeApp]||![job[@"steamid"] isEqualToString:[self accountKey]])return NO;
    self.autoResumeFolder=folder;self.autoResumeAccount=[self accountKey];self.resumeQueue=self.queueActive;
    [self cancelPreviewTimer];self.pausing=YES;self.queueActive=NO;self.pausedFolder=folder;
    [self.task terminate];self.qr.image=nil;self.qr.hidden=YES;return YES;
}
- (void)play:(id)s {
    [self nativeBridgeLaunch:s];
}
- (void)manualPlay:(id)s {
    [self nativeBridgeLaunch:s];
}
// Only the installed, original Steam bundle. Never inject, kill or patch Steam.
- (NSRunningApplication *)runningOfficialSteam {
    for(NSRunningApplication *a in [NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.valvesoftware.steam"])
        if(!a.terminated)return a;
    return nil;
}
- (NSURL *)officialSteamURL {
    // Only standard install locations; staged Steam.app must never be selected.
    NSMutableArray *candidates=[NSMutableArray array];
    [candidates addObject:[NSURL fileURLWithPath:@"/Applications/Steam.app"]];
    [candidates addObject:[NSURL fileURLWithPath:[NSHomeDirectory() stringByAppendingPathComponent:@"Applications/Steam.app"]]];
    for(NSURL *u in candidates){NSBundle *b=[NSBundle bundleWithURL:u];if([b.bundleIdentifier isEqualToString:@"com.valvesoftware.steam"]&&b.executablePath.length&&[[NSFileManager defaultManager] isExecutableFileAtPath:b.executablePath])return u;}
    return nil;
}
// Local, read-only preflight. Output contains no account data. No permanent worker or timer.
- (NSString *)onboardingOutput:(NSArray *)args exitCode:(int *)code {
    *code=-1;
    NSString *script=[[NSBundle mainBundle] pathForResource:@"onboarding" ofType:@"pyc"];
    if(!script)return @"PREFLIGHT_UNAVAILABLE: onboarding.pyc";
    if(!self.python.length||![[NSFileManager defaultManager] isExecutableFileAtPath:self.python])return @"PREFLIGHT_UNAVAILABLE: SteamLegacy Python 3.11";
    NSTask *task=[NSTask new]; task.launchPath=self.python;
    task.arguments=[@[@"-E",@"-s",@"-B",script] arrayByAddingObjectsFromArray:args];
    NSPipe *pipe=[NSPipe pipe]; task.standardOutput=pipe;
    task.standardError=pipe;task.standardInput=[NSFileHandle fileHandleWithNullDevice];
    @try {
        [task launch];
        NSData *data=[[pipe fileHandleForReading] readDataToEndOfFile];
        [task waitUntilExit]; *code=task.terminationStatus;
        NSString *result=[[[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        return result.length?result:@"EMPTY_PREFLIGHT_OUTPUT";
    } @catch(NSException *e) {return @"PREFLIGHT_FAILED";}
}
- (BOOL)referenceLaunchAllowed:(NSURL *)url {
    if(!url.path.length)return NO;
    int code=-1; NSString *result=[self onboardingOutput:@[@"--launch-check",url.path] exitCode:&code];
    BOOL allowed=code==0&&[result isEqualToString:@"ALLOW_REFERENCE_LAUNCH"];
    [self runtimeLog:allowed?@"Reference prelaunch check PASS (configuration present; efficacy not verified)":@"Reference prelaunch check refused Steam launch"];
    return allowed;
}
- (void)showOnboarding:(id)sender {
    int code=-1; NSString *report=[self onboardingOutput:@[] exitCode:&code];
    NSAlert *a=[NSAlert new];a.messageText=code==0?@"Steam: проверка совместимости":@"Steam: проверка не завершена";
    a.informativeText=@"Отчёт только читает файлы. Управляемый профиль применяется при следующем холодном запуске Steam. Наличие steam.cfg не доказывает блокировку обновления.";
    NSScrollView *scroll=[[NSScrollView alloc] initWithFrame:NSMakeRect(0,0,490,250)];scroll.hasVerticalScroller=YES;scroll.borderType=NSBezelBorder;
    NSTextView *v=[[NSTextView alloc] initWithFrame:scroll.contentView.bounds];v.editable=NO;v.selectable=YES;v.verticallyResizable=YES;v.horizontallyResizable=NO;v.autoresizingMask=NSViewWidthSizable;v.textContainer.widthTracksTextView=YES;v.string=report?:@"Нет отчёта";scroll.documentView=v;
    a.accessoryView=scroll;[a addButtonWithTitle:@"Закрыть"];[a runModal];
}
- (void)showSetupWizard:(id)sender {
    // No installation, configuration writes or automatic authorization from this preview.
    if(self.task||self.pendingPrepared||[self workerLocked]){self.statusLabel.stringValue=@"Дождись завершения текущей операции перед настройкой.";return;}
    int code=-1; NSString *raw=[self onboardingOutput:@[@"--setup-state"] exitCode:&code];
    id parsed=code==0?[NSJSONSerialization JSONObjectWithData:[raw dataUsingEncoding:NSUTF8StringEncoding] options:0 error:NULL]:nil;
    NSDictionary *state=[parsed isKindOfClass:[NSDictionary class]]?parsed:nil;
    NSString *route=[state[@"route"] isKindOfClass:[NSString class]]?state[@"route"]:@"PREFLIGHT_FAILED";
    BOOL ready=[route isEqualToString:@"EXISTING_REFERENCE_BUILD"]&&[state[@"ready"] isEqual:@YES]&&[state[@"protection"] isEqual:@"PRESENT_EXPECTED_VALUES"]&&[self officialSteamURL]!=nil;
    NSAlert *a=[NSAlert new];a.messageText=@"Настройка SteamLegacy";
    NSString *intro=@"Для библиотеки и загрузки доступных тебе игр используется QR-вход SteamLegacy. Для запуска игр с Steamworks нужен оригинальный Steam. В обоих клиентах используй один аккаунт. Если уже вошёл, повторная авторизация не нужна.";
    NSString *detail=nil;
    if(ready){
        BOOL matched=[state[@"global_profile"] isEqual:@"MATCH"]&&[state[@"user_profile"] isEqual:@"MATCH"];
        detail=[NSString stringWithFormat:@"Сборка 1726604483 найдена. Настройки запрета обновления присутствуют (эффективность при чистой установке не проверена). Профиль: %@. Статус входа автоматически не определён.",matched?@"совпадает":@"требуется проверка"];
    }else if([route isEqualToString:@"CLEAN_CANDIDATE"]){
        detail=@"Steam не обнаружен в стандартных путях. Для Mojave требуется совместимая сборка 1726604483. Повторно открой установщик: он перенесёт эталонный runtime из старой системы или SteamRuntime.";
    }else{
        detail=@"Совместимость или защита обновления не подтверждена. Мастер не будет устанавливать, заменять или запускать Steam. Открой отчёт для ручной проверки.";
    }
    a.informativeText=[NSString stringWithFormat:@"%@\n\n%@",intro,detail];
    [a addButtonWithTitle:@"Закрыть"];
    [a addButtonWithTitle:@"Отчёт"];
    if(ready){[a addButtonWithTitle:@"QR-вход"];[a addButtonWithTitle:@"Открыть Steam"];}
    NSModalResponse response=[a runModal];
    if(response==NSAlertSecondButtonReturn){[self showOnboarding:sender];return;}
    if(ready&&response==NSAlertThirdButtonReturn){[self login:sender];return;}
    if(ready&&response==NSAlertThirdButtonReturn+1){[self showOfficialSteam:sender];return;}
}
- (void)showResources:(id)sender {
    if(!self.resourcePanel)self.resourcePanel=[SLResourcePanel new];
    self.resourcePanel.workPollInterval=self.timer.isValid?self.timer.timeInterval:0;
    [self.resourcePanel show];
}
- (void)runtimeLog:(NSString *)message {
    NSString *line=[NSString stringWithFormat:@"%@ %@\n",[NSDate date],message];
    NSString *path=[self path:@"runtime.log"];NSFileManager *fm=[NSFileManager defaultManager];
    if([[[fm attributesOfItemAtPath:path error:nil] objectForKey:NSFileSize] unsignedLongLongValue]>262144)[fm removeItemAtPath:path error:nil];
    if(![fm fileExistsAtPath:path])[fm createFileAtPath:path contents:nil attributes:@{NSFilePosixPermissions:@0600}];
    NSFileHandle *h=[NSFileHandle fileHandleForWritingAtPath:path];
    @try{[h seekToEndOfFile];[h writeData:[line dataUsingEncoding:NSUTF8StringEncoding]];[h closeFile];}@catch(NSException *e){NSLog(@"SteamLegacy runtime log unavailable");}
}
- (NSString *)profileOutput:(BOOL)check {
    NSString *script=[[NSBundle mainBundle] pathForResource:@"managed_runtime" ofType:@"pyc"];
    if(!script||![[NSFileManager defaultManager] isExecutableFileAtPath:self.python])return @"UNAVAILABLE";
    NSTask *task=[NSTask new];task.launchPath=self.python;task.arguments=check?@[script,@"--check"]:@[script];
    NSPipe *out=[NSPipe pipe];task.standardOutput=out;task.standardError=[NSFileHandle fileHandleWithNullDevice];task.standardInput=[NSFileHandle fileHandleWithNullDevice];
    @try{[task launch];NSData *d=[[out fileHandleForReading] readDataToEndOfFile];[task waitUntilExit];return [[[NSString alloc] initWithData:d encoding:NSUTF8StringEncoding] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]]?:@"UNKNOWN";}@catch(NSException *e){return @"UNAVAILABLE";}
}
- (void)watchFirstProfile {
    if(self.profileTimer||self.profilePrompted||[self nativeBridgeActive])return;
    self.profileDeadline=[NSProcessInfo processInfo].systemUptime+300;
    self.profileTimer=[NSTimer scheduledTimerWithTimeInterval:5 target:self selector:@selector(checkFirstProfile:) userInfo:nil repeats:YES];
}
- (void)setupProfile:(id)sender {
    if(self.task||[self hasTrackedGames]||self.pendingPrepared)return;
    self.profilePrompted=NO;[self.profileTimer invalidate];self.profileTimer=nil;
    self.profileDeadline=[NSProcessInfo processInfo].systemUptime+300;
    [self checkFirstProfile:nil];
    if(!self.profileTimer&&!self.profilePrompted)[self watchFirstProfile];
}
- (void)checkFirstProfile:(NSTimer *)timer {
    double now=[NSProcessInfo processInfo].systemUptime;
    if(now>=self.profileDeadline){BOOL pending=self.profileRestartPending;[self.profileTimer invalidate];self.profileTimer=nil;self.profileRestartPending=NO;[self updateAction];if(pending)self.statusLabel.stringValue=@"Настройка Steam отложена. Повтори через меню «Настроить Steam…».";return;}
    if(self.task||[self hasTrackedGames]||self.pendingPrepared)return;
    if(self.profileRestartPending){
        if([self runningOfficialSteam])return;
        NSString *result=[self profileOutput:NO];
        if([result isEqualToString:@"DEFERRED_RUNNING"])return; // helper still exiting
        self.profileRestartPending=NO;[self.profileTimer invalidate];self.profileTimer=nil;[self updateAction];
        [self runtimeLog:[@"First-run profile: " stringByAppendingString:result]];
        if([@[@"APPLIED",@"MATCH"] containsObject:result]){[self startSteamIfNeeded];self.statusLabel.stringValue=@"Профиль Steam применён. Проверь Cloud перед первым игровым сеансом.";}
        else self.statusLabel.stringValue=@"Профиль Steam не применён. Используй «Настроить Steam…».";
        return;
    }
    NSString *result=[self profileOutput:YES];
    if([result isEqualToString:@"MATCH"]){self.startupAccountMatched=YES;self.profilePrompted=YES;[self.profileTimer invalidate];self.profileTimer=nil;if(![self runningOfficialSteam])[self startSteamIfNeeded];return;}
    if(![result isEqualToString:@"NEEDS_PROFILE"])return;
    self.startupAccountMatched=YES;self.startupHideDeadline=0;self.profilePrompted=YES;[self.profileTimer invalidate];self.profileTimer=nil;
    NSAlert *a=[NSAlert new];a.messageText=@"Первичная настройка Steam";a.informativeText=@"Вход завершён? Закрой все игры и один раз заверши Steam (Cmd+Q). SteamLegacy применит профиль, отключит штатный Cloud и снова запустит Steam. В игровом цикле закрывать Steam не потребуется.";
    [a addButtonWithTitle:@"Настроить"];[a addButtonWithTitle:@"Позже"];
    if([a runModal]!=NSAlertFirstButtonReturn)return;
    self.profileRestartPending=YES;self.profileDeadline=now+300;self.profileTimer=[NSTimer scheduledTimerWithTimeInterval:3 target:self selector:@selector(checkFirstProfile:) userInfo:nil repeats:YES];[self updateAction];
    self.statusLabel.stringValue=@"Ожидаем штатного выхода из Steam для однократной настройки.";
}
- (BOOL)startSteamIfNeeded {
    if([self runningOfficialSteam]){self.runtimeFailed=NO;[self runtimeLog:@"Reusing running Steam"];return YES;}
    SLRuntimeGate gate=self.runtimeGate;double now=[NSProcessInfo processInfo].systemUptime;
    if(self.runtimeLauncher.isRunning||SLRuntimeInFlight(gate,now))return YES;
    NSURL *url=[self officialSteamURL];if(!url){self.runtimeFailed=YES;[self runtimeLog:@"Steam installation not found"];return NO;}
    if(![self referenceLaunchAllowed:url]){self.runtimeFailed=YES;return NO;}
    // Steam settings change only in the explicitly confirmed profile setup flow.
    if([self runningOfficialSteam])return YES;
    BOOL disableGPU=[[NSUserDefaults standardUserDefaults] boolForKey:@"SL44DisableCEFGPU"];
    NSMutableArray *args=[@[@"-g",@"-j",@"-a",url.path,@"--args",@"-silent"] mutableCopy];if(disableGPU)[args addObject:@"-cef-disable-gpu"];
    NSTask *task=[NSTask new];task.launchPath=@"/usr/bin/open";task.arguments=args;task.standardOutput=[NSFileHandle fileHandleWithNullDevice];task.standardError=[NSFileHandle fileHandleWithNullDevice];
    self.runtimeFailed=NO;self.runtimeGate=SLRuntimeBegin(now);self.startupHideDeadline=now+120;
    @try{[task launch];self.runtimeLauncher=task;[self updatePollTimer];[self runtimeLog:[NSString stringWithFormat:@"Hidden Steam launch requested (CEF GPU %@)",disableGPU?@"off":@"default"]];return YES;}
    @catch(NSException *e){self.runtimeGate=(SLRuntimeGate){0};self.runtimeFailed=YES;[self runtimeLog:@"Could not execute /usr/bin/open"];return NO;}
}
- (BOOL)steamRuntimeReady {
    NSRunningApplication *a=[self runningOfficialSteam];SLRuntimeGate gate=self.runtimeGate;
    BOOL ready=SLRuntimeObserve(&gate,a?(int)a.processIdentifier:0,a&&[a isFinishedLaunching],[NSProcessInfo processInfo].systemUptime);
    self.runtimeGate=gate;return ready;
}
- (void)launchPrepared:(NSDictionary *)st {
    if(self.pendingPrepared)return;
    if(![self startSteamIfNeeded]){self.statusLabel.stringValue=@"Запуск Steam не разрешён или не удался. Проверь совместимость и профиль в меню.";return;}
    if([self steamRuntimeReady]){[self launchGameNow:st];return;}
    [self cancelPreviewTimer];self.pendingPrepared=[st copy];self.pendingDeadline=[NSProcessInfo processInfo].systemUptime+90;[self updatePollTimer];[self setBusy:YES];self.statusLabel.stringValue=@"Ожидаем Steam… При необходимости открой его через меню «SteamLegacy».";
    [self runtimeLog:@"Game queued while Steam starts"];
}
- (void)pollSteamRuntime {
    double now=[NSProcessInfo processInfo].systemUptime;
    if(self.runtimeLauncher&&!self.runtimeLauncher.isRunning){int code=self.runtimeLauncher.terminationStatus;self.runtimeLauncher=nil;[self runtimeLog:[NSString stringWithFormat:@"open exit code %d",code]];if(code!=0&&![self runningOfficialSteam]){self.runtimeFailed=YES;self.runtimeGate=(SLRuntimeGate){0};}}
    // Only during a bounded cold-start window, and only after the account check.
    // Never close Steam or keep a permanent polling timer just to hide its UI.
    if(self.startupHideDeadline>0){
        if(now>=self.startupHideDeadline)self.startupHideDeadline=0;
        else if(self.startupAccountMatched&&!self.runtimeGate.active&&!self.pendingPrepared){
            NSString *outer=[self officialSteamURL].URLByResolvingSymlinksInPath.path;
            NSString *inner=[NSURL fileURLWithPath:[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/Steam/Steam.AppBundle/Steam"]].URLByResolvingSymlinksInPath.path;
            for(NSRunningApplication *a in [NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.valvesoftware.steam"]){
            NSString *actual=a.bundleURL.URLByResolvingSymlinksInPath.path;
            if(!a.terminated&&actual&&([actual isEqualToString:outer]||[actual isEqualToString:inner])&&a.finishedLaunching&&!a.hidden){
                BOOL hidden=[a hide];
                [self runtimeLog:hidden?@"Steam startup window hidden":@"Steam startup window hide refused"];
                self.startupHideDeadline=0;break;
            }}
        }
    }
    if(!self.runtimeGate.active&&!self.pendingPrepared)return;
    SLRuntimeGate gate=self.runtimeGate;BOOL ready=[self steamRuntimeReady];
    if(ready&&gate.active){[self runtimeLog:@"Steam process ready by startup heuristic (authentication not verified)"];self.runtimeFailed=NO;}
    if(!ready&&SLRuntimeExpired(self.runtimeGate,now)){self.runtimeFailed=YES;self.runtimeGate=(SLRuntimeGate){0};[self runtimeLog:@"Steam startup timeout"];}
    if(!self.pendingPrepared)return;
    if(ready){NSDictionary *st=self.pendingPrepared;self.pendingPrepared=nil;[self setBusy:NO];[self launchGameNow:st];}
    else if(self.runtimeFailed||now>=self.pendingDeadline){self.pendingPrepared=nil;[self setBusy:NO];self.statusLabel.stringValue=@"Steam не готов. Открой оригинальный клиент, проверь вход и повтори запуск игры.";[self runtimeLog:@"Pending game not launched: Steam not ready"];}
}
- (void)showOfficialSteam:(id)sender {
    // Explicit user action only. Activation alone does not reopen a closed Steam window.
    self.startupHideDeadline=0;
    if(self.foregroundLauncher)return;
    NSURL *u=[self officialSteamURL];
    // Check even when Steam is running: it might exit before open handles the request.
    if(!(u&&[self referenceLaunchAllowed:u])){self.statusLabel.stringValue=@"Запуск Steam не разрешён. Проверь совместимость и профиль в меню.";return;}
    NSTask *task=[NSTask new];task.launchPath=@"/usr/bin/open";
    task.arguments=@[@"-a",u.path];
    if(self.startupAccountMatched)task.arguments=@[@"-a",u.path,@"steam://nav/library"];
    task.standardOutput=[NSFileHandle fileHandleWithNullDevice];
    task.standardError=[NSFileHandle fileHandleWithNullDevice];
    __weak Controller *weakSelf=self;
    task.terminationHandler=^(NSTask *finished){
        int code=finished.terminationStatus;
        dispatch_async(dispatch_get_main_queue(),^{
            Controller *c=weakSelf;if(!c)return;
            if(c.foregroundLauncher!=finished)return;
            c.foregroundLauncher=nil;
            [c runtimeLog:[NSString stringWithFormat:@"Explicit Steam open exit code %d (window visibility not verified)",code]];
            if(code!=0)c.statusLabel.stringValue=@"Не удалось открыть Steam. Проверь журнал запуска.";
        });
    };
    self.foregroundLauncher=task;
    @try{[task launch];[self runtimeLog:@"Explicit Steam open requested"];}
    @catch(NSException *e){self.foregroundLauncher=nil;self.statusLabel.stringValue=@"Не удалось открыть Steam.";[self runtimeLog:@"Could not execute explicit /usr/bin/open"];}
}
- (void)runtimeStatus:(id)sender {
    NSRunningApplication *running=[self runningOfficialSteam];NSURL *installed=[self officialSteamURL];
    BOOL starting=self.runtimeLauncher.isRunning||SLRuntimeInFlight(self.runtimeGate,[NSProcessInfo processInfo].systemUptime);
    NSString *state=starting?@"Запускается в фоне":(running?([running isFinishedLaunching]?@"Процесс работает":@"Процесс инициализируется"):(installed?@"Установлен, не запущен":@"Совместимый клиент не найден"));
    NSAlert *a=[NSAlert new];a.messageText=@"Состояние Steam";
    a.informativeText=[NSString stringWithFormat:@"%@\nPID: %@\nЗапуск игры: %@\n\nНаличие процесса не подтверждает вход, сеть или готовность Steamworks. Для Steam Guard используй оригинальный клиент. SteamLegacy не перезапускает и не завершает Steam принудительно.",state,running?[@(running.processIdentifier) stringValue]:@"—",self.pendingPrepared?@"ожидание":@"нет ожидания"];
    [a addButtonWithTitle:@"Закрыть"];
    if(!running&&!starting&&installed)[a addButtonWithTitle:@"Запустить в фоне"];
    else [a addButtonWithTitle:@"Открыть Steam"];
    [a addButtonWithTitle:@"Журнал"];
    NSModalResponse r=[a runModal];
    if(r==NSAlertSecondButtonReturn){
        if(!running&&!starting&&installed){BOOL ok=[self startSteamIfNeeded];if(!self.task&&!self.pendingPrepared)self.statusLabel.stringValue=ok?@"Запрос фонового запуска Steam принят. Статус можно проверить в меню.":@"Не удалось запустить Steam. Проверь журнал.";}
        else [self showOfficialSteam:sender];
    }else if(r==NSAlertThirdButtonReturn){NSString *path=[self path:@"runtime.log"];if([[NSFileManager defaultManager] fileExistsAtPath:path])[[NSWorkspace sharedWorkspace] openFile:path];}
}
- (void)runtimeSettings:(id)sender {
    NSUserDefaults *d=[NSUserDefaults standardUserDefaults];NSAlert *a=[NSAlert new];a.messageText=@"Фоновый запуск Steam";
    a.informativeText=[NSString stringWithFormat:@"CEF GPU: %@. Настройка действует только при следующем запуске Steam самим SteamLegacy. Уже запущенный Steam не перезапускается. Для Steam Guard открой оригинальный клиент через меню.",[d boolForKey:@"SL44DisableCEFGPU"]?@"выключен":@"по умолчанию"];
    [a addButtonWithTitle:@"Отключить GPU CEF"];[a addButtonWithTitle:@"Обычный GPU CEF"];[a addButtonWithTitle:@"Отмена"];NSModalResponse r=[a runModal];if(r==NSAlertFirstButtonReturn||r==NSAlertSecondButtonReturn)[d setBool:r==NSAlertFirstButtonReturn forKey:@"SL44DisableCEFGPU"];
}
- (void)smallModeSettings:(id)sender {
    NSAlert *a=[NSAlert new];a.messageText=@"Компактный режим Steam";
    a.informativeText=@"Для экономии памяти один раз выбери «Вид → Компактный режим» в оригинальном Steam. После этого штатно заверши Steam, когда нет игр, загрузок и синхронизации. SteamLegacy при следующем запуске использует сохранённый самим Steam режим и не отправляет команду открытия библиотеки. Если режим сбросится, повтори настройку вручную. Фактический режим SteamLegacy не определяет.";
    [a addButtonWithTitle:@"Закрыть"];[a addButtonWithTitle:@"Открыть Steam для настройки"];
    if([a runModal]==NSAlertSecondButtonReturn)[self showOfficialSteam:sender];
}
- (void)launchGameNow:(NSDictionary *)st {
    if([self isGameRunning:st[@"appid"]]){self.statusLabel.stringValue=@"Эта игра уже запущена из SteamLegacy.";return;}
    if(![self runningOfficialSteam]){self.statusLabel.stringValue=@"Steam завершился. Запусти игру повторно.";return;}
    NSString *f=st[@"binary"];if(!f)return;NSString *dir=[self path:@"Logs"];NSFileManager *fm=[NSFileManager defaultManager];[fm createDirectoryAtPath:dir withIntermediateDirectories:YES attributes:@{NSFilePosixPermissions:@0700} error:nil];
    NSString *log=[dir stringByAppendingPathComponent:[NSString stringWithFormat:@"game-%@.log",[[NSUUID UUID] UUIDString]]];[fm createFileAtPath:log contents:nil attributes:@{NSFilePosixPermissions:@0600}];NSFileHandle *h=[NSFileHandle fileHandleForWritingAtPath:log];if(!h){self.statusLabel.stringValue=@"Не удалось создать журнал.";return;}
    NSTask *g=[NSTask new];g.launchPath=f;g.arguments=[st[@"arguments"] isKindOfClass:[NSArray class]]?st[@"arguments"]:@[];g.currentDirectoryPath=st[@"cwd"];
    g.standardOutput=h;g.standardError=h;g.standardInput=[NSFileHandle fileHandleWithNullDevice];
    NSMutableDictionary *env=[[[NSProcessInfo processInfo] environment] mutableCopy];env[@"SteamAppId"]=st[@"appid"];env[@"SteamGameId"]=st[@"appid"];
    NSDictionary *runtime=[st[@"runtime"] isKindOfClass:[NSDictionary class]]?st[@"runtime"]:@{};
    NSString *libPath=[runtime[@"library_path"] isKindOfClass:[NSString class]]?runtime[@"library_path"]:@"";
    if([runtime[@"state"] isEqualToString:@"prepared"]&&[libPath length]&&![libPath containsString:@":"]&&[libPath isEqualToString:[st[@"folder"] stringByAppendingPathComponent:@"bin"]]&&[f.stringByDeletingLastPathComponent isEqualToString:st[@"folder"]]){
        env[@"DYLD_LIBRARY_PATH"]=libPath;
        [self runtimeLog:[NSString stringWithFormat:@"Runtime: DYLD_LIBRARY_PATH=%@ (%@ verified files)",libPath,runtime[@"verified_files"]]];
    }else if([runtime[@"state"] isEqualToString:@"unresolved"]){[self runtimeLog:[NSString stringWithFormat:@"Runtime: %@",runtime[@"detail"]?:@"unresolved"]];}
    g.environment=env;
    @try{[g launch];[self.runningGames addObject:g];[self updatePollTimer];NSNumber *pid=@(g.processIdentifier);self.gameLogs[pid]=log;self.gameHandles[pid]=h;[self recordGame:g.processIdentifier appid:st[@"appid"]];NSString *key=[self gameKey:st[@"appid"]];self.sessions[pid]=@{@"key":key,@"appid":st[@"appid"],@"start":@([NSProcessInfo processInfo].systemUptime),@"folder":st[@"folder"]?:@"",@"compat_evidence":st[@"compat_evidence"]?:[NSNull null]};NSMutableDictionary *stats=[self.playStats[key] mutableCopy]?:[NSMutableDictionary dictionary];stats[@"last"]=@([[NSDate date] timeIntervalSince1970]);self.playStats[key]=stats;[self saveStats];[self showPlayStats];[self updateAction];self.statusLabel.stringValue=@"Процесс запущен; ожидаем результат. Steam работает; готовность Steamworks определяет игра.";
        [self runtimeLog:[NSString stringWithFormat:@"Game process started: app %@, PID %@, launch %@, entry %@",st[@"appid"],pid,st[@"launch_source"]?:@"legacy",st[@"launch_entry"]?:@"-"]];
    }@catch(NSException *e){[h closeFile];self.statusLabel.stringValue=@"Не удалось запустить исполняемый файл.";}
}
- (void)showQR:(NSString *)url {
    self.qr.hidden=NO;[self updateNavigation];if([url isEqualToString:self.lastQR])return; self.lastQR=url;
    CIFilter *filter=[CIFilter filterWithName:@"CIQRCodeGenerator"]; [filter setValue:[url dataUsingEncoding:NSUTF8StringEncoding] forKey:@"inputMessage"]; [filter setValue:@"M" forKey:@"inputCorrectionLevel"];
    CIImage *image=filter.outputImage; if(!image)return;
    // Four-module quiet zone; integer scaling keeps edges sharp.
    CGRect extent=image.extent; CIImage *white=[[CIImage imageWithColor:[CIColor colorWithRed:1 green:1 blue:1 alpha:1]] imageByCroppingToRect:CGRectInset(extent,-4,-4)];
    image=[image imageByCompositingOverImage:white]; image=[image imageByApplyingTransform:CGAffineTransformMakeScale(5,5)];
    CGImageRef cg=[[CIContext contextWithOptions:nil] createCGImage:image fromRect:image.extent]; if(cg){self.qr.image=[[NSImage alloc] initWithCGImage:cg size:NSMakeSize(200,200)];CGImageRelease(cg);}
}
- (void)updatePollTimer {
    // Keep the existing UI/backend polling cadence while there is work. In idle,
    // neither Steam discovery nor game status requires a recurring wakeup.
    double interval=SLPollInterval(self.task!=nil,self.runtimeLauncher!=nil,(self.runtimeGate.active||self.startupHideDeadline>0),self.pendingPrepared!=nil,[self hasTrackedGames],self.statsPending||self.deferredPlayArgs!=nil||self.autoResumeFolder!=nil);
    self.resourcePanel.workPollInterval=interval;
    if(self.timer.isValid && self.timer.timeInterval==interval)return;
    [self.timer invalidate];self.timer=nil;
    if(interval<=0)return;
    self.timer=[NSTimer scheduledTimerWithTimeInterval:interval target:self selector:@selector(poll:) userInfo:nil repeats:YES];
    self.timer.tolerance=interval*0.1;
}
- (void)poll:(NSTimer *)t {
    if(t!=self.timer)return;
    @try {[self pollWork];}
    @finally {[self updatePollTimer];}
}
- (void)recordCompatibility:(NSDictionary *)session task:(NSTask *)task log:(NSString *)log {
    NSDictionary *identity=session[@"compat_evidence"];
    if(![identity isKindOfClass:[NSDictionary class]]||![identity[@"steamid"] isEqualToString:[self accountKey]])return;
    NSString *slot=identity[@"slot"];
    if(![slot isKindOfClass:[NSString class]]||[slot rangeOfString:@"^[0-9]+-[A-Za-z0-9_.-]+$" options:NSRegularExpressionSearch].location==NSNotFound)return;
    double duration=[NSProcessInfo processInfo].systemUptime-[session[@"start"] doubleValue];
    if(duration<0||duration>604800)return;
    BOOL normal=task.terminationReason==NSTaskTerminationReasonExit;
    NSString *abi=nil;
    if(log.length){
        NSFileHandle *handle=[NSFileHandle fileHandleForReadingAtPath:log];
        if(handle){@try{
            unsigned long long size=[handle seekToEndOfFile];
            [handle seekToFileOffset:size>65536?size-65536:0];
            NSData *data=[handle readDataOfLength:65536];
            NSString *text=[[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
            if(!text)text=[[NSString alloc] initWithData:data encoding:NSISOLatin1StringEncoding];
            if(text.length){
                NSRegularExpression *regex=[NSRegularExpression regularExpressionWithPattern:@"Symbol not found:\\s*(_[^\\s]+)" options:0 error:nil];
                NSTextCheckingResult *match=[regex firstMatchInString:text options:0 range:NSMakeRange(0,text.length)];
                if(match&&[match rangeAtIndex:1].length<512)abi=[@"Symbol not found: " stringByAppendingString:[text substringWithRange:[match rangeAtIndex:1]]];
            }
        }@catch(NSException *e){} @finally{[handle closeFile];}}
    }
    if(!abi&&!(normal&&task.terminationStatus==0&&duration>=30)&&!(duration<15&&task.terminationStatus!=0))return;
    NSString *dir=[self path:@"LaunchObservations"];NSFileManager *fm=[NSFileManager defaultManager];
    if(![fm createDirectoryAtPath:dir withIntermediateDirectories:YES attributes:@{NSFilePosixPermissions:@0700} error:nil])return;
    NSString *resolved=[NSURL fileURLWithPath:dir].URLByResolvingSymlinksInPath.path;
    if(![resolved isEqualToString:dir])return;
    NSMutableDictionary *row=[identity mutableCopy];row[@"duration"]=@(duration);row[@"time"]=@([[NSDate date] timeIntervalSince1970]);row[@"normal_exit"]=@(normal);row[@"exit_code"]=@(task.terminationStatus);
    if(abi)row[@"abi_error"]=abi;
    NSData *data=[NSJSONSerialization dataWithJSONObject:row options:0 error:nil];
    NSString *path=[dir stringByAppendingPathComponent:[slot stringByAppendingString:@".json"]];
    if(data&&[data writeToFile:path options:NSDataWritingAtomic error:nil]){
        [fm setAttributes:@{NSFilePosixPermissions:@0600} ofItemAtPath:path error:nil];
        [self.previewHistory removeAllObjects];[[NSUserDefaults standardUserDefaults] setObject:self.previewHistory forKey:@"SL42Previews"];
        [self runtimeLog:abi?@"Compatibility: recorded dyld ABI failure":@"Compatibility: recorded session outcome (not gameplay proof)"];
    }
}
- (void)pollWork {
    [self pollSteamRuntime];
    [self pollUnifiedSession];
    [self pollRecoveredGames];
    for(NSTask *g in [self.runningGames copy])if(!g.isRunning){NSNumber *pid=@(g.processIdentifier);NSDictionary *finished=self.sessions[pid];[self finishSession:pid];[self.recoveryRecords removeObjectForKey:pid];[self saveGameRecords];if(g.terminationStatus==0)self.statsPending=YES;[self.gameHandles[pid] closeFile];[self.gameHandles removeObjectForKey:pid];NSString *log=self.gameLogs[pid];[self recordCompatibility:finished task:g log:log];[self.gameLogs removeObjectForKey:pid];[self.runningGames removeObject:g];[self updateAction];if(!self.task.isRunning&&!self.pendingPrepared)self.statusLabel.stringValue=[self launchResult:g.terminationStatus log:log];}
    if(self.pendingPrepared)return;
    if(!self.task&&self.deferredPlayArgs&&![self workerLocked]){
        NSArray *args=self.deferredPlayArgs;self.deferredPlayArgs=nil;
        if([self.autoResumeAccount isEqualToString:[self accountKey]]&&![self isGameRunning:args[1]])[self cloudPrepareLaunch:args];
        [self updateAction];return;
    }
    if(self.autoResumeFolder&&SLMayResumeDownload(self.task!=nil,[self workerLocked],self.deferredPlayArgs!=nil,NO,[self hasTrackedGames],[self gameDownloadMode])){
        NSString *folder=self.autoResumeFolder;BOOL same=[self.autoResumeAccount isEqualToString:[self accountKey]];BOOL queue=self.resumeQueue;
        self.autoResumeFolder=nil;self.autoResumeAccount=nil;self.resumeQueue=NO;
        if(same){[self start:@[@"resume",folder]];if(self.task)self.queueActive=queue;}
        [self updateAction];return;
    }
    if(!self.task){if(self.statsPending&&!self.previewPending&&![self hasTrackedGames]){self.statsPending=NO;[self refreshPlaytime:nil];}return;}
    BOOL running=self.task.isRunning;NSDictionary *st=[self workerState];
    if(st&&!self.pausing){self.statusLabel.stringValue=[self isTransfer]?[NSString stringWithFormat:@"%@ · %@",[self downloadName:self.activeApp],st[@"message"]?:@""]:st[@"message"]?:@"";NSString *u=st[@"qr"];if(running&&u){[self showQR:u];}else{self.qr.image=nil;self.qr.hidden=YES;self.lastQR=nil;[self updateNavigation];}if(st[@"folder"])self.lastFolder=st[@"folder"];if(st[@"stage_progress"]){self.progress.indeterminate=NO;self.progress.doubleValue=[st[@"stage_progress"] doubleValue];self.progress.toolTip=@"Прогресс текущего этапа, не всей игры";}else if(st[@"progress"]){self.progress.indeterminate=NO;self.progress.doubleValue=[st[@"progress"] doubleValue];self.progress.toolTip=@"Прогресс текущей операции";}else if([self isTransfer]){self.progress.indeterminate=YES;[self.progress startAnimation:nil];}}
    [self updateDownloadsPanel];
    if(!running){BOOL paused=self.pausing;NSString *op=self.operation;NSString *msg=self.statusLabel.stringValue;
        int exitCode=self.task.terminationStatus;BOOL completed=SLWorkerCompleted(exitCode,[st[@"done"] boolValue],paused);BOOL success=SLWorkerSucceeded(exitCode,[st[@"done"] boolValue],[st[@"ok"] boolValue],paused);
        if(paused)msg=[self isPreview]?@"Автоматическая проверка остановлена.":(self.autoResumeFolder?@"Загрузка приостановлена; возобновление автоматически.":@"Приостановлено. Выбери незавершённую копию и «Продолжить / восстановить».");
        else if(exitCode==75)msg=@"Сетевое ядро занято другой операцией. Дождись её завершения и повтори запрос.";
        else if(!completed)msg=[NSString stringWithFormat:@"%@ (код выхода SteamLegacy: %d; этап %@)",st[@"message"]?:@"Процесс остановлен",exitCode,st[@"phase"]?:@"startup"];
        self.task=nil;self.pausing=NO;[self setBusy:NO];[self.progress stopAnimation:nil];self.progress.indeterminate=NO;self.progress.doubleValue=(paused&&st[@"progress"])?[st[@"progress"] doubleValue]:0;self.progress.hidden=!(paused&&st[@"progress"]);self.qr.image=nil;self.qr.hidden=YES;self.lastQR=nil;[self clearWorkerState];[self loadLibrary];if(st[@"folder"]){for(NSMenuItem *item in self.installPicker.itemArray){if([item.representedObject[@"folder"] isEqualToString:st[@"folder"]]){[self.installPicker selectItem:item];break;}}}self.statusLabel.stringValue=msg;[self updateDownloadsPanel];
        // A rescan preserves the selected row without a selection-change event.
        // Refresh its registration too, including installations completed in Steam.
        if(success&&[@[@"login",@"refresh",@"scan"] containsObject:op]){
            NSString *app=self.appID.stringValue;
            if([op isEqualToString:@"login"])[self.registeredApps removeAllObjects];
            if(app.length){
                if([self nativeBridgeHasApp:app]&&[self registrationReady:app])[self.registeredApps addObject:app];
                else [self.registeredApps removeObject:app];
            }
        }
        // A QR token can have been saved before the initial connection/catalog failed.
        // Retry using the saved token exactly once (refresh cannot trigger this branch).
        if([op isEqualToString:@"login"]&&!success&&!paused&&[st[@"retry_saved_login"] boolValue]){
            [self runtimeLog:@"QR session saved; recovering via one refresh"];
            [self refresh:nil];return;
        }
        BOOL wasPreview=[@[@"preview",@"auto_preview"] containsObject:op];
        NSDictionary *probe=st[@"probe"];NSArray *spec=probe[@"spec"];
        if([op isEqualToString:@"versions"]&&success){[self populateVersions];[self chooseVersion:nil];}
        if(completed&&spec.count==4&&[[spec[0] description] isEqualToString:self.appID.stringValue]){
            if([st[@"auto"] boolValue]&&self.automaticVersion){self.branch.stringValue=probe[@"branch"];self.depot.stringValue=@"";self.manifest.stringValue=@"";}
            if((wasPreview&&[self.previewKeyInFlight isEqualToString:[self selectionKey]])||[st[@"download_intent"] boolValue]){
                if(self.previewHistory.count>=200)[self.previewHistory removeObjectForKey:self.previewHistory.allKeys.firstObject];
                self.previewHistory[[self selectionKey]]=@{@"time":probe[@"created"]?:@([[NSDate date] timeIntervalSince1970]),@"branch":probe[@"branch"]?:@"public",@"id":probe[@"id"]?:@""};[[NSUserDefaults standardUserDefaults] setObject:self.previewHistory forKey:@"SL42Previews"];
            }
            [self populateVersions];[self showCompatibility];[self requestRequirements:self.appID.stringValue];
            if(self.requirementsWindow.isVisible)[self renderRequirements];
            if(success&&[st[@"download_intent"] boolValue])[self confirmPlan:probe];
        }else if(wasPreview&&!paused){self.compatLabel.stringValue=@"Анализ не завершён. Подробности в статусе.";}
        [self updateAction];
        BOOL needsSteamLogin=[st[@"official_account"] isKindOfClass:[NSString class]]&&[st[@"official_account"] isEqualToString:@"review"];
        BOOL firstAccountCheck=success&&[@[@"login",@"refresh",@"scan"] containsObject:op]&&!self.officialAccountPrompted;
        BOOL downloadAccountCheck=!success&&!paused&&[@[@"download_approved",@"repair",@"resume"] containsObject:op];
        if(needsSteamLogin){self.startupAccountMatched=NO;self.startupHideDeadline=0;}
        if(needsSteamLogin&&(firstAccountCheck||downloadAccountCheck)){
            self.officialAccountPrompted=YES;
            NSAlert *a=[NSAlert new];a.messageText=@"Вход в оригинальный Steam";
            a.informativeText=@"Для запуска игр, достижений и времени войди в оригинальный Steam в тот же аккаунт. Повторный вход в SteamLegacy не нужен. После входа Steam можно оставить открытым.";
            [a addButtonWithTitle:@"Открыть Steam"];[a addButtonWithTitle:@"Позже"];
            if([a runModal]==NSAlertFirstButtonReturn){[self showOfficialSteam:nil];[self watchFirstProfile];}
        }
        if(success&&[st[@"official_account"] isKindOfClass:[NSString class]]&&[st[@"official_account"] isEqualToString:@"matched"]){self.officialAccountPrompted=NO;self.startupAccountMatched=YES;if(!self.profilePrompted&&![self nativeBridgeActive])[self watchFirstProfile];if(self.startupHideDeadline>0)self.startupHideDeadline=MAX(self.startupHideDeadline,[NSProcessInfo processInfo].systemUptime+30);[self updatePollTimer];}
        if([op isEqualToString:@"native_delete_prepare"]){
            if(success)[self beginRemoval:st];
            return;
        }
        if([op isEqualToString:@"native_delete_finish"]){
            if(success){[self.registeredApps removeObject:st[@"native_app"]];[self updateInstalls];[self filter:nil];[self updateAction];}
            return;
        }
        if([op isEqualToString:@"sync_cloud"]){
            NSString *summary=msg?:@"Steam Cloud: синхронизация не подтверждена.";
            if([st[@"cloud_review"] isKindOfClass:[NSDictionary class]]){
                summary=@"Cloud: найден файл, но не подтверждено, что это свежий сейв. Ничего не отправлено.";
            }
            self.statusLabel.stringValue=summary;
            [self runtimeLog:summary];
            NSDictionary *batch=[st[@"cloud_replace_batch"] isKindOfClass:[NSDictionary class]]?st[@"cloud_replace_batch"]:nil;
            NSString *token=[batch[@"token"] isKindOfClass:[NSString class]]?batch[@"token"]:nil;
            NSString *cloudApp=[st[@"native_app"] isKindOfClass:[NSString class]]?st[@"native_app"]:nil;
            NSString *cloudAccount=[st[@"cloud_account"] isKindOfClass:[NSString class]]?st[@"cloud_account"]:nil;
            NSInteger count=[batch[@"count"] integerValue], replaced=[batch[@"replaced"] integerValue], added=[batch[@"new"] integerValue];
            if(completed&&!paused&&!success&&token.length==64&&
               [token rangeOfString:@"^[0-9a-f]{64}$" options:NSRegularExpressionSearch].location!=NSNotFound&&
               count>0&&count<=256&&replaced>0&&added>=0&&replaced+added==count&&
               [cloudApp isEqualToString:self.appID.stringValue]&&[cloudAccount isEqualToString:[self accountKey]]){
                [self cancelPreviewTimer];
                NSAlert *a=[NSAlert new];a.alertStyle=NSAlertStyleWarning;
                a.messageText=@"Локальный и облачный прогресс различаются";
                a.informativeText=[NSString stringWithFormat:@"Игра: %@\nФайлов для отправки: %ld (заменить в облаке: %ld, новых: %ld).\n\nЕсли выберешь Mac, прежние облачные версии этих файлов будут заменены. Локальные файлы не изменятся. Автоматически определить, какой прогресс дальше, нельзя.",[self downloadName:cloudApp],(long)count,(long)replaced,(long)added];
                [a addButtonWithTitle:@"Отмена"];[a addButtonWithTitle:@"Отправить файлы с Mac"];
                if([a runModal]==NSAlertSecondButtonReturn){
                    if(!self.task&&!self.pendingPrepared&&!self.deferredPlayArgs&&!self.profileRestartPending&&![self hasTrackedGames]&&
                       [cloudApp isEqualToString:self.appID.stringValue]&&[cloudAccount isEqualToString:[self accountKey]]){
                        [self cancelPreviewTimer];
                        [self start:@[@"sync_cloud",cloudApp,[@"replace:" stringByAppendingString:token]]];
                        return;
                    }
                    self.statusLabel.stringValue=@"Cloud: состояние изменилось. Нажми Cloud заново.";
                }else self.statusLabel.stringValue=@"Cloud: выбор отменён. Ничего не заменено.";
            }
        }
        if([@[@"native_stage",@"native_launch",@"native_release"] containsObject:op]){
            [self updateCloudStatus];[self runtimeLog:msg?:@"Native Bridge: нет результата"];
            if(success&&[op isEqualToString:@"native_stage"]){
                NSString *branch=st[@"native_branch"];
                if([branch isKindOfClass:[NSString class]]&&branch.length&&![branch isEqualToString:@"public"]){
                    [self showOfficialSteam:nil];NSAlert *a=[NSAlert new];a.messageText=@"Выбери официальную ветку в Steam";a.informativeText=msg?:@"Выбери ветку перед установкой.";
                    [a addButtonWithTitle:@"Открыть Steam"];[a addButtonWithTitle:@"Позже"];
                    if([a runModal]==NSAlertFirstButtonReturn)[self showOfficialSteam:nil];return;
                }
                [self nativePreflight:st[@"native_app"] registrationOnly:YES];return;
            }
            if(success&&[op isEqualToString:@"native_launch"]){
                NSString *app=st[@"native_app"],*uri=st[@"native_uri"],*mode=st[@"native_intent"];
                if([@[@"register",@"preflight"] containsObject:mode]&&[uri isEqualToString:[@"steam://run/" stringByAppendingString:app]]){
                    [self.registeredApps addObject:app];[self updateAction];
                    if([mode isEqualToString:@"register"]){self.statusLabel.stringValue=@"Игра зарегистрирована. Можно играть.";if(self.queueActive)[self nextQueue];return;}
                    if(![app isEqualToString:self.appID.stringValue])return;
                }
                [self nativeDispatch:st];return;
            }
            if([op isEqualToString:@"native_launch"]&&!success){self.queueActive=NO;
                if([st[@"native_setup_branch"] isKindOfClass:[NSString class]]){
                    self.startupHideDeadline=0;[self showOfficialSteam:nil];NSAlert *a=[NSAlert new];a.messageText=@"Нужно завершить установку в Steam";a.informativeText=msg?:@"Выбери указанную ветку в Steam.";
                    [a addButtonWithTitle:@"Открыть библиотеку Steam"];[a addButtonWithTitle:@"Позже"];if([a runModal]==NSAlertFirstButtonReturn){[self showOfficialSteam:nil];[self watchRegistration:st[@"native_app"]?:self.appID.stringValue];}else self.queueActive=NO;return;
                }
            }
            if(!paused){NSAlert *a=[NSAlert new];a.messageText=[op hasPrefix:@"native_"]?@"Steam":@"Steam Cloud";a.informativeText=msg?:@"Нет результата";[a addButtonWithTitle:@"OK"];[a runModal];}
        }
        if([op isEqualToString:@"prepare_launch"]&&success)[self launchPrepared:st];
        if([op isEqualToString:@"achievements"]&&success){NSAlert *a=[NSAlert new];a.messageText=@"Достижения Steam (только чтение)";a.informativeText=st[@"message"]?:@"Нет данных";[a runModal];}
        if([@[@"download_approved",@"repair",@"resume"] containsObject:op]&&success&&!paused&&[st[@"native_app"] isKindOfClass:[NSString class]]){
            [self nativePreflight:st[@"native_app"] registrationOnly:YES];if(!self.task)self.queueActive=NO;return;
        }
        if([@[@"download_approved",@"repair",@"resume"] containsObject:op]&&success&&self.queueActive&&!self.autoResumeFolder){[self nextQueue];}
        else if(!self.task && self.queueActive && !(success&&[st[@"download_intent"] boolValue])){self.queueActive=NO;}
        if(paused&&[@[@"download_approved",@"resume",@"repair"] containsObject:op]&&!self.task){[self updateInstalls];}
        else if(self.previewPending&&!self.task)[self schedulePreview];
    }
}
- (NSString *)accountKey {return self.currentAccount?:@"local";}
- (NSString *)gameKey:(NSString *)app {return [NSString stringWithFormat:@"%@:%@",[self accountKey],app?:@""];}
- (BOOL)validApp {NSString *a=self.appID.stringValue;return a.length&&[a rangeOfString:@"^[1-9][0-9]{0,9}$" options:NSRegularExpressionSearch].location!=NSNotFound&&a.longLongValue<=4294967295LL;}
- (void)rememberVersion {if(![self validApp])return;self.preferredVersions[[self gameKey:self.appID.stringValue]]=@{@"branch":self.branch.stringValue,@"depot":self.depot.stringValue,@"manifest":self.manifest.stringValue,@"automatic":@(self.automaticVersion)};[[NSUserDefaults standardUserDefaults] setObject:self.preferredVersions forKey:@"SL4Versions"];}
- (void)favorite:(id)sender {if(![self validApp])return;NSString *key=[self gameKey:self.appID.stringValue];self.favorites[key]=@(![self.favorites[key] boolValue]);[[NSUserDefaults standardUserDefaults] setObject:self.favorites forKey:@"SL4Favorites"];[self filter:nil];}
- (void)contextFavorite:(id)s {if(![self contextSelect])return;[self favorite:nil];}
- (void)contextEnqueue:(id)s {if(![self contextSelect])return;[self enqueue:nil];}
- (void)saveStats {[[NSUserDefaults standardUserDefaults] setObject:self.playStats forKey:@"SL4PlayStats"];}
- (void)showPlayStats {
    NSDictionary *data=self.steamStats;NSDictionary *r=[data[@"steamid"] isEqualToString:[self accountKey]]?data[@"games"][self.appID.stringValue]:nil;
    NSDictionary *a=[self read:[NSString stringWithFormat:@"achievements-%@.json",self.appID.stringValue]];
    NSString *achievement=[a[@"steamid"] isEqualToString:[self accountKey]]?[NSString stringWithFormat:@" · Достижения %@/%@",a[@"unlocked"],a[@"total"]]:@"";
    self.playLabel.stringValue=[NSString stringWithFormat:@"Steam: %@%@",r[@"minutes"]?[NSString stringWithFormat:@"%.1f ч.",[r[@"minutes"] doubleValue]/60.0]:@"нет данных",achievement];
    NSDictionary *local=self.playStats[[self gameKey:self.appID.stringValue]];
    self.playLabel.toolTip=[NSString stringWithFormat:@"Общее время аккаунта, не сумма локальных сессий. Локально: %.1f мин. Обновление: %@",[local[@"seconds"] doubleValue]/60.0,[data[@"steamid"] isEqualToString:[self accountKey]]&&data[@"checked"]?[NSDate dateWithTimeIntervalSince1970:[data[@"checked"] doubleValue]]:@"—"];
}
- (void)refreshPlaytime:(id)sender {if(!self.task&&![[self accountKey] isEqualToString:@"local"])[self start:@[@"playtime"]];else if(sender)self.statusLabel.stringValue=@"Дождись окончания текущей операции.";}
- (void)showTimings:(id)sender {NSDictionary *d=[self read:@"last-compat-timing.json"]?:[self read:@"last-timing.json"];NSAlert *a=[NSAlert new];a.messageText=@"Диагностика времени последней операции";NSMutableArray *lines=[NSMutableArray array];for(NSString *k in d[@"phases"])[lines addObject:[NSString stringWithFormat:@"%@: %@ с",k,d[@"phases"][k]]];a.informativeText=lines.count?[NSString stringWithFormat:@"%@ · %@ с\n%@",d[@"operation"],d[@"seconds"],[lines componentsJoinedByString:@"\n"]]:@"Нет измерений.";[a runModal];}
- (void)finishSession:(NSNumber *)pid {NSDictionary *session=self.sessions[pid];if(!session)return;NSString *key=session[@"key"];double duration=MAX(0,[NSProcessInfo processInfo].systemUptime-[session[@"start"] doubleValue]);NSMutableDictionary *stats=[self.playStats[key] mutableCopy]?:[NSMutableDictionary dictionary];stats[@"seconds"]=@([stats[@"seconds"] doubleValue]+duration);self.playStats[key]=stats;[self.sessions removeObjectForKey:pid];[self saveStats];[self showPlayStats];}
- (NSString *)launchResult:(int)code log:(NSString *)log {NSFileHandle *h=[NSFileHandle fileHandleForReadingAtPath:log];NSData *d=nil;@try{unsigned long long n=[h seekToEndOfFile];[h seekToFileOffset:n>65536?n-65536:0];d=[h readDataOfLength:65536];[h closeFile];}@catch(NSException *e){}NSString *text=d?[[NSString alloc] initWithData:d encoding:NSUTF8StringEncoding]:@"";NSString *reason=@"";if([text containsString:@"no appID found"])reason=@"Steam не получил AppID. ";else if([text containsString:@"SteamAPI_Init() failed"]||[text containsString:@"Steam init failed"])reason=@"Steamworks не инициализировался. Открой Steam, проверь вход и повтори запуск. ";else if([text containsString:@"0x80000034"])reason=@"Загрузчик Mojave не поддерживает Chained Fixups. ";else if([text containsString:@"Library not loaded"])reason=@"Не удалось загрузить библиотеку. ";return [NSString stringWithFormat:@"%@Игра завершилась (код %d). Журнал: %@",reason,code,log.lastPathComponent];}
- (void)saveQueue {[[NSUserDefaults standardUserDefaults] setObject:self.downloadQueue forKey:@"SL4Queue"];}
- (void)enqueue:(id)s {if(self.task&&[self isTransfer]&&[self.activeApp isEqualToString:self.appID.stringValue])return;if(![self validApp]||[[self accountKey] isEqualToString:@"local"])return;NSString *name=self.appID.stringValue;for(NSDictionary *g in self.allGames)if([g[@"appid"] isEqualToString:self.appID.stringValue]){name=g[@"name"];break;}NSDictionary *job=@{@"account":[self accountKey],@"name":name,@"app":self.appID.stringValue,@"branch":self.branch.stringValue,@"depot":self.depot.stringValue,@"manifest":self.manifest.stringValue,@"automatic":@(self.automaticVersion)};if(![self.downloadQueue containsObject:job]){[self.downloadQueue addObject:job];[self saveQueue];}self.statusLabel.stringValue=@"Добавлено в очередь. Открой менеджер загрузок.";[self updateDownloadsPanel];if([self isTransfer]&&self.task)self.queueActive=YES;}
- (NSString *)downloadName:(NSString *)app {
    for(NSDictionary *g in self.allGames)if([g[@"appid"] isEqualToString:app])return g[@"name"]?:app;
    return app?:@"—";
}
- (void)updateDownloadsPanel {
    if(!self.downloadsPanel.isVisible)return;
    NSMutableArray *lines=[NSMutableArray arrayWithObject:@"ТЕКУЩАЯ ОПЕРАЦИЯ"];
    BOOL active=self.task&&[self isTransfer];
    if(active){NSDictionary *st=[self workerState];[lines addObject:[self downloadName:self.activeApp]];[lines addObject:st[@"message"]?:@"Подготовка…"];}
    else [lines addObject:@"Нет активной загрузки"];
    [lines addObject:@"\nОЧЕРЕДЬ"];
    NSUInteger n=0;for(NSDictionary *j in self.downloadQueue)if([j[@"account"] isEqualToString:[self accountKey]]){n++;[lines addObject:[NSString stringWithFormat:@"%lu. %@ · %@",(unsigned long)n,j[@"name"],j[@"branch"]]];}
    if(!n)[lines addObject:@"Пусто"];
    [lines addObject:@"\nЛОКАЛЬНЫЕ ЗАГРУЗКИ / УСТАНОВКИ"];
    n=0;for(NSDictionary *r in self.installs){if(![r[@"kind"] isEqualToString:@"managed"]||(active&&[r[@"appid"] isEqualToString:self.activeApp]))continue; n++;[lines addObject:[NSString stringWithFormat:@"%@ · %@",[self downloadName:r[@"appid"]],r[@"state"]?:@"—"]];}
    for(NSDictionary *r in self.installs){if(![r[@"kind"] isEqualToString:@"steam"]||![self nativeBridgeHasApp:r[@"appid"]]||(active&&[r[@"appid"] isEqualToString:self.activeApp]))continue;n++;[lines addObject:[NSString stringWithFormat:@"%@ · зарегистрирована в Steam",[self downloadName:r[@"appid"]]]];}
    if(!n)[lines addObject:@"Нет записей"];
    NSString *newText=[lines componentsJoinedByString:@"\n"];if(![self.downloadsText.string isEqualToString:newText])self.downloadsText.string=newText;
}
- (void)managerStart:(id)sender {if(!self.task){self.queueActive=YES;[self nextQueue];}[self updateDownloadsPanel];}
- (void)managerClear:(id)sender {NSString *account=[self accountKey];NSIndexSet *set=[self.downloadQueue indexesOfObjectsPassingTest:^BOOL(NSDictionary *j,NSUInteger i,BOOL *stop){return [j[@"account"] isEqualToString:account];}];[self.downloadQueue removeObjectsAtIndexes:set];[self saveQueue];[self updateDownloadsPanel];}
- (void)managerPause:(id)sender {if([self isTransfer]&&self.task)[self cancel:nil];[self updateDownloadsPanel];}
- (void)queueDialog:(id)s {
    if(!self.downloadsPanel){
        NSPanel *panel=[[NSPanel alloc] initWithContentRect:NSMakeRect(0,0,580,420) styleMask:NSWindowStyleMaskTitled|NSWindowStyleMaskClosable|NSWindowStyleMaskResizable backing:NSBackingStoreBuffered defer:NO];
        panel.title=@"Менеджер загрузок";panel.releasedWhenClosed=NO;panel.minSize=NSMakeSize(500,300);[panel center];self.downloadsPanel=panel;
        NSScrollView *scroll=[[NSScrollView alloc] initWithFrame:NSMakeRect(14,62,552,344)];scroll.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;scroll.hasVerticalScroller=YES;scroll.borderType=NSBezelBorder;
        NSTextView *text=[[NSTextView alloc] initWithFrame:scroll.contentView.bounds];text.editable=NO;text.selectable=YES;text.verticallyResizable=YES;text.horizontallyResizable=NO;text.autoresizingMask=NSViewWidthSizable;text.textContainer.widthTracksTextView=YES;text.font=[NSFont systemFontOfSize:13];scroll.documentView=text;self.downloadsText=text;[panel.contentView addSubview:scroll];
        NSArray *buttons=@[@[@"Пауза",@"managerPause:"],@[@"Начать очередь",@"managerStart:"],@[@"Очистить очередь",@"managerClear:"]];
        for(NSUInteger i=0;i<buttons.count;i++){NSButton *btn=[[NSButton alloc] initWithFrame:NSMakeRect(14+165*i,14,160,32)];btn.title=buttons[i][0];btn.bezelStyle=NSBezelStyleRounded;btn.target=self;btn.action=NSSelectorFromString(buttons[i][1]);[panel.contentView addSubview:btn];}
    }
    [self.downloadsPanel makeKeyAndOrderFront:nil];[self updateDownloadsPanel];
}
- (void)nextQueue {if(self.task.isRunning||self.pendingPrepared||self.deferredPlayArgs||self.autoResumeFolder||([self hasTrackedGames]&&[self gameDownloadMode]==SLDownloadPause))return;NSString *account=[self accountKey];NSUInteger i=[self.downloadQueue indexOfObjectPassingTest:^BOOL(NSDictionary *j,NSUInteger n,BOOL *stop){return [j[@"account"] isEqualToString:account];}];if(i==NSNotFound){self.queueActive=NO;return;}NSDictionary *j=self.downloadQueue[i];[self.downloadQueue removeObjectAtIndex:i];[self saveQueue];self.appID.stringValue=j[@"app"];self.automaticVersion=j[@"automatic"]?[j[@"automatic"] boolValue]:([j[@"branch"] isEqualToString:@"public"]&&![j[@"depot"] length]&&![j[@"manifest"] length]);self.branch.stringValue=j[@"branch"];self.depot.stringValue=j[@"depot"];self.manifest.stringValue=j[@"manifest"];[self.versionPicker removeAllItems];[self versionPickerPlaceholder];[self filter:nil];[self updateInstalls];[self showCover];[self showCompatibility];[self download:nil];}
- (void)versionPickerPlaceholder {[self.versionPicker addItemWithTitle:@"Автоматический подбор"];}
- (SLGameDownloadMode)gameDownloadMode {return SLDownloadContinue;}
- (void)gameDownloadSettings:(id)sender {self.statusLabel.stringValue=@"Загрузка продолжается во время игры без ограничения SteamLegacy.";}
- (void)speedLimit:(id)s {[self gameDownloadSettings:s];}
- (void)updateCloudStatus {
    if(!self.cloudButton)return;
    BOOL ready=[self validApp]&&[self nativeBridgeHasApp:self.appID.stringValue]&&[self.registeredApps containsObject:self.appID.stringValue]&&![[self accountKey] isEqualToString:@"local"];
    self.cloudButton.enabled=ready&&!self.task&&!self.pendingPrepared&&!self.deferredPlayArgs&&!self.profileRestartPending&&![self hasTrackedGames];
    NSString *hint;
    if([[self accountKey] isEqualToString:@"local"])hint=@"Cloud станет доступен после входа в Steam.";
    else if(![self validApp])hint=@"Выбери игру, чтобы увидеть её сохранения.";
    else if([self hasTrackedGames])hint=@"Закрой игру, чтобы синхронизировать сохранения.";
    else if(self.profileRestartPending)hint=@"Сначала закончи настройку Steam.";
    else if(self.task||self.pendingPrepared||self.deferredPlayArgs)hint=@"Cloud станет доступен после текущей операции.";
    else if(!ready)hint=@"Cloud станет доступен после регистрации игры в Steam.";
    else hint=@"Cloud скачивает облачный прогресс. Если облако пустое, поиграй и нажми Cloud для первой отправки.";
    self.cloudButton.toolTip=hint;
    [self.cloudButton setAccessibilityHelp:hint];
}
- (void)cloudSyncMenu:(id)sender {
    if([self.removalRequest[@"app"] isEqual:self.appID.stringValue]){self.statusLabel.stringValue=@"Дождись удаления игры.";return;}
    if(self.task||self.pendingPrepared||self.deferredPlayArgs||self.profileRestartPending||[self hasTrackedGames]){self.statusLabel.stringValue=@"Cloud: заверши игру и дождись окончания текущей операции.";return;}
    if(![self validApp]||![self nativeBridgeHasApp:self.appID.stringValue]||[[self accountKey] isEqualToString:@"local"]){self.statusLabel.stringValue=@"Cloud: выбери зарегистрированную игру.";return;}
    [self cancelPreviewTimer];
    [self start:@[@"sync_cloud",self.appID.stringValue]];
}
- (void)cloudMenu:(id)sender { [self cloudSyncMenu:sender]; }
- (void)achievementRead:(id)s {if(![self validApp]||self.task){self.statusLabel.stringValue=@"Достижения: выбери игру и дождись окончания операции.";return;}[self cancelPreviewTimer];[self start:@[@"achievements",self.appID.stringValue]];}
- (void)achievementWeb:(id)s {if([self validApp]&&![[self accountKey] isEqualToString:@"local"])[[NSWorkspace sharedWorkspace] openURL:[NSURL URLWithString:[NSString stringWithFormat:@"https://steamcommunity.com/profiles/%@/stats/%@/achievements/",[self accountKey],self.appID.stringValue]]];}
- (BOOL)canCloseForWork {
    if(self.task||self.pendingPrepared||self.deferredPlayArgs||self.autoResumeFolder||self.cloudWatchTask){NSAlert *a=[NSAlert new];a.messageText=@"Операция ещё не завершена";a.informativeText=@"Дождись завершения. Для загрузок можно нажать «Пауза / стоп». Оригинальный Steam не будет завершён.";[a addButtonWithTitle:@"Вернуться"];[a runModal];return NO;}
    return YES;
}
- (BOOL)windowShouldClose:(NSWindow *)sender {return [self canCloseForWork];}
- (NSApplicationTerminateReply)applicationShouldTerminate:(NSApplication *)app {return [self canCloseForWork]?NSTerminateNow:NSTerminateCancel;}
- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)app{return YES;}
- (void)applicationWillTerminate:(NSNotification *)n { [self stopRemovalWatch];[self.timer invalidate];self.timer=nil;[[[NSWorkspace sharedWorkspace] notificationCenter] removeObserver:self];[self cancelPreviewTimer];if(self.task.isRunning)[self.task terminate];for(NSNumber *pid in [self.sessions.allKeys copy])[self finishSession:pid]; [self clearWorkerState]; }
@end
int main(int argc,const char **argv) { @autoreleasepool { NSApplication *app=[NSApplication sharedApplication]; app.activationPolicy=NSApplicationActivationPolicyRegular; Controller *controller=[Controller new]; app.delegate=controller; [app run]; } return 0; }
