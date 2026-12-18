// Karaoke Studio.app: starts scripts/karaoke_gui.py from the source folder with uv.
//
// It is a real (native) app so that macOS attributes the Screen Recording,
// Microphone, Camera and Automation permissions to "Karaoke Studio". It has no
// Dock icon of its own; the studio window it starts has one. It stays alive as
// long as the studio does, and opening the app again brings that window back.
//
// Built by install_app.sh, which defines REPO as the source folder.
#import <Cocoa/Cocoa.h>
#import <sys/sysctl.h>

static pid_t parentOf(pid_t pid) {
    struct kinfo_proc info;
    size_t size = sizeof info;
    int mib[] = {CTL_KERN, KERN_PROC, KERN_PROC_PID, pid};
    if (sysctl(mib, 4, &info, &size, NULL, 0) || size == 0) return 0;
    return info.kp_eproc.e_ppid;
}

@interface Launcher : NSObject <NSApplicationDelegate>
@property NSTask *task;
@end

@implementation Launcher

- (void)fail:(NSString *)why {
    NSAlert *alert = [NSAlert new];
    alert.messageText = @"Karaoke Studio could not start";
    alert.informativeText = why;
    [NSApp activateIgnoringOtherApps:YES];
    [alert runModal];
    exit(1);
}

- (void)applicationDidFinishLaunching:(NSNotification *)note {
    NSFileManager *fm = NSFileManager.defaultManager;
    NSString *repo = @REPO;
    NSString *script = [repo stringByAppendingPathComponent:@"scripts/karaoke_gui.py"];
    if (![fm fileExistsAtPath:script])
        [self fail:[NSString stringWithFormat:@"%@ is missing. If you moved the "
                    "folder, run install_app.sh again from its new place.", script]];
    NSString *uv = nil;
    for (NSString *p in @[@"/opt/homebrew/bin/uv", @"/usr/local/bin/uv",
                          @"~/.local/bin/uv".stringByExpandingTildeInPath])
        if (!uv && [fm isExecutableFileAtPath:p]) uv = p;
    if (!uv) [self fail:@"uv was not found. Install it with: brew install uv"];

    NSString *log = @"~/Library/Logs/Karaoke Studio.log".stringByExpandingTildeInPath;
    [fm createFileAtPath:log contents:nil attributes:nil];
    NSFileHandle *out = [NSFileHandle fileHandleForWritingAtPath:log];

    self.task = [NSTask new];
    self.task.executableURL = [NSURL fileURLWithPath:uv];
    self.task.arguments = @[@"run", @"--script", script];
    self.task.currentDirectoryURL = [NSURL fileURLWithPath:repo];
    if (out) self.task.standardOutput = self.task.standardError = out;
    __weak Launcher *me = self;
    self.task.terminationHandler = ^(NSTask *t) {
        dispatch_async(dispatch_get_main_queue(), ^{
            if (t.terminationReason == NSTaskTerminationReasonExit && t.terminationStatus)
                [me fail:[@"Details are in " stringByAppendingString:log]];
            exit(0);
        });
    };
    NSError *error = nil;
    if (![self.task launchAndReturnError:&error]) [self fail:error.localizedDescription];
}

// Opened again while running: bring the studio's window to the front.
- (BOOL)applicationShouldHandleReopen:(NSApplication *)app hasVisibleWindows:(BOOL)v {
    for (NSRunningApplication *a in NSWorkspace.sharedWorkspace.runningApplications) {
        pid_t pid = a.processIdentifier;
        if (pid == self.task.processIdentifier
            || parentOf(pid) == self.task.processIdentifier)
            [a activateWithOptions:NSApplicationActivateAllWindows];
    }
    return NO;
}
@end

int main(void) {
    @autoreleasepool {
        static Launcher *launcher;
        launcher = [Launcher new];
        NSApplication.sharedApplication.delegate = launcher;
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        [NSApp run];
    }
}
