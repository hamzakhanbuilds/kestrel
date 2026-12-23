//! Where the bot lives.  Defaults match the usual install; `settings.json` (or `KESTREL_DESK_SETTINGS`) overrides them.

use std::path::PathBuf;

#[derive(serde::Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
struct File {
    launcher: Option<String>,
    bot_dir: Option<String>,
    data_dir: Option<String>,
    port: Option<u16>,
}

#[derive(Clone)]
pub struct Settings {
    pub launcher: PathBuf,
    pub bot_dir: PathBuf,
    pub data_dir: PathBuf,
    pub port: u16,
    pub state_dir: PathBuf,
    pub log_file: PathBuf,
}

pub fn home() -> PathBuf {
    PathBuf::from(std::env::var_os("HOME").unwrap_or_default())
}

fn expand(path: &str) -> PathBuf {
    match path.strip_prefix("~/") {
        Some(rest) => home().join(rest),
        None => PathBuf::from(path),
    }
}

impl Settings {
    pub fn load() -> Result<Self, String> {
        let default_state = home().join("Library/Application Support/app.kestrel.desk.mac");
        let (path, state_dir) = match std::env::var_os("KESTREL_DESK_SETTINGS") {
            Some(p) => {
                let p = PathBuf::from(p);
                let dir = p.parent().map(PathBuf::from).unwrap_or_default();
                (p, dir)
            }
            None => (default_state.join("settings.json"), default_state),
        };
        let file: File = match std::fs::read_to_string(&path) {
            Ok(text) => serde_json::from_str(&text)
                .map_err(|e| format!("{} is not valid: {e}", path.display()))?,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => File::default(),
            Err(e) => return Err(format!("cannot read {}: {e}", path.display())),
        };
        let bot_dir = expand(file.bot_dir.as_deref().unwrap_or("~/dev/work"));
        let port = file.port.or_else(|| config_value(&bot_dir, Some("dashboard"), "port")?.parse().ok());
        Ok(Settings {
            launcher: expand(file.launcher.as_deref().unwrap_or("~/.local/bin/kestrel")),
            data_dir: expand(file.data_dir.as_deref().unwrap_or("~/Kestrel/data")),
            port: port.unwrap_or(8443),
            log_file: home().join("Library/Logs/Kestrel Desk/bot.log"),
            bot_dir,
            state_dir,
        })
    }

    pub fn origin(&self) -> String {
        format!("https://127.0.0.1:{}", self.port)
    }

    pub fn cert(&self) -> PathBuf {
        self.data_dir.join("tls/dashboard.crt")
    }
}

/// One plain `key: value` from `config.yaml`, at the top level or inside one section.
pub fn config_value(bot_dir: &std::path::Path, section: Option<&str>, key: &str) -> Option<String> {
    let text = std::fs::read_to_string(bot_dir.join("config.yaml")).ok()?;
    let mut inside = section.is_none();
    for line in text.lines() {
        let body = line.split(" #").next().unwrap_or("").trim_end();
        if body.is_empty() || body.starts_with('#') {
            continue;
        }
        let nested = body.starts_with(' ');
        if let Some(section) = section {
            if !nested {
                inside = body == format!("{section}:");
                continue;
            }
        } else if nested {
            continue;
        }
        if let (true, Some((k, v))) = (inside, body.trim_start().split_once(':')) {
            if k == key {
                return Some(v.trim().trim_matches(['"', '\'']).to_string());
            }
        }
    }
    None
}
