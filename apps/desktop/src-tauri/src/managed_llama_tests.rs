use super::*;

#[test]
fn missing_install_and_invalid_build_pin_do_not_start() {
    let c = Arc::new(Controller::default());
    let root = Path::new(".");
    assert_eq!(c.request("start", root, None)["phase"], "unavailable");
    assert_eq!(
        c.request("start", root, Some("no-pack"))["phase"],
        "unavailable"
    );
    let d = "1".repeat(64);
    for pin in [
        format!("../host|{d}|{d}|text|bpe|{d}"),
        format!("build|{d}|bad|text|bpe|{d}"),
        format!("build|{d}|{d}|text|bpe|{d}|extra"),
    ] {
        assert_eq!(prepare(root, &pin).err(), Some(INVALID));
    }
    c.shutdown();
    assert_eq!(c.request("start", root, None)["reason"], STOPPED);
}

#[cfg(unix)]
mod pack {
    use super::*;
    use sha2::{Digest, Sha256};
    use std::{
        fs,
        io::{BufRead, BufReader, Read, Write},
        net::{TcpListener, TcpStream},
        os::unix::fs::PermissionsExt,
        path::PathBuf,
        sync::Arc,
        time::Instant,
    };

    struct Pack {
        root: PathBuf,
        pin: String,
    }
    impl Pack {
        fn new(mode: &str) -> Self {
            let root = std::env::temp_dir().join(format!("df-smoke-{}", uuid::Uuid::new_v4()));
            let dir = root.join("dataforge-local-runtime");
            fs::create_dir(&root).unwrap();
            fs::create_dir(&dir).unwrap();
            // Re-enter only this test as a child process; no third-party
            // executable or model is downloaded or run.
            let bin = std::env::current_exe().unwrap();
            let bin = bin.to_str().unwrap().replace('\'', "'\\''");
            let script=format!("#!/bin/sh\nexport DF_TEST_PORT=\"$4\" DF_TEST_MODE='{mode}'\nexec '{bin}' --exact managed_llama::tests::pack::lifecycle_or_fixture\n");
            let exe = dir.join("llama-server");
            fs::write(&exe, &script).unwrap();
            fs::set_permissions(&exe, fs::Permissions::from_mode(0o700)).unwrap();
            let bytes = b"GGUF\x03\0\0\0\x01\0\0\0\0\0\0\0\x01\0\0\0\0\0\0\0synthetic";
            fs::write(dir.join("probe.gguf"), bytes).unwrap();
            let pin = format!(
                "fixture|{:x}|{:x}|text|bpe|{:x}",
                Sha256::digest(script),
                Sha256::digest(bytes),
                Sha256::digest(b"template")
            );
            Self { root, pin }
        }
    }
    impl Drop for Pack {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.root);
        }
    }

    fn recv(socket: &mut TcpStream, method: &str, key: &str) -> Vec<u8> {
        let mut reader = BufReader::new(socket);
        let mut line = String::new();
        reader.read_line(&mut line).unwrap();
        assert!(line.starts_with(method));
        let mut n = 0;
        let mut auth = false;
        loop {
            line.clear();
            assert_ne!(reader.read_line(&mut line).unwrap(), 0);
            if line == "\r\n" {
                break;
            }
            if let Some(len) = line.strip_prefix("Content-Length: ") {
                n = len.trim().parse().unwrap();
            }
            if line == format!("Authorization: Bearer {key}\r\n") {
                auth = true;
            }
        }
        assert!(auth && n < 4096);
        let mut body = vec![0; n];
        reader.read_exact(&mut body).unwrap();
        body
    }
    fn send(socket: &mut TcpStream, body: Value) {
        let text = body.to_string();
        write!(
            socket,
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{}",
            text.len(),
            text
        )
        .unwrap();
    }
    fn fixture(mode: &str) {
        let key = std::env::var("LLAMA_API_KEY").unwrap();
        let id = std::env::var("LLAMA_ARG_ALIAS").unwrap();
        let port: u16 = std::env::var("DF_TEST_PORT").unwrap().parse().unwrap();
        let listener = TcpListener::bind(("127.0.0.1", port)).unwrap();
        let mut socket = listener.accept().unwrap().0;
        socket
            .set_read_timeout(Some(Duration::from_secs(4)))
            .unwrap();
        recv(&mut socket, "GET /v1/models ", &key);
        if mode == "exit" {
            return;
        }
        if mode != "hang" {
            send(
                &mut socket,
                json!({"data":[{"id":if mode == "wrong" { "other" } else { &id }}]}),
            );
        }
        thread::sleep(Duration::from_secs(10));
    }

    fn wait(c: &Arc<Controller>, pack: &Pack, phase: &str) -> Value {
        let until = Instant::now() + Duration::from_secs(5);
        loop {
            let reply = c.request("status", &pack.root, Some(&pack.pin));
            if reply["phase"] == phase {
                return reply;
            }
            assert!(Instant::now() < until, "expected {phase}, got {reply}");
            thread::sleep(Duration::from_millis(25));
        }
    }

    #[test]
    fn lifecycle_or_fixture() {
        if let Ok(mode) = std::env::var("DF_TEST_MODE") {
            return fixture(&mode);
        }
        let c = Arc::new(Controller::default());
        let pack = Pack::new("ok");
        for shutdown in [false, true] {
            let request = |action| c.request(action, &pack.root, Some(&pack.pin));
            assert_eq!(request("status")["phase"], "stopped");
            assert_eq!(request("start")["phase"], "loading");
            let ready = wait(&c, &pack, "ready");
            assert_eq!(ready["build"], "fixture");
            assert_eq!(ready["context"], 512);
            assert_eq!(ready["probeSha256"], pack.pin.split('|').nth(2).unwrap());
            let endpoint = c.lock().runtime.as_ref().unwrap().test_endpoint();
            assert_eq!(request("start"), ready);
            if shutdown {
                c.shutdown();
            } else {
                assert_eq!(request("stop")["phase"], "stopped");
                assert_eq!(request("stop")["phase"], "stopped");
            }
            assert!(c.lock().runtime.is_none());
            assert!(TcpStream::connect_timeout(&endpoint, Duration::from_millis(500)).is_err());
        }
    }

    #[test]
    fn failed_process_is_reaped_and_can_retry() {
        let c = Arc::new(Controller::default());
        for mode in ["exit", "wrong"] {
            let pack = Pack::new(mode);
            c.request("start", &pack.root, Some(&pack.pin));
            let failed = wait(&c, &pack, "failed");
            assert!(
                failed["reason"] == "LOCAL_RUNTIME_INVALID_RESPONSE"
                    || failed["reason"] == "LOCAL_RUNTIME_EXITED"
            );
            assert!(c.lock().runtime.is_none());
        }
        let pack = Pack::new("hang");
        c.request("start", &pack.root, Some(&pack.pin));
        c.request("stop", &pack.root, Some(&pack.pin));
        assert!(c.lock().runtime.is_none());
        let pack = Pack::new("ok");
        c.request("start", &pack.root, Some(&pack.pin));
        wait(&c, &pack, "ready");
        c.shutdown();
    }
}
