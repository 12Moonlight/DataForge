fn main() {
    println!("cargo:rerun-if-env-changed=DATAFORGE_MINISIGN_PUBKEY");
    if std::env::var("PROFILE").as_deref() == Ok("release") {
        assert!(
            std::env::var("DATAFORGE_MINISIGN_PUBKEY")
                .is_ok_and(|key| !key.trim().is_empty()),
            "release builds require DATAFORGE_MINISIGN_PUBKEY for trusted updates"
        );
    }
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("macos") {
        use std::process::Command;
        println!("cargo:rerun-if-changed=src/voice_stt.m");
        let out = std::path::PathBuf::from(std::env::var_os("OUT_DIR").unwrap());
        let object = out.join("voice_stt.o");
        let status = Command::new("clang")
            .args(["-c", "-fobjc-arc", "-O2", "-g0", "-o"])
            .arg(&object)
            .arg("src/voice_stt.m")
            .status()
            .expect("failed to launch clang for macOS dictation");
        assert!(status.success(), "clang failed compiling voice_stt.m: {status}");
        let status = Command::new("ar")
            .arg("rcs")
            .arg(out.join("libdf_voice_stt.a"))
            .arg(object)
            .status()
            .expect("failed to launch ar for macOS dictation");
        assert!(status.success(), "ar failed archiving voice_stt.o: {status}");
        println!("cargo:rustc-link-search=native={}", out.display());
        println!("cargo:rustc-link-lib=static=df_voice_stt");
        for framework in ["Foundation", "AVFoundation", "Speech"] {
            println!("cargo:rustc-link-lib=framework={framework}");
        }
    }
    tauri_build::build()
}
