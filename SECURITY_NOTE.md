# ⚠️ SECURITY NOTE — Exposed Google/Gemini API key (ROTATE)

**Date flagged:** 2026-11-19

## What happened
A Google / Gemini API key was committed to this **public** repository:

- **Key (now invalid-once-rotated):** `REDACTED_ROTATED_GOOGLE_API_KEY`
- **Where it lived:** `.claude/settings.local.json` (many commits) and `scripts/gatekeeper.py` (early commits)
- **Exposure:** current tree **and** full git history, in a public repo — treat as fully compromised.

## What was done locally (2026-11-19)
- `git filter-repo` was run to **purge `.claude/settings.local.json` from all history** and **redact the key string** from `scripts/gatekeeper.py` everywhere it appeared (replaced with `REDACTED_ROTATED_GOOGLE_API_KEY`).
- `.claude/settings.local.json` is already in `.gitignore` and is no longer tracked.
- Verified: 0 occurrences of the key remain in rewritten history.
- A pre-rewrite backup bundle was saved to `/tmp/open-sesame-backup-<date>.bundle`.

## ❗ What YOU still need to do
1. **ROTATE the key** — this is the real fix. The old value was public and is still in anyone's existing clones/forks and GitHub's cache.
   - Google Cloud Console → APIs & Services → Credentials → delete/regenerate the key.
2. **Force-push the rewritten history** so the remote no longer carries the secret:
   ```
   git push origin --force --all
   git push origin --force --tags
   ```
   (Coordinate if anyone else has clones — they must re-clone.)
3. Store the new key outside git (env var / untracked `.claude/settings.local.json`), never inline in code.
4. Consider enabling GitHub secret-scanning push protection + a gitleaks pre-commit hook on this repo.

Until the key is rotated, assume it is being used by third parties.
