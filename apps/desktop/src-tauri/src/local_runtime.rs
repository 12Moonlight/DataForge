//! Optional versioned llama-server for a trusted, pre-approved diagnostic pack.
//! No external serving, renderer paths, arbitrary arguments or model acquisition.
//! CLI reference: https://github.com/ggml-org/llama.cpp/tree/master/tools/server

use super::ManagedChild;
use secrecy::{ExposeSecret, SecretString};
use sha2::{Digest, Sha256};
use std::{
    fs::File,
    io::{self, Read, Write},
    net::{Ipv4Addr, SocketAddr, TcpListener, TcpStream},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    time::{Duration, Instant},
};
use uuid::Uuid;

const IO_TIMEOUT: Duration = Duration::from_millis(450);
const LOAD_TIMEOUT: Duration = Duration::from_secs(120);
const MAX_PROBE: usize = 64 * 1024;

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Fault {
    Runtime,
    Model,
    Compatibility,
    Context,
    Launch,
    Exited,
    Timeout,
    Protocol,
    NotReady,
    Transport,
}

/// Bind compatibility evidence to an exact build, not just a file extension.
#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) struct Profile<'a> {
    pub architecture: &'a str,
    pub tokenizer: &'a str,
    pub template_sha256: [u8; 32],
}

pub(crate) struct RuntimePin<'a> {
    pub executable: &'a Path,
    pub build: &'a str,
    pub sha256: [u8; 32],
    pub supported: &'a [Profile<'a>],
}

/// Trusted preflight must derive all fields from the same verified artifact.
/// This module rehashes it before launch; it is not a GGUF metadata parser.
pub(crate) struct Artifact<'a> {
    pub file: &'a Path,
    pub sha256: [u8; 32],
    pub profile: Profile<'a>,
    pub max_context: u32,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Phase {
    Loading,
    Ready,
    Stopped,
}

pub(crate) struct LocalRuntime {
    pub model_sha256: [u8; 32],
    pub context: u32,
    pub build: String,
    process: Option<ManagedChild>,
    endpoint: SocketAddr,
    alias: String,
    key: SecretString,
    deadline: Instant,
    ready: bool,
}

fn checked_file(path: &Path, digest: [u8; 32], model: bool) -> io::Result<PathBuf> {
    let invalid = || io::Error::from(io::ErrorKind::InvalidData);
    if !path.is_absolute() || !path.symlink_metadata()?.is_file() {
        return Err(invalid());
    }
    let path = path.canonicalize()?;
    let mut file = File::open(&path)?;
    let mut sha = Sha256::new();
    if model {
        let mut header = [0u8; 24];
        file.read_exact(&mut header)?;
        // Initial scope is little-endian GGUF v3 with tensors and metadata.
        if &header[..8] != b"GGUF\x03\0\0\0"
            || header[8..16] == [0; 8]
            || header[16..24] == [0; 8]
            || file.metadata()?.len() <= 24
        {
            return Err(invalid());
        }
        sha.update(header);
    }
    let mut buf = vec![0; 128 * 1024];
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        sha.update(&buf[..n]);
    }
    if <[u8; 32]>::from(sha.finalize()) != digest {
        return Err(invalid());
    }
    Ok(path)
}

fn validate(
    pin: &RuntimePin<'_>,
    model: &Artifact<'_>,
    context: u32,
) -> Result<(PathBuf, PathBuf), Fault> {
    let executable = if cfg!(windows) {
        "llama-server.exe"
    } else {
        "llama-server"
    };
    if pin.executable.file_name().and_then(|s| s.to_str()) != Some(executable)
        || pin.build.trim().is_empty()
    {
        return Err(Fault::Runtime);
    }
    if !model
        .file
        .extension()
        .is_some_and(|s| s.eq_ignore_ascii_case("gguf"))
    {
        return Err(Fault::Model);
    }
    if !(512..=model.max_context.min(131_072)).contains(&context) {
        return Err(Fault::Context);
    }
    if model.profile.architecture.trim().is_empty()
        || model.profile.tokenizer.trim().is_empty()
        || model.profile.template_sha256 == [0; 32]
        || !pin.supported.contains(&model.profile)
    {
        return Err(Fault::Compatibility);
    }
    Ok((
        checked_file(pin.executable, pin.sha256, false).map_err(|_| Fault::Runtime)?,
        checked_file(model.file, model.sha256, true).map_err(|_| Fault::Model)?,
    ))
}

fn spawn(mut command: Command) -> Result<ManagedChild, Fault> {
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        command.process_group(0);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command
            .creation_flags(0x0800_0000 | windows_sys::Win32::System::Threading::CREATE_SUSPENDED);
    }
    let child = command
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| Fault::Launch)?;
    ManagedChild::new(child).map_err(|_| Fault::Launch)
}

impl LocalRuntime {
    #[cfg(test)]
    pub(crate) fn start(
        pin: &RuntimePin<'_>,
        model: &Artifact<'_>,
        context: u32,
    ) -> Result<Self, Fault> {
        Self::prepare(pin, model, context)?()
    }

    // Hash large files before taking the host's short-lived spawn lock.
    pub(crate) fn prepare(
        pin: &RuntimePin<'_>,
        model: &Artifact<'_>,
        context: u32,
    ) -> Result<impl FnOnce() -> Result<Self, Fault> + 'static, Fault> {
        let (exe, file) = validate(pin, model, context)?;
        let model_sha256 = model.sha256;
        let build = pin.build.to_owned();
        Ok(move || Self::launch(exe, file, model_sha256, build, context))
    }

    fn launch(
        exe: PathBuf,
        file: PathBuf,
        model_sha256: [u8; 32],
        build: String,
        context: u32,
    ) -> Result<Self, Fault> {
        let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).map_err(|_| Fault::Launch)?;
        let endpoint = listener.local_addr().map_err(|_| Fault::Launch)?;
        let mut server = Self {
            model_sha256,
            context,
            build,
            process: None,
            endpoint,
            alias: format!("df-{}", Uuid::new_v4().simple()),
            key: Uuid::new_v4().simple().to_string().into(),
            deadline: Instant::now() + LOAD_TIMEOUT,
            ready: false,
        };
        let command = server.command(&exe, &file)?;
        // llama-server does not inherit a listener. A port race must never be
        // treated as readiness solely because some other server answered.
        drop(listener);
        server.process = Some(spawn(command)?);
        Ok(server)
    }

    fn command(&self, exe: &Path, model: &Path) -> Result<Command, Fault> {
        let mut cmd = Command::new(exe);
        cmd.current_dir(exe.parent().ok_or(Fault::Runtime)?)
            .env_clear()
            .env("LLAMA_API_KEY", self.key.expose_secret())
            .env("LLAMA_ARG_ALIAS", &self.alias)
            .args(["--host", "127.0.0.1", "--port"])
            .arg(self.endpoint.port().to_string())
            .args([
                "--offline",
                "--no-webui",
                "--no-slots",
                "--no-mmproj",
                "--parallel",
                "1",
            ])
            .arg("--ctx-size")
            .arg(self.context.to_string())
            .arg("--model")
            .arg(model);
        #[cfg(windows)]
        if let Some(root) = std::env::var_os("SystemRoot") {
            cmd.env("SystemRoot", root);
        }
        Ok(cmd)
    }

    pub(crate) fn phase(&self) -> Phase {
        if self.process.is_none() {
            Phase::Stopped
        } else if self.ready {
            Phase::Ready
        } else {
            Phase::Loading
        }
    }

    fn ensure_live(&mut self) -> Result<(), Fault> {
        let child = self.process.as_mut().ok_or(Fault::NotReady)?;
        if !matches!(child.try_wait(), Ok(None)) {
            self.unload();
            return Err(Fault::Exited);
        }
        Ok(())
    }

    pub(crate) fn poll(&mut self) -> Result<Phase, Fault> {
        self.ensure_live()?;
        if !self.ready {
            if Instant::now() >= self.deadline {
                self.unload();
                return Err(Fault::Timeout);
            }
            match self.probe() {
                Ok(Some(_)) => {
                    self.ensure_live()?;
                    self.ready = true;
                }
                Ok(None) | Err(Fault::Transport) => (),
                Err(e) => {
                    self.unload();
                    return Err(e);
                }
            }
        }
        Ok(self.phase())
    }

    // The per-launch alias distinguishes accidental port collisions, not hostile same-user processes.
    fn probe(&self) -> Result<Option<TcpStream>, Fault> {
        let mut socket =
            TcpStream::connect_timeout(&self.endpoint, IO_TIMEOUT).map_err(|_| Fault::Transport)?;
        socket
            .set_write_timeout(Some(IO_TIMEOUT))
            .map_err(|_| Fault::Transport)?;
        write!(socket,
            "GET /v1/models HTTP/1.1\r\nHost: {}\r\nAuthorization: Bearer {}\r\nConnection: keep-alive\r\n\r\n",
            self.endpoint, self.key.expose_secret()).map_err(|_| Fault::Transport)?;
        if check_alias(&mut socket, &self.alias)? {
            Ok(Some(socket))
        } else {
            Ok(None)
        }
    }

    #[cfg(test)]
    pub(super) fn test_endpoint(&self) -> SocketAddr {
        self.endpoint
    }

    pub(crate) fn unload(&mut self) {
        if let Some(mut child) = self.process.take() {
            child.terminate();
        }
        self.ready = false;
        self.key = SecretString::default();
    }
}

impl Drop for LocalRuntime {
    fn drop(&mut self) {
        self.unload();
    }
}

fn check_alias(stream: &mut TcpStream, alias: &str) -> Result<bool, Fault> {
    let Some(listing) = read_json(stream, IO_TIMEOUT)? else {
        return Ok(false);
    };
    let data = listing["data"].as_array().ok_or(Fault::Protocol)?;
    if data.len() != 1 || data[0]["id"].as_str() != Some(alias) {
        return Err(Fault::Protocol);
    }
    Ok(true)
}

// Only accept bounded, length-delimited JSON from supported builds.
// No redirects, arbitrary endpoints, chunked responses or raw diagnostics.
fn read_json(
    stream: &mut TcpStream,
    timeout: Duration,
) -> Result<Option<serde_json::Value>, Fault> {
    let deadline = Instant::now() + timeout;
    let mut buf = Vec::new();
    let mut chunk = [0; 4096];
    loop {
        let remaining = deadline
            .checked_duration_since(Instant::now())
            .ok_or(Fault::Transport)?;
        stream
            .set_read_timeout(Some(remaining))
            .map_err(|_| Fault::Transport)?;
        let n = stream.read(&mut chunk).map_err(|_| Fault::Transport)?;
        if n == 0 || buf.len() + n > MAX_PROBE {
            return Err(Fault::Protocol);
        }
        buf.extend_from_slice(&chunk[..n]);
        let Some(split) = buf.windows(4).position(|x| x == b"\r\n\r\n") else {
            if buf.len() > 8192 {
                return Err(Fault::Protocol);
            }
            continue;
        };
        if split > 8192 {
            return Err(Fault::Protocol);
        }
        let mut lines = std::str::from_utf8(&buf[..split])
            .map_err(|_| Fault::Protocol)?
            .split("\r\n");
        let mut status = lines.next().ok_or(Fault::Protocol)?.split_whitespace();
        if status.next() != Some("HTTP/1.1") {
            return Err(Fault::Protocol);
        }
        match status.next() {
            Some("503") => return Ok(None),
            Some("200") => (),
            _ => return Err(Fault::Protocol),
        }
        let mut length = None;
        for line in lines {
            let (k, v) = line.split_once(':').ok_or(Fault::Protocol)?;
            if k.eq_ignore_ascii_case("transfer-encoding") || k.trim() != k {
                return Err(Fault::Protocol);
            }
            if k.eq_ignore_ascii_case("content-length") {
                if length.is_some() {
                    return Err(Fault::Protocol);
                }
                length = Some(v.trim().parse::<usize>().map_err(|_| Fault::Protocol)?);
            }
        }
        let len = length.ok_or(Fault::Protocol)?;
        let body = &buf[split + 4..];
        if len > MAX_PROBE - split - 4 || body.len() > len {
            return Err(Fault::Protocol);
        }
        if body.len() < len {
            continue;
        }
        return serde_json::from_slice(body)
            .map(Some)
            .map_err(|_| Fault::Protocol);
    }
}

#[cfg(test)]
#[path = "local_runtime_tests.rs"]
mod tests;
