use super::*;
use std::fs;
use std::net::Shutdown;

const GGUF: &[u8] = b"GGUF\x03\0\0\0\x01\0\0\0\0\0\0\0\x01\0\0\0\0\0\0\0fixture";
const STUB: &[u8] = b"#!/bin/sh\nexec /bin/sleep 30\n";
const PROFILE: Profile = Profile {
    architecture: "fixture",
    tokenizer: "fixture",
    template_sha256: [3; 32],
};

struct Fixture(PathBuf);

impl Fixture {
    fn new() -> Self {
        let dir = std::env::temp_dir().join(format!("df-runtime-{}", Uuid::new_v4()));
        fs::create_dir(&dir).unwrap();
        let fixture = Self(dir);
        fs::write(fixture.exe(), STUB).unwrap();
        fs::write(fixture.model(), GGUF).unwrap();
        fixture
    }

    fn exe(&self) -> PathBuf {
        self.0.join(if cfg!(windows) {
            "llama-server.exe"
        } else {
            "llama-server"
        })
    }

    fn model(&self) -> PathBuf {
        self.0.join("fixture with spaces.GGUF")
    }

    fn start(&self, context: u32) -> Result<LocalRuntime, Fault> {
        let pin = RuntimePin {
            executable: &self.exe(),
            build: "synthetic-v1",
            sha256: Sha256::digest(STUB).into(),
            supported: &[PROFILE],
        };
        let artifact = Artifact {
            file: &self.model(),
            sha256: Sha256::digest(GGUF).into(),
            profile: PROFILE,
            max_context: 4096,
        };
        LocalRuntime::start(&pin, &artifact, context)
    }

    #[cfg(unix)]
    fn sleeping_child(&self) -> LocalRuntime {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(self.exe(), fs::Permissions::from_mode(0o700)).unwrap();
        self.start(2048).unwrap()
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn rejects_changed_files_and_context_before_launch() {
    let f = Fixture::new();
    for n in [0, 511, 4097, u32::MAX] {
        assert_eq!(f.start(n).err(), Some(Fault::Context));
    }
    fs::write(f.model(), [GGUF, b"changed"].concat()).unwrap();
    assert_eq!(f.start(1024).err(), Some(Fault::Model));
    fs::write(f.exe(), b"changed").unwrap();
    assert_eq!(f.start(1024).err(), Some(Fault::Runtime));
}

#[test]
fn rejects_bad_gguf_even_if_its_digest_matches() {
    let f = Fixture::new();
    for bytes in [&b"GGUF"[..], &[0; 24], &[b'a'; 30], &GGUF[..24]] {
        fs::write(f.model(), bytes).unwrap();
        assert!(checked_file(&f.model(), Sha256::digest(bytes).into(), true).is_err());
    }
    assert!(checked_file(Path::new("relative.gguf"), [1; 32], true).is_err());
}

#[test]
fn requires_exact_compatibility_evidence() {
    let f = Fixture::new();
    let pin = RuntimePin {
        executable: &f.exe(),
        build: "fixture",
        sha256: Sha256::digest(STUB).into(),
        supported: &[PROFILE],
    };
    for profile in [
        Profile {
            architecture: "other",
            ..PROFILE
        },
        Profile {
            tokenizer: "other",
            ..PROFILE
        },
        Profile {
            template_sha256: [0; 32],
            ..PROFILE
        },
        Profile {
            template_sha256: [2; 32],
            ..PROFILE
        },
    ] {
        let artifact = Artifact {
            file: &f.model(),
            sha256: Sha256::digest(GGUF).into(),
            profile,
            max_context: 4096,
        };
        assert_eq!(validate(&pin, &artifact, 1024), Err(Fault::Compatibility));
    }
}

fn response(raw: &[u8]) -> Result<bool, Fault> {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
    let mut client = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
    let mut server = listener.accept().unwrap().0;
    server.write_all(raw).unwrap();
    server.shutdown(Shutdown::Write).unwrap();
    check_alias(&mut client, "test")
}

fn listing(alias: &str) -> String {
    let body = serde_json::json!({"data":[{"id":alias}]}).to_string();
    format!(
        "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{}",
        body.len(),
        body
    )
}

#[test]
fn verifies_exact_instance_not_just_an_open_port() {
    assert_eq!(response(b"HTTP/1.1 503 Loading\r\n\r\n"), Ok(false));
    assert_eq!(response(listing("test").as_bytes()), Ok(true));
    assert_eq!(response(listing("other").as_bytes()), Err(Fault::Protocol));
}

#[test]
fn refuses_redirects_ambiguous_framing_and_oversized_data() {
    for head in [
        "302 Redirect\r\nLocation: http://example.invalid",
        "401 Unauthorized",
        "200 OK\r\nContent-Length: 99999999",
        "200 OK\r\nContent-Length: 5\r\nContent-Length: 5",
        "200 OK\r\nTransfer-Encoding: chunked",
        "200 OK\r\nContent-Length: 1",
    ] {
        assert_eq!(
            response(format!("HTTP/1.1 {head}\r\n\r\n").as_bytes()),
            Err(Fault::Protocol)
        );
    }
}

#[cfg(unix)]
#[test]
fn pinned_launch_no_secret_arguments_and_timeout_cleanup() {
    let f = Fixture::new();
    let mut runtime = f.sleeping_child();
    assert_eq!(runtime.model_sha256, <[u8; 32]>::from(Sha256::digest(GGUF)));
    assert_eq!(runtime.build, "synthetic-v1");
    let cmd = runtime.command(&f.exe(), &f.model()).unwrap();
    let args = cmd.get_args().collect::<Vec<_>>();
    assert_eq!(args[0], "--host");
    assert_eq!(args[1], "127.0.0.1");
    assert!(args.iter().any(|s| *s == "--offline"));
    assert_eq!(args.last().unwrap(), &f.model().as_os_str());
    assert!(!args.iter().any(|s| *s == runtime.key.expose_secret()));
    assert!(cmd
        .get_envs()
        .any(|(k, v)| k == "LLAMA_API_KEY" && v.is_some()));
    assert_eq!(runtime.phase(), Phase::Loading);
    runtime.deadline = Instant::now();
    assert_eq!(runtime.poll(), Err(Fault::Timeout));
    assert_eq!(runtime.phase(), Phase::Stopped);
    assert!(runtime.key.expose_secret().is_empty());
    runtime.unload();
}

#[cfg(unix)]
#[test]
fn early_exit_and_unload_are_observable() {
    let f = Fixture::new();
    let mut runtime = f.sleeping_child();
    runtime.process.as_mut().unwrap().process.kill().unwrap();
    runtime.process.as_mut().unwrap().process.wait().unwrap();
    assert_eq!(runtime.poll(), Err(Fault::Exited));
    assert_eq!(runtime.phase(), Phase::Stopped);
    let mut retry = f.sleeping_child();
    retry.unload();
    assert_eq!(retry.poll(), Err(Fault::NotReady));
}
