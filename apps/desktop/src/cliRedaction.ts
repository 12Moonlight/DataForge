export const CLI_REDACTED = "[REDACTED]";

/** Withhold diagnostic text rather than attempting to preserve parts of a credential. */
export function redactSensitiveText(text: string): string {
  return hasSensitiveCliText(text, false) ? CLI_REDACTED : text;
}

/** Detect secret RPCs, JSON fields and CLI flags, including shell/JSON escaping. */
export function hasSensitiveCliText(text: string, command = true): boolean {
  const normalized = text
    .replace(/\\u([0-9a-f]{4})/gi, (_, hex: string) => String.fromCharCode(parseInt(hex, 16)))
    .replace(/[\\'"]/g, "");
  if (/-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----|\bhf_[a-z0-9]{20,}\b|\bKGAT_[a-z0-9_-]{12,}\b|\bBearer\s+[a-z0-9._~+\/-]+=*|\bBasic\s+[a-z0-9+\/=]{12,}/i.test(normalized)) return true;
  // Inspect even rejected URLs: an invalid host or port does not make credentials safe.
  for (const candidate of normalized.match(/\b[a-z][a-z0-9+.-]*:\/\/[^\s<>]+/gi) ?? []) {
    try {
      const url = new URL(candidate);
      if (url.username || url.password) return true;
    } catch {
      if (/^[a-z][a-z0-9+.-]*:\/\/[^/?#]*@/i.test(candidate)) return true;
    }
    // OAuth tokens can also arrive in a URL fragment, not only its query string.
    for (const part of candidate.split(/[?#]/).slice(1)) {
      for (const key of new URLSearchParams(part).keys()) {
        if (/^(?:access[_-]?token|refresh[_-]?token|token|key|sig|signature|api[_-]?key|auth|authorization|password|client[_-]?secret|credential|x-amz-signature|x-amz-credential|x-amz-security-token|x-goog-signature|x-goog-credential)$/i.test(key)) return true;
      }
    }
  }
  return /\b(?:secrets[.\s]+set|sec\s+set|studio\.hf\.auth|hf-auth\s+set)\b/i.test(normalized)
    || /(?:^|[\s{[,])(?:--)?[\w-]*(?:secret|password|passphrase|token|credential|authorization|api[_-]?key|private[_-]?key|cookie|set-cookie)[\w-]*\s*[:=]/i.test(normalized)
    || (command && /(?:^|[\s{[,])(?:--)?[\w-]*(?:secret|password|passphrase|token|credential|authorization|api[_-]?key|private[_-]?key)[\w-]*\s/i.test(normalized));
}
