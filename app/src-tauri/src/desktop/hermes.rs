//! The managed receiver reaches Hermes through a private Docker exec pipe.
//! Only this host process connects to the user's Hermes API, using the gateway Setup recorded.
use super::{hermes_address, AgentKind, Engine};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Read, Write};
use std::path::Path;
use std::process::Stdio;
use std::time::Duration;

#[derive(Clone, Deserialize, Serialize)]
pub struct Connection {
    /// None is this computer; otherwise a private-network or VPN address.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub host: Option<String>,
    pub port: u16,
    pub key: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub profile_name: Option<String>,
}

#[derive(Debug)]
enum HermesError {
    Rejected(String),
    OutcomeUnknown(String),
}

impl HermesError {
    fn into_message(self) -> String {
        match self {
            Self::Rejected(m) | Self::OutcomeUnknown(m) => m,
        }
    }
}

impl Connection {
    fn send_request(&self, path: &str, chat: Option<&Turn>) -> Result<Value, HermesError> {
        if self.port == 0 || !crate::venice::valid_key(&self.key) {
            return Err(HermesError::Rejected(
                "Enter the Hermes gateway port and its API server key.".into(),
            ));
        }
        let target = hermes_address::target(self.host.as_deref(), self.port)
            .map_err(HermesError::Rejected)?;
        let client = target
            .client(
                Duration::from_secs(3),
                Duration::from_secs(match chat {
                    Some(t) if t.compact => 660,
                    Some(_) => 180,
                    None => 6,
                }),
            )
            .map_err(HermesError::Rejected)?;
        let url = target
            .url(self.profile_name.as_deref(), path)
            .map_err(HermesError::Rejected)?;
        let request = if let Some(turn) = chat.filter(|turn| turn.compact) {
            client.post(url).header("X-Hermes-Session-Id", &turn.session).json(&json!({}))
        } else if let Some(turn) = chat {
            let messages = match turn.system.as_deref().filter(|s| !s.is_empty()) {
                Some(sys) => json!([
                    {"role": "system", "content": sys},
                    {"role": "user", "content": turn.text}
                ]),
                None => json!([{"role": "user", "content": turn.text}]),
            };
            // Always disable tools for A2A contact drafting sessions, even if the container omits the flag.
            let no_tools = turn.disable_tools || turn.session.starts_with("ratspeak-contact-");
            let mut body = json!({"model": turn.model, "stream": false, "messages": messages});
            if no_tools {
                body["tools"] = json!([]);
                body["tool_choice"] = json!("none");
            }
            let mut req = client
                .post(url)
                .header("X-Hermes-Session-Id", &turn.session)
                .header("Idempotency-Key", &turn.turn);
            if let Some(gen) = turn.session_generation {
                req = req.header("X-Hermes-Session-Generation", gen.to_string());
            }
            req.json(&body)
        } else {
            client.get(url)
        };
        let response = request.bearer_auth(&self.key).send().map_err(|err| {
            if chat.is_some() && !err.is_connect() && !err.is_builder() {
                HermesError::OutcomeUnknown(
                    "Hermes timed out or disconnected after receiving the request.".into(),
                )
            } else {
                HermesError::Rejected(target.unreachable())
            }
        })?;
        match response.status().as_u16() {
            200 => (),
            401 | 403 => {
                return Err(HermesError::Rejected(
                    "Hermes declined this API server key.".into(),
                ))
            }
            400 | 404 | 409 | 422 => {
                return Err(HermesError::Rejected(
                    "Hermes could not complete the request. Check the API server and try again."
                        .into(),
                ))
            }
            _ => {
                let message =
                    "Hermes could not complete the request. Check the API server and try again."
                        .to_string();
                return Err(if chat.is_some() {
                    HermesError::OutcomeUnknown(message)
                } else {
                    HermesError::Rejected(message)
                });
            }
        }
        let mut bytes = Vec::new();
        response.take(1_048_577).read_to_end(&mut bytes).map_err(|_| {
            let message = "Incomplete Hermes response.".to_string();
            if chat.is_some() {
                HermesError::OutcomeUnknown(message)
            } else {
                HermesError::Rejected(message)
            }
        })?;
        if bytes.len() > 1_048_576 {
            return Err(HermesError::Rejected("Hermes returned too much data.".into()));
        }
        serde_json::from_slice(&bytes).map_err(|_| {
            let message = "Hermes returned an unreadable response.".to_string();
            if chat.is_some() {
                HermesError::OutcomeUnknown(message)
            } else {
                HermesError::Rejected(message)
            }
        })
    }

    fn request(&self, path: &str, chat: Option<&Turn>) -> Result<Value, String> {
        self.send_request(path, chat)
            .map_err(HermesError::into_message)
    }

    pub fn verify(&self) -> Result<String, String> {
        let target = hermes_address::target(self.host.as_deref(), self.port)?;
        let state = super::hermes_discovery::probe(&target, self.profile_name.as_deref())?;
        match state {
            "ready" | "protected" => (),
            "unsecured" => {
                return Err(
                    "Set API_SERVER_KEY in Hermes and restart its gateway before connecting."
                        .into(),
                )
            }
            "offline" => return Err(target.unreachable()),
            _ => return Err("This port needs a Hermes gateway with the chat API enabled.".into()),
        }
        let caps = self.request("v1/capabilities", None)?;
        if caps["object"] != "hermes.api_server.capabilities"
            || caps["features"]["chat_completions"] != true
        {
            return Err("This port needs a Hermes gateway with the chat API enabled.".into());
        }
        if caps["features"]["session_continuity_header"] != "X-Hermes-Session-Id" {
            return Err(
                "Update Hermes to a version that supports conversation history through its API."
                    .into(),
            );
        }
        if caps["auth"]["required"] != true {
            return Err(
                "Set API_SERVER_KEY in Hermes and restart its gateway before connecting.".into(),
            );
        }
        // Older gateways expose capabilities publicly. Prove the key on a read-only
        // authenticated endpoint when capabilities did not issue a challenge.
        if state == "ready" {
            self.request("v1/toolsets", None)?;
        }
        caps["model"]
            .as_str()
            .filter(|id| !id.is_empty() && id.len() <= 256)
            .map(str::to_owned)
            .ok_or_else(|| "Hermes did not identify its configured agent profile.".into())
    }
}

#[tauri::command]
pub async fn verify_hermes(connection: Connection) -> Result<String, String> {
    tauri::async_runtime::spawn_blocking(move || connection.verify())
        .await
        .map_err(|e| e.to_string())?
}

/// The gateway one Hermes receiver may use. Setup writes it at install; the container never supplies it.
#[derive(Deserialize, Serialize)]
pub(super) struct Gateway {
    #[serde(flatten)]
    pub connection: Connection,
    pub model: String,
}

fn record(dir: &Path, volume: &str) -> std::path::PathBuf {
    dir.join("hermes").join(format!("{volume}.json"))
}

pub(super) fn remember(dir: &Path, volume: &str, gateway: &Gateway) -> Result<(), String> {
    let path = record(dir, volume);
    std::fs::create_dir_all(path.parent().unwrap()).map_err(|_| "Could not save the Hermes connection.")?;
    crate::write_atomic(&path, &serde_json::to_vec(gateway).map_err(|e| e.to_string())?)
}

pub(super) fn forget(dir: &Path, volume: &str) {
    let _ = std::fs::remove_file(record(dir, volume));
}

fn recall(dir: &Path, volume: &str) -> Option<Gateway> {
    serde_json::from_slice(&std::fs::read(record(dir, volume)).ok()?).ok()
}

#[derive(Deserialize)]
struct Turn {
    #[serde(skip)]
    model: String,
    session: String,
    turn: String,
    #[serde(default)]
    compact: bool,
    text: Option<String>,
    #[serde(default)]
    system: Option<String>,
    #[serde(default)]
    disable_tools: bool,
    #[serde(default)]
    session_generation: Option<u64>,
}

fn respond(gateway: &Gateway, line: &[u8]) -> Result<Value, HermesError> {
    let mut turn: Turn = serde_json::from_slice(line)
        .map_err(|_| HermesError::Rejected("Invalid Hermes turn.".into()))?;
    turn.model = gateway.model.clone();
    let (path, field) = if turn.compact {
        let valid_session = turn.session.strip_prefix("ratspeak-").is_some_and(|id|
            id.len() == 32 && id.bytes().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c)));
        if !valid_session || turn.text.is_some() {
            return Err(HermesError::Rejected("Invalid Hermes compression request.".into()));
        }
        ("api/ratspeak/compact", "/reply")
    } else {
        if turn.text.is_none() {
            return Err(HermesError::Rejected("Missing Hermes message.".into()));
        }
        ("v1/chat/completions", "/choices/0/message/content")
    };
    let answer = gateway.connection.send_request(path, Some(&turn))?;
    let reply = answer.pointer(field).and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())
        .ok_or_else(|| HermesError::OutcomeUnknown("Hermes returned an empty reply.".into()))?;
    // Keep the reply inside the 16 KiB LXMF limit even in a JSON message envelope.
    let mut text = String::new();
    let mut encoded = 0;
    for ch in reply.chars() {
        let cost = match ch {
            '\x00'..='\x1f' => 6,
            '"' | '\\' => 2,
            _ => ch.len_utf8(),
        };
        if encoded + cost > 15 * 1024 {
            text.push('…');
            break;
        }
        text.push(ch);
        encoded += cost;
    }
    Ok(json!({"reply": text, "usage":answer["usage"]}))
}

fn serve(engine: &Engine, id: &str, gateway: &Gateway) -> std::io::Result<()> {
    let mut child = engine
        .cmd()
        .args(["exec", "-i", id, "python3", "-m", "ratspeak_pi.hermes"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()?;
    let mut input = child.stdin.take().unwrap();
    let mut output = BufReader::new(child.stdout.take().unwrap());
    let result = forward(gateway, &mut output, &mut input);
    drop(input);
    let _ = child.wait();
    result
}

fn forward(gateway: &Gateway, output: &mut impl BufRead, input: &mut impl Write) -> std::io::Result<()> {
    let mut line = Vec::new();
    loop {
        line.clear();
        let n = (&mut *output)
            .take(256 * 1024)
            .read_until(b'\n', &mut line)?;
        if n == 0 || line.last() != Some(&b'\n') {
            break;
        }
        let answer = match respond(gateway, &line) {
            Ok(value) => value,
            Err(HermesError::OutcomeUnknown(message)) => {
                json!({"error": message, "outcome": "outcome_unknown"})
            }
            Err(HermesError::Rejected(message)) => {
                json!({"error": message, "outcome": "rejected"})
            }
        };
        serde_json::to_writer(&mut *input, &answer)?;
        input.write_all(b"\n")?;
        input.flush()?;
    }
    Ok(())
}

pub(super) fn supervise(dir: &Path) {
    // This worker is independent of LAN discovery. A manual TCP or public hub still works.
    let mut workers = std::collections::HashMap::<String,std::thread::JoinHandle<()>>::new();
    while std::fs::read(dir.join("enabled")).as_deref().ok() != Some(b"no") {
        workers.retain(|_, task| !task.is_finished());
        if let Some(local) = std::fs::read_to_string(dir.join("engine")).ok().and_then(|e| Engine::from_endpoint(e).ok()) {
            for slot in local.installed_slots().unwrap_or_default() {
                let target = local.in_slot(slot);
                if let Ok(Some(obj)) = target.object("container", &slot.container()) {
                    if obj["State"]["Running"] == true && AgentKind::from_labels(&obj["Config"]["Labels"]) == AgentKind::Hermes {
                        if let (Some(id), Some(gateway)) = (obj["Id"].as_str(), recall(dir, &slot.volume())) {
                            workers.entry(id.to_owned()).or_insert_with(|| {
                                let id = id.to_owned();
                                std::thread::spawn(move || { let _ = serve(&target, &id, &gateway); })
                            });
                        }
                    }
                }
            }
        }
        std::thread::sleep(Duration::from_secs(3));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn named_profile_is_used_for_discovery_verification_and_chat() {
        use std::{net::TcpListener, thread};
        let server = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = server.local_addr().unwrap().port();
        let home = tempfile::tempdir().unwrap();
        let profile = home.path().join("profiles/work");
        std::fs::create_dir_all(&profile).unwrap();
        std::fs::write(profile.join("config.yaml"), "{}").unwrap();
        std::fs::write(
            home.path().join("config.yaml"),
            format!("platforms:\n  api_server:\n    port: {port}"),
        )
        .unwrap();
        let worker = thread::spawn(move || {
            let caps = r#"{"object":"hermes.api_server.capabilities","model":"hermes-agent","features":{"chat_completions":true,"session_continuity_header":"X-Hermes-Session-Id"},"auth":{"required":true}}"#;
            let health = r#"{"status":"ok","platform":"hermes-agent"}"#;
            for (verb, path, status, body, authenticated) in [
                ("GET", "v1/capabilities", "401 Unauthorized", "{}", false),
                ("GET", "health", "200 OK", health, false),
                ("GET", "v1/capabilities", "401 Unauthorized", "{}", false),
                ("GET", "health", "200 OK", health, false),
                ("GET", "v1/capabilities", "200 OK", caps, true),
                (
                    "POST",
                    "v1/chat/completions",
                    "200 OK",
                    r#"{"choices":[{"message":{"content":"Hello"}}]}"#,
                    true,
                ),
                ("POST", "api/ratspeak/compact", "200 OK", r#"{"reply":"Native compression"}"#, true),
            ] {
                let (mut stream, _) = server.accept().unwrap();
                let mut reader = BufReader::new(&stream);
                let mut headers = String::new();
                loop {
                    let mut line = String::new();
                    assert!(reader.read_line(&mut line).unwrap() > 0);
                    if line == "\r\n" {
                        break;
                    }
                    headers.push_str(&line);
                }
                assert!(headers.starts_with(&format!("{verb} /p/work/{path} HTTP/1.1\r\n")));
                assert_eq!(
                    headers
                        .to_lowercase()
                        .contains("authorization: bearer fixture"),
                    authenticated
                );
                if verb == "POST" {
                    let len: usize = headers
                        .lines()
                        .find_map(|s| {
                            s.to_lowercase()
                                .strip_prefix("content-length: ")
                                .and_then(|n| n.parse().ok())
                        })
                        .unwrap();
                    let mut body = vec![0; len];
                    reader.read_exact(&mut body).unwrap();
                    if path == "api/ratspeak/compact" {
                        assert!(headers.to_lowercase().contains("x-hermes-session-id: ratspeak-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"));
                        assert_eq!(serde_json::from_slice::<Value>(&body).unwrap(), json!({}));
                    }
                }
                write!(
                    stream,
                    "HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                )
                .unwrap();
            }
        });
        let discovered = tokio::runtime::Runtime::new()
            .unwrap()
            .block_on(super::super::hermes_discovery::discover_hermes(
                Some(profile),
                None,
                None,
                None,
            ))
            .unwrap();
        assert_eq!(discovered["state"], "protected");
        assert_eq!(discovered["port"], port);
        assert_eq!(discovered["profile_name"], "work");
        let connection = Connection {
            host: None,
            port,
            key: "fixture".into(),
            profile_name: Some("work".into()),
        };
        let gateway = Gateway { model: connection.verify().unwrap(), connection };
        // A port or key sent by the container is ignored; the recorded gateway answers.
        let turn = json!({"port": 1, "key": "container-key", "model": "other",
            "session": "test-session", "turn": "test-turn", "text": "Hi"});
        assert_eq!(
            respond(&gateway, &serde_json::to_vec(&turn).unwrap()).unwrap()["reply"],
            "Hello"
        );
        let mut compact = json!({"session": "ratspeak-contact-a", "turn": "fixture", "compact": true});
        assert!(matches!(respond(&gateway, &serde_json::to_vec(&compact).unwrap()), Err(HermesError::Rejected(_))));
        compact["session"] = json!("ratspeak-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");
        assert_eq!(respond(&gateway, &serde_json::to_vec(&compact).unwrap()).unwrap()["reply"], "Native compression");
        worker.join().unwrap();
    }

    #[test]
    fn each_receiver_gets_only_the_gateway_setup_recorded_for_it() {
        let dir = tempfile::tempdir().unwrap();
        let gateway = Gateway {
            connection: Connection { host: None, port: 8642, key: "local-key".into(), profile_name: None },
            model: "my-hermes".into(),
        };
        remember(dir.path(), "ratspeak-companion-agent-data", &gateway).unwrap();
        assert_eq!(recall(dir.path(), "ratspeak-companion-agent-data").unwrap().connection.port, 8642);
        assert!(recall(dir.path(), "ratspeak-agent-4245-data").is_none());
        forget(dir.path(), "ratspeak-companion-agent-data");
        assert!(recall(dir.path(), "ratspeak-companion-agent-data").is_none());
    }

    #[test]
    fn contact_draft_separates_system_role_and_disables_tools_on_host() {
        use std::{net::TcpListener, thread};
        let server = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = server.local_addr().unwrap().port();
        let worker = thread::spawn(move || {
            let mut captured = Vec::new();
            for _ in 0..2 {
                let (mut stream, _) = server.accept().unwrap();
                let mut reader = BufReader::new(&stream);
                let mut headers = String::new();
                loop {
                    let mut line = String::new();
                    assert!(reader.read_line(&mut line).unwrap() > 0);
                    if line == "\r\n" {
                        break;
                    }
                    headers.push_str(&line);
                }
                let len: usize = headers
                    .lines()
                    .find_map(|s| {
                        s.to_lowercase()
                            .strip_prefix("content-length: ")
                            .and_then(|n| n.parse().ok())
                    })
                    .unwrap();
                let mut body = vec![0; len];
                reader.read_exact(&mut body).unwrap();
                captured.push((headers, serde_json::from_slice::<Value>(&body).unwrap()));
                let resp = r#"{"choices":[{"message":{"content":"{\"draft\":\"Sure, Tuesday works.\"}"}}]}"#;
                write!(
                    stream,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{resp}",
                    resp.len()
                )
                .unwrap();
            }
            captured
        });
        let gateway = Gateway {
            connection: Connection { host: None, port, key: "fixture".into(), profile_name: None },
            model: "my-hermes".into(),
        };
        let explicit = json!({
            "session": "ratspeak-contact-abc",
            "session_generation": 2,
            "turn": "turn-1",
            "system": "Draft instructions.",
            "text": "{\"incoming question\":\"Tuesday?\"}",
            "disable_tools": true
        });
        assert!(respond(&gateway, &serde_json::to_vec(&explicit).unwrap()).is_ok());
        // Host enforces tool lockdown on ratspeak-contact-* sessions even if disable_tools is false.
        let omitted = json!({
            "session": "ratspeak-contact-def",
            "turn": "turn-2",
            "system": "Draft instructions.",
            "text": "Hello",
            "disable_tools": false
        });
        assert!(respond(&gateway, &serde_json::to_vec(&omitted).unwrap()).is_ok());
        let captured = worker.join().unwrap();
        assert!(captured[0].0.to_lowercase().contains("x-hermes-session-generation: 2"));
        for (_, body) in &captured {
            assert_eq!(body["tools"], json!([]));
            assert_eq!(body["tool_choice"], json!("none"));
            assert_eq!(body["messages"][0]["role"], "system");
            assert_eq!(body["messages"][0]["content"], "Draft instructions.");
            assert_eq!(body["messages"][1]["role"], "user");
        }
    }

    #[test]
    fn forward_classifies_post_submit_failures_as_outcome_unknown_and_rejections_as_rejected() {
        use std::{net::TcpListener, thread};
        let server = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = server.local_addr().unwrap().port();
        let worker = thread::spawn(move || {
            // 1. Accept POST then drop the socket without replying -> outcome_unknown.
            {
                let (stream, _) = server.accept().unwrap();
                drop(stream);
            }
            // 2. Return 504 Gateway Timeout after receiving POST -> outcome_unknown.
            {
                let (mut stream, _) = server.accept().unwrap();
                let mut reader = BufReader::new(&stream);
                let mut len = 0usize;
                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap() == 0 || line == "\r\n" {
                        break;
                    }
                    if let Some(v) = line.to_lowercase().strip_prefix("content-length: ") {
                        len = v.trim().parse().unwrap_or(0);
                    }
                }
                reader.read_exact(&mut vec![0; len]).unwrap();
                write!(stream, "HTTP/1.1 504 Gateway Timeout\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").unwrap();
            }
            // 3. Return 401 Unauthorized -> rejected.
            {
                let (mut stream, _) = server.accept().unwrap();
                let mut reader = BufReader::new(&stream);
                let mut len = 0usize;
                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap() == 0 || line == "\r\n" {
                        break;
                    }
                    if let Some(v) = line.to_lowercase().strip_prefix("content-length: ") {
                        len = v.trim().parse().unwrap_or(0);
                    }
                }
                reader.read_exact(&mut vec![0; len]).unwrap();
                write!(stream, "HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").unwrap();
            }
        });
        let gateway = Gateway {
            connection: Connection { host: None, port, key: "fixture".into(), profile_name: None },
            model: "my-hermes".into(),
        };
        let turn = json!({"session": "ratspeak-contact-1", "turn": "t1", "text": "Hi"});
        let wire_in = format!("{turn}\n{turn}\n{turn}\n");
        let mut reader = BufReader::new(wire_in.as_bytes());
        let mut wire_out = Vec::new();
        forward(&gateway, &mut reader, &mut wire_out).unwrap();
        let responses: Vec<Value> = String::from_utf8(wire_out)
            .unwrap()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert_eq!(responses.len(), 3);
        assert_eq!(responses[0]["outcome"], "outcome_unknown");
        assert_eq!(responses[1]["outcome"], "outcome_unknown");
        assert_eq!(responses[2]["outcome"], "rejected");
        worker.join().unwrap();
    }
}
