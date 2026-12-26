#include "channel.h"
#include "storage.h"
#import <AppKit/AppKit.h>
#import <Virtualization/Virtualization.h>
#include <fcntl.h>
#include <sys/clonefile.h>
#include <sys/stat.h>
#include <stdio.h>

static VZVirtualMachine *machine;
static VZMacOSInstaller *installer;
static NSWindow *window;
static NSString *base;
static BOOL setup;
static NSURL *extra;
static char **jobArgs;
static NSURL *file(NSString *name) {
    return [NSURL fileURLWithPath:[base stringByAppendingPathComponent:name]];
}
static void fail(NSString *message) {
    fprintf(stderr, "grafton-vz: %s\n", message.UTF8String);
    exit(125);
}
static void check(NSError *err) {
    if (err)
        fail(err.localizedDescription);
}

// A normal AppKit exit alone is not evidence of a clean guest shutdown.
static void finishStage(void) {
    int fd = open(file(@".complete").fileSystemRepresentation, O_WRONLY | O_CREAT | O_EXCL, 0600);
    if (fd < 0 || close(fd))
        fail(@"Cannot mark completed template");
    exit(0);
}

@interface Controller : NSObject <VZVirtioSocketListenerDelegate, VZVirtualMachineDelegate>
@end
static Controller *controller;
static VZVirtioSocketListener *listener;
static VZVirtioSocketConnection *channel;
@implementation Controller
- (void)guestDidStopVirtualMachine:(VZVirtualMachine *)vm {
    if (setup)
        finishStage();
    if (!installer)
        exit(125);
}
- (void)virtualMachine:(VZVirtualMachine *)vm didStopWithError:(NSError *)err {
    check(err);
}
- (BOOL)listener:(VZVirtioSocketListener *)l
    shouldAcceptNewConnection:(VZVirtioSocketConnection *)c
             fromSocketDevice:(VZVirtioSocketDevice *)dev {
    if (channel || !jobArgs || l != listener || dev != machine.socketDevices.firstObject)
        return NO;
    channel = c;
    int fd = c.fileDescriptor;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
      alarm(5400);
      struct stat st;
      if (fstat(0, &st) || !S_ISREG(st.st_mode) || st.st_size <= 0 ||
          (uint64_t)st.st_size > ARCHIVE_MAX)
          _exit(125);
      int flags = fcntl(fd, F_GETFL);
      if (flags < 0 || fcntl(fd, F_SETFL, flags & ~O_NONBLOCK))
          _exit(125);
      int status = host_exchange(fd, 0, (uint32_t)st.st_size, jobArgs, 1);
      dispatch_async(dispatch_get_main_queue(), ^{
        [machine stopWithCompletionHandler:^(NSError *err) {
          check(err);
          exit(status);
        }];
      });
    });
    return YES;
}
@end

static void publishTemplate(NSString *destination, BOOL replacing) {
    int flags = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC;
    int dir = open(base.fileSystemRepresentation, flags);
    int staging = open(base.stringByDeletingLastPathComponent.fileSystemRepresentation, flags);
    int parent = open(destination.stringByDeletingLastPathComponent.fileSystemRepresentation, flags);
    if (dir < 0 || staging < 0 || parent < 0 || !syncTemplate(dir))
        fail(@"Cannot sync complete template");
    close(dir);
    if (renameatx_np(staging, base.lastPathComponent.fileSystemRepresentation, parent,
                     destination.lastPathComponent.fileSystemRepresentation,
                     replacing ? RENAME_SWAP : RENAME_EXCL))
        fail(@"Cannot publish template atomically");
    if (fsync(staging) || fcntl(parent, F_FULLFSYNC))
        fail(@"Template published but directory sync failed. Inspect before retrying.");
    close(staging);
    close(parent);
}

// Caller holds the template lock and owns the private destination directory.
static void cloneTemplate(NSString *source) {
    uuid_string_t volume;
    if (!apfsVolume(source.fileSystemRepresentation, volume))
        fail(@"Native storage requires APFS");
    for (NSString *name in @[ @"disk", @"nvram", @"hardware" ]) {
        const char *src = [source stringByAppendingPathComponent:name].fileSystemRepresentation;
        if (clonefile(src, file(name).fileSystemRepresentation, CLONE_NOFOLLOW))
            fail(@"Cannot clone template on the same APFS volume");
    }
}

static void boot(NSURL *restore, NSURL *media, VZMacHardwareModel *model) {
    NSError *err = nil;
    VZMacPlatformConfiguration *platform = [[VZMacPlatformConfiguration alloc] init];
    if (restore) {
        if (!model.supported)
            fail(@"Unsupported restore image");
        if (![model.dataRepresentation writeToURL:file(@"hardware") atomically:YES])
            fail(@"Cannot save hardware");
        platform.machineIdentifier = [[VZMacMachineIdentifier alloc] init];
        if (![platform.machineIdentifier.dataRepresentation writeToURL:file(@"identity")
                                                            atomically:YES])
            fail(@"Cannot save identity");
        platform.auxiliaryStorage =
            [[VZMacAuxiliaryStorage alloc] initCreatingStorageAtURL:file(@"nvram")
                                                      hardwareModel:model
                                                            options:0
                                                              error:&err];
        check(err);
        int disk = open(file(@"disk").fileSystemRepresentation, O_RDWR | O_CREAT | O_EXCL, 0600);
        if (disk < 0 || ftruncate(disk, 120LL * 1000 * 1000 * 1000))
            fail(@"Cannot create sparse disk");
        close(disk);
    } else {
        model = [[VZMacHardwareModel alloc]
            initWithDataRepresentation:[NSData dataWithContentsOfURL:file(@"hardware")]];
        if (!model.supported)
            fail(@"Incompatible hardware model");
        platform.machineIdentifier =
            jobArgs
                ? [[VZMacMachineIdentifier alloc] init]
                : [[VZMacMachineIdentifier alloc]
                      initWithDataRepresentation:[NSData dataWithContentsOfURL:file(@"identity")]];
        platform.auxiliaryStorage = [[VZMacAuxiliaryStorage alloc] initWithURL:file(@"nvram")];
    }
    platform.hardwareModel = model;
    VZVirtualMachineConfiguration *config = [[VZVirtualMachineConfiguration alloc] init];
    config.platform = platform;
    config.bootLoader = [[VZMacOSBootLoader alloc] init];
    config.CPUCount = 4;
    config.memorySize = 12ULL << 30;
    VZDiskImageStorageDeviceAttachment *disk =
        [[VZDiskImageStorageDeviceAttachment alloc] initWithURL:file(@"disk")
                                                       readOnly:NO
                                                          error:&err];
    check(err);
    config.storageDevices = @[ [[VZVirtioBlockDeviceConfiguration alloc] initWithAttachment:disk] ];
    VZMacGraphicsDeviceConfiguration *gpu = [[VZMacGraphicsDeviceConfiguration alloc] init];
    gpu.displays = @[ [[VZMacGraphicsDisplayConfiguration alloc] initWithWidthInPixels:1440
                                                                        heightInPixels:900
                                                                         pixelsPerInch:100] ];
    config.graphicsDevices = @[ gpu ];
    config.networkDevices = @[];
    config.directorySharingDevices = @[];
    config.audioDevices = @[];
    if (jobArgs) {
        config.socketDevices = @[ [[VZVirtioSocketDeviceConfiguration alloc] init] ];
    } else {
        config.keyboards = @[ [[VZUSBKeyboardConfiguration alloc] init] ];
        config.pointingDevices =
            @[ [[VZUSBScreenCoordinatePointingDeviceConfiguration alloc] init] ];
        if (media) {
            VZSharedDirectory *dir = [[VZSharedDirectory alloc] initWithURL:media readOnly:YES];
            VZVirtioFileSystemDeviceConfiguration *share =
                [[VZVirtioFileSystemDeviceConfiguration alloc]
                    initWithTag:VZVirtioFileSystemDeviceConfiguration.macOSGuestAutomountTag];
            NSMutableDictionary *dirs = [@{@"Grafton" : dir} mutableCopy];
            if (extra)
                dirs[@"Installers"] = [[VZSharedDirectory alloc] initWithURL:extra readOnly:YES];
            share.share = [[VZMultipleDirectoryShare alloc] initWithDirectories:dirs];
            config.directorySharingDevices = @[ share ];
        }
    }
    if (![config validateWithError:&err])
        fail(err.localizedDescription);
    machine = [[VZVirtualMachine alloc] initWithConfiguration:config];
    controller = [Controller new];
    machine.delegate = controller;
    if (restore) {
        installer = [[VZMacOSInstaller alloc] initWithVirtualMachine:machine
                                                     restoreImageURL:restore];
        [installer installWithCompletionHandler:^(NSError *error) {
          check(error);
          finishStage();
        }];
        return;
    }
    if (jobArgs) {
        listener = [[VZVirtioSocketListener alloc] init];
        listener.delegate = controller;
        VZVirtioSocketDevice *dev = (id)machine.socketDevices.firstObject;
        [dev setSocketListener:listener forPort:PORT];
        alarm(180);
    } else {
        NSRect rect = NSMakeRect(0, 0, 1152, 720);
        window = [[NSWindow alloc]
            initWithContentRect:rect
                      styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskResizable
                        backing:NSBackingStoreBuffered
                          defer:NO];
        VZVirtualMachineView *view = [[VZVirtualMachineView alloc] initWithFrame:rect];
        view.virtualMachine = machine;
        window.contentView = view;
        window.title = @"Grafton template setup — shut down macOS when finished";
        [window center];
        [window makeKeyAndOrderFront:nil];
        [NSApp activateIgnoringOtherApps:YES];
    }
    [machine startWithCompletionHandler:^(NSError *error) {
      check(error);
    }];
}

int main(int argc, char **argv) {
    @autoreleasepool {
        umask(077);
        if (!VZVirtualMachine.isSupported)
            fail(@"Virtualization unavailable");
        if (argc == 2 && !strcmp(argv[1], "check")) {
            puts("Virtualization.framework available");
            return 0;
        }
        if (argc < 3)
            return 2;
        base = @(argv[2]);
        if (argc == 3 && !strcmp(argv[1], "storage")) {
            uuid_string_t volume;
            if (!apfsVolume(argv[2], volume))
                fail(@"Native storage requires APFS");
            puts(volume);
            return 0;
        }
        if (argc == 3 && !strcmp(argv[1], "inspect")) {
            const char *disk = file(@"disk").fileSystemRepresentation;
            struct stat st;
            struct attrlist attrs = {.bitmapcount = ATTR_BIT_MAP_COUNT,
                .forkattr = ATTR_CMNEXT_PRIVATESIZE | ATTR_CMNEXT_CLONEID};
            // getattrlist packs fields at 4-byte boundaries, in attribute order.
            struct __attribute__((packed)) {
                uint32_t size;
                off_t privateBytes;
                uint64_t cloneID;
            } result;
            if (lstat(disk, &st) || !S_ISREG(st.st_mode) ||
                getattrlist(disk, &attrs, &result, sizeof result,
                            FSOPT_ATTR_CMN_EXTENDED | FSOPT_NOFOLLOW) ||
                result.size != sizeof result)
                fail(@"Cannot inspect APFS disk");
            printf("{\"logical_bytes\":%lld,\"private_bytes\":%lld,\"clone_id\":\"%llu\"}\n",
                   st.st_size, result.privateBytes, result.cloneID);
            return 0;
        }
        if (argc == 5 && !strcmp(argv[1], "fork")) {
            NSString *source = base;
            base = @(argv[3]);
            cloneTemplate(source);
            VZMacMachineIdentifier *identity = [[VZMacMachineIdentifier alloc] init];
            if (![identity.dataRepresentation writeToURL:file(@"identity")
                                                 options:NSDataWritingWithoutOverwriting error:NULL])
                fail(@"Cannot save new identity");
            publishTemplate(@(argv[4]), NO);
            return 0;
        }
        if (argc == 4 && !strcmp(argv[1], "stage")) {
            NSString *source = base;
            base = @(argv[3]);
            cloneTemplate(source);
            if (clonefile([source stringByAppendingPathComponent:@"identity"].fileSystemRepresentation,
                          file(@"identity").fileSystemRepresentation, CLONE_NOFOLLOW))
                fail(@"Cannot clone template identity");
            return 0;
        }
        // Run only after the VM process has exited and closed its disk attachments.
        if (argc == 4 && (!strcmp(argv[1], "publish") || !strcmp(argv[1], "swap"))) {
            if (unlink(file(@".complete").fileSystemRepresentation))
                fail(@"Installer did not finish or setup did not shut down cleanly");
            publishTemplate(@(argv[3]), !strcmp(argv[1], "swap"));
            return 0;
        }
        if (argc == 4 && !strcmp(argv[1], "install")) {
            alarm(7200);
            NSURL *url = [NSURL fileURLWithPath:@(argv[3])];
            [VZMacOSRestoreImage
                      loadFileURL:url
                completionHandler:^(VZMacOSRestoreImage *image, NSError *err) {
                  dispatch_async(dispatch_get_main_queue(), ^{
                    check(err);
                    boot(url, nil, image.mostFeaturefulSupportedConfiguration.hardwareModel);
                  });
                }];
        } else if ((argc == 4 || argc == 5) && !strcmp(argv[1], "setup")) {
            setup = YES;
            if (argc == 5)
                extra = [NSURL fileURLWithPath:@(argv[4])];
            [NSApplication sharedApplication];
            [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
            boot(nil, [NSURL fileURLWithPath:@(argv[3])], nil);
            [NSApp run];
        } else if (argc == 8 && !strcmp(argv[1], "job")) {
            NSString *source = base;
            base = @(argv[3]);
            cloneTemplate(source);
            jobArgs = argv + 4;
            boot(nil, nil, nil);
        } else
            return 2;
        dispatch_main();
    }
}
