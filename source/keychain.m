#import <Foundation/Foundation.h>
#import <Security/Security.h>
#include <string.h>
#include <stdio.h>
int main(int argc,const char **argv){@autoreleasepool{
    if(argc!=2)return 2;
    const char *service="local.steamlegacy.client.session",*account="SteamLegacy";
    UInt32 len=0;void *bytes=NULL;SecKeychainItemRef item=NULL;
    OSStatus rc=SecKeychainFindGenericPassword(NULL,(UInt32)strlen(service),service,(UInt32)strlen(account),account,&len,&bytes,&item);
    if(!strcmp(argv[1],"read")){
        if(rc==errSecSuccess){if(len&&fwrite(bytes,1,len,stdout)!=len)rc=errSecParam;}
    }else if(!strcmp(argv[1],"write")){
        NSData *data=[[NSFileHandle fileHandleWithStandardInput] readDataToEndOfFile];
        if(data.length==0||data.length>1024*1024)rc=errSecParam;
        else if(rc==errSecSuccess)rc=SecKeychainItemModifyAttributesAndData(item,NULL,(UInt32)data.length,data.bytes);
        else if(rc==errSecItemNotFound)rc=SecKeychainAddGenericPassword(NULL,(UInt32)strlen(service),service,(UInt32)strlen(account),account,(UInt32)data.length,data.bytes,NULL);
    }else if(!strcmp(argv[1],"delete")){
        if(rc==errSecSuccess)rc=SecKeychainItemDelete(item);
        if(rc==errSecItemNotFound)rc=errSecSuccess;
    }else rc=errSecParam;
    if(bytes)SecKeychainItemFreeContent(NULL,bytes);if(item)CFRelease(item);
    if(rc==errSecSuccess)return 0;if(rc==errSecItemNotFound)return 44;return 1;
}}
