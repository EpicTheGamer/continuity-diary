# Design and limitations

## What it does

Continuity Diary imports ChatGPT conversation exports into SQLite. It helps someone resume a discussion by finding the matching thread, recovering what was decided or left open, and opening the exact supporting message. The Reader can export the visible answer plus its source references as Markdown.

## How it works

1. **Import.** The importer reads conversation JSON directly from a ZIP, selected directory, or JSON file. It keeps the imported conversation object and alternate message branches. It uses content hashes for duplicate detection and preserves older revisions. This format does not ingest attachments or other account data.
2. **Retrieve.** SQLite FTS5 searches titles and message text. The Reader uses the complete conversation-and-message key to resolve evidence. Exact named threads can narrow a question to recorded decisions, actions, and preferences. A follow-up in the same window can reuse that context.
3. **Answer.** The default answer path applies deterministic rules to explicit user statements and structured records. It distinguishes an explicit replacement or matching completion from an unresolved conflict. A broad topic can lead to a clarification with cited conversation choices. Lack of evidence is surfaced as uncertainty.
4. **Inspect and export.** The Tk Reader keeps the answer short and opens supporting evidence on demand. Source links land on the archived conversation. The original text remains available independently of Markdown rendering. Markdown export preserves the answer and its cited source locators.

## Engineering decisions

SQLite keeps the archive portable and makes local full-text results reproducible. Separating candidate retrieval from answer synthesis lets the acceptance harness distinguish missing records from a wrong interpretation. Explicit source and state rules make the bounded behavior easy to test. The installed 3B model was evaluated locally on fictional source excerpts during development. The core Reader uses deterministic reconciliation. Optional model suggestions remain separate from answer and task state.

## Boundaries

- An archived statement establishes what the source records at that point. Later changes outside the archive require a newer import or another explicitly loaded source.
- The rule-based Reader can miss indirect wording, specialized concepts, or relationships spread across unstructured conversations. Verify an important answer against its sources. It can ask for a more specific subject or abstain.
- There is no automatic ChatGPT synchronization or cross-device capture. The import test covered a real 30-conversation sample. Full-account throughput was not measured.
- The SQLite archive and exported Markdown contain readable text. Keep them in a trusted local location. The diagnostics log records timings and counts without prompts or conversation text.
- No new first-party license grant is included. Third-party licenses apply to those components, not to the project. The separately verified Windows ZIP carries the license texts.
