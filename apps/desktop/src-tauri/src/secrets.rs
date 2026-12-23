//! OS Keychain secret storage, RAM-zeroized wrappers, and safe legacy `.secrets/` migration.

use secrecy::{ExposeSecret, SecretString};
use serde::Serialize;
#[cfg(test)]
use std::collections::HashMap;
use std::fs;
use std::io::{Read, Seek, Write};
use std::path::Path;
#[cfg(test)]
use std::sync::Mutex;
use zeroize::Zeroizing;

pub const KEYCHAIN_SERVICE: &str = "com.dataforge.desktop";
pub const SLOT_COLAB_TOKEN: &str = "colab_oauth_token";
pub const SLOT_GOOGLE_OAUTH_CLIENT: &str = "google_oauth_client";
pub const SLOT_HF_TOKEN: &str = "hf_token";
pub const SLOT_KAGGLE_CREDENTIALS: &str = "kaggle_credentials";
pub const WINDOWS_CREDENTIAL_MAX_BYTES: usize = 2560;
pub const STANDARD_SLOTS: &[&str] = &[
    SLOT_COLAB_TOKEN,
    SLOT_GOOGLE_OAUTH_CLIENT,
    SLOT_HF_TOKEN,
    SLOT_KAGGLE_CREDENTIALS,
];
const PAYLOAD_PREFIX: &str = "dfsec1:";

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SecretError {
    InvalidIdentifier(String),
    BackendFailure(String),
    MigrationFailed(String),
}

impl std::fmt::Display for SecretError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::InvalidIdentifier(msg) => write!(f, "invalid secret identifier: {msg}"),
            Self::BackendFailure(msg) => write!(f, "secret backend error: {msg}"),
            Self::MigrationFailed(msg) => write!(f, "secret migration failed: {msg}"),
        }
    }
}

impl std::error::Error for SecretError {}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct SecretSlotStatus {
    pub slot: String,
    pub present: bool,
    pub backend: String,
}

pub trait SecretBackend: Send + Sync {
    fn backend_name(&self) -> &'static str;
    fn get(&self, service: &str, account: &str) -> Result<Option<SecretString>, SecretError>;
    fn set(&self, service: &str, account: &str, value: &SecretString) -> Result<(), SecretError>;
    fn delete(&self, service: &str, account: &str) -> Result<bool, SecretError>;
}

pub fn validate_identifier(raw: &str, label: &str) -> Result<String, SecretError> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed.len() > 160 {
        return Err(SecretError::InvalidIdentifier(format!(
            "{label} must be 1..=160 characters"
        )));
    }
    if !trimmed
        .chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | ':' | '-'))
    {
        return Err(SecretError::InvalidIdentifier(format!(
            "{label} contains unsupported characters"
        )));
    }
    Ok(trimmed.to_owned())
}

pub fn ssh_key_slot(host_id: &str) -> Result<String, SecretError> {
    if host_id.is_empty()
        || host_id.len() > 64
        || host_id.starts_with('-')
        || !host_id
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-'))
    {
        return Err(SecretError::InvalidIdentifier(
            "invalid SSH host_id".to_owned(),
        ));
    }
    Ok(format!("ssh_key:{host_id}"))
}

pub fn validate_secret_slot(raw: &str) -> Result<String, SecretError> {
    let trimmed = raw.trim();
    if STANDARD_SLOTS.contains(&trimmed) {
        return Ok(trimmed.to_owned());
    }
    if let Some(rest) = trimmed.strip_prefix("ssh_key:") {
        if !rest.is_empty()
            && rest.len() <= 80
            && rest
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-'))
        {
            return Ok(trimmed.to_owned());
        }
    }
    Err(SecretError::InvalidIdentifier(
        "unsupported secret slot; expected colab_oauth_token, google_oauth_client, hf_token, or ssh_key:<host_id>"
            .to_owned(),
    ))
}

const B64URL_ALPHABET: &[u8; 64] =
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

fn b64url_encode(input: &[u8]) -> String {
    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
    for chunk in input.chunks(3) {
        let b0 = u32::from(chunk[0]);
        let b1 = if chunk.len() > 1 { u32::from(chunk[1]) } else { 0 };
        let b2 = if chunk.len() > 2 { u32::from(chunk[2]) } else { 0 };
        let n = (b0 << 16) | (b1 << 8) | b2;
        out.push(B64URL_ALPHABET[((n >> 18) & 0x3f) as usize] as char);
        out.push(B64URL_ALPHABET[((n >> 12) & 0x3f) as usize] as char);
        if chunk.len() > 1 {
            out.push(B64URL_ALPHABET[((n >> 6) & 0x3f) as usize] as char);
        } else {
            out.push('=');
        }
        if chunk.len() > 2 {
            out.push(B64URL_ALPHABET[(n & 0x3f) as usize] as char);
        } else {
            out.push('=');
        }
    }
    out
}

fn b64url_val(byte: u8) -> Option<u32> {
    match byte {
        b'A'..=b'Z' => Some(u32::from(byte - b'A')),
        b'a'..=b'z' => Some(u32::from(byte - b'a' + 26)),
        b'0'..=b'9' => Some(u32::from(byte - b'0' + 52)),
        b'-' | b'+' => Some(62),
        b'_' | b'/' => Some(63),
        _ => None,
    }
}

fn b64url_decode(encoded: &str) -> Result<Vec<u8>, SecretError> {
    let bytes: Vec<u8> = encoded
        .trim()
        .bytes()
        .filter(|b| !b.is_ascii_whitespace())
        .collect();
    if bytes.is_empty() {
        return Ok(Vec::new());
    }
    let unpadded = bytes.strip_suffix(b"==").or_else(|| bytes.strip_suffix(b"=")).unwrap_or(&bytes);
    if unpadded.len() % 4 == 1 {
        return Err(SecretError::BackendFailure("invalid dfsec1 base64url length".to_owned()));
    }
    let mut out = Vec::with_capacity(unpadded.len() * 3 / 4);
    for chunk in unpadded.chunks(4) {
        let v0 = b64url_val(chunk[0]).ok_or_else(|| SecretError::BackendFailure("invalid dfsec1 base64url char".to_owned()))?;
        let v1 = b64url_val(chunk[1]).ok_or_else(|| SecretError::BackendFailure("invalid dfsec1 base64url char".to_owned()))?;
        out.push(((v0 << 2) | (v1 >> 4)) as u8);
        if chunk.len() > 2 {
            let v2 = b64url_val(chunk[2]).ok_or_else(|| SecretError::BackendFailure("invalid dfsec1 base64url char".to_owned()))?;
            out.push((((v1 & 0x0f) << 4) | (v2 >> 2)) as u8);
            if chunk.len() > 3 {
                let v3 = b64url_val(chunk[3]).ok_or_else(|| SecretError::BackendFailure("invalid dfsec1 base64url char".to_owned()))?;
                out.push((((v2 & 0x03) << 6) | v3) as u8);
            }
        }
    }
    Ok(out)
}

pub fn encode_dfsec1(raw: &str) -> String {
    format!("{PAYLOAD_PREFIX}{}", b64url_encode(raw.as_bytes()))
}

pub fn decode_dfsec1(stored: &str) -> Result<String, SecretError> {
    let trimmed = stored.trim();
    if let Some(encoded) = trimmed.strip_prefix(PAYLOAD_PREFIX) {
        let bytes = Zeroizing::new(b64url_decode(encoded)?);
        let text = String::from_utf8(bytes.to_vec())
            .map_err(|_| SecretError::BackendFailure("decoded dfsec1 payload is not valid UTF-8".to_owned()))?;
        return Ok(text);
    }
    Ok(stored.to_owned())
}

const MAX_LEGACY_SECRET_BYTES: u64 = 1024 * 1024;

fn unsafe_legacy_file() -> SecretError {
    SecretError::MigrationFailed("unsafe or changed legacy secret file".to_owned())
}

fn wipe_open_legacy_file(path: &Path, mut file: fs::File) -> Result<bool, SecretError> {
    crate::discovery::validate_open_file(path, &file).map_err(|_| unsafe_legacy_file())?;
    let len = file.metadata().map_err(|_| unsafe_legacy_file())?.len();
    if len > MAX_LEGACY_SECRET_BYTES { return Err(unsafe_legacy_file()); }
    file.rewind().map_err(|_| unsafe_legacy_file())?;
    let chunk = [0u8; 4096];
    let mut remaining = len;
    while remaining > 0 {
        let n = remaining.min(chunk.len() as u64) as usize;
        file.write_all(&chunk[..n]).map_err(|_| unsafe_legacy_file())?;
        remaining -= n as u64;
    }
    file.sync_all().map_err(|_| unsafe_legacy_file())?;
    crate::discovery::validate_open_file(path, &file).map_err(|_| unsafe_legacy_file())?;
    // Windows denies deletion while our exclusive handle is open. The parent remains private.
    drop(file);
    fs::remove_file(path).map_err(|_| unsafe_legacy_file())?;
    Ok(true)
}

pub fn secure_wipe_file(path: &Path) -> Result<bool, SecretError> {
    match fs::symlink_metadata(path) {
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Ok(meta) if meta.file_type().is_symlink() || !meta.is_file() => return Ok(false),
        Err(_) => return Err(unsafe_legacy_file()),
        Ok(_) => (),
    }
    let file = crate::discovery::open_private_read_write(path).map_err(|_| unsafe_legacy_file())?;
    wipe_open_legacy_file(path, file)
}

#[derive(Default)]
pub struct OsKeyringBackend;

impl SecretBackend for OsKeyringBackend {
    fn backend_name(&self) -> &'static str {
        #[cfg(target_os = "macos")]
        {
            "macos_keychain"
        }
        #[cfg(target_os = "windows")]
        {
            "windows_credential_manager"
        }
        #[cfg(target_os = "linux")]
        {
            "linux_secret_service"
        }
        #[cfg(not(any(target_os = "macos", target_os = "windows", target_os = "linux")))]
        {
            "os_keyring"
        }
    }

    fn get(&self, service: &str, account: &str) -> Result<Option<SecretString>, SecretError> {
        let svc = validate_identifier(service, "service")?;
        let acc = validate_identifier(account, "account")?;
        let entry = canonical_entry(&svc, &acc).map_err(keyring_error)?;
        if let Some(value) = read_entry(&entry, false)? {
            return Ok(Some(value));
        }
        #[cfg(any(target_os = "windows", target_os = "linux"))]
        if let Some(value) = read_legacy_entry(&svc, &acc)? {
            self.set(&svc, &acc, &value)?;
            let verified = read_entry(&entry, false)?;
            if verified.as_ref().map(ExposeSecret::expose_secret) != Some(value.expose_secret()) {
                return Err(SecretError::MigrationFailed(
                    "keyring readback mismatch".to_owned(),
                ));
            }
            delete_legacy_entry(&svc, &acc)?;
            return Ok(Some(value));
        }
        Ok(None)
    }

    fn set(&self, service: &str, account: &str, value: &SecretString) -> Result<(), SecretError> {
        let svc = validate_identifier(service, "service")?;
        let acc = validate_identifier(account, "account")?;
        write_entry(&canonical_entry(&svc, &acc).map_err(keyring_error)?, value)
    }

    fn delete(&self, service: &str, account: &str) -> Result<bool, SecretError> {
        let svc = validate_identifier(service, "service")?;
        let acc = validate_identifier(account, "account")?;
        let canonical = delete_entry(&canonical_entry(&svc, &acc).map_err(keyring_error)?);
        // Attempt both even when one backend reports an error.
        #[cfg(any(target_os = "windows", target_os = "linux"))]
        let legacy = delete_legacy_entry(&svc, &acc);
        #[cfg(not(any(target_os = "windows", target_os = "linux")))]
        let legacy = Ok(false);
        Ok(canonical? | legacy?)
    }
}

fn keyring_error(err: keyring::Error) -> SecretError {
    SecretError::BackendFailure(err.to_string())
}

fn canonical_entry(service: &str, account: &str) -> keyring::Result<keyring::Entry> {
    #[cfg(target_os = "windows")]
    return keyring::Entry::new_with_target(&format!("{service}/{account}"), service, account);
    #[cfg(not(target_os = "windows"))]
    keyring::Entry::new(service, account)
}

fn decode_keyring_bytes(bytes: &[u8], legacy_utf16: bool) -> Result<String, SecretError> {
    if legacy_utf16 {
        if bytes.len() % 2 != 0 {
            return Err(SecretError::BackendFailure(
                "invalid legacy UTF-16LE payload".to_owned(),
            ));
        }
        let units = Zeroizing::new(
            bytes
                .chunks_exact(2)
                .map(|b| u16::from_le_bytes([b[0], b[1]]))
                .collect::<Vec<_>>(),
        );
        let stored = Zeroizing::new(String::from_utf16(&units).map_err(|_| {
            SecretError::BackendFailure("invalid legacy UTF-16LE payload".to_owned())
        })?);
        decode_dfsec1(&stored)
    } else {
        let stored = std::str::from_utf8(bytes)
            .map_err(|_| SecretError::BackendFailure("keyring payload is not UTF-8".to_owned()))?;
        decode_dfsec1(stored)
    }
}

fn read_entry(
    entry: &keyring::Entry,
    legacy_utf16: bool,
) -> Result<Option<SecretString>, SecretError> {
    match entry.get_secret() {
        Ok(bytes) => {
            let bytes = Zeroizing::new(bytes);
            let decoded = Zeroizing::new(decode_keyring_bytes(&bytes, legacy_utf16)?);
            Ok(Some(SecretString::from(decoded.as_str())))
        }
        Err(keyring::Error::NoEntry) => Ok(None),
        Err(err) => Err(keyring_error(err)),
    }
}

fn write_entry(entry: &keyring::Entry, value: &SecretString) -> Result<(), SecretError> {
    let encoded = Zeroizing::new(encode_dfsec1(value.expose_secret()));
    #[cfg(target_os = "windows")]
    if encoded.len() > WINDOWS_CREDENTIAL_MAX_BYTES {
        return Err(SecretError::BackendFailure("Secret payload exceeds Windows Credential Manager 2560-byte limit; use an Ed25519 SSH key instead of RSA 4096-bit".to_owned()));
    }
    entry.set_secret(encoded.as_bytes()).map_err(keyring_error)
}

fn delete_entry(entry: &keyring::Entry) -> Result<bool, SecretError> {
    match entry.delete_credential() {
        Ok(()) => Ok(true),
        Err(keyring::Error::NoEntry) => Ok(false),
        Err(err) => Err(keyring_error(err)),
    }
}

#[cfg(target_os = "windows")]
fn read_legacy_entry(service: &str, account: &str) -> Result<Option<SecretString>, SecretError> {
    read_entry(
        &keyring::Entry::new(service, account).map_err(keyring_error)?,
        true,
    )
}

#[cfg(target_os = "windows")]
fn delete_legacy_entry(service: &str, account: &str) -> Result<bool, SecretError> {
    delete_entry(&keyring::Entry::new(service, account).map_err(keyring_error)?)
}

// Python's old Linux store used service/account, which keyring's username search cannot find.
#[cfg(target_os = "linux")]
fn legacy_secret_tool(
    action: &str,
    service: &str,
    account: &str,
) -> Result<Option<Vec<u8>>, SecretError> {
    use std::process::{Command, Stdio};
    let result = Command::new("secret-tool")
        .args([action, "service", service, "account", account])
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output();
    match result {
        Ok(output) if output.status.success() => Ok(Some(output.stdout)),
        Ok(output) if output.status.code() == Some(1) => Ok(None),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(None),
        _ => Err(SecretError::BackendFailure(
            "legacy secret-tool operation failed".to_owned(),
        )),
    }
}

#[cfg(target_os = "linux")]
fn read_legacy_entry(service: &str, account: &str) -> Result<Option<SecretString>, SecretError> {
    let Some(bytes) = legacy_secret_tool("lookup", service, account)? else {
        return Ok(None);
    };
    let bytes = Zeroizing::new(bytes);
    let raw = std::str::from_utf8(&bytes).map_err(|_| {
        SecretError::BackendFailure("legacy keyring payload is not UTF-8".to_owned())
    })?;
    let value = Zeroizing::new(decode_dfsec1(raw.trim_end_matches(['\r', '\n']))?);
    Ok(Some(SecretString::from(value.as_str())))
}

#[cfg(target_os = "linux")]
fn delete_legacy_entry(service: &str, account: &str) -> Result<bool, SecretError> {
    Ok(legacy_secret_tool("clear", service, account)?.is_some())
}

#[cfg(test)]
#[derive(Default)]
pub struct MemorySecretBackend {
    entries: Mutex<HashMap<(String, String), String>>,
}

#[cfg(test)]
impl SecretBackend for MemorySecretBackend {
    fn backend_name(&self) -> &'static str {
        "memory"
    }

    fn get(&self, service: &str, account: &str) -> Result<Option<SecretString>, SecretError> {
        let svc = validate_identifier(service, "service")?;
        let acc = validate_identifier(account, "account")?;
        let guard = self.entries.lock().unwrap_or_else(|e| e.into_inner());
        Ok(guard.get(&(svc, acc)).cloned().map(SecretString::from))
    }

    fn set(&self, service: &str, account: &str, value: &SecretString) -> Result<(), SecretError> {
        let svc = validate_identifier(service, "service")?;
        let acc = validate_identifier(account, "account")?;
        let mut guard = self.entries.lock().unwrap_or_else(|e| e.into_inner());
        guard.insert((svc, acc), value.expose_secret().to_owned());
        Ok(())
    }

    fn delete(&self, service: &str, account: &str) -> Result<bool, SecretError> {
        let svc = validate_identifier(service, "service")?;
        let acc = validate_identifier(account, "account")?;
        let mut guard = self.entries.lock().unwrap_or_else(|e| e.into_inner());
        Ok(guard.remove(&(svc, acc)).is_some())
    }
}

pub struct WorkspaceSecretManager<B: SecretBackend = OsKeyringBackend> {
    service: String,
    workspace_id: String,
    backend: B,
}

impl WorkspaceSecretManager<OsKeyringBackend> {
    pub fn for_workspace(workspace: &Path) -> Self {
        Self::with_backend(workspace, OsKeyringBackend)
    }
}

impl<B: SecretBackend> WorkspaceSecretManager<B> {
    pub fn with_backend(workspace: &Path, backend: B) -> Self {
        use sha2::{Digest, Sha256};
        let canonical = fs::canonicalize(workspace).unwrap_or_else(|_| workspace.to_path_buf());
        let canonical_str = canonical.to_string_lossy();
        let normalized_str = canonical_str.strip_prefix(r"\\?\").unwrap_or(&canonical_str);
        let digest = Sha256::digest(normalized_str.as_bytes());
        let hex: String = digest.iter().take(8).map(|b| format!("{b:02x}")).collect();
        Self {
            service: KEYCHAIN_SERVICE.to_owned(),
            workspace_id: hex,
            backend,
        }
    }

    pub fn backend_name(&self) -> &'static str {
        self.backend.backend_name()
    }

    fn account_key(&self, slot: &str) -> Result<String, SecretError> {
        let validated = validate_identifier(slot, "slot")?;
        Ok(format!("{}:{validated}", self.workspace_id))
    }

    pub fn set_secret(&self, slot: &str, value: SecretString) -> Result<(), SecretError> {
        let account = self.account_key(slot)?;
        self.backend.set(&self.service, &account, &value)
    }

    pub fn get_secret(&self, slot: &str) -> Result<Option<SecretString>, SecretError> {
        let account = self.account_key(slot)?;
        self.backend.get(&self.service, &account)
    }

    pub fn delete_secret(&self, slot: &str) -> Result<bool, SecretError> {
        let account = self.account_key(slot)?;
        self.backend.delete(&self.service, &account)
    }

    pub fn status(&self, slot: &str) -> Result<SecretSlotStatus, SecretError> {
        let present = self.get_secret(slot)?.is_some();
        Ok(SecretSlotStatus {
            slot: slot.to_owned(),
            present,
            backend: self.backend_name().to_owned(),
        })
    }

    pub fn migrate_legacy_secret_file(
        &self,
        slot: &str,
        legacy_path: &Path,
    ) -> Result<bool, SecretError> {
        let meta = match fs::symlink_metadata(legacy_path) {
            Ok(m) => m,
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(false),
            Err(err) => {
                return Err(SecretError::MigrationFailed(format!(
                    "unable to inspect legacy file: {err}"
                )))
            }
        };
        if meta.file_type().is_symlink() || !meta.is_file() {
            return Ok(false);
        }
        let mut file = crate::discovery::open_private_read_write(legacy_path)
            .map_err(|_| unsafe_legacy_file())?;
        let mut raw_bytes = Zeroizing::new(Vec::new());
        Read::by_ref(&mut file).take(MAX_LEGACY_SECRET_BYTES + 1)
            .read_to_end(&mut raw_bytes).map_err(|_| unsafe_legacy_file())?;
        if raw_bytes.len() as u64 > MAX_LEGACY_SECRET_BYTES { return Err(unsafe_legacy_file()); }
        let text = Zeroizing::new(String::from_utf8(raw_bytes.to_vec()).map_err(|_| {
            SecretError::MigrationFailed("legacy secret file is not valid UTF-8".to_owned())
        })?);
        if text.trim().is_empty() {
            return Ok(false);
        }
        let secret = SecretString::from(text.as_str());
        self.set_secret(slot, secret)?;
        let readback = self.get_secret(slot)?.ok_or_else(|| {
            SecretError::MigrationFailed("secret verification readback returned None".to_owned())
        })?;
        if readback.expose_secret() != text.as_str() {
            return Err(SecretError::MigrationFailed(
                "secret verification readback mismatch".to_owned(),
            ));
        }
        wipe_open_legacy_file(legacy_path, file)?;
        Ok(true)
    }
}

fn read_configured_ssh_slot(workspace: &Path) -> Option<String> {
    let cfg_path = workspace.join("studio").join("config.json");
    let raw = fs::read_to_string(cfg_path).ok()?;
    let parsed: serde_json::Value = serde_json::from_str(&raw).ok()?;
    let host_id = parsed
        .get("ssh_host")
        .and_then(|v| v.get("host_id"))
        .and_then(serde_json::Value::as_str)
        .unwrap_or("default");
    ssh_key_slot(host_id).ok()
}

pub fn handle_secret_rpc_with_manager<B: SecretBackend>(
    mgr: &WorkspaceSecretManager<B>,
    workspace: &Path,
    method: &str,
    payload: &serde_json::Value,
) -> Result<serde_json::Value, (String, String)> {
    match method {
        "secrets.status" => {
            let requested = payload
                .get("slot")
                .and_then(serde_json::Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty());
            let mut slots_to_check: Vec<String> = Vec::new();
            if let Some(raw_slot) = requested {
                let valid = validate_secret_slot(raw_slot)
                    .map_err(|err| ("DF618".to_owned(), err.to_string()))?;
                slots_to_check.push(valid);
            } else {
                for &slot in STANDARD_SLOTS {
                    slots_to_check.push(slot.to_owned());
                }
                let ssh_slot = read_configured_ssh_slot(workspace)
                    .unwrap_or_else(|| "ssh_key:default".to_owned());
                if !slots_to_check.contains(&ssh_slot) {
                    slots_to_check.push(ssh_slot);
                }
            }
            let mut statuses = Vec::with_capacity(slots_to_check.len());
            for slot in slots_to_check {
                let st = mgr
                    .status(&slot)
                    .map_err(|err| ("DF099".to_owned(), err.to_string()))?;
                statuses.push(st);
            }
            Ok(serde_json::json!({
                "backend": mgr.backend_name(),
                "windows_max_blob_bytes": WINDOWS_CREDENTIAL_MAX_BYTES,
                "slots": statuses,
            }))
        }
        "secrets.set" => {
            let raw_slot = payload
                .get("slot")
                .and_then(serde_json::Value::as_str)
                .ok_or_else(|| ("DF618".to_owned(), "slot is required".to_owned()))?;
            let slot = validate_secret_slot(raw_slot)
                .map_err(|err| ("DF618".to_owned(), err.to_string()))?;
            let raw_val = payload
                .get("value")
                .and_then(serde_json::Value::as_str)
                .ok_or_else(|| ("DF618".to_owned(), "value must be a non-empty string".to_owned()))?;
            if raw_val.is_empty() || raw_val.len() > 16384 || raw_val.contains('\0') {
                return Err((
                    "DF618".to_owned(),
                    "secret value must be 1..=16384 chars without NUL".to_owned(),
                ));
            }
            let secret = SecretString::from(raw_val);
            let encoded_bytes = encode_dfsec1(secret.expose_secret()).len();
            let windows_compatible = encoded_bytes <= WINDOWS_CREDENTIAL_MAX_BYTES;
            let warning: Option<String> = if !windows_compatible {
                let hint = if slot.starts_with("ssh_key:") {
                    " Use an Ed25519 SSH key instead of RSA 4096-bit for Windows Credential Manager compatibility."
                } else {
                    ""
                };
                Some(format!(
                    "Secret payload ({encoded_bytes} encoded bytes) exceeds Windows Credential Manager {WINDOWS_CREDENTIAL_MAX_BYTES}-byte limit.{hint}"
                ))
            } else {
                None
            };
            mgr.set_secret(&slot, secret)
                .map_err(|err| ("DF099".to_owned(), err.to_string()))?;
            Ok(serde_json::json!({
                "slot": slot,
                "present": true,
                "backend": mgr.backend_name(),
                "encoded_bytes": encoded_bytes,
                "windows_compatible": windows_compatible,
                "warning": warning,
            }))
        }
        "secrets.delete" => {
            let raw_slot = payload
                .get("slot")
                .and_then(serde_json::Value::as_str)
                .ok_or_else(|| ("DF618".to_owned(), "slot is required".to_owned()))?;
            let slot = validate_secret_slot(raw_slot)
                .map_err(|err| ("DF618".to_owned(), err.to_string()))?;
            let deleted = mgr
                .delete_secret(&slot)
                .map_err(|err| ("DF099".to_owned(), err.to_string()))?;
            Ok(serde_json::json!({
                "slot": slot,
                "deleted": deleted,
                "present": false,
                "backend": mgr.backend_name(),
            }))
        }
        _ => Err((
            "DF619".to_owned(),
            format!("Unsupported secrets RPC method: {method}"),
        )),
    }
}

pub fn handle_secret_rpc(
    workspace: &Path,
    method: &str,
    payload: &serde_json::Value,
) -> Result<serde_json::Value, (String, String)> {
    let mgr = WorkspaceSecretManager::for_workspace(workspace);
    handle_secret_rpc_with_manager(&mgr, workspace, method, payload)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn unique_temp_dir(label: &str) -> std::path::PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "dataforge-secrets-test-{label}-{}-{nanos}",
            std::process::id()
        ));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn keyring_wire_bytes_are_padded_base64url_utf8() {
        let entry =
            keyring::Entry::new_with_credential(Box::new(keyring::mock::MockCredential::default()));
        for (value, encoded) in [
            ("a", "dfsec1:YQ=="),
            ("ab", "dfsec1:YWI="),
            ("abc", "dfsec1:YWJj"),
            ("\u{ffff}", "dfsec1:77-_"),
        ] {
            write_entry(&entry, &SecretString::from(value)).unwrap();
            assert_eq!(entry.get_secret().unwrap(), encoded.as_bytes());
            assert_eq!(
                read_entry(&entry, false).unwrap().unwrap().expose_secret(),
                value
            );
        }
        assert!(delete_entry(&entry).unwrap());
        assert!(!delete_entry(&entry).unwrap());
        assert!(read_entry(&entry, false).unwrap().is_none());
    }

    #[test]
    fn legacy_windows_bytes_decode_utf16le_before_dfsec1() {
        let entry =
            keyring::Entry::new_with_credential(Box::new(keyring::mock::MockCredential::default()));
        for value in [
            "plain legacy 日本語",
            "dfsec1:YWJj",
            "private key\nline two\n",
        ] {
            let bytes: Vec<u8> = value.encode_utf16().flat_map(u16::to_le_bytes).collect();
            entry.set_secret(&bytes).unwrap();
            assert_eq!(
                read_entry(&entry, true).unwrap().unwrap().expose_secret(),
                decode_dfsec1(value).unwrap()
            );
        }
        assert!(decode_keyring_bytes(&[0xff], true).is_err());
        assert!(decode_keyring_bytes(&[0x00, 0xd8], true).is_err());
        assert!(decode_keyring_bytes(&[0xff], false).is_err());
    }

    #[test]
    fn configured_ssh_host_keeps_punctuation_in_secret_account() {
        let dir = unique_temp_dir("ssh-host");
        fs::create_dir_all(dir.join("studio")).unwrap();
        for host in [".gpu_", "_gpu.host-1.", &"a".repeat(64)] {
            fs::write(
                dir.join("studio/config.json"),
                serde_json::json!({"ssh_host":{"host_id":host}}).to_string(),
            )
            .unwrap();
            assert_eq!(
                read_configured_ssh_slot(&dir).unwrap(),
                format!("ssh_key:{host}")
            );
        }
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn secret_string_redacts_debug_and_roundtrips_via_manager() {
        let dir = unique_temp_dir("roundtrip");
        let mgr = WorkspaceSecretManager::with_backend(&dir, MemorySecretBackend::default());
        let raw = SecretString::from("hf_super_secret_token_987654321");
        let debug_repr = format!("{raw:?}");
        assert!(!debug_repr.contains("hf_super_secret"));
        assert!(debug_repr.contains("REDACTED"));

        mgr.set_secret(SLOT_HF_TOKEN, raw).unwrap();
        let st = mgr.status(SLOT_HF_TOKEN).unwrap();
        assert!(st.present);
        assert_eq!(st.backend, "memory");

        let loaded = mgr.get_secret(SLOT_HF_TOKEN).unwrap().unwrap();
        assert_eq!(loaded.expose_secret(), "hf_super_secret_token_987654321");
        assert!(mgr.delete_secret(SLOT_HF_TOKEN).unwrap());
        assert!(mgr.get_secret(SLOT_HF_TOKEN).unwrap().is_none());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn rejects_invalid_identifiers_and_preserves_validated_ssh_slots() {
        assert!(validate_identifier("", "slot").is_err());
        assert!(validate_identifier("bad\nslot", "slot").is_err());
        assert!(validate_identifier("bad\"quote", "slot").is_err());
        assert!(ssh_key_slot("my gpu host#1").is_err());
        for host in ["...", "_gpu.host-1_", ".host", "host."] {
            assert_eq!(ssh_key_slot(host).unwrap(), format!("ssh_key:{host}"));
            assert_eq!(
                validate_secret_slot(&format!("ssh_key:{host}")).unwrap(),
                format!("ssh_key:{host}")
            );
        }
        for host in ["-host", " host", "host ", &"a".repeat(65)] {
            assert!(ssh_key_slot(host).is_err());
        }
    }

    #[test]
    fn migrates_legacy_secret_file_and_wipes_plaintext_on_success() {
        let dir = unique_temp_dir("migrate");
        let secrets_dir = dir.join(".secrets");
        crate::discovery::prepare_directory(&secrets_dir).unwrap();
        let legacy = secrets_dir.join("colab_token.json");
        crate::discovery::open_private(&legacy, true).unwrap()
            .write_all(b"{\"access_token\":\"ya29.legacy-secret\"}\n").unwrap();

        let mgr = WorkspaceSecretManager::with_backend(&dir, MemorySecretBackend::default());
        let migrated = mgr
            .migrate_legacy_secret_file(SLOT_COLAB_TOKEN, &legacy)
            .unwrap();
        assert!(migrated);
        assert!(!legacy.exists());

        let stored = mgr.get_secret(SLOT_COLAB_TOKEN).unwrap().unwrap();
        assert!(stored.expose_secret().contains("ya29.legacy-secret"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(unix)]
    #[test]
    fn legacy_migration_and_wipe_reject_links_and_changed_file_identity() {
        use std::os::unix::fs::symlink;
        let root = unique_temp_dir("legacy-links");
        let private = root.join("private");
        crate::discovery::prepare_directory(&private).unwrap();
        let original = private.join("original");
        crate::discovery::open_private(&original, true).unwrap().write_all(b"original").unwrap();
        let linked = private.join("linked");
        fs::hard_link(&original, &linked).unwrap();
        let mgr = WorkspaceSecretManager::with_backend(&root, MemorySecretBackend::default());
        assert!(mgr.migrate_legacy_secret_file(SLOT_HF_TOKEN, &linked).is_err());
        assert!(secure_wipe_file(&linked).is_err());
        assert_eq!(fs::read(&original).unwrap(), b"original");
        assert!(mgr.get_secret(SLOT_HF_TOKEN).unwrap().is_none());
        fs::remove_file(&linked).unwrap();
        symlink(&original, &linked).unwrap();
        assert!(!secure_wipe_file(&linked).unwrap());
        assert!(!mgr.migrate_legacy_secret_file(SLOT_HF_TOKEN, &linked).unwrap());
        assert_eq!(fs::read(&original).unwrap(), b"original");
        fs::remove_file(&linked).unwrap();

        let opened = crate::discovery::open_private_read_write(&original).unwrap();
        fs::rename(&original, &linked).unwrap();
        crate::discovery::open_private(&original, true).unwrap().write_all(b"replacement").unwrap();
        assert!(wipe_open_legacy_file(&original, opened).is_err());
        assert_eq!(fs::read(&original).unwrap(), b"replacement");
        assert_eq!(fs::read(&linked).unwrap(), b"original");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn legacy_secret_read_and_wipe_have_a_size_limit() {
        let root = unique_temp_dir("legacy-limit");
        let private = root.join("private");
        crate::discovery::prepare_directory(&private).unwrap();
        let path = private.join("large");
        crate::discovery::open_private(&path, true).unwrap().set_len(MAX_LEGACY_SECRET_BYTES + 1).unwrap();
        let mgr = WorkspaceSecretManager::with_backend(&root, MemorySecretBackend::default());
        assert!(mgr.migrate_legacy_secret_file(SLOT_HF_TOKEN, &path).is_err());
        assert!(secure_wipe_file(&path).is_err());
        assert!(mgr.get_secret(SLOT_HF_TOKEN).unwrap().is_none());
        assert_eq!(fs::metadata(path).unwrap().len(), MAX_LEGACY_SECRET_BYTES + 1);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn dfsec1_roundtrips_multiline_ed25519_key_and_validates_slots() {
        let key = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmU=\n-----END OPENSSH PRIVATE KEY-----\n";
        let encoded = encode_dfsec1(key);
        assert!(encoded.starts_with("dfsec1:"));
        assert_eq!(decode_dfsec1(&encoded).unwrap(), key);
        assert_eq!(decode_dfsec1("plain-legacy").unwrap(), "plain-legacy");

        assert_eq!(validate_secret_slot(SLOT_HF_TOKEN).unwrap(), SLOT_HF_TOKEN);
        assert_eq!(validate_secret_slot("ssh_key:runpod_a100").unwrap(), "ssh_key:runpod_a100");
        assert!(validate_secret_slot("arbitrary_slot").is_err());
        assert!(validate_secret_slot("ssh_key:bad/slot").is_err());
    }

    #[test]
    fn handle_secret_rpc_manages_slots_never_echoes_value_and_warns_above_windows_limit() {
        let dir = unique_temp_dir("rpc");
        let mgr = WorkspaceSecretManager::with_backend(&dir, MemorySecretBackend::default());

        let initial = handle_secret_rpc_with_manager(
            &mgr,
            &dir,
            "secrets.status",
            &serde_json::json!({}),
        )
        .unwrap();
        assert_eq!(initial["backend"], "memory");
        assert_eq!(initial["windows_max_blob_bytes"], 2560);
        let slots = initial["slots"].as_array().unwrap();
        assert!(slots.iter().any(|s| s["slot"] == "ssh_key:default" && s["present"] == false));

        let ed25519 = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAC3NzaC1lZDI1NTE5AAAA\n-----END OPENSSH PRIVATE KEY-----\n";
        let set_res = handle_secret_rpc_with_manager(
            &mgr,
            &dir,
            "secrets.set",
            &serde_json::json!({ "slot": "ssh_key:default", "value": ed25519 }),
        )
        .unwrap();
        assert_eq!(set_res["present"], true);
        assert_eq!(set_res["windows_compatible"], true);
        assert!(set_res["warning"].is_null());
        assert!(!serde_json::to_string(&set_res).unwrap().contains("OPENSSH PRIVATE KEY"));

        let oversized_rsa = "R".repeat(2400);
        let warn_res = handle_secret_rpc_with_manager(
            &mgr,
            &dir,
            "secrets.set",
            &serde_json::json!({ "slot": "ssh_key:rsa_host", "value": oversized_rsa }),
        )
        .unwrap();
        assert_eq!(warn_res["windows_compatible"], false);
        assert!(warn_res["warning"].as_str().unwrap().contains("Ed25519"));

        let del_res = handle_secret_rpc_with_manager(
            &mgr,
            &dir,
            "secrets.delete",
            &serde_json::json!({ "slot": "ssh_key:default" }),
        )
        .unwrap();
        assert_eq!(del_res["deleted"], true);
        assert_eq!(del_res["present"], false);
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(target_os = "windows")]
    #[test]
    fn live_windows_migrates_legacy_utf16_and_delete_removes_both_targets() {
        let account = format!("ci_migrate_{}", uuid::Uuid::new_v4());
        let backend = OsKeyringBackend;
        let legacy = keyring::Entry::new(KEYCHAIN_SERVICE, &account).unwrap();
        let canonical = keyring::Entry::new_with_target(
            &format!("{KEYCHAIN_SERVICE}/{account}"),
            KEYCHAIN_SERVICE,
            &account,
        )
        .unwrap();
        let value = "legacy 日本語\nkey\n";
        legacy.set_password(&encode_dfsec1(value)).unwrap();
        let loaded = backend.get(KEYCHAIN_SERVICE, &account);
        let canonical_bytes = canonical.get_secret();
        let legacy_gone = matches!(legacy.get_secret(), Err(keyring::Error::NoEntry));
        // Recreate a stale legacy copy to exercise explicit deletion of both entries.
        legacy.set_password("stale legacy copy").unwrap();
        let deleted = backend.delete(KEYCHAIN_SERVICE, &account);
        assert_eq!(loaded.unwrap().unwrap().expose_secret(), value);
        assert_eq!(canonical_bytes.unwrap(), encode_dfsec1(value).as_bytes());
        assert!(legacy_gone);
        assert!(deleted.unwrap());
        assert!(matches!(
            canonical.get_secret(),
            Err(keyring::Error::NoEntry)
        ));
        assert!(matches!(legacy.get_secret(), Err(keyring::Error::NoEntry)));
    }

    #[cfg(target_os = "windows")]
    #[test]
    fn live_windows_credential_manager_roundtrip() {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos();
        let account = format!("ci_win_rust_{}_{nanos}", std::process::id());
        let backend = OsKeyringBackend::default();
        assert_eq!(backend.backend_name(), "windows_credential_manager");
        backend
            .set(
                KEYCHAIN_SERVICE,
                &account,
                &SecretString::from("df_win_rust_secret_ok"),
            )
            .unwrap();
        let read_back = backend.get(KEYCHAIN_SERVICE, &account);
        let deleted = backend.delete(KEYCHAIN_SERVICE, &account);
        let after_delete = backend.get(KEYCHAIN_SERVICE, &account);

        assert_eq!(
            read_back.unwrap().unwrap().expose_secret(),
            "df_win_rust_secret_ok"
        );
        assert!(deleted.unwrap());
        assert!(after_delete.unwrap().is_none());
    }
}
