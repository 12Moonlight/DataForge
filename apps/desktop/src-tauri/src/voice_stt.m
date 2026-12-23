#import <AVFoundation/AVFoundation.h>
#import <Speech/Speech.h>
#include <stdatomic.h>
#include <stdbool.h>

typedef void (*df_voice_cb)(const char *kind, const char *text, void *ctx);

int df_voice_mic_status(void) {
    switch ([AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeAudio]) {
        case AVAuthorizationStatusNotDetermined: return 0;
        case AVAuthorizationStatusRestricted: return 1;
        case AVAuthorizationStatusDenied: return 2;
        case AVAuthorizationStatusAuthorized: return 3;
        default: return -1;
    }
}

int df_voice_mic_has_input(void) {
    return [AVCaptureDevice defaultDeviceWithMediaType:AVMediaTypeAudio] != nil;
}

void df_voice_mic_request_access(void) {
    dispatch_async(dispatch_get_main_queue(), ^{
        if (df_voice_mic_status() == 0) {
            [AVCaptureDevice requestAccessForMediaType:AVMediaTypeAudio completionHandler:^(BOOL granted) {}];
        }
    });
}

static atomic_bool busy;
// All other state belongs to the main queue.
static uint64_t generation;
static df_voice_cb callback;
static void *context;
static AVAudioEngine *engine;
static SFSpeechRecognizer *recognizer;
static SFSpeechAudioBufferRecognitionRequest *request;
static SFSpeechRecognitionTask *task;
static BOOL tapped;

static void finish(const char *kind, NSString *text, BOOL cancel) {
    if (!callback) return;
    generation++;
    [engine stop];
    if (tapped) [engine.inputNode removeTapOnBus:0];
    tapped = NO;
    [request endAudio];
    if (cancel) [task cancel];
    task = nil;
    request = nil;
    engine = nil;
    recognizer = nil;
    df_voice_cb emit = callback;
    void *ctx = context;
    callback = NULL;
    context = NULL;
    atomic_store(&busy, false);
    emit(kind, text.UTF8String ?: "", ctx);
}

static void fail(NSString *message) {
    finish("error", message, YES);
}

static void listenForSpeech(uint64_t session, NSString *locale) {
    @try {
        recognizer = [[SFSpeechRecognizer alloc] initWithLocale:[NSLocale localeWithLocaleIdentifier:locale]];
        if (!recognizer.isAvailable) {
            fail(@"Speech recognition is unavailable for this language.");
            return;
        }
        engine = [AVAudioEngine new];
        AVAudioInputNode *input = engine.inputNode;
        AVAudioFormat *format = [input outputFormatForBus:0];
        if (!(format.sampleRate > 0 && format.channelCount > 0)) {
            fail(@"No working microphone input. Check Sound settings.");
            return;
        }
        SFSpeechAudioBufferRecognitionRequest *audio = [SFSpeechAudioBufferRecognitionRequest new];
        request = audio;
        audio.shouldReportPartialResults = YES;
        task = [recognizer recognitionTaskWithRequest:audio resultHandler:^(SFSpeechRecognitionResult *result, NSError *error) {
            dispatch_async(dispatch_get_main_queue(), ^{
                if (generation != session) return;
                NSString *text = result.bestTranscription.formattedString;
                if (result.isFinal) finish("final", text, NO);
                else if (error) fail(error.localizedDescription);
                else if (text) callback("partial", text.UTF8String, context);
            });
        }];
        if (!task) {
            fail(@"Could not start speech recognition.");
            return;
        }
        [input installTapOnBus:0 bufferSize:1024 format:format block:^(AVAudioPCMBuffer *buffer, AVAudioTime *when) {
            [audio appendAudioPCMBuffer:buffer];
        }];
        tapped = YES;
        NSError *error = nil;
        if (![engine startAndReturnError:&error]) {
            fail(error.localizedDescription ?: @"Could not start microphone.");
            return;
        }
        callback("listening", "", context);
    } @catch (NSException *exception) {
        fail(exception.reason ?: @"Microphone input failed.");
    }
}

int df_voice_start(const char *locale, df_voice_cb cb, void *ctx) {
    if (!cb || atomic_exchange(&busy, true)) return 1;
    NSString *language = locale && *locale ? [NSString stringWithUTF8String:locale] : @"vi-VN";
    dispatch_async(dispatch_get_main_queue(), ^{
        uint64_t session = ++generation;
        callback = cb;
        context = ctx;
        [AVCaptureDevice requestAccessForMediaType:AVMediaTypeAudio completionHandler:^(BOOL granted) {
            dispatch_async(dispatch_get_main_queue(), ^{
                if (session != generation) return;
                if (!granted) {
                    fail(@"Allow Microphone access for DataForge in System Settings > Privacy & Security > Microphone.");
                    return;
                }
                [SFSpeechRecognizer requestAuthorization:^(SFSpeechRecognizerAuthorizationStatus status) {
                    dispatch_async(dispatch_get_main_queue(), ^{
                        if (session != generation) return;
                        if (status != SFSpeechRecognizerAuthorizationStatusAuthorized) {
                            fail(@"Allow Speech Recognition for DataForge in System Settings > Privacy & Security > Speech Recognition.");
                        } else {
                            listenForSpeech(session, language);
                        }
                    });
                }];
            });
        }];
    });
    return 0;
}

void df_voice_stop(void) {
    if (NSThread.isMainThread && callback) finish("stopped", @"", NO);
    else dispatch_async(dispatch_get_main_queue(), ^{ finish("stopped", @"", NO); });
}

void df_voice_cancel(void) {
    if (NSThread.isMainThread && callback) finish("cancelled", @"", YES);
    else dispatch_async(dispatch_get_main_queue(), ^{ finish("cancelled", @"", YES); });
}
