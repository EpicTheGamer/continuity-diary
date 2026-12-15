# Continuity Diary v0.16.1 verification

## Windows release evidence (December 15, 2026)

- **95 tests passed** in the complete local release validation, including tests that use a private export kept outside this repository.
- A fresh Windows profile imported a 30-conversation ZIP sample into SQLite and reopened it after restarting. This was a sample, not a full-account import benchmark.
- Tested an existing archive read-only; its SHA-256 stayed unchanged. Correcting the search join to use the existing composite key cut a measured indexed query from about 105 seconds to about 37 milliseconds. This is one measured replay, not a general speed guarantee.
- Two end-to-end Knowledge Reader brief replays took approximately 0.44 and 0.42 seconds on the same Windows setup. They cited three archived threads each and qualified current-state claims. Three additional source-backed holdouts and a missing-record control passed.
- The native fictional walkthrough verified ZIP import, formatted evidence with original text retained, and source links. The local diagnostics record operation, outcome, timings and counts without queries, paths or conversation text.
- The optional installed Ollama 3B model suggested three valid source links on fictional data. Suggestions do not change the archive or mark an obligation complete.

## Repository reproduction

The portfolio source and fictional export come from the verified release. No private exports, logs, settings, test inputs or model weights are included. The repository carries the self-contained fixtures, not the full private-release evidence. See the README for the demo and test commands. No continuous capture or automatic cross-device sync is claimed. No project license was added.

A fresh, sanitized Windows handoff copy independently passed all **90 portfolio tests**, including the native Tk fictional demo. The full 95-test release run used additional local-only fixtures and is recorded separately above.
