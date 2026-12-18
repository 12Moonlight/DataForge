## Summary

<!-- Briefly describe what this PR changes and why. -->

## Related Issue / Discussion

<!-- e.g. Fixes #12 -->

## Platforms & Modes Checked

- [ ] Python CLI / Core (`Python 3.11+`)
- [ ] Desktop UI (`cd apps/desktop && npm run check`)
- [ ] macOS (`arm64` / `x86_64`)
- [ ] Windows (`x64`)
- [ ] Linux (`x64`)

## Verification Commands Run

```bash
# Paste exact commands and observed results here
```

## Checklist

- [ ] Default core & desktop sidecar remain pure Python stdlib (no heavy ML dependencies bundled into sidecar builds).
- [ ] Cross-platform path handling (`pathlib.Path`), file locking, and pipe/subprocess behavior preserved.
- [ ] Documentation (`README.md`, `README.vi.md`, `docs/`) updated if user-facing behavior changed.
- [ ] No secrets, tokens, or test credentials included.
