// Select the current macOS system route; no network, credentials or save data.
#import <Foundation/Foundation.h>
#import <CFNetwork/CFNetwork.h>
#include <stdio.h>
int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc != 2) return 2;
        NSString *host = [NSString stringWithUTF8String:argv[1]];
        if (!host || host.length > 253) return 2;
        NSURLComponents *parts = [[NSURLComponents alloc] init];
        parts.scheme = @"https"; parts.host = host; parts.path = @"/";
        NSURL *url = parts.URL;
        if (!url) return 2;
        CFDictionaryRef settings = CFNetworkCopySystemProxySettings();
        if (!settings) return 3;
        CFArrayRef found = CFNetworkCopyProxiesForURL((__bridge CFURLRef)url, settings);
        CFRelease(settings);
        if (!found) return 3;
        NSArray *proxies = CFBridgingRelease(found);
        NSDictionary *proxy = proxies.firstObject;
        if (![proxy isKindOfClass:[NSDictionary class]]) return 3;
        NSString *type = proxy[(__bridge NSString *)kCFProxyTypeKey];
        NSDictionary *result;
        if ([type isEqual:(__bridge NSString *)kCFProxyTypeNone]) {
            result = @{@"mode":@"direct"};
        } else if ([type isEqual:(__bridge NSString *)kCFProxyTypeHTTP] ||
                   [type isEqual:(__bridge NSString *)kCFProxyTypeHTTPS]) {
            if (proxy[(__bridge NSString *)kCFProxyUsernameKey] ||
                proxy[(__bridge NSString *)kCFProxyPasswordKey]) {
                result = @{@"mode":@"unsupported-auth"};
            } else {
                id h = proxy[(__bridge NSString *)kCFProxyHostNameKey];
                id p = proxy[(__bridge NSString *)kCFProxyPortNumberKey];
                if (![h isKindOfClass:[NSString class]] || ![p isKindOfClass:[NSNumber class]]) return 3;
                result = @{@"mode":@"connect", @"host":h, @"port":p};
            }
        } else if ([type isEqual:(__bridge NSString *)kCFProxyTypeSOCKS]) {
            result = @{@"mode":@"unsupported-socks"};
        } else if ([type isEqual:(__bridge NSString *)kCFProxyTypeAutoConfigurationURL] ||
                   [type isEqual:(__bridge NSString *)kCFProxyTypeAutoConfigurationJavaScript]) {
            result = @{@"mode":@"unsupported-pac"};
        } else {
            result = @{@"mode":@"unsupported"};
        }
        NSData *data = [NSJSONSerialization dataWithJSONObject:result options:0 error:NULL];
        if (!data) return 3;
        fwrite(data.bytes, 1, data.length, stdout);
        return 0;
    }
}
