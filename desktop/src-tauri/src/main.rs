#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod bot;
mod settings;
mod webkit;

use settings::Settings;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::Duration;
use tauri::menu::{AboutMetadata, Menu, MenuItem, PredefinedMenuItem, Submenu};
use tauri::webview::{DownloadEvent, WebviewWindowBuilder};
use tauri::{AppHandle, Manager, WebviewUrl, WindowEvent};
use tauri_plugin_dialog::{DialogExt, MessageDialogBuilder, MessageDialogButtons, MessageDialogKind, MessageDialogResult};

const DESK: &str = "/hamza";
const DASHBOARD: &str = "/";

/// One start, stop or quit question at a time.
static BUSY: AtomicBool = AtomicBool::new(false);
static QUITTING: AtomicBool = AtomicBool::new(false);
/// Counts the screens asked for, so that only the newest one keeps being retried.
static ASKED: AtomicU64 = AtomicU64::new(0);

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.unminimize();
                let _ = window.set_focus();
            }
        }))
        .plugin(tauri_plugin_dialog::init())
        .setup(|app| {
            let handle = app.handle().clone();
            let settings = match Settings::load() {
                Ok(s) => s,
                Err(why) => return Err(why.into()),
            };
            app.manage(settings.clone());
            app.set_menu(menu(&handle)?)?;
            window(&handle, &settings)?;
            let handle = handle.clone();
            std::thread::spawn(move || open(&handle, DESK));
            Ok(())
        })
        .on_menu_event(|app, event| {
            let app = app.clone();
            let id = event.id().0.clone();
            std::thread::spawn(move || match id.as_str() {
                "desk" => open(&app, DESK),
                "dashboard" => open(&app, DASHBOARD),
                "start" => ask_start(&app),
                "stop" => ask_stop(&app),
                "status" => say_status(&app),
                "quit" => ask_quit(&app),
                _ => {}
            });
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                if !QUITTING.load(Ordering::SeqCst) {
                    api.prevent_close();
                    let app = window.app_handle().clone();
                    std::thread::spawn(move || ask_quit(&app));
                }
            }
        })
        .run(tauri::generate_context!())
        .expect("Kestrel Desk could not start");
}

fn menu(app: &AppHandle) -> tauri::Result<Menu<tauri::Wry>> {
    let item = |id: &str, label: &str, key: Option<&str>| MenuItem::with_id(app, id, label, true, key);
    Menu::with_items(
        app,
        &[
            &Submenu::with_items(app, "Kestrel Desk", true, &[
                &PredefinedMenuItem::about(app, None, Some(AboutMetadata::default()))?,
                &PredefinedMenuItem::separator(app)?,
                &PredefinedMenuItem::hide(app, None)?,
                // Not the standard Quit item: that one ends the app without asking about the bot.
                &item("quit", "Quit Kestrel Desk", Some("Cmd+Q"))?,
            ])?,
            &Submenu::with_items(app, "Edit", true, &[
                &PredefinedMenuItem::undo(app, None)?,
                &PredefinedMenuItem::redo(app, None)?,
                &PredefinedMenuItem::separator(app)?,
                &PredefinedMenuItem::cut(app, None)?,
                &PredefinedMenuItem::copy(app, None)?,
                &PredefinedMenuItem::paste(app, None)?,
                &PredefinedMenuItem::select_all(app, None)?,
            ])?,
            &Submenu::with_items(app, "View", true, &[
                &item("desk", "Desk", Some("Cmd+1"))?,
                &item("dashboard", "Dashboard & Settings", Some("Cmd+2"))?,
            ])?,
            &Submenu::with_items(app, "Bot", true, &[
                &item("start", "Start Paper Bot…", None)?,
                &item("stop", "Stop Bot…", None)?,
                &item("status", "Bot Status", None)?,
            ])?,
        ],
    )
}

fn window(app: &AppHandle, s: &Settings) -> tauri::Result<()> {
    let origin = s.origin();
    let handle = app.clone();
    let window = WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
        .title("Kestrel Desk")
        .inner_size(1280.0, 840.0)
        .min_inner_size(1000.0, 640.0)
        .theme(Some(tauri::Theme::Dark))
        .on_navigation(move |url| {
            // The Start button on the app's own page.  Elsewhere it does nothing.
            if url.scheme() == "kestrel-desk" {
                let local = handle
                    .get_webview_window("main")
                    .and_then(|w| w.url().ok())
                    .is_some_and(|u| u.scheme() == "tauri");
                if local {
                    let app = handle.clone();
                    std::thread::spawn(move || ask_start(&app));
                }
                return false;
            }
            matches!(url.scheme(), "tauri" | "blob" | "about")
                || url.origin().ascii_serialization() == origin
        })
        .on_download(|_, event| {
            if let DownloadEvent::Requested { destination, .. } = event {
                // Keep exports in Downloads and never write over a file that is already there.
                let name = destination.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_else(|| "kestrel-export".into());
                let folder = settings::home().join("Downloads");
                let mut target = folder.join(&name);
                let mut n = 1;
                while target.exists() {
                    target = folder.join(format!("{n}-{name}"));
                    n += 1;
                }
                *destination = target;
            }
            true
        })
        .build()?;
    let (cert, port) = (s.cert(), s.port);
    window.with_webview(move |webview| {
        // SAFETY: on macOS `inner` is the WKWebView, and this closure runs on the main thread.
        unsafe { webkit::install(webview.inner(), cert, port) }
    })?;
    Ok(())
}

/// Show one of the bot's screens. While it cannot, the app's own page says why and the app keeps trying, so a restarted
/// or busy bot comes back on screen by itself.
fn open(app: &AppHandle, path: &str) {
    let mine = ASKED.fetch_add(1, Ordering::SeqCst) + 1;
    if show(app, path) {
        return;
    }
    // Retried on its own thread: whoever asked (Start, Stop) must not stay waiting.
    let (app, path) = (app.clone(), path.to_string());
    std::thread::spawn(move || loop {
        std::thread::sleep(Duration::from_secs(3));
        if ASKED.load(Ordering::SeqCst) != mine || QUITTING.load(Ordering::SeqCst) || show(&app, &path) {
            break;
        }
    });
}

/// One try at `open`: false when the app's own page is up instead of the screen.
fn show(app: &AppHandle, path: &str) -> bool {
    let s = app.state::<Settings>().inner().clone();
    match bot::state(&s) {
        bot::State::Running(_) => {}
        bot::State::Stopped => {
            let detail = if bot::own_pid(&s).is_some() {
                "The bot is starting up…"
            } else {
                "Nothing is trading. Starting it here runs it in paper mode."
            };
            local(app, "Your bot is not running", detail, bot::own_pid(&s).is_none());
            return false;
        }
        bot::State::Unclear(why) => {
            local(app, "Cannot reach your bot", &why, false);
            return false;
        }
    }
    let mut code = bot::http_status(&s, path);
    for _ in 0..20 {
        // 429: the bot answered that it is busy for the moment.
        if code.is_some_and(|c| c != 429) {
            break;
        }
        std::thread::sleep(Duration::from_millis(500));
        code = bot::http_status(&s, path);
    }
    match code {
        Some(200) => go(app, &s, path),
        Some(404) if path == DESK => {
            go(app, &s, DASHBOARD);
            tell(app, "No desk screen in this install", "The bot that is running is an older Kestrel without the desk screen. The main dashboard is open instead.");
        }
        _ => {
            local(app, "Waiting for your bot…", "The bot is running but its screen is not answering yet. Trying again by itself.", false);
            return false;
        }
    }
    true
}

fn go(app: &AppHandle, s: &Settings, path: &str) {
    if let (Some(window), Ok(url)) = (app.get_webview_window("main"), format!("{}{path}", s.origin()).parse()) {
        let _ = window.navigate(url);
    }
}

fn local(app: &AppHandle, title: &str, detail: &str, can_start: bool) {
    let Some(window) = app.get_webview_window("main") else { return };
    let on_local = window.url().is_ok_and(|u| u.scheme() == "tauri");
    if !on_local {
        if let Ok(url) = "tauri://localhost/index.html".parse() {
            let _ = window.navigate(url);
        }
    }
    let js = |v: &str| serde_json::to_string(v).unwrap_or_default();
    let script = format!(
        "(function f(){{const t=document.getElementById('title');if(!t)return setTimeout(f,50);t.textContent={};document.getElementById('detail').textContent={};document.getElementById('start').style.display={};}})()",
        js(title), js(detail), js(if can_start { "inline-block" } else { "none" })
    );
    // The page may still be loading, so say it more than once.
    for _ in 0..4 {
        std::thread::sleep(Duration::from_millis(250));
        let _ = window.eval(&script);
    }
}

/// A dialog attached to the app's window. Without a parent macOS shows it as a loose system
/// pop-up that can sit apart from the app and name no window.
fn dialog(app: &AppHandle, message: impl Into<String>) -> MessageDialogBuilder<tauri::Wry> {
    let dialog = app.dialog().message(message);
    let Some(window) = app.get_webview_window("main") else { return dialog };
    let _ = window.show();
    let _ = window.unminimize();
    dialog.parent(&window)
}

fn tell(app: &AppHandle, title: &str, message: &str) {
    dialog(app, message).title(title).kind(MessageDialogKind::Info).blocking_show();
}

fn confirm(app: &AppHandle, title: &str, message: &str, yes: &str) -> bool {
    dialog(app, message)
        .title(title)
        .kind(MessageDialogKind::Warning)
        .buttons(MessageDialogButtons::OkCancelCustom(yes.into(), "Cancel".into()))
        .blocking_show()
}

fn once(work: impl FnOnce()) {
    if !BUSY.swap(true, Ordering::SeqCst) {
        work();
        BUSY.store(false, Ordering::SeqCst);
    }
}

fn describe(mode: &str) -> &'static str {
    match mode {
        "live" => "LIVE (real money)",
        "paper" => "paper (no real money)",
        _ => "an unknown mode",
    }
}

fn say_status(app: &AppHandle) {
    let s = app.state::<Settings>().inner().clone();
    let message = match bot::state(&s) {
        bot::State::Running(mode) => format!(
            "The bot is running in {}. {}",
            describe(&mode),
            if bot::own_pid(&s).is_some() { "This app started it." } else { "It was started outside this app." }
        ),
        bot::State::Stopped => "The bot is not running.".into(),
        bot::State::Unclear(why) => why,
    };
    tell(app, "Bot status", &message);
}

fn ask_start(app: &AppHandle) {
    once(|| {
        let s = app.state::<Settings>().inner().clone();
        if !confirm(app, "Start the paper bot?", "It runs on this Mac in paper mode and keeps running if you close this window. The desk starts switched OFF.", "Start") {
            return;
        }
        if let Err(why) = bot::start(&s) {
            return tell(app, "Not started", &why);
        }
        local(app, "Starting your bot…", "This can take up to a minute.", false);
        for _ in 0..90 {
            if matches!(bot::state(&s), bot::State::Running(_)) {
                return open(app, DESK);
            }
            if bot::own_pid(&s).is_none() {
                break;
            }
            std::thread::sleep(Duration::from_secs(1));
        }
        local(app, "The bot did not start", &format!("The reason is at the end of {}", s.log_file.display()), bot::own_pid(&s).is_none());
    });
}

fn ask_stop(app: &AppHandle) {
    once(|| {
        let s = app.state::<Settings>().inner().clone();
        if bot::own_pid(&s).is_none() {
            return tell(app, "Stop bot", "This app did not start a running bot. A bot started elsewhere has to be stopped where it was started.");
        }
        if !confirm(app, "Stop the bot?", STOP_MEANS, "Stop bot") {
            return;
        }
        match bot::stop(&s) {
            Ok(()) => open(app, DESK),
            Err(why) => tell(app, "Stop bot", &why),
        }
    });
}

const STOP_MEANS: &str = "The desk turns off and nothing more is traded. Open positions stay open with their stops at the broker.";

/// Closing the window and quitting are the same question: what happens to a running bot?
fn ask_quit(app: &AppHandle) {
    once(|| {
        let s = app.state::<Settings>().inner().clone();
        let running = match bot::state(&s) {
            bot::State::Running(mode) => Some(describe(&mode).to_string()),
            bot::State::Unclear(_) => Some("an unknown state".into()),
            bot::State::Stopped => bot::own_pid(&s).map(|_| "paper, still starting or stopping".into()),
        };
        let Some(mode) = running else { return quit(app) };
        if bot::own_pid(&s).is_none() {
            let message = format!("Your bot is running in {mode} and was started outside this app. It will keep running after you quit.");
            if confirm(app, "Quit and leave the bot running?", &message, "Quit, keep bot running") {
                quit(app);
            }
            return;
        }
        let keep = "Keep running";
        let stop = "Stop bot";
        let question = format!("Your bot is running in {mode}.\n\nKeep running: it carries on without this window, while this Mac is awake.\nStop bot: {STOP_MEANS}");
        let answer = dialog(app, question)
            .title("Quit Kestrel Desk")
            .kind(MessageDialogKind::Warning)
            .buttons(MessageDialogButtons::YesNoCancelCustom(keep.into(), stop.into(), "Cancel".into()))
            .blocking_show_with_result();
        match answer {
            MessageDialogResult::Custom(choice) if choice == keep => quit(app),
            MessageDialogResult::Yes => quit(app),
            MessageDialogResult::Custom(choice) if choice == stop => stop_and_quit(app, &s),
            MessageDialogResult::No => stop_and_quit(app, &s),
            _ => {}
        }
    });
}

fn stop_and_quit(app: &AppHandle, s: &Settings) {
    match bot::stop(s) {
        Ok(()) => quit(app),
        Err(why) => tell(app, "The bot is still running", &why),
    }
}

fn quit(app: &AppHandle) {
    QUITTING.store(true, Ordering::SeqCst);
    app.exit(0);
}
