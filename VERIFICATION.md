# Continuity Diary v0.17.1 verification

Windows verification on December 15, 2026.

| Release criterion | Verified result |
| --- | --- |
| Import history and reopen | The packaged launcher imported a ZIP containing 30 real conversations and reopened the saved SQLite archive after restart. Sample import and reopen took 261 ms and 176 ms. The source export and reopened archive hashes matched. |
| Recover relevant discussions | A previously unused seed generated natural questions and expected evidence from the original active archive branches before launching the Reader. All eight native cases passed. |
| Answer and cite | All six required source-backed claim occurrences were delivered with original-message citations, including a two-conversation answer and an indirect follow-up. A broad request offered cited thread choices. Ambiguous and unavailable requests preserved uncertainty. |
| Render and export | The real-archive run verified on-screen answer formatting, source resolution, citation navigation, and answer-to-Markdown parity. The fictional packaged launcher independently reproduced the admission/capacity/turnout scenario and its export. |
| Repeatable tests | All 101 tests passed in the complete local workspace. The separate package passed 96 screened tests with no private fixture configured. |
| Privacy | Every bundled application, demo, test, and vendor file was selected from the verified release or earlier screened allowlist. No account exports, SQLite data, settings, credentials, model weights, or private diagnostics are included. |

The new real-archive run used the ordinary Windows batch launcher and native Tk widgets. The automated runner supplied a temporary filename instead of driving the Windows Save dialog. It checked specific expected statements and their source messages. It did not score visual layout or open-ended semantic completeness. Timing describes one measured run and is not a general performance promise.

Use the [fictional demo and test commands](README.md) to reproduce the public-facing workflow. The private inputs and real-archive reports are intentionally absent. The 96 screened tests were run with the optional readers available; see [requirements.txt](requirements.txt) for the versions.
