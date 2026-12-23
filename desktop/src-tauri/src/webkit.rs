//! Two things Tauri's web view does not do on macOS, added to its delegates:
//! trust the bot's own self-signed certificate (that exact certificate, on 127.0.0.1 and the bot's port, nothing else),
//! and show the page's `prompt()` box, which the main dashboard uses.

use base64::Engine as _;
use objc2::runtime::{AnyClass, AnyObject, Imp, Sel};
use objc2::{class, ffi, msg_send, sel};
use std::ffi::{c_char, c_void, CStr, CString};
use std::path::PathBuf;
use std::sync::OnceLock;

struct Pin {
    cert_file: PathBuf,
    port: isize,
}

static PIN: OnceLock<Pin> = OnceLock::new();

#[link(name = "Security", kind = "framework")]
extern "C" {
    fn SecTrustCopyCertificateChain(trust: *const c_void) -> *mut AnyObject;
    fn SecCertificateCopyData(certificate: *const c_void) -> *mut AnyObject;
}

const USE_CREDENTIAL: isize = 0;
const DEFAULT_HANDLING: isize = 1;
const CANCEL: isize = 2;

unsafe fn text(value: *mut AnyObject) -> String {
    if value.is_null() {
        return String::new();
    }
    let bytes: *const c_char = msg_send![value, UTF8String];
    CStr::from_ptr(bytes).to_string_lossy().into_owned()
}

unsafe fn ns_string(value: &str) -> *mut AnyObject {
    let c = CString::new(value.replace('\0', "")).unwrap_or_default();
    msg_send![class!(NSString), stringWithUTF8String: c.as_ptr()]
}

/// The DER bytes of the certificate in a PEM file.  Read each time: the bot replaces it when it expires.
fn pinned_der(path: &std::path::Path) -> Option<Vec<u8>> {
    let pem = std::fs::read_to_string(path).ok()?;
    let body: String = pem
        .lines()
        .skip_while(|l| !l.contains("BEGIN CERTIFICATE"))
        .skip(1)
        .take_while(|l| !l.contains("END CERTIFICATE"))
        .collect();
    base64::engine::general_purpose::STANDARD.decode(body).ok()
}

unsafe fn served_der(trust: *const c_void) -> Option<Vec<u8>> {
    let chain = SecTrustCopyCertificateChain(trust);
    if chain.is_null() {
        return None;
    }
    let leaf: *mut AnyObject = msg_send![chain, firstObject];
    let data = SecCertificateCopyData(leaf as *const c_void);
    let bytes = (!data.is_null()).then(|| {
        let pointer: *const c_void = msg_send![data, bytes];
        let length: usize = msg_send![data, length];
        std::slice::from_raw_parts(pointer as *const u8, length).to_vec()
    });
    let _: () = msg_send![chain, release];
    if !data.is_null() {
        let _: () = msg_send![data, release];
    }
    bytes
}

unsafe extern "C-unwind" fn challenge(
    _this: *mut AnyObject,
    _cmd: Sel,
    _webview: *mut AnyObject,
    challenge: *mut AnyObject,
    handler: &block2::Block<dyn Fn(isize, *mut AnyObject)>,
) {
    let space: *mut AnyObject = msg_send![challenge, protectionSpace];
    let method: *mut AnyObject = msg_send![space, authenticationMethod];
    if text(method) != "NSURLAuthenticationMethodServerTrust" {
        handler.call((DEFAULT_HANDLING, std::ptr::null_mut()));
        return;
    }
    let host: *mut AnyObject = msg_send![space, host];
    let port: isize = msg_send![space, port];
    let trust: *const c_void = msg_send![space, serverTrust];
    let ours = PIN.get().is_some_and(|pin| {
        text(host) == "127.0.0.1"
            && port == pin.port
            && matches!((pinned_der(&pin.cert_file), served_der(trust)), (Some(a), Some(b)) if a == b)
    });
    if ours {
        let credential: *mut AnyObject = msg_send![class!(NSURLCredential), credentialForTrust: trust];
        handler.call((USE_CREDENTIAL, credential));
    } else {
        handler.call((CANCEL, std::ptr::null_mut()));
    }
}

unsafe extern "C-unwind" fn prompt(
    _this: *mut AnyObject,
    _cmd: Sel,
    _webview: *mut AnyObject,
    question: *mut AnyObject,
    default_text: *mut AnyObject,
    _frame: *mut AnyObject,
    handler: &block2::Block<dyn Fn(*mut AnyObject)>,
) {
    #[repr(C)]
    #[derive(Clone, Copy)]
    struct Rect {
        x: f64,
        y: f64,
        w: f64,
        h: f64,
    }
    unsafe impl objc2::Encode for Rect {
        const ENCODING: objc2::Encoding = objc2::Encoding::Struct(
            "CGRect",
            &[
                objc2::Encoding::Struct("CGPoint", &[f64::ENCODING, f64::ENCODING]),
                objc2::Encoding::Struct("CGSize", &[f64::ENCODING, f64::ENCODING]),
            ],
        );
    }
    let alert: *mut AnyObject = msg_send![class!(NSAlert), new];
    let _: () = msg_send![alert, setMessageText: question];
    let _: *mut AnyObject = msg_send![alert, addButtonWithTitle: ns_string("OK")];
    let _: *mut AnyObject = msg_send![alert, addButtonWithTitle: ns_string("Cancel")];
    let field: *mut AnyObject = msg_send![class!(NSTextField), alloc];
    let field: *mut AnyObject = msg_send![field, initWithFrame: Rect { x: 0.0, y: 0.0, w: 280.0, h: 24.0 }];
    if !default_text.is_null() {
        let _: () = msg_send![field, setStringValue: default_text];
    }
    let _: () = msg_send![alert, setAccessoryView: field];
    let answer: isize = msg_send![alert, runModal];
    let value: *mut AnyObject = if answer == 1000 {
        msg_send![field, stringValue]
    } else {
        std::ptr::null_mut()
    };
    handler.call((value,));
    let _: () = msg_send![field, release];
    let _: () = msg_send![alert, release];
}

unsafe fn add(delegate: *mut AnyObject, selector: Sel, imp: Imp, types: &CStr) {
    let class: &AnyClass = (*delegate).class();
    ffi::class_addMethod(class as *const AnyClass as *mut AnyClass, selector, imp, types.as_ptr());
}

/// Call once on the main thread with the `WKWebView`, before it loads anything from the bot.
pub unsafe fn install(webview: *mut c_void, cert_file: PathBuf, port: u16) {
    let _ = PIN.set(Pin { cert_file, port: port as isize });
    let webview = webview as *mut AnyObject;
    let navigation: *mut AnyObject = msg_send![webview, navigationDelegate];
    let ui: *mut AnyObject = msg_send![webview, UIDelegate];
    if !navigation.is_null() {
        let imp: Imp = std::mem::transmute(challenge as *const c_void);
        add(navigation, sel!(webView:didReceiveAuthenticationChallenge:completionHandler:), imp, c"v@:@@@?");
        // WebKit notes which methods a delegate has when it is set, so set it again.
        let none: *mut AnyObject = std::ptr::null_mut();
        let _: () = msg_send![webview, setNavigationDelegate: none];
        let _: () = msg_send![webview, setNavigationDelegate: navigation];
    }
    if !ui.is_null() {
        let imp: Imp = std::mem::transmute(prompt as *const c_void);
        add(
            ui,
            sel!(webView:runJavaScriptTextInputPanelWithPrompt:defaultText:initiatedByFrame:completionHandler:),
            imp,
            c"v@:@@@@@?",
        );
        let none: *mut AnyObject = std::ptr::null_mut();
        let _: () = msg_send![webview, setUIDelegate: none];
        let _: () = msg_send![webview, setUIDelegate: ui];
    }
}
