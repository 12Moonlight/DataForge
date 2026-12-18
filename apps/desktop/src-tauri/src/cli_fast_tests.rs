use super::*;

#[test]
fn windows_launchers_quote_the_installed_executable_and_force_cli_mode() {
    assert_eq!(windows_launcher(Path::new(r"C:\Program Files\DataForge\dataforge.exe")).unwrap(),
        "@echo off\r\nsetlocal DisableDelayedExpansion\r\n\"C:\\Program Files\\DataForge\\dataforge.exe\" --cli %*\r\n");
    assert!(windows_launcher(Path::new("bad\npath")).is_err());
    assert!(windows_launcher(Path::new(r"C:\100%\app.exe"))
        .unwrap()
        .contains("100%%"));
}

#[test]
fn cli_installation_is_idempotent_and_rejects_tampered_launchers() {
    let root = std::env::temp_dir().join(format!("df-cli-install-{}", Uuid::new_v4()));
    let first = cli_install_link_sync(Some(&root)).unwrap();
    assert!(first.dataforge_installed && first.dforge_installed && first.conflict.is_none());
    let second = cli_install_link_sync(Some(&root)).unwrap();
    assert!(second.dataforge_installed && second.dforge_installed);
    let launcher = root.join(cli_launcher_name("dforge"));
    #[cfg(unix)]
    assert!(fs::symlink_metadata(&launcher)
        .unwrap()
        .file_type()
        .is_symlink());
    fs::remove_file(&launcher).unwrap();
    fs::write(&launcher, "unrelated executable").unwrap();
    let tampered = cli_install_status_sync(Some(&root)).unwrap();
    assert!(!tampered.dforge_installed && tampered.conflict.is_some());
    assert!(cli_install_link_sync(Some(&root)).is_err());
    assert_eq!(
        fs::read_to_string(&launcher).unwrap(),
        "unrelated executable"
    );
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn live_requests_serialize_borrowed_payloads_without_wire_changes() {
    let payload = serde_json::json!({"nested": [true, null, "Tiếng Việt\n\""], "blob": "x".repeat(100_000)});
    let request = LiveRequest {
        id: "id-1".to_owned(), op: "live.rpc", payload: &payload,
        protocol: LIVE_PROTOCOL, token: "test-token",
    };
    let expected = serde_json::json!({
        "id": "id-1", "op": "live.rpc", "payload": payload,
        "protocol": LIVE_PROTOCOL, "token": "test-token",
    });
    assert_eq!(serde_json::to_vec(&request).unwrap(), serde_json::to_vec(&expected).unwrap());
}

#[test]
fn endpoints_are_loopback_only_and_expired_requests_never_poll_or_connect() {
    for host in ["127.0.0.1", "127.1.2.3", "::1"] {
        assert!(live_endpoint(host, 1234).is_ok());
    }
    for host in [
        "0.0.0.0",
        "192.168.1.1",
        "8.8.8.8",
        "example.com",
        "::",
        "::ffff:192.168.1.1",
    ] {
        assert!(live_endpoint(host, 1234).is_err());
    }
    let deadline = Instant::now() - Duration::from_millis(1);
    let opts = CliGlobalOpts::default();
    assert_eq!(
        LiveConn::connect_until(&opts, true, deadline)
            .err()
            .unwrap()
            .exit_code,
        5
    );
    assert_eq!(
        call_rpc_value_until(
            &opts,
            "job.status",
            serde_json::json!({}),
            None,
            true,
            deadline
        )
        .unwrap_err()
        .code,
        "DF_WAIT_TIMEOUT"
    );
}

#[test]
fn live_socket_timeouts_keep_the_deadline_error_even_before_the_clock_expires() {
    use std::io::{Error, ErrorKind};

    for op in ["read", "write"] {
        for kind in [ErrorKind::TimedOut, ErrorKind::WouldBlock] {
            let err = live_socket_error(op, Error::from(kind));
            assert_eq!(
                (err.code.as_str(), err.category.as_str(), err.exit_code, err.retryable),
                ("DF_WAIT_TIMEOUT", "timeout", 5, true),
                "{op} {kind:?}"
            );
        }
    }
}

#[test]
fn live_socket_disconnects_and_explicit_ipc_errors_stay_distinct_from_timeout() {
    use std::io::{Error, ErrorKind};

    for (op, kind) in [
        ("read", ErrorKind::ConnectionReset),
        ("write", ErrorKind::BrokenPipe),
    ] {
        let err = live_socket_error(op, Error::from(kind));
        assert_eq!(
            (err.code.as_str(), err.category.as_str(), err.exit_code),
            ("DF_IPC_OFFLINE", "ipc", 4),
            "{op} {kind:?}"
        );
    }
    for code in ["DF_IPC_OFFLINE", "DF622", "DF625"] {
        let err = classify_error(&format!("{code}: socket timed out"));
        assert_eq!(
            (err.code.as_str(), err.category.as_str(), err.exit_code),
            (code, "ipc", 4)
        );
    }
    let auth = classify_error("invalid live session token");
    assert_eq!(
        (auth.code.as_str(), auth.category.as_str(), auth.exit_code),
        ("DF_AUTH_INVALID", "auth", 4)
    );
    let timeout = classify_error("request timed out");
    assert_eq!(
        (timeout.code.as_str(), timeout.category.as_str(), timeout.exit_code),
        ("DF_TIMEOUT", "timeout", 5)
    );
}

#[test]
fn live_deadline_covers_blocked_writes_trickled_bytes_and_late_success() {
    for trickle in [false, true] {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let stream = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
        let (mut server, _) = listener.accept().unwrap();
        let peer = thread::spawn(move || {
            let mut request = String::new();
            BufReader::new(server.try_clone().unwrap())
                .read_line(&mut request)
                .unwrap();
            if !trickle {
                thread::sleep(Duration::from_millis(120));
            }
            for byte in b"{\"ok\":true,\"result\":{\"state\":\"COMPLETE\"}}\n" {
                if server.write_all(&[*byte]).is_err() {
                    break;
                }
                if trickle {
                    thread::sleep(Duration::from_millis(10));
                }
            }
        });
        let start = Instant::now();
        let mut conn = LiveConn {
            stream,
            token: "test".to_owned(),
            deadline: start + Duration::from_millis(60),
        };
        assert_eq!(
            conn.request("live.rpc", serde_json::json!({}))
                .unwrap_err()
                .exit_code,
            5
        );
        assert!(start.elapsed() < Duration::from_secs(1));
        drop(conn);
        peer.join().unwrap();
    }
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let stream = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
    let (server, _) = listener.accept().unwrap();
    let peer = thread::spawn(move || {
        thread::sleep(Duration::from_millis(800));
        drop(server);
    });
    let start = Instant::now();
    let mut conn = LiveConn {
        stream,
        token: "test".to_owned(),
        deadline: start + Duration::from_millis(500),
    };
    assert_eq!(
        conn.request(
            "live.rpc",
            serde_json::json!({"large":"x".repeat(4 * 1024 * 1024)})
        )
        .unwrap_err()
        .exit_code,
        5
    );
    assert!(start.elapsed() < Duration::from_secs(2));
    peer.join().unwrap();
}

#[test]
fn embedded_secret_commands_are_redacted_in_single_batch_dry_run_and_errors() {
    let live = LiveState::default();
    let prefs = std::sync::Mutex::new(crate::WorkspacePreference::default());
    let handler = |_: &str, payload: &Value| -> Result<Value, String> {
        Err(format!("backend echoed {payload}"))
    };
    let target = RpcTarget::Mock {
        preferences: &prefs,
        handler: &handler,
    };
    for (mode, command) in [
        ("batch", r#"[{"method":"\u0073ecrets.set","payload":{"slot":"hf","value":"UNIQUE_CREDENTIAL"}}]"#),
        ("single", r#"--dry-run batch '[{"method":"\u0073ecrets.set","payload":{"slot":"hf","value":"UNIQUE_CREDENTIAL"}}]'"#),
        ("batch", r#"{"method":"\u0073ecrets.set","payload":{"slot":"hf","value":"UNIQUE_CREDENTIAL"}}"#),
        ("single", r#"--dry-run rpc health.ping '{"extra":[{"\u0074oken":"UNIQUE_CREDENTIAL"}]}'"#),
        (
            "single",
            r#"--dry-run rpc secrets.set '{"slot":"hf","value":"UNIQUE_CREDENTIAL"}'"#,
        ),
        (
            "single",
            r#"rpc studio.hf.auth '{"token":"UNIQUE_CREDENTIAL"}'"#,
        ),
        ("single", r#"--invalid-token UNIQUE_CREDENTIAL"#),
        ("single", r#"rpc secrets.set 'UNIQUE_CREDENTIAL"#),
        (
            "single",
            r#"--dry-run batch '[{"method":"secrets.set","payload":{"slot":"hf","value":"UNIQUE_CREDENTIAL"}}]'"#,
        ),
        (
            "batch",
            r#"[{"method":"studio.hf.auth","payload":{"token":"UNIQUE_CREDENTIAL"}}]"#,
        ),
        (
            "batch",
            "rpc studio.hf.auth '{\"token\":\"UNIQUE_CREDENTIAL\"}'\nhelp",
        ),
    ] {
        let result = run_embedded_cli_command(command, mode, "test", false, &live, &target);
        assert!(
            !serde_json::to_string(&result)
                .unwrap()
                .contains("UNIQUE_CREDENTIAL"),
            "leaked via {mode}: {command}"
        );
        assert!(result.command.contains("REDACTED"));
    }
}

#[test]
fn hf_search_uses_global_limit_after_cli_parsing() {
    for args in [
        vec!["--limit", "7", "studio", "hf-search", "Qwen"],
        vec!["studio", "hf-search", "Qwen", "--limit", "7"],
    ] {
        let args: Vec<String> = args.into_iter().map(str::to_owned).collect();
        let (opts, rest) = parse_global_opts(&args).unwrap();
        match build_command_dispatch(&rest[0], &rest[1..], &opts).unwrap() {
            DispatchPlan::Rpc { method, payload } => {
                assert_eq!(method, "studio.hf.search");
                assert_eq!(payload["limit"], 7);
            }
            _ => panic!("expected HF search RPC"),
        }
    }
}

#[test]
fn dry_run_flag_reaches_live_workspace_and_ui_operations() {
    let opts = CliGlobalOpts {
        dry_run: true,
        ..CliGlobalOpts::default()
    };
    for (cmd, args) in [
        ("ws", vec!["init", "/not-created"]),
        ("go", vec!["studio"]),
        ("gpu", vec!["on"]),
    ] {
        let args: Vec<String> = args.into_iter().map(str::to_owned).collect();
        match build_command_dispatch(cmd, &args, &opts).unwrap() {
            DispatchPlan::LiveOp { payload, .. } => assert_eq!(payload["dryRun"], true),
            _ => panic!("expected live operation"),
        }
    }
}

#[test]
fn headless_session_keeps_one_deadline_and_the_shutdown_cap() {
    let starts = Instant::now();
    let spent = Duration::from_millis(400);
    for (timeout, shutdown_budget) in [
        (Duration::from_millis(1500), Duration::from_millis(1100)),
        (Duration::from_secs(8), crate::SHUTDOWN_TIMEOUT),
    ] {
        let clock = std::cell::Cell::new(starts);
        let result = run_headless_session(
            timeout,
            || clock.get(),
            |deadline| {
                assert_eq!(deadline, starts + timeout);
                Ok(())
            },
            |_, deadline| {
                assert_eq!(deadline, starts + timeout);
                clock.set(starts + spent);
                Ok(SidecarResponse::Success(serde_json::json!({"state": "healthy"})))
            },
            |_, deadline| {
                assert_eq!(deadline, starts + spent + shutdown_budget);
                Err(crate::BridgeFault("DF628"))
            },
        );
        assert_eq!(result.unwrap_err().0, "DF628");
    }
}

#[test]
fn headless_background_operations_fail_even_with_confirmation() {
    let mut opts = CliGlobalOpts {
        headless: true,
        yes: true,
        workspace: Some("/tmp/headless-policy".to_owned()),
        ..CliGlobalOpts::default()
    };
    for (method, payload) in [
        (
            "studio.finetune.launch",
            serde_json::json!({"base_model":"Qwen/test", "manifest_artifact_id":"manifest"}),
        ),
        (
            "plugin.repository.install",
            serde_json::json!({"repository_url":"https://example.com/plugin", "revision":"a".repeat(40), "manifest_sha256":"b".repeat(64), "tree_sha256":"c".repeat(64)}),
        ),
        (
            "plugin.capability.install",
            serde_json::json!({"capability":"asr"}),
        ),
    ] {
        assert_eq!(
            call_rpc_value(&opts, method, payload.clone(), None, false)
                .unwrap_err()
                .code,
            "DF_HEADLESS_ASYNC_UNSUPPORTED"
        );
        opts.dry_run = true;
        assert_eq!(
            call_rpc_value(&opts, method, payload, None, false).unwrap()["dryRun"],
            true
        );
        opts.dry_run = false;
        // The lower-level entry point must reject before trying to spawn even a missing executable.
        assert_eq!(
            run_headless_sidecar_at(
                Path::new("/missing-sidecar"),
                method,
                &serde_json::json!({}),
                Duration::from_secs(1)
            )
            .unwrap_err()
            .0,
            "DF619"
        );
    }
}

#[test]
fn headless_job_submission_resume_and_retry_fail_before_spawning_a_worker() {
    let mut opts = CliGlobalOpts {
        headless: true,
        workspace: Some("/tmp/headless-policy".to_owned()),
        ..CliGlobalOpts::default()
    };
    for (method, payload) in [
        (
            "job.submit",
            serde_json::json!({"materialization_id": "m1", "profile": "media"}),
        ),
        (
            "job.submit",
            serde_json::json!({"materialization_id": "m1", "profile": "document"}),
        ),
        (
            "job.submit",
            serde_json::json!({"materialization_id": "m1", "profile": "text"}),
        ),
        ("job.resume", serde_json::json!({"job_id": "job-1"})),
        ("job.retry", serde_json::json!({"job_id": "job-1"})),
    ] {
        let error = call_rpc_value(&opts, method, payload.clone(), None, false).unwrap_err();
        assert_eq!(error.code, "DF_HEADLESS_ASYNC_UNSUPPORTED");
        assert_eq!(error.exit_code, 2);
        opts.dry_run = true;
        assert_eq!(
            call_rpc_value(&opts, method, payload, None, false).unwrap()["dryRun"],
            true
        );
        opts.dry_run = false;
    }
}

#[test]
fn headless_dry_run_redacts_secrets_without_starting_sidecar() {
    let opts = CliGlobalOpts {
        headless: true,
        dry_run: true,
        workspace: Some("/tmp/ws-preview".to_owned()),
        ..CliGlobalOpts::default()
    };
    for (method, payload, field) in [
        (
            "secrets.set",
            serde_json::json!({"slot": "ssh_key:default", "value": "preview-secret"}),
            "value",
        ),
        (
            "studio.hf.auth",
            serde_json::json!({"action": "set", "token": "preview-secret"}),
            "token",
        ),
    ] {
        let preview = call_rpc_value(&opts, method, payload, None, false).unwrap();
        assert_eq!(preview["headless"], true);
        assert_eq!(preview["dryRun"], true);
        assert_eq!(preview["normalizedPayload"][field], "[REDACTED]");
        assert_eq!(preview["normalizedPayload"]["workspace"], "/tmp/ws-preview");
        assert!(!preview.to_string().contains("preview-secret"));
    }
    for extra in [
        serde_json::json!({"token": "preview-secret"}),
        serde_json::json!([{"nested": [{"password": "preview-secret"}]}]),
    ] {
        let preview = call_rpc_value(&opts, "health.ping", serde_json::json!({"extra": extra}), None, false).unwrap();
        assert!(!preview.to_string().contains("preview-secret"));
        assert!(preview.to_string().contains("REDACTED"));
    }
}

#[test]
fn parses_global_flags_before_and_after_subcommand() {
    let raw: Vec<String> = ["-c", "--no-follow", "rev", "ls", "--state", "OPEN", "--actor", "codex"]
        .into_iter()
        .map(str::to_owned)
        .collect();
    let (opts, rest) = parse_global_opts(&raw).unwrap();
    assert!(opts.compact);
    assert!(opts.json_output);
    assert!(opts.no_follow);
    assert_eq!(opts.actor, "codex");
    assert_eq!(rest, vec!["rev", "ls", "--state", "OPEN"]);
}

#[test]
fn parses_v2_global_flags_and_forwards_limit_to_subcommands() {
    let raw: Vec<String> = [
        "-c",
        "--fields",
        "datasets.id,datasets.name",
        "--max-bytes=512",
        "--summary",
        "--dry-run",
        "-y",
        "ds",
        "ls",
        "--limit",
        "5",
    ]
    .into_iter()
    .map(str::to_owned)
    .collect();
    let (opts, rest) = parse_global_opts(&raw).unwrap();
    assert_eq!(opts.fields, vec!["datasets.id", "datasets.name"]);
    assert_eq!(opts.limit, Some(5));
    assert_eq!(opts.max_bytes, Some(512));
    assert!(opts.summary);
    assert!(opts.dry_run);
    assert!(opts.yes);
    assert_eq!(rest, vec!["ds", "ls"]);

    match build_command_dispatch(&rest[0], &rest[1..], &opts).unwrap() {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "dataset.list");
            assert_eq!(payload["limit"], "5");
        }
        _ => panic!("expected Rpc"),
    }
}

#[test]
fn output_filters_borrow_unmodified_results_and_preserve_filter_order() {
    let sample = serde_json::json!({
        "rows": [{"id": 1, "blob": "x".repeat(100_000)}, {"id": 2}],
        "_truncated": "existing metadata",
    });
    let mut opts = CliGlobalOpts::default();
    assert!(matches!(apply_output_filters(&sample, &opts), Cow::Borrowed(v) if std::ptr::eq(v, &sample)));
    opts.max_bytes = Some(200_000);
    assert!(matches!(apply_output_filters(&sample, &opts), Cow::Borrowed(_)));

    opts.max_bytes = None;
    opts.limit = Some(1);
    opts.fields = vec!["rows.id".to_owned(), "_truncated.rows.total".to_owned()];
    let projected = apply_output_filters(&sample, &opts);
    assert_eq!(projected.as_ref(), &serde_json::json!({
        "rows": [{"id": 1}], "_truncated": {"rows": {"total": 2}},
    }));
    assert_eq!(sample["rows"].as_array().unwrap().len(), 2);
    assert_eq!(sample["_truncated"], "existing metadata");

    opts.summary = true;
    opts.fields = vec!["rowsCount".to_owned(), "rowsPreview.id".to_owned()];
    assert_eq!(apply_output_filters(&sample, &opts).as_ref(), &serde_json::json!({
        "rowsCount": 2, "rowsPreview": [{"id": 1}],
    }));
}

#[test]
fn output_filters_project_fields_limit_arrays_summarize_and_bound_bytes_utf8_safely() {
    let sample = serde_json::json!({
        "workspace": "/tmp/ws",
        "datasets": [
            { "id": "d1", "name": "Một", "extra": "ignored-1" },
            { "id": "d2", "name": "Hai", "extra": "ignored-2" },
            { "id": "d3", "name": "Ba", "extra": "ignored-3" },
            { "id": "d4", "name": "Bốn", "extra": "ignored-4" }
        ]
    });

    let mut f_opts = CliGlobalOpts::default();
    f_opts.fields = vec!["datasets.id".to_owned(), "datasets.name".to_owned()];
    let projected = apply_output_filters(&sample, &f_opts);
    assert!(projected.get("workspace").is_none());
    assert_eq!(projected["datasets"].as_array().unwrap().len(), 4);
    assert_eq!(projected["datasets"][0]["id"], "d1");
    assert_eq!(projected["datasets"][0]["name"], "Một");
    assert!(projected["datasets"][0].get("extra").is_none());

    let mut l_opts = CliGlobalOpts::default();
    l_opts.limit = Some(2);
    let limited = apply_output_filters(&sample, &l_opts);
    assert_eq!(limited["datasets"].as_array().unwrap().len(), 2);
    assert_eq!(limited["_truncated"]["datasets"]["shown"], 2);
    assert_eq!(limited["_truncated"]["datasets"]["total"], 4);

    let mut s_opts = CliGlobalOpts::default();
    s_opts.summary = true;
    let summarized = apply_output_filters(&sample, &s_opts);
    assert_eq!(summarized["datasetsCount"], 4);
    assert_eq!(summarized["datasetsPreview"].as_array().unwrap().len(), 3);

    let big = serde_json::json!({
        "note": "Tiếng Việt có dấu: đỗ đại học và tối ưu hóa ngữ cảnh cho AI agent ".repeat(12)
    });
    let mut b_opts = CliGlobalOpts::default();
    b_opts.max_bytes = Some(190);
    let bounded = apply_output_filters(&big, &b_opts);
    let encoded = serde_json::to_string(&bounded).unwrap();
    assert!(encoded.len() <= 190, "encoded bytes {} exceeded 190", encoded.len());
    assert_eq!(bounded["_truncated"], true);
    assert!(serde_json::from_str::<Value>(&encoded).is_ok());
}

#[test]
fn agent_brief_stays_compact_and_covers_core_v2_primitives() {
    let brief = agent_brief_text();
    assert!(brief.len() < 2200, "brief too long: {} bytes", brief.len());
    for needle in ["schema", "--dry-run", "--yes", "--fields", "$steps", "Exit codes"] {
        assert!(brief.contains(needle), "agent_brief missing '{needle}'");
    }
}

#[test]
fn builds_short_alias_dispatch_plans() {
    let opts = CliGlobalOpts::default();
    let go_plan = build_command_dispatch(
        "go",
        &["review".into(), "--query".into(), "item=rev-1".into(), "--split".into(), "datasets".into()],
        &opts,
    )
    .unwrap();
    match go_plan {
        DispatchPlan::LiveOp { op, payload } => {
            assert_eq!(op, "live.ui.navigate");
            assert_eq!(payload["route"], "review");
            assert_eq!(payload["query"], "item=rev-1");
            assert_eq!(payload["split"], "datasets");
        }
        _ => panic!("expected LiveOp"),
    }

    let gpu_plan = build_command_dispatch(
        "gpu",
        &["off".into(), "--target".into(), "local:mps".into()],
        &opts,
    )
    .unwrap();
    match gpu_plan {
        DispatchPlan::LiveOp { op, payload } => {
            assert_eq!(op, "live.ui.gpu");
            assert_eq!(payload["power"], "off");
            assert_eq!(payload["target"], "local:mps");
        }
        _ => panic!("expected LiveOp"),
    }
}

#[test]
fn parses_batch_json_array_and_ndjson() {
    let arr = r#"[{"op":"live.ui.navigate","route":"studio"},{"op":"live.rpc","method":"studio.overview"}]"#;
    assert_eq!(parse_batch_ops(arr).unwrap().len(), 2);

    let ndjson = "{\"op\":\"live.ping\"}\n{\"op\":\"live.ui.gpu\",\"power\":\"on\"}\n";
    assert_eq!(parse_batch_ops(ndjson).unwrap().len(), 2);
}

#[test]
fn cli_rejects_duplicate_object_keys_in_rpc_and_batch_input() {
    let raw = r#"{"pro_config":{"seed":1,"s\u0065ed":2}}"#;
    let error = parse_json_arg(Some(raw)).unwrap_err();
    assert_eq!(classify_error(&error).code, "DF618");

    let step = format!(r#"{{"method":"studio.estimate_vram","payload":{raw}}}"#);
    for batch in [step.clone(), format!("[{step}]")] {
        let error = parse_batch_ops(&batch).unwrap_err();
        assert_eq!(classify_error(&error).code, "DF618");
    }
}

#[test]
fn completions_cover_major_shells() {
    assert!(zsh_completions().contains("_dataforge"));
    assert!(bash_completions().contains("complete -F _dataforge_complete"));
    assert!(fish_completions().contains("dforge"));
}

#[test]
fn splits_shell_words_and_dispatches_new_studio_colab_commands() {
    let words = split_shell_words(r#"studio cell --code "print('hi \"df\"')" --mode local"#).unwrap();
    assert_eq!(words, vec!["studio", "cell", "--code", "print('hi \"df\"')", "--mode", "local"]);
    assert!(split_shell_words("studio cell 'unclosed").is_err());

    let opts = CliGlobalOpts::default();
    match build_command_dispatch("studio", &words[1..], &opts).unwrap() {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "studio.colab.exec_cell");
            assert_eq!(payload["execution_mode"], "local");
            assert!(payload["code"].as_str().unwrap().contains("print"));
        }
        _ => panic!("expected Rpc"),
    }
    match build_command_dispatch("studio", &["disconnect".into()], &opts).unwrap() {
        DispatchPlan::Rpc { method, .. } => assert_eq!(method, "studio.colab.disconnect"),
        _ => panic!("expected Rpc"),
    }
    match build_command_dispatch("studio", &["nb".into(), "--model".into(), "unsloth/Qwen3-0.6B".into()], &opts).unwrap() {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "studio.notebook.export");
            assert_eq!(payload["base_model"], "unsloth/Qwen3-0.6B");
        }
        _ => panic!("expected Rpc"),
    }
    assert!(help_text().contains("RPC method index"));
    assert!(help_text().contains("cell|disconnect|nb"));
    assert!(help_text().contains("hf-status|hf-auth|hf-search|hf-pull|hf-push|ssh-config|ssh-probe"));
    assert!(help_text().contains("secrets|sec status"));

    match build_command_dispatch("studio", &["hf-status".into(), "--verify".into()], &opts).unwrap() {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "studio.hf.status");
            assert_eq!(payload["verify"], "true");
        }
        _ => panic!("expected studio.hf.status Rpc"),
    }
    std::env::set_var("DF_TEST_HF_TOK", "hf_env_test_123456");
    match build_command_dispatch(
        "studio",
        &["hf-auth".into(), "set".into(), "--token-env".into(), "DF_TEST_HF_TOK".into()],
        &opts,
    )
    .unwrap()
    {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "studio.hf.auth");
            assert_eq!(payload["action"], "set");
            assert_eq!(payload["token"], "hf_env_test_123456");
        }
        _ => panic!("expected studio.hf.auth Rpc"),
    }
    std::env::remove_var("DF_TEST_HF_TOK");

    match build_command_dispatch(
        "studio",
        &["hf-search".into(), "Qwen2.5".into(), "--kind".into(), "model".into(), "--limit".into(), "5".into()],
        &opts,
    )
    .unwrap()
    {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "studio.hf.search");
            assert_eq!(payload["query"], "Qwen2.5");
            assert_eq!(payload["limit"], "5");
        }
        _ => panic!("expected studio.hf.search Rpc"),
    }
    let sha40 = "0123456789abcdef0123456789abcdef01234567";
    match build_command_dispatch(
        "studio",
        &["hf-pull".into(), "Qwen/Qwen2.5-0.5B".into(), "--revision".into(), sha40.into()],
        &opts,
    )
    .unwrap()
    {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "studio.hf.pull");
            assert_eq!(payload["revision"], sha40);
        }
        _ => panic!("expected studio.hf.pull Rpc"),
    }
    match build_command_dispatch(
        "studio",
        &[
            "hf-push".into(),
            "user/my-lora".into(),
            "--kind".into(),
            "lora_adapter".into(),
            "--run".into(),
            "ft-1".into(),
            "--public".into(),
        ],
        &opts,
    )
    .unwrap()
    {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "studio.hf.push");
            assert_eq!(payload["confirmation"], "PUSH_HUGGINGFACE_HUB");
            assert_eq!(payload["private"], "false");
            assert_eq!(payload["run_id"], "ft-1");
        }
        _ => panic!("expected studio.hf.push Rpc"),
    }
}

#[test]
fn dispatches_all_v2_shortcuts_and_eval_aliases() {
    let mut h_opts = CliGlobalOpts::default();
    h_opts.headless = true;
    match build_command_dispatch("ws", &["init".into(), "/tmp/ws-new".into()], &h_opts).unwrap() {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "workspace.init");
            assert_eq!(payload["workspace"], resolve_abs_path_str("/tmp/ws-new"));
        }
        _ => panic!("expected workspace.init Rpc in headless mode"),
    }

    let opts = CliGlobalOpts::default();
    match build_command_dispatch("ws", &["init".into(), "/tmp/ws-new".into()], &opts).unwrap() {
        DispatchPlan::LiveOp { op, payload } => {
            assert_eq!(op, "live.workspace.open");
            assert_eq!(payload["init"], true);
        }
        _ => panic!("expected live.workspace.open LiveOp"),
    }

    match build_command_dispatch(
        "diag",
        &[
            "fix".into(),
            "--confirm".into(),
            "REVALIDATE_STALE_CACHE_MAPPINGS".into(),
            "--expected".into(),
            "3".into(),
        ],
        &opts,
    )
    .unwrap()
    {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "diagnostics.fix_safe");
            assert_eq!(payload["confirmation"], "REVALIDATE_STALE_CACHE_MAPPINGS");
            assert_eq!(payload["expected_count"], 3);
        }
        _ => panic!("expected diagnostics.fix_safe"),
    }

    let plugin_cases: &[(&[&str], &str)] = &[
        (&["dev", "on"], "plugin.developer_mode.set"),
        (&["invoke", "demo", r#"{"x":1}"#], "plugin.invoke"),
        (&["repo-inspect", "https://example.com/p.git"], "plugin.repository.inspect"),
        (
            &[
                "repo-install",
                "https://example.com/p.git",
                "--rev",
                "abc",
                "--manifest-sha",
                "m1",
                "--tree-sha",
                "t1",
            ],
            "plugin.repository.install",
        ),
        (&["cap-install", "documents", "--consent"], "plugin.capability.install"),
        (&["install-status", "inst-1"], "plugin.install.status"),
        (&["cap-path", "asr_model", "/tmp/asr"], "capability.path.set"),
        (&["trust", "demo", "https://example.com/p.git", "abc"], "plugin.trust_revision"),
        (&["enable", "demo"], "plugin.set_enabled"),
        (&["disable", "demo"], "plugin.set_enabled"),
        (&["rm", "demo"], "plugin.remove"),
    ];
    for (argv, expected_method) in plugin_cases {
        let owned: Vec<String> = argv.iter().map(|s| (*s).to_owned()).collect();
        match build_command_dispatch("plugin", &owned, &opts).unwrap() {
            DispatchPlan::Rpc { method, .. } => assert_eq!(method, *expected_method),
            _ => panic!("expected Rpc for plugin {:?}", argv),
        }
    }
    match build_command_dispatch("plugin", &["install-wait".into(), "inst-9".into()], &opts).unwrap() {
        DispatchPlan::Wait { kind, id } => {
            assert_eq!(kind, WaitKind::PluginInstall);
            assert_eq!(id, "inst-9");
        }
        _ => panic!("expected PluginInstall Wait"),
    }

    let studio_cases: &[(&[&str], &str)] = &[
        (&["colab-config", "--mode", "local", "--local-device", "mps", "--gpu-fallback", "off"], "studio.colab.configure"),
        (&["colab-login", "--client-id", "cid-1"], "studio.colab.login"),
        (&["pairs-import", "/tmp/pairs.jsonl", "--name", "concise"], "studio.dataset.import_pairs"),
        (&["compare-adapter", "--run", "run-1", "--prompt", "hi"], "studio.adapter.compare"),
        (&["export", "--run", "run-1", "--format", "gguf_q4_k_m"], "studio.model.export"),
        (&["weights-edit", "--name", "scaled", "--run", "run-1", "--scale", "0.9"], "studio.weights.edit"),
        (&["bake", "--source", "/tmp/model.safetensors", "--vector", "v1", "--mode", "orthogonalize"], "studio.weights.stream_bake"),
        (&["vector-edit", "v1", "--scale", "1.2", "--normalize"], "studio.vector.edit"),
    ];
    for (argv, expected_method) in studio_cases {
        let owned: Vec<String> = argv.iter().map(|s| (*s).to_owned()).collect();
        match build_command_dispatch("studio", &owned, &opts).unwrap() {
            DispatchPlan::Rpc { method, .. } => assert_eq!(method, *expected_method),
            _ => panic!("expected Rpc for studio {:?}", argv),
        }
    }

    let (cell_opts, cell_rest) = parse_global_opts(
        &["studio", "cell", "print(1)", "--timeout", "90"]
            .into_iter()
            .map(str::to_owned)
            .collect::<Vec<_>>(),
    )
    .unwrap();
    assert_eq!(cell_opts.timeout_s, Some(90));
    match build_command_dispatch(&cell_rest[0], &cell_rest[1..], &cell_opts).unwrap() {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "studio.colab.exec_cell");
            assert_eq!(payload["timeout_s"], "90");
        }
        _ => panic!("expected studio cell Rpc"),
    }

    match build_command_dispatch("job", &["wait".into(), "job-7".into()], &opts).unwrap() {
        DispatchPlan::Wait { kind, id } => {
            assert_eq!(kind, WaitKind::Job);
            assert_eq!(id, "job-7");
        }
        _ => panic!("expected Job Wait"),
    }

    let eval_rpc_cases: &[(&[&str], &str)] = &[
        (&[], "studio.runs.list"),
        (&["runs"], "studio.runs.list"),
        (&["steer", "--vector", "v1", "--prompt", "Explain"], "studio.steering.compare"),
        (&["adapter", "--run", "r1", "--prompt", "Explain"], "studio.adapter.compare"),
        (&["export", "--run", "r1", "--format", "safetensors"], "studio.model.export"),
        (&["weights", "r1"], "studio.weights.inspect"),
        (&["vector", "v1"], "studio.vector.inspect"),
    ];
    for (argv, expected_method) in eval_rpc_cases {
        let owned: Vec<String> = argv.iter().map(|s| (*s).to_owned()).collect();
        match build_command_dispatch("eval", &owned, &opts).unwrap() {
            DispatchPlan::Rpc { method, .. } => assert_eq!(method, *expected_method),
            _ => panic!("expected Rpc for eval {:?}", argv),
        }
    }
    match build_command_dispatch(
        "eval",
        &["steer".into(), "--vector".into(), "v1".into(), "--prompts".into(), r#"["A","B"]"#.into()],
        &opts,
    )
    .unwrap()
    {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "studio.steering.compare");
            assert_eq!(payload["prompts"], r#"["A","B"]"#);
        }
        _ => panic!("expected Rpc for eval steer --prompts"),
    }
    match build_command_dispatch(
        "eval",
        &["adapter".into(), "--run".into(), "r1".into(), "--prompts".into(), r#"["A","B"]"#.into()],
        &opts,
    )
    .unwrap()
    {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "studio.adapter.compare");
            assert_eq!(payload["prompts"], r#"["A","B"]"#);
        }
        _ => panic!("expected Rpc for eval adapter --prompts"),
    }
    match build_command_dispatch("eval", &["wait".into(), "run-22".into()], &opts).unwrap() {
        DispatchPlan::Wait { kind, id } => {
            assert_eq!(kind, WaitKind::StudioRun);
            assert_eq!(id, "run-22");
        }
        _ => panic!("expected StudioRun Wait"),
    }
}

#[test]
fn wait_classifiers_and_extractors_handle_all_terminal_states() {
    assert_eq!(classify_job_state("QUEUED"), WaitOutcome::Pending("QUEUED".to_owned()));
    assert_eq!(classify_job_state("RUNNING"), WaitOutcome::Pending("RUNNING".to_owned()));
    assert_eq!(
        classify_job_state("COMPLETE"),
        WaitOutcome::Done { exit_code: 0, status: "COMPLETE".to_owned() }
    );
    assert_eq!(
        classify_job_state("PARTIAL"),
        WaitOutcome::Done { exit_code: 0, status: "PARTIAL".to_owned() }
    );
    assert_eq!(
        classify_job_state("FAILED"),
        WaitOutcome::Done { exit_code: 1, status: "FAILED".to_owned() }
    );
    assert_eq!(
        classify_job_state("CANCELLED"),
        WaitOutcome::Done { exit_code: 5, status: "CANCELLED".to_owned() }
    );

    assert_eq!(
        classify_studio_run_status("running"),
        WaitOutcome::Pending("running".to_owned())
    );
    assert_eq!(
        classify_studio_run_status("completed"),
        WaitOutcome::Done { exit_code: 0, status: "completed".to_owned() }
    );
    assert_eq!(
        classify_studio_run_status("ready_for_colab_notebook"),
        WaitOutcome::Done { exit_code: 0, status: "ready_for_colab_notebook".to_owned() }
    );
    assert_eq!(
        classify_studio_run_status("failed"),
        WaitOutcome::Done { exit_code: 1, status: "failed".to_owned() }
    );
    assert_eq!(
        classify_studio_run_status("cancelled"),
        WaitOutcome::Done { exit_code: 5, status: "cancelled".to_owned() }
    );

    assert_eq!(
        classify_plugin_install_state("PREPARING"),
        WaitOutcome::Pending("PREPARING".to_owned())
    );
    assert_eq!(
        classify_plugin_install_state("READY"),
        WaitOutcome::Done { exit_code: 0, status: "READY".to_owned() }
    );
    assert_eq!(
        classify_plugin_install_state("FAILED"),
        WaitOutcome::Done { exit_code: 1, status: "FAILED".to_owned() }
    );

    assert_eq!(
        extract_wait_target("job.submit", &serde_json::json!({ "job_id": "j-1" })),
        Some((WaitKind::Job, "j-1".to_owned()))
    );
    assert_eq!(
        extract_wait_target("studio.finetune.launch", &serde_json::json!({ "run": { "run_id": "r-1" } })),
        Some((WaitKind::StudioRun, "r-1".to_owned()))
    );
    assert_eq!(
        extract_wait_target("studio.steering.extract", &serde_json::json!({ "run": { "run_id": "r-sx" } })),
        Some((WaitKind::StudioRun, "r-sx".to_owned()))
    );
    assert_eq!(
        extract_wait_target("studio.weights.stream_bake", &serde_json::json!({ "run": { "run_id": "r-2" } })),
        Some((WaitKind::StudioRun, "r-2".to_owned()))
    );
    assert_eq!(
        extract_wait_target("plugin.repository.install", &serde_json::json!({ "install_id": "i-1" })),
        Some((WaitKind::PluginInstall, "i-1".to_owned()))
    );
    assert_eq!(
        extract_wait_target("plugin.capability.install", &serde_json::json!({ "install_id": "i-2" })),
        Some((WaitKind::PluginInstall, "i-2".to_owned()))
    );
}

#[test]
fn launch_wait_dispatches_text_vlm_and_whisper_and_polls_recipe_run_ids() {
    let live = LiveState::default();
    let prefs = std::sync::Mutex::new(crate::WorkspacePreference::default());
    let polls = std::cell::Cell::new(0);
    let workspace_path = |name| {
        resolve_abs_path_str(&std::env::temp_dir().join(name).to_string_lossy())
    };
    let text_workspace = workspace_path("df-text");
    let vlm_workspace = workspace_path("df-vlm");
    let whisper_workspace = workspace_path("df-whisper");
    let default_workspace = workspace_path("df-default");
    let vlm_payload = serde_json::json!({
        "workspace": vlm_workspace, "base_model": "test/model", "bundle_id": "bundle-1",
    });
    let quote_arg = |arg: &str| format!("'{}'", arg.replace('\'', "'\\''"));
    let cases = [
        (
            format!(
                "studio ft --model test/model --manifest manifest-1 -w {} --wait",
                quote_arg(&text_workspace),
            ),
            "studio.finetune.launch",
            text_workspace,
            serde_json::json!({ "run": { "run_id": "r-text", "status": "queued" } }),
            serde_json::json!({ "run_id": "r-text", "status": "completed" }),
            0,
        ),
        (
            format!(
                "-w {} rpc studio.vlm.finetune.launch {} --wait",
                quote_arg(&default_workspace),
                quote_arg(&vlm_payload.to_string()),
            ),
            "studio.vlm.finetune.launch",
            vlm_workspace,
            serde_json::json!({ "run": { "id": "r-vlm", "status": "queued" } }),
            serde_json::json!({ "id": "r-vlm", "status": "failed" }),
            1,
        ),
        (
            format!(
                "-w {} rpc studio.whisper.finetune.launch {} --wait",
                quote_arg(&whisper_workspace),
                quote_arg(&serde_json::json!({
                    "base_model": "openai/whisper-small",
                    "bundle_id": "audio-1",
                    "max_duration_ms": 15000,
                    "load_in_4bit": false,
                    "pro_config": {"seed": 42},
                }).to_string()),
            ),
            "studio.whisper.finetune.launch",
            whisper_workspace,
            serde_json::json!({ "run_id": "r-whisper" }),
            serde_json::json!({ "run_id": "r-whisper", "status": "completed" }),
            0,
        ),
    ];
    for (command, launch_method, workspace, launch, terminal_run, exit_code) in cases {
        polls.set(0);
        let handler = |method: &str, payload: &Value| {
            assert_eq!(payload["workspace"], workspace);
            match method {
                "studio.runs.list" => {
                    polls.set(polls.get() + 1);
                    Ok(serde_json::json!({ "runs": [
                        { "run_id": "unrelated", "status": "completed" },
                        terminal_run
                    ] }))
                }
                method => {
                    assert_eq!(method, launch_method);
                    if method == "studio.whisper.finetune.launch" {
                        assert_eq!(payload["base_model"], "openai/whisper-small");
                        assert_eq!(payload["bundle_id"], "audio-1");
                        assert_eq!(payload["max_duration_ms"], "15000");
                        assert_eq!(payload["load_in_4bit"], "false");
                        assert_eq!(payload["pro_config"], r#"{"seed":42}"#);
                    }
                    Ok(launch.clone())
                }
            }
        };
        let target = RpcTarget::Mock { preferences: &prefs, handler: &handler };
        let done = run_embedded_cli_command(&command, "single", "agent", true, &live, &target);
        assert_eq!(done.method, "studio.runs.list", "{}", done.output);
        assert_eq!(done.exit_code, exit_code);
        assert_eq!(done.ok, exit_code == 0);
        assert_eq!(done.data, terminal_run);
        assert_eq!(polls.get(), 1);
    }
}

#[test]
fn whisper_launch_wait_uses_studio_run_ids() {
    let method = "studio.whisper.finetune.launch";
    let kind = WaitKind::StudioRun;
    let id = "r-whisper";
    for result in [
        serde_json::json!({ "run": { "run_id": id } }),
        serde_json::json!({ "run": { "run_id": " ", "id": id } }),
        serde_json::json!({ "run_id": id }),
        serde_json::json!({ "id": id }),
    ] {
        assert_eq!(extract_wait_target(method, &result), Some((kind, id.to_owned())));
    }
    for (status, expected) in [
        ("running_training", WaitOutcome::Pending("running_training".to_owned())),
        ("cancelled", WaitOutcome::Done { exit_code: 5, status: "cancelled".to_owned() }),
    ] {
        let run = serde_json::json!({ "run_id": id, "status": status });
        let response = serde_json::json!({ "runs": [
            { "run_id": "unrelated", "job_id": id, "status": "failed" }, run
        ] });
        assert_eq!(evaluate_wait_poll(kind, id, &response).unwrap(), (expected, run));
    }
    let nested_run = serde_json::json!({ "run": { "id": id, "status": "completed" } });
    let response = serde_json::json!({ "runs": [nested_run] });
    assert_eq!(
        evaluate_wait_poll(kind, id, &response).unwrap(),
        (WaitOutcome::Done { exit_code: 0, status: "completed".to_owned() }, nested_run)
    );
    assert_eq!(extract_wait_target(method, &serde_json::json!({ "job_id": id })), None);
    assert_eq!(extract_wait_target("studio.runs.cancel", &serde_json::json!({ "run_id": id })), None);
}

#[test]
fn launch_wait_rejects_unusable_ids_and_failed_launches_without_polling() {
    let live = LiveState::default();
    let prefs = std::sync::Mutex::new(crate::WorkspacePreference::default());
    let method = "studio.finetune.launch";
    let command = "studio ft --model test/model --manifest manifest-1";
    let workspace = std::env::temp_dir().join("df-launch-wait");
    let command = format!("{command} -w '{}'", workspace.display().to_string().replace('\'', "'\\''"));
    let opts = CliGlobalOpts { wait: true, ..CliGlobalOpts::default() };
    for (launch, missing_id) in [
        (serde_json::json!({ "status": "queued" }), true),
        (serde_json::json!({ "run": { "run_id": " \t" }, "job_id": "unrelated" }), true),
        (serde_json::json!({ "status": "completed" }), true),
        (serde_json::json!({ "status": "failed" }), false),
        (serde_json::json!({ "run": { "status": "ERROR" } }), false),
        (serde_json::json!({ "run": { "id": "r-1", "status": "queued" }, "status": "failed" }), false),
    ] {
        if missing_id {
            let err = launch_wait_action(&opts, method, &launch).unwrap_err();
            assert_eq!(err.code, "DF_WAIT_MISSING_ID");
            assert_eq!(err.exit_code, 1);
        } else {
            assert_eq!(launch_wait_action(&opts, method, &launch).unwrap(), Some(LaunchWait::Complete(1)));
        }
        let handler = |called: &str, _: &Value| {
            assert_eq!(called, method, "failed or untrackable launches must never poll");
            Ok(launch.clone())
        };
        let target = RpcTarget::Mock { preferences: &prefs, handler: &handler };
        let reply = run_embedded_cli_command(
            &format!("{command} --wait"), "single", "agent", true, &live, &target,
        );
        assert!(!reply.ok, "{}", reply.output);
        assert_eq!(reply.exit_code, 1);
        assert_eq!(reply.method, method);
        if missing_id {
            assert_eq!(reply.data["errorDetail"]["code"], "DF_WAIT_MISSING_ID");
        }
        let preview = run_embedded_cli_command(
            &format!("{command} --wait --dry-run"), "single", "agent", true, &live, &target,
        );
        assert!(preview.ok, "{}", preview.output);
        assert_eq!(preview.data["dryRun"], true);
    }
}

#[test]
fn batch_and_live_only_ops_reject_wait_in_both_terminals() {
    let live = LiveState::default();
    let prefs = std::sync::Mutex::new(crate::WorkspacePreference::default());
    let handler = |_: &str, _: &Value| panic!("unsupported wait must fail before dispatch");
    let target = RpcTarget::Mock { preferences: &prefs, handler: &handler };
    let opts = CliGlobalOpts { wait: true, ..CliGlobalOpts::default() };
    assert_eq!(handle_batch(&[], &opts), 2);
    assert_eq!(execute_live_op(&opts, "live.status", serde_json::json!({})), 2);
    for command in ["batch --wait", "--wait status"] {
        let reply = run_embedded_cli_command(command, "single", "agent", true, &live, &target);
        assert!(!reply.ok);
        assert_eq!(reply.exit_code, 2);
        assert_eq!(reply.data["errorDetail"]["code"], "DF_WAIT_UNSUPPORTED");
    }
}

#[test]
fn embedded_terminal_supports_v2_schema_brief_filters_guardrails_batch_and_wait() {
    let live = LiveState::default();
    let prefs = std::sync::Mutex::new(crate::WorkspacePreference {
        workspace: Some(PathBuf::from("/tmp/df-embedded-ws")),
        recent_workspaces: vec![PathBuf::from("/tmp/df-embedded-ws")],
        ..crate::WorkspacePreference::default()
    });
    let job_polls = std::sync::atomic::AtomicUsize::new(0);
    let run_polls = std::sync::atomic::AtomicUsize::new(0);

    let handler = |method: &str, payload: &Value| match method {
        "dataset.list" => Ok(serde_json::json!({
            "datasets": [
                { "id": "d1", "name": "Alpha", "extra": "drop" },
                { "id": "d2", "name": "Beta", "extra": "drop" }
            ]
        })),
        "plugin.remove" => Ok(serde_json::json!({ "removed": payload["plugin_id"] })),
        "job.submit" => Ok(serde_json::json!({ "job_id": "j-9" })),
        "job.status" => {
            let n = job_polls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            let st = if n == 0 { "QUEUED" } else { "COMPLETE" };
            Ok(serde_json::json!({ "job_id": payload["job_id"], "state": st }))
        }
        "studio.runs.list" => {
            let n = run_polls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            let st = if n == 0 { "running" } else { "completed" };
            Ok(serde_json::json!({
                "runs": [{ "run_id": "r-1", "status": st }]
            }))
        }
        _ => Ok(serde_json::json!({})),
    };
    let target = RpcTarget::Mock {
        preferences: &prefs,
        handler: &handler,
    };

    let s_ok = run_embedded_cli_command("schema studio.finetune.launch", "single", "agent", true, &live, &target);
    assert!(s_ok.ok);
    assert_eq!(s_ok.data["method"], "studio.finetune.launch");
    assert!(s_ok.data["params"].as_array().is_some());
    assert!(s_ok.data["example"].as_str().is_some());

    let s_ns = run_embedded_cli_command("schema review", "single", "agent", true, &live, &target);
    assert!(s_ns.ok);
    assert_eq!(s_ns.data["count"], 5);

    let s_err = run_embedded_cli_command("schema nope", "single", "agent", true, &live, &target);
    assert!(!s_err.ok);
    assert_eq!(s_err.exit_code, 2);

    let brief = run_embedded_cli_command("agent-brief", "single", "agent", true, &live, &target);
    assert!(brief.ok);
    assert!(brief.output.contains("Exit codes"));

    let filtered = run_embedded_cli_command("-c --fields datasets.id ds ls", "single", "agent", true, &live, &target);
    assert!(filtered.ok);
    assert_eq!(filtered.data["datasets"][0]["id"], "d1");
    assert!(filtered.data["datasets"][0].get("name").is_none());

    let dry = run_embedded_cli_command("--dry-run plugin rm demo", "single", "agent", true, &live, &target);
    assert!(dry.ok);
    assert_eq!(dry.data["dryRun"], true);

    let blocked = run_embedded_cli_command("plugin rm demo", "single", "agent", true, &live, &target);
    assert!(!blocked.ok);
    assert_eq!(blocked.exit_code, 10);

    let confirmed = run_embedded_cli_command("--yes plugin rm demo", "single", "agent", true, &live, &target);
    assert!(confirmed.ok);
    assert_eq!(confirmed.exit_code, 0);
    assert_eq!(confirmed.data["removed"], "demo");

    let batch = run_embedded_cli_command(
        r#"batch --stop-on-error '[{"op":"live.rpc","method":"job.submit","payload":{"materialization_id":"m1","profile":"plain_text"}},{"op":"live.rpc","method":"job.status","payload":{"job_id":"$steps[0].job_id"}}]'"#,
        "single",
        "agent",
        true,
        &live,
        &target,
    );
    assert!(batch.ok);
    assert_eq!(batch.data["allOk"], true);

    let jw = run_embedded_cli_command("job wait j-9 --interval-ms 10 --timeout 2", "single", "agent", true, &live, &target);
    assert!(jw.ok);
    assert_eq!(jw.exit_code, 0);
    assert_eq!(jw.data["state"], "COMPLETE");

    let rw = run_embedded_cli_command("studio wait r-1 --interval-ms 10 --timeout 2", "single", "agent", true, &live, &target);
    assert!(rw.ok);
    assert_eq!(rw.exit_code, 0);
    assert_eq!(rw.data["status"], "completed");

    let r_miss = run_embedded_cli_command("studio wait r-missing --interval-ms 10 --timeout 2", "single", "agent", true, &live, &target);
    assert!(!r_miss.ok);
    assert_eq!(r_miss.exit_code, 3);

    let batch_ws = run_embedded_cli_command(
        r#"-w /tmp/df-ws-override batch '[{"method":"health.ping","payload":{}},{"method":"job.status","payload":{"job_id":"j-9"}}]' "#,
        "single",
        "agent",
        true,
        &live,
        &target,
    );
    assert!(batch_ws.ok);
    assert_eq!(batch_ws.data["allOk"], true);
}

#[test]
fn studio_ft_and_extract_accept_both_flags_and_json() {
    let base_opts = CliGlobalOpts::default();

    match build_command_dispatch(
        "studio",
        &[
            "ft".to_owned(),
            "--model".to_owned(),
            "Qwen/Qwen2.5-0.5B-Instruct".to_owned(),
            "--manifest".to_owned(),
            "m1".to_owned(),
            "--mode".to_owned(),
            "local".to_owned(),
            "--epochs".to_owned(),
            "2".to_owned(),
            "--lora-r".to_owned(),
            "16".to_owned(),
        ],
        &base_opts,
    )
    .unwrap()
    {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "studio.finetune.launch");
            assert_eq!(payload["base_model"], "Qwen/Qwen2.5-0.5B-Instruct");
            assert_eq!(payload["manifest_artifact_id"], "m1");
            assert_eq!(payload["execution_mode"], "local");
            assert_eq!(payload["epochs"], "2");
            assert_eq!(payload["lora_r"], "16");
        }
        _ => panic!("expected studio.finetune.launch Rpc"),
    }

    match build_command_dispatch(
        "studio",
        &[
            "ft".to_owned(),
            r#"{"base_model":"x","manifest_artifact_id":"m1"}"#.to_owned(),
        ],
        &base_opts,
    )
    .unwrap()
    {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "studio.finetune.launch");
            assert_eq!(payload["base_model"], "x");
            assert_eq!(payload["manifest_artifact_id"], "m1");
        }
        _ => panic!("expected JSON studio.finetune.launch Rpc"),
    }

    match build_command_dispatch(
        "studio",
        &[
            "extract".to_owned(),
            "--model".to_owned(),
            "Qwen/Qwen2.5-0.5B-Instruct".to_owned(),
            "--trait".to_owned(),
            "concise".to_owned(),
            "--layer-fraction".to_owned(),
            "0.6".to_owned(),
        ],
        &base_opts,
    )
    .unwrap()
    {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "studio.steering.extract");
            assert_eq!(payload["base_model"], "Qwen/Qwen2.5-0.5B-Instruct");
            assert_eq!(payload["trait"], "concise");
            assert_eq!(payload["layer_fraction"], "0.6");
        }
        _ => panic!("expected studio.steering.extract Rpc"),
    }
}

#[test]
fn workspace_flag_skips_non_workspace_rpcs() {
    let mut opts = CliGlobalOpts::default();
    opts.workspace = Some("/tmp/ws".to_owned());

    match build_command_dispatch("plugin", &["ls".to_owned()], &opts).unwrap() {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "plugin.list");
            assert!(payload.get("workspace").is_none());
        }
        _ => panic!("expected plugin.list Rpc"),
    }
    match build_command_dispatch("src", &["profiles".to_owned()], &opts).unwrap() {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "profile.list");
            assert!(payload.get("workspace").is_none());
        }
        _ => panic!("expected profile.list Rpc"),
    }
    match build_command_dispatch("ds", &["ls".to_owned()], &opts).unwrap() {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "dataset.list");
            assert_eq!(payload["workspace"], "/tmp/ws");
        }
        _ => panic!("expected dataset.list Rpc"),
    }

    let mut h_opts = opts.clone();
    h_opts.headless = true;
    match build_command_dispatch("ping", &[], &h_opts).unwrap() {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "health.ping");
            assert!(payload.get("workspace").is_none());
        }
        _ => panic!("expected health.ping Rpc"),
    }

    let live = LiveState::default();
    let prefs = std::sync::Mutex::new(crate::WorkspacePreference::default());
    let seen = std::sync::Mutex::new(Vec::<(String, Value)>::new());
    let handler = |method: &str, payload: &Value| {
        seen.lock().unwrap().push((method.to_owned(), payload.clone()));
        Ok(serde_json::json!({ "ok": true }))
    };
    let target = RpcTarget::Mock {
        preferences: &prefs,
        handler: &handler,
    };

    let r1 = run_embedded_cli_command("-w /tmp/ws rpc health.ping", "single", "agent", true, &live, &target);
    assert!(r1.ok);
    let r2 = run_embedded_cli_command("-w /tmp/ws rpc dataset.list", "single", "agent", true, &live, &target);
    assert!(r2.ok);
    let r3 = run_embedded_cli_command("-w /tmp/ws plugin ls", "single", "agent", true, &live, &target);
    assert!(r3.ok);

    let calls = seen.lock().unwrap();
    assert_eq!(calls[0].0, "health.ping");
    assert!(calls[0].1.get("workspace").is_none());
    assert_eq!(calls[1].0, "dataset.list");
    assert_eq!(calls[1].1["workspace"], resolve_abs_path_str("/tmp/ws"));
    assert_eq!(calls[2].0, "plugin.list");
    assert!(calls[2].1.get("workspace").is_none());
}

#[test]
fn secrets_and_ssh_cli_shortcuts_enforce_no_argv_secrets() {
    let opts = CliGlobalOpts::default();

    match build_command_dispatch("secrets", &["status".into()], &opts).unwrap() {
        DispatchPlan::Rpc { method, .. } => assert_eq!(method, "secrets.status"),
        _ => panic!("expected secrets.status Rpc"),
    }

    // Raw --value / --token flags on argv MUST be rejected
    let hf_tok_err = build_command_dispatch(
        "studio",
        &["hf-auth".into(), "set".into(), "--token".into(), "hf_secret".into()],
        &opts,
    )
    .unwrap_err();
    assert!(hf_tok_err.contains("argv") && hf_tok_err.contains("--token-stdin"));

    let err = build_command_dispatch(
        "secrets",
        &["set".into(), "ssh_key:default".into(), "--value".into(), "secret-pem".into()],
        &opts,
    )
    .unwrap_err();
    assert!(err.contains("--stdin") || err.contains("--value-file"));

    let err_eq = build_command_dispatch(
        "secrets",
        &["set".into(), "ssh_key:default".into(), "--value=secret-pem".into()],
        &opts,
    )
    .unwrap_err();
    assert!(err_eq.contains("--stdin"));

    // --value-file loads multi-line PEM safely
    let key_file = std::env::temp_dir().join(format!(
        "df-cli-secret-{}.pem",
        std::process::id()
    ));
    std::fs::write(&key_file, "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----\n").unwrap();
    let set_plan = build_command_dispatch(
        "secrets",
        &[
            "set".into(),
            "ssh_key:default".into(),
            "--value-file".into(),
            key_file.to_string_lossy().into_owned(),
        ],
        &opts,
    );
    let _ = std::fs::remove_file(&key_file);
    match set_plan.unwrap() {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "secrets.set");
            assert_eq!(payload["slot"], "ssh_key:default");
            assert!(payload["value"].as_str().unwrap().contains("OPENSSH PRIVATE KEY"));
        }
        _ => panic!("expected secrets.set Rpc"),
    }

    match build_command_dispatch("secrets", &["delete".into(), "ssh_key:default".into()], &opts).unwrap() {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "secrets.delete");
            assert_eq!(payload["slot"], "ssh_key:default");
        }
        _ => panic!("expected secrets.delete Rpc"),
    }

    match build_command_dispatch(
        "studio",
        &[
            "ssh-config".into(),
            "--hostname".into(),
            "gpu.example.net".into(),
            "--port".into(),
            "2222".into(),
            "--user".into(),
            "ubuntu".into(),
            "--host-key-policy".into(),
            "accept_new".into(),
            "--default".into(),
        ],
        &opts,
    )
    .unwrap()
    {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "studio.ssh.configure");
            assert_eq!(payload["hostname"], "gpu.example.net");
            assert_eq!(payload["port"], "2222");
            assert_eq!(payload["username"], "ubuntu");
            assert_eq!(payload["host_key_policy"], "accept_new");
            assert_eq!(payload["set_as_default_mode"], "true");
        }
        _ => panic!("expected studio.ssh.configure Rpc"),
    }

    match build_command_dispatch("studio", &["ssh-probe".into(), "--host".into(), "pod1".into()], &opts).unwrap() {
        DispatchPlan::Rpc { method, payload } => {
            assert_eq!(method, "studio.ssh.probe");
            assert_eq!(payload["host_id"], "pod1");
        }
        _ => panic!("expected studio.ssh.probe Rpc"),
    }
}

#[test]
fn sidecar_cli_passthrough_and_local_serve_status_dispatch_cleanly() {
    let mut opts = CliGlobalOpts::default();
    opts.json_output = true;
    opts.workspace = Some("/tmp/ws-behavior".to_owned());

    match build_command_dispatch("behavior", &["list".into()], &opts).unwrap() {
        DispatchPlan::SidecarCli { args } => {
            assert_eq!(
                args,
                vec!["behavior", "list", "--workspace", "/tmp/ws-behavior", "--json"]
            );
        }
        other => panic!("expected SidecarCli for behavior, got {other:?}"),
    }

    for (cmd, args_in, expected) in [
        (
            "bench",
            vec!["prompts.json".to_owned(), "--model".to_owned(), "df-1".to_owned()],
            vec!["bench", "prompts.json", "--model", "df-1", "--json"],
        ),
        (
            "verify-bundle",
            vec!["bundle".to_owned(), "manifest.json".to_owned()],
            vec!["verify-bundle", "bundle", "manifest.json", "--json"],
        ),
        (
            "sandbox",
            vec!["check".to_owned(), "--policy".to_owned(), "p.json".to_owned()],
            vec!["sandbox", "check", "--policy", "p.json", "--json"],
        ),
        (
            "diagnose",
            vec!["--hardware-gate".to_owned()],
            vec!["diagnose", "--hardware-gate", "--workspace", "/tmp/ws-behavior", "--json"],
        ),
    ] {
        match build_command_dispatch(cmd, &args_in, &opts).unwrap() {
            DispatchPlan::SidecarCli { args } => assert_eq!(args, expected),
            other => panic!("expected SidecarCli for {cmd}, got {other:?}"),
        }
    }

    // Without --hardware-gate, `diagnose` falls back to diag RPC dispatch.
    match build_command_dispatch("diagnose", &["status".into()], &opts).unwrap() {
        DispatchPlan::Rpc { method, .. } => assert_eq!(method, "diagnostics.status"),
        other => panic!("expected diagnostics.status Rpc, got {other:?}"),
    }

    // `local-serve status` dispatches cleanly without editing local_serve_owner.rs.
    assert!(matches!(
        build_command_dispatch("local-serve", &["status".into()], &opts).unwrap(),
        DispatchPlan::LocalServeStatus
    ));
    assert!(matches!(
        build_command_dispatch("local-serve", &[], &opts).unwrap(),
        DispatchPlan::LocalServeStatus
    ));
    assert!(build_command_dispatch("local-serve", &["bogus".into()], &opts).is_err());

    let offline = crate::local_serve_bridge::offline_status_json(false);
    assert_eq!(offline["desktopRunning"], false);
    assert_eq!(offline["loaded"], false);
    assert_eq!(offline["httpServing"], false);

    let target = crate::cli_sidecar_passthrough::SidecarCliTarget::Binary(PathBuf::from(
        "/opt/dataforge/dataforge-sidecar",
    ));
    let cmd = crate::cli_sidecar_passthrough::build_sidecar_cli_command(
        &target,
        &["behavior".into(), "list".into()],
    );
    let argv: Vec<_> = cmd.get_args().map(|a| a.to_string_lossy().into_owned()).collect();
    assert_eq!(argv, vec!["--cli", "behavior", "list"]);
}
