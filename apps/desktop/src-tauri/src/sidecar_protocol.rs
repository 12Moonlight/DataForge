use super::{
    bounded_json, diagnostic_severity, diagnostic_summary, BridgeFault, FrameMessage,
    PluginInvocationDiagnostic, SidecarResponse, MAX_FRAME, PROTOCOL,
};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Number, Value};
use std::io::{self, Read};
use std::sync::mpsc::SyncSender;

pub(super) struct StrictJson(Value);

impl StrictJson {
    pub(super) fn into_value(self) -> Value {
        self.0
    }
}

impl<'de> Deserialize<'de> for StrictJson {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        struct JsonVisitor;

        impl<'de> serde::de::Visitor<'de> for JsonVisitor {
            type Value = StrictJson;

            fn expecting(&self, formatter: &mut std::fmt::Formatter) -> std::fmt::Result {
                formatter.write_str("a JSON value without duplicate object keys")
            }

            fn visit_unit<E>(self) -> Result<Self::Value, E>
            where
                E: serde::de::Error,
            {
                Ok(StrictJson(Value::Null))
            }

            fn visit_none<E>(self) -> Result<Self::Value, E>
            where
                E: serde::de::Error,
            {
                Ok(StrictJson(Value::Null))
            }

            fn visit_bool<E>(self, value: bool) -> Result<Self::Value, E>
            where
                E: serde::de::Error,
            {
                Ok(StrictJson(Value::Bool(value)))
            }

            fn visit_i64<E>(self, value: i64) -> Result<Self::Value, E>
            where
                E: serde::de::Error,
            {
                Ok(StrictJson(Value::Number(Number::from(value))))
            }

            fn visit_u64<E>(self, value: u64) -> Result<Self::Value, E>
            where
                E: serde::de::Error,
            {
                Ok(StrictJson(Value::Number(Number::from(value))))
            }

            fn visit_f64<E>(self, value: f64) -> Result<Self::Value, E>
            where
                E: serde::de::Error,
            {
                Number::from_f64(value)
                    .map(|number| StrictJson(Value::Number(number)))
                    .ok_or_else(|| E::custom("non-finite JSON number"))
            }

            fn visit_str<E>(self, value: &str) -> Result<Self::Value, E>
            where
                E: serde::de::Error,
            {
                Ok(StrictJson(Value::String(value.to_owned())))
            }

            fn visit_string<E>(self, value: String) -> Result<Self::Value, E>
            where
                E: serde::de::Error,
            {
                Ok(StrictJson(Value::String(value)))
            }

            fn visit_seq<A>(self, mut seq: A) -> Result<Self::Value, A::Error>
            where
                A: serde::de::SeqAccess<'de>,
            {
                let mut values = Vec::new();
                while let Some(value) = seq.next_element::<StrictJson>()? {
                    values.push(value.into_value());
                }
                Ok(StrictJson(Value::Array(values)))
            }

            fn visit_map<A>(self, mut map: A) -> Result<Self::Value, A::Error>
            where
                A: serde::de::MapAccess<'de>,
            {
                let mut values = Map::new();
                while let Some(key) = map.next_key::<String>()? {
                    if values.contains_key(&key) {
                        return Err(serde::de::Error::custom("duplicate object key"));
                    }
                    values.insert(key, map.next_value::<StrictJson>()?.into_value());
                }
                Ok(StrictJson(Value::Object(values)))
            }
        }

        deserializer.deserialize_any(JsonVisitor)
    }
}

pub(super) fn read_frames<R: Read>(mut reader: R, sender: SyncSender<FrameMessage>) {
    loop {
        match read_frame(&mut reader) {
            Ok(Some(frame)) => {
                if sender.send(Ok(Some(frame))).is_err() {
                    return;
                }
            }
            Ok(None) => {
                let _ = sender.send(Ok(None));
                return;
            }
            Err(code) => {
                let _ = sender.send(Err(code));
                return;
            }
        }
    }
}

pub(super) fn drain_stderr<R: Read>(mut reader: R) {
    let mut buffer = [0_u8; 4096];
    loop {
        match reader.read(&mut buffer) {
            Ok(0) | Err(_) => return,
            Ok(_) => {} // Drop bounded operational output; never surface secrets or paths.
        }
    }
}

pub(super) fn read_frame<R: Read>(reader: &mut R) -> Result<Option<Vec<u8>>, &'static str> {
    let mut prefix = [0_u8; 4];
    let mut read = 0;
    while read < prefix.len() {
        match reader.read(&mut prefix[read..]) {
            Ok(0) if read == 0 => return Ok(None),
            Ok(0) => return Err("DF615"),
            Ok(count) => read += count,
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(_) => return Err("DF625"),
        }
    }
    let size = u32::from_be_bytes(prefix) as usize;
    if size == 0 {
        return Err("DF615");
    }
    if size > MAX_FRAME {
        return Err("DF616");
    }
    let mut payload = vec![0_u8; size];
    reader.read_exact(&mut payload).map_err(|error| {
        if error.kind() == io::ErrorKind::UnexpectedEof {
            "DF615"
        } else {
            "DF625"
        }
    })?;
    Ok(Some(payload))
}

#[cfg(test)]
pub(super) fn encode_frame(payload: &[u8]) -> Result<Vec<u8>, &'static str> {
    if payload.is_empty() {
        return Err("DF615");
    }
    if payload.len() > MAX_FRAME {
        return Err("DF616");
    }
    let size = u32::try_from(payload.len()).map_err(|_| "DF616")?;
    let mut frame = Vec::with_capacity(4 + payload.len());
    frame.extend_from_slice(&size.to_be_bytes());
    frame.extend_from_slice(payload);
    Ok(frame)
}

pub(super) fn encode_json_frame<T: Serialize + ?Sized>(value: &T) -> Result<Vec<u8>, BridgeFault> {
    let mut frame = Vec::with_capacity(128);
    frame.extend_from_slice(&[0; 4]);
    let mut bounded = bounded_json::BoundedWriter::new(&mut frame, MAX_FRAME);
    if serde_json::to_writer(&mut bounded, value).is_err() {
        return Err(BridgeFault(if bounded.exceeded { "DF616" } else { "DF629" }));
    }
    let size = frame.len() - 4;
    if size == 0 {
        return Err(BridgeFault("DF615"));
    }
    if size > MAX_FRAME {
        return Err(BridgeFault("DF616"));
    }
    frame[..4].copy_from_slice(&(size as u32).to_be_bytes());
    Ok(frame)
}

pub(super) fn parse_strict_json(payload: &[u8]) -> Result<Value, BridgeFault> {
    let mut deserializer = serde_json::Deserializer::from_slice(payload);
    let value = StrictJson::deserialize(&mut deserializer)
        .map_err(|_| BridgeFault("DF627"))?
        .into_value();
    deserializer.end().map_err(|_| BridgeFault("DF627"))?;
    Ok(value)
}

fn object_has_exact_keys(value: &Value, keys: &[&str]) -> bool {
    let Some(object) = value.as_object() else {
        return false;
    };
    object.len() == keys.len() && keys.iter().all(|key| object.contains_key(*key))
}

pub(super) fn validate_ready(payload: &[u8]) -> Result<(), BridgeFault> {
    let value = parse_strict_json(payload)?;
    if !object_has_exact_keys(&value, &["protocol", "type", "dataforge_version"])
        || value.get("protocol").and_then(Value::as_str) != Some(PROTOCOL)
        || value.get("type").and_then(Value::as_str) != Some("ready")
        || value
            .get("dataforge_version")
            .and_then(Value::as_str)
            .is_none_or(|version| version.is_empty() || version.len() > 32)
    {
        return Err(BridgeFault("DF622"));
    }
    Ok(())
}

pub(super) fn parse_response(payload: &[u8], expected_id: &str) -> Result<SidecarResponse, BridgeFault> {
    let mut value = parse_strict_json(payload)?;
    if !object_has_exact_keys(
        &value,
        &["protocol", "type", "id", "ok", "result", "diagnostics"],
    ) || value.get("protocol").and_then(Value::as_str) != Some(PROTOCOL)
        || value.get("type").and_then(Value::as_str) != Some("response")
        || value.get("id").and_then(Value::as_str) != Some(expected_id)
    {
        return Err(BridgeFault("DF627"));
    }
    let ok = value
        .get("ok")
        .and_then(Value::as_bool)
        .ok_or(BridgeFault("DF627"))?;
    let diagnostics = value
        .get("diagnostics")
        .and_then(Value::as_array)
        .ok_or(BridgeFault("DF627"))?;
    if ok {
        if !diagnostics.is_empty() || !value.get("result").is_some_and(Value::is_object) {
            return Err(BridgeFault("DF627"));
        }
        return Ok(SidecarResponse::Success(value["result"].take()));
    }
    if !value.get("result").is_some_and(Value::is_null) || diagnostics.len() != 1 {
        return Err(BridgeFault("DF627"));
    }
    let diagnostic = &diagnostics[0];
    let raw_code = diagnostic
        .get("code")
        .and_then(Value::as_str)
        .ok_or(BridgeFault("DF627"))?;
    let code = diagnostic_code(raw_code).ok_or(BridgeFault("DF627"))?;
    let has_details = diagnostic.get("details").is_some();
    if (!has_details && !object_has_exact_keys(diagnostic, &["code", "severity", "summary"]))
        || (has_details
            && (code != "DF910"
                || !object_has_exact_keys(
                    diagnostic,
                    &["code", "severity", "summary", "details"],
                )))
    {
        return Err(BridgeFault("DF627"));
    }
    if diagnostic.get("severity").and_then(Value::as_str) != Some(diagnostic_severity(code))
        || diagnostic.get("summary").and_then(Value::as_str) != Some(diagnostic_summary(code))
    {
        return Err(BridgeFault("DF627"));
    }
    let details = diagnostic
        .get("details")
        .map(parse_plugin_invocation_details)
        .transpose()?;
    Ok(SidecarResponse::Diagnostic(BridgeFault(code), details))
}

pub(super) fn parse_plugin_invocation_details(
    value: &Value,
) -> Result<PluginInvocationDiagnostic, BridgeFault> {
    let required = [
        "response_received",
        "response_valid",
        "operation_completed",
        "operation_phase",
        "protocol_stage",
        "child_spawn_attempted",
        "child_exit_code",
        "teardown_class",
    ];
    let optional = ["failure_class", "timeout_stage"];
    let object = value.as_object().ok_or(BridgeFault("DF627"))?;
    if required.iter().any(|key| !object.contains_key(*key))
        || object
            .keys()
            .any(|key| !required.contains(&key.as_str()) && !optional.contains(&key.as_str()))
    {
        return Err(BridgeFault("DF627"));
    }
    let details: PluginInvocationDiagnostic =
        serde_json::from_value(value.clone()).map_err(|_| BridgeFault("DF627"))?;
    let phase_valid = details.operation_phase.as_deref().is_none_or(|phase| {
        matches!(
            phase,
            "SPAWN"
                | "REQUEST_WRITE"
                | "RESPONSE_READ"
                | "RESPONSE_VALIDATE"
                | "OPERATION_COMPLETE"
                | "TEARDOWN"
                | "REAP"
        )
    });
    let stage_valid = details.protocol_stage.as_deref().is_none_or(|stage| {
        matches!(
            stage,
            "MANIFEST_VALIDATION"
                | "REGISTRY_VERIFICATION"
                | "CHILD_SPAWN"
                | "READY_REQUEST_WRITE"
                | "READY_RESPONSE_READ"
                | "READY_RESPONSE_VALIDATE"
                | "HEALTH_REQUEST_WRITE"
                | "HEALTH_RESPONSE_READ"
                | "HEALTH_RESPONSE_VALIDATE"
                | "OPERATION_REQUEST_WRITE"
                | "OPERATION_RESPONSE_READ"
                | "OPERATION_RESPONSE_VALIDATE"
                | "STDIN_EOF"
                | "STDOUT_DRAIN"
                | "CHILD_REAP"
        )
    });
    let teardown_valid = details.teardown_class.as_deref().is_none_or(|teardown| {
        matches!(
            teardown,
            "CLEAN_EXIT"
                | "PEER_ALREADY_EXITED_CLEANLY"
                | "PEER_EXITED_NONZERO"
                | "PEER_CLOSED_DURING_EOF"
                | "FORCED_REAP"
        )
    });
    let failure_valid = details.failure_class.as_deref().is_none_or(|value| {
        matches!(
            value,
            "TIMEOUT" | "PROTOCOL" | "CHILD_EXIT" | "IO" | "OUTPUT_LIMIT" | "CANCELLED"
        )
    });
    let timeout_valid = details.timeout_stage.as_deref().is_none_or(|value| {
        matches!(
            value,
            "HANDSHAKE_WRITE"
                | "HANDSHAKE_READ"
                | "REQUEST_WRITE"
                | "RESPONSE_READ"
                | "STDIN_CLOSE"
                | "STDOUT_DRAIN"
                | "STDERR_DRAIN"
                | "WAIT"
                | "TERM"
                | "KILL"
                | "REAP"
        )
    });
    if !failure_valid
        || !timeout_valid
        || !phase_valid
        || !stage_valid
        || !teardown_valid
        || details
            .child_exit_code
            .is_some_and(|code| !(-255..=65535).contains(&code))
    {
        return Err(BridgeFault("DF627"));
    }
    Ok(details)
}

pub(super) fn diagnostic_code(code: &str) -> Option<&'static str> {
    match code {
        "DF002" => Some("DF002"),
        "DF003" => Some("DF003"),
        "DF021" => Some("DF021"),
        "DF026" => Some("DF026"),
        "DF027" => Some("DF027"),
        "DF099" => Some("DF099"),
        "DF102" => Some("DF102"),
        "DF103" => Some("DF103"),
        "DF105" => Some("DF105"),
        "DF106" => Some("DF106"),
        "DF107" => Some("DF107"),
        "DF108" => Some("DF108"),
        "DF109" => Some("DF109"),
        "DF110" => Some("DF110"),
        "DF111" => Some("DF111"),
        "DF199" => Some("DF199"),
        "DF431" => Some("DF431"),
        "DF433" => Some("DF433"),
        "DF434" => Some("DF434"),
        "DF435" => Some("DF435"),
        "DF436" => Some("DF436"),
        "DF438" => Some("DF438"),
        "DF441" => Some("DF441"),
        "DF444" => Some("DF444"),
        "DF445" => Some("DF445"),
        "DF446" => Some("DF446"),
        "DF448" => Some("DF448"),
        "DF449" => Some("DF449"),
        "DF475" => Some("DF475"),
        "DF476" => Some("DF476"),
        "DF477" => Some("DF477"),
        "DF478" => Some("DF478"),
        "DF479" => Some("DF479"),
        "DF480" => Some("DF480"),
        "DF481" => Some("DF481"),
        "DF499" => Some("DF499"),
        "DF600" => Some("DF600"),
        "DF601" => Some("DF601"),
        "DF602" => Some("DF602"),
        "DF603" => Some("DF603"),
        "DF604" => Some("DF604"),
        "DF605" => Some("DF605"),
        "DF606" => Some("DF606"),
        "DF607" => Some("DF607"),
        "DF608" => Some("DF608"),
        "DF609" => Some("DF609"),
        "DF610" => Some("DF610"),
        "DF611" => Some("DF611"),
        "DF612" => Some("DF612"),
        "DF613" => Some("DF613"),
        "DF809" => Some("DF809"),
        "DF810" => Some("DF810"),
        "DF812" => Some("DF812"),
        "DF900" => Some("DF900"),
        "DF901" => Some("DF901"),
        "DF902" => Some("DF902"),
        "DF903" => Some("DF903"),
        "DF904" => Some("DF904"),
        "DF905" => Some("DF905"),
        "DF906" => Some("DF906"),
        "DF907" => Some("DF907"),
        "DF908" => Some("DF908"),
        "DF909" => Some("DF909"),
        "DF910" => Some("DF910"),
        "DF911" => Some("DF911"),
        "DF614" => Some("DF614"),
        "DF615" => Some("DF615"),
        "DF616" => Some("DF616"),
        "DF617" => Some("DF617"),
        "DF618" => Some("DF618"),
        "DF619" => Some("DF619"),
        "DF620" => Some("DF620"),
        "DF621" => Some("DF621"),
        "DF622" => Some("DF622"),
        "DF623" => Some("DF623"),
        "DF624" => Some("DF624"),
        "DF625" => Some("DF625"),
        "DF626" => Some("DF626"),
        "DF627" => Some("DF627"),
        "DF628" => Some("DF628"),
        "DF629" => Some("DF629"),
        _ => None,
    }
}
