//! Finding, starting and stopping the bot.  The app is a window onto the bot: it never runs a second one and never a live one.

use crate::settings::{config_value, Settings};
use std::io::{BufRead, BufReader, Write};
use std::net::{SocketAddr, TcpStream};
use std::os::unix::net::UnixStream;
use std::os::unix::process::CommandExt;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

pub enum State {
    /// The bot answered on its control socket, in this mode.
    Running(String),
    /// Nothing is listening.
    Stopped,
    /// Something is there but it is not clearly this bot: starting another would be unsafe.
    Unclear(String),
}

pub fn state(s: &Settings) -> State {
    let socket = s.data_dir.join("control.sock");
    if let Ok(mut stream) = UnixStream::connect(&socket) {
        let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
        let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));
        let mut reply = String::new();
        let asked = stream.write_all(b"{\"op\":\"status\",\"args\":{},\"source\":\"cli\"}\n");
        if asked.is_ok() && BufReader::new(stream).read_line(&mut reply).is_ok() && !reply.is_empty() {
            let value: serde_json::Value = serde_json::from_str(&reply).unwrap_or_default();
            let mode = value["result"]["mode"].as_str().unwrap_or("unknown");
            return State::Running(mode.to_string());
        }
        return State::Unclear("A bot accepted the connection but did not answer.".into());
    }
    let address = SocketAddr::from(([127, 0, 0, 1], s.port));
    if TcpStream::connect_timeout(&address, Duration::from_secs(1)).is_ok() {
        return State::Unclear(format!(
            "Something is already using port {}, but it did not answer as your bot.",
            s.port
        ));
    }
    State::Stopped
}

/// The status code the bot's dashboard gives for `path`, trusting only the bot's own certificate.
pub fn http_status(s: &Settings, path: &str) -> Option<u16> {
    let out = Command::new("/usr/bin/curl")
        .args(["-q", "--silent", "--noproxy", "*", "--max-time", "4", "--output", "/dev/null", "--write-out", "%{http_code}", "--cacert"])
        .arg(s.cert())
        .arg(format!("{}{path}", s.origin()))
        .output()
        .ok()?;
    String::from_utf8_lossy(&out.stdout).trim().parse().ok().filter(|c| *c != 0)
}

/// The mode a bot started now would run in: the saved mode wins over `config.yaml`, and the shipped default is live.
fn next_mode(s: &Settings) -> Result<String, String> {
    let saved = s.data_dir.join("mode.json");
    match std::fs::read_to_string(&saved) {
        Ok(text) => serde_json::from_str::<serde_json::Value>(&text)
            .ok()
            .and_then(|v| v["mode"].as_str().map(str::to_string))
            .ok_or_else(|| format!("{} cannot be read.", saved.display())),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            Ok(config_value(&s.bot_dir, None, "mode").unwrap_or_else(|| "live".into()))
        }
        Err(e) => Err(format!("{} cannot be read: {e}", saved.display())),
    }
}

fn pid_file(s: &Settings) -> std::path::PathBuf {
    s.state_dir.join("bot.pid")
}

fn started_at(pid: i32) -> Option<String> {
    let out = Command::new("/bin/ps").args(["-o", "lstart=", "-p", &pid.to_string()]).output().ok()?;
    let text = String::from_utf8_lossy(&out.stdout).trim().to_string();
    (!text.is_empty()).then_some(text)
}

/// The process this app started, if it is still that same process.
pub fn own_pid(s: &Settings) -> Option<i32> {
    let text = std::fs::read_to_string(pid_file(s)).ok()?;
    let (pid, start) = text.split_once('\n')?;
    let pid: i32 = pid.parse().ok()?;
    (pid > 1 && started_at(pid)? == start.trim()).then_some(pid)
}

/// Start a paper bot in its own process group, so that closing this app does not stop it.
pub fn start(s: &Settings) -> Result<(), String> {
    match state(s) {
        State::Running(_) => return Err("The bot is already running.".into()),
        State::Unclear(why) => return Err(why),
        State::Stopped => {}
    }
    if own_pid(s).is_some() {
        return Err("The bot this app started is still starting up or shutting down. Wait a moment.".into());
    }
    let mode = next_mode(s)?;
    if mode != "paper" {
        return Err(format!(
            "Kestrel's saved mode is {}. This app only starts paper bots. Start it the way you usually do; the app will show it.",
            mode.to_uppercase()
        ));
    }
    let log_dir = s.log_file.parent().ok_or("no log folder")?;
    std::fs::create_dir_all(log_dir).map_err(|e| e.to_string())?;
    std::fs::create_dir_all(&s.state_dir).map_err(|e| e.to_string())?;
    let log = std::fs::OpenOptions::new().create(true).append(true).open(&s.log_file).map_err(|e| e.to_string())?;
    let errors = log.try_clone().map_err(|e| e.to_string())?;
    // Apps opened from Finder get a very short PATH; the bot's optional Claude Code brain is found through it.
    let path = format!(
        "{}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        crate::settings::home().join(".local/bin").display()
    );
    let mut child = Command::new(&s.launcher)
        .arg("run")
        .env("BOT__MODE", "paper")
        .env("PATH", path)
        .stdin(Stdio::null())
        .stdout(log)
        .stderr(errors)
        .process_group(0)
        .spawn()
        .map_err(|e| format!("could not run {}: {e}", s.launcher.display()))?;
    let pid = child.id() as i32;
    let start = started_at(pid).unwrap_or_default();
    std::fs::write(pid_file(s), format!("{pid}\n{start}")).map_err(|e| e.to_string())?;
    std::thread::spawn(move || child.wait());
    Ok(())
}

/// Ask the bot this app started to shut down cleanly (SIGTERM) and wait for it.
pub fn stop(s: &Settings) -> Result<(), String> {
    let pid = own_pid(s).ok_or("This app did not start that bot, so it will not stop it.")?;
    // SAFETY: a plain signal to a process id checked just above.
    if unsafe { libc::kill(pid, libc::SIGTERM) } != 0 {
        return Err("The bot could not be signalled.".into());
    }
    let until = Instant::now() + Duration::from_secs(30);
    while Instant::now() < until {
        if own_pid(s).is_none() {
            let _ = std::fs::remove_file(pid_file(s));
            return Ok(());
        }
        std::thread::sleep(Duration::from_millis(300));
    }
    Err("The bot has not stopped after 30 seconds. It may still be running.".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;
    use std::os::unix::net::UnixListener;

    fn rig(name: &str, config: &str) -> Settings {
        // Short on purpose: a Unix socket path is limited to about 100 bytes.
        let root = std::path::PathBuf::from(format!("/tmp/kd-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(root.join("data")).unwrap();
        std::fs::write(root.join("config.yaml"), config).unwrap();
        let launcher = root.join("bot.sh");
        std::fs::write(&launcher, "#!/bin/sh\nexec /bin/sleep 60\n").unwrap();
        std::fs::set_permissions(&launcher, std::fs::Permissions::from_mode(0o700)).unwrap();
        Settings {
            launcher,
            bot_dir: root.clone(),
            data_dir: root.join("data"),
            port: 1,
            state_dir: root.join("state"),
            log_file: root.join("bot.log"),
        }
    }

    #[test]
    fn starts_one_paper_bot_and_stops_only_that_one() {
        let s = rig("start", "mode: paper\n");
        start(&s).unwrap();
        assert!(own_pid(&s).is_some());
        assert!(start(&s).is_err(), "a second copy must be refused");
        stop(&s).unwrap();
        assert!(own_pid(&s).is_none());
        assert!(stop(&s).is_err(), "nothing of ours is left to stop");
    }

    #[test]
    fn never_starts_a_live_bot() {
        let s = rig("live", "brokers: []\n"); // no mode written: the bot's default is live
        assert!(start(&s).is_err());
        let s = rig("saved", "mode: paper\n");
        std::fs::write(s.data_dir.join("mode.json"), "{\"mode\":\"live\"}").unwrap();
        assert!(start(&s).is_err(), "the saved mode wins over config.yaml");
        std::fs::write(s.data_dir.join("mode.json"), "not json").unwrap();
        assert!(start(&s).is_err());
    }

    #[test]
    fn sees_a_running_bot_and_does_not_start_another() {
        let s = rig("running", "mode: paper\n");
        let listener = UnixListener::bind(s.data_dir.join("control.sock")).unwrap();
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let mut stream = stream.unwrap();
                let mut line = String::new();
                BufReader::new(stream.try_clone().unwrap()).read_line(&mut line).unwrap();
                stream.write_all(b"{\"ok\":true,\"result\":{\"mode\":\"live\"}}\n").unwrap();
            }
        });
        assert!(matches!(state(&s), State::Running(mode) if mode == "live"));
        assert!(start(&s).is_err());
        assert!(own_pid(&s).is_none());
    }
}
